import asyncio
import itertools
import os
import re
import subprocess
import sys
import platform
import time
from rich.live import Live
from rich.markup import escape as markup_escape
from rich.panel import Panel
from rich.text import Text
from rich.console import Console

from config import CLAUDE_BIN, CODEX_BIN, RESPONSE_FOOTER, PEER_MESSAGE_MAX_CHARS, DEFAULT_TOOLS_MODE
from runners.claude_runner import ClaudeRunner
from runners.codex_runner import CodexRunner
from runners.base import ApprovalCallback
from engine.consensus import (
    check_consensus_signal, both_agreed, extract_consensus_summary, _TOKEN,
    _SUMMARY, _AGREED_ITEM, _OPEN_RISKS,
)
from db.manager import DBManager
from ui.terminal import ask_approval_async


class AgentRunError(RuntimeError):
    """Raised when an agent subprocess fails; carries any partial output."""
    def __init__(self, message: str, partial_response: str = ""):
        super().__init__(message)
        self.partial_response = partial_response

_CONTEXT_TRUNCATE  = 4000   # was 1200; security responses are 5k–20k chars
_SPINNER_FRAMES    = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]
_DISPLAY_LINES     = 30    # max lines shown in live panel (prevents scroll spam)
_PANEL_LINES       = 60    # max lines shown in permanent panel after agent finishes
_THINKING_BUF_MAX  = 2000  # cap on accumulated Claude thinking_delta buffer (chars)
_SPINNER_INTERVAL  = 0.5   # coarse refresh keeps out_log smaller while still showing progress
_ACTIVITY_MAX_KEEP = 20    # panel shows only the latest activity; bound memory and render cost
_CODEX_PROGRESS_STEP = 2000  # update char-count progress in coarse buckets, not every tiny chunk


def _extract_footer_block(raw_footer: str) -> str:
    """Return only the structured RESPONSE_FOOTER section, without trailing prose/diffs."""
    clean_lines = []
    in_bullet_section = False
    for fl in raw_footer.splitlines():
        fl_s = fl.strip()
        if fl_s.startswith("---") or fl_s.startswith("ORIGINAL_TASK"):
            clean_lines.append(fl)
            in_bullet_section = False
        elif fl_s.startswith("ACTIONS_TAKEN") or fl_s.startswith("FILES_CHANGED"):
            clean_lines.append(fl)
            in_bullet_section = True
        elif in_bullet_section and fl_s.startswith("- "):
            clean_lines.append(fl)
        elif in_bullet_section:
            break
    return "\n".join(clean_lines).strip()


def _strip_response_footers(text: str) -> str:
    """Remove all embedded RESPONSE_FOOTER blocks from older turns in peer text."""
    lines = text.splitlines()
    kept: list[str] = []
    i = 0

    while i < len(lines):
        if lines[i].strip() == "---" and i + 1 < len(lines) and lines[i + 1].strip().startswith("ORIGINAL_TASK:"):
            i += 2  # skip "---" + ORIGINAL_TASK line
            while i < len(lines):
                fl_s = lines[i].strip()
                if fl_s.startswith("ACTIONS_TAKEN") or fl_s.startswith("FILES_CHANGED"):
                    i += 1
                    while i < len(lines) and lines[i].strip().startswith("- "):
                        i += 1
                    continue
                if not fl_s:
                    i += 1
                    continue
                break
            continue
        kept.append(lines[i])
        i += 1

    return "\n".join(kept).strip()


def _split_last_response_footer(text: str) -> tuple[str, str]:
    """Split text into body + the last structured RESPONSE_FOOTER block."""
    lines = text.splitlines()
    last_idx = -1

    for i in range(len(lines) - 1):
        if lines[i].strip() == "---" and lines[i + 1].strip().startswith("ORIGINAL_TASK:"):
            last_idx = i

    if last_idx == -1:
        return text.strip(), ""

    body = "\n".join(lines[:last_idx]).strip()
    footer = _extract_footer_block("\n".join(lines[last_idx:]).strip())
    return body, footer


def _build_peer_message(text: str, max_chars: int = PEER_MESSAGE_MAX_CHARS) -> str:
    """
    Build a compact peer message to pass to the next agent.

    Priority:
    1. [CONSENSUS] block — pass verbatim (size not capped)
    2. Reasoning preview (first 1500 chars) + current RESPONSE_FOOTER block
    3. Fallback: head+tail truncation
    """
    cleaned, current_footer = _split_last_response_footer(text)

    # Strip older footer copies from earlier turns so they don't pollute the next prompt.
    cleaned = _strip_response_footers(cleaned)

    # 1. Consensus block — use LAST occurrence to skip quoted peer blocks; always verbatim
    c_matches = list(_TOKEN.finditer(cleaned))
    if c_matches:
        consensus_start = c_matches[-1].start()
        consensus_block = cleaned[consensus_start:]
        return consensus_block

    # 2. Reasoning preview + current footer (exact, not a regex match)
    reasoning_preview = cleaned[: min(1500, max_chars)].strip()
    if current_footer:
        combined = reasoning_preview + "\n\n[…]\n\n" + current_footer
        return combined[: max_chars + 300]

    # 3. Fallback: head+tail truncation
    if len(cleaned) <= max_chars:
        return cleaned
    half = max_chars // 2
    return (
        cleaned[:half]
        + f"\n\n[... {len(cleaned) - max_chars:,} chars truncated ...]\n\n"
        + cleaned[-half:]
    )

console = Console()


def _tail_text(text: str, max_lines: int = _DISPLAY_LINES) -> str:
    """Return last max_lines of text; prepend truncation notice if cut."""
    lines = text.splitlines(keepends=True)
    if len(lines) > max_lines:
        skipped = len(lines) - max_lines
        return f"[…{skipped} lines above…]\n" + "".join(lines[-max_lines:])
    return text


def _append_activity(activity_lines: list[str], label: str) -> None:
    clean = label.strip()
    if not clean:
        return
    activity_lines.append(clean)
    if len(activity_lines) > _ACTIVITY_MAX_KEEP:
        del activity_lines[:-_ACTIVITY_MAX_KEEP]


def _codex_activity_label(raw_text: str) -> str | None:
    """
    Keep Codex terminal activity terse:
    - show approvals and high-signal tool/file events
    - suppress free-form reasoning and raw shell command previews
    """
    stripped = raw_text.strip()
    if not stripped:
        return None
    if stripped.startswith("[⚡"):
        return stripped
    if stripped.startswith(("🔧", "📝", "📋", "✓")):
        return stripped
    return None


def _missing_peer_message(agent_name: str, iteration: int) -> str:
    return (
        "[NO PEER MESSAGE]\n"
        f"Peer agent {agent_name.upper()} produced no usable text output in iteration {iteration}.\n"
        "Proceed from the ORIGINAL TASK and verify the source independently."
    )


def collect_env_meta() -> dict:
    """
    Collect CLI versions and runtime info for session reproducibility.
    Uses CLAUDE_BIN / CODEX_BIN from config — respects .env overrides.
    """
    meta: dict = {
        "os":     platform.platform(),
        "python": sys.version.split()[0],
    }
    for key, cmd in [
        ("claude_version", [CLAUDE_BIN, "--version"]),
        ("codex_version",  [CODEX_BIN,  "--version"]),
    ]:
        try:
            out = subprocess.check_output(
                cmd, stderr=subprocess.STDOUT, timeout=5
            )
            meta[key] = out.decode(errors="replace").strip().splitlines()[0]
        except Exception as exc:
            meta[key] = f"unavailable ({exc})"
    return meta


def _role_intro(session: dict, agent_name: str) -> str:
    """Extract first-line role title from system prompt for turn identification."""
    role_text = session["role_claude"] if agent_name == "claude" else session["role_codex"]
    first_line = role_text.split("\n")[0].strip()
    # Strip "You are a/an " prefix if present
    for prefix in ("You are a ", "You are an ", "You are "):
        if first_line.startswith(prefix):
            first_line = first_line[len(prefix):]
            break
    # Trim trailing period
    return first_line.rstrip(".")


def _format_first_turn(question: str, agent_name: str, session: dict) -> str:
    cwd = os.getcwd()
    intro = _role_intro(session, agent_name)
    return (
        f"WORKING DIRECTORY: {cwd}\n\n"
        f"TASK:\n{question}\n\n"
        f"You are {intro} ({agent_name.upper()}). Complete the task above:\n"
        f"- Read the task carefully and follow all its constraints.\n"
        f"- Use your tools (Read, Bash, Write, Edit) as needed to accomplish it.\n"
        f"- Do not just describe what to do — actually do it.\n"
        f"- Summarize what you did, every file changed, and why.\n"
        f"- INTEGRITY RULE: Only report verified, objective facts. Never fabricate, "
        f"assume, or extrapolate results you have not actually observed. "
        f"If something was not checked, explicitly say so."
        f"{RESPONSE_FOOTER}"
    )


def _format_subsequent_turn(
    history: list[dict],
    peer_message: str,
    agent_name: str,
    session: dict,
    has_resume: bool = False,
    question: str = "",
) -> str:
    cwd = os.getcwd()
    intro = _role_intro(session, agent_name)
    lines = []
    # Always re-state the original task — agents must respect user's constraints
    if question:
        lines.append(
            f"WORKING DIRECTORY: {cwd}\n"
            f"ORIGINAL TASK — all constraints still apply:\n{question}\n"
        )
    if history and not has_resume:
        # Exclude the last history item only when it is exactly the same peer message
        # we are already passing below. Placeholder peer text / stale handoff must not
        # silently drop the newest real message from history.
        hist_to_show = history
        if hist_to_show and hist_to_show[-1]["content"] == peer_message:
            hist_to_show = hist_to_show[:-1]
        if hist_to_show:
            lines.append("=== CONVERSATION HISTORY ===")
            for msg in hist_to_show:
                content = msg["content"][:_CONTEXT_TRUNCATE]
                if len(msg["content"]) > _CONTEXT_TRUNCATE:
                    content += " [...truncated]"
                lines.append(f"[{msg['agent'].upper()}]: {content}")
            lines.append("=== END HISTORY ===\n")
    # F2+F3: smart peer message — strip footer duplicates, extract summary block
    peer_heading = (
        "PEER AGENT STATUS"
        if peer_message.lstrip().startswith("[NO PEER MESSAGE]")
        else "PEER AGENT SAID"
    )
    lines.append(f"{peer_heading}:\n{_build_peer_message(peer_message)}\n")
    lines.append(
        f"You are {intro} ({agent_name.upper()}). Review your peer's work above.\n"
        "- Re-read the ORIGINAL TASK — follow its constraints exactly.\n"
        "- Read files, verify findings, identify issues or gaps.\n"
        "- Only make changes explicitly permitted by the original task.\n"
        "- Explain your assessment and any changes you make.\n"
        "- IMPORTANT: You are competing with your peer for solution quality, not trying to agree.\n"
        "- Before considering [CONSENSUS], you MUST:\n"
        "  1. Re-read relevant source files/artifacts independently — do NOT rely solely on peer's quotes.\n"
        "  2. Attempt to falsify at least one material peer claim: pressure-test it against the source.\n"
        "  3. If you find no issues, state which key claims you independently verified and how.\n"
        "- Only write [CONSENSUS] after your own independent review confirms the work is complete.\n"
        "- Shallow agreement without evidence = failure. Find problems or prove there are none.\n"
        "- INTEGRITY RULE: Only report verified, objective facts. Never fabricate, "
        "assume, or extrapolate results you have not actually observed. "
        "If something was not checked, explicitly say so.\n"
        "- If writing [CONSENSUS], use ONLY the system-prompt block format:\n"
        "  [CONSENSUS] / SUMMARY / AGREED / OPEN_RISKS / ORIGINAL_TASK / ACTIONS_TAKEN / FILES_CHANGED\n"
        "  Do NOT use the `---` footer after [CONSENSUS]. OPEN_RISKS is REQUIRED (use 'none' if absent).\n"
        f"{RESPONSE_FOOTER}"
    )
    return "\n".join(lines)


def _tail_with_consensus(text: str, max_lines: int = _PANEL_LINES) -> str:
    """
    If [CONSENSUS] is present (case-insensitive via _TOKEN), show it prominently + 5 pre-lines.
    Otherwise show the standard tail.
    """
    matches = list(_TOKEN.finditer(text))
    if matches:
        idx = matches[-1].start()
        # skip leading whitespace captured by ^\s* in _TOKEN pattern
        while idx < len(text) and text[idx] in (' ', '\t', '\n'):
            idx += 1
        consensus_fragment = text[idx:]
        pre_lines = text[:idx].splitlines()
        preview = "\n".join(pre_lines[-5:]) if pre_lines else ""
        if preview:
            return f"[…]\n{preview}\n\n{consensus_fragment}"
        return consensus_fragment
    return _tail_text(text, max_lines)


def _panel(
    agent_name: str,
    iteration: int,
    text: str,
    done: bool = False,
    elapsed: float | None = None,
    activity: "list[str] | None" = None,
    markup: bool = False,
    usage: str = "",
) -> Panel:
    color = "cyan" if agent_name == "claude" else "magenta"
    elapsed_str = f" {elapsed:.1f}s" if elapsed is not None else ""
    mark = f" ✓{elapsed_str}" if done else f" ●{elapsed_str}"
    # Usage goes into the title (top border) — always visible; subtitle (bottom) gets
    # overwritten when Live restarts after console.print().
    usage_str = f"  [dim]{usage}[/dim]" if (usage and done) else ""
    content = Text.from_markup(text) if markup else Text(text)
    if activity:
        content.append("\n──────\n", style="dim")
        content.append("\n".join(activity[-10:]), style="dim")
    return Panel(
        content,
        title=f"[bold {color}]{agent_name.upper()}[/bold {color}]  iter {iteration}{mark}{usage_str}",
        border_style=color,
        padding=(0, 1),
    )


def _make_approval_handler(live: Live) -> ApprovalCallback:
    """
    Returns an async approval callback that:
    1. Pauses the Rich Live display
    2. Shows the approval request to the user
    3. Waits for their answer
    4. Resumes the Live display
    """
    async def handler(agent_name: str, prompt_text: str) -> str:
        live.stop()
        try:
            return await ask_approval_async(agent_name, prompt_text)
        finally:
            live.start(refresh=True)
    return handler


async def _run_agent(
    live: Live,
    runner,
    agent_name: str,
    iteration: int,
    prompt: str,
    question: str = "",
    db: "DBManager | None" = None,
    question_id: "int | None" = None,
) -> tuple[str, int, int, float]:
    """
    Run agent subprocess.

    During work:
      - Spinner with elapsed time and activity log (tool calls, reasoning).
      - Once text starts streaming: shows last _DISPLAY_LINES lines live (no scroll spam).
    After completion:
      - Prints the FULL response as a permanent panel to the scroll buffer.
      - Clears the live area for the next agent.

    Returns (full_response, tokens_in, tokens_out, cost_usd).
    """
    _THINKING = "\x01"  # sentinel: display-only reasoning/tool chunks
    _USAGE    = "\x02"  # sentinel: token/cost info (display-only)
    _SESSION  = "\x03"  # sentinel: codex session_id from PTY header

    full_response   = ""
    activity_lines: list[str] = []
    usage_info      = ""
    _tokens_in      = 0
    _tokens_out     = 0
    _cost_usd       = 0.0
    _thinking_buf   = ""   # accumulated Claude thinking fragments (updated in-place)
    _last_live_key: tuple | None = None
    start = time.monotonic()
    first_output = asyncio.Event()
    preview = (question[:80] + "…") if len(question) > 80 else question

    def _refresh_live(renderable, key: tuple) -> None:
        nonlocal _last_live_key
        if key == _last_live_key:
            return
        _last_live_key = key
        live.update(renderable, refresh=True)

    async def _spinner() -> None:
        frames = itertools.cycle(_SPINNER_FRAMES)
        while not first_output.is_set():
            elapsed = time.monotonic() - start
            body = f"[dim]{next(frames)} working… {elapsed:.0f}s[/dim]"
            if preview:
                body += f"\n[dim]Task: {markup_escape(preview)}[/dim]"
            if activity_lines:
                recent = "\n".join(markup_escape(ln) for ln in activity_lines[-10:])
                body += f"\n\n[dim]Activity:\n{recent}[/dim]"
            _refresh_live(
                _panel(agent_name, iteration, body, markup=True),
                ("spinner", body),
            )
            try:
                await asyncio.sleep(_SPINNER_INTERVAL)
            except asyncio.CancelledError:
                return

    spinner_task = asyncio.create_task(_spinner())

    _stream_error: RuntimeError | None = None
    try:
        async for chunk in runner.stream(prompt):
            if chunk.startswith(_SESSION):
                # Codex session_id from PTY header — save to DB and runner
                sid = chunk[1:].strip()
                if sid and db and question_id:
                    db.update_session_id(question_id, agent_name, sid)
                    runner.resume_session_id = sid
                continue

            if chunk.startswith(_USAGE):
                # Token/cost info — capture for panel subtitle, don't save to DB
                usage_info = chunk[1:].strip()
                # Parse: "↑1234 ↓567 $0.0123" (Claude) or "~7585 tok" (Codex)
                _m_in  = re.search(r"↑([\d,]+)", usage_info)
                _m_out = re.search(r"↓([\d,]+)", usage_info)
                _m_tok = re.search(r"~([\d,]+)\s*tok", usage_info)
                _m_usd = re.search(r"\$([\d.]+)", usage_info)
                if _m_in:
                    _tokens_in  = int(_m_in.group(1).replace(",", ""))
                if _m_out:
                    _tokens_out = int(_m_out.group(1).replace(",", ""))
                if _m_tok and not _m_out:
                    _tokens_out = int(_m_tok.group(1).replace(",", ""))
                if _m_usd:
                    _cost_usd = float(_m_usd.group(1))
                continue

            if chunk.startswith(_THINKING):
                # Tool call or reasoning — display-only, not saved to DB
                raw_text = chunk[1:]
                stripped = raw_text.strip()

                if agent_name == "codex":
                    _thinking_buf = ""
                    label = _codex_activity_label(raw_text)
                    if label:
                        _append_activity(activity_lines, label[:200])
                    if first_output.is_set():
                        if _TOKEN.search(full_response):
                            _refresh_live(
                                _panel(agent_name, iteration, _tail_with_consensus(full_response), activity=None),
                                ("consensus", _tail_with_consensus(full_response)),
                            )
                        else:
                            panel_text = _tail_text(full_response)
                            _refresh_live(
                                _panel(agent_name, iteration, panel_text, activity=activity_lines),
                                ("response", panel_text, tuple(activity_lines[-10:])),
                            )
                    continue

                if stripped.startswith("🔧"):
                    # Tool call marker — always a new entry; reset thinking buffer
                    _thinking_buf = ""
                    _append_activity(activity_lines, stripped)
                elif raw_text.endswith("\n"):
                    # Complete line (Codex thinking lines) — new entry; reset buffer
                    _thinking_buf = ""
                    ln_clean = stripped.lstrip("*").rstrip("*").strip()
                    if len(ln_clean) >= 2:
                        label = ("💭 " + ln_clean[:200] + "…") if len(ln_clean) > 200 else ("💭 " + ln_clean)
                        _append_activity(activity_lines, label)
                else:
                    # Tiny fragment (Claude thinking_delta) — accumulate with cap, update in-place
                    _thinking_buf = (_thinking_buf + raw_text)[-_THINKING_BUF_MAX:]
                    for ln in _thinking_buf.split("\n"):
                        ln_clean = ln.strip().lstrip("*").rstrip("*").strip()
                        if len(ln_clean) >= 3:
                            label = ("💭 " + ln_clean[:200] + "…") if len(ln_clean) > 200 else ("💭 " + ln_clean)
                            if activity_lines and activity_lines[-1].startswith("💭"):
                                activity_lines[-1] = label   # update in-place
                            else:
                                _append_activity(activity_lines, label)
                            break

                if first_output.is_set():
                    # Spinner is gone; refresh live panel with tool activity visible
                    if _TOKEN.search(full_response):
                        _refresh_live(
                            _panel(agent_name, iteration, _tail_with_consensus(full_response), activity=None),
                            ("consensus", _tail_with_consensus(full_response)),
                        )
                    else:
                        panel_text = _tail_text(full_response)
                        _refresh_live(
                            _panel(agent_name, iteration, panel_text, activity=activity_lines),
                            ("response", panel_text, tuple(activity_lines[-10:])),
                        )
                continue  # Don't set first_output; spinner keeps running

            if not first_output.is_set():
                first_output.set()
                spinner_task.cancel()
                try:
                    await spinner_task
                except asyncio.CancelledError:
                    pass
            full_response += chunk
            # Live panel: consensus mode if token detected, otherwise show response tail
            if _TOKEN.search(full_response):
                _refresh_live(
                    _panel(agent_name, iteration, _tail_with_consensus(full_response), activity=None),
                    ("consensus", _tail_with_consensus(full_response)),
                )
            else:
                panel_text = _tail_text(full_response)
                _refresh_live(
                    _panel(agent_name, iteration, panel_text, activity=activity_lines),
                    ("response", panel_text, tuple(activity_lines[-10:])),
                )
    except (RuntimeError, OSError) as exc:
        # OSError covers BrokenPipeError / ConnectionResetError that escape from
        # runner transports if stdin write fails before the try/except there triggers.
        # Wrap non-RuntimeError as RuntimeError so AgentRunError carries a uniform message.
        _stream_error = exc if isinstance(exc, RuntimeError) else RuntimeError(str(exc))
    finally:
        first_output.set()
        spinner_task.cancel()
        try:
            await spinner_task
        except asyncio.CancelledError:
            pass

    if _stream_error is not None:
        raise AgentRunError(str(_stream_error), partial_response=full_response) from _stream_error

    elapsed = time.monotonic() - start
    # Print FULL response permanently to scroll buffer.
    # stop/print/start is more stable than live.console.print() for large panels.
    final_panel = _panel(agent_name, iteration, _tail_with_consensus(full_response, _PANEL_LINES),
                         done=True, elapsed=elapsed, usage=usage_info)
    live.stop()
    console.print(final_panel)
    live.start(refresh=True)
    # Clear live area so next agent's spinner starts clean
    live.update(Text(""), refresh=True)
    return full_response, _tokens_in, _tokens_out, _cost_usd


async def run_consensus_loop(
    session_id: str,
    question_id: int,
    question: str,
    first_agent: str,
    max_iterations: int,
    db: DBManager,
    tools_mode: str = DEFAULT_TOOLS_MODE,
) -> None:
    """
    max_iterations=0 means unlimited — run until consensus is reached.
    """
    session      = db.get_session(session_id)
    existing_ids = db.get_session_ids(question_id)

    claude_runner = ClaudeRunner(
        system_prompt=session["role_claude"],
        session_id=existing_ids.get("claude_session_id"),
    )
    # Claude session_id is known before first run — persist it immediately
    db.update_session_id(question_id, "claude", claude_runner.get_session_id())

    codex_runner = CodexRunner(
        system_prompt=session["role_codex"],
        tools_mode=tools_mode,
        session_id=existing_ids.get("codex_session_id"),
    )
    # Codex session_id is parsed from PTY header during first run → saved in _run_agent

    runners = {"claude": claude_runner, "codex": codex_runner}
    order   = ["claude", "codex"] if first_agent == "claude" else ["codex", "claude"]

    # BUG-H2: Restore loop cursor from the last saved DB message so `python main.py resume`
    # can continue an interrupted run from where it left off.
    last_msg = db.get_last_message(question_id)
    if last_msg:
        is_first_turn = False
        current_peer_message = last_msg["content"]
        last_iteration  = int(last_msg["iteration"])
        last_agent      = last_msg["agent"]
        last_agent_idx  = order.index(last_agent) if last_agent in order else len(order) - 1

        if last_agent_idx == len(order) - 1:
            # Проверяем, достигли ли оба агента консенсуса в завершённой итерации
            iter_msgs = db.get_messages_for_iteration(question_id, last_iteration)
            if len(iter_msgs) == len(order) and all(m["consensus_flag"] for m in iter_msgs):
                console.print(
                    f"[bold green]Resume: оба агента достигли консенсуса "
                    f"в итерации {last_iteration}. Разрешение сейчас.[/bold green]"
                )
                db.resolve_question(question_id)
                return
            # Previous iteration was fully completed — resume at the next one
            start_iteration     = last_iteration + 1
            start_agent_index   = 0
            carried_flags       = {"claude": False, "codex": False}
        else:
            # Interrupted mid-iteration — resume with the remaining agent
            start_iteration     = last_iteration
            start_agent_index   = last_agent_idx + 1
            carried_flags       = {"claude": False, "codex": False}
            carried_flags[last_agent] = bool(last_msg["consensus_flag"])
    else:
        is_first_turn       = True
        current_peer_message = question
        start_iteration     = 1
        start_agent_index   = 0
        carried_flags       = {"claude": False, "codex": False}

    iter_range = (
        range(start_iteration, max_iterations + 1) if max_iterations > 0
        else itertools.count(start_iteration)
    )

    with Live(console=console, refresh_per_second=15, vertical_overflow="crop") as live:
        if tools_mode == "suggest-only":
            codex_runner.on_approval = _make_approval_handler(live)
        # NOTE: Claude approval is NOT functional in the current architecture.
        # Reason 1: CLAUDE_PERMISSION_MODE=bypassPermissions (default) means Claude
        #   never generates permission requests at all — correct for --print mode.
        # Reason 2: Even with another permission mode, Claude outputs JSONL events
        #   (not [y/n] text), and proc.stdin is closed before Claude could read an answer.
        # The assignment below is harmless plumbing for a possible future transport upgrade.
        claude_runner.on_approval = _make_approval_handler(live)

        for iteration in iter_range:
            # BUG-NEW-1 FIX: reset per-iteration so stale flags don't cause false consensus.
            # On resumed run, first iteration uses carried_flags from the last saved message.
            consensus_flags = carried_flags.copy() if iteration == start_iteration else {"claude": False, "codex": False}
            agent_order = order[start_agent_index:] if iteration == start_iteration else order

            for agent_name in agent_order:
                runner  = runners[agent_name]
                history = db.get_recent_context(session_id, question_id, limit=4)

                # has_resume: True when agent already has history in its native session
                if agent_name == "claude":
                    has_resume = runner._is_resume
                else:
                    has_resume = runner.resume_session_id is not None

                if is_first_turn and agent_name == order[0]:
                    prompt = _format_first_turn(question, agent_name, session)
                else:
                    prompt = _format_subsequent_turn(
                        history, current_peer_message, agent_name, session,
                        has_resume=has_resume, question=question,
                    )

                try:
                    full_response, _tok_in, _tok_out, _cost = await _run_agent(
                        live, runner, agent_name, iteration, prompt,
                        question=question, db=db, question_id=question_id,
                    )
                except AgentRunError as exc:
                    console.print(f"[red]{markup_escape(f'Runner error ({agent_name}): {exc}')}[/red]")
                    # Save partial response so the run can be inspected/resumed
                    if exc.partial_response.strip():
                        db.save_message(
                            session_id=session_id,
                            question_id=question_id,
                            iteration=iteration,
                            agent=agent_name,
                            content=f"[PARTIAL — runner failed]\n{exc.partial_response}",
                            consensus_flag=0,
                            raw_size=len(exc.partial_response),
                            tokens_in=0,
                            tokens_out=0,
                            cost_usd=None,
                        )
                    if "exit 1" in str(exc) and agent_name == "codex":
                        sid = getattr(runner, "resume_session_id", None)
                        if sid:
                            sandbox_flags = "--full-auto" if getattr(runner, "tools_mode", "") == "full-auto" \
                                else "-s workspace-write"
                            console.print(
                                f"[yellow]Codex session_id: {sid!r}[/yellow]\n"
                                f"[yellow]Диагностика: echo 'test' | "
                                f"codex exec --skip-git-repo-check --color never "
                                f"{sandbox_flags} resume {sid} -[/yellow]"
                            )
                    return

                # After first Claude run, switch to resume mode for next turns.
                # IMPORTANT: must be set BEFORE the empty-response guard's continue,
                # otherwise an empty first response leaves _is_resume=False and the
                # next iteration calls `--session-id <uuid>` on an already-existing
                # session (should be `--resume <uuid>` instead).
                if agent_name == "claude" and not runner._is_resume:
                    runner._is_resume = True

                # Guard: empty response — silent agent failure
                if not full_response.strip():
                    console.print(
                        f"[bold yellow]⚠ {agent_name} returned empty response "
                        f"(iteration {iteration}). Skipping peer handoff.[/bold yellow]"
                    )
                    db.save_message(
                        session_id=session_id, question_id=question_id,
                        iteration=iteration, agent=agent_name,
                        content="[EMPTY RESPONSE — agent produced no text output]",
                        consensus_flag=0, raw_size=0,
                        tokens_in=_tok_in, tokens_out=_tok_out, cost_usd=None,
                    )
                    current_peer_message = _missing_peer_message(agent_name, iteration)
                    is_first_turn = False
                    continue  # skip peer handoff; don't update current_peer_message

                is_consensus = check_consensus_signal(full_response)
                if not is_consensus and _TOKEN.search(full_response):
                    _matches = list(_TOKEN.finditer(full_response))
                    if _matches:
                        _window = full_response[_matches[-1].start():]
                        _missing = []
                        if not _SUMMARY.search(_window):
                            _missing.append("SUMMARY")
                        if not _AGREED_ITEM.search(_window):
                            _missing.append("AGREED (with bullet)")
                        if not _OPEN_RISKS.search(_window):
                            _missing.append("OPEN_RISKS")
                        if _missing:
                            _warn = (
                                f"⚠ {agent_name} wrote [CONSENSUS] but block is incomplete "
                                f"(missing: {', '.join(_missing)}). Loop continues."
                            )
                            console.print(f"[bold yellow]{markup_escape(_warn)}[/bold yellow]")
                consensus_flags[agent_name] = is_consensus

                # Codex doesn't report cost; store None to distinguish from $0.00
                cost_to_save = _cost if (agent_name == "claude" or _cost > 0) else None

                db.save_message(
                    session_id=session_id,
                    question_id=question_id,
                    iteration=iteration,
                    agent=agent_name,
                    content=full_response,
                    consensus_flag=int(is_consensus),
                    raw_size=len(full_response),
                    tokens_in=_tok_in,
                    tokens_out=_tok_out,
                    cost_usd=cost_to_save,
                )
                current_peer_message = full_response
                is_first_turn = False

            if both_agreed(consensus_flags):
                db.resolve_question(question_id)
                summary = extract_consensus_summary(current_peer_message)
                console.print(
                    f"\n[bold green]✓ Consensus at iteration {iteration}[/bold green]"
                )
                if summary:
                    console.print(f"[green]Summary: {markup_escape(summary)}[/green]\n")
                return

    # Only reachable when max_iterations > 0
    console.print(
        f"\n[bold yellow]⚠ Max iterations ({max_iterations}) reached "
        "without full consensus.[/bold yellow]\n"
    )

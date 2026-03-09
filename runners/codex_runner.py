import os
import re
import shlex

from config import CODEX_BIN, DEFAULT_TOOLS_MODE
from runners.base import BaseCLIRunner

# Sentinel prefixes (display-only, not saved to DB).
THINKING_PREFIX = "\x01"
USAGE_PREFIX    = "\x02"
SESSION_PREFIX  = "\x03"  # carries codex session_id to orchestrator

# Approval event lines echoed by Codex to stdout — display-only, not part of response body.
_APPROVAL_EVENT_RE = re.compile(r"^\[⚡\s+codex:", re.IGNORECASE)

# Noise in the thinking section from MCP startup and XML prompt wrappers.
_NOISE_RE = re.compile(
    r"^mcp:"
    r"|^</?(?:s|input|system)>$"
    r"|^<[a-z_\s]+>$"
    r"|Acknowledging instructions",
    re.IGNORECASE,
)

# Confirmed format: "session id: <uuid>" (second line of the two "--------" separators).
_SESSION_RE = re.compile(r"^session id:\s+([a-f0-9-]{36})$", re.IGNORECASE)

# Exec-completion detector: searches anywhere in the line so it matches both
# standalone "succeeded in 50ms:" lines AND the combined Codex format
# "<command> in <dir> succeeded in 50ms:" (completion embedded in command line).
# Requires digits+unit to avoid false positives like "succeeded in demonstrating…".
_EXEC_COMPLETE_RE = re.compile(
    r"succeeded in \d+(?:\.\d+)?(?:ms|s):?"
    r"|exited with code \d+"
    r"|exited \(\d+\)",
    re.IGNORECASE,
)

# 5.7: Plan update / file update block filters.
_PLAN_UPDATE_RE = re.compile(r"^Plan\s+update:?\s*$", re.IGNORECASE)
_FILE_UPDATE_RE = re.compile(r"^file\s+update:?\s*$", re.IGNORECASE)
_PLAN_BULLET_RE = re.compile(r"^\s+[→•✓✗➤►▶]")
_FILE_OP_RE     = re.compile(r"^([MDAmda])\s+(.+?)\s*$")
_DIFF_LINE_RE   = re.compile(r"^diff --git|^index |^---\s+[ab]/|^\+\+\+\s+[ab]/|^@@|^[+\- ]")
_TOKEN_COUNT_RE = re.compile(r"^[\d,]+$")
_PENDING_EXEC_MAX_LINES = 48


class CodexRunner(BaseCLIRunner):
    """
    Invokes `codex exec` in non-interactive mode via PTY.

    First run (no session_id):
      codex exec --skip-git-repo-check --color never [-s workspace-write | --full-auto] -

    Resume (session_id from previous run):
      codex exec resume <session_id> -
      ("-" reads new prompt from stdin; --ephemeral removed so sessions persist)

    Session ID:
      Codex prints it in the PTY header. We parse it with _SESSION_RE and yield
      it via SESSION_PREFIX (\x03) so the orchestrator can save it to DB.

    Approval handling:
      suggest-only: on_approval callback is invoked.
      full-auto:    --full-auto bypasses approvals inside the subprocess.
    """

    agent_name = "codex"

    def __init__(self, system_prompt: str, tools_mode: str = DEFAULT_TOOLS_MODE,
                 session_id: str | None = None):
        self.system_prompt     = system_prompt
        self.tools_mode        = tools_mode
        self.resume_session_id = session_id

    def build_command(self) -> list[str]:
        extra = shlex.split(os.environ.get("CODEX_EXTRA_FLAGS", ""))
        if self.resume_session_id:
            # Resume uses a different subcommand; "-" reads new prompt from stdin.
            # "--color never" and sandbox policy must come BEFORE "resume" subcommand.
            cmd = [
                CODEX_BIN, "exec",
                "--skip-git-repo-check",
                "--color", "never",
            ]
            if self.tools_mode == "full-auto":
                cmd.append("--full-auto")
            else:
                # workspace-write preserves write access on resumed sessions
                cmd += ["-s", "workspace-write"]
            cmd.append("resume")
            if extra:
                # Resume has its own option surface (`codex exec resume --help`);
                # keep extra flags after the subcommand so resume-only flags work.
                cmd.extend(extra)
            cmd += [self.resume_session_id, "-"]
        else:
            # First run — sessions saved to disk (no --ephemeral) so resume works
            cmd = [
                CODEX_BIN, "exec",
                "--skip-git-repo-check",
                "--color", "never",
            ]
            if self.tools_mode == "full-auto":
                cmd.append("--full-auto")
            else:
                cmd += ["-s", "workspace-write"]
            if extra:
                cmd.extend(extra)
            cmd.append("-")  # read prompt from stdin — LAST argument
        return cmd

    def _build_prompt(self, user_input: str) -> str:
        if self.resume_session_id:
            # On resume, system_prompt is already in the session
            return user_input
        return (
            f"<s>\n{self.system_prompt}\n</s>\n\n"
            f"<input>\n{user_input}\n</input>"
        )

    async def stream(self, prompt: str):
        """
        Codex PTY transcript structure:
          1. Session header (version, workdir, session_id, …, --------)
             → parse session_id, yield via SESSION_PREFIX
          2. 'user' + echoed prompt
          3. MCP startup messages
          4. 'thinking' marker + reasoning lines  → yield with THINKING_PREFIX
          5. 'codex' marker                       → start yielding real response
          6. Actual response
          7. 'tokens used' + count                → stop; rest is exact duplicate
        """
        found_codex        = False
        found_end          = False
        in_thinking        = False
        saw_thinking       = False
        in_header          = True
        pending_usage      = False
        pending_usage_count: str | None = None
        sep_count          = 0   # count "--------" separators; header ends after 2nd
        in_exec            = False   # F1: inside exec tool block (command + output)
        exec_hdr_done      = False   # F1: already emitted the command preview line
        exec_completed     = False   # F1: saw completion signal inside exec block
        pending_exec             = False   # "exec" on boundary, waiting for confirmation
        pending_exec_buf: list[str] = []   # ALL lines buffered since "exec" (incl. "exec" itself)
        _at_block_boundary   = False   # True right after "codex" marker; exec valid only here
        in_plan_update       = False   # 5.7: inside "Plan update" section — drain as thinking
        in_file_update       = False   # 5.7: inside "file update" section — drain
        file_update_is_full  = False   # 5.7: True = Format A (D /path, full file content)
        file_update_path     = ""      # 5.7: current file path being updated
        line_buf           = ""
        response_line_set: set[str] = set()

        def _remember_response_line(text: str) -> None:
            clean = text.strip()
            if clean:
                response_line_set.add(clean)

        async for chunk in super().stream(self._build_prompt(prompt)):
            line_buf += chunk

            while "\n" in line_buf:
                line, line_buf = line_buf.split("\n", 1)
                stripped = line.strip()

                # Parse session_id from PTY header (between the two "--------" lines)
                if in_header:
                    m = _SESSION_RE.match(line.strip())
                    if m:
                        yield SESSION_PREFIX + m.group(1)
                    if line.strip().startswith("---"):
                        sep_count += 1
                        if sep_count >= 2:
                            in_header = False

                if found_end:
                    continue  # Drain duplicate section silently

                if pending_usage_count is not None:
                    if not stripped:
                        continue
                    if stripped in response_line_set:
                        yield USAGE_PREFIX + f"~{pending_usage_count} tok"
                        pending_usage_count = None
                        found_end = True
                        continue
                    yield "tokens used\n"
                    _remember_response_line("tokens used")
                    yield pending_usage_count + "\n"
                    _remember_response_line(pending_usage_count)
                    pending_usage_count = None

                if pending_usage:
                    if _TOKEN_COUNT_RE.fullmatch(stripped):
                        pending_usage = False
                        pending_usage_count = stripped
                        continue
                    yield "tokens used\n"
                    _remember_response_line("tokens used")
                    pending_usage = False

                # 4.2А: approval event echo — display-only, never part of response body
                if found_codex and _APPROVAL_EVENT_RE.match(stripped):
                    yield THINKING_PREFIX + stripped + "\n"
                    continue

                if not found_codex:
                    if stripped == "codex" and not in_header:
                        found_codex        = True
                        _at_block_boundary = True   # exec valid on the very next non-blank line
                        in_thinking        = False
                        in_header          = False
                        in_exec            = False
                        exec_hdr_done      = False
                    elif stripped == "thinking":
                        in_thinking = True
                        in_header   = False
                    elif in_thinking and stripped:
                        if not all(c == "." for c in stripped):
                            if not _NOISE_RE.search(stripped):
                                yield THINKING_PREFIX + line + "\n"
                    elif not in_header and _EXEC_COMPLETE_RE.search(line) and stripped:
                        # Pre-codex exec completion — show in activity so the user sees
                        # what Codex is doing before the first "codex" boundary marker.
                        yield THINKING_PREFIX + f"🔧 {stripped[:120]}\n"
                    continue

                # === 5.7: Plan/file update block detection — FIRST, before other handlers ===
                # But only outside exec states: command output may legitimately contain
                # lines like "Plan update:" / "file update:" and must stay hidden
                # inside the tool block instead of switching parser modes mid-exec.
                if (
                    _at_block_boundary
                    and not found_end
                    and not pending_exec
                    and not in_exec
                    and not in_plan_update
                    and not in_file_update
                ):
                    if _PLAN_UPDATE_RE.match(stripped):
                        in_plan_update = True; in_file_update = False; file_update_is_full = False
                        continue
                    if _FILE_UPDATE_RE.match(stripped):
                        in_file_update = True; in_plan_update = False
                        file_update_is_full = False; file_update_path = ""
                        continue

                # === Plan update: yield bullets as thinking, exit on first non-bullet ===
                if in_plan_update:
                    if _PLAN_BULLET_RE.match(line):
                        bullet_clean = stripped.lstrip("→•✓✗➤►▶ ").strip()
                        yield THINKING_PREFIX + f"📋 {bullet_clean[:120]}\n"
                    elif stripped == "codex":
                        # "codex" marker ends plan_update — treat as block boundary, don't yield
                        in_plan_update = False
                        _at_block_boundary = True
                    else:
                        in_plan_update = False
                        _at_block_boundary = False  # narrative line after bullets resets boundary
                        if stripped:
                            yield line + "\n"
                            _remember_response_line(line)
                    continue

                # === File update: drain contents ===
                if in_file_update:
                    # PTY terminators first (so "tokens used" is not yielded as text)
                    if stripped == "tokens used":
                        in_file_update = False; file_update_is_full = False
                        pending_usage = True
                        continue
                    if stripped == "codex":
                        in_file_update = False; file_update_is_full = False
                        _at_block_boundary = True  # "codex" is a block boundary marker
                        continue
                    # Format A: first operation line (D /path, M /path, A /path)
                    m_file_op = _FILE_OP_RE.match(stripped)
                    if not file_update_path and m_file_op:
                        op_char = m_file_op.group(1).upper()
                        op_name = {"M": "modify", "D": "delete+recreate", "A": "add"}.get(op_char, "update")
                        file_update_path = m_file_op.group(2).strip()
                        file_update_is_full = (op_char == "D")
                        short_path = file_update_path.rsplit("/", 1)[-1]
                        yield THINKING_PREFIX + f"📝 {op_name}: {short_path}\n"
                        continue
                    # Format A (full file) — drain all content
                    if file_update_is_full:
                        continue
                    # Format B (diff) — drain diff lines and blank lines
                    if _DIFF_LINE_RE.match(line) or not stripped:
                        continue
                    # Non-diff line → exit file_update, yield the line (e.g. narrative text)
                    in_file_update = False; file_update_is_full = False; file_update_path = ""
                    _at_block_boundary = False  # narrative line after file update resets boundary
                    if stripped:
                        yield line + "\n"
                        _remember_response_line(line)
                    continue

                # pending_exec state: "exec" seen on boundary, buffer until we know if it's real
                if pending_exec:
                    if _EXEC_COMPLETE_RE.search(line):
                        # Confirmed: real exec tool-block — emit buffered content as thinking
                        yield THINKING_PREFIX + "🔧 exec\n"
                        # Second element in buf (index 1) is the command line (index 0 = "exec")
                        if len(pending_exec_buf) > 1:
                            cmd_line = pending_exec_buf[1].strip()
                            cmd_preview = cmd_line[:120] + ("…" if len(cmd_line) > 120 else "")
                            yield THINKING_PREFIX + f"  → {cmd_preview}\n"
                        yield THINKING_PREFIX + f"  ✓ {stripped[:80]}\n"
                        pending_exec    = False
                        pending_exec_buf = []
                        in_exec         = True
                        exec_completed  = True
                        exec_hdr_done   = True
                        continue
                    elif stripped == "tokens used":
                        # Not confirmed — flush buffered lines as regular response text
                        for pl in pending_exec_buf:
                            yield pl + "\n"
                            _remember_response_line(pl)
                        pending_exec     = False
                        pending_exec_buf = []
                        pending_usage = True
                        continue
                    else:
                        # Buffer everything (blank lines, command, output) until resolution
                        pending_exec_buf.append(line)
                        # Safety valve: a real exec block can emit arbitrarily large output
                        # before the completion line appears. After enough buffered lines,
                        # prefer bounded memory over perfect false-positive recovery.
                        if len(pending_exec_buf) > _PENDING_EXEC_MAX_LINES:
                            yield THINKING_PREFIX + "🔧 exec\n"
                            if len(pending_exec_buf) > 1:
                                cmd_line = pending_exec_buf[1].strip()
                                cmd_preview = cmd_line[:120] + ("…" if len(cmd_line) > 120 else "")
                                yield THINKING_PREFIX + f"  → {cmd_preview}\n"
                            pending_exec     = False
                            pending_exec_buf = []
                            in_exec          = True
                            exec_completed   = False
                            exec_hdr_done    = True
                        continue

                # exec marker — начало tool-блока.
                # _EXEC_COMPLETE_RE now requires digits+unit so false positives are rare;
                # removing the _at_block_boundary guard ensures exec blocks after narrative
                # text are still detected (Codex emits exec anywhere in its response).
                if stripped == "exec":
                    if not pending_exec and not in_exec:
                        pending_exec       = True
                        pending_exec_buf   = ["exec"]   # seed buffer with "exec"
                        _at_block_boundary = False
                        continue   # НЕ входим в in_exec сразу
                    # else: "exec" in narrative text — fall through to yield
                    _at_block_boundary = False

                # codex marker внутри ответа — конец tool-блока или block boundary marker
                if stripped == "codex":
                    if in_exec:
                        if exec_completed:
                            in_exec            = False
                            exec_hdr_done      = False
                            exec_completed     = False
                            _at_block_boundary = True  # exec valid again after block ends
                        # else: "codex" строка в exec-output до completion — дренировать молча
                        continue
                    else:
                        # bare "codex" = block boundary marker — don't yield
                        _at_block_boundary = True
                        continue

                if stripped == "tokens used":
                    pending_usage = True
                    continue

                if stripped and all(c == "." for c in stripped):
                    continue

                # exec block content: показываем только команду, остальное дренируем
                if in_exec:
                    if not exec_hdr_done:
                        cmd_preview = stripped[:120] + ("…" if len(stripped) > 120 else "")
                        yield THINKING_PREFIX + f"  → {cmd_preview}\n"
                        exec_hdr_done = True
                    elif _EXEC_COMPLETE_RE.search(line):
                        exec_completed = True
                        yield THINKING_PREFIX + f"  ✓ {stripped[:80]}\n"
                    # остальные строки exec output — дренируем молча
                    continue

                # Skip leading blank line right after a "codex" boundary marker (LOW fix).
                # Non-empty lines reset _at_block_boundary so only one blank is suppressed.
                if _at_block_boundary and not stripped:
                    continue
                if stripped:
                    _at_block_boundary = False

                yield line + "\n"
                _remember_response_line(line)

        # Flush pending_exec buf as text if stream ended without success confirmation
        if pending_exec and found_codex and not found_end:
            for pl in pending_exec_buf:
                yield pl + "\n"
                _remember_response_line(pl)

        if pending_usage:
            yield "tokens used\n"
        if pending_usage_count is not None:
            yield "tokens used\n"
            yield pending_usage_count + "\n"

        # Flush final fragment if any (only if not inside an exec block)
        if line_buf and found_codex and not found_end and not in_exec and not pending_exec:
            stripped = line_buf.strip()
            if not (stripped and all(c == "." for c in stripped)):
                yield line_buf

import json
import os
import shlex
import uuid

from config import CLAUDE_BIN
from runners.base import BaseCLIRunner

# Sentinel prefix for reasoning/thinking content (display-only, not saved to DB).
_THINKING_PREFIX = "\x01"
# Sentinel prefix for usage/cost info (display-only, not saved to DB).
_USAGE_PREFIX = "\x02"


class ClaudeRunner(BaseCLIRunner):
    """
    Invokes `claude` CLI in non-interactive mode. Prompt via stdin.

    First run:
      --session-id <uuid>      we generate the UUID ourselves
      --system-prompt "..."    system prompt as a flag (cleaner than stdin wrapping)
      --permission-mode <mode> from CLAUDE_PERMISSION_MODE env var

    Subsequent runs (resume):
      --resume <uuid>          reuse the session — history already in claude's session
      --permission-mode <mode>

    use_pty_stdout = True: PIPE stdin + PTY stdout prevents Node.js block-buffering.
    """

    use_pty        = False
    use_pty_stdout = True
    agent_name     = "claude"

    def __init__(self, system_prompt: str, session_id: str | None = None):
        self.system_prompt = system_prompt
        if session_id:
            self.claude_session_id = session_id
            self._is_resume = True
        else:
            self.claude_session_id = str(uuid.uuid4())
            self._is_resume = False

    def get_session_id(self) -> str:
        return self.claude_session_id

    def build_command(self) -> list[str]:
        # NOTE (intentional design): Claude always runs with bypassPermissions.
        # Reason 1: `claude --print` requires non-TTY stdin; stdin is closed after
        #   delivering the prompt, so we cannot write approval answers back.
        # Reason 2: In --print mode Claude outputs JSONL events, not [y/n] text;
        #   _APPROVAL_RE does not apply here.
        # Reason 3: Autonomous agent workflow — Claude is scoped to the working
        #   directory via --add-dir; that is the security boundary.
        # See README.md → Security Notes → Agent permission asymmetry.
        perm_mode = os.environ.get("CLAUDE_PERMISSION_MODE", "bypassPermissions")
        cwd = os.getcwd()

        if self._is_resume:
            cmd = [
                CLAUDE_BIN, "--print", "--verbose",
                "--output-format", "stream-json",
                "--include-partial-messages",
                "--resume", self.claude_session_id,
                "--permission-mode", perm_mode,
                "--add-dir", cwd,
            ]
        else:
            cmd = [
                CLAUDE_BIN, "--print", "--verbose",
                "--output-format", "stream-json",
                "--include-partial-messages",
                "--session-id", self.claude_session_id,
                "--system-prompt", self.system_prompt,
                "--permission-mode", perm_mode,
                "--add-dir", cwd,
            ]

        extra = shlex.split(os.environ.get("CLAUDE_EXTRA_FLAGS", ""))
        if extra:
            cmd.extend(extra)
        return cmd

    def _build_prompt(self, user_input: str) -> str:
        # On first run: system_prompt is passed via --system-prompt flag; stdin = user msg.
        # On resume: session already contains system_prompt; stdin = user msg only.
        return user_input

    @staticmethod
    def _unwrap(event: dict) -> dict:
        """Unwrap stream_event envelope from --include-partial-messages."""
        if event.get("type") == "stream_event":
            return event.get("event", event)
        return event

    async def stream(self, prompt: str):
        line_buf  = ""
        saw_delta = False

        async for chunk in super().stream(self._build_prompt(prompt)):
            line_buf += chunk

            while "\n" in line_buf:
                line, line_buf = line_buf.split("\n", 1)
                line = line.strip()
                if not line:
                    continue
                try:
                    raw   = json.loads(line)
                    event = self._unwrap(raw)
                    etype = event.get("type", "")

                    if etype == "content_block_start":
                        block = event.get("content_block", {})
                        if block.get("type") == "tool_use":
                            yield _THINKING_PREFIX + f"🔧 {block.get('name', '?')}\n"

                    elif etype == "content_block_delta":
                        delta = event.get("delta", {})
                        dtype = delta.get("type", "")

                        if dtype == "text_delta":
                            text = delta.get("text", "")
                            if text:
                                saw_delta = True
                                yield text

                        elif dtype == "thinking_delta":
                            t = delta.get("thinking", "")
                            if t:
                                yield _THINKING_PREFIX + t

                    elif etype == "tool_result":
                        content = event.get("content", "")
                        if isinstance(content, list):
                            for item in content:
                                if item.get("type") == "text":
                                    yield _THINKING_PREFIX + f"  ✓ {item['text'][:80]}\n"
                        elif isinstance(content, str) and content:
                            yield _THINKING_PREFIX + f"  ✓ {content[:80]}\n"

                    elif etype == "result":
                        if not saw_delta:
                            result = raw.get("result", "") or event.get("result", "")
                            if result:
                                yield result
                        usage   = event.get("usage") or raw.get("usage") or {}
                        # Real input = cache_creation + cache_read.
                        # usage.input_tokens in v2.1.71 = num_turns, not real tokens.
                        cache_create = usage.get("cache_creation_input_tokens", 0)
                        cache_read   = usage.get("cache_read_input_tokens", 0)
                        in_tok  = cache_create + cache_read
                        out_tok = usage.get("output_tokens", 0)
                        # Use explicit None-check so that a real cost of 0.0 is not
                        # skipped by `or` (which treats 0.0 as falsy and would fall
                        # through to a wrong field, e.g. cost_usd=5.0 instead of 0.0).
                        _c = event.get("total_cost_usd")
                        if _c is None:
                            _c = event.get("cost_usd")
                        if _c is None:
                            _c = raw.get("total_cost_usd")
                        cost    = _c if _c is not None else 0.0
                        dur_ms  = event.get("duration_ms") or raw.get("duration_ms") or 0
                        parts: list[str] = []
                        if in_tok or out_tok:
                            parts.append(f"↑{in_tok:,} ↓{out_tok:,}")
                        if cost:
                            parts.append(f"${cost:.4f}")
                        if dur_ms:
                            parts.append(f"{dur_ms / 1000:.1f}s")
                        if parts:
                            yield _USAGE_PREFIX + " ".join(parts)

                except (json.JSONDecodeError, KeyError, TypeError):
                    pass

        # Flush remaining buffer
        if line_buf.strip():
            try:
                raw   = json.loads(line_buf.strip())
                event = self._unwrap(raw)
                if event.get("type") == "result":
                    if not saw_delta:
                        result = raw.get("result", "") or event.get("result", "")
                        if result:
                            yield result
                    usage   = event.get("usage") or raw.get("usage") or {}
                    cache_create = usage.get("cache_creation_input_tokens", 0)
                    cache_read   = usage.get("cache_read_input_tokens", 0)
                    in_tok  = cache_create + cache_read
                    out_tok = usage.get("output_tokens", 0)
                    # Explicit None-check (same fix as main loop above: 0.0 is falsy).
                    _c = event.get("total_cost_usd")
                    if _c is None:
                        _c = event.get("cost_usd")
                    if _c is None:
                        _c = raw.get("total_cost_usd")
                    cost    = _c if _c is not None else 0.0
                    dur_ms  = event.get("duration_ms") or raw.get("duration_ms") or 0
                    parts = []
                    if in_tok or out_tok:
                        parts.append(f"↑{in_tok:,} ↓{out_tok:,}")
                    if cost:
                        parts.append(f"${cost:.4f}")
                    if dur_ms:
                        parts.append(f"{dur_ms / 1000:.1f}s")
                    if parts:
                        yield _USAGE_PREFIX + " ".join(parts)
            except (json.JSONDecodeError, KeyError, TypeError):
                pass

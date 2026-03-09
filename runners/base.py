import asyncio
import codecs
import fcntl
import os
import pty
import re
import struct
import termios
from typing import AsyncGenerator, Callable, Awaitable

from config import AGENT_TIMEOUT

# Strip ANSI / VT100 escape sequences from PTY output
_ANSI_RE = re.compile(
    rb"\x1b(?:"
    rb"[@-Z\\-_]"                          # Fe 2-char sequences
    rb"|\[[0-?]*[ -/]*[@-~]"               # CSI (colors, cursor, etc.)
    rb"|\][^\x07\x1b]*(?:\x07|\x1b\\)"     # OSC (terminal title, etc.)
    rb")"
)

# Patterns indicating the subprocess is waiting for human approval.
# Anchored to end-of-line (with optional trailing colon/space) so that
# [y/n] appearing in the middle of Codex's text output (e.g. markdown tables,
# command examples) does NOT trigger a false approval prompt.
_APPROVAL_RE = re.compile(
    r"\[y(?:/n)?(?:/a(?:lways)?)?(?:/s(?:kip)?)?\]\s*:?\s*$"
    r"|\(yes/no\)\s*:?\s*$"
    r"|press\s+enter\s+to\s+confirm\s*$"
    r"|ctrl\+c\s+to\s+cancel\s*$",
    re.IGNORECASE,
)

# Async callback: (agent_name, prompt_text) -> answer string ("y", "n", etc.)
ApprovalCallback = Callable[[str, str], Awaitable[str]]

_STDERR_RING = 2048


class BaseCLIRunner:
    """
    Async subprocess runner with two transport modes:

    use_pty = True  (default, used by CodexRunner)
        Runs the subprocess inside a pseudo-terminal (PTY).
        The process sees a real TTY → interactive approval prompts are possible.
        on_approval callback is invoked when a prompt is detected.

    use_pty = False (used by ClaudeRunner)
        Runs with PIPE for stdin/stdout/stderr.
        Required for `claude --print`, which checks isatty(stdin) and refuses
        to read stdin content when it detects a TTY.
        No interactive approval prompts expected in this mode.
    """

    use_pty:    bool = True
    agent_name: str  = "agent"
    on_approval: "ApprovalCallback | None" = None

    def build_command(self) -> list[str]:
        raise NotImplementedError

    async def _kill(self, proc: asyncio.subprocess.Process) -> None:
        try:
            proc.terminate()
            await asyncio.wait_for(proc.wait(), timeout=3.0)
        except (asyncio.TimeoutError, ProcessLookupError):
            try:
                proc.kill()
            except ProcessLookupError:
                pass

    async def _cleanup_start_failure(
        self,
        proc: asyncio.subprocess.Process,
        master_fd: int | None = None,
    ) -> None:
        stdin = getattr(proc, "stdin", None)
        if stdin is not None:
            try:
                stdin.close()
            except Exception:
                pass
        await self._kill(proc)
        if master_fd is not None:
            try:
                os.close(master_fd)
            except OSError:
                pass

    # ──────────────────────────────────────────────────────────────────────
    # Public entry point
    # ──────────────────────────────────────────────────────────────────────

    async def stream(self, prompt: str) -> AsyncGenerator[str, None]:
        if self.use_pty:
            async for chunk in self._stream_pty(prompt):
                yield chunk
        elif getattr(self, "use_pty_stdout", False):
            async for chunk in self._stream_hybrid(prompt):
                yield chunk
        else:
            async for chunk in self._stream_pipe(prompt):
                yield chunk

    # ──────────────────────────────────────────────────────────────────────
    # PTY transport  (Codex and any interactive CLI)
    # ──────────────────────────────────────────────────────────────────────

    async def _stream_pty(self, prompt: str) -> AsyncGenerator[str, None]:
        cmd = self.build_command()
        env = {k: v for k, v in os.environ.items() if k != "CLAUDECODE"}

        master_fd, slave_fd = pty.openpty()
        try:
            attrs = termios.tcgetattr(slave_fd)
            # Disable echo: prevents our writes from reappearing in our reads
            attrs[3] &= ~(termios.ECHO | termios.ECHOE | termios.ECHOK | termios.ECHONL)
            termios.tcsetattr(slave_fd, termios.TCSANOW, attrs)
            # Large window: prevents line-wrapping artifacts in agent output
            fcntl.ioctl(slave_fd, termios.TIOCSWINSZ,
                        struct.pack("HHHH", 50, 220, 0, 0))
        except (termios.error, OSError):
            pass

        # Non-blocking reads on master side (writes stay blocking for simplicity)
        fcntl.fcntl(master_fd, fcntl.F_SETFL,
                    fcntl.fcntl(master_fd, fcntl.F_GETFL) | os.O_NONBLOCK)

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                env=env,
            )
        except OSError as exc:
            try:
                os.close(slave_fd)
            except OSError:
                pass
            try:
                os.close(master_fd)
            except OSError:
                pass
            raise RuntimeError(
                f"[{self.__class__.__name__}] start failed: {exc}"
            ) from exc
        except Exception:
            try:
                os.close(slave_fd)
            except OSError:
                pass
            try:
                os.close(master_fd)
            except OSError:
                pass
            raise
        os.close(slave_fd)  # Parent no longer needs its copy of the slave

        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[bytes | None] = asyncio.Queue()

        def _on_readable() -> None:
            try:
                data = os.read(master_fd, 4096)
                queue.put_nowait(data if data else None)
                if not data:
                    loop.remove_reader(master_fd)
            except BlockingIOError:
                pass  # spurious wakeup — still registered, fires again when ready
            except OSError:
                # EIO: slave side closed (process exited normally)
                queue.put_nowait(None)
                try:
                    loop.remove_reader(master_fd)
                except Exception:
                    pass

        loop.add_reader(master_fd, _on_readable)

        # Deliver prompt then signal EOF in a thread executor to avoid blocking
        # the event loop if the prompt exceeds the PTY kernel buffer (~4–64 KB).
        # Scheduled after add_reader so the reader is registered before data flows.
        # os.dup() gives the write thread its own fd so the finally block can safely
        # close master_fd without causing OSError in the executor thread.
        encoded_prompt = prompt.encode("utf-8")
        write_fd = os.dup(master_fd)
        write_future: "asyncio.Future | None" = None

        def _write_all(fd: int, data: bytes) -> None:
            view = memoryview(data)
            while view:
                try:
                    written = os.write(fd, view)
                except InterruptedError:
                    continue
                if written <= 0:
                    raise OSError("short PTY write")
                view = view[written:]

        def _write_prompt(fd: int) -> None:
            try:
                _write_all(fd, encoded_prompt)
                _write_all(fd, b"\x04\x04")
            finally:
                try:
                    os.close(fd)
                except OSError:
                    pass

        try:
            write_future = loop.run_in_executor(None, _write_prompt, write_fd)
        except Exception:
            try:
                os.close(write_fd)
            except OSError:
                pass
            raise

        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        timeout = AGENT_TIMEOUT if AGENT_TIMEOUT > 0 else None
        end = (loop.time() + timeout) if timeout else None
        line_buf = ""
        # Rolling window of recent non-empty lines (≤3) for approval context.
        # Codex splits the question text and [y/n] across multiple lines, so
        # prompt_text passed to on_approval must include preceding lines.
        context_lines: list[str] = []

        def _approval_context(current: str) -> str:
            """Combine recent context lines + current line into one string."""
            parts = [ln for ln in context_lines[-3:] if ln.strip()]
            parts.append(current.strip())
            return "\n".join(parts)

        try:
            while True:
                if end is not None:
                    remaining = end - loop.time()
                    if remaining <= 0:
                        raise asyncio.TimeoutError()
                    raw = await asyncio.wait_for(queue.get(), timeout=remaining)
                else:
                    raw = await queue.get()

                if raw is None:
                    break  # EIO / EOF

                text = decoder.decode(_ANSI_RE.sub(b"", raw))
                if not text:
                    continue

                line_buf += text

                # Yield complete lines; detect approval prompts
                while "\n" in line_buf:
                    line, line_buf = line_buf.split("\n", 1)
                    line = line.rstrip("\r")
                    if _APPROVAL_RE.search(line):
                        ctx = _approval_context(line)
                        answer = await self._handle_approval(ctx, master_fd)
                        ctx_oneline = ctx.replace("\n", " ↵ ").strip()
                        yield f"\n[⚡ {self.agent_name}: {ctx_oneline} → {answer}]\n"
                        context_lines.clear()  # reset after handled approval
                    else:
                        yield line + "\n"
                        # Keep rolling window of recent non-empty lines
                        if line.strip():
                            context_lines.append(line)
                            if len(context_lines) > 5:
                                context_lines.pop(0)

                # Unterminated line already containing an approval pattern
                if _APPROVAL_RE.search(line_buf):
                    ctx = _approval_context(line_buf)
                    answer = await self._handle_approval(ctx, master_fd)
                    ctx_oneline = ctx.replace("\n", " ↵ ").strip()
                    yield f"\n[⚡ {self.agent_name}: {ctx_oneline} → {answer}]\n"
                    context_lines.clear()
                    line_buf = ""

            tail = decoder.decode(b"", final=True)
            line_buf += tail
            if line_buf.strip():
                yield line_buf

        except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
            await self._kill(proc)
            kind = "Timeout" if isinstance(exc, asyncio.TimeoutError) else "Cancelled"
            raise RuntimeError(
                f"[{self.__class__.__name__}] {kind} after {timeout}s"
            ) from exc
        finally:
            loop.remove_reader(master_fd)
            try:
                os.close(master_fd)
            except OSError:
                pass
            await proc.wait()
            # write_future is NOT awaited here: on the error/cancel path the write
            # thread owns write_fd (a dup) and will close it in its own finally.

        # Success path: surface any write error that would indicate a lost prompt.
        if write_future is not None:
            try:
                await asyncio.wait_for(asyncio.shield(write_future), timeout=1.0)
            except asyncio.TimeoutError as exc:
                raise RuntimeError(
                    "[BaseCLIRunner] PTY write did not finish in time"
                ) from exc
            except Exception as exc:
                raise RuntimeError(
                    f"[BaseCLIRunner] PTY write failed: {exc}"
                ) from exc

        if proc.returncode not in (0, None):
            raise RuntimeError(
                f"[{self.__class__.__name__}] exit {proc.returncode}"
            )

    async def _handle_approval(self, prompt_text: str, master_fd: int) -> str:
        """Dispatch to on_approval callback or auto-approve. Writes response to PTY."""
        answer = await self.on_approval(self.agent_name, prompt_text) \
            if self.on_approval else "y"
        os.write(master_fd, (answer + "\n").encode("utf-8"))
        return answer if answer else "<Enter>"

    # ──────────────────────────────────────────────────────────────────────
    # Hybrid transport  (PIPE stdin + PTY stdout)
    # Used by ClaudeRunner: claude --print requires non-TTY stdin, but
    # stdout via PIPE causes Node.js to block-buffer output until EOF.
    # Giving Node.js a PTY for stdout makes it write immediately (line mode).
    # ──────────────────────────────────────────────────────────────────────

    async def _stream_hybrid(self, prompt: str) -> AsyncGenerator[str, None]:
        """
        PIPE stdin + PTY stdout.

        WHY approval is NOT supported here:
          `--print` mode requires stdin EOF before Claude starts processing.
          We must call proc.stdin.close() immediately after writing the prompt.
          Once stdin is closed we cannot write approval answers back.
          Additionally, Claude outputs events in stream-json (JSONL) format, so
          permission requests appear as JSON objects, not as [y/n] text patterns
          that _APPROVAL_RE matches. Approval for ClaudeRunner requires a
          fundamentally different transport (e.g. full PTY or named-pipe setup).
          With the default CLAUDE_PERMISSION_MODE=bypassPermissions, Claude never
          generates permission requests anyway — this is the correct mode for
          non-interactive `--print` usage.
        """
        cmd = self.build_command()
        env = {k: v for k, v in os.environ.items() if k != "CLAUDECODE"}

        master_fd, slave_fd = pty.openpty()
        try:
            # Wide window so agent output doesn't wrap inside the PTY
            fcntl.ioctl(slave_fd, termios.TIOCSWINSZ,
                        struct.pack("HHHH", 50, 220, 0, 0))
            # Disable echo — we are not writing to the PTY stdin side
            attrs = termios.tcgetattr(slave_fd)
            attrs[3] &= ~(termios.ECHO | termios.ECHOE | termios.ECHOK | termios.ECHONL)
            termios.tcsetattr(slave_fd, termios.TCSANOW, attrs)
        except (termios.error, OSError):
            pass

        fcntl.fcntl(master_fd, fcntl.F_SETFL,
                    fcntl.fcntl(master_fd, fcntl.F_GETFL) | os.O_NONBLOCK)

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE,   # PIPE stdin (claude --print needs non-TTY)
                stdout=slave_fd,                  # PTY slave stdout (forces immediate output)
                stderr=slave_fd,                  # PTY slave stderr
                env=env,
            )
        except OSError as exc:
            try:
                os.close(slave_fd)
            except OSError:
                pass
            try:
                os.close(master_fd)
            except OSError:
                pass
            raise RuntimeError(
                f"[{self.__class__.__name__}] start failed: {exc}"
            ) from exc
        except Exception:
            try:
                os.close(slave_fd)
            except OSError:
                pass
            try:
                os.close(master_fd)
            except OSError:
                pass
            raise
        os.close(slave_fd)

        # Write prompt via PIPE stdin then close (signals EOF so Claude starts).
        # BrokenPipeError / ConnectionResetError can occur if the process exits
        # abnormally before reading stdin (e.g. immediate startup failure).
        # Wrap as RuntimeError so _run_agent can convert it to AgentRunError.
        try:
            proc.stdin.write(prompt.encode("utf-8"))
            await proc.stdin.drain()
            proc.stdin.close()
        except OSError as exc:
            await self._cleanup_start_failure(proc, master_fd)
            raise RuntimeError(
                f"[{self.__class__.__name__}] stdin write failed: {exc}"
            ) from exc

        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[bytes | None] = asyncio.Queue()

        def _on_readable() -> None:
            try:
                data = os.read(master_fd, 4096)
                queue.put_nowait(data if data else None)
                if not data:
                    loop.remove_reader(master_fd)
            except BlockingIOError:
                pass
            except OSError:
                queue.put_nowait(None)
                try:
                    loop.remove_reader(master_fd)
                except Exception:
                    pass

        loop.add_reader(master_fd, _on_readable)

        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        timeout = AGENT_TIMEOUT if AGENT_TIMEOUT > 0 else None
        end = (loop.time() + timeout) if timeout else None

        try:
            while True:
                if end is not None:
                    remaining = end - loop.time()
                    if remaining <= 0:
                        raise asyncio.TimeoutError()
                    raw = await asyncio.wait_for(queue.get(), timeout=remaining)
                else:
                    raw = await queue.get()

                if raw is None:
                    break

                text = decoder.decode(_ANSI_RE.sub(b"", raw))
                if text:
                    yield text

            final = decoder.decode(b"", final=True)
            if final:
                yield final

        except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
            await self._kill(proc)
            kind = "Timeout" if isinstance(exc, asyncio.TimeoutError) else "Cancelled"
            raise RuntimeError(
                f"[{self.__class__.__name__}] {kind} after {timeout}s"
            ) from exc
        finally:
            loop.remove_reader(master_fd)
            try:
                os.close(master_fd)
            except OSError:
                pass
            await proc.wait()

        if proc.returncode not in (0, None):
            raise RuntimeError(
                f"[{self.__class__.__name__}] exit {proc.returncode}"
            )

    # ──────────────────────────────────────────────────────────────────────
    # PIPE transport  (Claude --print requires non-TTY stdin)
    # ──────────────────────────────────────────────────────────────────────

    async def _stream_pipe(self, prompt: str) -> AsyncGenerator[str, None]:
        cmd = self.build_command()
        env = {k: v for k, v in os.environ.items() if k != "CLAUDECODE"}

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
        except OSError as exc:
            raise RuntimeError(
                f"[{self.__class__.__name__}] start failed: {exc}"
            ) from exc

        try:
            proc.stdin.write(prompt.encode("utf-8"))
            await proc.stdin.drain()
            proc.stdin.close()
        except OSError as exc:
            await self._cleanup_start_failure(proc)
            raise RuntimeError(
                f"[{self.__class__.__name__}] stdin write failed: {exc}"
            ) from exc

        stderr_ring = bytearray()

        async def _drain_stderr() -> None:
            while True:
                chunk = await proc.stderr.read(512)
                if not chunk:
                    break
                stderr_ring.extend(chunk)
                if len(stderr_ring) > _STDERR_RING:
                    del stderr_ring[: len(stderr_ring) - _STDERR_RING]

        stderr_task = asyncio.create_task(_drain_stderr())
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        timeout = AGENT_TIMEOUT if AGENT_TIMEOUT > 0 else None

        try:
            loop = asyncio.get_running_loop()
            end = (loop.time() + timeout) if timeout else None

            while True:
                if end is not None:
                    remaining = end - loop.time()
                    if remaining <= 0:
                        raise asyncio.TimeoutError()
                    chunk = await asyncio.wait_for(
                        proc.stdout.read(256), timeout=remaining
                    )
                else:
                    chunk = await proc.stdout.read(256)

                if not chunk:
                    break
                yield decoder.decode(chunk)

            final = decoder.decode(b"", final=True)
            if final:
                yield final

        except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
            await self._kill(proc)
            await stderr_task
            kind = "Timeout" if isinstance(exc, asyncio.TimeoutError) else "Cancelled"
            raise RuntimeError(
                f"[{self.__class__.__name__}] {kind} after {timeout}s"
            ) from exc
        finally:
            await proc.wait()
            await stderr_task

        if proc.returncode not in (0, None):
            raise RuntimeError(
                f"[{self.__class__.__name__}] exit {proc.returncode}: "
                f"{bytes(stderr_ring).decode(errors='replace')}"
            )

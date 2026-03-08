import atexit
import asyncio
import os
import uuid
import typer
from rich.markup import escape as markup_escape
from rich.prompt import Prompt, IntPrompt
from rich.console import Console

# Enable GNU readline for input() — arrow-key cursor navigation, history, etc.
# Without this explicit initialisation some terminals emit raw escape sequences
# (e.g. "[A", "[D") instead of performing cursor movement.
try:
    import readline as _readline  # noqa: F401
    # Bind both xterm-style (\e[X) and VT100 application-cursor (\eOX) sequences
    # so arrow keys work regardless of the terminal's cursor-key mode.
    _readline.parse_and_bind(r'"\e[A": previous-history')
    _readline.parse_and_bind(r'"\e[B": next-history')
    _readline.parse_and_bind(r'"\e[C": forward-char')
    _readline.parse_and_bind(r'"\e[D": backward-char')
    _readline.parse_and_bind(r'"\eOA": previous-history')
    _readline.parse_and_bind(r'"\eOB": next-history')
    _readline.parse_and_bind(r'"\eOC": forward-char')
    _readline.parse_and_bind(r'"\eOD": backward-char')
except ImportError:
    pass

from config import ROLES, ROLE_NAMES, DEFAULT_TOOLS_MODE, DB_PATH
from db.manager import DBManager
from engine.orchestrator import run_consensus_loop, collect_env_meta
from ui.terminal import print_sessions_table, print_question_history

app     = typer.Typer(help="Consensus Engine — Claude Code ↔ Codex CLI orchestrator")
console = Console()
DB_PATH.parent.mkdir(exist_ok=True)
db      = DBManager(str(DB_PATH))
atexit.register(db.close)


def _check_privileges() -> None:
    if os.geteuid() == 0:
        console.print(
            "[bold red]⚠  WARNING: запуск от root.[/bold red] "
            "Codex наследует привилегии без ограничений sandbox.\n"
            "Рекомендуется: [cyan]su <user> -c 'python main.py ask <id>'[/cyan]"
        )


def _resolve_session_id(prefix: str) -> str:
    matches = [
        s["id"] for s in db.list_sessions()
        if s["id"] == prefix or s["id"].startswith(prefix)
    ]
    if not matches:
        console.print(f"[red]Session not found: {markup_escape(prefix)}[/red]")
        raise typer.Exit(1)
    if len(matches) > 1:
        console.print(
            f"[red]Ambiguous prefix '{markup_escape(prefix)}' matches {len(matches)} sessions:[/red]"
        )
        for sid in matches:
            console.print(f"  {sid}")
        console.print("[red]Provide a longer prefix or full UUID.[/red]")
        raise typer.Exit(1)
    return matches[0]


@app.command("init")
def cmd_init():
    """Initialize a new agent interaction session."""
    console.print("[bold]Session name:[/bold] ", end="")
    name = input().strip()
    if not name:
        console.print("[red]Session name cannot be empty.[/red]")
        raise typer.Exit(1)

    console.print("\n[bold]Available roles:[/bold]")
    for i, r in enumerate(ROLE_NAMES, 1):
        console.print(f"  {i}. {r}")

    choice = IntPrompt.ask("Select role", default=1)
    if not (1 <= choice <= len(ROLE_NAMES)):
        console.print("[red]Invalid choice[/red]")
        raise typer.Exit(1)

    role_key   = ROLE_NAMES[choice - 1]
    session_id = str(uuid.uuid4())

    with console.status("[dim]Checking claude/codex versions…[/dim]"):
        meta = collect_env_meta()

    db.create_session(
        session_id=session_id,
        name=name,
        role_key=role_key,
        role_claude=ROLES[role_key]["claude"],
        role_codex=ROLES[role_key]["codex"],
        meta=meta,
    )
    console.print(
        f"\n[green]Session created[/green]: {session_id[:8]}…  "
        f"| Role: [bold]{role_key}[/bold]"
    )
    console.print(f"Full ID: {session_id}")
    console.print(
        f"[dim]claude={markup_escape(str(meta.get('claude_version','?')))}  "
        f"codex={markup_escape(str(meta.get('codex_version','?')))}  "
        f"py={markup_escape(str(meta.get('python','?')))}[/dim]"
    )


@app.command("sessions")
def cmd_sessions():
    """List all sessions."""
    print_sessions_table(db.list_sessions())


@app.command("ask")
def cmd_ask(
    session_id: str = typer.Argument(..., help="Session ID or 8-char prefix"),
    tools: str = typer.Option(
        DEFAULT_TOOLS_MODE,
        "--tools",
        help=f"Codex tool mode: suggest-only | full-auto (default: {DEFAULT_TOOLS_MODE})",
    ),
):
    """Start a consensus reasoning loop for a question."""
    _check_privileges()
    if tools not in ("suggest-only", "full-auto"):
        console.print("[red]--tools must be 'suggest-only' or 'full-auto'[/red]")
        raise typer.Exit(1)

    full_id = _resolve_session_id(session_id)
    session = db.get_session(full_id)

    console.print(
        "[bold]Question[/bold] "
        "[dim](multiline OK — enter an empty line to finish):[/dim]"
    )
    question_lines: list[str] = []
    while True:
        try:
            line = input()
        except EOFError:
            break
        if not question_lines and not line.strip():
            continue  # skip leading blank lines
        if not line and question_lines:
            break     # empty line after content = done
        question_lines.append(line)
    question = "\n".join(question_lines).strip()
    if not question:
        console.print("[red]Question cannot be empty.[/red]")
        raise typer.Exit(1)

    first_agent = Prompt.ask("Who goes first?", choices=["claude", "codex"], default="claude")
    max_iter    = IntPrompt.ask(
        "Max iterations (0 = unlimited, not recommended)", default=5
    )

    if max_iter < 0:
        console.print("[red]Iterations must be ≥ 0[/red]")
        raise typer.Exit(1)

    if max_iter == 0:
        console.print(
            "[bold yellow]⚠  WARNING: unlimited iterations selected. "
            "Each iteration costs ~$1–3 per agent. "
            "Consider setting AGENT_TIMEOUT in .env as a safety net.[/bold yellow]"
        )

    question_id = db.save_question(
        session_id=full_id,
        question=question,
        first_agent=first_agent,
        max_iterations=max_iter,
        tools_mode=tools,
    )

    console.print(
        f"\n[bold]Consensus loop[/bold] | "
        f"[cyan]{markup_escape(str(session['name']))}[/cyan] | "
        f"role:[cyan]{session['role_key']}[/cyan] | "
        f"first:[cyan]{first_agent}[/cyan] | "
        f"iter:[cyan]{'∞' if max_iter == 0 else max_iter}[/cyan] | "
        f"tools:[cyan]{tools}[/cyan]\n"
    )

    asyncio.run(
        run_consensus_loop(
            session_id=full_id,
            question_id=question_id,
            question=question,
            first_agent=first_agent,
            max_iterations=max_iter,
            db=db,
            tools_mode=tools,
        )
    )


@app.command("resume")
def cmd_resume(
    question_id: int = typer.Argument(..., help="Question ID to resume"),
    tools: str | None = typer.Option(
        None,
        "--tools",
        help="Override Codex tool mode: suggest-only | full-auto",
    ),
):
    """Resume an interrupted consensus loop for an existing question."""
    _check_privileges()
    if tools is not None and tools not in ("suggest-only", "full-auto"):
        console.print("[red]--tools must be 'suggest-only' or 'full-auto'[/red]")
        raise typer.Exit(1)

    question_row = db.get_question(question_id)
    if not question_row:
        console.print(f"[red]Question ID {question_id} not found.[/red]")
        raise typer.Exit(1)
    if question_row.get("resolved"):
        console.print(f"[yellow]Question {question_id} is already resolved.[/yellow]")
        raise typer.Exit(0)

    session_id  = question_row["session_id"]
    question    = question_row["question"]
    first_agent = question_row["first_agent"]
    max_iter    = question_row["max_iterations"]
    tools_mode  = tools if tools is not None else question_row["tools_mode"]
    session     = db.get_session(session_id)

    console.print(
        f"\n[bold]Resuming question {question_id}[/bold] | "
        f"[cyan]{markup_escape(str(session['name']))}[/cyan] | "
        f"role:[cyan]{session['role_key']}[/cyan]\n"
    )

    asyncio.run(
        run_consensus_loop(
            session_id=session_id,
            question_id=question_id,
            question=question,
            first_agent=first_agent,
            max_iterations=max_iter,
            db=db,
            tools_mode=tools_mode,
        )
    )


@app.command("history")
def cmd_history(
    session_id: str = typer.Argument(..., help="Session ID or 8-char prefix"),
):
    """Show question history for a session."""
    full_id = _resolve_session_id(session_id)
    print_question_history(db.get_question_history(full_id))


if __name__ == "__main__":
    app()

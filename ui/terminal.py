import asyncio
import re

from rich.console import Console
from rich.markup import escape as markup_escape
from rich.prompt import Confirm, Prompt
from rich.table import Table
from rich import box

console = Console()


async def ask_approval_async(agent_name: str, prompt_text: str) -> str:
    """
    Show an approval request to the user and wait for their answer.
    Parses the prompt to offer appropriate choices:
      - "press enter to confirm" → input("") → returns ""
      - [y/N/a] (literal bracket) → Prompt.ask with parsed choices and default
      - [y/N] (fallback) → Confirm.ask(default=False) → "y"/"n"
      - anything else → Confirm.ask(default=True) → "y"/"n"
    Runs Rich prompt in a thread executor to avoid blocking the event loop.
    """
    console.print(
        f"\n[bold yellow]⚡ {markup_escape('[' + agent_name.upper() + ']')} запрашивает разрешение:[/bold yellow]"
    )
    console.print(f"  [dim]{markup_escape(prompt_text.strip())}[/dim]")
    loop = asyncio.get_running_loop()

    text_lower = prompt_text.lower()

    # 1. press enter to confirm → bare newline
    if re.search(r"press\s+enter\s+to\s+confirm", text_lower):
        console.print("  [dim](нажмите Enter для подтверждения)[/dim]")
        await loop.run_in_executor(None, lambda: input("  > "))
        return ""

    # 2. Literal bracket parse — извлекаем choices и default из [y/N/a] as-is
    bracket = re.search(r"\[([^\]]+)\]\s*:?\s*$", prompt_text)
    if bracket:
        raw_choices = [p.strip() for p in bracket.group(1).split("/") if p.strip()]
        choices = [p.lower() for p in raw_choices]
        # uppercase part → это default (Codex обозначает так: [y/N])
        default = next((p.lower() for p in raw_choices if p != p.lower()), None)
        answer = await loop.run_in_executor(
            None,
            lambda: Prompt.ask("  Действие?", choices=choices, default=default),
        )
        return answer

    # 3. Fallback: binary yes/no
    default_yes = not re.search(r"\[y/N\]", prompt_text)
    answer = await loop.run_in_executor(
        None, lambda: Confirm.ask("  Разрешить?", default=default_yes)
    )
    return "y" if answer else "n"


def print_sessions_table(sessions: list[dict]) -> None:
    if not sessions:
        console.print("[yellow]No sessions. Run: python main.py init[/yellow]")
        return
    table = Table(box=box.SIMPLE_HEAD)
    table.add_column("ID",      style="dim", width=10)
    table.add_column("Name",    style="bold")
    table.add_column("Role")
    table.add_column("Created")
    for s in sessions:
        table.add_row(
            s["id"][:8],
            markup_escape(str(s["name"])),
            markup_escape(str(s["role_key"])),
            markup_escape(str(s["created_at"][:16])),
        )
    console.print(table)


def print_question_history(questions: list[dict]) -> None:
    if not questions:
        console.print("[yellow]No questions in this session.[/yellow]")
        return
    table = Table(box=box.SIMPLE_HEAD)
    table.add_column("#",        width=4)
    table.add_column("Question", max_width=52)
    table.add_column("First",    width=8)
    table.add_column("Iter",     width=5)
    table.add_column("Tools",    width=12)
    table.add_column("Status",   width=10)
    for q in questions:
        status = "[green]resolved[/green]" if q["resolved"] else "[yellow]open[/yellow]"
        table.add_row(
            markup_escape(str(q["id"])),
            markup_escape(str(q["question"][:50])),
            markup_escape(str(q["first_agent"])),
            markup_escape(str(q["max_iterations"])),
            markup_escape(str(q.get("tools_mode", "—"))),
            status,
        )
    console.print(table)

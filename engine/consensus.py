import re

from config import CONSENSUS_WINDOW

_TOKEN       = re.compile(r"^\s*\[CONSENSUS\]", re.IGNORECASE | re.MULTILINE)
_SUMMARY     = re.compile(r"SUMMARY\s*:\s*\S+", re.IGNORECASE)
_AGREED_ITEM = re.compile(r"AGREED\s*:\s*\n\s*[-*]\s+\S+", re.IGNORECASE)
_OPEN_RISKS  = re.compile(r"OPEN_RISKS\s*:", re.IGNORECASE)

# Captures the content of the LAST [CONSENSUS] block (until next [CONSENSUS] or end of string).
_CONSENSUS_BLOCK_FINAL = re.compile(
    r"\[CONSENSUS\](.*?)(?=\[CONSENSUS\]|\Z)", re.DOTALL | re.IGNORECASE
)

# Window checked after the [CONSENSUS] token — must contain the full block.
_WINDOW = CONSENSUS_WINDOW


def check_consensus_signal(text: str) -> bool:
    """
    Returns True only when all structural rules are satisfied.

    Strategy: find the LAST [CONSENSUS] occurrence in the text and verify the
    full block (SUMMARY/AGREED/OPEN_RISKS) follows within _WINDOW chars.

    Using the LAST match avoids false positives from agents quoting the peer's
    previous [CONSENSUS] blocks in conversation history. Agents always write
    their own conclusion at the END of their response.
    """
    matches = list(_TOKEN.finditer(text))
    if not matches:
        return False
    # Anchor to the last [CONSENSUS] — the agent's own conclusion
    start = matches[-1].start()
    window = text[start:start + _WINDOW]
    result = (
        bool(_SUMMARY.search(window))
        and bool(_AGREED_ITEM.search(window))
        and bool(_OPEN_RISKS.search(window))
    )
    if not result:
        # Fallback: block may exceed _WINDOW — check the full tail
        full_tail = text[start:]
        return (
            bool(_SUMMARY.search(full_tail))
            and bool(_AGREED_ITEM.search(full_tail))
            and bool(_OPEN_RISKS.search(full_tail))
        )
    return result


def both_agreed(flags: dict[str, bool]) -> bool:
    # Guard: all([]) == True in Python — an empty flags dict must never mean consensus.
    return bool(flags) and all(flags.values())


def extract_consensus_summary(text: str) -> str:
    """Extract SUMMARY line from the LAST [CONSENSUS] block (configurable window via CONSENSUS_WINDOW)."""
    token_matches = list(_TOKEN.finditer(text))
    if not token_matches:
        return ""
    start = token_matches[-1].start()
    window = text[start: start + _WINDOW]
    m = re.search(r"SUMMARY\s*:\s*(.+)", window, re.IGNORECASE)
    if m:
        return m.group(1).strip()
    # Fallback: summary may be beyond _WINDOW — search the full tail
    full_tail = text[start:]
    m = re.search(r"SUMMARY\s*:\s*(.+)", full_tail, re.IGNORECASE)
    return m.group(1).strip() if m else ""


def extract_consensus_agreed_items(text: str) -> list[str]:
    """Extract bullet items from the AGREED section of the LAST [CONSENSUS] block."""
    # Use _CONSENSUS_BLOCK_FINAL to isolate the last [CONSENSUS] block.
    block_matches = list(_CONSENSUS_BLOCK_FINAL.finditer(text))
    if not block_matches:
        return []
    last_block = block_matches[-1].group(1)

    # Extract AGREED section within the last block.
    agreed_section = re.search(
        r"AGREED\s*:(.*?)(?=OPEN_RISKS\s*:|ORIGINAL_TASK\s*:|ACTIONS_TAKEN\s*:|FILES_CHANGED\s*:|\Z)",
        last_block,
        re.DOTALL | re.IGNORECASE,
    )
    if not agreed_section:
        return []

    items = re.findall(r"^\s*[-*]\s+(.+)", agreed_section.group(1), re.MULTILINE)
    return [item.strip() for item in items if item.strip()]

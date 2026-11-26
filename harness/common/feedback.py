"""Compact gate feedback for v3 (stdlib only, unit-testable without Harbor). The full check stays in check_r*.json."""
from __future__ import annotations

HEAD = "Completion check failed. Fix the following and run the completion check again.\n"
UNRESOLVED = "Unresolved visible failure: "
DETAIL_LINES = 3
LINE_CHARS = 300
TAIL_CHARS = 100   # a cut line keeps its end, where e.g. "timed out after 45 seconds" sits


def clip(line: str) -> str:
    """Cap one line at LINE_CHARS, keeping its head and its last TAIL_CHARS characters."""
    if len(line) <= LINE_CHARS:
        return line
    return line[:LINE_CHARS - TAIL_CHARS - 5] + " ... " + line[-TAIL_CHARS:]


def assertion_lines(detail: str) -> list[str]:
    """First lines of the assertion error: pytest's `E   ...` lines, else the first non-empty lines of the message."""
    lines = [ln.strip() for ln in detail.splitlines() if ln.strip()]
    errors = [ln[1:].strip() for ln in lines if ln.startswith("E ")]
    return [clip(ln) for ln in (errors or lines)[:DETAIL_LINES]]


def compact_feedback(data: dict, cap: int) -> str:
    """Every failing visible id and every other check item (always, one line each), then the first assertion lines per
    failing test while the total stays within `cap` characters. Ids are never dropped, so only the details give way."""
    items = data.get("items") or {}
    failing_ids = [i.removeprefix(UNRESOLVED) for i in items.get("visible", []) if i.startswith(UNRESOLVED)]
    other = [clip(i) for name in data.get("failing", []) for i in items.get(name, [])
             if not i.startswith(UNRESOLVED)]
    head = HEAD + "".join(f"{i}\n" for i in other)
    if failing_ids:
        head += f"Failing visible tests ({len(failing_ids)}):\n"
    budget = cap - len(head) - sum(len(f"- {t}\n") for t in failing_ids)
    details = data.get("visible_failure_details") or {}
    out = []
    for test in failing_ids:
        entry = f"- {test}\n"
        extra = "".join(f"    {ln}\n" for ln in assertion_lines(details.get(test, "")))
        if len(extra) <= budget:
            entry += extra
            budget -= len(extra)
        out.append(entry)
    return head + "".join(out)

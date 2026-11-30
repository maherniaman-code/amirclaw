"""Hourly "Vendor Tasks Details" post for the Control Room (owner, 30-11).

Same facts as the Operations report (vendor work reported in the Security Team group), shown per
building in the short form the Control Room uses:

    *Vendor Tasks Details*
    Date : 24th May 2026

    P Building :-
    • Makk Technical: Gypsum false ceiling work at 3rd floor GOPs Deptt.

    Q Building:-
    • No Vendor

Only work still going on is listed (finished work is dropped), for the whole operational day so far.
"""
import re
import contextlib
import io
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from .date_utils import now_dubai

BUILDINGS = ["P", "N", "M", "Q", "SMP"]
MAX_ACTIVITY_CHARS = 110
_SMP = re.compile(r"\b(?:smp|smart\s+parking|multi-?\s?story)\b", re.I)


def _ordinal(n: int) -> str:
    if 11 <= n % 100 <= 13:
        return f"{n}th"
    suffix = {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def date_label(day: datetime) -> str:
    return f"{_ordinal(day.day)} {day.strftime('%B %Y')}"


def building_of(item: Dict[str, Any]) -> Optional[str]:
    text = str(item.get("activity") or item.get("text") or "")
    if _SMP.search(text):
        return "SMP"
    b = str(item.get("building") or "").upper()
    return b if b in BUILDINGS else None


def short_activity(text: str, vendor: str) -> str:
    """One line: whitespace collapsed, the first sentence, cut at a word boundary."""
    t = re.sub(r"\s+", " ", str(text or "")).strip()
    t = re.sub(r"^(?:building\s+[PNMQ]|[PNMQ]\s+(?:building|bldg))\b[\s,:\-]*", "", t, flags=re.I)   # the heading says it
    if vendor and vendor != "Operations Team":
        # "Kone vendor is doing PPM in lift" -> "PPM in lift" (the vendor is already named before the colon)
        words = r"\s+".join(re.escape(w) for w in vendor.split())
        t = re.sub(r"(?:\b" + words + r"\b(?:'s)?\s+(?:vendors?|team|technicians?)?\s*(?:is|are|was|were)?\s*(?:doing|working on|working)?\s*)",
                   "", t, count=1, flags=re.I).strip(" ,:-") or t
    t = re.split(r"(?<=[.!?])\s+", t, maxsplit=1)[0].rstrip(".")
    if len(t) > MAX_ACTIVITY_CHARS:
        t = t[:MAX_ACTIVITY_CHARS].rsplit(" ", 1)[0].rstrip(",;:- ") + "…"
    return t


def render(day: datetime, items: List[Dict[str, Any]], display: Optional[Dict[str, str]] = None) -> str:
    display = {k.lower(): v for k, v in (display or {}).items()}
    by_building: Dict[str, List[str]] = {b: [] for b in BUILDINGS}
    other: List[str] = []
    for it in items:
        vendor = str(it.get("vendor") or "")
        vendor = display.get(vendor.lower(), vendor)
        act = short_activity(it.get("activity") or it.get("text"), vendor)
        line = f"• {act}" if vendor in ("", "Operations Team") else f"• {vendor}: {act}"
        b = building_of(it)
        (by_building[b] if b else other).append(line)

    lines = ["*Vendor Tasks Details*", f"Date : {date_label(day)}", ""]
    for b in BUILDINGS:
        lines.append(f"{b} Building :-")
        lines.extend(by_building[b] or ["• No Vendor"])
        lines.append("")
    if other:
        lines.append("Other Areas :-")
        lines.extend(other)
        lines.append("")
    return "\n".join(lines).rstrip()


def generate_vendor_tasks(manager, target_date: Optional[str] = None) -> Dict[str, Any]:
    now = now_dubai()
    # Before 05:00 the operational day is still yesterday's
    if target_date:
        day = datetime.strptime(target_date, "%d-%m-%Y")
    else:
        day = now - timedelta(days=1) if now.hour < 5 else now
    with contextlib.redirect_stdout(io.StringIO()):
        manager.generate_operations(target_date=day.strftime("%d-%m-%Y"), target_shift="Full")
    items = [e for e in manager.last_items.get("operations", []) if e.get("status") != "Completed"]
    items.sort(key=lambda e: e.get("datetime") or now)
    return {"text": render(day, items, manager.config.get("operations", {}).get("vendor_display")), "total": len(items)}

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
from typing import Any, Dict, List, Optional, Tuple

from .date_utils import now_dubai

BUILDINGS = ["P", "N", "M", "Q", "SMP"]
MAX_ACTIVITY_CHARS = 160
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


def inherit_buildings(all_items: List[Dict[str, Any]], items: List[Dict[str, Any]]) -> None:
    """A line with no building ("4th floor ... office") takes the building the same vendor named earlier the same
    day ("N building ground floor"), so it is not left under Other Areas (owner, 02-12)."""
    last: Dict[str, str] = {}
    for e in sorted(all_items, key=lambda x: str(x.get("datetime") or "")):
        vendor = str(e.get("vendor") or "")
        if not vendor or vendor == "Operations Team":
            continue
        if building_of(e):
            last[vendor] = building_of(e)  # type: ignore[assignment]
        elif e in items and vendor in last:
            e["building"] = last[vendor]


def short_activity(text: str, vendor: str) -> Tuple[str, bool]:
    """(one line, show the vendor before it): whitespace collapsed, the first sentence, cut at a word boundary."""
    t = re.sub(r"\s+", " ", str(text or "")).strip()
    t = re.sub(r"^[\"'“”‘’]?(?:building\s+[PNMQ]|[PNMQ][\"'“”‘’]?\s*[/-]?\s*(?:building|bldg))\b[\s,:\-]*", "", t, flags=re.I)   # the heading says it
    show_vendor = True
    if vendor and vendor != "Operations Team":
        words = r"\s+".join(re.escape(w) for w in vendor.split())
        m = re.search(r"\b" + words + r"\b(?:'s)?\s+(?:vendors?|vandors?|team|technicians?)?\s*(?:is|are|was|were)?\s*(?:doing|working on|working)?\s*", t, flags=re.I)
        if m:
            if re.search(r"(?:\band|&)\s*$", t[:m.start()], flags=re.I):
                show_vendor = False      # "Mad Media, Nexus and Royal Linked vendors are doing...": several companies, keep the sentence
            else:
                t = (t[:m.start()] + t[m.end():]).strip(" ,:-") or t   # "Kone vendor is doing PPM" -> "PPM" (named before the colon)
    sentences = re.split(r"(?<=[.!?])\s+", t)
    t = sentences[0].rstrip(".")
    if len(t.split()) <= 3 and len(sentences) > 1:      # "4-5-6 floors. setup for event": the place alone says nothing
        t = f"{t}, {sentences[1].rstrip('.')}"
    if len(t) > MAX_ACTIVITY_CHARS:
        t = t[:MAX_ACTIVITY_CHARS].rsplit(" ", 1)[0].rstrip(",;:- ") + "…"
    # A message cut at "... breakfast by" (nothing after it): drop the dangling word (owner, 01-12)
    t = re.sub(r"(?:[\s,;:\-]+(?:by|with|for|to|of|and|from))+[\s,;:\-]*$", "", t, flags=re.I) or t
    return t, show_vendor


SEPARATOR = ""      # a blank line between tasks (owner, 01-12: a space, not a line)


def render(day: datetime, items: List[Dict[str, Any]], display: Optional[Dict[str, str]] = None) -> str:
    display = {k.lower(): v for k, v in (display or {}).items()}
    by_building: Dict[str, List[str]] = {b: [] for b in BUILDINGS}
    other: List[str] = []
    for it in items:
        raw_vendor = str(it.get("vendor") or "")
        vendor = display.get(raw_vendor.lower(), raw_vendor)
        text = it.get("activity") or it.get("text")
        act, show_vendor = short_activity(text, vendor)
        if show_vendor and vendor != raw_vendor and act == short_activity(text, "")[0]:
            act, show_vendor = short_activity(text, raw_vendor)   # "311 vendor did setup" is written with the short name
        line = f"• {act}" if (vendor in ("", "Operations Team") or not show_vendor) else f"• *{vendor}*: {act}"
        b = building_of(it)
        (by_building[b] if b else other).append(line)

    def block(title: str, rows: List[str]) -> List[str]:
        out = [f"*{title}*"]
        for i, row in enumerate(rows):
            if i:
                out.append(SEPARATOR)
            out.append(row)
        out.append("")
        return out

    lines = ["*Vendor Tasks Details*", f"Date : {date_label(day)}", ""]
    for b in BUILDINGS:
        lines.extend(block(f"{b} Building", by_building[b] or ["• No Vendor"]))
    if other:
        lines.extend(block("Other Areas", other))
    return "\n".join(lines).rstrip()


_FAULT_HINTS = re.compile(r"\bnot\s+(?:properly\s+)?(?:fixed|working|closing|opening|functioning)\b|\bsound\b.*\b(?:coming|came)\b"
                          r"|\bcame\s+to\s+check\b|\b(?:issue|problem|fault|defect)s?\b", re.I)


def is_fault_report(item: Dict[str, Any], config: Dict[str, Any]) -> bool:
    """A fault the guards report ("ceiling panel is not properly fixed"): tracked in the daily fault tickets
    (done / not done), not a vendor task. A company named in the message itself keeps the line (Kone repairing
    a lift that is out of service is vendor work)."""
    if item.get("vendor_source") == "named":
        return False
    from .manager import _keyword_at_word_start
    t = str(item.get("text") or "").lower()
    markers = list(config.get("fault", [])) + list(config.get("operations", {}).get("fault_markers", []))
    return bool(_FAULT_HINTS.search(t)) or _keyword_at_word_start(t, markers) is not None


def generate_vendor_tasks(manager, target_date: Optional[str] = None) -> Dict[str, Any]:
    now = now_dubai()
    # Before 05:00 the operational day is still yesterday's
    if target_date:
        day = datetime.strptime(target_date, "%d-%m-%Y")
    else:
        day = now - timedelta(days=1) if now.hour < 5 else now
    with contextlib.redirect_stdout(io.StringIO()):
        manager.generate_operations(target_date=day.strftime("%d-%m-%Y"), target_shift="Full")
    # "4-5-6 floors" after a job's first post only repeats that job: a short line that inherited its vendor is left out
    all_items = manager.last_items.get("operations", [])
    items = [e for e in all_items if e.get("status") != "Completed"
             and not (e.get("vendor_source") == "inferred" and len(str(e.get("text") or "").split()) <= 6)
             and not is_fault_report(e, manager.config)]
    inherit_buildings(all_items, items)
    items.sort(key=lambda e: e.get("datetime") or now)
    return {"text": render(day, items, manager.config.get("operations", {}).get("vendor_display")), "total": len(items)}

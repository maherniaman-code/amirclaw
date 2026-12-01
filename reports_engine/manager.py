"""Central Manager coordinating report extraction, deduplication, generation, and Excel output."""

import re
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple

from .config_loader import get_config, BASE_DIR
from .date_utils import DUBAI_TZ, now_dubai, parse_datetime, is_within_freshness, format_report_timestamp, daytime_hour
from .whatsapp_parser import WhatsAppParser
from .deduplicator import deduplicate_events
from .email_reader import fetch_parking_email_from_imap, parse_parking_email_body
from .corrections_db import get_correction_for_message
from .corrections_db import get_correction_for_message as _correction_for
from .tickets_db import enrich_ticket, same_issue, issue_words, floor_of, CHRONIC_HOURS
from . import warehouse
from .report_generators import (
    generate_parking_report_text,
    generate_maintenance_report_text,
    generate_fire_safety_report_text,
    generate_operations_report_text,
    generate_parking_violations_report_text,
    generate_vehicle_permissions_report_text,
    generate_cleaning_report_text,
)
from .excel_exporter import generate_parking_excel, generate_generic_report_excel, generate_violations_excel


def is_closure_text(text: str, closure_kws: List[str]) -> bool:
    """True if a closure keyword appears and is not negated (e.g. 'not yet rectified') or asked ("Is it restored?")."""
    t = text.lower()
    if "?" in t:
        return False
    for kw in closure_kws:
        kw_re = re.escape(kw.lower())
        if not re.search(rf"\b{kw_re}\b", t):
            continue
        if re.search(rf"\b(?:not|never|yet to be|pending|to be|will be|should be|waiting for|not yet|get|to get|can we|can you)\s+(?:\w+\s+){{0,2}}{kw_re}\b", t):
            continue
        return True
    return False


def find_ticket_by_id(tickets_dict: Dict[str, Dict[str, Any]], q_id: str) -> Optional[Dict[str, Any]]:
    if not q_id:
        return None
    if q_id in tickets_dict:
        return tickets_dict[q_id]
    for t in tickets_dict.values():
        if q_id in t.get("source_message_ids", []):
            return t
    return None


def find_nearest_open_ticket_by_proximity(
    tickets: Dict[str, Dict[str, Any]],
    event_dt: Optional[datetime],
    max_minutes: int = 30,
) -> Optional[Dict[str, Any]]:
    """Fallback when quoted_id is absent: links reply to the most-recent open ticket within max_minutes.

    Handles the real-world case where 97%+ of WhatsApp replies lack a quoted_message_id.
    """
    if not event_dt:
        return None
    best: Optional[Dict[str, Any]] = None
    best_diff = float("inf")
    for t in tickets.values():
        if "done" in t.get("status", "").lower():
            continue
        t_dt = t.get("datetime")
        if not isinstance(t_dt, datetime):
            continue
        diff_secs = (event_dt - t_dt).total_seconds()
        if 0 < diff_secs <= max_minutes * 60 and diff_secs < best_diff:
            best_diff = diff_secs
            best = t
    return best


# A WhatsApp Reply to a ticket with only one of these means it is fixed (owner, 15-10).
# Without a Reply they stay acknowledgements: "Ok" alone in the group closes nothing.
_REPLY_OK_WORDS = {"ok", "okay", "okk", "ok sir", "ok done", "done", "done sir", "done ok", "completed",
                   "fixed", "fixed sir", "ok fixed", "ok completed", "all ok", "all done"}


def _is_reply_ok(ev: Dict[str, Any], t_low: str) -> bool:
    """A Reply to a ticket saying just "Ok" / "Done" (or 👍 / ✅), with or without a photo."""
    if not ev.get("quoted_message_id"):
        return False
    words = " ".join(re.sub(r"[^\w\s]", " ", t_low).split())
    return words in _REPLY_OK_WORDS or (not words and any(e in t_low for e in ("👍", "✅", "👌")))


def _fault_after_fix(t_low: str, fault_kws: List[str], closure_kws: List[str]) -> bool:
    """
    A fix word followed by fault wording describes a fault, not a repair: "Two external lights
    installed above the elevators are not working" (chat export 07-10). The opposite order
    ("valve leakage issue resolved") stays a report of a fix.
    """
    faults = [t_low.rfind(k.lower()) for k in fault_kws if k and k.lower() in t_low]
    fixes = [m.start() for k in closure_kws for m in re.finditer(rf"\b{re.escape(k.lower())}\b", t_low)]
    return bool(faults) and bool(fixes) and max(faults) > max(fixes)


def _plate_key(plate: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", (plate or "").upper())


def _request_for_plate(permissions: Dict[str, Dict[str, Any]], text: str) -> Optional[Dict[str, Any]]:
    """Latest request whose plate number appears in a reply ("FF-71016 parked ...")."""
    found = {_plate_key(p) for p in re.findall(r"\b[A-Z]{1,3}[\s-]?\d{3,6}\b", text.upper())}
    found.discard("")
    hits = [pm for pm in permissions.values() if _plate_key(pm.get("plate_no", "")) in found]
    return max(hits, key=lambda pm: pm.get("datetime") or datetime.min.replace(tzinfo=DUBAI_TZ)) if hits else None


def _resolve_quote_chain(tickets: Dict[str, Dict[str, Any]], chain: Dict[str, str], quoted_id: str) -> str:
    """Follow Reply-to-Reply links up to the ticket they belong to; the quoted id itself when none."""
    q, seen = quoted_id, set()
    while q and q not in seen:
        if find_ticket_by_id(tickets, q):
            return q
        seen.add(q)
        q = chain.get(q, "")
    return quoted_id


def _orphan_fix_from_chain(chain: Dict[str, str], events_by_id: Dict[str, Dict[str, Any]],
                           tickets: Dict[str, Dict[str, Any]], quoted_id: str,
                           closing_ev: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """
    A fix closing a Reply chain whose first message is older than the recorded data
    ("Follow up please" -> "Work in progress" + photo -> "Ok" + photo): an item marked Done,
    so the work and its photos are not lost. None when the chain does not lead to such a message.
    """
    replies, q = [], quoted_id
    while q in events_by_id and q not in replies:
        replies.append(q)
        q = chain.get(q, "")
    if not q or not replies or q in events_by_id or find_ticket_by_id(tickets, q):
        return None
    first = events_by_id[replies[-1]]
    photos = [p for r in reversed(replies) for p in events_by_id[r].get("photos_data", [])]
    photos += closing_ev.get("photos_data", [])
    followed_by = re.sub(r"\s*\(.*?\)\s*$", "", first.get("sender", "")).strip()
    text = f"Earlier ticket (sent before recording started), followed up by {followed_by}"
    return {
        "message_id": q, "datetime": first.get("datetime"), "raw_datetime": first.get("raw_datetime"),
        "building": None, "floor": None, "location_heading": "", "issue": text, "text": text,
        "status": "Done", "resolved_by": closing_ev.get("sender"), "closed_at": closing_ev.get("datetime"),
        "repeat_flag": None, "sender": first.get("sender"), "group_name": first.get("group_name"),
        "photos": [], "photos_data": photos, "quoted_message_id": "",
        "source_message_ids": [q] + list(reversed(replies)) + [closing_ev["message_id"]],
    }

def _keyword_at_word_start(text_lower: str, keywords: List[str]) -> Optional[str]:
    """
    First keyword that begins a word in text_lower, or None.
    Keywords may be word roots: "remov" matches remove/removed/removing,
    while "arki" no longer matches inside "parking".
    """
    for kw in keywords:
        if re.search(r"(?<!\w)" + re.escape(kw.lower()), text_lower):  # \w covers Arabic letters too
            return kw
    return None


def classify_operations_message(text: str, ops_cfg: Dict[str, Any]) -> Tuple[str, Optional[str]]:
    """
    Classify a Security Team message for the operations report.
    Returns (category, vendor): category is "activity", "fault" or "none"; vendor is the
    canonical vendor name (aliases resolved) or None.
    A fault marker wins unless the message names a vendor/party AND an activity
    ("Kone technician repairing the lift that is out of service" is still vendor work).
    """
    # "2vendors from the torrent", "6vendor's from Fit mover's": the count is glued to the word
    t_low = re.sub(r"(\d)([a-z])", r"\1 \2", text.lower())
    aliases = {k.lower(): v.lower() for k, v in ops_cfg.get("vendor_aliases", {}).items()}
    vendor = _keyword_at_word_start(t_low, ops_cfg.get("vendors", []) + list(aliases))
    vendor = aliases.get(vendor, vendor)
    # Generic parties ("workers", "contractor", "technician") count as someone doing the work
    party = vendor or _keyword_at_word_start(t_low, ops_cfg.get("parties", []))
    has_act = _keyword_at_word_start(t_low, ops_cfg.get("activities", [])) is not None
    if _keyword_at_word_start(t_low, ops_cfg.get("fault_markers", [])) is not None and not (party and has_act):
        return "fault", vendor
    if party or has_act:
        return "activity", vendor
    return "none", vendor


_NAME_STOP = {"the", "a", "an", "this", "that", "these", "those", "some", "two", "three", "four", "five", "six",
              "many", "all", "other", "new", "same", "our", "their", "one", "no", "any", "each", "both", "few",
              "security", "facility", "maintenance", "cleaning", "external", "internal", "outside", "inside", "today"}


def smart_vendor(text: str, ops_cfg: Dict[str, Any]) -> Optional[str]:
    """
    A company the keyword list misses (owner, 30-11: "Mad Media vendor is doing Setup" was shown as the
    vendor of an earlier job): a misspelt known vendor ("Kons", "Imdad") or the name written before
    "vendor(s) is/are doing". Returns the display name or None.
    """
    import difflib
    known = [v.lower() for v in ops_cfg.get("vendors", []) if len(v) >= 5]
    words = re.findall(r"[a-z]+", text.lower())
    for n in (1, 2):
        for i in range(len(words) - n + 1):
            chunk = " ".join(words[i:i + n])
            if len(chunk) >= 5 and chunk not in known:
                close = difflib.get_close_matches(chunk, known, n=1, cutoff=0.83)
                if close:
                    return close[0].title()
    m = re.search(r"\b((?:[A-Za-z0-9][\w&.'-]*\s+){0,3}[A-Za-z0-9][\w&.'-]*)\s+(?:[Vv]endors?|[Vv]andors?|[Cc]ontractors?)\b", text)
    if m:
        banned = {"building", "bldg", "floor", "floors", "level", "podium", "area", "m", "n", "p", "q", "and", "with",
                  "by", "from", "of", "for", "to", "at", "in", "on", "is", "are"}
        parts: List[str] = []
        words = m.group(1).split()
        while words and words[-1].lower().strip(".,:;") in {"company", "company's", "companys", "co", "team", "group", "staff"}:
            words.pop()                              # "Zentro company's vandors" -> Zentro
        for w in reversed(words):                    # the run of name words right before "vendor"
            if parts and w[-1] in ".,:;":
                break                                # the end of the previous phrase ("floors. 311 entertainment vandors")
            if w.lower().strip(".,:;") in banned or w.lower() in _NAME_STOP:
                break
            parts.insert(0, w)
        if parts:
            name = " ".join(parts)
            return name.title() if name.islower() or not any(c.isalpha() for c in name[:1]) and name.lower() == name else name
    return None


# Words too generic to tie a completion message to an earlier activity
_LINK_STOPWORDS = {
    "building", "floor", "ground", "vendor", "vendors", "work", "team", "staff", "company",
    "with", "from", "that", "this", "there", "have", "will", "they", "their", "been", "were",
    "today", "near", "side", "inside", "outside", "done", "left", "completed", "complete", "finished",
    # reply chatter that says nothing about which ticket it is
    "please", "kindly", "follow", "update", "check", "asap", "thanks", "noted", "okay", "sir",
    "replaced", "fixed", "working", "rectified", "resolved", "restored", "cleared",
    "issue", "issues", "problem", "room", "area", "normal", "normally", "now",
}


def _is_completion(text_lower: str, completion_kws: List[str]) -> bool:
    """A completion keyword at a word start that is not negated ("not yet completed")."""
    for kw in completion_kws:
        kw_re = re.escape(kw.lower())
        if not re.search(r"(?<!\w)" + kw_re, text_lower):
            continue
        if re.search(r"\b(?:not|never|yet to be|pending)\s+(?:\w+\s+){0,2}" + kw_re, text_lower):
            continue
        return True
    return False


def _content_words(text_lower: str) -> set:
    return {w for w in re.findall(r"[a-z]{4,}", text_lower) if w not in _LINK_STOPWORDS}


def _find_activity_to_complete(
    events: List[Dict[str, Any]], ev: Dict[str, Any], max_hours: int = 12
) -> Tuple[Optional[Dict[str, Any]], str]:
    """
    The open activity a completion message refers to: the quoted one if WhatsApp recorded a
    Reply, else the most recent open activity within max_hours sharing a content word
    ("Table installation work done" -> "Fit Movers vendors are installing a new ... table").
    """
    open_events = [e for e in events if e["status"] != "Completed"]
    q_id = ev.get("quoted_message_id", "")
    if q_id:
        for e in open_events:
            if q_id == e["message_id"] or q_id in e.get("source_message_ids", []):
                return e, "quoted"
    ev_dt = ev.get("datetime")
    words = _content_words(ev["text"].lower())
    if not ev_dt or not words:
        return None, ""
    best = None
    for e in open_events:
        e_dt = e.get("datetime")
        if not isinstance(e_dt, datetime) or not (0 < (ev_dt - e_dt).total_seconds() <= max_hours * 3600):
            continue
        if words & _content_words(e["text"].lower()) and (best is None or e_dt > best["datetime"]):
            best = e
    return (best, "similar") if best else (None, "")


def _vendor_from_recent_activity(
    events: List[Dict[str, Any]], ev_dt: Optional[datetime], max_minutes: int
) -> Optional[Dict[str, Any]]:
    """
    Most recent earlier activity within max_minutes that names a vendor. Guards often post
    follow-up photos of the same job without repeating the company
    ("Al zawaya ... remove 6 chairs" 18:08 -> "These two sofa are shifted ..." 18:18).
    """
    if not isinstance(ev_dt, datetime) or max_minutes <= 0:
        return None
    best = None
    for e in events:
        e_dt = e.get("datetime")
        if e.get("vendor_source") != "named" or not isinstance(e_dt, datetime):
            continue
        if 0 <= (ev_dt - e_dt).total_seconds() <= max_minutes * 60 and (best is None or e_dt > best["datetime"]):
            best = e
    return best


def _is_exact_closure(text: str, exact_closures: List[str]) -> bool:
    """Whole-message closures like "Working" or "Ok now" (punctuation/emoji ignored)."""
    def norm(s: str) -> str:
        return " ".join(re.sub(r"[^\w\s]", " ", s.lower()).split())
    # Entries are normalized the same way, so "it's working" in the config matches the reply "It's working"
    return norm(text) in {norm(e) for e in exact_closures}


def _place_words(text: str) -> set:
    """Content words that tell faults apart (place and object), without @mentions and reply chatter."""
    return _content_words(re.sub(r"@\S+", " ", text.lower()))


def _same_fault(a: Dict[str, Any], b: Dict[str, Any]) -> bool:
    """
    Two reports of one fault: same building, same floor (or neither names one), a common broken
    object and most place words in common ("N building 1st floor exit staircase door to ramp Area,
    1 emergency exit light is not working" on 12-10 and again on 26-10).
    """
    if not a.get("building") or a.get("building") != b.get("building"):
        return False
    if floor_of(a["text"]) != floor_of(b["text"]):
        return False
    if not issue_words(a["text"]) & issue_words(b["text"]):
        return False
    wa, wb = _place_words(a["text"]), _place_words(b["text"])
    shared = wa & wb
    # Most of the shorter description, not just "main entrance door": the 1st floor "reception main
    # entrance door" and "main lift lobby entrance door" (P building, 30-10 / 04-11) may be two doors
    need = 3 if floor_of(a["text"]) is not None else 4
    return len(shared) >= need and len(shared) >= 0.6 * min(len(wa), len(wb))


def _close_repeats(tickets: Dict[str, Dict[str, Any]], max_days: int = 21) -> int:
    """
    A fault reported again stays one fault: when either report is fixed, the other one, reported
    before that fix, is fixed too. A report after the fix is a new failure and stays open.
    """
    fixed = [t for t in tickets.values() if "done" in str(t.get("status", "")).lower()
             and isinstance(t.get("closed_at"), datetime) and not str(t.get("resolved_by", "")).startswith("Auto")]
    closed = 0
    for t in tickets.values():
        if "done" in str(t.get("status", "")).lower() or not isinstance(t.get("datetime"), datetime):
            continue
        for d in sorted(fixed, key=lambda x: x["closed_at"]):
            if d is t or not t["datetime"] < d["closed_at"] <= t["datetime"] + timedelta(days=max_days):
                continue
            if _same_fault(t, d):
                t.update(status="Done", resolved_by=d.get("resolved_by"), closed_at=d["closed_at"],
                         closed_with=d["message_id"])
                closed += 1
                break
    return closed


def find_open_ticket_by_shared_word(
    tickets: Dict[str, Dict[str, Any]], ev_dt: Optional[datetime], text: str, max_hours: int = 12
) -> Optional[Dict[str, Any]]:
    """Most recent open ticket within max_hours sharing a content word ("Light replaced" -> "...light not working")."""
    words = _content_words(text.lower())
    if not isinstance(ev_dt, datetime) or not words:
        return None
    best = None
    for t in tickets.values():
        t_dt = t.get("datetime")
        if "done" in t.get("status", "").lower() or not isinstance(t_dt, datetime):
            continue
        if 0 < (ev_dt - t_dt).total_seconds() <= max_hours * 3600 and words & _content_words(t["text"].lower()):
            if best is None or t_dt > best["datetime"]:
                best = t
    return best


class ReportsManager:
    def __init__(self, excel_path: Optional[Path] = None):
        self.excel_path = excel_path or (BASE_DIR / "workspace" / "whatsapp_messages.xlsx")
        self.config = get_config()
        self.parser = WhatsAppParser(self.excel_path)
        # Items behind the last generated report of each type (used by owner KPIs; not in JSON output)
        self.last_items: Dict[str, List[Dict[str, Any]]] = {}
        # Excluded messages and link decisions of the last run per report (classification evaluation)
        self.last_review: Dict[str, List[Dict[str, Any]]] = {}
        self.last_audit: Dict[str, List[Dict[str, Any]]] = {}

    # ─────────────────────────────────────────────────────────────
    # REPORT 1: PARKING REPORT
    # ─────────────────────────────────────────────────────────────
    def _auto_close_stale(self, tickets: Dict[str, Dict[str, Any]], period_end: datetime) -> None:
        """
        A ticket still Pending auto_close_days after it was reported, with no reply that closed or
        progressed it, is closed as "Auto (no reply)" (owner, 14-11): technicians often fix without
        replying. Judged at the end of the report's period (never later than now), so a past day's
        report keeps showing what was open then. The owner's ↩️ correction reopens it.
        """
        days = self.config.get("timing", {}).get("auto_close_days", 0)
        if not days:
            return
        ref = min(period_end, now_dubai()) if isinstance(period_end, datetime) else now_dubai()
        for t in tickets.values():
            dt = t.get("datetime")
            if t.get("status") == "Pending" and isinstance(dt, datetime) and dt + timedelta(days=days) <= ref:
                t.update(status="Done", resolved_by=f"Auto (no reply {days} days)", closed_at=dt + timedelta(days=days),
                         auto_closed=True)

    def _is_ac_adjustment(self, t_low: str) -> bool:
        """An AC temperature request ("increase the AC") without a real fault in the same message."""
        pattern = self.config.get("ac_adjust_auto_close")
        if not pattern or not re.search(pattern, t_low):
            return False
        return not any(k in t_low for k in self.config.get("ac_adjust_not_if", []))

    def generate_parking(self, slot_request: str = "latest", report_date: Optional[str] = None) -> Dict[str, Any]:
        messages = self.parser.load_messages()
        dubai_now = now_dubai()
        date_str = report_date or dubai_now.strftime("%d-%m-%Y")

        slots = self.config.get("timing", {}).get("parking_slots", ["10:00", "12:00", "14:00"])
        freshness_mins = self.config.get("timing", {}).get("freshness_window_minutes", 60)
        grace_after = self.config.get("timing", {}).get("slot_grace_after_minutes", 15)

        # Resolve target slot
        target_slot = "14:00"
        if slot_request in slots:
            target_slot = slot_request
        elif slot_request == "10:00":
            target_slot = "10:00"
        elif slot_request == "12:00":
            target_slot = "12:00"
        elif slot_request == "14:00":
            target_slot = "14:00"
        elif slot_request == "latest":
            # Find closest past slot or last slot
            target_slot = "14:00"
            for s in slots:
                sh, sm = map(int, s.split(":"))
                if dubai_now.time() >= time(sh, sm):
                    target_slot = s

        # Build slot datetime for freshness checking
        sh, sm = map(int, target_slot.split(":"))
        # Parse target date
        try:
            d_obj = datetime.strptime(date_str, "%d-%m-%Y").date()
        except Exception:
            d_obj = dubai_now.date()
        slot_dt = datetime.combine(d_obj, time(sh, sm), tzinfo=DUBAI_TZ)

        diagnostics: List[str] = []
        source_audit: List[Dict[str, Any]] = []

        # 1. Email building figures from existing program via IMAP
        email_data, email_status = fetch_parking_email_from_imap(date_str, target_slot)
        if not email_data:
            diagnostics.append(f"Building figures email missing or unavailable for slot {target_slot} ({email_status})")
            source_audit.append({
                "source_id": "IMAP_EMAIL",
                "group_name": "Mailbox",
                "sender": "parking_dashboard_gui",
                "timestamp": date_str + " " + target_slot,
                "section": "Building Figures (P, N, M, Q)",
                "status": f"Missing: {email_status}",
            })
        else:
            if not email_data.get("validation_passed", True):
                for disc in email_data.get("discrepancies", []):
                    diagnostics.append(f"Email Validation Discrepancy: {disc}")
            source_audit.append({
                "source_id": "EMAIL_" + date_str + "_" + target_slot,
                "group_name": "Mailbox",
                "sender": "parking_dashboard_gui",
                "timestamp": email_data["date"] + " " + email_data["time"],
                "section": "Building Figures (P, N, M, Q)",
                "status": "Verified" if email_data.get("validation_passed") else "Discrepancy",
            })

        # Without the email, the same building figures posted in WhatsApp ("🅿️ *MEYDAN PARKING* ... P BUILDING
        # ... Cars Parked: 29"), any group: the one for this slot's time, else the latest within freshness
        if not email_data:
            in_window = None
            for m in reversed(messages):
                if not (m["datetime"] and m["datetime"].date() == d_obj and "BUILDING" in m["text"].upper()):
                    continue
                parsed = parse_parking_email_body(m["text"])
                if not parsed or not any(isinstance(b.get("cars_parked"), int) for b in parsed["buildings"].values()):
                    continue
                if parsed["time"] == target_slot or (in_window is None and is_within_freshness(m["datetime"], slot_dt, freshness_mins)):
                    in_window = (m, parsed)
                    if parsed["time"] == target_slot:
                        break
            if in_window:
                m, email_data = in_window
                diagnostics[:] = [d for d in diagnostics if not d.startswith("Building figures email missing")]
                diagnostics.extend(f"Building figures (WhatsApp): {d}" for d in email_data.get("discrepancies", []))
                source_audit[-1] = {
                    "source_id": m["message_id"],
                    "group_name": m["group_name"],
                    "sender": m["sender"],
                    "timestamp": m["raw_datetime"],
                    "section": "Building Figures (P, N, M, Q)",
                    "status": "Verified" if email_data.get("validation_passed") else "Discrepancy",
                }

        # Filter WhatsApp messages
        ms_grp = self.config.get("groups", {}).get("parking_multistory", "Multistory Parking Building Meydan")
        pt_grp = self.config.get("groups", {}).get("parking_team", "Parking Team at Meydan")

        smart_data: Optional[Dict[str, Any]] = None
        ramp_data: Optional[Dict[str, Any]] = None
        rumble_data: Optional[Dict[str, Any]] = None

        # Process backwards (latest messages first)
        for m in reversed(messages):
            grp = m["group_name"]
            txt = m["text"]
            m_dt = m["datetime"]

            # Smart parking: by hour written in text ("as of 14 o'clock" -> 14:00 slot) on target date
            if not smart_data and grp == ms_grp and m_dt and m_dt.date() == d_obj:
                parsed_smart = self.parser.parse_smart_parking(txt)
                if parsed_smart:
                    hr = parsed_smart["hour_written"]
                    if hr == sh or (hr == 0 and is_within_freshness(m_dt, slot_dt, freshness_mins)):
                        smart_data = parsed_smart
                        source_audit.append({
                            "source_id": m["message_id"],
                            "group_name": grp,
                            "sender": m["sender"],
                            "timestamp": m["raw_datetime"],
                            "section": "Smart Parking",
                            "status": "Valid",
                        })

            # Ramp / Service Road on target date: the "Parking Occupancy" post is unique, so any group
            if not ramp_data and m_dt and m_dt.date() == d_obj:
                parsed_ramp = self.parser.parse_ramp_service_road(txt)
                if parsed_ramp:
                    # Judge it by the time written in the post when there is one (sent or forwarded late)
                    ramp_dt = m_dt
                    if parsed_ramp.get("time_written"):
                        wh, wm = map(int, parsed_ramp["time_written"].split(":"))
                        ramp_dt = datetime.combine(d_obj, time(wh, wm), tzinfo=DUBAI_TZ)
                    if is_within_freshness(ramp_dt, slot_dt, freshness_mins, grace_after):
                        ramp_data = parsed_ramp
                        source_audit.append({
                            "source_id": m["message_id"],
                            "group_name": grp,
                            "sender": m["sender"],
                            "timestamp": m["raw_datetime"],
                            "section": "Ramp Area & Service Road",
                            "status": "Valid",
                        })
                    elif (slot_dt - ramp_dt).total_seconds() > (freshness_mins * 60):
                        diagnostics.append(f"Ramp report found but older than {freshness_mins} minutes freshness window")

            # Rumble area on target date
            if not rumble_data and grp == pt_grp and m_dt and m_dt.date() == d_obj:
                parsed_rumble = self.parser.parse_rumble_area(txt)
                if parsed_rumble:
                    # By the time written ("Time 09:30AM") like the podium post: on 03-11 it was sent at 10:29
                    rumble_dt = m_dt
                    tw = re.match(r"(\d{1,2}):(\d{2})\s*([ap])m", str(parsed_rumble.get("time_written", "")), re.I)
                    if tw and int(tw.group(1)) <= 12 and int(tw.group(2)) < 60:
                        rh = daytime_hour(int(tw.group(1)) % 12 + (12 if tw.group(3).lower() == "p" else 0))
                        rumble_dt = datetime.combine(d_obj, time(rh, int(tw.group(2))), tzinfo=DUBAI_TZ)
                    if is_within_freshness(rumble_dt, slot_dt, freshness_mins, grace_after):
                        rumble_data = parsed_rumble
                        source_audit.append({
                            "source_id": m["message_id"],
                            "group_name": grp,
                            "sender": m["sender"],
                            "timestamp": m["raw_datetime"],
                            "section": "Rumble Area",
                            "status": "Valid",
                        })



        if smart_data and smart_data.get("diagnostics"):
            diagnostics.extend(smart_data["diagnostics"])
        if ramp_data and ramp_data.get("diagnostics"):
            diagnostics.extend(ramp_data["diagnostics"])

        if not smart_data:
            diagnostics.append(f"Smart Parking message not found for slot {target_slot}")
        if not ramp_data:
            diagnostics.append(f"Ramp & Service Road message not found or outside freshness window for slot {target_slot}")
        if not rumble_data:
            diagnostics.append(f"Rumble Area message not found or outside freshness window for slot {target_slot}")

        report_text = generate_parking_report_text(
            report_date=date_str,
            report_time=target_slot,
            email_data=email_data,
            smart_data=smart_data,
            ramp_data=ramp_data,
            rumble_data=rumble_data,
        )

        excel_path = generate_parking_excel(
            report_text=report_text,
            email_data=email_data,
            smart_data=smart_data,
            ramp_data=ramp_data,
            rumble_data=rumble_data,
            source_audit=source_audit,
            filename_prefix=f"Meydan_Parking_{target_slot.replace(':', '')}",
        )

        return {
            "slot": target_slot,
            "date": date_str,
            "text": report_text,
            "excel_path": str(excel_path),
            "diagnostics": diagnostics,
            # Parts not found yet: the owner's 10/12/14 message waits for them until the slot time
            "missing": [name for name, found in (("Building figures", email_data), ("Smart Parking", smart_data),
                                                 ("Ramp Area & Service Road", ramp_data), ("Rumble Area", rumble_data))
                        if not found],
            "audit_count": len(source_audit),
        }

    def _get_shift_range(self, date_str: str, shift_name: str) -> Tuple[datetime, datetime]:
        d = datetime.strptime(date_str, "%d-%m-%Y").date()
        if shift_name.lower() == "full":
            # Whole operational day: Day shift + following Night shift (05:00 → 05:00 next day)
            start = datetime.combine(d, time(5, 0), tzinfo=DUBAI_TZ)
            end = datetime.combine(d + timedelta(days=1), time(5, 0), tzinfo=DUBAI_TZ)
            return start, end
        if shift_name.lower() == "day":
            start = datetime.combine(d, time(5, 0), tzinfo=DUBAI_TZ)
            end = datetime.combine(d, time(17, 0), tzinfo=DUBAI_TZ)
        else:
            start = datetime.combine(d, time(17, 0), tzinfo=DUBAI_TZ)
            end = datetime.combine(d + timedelta(days=1), time(5, 0), tzinfo=DUBAI_TZ)
        return start, end

    def _in_window(self, msgs: List[Dict[str, Any]], target_date: Optional[str],
                   target_shift: Optional[str]) -> List[Dict[str, Any]]:
        """
        Messages a report needs: its period plus timing.report_history_days before it (replies to
        and carry-over of recent tickets) and after it (later fixes). Years of imported chat history would otherwise slow every
        report and list long-forgotten tickets as open. "all" keeps everything.
        """
        days = self.config.get("timing", {}).get("report_history_days", 30)
        if not days or target_date == "all":
            return msgs
        start, end = self._resolve_date_range(target_date, target_shift)
        # Before: replies and carry-over of recent tickets. After: fixes reported in the following days.
        start, end = start - timedelta(days=days), end + timedelta(days=days)
        return [m for m in msgs if not isinstance(m.get("datetime"), datetime) or start <= m["datetime"] < end]

    def _resolve_date_range(self, target_date: Optional[str], target_shift: Optional[str]) -> Tuple[datetime, datetime]:
        now = now_dubai()
        if target_date == "all":
            return datetime(2000, 1, 1, tzinfo=DUBAI_TZ), now + timedelta(days=1)
        if target_date == "week":
            return now - timedelta(days=7), now
        if target_date == "month":
            start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            return start, now
        date = target_date or now.strftime("%d-%m-%Y")
        shift = target_shift or ("day" if 5 <= now.hour < 17 else "night")
        return self._get_shift_range(date, shift)

    @staticmethod
    def _link_stats(
        source_audit: List[Dict[str, Any]],
        unlinked: List[Dict[str, Any]],
        tickets: List[Dict[str, Any]],
        start: datetime,
        end: datetime,
    ) -> Dict[str, int]:
        """How replies inside [start, end) were linked to tickets, and ticket location coverage."""
        def in_range(raw: str) -> bool:
            dt = parse_datetime(raw)
            return bool(dt and start <= dt < end)

        period_tickets = [t for t in tickets if not t.get("is_carry_over")]
        return {
            "replies_quoted": sum(1 for a in source_audit if a["audit_status"].startswith("Linked (quoted)") and in_range(a["raw_datetime"])),
            # Every non-quoted link (time proximity, shared word, repeat confirmation) is an inferred link
            "replies_proximity": sum(1 for a in source_audit if a["audit_status"].startswith("Linked (")
                                     and not a["audit_status"].startswith("Linked (quoted)") and in_range(a["raw_datetime"])),
            "replies_unlinked": sum(1 for u in unlinked if u["reason"].startswith("Unlinked reply") and in_range(u["raw_datetime"])),
            "tickets": len(period_tickets),
            "tickets_without_building": sum(1 for t in period_tickets if not t.get("building")),
        }

    def _date_range_label(self, target_date: Optional[str], target_shift: Optional[str]) -> str:
        if target_date == "all":
            return "All Time"
        if target_date == "week":
            return "Last 7 Days"
        if target_date == "month":
            return now_dubai().strftime("%B %Y — Full Month")
        if target_date and target_shift and target_shift.lower() == "full":
            return f"Full Day ({target_date})"
        if target_date and target_shift:
            return f"{target_shift.title()} Shift ({target_date})"
        now = now_dubai()
        shift = target_shift or ("Day" if 5 <= now.hour < 17 else "Night")
        date = target_date or now.strftime("%d-%m-%Y")
        return f"{shift.title()} Shift ({date})"

    def _recorded_message_ids(self) -> set:
        """Ids of every message the bot has recorded (all dates), cached per loaded message list."""
        # The report already loaded them: reuse that list instead of re-checking the store per reply
        msgs = self.parser.raw_messages or self.parser.load_messages()
        key = (id(msgs), len(msgs))
        if getattr(self, "_recorded_ids_key", None) != key:
            self._recorded_ids = {m["message_id"] for m in msgs}
            self._recorded_ids_key = key
        return self._recorded_ids

    def _link_reply(
        self, tickets: Dict[str, Dict[str, Any]], ev: Dict[str, Any], quoted_id: str, is_fix: bool = False
    ) -> Tuple[Optional[Dict[str, Any]], str]:
        """Ticket a reply belongs to: quoted Reply, else shared word within hours, else latest open within minutes."""
        target = find_ticket_by_id(tickets, quoted_id)
        if target:
            return target, "quoted"
        # A short fix ("Team already cleared.") quoting a message the bot never received (offline,
        # decrypt failure) is linked like an unquoted reply. Longer texts quoting the unknown are
        # explanations ("This work was done but we keep receiving email ..."), and a chain of
        # recorded replies to an old ticket is handled by _orphan_fix_from_chain.
        direct_quote = ev.get("quoted_message_id", "")
        unrecorded_fix = (is_fix and bool(direct_quote) and len(ev["text"].split()) <= 6
                          and direct_quote not in self._recorded_message_ids())
        if quoted_id and not unrecorded_fix:
            return None, "quoted"
        # Several confirmations of one repair ("Light replaced", "Done", photo "Light replaced")
        # from the same person minutes apart belong to the ticket they just closed.
        ev_dt = ev.get("datetime")
        words = _content_words(ev["text"].lower())
        if isinstance(ev_dt, datetime):
            for t in tickets.values():
                closed_at = t.get("closed_at")
                if t.get("resolved_by") != ev.get("sender") or not isinstance(closed_at, datetime):
                    continue
                if not 0 <= (ev_dt - closed_at).total_seconds() <= self.config.get("same_closer_minutes", 10) * 60:
                    continue
                closing_words = set().union(*(_content_words(c) for c in t.get("closure_texts", [""])))
                if words <= closing_words:  # a repeat ("Done", same wording), not news about another fault
                    return t, "same closer"
        # A reply that names a building ("N building ... leakage issue resolved") only closes tickets there
        reply_bld = self.parser.extract_building_and_floor(ev["text"])[0]
        if reply_bld:
            tickets = {k: t for k, t in tickets.items() if not t.get("building") or t.get("building") == reply_bld}
        target = find_open_ticket_by_shared_word(
            tickets, ev.get("datetime"), ev["text"], self.config.get("reply_link_hours", 12)
        )
        if target:
            return target, "similar"
        target = find_nearest_open_ticket_by_proximity(
            tickets, ev.get("datetime"), self.config.get("reply_link_minutes", 30)
        )
        return target, "proximity"

    def _close_from_other_groups(self, tickets: Dict[str, Dict[str, Any]], msgs: List[Dict[str, Any]],
                                 closure_kws: List[str], fault_kws: List[str]) -> List[Dict[str, Any]]:
        """
        Fixes reported in another group ("NOTE : procurement Store door handle has been replaced", Parking
        Team, 02-11) close the open ticket they clearly name: same building when the fix names one, the
        same broken object and at least 2 place words (3 without a building), within fix_link_days.
        """
        groups = set(self.config.get("fix_report_groups", []))
        max_days = self.config.get("fix_link_days", 3)
        audit = []
        for m in msgs:
            dt, t_low = m.get("datetime"), m["text"].lower()
            if m["group_name"] not in groups or not isinstance(dt, datetime) or not is_closure_text(t_low, closure_kws):
                continue
            # "door handle is cracked and broken need to maintenance or fixed" (Security, 29-10) reports a fault
            if any(k in t_low for k in fault_kws):
                continue
            bld = self.parser.extract_building_and_floor(m["text"])[0]
            words, objects = _place_words(m["text"]), issue_words(m["text"])
            best, best_shared = None, 1
            for t in tickets.values():
                t_dt = t.get("datetime")
                if "done" in str(t.get("status", "")).lower() or not isinstance(t_dt, datetime):
                    continue
                if not t_dt < dt <= t_dt + timedelta(days=max_days) or (bld and t.get("building") != bld):
                    continue
                if not objects & issue_words(t["text"]):
                    continue
                shared = len(words & _place_words(t["text"]))
                if shared >= (2 if bld else 3) and (shared > best_shared or (shared == best_shared and best and t_dt > best["datetime"])):
                    best, best_shared = t, shared
            if best:
                best.update(status="Done", resolved_by=m["sender"], closed_at=dt)
                best.setdefault("closure_texts", []).append(t_low)
                audit.append({"message_id": m["message_id"], "group_name": m["group_name"], "sender": m["sender"],
                              "raw_datetime": m["raw_datetime"], "quoted_message_id": m.get("quoted_message_id", ""),
                              "audit_status": f"Linked (fix in other group) -> Ticket {best['message_id']}"})
        return audit

    def _filter_to_period(
        self, items: List[Dict[str, Any]], target_date: Optional[str]
    ) -> Tuple[List[Dict[str, Any]], Optional[str]]:
        """
        For reports without shifts (violations, permissions, cleaning): no date keeps every item;
        a date / "week" / "month" keeps only items reported in that period (date = full operational day).
        """
        if not target_date:
            return items, None
        date, shift = self._default_period(target_date, None)
        start, end = self._resolve_date_range(date, shift)
        kept = [i for i in items if isinstance(i.get("datetime"), datetime) and start <= i["datetime"] < end]
        return kept, self._date_range_label(date, shift)

    @staticmethod
    def _with_period_line(report_text: str, label: Optional[str]) -> str:
        """Insert "📅 Period: …" under the report title."""
        if not label:
            return report_text
        title, _, rest = report_text.partition("\n")
        return f"{title}\n\n📅 Period: {label}\n{rest}"

    @staticmethod
    def _apply_manual_corrections(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        Telegram correction buttons win over automatic matching: "ignore" drops the item,
        a target status replaces whatever replies linked to it.
        """
        kept = []
        for it in items:
            corr = None
            for mid in [it.get("message_id")] + list(it.get("source_message_ids") or []):
                corr = _correction_for(mid) if mid else None
                if corr:
                    break
            if corr and corr.get("target_report") == "ignore":
                continue
            if corr and corr.get("target_status"):
                it["status"] = corr["target_status"]
                it["manually_corrected"] = True
                if corr["target_status"].lower() in ("done", "completed"):
                    it.setdefault("resolved_by", corr.get("corrected_by") or "Manual correction")
                else:
                    it.pop("resolved_by", None)
            kept.append(it)
        return kept

    @staticmethod
    def _correction_items(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Report number -> message id list for the Telegram correction buttons (JSON-safe)."""
        rows = [{"no": it["report_no"], "id": it.get("message_id", ""), "status": it.get("status", "")}
                for it in items if it.get("report_no")]
        return sorted(rows, key=lambda r: r["no"])

    @staticmethod
    def _default_period(target_date: Optional[str], target_shift: Optional[str]) -> Tuple[str, Optional[str]]:
        """
        No date → the shift in progress. A specific date without a shift (Telegram date
        buttons) → that whole operational day, 05:00 → 05:00 next day.
        """
        now = now_dubai()
        if target_date in ("week", "month", "all") or target_shift:
            return target_date, target_shift
        if not target_date:
            return now.strftime("%d-%m-%Y"), ("Day" if 5 <= now.hour < 17 else "Night")
        # Before 05:00 the operational day is still yesterday's (its night shift is running)
        if target_date == now.strftime("%d-%m-%Y") and now.hour < 5:
            target_date = (now - timedelta(days=1)).strftime("%d-%m-%Y")
        return target_date, "Full"

    # ─────────────────────────────────────────────────────────────
    # REPORT 2: MAINTENANCE REPORT (Meydan FM Team💪)
    # ─────────────────────────────────────────────────────────────
    def generate_maintenance(
        self,
        target_date: Optional[str] = None,
        target_shift: Optional[str] = None,
    ) -> Dict[str, Any]:
        target_date, target_shift = self._default_period(target_date, target_shift)

        all_msgs = self.parser.load_messages(load_images=True)  # thumbnails for the Excel
        all_msgs = self._in_window(all_msgs, target_date, target_shift)
        fm_grp = self.config.get("groups", {}).get("fm", "Meydan FM Team💪")
        fm_msgs = [m for m in all_msgs if m["group_name"] == fm_grp]
        grouped_events = self.parser.group_media_events(fm_msgs)

        tickets: Dict[str, Dict[str, Any]] = {}
        unlinked: List[Dict[str, Any]] = []
        source_audit: List[Dict[str, Any]] = []

        closure_kws = self.config.get("closure", ["done", "resolved", "replaced", "rectified"])
        closure_exact = self.config.get("closure_exact", [])
        progress_kws = self.config.get("in_progress", ["checking", "notified to", "will replace"])
        followup_kws = self.config.get("followup_not_ticket", ["follow up", "is it restored", "urgent action required", "daily issues"])
        fault_kws = self.config.get("fault", [
            "not working", "not opening", "not closing", "not cold", "not stable",
            "blinking", "shaking", "hanging", "loose", "need to check", "need to fix",
            "need to rectify", "need to increase", "require maintenance",
            "electrical power issue", "cooling is very low", "out of service", "free"
        ])

        chain: Dict[str, str] = {}               # reply -> the message it quotes
        events_by_id: Dict[str, Dict[str, Any]] = {}
        for ev in grouped_events:
            msg_id = ev["message_id"]
            text = ev["text"]
            t_low = text.lower()
            quoted_id = ev.get("quoted_message_id", "")
            if quoted_id:
                chain[msg_id] = quoted_id
            events_by_id[msg_id] = ev

            # Check manual correction first
            corr = get_correction_for_message(msg_id, fm_grp, text)
            if corr and corr.get("target_report") == "ignore":
                continue

            # Check if this is a short reply / closure / follow-up / ack
            is_closure = (is_closure_text(t_low, closure_kws) or _is_exact_closure(text, closure_exact)
                          or _is_reply_ok(ev, t_low))
            if is_closure and not quoted_id and _fault_after_fix(t_low, fault_kws, closure_kws):
                is_closure = False
            is_progress = any(p in t_low for p in progress_kws)
            is_ack = self.parser.is_non_operational(text)
            # A negated fix ("not yet rectified") is a follow-up, unless the message also describes a
            # fault: "card reader cover is not fixed need to fix this" is a new ticket
            is_followup = any(f in t_low for f in followup_kws) or (
                not is_closure and not any(k in t_low for k in fault_kws)
                and any(re.search(rf"\b{re.escape(k.lower())}\b", t_low) for k in closure_kws))
            is_empty_or_image = text.strip() in ["(Image)", ""] or (len(text.strip()) <= 4 and not re.search(r"\w{3,}", text))

            if is_closure or is_progress or is_ack or is_followup or is_empty_or_image:
                # "Ok" under "Work in progress" under "Follow up" belongs to the ticket at the top of the chain
                target_ticket, link_method = self._link_reply(tickets, ev, _resolve_quote_chain(tickets, chain, quoted_id),
                                                              is_fix=is_closure or is_progress)
                if target_ticket:
                    if is_closure:
                        target_ticket["status"] = "Done"
                        target_ticket["resolved_by"] = ev["sender"]
                        target_ticket.setdefault("closed_at", ev.get("datetime"))
                        target_ticket.setdefault("closure_texts", []).append(t_low)
                    elif is_progress:
                        target_ticket["status"] = "In Progress"
                        target_ticket["progress_note"] = text[:30]
                    target_ticket.setdefault("replies", []).append(text)
                    source_audit.append({
                        "message_id": msg_id,
                        "group_name": fm_grp,
                        "sender": ev["sender"],
                        "raw_datetime": ev["raw_datetime"],
                        "quoted_message_id": quoted_id,
                        "audit_status": f"Linked ({link_method}) -> Ticket {target_ticket['message_id']}",
                    })
                    continue
                # The chain starts at a ticket sent before the bot was recording: still show the fix
                orphan = _orphan_fix_from_chain(chain, events_by_id, tickets, quoted_id, ev) if is_closure else None
                if orphan:
                    tickets[orphan["message_id"]] = orphan
                    unlinked[:] = [u for u in unlinked if u.get("message_id") not in orphan["source_message_ids"]]
                    source_audit.append({
                        "message_id": msg_id, "group_name": fm_grp, "sender": ev["sender"],
                        "raw_datetime": ev["raw_datetime"], "quoted_message_id": quoted_id,
                        "audit_status": f"Closed earlier unrecorded ticket {orphan['message_id']}",
                    })
                    continue
                # Technician reporting a fault already fixed ("N building 3 floor meeting room valve
                # leakage issue resolved"): no open ticket to close, so it becomes a ticket marked Done
                self_fixed = (is_closure and not quoted_id and any(k in t_low for k in fault_kws)
                              and self.parser.extract_building_and_floor(text)[0] is not None)
                if not self_fixed:
                    unlinked.append({
                        "message_id": msg_id,
                        "reason": "Unlinked reply without matching quoted ticket ID",
                        "text": text,
                        "sender": ev["sender"],
                        "raw_datetime": ev["raw_datetime"],
                    })
                    continue
            else:
                self_fixed = False

            # A non-reply message is a ticket ONLY if it matches fault keywords (or manual correction)
            matched_faults = [k for k in fault_kws if k in t_low]
            has_fault = bool(matched_faults) or (corr and corr.get("target_status"))
            request_only = [k.lower() for k in self.config.get("fault_request_only", [])]
            if matched_faults and not (corr and corr.get("target_status")) and all(k.lower() in request_only for k in matched_faults) \
                    and not self.parser.extract_building_and_floor(text)[0] and not issue_words(text):
                has_fault = False   # "Kindly do the needful asap": asks again, names no place or object
            if not has_fault:
                unlinked.append({
                    "message_id": msg_id,
                    "reason": "Non-ticket message (status/question/explanation/bare mention)",
                    "text": text,
                    "sender": ev["sender"],
                    "raw_datetime": ev["raw_datetime"],
                })
                continue

            bld, floor, heading = self.parser.extract_building_and_floor(text)
            if not heading:
                # Named place ("GSU Room", "Lobby"…) or the report's generic heading, never message text
                heading = self._extract_named_location(text) or ""

            status = "Pending"
            if corr and corr.get("target_status"):
                status = corr["target_status"]

            # Possible repeat detection against earlier reported tickets
            repeat_flag = None
            for prev_t in tickets.values():
                if prev_t.get("building") and prev_t["building"] == bld:
                    if same_issue(text, prev_t["text"]):
                        prev_time = format_report_timestamp(prev_t["datetime"])
                        repeat_flag = f"Possible repeat of ticket from {prev_time}"
                        break

            ticket = {
                "message_id": msg_id,
                "datetime": ev["datetime"],
                "raw_datetime": ev["raw_datetime"],
                "building": bld,
                "floor": floor,
                "location_heading": heading,
                "issue": text,
                "text": text,
                "status": status,
                "repeat_flag": repeat_flag,
                "sender": ev["sender"],
                "group_name": fm_grp,
                "photos": ev.get("photos", []),
                "photos_data": ev.get("photos_data", []),
                "quoted_message_id": quoted_id,
                "source_message_ids": ev.get("source_message_ids", [msg_id]),
            }
            if self_fixed:
                ticket.update(status="Done", resolved_by=ev["sender"], closed_at=ev.get("datetime"))
            elif status == "Pending" and self._is_ac_adjustment(t_low):
                ticket["ac_adjustment"] = True   # closed below unless a technician reply closes it first
            tickets[msg_id] = ticket
            source_audit.append({
                "message_id": msg_id,
                "group_name": fm_grp,
                "sender": ev["sender"],
                "raw_datetime": ev["raw_datetime"],
                "quoted_message_id": quoted_id,
                "audit_status": "Valid Ticket (reported fixed)" if self_fixed else "Valid Ticket",
            })

        source_audit.extend(self._close_from_other_groups(tickets, all_msgs, closure_kws, fault_kws))
        _close_repeats(tickets)

        # "Increase / reduce the AC": the technician adjusts it and usually never replies (owner, 16-10),
        # so a request still open after all replies closes itself. A technician's reply keeps their name.
        for t in tickets.values():
            if t.get("ac_adjustment") and t["status"] == "Pending":
                t.update(status="Done", resolved_by="Auto (AC adjustment)", closed_at=t.get("datetime"))
        self._auto_close_stale(tickets, self._resolve_date_range(target_date, target_shift)[1])
        ticket_list = self._apply_manual_corrections(list(tickets.values()))
        unique_tickets, flagged_dups = deduplicate_events(ticket_list)

        # Date-range filtering & carry-over (chronic split at CHRONIC_HOURS)
        shift_start, shift_end = self._resolve_date_range(target_date, target_shift)
        filtered = []
        chronic_tickets = []
        is_range_query = target_date in ("week", "month", "all")
        for t in unique_tickets:
            t_dt = t.get("datetime")
            if not t_dt:
                continue
            if shift_start <= t_dt < shift_end:
                t["is_carry_over"] = False
                filtered.append(t)
            elif not is_range_query and t_dt < shift_start and "done" not in t["status"].lower():
                age_hours = (shift_start - t_dt).total_seconds() / 3600
                t_carried = dict(t)
                t_carried["is_carry_over"] = True
                if age_hours >= CHRONIC_HOURS:
                    t_carried["is_chronic"] = True
                    chronic_tickets.append(t_carried)
                else:
                    filtered.append(t_carried)
        unique_tickets = filtered + chronic_tickets

        # Enrich tickets: hours_open, sla_breach, chronic_building_flag, persist to DB
        now_iso = now_dubai().isoformat()
        shift_label = self._date_range_label(target_date, target_shift)
        for t in unique_tickets:
            enrich_ticket(t, "maintenance", fm_grp, shift_label, now_iso)
        # Closed by the 7-day rule before this period: not shown, but saved so reminders stop
        shown = {t["message_id"] for t in unique_tickets}
        for t in ticket_list:
            if t.get("auto_closed") and t["message_id"] not in shown and "done" in t["status"].lower():
                enrich_ticket(t, "maintenance", fm_grp, shift_label, now_iso)

        # Summary metrics
        completed = sum(1 for t in unique_tickets if "done" in t["status"].lower())
        total = len(unique_tickets)
        open_count = total - completed
        sla_breaches = sum(1 for t in unique_tickets if t.get("sla_breach"))

        # Teams derived strictly from real tickets
        all_text = " ".join(t["text"] for t in unique_tickets)
        matched_teams = []
        for team in self.config.get("teams", ["imdaad", "avs", "kone"]):
            if re.search(rf"\b{team}\b", all_text, re.IGNORECASE):
                matched_teams.append(team.upper() if team.lower() == "avs" else team.title())
        teams_str = ", ".join(matched_teams) if matched_teams else "N/A"

        # Safety priority: real count of safety tickets
        safety_kws = ["fire", "hazard", "emergency", "hanging", "loose", "barrier", "gate"]
        safety_count = sum(1 for t in unique_tickets if any(sk in t["text"].lower() for sk in safety_kws))
        prio_str = f"{safety_count} tickets" if safety_count > 0 else "N/A"

        summary_stats = {
            "completed": completed,
            "total": total,
            "open": open_count,
            "sla_breaches": sla_breaches,
            "safety_priority": prio_str,
            "teams": teams_str,
            "shift_info": shift_label,
        }

        self.last_items["maintenance"] = unique_tickets
        report_text = generate_maintenance_report_text(unique_tickets, summary_stats)
        self.last_review["maintenance"], self.last_audit["maintenance"] = unlinked + flagged_dups, source_audit
        warehouse.record_run("maintenance", shift_label, self.last_items.get("maintenance", []), self.last_review["maintenance"], self.last_audit["maintenance"])
        excel_path = generate_generic_report_excel(
            report_title="Maintenance Summary – Meydan FM",
            report_text=report_text,
            events=unique_tickets,
            unlinked_or_needs_review=unlinked + flagged_dups,
            source_audit=source_audit,
            filename_prefix="Meydan_FM_Maintenance",
        )

        return {
            "text": report_text,
            "excel_path": str(excel_path),
            "total": total,
            "open": open_count,
            "completed": completed,
            "sla_breaches": sla_breaches,
            "unlinked_count": len(unlinked),
            "items": self._correction_items(unique_tickets),
            "link_stats": self._link_stats(source_audit, unlinked, unique_tickets, shift_start, shift_end),
        }

    # ─────────────────────────────────────────────────────────────
    # REPORT 3: FIRE & SAFETY (Fire & Safety Team Meydan)
    # ─────────────────────────────────────────────────────────────
    def generate_fire_safety(
        self,
        target_date: Optional[str] = None,
        target_shift: Optional[str] = None,
    ) -> Dict[str, Any]:
        target_date, target_shift = self._default_period(target_date, target_shift)

        all_msgs = self.parser.load_messages(load_images=True)  # thumbnails for the Excel
        all_msgs = self._in_window(all_msgs, target_date, target_shift)
        fs_grp = self.config.get("groups", {}).get("fire_safety", "Fire & Safety Team Meydan")
        fs_msgs = [m for m in all_msgs if m["group_name"] == fs_grp]
        grouped_events = self.parser.group_media_events(fs_msgs)

        tickets: Dict[str, Dict[str, Any]] = {}
        unlinked: List[Dict[str, Any]] = []
        source_audit: List[Dict[str, Any]] = []

        closure_kws = self.config.get("closure", ["done", "resolved", "replaced", "rectified"])
        closure_exact = self.config.get("closure_exact", [])
        progress_kws = self.config.get("in_progress", ["checking", "notified to", "will replace"])
        followup_kws = self.config.get("followup_not_ticket", ["follow up", "is it restored", "urgent action required", "daily issues"])
        fault_kws = self.config.get("fault", [])

        for ev in grouped_events:
            msg_id = ev["message_id"]
            text = ev["text"]
            t_low = text.lower()
            quoted_id = ev.get("quoted_message_id", "")

            corr = get_correction_for_message(msg_id, fs_grp, text)
            if corr and corr.get("target_report") == "ignore":
                continue

            is_closure = (is_closure_text(t_low, closure_kws) or _is_exact_closure(text, closure_exact)
                          or _is_reply_ok(ev, t_low))
            if is_closure and not quoted_id and _fault_after_fix(t_low, fault_kws, closure_kws):
                is_closure = False
            is_progress = any(p in t_low for p in progress_kws)
            is_ack = self.parser.is_non_operational(text)
            # A negated fix ("not yet rectified") is a follow-up, unless the message also describes a
            # fault: "card reader cover is not fixed need to fix this" is a new ticket
            is_followup = any(f in t_low for f in followup_kws) or (
                not is_closure and not any(k in t_low for k in fault_kws)
                and any(re.search(rf"\b{re.escape(k.lower())}\b", t_low) for k in closure_kws))
            is_fyi = bool(re.search(r"\bfyi\b", t_low))
            is_empty_or_image = text.strip() in ["(Image)", ""] or (len(text.strip()) <= 4 and not re.search(r"\w{3,}", text))

            if is_closure or is_progress or is_ack or is_followup or is_fyi or is_empty_or_image:
                target_ticket, link_method = self._link_reply(tickets, ev, quoted_id, is_fix=is_closure or is_progress)
                if target_ticket:
                    if is_closure:
                        target_ticket["status"] = "Done"
                        target_ticket["resolved_by"] = ev["sender"]
                        target_ticket.setdefault("closed_at", ev.get("datetime"))
                        target_ticket.setdefault("closure_texts", []).append(t_low)
                    elif is_progress:
                        target_ticket["status"] = "In Progress"
                        target_ticket["progress_note"] = text[:30]
                    target_ticket.setdefault("replies", []).append(text)
                    source_audit.append({
                        "message_id": msg_id,
                        "group_name": fs_grp,
                        "sender": ev["sender"],
                        "raw_datetime": ev["raw_datetime"],
                        "quoted_message_id": quoted_id,
                        "audit_status": f"Linked ({link_method}) -> Ticket {target_ticket['message_id']}",
                    })
                else:
                    unlinked.append({
                        "message_id": msg_id,
                        "reason": "Unlinked reply without matching quoted ticket ID",
                        "text": text,
                        "sender": ev["sender"],
                        "raw_datetime": ev["raw_datetime"],
                    })
                continue

            bld, floor, heading = self.parser.extract_building_and_floor(text)
            # "Reminder @Mushahid Hussain" quoting a ticket from before the bot was recording (19-10):
            # a reminder that names no fault and no place is not a new ticket
            if not (corr and corr.get("target_status")) and not bld and not any(k in t_low for k in fault_kws) \
                    and (quoted_id or len(t_low.split()) <= 4):
                unlinked.append({
                    "message_id": msg_id, "reason": "Reminder or reply without a fault or place",
                    "text": text, "sender": ev["sender"], "raw_datetime": ev["raw_datetime"],
                })
                continue
            if not heading:
                # Named place ("GSU Room", "Lobby"…) or the report's generic heading, never message text
                heading = self._extract_named_location(text) or ""

            status = "Pending"
            if corr and corr.get("target_status"):
                status = corr["target_status"]

            # Detect possible repeat of an earlier ticket in same building
            repeat_flag = None
            for prev_t in tickets.values():
                if prev_t.get("building") and prev_t["building"] == bld:
                    if same_issue(text, prev_t["text"]):
                        prev_time = format_report_timestamp(prev_t["datetime"])
                        repeat_flag = f"Possible repeat of ticket from {prev_time}"
                        break

            ticket = {
                "message_id": msg_id,
                "datetime": ev["datetime"],
                "raw_datetime": ev["raw_datetime"],
                "building": bld,
                "floor": floor,
                "location_heading": heading,
                "issue": text,
                "text": text,
                "status": status,
                "repeat_flag": repeat_flag,
                "sender": ev["sender"],
                "group_name": fs_grp,
                "photos": ev.get("photos", []),
                "photos_data": ev.get("photos_data", []),
                "quoted_message_id": quoted_id,
                "source_message_ids": ev.get("source_message_ids", [msg_id]),
            }
            tickets[msg_id] = ticket
            source_audit.append({
                "message_id": msg_id,
                "group_name": fs_grp,
                "sender": ev["sender"],
                "raw_datetime": ev["raw_datetime"],
                "quoted_message_id": quoted_id,
                "audit_status": "Valid Ticket",
            })

        _close_repeats(tickets)
        self._auto_close_stale(tickets, self._resolve_date_range(target_date, target_shift)[1])
        ticket_list = self._apply_manual_corrections(list(tickets.values()))
        unique_tickets, flagged_dups = deduplicate_events(ticket_list)

        # Date-range filtering & carry-over (chronic split at CHRONIC_HOURS)
        shift_start, shift_end = self._resolve_date_range(target_date, target_shift)
        is_range_query = target_date in ("week", "month", "all")
        filtered = []
        chronic_tickets = []
        for t in unique_tickets:
            t_dt = t.get("datetime")
            if not t_dt:
                continue
            if shift_start <= t_dt < shift_end:
                t["is_carry_over"] = False
                filtered.append(t)
            elif not is_range_query and t_dt < shift_start and "done" not in t["status"].lower():
                age_hours = (shift_start - t_dt).total_seconds() / 3600
                t_carried = dict(t)
                t_carried["is_carry_over"] = True
                if age_hours >= CHRONIC_HOURS:
                    t_carried["is_chronic"] = True
                    chronic_tickets.append(t_carried)
                else:
                    filtered.append(t_carried)
        unique_tickets = filtered + chronic_tickets

        # Enrich: hours_open, sla_breach, chronic_building_flag, persist to DB
        now_iso = now_dubai().isoformat()
        shift_label = self._date_range_label(target_date, target_shift)
        for t in unique_tickets:
            enrich_ticket(t, "fire_safety", fs_grp, shift_label, now_iso)
        # Closed by the 7-day rule before this period: not shown, but saved so reminders stop
        shown = {t["message_id"] for t in unique_tickets}
        for t in ticket_list:
            if t.get("auto_closed") and t["message_id"] not in shown and "done" in t["status"].lower():
                enrich_ticket(t, "fire_safety", fs_grp, shift_label, now_iso)

        completed = sum(1 for t in unique_tickets if "done" in t["status"].lower())
        total = len(unique_tickets)
        open_count = total - completed
        sla_breaches = sum(1 for t in unique_tickets if t.get("sla_breach"))

        # Safety priority: count only tickets with genuine high-risk keywords
        high_risk_kws = self.config.get("safety_priority", [
            "emergency exit", "exit light", "fire exit", "fire fighting", "fire pump",
            "barrier", "gate", "hanging", "loose", "hazard",
        ])
        safety_count = sum(
            1 for t in unique_tickets
            if any(kw in t["text"].lower() for kw in high_risk_kws)
        )
        prio_str = f"{safety_count} high-risk tickets" if safety_count > 0 else "N/A"

        summary_stats = {
            "completed": completed,
            "total": total,
            "open": open_count,
            "sla_breaches": sla_breaches,
            "safety_priority": prio_str,
            "teams": "N/A",
            "shift_info": shift_label,
        }

        self.last_items["fire_safety"] = unique_tickets
        report_text = generate_fire_safety_report_text(unique_tickets, summary_stats)
        self.last_review["fire_safety"], self.last_audit["fire_safety"] = unlinked + flagged_dups, source_audit
        warehouse.record_run("fire_safety", shift_label, self.last_items.get("fire_safety", []), self.last_review["fire_safety"], self.last_audit["fire_safety"])
        excel_path = generate_generic_report_excel(
            report_title="Fire & Safety Summary – Meydan",
            report_text=report_text,
            events=unique_tickets,
            unlinked_or_needs_review=unlinked + flagged_dups,
            source_audit=source_audit,
            filename_prefix="Meydan_Fire_Safety",
        )

        return {
            "text": report_text,
            "excel_path": str(excel_path),
            "total": total,
            "open": open_count,
            "completed": completed,
            "sla_breaches": sla_breaches,
            "unlinked_count": len(unlinked),
            "items": self._correction_items(unique_tickets),
            "link_stats": self._link_stats(source_audit, unlinked, unique_tickets, shift_start, shift_end),
        }

    # ─────────────────────────────────────────────────────────────
    # REPORT 4: OPERATIONS REPORT (Meydan - Security Team)
    # ─────────────────────────────────────────────────────────────
    def generate_operations(
        self,
        target_date: Optional[str] = None,
        target_shift: Optional[str] = None,
    ) -> Dict[str, Any]:
        target_date, target_shift = self._default_period(target_date, target_shift)

        all_msgs = self.parser.load_messages(load_images=True)  # photos for the 📷 line and Photos sheet
        all_msgs = self._in_window(all_msgs, target_date, target_shift)
        sec_grp = self.config.get("groups", {}).get("operations", "Meydan - Security Team")
        sec_msgs = [m for m in all_msgs if m["group_name"] == sec_grp]
        grouped_events = self.parser.group_media_events(sec_msgs)

        events: List[Dict[str, Any]] = []
        source_audit: List[Dict[str, Any]] = []
        needs_review: List[Dict[str, Any]] = []

        ops_cfg = self.config.get("operations", {})
        completion_kws = ops_cfg.get(
            "completion", ["complet", "done", "finish", "vendors left", "cleared"]
        )

        active_vendors_set = set()

        for ev in grouped_events:
            text = ev["text"]
            t_low = text.lower()
            msg_id = ev["message_id"]

            # Apply date-range filtering
            ev_dt = ev.get("datetime")
            if ev_dt:
                _s, _e = self._resolve_date_range(target_date, target_shift)
                if not (_s <= ev_dt < _e):
                    continue

            # A completion update closes the activity it refers to instead of becoming a new item
            is_completion = _is_completion(t_low, completion_kws)
            if is_completion:
                target, link_method = _find_activity_to_complete(events, ev)
                if target:
                    target["status"] = "Completed"
                    target["completed_by"] = ev["sender"]
                    target["source_message_ids"].append(msg_id)
                    source_audit.append({
                        "message_id": msg_id,
                        "group_name": sec_grp,
                        "sender": ev["sender"],
                        "raw_datetime": ev["raw_datetime"],
                        "quoted_message_id": ev.get("quoted_message_id", ""),
                        "audit_status": f"Linked ({link_method}) completion -> Event {target['message_id']}",
                    })
                    continue

            if self.parser.is_non_operational(text):
                continue

            # "Follow-up please inform to imdaad" chases an earlier report; it is not new vendor work
            if any(f in t_low for f in self.config.get("followup_not_ticket", [])):
                needs_review.append({
                    "message_id": msg_id, "reason": "Follow-up on an earlier report, not an activity",
                    "text": text, "sender": ev["sender"], "raw_datetime": ev["raw_datetime"],
                })
                continue

            # Identify if it is an operational activity (faults belong to maintenance)
            category, vendor_hit = classify_operations_message(text, ops_cfg)

            # Promises, instructions and incident reports are not vendor work. The "Entity: ..." form is
            # also used to log vendor work ("Imdaad Pest Control Team doing the General Spray Treatment")
            not_activity = [k for k in ops_cfg.get("not_activity", []) if not (vendor_hit and k.startswith("entity"))]
            if category == "activity" and any(k in t_low for k in not_activity):
                needs_review.append({
                    "message_id": msg_id, "reason": "Promise, instruction or incident report, not an activity",
                    "text": text, "sender": ev["sender"], "raw_datetime": ev["raw_datetime"],
                })
                continue
            if category == "activity" and not vendor_hit \
                    and _keyword_at_word_start(t_low, ops_cfg.get("parties", [])) is None \
                    and not self.parser.extract_building_and_floor(text)[0] \
                    and not re.search(r"\b(?:floor|level|lobby|parking|podium|rooftop|roof|basement|gate|room)\b", t_low):
                category = "none"   # "Car removed." / "It has be removed": no company, no party, no place

            if category != "activity":
                needs_review.append({
                    "message_id": msg_id,
                    "reason": "Fault report, not an operational activity" if category == "fault"
                    else "Security message without matching operational keywords",
                    "text": text,
                    "sender": ev["sender"],
                    "raw_datetime": ev["raw_datetime"],
                })
                continue

            # Find matching vendor
            vendor_name = "Operations Team"
            vendor_source = None
            inferred_from = None
            vendor_guess = False
            if vendor_hit:
                acronyms = [a.lower() for a in ops_cfg.get("vendor_acronyms", [])]
                vendor_name = vendor_hit.upper() if vendor_hit.lower() in acronyms else vendor_hit.title()
                vendor_source = "named"
            elif (smart := smart_vendor(text, ops_cfg)):
                vendor_name, vendor_source, vendor_guess = smart, "named", True
            else:
                inferred_from = _vendor_from_recent_activity(events, ev.get("datetime"), ops_cfg.get("vendor_inherit_minutes", 60))
                if inferred_from:
                    vendor_name, vendor_source = inferred_from["vendor"], "inferred"
            if vendor_source:
                active_vendors_set.add(vendor_name)

            bld, floor, heading = self.parser.extract_building_and_floor(text)
            if not heading:
                # Named place ("GSU Room", "Lobby"…) or the report's generic heading, never message text
                heading = self._extract_named_location(text) or ""

            # "Reported" until its own text or a later linked update says it is complete
            status = "Completed" if is_completion else "Reported"

            time_str = ev["datetime"].strftime("%I:%M %p") if ev["datetime"] else "N/A"
            photos_data = ev.get("photos_data", [])
            photo_ref = ev.get("photo_ref") or ("Attached in Excel (Sheet: Photos)" if photos_data else "N/A")

            item = {
                "message_id": msg_id,
                "datetime": ev["datetime"],
                "raw_datetime": ev["raw_datetime"],
                "time_str": time_str,
                "building": bld,
                "floor": floor,
                "location_heading": heading,
                "vendor": vendor_name,
                "activity": text,
                "text": text,
                "status": status,
                "sender": ev["sender"],
                "group_name": sec_grp,
                "photos": ev.get("photos", []),
                "photos_data": photos_data,
                "photo_ref": photo_ref,
                "quoted_message_id": ev.get("quoted_message_id", ""),
                "source_message_ids": [msg_id],
                "vendor_source": vendor_source,
                "vendor_guess": vendor_guess,
            }
            events.append(item)
            source_audit.append({
                "message_id": msg_id,
                "group_name": sec_grp,
                "sender": ev["sender"],
                "raw_datetime": ev["raw_datetime"],
                "quoted_message_id": ev.get("quoted_message_id", ""),
                "audit_status": f"Operational Event (vendor inferred from {inferred_from['message_id']})"
                if inferred_from else "Operational Event",
            })

        unique_events, flagged_dups = deduplicate_events(self._apply_manual_corrections(events))
        total = len(unique_events)
        completed = sum(1 for e in unique_events if e["status"] == "Completed")
        reported = total - completed

        shift_info = self._date_range_label(target_date, target_shift)
        summary_stats = {
            "total": total,
            "completed": completed,
            "reported": reported,
            "vendors": ", ".join(sorted(active_vendors_set)) if active_vendors_set else "Operations Team",
            "shift_info": shift_info,
        }

        self.last_items["operations"] = unique_events
        report_text = generate_operations_report_text(unique_events, summary_stats)
        self.last_review["operations"], self.last_audit["operations"] = needs_review + flagged_dups, source_audit
        warehouse.record_run("operations", shift_info, self.last_items.get("operations", []), self.last_review["operations"], self.last_audit["operations"])
        excel_path = generate_generic_report_excel(
            report_title="Operations Summary – Meydan Security",
            report_text=report_text,
            events=unique_events,
            unlinked_or_needs_review=needs_review + flagged_dups,
            source_audit=source_audit,
            filename_prefix="Meydan_Operations",
        )

        return {
            "text": report_text,
            "excel_path": str(excel_path),
            "total": total,
            "completed": completed,
            "reported": reported,
            "items": self._correction_items(unique_events),
        }

    # ─────────────────────────────────────────────────────────────
    # REPORT 5: PARKING VIOLATIONS (Multistory Parking Building Meydan)
    # ─────────────────────────────────────────────────────────────
    def generate_parking_violations(self, target_date: Optional[str] = None) -> Dict[str, Any]:
        all_msgs = self.parser.load_messages(load_images=True)
        all_msgs = self._in_window(all_msgs, target_date, None)
        ms_grp = self.config.get("groups", {}).get("parking_multistory", "Multistory Parking Building Meydan")
        ms_msgs = [m for m in all_msgs if m["group_name"] == ms_grp]
        grouped_events = self.parser.group_media_events(ms_msgs)

        violations: Dict[str, Dict[str, Any]] = {}
        unlinked: List[Dict[str, Any]] = []
        source_audit: List[Dict[str, Any]] = []

        pv_cfg = self.config.get("parking_violation", {})
        reported_kws = pv_cfg.get("reported_replies", ["reported", "notified", "informed"])
        rectified_kws = pv_cfg.get("rectified_replies", ["removed", "rectified", "done"])
        progress_kws = self.config.get("in_progress", ["checking", "notified to", "will replace"])
        link_minutes = self.config.get("reply_link_minutes", 60)

        def latest_open_violation(ev_dt: Optional[datetime]) -> Optional[Dict[str, Any]]:
            best = None
            for v in violations.values():
                v_dt = v.get("datetime")
                is_open = v["status"] == "Reported" or v["status"].startswith("In Progress")
                if is_open and isinstance(v_dt, datetime) and isinstance(ev_dt, datetime) \
                        and 0 < (ev_dt - v_dt).total_seconds() <= link_minutes * 60 \
                        and (best is None or v_dt > best["datetime"]):
                    best = v
            return best

        for ev in grouped_events:
            msg_id = ev["message_id"]
            text = ev["text"]
            quoted_id = ev.get("quoted_message_id", "")
            t_low = text.lower()

            # A WhatsApp Reply to a known violation is always a follow-up; otherwise a new violation wins
            quoted_target = find_ticket_by_id(violations, quoted_id) if quoted_id else None
            parsed_viol = None if quoted_target else self.parser.parse_parking_violation(ev)
            if parsed_viol:
                violations[msg_id] = parsed_viol
                source_audit.append({
                    "message_id": msg_id,
                    "group_name": ms_grp,
                    "sender": ev["sender"],
                    "raw_datetime": ev["raw_datetime"],
                    "quoted_message_id": quoted_id,
                    "audit_status": "Parking Violation",
                })
                continue

            is_rectified = is_closure_text(t_low, rectified_kws)
            is_reported = is_closure_text(t_low, reported_kws)
            is_progress = any(p in t_low for p in progress_kws)
            is_ack = self.parser.is_non_operational(text) or "updated:" in t_low
            if not (quoted_target or is_rectified or is_reported or is_progress or is_ack):
                continue  # unrelated group traffic (slot counts, chatter)

            target, link_method = quoted_target, "quoted"
            if not target and (is_rectified or is_reported or is_progress):
                target, link_method = latest_open_violation(ev.get("datetime")), "proximity"
            if not target:
                unlinked.append({
                    "message_id": msg_id,
                    "reason": "Unlinked violation follow-up reply",
                    "text": text,
                    "sender": ev["sender"],
                    "raw_datetime": ev["raw_datetime"],
                })
                continue

            if is_rectified:
                target["status"] = "Rectified"
                target["resolved_by"] = ev["sender"]
            elif is_reported:
                target["status"] = "Closed – reported to concerned department"
                target["resolved_by"] = ev["sender"]
            elif is_progress:
                target["status"] = f"In Progress ({text[:30]})"
            target.setdefault("source_message_ids", [target["message_id"]]).append(msg_id)
            source_audit.append({
                "message_id": msg_id,
                "group_name": ms_grp,
                "sender": ev["sender"],
                "raw_datetime": ev["raw_datetime"],
                "quoted_message_id": quoted_id,
                "audit_status": f"Linked ({link_method}) reply -> Violation {target['message_id']}",
            })

        viol_list = list(violations.values())
        unique_violations, flagged_dups = deduplicate_events(viol_list)
        unique_violations, period_label = self._filter_to_period(unique_violations, target_date)

        total = len(unique_violations)
        rectified = sum(1 for v in unique_violations if "rectified" in v["status"].lower())
        closed = sum(1 for v in unique_violations if v["status"].lower().startswith("closed"))
        pending = total - rectified - closed

        summary_stats = {
            "total": total,
            "rectified": rectified,
            "closed": closed,
            "pending": pending,
        }

        self.last_items["violations"] = unique_violations
        report_text = self._with_period_line(
            generate_parking_violations_report_text(unique_violations, summary_stats), period_label
        )

        thumb_cfg = self.config.get("violations_excel", {})
        self.last_review["violations"], self.last_audit["violations"] = unlinked + flagged_dups, source_audit
        warehouse.record_run("violations", period_label or "All", self.last_items.get("violations", []), self.last_review["violations"], self.last_audit["violations"])
        excel_result = generate_violations_excel(
            report_title="Parking Violations Summary – Meydan",
            report_text=report_text,
            events=unique_violations,
            unlinked_or_needs_review=unlinked + flagged_dups,
            source_audit=source_audit,
            filename_prefix="Meydan_Parking_Violations",
            thumbnail_max_side=thumb_cfg.get("thumbnail_max_side", 160),
            thumbnail_quality=thumb_cfg.get("thumbnail_quality", 70),
        )

        excel_path = excel_result["excel_path"]
        file_size = excel_result["file_size_bytes"]
        photo_mapping = excel_result["photo_mapping"]

        print(f"📊 Violations Excel: {excel_path.name} ({file_size:,} bytes)")
        if photo_mapping:
            print("📷 Photo mapping (message row → image):")
            for pm in photo_mapping:
                print(f"   Row {pm['excel_row']} | MsgID {pm['message_id']} | {pm['image_file']} | {pm['thumb_px']} px")
        else:
            print("📷 No photos mapped to violations.")

        return {
            "text": report_text,
            "excel_path": str(excel_path),
            "file_size_bytes": file_size,
            "photo_mapping": photo_mapping,
            "total": total,
            "rectified": rectified,
            "closed": closed,
            "pending": pending,
        }

    # ─────────────────────────────────────────────────────────────
    # REPORT 6: VEHICLE PERMISSIONS (Parking Team at Meydan)
    # ─────────────────────────────────────────────────────────────
    def generate_vehicle_permissions(self, target_date: Optional[str] = None) -> Dict[str, Any]:
        all_msgs = self.parser.load_messages()
        all_msgs = self._in_window(all_msgs, target_date, None)
        pt_grp = self.config.get("groups", {}).get("parking_team", "Parking Team at Meydan")
        pt_msgs = [m for m in all_msgs if m["group_name"] == pt_grp]
        grouped_events = self.parser.group_media_events(pt_msgs)

        permissions: Dict[str, Dict[str, Any]] = {}
        unlinked: List[Dict[str, Any]] = []
        source_audit: List[Dict[str, Any]] = []

        vp_cfg = self.config.get("vehicle_permission", {})
        perm_replies = [r.lower() for r in vp_cfg.get("replies", ["parked in vip slot", "noted"])]
        link_minutes = vp_cfg.get("reply_link_minutes", 120)

        def open_requests_before(ev_dt: Optional[datetime]) -> List[Dict[str, Any]]:
            """Not-yet-parked requests within link_minutes before ev_dt, newest first."""
            out = []
            for pm in permissions.values():
                p_dt = pm.get("datetime")
                if "parked" not in pm["status"].lower() and isinstance(p_dt, datetime) and isinstance(ev_dt, datetime) \
                        and 0 < (ev_dt - p_dt).total_seconds() <= link_minutes * 60:
                    out.append(pm)
            return sorted(out, key=lambda pm: pm["datetime"], reverse=True)

        for ev in grouped_events:
            msg_id = ev["message_id"]
            text = ev["text"]
            quoted_id = ev.get("quoted_message_id", "")
            t_low = text.lower().strip()

            # A WhatsApp Reply to a known request is a follow-up; otherwise a new request wins
            quoted_target = find_ticket_by_id(permissions, quoted_id) if quoted_id else None
            parsed_perm = None if quoted_target else self.parser.parse_vehicle_permission(ev)
            if parsed_perm:
                permissions[msg_id] = parsed_perm
                source_audit.append({
                    "message_id": msg_id,
                    "group_name": pt_grp,
                    "sender": ev["sender"],
                    "raw_datetime": ev["raw_datetime"],
                    "quoted_message_id": quoted_id,
                    "audit_status": "Vehicle Permission Request",
                })
                continue

            is_short = len(t_low.split()) <= vp_cfg.get("reply_max_words", 12)
            is_reply = is_short and (self.parser.is_non_operational(text) or any(r in t_low for r in perm_replies))
            if not (quoted_target or is_reply):
                continue  # slot counts, Rumble area updates, chatter
            if quoted_id and not quoted_target:
                # A Reply to some other message ("Acknowledged" under a notice) is not about the latest request
                unlinked.append({
                    "message_id": msg_id, "reason": "Reply to a message that is not a permission request",
                    "text": text, "sender": ev["sender"], "raw_datetime": ev["raw_datetime"],
                })
                continue

            plate_target = None if quoted_target else _request_for_plate(permissions, text)
            if quoted_target:
                targets, link_method = [quoted_target], "quoted"
            elif plate_target:
                # "FF-71016 parked in the assigned slot." names the car: link to that request
                targets, link_method = [plate_target], "plate"
            else:
                candidates = open_requests_before(ev.get("datetime"))
                # "All noted" acknowledges every open request; anything else the latest one
                targets = candidates if t_low.startswith("all ") else candidates[:1]
                link_method = "proximity"
            if not targets:
                unlinked.append({
                    "message_id": msg_id,
                    "reason": "Unlinked permission reply",
                    "text": text,
                    "sender": ev["sender"],
                    "raw_datetime": ev["raw_datetime"],
                })
                continue

            for tg in targets:
                if "parked" in t_low:
                    tg["status"] = "Parked in VIP slot" if "vip" in t_low else "Parked in assigned slot"
                elif tg["status"] == "Pending":
                    tg["status"] = "Noted"
                tg.setdefault("source_message_ids", [tg["message_id"]]).append(msg_id)
                source_audit.append({
                    "message_id": msg_id,
                    "group_name": pt_grp,
                    "sender": ev["sender"],
                    "raw_datetime": ev["raw_datetime"],
                    "quoted_message_id": quoted_id,
                    "audit_status": f"Linked ({link_method}) reply -> Permission {tg['message_id']}",
                })

        perm_list = list(permissions.values())
        unique_perms, flagged_dups = deduplicate_events(perm_list)
        unique_perms, period_label = self._filter_to_period(unique_perms, target_date)

        total = len(unique_perms)
        parked = sum(1 for p in unique_perms if "parked" in p["status"].lower())
        pending = total - parked

        summary_stats = {
            "total": total,
            "parked": parked,
            "pending": pending,
        }

        self.last_items["permissions"] = unique_perms
        report_text = self._with_period_line(
            generate_vehicle_permissions_report_text(unique_perms, summary_stats), period_label
        )
        self.last_review["permissions"], self.last_audit["permissions"] = unlinked + flagged_dups, source_audit
        warehouse.record_run("permissions", period_label or "All", self.last_items.get("permissions", []), self.last_review["permissions"], self.last_audit["permissions"])
        excel_path = generate_generic_report_excel(
            report_title="Vehicle Permission Requests – Meydan",
            report_text=report_text,
            events=unique_perms,
            unlinked_or_needs_review=unlinked + flagged_dups,
            source_audit=source_audit,
            filename_prefix="Meydan_Vehicle_Permissions",
        )

        return {
            "text": report_text,
            "excel_path": str(excel_path),
            "total": total,
            "parked": parked,
            "pending": pending,
        }

    # ─────────────────────────────────────────────────────────────
    # HELPERS (used by multiple reports)
    # ─────────────────────────────────────────────────────────────
    def _extract_building(self, text: str) -> Optional[str]:
        pat = self.config.get(
            "building_regex",
            r"\b(?:(?:building|bldg|block|gate|tower|zone)\s*[:/-]?\s*([PNMQ])|([PNMQ])\s*[:/-]?\s*(?:building|bldg|block|gate|tower|zone|level))\b",
        )
        m = re.search(pat, text, re.IGNORECASE)
        if not m:
            return None
        return next((g for g in m.groups() if g), None) or None

    def _extract_floor(self, text: str) -> Optional[str]:
        m = re.search(self.config.get("floor_regex", r"(ground floor|\bgf\b|\d(?:st|nd|rd|th) floor|level \d)"), text, re.IGNORECASE)
        return m.group(0).strip().title() if m else None

    def _get_shift_label(self, dt: datetime) -> str:
        shifts = self.config.get("timing", {}).get("shifts", {})
        day_start = time(*map(int, shifts.get("day", {}).get("start", "05:00").split(":")))
        day_end = time(*map(int, shifts.get("day", {}).get("end", "17:00").split(":")))
        t = dt.time()
        shift = "Day" if day_start <= t < day_end else "Night"
        return f"{shift} Shift – {dt.strftime('%d %b %Y')}"

    def _extract_named_location(self, text: str) -> Optional[str]:
        t_low = text.lower()
        for loc in self.config.get("cleaning_locations", []):
            if loc in t_low:
                return " ".join(w.upper() if w in self.config.get("location_acronyms", []) else w.title() for w in loc.split())
        return None

    # ─────────────────────────────────────────────────────────────
    # REPORT 7: CLEANING SUMMARY (cleaning matters at meydan)
    # ─────────────────────────────────────────────────────────────
    def generate_cleaning(self, target_date: Optional[str] = None) -> Dict[str, Any]:
        """Report 7 — Cleaning Summary – Meydan (group: cleaning matters at meydan)."""
        all_msgs = self.parser.load_messages(load_images=False)
        all_msgs = self._in_window(all_msgs, target_date, None)
        grp_name = self.config.get("groups", {}).get("cleaning", "cleaning matters at meydan")
        grp_msgs = [m for m in all_msgs if m["group_name"] == grp_name]
        grouped_events = self.parser.group_media_events(grp_msgs)

        tickets: Dict[str, Dict[str, Any]] = {}
        unlinked: List[Dict[str, Any]] = []
        source_audit: List[Dict[str, Any]] = []

        fault_kws = self.config.get("fault", [])
        closure_kws = self.config.get("closure", [])
        closure_exact = self.config.get("closure_exact", [])
        in_progress_kws = self.config.get("in_progress", [])
        exclude_exact = [e.lower() for e in self.config.get("exclude", {}).get("exact_replies", [])]
        cleaning_kws = self.config.get("cleaning_keywords", [
            "clean", "sweep", "mop", "spill", "dirty", "waste", "trash", "garbage",
            "housekeeping", "house keeping", "stain", "leak", "leaking", "wet floor",
            "sanitize", "sanitise", "disinfect",
            "نظاف", "تنظيف", "كنس", "سكب", "قمامة", "نفايات", "مسح", "تعقيم",
        ])
        priority_high_kws = self.config.get("cleaning_priority_high", [
            "blood", "vomit", "feces", "biohazard", "urgent clean",
        ])
        # Build exclusion rules: skip message if vendor AND keyword both match
        exclusion_rules = self.config.get("cleaning_exclude_if_also", [])

        def _is_excluded_by_rule(t_low: str) -> bool:
            for rule in exclusion_rules:
                vendor = rule.get("vendor", "").lower()
                keyword = rule.get("keyword", "").lower()
                if vendor and keyword and vendor in t_low and keyword in t_low:
                    return True
            return False

        for ev in grouped_events:
            msg_id = ev["message_id"]
            text = ev["text"]
            quoted_id = ev.get("quoted_message_id", "")
            text_lower = text.lower().strip()

            # Skip trivial messages
            if text_lower in exclude_exact or len(text_lower) <= 2:
                continue

            # Skip scheduled vendor visits (e.g. Rose Garden watering)
            if _is_excluded_by_rule(text_lower):
                source_audit.append({
                    "message_id": msg_id, "group_name": grp_name,
                    "sender": ev["sender"], "raw_datetime": ev["raw_datetime"],
                    "quoted_message_id": quoted_id, "audit_status": "Excluded (vendor routine)",
                })
                continue

            # Closure / progress replies ("Cleaned", "Pantry spill cleaned"), quoted or not, update
            # the task they answer (same linking as maintenance); checked before the short-text
            # spam filter so a one-word "Done" is not thrown away.
            is_closure = (is_closure_text(text_lower, closure_kws) or _is_exact_closure(text, closure_exact)
                          or _is_reply_ok(ev, text_lower))
            is_progress = any(k in text_lower for k in in_progress_kws)

            if is_closure or is_progress:
                target, link_method = self._link_reply(tickets, ev, quoted_id, is_fix=is_closure or is_progress)
                if target:
                    if is_closure:
                        target["status"] = "Done"
                        target["resolved_by"] = ev["sender"]
                        target.setdefault("closed_at", ev.get("datetime"))
                        target.setdefault("closure_texts", []).append(text_lower)
                    else:
                        target["status"] = f"In Progress ({text[:40]})"
                    source_audit.append({
                        "message_id": msg_id, "group_name": grp_name,
                        "sender": ev["sender"], "raw_datetime": ev["raw_datetime"],
                        "quoted_message_id": quoted_id,
                        "audit_status": f"Linked ({link_method}) -> Ticket {target['message_id']}",
                    })
                else:
                    unlinked.append({
                        "message_id": msg_id, "reason": "Unlinked cleaning reply",
                        "text": text, "sender": ev["sender"], "raw_datetime": ev["raw_datetime"],
                    })
                continue

            # Skip spam: less than 5 words and no location pattern
            if len(text_lower.split()) < 5 and not self._extract_building(text) and not self._extract_named_location(text):
                unlinked.append({
                    "message_id": msg_id, "reason": "Too short, no location — likely spam or noise",
                    "text": text, "sender": ev["sender"], "raw_datetime": ev["raw_datetime"],
                })
                continue

            is_fault = any(re.search(r'\b' + re.escape(k) + r'\b', text_lower) for k in fault_kws)
            is_cleaning_task = any(k in text_lower for k in cleaning_kws)

            if is_fault or is_cleaning_task:
                building = self._extract_building(text)
                floor = self._extract_floor(text)
                named_loc = self._extract_named_location(text)
                if not (building or floor or named_loc):
                    # "You can clean available areas" is an instruction, not a task: tasks say where
                    unlinked.append({
                        "message_id": msg_id, "reason": "Cleaning message without a location",
                        "text": text, "sender": ev["sender"], "raw_datetime": ev["raw_datetime"],
                    })
                    continue
                priority = "high" if any(k in text_lower for k in priority_high_kws) else "normal"

                tickets[msg_id] = {
                    "message_id": msg_id,
                    "building": building,
                    "floor": floor,
                    "named_location": named_loc,
                    "issue": text,
                    "text": text,
                    "status": "Pending",
                    "priority": priority,
                    "sender": ev["sender"],
                    "raw_datetime": ev["raw_datetime"],
                    "datetime": ev.get("datetime"),
                    "source_message_ids": [msg_id],
                    "quoted_message_id": quoted_id,
                }
                source_audit.append({
                    "message_id": msg_id, "group_name": grp_name,
                    "sender": ev["sender"], "raw_datetime": ev["raw_datetime"],
                    "quoted_message_id": quoted_id, "audit_status": "Cleaning Task",
                })

        ticket_list = list(tickets.values())
        # Sort high-priority tickets first
        ticket_list.sort(key=lambda t: (0 if t.get("priority") == "high" else 1))
        unique_tickets, flagged_dups = deduplicate_events(ticket_list)

        unique_tickets, period_label = self._filter_to_period(unique_tickets, target_date)
        shift_label = period_label or self._get_shift_label(now_dubai())

        total = len(unique_tickets)
        completed = sum(1 for t in unique_tickets if "done" in t["status"].lower())
        open_count = total - completed
        high_priority = sum(1 for t in unique_tickets if t.get("priority") == "high")

        summary_stats = {
            "total": total, "completed": completed,
            "open": open_count, "high_priority": high_priority,
        }
        report_text = generate_cleaning_report_text(shift_label, unique_tickets, summary_stats)

        excel_path = generate_generic_report_excel(
            report_title="Cleaning Summary – Meydan",
            report_text=report_text,
            events=unique_tickets,
            unlinked_or_needs_review=unlinked + flagged_dups,
            source_audit=source_audit,
            filename_prefix="Meydan_Cleaning",
        )

        return {
            "text": report_text,
            "excel_path": str(excel_path),
            "total": total,
            "completed": completed,
            "open": open_count,
            "high_priority": high_priority,
        }

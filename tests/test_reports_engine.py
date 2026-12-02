"""Comprehensive automated test suite for Meydan Reports Automation Engine."""

import tempfile

import openpyxl
import unittest
from unittest import mock
from datetime import datetime, timedelta
from pathlib import Path

from reports_engine.date_utils import (
    DUBAI_TZ,
    normalize_datetime_string,
    parse_datetime,
    get_shift_for_timestamp,
    is_within_freshness,
)
from reports_engine import tickets_db
from live_data import requires_live_data
from reports_engine.config_loader import get_config
from reports_engine.manager import ReportsManager, _keyword_at_word_start, _is_completion, _find_activity_to_complete, classify_operations_message, _vendor_from_recent_activity, _is_exact_closure, find_open_ticket_by_shared_word, is_closure_text
from reports_engine.repair_tickets import repair_tickets
from reports_engine.email_reader import parse_parking_email_body
from reports_engine.sender_resolver import SenderResolver
from reports_engine.deduplicator import deduplicate_events
from reports_engine.whatsapp_parser import WhatsAppParser
from reports_engine.report_generators import (
    generate_parking_report_text,
    generate_maintenance_report_text,
    generate_fire_safety_report_text,
)


class TestDateUtils(unittest.TestCase):
    def test_arabic_numerals_normalization(self):
        raw = "١١‏/١٠‏/٢٠٢٦، ١٠:٢٩:٤٥ ص"
        norm = normalize_datetime_string(raw)
        self.assertIn("11/10/2026", norm)
        self.assertIn("AM", norm)

    def test_parse_datetime_arabic(self):
        raw = "١١‏/١٠‏/٢٠٢٦، ١٠:٢٩:٤٥ ص"
        dt = parse_datetime(raw)
        self.assertIsNotNone(dt)
        self.assertEqual(dt.year, 2026)
        self.assertEqual(dt.month, 10)
        self.assertEqual(dt.day, 11)
        self.assertEqual(dt.hour, 10)
        self.assertEqual(dt.minute, 29)

    def test_parse_datetime_western_12h(self):
        raw = "10/11/2026, 02:59:22 PM"
        dt = parse_datetime(raw)
        self.assertIsNotNone(dt)
        self.assertEqual(dt.year, 2026)
        self.assertEqual(dt.month, 10)
        self.assertEqual(dt.day, 11)
        self.assertEqual(dt.hour, 14)

    def test_parse_datetime_bot_us_format_day_le_12(self):
        dt = parse_datetime("10/12/2026, 06:12:22 AM")
        self.assertEqual((dt.month, dt.day, dt.hour), (10, 12, 6))

    def test_parse_datetime_24h_is_day_first(self):
        dt = parse_datetime("10/12/2026, 18:12")
        self.assertEqual((dt.month, dt.day), (12, 10))

    def test_shift_assignment(self):
        # Day shift: 05:00 to 16:59:59
        dt_day = datetime(2026, 10, 13, 10, 30, tzinfo=DUBAI_TZ)
        shift, s_date = get_shift_for_timestamp(dt_day)
        self.assertEqual(shift, "Day")
        self.assertEqual(s_date, "13-10-2026")

        # Night shift at 20:00
        dt_night = datetime(2026, 10, 13, 20, 0, tzinfo=DUBAI_TZ)
        shift, s_date = get_shift_for_timestamp(dt_night)
        self.assertEqual(shift, "Night")
        self.assertEqual(s_date, "13-10-2026")

        # Night shift after midnight (03:00) belongs to previous evening shift
        dt_early_morn = datetime(2026, 10, 14, 3, 0, tzinfo=DUBAI_TZ)
        shift, s_date = get_shift_for_timestamp(dt_early_morn)
        self.assertEqual(shift, "Night")
        self.assertEqual(s_date, "13-10-2026")

    def test_freshness_window(self):
        slot_dt = datetime(2026, 10, 13, 12, 0, tzinfo=DUBAI_TZ)
        # Message 30 mins before -> Fresh
        msg_30m = datetime(2026, 10, 13, 11, 30, tzinfo=DUBAI_TZ)
        self.assertTrue(is_within_freshness(msg_30m, slot_dt, window_minutes=60))

        # Message 75 mins before -> Stale
        msg_75m = datetime(2026, 10, 13, 10, 45, tzinfo=DUBAI_TZ)
        self.assertFalse(is_within_freshness(msg_75m, slot_dt, window_minutes=60))

        # Message after slot time -> Not before
        msg_after = datetime(2026, 10, 13, 12, 5, tzinfo=DUBAI_TZ)
        self.assertFalse(is_within_freshness(msg_after, slot_dt, window_minutes=60))


class TestEmailParsingAndArithmetic(unittest.TestCase):
    def setUp(self):
        self.sample_valid_email = """
MEYDAN PARKING
Date: 13-10-2026
Time: 12:00

🏢 *P BUILDING*
- Total Slots: 71
- Cars Parked: 50 🚗
- Empty Slots: 21 ✅

🏢 *N BUILDING*
- Total Slots: 77
- Cars Parked: 60 🚗
- Empty Slots: 17 ✅

🏢 *M BUILDING*
- Total Slots: 165
- Cars Parked: 100 🚗
- Empty Slots: 65 ✅

🏢 *Q BUILDING*
- Total Slots: 146
- Cars Parked: 90 🚗
- Empty Slots: 56 ✅

📊 *TOTAL SUMMARY* = 459
- Total Cars Entered: 350 ⬇️
- Total Cars Parked: 300
- Total Empty Slots: 159
"""

    def test_parse_valid_email(self):
        res = parse_parking_email_body(self.sample_valid_email)
        self.assertIsNotNone(res)
        self.assertEqual(res["date"], "13-10-2026")
        self.assertEqual(res["time"], "12:00")
        self.assertEqual(res["buildings"]["P"]["cars_parked"], 50)
        self.assertEqual(res["buildings"]["N"]["cars_parked"], 60)
        self.assertEqual(res["buildings"]["M"]["cars_parked"], 100)
        self.assertEqual(res["buildings"]["Q"]["cars_parked"], 90)
        self.assertEqual(res["summary"]["total_cars_entered"], 350)
        self.assertEqual(res["summary"]["total_cars_parked"], 300)
        self.assertEqual(res["summary"]["total_empty_slots"], 159)
        self.assertTrue(res["validation_passed"])
        self.assertEqual(len(res["discrepancies"]), 0)

    def test_email_arithmetic_discrepancy(self):
        # Tamper total parked to 320 instead of 300 (sum 50+60+100+90 = 300)
        bad_email = self.sample_valid_email.replace("Total Cars Parked: 300", "Total Cars Parked: 320")
        res = parse_parking_email_body(bad_email)
        self.assertIsNotNone(res)
        self.assertFalse(res["validation_passed"])
        self.assertTrue(any("Arithmetic mismatch" in d for d in res["discrepancies"]))


class TestSenderResolver(unittest.TestCase):
    def test_mention_resolution(self):
        resolver = SenderResolver()
        resolver.register_sender("~Md Saiful Mia 🇦🇪 (102809152299018)")
        resolver.register_sender("Masrawy (214203004629128)")

        text = "Staff car reported by @102809152299018 please contact @214203004629128"
        resolved = resolver.resolve_mentions(text)
        self.assertIn("@Md Saiful Mia", resolved)
        self.assertIn("@Masrawy", resolved)
        self.assertNotIn("@102809152299018", resolved)


class TestDeduplication(unittest.TestCase):
    def test_cross_group_duplicate_merge(self):
        dt = datetime(2026, 10, 13, 14, 0, tzinfo=DUBAI_TZ)
        events = [
            {
                "message_id": "MSG_001",
                "group_name": "Meydan FM Team💪",
                "building": "M",
                "floor": "1st Floor",
                "text": "Inside Room No. 2 AC cooling is low need to check",
                "datetime": dt,
            },
            {
                "message_id": "MSG_002",
                "group_name": "Meydan - Security Team",
                "building": "M",
                "floor": "1st Floor",
                "text": "Inside Room No 2 AC cooling is low need to check",
                "datetime": dt + timedelta(minutes=10),
            },
        ]
        unique, uncertain = deduplicate_events(events)
        self.assertEqual(len(unique), 1)
        self.assertEqual(len(uncertain), 0)
        self.assertIn("MSG_001", unique[0]["source_message_ids"])
        self.assertIn("MSG_002", unique[0]["source_message_ids"])

    def test_uncertain_near_match_flagged(self):
        dt = datetime(2026, 10, 13, 14, 0, tzinfo=DUBAI_TZ)
        events = [
            {
                "message_id": "MSG_A",
                "building": "M",
                "text": "Glass door handle loose near main entrance",
                "datetime": dt,
            },
            {
                "message_id": "MSG_B",
                "building": "M",
                "text": "Glass door not closing smoothly near entrance",
                "datetime": dt + timedelta(minutes=15),
            },
        ]
        unique, uncertain = deduplicate_events(events, similarity_threshold=0.85)
        self.assertEqual(len(unique), 2)
        self.assertTrue(len(uncertain) >= 1)


class TestReportParsersAndLinking(unittest.TestCase):
    def setUp(self):
        self.parser = WhatsAppParser()

    def test_smart_parking_parsing(self):
        sample = """
@Security
Cars entered as of 14 o'clock = 887
Cars parked as of 14 o'clock = 866

Cars parked outside = 11
"""
        res = self.parser.parse_smart_parking(sample)
        self.assertIsNotNone(res)
        self.assertEqual(res["hour_written"], 14)
        self.assertEqual(res["cars_entered"], 887)
        self.assertEqual(res["occupied_slots"], 866)
        self.assertEqual(res["empty_slots"], 887 - 866)
        self.assertEqual(res["outside_cars"], 11)

    def test_ramp_service_road_parsing(self):
        sample = """
Parking Occupany Report
Date : 13-10-2026
Time 12:00 PM
Podium Parking Total Slots : 127
Customer and visitor cars : 45
P.o.d Cars : 5
Staff Cars : 30
Total cars Entered at ramp area : 120
Total cars parked at ramp Area : 80
Total Slot Service Road : 127
Total Car Entered Service Road : 50
Total Car parked at service road : 35
Partially Blocked Parking : 2
"""
        res = self.parser.parse_ramp_service_road(sample)
        self.assertIsNotNone(res)
        self.assertEqual(res["customer_visitor"], 45)
        self.assertEqual(res["pod_cars"], 5)
        self.assertEqual(res["staff_cars"], 30)
        self.assertEqual(res["total_cars_parked_ramp"], 80)
        self.assertEqual(res["service_road_slots"], 127)
        self.assertEqual(res["service_road_parked"], 35)
        self.assertEqual(res["partially_blocked_parking"], 2)

    def test_rumble_area_parsing(self):
        sample = "Date 13th October 2026 / Rumble area location / Time09:30AM / Total car's parking at Rumble area now are 25 car's / Bus 🚌 02 car"
        res = self.parser.parse_rumble_area(sample)
        self.assertIsNotNone(res)
        self.assertEqual(res["total_cars"], 25)
        self.assertEqual(res["bus"], 2)

    def test_parking_violation_parsing(self):
        event = {
            "message_id": "V_001",
            "datetime": datetime.now(DUBAI_TZ),
            "raw_datetime": "13-10-2026 11:00 AM",
            "sender": "Ahmed (Security)",
            "group_name": "Multistory Parking Building Meydan",
            "text": "Staff parked his non-electric car on EV fast charging slot 399 on level 4 Kindly notify concern department",
            "photos": ["thumb_v1.jpg"],
        }
        res = self.parser.parse_parking_violation(event)
        self.assertIsNotNone(res)
        self.assertEqual(res["level"], "Level 4")
        self.assertEqual(res["slot_no"], "399")

    def test_vehicle_permission_parsing(self):
        event = {
            "message_id": "P_001",
            "datetime": datetime.now(DUBAI_TZ),
            "raw_datetime": "13-10-2026 09:30 AM",
            "sender": "Operations Admin (971501234567)",
            "group_name": "Parking Team at Meydan",
            "text": "Kindly allow this vehicle in smart parking / VIP parking slot. Plate no : 4 / 69888 Car make :GMC only for 3 days from today 13/10/2026 until 15/10/2026",
            "photos": [],
        }
        res = self.parser.parse_vehicle_permission(event)
        self.assertIsNotNone(res)
        self.assertEqual(res["plate_no"], "4 / 69888")
        self.assertEqual(res["car_make"], "GMC")
        self.assertIn("3 days", res["validity"])


class TestReportFormatting(unittest.TestCase):
    def test_parking_layout_reproduction(self):
        report = generate_parking_report_text(
            report_date="13-10-2026",
            report_time="14:00",
            email_data=None,
            smart_data={"total_slots": 887, "cars_entered": 500, "occupied_slots": 400, "empty_slots": 487, "outside_cars": 10},
            ramp_data={"customer_visitor": 30, "pod_cars": 2, "staff_cars": 20, "total_cars_entered_ramp": 70, "total_cars_parked_ramp": 52, "service_road_entered": 40, "service_road_parked": 25, "partially_blocked_parking": 1},
            rumble_data={"total_cars": 15, "bus": 1},
        )
        self.assertIn("🅿️ *MEYDAN PARKING*", report)
        self.assertIn("🏢 *P BUILDING*", report)
        self.assertIn("📊 *TOTAL SUMMARY* = 459", report)
        self.assertIn("🅿️ *SMART PARKING SUMMARY REPORT*", report)
        self.assertIn("🅿️ *Ramp Area Location*\n\n- Total Slots Designated : 127", report)
        self.assertIn("🛣️ *Service Road*\n\n• Total Slots : 127", report)
        self.assertIn("🏁 *Rumble Area*", report)


class TestOperationsKeywordMatching(unittest.TestCase):
    def setUp(self):
        ops = get_config()["operations"]
        self.vendors, self.activities = ops["vendors"], ops["activities"]

    def _included(self, text):
        t = text.lower()
        return bool(_keyword_at_word_start(t, self.vendors) or _keyword_at_word_start(t, self.activities))

    def test_word_forms_and_new_vendors_are_included(self):
        # Real Security Team messages from 14-10-2026 that the exact-word list missed
        self.assertTrue(self._included("These two sofa are shifted from p building to N building"))
        self.assertTrue(self._included("Al zawaya company staff remove 6 damaged chairs in m building 4th floor"))
        self.assertEqual(_keyword_at_word_start("al zawaya company staff remove", self.vendors), "al zawaya")
        self.assertEqual(_keyword_at_word_start("eurosec vendor is removing the 1 camera", self.vendors), "eurosec")
        for text in ("Table installation work done", "Chairs removed", "Boxes delivered to Q building"):
            self.assertTrue(self._included(text), text)

    def test_keywords_only_match_at_word_start(self):
        # "arki" used to match inside "parking"; bare "shift" is not a keyword (handover chatter)
        self.assertIsNone(_keyword_at_word_start("m building back side parking barrier", self.vendors))
        self.assertFalse(self._included("Night shift guard reporting, all clear"))
        self.assertFalse(self._included("Download the attendance sheet"))

    def test_guard_fault_reports_are_not_operations(self):
        # Real fault reports from 11-14 Oct 2026; they belong to maintenance, not operations
        ops = get_config()["operations"]
        faults = ops["fault_markers"]
        for text in (
            "The light near the Q Building Ground Floor near exit door is not working. Kindly inform Imdaad",
            "Two external lights installed above the elevators are not working and require maintenance.",
            "Q building first floor Speed Gate is out of service",
        ):
            t = text.lower()
            vendor = _keyword_at_word_start(t, self.vendors)
            act = _keyword_at_word_start(t, self.activities)
            self.assertIsNotNone(_keyword_at_word_start(t, faults), text)
            self.assertFalse(vendor and act, text)  # fault wins unless vendor AND activity both match
        # Vendor work on a faulty asset still counts
        t = "kone vendor installing new rope on the lift that is out of service"
        self.assertTrue(_keyword_at_word_start(t, self.vendors) and _keyword_at_word_start(t, self.activities))


# (message, expected category, expected vendor or None). Add a row whenever a keyword is added.
OPERATIONS_SCENARIOS = [
    # Real messages, 11-14 Oct 2026
    ("Al zawaya company staff remove 6 damaged chairs in m building 4th floor", "activity", "al zawaya"),
    ("These two sofa are shifted from p building to N building", "activity", None),
    ("M Building 1st Floor Group Engineering Dep, Eurosec vendor is Removing the 1 Camera.", "activity", "eurosec"),
    ("Q-Building, GF, House keeping kept office chairs and they will remove this today evening", "activity", "housekeeping"),
    ("GSU room flower watering is on going by Rose garden team", "activity", "rose garden"),
    ("Q building first floor Speed Gate is out of service", "fault", None),
    ("The light near the Q Building Ground Floor near exit door is not working. Kindly inform Imdaad", "fault", "imdaad"),
    ("Two external lights installed above the elevators are not working and require maintenance.", "fault", None),
    ("P building ground floor inside service lift one light not working need to check by technician", "fault", None),
    ("Leave Details : Full name : X Staff Id :104059 Start Date : 27 September 2027", "none", None),
    # Moving, delivery, waste
    ("Workers are loading old furniture into the truck at M building basement", "activity", None),
    ("Courier delivered 20 boxes of printer paper to Q building reception", "activity", None),
    ("Emrill staff collected the garbage bags from N building ground floor", "activity", "emrill"),
    ("IT team relocated 4 desktops from P building 2nd floor to 3rd floor", "activity", None),
    ("Supplier dropped off new water dispensers at the pantry", "activity", None),
    ("Pickup of old cartons by Farnek done", "activity", "farnek"),
    # Fit-out, civil, signage, events
    ("Contractor painting the corridor walls in M building 1st floor", "activity", None),
    ("Arki workers drilling the wall for new partition in Q building", "activity", "arki"),
    ("Hot work permit issued, welding work ongoing at service area", "activity", None),
    ("Telecon team changing branding stickers on P building lobby glass", "activity", "telecon"),
    ("Event setup in N building auditorium, chairs arranging by housekeeping", "activity", "housekeeping"),
    ("Workers removing damaged ceiling tiles in Q building corridor", "activity", None),
    # Servicing, testing, visits
    ("Kone technician repairing the lift in M building which is out of service", "activity", "kone"),
    ("Fire alarm testing by Honeywell in N building, alarms may sound", "activity", "honeywell"),
    ("DEWA meter reading visit at Q building electrical room", "activity", "dewa"),
    ("Rentokil pest control fumigation in all pantries tonight", "activity", "rentokil"),
    ("Landscaping team trimming the trees near the main gate", "activity", None),
    ("Civil defence inspection in P building, escorted by security", "activity", None),
    # Faults reported by guards
    ("Water leakage from the ceiling in M building 2nd floor washroom", "fault", None),
    ("N building main door is stuck and not closing", "fault", None),
    ("Power cut in Q building 3rd floor since 10 pm", "fault", None),
    ("AC is not cooling in the security cabin, please check", "fault", None),
    ("Glass door broken at P building entrance", "fault", None),
    ("Paint peeling off the wall near the lift lobby", "fault", None),
    ("Emergency lights are blinking in the parking area", "fault", None),
    # Chatter that must stay out
    ("Good morning team, night shift handover done, all clear", "none", None),
    ("Please everyone submit your annual leave plan", "none", None),
    ("Event in the auditorium tomorrow at 10", "none", None),
    ("Download the attendance sheet from the group", "none", None),
]

COMPLETION_SCENARIOS = [
    ("Table installation work done, vendors left.", True),
    ("Painting work completed in M building corridor", True),
    ("Arki vendor has left the site", True),
    ("Delivery finished, truck left the premises", True),
    ("Area cleared after fumigation", True),
    ("Work not yet completed, vendors will come tomorrow", False),
    ("Fumigation is pending, not done", False),
    ("Barrier on the left side not opening", False),
    ("Shift handover to night team", False),
]


class TestOperationsScenarios(unittest.TestCase):
    def setUp(self):
        self.ops = get_config()["operations"]

    def test_classification_scenarios(self):
        for text, expected_cat, expected_vendor in OPERATIONS_SCENARIOS:
            with self.subTest(text=text):
                self.assertEqual(classify_operations_message(text, self.ops), (expected_cat, expected_vendor))

    def test_completion_scenarios(self):
        for text, expected in COMPLETION_SCENARIOS:
            with self.subTest(text=text):
                self.assertEqual(_is_completion(text.lower(), self.ops["completion"]), expected)



class TestReportPeriodAndOperationsFixes(unittest.TestCase):
    def test_date_without_shift_is_full_operational_day(self):
        with mock.patch.dict("os.environ", {"REPORTS_NOW": "2026-10-15T10:00:00+04:00"}):
            self.assertEqual(ReportsManager._default_period("14-10-2026", None), ("14-10-2026", "Full"))
            self.assertEqual(ReportsManager._default_period(None, None), ("15-10-2026", "Day"))
            self.assertEqual(ReportsManager._default_period("14-10-2026", "Night"), ("14-10-2026", "Night"))
            self.assertEqual(ReportsManager._default_period("week", None), ("week", None))
        # 02:00 on the 15th: "today" still means the 14th's operational day
        with mock.patch.dict("os.environ", {"REPORTS_NOW": "2026-10-15T02:00:00+04:00"}):
            self.assertEqual(ReportsManager._default_period("15-10-2026", None), ("14-10-2026", "Full"))
        start, end = ReportsManager._get_shift_range(None, "14-10-2026", "Full")
        self.assertEqual((start.hour, start.day, end.hour, end.day), (5, 14, 5, 15))

    def test_named_location_heading_and_vendor_alias(self):
        m = ReportsManager()
        self.assertEqual(m._extract_named_location("GSU room flower watering is on going"), "GSU Room")
        aliases = get_config()["operations"]["vendor_aliases"]
        hit = _keyword_at_word_start("q-building, gf, house keeping kept office chairs", get_config()["operations"]["vendors"] + list(aliases))
        self.assertEqual(aliases.get(hit, hit), "housekeeping")

    def test_completion_detection_ignores_negation(self):
        kws = get_config()["operations"]["completion"]
        self.assertTrue(_is_completion("table installation work done, vendors left.", kws))
        self.assertTrue(_is_completion("camera removal completed", kws))
        self.assertFalse(_is_completion("work not yet completed", kws))
        self.assertFalse(_is_completion("right side barrier on the left", kws))

    def test_completion_links_to_related_open_activity(self):
        install = {"message_id": "A1", "status": "Reported", "source_message_ids": ["A1"],
                   "datetime": datetime(2026, 10, 11, 15, 1, tzinfo=DUBAI_TZ),
                   "text": "Fit Movers vendors are installing a new height-adjustable table, work is ongoing."}
        other = {"message_id": "A2", "status": "Reported", "source_message_ids": ["A2"],
                 "datetime": datetime(2026, 10, 11, 14, 59, tzinfo=DUBAI_TZ),
                 "text": "GSU room flower watering is on going by Rose garden team"}
        done = {"message_id": "C1", "quoted_message_id": "", "text": "Table installation work done, vendors left.",
                "datetime": datetime(2026, 10, 11, 16, 21, tzinfo=DUBAI_TZ)}
        target, method = _find_activity_to_complete([other, install], done)
        self.assertEqual((target["message_id"], method), ("A1", "similar"))
        # Quoted reply wins; nothing shared and no quote -> no link; older than 12h -> no link
        self.assertEqual(_find_activity_to_complete([other, install], dict(done, quoted_message_id="A2"))[0]["message_id"], "A2")
        self.assertIsNone(_find_activity_to_complete([other], done)[0])
        late = dict(done, datetime=datetime(2026, 10, 12, 4, 0, tzinfo=DUBAI_TZ))
        self.assertIsNone(_find_activity_to_complete([install], late)[0])


class TestOperationsVendorInference(unittest.TestCase):
    def _ev(self, mid, h, m, vendor, source):
        return {"message_id": mid, "datetime": datetime(2026, 10, 14, h, m, tzinfo=DUBAI_TZ),
                "vendor": vendor, "vendor_source": source}

    def test_unnamed_activity_takes_vendor_of_recent_named_one(self):
        # Real case 14-10-2026: Al Zawaya chairs at 18:08, sofa shifted (no company named) at 18:18
        drawers = self._ev("Z1", 17, 1, "Al Zawaya", "named")
        chairs = self._ev("Z2", 18, 8, "Al Zawaya", "named")
        sofa_time = datetime(2026, 10, 14, 18, 18, tzinfo=DUBAI_TZ)
        self.assertEqual(_vendor_from_recent_activity([drawers, chairs], sofa_time, 60)["message_id"], "Z2")

    def test_no_inference_when_too_old_inferred_or_disabled(self):
        old = self._ev("T1", 15, 0, "Telecon", "named")
        inferred = self._ev("I1", 18, 10, "Telecon", "inferred")
        later = self._ev("L1", 19, 0, "Arki", "named")
        t = datetime(2026, 10, 14, 18, 18, tzinfo=DUBAI_TZ)
        self.assertIsNone(_vendor_from_recent_activity([old], t, 60))          # 3h earlier
        self.assertIsNone(_vendor_from_recent_activity([inferred], t, 60))     # never chain inferences
        self.assertIsNone(_vendor_from_recent_activity([later], t, 60))        # only earlier messages
        self.assertIsNone(_vendor_from_recent_activity([self._ev("Z", 18, 8, "Al Zawaya", "named")], t, 0))


class TestMaintenanceRepliesAndPhotos(unittest.TestCase):
    def test_exact_closures_and_fault_wording(self):
        exact = get_config()["closure_exact"]
        for reply in ("Working", "Working.", "Ok now", "ok now 👍", "Fixed"):
            self.assertTrue(_is_exact_closure(reply, exact), reply)
        for text in ("Technician working on it", "lights not working properly need to check", "Ok"):
            self.assertFalse(_is_exact_closure(text, exact), text)
        # "working ..." phrases must stay out of the substring closure list (see meydan_rules.yaml)
        self.assertFalse(is_closure_text("one of the lights not working properly", get_config()["closure"]))
        # Only "now working ..." is allowed: it can never be part of a negated fault ("not working normal")
        self.assertTrue(all(k.startswith("now working") for k in get_config()["closure"] if "working" in k))

    def test_missing_fault_words_are_now_faults(self):
        faults = get_config()["fault"]
        for text in ("Q building first floor Speed Gate is out of service", "Lift stuck at 3rd floor",
                     "Water leak in washroom", "Glass door broken at entrance"):
            self.assertTrue(any(k in text.lower() for k in faults), text)

    def test_reply_links_to_ticket_sharing_a_word(self):
        d = lambda h, m: datetime(2026, 10, 12, h, m, tzinfo=DUBAI_TZ)
        tickets = {
            "T1": {"message_id": "T1", "status": "Pending", "datetime": d(8, 47), "text": "Pump room hanging light is not working"},
            "T2": {"message_id": "T2", "status": "Pending", "datetime": d(9, 21), "text": "Fire exit signage light is not working"},
            "T3": {"message_id": "T3", "status": "Pending", "datetime": d(9, 30), "text": "AC is not cold in control room"},
            "T4": {"message_id": "T4", "status": "Done", "datetime": d(9, 40), "text": "Lobby light flickering"},
        }
        # Most recent OPEN ticket sharing "light"; the Done one is skipped
        self.assertEqual(find_open_ticket_by_shared_word(tickets, d(10, 59), "Light replaced")["message_id"], "T2")
        # Chatter words never link; too old -> no link
        self.assertIsNone(find_open_ticket_by_shared_word(tickets, d(10, 59), "Follow up please"))
        self.assertIsNone(find_open_ticket_by_shared_word(tickets, d(23, 59), "Light replaced"))

    def test_excel_rows_get_inline_thumbnails(self):
        import io as _io
        from PIL import Image as PILImage
        from reports_engine import excel_exporter
        buf = _io.BytesIO()
        PILImage.new("RGB", (221, 163), (200, 50, 50)).save(buf, format="JPEG")
        events = [
            {"text": "Speed gate out of service", "status": "Pending", "photos_data": [{"bytes": buf.getvalue()}]},
            {"text": "Light not working", "status": "Pending", "photos_data": []},
        ]
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(excel_exporter, "OUTPUT_DIR", Path(tmp)):
            out = excel_exporter.generate_generic_report_excel(
                report_title="t", report_text="t", events=events, unlinked_or_needs_review=[],
                source_audit=[], filename_prefix="Test",
            )
            wb = openpyxl.load_workbook(out)
            ws = wb["Events & Details"]
            self.assertEqual(wb.sheetnames[0], "Events & Details")      # opens on the items, like the messages file
            self.assertEqual(ws["G1"].value, "Photo Preview")
            self.assertEqual(ws._images, [])      # pictures sit inside their cells, not over the sheet
            self.assertEqual(ws["G3"].value, "N/A")
            import zipfile
            with zipfile.ZipFile(out) as z:
                sheet = z.read("xl/worksheets/sheet1.xml").decode()
            self.assertEqual(sheet.count(' t="e" vm="'), 1)   # only the event that has a photo
            self.assertIn('<c r="G2"', sheet.split(' t="e" vm="')[0][-40:])
            self.assertIn("Photos", wb.sheetnames)


class TestUndatedReportsRespectChosenDate(unittest.TestCase):
    """Violations / permissions / cleaning used to ignore the Telegram date and list everything."""

    def setUp(self):
        self.m = ReportsManager()
        d = lambda day, h: datetime(2026, 10, day, h, 0, tzinfo=DUBAI_TZ)
        self.items = [{"id": "13a", "datetime": d(13, 9)}, {"id": "14a", "datetime": d(14, 20)},
                      {"id": "15early", "datetime": d(15, 3)}, {"id": "nodate", "datetime": None}]

    def test_no_date_keeps_everything(self):
        kept, label = self.m._filter_to_period(self.items, None)
        self.assertEqual((len(kept), label), (4, None))

    def test_date_keeps_only_that_operational_day(self):
        kept, label = self.m._filter_to_period(self.items, "13-10-2026")
        self.assertEqual([i["id"] for i in kept], ["13a"])
        self.assertEqual(label, "Full Day (13-10-2026)")
        # 03:00 on the 15th still belongs to the 14th's operational day (05:00 -> 05:00)
        kept, _ = self.m._filter_to_period(self.items, "14-10-2026")
        self.assertEqual([i["id"] for i in kept], ["14a", "15early"])

    def test_period_line_under_title(self):
        text = "# 🚫 Parking Violations Summary – Meydan\n\nNo active parking violations."
        out = ReportsManager._with_period_line(text, "Full Day (15-10-2026)")
        self.assertEqual(out.splitlines()[:3], ["# 🚫 Parking Violations Summary – Meydan", "", "📅 Period: Full Day (15-10-2026)"])
        self.assertEqual(ReportsManager._with_period_line(text, None), text)


class TestParkingViolationsRealDay(unittest.TestCase):
    """Multistory group, 15-10-2026: two overnight-parking violations, Akash replies "Reported"."""

    GROUP = "Multistory Parking Building Meydan"

    def _msg(self, mid, h, m, sender, text, quoted=""):
        dt = datetime(2026, 10, 15, h, m, tzinfo=DUBAI_TZ)
        return {"message_id": mid, "datetime": dt, "raw_datetime": dt.strftime("%m/%d/%Y, %I:%M:%S %p"),
                "group_name": self.GROUP, "sender": sender, "text": text, "media_type": "Text",
                "photo_preview": "", "photos_data": [], "photo_ref": "N/A", "quoted_message_id": quoted}

    def _run(self, msgs, target_date="15-10-2026"):
        m = ReportsManager()
        with mock.patch.object(m.parser, "load_messages", return_value=msgs), \
                tempfile.TemporaryDirectory() as tmp, mock.patch("reports_engine.excel_exporter.OUTPUT_DIR", Path(tmp)):
            return m.generate_parking_violations(target_date=target_date)

    def test_overnight_violations_and_reported_reply_close_ticket(self):
        msgs = [
            self._msg("V1", 3, 52, "beesyal Sunar (86535303090361)", "Smart parking staff overnight car parked at lvl 4 slot 363"),
            self._msg("V2", 7, 7, "JUNIOR (126569045606449)", "@Mohan  Staff parked her car overnight on level 4."),
            self._msg("R1", 7, 31, "Akash (219378423463939)", "Reported", quoted="V2"),
        ]
        res = self._run(msgs, target_date="14-10-2026")  # 03:52 and 07:07 on the 15th -> 14th op-day ends 05:00
        self.assertIn("📍 Level 4, Slot 363", res["text"])
        res = self._run(msgs)
        text = res["text"]
        self.assertIn("Staff parked her car overnight on level 4.", text)
        self.assertIn("✅ Status: Closed – reported to concerned department — Akash", text)
        self.assertIn("• Closed (reported to department): 1", text)
        self.assertEqual(res["closed"], 1)

    def test_unquoted_reply_links_to_latest_open_violation_within_window(self):
        msgs = [
            self._msg("V2", 7, 7, "JUNIOR", "Staff parked her car overnight on level 4."),
            self._msg("R1", 7, 40, "Akash", "Car removed"),
        ]
        self.assertIn("✅ Status: Rectified — Akash", self._run(msgs)["text"])
        late = [msgs[0], self._msg("R2", 9, 30, "Akash", "Reported")]  # 2h23m later -> not linked
        self.assertIn("⚠️ Status: Reported", self._run(late)["text"])

    def test_violation_text_mentioning_reported_is_still_a_violation(self):
        msgs = [self._msg("V3", 8, 0, "JUNIOR", "Car parked overnight on lvl 3 slot 210, reported to supervisor")]
        text = self._run(msgs)["text"]
        self.assertIn("📍 Level 3, Slot 210", text)
        self.assertIn("• Total Violations: 1", text)


def _wa_msg(mid, day, h, m, sec, group, sender, text, media="💬 Text", quoted=""):
    dt = datetime(2026, 10, day, h, m, sec, tzinfo=DUBAI_TZ)
    return {"message_id": mid, "datetime": dt, "raw_datetime": dt.strftime("%m/%d/%Y, %I:%M:%S %p"),
            "group_name": group, "sender": sender, "text": text, "media_type": media,
            "photo_preview": "", "photos_data": [], "photo_ref": "N/A", "quoted_message_id": quoted}


class TestMediaGroupingKeepsSeparateTexts(unittest.TestCase):
    def test_texts_seconds_apart_are_not_merged(self):
        # Real case 15-10 06:23: Akash sent 4 permission requests within seconds
        g, a = "Parking Team at Meydan", "Akash"
        msgs = [_wa_msg(f"P{i}", 15, 6, 23, i * 5, g, a, f"Dear Team, Kindly allow this vehicle. Plate no : X {i}")
                for i in range(4)]
        self.assertEqual(len(WhatsAppParser().group_media_events(msgs)), 4)

    def test_photo_still_attaches_to_its_text(self):
        g, s = "Fire & Safety Team Meydan", "Peace"
        msgs = [
            _wa_msg("T1", 12, 19, 39, 42, g, s, "N building 3rd floor exit light not working", media="📷 Image"),
            _wa_msg("I1", 12, 19, 39, 50, g, s, "(Image)", media="📷 Image"),
            # Real case: a second captioned photo 25s later is a separate fault, not part of the first
            _wa_msg("T2", 12, 19, 40, 7, g, s, "N building 2nd floor exit light not working", media="📷 Image"),
        ]
        evs = WhatsAppParser().group_media_events(msgs)
        self.assertEqual([e["source_message_ids"] for e in evs], [["T1", "I1"], ["T2"]])


class TestVehiclePermissionReplies(unittest.TestCase):
    G = "Parking Team at Meydan"

    def _run(self, msgs):
        m = ReportsManager()
        with mock.patch.object(m.parser, "load_messages", return_value=msgs), \
                tempfile.TemporaryDirectory() as tmp, mock.patch("reports_engine.excel_exporter.OUTPUT_DIR", Path(tmp)):
            return m.generate_vehicle_permissions()

    def test_replies_link_to_latest_request_and_counts_are_ignored(self):
        req = lambda mid, h, mi, plate: _wa_msg(mid, 13, h, mi, 0, self.G, "Akash",
                                                f"Dear Team, Kindly allow this vehicle in VIP parking slot only for today. Plate no : {plate}")
        msgs = [
            req("R1", 7, 54, "EE 80743"),
            _wa_msg("A1", 13, 8, 39, 0, self.G, "Stephen", "Parked in VIP slot @Akash"),
            req("R2", 12, 51, "AA 59845"),
            _wa_msg("A2", 13, 12, 52, 0, self.G, "Stephen", "Acknowledged"),
            _wa_msg("C1", 13, 13, 30, 0, self.G, "Saiful",
                    "*Actual Car Parked Inside at 1.30 PM In* *N: Building* *P: Building* N building total parking 0 :- 02 1 :- 0"),
        ]
        text = self._run(msgs)["text"]
        self.assertRegex(text, r"EE 80743[\s\S]*?Status: Parked in VIP slot")
        self.assertRegex(text, r"AA 59845[\s\S]*?Status: Noted")      # count report must not mark it parked
        self.assertIn("• Parked / Confirmed: 1 of 2", text)

    def test_all_noted_acknowledges_every_open_request(self):
        msgs = [_wa_msg(f"R{i}", 15, 6, 23, i * 5, self.G, "Akash",
                        f"Dear Team, Kindly allow this vehicle in the podium only for today. Plate no : M {i}")
                for i in range(3)]
        msgs.append(_wa_msg("A", 15, 7, 22, 0, self.G, "Stephen", "All Noted"))
        text = self._run(msgs)["text"]
        self.assertEqual(text.count("Status: Noted"), 3)


class TestManualCorrectionsAndOwnerKpis(unittest.TestCase):
    """Telegram correction buttons write to manual_corrections; reports must honour them."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._env = mock.patch.dict("os.environ", {"REPORTS_DB_PATH": str(Path(self._tmp.name) / "corr.db")})
        self._env.start()

    def tearDown(self):
        self._env.stop()
        self._tmp.cleanup()

    def test_corrections_override_matching(self):
        from reports_engine.corrections_db import save_correction
        items = [
            {"message_id": "A", "status": "Pending", "source_message_ids": ["A"]},
            {"message_id": "B", "status": "Done", "resolved_by": "Raja", "source_message_ids": ["B", "B-photo"]},
            {"message_id": "C", "status": "Pending", "source_message_ids": ["C"]},
        ]
        save_correction("A", "maintenance", target_status="Done", corrected_by="owner")
        save_correction("B-photo", "maintenance", target_status="Pending", corrected_by="owner")  # via a source id
        save_correction("C", "ignore", corrected_by="owner")
        out = ReportsManager._apply_manual_corrections([dict(i) for i in items])
        self.assertEqual([(i["message_id"], i["status"]) for i in out], [("A", "Done"), ("B", "Pending")])
        self.assertEqual(out[0]["resolved_by"], "owner")
        self.assertNotIn("resolved_by", out[1])  # reopened -> no longer "done by Raja"

    @requires_live_data
    def test_report_returns_numbered_items_and_applies_correction(self):
        from reports_engine.corrections_db import save_correction
        m = ReportsManager()
        # 14-10: the only open ticket reported on 13-10 (speed gate) now closes with its 14-10 repeat
        res = m.generate_maintenance(target_date="14-10-2026", target_shift="Day")
        self.assertEqual([i["no"] for i in res["items"]], list(range(1, len(res["items"]) + 1)))
        in_shift = next(t for t in m.last_items["maintenance"] if not t.get("is_carry_over") and t["status"] == "Pending")
        carried = next(t for t in m.last_items["maintenance"] if t.get("is_carry_over") and t["status"] == "Pending")
        save_correction(in_shift["message_id"], "maintenance", target_status="Done", corrected_by="owner")
        save_correction(carried["message_id"], "maintenance", target_status="Done", corrected_by="owner")
        res2 = m.generate_maintenance(target_date="14-10-2026", target_shift="Day")
        ids2 = {i["id"]: i["status"] for i in res2["items"]}
        self.assertEqual(ids2[in_shift["message_id"]], "Done")
        self.assertNotIn(carried["message_id"], ids2)  # a fixed old ticket no longer carries over

    @requires_live_data
    def test_owner_kpis_sections(self):
        from reports_engine.owner_kpis import generate_owner_kpis
        text = generate_owner_kpis(ReportsManager())["text"]
        for section in ("Maintenance", "Fire & Safety", "Operations", "Parking Violations", "Vehicle Permissions", "SLA"):
            self.assertIn(section, text)


class TestSqliteMessageStore(unittest.TestCase):
    """The SQLite store must give the parser exactly what the Excel workbook gives it."""

    SRC = Path(__file__).resolve().parent.parent / "workspace" / "whatsapp_messages.xlsx"

    def setUp(self):
        if not self.SRC.exists():
            self.skipTest("live workspace/whatsapp_messages.xlsx not present")
        import shutil
        self._tmp = tempfile.TemporaryDirectory()
        self.xlsx = Path(self._tmp.name) / "whatsapp_messages.xlsx"
        shutil.copy(self.SRC, self.xlsx)
        self._env = mock.patch.dict("os.environ", {"REPORTS_SOURCE": "auto"})
        self._env.start()

    def tearDown(self):
        self._env.stop()
        self._tmp.cleanup()

    def test_excel_used_until_import_completes(self):
        from reports_engine import messages_db
        db = messages_db.db_path_for(self.xlsx)
        self.assertEqual(WhatsAppParser(self.xlsx)._message_source()[0], "excel")
        # A database the bot started writing before the import is not trusted yet
        import sqlite3
        with sqlite3.connect(db) as c:
            c.executescript(messages_db.SCHEMA)
        self.assertFalse(messages_db.is_ready(db))
        self.assertEqual(WhatsAppParser(self.xlsx)._message_source()[0], "excel")

    def test_import_matches_excel_exactly(self):
        from reports_engine import messages_db
        r = messages_db.import_excel(self.xlsx)
        self.assertGreater(r["total"], 0)
        self.assertGreater(r["with_photo"], 0)
        self.assertEqual(WhatsAppParser(self.xlsx)._message_source()[0], "sqlite")
        c = messages_db.compare(self.xlsx)
        self.assertEqual((c["missing_in_sqlite"], c["only_in_sqlite"], c["field_differences"]), (0, 0, 0))
        # Re-running is safe and keeps the same data
        self.assertEqual(messages_db.import_excel(self.xlsx)["total"], r["total"])

    def test_reports_identical_from_both_sources(self):
        from reports_engine import messages_db
        messages_db.import_excel(self.xlsx)
        texts = {}
        for source in ("excel", "sqlite"):
            with mock.patch.dict("os.environ", {"REPORTS_SOURCE": source}):
                m = ReportsManager(self.xlsx)
                texts[source] = (m.generate_maintenance(target_date="13-10-2026", target_shift="Day")["text"],
                                 m.generate_operations(target_date="week")["text"])
        self.assertEqual(texts["excel"], texts["sqlite"])


@requires_live_data
class TestOwnerDigestAndOverdue(unittest.TestCase):
    def test_overdue_lists_only_open_tickets_older_than_48h(self):
        from reports_engine.owner_digest import generate_overdue
        res = generate_overdue(ReportsManager(), now=datetime(2026, 10, 14, 9, 0, tzinfo=DUBAI_TZ))
        items = res["overdue"]
        self.assertEqual(res["total"], len(items))
        self.assertTrue(all(i["hours_open"] > 48 for i in items))
        self.assertTrue(all(i["report"] in ("maintenance", "fire_safety") for i in items))
        self.assertEqual([i["hours_open"] for i in items], sorted((i["hours_open"] for i in items), reverse=True))
        self.assertEqual(len({i["id"] for i in items}), len(items))

    def test_overdue_threshold_and_corrections(self):
        from reports_engine.owner_digest import generate_overdue
        from reports_engine.corrections_db import save_correction
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict("os.environ", {"REPORTS_DB_PATH": str(Path(tmp) / "corr.db")}):
            m = ReportsManager()
            now = datetime(2026, 10, 14, 9, 0, tzinfo=DUBAI_TZ)
            first = generate_overdue(m, now=now)["overdue"]
            self.assertGreater(len(first), 0)
            # A ticket marked fixed from the reminder's ✅ button is no longer overdue
            save_correction(first[0]["id"], first[0]["report"], target_status="Done", corrected_by="owner")
            after = generate_overdue(m, now=now)["overdue"]
            self.assertNotIn(first[0]["id"], [i["id"] for i in after])
            self.assertEqual(generate_overdue(m, min_hours=10_000, now=now)["overdue"], [])

    def test_morning_digest_sections(self):
        from reports_engine.owner_digest import generate_morning_digest
        text = generate_morning_digest(ReportsManager(), now=datetime(2026, 10, 14, 8, 0, tzinfo=DUBAI_TZ))["text"]
        for part in ("Morning Digest", "Maintenance", "Fire & Safety", "Parking violations", "Permissions today", "Open now"):
            self.assertIn(part, text)


class TestPrivacyAndMasterData(unittest.TestCase):
    def test_ts_hr_markers_match_config(self):
        import re as _re
        ts = (Path(__file__).resolve().parent.parent / "src" / "privacy.ts").read_text()
        ts_markers = _re.findall(r"'([^']+)'", ts.split("HR_MARKERS = [")[1].split("];")[0])
        self.assertEqual(ts_markers, get_config()["exclude"]["leave_markers"])

    def test_purge_hr_respects_retention(self):
        import sqlite3
        from reports_engine import messages_db
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "m.db"
            old_ms = int((datetime.now(DUBAI_TZ) - timedelta(days=400)).timestamp() * 1000)
            new_ms = int(datetime.now(DUBAI_TZ).timestamp() * 1000)
            with sqlite3.connect(db) as c:
                messages_db.ensure_schema(c)
                c.executemany(
                    "INSERT INTO messages (message_id, timestamp_text, group_name, text, ts_utc_ms) VALUES (?,?,?,?,?)",
                    [("hr-old", "", "g", "Leave Details : Full name : X", old_ms),
                     ("hr-new", "", "g", "Leave Details : Full name : Y", new_ms),
                     ("fault-old", "", "g", "Q building speed gate out of service", old_ms)])
            markers = get_config()["exclude"]["leave_markers"]
            self.assertEqual(messages_db.purge_hr(db, None, markers), 0)  # default: keep forever
            self.assertEqual(messages_db.purge_hr(db, 365, markers), 1)
            with sqlite3.connect(db) as c:
                left = {r[0] for r in c.execute("SELECT message_id FROM messages")}
            self.assertEqual(left, {"hr-new", "fault-old"})

    def test_display_name_hides_phone_numbers(self):
        from reports_engine import master_data
        self.assertEqual(master_data.display_name("Shrikant Yadav (209852118868213)"), "Shrikant Yadav")
        with mock.patch.object(master_data, "load", return_value={"staff": {"209852118868213": {"name": "Eng. Shrikant", "team": "FM"}}}):
            self.assertEqual(master_data.display_name("Shrikant Yadav (209852118868213)"), "Eng. Shrikant")
        self.assertEqual(master_data.display_name(None), "")

    def test_building_aliases(self):
        from reports_engine import master_data
        self.assertEqual(master_data.building_from_aliases("Light not working at Q blk ground floor"), "Q")
        self.assertIsNone(master_data.building_from_aliases("Lobby light not working"))
        bld, _, heading = WhatsAppParser().extract_building_and_floor("Light not working at q-blk 2nd floor")
        self.assertEqual((bld, heading), ("Q", "Building Q"))


class TestCleaningReportAndParkingRamp(unittest.TestCase):
    """Reports with no real data yet: cleaning group and the Ramp / Service Road occupancy post."""

    def _run(self, fn, msgs, **kw):
        m = ReportsManager()
        with mock.patch.object(m.parser, "load_messages", return_value=msgs), \
                tempfile.TemporaryDirectory() as tmp, mock.patch("reports_engine.excel_exporter.OUTPUT_DIR", Path(tmp)), \
                mock.patch("reports_engine.manager.fetch_parking_email_from_imap", return_value=(None, "email missing or unavailable")):
            return getattr(m, fn)(**kw)

    def test_cleaning_tasks_priority_routine_and_quoted_closure(self):
        g = "Cleaning Matters at Meydan"
        msgs = [
            _wa_msg("C1", 15, 8, 0, 0, g, "Guard", "N building lobby floor is dirty near the main door please clean"),
            _wa_msg("C2", 15, 8, 30, 0, g, "Guard", "Urgent clean needed, vomit in Q building 2nd floor male washroom"),
            _wa_msg("C3", 15, 9, 0, 0, g, "Guard", "Rose garden team watering the plants at GSU room entrance area"),
            _wa_msg("C4", 15, 9, 10, 0, g, "Cleaner", "ok"),
            _wa_msg("C5", 15, 9, 20, 0, g, "Cleaner", "Cleaned", quoted="C1"),
        ]
        res = self._run("generate_cleaning", msgs, target_date="15-10-2026")
        text = res["text"]
        self.assertIn("Full Day (15-10-2026)", text)
        self.assertEqual(res["total"], 2)            # watering is a routine visit, "ok" is noise
        self.assertEqual(res["completed"], 1)        # C1 closed by the quoted "Cleaned"
        vomit = text[text.index("vomit"):]
        self.assertIn("🔴 High priority", vomit.split("\n\n")[0])   # urgent task is flagged
        self.assertNotIn("🔴", text[text.index("lobby floor"):].split("\n\n")[0])
        self.assertIn("• High priority: 1", text)
        lobby = text[text.index("lobby floor"):].split("\n\n")[0]
        self.assertIn("✅ Done", lobby)

    def test_cleaning_unquoted_closure_closes_a_task_instead_of_opening_one(self):
        g = "Cleaning Matters at Meydan"
        msgs = [
            _wa_msg("C1", 15, 8, 0, 0, g, "Guard", "M building pantry 3rd floor has a big spill on the floor please clean"),
            _wa_msg("C2", 15, 8, 25, 0, g, "Cleaner", "Pantry spill cleaned"),
        ]
        res = self._run("generate_cleaning", msgs, target_date="15-10-2026")
        self.assertEqual((res["total"], res["completed"]), (1, 1))

    def test_cleaning_negated_closure_is_a_new_task(self):
        g = "Cleaning Matters at Meydan"
        msgs = [_wa_msg("C1", 15, 10, 0, 0, g, "Guard", "Q building ground floor washroom still not cleaned, please send cleaner")]
        res = self._run("generate_cleaning", msgs, target_date="15-10-2026")
        self.assertEqual((res["total"], res["completed"]), (1, 0))

    def test_parking_ramp_and_service_road_section(self):
        g = "Multistory Parking Building Meydan"
        post = ("Parking Occupancy\nCustomer and visitor cars: 12\nP.O.D Cars: 3\nStaff Cars: 40\n"
                "Total cars Entered at ramp area: 55\nTotal cars parked at ramp Area: 50\n"
                "Total Slot Service Road: 127\nTotal Car Entered Service Road: 20\n"
                "Total Car parked at service road: 18\nPartially Blocked Parking: 2")
        msgs = [_wa_msg("R1", 15, 9, 55, 0, g, "Guard", post)]
        text = self._run("generate_parking", msgs, slot_request="10:00", report_date="15-10-2026")["text"]
        for line in ("- Customer and Visitors: 12", "• P.O.D: 3", "• Staff: 40", "• Total car Entered : 55",
                     "• Total Car Parking at Ramp Area: 50", "• Cars entered: 20", "• Total Occupied Slots : 18",
                     "• Partially Blocked Parking : 2"):
            self.assertIn(line, text)

    REAL_OCCUPANCY = ("*Parking Occupany Report*\nDate : 12-10-2026 Time 11:30 AM\nPodium Parking Total Slots :127 "
                      "Customer and visitor cars : 87 P.o.d Cars : 05 Staff Cars  : 118 Total cars Entered at ramp area  : 210 "
                      "Total cars parked at ramp Area  :158 Total Slot Service Road  : 120 Total Car Entered Service Road:  131 "
                      "Total Car parked at service road  : 117 Partially Blocked Parking.      :04")

    def test_parking_real_occupancy_post_from_parking_team_group(self):
        """The team's real post (heading typo "Occupany", one line) in Parking Team at Meydan."""
        msgs = [_wa_msg("R1", 12, 11, 34, 0, "Parking Team at Meydan", "Guard", self.REAL_OCCUPANCY)]
        res = self._run("generate_parking", msgs, slot_request="12:00", report_date="12-10-2026")
        text = res["text"]
        # Numbers as typed (05, 04) and the Service Road slots the team sent (owner, 16-10)
        for line in ("- Customer and Visitors: 87", "• P.O.D: 05", "• Staff: 118", "• Total car Entered : 210",
                     "• Total Car Parking at Ramp Area: 158", "• Total Slots : 120", "• Cars entered: 131",
                     "• Total Occupied Slots : 117", "• Partially Blocked Parking : 04"):
            self.assertIn(line, text)

    def test_occupancy_total_entered_defaults_to_sum_of_the_three(self):
        from reports_engine.whatsapp_parser import WhatsAppParser
        p = WhatsAppParser.__new__(WhatsAppParser)
        r = p.parse_ramp_service_road("Parking Occupancy Report\nCustomer and visitor cars : 87\nP.o.d Cars : 05\n"
                                      "Staff Cars : 118\nTotal cars parked at ramp Area : 158")
        self.assertEqual(r["total_cars_entered_ramp"], 210)
        self.assertIsNone(p.parse_ramp_service_road("Kindly allow this vehicle in the podium only for today"))
        self.assertIsNone(p.parse_ramp_service_road("N building ramp area light not working"))

    def test_rumble_both_real_formats(self):
        from reports_engine.whatsapp_parser import WhatsAppParser
        p = WhatsAppParser.__new__(WhatsAppParser)
        old = p.parse_rumble_area("Date 13th October 2026\nRumble area location \nTime09:30AM \n"
                                  "Total car's parking at Rumble area now are 209 car's \nBus 🚌  00 car")
        new = p.parse_rumble_area("Date15-10-2026 \nRumble area location \nTime09:30AM\n"
                                  "Total cars parking at Rumble area now are 243cars\nBus 🚌 00car")
        self.assertEqual((old["total_cars"], old["bus"]), (209, 0))
        self.assertEqual((new["total_cars"], new["bus"]), (243, 0))

    def test_parking_ramp_missing_shows_na(self):
        text = self._run("generate_parking", [], slot_request="10:00", report_date="15-10-2026")["text"]
        self.assertIn("- Customer and Visitors: N/A", text)


class TestRealMessages15Oct(unittest.TestCase):
    """Cases found in the 15-10 export (whatsapp_messages (36).xlsx)."""

    def test_repeat_only_for_the_same_object_on_the_same_floor(self):
        from reports_engine.tickets_db import same_issue
        cases = [
            # (new ticket, earlier ticket, same issue?)
            ("Q-Building, 6th floor, infront of Harvard meeting room this sound came from AC grill need to check ASAP",
             "Q-Building, 3rd floor, Dispatch room card reader access control device cover is not fixed", False),
            ("N building 2nd floor near to reception 1 emergency exit light is not working",
             "N building 3rd floor front of reception two Emergency Exit light are not working", False),
            ("M Building 3rd Floor Inside Male Washroom, Toilet Flush Pipe Hanger Nut Screw is Missing.",
             "M Building 3rd Floor Infront of Female Washroom, Fire Exit Signage Light is not Working.", False),
            ("FYI...@Mohan @Prakash M Building 3rd Floor near Lift Lobby, Lower parts of the Glass Door is touching",
             "M Building Inside Service Lift, Steel Holder is Shaking and not Stable.", False),
            ("N Building 2nd Floor Male Washroom Muslim shower water control Push Button is free @Prakash",
             "N Building 2nd Floor Procurment pantry Electrical Power issue reported @Prakash", False),
            ("N building 1st Floor Security Control Room AC is not Cold need to Increase AC",
             "N Building 1st floor SCR AC not cooling", True),
            ("Q building first floor Speed Gate is out of service", "Q Building 1st floor speed gate not opening", True),
        ]
        for new, old, expected in cases:
            with self.subTest(new=new[:40]):
                self.assertEqual(same_issue(new, old), expected)

    def test_video_thumbnail_reaches_the_ticket(self):
        """The bot now stores a frame of each video; the maintenance ticket must carry it to the Excel."""
        msg = _wa_msg("V1", 15, 19, 53, 37, "Meydan FM Team💪", "Peace", "Q bldg ground floor water leakage from air conditioning")
        msg.update(media_type="🎬 Video", photos_data=[{"media_path": "sqlite:V1", "bytes": b"\xff\xd8jpeg"}])
        m = ReportsManager()
        with mock.patch.object(m.parser, "load_messages", return_value=[msg]), tempfile.TemporaryDirectory() as tmp, \
                mock.patch("reports_engine.excel_exporter.OUTPUT_DIR", Path(tmp)):
            m.generate_maintenance(target_date="15-10-2026")
        ticket = next(t for t in m.last_items["maintenance"] if t["message_id"] == "V1")
        self.assertEqual(len(ticket["photos_data"]), 1)

    def test_clean_title(self):
        from reports_engine.report_generators import clean_title
        self.assertEqual(clean_title("FYI...@Mohan @Prakash M Building 3rd Floor Glass Door"), "M Building 3rd Floor Glass Door")
        self.assertEqual(clean_title("@Mohan\nStaff parked her car overnight on level 4."), "Staff parked her car overnight on level 4.")
        self.assertEqual(clean_title("pantry power issue need to check @109884809226867"), "pantry power issue need to check")

    def _perm(self, text, sender="Requester"):
        p = WhatsAppParser.__new__(WhatsAppParser)
        p.config = get_config()
        return p.parse_vehicle_permission({"message_id": "X", "text": text, "sender": sender})

    def test_permission_fields_from_real_requests(self):
        tesla = self._perm("Dear Team,\n\nKindly allow this vehicle in the podium only for today for visitor.\n\n"
                           "Plate no : R 73073 DXB\nCar make :Tesla (white )")
        self.assertEqual((tesla["plate_no"], tesla["car_make"], tesla["area"]), ("R 73073 DXB", "Tesla (white)", "Podium"))
        typo = self._perm("Dear Team,\n\nKindky allow today below car at Q block.\n\nPlate no : 3877 \nCar make : Mercedes")
        self.assertEqual((typo["validity"], typo["area"]), ("today", "Q Building"))
        bare = self._perm("Any of the below car can arrive any time now\n\nC 82000\nC 83000\nA 98685\n\nPls allow smooth access")
        self.assertEqual(bare["plate_no"], "C 82000, C 83000, A 98685")
        vip = self._perm("Dear Team,\n\nKindly allow this vehicle in VIP parking slot.\n\nPlate no :  I 49415\nCar make : BMW X5")
        self.assertEqual(vip["area"], "VIP slot")
        slot = self._perm("Dear Team,\n\nKindly allow this vehicle in parking slot ( M 96 )only for today.\n\nPlate no : FF 71016")
        self.assertEqual(slot["area"], "Slot M96")

    def test_reply_to_another_message_does_not_close_the_latest_request(self):
        g = "Parking Team at Meydan"
        msgs = [
            _wa_msg("P1", 15, 11, 18, 0, g, "Akash", "Dear Team,\n\nKindly allow this vehicle in VIP parking slot only for today .\n\nPlate no : V 65372"),
            _wa_msg("N1", 15, 11, 50, 0, g, "Guard", "Rumble area location update, nothing to report"),
            _wa_msg("A1", 15, 12, 3, 57, g, "Stephen", "Acknowledged", quoted="N1"),
        ]
        m = ReportsManager()
        with mock.patch.object(m.parser, "load_messages", return_value=msgs), tempfile.TemporaryDirectory() as tmp, \
                mock.patch("reports_engine.excel_exporter.OUTPUT_DIR", Path(tmp)):
            m.generate_vehicle_permissions(target_date="15-10-2026")
        self.assertEqual(m.last_items["permissions"][0]["status"], "Pending")


class TestRealMessages15OctEvening(unittest.TestCase):
    """Cases from the 15-10 evening export (whatsapp_messages (38).xlsx)."""

    def _run(self, fn, msgs):
        m = ReportsManager()
        with mock.patch.object(m.parser, "load_messages", return_value=msgs), tempfile.TemporaryDirectory() as tmp, \
                mock.patch("reports_engine.excel_exporter.OUTPUT_DIR", Path(tmp)):
            getattr(m, fn)(target_date="15-10-2026")
        return m

    def test_fix_reported_in_another_building_does_not_close_this_ticket(self):
        g = "Meydan FM Team💪"
        msgs = [
            _wa_msg("Q6", 15, 12, 54, 53, g, "Sunil", "Q-Building, 6th floor, infront of Harvard meeting room this sound came from AC grill need to check ASAP"),
            _wa_msg("N3", 15, 19, 0, 13, g, "Shahid", "N building 3 floor meeting room value leakage issue resolved", media="📷 Image"),
        ]
        items = {t["message_id"]: t for t in self._run("generate_maintenance", msgs).last_items["maintenance"]}
        self.assertEqual(items["Q6"]["status"], "Pending")
        # reported and fixed in one message: a ticket that is already Done
        self.assertEqual((items["N3"]["status"], items["N3"]["resolved_by"]), ("Done", "Shahid"))

    def test_ac_adjustment_requests_close_themselves(self):
        """Owner, 16-10: "increase / reduce the AC" closes automatically, the technician never replies."""
        g = "Meydan FM Team💪"
        msgs = [
            _wa_msg("A1", 15, 10, 0, 0, g, "Sunil", "P building 2nd floor very hot, please increase the AC"),
            _wa_msg("A2", 15, 11, 0, 0, g, "Sunil", "N building reception too cold kindly reduce AC"),
            _wa_msg("A3", 15, 12, 0, 0, g, "Sunil", "Q building 4th floor AC not working, water leak, increase the ac"),
            _wa_msg("A4", 15, 13, 0, 0, g, "Sunil", "M building 1st floor very hot"),
        ]
        items = {t["message_id"]: t for t in self._run("generate_maintenance", msgs).last_items["maintenance"]}
        self.assertEqual((items["A1"]["status"], items["A1"]["resolved_by"]), ("Done", "Auto (AC adjustment)"))
        self.assertEqual(items["A2"]["status"], "Done")
        self.assertEqual(items["A3"]["status"], "Pending")   # a real fault in the same message stays open
        self.assertEqual(items["A4"]["status"], "Pending")   # no adjustment asked: stays open

    def test_lift_moving_on_its_own_is_a_ticket_closed_by_now_working_normal(self):
        g = "Meydan FM Team💪"
        msgs = [
            _wa_msg("L7", 15, 16, 55, 33, g, "Junior", "@Mohan\n\nService lift no 7 is opening and closing on its own\n\n@Prakash\n\n"
                    "Kindly note and send your team to check the issue to prevent any entrapment", media="🎬 Video"),
            _wa_msg("R1", 15, 17, 24, 25, g, "Raja", "Car multistorey building service lift now working normal"),
            _wa_msg("A1", 15, 17, 29, 17, g, "Prakash", "Appreciated for the update", quoted="R1"),
        ]
        items = self._run("generate_maintenance", msgs).last_items["maintenance"]
        self.assertEqual([(t["message_id"], t["status"]) for t in items], [("L7", "Done")])

    def test_ok_with_photo_closes_the_ticket_through_a_reply_chain(self):
        g = "Meydan FM Team💪"
        photo = [{"media_path": "x", "bytes": b"jpg"}]
        msgs = [
            _wa_msg("T1", 15, 9, 0, 0, g, "Sunil", "M Building 2nd floor pantry tap is leaking need to check"),
            _wa_msg("F1", 15, 10, 8, 21, g, "Sunil", "Follow up please @Prakash", quoted="T1"),
            _wa_msg("W1", 15, 10, 30, 3, g, "Chauthi", "Work in progress", media="📷 Image", quoted="F1"),
            _wa_msg("K1", 15, 19, 0, 36, g, "Chauthi", "Ok", media="📷 Image", quoted="W1"),
        ]
        for mm in msgs[2:]:
            mm["photos_data"] = photo
        items = self._run("generate_maintenance", msgs).last_items["maintenance"]
        self.assertEqual([(t["message_id"], t["status"], t.get("resolved_by")) for t in items], [("T1", "Done", "Chauthi")])

    def test_reply_ok_or_done_means_fixed_but_a_loose_ok_does_not(self):
        """Owner 15-10: a Reply "Ok" / "Done" to a ticket means it is fixed; "Ok" not sent as a Reply closes nothing."""
        g = "Meydan FM Team💪"
        tap = "M Building 2nd floor pantry tap is leaking need to check"
        for reply, quoted, expected in (("Ok", "T1", "Done"), ("Done", "T1", "Done"), ("👍", "T1", "Done"),
                                        ("Ok sir", "T1", "Done"), ("Ok", "", "Pending"), ("Ok will check", "T1", "Pending")):
            with self.subTest(reply=reply, quoted=bool(quoted)):
                msgs = [_wa_msg("T1", 15, 9, 0, 0, g, "Sunil", tap), _wa_msg("K1", 15, 9, 5, 0, g, "Tech", reply, quoted=quoted)]
                self.assertEqual(self._run("generate_maintenance", msgs).last_items["maintenance"][0]["status"], expected)

    def test_more_fix_wording_and_what_is_not_a_fix(self):
        from reports_engine.manager import is_closure_text
        closure = get_config()["closure"]
        for text in ("AC repaired", "work completed", "new tube light installed", "door lock changed", "now ok",
                     "issue solved", "power restored", "job done", "has been fixed"):
            with self.subTest(fix=text):
                self.assertTrue(is_closure_text(text, closure))
        for text in ("light needs to be replaced", "will be fixed tomorrow", "yet to be repaired", "not yet completed",
                     "card reader cover is not fixed need to fix this", "Is it restored?", "Done?"):
            with self.subTest(not_fix=text):
                self.assertFalse(is_closure_text(text.lower(), closure))

    def test_fault_with_negated_fix_word_is_still_a_ticket(self):
        g = "Meydan FM Team💪"
        msgs = [_wa_msg("C1", 14, 16, 43, 0, g, "Sunil", "Q-Building, 3rd floor, Dispatch room card reader access control device cover is not fixed need to fix this")]
        m = ReportsManager()
        with mock.patch.object(m.parser, "load_messages", return_value=msgs), tempfile.TemporaryDirectory() as tmp, \
                mock.patch("reports_engine.excel_exporter.OUTPUT_DIR", Path(tmp)):
            m.generate_maintenance(target_date="14-10-2026")
        self.assertEqual([t["message_id"] for t in m.last_items["maintenance"]], ["C1"])

    def test_fix_of_a_ticket_sent_before_recording_is_still_reported(self):
        """Real 15-10 chain: the ticket A5D8A1AD is older than the recorded data."""
        g = "Meydan FM Team💪"
        msgs = [
            _wa_msg("F1", 15, 10, 8, 21, g, "$unil j0hn (16)", "Follow up please @Prakash", quoted="A5D8A1AD"),
            _wa_msg("W1", 15, 10, 30, 3, g, "Chauthi", "Work in progress", media="📷 Image", quoted="F1"),
            _wa_msg("K1", 15, 19, 0, 36, g, "Chauthi", "Ok", media="📷 Image", quoted="W1"),
        ]
        msgs[1]["photos_data"] = msgs[2]["photos_data"] = [{"media_path": "x", "bytes": b"jpg"}]
        m = self._run("generate_maintenance", msgs)
        item = m.last_items["maintenance"][0]
        self.assertEqual((item["message_id"], item["status"], item["resolved_by"]), ("A5D8A1AD", "Done", "Chauthi"))
        self.assertIn("followed up by $unil j0hn", item["text"])
        self.assertEqual(len(item["photos_data"]), 2)
        self.assertEqual(m.last_review["maintenance"], [])

    def test_not_working_normal_is_still_a_fault(self):
        from reports_engine.manager import is_closure_text
        closure = get_config()["closure"]
        self.assertFalse(is_closure_text("q building lift not working normal", closure))
        self.assertTrue(is_closure_text("service lift now working normal", closure))

    def test_follow_up_is_not_an_operations_activity(self):
        g = "Meydan - Security Team"
        msgs = [_wa_msg("F1", 15, 19, 50, 5, g, "Shail", "Follow-up please inform to imdaad @35253125156942", media="🎬 Video", quoted="X")]
        self.assertEqual(self._run("generate_operations", msgs).last_items.get("operations", []), [])


class TestChatExports07to15Oct(unittest.TestCase):
    """Cases from the phone chat exports (07-15 Oct), including days before the bot recorded."""

    def _run(self, fn, msgs, **kw):
        m = ReportsManager()
        with mock.patch.object(m.parser, "load_messages", return_value=msgs), tempfile.TemporaryDirectory() as tmp, \
                mock.patch("reports_engine.excel_exporter.OUTPUT_DIR", Path(tmp)):
            res = getattr(m, fn)(**kw)
        return m, res

    def test_fix_word_before_fault_wording_is_a_new_fault(self):
        g = "Meydan FM Team💪"
        msgs = [
            _wa_msg("L1", 12, 2, 12, 0, g, "Chris", "Two external lights installed above the elevators near Imdad's old store are not working and require maintenance."),
            _wa_msg("D1", 12, 9, 0, 0, g, "Sunil", "Q-Building, 1st floor, Data center, this floor is in demage condition need to be fixed.."),
            _wa_msg("V1", 12, 19, 0, 0, g, "Shahid", "N building 3 floor meeting room value leakage issue resolved"),
        ]
        m, _ = self._run("generate_maintenance", msgs, target_date="11-10-2026", target_shift="Full")
        m2, _ = self._run("generate_maintenance", msgs, target_date="12-10-2026", target_shift="Full")
        status = {t["message_id"]: t["status"] for t in m.last_items["maintenance"] + m2.last_items["maintenance"]}
        self.assertEqual(status, {"L1": "Pending", "D1": "Pending", "V1": "Done"})

    def test_new_vendors_and_fit_mover_spellings(self):
        ops = get_config()["operations"]
        for text, vendor in (("4vendor's from Fit mover's they are removing furniture from M building", "fit movers"),
                             ("Fit mover vendors packing the all office furnitures", "fit movers"),
                             ("P building LV room DANWAY Company staff working now do inspection", "danway"),
                             ("02 Adeco vendors fixing new TV inside payment office", "adeco"),
                             ("Dallmayr vendor doing coffee machine servicing at Q building", "dallmayr")):
            with self.subTest(text=text[:30]):
                self.assertEqual(classify_operations_message(text, ops), ("activity", vendor))

    def test_permissions_from_exports(self):
        g = "Parking Team at Meydan"
        msgs = [
            _wa_msg("R1", 8, 8, 23, 0, g, "Akash", "Dear Team,\nKindly allow this vehicle in the parking slot ( M 96 ) only for today.\n\nPlate no : FF 71016\nCar make :Jetour"),
            _wa_msg("R2", 7, 14, 54, 0, g, "Akash", "Dear Team,\n\nKindly allow this vehicle in VIP parking slot for 08/10/2026.\n\nPlate no : H 5226"),
            _wa_msg("R3", 7, 17, 42, 0, g, "Akash", "Dear Team,\n\nKindly allow the below vehicle to park in the VIP parking slot in the basement whenever the staff arrives.\n\nPlate No: V 26158"),
            _wa_msg("X1", 7, 11, 38, 0, g, "Mohan", "Pls allow today"),
            _wa_msg("P1", 8, 15, 8, 0, g, "Sathish", "FF-71016 parked in the assigned slot."),
        ]
        m, _ = self._run("generate_vehicle_permissions", msgs)
        items = {p["message_id"]: p for p in m.last_items["permissions"]}
        self.assertNotIn("X1", items)                         # no plate, short: not a request
        self.assertEqual(items["R1"]["status"], "Parked in assigned slot")   # reply names the plate
        self.assertEqual(items["R2"]["validity"], "for 08/10/2026")
        self.assertEqual(items["R3"]["validity"], "whenever the staff arrives")

    def test_cleaning_from_exports(self):
        g = "Cleaning Matters at Meydan"
        msgs = [
            _wa_msg("C1", 9, 20, 3, 0, g, "Chris", "N/building rooftop pump room Found in this condition please inform concern team to clean it", media="📷 Image"),
            _wa_msg("C2", 13, 23, 34, 0, g, "Cm", "Dear,\n Q Building external area to move their vehicles.\ncan u inform the owners of the cars parked  to the other side, as we need to carry out high-pressure washing activities.", media="📷 Image"),
            _wa_msg("C3", 13, 23, 59, 0, g, "Chris", "You can clean available areas"),
        ]
        _, res9 = self._run("generate_cleaning", msgs, target_date="09-10-2026")
        _, res13 = self._run("generate_cleaning", msgs, target_date="13-10-2026")
        self.assertIn("1. N/building rooftop pump room", res9["text"])
        self.assertIn("1. Q Building external area to move their vehicles.", res13["text"])
        self.assertNotIn("available areas", res13["text"])
        self.assertEqual(res13["total"], 1)

    def test_group_names_match_ignoring_case(self):
        with tempfile.TemporaryDirectory() as tmp:
            wb = openpyxl.Workbook()
            ws = wb.active
            ws.append(["Message ID", "Date & Time", "Group Name", "Sender", "Message", "Type", "Photo Preview", "Quoted Message ID"])
            ws.append(["G1", "10/13/2026, 11:34:00 PM", "cleaning matters at meydan", "Cm", "Q Building lobby is dirty", "💬 Text", "", ""])
            path = Path(tmp) / "wa.xlsx"
            wb.save(path)
            with mock.patch.dict("os.environ", {"REPORTS_SOURCE": "excel"}):
                msgs = WhatsAppParser(path).load_messages(load_images=False)
        self.assertEqual(msgs[0]["group_name"], "Cleaning Matters at Meydan")

    def test_fm_history_fault_wording(self):
        """FM group 2024-2026: real faults the old keywords missed, and replies that are not faults."""
        g = "Meydan FM Team💪"
        texts = {
            "F1": "P bldg 1st floor reception is very warm. Please increase AC urgently",
            "F2": "Hi Imdaad Team, Smart Parking, Ground Floor Male Washroom, the hand washing sink is blocked.",
            "F3": "Dear Imdaad Team, Please note that the ceiling in Q Building, 5th floor, Server Room 1 has fallen",
            "F4": "Hi Imdaad Team, Non-functional lights in the pump room on the rooftop of M Building. Please investigate and rectify the issue.",
            "F5": "M building 5th floor staff pantry there is no electricity on all socket",
            "N1": "Kindly do the needful asap",
            "N2": "Noted Will do the needful",
            "N3": "We will fix it as soon as possible",
        }
        msgs = [_wa_msg(k, 13, 8, i, 0, g, "Staff", v) for i, (k, v) in enumerate(texts.items())]
        m, _ = self._run("generate_maintenance", msgs, target_date="13-10-2026", target_shift="Full")
        self.assertEqual(sorted(t["message_id"] for t in m.last_items["maintenance"]), ["F1", "F2", "F3", "F4", "F5"])

    def test_security_history_operations(self):
        g = "Meydan - Security Team"
        texts = {
            "A1": "Vision safety staff in M Building they are doing PPM work.",
            "A2": "Pump shifting to chiller yard at Q building roof top by AIRWELL vendor",
            "A3": "AVS staff maintaining and fixing the entrance slide door issue",
            "A4": "\"M\" building 1st floor Inside digital office vander of Fit & movers 4 workers removing 2 visitors chairs",
            "X1": "Car removed.",
            "X2": "Tomorrow morning, vendor will come to fix it",
            "X3": "Pls ask them to remove it urgently from the there",
            "X4": "Location:'P 'GF IDF room Date : 22/08/2024 Time: 21:03 Type of incident:minor Description: During patrolling",
        }
        msgs = [_wa_msg(k, 13, 9, i * 5, 0, g, "Guard", v) for i, (k, v) in enumerate(texts.items())]
        m, _ = self._run("generate_operations", msgs, target_date="13-10-2026", target_shift="Full")
        got = {e["message_id"]: e["vendor"] for e in m.last_items["operations"]}
        self.assertEqual(got, {"A1": "Vision Safety", "A2": "Airwell", "A3": "AVS", "A4": "Fit Movers"})

    def test_reports_read_only_their_window(self):
        """Years of imported history: a report reads its period +/- report_history_days, nothing older."""
        g = "Meydan FM Team💪"
        msgs = [
            _wa_msg("OLD", 1, 9, 0, 0, g, "Sunil", "M Building 2nd floor pantry tap is leaking need to check"),
            _wa_msg("NEW", 14, 9, 0, 0, g, "Sunil", "Q Building 3rd floor light not working"),
        ]
        msgs[0]["datetime"] = msgs[0]["datetime"].replace(year=2025)   # 01-10-2025: a year before
        m, _ = self._run("generate_maintenance", msgs, target_date="15-10-2026", target_shift="Full")
        self.assertEqual([t["message_id"] for t in m.last_items["maintenance"]], ["NEW"])
        self.assertEqual(get_config()["timing"]["report_history_days"], 30)

    def test_accuracy_review_16_oct(self):
        """Cases from the labelled accuracy review (random FM / Security / Parking samples)."""
        from reports_engine.manager import is_closure_text
        closure = get_config()["closure"]
        self.assertFalse(is_closure_text("glass door is having an issue pls arrange to get it rectified urgently", closure))
        self.assertFalse(is_closure_text("when can we sorted out", closure))
        self.assertTrue(is_closure_text("now working condition", closure))
        faults = get_config()["fault"]
        for text in ("we need lights to be switch on at drive way", "please turn off a.c at m building level 5",
                     "now 1st floor server room. temperature is not cool", "glass door is having an issue",
                     "ramp area entrance available parking space is not counting", "please change this light"):
            with self.subTest(fault=text):
                self.assertTrue(any(k in text for k in faults))
        p = WhatsAppParser.__new__(WhatsAppParser)
        p.config = get_config()
        multi = p.parse_vehicle_permission({"text": "Dear Team,\n\nKindly allow this vehicle in parking slot.\n\n"
                                                    "Plate no : 18 AD 24939  (Q  41 )\nPlate no :  9 AD  13000  (Q  42)"})
        self.assertEqual(multi["plate_no"], "18 AD 24939, 9 AD  13000")
        bullets = p.parse_vehicle_permission({"text": "Dear Team,\n\nKindly allow the following vehicles for visitors.\n\n"
                                                      "*Plate Numbers:*\n- Z 45434\n- DD 29901"})
        self.assertEqual(bullets["plate_no"], "Z 45434, DD 29901")

    def test_incident_reports_are_not_activities_unless_a_vendor_works(self):
        g = "Meydan - Security Team"
        texts = {
            "I1": "Date:08-01-2025 Time:19:58hrs Entity: Emirates NBD Meydan Location: P Building All floors Description: water on floor",
            "I2": "**Incident Report** The fire alarm was reported in the service lift on the 6th floor of M Building",
            "A1": "N Building All Floors Imdaad Pest Control Team doing The General Spray Treatment. Date:08-04-2025 Entity: Emirates NBD Meydan",
            "X1": "Imdad Team Person is there..",
        }
        msgs = [_wa_msg(k, 13, 9, i * 7, 0, g, "Guard", v) for i, (k, v) in enumerate(texts.items())]
        m, _ = self._run("generate_operations", msgs, target_date="13-10-2026", target_shift="Full")
        self.assertEqual([e["message_id"] for e in m.last_items["operations"]], ["A1"])

    def test_deleted_message_placeholder_is_noise(self):
        p = WhatsAppParser.__new__(WhatsAppParser)
        p.config = get_config()
        self.assertTrue(p.is_non_operational("This message was deleted"))


class TestMessages16Oct(unittest.TestCase):
    """Missed on 16-10 (whatsapp_messages (41).xlsx)."""

    def _run(self, fn, msgs, **kw):
        m = ReportsManager()
        with mock.patch.object(m.parser, "load_messages", return_value=msgs), tempfile.TemporaryDirectory() as tmp, \
                mock.patch("reports_engine.excel_exporter.OUTPUT_DIR", Path(tmp)):
            return getattr(m, fn)(target_date="16-10-2026", **kw)["text"]

    def test_open_carpet_without_barricade_is_a_ticket(self):
        g = "Meydan FM Team💪"
        text = self._run("generate_maintenance", [_wa_msg(
            "F1", 16, 7, 23, 56, g, "Sunil", "FYI.. @Mohan @Prakash M Building 3rd Floor Near to Pantry Area, Floor Carpets "
            "is in Open Condition in 4 Places and There is No Barricade & No Sign Board", media="📷 Image")], target_shift="Day")
        self.assertIn("Floor Carpets is in Open Condition", text)

    def test_fluid_leak_on_the_roof_top_is_a_cleaning_task(self):
        c = "Cleaning Matters at Meydan"
        text = self._run("generate_cleaning", [_wa_msg(
            "C1", 16, 6, 53, 22, c, "JUNIOR", "@Mohan Break fluid leakage on Roof Top, slot 871 @Sanjay Kindly note,", media="📷 Image")])
        self.assertIn("Break fluid leakage on Roof Top, slot 871", text)


class TestMessages16to25Oct(unittest.TestCase):
    """Missed or wrong on 16-25 Oct (whatsapp_messages (43).xlsx)."""

    def _items(self, fn, key, msgs, day, **kw):
        m = ReportsManager()
        with mock.patch.object(m.parser, "load_messages", return_value=msgs), tempfile.TemporaryDirectory() as tmp, \
                mock.patch("reports_engine.excel_exporter.OUTPUT_DIR", Path(tmp)):
            getattr(m, fn)(target_date=f"{day}-10-2026", **kw)
        return {t["message_id"]: t for t in m.last_items.get(key, [])}

    def test_new_maintenance_faults(self):
        g = "Meydan FM Team💪"
        msgs = [
            _wa_msg("A1", 18, 9, 1, 0, g, "Akash", "Please be informed that N building ground floor BMS room FM 200 Panel alarming constantly."),
            _wa_msg("A2", 18, 9, 23, 0, g, "Imran", "Back to normal", quoted="A1"),
            _wa_msg("B1", 18, 10, 14, 0, g, "Junior", "@Mohan I noticed a burning smell inside Lift No. 5 this morning. @Prakash Kindly send your team now"),
            _wa_msg("C1", 18, 10, 22, 0, g, "Sunil", "Outside area infront of smart parking lifts these lights are still ON, these should be OFF in day time.. @Prakash"),
            _wa_msg("D1", 18, 10, 34, 0, g, "Prakash", "Dear MEP and civil Team, Kindly check the issues and update"),
            _wa_msg("E1", 18, 11, 50, 0, g, "Peace", "N/building ground floor reception power trip now"),
            _wa_msg("E2", 18, 11, 59, 0, g, "Shaik", "Done ✅", quoted="E1"),
            _wa_msg("F1", 18, 12, 34, 0, g, "Junior", "@Mohan The two tube lights in the pump room have not been working for 2 - 3 months despite repeated reports."),
            _wa_msg("G1", 18, 13, 59, 0, g, "Raja", "Now working . It's power trip only"),
        ]
        items = self._items("generate_maintenance", "maintenance", msgs, 18, target_shift="Full")
        for mid in ("A1", "B1", "C1", "E1", "F1"):
            self.assertIn(mid, items)
        self.assertNotIn("D1", items)          # asks, names no place or object
        self.assertNotIn("G1", items)          # the technician explaining a fix
        self.assertEqual(items["A1"]["status"], "Done")
        self.assertEqual(items["E1"]["status"], "Done")

    def test_fire_reminder_quoting_an_old_ticket_is_not_a_ticket(self):
        g = "Fire & Safety Team Meydan"
        msgs = [_wa_msg("R1", 19, 8, 9, 0, g, "Raja", "Reminder @Mushahid Hussain", quoted="OLD_NOT_RECORDED"),
                _wa_msg("R2", 19, 10, 17, 0, g, "Sunil", "Q-Building, GF, LV room, fire emergancy exit signage light is not working need to fix")]
        items = self._items("generate_fire_safety", "fire_safety", msgs, 19, target_shift="Full")
        self.assertEqual(set(items), {"R2"})

    def test_cleaning_tasks_on_ramps_and_floors(self):
        c = "Cleaning Matters at Meydan"
        m = ReportsManager()
        msgs = [_wa_msg("K1", 19, 7, 25, 0, c, "Junior", "@Mohan Ramps are very dirty and need cleaning @Sanjay Kindly arrange your team to team for cleaning"),
                _wa_msg("K2", 19, 7, 25, 30, c, "Junior", "@Mohan @Sanjay Picking - cleaning is needed across the floors")]
        with mock.patch.object(m.parser, "load_messages", return_value=msgs), tempfile.TemporaryDirectory() as tmp, \
                mock.patch("reports_engine.excel_exporter.OUTPUT_DIR", Path(tmp)):
            text = m.generate_cleaning(target_date="19-10-2026")["text"]
        self.assertIn("Ramps are very dirty", text)
        self.assertIn("cleaning is needed across the floors", text)

    def test_operations_vendors_and_faults(self):
        import yaml
        from reports_engine.manager import classify_operations_message
        cfg = yaml.safe_load(open(Path(__file__).resolve().parent.parent / "config" / "meydan_rules.yaml"))["operations"]
        cases = {
            "2vendors from the torrent they are doing generator PPM at the M building parking area.": ("activity", "torrent"),
            "2vendor's from Skytech they are doing craddle PPM at the M building 1st floor outside.": ("activity", "skytech"),
            "M Building 1st Floor Next to Starbucks, Samsung Event is Started.": ("activity", None),
            "Please be informed that the door handle of the N-Building rooftop door is found loose and requires fixing.": ("fault", None),
            "Frigo vendors are removing the Frigo vending machine from Q Building, First Floor.": ("activity", "frigo"),
        }
        for text, want in cases.items():
            with self.subTest(text=text):
                self.assertEqual(classify_operations_message(text, cfg), want)


class TestMessages26Oct2Nov(unittest.TestCase):
    """Missed or wrong on 26-10 .. 02-11 (live message store)."""

    def _items(self, fn, key, msgs, day, **kw):
        m = ReportsManager()
        with mock.patch.object(m.parser, "load_messages", return_value=msgs), tempfile.TemporaryDirectory() as tmp, \
                mock.patch("reports_engine.excel_exporter.OUTPUT_DIR", Path(tmp)):
            getattr(m, fn)(target_date=f"{day}-10-2026", **kw)
        return {t["message_id"]: t for t in m.last_items.get(key, [])}

    def test_new_maintenance_faults(self):
        g = "Meydan FM Team💪"
        msgs = [
            _wa_msg("A1", 28, 7, 0, 0, g, "Peace", "Light controller is in break condition in M Building 1st floor digital office"),
            _wa_msg("A2", 28, 7, 50, 0, g, "Shabuddin", "Done 👍", quoted="A1"),
            _wa_msg("B1", 28, 8, 0, 0, g, "Mohan", "Dear Team,\n\nKindly urgently attend the AC issues at M bldg 5F IT Service Desk Room."),
            _wa_msg("C1", 28, 9, 0, 0, g, "Junior", "@Mohan\n\nFM 200 panel near BMS Room, continues beeping sound"),
            _wa_msg("D1", 28, 10, 0, 0, g, "Najeeb", "P building\n\n1st floor reception main entrance door is making loud noise while closing. Kindly check it as soon as possible"),
            _wa_msg("E1", 28, 11, 0, 0, g, "Namara", "Smart parking, ground floor, BMS room is so warm, need to check it."),
            _wa_msg("F1", 28, 12, 0, 0, g, "Najeeb", "P building\n\n5th floor stairs. Roof side.\n\nEmergency light is on"),
            _wa_msg("G1", 28, 13, 0, 0, g, "Najeeb", "P building\n\n1st floor main entrance door again making issues. While closing time. Please check it"),
            _wa_msg("H1", 28, 14, 0, 0, g, "Namara", "N/building 1st floor pantry floor feeling like hole under carpet"),
            _wa_msg("I1", 28, 15, 0, 0, g, "Gurung", "M Building 1st Floor Digital Office Coridoor Lights are not Working. Need to Check and Rectify"),
            _wa_msg("I2", 28, 15, 20, 0, g, "Baijnath", "It's working", quoted="I1"),
            _wa_msg("J1", 28, 16, 0, 0, g, "Akash", "Q building 4th floor staff cafeteria 1 ceiling light is blinking"),
            _wa_msg("J2", 28, 16, 10, 0, g, "Shahid", "Know working", quoted="J1"),
        ]
        items = self._items("generate_maintenance", "maintenance", msgs, 28, target_shift="Full")
        for mid in ("A1", "B1", "C1", "D1", "E1", "F1", "G1", "H1", "I1", "J1"):
            self.assertIn(mid, items)
        for mid in ("A1", "I1", "J1"):
            self.assertEqual(items[mid]["status"], "Done")
        self.assertEqual(items["D1"]["status"], "Pending")

    def test_exact_closures_with_punctuation_still_need_the_whole_reply(self):
        from reports_engine.manager import _is_exact_closure
        self.assertTrue(_is_exact_closure("It's working", ["it's working"]))
        self.assertFalse(_is_exact_closure("It's working but the other light is not working", ["it's working"]))

    def test_vehicle_permission_in_other_words(self):
        p = WhatsAppParser()
        req = p.parse_vehicle_permission({"message_id": "X", "sender": "Mohan",
                                          "text": "car details :- \n\nZ 14233 \n\nAllow in podium until further notice"})
        self.assertIsNotNone(req)

    def test_operations_vendors_and_non_activities(self):
        import yaml
        from reports_engine.manager import classify_operations_message
        cfg = yaml.safe_load(open(Path(__file__).resolve().parent.parent / "config" / "meydan_rules.yaml"))["operations"]
        activities = [
            "M building first floor.\nAV CONCEPT, NEIGHBOURHOOD, CHRYSELS  company's vandors are doing preparations for tomorrow event.",
            "M building first floor.\nPrint avanue vandors take out their furniture ( tables and chairs). After event",
            "Podium, Neighbourhood changing the UAE national flags.",
            "Q building  2nd floor rose  garden  team putting  more plants 🪴 in the building",
            "Smart parking , rooftop,vendors from Sinani  cleaning the solar panel.",
        ]
        for text in activities:
            with self.subTest(text=text):
                self.assertEqual(classify_operations_message(text, cfg)[0], "activity")
        not_activities = [
            "*Subject:* Update Regarding Lost and Found Form\n\nDear Team,\n\nPlease be informed that the previous Lost and "
            "Found form is now invalid. You are kindly requested to use the new Lost and Found form and collect it",
            "N/building 1st floor pantry floor feeling like hole under carpet",
            "N/building 1st floor pantry this items should be remove from here it block the way",
        ]
        g = "Meydan - Security Team"
        msgs = [_wa_msg(f"N{i}", 30, 8 + i, 0, 0, g, "Guard", text) for i, text in enumerate(not_activities)]
        self.assertEqual(self._items("generate_operations", "operations", msgs, 30, target_shift="Full"), {})


class TestAutoCloseAfterSevenDays(unittest.TestCase):
    """Owner, 14-11: a ticket still Pending 7 days after it was reported closes as Auto (no reply)."""

    def _items(self, fn, key, msgs, day):
        m = ReportsManager()
        self.saved = {}
        with mock.patch.object(m.parser, "load_messages", return_value=msgs), tempfile.TemporaryDirectory() as tmp, \
                mock.patch("reports_engine.excel_exporter.OUTPUT_DIR", Path(tmp)), \
                mock.patch("reports_engine.manager.enrich_ticket", side_effect=lambda t, *a: self.saved.update({t["message_id"]: dict(t)})):
            getattr(m, fn)(target_date=f"{day:02d}-10-2026", target_shift="Full")
        return {t["message_id"]: t for t in m.last_items.get(key, [])}

    def test_pending_ticket_closes_after_seven_days(self):
        g = "Meydan FM Team💪"
        msgs = [_wa_msg("P1", 3, 9, 0, 0, g, "Sunil", "N building 2nd floor corridor light is not working need to fix"),
                _wa_msg("P2", 3, 9, 5, 0, g, "Sunil", "Q building 4th floor pantry tap is leaking need to fix"),
                _wa_msg("P3", 3, 9, 10, 0, g, "Imran", "Checking", quoted="P2"),
                _wa_msg("P4", 12, 9, 0, 0, g, "Sunil", "M building lobby door is not closing need to fix")]
        items = self._items("generate_maintenance", "maintenance", msgs, 12)
        self.assertNotIn("P1", items)                                      # closed on 10-10: no longer carried over
        self.assertEqual((self.saved["P1"]["status"], self.saved["P1"]["resolved_by"]), ("Done", "Auto (no reply 7 days)"))
        self.assertEqual(self.saved["P1"]["closed_at"].day, 10)           # saved closed, so reminders stop
        self.assertTrue(items["P2"]["status"].startswith("In Progress"))   # someone replied: stays open
        self.assertEqual(items["P4"]["status"], "Pending")                 # reported today
        # A past day's report still shows it open: judged at the end of that day
        self.assertEqual(self._items("generate_maintenance", "maintenance", msgs[:1], 9)["P1"]["status"], "Pending")

    def test_fire_safety_ticket_closes_after_seven_days(self):
        g = "Fire & Safety Team Meydan"
        msgs = [_wa_msg("F1", 3, 9, 0, 0, g, "Peace", "N building 3rd floor emergency exit light is not working")]
        self.assertEqual(self._items("generate_fire_safety", "fire_safety", msgs, 9)["F1"]["status"], "Pending")
        self._items("generate_fire_safety", "fire_safety", msgs, 10)
        self.assertEqual(self.saved["F1"]["status"], "Done")


class TestSlaHiddenFromReports(unittest.TestCase):
    def test_sla_breach_not_rendered_in_report_text(self):
        item = {
            "text": "N building emergency exit light is not working",
            "datetime": datetime(2026, 10, 12, 19, 39, tzinfo=DUBAI_TZ),
            "status": "Pending",
            "hours_open": 50.0,
            "sla_breach": True,
            "location_heading": "Building N",
        }
        stats = {"completed": 0, "total": 1, "open": 1, "sla_breaches": 1,
                 "safety_priority": "N/A", "teams": "N/A", "shift_info": "Day Shift (14-10-2026)"}
        for render in (generate_maintenance_report_text, generate_fire_safety_report_text):
            text = render([dict(item)], dict(stats))
            self.assertNotIn("SLA", text, render.__name__)
            self.assertIn("🕐 Open: 2.1d", text, render.__name__)


class TestTicketsSla(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self._tmp.name) / "tickets.db")
        tickets_db.init_tickets_table(self.db_path)

    def tearDown(self):
        self._tmp.cleanup()

    def test_hours_open_uses_parsed_datetime_not_raw_text(self):
        created = datetime(2026, 10, 12, 6, 12, 22, tzinfo=DUBAI_TZ)
        now_iso = (created + timedelta(hours=30)).isoformat()
        ticket = {
            "message_id": "msg-sla-1",
            "datetime": created,
            "raw_datetime": "10/12/2026, 06:12:22 AM",
            "status": "Pending",
            "text": "AC not working",
        }
        tickets_db.enrich_ticket(ticket, "maintenance", "FM", "Morning", now_iso, db_path=self.db_path)

        self.assertGreater(ticket["hours_open"], 0)
        self.assertAlmostEqual(ticket["hours_open"], 30.0, places=1)
        self.assertTrue(ticket["sla_breach"])
        stored = tickets_db.get_first_seen("msg-sla-1", self.db_path)
        self.assertEqual(datetime.fromisoformat(stored), created)

    def test_legacy_non_iso_first_seen_is_reparsed_and_repaired(self):
        legacy_raw = "١١‏/١٠‏/٢٠٢٦، ١٠:٢٩:٤٥ ص"  # 11 Oct 2026 10:29:45 (DD/MM)
        tickets_db.upsert_ticket(
            "msg-sla-2", "maintenance", "FM", None, None, "Leak", "Pending", None,
            first_seen=legacy_raw, last_seen=legacy_raw, shift_label="Morning", db_path=self.db_path,
        )
        now_iso = datetime(2026, 10, 12, 16, 29, 45, tzinfo=DUBAI_TZ).isoformat()
        ticket = {"message_id": "msg-sla-2", "status": "Pending", "text": "Leak"}
        tickets_db.enrich_ticket(ticket, "maintenance", "FM", "Morning", now_iso, db_path=self.db_path)

        self.assertAlmostEqual(ticket["hours_open"], 30.0, places=1)
        self.assertTrue(ticket["sla_breach"])
        stored = tickets_db.get_first_seen("msg-sla-2", self.db_path)
        self.assertEqual(datetime.fromisoformat(stored), datetime(2026, 10, 11, 10, 29, 45, tzinfo=DUBAI_TZ))

    def test_repair_script_rewrites_legacy_rows(self):
        iso = datetime(2026, 10, 12, 9, 0, tzinfo=DUBAI_TZ).isoformat()
        rows = {
            "msg-us": "10/12/2026, 06:12:22 AM",      # en-US MM/DD -> 12 Oct
            "msg-ar": "١١‏/١٠‏/٢٠٢٦، ١٠:٢٩:٤٥ ص",     # Arabic DD/MM -> 11 Oct
            "msg-iso": iso,
            "msg-bad": "not a date",
        }
        for mid, fs in rows.items():
            tickets_db.upsert_ticket(
                mid, "maintenance", "FM", None, None, "x", "Pending", None,
                first_seen=fs, last_seen=iso, shift_label="Morning", db_path=self.db_path,
            )

        dry = repair_tickets(self.db_path, apply=False)
        self.assertEqual({e["message_id"] for e in dry["fixed"]}, {"msg-us", "msg-ar"})
        self.assertEqual([e["message_id"] for e in dry["unparseable"]], ["msg-bad"])
        self.assertEqual(tickets_db.get_first_seen("msg-us", self.db_path), rows["msg-us"])  # dry run wrote nothing

        repair_tickets(self.db_path, apply=True)
        get = lambda mid: datetime.fromisoformat(tickets_db.get_first_seen(mid, self.db_path))
        self.assertEqual(get("msg-us"), datetime(2026, 10, 12, 6, 12, 22, tzinfo=DUBAI_TZ))
        self.assertEqual(get("msg-ar"), datetime(2026, 10, 11, 10, 29, 45, tzinfo=DUBAI_TZ))
        self.assertEqual(tickets_db.get_first_seen("msg-iso", self.db_path), iso)
        self.assertEqual(tickets_db.get_first_seen("msg-bad", self.db_path), "not a date")
        self.assertEqual(repair_tickets(self.db_path)["fixed"], [])  # idempotent


if __name__ == "__main__":
    unittest.main()


@requires_live_data
class TestDataQualityReport(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from reports_engine.manager import ReportsManager
        from reports_engine.data_quality import generate_data_quality
        cls.res = generate_data_quality(ReportsManager())

    def test_metrics_are_internally_consistent(self):
        m = self.res["metrics"]
        self.assertEqual(sum(m["per_group"].values()), m["messages"])
        self.assertLessEqual(m["reply_used"], m["reply_captured"])
        self.assertLessEqual(m["reply_captured"], m["messages"])
        self.assertLessEqual(m["tickets_without_building"], m["tickets"])
        self.assertLessEqual(m["permissions_without_plate"], m["permissions"])

    def test_reply_warning_needs_recorded_reply_info(self):
        m = self.res["metrics"]
        if m["messages"] and m["reply_captured"] / m["messages"] < 0.8:
            self.assertNotIn("More replies were linked by inference", self.res["text"])
            self.assertIn("not reliable yet", self.res["text"])


class TestUndoCorrection(unittest.TestCase):
    def test_undo_deletes_only_that_messages_correction(self):
        from reports_engine import corrections_db as cdb
        import os
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"REPORTS_DB_PATH": str(Path(tmp) / "c.db")}):
            cdb.init_corrections_table()
            row = cdb.save_correction("MSG_A", "ignore", notes="telegram: not a ticket")
            self.assertFalse(cdb.undo_correction(row, "MSG_B"))      # wrong message: kept
            self.assertIsNotNone(cdb.get_correction_for_message("MSG_A"))
            self.assertTrue(cdb.undo_correction(row, "MSG_A"))
            self.assertIsNone(cdb.get_correction_for_message("MSG_A"))
            self.assertFalse(cdb.undo_correction(row, "MSG_A"))      # second press: nothing left


class TestReplyToUnrecordedMessage(unittest.TestCase):
    """01-11 04:09 "Team already cleared." quoted a message the bot never received."""

    def test_cleaning_reply_quoting_unrecorded_message_closes_the_task(self):
        c = "Cleaning Matters at Meydan"
        m = ReportsManager()
        msgs = [_wa_msg("K1", 31, 8, 5, 0, c, "Namara", "P building ground floor inside male washroom it's dirty too much and front of the recipient too much trash need to clean properly"),
                _wa_msg("K2", 31, 8, 9, 0, c, "Rajesh", "Team already cleared.", quoted="NEVER_RECORDED_ID")]
        with mock.patch.object(m.parser, "load_messages", return_value=msgs), tempfile.TemporaryDirectory() as tmp, \
                mock.patch("reports_engine.excel_exporter.OUTPUT_DIR", Path(tmp)):
            text = m.generate_cleaning(target_date="31-10-2026")["text"]
        self.assertIn("✅ Done", text)
        self.assertIn("Completed: 1 of 1", text)

    def test_long_explanation_quoting_unrecorded_message_does_not_close_a_ticket(self):
        # 27-10 09:46 (Prakash): about an old job, quoting a message the bot never received
        g = "Meydan FM Team💪"
        m = ReportsManager()
        msgs = [_wa_msg("T1", 27, 9, 30, 0, g, "Ihsan", "Q Building 3rd floor staircase light is not working need to check"),
                _wa_msg("R1", 27, 9, 46, 0, g, "Prakash", "Dear security team\n\nThis work was done but we keep receiving email everyday for this",
                        quoted="NEVER_RECORDED_ID")]
        with mock.patch.object(m.parser, "load_messages", return_value=msgs), tempfile.TemporaryDirectory() as tmp, \
                mock.patch("reports_engine.excel_exporter.OUTPUT_DIR", Path(tmp)):
            m.generate_maintenance(target_date="27-10-2026", target_shift="Full")
        items = {t["message_id"]: t for t in m.last_items.get("maintenance", [])}
        self.assertEqual(items["T1"]["status"], "Pending")

    def test_reply_quoting_a_recorded_non_ticket_still_does_not_link(self):
        g = "Meydan FM Team💪"
        m = ReportsManager()
        msgs = [_wa_msg("T1", 28, 9, 0, 0, g, "Akash", "Q building 3rd floor male washroom 1 ceiling light is not working need to check"),
                _wa_msg("Q1", 28, 9, 5, 0, g, "Prakash", "@Shahid pls respond"),
                _wa_msg("R1", 28, 9, 10, 0, g, "Shahid", "Done", quoted="Q1")]
        with mock.patch.object(m.parser, "load_messages", return_value=msgs), tempfile.TemporaryDirectory() as tmp, \
                mock.patch("reports_engine.excel_exporter.OUTPUT_DIR", Path(tmp)):
            m.generate_maintenance(target_date="28-10-2026", target_shift="Full")
        items = {t["message_id"]: t for t in m.last_items.get("maintenance", [])}
        self.assertEqual(items["T1"]["status"], "Pending")


class TestReviewCandidates(unittest.TestCase):
    """Weekly keyword-review list (owner, 02-11): a short list instead of reading every message."""

    def test_finds_missed_fault_new_vendor_and_skips_dear_team(self):
        import re
        from datetime import timedelta
        from reports_engine.review_candidates import generate_review_candidates
        from reports_engine.date_utils import now_dubai
        now = now_dubai()

        def msg(mid, hours_ago, group, sender, text, quoted=""):
            dt = now - timedelta(hours=hours_ago)
            return {"message_id": mid, "datetime": dt, "raw_datetime": dt.strftime("%m/%d/%Y, %I:%M:%S %p"),
                    "group_name": group, "sender": sender, "text": text, "media_type": "💬 Text",
                    "photo_preview": "", "photos_data": [], "photo_ref": "N/A", "quoted_message_id": quoted}
        msgs = [
            msg("F1", 30, "Meydan FM Team💪", "Peace", "Q building 2nd floor pantry sink tap is wobbling"),
            msg("S1", 29, "Meydan - Security Team", "Guard", "M building first floor. Zentro company's vandors are here for tomorrow"),
            msg("S2", 28, "Meydan - Security Team", "Akash", "Dear Team, Kindly find the day off roaster."),
        ]
        m = ReportsManager()
        with mock.patch.object(m.parser, "load_messages", return_value=msgs), tempfile.TemporaryDirectory() as tmp, \
                mock.patch("reports_engine.excel_exporter.OUTPUT_DIR", Path(tmp)):
            res = generate_review_candidates(m)
        text = res["text"]
        self.assertIn("sink tap is wobbling", text)
        self.assertIn("Zentro", res["metrics"]["new_vendors"])
        self.assertNotIn("day off roaster", text)
        self.assertIsNone(re.search(r"[؀-ۿ]", text), "owner outputs are English only")


class TestVehiclesAllowedToday(unittest.TestCase):
    """Owner, 02-11: 07:00 list of every car whose entry dates (as written in the request) cover today."""

    def test_entry_dates_as_written(self):
        from datetime import date
        from reports_engine.vehicles_today import permission_period as pp
        sent = date(2026, 10, 27)
        cases = {
            "Kindly allow this vehicle in parking slot ( M 148) from 02/11/2026 until ( 11/11/2026 ).": ((2026, 11, 2), (2026, 11, 11)),
            "Kindly allow this vehicle in Parking slot ( P 76 ) from (26/10/2026) till (06 /11/2026)": ((2026, 10, 26), (2026, 11, 6)),
            "Kindly allow this vehicle in Parking slot ( N 198 ) for 28/10/2026 until 30/10/2026.": ((2026, 10, 28), (2026, 10, 30)),
            "Kindly allow the following vehicles to be parked in parking slot( M 15 ) from 20/10/2026 to 28/10/2026": ((2026, 10, 20), (2026, 10, 28)),
            "Kindly allow this vehicle in VIP parking for 20 /10/2026": ((2026, 10, 20), (2026, 10, 20)),
            "Kindly allow this vehicle in Smart parking for tomorrow (09/10/2026)": ((2026, 10, 9), (2026, 10, 9)),
            "Kindly allow this vehicle in parking slot ( M 133 ) for this week only.": ((2026, 10, 27), (2026, 11, 1)),
            "Kindly allow this vehicle in parking slot (M 107) onlybfor today": ((2026, 10, 27), (2026, 10, 27)),
            "Kindly allow this vehicle in VIP parking slot.\n\nPlate no : 4 / 69888\nCar make :GMC": ((2026, 10, 27), (2026, 10, 27)),
        }
        for text, (start, end) in cases.items():
            with self.subTest(text=text):
                p = pp(text, sent)
                self.assertEqual(p["kind"], "dated")
                self.assertEqual((p["start"], p["end"]), (date(*start), date(*end)))
        days = pp("Kindly allow this vehicle in podium for 27th & 28th October 2026", sent)
        self.assertEqual(days["days"], {date(2026, 10, 27), date(2026, 10, 28)})
        for text in ("Kindly allow this vehicle in podium until further notice.",
                     "Please allocate this parking slot( M 18 ) for below mentioned staff"):
            with self.subTest(text=text):
                self.assertEqual(pp(text, sent)["kind"], "long_term")

    def test_daily_list_uses_written_dates_not_send_day(self):
        import re
        from reports_engine.vehicles_today import generate_vehicles_today
        g = "Parking Team at Meydan"
        msgs = [
            _wa_msg("V1", 27, 11, 6, 0, g, "Akash", "Dear Team,\n\nKindly allow this vehicle in parking slot ( M 148) from 30/10/2026 until ( 11/11/2026 ).\n\nPlate no : B 54812\nCar make : Mercedes"),
            _wa_msg("V2", 30, 6, 30, 0, g, "Akash", "Dear Team,\n\nKindly allow this vehicle in VIP parking slot only for today.\n\nPlate no : I 49415\nCar make : BMW"),
            _wa_msg("V3", 29, 7, 31, 0, g, "Akash", "Dear Team,\n\nKindly allow this vehicle in VIP parking slot only for today.\n\nPlate no : K 23104"),
            _wa_msg("V4", 28, 8, 48, 0, g, "Akash", "Dear Team,\n\nKindly allow this vehicle in podium until further notice.\n\nPlate no : FF 71016\nCar make :Jetour"),
        ]
        m = ReportsManager()
        with mock.patch.object(m.parser, "load_messages", return_value=msgs):
            res = generate_vehicles_today(m, "30-10-2026")
        text = res["text"]
        self.assertIn("B 54812", text)        # sent 27-10, entry from 30-10
        self.assertIn("I 49415", text)        # today only, sent today
        self.assertNotIn("K 23104", text)     # today only, but that was 29-10
        self.assertIn("Long-term", text)
        self.assertIn("FF 71016", text)
        self.assertEqual((res["today"], res["long_term"]), (2, 1))
        self.assertNotIn("👤", text)          # no sender name (owner, 14-11)
        self.assertNotIn("Sent ", text)       # and no send time
        self.assertIsNone(re.search(r"[؀-ۿ]", text), "owner outputs are English only")


class TestVehiclesTodayNoEmptyPlates(unittest.TestCase):
    """Owner 18-11: "Plate: N/A" rows in the 07:00 list."""

    G = "Parking Team at Meydan"

    def _text(self, msgs, day):
        from reports_engine.vehicles_today import generate_vehicles_today
        m = ReportsManager()
        with mock.patch.object(m.parser, "load_messages", return_value=msgs):
            return generate_vehicles_today(m, day)["text"]

    def test_vehicle_no_label_is_a_plate(self):
        msgs = [_wa_msg("P1", 4, 11, 10, 42, self.G, "Akash",
                        "Dear Team,\n\nKindly assign this parking slot in ( P 107 ) Expectant mother parking from today 04/11/2026 until 05/02/2027.\n\nName : Test Person\nVehicle no : 54960\nCar make : H volestar")]
        text = self._text(msgs, "10-11-2026")
        self.assertIn("54960", text)
        self.assertNotIn("Plate: N/A", text)

    def test_request_split_in_two_messages_is_one_row(self):
        msgs = [
            _wa_msg("M1", 16, 11, 10, 14, self.G, "Akash", "Dear Team,\n\nKindly allow this vehicle in parking slot (M3 ) till 20/11/2026."),
            _wa_msg("M2", 16, 11, 10, 21, self.G, "Akash", "Dear Team,\n\nKindly allow this vehicle in parking slot (M3 ) till 20/11/2026.\n\nPlate no : Abu Dhabi 20776"),
        ]
        text = self._text(msgs, "18-11-2026")
        self.assertIn("Abu Dhabi 20776", text)
        self.assertNotIn("Plate: N/A", text)

    def test_plate_repeated_in_a_later_two_plate_request_shows_once(self):
        # live 30-11: "K 71938" listed on its own and again in "K 71938, CC 44939" (same slot M18)
        msgs = [
            _wa_msg("D1", 10, 10, 9, 0, self.G, "Akash", "Dear Team,\n\nPlease allocate this parking slot( M 18 ) for below mentioned staff.\n\nPlate no : K 71938"),
            _wa_msg("D2", 12, 10, 9, 0, self.G, "Akash", "Dear Team,\n\nPlease allocate this parking slot( M 18 ) for below mentioned staff.\n\nPlate no : K 71938  (Nissan X trail) \n Plate no : CC 44939 ( Lexus RX 350 )"),
        ]
        text = self._text(msgs, "15-10-2026")
        self.assertEqual(text.count("K 71938"), 1)
        self.assertIn("CC 44939", text)

    def test_at_m_80_is_a_slot_not_other(self):
        # owner's own 06:53 post: "Kindky allow today below car at M 80"
        msgs = [_wa_msg("S1", 15, 10, 6, 53, self.G, "Ma Noaman",
                        "Dear Team,\n\nKindky allow today below car at M 80.\n\nPlate no :N 1888\nCar make : Toyota FJ")]
        text = self._text(msgs, "15-10-2026")
        self.assertIn("Slot M80", text)
        self.assertNotIn("*Other*", text)

    def test_more_plate_labels_and_q_bldg(self):
        # live 18/20-11 and 11-11: "Car Plate:- F 51124", "- Plate no :K 92989 (Q 41)", "in Q bldg visitor parking"
        msgs = [
            _wa_msg("L1", 15, 10, 9, 29, self.G, "Ma Noaman", "Dear Team\n Please Allow below staff vehicle to park at Q parking only for today.\n\nCar Plate:- F 51124"),
            _wa_msg("L2", 15, 10, 8, 38, self.G, "Akash", "Dear Team,\n\nKindly allow entry for the following vehicles in Q bldg today only.\n\n- Plate no :K 92989 (Q 41)\n     Car make :Tesla\n\n- Plate no : M 58711 (Q 42)\n     Car make : Black defender"),
            _wa_msg("L3", 15, 10, 6, 35, self.G, "Akash", "Dear Team,\n\nKindly allow this vehicle in Q bldg visitor parking slot today.\n\nPlate no : M 22890\nCar make : BMW (Blue)"),
        ]
        text = self._text(msgs, "15-10-2026")
        for plate in ("F 51124", "K 92989", "M 58711", "M 22890"):
            self.assertIn(plate, text)
        self.assertNotIn("Plate: N/A", text)
        self.assertNotIn("*Other*", text)

    def test_own_daily_list_is_not_read_back(self):
        msgs = [_wa_msg("O1", 17, 11, 7, 2, self.G, "Ma Noaman",
                        "🚗 *Vehicles allowed today — 17-11-2026*\n\n📍 *Slot M3*\n1. Plate: N/A | Make: N/A\n   📍 Kindly allow this vehicle Slot M3 | 📅 until 20-11-2026")]
        text = self._text(msgs, "18-11-2026")
        self.assertNotIn("Plate: N/A", text)


class TestSqliteConnectionsClose(unittest.TestCase):
    """02-11: reprocess failed on the server with "Too many open files" (Python 3.14 frees them late)."""

    def test_with_block_closes_the_connection(self):
        import sqlite3
        from reports_engine.sqlite_util import connect
        with tempfile.TemporaryDirectory() as tmp:
            with connect(str(Path(tmp) / "t.db")) as c:
                c.execute("CREATE TABLE t (x)")
                c.execute("INSERT INTO t VALUES (1)")
            with self.assertRaises(sqlite3.ProgrammingError):
                c.execute("SELECT 1")
            with connect(str(Path(tmp) / "t.db")) as c2:     # the insert was committed before closing
                self.assertEqual(c2.execute("SELECT COUNT(*) FROM t").fetchone()[0], 1)

    def test_no_plain_with_sqlite3_connect_left(self):
        import re
        root = Path(__file__).resolve().parent.parent / "reports_engine"
        offenders = [p.name for p in root.glob("*.py") if p.name != "sqlite_util.py" and re.search(r"with sqlite3\.connect\(", p.read_text(encoding="utf-8"))]
        self.assertEqual(offenders, [])


class TestClosingRepeatsAndFixesElsewhere(unittest.TestCase):
    """Owner 13-11: smarter ticket closing (repeat reports, fixes posted in other groups)."""

    FM, SEC, PT = "Meydan FM Team💪", "Meydan - Security Team", "Parking Team at Meydan"

    def _items(self, msgs):
        m = ReportsManager()
        with mock.patch.object(m.parser, "load_messages", return_value=msgs), tempfile.TemporaryDirectory() as tmp, \
                mock.patch("reports_engine.excel_exporter.OUTPUT_DIR", Path(tmp)):
            m.generate_maintenance(target_date="all")
        return {t["message_id"]: t for t in m.last_items["maintenance"]}

    def test_fixing_a_repeat_report_closes_the_earlier_one(self):
        # 13-10 / 14-10: "Speed Gate is out of service" twice, "Ok now" under the second
        text = "Q building first floor Speed Gate is out of service"
        items = self._items([
            _wa_msg("A1", 13, 10, 52, 0, self.FM, "Peace", text),
            _wa_msg("A2", 14, 15, 2, 0, self.FM, "Peace", text),
            _wa_msg("A3", 14, 15, 38, 0, self.FM, "Shahid", "Ok now", quoted="A2"),
        ])
        self.assertEqual(items["A2"]["status"], "Done")
        self.assertEqual(items["A1"]["status"], "Done")
        self.assertEqual(items["A1"]["closed_with"], "A2")

    def test_report_after_the_fix_is_a_new_failure(self):
        text = "N building 1st floor exit staircase door to ramp Area, 1 emergency exit light is not working"
        items = self._items([
            _wa_msg("B1", 8, 19, 40, 0, self.FM, "Najeeb", text),
            _wa_msg("B2", 8, 20, 30, 0, self.FM, "Shahid", "Done", quoted="B1"),
            _wa_msg("B3", 14, 19, 40, 0, self.FM, "Najeeb", text),
        ])
        self.assertEqual(items["B1"]["status"], "Done")
        self.assertEqual(items["B3"]["status"], "Pending")

    def test_other_floor_or_other_door_stays_open(self):
        items = self._items([
            _wa_msg("C1", 12, 7, 0, 0, self.FM, "Najeeb", "Q building 3rd floor male washroom 1 ceiling light is not working"),
            _wa_msg("C2", 12, 9, 0, 0, self.FM, "Akash", "Q building 4th floor male washroom 1 ceiling light is not working"),
            _wa_msg("C3", 12, 9, 30, 0, self.FM, "Shahid", "Done", quoted="C2"),
            _wa_msg("D1", 11, 7, 47, 0, self.FM, "Najeeb", "P building\n\n1st floor reception main entrance door is making loud noise while closing. Kindly check it"),
            _wa_msg("D2", 13, 7, 20, 0, self.FM, "Najeeb", "P building\n\n1st floor main lift lobby entrance door is not closing properly. Door is not touching the magnet"),
            _wa_msg("D3", 13, 9, 0, 0, self.FM, "Shahid", "Done", quoted="D2"),
        ])
        self.assertEqual(items["C2"]["status"], "Done")
        self.assertEqual(items["C1"]["status"], "Pending")
        self.assertEqual(items["D2"]["status"], "Done")
        self.assertEqual(items["D1"]["status"], "Pending")

    def test_fix_posted_in_another_group_closes_the_ticket(self):
        # 01-11 / 02-11: the door handle fix was written in the Security Team and Parking Team groups
        items = self._items([
            _wa_msg("E1", 12, 20, 56, 0, self.FM, "Peace", "P building ground floor procurement store door handle has broke, need to fix"),
            _wa_msg("E2", 13, 11, 46, 0, self.PT, "Akash", "NOTE : procurement Store door handle has been replaced, thus door handle is now functioning properly"),
            _wa_msg("F1", 12, 21, 0, 0, self.FM, "Peace", "M building 2nd floor pantry door handle is loose"),
        ])
        self.assertEqual(items["E1"]["status"], "Done")
        self.assertEqual(items["E1"]["resolved_by"], "Akash")
        self.assertEqual(items["F1"]["status"], "Pending")   # another store, another building

    def test_fault_report_in_another_group_does_not_close(self):
        # Security 29-10: "... door handle is cracked and broken need to maintenance or fixed"
        items = self._items([
            _wa_msg("G1", 12, 14, 28, 0, self.FM, "Najeeb", "P building\n\nGround floor procurement store. Door handle is broken"),
            _wa_msg("G2", 13, 1, 4, 0, self.SEC, "Guard", "P building ground floor procurement store out side next to main entrance The door handle is cracked and broken need to maintenance or fixed"),
        ])
        self.assertEqual(items["G1"]["status"], "Pending")


class TestVendorTasksDetails(unittest.TestCase):
    """Owner 30-11: hourly 'Vendor Tasks Details' per building for the Control Room."""

    SEC = "Meydan - Security Team"

    def _text(self, msgs, day="15-10-2026"):
        from reports_engine.vendor_tasks import generate_vendor_tasks
        m = ReportsManager()
        with mock.patch.object(m.parser, "load_messages", return_value=msgs):
            return generate_vendor_tasks(m, day)["text"]

    def test_format_and_empty_buildings(self):
        text = self._text([
            _wa_msg("O1", 15, 9, 0, 0, self.SEC, "Guard", "N Building Kone vendor is doing lift maintenance"),
        ])
        self.assertTrue(text.startswith("*Vendor Tasks Details*\nDate : 15th October 2026\n"))
        self.assertIn("*N Building*\n• *Kone*: lift maintenance", text)
        for b in ("P", "M", "Q", "SMP"):
            self.assertIn(f"*{b} Building*\n• No Vendor", text)

    def test_finished_work_is_dropped(self):
        text = self._text([
            _wa_msg("O1", 15, 9, 0, 0, self.SEC, "Guard", "N Building Kone vendor is doing lift maintenance"),
            _wa_msg("O2", 15, 11, 0, 0, self.SEC, "Guard", "N Building Kone vendors left", quoted="O1"),
        ])
        self.assertNotIn("Kone", text)

    def test_date_ordinals(self):
        from datetime import datetime
        from reports_engine.vendor_tasks import date_label
        self.assertEqual(date_label(datetime(2026, 5, 24)), "24th May 2026")
        self.assertEqual(date_label(datetime(2026, 5, 1)), "1st May 2026")
        self.assertEqual(date_label(datetime(2026, 5, 22)), "22nd May 2026")
        self.assertEqual(date_label(datetime(2026, 5, 13)), "13th May 2026")


class TestSmartVendorRecognition(unittest.TestCase):
    """Owner 30-11: recognise vendor names and typos the keyword list does not have."""

    def test_names_and_typos(self):
        from reports_engine.manager import smart_vendor
        cfg = ReportsManager().config.get("operations", {})
        cases = {
            "M Building 1st Floor Podium Area, Mad Media vendor is doing Setup for National Day.": "Mad Media",
            "Telcon Sign vendors are doing signage replacement": "Telecon",
            "Kons technician is repairing the lift": None,
            "Serving food for the event, vendors are setting up": None,
            "Emrell team doing PPM in the chiller": "Emrill",
            "Two vendors are doing cleaning": None,
            "The vendor is doing work": None,
        }
        for text, want in cases.items():
            with self.subTest(text=text):
                self.assertEqual(smart_vendor(text, cfg), want)

    def test_new_vendor_is_not_the_earlier_jobs_vendor(self):
        from reports_engine.vendor_tasks import generate_vendor_tasks
        sec = "Meydan - Security Team"
        msgs = [_wa_msg("S1", 15, 9, 0, 0, sec, "Guard", "M Building Roof Top, Kone vendor is doing PPM in lift."),
                _wa_msg("S2", 15, 9, 30, 0, sec, "Guard", "M Building 1st Floor Podium Area, Mad Media vendor is doing Setup.")]
        m = ReportsManager()
        with mock.patch.object(m.parser, "load_messages", return_value=msgs):
            text = generate_vendor_tasks(m, "15-10-2026")["text"]
        self.assertIn("• *Mad Media*: 1st Floor Podium Area, Setup.", text.replace("Setup", "Setup.") if "Setup." not in text else text)
        self.assertNotIn("Mad Media vendor", text)

    def test_telcon_sign_name_and_no_repeated_vendor(self):
        from reports_engine.vendor_tasks import generate_vendor_tasks
        sec = "Meydan - Security Team"
        msgs = [_wa_msg("T1", 15, 9, 0, 0, sec, "Guard", "N Building Telcon Sign vendor is doing signage replacement")]
        m = ReportsManager()
        with mock.patch.object(m.parser, "load_messages", return_value=msgs):
            text = generate_vendor_tasks(m, "15-10-2026")["text"]
        self.assertIn("*N Building*\n• *Telcon Sign*: signage replacement", text)

    def test_311_vendor_shows_full_company_name(self):
        """Owner 01-12: "311 vendor did setup" was printed as just "311"."""
        from reports_engine.vendor_tasks import generate_vendor_tasks
        sec = "Meydan - Security Team"
        msgs = [_wa_msg("E1", 15, 9, 0, 0, sec, "Guard", "M Building 5th Floor Open Office Area, 311 vendor did setup for National Day Event.")]
        m = ReportsManager()
        with mock.patch.object(m.parser, "load_messages", return_value=msgs):
            text = generate_vendor_tasks(m, "15-10-2026")["text"]
        self.assertIn("*311 Entertainment*:", text)
        self.assertNotIn("*311*:", text)
        self.assertNotIn("311 vendor", text)        # the company is printed once, before the colon

    def test_quoted_building_letter_goes_under_its_building(self):
        """Owner 01-12: '"P" bldg 4th floor ...' landed under Other Areas."""
        from reports_engine.vendor_tasks import generate_vendor_tasks
        sec = "Meydan - Security Team"
        msgs = [_wa_msg("Q1", 15, 9, 0, 0, sec, "Guard", '"P" bldg 4th floor vander of White beautique installing the food setup for national day event'),
                _wa_msg("Q2", 15, 9, 10, 0, sec, "Guard", '“N” bldg 2nd floor vendor of Zentro doing setup for event')]
        m = ReportsManager()
        with mock.patch.object(m.parser, "load_messages", return_value=msgs):
            text = generate_vendor_tasks(m, "15-10-2026")["text"]
        self.assertNotIn("Other Areas", text)
        p_block = text.split("*P Building*")[1].split("*N Building*")[0]
        self.assertIn("4th floor", p_block)
        self.assertNotIn('"P"', text)               # the heading already says P

    def test_white_beautique_is_a_known_vendor(self):
        """Owner 01-12: the vendor of the P bldg 4th floor food setup printed without a name."""
        from reports_engine.vendor_tasks import generate_vendor_tasks
        sec = "Meydan - Security Team"
        msgs = [_wa_msg("W1", 15, 9, 0, 0, sec, "Guard", '"P" bldg 4th floor vander of White beautique near Group marketing area installing the food setup for national day event'),
                _wa_msg("W2", 15, 9, 20, 0, sec, "Guard", 'P bldg 3rd floor White Boutique vendor doing setup')]
        m = ReportsManager()
        with mock.patch.object(m.parser, "load_messages", return_value=msgs):
            text = generate_vendor_tasks(m, "15-10-2026")["text"]
        p_block = text.split("*P Building*")[1].split("*N Building*")[0]
        self.assertEqual(p_block.count("*White Beautique*:"), 2)

    def test_ahruf_ae_is_a_known_vendor(self):
        """Owner 01-12: "(Ahruf .Ae )" printed without a vendor name."""
        from reports_engine.vendor_tasks import generate_vendor_tasks
        sec = "Meydan - Security Team"
        msgs = [_wa_msg("H1", 15, 9, 0, 0, sec, "Guard", '"P" bldg 4th floor security has noticed that the national day event setup vander of (Ahruf .Ae )infront of the entrance door')]
        m = ReportsManager()
        with mock.patch.object(m.parser, "load_messages", return_value=msgs):
            text = generate_vendor_tasks(m, "15-10-2026")["text"]
        p_block = text.split("*P Building*")[1].split("*N Building*")[0]
        self.assertIn("*Ahruf.ae*:", p_block)

    def test_dangling_by_at_the_end_is_dropped(self):
        """Owner 01-12: a message cut at "... breakfast by" printed the word "by" with nothing after it."""
        from reports_engine.vendor_tasks import short_activity
        self.assertEqual(short_activity("3rd floor set up for breakfast by ", "Al Surur")[0], "3rd floor set up for breakfast")
        self.assertEqual(short_activity("3rd floor set up for breakfast by Al Surur", "")[0], "3rd floor set up for breakfast by Al Surur")
        self.assertEqual(short_activity("cleaning with and", "")[0], "cleaning")

    def test_line_without_building_takes_the_vendors_earlier_building(self):
        """Owner 02-12: Siraj Power wrote "N building" then, minutes later, a line with only "4th floor"."""
        from reports_engine.vendor_tasks import inherit_buildings
        done = {"vendor": "Siraj Power", "building": "N", "datetime": "2026-12-02 05:28", "status": "Completed"}
        open_ = {"vendor": "Siraj Power", "building": None, "datetime": "2026-12-02 05:38", "status": "Reported"}
        other = {"vendor": "Kone", "building": None, "datetime": "2026-12-02 05:39", "status": "Reported"}
        inherit_buildings([done, open_, other], [open_, other])
        self.assertEqual(open_["building"], "N")
        self.assertIsNone(other["building"])


class TestVendorTasksLayoutAndRecognition(unittest.TestCase):
    """Owner 01-12: bold buildings, a separator between tasks, and the 30-11 wrong lines."""

    SEC = "Meydan - Security Team"

    def _text(self, texts):
        from reports_engine.vendor_tasks import generate_vendor_tasks
        msgs = [_wa_msg(f"Z{i}", 15, 9, i * 5, 0, self.SEC, "Guard", t) for i, t in enumerate(texts)]
        m = ReportsManager()
        with mock.patch.object(m.parser, "load_messages", return_value=msgs):
            return generate_vendor_tasks(m, "15-10-2026")["text"]

    def test_blank_line_only_between_tasks(self):
        text = self._text(["M Building Roof Top, Kone vendor is doing PPM in lift.",
                           "M Building 1st Floor Podium Area, Mad Media vendor is doing Setup."])
        block = text.split("*M Building*\n")[1].split("\n\n*Q Building*")[0]
        self.assertEqual(block.count("\n\n"), 1)           # two tasks, one blank line between them
        self.assertNotIn("┈", text)
        self.assertIn("*Q Building*\n• No Vendor\n\n*SMP Building*", text)

    def test_capital_doing_and_no_verb_names(self):
        from reports_engine.manager import smart_vendor
        cfg = ReportsManager().config.get("operations", {})
        self.assertEqual(smart_vendor("M Building TECHNOSTREAM vandors Doing cable works", cfg), "TECHNOSTREAM")
        self.assertEqual(smart_vendor("N building 2nd floor HR department area SAWANA vendor putted setup", cfg), "SAWANA")

    def test_company_list_keeps_the_sentence(self):
        text = self._text(["M Building podium, Mad Media, Nexus and Royal Linked vendors are doing Setup for National Day."])
        self.assertIn("Mad Media, Nexus and Royal Linked vendors are doing Setup for National Day", text)

    def test_short_followup_with_inherited_vendor_is_left_out(self):
        text = self._text(["M Building 1st floor, Arki vendors are doing office renovation works.", "4-5-6 floors"])
        self.assertNotIn("4-5-6", text)
        self.assertIn("*Arki*: ", text)


class TestVendorTasksNamesRound2(unittest.TestCase):
    """Owner 01-12: '311 entertainment vandors doing setup' was shown as TECHNOSTREAM's '4-5-6 floors'."""

    SEC = "Meydan - Security Team"

    def _text(self, texts):
        from reports_engine.vendor_tasks import generate_vendor_tasks
        msgs = [_wa_msg(f"R{i}", 15, 9, i * 3, 0, self.SEC, "Guard", t) for i, t in enumerate(texts)]
        m = ReportsManager()
        with mock.patch.object(m.parser, "load_messages", return_value=msgs):
            return generate_vendor_tasks(m, "15-10-2026")["text"]

    def test_digit_and_lowercase_company_names(self):
        from reports_engine.manager import smart_vendor
        cfg = ReportsManager().config.get("operations", {})
        self.assertEqual(smart_vendor("M building 4-5-6 floors. 311 entertainment vandors doing setup for event", cfg), "311 Entertainment")
        self.assertIsNone(smart_vendor("the vendor is doing work", cfg))
        self.assertIsNone(smart_vendor("the building vendors are working", cfg))

    def test_place_only_first_sentence_keeps_the_work(self):
        text = self._text(["M building TECHNOSTREAM vandors Doing cable works for CCTV.",
                           "M building 4-5-6 floors. 311 entertainment vandors doing setup for event"])
        self.assertIn("• *311 Entertainment*: 4-5-6 floors, setup for event", text)
        self.assertIn("• *TECHNOSTREAM*: cable works for CCTV", text)

    def test_indaad_is_imdaad(self):
        text = self._text(["M Building 1st Floor, Indaad vendor is doing Paint Touch Up at the Ceilings."])
        self.assertIn("• *Imdaad*: ", text)
        self.assertNotIn("Isnaad", text)


class TestVendorTasksSkipFaultReports(unittest.TestCase):
    """Owner 01-12: fault reports are tracked in the daily fault tickets, not in the vendor tasks."""

    def test_fault_lines_are_left_out_but_vendor_work_stays(self):
        from reports_engine.vendor_tasks import generate_vendor_tasks
        sec = "Meydan - Security Team"
        texts = ["M Building Roof Top, Trane vendor is doing PPM in Chiller.",
                 "Q Building One ceiling panel near the Small Server Room on the 3rd Floor is not properly fixed",
                 "M Building 1st floor fire alarm sound was coming came to check the issues",
                 "N Building Kone technician is repairing the lift that is out of service"]
        msgs = [_wa_msg(f"X{i}", 15, 9, i * 4, 0, sec, "Guard", t) for i, t in enumerate(texts)]
        m = ReportsManager()
        with mock.patch.object(m.parser, "load_messages", return_value=msgs):
            text = generate_vendor_tasks(m, "15-10-2026")["text"]
        self.assertIn("*Trane*", text)
        self.assertIn("*Kone*", text)
        self.assertNotIn("ceiling panel", text)
        self.assertNotIn("fire alarm", text)

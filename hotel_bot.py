#!/usr/bin/env python3
"""
Hotel bot - runs the pretend hotel by itself through the API.

Run:      python hotel_bot.py
Manual:   python hotel_bot.py assign <booking_id> <room>
          python hotel_bot.py clean <room>
          python hotel_bot.py repair <room>
          python hotel_bot.py rooms
          python hotel_bot.py call GET /status

The API key is read from the HOTEL_KEY environment variable (or a .env file).
Never put the key in the code.
"""
import json
import os
import re
import sys
import time
import traceback

import requests

BASE = os.environ.get("HOTEL_BASE", "https://ai-interview.azzurrohotels.com:3007/api/hotel/v1")
HERE = os.path.dirname(os.path.abspath(__file__))


def load_env():
    p = os.path.join(HERE, ".env")
    if os.path.exists(p):
        for line in open(p, encoding="utf-8"):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                a, b = line.split("=", 1)
                os.environ.setdefault(a.strip(), b.strip().strip("\"'"))


load_env()
KEY = os.environ.get("HOTEL_KEY", "")
LOGF = None


def log(*a):
    line = "[%s] %s" % (time.strftime("%H:%M:%S"), " ".join(str(x) for x in a))
    print(line, flush=True)
    if LOGF:
        LOGF.write(line + "\n")
        LOGF.flush()


# ---------------------------------------------------------------- helpers
def k(x):
    return str(x)


def to_min(t):
    """Parse 24-hour or am/pm time from a string into minutes since midnight."""
    if not isinstance(t, str):
        return None
    m = re.search(r"(?<!\d)(\d{1,2}):(\d{2})(?!\d)\s*(am|pm)?", t, re.I)
    if not m:
        m = re.search(r"(?<!\d)(\d{1,2})\s*(am|pm)\b", t, re.I)
        if not m:
            return None
        h, minute, suffix = int(m.group(1)), 0, m.group(2).lower()
    else:
        h, minute, suffix = int(m.group(1)), int(m.group(2)), (m.group(3) or "").lower()
    if minute > 59 or h > (12 if suffix else 23) or h < (1 if suffix else 0):
        return None
    if suffix:
        h = (h % 12) + (12 if suffix == "pm" else 0)
    return h * 60 + minute


def time_text(value):
    mins = to_min(value)
    if mins is None:
        return None
    return "%02d:%02d" % (mins // 60, mins % 60)


def room_rank(room):
    d = int(str(room)[-1])
    return 1 if d in (1, 2) else 2 if d in (3, 4) else 3


def room_floor(room):
    return int(str(room)[0])


def need_rank(b):
    t = str(b.get("room_type", "")).lower()
    if "family" in t or "suite" in t:
        return 3
    if "double" in t or "twin" in t:
        return 2
    return 1


def occ(r):
    o = r.get("occupied_by")
    if isinstance(o, dict):
        o = o.get("booking_id")
    return None if o in (None, "", False) else k(o)


# ---------------------------------------------------------------- comments
STEP_FREE_TEXT = re.compile(
    r"stairs|wheelchair|step[- ]?free|mobility|walking frame|walking stick|walking aid|"
    r"\bcrutch(?:es)?\b|\bknee\b|\bhip\b|elderly|pram|stroller|ground floor|first floor|"
    r"lower floor|(?:cannot|can'?t) walk|bad legs|disabil", re.I)
HIGH_FLOOR_TEXT = re.compile(
    r"street noise|\bnoise\b|quiet|light sleeper|newborn|\bbaby\b", re.I)
FLOOR_PREF_TEXT = re.compile(
    r"\bfloor\s*\d+|\b\d+(?:st|nd|rd|th)\s+floor|high(er)? floor|top floor", re.I)
BIG_ROOM_TEXT = re.compile(
    r"extra space|more space|spacious|bigger|larger|more room|lots of luggage|family room", re.I)


def guest_needs(booking):
    """Combine structured booking needs with its comment and pre-arrival messages."""
    text = " ".join(str(booking.get(key) or "") for key in ("comment", "pre_arrival_text", "message_text"))
    size_rank = need_rank(booking)
    try:
        children = int(booking.get("children") or 0)
    except (TypeError, ValueError):
        children = 0
    if children:
        size_rank = max(size_rank, 2)

    floor_match = re.search(
        r"\bfloor\s*(\d+)\s*(?:or\s+)?(?:higher|above|up)\b|"
        r"\b(\d+)(?:st|nd|rd|th)\s+floor\s+(?:or\s+)?(?:higher|above|up)\b",
        text, re.I)
    min_floor = int(floor_match.group(1) or floor_match.group(2)) if floor_match else 1
    prefer_high = bool(HIGH_FLOOR_TEXT.search(text))
    if prefer_high:
        min_floor = max(min_floor, 3)
    field = booking.get("step_free")
    step_free = (field is True or field == 1 or
                 (isinstance(field, str) and field.lower() in ("true", "yes")) or
                 bool(STEP_FREE_TEXT.search(text)))
    return {
        "size_rank": size_rank,
        "step_free": step_free,
        "min_floor": min_floor,
        "prefer_high": prefer_high,
        "want_big": bool(BIG_ROOM_TEXT.search(text)),
    }


# ---------------------------------------------------------------- messages
SAFETY = re.compile(
    r"smoke|fire|gas\b|injur|hurt|shock|spark|exposed wire|unsafe|stuck in (?:the )?lift|"
    r"flood.*socket|socket.*flood|hurt|injured", re.I)
REFUND = re.compile(r"refund|money back|compensation|charged twice", re.I)
NOISE = re.compile(
    r"street nois(?:e|y)|\bnois(?:e|y)\b|loud neighbour|loud neighbors|music|party|shouting|can'?t sleep", re.I)
LATE = re.compile(
    r"late arriv|arriv\w* late|running late|will be late|flight.{0,15}delay|delay.{0,15}flight|"
    r"arrival.{0,15}delay|"
    r"after (?:10|11|12)\s*pm|after ten|midnight|late flight|late train", re.I)
EARLY = re.compile(r"early.?check.?in|check.?in early|arrive early|before check.?in", re.I)
LOST = re.compile(
    r"\blost\b|\bmisplaced\b|left behind|left.{0,25}\b(charger|phone|wallet|passport)\b|"
    r"forgot(?:ten)?|missing.{0,25}\b(charger|phone|wallet|passport)\b", re.I)
ROOM_ITEMS = r"\b(?:air.?con(?:ditioning)?|ac|a/c|tv|television|lights?|toilet|shower|key ?card)\b"
BROKEN = re.compile(
    r"not working|doesn'?t work|isn'?t working|broken|leak(?:ing)?|no hot water|no water|no power|"
    r"no heat|no heating|spark|exposed wire|flood|" + ROOM_ITEMS +
    r".{0,30}(?:broken|missing|not working|doesn'?t work|out of order)|"
    r"(?:broken|missing|not working|doesn'?t work).{0,30}" + ROOM_ITEMS, re.I)
ROOMPROB = re.compile(
    r"not working|doesn'?t work|isn'?t working|broken|leak|no hot water|no water|no power|"
    r"spark|exposed wire|flood|" + ROOM_ITEMS +
    r".{0,30}(?:broken|missing|not working|doesn'?t work|out of order)|"
    r"(?:broken|missing|not working|doesn'?t work).{0,30}" + ROOM_ITEMS +
    r"|extra (?:towels?|blankets?|pillows?)|(?:need|want|more).{0,25}(?:towels?|blankets?|pillows?)|"
    r"dirty|not clean|smell|stain", re.I)
REQUEST = re.compile(
    r"\b(please|could you|can you|would you|need|want|request|help|issue|problem|complaint|"
    r"unhappy|disappointed|uncomfortable|not happy)\b", re.I)


def classify(text):
    text = str(text or "")
    topics = []
    safety = bool(SAFETY.search(text))
    refund = bool(REFUND.search(text))
    repair = bool(BROKEN.search(text))
    if NOISE.search(text) and not re.search(
            r"broken|not working|doesn'?t work|leak|no hot water|spark|exposed wire|flood", text, re.I):
        repair = False
    if ROOMPROB.search(text):
        topics.append("room_problem")
    if NOISE.search(text):
        topics.append("noise")
    if LATE.search(text):
        topics.append("late_arrival")
    if EARLY.search(text):
        topics.append("early_checkin")
    if refund:
        topics.append("refund")
    if LOST.search(text):
        topics.append("lost_property")
    if safety:
        topics.append("safety")
    if not topics:
        topics.append("question")
    return topics, (safety or refund), repair


def compose_reply(topics, repair_sent, issue="", unclassified=False):
    parts = ["Hello, thank you for your message."]
    if "safety" in topics:
        parts.append("Your safety concern has been sent to our team and manager straight away. "
                     "If anyone needs urgent medical help or is in danger, please call emergency services now.")
    if "refund" in topics:
        parts.append("I cannot promise a refund myself, because only our manager can approve that. "
                     "I have passed your request to the manager, who will follow up with you.")
    if "room_problem" in topics:
        if repair_sent:
            parts.append("I am sorry about the problem in your room. I have alerted our repair person.")
        else:
            parts.append("I am sorry about the problem in your room. I have asked the team to follow up.")
    if "noise" in topics:
        parts.append("I am sorry about the noise. I have noted it and the team will look into it, "
                     "including a quieter room if possible.")
    if "late_arrival" in topics:
        parts.append("Thank you for letting us know about your late arrival. Your room will be kept ready for you.")
    if "early_checkin" in topics:
        parts.append("We will do our best to have your room ready early, but we cannot guarantee it.")
    if "lost_property" in topics:
        parts.append("We will ask our team to look for your item and let you know if we find it.")
    if "question" in topics:
        if unclassified:
            parts.append('Our team will follow up on your message: "%s".' % issue if issue
                         else "Our team will follow up on your request.")
        else:
            parts.append('Our team will follow up on your message: "%s".' % issue if issue
                         else "Our team will follow up on your request.")
    return " ".join(parts)


# ---------------------------------------------------------------- API
class Api:
    def __init__(self):
        self.s = requests.Session()
        self.s.headers.update({"Authorization": "Bearer " + KEY, "Content-Type": "application/json"})
        self.last = 0.0
        self.hotel_time = None

    def call(self, method, path, body=None, params=None, retries=3):
        for attempt in range(retries):
            wait = 0.26 - (time.time() - self.last)  # stay under 5 requests/second
            if wait > 0:
                time.sleep(wait)
            self.last = time.time()
            try:
                r = self.s.request(method, BASE + path, json=body, params=params, timeout=15)
            except requests.RequestException as e:
                log("NETWORK error", method, path, e)
                time.sleep(1 + attempt)
                continue
            if r.status_code == 429 or r.status_code >= 500:
                log("HTTP", r.status_code, method, path, "- waiting and retrying")
                time.sleep(1.5 * (attempt + 1))
                continue
            try:
                data = r.json()
            except ValueError:
                data = {"raw": r.text}
            if isinstance(data, dict) and data.get("hotel_time"):
                self.hotel_time = data["hotel_time"]
            ok = r.status_code < 400
            if not ok:
                log("HTTP", r.status_code, method, path, body, data)
            return ok, data
        return False, {"error": "failed after retries"}


NOTICE_KEYS = ("hold_rooms", "block_rooms", "unblock_rooms", "clean_rooms",
               "repair_rooms", "reserve", "note")


def empty_plan():
    return {key: [] for key in NOTICE_KEYS[:-1]} | {"note": ""}


def has_notice_actions(plan):
    return any(plan[key] for key in NOTICE_KEYS[:-1])


def notice_duration(text):
    match = re.search(r"\b(one|an|a|two|three|four|five|\d+)\s+hours?\b", text, re.I)
    if match:
        word = match.group(1).lower()
        return {"one": 60, "an": 60, "a": 60, "two": 120, "three": 180,
                "four": 240, "five": 300}.get(word, int(word) * 60 if word.isdigit() else 60)
    match = re.search(r"\b(one|an|a|two|three|four|five|\d+)\s+minutes?\b", text, re.I)
    if match:
        word = match.group(1).lower()
        return {"one": 1, "an": 1, "a": 1, "two": 2, "three": 3,
                "four": 4, "five": 5}.get(word, int(word) if word.isdigit() else 60)
    return 60


def regex_notice_plan(text, rooms):
    plan = empty_plan()
    low = text.lower()
    valid_rooms = {k(r.get("room")) for r in rooms if isinstance(r, dict) and r.get("room") is not None}
    room_numbers = set(re.findall(r"\b([1-4]0[1-5])\b", text))
    floor_numbers = set(re.findall(r"\bfloor\s*(\d)\b|\b(\d)(?:st|nd|rd|th)\s+floor\b", low))
    floors = {a or b for a, b in floor_numbers}
    targets = sorted(room_numbers | {room for room in valid_rooms if room[:1] in floors})
    when = time_text(text)
    duration = notice_duration(text)
    is_hold = bool(re.search(r"inspector|inspection|safety check|\bvip\b|\bvisit\b", low))
    requires_hold = bool(re.search(r"must be (?:empty|vacant)|stay that way", low))
    requires_hold = requires_hold or (is_hold and bool(re.search(r"empty|clear|vacant", low)))
    rng = re.search(
        r"(\d{1,2}:\d{2}|\d{1,2}\s*[ap]m)\s*(?:and|to|-|until)\s*"
        r"(\d{1,2}:\d{2}|\d{1,2}\s*[ap]m)", low)
    if targets and rng and re.search(r"keep|empty|vacant|clear|inspect|treat|do not (?:use|enter)", low):
        start, end = time_text(rng.group(1)), time_text(rng.group(2))
        if start and end:
            plan["hold_rooms"] = [{"room": room, "from": start, "until": end} for room in targets]
            plan["note"] = "Rooms kept empty and clean for the given time window."
            return plan
    if requires_hold and targets and when:
        plan["hold_rooms"] = [
            {"room": room, "from": when,
             "until": "%02d:%02d" % (((to_min(when) + duration) % 1440) // 60,
                                      (to_min(when) + duration) % 60)}
            for room in targets]
        plan["note"] = "Keep named rooms empty and clean for the visit."
        return plan

    bad = bool(re.search(
        r"out of order|out of service|flood|leak|unusable|not usable|unavailable|closed|"
        r"do not use|maintenance|broken|damage|no power|power cut|fire|smoke|gas|burst|mould|infest|pest",
        low))
    good = bool(re.search(r"back in service|reopened|reopen|available again|fixed|resolved|restored", low))
    if targets and good and not bad:
        plan["unblock_rooms"] = targets
        plan["note"] = "Named rooms are back in service."
        return plan
    if targets and bad:
        plan["block_rooms"] = targets
        plan["note"] = "Named rooms are temporarily out of service."
        if re.search(r"needs? cleaning|needs? to be cleaned|dirty", low):
            plan["clean_rooms"] = [{"room": room, "by": when} for room in targets if when]
        if re.search(r"needs? repair|repair by|fix by", low):
            plan["repair_rooms"] = [{"room": room, "by": when} for room in targets if when]
        return plan

    vip_room = re.search(r"\bvip\b.{0,50}\b(?:needs?|wants?)\b.{0,30}\broom\s*([1-4]0[1-5])\b|"
                         r"\broom\s*([1-4]0[1-5])\b.{0,50}\bvip\b", text, re.I)
    if vip_room and when:
        room = vip_room.group(1) or vip_room.group(2)
        plan["reserve"] = [{"booking_id": "VIP", "room": room}]
        plan["note"] = "Reserve the requested room for the VIP."
        return plan

    service = re.search(r"\broom\s*([1-4]0[1-5])\b.{0,50}\b(clean(?:ing)?|repair)\b.{0,25}\bby\b", low)
    if service and when:
        room, kind = service.group(1), service.group(2)
        plan["clean_rooms" if "clean" in kind else "repair_rooms"] = [{"room": room, "by": when}]
        plan["note"] = "Schedule the requested room service."
        return plan
    if "lift" in low and re.search(r"out of order|not working|broken|closed", low):
        plan["note"] = "Lift unavailable; keep step-free guests on floor 1."
        return plan
    return plan


def validate_notice_plan(plan, rooms):
    if not isinstance(plan, dict):
        return empty_plan()
    known = {k(r.get("room")) for r in rooms if isinstance(r, dict) and r.get("room") is not None}
    result = empty_plan()
    for key in NOTICE_KEYS:
        value = plan.get(key)
        if key == "note":
            result[key] = str(value or "")[:240]
            continue
        if not isinstance(value, list):
            continue
        for item in value:
            if key in ("block_rooms", "unblock_rooms"):
                room = k(item.get("room")) if isinstance(item, dict) else k(item)
                if room in known and room not in result[key]:
                    result[key].append(room)
                continue
            if not isinstance(item, dict):
                continue
            room = k(item.get("room", ""))
            if room not in known:
                continue
            cleaned = {"room": room}
            if key in ("hold_rooms", "clean_rooms", "repair_rooms"):
                time_fields = ("from", "until") if key == "hold_rooms" else ("by",)
                valid_times = True
                for field in time_fields:
                    value_text = time_text(str(item.get(field, "")))
                    if value_text is None:
                        valid_times = False
                        break
                    cleaned[field] = value_text
                if not valid_times:
                    continue
            if key == "reserve":
                booking_id = item.get("booking_id")
                if booking_id is None:
                    continue
                cleaned["booking_id"] = k(booking_id)
            result[key].append(cleaned)
    return result


def resolve_notice_plan(text, rooms, proposed):
    plan = validate_notice_plan(proposed, rooms) if proposed is not None else empty_plan()
    fallback = validate_notice_plan(regex_notice_plan(text, rooms), rooms)
    if fallback["hold_rooms"] and not plan["hold_rooms"]:
        return fallback
    if not has_notice_actions(plan) and (has_notice_actions(fallback) or not plan["note"]):
        return fallback
    return plan


def ai_read_notice(text, state_summary):
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        return None
    prompt = (
        "You plan notices for a hotel with 20 rooms: 101-105, 201-205, 301-305, "
        "401-405. The first digit is the floor. Rooms ending 1-2 are single, 3-4 "
        "double, and 5 family. Step-free guests must be on floor 1. Cleaners need "
        "30 minutes per room, one repair person needs 45 minutes per job, and "
        "occupied rooms are never cleaned. Never invent an action unsupported by "
        "the notice, or promise a refund. Current hotel time/state: %s. "
        "Return ONLY a JSON object in this format: "
        '{"hold_rooms":[{"room":"205","from":"HH:MM","until":"HH:MM"}],'
        '"block_rooms":["205"],"unblock_rooms":["205"],'
        '"clean_rooms":[{"room":"205","by":"HH:MM"}],'
        '"repair_rooms":[{"room":"205","by":"HH:MM"}],'
        '"reserve":[{"booking_id":"id","room":"205"}],"note":"short summary"}. '
        "All keys are optional. Hold rooms must stay empty and clean during the interval. "
        "Understand the notice text: %s" % (state_summary, text))
    try:
        response = requests.post(
            "https://api.anthropic.com/v1/messages",
            headers={"x-api-key": api_key, "anthropic-version": "2023-06-01",
                     "content-type": "application/json"},
            json={"model": os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-5-5"),
                  "max_tokens": 600,
                  "messages": [{"role": "user", "content": prompt}]},
            timeout=20)
        response.raise_for_status()
        payload = response.json()
        content = " ".join(block.get("text", "") for block in payload.get("content", [])
                           if isinstance(block, dict))
        start = content.find("{")
        return json.JSONDecoder().raw_decode(content[start:])[0] if start >= 0 else None
    except Exception as exc:
        log("NOTICE AI failed:", exc)
        return None


# ---------------------------------------------------------------- the bot
class Bot:
    def __init__(self):
        self.api = Api()
        self.rooms = {}          # room key -> room dict from /rooms
        self.room_of = {}        # booking key -> room key (guest staying)
        self.report = {}         # booking key -> dict from /bookings (can be stale)
        self.over = {}           # booking key -> newer data from events (wins over report)
        self.raw_b = {}          # booking key -> raw id as the API sent it
        self.cancelled, self.done, self.arrived = set(), set(), set()
        self.arrived_at = {}
        self.assigned = {}       # booking key -> room key I picked (guest not arrived yet)
        self.blocked, self.blocked_manual = set(), set()
        self.dirty_since = {}
        self.pending_clean = {}  # room key -> hotel minute dispatched
        self.clean_cooldown = {}
        self.msgs = []
        self.replied = set()
        self.repair_q = []
        self.repair_busy = None
        self.repair_until = 0
        self.after = 0
        self.need_report = True
        self.last_report = 0.0
        self.warned = {}
        self.evac_tried = {}
        self.holds = {}
        self.notice_reservations = {}
        self.clean_deadlines = {}
        self.repair_deadlines = {}
        self.priority_clean = set()
        self.last_hold_status = 0.0

    # ---- small things
    def now(self):
        return to_min(self.api.hotel_time)

    def eff(self, bid):
        return {**self.report.get(bid, {}), **self.over.get(bid, {})}

    def inactive(self, bid):
        if bid in self.cancelled or bid in self.done:
            return True
        st = str(self.eff(bid).get("status", "")).lower()
        return any(w in st for w in ("cancel", "out", "depart", "complete", "no_show", "noshow", "left"))

    def touch(self, bid, data):
        self.raw_b[k(bid)] = bid
        self.over.setdefault(k(bid), {}).update(data)

    def warn_once(self, key, *msg):
        if time.time() - self.warned.get(key, 0) > 30:
            self.warned[key] = time.time()
            log("WARN", *msg)

    # ---- reading the hotel
    def refresh_rooms(self):
        ok, d = self.api.call("GET", "/rooms")
        if not ok:
            return
        lst = d.get("rooms", d) if isinstance(d, dict) else d
        rooms = {k(r["room"]): r for r in lst if isinstance(r, dict) and "room" in r}
        if not rooms:
            return
        self.rooms = rooms
        self.room_of = {}
        now = self.now() or 0
        for rk, r in rooms.items():
            o = occ(r)
            if o:
                self.room_of[o] = rk
            if not r.get("clean") and not o:
                self.dirty_since.setdefault(rk, now)
            else:
                self.dirty_since.pop(rk, None)
            if r.get("clean"):
                self.pending_clean.pop(rk, None)

    def refresh_report(self):
        self.last_report = time.time()
        ok, d = self.api.call("GET", "/bookings")
        if not ok:
            self.need_report = True
            return
        self.need_report = False
        lst = d.get("bookings", d) if isinstance(d, dict) else d
        for b in lst or []:
            if isinstance(b, dict) and "booking_id" in b:
                self.raw_b[k(b["booking_id"])] = b["booking_id"]
                self.report[k(b["booking_id"])] = b

    def poll_events(self):
        while True:
            ok, d = self.api.call("GET", "/events", params={"after": self.after})
            if not ok:
                return
            evs = d.get("events", []) if isinstance(d, dict) else d
            for ev in evs or []:
                try:
                    self.handle_event(ev)
                except Exception:
                    log("event handling error", traceback.format_exc())
                try:
                    self.after = max(self.after, int(ev.get("event_id", 0)))
                except (TypeError, ValueError):
                    pass
            nxt = d.get("next") if isinstance(d, dict) else None
            try:
                if nxt is not None:
                    self.after = max(self.after, int(nxt))
            except (TypeError, ValueError):
                pass
            if not evs or len(evs) < 50:
                return

    @staticmethod
    def flat(d):
        out = {}
        def visit(value):
            if not isinstance(value, dict):
                return
            for kk, v in value.items():
                if isinstance(v, dict):
                    visit(v)
                else:
                    out[kk] = v
        visit(d)
        return out

    def handle_event(self, ev):
        t, d, occurred = ev.get("type"), self.flat(ev.get("data") or {}), ev.get("occurred_at")
        log("EVENT", ev.get("event_id"), t, json.dumps(d)[:300])
        bid = d.get("booking_id")
        if t in ("booking.created", "booking.changed") and bid is not None:
            self.touch(bid, self.flat(d))
            self.need_report = True
            log("MERGED BOOKING", bid, json.dumps(self.eff(k(bid)), ensure_ascii=False))
        elif t == "booking.cancelled" and bid is not None:
            self.touch(bid, {"status": "cancelled"})
            self.cancelled.add(k(bid))
            self.assigned.pop(k(bid), None)
        elif t == "guest.arrived" and bid is not None:
            self.touch(bid, {})
            self.arrived.add(k(bid))
            self.arrived_at[k(bid)] = to_min(occurred) or self.now() or 0
        elif t == "guest.checked_out":
            if bid is not None:
                self.touch(bid, {})
                self.done.add(k(bid))
                self.assigned.pop(k(bid), None)
            if d.get("room") is not None:
                self.dirty_since[k(d["room"])] = to_min(occurred) or self.now() or 0
        elif t == "message.received":
            mid = d.get("message_id")
            if mid is not None and k(mid) not in {k(m["id"]) for m in self.msgs}:
                text = str(d.get("text", ""))
                topics, escalate, repair = classify(text)
                if not topics or topics == ["question"]:
                    if REQUEST.search(text):
                        log("UNCLASSIFIED", text)
                self.msgs.append({"id": mid, "bid": bid, "text": text, "topics": topics,
                                  "escalate": escalate, "repair": repair, "tries": 0,
                                  "recv": to_min(occurred) or self.now() or 0})
                if bid is not None and k(bid) not in self.arrived and k(bid) not in self.room_of:
                    booking = self.eff(k(bid))
                    old = str(booking.get("comment") or "")
                    booking["comment"] = (old + "\n" + text).strip()
                    booking["pre_arrival_text"] = (str(booking.get("pre_arrival_text") or "") + "\n" + text).strip()
                    self.over[k(bid)] = booking
                    if (STEP_FREE_TEXT.search(text) or HIGH_FLOOR_TEXT.search(text)
                            or FLOOR_PREF_TEXT.search(text) or BIG_ROOM_TEXT.search(text)):
                        self.need_report = True
        elif t == "cleaning.finished":
            room = k(d.get("room"))
            self.pending_clean.pop(room, None)
            self.dirty_since.pop(room, None)
            if room in self.rooms:
                self.rooms[room]["clean"] = True
                self.rooms[room]["cleaner_inside"] = False
        elif t == "repair.finished":
            if self.repair_busy == k(d.get("room")):
                self.repair_busy = None
        elif t == "notice":
            self.handle_notice(d.get("text", ""))

    # ---- the notice (25 points!)
    def handle_notice(self, text):
        bar = "!" * 70
        log(bar)
        log("NOTICE:", text)
        log(bar)
        with open(os.path.join(HERE, "notices.txt"), "a", encoding="utf-8") as f:
            f.write("%s | %s\n" % (self.api.hotel_time, text))
        summary = self.notice_state_summary()
        rooms = list(self.rooms.values())
        proposed = ai_read_notice(text, summary)
        plan = resolve_notice_plan(text, rooms, proposed)
        log("NOTICE PLAN", json.dumps(plan, ensure_ascii=False))
        if not has_notice_actions(plan) and not plan["note"]:
            log("NOTICE NOT AUTO-HANDLED")
            return
        self.apply_plan(plan)

    def notice_state_summary(self):
        occupied = [rk for rk, room in self.rooms.items() if occ(room)]
        dirty = [rk for rk, room in self.rooms.items() if not room.get("clean")]
        step_free = [bid for bid in set(self.report) | set(self.over)
                     if guest_needs(self.eff(bid))["step_free"] and not self.inactive(bid)]
        return "time=%s occupied=%s dirty=%s step_free_bookings=%s" % (
            self.api.hotel_time, occupied, dirty, step_free)

    def apply_plan(self, plan):
        for item in plan["hold_rooms"]:
            room = item["room"]
            self.holds[room] = {"from": item["from"], "until": item["until"]}
            self.blocked.discard(room)
            log("HOLD ACTIVE NOW", room, "until", item["until"], "(must be empty and clean from", item["from"], ")")
        for room in plan["block_rooms"]:
            self.blocked.add(room)
        for room in plan["unblock_rooms"]:
            self.blocked.discard(room)
        for item in plan["clean_rooms"]:
            self.clean_deadlines[item["room"]] = to_min(item["by"])
        for item in plan["repair_rooms"]:
            room = item["room"]
            self.repair_deadlines[room] = to_min(item["by"])
            self.queue_repair(room, urgent=False, deadline=to_min(item["by"]))
        for item in plan["reserve"]:
            bid, room = item["booking_id"], item["room"]
            if room in self.rooms and not occ(self.rooms[room]) and room not in self.all_blocked():
                self.notice_reservations[k(bid)] = room
                self.assigned[k(bid)] = room
                ok, _ = self.api.call("POST", "/assign", {
                    "booking_id": self.raw_b.get(k(bid), bid),
                    "room": self.rooms[room]["room"]})
                if ok:
                    log("NOTICE RESERVE", bid, "->", room)
                    log("RAW BOOKING", bid, json.dumps(self.eff(k(bid)), ensure_ascii=False))
                else:
                    self.warn_once("reserve" + k(bid), "NOTICE reserve failed for", bid, room)
            else:
                self.warn_once("reserve" + k(bid), "NOTICE reserve room unavailable", bid, room)
        if plan.get("note"):
            log("NOTICE NOTE:", plan["note"])

    def monitor_holds(self):
        now = self.now()
        if now is not None:
            for room, details in list(self.holds.items()):
                until = to_min(details["until"])
                if until is not None and now >= until:
                    self.holds.pop(room, None)
                    log("HOLD RELEASED", room, "at", self.api.hotel_time)
        if time.time() - self.last_hold_status < 30:
            return
        self.last_hold_status = time.time()
        for room, details in self.holds.items():
            state = self.rooms.get(room, {})
            occupied = bool(occ(state))
            clean = bool(state.get("clean"))
            cleaner = bool(state.get("cleaner_inside"))
            log("HOLD STATUS", self.api.hotel_time, room, "occupied", occupied,
                "clean", clean, "cleaner_inside", cleaner, "from", details["from"],
                "until", details["until"])
            deadline = to_min(details["from"])
            if occupied or not clean:
                if deadline is not None and now is not None and now >= deadline - 30:
                    self.warn_once("hold-track-" + room, "hold room not on track", room,
                                   "occupied", occupied, "clean", clean, "cleaner_inside", cleaner)

    def read_overrides(self):
        p = os.path.join(HERE, "overrides.json")
        try:
            if os.path.exists(p):
                self.blocked_manual = {k(x) for x in json.load(open(p, encoding="utf-8")).get("blocked_rooms", [])}
        except Exception as e:
            self.warn_once("ovr", "overrides.json unreadable:", e)

    # ---- choosing rooms
    def reserved(self):
        return set(self.assigned.values())

    def all_blocked(self):
        return self.blocked | self.blocked_manual | set(self.holds)

    def score(self, b, rk, now, arr):
        r = self.rooms[rk]
        needs = guest_needs(b)
        rr, f, need = room_rank(rk), room_floor(rk), needs["size_rank"]
        if rr < need or (needs["step_free"] and f != 1):
            return None
        s = (rr - need) * 8
        if needs["want_big"]:
            s -= (rr - need) * 20
        if f < needs["min_floor"]:
            s += 10000 + (needs["min_floor"] - f) * 10
        if needs["prefer_high"] and f >= needs["min_floor"]:
            s -= f
        if f == 1 and not needs["step_free"]:
            s += 30
        if not r.get("clean"):
            cleaners_busy = sum(1 for room in self.rooms.values() if room.get("cleaner_inside"))
            cleaners_busy += len(self.pending_clean)
            slack = 30 if arr is None or now is None else max(0, arr - now)
            if cleaners_busy >= 2:
                slack -= 30
            if slack < 30:
                return None
            s += 100
        return s

    def best_room(self, b, now, arr, exclude=()):
        taken = self.reserved() | self.all_blocked() | set(exclude)
        candidates = []
        for rk, r in self.rooms.items():
            if occ(r) or rk in taken:
                continue
            s = self.score(b, rk, now, arr)
            if s is not None:
                candidates.append((s, rk))
        if not candidates:
            return None
        needs = guest_needs(b)
        preferred = [candidate for candidate in candidates if room_floor(candidate[1]) >= needs["min_floor"]]
        if preferred:
            candidates = preferred
        else:
            self.warn_once("lowfloor" + k(b.get("booking_id", "")),
                           "no room meets preferred minimum floor", needs["min_floor"],
                           "- falling back for", b.get("booking_id"))
        non_ground = [candidate for candidate in candidates if room_floor(candidate[1]) != 1]
        if non_ground and not needs["step_free"]:
            candidates = non_ground
        return min(candidates)

    def pending(self):
        out = []
        for bid in set(self.report) | set(self.over):
            if self.inactive(bid) or bid in self.room_of or bid in self.assigned:
                continue
            b = self.eff(bid)
            st = str(b.get("status", "")).lower()
            if any(w in st for w in ("stay", "in_house", "inhouse", "checked_in", "checked-in")):
                continue
            if b.get("checkout_due") and not b.get("arrival_time") and bid not in self.arrived:
                continue
            out.append(bid)
        return out

    def verify_assignments(self):
        for bid in list(self.assigned):
            if self.inactive(bid) or bid in self.room_of:
                self.assigned.pop(bid, None)
                continue
        # adopt rooms already given to arriving guests (e.g. after a restart)
        for bid in self.pending():
            rm = self.eff(bid).get("room")
            if rm is not None and k(rm) in self.rooms and k(rm) not in self.reserved() and k(rm) not in self.all_blocked() \
                    and not occ(self.rooms[k(rm)]):
                self.assigned[bid] = k(rm)

    def room_suitable(self, bid, rk, booking, now, arrival):
        room = self.rooms.get(rk)
        if room is None or rk in self.all_blocked():
            return False, "room blocked/unknown"
        occupant = occ(room)
        if occupant and occupant != bid:
            return False, "room occupied"
        if self.score(booking, rk, now, arrival) is None:
            return False, "room no longer suitable or cannot be cleaned in time"
        needs = guest_needs(booking)
        if room_floor(rk) < needs["min_floor"]:
            better = self.best_room(booking, now, arrival, exclude=[rk])
            if better and room_floor(better[1]) >= needs["min_floor"]:
                return False, "below requested minimum floor"
        return True, "suitable"

    def clean_by_time(self, bid, now, arrival):
        if bid not in self.arrived:
            return arrival
        arrived = self.arrived_at.get(bid, now or 0)
        elapsed = max(0, (now or arrived) - arrived)
        remaining = max(0, 30 - elapsed)
        return (now or arrived) + remaining

    def do_assignments(self):
        self.verify_assignments()
        now = self.now()
        self.priority_clean.clear()

        def order(bid):
            a = to_min(self.eff(bid).get("arrival_time"))
            return (0 if bid in self.arrived else 1, a if a is not None else 9999)

        guests = set(self.pending()) | set(self.assigned)
        for bid in sorted(guests, key=order):
            if self.inactive(bid) or bid in self.room_of:
                continue
            old_room = self.assigned.get(bid)
            b = dict(self.eff(bid))
            arr = to_min(b.get("arrival_time"))
            waiting = bid in self.arrived
            if not waiting and arr is not None and now is not None and arr - now > 240:
                continue                           # too early, keep rooms flexible
            if not b.get("room_type"):
                if not waiting:
                    continue                       # wait until the booking details are known
                b["room_type"] = "double"
            clean_by = self.clean_by_time(bid, now, arr)
            if old_room is None and b.get("room") is not None:
                proposed_room = k(b["room"])
                if proposed_room in self.rooms and proposed_room not in self.reserved():
                    old_room = proposed_room
            if old_room is not None:
                suitable, reason = self.room_suitable(bid, old_room, b, now, clean_by)
                if suitable and k(bid) in self.notice_reservations:
                    continue
                if suitable:
                    self.assigned[bid] = old_room
                    continue
                log("RECONCILE", bid, "from", old_room, "-", reason)
                b = dict(self.eff(bid))
                arr = to_min(b.get("arrival_time"))
                if not b.get("room_type") and waiting:
                    b["room_type"] = "double"
                clean_by = self.clean_by_time(bid, now, arr)
            best = self.best_room(b, now, clean_by, exclude=[old_room] if old_room else ())
            if not best:
                needs = guest_needs(b)
                if needs["step_free"]:
                    possible_floor1 = [
                        rk for rk, room in self.rooms.items()
                        if room_floor(rk) == 1 and room_rank(rk) >= needs["size_rank"]
                        and not room.get("clean") and not occ(room)
                        and rk not in self.reserved() | self.all_blocked()
                        and rk != old_room]
                    if possible_floor1:
                        self.priority_clean.add(min(possible_floor1, key=room_rank))
                        self.warn_once("stepfree-clean-" + bid,
                                       "no clean floor-1 room for", bid, "- waiting for cleaning")
                self.warn_once("noroom" + bid, "NO ROOM available for", bid, b)
                continue
            rk = best[1]
            ok, _ = self.api.call("POST", "/assign", {"booking_id": self.raw_b.get(bid, bid),
                                                      "room": self.rooms[rk]["room"]})
            if ok:
                self.assigned[bid] = rk
                needs = guest_needs(b)
                comment = " ".join(str(b.get(key) or "") for key in
                                   ("comment", "pre_arrival_text", "message_text"))
                matched = [match.group(0) for pattern in
                           (STEP_FREE_TEXT, HIGH_FLOOR_TEXT, BIG_ROOM_TEXT)
                           for match in pattern.finditer(comment)]
                if needs["step_free"] and not matched:
                    matched.append("step_free field")
                try:
                    has_children = int(b.get("children") or 0) > 0
                except (TypeError, ValueError):
                    has_children = bool(b.get("children"))
                if has_children:
                    matched.append("children field")
                log("WHY ROOM", rk, "floor", room_floor(rk), "size", room_rank(rk),
                    "clean", self.rooms[rk].get("clean"), "comment words matched",
                    ", ".join(sorted(set(matched))) or "none")
                log("ASSIGN", bid, "->", rk, "| score", best[0], "| needs", needs,
                    "| room clean", self.rooms[rk].get("clean"))
                log("RAW BOOKING", bid, json.dumps(self.eff(bid), ensure_ascii=False))

    def do_evacuate(self):
        """Move guests out of blocked rooms (a good reason to move someone)."""
        for rk in self.all_blocked():
            r = self.rooms.get(rk)
            if not r or not occ(r):
                continue
            bid = occ(r)
            retry = 3
            if time.time() - self.evac_tried.get(bid, 0) < retry:
                continue
            self.evac_tried[bid] = time.time()
            b = dict(self.eff(bid))
            if not b.get("room_type"):
                b["room_type"] = {1: "single", 2: "double", 3: "family"}[room_rank(rk)]
            now = self.now()
            best = self.best_room(b, now, now, exclude=[rk])
            if not best:
                self.warn_once("evac" + bid, "cannot find a room to move", bid, "out of", rk)
                continue
            ok, _ = self.api.call("POST", "/assign", {"booking_id": self.raw_b.get(bid, bid),
                                                      "room": self.rooms[best[1]]["room"]})
            log("MOVE guest", bid, "from blocked", rk, "to", best[1], "ok" if ok else "FAILED")
            if ok:
                self.assigned[bid] = best[1]
                needs = guest_needs(b)
                log("MOVE WHY", bid, "needs", needs, "room", best[1])
                log("RAW BOOKING", bid, json.dumps(self.eff(bid), ensure_ascii=False))

    # ---- cleaning
    def do_cleaning(self):
        now = self.now() or 0
        for rk in list(self.pending_clean):
            r = self.rooms.get(rk, {})
            if (r.get("clean") and not r.get("cleaner_inside")) or now - self.pending_clean[rk] > 60:
                self.pending_clean.pop(rk, None)
        busy = {rk for rk, r in self.rooms.items() if r.get("cleaner_inside")} | set(self.pending_clean)
        reserved = {rk: bid for bid, rk in self.assigned.items()}
        waiting_rooms = set()
        for bid, rk in self.assigned.items():
            if bid in self.arrived:
                waiting_rooms.add(rk)
        cands = []
        for rk, r in self.rooms.items():
            if r.get("clean") or occ(r) or rk in busy:
                continue
            if rk in self.all_blocked() and rk not in self.holds:
                continue
            if time.time() < self.clean_cooldown.get(rk, 0):
                continue
            since = self.dirty_since.get(rk, now)
            if rk in self.holds:
                tier, t = 0, to_min(self.holds[rk]["from"]) or 0
            elif rk in self.priority_clean:
                tier, t = 1, 0
            elif rk in waiting_rooms:
                tier, t = 1, 0
            elif rk in reserved:
                arr = to_min(self.eff(reserved[rk]).get("arrival_time"))
                tier, t = 1, arr if arr is not None else 0
            elif now - since > 180:
                tier, t = 2, since
            else:
                tier, t = 3, since
            deadline = self.clean_deadlines.get(rk)
            if deadline is not None and rk not in self.holds:
                tier, t = min(tier, 1), deadline
            cands.append((tier, t, rk))
        for _, _, rk in sorted(cands):
            if len(busy) >= 2:
                break
            ok, _ = self.api.call("POST", "/clean", {"room": self.rooms[rk]["room"]})
            if ok:
                self.pending_clean[rk] = now
                self.clean_deadlines.pop(rk, None)
                busy.add(rk)
                log("CLEAN sent to", rk)
            else:
                self.clean_cooldown[rk] = time.time() + 10

    # ---- messages and repairs
    def do_messages(self):
        todo = [m for m in self.msgs if k(m["id"]) not in self.replied]
        todo.sort(key=lambda m: (0 if "safety" in m["topics"] else 1, m["recv"]))
        for m in todo:
            bid = k(m["bid"]) if m["bid"] is not None else None
            room = self.room_of.get(bid) or self.assigned.get(bid) or (self.eff(bid).get("room") if bid else None)
            repair_sent = False
            if (m["repair"] or "safety" in m["topics"]) and room is not None:
                self.queue_repair(k(room), urgent="safety" in m["topics"])
                repair_sent = True
            issue = re.sub(r"\s+", " ", m["text"]).strip()
            issue = issue[:180] + ("..." if len(issue) > 180 else "")
            unclassified = m["topics"] == ["question"] and bool(REQUEST.search(m["text"]))
            text = compose_reply(m["topics"], repair_sent, issue, unclassified)
            ok, _ = self.api.call("POST", "/reply", {"message_id": m["id"], "text": text,
                                                     "topics": m["topics"], "escalate": m["escalate"]})
            m["tries"] += 1
            if ok or m["tries"] >= 3:
                self.replied.add(k(m["id"]))
            log("REPLY", m["id"], "| topics", m["topics"], "| escalate", m["escalate"],
                "| repair", repair_sent, "| ok" if ok else "| FAILED", "| msg:", m["text"][:120])

    def queue_repair(self, rk, urgent=False, deadline=None):
        if rk == self.repair_busy:
            return
        deadline_order = deadline if deadline is not None else 9999
        existing = next((q for q in self.repair_q if q[3] == rk), None)
        if existing:
            self.repair_q.remove(existing)
            deadline_order = min(existing[1], deadline_order)
            urgent = urgent or existing[0] == 0
            age = existing[2]
        else:
            age = self.now() or 0
        self.repair_q.append((0 if urgent else 1, deadline_order, age, rk))

    def do_repairs(self):
        now = self.now()
        if self.repair_busy and now is not None and now >= self.repair_until:
            self.repair_busy = None
        if self.repair_busy or not self.repair_q:
            return
        self.repair_q.sort()
        item = self.repair_q.pop(0)
        rk = item[3]
        room = self.rooms.get(rk, {}).get("room", rk)
        ok, _ = self.api.call("POST", "/repair", {"room": room})
        if ok:
            self.repair_busy = rk
            self.repair_until = (now or 0) + 45
            log("REPAIR sent to", rk)
            self.repair_deadlines.pop(rk, None)
        else:
            log("REPAIR failed for", rk)
            self.repair_q.append(item)

    # ---- main loop
    def day_finished(self):
        ok, d = self.api.call("GET", "/status")
        if ok and isinstance(d, dict):
            log("STATUS", json.dumps(d)[:200])
            if any(d.get(x) for x in ("finished", "done", "ended", "day_finished", "complete", "completed", "over")):
                return True
            if str(d.get("status", "")).lower() in ("finished", "done", "ended", "complete", "completed", "over"):
                return True
        return False

    def run(self):
        log("Bot started. Base:", BASE)
        n = 0
        while True:
            t0 = time.time()
            n += 1
            try:
                self.read_overrides()
                self.refresh_rooms()
                self.poll_events()
                if n == 1 or time.time() - self.last_report >= 60 or self.need_report:
                    self.refresh_report()
                self.do_evacuate()
                self.do_assignments()
                self.do_cleaning()
                self.do_messages()
                self.do_repairs()
                self.monitor_holds()
                if n % 8 == 0 and self.day_finished():
                    log("Day finished. Stopping.")
                    break
            except Exception:
                log("ERROR in main loop (continuing):", traceback.format_exc())
            time.sleep(max(0.0, 1.0 - (time.time() - t0)))


# ---------------------------------------------------------------- entry
def main():
    global LOGF
    a = sys.argv[1:]
    if a and a[0] == "notice" and len(a) >= 2:
        fake_rooms = [{"room": "%d0%d" % (floor, digit), "clean": True}
                      for floor in range(1, 5) for digit in range(1, 6)]
        text = " ".join(a[1:])
        summary = "time=12:00 occupied=[] dirty=[] step_free_bookings=[]"
        proposed = ai_read_notice(text, summary)
        plan = resolve_notice_plan(text, fake_rooms, proposed)
        print(json.dumps(plan, indent=2))
        return
    if not KEY:
        sys.exit("HOTEL_KEY is not set. Put it in .env or set the environment variable.")
    os.makedirs(os.path.join(HERE, "logs"), exist_ok=True)
    LOGF = open(os.path.join(HERE, "logs", "run-%s.log" % time.strftime("%Y%m%d-%H%M%S")), "a", encoding="utf-8")
    api = Api()
    if a:
        if a[0] == "assign" and len(a) == 3:
            res = api.call("POST", "/assign", {"booking_id": a[1], "room": int(a[2]) if a[2].isdigit() else a[2]})
        elif a[0] in ("clean", "repair") and len(a) == 2:
            res = api.call("POST", "/" + a[0], {"room": int(a[1]) if a[1].isdigit() else a[1]})
        elif a[0] == "rooms":
            res = api.call("GET", "/rooms")
        elif a[0] == "call" and len(a) >= 3:
            res = api.call(a[1].upper(), a[2], json.loads(a[3]) if len(a) > 3 else None)
        else:
            sys.exit(__doc__)
        print(json.dumps(res[1], indent=2))
        return
    Bot().run()


if __name__ == "__main__":
    main()


# NOTICE_TESTS
# python hotel_bot.py notice "Safety inspector: Rooms 205 and 405 must be empty and clean at 17:16 and stay that way for one hour."
# => hold_rooms 205 and 405 from 17:16 until 18:16
# python hotel_bot.py notice "Room 201 flooded; do not use."
# => block_rooms ["201"]
# python hotel_bot.py notice "Floor 2 closed for painting."
# => block_rooms ["201", "202", "203", "204", "205"]
# python hotel_bot.py notice "VIP needs room 105 by 15:00."
# => reserve [{"booking_id":"VIP","room":"105"}]
# python hotel_bot.py notice "The lift is out of order."
# => note that step-free guests must stay on floor 1
# python hotel_bot.py notice "Room 301 needs repair by 14:30."
# => repair_rooms [{"room":"301","by":"14:30"}]
# python hotel_bot.py notice "Room 405 back in service."
# => unblock_rooms ["405"]
# python hotel_bot.py notice "Please be aware of the important update."
# => empty plan; NOTICE NOT AUTO-HANDLED in a live run

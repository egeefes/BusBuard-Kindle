#!/usr/bin/env python3
"""
Dublin bus/Luas e-ink board server (for a jailbroken Kindle).

Rows (landscape):   47  Poolbeg St | 12^57 min | 4 stops^30s
                    11  Phoenix Pk | ...
                    116 when it's running, otherwise LUAS Green (double-tap -> L25)

Data, in order of preference:
  1. Transit app API (budgeted - free tier is 1,500 calls/month)
  2. TFI / NTA GTFS-Realtime (TripUpdates + Vehicles) + static timetable
  3. Luas Forecasting API (for the Luas row)
Stops-away for buses always comes from TFI vehicle GPS positions.

HTTP endpoints (plain HTTP for old Kindles):
  /                  browser preview
  /board.png         full image, Kindle orientation
  /update?have=N     what changed since version N:  "same N" | "full N" | "patch N" + "box x y w h" lines
  /tile?v=N&x&y&w&h  PNG crop of version N
  /touch?g=..&have=N touch gesture from the Kindle; replies like /update
  /board.json        debug data

Usage:
  NTA_API_KEY=... TRANSIT_API_KEY=... python3 busboard.py
  python3 busboard.py transit-setup                 # fill in Transit stop ids in config.json
  python3 busboard.py transit-stops <lat> <lon>     # list Transit stops near a point
"""
import base64
import io
import json
import logging
import math
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import deque
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
try:
    from zoneinfo import ZoneInfo
except ImportError:  # Python 3.8
    from backports.zoneinfo import ZoneInfo

from google.transit import gtfs_realtime_pb2 as rt
from PIL import Image, ImageChops, ImageDraw, ImageFont

HERE = os.path.dirname(os.path.abspath(__file__))
TZ = ZoneInfo("Europe/Dublin")
TFI_TU = "https://api.nationaltransport.ie/gtfsr/v2/TripUpdates"
TFI_VEH = "https://api.nationaltransport.ie/gtfsr/v2/Vehicles"
TRANSIT_HOST = "https://external.transitapp.com"
TRANSIT = {"version": "v3"}  # switches to v4 automatically if the key is rejected on v3
LUAS_URL = "http://luasforecasts.rpa.ie/xml/get.ashx?action=forecast&stop={stop}&encrypt=false"

MAX_DELAY = timedelta(minutes=45)
VEHICLE_MAX_AGE = 300

log = logging.getLogger("busboard")
CFG = {}
STATIC = None


def now_local():
    return datetime.now(TZ)


def http_get(url, headers=None, timeout=15):
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


# ==========================================================================
# TFI static timetable
# ==========================================================================
class Static:
    def __init__(self, path):
        d = json.load(open(path))
        self.built = d["built"]
        self.stops = d["stops"]
        self.code_to_ids = d["code_to_ids"]
        self.trips = d["trips"]
        self.calendar = d["calendar"]
        self.exceptions = d["exceptions"]
        by_stop = {}
        for tid, t in self.trips.items():
            for i, (sid, _seq, _secs) in enumerate(t["st"]):
                by_stop.setdefault(sid, []).append((tid, i))
        # Pre-compute calls per (line, direction).
        self.calls = {}
        for key, line in CFG["lines"].items():
            if line.get("type") == "luas":
                continue
            for di, d in enumerate(line["directions"]):
                sids = [s for code in d.get("stops", []) for s in self.code_to_ids.get(str(code), [])]
                calls = [(tid, i) for sid in sids for tid, i in by_stop.get(sid, [])
                         if self.trips[tid]["r"].upper() == line["route"].upper()]
                match = [m.lower() for m in d.get("match", []) if m]
                if match:
                    filtered = [c for c in calls if any(m in self.trips[c[0]]["h"].lower() for m in match)]
                    if calls and not filtered:
                        log.warning("%s %s: no headsign matches %s - ignoring match filter", key, d["en"], match)
                    else:
                        calls = filtered
                self.calls[(key, di)] = calls

    def runs_on(self, service_id, day):
        ds = day.strftime("%Y%m%d")
        exc = self.exceptions.get(service_id, {}).get(ds)
        if exc == 1:
            return True
        if exc == 2:
            return False
        c = self.calendar.get(service_id)
        return bool(c and c["start"] <= ds <= c["end"] and c["days"][day.weekday()])


def service_day_start(day):
    return datetime(day.year, day.month, day.day, 12, tzinfo=TZ) - timedelta(hours=12)


def dist_m(lat1, lon1, lat2, lon2):
    x = math.radians(lon2 - lon1) * math.cos(math.radians((lat1 + lat2) / 2))
    return 6371000 * math.hypot(x, math.radians(lat2 - lat1))


# ==========================================================================
# TFI realtime
# ==========================================================================
FEEDS = {"updates": {}, "vehicles": {}, "ok_at": None, "error": None}


NTA = {"next_at": 0.0, "turn": "tu", "have_tu": False, "have_veh": False}


def fetch_tfi_one(kind, api_key):
    """Fetch ONE NTA feed. The NTA allows one GTFS-R call per key per 60 s,
    so arrivals (tu) and bus positions (veh) take turns."""
    f = rt.FeedMessage()
    f.ParseFromString(http_get(TFI_TU if kind == "tu" else TFI_VEH,
                               {"x-api-key": api_key, "Cache-Control": "no-cache"}))
    if kind == "tu":
        FEEDS["updates"] = {e.trip_update.trip.trip_id: e.trip_update for e in f.entity if e.HasField("trip_update")}
        FEEDS["ok_at"] = now_local()
        NTA["have_tu"] = True
    else:
        vehicles = {}
        for e in f.entity:
            if e.HasField("vehicle") and e.vehicle.HasField("position"):
                v = e.vehicle
                vehicles[v.trip.trip_id] = (v.position.latitude, v.position.longitude, v.timestamp)
        FEEDS["vehicles"] = vehicles
        NTA["have_veh"] = True


def nta_tick(api_key):
    """Call the NTA at most once per `nta_min_gap_seconds`; back off on 429."""
    if time.time() < NTA["next_at"]:
        return None
    kind = NTA["turn"]
    if not NTA["have_tu"]:
        kind = "tu"
    gap = max(60, CFG.get("nta_min_gap_seconds", 61))
    try:
        fetch_tfi_one(kind, api_key)
        NTA["turn"] = "veh" if kind == "tu" else "tu"
        NTA["next_at"] = time.time() + gap
        return None
    except urllib.error.HTTPError as e:
        wait = gap
        if e.code == 429:
            try:
                wait = max(gap, int(e.headers.get("Retry-After", 0)))
            except ValueError:
                pass
            wait = max(wait, CFG.get("nta_backoff_seconds", 85))
        NTA["next_at"] = time.time() + wait
        log.warning("NTA %s fetch failed: HTTP %s - next try in %ds", kind, e.code, wait)
        return f"TFI {e.code}"
    except Exception as e:
        NTA["next_at"] = time.time() + gap
        log.warning("NTA %s fetch failed: %s", kind, e)
        return f"TFI {type(e).__name__}"


def realtime_eta(tu, trip, ti, sched, day_start):
    """(eta, skipped). Exact prediction for our stop if present, else the delay
    carried forward from the last updated stop before it."""
    sl = trip["st"]
    target_sid, target_seq, _ = sl[ti]
    sched_by_seq = {seq: secs for _s, seq, secs in sl}
    SKIPPED = rt.TripUpdate.StopTimeUpdate.SKIPPED
    NO_DATA = rt.TripUpdate.StopTimeUpdate.NO_DATA
    prior = after = None
    for u in sorted(tu.stop_time_update, key=lambda u: u.stop_sequence):
        seq = u.stop_sequence
        is_target = seq == target_seq or (not u.HasField("stop_sequence") and u.stop_id == target_sid)
        if is_target and u.schedule_relationship == SKIPPED:
            return sched, True
        if u.schedule_relationship == NO_DATA:
            continue
        ev = u.arrival if u.HasField("arrival") else (u.departure if u.HasField("departure") else None)
        if ev is None:
            continue
        if is_target and ev.HasField("time") and ev.time:
            return datetime.fromtimestamp(ev.time, TZ), False
        if ev.HasField("delay"):
            delay = ev.delay
        elif ev.HasField("time") and ev.time and seq in sched_by_seq:
            delay = ev.time - (day_start + timedelta(seconds=sched_by_seq[seq])).timestamp()
        else:
            continue
        if is_target:
            return sched + timedelta(seconds=delay), False
        if seq < target_seq:
            prior = delay
        elif after is None:
            after = delay
    delay = prior if prior is not None else after
    return sched + timedelta(seconds=delay or 0), False


def stops_away(veh, trip, ti, now_ts):
    """(stops, age_seconds); stops = -1 if the bus has passed, None if unknown."""
    if not veh:
        return None, None
    lat, lon, ts = veh
    age = int(now_ts - ts) if ts else None
    if age is not None and age > VEHICLE_MAX_AGE:
        return None, None
    sl = trip["st"]
    best_i, best_d = None, 1e12
    for i in range(min(len(sl), ti + 2)):
        s = STATIC.stops.get(sl[i][0])
        if s:
            d = dist_m(lat, lon, s[0], s[1])
            if d < best_d:
                best_i, best_d = i, d
    if best_i is None:
        return None, None
    if best_i > ti:
        return -1, age
    return ti - best_i, max(0, age or 0)


def tfi_departures(key, di, now):
    out = []
    lookahead = timedelta(minutes=CFG.get("lookahead_minutes", 99))
    updates, vehicles = FEEDS["updates"], FEEDS["vehicles"]
    now_ts = now.timestamp()
    CANCELED = rt.TripDescriptor.CANCELED
    for day in (now.date() - timedelta(days=1), now.date()):
        day_start = service_day_start(day)
        ds = day.strftime("%Y%m%d")
        for tid, ti in STATIC.calls.get((key, di), []):
            trip = STATIC.trips[tid]
            if not STATIC.runs_on(trip["s"], day):
                continue
            sched = day_start + timedelta(seconds=trip["st"][ti][2])
            if not (now - MAX_DELAY <= sched <= now + lookahead):
                continue
            tu = updates.get(tid)
            if tu is not None and tu.trip.start_date and tu.trip.start_date != ds:
                tu = None
            live, cancelled, eta = tu is not None, False, sched
            if live:
                if tu.trip.schedule_relationship == CANCELED:
                    cancelled = True
                else:
                    eta, cancelled = realtime_eta(tu, trip, ti, sched, day_start)
            away, age = (None, None) if cancelled else stops_away(vehicles.get(tid), trip, ti, now_ts)
            if away == -1:
                continue
            if eta < now - timedelta(seconds=30) or (not live and sched < now):
                continue
            out.append({"eta": eta, "sched": sched, "live": live and not cancelled, "cancelled": cancelled,
                        "stops": away, "age": age, "approx": False, "src": "tfi"})
    return out


# ==========================================================================
# Transit app API (budgeted)
# ==========================================================================
class TransitBudget:
    """Keeps Transit calls within the plan: N per month, M per minute,
    spread evenly over the configured hours."""

    def __init__(self, cfg, path):
        self.cfg, self.path = cfg, path
        self.recent = deque()
        try:
            self.usage = json.load(open(path))
        except Exception:
            self.usage = {"month": "", "count": 0}

    def _in_hours(self, now):
        if self.cfg.get("weekdays_only") and now.weekday() >= 5:
            return False
        hours = self.cfg.get("hours") or []
        if not hours:
            return True
        hm = now.strftime("%H:%M")
        return any(a <= hm < b for a, b in (h.split("-") for h in hours))

    def interval(self, n_stops):
        if self.cfg.get("min_interval_seconds"):
            return self.cfg["min_interval_seconds"]
        hours = self.cfg.get("hours") or ["00:00-24:00"]
        per_day = 0
        for h in hours:
            a, b = h.split("-")
            per_day += (int(b[:2]) * 60 + int(b[3:])) - (int(a[:2]) * 60 + int(a[3:]))
        days = 22 if self.cfg.get("weekdays_only") else 31
        active_s = per_day * 60 * days
        return max(30, math.ceil(active_s * max(1, n_stops) / (self.cfg.get("monthly_limit", 1500) * 0.9)))

    def allow(self, now, ignore_hours=False):
        month = now.strftime("%Y-%m")
        if self.usage["month"] != month:
            self.usage = {"month": month, "count": 0}
        if self.usage["count"] >= self.cfg.get("monthly_limit", 1500):
            return False
        while self.recent and time.time() - self.recent[0] > 60:
            self.recent.popleft()
        if len(self.recent) >= self.cfg.get("per_minute", 5):
            return False
        return ignore_hours or self._in_hours(now)

    def record(self):
        self.recent.append(time.time())
        self.usage["count"] += 1
        try:
            json.dump(self.usage, open(self.path, "w"))
        except OSError:
            pass


TRANSIT_CACHE = {}  # global_stop_id -> (fetched_epoch, json)
BOOST = {}          # global_stop_id -> epoch until which Transit is used regardless of hours
TCTX = {"key": None, "budget": None, "gap": 240}


def transit_due(gid, now):
    """Fetch this stop from Transit now? Same spacing and monthly cap either way;
    a long-press boost only lifts the time-of-day window."""
    if not TCTX["key"]:
        return False
    last = TRANSIT_CACHE.get(gid, (0,))[0]
    boosted = BOOST.get(gid, 0) > time.time()
    return time.time() - last >= TCTX["gap"] and TCTX["budget"].allow(now, ignore_hours=boosted)


def transit_try(gid, now):
    if not transit_due(gid, now):
        return None
    try:
        TCTX["budget"].record()
        transit_fetch(gid, TCTX["key"])
    except Exception as e:
        log.warning("Transit fetch failed: %s", e)
        return "Transit"
    return None


def transit_get(path, params, api_key):
    """GET a Transit public endpoint; on 401/403/404/410 try the other API version once."""
    q = urllib.parse.urlencode(params)
    headers = {"apiKey": api_key, "Accept-Language": "en"}
    try:
        return json.loads(http_get(f"{TRANSIT_HOST}/{TRANSIT['version']}/public/{path}?{q}", headers))
    except urllib.error.HTTPError as e:
        if e.code not in (401, 403, 404, 410):
            raise
        other = "v4" if TRANSIT["version"] == "v3" else "v3"
        log.warning("Transit %s returned HTTP %s - trying %s", TRANSIT["version"], e.code, other)
        data = json.loads(http_get(f"{TRANSIT_HOST}/{other}/public/{path}?{q}", headers))
        TRANSIT["version"] = other
        return data


def transit_fetch(gid, api_key):
    data = transit_get("stop_departures", {"global_stop_id": gid, "global_stop_ids": gid,
                                           "remove_cancelled": "false", "should_update_realtime": "true"}, api_key)
    TRANSIT_CACHE[gid] = (time.time(), data)


def transit_departures(line, d, now):
    """Departures from the cached Transit response, or None if none fresh enough."""
    gid = d.get("transit_stop")
    if not gid or gid not in TRANSIT_CACHE:
        return None
    fetched, data = TRANSIT_CACHE[gid]
    if time.time() - fetched > CFG["transit"].get("max_age_seconds", 90):
        return None
    want = str(line.get("transit_route") or line.get("route", "")).lower()
    match = [m.lower() for m in (d.get("match") or []) + [d["en"]] if m]
    out = []
    for rd in data.get("route_departures", []):
        names = [str(rd.get(k, "")).lower() for k in ("route_short_name", "route_long_name")]
        if want not in names and not any(want and want in n for n in names):
            continue
        its = rd.get("itineraries", [])
        for it in its:
            head = " ".join(str(it.get(k, "")) for k in ("direction_headsign", "merged_headsign", "headsign")).lower()
            if len(its) > 1 and not any(m in head for m in match):
                continue
            for si in it.get("schedule_items", []):
                t = si.get("departure_time")
                if not t:
                    continue
                eta = datetime.fromtimestamp(t, TZ)
                sched = datetime.fromtimestamp(si.get("scheduled_departure_time") or t, TZ)
                cancelled = bool(si.get("is_cancelled"))
                if eta < now - timedelta(seconds=30):
                    continue
                go_field = CFG["transit"].get("go_field")
                out.append({"eta": eta, "sched": sched, "live": bool(si.get("is_real_time")) and not cancelled,
                            "cancelled": cancelled, "stops": None, "age": None, "approx": False, "src": "transit",
                            "dest": str(it.get("direction_headsign") or it.get("headsign") or "").strip(),
                            "go": bool(go_field and si.get(go_field))})
    return out


# ==========================================================================
# Luas Forecasting API
# ==========================================================================
LUAS_CACHE = {}  # stop -> (fetched_epoch, created_dt, {direction: [(mins, dest)]})


LUAS_CODES = {}


def luas_code(stop):
    """Accepts a stop code (STI) or name (Stillorgan); looks names up once via action=stops."""
    if stop in LUAS_CODES:
        return LUAS_CODES[stop]
    code = stop
    if not (stop.isupper() and len(stop) <= 4):
        try:
            root = ET.fromstring(http_get("http://luasforecasts.rpa.ie/xml/get.ashx?action=stops&encrypt=false", timeout=10))
            want = stop.strip().lower()
            for el in root.iter("stop"):
                names = [(el.text or "").strip().lower(), (el.get("pronunciation") or "").strip().lower()]
                if want in names:
                    code = el.get("abrev") or el.get("abv") or el.get("code") or stop
                    break
            log.info("Luas stop %r -> %r", stop, code)
        except Exception as e:
            log.warning("Luas stop lookup failed (%s); using %r as-is", e, stop)
            return stop
    LUAS_CODES[stop] = code
    return code


def luas_fetch(stop):
    root = ET.fromstring(http_get(LUAS_URL.format(stop=urllib.parse.quote(luas_code(stop))), timeout=10))
    created = root.get("created")
    try:
        created = datetime.fromisoformat(created).replace(tzinfo=TZ)
    except Exception:
        created = now_local()
    dirs = {}
    for d in root.findall("direction"):
        trams = []
        for t in d.findall("tram"):
            due, dest = (t.get("dueMins") or "").strip(), t.get("destination", "")
            if due.upper() == "DUE":
                trams.append((0, dest))
            elif due.isdigit():
                trams.append((int(due), dest))
        dirs[d.get("name", "")] = trams
    LUAS_CACHE[stop] = (time.time(), created, dirs)


def luas_departures(line, d, now):
    stop = d.get("luas_stop")
    if not stop or stop not in LUAS_CACHE:
        return None                                    # no data (not "no service")
    fetched, created, dirs = LUAS_CACHE[stop]
    if time.time() - fetched > CFG.get("luas_refresh_seconds", 120) + 120:
        return None
    mps = line.get("minutes_per_stop", 2)
    age = max(0, int((now - created).total_seconds()))
    out = []
    for mins, dest in dirs.get(d.get("luas_dir", "Inbound"), []):
        eta = created + timedelta(minutes=mins)
        out.append({"eta": eta, "sched": eta, "live": True, "cancelled": False, "dest": dest.strip(),
                    "stops": max(0, round(mins / mps)), "age": age, "approx": True, "src": "luas"})
    return out


# ==========================================================================
# Combining sources, rows and UI state
# ==========================================================================
NODATA = set()     # (line, direction) whose live source is currently unavailable
UI = {"dir": {}, "alt": {}, "last_touch": 0.0}  # line -> direction ; row -> L25 override


def cur_dir(key):
    line = CFG["lines"][key]
    return UI["dir"].get(key, line.get("default", 0)) % len(line["directions"])


def maybe_reset():
    """Back to the default table after `reset_after_minutes` without a touch."""
    if (UI["dir"] or UI["alt"]) and time.time() - UI["last_touch"] > CFG.get("reset_after_minutes", 5) * 60:
        UI["dir"].clear()
        UI["alt"].clear()
        log.info("No touch for %s min - back to default rows", CFG.get("reset_after_minutes", 5))


def departures(key, di, now):
    line = CFG["lines"][key]
    d = line["directions"][di]
    tr = transit_departures(line, d, now)
    if line.get("type") == "luas":
        deps = tr if tr else luas_departures(line, d, now)
        if deps is None:
            NODATA.add((key, di))
            deps = []
        else:
            NODATA.discard((key, di))
        if tr:  # Transit has no tram position: estimate stops from minutes
            mps = line.get("minutes_per_stop", 2)
            for x in deps:
                x["stops"] = max(0, round((x["eta"] - now).total_seconds() / 60 / mps))
                x["approx"] = True
    else:
        tfi = tfi_departures(key, di, now)
        if tr:
            used = set()
            for x in tr:  # borrow GPS stops-away from the matching TFI trip
                best = None
                for j, y in enumerate(tfi):
                    diff = abs((y["sched"] - x["sched"]).total_seconds())
                    if j not in used and diff <= 150 and (best is None or diff < best[0]):
                        best = (diff, j)
                if best:
                    used.add(best[1])
                    x["stops"], x["age"] = tfi[best[1]]["stops"], tfi[best[1]]["age"]
            deps = tr
        else:
            deps = tfi
    deps.sort(key=lambda x: x["eta"])
    return deps


def line_active(key, now):
    line = CFG["lines"][key]
    win = line.get("active_within_minutes")
    if not win:
        return True
    limit = now + timedelta(minutes=win)
    return any(not x["cancelled"] and x["eta"] <= limit
               for di in range(len(line["directions"])) for x in departures(key, di, now))


def row_line(i, now):
    r = CFG["rows"][i]
    if "line" in r:
        return r["line"]
    if UI["alt"].get(i) and r.get("alt"):
        return r["alt"]
    for k in r["auto"]:
        if line_active(k, now):
            return k
    return r["auto"][-1]


def board_data(now):
    rows = []
    for i in range(len(CFG["rows"])):
        key = row_line(i, now)
        line = CFG["lines"][key]
        di = cur_dir(key)
        rows.append({"key": key, "dir": di, "deps": departures(key, di, now)})
    return rows


# ==========================================================================
# Rendering
# ==========================================================================
def font(size, bold=False):
    name = "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"
    for d in ("/usr/share/fonts/truetype/dejavu", HERE):
        p = os.path.join(d, name)
        if os.path.exists(p):
            return ImageFont.truetype(p, size)
    return ImageFont.load_default(size)


def fit_font(dr, text, max_w, size, bold=True, min_size=20):
    while size > min_size and dr.textlength(text, font=font(size, bold)) > max_w:
        size -= 4
    return font(size, bold)


def ellipsize(dr, text, f, max_w):
    if dr.textlength(text, font=f) <= max_w:
        return text
    while text and dr.textlength(text + "…", font=f) > max_w:
        text = text[:-1]
    return text + "…"


def bolt(dr, x, base, h):
    """Small lightning bolt, bottom-left at (x, base)."""
    w = h * 0.6
    pts = [(x + w * 0.55, base - h), (x, base - h * 0.4), (x + w * 0.45, base - h * 0.4),
           (x + w * 0.2, base), (x + w, base - h * 0.62), (x + w * 0.55, base - h * 0.62)]
    dr.polygon(pts, fill=0)


def landscape_size():
    w, h = CFG.get("screen", [600, 800])
    return (h, w) if CFG.get("rotate", 0) in (90, 270) else (w, h)


DEFAULT_TEXT = {"nodata": {"en": "No data", "ga": "Gan sonraí"}}


def T(key, lang):
    return CFG["text"].get(key, DEFAULT_TEXT.get(key, {})).get(lang, key)


def fmt_age(a):
    return f"{a}s" if a < 60 else f"{a // 60}m"


def render(rows, now):
    LW, LH = landscape_size()
    s = LH / 600
    S = lambda n: int(round(n * s))
    lang = "ga" if now.minute % 2 else "en"
    img = Image.new("L", (LW, LH), 255)
    dr = ImageDraw.Draw(img)
    footer = S(44)
    row_h = (LH - footer) / len(rows)
    c1, c2, c3 = S(16), S(330), S(585)
    GEOM["rows"] = [(int(i * row_h), int((i + 1) * row_h)) for i in range(len(rows))]
    GEOM["col2"] = (c2 - S(8), c3 - S(24))
    GEOM["col3"] = (c3 - S(8), LW - S(12))
    GEOM["due"] = [False] * len(rows)
    GEOM["near"] = [False] * len(rows)

    for i, row in enumerate(rows):
        y = int(i * row_h)
        base = int(y + row_h / 2 + S(30))
        for cx in (c2 - S(16), c3 - S(16)):  # column dividers
            dr.line((cx, int(y + S(24)), cx, int(y + row_h - S(24))), fill=150, width=S(2))
        line = CFG["lines"][row["key"]]
        d = line["directions"][row["dir"]]
        deps = row["deps"]
        first = deps[0] if deps else None
        nxt = deps[1] if len(deps) > 1 else None

        # --- column 1: route number + direction ---------------------------
        is_luas = line.get("type") == "luas"
        label = line.get("label", {}).get(lang) if is_luas else row["key"]
        fnum = font(S(72) if is_luas or len(label) > 3 else S(92), True)
        nbase = int(y + row_h / 2 + S(14))
        dr.text((c1, nbase), label, font=fnum, fill=0, anchor="ls")
        nb = dr.textbbox((c1, nbase), label, font=fnum, anchor="ls")
        name = d[lang]
        if is_luas and first and first.get("dest"):
            dest = first["dest"]
            if lang == "ga":
                norm = lambda t: t.replace("'", "").replace("’", "").replace(".", "").lower()
                ga = {norm(k): v for k, v in line.get("names_ga", {}).items()}
                dest = ga.get(norm(dest), dest)
            name = dest
        name_w = c2 - c1 - S(28)
        fname = fit_font(dr, name, name_w, S(28), bold=False, min_size=S(18))
        dr.text((c1, nbase + S(40)), ellipsize(dr, name, fname, name_w), font=fname, fill=0, anchor="ls")
        if first and not first["live"] and not first["cancelled"]:  # ? over the number
            r = S(19)
            cx, cy = nb[2] + S(12), nb[1] - S(6)
            dr.ellipse((cx - r, cy - r, cx + r, cy + r), fill=0, outline=255, width=S(3))
            dr.text((cx, cy + S(1)), "?", font=font(S(28), True), fill=255, anchor="mm")

        # --- column 2: minutes ^ next planned (centred) -------------------
        col2 = (c2, c3 - S(16))
        col3 = (c3, LW - S(16))
        mid = lambda col, w: (col[0] + col[1]) / 2 - w / 2
        fu, fsup = font(S(26)), font(S(34), True)
        if not first:
            msg = T("nodata", lang) if (row["key"], row["dir"]) in NODATA else T("none", lang)
            f = fit_font(dr, msg, col2[1] - col2[0] - S(20), S(34), False)
            w = dr.textlength(msg, font=f)
            dr.text((mid(col2, w), base), msg, font=f, fill=90, anchor="ls")
        else:
            mins = max(0, int((first["eta"] - now).total_seconds() // 60))
            due = not first["cancelled"] and (mins == 0 or (first["stops"] == 0 and not first["approx"]))
            GEOM["due"][i] = due
            GEOM["near"][i] = (not first["cancelled"] and first["stops"] is not None
                               and first["stops"] < CFG.get("pulse_under_stops", 3))
            sup = None
            if nxt:
                sup = str(max(0, int((nxt["eta"] - now).total_seconds() // 60)))
            big = T("due", lang) if due else str(mins)
            unit = "" if due else T("min", lang)
            fb = fit_font(dr, big, col2[1] - col2[0] - S(90), S(84) if due else S(104))
            bw = dr.textlength(big, font=fb)
            fq = font(S(18), True)
            sup_q = bool(nxt and not nxt["live"] and not nxt["cancelled"])
            side = max(dr.textlength(unit, font=fu) + (S(30) if first.get("go") and unit else 0) if unit else 0,
                       (dr.textlength(sup, font=fsup) + (S(4) + dr.textlength("?", font=fq) if sup_q else 0)) if sup else 0)
            x = mid(col2, bw + (S(6) + side if side else 0))
            dr.text((x, base), big, font=fb, fill=0, anchor="ls")
            bb = dr.textbbox((x, base), big, font=fb, anchor="ls")
            if first["cancelled"]:  # X over the minutes
                for a, b in (((bb[0], bb[1]), (bb[2], bb[3])), ((bb[0], bb[3]), (bb[2], bb[1]))):
                    dr.line((a, b), fill=255, width=S(11))
                    dr.line((a, b), fill=0, width=S(5))
            ux = bb[2] + S(6)
            if unit:
                dr.text((ux, base), unit, font=fu, fill=0, anchor="ls")
                if first.get("go"):
                    bolt(dr, ux + dr.textlength(unit, font=fu) + S(4), base, S(26))
            if sup:
                dr.text((ux, bb[1]), sup, font=fsup, fill=0, anchor="lt")
                sb = dr.textbbox((ux, bb[1]), sup, font=fsup, anchor="lt")
                if nxt["cancelled"]:  # small X over the next-bus minutes
                    for a, b2 in (((sb[0] - S(2), sb[1] - S(2)), (sb[2] + S(2), sb[3] + S(2))),
                                  ((sb[0] - S(2), sb[3] + S(2)), (sb[2] + S(2), sb[1] - S(2)))):
                        dr.line((a, b2), fill=255, width=S(6))
                        dr.line((a, b2), fill=0, width=S(3))
                elif sup_q:  # tiny ? = timetable time, not live
                    dr.text((sb[2] + S(4), sb[1]), "?", font=fq, fill=0, anchor="lt")

        # --- column 3: stops away ^ age (centred) -------------------------
        if first and first["stops"] is not None and not first["cancelled"]:
            n = first["stops"]
            txt = str(n)
            f = font(S(72), True)
            unit = T("stop" if n == 1 else "stops", lang)
            age = fmt_age(first["age"]) if first["age"] is not None else ""
            fa = font(S(26), True)
            side = max(dr.textlength(unit, font=fu) + (S(30) if first.get("go") else 0), dr.textlength(age, font=fa))
            x = mid(col3, dr.textlength(txt, font=f) + S(6) + side)
            dr.text((x, base), txt, font=f, fill=0, anchor="ls")
            bb = dr.textbbox((x, base), txt, font=f, anchor="ls")
            dr.text((bb[2] + S(6), base), unit, font=fu, fill=0, anchor="ls")
            if first.get("go"):
                bolt(dr, bb[2] + S(10) + dr.textlength(unit, font=fu), base, S(26))
            if age:
                dr.text((bb[2] + S(6), bb[1]), age, font=fa, fill=0, anchor="lt")
        else:
            f = font(S(72), True)
            dr.text((mid(col3, dr.textlength("–", font=f)), base), "–", font=f, fill=150, anchor="ls")

        if i < len(rows) - 1:
            dr.line((S(12), int(y + row_h), LW - S(12), int(y + row_h)), fill=170, width=S(2))

    # --- footer -----------------------------------------------------------
    fy = LH - footer
    dr.line((0, fy, LW, fy), fill=0, width=S(2))
    ff = font(S(22))
    dr.text((S(16), fy + footer // 2), STATUS.get("text", ""), font=ff, fill=0, anchor="lm")
    dr.text((LW - S(16), fy + footer // 2), now.strftime("%H:%M"), font=font(S(26), True), fill=0, anchor="rm")

    return img  # landscape; redraw() rotates it for the Kindle


# ==========================================================================
# Versions + diff (partial refresh)
# ==========================================================================
STATUS = {"text": ""}
GEOM = {"rows": [], "col2": (0, 0), "due": []}
LAST = {"land": None, "rows": None}   # previous landscape image + (key, dir) per row
ANIM_REQ = []                          # requested by touches: ("hslide", row, dir) / ("vslide", row)
ANIMS = deque(maxlen=20)               # {"id", "t", "kindle": [(png, x, y, w, h, wave)], "land": [...]}
ANIM_SEQ = {"n": 0}
PULSE = {}                             # row -> last pulse epoch


def bw(img):
    """1-bit look for fast e-ink waveforms (DU/A2 can only do black and white)."""
    return img.point(lambda p: 0 if p < 140 else 255)


def land_to_portrait_box(x0, y0, x1, y1):
    LW, LH = landscape_size()
    rot = CFG.get("rotate", 0)
    if rot == 90:
        return y0, LW - x1, y1 - y0, x1 - x0
    if rot == 270:
        return LH - y1, x0, y1 - y0, x1 - x0
    return x0, y0, x1 - x0, y1 - y0


def slide_frames(old, new, axis, direction, steps):
    """Frames of `old` sliding out and `new` sliding in (same size crops)."""
    W, H = new.size
    out = []
    for k in range(1, steps + 1):
        f = Image.new("L", (W, H), 255)
        t = k / (steps + 1)
        if axis == "x":
            off = int(t * W) * direction
            f.paste(old, (off, 0))
            f.paste(new, (off - direction * W, 0))
        else:
            off = int(t * H)
            f.paste(old, (0, -off))
            f.paste(new, (0, H - off))
        out.append(bw(f))
    return out


def fade(img, a):
    """Lighten dark pixels toward white: a=0 unchanged, a=1 white."""
    return img.point(lambda p: int(255 - (255 - p) * (1 - a)))


def add_anim(box, frames, final, ms=180, wave="DU"):
    """box in landscape px; frames = fast B/W frames; final = clean last frame."""
    x0, y0, x1, y1 = box
    rot = CFG.get("rotate", 0)
    LW, LH = landscape_size()
    px, py, pw, ph = land_to_portrait_box(x0, y0, x1, y1)
    kindle, land = [], []
    for img, wave in [(f, wave) for f in frames] + [(final, "AUTO")]:
        b1 = io.BytesIO()
        (img.rotate(rot, expand=True) if rot else img).save(b1, "PNG")
        kindle.append((b1.getvalue(), px, py, pw, ph, wave))
        land.append((_png(img), x0 / LW, y0 / LH, (x1 - x0) / LW, (y1 - y0) / LH))
    ANIM_SEQ["n"] += 1
    ANIMS.append({"id": ANIM_SEQ["n"], "t": time.time(), "kindle": kindle, "land": land, "ms": ms})


def _png(img):
    b = io.BytesIO()
    img.save(b, "PNG")
    return b.getvalue()


def make_anims(old_land, new_land, rows):
    """Called from redraw() with the previous and new landscape images."""
    if old_land is None or old_land.size != new_land.size:
        ANIM_REQ.clear()
        return
    LW, _ = landscape_size()
    steps = CFG.get("anim_frames", 3)
    touched = set()
    while ANIM_REQ:
        req = ANIM_REQ.pop(0)
        r = req[1]
        if r >= len(GEOM["rows"]):
            continue
        y0, y1 = GEOM["rows"][r]
        box = (0, y0 + 2, LW, y1 - 2)
        o, n = old_land.crop(box), new_land.crop(box)
        if req[0] == "hslide":
            add_anim(box, slide_frames(o, n, "x", req[2], steps), n)
        else:
            add_anim(box, slide_frames(o, n, "y", -1, steps), n)
        touched.add(r)
        PULSE[r] = time.time()
    prev_rows = LAST["rows"] or []
    for r, (y0, y1) in enumerate(GEOM["rows"]):
        if r in touched or not GEOM["due"][r]:
            continue
        if CFG["lines"].get(rows[r]["key"], {}).get("type") == "luas":
            continue                                   # no Due roll on the Luas row
        same_row = r < len(prev_rows) and prev_rows[r][:2] == (rows[r]["key"], rows[r]["dir"])
        x0, x1 = GEOM["col2"]
        box = (x0, y0 + S_(12), x1, y1 - S_(12))
        o, n = old_land.crop(box), new_land.crop(box)
        if GEOM["due"][r] and same_row and not prev_rows[r][2]:   # just became Due -> roll up
            add_anim(box, slide_frames(o, n, "y", -1, steps), n)
            PULSE[r] = time.time()



PULSES = {}        # key -> {"kindle": [png], "land": [png], "box": (x, y, w, h), "lbox": fractions, "phase": n}
PULSE_NOW = []     # keys pulsing right now


def build_pulses(land):
    """Continuous 'breathing' for Due minutes and for buses < N stops away. The
    Kindle/browser loop these frames between updates; keys change when content does."""
    import hashlib
    levels = [0.3, 0.55, 0.75, 0.55, 0.3, 0.0]   # last = clean original
    LW, LH = landscape_size()
    rot = CFG.get("rotate", 0)
    now_keys = []
    keys_by_row = [x[0] for x in (LAST["rows"] or [])]
    for r, (y0, y1) in enumerate(GEOM["rows"]):
        if r < len(keys_by_row) and CFG["lines"].get(keys_by_row[r], {}).get("type") == "luas":
            continue                                   # no pulsing on the Luas row
        for kind, flag, col, phase in (("due", GEOM["due"], GEOM["col2"], 0),
                                       ("near", GEOM["near"], GEOM["col3"], 0)):   # same beat
            if not flag[r]:
                continue
            box = (col[0], y0 + S_(12), col[1], y1 - S_(12))
            crop = land.crop(box)
            key = hashlib.md5(crop.tobytes() + repr((box, kind)).encode()).hexdigest()[:10]
            if key not in PULSES:
                frames = [fade(crop, a) for a in levels]
                PULSES[key] = {
                    "kindle": [_png(f.rotate(rot, expand=True) if rot else f) for f in frames],
                    "land": [_png(f) for f in frames],
                    "box": land_to_portrait_box(*box),
                    "lbox": (box[0] / LW, box[1] / LH, (box[2] - box[0]) / LW, (box[3] - box[1]) / LH),
                    "phase": phase, "t": time.time()}
            now_keys.append(key)
    PULSE_NOW[:] = now_keys
    for k in [k for k in PULSES if k not in now_keys and time.time() - PULSES[k]["t"] > 120]:
        del PULSES[k]


def pause_steps():
    return max(0, round(CFG.get("pulse_pause_ms", 2000) / CFG.get("due_pulse_frame_ms", 380)))


def pulse_lines():
    ms = CFG.get("due_pulse_frame_ms", 380)
    out = []
    for k in PULSE_NOW:
        p = PULSES[k]
        x, y, w, h = p["box"]
        out.append(f"pulse {k} {len(p['kindle'])} {x} {y} {w} {h} {ms * 1000} {p['phase']} {pause_steps()}\n")
    return "".join(out)


def offline_banner():
    """Footer-sized 'offline' strip, pre-rotated for the Kindle, plus where to draw it."""
    LW, LH = landscape_size()
    fh = S_(44)
    img = Image.new("L", (LW, fh), 255)
    dr = ImageDraw.Draw(img)
    dr.rectangle((0, 0, LW - 1, fh - 1), fill=0)
    dr.text((S_(16), fh // 2), "⚠ Offline – times may be out of date · As líne", font=font(S_(22), True),
            fill=255, anchor="lm")
    rot = CFG.get("rotate", 0)
    x, y, w, h = land_to_portrait_box(0, LH - fh, LW, LH)
    return _png(img.rotate(rot, expand=True) if rot else img), f"{x} {y}\n"


def S_(n):
    return int(round(n * landscape_size()[1] / 600))


def anim_lines(since):
    if since < 0:
        return f"anims {ANIM_SEQ['n']}\n"
    out = [f"anims {ANIM_SEQ['n']}\n"]
    for a in ANIMS:
        if a["id"] > since and time.time() - a["t"] < 25:
            out.append(f"anim {a['id']} {len(a['kindle'])}\n")
            for i, (_png_, x, y, w, h, wave) in enumerate(a["kindle"]):
                out.append(f"f {i} {x} {y} {w} {h} {wave} {a.get('ms', 180) * 1000}\n")
    return "".join(out)


HIST = {}         # version -> portrait image
CUR = {"v": 0, "png": b"", "json": b"{}"}
LOCK = threading.RLock()


def redraw(now=None):
    now = now or now_local()
    with LOCK:
        maybe_reset()
        rows = board_data(now)
        land = render(rows, now)
        try:
            make_anims(LAST["land"], land, rows)
        except Exception:
            log.exception("animation failed")
            ANIM_REQ.clear()
        LAST["land"] = land
        try:
            build_pulses(land)
        except Exception:
            log.exception("pulse failed")
        LAST["rows"] = [(r["key"], r["dir"], GEOM["due"][i]) for i, r in enumerate(rows)]
        rot = CFG.get("rotate", 0)
        img = land.rotate(rot, expand=True) if rot else land
        prev = HIST.get(CUR["v"])
        if prev is None or ImageChops.difference(prev, img).getbbox():
            CUR["v"] += 1
            HIST[CUR["v"]] = img
            for v in [v for v in HIST if v < CUR["v"] - 6]:
                del HIST[v]
            buf = io.BytesIO()
            img.save(buf, "PNG")
            CUR["png"] = buf.getvalue()
        CUR["json"] = json.dumps({
            "version": CUR["v"], "now": now.isoformat(timespec="seconds"), "status": STATUS["text"],
            "rows": [{"line": r["key"], "direction": CFG["lines"][r["key"]]["directions"][r["dir"]]["en"],
                      "departures": [{**x, "eta": x["eta"].isoformat(timespec="seconds"),
                                      "sched": x["sched"].isoformat(timespec="seconds")} for x in r["deps"][:5]]}
                     for r in rows]}, indent=1).encode()


def changed_boxes(a, b, tile=40, pad=4):
    """Rectangles (x, y, w, h) covering the pixels that differ between a and b."""
    diff = ImageChops.difference(a, b)
    W, H = b.size
    cols, rws = math.ceil(W / tile), math.ceil(H / tile)
    hot = {(cx, cy) for cy in range(rws) for cx in range(cols)
           if diff.crop((cx * tile, cy * tile, min(W, (cx + 1) * tile), min(H, (cy + 1) * tile))).getbbox()}
    boxes, seen = [], set()
    for start in hot:  # flood-fill connected changed tiles
        if start in seen:
            continue
        stack, comp = [start], []
        seen.add(start)
        while stack:
            cx, cy = stack.pop()
            comp.append((cx, cy))
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    n = (cx + dx, cy + dy)
                    if n in hot and n not in seen:
                        seen.add(n)
                        stack.append(n)
        x0 = min(c[0] for c in comp) * tile
        y0 = min(c[1] for c in comp) * tile
        x1 = min(W, (max(c[0] for c in comp) + 1) * tile)
        y1 = min(H, (max(c[1] for c in comp) + 1) * tile)
        bb = diff.crop((x0, y0, x1, y1)).getbbox()
        x0, y0, x1, y1 = x0 + bb[0], y0 + bb[1], x0 + bb[2], y0 + bb[3]
        boxes.append([max(0, x0 - pad), max(0, y0 - pad), min(W, x1 + pad), min(H, y1 + pad)])
    merged = True  # merge overlapping rectangles
    while merged:
        merged = False
        for i in range(len(boxes)):
            for j in range(i + 1, len(boxes)):
                a_, b_ = boxes[i], boxes[j]
                if a_[0] <= b_[2] and b_[0] <= a_[2] and a_[1] <= b_[3] and b_[1] <= a_[3]:
                    boxes[i] = [min(a_[0], b_[0]), min(a_[1], b_[1]), max(a_[2], b_[2]), max(a_[3], b_[3])]
                    del boxes[j]
                    merged = True
                    break
            if merged:
                break
    return [(x0, y0, x1 - x0, y1 - y0) for x0, y0, x1, y1 in boxes]


def update_reply(have, anim_since=-1):
    with LOCK:
        v = CUR["v"]
        anims = anim_lines(anim_since) + pulse_lines()
        if have == v:
            return f"same {v}\n" + anims
        old, new = HIST.get(have), HIST.get(v)
        if old is None or new is None:
            return f"full {v}\n" + anims
        boxes = changed_boxes(old, new)
        area = sum(w * h for _x, _y, w, h in boxes)
        if area > 0.6 * new.size[0] * new.size[1] or len(boxes) > 12:
            return f"full {v}\n" + anims
        return f"patch {v}\n" + "".join(f"box {x} {y} {w} {h}\n" for x, y, w, h in boxes) + anims


# ==========================================================================
# Touch
# ==========================================================================
def touch_to_landscape(x, y):
    t = CFG.get("touch", {})
    if t.get("swap_xy"):
        x, y = y, x
    if t.get("flip_x"):
        x = 1 - x
    if t.get("flip_y"):
        y = 1 - y
    LW, LH = landscape_size()
    rot = CFG.get("rotate", 0)
    if rot == 90:      # PIL rotates counter-clockwise
        return (1 - y) * LW, x * LH
    if rot == 270:
        return y * LW, (1 - x) * LH
    return x * LW, y * LH


def handle_touch(q):
    g = q.get("g", [""])[0]
    f = lambda k: float(q.get(k, ["0"])[0])
    LW, LH = landscape_size()
    row_h = (LH - 44 * LH / 600) / len(CFG["rows"])
    if "lx0" in q:  # browser preview sends landscape fractions
        lx0, ly0 = f("lx0") * LW, f("ly0") * LH
        lx1, ly1 = f("lx1") * LW if "lx1" in q else lx0, f("ly1") * LH if "ly1" in q else ly0
    else:
        lx0, ly0 = touch_to_landscape(f("x0"), f("y0"))
        lx1, ly1 = touch_to_landscape(f("x1"), f("y1")) if "x1" in q else (lx0, ly0)
    row = int(ly0 // row_h)
    if not 0 <= row < len(CFG["rows"]):
        return
    now = now_local()
    UI["last_touch"] = time.time()
    if g == "swipe":
        if abs(lx1 - lx0) > abs(ly1 - ly0):
            key = row_line(row, now)
            n = len(CFG["lines"][key]["directions"])
            UI["dir"][key] = (cur_dir(key) + (1 if lx1 > lx0 else -1)) % n
            ANIM_REQ.append(("hslide", row, 1 if lx1 > lx0 else -1))
    elif g == "dtap" and CFG["rows"][row].get("alt"):
        UI["alt"][row] = not UI["alt"].get(row)
        ANIM_REQ.append(("vslide", row))
    elif g == "lpress":
        key = row_line(row, now)
        line = CFG["lines"][key]
        d = line["directions"][cur_dir(key)]
        gid = d.get("transit_stop")
        if gid and TCTX["key"]:
            BOOST[gid] = time.time() + CFG["transit"].get("boost_minutes", 10) * 60
            log.info("Transit boost for %s (%s) until %s", key, gid,
                     datetime.fromtimestamp(BOOST[gid], TZ).strftime("%H:%M"))
            transit_try(gid, now)
            update_status(now)
    log.info("touch %s row %d -> %s", g, row, UI)
    redraw(now)


# ==========================================================================
# Polling
# ==========================================================================
def displayed():
    now = now_local()
    out = []
    for i in range(len(CFG["rows"])):
        key = row_line(i, now)
        line = CFG["lines"][key]
        out.append((key, line, line["directions"][cur_dir(key)]))
    return out


def update_status(now):
    src = "Transit" if any(time.time() - c[0] < CFG["transit"].get("max_age_seconds", 90)
                           for c in TRANSIT_CACHE.values()) else "TFI"
    ok = FEEDS["ok_at"]
    text = src
    if src == "TFI" and ok is None:
        text = "TFI · timetable only"
    elif src == "TFI" and (now - ok).total_seconds() > 300:
        text = f"TFI · stale since {ok:%H:%M}"
    until = max(BOOST.values(), default=0)
    if until > time.time():
        tag = "Transit until " + datetime.fromtimestamp(until, TZ).strftime("%H:%M")
        text = tag if src == "Transit" else text + " · " + tag
    if STATUS.get("errs"):
        text += " · ⚠ " + ", ".join(STATUS["errs"])
    STATUS["text"] = text


HEARTBEAT = {"t": time.time()}


def poll_loop(nta_key, transit_key, budget):
    while True:
        try:
            poll_once(nta_key, transit_key, budget)
        except Exception:
            log.exception("poll loop error - continuing")
            time.sleep(5)


def watchdog():
    """If the poll loop ever stops, exit so systemd restarts the whole server."""
    while True:
        time.sleep(30)
        if time.time() - HEARTBEAT["t"] > 180:
            log.error("poll loop stalled for %ds - exiting for a clean restart", time.time() - HEARTBEAT["t"])
            os._exit(1)


def poll_once(nta_key, transit_key, budget):
    interval = CFG.get("poll_seconds", 30)
    if True:
        t0 = time.monotonic()
        HEARTBEAT["t"] = time.time()
        errs = []
        err = nta_tick(nta_key)
        if err:
            errs.append(err)
        shown = displayed()
        for _k, line, d in shown:
            if (line.get("type") == "luas" and d.get("luas_stop") and d["luas_stop"] != "CHANGE_ME"
                    and time.time() - LUAS_CACHE.get(d["luas_stop"], (0,))[0] >= CFG.get("luas_refresh_seconds", 120)):
                try:
                    luas_fetch(d["luas_stop"])
                except Exception as e:
                    errs.append("Luas")
                    log.warning("Luas fetch failed: %s", e)
        if transit_key:
            gids = sorted({d["transit_stop"] for _k, _l, d in shown if d.get("transit_stop")})
            TCTX["gap"] = budget.interval(len(gids))
            for gid in gids:
                e = transit_try(gid, now_local())
                if e:
                    errs.append(e)
        now = now_local()
        STATUS["errs"] = errs
        update_status(now)
        try:
            redraw(now)
        except Exception:
            log.exception("render failed")
        # Wake for the next redraw, or just after the next NTA slot opens if sooner.
        wait = min(interval - (time.monotonic() - t0), NTA["next_at"] - time.time() + 0.5)
        time.sleep(max(1, wait))


# ==========================================================================
# HTTP
# ==========================================================================
PREVIEW = b"""<!doctype html><meta name=viewport content="width=device-width"><title>Bus board</title>
<body style="margin:0;background:#777;display:grid;place-items:center;min-height:100vh;font-family:sans-serif;color:#fff">
<canvas id=c style="max-height:85vh;max-width:95vw;box-shadow:0 2px 12px #0006;cursor:pointer;touch-action:none;background:#fff"></canvas>
<p style="text-align:center">Drag left/right on a row: other direction &middot; Double-click the bottom row: LUAS/116 &harr; L25
&middot; Hold a bus row: Transit for 10 min &middot; <a style="color:#fff" href="/board.json">board.json</a></p>
<script>
const c=document.getElementById('c'),x=c.getContext('2d');let upto=-1,busy=false;
const load=s=>new Promise(r=>{const i=new Image();i.onload=()=>r(i);i.src=s});
async function full(){if(busy)return;const i=await load('/landscape.png?'+Date.now());if(busy)return;
 if(c.width!==i.width){c.width=i.width;c.height=i.height}x.drawImage(i,0,0)}
const sleep=m=>new Promise(r=>setTimeout(r,m));
async function anims(){const j=await (await fetch('/panim?since='+upto)).json();
 if(upto<0){upto=j.upto;return}upto=j.upto;if(!j.anims.length)return;busy=true;
 for(const fr of j.anims){const imgs=await Promise.all(fr.map(f=>load(f.src)));
  for(let k=0;k<fr.length;k++){const f=fr[k];x.drawImage(imgs[k],f.x*c.width,f.y*c.height,f.w*c.width,f.h*c.height);await sleep(f.ms||180)}}
 busy=false;full()}
let pulses=[],pimgs={},step=0,pms=380,ptimer=null,ppause=0;
async function getPulses(){const j=await (await fetch('/pulses')).json();pulses=j.pulses;ppause=j.pause||0;
 for(const p of pulses)if(!pimgs[p.key])pimgs[p.key]=await Promise.all([...Array(p.n).keys()].map(i=>load(`/pframe?key=${p.key}&i=${i}&land=1`)));
 if(j.ms!==pms||!ptimer){pms=j.ms;clearInterval(ptimer);ptimer=setInterval(tick,pms)}}
function tick(){if(busy||!c.width)return;step++;for(const p of pulses){const fr=pimgs[p.key];if(!fr)continue;
 const k=(step+p.phase)%(p.n+ppause);if(k>=p.n)continue;
 x.drawImage(fr[k],p.x*c.width,p.y*c.height,p.w*c.width,p.h*c.height)}}
full();anims();getPulses();setInterval(full,10000);setInterval(anims,1500);setInterval(getPulses,3000);
const pt=e=>{const q=c.getBoundingClientRect();return[(e.clientX-q.left)/q.width,(e.clientY-q.top)/q.height]};
const touch=u=>fetch(u).then(()=>anims());
let d=null,lp=null,fired=false;
c.addEventListener('pointerdown',e=>{d=pt(e);fired=false;clearTimeout(lp);
 lp=setTimeout(()=>{fired=true;touch(`/touch?g=lpress&lx0=${d[0]}&ly0=${d[1]}`)},700)});
c.addEventListener('pointermove',e=>{if(d){const m=pt(e);if(Math.hypot(m[0]-d[0],m[1]-d[1])>0.02)clearTimeout(lp)}});
c.addEventListener('pointerup',e=>{clearTimeout(lp);if(!d||fired){d=null;return}const u=pt(e);
 if(Math.abs(u[0]-d[0])>0.08)touch(`/touch?g=swipe&lx0=${d[0]}&ly0=${d[1]}&lx1=${u[0]}&ly1=${u[1]}`);d=null});
c.addEventListener('dblclick',e=>{const p=pt(e);touch(`/touch?g=dtap&lx0=${p[0]}&ly0=${p[1]}`)});
</script>"""


class Handler(BaseHTTPRequestHandler):
    def _send(self, body, ctype):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        have = int(q.get("have", ["-1"])[0] or -1)
        if u.path == "/board.png":
            with LOCK:
                img = HIST.get(int(q["v"][0])) if "v" in q else None
                if img is None:
                    self._send(CUR["png"], "image/png")
                    return
            buf = io.BytesIO()
            img.save(buf, "PNG")
            self._send(buf.getvalue(), "image/png")
        elif u.path in ("/offline.png", "/offline.pos"):
            png, pos = offline_banner()
            if u.path == "/offline.png":
                self._send(png, "image/png")
            else:
                self._send(pos.encode(), "text/plain")
        elif u.path == "/landscape.png":  # upright view for browsers
            with LOCK:
                img = HIST.get(CUR["v"])
            rot = CFG.get("rotate", 0)
            if img is not None and rot:
                img = img.rotate(-rot, expand=True)
            buf = io.BytesIO()
            if img is not None:
                img.save(buf, "PNG")
            self._send(buf.getvalue(), "image/png")
        elif u.path == "/update":
            self._send(update_reply(have, int(q.get("anim", ["-1"])[0] or -1)).encode(), "text/plain")
        elif u.path == "/touch":
            handle_touch(q)
            self._send(update_reply(have, int(q.get("anim", ["-1"])[0] or -1)).encode(), "text/plain")
        elif u.path == "/frame":
            aid, i = int(q["id"][0]), int(q["i"][0])
            a = next((a for a in ANIMS if a["id"] == aid), None)
            if a is None or not 0 <= i < len(a["kindle"]):
                self.send_error(410)
                return
            self._send(a["kindle"][i][0], "image/png")
        elif u.path == "/pframe":
            p = PULSES.get(q.get("key", [""])[0])
            i = int(q.get("i", ["0"])[0])
            if p is None or not 0 <= i < len(p["kindle"]):
                self.send_error(410)
                return
            self._send(p["land" if "land" in q else "kindle"][i], "image/png")
        elif u.path == "/pulses":
            with LOCK:
                lst = [{"key": k, "n": len(PULSES[k]["land"]), "phase": PULSES[k]["phase"],
                        "x": PULSES[k]["lbox"][0], "y": PULSES[k]["lbox"][1],
                        "w": PULSES[k]["lbox"][2], "h": PULSES[k]["lbox"][3]} for k in PULSE_NOW]
            self._send(json.dumps({"ms": CFG.get("due_pulse_frame_ms", 380), "pause": pause_steps(),
                                   "pulses": lst}).encode(),
                       "application/json")
        elif u.path == "/panim":  # browser preview animations
            since = int(q.get("since", ["-1"])[0] or -1)
            out = {"upto": ANIM_SEQ["n"], "anims": []}
            if since >= 0:
                for a in list(ANIMS):
                    if a["id"] > since and time.time() - a["t"] < 25:
                        out["anims"].append([{"src": "data:image/png;base64," + base64.b64encode(png).decode(),
                                              "x": x, "y": y, "w": w, "h": h, "ms": a.get("ms", 180)}
                                             for png, x, y, w, h in a["land"]])
            self._send(json.dumps(out).encode(), "application/json")
        elif u.path == "/tile":
            g = lambda k: int(q[k][0])
            with LOCK:
                img = HIST.get(g("v"))
            if img is None:
                self.send_error(410)
                return
            buf = io.BytesIO()
            img.crop((g("x"), g("y"), g("x") + g("w"), g("y") + g("h"))).save(buf, "PNG")
            self._send(buf.getvalue(), "image/png")
        elif u.path == "/board.json":
            self._send(CUR["json"], "application/json")
        elif u.path == "/":
            self._send(PREVIEW, "text/html")
        else:
            self.send_error(404)

    def log_message(self, *a):
        pass


def load(config_path=None, static_path=None):
    global CFG, STATIC
    CFG = json.load(open(config_path or os.path.join(HERE, "config.json")))
    STATIC = Static(static_path or os.path.join(HERE, "static.json"))


def cmd_transit_stops(lat, lon):
    key = os.environ.get("TRANSIT_API_KEY")
    if not key:
        sys.exit("Set TRANSIT_API_KEY")
    data = transit_get("nearby_stops", {"lat": lat, "lon": lon, "max_distance": 400}, key)
    for s in data.get("stops", []):
        print(f"{s.get('global_stop_id', '?'):30} {str(s.get('stop_code', '')):8} {s.get('stop_name', '')}  ({s.get('distance', '?')} m)")


def cmd_transit_setup():
    """Find the Transit global_stop_id for each bus stop number in config.json and
    write it in. Uses one Transit call per distinct stop number."""
    key = os.environ.get("TRANSIT_API_KEY")
    if not key:
        sys.exit("Set TRANSIT_API_KEY")
    path = os.path.join(HERE, "config.json")
    cfg = json.load(open(path))
    st = json.load(open(os.path.join(HERE, "static.json")))
    found = {}
    codes = sorted({str(c) for l in cfg["lines"].values() if l.get("type") != "luas"
                    for d in l["directions"] for c in d.get("stops", [])[:1]})
    for code in codes:
        ids = st["code_to_ids"].get(code, [])
        if not ids or ids[0] not in st["stops"]:
            print(f"{code}: not in static.json - skipped")
            continue
        sid = ids[0]
        lat, lon = st["stops"][sid][0], st["stops"][sid][1]
        stops = transit_get("nearby_stops", {"lat": lat, "lon": lon, "max_distance": 150}, key).get("stops", [])
        best = None
        for s in stops:
            if str(s.get("stop_code", "")).strip() == code or str(s.get("rt_stop_id", "")) == sid:
                best = s
                break
        if best is None:
            print(f"{code}: no exact stop-number match - not filled in. Pick the right one from the list"
                  f" below and set it as \"transit_stop\" by hand (the opposite side of the road is a different stop).")
        if best:
            found[code] = best["global_stop_id"]
            print(f"{code}: {best['global_stop_id']}  {best.get('stop_name', '')} ({best.get('distance', '?')} m)")
        for s in stops:
            print(f"      nearby: {s.get('global_stop_id', '?'):28} {str(s.get('stop_code', '')):8} {s.get('stop_name', '')}")
    if not found:
        sys.exit("Nothing found - config.json not changed")
    for l in cfg["lines"].values():
        if l.get("type") == "luas":
            continue
        for d in l["directions"]:
            c = str((d.get("stops") or [""])[0])
            if c in found:
                d["transit_stop"] = found[c]
    os.replace(path, path + ".bak")
    json.dump(cfg, open(path, "w"), ensure_ascii=False, indent=2)
    print(f"Updated config.json (old copy saved as config.json.bak). Transit API version: {TRANSIT['version']}")


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if len(sys.argv) >= 2 and sys.argv[1] == "transit-stops":
        cmd_transit_stops(sys.argv[2], sys.argv[3])
        return
    if len(sys.argv) >= 2 and sys.argv[1] == "transit-setup":
        cmd_transit_setup()
        return
    load()
    nta_key = os.environ.get("NTA_API_KEY")
    if not nta_key:
        sys.exit("Set NTA_API_KEY (from developer.nationaltransport.ie)")
    transit_key = os.environ.get("TRANSIT_API_KEY")
    budget = TransitBudget(CFG["transit"], os.path.join(HERE, "transit_usage.json"))
    TCTX["key"], TCTX["budget"] = transit_key, budget
    if not transit_key:
        log.info("No TRANSIT_API_KEY - using TFI only")
    built = datetime.fromisoformat(STATIC.built)
    if datetime.now() - built > timedelta(days=10):
        log.warning("static.json is %d days old - rerun build_static.py", (datetime.now() - built).days)
    STATUS["text"] = "Starting…"
    redraw()
    threading.Thread(target=poll_loop, args=(nta_key, transit_key, budget), daemon=True).start()
    threading.Thread(target=watchdog, daemon=True).start()
    port = CFG.get("port", 8080)
    log.info("Serving on http://0.0.0.0:%d/", port)
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()


if __name__ == "__main__":
    main()

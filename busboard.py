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
import shutil
import subprocess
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
from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageOps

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
        transfers_raw = d.get("transfers", [])
        self.transfers = {}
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
        for t in transfers_raw:
            to_calls = [] if t.get("to_luas") else [
                (tid, i) for tid, i in by_stop.get(t["to_stop"], [])
                if self.trips[tid]["r"].upper() == t["to_route"].upper()]
            self.transfers[(t["line"], t["direction"])] = dict(t, to_calls=to_calls)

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
        FEEDS["tu_at"] = FEEDS["ok_at"]
        NTA["have_tu"] = True
    else:
        vehicles = {}
        for e in f.entity:
            if e.HasField("vehicle") and e.vehicle.HasField("position"):
                v = e.vehicle
                vehicles[v.trip.trip_id] = (v.position.latitude, v.position.longitude, v.timestamp)
        FEEDS["vehicles"] = vehicles
        FEEDS["veh_at"] = now_local()
        NTA["have_veh"] = True


def nta_tick(api_keys):
    """One NTA call per tick, at most once per key per `nta_min_gap_seconds`.
    Keys are used in turn, so N keys give N calls a minute. Arrivals (tu) and
    bus positions (veh) take turns. A 429 only pauses the key that got it."""
    if isinstance(api_keys, str):
        api_keys = [api_keys]
    gap = max(60, CFG.get("nta_min_gap_seconds", 61))
    slots = NTA.setdefault("key_next", [0.0] * len(api_keys))
    if len(slots) != len(api_keys):
        slots[:] = [0.0] * len(api_keys)
    ready = [i for i, t in enumerate(slots) if time.time() >= t]
    # also keep calls evenly spaced across keys
    if not ready or time.time() < NTA["next_at"]:
        return None
    i = min(ready, key=lambda k: slots[k])
    kind = NTA["turn"] if NTA["have_tu"] else "tu"
    try:
        fetch_tfi_one(kind, api_keys[i])
        NTA["turn"] = "veh" if kind == "tu" else "tu"
        slots[i] = time.time() + gap
        NTA["next_at"] = time.time() + gap / len(api_keys)
        return None
    except urllib.error.HTTPError as e:
        wait = gap
        if e.code == 429:
            try:
                wait = max(gap, int(e.headers.get("Retry-After", 0)))
            except ValueError:
                pass
            wait = max(wait, CFG.get("nta_backoff_seconds", 85))
        slots[i] = time.time() + wait
        NTA["next_at"] = time.time() + gap / len(api_keys)
        log.warning("NTA %s fetch with key %d failed: HTTP %s - that key waits %ds", kind, i + 1, e.code, wait)
        return f"TFI {e.code}"
    except Exception as e:
        slots[i] = time.time() + gap
        NTA["next_at"] = time.time() + gap / len(api_keys)
        log.warning("NTA %s fetch with key %d failed: %s", kind, i + 1, e)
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
    for day in (now.date() - timedelta(days=1), now.date(), now.date() + timedelta(days=1)):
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
                        "stops": away, "age": age, "approx": False, "src": "tfi", "tid": tid, "day": ds})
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


def transit_due(gid, now, gap=None):
    """Fetch this stop from Transit now? Same spacing and monthly cap either way;
    a long-press boost only lifts the time-of-day window."""
    if not TCTX["key"]:
        return False
    last = TRANSIT_CACHE.get(gid, (0,))[0]
    boosted = BOOST.get(gid, 0) > time.time()
    return time.time() - last >= (TCTX["gap"] if gap is None else gap) and \
        TCTX["budget"].allow(now, ignore_hours=boosted)


def transit_try(gid, now, gap=None):
    if not transit_due(gid, now, gap):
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
                if eta < now - timedelta(seconds=30) or eta > now + timedelta(minutes=CFG.get("lookahead_minutes", 99)):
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
    if time.time() - fetched > CFG.get("luas_refresh_seconds", 61) + 120:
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


def shown_dirs(key):
    """Directions of a line that can be shown ("hide_directions": [1] hides the 2nd one)."""
    line = CFG["lines"][key]
    hide = set(line.get("hide_directions", []))
    return [i for i in range(len(line["directions"])) if i not in hide] or [0]


def cur_dir(key):
    line = CFG["lines"][key]
    di = UI["dir"].get(key, line.get("default", 0)) % len(line["directions"])
    ok = shown_dirs(key)
    return di if di in ok else ok[0]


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
                    x["tid"], x["day"] = tfi[best[1]].get("tid"), tfi[best[1]].get("day")
            # Transit often lists only the next bus or two: add TFI's later ones
            last = max((x["sched"] for x in tr), default=None)
            extra = [y for j, y in enumerate(tfi) if j not in used and (last is None or y["sched"] > last + timedelta(seconds=150))]
            deps = tr + extra
        else:
            deps = tfi
    deps.sort(key=lambda x: x["eta"])
    return deps


def transfer_result(key, di, now):
    """Can I catch the connecting bus? Returns None if no transfer is set up for this
    row, else {"ok", "wait", "live", "why"}."""
    t = STATIC.transfers.get((key, di))
    if not t:
        return None
    max_wait = CFG.get("transfer_max_wait_minutes", 10) * 60
    first = next((x for x in departures(key, di, now) if not x["cancelled"] and x.get("tid")), None) \
        or next((x for x in sorted(tfi_departures(key, di, now), key=lambda x: x["eta"])
                 if not x["cancelled"]), None)
    if not first:
        return {"ok": False, "why": "no bus"}
    trip = STATIC.trips[first["tid"]]
    sl = trip["st"]
    try:
        ti = next(i for i, x in enumerate(sl) if x[0] == t["from_stop"])
    except StopIteration:
        return {"ok": False, "why": "bus doesn't stop there"}
    day = datetime.strptime(first["day"], "%Y%m%d").date()
    dstart = service_day_start(day)
    sched_a = dstart + timedelta(seconds=sl[ti][2])
    tu = FEEDS["updates"].get(first["tid"])
    arr_a = realtime_eta(tu, trip, ti, sched_a, dstart)[0] if tu is not None else sched_a
    if first.get("src") == "transit" and first["live"]:   # Transit's delay at my stop
        arr_a = sched_a + (first["eta"] - first["sched"])
    if t.get("to_luas"):
        return luas_connection(t, arr_a, key, max_wait)
    best = None
    CANCELED = rt.TripDescriptor.CANCELED
    for d in (now.date() - timedelta(days=1), now.date()):
        ds_ = service_day_start(d)
        for tid, bi in t["to_calls"]:
            tr = STATIC.trips[tid]
            if not STATIC.runs_on(tr["s"], d):
                continue
            sched_b = ds_ + timedelta(seconds=tr["st"][bi][2])
            if not (arr_a - timedelta(minutes=45) <= sched_b <= arr_a + timedelta(seconds=max_wait) + timedelta(minutes=45)):
                continue
            u = FEEDS["updates"].get(tid)
            if u is not None and u.trip.start_date and u.trip.start_date != d.strftime("%Y%m%d"):
                u = None
            if u is not None and u.trip.schedule_relationship == CANCELED:
                continue
            eta_b, skipped = realtime_eta(u, tr, bi, sched_b, ds_) if u is not None else (sched_b, False)
            if skipped:
                continue
            wait = (eta_b - arr_a).total_seconds()
            if 0 <= wait <= max_wait and (best is None or wait < best[0]):
                best = (wait, u is not None)
    label = t.get("label") or t["to_route"]
    if best is None:
        return {"ok": False, "why": "no connection within %d min" % (max_wait // 60),
                "arrive": arr_a.strftime("%H:%M"), "label": label, "arr_dt": arr_a}
    return {"ok": True, "wait": int(best[0] // 60), "live": best[1], "arrive": arr_a.strftime("%H:%M"),
            "label": label, "arr_dt": arr_a}


def eta_result(key, di, now):
    """When will the next bus on this row reach the configured stop?"""
    e = next((e for e in CFG.get("etas", []) if e["line"] == key and e.get("direction", 0) == di), None)
    if e is None:
        return None
    ids = set(STATIC.code_to_ids.get(str(e["stop"]), []))
    mine = {sid for c in CFG["lines"][key]["directions"][di].get("stops", [])
            for sid in STATIC.code_to_ids.get(str(c), [])}
    deps = [x for x in departures(key, di, now) if not x["cancelled"] and x.get("tid")] or \
        [x for x in sorted(tfi_departures(key, di, now), key=lambda x: x["eta"]) if not x["cancelled"]]
    for x in deps:
        trip = STATIC.trips[x["tid"]]
        sl = trip["st"]
        here = next((i for i, s_ in enumerate(sl) if s_[0] in mine), None)
        ti = next((i for i, s_ in enumerate(sl) if s_[0] in ids and (here is None or i > here)), None)
        if ti is None:
            return {"ok": False, "why": "bus doesn't stop at %s" % e["stop"]}
        dstart = service_day_start(datetime.strptime(x["day"], "%Y%m%d").date())
        sched = dstart + timedelta(seconds=sl[ti][2])
        tu = FEEDS["updates"].get(x["tid"])
        eta, skipped = realtime_eta(tu, trip, ti, sched, dstart) if tu is not None else (sched, False)
        if skipped:
            return {"ok": False, "why": "stop skipped"}
        live = tu is not None
        if x.get("src") == "transit" and x["live"]:      # carry Transit's delay at my stop forward
            eta = sched + (x["eta"] - x["sched"])
            live = True
        name = STATIC.stops.get(sl[ti][0], [0, 0, str(e["stop"])])[2]
        return {"ok": True, "eta": eta, "live": live, "src": x.get("src", "tfi"), "name": e.get("name") or name,
                "mins": max(0, int((eta - now).total_seconds() // 60))}
    return {"ok": False, "why": "no bus"}


def luas_connection(t, arr_a, via, max_wait):
    """Bus arrives at the Luas stop at arr_a: first tram 0..max_wait later (Luas row's direction)."""
    lk = next((k for k, l in CFG["lines"].items() if l.get("type") == "luas"), None)
    if lk is None:
        return {"ok": False, "why": "no Luas line configured"}
    ld = CFG["lines"][lk]["directions"][cur_dir(lk)]
    stop = ld.get("luas_stop")
    if stop and time.time() - LUAS_CACHE.get(stop, (0,))[0] > 60:
        try:
            luas_fetch(stop)
        except Exception as e:
            log.warning("Luas fetch for transfer failed: %s", e)
    trams = luas_departures(CFG["lines"][lk], ld, now_local()) or []
    walk = timedelta(minutes=t.get("walk_minutes", 0))
    waits = [(x["eta"] - (arr_a + walk)).total_seconds() for x in trams]
    ok = [w for w in waits if 0 <= w <= max_wait]
    res = {"label": t.get("label") or via, "arrive": arr_a.strftime("%H:%M"), "arr_dt": arr_a, "live": True}
    if not ok:
        return dict(res, ok=False, why="no tram within %d min" % (max_wait // 60))
    return dict(res, ok=True, wait=int(min(ok) // 60))


def luas_transfer_best(now):
    """Double-tap on the Luas row: whichever 47/11-type bus with a Luas transfer arrives first."""
    best, any_luas = None, False
    for (key, di), t in STATIC.transfers.items():
        if not t.get("to_luas"):
            continue
        any_luas = True
        r = transfer_result(key, di, now)
        if r and r.get("arr_dt") and (best is None or r["arr_dt"] < best["arr_dt"]):
            best = dict(r, label=key)
    if best is None and any_luas:
        return {"ok": False, "why": "no bus to the Luas"}      # -> X pulse
    return best


def line_active(key, now):
    line = CFG["lines"][key]
    hours = line.get("active_hours")                 # e.g. ["05:00-12:00"]: only in the morning
    if hours:
        t = now.hour * 60 + now.minute
        inside = False
        for h in hours:
            a, z = (_hm(x) for x in h.split("-"))
            inside |= (a <= t < z) if a < z else (t >= a or t < z)
        if not inside:
            return False
    win = line.get("active_within_minutes")
    if not win:
        return True
    limit = now + timedelta(minutes=win)
    return any(not x["cancelled"] and x["eta"] <= limit
               for di in shown_dirs(key) for x in departures(key, di, now))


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
_FONTS = {}


def font_light(size):
    """Light weight (fonts/Lexend-Light.ttf, or config "font_light"); regular if missing."""
    k = ("light", size)
    if k not in _FONTS:
        name = (CFG or {}).get("font_light", "Lexend-Light.ttf")
        p = name if os.path.isabs(name) else os.path.join(HERE, "fonts", name)
        _FONTS[k] = ImageFont.truetype(p, size) if os.path.exists(p) else font(size)
    return _FONTS[k]

# ---------------------------------------------------------------------------
# Kindle battery (reported by the Kindle with every check-in: &bat=NN&chg=0/1)
# ---------------------------------------------------------------------------
BATTERY = {"pct": None, "chg": False, "t": 0, "logged": 0, "logged_pct": None}
BATTERY_LOG = os.path.join(HERE, "battery.csv")


def record_battery(q):
    try:
        pct = max(0, min(100, int(float(q["bat"][0]))))
    except (KeyError, ValueError, IndexError):
        return
    chg = q.get("chg", ["0"])[0] in ("1", "true", "yes")
    BATTERY.update(pct=pct, chg=chg, t=time.time())
    # log every 5 min, or straight away when the level or charging state changes
    if time.time() - BATTERY["logged"] >= 300 or BATTERY["logged_pct"] != (pct, chg):
        BATTERY.update(logged=time.time(), logged_pct=(pct, chg))
        try:
            new = not os.path.exists(BATTERY_LOG)
            with open(BATTERY_LOG, "a") as f:
                if new:
                    f.write("time,percent,charging\n")
                f.write(f"{datetime.now(TZ).strftime('%Y-%m-%d %H:%M')},{pct},{int(chg)}\n")
            if os.path.getsize(BATTERY_LOG) > 2_000_000:          # keep ~6 months at most
                with open(BATTERY_LOG) as f:
                    lines = f.readlines()
                with open(BATTERY_LOG, "w") as f:
                    f.writelines(lines[:1] + lines[len(lines) // 2:])
        except OSError:
            log.exception("battery log")


def battery_fresh():
    return BATTERY["pct"] is not None and time.time() - BATTERY["t"] < 900


def battery_page():
    """Simple page: current level + a chart of the last 7 days."""
    pts = []
    try:
        with open(BATTERY_LOG) as f:
            next(f, None)
            for line in f:
                t, pc, ch = line.strip().split(",")
                pts.append((datetime.strptime(t, "%Y-%m-%d %H:%M").replace(tzinfo=TZ), int(pc), ch == "1"))
    except (OSError, ValueError):
        pass
    now = datetime.now(TZ)
    start = now - timedelta(days=7)
    pts = [p for p in pts if p[0] >= start]
    W, H = 900, 300
    X = lambda t: 40 + (t - start).total_seconds() / (7 * 86400) * (W - 50)
    Y = lambda v: 10 + (100 - v) / 100 * (H - 40)
    poly = " ".join(f"{X(t):.1f},{Y(v):.1f}" for t, v, _ in pts)
    chg = "".join(f'<rect x="{X(t):.1f}" y="10" width="4" height="{H - 40}" fill="#cde8cd"/>' for t, v, c in pts if c)
    grid = "".join(f'<line x1="40" x2="{W - 10}" y1="{Y(v)}" y2="{Y(v)}" stroke="#ddd"/>'
                   f'<text x="4" y="{Y(v) + 4}" font-size="12">{v}%</text>' for v in (0, 25, 50, 75, 100))
    days = "".join(f'<text x="{X(start + timedelta(days=d)):.0f}" y="{H - 8}" font-size="12">'
                   f'{(start + timedelta(days=d)).strftime("%a")}</text>' for d in range(1, 8))
    rate = ""
    drain = [p for p in pts if p[0] >= now - timedelta(hours=24)]
    if len(drain) > 1 and not any(c for _, _, c in drain) and drain[0][1] > drain[-1][1]:
        hrs = (drain[-1][0] - drain[0][0]).total_seconds() / 3600
        per_h = (drain[0][1] - drain[-1][1]) / hrs if hrs else 0
        if per_h > 0:
            rate = f"<p>Using about {per_h:.1f}% per hour - roughly {drain[-1][1] / per_h:.0f} h left.</p>"
    if battery_fresh():
        cur = f"{100 if BATTERY['pct'] >= 99 else BATTERY['pct']}%" + (" (charging)" if BATTERY["chg"] else "")
        seen = datetime.fromtimestamp(BATTERY["t"], TZ).strftime("%H:%M")
    else:
        cur, seen = "unknown", (datetime.fromtimestamp(BATTERY["t"], TZ).strftime("%d %b %H:%M") if BATTERY["t"] else "never")
    return f"""<!doctype html><meta name=viewport content="width=device-width,initial-scale=1">
<title>Kindle battery</title><body style="font-family:sans-serif;max-width:940px;margin:20px auto;padding:0 10px">
<h2>Kindle battery: {cur}</h2><p>Last report {seen}. Green = charging. <a href="/battery.csv">CSV</a> &middot; <a href="/">board</a></p>{rate}
<svg viewBox="0 0 {W} {H}" style="width:100%;border:1px solid #ccc">{grid}{chg}{days}
<polyline points="{poly}" fill="none" stroke="#000" stroke-width="2"/></svg>""".encode()


def draw_battery(dr, x_right, cy, s):
    """Battery icon + percent, right-aligned at x_right. Returns the left edge."""
    pct, chg = BATTERY["pct"], BATTERY["chg"]
    pct = 100 if pct >= 99 else pct                    # a full Kindle hovers at 99%: call it 100
    fnt = font(s(20), True)
    txt = f"{pct}%"
    tw = dr.textlength(txt, font=fnt)
    dr.text((x_right, cy), txt, font=fnt, fill=0, anchor="rm")
    bw_, bh = s(34), s(17)
    x1 = x_right - tw - s(8)
    x0 = x1 - bw_
    y0, y1 = cy - bh // 2, cy + bh // 2
    dr.rectangle((x0, y0, x1, y1), outline=0, width=s(2))
    dr.rectangle((x1, cy - s(4), x1 + s(3), cy + s(4)), fill=0)                 # terminal
    inner = int((bw_ - s(6)) * pct / 100)
    if inner > 0:
        dr.rectangle((x0 + s(3), y0 + s(3), x0 + s(3) + inner, y1 - s(3)), fill=0)
    if chg:                                                    # lightning bolt left of the battery
        bx1, h = x0 - s(6), s(24)
        bx0, top = bx1 - s(14), cy - s(12)
        pts = [(0.62, 0), (0.0, 0.58), (0.45, 0.58), (0.30, 1.0), (1.0, 0.40), (0.55, 0.40)]
        dr.polygon([(bx0 + px * (bx1 - bx0), top + py * h) for px, py in pts], fill=0)
        return bx0
    return x0


def font(size, bold=False):
    """Font files come from config "font_regular" / "font_bold" (a file in fonts/ next to
    this script, or a full path). Default Lexend (shipped in fonts/); DejaVu Sans if missing."""
    want = (CFG or {}).get("font_bold" if bold else "font_regular",
                           "Lexend-Bold.ttf" if bold else "Lexend-Regular.ttf")
    default = "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"
    k = (want, bold, size)
    if k in _FONTS:
        return _FONTS[k]
    f = None
    for name in ([want] if want else []) + [default]:
        for d in ("", os.path.join(HERE, "fonts"), HERE, "/usr/share/fonts/truetype/dejavu"):
            p = os.path.join(d, name) if d else name
            if os.path.isabs(p) and os.path.exists(p):
                f = ImageFont.truetype(p, size)
                break
        if f:
            break
    _FONTS[k] = f or ImageFont.load_default(size)
    return _FONTS[k]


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


DEFAULT_TEXT = {"nodata": {"en": "No data", "ga": "Gan sonraí"}, "charge": {"en": "Charge me", "ga": "Luchtaigh mé"}, "wait": {"en": "wait", "ga": "fan"},
                "eta": {"en": "arrives", "ga": "sroicheann"}}


def T(key, lang):
    return CFG["text"].get(key, DEFAULT_TEXT.get(key, {})).get(lang, key)


def fmt_age(a):
    return f"{a}s" if a < 60 else f"{a // 60}m"


LANG = {"shown": "en", "hold_until": 0}


def cur_lang(now=None):
    """Irish on odd minutes, English on even - but a touch keeps whatever is on screen,
    so a transfer/arrival box never comes up in a different language from the board."""
    if LANG["hold_until"] > time.time():
        return LANG["shown"]
    now = now or now_local()
    return "ga" if now.minute % 2 else "en"


_FOOTER_LOGO = {}


def footer_logo(h, which="tfi"):
    """tfi_logo.png / transit_logo.png next to this script (or config "footer_logo" /
    "footer_transit_logo") scaled to the footer height; None if the file is missing
    (then the footer uses the word instead)."""
    if (h, which) not in _FOOTER_LOGO:
        path = CFG.get("footer_logo", os.path.join(HERE, "tfi_logo.png")) if which == "tfi" else \
            CFG.get("footer_transit_logo", os.path.join(HERE, "transit_logo.png"))
        try:
            im = Image.open(path)
            if im.mode in ("RGBA", "LA", "P"):
                im = im.convert("RGBA")
                bg = Image.new("RGBA", im.size, (255, 255, 255, 255))
                bg.alpha_composite(im)
                im = bg
            im = im.convert("L")
            k = h / im.height
            _FOOTER_LOGO[(h, which)] = im.resize((max(1, round(im.width * k)), h), Image.LANCZOS)
        except (OSError, ValueError):
            _FOOTER_LOGO[(h, which)] = None
    return _FOOTER_LOGO[(h, which)]


def render(rows, now):
    LW, LH = landscape_size()
    s = LH / 600
    S = lambda n: int(round(n * s))
    lang = cur_lang(now)
    LANG["shown"] = lang
    img = Image.new("L", (LW, LH), 255)
    dr = ImageDraw.Draw(img)
    footer = S(44)
    row_h = (LH - footer) / len(rows)
    c1, c2, c3 = S(16), S(330), S(585)
    GEOM["rows"] = [(int(i * row_h), int((i + 1) * row_h)) for i in range(len(rows))]
    GEOM["col2"] = (c2 - S(8), c3 - S(24))
    GEOM["col3"] = (c3 - S(8), LW - S(12))
    GEOM["due"] = [False] * len(rows)
    GEOM["soon"] = [False] * len(rows)
    GEOM["near"] = [False] * len(rows)
    GEOM["col2r"] = [GEOM["col2"]] * len(rows)

    for i, row in enumerate(rows):
        y = int(i * row_h)
        base = int(y + row_h / 2 + S(30))
        line = CFG["lines"][row["key"]]
        d = line["directions"][row["dir"]]
        deps = row["deps"]
        first = deps[0] if deps else None
        nxt = deps[1] if len(deps) > 1 else None
        # no stops-away to show -> minutes get the stops column too (easier to read)
        wide = not (first and first["stops"] is not None and not first["cancelled"])
        for cx in ((c2 - S(16),) if wide else (c2 - S(16), c3 - S(16))):  # column dividers
            dr.line((cx, int(y + S(24)), cx, int(y + row_h - S(24))), fill=150, width=S(2))
        if wide:
            GEOM["col2r"][i] = (c2 - S(8), LW - S(12))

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
        if is_luas:                                   # (N) towards Parnell/Broombridge, (S) towards Brides Glen/Sandyford
            tag = d.get("tag", {"Inbound": "N", "Outbound": "S"}.get(d.get("luas_dir", ""), ""))
            if tag:
                name = f"{name} ({tag})"
        name_w = c2 - c1 - S(28)
        fname = fit_font(dr, name, name_w, S(28), bold=False, min_size=S(18))
        dr.text((c1, nbase + S(40)), ellipsize(dr, name, fname, name_w), font=fname, fill=0, anchor="ls")
        if first and not first["live"] and not first["cancelled"]:  # ? over the number
            r = S(19)
            cx, cy = nb[2] + S(12), nb[1] - S(6)
            dr.ellipse((cx - r, cy - r, cx + r, cy + r), fill=0, outline=255, width=S(3))
            dr.text((cx, cy + S(1)), "?", font=font(S(28), True), fill=255, anchor="mm")

        # --- column 2: minutes ^ next planned (centred) -------------------
        col2 = (c2, LW - S(16)) if wide else (c2, c3 - S(16))
        col3 = (c3, LW - S(16))
        mid = lambda col, w: (col[0] + col[1]) / 2 - w / 2
        fu, fsup = font(S(32)), font(S(42), True)           # "min" label (was 26), next-bus minutes (was 34)
        fsu = font(S(26))                                    # "stops" label stays as it was
        if not first:
            msg = T("nodata", lang) if (row["key"], row["dir"]) in NODATA else T("none", lang)
            if msg == T("none", lang):                     # "No service" only: light diagonal stripes behind
                bx0, by0, bx1, by1 = int(col2[0]), int(y + S(18)), int(col2[1]), int(y + row_h - S(18))
                hatch = Image.new("L", (bx1 - bx0, by1 - by0), 255)
                hd = ImageDraw.Draw(hatch)
                step, hh = S(28), by1 - by0                 # gap between stripes (was 18)
                for x in range(-hh, bx1 - bx0 + hh, step):
                    hd.line((x, hh, x + hh, 0), fill=204, width=S(5))   # 20% black
                img.paste(hatch, (bx0, by0))
            size = S(50)                                   # light weight, centred
            f = font_light(size)
            while size > S(20) and dr.textlength(msg, font=f) > col2[1] - col2[0] - S(24):
                size -= 2
                f = font_light(size)
            dr.text(((col2[0] + col2[1]) / 2, y + row_h / 2), msg, font=f, fill=0, anchor="mm",
                    stroke_width=S(6), stroke_fill=255)    # white edge keeps it clear of the stripes
            dr.text(((col2[0] + col2[1]) / 2, y + row_h / 2), msg, font=f, fill=0, anchor="mm")
        else:
            mins = max(0, int((first["eta"] - now).total_seconds() // 60))
            due = not first["cancelled"] and (mins == 0 or (first["stops"] == 0 and not first["approx"]))
            GEOM["due"][i] = due
            GEOM["soon"][i] = not first["cancelled"] and (due or mins < CFG.get("invert_under_minutes", 3))
            GEOM["near"][i] = (not first["cancelled"] and first["stops"] is not None
                               and first["stops"] < CFG.get("pulse_under_stops", 3))
            sup = None
            if nxt:
                nm = max(0, int((nxt["eta"] - now).total_seconds() // 60))
                sup = nxt["eta"].strftime("%H:%M") if nm >= 100 else str(nm)
            far = mins >= 100                       # show a clock time, not "300 min"
            big = T("due", lang) if due else (first["eta"].strftime("%H:%M") if far else str(mins))
            unit = "" if due or far else T("min", lang)
            fq = font(S(18), True)
            if wide:                                 # no stops column: everything bigger
                fu, fsup = font(S(40)), font(S(52), True)
            sup_q = bool(nxt and not nxt["live"] and not nxt["cancelled"])
            if sup and len(sup) > 3:                 # next bus shown as a clock time: smaller
                fsup = font(S(38 if wide else 30), True)
            side = max(dr.textlength(unit, font=fu) + (S(30) if first.get("go") and unit else 0) if unit else 0,
                       (dr.textlength(sup, font=fsup) + (S(4) + dr.textlength("?", font=fq) if sup_q else 0)) if sup else 0)
            room = col2[1] - col2[0] - S(10) - (side + S(6) if side else 0)
            fb = fit_font(dr, big, min(room, col2[1] - col2[0] - S(90)) if not far else room,
                          (S(130) if due else (S(84) if far else S(140))) if wide else
                          (S(100) if due else (S(64) if far else S(104))))
            bw = dr.textlength(big, font=fb)
            if wide:                                 # centre the big text's actual height in the row
                top = dr.textbbox((0, 0), big, font=fb, anchor="ls")[1]
                base = int(y + row_h / 2 - top / 2)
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
            side = max(dr.textlength(unit, font=fsu) + (S(30) if first.get("go") else 0), dr.textlength(age, font=fa))
            x = mid(col3, dr.textlength(txt, font=f) + S(6) + side)
            dr.text((x, base), txt, font=f, fill=0, anchor="ls")
            bb = dr.textbbox((x, base), txt, font=f, anchor="ls")
            dr.text((bb[2] + S(6), base), unit, font=fsu, fill=0, anchor="ls")
            if first.get("go"):
                bolt(dr, bb[2] + S(10) + dr.textlength(unit, font=fsu), base, S(26))
            if age:
                dr.text((bb[2] + S(6), bb[1]), age, font=fa, fill=0, anchor="lt")

        if i < len(rows) - 1:
            dr.line((S(12), int(y + row_h), LW - S(12), int(y + row_h)), fill=170, width=S(2))

    # --- footer -----------------------------------------------------------
    fy = LH - footer
    dr.line((0, fy, LW, fy), fill=0, width=S(2))
    fc = font(S(26), True)
    clock = now.strftime("%H:%M")
    cy = fy + footer // 2
    right = LW - S(16)
    if battery_fresh():                                   # battery in the right corner
        right = draw_battery(dr, right, cy, S) - S(22)
    dr.text((right, cy), clock, font=fc, fill=0, anchor="rm")
    limit = right - dr.textlength(clock, font=fc)
    if battery_fresh() and BATTERY["pct"] <= CFG.get("battery_warn_percent", 20) and not BATTERY["chg"]:
        cm = T("charge", "ga" if now.minute % 2 else "en")
        fcm = font(S(20), True)
        dr.text((right - dr.textlength(clock, font=fc) - S(18), cy), cm, font=fcm, fill=0, anchor="rm")
        limit = right - dr.textlength(clock, font=fc) - S(18) - dr.textlength(cm, font=fcm)

    ff = font(S(22))
    text = STATUS.get("text", "")
    tx = S(16)
    if text.startswith("TFI"):                 # never the word "TFI": the logo, or nothing
        text = text[3:].lstrip(" ·")
        problem = "stale" in text or "timetable only" in text or "!" in text
        logo = None if problem else footer_logo(footer - S(14))
        if logo is not None:                   # live TFI (incl. "Transit until" after a long press)
            img.paste(logo, (S(16), fy + (footer - logo.height) // 2 + 1))
            tx = S(16) + logo.width + S(12)
        elif not problem and not text:
            text = "TFI"                       # no logo file on the server
    # the word "Transit" is drawn as the (mono) Transit logo
    tlogo = footer_logo(footer - S(14), "transit")
    parts = text.split("Transit") if tlogo is not None else [text]
    for i, part in enumerate(parts):
        if i and tx + tlogo.width < limit - S(24):
            img.paste(tlogo, (tx, fy + (footer - tlogo.height) // 2 + 1))
            tx += tlogo.width + S(10)
        part = part.strip(" ·")
        room = limit - S(24) - tx                  # stop short of the clock / "Charge me"
        if part and room > S(30):
            part = ellipsize(dr, part, ff, room)
            dr.text((tx, fy + footer // 2), part, font=ff, fill=0, anchor="lm")
            tx += dr.textlength(part, font=ff) + S(10)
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
ROW_BUSY = {}                          # row -> epoch until its current animation is done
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


def invert(img):
    return ImageOps.invert(img.convert("L"))


def fade(img, a):
    """Lighten dark pixels toward white: a=0 unchanged, a=1 white."""
    return img.point(lambda p: int(255 - (255 - p) * (1 - a)))


def add_anim(box, frames, final, ms=180, wave="DU", final_wave="AUTO"):
    """box in landscape px; frames = images, or (image, wave, ms) for per-frame control;
    final = clean last frame."""
    x0, y0, x1, y1 = box
    rot = CFG.get("rotate", 0)
    LW, LH = landscape_size()
    px, py, pw, ph = land_to_portrait_box(x0, y0, x1, y1)
    kindle, land = [], []
    items = [f if isinstance(f, tuple) else (f, wave, ms) for f in frames] + [(final, final_wave, 0)]
    for img, wv, fms in items:
        b1 = io.BytesIO()
        (img.rotate(rot, expand=True) if rot else img).save(b1, "PNG")
        kindle.append((b1.getvalue(), px, py, pw, ph, wv, fms))
        land.append((_png(img), x0 / LW, y0 / LH, (x1 - x0) / LW, (y1 - y0) / LH, fms))
    ANIM_SEQ["n"] += 1
    ANIMS.append({"id": ANIM_SEQ["n"], "t": time.time(), "kindle": kindle, "land": land, "ms": ms})
    # how long the Kindle will be busy playing it (frame times + ~0.2 s per e-ink redraw)
    busy = sum(f[6] for f in kindle) / 1000 + 0.2 * len(kindle)
    for r, (y0, y1) in enumerate(GEOM.get("rows", [])):
        if y0 <= (box[1] + box[3]) / 2 < y1:
            ROW_BUSY[r] = max(ROW_BUSY.get(r, 0), time.time() + busy)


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
        if req[0] == "eta":
            x0 = GEOM["col2"][0]
            ebox = (x0, y0 + S_(12), LW - S_(12), y1 - S_(12))
            cur = new_land.crop(ebox)
            if req[2].get("ok"):
                add_anim(ebox, fade_swap_frames(cur, eta_box(cur.size, req[2])), cur, final_wave="FLASH")
            else:
                add_anim(ebox, transfer_frames(cur, req[2]), cur, final_wave="FLASH")
            touched.add(r)
            PULSE[r] = time.time()
            continue
        if req[0] == "transfer":
            x0, x1 = GEOM["col2r"][r]
            tbox = (x0, y0 + S_(12), x1, y1 - S_(12))
            cur = new_land.crop(tbox)
            add_anim(tbox, transfer_frames(cur, req[2]), cur, final_wave="FLASH")
            touched.add(r)
            PULSE[r] = time.time()
            continue
        clean = "GL16"                         # no flash (the black blink) at the end of a slide
        if req[0] == "hslide":
            add_anim(box, slide_frames(o, n, "x", req[2], steps), n, final_wave=clean)
        else:
            add_anim(box, slide_frames(o, n, "y", -1, steps), n, final_wave=clean)
        touched.add(r)
        PULSE[r] = time.time()
    prev_rows = LAST["rows"] or []
    for r, (y0, y1) in enumerate(GEOM["rows"]):
        if r in touched or not GEOM["due"][r]:
            continue
        if CFG["lines"].get(rows[r]["key"], {}).get("type") == "luas":
            continue                                   # no Due roll on the Luas row
        same_row = r < len(prev_rows) and prev_rows[r][:2] == (rows[r]["key"], rows[r]["dir"])
        x0, x1 = GEOM["col2r"][r]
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
    levels = CFG.get("pulse_levels", [0.5, 0.0])   # fade amounts; last = clean original
    LW, LH = landscape_size()
    rot = CFG.get("rotate", 0)
    now_keys = []
    keys_by_row = [x[0] for x in (LAST["rows"] or [])]
    for r, (y0, y1) in enumerate(GEOM["rows"]):
        if r < len(keys_by_row) and CFG["lines"].get(keys_by_row[r], {}).get("type") == "luas":
            continue                                   # no pulsing on the Luas row
        for kind, flag, col, phase in (("due", GEOM["soon"], GEOM["col2r"][r], 0),
                                       ("near", GEOM["near"], GEOM["col3"], 0)):   # same beat
            if not flag[r]:
                continue
            box = (col[0], y0 + S_(12), col[1], y1 - S_(12))
            crop = land.crop(box)
            key = hashlib.md5(crop.tobytes() + repr((box, kind)).encode()).hexdigest()[:10]
            if key not in PULSES:
                frames = [invert(crop), crop]          # inverted, then normal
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


def invert_ms():
    """(inverted ms, normal ms) for one cycle of the Due / near-stop flash."""
    return int(CFG.get("invert_seconds", 1.5) * 1000), int(CFG.get("normal_seconds", 5) * 1000)


def pulse_lines():
    inv, norm = invert_ms()
    out = []
    for k in PULSE_NOW:
        p = PULSES[k]
        x, y, w, h = p["box"]
        out.append(f"pulse {k} {len(p['kindle'])} {x} {y} {w} {h} {inv * 1000} {p['phase']} {norm * 1000}\n")
    return "".join(out)


def offline_banner():
    """Footer-sized 'offline' strip, pre-rotated for the Kindle, plus where to draw it."""
    LW, LH = landscape_size()
    fh = S_(44)
    img = Image.new("L", (LW, fh), 255)
    dr = ImageDraw.Draw(img)
    dr.rectangle((0, 0, LW - 1, fh - 1), fill=0)
    dr.text((S_(16), fh // 2), "Offline – times may be out of date · As líne", font=font(S_(22), True),
            fill=255, anchor="lm")
    rot = CFG.get("rotate", 0)
    x, y, w, h = land_to_portrait_box(0, LH - fh, LW, LH)
    return _png(img.rotate(rot, expand=True) if rot else img), f"{x} {y}\n"


def transfer_box(size, res, lang):
    """The minutes box showing the wait for the connecting bus."""
    W, H = size
    img = Image.new("L", (W, H), 255)
    dr = ImageDraw.Draw(img)
    big = str(res["wait"])
    fb = font(S_(104), True)
    fsup, fu = font(S_(30), True), font(S_(26))
    label = res.get("label", "") + ("" if res.get("live") else "?")
    unit = T("wait", lang)
    side = max(dr.textlength(label, font=fsup), dr.textlength(unit, font=fu))
    bw_ = dr.textlength(big, font=fb)
    x = W / 2 - (bw_ + S_(6) + side) / 2
    base = H / 2 + S_(30)                      # same baseline as the board's minutes
    dr.text((x, base), big, font=fb, fill=0, anchor="ls")
    bb = dr.textbbox((x, base), big, font=fb, anchor="ls")
    dr.text((bb[2] + S_(6), bb[1]), label, font=fsup, fill=0, anchor="lt")
    dr.text((bb[2] + S_(6), base), unit, font=fu, fill=0, anchor="ls")
    return img


def x_overlay(img, grey):
    out = img.copy()
    dr = ImageDraw.Draw(out)
    W, H = out.size
    m = S_(18)
    for a, b in (((m, m), (W - m, H - m)), ((m, H - m), (W - m, m))):
        dr.line((a, b), fill=255, width=S_(16))
        dr.line((a, b), fill=grey, width=S_(8))
    return out


def eta_box(size, res, lang=None):
    """Minutes+stops area showing the arrival time at the chosen stop."""
    lang = lang or cur_lang()
    W, H = size
    img = Image.new("L", (W, H), 255)
    dr = ImageDraw.Draw(img)
    t = res["eta"].strftime("%H:%M")
    fb = fit_font(dr, t, W * 0.55, S_(96))
    lab = T("eta", lang) + ("" if res.get("live") else "?")
    sub = f"{res['mins']} {T('min', lang)}"
    fl, fs = font(S_(26), True), font(S_(26))
    tw = dr.textlength(t, font=fb)
    side = max(dr.textlength(lab, font=fl), dr.textlength(sub, font=fs))
    x = W / 2 - (tw + S_(12) + side) / 2
    base = H * 0.62
    dr.text((x, base), t, font=fb, fill=0, anchor="ls")
    bb = dr.textbbox((x, base), t, font=fb, anchor="ls")
    dr.text((bb[2] + S_(12), bb[1]), lab, font=fl, fill=0, anchor="lt")
    dr.text((bb[2] + S_(12), base), sub, font=fs, fill=0, anchor="ls")
    name = ellipsize(dr, res["name"], font(S_(24)), W - S_(20))
    dr.text((W / 2, H - S_(6)), name, font=font(S_(24)), fill=0, anchor="mb")
    return img


def fade_swap_frames(cur, other):
    """Show `other` inverted for the hold time; the clean final frame puts `cur` back."""
    hold = int(CFG.get("transfer_hold_seconds", 5) * 1000)
    return [(invert(other), "FLASH", hold)]


def transfer_frames(cur, res):
    """Fade out -> connection wait (held) -> fade back; or a pulsing X if no connection."""
    hold = int(CFG.get("transfer_hold_seconds", 5) * 1000)
    if not res.get("ok"):                      # no connection: inverted box with an X, briefly
        return [(invert(x_overlay(cur, 0)), "FLASH", 2000)]
    lang = cur_lang()
    return [(invert(transfer_box(cur.size, res, lang)), "FLASH", hold)]


def S_(n):
    return int(round(n * landscape_size()[1] / 600))


def anim_lines(since):
    if since < 0:
        return f"anims {ANIM_SEQ['n']}\n"
    out = [f"anims {ANIM_SEQ['n']}\n"]
    for a in ANIMS:
        if a["id"] > since and time.time() - a["t"] < 25:
            out.append(f"anim {a['id']} {len(a['kindle'])}\n")
            for i, (_png_, x, y, w, h, wave, fms) in enumerate(a["kindle"]):
                out.append(f"f {i} {x} {y} {w} {h} {wave} {int(fms) * 1000}\n")
    return "".join(out)


HIST = {}         # version -> portrait image
CUR = {"v": 0, "png": b"", "json": b"{}"}
LOCK = threading.RLock()


# ==========================================================================
# Night sleep (default 02:00-06:00): no API calls, Kindle turns Wi-Fi off
# ==========================================================================
SLEEP = {"v": -1}          # board version that shows the sleep screen


def _hm(t):
    h, m = (int(x) for x in t.split(":"))
    return h * 60 + m


def sleep_window(now):
    """Wake-up datetime if `now` is inside the configured sleep window, else None."""
    sl = CFG.get("sleep", {"from": "02:00", "to": "06:00"})
    if not sl:
        return None
    a, b = _hm(sl["from"]), _hm(sl["to"])
    t = now.hour * 60 + now.minute
    inside = a <= t < b if a < b else (t >= a or t < b)
    if not inside:
        return None
    wake = now.replace(hour=b // 60, minute=b % 60, second=0, microsecond=0)
    return wake if wake > now else wake + timedelta(days=1)


def asleep(now):
    """Wake time if the board should be asleep now (not when woken by a tap)."""
    if time.time() < UI.get("wake_until", 0):
        return None
    return sleep_window(now)


def wake_up(reason):
    mins = CFG.get("wake_minutes", 10)
    UI["wake_until"] = time.time() + mins * 60
    log.info("woken by %s for %d min", reason, mins)


def render_sleep(now, wake):
    """Night page: just the logo, centred (logo.png next to this script)."""
    LW, LH = landscape_size()
    S = S_
    img = Image.new("L", (LW, LH), 255)
    dr = ImageDraw.Draw(img)
    GEOM.update(rows=[], due=[], soon=[], near=[], col2r=[])
    fy = LH - S(44)
    path = CFG.get("sleep_logo", os.path.join(HERE, "logo.png"))
    try:
        logo = Image.open(path)
        if logo.mode in ("RGBA", "LA", "P"):
            logo = logo.convert("RGBA")
            bg = Image.new("RGBA", logo.size, (255, 255, 255, 255))
            bg.alpha_composite(logo)
            logo = bg
        logo = logo.convert("L")
        top, bottom = 0, fy                     # centred in the space above the footer
        side = int(min(bottom - top, S(250)) * CFG.get("sleep_logo_scale", 0.75))
        k = side / max(logo.size)
        logo = logo.resize((max(1, round(logo.width * k)), max(1, round(logo.height * k))), Image.LANCZOS)
        img.paste(logo, ((LW - logo.width) // 2, top + (bottom - top - logo.height) // 2))
    except OSError:
        pass                                     # no logo file - just the text
    dr.line((0, fy, LW, fy), fill=0, width=S(2))
    dr.text((S(16), fy + S(22)), "Tap to wake", font=font(S(20)), fill=0, anchor="lm")
    if battery_fresh():
        draw_battery(dr, LW - S(16), fy + S(22), S)
    return img


def redraw(now=None):
    now = now or now_local()
    with LOCK:
        maybe_reset()
        wake = asleep(now)
        if wake:
            rows = []
            land = render_sleep(now, wake)
            ANIM_REQ.clear()
        else:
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
            SLEEP["v"] = CUR["v"] if wake else -1
            for v in [v for v in HIST if v < CUR["v"] - 6]:
                del HIST[v]
            buf = io.BytesIO()
            img.save(buf, "PNG")
            CUR["png"] = buf.getvalue()
        CUR["json"] = json.dumps({
            "version": CUR["v"], "now": now.isoformat(timespec="seconds"), "status": STATUS["text"],
            "timetable": {"built": STATIC.built, "age_days": round(timetable_age_days(), 1),
                          "last_update": TIMETABLE["last_ok"], "last_error": TIMETABLE["last_error"]},
            "asleep": bool(asleep(now)),
            "battery": {"percent": BATTERY["pct"], "charging": BATTERY["chg"], "seen": int(BATTERY["t"]) or None},
            "data": {"nta_keys": len(NTA.get("key_next", [])) or None,
                     "arrivals_fetched": FEEDS.get("tu_at").isoformat(timespec="seconds") if FEEDS.get("tu_at") else None,
                     "positions_fetched": FEEDS.get("veh_at").isoformat(timespec="seconds") if FEEDS.get("veh_at") else None,
                     "transit_fetched": {g: datetime.fromtimestamp(c[0], TZ).isoformat(timespec="seconds")
                                         for g, c in TRANSIT_CACHE.items()},
                     "luas_fetched": {k: datetime.fromtimestamp(c[0], TZ).isoformat(timespec="seconds")
                                      for k, c in LUAS_CACHE.items()}},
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
        now = now_local()
        wake = asleep(now)
        if wake and v == SLEEP["v"]:
            anims += f"sleep {max(1, int((wake - now).total_seconds()))}\n"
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
    if asleep(now_local()):
        wake_up("touch")
        redraw()
        return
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
    if row >= len(CFG["rows"]) and g == "lpress":
        log.info("long press on footer - telling the Kindle to stop the board")
        return "stop"
    if not 0 <= row < len(CFG["rows"]):
        return
    now = now_local()
    UI["last_touch"] = time.time()
    LANG["hold_until"] = time.time() + 10     # keep the language on screen during this interaction
    if "lx0" in q and ROW_BUSY.get(row, 0) > time.time() and g != "tap":   # browser preview only
        log.info("touch %s on row %d ignored - animation still playing", g, row)
        return
    if g == "swipe" and abs(ly1 - ly0) > abs(lx1 - lx0) and CFG["rows"][row].get("alt"):
        UI["alt"][row] = not UI["alt"].get(row)           # swipe down: LUAS/116 <-> L25
        ANIM_REQ.append(("vslide", row))
    elif g == "swipe" and abs(ly1 - ly0) > abs(lx1 - lx0):  # swipe up/down: ETA to a stop
        key = row_line(row, now)
        e = next((e for e in CFG.get("etas", []) if e["line"] == key), None)
        res = eta_result(key, e.get("direction", 0), now) if e else None
        if res is not None:
            log.info("eta %s: %s", key, res)
            ANIM_REQ.append(("eta", row, res))
    elif g == "swipe":
        if abs(lx1 - lx0) > abs(ly1 - ly0):
            key = row_line(row, now)
            ok = shown_dirs(key)
            if len(ok) > 1:                              # nothing to flip to if only one is shown
                i = ok.index(cur_dir(key)) if cur_dir(key) in ok else 0
                UI["dir"][key] = ok[(i + (1 if lx1 > lx0 else -1)) % len(ok)]
                ANIM_REQ.append(("hslide", row, 1 if lx1 > lx0 else -1))
    elif g == "dtap":
        key = row_line(row, now)
        if CFG["lines"][key].get("type") == "luas":
            res = luas_transfer_best(now)
        else:   # e.g. 11 -> S4, whichever way the row is showing
            t = next((t for (k, d_), t in STATIC.transfers.items() if k == key and not t.get("to_luas")), None)
            res = transfer_result(key, t["direction"], now) if t else None
        if res is not None:
            log.info("transfer check %s: %s", key, res)
            ANIM_REQ.append(("transfer", row, res, key))
    elif g == "lpress":
        key = row_line(row, now)
        line = CFG["lines"][key]
        d = line["directions"][cur_dir(key)]
        gid = d.get("transit_stop")
        if gid and TCTX["key"]:
            BOOST[gid] = time.time() + CFG["transit"].get("boost_minutes", 10) * 60
            log.info("Transit boost for %s (%s) until %s", key, gid,
                     datetime.fromtimestamp(BOOST[gid], TZ).strftime("%H:%M"))
            transit_try(gid, now, gap=CFG["transit"].get("max_age_seconds", 90))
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
        tag = "Transit - " + datetime.fromtimestamp(until, TZ).strftime("%H:%M")
        text = tag if src == "Transit" else text + " · " + tag
    if STATUS.get("errs"):
        text += " · ! " + ", ".join(STATUS["errs"])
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
    if asleep(now_local()):
        HEARTBEAT["t"] = time.time()
        STATUS["errs"] = []
        try:
            redraw()
        except Exception:
            log.exception("render failed")
        for _ in range(30):                     # check once a second for a wake-up tap
            if not asleep(now_local()):
                break
            time.sleep(1)
        return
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
                    and time.time() - LUAS_CACHE.get(d["luas_stop"], (0,))[0] >= CFG.get("luas_refresh_seconds", 61)):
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
        if timetable_age_days() > 14:
            errs.append("old timetable")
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
PREVIEW = b"""<!doctype html><meta name=viewport content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no"><title>Bus board</title>
<style>*{-webkit-user-select:none;user-select:none;-webkit-touch-callout:none;-webkit-tap-highlight-color:transparent}
canvas{touch-action:none}</style>
<body style="margin:0;background:#777;display:grid;place-items:center;min-height:100vh;font-family:sans-serif;color:#fff">
<canvas id=c style="max-height:85vh;max-width:95vw;box-shadow:0 2px 12px #0006;cursor:pointer;touch-action:none;background:#fff"></canvas>
<p style="text-align:center">Drag left/right on a row: other direction &middot; Drag up/down (or scroll) on the bottom row: LUAS/116 &harr; L25, on 47 Poolbeg / 11 Phoenix Pk: arrival time
&middot; Double-click: connection check &middot; Hold a bus row: Transit for 10 min &middot; <a style="color:#fff" href="/board.json">board.json</a></p>
<script>
const c=document.getElementById('c'),x=c.getContext('2d');let upto=-1,busy=false;
const load=s=>new Promise(r=>{const i=new Image();i.onload=()=>r(i);i.src=s});
async function full(){if(busy)return;const i=await load('/landscape.png?'+Date.now());if(busy)return;
 if(c.width!==i.width){c.width=i.width;c.height=i.height}x.drawImage(i,0,0)}
const sleep=m=>new Promise(r=>setTimeout(r,m));
async function anims(force){const j=await (await fetch('/panim?since='+upto)).json();
 if(upto<0){upto=j.upto;if(force)full();return}upto=j.upto;if(!j.anims.length){if(force)full();return}busy=true;
 for(const fr of j.anims){const imgs=await Promise.all(fr.map(f=>load(f.src)));
  for(let k=0;k<fr.length;k++){const f=fr[k];x.drawImage(imgs[k],f.x*c.width,f.y*c.height,f.w*c.width,f.h*c.height);await sleep(f.ms||180)}}
 busy=false;full()}
let pulses=[],pimgs={},pinv=1500,pnorm=5000,pshown={};
async function getPulses(){const j=await (await fetch('/pulses')).json();pulses=j.pulses;pinv=j.inv;pnorm=j.norm;
 for(const p of pulses)if(!pimgs[p.key])pimgs[p.key]=await Promise.all([...Array(p.n).keys()].map(i=>load(`/pframe?key=${p.key}&i=${i}&land=1`)));
 }
function tick(){if(busy||!c.width)return;for(const p of pulses){const fr=pimgs[p.key];if(!fr)continue;
 const k=(Date.now()%(pinv+pnorm))<pinv?0:1;if(pshown[p.key]===k)continue;pshown[p.key]=k;
 x.drawImage(fr[k],p.x*c.width,p.y*c.height,p.w*c.width,p.h*c.height)}}
full();anims();getPulses();setInterval(tick,200);setInterval(full,10000);setInterval(anims,1500);setInterval(getPulses,3000);
const pt=e=>{const q=c.getBoundingClientRect();return[(e.clientX-q.left)/q.width,(e.clientY-q.top)/q.height]};
const touch=u=>fetch(u).then(()=>anims(true));
let d=null,lp=null,fired=false;
c.addEventListener('pointerdown',e=>{try{c.setPointerCapture(e.pointerId)}catch(_){};d=pt(e);fired=false;clearTimeout(lp);
 lp=setTimeout(()=>{fired=true;touch(`/touch?g=lpress&lx0=${d[0]}&ly0=${d[1]}`)},3000)});
c.addEventListener('pointermove',e=>{if(d){const m=pt(e);if(Math.hypot(m[0]-d[0],m[1]-d[1])>0.02)clearTimeout(lp)}});
let lastTap=null;
c.addEventListener('pointerup',e=>{clearTimeout(lp);if(!d||fired){d=null;return}const u=pt(e);
 if(Math.abs(u[0]-d[0])>0.06||Math.abs(u[1]-d[1])>0.05){touch(`/touch?g=swipe&lx0=${d[0]}&ly0=${d[1]}&lx1=${u[0]}&ly1=${u[1]}`);lastTap=null}
 else{const t=Date.now();
  if(lastTap&&t-lastTap.t<400&&Math.hypot(u[0]-lastTap.p[0],u[1]-lastTap.p[1])<0.06){touch(`/touch?g=dtap&lx0=${u[0]}&ly0=${u[1]}`);lastTap=null}
  else lastTap={t,p:u}}
 d=null});
c.addEventListener('pointercancel',()=>{clearTimeout(lp);d=null});
c.addEventListener('contextmenu',e=>e.preventDefault());
document.addEventListener('dblclick',e=>e.preventDefault());
let wheelT=0;c.addEventListener('wheel',e=>{e.preventDefault();if(Math.abs(e.deltaY)<4||Date.now()-wheelT<800)return;wheelT=Date.now();
 const p=pt(e);touch(`/touch?g=swipe&lx0=${p[0]}&ly0=${p[1]}&lx1=${p[0]}&ly1=${p[1]+0.15}`)},{passive:false});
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
        if "bat" in q:
            record_battery(q)
        if "wake" in q and asleep(now_local()):
            wake_up("Kindle tap")
            redraw()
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
            extra = handle_touch(q) == "stop"
            reply = update_reply(have, int(q.get("anim", ["-1"])[0] or -1))
            self._send((reply + ("stop\n" if extra else "")).encode(), "text/plain")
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
            self._send(json.dumps({"inv": invert_ms()[0], "norm": invert_ms()[1],
                                   "pulses": lst}).encode(),
                       "application/json")
        elif u.path == "/panim":  # browser preview animations
            since = int(q.get("since", ["-1"])[0] or -1)
            out = {"upto": ANIM_SEQ["n"], "anims": []}
            if since >= 0:
                for a in list(ANIMS):
                    if a["id"] > since and time.time() - a["t"] < 25:
                        out["anims"].append([{"src": "data:image/png;base64," + base64.b64encode(png).decode(),
                                              "x": x, "y": y, "w": w, "h": h, "ms": fms}
                                             for png, x, y, w, h, fms in a["land"]])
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
        elif u.path == "/battery":
            self._send(battery_page(), "text/html")
        elif u.path == "/battery.csv":
            try:
                with open(BATTERY_LOG, "rb") as f:
                    self._send(f.read(), "text/csv")
            except OSError:
                self._send(b"time,percent,charging\n", "text/csv")
        elif u.path == "/board.json":
            self._send(CUR["json"], "application/json")
        elif u.path == "/":
            self._send(PREVIEW, "text/html")
        else:
            self.send_error(404)

    def log_message(self, *a):
        pass


PATHS = {}


def load(config_path=None, static_path=None):
    global CFG, STATIC
    PATHS["config"] = config_path or os.path.join(HERE, "config.json")
    PATHS["static"] = static_path or os.path.join(HERE, "static.json")
    CFG = json.load(open(PATHS["config"]))
    STATIC = Static(PATHS["static"])


# ==========================================================================
# Weekly timetable refresh (TFI publishes changes every few weeks)
# ==========================================================================
TIMETABLE = {"last_try": 0, "last_ok": None, "last_error": None}


def timetable_age_days():
    try:
        return (datetime.now() - datetime.fromisoformat(STATIC.built)).total_seconds() / 86400
    except (TypeError, ValueError, AttributeError):
        return 999


def rebuild_timetable(zip_path=None):
    """Run build_static.py into a new file, check it loads, then swap it in."""
    global STATIC
    path = PATHS["static"]
    new = path + ".new"
    log.info("timetable: downloading and rebuilding (takes a few minutes)")
    cmd = [sys.executable, os.path.join(HERE, "build_static.py"), "--config", PATHS["config"], "--out", new]
    if zip_path:
        cmd += ["--zip", zip_path]
    if shutil.which("nice"):
        cmd = ["nice", "-n", "10"] + cmd
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=1800, cwd=HERE)
    except subprocess.TimeoutExpired:
        TIMETABLE["last_error"] = "timed out"
        log.error("timetable: rebuild timed out")
        return False
    finally:
        try:
            os.remove(os.path.join(HERE, "GTFS_Realtime.zip"))      # 160 MB, not needed any more
        except OSError:
            pass
    if r.returncode != 0:
        TIMETABLE["last_error"] = (r.stderr or r.stdout).strip().splitlines()[-1:] or ["failed"]
        log.error("timetable: rebuild failed - keeping the old one\n%s", (r.stderr or r.stdout)[-1500:])
        return False
    try:
        st = Static(new)
        if not st.trips or not any(st.calls.values()):
            raise ValueError("no trips for your lines")
    except Exception as e:
        TIMETABLE["last_error"] = str(e)
        log.error("timetable: new file is no good (%s) - keeping the old one", e)
        return False
    if os.path.exists(path):
        shutil.copy(path, path + ".prev")
    os.replace(new, path)
    with LOCK:
        STATIC = st
    TIMETABLE.update(last_ok=datetime.now(TZ).isoformat(timespec="minutes"), last_error=None)
    log.info("timetable: updated - %d trips, built %s", len(st.trips), st.built)
    return True


def timetable_loop():
    """Rebuild once it is ~a week old, at night (during the sleep window) when possible."""
    while True:
        time.sleep(600)
        try:
            age = timetable_age_days()
            days = CFG.get("timetable_refresh_days", 7)
            now = now_local()
            quiet = sleep_window(now) is not None or 2 <= now.hour < 5 or age > days + 2
            if age >= days - 0.5 and quiet and time.time() - TIMETABLE["last_try"] > 3 * 3600:
                TIMETABLE["last_try"] = time.time()
                rebuild_timetable()
        except Exception:
            log.exception("timetable refresh")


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
    nta_key = [k for k in [os.environ.get("NTA_API_KEY")] +
               [os.environ.get(f"NTA_API_KEY_{i}") for i in range(2, 10)] if k]
    if nta_key:
        log.info("Using %d NTA key(s): one call every ~%ds", len(nta_key),
                 max(60, CFG.get("nta_min_gap_seconds", 61)) // len(nta_key))
    if not nta_key:
        sys.exit("Set NTA_API_KEY (from developer.nationaltransport.ie)")
    transit_key = os.environ.get("TRANSIT_API_KEY")
    budget = TransitBudget(CFG["transit"], os.path.join(HERE, "transit_usage.json"))
    TCTX["key"], TCTX["budget"] = transit_key, budget
    if not transit_key:
        log.info("No TRANSIT_API_KEY - using TFI only")
    log.info("timetable is %.1f days old (refreshed automatically every %d days)",
             timetable_age_days(), CFG.get("timetable_refresh_days", 7))
    STATUS["text"] = "Starting…"
    redraw()
    threading.Thread(target=poll_loop, args=(nta_key, transit_key, budget), daemon=True).start()
    threading.Thread(target=watchdog, daemon=True).start()
    threading.Thread(target=timetable_loop, daemon=True).start()
    port = CFG.get("port", 8080)
    log.info("Serving on http://0.0.0.0:%d/", port)
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()


if __name__ == "__main__":
    main()

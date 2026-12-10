#!/usr/bin/env python3
"""
Build static.json: the slice of the TFI timetable the board needs.

Downloads the NTA "GTFS schedule for realtime operators" zip and keeps only
trips on your bus routes that call at your stops, with each trip's full stop
list (for "stops away") and the service calendar. Run at setup, then weekly.

    python3 build_static.py               # download + build
    python3 build_static.py --zip f.zip   # use a zip you already have
"""
import argparse
import csv
import io
import json
import os
import sys
import urllib.request
import zipfile
from collections import defaultdict
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
ZIP_URL = "https://www.transportforireland.ie/transitData/Data/GTFS_Realtime.zip"


def rows(z, name):
    with z.open(name) as f:
        yield from csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig"))


def hms(t):
    h, m, s = (int(x) for x in t.strip().split(":"))
    return h * 3600 + m * 60 + s


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=os.path.join(HERE, "config.json"))
    ap.add_argument("--zip")
    ap.add_argument("--out", default=os.path.join(HERE, "static.json"))
    a = ap.parse_args()

    cfg = json.load(open(a.config))
    bus_lines = {k: v for k, v in cfg["lines"].items() if v.get("type") != "luas"}
    wanted_routes = {v["route"].upper() for v in bus_lines.values()}
    wanted_codes = {str(s) for v in bus_lines.values() for d in v["directions"] for s in d.get("stops", [])}
    wanted_codes.discard("CHANGE_ME")
    if not wanted_codes:
        sys.exit("Put your stop numbers into config.json first (replace CHANGE_ME).")

    zp = a.zip
    if not zp:
        zp = os.path.join(HERE, "GTFS_Realtime.zip")
        print("Downloading", ZIP_URL)
        urllib.request.urlretrieve(ZIP_URL, zp)

    with zipfile.ZipFile(zp) as z:
        stops, code_to_ids = {}, defaultdict(list)
        for r in rows(z, "stops.txt"):
            sid, code = r["stop_id"], (r.get("stop_code") or "").strip()
            stops[sid] = [float(r["stop_lat"]), float(r["stop_lon"]), r["stop_name"], code]
            for c in (code, sid):
                if c in wanted_codes:
                    code_to_ids[c].append(sid)
        missing = wanted_codes - set(code_to_ids)
        if missing:
            print("WARNING: stop numbers not found:", ", ".join(sorted(missing)))
        target_ids = {s for ids in code_to_ids.values() for s in ids}

        route_names = {r["route_id"]: r["route_short_name"].strip() for r in rows(z, "routes.txt")
                       if r["route_short_name"].strip().upper() in wanted_routes}
        trips = {r["trip_id"]: {"r": route_names[r["route_id"]], "h": (r.get("trip_headsign") or "").strip(),
                                "s": r["service_id"]}
                 for r in rows(z, "trips.txt") if r["route_id"] in route_names}

        st = defaultdict(list)
        for r in rows(z, "stop_times.txt"):
            if r["trip_id"] in trips:
                st[r["trip_id"]].append([r["stop_id"], int(r["stop_sequence"]),
                                         hms(r["arrival_time"] or r["departure_time"])])
        kept, used = {}, set()
        for tid, lst in st.items():
            lst.sort(key=lambda x: x[1])
            if any(s[0] in target_ids for s in lst):
                kept[tid] = dict(trips[tid], st=lst)
                used.update(s[0] for s in lst)
        services = {t["s"] for t in kept.values()}

        calendar = {}
        if "calendar.txt" in z.namelist():
            days = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
            for r in rows(z, "calendar.txt"):
                if r["service_id"] in services:
                    calendar[r["service_id"]] = {"days": [r[d] == "1" for d in days],
                                                 "start": r["start_date"], "end": r["end_date"]}
        exceptions = defaultdict(dict)
        if "calendar_dates.txt" in z.namelist():
            for r in rows(z, "calendar_dates.txt"):
                if r["service_id"] in services:
                    exceptions[r["service_id"]][r["date"]] = int(r["exception_type"])

    # Report what each configured direction will see, to help set "match".
    for key, line in bus_lines.items():
        for d in line["directions"]:
            ids = {s for c in d.get("stops", []) for s in code_to_ids.get(str(c), [])}
            heads = defaultdict(int)
            for t in kept.values():
                if t["r"].upper() == line["route"].upper() and any(s[0] in ids for s in t["st"]):
                    heads[t["h"]] += 1
            shown = ", ".join(f"{h} ({n})" for h, n in sorted(heads.items(), key=lambda x: -x[1])) or "NO TRIPS"
            print(f"{key:5} {d['en']:15} stops {d.get('stops')}: {shown}")

    json.dump({"built": datetime.now().isoformat(timespec="seconds"), "stops": {s: stops[s] for s in used},
               "code_to_ids": code_to_ids, "trips": kept, "calendar": calendar, "exceptions": exceptions},
              open(a.out, "w"), separators=(",", ":"))
    print(f"Wrote {a.out} ({os.path.getsize(a.out) // 1024} KB, {len(kept)} trips)")


if __name__ == "__main__":
    main()

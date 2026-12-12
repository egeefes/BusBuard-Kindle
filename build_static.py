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
    transfers_cfg = cfg.get("transfers", [])
    wanted_routes |= {t["to_route"].upper() for t in transfers_cfg if t.get("to_route")}
    wanted_codes = {str(s) for v in bus_lines.values() for d in v["directions"] for s in d.get("stops", [])}
    wanted_codes |= {str(e["stop"]) for e in cfg.get("etas", [])}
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
        for lst in st.values():
            lst.sort(key=lambda x: x[1])

        # Transfers: find the stop where the from-line meets the to-route (by name + distance)
        def dist(a, b):
            import math
            (la1, lo1), (la2, lo2) = stops[a][:2], stops[b][:2]
            x = math.radians(lo2 - lo1) * math.cos(math.radians((la1 + la2) / 2))
            return 6371000 * math.hypot(x, math.radians(la2 - la1))

        transfers, transfer_to_ids = [], set()
        for t in transfers_cfg:
            line = bus_lines[t["line"]]
            if t.get("to_luas"):
                d = line["directions"][t.get("direction", 0)]
                my_ids = {s for c in d.get("stops", []) for s in code_to_ids.get(str(c), [])}
                lat, lon = t.get("near", [53.2794, -6.2100])
                cands = {}
                for tid, lst in st.items():
                    if trips[tid]["r"].upper() != line["route"].upper():
                        continue
                    idx = [i for i, x in enumerate(lst) if x[0] in my_ids]
                    if not idx:
                        continue
                    for x in lst[idx[0] + 1:]:
                        if t.get("from_stop") and stops[x[0]][3] != str(t["from_stop"]):
                            continue
                        import math
                        la, lo = stops[x[0]][:2]
                        dx = math.radians(lo - lon) * math.cos(math.radians(lat))
                        cands[x[0]] = 6371000 * math.hypot(dx, math.radians(la - lat))
                if not cands:
                    print(f"TRANSFER {t['line']} -> LUAS: no stop found")
                    continue
                sa = min(cands, key=cands.get)
                transfers.append({"line": t["line"], "direction": t.get("direction", 0), "from_stop": sa,
                                  "to_luas": True, "label": t.get("label", "")})
                print(f"TRANSFER {t['line']} -> LUAS: get off at {stops[sa][3]} {stops[sa][2]} "
                      f"({cands[sa]:.0f} m from the Luas stop)")
                continue
            d = line["directions"][t.get("direction", 0)]
            my_ids = {s for c in d.get("stops", []) for s in code_to_ids.get(str(c), [])}
            dmatch = [m.lower() for m in d.get("match", [])]
            name = t.get("at_name", "").lower()
            a_cands, b_cands = {}, {}

            def at(sid, code):
                if code:
                    return stops[sid][3] == str(code)
                return bool(name) and name in stops[sid][2].lower()
            for tid, lst in st.items():
                tr = trips[tid]
                if tr["r"].upper() == line["route"].upper() and (not dmatch or any(m in tr["h"].lower() for m in dmatch)):
                    idx = [i for i, x in enumerate(lst) if x[0] in my_ids]
                    if idx:
                        for x in lst[idx[0] + 1:]:
                            if at(x[0], t.get("from_stop")):
                                a_cands[x[0]] = a_cands.get(x[0], 0) + 1
                if tr["r"].upper() == t["to_route"].upper() and any(m.lower() in tr["h"].lower() for m in t.get("to_match", [""])):
                    for x in lst:
                        if at(x[0], t.get("to_stop")):
                            b_cands[x[0]] = b_cands.get(x[0], 0) + 1
            pairs = sorted(((dist(a, b), a, b) for a in a_cands for b in b_cands))
            if not pairs:
                print(f"TRANSFER {t['line']} -> {t['to_route']}: no common '{t.get('at_name')}' stop found")
                continue
            dd, sa, sb = pairs[0]
            transfers.append({"line": t["line"], "direction": t.get("direction", 0), "from_stop": sa,
                              "to_stop": sb, "to_route": t["to_route"]})
            transfer_to_ids.add(sb)
            print(f"TRANSFER {t['line']} -> {t['to_route']}: get off at {stops[sa][3]} {stops[sa][2]}, "
                  f"board at {stops[sb][3]} {stops[sb][2]} ({dd:.0f} m apart)")

        kept, used = {}, set()
        to_routes = {t["to_route"].upper() for t in transfers if t.get("to_route")}
        for tid, lst in st.items():
            r = trips[tid]["r"].upper()
            mine = any(s[0] in target_ids for s in lst) and r not in to_routes - {l["route"].upper() for l in bus_lines.values()}
            conn = r in to_routes and any(s[0] in transfer_to_ids for s in lst)
            if mine or conn:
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

    for e in cfg.get("etas", []):
        ids = set(code_to_ids.get(str(e["stop"]), []))
        line = bus_lines.get(e["line"])
        n = sum(1 for t in kept.values() if line and t["r"].upper() == line["route"].upper() and any(x[0] in ids for x in t["st"]))
        nm = stops[next(iter(ids))][2] if ids else "NOT FOUND"
        print(f"ETA {e['line']} -> stop {e['stop']} {nm}: {n} trips pass it")
    json.dump({"built": datetime.now().isoformat(timespec="seconds"), "stops": {s: stops[s] for s in used},
               "transfers": transfers,
               "code_to_ids": code_to_ids, "trips": kept, "calendar": calendar, "exceptions": exceptions},
              open(a.out, "w"), separators=(",", ":"))
    print(f"Wrote {a.out} ({os.path.getsize(a.out) // 1024} KB, {len(kept)} trips)")


if __name__ == "__main__":
    main()

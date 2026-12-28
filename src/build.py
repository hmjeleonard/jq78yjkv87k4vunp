#!/usr/bin/env python3
"""Portable builder: official Israel GTFS zip -> small city packs (JSON.gz).
Stdlib only, runs anywhere. No secrets, no personal data.
"""
import csv, gzip, hashlib, io, json, os, re, sys, urllib.request, zipfile
from collections import Counter, defaultdict
from datetime import date, timedelta

FEED_URL = os.environ.get("FEED_URL", "https://gtfs.mot.gov.il/gtfsfiles/israel-public-transportation.zip")
WINDOW_DAYS = int(os.environ.get("WINDOW_DAYS", "30"))
CITY_RE = re.compile(r"עיר:\s*(.*?)\s*רציף:")

def rows(z, name):
    with z.open(name) as f:
        yield from csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig", newline=""))

def secs(t):
    h, m, s = t.split(":"); return int(h) * 3600 + int(m) * 60 + int(s)

def slug(city):
    return hashlib.sha1(city.encode()).hexdigest()[:10]

def main():
    src = sys.argv[1] if len(sys.argv) > 1 else "data/israel-public-transportation.zip"
    out = sys.argv[2] if len(sys.argv) > 2 else "dist"
    if src.startswith("http"):
        os.makedirs("data", exist_ok=True)
        tmp = "data/feed.zip.tmp"
        req = urllib.request.Request(src, headers={"User-Agent": "data-pack-builder/1.0"})
        with urllib.request.urlopen(req, timeout=600) as r, open(tmp, "wb") as f:
            while chunk := r.read(1 << 20): f.write(chunk)
        os.replace(tmp, "data/feed.zip"); src = "data/feed.zip"
    os.makedirs(out, exist_ok=True)
    z = zipfile.ZipFile(src)
    names = set(z.namelist())
    for req in ("stops.txt", "routes.txt", "trips.txt", "stop_times.txt", "calendar.txt"):
        if req not in names: raise SystemExit(f"missing {req}")

    stops, no_city = {}, 0
    for r in rows(z, "stops.txt"):
        m = CITY_RE.search(r.get("stop_desc") or "")
        city = m.group(1).strip() if m else ""
        if not city: no_city += 1
        stops[r["stop_id"]] = [r["stop_code"], r["stop_name"], city,
                               round(float(r["stop_lat"]), 6), round(float(r["stop_lon"]), 6)]

    routes = {r["route_id"]: [r["agency_id"], r["route_short_name"], r["route_long_name"],
                              r["route_type"], r["route_color"]] for r in rows(z, "routes.txt")}

    today = date.today(); horizon = today + timedelta(days=WINDOW_DAYS)
    services, svc_idx = [], {}
    for r in rows(z, "calendar.txt"):
        start = date(int(r["start_date"][:4]), int(r["start_date"][4:6]), int(r["start_date"][6:]))
        end = date(int(r["end_date"][:4]), int(r["end_date"][4:6]), int(r["end_date"][6:]))
        if end < today or start > horizon: continue
        mask = sum(int(r[d]) << i for i, d in enumerate(
            ["sunday","monday","tuesday","wednesday","thursday","friday","saturday"]))
        svc_idx[r["service_id"]] = len(services)
        services.append([mask, r["start_date"], r["end_date"]])

    trips_meta, wheelchair = {}, Counter()
    for r in rows(z, "trips.txt"):
        wheelchair[r.get("wheelchair_accessible") or ""] += 1
        if r["service_id"] in svc_idx:
            trips_meta[r["trip_id"]] = (r["route_id"], r["direction_id"],
                                        svc_idx[r["service_id"]], r.get("wheelchair_accessible") or "0")

    # stream stop_times grouped by trip
    patterns, pat_idx, trips = [], {}, []
    cur_id, cur = None, []
    def flush(tid, lst):
        if tid not in trips_meta or len(lst) < 2: return
        lst.sort()
        stop_ids = [s for _, s, _ in lst]
        route_id, direction, svc, wc = trips_meta[tid]
        key = (route_id, direction, tuple(stop_ids))
        if key not in pat_idx:
            pat_idx[key] = len(patterns); patterns.append([route_id, direction, stop_ids])
        start = lst[0][2]
        trips.append([pat_idx[key], svc, start, [t - start for _, _, t in lst], wc])
    n_stop_times = 0
    for r in rows(z, "stop_times.txt"):
        n_stop_times += 1
        if r["trip_id"] != cur_id:
            if cur_id is not None: flush(cur_id, cur)
            cur_id, cur = r["trip_id"], []
        if cur_id in trips_meta:
            cur.append((int(r["stop_sequence"]), r["stop_id"], secs(r["departure_time"])))
    if cur_id is not None: flush(cur_id, cur)

    # validation: refuse to publish a broken pack set
    assert len(stops) > 20000, len(stops)
    assert len(routes) > 1000, len(routes)
    assert len(trips) > 100000, len(trips)
    assert no_city / len(stops) < 0.2, no_city

    # assign trips to city packs + intercity pack
    city_trips, intercity = defaultdict(list), []
    for ti, t in enumerate(trips):
        cities = {stops[s][2] for s in patterns[t[0]][2] if stops[s][2]}
        for c in cities: city_trips[c].append(ti)
        if len(cities) > 1: intercity.append(ti)

    def write_pack(name, trip_ids, label):
        used_pats = sorted({trips[i][0] for i in trip_ids})
        remap = {p: i for i, p in enumerate(used_pats)}
        used_stops = sorted({s for p in used_pats for s in patterns[p][2]})
        used_routes = sorted({patterns[p][0] for p in used_pats})
        pack = {"label": label, "built": today.isoformat(), "window_days": WINDOW_DAYS,
                "stops": {s: stops[s] for s in used_stops},
                "routes": {r: routes[r] for r in used_routes},
                "services": services,
                "patterns": [patterns[p] for p in used_pats],
                "trips": [[remap[trips[i][0]]] + trips[i][1:] for i in trip_ids]}
        raw = json.dumps(pack, ensure_ascii=False, separators=(",", ":")).encode()
        path = os.path.join(out, name)
        with gzip.open(path, "wb", compresslevel=9) as f: f.write(raw)
        return {"file": name, "label": label, "bytes": os.path.getsize(path),
                "raw_bytes": len(raw), "trips": len(trip_ids), "stops": len(used_stops),
                "sha256": hashlib.sha256(open(path, "rb").read()).hexdigest()}

    packs = [write_pack("intercity.json.gz", intercity, "בין־עירוני")]
    for city in sorted(city_trips, key=lambda c: -len(city_trips[c])):
        packs.append(write_pack(f"city-{slug(city)}.json.gz", city_trips[city], city))

    for i, p in enumerate(sorted(packs, key=lambda x: x["file"])):
        p["part"] = "a" if i < 600 else "b"  # release asset limit
    stats = {"built": today.isoformat(), "feed_bytes": os.path.getsize(src),
             "stops": len(stops), "stops_without_city": no_city,
             "stops_without_city_pct": round(100 * no_city / len(stops), 2),
             "routes": len(routes), "trips_in_window": len(trips),
             "stop_times_total": n_stop_times, "patterns": len(patterns),
             "services_in_window": len(services), "wheelchair_values": dict(wheelchair),
             "cities": len(city_trips), "packs": packs}
    with open(os.path.join(out, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(stats, f, ensure_ascii=False, indent=1)
    print(json.dumps({k: v for k, v in stats.items() if k != "packs"}, ensure_ascii=False))
    for p in packs[:8]: print(p["label"], p["bytes"], p["trips"], p["stops"])

if __name__ == "__main__":
    main()

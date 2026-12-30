#!/usr/bin/env python3
"""Portable builder: official Israel GTFS zip -> small city packs (JSON.gz).
Stdlib only, runs anywhere. No secrets, no personal data.
"""
import csv, gzip, hashlib, io, json, os, re, sys, time, traceback, urllib.error, urllib.request, zipfile
from collections import Counter, defaultdict
from datetime import date, timedelta, timezone, datetime

FEED_URL = os.environ.get("FEED_URL", "https://gtfs.mot.gov.il/gtfsfiles/israel-public-transportation.zip")
WINDOW_DAYS = int(os.environ.get("WINDOW_DAYS", "30"))
CITY_RE = re.compile(r"עיר:\s*(.*?)\s*רציף:")

def log(*a):
    print("[build]", *a, flush=True)

def download(url, tmp):
    last = None
    for attempt in range(1, 4):
        try:
            log(f"download attempt {attempt}/3: {url}")
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 data-pack-builder/1.1", "Accept-Encoding": "identity"})
            t0 = time.time(); got = 0
            with urllib.request.urlopen(req, timeout=120) as r, open(tmp, "wb") as f:
                log("HTTP", r.status, "content-length", r.headers.get("Content-Length"), "type", r.headers.get("Content-Type"))
                while chunk := r.read(1 << 20):
                    f.write(chunk); got += len(chunk)
                    if got % (32 << 20) < (1 << 20):
                        log(f"downloaded {got/1e6:.0f} MB in {time.time()-t0:.0f}s")
            size = os.path.getsize(tmp)
            log(f"download done: {size} bytes in {time.time()-t0:.1f}s")
            if size < 50_000_000:
                raise IOError(f"file too small: {size} bytes, probably an error page")
            if not zipfile.is_zipfile(tmp):
                raise IOError("downloaded file is not a zip")
            return size
        except Exception as e:
            last = e
            log(f"download failed attempt {attempt}: {type(e).__name__}: {e}")
            if attempt < 3: time.sleep(10 * attempt)
    raise last

def fetch_feed(url):
    os.makedirs("data", exist_ok=True)
    tmp = "data/feed.zip.tmp"
    urls = [url]
    # fallback: Hasadna public archive of the same official file
    today = datetime.now(timezone.utc).date()
    for back in range(0, 4):
        d = today - timedelta(days=back)
        urls.append(f"https://openbus-stride-public.s3.eu-west-1.amazonaws.com/gtfs_archive/{d:%Y/%m/%d}/israel-public-transportation.zip")
    errors = []
    for u in urls:
        try:
            download(u, tmp)
            os.replace(tmp, "data/feed.zip")
            log("using feed from", u)
            return "data/feed.zip"
        except Exception as e:
            errors.append(f"{u} -> {type(e).__name__}: {e}")
            log("source failed, trying next")
    raise SystemExit("ALL FEED SOURCES FAILED:\n" + "\n".join(errors))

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
    log("start", date.today().isoformat(), "window", WINDOW_DAYS)
    if src.startswith("http"):
        src = fetch_feed(src)
    log("feed size", os.path.getsize(src))
    os.makedirs(out, exist_ok=True)
    z = zipfile.ZipFile(src)
    names = set(z.namelist())
    for req in ("stops.txt", "routes.txt", "trips.txt", "stop_times.txt", "calendar.txt"):
        if req not in names: raise SystemExit(f"missing {req}")

    # station names in Arabic/English from translations.txt, keyed by Hebrew stop_name
    names_ar, names_en = {}, {}
    if "translations.txt" in names:
        for r in rows(z, "translations.txt"):
            if r["lang"] == "AR": names_ar[r["trans_id"]] = r["translation"]
            elif r["lang"] == "EN": names_en[r["trans_id"]] = r["translation"]
    log("translations ar", len(names_ar), "en", len(names_en))

    log("reading stops")
    stops, no_city = {}, 0
    for r in rows(z, "stops.txt"):
        m = CITY_RE.search(r.get("stop_desc") or "")
        city = m.group(1).strip() if m else ""
        if not city: no_city += 1
        # [code, name, city, lat, lon, zone_id, name_ar, name_en]
        stops[r["stop_id"]] = [r["stop_code"], r["stop_name"], city,
                               round(float(r["stop_lat"]), 6), round(float(r["stop_lon"]), 6),
                               r.get("zone_id") or "",
                               names_ar.get(r["stop_name"], ""), names_en.get(r["stop_name"], "")]

    log("stops", len(stops), "no_city", no_city)
    agencies = {r["agency_id"]: r["agency_name"] for r in rows(z, "agency.txt")} if "agency.txt" in names else {}
    log("agencies", len(agencies))
    log("reading routes")
    # route_desc appended last: for rail it carries the line number (short_name is empty)
    routes = {r["route_id"]: [r["agency_id"], r["route_short_name"], r["route_long_name"],
                              r["route_type"], r["route_color"], r.get("route_desc") or ""]
              for r in rows(z, "routes.txt")}

    # fare fields for display only (no payment): price table + zone-pair rules
    fare_attrs = [[r["fare_id"], r["price"], r["currency_type"], r["transfers"], r.get("transfer_duration") or ""]
                  for r in rows(z, "fare_attributes.txt")] if "fare_attributes.txt" in names else []
    fare_rules = [(r["origin_id"], r["destination_id"], r["fare_id"])
                  for r in rows(z, "fare_rules.txt")] if "fare_rules.txt" in names else []
    log("fare attributes", len(fare_attrs), "fare rules", len(fare_rules))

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

    log("routes", len(routes), "services", len(services))
    log("reading trips")
    trips_meta, wheelchair = {}, Counter()
    for r in rows(z, "trips.txt"):
        wheelchair[r.get("wheelchair_accessible") or ""] += 1
        if r["service_id"] in svc_idx:
            trips_meta[r["trip_id"]] = (r["route_id"], r["direction_id"],
                                        svc_idx[r["service_id"]], r.get("wheelchair_accessible") or "0",
                                        r.get("trip_headsign") or "")

    # stream stop_times grouped by trip
    patterns, pat_idx, trips = [], {}, []
    cur_id, cur = None, []
    def flush(tid, lst):
        if tid not in trips_meta or len(lst) < 2: return
        lst.sort()
        stop_ids = [s for _, s, _ in lst]
        route_id, direction, svc, wc, headsign = trips_meta[tid]
        key = (route_id, direction, tuple(stop_ids))
        if key not in pat_idx:
            pat_idx[key] = len(patterns); patterns.append([route_id, direction, stop_ids, headsign])
        start = lst[0][2]
        trips.append([pat_idx[key], svc, start, [t - start for _, _, t in lst], wc])
    log("trips in window meta", len(trips_meta))
    log("reading stop_times")
    n_stop_times = 0
    for r in rows(z, "stop_times.txt"):
        n_stop_times += 1
        if r["trip_id"] != cur_id:
            if cur_id is not None: flush(cur_id, cur)
            cur_id, cur = r["trip_id"], []
        if cur_id in trips_meta:
            cur.append((int(r["stop_sequence"]), r["stop_id"], secs(r["departure_time"])))
    if cur_id is not None: flush(cur_id, cur)

    log("stop_times", n_stop_times, "trips", len(trips), "patterns", len(patterns))
    # validation
    # validation: refuse to publish a broken pack set
    assert len(stops) > 20000, len(stops)
    assert len(routes) > 1000, len(routes)
    assert len(trips) > 100000, len(trips)
    assert no_city / len(stops) < 0.2, no_city

    # assign trips to city packs + intercity pack
    city_trips, intercity = defaultdict(list), []
    rail_trips = 0
    for ti, t in enumerate(trips):
        cities = {stops[s][2] for s in patterns[t[0]][2] if stops[s][2]}
        for c in cities: city_trips[c].append(ti)
        # rail stations have no city in stop_desc, so rail trips used to fall
        # between packs entirely; they belong in the intercity pack
        is_rail = routes[patterns[t[0]][0]][3] == "2"
        if is_rail: rail_trips += 1
        if len(cities) > 1 or is_rail or not cities: intercity.append(ti)
    log("rail trips in window", rail_trips)

    def write_pack(name, trip_ids, label, inline_fare_rules=True):
        used_pats = sorted({trips[i][0] for i in trip_ids})
        remap = {p: i for i, p in enumerate(used_pats)}
        used_stops = sorted({s for p in used_pats for s in patterns[p][2]})
        used_routes = sorted({patterns[p][0] for p in used_pats})
        used_svc = sorted({trips[i][1] for i in trip_ids})
        svc_remap = {v: i for i, v in enumerate(used_svc)}
        used_ag = sorted({routes[r][0] for r in used_routes})
        pack_zones = {stops[s][5] for s in used_stops if stops[s][5]}
        pack = {"label": label, "built": today.isoformat(), "window_days": WINDOW_DAYS,
                "stops": {s: stops[s] for s in used_stops},
                "routes": {r: routes[r] for r in used_routes},
                "agencies": {a: agencies.get(a, "") for a in used_ag},
                "services": [services[v] for v in used_svc],
                "patterns": [patterns[p] for p in used_pats],
                "trips": [[remap[trips[i][0]], svc_remap[trips[i][1]]] + trips[i][2:] for i in trip_ids],
                # fare display only: price table in every pack. Zone-pair rules
                # live only in fare.json.gz: inline they bloated Netivot 59KB->431KB
                # in the 30.12 lab build, because a city pack carries stops countrywide.
                "fare_attributes": fare_attrs,
                "fare_rules": []}
        raw = json.dumps(pack, ensure_ascii=False, separators=(",", ":")).encode()
        path = os.path.join(out, name)
        with gzip.open(path, "wb", compresslevel=6) as f: f.write(raw)
        return {"file": name, "label": label, "bytes": os.path.getsize(path),
                "raw_bytes": len(raw), "trips": len(trip_ids), "stops": len(used_stops),
                "sha256": hashlib.sha256(open(path, "rb").read()).hexdigest()}

    log("writing packs, cities", len(city_trips), "intercity trips", len(intercity))
    packs = [write_pack("intercity.json.gz", intercity, "בין־עירוני", inline_fare_rules=False)]
    for city in sorted(city_trips, key=lambda c: -len(city_trips[c])):
        packs.append(write_pack(f"city-{slug(city)}.json.gz", city_trips[city], city))

    # separate optional fare pack: all zone-pair rules, compact indexes.
    # Downloaded only when fare display is needed, not with every city pack.
    if fare_rules:
        zones = sorted({o for o, _, _ in fare_rules} | {d for _, d, _ in fare_rules},
                       key=lambda x: int(x) if x.isdigit() else 0)
        zi = {z: i for i, z in enumerate(zones)}
        fare_ids = sorted({f for _, _, f in fare_rules})
        fi = {f: i for i, f in enumerate(fare_ids)}
        by_origin = defaultdict(list)
        for o, d, f in fare_rules: by_origin[zi[o]].append([zi[d], fi[f]])
        fare_pack = {"label": "מחירי נסיעה", "built": today.isoformat(),
                     "fare_attributes": fare_attrs, "zones": zones, "fare_ids": fare_ids,
                     "by_origin": dict(by_origin)}
        raw = json.dumps(fare_pack, ensure_ascii=False, separators=(",", ":")).encode()
        path = os.path.join(out, "fare.json.gz")
        with gzip.open(path, "wb", compresslevel=6) as fh: fh.write(raw)
        packs.append({"file": "fare.json.gz", "label": "מחירי נסיעה",
                      "bytes": os.path.getsize(path), "raw_bytes": len(raw),
                      "trips": 0, "stops": 0,
                      "sha256": hashlib.sha256(open(path, "rb").read()).hexdigest()})
        log("fare pack bytes", os.path.getsize(path), "rules", len(fare_rules))

    for i, p in enumerate(sorted(packs, key=lambda x: x["file"])):
        p["part"] = "a" if i < 600 else "b"  # release asset limit
    stats = {"built": today.isoformat(), "feed_bytes": os.path.getsize(src),
             "stops": len(stops), "stops_without_city": no_city,
             "stops_without_city_pct": round(100 * no_city / len(stops), 2),
             "routes": len(routes), "trips_in_window": len(trips),
             "stop_times_total": n_stop_times, "patterns": len(patterns),
             "services_in_window": len(services), "wheelchair_values": dict(wheelchair),
             "rail_trips_in_window": rail_trips,
             "stops_with_name_ar": sum(1 for s in stops.values() if s[6]),
             "stops_with_name_en": sum(1 for s in stops.values() if s[7]),
             "fare_attributes": len(fare_attrs), "fare_rules": len(fare_rules),
             "cities": len(city_trips), "packs": packs}
    with open(os.path.join(out, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(stats, f, ensure_ascii=False, indent=1)
    print(json.dumps({k: v for k, v in stats.items() if k != "packs"}, ensure_ascii=False))
    for p in packs[:8]: print(p["label"], p["bytes"], p["trips"], p["stops"])

if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception:
        traceback.print_exc()
        log("FAILED with exception above")
        sys.exit(1)

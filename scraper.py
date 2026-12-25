"""Scrapes resort snow reports into docs/data.json.  Run: python scraper.py
Order of trust: the resort's own page, then the OnTheSnow state table.
A failed source never erases the last good numbers; they keep their old date."""
import json, re, time, datetime as dt
from pathlib import Path
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser
import requests
from bs4 import BeautifulSoup

ROOT = Path(__file__).parent
UA = "PowderBoard/0.1 (personal, low-frequency ski dashboard)"
_robots = {}

def fetch(url):
    base = "{0.scheme}://{0.netloc}".format(urlsplit(url))
    if base not in _robots:
        rp = RobotFileParser()
        r = requests.get(base + "/robots.txt", headers={"User-Agent": UA}, timeout=20)
        if r.status_code in (401, 403):
            rp.parse(["User-agent: *", "Disallow: /"])   # refused = not allowed
        elif r.status_code >= 500:
            raise RuntimeError("robots.txt unavailable, skipping")
        else:
            rp.parse(r.text.splitlines() if r.ok else [])  # 404 = no rules
        _robots[base] = rp
    if not _robots[base].can_fetch(UA, url):
        raise RuntimeError("blocked by robots.txt")
    time.sleep(2)  # be polite
    r = requests.get(url, headers={"User-Agent": UA}, timeout=30)
    r.raise_for_status()
    return r.text

def pair(s):
    m = re.search(r"(\d+)\s*(?:/|of)\s*(\d+)", s or "")
    return (int(m[1]), int(m[2])) if m else (None, None)

def inches(s):
    m = re.search(r"\d+(?:\.\d+)?", s or "")
    return float(m[0]) if m else None

def clean(d):
    return {k: v for k, v in d.items() if v is not None}

def parse_ots(html):
    """State table -> {slug: values}. Columns are found by header text."""
    out = {}
    for table in BeautifulSoup(html, "html.parser").find_all("table"):
        head = None
        for tr in table.find_all("tr"):
            cells = tr.find_all(["td", "th"], recursive=False)
            names = [c.get_text(" ", strip=True).lower() for c in cells]
            if head is None:
                head = names if "runs" in names else None
                continue
            a = tr.find("a", href=re.compile(r"/skireport"))
            if not a or len(cells) != len(head):
                continue
            col = {h: c.get_text(" ", strip=True) for h, c in zip(head, cells)}
            to, tt = pair(col.get("runs")); lo, lt = pair(col.get("lifts"))
            depth = col.get("snow depth", "")
            slug = a["href"].split("/skireport")[0].rstrip("/").split("/")[-1]
            out[slug] = clean(dict(trails_open=to, trails_total=tt, lifts_open=lo, lifts_total=lt,
                new_snow=inches(col.get("last 3 days")),
                new_snow_label="last 3 days" if inches(col.get("last 3 days")) is not None else None,
                depth=depth.replace('"', "").strip() if re.search(r"\d", depth) else None))
    return out

def parse_vail(html):
    text = BeautifulSoup(html, "html.parser").get_text(" ", strip=True)
    t = re.search(r"(\d+)\s*/\s*(\d+)\s*trails\s+open", text, re.I)
    l = re.search(r"(\d+)\s*/\s*(\d+)\s*lifts\s+open", text, re.I)
    if not t:
        raise ValueError("trail count not found (page layout changed?)")
    return clean(dict(trails_open=int(t[1]), trails_total=int(t[2]),
                      lifts_open=int(l[1]) if l else None, lifts_total=int(l[2]) if l else None))

def parse_wisp(html):
    text = BeautifulSoup(html, "html.parser").get_text(" ", strip=True)
    t = re.search(r"Runs open\D{0,20}?(\d+)\s*of\s*(\d+)", text, re.I)
    if not t:
        raise ValueError("run count not found (page layout changed?)")
    def num(label):
        m = re.search(label + r"\D{0,15}?(\d+(?:\.\d+)?)\s*[\u201d\"]", text, re.I)
        return float(m[1]) if m else None
    base = num("Current Base")
    date = re.search(r"([A-Z][a-z]+ \d{1,2}, \d{4}) \d{1,2}:\d{2}", text)
    return clean(dict(trails_open=int(t[1]), trails_total=int(t[2]),
        new_snow=num(r"Last 48 hrs\."),
        new_snow_label="last 48 hrs" if num(r"Last 48 hrs\.") is not None else None,
        depth=None if base is None else f"{base:g}",
        reported=date[1] if date else None))

PARSERS = {"vail": parse_vail, "wisp": parse_wisp}

KEEP = ("trails_open", "trails_total", "lifts_open", "lifts_total", "new_snow",
        "new_snow_label", "depth", "reported", "source", "checked")

def main():
    resorts = json.loads((ROOT / "resorts.json").read_text(encoding="utf-8"))
    path = ROOT / "docs" / "data.json"
    prev = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    old = {r["id"]: r for r in prev.get("resorts", [])}
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="minutes")
    states, errors, successes = {}, [], 0
    for st in sorted({r["ots"].split("/")[0] for r in resorts}):
        try:
            states[st] = parse_ots(fetch(f"https://www.onthesnow.com/{st}/skireport"))
            if not states[st]:
                raise ValueError("no table rows found")
        except Exception as e:
            errors.append(f"OnTheSnow {st}: {e}")
    out = []
    for r in resorts:
        st, slug = r["ots"].split("/")
        fresh, sources, failed = dict(states.get(st, {}).get(slug, {})), [], False
        if fresh:
            sources.append("OnTheSnow")
        else:
            failed = True
            if states.get(st):
                errors.append(f"{r['name']}: not found in OnTheSnow table")
        if r["parser"]:
            try:
                fresh.update(PARSERS[r["parser"]](fetch(r["url"])))
                sources.append("resort site")
            except Exception as e:
                failed = True
                errors.append(f"{r['name']}: {e}")
        successes += bool(sources)
        prior = {k: v for k, v in old.get(r["id"], {}).items() if k in KEEP}
        row = {k: r[k] for k in ("id", "name", "state", "lat", "lon")}
        row["link"] = r["url"] or f"https://www.onthesnow.com/{r['ots']}/skireport"
        if not failed:
            row.update(fresh, source=" + ".join(sources), checked=now)
        else:
            # keep older values for whatever a failed source would have supplied,
            # and date the card by its oldest value
            row.update(prior)
            row.update(fresh, stale=True)
            if sources:
                used = set(sources) | set(prior.get("source", "").split(" + ")) - {""}
                row["source"] = " + ".join(sorted(used))
                row["checked"] = prior.get("checked", now)
        out.append(row)
    data = {"attempted": now, "generated": now if successes else prev.get("generated"),
            "errors": errors, "resorts": out}
    if not successes and prev.get("snapshot"):
        data["snapshot"] = True
    path.write_text(json.dumps(data, indent=1), encoding="utf-8")
    print(f"{sum(not r.get('stale') for r in out)}/{len(out)} resorts fully updated")
    for e in errors:
        print("  !", e)

if __name__ == "__main__":
    main()

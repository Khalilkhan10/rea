"""Public YouTube research for REA. Standard library plus the yt-dlp CLI."""
import argparse
import html
import json
import os
import re
import subprocess
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from statistics import median
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen


def channel(value):
    if value.startswith(("@", "UC")):
        value = "https://www.youtube.com/" + ("channel/" if value.startswith("UC") else "") + value
    url = urlsplit(value)
    path = re.sub(r"/(shorts|videos|featured)$", "", url.path.rstrip("/"))
    if (url.scheme not in ("http", "https") or
            url.netloc.lower() not in ("youtube.com", "www.youtube.com", "m.youtube.com") or
            not re.fullmatch(r"/(@[\w.%-]+|channel/UC[\w-]{22}|(?:user|c)/[\w.%-]+)", path)):
        raise ValueError("Expected a YouTube channel URL, @handle or UC channel ID")
    return "https://www.youtube.com" + path


def dump(path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf8")


def extract(url, *flags):
    proc = subprocess.run(["yt-dlp", "--ignore-config", "--no-cache-dir", "-J",
                           "--retries", "1", *flags, "--", url],
                          capture_output=True, text=True, timeout=150)
    if proc.returncode:
        raise ValueError("yt-dlp failed. Check tab availability, network and yt-dlp version.")
    return json.loads(proc.stdout)


def inventory(data, tab):
    seen = set()
    for item in data.get("entries") or []:
        if not item or item.get("live_status") in ("is_upcoming", "is_live"):
            continue
        vid = item.get("id", "")
        if not re.fullmatch("[a-zA-Z0-9_-]{11}", vid) or vid in seen:
            continue
        seen.add(vid)
        yield dict(id=vid, tab=tab, title=item.get("title") or vid,
                   url="https://www.youtube.com/watch?v=" + vid,
                   thumbnail="https://i.ytimg.com/vi/" + vid + "/hqdefault.jpg",
                   views=item.get("view_count"), seconds=item.get("duration"),
                   published=None, date_source=None, upload_date=None, source="yt-dlp (approximate)")


def enrich(rows, key):
    for start in range(0, len(rows), 50):
        batch = {r["id"]: r for r in rows[start:start + 50]}
        query = urlencode(dict(part="statistics,snippet", id=",".join(batch)))
        req = Request("https://www.googleapis.com/youtube/v3/videos?" + query,
                      headers={"X-Goog-Api-Key": key})
        with urlopen(req, timeout=20) as response:
            items = json.load(response)["items"]
        for item in items:
            row = batch.get(item.get("id"))
            if row is None:
                continue
            count = item.get("statistics", {}).get("viewCount")
            if count is not None:
                row.update(views=int(count), source="YouTube Data API v3")
            try:
                stamp = datetime.fromisoformat(item["snippet"]["publishedAt"].replace("Z", "+00:00"))
                if stamp.tzinfo is not None:
                    set_time(row, stamp.timestamp(), "YouTube Data API v3")
            except (KeyError, AttributeError, ValueError, OverflowError):
                continue


def set_time(row, stamp, source):
    if type(stamp) not in (float, int) or not 0 < stamp < 253402300800:
        return
    day = datetime.fromtimestamp(stamp, timezone.utc).date().isoformat()
    row.update(published=stamp, upload_date=day, date_source=source)


def watch_page(row):
    try:
        info = extract(row["url"], "--skip-download", "--no-playlist",
                       "--ignore-no-formats-error", "--extractor-args",
                       "youtube:player_skip=js,configs;skip=hls,dash")
    except (ValueError, OSError, subprocess.TimeoutExpired):
        return
    if info.get("id") != row["id"]:
        return
    if row["published"] is None:
        set_time(row, info.get("timestamp"), "yt-dlp video page")
        if row["published"] is None and info.get("upload_date"):
            # A calendar date alone cannot establish elapsed age at a band boundary.
            try:
                day = datetime.strptime(info["upload_date"], "%Y%m%d").date()
                row.update(upload_date=day.isoformat(), date_source="yt-dlp date only")
            except (TypeError, ValueError):
                pass
    if info.get("view_count") is not None and row["source"] != "YouTube Data API v3":
        row.update(views=info["view_count"], source="yt-dlp video page")
    if info.get("duration") is not None:
        row["seconds"] = info["duration"]


def resolve_dates(rows, fill, warnings):
    # Flat listings can round many different publish times to the same instant.
    pending = [r for r in rows if r["published"] is None or r["views"] is None]
    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(watch_page, pending))
        missing = [r for r in rows if r["views"] is None]
        list(pool.map(watch_page, missing[:fill]))
    incomplete = sum(r["published"] is None for r in rows)
    if incomplete:
        warnings.append(f"{incomplete} uploads lack precise timestamps. Excluded from cadence "
                        "and age matching. Retry or use --api.")
    if any(r["views"] is None for r in rows):
        warnings.append("Partial view counts. Retry with --fill N or --api.")


def band(row, now):
    if row["published"] is None:
        return "unknown"
    age = (now - row["published"]) / 86400
    return "0-7d" if age < 8 else "8-30d" if age < 31 else "31-90d" if age < 91 else "91d+"


def score(rows, now, previous):
    last = {(r["tab"], r["id"]): r for r in previous.get("videos", [])}
    hours = (now - previous.get("time", now)) / 3600
    for r in rows:
        r.update(age=band(r, now), ratio=None, growth_per_hour=None)
        if r["views"] is None:
            continue
        peers = [p for p in rows if p["tab"] == r["tab"] and p["id"] != r["id"]
                 and p["views"] is not None]
        matched = [p for p in peers if band(p, now) == r["age"]]
        compare = matched if len(matched) >= 4 and r["age"] != "unknown" else peers
        base = median(p["views"] for p in compare) if len(compare) >= 4 else None
        r.update(peers=len(compare), baseline=base, matched=compare is matched)
        if base:
            r["ratio"] = r["views"] / base
        prior = last.get((r["tab"], r["id"]))
        if hours > 0 and prior and prior["views"] is not None and prior["source"] == r["source"]:
            r["growth_per_hour"] = round((r["views"] - prior["views"]) / hours, 2)


def summary(rows):
    dates = sorted(r["published"] for r in rows if r["published"] is not None)
    hits = [r for r in rows if (r["ratio"] or 0) >= 3]
    terms = Counter(t for r in hits for t in set(re.findall(r"\w{4,}", r["title"].lower())))
    return dict(sample=len(rows), timed=len(dates), measured=sum(r["views"] is not None for r in rows),
                scored=sum(r["ratio"] is not None for r in rows), outliers=len(hits),
                median_gap_days=round(median(b-a for a, b in zip(dates, dates[1:])) / 86400, 2)
                if len(dates) > 1 else None,
                recurring_outlier_words=sorted(t for t, n in terms.items() if n >= 2))


def evidence(row, folder, language, warnings):
    vid = row["id"]
    try:
        with urlopen(row["thumbnail"], timeout=15) as response:
            (folder / (vid + ".jpg")).write_bytes(response.read())
    except OSError as exc:
        warnings.append(f"{vid} thumbnail: {exc}")
    try:
        info = extract(row["url"], "--skip-download", "--write-subs", "--write-auto-subs",
                       "--sub-langs", language, "--sub-format", "vtt", "--write-comments",
                       "--extractor-args", "youtube:max_comments=25,25,0,0")
        dump(folder / (vid + ".json"), dict(description=info.get("description"),
             chapters=info.get("chapters"), comments=[c.get("text") for c in
             (info.get("comments") or [])[:25]]))
        tracks = info.get("requested_subtitles") or {}
        if not tracks:
            warnings.append(f"{vid}: no matching captions")
        for lang, track in tracks.items():
            if re.fullmatch(r"[a-zA-Z0-9_-]+", lang):
                with urlopen(track["url"], timeout=20) as response:
                    (folder / f"{vid}.{lang}.vtt").write_bytes(response.read())
    except (ValueError, OSError, subprocess.TimeoutExpired, KeyError) as exc:
        warnings.append(f"{vid}: details incomplete ({type(exc).__name__})")


def report(data):
    lines = ["# " + data["channel"], data["url"], "",
             "3× = three times the median of at least four other uploads on the same tab.",
             "Mixed ages indicate a weaker comparison. Missing metrics appear as —.",
             "Dates are UTC. Cadence and age matching use precise timestamps only. Listing views may be rounded.",
             ""]
    for tab, s in data["summary"].items():
        lines += [f"## {tab}", f"{s['measured']}/{s['sample']} with views · {s['timed']} timed · {s['scored']} scored · "
                  f"{s['outliers']} at 3× or above · median gap (days) {s['median_gap_days'] if s['median_gap_days'] is not None else '—'}",
                  "", "Video | Published (UTC) | Views | Multiple | Peer ages | Δ views/h",
                  "---|---|---:|---:|---|---:"]
        for r in data["videos"]:
            if r["tab"] != tab:
                continue
            title = re.sub(r"[\[\]|<>\r\n\\]", " ", r["title"])
            ratio = f"{r['ratio']:.2f}×" if r["ratio"] is not None else "—"
            age = r["age"] if r.get("matched") else "mixed"
            views = r["views"] if r["views"] is not None else "—"
            growth = r["growth_per_hour"] if r["growth_per_hour"] is not None else "—"
            date = r["upload_date"] or "—"
            if r["published"] is None and r["upload_date"]:
                date += " (day only)"
            lines.append(f"[{title}]({r['url']}) | {date} | {views} | {ratio} | {age} | {growth}")
        lines.append("")
    lines.extend("- " + html.escape(warning).replace("[", "&#91;").replace("\n", " ") for warning in data["warnings"])
    return "\n".join(lines) + "\n"


def scan(value, args):
    url = channel(value)
    warnings, rows = [], []
    cid = None
    for tab in args.tabs:
        try:
            data = extract(url + "/" + tab, "--flat-playlist", "--playlist-end", str(args.limit))
            identity = data.get("channel_id") or ""
            if not re.fullmatch(r"UC[\w-]{22}", identity) or (cid and identity != cid):
                raise ValueError("Unverified or inconsistent channel ID")
            cid = identity
            rows.extend(inventory(data, tab))
        except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
            warnings.append(f"{tab}: {exc}")
    if not rows:
        raise ValueError("; ".join(warnings) or "No public videos found")
    if args.api:
        try:
            enrich(rows, os.environ["YOUTUBE_API_KEY"])
        except (OSError, ValueError, KeyError) as exc:
            warnings.append(f"API enrichment incomplete ({type(exc).__name__}), check key and quota")
    resolve_dates(rows, args.fill, warnings)
    now = datetime.now(timezone.utc)
    root = args.out / cid
    history = sorted(root.glob("*/snapshot.json"))
    previous = json.loads(history[-1].read_text()) if history else {}
    score(rows, now.timestamp(), previous)
    rows.sort(key=lambda r: (r["ratio"] or 0, r["views"] or 0), reverse=True)
    folder = root / now.strftime("%Y%m%dT%H%M%S%fZ")
    folder.mkdir(parents=True)
    for r in rows[:args.deep]:
        evidence(r, folder, args.lang, warnings)
    stats = {t: summary([r for r in rows if r["tab"] == t]) for t in args.tabs}
    snapshot = dict(channel=cid, url=url, time=now.timestamp(), previous_time=previous.get("time"),
                    summary=stats, videos=rows, warnings=warnings)
    dump(folder / "snapshot.json", snapshot)
    (folder / "report.md").write_text(report(snapshot), encoding="utf8")
    print(folder / "report.md", stats, warnings)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("channels", nargs="+")
    parser.add_argument("--out", type=Path, default=Path("youtube-research"))
    parser.add_argument("--limit", type=int, default=30)
    parser.add_argument("--fill", type=int, default=0, help="Retry up to N missing view counts")
    parser.add_argument("--deep", type=int, default=0)
    parser.add_argument("--lang", default="en")
    parser.add_argument("--api", action="store_true")
    parser.add_argument("--tabs", nargs="+", choices=["videos", "shorts"], default=["videos", "shorts"])
    args = parser.parse_args()
    if args.limit < 1 or min(args.deep, args.fill) < 0 or not re.fullmatch("[a-zA-Z0-9_-]+", args.lang):
        parser.error("Use a positive limit, nonnegative deep count and a language code")
    args.tabs = list(dict.fromkeys(args.tabs))
    failed = False
    for value in args.channels:
        try:
            scan(value, args)
        except (ValueError, OSError, KeyError) as exc:
            failed = True
            print(value, exc, file=sys.stderr)
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())

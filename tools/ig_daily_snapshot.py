#!/usr/bin/env python3
"""Daily Instagram snapshot for @_anna.bertoldi_ (runs once a day via GitHub Actions).

Why: the Graph API only keeps daily follower data for ~30 days. This script stores
each finished day permanently, so reels can later be matched to follower growth
(trial reel machine, step 5).

Writes (append, one row per day / per reel and day, idempotent):
  data/ig_daily.csv  date, followers_total, follows, unfollows, net, reach, views,
                     profile_views, posts_that_day
  data/ig_reels_daily.csv  snapshot_date, media_id, posted, permalink, views, reach,
                     saved, shares, likes, comments, avg_watch_ms, is_trial
    -> every reel posted in the last 14 days, so each reel gets a growth curve.

Usage:  python tools/ig_daily_snapshot.py [YYYY-MM-DD] [--no-reels]   (default: yesterday, Vienna)
        --no-reels: daily row only (for backfilling past days; reel numbers would be today's)
"""
import csv
import datetime as dt
import pathlib
import sys
from zoneinfo import ZoneInfo

import requests

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import config  # noqa: E402  (reads .env / env vars)

TZ = ZoneInfo("Europe/Vienna")
DATA = ROOT / "data"
HOST = "https://graph.instagram.com" if config.IG_AUTH == "instagram" else "https://graph.facebook.com"
BASE = f"{HOST}/{config.IG_API_VERSION}"
REEL_WINDOW_DAYS = 14


def get(path, **params):
    params["access_token"] = config.IG_TOKEN
    r = requests.get(f"{BASE}/{path}", params=params, timeout=30)
    data = r.json()
    if "error" in data:
        raise RuntimeError(f"{path}: {data['error'].get('message')}")
    return data


def total_value(metric, since, until, breakdown=None):
    p = dict(metric=metric, period="day", metric_type="total_value",
             since=since, until=until)
    if breakdown:
        p["breakdown"] = breakdown
    try:
        d = get(f"{config.IG_USER_ID}/insights", **p)["data"][0]["total_value"]
    except (RuntimeError, IndexError, KeyError) as exc:
        print(f"warn {metric}: {exc}")
        return None
    if not breakdown:
        return d.get("value")
    out = {}
    for res in d.get("breakdowns", [{}])[0].get("results", []):
        out[res["dimension_values"][0].lower()] = res["value"]
    return out


def upsert(path, key_fields, rows, header):
    """Append rows, replacing existing rows with the same key (re-runs are safe)."""
    existing = []
    if path.exists():
        with path.open(encoding="utf-8", newline="") as f:
            existing = list(csv.DictReader(f))
    keys = {tuple(r[k] for k in key_fields) for r in rows}
    kept = [r for r in existing if tuple(r[k] for k in key_fields) not in keys]
    merged = sorted(kept + rows, key=lambda r: tuple(r[k] for k in key_fields))
    with path.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=header)
        w.writeheader()
        w.writerows(merged)


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    no_reels = "--no-reels" in sys.argv
    day = (dt.date.fromisoformat(args[0]) if args
           else dt.datetime.now(TZ).date() - dt.timedelta(days=1))
    start = dt.datetime.combine(day, dt.time(), TZ)
    since, until = int(start.timestamp()), int((start + dt.timedelta(days=1)).timestamp())

    me = get(config.IG_USER_ID, fields="followers_count")
    fu = total_value("follows_and_unfollows", since, until, breakdown="follow_type") or {}
    follows, unfollows = fu.get("follower"), fu.get("non_follower")

    # media list: posts of that day + reels of the last 14 days
    cutoff = start - dt.timedelta(days=REEL_WINDOW_DAYS - 1)
    media, url, params = [], f"{config.IG_USER_ID}/media", dict(
        fields="id,media_product_type,timestamp,permalink", limit=50)
    while url:
        page = get(url, **params) if params else requests.get(url, timeout=30).json()
        params = None
        stop = False
        for m in page.get("data", []):
            ts = dt.datetime.strptime(m["timestamp"], "%Y-%m-%dT%H:%M:%S%z").astimezone(TZ)
            if ts < cutoff:
                stop = True
                break
            m["_ts"] = ts
            media.append(m)
        url = None if stop else page.get("paging", {}).get("next")

    prev_total = ""
    if (DATA / "ig_daily.csv").exists():
        with (DATA / "ig_daily.csv").open(encoding="utf-8", newline="") as f:
            prev_total = next((r["followers_total"] for r in csv.DictReader(f)
                               if r["date"] == day.isoformat()), "")
    posts_that_day = sum(1 for m in media if m["_ts"].date() == day)
    DATA.mkdir(exist_ok=True)
    upsert(DATA / "ig_daily.csv", ["date"], [{
        "date": day.isoformat(),
        # followers_count is "now": only valid for the regular run (yesterday).
        # Backfill/re-runs keep the stored value instead of overwriting it.
        "followers_total": prev_total if no_reels else me.get("followers_count", ""),
        "follows": follows if follows is not None else "",
        "unfollows": unfollows if unfollows is not None else "",
        "net": (follows - unfollows) if None not in (follows, unfollows) else "",
        "reach": total_value("reach", since, until) or "",
        "views": total_value("views", since, until) or "",
        "profile_views": total_value("profile_views", since, until) or "",
        "posts_that_day": posts_that_day,
    }], ["date", "followers_total", "follows", "unfollows", "net", "reach", "views",
         "profile_views", "posts_that_day"])

    if no_reels:
        print(f"{day}: follows={follows} unfollows={unfollows} (no reels)")
        return
    metrics = "views,reach,saved,shares,likes,comments,ig_reels_avg_watch_time"
    rows = []
    for m in media:
        if m.get("media_product_type") != "REELS" or m["_ts"].date() > day:
            continue
        try:
            ins = {x["name"]: x["values"][0]["value"]
                   for x in get(f"{m['id']}/insights", metric=metrics)["data"]}
        except RuntimeError as exc:
            print(f"warn reel {m['id']}: {exc}")
            continue
        rows.append({
            "snapshot_date": day.isoformat(), "media_id": m["id"],
            "posted": m["_ts"].strftime("%Y-%m-%d %H:%M"), "permalink": m.get("permalink", ""),
            "views": ins.get("views", ""), "reach": ins.get("reach", ""),
            "saved": ins.get("saved", ""), "shares": ins.get("shares", ""),
            "likes": ins.get("likes", ""), "comments": ins.get("comments", ""),
            "avg_watch_ms": ins.get("ig_reels_avg_watch_time", ""),
            # trial reels have no public permalink until they graduate
            "is_trial": "" if m.get("permalink") else "maybe",
        })
    upsert(DATA / "ig_reels_daily.csv", ["snapshot_date", "media_id"], rows,
           ["snapshot_date", "media_id", "posted", "permalink", "views", "reach", "saved",
            "shares", "likes", "comments", "avg_watch_ms", "is_trial"])
    print(f"{day}: follows={follows} unfollows={unfollows} reels={len(rows)}")


if __name__ == "__main__":
    main()

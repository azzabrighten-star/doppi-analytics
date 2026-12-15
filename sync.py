"""
Do'ppi YouTube Analytics Sync (v3 Ultimate)
Pulls:
- Channel stats, 90-day daily trends, traffic sources
- Audience demographics (countries, age/gender, devices, subscribed status)
- Per-video lifetime stats, 30s Hook Score, Biggest Drop-Off timestamp (MM:SS)
- Per-video Retention curves, Daily Views, Traffic Sources, and Day 0..14 Launch Race curves
- Video Performance Multiplier vs channel median
- Comments & Episode Idea Miner (Uzbek/RU/EN topic request detection)
- Competitor / Niche Outlier Tracker (via YouTube Data API v3)
- Live Velocity tracking via snapshots.jsonl
"""

from __future__ import annotations

import csv
import io
import json
import re
import statistics
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
SECRETS_DIR = BASE_DIR / "secrets"
DATA_DIR = BASE_DIR / "data"
CLIENT_SECRET_FILE = SECRETS_DIR / "client_secret.json"
TOKEN_FILE = SECRETS_DIR / "token.json"
LATEST_FILE = DATA_DIR / "latest.json"
SNAPSHOTS_FILE = DATA_DIR / "snapshots.jsonl"
STUDIO_CSV_FILE = DATA_DIR / "studio_csv.json"
COMPETITORS_FILE = DATA_DIR / "competitors.json"
STRATEGY_MD_FILE = DATA_DIR / "strategy_brief.md"

SCOPES = [
    "https://www.googleapis.com/auth/youtube.readonly",
    "https://www.googleapis.com/auth/youtube.force-ssl",
    "https://www.googleapis.com/auth/yt-analytics.readonly",
]

# Keywords that strongly signal an episode / topic request in Uzbek, Russian, or English
IDEA_KEYWORDS = [
    "agar ", "agar?", "keyingi", "qiling", "qil ", "qilsangiz", "qilaylik",
    "haqida", "qism", "qoidalar", "chiqaring", "chiqar", "oling", "ishlang",
    "bo'lsa", "bolsa", "nima bo'ladi", "nima boladi", "multfilm",
    "если", "следующ", "сделай", "про ", "часть",
    "what if", "next video", "make a video", "part 2", "please make",
]


def ensure_dirs() -> None:
    SECRETS_DIR.mkdir(parents=True, exist_ok=True)
    DATA_DIR.mkdir(parents=True, exist_ok=True)


def parse_iso_duration(iso_str: str) -> int:
    if not iso_str:
        return 0
    m = re.match(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", iso_str)
    if not m:
        return 0
    return int(m.group(1) or 0) * 3600 + int(m.group(2) or 0) * 60 + int(m.group(3) or 0)


def fmt_mmss(seconds: float) -> str:
    sec = max(0, int(round(seconds)))
    return f"{sec // 60}:{sec % 60:02d}"


def is_idea_comment(text: str) -> bool:
    low = text.lower().strip()
    if len(low) < 8:
        return False
    if "?" in low and len(low) >= 14:
        return True
    return any(kw in low for kw in IDEA_KEYWORDS)


def load_studio_csv_cache() -> dict[str, dict[str, Any]]:
    if not STUDIO_CSV_FILE.exists():
        return {}
    try:
        return json.loads(STUDIO_CSV_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_studio_csv_cache(cache: dict[str, dict[str, Any]]) -> None:
    ensure_dirs()
    STUDIO_CSV_FILE.write_text(json.dumps(cache, indent=2, ensure_ascii=False), encoding="utf-8")


def parse_studio_csv_text(csv_text: str) -> dict[str, Any]:
    cleaned = csv_text.lstrip("\ufeff")
    first_line = cleaned.splitlines()[0] if cleaned.splitlines() else ""
    delimiter = ";" if first_line.count(";") > first_line.count(",") else ","
    reader = csv.DictReader(io.StringIO(cleaned), delimiter=delimiter)
    if not reader.fieldnames:
        raise ValueError("CSV has no header row.")

    headers = {h.strip().lower(): h for h in reader.fieldnames if h}
    id_col = next(
        (
            headers[c]
            for c in (
                "content",
                "video",
                "video id",
                "videoid",
                "id",
                "контент",
                "видео",
                "id видео",
                "kontent",
            )
            if c in headers
        ),
        None,
    )
    imp_col = next(
        (
            orig
            for k, orig in headers.items()
            if k in ("impressions", "показы", "ko'rsatishlar", "ko‘rsatishlar")
            or ("показ" in k and "ctr" not in k and "%" not in k and "просмотр" not in k)
        ),
        None,
    )
    ctr_col = next(
        (
            orig
            for k, orig in headers.items()
            if "click-through" in k
            or "ctr" in k
            or "кликабельн" in k
        ),
        None,
    )

    if not id_col:
        raise ValueError(
            f"Could not find video ID column ('Content' / 'Контент'). Found headers: {list(reader.fieldnames)}"
        )

    cache = load_studio_csv_cache()
    imported = 0

    def _clean_int(val: str) -> int:
        s = re.sub(r"[\s\u00a0\u202f]", "", str(val)).replace(",", "")
        return int(float(s))

    def _clean_float(val: str) -> float:
        s = re.sub(r"[\s\u00a0\u202f%]", "", str(val))
        if "," in s and "." not in s:
            s = s.replace(",", ".")
        else:
            s = s.replace(",", "")
        return float(s)

    for row in reader:
        raw_id = (row.get(id_col) or "").strip()
        if not raw_id or raw_id.lower() in ("total", "итого") or not re.fullmatch(r"[A-Za-z0-9_-]{11}", raw_id):
            continue
        entry = cache.get(raw_id, {})
        updated = False

        if imp_col and row.get(imp_col) not in (None, "", "-"):
            try:
                entry["impressions"] = _clean_int(row[imp_col])
                updated = True
            except ValueError:
                pass

        if ctr_col and row.get(ctr_col) not in (None, "", "-"):
            try:
                entry["ctr"] = round(_clean_float(row[ctr_col]), 2)
                updated = True
            except ValueError:
                pass

        if updated:
            entry["csvUpdatedAt"] = datetime.now(timezone.utc).isoformat()
            cache[raw_id] = entry
            imported += 1

    save_studio_csv_cache(cache)

    if LATEST_FILE.exists():
        data = json.loads(LATEST_FILE.read_text(encoding="utf-8"))
        merge_studio_csv_into_data(data, cache)
        LATEST_FILE.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")

    return {"importedCount": imported, "totalCached": len(cache)}


def merge_studio_csv_into_data(data: dict[str, Any], csv_cache: dict[str, dict[str, Any]]) -> None:
    videos = data.get("videos", [])
    total_impressions = 0
    weighted_ctr_num = 0.0
    for v in videos:
        vid = v.get("id")
        if vid in csv_cache:
            c = csv_cache[vid]
            if "impressions" in c:
                v["impressions"] = c["impressions"]
            if "ctr" in c:
                v["ctr"] = c["ctr"]
        if v.get("impressions") is not None:
            total_impressions += v["impressions"]
            if v.get("ctr") is not None:
                weighted_ctr_num += v["impressions"] * v["ctr"]

    summary = data.setdefault("summary", {})
    if total_impressions > 0:
        summary["totalImpressions"] = total_impressions
        summary["avgCtr"] = round(weighted_ctr_num / total_impressions, 2)


def analyze_retention(curve: list[dict[str, float]], duration_sec: int) -> dict[str, Any]:
    if not curve or duration_sec <= 0:
        return {"hook30Pct": None, "mid50Pct": None, "end90Pct": None, "biggestDrop": None}

    def interp_at_pct(target_pct: float) -> float | None:
        pts = sorted(curve, key=lambda p: p["t"])
        if not pts:
            return None
        if target_pct <= pts[0]["t"]:
            return pts[0]["watchRatio"]
        if target_pct >= pts[-1]["t"]:
            return pts[-1]["watchRatio"]
        for i in range(len(pts) - 1):
            a, b = pts[i], pts[i + 1]
            if a["t"] <= target_pct <= b["t"]:
                span = (b["t"] - a["t"]) or 1.0
                ratio = (target_pct - a["t"]) / span
                return round(a["watchRatio"] + (b["watchRatio"] - a["watchRatio"]) * ratio, 1)
        return None

    hook_target_sec = min(30.0, duration_sec * 0.5)
    hook30 = interp_at_pct((hook_target_sec / duration_sec) * 100.0)
    mid50 = interp_at_pct(50.0)
    end90 = interp_at_pct(90.0)

    pts = sorted(curve, key=lambda p: p["t"])
    max_drop = 0.0
    drop_info = None
    for i in range(1, len(pts)):
        prev_p, curr_p = pts[i - 1], pts[i]
        if prev_p["t"] < 2.0 or curr_p["t"] > 92.0:
            continue
        drop = round(prev_p["watchRatio"] - curr_p["watchRatio"], 1)
        if drop > max_drop:
            max_drop = drop
            drop_info = {
                "fromPct": prev_p["t"],
                "toPct": curr_p["t"],
                "fromTime": fmt_mmss((prev_p["t"] / 100.0) * duration_sec),
                "toTime": fmt_mmss((curr_p["t"] / 100.0) * duration_sec),
                "dropPoints": drop,
            }

    return {
        "hook30Pct": hook30,
        "hookTargetSec": round(hook_target_sec),
        "mid50Pct": mid50,
        "end90Pct": end90,
        "biggestDrop": drop_info,
    }


def build_launch_race(daily_views: list[dict[str, Any]], published_at: str, max_days: int = 14) -> list[dict[str, Any]]:
    """Build cumulative views from Day 0 to Day N since publish for apple-to-apple episode racing."""
    if not daily_views or not published_at:
        return []
    try:
        pub_date = datetime.fromisoformat(published_at.replace("Z", "+00:00")).date()
    except Exception:
        return []

    by_day: dict[int, int] = {}
    for row in daily_views:
        try:
            d = datetime.fromisoformat(row["date"]).date()
        except Exception:
            continue
        offset = (d - pub_date).days
        if 0 <= offset <= max_days:
            by_day[offset] = row["views"]

    if not by_day:
        return []

    last_day = min(max_days, max(by_day.keys()))
    cum = 0
    out = []
    for day_idx in range(0, last_day + 1):
        cum += by_day.get(day_idx, 0)
        out.append({"day": day_idx, "cumViews": cum, "dayViews": by_day.get(day_idx, 0)})
    return out


def compute_benchmarks_and_insights(videos: list[dict[str, Any]]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    active = [v for v in videos if v["views"] >= 50]
    if not active:
        return {}, []

    med_views = max(1, round(statistics.median([v["views"] for v in active])))
    avp_list = [v["averageViewPercentage"] for v in active if v["averageViewPercentage"] > 0]
    med_avp = round(statistics.median(avp_list), 1) if avp_list else 0.0
    subs_rate_list = [v["subsPer1k"] for v in active if v["subsPer1k"] > 0]
    med_subs1k = round(statistics.median(subs_rate_list), 2) if subs_rate_list else 0.0
    hook_list = [v["retentionMetrics"]["hook30Pct"] for v in active if v["retentionMetrics"].get("hook30Pct")]
    med_hook = round(statistics.median(hook_list), 1) if hook_list else 0.0

    # Stamp multiplier vs channel median onto every video
    for v in videos:
        v["multiplier"] = round(v["views"] / med_views, 2)

    benchmarks = {
        "medianViews": med_views,
        "medianAvp": med_avp,
        "medianSubsPer1k": med_subs1k,
        "medianHook30": med_hook,
    }

    insights: list[dict[str, Any]] = []

    top_views = max(active, key=lambda v: v["views"])
    insights.append({
        "type": "winner",
        "tag": "Top Performer",
        "title": top_views["title"],
        "videoId": top_views["id"],
        "metric": f"{top_views['views']:,} views",
        "detail": f"{round(top_views['views'] / med_views, 1)}x your channel median views.",
    })

    with_hook = [v for v in active if v["retentionMetrics"].get("hook30Pct")]
    if with_hook:
        best_hook = max(with_hook, key=lambda v: v["retentionMetrics"]["hook30Pct"])
        insights.append({
            "type": "hook",
            "tag": "Best 30s Hook",
            "title": best_hook["title"],
            "videoId": best_hook["id"],
            "metric": f"{best_hook['retentionMetrics']['hook30Pct']}% at {best_hook['retentionMetrics']['hookTargetSec']}s",
            "detail": f"Beats channel median hook ({med_hook}%). Study this intro pacing!",
        })

    with_subs = [v for v in active if v["subscribersGained"] >= 5]
    if with_subs:
        best_sub = max(with_subs, key=lambda v: v["subsPer1k"])
        insights.append({
            "type": "subs",
            "tag": "Best Sub Converter",
            "title": best_sub["title"],
            "videoId": best_sub["id"],
            "metric": f"{best_sub['subsPer1k']} subs / 1k views",
            "detail": f"+{best_sub['subscribersGained']:,} subs gained (median is {med_subs1k}/1k).",
        })

    with_drop = [
        v for v in active[:5]
        if v["retentionMetrics"].get("biggestDrop") and v["retentionMetrics"]["biggestDrop"]["dropPoints"] >= 4.0
    ]
    if with_drop:
        worst = max(with_drop, key=lambda v: v["retentionMetrics"]["biggestDrop"]["dropPoints"])
        d = worst["retentionMetrics"]["biggestDrop"]
        insights.append({
            "type": "warn",
            "tag": "Steepest Drop-Off",
            "title": worst["title"],
            "videoId": worst["id"],
            "metric": f"-{d['dropPoints']}% at {d['fromTime']}–{d['toTime']}",
            "detail": "Check what happened at that exact timestamp in the edit.",
        })

    return benchmarks, insights


def build_strategy_brief(
    channel: dict[str, Any],
    summary: dict[str, Any],
    benchmarks: dict[str, Any],
    videos: list[dict[str, Any]],
    comments: list[dict[str, Any]],
    audience: dict[str, Any],
) -> dict[str, Any]:
    """Generate a data-driven Weekly Strategy Brief for Do'ppi Bek."""
    active = [v for v in videos if v["views"] >= 50]
    med_hook = benchmarks.get("medianHook30", 0.0)
    med_avp = benchmarks.get("medianAvp", 0.0)
    med_subs = benchmarks.get("medianSubsPer1k", 0.0)

    def grade(val: float, a_cut: float, b_cut: float, c_cut: float) -> str:
        if val >= a_cut:
            return "A+"
        if val >= b_cut:
            return "A"
        if val >= c_cut:
            return "B"
        return "C"

    scorecard = [
        {
            "label": "30s Hook Power",
            "grade": grade(med_hook, 70, 60, 48) if med_hook else "—",
            "value": f"{med_hook}% median",
            "note": "Elite hooks are 65%+. Keep the first 15s fast and visual.",
        },
        {
            "label": "Retention (AVP)",
            "grade": grade(med_avp, 52, 43, 35) if med_avp else "—",
            "value": f"{med_avp}% median",
            "note": "Strong storytelling holds 45%+ across 5-10 min episodes.",
        },
        {
            "label": "Sub Conversion",
            "grade": grade(med_subs, 5.0, 3.0, 1.5) if med_subs else "—",
            "value": f"{med_subs} / 1k views",
            "note": "Above 3.0 subs per 1k views means strong brand loyalty.",
        },
        {
            "label": "Growth Momentum",
            "grade": grade(summary.get("views28d", 0), 250000, 100000, 25000),
            "value": f"{summary.get('views28d', 0):,} (28d)",
            "note": f"+{summary.get('netSubs28d', 0):,} net subs in the last 28 days.",
        },
    ]

    # Winners vs Underperformers pattern analysis
    by_views = sorted(active, key=lambda v: v["views"], reverse=True)
    winners = by_views[:3]
    laggards = list(reversed(by_views[-3:])) if len(by_views) >= 6 else by_views[3:]

    avg_win_dur = round(sum(v["durationSeconds"] for v in winners) / max(1, len(winners))) if winners else 0
    avg_lag_dur = round(sum(v["durationSeconds"] for v in laggards) / max(1, len(laggards))) if laggards else 0

    wins_notes = []
    if winners:
        wins_notes.append(
            f"Top 3 episodes average {round(sum(v['views'] for v in winners)/len(winners)):,} views "
            f"and {fmt_mmss(avg_win_dur)} runtime."
        )
        top_v = winners[0]
        wins_notes.append(
            f"Biggest breakout: \"{top_v['title']}\" ({top_v['views']:,} views, "
            f"{top_v['retentionMetrics'].get('hook30Pct', '—')}% 30s hook, +{top_v['subscribersGained']:,} subs)."
        )
    top_countries = audience.get("countries", [])[:3]
    if top_countries:
        ct_str = ", ".join(f"{c['code']} ({c['views']:,})" for c in top_countries)
        wins_notes.append(f"Core audience markets (28d): {ct_str}.")

    fix_notes = []
    if laggards and avg_lag_dur:
        fix_notes.append(
            f"Lower-performing videos average {fmt_mmss(avg_lag_dur)} runtime vs {fmt_mmss(avg_win_dur)} for your top hits."
        )
    drops = [
        (v, v["retentionMetrics"]["biggestDrop"])
        for v in active[:6]
        if v.get("retentionMetrics", {}).get("biggestDrop")
    ]
    drops.sort(key=lambda x: x[1]["dropPoints"], reverse=True)
    for v, d in drops[:3]:
        fix_notes.append(
            f"Pacing check on \"{v['title'][:42]}\": -{d['dropPoints']}% viewer drop between {d['fromTime']}–{d['toTime']}."
        )
    if summary.get("avgCtr") is None:
        fix_notes.append("CTR & Impressions not imported yet — drop a Studio CSV once a week to track thumbnail click power.")

    # Ranked Next-Episode Ideas from Uzbek fan comments
    idea_comments = sorted(
        [c for c in comments if c.get("isIdea")],
        key=lambda c: (c["likes"] * 3 + c.get("replies", 0) * 2, c.get("publishedAt", "")),
        reverse=True,
    )[:10]

    ranked_ideas = [
        {
            "rank": idx + 1,
            "text": c["text"],
            "author": c["author"],
            "likes": c["likes"],
            "replies": c.get("replies", 0),
            "sourceVideo": c["videoTitle"],
        }
        for idx, c in enumerate(idea_comments)
    ]

    brief = {
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "scorecard": scorecard,
        "whatsWorking": wins_notes,
        "whatToFix": fix_notes,
        "rankedIdeas": ranked_ideas,
    }

    # Write markdown brief for direct use in workspace planning
    md_lines = [
        f"# {channel.get('title', 'Do`ppi')} — Weekly Strategy Brief",
        f"_Generated: {brief['generatedAt'][:10]} | {summary.get('subscribers', 0):,} subs | {summary.get('totalViews', 0):,} views_",
        "",
        "## Scorecard",
    ]
    for s in scorecard:
        md_lines.append(f"- **{s['label']} ({s['grade']}):** {s['value']} — {s['note']}")
    md_lines.extend(["", "## What's Working"])
    for w in wins_notes:
        md_lines.append(f"- {w}")
    md_lines.extend(["", "## What to Fix Next"])
    for f in fix_notes:
        md_lines.append(f"- {f}")
    md_lines.extend(["", "## Top Audience Episode Requests (From Comments)"])
    for idea in ranked_ideas:
        md_lines.append(f"{idea['rank']}. **\"{idea['text']}\"** — {idea['likes']} likes _(on {idea['sourceVideo']})_")

    STRATEGY_MD_FILE.write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    return brief


def compute_velocity(videos: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute live views gained & views/hour from snapshots.jsonl using summed per-video views."""
    if not SNAPSHOTS_FILE.exists():
        return {"snapshotCount": 0, "windowHours": 0, "channelViewsDelta": 0, "channelSubsDelta": 0, "channelViewsPerHour": 0, "snapshots": [], "videos": []}

    snaps = []
    for line in SNAPSHOTS_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            snaps.append(json.loads(line))
        except Exception:
            continue

    if len(snaps) < 2:
        return {
            "snapshotCount": len(snaps),
            "windowHours": 0,
            "channelViewsDelta": 0,
            "channelSubsDelta": 0,
            "channelViewsPerHour": 0,
            "snapshots": [{"ts": s["ts"], "views": max(s.get("totalViews", 0), sum(s.get("videos", {}).values())), "subs": s.get("subscribers", 0)} for s in snaps[-48:]],
            "videos": [],
        }

    latest = snaps[-1]
    latest_dt = datetime.fromisoformat(latest["ts"])

    base = snaps[0]
    for s in reversed(snaps[:-1]):
        dt = datetime.fromisoformat(s["ts"])
        hrs = (latest_dt - dt).total_seconds() / 3600.0
        base = s
        if hrs >= 0.45:
            break

    base_dt = datetime.fromisoformat(base["ts"])
    window_hrs = max((latest_dt - base_dt).total_seconds() / 3600.0, 0.01)

    vid_meta = {v["id"]: v for v in videos}
    vid_velocity = []
    summed_delta = 0
    for vid, cur_views in latest.get("videos", {}).items():
        prev_views = base.get("videos", {}).get(vid, cur_views)
        delta = max(0, cur_views - prev_views)
        summed_delta += delta
        vph = round(delta / window_hrs, 1)
        m = vid_meta.get(vid, {})
        vid_velocity.append({
            "id": vid,
            "title": m.get("title", vid),
            "thumbnail": m.get("thumbnail", ""),
            "isShort": m.get("isShort", False),
            "currentViews": cur_views,
            "viewsDelta": delta,
            "viewsPerHour": vph,
        })

    vid_velocity.sort(key=lambda x: x["viewsDelta"], reverse=True)

    ch_delta = max(latest.get("totalViews", 0) - base.get("totalViews", 0), summed_delta)
    subs_delta = latest.get("subscribers", 0) - base.get("subscribers", 0)

    return {
        "snapshotCount": len(snaps),
        "windowHours": round(window_hrs, 2),
        "fromTs": base["ts"],
        "toTs": latest["ts"],
        "channelViewsDelta": ch_delta,
        "channelSubsDelta": subs_delta,
        "channelViewsPerHour": round(ch_delta / window_hrs, 1),
        "snapshots": [
            {
                "ts": s["ts"],
                "views": max(s.get("totalViews", 0), sum(s.get("videos", {}).values())),
                "subs": s.get("subscribers", 0),
            }
            for s in snaps[-48:]
        ],
        "videos": vid_velocity[:15],
    }


def load_competitors_list() -> list[str]:
    if not COMPETITORS_FILE.exists():
        return []
    try:
        data = json.loads(COMPETITORS_FILE.read_text(encoding="utf-8"))
        return data.get("handles", [])
    except Exception:
        return []


def save_competitors_list(handles: list[str]) -> None:
    ensure_dirs()
    clean = []
    seen = set()
    for h in handles:
        h = h.strip()
        if not h:
            continue
        if not h.startswith("@"):
            h = "@" + h
        low = h.lower()
        if low not in seen:
            seen.add(low)
            clean.append(h)
    COMPETITORS_FILE.write_text(json.dumps({"handles": clean}, indent=2, ensure_ascii=False), encoding="utf-8")


def fetch_competitor_channel(yt, handle: str) -> dict[str, Any] | None:
    """Fetch public stats + recent 10 videos + outlier scores for a competitor @handle."""
    clean_handle = handle.strip()
    if not clean_handle.startswith("@"):
        clean_handle = "@" + clean_handle

    resp = yt.channels().list(
        part="snippet,statistics,contentDetails",
        forHandle=clean_handle.lstrip("@"),
    ).execute()
    items = resp.get("items", [])
    if not items:
        return None

    ch = items[0]
    snip = ch.get("snippet", {})
    stats = ch.get("statistics", {})
    uploads_id = ch["contentDetails"]["relatedPlaylists"]["uploads"]

    pl = yt.playlistItems().list(part="contentDetails", playlistId=uploads_id, maxResults=12).execute()
    vids = [it["contentDetails"]["videoId"] for it in pl.get("items", [])]
    if not vids:
        return None

    v_resp = yt.videos().list(part="snippet,contentDetails,statistics", id=",".join(vids)).execute()
    vid_list = []
    for v in v_resp.get("items", []):
        vs = v.get("snippet", {})
        vst = v.get("statistics", {})
        dur = parse_iso_duration(v.get("contentDetails", {}).get("duration", ""))
        thumbs = vs.get("thumbnails", {})
        vid_list.append({
            "id": v["id"],
            "title": vs.get("title", ""),
            "publishedAt": vs.get("publishedAt", ""),
            "thumbnail": thumbs.get("medium", {}).get("url") or thumbs.get("default", {}).get("url") or "",
            "durationSeconds": dur,
            "isShort": dur <= 62 or "#shorts" in vs.get("title", "").lower(),
            "views": int(vst.get("viewCount", 0)),
            "likes": int(vst.get("likeCount", 0)),
            "comments": int(vst.get("commentCount", 0)),
            "url": f"https://www.youtube.com/watch?v={v['id']}",
        })

    med = max(1, round(statistics.median([x["views"] for x in vid_list]))) if vid_list else 1
    for x in vid_list:
        x["outlierScore"] = round(x["views"] / med, 2)

    return {
        "handle": clean_handle,
        "id": ch["id"],
        "title": snip.get("title", clean_handle),
        "thumbnail": snip.get("thumbnails", {}).get("default", {}).get("url", ""),
        "subscribers": int(stats.get("subscriberCount", 0)),
        "totalViews": int(stats.get("viewCount", 0)),
        "medianRecentViews": med,
        "videos": vid_list,
    }


def refresh_competitors() -> list[dict[str, Any]]:
    from googleapiclient.discovery import build

    handles = load_competitors_list()
    if not handles:
        results: list[dict[str, Any]] = []
    else:
        creds = get_credentials()
        yt = build("youtube", "v3", credentials=creds)
        results = []
        for h in handles:
            try:
                info = fetch_competitor_channel(yt, h)
                if info:
                    results.append(info)
            except Exception as e:
                print(f"[warn] Competitor {h} failed: {e}", file=sys.stderr)

    if LATEST_FILE.exists():
        data = json.loads(LATEST_FILE.read_text(encoding="utf-8"))
        data["competitors"] = results
        LATEST_FILE.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    return results


def get_credentials():
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow

    ensure_dirs()
    creds = None

    if TOKEN_FILE.exists():
        creds = Credentials.from_authorized_user_file(str(TOKEN_FILE), SCOPES)

    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
            TOKEN_FILE.write_text(creds.to_json(), encoding="utf-8")
            return creds
        except Exception:
            creds = None

    if not creds or not creds.valid:
        if not CLIENT_SECRET_FILE.exists():
            raise FileNotFoundError(f"Missing Google OAuth file: {CLIENT_SECRET_FILE}.")
        flow = InstalledAppFlow.from_client_secrets_file(str(CLIENT_SECRET_FILE), SCOPES)
        creds = flow.run_local_server(
            port=8766,
            prompt="consent",
            authorization_prompt_message="AUTH_URL: {url}",
            success_message="Authorized! You can close this tab and return to the Do'ppi Analytics Dashboard.",
            open_browser=True,
        )
        TOKEN_FILE.write_text(creds.to_json(), encoding="utf-8")

    return creds


def sync_youtube(max_videos: int = 100) -> dict[str, Any]:
    from googleapiclient.discovery import build

    ensure_dirs()
    creds = get_credentials()

    yt = build("youtube", "v3", credentials=creds)
    yta = build("youtubeAnalytics", "v2", credentials=creds)

    # 1. Channel info
    ch_resp = yt.channels().list(part="snippet,statistics,contentDetails", mine=True).execute()
    items = ch_resp.get("items", [])
    if not items:
        raise RuntimeError("No YouTube channel found for the signed-in Google account.")

    ch = items[0]
    ch_snippet = ch.get("snippet", {})
    ch_stats = ch.get("statistics", {})
    uploads_playlist_id = ch["contentDetails"]["relatedPlaylists"]["uploads"]

    channel_info = {
        "id": ch["id"],
        "title": ch_snippet.get("title", ""),
        "customUrl": ch_snippet.get("customUrl", ""),
        "thumbnail": (
            ch_snippet.get("thumbnails", {}).get("medium", {}).get("url")
            or ch_snippet.get("thumbnails", {}).get("default", {}).get("url")
            or ""
        ),
        "publishedAt": ch_snippet.get("publishedAt", ""),
        "subscribers": int(ch_stats.get("subscriberCount", 0)),
        "totalViews": int(ch_stats.get("viewCount", 0)),
        "videoCount": int(ch_stats.get("videoCount", 0)),
    }

    # 2. Uploaded video IDs
    video_ids: list[str] = []
    next_page = None
    while len(video_ids) < max_videos:
        pl_resp = yt.playlistItems().list(
            part="contentDetails",
            playlistId=uploads_playlist_id,
            maxResults=min(50, max_videos - len(video_ids)),
            pageToken=next_page,
        ).execute()
        for it in pl_resp.get("items", []):
            video_ids.append(it["contentDetails"]["videoId"])
        next_page = pl_resp.get("nextPageToken")
        if not next_page:
            break

    # 3. Video metadata + live public stats
    videos_map: dict[str, dict[str, Any]] = {}
    for i in range(0, len(video_ids), 50):
        chunk = video_ids[i : i + 50]
        v_resp = yt.videos().list(
            part="snippet,contentDetails,statistics,status",
            id=",".join(chunk),
        ).execute()
        for v in v_resp.get("items", []):
            vid = v["id"]
            snip = v.get("snippet", {})
            stats = v.get("statistics", {})
            cd = v.get("contentDetails", {})
            status = v.get("status", {})
            dur_sec = parse_iso_duration(cd.get("duration", ""))
            title = snip.get("title", "")
            thumbs = snip.get("thumbnails", {})
            thumb_url = (
                thumbs.get("medium", {}).get("url")
                or thumbs.get("high", {}).get("url")
                or thumbs.get("default", {}).get("url")
                or ""
            )
            videos_map[vid] = {
                "id": vid,
                "title": title,
                "publishedAt": snip.get("publishedAt", ""),
                "thumbnail": thumb_url,
                "privacyStatus": status.get("privacyStatus", "public"),
                "durationSeconds": dur_sec,
                "isShort": dur_sec <= 62 or "#shorts" in title.lower(),
                "views": int(stats.get("viewCount", 0)),
                "likes": int(stats.get("likeCount", 0)),
                "comments": int(stats.get("commentCount", 0)),
                "shares": 0,
                "estimatedMinutesWatched": 0.0,
                "averageViewDuration": 0.0,
                "averageViewPercentage": 0.0,
                "subscribersGained": 0,
                "subscribersLost": 0,
                "subsPer1k": 0.0,
                "likeRatePct": 0.0,
                "commentRatePct": 0.0,
                "multiplier": 1.0,
                "impressions": None,
                "ctr": None,
                "retention": [],
                "retentionMetrics": {},
                "dailyViews": [],
                "launchRace": [],
                "trafficSources": [],
                "url": f"https://www.youtube.com/watch?v={vid}",
            }

    today = datetime.now(timezone.utc).date()
    start_90 = (today - timedelta(days=90)).isoformat()
    start_28 = (today - timedelta(days=28)).isoformat()
    start_lifetime = channel_info["publishedAt"][:10] if channel_info["publishedAt"] else "2020-01-01"
    end_date = today.isoformat()

    # 4. Daily channel series (last 90d)
    daily_series: list[dict[str, Any]] = []
    try:
        resp = yta.reports().query(
            ids="channel==MINE",
            startDate=start_90,
            endDate=end_date,
            metrics="views,estimatedMinutesWatched,averageViewDuration,subscribersGained,subscribersLost,likes,comments,shares",
            dimensions="day",
            sort="day",
        ).execute()
        for r in resp.get("rows", []):
            daily_series.append({
                "date": r[0],
                "views": int(r[1]),
                "estimatedMinutesWatched": round(float(r[2]), 1),
                "averageViewDuration": round(float(r[3]), 1),
                "subscribersGained": int(r[4]),
                "subscribersLost": int(r[5]),
                "netSubscribers": int(r[4]) - int(r[5]),
                "likes": int(r[6]),
                "comments": int(r[7]),
                "shares": int(r[8]),
            })
    except Exception as e:
        print(f"[warn] Daily analytics failed: {e}", file=sys.stderr)

    # 5. Channel Traffic Sources (28d)
    traffic_sources: list[dict[str, Any]] = []
    try:
        resp = yta.reports().query(
            ids="channel==MINE",
            startDate=start_28,
            endDate=end_date,
            metrics="views,estimatedMinutesWatched",
            dimensions="insightTrafficSourceType",
            sort="-views",
        ).execute()
        for r in resp.get("rows", []):
            traffic_sources.append({
                "source": r[0],
                "views": int(r[1]),
                "estimatedMinutesWatched": round(float(r[2]), 1),
            })
    except Exception as e:
        print(f"[warn] Traffic sources failed: {e}", file=sys.stderr)

    # 6. Audience Analytics (28d)
    audience: dict[str, Any] = {"countries": [], "demographics": [], "devices": [], "subscribedStatus": []}
    try:
        for r in yta.reports().query(
            ids="channel==MINE", startDate=start_28, endDate=end_date,
            metrics="views,estimatedMinutesWatched,averageViewPercentage",
            dimensions="country", sort="-views", maxResults=15,
        ).execute().get("rows", []):
            audience["countries"].append({
                "code": r[0], "views": int(r[1]),
                "watchHours": round(float(r[2]) / 60.0, 1), "avgViewPct": round(float(r[3]), 1),
            })
    except Exception:
        pass

    try:
        for r in yta.reports().query(
            ids="channel==MINE", startDate=start_28, endDate=end_date,
            metrics="viewerPercentage", dimensions="ageGroup,gender", sort="ageGroup",
        ).execute().get("rows", []):
            audience["demographics"].append({"ageGroup": r[0], "gender": r[1], "pct": round(float(r[2]), 1)})
    except Exception:
        pass

    try:
        for r in yta.reports().query(
            ids="channel==MINE", startDate=start_28, endDate=end_date,
            metrics="views,estimatedMinutesWatched", dimensions="deviceType", sort="-views",
        ).execute().get("rows", []):
            audience["devices"].append({"device": r[0], "views": int(r[1]), "watchHours": round(float(r[2]) / 60.0, 1)})
    except Exception:
        pass

    try:
        for r in yta.reports().query(
            ids="channel==MINE", startDate=start_28, endDate=end_date,
            metrics="views,estimatedMinutesWatched", dimensions="subscribedStatus", sort="-views",
        ).execute().get("rows", []):
            audience["subscribedStatus"].append({"status": r[0], "views": int(r[1]), "watchHours": round(float(r[2]) / 60.0, 1)})
    except Exception:
        pass

    # 7. Per-video lifetime analytics
    try:
        for r in yta.reports().query(
            ids="channel==MINE", startDate=start_lifetime, endDate=end_date,
            metrics="views,estimatedMinutesWatched,averageViewDuration,averageViewPercentage,subscribersGained,subscribersLost,likes,comments,shares",
            dimensions="video", sort="-views", maxResults=200,
        ).execute().get("rows", []):
            vid = r[0]
            if vid in videos_map:
                v = videos_map[vid]
                v["views"] = max(v["views"], int(r[1]))
                v["estimatedMinutesWatched"] = round(float(r[2]), 1)
                v["averageViewDuration"] = round(float(r[3]), 1)
                v["averageViewPercentage"] = round(float(r[4]), 1)
                v["subscribersGained"] = int(r[5])
                v["subscribersLost"] = int(r[6])
                v["shares"] = int(r[9])
    except Exception as e:
        print(f"[warn] Per-video analytics failed: {e}", file=sys.stderr)

    for v in videos_map.values():
        vw = max(1, v["views"])
        v["subsPer1k"] = round((v["subscribersGained"] / vw) * 1000.0, 2) if v["views"] > 0 else 0.0
        v["likeRatePct"] = round((v["likes"] / vw) * 100.0, 2) if v["views"] > 0 else 0.0
        v["commentRatePct"] = round((v["comments"] / vw) * 100.0, 2) if v["views"] > 0 else 0.0

    # 8. Deep per-video queries (Retention, Daily Views + Launch Race, Traffic Sources)
    recent_vids = sorted(videos_map.values(), key=lambda x: x["publishedAt"], reverse=True)[:20]
    for v in recent_vids:
        vid = v["id"]
        try:
            curve = [
                {"t": round(float(r[0]) * 100, 1), "watchRatio": round(float(r[1]) * 100, 1), "relative": round(float(r[2]) * 100, 1)}
                for r in yta.reports().query(
                    ids="channel==MINE", startDate=start_lifetime, endDate=end_date,
                    metrics="audienceWatchRatio,relativeRetentionPerformance",
                    dimensions="elapsedVideoTimeRatio", filters=f"video=={vid};audienceType==ORGANIC",
                    sort="elapsedVideoTimeRatio",
                ).execute().get("rows", [])
            ]
            v["retention"] = curve
            v["retentionMetrics"] = analyze_retention(curve, v["durationSeconds"])
        except Exception:
            v["retention"] = []
            v["retentionMetrics"] = {}

        try:
            dv = [
                {"date": r[0], "views": int(r[1]), "watchHours": round(float(r[2]) / 60.0, 2)}
                for r in yta.reports().query(
                    ids="channel==MINE", startDate=start_lifetime, endDate=end_date,
                    metrics="views,estimatedMinutesWatched", dimensions="day",
                    filters=f"video=={vid}", sort="day",
                ).execute().get("rows", [])
            ]
            v["dailyViews"] = dv[-28:]
            v["launchRace"] = build_launch_race(dv, v["publishedAt"], max_days=14)
        except Exception:
            v["dailyViews"] = []
            v["launchRace"] = []

        try:
            v["trafficSources"] = [
                {"source": r[0], "views": int(r[1])}
                for r in yta.reports().query(
                    ids="channel==MINE", startDate=start_lifetime, endDate=end_date,
                    metrics="views", dimensions="insightTrafficSourceType",
                    filters=f"video=={vid}", sort="-views",
                ).execute().get("rows", [])
            ]
        except Exception:
            v["trafficSources"] = []

    # 9. Comments & Episode Idea Miner (top comments across up to 12 recent videos)
    comments_list: list[dict[str, Any]] = []
    for v in recent_vids[:12]:
        if v["comments"] <= 0:
            continue
        try:
            cm_resp = yt.commentThreads().list(
                part="snippet",
                videoId=v["id"],
                order="relevance",
                maxResults=25,
                textFormat="plainText",
            ).execute()
            for it in cm_resp.get("items", []):
                top = it["snippet"]["topLevelComment"]["snippet"]
                txt = (top.get("textDisplay") or "").strip()
                if not txt:
                    continue
                comments_list.append({
                    "id": it["id"],
                    "videoId": v["id"],
                    "videoTitle": v["title"],
                    "author": top.get("authorDisplayName", ""),
                    "authorAvatar": top.get("authorProfileImageUrl", ""),
                    "text": txt,
                    "likes": int(top.get("likeCount", 0)),
                    "replies": int(it["snippet"].get("totalReplyCount", 0)),
                    "publishedAt": top.get("publishedAt", ""),
                    "isIdea": is_idea_comment(txt),
                })
        except Exception:
            continue

    comments_list.sort(key=lambda c: (c["likes"], c["publishedAt"]), reverse=True)

    # 10. Competitor channels (if configured)
    competitors: list[dict[str, Any]] = []
    for h in load_competitors_list():
        try:
            info = fetch_competitor_channel(yt, h)
            if info:
                competitors.append(info)
        except Exception:
            continue

    videos_list = sorted(videos_map.values(), key=lambda x: x["publishedAt"], reverse=True)

    last28 = daily_series[-28:] if len(daily_series) >= 28 else daily_series
    views_28d = sum(d["views"] for d in last28)
    watch_hrs_28d = round(sum(d["estimatedMinutesWatched"] for d in last28) / 60.0, 1)
    subs_net_28d = sum(d["netSubscribers"] for d in last28)
    total_watch_hrs = round(sum(v["estimatedMinutesWatched"] for v in videos_list) / 60.0, 1)
    avp_vals = [v["averageViewPercentage"] for v in videos_list if v["averageViewPercentage"] > 0]
    avg_avp = round(sum(avp_vals) / len(avp_vals), 1) if avp_vals else 0.0

    benchmarks, insights = compute_benchmarks_and_insights(videos_list)
    summary_obj = {
        "subscribers": channel_info["subscribers"],
        "totalViews": max(channel_info["totalViews"], sum(v["views"] for v in videos_list)),
        "totalWatchHours": total_watch_hrs,
        "avgRetentionPct": avg_avp,
        "views28d": views_28d,
        "watchHours28d": watch_hrs_28d,
        "netSubs28d": subs_net_28d,
        "totalImpressions": None,
        "avgCtr": None,
    }

    synced_at = datetime.now(timezone.utc).isoformat()
    snap = {
        "ts": synced_at,
        "subscribers": channel_info["subscribers"],
        "totalViews": summary_obj["totalViews"],
        "videos": {v["id"]: v["views"] for v in videos_list[:30]},
    }
    with SNAPSHOTS_FILE.open("a", encoding="utf-8") as f:
        f.write(json.dumps(snap) + "\n")

    velocity = compute_velocity(videos_list)

    payload: dict[str, Any] = {
        "version": 4,
        "syncedAt": synced_at,
        "isDemo": False,
        "channel": channel_info,
        "summary": summary_obj,
        "benchmarks": benchmarks,
        "insights": insights,
        "daily": daily_series,
        "trafficSources": traffic_sources,
        "audience": audience,
        "velocity": velocity,
        "comments": comments_list[:200],
        "competitors": competitors,
        "videos": videos_list,
    }

    csv_cache = load_studio_csv_cache()
    if csv_cache:
        merge_studio_csv_into_data(payload, csv_cache)

    payload["strategy"] = build_strategy_brief(
        channel_info, payload["summary"], benchmarks, videos_list, comments_list, audience
    )

    LATEST_FILE.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    return payload


if __name__ == "__main__":
    data = sync_youtube()
    ch = data["channel"]
    idea_count = sum(1 for c in data["comments"] if c["isIdea"])
    print(
        f"Synced v3 {ch['title']}: {ch['subscribers']:,} subs | "
        f"{data['summary']['totalViews']:,} views | {len(data['videos'])} videos | "
        f"{len(data['comments'])} comments ({idea_count} episode ideas) -> {LATEST_FILE}"
    )

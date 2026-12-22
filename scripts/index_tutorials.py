#!/usr/bin/env python3
"""YouTube tutorial indexer for SwAssist tutorials.json feed."""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
import unicodedata
import urllib.parse
import urllib.request

YT_API_BASE = "https://www.googleapis.com/youtube/v3"
ROOT_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = Path(__file__).resolve().parent / "config.json"
OUTPUT_PATH = ROOT_DIR / "tutorials.json"

ADVANCED_TERMS = (
    "advanced",
    "custom block",
    "java",
    "kotlin",
    "recyclerview",
    "retrofit",
    "viewmodel",
    "coroutine",
    "room",
    "ndk",
)

CORE_TUTORIAL_TERMS = ("pro", "tutorial", "block", "guide")

NON_ENGLISH_LATIN_TERMS = (
    "kaise",
    "banaye",
    "kya",
    "hindi",
    "urdu",
    "bangla",
    "bengali",
    "diye",
    "cara",
    "membuat",
    "indonesia",
    "aula",
    "como hacer",
    "español",
    "portugues",
)


def is_non_english(title: str, description: str, default_lang: str, default_audio_lang: str) -> bool:
    for lang in (default_lang, default_audio_lang):
        code = (lang or "").strip().lower()
        if code and not code.startswith("en"):
            return True

    text = f"{title}\n{description[:200]}"
    for ch in text:
        if ch.isalpha() and ord(ch) > 127:
            name = unicodedata.name(ch, "")
            if "LATIN" not in name:
                return True

    text_l = text.lower()
    return any(re.search(rf"\b{re.escape(term)}\b", text_l) for term in NON_ENGLISH_LATIN_TERMS)


def parse_iso_duration(duration_str: str) -> int:
    """Convert ISO 8601 duration (e.g. PT8M42S) to total seconds."""
    if not duration_str:
        return 0
    match = re.match(r"^PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?$", duration_str)
    if not match:
        return 0
    hours = int(match.group(1) or 0)
    minutes = int(match.group(2) or 0)
    seconds = int(match.group(3) or 0)
    return hours * 3600 + minutes * 60 + seconds


def format_duration(total_seconds: int) -> str:
    """Format seconds as MM:SS or H:MM:SS."""
    if total_seconds <= 0:
        return "00:00"
    hours, rem = divmod(total_seconds, 3600)
    minutes, seconds = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    return f"{minutes:02d}:{seconds:02d}"


def parse_published_at(published_at: str) -> datetime | None:
    if not published_at:
        return None
    try:
        return datetime.fromisoformat(published_at.replace("Z", "+00:00"))
    except ValueError:
        return None


def age_in_days(published_at: str, now: datetime) -> int | None:
    dt = parse_published_at(published_at)
    if dt is None:
        return None
    return max(0, (now - dt).days)


def extract_trusted_channel_ids(config: dict) -> set[str]:
    ids = set()
    for entry in config.get("trustedChannels", []):
        if isinstance(entry, dict):
            cid = (entry.get("channelId") or "").strip()
        else:
            cid = str(entry).strip()
        if cid:
            ids.add(cid)
    return ids


def infer_filter(title: str, description: str) -> str:
    text = f"{title} {description}".lower()
    return "advanced" if any(term in text for term in ADVANCED_TERMS) else "beginner"


def has_sketchware_mention(title: str, description: str, tags: list[str]) -> bool:
    haystack = " ".join([title, description, *tags]).lower()
    return "sketchware" in haystack


def is_blocked(
    title: str,
    description: str,
    tags: list[str],
    duration_seconds: int,
    view_count: int,
    live_broadcast_content: str,
    days_old: int | None,
    config: dict,
) -> bool:
    if live_broadcast_content and live_broadcast_content != "none":
        return True
    if duration_seconds < config.get("minDurationSeconds", 90):
        return True
    if not has_sketchware_mention(title, description, tags):
        return True
    min_views = config.get("minViewsOlderThan7Days", 50)
    if days_old is not None and days_old > 7 and view_count < min_views:
        return True

    haystack = f"{title}\n{description}".lower()
    for term in config.get("blocklistTerms", []):
        needle = term.lower().strip()
        if not needle:
            continue
        if needle[0].isalnum() and needle[-1].isalnum():
            if re.search(rf"\b{re.escape(needle)}\b", haystack):
                return True
        elif needle in haystack:
            return True
    return False


def compute_score(
    title: str,
    description: str,
    tags: list[str],
    duration_seconds: int,
    view_count: int,
    like_count: int,
    is_trusted: bool,
    days_old: int | None,
    bonus_topics: list[str],
    default_lang: str = "",
    default_audio_lang: str = "",
) -> tuple[int, dict[str, int]]:
    trusted_pts = 12 if is_trusted else 0

    if days_old is None:
        recency_pts = 0
    elif days_old <= 7:
        recency_pts = 35
    elif days_old <= 30:
        recency_pts = 30
    elif days_old <= 90:
        recency_pts = 24
    elif days_old <= 365:
        recency_pts = 18
    elif days_old <= 730:
        recency_pts = 13
    elif days_old <= 1095:
        recency_pts = 8
    elif days_old <= 1825:
        recency_pts = 4
    else:
        recency_pts = 0

    title_l = title.lower()
    desc_l = description.lower()
    tags_l = " ".join(tags).lower()
    combined_l = f"{title_l}\n{desc_l}\n{tags_l}"

    relevance_pts = 0
    if "sketchware" in title_l:
        relevance_pts += 12
    elif "sketchware" in desc_l or "sketchware" in tags_l:
        relevance_pts += 6

    if any(term in title_l or term in desc_l for term in CORE_TUTORIAL_TERMS):
        relevance_pts += 6

    topic_pts = 0
    for topic in bonus_topics:
        if topic.lower() in combined_l:
            topic_pts += 6
    relevance_pts += min(topic_pts, 12)
    relevance_pts = min(relevance_pts, 30)

    engagement_pts = 0
    if 180 <= duration_seconds <= 1800:
        engagement_pts += 7

    if view_count >= 5000:
        engagement_pts += 9
    elif view_count >= 1000:
        engagement_pts += 6
    elif view_count >= 300:
        engagement_pts += 3

    if like_count >= 100:
        engagement_pts += 7
    elif like_count >= 25:
        engagement_pts += 4
    elif like_count >= 5:
        engagement_pts += 2
    engagement_pts = min(engagement_pts, 23)

    language_pts = -15 if is_non_english(title, description, default_lang, default_audio_lang) else 0

    total = max(0, min(trusted_pts + recency_pts + relevance_pts + engagement_pts + language_pts, 100))
    breakdown = {
        "trusted": trusted_pts,
        "recency": recency_pts,
        "relevance": relevance_pts,
        "engagement": engagement_pts,
        "language": language_pts,
    }
    return total, breakdown


def yt_get(endpoint: str, params: dict, api_key: str) -> dict:
    query = dict(params)
    query["key"] = api_key
    url = f"{YT_API_BASE}/{endpoint}?{urllib.parse.urlencode(query)}"
    req = urllib.request.Request(url, headers={"User-Agent": "SwAssist-Indexer/1.0"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_candidates(config: dict, api_key: str) -> dict[str, str]:
    candidates: dict[str, str] = {}
    channel_limit = min(int(config.get("maxResultsPerChannel", 20)), 50)
    query_limit = min(int(config.get("maxResultsPerQuery", 50)), 50)

    for channel_id in sorted(extract_trusted_channel_ids(config)):
        data = yt_get(
            "search",
            {
                "part": "snippet",
                "channelId": channel_id,
                "q": "sketchware",
                "type": "video",
                "order": "date",
                "maxResults": channel_limit,
                "videoEmbeddable": "true",
            },
            api_key,
        )
        for item in data.get("items", []):
            vid = item.get("id", {}).get("videoId")
            if vid:
                candidates[vid] = "trusted_channel"

    for keyword in config.get("searchKeywords", []):
        data = yt_get(
            "search",
            {
                "part": "snippet",
                "q": keyword,
                "type": "video",
                "order": "relevance",
                "maxResults": query_limit,
                "videoEmbeddable": "true",
            },
            api_key,
        )
        for item in data.get("items", []):
            vid = item.get("id", {}).get("videoId")
            if vid and vid not in candidates:
                candidates[vid] = "keyword_search"

    return candidates


def fetch_video_details(video_ids: list[str], api_key: str) -> list[dict]:
    items: list[dict] = []
    for idx in range(0, len(video_ids), 50):
        batch = video_ids[idx : idx + 50]
        data = yt_get(
            "videos",
            {
                "part": "snippet,contentDetails,statistics",
                "id": ",".join(batch),
            },
            api_key,
        )
        items.extend(data.get("items", []))
    return items


def resolve_thumbnail_url(vid: str, snippet: dict) -> str:
    thumbs = snippet.get("thumbnails") or {}
    for key in ("high", "medium", "default"):
        url = (thumbs.get(key) or {}).get("url")
        if url:
            return url
    return f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"


def process_videos(
    raw_items: list[dict],
    discovery_map: dict[str, str],
    config: dict,
    now: datetime | None = None,
) -> list[dict]:
    ref_now = now or datetime.now(timezone.utc)
    min_score = config.get("minScore", 40)
    max_items = config.get("maxItems", 200)
    max_per_channel = config.get("maxPerChannel", 15)
    trusted_ids = extract_trusted_channel_ids(config)
    bonus_topics = config.get("bonusTopics", ["firebase", "admob", "unity ads"])
    dedup: dict[str, dict] = {}

    for item in raw_items:
        vid = item.get("id")
        if not vid:
            continue
        snippet = item.get("snippet", {})
        content_details = item.get("contentDetails", {})
        stats = item.get("statistics", {})

        title = (snippet.get("title") or "").strip()
        description = (snippet.get("description") or "").strip()
        tags = [str(t) for t in (snippet.get("tags") or [])]
        author = (snippet.get("channelTitle") or "").strip()
        channel_id = (snippet.get("channelId") or "").strip()
        published_at = snippet.get("publishedAt") or ""
        live_status = (snippet.get("liveBroadcastContent") or "none").lower()
        default_lang = snippet.get("defaultLanguage") or ""
        default_audio_lang = snippet.get("defaultAudioLanguage") or ""

        duration_seconds = parse_iso_duration(content_details.get("duration", ""))
        view_count = int(stats.get("viewCount") or 0)
        like_count = int(stats.get("likeCount") or 0)
        days_old = age_in_days(published_at, ref_now)

        if not title or is_blocked(
            title=title,
            description=description,
            tags=tags,
            duration_seconds=duration_seconds,
            view_count=view_count,
            live_broadcast_content=live_status,
            days_old=days_old,
            config=config,
        ):
            continue

        is_trusted = channel_id in trusted_ids or discovery_map.get(vid) == "trusted_channel"
        discovery_method = "trusted_channel" if is_trusted else discovery_map.get(vid, "keyword_search")

        score, breakdown = compute_score(
            title=title,
            description=description,
            tags=tags,
            duration_seconds=duration_seconds,
            view_count=view_count,
            like_count=like_count,
            is_trusted=is_trusted,
            days_old=days_old,
            bonus_topics=bonus_topics,
            default_lang=default_lang,
            default_audio_lang=default_audio_lang,
        )
        if score < min_score:
            continue

        entry = {
            "videoId": vid,
            "title": title,
            "description": description[:400],
            "url": f"https://www.youtube.com/watch?v={vid}",
            "thumbnailUrl": resolve_thumbnail_url(vid, snippet),
            "type": "video",
            "filter": infer_filter(title, description),
            "duration": format_duration(duration_seconds),
            "durationSeconds": duration_seconds,
            "author": author,
            "channelId": channel_id,
            "isTrustedChannel": is_trusted,
            "sourceType": "youtube_indexed",
            "discoveryMethod": discovery_method,
            "score": score,
            "scoreBreakdown": breakdown,
            "publishedAt": published_at,
        }

        existing = dedup.get(vid)
        if existing is None or entry["score"] > existing["score"]:
            dedup[vid] = entry

    ranked = sorted(
        dedup.values(),
        key=lambda x: (x["score"], x["publishedAt"]),
        reverse=True,
    )

    if max_per_channel > 0:
        capped: list[dict] = []
        channel_counts: dict[str, int] = {}
        for entry in ranked:
            ch_key = entry["channelId"] or entry["author"] or entry["videoId"]
            count = channel_counts.get(ch_key, 0)
            if count < max_per_channel:
                capped.append(entry)
                channel_counts[ch_key] = count + 1
        ranked = capped

    return ranked[:max_items]


def run_self_test(config: dict) -> None:
    ref_now = datetime(2026, 12, 22, 0, 0, 0, tzinfo=timezone.utc)
    sample = [
        {
            "id": "trusted_recent_topic",
            "snippet": {
                "title": "Sketchware Pro Firebase & AdMob Setup Guide",
                "description": "Complete step-by-step tutorial",
                "tags": ["sketchware pro", "firebase", "admob"],
                "channelTitle": "Sketchware Help",
                "channelId": "UCHV-AIY0BUHlKqRAZTqxSqw",
                "publishedAt": "2026-12-20T10:00:00Z",
                "liveBroadcastContent": "none",
            },
            "contentDetails": {"duration": "PT8M42S"},
            "statistics": {"viewCount": "1200", "likeCount": "110"},
        },
        {
            "id": "missing_sketchware",
            "snippet": {
                "title": "Android Studio Firebase Tutorial",
                "description": "No mention of target app",
                "tags": ["android", "firebase"],
                "channelTitle": "Sketchware Help",
                "channelId": "UCHV-AIY0BUHlKqRAZTqxSqw",
                "publishedAt": "2026-12-20T10:00:00Z",
                "liveBroadcastContent": "none",
            },
            "contentDetails": {"duration": "PT8M42S"},
            "statistics": {"viewCount": "5000", "likeCount": "300"},
        },
        {
            "id": "short_1",
            "snippet": {
                "title": "Sketchware Pro #shorts",
                "description": "Quick clip",
                "channelTitle": "SW Creator",
                "channelId": "UC_other",
                "publishedAt": "2026-12-21T10:00:00Z",
                "liveBroadcastContent": "none",
            },
            "contentDetails": {"duration": "PT45S"},
            "statistics": {"viewCount": "5000", "likeCount": "200"},
        },
        {
            "id": "upcoming_live",
            "snippet": {
                "title": "Sketchware Pro Live Q&A",
                "description": "Sketchware tutorial",
                "channelTitle": "SW Creator",
                "channelId": "UC_other",
                "publishedAt": "2026-12-21T10:00:00Z",
                "liveBroadcastContent": "upcoming",
            },
            "contentDetails": {"duration": "PT10M0S"},
            "statistics": {"viewCount": "100", "likeCount": "10"},
        },
    ]
    out = process_videos(sample, {}, config, now=ref_now)
    assert len(out) == 1 and out[0]["videoId"] == "trusted_recent_topic", f"Unexpected output: {out}"
    b = out[0]["scoreBreakdown"]
    assert b["trusted"] == 12 and b["recency"] == 35 and b["relevance"] == 30 and b["engagement"] == 20 and b["language"] == 0
    assert out[0]["score"] == 97
    assert out[0]["isTrustedChannel"] is True
    assert out[0]["thumbnailUrl"].endswith("/hqdefault.jpg")

    _, b2y = compute_score("Sketchware Pro Guide", "", [], 300, 500, 30, False, 500, [])
    _, b4y = compute_score("Sketchware Pro Guide", "", [], 300, 500, 30, False, 1400, [])
    _, b6y = compute_score("Sketchware Pro Guide", "", [], 300, 500, 30, False, 2200, [])
    assert b2y["recency"] == 13 and b4y["recency"] == 4 and b6y["recency"] == 0
    _, b_hi = compute_score("Sketchware Pro Tutorial Hindi", "", [], 300, 500, 30, False, 10, [], default_audio_lang="hi")
    assert b_hi["language"] == -15
    print("Self-test passed:", json.dumps(out[0], indent=2))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--self-test", action="store_true", help="Run offline filter/scoring test")
    args = parser.parse_args()

    config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    if args.self_test:
        run_self_test(config)
        return 0

    api_key = os.environ.get("YT_API_KEY", "").strip()
    if not api_key:
        print("YT_API_KEY is not set; skipping live YouTube fetch.", file=sys.stderr)
        return 1

    discovery_map = fetch_candidates(config, api_key)
    raw_items = fetch_video_details(list(discovery_map.keys()), api_key)
    tutorials = process_videos(raw_items, discovery_map, config)

    payload = {
        "version": 1,
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "count": len(tutorials),
        "tutorials": tutorials,
    }
    OUTPUT_PATH.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {len(tutorials)} tutorials to {OUTPUT_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

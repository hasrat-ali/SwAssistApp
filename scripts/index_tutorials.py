#!/usr/bin/env python3
"""YouTube tutorial indexer for SwAssist tutorials.json feed."""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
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


def infer_filter(title: str, description: str) -> str:
    text = f"{title} {description}".lower()
    return "advanced" if any(term in text for term in ADVANCED_TERMS) else "beginner"


def is_blocked(title: str, description: str, duration_seconds: int, config: dict) -> bool:
    if duration_seconds < config.get("minDurationSeconds", 90):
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
    duration_seconds: int,
    view_count: int,
    discovery_method: str,
) -> int:
    score = 40 if discovery_method == "trusted_channel" else 20
    title_l = title.lower()
    desc_l = description.lower()

    if "sketchware" in title_l:
        score += 25
    elif "sketchware" in desc_l:
        score += 10

    if any(k in title_l for k in ("pro", "tutorial", "block", "firebase", "guide")):
        score += 15

    if 180 <= duration_seconds <= 1800:
        score += 10

    if view_count >= 500:
        score += 10

    return min(score, 100)


def yt_get(endpoint: str, params: dict, api_key: str) -> dict:
    query = dict(params)
    query["key"] = api_key
    url = f"{YT_API_BASE}/{endpoint}?{urllib.parse.urlencode(query)}"
    req = urllib.request.Request(url, headers={"User-Agent": "SwAssist-Indexer/1.0"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_candidates(config: dict, api_key: str) -> dict:
    candidates = {}

    for channel_id in config.get("trustedChannels", []):
        data = yt_get(
            "search",
            {
                "part": "snippet",
                "channelId": channel_id,
                "type": "video",
                "order": "date",
                "maxResults": 25,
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
                "maxResults": 25,
                "videoEmbeddable": "true",
            },
            api_key,
        )
        for item in data.get("items", []):
            vid = item.get("id", {}).get("videoId")
            if vid and vid not in candidates:
                candidates[vid] = "keyword_search"

    return candidates


def fetch_video_details(video_ids: list, api_key: str) -> list:
    items = []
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


def process_videos(raw_items: list, discovery_map: dict, config: dict) -> list:
    min_score = config.get("minScore", 40)
    max_items = config.get("maxItems", 200)
    dedup = {}

    for item in raw_items:
        vid = item.get("id")
        if not vid:
            continue
        snippet = item.get("snippet", {})
        content_details = item.get("contentDetails", {})
        stats = item.get("statistics", {})

        title = (snippet.get("title") or "").strip()
        description = (snippet.get("description") or "").strip()
        author = (snippet.get("channelTitle") or "").strip()
        published_at = snippet.get("publishedAt") or ""
        duration_seconds = parse_iso_duration(content_details.get("duration", ""))
        view_count = int(stats.get("viewCount") or 0)
        discovery_method = discovery_map.get(vid, "keyword_search")

        if not title or is_blocked(title, description, duration_seconds, config):
            continue

        score = compute_score(
            title=title,
            description=description,
            duration_seconds=duration_seconds,
            view_count=view_count,
            discovery_method=discovery_method,
        )
        if score < min_score:
            continue

        entry = {
            "videoId": vid,
            "title": title,
            "description": description[:400],
            "url": f"https://www.youtube.com/watch?v={vid}",
            "type": "video",
            "filter": infer_filter(title, description),
            "duration": format_duration(duration_seconds),
            "durationSeconds": duration_seconds,
            "author": author,
            "sourceType": "youtube_indexed",
            "discoveryMethod": discovery_method,
            "score": score,
            "publishedAt": published_at,
        }

        existing = dedup.get(vid)
        if existing is None or entry["score"] > existing["score"]:
            dedup[vid] = entry

    results = sorted(
        dedup.values(),
        key=lambda x: (x["score"], x["publishedAt"]),
        reverse=True,
    )
    return results[:max_items]


def run_self_test(config: dict) -> None:
    sample = [
        {
            "id": "valid_1",
            "snippet": {
                "title": "Sketchware Pro Firebase Auth Tutorial",
                "description": "Step by step guide for beginners",
                "channelTitle": "SW Creator",
                "publishedAt": "2026-12-01T10:00:00Z",
            },
            "contentDetails": {"duration": "PT8M42S"},
            "statistics": {"viewCount": "1200"},
        },
        {
            "id": "short_1",
            "snippet": {
                "title": "Sketchware Pro #shorts",
                "description": "Quick clip",
                "channelTitle": "SW Creator",
                "publishedAt": "2026-12-02T10:00:00Z",
            },
            "contentDetails": {"duration": "PT45S"},
            "statistics": {"viewCount": "5000"},
        },
    ]
    out = process_videos(sample, {"valid_1": "trusted_channel", "short_1": "trusted_channel"}, config)
    assert len(out) == 1 and out[0]["videoId"] == "valid_1", f"Unexpected self-test output: {out}"
    assert out[0]["duration"] == "08:42" and out[0]["durationSeconds"] == 522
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

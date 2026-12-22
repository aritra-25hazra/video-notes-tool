"""Automation and scheduling service.

Provides webhook handling, YouTube RSS monitoring, and scheduled job processing.
"""
import hashlib
import logging
import time
import json
import requests
from pathlib import Path

logger = logging.getLogger(__name__)


class WebhookHandler:
    """Handle incoming webhooks from external services (Zapier/Make)."""

    _callbacks = {}

    @classmethod
    def register(cls, event_type: str, callback):
        cls._callbacks[event_type] = callback

    @classmethod
    async def handle(cls, event_type: str, payload: dict) -> dict:
        if event_type not in cls._callbacks:
            return {"error": f"Unknown event type: {event_type}"}
        try:
            result = await cls._callbacks[event_type](payload)
            return {"ok": True, "result": result}
        except Exception as e:
            logger.error(f"Webhook handler error: {e}")
            return {"error": str(e)}


def check_youtube_rss(channel_url: str) -> list[dict]:
    """Check a YouTube channel's RSS feed for new videos.

    Args:
        channel_url: YouTube channel URL or RSS feed URL

    Returns:
        List of {title, url, published, video_id}
    """
    # Convert channel URL to RSS feed URL
    if "youtube.com/channel/" in channel_url:
        channel_id = channel_url.split("/channel/")[1].split("/")[0].split("?")[0]
        rss_url = f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
    elif "youtube.com/@" in channel_url:
        # Can't directly get RSS from handle, return empty
        return []
    elif channel_url.startswith("https://www.youtube.com/feeds/videos.xml?"):
        # Exact prefix, not a substring match: anything else would let a caller
        # make the server fetch arbitrary (e.g. internal) URLs.
        rss_url = channel_url
    else:
        return []

    try:
        resp = requests.get(rss_url, timeout=15)
        if resp.status_code != 200:
            return []

        # Simple XML parsing (avoid external deps)
        import re
        entries = re.findall(r'<entry>(.*?)</entry>', resp.text, re.DOTALL)
        videos = []
        for entry in entries[:10]:
            title_match = re.search(r'<title>(.*?)</title>', entry)
            link_match = re.search(r'href="(https://www\.youtube\.com/watch\?v=[^"]+)"', entry)
            published_match = re.search(r'<published>(.*?)</published>', entry)
            vid_match = re.search(r'<yt:videoId>(.*?)</yt:videoId>', entry)

            videos.append({
                "title": title_match.group(1) if title_match else "Unknown",
                "url": link_match.group(1) if link_match else "",
                "published": published_match.group(1) if published_match else "",
                "video_id": vid_match.group(1) if vid_match else "",
            })
        return videos
    except Exception as e:
        logger.error(f"RSS check failed: {e}")
        return []


def generate_meeting_comparison(result_a: dict, result_b: dict) -> dict:
    """Compare two video/meeting results side-by-side.

    Returns:
        {
            "title_a", "title_b",
            "common_topics": [str],
            "unique_to_a": [str],
            "unique_to_b": [str],
            "action_comparison": {...},
            "stats_comparison": {...},
        }
    """
    # Extract keywords from both
    def get_keywords(result):
        content = result.get("content_analysis", {})
        kws = content.get("keywords", {}).get("keywords", [])
        return set(kw["word"] for kw in kws)

    keywords_a = get_keywords(result_a)
    keywords_b = get_keywords(result_b)

    common = keywords_a & keywords_b
    unique_a = keywords_a - keywords_b
    unique_b = keywords_b - keywords_a

    actions_a = len(result_a.get("actions", []))
    actions_b = len(result_b.get("actions", []))

    return {
        "title_a": result_a.get("title", "Video A"),
        "title_b": result_b.get("title", "Video B"),
        "common_topics": list(common)[:15],
        "unique_to_a": list(unique_a)[:10],
        "unique_to_b": list(unique_b)[:10],
        "action_comparison": {
            "a_count": actions_a,
            "b_count": actions_b,
        },
        "stats_comparison": {
            "a_words": result_a.get("word_count", 0),
            "b_words": result_b.get("word_count", 0),
            "a_duration": result_a.get("duration", "N/A"),
            "b_duration": result_b.get("duration", "N/A"),
        },
    }

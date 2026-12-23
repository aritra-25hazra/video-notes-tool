"""Posting a video's results to Slack through an incoming webhook.

The user supplies the webhook URL, so the server only ever posts to Slack's
own webhook host: any other URL would let a user make the server send
requests into its own network.
"""
import logging
import re

import httpx

from services import doc_export

logger = logging.getLogger(__name__)

TIMEOUT = 15
_transport = None  # tests put an httpx.MockTransport here
_WEBHOOK = re.compile(r"https://hooks\.slack\.com/(?:services|triggers|workflows)/[A-Za-z0-9_\-/]{8,200}")


class SlackError(Exception):
    """Posting failed; the message is safe to show the user."""


def valid_webhook(url: str) -> bool:
    return isinstance(url, str) and _WEBHOOK.fullmatch(url) is not None and "//" not in url[8:]


def build_message(title: str, blocks: list) -> dict:
    title = " ".join(title.split()) or "Video notes"
    sections = doc_export.to_slack_sections(blocks)
    return {
        "text": doc_export._slack_escape(title),  # the notification text
        "blocks": [{"type": "header", "text": {"type": "plain_text", "text": "🎬 " + title[:140], "emoji": True}}]
        + [{"type": "section", "text": {"type": "mrkdwn", "text": s}} for s in sections],
    }


_REASONS = {
    "invalid_token": "Slack no longer accepts this webhook. Create a new one in Slack and try again.",
    "no_service": "Slack no longer accepts this webhook. Create a new one in Slack and try again.",
    "no_team": "Slack no longer accepts this webhook. Create a new one in Slack and try again.",
    "team_disabled": "Slack no longer accepts this webhook. Create a new one in Slack and try again.",
    "channel_not_found": "The channel of this webhook no longer exists.",
    "channel_is_archived": "The channel of this webhook is archived.",
    "action_prohibited": "A Slack admin has blocked this webhook.",
    "posting_to_general_channel_denied": "Only admins may post to this channel.",
}


async def post(url: str, message: dict) -> None:
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT, transport=_transport, follow_redirects=False) as client:
            resp = await client.post(url, json=message)
    except httpx.HTTPError as e:
        logger.warning(f"Slack webhook unreachable: {e}")
        raise SlackError("Could not reach Slack. Try again later.")
    if resp.status_code == 200:
        return
    reason = resp.text.strip()[:60]
    logger.warning(f"Slack webhook refused: {resp.status_code} {reason}")
    if resp.status_code == 429:
        raise SlackError("Slack is limiting this webhook. Wait a minute and try again.")
    raise SlackError(_REASONS.get(reason, f"Slack refused the message ({resp.status_code})."))

"""Slack export: works for saved jobs, posts only to Slack, escapes content."""
import json

import httpx
import pytest

import main
from services import doc_export, slack_service

HOOK = "https://hooks.slack.com/services/T000/B000/XXXXXXXXXXXXXXXX"
NOTES = ("## Recursion\n\nNeeds a **base case**. <!channel> & <https://evil.example|click here>\n\n"
         "- [the docs](https://docs.python.org/3/)\n- [bad](javascript:alert(1))\n")


@pytest.fixture
def slack(monkeypatch):
    calls = []

    def handler(request):
        calls.append(request)
        return handler.reply(request) if callable(handler.reply) else handler.reply
    handler.reply = httpx.Response(200, text="ok")
    monkeypatch.setattr(slack_service, "_transport", httpx.MockTransport(handler))
    return calls, handler


def post(client, job, url=HOOK):
    return client.post(f"/api/export/slack/{job}", data={"webhook_url": url})


def test_a_saved_job_posts_after_a_restart(make_user, make_job, slack):
    calls, _ = slack
    alice = make_user()
    job = make_job(alice.user["id"], title="Intro to Recursion", notes=NOTES)
    main.jobs.pop(job, None)  # nothing in memory, as after a restart
    r = post(alice, job)
    assert r.status_code == 200 and r.json() == {"sent": True}
    [req] = calls
    assert str(req.url) == HOOK and req.method == "POST"
    body = json.loads(req.content)
    assert body["text"] == "Intro to Recursion"
    assert body["blocks"][0] == {"type": "header", "text": {"type": "plain_text", "text": "🎬 Intro to Recursion", "emoji": True}}
    text = "\n".join(b["text"]["text"] for b in body["blocks"][1:])
    assert "*Recursion*" in text and "*base case*" in text
    assert "&lt;!channel&gt; &amp; &lt;https://evil.example|click here&gt;" in text
    assert "<https://docs.python.org/3/|the docs>" in text
    assert "javascript:" not in text and "<!channel>" not in text


@pytest.mark.parametrize("url", [
    "", "http://hooks.slack.com/services/T000/B000/XXXXXXXX",
    "https://hooks.slack.com.evil.example/services/T000/B000/XXXXXXXX",
    "https://evil.example/hooks.slack.com/services/T000/B000/XXXXXXXX",
    "https://hooks.slack.com@evil.example/services/T000/B000/XXXXXXXX",
    "https://hooks.slack.com/services/../../admin/XXXXXXXX",
    "https://hooks.slack.com/services//T000/B000/XXXXXXXX",
    "https://hooks.slack.com/api/chat.postMessage",
    "http://169.254.169.254/latest/meta-data/",
    "http://localhost:8000/api/account/erase",
    "https://hooks.slack.com/services/T000/B000/XXXX?x=1",
])
def test_only_slack_webhooks_are_posted_to(make_user, make_job, slack, url):
    calls, _ = slack
    alice = make_user()
    r = post(alice, make_job(alice.user["id"]), url)
    assert r.status_code in (400, 422) and calls == []


def test_workflow_webhooks_are_accepted():
    assert slack_service.valid_webhook("https://hooks.slack.com/triggers/T000/12345/abcdef")


def test_someone_elses_job(make_user, make_job, slack):
    calls, _ = slack
    alice, bob = make_user(), make_user()
    assert post(bob, make_job(alice.user["id"])).status_code == 404 and calls == []


@pytest.mark.parametrize("reply, words", [
    (httpx.Response(404, text="no_service"), "no longer accepts this webhook"),
    (httpx.Response(403, text="invalid_token"), "no longer accepts this webhook"),
    (httpx.Response(410, text="channel_is_archived"), "archived"),
    (httpx.Response(429, text="rate_limited"), "Wait a minute"),
    (httpx.Response(500, text="<html>oops</html>"), "Slack refused the message (500)"),
])
def test_refusals_are_explained(make_user, make_job, slack, reply, words):
    _, handler = slack
    handler.reply = reply
    alice = make_user()
    r = post(alice, make_job(alice.user["id"]))
    assert r.status_code == 502 and words in r.json()["detail"]


def test_redirects_are_not_followed(make_user, make_job, slack):
    calls, handler = slack
    handler.reply = httpx.Response(302, headers={"location": "http://169.254.169.254/"})
    alice = make_user()
    assert post(alice, make_job(alice.user["id"])).status_code == 502
    assert len(calls) == 1


def test_unreachable(make_user, make_job, slack):
    _, handler = slack

    def boom(request):
        raise httpx.ConnectTimeout("slow", request=request)
    handler.reply = boom
    alice = make_user()
    r = post(alice, make_job(alice.user["id"]))
    assert r.status_code == 502 and "Could not reach Slack" in r.json()["detail"]


def test_long_documents_are_split_and_capped():
    para = {"type": "paragraph", "runs": doc_export.parse_inline("word " * 500)}  # 2,500 chars
    sections = doc_export.to_slack_sections([para] * 3)
    assert len(sections) == 3 and all(len(s) <= doc_export.SLACK_SECTION_LIMIT for s in sections)
    huge = {"type": "paragraph", "runs": doc_export.parse_inline("x" * 7000)}
    assert [len(s) for s in doc_export.to_slack_sections([huge])] == [3000, 3000, 1000]
    many = doc_export.to_slack_sections([para] * 100)
    assert len(many) == doc_export.SLACK_MAX_SECTIONS and "did not fit" in many[-1]
    message = slack_service.build_message("T", [para] * 100)
    assert len(message["blocks"]) <= 50


def test_lists_and_tasks():
    blocks = doc_export.parse_markdown("1. one\n2. two\n   1. inner\n- [x] done\n- [ ] open\n> quoted\n")
    text = "\n".join(doc_export.to_slack_sections(blocks))
    assert "1. one\n2. two\n    1. inner" in text
    assert "☑ done" in text and "☐ open" in text and "> quoted" in text


def test_text_before_a_huge_line_keeps_its_place():
    short = {"type": "paragraph", "runs": doc_export.parse_inline("intro")}
    huge = {"type": "paragraph", "runs": doc_export.parse_inline("x" * 3500)}
    assert [s[:5] for s in doc_export.to_slack_sections([short, huge])] == ["intro", "xxxxx", "xxxxx"]


def test_numbering_restarts_after_other_blocks():
    blocks = doc_export.parse_markdown("1. a\n2. b\n\nA paragraph.\n\n1. c\n")
    assert "A paragraph.\n1. c" in "\n".join(doc_export.to_slack_sections(blocks))


def test_long_titles_fit_slack_header():
    header = slack_service.build_message("T" * 400, [])["blocks"][0]["text"]["text"]
    assert len(header) <= 150

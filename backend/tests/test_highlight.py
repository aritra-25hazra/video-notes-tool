"""Highlights in the notes: ==text==, saved with the notes' versioning.

Marking text changes how the notes look, not what they say, so it must not
throw away (and pay again for) the quiz, exam bank and other AI panels.
"""
import json
import pathlib
import re

import pytest

import database as db
from services import doc_export, llm_processor

QUIZ = json.dumps({
    "questions": [{"question": "Q?", "options": ["A) a", "B) b", "C) c", "D) d"],
                   "correct_answer": "A", "explanation": "e"}],
    "flashcards": [{"front": "f", "back": "b"}],
})


@pytest.fixture
def llm(monkeypatch):
    calls = []

    def fake(prompt):
        calls.append(prompt)
        return QUIZ
    monkeypatch.setattr(llm_processor, "_call_llm", fake)
    return calls


def runs(text):
    return [(r["text"], r["highlight"], r["bold"]) for r in doc_export.parse_inline(text)]


# ─── Parsing ──────────────────────────────────────────────────────

def test_highlight_is_parsed_with_styles_inside_and_around():
    assert runs("a ==big== idea") == [("a ", False, False), ("big", True, False), (" idea", False, False)]
    assert runs("==the **big** idea==") == [("the ", True, False), ("big", True, True), (" idea", True, False)]
    assert runs("**==big==**") == [("big", True, True)]
    assert runs("==a=b==") == [("a=b", True, False)]  # a single "=" may sit inside


@pytest.mark.parametrize("text", [
    "a == b", "x == y == z", "==  spaced==", "==spaced ==", "== both ==", "====",
    "==two\nlines==", "1 + 1 ==2", "plain text",
])
def test_things_that_are_not_highlights(text):
    assert not any(r["highlight"] for r in doc_export.parse_inline(text))
    assert doc_export.strip_highlights(text) == text


def test_strip_highlights_keeps_the_words():
    assert doc_export.strip_highlights("==a== and ==b c== stay") == "a and b c stay"
    assert doc_export.strip_highlights("**==big==**") == "**big**"
    assert doc_export.strip_highlights(None) == ""


def test_page_and_server_use_the_same_rule():
    app_js = (pathlib.Path(__file__).resolve().parents[2] / "frontend" / "app.js").read_text()
    found = re.search(r"const HIGHLIGHT_RE = /(.+)/g;", app_js)
    assert found and found.group(1) == doc_export.HIGHLIGHT.pattern


# ─── Every export shows (or quietly drops) the highlight ─────────

def test_html_export_marks_and_escapes():
    out = doc_export.to_html("T", doc_export.parse_markdown("## ==Key <b>idea</b>==\n\n- ==x== y"))
    assert '<span style="background-color:#fef08a">Key &lt;b&gt;idea&lt;/b&gt;</span>' in out
    assert '<span style="background-color:#fef08a">x</span> y' in out
    assert "==" not in out and "<b>" not in out


def test_notion_export_uses_a_yellow_background():
    blocks = doc_export.to_notion_blocks(doc_export.parse_markdown("one ==two== three"))
    rich = blocks[0]["paragraph"]["rich_text"]
    assert [p["text"]["content"] for p in rich] == ["one ", "two", " three"]
    assert rich[1]["annotations"] == {"color": "yellow_background"}
    assert "annotations" not in rich[0]


def test_text_and_slack_exports_drop_the_markers():
    blocks = doc_export.parse_markdown("Remember ==the base case== always")
    assert "Remember the base case always" in doc_export.to_text("T", blocks)
    assert "==" not in json.dumps(doc_export.to_slack_sections(blocks))


def test_pdf_export_shows_highlights(make_user, make_job):
    alice = make_user()
    job = make_job(alice.user["id"], notes="Learn ==the base case== first")
    html = alice.get(f"/api/export/pdf/{job}").json()["html"]
    assert '<span style="background-color:#fef08a">the base case</span>' in html and "==" not in html


# ─── Saving: a highlight keeps the AI caches, new words don't ─────

def put(client, job, notes):
    version = db.get_job(job)["result_json"].get("notes_version", 0)
    r = client.put(f"/api/notes/{job}", json={"notes": notes, "base_version": version})
    assert r.status_code == 200, r.text
    return r.json()


def test_highlighting_keeps_the_quiz_and_costs_no_llm_call(make_user, make_job, llm):
    alice = make_user()
    job = make_job(alice.user["id"], notes="Recursion needs a base case.")
    alice.get(f"/api/quiz/{job}")
    state = put(alice, job, "Recursion needs ==a base case==.")
    assert state["notes_version"] == 1 and state["edited"] is True
    assert alice.get(f"/api/quiz/{job}").json()["cached"] is True
    put(alice, job, "Recursion needs a base case.")  # un-highlight: still the same words
    assert alice.get(f"/api/quiz/{job}").json()["cached"] is True
    assert len(llm) == 1


def test_changing_words_next_to_a_highlight_regenerates(make_user, make_job, llm):
    alice = make_user()
    job = make_job(alice.user["id"], notes="Recursion needs a base case.")
    alice.get(f"/api/quiz/{job}")
    put(alice, job, "Recursion needs ==a base case==.")
    put(alice, job, "Recursion needs ==a base case== and a smaller input.")
    assert alice.get(f"/api/quiz/{job}").json()["cached"] is False
    put(alice, job, "Recursion needs a base case and a smaller input.")  # highlight off again
    assert alice.get(f"/api/quiz/{job}").json()["cached"] is True
    assert len(llm) == 2
    assert "smaller input" in llm[-1] and "==" not in llm[-1]  # the model never sees markers


def test_old_jobs_without_a_content_version_keep_their_cache(make_user, make_job, llm):
    # Saved before highlights existed: the cache entry names notes_version.
    books = [{"title": "SICP", "author": "", "type": "book", "url": "", "relevance": ""}]
    alice = make_user()
    job = make_job(alice.user["id"], notes="Trees have roots.", notes_version=4,
                   ai_cache={"reading_list": {"version": 4, "value": books, "created_at": 0}})
    assert alice.get(f"/api/reading-list/{job}").json() == {"reading_list": books, "cached": True}
    put(alice, job, "Trees have ==roots==.")
    assert alice.get(f"/api/reading-list/{job}").json()["cached"] is True
    assert llm == []


def test_restoring_the_ai_version_after_only_highlighting_keeps_the_cache(make_user, make_job, llm):
    alice = make_user()
    job = make_job(alice.user["id"], notes="Trees have roots.")
    alice.get(f"/api/quiz/{job}")
    put(alice, job, "Trees have ==roots==.")
    r = alice.post(f"/api/notes/{job}/revert")
    assert r.json()["notes"] == "Trees have roots." and r.json()["edited"] is False
    assert alice.get(f"/api/quiz/{job}").json()["cached"] is True
    assert len(llm) == 1


def test_restoring_after_a_word_change_regenerates(make_user, make_job, llm):
    alice = make_user()
    job = make_job(alice.user["id"], notes="Trees have roots.")
    alice.get(f"/api/quiz/{job}")
    put(alice, job, "Graphs have cycles.")
    alice.get(f"/api/quiz/{job}")
    alice.post(f"/api/notes/{job}/revert")
    assert alice.get(f"/api/quiz/{job}").json()["cached"] is False
    assert len(llm) == 3


def test_mind_map_labels_have_no_markers(make_user, make_job, llm):
    alice = make_user()
    job = make_job(alice.user["id"], notes="## ==Base case==\n\n- ==Stops== the calls\n\n## Call stack\n\n- Frames pile up")
    outline = alice.get(f"/api/mindmap/{job}?use_llm=false").json()
    assert "Base case" in json.dumps(outline) and "==" not in json.dumps(outline)
    alice.get(f"/api/mindmap/{job}")  # the AI version: its prompt lists the note headings
    assert any("- Base case" in p for p in llm) and not any("==Base case" in p for p in llm)


def test_summary_has_no_markers(make_user, make_job):
    alice = make_user()
    job = make_job(alice.user["id"])
    put(alice, job, "==Key== point")
    assert db.get_job(job)["result_json"]["summary"] == "Key point"


def test_highlight_save_still_checks_the_version(make_user, make_job):
    alice = make_user()
    job = make_job(alice.user["id"], notes="Trees have roots.")
    put(alice, job, "Trees have ==roots==.")
    r = alice.put(f"/api/notes/{job}", json={"notes": "==Trees== have roots.", "base_version": 0})
    assert r.status_code == 409
    assert r.json()["detail"]["notes"] == "Trees have ==roots==."

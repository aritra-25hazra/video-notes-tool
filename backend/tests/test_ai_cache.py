"""Every LLM-backed panel is generated once and then served from the cache."""
import json

import pytest

import database as db
from services import llm_processor, mindmap_service

QUIZ = json.dumps({
    "questions": [{"question": "What stops recursion?", "options": ["A) base case", "B) loop", "C) x", "D) y"],
                   "correct_answer": "A", "explanation": "The base case."}],
    "flashcards": [{"front": "Base case?", "back": "Where recursion stops"}],
})
COACH = json.dumps([{"tip": "Pause instead of saying um", "category": "communication"}])
READING = json.dumps([{"title": "SICP", "author": "Abelson", "type": "book", "url": "", "relevance": "classic"}])
MINDMAP = json.dumps({"label": "Recursion", "children": [  # >= 4 nodes, or the service rejects it as thin
    {"label": "Base case", "children": [{"label": "Stops the calls"}]},
    {"label": "Call stack", "children": [{"label": "Frames pile up"}]},
]})


@pytest.fixture
def llm(monkeypatch):
    """Fake LLM that answers by prompt type and records every call."""
    calls = []

    def fake(prompt):
        calls.append(prompt)
        if fake.fail:
            raise RuntimeError("quota exceeded")
        if "mind map" in prompt.lower():  # checked first: its rules mention other words
            return MINDMAP
        if "quiz" in prompt.lower():
            return QUIZ
        if "coach" in prompt.lower():
            return COACH
        if "resources for further learning" in prompt:
            return READING
        if "quotes" in prompt.lower():
            return json.dumps([{"text": "q", "time": ""}])
        return MINDMAP
    fake.fail = False
    monkeypatch.setattr(llm_processor, "_call_llm", fake)
    return calls, fake


def kinds(calls):
    out = []
    for p in calls:
        low = p.lower()
        out.append("mindmap" if "mind map" in low else "quiz" if "quiz" in low else "coach" if "coach" in low
                   else "reading" if "resources for further learning" in p else "other")
    return out


def test_quiz_cached_and_regenerated_on_request(make_user, make_job, llm):
    calls, _ = llm
    alice = make_user()
    job = make_job(alice.user["id"])
    first = alice.get(f"/api/quiz/{job}").json()
    assert first["questions"][0]["question"] == "What stops recursion?" and first["cached"] is False
    assert alice.get(f"/api/quiz/{job}").json()["cached"] is True
    alice.get(f"/api/quiz/{job}?regenerate=true")
    assert kinds(calls).count("quiz") == 2


def test_anki_export_reuses_the_quiz_on_screen(make_user, make_job, llm):
    calls, _ = llm
    alice = make_user()
    job = make_job(alice.user["id"])
    shown = alice.get(f"/api/quiz/{job}").json()
    export = alice.get(f"/api/quiz/{job}/export").json()
    assert export["count"] == len(shown["flashcards"]) == 1
    assert "Base case?" in export["csv"]
    assert kinds(calls).count("quiz") == 1


def test_quiz_size_is_capped(make_user, make_job, llm):
    calls, _ = llm
    alice = make_user()
    job = make_job(alice.user["id"])
    alice.get(f"/api/quiz/{job}?num_questions=5000")
    assert "30 multiple-choice" in calls[-1]


def test_quiz_follows_notes_edits(make_user, make_job, llm):
    calls, _ = llm
    alice = make_user()
    job = make_job(alice.user["id"])
    alice.get(f"/api/quiz/{job}")
    alice.put(f"/api/notes/{job}", json={"notes": "Fresh notes on trees", "base_version": 0})
    assert alice.get(f"/api/quiz/{job}").json()["cached"] is False
    assert "Fresh notes on trees" in calls[-1]


def test_srs_seed_shares_the_quiz_cache(make_user, make_job, llm):
    calls, _ = llm
    alice = make_user()
    job = make_job(alice.user["id"])
    assert alice.post(f"/api/srs/seed/{job}").json()["added"] == 1
    assert alice.post(f"/api/srs/seed/{job}").json()["added"] == 0  # re-seed: same cards, no new call
    assert kinds(calls).count("quiz") == 1


def test_coach_is_generated_once_and_ignores_notes_edits(make_user, make_job, llm):
    calls, _ = llm
    alice = make_user()
    job = make_job(alice.user["id"])
    assert alice.get(f"/api/coach/{job}").json()["tips"][0]["tip"] == "Pause instead of saying um"
    alice.put(f"/api/notes/{job}", json={"notes": "edited", "base_version": 0})
    assert alice.get(f"/api/coach/{job}").json()["cached"] is True
    assert kinds(calls).count("coach") == 1


def test_coach_failure_is_a_clear_error_and_not_cached(make_user, make_job, llm):
    calls, fake = llm
    alice = make_user()
    job = make_job(alice.user["id"])
    fake.fail = True
    r = alice.get(f"/api/coach/{job}")
    assert r.status_code == 502 and "try again" in r.json()["detail"]
    fake.fail = False
    assert alice.get(f"/api/coach/{job}").json()["cached"] is False  # retried


def test_reading_list_cached(make_user, make_job, llm):
    calls, _ = llm
    alice = make_user()
    job = make_job(alice.user["id"])
    assert alice.get(f"/api/reading-list/{job}").json()["reading_list"][0]["title"] == "SICP"
    assert alice.get(f"/api/reading-list/{job}").json()["cached"] is True
    assert kinds(calls).count("reading") == 1


def test_mindmap_caches_ai_tree_but_not_fallback(make_user, make_job, llm, monkeypatch):
    calls, fake = llm
    alice = make_user()
    job = make_job(alice.user["id"])

    fake.fail = True  # LLM down: outline fallback is served, not cached
    r = alice.get(f"/api/mindmap/{job}").json()
    assert r["source"] == "outline" and r["cached"] is False
    fake.fail = False
    r = alice.get(f"/api/mindmap/{job}").json()
    assert r["source"] == "llm" and r["cached"] is False
    n = len(calls)
    r = alice.get(f"/api/mindmap/{job}").json()
    assert r["cached"] is True and len(calls) == n
    assert alice.get(f"/api/mindmap/{job}?regenerate=true").json()["cached"] is False
    assert len(calls) == n + 1


def test_offline_mindmap_never_calls_llm(make_user, make_job, llm):
    calls, _ = llm
    alice = make_user()
    job = make_job(alice.user["id"])
    assert alice.get(f"/api/mindmap/{job}?use_llm=false").status_code == 200
    assert calls == []


def test_cache_is_not_sent_with_results_or_share(client, make_user, make_job, llm):
    alice = make_user()
    job = make_job(alice.user["id"])
    alice.get(f"/api/quiz/{job}")
    assert "ai_cache" in db.get_job(job)["result_json"]  # stored...
    assert "ai_cache" not in alice.get(f"/api/history/{job}").json()  # ...but not shipped
    token = alice.post(f"/api/share/{job}").json()["token"]
    assert "ai_cache" not in client.get(f"/api/share/{token}/result").json()


def test_each_job_has_its_own_cache(make_user, make_job, llm):
    calls, _ = llm
    alice = make_user()
    a, b = make_job(alice.user["id"]), make_job(alice.user["id"])
    alice.get(f"/api/reading-list/{a}")
    assert alice.get(f"/api/reading-list/{b}").json()["cached"] is False
    assert kinds(calls).count("reading") == 2

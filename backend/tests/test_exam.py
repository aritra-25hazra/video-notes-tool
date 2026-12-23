"""Exam mode: question bank parsing, attempts, grading, weak topics."""
import random

import pytest

import database as db
import main
from services import exam_service

TOPICS = ["Base case", "Call stack", "Tail calls"]
MOMENTS = [{"time": "0:30", "seconds": 30, "summary": "Base case explained"}]


def bank_json(n=6):
    return {"questions": [{
        "question": f"Q{i} about {TOPICS[i % 3]}?",
        "options": [f"right {i}", f"wrong a{i}", f"wrong b{i}", f"wrong c{i}"],
        "answer": 0,
        "explanation": f"because {i}",
        "topic": TOPICS[i % 3],
        "moment": "0:30" if i % 3 == 0 else None,
    } for i in range(n)]}


@pytest.fixture
def llm(monkeypatch):
    """Fake LLM for the exam bank: counts calls; set .reply to change the answer."""
    class Fake:
        calls = 0
        reply = bank_json()

    async def fake(prompt):
        Fake.calls += 1
        assert "practice exam" in prompt
        return Fake.reply

    monkeypatch.setattr(main, "_llm_json", fake)
    return Fake


@pytest.fixture
def exam_job(make_user, make_job):
    alice = make_user()
    job = make_job(alice.user["id"], timestamps=MOMENTS)
    return alice, job


def start(client, job, **body):
    r = client.post(f"/api/exam/{job}/start", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def answer_all(attempt, right=True, only_topic=None):
    """Pick the 'right …' option (or a wrong one) for every question."""
    answers = {}
    for q in attempt["questions"]:
        idx = next(i for i, o in enumerate(q["options"]) if o.startswith("right"))
        if not right:
            idx = (idx + 1) % len(q["options"])
        answers[q["qid"]] = idx
    return answers


# ─── Parsing the model's bank ─────────────────────────────────────

def test_parse_bank_keeps_good_questions_and_drops_bad_ones():
    raw = {"questions": [
        {"question": "Labelled", "options": ["A) one", "B) two", "C) three", "D) four"], "answer": "B", "topic": "Base Case", "moment": "0:30"},
        {"question": "Bacteria?", "options": ["E. coli", "Yeast", "Mould", "Algae"], "answer": "E. coli", "topic": "base case"},
        {"question": "Digit answer", "options": ["w", "x", "y", "z"], "answer": "3", "topic": "  Call   stack ", "moment": "99:99"},
        {"question": "No options", "answer": 0},
        {"question": "Dupes", "options": ["same", "Same", "other", "x"], "answer": 0},
        {"question": "Bad answer", "options": ["a", "b", "c", "d"], "answer": 7},
        {"question": "Bool answer", "options": ["a", "b", "c", "d"], "answer": True},
        {"question": "Too few", "options": ["a", "b"], "answer": 0},
        {"question": "Labelled", "options": ["a", "b", "c", "d"], "answer": 0},  # duplicate question
        "junk",
    ]}
    bank = exam_service.parse_bank(raw, MOMENTS)
    assert [q["question"] for q in bank] == ["Labelled", "Bacteria?", "Digit answer"]
    assert bank[0]["options"] == ["one", "two", "three", "four"] and bank[0]["answer"] == 1
    assert bank[1]["options"][0] == "E. coli" and bank[1]["answer"] == 0  # not a label
    assert bank[2]["answer"] == 3
    # Topics merge case-insensitively under the first spelling, and are tidied.
    assert [q["topic"] for q in bank] == ["Base Case", "Base Case", "Call stack"]
    # A moment must be one we gave the model; anything else is dropped.
    assert bank[0]["seconds"] == 30 and bank[2]["seconds"] is None
    assert exam_service.parse_bank(None, []) == [] and exam_service.parse_bank({"questions": "x"}, []) == []


def test_question_ids_are_stable():
    assert exam_service.question_id("What is X?") == exam_service.question_id("what is x?")
    assert exam_service.question_id("What is X?") != exam_service.question_id("What is Y?")


def test_shuffled_options_keep_the_right_answer():
    q = exam_service.parse_bank(bank_json(1), [])[0]
    positions = set()
    rng = random.Random(7)
    for _ in range(50):
        shown = exam_service.present(q, rng)
        assert sorted(shown["options"]) == sorted(q["options"])
        assert shown["options"][shown["answer"]] == "right 0"
        positions.add(shown["answer"])
    assert len(positions) == 4  # the answer moves around, not stuck on "A"


def test_selection_puts_past_mistakes_first():
    bank = exam_service.parse_bank(bank_json(6), [])
    ids = [q["qid"] for q in bank]
    history = {ids[0]: True, ids[1]: True, ids[2]: False}  # 3-5 unseen
    for seed in range(10):
        picked = exam_service.select_questions(bank, 2, history, rng=random.Random(seed))
        assert ids[2] in [q["qid"] for q in picked]               # the miss always comes back
        assert not {ids[0], ids[1]} & {q["qid"] for q in picked}  # known ones wait
    weak = exam_service.select_questions(bank, 10, {}, weak_topics={"Call stack"})
    assert {q["topic"] for q in weak} == {"Call stack"} and len(weak) == 2


def test_topic_levels_follow_recent_answers():
    rows = [("Recursion", True)] * 10 + [("Recursion", False)] * 5   # newest first
    rows += [("Stack", False), ("Stack", True), ("Stack", False)]
    rows += [("Heap", True)]
    stats = {s["topic"]: s for s in exam_service.topic_stats(rows)}
    assert stats["Recursion"]["level"] == "strong" and stats["Recursion"]["answered"] == 10
    assert stats["Stack"]["level"] == "weak" and stats["Stack"]["accuracy"] == 0.333
    assert stats["Heap"]["level"] == "new"  # one answer is not enough to judge
    assert [s["topic"] for s in exam_service.topic_stats(rows)] == ["Stack", "Heap", "Recursion"]


# ─── Attempts over the API ────────────────────────────────────────

def test_start_hides_the_answer_key(llm, exam_job):
    alice, job = exam_job
    attempt = start(alice, job, count=5)
    assert attempt["status"] == "in_progress" and attempt["total"] == 5
    assert attempt["time_limit"] is None
    for q in attempt["questions"]:
        assert set(q) == {"qid", "question", "options"}
    assert start(alice, job, count=4, timed=True)["time_limit"] == 240
    assert llm.calls == 1  # the bank is written once and reused


def test_submit_grades_once(llm, exam_job):
    alice, job = exam_job
    attempt = start(alice, job, count=6)
    answers = answer_all(attempt)
    wrong_qid = attempt["questions"][0]["qid"]
    answers[wrong_qid] = (answers[wrong_qid] + 1) % 4
    r = alice.post(f"/api/exam/{job}/attempts/{attempt['attempt_id']}/submit", json={"answers": answers})
    assert r.status_code == 200, r.text
    res = r.json()
    assert (res["correct"], res["total"], res["percent"], res["overtime"]) == (5, 6, 83, False)
    first = next(q for q in res["questions"] if q["qid"] == wrong_qid)
    assert first["correct"] is False and first["explanation"].startswith("because")
    assert first["options"][first["answer"]].startswith("right")
    assert sum(t["total"] for t in res["topics"]) == 6
    assert {t["topic"] for t in res["topic_stats"]} == set(TOPICS)

    again = alice.post(f"/api/exam/{job}/attempts/{attempt['attempt_id']}/submit", json={"answers": {}})
    assert again.status_code == 409
    assert len(db.exam_answer_rows(job)) == 6  # not counted twice

    review = alice.get(f"/api/exam/{job}/attempts/{attempt['attempt_id']}").json()
    assert review["status"] == "submitted" and review["correct"] == 5
    overview = alice.get(f"/api/exam/{job}").json()
    assert [a["percent"] for a in overview["attempts"]] == [83]
    assert overview["in_progress"] is None


def test_skipped_and_invalid_answers_count_as_wrong(llm, exam_job):
    alice, job = exam_job
    attempt = start(alice, job, count=3)
    qs = attempt["questions"]
    answers = {qs[0]["qid"]: 9, qs[1]["qid"]: None, "not-a-question": 0}
    res = alice.post(f"/api/exam/{job}/attempts/{attempt['attempt_id']}/submit", json={"answers": answers}).json()
    assert res["correct"] == 0 and all(q["chosen"] is None for q in res["questions"])
    bad = start(alice, job, count=1)
    r = alice.post(f"/api/exam/{job}/attempts/{bad['attempt_id']}/submit",
                   json={"answers": {bad["questions"][0]["qid"]: True}})
    assert r.status_code == 422  # true is not an option index


def test_unfinished_attempt_resumes_and_is_replaced(llm, exam_job):
    alice, job = exam_job
    first = start(alice, job, count=3)
    resumed = alice.get(f"/api/exam/{job}/attempts/{first['attempt_id']}").json()
    assert resumed["status"] == "in_progress" and resumed["questions"] == first["questions"]
    assert alice.get(f"/api/exam/{job}").json()["in_progress"]["id"] == first["attempt_id"]

    second = start(alice, job, count=3)
    assert alice.get(f"/api/exam/{job}/attempts/{first['attempt_id']}").status_code == 404
    assert alice.get(f"/api/exam/{job}").json()["in_progress"]["id"] == second["attempt_id"]


def test_overtime_is_flagged(llm, exam_job):
    alice, job = exam_job
    attempt = start(alice, job, count=2, timed=True)
    with db.get_db() as conn:
        conn.execute("UPDATE exam_attempts SET started_at = started_at - 500 WHERE id = ?", (attempt["attempt_id"],))
    res = alice.post(f"/api/exam/{job}/attempts/{attempt['attempt_id']}/submit",
                     json={"answers": answer_all(attempt)}).json()
    assert res["overtime"] is True and res["correct"] == 2  # still graded


def test_weak_topic_practice(llm, exam_job):
    alice, job = exam_job
    r = alice.post(f"/api/exam/{job}/start", json={"mode": "weak"})
    assert r.status_code == 400  # nothing answered yet

    attempt = start(alice, job, count=6)
    answers = answer_all(attempt)
    for q in attempt["questions"]:  # miss every Call stack question
        if q["question"].endswith("Call stack?"):
            answers[q["qid"]] = (answers[q["qid"]] + 1) % 4
    alice.post(f"/api/exam/{job}/attempts/{attempt['attempt_id']}/submit", json={"answers": answers})

    overview = alice.get(f"/api/exam/{job}").json()
    levels = {t["topic"]: t["level"] for t in overview["topics"]}
    assert levels == {"Call stack": "weak", "Base case": "strong", "Tail calls": "strong"}
    assert overview["topics"][0]["topic"] == "Call stack"  # weakest first
    assert overview["bank"] == {"size": 6, "weak_questions": 2}
    base = next(t for t in overview["topics"] if t["topic"] == "Base case")
    assert base["seconds"] == 30  # a moment to rewatch

    practice = start(alice, job, mode="weak", count=10)
    assert len(practice["questions"]) == 2
    assert all(q["question"].endswith("Call stack?") for q in practice["questions"])

    everywhere = alice.get("/api/exam-topics").json()["topics"]
    assert [(t["topic"], t["job_id"]) for t in everywhere] == [("Call stack", job)]


def test_bank_is_cached_regenerated_and_follows_notes(llm, exam_job):
    alice, job = exam_job
    assert alice.get(f"/api/exam/{job}").json()["bank"] is None
    assert llm.calls == 0  # the overview never writes questions

    start(alice, job)
    start(alice, job)
    assert llm.calls == 1
    start(alice, job, fresh=True)
    assert llm.calls == 2
    alice.put(f"/api/notes/{job}", json={"notes": "New notes", "base_version": 0})
    start(alice, job)
    assert llm.calls == 3  # edited notes need new questions


def test_failed_generation_is_not_cached(llm, exam_job):
    alice, job = exam_job
    llm.reply = None
    assert alice.post(f"/api/exam/{job}/start", json={}).status_code == 502
    llm.reply = {"questions": bank_json(2)["questions"]}  # too few to keep
    assert alice.post(f"/api/exam/{job}/start", json={}).status_code == 200
    llm.reply = bank_json()
    assert len(start(alice, job, count=20)["questions"]) == 6
    assert llm.calls == 3


def test_other_users_cannot_see_or_submit(llm, exam_job, make_user, make_job):
    alice, job = exam_job
    attempt = start(alice, job, count=2)
    mallory = make_user()
    own = make_job(mallory.user["id"], timestamps=MOMENTS)
    aid = attempt["attempt_id"]
    assert mallory.get(f"/api/exam/{job}").status_code == 404
    assert mallory.post(f"/api/exam/{job}/start", json={}).status_code == 404
    assert mallory.get(f"/api/exam/{job}/attempts/{aid}").status_code == 404
    assert mallory.post(f"/api/exam/{job}/attempts/{aid}/submit", json={"answers": {}}).status_code == 404
    # An attempt id only works under its own video.
    assert mallory.get(f"/api/exam/{own}/attempts/{aid}").status_code == 404
    assert mallory.post(f"/api/exam/{own}/attempts/{aid}/submit", json={"answers": {}}).status_code == 404
    assert mallory.get("/api/exam-topics").json()["topics"] == []
    assert alice.get(f"/api/exam/{job}/attempts/{aid}").json()["status"] == "in_progress"


def test_bad_start_requests(llm, exam_job):
    alice, job = exam_job
    for body in ({"count": 0}, {"count": 21}, {"mode": "hard"}):
        assert alice.post(f"/api/exam/{job}/start", json=body).status_code == 422, body
    too_many = {str(i): 0 for i in range(21)}
    attempt = start(alice, job, count=1)
    r = alice.post(f"/api/exam/{job}/attempts/{attempt['attempt_id']}/submit", json={"answers": too_many})
    assert r.status_code == 422


def test_deleting_a_job_deletes_its_exams(llm, exam_job):
    alice, job = exam_job
    attempt = start(alice, job, count=2)
    alice.post(f"/api/exam/{job}/attempts/{attempt['attempt_id']}/submit", json={"answers": {}})
    assert alice.delete(f"/api/db/jobs/{job}").status_code == 200
    assert db.exam_answer_rows(job) == [] and db.list_exam_attempts(job) == []
    assert db.get_exam_attempt(job, attempt["attempt_id"]) is None

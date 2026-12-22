"""Action items as tasks: seeding, editing, ownership, exports."""
import datetime
import threading

import pytest

import database as db
from services import task_service

ACTIONS = [
    {"task": "Revise recursion", "priority": "high", "category": "todo", "timestamp": "05:23"},
    {"task": "We picked Python", "priority": "low", "category": "decision", "timestamp": None},
    {"task": "Email the slides", "priority": "weird", "category": "nonsense", "timestamp": "1:02:03"},
    {"task": "   ", "priority": "high"},        # empty: dropped
    "not a dict",                               # malformed: dropped
]
YT = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"


def _tasks(client, job):
    r = client.get(f"/api/tasks/{job}")
    assert r.status_code == 200, r.text
    return r.json()["tasks"]


# ─── Seeding ──────────────────────────────────────────────────────

def test_action_items_become_tasks_once(make_user, make_job):
    alice = make_user()
    job = make_job(alice.user["id"], actions=ACTIONS)
    tasks = _tasks(alice, job)
    assert [t["text"] for t in tasks] == ["Revise recursion", "We picked Python", "Email the slides"]
    assert [t["status"] for t in tasks] == ["open"] * 3
    assert tasks[0]["seconds"] == 323 and tasks[1]["seconds"] is None and tasks[2]["seconds"] == 3723
    # The model's junk falls back to defaults instead of being stored.
    assert (tasks[2]["priority"], tasks[2]["category"]) == ("medium", "todo")
    assert [t["source_index"] for t in tasks] == [0, 1, 2]

    assert _tasks(alice, job) == tasks  # a second visit does not duplicate


def test_deleted_tasks_stay_deleted(make_user, make_job):
    alice = make_user()
    job = make_job(alice.user["id"], actions=ACTIONS)
    for t in _tasks(alice, job):
        assert alice.delete(f"/api/tasks/{job}/{t['id']}").status_code == 200
    assert _tasks(alice, job) == []  # not re-seeded from the AI list


def test_concurrent_first_visits_seed_once(make_user, make_job):
    alice = make_user()
    job = make_job(alice.user["id"])
    items = task_service.tasks_from_actions(ACTIONS)
    barrier = threading.Barrier(8)
    outcomes = []

    def seed():
        barrier.wait()
        outcomes.append(db.seed_tasks(job, items))

    threads = [threading.Thread(target=seed) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert outcomes.count(True) == 1
    assert db.count_tasks(job) == 3


def test_adding_first_keeps_ai_tasks(make_user, make_job):
    alice = make_user()
    job = make_job(alice.user["id"], actions=ACTIONS)
    r = alice.post(f"/api/tasks/{job}", json={"text": "Book a room"})
    assert r.status_code == 200, r.text
    texts = [t["text"] for t in _tasks(alice, job)]
    assert texts == ["Revise recursion", "We picked Python", "Email the slides", "Book a room"]


@pytest.mark.parametrize("value,expected", [
    ("05:23", 323), ("1:02:03", 3723), (" 0:07 ", 7), (42, 42),
    ("5:75", None), ("1:60:00", None), ("N/A", None), ("", None), (None, None),
    (True, None), (-3, None), ("12", None),
])
def test_parse_timestamp(value, expected):
    assert task_service.parse_timestamp(value) == expected


# ─── Editing ──────────────────────────────────────────────────────

def test_edit_status_assignee_and_due(make_user, make_job):
    alice = make_user()
    job = make_job(alice.user["id"], actions=ACTIONS)
    tid = _tasks(alice, job)[0]["id"]

    r = alice.patch(f"/api/tasks/{job}/{tid}", json={"status": "done", "assignee": "  Riya ", "due_date": "2027-01-05"})
    assert r.status_code == 200, r.text
    t = r.json()
    assert (t["status"], t["assignee"], t["due_date"]) == ("done", "Riya", "2027-01-05")
    assert t["completed_at"] and t["text"] == "Revise recursion"  # untouched fields kept

    t = alice.patch(f"/api/tasks/{job}/{tid}", json={"status": "in_progress"}).json()
    assert t["completed_at"] is None and t["assignee"] == "Riya"

    # null (or blank) clears the optional fields
    t = alice.patch(f"/api/tasks/{job}/{tid}", json={"assignee": "", "due_date": None, "seconds": None}).json()
    assert (t["assignee"], t["due_date"], t["seconds"]) == (None, None, None)
    assert _tasks(alice, job)[0] == t  # persisted


@pytest.mark.parametrize("body", [
    {"status": "finished"},
    {"priority": "urgent"},
    {"due_date": "2027-02-30"},
    {"due_date": "next week"},
    {"text": "   "},
    {"text": None},
    {"status": None},
    {"text": "x" * 1001},
    {"assignee": "x" * 81},
    {"seconds": -1},
    {},
])
def test_bad_edits_are_rejected(make_user, make_job, body):
    alice = make_user()
    job = make_job(alice.user["id"], actions=ACTIONS)
    task = _tasks(alice, job)[0]
    r = alice.patch(f"/api/tasks/{job}/{task['id']}", json=body)
    assert r.status_code == 422, (body, r.text)
    assert _tasks(alice, job)[0] == task


def test_create_validates_and_caps(make_user, make_job, monkeypatch):
    alice = make_user()
    job = make_job(alice.user["id"])
    assert alice.post(f"/api/tasks/{job}", json={"text": "  "}).status_code == 422
    r = alice.post(f"/api/tasks/{job}", json={"text": "Call Sam", "due_date": "2027-03-01", "status": "done"})
    assert r.status_code == 200
    assert r.json()["completed_at"] and r.json()["category"] == "todo"

    monkeypatch.setattr(task_service, "MAX_TASKS_PER_JOB", 1)
    assert alice.post(f"/api/tasks/{job}", json={"text": "one too many"}).status_code == 400


def test_task_ids_are_scoped_to_their_job(make_user, make_job):
    alice = make_user()
    job_a = make_job(alice.user["id"], actions=ACTIONS)
    job_b = make_job(alice.user["id"])
    tid = _tasks(alice, job_a)[0]["id"]
    _tasks(alice, job_b)
    assert alice.patch(f"/api/tasks/{job_b}/{tid}", json={"status": "done"}).status_code == 404
    assert alice.delete(f"/api/tasks/{job_b}/{tid}").status_code == 404
    assert _tasks(alice, job_a)[0]["status"] == "open"


# ─── Ownership ────────────────────────────────────────────────────

def test_other_users_cannot_touch_tasks(make_user, make_job):
    alice, mallory = make_user(), make_user()
    job = make_job(alice.user["id"], actions=ACTIONS)
    tid = _tasks(alice, job)[0]["id"]
    assert mallory.get(f"/api/tasks/{job}").status_code == 404
    assert mallory.post(f"/api/tasks/{job}", json={"text": "spam"}).status_code == 404
    assert mallory.patch(f"/api/tasks/{job}/{tid}", json={"status": "done"}).status_code == 404
    assert mallory.delete(f"/api/tasks/{job}/{tid}").status_code == 404
    assert mallory.get(f"/api/tasks/{job}/export?format=csv").status_code == 404
    assert mallory.get("/api/tasks").json()["tasks"] == []
    assert len(_tasks(alice, job)) == 3


def test_signed_out_cannot_list_tasks(client):
    assert client.get("/api/tasks").status_code == 401


def test_my_tasks_across_videos(make_user, make_job):
    alice = make_user()
    old = make_job(alice.user["id"], title="Old lecture", actions=ACTIONS[:1])
    new = make_job(alice.user["id"], title="New lecture", actions=ACTIONS[1:3])
    make_job(make_user().user["id"], title="Someone else", actions=ACTIONS)

    # Never opened: the list seeds them, so nothing is missing.
    tasks = alice.get("/api/tasks").json()["tasks"]
    assert sorted(t["job_title"] for t in tasks) == ["New lecture", "New lecture", "Old lecture"]

    first = _tasks(alice, new)[0]["id"]
    alice.patch(f"/api/tasks/{new}/{first}", json={"due_date": "2027-01-01"})
    later = _tasks(alice, old)[0]["id"]
    alice.patch(f"/api/tasks/{old}/{later}", json={"due_date": "2027-06-01"})
    tasks = alice.get("/api/tasks").json()["tasks"]
    assert [t["due_date"] for t in tasks] == ["2027-01-01", "2027-06-01", None]

    alice.patch(f"/api/tasks/{new}/{first}", json={"status": "done"})
    assert len(alice.get("/api/tasks").json()["tasks"]) == 2
    everything = alice.get("/api/tasks?include_done=true").json()["tasks"]
    assert len(everything) == 3 and everything[-1]["status"] == "done"


def test_deleting_a_job_deletes_its_tasks(make_user, make_job):
    alice = make_user()
    job = make_job(alice.user["id"], actions=ACTIONS)
    _tasks(alice, job)
    assert alice.delete(f"/api/db/jobs/{job}").status_code == 200
    assert db.list_tasks(job) == [] and not db.tasks_seeded(job)


# ─── Exports ──────────────────────────────────────────────────────

def test_ics_has_open_dated_tasks_only(make_user, make_job):
    alice = make_user()
    job = make_job(alice.user["id"], title="Lecture; part 1", actions=ACTIONS, url=YT)
    a, b, c = _tasks(alice, job)
    assert alice.get(f"/api/tasks/{job}/export?format=ics").status_code == 400  # nothing dated yet

    alice.patch(f"/api/tasks/{job}/{a['id']}", json={"due_date": "2027-01-31", "assignee": "Riya"})
    alice.patch(f"/api/tasks/{job}/{b['id']}", json={"due_date": "2027-02-01", "status": "done"})
    r = alice.get(f"/api/tasks/{job}/export?format=ics")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/calendar")
    assert r.headers["content-disposition"] == 'attachment; filename="Lecture-part-1-tasks.ics"'
    body = r.text
    assert body.count("BEGIN:VEVENT") == 1  # done and undated tasks left out
    assert "DTSTART;VALUE=DATE:20270131\r\nDTEND;VALUE=DATE:20270201" in body
    assert "SUMMARY:Revise recursion" in body
    assert "Lecture\\; part 1" in body and "Assigned to: Riya" in body
    assert "t=323s" in body.replace("\r\n ", "")  # link to the moment, after unfolding


def test_ics_escapes_and_folds():
    long_text = "Reply, then; sign\\off\nnow " + "हिंदी" * 30
    task = {"id": 1, "job_id": "j1", "text": long_text, "status": "open",
            "due_date": "2027-12-31", "priority": "high", "seconds": None}
    body = task_service.build_ics([task], "T", now=datetime.datetime(2027, 1, 1, tzinfo=datetime.timezone.utc))
    for line in body.split("\r\n"):
        assert len(line.encode("utf-8")) <= 75, line
    unfolded = body.replace("\r\n ", "")
    assert "SUMMARY:Reply\\, then\\; sign\\\\off\\nnow " + "हिंदी" * 30 in unfolded
    assert "DTEND;VALUE=DATE:20280101" in unfolded  # rolls over the year
    assert body.endswith("END:VCALENDAR\r\n")


def test_csv_export_and_formula_injection(make_user, make_job):
    alice = make_user()
    job = make_job(alice.user["id"], actions=[{"task": "=HYPERLINK(\"http://evil\")", "timestamp": "00:10"}], url=YT)
    tid = _tasks(alice, job)[0]["id"]
    alice.patch(f"/api/tasks/{job}/{tid}", json={"assignee": "@admin", "status": "in_progress"})
    r = alice.get(f"/api/tasks/{job}/export?format=csv")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    assert r.text.startswith("\ufeffTask,Status,Assignee")
    row = r.text.splitlines()[1]
    assert row.startswith('"\'=HYPERLINK(""http://evil"")",In progress,\'@admin,')
    assert "watch?v=dQw4w9WgXcQ&t=10s" in row
    assert alice.get(f"/api/tasks/{job}/export?format=pdf").status_code == 422


def test_markdown_and_email_follow_the_users_tasks(make_user, make_job):
    alice = make_user()
    job = make_job(alice.user["id"], actions=ACTIONS)
    md = alice.get(f"/api/export/{job}").json()["markdown"]
    assert "## ✅ Action Items" in md  # never opened: the AI list

    a, b, c = _tasks(alice, job)
    alice.patch(f"/api/tasks/{job}/{a['id']}", json={"status": "done"})
    alice.patch(f"/api/tasks/{job}/{c['id']}", json={"assignee": "Riya", "due_date": "2027-01-05"})
    md = alice.get(f"/api/export/{job}").json()["markdown"]
    assert "## ✅ Tasks" in md
    assert "- [x] 🔴 **[TODO]** Revise recursion *(05:23)*" in md
    assert "- [ ] 🟡 **[TODO]** Email the slides *(@Riya, due 2027-01-05, 01:02:03)*" in md

    email = alice.get(f"/api/export/followup/{job}").json()["email_draft"]
    assert "Email the slides (Owner: Riya, Due: 2027-01-05, Priority: medium)" in email
    assert "✅ Already Done:\n  • Revise recursion" in email
    assert "We picked Python" in email  # decisions still listed

    for t in _tasks(alice, job):
        alice.delete(f"/api/tasks/{job}/{t['id']}")
    md = alice.get(f"/api/export/{job}").json()["markdown"]
    assert "No tasks." in md and "Revise recursion" not in md  # deleted means gone

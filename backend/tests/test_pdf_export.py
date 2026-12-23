"""The PDF export's HTML escapes everything the model or the user wrote."""
from html.parser import HTMLParser

import pytest

from services.export_service import export_to_pdf_html

X = '"><img src=x onerror=alert(1)><script>alert(2)</script>'


class Tags(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.tags, self.attrs, self.classes = [], [], []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        for name, value in attrs:
            self.attrs.append(name)
            if name == "class":
                self.classes += (value or "").split()


def evil_result():
    return {
        "title": X, "duration": X, "word_count": X, "language": X,
        "notes": f"## Heading {X}\n\nSome **bold** text. {X}\n\n- item [link](javascript:alert(3))\n- [ok](https://example.com)\n",
        "timestamps": [{"time": X, "summary": X, "importance": 'high" onmouseover="alert(4)'}, "junk"],
        "actions": [{"task": X, "category": X, "priority": X}, None],
        "content_analysis": {
            "chapters": [{"chapter_number": X, "title": X, "start_time": X, "end_time": X}],
            "concepts": [{"concept": X, "count": X}],
            "auto_tags": [X],
        },
        "analytics": {
            "meeting_effectiveness": {"score": X, "grade": X},
            "speaking_pace": {"average_wpm": X, "pace_label": X},
            "filler_words": {"total_fillers": X, "filler_rate": X, "filler_rate_label": X},
            "difficulty": {"level": X, "score": X},
        },
    }


def test_nothing_written_by_the_model_becomes_markup():
    html = export_to_pdf_html(evil_result())
    parsed = Tags(html)
    assert "script" not in parsed.tags and "img" not in parsed.tags
    assert not [a for a in parsed.attrs if a.startswith("on")]
    assert "javascript:" not in html
    assert html.count("&lt;script&gt;alert(2)&lt;/script&gt;") >= 20  # every field is still shown, as text


def test_class_names_only_take_known_words():
    classes = Tags(export_to_pdf_html(evil_result())).classes
    assert "imp-medium" in classes and not [c for c in classes if '"' in c or "onmouseover" in c]
    good = export_to_pdf_html({"timestamps": [{"time": "1:00", "summary": "s", "importance": "HIGH"}]})
    assert "imp-high" in Tags(good).classes


def test_notes_markdown_is_rendered():
    html = export_to_pdf_html({"notes": "## Basics\n\nA **base case**.\n\n- one\n- [docs](https://docs.python.org/3/)\n"})
    assert "<h3>Basics</h3>" in html or "<h2>Basics</h2>" in html
    assert "<strong>base case</strong>" in html and "<li>one</li>" in html
    assert '<a href="https://docs.python.org/3/">docs</a>' in html
    assert "##" not in html.split("<body>")[1]


@pytest.mark.parametrize("result", [{}, {"notes": None, "timestamps": None, "actions": "x",
                                          "content_analysis": "x", "analytics": []}])
def test_missing_or_odd_fields_do_not_break_it(result):
    html = export_to_pdf_html(result)
    assert "No notes generated." in html and "Video Notes" in html


def test_endpoint_serves_escaped_html(make_user, make_job):
    alice, bob = make_user(), make_user()
    job = make_job(alice.user["id"], title=X, notes=X)
    r = alice.get(f"/api/export/pdf/{job}")
    assert r.status_code == 200
    parsed = Tags(r.json()["html"])
    assert "script" not in parsed.tags and "img" not in parsed.tags
    assert bob.get(f"/api/export/pdf/{job}").status_code == 404

from datetime import UTC, datetime

import pytest
from fakes import FakeResponse, FakeSession

from meetnotes.config import Settings
from meetnotes.notes import ActionItem, MeetingNotes
from meetnotes.sinks import get_sinks
from meetnotes.sinks.base import SinkError
from meetnotes.sinks.markdown import MarkdownSink
from meetnotes.sinks.notion import NOTION_API, NotionSink, check_access, create_database
from meetnotes.transcript import MeetingMeta

META = MeetingMeta(meeting_id=101, platform="google_meet", native_id="abc",
                   title="Weekly review", date=datetime(2026, 12, 2, 9, 0, tzinfo=UTC),
                   duration_minutes=33, language="en", attendees=["Ana", "Luis"],
                   meeting_url="https://meet.google.com/abc")


def make_notes(**kw):
    base = dict(title="Café line review: line 2", date=META.date, duration_minutes=33,
                language="en", attendees=["Ana García", "Pérez, Luis"],
                summary="We agreed to replace the sensor.", key_points=["Three stops"],
                decisions=["Replace the sensor on Friday"],
                action_items=[ActionItem(task="Order the spare part", owner="Luis", due="Friday"),
                              ActionItem(task="Check line 3")],
                open_questions=[], meeting_url="https://meet.google.com/abc")
    base.update(kw)
    return MeetingNotes(**base)


TRANSCRIPT = "[00:00:02] Ana: Good morning.\n[00:00:12] Luis: Hello."


def test_markdown_file_name_and_sections(tmp_path):
    path = MarkdownSink(tmp_path / "notes").publish(make_notes(), TRANSCRIPT, META)
    assert path.endswith("2026-12-02-cafe-line-review-line-2-101.md")
    text = open(path, encoding="utf-8").read()
    assert text.startswith("---\n")
    front = text.split("---\n")[1]
    assert 'title: "Café line review: line 2"' in front
    assert "date: 2026-12-02T09:00:00+00:00" in front
    assert '  - "Pérez, Luis"' in front
    assert 'meeting_url: "https://meet.google.com/abc"' in front
    assert "vexa_id: 101" in front
    order = ["## Summary", "## Key points", "## Decisions", "## Action items",
             "## Open questions", "## Transcript"]
    positions = [text.index(h) for h in order]
    assert positions == sorted(positions)
    assert "[00:00:12] Luis: Hello." in text.split("## Transcript")[1]


def test_markdown_action_item_format(tmp_path):
    path = MarkdownSink(tmp_path).publish(make_notes(), TRANSCRIPT, META)
    text = open(path, encoding="utf-8").read()
    assert "- [ ] Order the spare part — Luis — Friday\n" in text
    assert "- [ ] Check line 3\n" in text


def test_markdown_empty_section_placeholder(tmp_path):
    path = MarkdownSink(tmp_path).publish(make_notes(decisions=[], action_items=[]),
                                          TRANSCRIPT, META)
    text = open(path, encoding="utf-8").read()
    assert text.split("## Decisions")[1].split("##")[0].strip() == "_None._"
    assert text.split("## Open questions")[1].split("##")[0].strip() == "_None._"


def test_markdown_overwrites_same_meeting(tmp_path):
    sink = MarkdownSink(tmp_path)
    p1 = sink.publish(make_notes(summary="first"), TRANSCRIPT, META)
    p2 = sink.publish(make_notes(summary="second"), TRANSCRIPT, META)
    assert p1 == p2 and len(list(tmp_path.iterdir())) == 1
    assert "second" in open(p2, encoding="utf-8").read()


WARNING = "Transcript has gaps with no speech: 00:10:00-00:30:00 (20 min)."


def test_markdown_shows_warnings_under_the_title(tmp_path):
    path = MarkdownSink(tmp_path).publish(make_notes(warnings=[WARNING]), TRANSCRIPT, META)
    text = open(path, encoding="utf-8").read()
    body = text.split("---\n", 2)[2]
    assert body.index(f"> ⚠️ {WARNING}") < body.index("## Summary")
    assert body.index("# Café") < body.index("> ⚠️")


def test_markdown_without_warnings_has_no_warning_block(tmp_path):
    path = MarkdownSink(tmp_path).publish(make_notes(), TRANSCRIPT, META)
    assert "⚠️" not in open(path, encoding="utf-8").read()


def test_notion_shows_warnings_as_first_callout():
    s = notion_session()
    NotionSink("t", "db-1", session=s).publish(make_notes(warnings=[WARNING]), TRANSCRIPT, META)
    first = s.calls_to("POST", "/v1/pages")[0].json["children"][0]
    assert first["type"] == "callout"
    assert first["callout"]["rich_text"][0]["text"]["content"] == WARNING
    assert first["callout"]["icon"] == {"type": "emoji", "emoji": "⚠️"}


def test_notion_without_warnings_starts_with_summary():
    s = notion_session()
    NotionSink("t", "db-1", session=s).publish(make_notes(), TRANSCRIPT, META)
    first = s.calls_to("POST", "/v1/pages")[0].json["children"][0]
    assert first["type"] == "heading_2"


def notion_session(page_url="https://notion.so/page-1"):
    counter = {"n": 0}

    def append(call):
        counter["n"] += 1
        return FakeResponse(200, {"results": [{"id": f"blk-{counter['n']}-{i}"}
                                              for i in range(len(call.json["children"]))]})

    return (FakeSession()
            .route("POST", "/v1/pages", json={"id": "page-1", "url": page_url})
            .route("PATCH", "/v1/blocks/", responses=[append]))


def test_notion_properties():
    s = notion_session()
    url = NotionSink("secret_t", "db-1", session=s).publish(make_notes(), TRANSCRIPT, META)
    assert url == "https://notion.so/page-1"
    call = s.calls_to("POST", "/v1/pages")[0]
    assert call.url == f"{NOTION_API}/pages"
    assert call.headers["Authorization"] == "Bearer secret_t"
    assert call.headers["Notion-Version"] == "2022-06-28"
    body = call.json
    assert body["parent"] == {"database_id": "db-1"}
    props = body["properties"]
    assert props["Name"]["title"][0]["text"]["content"] == "Café line review: line 2"
    assert props["Date"]["date"]["start"] == "2026-12-02T09:00:00+00:00"
    assert props["Attendees"]["multi_select"] == [{"name": "Ana García"}, {"name": "Pérez Luis"}]
    assert props["Duration (min)"]["number"] == 33
    assert props["Meeting link"]["url"] == "https://meet.google.com/abc"
    assert props["Vexa ID"]["number"] == 101
    types = [b["type"] for b in body["children"]]
    assert "to_do" in types and "bulleted_list_item" in types
    todo = next(b for b in body["children"] if b["type"] == "to_do")
    todo_text = todo["to_do"]["rich_text"][0]["text"]["content"]
    assert todo_text == "Order the spare part — Luis — Friday"
    # transcript toggle appended to the page, then its lines appended into the toggle
    patches = s.calls_to("PATCH", "/v1/blocks/")
    toggle = patches[0].json["children"][-1]
    assert toggle["type"] == "heading_2" and toggle["heading_2"]["is_toggleable"] is True
    assert patches[0].url.endswith("/blocks/page-1/children")
    assert patches[1].url.endswith(f"/blocks/blk-1-{len(patches[0].json['children']) - 1}"
                                   "/children")


def all_rich_text(blocks):
    for b in blocks:
        yield from b[b["type"]].get("rich_text", [])


def test_notion_splits_long_rich_text_2000():
    s = notion_session()
    long_summary = "x" * 4500
    long_line = "[00:00:01] Ana: " + "y" * 250_000
    NotionSink("t", "db", session=s).publish(make_notes(summary=long_summary), long_line, META)
    blocks = [b for c in s.calls if c.json for b in c.json["children"]]
    rts = list(all_rich_text(blocks))
    assert all(len(rt["text"]["content"]) <= 2000 for rt in rts)
    assert all(len(b[b["type"]].get("rich_text", [])) <= 100 for b in blocks)
    summary_block = next(b for b in s.calls[0].json["children"]
                         if b["type"] == "paragraph"
                         and b["paragraph"]["rich_text"][0]["text"]["content"].startswith("x"))
    assert "".join(r["text"]["content"] for r in summary_block["paragraph"]["rich_text"]) \
        == long_summary
    transcript_text = "".join(
        r["text"]["content"] for c in s.calls_to("PATCH", "/v1/blocks/")[1:]
        for b in c.json["children"] for r in b["paragraph"]["rich_text"])
    assert transcript_text == long_line


def test_notion_batches_over_100_blocks():
    s = notion_session()
    notes = make_notes(key_points=[f"point {i}" for i in range(150)])
    transcript = "\n".join(f"[00:00:{i % 60:02d}] Ana: line {i}" for i in range(250))
    NotionSink("t", "db", session=s).publish(notes, transcript, META)
    create = s.calls_to("POST", "/v1/pages")[0]
    patches = s.calls_to("PATCH", "/v1/blocks/")
    assert len(create.json["children"]) == 100
    assert all(len(p.json["children"]) <= 100 for p in patches)
    page_patches = [p for p in patches if "/blocks/page-1/" in p.url]
    toggle_patches = [p for p in patches if "/blocks/page-1/" not in p.url]
    assert len(page_patches) >= 1
    assert len(toggle_patches) == 3  # 250 lines -> 100 + 100 + 50
    body_blocks = create.json["children"] + [b for p in page_patches for b in p.json["children"]]
    points = [b for b in body_blocks if b["type"] == "bulleted_list_item"]
    assert len(points) == 150 + 1  # key points + one decision
    assert sum(len(p.json["children"]) for p in toggle_patches) == 250


def test_notion_http_error_raises_sink_error():
    s = FakeSession().route("POST", "/v1/pages", status=400,
                            json={"message": "Name is not a property that exists."})
    with pytest.raises(SinkError, match="Name is not a property"):
        NotionSink("secret_t", "db", session=s).publish(make_notes(), TRANSCRIPT, META)


def test_create_database_schema():
    s = FakeSession().route("POST", "/v1/databases", json={"id": "db-new"})
    assert create_database("t", "page-9", session=s) == "db-new"
    body = s.calls[0].json
    assert body["parent"] == {"type": "page_id", "page_id": "page-9"}
    assert body["title"][0]["text"]["content"] == "Meeting Notes"
    props = body["properties"]
    assert props["Name"] == {"title": {}}
    assert props["Date"] == {"date": {}}
    assert props["Attendees"] == {"multi_select": {}}
    assert props["Duration (min)"] == {"number": {}}
    assert props["Meeting link"] == {"url": {}}
    assert props["Vexa ID"] == {"number": {}}


def test_check_access():
    ok = FakeSession().route("GET", "/v1/databases/db-1", json={"id": "db-1"})
    check_access("t", "db-1", session=ok)
    bad = FakeSession().route("GET", "/v1/databases/db-1", status=404,
                              json={"message": "Could not find database"})
    with pytest.raises(SinkError, match="Could not find database"):
        check_access("t", "db-1", session=bad)


def test_get_sinks(tmp_path):
    s = Settings(sinks=["markdown", "notion"], markdown_dir=tmp_path, notion_token="t",
                 notion_database_id="db")
    sinks = get_sinks(s, session=FakeSession())
    assert [x.name for x in sinks] == ["markdown", "notion"]


def test_notion_archives_half_written_page_on_failure():
    s = (FakeSession()
         .route("POST", "/v1/pages", json={"id": "page-1", "url": "https://notion.so/page-1"})
         .route("PATCH", "/v1/pages/page-1", json={"id": "page-1", "archived": True})
         .route("PATCH", "/v1/blocks/", status=502, json={"message": "Bad gateway"}))
    with pytest.raises(SinkError, match="Bad gateway"):
        NotionSink("t", "db", session=s).publish(make_notes(), TRANSCRIPT, META)
    archive = s.calls_to("PATCH", "/v1/pages/page-1")
    assert len(archive) == 1 and archive[0].json == {"archived": True}

"""A book whose writer process died is picked back up from the last saved chapter."""
import asyncio

import pytest

import books
import credits
import generation
from conftest import cookies_for
from db import get_pool

RESERVED = 5000
BALANCE = 3000
OUTLINE = [{"title": t, "summary": "s"} for t in ("One", "Two", "Three")]


async def _stalled_book(age_minutes):
    pool = await get_pool()
    u = await pool.fetchrow(
        "insert into users (email, password_hash, name, credit_balance, last_stipend_at) "
        "values ($1,'h','U',$2,now()) returning id", f"r_{id(object())}@fantm.ink", BALANCE,
    )
    b = await pool.fetchrow(
        """insert into books (user_id, title, book_type, length, prompt, style, outline, total_chapters,
             current_chapter, status, reserved_nc, burned_nc, settled, updated_at)
           values ($1,'Kept Title','novel','short',$2,'house',$3,3,2,'generating',$4,300,false,
             now() - make_interval(mins => $5))
           returning id""",
        u["id"], "p" * 20, OUTLINE, RESERVED, age_minutes,
    )
    for idx, content, status in ((0, "word " * 300, "done"), (1, "", "generating")):
        await pool.execute(
            "insert into chapters (book_id, index, title, content, word_count, status) values ($1,$2,'t',$3,$4,$5)",
            b["id"], idx, content, len(content.split()), status,
        )
    return {"user_id": str(u["id"]), "book_id": str(b["id"])}


async def _rows(book_id):
    pool = await get_pool()
    book = dict(await pool.fetchrow("select * from books where id=$1", book_id))
    chapters = await pool.fetch("select index, status from chapters where book_id=$1 order by index", book_id)
    return book, [(c["index"], c["status"]) for c in chapters]


@pytest.fixture
def writer(monkeypatch):
    seen = {"written": [], "summarized": 0}

    def write(book, brief, idx, *a, **k):
        seen["written"].append(idx)
        return "word " * 300

    def summarize(*a, **k):
        seen["summarized"] += 1
        return {"running_summary": "s", "characters": [], "plot_threads": []}

    def no_outline(*a, **k):
        raise AssertionError("outline must not be regenerated")

    monkeypatch.setattr(generation, "generate_chapter_content", write)
    monkeypatch.setattr(generation, "update_story_state", summarize)
    monkeypatch.setattr(generation, "generate_outline", no_outline)
    return seen


def test_resume_writes_only_the_missing_chapters(db, writer):
    ids = db.call(_stalled_book, 60)
    db.call(generation.run_generation, ids["book_id"])
    book, chapters = db.call(_rows, ids["book_id"])
    assert writer["written"] == [1, 2]
    assert chapters == [(0, "done"), (1, "done"), (2, "done")]
    assert book["status"] == "completed" and book["title"] == "Kept Title"
    # the saved chapter is charged once, and its summary is brought up to date
    assert book["burned_nc"] == 900 and writer["summarized"] == 3
    assert db.call(credits.get_balance, ids["user_id"]) == BALANCE + RESERVED - 900


def test_a_cancelled_run_keeps_the_hold_so_it_can_resume(db, writer, monkeypatch):
    def cancelled(*a, **k):
        raise asyncio.CancelledError()

    monkeypatch.setattr(generation, "generate_chapter_content", cancelled)
    ids = db.call(_stalled_book, 60)

    async def run():
        try:
            await generation.run_generation(ids["book_id"])
        except asyncio.CancelledError:
            pass

    db.call(run)
    book, _ = db.call(_rows, ids["book_id"])
    assert book["settled"] is False and book["status"] == "generating"
    assert db.call(credits.get_balance, ids["user_id"]) == BALANCE


@pytest.fixture
def spawned(monkeypatch):
    calls = []

    async def spawn(book_id):
        calls.append(book_id)

    monkeypatch.setattr(books, "spawn_generation", spawn)
    return calls


def test_opening_a_stalled_book_restarts_it_once(client, db, spawned):
    ids = db.call(_stalled_book, 60)
    cookies = cookies_for(ids["user_id"])
    for _ in range(3):
        assert client.get(f"/api/books/{ids['book_id']}", cookies=cookies).status_code == 200
    assert spawned == [ids["book_id"]]


def test_a_book_still_being_written_is_left_alone(client, db, spawned):
    ids = db.call(_stalled_book, 2)
    client.get(f"/api/books/{ids['book_id']}", cookies=cookies_for(ids["user_id"]))
    assert spawned == []

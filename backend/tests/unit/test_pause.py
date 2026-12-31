"""When a model is down the book pauses and resumes later; paid books never
drop to the free writer."""
import asyncio

import pytest

import books
import chat_providers
import credits
import generation
from conftest import cookies_for
from db import get_pool

PAID = {"style": "hunter_thomason", "book_type": "novel", "genre": "", "tone": ""}
RESERVED, BALANCE = 5000, 3000


def _down(*a, **k):
    raise chat_providers.ModelUnavailable("down")


class _NoFreeWriter:
    def __getattr__(self, name):
        raise AssertionError("the free writer was used for a paid book")


def test_a_paid_chapter_never_falls_back_to_the_free_writer(monkeypatch):
    monkeypatch.setattr(generation, "client", _NoFreeWriter())
    monkeypatch.setattr(generation.chat_providers, "chat_complete", _down)
    with pytest.raises(chat_providers.ModelUnavailable):
        generation._chat_for_chapter(PAID, [])
    with pytest.raises(chat_providers.ModelUnavailable):
        generation._chat_for_chapter(dict(PAID, book_type="nonfiction"), [])


def test_behind_the_scenes_steps_of_a_paid_book_use_a_paid_model(monkeypatch):
    seen = []
    monkeypatch.setattr(generation, "client", _NoFreeWriter())
    monkeypatch.setattr(generation.chat_providers, "chat_complete", lambda p, m, msgs, **k: seen.append((p, m)) or "{}")
    generation.update_story_state(PAID, "text", 3)
    assert seen == [("openrouter", generation.NONFICTION_MODEL)]


def test_every_provider_failure_is_reported_the_same_way(monkeypatch):
    monkeypatch.delenv("VENICE_API_KEY", raising=False)
    with pytest.raises(chat_providers.ModelUnavailable):
        chat_providers.chat_complete("venice", "m", [])


async def _book():
    pool = await get_pool()
    u = await pool.fetchrow(
        "insert into users (email, password_hash, name, credit_balance, last_stipend_at) "
        "values ($1,'h','U',$2,now()) returning id", f"p_{id(object())}@fantm.ink", BALANCE)
    b = await pool.fetchrow(
        "insert into books (user_id, title, book_type, length, prompt, style, outline, total_chapters, status, "
        "reserved_nc, settled) values ($1,'T','novel','short',$2,'hunter_thomason',$3,1,'generating',$4,false) returning id",
        u["id"], "p" * 20, [{"title": "One", "summary": "s"}], RESERVED)
    return str(u["id"]), str(b["id"])


async def _get(book_id):
    pool = await get_pool()
    return dict(await pool.fetchrow("select * from books where id=$1", book_id))


async def _age(book_id):
    pool = await get_pool()
    await pool.execute("update books set updated_at = now() - interval '11 minutes' where id=$1", book_id)


def test_an_outage_pauses_the_book_and_it_resumes_later(client, db, monkeypatch):
    started = []

    async def spawn(book_id):
        started.append(book_id)

    monkeypatch.setattr(books, "spawn_generation", spawn)
    monkeypatch.setattr(generation, "generate_chapter_content", _down)
    user_id, book_id = db.call(_book)
    db.call(generation.run_generation, book_id)
    book = db.call(_get, book_id)
    assert book["status"] == "paused" and book["settled"] is False and "try again" in book["error"]
    assert db.call(credits.get_balance, user_id) == BALANCE

    cookies = cookies_for(user_id)
    assert client.get(f"/api/books/{book_id}", cookies=cookies).json()["status"] == "paused" and started == []
    db.call(_age, book_id)
    out = client.get(f"/api/books/{book_id}", cookies=cookies).json()
    assert started == [book_id] and out["status"] == "generating" and out["error"] is None

    monkeypatch.setattr(generation, "generate_chapter_content", lambda *a, **k: "word " * 100)
    monkeypatch.setattr(generation, "update_story_state", lambda *a, **k: {})
    db.call(generation.run_generation, book_id)
    assert db.call(_get, book_id)["status"] == "completed"

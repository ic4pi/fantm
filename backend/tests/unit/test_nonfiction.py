"""Nonfiction books: real sources only, numbered citations, a References list."""
import asyncio
import socket

import pytest

import books
import generation
import importer
import references
from conftest import cookies_for
from db import get_pool
from pdf_export import build_book_pdf
from test_book_lifecycle import START_BALANCE, _get_book, _make_user

BODY = {"book_type": "nonfiction", "prompt": "how lighthouses changed shipping", "length": "short",
        "style": "house", "sources": ["Smith, Lights at Sea: lamps cut wrecks"]}

WIKI = {"title": "Lighthouse", "authors": "Wikipedia", "year": "", "url": "https://en.wikipedia.org/wiki/Lighthouse",
        "excerpt": "A lighthouse is a tower."}


@pytest.fixture
def user(db, monkeypatch):
    monkeypatch.setattr(books, "run_generation", lambda *a, **k: asyncio.sleep(0))
    uid = db.call(_make_user, START_BALANCE)
    return {"id": uid, "cookies": cookies_for(uid)}


def test_create_accepts_nonfiction_and_keeps_the_sources(client, db, user):
    r = client.post("/api/books", json=BODY, cookies=user["cookies"])
    assert r.status_code == 200, r.text
    assert db.call(_get_book, r.json()["id"])["bible"]["sources"] == BODY["sources"]


def test_own_sources_are_used_and_nothing_is_looked_up(monkeypatch):
    monkeypatch.setattr(references, "search_all", lambda q: pytest.fail("searched"))
    refs = references.collect_references({"bible": {"sources": BODY["sources"]}})
    assert refs == [{"n": 1, "title": BODY["sources"][0], "authors": "", "year": "", "url": "",
                     "excerpt": BODY["sources"][0]}]


def test_a_pasted_link_is_read_and_an_unreadable_one_is_not_citable(monkeypatch):
    monkeypatch.setattr(references, "read_link", lambda url: ("Keeper diaries", "Fog for nine days.") if "good" in url else None)
    refs = references.collect_references({"bible": {"sources": ["https://good.example/a", "https://bad.example/b"]}})
    assert (refs[0]["n"], refs[0]["title"], refs[0]["excerpt"]) == (1, "Keeper diaries", "Fog for nine days.")
    assert refs[1]["n"] is None and refs[1]["url"] == "https://bad.example/b"


def test_without_sources_they_are_looked_up_and_only_readable_ones_are_numbered(monkeypatch):
    bare = {"title": "A Book", "authors": "Ann", "year": "1990", "url": "https://openlibrary.org/x", "excerpt": ""}
    monkeypatch.setattr(references, "search_queries", lambda book: ["lighthouses"])
    monkeypatch.setattr(references, "relevant", lambda book, found: found)
    monkeypatch.setattr(references, "search_all", lambda q: [bare, dict(WIKI), dict(WIKI)])
    refs = references.collect_references({"bible": {}})
    assert [(r["title"], r["n"]) for r in refs] == [("Lighthouse", 1), ("A Book", None)]


def test_nothing_citable_is_an_error(monkeypatch):
    monkeypatch.setattr(references, "search_queries", lambda book: ["x"])
    monkeypatch.setattr(references, "relevant", lambda book, found: found)
    monkeypatch.setattr(references, "search_all", lambda q: [])
    with pytest.raises(RuntimeError, match="sources"):
        references.collect_references({"bible": {}})


def test_private_addresses_are_never_fetched(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(2, 1, 6, "", ("10.0.0.5", 80))])
    assert references.is_public_url("http://internal.example/") is False
    assert references.is_public_url("file:///etc/passwd") is False


def test_citations_to_sources_that_do_not_exist_are_removed():
    refs = [{"n": 1}, {"n": 2}, {"n": None}]
    text = "Lamps helped [1]. Wrecks fell [7]. Both [1, 9] agree [2][3]."
    assert references.strip_bad_citations(text, refs) == "Lamps helped [1]. Wrecks fell. Both [1] agree [2]."


def test_chapter_prompt_for_nonfiction_carries_sources_and_forbids_invention(monkeypatch):
    seen = {}
    monkeypatch.setattr(generation, "_chat_for_chapter", lambda book, messages, **k: seen.update(m=messages) or "ok")
    book = {"book_type": "nonfiction", "genre": "", "tone": "", "bible": {"references": [dict(WIKI, n=1)]}}
    generation.generate_chapter_content(book, {"title": "t", "summary": "s"}, 0, 5)
    system, prompt = seen["m"][0]["content"], seen["m"][1]["content"]
    assert "never invent" in system.lower() and "[1] Lighthouse" in prompt and "A lighthouse is a tower." in prompt


def test_novel_prompt_is_untouched(monkeypatch):
    seen = {}
    monkeypatch.setattr(generation, "_chat_for_chapter", lambda book, messages, **k: seen.update(m=messages) or "ok")
    generation.generate_chapter_content({"book_type": "novel", "genre": "", "tone": ""}, {"title": "t", "summary": "s"}, 0, 5)
    assert "Sources" not in seen["m"][1]["content"] and "never invent" not in seen["m"][0]["content"].lower()


def test_generation_saves_references_and_cleans_citations(client, db, monkeypatch):
    monkeypatch.setattr(books, "run_generation", lambda *a, **k: asyncio.sleep(0))
    uid = db.call(_make_user, START_BALANCE)
    book_id = client.post("/api/books", json=BODY, cookies=cookies_for(uid)).json()["id"]
    monkeypatch.setattr(generation, "generate_outline", lambda book, tables=None: {"title": "T", "chapters": [{"title": "a", "summary": "b"}]})
    monkeypatch.setattr(generation, "generate_chapter_content", lambda *a, **k: "True [1]. False [5].")
    monkeypatch.setattr(generation, "update_story_state", lambda *a, **k: {})
    db.call(generation.run_generation, book_id)

    async def chapter():
        pool = await get_pool()
        return await pool.fetchval("select content from chapters where book_id=$1", book_id)

    assert db.call(chapter) == "True [1]. False."
    assert db.call(_get_book, book_id)["bible"]["references"][0]["n"] == 1


def test_imported_notes_carry_nonfiction_and_sources():
    text = "BOOK TYPE: Nonfiction\nTITLE: Lamps\nPREMISE: how lamps work\nSOURCES:\nhttps://a.example\nSmith, Lights"
    out = importer.extract_bible(text)
    assert out["book_type"] == "nonfiction" and out["sources"] == ["https://a.example", "Smith, Lights"]


def test_pdf_builds_with_references():
    book = {"title": "T", "bible": {"references": [dict(WIKI, n=1, title="A & B <c>")]}}
    assert build_book_pdf(book, [{"index": 0, "title": "a", "content": "x [1]"}]).startswith(b"%PDF")

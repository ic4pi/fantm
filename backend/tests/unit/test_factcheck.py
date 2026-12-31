"""The paid fact check on a finished nonfiction book, and the author's review of it."""
import json

import pytest

import books
import chat_providers
import credits
import factcheck
import pricing
import references
from conftest import cookies_for
from db import get_pool

TEXT = "Lamps cut wrecks. Keepers never slept. The lamp was lit in 1700."
BALANCE = 9000


async def _book(status="completed", book_type="nonfiction"):
    pool = await get_pool()
    u = await pool.fetchrow(
        "insert into users (email, password_hash, name, credit_balance, last_stipend_at) "
        "values ($1,'h','U',$2,now()) returning id", f"f_{id(object())}@fantm.ink", BALANCE)
    bible = {"references": [{"n": 1, "title": "Lights", "url": "https://x.example", "excerpt": "Lamps cut wrecks."}]}
    b = await pool.fetchrow(
        "insert into books (user_id, title, book_type, length, prompt, status, bible) "
        "values ($1,'T',$2,'short',$3,$4,$5) returning id", u["id"], book_type, "p" * 20, status, bible)
    c = await pool.fetchrow(
        "insert into chapters (book_id, index, title, content, status) values ($1,0,'One',$2,'done') returning id",
        b["id"], TEXT)
    return {"user": str(u["id"]), "book": str(b["id"]), "chapter": str(c["id"])}


async def _content(chapter_id):
    pool = await get_pool()
    return await pool.fetchval("select content from chapters where id=$1", chapter_id)


@pytest.fixture
def checker(monkeypatch):
    seen = {}

    def reply(provider, model, messages, **k):
        seen["prompt"] = messages[-1]["content"]
        return json.dumps({"flags": [
            {"sentence": "Keepers never slept.", "verdict": "unverified", "reason": "no source", "source": None},
            {"sentence": "The lamp was lit in 1700.", "verdict": "wrong", "reason": "no", "source": 1},
            {"sentence": "A sentence that is not in the chapter.", "verdict": "wrong", "reason": "x"}]})

    monkeypatch.setattr(chat_providers, "chat_complete", reply)
    monkeypatch.setattr(references, "read_link", lambda url, limit=0: ("Lights", "Lamps cut wrecks. " + "deep fact " * 300))
    return seen


@pytest.fixture
def jobs(monkeypatch):
    calls = []

    async def spawn(book_id):
        calls.append(book_id)

    monkeypatch.setattr(books, "spawn_factcheck", spawn)
    return calls


def _start(client, ids):
    return client.post(f"/api/books/{ids['book']}/factcheck", cookies=cookies_for(ids["user"]))


def test_starting_a_check_charges_once(client, db, jobs):
    ids = db.call(_book)
    assert _start(client, ids).json()["factcheck"]["status"] == "running"
    assert _start(client, ids).status_code == 200
    assert jobs == [ids["book"]]
    assert db.call(credits.get_balance, ids["user"]) == BALANCE - pricing.FACTCHECK_COST


@pytest.mark.parametrize("status,book_type", [("generating", "nonfiction"), ("completed", "novel")])
def test_only_finished_nonfiction_can_be_checked(client, db, jobs, status, book_type):
    ids = db.call(_book, status, book_type)
    assert _start(client, ids).status_code == 400
    assert db.call(credits.get_balance, ids["user"]) == BALANCE


def test_the_report_keeps_only_real_sentences_and_reads_the_whole_source(client, db, jobs, checker):
    ids = db.call(_book)
    _start(client, ids)
    db.call(factcheck.run_factcheck, ids["book"])
    report = client.get(f"/api/books/{ids['book']}", cookies=cookies_for(ids["user"])).json()["factcheck"]
    assert report["status"] == "done"
    assert [(f["sentence"], f["verdict"]) for f in report["flags"]] == [
        ("Keepers never slept.", "unverified"), ("The lamp was lit in 1700.", "wrong")]
    assert "deep fact" in checker["prompt"]


def test_a_failed_check_is_refunded(client, db, jobs, monkeypatch):
    monkeypatch.setattr(chat_providers, "chat_complete", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down")))
    monkeypatch.setattr(references, "read_link", lambda url, limit=0: None)
    ids = db.call(_book)
    _start(client, ids)
    db.call(factcheck.run_factcheck, ids["book"])
    assert db.call(credits.get_balance, ids["user"]) == BALANCE
    assert _start(client, ids).json()["factcheck"]["status"] == "running"


def test_the_author_decides_each_flag(client, db, jobs, checker):
    ids = db.call(_book)
    _start(client, ids)
    db.call(factcheck.run_factcheck, ids["book"])
    cookies = cookies_for(ids["user"])
    url = f"/api/books/{ids['book']}/factcheck/"
    assert db.call(_content, ids["chapter"]) == TEXT  # nothing changes on its own
    assert client.post(url + "1", json={"action": "remove"}, cookies=cookies).status_code == 200
    r = client.post(url + "2", json={"action": "rewrite", "text": "The lamp was lit later."}, cookies=cookies)
    assert [f["resolution"] for f in r.json()["factcheck"]["flags"]] == ["removed", "rewritten"]
    assert db.call(_content, ids["chapter"]) == "Lamps cut wrecks. The lamp was lit later."
    assert client.post(url + "1", json={"action": "keep"}, cookies=cookies).status_code == 409


def test_claude_is_not_sent_a_temperature(monkeypatch):
    sent = {}

    class Http:
        def __init__(self, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False

        def post(self, url, json, headers):
            sent.update(json)

            class R:
                def raise_for_status(self): pass
                def json(self): return {"content": [{"type": "text", "text": "ok"}]}
            return R()

    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    monkeypatch.setattr(chat_providers.httpx, "Client", Http)
    assert chat_providers.chat_complete("anthropic", "claude-sonnet-5", [{"role": "user", "content": "hi"}]) == "ok"
    assert "temperature" not in sent

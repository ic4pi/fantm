"""Bible books cite fetched verses, chapters stay on their own subject, and
leaked prompt labels never reach the page."""
import asyncio

import pytest

import books
import generation
import pdf_export
import references
from conftest import cookies_for
from db import get_pool
from test_book_lifecycle import START_BALANCE, _get_book, _make_user

BIBLE_BOOK = {"book_type": "nonfiction", "prompt": "What if the Bible's labels were flipped?",
              "genre": "", "tone": "", "bible": {}, "style": "hunter_thomason",
              "outline": [{"title": "Introduction"}, {"title": "Chapter 1: The Garden"}],
              "running_summary": "OLD SUMMARY", "plot_threads": ["a thread"]}
VERSE = {"n": 1, "title": "Genesis 2:17 (KJV)", "authors": "", "year": "", "url": "u",
         "excerpt": "thou shalt surely die", "verse": True}


def test_a_bible_book_never_searches_the_web(monkeypatch):
    monkeypatch.setattr(references, "search_all", lambda q: pytest.fail("searched"))
    assert references.collect_references(BIBLE_BOOK) == []


def test_off_topic_search_results_are_thrown_out(monkeypatch):
    found = [references._ref("Lighthouse", excerpt="a tower"), references._ref("Tax inversion", excerpt="taxes")]
    monkeypatch.setattr(references, "search_queries", lambda book: ["x"])
    monkeypatch.setattr(references, "search_all", lambda q: [dict(r, url=r["title"]) for r in found])
    monkeypatch.setattr(generation, "_chat", lambda *a, **k: '{"keep": [1]}')
    assert [r["title"] for r in references.collect_references({"prompt": "lighthouses"})] == ["Lighthouse"]


def test_chapter_passages_are_real_verse_text(monkeypatch):
    monkeypatch.setattr(generation, "_chat", lambda *a, **k: '{"passages": ["Genesis 2:17", "Nope 99:1"]}')
    monkeypatch.setattr(references, "_get_json", lambda url, params: {
        "reference": "Genesis 2:17", "text": "thou shalt\nsurely die\n"} if "Genesis" in url else {})
    got = references.chapter_passages(BIBLE_BOOK, {"title": "The Garden", "summary": "s"})
    assert [(r["title"], r["excerpt"], r["verse"]) for r in got] == [("Genesis 2:17 (KJV)", "thou shalt surely die", True)]


def test_no_verses_at_all_is_an_error(monkeypatch):
    monkeypatch.setattr(generation, "_chat", lambda *a, **k: '{"passages": []}')
    with pytest.raises(RuntimeError, match="verses"):
        references.chapter_passages(BIBLE_BOOK, {"title": "t", "summary": "s"})


def test_the_chapter_prompt_stays_on_its_own_story(monkeypatch):
    seen = {}
    monkeypatch.setattr(generation, "_chat_for_chapter", lambda book, messages, **k: seen.update(m=messages) or "ok")
    book = dict(BIBLE_BOOK, bible={"references": [VERSE]})
    generation.generate_chapter_content(book, {"title": "Chapter 1: The Garden", "summary": "s"}, 1, 5)
    prompt = seen["m"][1]["content"]
    assert "story so far" not in prompt.lower() and "OLD SUMMARY" not in prompt and "a thread" not in prompt
    assert "Introduction" in prompt and "punchline" in seen["m"][0]["content"] and "thou shalt surely die" in prompt


def test_nonfiction_is_written_by_the_stronger_model(monkeypatch):
    seen = []
    monkeypatch.setattr(generation.chat_providers, "chat_complete", lambda p, m, msgs, **k: seen.append((p, m)) or "ok")
    generation._chat_for_chapter(BIBLE_BOOK, [])
    assert seen == [("openrouter", "deepseek/deepseek-chat")]


def test_leaked_labels_and_repeated_conclusions_are_removed():
    dirty = "Eve ate. [story so far] Adam ate.\n\nStory so far:\n\nIn conclusion, the snake was right. In summary, yes."
    assert generation.clean_chapter(dirty) == "Eve ate. Adam ate.\n\nThe snake was right. Yes."


@pytest.mark.parametrize("title,heading", [
    ("Chapter 1: The Garden", "Chapter 1: The Garden"),
    ("Introduction: Cover the Names", "Introduction: Cover the Names"),
    ("The Garden", "Chapter 2: The Garden"),
])
def test_headings_are_not_doubled(title, heading):
    assert pdf_export.chapter_heading({"index": 1, "title": title}) == heading


def test_each_chapter_gets_only_its_own_verses(client, db, monkeypatch):
    monkeypatch.setattr(books, "run_generation", lambda *a, **k: asyncio.sleep(0))
    uid = db.call(_make_user, START_BALANCE)
    body = {"book_type": "nonfiction", "prompt": "the Bible flipped", "length": "short", "style": "house"}
    book_id = client.post("/api/books", json=body, cookies=cookies_for(uid)).json()["id"]
    monkeypatch.setattr(generation, "generate_outline", lambda book, tables=None: {
        "title": "T", "chapters": [{"title": "a", "summary": "s"}, {"title": "b", "summary": "s"}]})
    monkeypatch.setattr(references, "chapter_passages", lambda book, brief: [
        references._ref(f"Verse {brief['title']}", excerpt="x") | {"verse": True}])
    seen = []

    def write(book, *a, **k):
        seen.append([(r["n"], r["title"]) for r in book["bible"]["references"]])
        return "Text."

    monkeypatch.setattr(generation, "generate_chapter_content", write)
    monkeypatch.setattr(generation, "update_story_state", lambda *a, **k: {})
    db.call(generation.run_generation, book_id)
    assert seen == [[(1, "Verse a")], [(2, "Verse b")]]
    assert [r["title"] for r in db.call(_get_book, book_id)["bible"]["references"]] == ["Verse a", "Verse b"]


def test_a_preview_writes_nothing(client, db, monkeypatch):
    monkeypatch.setattr(books, "run_generation", lambda *a, **k: asyncio.sleep(0))
    uid = db.call(_make_user, START_BALANCE)
    body = {"book_type": "nonfiction", "prompt": "the Bible flipped", "length": "short", "style": "house"}
    book_id = client.post("/api/books", json=body, cookies=cookies_for(uid)).json()["id"]

    async def set_outline():
        pool = await get_pool()
        await pool.execute("update books set outline=$2 where id=$1", book_id, BIBLE_BOOK["outline"])

    db.call(set_outline)
    before = db.call(_get_book, book_id)
    monkeypatch.setattr(references, "chapter_passages", lambda book, brief: [dict(VERSE)])
    monkeypatch.setattr(generation.chat_providers, "chat_complete", lambda *a, **k: "In conclusion, it lied.")
    out = db.call(generation.preview_chapter, book_id, 1)
    assert "It lied." in out and "Genesis 2:17" in out and "Chapter 1: The Garden" in out
    assert db.call(_get_book, book_id) == before


def test_passages_from_one_chapter_are_fetched_without_gaps():
    got = references.merge_ranges(["Genesis 2:16-17", "Genesis 3:1-5", "Genesis 3:13", "Genesis 3:22-24",
                                   "Genesis 2:25", "Genesis 5:5", "1 Kings 3:5", "Psalms 119:1", "Psalms 119:150"])
    assert got == ["Genesis 2:16-25", "Genesis 3:1-24", "Genesis 5:5", "1 Kings 3:5", "Psalms 119:1", "Psalms 119:150"]


def test_a_long_passage_is_not_cut_off(monkeypatch):
    monkeypatch.setattr(references, "_get_json", lambda url, params: {"reference": "Genesis 3:1-24", "text": "x " * 1700})
    assert len(references.fetch_passage("Genesis 3:1-24")["excerpt"]) > 3000


def test_quotes_are_checked_against_the_cited_verse():
    refs = [{"n": 1, "excerpt": "Ye shall not surely die:"},
            {"n": 2, "excerpt": "And the eyes of them both were opened, and they knew that they were naked."}]
    assert references.check_quotes('He said *"Ye shall not surely die"* [1].', refs) == 'He said *"Ye shall not surely die"* [1].'
    assert references.check_quotes('Then "the eyes of them both were opened" [1].', refs) == 'Then "the eyes of them both were opened" [2].'
    assert references.check_quotes(
        'They ate. God said, "I was only joking about it" [1]. They left.', refs) == "They ate. They left."


def test_filler_lines_are_removed():
    text = "He lied.\n\nNow, here\u2019s the fun part.\n\nBut here\u2019s where the inversion gets spicy.\n\nThe snake was right."
    assert generation.clean_chapter(text) == "He lied.\n\nThe snake was right."


def test_a_short_nonfiction_chapter_is_expanded(monkeypatch):
    replies = iter(["too short", "word " * 800])
    monkeypatch.setattr(generation, "_chat_for_chapter", lambda *a, **k: next(replies))
    out = generation.generate_chapter_content(dict(BIBLE_BOOK, bible={"references": [VERSE]}), {"title": "t", "summary": "s"}, 1, 5)
    assert len(out.split()) == 800


def test_an_overused_not_x_but_y_line_gets_one_rewrite(monkeypatch):
    tic = "This isn\u2019t shame\u2014it\u2019s birth. Eve wasn\u2019t deceived\u2014she was first. "
    assert generation.count_tic(tic) == 2
    assert generation.count_tic("It isn't a cover-up; it's a tool. The snake was not lying.") == 1
    replies = iter([tic + "word " * 800, "word " * 800])
    monkeypatch.setattr(generation, "_chat_for_chapter", lambda *a, **k: next(replies))
    out = generation.generate_chapter_content(dict(BIBLE_BOOK, bible={"references": [VERSE]}), {"title": "t", "summary": "s"}, 1, 5)
    assert generation.count_tic(out) == 0


def test_verse_picking_asks_for_ages_at_death(monkeypatch):
    seen = {}
    monkeypatch.setattr(generation, "_chat", lambda messages, **k: seen.update(p=messages[0]["content"]) or '{"passages": ["Genesis 5:5"]}')
    monkeypatch.setattr(references, "_get_json", lambda url, params: {"reference": "Genesis 5:5", "text": "nine hundred and thirty years: and he died."})
    references.chapter_passages(BIBLE_BOOK, {"title": "The Garden", "summary": "s"})
    assert "age at death" in seen["p"]

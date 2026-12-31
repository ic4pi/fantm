"""Fact check for a finished nonfiction book.

A second model compares each chapter with the full text of the book's sources
and flags sentences that are wrong or that nothing backs up. It only reports:
the author decides what changes. It is a model checking a model, so it can miss
things.
"""
import asyncio
import logging
import os

import chat_providers
import references
from credits import release_reservation
from db import get_pool

logger = logging.getLogger(__name__)

SOURCE_CHARS = 20000       # most read from any one source
PROMPT_SOURCE_CHARS = 60000  # most source text sent with one chapter

SYSTEM = (
    "You fact check one chapter of a nonfiction book against its sources. Flag only checkable factual claims: "
    "quotes, names, numbers, dates, events, what a text says, history and word meanings. Do not flag opinions, "
    "interpretation or the author's argument. \"wrong\" means a source or well-established fact contradicts it; "
    "\"unverified\" means the sources don't settle it. Respond ONLY with JSON: "
    '{"flags": [{"sentence": "copied exactly from the chapter", "verdict": "wrong|unverified", '
    '"reason": "one short line", "source": 1}]}'
)


def checker_model():
    if (os.environ.get("ANTHROPIC_API_KEY") or "").strip():
        return "anthropic", "claude-sonnet-5"
    from generation import NONFICTION_MODEL
    return "openrouter", NONFICTION_MODEL


def _full_sources(refs: list) -> str:
    """Numbered sources with as much of each as fits, re-read from the web
    since only a short piece is stored with the book."""
    cited = [r for r in refs if r.get("n")]
    share = max(1500, PROMPT_SOURCE_CHARS // max(1, len(cited)))
    blocks = []
    for r in cited:
        text = r.get("excerpt", "")
        if not r.get("verse") and r.get("url", "").startswith("http"):
            page = references.read_link(r["url"], limit=min(share, SOURCE_CHARS))
            if page and len(page[1]) > len(text):
                text = page[1]
        blocks.append(f"[{r['n']}] {r['title']}\n{text[:share]}")
    return "\n\n".join(blocks)


def _check_chapter(sources: str, content: str) -> list:
    from generation import _parse_json_loose

    provider, model = checker_model()
    raw = chat_providers.chat_complete(provider, model, [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": f"Sources:\n{sources or 'none'}\n\nChapter:\n{content}"},
    ], max_tokens=8000, temperature=0.0)
    return _parse_json_loose(raw)["flags"]


async def run_factcheck(book_id: str):
    pool = await get_pool()
    row = await pool.fetchrow("select * from books where id = $1", book_id)
    if not row or (row["factcheck"] or {}).get("status") != "running":
        return
    report = row["factcheck"]
    try:
        sources = await asyncio.to_thread(_full_sources, (row["bible"] or {}).get("references") or [])
        flags = []
        for ch in await pool.fetch("select id, title, content from chapters where book_id=$1 order by index", book_id):
            for f in await asyncio.to_thread(_check_chapter, sources, ch["content"]):
                sentence = str(f.get("sentence") or "").strip()
                # A flag the author can't find in the chapter can't be acted on.
                if not sentence or sentence not in ch["content"]:
                    continue
                flags.append({
                    "id": len(flags) + 1, "chapter_id": str(ch["id"]), "chapter": ch["title"], "sentence": sentence,
                    "verdict": "wrong" if f.get("verdict") == "wrong" else "unverified",
                    "reason": str(f.get("reason") or ""), "source": f.get("source"), "resolution": None,
                })
        report = report | {"status": "done", "model": checker_model()[1], "flags": flags}
        await pool.execute("update books set factcheck=$2 where id=$1", book_id, report)
    except Exception:
        logger.exception("Fact check failed for book %s", book_id)
        claimed = await pool.execute(
            "update books set factcheck=$2 where id=$1 and factcheck->>'status'='running'",
            book_id, report | {"status": "failed"})
        if claimed == "UPDATE 1":
            await release_reservation(str(row["user_id"]), report["cost"],
                                      f"Refund: fact check failed for '{row['title']}'", related_book_id=book_id)

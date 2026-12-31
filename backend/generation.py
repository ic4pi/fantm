import os
import json
import re
import asyncio
import logging
import hashlib
from urllib.parse import quote
from datetime import datetime, timezone
from groq import Groq
from json_repair import repair_json
import pricing
import chat_providers
import references
from credits import settle_reservation
from db import get_pool

logger = logging.getLogger(__name__)

_GROQ_KEY = (os.environ.get("GROQ_API_KEY") or "").strip()
# Groq is optional now: without its key the House model runs on OpenRouter.
client = Groq(api_key=_GROQ_KEY) if _GROQ_KEY else None
MODEL = (os.environ.get("GROQ_MODEL") or "llama-3.3-70b-versatile").strip()
HOUSE_OPENROUTER_MODEL = "meta-llama/llama-3.3-70b-instruct"

LENGTH_CHAPTERS = {"short": 5, "medium": 8, "long": 12}
TYPE_LABELS = {"novel": "novel", "memoir": "memoir", "biography": "biography", "nonfiction": "nonfiction"}

NONFICTION_RULES = (
    "This is NONFICTION. State only what is true. Never invent people, quotes, events, dates, statistics or sources. "
    "Cite with the source's number in square brackets, like [2], right after the claim, and only for what that "
    "source's text actually says. Leave a claim uncited rather than cite a source that doesn't support it. "
    "Do not write your own reference list."
)


def _is_paid(book) -> bool:
    return bool(book) and book.get("style", "house") != "house"


def _chat(messages, max_tokens=2000, temperature=0.85, book=None):
    """A paid book's bookkeeping never touches the free model. Otherwise: House-model chat — always Groq, regardless of the book's chosen
    style. Used for outline generation and continuity-state tracking,
    which are internal bookkeeping calls, not the voice being paid for.
    Runs on OpenRouter when no GROQ_API_KEY is set."""
    if _is_paid(book):
        return chat_providers.chat_complete(
            "openrouter", NONFICTION_MODEL, messages, max_tokens=max_tokens, temperature=temperature
        )
    if client is None:
        return chat_providers.chat_complete(
            "openrouter", HOUSE_OPENROUTER_MODEL, messages, max_tokens=max_tokens, temperature=temperature
        )
    have_openrouter = bool((os.environ.get("OPENROUTER_API_KEY") or "").strip())
    for attempt in range(3):
        try:
            completion = client.chat.completions.create(
                model=MODEL, messages=messages, temperature=temperature, max_completion_tokens=max_tokens
            )
            return completion.choices[0].message.content
        except Exception as e:
            # A retired/unavailable model never recovers on retry — go straight
            # to OpenRouter instead of failing the whole run.
            if have_openrouter and (type(e).__name__ == "NotFoundError" or attempt == 2):
                logger.warning("Groq failed (%s: %s) — falling back to OpenRouter.", type(e).__name__, e)
                return chat_providers.chat_complete(
                    "openrouter", HOUSE_OPENROUTER_MODEL, messages, max_tokens=max_tokens, temperature=temperature
                )
            if attempt == 2:
                raise chat_providers.ModelUnavailable(f"House model: {e}") from e
            logger.warning("Groq call failed (attempt %s): %s", attempt + 1, e)
    return ""


def _resolve_style_provider(book: dict) -> tuple[str, str]:
    """Which (provider, model) actually writes this book's chapters. For
    Chimera Blend, the primary style's model does the writing — its prompt
    text is instructed to fuse in the secondary voice — since one call
    needs one concrete model regardless of how many voices it's blending."""
    style = book.get("style", "house")
    if style == pricing.CHIMERA_KEY:
        primary_key = book.get("style_secondary_a", "anne_rousseau")
        primary = pricing.WRITER_STYLES.get(primary_key, pricing.WRITER_STYLES["house"])
        return primary["provider"], primary["model"]
    entry = pricing.WRITER_STYLES.get(style, pricing.WRITER_STYLES["house"])
    return entry["provider"], entry["model"]


NONFICTION_MODEL = (os.environ.get("NONFICTION_MODEL") or "deepseek/deepseek-chat").strip()

MIN_NONFICTION_WORDS = 700

BIBLE_RULES = (
    "Stick to the one subject named in this chapter's title. Where it is a story, tell it in order: what God did, "
    "what the one cast as the villain did, then the verses that show it, quoted word for word from the sources "
    "with book and chapter:verse, then your punchline. Quote no verse that isn't in the sources."
)

_LABELS = r"(?:story so far|running summary|story bible|chapter brief|sources)"


def clean_chapter(text: str) -> str:
    """Strip instruction labels the writer copied into the prose, and the
    "In conclusion" habit."""
    text = re.sub(rf"(?im)^[ \t]*[#*]*{_LABELS}[*]*[ \t]*:[*]*[ \t]*$", "", text)
    text = re.sub(rf"(?i)[ \t]*[\[(][ \t]*{_LABELS}\b[^\])\n]*[\])]", "", text)
    text = re.sub(
        r"(?i)(^|[.!?\"\u201d]\s+)(?:in conclusion|in summary|to conclude|to sum up),\s*(\w)",
        lambda m: m.group(1) + m.group(2).upper(), text, flags=re.M,
    )
    text = re.sub(
        r"(?im)^[ \t]*(?:(?:but|now|and)[, ]+)?(?:here[\u2019']s (?:the fun part|where [^.\n]*spicy)|let[\u2019']s recap)[^.:\n]*[.:]?[ \t]*$",
        "", text,
    )
    return re.sub(r"\n{3,}", "\n\n", text).strip()


_TIC = re.compile(
    r"(?i)(?:\b(?:isn|wasn|aren|weren)[\u2019']t|\bnot)\b[^.!?;\n\u2014]{0,60}[.;\u2014]\s*"
    r"(?:it|this|that|he|she|they)(?:[\u2019'](?:s|re)| is| was| are| were)\b"
)


def count_tic(text: str) -> int:
    """How often the "it isn't X, it's Y" construction appears."""
    return len(_TIC.findall(text))


def _chat_for_chapter(book: dict, messages, max_tokens=2200, temperature=0.85, strict=False) -> str:
    """Writes the chapter prose with the model the book is paying for. A paid
    book never drops to another writer: if its model is down it raises, and
    the book pauses until it is back."""
    if book.get("book_type") == "nonfiction":
        # The style keeps its voice (it is in the prompt); a stronger model does the writing.
        try:
            return chat_providers.chat_complete(
                "openrouter", NONFICTION_MODEL, messages, max_tokens=max_tokens, temperature=0.7)
        except chat_providers.ModelUnavailable:
            if strict or _is_paid(book):
                raise
            logger.warning("Nonfiction model unavailable — using the House model for this free book.")
    provider, model = _resolve_style_provider(book)
    if provider == "groq":
        return _chat(messages, max_tokens=max_tokens, temperature=temperature)
    return chat_providers.chat_complete(provider, model, messages, max_tokens=max_tokens, temperature=temperature)


def _parse_json_loose(text: str) -> dict:
    text = text.strip()
    text = re.sub(r"^```(json)?", "", text).strip()
    text = re.sub(r"```$", "", text).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1:
        text = text[start:end + 1]
    try:
        out = json.loads(repair_json(text))
    except json.JSONDecodeError:
        out = None
    if not isinstance(out, dict):
        raise chat_providers.ModelUnavailable("The model's reply couldn't be read.")
    return out


POV_LABELS = {
    "first_person": 'first person ("I")',
    "third_limited": "third person limited — stay close to one character's perspective at a time",
    "third_omniscient": "third person omniscient",
    "second_person": 'second person ("you")',
}


def _render_bible(book: dict) -> str:
    """The author's fixed Story Bible choices (setting, POV, themes...) as
    plain text. Rendered into the outline AND every chapter — these used to
    live only in the prompt the outline reads, so chapter 6 never saw them."""
    bible = book.get("bible") or {}
    lines = []
    if bible.get("subject"):
        lines.append(f"Subject: {bible['subject']}")
    if bible.get("period"):
        lines.append(f"Time period covered: {bible['period']}")
    if bible.get("setting"):
        lines.append(f"Setting: {bible['setting']}")
    if bible.get("backstory"):
        lines.append(f"Backstory: {bible['backstory']}")
    if bible.get("themes"):
        lines.append("Themes to explore: " + "; ".join(bible["themes"]))
    if bible.get("pov") in POV_LABELS:
        lines.append(f"Point of view: write in {POV_LABELS[bible['pov']]}")
    if bible.get("influences"):
        lines.append(f"Influences (draw on their voice, pacing and structure — never copy their text): {bible['influences']}")
    if bible.get("style_notes"):
        lines.append(f"Author's style notes: {bible['style_notes']}")
    if bible.get("special_instructions"):
        lines.append(f"Author's special instructions — follow these throughout: {bible['special_instructions']}")
    return "\n".join(lines)


def generate_outline(book: dict, reference_tables: list = None) -> dict:
    n_chapters = LENGTH_CHAPTERS.get(book["length"], 8)
    label = TYPE_LABELS.get(book["book_type"], "book")
    system = (
        f"You are a master {label} writer and story architect. "
        "Design a coherent long-form book outline. Respond ONLY with valid raw JSON, no markdown fences, no commentary."
    )
    seed_characters = book.get("characters") or []
    characters_block = ""
    if seed_characters:
        listed = "\n".join(
            f"- {c.get('name')} ({c.get('role', '')}): {c.get('description', '')}" for c in seed_characters
        )
        characters_block = (
            "\nThe author has already defined these characters — use them exactly as given "
            "(do not rename, contradict, or replace them; you may add supporting characters as needed). "
            f'Your JSON response\'s "characters" list must include all of them verbatim:\n{listed}\n'
        )
    world_rules = book.get("world_rules") or []
    world_rules_block = ""
    if world_rules:
        listed_rules = "\n".join(f"- {r}" for r in world_rules)
        world_rules_block = (
            "\nSpecial rules for how this world works, or story elements to draw on — "
            "these override normal-world logic where they apply. Not every one has to appear; "
            f"use what fits:\n{listed_rules}\n"
        )
    bible_desc = _render_bible(book)
    bible_block = f"\nStory bible — the author's fixed choices, follow them:\n{bible_desc}\n" if bible_desc else ""
    tables_desc = _render_reference_tables(reference_tables or [])
    tables_block = (
        "\nReference tables the author is tracking — treat them as canon and plan around them. "
        "A schedule fixes the order of events; a results table fixes who wins and by how much:\n"
        f"{tables_desc}\n"
    ) if tables_desc else ""
    fixed_title = (book.get("bible") or {}).get("title")
    title_block = f'\nThe author has titled this book "{fixed_title}" — use that exact title.\n' if fixed_title else ""
    reveals = (book.get("bible") or {}).get("reveals") or []
    reveals_block = ""
    if reveals:
        listed_reveals = "\n".join(f"- Chapter {r['chapter']}: {r['text']}" for r in reveals)
        reveals_block = (
            "\nPlanned reveals — each one must land in exactly the chapter given, and no earlier "
            f"chapter's summary may state or imply it:\n{listed_reveals}\n"
        )
    if book["book_type"] == "nonfiction":
        refs = (book.get("bible") or {}).get("references") or []
        system += (
            " This is NONFICTION: plan chapters around what the sources support, use an empty characters list "
            "unless real people are central, and make plot_threads the questions the book examines."
        )
        if refs:
            bible_block += f"\nSources the book is built on:\n{references.render_sources(refs)}\n"
    user = f"""Create a book outline for a {book['book_type']} with genre "{book['genre']}" and tone "{book['tone']}".
User's prompt/premise: {book['prompt']}
{title_block}{bible_block}{characters_block}{world_rules_block}{tables_block}{reveals_block}
The premise, character descriptions and plot threads are shown to the writer of EVERY chapter, including
chapter 1 — so write them as things stand at the START of the book: no endings, outcomes, twists or
secrets. Those belong only in the summary of the chapter where they happen.

Return JSON with this exact shape:
{{
  "title": "book title",
  "premise": "2-3 sentence setup of the story as it begins — no ending, no twists",
  "characters": [{{"name": "...", "role": "...", "description": "who they are at the start — no secrets, no fate"}}],
  "plot_threads": ["an open question the story will explore — not its answer"],
  "chapters": [{{"title": "...", "summary": "1-2 sentence summary of what happens"}}]
}}

{
    "Follow the author-provided chapter outline above for how many chapters there are and "
    "what happens in each one — do not default to a different chapter count."
    if "Author-provided chapter outline" in book.get("prompt", "")
    else f"Generate exactly {n_chapters} chapters that form a complete, coherent {label} arc with a beginning, middle and satisfying ending."
}"""
    raw = _chat([{"role": "system", "content": system}, {"role": "user", "content": user}], max_tokens=3000, temperature=0.9, book=book)
    return _parse_json_loose(raw)


def _style_prompt(book: dict) -> str:
    style = book.get("style", "house")
    if style == pricing.CHIMERA_KEY:
        primary = pricing.WRITER_STYLES.get(book.get("style_secondary_a", "anne_rousseau"), {}).get("prompt", "")
        secondary = pricing.WRITER_STYLES.get(book.get("style_secondary_b", "raymond_chandley"), {}).get("prompt", "")
        return f"Blend two voices (Chimera Blend): (1) {primary} (2) {secondary} Fuse both into one distinctive hybrid voice."
    return pricing.WRITER_STYLES.get(style, pricing.WRITER_STYLES["house"]).get("prompt", "")


MAX_TABLES_PROMPT_CHARS = 12000


def _row_chapter(row: dict, chapter_col: str):
    try:
        return int(str(row.get(chapter_col, "")).strip())
    except ValueError:
        return None


def _render_reference_tables(tables: list, chapter: int = None) -> str:
    """Freeform author tables (a sports schedule, a timeline, anything) as
    plain text the model can read and stay consistent with — e.g. not
    inventing a score that contradicts one the author already logged.

    A table with a "Chapter" column is gated when rendering for a given
    chapter: rows numbered after it are left out entirely, so the writer of
    chapter 2 never sees the finals score; rows for this chapter are marked;
    rows with no chapter number are plain reference and always shown. The
    outline (chapter=None) sees every row — it has to plan the whole book.

    Capped so 20 full tables can't crowd the chapter itself out of the
    model's context."""
    if not tables:
        return ""
    blocks = []
    for t in tables:
        columns = t.get("columns") or []
        rows = t.get("rows") or []
        if not rows or not columns:
            continue
        chapter_col = next((c for c in columns if c.strip().lower() == "chapter"), None)
        lines = []
        for row in rows:
            row_ch = _row_chapter(row, chapter_col) if chapter_col else None
            if chapter is not None and row_ch is not None and row_ch > chapter:
                continue
            line = " | ".join(str(row.get(col, "")) for col in columns)
            if chapter is not None and row_ch == chapter:
                line += "   <- happens in THIS chapter"
            lines.append(line)
        if lines:
            blocks.append(f"[{t.get('name', 'Table')}]\n{' | '.join(columns)}\n" + "\n".join(lines))
    text = "\n\n".join(blocks)
    if len(text) > MAX_TABLES_PROMPT_CHARS:
        text = text[:MAX_TABLES_PROMPT_CHARS] + "\n[...tables truncated]"
    return text


def _render_reveals(book: dict, chapter: int) -> str:
    """Author-planned reveals as this chapter's writer may know them: earlier
    ones as established fact, this chapter's as the job to do, later ones
    marked "hint" as clues it may plant but never state — and later ones
    without "hint" not at all, so there is nothing for it to leak."""
    reveals = (book.get("bible") or {}).get("reveals") or []
    past = [r["text"] for r in reveals if r["chapter"] < chapter]
    now = [r["text"] for r in reveals if r["chapter"] == chapter]
    hints = [r["text"] for r in reveals if r["chapter"] > chapter and r.get("hint")]
    parts = []
    if past:
        parts.append("Already revealed earlier (characters now know this):\n" + "\n".join(f"- {t}" for t in past))
    if now:
        parts.append("REVEAL IN THIS CHAPTER — this is where it comes out:\n" + "\n".join(f"- {t}" for t in now))
    if hints:
        parts.append(
            "Hidden truths — you may plant a subtle clue or misdirection, but never state, confirm, "
            "or let any character discover them in this chapter:\n" + "\n".join(f"- {t}" for t in hints)
        )
    return "\n\n".join(parts)


def generate_chapter_content(
    book: dict, chapter_brief: dict, chapter_index: int, total: int, reference_tables: list = None,
    strict: bool = False,
) -> str:
    characters_desc = "\n".join(f"- {c.get('name')} ({c.get('role', '')}): {c.get('description', '')}" for c in book.get("characters", []))
    threads_desc = "\n".join(f"- {t}" for t in book.get("plot_threads", []))
    world_rules_desc = "\n".join(f"- {r}" for r in book.get("world_rules", []))
    chapter = chapter_index + 1
    tables_desc = _render_reference_tables(reference_tables or [], chapter=chapter)
    bible_desc = _render_bible(book)
    reveals_desc = _render_reveals(book, chapter)
    label = TYPE_LABELS.get(book["book_type"], "book")
    style_instruction = _style_prompt(book)
    system = (
        f"You are a master {label} writer, writing chapter {chapter_index + 1} of {total}. "
        f"Tone: {book['tone']}. Genre: {book['genre']}. "
        + (f"{style_instruction} " if style_instruction else "")
        + "Write vivid, coherent, well-paced prose that continues the story forward without repeating earlier events. "
        "Write only what happens in this chapter: never narrate, summarize, predict or have a character know "
        "anything that happens later in the book. "
        "Do not include the chapter title or number in the body, output only the prose content."
    )
    sources_block = ""
    if book["book_type"] == "nonfiction":
        system = (
            f"You are a master nonfiction writer, writing chapter {chapter} of {total}. "
            f"Tone: {book['tone']}. Genre: {book['genre']}. "
            + (f"{style_instruction} " if style_instruction else "")
            + "Write clear, engaging prose that builds on earlier chapters without repeating them. "
            + NONFICTION_RULES
            + " Keep the order and the facts tidy; put the attitude in the wording."
            + " Write at least 700 words. Never announce what is coming (no \"here's the fun part\") and never recap."
            + " Use the \"it isn't X, it's Y\" construction at most once; state things directly."
            + (f" {BIBLE_RULES}" if references.is_bible_book(book) else "")
            + " Do not include the chapter title or number in the body, output only the prose content."
        )
        refs = (book.get("bible") or {}).get("references") or []
        sources_block = f"Sources (the only ones you may cite):\n{references.render_sources(refs)}\n\n"
    if chapter == total:
        position = "This is the final chapter — bring the story to a satisfying close."
    else:
        position = (
            f"This is chapter {chapter} of {total}. Leave the central conflict unresolved — "
            "end this chapter with the story still moving forward."
        )
    story_so_far = f"Story so far (running summary): {book.get('running_summary') or 'This is the first chapter.'}"
    if book["book_type"] == "nonfiction":
        # A summary of earlier chapters invites retelling them; titles are enough to avoid it.
        earlier = "; ".join(c.get("title", "") for c in (book.get("outline") or [])[:chapter_index])
        story_so_far = f"Earlier chapters, already covered — do not retell them: {earlier or 'none'}"
        characters_desc = threads_desc = ""
        if chapter != total:
            position = "Do not end with a summary or conclusion paragraph."
    user = f"""Book premise: {book.get('premise', '')}

Story bible (the author's fixed choices — follow them):
{bible_desc or 'N/A'}

Characters:
{characters_desc or 'N/A'}

Ongoing plot threads:
{threads_desc or 'N/A'}

Special world rules / satire elements (override normal-world logic where they apply; not all need to appear):
{world_rules_desc or 'N/A'}

Reference tables the author is tracking (canon — never contradict a logged date, opponent, score, result or fact):
{tables_desc or 'N/A'}

{reveals_desc + chr(10) + chr(10) if reveals_desc else ''}{story_so_far}

{position}

{sources_block}This chapter's brief — "{chapter_brief.get('title')}": {chapter_brief.get('summary')}

Write the full chapter now (aim for 700-1200 words)."""
    extra = {"strict": True} if strict else {}
    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    text = _chat_for_chapter(book, messages, max_tokens=2200, temperature=0.85, **extra)
    if book["book_type"] == "nonfiction" and len(text.split()) < MIN_NONFICTION_WORDS:
        longer = _chat_for_chapter(book, messages + [
            {"role": "assistant", "content": text},
            {"role": "user", "content": (
                f"That is under {MIN_NONFICTION_WORDS} words. Rewrite the whole chapter at 800-1000 words, going deeper "
                "into the same story and sources. No new topics, no padding, no recap. Output only the chapter.")},
        ], max_tokens=2200, temperature=0.85, **extra)
        text = max(text, longer, key=lambda t: len(t.split()))
    if book["book_type"] == "nonfiction" and count_tic(text) > 1:
        again = _chat_for_chapter(book, messages + [
            {"role": "assistant", "content": text},
            {"role": "user", "content": (
                "You used the \"it isn't X, it's Y\" construction over and over. Rewrite the chapter using it at most "
                "once; say things directly instead. Keep the length, quotes and citations. Output only the chapter.")},
        ], max_tokens=2200, temperature=0.85, **extra)
        if count_tic(again) < count_tic(text) and len(again.split()) >= 0.8 * len(text.split()):
            text = again
    return text


def _summary_word_budget(total_chapters: int) -> int:
    # Fixed 200-word cap loses early-chapter nuance by book's end on longer
    # books — scale the budget with how much story there'll be to compress.
    return max(200, 90 + 15 * total_chapters)


def update_story_state(book: dict, chapter_content: str, total_chapters: int = None) -> dict:
    budget = _summary_word_budget(total_chapters or len(book.get("outline", [])) or 5)
    system = "You track story continuity for a long-form book generator. Respond ONLY with valid raw JSON, no markdown fences, no commentary."
    user = f"""Current running summary: {book.get('running_summary') or 'None yet.'}
Current characters: {json.dumps(book.get('characters', []))}
Current plot threads: {json.dumps(book.get('plot_threads', []))}

New chapter content just written:
{chapter_content[:4000]}

Update and return JSON with this exact shape:
{{
  "running_summary": "updated running summary of the whole story so far, max {budget} words — preserve early plot details and setups that later chapters still need, not just recent events",
  "characters": [{{"name": "...", "role": "...", "description": "..."}}],
  "plot_threads": ["updated list of open plot threads"]
}}"""
    raw = _chat([{"role": "system", "content": system}, {"role": "user", "content": user}], max_tokens=max(1200, budget * 3), temperature=0.4, book=book)
    return _parse_json_loose(raw)




STYLE_SUFFIX = "moody gothic illustration, retro futuristic, cinematic dark atmosphere, detailed, no text, no watermark"


def _base_seed(book_id: str) -> int:
    return int(hashlib.sha256(book_id.encode()).hexdigest(), 16) % (10 ** 8)


def build_illustration_url(prompt: str, seed: int, width: int = 1024, height: int = 1024) -> str:
    full_prompt = f"{prompt}, {STYLE_SUFFIX}"
    encoded = quote(full_prompt, safe="")
    return f"https://image.pollinations.ai/prompt/{encoded}?width={width}&height={height}&seed={seed}&model=flux"


def build_cover_url(book_id: str, title: str, premise: str) -> str:
    return build_illustration_url(f"book cover art for '{title}': {premise[:200]}", _base_seed(book_id), width=1024, height=1536)


def build_chapter_illustration_url(book_id: str, idx: int, chapter_title: str, summary: str) -> str:
    return build_illustration_url(f"{chapter_title}: {summary[:200]}", _base_seed(book_id) + idx + 1, width=1024, height=576)


def _number_passages(refs: list, passages: list):
    """Give this chapter's verses their place in the book's reference list.
    Returns (what this chapter may use, the whole list)."""
    refs = list(refs)
    by_title = {r["title"]: r for r in refs}
    mine = [r for r in refs if not r.get("verse")]
    for p in passages:
        if p["title"] not in by_title:
            p = p | {"n": max((r["n"] or 0 for r in refs), default=0) + 1}
            refs.append(p)
            by_title[p["title"]] = p
        mine.append(by_title[p["title"]])
    return mine, refs


async def preview_chapter(book_id: str, index: int) -> str:
    """Write one chapter of an existing book and return it. Saves nothing and
    charges nothing; fails loudly rather than falling back to another model."""
    pool = await get_pool()
    book = dict(await pool.fetchrow("select * from books where id = $1", book_id))
    brief = book["outline"][index]
    bible = dict(book.get("bible") or {})
    bible.pop("references", None)
    book["bible"] = bible
    refs = await asyncio.to_thread(references.collect_references, book)
    if references.is_bible_book(book):
        passages = await asyncio.to_thread(references.chapter_passages, book, brief)
        refs, _ = _number_passages(refs, passages)
    book["bible"] = bible | {"references": refs}
    content = await asyncio.to_thread(
        generate_chapter_content, book, brief, index, len(book["outline"]), None, True)
    content = references.strip_bad_citations(clean_chapter(content), refs)
    if references.is_bible_book(book):
        content = references.check_quotes(content, refs)
    used = "\n".join(f"[{r['n']}] {r['title']}" for r in refs)
    return (f"=== {brief.get('title')} (model: {NONFICTION_MODEL}, {len(content.split())} words) ===\n\n"
            f"{content}\n\n=== Sources it was given ===\n{used}")


PAUSED_MESSAGE = (
    "We're experiencing issues with our writers. Your progress is saved and we'll try again in about "
    "10 minutes. You can leave this page; it restarts when you come back."
)


async def run_generation(book_id: str):
    pool = await get_pool()
    book_row = await pool.fetchrow("select * from books where id = $1", book_id)
    if not book_row:
        return
    book_doc = dict(book_row)
    if book_doc["settled"] or book_doc["status"] in ("completed", "failed"):
        return
    user_id = str(book_doc["user_id"])
    reserved = book_doc.get("reserved_nc", 0)
    actual_burn = 0
    multiplier = pricing.style_multiplier(
        book_doc.get("style", "house"),
        style_secondary_a=book_doc.get("style_secondary_a"),
        style_secondary_b=book_doc.get("style_secondary_b"),
    )
    try:
        chapters_brief = book_doc.get("outline") or []
        refs = (book_doc.get("bible") or {}).get("references") or []
        if not chapters_brief:
            seed_tables = [dict(t) for t in await pool.fetch("select name, columns, rows from book_tables where book_id=$1 order by created_at", book_id)]
            refs = []
            if book_doc["book_type"] == "nonfiction":
                refs = await asyncio.to_thread(references.collect_references, book_doc)
                book_doc["bible"] = (book_doc.get("bible") or {}) | {"references": refs}
                await pool.execute("update books set bible=$2 where id=$1", book_id, book_doc["bible"])
            outline = await asyncio.to_thread(generate_outline, book_doc, seed_tables)
            chapters_brief = outline.get("chapters", [])
            title = (book_doc.get("bible") or {}).get("title") or outline.get("title", book_doc["title"])
            premise = outline.get("premise", "")
            cover_image_url = build_cover_url(book_id, title, premise)
            await pool.execute(
                """update books set title=$2, premise=$3, characters=$4, plot_threads=$5, outline=$6,
                     total_chapters=$7, cover_image_url=$8, status='generating', updated_at=$9
                   where id=$1""",
                book_id, title, premise, outline.get("characters", []), outline.get("plot_threads", []),
                chapters_brief, len(chapters_brief), cover_image_url, datetime.now(timezone.utc),
            )
            book_row = await pool.fetchrow("select * from books where id = $1", book_id)
            book_doc = dict(book_row)

        # Anything already saved by an earlier run that died stays; a chapter it
        # was halfway through is thrown away and written again.
        await pool.execute("delete from chapters where book_id=$1 and status<>'done'", book_id)
        saved = {r["index"]: r for r in await pool.fetch(
            "select index, content, word_count from chapters where book_id=$1 order by index", book_id)}
        actual_burn = sum(round(r["word_count"] * multiplier) for r in saved.values())
        if saved:
            # The run may have died before recording its last chapter's summary.
            state = await asyncio.to_thread(update_story_state, book_doc, saved[max(saved)]["content"], len(chapters_brief))
            book_doc["running_summary"] = state.get("running_summary", book_doc.get("running_summary", ""))
            await pool.execute("update books set running_summary=$2 where id=$1", book_id, book_doc["running_summary"])

        for idx, brief in enumerate(chapters_brief):
            if idx in saved:
                continue
            chapter_row = await pool.fetchrow(
                """insert into chapters (book_id, index, title, content, word_count, status, image_url, created_at, updated_at)
                   values ($1,$2,$3,'',0,'generating',$4,$5,$5) returning id""",
                book_id, idx, brief.get("title", f"Chapter {idx + 1}"),
                build_chapter_illustration_url(book_id, idx, brief.get("title", ""), brief.get("summary", "")),
                datetime.now(timezone.utc),
            )
            chapter_id = chapter_row["id"]
            await pool.execute("update books set current_chapter=$2, updated_at=$3 where id=$1", book_id, idx + 1, datetime.now(timezone.utc))

            # Re-read characters/plot_threads/premise right before writing this
            # chapter — not just carrying the in-memory book_doc forward — so a
            # Story Bible edit made mid-generation actually reaches the next
            # not-yet-written chapter instead of being silently clobbered by
            # the continuity update below (which otherwise writes back
            # whatever book_doc already held before the user's edit).
            fresh = await pool.fetchrow("select characters, plot_threads, premise, world_rules, bible from books where id=$1", book_id)
            if fresh:
                book_doc["characters"] = fresh["characters"]
                book_doc["plot_threads"] = fresh["plot_threads"]
                book_doc["premise"] = fresh["premise"]
                book_doc["world_rules"] = fresh["world_rules"]
                book_doc["bible"] = fresh["bible"]
            reference_tables = [dict(t) for t in await pool.fetch("select name, columns, rows from book_tables where book_id=$1 order by created_at", book_id)]

            chapter_book, chapter_refs = book_doc, refs
            if book_doc["book_type"] == "nonfiction" and references.is_bible_book(book_doc):
                passages = await asyncio.to_thread(references.chapter_passages, book_doc, brief)
                chapter_refs, refs = _number_passages(refs, passages)
                await pool.execute("update books set bible=$2 where id=$1", book_id,
                                   (book_doc.get("bible") or {}) | {"references": refs})
                chapter_book = book_doc | {"bible": (book_doc.get("bible") or {}) | {"references": chapter_refs}}

            content = await asyncio.to_thread(
                generate_chapter_content, chapter_book, brief, idx, len(chapters_brief), reference_tables
            )
            content = clean_chapter(content)
            if book_doc["book_type"] == "nonfiction":
                content = references.strip_bad_citations(content, chapter_refs)
                if references.is_bible_book(book_doc):
                    content = references.check_quotes(content, chapter_refs)
            word_count = len(content.split())
            burn = round(word_count * multiplier)
            await pool.execute(
                "update chapters set content=$2, word_count=$3, status='done', updated_at=$4 where id=$1",
                chapter_id, content, word_count, datetime.now(timezone.utc),
            )
            actual_burn += burn
            await pool.execute("update books set burned_nc=$2 where id=$1", book_id, actual_burn)

            state = await asyncio.to_thread(update_story_state, book_doc, content, len(chapters_brief))
            book_doc["running_summary"] = state.get("running_summary", book_doc.get("running_summary", ""))
            book_doc["characters"] = state.get("characters", book_doc.get("characters", []))
            book_doc["plot_threads"] = state.get("plot_threads", book_doc.get("plot_threads", []))
            await pool.execute(
                "update books set running_summary=$2, characters=$3, plot_threads=$4, updated_at=$5 where id=$1",
                book_id, book_doc["running_summary"], book_doc["characters"], book_doc["plot_threads"], datetime.now(timezone.utc),
            )

        await pool.execute("update books set status='completed', updated_at=$2 where id=$1", book_id, datetime.now(timezone.utc))
    except chat_providers.ModelUnavailable:
        # Not the author's fault and likely temporary: keep the hold and the
        # saved chapters, and try again the next time the book is opened.
        logger.exception("Writer unavailable; pausing book %s", book_id)
        await pool.execute("update books set status='paused', error=$2, updated_at=$3 where id=$1",
                           book_id, PAUSED_MESSAGE, datetime.now(timezone.utc))
    except Exception as e:
        logger.exception("Generation failed for book %s", book_id)
        await pool.execute("update books set status='failed', error=$2, updated_at=$3 where id=$1", book_id, str(e), datetime.now(timezone.utc))
    finally:
        # The estimate was already debited as a hold when the book was
        # requested; this reconciles it against the words actually written, so
        # a book that came in under estimate refunds the difference and one
        # that failed part-way only charges for the chapters it produced.
        # Guarded by a one-shot flag: settling twice would refund twice. A run
        # that was cancelled mid-book keeps the hold, so it can be resumed.
        claimed = await pool.execute(
            "update books set settled=true, burned_nc=$2 where id=$1 and settled=false "
            "and status in ('completed','failed')",
            book_id, actual_burn,
        )
        if claimed == "UPDATE 1":
            try:
                fresh = await pool.fetchrow("select title, status from books where id = $1", book_id)
                title = (fresh["title"] if fresh else None) or "book"
                status = fresh["status"] if fresh else None
                if status == "failed":
                    note = f"Settled failed generation of '{title}' ({actual_burn} NC used of {reserved} NC reserved)"
                else:
                    note = f"Settled generation of '{title}' ({actual_burn} NC used of {reserved} NC reserved)"
                await settle_reservation(user_id, reserved, actual_burn, note, related_book_id=book_id)
            except Exception:
                logger.exception("Could not settle credit reservation for book %s", book_id)

"""Real sources for nonfiction books.

A model asked for citations will make them up, so it only ever gets sources
that were actually read: the author's own lines and links, or, when there are
none, results from Wikipedia and Crossref (Open Library has no text to cite,
so its books are listed as further reading). A source with text gets a number
and can be cited; one without gets n=None.
"""
import html
import ipaddress
import logging
import re
import socket
import time
from urllib.parse import quote, urljoin, urlparse

import httpx

import chat_providers

logger = logging.getLogger(__name__)

MAX_SOURCES = 20
EXCERPT_CHARS = 1500
MAX_PAGE_BYTES = 1_000_000
HEADERS = {"User-Agent": "fantm.ink/1.0 (https://fantm.ink)"}


def is_public_url(url: str) -> bool:
    """Authors paste links and this server fetches them, so anything that
    resolves to a private or local address is refused."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    try:
        infos = socket.getaddrinfo(parsed.hostname, None)
        return bool(infos) and all(ipaddress.ip_address(i[4][0]).is_global for i in infos)
    except (OSError, ValueError):
        return False


def _plain(markup: str) -> str:
    markup = re.sub(r"(?is)<(script|style|nav|header|footer|noscript)\b.*?</\1>", " ", markup)
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", markup)).split())


def read_link(url: str, limit: int = EXCERPT_CHARS):
    """(title, text) of a public web page, or None if it can't be read."""
    try:
        with httpx.Client(timeout=15, headers=HEADERS) as http:
            for _ in range(4):
                if not is_public_url(url):
                    return None
                with http.stream("GET", url) as r:
                    if r.is_redirect:
                        url = urljoin(url, r.headers["location"])
                        continue
                    r.raise_for_status()
                    kind = r.headers.get("content-type", "")
                    if not ("text/" in kind or "html" in kind):
                        return None
                    data = b""
                    for chunk in r.iter_bytes():
                        data += chunk
                        if len(data) >= MAX_PAGE_BYTES:
                            break
                    page = data.decode(r.encoding or "utf-8", errors="replace")
                title = re.search(r"(?is)<title[^>]*>(.*?)</title>", page)
                text = _plain(page)
                if not text:
                    return None
                return (_plain(title.group(1)) if title else url)[:300], text[:limit]
    except Exception as e:
        logger.warning("Could not read source %s: %s", url, e)
    return None


def _ref(title, authors="", year="", url="", excerpt=""):
    return {"title": title, "authors": authors, "year": str(year or ""), "url": url, "excerpt": excerpt[:EXCERPT_CHARS]}


def _get_json(url, params):
    r = httpx.get(url, params=params, headers=HEADERS, timeout=15)
    r.raise_for_status()
    return r.json()


def _wikipedia(query):
    data = _get_json("https://en.wikipedia.org/w/api.php", {
        "action": "query", "format": "json", "generator": "search", "gsrsearch": query, "gsrlimit": 3,
        "prop": "extracts|info", "exintro": 1, "explaintext": 1, "exlimit": "max", "inprop": "url",
    })
    pages = sorted(data.get("query", {}).get("pages", {}).values(), key=lambda p: p.get("index", 0))
    return [_ref(p["title"], "Wikipedia", url=p.get("fullurl", ""), excerpt=p.get("extract", "")) for p in pages]


def _crossref(query):
    data = _get_json("https://api.crossref.org/works", {"query": query, "rows": 4, "filter": "has-abstract:true"})
    out = []
    for w in data.get("message", {}).get("items", []):
        if not w.get("title"):
            continue
        authors = ", ".join(f"{a.get('given', '')} {a.get('family', '')}".strip() for a in w.get("author", [])[:3])
        year = ((w.get("issued", {}).get("date-parts") or [[None]])[0] or [None])[0]
        out.append(_ref(_plain(w["title"][0]), authors, year, w.get("URL", ""), _plain(w.get("abstract", ""))))
    return out


def _open_library(query):
    data = _get_json("https://openlibrary.org/search.json", {
        "q": query, "limit": 3, "fields": "key,title,author_name,first_publish_year",
    })
    return [
        _ref(d["title"], ", ".join(d.get("author_name", [])[:3]), d.get("first_publish_year"),
             f"https://openlibrary.org{d['key']}")
        for d in data.get("docs", []) if d.get("title") and d.get("key")
    ]


def search_all(query: str) -> list:
    results = []
    for search in (_wikipedia, _crossref, _open_library):
        try:
            results += search(query)
        except Exception as e:
            logger.warning("%s failed for %r: %s", search.__name__, query, e)
    return results


def search_queries(book: dict) -> list:
    """Short search terms: a whole premise paragraph finds nothing."""
    from generation import _chat, _parse_json_loose

    bible = book.get("bible") or {}
    about = f"{bible.get('subject', '')} {bible.get('period', '')}\n{book.get('prompt', '')[:1500]}".strip()
    try:
        raw = _chat([{"role": "user", "content": (
            "Give 3 short encyclopedia search queries (2-5 words each) for researching this nonfiction book. "
            f'Respond ONLY with JSON: {{"queries": ["..."]}}\n\n{about}'
        )}], max_tokens=200, temperature=0.2, book=book)
        queries = [q.strip() for q in _parse_json_loose(raw).get("queries", []) if isinstance(q, str) and q.strip()]
        if queries:
            return queries[:3]
    except chat_providers.ModelUnavailable:
        raise
    except Exception as e:
        logger.warning("Could not build search queries: %s", e)
    return [bible.get("subject") or bible.get("title") or " ".join(book.get("prompt", "").split()[:8])]


def _from_author(line: str) -> dict:
    link = re.search(r"https?://\S+", line)
    if not link:
        return _ref(line, excerpt=line)
    url = link.group(0).rstrip(".,;)")
    note = line.replace(link.group(0), "").strip(" -—:|")
    page = read_link(url)
    if page:
        title, text = page
        return _ref(title, url=url, excerpt=f"Author's note: {note}\n{text}" if note else text)
    return _ref(note or url, url=url, excerpt=note)


BIBLE_API = "https://bible-api.com/"
PASSAGES_PER_CHAPTER = 6
VERSE_CHARS = 6000
MAX_SPAN_VERSES = 40


def is_bible_book(book: dict) -> bool:
    bible = book.get("bible") or {}
    about = f"{bible.get('subject', '')} {bible.get('title', '')} {book.get('prompt', '')}"
    return bool(re.search(r"(?i)\b(bible|biblical|scriptures?|gospels?|genesis|(old|new) testament)\b", about))


def merge_ranges(names: list) -> list:
    """One continuous run per Bible chapter, so the verse between two picks
    (the one where their eyes open) isn't left out. Picks too far apart, or
    not shaped like "Book 3:1-5", stay as they are."""
    out, spans = [], {}
    for name in names:
        m = re.fullmatch(r"\s*(.+?)\s+(\d+):(\d+)(?:\s*-\s*(\d+))?\s*", name)
        if not m:
            out.append(name)
            continue
        book, chapter, first, last = m.group(1), m.group(2), int(m.group(3)), int(m.group(4) or m.group(3))
        span = spans.get((book, chapter))
        if span and max(last, out[span[0]][3]) - min(first, out[span[0]][2]) < MAX_SPAN_VERSES:
            held = out[span[0]]
            out[span[0]] = (book, chapter, min(first, held[2]), max(last, held[3]))
        else:
            spans[(book, chapter)] = [len(out)]
            out.append((book, chapter, first, last))
    return [x if isinstance(x, str) else f"{x[0]} {x[1]}:{x[2]}" + (f"-{x[3]}" if x[3] > x[2] else "") for x in out]


def fetch_passage(reference: str):
    """The King James text of e.g. "Genesis 2:16-17", or None if there is no such passage."""
    url = BIBLE_API + quote(reference)
    for attempt in range(3):
        try:
            data = _get_json(url, {"translation": "kjv"})
            break
        except httpx.HTTPStatusError as e:
            if e.response.status_code != 429:
                return None
            time.sleep(10 * (attempt + 1))
        except Exception as e:
            logger.warning("Could not fetch %s: %s", reference, e)
            time.sleep(2)
    else:
        return None
    text = " ".join((data.get("text") or "").split())
    if not text:
        return None
    return _ref(f"{data.get('reference', reference)} (KJV)", url=f"{url}?translation=kjv") | {"excerpt": text[:VERSE_CHARS], "verse": True}


def chapter_passages(book: dict, brief: dict) -> list:
    """The verses one chapter is about. The model only names them; the text
    the writer sees is fetched, so a quote can't be made up."""
    from generation import _chat, _parse_json_loose

    raw = _chat([{"role": "user", "content": (
        f"Book premise: {book.get('prompt', '')[:800]}\n"
        f"Chapter: {brief.get('title')} - {brief.get('summary', '')}\n"
        f"Name up to {PASSAGES_PER_CHAPTER} Bible passages that tell the story or make the point of THIS chapter only, "
        "at most 8 verses each. Include the verses showing what actually happened afterwards. "
        "If the chapter turns on death or a warning of death, include the verse giving that person's age at death. "
        'Respond ONLY with JSON: {"passages": ["Genesis 2:16-17"]}'
    )}], max_tokens=300, temperature=0.2, book=book)
    names = [n for n in _parse_json_loose(raw).get("passages", []) if isinstance(n, str)]
    found = [p for p in map(fetch_passage, merge_ranges(names[:PASSAGES_PER_CHAPTER])) if p]
    if not found:
        raise chat_providers.ModelUnavailable(f"Couldn't fetch any Bible verses for \"{brief.get('title')}\".")
    return found


def relevant(book: dict, found: list) -> list:
    """Keyword search returns things that only share a word with the book
    ("tax inversion"); keep what is actually about its subject."""
    from generation import _chat, _parse_json_loose

    listed = "\n".join(f"{i}. {r['title']}: {r['excerpt'][:200]}" for i, r in enumerate(found, 1))
    try:
        raw = _chat([{"role": "user", "content": (
            f"A nonfiction book: {book.get('prompt', '')[:1000]}\n\nSearch results:\n{listed}\n\n"
            "Which results are really about this book's subject, not merely sharing a word with it? "
            'Respond ONLY with JSON: {"keep": [1, 2]}'
        )}], max_tokens=300, temperature=0.0, book=book)
        keep = {int(n) for n in _parse_json_loose(raw).get("keep", [])}
    except chat_providers.ModelUnavailable:
        raise
    except Exception as e:
        logger.warning("Could not check sources for relevance: %s", e)
        return []
    return [r for i, r in enumerate(found, 1) if i in keep]


def collect_references(book: dict) -> list:
    """The book's reference list, citable entries first and numbered from 1."""
    lines = [s.strip() for s in (book.get("bible") or {}).get("sources") or [] if s.strip()]
    bible_book = is_bible_book(book)
    if lines:
        found = [_from_author(s) for s in lines[:MAX_SOURCES]]
    elif bible_book:
        return []  # its sources are the verses, fetched chapter by chapter
    else:
        seen, found = set(), []
        for query in search_queries(book):
            for r in search_all(query):
                key = r["url"] or r["title"]
                if key not in seen:
                    seen.add(key)
                    found.append(r)
        found = relevant(book, found)
    citable = [r for r in found if r["excerpt"]][:MAX_SOURCES]
    if not citable and not bible_book:
        raise RuntimeError(
            "No readable sources found. Add your own sources (with a line on what each says) and try again."
        )
    other = [r for r in found if not r["excerpt"]][:MAX_SOURCES - len(citable)]
    return [{"n": i, **r} for i, r in enumerate(citable, 1)] + [{"n": None, **r} for r in other]


def render_sources(refs: list) -> str:
    return "\n\n".join(f"[{r['n']}] {r['title']}\n{r['excerpt']}" for r in refs if r.get("n"))


def strip_bad_citations(text: str, refs: list) -> str:
    """Drop citation numbers that point at no real source."""
    valid = {r["n"] for r in refs if r.get("n")}

    def fix(m):
        kept = [n for n in re.findall(r"\d+", m.group(2)) if int(n) in valid]
        return f"{m.group(1)}[{', '.join(kept)}]" if kept else ""

    return re.sub(r"([ \t]*)\[(\d{1,3}(?:\s*[,;]\s*\d{1,3})*)\]", fix, text)


def _words(text: str) -> str:
    return " " + " ".join(re.findall(r"[a-z0-9]+", text.lower().replace("\u2019", "'").replace("'", ""))) + " "


def _quoted_in(quote_text: str, source: str) -> bool:
    haystack = _words(source)
    return all(_words(part) in haystack for part in re.split(r"\.\.\.|\u2026", quote_text) if part.strip(" ,.;:-\u2014"))


_CITED_QUOTE = re.compile(r'["\u201c]([^"\u201c\u201d\n]+)["\u201d](\*?[ \t]*[.,]?[ \t]*)\[(\d+)\]')
_SENTENCE_END = re.compile(r'[.!?]["\u201d*)\]]*(?=\s|$)')


def check_quotes(text: str, refs: list) -> str:
    """Every quote carrying a citation must be in that source. If it is in a
    different one the number is corrected; if it is in none, the sentence goes."""
    sources = {r["n"]: r["excerpt"] for r in refs if r.get("n")}
    paragraphs = []
    for para in text.split("\n\n"):
        pos = 0
        while True:
            m = _CITED_QUOTE.search(para, pos)
            if not m:
                break
            quoted, n = m.group(1), int(m.group(3))
            if _quoted_in(quoted, sources.get(n, "")):
                pos = m.end()
                continue
            right = next((k for k, v in sources.items() if _quoted_in(quoted, v)), None)
            if right:
                para = para[:m.start(3)] + str(right) + para[m.end(3):]
                pos = m.start() + 1
                continue
            before = [e.end() for e in _SENTENCE_END.finditer(para, 0, m.start())]
            after = _SENTENCE_END.search(para, m.end())
            start, end = (before[-1] if before else 0), (after.end() if after else len(para))
            logger.warning("Removed a sentence with a quote found in no source: %r", quoted)
            para = (para[:start].rstrip() + " " + para[end:].lstrip()).strip()
            pos = start
        if para.strip():
            paragraphs.append(para)
    return "\n\n".join(paragraphs)

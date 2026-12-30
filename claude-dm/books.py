"""The DM's bookshelf: copies book text from an Open Notebook server, then searches it locally.

Test it with: python books.py "words to look for"
"""
import asyncio
import json
import logging
import math
import os
import re
from array import array
from collections import Counter
from pathlib import Path

import aiohttp

log = logging.getLogger("claude-dm")
PASSAGE_CHARS = 1400
_WORD = re.compile(r"[a-z0-9]+")
STOP = set("a an and are as at be by for from has in is it its of on or that the this to was what "
           "when where which who will with how do does".split())


class BookError(Exception):
    """A lookup problem Claude can read and correct."""


def words(text: str) -> list[str]:
    out = []
    for w in _WORD.findall(text.lower()):
        if w not in STOP:
            out.append(w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w)
    return out


def split_passages(text: str) -> list[str]:
    """Cut a book into passages of roughly PASSAGE_CHARS, on line breaks where possible."""
    text = re.sub(r"(\w)-\n(\w)", r"\1\2", text.replace("\r", ""))  # words hyphenated across lines
    passages, current, size = [], [], 0
    for line in text.split("\n"):
        line = re.sub(r"\s+", " ", line).strip()
        for piece in [line[i:i + PASSAGE_CHARS] for i in range(0, len(line), PASSAGE_CHARS)]:
            if size + len(piece) > PASSAGE_CHARS and current:
                passages.append("\n".join(current))
                current, size = [], 0
            current.append(piece)
            size += len(piece) + 1
    if current:
        passages.append("\n".join(current))
    return passages


class Library:
    def __init__(self, folder: Path, url: str, password: str = "", notebook: str = ""):
        self.folder, self.url = folder, url.rstrip("/")
        self.password, self.notebook = password, notebook.strip()
        self.books: dict[str, list[str]] = {}  # title -> passages
        self._refs: list[tuple[str, int]] = []
        self._lengths = array("I")
        self._index: dict[str, tuple[array, array]] = {}

    # --- copying from Open Notebook (read-only) -----------------------------

    async def load(self):
        """Refresh from the server if it answers; otherwise use the saved copies."""
        self.folder.mkdir(parents=True, exist_ok=True)
        try:
            await self._sync()
        except (aiohttp.ClientError, asyncio.TimeoutError, BookError, KeyError, ValueError) as e:
            log.warning("Couldn't refresh the books from Open Notebook (%s: %s). Using saved copies.",
                        type(e).__name__, e)
        await asyncio.to_thread(self._build)  # a few seconds of work: keep Discord responsive
        log.info("Books ready: %s", ", ".join(self.books) or "none")

    async def _sync(self):
        headers = {"Authorization": f"Bearer {self.password}"} if self.password else {}
        timeout = aiohttp.ClientTimeout(total=180, connect=10)
        async with aiohttp.ClientSession(headers=headers, timeout=timeout) as http:
            async def get(path, **params):
                async with http.get(f"{self.url}/api/{path}", params=params) as r:
                    if r.status in (401, 403):
                        raise BookError("it rejected OPEN_NOTEBOOK_PASSWORD")
                    r.raise_for_status()
                    return await r.json()

            params = {"limit": 100}
            if self.notebook:
                params["notebook_id"] = await self._notebook_id(get)
            old, new = self._catalog(), {}
            for item in await get("sources", **params):
                sid, stamp = item["id"], str(item.get("updated"))
                file = re.sub(r"\W+", "_", sid) + ".txt"
                if old.get(sid, {}).get("updated") != stamp or not (self.folder / file).exists():
                    text = (await get(f"sources/{sid}")).get("full_text") or ""
                    if not text.strip():
                        log.warning("Skipping %r: Open Notebook has no text for it", item.get("title"))
                        continue
                    self._write(file, text)
                new[sid] = {"title": item.get("title") or sid, "updated": stamp, "file": file}
            self._write("catalog.json", json.dumps(new, ensure_ascii=False, indent=1))

    async def _notebook_id(self, get) -> str:
        if self.notebook.startswith("notebook:"):
            return self.notebook
        found = await get("notebooks")
        for n in found:
            if n["name"].strip().casefold() == self.notebook.casefold():
                return n["id"]
        raise BookError(f"no notebook is named {self.notebook!r}")

    def _catalog(self) -> dict:
        path = self.folder / "catalog.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}

    def _write(self, name: str, text: str):
        tmp = self.folder / (name + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, self.folder / name)

    # --- searching ----------------------------------------------------------

    def _build(self):
        for entry in sorted(self._catalog().values(), key=lambda e: e["title"]):
            title = entry["title"]
            while title in self.books:
                title += " (2)"
            text = (self.folder / entry["file"]).read_text(encoding="utf-8")
            self.books[title] = split_passages(text)
            for n, passage in enumerate(self.books[title]):
                counts = Counter(words(passage))
                for word, count in counts.items():
                    ids, freqs = self._index.setdefault(word, (array("I"), array("I")))
                    ids.append(len(self._refs))
                    freqs.append(count)
                self._refs.append((title, n))
                self._lengths.append(sum(counts.values()))

    def _title(self, book: str) -> str:
        wanted = book.strip().casefold()
        for title in self.books:
            if title.casefold() == wanted:
                return title
        raise BookError(f"No book called {book!r}. Books: {'; '.join(self.books)}")

    def search(self, query: str, book: str = "", limit: int = 4) -> str:
        """Best passages by BM25, the standard keyword ranking."""
        only = self._title(book) if book.strip() else None
        total = len(self._refs)
        average = (sum(self._lengths) / total) if total else 1
        scores: dict[int, float] = {}
        for word in set(words(query)):
            ids, freqs = self._index.get(word, ((), ()))
            weight = math.log(1 + (total - len(ids) + 0.5) / (len(ids) + 0.5))
            for i, f in zip(ids, freqs):
                if only is None or self._refs[i][0] == only:
                    norm = f + 1.2 * (0.25 + 0.75 * self._lengths[i] / average)
                    scores[i] = scores.get(i, 0.0) + weight * f * 2.2 / norm
        best = sorted(scores, key=scores.get, reverse=True)[:limit]
        if not best:
            return "Nothing found. Try other keywords, as they would be printed in the book."
        return "\n\n".join(self._show(*self._refs[i]) for i in best)

    def read(self, book: str, passage: int, count: int = 2) -> str:
        title = self._title(book)
        pages = self.books[title]
        if not 0 <= passage < len(pages):
            raise BookError(f"{title} has passages 0 to {len(pages) - 1}")
        last = min(len(pages), passage + max(1, min(count, 5)))
        return "\n\n".join(self._show(title, n) for n in range(passage, last))

    def _show(self, title: str, n: int) -> str:
        return f"[{title}, passage {n}]\n{self.books[title][n]}"


def from_env(folder: Path) -> Library | None:
    url = (os.environ.get("OPEN_NOTEBOOK_URL") or "").strip()
    if not url:
        return None
    return Library(folder, url, (os.environ.get("OPEN_NOTEBOOK_PASSWORD") or "").strip(),
                   os.environ.get("OPEN_NOTEBOOK_NOTEBOOK") or "")


if __name__ == "__main__":
    import sys
    from dotenv import load_dotenv
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    root = Path(__file__).parent
    load_dotenv(root / ".env")
    library = from_env(root / "data" / "books")
    if not library:
        sys.exit("OPEN_NOTEBOOK_URL is not set in .env")
    asyncio.run(library.load())
    for name, parts in library.books.items():
        print(f"  {name}: {len(parts)} passages")
    if len(sys.argv) > 1:
        print("\n" + library.search(" ".join(sys.argv[1:]), limit=2))

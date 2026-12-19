"""Book details looked up by ISBN, for books found in a photo.

The vision model reads a book's ISBN (printed on the back cover, the copyright page, or under
its barcode) into ``DetectedItem.isbn``. A model can only read what is printed, so the title it
guesses from a spine or cover is often partial; looking the ISBN up gives the book's real title,
authors, publisher, year and page count.

Open Library is asked first (free, no key), then Google Books for what it lacks (free without a
key at a household's few lookups). A lookup that fails leaves the item as the model described it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

import httpx
from loguru import logger

from .models import DetectedItem

OPEN_LIBRARY_URL = "https://openlibrary.org/api/books"
GOOGLE_BOOKS_URL = "https://www.googleapis.com/books/v1/volumes"
LOOKUP_TIMEOUT_SECONDS = 10.0


def _check13(first12: str) -> str:
    total = sum(int(d) * (1 if i % 2 == 0 else 3) for i, d in enumerate(first12))
    return str((10 - total % 10) % 10)


def isbn_of(text: str | None) -> str | None:
    """The ISBN-13 in ``text`` (ISBN-10 or ISBN-13, with or without "ISBN", hyphens and spaces).

    Returns None unless the check digit is right, so a misread number is never looked up.
    """
    if not text:
        return None
    t = re.sub(r"^isbn(?:-?1[03])?:?\s*", "", text.strip(), flags=re.IGNORECASE)
    t = re.sub(r"[\s-]", "", t).upper()
    if re.fullmatch(r"\d{9}[\dX]", t):
        total = sum((10 if d == "X" else int(d)) * (10 - i) for i, d in enumerate(t))
        if total % 11:
            return None
        first12 = f"978{t[:9]}"
        return first12 + _check13(first12)
    if re.fullmatch(r"97[89]\d{10}", t):
        return t if _check13(t[:12]) == t[12] else None
    return None


@dataclass
class Book:
    """What is known of a book."""

    isbn: str
    title: str
    authors: list[str] = field(default_factory=list)
    publisher: str | None = None
    year: str | None = None
    pages: int | None = None

    def describe(self) -> str:
        """One line of details: "By A and B. Publisher, 2019. 320 pages. ISBN 978…."."""
        parts = []
        if self.authors:
            names = self.authors if len(self.authors) < 3 else [", ".join(self.authors[:-1]), self.authors[-1]]
            parts.append(f"By {' and '.join(names)}.")
        published = ", ".join(p for p in (self.publisher, self.year) if p)
        if published:
            parts.append(f"{published}.")
        if self.pages:
            parts.append(f"{self.pages} pages.")
        parts.append(f"ISBN {self.isbn}.")
        return " ".join(parts)


def _year(date: object) -> str | None:
    match = re.search(r"\b(\d{4})\b", date) if isinstance(date, str) else None
    return match.group(1) if match else None


async def _from_open_library(client: httpx.AsyncClient, isbn: str) -> Book | None:
    res = await client.get(
        OPEN_LIBRARY_URL, params={"bibkeys": f"ISBN:{isbn}", "format": "json", "jscmd": "data"}
    )
    res.raise_for_status()
    data = res.json().get(f"ISBN:{isbn}")
    if not isinstance(data, dict) or not data.get("title"):
        return None
    title = str(data["title"]).strip()
    if data.get("subtitle"):
        title = f"{title}: {str(data['subtitle']).strip()}"
    publishers = [p.get("name") for p in data.get("publishers") or [] if isinstance(p, dict) and p.get("name")]
    pages = data.get("number_of_pages")
    return Book(
        isbn=isbn,
        title=title,
        authors=[a["name"] for a in data.get("authors") or [] if isinstance(a, dict) and a.get("name")],
        publisher=publishers[0] if publishers else None,
        year=_year(data.get("publish_date")),
        pages=pages if isinstance(pages, int) and pages > 0 else None,
    )


async def _from_google_books(client: httpx.AsyncClient, isbn: str) -> Book | None:
    res = await client.get(GOOGLE_BOOKS_URL, params={"q": f"isbn:{isbn}"})
    res.raise_for_status()
    items = res.json().get("items") or []
    info = items[0].get("volumeInfo") if items and isinstance(items[0], dict) else None
    if not isinstance(info, dict) or not info.get("title"):
        return None
    title = str(info["title"]).strip()
    if info.get("subtitle"):
        title = f"{title}: {str(info['subtitle']).strip()}"
    pages = info.get("pageCount")
    return Book(
        isbn=isbn,
        title=title,
        authors=[str(a) for a in info.get("authors") or [] if a],
        publisher=info.get("publisher") or None,
        year=_year(info.get("publishedDate")),
        pages=pages if isinstance(pages, int) and pages > 0 else None,
    )


async def find_book(isbn: str, client: httpx.AsyncClient) -> Book | None:
    """The book with this ISBN-13: Open Library's details, with Google Books' filling what it lacks."""
    found: list[Book] = []
    for source in (_from_open_library, _from_google_books):
        try:
            book = await source(client, isbn)
        except (httpx.HTTPError, ValueError) as e:
            logger.warning(f"Book lookup for ISBN {isbn} failed ({source.__name__}): {e}")
            continue
        if book:
            found.append(book)
            if book.authors and book.publisher and book.year and book.pages:
                break
    if not found:
        return None
    book = found[0]
    for other in found[1:]:
        book.authors = book.authors or other.authors
        book.publisher = book.publisher or other.publisher
        book.year = book.year or other.year
        book.pages = book.pages or other.pages
    return book


async def fill_book_details(items: list[DetectedItem], client: httpx.AsyncClient | None = None) -> list[DetectedItem]:
    """Fills in the details of each book among ``items`` whose ISBN was read, from its lookup.

    The book's title becomes the item's name, and its authors, publisher, year, pages and ISBN its
    description (the model's own description kept after it). Items without a readable ISBN, and
    books not found, are left as they are.
    """
    for item in items:
        item.isbn = isbn_of(item.isbn)
    if not any(item.isbn for item in items):
        return items
    own_client = client is None
    client = client or httpx.AsyncClient(timeout=LOOKUP_TIMEOUT_SECONDS, follow_redirects=True)
    try:
        for item in items:
            if not item.isbn:
                continue
            book = await find_book(item.isbn, client)
            if not book:
                logger.info(f"No book found for ISBN {item.isbn}")
                continue
            logger.info(f"ISBN {item.isbn}: {book.title}")
            item.name = book.title[:255]
            details = book.describe()
            item.description = (f"{details} {item.description}" if item.description else details)[:1000]
    finally:
        if own_client:
            await client.aclose()
    return items

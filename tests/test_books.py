"""Unit tests for book lookup by ISBN (tools/vision/books.py)."""

from __future__ import annotations

import httpx
import pytest

from homebox_companion.tools.vision.books import fill_book_details, find_book, isbn_of
from homebox_companion.tools.vision.models import DetectedItem

pytestmark = pytest.mark.unit

ISBN = "9780306406157"

OPEN_LIBRARY = {
    f"ISBN:{ISBN}": {
        "title": "Fixing Things",
        "subtitle": "A Household Guide",
        "authors": [{"name": "Ada Example"}, {"name": "Bo Example"}],
        "publishers": [{"name": "Example Press"}],
        "publish_date": "March 2019",
    }
}
GOOGLE_BOOKS = {"items": [{"volumeInfo": {"title": "Fixing Things", "pageCount": 320, "publisher": "Other Press"}}]}


def client_for(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


class TestIsbnOf:
    def test_isbn13_with_prefix_and_hyphens(self) -> None:
        assert isbn_of("ISBN 978-0-306-40615-7") == ISBN

    def test_isbn10_becomes_isbn13(self) -> None:
        assert isbn_of("0-306-40615-2") == ISBN

    def test_wrong_check_digit_is_none(self) -> None:
        assert isbn_of("978-0-306-40615-8") is None
        assert isbn_of("0-306-40615-3") is None

    def test_not_an_isbn_is_none(self) -> None:
        assert isbn_of(None) is None
        assert isbn_of("") is None
        assert isbn_of("4006381333931") is None  # an EAN-13 that is not a book's


class TestFindBook:
    @pytest.mark.asyncio
    async def test_open_library_then_google_books_for_what_it_lacks(self) -> None:
        asked: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            asked.append(request.url.host)
            if request.url.host == "openlibrary.org":
                assert request.url.params["bibkeys"] == f"ISBN:{ISBN}"
                return httpx.Response(200, json=OPEN_LIBRARY)
            assert request.url.params["q"] == f"isbn:{ISBN}"
            return httpx.Response(200, json=GOOGLE_BOOKS)

        async with client_for(handler) as client:
            book = await find_book(ISBN, client)

        assert asked == ["openlibrary.org", "www.googleapis.com"]
        assert book is not None
        assert book.title == "Fixing Things: A Household Guide"
        assert book.authors == ["Ada Example", "Bo Example"]
        # Open Library's own kept; only the pages it lacks come from Google Books.
        assert book.publisher == "Example Press"
        assert book.year == "2019"
        assert book.pages == 320
        assert book.describe() == (
            "By Ada Example and Bo Example. Example Press, 2019. 320 pages. ISBN 9780306406157."
        )

    @pytest.mark.asyncio
    async def test_a_source_that_fails_is_passed_over(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "openlibrary.org":
                return httpx.Response(503)
            return httpx.Response(200, json=GOOGLE_BOOKS)

        async with client_for(handler) as client:
            book = await find_book(ISBN, client)

        assert book is not None
        assert book.title == "Fixing Things"
        assert book.publisher == "Other Press"

    @pytest.mark.asyncio
    async def test_not_found_anywhere(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={})

        async with client_for(handler) as client:
            assert await find_book(ISBN, client) is None


class TestFillBookDetails:
    @pytest.mark.asyncio
    async def test_a_book_gets_its_title_and_details(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "openlibrary.org":
                return httpx.Response(200, json=OPEN_LIBRARY)
            return httpx.Response(200, json=GOOGLE_BOOKS)

        items = [
            DetectedItem(name="Fixing Book", description="Paperback, worn corners", isbn="978-0-306-40615-7"),
            DetectedItem(name="Claw Hammer", description="Steel claw hammer"),
        ]
        async with client_for(handler) as client:
            filled = await fill_book_details(items, client)

        assert filled[0].name == "Fixing Things: A Household Guide"
        assert filled[0].description == (
            "By Ada Example and Bo Example. Example Press, 2019. 320 pages. ISBN 9780306406157. "
            "Paperback, worn corners"
        )
        assert filled[0].isbn == ISBN
        assert filled[1].name == "Claw Hammer"
        assert filled[1].description == "Steel claw hammer"

    @pytest.mark.asyncio
    async def test_no_isbn_read_asks_nothing(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise AssertionError("nothing should be asked")

        items = [DetectedItem(name="Paperback Novel", isbn="978-0-306-40615-8")]
        async with client_for(handler) as client:
            filled = await fill_book_details(items, client)

        assert filled[0].name == "Paperback Novel"
        assert filled[0].isbn is None

    @pytest.mark.asyncio
    async def test_a_book_not_found_is_left_as_described(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(404)

        items = [DetectedItem(name="Fixing Book", description="Paperback", isbn=ISBN)]
        async with client_for(handler) as client:
            filled = await fill_book_details(items, client)

        assert filled[0].name == "Fixing Book"
        assert filled[0].description == "Paperback"

    def test_isbn_is_not_sent_to_homebox(self) -> None:
        item = DetectedItem(name="Fixing Things", isbn=ISBN, manufacturer="Example Press")
        assert item.get_extended_fields_payload() == {"manufacturer": "Example Press"}

from datetime import UTC, date, datetime
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from app.models import Book, MediaTypes, Status
from integrations.imports import hardcover
from integrations.imports.helpers import MediaImportError


class HardcoverImporterTestCase(TestCase):
    """Helpers shared by the Hardcover import tests."""

    def setUp(self):
        """Create a user with a Hardcover API token."""
        self.user = get_user_model().objects.create_user(username="hc-user")
        self.addCleanup(patch.stopall)
        patch("app.models.Item.fetch_releases", return_value=None).start()

    def entry(self, status_id=2, **fields):
        """Return a book of the Hardcover library."""
        rating = fields.get("rating")
        pages = fields.get("pages", 300)
        progress_pages = fields.get("progress_pages")
        updated_at = fields.get("updated_at", "2024-01-01T10:00:00+00:00")
        finished_at = fields.get("finished_at")
        book_id = fields.get("book_id", 10)
        title = fields.get("title", "Test Book")
        return {
            "id": 100,
            "book_id": book_id,
            "status_id": status_id,
            "rating": rating,
            "edition_id": None,
            "updated_at": updated_at,
            "date_added": "2024-01-01",
            "book": {
                "id": book_id,
                "title": title,
                "pages": pages,
                "cached_image": "https://example.com/cover.jpg",
            },
            "user_book_reads": [
                {
                    "id": 5,
                    "progress_pages": progress_pages,
                    "started_at": "2023-12-01",
                    "finished_at": finished_at,
                },
            ],
        }

    @override_settings(HARDCOVER_API="token")
    def run_import(self, entries, mode="new"):
        """Run a Hardcover import against a fixed library."""
        me = {"data": {"me": [{"id": 7, "account_privacy_setting_id": 1}]}}
        library = {"data": {"user_books": list(entries)}}
        mutations = {
            "data": {
                "update_user_book": {"error": None, "user_book": {"id": 100}},
                "insert_user_book": {"error": None, "user_book": {"id": 200}},
                "update_user_book_read": {"error": None},
                "insert_user_book_read": {"error": None},
            },
        }

        def graphql_request(query, variables):  # noqa: ARG001
            if "me {" in query:
                return me
            if "user_books(" in query:
                return library
            return mutations

        with patch(
            "app.providers.hardcover.graphql_request",
            side_effect=graphql_request,
        ) as mock_request:
            result = hardcover.importer(None, self.user, mode)
        return result, mock_request

    def mutation_calls(self, mock_request):
        """Return the mutations sent to Hardcover, as (query, variables)."""
        return [
            (call.args[0], call.args[1])
            for call in mock_request.call_args_list
            if "mutation" in call.args[0]
        ]


class ImportHardcoverTests(HardcoverImporterTestCase):
    """Pulling the Hardcover library into Yamtrack."""

    def test_read_book_is_imported(self):
        """A read book gets its pages, score and finish date."""
        result, _ = self.run_import(
            [self.entry(status_id=3, rating=4.5, pages=300, finished_at="2024-01-05")],
        )

        self.assertEqual(result[0], {MediaTypes.BOOK.value: 1})
        book = Book.objects.get(user=self.user)
        self.assertEqual(book.status, Status.COMPLETED.value)
        self.assertEqual(book.progress, 300)
        self.assertEqual(float(book.score), 9.0)
        self.assertEqual(timezone.localdate(book.end_date), date(2024, 1, 5))

    def test_reading_book_keeps_its_pages(self):
        """A book being read takes the pages from its last read."""
        self.run_import([self.entry(status_id=2, progress_pages=120)])

        book = Book.objects.get(user=self.user)
        self.assertEqual(book.status, Status.IN_PROGRESS.value)
        self.assertEqual(book.progress, 120)
        self.assertIsNone(book.score)

    def test_planned_book_is_planned(self):
        """A book wanted on Hardcover is planned in Yamtrack."""
        self.run_import([self.entry(status_id=1), self.entry(status_id=4, book_id=11)])
        statuses = sorted(
            Book.objects.filter(user=self.user).values_list("status", flat=True),
        )

        self.assertEqual(
            statuses,
            sorted([Status.PLANNING.value, Status.PAUSED.value]),
        )

    def test_ignored_book_is_skipped(self):
        """An ignored book has no status in Yamtrack and is skipped."""
        result, _ = self.run_import([self.entry(status_id=6)])

        self.assertEqual(result[0], {})
        self.assertEqual(Book.objects.filter(user=self.user).count(), 0)

    def test_rating_is_scaled_to_ten(self):
        """A 3.5 on Hardcover is a 7 in Yamtrack."""
        self.run_import([self.entry(rating=3.5)])

        self.assertEqual(float(Book.objects.get(user=self.user).score), 7.0)

    def test_new_mode_keeps_local_progress(self):
        """In new mode a book already tracked is not moved back."""
        self.run_import([self.entry(progress_pages=200)])
        book = Book.objects.get(user=self.user)
        book.progress = 250
        book.save()

        self.run_import([self.entry(progress_pages=120)])

        self.assertEqual(Book.objects.get(user=self.user).progress, 250)

    def test_missing_token_raises(self):
        """Without an API token the import explains what is missing."""
        with override_settings(HARDCOVER_API=""):
            self.assertRaises(
                MediaImportError,
                hardcover.importer,
                None,
                self.user,
                "new",
            )


class SyncHardcoverTests(HardcoverImporterTestCase):
    """Syncing both ways: the later change wins."""

    def test_newer_hardcover_change_is_taken_over(self):
        """A newer Hardcover entry replaces the Yamtrack book."""
        self.run_import([self.entry(progress_pages=50)])
        book = Book.objects.get(user=self.user)
        book.progress = 80
        book.save()
        Book.history.filter(id=book.pk).update(
            history_date=datetime(2023, 6, 1, tzinfo=UTC),
        )

        __, mock_request = self.run_import(
            [self.entry(status_id=5, progress_pages=120)],
            mode="sync",
        )

        book = Book.objects.get(user=self.user)
        self.assertEqual(book.status, Status.DROPPED.value)
        self.assertEqual(book.progress, 120)
        self.assertEqual(self.mutation_calls(mock_request), [])

    def test_newer_yamtrack_change_is_pushed(self):
        """A book changed in Yamtrack after Hardcover is saved to Hardcover."""
        self.run_import([self.entry(progress_pages=50)])
        book = Book.objects.get(user=self.user)
        book.progress = 90
        book.score = 8
        book.save()

        __, mock_request = self.run_import(
            [self.entry(progress_pages=50)],
            mode="sync",
        )

        mutations = self.mutation_calls(mock_request)
        queries = " ".join(query for query, _variables in mutations)
        self.assertIn("update_user_book(", queries)
        self.assertIn("update_user_book_read(", queries)
        update = next(
            variables
            for query, variables in mutations
            if "update_user_book(" in query
        )
        self.assertEqual(update["status_id"], 2)
        self.assertEqual(update["rating"], 4)
        progress = next(
            variables
            for query, variables in mutations
            if "update_user_book_read(" in query
        )
        self.assertEqual(progress["pages"], 90)
        self.assertEqual(Book.objects.get(user=self.user).progress, 90)

    def test_local_book_missing_on_hardcover_is_added(self):
        """A book only Yamtrack knows is added to the Hardcover library."""
        self.run_import([self.entry(book_id=10, title="First Book")])
        self.run_import(
            [self.entry(book_id=11, title="Second Book", progress_pages=30)],
            mode="new",
        )

        __, mock_request = self.run_import(
            [self.entry(book_id=10, title="First Book", progress_pages=50)],
            mode="sync",
        )

        mutations = self.mutation_calls(mock_request)
        insert = next(
            variables
            for query, variables in mutations
            if "insert_user_book(" in query
        )
        self.assertEqual(insert["object"]["book_id"], 11)
        self.assertEqual(insert["object"]["status_id"], 2)
        self.assertEqual(insert["object"]["privacy_setting_id"], 1)
        self.assertTrue(
            any("insert_user_book_read(" in query for query, _var in mutations),
        )

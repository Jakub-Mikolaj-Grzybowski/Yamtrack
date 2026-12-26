"""Import books from a Hardcover library, and sync it both ways."""

import logging
import time
from collections import defaultdict
from datetime import UTC, datetime
from decimal import Decimal

import requests
from django.apps import apps
from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.translation import gettext as _

import app
from app.models import MediaTypes, Sources, Status
from app.providers import hardcover as hardcover_provider
from app.providers import services
from integrations.imports import helpers
from integrations.imports.helpers import MediaImportError, MediaImportUnexpectedError

logger = logging.getLogger(__name__)

# Hardcover reading status to the status of a book in Yamtrack.
# Status 6 is "Ignored" and has no counterpart.
HARDCOVER_STATUSES = {
    1: Status.PLANNING.value,
    2: Status.IN_PROGRESS.value,
    3: Status.COMPLETED.value,
    4: Status.PAUSED.value,
    5: Status.DROPPED.value,
}
YAMTRACK_STATUSES = {status: number for number, status in HARDCOVER_STATUSES.items()}

# Hardcover rates a book 0-5 with halves, Yamtrack scores it 0-10
SCORE_SCALE = 2
MAX_RATING = 5

LIBRARY_PAGE_SIZE = 500

# Hardcover allows about 60 requests a minute per token, so the writes of a
# sync are spaced out the way Kavita's Hardcover scrobbler does (one a second)
PUSH_INTERVAL_SECONDS = 1.05

ME_QUERY = """
query {
  me {
    id
    account_privacy_setting_id
  }
}
"""

LIBRARY_QUERY = """
query GetUserBooks($userId: Int!, $limit: Int!, $offset: Int!) {
  user_books(
    where: {user_id: {_eq: $userId}}
    order_by: {id: asc}
    limit: $limit
    offset: $offset
  ) {
    id
    book_id
    status_id
    rating
    edition_id
    updated_at
    date_added
    book {
      id
      title
      pages
      cached_image(path: "url")
    }
    user_book_reads(order_by: {id: desc}, limit: 1) {
      id
      progress_pages
      started_at
      finished_at
    }
  }
}
"""

UPDATE_USER_BOOK = """
mutation ($id: Int!, $status_id: Int, $rating: numeric) {
  update_user_book(id: $id, object: {status_id: $status_id, rating: $rating}) {
    error
    user_book {
      id
      status_id
      rating
    }
  }
}
"""

INSERT_USER_BOOK = """
mutation ($object: UserBookCreateInput!) {
  insert_user_book(object: $object) {
    error
    user_book {
      id
    }
  }
}
"""

UPDATE_USER_BOOK_READ = """
mutation ($id: Int!, $pages: Int, $started_at: date, $finished_at: date) {
  update_user_book_read(
    id: $id
    object: {progress_pages: $pages, started_at: $started_at, finished_at: $finished_at}
  ) {
    error
  }
}
"""

INSERT_USER_BOOK_READ = """
mutation (
  $user_book_id: Int!
  $pages: Int
  $started_at: date
  $finished_at: date
) {
  insert_user_book_read(
    user_book_id: $user_book_id
    user_book_read: {
      progress_pages: $pages
      started_at: $started_at
      finished_at: $finished_at
    }
  ) {
    error
  }
}
"""


def importer(_identifier, user, mode):
    """Import the books of a Hardcover account."""
    hardcover_importer = HardcoverImporter(user, mode)
    return hardcover_importer.import_data()


class HardcoverImporter:
    """Class to handle importing books from Hardcover."""

    def __init__(self, user, mode):
        """Initialize the importer with the user and the mode."""
        if not settings.HARDCOVER_API:
            msg = _(
                "Hardcover needs an API token in HARDCOVER_API. Create one in "
                "the Hardcover account settings with read:library and "
                "write:library scopes.",
            )
            raise MediaImportError(msg)

        self.user = user
        self.mode = mode
        self.warnings = []

        # Track existing media for "new" and "sync" modes
        self.existing_media = helpers.get_existing_media(user)

        # Track existing media changed by the import, by primary key
        self.to_update = defaultdict(dict)

        # Track media IDs to delete in overwrite mode
        self.to_delete = defaultdict(lambda: defaultdict(set))

        # Track bulk creation lists for each media type
        self.bulk_media = defaultdict(list)

        self.user_id = None
        self.privacy_setting_id = 1

        # The token is over its limit: stop writing until the next import
        self.push_paused = False
        self.last_push_at = None

        logger.info(
            "Initialized Hardcover importer for user %s with mode %s",
            user.username,
            mode,
        )

    def import_data(self):
        """Import all books from Hardcover."""
        me = hardcover_provider.graphql_request(ME_QUERY, {})["data"]["me"]
        if not me:
            msg = _("Invalid Hardcover API token.")
            raise MediaImportError(msg)

        self.user_id = me[0]["id"]
        self.privacy_setting_id = me[0].get("account_privacy_setting_id") or 1

        entries = self._get_library()
        seen_books = set()
        for entry in entries:
            try:
                self._process_entry(entry)
                seen_books.add(str(entry["book_id"]))
            except Exception as error:
                title = (entry.get("book") or {}).get("title", entry["book_id"])
                msg = f"Error processing Hardcover book {title}: {error}"
                raise MediaImportUnexpectedError(msg) from error

        if self.mode == "sync":
            self._push_missing_books(seen_books)

        helpers.cleanup_existing_media(self.to_delete, self.user)
        helpers.bulk_create_media(self.bulk_media, self.user)
        helpers.bulk_update_media(
            self.to_update,
            helpers.EXISTING_MEDIA_UPDATE_FIELDS,
            self.user,
        )

        imported_counts = {
            media_type: len(media_list)
            for media_type, media_list in self.bulk_media.items()
        }

        deduplicated_messages = "\n".join(dict.fromkeys(self.warnings))
        return imported_counts, deduplicated_messages

    def _get_library(self):
        """Return every book of the Hardcover library, a page at a time."""
        entries = []
        offset = 0
        while True:
            response = hardcover_provider.graphql_request(
                LIBRARY_QUERY,
                {
                    "userId": self.user_id,
                    "limit": LIBRARY_PAGE_SIZE,
                    "offset": offset,
                },
            )
            page = response["data"]["user_books"]
            entries.extend(page)
            if len(page) < LIBRARY_PAGE_SIZE:
                return entries
            offset += LIBRARY_PAGE_SIZE

    def _process_entry(self, entry):
        """Process one book of the Hardcover library."""
        status = HARDCOVER_STATUSES.get(entry["status_id"])
        if status is None:
            return

        media_id = str(entry["book_id"])
        book_data = entry.get("book") or {}
        book = {
            "media_id": media_id,
            "title": book_data.get("title") or media_id,
            "image": book_data.get("cached_image") or settings.IMG_NONE,
            "pages": book_data.get("pages"),
        }
        values = self._get_values(entry, book, status)
        updated_at = self._parse_timestamp(entry.get("updated_at"))

        existing = self._get_existing(media_id)
        if existing:
            if self._sync_existing(existing, values, updated_at, entry):
                return
            return

        if not helpers.should_process_media(
            self.existing_media,
            self.to_delete,
            MediaTypes.BOOK.value,
            Sources.HARDCOVER.value,
            media_id,
            self.mode,
        ):
            return

        item = self._get_or_create_item(book)
        instance = apps.get_model(
            app_label="app",
            model_name=MediaTypes.BOOK.value,
        )(item=item, user=self.user, **values)
        instance._history_date = updated_at or timezone.now()
        self.bulk_media[MediaTypes.BOOK.value].append(instance)

    def _get_existing(self, media_id):
        """Get the book already in Yamtrack, in "new" and "sync" modes."""
        if self.mode not in ("new", "sync"):
            return None

        return self.existing_media[MediaTypes.BOOK.value][Sources.HARDCOVER.value].get(
            media_id
        )

    def _sync_existing(self, media, values, updated_at, entry):
        """Sync an existing book and return whether it was left as it is.

        In "new" mode only forward moves are made. In "sync" mode the later
        change wins: a book changed in Yamtrack after Hardcover's own change
        goes back to Hardcover, otherwise Hardcovers values are taken over.
        """
        if self.mode == "sync" and self._push_newer_change(
            media,
            values,
            updated_at,
            entry,
        ):
            return True

        if self.mode == "sync":
            if helpers.replace_media(media, values, updated_at):
                media._history_date = updated_at
                self.to_update[MediaTypes.BOOK.value][media.pk] = media
            return True

        if helpers.sync_existing_media(media, values):
            self.to_update[MediaTypes.BOOK.value][media.pk] = media
        return True

    def _get_or_create_item(self, book):
        """Return the item of a book, creating it when missing."""
        item, _created = app.models.Item.objects.update_or_create(
            media_id=book["media_id"],
            source=Sources.HARDCOVER.value,
            media_type=MediaTypes.BOOK.value,
            defaults={
                "title": book["title"],
                "image": book["image"],
            },
        )
        return item

    def _get_values(self, entry, book, status):
        """Return the Yamtrack values of a Hardcover user book."""
        latest_read = (entry.get("user_book_reads") or [{}])[0]
        progress = latest_read.get("progress_pages") or 0
        if status == Status.COMPLETED.value and book["pages"]:
            progress = book["pages"]

        return {
            "status": status,
            "score": self._parse_rating(entry.get("rating")),
            "progress": progress,
            "start_date": self._parse_date(latest_read.get("started_at")),
            "end_date": (
                self._parse_date(latest_read.get("finished_at"))
                if status == Status.COMPLETED.value
                else None
            ),
            "notes": "",
        }

    def _parse_rating(self, raw):
        """Scale a Hardcover 0-5 rating with halves onto 0-10."""
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return None

        if value <= 0 or value > MAX_RATING:
            return None
        return Decimal(str(round(value * SCORE_SCALE, 1)))

    def _parse_date(self, raw):
        """Parse a Hardcover date string into a datetime."""
        if not raw:
            return None
        value = parse_datetime(str(raw))
        if value is None:
            try:
                # A date on its own, as Hardcover sends started_at and finished_at
                value = datetime.fromisoformat(f"{raw}T00:00:00")
            except ValueError:
                return None
        if timezone.is_naive(value):
            value = value.replace(
                hour=0,
                minute=0,
                second=0,
                tzinfo=timezone.get_current_timezone(),
            )
        return value

    def _parse_timestamp(self, raw):
        """Parse a Hardcover timestamp into a datetime."""
        if not raw:
            return None
        value = parse_datetime(str(raw))
        if value is None:
            return None
        if timezone.is_naive(value):
            value = value.replace(tzinfo=UTC)
        return value

    def _push_newer_change(self, media, values, updated_at, entry):
        """Save the book to Hardcover when Yamtrack changed it after it.

        Returns whether the entry was left to Yamtrack, so the values of
        Hardcover are not taken over.
        """
        changed_at = (
            media.history.order_by("-history_date")
            .values_list("history_date", flat=True)
            .first()
        )
        if changed_at is None or updated_at is None or changed_at <= updated_at:
            return False

        # Notes cannot be written to Hardcover, so they never ask for a write
        comparable = {**values, "notes": media.notes}
        if helpers.entry_differs(media, comparable):
            self._push_book(media, entry)

        return True

    def _push_book(self, media, entry):
        """Save the values of the book in Yamtrack to Hardcover."""
        status_id = YAMTRACK_STATUSES.get(media.status)
        if status_id is None:
            return

        title = entry.get("book", {}).get("title", media.item.media_id)
        variables = {
            "id": entry["id"],
            "status_id": status_id,
            "rating": self._hardcover_rating(media.score),
        }
        response = self._push_request(UPDATE_USER_BOOK, variables, title)
        if response is None:
            return

        user_book_id = entry["id"]
        self._push_progress(user_book_id, media, entry, title)

    def _push_missing_books(self, seen_books):
        """Add the books Yamtrack tracks that Hardcover does not have."""
        local = (
            apps.get_model(
                app_label="app",
                model_name=MediaTypes.BOOK.value,
            )
            .objects.filter(
                user=self.user,
                item__source=Sources.HARDCOVER.value,
            )
            .select_related("item")
        )

        for media in local:
            media_id = str(media.item.media_id)
            if media_id in seen_books:
                continue
            status_id = YAMTRACK_STATUSES.get(media.status)
            if status_id is None:
                continue

            variables = {
                "object": {
                    "book_id": int(media_id),
                    "status_id": status_id,
                    "privacy_setting_id": self.privacy_setting_id,
                    "rating": self._hardcover_rating(media.score),
                },
            }
            response = self._push_request(INSERT_USER_BOOK, variables, media.item.title)
            if response is None:
                continue

            user_book = response["data"]["insert_user_book"].get("user_book") or {}
            if user_book.get("id"):
                self._push_progress(
                    user_book["id"],
                    media,
                    {"user_book_reads": []},
                    media.item.title,
                )

    def _push_progress(self, user_book_id, media, entry, title):
        """Save the reading progress of a book to Hardcover."""
        latest_read = (entry.get("user_book_reads") or [{}])[0]
        variables = {
            "pages": media.progress or 0,
            "started_at": self._hardcover_date(media.start_date),
            "finished_at": (
                self._hardcover_date(media.end_date)
                if media.status == Status.COMPLETED.value
                else None
            ),
        }

        if latest_read.get("id"):
            variables["id"] = latest_read["id"]
            self._push_request(UPDATE_USER_BOOK_READ, variables, title)
            return

        variables["user_book_id"] = user_book_id
        self._push_request(INSERT_USER_BOOK_READ, variables, title)

    def _push_request(self, query, variables, title):
        """Send one mutation to Hardcover, warning when it fails."""
        if self.push_paused:
            return None

        self._throttle_push()
        try:
            response = hardcover_provider.graphql_request(query, variables)
        except services.ProviderAPIError as error:
            status_code = getattr(error, "status_code", None)
            if status_code == requests.codes.too_many_requests:
                self.push_paused = True
                self.warnings.append(
                    _(
                        "Hardcover rate limit reached, the rest of the library "
                        "was not saved to Hardcover.",
                    ),
                )
            else:
                self.warnings.append(
                    _("%(title)s: could not be saved to Hardcover.") % {"title": title},
                )
            logger.warning("Hardcover book %s was not saved: %s", title, error)
            return None

        for key in ("update_user_book", "insert_user_book", "update_user_book_read"):
            payload = (response.get("data") or {}).get(key)
            if payload and payload.get("error"):
                self.warnings.append(
                    _("%(title)s: could not be saved to Hardcover (%(error)s).")
                    % {"title": title, "error": payload["error"]},
                )
                logger.warning(
                    "Hardcover book %s was not saved: %s",
                    title,
                    payload["error"],
                )
                return None
        return response

    def _throttle_push(self):
        """Wait out the interval Hardcover allows between two writes."""
        now = time.monotonic()
        if self.last_push_at is not None:
            wait = PUSH_INTERVAL_SECONDS - (now - self.last_push_at)
            if wait > 0:
                time.sleep(wait)
        self.last_push_at = time.monotonic()

    def _hardcover_rating(self, score):
        """Scale a Yamtrack score on 0-10 onto Hardcovers 0-5 with halves."""
        if score is None:
            return None
        value = float(score) / SCORE_SCALE
        return round(value * 2) / 2

    def _hardcover_date(self, value):
        """Return a date in the form Hardcover takes."""
        if value is None:
            return None
        return timezone.localtime(value).date().isoformat()

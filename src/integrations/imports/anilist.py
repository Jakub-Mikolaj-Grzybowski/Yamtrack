import logging
from collections import defaultdict
from datetime import UTC

import requests
from django.apps import apps
from django.conf import settings
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _

import app
from app import helpers as app_helpers
from app.models import MediaTypes, Sources, Status
from app.providers import services
from integrations.imports import helpers
from integrations.imports.helpers import MediaImportError, MediaImportUnexpectedError

logger = logging.getLogger(__name__)

# Yamtrack status to the status of an AniList list entry
ANILIST_STATUSES = {
    Status.PLANNING.value: "PLANNING",
    Status.IN_PROGRESS.value: "CURRENT",
    Status.COMPLETED.value: "COMPLETED",
    Status.PAUSED.value: "PAUSED",
    Status.DROPPED.value: "DROPPED",
}

SAVE_ENTRY_MUTATION = """
mutation (
    $id: Int
    $mediaId: Int
    $status: MediaListStatus
    $progress: Int
    $score: Float
    $startedAt: FuzzyDateInput
    $completedAt: FuzzyDateInput
    $notes: String
) {
    SaveMediaListEntry(
        id: $id
        mediaId: $mediaId
        status: $status
        progress: $progress
        score: $score
        startedAt: $startedAt
        completedAt: $completedAt
        notes: $notes
    ) {
        id
        status
        progress
    }
}
"""

ANILIST_GRAPHQL_URL = "https://graphql.anilist.co"


def get_token(request):
    """View for getting the AniList OAuth2 token."""
    code = request.GET["code"]

    url = "https://anilist.co/api/v2/oauth/token"

    params = {
        "client_id": settings.ANILIST_ID,
        "client_secret": settings.ANILIST_SECRET,
        "code": code,
        "grant_type": "authorization_code",
        "redirect_uri": app_helpers.build_absolute_app_url(
            request,
            reverse("import_anilist_private"),
        ),
    }

    try:
        token_response = app.providers.services.api_request(
            Sources.ANILIST.value,
            "POST",
            url,
            params=params,
        )
    except services.ProviderAPIError as error:
        if error.status_code == requests.codes.unauthorized:
            msg = _("Invalid Anilist secret key.")
            raise MediaImportError(msg) from error
        raise

    return {
        "access_token": token_response["access_token"],
        "username": get_username_from_oauth(token_response["access_token"]),
    }


def get_username_from_oauth(access_token):
    """Get AniList username from access token."""
    query = """
    query {
        Viewer {
            name
        }
    }
    """

    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
    }

    try:
        response = app.providers.services.api_request(
            Sources.ANILIST.value,
            "POST",
            "https://graphql.anilist.co",
            headers=headers,
            params={"query": query},
        )
    except services.ProviderAPIError as error:
        if error.status_code == requests.codes.unauthorized:
            msg = _("Invalid AniList access token.")
            raise MediaImportError(msg) from error
        raise

    return response["data"]["Viewer"]["name"]


def importer(token, user, mode, username):
    """Import anime and manga ratings from Anilist."""
    anilist_importer = AniListImporter(token, user, mode, username)
    return anilist_importer.import_data()


class AniListImporter:
    """Class to handle importing user data from AniList."""

    def __init__(self, token, user, mode, username):
        """Initialize the importer with username, user, and mode.

        Args:
            username (str): AniList username to import from
            token (str): Encrypted access token for private imports (optional)
            user: Django user object to import data for
            mode (str): Import mode ("new" or "overwrite")
        """
        self.username = username
        self.token = token
        self.user = user
        self.mode = mode
        self.warnings = []

        if self.token is not None:
            self.token = helpers.decrypt(self.token)

        # Track existing media for "new" mode
        self.existing_media = helpers.get_existing_media(user)

        # Track every entry of each media to sync the current one and add the
        # missing repeats in "new" and "sync" modes
        self.existing_entries = {}
        if mode in ("new", "sync"):
            self.existing_entries = helpers.get_existing_entries(
                user,
                [MediaTypes.ANIME.value, MediaTypes.MANGA.value],
            )

        # Track existing media changed in "new" mode, by primary key
        self.to_update = defaultdict(dict)

        # Track media IDs to delete in overwrite mode
        self.to_delete = defaultdict(lambda: defaultdict(set))

        # Track bulk creation lists for each media type
        self.bulk_media = defaultdict(list)

        logger.info(
            "Initialized AniList importer for user %s with mode %s",
            username,
            mode,
        )

    def import_data(self):
        """Import all user data from AniList."""
        query = """
        query ($userName: String){
            anime: MediaListCollection(userName: $userName, type: ANIME) {
                lists {
                    isCustomList
                    entries {
                        id
                        media{
                            title {
                                userPreferred
                            }
                            coverImage {
                                large
                            }
                            id
                            idMal
                            chapters
                            episodes
                        }
                        status
                        score(format: POINT_10_DECIMAL)
                        progress
                        startedAt {
                            year
                            month
                            day
                        }
                        completedAt {
                            year
                            month
                            day
                        }
                        updatedAt
                        repeat
                        notes
                    }
                }
            }
            manga: MediaListCollection(userName: $userName, type: MANGA) {
                lists {
                    isCustomList
                    entries {
                        id
                        media{
                            title {
                                userPreferred
                            }
                            coverImage {
                                large
                            }
                            id
                            idMal
                            chapters
                        }
                        status
                        score(format: POINT_10_DECIMAL)
                        progress
                        startedAt {
                            year
                            month
                            day
                        }
                        completedAt {
                            year
                            month
                            day
                        }
                        updatedAt
                        repeat
                        notes
                    }
                }
            }
        }
        """
        variables = {"userName": self.username}
        url = "https://graphql.anilist.co"

        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"

        logger.info("Fetching anime and manga from AniList account")

        try:
            response = app.providers.services.api_request(
                Sources.ANILIST.value,
                "POST",
                url,
                params={"query": query, "variables": variables},
                headers=headers,
            )
        except requests.exceptions.HTTPError as error:
            error_message = error.response.json()["errors"][0].get("message")
            if error_message == "User not found":
                msg = _("User %(username)s not found.") % {"username": self.username}
                raise MediaImportError(msg) from error
            if error_message == "Private User":
                msg = _("User %(username)s is private.") % {"username": self.username}
                raise MediaImportError(msg) from error
            raise

        self._process_media_data(response["data"]["anime"], MediaTypes.ANIME.value)
        self._process_media_data(response["data"]["manga"], MediaTypes.MANGA.value)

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

    def _process_media_data(self, media_data, media_type):
        """Process media data for a specific type (anime/manga)."""
        logger.info("Processing %s from AniList", media_type)

        for status_list in media_data["lists"]:
            if not status_list["isCustomList"]:
                for content in status_list["entries"]:
                    try:
                        self._process_entry(content, media_type)
                    except Exception as e:
                        msg = f"Error processing history entry: {content}"
                        raise MediaImportUnexpectedError(msg) from e

    def _process_entry(self, content, media_type):
        """Process a single entry from AniList."""
        # Keep using MAL IDs when available, AniList only entries use AniList IDs
        if content["media"]["idMal"] is None:
            source = Sources.ANILIST.value
            media_id = str(content["media"]["id"])
        else:
            source = Sources.MAL.value
            media_id = str(content["media"]["idMal"])
        existing = self._get_existing(media_type, source, media_id)

        # Check if we should process this entry based on mode
        if not existing and not helpers.should_process_media(
            self.existing_media,
            self.to_delete,
            media_type,
            source,
            media_id,
            self.mode,
        ):
            return

        if content["status"] in ("CURRENT", "REPEATING"):
            status = Status.IN_PROGRESS.value
        else:
            status = content["status"].capitalize()

        current = {
            # AniList scores unrated media as 0
            "score": content["score"] or None,
            "progress": content["progress"] or 0,
            "status": status,
            "start_date": self._get_date(content["startedAt"]),
            "end_date": self._get_date(content["completedAt"]),
            "notes": content["notes"] or "",
        }
        max_progress = content["media"].get("episodes") or content["media"].get(
            "chapters",
        )

        repeats_count = content["repeat"]
        if content["status"] == "REPEATING" and repeats_count == 0:
            repeats_count = 1

        updated_at = (
            timezone.now()
            if content["updatedAt"] == 0
            else timezone.datetime.fromtimestamp(content["updatedAt"], tz=UTC)
        )

        # Existing media only gets the repeats it is missing
        if existing:
            missing = self._sync_existing(
                media_type,
                existing,
                current,
                max_progress,
                repeats_count + 1,
                updated_at=updated_at,
                content=content,
            )
            if not missing:
                return
            repeats_count = missing - 1

        item, _created = app.models.Item.objects.get_or_create(
            media_id=media_id,
            source=source,
            media_type=media_type,
            defaults={
                "title": content["media"]["title"]["userPreferred"],
                "image": content["media"]["coverImage"]["large"],
            },
        )
        model = apps.get_model(app_label="app", model_name=media_type)

        # Add completed repeats
        for _count in range(repeats_count):
            instance = model(
                item=item,
                user=self.user,
                **{
                    **current,
                    "progress": max_progress or 0,
                    "status": Status.COMPLETED.value,
                    "end_date": None,
                },
            )
            instance._history_date = updated_at
            self.bulk_media[media_type].append(instance)

        instance = model(item=item, user=self.user, **current)
        instance._history_date = updated_at

        self.bulk_media[media_type].append(instance)

    def _get_existing(self, media_type, source, media_id):
        """Get the media entry already in Yamtrack, in "new" and "sync" modes."""
        if self.mode not in ("new", "sync"):
            return None

        entries = self.existing_entries.get((media_type, source, media_id))
        return helpers.get_current_entry(entries) if entries else None

    def _sync_existing(
        self,
        media_type,
        media,
        current,
        max_progress,
        entries,
        *,
        updated_at,
        content,
    ):
        """Sync existing media and return how many of its entries are missing."""
        existing_count = len(
            self.existing_entries[
                media_type,
                media.item.source,
                media.item.media_id,
            ],
        )

        # In "sync" mode the later change wins: an entry changed in Yamtrack
        # after AniList's own change goes back to AniList, otherwise AniList's
        # values are taken over, dated with the time AniList changed them
        if self.mode == "sync" and entries <= existing_count:
            if self._push_newer_change(media, current, updated_at, content):
                return 0
            if helpers.replace_media(media, current, updated_at):
                media._history_date = updated_at
                self.to_update[media_type][media.pk] = media
            return 0

        changed, missing = helpers.sync_existing_entries(
            media,
            current,
            max_progress,
            entries,
            existing_count,
        )
        if changed:
            self.to_update[media_type][media.pk] = media

        return missing

    def _push_newer_change(self, media, current, updated_at, content):
        """Save the entry to AniList when Yamtrack changed it after AniList.

        Returns whether the entry was left to Yamtrack, so the values of AniList
        are not taken over.
        """
        changed_at = (
            media.history.order_by("-history_date")
            .values_list("history_date", flat=True)
            .first()
        )

        if changed_at is None or changed_at <= updated_at:
            return False

        if helpers.entry_differs(media, current):
            self._push_entry(media, content)

        return True

    def _push_entry(self, media, content):
        """Save the values of the media in Yamtrack to the AniList list."""
        if not self.token:
            title = content["media"]["title"]["userPreferred"]
            self.warnings.append(
                _(
                    "%(title)s: changed in Yamtrack but AniList needs an OAuth "
                    "import to be saved there.",
                )
                % {"title": title},
            )
            return

        variables = {
            "id": content.get("id"),
            "mediaId": content["media"]["id"],
            "status": ANILIST_STATUSES.get(media.status),
            "progress": media.progress,
            "score": float(media.score) if media.score is not None else 0,
            "startedAt": self._get_anilist_date(media.start_date),
            "completedAt": self._get_anilist_date(media.end_date),
            "notes": media.notes or None,
        }

        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": f"Bearer {self.token}",
        }

        try:
            app.providers.services.api_request(
                Sources.ANILIST.value,
                "POST",
                ANILIST_GRAPHQL_URL,
                params={"query": SAVE_ENTRY_MUTATION, "variables": variables},
                headers=headers,
            )
        except (services.ProviderAPIError, requests.exceptions.HTTPError) as error:
            self.warnings.append(
                _("%(title)s: could not be saved to AniList.")
                % {"title": content["media"]["title"]["userPreferred"]},
            )
            logger.warning("AniList entry of %s was not saved: %s", media, error)

    @staticmethod
    def _get_anilist_date(value):
        """Return a FuzzyDateInput from a datetime in Yamtrack."""
        if value is None:
            return None
        if timezone.is_aware(value):
            value = timezone.localtime(value)
        return {"year": value.year, "month": value.month, "day": value.day}

    def _get_date(self, date_dict):
        """Return date object from date dict."""
        if not date_dict["year"]:
            return None

        month = date_dict["month"] or 1
        day = date_dict["day"] or 1

        return timezone.datetime(
            year=date_dict["year"],
            month=month,
            day=day,
            hour=0,
            minute=0,
            second=0,
            tzinfo=timezone.get_current_timezone(),
        )

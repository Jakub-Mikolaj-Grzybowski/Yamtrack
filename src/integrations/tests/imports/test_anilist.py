import json
from datetime import UTC, date, datetime
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from app.models import (
    Anime,
    Manga,
    MediaTypes,
    Sources,
    Status,
)
from integrations.imports import (
    anilist,
    helpers,
)

mock_path = Path(__file__).resolve().parent.parent / "mock_data"
app_mock_path = (
    Path(__file__).resolve().parent.parent.parent.parent / "app" / "tests" / "mock_data"
)


class ImportAniList(TestCase):
    """Test importing media from AniList."""

    def setUp(self):
        """Create user for the tests."""
        self.credentials = {"username": "test", "password": "12345"}
        self.user = get_user_model().objects.create_user(**self.credentials)

    @patch("requests.Session.post")
    def test_import_anilist_public(self, mock_request):
        """Basic test importing anime and manga from AniList."""
        with Path(mock_path / "import_anilist.json").open() as file:
            anilist_response = json.load(file)
        mock_request.return_value.json.return_value = anilist_response

        anilist.importer(None, self.user, "new", "bloodthirstiness")

        self.assertEqual(Anime.objects.filter(user=self.user).count(), 4)
        self.assertEqual(Manga.objects.filter(user=self.user).count(), 3)
        self.assertEqual(
            Anime.objects.get(user=self.user, item__title="FLCL").status,
            Status.PAUSED.value,
        )
        self.assertEqual(
            Manga.objects.filter(user=self.user, item__title="One Punch-Man")
            .first()
            .score,
            9,
        )
        self.assertEqual(
            Anime.objects.get(user=self.user, item__title="FLCL")
            .history.first()
            .history_date,
            datetime(2025, 6, 4, 10, 11, 17, tzinfo=UTC),
        )

    @patch("requests.Session.post")
    def test_import_anilist_private(self, mock_request):
        """Basic test importing anime and manga from AniList."""
        with Path(mock_path / "import_anilist.json").open() as file:
            anilist_response = json.load(file)
        mock_request.return_value.json.return_value = anilist_response

        anilist.importer(
            helpers.encrypt("token"),
            self.user,
            "new",
            "username",
        )

        self.assertEqual(Anime.objects.filter(user=self.user).count(), 4)
        self.assertEqual(Manga.objects.filter(user=self.user).count(), 3)
        self.assertEqual(
            Anime.objects.get(user=self.user, item__title="FLCL").status,
            Status.PAUSED.value,
        )
        self.assertEqual(
            Manga.objects.filter(user=self.user, item__title="One Punch-Man")
            .first()
            .score,
            9,
        )
        self.assertEqual(
            Anime.objects.get(user=self.user, item__title="FLCL")
            .history.first()
            .history_date,
            datetime(2025, 6, 4, 10, 11, 17, tzinfo=UTC),
        )

    def test_user_not_found(self):
        """Test that an error is raised if the user is not found."""
        self.assertRaises(
            helpers.MediaImportError,
            anilist.importer,
            None,
            self.user,
            "new",
            "fhdsufdsu",
        )


class AniListNewModeTestCase(TestCase):
    """Helpers shared by the AniList import tests in "new" and "sync" modes."""

    def setUp(self):
        """Create user for the tests."""
        self.credentials = {"username": "test", "password": "12345"}
        self.user = get_user_model().objects.create_user(**self.credentials)

    def anime(self, status, progress, score=0, repeat=0, mal_id=1):
        """Return an AniList anime list entry."""
        completed = status == "COMPLETED"
        return {
            "media": {
                "title": {"userPreferred": "Cowboy Bebop"},
                "coverImage": {"large": "https://example.com/image.jpg"},
                "id": 1,
                "idMal": mal_id,
                "chapters": None,
                "episodes": 26,
            },
            "status": status,
            "score": score,
            "progress": progress,
            "startedAt": {"year": 2023, "month": 1, "day": 1},
            "completedAt": {
                "year": 2023 if completed else None,
                "month": 2 if completed else None,
                "day": 1 if completed else None,
            },
            "updatedAt": 1672531200,
            "repeat": repeat,
            "notes": None,
        }

    def run_import(self, anime, mode="new", token=None):
        """Run an AniList import of a single anime list entry."""
        result, __ = self.run_import_calls(anime, mode=mode, token=token)
        return result

    def run_import_calls(self, anime, mode="new", token=None):
        """Run the import and return its result with the API request mock."""
        response = {
            "data": {
                "anime": {"lists": [{"isCustomList": False, "entries": [anime]}]},
                "manga": {"lists": []},
            },
        }
        with patch(
            "app.providers.services.api_request",
            return_value=response,
        ) as mock_api_request:
            result = anilist.importer(token, self.user, mode, "test")
        return result, mock_api_request


class ImportAniListNewMode(AniListNewModeTestCase):
    """Test that "new" mode only imports what is missing from Yamtrack."""

    def test_existing_anime_is_synced(self):
        """An existing anime gets its progress, status, score and end date."""
        self.run_import(self.anime("CURRENT", 3))
        self.assertIsNone(Anime.objects.get(user=self.user).score)

        self.run_import(self.anime("COMPLETED", 26, score=8.5))

        anime = Anime.objects.get(user=self.user)
        self.assertEqual(anime.progress, 26)
        self.assertEqual(anime.status, Status.COMPLETED.value)
        self.assertEqual(float(anime.score), 8.5)
        self.assertEqual(timezone.localdate(anime.end_date), date(2023, 2, 1))

    def test_rewatch_is_added(self):
        """A rewatch adds a new entry once and is completed later."""
        self.run_import(self.anime("COMPLETED", 26, score=8))

        rewatch = self.anime("REPEATING", 3, score=9)
        self.run_import(rewatch)
        self.run_import(rewatch)

        entries = Anime.objects.filter(user=self.user).order_by("created_at")
        self.assertEqual(
            [(anime.status, anime.progress) for anime in entries],
            [(Status.COMPLETED.value, 26), (Status.IN_PROGRESS.value, 3)],
        )
        # The score tracked in Yamtrack is kept
        self.assertEqual(entries[0].score, 8)

        self.run_import(self.anime("COMPLETED", 26, repeat=1))

        entries = Anime.objects.filter(user=self.user)
        self.assertEqual(entries.count(), 2)
        self.assertTrue(
            all(anime.status == Status.COMPLETED.value for anime in entries),
        )

    def test_manga_reread_uses_chapters(self):
        """A finished manga reread is imported with the manga chapters."""
        manga = {
            "media": {
                "title": {"userPreferred": "Monster"},
                "coverImage": {"large": "https://example.com/image.jpg"},
                "idMal": 1,
                "chapters": 162,
            },
            "status": "COMPLETED",
            "score": 0,
            "progress": 162,
            "startedAt": {"year": None, "month": None, "day": None},
            "completedAt": {"year": None, "month": None, "day": None},
            "updatedAt": 1672531200,
            "repeat": 1,
            "notes": None,
        }
        response = {
            "data": {
                "anime": {"lists": []},
                "manga": {"lists": [{"isCustomList": False, "entries": [manga]}]},
            },
        }
        with patch(
            "app.providers.services.api_request",
            return_value=response,
        ) as mock_api_request:
            anilist.importer(None, self.user, "new", "test")

        query = mock_api_request.call_args.kwargs["params"]["query"]
        manga_query = query.split("manga: MediaListCollection")[1]
        self.assertIn("chapters", manga_query)

        entries = Manga.objects.filter(user=self.user)
        self.assertEqual([manga.progress for manga in entries], [162, 162])

    def test_anime_without_mal_id_uses_anilist(self):
        """An anime without a MAL ID is imported and synced with its AniList ID."""
        self.run_import(self.anime("CURRENT", 3, mal_id=None))

        anime = Anime.objects.get(user=self.user)
        self.assertEqual(anime.item.source, Sources.ANILIST.value)
        self.assertEqual(anime.item.media_id, "1")

        self.run_import(self.anime("COMPLETED", 26, mal_id=None))

        anime = Anime.objects.get(user=self.user)
        self.assertEqual(anime.progress, 26)
        self.assertEqual(anime.status, Status.COMPLETED.value)


class ImportAniListSyncMode(AniListNewModeTestCase):
    """Test that "sync" mode takes the later change of Yamtrack and AniList."""

    def test_dropped_status_is_taken_over(self):
        """An anime dropped in AniList becomes dropped in Yamtrack."""
        self.run_import(self.anime("CURRENT", 3))
        self.assertEqual(
            Anime.objects.get(user=self.user).status,
            Status.IN_PROGRESS.value,
        )

        self.run_import(self.anime("DROPPED", 3), "sync")

        self.assertEqual(Anime.objects.get(user=self.user).status, Status.DROPPED.value)

    def test_lower_progress_is_taken_over(self):
        """Progress lowered in AniList goes down in Yamtrack too."""
        self.run_import(self.anime("CURRENT", 10))

        self.run_import(self.anime("CURRENT", 4), "sync")

        self.assertEqual(Anime.objects.get(user=self.user).progress, 4)

    def test_score_is_taken_over(self):
        """A score changed in AniList replaces the one in Yamtrack."""
        self.run_import(self.anime("CURRENT", 3, score=5))
        self.assertEqual(float(Anime.objects.get(user=self.user).score), 5)

        self.run_import(self.anime("CURRENT", 3, score=9), "sync")

        self.assertEqual(float(Anime.objects.get(user=self.user).score), 9)

    def test_unchanged_entry_writes_no_history(self):
        """An entry already matching AniList is left alone."""
        self.run_import(self.anime("CURRENT", 3), "sync")
        anime = Anime.objects.get(user=self.user)
        history_count = anime.history.count()

        self.run_import(self.anime("CURRENT", 3), "sync")

        self.assertEqual(
            Anime.objects.get(user=self.user).history.count(),
            history_count,
        )

    def test_change_is_dated_with_anilist_update_time(self):
        """A change is written with the time AniList last changed the entry."""
        self.run_import(self.anime("CURRENT", 3))

        changed = self.anime("CURRENT", 4)
        changed["updatedAt"] = 1704067200
        self.run_import(changed, "sync")

        anime = Anime.objects.get(user=self.user)
        self.assertEqual(anime.progress, 4)
        self.assertEqual(
            anime.history.first().history_date,
            datetime(2024, 1, 1, 0, 0, tzinfo=UTC),
        )

    def test_missing_entry_is_created(self):
        """An entry only AniList has is created in update mode too."""
        imported_counts, _ = self.run_import(self.anime("CURRENT", 3), "sync")

        self.assertEqual(imported_counts[MediaTypes.ANIME.value], 1)
        self.assertEqual(Anime.objects.filter(user=self.user).count(), 1)

    def test_completed_entry_gets_end_date_and_lost_drops_it(self):
        """Finishing an entry sets the end date, going back to current clears it."""
        self.run_import(self.anime("CURRENT", 21))

        self.run_import(self.anime("COMPLETED", 26), "sync")
        self.assertEqual(
            timezone.localdate(Anime.objects.get(user=self.user).end_date),
            date(2023, 2, 1),
        )

        self.run_import(self.anime("PAUSED", 24), "sync")

        anime = Anime.objects.get(user=self.user)
        self.assertEqual(anime.status, Status.PAUSED.value)
        self.assertEqual(anime.progress, 24)
        self.assertIsNone(anime.end_date)

    def save_progress(self, progress):
        """Change the anime entry in Yamtrack, as the app does."""
        anime = Anime.objects.get(user=self.user)
        anime.progress = progress
        anime.save()

    def mutations(self, mock_api_request):
        """Return the SaveMediaListEntry variables sent to AniList."""
        return [
            call.kwargs["params"]["variables"]
            for call in mock_api_request.call_args_list
            if "SaveMediaListEntry" in call.kwargs["params"]["query"]
        ]

    def test_change_made_in_yamtrack_is_saved_to_anilist(self):
        """A newer progress in Yamtrack goes back to AniList."""
        self.run_import(self.anime("CURRENT", 3))
        self.save_progress(7)

        __, mock_api_request = self.run_import_calls(
            self.anime("CURRENT", 3),
            "sync",
            token=helpers.encrypt("token"),
        )

        sent = self.mutations(mock_api_request)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["progress"], 7)
        self.assertEqual(sent[0]["status"], "CURRENT")
        self.assertEqual(Anime.objects.get(user=self.user).progress, 7)

    def test_newer_anilist_change_replaces_yamtrack(self):
        """A newer AniList entry is taken over and nothing is sent back."""
        self.run_import(self.anime("CURRENT", 3))
        self.save_progress(7)
        Anime.history.filter(id=Anime.objects.get(user=self.user).pk).update(
            history_date=datetime(2023, 6, 1, tzinfo=UTC),
        )

        newer = self.anime("CURRENT", 12)
        newer["updatedAt"] = 1704067200
        __, mock_api_request = self.run_import_calls(
            newer,
            "sync",
            token=helpers.encrypt("token"),
        )

        self.assertEqual(self.mutations(mock_api_request), [])
        self.assertEqual(Anime.objects.get(user=self.user).progress, 12)

    def test_dropped_in_yamtrack_is_saved_to_anilist(self):
        """An anime dropped in Yamtrack is dropped on AniList too."""
        self.run_import(self.anime("CURRENT", 3))
        anime = Anime.objects.get(user=self.user)
        anime.status = Status.DROPPED.value
        anime.save()

        __, mock_api_request = self.run_import_calls(
            self.anime("CURRENT", 3),
            "sync",
            token=helpers.encrypt("token"),
        )

        sent = self.mutations(mock_api_request)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["status"], "DROPPED")

    def test_public_import_warns_instead_of_saving(self):
        """Without an OAuth token a newer Yamtrack change cannot be saved."""
        self.run_import(self.anime("CURRENT", 3))
        self.save_progress(7)

        __, warnings = self.run_import(self.anime("CURRENT", 3), "sync")

        self.assertIn("needs an OAuth import to be saved there", warnings)
        self.assertEqual(Anime.objects.get(user=self.user).progress, 7)

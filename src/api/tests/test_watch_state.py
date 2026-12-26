from datetime import UTC, datetime
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase

from app.models import TV, Episode, Item, MediaTypes, Movie, Season, Sources, Status


def tv_seasons_metadata(tmdb_id, season_numbers):  # noqa: ARG001
    """Return TMDB metadata of a show with the episodes of every season."""
    metadata = {
        "title": "Test Show",
        "image": "poster.jpg",
    }
    for season_number in season_numbers:
        metadata[f"season/{season_number}"] = {
            "title": "Test Show",
            "image": "season.jpg",
            "episodes": [
                {"episode_number": 1, "still_path": None},
                {"episode_number": 2, "still_path": None},
                {"episode_number": 3, "still_path": None},
            ],
        }
    return metadata


class WatchStateAddonTestCase(TestCase):
    """Helpers shared by the AIOStreams addon tests."""

    def setUp(self):
        """Create a user with an addon token and quiet the providers."""
        self.user = get_user_model().objects.create_user(username="addon-user")
        self.token = self.user.token
        self.fetch_releases = patch("app.models.Item.fetch_releases", return_value=None)
        self.fetch_releases.start()
        self.addCleanup(self.fetch_releases.stop)
        self.addCleanup(patch.stopall)

    def base(self, token=None):
        """Return the addon URL prefix."""
        return f"/api/v1/aiostreams/{token or self.token}"

    def pull(self, since=None):
        """Call the pull half."""
        params = {"since": since} if since else {}
        return self.client.get(
            f"{self.base()}/watch_state/pull.json",
            params,
        )

    def push(self, media_type, item_id, payload, token=None):
        """Call the push half."""
        return self.client.post(
            f"{self.base(token)}/watch_state/push/{media_type}/{item_id}.json",
            payload,
            content_type="application/json",
        )

    def make_show(self, tmdb_id="100", status=Status.IN_PROGRESS.value):
        """Create a show in Yamtrack."""
        tv_item = Item.objects.create(
            media_id=tmdb_id,
            source=Sources.TMDB.value,
            media_type=MediaTypes.TV.value,
            title="Test Show",
            image="poster.jpg",
        )
        tv = TV.objects.create(item=tv_item, user=self.user, status=status)
        season_item, _created = Item.objects.get_or_create(
            media_id=tmdb_id,
            source=Sources.TMDB.value,
            media_type=MediaTypes.SEASON.value,
            season_number=1,
            defaults={"title": "Test Show", "image": "season.jpg"},
        )
        season, _created = Season.objects.get_or_create(
            item=season_item,
            user=self.user,
            related_tv=tv,
            defaults={"status": status},
        )
        return tv, season

    def add_episode(self, season, episode_number, watched_at):
        """Record a watched episode of a season."""
        episode_item, _created = Item.objects.get_or_create(
            media_id=season.item.media_id,
            source=Sources.TMDB.value,
            media_type=MediaTypes.EPISODE.value,
            season_number=season.item.season_number,
            episode_number=episode_number,
            defaults={"title": "Episode", "image": "episode.jpg"},
        )
        return Episode.objects.create(
            item=episode_item,
            related_season=season,
            end_date=watched_at,
        )

    def patch_metadata(self):
        """Patch the TMDB metadata the addon reads."""

        def get_media_metadata(media_type, media_id, source, season_numbers=None):  # noqa: ARG001
            if media_type == "tv_with_seasons":
                return tv_seasons_metadata(media_id, season_numbers or [])
            return {"title": "Test Show", "image": "poster.jpg"}

        return patch(
            "app.providers.services.get_media_metadata",
            side_effect=get_media_metadata,
        )

    def make_movie(self, tmdb_id="500", status=Status.COMPLETED.value, score=None):
        """Create a film in Yamtrack."""
        movie_item = Item.objects.create(
            media_id=tmdb_id,
            source=Sources.TMDB.value,
            media_type=MediaTypes.MOVIE.value,
            title="Test Movie",
            image="movie.jpg",
        )
        return Movie.objects.create(
            item=movie_item,
            user=self.user,
            status=status,
            progress=1 if status == Status.COMPLETED.value else 0,
            score=score,
        )


class WatchStateManifestTests(WatchStateAddonTestCase):
    """The manifest declares the watch_state resource."""

    def test_manifest_declares_watch_state(self):
        """The manifest names the resource, the version and both halves."""
        response = self.client.get(f"{self.base()}/manifest.json")

        self.assertEqual(response.status_code, 200)
        manifest = response.json()
        self.assertEqual(manifest["types"], ["movie", "series"])
        self.assertEqual(manifest["resources"][0]["name"], "watch_state")
        watch_state = manifest["watchState"]
        self.assertEqual(watch_state["version"], 2)
        self.assertIn("played", watch_state["push"]["events"])
        self.assertTrue(watch_state["pull"]["watched"])

    def test_bad_token_is_unauthorized(self):
        """An unknown addon token is rejected."""
        response = self.client.get(f"{self.base('nope')}/manifest.json")
        self.assertEqual(response.status_code, 401)


class WatchStatePullTests(WatchStateAddonTestCase):
    """The pull half serves the library of the user."""

    def watched_at(self, day):
        """Return a datetime on a day of January 2024."""
        return datetime(2024, 1, day, 20, 0, tzinfo=UTC)

    def test_pull_serves_the_library(self):
        """Watched shows, films, drops, watchlist and ratings are served."""
        tv, season = self.make_show()
        self.add_episode(season, 1, self.watched_at(1))
        self.add_episode(season, 2, self.watched_at(2))
        self.make_movie("501", score=8)
        self.make_movie("502", status=Status.PLANNING.value)
        TV.objects.filter(pk=tv.pk).update(status=Status.DROPPED.value)

        payload = self.pull().json()

        self.assertEqual(payload["items"], [])
        watched = payload["watched"]
        self.assertEqual(watched["movies"], ["tmdb:501"])
        self.assertEqual(
            watched["episodes"],
            ["tmdb:100:1:1", "tmdb:100:1:2"],
        )
        self.assertEqual(watched["counts"], {"tmdb:100": {"watched": 2, "total": 0}})
        self.assertEqual(watched["dropped"], ["tmdb:100"])
        next_up = watched["nextUp"][0]
        self.assertEqual(next_up["videoId"], "tmdb:100:1:2")
        self.assertEqual(next_up["episode"], 2)

        self.assertEqual(
            [(entry["type"], entry["metaId"]) for entry in payload["watchlist"]],
            [("movie", "tmdb:502")],
        )
        self.assertEqual(
            [
                (entry["metaId"], entry["rating"])
                for entry in payload["ratings"]
            ],
            [("tmdb:501", 8.0)],
        )

    def test_season_rating_is_served(self):
        """A rated season rides on its show id with the season number."""
        __, season = self.make_show()
        Season.objects.filter(pk=season.pk).update(score=7)

        ratings = self.pull().json()["ratings"]

        self.assertEqual(
            ratings,
            [
                {
                    "type": "series",
                    "metaId": "tmdb:100",
                    "season": 1,
                    "rating": 7.0,
                    "at": ratings[0]["at"],
                },
            ],
        )

    def test_since_skips_the_library(self):
        """A version AIOStreams already has leaves the library out."""
        self.make_movie()
        version = self.pull().json()["version"]

        payload = self.pull(since=version).json()

        self.assertEqual(payload, {"version": version, "items": []})

    def test_watching_changes_the_version(self):
        """A new watch gives a new version token."""
        __, season = self.make_show()
        before = self.pull().json()["version"]

        self.add_episode(season, 1, self.watched_at(1))

        self.assertNotEqual(before, self.pull().json()["version"])


class WatchStatePushTests(WatchStateAddonTestCase):
    """The push half writes what AIOStreams reports."""

    def event(self, name, **extra):
        """Return a push event payload."""
        payload = {
            "id": f"{name}:1:1700000000",
            "event": name,
            "scope": "movie",
            "at": 1704067200,
            "metaId": "tmdb:500",
            "videoId": "tmdb:500",
            "ids": {"tmdb": 500},
        }
        payload.update(extra)
        return payload

    def test_played_movie_is_watched(self):
        """A played film ends up completed at the time of the event."""
        response = self.push("movie", "tmdb:500", self.event("played"))

        self.assertEqual(response.status_code, 204)
        movie = Movie.objects.get(user=self.user)
        self.assertEqual(movie.status, Status.COMPLETED.value)
        self.assertEqual(movie.progress, 1)
        self.assertEqual(movie.end_date, datetime(2024, 1, 1, 0, 0, tzinfo=UTC))

    def test_duplicate_stop_is_written_once(self):
        """The same watch reported twice makes one entry."""
        self.push("movie", "tmdb:500", self.event("stop", played=True))
        self.push(
            "movie",
            "tmdb:500",
            self.event("played", at=1704067200 + 60),
        )

        self.assertEqual(Movie.objects.filter(user=self.user).count(), 1)

    def test_stop_not_played_writes_nothing(self):
        """Stopping below the played threshold leaves no watch behind."""
        self.push("movie", "tmdb:500", self.event("stop", played=False))

        self.assertEqual(Movie.objects.filter(user=self.user).count(), 0)

    def test_played_episode_is_watched(self):
        """A played episode of an unknown show is created from TMDB."""
        with self.patch_metadata():
            response = self.push(
                "series",
                "tmdb:100:1:2",
                self.event(
                    "played",
                    scope="episode",
                    metaId="tmdb:100",
                    videoId="tmdb:100:1:2",
                    ids={"tmdb": 100},
                    season=1,
                    episode=2,
                ),
            )

        self.assertEqual(response.status_code, 204)
        episode = Episode.objects.get(related_season__related_tv__user=self.user)
        self.assertEqual(episode.item.episode_number, 2)
        self.assertEqual(
            episode.end_date,
            datetime(2024, 1, 1, 0, 0, tzinfo=UTC),
        )
        self.assertEqual(
            TV.objects.get(user=self.user).status,
            Status.IN_PROGRESS.value,
        )

    def test_unplayed_movie_is_removed(self):
        """Clearing the watched mark removes the watch."""
        self.make_movie()

        response = self.push("movie", "tmdb:500", self.event("unplayed"))

        self.assertEqual(response.status_code, 204)
        self.assertEqual(Movie.objects.filter(user=self.user).count(), 0)

    def test_unplayed_episode_is_removed(self):
        """Clearing an episode removes its watch and nothing else."""
        __, season = self.make_show()
        self.add_episode(season, 1, datetime(2024, 1, 1, tzinfo=UTC))
        self.add_episode(season, 2, datetime(2024, 1, 2, tzinfo=UTC))

        self.push(
            "series",
            "tmdb:100:1:1",
            self.event(
                "unplayed",
                scope="episode",
                metaId="tmdb:100",
                videoId="tmdb:100:1:1",
                ids={"tmdb": 100},
                season=1,
                episode=1,
            ),
        )

        self.assertEqual(
            list(
                Episode.objects.filter(related_season__user=self.user).values_list(
                    "item__episode_number",
                    flat=True,
                ),
            ),
            [2],
        )

    def test_bulk_mark_writes_every_video(self):
        """A season mark arrives once with every video it changes."""
        payload = self.event(
            "played",
            scope="season",
            metaId="tmdb:100",
            videoId="tmdb:100:1:1",
            ids={"tmdb": 100},
            season=1,
            videos=[
                {"videoId": "tmdb:100:1:1", "season": 1, "episode": 1},
                {"videoId": "tmdb:100:1:2", "season": 1, "episode": 2},
            ],
        )
        with self.patch_metadata():
            response = self.push("series", "tmdb:100", payload)

        self.assertEqual(response.status_code, 204)
        self.assertEqual(
            list(
                Episode.objects.filter(related_season__user=self.user)
                .order_by("item__episode_number")
                .values_list("item__episode_number", flat=True),
            ),
            [1, 2],
        )

    def test_dropped_and_undropped_show(self):
        """Dropping a show marks it dropped, undropping brings it back."""
        tv, season = self.make_show()

        self.push(
            "series",
            "tmdb:100",
            self.event(
                "dropped",
                scope="series",
                metaId="tmdb:100",
                ids={"tmdb": 100},
            ),
        )
        self.assertEqual(TV.objects.get(pk=tv.pk).status, Status.DROPPED.value)
        self.assertEqual(Season.objects.get(pk=season.pk).status, Status.DROPPED.value)

        self.push(
            "series",
            "tmdb:100",
            self.event(
                "undropped",
                scope="series",
                metaId="tmdb:100",
                ids={"tmdb": 100},
            ),
        )
        self.assertEqual(TV.objects.get(pk=tv.pk).status, Status.IN_PROGRESS.value)

    def test_rated_and_unrated_show(self):
        """Rating a show sets its score, clearing it removes the score."""
        tv, __season = self.make_show()

        self.push(
            "series",
            "tmdb:100",
            self.event(
                "rated",
                scope="series",
                metaId="tmdb:100",
                ids={"tmdb": 100},
                rating=8.5,
            ),
        )
        self.assertEqual(float(TV.objects.get(pk=tv.pk).score), 8.5)

        self.push(
            "series",
            "tmdb:100",
            self.event(
                "unrated",
                scope="series",
                metaId="tmdb:100",
                ids={"tmdb": 100},
            ),
        )
        self.assertIsNone(TV.objects.get(pk=tv.pk).score)

    def test_rating_out_of_range_is_ignored(self):
        """A rating outside 0 to 10 is skipped."""
        tv, __season = self.make_show()

        self.push(
            "series",
            "tmdb:100",
            self.event(
                "rated",
                scope="series",
                metaId="tmdb:100",
                ids={"tmdb": 100},
                rating=44,
            ),
        )
        self.assertIsNone(TV.objects.get(pk=tv.pk).score)

    def test_watchlisted_movie_is_planned(self):
        """Favouriting a film puts it on the planned list."""
        with patch(
            "app.providers.tmdb.movie",
            return_value={"title": "Test Movie", "image": "movie.jpg"},
        ):
            response = self.push("movie", "tmdb:500", self.event("watchlisted"))

        self.assertEqual(response.status_code, 204)
        self.assertEqual(
            Movie.objects.get(user=self.user).status,
            Status.PLANNING.value,
        )

        self.push("movie", "tmdb:500", self.event("unwatchlisted"))
        self.assertEqual(Movie.objects.filter(user=self.user).count(), 0)

    def test_bad_token_is_unauthorized(self):
        """An unknown addon token gets 401, so AIOStreams holds the backlog."""
        response = self.push(
            "movie",
            "tmdb:500",
            self.event("played"),
            token="nope",  # noqa: S106
        )
        self.assertEqual(response.status_code, 401)

    def test_invalid_json_is_rejected(self):
        """A body that is not a JSON object is a client error."""
        response = self.client.post(
            f"{self.base()}/watch_state/push/movie/tmdb:500.json",
            "not json",
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)


class WatchStateVersionTests(WatchStateAddonTestCase):
    """The version token follows the library of the user."""

    def test_library_size_changes_the_version(self):
        """Removing a media gives a new version token, so the pull resends."""
        movie = self.make_movie()
        before = self.pull().json()["version"]
        movie.delete()

        self.assertNotEqual(before, self.pull().json()["version"])
        payload = self.pull(since=before).json()
        self.assertEqual(payload["watched"]["movies"], [])

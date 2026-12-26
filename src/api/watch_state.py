"""AIOStreams tracker addon: the watch_state resource.

AIOStreams reads the Yamtrack library from the pull half and reports back what
is played, rated, watchlisted and dropped to the push half, following the
watch_state resource of the AIOStreams addon protocol (version 2).
"""

import logging
import re
from datetime import UTC, datetime
from decimal import Decimal

from django.conf import settings
from django.db.models import Max
from django.utils import timezone

import app
from app.models import (
    TV,
    Episode,
    MediaTypes,
    Movie,
    Season,
    Sources,
    Status,
)
from app.providers import services

logger = logging.getLogger(__name__)

# Events the push half takes. start, pause and dismissed only carry a resume
# position, and Yamtrack keeps none, so they are left out.
PUSH_EVENTS = [
    "stop",
    "played",
    "unplayed",
    "watchlisted",
    "unwatchlisted",
    "dropped",
    "undropped",
    "rated",
    "unrated",
]

# The pull half publishes TMDB ids; ids of a meta are matched against these
ID_PREFIXES = ["tmdb:", "tt", "tvdb:"]

PULL_TTL_SECONDS = 300

# Watches this close together are the same watch reported twice
DUPLICATE_WINDOW = 300

MIN_RATING = 0
MAX_RATING = 10


class PushError(Exception):
    """Raised when an event could not be written yet and has to be retried."""


def manifest():
    """Return the Stremio addon manifest declaring the watch_state resource."""
    return {
        "id": "community.yamtrack",
        "version": _manifest_version(),
        "name": "Yamtrack",
        "description": (
            "Your Yamtrack library as watch state: watched, watchlist, ratings "
            "and dropped shows, and what you play back into Yamtrack."
        ),
        "types": ["movie", "series"],
        "resources": [
            {
                "name": "watch_state",
                "types": ["movie", "series"],
                "idPrefixes": list(ID_PREFIXES),
            },
        ],
        "watchState": {
            "version": 2,
            "push": {"events": list(PUSH_EVENTS), "bulk": True},
            "pull": {
                "items": True,
                "watched": True,
                "watchlist": True,
                "ratings": True,
                "ttlSeconds": PULL_TTL_SECONDS,
            },
        },
    }


def _manifest_version():
    """Return the version Stremio expects, a release version or 1.0.0."""
    version = str(getattr(settings, "VERSION", "dev"))
    if re.match(r"^\d+\.\d+\.\d+", version):
        return version
    return "1.0.0"


def pull(user, since=None):
    """Return the watch_state pull answer of the user."""
    version = _library_version(user)

    # Yamtrack keeps no resume positions, only the watched library
    answer = {"version": version, "items": []}

    if since == version:
        return answer

    answer["watched"] = _watched(user)
    answer["watchlist"] = _watchlist(user)
    answer["ratings"] = _ratings(user)
    return answer


def _library_version(user):
    """Return the token AIOStreams sends back as since to skip the library.

    It follows the last change of the user's media and the size of the library,
    so anything added, watched, rated or removed gives a new token.
    """
    latest = None
    counts = []

    for model in (Movie, TV, Season):
        pks = list(model.objects.filter(user=user).values_list("pk", flat=True))
        counts.append(len(pks))
        if not pks:
            continue
        stamp = (
            model.history.filter(id__in=pks)
            .order_by("-history_date")
            .values_list("history_date", flat=True)
            .first()
        )
        if stamp and (latest is None or stamp > latest):
            latest = stamp

    episodes = Episode.objects.filter(related_season__related_tv__user=user)
    counts.append(episodes.count())
    episode_changes = episodes.aggregate(
        last_end=Max("end_date"),
        last_created=Max("created_at"),
    )
    for stamp in episode_changes.values():
        if stamp and (latest is None or stamp > latest):
            latest = stamp

    changed_at = int(latest.timestamp()) if latest else 0
    library_size = "-".join(str(count) for count in counts)
    return f"yamtrack:{changed_at}:{library_size}"


def _base_id(media_id):
    """Return the id of a film or show the pull half publishes."""
    return f"tmdb:{media_id}"


def _video_id(media_id, season_number, episode_number):
    """Return the id of an episode the pull half publishes."""
    return f"tmdb:{media_id}:{season_number}:{episode_number}"


def _watched(user):
    """Return the watched library, the dropped shows and the next episodes."""
    movies = sorted(
        {
            _base_id(movie.item.media_id)
            for movie in Movie.objects.filter(
                user=user,
                status=Status.COMPLETED.value,
            ).select_related("item")
        },
    )

    shows = {}
    rows = Episode.objects.filter(
        related_season__related_tv__user=user,
        end_date__isnull=False,
    ).values_list(
        "related_season__related_tv__item__media_id",
        "related_season__item__season_number",
        "item__episode_number",
        "end_date",
    )
    for media_id, season_number, episode_number, end_date in rows:
        if season_number is None or episode_number is None:
            continue
        group = shows.setdefault(media_id, {"seen": set(), "last": None})
        group["seen"].add((season_number, episode_number))
        candidate = (end_date, season_number, episode_number)
        if group["last"] is None or candidate > group["last"]:
            group["last"] = candidate

    episodes = []
    counts = {}
    next_up = []
    for media_id, group in shows.items():
        base = _base_id(media_id)
        for season_number, episode_number in sorted(group["seen"]):
            episodes.append(_video_id(media_id, season_number, episode_number))
        # Yamtrack knows no episode total from the library alone
        counts[base] = {"watched": len(group["seen"]), "total": 0}
        end_date, season_number, episode_number = group["last"]
        next_up.append(
            {
                "type": "series",
                "metaId": base,
                "videoId": _video_id(media_id, season_number, episode_number),
                "season": season_number,
                "episode": episode_number,
                "at": int(end_date.timestamp()),
            },
        )

    dropped = sorted(
        {
            _base_id(tv.item.media_id)
            for tv in TV.objects.filter(
                user=user,
                status=Status.DROPPED.value,
            ).select_related("item")
        },
    )

    return {
        "movies": movies,
        "episodes": sorted(episodes),
        "counts": counts,
        "nextUp": next_up,
        "dropped": dropped,
    }


def _watchlist(user):
    """Return the planned films and shows as the watchlist."""
    entries = []
    for model, kind in ((Movie, "movie"), (TV, "series")):
        planned = model.objects.filter(
            user=user,
            status=Status.PLANNING.value,
        ).select_related("item")
        entries.extend(
            {
                "type": kind,
                "metaId": _base_id(media.item.media_id),
                "at": int(media.created_at.timestamp()),
            }
            for media in planned
        )
    return entries


def _ratings(user):
    """Return the rated films, shows and seasons on the 0 to 10 scale."""
    entries = []
    for model, kind in ((Movie, "movie"), (TV, "series")):
        entries.extend(_ratings_of(model, user, kind))

    seasons = list(
        Season.objects.filter(
            user=user,
            score__isnull=False,
        ).select_related("item", "related_tv__item"),
    )
    changed_at = _last_changes(Season, [season.pk for season in seasons])
    entries.extend(
        {
            "type": "series",
            "metaId": _base_id(season.related_tv.item.media_id),
            "season": season.item.season_number,
            "rating": float(season.score),
            "at": _as_unix(changed_at.get(season.pk)),
        }
        for season in seasons
    )
    return entries


def _ratings_of(model, user, kind):
    """Return the rated media of one model."""
    rated = list(
        model.objects.filter(user=user, score__isnull=False).select_related("item"),
    )
    changed_at = _last_changes(model, [media.pk for media in rated])
    return [
        {
            "type": kind,
            "metaId": _base_id(media.item.media_id),
            "rating": float(media.score),
            "at": _as_unix(changed_at.get(media.pk)),
        }
        for media in rated
    ]


def _last_changes(model, pks):
    """Return the date of the last change of each media, by primary key."""
    if not pks:
        return {}
    rows = (
        model.history.filter(id__in=pks)
        .values("id")
        .annotate(changed_at=Max("history_date"))
    )
    return {row["id"]: row["changed_at"] for row in rows}


def _as_unix(value):
    """Return a datetime as Unix seconds, 0 when it is missing."""
    if value is None:
        return 0
    return int(value.timestamp())


def push(user, media_type, item_id, payload):
    """Handle one watch_state push event of the user."""
    event = payload.get("event")

    if event not in PUSH_EVENTS:
        return

    # Stopped below the played threshold: Yamtrack keeps no resume point
    if event == "stop" and not payload.get("played"):
        return

    if event in ("stop", "played", "unplayed"):
        _handle_watched(user, media_type, item_id, payload, event)
    elif event in ("dropped", "undropped"):
        _handle_dropped(user, media_type, item_id, payload, event)
    elif event in ("watchlisted", "unwatchlisted"):
        _handle_watchlisted(user, media_type, item_id, payload, event)
    elif event in ("rated", "unrated"):
        _handle_rated(user, media_type, item_id, payload, event)


def _media_id(payload, item_id):
    """Return the TMDB id of the film or show an event is about."""
    ids = payload.get("ids") or {}
    tmdb_id = ids.get("tmdb") if isinstance(ids, dict) else None
    if tmdb_id:
        return str(tmdb_id)

    for candidate in (payload.get("metaId"), item_id):
        tmdb_id = _tmdb_from_text(candidate)
        if tmdb_id:
            return tmdb_id
    return None


def _tmdb_from_text(text):
    """Read a TMDB id out of an id in the tmdb: form."""
    if not isinstance(text, str):
        return None
    match = re.match(r"^tmdb:(\d+)", text)
    if match:
        return match.group(1)
    return None


def _watched_at(payload):
    """Return the time of an event, to the minute."""
    at = payload.get("at")
    if at:
        return datetime.fromtimestamp(int(at), tz=UTC).replace(second=0, microsecond=0)
    return timezone.now().replace(second=0, microsecond=0)


def _episode_targets(payload, item_id):
    """Return every (season, episode) an event covers."""
    videos = payload.get("videos")
    if isinstance(videos, list) and videos:
        targets = []
        for video in videos:
            if not isinstance(video, dict):
                continue
            numbers = _episode_numbers(video, video.get("videoId"))
            if numbers:
                targets.append(numbers)
        return targets

    numbers = _episode_numbers(payload, payload.get("videoId") or item_id)
    return [numbers] if numbers else []


def _episode_numbers(source, video_id):
    """Return the season and episode numbers of a single video."""
    season = source.get("season")
    episode = source.get("episode")
    if season is None or episode is None:
        match = re.search(r":(\d+):(\d+)$", str(video_id or ""))
        if not match:
            return None
        season, episode = int(match.group(1)), int(match.group(2))
    return int(season), int(episode)


def _handle_watched(user, media_type, item_id, payload, event):
    """Write or clear the watches of played, unplayed and stop events."""
    tmdb_id = _media_id(payload, item_id)
    if tmdb_id is None:
        logger.info("watch_state %s event without a TMDB id, ignored", event)
        return

    if media_type == "movie":
        if event == "unplayed":
            _remove_movie_watches(user, tmdb_id)
        else:
            _mark_movie_watched(user, tmdb_id, _watched_at(payload))
        return

    watched_at = _watched_at(payload)
    for season_number, episode_number in _episode_targets(payload, item_id):
        if event == "unplayed":
            _remove_episode_watch(user, tmdb_id, season_number, episode_number)
        else:
            _mark_episode_watched(
                user,
                tmdb_id,
                season_number,
                episode_number,
                watched_at,
            )


def _movie_item(tmdb_id):
    """Return the item of a film, creating it from TMDB when missing."""
    item = app.models.Item.objects.filter(
        media_id=tmdb_id,
        source=Sources.TMDB.value,
        media_type=MediaTypes.MOVIE.value,
    ).first()
    if item:
        return item

    try:
        metadata = app.providers.tmdb.movie(tmdb_id)
    except services.ProviderAPIError:
        return None

    item, _created = app.models.Item.objects.get_or_create(
        media_id=tmdb_id,
        source=Sources.TMDB.value,
        media_type=MediaTypes.MOVIE.value,
        defaults={"title": metadata["title"], "image": metadata["image"]},
    )
    return item


def _mark_movie_watched(user, tmdb_id, watched_at):
    """Record a watch of a film."""
    item = _movie_item(tmdb_id)
    if item is None:
        return

    latest = (
        Movie.objects.filter(user=user, item=item, end_date__isnull=False)
        .order_by("-end_date")
        .first()
    )
    if latest and _is_duplicate(latest.end_date, watched_at):
        return

    planned = Movie.objects.filter(
        user=user,
        item=item,
        status=Status.PLANNING.value,
    ).first()
    if planned:
        planned.status = Status.COMPLETED.value
        planned.progress = 1
        planned.end_date = watched_at
        planned.save()
        return

    Movie.objects.create(
        item=item,
        user=user,
        status=Status.COMPLETED.value,
        progress=1,
        end_date=watched_at,
    )


def _remove_movie_watches(user, tmdb_id):
    """Clear the watches of a film, as an unplayed event asks."""
    watch = (
        Movie.objects.filter(
            user=user,
            item__media_id=tmdb_id,
            item__source=Sources.TMDB.value,
            status=Status.COMPLETED.value,
        )
        .order_by("-end_date", "-created_at")
        .first()
    )
    if watch:
        watch.delete()


def _tv_and_season(user, tmdb_id, season_number):
    """Return the season of a show, creating what is missing from TMDB."""
    tv_item = app.models.Item.objects.filter(
        media_id=tmdb_id,
        source=Sources.TMDB.value,
        media_type=MediaTypes.TV.value,
    ).first()

    tv_obj = None
    if tv_item:
        tv_obj = TV.objects.filter(user=user, item=tv_item).first()

    if tv_obj is None:
        try:
            metadata = services.get_media_metadata(
                MediaTypes.TV.value,
                tmdb_id,
                Sources.TMDB.value,
            )
        except services.ProviderAPIError:
            return None

        tv_item, _created = app.models.Item.objects.get_or_create(
            media_id=tmdb_id,
            source=Sources.TMDB.value,
            media_type=MediaTypes.TV.value,
            defaults={"title": metadata["title"], "image": metadata["image"]},
        )
        tv_obj, created = TV.objects.get_or_create(
            item=tv_item,
            user=user,
            defaults={"status": Status.IN_PROGRESS.value},
        )
        if not created and tv_obj.status != Status.IN_PROGRESS.value:
            tv_obj.status = Status.IN_PROGRESS.value
            tv_obj.save()

    try:
        tv_metadata = services.get_media_metadata(
            "tv_with_seasons",
            tmdb_id,
            Sources.TMDB.value,
            [season_number],
        )
    except services.ProviderAPIError:
        return None
    season_metadata = tv_metadata.get(f"season/{season_number}")
    if season_metadata is None:
        return None

    season_item, _created = app.models.Item.objects.get_or_create(
        media_id=tmdb_id,
        source=Sources.TMDB.value,
        media_type=MediaTypes.SEASON.value,
        season_number=season_number,
        defaults={
            "title": tv_metadata["title"],
            "image": season_metadata["image"],
        },
    )
    season_obj, created = Season.objects.get_or_create(
        item=season_item,
        user=user,
        related_tv=tv_obj,
        defaults={"status": Status.IN_PROGRESS.value},
    )
    if not created and season_obj.status != Status.IN_PROGRESS.value:
        season_obj.status = Status.IN_PROGRESS.value
        season_obj.save()

    return season_obj, season_metadata


def _mark_episode_watched(user, tmdb_id, season_number, episode_number, watched_at):
    """Record a watch of an episode."""
    found = _tv_and_season(user, tmdb_id, season_number)
    if found is None:
        return
    season_obj, season_metadata = found

    episode_item = season_obj.get_episode_item(episode_number, season_metadata)
    if episode_item is None:
        return

    latest = (
        Episode.objects.filter(item=episode_item, related_season=season_obj)
        .order_by("-end_date")
        .first()
    )
    if latest and _is_duplicate(latest.end_date, watched_at):
        return

    Episode.objects.create(
        item=episode_item,
        related_season=season_obj,
        end_date=watched_at,
    )


def _remove_episode_watch(user, tmdb_id, season_number, episode_number):
    """Clear the latest watch of an episode, as an unplayed event asks."""
    episode = (
        Episode.objects.filter(
            related_season__related_tv__user=user,
            item__media_id=tmdb_id,
            item__source=Sources.TMDB.value,
            item__media_type=MediaTypes.EPISODE.value,
            item__season_number=season_number,
            item__episode_number=episode_number,
        )
        .order_by("-end_date", "-created_at")
        .first()
    )
    if episode:
        episode.delete()


def _is_duplicate(existing, watched_at):
    """Return whether a watch repeats the one already recorded."""
    if existing is None:
        return False
    return abs((watched_at - existing).total_seconds()) < DUPLICATE_WINDOW


def _handle_dropped(user, media_type, item_id, payload, event):
    """Drop a show or pick it up again."""
    tmdb_id = _media_id(payload, item_id)
    if tmdb_id is None or media_type != "series":
        return

    tv_obj = TV.objects.filter(
        user=user,
        item__media_id=tmdb_id,
        item__source=Sources.TMDB.value,
    ).first()

    if event == "dropped":
        if tv_obj is None or tv_obj.status == Status.DROPPED.value:
            return
        tv_obj.status = Status.DROPPED.value
        tv_obj.save()
        in_progress = Season.objects.filter(
            user=user,
            related_tv=tv_obj,
            status=Status.IN_PROGRESS.value,
        )
        for season in in_progress:
            season.status = Status.DROPPED.value
            season.save()
        return

    if tv_obj is None or tv_obj.status != Status.DROPPED.value:
        return
    tv_obj.status = Status.IN_PROGRESS.value
    tv_obj.save()


def _handle_watchlisted(user, media_type, item_id, payload, event):
    """Put a film or show on the planned list, or take it off."""
    tmdb_id = _media_id(payload, item_id)
    if tmdb_id is None:
        return

    if event == "unwatchlisted":
        for model in (Movie, TV):
            model.objects.filter(
                user=user,
                item__media_id=tmdb_id,
                item__source=Sources.TMDB.value,
                status=Status.PLANNING.value,
            ).delete()
        return

    _plan_media(user, tmdb_id, Movie if media_type == "movie" else TV)


def _plan_media(user, tmdb_id, model):
    """Create or move the media of a film or show to planned."""
    if model is Movie:
        media_type = MediaTypes.MOVIE.value
        item = _movie_item(tmdb_id)
    else:
        media_type = MediaTypes.TV.value
        item = app.models.Item.objects.filter(
            media_id=tmdb_id,
            source=Sources.TMDB.value,
            media_type=media_type,
        ).first()
        if item is None:
            try:
                metadata = services.get_media_metadata(
                    media_type,
                    tmdb_id,
                    Sources.TMDB.value,
                )
            except services.ProviderAPIError:
                return
            item, _created = app.models.Item.objects.get_or_create(
                media_id=tmdb_id,
                source=Sources.TMDB.value,
                media_type=media_type,
                defaults={"title": metadata["title"], "image": metadata["image"]},
            )

    if item is None:
        return

    current = model.objects.filter(user=user, item=item).order_by("-created_at").first()
    if current is None:
        model.objects.create(item=item, user=user, status=Status.PLANNING.value)
        return

    if current.status != Status.PLANNING.value:
        current.status = Status.PLANNING.value
        current.save()


def _handle_rated(user, media_type, item_id, payload, event):
    """Rate or unrate a film, show or season."""
    tmdb_id = _media_id(payload, item_id)
    if tmdb_id is None:
        return

    score = _score(payload.get("rating")) if event == "rated" else None
    if event == "rated" and score is None:
        return

    scope = payload.get("scope") or media_type

    if scope == "movie":
        target = (
            Movie.objects.filter(
                user=user,
                item__media_id=tmdb_id,
                item__source=Sources.TMDB.value,
            )
            .order_by("-created_at")
            .first()
        )
    elif scope == "series":
        target = (
            TV.objects.filter(
                user=user,
                item__media_id=tmdb_id,
                item__source=Sources.TMDB.value,
            )
            .order_by("-created_at")
            .first()
        )
    elif scope == "season":
        season_number = payload.get("season")
        if season_number is None:
            return
        target = (
            Season.objects.filter(
                user=user,
                item__media_id=tmdb_id,
                item__source=Sources.TMDB.value,
                item__season_number=season_number,
            )
            .order_by("-created_at")
            .first()
        )
    else:
        # Yamtrack keeps no rating of an episode
        return

    if target is None:
        return

    target.score = score
    target.save()


def _score(rating):
    """Return a 0 to 10 rating as the score Yamtrack keeps."""
    if rating is None:
        return None
    try:
        value = float(rating)
    except (TypeError, ValueError):
        return None
    if value < MIN_RATING or value > MAX_RATING:
        return None
    return Decimal(str(round(value, 2)))

import logging
from collections import defaultdict
from datetime import datetime, time, timedelta
from pathlib import Path
from urllib.parse import urlencode

from django import forms
from django.apps import apps
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_not_required
from django.core.paginator import Paginator
from django.db.models import Prefetch, prefetch_related_objects
from django.http import Http404, HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from app import config, details, helpers, history_processor, sync, tracking
from app import home as home_helpers
from app import statistics as stats
from app.forms import EpisodeForm, get_form_class
from app.models import (
    TV,
    BasicMedia,
    Episode,
    MediaTypes,
    Season,
    Sources,
    Status,
    UserMessage,
)
from app.providers import manual, services, tmdb
from app.templatetags import app_tags
from events.models import Event
from users.models import (
    DateFormatChoices,
    HomeSortChoices,
    MediaSortChoices,
    MediaStatusChoices,
    User,
)

logger = logging.getLogger(__name__)


@require_GET
def home(request):
    """Home page with media items in progress and planning."""
    sort_by = request.user.update_preference("home_sort", request.GET.get("sort"))
    media_type_to_load = request.GET.get("load_media_type")
    section_to_load = request.GET.get("load_status", Status.IN_PROGRESS.value)
    hide_unreleased_param = request.GET.get("hide_unreleased")
    hide_unreleased = request.user.update_preference(
        "home_hide_unreleased",
        None if hide_unreleased_param is None else hide_unreleased_param == "true",
    )
    items_limit = 14

    # If this is an HTMX request to load more items for a specific media type
    if request.headers.get("HX-Request") and media_type_to_load:
        list_by_type = home_helpers.get_home_media_types(
            request,
            sort_by,
            section_to_load,
            items_limit,
            media_type_to_load,
            hide_unreleased=hide_unreleased,
        )
        return render(
            request,
            "app/components/home_grid.html",
            {
                "media_list": list_by_type.get(
                    media_type_to_load,
                    {"items": [], "total": 0},
                ),
                "home_status": section_to_load,
            },
        )

    home_sections = [
        home_helpers.build_home_section(
            section_key,
            home_helpers.get_home_media_types(
                request,
                sort_by,
                section_key,
                items_limit,
                hide_unreleased=hide_unreleased,
            ),
        )
        for section_key in (Status.IN_PROGRESS.value, Status.PLANNING.value)
    ]

    context = {
        "home_sections": home_sections,
        "current_sort": sort_by,
        "current_sort_label": dict(HomeSortChoices.choices).get(sort_by, sort_by),
        "sort_choices": HomeSortChoices.choices,
        "hide_unreleased": hide_unreleased,
        "items_limit": items_limit,
    }
    return render(request, "app/home.html", context)


@require_POST
def progress_edit(request, media_type, instance_id):
    """Increase or decrease the progress of a media item from home page."""
    operation = request.POST["operation"]
    hide_unreleased = request.user.home_hide_unreleased
    home_status = request.POST.get("home_status")

    media = helpers.get_owned_media_or_404(
        request, media_type, instance_id, prefetch=True
    )

    # A show has no progress of its own, its season does
    if media_type == MediaTypes.TV.value:
        season = media.active_season
        if season is None:
            return HttpResponse(status=400)
        media = season
        media_type = MediaTypes.SEASON.value

    if operation == "increase":
        media.increase_progress()
    elif operation == "decrease":
        media.decrease_progress()

    if media_type == MediaTypes.SEASON.value:
        # clear prefetch cache to get the updated episodes
        media.refresh_from_db()
        prefetch_related_objects(
            [media],
            Prefetch(
                "episodes",
                queryset=Episode.objects.select_related("item"),
            ),
            Prefetch(
                "item__event_set",
                queryset=Event.objects.all(),
                to_attr="prefetched_events",
            ),
        )

    if hide_unreleased and home_status == Status.IN_PROGRESS.value:
        if media_type == MediaTypes.SEASON.value:
            BasicMedia.objects.annotate_max_progress([media], media_type)
        BasicMedia.objects._annotate_next_event([media])

        if not home_helpers.is_active_in_progress_media(media):
            response = HttpResponse()
            response["HX-Retarget"] = f"#home-media-{media.item.media_type}-{media.id}"
            response["HX-Reswap"] = "delete"
            return response

    context = {
        "media": media,
        "home_status": home_status,
    }
    return render(
        request,
        "app/components/progress_changer.html",
        context,
    )


def _media_list_sort_choices(media_type, sort_filter):
    """Return the sort choices of a media list and a sort it accepts."""
    if media_type != MediaTypes.MOVIE.value:
        return MediaSortChoices.choices, sort_filter

    # A film is watched on one day, so it sorts by its watch date
    choices = [
        (MediaSortChoices.SCORE.value, _("Rating")),
        (MediaSortChoices.TITLE.value, _("Title")),
        (MediaSortChoices.PROGRESS.value, _("Progress")),
        (MediaSortChoices.END_DATE.value, _("Watch Date")),
    ]
    if sort_filter == MediaSortChoices.START_DATE.value:
        sort_filter = MediaSortChoices.SCORE.value
    return choices, sort_filter


@login_not_required
@require_GET
def media_list_entry(request, username, media_type):
    """Lead the old season page to the shows, which hold their seasons."""
    if media_type == MediaTypes.SEASON.value:
        return redirect(
            "medialist",
            username=username,
            media_type=MediaTypes.TV.value,
        )
    return media_list(request, username, media_type)


@login_not_required
@require_GET
def media_list(request, username, media_type):
    """Return the media list page."""
    target_user = get_object_or_404(User, username=username)

    # if user is looking at own page then update preferences
    if request.user == target_user:
        layout = target_user.update_preference(
            f"{media_type}_layout",
            request.GET.get("layout"),
        )
        sort_filter = target_user.update_preference(
            f"{media_type}_sort",
            request.GET.get("sort"),
        )
        status_filter = target_user.update_preference(
            f"{media_type}_status",
            request.GET.get("status"),
        )
        order = target_user.update_preference(
            "sort_order",
            request.GET.get("order"),
        )
    else:
        # privacy check then media type check
        if target_user.profile_private:
            msg = "User not found"
            raise Http404(msg)

        enabled_media_types = target_user.get_enabled_media_types()
        if not enabled_media_types:
            msg = "User doesn't have any media types enabled"
            raise Http404(msg)

        if media_type not in enabled_media_types:
            return redirect(
                "medialist",
                username=target_user.username,
                media_type=enabled_media_types[0],
            )

        layout = target_user.get_valid_preference(
            f"{media_type}_layout",
            request.GET.get("layout"),
        )
        sort_filter = target_user.get_valid_preference(
            f"{media_type}_sort",
            request.GET.get("sort"),
        )
        status_filter = target_user.get_valid_preference(
            f"{media_type}_status",
            request.GET.get("status"),
        )
        order = target_user.get_valid_preference(
            "sort_order",
            request.GET.get("order"),
        )

    search_query = request.GET.get("search", "")
    page = request.GET.get("page", 1)

    # Prepare status filter for database query
    if not status_filter:
        status_filter = MediaStatusChoices.ALL

    sort_choices, sort_filter = _media_list_sort_choices(media_type, sort_filter)

    # Get media list with filters applied
    media_queryset = BasicMedia.objects.get_media_list(
        user=target_user,
        media_type=media_type,
        status_filter=status_filter,
        sort_filter=sort_filter,
        search=search_query,
        order=order,
    )

    # Paginate results
    items_per_page = 32
    paginator = Paginator(media_queryset, items_per_page)
    media_page = paginator.get_page(page)

    BasicMedia.objects.annotate_media_list(media_page.object_list, media_type)
    context = {
        "media_type": media_type,
        "media_type_plural": app_tags.media_type_readable_plural(media_type).lower(),
        "media_list": media_page,
        "current_layout": layout,
        "layout_class": ".media-grid" if layout == "grid" else "tbody",
        "current_sort": sort_filter,
        "current_status": status_filter,
        "current_order": order,
        "sort_choices": sort_choices,
        "status_choices": MediaStatusChoices.choices,
        "target_user": target_user,
    }

    # Handle HTMX requests for partial updates. Soft-navigation requests (e.g.
    # after saving from an edit modal) need the full page for the body swap.
    if request.headers.get("HX-Request") and not request.headers.get(
        "X-Soft-Navigation"
    ):
        # Filtering from empty list
        if request.headers.get("HX-Target") == "empty_list":
            # If still empty, keep user in the same page
            if not media_page.object_list:
                return HttpResponse(status=204)
            response = HttpResponse()
            response["HX-Redirect"] = reverse(
                "medialist", args=[target_user.username, media_type]
            )
            return response
        if layout == "grid":
            template_name = "app/components/media_grid_items.html"
        else:
            template_name = "app/components/media_table_items.html"
    else:
        template_name = "app/media_list.html"

    return render(request, template_name, context)


@require_GET
def media_search(request):
    """Return the media search page."""
    media_type = request.user.update_preference(
        "last_search_type",
        request.GET["media_type"],
    )
    query = request.GET["q"]
    page = int(request.GET.get("page", 1))
    layout = request.GET.get("layout", "grid")

    # only receives source when searching with secondary source
    source = request.GET.get(
        "source",
        config.get_default_source_name(media_type).value,
    )

    data = services.search(
        media_type,
        query,
        page,
        source,
        show_adult_titles=request.user.show_adult_titles,
    )

    # Enrich search results with user tracking data
    if data.get("results"):
        data["results"] = helpers.enrich_items_with_user_data(
            request, data["results"], "search"
        )

    context = {
        "data": data,
        "source": source,
        "media_type": media_type,
        "layout": layout,
    }

    return render(request, "app/search.html", context)


@require_GET
def media_details(request, source, media_type, media_id, title):  # noqa: ARG001 title for URL
    """Return the details page for a media item."""
    media_metadata = services.get_media_metadata(media_type, media_id, source)
    user_medias = details.get_user_medias(
        request.user,
        media_metadata,
        media_type,
        media_id,
        source,
    )
    current_instance = user_medias[0] if user_medias else None

    # A show completed before its seasons existed still gets them filled in
    if (
        media_type == MediaTypes.TV.value
        and current_instance is not None
        and current_instance.status == Status.COMPLETED.value
        and not current_instance.seasons.exists()
    ):
        try:
            current_instance._completed()
        except Exception:  # noqa: BLE001
            logger.warning("Could not fill in the seasons of %s", current_instance)
        else:
            current_instance.refresh_from_db()

    # Enrich related items with user tracking data
    if media_metadata.get("related"):
        for section_name, related_items in media_metadata["related"].items():
            if related_items:
                media_metadata["related"][section_name] = (
                    helpers.enrich_items_with_user_data(
                        request, related_items, section_name
                    )
                )

    if media_type in ["tv", "movie"]:
        watch_providers = tmdb.filter_providers(
            media_metadata.get("providers"), request.user.watch_provider_region
        )
    else:
        watch_providers = None

    context = {
        "media": media_metadata,
        "media_type": media_type,
        "user_medias": user_medias,
        "current_instance": current_instance,
        "watch_providers": watch_providers,
        "watch_provider_region": request.user.watch_provider_region,
    }
    return render(request, "app/media_details.html", context)


@require_GET
def season_details(request, source, media_id, title, season_number):  # noqa: ARG001 For URL
    """Return the details page for a season."""
    tv_with_seasons_metadata = services.get_media_metadata(
        "tv_with_seasons",
        media_id,
        source,
        [season_number],
    )
    season_metadata = tv_with_seasons_metadata[f"season/{season_number}"]

    user_medias = details.get_user_medias(
        request.user,
        season_metadata,
        MediaTypes.SEASON.value,
        media_id,
        source,
        season_number=season_number,
    )
    current_instance = user_medias[0] if user_medias else None

    tracked_episodes = details.get_tracked_episodes(
        request.user,
        media_id,
        source,
        season_number,
    )
    if source == Sources.MANUAL.value:
        season_metadata["episodes"] = manual.process_episodes(
            season_metadata,
            tracked_episodes,
        )
    else:
        season_metadata["episodes"] = tmdb.process_episodes(
            season_metadata,
            tracked_episodes,
        )

    # Enrich related items with user tracking data
    if season_metadata.get("related"):
        for section_name, related_items in season_metadata["related"].items():
            if related_items:
                season_metadata["related"][section_name] = (
                    helpers.enrich_items_with_user_data(
                        request,
                        related_items,
                        section_name,
                    )
                )

    context = {
        "media": season_metadata,
        "tv": tv_with_seasons_metadata,
        "media_type": MediaTypes.SEASON.value,
        "user_medias": user_medias,
        "current_instance": current_instance,
        "watch_providers": tmdb.filter_providers(
            season_metadata.get("providers"), request.user.watch_provider_region
        ),
        "watch_provider_region": request.user.watch_provider_region,
    }
    return render(request, "app/media_details.html", context)


@require_POST
def update_media_score(request, media_type, instance_id):
    """Update the user's score for a media item."""
    media = helpers.get_owned_media_or_404(request, media_type, instance_id)

    score = float(request.POST.get("score"))
    media.score = score
    media.save()
    logger.info(
        "%s score updated to %s",
        media,
        score,
    )

    return JsonResponse(
        {
            "success": True,
            "score": score,
        },
    )


@require_POST
def sync_metadata(request, source, media_type, media_id, season_number=None):
    """Refresh the metadata for a media item."""
    try:
        item = sync.sync_metadata(media_type, media_id, source, season_number)
    except sync.ManualSyncError:
        msg = _("Manual items cannot be synced.")
        messages.error(request, msg)
        return HttpResponse(
            msg,
            status=400,
            headers={"HX-Redirect": request.POST.get("next", "/")},
        )
    except sync.RecentlySyncedError:
        msg = _("The data was recently synced, please wait a few seconds.")
        messages.error(request, msg)
        logger.warning(msg)
    else:
        title = item.title
        if season_number:
            title += f" - Season {season_number}"
        msg = _("%(title)s was synced to %(source)s successfully.") % (
            {"title": title, "source": Sources(source).label}
        )
        messages.success(request, msg)

    if request.headers.get("HX-Request"):
        return HttpResponse(
            status=204,
            headers={
                "HX-Redirect": request.POST["next"],
            },
        )
    return helpers.redirect_back(request)


@require_GET
def track_modal(
    request,
    source,
    media_type,
    media_id,
    season_number=None,
):
    """Return the tracking form for a media item."""
    instance_id = request.GET.get("instance_id")
    if instance_id:
        media = BasicMedia.objects.get_media(
            request.user,
            media_type,
            instance_id,
        )
    elif request.GET.get("is_create"):
        media = None
    else:
        # no specific instance, try to find the first one
        user_medias = BasicMedia.objects.filter_media(
            request.user,
            media_id,
            media_type,
            source,
            season_number=season_number,
        )
        media = user_medias.first()
        if media:
            instance_id = media.id

    initial_data = {
        "media_id": media_id,
        "source": source,
        "media_type": media_type,
        "season_number": season_number,
        "instance_id": instance_id,
    }

    if media:
        title = media.item
        if media_type == MediaTypes.GAME.value:
            initial_data["progress"] = helpers.minutes_to_hhmm(media.progress)
    else:
        title = services.get_media_metadata(
            media_type,
            media_id,
            source,
            [season_number],
        )["title"]
        if media_type == MediaTypes.SEASON.value:
            title += f" S{season_number}"

    form = get_form_class(media_type)(instance=media, initial=initial_data)
    # The tracking modal keeps no date inputs, the history box edits the dates
    form.fields.pop("start_date", None)
    form.fields.pop("end_date", None)

    return render(
        request,
        "app/components/fill_track.html",
        {
            "title": title,
            "form": form,
            "media": media,
            "return_url": request.GET["return_url"],
        },
    )


@require_POST
def media_save(request):
    """Save or update media data to the database."""
    media_id = request.POST["media_id"]
    source = request.POST["source"]
    media_type = request.POST["media_type"]
    season_number = request.POST.get("season_number")
    instance_id = request.POST.get("instance_id")

    if not instance_id:
        post = request.POST.copy()
        # The modal carries no date inputs, a finished watch is dated today
        if post.get("status") == Status.COMPLETED.value and not post.get(
            "end_date",
        ):
            post["end_date"] = timezone.localtime().strftime(
                "%Y-%m-%dT%H:%M" if settings.TRACK_TIME else "%Y-%m-%d",
            )
        try:
            tracking.track_media(
                request.user,
                media_type,
                media_id,
                source,
                post,
                season_number,
            )
        except tracking.InvalidFormError as error:
            logger.warning(error.form.errors.as_json())
            helpers.form_error_messages(error.form, request)
        except tracking.AlreadyTrackedError as error:
            messages.error(
                request,
                _("%(item)s is already tracked.") % {"item": error.item},
            )
        return helpers.redirect_back(request)

    instance = helpers.get_owned_media_or_404(request, media_type, instance_id)
    form = get_form_class(media_type)(request.POST, instance=instance)
    if form.is_valid():
        # The modal posts no dates, so the stored ones stay as they are
        for field in ("start_date", "end_date"):
            if field not in request.POST:
                setattr(form.instance, field, getattr(instance, field))
        if (
            form.instance.status == Status.COMPLETED.value
            and form.instance.end_date is None
        ):
            form.instance.end_date = timezone.localtime().replace(
                second=0,
                microsecond=0,
            )
        form.save()
        logger.info("%s saved successfully.", form.instance)
    else:
        logger.error(form.errors.as_json())
        helpers.form_error_messages(form, request)

    return helpers.redirect_back(request)


def _released_episodes(season):
    """Return the released episodes of a season from its metadata."""
    metadata = services.get_media_metadata(
        MediaTypes.SEASON.value,
        season.item.media_id,
        season.item.source,
        [season.item.season_number],
    )
    return [
        episode
        for episode in metadata.get("episodes", [])
        if helpers.is_released_date(episode.get("air_date"))
    ]


def _watch_season_to(season, episodes, target, now):
    """Watch or unwatch the episodes of a season to reach the target."""
    target = min(target, len(episodes))
    for episode in episodes:
        number = episode["episode_number"]
        if number > target:
            break
        if number > season.progress:
            season.watch(number, now)
    while season.progress > target:
        season.unwatch(season.progress)


def _set_season_progress(season, target):
    """Watch or unwatch the episodes of a season to reach the asked progress."""
    episodes = _released_episodes(season)
    _watch_season_to(
        season,
        episodes,
        max(0, target),
        timezone.now().replace(second=0, microsecond=0),
    )


def _set_tv_progress(tv, target):
    """Watch or unwatch the episodes of a show to reach the asked progress."""
    remaining = max(0, target)
    now = timezone.now().replace(second=0, microsecond=0)
    seasons = (
        tv.seasons.select_related("item")
        .filter(item__season_number__gt=0)
        .order_by("item__season_number")
    )
    for season in seasons:
        episodes = _released_episodes(season)
        take = min(len(episodes), remaining)
        remaining -= take
        _watch_season_to(season, episodes, take, now)


def _clean_progress(media_type, raw):
    """Parse the progress from the box, the game one is written as hh:mm."""
    field = get_form_class(media_type).base_fields.get("progress")
    if field is None:
        # A show has no progress of its own, its box posts the total number
        try:
            return int(raw)
        except ValueError:
            return None
    try:
        return field.clean(raw)
    except (forms.ValidationError, ValueError):
        return None


def _parse_date_field(raw):
    """Parse the date of the history box into an aware datetime."""
    parsed = parse_datetime(raw) if "T" in raw else parse_date(raw)
    if parsed is not None and not isinstance(parsed, datetime):
        parsed = datetime.combine(parsed, time.min)
    if parsed is not None and timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed)
    return parsed


def _season_air_dates(seasons):
    """Return the air date of every episode of the given seasons."""
    air_dates = {}
    for season in seasons:
        metadata = services.get_media_metadata(
            MediaTypes.SEASON.value,
            season.item.media_id,
            season.item.source,
            [season.item.season_number],
        )
        for episode in metadata.get("episodes", []):
            raw = episode.get("air_date")
            air_dates[(season.id, episode["episode_number"])] = (
                parse_date(raw) if raw else None
            )
    return air_dates


def _spread_episode_dates(media, media_type, start_date, end_date):
    """Spread the watched episodes over the dates set by hand on a show."""
    if start_date is None or end_date is None or end_date < start_date:
        return
    episodes = Episode.objects.filter(
        end_date__isnull=False,
    ).select_related("related_season__item", "item")
    if media_type == MediaTypes.TV.value:
        episodes = episodes.filter(related_season__related_tv=media)
        media.seasons.update(manual_start_date=None, manual_end_date=None)
    else:
        episodes = episodes.filter(related_season=media)

    episodes = list(episodes)
    if not episodes:
        return

    air_dates = _season_air_dates({episode.related_season for episode in episodes})
    groups = defaultdict(list)
    for episode in episodes:
        key = (
            episode.related_season.item.season_number,
            episode.item.episode_number,
        )
        groups[key].append(episode)

    keys = sorted(groups)
    total = len(keys)
    start_day = timezone.localtime(start_date).date()
    end_day = timezone.localtime(end_date).date()
    clock = timezone.localtime(start_date).timetz().replace(tzinfo=None)
    days = (end_day - start_day).days
    for index, key in enumerate(keys):
        if total == 1:
            day = end_day
        else:
            day = start_day + timedelta(days=round(days * index / (total - 1)))
        when = timezone.make_aware(datetime.combine(day, clock))
        air = air_dates.get((groups[key][0].related_season_id, key[1]))
        if air is not None:
            air_dt = timezone.make_aware(datetime.combine(air, time.min))
            when = max(when, air_dt)
        when = min(when, end_date)
        for episode in groups[key]:
            if episode.end_date != when:
                episode.end_date = when
                episode.save(update_fields=["end_date"])


def _apply_progress(media, media_type, raw):
    """Apply the progress posted from the history box."""
    if raw is None or media_type == MediaTypes.MOVIE.value:
        return
    target = _clean_progress(media_type, raw)
    if target is None:
        return
    if media_type == MediaTypes.TV.value:
        _set_tv_progress(media, target)
    elif media_type == MediaTypes.SEASON.value:
        _set_season_progress(media, target)
    else:
        media.progress = max(0, target)
        media.save()


@require_POST
def update_media_dates(request):
    """Update the dates and the progress of a media entry."""
    media_type = request.POST["media_type"]
    instance_id = request.POST["instance_id"]
    media = helpers.get_owned_media_or_404(request, media_type, instance_id)

    is_show = media_type in (MediaTypes.TV.value, MediaTypes.SEASON.value)
    is_movie = media_type == MediaTypes.MOVIE.value
    start_posted = "start_date" in request.POST
    start_date = _parse_date_field(request.POST.get("start_date", ""))
    if is_movie and not start_posted:
        # A film is watched on one day, its start date is no longer asked for
        start_date = media.start_date
    end_date = _parse_date_field(request.POST.get("end_date", ""))
    previous_start = media.start_date
    previous_end = media.end_date
    invalid_order = (
        start_posted and bool(start_date and end_date) and start_date > end_date
    )
    if invalid_order:
        messages.error(request, _("End date cannot be before start date."))
    else:
        if is_show:
            # The dates shown when nothing was set by hand come from episodes;
            # posting them back unchanged keeps them episode-derived
            start_date = _keep_manual_if_unchanged(
                media.manual_start_date,
                media.start_date,
                start_date,
            )
            end_date = _keep_manual_if_unchanged(
                media.manual_end_date,
                media.end_date,
                end_date,
            )
            media.manual_start_date = start_date
            media.manual_end_date = end_date
        else:
            media.start_date = start_date
            media.end_date = end_date
        media.save()
        _apply_progress(media, media_type, request.POST.get("progress"))
        dates_changed = (
            _to_minute(media.start_date),
            _to_minute(media.end_date),
        ) != (_to_minute(previous_start), _to_minute(previous_end))
        if (
            is_show
            and dates_changed
            and (media.manual_start_date or media.manual_end_date)
            and media.start_date
            and media.end_date
        ):
            _spread_episode_dates(media, media_type, media.start_date, media.end_date)
        logger.info("Dates of %s updated successfully.", media)

    return helpers.redirect_back(request)


def _to_minute(value):
    """Drop the seconds of a datetime, the inputs work in minutes."""
    return value.replace(second=0, microsecond=0) if value else value


def _keep_manual_if_unchanged(manual, shown, posted):
    """Keep no manual date when the posted date is the shown computed one."""
    if (
        manual is None
        and shown is not None
        and posted is not None
        and _to_minute(posted) == _to_minute(shown)
    ):
        return None
    return posted


@require_POST
def media_delete(request):
    """Delete media data from the database."""
    instance_id = request.POST["instance_id"]
    media_type = request.POST["media_type"]
    media = helpers.get_owned_media_or_404(request, media_type, instance_id)
    media.delete()
    logger.info("%s deleted successfully.", media)

    return helpers.redirect_back(request)


@require_POST
def mark_user_messages_shown(request):
    """Mark all unseen persistent messages for the user as shown."""
    message_ids = [
        int(message_id)
        for message_id in request.POST.getlist("message_ids")
        if message_id.isdigit()
    ]
    if not message_ids:
        return HttpResponse(status=204)

    UserMessage.objects.filter(
        id__in=message_ids,
        user=request.user,
        shown_at__isnull=True,
    ).update(shown_at=timezone.now())
    return HttpResponse(status=204)


@require_POST
def episode_save(request):
    """Handle the creation, deletion, and updating of episodes for a season."""
    media_id = request.POST["media_id"]
    season_number = int(request.POST["season_number"])
    episode_number = int(request.POST["episode_number"])
    source = request.POST["source"]

    form = EpisodeForm(request.POST)
    if not form.is_valid():
        logger.error("Form validation failed: %s", form.errors)
        return HttpResponseBadRequest(_("Invalid form data"))

    tracking.watch_episode(
        request.user,
        media_id,
        source,
        season_number,
        episode_number,
        end_date=form.cleaned_data["end_date"],
        notes=form.cleaned_data["notes"],
    )

    return helpers.redirect_back(request)


@require_http_methods(["GET", "POST"])
def create_entry(request):
    """Return the form for manually adding media items."""
    if request.method == "GET":
        media_types = MediaTypes.values
        return render(request, "app/create_entry.html", {"media_types": media_types})

    try:
        media = tracking.track_manual_media(request.user, request.POST)
    except tracking.InvalidFormError as error:
        logger.warning(error.form.errors.as_json())
        helpers.form_error_messages(error.form, request)
    except tracking.DuplicateItemError as error:
        media_name = error.item.title
        if error.item.season_number:
            media_name += " - " + _("Season %(season_number)s") % {
                "season_number": error.item.season_number
            }
        if error.item.episode_number:
            media_name += " - " + _("Episode %(episode_number)s") % {
                "episode_number": error.item.episode_number
            }
        logger.warning("%s already exists in the database.", media_name)
        messages.error(
            request,
            _("%(media_name)s already exists in the database.")
            % {"media_name": media_name},
        )
    else:
        msg = _("%(item)s added successfully.") % {"item": media.item}
        messages.success(request, msg)
        logger.info(msg)

    return redirect("create_entry")


@require_GET
def search_parent_tv(request):
    """Return the search results for parent TV shows."""
    query = request.GET.get("q", "").strip()

    if len(query) <= 1:
        return render(request, "app/components/search_parent_tv.html")

    logger.debug(
        "%s - Searching for TV shows with query: %s",
        request.user.username,
        query,
    )

    parent_tvs = TV.objects.filter(
        user=request.user,
        item__source=Sources.MANUAL.value,
        item__media_type=MediaTypes.TV.value,
        item__title__icontains=query,
    )[:5]

    return render(
        request,
        "app/components/search_parent_tv.html",
        {"results": parent_tvs, "query": query},
    )


@require_GET
def search_parent_season(request):
    """Return the search results for parent seasons."""
    query = request.GET.get("q", "").strip()

    if len(query) <= 1:
        return render(request, "app/components/search_parent_tv.html")

    logger.debug(
        "%s - Searching for seasons with query: %s",
        request.user.username,
        query,
    )

    parent_seasons = Season.objects.filter(
        user=request.user,
        item__source=Sources.MANUAL.value,
        item__media_type=MediaTypes.SEASON.value,
        item__title__icontains=query,
    )[:5]

    return render(
        request,
        "app/components/search_parent_season.html",
        {"results": parent_seasons, "query": query},
    )


@require_GET
def history_modal(
    request,
    source,
    media_type,
    media_id,
    season_number=None,
    episode_number=None,
):
    """Return the history page for a media item."""
    user_medias = BasicMedia.objects.filter_media(
        request.user,
        media_id,
        media_type,
        source,
        season_number=season_number,
        episode_number=episode_number,
    )

    total_medias = user_medias.count()
    timeline_entries = []
    for index, media in enumerate(user_medias, start=1):
        if history := media.history.all():
            media_entry_number = total_medias - index + 1
            timeline_entries.extend(
                history_processor.process_history_entries(
                    history,
                    media_type,
                    media_entry_number,
                    request.user,
                ),
            )
    return render(
        request,
        "app/components/fill_history.html",
        {
            "media_type": media_type,
            "timeline": timeline_entries,
            "total_medias": total_medias,
            "return_url": request.GET.get("return_url", "/"),
        },
    )


@require_http_methods(["DELETE"])
def delete_history_record(request, media_type, history_id):
    """Delete a specific history record."""
    try:
        historical_model = apps.get_model(
            app_label="app",
            model_name=f"historical{media_type.lower()}",
        )

        record = historical_model.objects.get(
            history_id=history_id,
            history_user=request.user,
        )
        if record.history_type == "+":
            # The record that opened a watch takes the watch with it
            media_model = apps.get_model(
                app_label="app",
                model_name=media_type.lower(),
            )
            media_model.objects.filter(
                id=record.id,
                user=request.user,
            ).delete()
        else:
            record.delete()

        logger.info(
            "Deleted history record %s",
            str(history_id),
        )

        # Return empty 200 response - the element will be removed by HTMX
        return HttpResponse()

    except historical_model.DoesNotExist:
        logger.exception(
            "History record %s not found for user %s",
            str(history_id),
            str(request.user),
        )
        return HttpResponse(_("Record not found"), status=404)


@require_GET
def statistics(request):
    """Return the statistics page."""
    start_date, end_date = stats.parse_activity_date_range(request)

    # Get all user media data in a single operation
    user_media, media_count = stats.get_user_media(
        request.user,
        start_date,
        end_date,
    )

    # Calculate all statistics from the retrieved data
    media_type_distribution = stats.get_media_type_distribution(
        media_count,
    )
    score_distribution, top_rated = stats.get_score_distribution(user_media)
    status_distribution = stats.get_status_distribution(user_media)
    status_pie_chart_data = stats.get_status_pie_chart_data(
        status_distribution,
    )
    consumption_stats = stats.get_consumption_stats(user_media, media_count)

    total = media_count["total"]
    in_progress_count = stats.get_status_total(
        status_distribution,
        Status.IN_PROGRESS.value,
    )
    rated_percent = (
        round(score_distribution["total_scored"] / total * 100) if total else None
    )

    context = {
        "start_date": start_date,
        "end_date": end_date,
        "media_count": media_count,
        "media_type_distribution": media_type_distribution,
        "score_distribution": score_distribution,
        "top_rated": top_rated,
        "status_distribution": status_distribution,
        "status_pie_chart_data": status_pie_chart_data,
        "consumption_stats": consumption_stats,
        "in_progress_count": in_progress_count,
        "rated_percent": rated_percent,
        "date_format_values": DateFormatChoices.values,
    }

    return render(request, "app/statistics.html", context)


@require_GET
def journal(request):
    """Return the journal page: a global feed of the user's tracking activity."""
    start_date, end_date = stats.parse_activity_date_range(request)

    items_per_page = 20
    # Keyset pagination: the cursor points just past the previous page's last
    # row, so each request reads at most one page per media type regardless of
    # scroll depth (never re-scanning everything above the current page).
    cursor = history_processor.parse_journal_cursor(request)
    page_rows, has_next = history_processor.get_journal_page(
        request.user,
        start_date,
        end_date,
        limit=items_per_page,
        cursor=cursor,
    )
    entries = history_processor.build_journal_entries(page_rows, request.user)
    journal_days = history_processor.build_journal_days(entries, request.user)

    # Preserve the active date range when the feed paginates via HTMX.
    date_params = {
        key: request.GET[key]
        for key in ("start-date", "end-date")
        if key in request.GET
    }

    # Cursor for the next page: the last row rendered on this one.
    next_params = dict(date_params)
    if page_rows:
        last_date, last_type, last_id = page_rows[-1]
        next_params["cursor_date"] = last_date.isoformat()
        next_params["cursor_type"] = last_type
        next_params["cursor_id"] = last_id

    prev_day = request.GET.get("last_day", "")

    context = {
        "entries": entries,
        "journal_days": journal_days,
        # The previous page's last day, so a day split across pages isn't
        # relabelled; the last day on this page, forwarded to the next page.
        # Falls back to prev_day when this page rendered no days, so a day that
        # spans an all-filtered page isn't shown twice.
        "prev_day": prev_day,
        "last_day": journal_days[-1]["day_iso"] if journal_days else prev_day,
        "has_next": has_next,
        "next_query": urlencode(next_params),
        "filter_query": urlencode(date_params),
        "start_date": start_date,
        "end_date": end_date,
    }

    # The activity dashboard only appears on the full page, so skip its queries
    # on the HTMX partial requests that load additional feed pages. Soft
    # navigations (body swaps) still need the full page.
    if request.headers.get("HX-Request") and not request.headers.get(
        "X-Soft-Navigation"
    ):
        return render(request, "app/components/journal_items.html", context)

    context.update(
        {
            "activity_data": stats.get_activity_data(
                request.user,
                start_date,
                end_date,
            ),
            "activity_total": history_processor.get_journal_count(
                request.user,
                start_date,
                end_date,
            ),
            "date_format_values": DateFormatChoices.values,
        },
    )
    return render(request, "app/journal.html", context)


@require_GET
def service_worker():
    """Serve the service worker file."""
    sw_path = Path(settings.STATICFILES_DIRS[0]) / "js" / "serviceworker.js"
    with sw_path.open() as f:
        response = HttpResponse(f.read(), content_type="application/javascript")
        response["Service-Worker-Allowed"] = "/"
        return response

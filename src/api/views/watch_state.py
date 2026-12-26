"""Views of the AIOStreams tracker addon."""

import json
import logging

from django.contrib.auth.decorators import login_not_required
from django.http import HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from api import watch_state
from users.models import User

logger = logging.getLogger(__name__)


def _user(token):
    """Return the user of an addon URL, or None when the token is unknown."""
    return User.objects.filter(token=token).first()


def _unauthorized():
    """Return the answer of an unknown addon token."""
    return JsonResponse({"error": "Invalid token"}, status=401)


@login_not_required
@csrf_exempt
@require_GET
def manifest(request, token):  # noqa: ARG001
    """Serve the Stremio manifest of the addon."""
    if _user(token) is None:
        return _unauthorized()
    return JsonResponse(watch_state.manifest())


@login_not_required
@csrf_exempt
@require_GET
def pull(request, token):
    """Serve the watch_state pull answer: watched, watchlist and ratings."""
    user = _user(token)
    if user is None:
        return _unauthorized()

    since = request.GET.get("since")
    return JsonResponse(watch_state.pull(user, since))


@login_not_required
@csrf_exempt
@require_POST
def push(request, token, media_type, item_id):
    """Take one watch_state push event."""
    user = _user(token)
    if user is None:
        return _unauthorized()

    try:
        payload = json.loads(request.body or b"{}")
    except (TypeError, ValueError):
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    if not isinstance(payload, dict):
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    try:
        watch_state.push(user, media_type, item_id, payload)
    except watch_state.PushError as error:
        logger.warning("watch_state event %s failed: %s", payload.get("event"), error)
        return JsonResponse({"error": str(error)}, status=503)

    return HttpResponse(status=204)

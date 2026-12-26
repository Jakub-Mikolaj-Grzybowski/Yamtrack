# AIOStreams

Yamtrack is a tracker addon for [AIOStreams](https://aiostreams.org/): AIOStreams
reads your library from Yamtrack and reports back what you play, rate, favourite
and drop, using the `watch_state` resource of the AIOStreams addon protocol
(version 2).

## Addon URL

Your addon URL holds your Yamtrack API token:

```text
https://your_yamtrack_domain/api/v1/aiostreams/<your_token>/manifest.json
```

The token is the same one used by the API, it is shown on your account page.

## Adding it to AIOStreams

1. Open the AIOStreams configuration, **Addons → Installed → Add by URL**.
2. Paste the addon URL above.
3. Leave **Watch State** ticked in the addon's **Resources** option, otherwise
   AIOStreams neither reads nor reports anything.

## What is synced

**From Yamtrack to AIOStreams:**

- watched films and episodes, and the last watched episode per show so Next Up
  knows where you are,
- the planned films and shows as your watchlist,
- ratings of films, shows and seasons,
- the shows you dropped.

**From AIOStreams to Yamtrack:**

- `played`, `unplayed` and `stop` past the played threshold write or clear the
  watch of a film or an episode, one video at a time or a whole season and show
  at once,
- `watchlisted` and `unwatchlisted` put a film or show on your planned list and
  take it off again,
- `dropped` and `undropped` drop a show or pick it up again,
- `rated` and `unrated` set the score of a film, show or season, on the 0 to 10
  scale.

Yamtrack keeps no resume position, so `start`, `pause` and `dismissed` change
nothing, and it has no rating of an episode, so those ratings are skipped.
Films and shows that Yamtrack does not track yet are created from TMDB when an
event needs them.

## Ids

The addon publishes TMDB ids (`tmdb:1396` for a show, `tmdb:1396:1:2` for its
episode), and reads `ids.tmdb` of the events AIOStreams sends, so your meta
addon can key a title on any id it knows.

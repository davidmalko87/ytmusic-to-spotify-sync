"""
Last.fm API client for track metadata enrichment.
Author: David
Date: 2026-10-18
Version: see playlist_sync/__init__.py

Fetches play counts, listener counts, and genre/mood tags from Last.fm.
Provides both track-level (track.getInfo) and artist-level (artist.getInfo)
endpoints. Artist-level lookups are cached per unique artist for speed,
which is essential when tracks share artists (typical 4× speedup on
large playlists).

Lookups tell "Last.fm has no such artist/track" (returns None) apart from
"the request failed" (raises LastfmRequestError), so callers can retry
failures on the next run instead of writing them off.

No pip dependencies — uses stdlib urllib only.
"""

from __future__ import annotations

import http.client
import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request

from playlist_sync import __version__

logger = logging.getLogger("playlist_sync")

LASTFM_BASE_URL = "https://ws.audioscrobbler.com/2.0/"
USER_AGENT = f"YTMusicSync/{__version__}"

# Error 6 ("Invalid parameters") is how artist.getInfo / track.getInfo say
# "no such artist / track". Every other error code (bad key, rate limit,
# backend failure, ...) says nothing about the artist and is worth retrying.
LASTFM_ERROR_NOT_FOUND = 6
LASTFM_ERROR_RATE_LIMIT = 29
# Access denied, invalid key, suspended key: only another key helps
LASTFM_KEY_ERRORS = frozenset({4, 10, 26})

# Stop a batch after this many failed requests in a row: the key is bad or
# Last.fm is down, and the remaining lookups would fail the same way.
MAX_CONSECUTIVE_FAILURES = 50

# Last.fm allows ~5 req/s; 0.25s delay is safe and fast
LASTFM_DELAY_SEC = 0.25

# Waits before a rate-limited lookup is sent again, in multiples of the delay
# above (5, 10 and 20 s). A longer Retry-After than the maximum is not waited out.
RATE_LIMIT_WAITS = (20, 40, 80)
MAX_RETRY_AFTER_SEC = 60


def check_api_key(api_key: str) -> str | None:
    """Make one cheap Last.fm call; return None if the key works, else the reason."""
    params = {
        "method": "artist.getInfo",
        "api_key": api_key,
        "artist": "Radiohead",
        "format": "json",
    }
    url = f"{LASTFM_BASE_URL}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        # Last.fm answers a bad key with HTTP 403 and a JSON error body
        try:
            data = json.loads(e.read().decode("utf-8"))
        except (ValueError, OSError):
            return f"Last.fm answered HTTP {e.code}"
    except (urllib.error.URLError, http.client.HTTPException, ValueError, OSError) as e:
        return f"could not reach Last.fm ({e})"

    if "error" in data:
        return str(data.get("message") or f"Last.fm error {data['error']}")
    return None


def get_track_info(
    api_key: str,
    artist: str,
    track: str,
) -> dict | None:
    """Fetch track info from Last.fm API.

    Returns dict with playcount, listeners, tags; None when Last.fm has no
    such track. Raises LastfmRequestError when the request itself failed.
    """
    data = _call_lastfm({
        "method": "track.getInfo",
        "api_key": api_key,
        "artist": artist,
        "track": track,
        "format": "json",
        "autocorrect": "1",
    })
    track_data = data.get("track") if data else None
    if not track_data:
        logger.debug("Last.fm has no track '%s - %s'", artist, track)
        return None
    if not isinstance(track_data, dict):
        raise LastfmRequestError("unexpected reply from Last.fm")

    return {
        "playcount": _to_int(track_data.get("playcount")),
        "listeners": _to_int(track_data.get("listeners")),
        "tags": _tag_names(track_data.get("toptags")),  # top tags for this track
    }


def get_tracks_info_batch(
    api_key: str,
    tracks: list[tuple[str, str]],
) -> dict[tuple[str, str], dict | None]:
    """Fetch Last.fm info for multiple (artist, track) pairs.

    Returns {(artist, track): info} for every pair Last.fm answered; info is
    None when Last.fm has no such track. Pairs whose request failed are left
    out, so the caller can retry them on the next run. Last.fm finds a track
    best under its first artist (Track.first_artist), so pass that one.
    Ctrl+C raises LastfmStopped with the answers so far.
    """
    from tqdm import tqdm

    results: dict[tuple[str, str], dict | None] = {}
    failed = 0
    consecutive_errors = 0

    for artist, track_name in tqdm(tracks, desc="Last.fm", unit="track"):
        if not artist or not track_name:
            continue

        try:
            results[(artist, track_name)] = get_track_info(api_key, artist, track_name)
        except LastfmRequestError as e:
            logger.debug("Last.fm request failed for '%s - %s': %s", artist, track_name, e)
            failed += 1
            consecutive_errors += 1
            if _must_stop(e, consecutive_errors):
                break
        except KeyboardInterrupt:
            raise LastfmStopped(results) from None
        else:
            consecutive_errors = 0

    found = sum(1 for info in results.values() if info)
    logger.info(
        "Last.fm: fetched data for %d/%d tracks (%d not on Last.fm, %d failed, retried next run)",
        found, len(tracks), len(results) - found, failed,
    )
    return results


def get_artist_info(
    api_key: str,
    artist: str,
) -> dict | None:
    """Fetch artist info from Last.fm API.

    Returns dict with tags (top tags for the artist); None when Last.fm has
    no such artist. Raises LastfmRequestError when the request itself failed.
    Tags from artist-level lookups are far denser than track-level ones —
    typically 85%+ coverage vs ~14% for niche music libraries.
    """
    data = _call_lastfm({
        "method": "artist.getInfo",
        "api_key": api_key,
        "artist": artist,
        "format": "json",
        "autocorrect": "1",
    })
    artist_data = data.get("artist") if data else None
    if not artist_data:
        logger.debug("Last.fm has no artist '%s'", artist)
        return None
    if not isinstance(artist_data, dict):
        raise LastfmRequestError("unexpected reply from Last.fm")

    return {
        "name": artist_data.get("name", artist),
        "tags": _tag_names(artist_data.get("tags")),
    }


def get_artists_info_batch(
    api_key: str,
    artists: list[str],
) -> dict[str, dict | None]:
    """Fetch Last.fm info for a list of artist names (deduplicated).

    Returns {artist_name: info} for every artist Last.fm answered; info is
    None when Last.fm has no such artist. Artists whose request failed are
    left out, so the caller can retry them on the next run. Each unique
    artist is queried only once even if it appears many times in `artists`.
    Ctrl+C raises LastfmStopped with the answers so far.
    """
    from tqdm import tqdm

    # Deduplicate while preserving order
    seen: set[str] = set()
    unique_artists: list[str] = []
    for a in artists:
        if a and a not in seen:
            seen.add(a)
            unique_artists.append(a)

    results: dict[str, dict | None] = {}
    failed = 0
    consecutive_errors = 0

    for artist in tqdm(unique_artists, desc="Last.fm artists", unit="artist"):
        try:
            results[artist] = get_artist_info(api_key, artist)
        except LastfmRequestError as e:
            logger.debug("Last.fm artist request failed for '%s': %s", artist, e)
            failed += 1
            consecutive_errors += 1
            if _must_stop(e, consecutive_errors):
                break
        except KeyboardInterrupt:
            raise LastfmStopped(results) from None
        else:
            consecutive_errors = 0

    found = sum(1 for info in results.values() if info)
    logger.info(
        "Last.fm: fetched data for %d/%d unique artists (%d not on Last.fm, %d failed, "
        "retried next run)",
        found, len(unique_artists), len(results) - found, failed,
    )
    return results


# ── Request plumbing ─────────────────────────────────────────────────


class LastfmRequestError(Exception):
    """A Last.fm request failed (network, HTTP, API error other than not-found).

    code is Last.fm's own error number, 0 when it did not send one.
    """

    def __init__(self, message: str, code: int = 0) -> None:
        super().__init__(message)
        self.code = code


class LastfmRateLimited(LastfmRequestError):
    """Last.fm answered "rate limit exceeded"; retry_after is its own wait, if it named one."""

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message, LASTFM_ERROR_RATE_LIMIT)
        self.retry_after = retry_after


class LastfmStopped(KeyboardInterrupt):
    """Ctrl+C during a batch; results holds what Last.fm answered until then."""

    def __init__(self, results: dict) -> None:
        super().__init__()
        self.results = results


def _must_stop(error: LastfmRequestError, in_a_row: int) -> bool:
    """True (and logged) when the lookups left in a batch would fail like this one."""
    if not isinstance(error, LastfmRateLimited) and in_a_row < MAX_CONSECUTIVE_FAILURES:
        return False
    if error.code in LASTFM_KEY_ERRORS:
        advice = "Check your Last.fm API key (menu C > Last.fm key, or the setup command)."
    else:
        advice = "The rest is looked up by the next run."
    logger.warning("Last.fm: stopping after %d failed lookup(s) in a row (%s). %s",
                   in_a_row, error, advice)
    return True


def _encode_query(params: dict[str, str]) -> str:
    """URL-encode request params so Last.fm reads them back unchanged.

    Last.fm URL-decodes query values twice. A correctly encoded '+' (%2B)
    survives the first pass as '+' and the second pass turns it into a
    space, so 'Sultan + Shepard' was looked up as 'Sultan   Shepard' — a
    tagless ghost entry. Encoding '+' once more (%252B) makes it arrive
    intact; other characters are unaffected.
    """
    return urllib.parse.urlencode({k: v.replace("+", "%2B") for k, v in params.items()})


def _call_lastfm(params: dict[str, str]) -> dict | None:
    """One Last.fm lookup; a rate limit is waited out a few times before it counts as failed."""
    for factor in RATE_LIMIT_WAITS:
        try:
            return _request_lastfm(params)
        except LastfmRateLimited as e:
            wait = factor * LASTFM_DELAY_SEC if e.retry_after is None else e.retry_after
            if wait > MAX_RETRY_AFTER_SEC:
                raise
            logger.warning("Last.fm: rate limited, waiting %.0fs...", wait)
            time.sleep(wait)
    return _request_lastfm(params)


def _request_lastfm(params: dict[str, str]) -> dict | None:
    """GET one Last.fm API method and return the decoded JSON body.

    Returns None when Last.fm answers "not found" (error 6). Raises
    LastfmRequestError for network failures, non-JSON replies and any other
    API error, none of which say anything about the artist or track.
    """
    url = f"{LASTFM_BASE_URL}?{_encode_query(params)}"

    time.sleep(LASTFM_DELAY_SEC)

    retry_after = None
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        # Last.fm sends some API errors with a 4xx status and a JSON body
        # naming the error code; anything else is a plain HTTP failure.
        retry_after = _retry_after(e)
        data = _read_error_body(e)
        if data is None:
            if e.code == 429:
                raise LastfmRateLimited("HTTP 429", retry_after) from e
            raise LastfmRequestError(f"HTTP {e.code}") from e
    except (urllib.error.URLError, http.client.HTTPException, ValueError, OSError) as e:
        raise LastfmRequestError(str(e)) from e

    if not isinstance(data, dict):
        raise LastfmRequestError("unexpected reply from Last.fm")
    if "error" in data:
        code = _to_int(data.get("error"))
        if code == LASTFM_ERROR_NOT_FOUND:
            return None
        message = f"Last.fm error {data.get('error')}: {data.get('message')}"
        if code == LASTFM_ERROR_RATE_LIMIT:
            raise LastfmRateLimited(message, retry_after)
        raise LastfmRequestError(message, code)
    return data


def _retry_after(err: urllib.error.HTTPError) -> float | None:
    """Seconds from a Retry-After header; None when it is missing or a date."""
    try:
        return max(0.0, float((err.headers or {}).get("Retry-After", "")))
    except ValueError:
        return None


def _tag_names(tags: object) -> list[str]:
    """Names in a Last.fm tag list, which is '' without tags and a bare object for one."""
    entries = tags.get("tag") if isinstance(tags, dict) else None
    if isinstance(entries, dict):
        entries = [entries]
    if not isinstance(entries, list):
        return []
    return [str(t["name"]) for t in entries if isinstance(t, dict) and t.get("name")]


def _read_error_body(err: urllib.error.HTTPError) -> dict | None:
    """Return the JSON error body of an HTTP error reply, or None if there is none."""
    try:
        data = json.loads(err.read().decode("utf-8"))
    except (ValueError, OSError):
        return None
    return data if isinstance(data, dict) and "error" in data else None


def _to_int(value: object) -> int:
    """Parse a Last.fm count (sent as a string); 0 when missing or malformed."""
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0

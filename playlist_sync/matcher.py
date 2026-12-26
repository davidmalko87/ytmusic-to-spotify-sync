"""
Multi-pass track matcher: YT Music -> Spotify.
Author: David
Date: 2026-03-22
Version: see playlist_sync/__init__.py

Matching strategy (in order of reliability):
  1. ISRC match -- search Spotify by ISRC code
  2. Title + Artist -- normalized search, duration bonus
  3. Relaxed -- title-only search, best fuzzy match on artist
Passes 2 and 3 first drop candidates that fail the title, artist and
duration guards (_guard), whatever their score.
"""

from __future__ import annotations

import logging
import math
import re
import unicodedata
from difflib import SequenceMatcher

import spotipy

from playlist_sync.config import (
    DURATION_MAX_DIFF_SEC,
    DURATION_TOLERANCE_SEC,
    MIN_ARTIST_SIMILARITY,
    MIN_TITLE_SIMILARITY,
    REVIEW_CONFIDENCE,
)
from playlist_sync.models import MatchResult, Track
from playlist_sync.spotify_client import search_by_isrc, search_track
from playlist_sync.utils import (
    build_spotify_query,
    duration_close,
    normalize_text,
)

logger = logging.getLogger("playlist_sync")


def _similarity(a: str, b: str) -> float:
    """Fuzzy string similarity (0.0-1.0)."""
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a.lower(), b.lower()).ratio()


def _extract_spotify_match_data(sp_track: dict) -> dict:
    """Extract relevant fields from a Spotify track result.

    Search results already contain full track data including popularity,
    album info, and artist IDs — no extra API calls needed.
    """
    external_ids = sp_track.get("external_ids", {})
    album = sp_track.get("album", {})
    artists = sp_track.get("artists", [])
    # Artist genres are NOT in search results (need /artists endpoint),
    # but artist IDs are — store the primary artist ID for later.
    primary_artist_id = artists[0].get("id", "") if artists else ""
    return {
        "spotify_uri": sp_track.get("uri", ""),
        "spotify_url": sp_track.get("external_urls", {}).get("spotify", ""),
        "spotify_duration_ms": sp_track.get("duration_ms", 0),
        "isrc": external_ids.get("isrc", ""),
        "explicit": sp_track.get("explicit", False),
        "album_release_date": album.get("release_date", ""),
        "popularity": sp_track.get("popularity", 0),
        "album_type": album.get("album_type", ""),
        "track_number": sp_track.get("track_number", 0),
        "primary_artist_id": primary_artist_id,
    }


def _artist_similarity(source_artist: str, candidate: dict) -> float:
    """Best similarity between the source artists and the candidate's artists.

    YT Music joins several artists with ', ' while Spotify lists them one by
    one, so comparing only the joined strings under-rates a correct match.
    """
    names = [normalize_text(a.get("name", "")) for a in candidate.get("artists", [])]
    names = [n for n in names if n]
    if not names:
        return 0.0
    sources = [s for s in (normalize_text(p) for p in source_artist.split(",")) if s]
    pairs = [_similarity(s, n) for s in sources for n in names]
    return max([_similarity(normalize_text(source_artist), ", ".join(names)), *pairs])


# Version suffixes: "Song - 2011 Remaster", "Song - Live - 2009", "Song (Live)"
_VERSION_SUFFIX_RE = re.compile(r"(\s+-\s+.*|\s*[(\[][^)\]]*[)\]])$")


def _bare_title(title: str) -> str:
    """A normalized title without trailing version suffixes ('' stays '')."""
    bare, previous = title, None
    while bare and bare != previous:
        previous, bare = bare, _VERSION_SUFFIX_RE.sub("", bare).strip()
    return bare or title


def _title_similarity(source_title: str, candidate: dict) -> float:
    """Title similarity that also compares both titles without version suffixes."""
    source = normalize_text(source_title)
    name = normalize_text(candidate.get("name", ""))
    return max(_similarity(source, name), _similarity(source, _bare_title(name)),
               _similarity(_bare_title(source), _bare_title(name)))


def _scripts(text: str) -> set[str]:
    """Writing systems of the letters in text: {'LATIN'}, {'CYRILLIC'}, {'CJK'}, ..."""
    return {unicodedata.name(ch, "?").split()[0] for ch in text if ch.isalpha()}


def _other_alphabet(source_artist: str, candidate: dict) -> bool:
    """True when the two artist names share no writing system (Zemfira / Земфира).

    Only then can a low artist similarity mean the same artist; two Latin
    names that differ are two different artists (a cover).
    """
    source = _scripts(source_artist)
    target = _scripts(" ".join(a.get("name", "") for a in candidate.get("artists", [])))
    return bool(source) and bool(target) and not source & target


# Suffix words that name the same recording; any other suffix only one of the
# titles has (Remix, Part 2, Live, Acoustic) may be another version
_SAME_RECORDING_RE = re.compile(
    r"\b(?:digital(?:ly)?|remaster(?:ed)?|version|edition|deluxe|mono|stereo|radio|edit|single"
    r"|album|original|mix|\d{4})\b|[-–()\[\]\s.,/&+:]"
)


def _other_version(source_title: str, candidate: dict) -> bool:
    """The titles agree except for a suffix that names another version on one side."""
    source = normalize_text(source_title)
    name = normalize_text(candidate.get("name", ""))
    bare_source, bare_name = _bare_title(source), _bare_title(name)
    if _similarity(bare_source, bare_name) < MIN_TITLE_SIMILARITY:
        return False  # what follows the dash is no version note ("Artist - Song")
    return (_SAME_RECORDING_RE.sub("", source[len(bare_source):])
            != _SAME_RECORDING_RE.sub("", name[len(bare_name):]))


def _guard(track: Track, candidate: dict) -> str:
    """Hard checks before scoring: 'reject', 'review' (accept, flag) or 'ok'.

    The weighted score alone accepts a same-title song by another artist, or
    another song by the same artist, even 45 s off in duration.
    """
    if _title_similarity(track.title, candidate) < MIN_TITLE_SIMILARITY:
        return "reject"
    sp_ms = candidate.get("duration_ms", 0) or 0
    known = track.duration > 0 and sp_ms > 0
    diff_sec = abs(track.duration - sp_ms / 1000.0) if known else 0.0
    if diff_sec > DURATION_MAX_DIFF_SEC:
        return "reject"
    if _artist_similarity(track.artist, candidate) >= MIN_ARTIST_SIMILARITY:
        # A remix, a live take or "Part 2" of the right song: accept it, but
        # list it for a manual check
        return "review_title" if _other_version(track.title, candidate) else "ok"
    # Artist names in different alphabets (Cyrillic vs Latin): only an exact
    # title with a matching duration gets through, and it goes to review.csv
    if known and diff_sec <= DURATION_TOLERANCE_SEC and \
            _title_similarity(track.title, candidate) >= 0.9 and \
            _other_alphabet(track.artist, candidate):
        return "review"
    return "reject"


def _score_candidate(track: Track, candidate: dict) -> float:
    """Score a Spotify candidate against a source track (0.0-1.0)."""
    sp_title = candidate.get("name", "")

    title_sim = _similarity(normalize_text(track.title), normalize_text(sp_title))
    artist_sim = _artist_similarity(track.artist, candidate)

    dur_match = 1.0 if duration_close(
        track.duration, candidate.get("duration_ms", 0), DURATION_TOLERANCE_SEC
    ) else 0.5

    # Weighted: title matters most, then artist, then duration
    return (title_sim * 0.45) + (artist_sim * 0.40) + (dur_match * 0.15)


def _same_song(track: Track, candidate: dict) -> float:
    """Similarity of the titles without what may only name a version."""
    return _similarity(_bare_title(normalize_text(track.title)),
                       _bare_title(normalize_text(candidate.get("name", ""))))


def _closeness(track: Track, candidate: dict) -> tuple[float, float]:
    """What settles equal scores: the title as written, then the known duration."""
    sp_ms = candidate.get("duration_ms", 0) or 0
    known = track.duration > 0 and sp_ms > 0
    diff_sec = abs(track.duration - sp_ms / 1000.0) if known else math.inf
    return _similarity(track.title, candidate.get("name", "")), -diff_sec


def _best_candidate(
    track: Track, results: list[dict], dur_bonus: bool,
) -> tuple[dict | None, float]:
    """The highest-scoring candidate that passes the guards, and its score.

    Spotify's order only decides between candidates that are equal in everything.
    """
    best_rank: tuple[float, ...] = (0.0,)
    best_candidate = None
    best_verdict = ""
    for candidate in results:
        verdict = _guard(track, candidate)
        if verdict == "reject":
            continue
        uncapped = _score_candidate(track, candidate)
        if dur_bonus and duration_close(
            track.duration, candidate.get("duration_ms", 0), DURATION_TOLERANCE_SEC
        ):
            uncapped += 0.1
        cap = REVIEW_CONFIDENCE - 0.01 if verdict == "review" else 1.0
        # At the cap "The Unforgiven II" and a live take are level with "The Unforgiven".
        # Such a tie goes to the right song first, then to the right version. The uncapped
        # score alone would punish a long note: "Pt. 1" would beat "Pt. 2 - 2011 Remaster"
        rank = (min(uncapped, cap), _same_song(track, candidate), verdict == "ok", uncapped,
                *_closeness(track, candidate))
        if rank > best_rank:
            best_rank, best_candidate, best_verdict = rank, candidate, verdict
    best_score = best_rank[0]
    # Another version is flagged after the ranking, so the cap never lets it (a
    # live take, say) beat the right one
    if best_verdict == "review_title":
        best_score = min(best_score, REVIEW_CONFIDENCE - 0.01)
    return best_candidate, best_score


def match_by_isrc(sp: spotipy.Spotify, track: Track) -> MatchResult | None:
    """Pass 1: Match by ISRC code if available."""
    if not track.isrc:
        return None

    results = search_by_isrc(sp, track.isrc)
    if not results:
        return None

    data = _extract_spotify_match_data(results[0])
    confidence = _score_candidate(track, results[0])

    logger.debug("ISRC match for '%s': %s (%.2f)", track.title, data["spotify_uri"], confidence)
    return MatchResult(
        source_track=track,
        method="isrc",
        confidence=min(max(confidence, 0.95), 1.0),
        **data,
    )


def match_by_title_artist(sp: spotipy.Spotify, track: Track) -> MatchResult | None:
    """Pass 2: Search by normalized title + artist, validate duration."""
    query = build_spotify_query(track.title, track.artist)
    if not query:
        return None

    results = search_track(sp, query)
    if not results:
        return None

    best_candidate, best_score = _best_candidate(track, results, dur_bonus=True)

    if best_candidate and best_score >= 0.5:
        data = _extract_spotify_match_data(best_candidate)
        logger.debug(
            "Title+Artist match for '%s': %s (%.2f)",
            track.title, data["spotify_uri"], best_score,
        )
        return MatchResult(
            source_track=track,
            method="title_artist",
            confidence=best_score,
            **data,
        )

    return None


def match_relaxed(sp: spotipy.Spotify, track: Track) -> MatchResult | None:
    """Pass 3: Title-only search, fuzzy match on artist."""
    norm_title = normalize_text(track.title)
    if not norm_title:
        return None

    results = search_track(sp, f"track:{norm_title}")
    if not results:
        return None

    best_candidate, best_score = _best_candidate(track, results, dur_bonus=False)

    if best_candidate and best_score >= 0.4:
        data = _extract_spotify_match_data(best_candidate)
        logger.debug(
            "Relaxed match for '%s': %s (%.2f)",
            track.title, data["spotify_uri"], best_score,
        )
        return MatchResult(
            source_track=track,
            method="relaxed",
            confidence=best_score,
            **data,
        )

    return None


def match_track(sp: spotipy.Spotify, track: Track) -> MatchResult:
    """Run all matching passes for a single track."""
    # Pass 1: ISRC
    result = match_by_isrc(sp, track)
    if result and result.matched:
        return result

    # Pass 2: Title + Artist
    result = match_by_title_artist(sp, track)
    if result and result.matched:
        return result

    # Pass 3: Relaxed
    result = match_relaxed(sp, track)
    if result and result.matched:
        return result

    logger.debug("No match found for: '%s' by '%s'", track.title, track.artist)
    return MatchResult(
        source_track=track,
        error="No Spotify match found after all passes",
    )

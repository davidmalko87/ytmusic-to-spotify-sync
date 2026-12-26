"""
Track data models for Playlist Sync.
Author: David
Date: 2026-03-22
Version: see playlist_sync/__init__.py
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field

# "3:45", "1:02:03", "3:45.5": the clock form playlist exporters often write
_CLOCK_RE = re.compile(r"^(?:(\d+):)?(\d+):(\d{1,2}(?:\.\d+)?)$")

# JSON types of the numeric and yes/no columns; every other column is text.
# to_json_dict converts to_csv_row's cells, so the JSON copy rounds like the
# CSV. An empty number (or an unknown explicit flag) is null, an empty flag is
# false, and empty text stays "".
_JSON_INT_COLUMNS = frozenset({
    "spotify_duration_ms", "key", "mode", "time_signature", "popularity", "track_number",
    "lastfm_playcount", "lastfm_listeners",
})
_JSON_FLOAT_COLUMNS = frozenset({
    "duration", "danceability", "energy", "valence", "tempo", "loudness", "speechiness",
    "acousticness", "instrumentalness", "liveness", "match_confidence",
})
_JSON_BOOL_COLUMNS = frozenset({
    "explicit", "audio_features_fetched", "lastfm_attempted", "lastfm_track_attempted",
    "spotify_metadata_attempted", "spotify_genres_attempted", "match_attempted",
})


def parse_duration(value: object) -> float:
    """Seconds from a CSV duration cell: '245', '245.5', 'm:ss' or 'h:mm:ss' ('' is 0.0).

    Anything else raises ValueError naming the value, so the CSV reader can
    point at the row instead of crashing with a bare float() traceback.
    """
    text = str(value or "").strip()
    if not text:
        return 0.0
    clock = _CLOCK_RE.match(text)
    if clock:
        hours, minutes, seconds = clock.groups()
        return int(hours or 0) * 3600 + int(minutes) * 60 + float(seconds)
    try:
        total = float(text)
    except ValueError:
        total = math.nan
    if not math.isfinite(total):  # also rejects 'nan'/'inf', which would break the JSON copy
        raise ValueError(f"duration {text!r} is not a number of seconds or m:ss")
    return total


@dataclass
class Track:
    """Represents a single music track across platforms."""

    title: str
    artist: str
    album: str = ""
    isrc: str = ""
    platform: str = ""
    track_id: str = ""
    duration: float = 0.0
    added_date: str = ""
    added_by: str = ""
    url: str = ""

    # Spotify enrichment fields
    spotify_uri: str = ""
    spotify_url: str = ""
    spotify_duration_ms: int = 0
    explicit: bool = False
    album_release_date: str = ""

    # Audio features (from Spotify audio_features API)
    danceability: float = 0.0
    energy: float = 0.0
    valence: float = 0.0
    tempo: float = 0.0
    key: int = -1
    mode: int = -1
    loudness: float = 0.0
    speechiness: float = 0.0
    acousticness: float = 0.0
    instrumentalness: float = 0.0
    liveness: float = 0.0
    time_signature: int = 0
    audio_features_fetched: bool = False

    # Additional Spotify enrichment (from /tracks and /artists endpoints)
    popularity: int = 0
    artist_genres: str = ""
    album_type: str = ""
    track_number: int = 0

    # Last.fm enrichment
    lastfm_playcount: int = 0
    lastfm_listeners: int = 0
    lastfm_tags: str = ""              # From track.getInfo (sparse for niche music)
    artist_tags: str = ""              # From artist.getInfo (much denser coverage)
    tag_source: str = ""               # Which source filled artist_tags
    lastfm_attempted: bool = False     # True once we've tried artist.getInfo
    lastfm_track_attempted: bool = False  # True once we've tried track.getInfo

    # Derived classifications (computed from tag pool, no API calls)
    primary_genre: str = ""        # Single broad genre bucket: "electronic", "rock", ...
    mood: str = ""                 # Comma-joined moods detected in tags

    # Spotify backfill skip-flags (endpoint blocked by 403 — don't retry)
    spotify_metadata_attempted: bool = False  # /v1/tracks endpoint
    spotify_genres_attempted: bool = False    # /v1/artists endpoint

    # Match-time skip reason. Currently set to "no_album" for YT Music tracks
    # missing album metadata (typically YouTube uploads, fan edits, mixes).
    # Tracks with skip_reason set are not sent to the Spotify search API.
    skip_reason: str = ""

    # Set True after the matcher has been run on this track at least once,
    # regardless of outcome. Prevents the same persistently-unmatchable
    # tracks from being re-searched on every sync forever. Cleared by
    # `retry-unmatched` when the user explicitly wants to retry, or by
    # `sync --retry-unmatched` for a one-shot retry.
    match_attempted: bool = False

    # Matching metadata
    match_method: str = ""
    match_confidence: float = 0.0
    first_synced: str = ""
    last_synced: str = ""

    # Not a CSV column: the first artist as YT Music lists it, set only when that
    # one name has a comma ("Earth, Wind & Fire"), which `artist` cannot show
    lead_artist: str = ""

    @property
    def first_artist(self) -> str:
        """The name Last.fm is asked for: the first of the comma-joined artists."""
        return self.lead_artist or self.artist.split(",")[0].strip()

    @property
    def has_spotify_match(self) -> bool:
        return bool(self.spotify_uri)

    @property
    def has_audio_features(self) -> bool:
        """True when Spotify returned values; audio_features_fetched alone means "asked"."""
        return self.audio_features_fetched and (
            self.mode >= 0 or self.time_signature > 0 or self.tempo > 0)

    @property
    def fingerprint(self) -> str:
        """Unique-ish key for deduplication and diffing."""
        if self.track_id:
            return f"{self.platform}:{self.track_id}"
        return f"{self.platform}:{self.title}:{self.artist}".lower()

    def to_csv_row(self) -> dict[str, str]:
        """Serialize to a flat dict for CSV output."""
        measured = self.has_audio_features
        return {
            "title": self.title,
            "artist": self.artist,
            "album": self.album,
            "isrc": self.isrc,
            "platform": self.platform,
            "trackId": self.track_id,
            "duration": str(self.duration) if self.duration else "",
            "addedDate": self.added_date,
            "addedBy": self.added_by,
            "url": self.url,
            "spotify_uri": self.spotify_uri,
            "spotify_url": self.spotify_url,
            "spotify_duration_ms": str(self.spotify_duration_ms) if self.spotify_duration_ms else "",
            "isrc_enriched": self.isrc if self.isrc else "",
            "explicit": str(self.explicit).lower() if self.has_spotify_match else "",
            "album_release_date": self.album_release_date,
            "danceability": f"{self.danceability:.4f}" if measured else "",
            "energy": f"{self.energy:.4f}" if measured else "",
            "valence": f"{self.valence:.4f}" if measured else "",
            "tempo": f"{self.tempo:.1f}" if measured else "",
            "key": str(self.key) if measured and self.key >= 0 else "",
            "mode": str(self.mode) if measured and self.mode >= 0 else "",
            "loudness": f"{self.loudness:.2f}" if measured else "",
            "speechiness": f"{self.speechiness:.4f}" if measured else "",
            "acousticness": f"{self.acousticness:.4f}" if measured else "",
            "instrumentalness": f"{self.instrumentalness:.4f}" if measured else "",
            "liveness": f"{self.liveness:.4f}" if measured else "",
            "time_signature": str(self.time_signature) if measured else "",
            "audio_features_fetched": "true" if self.audio_features_fetched else "",
            "popularity": str(self.popularity) if self.popularity else "",
            "artist_genres": self.artist_genres,
            "album_type": self.album_type,
            "track_number": str(self.track_number) if self.track_number else "",
            "lastfm_playcount": str(self.lastfm_playcount) if self.lastfm_playcount else "",
            "lastfm_listeners": str(self.lastfm_listeners) if self.lastfm_listeners else "",
            "lastfm_tags": self.lastfm_tags,
            "artist_tags": self.artist_tags,
            "tag_source": self.tag_source,
            "lastfm_attempted": "true" if self.lastfm_attempted else "",
            "lastfm_track_attempted": "true" if self.lastfm_track_attempted else "",
            "primary_genre": self.primary_genre,
            "mood": self.mood,
            "spotify_metadata_attempted": "true" if self.spotify_metadata_attempted else "",
            "spotify_genres_attempted": "true" if self.spotify_genres_attempted else "",
            "skip_reason": self.skip_reason,
            "match_attempted": "true" if self.match_attempted else "",
            "match_method": self.match_method,
            "match_confidence": f"{self.match_confidence:.2f}" if self.match_confidence else "",
            "first_synced": self.first_synced,
            "last_synced": self.last_synced,
        }

    def to_json_dict(self) -> dict[str, str | int | float | bool | None]:
        """The CSV row with JSON types: numbers, true/false, null for an empty number."""
        typed: dict[str, str | int | float | bool | None] = {}
        for column, text in self.to_csv_row().items():
            if column in _JSON_BOOL_COLUMNS:
                # 'explicit' is unknown ('') until a Spotify match; the flags are plain yes/no
                typed[column] = None if column == "explicit" and not text else text == "true"
            elif column in _JSON_INT_COLUMNS:
                typed[column] = int(text) if text else None
            elif column in _JSON_FLOAT_COLUMNS:
                number = float(text) if text else None
                typed[column] = number if number is None or math.isfinite(number) else None
            else:
                typed[column] = text
        return typed

    @classmethod
    def from_csv_row(cls, row: dict[str, str]) -> Track:
        """Deserialize from a CSV row dict."""
        return cls(
            title=row.get("title", ""),
            artist=row.get("artist", ""),
            album=row.get("album", ""),
            isrc=row.get("isrc", "") or row.get("isrc_enriched", ""),
            platform=row.get("platform", ""),
            track_id=row.get("trackId", ""),
            duration=parse_duration(row.get("duration", "")),
            added_date=row.get("addedDate", ""),
            added_by=row.get("addedBy", ""),
            url=row.get("url", ""),
            spotify_uri=row.get("spotify_uri", ""),
            spotify_url=row.get("spotify_url", ""),
            spotify_duration_ms=int(row["spotify_duration_ms"]) if row.get("spotify_duration_ms") else 0,
            explicit=row.get("explicit", "").lower() == "true",
            album_release_date=row.get("album_release_date", ""),
            danceability=float(row["danceability"]) if row.get("danceability") else 0.0,
            energy=float(row["energy"]) if row.get("energy") else 0.0,
            valence=float(row["valence"]) if row.get("valence") else 0.0,
            tempo=float(row["tempo"]) if row.get("tempo") else 0.0,
            key=int(row["key"]) if row.get("key") else -1,
            mode=int(row["mode"]) if row.get("mode") else -1,
            loudness=float(row["loudness"]) if row.get("loudness") else 0.0,
            speechiness=float(row["speechiness"]) if row.get("speechiness") else 0.0,
            acousticness=float(row["acousticness"]) if row.get("acousticness") else 0.0,
            instrumentalness=float(row["instrumentalness"]) if row.get("instrumentalness") else 0.0,
            liveness=float(row["liveness"]) if row.get("liveness") else 0.0,
            time_signature=int(row["time_signature"]) if row.get("time_signature") else 0,
            audio_features_fetched=row.get("audio_features_fetched", "").lower() == "true",
            popularity=int(row["popularity"]) if row.get("popularity") else 0,
            artist_genres=row.get("artist_genres", ""),
            album_type=row.get("album_type", ""),
            track_number=int(row["track_number"]) if row.get("track_number") else 0,
            lastfm_playcount=int(row["lastfm_playcount"]) if row.get("lastfm_playcount") else 0,
            lastfm_listeners=int(row["lastfm_listeners"]) if row.get("lastfm_listeners") else 0,
            lastfm_tags=row.get("lastfm_tags", ""),
            artist_tags=row.get("artist_tags", ""),
            tag_source=row.get("tag_source", ""),
            lastfm_attempted=row.get("lastfm_attempted", "").lower() == "true",
            lastfm_track_attempted=row.get("lastfm_track_attempted", "").lower() == "true",
            primary_genre=row.get("primary_genre", ""),
            mood=row.get("mood", ""),
            spotify_metadata_attempted=row.get("spotify_metadata_attempted", "").lower() == "true",
            spotify_genres_attempted=row.get("spotify_genres_attempted", "").lower() == "true",
            skip_reason=row.get("skip_reason", ""),
            match_attempted=row.get("match_attempted", "").lower() == "true",
            match_method=row.get("match_method", ""),
            match_confidence=float(row["match_confidence"]) if row.get("match_confidence") else 0.0,
            first_synced=row.get("first_synced", ""),
            last_synced=row.get("last_synced", ""),
        )


@dataclass
class MatchResult:
    """Result of attempting to match a YTM track to Spotify."""

    source_track: Track
    spotify_uri: str = ""
    spotify_url: str = ""
    spotify_duration_ms: int = 0
    isrc: str = ""
    explicit: bool = False
    album_release_date: str = ""
    popularity: int = 0
    album_type: str = ""
    track_number: int = 0
    primary_artist_id: str = ""
    method: str = ""
    confidence: float = 0.0
    error: str = ""

    @property
    def matched(self) -> bool:
        return bool(self.spotify_uri)


@dataclass
class DiffResult:
    """Result of diffing two playlist states."""

    added: list[Track] = field(default_factory=list)
    removed: list[Track] = field(default_factory=list)
    unchanged: list[Track] = field(default_factory=list)

    @property
    def has_changes(self) -> bool:
        return bool(self.added or self.removed)

    def summary(self) -> str:
        parts = []
        if self.added:
            parts.append(f"+{len(self.added)} added")
        if self.removed:
            parts.append(f"-{len(self.removed)} removed")
        parts.append(f"{len(self.unchanged)} unchanged")
        return ", ".join(parts)

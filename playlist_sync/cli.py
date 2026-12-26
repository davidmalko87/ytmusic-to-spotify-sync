"""
CLI interface with argparse subcommands; the interactive menu lives in menu.py.
Author: David
Date: 2026-03-22
Version: see playlist_sync/__init__.py
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

import requests
import spotipy
from spotipy.exceptions import SpotifyBaseException
from tqdm import tqdm

from playlist_sync import __version__
from playlist_sync.config import (
    DEBUG_DIR,
    ENRICHED_CSV,
    ENRICHED_SOURCE,
    LIKES_ENRICHED_CSV,
    LIKES_UNMATCHED_CSV,
    MATCH_CACHE,
    PROJECT_ROOT,
    REVIEW_CONFIDENCE,
    REVIEW_CSV,
    SKIPPED_CSV,
    SNAPSHOTS_DIR,
    UNMATCHED_CSV,
    cli_command,
    ensure_dirs,
    find_legacy_home,
    get_source_csv,
    is_unset,
    load_config,
    parse_ytmusic_playlist_id,
    print_setup_hint,
    require_spotify_config,
    require_ytmusic_config,
    require_ytmusic_playlist,
)
from playlist_sync.csv_manager import (
    CsvFormatError,
    read_enriched_csv,
    read_source_csv,
    remove_report,
    write_enriched_csv,
    write_review_csv,
    write_skipped_csv,
    write_tracks_json,
    write_unmatched_csv,
)
from playlist_sync.differ import diff_tracks
from playlist_sync.enricher import (
    apply_match_to_track,
    backfill_artist_genres,
    backfill_lastfm_artist_tags,
    backfill_lastfm_data,
    backfill_track_metadata,
    classify_all_tracks,
    enrich_with_audio_features,
    lastfm_artist_tag_candidates,
    lastfm_track_candidates,
    mark_synced,
    reuse_playlist_match,
)
from playlist_sync.matcher import match_track
from playlist_sync.models import Track
from playlist_sync.spotify_client import (
    RateLimitError,
    SearchUnavailable,
    add_saved_tracks,
    add_tracks_to_playlist,
    get_playlist_access,
    get_playlist_tracks,
    get_spotify_client,
    remove_saved_tracks,
    remove_tracks_from_playlist,
)
from playlist_sync.utils import setup_logging, write_atomically
from playlist_sync.ytmusic_client import (
    LikedSongsAuthError,
    YTMusicUnavailable,
    fetch_liked_tracks,
    fetch_playlist_tracks,
    latest_snapshot_playlist_id,
    load_latest_likes_snapshot,
    load_latest_snapshot,
    save_likes_snapshot,
    save_snapshot,
)

logger = logging.getLogger("playlist_sync")


# sync-likes holds back unsaves above this size: more than MASS_UNSAVE_MIN likes
# and more than MASS_UNSAVE_SHARE of the previous snapshot gone in one run
MASS_UNSAVE_MIN = 50
MASS_UNSAVE_SHARE = 0.2

# ── Debug stats writer ──────────────────────────────────────────────

def _write_debug_stats(
    current: list[Track],
    already_matched: list[Track],
    matched_results: list,
    unmatched: list[Track],
    skipped: list[Track],
    diff,
) -> None:
    """Write per-run sync stats as structured JSON for downstream analysis.

    Lands in `data/debug/run_<timestamp>.json`. Inspired by SyncDisBoi's
    debug mode but kept lightweight — captures match rate, method
    distribution, and the deltas from the diff engine. Useful for
    plotting sync quality over time or feeding into a dashboard.
    """
    import json
    from datetime import datetime
    ensure_dirs()

    methods: dict[str, int] = {}
    confidences: list[float] = []
    for r in matched_results:
        methods[r.method] = methods.get(r.method, 0) + 1
        confidences.append(r.confidence)

    payload = {
        "timestamp": datetime.now().isoformat(timespec="seconds"),
        "totals": {
            "current": len(current),
            "already_matched": len(already_matched),
            "newly_matched": len(matched_results),
            "unmatched": len(unmatched),
            "skipped": len(skipped),
        },
        "diff": {
            "added": len(diff.added),
            "removed": len(diff.removed),
            "unchanged": len(diff.unchanged),
        },
        "match": {
            "rate_pct": round(
                100.0 * (len(already_matched) + len(matched_results)) / max(len(current), 1),
                2,
            ),
            "methods": methods,
            "avg_confidence": (
                round(sum(confidences) / len(confidences), 3) if confidences else None
            ),
        },
        "skip_reasons": {},
        "unmatched_examples": [
            {"title": t.title, "artist": t.artist} for t in unmatched[:10]
        ],
        "skipped_examples": [
            {"title": t.title, "artist": t.artist, "reason": t.skip_reason}
            for t in skipped[:10]
        ],
    }

    # Group skip reasons (currently only "no_album", but extensible)
    for t in skipped:
        reason = t.skip_reason or "unknown"
        payload["skip_reasons"][reason] = payload["skip_reasons"].get(reason, 0) + 1

    timestamp = datetime.now().strftime("%Y-%m-%dT%H-%M-%S")
    out = DEBUG_DIR / f"run_{timestamp}.json"
    out.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")

    # Also keep a `latest.json` symlink-like file
    latest = DEBUG_DIR / "latest.json"
    latest.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"Debug stats: {out.name}")


# ── Match cache for resume after rate limits ────────────────────────

def _load_match_cache(quiet: bool = False) -> dict[str, dict]:
    """Load cached match results from previous interrupted runs.

    The cache is the only record of matches not yet added to Spotify (the CSV
    already lists them as matched), so an unreadable one is set aside loudly
    instead of being dropped.
    """
    import json
    if not MATCH_CACHE.exists():
        return {}
    try:
        data = json.loads(MATCH_CACHE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise TypeError("not a JSON object")
    except (OSError, ValueError, TypeError) as e:
        bad = MATCH_CACHE.with_name(MATCH_CACHE.name + ".bad")
        try:
            MATCH_CACHE.replace(bad)
        except OSError:
            bad = MATCH_CACHE
        logger.warning("Unreadable match cache %s: %s", MATCH_CACHE, e)
        print(f"WARNING: the match cache could not be read ({e}); it was kept as {bad.name}.")
        print("Matches an interrupted run had not added to Spotify yet may be missing there: "
              f"run '{cli_command()} repush' (menu 6) once.")
        return {}
    if not quiet:
        print(f"Resuming: loaded {len(data)} cached matches from previous run")
    return data


def _save_match_cache(cache: dict[str, dict]) -> None:
    """Save match results so we can resume after rate limits (atomically: a kill
    mid-write must not leave a half-written cache)."""
    import json
    ensure_dirs()
    text = json.dumps(cache, indent=2, ensure_ascii=False)
    write_atomically(MATCH_CACHE, lambda p: p.write_text(text, encoding="utf-8"))


def _cache_unrecorded_run(cache: dict[str, dict], removed: list[Track]) -> None:
    """Save the match cache of a run whose CSV was locked: only the cache knows what it did.

    Every match counts as not pushed, because 'repush --replace' or a new Spotify
    playlist can drop it before the next sync, which then looks into the playlist
    and adds only what is missing. The same goes for the removed tracks: the
    locked CSV still lists them, so one that returns to YT Music would look synced.
    """
    for t in removed:
        cache[t.fingerprint] = {"matched": True, "spotify_uri": t.spotify_uri}
    for entry in cache.values():
        entry["pushed"] = False
    _save_match_cache(cache)


def _recorded_source() -> str | None:
    """The source (snapshot ID) sync last wrote the enriched CSV from; None if unknown."""
    import json
    try:
        value = json.loads(ENRICHED_SOURCE.read_text(encoding="utf-8")).get("snapshot_id")
    except (OSError, ValueError, AttributeError):
        return None
    return value if isinstance(value, str) and value else None


def _write_synced_csv(rows: list[Track], snapshot_id: str) -> bool:
    """Write the enriched CSV and record which source its rows belong to.

    The record is only updated when the CSV really was written: a locked CSV
    still holds the old source's rows, and removals are computed from them.
    Returns False then; the caller must not report the CSV as up to date.
    """
    import json
    if not write_enriched_csv(rows):
        return False
    record = json.dumps({"snapshot_id": snapshot_id})
    write_atomically(ENRICHED_SOURCE, lambda p: p.write_text(record, encoding="utf-8"))
    return True


def _update_enriched_csv(rows: list[Track], command: str) -> None:
    """Write the enriched CSV for a command other than sync; exit 1 when it is locked."""
    if not write_enriched_csv(rows):
        print(f"Error: {ENRICHED_CSV.name} is open in another program, so it was not updated.")
        print(f"Close it and run '{cli_command()} {command}' again.")
        sys.exit(1)
    print(f"Enriched CSV updated: {ENRICHED_CSV}")


def _missing_from_playlist(sp: object, config: dict[str, str], uris: list[str]) -> list[str]:
    """The URIs not yet in the target playlist (only fetched when there is something to check)."""
    if not uris:
        return []
    present = {t.get("uri") for t in get_playlist_tracks(sp, config["SPOTIFY_PLAYLIST_ID"])}
    return [u for u in dict.fromkeys(uris) if u not in present]


def _push_and_mark(sp: object, config: dict[str, str], uris: list[str],
                   match_cache: dict[str, dict], dry_run: bool) -> bool:
    """Add the URIs the playlist lacks; mark them pushed in the match cache when all are in.

    Two YT Music entries can match one Spotify track, and after the local data
    was replaced (import-csv, a deleted CSV) every track matches as new, so
    checking the playlist first keeps it free of duplicates.
    Returns True when everything is in the playlist (or there was nothing to add).
    """
    wanted = list(dict.fromkeys(u for u in uris if u))
    if not wanted:
        return True
    try:
        missing = _missing_from_playlist(sp, config, wanted)
    except spotipy.SpotifyException as e:
        print(f"Could not read the Spotify playlist (HTTP {e.http_status}); {len(wanted)} "
              "matched track(s) were not added. The next sync tries again.")
        return False
    added = add_tracks_to_playlist(sp, config["SPOTIFY_PLAYLIST_ID"], missing,
                                   dry_run=dry_run) if missing else 0
    action = "[DRY RUN] Would add" if dry_run else "Added"
    present = len(wanted) - len(missing)
    print(f"{action} {added} tracks to Spotify playlist"
          + (f" ({present} already there)" if present else ""))
    if dry_run:
        return True
    if added < len(missing):
        print(f"{len(missing) - added} matched track(s) could not be added; the next sync "
              f"tries again, or run '{cli_command()} repush' (menu 6).")
        return False
    pushed = set(wanted)
    for entry in match_cache.values():
        if entry.get("spotify_uri") in pushed:
            entry["pushed"] = True
    return True


def _remove_deleted(sp: object, config: dict[str, str], gone: list[Track],
                    still_wanted: set[str], dry_run: bool) -> bool:
    """Remove from the Spotify playlist the tracks deleted on YT Music since the last sync.

    Spotify removes every occurrence of a URI, so a track another current YT
    Music entry still matches stays. Returns False when a removal failed.
    """
    gone_uris = list(dict.fromkeys(t.spotify_uri for t in gone if t.spotify_uri))
    remove_uris = [u for u in gone_uris if u not in still_wanted]
    if len(remove_uris) < len(gone_uris):
        print(f"Kept on Spotify: {len(gone_uris) - len(remove_uris)} track(s) another "
              "YT Music entry still matches.")
    if not remove_uris:
        return True
    removed = remove_tracks_from_playlist(sp, config["SPOTIFY_PLAYLIST_ID"], remove_uris,
                                          dry_run=dry_run)
    action = "[DRY RUN] Would remove" if dry_run else "Removed"
    print(f"{action} {removed} tracks from Spotify playlist")
    if not dry_run and removed < len(remove_uris):
        print(f"{len(remove_uris) - removed} track(s) could not be removed; "
              "the next sync tries again.")
        return False
    return True


def _require_editable_playlist(sp: object, config: dict[str, str]) -> None:
    """Stop before any search when the target Spotify playlist is missing or read-only.

    Otherwise a wrong playlist only shows up after the whole matching run.
    """
    playlist_id = config["SPOTIFY_PLAYLIST_ID"]
    try:
        access = get_playlist_access(sp, playlist_id)
    except requests.exceptions.RequestException as e:
        print(f"Error: could not reach Spotify ({e}). Nothing was changed; try again later.")
        sys.exit(1)
    except spotipy.SpotifyException as e:
        if e.http_status == 429:
            # spotipy also reports retries exhausted on a 5xx as a 429
            print("Error: Spotify is not answering right now (rate limit or server trouble). "
                  "Nothing was changed; sync again later.")
            sys.exit(1)
        print(f"Error: Spotify cannot open the target playlist {playlist_id} "
              f"(HTTP {e.http_status}).")
        print_setup_hint("pick the Spotify playlist again")
        sys.exit(1)
    except SpotifyBaseException as e:  # SpotifyOauthError: the login could not be refreshed
        print(f"Error: could not log in to Spotify ({e}). Nothing was changed; try again later.")
        sys.exit(1)
    if not access["can_edit"]:
        print(f"Error: the Spotify playlist '{access['name']}' belongs to someone else, "
              "so tracks cannot be added to it.")
        print_setup_hint("pick one of your own playlists")
        sys.exit(1)


def _clear_match_cache() -> None:
    """Remove match cache after successful sync."""
    if MATCH_CACHE.exists():
        MATCH_CACHE.unlink()


def _snapshot_for(playlist_id: str, quiet: bool = False) -> list[Track] | None:
    """Latest snapshot, or None when it belongs to a different YT Music playlist.

    Without this, switching the source playlist would diff the new playlist
    against the old one and remove every old track from the Spotify playlist.
    """
    recorded = latest_snapshot_playlist_id()
    if recorded and playlist_id and recorded != playlist_id:
        if not quiet:
            print(f"Note: the last snapshot is of a different source ({recorded}).")
            print("Comparing as a first run: nothing is removed from Spotify this time.")
        return None
    return load_latest_snapshot()


def _still_in_playlist(sp: object, config: dict[str, str], gone: list[Track]) -> list[Track]:
    """The gone rows whose URI the Spotify playlist still holds (all of them if unknown).

    After a failed removal only those must keep their row: a row kept for a
    track that was in fact removed would block its push if it is re-added.
    """
    if not gone:
        return []
    try:
        present = {t.get("uri") for t in get_playlist_tracks(sp, config["SPOTIFY_PLAYLIST_ID"])}
    except (RateLimitError, requests.exceptions.RequestException, SpotifyBaseException) as e:
        logger.warning("Could not re-read the Spotify playlist after a failed removal: %s", e)
        return gone
    return [t for t in gone if t.spotify_uri in present]


# ── Command handlers ────────────────────────────────────────────────

def cmd_setup(args: argparse.Namespace) -> None:
    """Guided setup wizard: logins, playlists and API keys, saved to .env."""
    from playlist_sync.menu import Cancelled, run_setup_wizard

    setup_logging(args.verbose)
    try:
        run_setup_wizard()
    except (Cancelled, KeyboardInterrupt):
        print("\nSetup stopped. Finished steps are saved; run setup again to continue.")


def cmd_setup_ytmusic(args: argparse.Namespace) -> None:
    """Interactive YT Music browser auth setup (verified before it replaces the old login)."""
    from playlist_sync.menu import Cancelled, read_state, step_yt_login

    try:
        saved = step_yt_login(read_state())
    except (Cancelled, KeyboardInterrupt):
        print("\nYT Music login was not changed.")
        saved = False
    if not saved:
        sys.exit(1)


def cmd_import_csv(args: argparse.Namespace) -> None:
    """Bootstrap from existing playlist CSV export."""
    setup_logging(args.verbose)
    config = load_config()
    ensure_dirs()

    csv_path = Path(args.csv) if args.csv else get_source_csv(config)
    if csv_path is None:
        print("Error: no source CSV configured.")
        print("Choose one with the setup wizard (menu C > CSV export file) or pass --csv <path>.")
        sys.exit(1)
    if not csv_path.exists():
        print(f"Error: CSV not found: {csv_path}")
        sys.exit(1)

    tracks = read_source_csv(csv_path)
    print(f"Loaded {len(tracks)} tracks from {csv_path.name}")

    if args.dry_run:
        print("[DRY RUN] Would save snapshot and prepare for sync")
        for t in tracks[:5]:
            print(f"  {t.title} -- {t.artist}")
        if len(tracks) > 5:
            print(f"  ... and {len(tracks) - 5} more")
        if ENRICHED_CSV.exists() and not getattr(args, "force", False):
            print(f"Note: {ENRICHED_CSV.name} already holds sync data, so the real import "
                  "needs --force (the old data is archived).")
        return

    if ENRICHED_CSV.exists():
        if not getattr(args, "force", False):
            # The import replaces every Spotify match: the next sync would search
            # all tracks again and add each one to the Spotify playlist a second time
            print(f"Error: {ENRICHED_CSV} already holds your sync data and Spotify matches.")
            print("import-csv is a one-time starting point. To replace that data anyway")
            print(f"(it is archived, not deleted): {cli_command()} import-csv --force")
            sys.exit(1)
        from playlist_sync.menu import archive_playlist_data  # menu imports cli
        try:
            archived = archive_playlist_data("before-csv-import")
        except OSError as e:
            print(f"Error: {e}")
            sys.exit(1)
        if archived:
            print(f"Current sync data moved to {archived}")

    snapshot_path = save_snapshot(tracks)
    print(f"Snapshot saved: {snapshot_path.name}")

    write_enriched_csv(tracks)
    # These rows come from no synced source: the next sync falls back to the snapshot
    ENRICHED_SOURCE.unlink(missing_ok=True)
    print(f"Initial enriched CSV written: {ENRICHED_CSV}")
    print("\nNext: finish setup (S in the menu, or the 'setup' command), then sync.")


def cmd_snapshot(args: argparse.Namespace) -> None:
    """Snapshot current YT Music playlist state via API."""
    setup_logging(args.verbose)
    config = load_config()
    require_ytmusic_config(config)
    require_ytmusic_playlist(config)
    ensure_dirs()

    tracks = fetch_playlist_tracks(config["YTMUSIC_AUTH_FILE"], config["YTMUSIC_PLAYLIST_ID"])
    print(f"Fetched {len(tracks)} tracks from YT Music")

    if args.dry_run:
        print("[DRY RUN] Would save snapshot")
        return

    snapshot_path = save_snapshot(tracks, config["YTMUSIC_PLAYLIST_ID"])
    print(f"Snapshot saved: {snapshot_path.name}")


def cmd_diff(args: argparse.Namespace) -> None:
    """Show changes since last snapshot."""
    setup_logging(args.verbose)
    config = load_config()
    require_ytmusic_config(config)
    require_ytmusic_playlist(config)

    print("Fetching current YT Music playlist...")
    current = fetch_playlist_tracks(config["YTMUSIC_AUTH_FILE"], config["YTMUSIC_PLAYLIST_ID"])
    previous = _snapshot_for(config["YTMUSIC_PLAYLIST_ID"])

    result = diff_tracks(current, previous)

    if not result.has_changes:
        print("No changes since last snapshot.")
        return

    print(f"\nDiff: {result.summary()}")

    if result.added:
        print(f"\n+++ Added ({len(result.added)}):")
        for t in result.added[:20]:
            print(f"  + {t.title} -- {t.artist}")
        if len(result.added) > 20:
            print(f"  ... and {len(result.added) - 20} more")

    if result.removed:
        print(f"\n--- Removed ({len(result.removed)}):")
        for t in result.removed[:20]:
            print(f"  - {t.title} -- {t.artist}")
        if len(result.removed) > 20:
            print(f"  ... and {len(result.removed) - 20} more")


def cmd_sync(args: argparse.Namespace) -> None:
    """Full sync: diff -> match -> push to Spotify + enrich."""
    setup_logging(args.verbose)
    config = load_config()
    require_spotify_config(config)
    ensure_dirs()

    # Step 1: Get current tracks
    if args.from_csv:
        csv_path = Path(args.from_csv) if args.from_csv != "default" else get_source_csv(config)
        if csv_path is None:
            print("Error: no source CSV configured. Choose one with the setup wizard "
                  "(menu C > CSV export file) or pass --from-csv <file>.")
            sys.exit(1)
        if not csv_path.is_file():
            print(f"Error: CSV not found: {csv_path}")
            sys.exit(1)
        current = read_source_csv(csv_path)
        print(f"Loaded {len(current)} tracks from CSV")
    else:
        require_ytmusic_config(config)
        require_ytmusic_playlist(config)
        print("Fetching current YT Music playlist...")
        current = fetch_playlist_tracks(config["YTMUSIC_AUTH_FILE"], config["YTMUSIC_PLAYLIST_ID"])
        print(f"Fetched {len(current)} tracks")

    # Step 2: Load existing enriched data to preserve previous matches
    existing = read_enriched_csv()
    existing_map: dict[str, Track] = {t.fingerprint: t for t in existing}

    # Step 3: Diff (only against a snapshot of this same playlist -- diffing
    # against another playlist would remove all of its tracks from Spotify)
    snapshot_id = f"csv:{csv_path.resolve()}" if args.from_csv else config["YTMUSIC_PLAYLIST_ID"]
    previous = _snapshot_for(snapshot_id, quiet=True)
    diff = diff_tracks(current, previous)
    print(f"Diff: {diff.summary()}")

    # Tracks gone from the source whose Spotify match an earlier sync recorded.
    # Taken from the enriched CSV rather than diff.removed: 'snapshot' and
    # 'import-csv' overwrite the snapshot, which used to lose these removals.
    # Only when the CSV rows come from this same source: 'snapshot' after a
    # source switch tags the snapshot with the new source while the CSV still
    # holds the old one, and every old track would be removed. Without a record
    # (data from 0.7, import-csv) a snapshot of this source must exist.
    recorded = _recorded_source()
    same_source = recorded == snapshot_id if recorded is not None else previous is not None
    # Without a record the CSV may still hold another source's rows (a 0.7
    # install switched by hand, then 'snapshot'): only rows this source's
    # snapshot also lists count as removed, as 0.7's diff did (YT Music rows
    # only: an imported CSV of another platform shares no IDs with the source)
    listed = None if recorded is not None else {
        t.fingerprint for t in previous or [] if t.platform == "ytmusic"}
    current_fps = {t.fingerprint for t in current}
    gone: list[Track] = [
        t for fp, t in existing_map.items()
        if fp not in current_fps and t.spotify_uri and (listed is None or fp in listed)
    ] if same_source else []
    if not same_source and existing_map:
        print(f"Note: the sync data is from a different source ({recorded or 'unknown'}).")
        print("Comparing as a first run: nothing is removed from Spotify this time.")

    # Step 4: Separate already-matched from needs-matching
    needs_matching: list[Track] = []
    already_matched: list[Track] = []
    skipped_tracks: list[Track] = []
    previously_failed: list[Track] = []   # tracks where matcher already gave up
    unmatched_tracks: list[Track] = []    # searched this run, no match (rows_to_keep needs it early)
    deferred = 0                          # tracks left for a later run by --limit
    csv_locked = f"{ENRICHED_CSV.name} is open in another program; close it and sync again"

    retry_unmatched_now = getattr(args, "retry_unmatched", False)

    for track in current:
        fp = track.fingerprint
        if fp in existing_map:
            existing_map[fp].lead_artist = track.lead_artist  # the CSV does not hold it
        if fp in existing_map and existing_map[fp].has_spotify_match:
            enriched = existing_map[fp]
            enriched.last_synced = track.last_synced or enriched.last_synced
            already_matched.append(enriched)
        elif (
            fp in existing_map
            and existing_map[fp].match_attempted
            and not retry_unmatched_now
        ):
            # We've tried matching this track at least once and it failed —
            # don't waste Spotify search quota on it every sync. Use
            # `retry-unmatched` (menu option 5) or `sync --retry-unmatched` to
            # explicitly retry these.
            previously_failed.append(existing_map[fp])
        else:
            # Reuse the existing row so enrichment it already has (Last.fm
            # tags from a 'lastfm' run, say) survives the match
            needs_matching.append(existing_map.get(fp, track))

    # Skip-filter: YT Music tracks without album metadata are typically
    # YouTube uploads, fan edits, mixes, or other content without a real
    # Spotify equivalent. Filtering them out before search saves ~3 s
    # per track in API time and keeps unmatched.csv focused on tracks
    # that genuinely *should* match but didn't.
    #
    # If a previously-skipped track now has album metadata (user edited
    # it in YT Music), the existing_map check above won't apply since
    # skipped tracks aren't in already_matched, so it'll be re-evaluated
    # here naturally.
    filtered: list[Track] = []
    for track in needs_matching:
        if track.platform == "ytmusic" and not track.album.strip():
            track.skip_reason = "no_album"
            skipped_tracks.append(track)
        else:
            filtered.append(track)
    needs_matching = filtered

    if skipped_tracks:
        print(f"Skipped {len(skipped_tracks)} track(s) with no album metadata "
              "(YouTube uploads / fan edits)")
    if previously_failed:
        print(f"Skipping {len(previously_failed)} previously-unmatched track(s) "
              f"(use 'retry-unmatched' or 'sync --retry-unmatched' to retry).")

    print(f"Already matched: {len(already_matched)}, needs matching: {len(needs_matching)}, "
          f"skipped: {len(skipped_tracks)}, previously-failed: {len(previously_failed)}")

    def rows_to_keep(removed: list[Track] | None = None) -> list[Track]:
        """Results so far plus every row not processed this run (limit, interruption).

        removed: rows of tracks removed on YT Music to keep, for exits that did
        not take them off Spotify yet: the next run needs their URIs.
        """
        rows = already_matched + unmatched_tracks + skipped_tracks + previously_failed
        seen = {t.fingerprint for t in rows}
        leftovers = list(needs_matching) + list(removed or [])
        for t in leftovers:
            if t.fingerprint not in seen:
                rows.append(existing_map.get(t.fingerprint, t))
                seen.add(t.fingerprint)
        return rows

    def write_reports() -> None:
        """Rewrite unmatched.csv and skipped.csv; one with nothing left to list is removed."""
        # unmatched.csv reflects every track currently without a Spotify
        # match - both the freshly-failed batch and the long-tail of
        # previously-failed tracks - so the user always sees the full
        # backlog and can retry it with `retry-unmatched`.
        all_unmatched = unmatched_tracks + previously_failed
        if all_unmatched:
            write_unmatched_csv(all_unmatched)
            print(f"Unmatched tracks saved: {UNMATCHED_CSV} ({len(all_unmatched)} total)")
        else:
            remove_report(UNMATCHED_CSV)
        if skipped_tracks:
            write_skipped_csv(skipped_tracks)
            print(f"Skipped tracks saved: {SKIPPED_CSV}")
        else:
            remove_report(SKIPPED_CSV)

    # Check if any matched tracks still need enrichment (backfill)
    needs_enrichment = any(
        not t.popularity or not t.artist_genres or not t.lastfm_playcount or not t.artist_tags
        for t in already_matched
        if t.has_spotify_match
    )

    # Step 5: Enrich already-matched tracks FIRST (doesn't need Spotify API)
    # This way enrichment data is saved even if matching hits rate limits.
    if already_matched and not args.dry_run:
        lastfm_key = config.get("LASTFM_API_KEY", "")
        if not is_unset(lastfm_key) and needs_enrichment:
            try:
                print("\nFetching Last.fm track data...")
                backfill_lastfm_data(lastfm_key, already_matched)
                print("Fetching Last.fm artist tags...")
                backfill_lastfm_artist_tags(lastfm_key, already_matched)
            except KeyboardInterrupt:
                print("\n\nStopped before anything was changed on Spotify. Last.fm's answers "
                      "so far are kept.")
                print(f"Sync again any time to continue: {cli_command()} sync")
                if _write_synced_csv(rows_to_keep(removed=gone), snapshot_id):
                    print(f"Enriched CSV saved: {ENRICHED_CSV}")
                return

    # Matches an earlier interrupted run found but never pushed. They may already
    # be marked matched in the CSV, so they are taken from the cache directly.
    # Only tracks still in the source: a match for a track deleted on YT Music
    # since that run would be pushed but never removed (its row is not kept).
    match_cache = _load_match_cache() if not args.dry_run else {}
    for fp in [fp for fp, e in match_cache.items() if fp not in current_fps and not e.get("pushed")]:
        del match_cache[fp]
    restored_unpushed = [
        e["spotify_uri"] for e in match_cache.values()
        if e.get("matched") and e.get("spotify_uri") and not e.get("pushed")
    ]

    if not needs_matching and not gone and not needs_enrichment and not restored_unpushed:
        # Still save if we just enriched
        csv_written = True
        if not args.dry_run:
            csv_written = _write_synced_csv(rows_to_keep(), snapshot_id)
            if csv_written:
                print(f"Enriched CSV updated: {ENRICHED_CSV}")
            write_reports()
            save_snapshot(current, snapshot_id)
        print("Nothing new to match.")
        if not csv_written:
            print(f"\nSync finished with errors: {csv_locked}.")
            sys.exit(1)
        return

    # Step 6: Match new tracks (with resume support)
    sp = get_spotify_client(config)
    _require_editable_playlist(sp, config)
    matched_results = []

    if needs_matching:
        # Skip tracks already in cache from previous interrupted run
        to_search: list[Track] = []
        for track in needs_matching:
            fp = track.fingerprint
            if fp in match_cache:
                cached = match_cache[fp]
                track.match_attempted = True  # by the run that cached it
                if cached.get("matched"):
                    from playlist_sync.models import MatchResult
                    result = MatchResult(
                        source_track=track,
                        spotify_uri=cached["spotify_uri"],
                        spotify_url=cached.get("spotify_url", ""),
                        method=cached.get("method", "cached"),
                        confidence=cached.get("confidence", 0.0),
                        isrc=cached.get("isrc", ""),
                        explicit=cached.get("explicit", False),
                        album_release_date=cached.get("album_release_date", ""),
                        spotify_duration_ms=cached.get("spotify_duration_ms", 0),
                        popularity=cached.get("popularity", 0),
                        album_type=cached.get("album_type", ""),
                        track_number=cached.get("track_number", 0),
                    )
                    enriched_track = apply_match_to_track(track, result)
                    already_matched.append(enriched_track)
                    # Not added to matched_results: unpushed ones are already in
                    # restored_unpushed and get pushed (if missing) below
                else:
                    unmatched_tracks.append(track)
            else:
                to_search.append(track)

        if to_search:
            cached_count = len(needs_matching) - len(to_search)
            if cached_count > 0:
                print(f"Restored {cached_count} matches from cache")

            limit = getattr(args, "limit", None)
            if limit and len(to_search) > limit:
                deferred = len(to_search) - limit
                print(f"Limiting to {limit} tracks this run ({deferred} remaining for next run)")
                to_search = to_search[:limit]

            print(f"\nMatching {len(to_search)} tracks to Spotify...")

            try:
                failures_in_a_row = 0
                for track in tqdm(to_search, desc="Matching", unit="track"):
                    try:
                        result = match_track(sp, track)
                    except SearchUnavailable as e:
                        # Not searched: leave match_attempted unset so the next
                        # run tries it again; give up after a few in a row
                        failures_in_a_row += 1
                        logger.warning("Search failed for '%s': %s", track.title, e)
                        if failures_in_a_row >= 5:
                            raise
                        continue
                    failures_in_a_row = 0
                    fp = track.fingerprint
                    # Mark attempted regardless of outcome — failures go in
                    # unmatched.csv and won't be re-tried automatically next
                    # sync (use retry-unmatched to explicitly retry them).
                    track.match_attempted = True
                    if result.matched:
                        enriched_track = apply_match_to_track(track, result)
                        already_matched.append(enriched_track)
                        matched_results.append(result)
                        match_cache[fp] = {
                            "matched": True,
                            "spotify_uri": result.spotify_uri,
                            "spotify_url": result.spotify_url,
                            "method": result.method,
                            "confidence": result.confidence,
                            "isrc": result.isrc,
                            "explicit": result.explicit,
                            "album_release_date": result.album_release_date,
                            "spotify_duration_ms": result.spotify_duration_ms,
                            "popularity": result.popularity,
                            "album_type": result.album_type,
                            "track_number": result.track_number,
                            "pushed": False,
                        }
                    else:
                        unmatched_tracks.append(track)
                        match_cache[fp] = {"matched": False}

                    # Save cache every 25 tracks for safety (never for a dry run:
                    # its matches were not pushed and must not look resumable)
                    if not args.dry_run and len(match_cache) % 25 == 0:
                        _save_match_cache(match_cache)

            except (RateLimitError, KeyboardInterrupt, SearchUnavailable) as e:
                matched_so_far = len(matched_results)
                searched = sum(1 for t in to_search if t.match_attempted)
                kept = "Dry run, nothing was saved" if args.dry_run else "Progress saved"
                if isinstance(e, RateLimitError):
                    hrs = e.retry_after / 3600
                    print(f"\n\nRate limited by Spotify! {kept} ({matched_so_far} matched).")
                    print(f"Wait ~{hrs:.1f}h, then sync again: {cli_command()} sync")
                elif isinstance(e, SearchUnavailable):
                    print(f"\n\nSpotify is not answering searches ({e}). "
                          f"{kept} ({matched_so_far} matched).")
                    print(f"Sync again later to continue: {cli_command()} sync")
                else:
                    print(f"\n\nStopped. {kept} ({matched_so_far} matched).")
                    print(f"Sync again any time to continue: {cli_command()} sync")
                print(f"Still to search: {len(to_search) - searched} tracks. "
                      "They are picked up automatically next time.")

                # Push what already matched when the user stopped. After a rate
                # limit every Spotify call would wait out Retry-After (hours), so
                # the matches stay in the cache as unpushed for the next run.
                try:
                    if isinstance(e, KeyboardInterrupt):
                        try:
                            _push_and_mark(sp, config,
                                           restored_unpushed + [r.spotify_uri for r in matched_results],
                                           match_cache, args.dry_run)
                        except KeyboardInterrupt:
                            print("\nPush interrupted - the next sync adds the rest.")
                        except (RateLimitError, requests.exceptions.RequestException,
                                SpotifyBaseException) as push_error:
                            print(f"\nCould not add them to Spotify now ({push_error}); "
                                  "the next sync adds the rest.")
                    elif matched_results and not args.dry_run:
                        print(f"The {len(matched_results)} new match(es) are added to Spotify "
                              "by the next sync.")
                finally:
                    # Save every row and keep the old snapshot, whatever the push
                    # did: removals on YT Music were not applied yet, so the next
                    # run must still see them
                    if not args.dry_run:
                        _save_match_cache(match_cache)
                        if _write_synced_csv(rows_to_keep(removed=gone), snapshot_id):
                            print(f"Enriched CSV saved: {ENRICHED_CSV}")
                        else:
                            _cache_unrecorded_run(match_cache, removed=[])
                return

        print(f"Matched: {len(matched_results)}, Unmatched: {len(unmatched_tracks)}")

    # Step 6: Push to Spotify (plus cached matches an interrupted run never pushed).
    # A long rate limit or a dropped connection here must not lose the matches:
    # keep them in the cache as unpushed and the old snapshot for the removals.
    try:
        fully_pushed = _push_and_mark(sp, config,
                                      restored_unpushed + [r.spotify_uri for r in matched_results],
                                      match_cache, args.dry_run)
        # already_matched now holds every current entry with a Spotify match
        still_wanted = {t.spotify_uri for t in already_matched if t.spotify_uri}
        removal_failed = not _remove_deleted(sp, config, gone, still_wanted, args.dry_run)
    except (RateLimitError, requests.exceptions.RequestException, SpotifyBaseException,
            KeyboardInterrupt) as e:
        reason = ("Stopped" if isinstance(e, KeyboardInterrupt)
                  else f"Spotify stopped accepting changes ({e})")
        print(f"\n{reason}. Nothing is lost: the next sync "
              "adds the matched tracks and applies the removals.")
        if not args.dry_run:
            _save_match_cache(match_cache)
            if not _write_synced_csv(rows_to_keep(removed=_still_in_playlist(sp, config, gone)),
                                     snapshot_id):
                _cache_unrecorded_run(match_cache, removed=gone)
        if isinstance(e, KeyboardInterrupt):
            return
        # Exit 1 lets cron/Jenkins notice; the menu catches SystemExit
        sys.exit(1)

    # New matches were appended to already_matched last (with matched_results);
    # the summary and debug stats count them once, as "newly matched"
    prior_matched = already_matched[:len(already_matched) - len(matched_results)]

    # Step 8: Backfill Spotify metadata, genres, and audio features
    if already_matched and not args.dry_run:
        # Enrichment only: a long rate limit, a dropped connection or Ctrl+C here
        # must not cost the CSV, snapshot and cache writes below
        try:
            try:
                print("\nBackfilling Spotify metadata...")
                backfill_track_metadata(sp, already_matched)
                print("Fetching artist genres...")
                backfill_artist_genres(sp, already_matched)
                print("Fetching audio features...")
                enrich_with_audio_features(sp, already_matched)
            except (RateLimitError, requests.exceptions.RequestException,
                    SpotifyBaseException) as e:
                logger.warning("Spotify enrichment stopped: %s", e)
                print(f"Spotify stopped answering during the metadata backfill ({e}); "
                      "the next sync fetches the rest.")

            # Last.fm enrichment for newly matched tracks (already_matched from
            # previous runs were enriched in Step 5; this catches new matches)
            lastfm_key = config.get("LASTFM_API_KEY", "")
            if not is_unset(lastfm_key):
                print("Fetching Last.fm track data for new matches...")
                backfill_lastfm_data(lastfm_key, already_matched)
                print("Fetching Last.fm artist tags for new matches...")
                backfill_lastfm_artist_tags(lastfm_key, already_matched)
            else:
                print("Skipping Last.fm enrichment "
                      "(optional - add a key with menu C > Last.fm key)")
        except KeyboardInterrupt:
            print("\nEnrichment stopped; the next sync fetches the rest. Saving this run...")

    # Step 8: Classify tags into primary_genre + mood (no API calls)
    csv_written = True
    if not args.dry_run:
        # previously_failed tracks must be included in the CSV write so
        # their match_attempted=True flag survives the round-trip; otherwise
        # next sync would treat them as fresh again.
        # A failed removal keeps the gone rows still on Spotify, so their URIs
        # are retried next sync
        all_tracks = rows_to_keep(
            removed=_still_in_playlist(sp, config, gone) if removal_failed else None)
        print("\nClassifying genre and mood from tags...")
        classify_all_tracks(all_tracks)

        csv_written = _write_synced_csv(all_tracks, snapshot_id)
        if csv_written:
            print(f"Enriched CSV updated: {ENRICHED_CSV}")

        # Fuzzy matches below REVIEW_CONFIDENCE are pushed, but listed for a manual check
        review = [t for t in all_tracks if t.has_spotify_match
                  and t.match_method in ("title_artist", "relaxed")
                  and t.match_confidence < REVIEW_CONFIDENCE]
        write_review_csv(review)
        if review:
            print(f"Matches worth a check: {REVIEW_CSV} ({len(review)})")

        write_reports()

        save_snapshot(current, snapshot_id)
        print("Snapshot updated.")

        # Per-run debug stats — structured JSON for downstream analysis
        # (e.g. plotting match rate over time, monitoring sync health).
        _write_debug_stats(
            current=current,
            already_matched=prior_matched,
            matched_results=matched_results,
            unmatched=unmatched_tracks + previously_failed,
            skipped=skipped_tracks,
            diff=diff,
        )

    if not args.dry_run:
        if not csv_written:
            _cache_unrecorded_run(match_cache, removed=gone)
        elif fully_pushed:
            _clear_match_cache()
        else:
            _save_match_cache(match_cache)  # keep unpushed matches for the next run

    # Sync summary
    limit = getattr(args, "limit", None)

    print("\n--- Sync Summary ---")
    print(f"  Total tracks:    {len(current)}")
    print(f"  Already matched: {len(prior_matched)}")
    print(f"  Newly matched:   {len(matched_results)}")
    print(f"  Unmatched:       {len(unmatched_tracks)}")
    if matched_results:
        methods: dict[str, int] = {}
        for r in matched_results:
            methods[r.method] = methods.get(r.method, 0) + 1
        print(f"  Match methods:   {methods}")

    # After the summary, so a failed run still shows its counts. Exit 1 lets
    # cron/Jenkins notice; the menu catches SystemExit and keeps running.
    problems = []
    if not fully_pushed:
        problems.append("some matched tracks were not added to the Spotify playlist")
    if removal_failed:
        problems.append("some tracks removed on YT Music are still on Spotify")
    if not csv_written:
        problems.append(csv_locked)
    if problems:
        print(f"\nSync finished with errors: {'; '.join(problems)}.")
        if not fully_pushed:
            print(f"Details are in the log. Sync again, or run '{cli_command()} repush'.")
        else:
            print("Details are in the log. The next sync finishes the job.")
        sys.exit(1)

    if deferred:
        print(f"\nPartial sync complete. {deferred} tracks still need matching.")
        print(f"Re-run tomorrow: {cli_command()} sync --limit {limit}")
    else:
        print("\nSync complete!")


def cmd_retry_unmatched(args: argparse.Namespace) -> None:
    """Re-attempt matching for previously unmatched tracks."""
    setup_logging(args.verbose)
    config = load_config()
    require_spotify_config(config)

    if not UNMATCHED_CSV.exists():
        print("No unmatched.csv found -- nothing to retry.")
        return

    # unmatched.csv picks the tracks; the enriched CSV supplies their full rows.
    # Matching the 6-column unmatched.csv rows would drop ISRC and duration from
    # the search and wipe every enriched field when the match replaces the row.
    wanted = {t.fingerprint for t in read_source_csv(UNMATCHED_CSV)}
    rows = read_enriched_csv()
    tracks = [t for t in rows if t.fingerprint in wanted and not t.has_spotify_match]
    gone = len(wanted - {t.fingerprint for t in rows})
    if gone:
        print(f"Skipping {gone} track(s) in unmatched.csv that are no longer in the sync data.")
    if not tracks:
        print("Nothing to retry: every track in unmatched.csv is matched or gone.")
        return
    print(f"Loaded {len(tracks)} unmatched tracks")

    sp = get_spotify_client(config)
    _require_editable_playlist(sp, config)
    newly_matched: list[Track] = []
    searched = 0
    stopped: BaseException | None = None
    failures_in_a_row = 0
    for track in tqdm(tracks, desc="Retrying", unit="track"):
        try:
            result = match_track(sp, track)
        except SearchUnavailable as e:
            # Not searched: it stays in unmatched.csv; five in a row stop the run
            failures_in_a_row += 1
            logger.warning("Search failed for '%s': %s", track.title, e)
            if failures_in_a_row >= 5:
                stopped = e
                break
            continue
        except (RateLimitError, KeyboardInterrupt) as e:
            stopped = e
            break
        failures_in_a_row = 0
        searched += 1
        # Refresh the attempted flag -- we just retried.
        track.match_attempted = True
        if result.matched:
            newly_matched.append(apply_match_to_track(track, result))  # updates the row in place

    if stopped is not None:
        reason = ("Stopped" if isinstance(stopped, KeyboardInterrupt)
                  else f"Spotify is unavailable ({stopped})")
        print(f"\n{reason}: {searched} of {len(tracks)} tracks were searched. "
              "Run retry-unmatched again later for the rest.")
    # Includes the tracks a stop or a failed search left out
    still_unmatched = [t for t in tracks if not t.has_spotify_match]
    print(f"Newly matched: {len(newly_matched)}, Still unmatched: {len(still_unmatched)}")

    if args.dry_run or not newly_matched:
        return
    # The CSV below records these as matched, so a sync would never push them
    # again; a failed push goes into the match cache as unpushed instead
    pending = {t.fingerprint: {"matched": True, "spotify_uri": t.spotify_uri, "pushed": False}
               for t in newly_matched}
    pushed = False
    if stopped is None:  # after a stop every Spotify call would fail or make the user wait
        try:
            pushed = _push_and_mark(sp, config, [t.spotify_uri for t in newly_matched], pending,
                                    dry_run=False)
        except KeyboardInterrupt as e:
            stopped = e
            print("\nStopped.")
        except (RateLimitError, requests.exceptions.RequestException, SpotifyBaseException) as e:
            print(f"\nSpotify stopped accepting changes ({e}).")
    if not pushed:
        cache = _load_match_cache(quiet=True)
        cache.update(pending)
        _save_match_cache(cache)
    _update_enriched_csv(rows, "retry-unmatched")

    if still_unmatched:
        write_unmatched_csv(still_unmatched)
    elif UNMATCHED_CSV.exists():
        remove_report(UNMATCHED_CSV)
        print("All tracks matched!")
    if not pushed:
        print("Matches are saved; the next sync adds the missing ones to Spotify.")
        if stopped is None:
            sys.exit(1)


def cmd_lastfm(args: argparse.Namespace) -> None:
    """Enrich tracks with Last.fm play counts, listeners, and tags.

    Works on the enriched CSV if it exists. If no enriched CSV but a
    snapshot exists, enriches all tracks from the latest snapshot
    (doesn't need Spotify matching — Last.fm matches by artist+title).
    """
    setup_logging(args.verbose)
    config = load_config()
    ensure_dirs()

    lastfm_key = config.get("LASTFM_API_KEY", "")
    if is_unset(lastfm_key):
        print("Error: no Last.fm API key yet (LASTFM_API_KEY).")
        print("Get a free key at https://www.last.fm/api/account/create and add it with")
        print("the setup wizard ('setup' command, or C in the interactive menu).")
        sys.exit(1)

    # Load tracks: prefer enriched CSV, fall back to snapshot
    if ENRICHED_CSV.exists():
        tracks = read_enriched_csv()
        print(f"Loaded {len(tracks)} tracks from enriched CSV")
        # Only the snapshot knows which comma belongs to an artist's own name
        lead_artists = {t.fingerprint: t.lead_artist for t in load_latest_snapshot() or []}
        for t in tracks:
            t.lead_artist = lead_artists.get(t.fingerprint, "")
    else:
        snapshot_tracks = load_latest_snapshot()
        if not snapshot_tracks:
            print("Error: no enriched CSV or snapshot found.")
            print("Run 'snapshot' or 'sync' first (menu options 11 / 1).")
            sys.exit(1)
        tracks = snapshot_tracks
        print(f"Loaded {len(tracks)} tracks from latest snapshot")

    # --retry-missing: rows flagged attempted by versions before 0.8.0 (failed
    # requests, '+' artists, duplicate rows) still have no data; give them
    # one fresh lookup.
    retry_missing = getattr(args, "retry_missing", False)
    needs_track_data = lastfm_track_candidates(tracks, ignore_attempted=retry_missing)
    needs_artist_tags = lastfm_artist_tag_candidates(tracks, ignore_attempted=retry_missing)
    print(f"Need Last.fm track data: {len(needs_track_data)}")
    print(f"Need Last.fm artist tags: {len(needs_artist_tags)}")

    if retry_missing:
        print(f"  incl. previously attempted (--retry-missing): "
              f"{sum(1 for t in needs_track_data if t.lastfm_track_attempted)} track data, "
              f"{sum(1 for t in needs_artist_tags if t.lastfm_attempted)} artist tags")
    else:
        flagged_tracks = (
            len(lastfm_track_candidates(tracks, ignore_attempted=True)) - len(needs_track_data)
        )
        flagged_artists = (
            len(lastfm_artist_tag_candidates(tracks, ignore_attempted=True))
            - len(needs_artist_tags)
        )
        if flagged_tracks or flagged_artists:
            print(f"Skipping {flagged_tracks} track-data and {flagged_artists} artist-tag row(s) "
                  f"already attempted without data (use 'lastfm --retry-missing' to retry).")

    if not needs_track_data and not needs_artist_tags:
        print("All tracks already have Last.fm data and artist tags.")
        return

    if args.dry_run:
        unique_artists = len({t.first_artist for t in needs_artist_tags})
        print(f"[DRY RUN] Would fetch Last.fm track data for {len(needs_track_data)} tracks")
        print(f"[DRY RUN] Would fetch Last.fm artist tags for {unique_artists} unique artists")
        return

    stopped = False
    try:
        if needs_track_data:
            print("\nFetching Last.fm track data (playcount, listeners, track tags)...")
            backfill_lastfm_data(lastfm_key, tracks, ignore_attempted=retry_missing)

        if needs_artist_tags:
            print("\nFetching Last.fm artist tags (denser genre coverage)...")
            backfill_lastfm_artist_tags(lastfm_key, tracks, ignore_attempted=retry_missing)
    except KeyboardInterrupt:
        stopped = True
        print("\n\nStopped. Last.fm's answers so far are kept; run lastfm again to continue.")

    # A lookup that failed leaves its row unflagged, so it is still a candidate
    unanswered = len(lastfm_track_candidates(tracks)) + len(lastfm_artist_tag_candidates(tracks))
    if not stopped and unanswered == len(needs_track_data) + len(needs_artist_tags):
        print("\nError: Last.fm gave no answer to any lookup (details are in the log). "
              "Nothing was changed; run lastfm again later.")
        sys.exit(1)

    print("\nClassifying genre and mood from tag pool...")
    classify_all_tracks(tracks)

    _update_enriched_csv(tracks, "lastfm")

    track_enriched = sum(1 for t in tracks if t.lastfm_playcount)
    artist_enriched = sum(1 for t in tracks if t.artist_tags)
    genre_classified = sum(1 for t in tracks if t.primary_genre)
    mood_classified = sum(1 for t in tracks if t.mood)
    print("\nLast.fm enrichment so far:" if unanswered else "\nLast.fm enrichment complete:")
    print(f"  Track data:    {track_enriched}/{len(tracks)} ({100*track_enriched/len(tracks):.1f}%)")
    print(f"  Artist tags:   {artist_enriched}/{len(tracks)} ({100*artist_enriched/len(tracks):.1f}%)")
    print(f"  primary_genre: {genre_classified}/{len(tracks)} ({100*genre_classified/len(tracks):.1f}%)")
    print(f"  mood:          {mood_classified}/{len(tracks)} ({100*mood_classified/len(tracks):.1f}%)")
    if unanswered:
        print(f"  {unanswered} row(s) got no answer; the next lastfm or sync run asks again.")


def cmd_classify(args: argparse.Namespace) -> None:
    """Re-derive primary_genre and mood columns from existing tags.

    Pure local computation — no API calls. Useful after you've gathered
    Last.fm tags and want to re-bucket them, or after the classifier
    keyword maps are updated.
    """
    setup_logging(args.verbose)
    ensure_dirs()

    if not ENRICHED_CSV.exists():
        print("Error: no enriched CSV found. Run sync or import-csv first.")
        sys.exit(1)

    tracks = read_enriched_csv()
    print(f"Loaded {len(tracks)} tracks from enriched CSV")
    if not tracks:
        print("There are no tracks to classify.")
        return

    # Force re-classification by clearing the existing values first
    if getattr(args, "force", False):
        for t in tracks:
            t.primary_genre = ""
            t.mood = ""
        print("Force mode: cleared existing primary_genre and mood values")

    classify_all_tracks(tracks)

    if args.dry_run:
        genre_n = sum(1 for t in tracks if t.primary_genre)
        mood_n = sum(1 for t in tracks if t.mood)
        print(f"[DRY RUN] Would classify {genre_n} primary_genre and {mood_n} mood values")
        return

    _update_enriched_csv(tracks, "classify")

    genre_n = sum(1 for t in tracks if t.primary_genre)
    mood_n = sum(1 for t in tracks if t.mood)
    print("\nClassification results:")
    print(f"  primary_genre: {genre_n}/{len(tracks)} ({100*genre_n/len(tracks):.1f}%)")
    print(f"  mood:          {mood_n}/{len(tracks)} ({100*mood_n/len(tracks):.1f}%)")

    # Show genre distribution
    from collections import Counter
    genres = Counter(t.primary_genre for t in tracks if t.primary_genre)
    print("\nGenre distribution:")
    for g, n in genres.most_common(10):
        print(f"  {g:15s}  {n}")


def cmd_repush(args: argparse.Namespace) -> None:
    """Push every already-matched track to the current Spotify playlist.

    Use this when you've recreated the Spotify playlist (new ID in .env)
    and need to repopulate it from `playlist_enriched.csv`. The regular
    `sync` command only pushes *newly-matched* tracks since the last
    snapshot — it has no concept of "the destination playlist is empty
    but my CSV has 3000 matches", so it does nothing.

    Idempotent by default: fetches the current playlist contents first
    and only adds URIs that are missing. Running `repush` twice in a row
    is safe — the second run is a no-op. Pass `--replace` to wipe the
    playlist completely first (useful when the playlist has accumulated
    duplicates from older non-idempotent versions).
    """
    setup_logging(args.verbose)
    config = load_config()
    require_spotify_config(config)
    ensure_dirs()

    if not ENRICHED_CSV.exists():
        print("Error: no enriched CSV found. Run sync first to populate matches.")
        sys.exit(1)

    enriched = read_enriched_csv()
    matched = [t for t in enriched if t.has_spotify_match]
    print(f"Enriched CSV: {len(enriched)} total tracks, {len(matched)} have Spotify matches")

    if not matched:
        print("No matched tracks found. Nothing to push.")
        return

    # Two YT Music entries can match one Spotify track: add it once
    desired_uris = list(dict.fromkeys(t.spotify_uri for t in matched if t.spotify_uri))
    print(f"Target playlist: {config['SPOTIFY_PLAYLIST_ID']}")

    sp = get_spotify_client(config)
    try:
        _repush(sp, config, args, matched, desired_uris)
    except (RateLimitError, requests.exceptions.RequestException, SpotifyBaseException) as e:
        print(f"\nSpotify stopped accepting changes ({e}). Run repush again later; "
              "it only adds what the playlist still lacks.")
        sys.exit(1)


def _count_playlist_uris(sp: object, playlist_id: str) -> tuple[int, dict[str, int]]:
    """(entries, {uri: copies}) of the playlist as Spotify has it now.

    Local files (spotify:local:...) count as entries but not as URIs: the API
    cannot remove them, and they are never in the CSV.
    """
    entries = get_playlist_tracks(sp, playlist_id)
    counts: dict[str, int] = {}
    for t in entries:
        uri = (t or {}).get("uri") or ""
        if uri and not t.get("is_local") and not uri.startswith("spotify:local:"):
            counts[uri] = counts.get(uri, 0) + 1
    return len(entries), counts


def _repush(sp: object, config: dict[str, str], args: argparse.Namespace,
            matched: list[Track], desired_uris: list[str]) -> None:
    """The Spotify part of cmd_repush; exits 1 when tracks could not be added or removed."""
    playlist_id = config["SPOTIFY_PLAYLIST_ID"]
    # Fetch what's currently in the playlist so we can be idempotent.
    print("Reading current playlist contents...")
    entries, current_uri_counts = _count_playlist_uris(sp, playlist_id)
    print(f"Currently in playlist: {entries} entries ({len(current_uri_counts)} unique URIs)")

    replace_mode = getattr(args, "replace", False)
    wipe_failed = 0

    # If --replace OR there are duplicates from a previous non-idempotent run,
    # offer to clear the playlist first.
    has_dupes = any(c > 1 for c in current_uri_counts.values())
    if replace_mode or has_dupes:
        if has_dupes and not replace_mode:
            print(
                f"Detected duplicates in the playlist "
                f"({sum(current_uri_counts.values()) - len(current_uri_counts)} extras). "
                "Pass --replace to wipe the playlist first; otherwise idempotent add will leave duplicates as-is."
            )
        if replace_mode and current_uri_counts:
            print(f"--replace: removing all {len(current_uri_counts)} unique URIs from the playlist...")
            if args.dry_run:
                print(f"[DRY RUN] Would remove {len(current_uri_counts)} URIs and add {len(desired_uris)}")
                return
            removed = remove_tracks_from_playlist(sp, playlist_id, list(current_uri_counts))
            if removed < len(current_uri_counts):
                # Adding everything on top of what is left would double those
                # tracks: add only what the playlist lacks now
                wipe_failed = len(current_uri_counts) - removed
                print(f"{wipe_failed} track(s) could not be removed; adding only what the "
                      "playlist lacks now.")
                entries, current_uri_counts = _count_playlist_uris(sp, playlist_id)
            else:
                current_uri_counts = {}

    # Idempotent add: only push URIs that aren't already in the playlist
    already_present = set(desired_uris) & set(current_uri_counts)
    to_add = [u for u in desired_uris if u not in current_uri_counts]
    print(f"Already in playlist: {len(already_present)} URIs")
    print(f"To add:              {len(to_add)} URIs")

    added = 0
    if not to_add:
        print("\nPlaylist already contains every matched track. Nothing to do.")
    elif args.dry_run:
        print(f"\n[DRY RUN] Would add {len(to_add)} tracks. First 5:")
        for uri in to_add[:5]:
            t = next((t for t in matched if t.spotify_uri == uri), None)
            if t:
                print(f"  {t.title[:40]:40s} -- {t.artist[:30]:30s}  {uri}")
        return
    else:
        added = add_tracks_to_playlist(sp, playlist_id, to_add)
        print(f"\nDone! Added {added}/{len(to_add)} tracks to the Spotify playlist.")
        if added < len(to_add):
            print(f"  ({len(to_add) - added} failed - check the log for details, "
                  "then run repush again.)")
    if wipe_failed:
        print(f"Error: {wipe_failed} track(s) could not be removed, so duplicates may remain. "
              "Run 'repush --replace' again later.")
    if wipe_failed or added < len(to_add):
        sys.exit(1)


def cmd_export(args: argparse.Namespace) -> None:
    """Export the enriched CSV as portable JSON.

    Produces a structured JSON file that's easier to feed into other tools
    (jq, programmatic analysis, sharing) than the 48-column CSV. Each
    track becomes a JSON object with all enrichment fields.
    """
    setup_logging(args.verbose)
    ensure_dirs()

    if not ENRICHED_CSV.exists():
        print("Error: no enriched CSV found. Run sync first.")
        sys.exit(1)

    tracks = read_enriched_csv()
    print(f"Loaded {len(tracks)} tracks from enriched CSV")

    output_path = Path(args.output) if args.output else (ENRICHED_CSV.parent / "playlist_enriched.json")

    if args.dry_run:
        print(f"[DRY RUN] Would export {len(tracks)} tracks to {output_path}")
        return

    write_tracks_json(tracks, output_path)
    size_kb = output_path.stat().st_size / 1024
    print(f"Exported {len(tracks)} tracks to {output_path} ({size_kb:.1f} KB)")


def cmd_export_yt(args: argparse.Namespace) -> None:
    """Export a YT Music playlist, Liked Songs or the whole library to JSON + CSV."""
    from playlist_sync import yt_transfer

    setup_logging(args.verbose)
    config = load_config()
    require_ytmusic_config(config)
    auth_file = config["YTMUSIC_AUTH_FILE"]

    if getattr(args, "all", False):
        if args.dry_run:
            print("[DRY RUN] Would export Liked Songs and every playlist in your library")
            return
        if args.output:
            print("Note: --output is ignored with --all; each playlist gets its own file.")
        print("Exporting Liked Songs and every playlist in your library...")
        folder, written, failed = yt_transfer.export_library(auth_file)
        print(f"\nExported {written} playlist(s) to {folder}")
        if failed:
            print(f"Could not export {len(failed)}: {', '.join(failed)}")
            sys.exit(1)
        return

    raw = getattr(args, "playlist", None) or config["YTMUSIC_PLAYLIST_ID"]
    if yt_transfer.is_liked(raw):
        playlist_id = yt_transfer.LIKED_ID
    else:
        playlist_id = parse_ytmusic_playlist_id(raw)
        if not playlist_id:
            print("Error: say which playlist to export: --playlist <ID or link>, --playlist liked,")
            print("or --all (or choose a YT Music playlist with the setup wizard).")
            sys.exit(1)
    if args.dry_run:
        print(f"[DRY RUN] Would export YT Music playlist {playlist_id}")
        return
    try:
        json_path, csv_path, count = yt_transfer.export_playlist(auth_file, playlist_id, args.output)
    except LikedSongsAuthError as e:
        print(f"\n{e}\n")
        sys.exit(1)
    print(f"Exported {count} tracks:")
    print(f"  {json_path}")
    print(f"  {csv_path}")


def _print_video_links(video_ids: list[str]) -> None:
    """List videos an import could not add, so they can be checked in the browser."""
    for video_id in video_ids[:20]:
        print(f"  https://music.youtube.com/watch?v={video_id}")
    if len(video_ids) > 20:
        print(f"  ... and {len(video_ids) - 20} more")


def cmd_import_yt(args: argparse.Namespace) -> None:
    """Copy tracks from an export file or a YT Music playlist into a YT Music playlist."""
    from playlist_sync import yt_transfer

    setup_logging(args.verbose)
    config = load_config()
    require_ytmusic_config(config)
    auth_file = config["YTMUSIC_AUTH_FILE"]

    target_id = None
    if getattr(args, "to", None):
        target_id = yt_transfer.LIKED_ID if yt_transfer.is_liked(args.to) else \
            parse_ytmusic_playlist_id(args.to)
        if not target_id or target_id == yt_transfer.LIKED_ID:
            print("Error: --to must be one of your own YT Music playlists (ID or link).")
            sys.exit(1)

    try:
        title, video_ids, without_id = yt_transfer.collect_source(auth_file, args.source)
        print(f"Source: {title} - {len(video_ids)} tracks with a YouTube video ID")
        if without_id:
            print(f"  {without_id} row(s) have no YouTube video ID and are skipped "
                  "(e.g. tracks that came from Spotify).")
        summary = yt_transfer.import_to_playlist(
            auth_file, video_ids, target_id=target_id,
            new_name=getattr(args, "new_name", None) or title,
            privacy=getattr(args, "privacy", "private"), dry_run=args.dry_run,
        )
    except YTMusicUnavailable:
        raise  # dispatch explains it
    except (yt_transfer.TransferError, LikedSongsAuthError, RuntimeError) as e:
        print(f"Error: {e}")
        refused = getattr(e, "failed", [])
        if refused:
            print(f"Not added ({len(refused)}):")
            _print_video_links(refused)
        sys.exit(1)

    prefix = "[DRY RUN] Would add" if args.dry_run else "Added"
    added = summary["to_add"] if args.dry_run else summary["added"]
    print(f"{prefix} {added} track(s); {summary['already_there']} already in the playlist, "
          f"{summary['duplicates_in_source']} duplicate(s) in the source.")
    if summary["playlist_id"]:
        print(f"Playlist: https://music.youtube.com/playlist?list={summary['playlist_id']}")
    failed = summary["failed"]
    if failed:
        print(f"{len(failed)} track(s) could not be added (unavailable in your region or removed):")
        _print_video_links(failed)
        sys.exit(1)


def cmd_sync_likes(args: argparse.Namespace) -> None:
    """Mirror YT Music liked songs into the user's Spotify Liked Songs library.

    Uses the same 3-pass matcher as the playlist sync but operates on YT
    Music's implicit "LM" playlist and Spotify's `/me/library` endpoint
    (saved tracks). Maintains a separate snapshot under
    `data/snapshots/likes/` so likes-diff state never collides with
    playlist-diff state.

    Adds tracks newly liked on YT Music; removes tracks unliked on YT Music.
    A like whose save or unsave did not happen is kept out of (or in) the
    saved snapshot, so the next run sees it as added (or removed) again.
    """
    setup_logging(args.verbose)
    config = load_config()
    require_spotify_config(config, need_playlist=False)
    require_ytmusic_config(config)
    ensure_dirs()

    # Step 1: fetch current YTM likes
    print("Fetching YT Music liked songs...")
    try:
        current = fetch_liked_tracks(config["YTMUSIC_AUTH_FILE"])
    except LikedSongsAuthError as e:
        # Clear, actionable error instead of dumping a wall of JSON
        print(f"\n{e}\n")
        sys.exit(1)
    print(f"Fetched {len(current)} liked songs")

    # Step 2: load previous likes snapshot for diff
    previous = load_latest_likes_snapshot()
    diff = diff_tracks(current, previous)
    print(f"Likes diff: {diff.summary()}")

    # A sudden mass drop is far more likely an incomplete answer from YT Music
    # (a blank continuation page ends the fetch without an error) than a real
    # mass un-like; unsaving on it would empty Spotify Liked Songs
    held_back: list[Track] = []
    confirmed = getattr(args, "confirmed_fps", None)
    if previous and getattr(args, "force", False) and confirmed is not None:
        # The menu's yes covers the likes it listed, not whatever a second
        # (maybe also truncated) answer from YT Music lacks
        allowed = set(confirmed)
        held_back = [t for t in diff.removed if t.fingerprint not in allowed]
        diff.removed = [t for t in diff.removed if t.fingerprint in allowed]
        if held_back:
            print(f"WARNING: {len(held_back)} more like(s) are missing from YT Music's answer "
                  "than you confirmed; those are not unsaved.")
    elif (previous and not getattr(args, "force", False)
            and len(diff.removed) > max(MASS_UNSAVE_MIN, len(previous) * MASS_UNSAVE_SHARE)):
        held_back, diff.removed = diff.removed, []
        print(f"WARNING: {len(held_back)} of {len(previous)} likes are missing from YT Music's "
              "answer; nothing is unsaved on Spotify this time.")
        print(f"If you really un-liked them, run: {cli_command()} sync-likes --force")
    if held_back:
        args.held_back = len(held_back)  # lets the menu offer the --force run
        args.held_back_fps = [t.fingerprint for t in held_back]

    # Step 3: load existing likes-enriched data + main enriched CSV.
    # The main enriched CSV is reused as a match cache: if a track is
    # already matched in the playlist sync, we don't need to re-match it
    # for likes -- same Spotify URI applies.
    likes_existing = read_enriched_csv(LIKES_ENRICHED_CSV)
    likes_map: dict[str, Track] = {t.fingerprint: t for t in likes_existing}
    main_existing = read_enriched_csv()
    playlist_rows = {t.fingerprint: t for t in main_existing if t.has_spotify_match}
    fingerprint_to_uri: dict[str, str] = {}
    for t in likes_existing + main_existing:
        if t.has_spotify_match:
            fingerprint_to_uri[t.fingerprint] = t.spotify_uri
    # Unsaves use the URI sync-likes saved; the playlist's match is only a
    # fallback (it may be another release the user never liked on Spotify)
    unsave_uri: dict[str, str] = {}
    for t in main_existing + likes_existing:
        if t.has_spotify_match:
            unsave_uri[t.fingerprint] = t.spotify_uri

    def removal_uri(fp: str) -> str:
        row = likes_map.get(fp)
        return row.spotify_uri if row is not None and row.has_spotify_match \
            else unsave_uri.get(fp, "")

    # Likes without a row (0.7 kept only the last run's new likes, or a locked
    # CSV): record them, with the playlist's URI when known, so un-liking them
    # later is mirrored and --retry-unmatched can search the rest
    added_fps = {t.fingerprint for t in diff.added}
    recovered = [t for t in current if t.fingerprint not in added_fps
                 and t.fingerprint not in likes_map]
    for t in recovered:
        if t.fingerprint in playlist_rows:
            reuse_playlist_match(t, playlist_rows[t.fingerprint])
        likes_map[t.fingerprint] = t
    # Nothing records whether 0.7 saved them, so the ones with a known URI are
    # saved once (saving a saved track changes nothing)
    recovered_to_save = [t for t in recovered if t.spotify_uri]
    if recovered:
        print(f"Recorded {len(recovered)} earlier like(s) missing from {LIKES_ENRICHED_CSV.name}")

    # Earlier likes that never matched: reused for free once the playlist sync
    # matched them, searched again only with --retry-unmatched (quota)
    retry_now = getattr(args, "retry_unmatched", False)
    pending = [
        t for t in current
        if t.fingerprint not in added_fps
        and t.fingerprint in likes_map
        and not likes_map[t.fingerprint].has_spotify_match
        and (retry_now or t.fingerprint in fingerprint_to_uri)
    ]

    matched_likes: list[Track] = []
    unmatched_likes: list[Track] = []
    skipped: list[Track] = []
    not_done: set[str] = set()      # likes whose save did not happen: kept out of the snapshot
    unsave_kept: list[Track] = []   # un-likes whose unsave did not happen: kept in it
    problems: list[str] = []

    def persist() -> None:
        """Write likes_enriched.csv, likes_unmatched.csv and the snapshot (not for a dry run)."""
        if args.dry_run:
            return
        for t in matched_likes:
            if t.fingerprint not in not_done:
                mark_synced(t)
        for t in matched_likes + unmatched_likes + skipped:
            likes_map[t.fingerprint] = t
        # The CSV is cumulative: one row per current like (plus held-back and
        # not-yet-unsaved removals, whose URIs a later unsave needs), so an old
        # like's URI survives until the day it is un-liked
        keep = dict.fromkeys(t.fingerprint for t in current + held_back + unsave_kept)
        all_likes = [likes_map[fp] for fp in keep if fp in likes_map]
        written = True
        if all_likes or LIKES_ENRICHED_CSV.exists():
            written = write_enriched_csv(all_likes, path=LIKES_ENRICHED_CSV)
            if written:
                print(f"Likes enriched CSV updated: {LIKES_ENRICHED_CSV}")
        still_unmatched = [t for t in all_likes if not t.has_spotify_match and not t.skip_reason]
        if still_unmatched:
            write_unmatched_csv(still_unmatched, path=LIKES_UNMATCHED_CSV)
            print(f"Unmatched likes saved: {LIKES_UNMATCHED_CSV} ({len(still_unmatched)} total; "
                  f"retry with '{cli_command()} sync-likes --retry-unmatched')")
        else:
            remove_report(LIKES_UNMATCHED_CSV)
        if not written:
            # The real CSV lacks this run's new rows: leave the added likes out
            # of the snapshot so the next run handles them again. Removals that
            # were applied must still leave it, or a re-like would look unchanged.
            not_done.update(added_fps)
            problems.append(f"{LIKES_ENRICHED_CSV.name} is open in another program; "
                            "close it and sync likes again")
        snapshot = {t.fingerprint: t for t in current + held_back + unsave_kept
                    if t.fingerprint not in not_done}
        save_likes_snapshot(list(snapshot.values()))
        print("Likes snapshot updated.")

    if not diff.added and not diff.removed and not pending and not recovered_to_save:
        if recovered:
            persist()
        elif not args.dry_run:
            save_likes_snapshot(current + held_back)
        print("Nothing to do.")
        if problems:
            print(f"\nLikes sync finished with errors: {'; '.join(problems)}.")
            sys.exit(1)
        return

    # Step 4: classify added tracks -- already matched (URI known) vs needs-search
    sp = get_spotify_client(config)
    needs_search: list[Track] = []
    reused = 0
    for track in diff.added + pending + recovered_to_save:
        row = likes_map.get(track.fingerprint)
        if row is not None and row.has_spotify_match:
            # Matched before, its save did not happen: that row holds the real
            # method, confidence and ISRC, so it is saved again as it is
            matched_likes.append(row)
            reused += 1
        elif track.fingerprint in playlist_rows:
            matched_likes.append(
                reuse_playlist_match(track, playlist_rows[track.fingerprint]))
            reused += 1
        else:
            needs_search.append(track)

    if reused:
        print(f"Reused {reused} match(es) from existing enriched data")

    # Step 5: search Spotify for the rest. A failed search skips the track
    # (not "no match"); five in a row, a rate limit or Ctrl+C stop the loop,
    # and what matched so far is kept.
    stopped: BaseException | None = None
    if needs_search:
        searchable = []
        for t in needs_search:
            if t.platform == "ytmusic" and not t.album.strip():
                t.skip_reason = "no_album"
                skipped.append(t)
            else:
                searchable.append(t)
        if skipped:
            print(f"Skipped {len(skipped)} track(s) with no album metadata")

        print(f"\nMatching {len(searchable)} likes to Spotify...")
        failures_in_a_row = 0
        for track in tqdm(searchable, desc="Matching", unit="track"):
            try:
                result = match_track(sp, track)
            except SearchUnavailable as e:
                failures_in_a_row += 1
                logger.warning("Search failed for '%s': %s", track.title, e)
                if failures_in_a_row >= 5:
                    stopped = e
                    break
                continue
            except (RateLimitError, KeyboardInterrupt) as e:
                stopped = e
                break
            failures_in_a_row = 0
            track.match_attempted = True
            if result.matched:
                matched_likes.append(apply_match_to_track(track, result))
                # Matched is not saved yet: persist() stamps the ones Spotify took
                track.first_synced = track.last_synced = ""
            else:
                unmatched_likes.append(track)
        # Added likes left unsearched stay out of the snapshot: the next run
        # sees them as added again
        not_done |= {t.fingerprint for t in searchable
                     if not t.match_attempted and t.fingerprint in added_fps}
        kept = "dry run, nothing was saved" if args.dry_run else "the matches so far are kept"
        if isinstance(stopped, RateLimitError):
            print(f"\nRate limited by Spotify ({kept}). "
                  f"Wait ~{stopped.retry_after / 3600:.1f}h and re-run.")
        elif isinstance(stopped, SearchUnavailable):
            print(f"\nSpotify is not answering searches: {stopped} ({kept}). Re-run later.")
        elif stopped is not None:
            print(f"\nStopped ({kept}). Re-run any time to continue.")

    # Steps 6-7: save new likes, unsave un-likes. After a rate limit or a
    # Spotify outage every call would fail, so nothing is written to Spotify;
    # after Ctrl+C the matches are still saved, but no un-like is applied.
    write_to_spotify = stopped is None or isinstance(stopped, KeyboardInterrupt)
    removals = diff.removed if stopped is None else []
    if stopped is not None:
        unsave_kept.extend(diff.removed)  # applied by the next run

    def write_spotify() -> None:
        """Steps 6-7: save new likes, unsave un-likes (raises on a long rate limit or network error)."""
        # Step 6: push to Spotify saved tracks
        uris = list(dict.fromkeys(t.spotify_uri for t in matched_likes))
        if uris:
            failed: list[str] = []
            added = add_saved_tracks(sp, [u.split(":")[-1] for u in uris],
                                     dry_run=args.dry_run, failed=failed)
            action = "[DRY RUN] Would save" if args.dry_run else "Saved"
            print(f"{action} {added} tracks to Spotify Liked Songs")
            if failed:
                lost = set(failed)
                not_done.update(t.fingerprint for t in matched_likes
                                if t.spotify_uri.split(":")[-1] in lost)
                problems.append(f"{len(lost)} track(s) could not be saved to Liked Songs")

        # Step 7: remove tracks unliked on YTM. An un-like with no known URI is
        # searched once; a URI another current like still maps to stays saved.
        if removals:
            still_wanted = {t.spotify_uri for t in matched_likes}
            for t in current + held_back:
                uri = removal_uri(t.fingerprint) or fingerprint_to_uri.get(t.fingerprint, "")
                if uri:
                    still_wanted.add(uri)
            by_uri: dict[str, list[Track]] = {}
            no_match = 0
            for t in removals:
                uri = removal_uri(t.fingerprint)
                row = likes_map.get(t.fingerprint)
                if not uri and (row is not None and (row.match_attempted or row.skip_reason)
                                or t.platform == "ytmusic" and not t.album.strip()):
                    # Searched before without a match, or never searchable (no
                    # album): nothing was saved, so nothing may be unsaved
                    no_match += 1
                    continue
                if not uri:
                    try:
                        result = match_track(sp, t)
                    except SearchUnavailable as e:
                        logger.warning("Search failed for un-liked '%s': %s", t.title, e)
                        unsave_kept.append(t)  # searched again next run
                        continue
                    uri = result.spotify_uri if result.matched else ""
                if uri:
                    by_uri.setdefault(uri, []).append(t)
                else:
                    no_match += 1
            if no_match:
                print(f"  ({no_match} unliked on YTM but no Spotify match -- skipping)")
            kept = [u for u in by_uri if u in still_wanted]
            if kept:
                print(f"Kept on Spotify: {len(kept)} track(s) another liked entry still matches.")
            remove_uris = [u for u in by_uri if u not in still_wanted]
            if remove_uris:
                failed = []
                removed = remove_saved_tracks(sp, [u.split(":")[-1] for u in remove_uris],
                                              dry_run=args.dry_run, failed=failed)
                action = "[DRY RUN] Would unsave" if args.dry_run else "Unsaved"
                print(f"{action} {removed} tracks from Spotify Liked Songs")
                if failed:
                    lost = set(failed)
                    unsave_kept.extend(t for u in remove_uris if u.split(":")[-1] in lost
                                       for t in by_uri[u])
                    problems.append(f"{len(lost)} track(s) could not be unsaved")

    if not write_to_spotify:
        not_done |= {t.fingerprint for t in matched_likes}
    else:
        try:
            write_spotify()
        except (RateLimitError, requests.exceptions.RequestException, SpotifyBaseException,
                KeyboardInterrupt) as e:
            # Which batches went through is unknown: retry them all (saves and
            # unsaves are idempotent)
            not_done |= {t.fingerprint for t in matched_likes}
            unsave_kept.extend(removals)
            if isinstance(e, KeyboardInterrupt):
                stopped = e
                print("\nStopped. The matches so far are kept; re-run any time to continue.")
            else:
                print(f"\nSpotify stopped accepting changes ({e}).")
                problems.append("Spotify stopped accepting changes")

    # Step 8: persist likes_enriched.csv + snapshot
    persist()

    print("\n--- Likes Sync Summary ---")
    print(f"  Total YTM likes: {len(current)}")
    print(f"  Newly added:     {len(diff.added)}")
    print(f"  Newly removed:   {len(diff.removed)}")
    print(f"  Retried:         {len(pending)}")
    print(f"  Matched:         {len(matched_likes)}")
    print(f"  Unmatched:       {len(unmatched_likes)}")
    if problems and not args.dry_run:
        # Exit 1 lets cron/Jenkins notice; the menu catches SystemExit
        print(f"\nLikes sync finished with errors: {'; '.join(problems)}.")
        print("They are kept for the next run: sync likes again later.")
        sys.exit(1)
    if stopped is None:
        print("\nLikes sync complete!")


def cmd_status(args: argparse.Namespace) -> None:
    """Show sync statistics."""
    setup_logging(args.verbose)
    config = load_config()
    ensure_dirs()

    print("=== Playlist Sync Status ===\n")
    print(f"Settings:      {PROJECT_ROOT}")

    # Source CSV
    source = get_source_csv(config)
    if source is None:
        print("Source CSV:    not configured (optional; set it with the setup wizard)")
    elif not source.is_file():
        print(f"Source CSV:    SOURCE_CSV is set, but there is no file at {source}")
    else:
        try:
            tracks = read_source_csv(source)
        except CsvFormatError as e:
            print(f"Source CSV:    cannot read it ({e})")
        else:
            print(f"Source CSV:    {len(tracks)} tracks ({source.name})")

    # Enriched CSV
    if ENRICHED_CSV.exists():
        enriched = read_enriched_csv()
        matched = [t for t in enriched if t.has_spotify_match]
        print(f"Enriched CSV: {len(enriched)} tracks ({len(matched)} matched to Spotify)")

        if enriched:
            match_rate = len(matched) / len(enriched) * 100
            print(f"Match rate:   {match_rate:.1f}%")

            methods: dict[str, int] = {}
            for t in matched:
                m = t.match_method or "unknown"
                methods[m] = methods.get(m, 0) + 1
            if methods:
                print("Match methods:")
                for method, count in sorted(methods.items(), key=lambda x: -x[1]):
                    print(f"  {method}: {count}")
    else:
        print("Enriched CSV: not yet created")

    # Unmatched
    if UNMATCHED_CSV.exists():
        try:
            print(f"Unmatched:    {len(read_source_csv(UNMATCHED_CSV))} tracks")
        except CsvFormatError as e:  # saved again by a spreadsheet
            print(f"Unmatched:    cannot read it ({e})")

    # Snapshots
    snapshots = sorted(SNAPSHOTS_DIR.glob("snapshot_*.json"))
    if snapshots:
        print(f"Snapshots:    {len(snapshots)} (latest: {snapshots[-1].name})")
    else:
        print("Snapshots:    none")


# ── CLI parser ──────────────────────────────────────────────────────

def _track_limit(text: str) -> int:
    """argparse type of --limit; a negative number used to skip the last tracks instead."""
    if not text.isdigit():
        raise argparse.ArgumentTypeError(f"{text!r} is not a number of tracks (0 = no limit)")
    return int(text)


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser."""
    parser = argparse.ArgumentParser(
        # The command the user actually typed: ytmusic-sync, or the repo script in a clone
        prog=cli_command(),
        description="YT Music -> Spotify playlist sync with metadata enrichment",
    )
    parser.add_argument("--verbose", "-v", action="store_true", help="Enable debug logging")
    parser.add_argument(
        "--version", action="version", version=f"ytmusic-to-spotify-sync {__version__}",
    )

    sub = parser.add_subparsers(dest="command", help="Available commands")

    sub.add_parser(
        "setup", help="Guided setup: YT Music login, both playlists, Spotify and Last.fm keys",
    )
    sub.add_parser("setup-ytmusic", help="Only the YT Music login step of the setup wizard")

    p_import = sub.add_parser("import-csv", help="Bootstrap from existing CSV export")
    p_import.add_argument("--csv", help="Path to CSV file")
    p_import.add_argument("--dry-run", action="store_true", help="Preview without writing")
    p_import.add_argument(
        "--force", action="store_true",
        help="Replace existing sync data (it is moved to data/archive/ first)",
    )

    p_snap = sub.add_parser("snapshot", help="Snapshot current YT Music playlist")
    p_snap.add_argument("--dry-run", action="store_true", help="Preview without writing")

    sub.add_parser("diff", help="Show changes since last snapshot")

    p_sync = sub.add_parser("sync", help="Full sync: diff -> match -> Spotify push")
    p_sync.add_argument("--dry-run", action="store_true", help="Preview without pushing")
    p_sync.add_argument(
        "--from-csv", nargs="?", const="default",
        help="Sync from CSV instead of YT Music API",
    )
    p_sync.add_argument(
        "--limit", type=_track_limit, default=None, metavar="N",
        help="Max new tracks to match per run, to stay within Spotify's daily API quota "
             "(0 = no limit)",
    )
    p_sync.add_argument(
        "--retry-unmatched", action="store_true",
        help="Also retry tracks that previously failed matching (default: skip them)",
    )

    p_retry = sub.add_parser("retry-unmatched", help="Re-attempt matching for unmatched tracks")
    p_retry.add_argument("--dry-run", action="store_true", help="Preview without pushing")

    p_lastfm = sub.add_parser("lastfm", help="Enrich matched tracks with Last.fm data")
    p_lastfm.add_argument("--dry-run", action="store_true", help="Preview without writing")
    p_lastfm.add_argument(
        "--retry-missing", action="store_true",
        help="Also retry tracks already marked attempted that still have no Last.fm data "
             "(one-off fix for CSVs enriched before 0.8.0)",
    )

    p_classify = sub.add_parser("classify", help="Derive primary_genre and mood from existing tags (no API calls)")
    p_classify.add_argument("--dry-run", action="store_true", help="Preview without writing")
    p_classify.add_argument("--force", action="store_true", help="Re-classify even tracks that already have values")

    p_export = sub.add_parser("export", help="Export the enriched CSV as portable JSON")
    p_export.add_argument("--output", "-o", help="Output JSON path (default: data/playlist_enriched.json)")
    p_export.add_argument("--dry-run", action="store_true", help="Preview without writing")

    p_repush = sub.add_parser("repush", help="Re-push all matched URIs to the current Spotify playlist (use after recreating the playlist)")
    p_repush.add_argument("--dry-run", action="store_true", help="Preview without writing")
    p_repush.add_argument("--replace", action="store_true", help="Wipe the playlist completely before adding (use to clean up duplicates)")

    p_likes = sub.add_parser("sync-likes", help="Mirror YT Music liked songs to Spotify Liked Songs")
    p_likes.add_argument("--dry-run", action="store_true", help="Preview without writing")
    p_likes.add_argument(
        "--retry-unmatched", action="store_true",
        help="Also search again for likes that previously failed matching",
    )
    p_likes.add_argument(
        "--force", action="store_true",
        help="Unsave even when a large share of the likes disappeared at once",
    )

    p_xyt = sub.add_parser(
        "export-yt",
        help="Export a YT Music playlist or Liked Songs to JSON + CSV (no Spotify needed)",
    )
    p_xyt.add_argument(
        "--playlist", "-p",
        help="Playlist ID or link, or 'liked' for Liked Songs (default: YTMUSIC_PLAYLIST_ID)",
    )
    p_xyt.add_argument("--all", action="store_true",
                       help="Export Liked Songs and every playlist in your library")
    p_xyt.add_argument("--output", "-o", help="Output .json path (a .csv is written next to it)")
    p_xyt.add_argument("--dry-run", action="store_true", help="Preview without writing")

    p_iyt = sub.add_parser(
        "import-yt",
        help="Copy tracks from an export file or a YT Music playlist into a YT Music playlist",
    )
    p_iyt.add_argument(
        "source",
        help="Export file (.json/.csv) or a YT Music playlist ID/link ('liked' for Liked Songs)",
    )
    target = p_iyt.add_mutually_exclusive_group()
    target.add_argument("--to", help="One of your playlists (ID or link); missing tracks are added")
    target.add_argument("--new-name", help="Create a new playlist with this name (default: source name)")
    p_iyt.add_argument("--privacy", choices=["private", "unlisted", "public"], default="private",
                       help="Visibility of a new playlist (default: private)")
    p_iyt.add_argument("--dry-run", action="store_true", help="Preview without writing")

    sub.add_parser("status", help="Show sync statistics")

    return parser


def dispatch(args: argparse.Namespace) -> None:
    """Route to the correct command handler."""
    commands = {
        "setup": cmd_setup,
        "setup-ytmusic": cmd_setup_ytmusic,
        "import-csv": cmd_import_csv,
        "snapshot": cmd_snapshot,
        "diff": cmd_diff,
        "sync": cmd_sync,
        "retry-unmatched": cmd_retry_unmatched,
        "lastfm": cmd_lastfm,
        "classify": cmd_classify,
        "export": cmd_export,
        "sync-likes": cmd_sync_likes,
        "export-yt": cmd_export_yt,
        "import-yt": cmd_import_yt,
        "repush": cmd_repush,
        "status": cmd_status,
    }
    handler = commands.get(args.command)
    if handler:
        try:
            handler(args)
        except CsvFormatError as e:
            # A hand-made or Excel-saved CSV: name the cell instead of a traceback
            print(f"Error: {e}")
            print("Fix that cell and run the command again (duration is seconds or m:ss).")
            sys.exit(1)
        except SpotifyBaseException as e:
            # Usually a failed token refresh (SpotifyOauthError) or an answer no
            # command handled: a clear message for cron instead of a traceback
            logger.debug("Spotify error in %s", args.command, exc_info=True)
            from playlist_sync import config as settings
            print(f"Error: Spotify refused the request ({e}).")
            print("Try again later. If it keeps failing, log in to Spotify again: delete "
                  f"{settings.SPOTIFY_TOKEN_CACHE}, then run the command again and approve "
                  "the login in the browser.")
            sys.exit(1)
        except YTMusicUnavailable as e:
            logger.debug("YT Music error in %s: %s", args.command, e)
            print(f"Error: {e}.")
            print("Try again later. If it keeps failing, the login has probably expired, or the "
                  "playlist is private or gone.")
            print(f"Log in to YT Music again with: {cli_command()} setup-ytmusic")
            sys.exit(1)
        except requests.exceptions.RequestException as e:
            logger.debug("Connection error in %s", args.command, exc_info=True)
            print(f"Error: could not reach Spotify ({e}). Try again later.")
            sys.exit(1)
        except OSError as e:
            # A full disk, no permission, a folder where a file should be
            logger.debug("%s failed", args.command, exc_info=True)
            print(f"Error: {e}")
            sys.exit(1)
        except Exception:
            # A bug: the console shows the traceback, an unattended run needs it in the log
            logger.debug("%s failed", args.command, exc_info=True)
            raise


def main() -> None:
    """CLI entry point."""
    # Redirected output on Windows uses a legacy code page; a Cyrillic or emoji
    # title must print as '?' rather than abort a backup halfway
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    parser = build_parser()
    args = parser.parse_args()

    legacy = find_legacy_home()
    if legacy and args.command not in (None, "setup"):
        print(f"Note: settings from an older version were found in {legacy}.")
        print(f"Copy them into the new settings folder with: {cli_command()} setup")

    if not args.command:
        # No subcommand given -- show interactive menu (imported lazily: menu imports cli)
        from playlist_sync.menu import interactive_menu
        interactive_menu()
    else:
        try:
            dispatch(args)
        except KeyboardInterrupt:
            print("\nStopped.")
            sys.exit(130)

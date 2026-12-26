"""
Offline regression tests for the sync-engine fixes (B-15, MS-M-4, ME-M-3, MS-M-2, B-12).
Author: David Malko
Date: 2026-10-21
Version: 0.8.0

Reuses the FakeWorld harness from test_sync.py: a fake YT Music playlist and a
Spotify playlist that records every add and remove.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pandas as pd
import pytest
import requests
import spotipy
from spotipy.exceptions import SpotifyOauthError

from playlist_sync import cli, matcher
from playlist_sync import config as cfg
from playlist_sync.csv_manager import read_enriched_csv
from playlist_sync.models import MatchResult, Track
from playlist_sync.spotify_client import RateLimitError
from tests.test_sync import YT_ID, FakeWorld, sync, yt_track

URI = "spotify:track:vid{:08d}".format


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch, home: Path) -> FakeWorld:
    return FakeWorld(monkeypatch, home)


def run(command: str, **options: object) -> None:
    args = argparse.Namespace(command=command, verbose=False, dry_run=False)
    for key, value in options.items():
        setattr(args, key, value)
    cli.dispatch(args)


# -- B-15: summary counts ------------------------------------------------------

def test_limited_sync_reports_the_tracks_still_pending(world: FakeWorld, capsys) -> None:
    world.yt = [yt_track(n) for n in range(1, 5)]
    sync(limit=2)
    out = capsys.readouterr().out
    assert "Already matched: 0" in out and "Newly matched:   2" in out
    assert "Partial sync complete. 2 tracks still need matching." in out
    assert "Sync complete!" not in out
    sync(limit=2)
    out = capsys.readouterr().out
    assert "Already matched: 2" in out and "Newly matched:   2" in out
    assert "Sync complete!" in out


def test_debug_stats_count_each_match_once(world: FakeWorld) -> None:
    sync()
    stats = json.loads((cfg.DEBUG_DIR / "latest.json").read_text(encoding="utf-8"))
    assert stats["totals"]["already_matched"] == 0
    assert stats["totals"]["newly_matched"] == 5
    assert stats["match"]["rate_pct"] == 100.0


# -- MS-M-4: removals survive 'snapshot' ---------------------------------------

def test_snapshot_command_does_not_swallow_a_removal(world: FakeWorld) -> None:
    sync()
    world.yt = world.yt[1:]  # song 1 deleted on YT Music, then 'snapshot' runs
    run("snapshot")
    sync()
    assert world.removed == [URI(1)]
    assert URI(1) not in world.playlist


def test_source_switch_after_snapshot_still_removes_nothing(world: FakeWorld) -> None:
    sync()
    # A hand edit of .env (or the CLI) switches the source, then 'snapshot' runs:
    # the snapshot is now of the new playlist, the CSV still of the old one
    cfg.save_setting("YTMUSIC_PLAYLIST_ID", "PLanotherPlaylist123")
    world.yt = [yt_track(n) for n in range(11, 14)]
    run("snapshot")
    sync()
    assert world.removed == []
    assert all(URI(n) in world.playlist for n in range(1, 6))
    world.yt = world.yt[1:]  # removals on the new source work from its second sync on
    sync()
    assert world.removed == [URI(11)]


def test_switching_back_to_the_synced_source_still_removes(world: FakeWorld) -> None:
    sync()
    cfg.save_setting("YTMUSIC_PLAYLIST_ID", "PLanotherPlaylist123")
    run("snapshot")  # snapshot of another playlist; the CSV still belongs to the first
    cfg.save_setting("YTMUSIC_PLAYLIST_ID", YT_ID)
    world.yt = world.yt[1:]
    sync()
    assert world.removed == [URI(1)]


# -- ME-M-3: two YT entries, one Spotify track ----------------------------------

def shared_match(sp: object, track: Track) -> MatchResult:
    uri = "spotify:track:SHARED" if track.track_id in ("vid00000001", "vid00000002") \
        else URI(int(track.track_id[3:]))
    return MatchResult(source_track=track, spotify_uri=uri, method="isrc", confidence=1.0)


def test_shared_spotify_track_is_added_once_and_kept(world: FakeWorld, monkeypatch) -> None:
    monkeypatch.setattr(cli, "match_track", shared_match)
    sync()
    assert world.playlist.count("spotify:track:SHARED") == 1
    world.yt = [t for t in world.yt if t.track_id != "vid00000001"]
    sync()
    assert "spotify:track:SHARED" in world.playlist  # entry 2 still on YT Music
    world.yt = [t for t in world.yt if t.track_id != "vid00000002"]
    sync()
    assert "spotify:track:SHARED" not in world.playlist


def test_new_match_already_in_playlist_is_not_added_again(world: FakeWorld) -> None:
    world.playlist = [URI(3)]  # added by hand earlier
    sync()
    assert world.playlist.count(URI(3)) == 1 and len(world.playlist) == 5


# -- MS-M-2 / ME-M-2: fail early, fail loudly -----------------------------------

@pytest.mark.parametrize("status", [403, 404])
def test_unreachable_playlist_stops_before_any_search(world: FakeWorld, status: int) -> None:
    world.playlist_error = status
    with pytest.raises(SystemExit) as stop:
        sync()
    assert stop.value.code == 1 and world.match_calls == 0


def test_read_only_playlist_stops_before_any_search(world: FakeWorld) -> None:
    world.can_edit = False
    with pytest.raises(SystemExit):
        sync()
    assert world.match_calls == 0


def test_failed_push_exits_non_zero_and_the_next_sync_adds_it(world: FakeWorld,
                                                              monkeypatch) -> None:
    monkeypatch.setattr(cli, "add_tracks_to_playlist", lambda sp, pid, uris, dry_run=False: 0)
    with pytest.raises(SystemExit) as stop:
        sync()
    assert stop.value.code == 1
    monkeypatch.setattr(cli, "add_tracks_to_playlist", world._add)
    sync()
    assert sorted(world.playlist) == [URI(n) for n in range(1, 6)]


def test_failed_removal_exits_non_zero_and_is_retried(world: FakeWorld, monkeypatch) -> None:
    sync()
    world.yt = world.yt[1:]
    monkeypatch.setattr(cli, "remove_tracks_from_playlist",
                        lambda sp, pid, uris, dry_run=False: 0)
    with pytest.raises(SystemExit):
        sync()
    assert any(t.track_id == "vid00000001" for t in read_enriched_csv())  # URI kept
    monkeypatch.setattr(cli, "remove_tracks_from_playlist", world._remove)
    sync()
    assert URI(1) not in world.playlist


def test_retry_unmatched_push_failure_is_pushed_by_the_next_sync(world: FakeWorld,
                                                                  monkeypatch) -> None:
    monkeypatch.setattr(cli, "match_track", lambda sp, t: MatchResult(source_track=t))
    sync()
    monkeypatch.setattr(cli, "match_track", world._match)
    monkeypatch.setattr(cli, "add_tracks_to_playlist", lambda sp, pid, uris, dry_run=False: 0)
    with pytest.raises(SystemExit) as stop:
        run("retry-unmatched")
    assert stop.value.code == 1
    monkeypatch.setattr(cli, "add_tracks_to_playlist", world._add)
    sync()
    assert sorted(world.playlist) == [URI(n) for n in range(1, 6)]


def test_retry_unmatched_keeps_duration_and_lastfm_data(world: FakeWorld, monkeypatch) -> None:
    monkeypatch.setattr(cli, "match_track", lambda sp, t: MatchResult(source_track=t))
    sync()
    seen: list[float] = []

    def match(sp: object, track: Track) -> MatchResult:
        seen.append(track.duration)
        return world._match(sp, track)
    monkeypatch.setattr(cli, "match_track", match)
    run("retry-unmatched")
    assert seen == [200.0] * 5  # unmatched.csv has no duration column


# -- B-12: matcher guards -------------------------------------------------------

def cand(name: str, artists: list[str], seconds: float) -> dict:
    return {"name": name, "artists": [{"name": a, "id": "x"} for a in artists],
            "duration_ms": int(seconds * 1000), "uri": f"spotify:track:{name}{artists[0]}",
            "external_urls": {}, "album": {}}


def best(track: Track, candidates: list[dict], monkeypatch) -> MatchResult:
    monkeypatch.setattr(matcher, "search_track", lambda sp, q, limit=10: candidates)
    return matcher.match_track(None, track)


@pytest.mark.parametrize("candidate", [
    cand("Hello", ["Lionel Richie"], 250),        # same title, other artist, 45 s off
    cand("Other Tune", ["Adele"], 295),          # same artist, other song
    cand("Hello", ["Adele"], 340),                # right song, wrong (extended) version
    cand("Hello, Goodbye", ["The Beatles"], 295),  # longer title, other artist
])
def test_matcher_rejects_wrong_candidates(candidate: dict, monkeypatch) -> None:
    track = Track(title="Hello", artist="Adele", duration=295.0, platform="ytmusic")
    assert not best(track, [candidate], monkeypatch).matched


@pytest.mark.parametrize("track,candidate", [
    (Track(title="Numb", artist="Linkin Park", duration=187.0),
     cand("Numb", ["Linkin Park"], 185)),
    (Track(title="Song", artist="Band", duration=200.0),
     cand("Song - 2015 Remaster", ["Band"], 201)),
    (Track(title="Song", artist="Band", duration=200.0),
     cand("Song - Live - 2009", ["Band"], 204)),
    (Track(title="Song (2011 Remaster)", artist="Band", duration=200.0),
     cand("Song - Remastered 2011", ["Band"], 200)),
    (Track(title="Song", artist="Band", duration=200.0),
     cand("Song (Remastered)", ["Band"], 200)),
    (Track(title="Get Lucky", artist="Daft Punk, Pharrell Williams, Nile Rodgers",
           duration=248.0), cand("Get Lucky", ["Daft Punk"], 248)),
    (Track(title="Gruppa krovi", artist="KINO", duration=285.0),
     cand("Gruppa krovi", ["Kino"], 286)),
    (Track(title="Hello", artist="Adele", duration=0.0),   # duration unknown (CSV source)
     cand("Hello", ["Adele"], 295)),
])
def test_matcher_keeps_right_candidates(track: Track, candidate: dict, monkeypatch) -> None:
    assert best(track, [candidate], monkeypatch).matched


def test_transliterated_artist_matches_but_goes_to_review(monkeypatch) -> None:
    track = Track(title="Khochesh", artist="Zemfira Ramazanova", duration=230.0)
    result = best(track, [cand("Khochesh", ["Земфира"], 231)], monkeypatch)
    assert result.matched and result.confidence < cfg.REVIEW_CONFIDENCE


def test_low_confidence_matches_are_listed_in_review_csv(world: FakeWorld, monkeypatch) -> None:
    def match(sp: object, track: Track) -> MatchResult:
        confidence = 0.6 if track.track_id == "vid00000002" else 0.95
        return MatchResult(source_track=track, spotify_uri=URI(int(track.track_id[3:])),
                           method="relaxed", confidence=confidence)
    monkeypatch.setattr(cli, "match_track", match)
    sync()
    review = pd.read_csv(cfg.REVIEW_CSV, encoding="utf-8-sig", dtype=str)
    assert list(review["trackId"]) == ["vid00000002"]
    world.yt = [t for t in world.yt if t.track_id != "vid00000002"]
    sync()
    assert not cfg.REVIEW_CSV.exists()


def test_same_duration_cover_by_another_latin_artist_is_rejected(monkeypatch) -> None:
    # A low artist similarity is let through only for another alphabet; two
    # different Latin names are two different artists
    track = Track(title="Yesterday", artist="The Beatles", duration=125.0)
    assert not best(track, [cand("Yesterday", ["Boyz II Men"], 123)], monkeypatch).matched


@pytest.mark.parametrize("title,name", [
    ("Song", "Song - Extended Remix"),
    ("Song", "Song (Part 2)"),
])
def test_match_found_only_without_the_version_suffix_goes_to_review(
        title: str, name: str, monkeypatch) -> None:
    track = Track(title=title, artist="Band", duration=200.0)
    result = best(track, [cand(name, ["Band"], 203)], monkeypatch)
    assert result.matched and result.confidence < cfg.REVIEW_CONFIDENCE


@pytest.mark.parametrize("title,name", [
    ("Yellow (Live)", "Yellow"),
    ("Believer (Remix)", "Believer"),
    ("Nothing Else Matters (Part 2)", "Nothing Else Matters"),
    ("Nothing Else Matters", "Nothing Else Matters - Live"),
    ("Wonderwall (Acoustic Version)", "Wonderwall - Remastered"),
    ("Symphony No. 5 - I. Allegro", "Symphony No. 5 - II. Andante"),
])
def test_another_version_goes_to_review_whatever_the_title_length(
        title: str, name: str, monkeypatch) -> None:
    track = Track(title=title, artist="Band", duration=200.0)
    result = best(track, [cand(name, ["Band"], 203)], monkeypatch)
    assert result.matched and result.confidence < cfg.REVIEW_CONFIDENCE


@pytest.mark.parametrize("title,name", [
    ("Nothing Else Matters (Live)", "Nothing Else Matters - Live"),
    ("Nothing Else Matters (Live)", "Nothing Else Matters (Live) - Remastered 2021"),
    ("Wonderwall (Remastered)", "Wonderwall - 2014 Remaster"),
    ("Don't You (Forget About Me)", "Don't You (Forget About Me) - Remastered 2001"),
    ("Band - Nothing Else Matters", "Nothing Else Matters"),  # an artist prefix, no version
])
def test_the_same_version_on_both_sides_is_not_sent_to_review(
        title: str, name: str, monkeypatch) -> None:
    track = Track(title=title, artist="Band", duration=200.0)
    result = best(track, [cand(name, ["Band"], 201)], monkeypatch)
    assert result.matched and result.confidence >= cfg.REVIEW_CONFIDENCE


def test_remaster_suffix_is_not_sent_to_review(monkeypatch) -> None:
    track = Track(title="Song", artist="Band", duration=200.0)
    result = best(track, [cand("Song - 2015 Remaster", ["Band"], 201)], monkeypatch)
    assert result.matched and result.confidence >= cfg.REVIEW_CONFIDENCE


# -- #29: a report file open in Excel -------------------------------------------

def test_open_review_csv_does_not_crash_the_sync(world: FakeWorld, monkeypatch, capsys) -> None:
    cfg.REVIEW_CSV.parent.mkdir(parents=True, exist_ok=True)
    cfg.REVIEW_CSV.write_text("stale\n", encoding="utf-8")
    real_unlink = Path.unlink

    def locked(self: Path, missing_ok: bool = False) -> None:
        if self.name == "review.csv":
            raise PermissionError(32, "being used by another process")
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", locked)
    sync()  # no low-confidence match: review.csv is due for deletion
    out = capsys.readouterr().out
    assert "review.csv is open in another program" in out and "Sync complete!" in out
    assert (cfg.SNAPSHOTS_DIR / "latest.json").exists()


# -- #6 / #8 / #9 / #15: repush --------------------------------------------------

def test_repush_adds_a_shared_spotify_track_once(world: FakeWorld, monkeypatch) -> None:
    monkeypatch.setattr(cli, "match_track", shared_match)
    sync()
    world.playlist = []  # the user recreated the Spotify playlist
    run("repush", replace=False)
    assert world.playlist.count("spotify:track:SHARED") == 1 and len(world.playlist) == 4


def test_repush_replace_adds_nothing_when_the_wipe_failed(world: FakeWorld, monkeypatch) -> None:
    sync()
    world.playlist += [URI(1), URI(2)]  # duplicates to clean
    monkeypatch.setattr(cli, "remove_tracks_from_playlist",
                        lambda sp, pid, uris, dry_run=False: len(uris) - 2)
    with pytest.raises(SystemExit) as stop:
        run("repush", replace=True)
    assert stop.value.code == 1 and len(world.playlist) == 7  # nothing added on top


def test_repush_exits_1_when_tracks_could_not_be_added(world: FakeWorld, monkeypatch) -> None:
    sync()
    world.playlist = []
    monkeypatch.setattr(cli, "add_tracks_to_playlist", lambda sp, pid, uris, dry_run=False: 0)
    with pytest.raises(SystemExit) as stop:
        run("repush", replace=False)
    assert stop.value.code == 1


def test_repush_rate_limit_is_a_clean_exit_1(world: FakeWorld, capsys) -> None:
    sync()
    world.playlist = []
    world.push_error = RateLimitError(7200)
    with pytest.raises(SystemExit) as stop:
        run("repush", replace=False)
    assert stop.value.code == 1 and "Run repush again later" in capsys.readouterr().out


# -- #19: a failed token refresh -------------------------------------------------

def test_token_refresh_failure_is_a_clean_exit_1(world: FakeWorld, monkeypatch, capsys) -> None:
    def refuse(config: dict) -> object:
        raise SpotifyOauthError("error: server_error")
    monkeypatch.setattr(cli, "get_spotify_client", refuse)
    with pytest.raises(SystemExit) as stop:
        sync()
    assert stop.value.code == 1 and "log in to Spotify again" in capsys.readouterr().out


# -- #2 / #13 / #35: a failed final push or removal exits 1 ----------------------

@pytest.mark.parametrize("error", [requests.exceptions.ConnectionError("reset"),
                                   spotipy.SpotifyException(502, -1, "bad gateway")])
def test_network_error_on_the_push_exits_1_and_keeps_the_matches(world: FakeWorld,
                                                                   error) -> None:
    world.push_error = error
    with pytest.raises(SystemExit) as stop:
        sync()
    assert stop.value.code == 1 and len(read_enriched_csv()) == 5
    world.push_error = None
    sync()
    assert sorted(world.playlist) == [URI(n) for n in range(1, 6)]


def test_network_error_on_the_removal_exits_1_and_is_retried(world: FakeWorld,
                                                              monkeypatch) -> None:
    sync()
    world.yt = world.yt[1:]

    def unreachable(sp, pid, uris, dry_run=False):
        raise requests.exceptions.ReadTimeout("read timed out")
    monkeypatch.setattr(cli, "remove_tracks_from_playlist", unreachable)
    with pytest.raises(SystemExit) as stop:
        sync()
    assert stop.value.code == 1
    monkeypatch.setattr(cli, "remove_tracks_from_playlist", world._remove)
    sync()
    assert URI(1) not in world.playlist


# -- #3 / #14: Ctrl+C, then the push fails too ------------------------------------

def test_ctrl_c_then_a_failed_push_still_saves_progress(world: FakeWorld, capsys) -> None:
    world.fail_on_match, world.fail_with = 4, KeyboardInterrupt()
    world.push_error = requests.exceptions.ConnectionError("network is down")
    sync()  # no traceback
    assert "the next sync adds the rest" in capsys.readouterr().out
    assert len(read_enriched_csv()) == 5 and cfg.MATCH_CACHE.exists()
    world.fail_on_match, world.push_error = None, None
    calls = world.match_calls
    sync()
    assert sorted(world.playlist) == [URI(n) for n in range(1, 6)]
    assert world.match_calls == calls + 2  # the 3 matches were not searched again


# -- #4: unpushed cache entries of tracks deleted meanwhile ----------------------

def test_killed_run_does_not_push_a_track_deleted_since(world: FakeWorld) -> None:
    # A run killed after the periodic cache save: 5 matches, none pushed, no CSV
    cache = {yt_track(n).fingerprint: {"matched": True, "spotify_uri": URI(n), "pushed": False}
             for n in range(1, 6)}
    cfg.MATCH_CACHE.parent.mkdir(parents=True, exist_ok=True)
    cfg.MATCH_CACHE.write_text(json.dumps(cache), encoding="utf-8")
    world.yt = [t for t in world.yt if t.track_id != "vid00000003"]  # deleted on YT Music
    sync()
    assert URI(3) not in world.playlist
    assert sorted(world.playlist) == [URI(n) for n in (1, 2, 4, 5)]


# -- #5: the match cache is the only record of unpushed matches -------------------

def test_corrupt_match_cache_is_set_aside_with_a_repush_hint(world: FakeWorld, capsys) -> None:
    cfg.MATCH_CACHE.parent.mkdir(parents=True, exist_ok=True)
    cfg.MATCH_CACHE.write_text('{"half-written', encoding="utf-8")
    sync()
    out = capsys.readouterr().out
    assert "repush" in out and "match_cache.json.bad" in out
    assert cfg.MATCH_CACHE.with_name("match_cache.json.bad").exists()


def test_resume_message_no_longer_suggests_deleting_the_cache(world: FakeWorld,
                                                              capsys) -> None:
    world.push_error = RateLimitError(7200)
    with pytest.raises(SystemExit):
        sync()
    world.push_error = None
    capsys.readouterr()
    sync()
    out = capsys.readouterr().out
    assert "Resuming" in out and "delete" not in out


# -- Ctrl+C while the matches are pushed -------------------------------------------

def test_ctrl_c_during_the_push_keeps_the_rows_and_the_matches(world: FakeWorld,
                                                                capsys) -> None:
    world.push_error = KeyboardInterrupt()
    try:
        sync()
    except KeyboardInterrupt:  # would abort the whole pytest session
        pytest.fail("Ctrl+C escaped as a traceback")
    assert "Stopped" in capsys.readouterr().out
    assert len(read_enriched_csv()) == 5
    world.push_error = None
    searches = world.match_calls
    sync()
    assert world.match_calls == searches
    assert sorted(world.playlist) == [URI(n) for n in range(1, 6)]


# -- #7: a removal that went through although it reported a failure -------------

def test_removed_track_re_added_after_a_timed_out_removal_is_pushed(world: FakeWorld,
                                                                     monkeypatch) -> None:
    sync()
    world.yt = world.yt[1:]

    def removes_then_times_out(sp, pid, uris, dry_run=False):
        world._remove(sp, pid, uris)  # Spotify applied it, the answer was lost
        raise requests.exceptions.ReadTimeout("read timed out")
    monkeypatch.setattr(cli, "remove_tracks_from_playlist", removes_then_times_out)
    with pytest.raises(SystemExit):
        sync()
    monkeypatch.setattr(cli, "remove_tracks_from_playlist", world._remove)
    world.yt = [yt_track(1)] + world.yt  # song 1 liked again on YT Music
    sync()
    assert URI(1) in world.playlist


# -- #12: the Spotify backfill after the push ------------------------------------

def test_long_rate_limit_in_the_backfill_still_saves_everything(world: FakeWorld,
                                                                 monkeypatch) -> None:
    def banned(sp, tracks):
        raise RateLimitError(7200)
    monkeypatch.setattr(cli, "backfill_track_metadata", banned)
    sync()
    assert len(world.playlist) == 5 and len(read_enriched_csv()) == 5
    assert (cfg.SNAPSHOTS_DIR / "latest.json").exists() and not cfg.MATCH_CACHE.exists()
    calls = world.match_calls
    sync()
    assert world.match_calls == calls  # nothing searched again


# -- second review: 0.7 data, local files, ranking, remaster notes ----------------

def test_0_7_data_switched_then_snapshotted_removes_nothing(world: FakeWorld) -> None:
    from playlist_sync.csv_manager import write_enriched_csv
    from playlist_sync.ytmusic_client import save_snapshot

    rows = [yt_track(n) for n in range(1, 6)]
    for t in rows:
        t.spotify_uri, t.match_attempted = URI(int(t.track_id[3:])), True
    write_enriched_csv(rows)  # 0.7: no enriched_source.json, untagged snapshot
    save_snapshot(rows)
    world.playlist = [t.spotify_uri for t in rows]
    cfg.save_setting("YTMUSIC_PLAYLIST_ID", "PLanotherPlaylist123")
    world.yt = [yt_track(n) for n in range(11, 14)]
    run("snapshot")
    sync()
    assert world.removed == []


def test_repush_replace_leaves_local_files_alone_and_refills(world: FakeWorld,
                                                             monkeypatch) -> None:
    sync()
    local = "spotify:local:Artist:Album:Own+Recording:215"
    world.playlist += [URI(1), local]  # a duplicate to clean, and a local file
    monkeypatch.setattr(cli, "get_playlist_tracks", lambda sp, pid: [
        {"uri": u, "is_local": u.startswith("spotify:local:")} for u in world.playlist])
    run("repush", replace=True)
    assert local not in world.removed
    assert sorted(u for u in world.playlist if u != local) == [URI(n) for n in range(1, 6)]


def test_repush_replace_after_a_partial_wipe_adds_only_what_is_missing(world: FakeWorld,
                                                                       monkeypatch) -> None:
    sync()
    world.playlist += [URI(1)]

    def wipes_all_but_one(sp, pid, uris, dry_run=False):
        world._remove(sp, pid, uris[1:])
        return len(uris) - 1
    monkeypatch.setattr(cli, "remove_tracks_from_playlist", wipes_all_but_one)
    with pytest.raises(SystemExit) as stop:
        run("repush", replace=True)
    assert stop.value.code == 1
    # Refilled, and nothing doubled: only the URI that could not be removed
    # keeps the duplicate it already had
    assert sorted(world.playlist) == [URI(1), URI(1)] + [URI(n) for n in range(2, 6)]


def test_the_review_cap_does_not_let_a_live_take_win(monkeypatch) -> None:
    track = Track(title="Love Me Do", artist="The Beatles", duration=142.0)
    right = cand("Love Me Do - Mono / Remastered", ["The Beatles"], 141)
    result = best(track, [cand("Love Me Do - Live", ["The Beatles"], 150), right], monkeypatch)
    assert result.spotify_uri == right["uri"]


@pytest.mark.parametrize("title,seconds,similar", [
    ("Midnight Train", 0, cand("Midnight Train Home", ["Band"], 244)),  # CSV without durations
    ("The Unforgiven", 0, cand("The Unforgiven II", ["Band"], 396)),
    ("Chapter 2", 200, cand("Chapter 1", ["Band"], 203)),
    ("Midnight Train", 200, cand("Midnight Train (Live)", ["Band"], 204)),
    ("Midnight Train", 200, cand("Midnight Train", ["Bands"], 200)),  # another artist's
])
def test_the_exact_track_beats_a_similar_one_listed_first(
        title: str, seconds: float, similar: dict, monkeypatch) -> None:
    track = Track(title=title, artist="Band", duration=seconds)
    right = cand(title, ["Band"], 200)
    result = best(track, [similar, right], monkeypatch)
    assert result.spotify_uri == right["uri"] and result.confidence == 1.0


@pytest.mark.parametrize("title,first,right", [
    # Equal similarity ("acoustic" and "remaster" have eight letters each): no other version
    ("Song", cand("Song - Acoustic", ["Band"], 200), cand("Song - Remaster", ["Band"], 204)),
    ("Song (Radio Edit)", cand("Song - Acoustic (Radio Edit)", ["Band"], 200),
     cand("Song - Remaster", ["Band"], 200)),
    # Both at the maximum score, the wrong part with the closer title
    ("Shine On You Crazy Diamond (Pts. 1-5)",
     cand("Shine On You Crazy Diamond (Pts. 6-9)", ["Band"], 200),
     cand("Shine On You Crazy Diamond (Pts. 1-5) - 2011 Remaster", ["Band"], 200)),
    # The same title for the search: the closer one as written
    ("Song (Radio Edit)", cand("Song", ["Band"], 200), cand("Song (Radio Edit)", ["Band"], 204)),
    # The same title: the closer length, and a length that is known
    ("Song", cand("Song", ["Band"], 204), cand("SONG", ["Band"], 201)),
    ("Song", cand("Song", ["Band"], 0), cand("SONG", ["Band"], 204)),
])
def test_equal_scores_are_decided_by_version_then_title_then_length(
        title: str, first: dict, right: dict, monkeypatch) -> None:
    track = Track(title=title, artist="Band", duration=200.0)
    assert best(track, [first, right], monkeypatch).spotify_uri == right["uri"]
    assert best(track, [right, first], monkeypatch).spotify_uri == right["uri"]


@pytest.mark.parametrize("title,seconds,right,other,flagged", [
    ("Another Brick in the Wall, Pt. 2", 0, "Another Brick in the Wall, Pt. 2 - 2011 Remaster",
     "Another Brick in the Wall, Pt. 1", False),
    ("Goldberg Variations, BWV 988: Variation 1", 45,
     "Goldberg Variations, BWV 988: Variation 1 - Remastered",
     "Goldberg Variations, BWV 988: Variation 2", False),
    ("Symphony No. 5 in C Minor, Op. 67: I. Allegro con brio", 0,
     "Symphony No. 5 in C Minor, Op. 67: I. Allegro con brio - Remastered",
     "Symphony No. 5 in C Minor, Op. 67: IV. Allegro", False),
    ("Midnight Train", 0, "Midnight Train - Live", "Midnight Train Home", True),
    ("The Unforgiven", 0, "The Unforgiven (Live)", "The Unforgiven II", True),
])
def test_version_note_does_not_let_another_song_win(
        title: str, seconds: float, right: str, other: str, flagged: bool, monkeypatch) -> None:
    """Both reach the maximum score. A live take of the right song goes to review.csv."""
    track = Track(title=title, artist="Band", duration=seconds)
    good, bad = cand(right, ["Band"], seconds or 200), cand(other, ["Band"], (seconds or 200) + 3)
    for results in ([good, bad], [bad, good]):
        result = best(track, results, monkeypatch)
        assert result.spotify_uri == good["uri"]
        assert (result.confidence < cfg.REVIEW_CONFIDENCE) is flagged


def test_spotify_order_decides_between_two_equal_candidates(monkeypatch) -> None:
    track = Track(title="Song", artist="Band")  # length unknown: 230 s is not further off
    for first, second in (("Song", "SONG"), ("SONG", "Song")):
        candidates = [cand(first, ["Band"], 230), cand(second, ["Band"], 200)]
        assert best(track, candidates, monkeypatch).spotify_uri == candidates[0]["uri"]


@pytest.mark.parametrize("other,right", [
    # Both by the artist in the other alphabet, both capped below 0.75
    (cand("Полковник - Live", ["Bi-2"], 291), cand("Полковник", ["Bi-2"], 290)),
    # The cap keeps a namesake behind the artist as written
    (cand("Полковник", ["DJ-2"], 290), cand("Полковник (Remastered 2019)", ["Би-2"], 290)),
])
def test_ranking_with_an_artist_in_another_alphabet(other: dict, right: dict,
                                                    monkeypatch) -> None:
    track = Track(title="Полковник", artist="Би-2", duration=290.0)
    result = best(track, [other, right], monkeypatch)
    assert result.spotify_uri == right["uri"]
    assert (result.confidence < cfg.REVIEW_CONFIDENCE) is (right["artists"][0]["name"] == "Bi-2")


@pytest.mark.parametrize("name", ["Help! - Remastered Version", "Help! - 2009 Digital Remaster",
                                  "Help! - Mono / Remastered"])
def test_remaster_notes_are_not_sent_to_review(name: str, monkeypatch) -> None:
    track = Track(title="Help!", artist="The Beatles", duration=140.0)
    result = best(track, [cand(name, ["The Beatles"], 139)], monkeypatch)
    assert result.matched and result.confidence >= cfg.REVIEW_CONFIDENCE


def test_spotify_error_hint_names_the_token_file(world: FakeWorld, monkeypatch, capsys) -> None:
    def refuse(config: dict) -> object:
        raise SpotifyOauthError("error: invalid_grant")
    monkeypatch.setattr(cli, "get_spotify_client", refuse)
    with pytest.raises(SystemExit):
        sync()
    assert str(cfg.SPOTIFY_TOKEN_CACHE) in capsys.readouterr().out


# -- retry-unmatched continues where it stopped -----------------------------------

@pytest.fixture
def ten_unmatched(world: FakeWorld, monkeypatch) -> FakeWorld:
    """Ten tracks the first sync could not match; searches work again afterwards."""
    world.yt = [yt_track(n) for n in range(1, 11)]
    with monkeypatch.context() as m:
        m.setattr(cli, "match_track", lambda sp, t: MatchResult(source_track=t))
        sync()
    return world


@pytest.mark.parametrize("stop", [RateLimitError(7200), KeyboardInterrupt()])
def test_stopped_retry_keeps_the_matches_found_so_far(ten_unmatched: FakeWorld, stop) -> None:
    world = ten_unmatched
    world.fail_on_match, world.fail_with = 8, stop
    run("retry-unmatched")  # exit 0, like a sync stopped while matching
    assert sum(t.has_spotify_match for t in read_enriched_csv()) == 7
    assert len(pd.read_csv(cfg.UNMATCHED_CSV)) == 3
    assert world.playlist == []  # left to the next sync, like after a rate limit

    world.fail_on_match = None
    run("retry-unmatched")
    assert world.match_calls == 8 + 3  # the seven are not searched again
    sync()
    assert sorted(world.playlist) == [URI(n) for n in range(1, 11)]


def test_ctrl_c_during_the_push_of_a_retry_keeps_its_matches(ten_unmatched: FakeWorld) -> None:
    ten_unmatched.push_error = KeyboardInterrupt()
    try:
        run("retry-unmatched")
    except KeyboardInterrupt:  # would abort the whole pytest session
        pytest.fail("Ctrl+C escaped as a traceback")
    assert all(t.has_spotify_match for t in read_enriched_csv())
    ten_unmatched.push_error = None
    sync()
    assert ten_unmatched.match_calls == 10 and len(ten_unmatched.playlist) == 10


def test_one_failed_search_does_not_stop_the_retry(ten_unmatched: FakeWorld) -> None:
    ten_unmatched.unavailable_on = {2}
    run("retry-unmatched")
    assert len(ten_unmatched.playlist) == 9
    assert list(pd.read_csv(cfg.UNMATCHED_CSV)["trackId"]) == ["vid00000002"]


def test_five_failed_searches_in_a_row_stop_the_retry(ten_unmatched: FakeWorld,
                                                      capsys) -> None:
    ten_unmatched.unavailable_on = set(range(3, 100))
    run("retry-unmatched")
    assert ten_unmatched.match_calls == 7 and "2 of 10 tracks" in capsys.readouterr().out
    assert sum(t.has_spotify_match for t in read_enriched_csv()) == 2
    assert len(pd.read_csv(cfg.UNMATCHED_CSV)) == 8


def test_stopped_dry_run_retry_changes_nothing(ten_unmatched: FakeWorld) -> None:
    before = cfg.ENRICHED_CSV.read_bytes(), cfg.UNMATCHED_CSV.read_bytes()
    ten_unmatched.fail_on_match, ten_unmatched.fail_with = 8, RateLimitError(7200)
    run("retry-unmatched", dry_run=True)
    assert (cfg.ENRICHED_CSV.read_bytes(), cfg.UNMATCHED_CSV.read_bytes()) == before
    assert not cfg.MATCH_CACHE.exists()

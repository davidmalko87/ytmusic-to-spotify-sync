"""
State files that were cut short: interrupted writes, damaged snapshots, a locked CSV.
Author: David Malko
Date: 2026-12-25
Version: see playlist_sync/__init__.py

Reuses the fakes of test_sync.py and test_sync_likes.py; nothing touches the network.
"""

from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path

import pytest
import requests

from playlist_sync import cli, csv_manager, menu, ytmusic_client
from playlist_sync import config as cfg
from playlist_sync.csv_manager import read_enriched_csv, write_enriched_csv
from playlist_sync.models import MatchResult, Track
from playlist_sync.spotify_client import RateLimitError
from playlist_sync.utils import write_atomically
from tests.test_sync import FakeWorld, sync, yt_track
from tests.test_sync_engine_fixes import run
from tests.test_sync_likes import FakeLikes, sync_likes


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch, home: Path) -> FakeWorld:
    return FakeWorld(monkeypatch, home)


@pytest.fixture
def likes(monkeypatch: pytest.MonkeyPatch, home: Path) -> FakeLikes:
    return FakeLikes(monkeypatch, home)


def leftovers() -> list[str]:
    return sorted(p.name for p in cfg.DATA_DIR.rglob("*tmp*"))


def break_csv_writes(monkeypatch: pytest.MonkeyPatch, name: str, error: OSError) -> None:
    """Make every write to a CSV of that name stop after the first rows."""
    real_to_csv = csv_manager.pd.DataFrame.to_csv

    def to_csv(self, path, *args, **kwargs):  # type: ignore[no-untyped-def]
        if str(path).endswith(name):
            if not isinstance(error, PermissionError):
                real_to_csv(self.head(len(self) // 4), path, *args, **kwargs)
            raise error
        return real_to_csv(self, path, *args, **kwargs)

    monkeypatch.setattr(csv_manager.pd.DataFrame, "to_csv", to_csv)


# -- a write that stops midway keeps the old file ---------------------------------

def test_full_disk_during_a_csv_write_keeps_every_old_row(
        home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_enriched_csv([yt_track(n) for n in range(40)])
    with monkeypatch.context() as m:
        break_csv_writes(m, "playlist_enriched.csv", OSError(28, "No space left on device"))
        with pytest.raises(OSError, match="No space left"):
            write_enriched_csv([yt_track(n) for n in range(41)])
    assert len(read_enriched_csv()) == 40
    assert leftovers() == []


def break_text_writes(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    """Make every write_text() to a file of that name stop halfway on a full disk."""
    real_write = Path.write_text

    def write_text(self: Path, text: str, *args: object, **kwargs: object) -> int:
        if not self.name.endswith(name):
            return real_write(self, text, encoding="utf-8")
        real_write(self, text[: len(text) // 2], encoding="utf-8")
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(Path, "write_text", write_text)


def test_full_disk_during_a_snapshot_write_keeps_the_old_one(
        home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ytmusic_client.save_snapshot([yt_track(n) for n in range(5)], "PL1")
    with monkeypatch.context() as m:
        break_text_writes(m, "latest.json")
        with pytest.raises(OSError, match="No space left"):
            ytmusic_client.save_snapshot([yt_track(n) for n in range(6)], "PL1")
    assert len(ytmusic_client.load_latest_snapshot() or []) == 5
    assert ytmusic_client.latest_snapshot_playlist_id() == "PL1"
    assert leftovers() == []


def test_full_disk_during_the_json_copy_keeps_the_old_copy(
        home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    write_enriched_csv([yt_track(1)])
    with monkeypatch.context() as m:
        break_text_writes(m, "playlist_enriched.json")
        assert write_enriched_csv([yt_track(1), yt_track(2)]) is True
    assert "could not write playlist_enriched.json" in capsys.readouterr().out
    copy = json.loads(cfg.ENRICHED_CSV.with_suffix(".json").read_text(encoding="utf-8"))
    assert copy["track_count"] == 1 and len(read_enriched_csv()) == 2


def test_full_disk_during_the_source_record_keeps_the_old_record(
        home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cli._write_synced_csv([yt_track(1)], "PL1")
    with monkeypatch.context() as m:
        break_text_writes(m, "enriched_source.json")
        with pytest.raises(OSError, match="No space left"):
            cli._write_synced_csv([yt_track(1)], "PL1")
    assert cli._recorded_source() == "PL1"


def test_second_run_does_not_touch_the_file_this_one_is_writing(home: Path) -> None:
    target = home / "state.json"

    def write_while_another_run_saves(path: Path) -> None:
        path.write_text("this run", encoding="utf-8")
        write_atomically(target, lambda p: p.write_text("the other run", encoding="utf-8"))

    write_atomically(target, write_while_another_run_saves)
    assert target.read_text(encoding="utf-8") == "this run"
    assert list(home.glob("*tmp*")) == []


def test_symlinked_csv_stays_a_link(home: Path) -> None:
    cloud = home / "cloud.csv"
    cfg.DATA_DIR.mkdir(parents=True)
    try:
        cfg.ENRICHED_CSV.symlink_to(cloud)
    except OSError:
        pytest.skip("Windows allows symlinks only in developer mode")
    write_enriched_csv([yt_track(1)])
    assert cfg.ENRICHED_CSV.is_symlink() and len(read_enriched_csv(cloud)) == 1


@pytest.mark.skipif(os.name != "nt", reason="only Windows refuses to replace an open file")
def test_csv_another_program_only_reads_is_still_updated(home: Path) -> None:
    write_enriched_csv([yt_track(1)])
    with cfg.ENRICHED_CSV.open("rb"):
        assert write_enriched_csv([yt_track(1), yt_track(2)]) is True
    assert len(read_enriched_csv()) == 2 and leftovers() == []


@pytest.mark.skipif(os.name != "nt", reason="only Windows refuses to replace an open file")
def test_match_cache_another_program_reads_does_not_end_the_sync(world: FakeWorld) -> None:
    world.yt = [yt_track(n) for n in range(1, 61)]  # the cache is saved every 25 matches
    cli._save_match_cache({})
    with cfg.MATCH_CACHE.open("rb"):  # a virus scanner, say
        world.fail_on_match, world.fail_with = 55, RateLimitError(7200)
        sync()
    assert len(cli._load_match_cache(quiet=True)) == 54


# -- a damaged latest.json --------------------------------------------------------

DAMAGED = [b"", b'{"playlist_id": "x", "tracks": [{"tra', b"{}", b"[]", b'{"tracks": [{}]}']


def damage(folder: Path, content: bytes) -> None:
    (folder / "latest.json").write_bytes(content)


@pytest.mark.parametrize("content", DAMAGED)
def test_sync_and_diff_use_the_dated_copy_of_a_damaged_snapshot(
        world: FakeWorld, capsys: pytest.CaptureFixture[str], content: bytes) -> None:
    sync()
    world.yt = [t for t in world.yt if t.track_id != "vid00000001"] + [yt_track(6)]
    damage(cfg.SNAPSHOTS_DIR, content)
    capsys.readouterr()
    run("diff")
    out = capsys.readouterr().out
    assert "latest.json is damaged" in out and "+1 added, -1 removed, 4 unchanged" in out
    sync()
    out = capsys.readouterr().out
    assert out.count("latest.json is damaged") == 1
    assert "+1 added, -1 removed, 4 unchanged" in out and "Sync complete!" in out
    assert world.removed == ["spotify:track:vid00000001"]
    sync()  # repaired by the last run
    assert "damaged" not in capsys.readouterr().out


@pytest.mark.parametrize("content", DAMAGED)
def test_unlike_made_before_the_damage_is_still_mirrored(
        likes: FakeLikes, capsys: pytest.CaptureFixture[str], content: bytes) -> None:
    sync_likes()
    likes.yt = likes.yt[1:]
    damage(cfg.LIKES_SNAPSHOTS_DIR, content)
    sync_likes()
    assert "latest.json is damaged" in capsys.readouterr().out
    assert likes.unsaved == ["vid00000001"]


def test_damaged_snapshot_without_a_copy_counts_as_a_first_run(
        world: FakeWorld, capsys: pytest.CaptureFixture[str]) -> None:
    sync()
    for copy in cfg.SNAPSHOTS_DIR.glob("snapshot_*.json"):
        copy.unlink()
    damage(cfg.SNAPSHOTS_DIR, b"")
    world.yt = world.yt[1:]
    sync()
    assert "latest.json is damaged" in capsys.readouterr().out
    assert world.removed == ["spotify:track:vid00000001"]  # taken from the CSV, not the snapshot


def test_damaged_snapshot_of_another_source_is_not_compared(
        world: FakeWorld, capsys: pytest.CaptureFixture[str]) -> None:
    run("snapshot")
    damage(cfg.SNAPSHOTS_DIR, b"")
    cfg.save_setting("YTMUSIC_PLAYLIST_ID", "PLanotherPlaylist123")
    run("diff")
    assert "of a different source" in capsys.readouterr().out


def test_archived_likes_snapshot_does_not_come_back_from_a_dated_copy(
        likes: FakeLikes) -> None:
    # A new YT Music login archives latest.json only: another account's likes
    # must not be compared with (and unsaved by) the dated copies left behind
    sync_likes()
    menu._reset_likes_snapshot()
    assert ytmusic_client.load_latest_likes_snapshot() is None


# -- snapshots keep the platform of a CSV source -----------------------------------

@pytest.mark.parametrize("platform", ["", "Spotify", "ytmusic"])
def test_unchanged_csv_source_shows_no_changes(
        world: FakeWorld, home: Path, capsys: pytest.CaptureFixture[str], platform: str) -> None:
    export = home / "export.csv"
    export.write_text("title,artist,album,trackId,platform\n" + "".join(
        f"Song {n},Artist {n},Album,vid{n:08d},{platform}\n" for n in range(1, 6)),
        encoding="utf-8")
    sync(from_csv=str(export))
    assert menu.pending_tracks() == 0
    capsys.readouterr()
    sync(from_csv=str(export))
    assert "Diff: 5 unchanged" in capsys.readouterr().out
    stats = json.loads((cfg.DEBUG_DIR / "latest.json").read_text(encoding="utf-8"))
    assert stats["diff"] == {"added": 0, "removed": 0, "unchanged": 5}


def test_snapshot_from_before_0_8_1_still_matches(world: FakeWorld) -> None:
    sync()
    latest = cfg.SNAPSHOTS_DIR / "latest.json"
    data = json.loads(latest.read_text(encoding="utf-8"))
    for track in data["tracks"]:
        track.pop("platform", None)
    latest.write_text(json.dumps(data), encoding="utf-8")
    snapshot = ytmusic_client.load_latest_snapshot() or []
    assert [t.fingerprint for t in snapshot] == [t.fingerprint for t in world.yt]
    assert menu.pending_tracks() == 0


def test_imported_rows_of_another_platform_are_not_removed_from_spotify(
        world: FakeWorld, home: Path) -> None:
    # A re-imported enriched CSV without a platform column: its rows cannot be
    # told apart from YT Music deletions, so a limited first sync must keep them
    export = home / "old.csv"
    export.write_text("title,artist,album,trackId,spotify_uri\n" + "".join(
        f"Song {n},Artist {n},Album,vid{n:08d},spotify:track:vid{n:08d}\n" for n in range(1, 6)),
        encoding="utf-8")
    world.playlist = [f"spotify:track:vid{n:08d}" for n in range(1, 6)]
    run("import-csv", csv=str(export), force=False)
    sync(limit=2)
    assert world.removed == []


# -- playlist_enriched.csv open in Excel --------------------------------------------

def test_sync_with_the_csv_locked_exits_1_and_searches_nothing_twice(
        world: FakeWorld, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str]) -> None:
    world.yt = [yt_track(n) for n in range(1, 4)]
    sync()
    world.yt = [yt_track(n) for n in range(1, 31)]  # 27 new ones, one without a match

    def match(sp: object, track: Track) -> MatchResult:
        found = world._match(sp, track)  # counts the search
        return MatchResult(source_track=track) if track.track_id == "vid00000030" else found

    monkeypatch.setattr(cli, "match_track", match)
    capsys.readouterr()
    with monkeypatch.context() as m:
        break_csv_writes(m, "playlist_enriched.csv", PermissionError(13, "locked"))
        with pytest.raises(SystemExit) as stop:
            sync()
    out = capsys.readouterr().out
    assert stop.value.code == 1 and "playlist_enriched.csv is open in another program" in out
    assert "Enriched CSV updated" not in out and "Sync complete!" not in out
    assert len(world.playlist) == 29 and len(read_enriched_csv()) == 3

    searches = world.match_calls
    for _ in range(2):  # Excel closed: the next run restores the rows, the one after is quiet
        sync()
        assert world.match_calls == searches and len(world.playlist) == 29
        rows = {t.track_id: t for t in read_enriched_csv()}
        assert len(rows) == 30 and rows["vid00000030"].match_attempted
    assert "Sync complete!" in capsys.readouterr().out


def test_track_removed_while_the_csv_was_locked_can_come_back(
        world: FakeWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    sync()
    song = world.yt.pop(0)  # deleted on YT Music while the CSV is open in Excel
    with monkeypatch.context() as m:
        break_csv_writes(m, "playlist_enriched.csv", PermissionError(13, "locked"))
        with pytest.raises(SystemExit):
            sync()
    assert "spotify:track:vid00000001" not in world.playlist
    world.yt.append(song)  # and added again before the next sync
    sync()
    assert "spotify:track:vid00000001" in world.playlist


@pytest.mark.parametrize("run_ends", ["finished", "ctrl-c", "removal-fails"])
@pytest.mark.parametrize("rebuild", ["repush --replace", "new playlist"])
def test_track_pushed_while_the_csv_was_locked_survives_a_rebuilt_playlist(
        world: FakeWorld, monkeypatch: pytest.MonkeyPatch, rebuild: str, run_ends: str) -> None:
    def unreachable(*args: object, **kwargs: object) -> int:
        raise requests.exceptions.ReadTimeout("read timed out")

    sync()
    world.yt = world.yt[1:] + [yt_track(6), yt_track(7)]
    if run_ends == "ctrl-c":  # song 6 is matched and pushed, song 7 not searched
        world.fail_on_match, world.fail_with = world.match_calls + 2, KeyboardInterrupt()
    with monkeypatch.context() as m:
        break_csv_writes(m, "playlist_enriched.csv", PermissionError(13, "locked"))
        if run_ends == "removal-fails":
            m.setattr(cli, "remove_tracks_from_playlist", unreachable)
        with contextlib.suppress(SystemExit):
            sync()
    assert "spotify:track:vid00000006" in world.playlist
    world.fail_on_match = None

    if rebuild == "new playlist":
        world.playlist = []
    run("repush", replace=rebuild == "repush --replace")
    assert "spotify:track:vid00000006" not in world.playlist  # the locked CSV lacks it
    searches = world.match_calls
    sync()
    assert sorted(world.playlist) == [f"spotify:track:vid{n:08d}" for n in range(2, 8)]
    assert world.match_calls == searches + (run_ends == "ctrl-c")


def test_quiet_sync_with_the_csv_locked_exits_1_too(
        world: FakeWorld, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(cli, "match_track", lambda sp, t: MatchResult(source_track=t))
    sync()  # no match at all: the next sync has nothing to search, push or enrich
    capsys.readouterr()
    with monkeypatch.context() as m:
        break_csv_writes(m, "playlist_enriched.csv", PermissionError(13, "locked"))
        with pytest.raises(SystemExit) as stop:
            sync()
    out = capsys.readouterr().out
    assert stop.value.code == 1 and "Nothing new to match" in out
    assert "playlist_enriched.csv is open in another program" in out


@pytest.mark.parametrize("command", ["retry-unmatched", "lastfm", "classify"])
def test_other_commands_report_a_locked_csv(
        world: FakeWorld, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str], command: str) -> None:
    monkeypatch.setattr(cli, "match_track", lambda sp, t: MatchResult(source_track=t))
    sync()  # nothing matched: five rows in unmatched.csv
    monkeypatch.setattr(cli, "match_track", world._match)
    cfg.save_setting("LASTFM_API_KEY", "c" * 32)

    def lastfm_data(key: str, tracks: list[Track], ignore_attempted: bool = False) -> list[Track]:
        for t in tracks:
            t.lastfm_playcount, t.artist_tags = 5, "rock"
        return tracks

    monkeypatch.setattr(cli, "backfill_lastfm_data", lastfm_data)
    monkeypatch.setattr(cli, "backfill_lastfm_artist_tags", lastfm_data)
    unmatched = cfg.UNMATCHED_CSV.read_bytes()
    capsys.readouterr()
    with monkeypatch.context() as m:
        break_csv_writes(m, "playlist_enriched.csv", PermissionError(13, "locked"))
        with pytest.raises(SystemExit) as stop:
            run(command)
    out = capsys.readouterr().out
    assert stop.value.code == 1 and "playlist_enriched.csv is open in another program" in out
    assert "Enriched CSV updated" not in out
    assert cfg.UNMATCHED_CSV.read_bytes() == unmatched  # the next retry still finds them

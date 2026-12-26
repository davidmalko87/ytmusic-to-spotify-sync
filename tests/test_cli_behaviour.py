"""
What a cron job or a terminal user sees: failures, exit codes, options and reports.
Author: David Malko
Date: 2026-12-25
Version: see playlist_sync/__init__.py

Reuses the fakes of test_sync.py and test_sync_likes.py; nothing touches the network.
"""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path

import pytest
import requests
from ytmusicapi.exceptions import YTMusicServerError

from playlist_sync import cli, menu, yt_transfer, ytmusic_client
from playlist_sync import config as cfg
from playlist_sync.csv_manager import write_enriched_csv
from playlist_sync.models import MatchResult, Track
from playlist_sync.spotify_client import RateLimitError
from tests.test_sync import YT_ID, FakeWorld, sync, yt_track
from tests.test_sync_likes import FakeLikes, sync_likes


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch, home: Path) -> FakeWorld:
    return FakeWorld(monkeypatch, home)


def run_cli(*argv: str) -> None:
    """Parse and dispatch like main(), without its console setup."""
    cli.dispatch(cli.build_parser().parse_args(list(argv)))


def failure(capsys: pytest.CaptureFixture[str], *argv: str) -> str:
    """Run a command that must exit 1 with a message; returns what it printed."""
    capsys.readouterr()
    with pytest.raises(SystemExit) as stop:
        run_cli(*argv)
    assert stop.value.code == 1
    return capsys.readouterr().out


# -- YT Music refuses, answers nonsense or cannot be reached ----------------------

WALL = "Unable to find 'contents' using path ['contents'] on {" + "'page': 'x', " * 2000 + "}"
YT_COMMANDS = [("diff",), ("snapshot",), ("sync",), ("sync-likes",), ("export-yt",),
               ("export-yt", "--all"), ("import-yt", YT_ID)]


class FailingYTMusic:
    """ytmusicapi client whose every read raises the same error."""

    def __init__(self, error: Exception) -> None:
        self.error = error

    def get_playlist(self, playlist_id: str, limit: int | None = 100) -> dict:
        raise self.error

    def get_liked_songs(self, limit: int | None = 100) -> dict:
        raise self.error

    def get_library_playlists(self, limit: int | None = 25) -> list:
        raise self.error


@pytest.fixture
def real_fetches(world: FakeWorld, monkeypatch: pytest.MonkeyPatch) -> FakeWorld:
    """The configured fake world, but with the real YT Music fetch functions."""
    monkeypatch.setattr(cli, "fetch_playlist_tracks", ytmusic_client.fetch_playlist_tracks)
    return world


@pytest.mark.parametrize("command", YT_COMMANDS, ids=" ".join)
@pytest.mark.parametrize(("error", "says"), [
    pytest.param(YTMusicServerError("Server returned HTTP 401: Unauthorized.\nSign in."),
                 "HTTP 401", id="expired-login"),
    pytest.param(KeyError(WALL), "does not hold", id="signed-out-page"),
    pytest.param(json.JSONDecodeError("Expecting value", "<html>", 0), "Expecting value",
                 id="html-instead-of-json"),
    pytest.param(AttributeError("'list' object has no attribute 'get'"), "answered with an error",
                 id="json-of-another-shape"),
    pytest.param(requests.exceptions.ConnectionError("getaddrinfo failed"),
                 "could not reach YT Music", id="no-network"),
])
def test_yt_music_failure_is_a_short_message_and_exit_1(
        real_fetches: FakeWorld, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str], command: tuple[str, ...], error: Exception,
        says: str) -> None:
    monkeypatch.setattr(ytmusic_client, "get_ytmusic_client", lambda auth: FailingYTMusic(error))
    out = failure(capsys, *command)
    assert says in out and "setup-ytmusic" in out
    assert len(out) < 800  # not the page YT Music sent
    assert real_fetches.playlist == []


@pytest.mark.parametrize("error", [
    TypeError("string indices must be integers"), KeyError("status"),
    AttributeError("'list' object has no attribute 'get'")], ids=lambda e: type(e).__name__)
def test_odd_answer_to_an_import_is_a_message_and_exit_1(
        real_fetches: FakeWorld, home: Path, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str], error: Exception) -> None:
    class OddYTMusic:
        def create_playlist(self, *args: object, **kwargs: object) -> str:
            return "PLnew"

        def add_playlist_items(self, *args: object, **kwargs: object) -> dict:
            raise error

    monkeypatch.setattr(ytmusic_client, "get_ytmusic_client", lambda auth: OddYTMusic())
    monkeypatch.setattr(yt_transfer, "IMPORT_DELAY_SEC", 0)
    source = home / "backup.json"
    source.write_text('[{"videoId": "vid00000001"}, {"videoId": "vid00000002"}]', encoding="utf-8")
    out = failure(capsys, "import-yt", str(source))
    assert "refused every add" in out and "--to PLnew" in out


def test_damaged_login_file_is_named(real_fetches: FakeWorld, home: Path,
                                     capsys: pytest.CaptureFixture[str]) -> None:
    (home / "browser.json").write_text('{"cookie": "cut sho', encoding="utf-8")
    out = failure(capsys, "diff")
    assert str(home / "browser.json") in out and "setup-ytmusic" in out
    assert "cut sho" not in out  # it holds session cookies


@pytest.mark.parametrize("command", [("sync",), ("repush",), ("retry-unmatched",), ("sync-likes",)],
                         ids=" ".join)
def test_unreachable_spotify_at_login_is_a_message_and_exit_1(
        world: FakeWorld, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
        command: tuple[str, ...]) -> None:
    monkeypatch.setattr(cli, "match_track", lambda sp, t: MatchResult(source_track=t))
    sync()  # five unmatched rows for retry-unmatched
    rows = [yt_track(n) for n in range(1, 6)]
    rows[0].spotify_uri = "spotify:track:1"
    write_enriched_csv(rows)
    monkeypatch.setattr(cli, "fetch_liked_tracks", lambda auth: [yt_track(1)])

    def unreachable(config: dict) -> object:
        raise requests.exceptions.ConnectionError("getaddrinfo failed")

    monkeypatch.setattr(cli, "get_spotify_client", unreachable)
    assert "could not reach Spotify (getaddrinfo failed)" in failure(capsys, *command)


# -- other errors ------------------------------------------------------------------

def test_unwritable_target_is_a_message_and_exit_1(home: Path, monkeypatch: pytest.MonkeyPatch,
                                                   capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(cli, "setup_logging", lambda *a, **k: None)
    write_enriched_csv([yt_track(1)])
    folder = home / "exports"
    folder.mkdir()
    assert str(folder.name) in failure(capsys, "export", "--output", str(folder))


def test_unexpected_error_also_reaches_the_log(monkeypatch: pytest.MonkeyPatch,
                                               caplog: pytest.LogCaptureFixture) -> None:
    def bug(args: argparse.Namespace) -> None:
        raise ZeroDivisionError("a bug")

    monkeypatch.setattr(cli, "cmd_status", bug)
    with caplog.at_level(logging.DEBUG, logger="playlist_sync"), pytest.raises(ZeroDivisionError):
        run_cli("status")  # still a traceback on the console, for a bug report
    assert "status failed" in caplog.text and "ZeroDivisionError" in caplog.text


def test_ctrl_c_ends_a_command_without_a_traceback(monkeypatch: pytest.MonkeyPatch,
                                                   capsys: pytest.CaptureFixture[str]) -> None:
    def interrupted(args: argparse.Namespace) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "cmd_status", interrupted)
    monkeypatch.setattr("sys.argv", ["ytmusic-sync", "status"])
    try:
        with pytest.raises(SystemExit) as stop:
            cli.main()
    except KeyboardInterrupt:  # would abort the whole pytest session
        pytest.fail("Ctrl+C escaped as a traceback")
    assert stop.value.code == 130 and "Stopped" in capsys.readouterr().out


def test_env_file_that_is_not_utf_8_is_named(home: Path,
                                             capsys: pytest.CaptureFixture[str]) -> None:
    cfg.ENV_FILE.write_text("LASTFM_API_KEY=abc\n", encoding="utf-16")  # PowerShell 5.1 '>'
    with pytest.raises(SystemExit) as stop:
        cfg.load_config()
    out = capsys.readouterr().out
    assert stop.value.code == 1 and str(cfg.ENV_FILE) in out and "UTF-8" in out


# -- sync --limit --------------------------------------------------------------------

@pytest.mark.parametrize("value", ["-5", "abc", "2.5"])
def test_limit_must_be_a_number_of_tracks(value: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as stop:
        cli.build_parser().parse_args(["sync", f"--limit={value}"])
    assert stop.value.code == 2 and "--limit" in capsys.readouterr().err


def test_limit_0_means_no_limit_and_the_help_says_so(world: FakeWorld,
                                                     capsys: pytest.CaptureFixture[str]) -> None:
    run_cli("sync", "--limit", "0")
    assert len(world.playlist) == 5
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["sync", "--help"])
    assert "0 = no limit" in " ".join(capsys.readouterr().out.split())


# -- reports and dry runs tell the truth -----------------------------------------------

def test_reports_with_nothing_left_to_list_are_removed(
        world: FakeWorld, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str]) -> None:
    video = yt_track(9)
    video.album = ""  # a YouTube upload: skipped
    world.yt.append(video)
    with monkeypatch.context() as m:
        m.setattr(cli, "match_track", lambda sp, t: (
            MatchResult(source_track=t) if t.track_id == "vid00000003" else world._match(sp, t)))
        sync()
    assert cfg.UNMATCHED_CSV.exists() and cfg.SKIPPED_CSV.exists()
    world.yt = [t for t in world.yt if t.track_id not in ("vid00000003", "vid00000009")]
    sync()
    assert not cfg.UNMATCHED_CSV.exists() and not cfg.SKIPPED_CSV.exists()
    capsys.readouterr()
    run_cli("status")
    assert "Unmatched:" not in capsys.readouterr().out


def test_quiet_sync_updates_the_reports_too(world: FakeWorld,
                                            monkeypatch: pytest.MonkeyPatch) -> None:
    # Nothing to match or enrich takes the "Nothing new to match" exit
    monkeypatch.setattr(cli, "match_track", lambda sp, t: MatchResult(source_track=t))
    sync()
    world.yt = world.yt[1:]
    video = yt_track(9)
    video.album = ""
    world.yt.append(video)
    sync()
    unmatched = cfg.UNMATCHED_CSV.read_text(encoding="utf-8-sig")
    assert "vid00000001" not in unmatched and "vid00000002" in unmatched
    assert "vid00000009" in cfg.SKIPPED_CSV.read_text(encoding="utf-8-sig")


@pytest.mark.parametrize("content", [
    "title,artist\nГрупа,Кіно\n".encode("cp1251"), b"", b"name;band\nx;y\n"])
def test_status_survives_an_edited_unmatched_csv(
        home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
        content: bytes) -> None:
    monkeypatch.setattr(cli, "setup_logging", lambda *a, **k: None)
    cfg.UNMATCHED_CSV.parent.mkdir(parents=True, exist_ok=True)
    cfg.UNMATCHED_CSV.write_bytes(content)
    run_cli("status")
    out = capsys.readouterr().out
    assert "Unmatched:    cannot read it (unmatched.csv" in out and "Snapshots:" in out


def test_dry_run_does_not_claim_to_save_anything(world: FakeWorld,
                                                 capsys: pytest.CaptureFixture[str]) -> None:
    world.yt[0].album = ""
    world.fail_on_match, world.fail_with = 3, RateLimitError(7200)
    sync(dry_run=True)
    out = capsys.readouterr().out
    assert "Rate limited by Spotify" in out and "nothing was saved" in out
    for claim in ("Progress saved", "written to skipped.csv", "by the next sync"):
        assert claim not in out


def test_stopped_likes_dry_run_does_not_claim_to_keep_anything(
        monkeypatch: pytest.MonkeyPatch, home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    likes = FakeLikes(monkeypatch, home)
    likes.search_error = RateLimitError(7200)
    sync_likes(dry_run=True)
    out = capsys.readouterr().out
    assert "Rate limited by Spotify" in out and "nothing was saved" in out
    assert "are kept" not in out


def test_import_csv_dry_run_says_when_the_import_would_be_refused(
        world: FakeWorld, home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    sync()
    export = home / "export.csv"
    export.write_text("title,artist\nA,B\n", encoding="utf-8")
    capsys.readouterr()
    run_cli("import-csv", "--csv", str(export), "--dry-run")
    assert "--force" in capsys.readouterr().out
    run_cli("import-csv", "--csv", str(export), "--dry-run", "--force")
    assert "needs --force" not in capsys.readouterr().out


# -- export-yt --output ------------------------------------------------------------------

@pytest.mark.parametrize(("output", "stem"), [
    ("backup-2026.12.25", "backup-2026.12.25"), ("My.Mix", "My.Mix"),
    ("liked", "liked"), ("liked.json", "liked"), ("liked.csv", "liked"), ("a.b.JSON", "a.b"),
])
def test_export_name_keeps_everything_before_the_extension(output: str, stem: str) -> None:
    # ".25" is part of a date, not an extension: two days must not share one file
    json_path, csv_path = yt_transfer.export_paths("Title", output)
    assert json_path.stem == stem and json_path.suffix.lower() == ".json"
    assert csv_path.name == f"{stem}.csv"


def test_library_export_says_that_it_ignores_output(
        world: FakeWorld, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(yt_transfer, "export_library", lambda auth: (Path("backup"), 1, []))
    run_cli("export-yt", "--all", "--output", "mine.json")
    assert "--output is ignored" in capsys.readouterr().out


# -- the menu header -------------------------------------------------------------------------

def test_menu_opens_with_a_snapshot_that_is_not_one(home: Path) -> None:
    write_enriched_csv([Track(title="x", artist="y", platform="ytmusic", track_id="v1",
                              match_attempted=True)])
    cfg.SNAPSHOTS_DIR.mkdir(parents=True, exist_ok=True)
    (cfg.SNAPSHOTS_DIR / "latest.json").write_text("[]", encoding="utf-8")
    assert menu.pending_tracks() == 0

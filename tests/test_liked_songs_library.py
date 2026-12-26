"""
Liked Songs writes against a local fake of Spotify's /me/library (issue #29).
Author: David Malko
Date: 2026-12-25
Version: see playlist_sync/__init__.py

Spotify refuses a whole PUT/DELETE /me/library request with more than 40 URIs.
The fake server enforces that limit, so real spotipy and the real sync-likes
command are tested with more than one batch and without touching Spotify.
"""

from __future__ import annotations

import http.server
import json
import threading
import urllib.parse
from collections.abc import Iterator
from pathlib import Path

import pytest
import spotipy

from playlist_sync import cli
from playlist_sync import config as cfg
from playlist_sync import spotify_client as sc
from playlist_sync.csv_manager import read_enriched_csv
from playlist_sync.models import MatchResult, Track
from tests.test_sync_likes import FakeLikes, like, sync_likes

LIBRARY_MAX = 40  # documented maximum for "Save Items to Library" and "Remove Items"


class FakeLibrary:
    """PUT/DELETE /me/library with Spotify's limit; records the size of every request."""

    def __init__(self) -> None:
        self.saved: list[str] = []
        self.sizes: list[int] = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def _answer(self) -> None:
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                url = urllib.parse.urlsplit(self.path)
                uris = urllib.parse.parse_qs(url.query).get("uris", [""])[0].split(",")
                status, body = 200, {}
                outer.sizes.append(len(uris))
                if url.path != "/me/library":
                    status, body = 404, {"error": {"status": 404, "message": "no such path"}}
                elif len(uris) > LIBRARY_MAX:
                    status, body = 400, {"error": {"status": 400,
                                                   "message": "Too many uris requested"}}
                elif self.command == "PUT":
                    outer.saved += [u for u in uris if u not in outer.saved]
                else:
                    outer.saved = [u for u in outer.saved if u not in uris]
                data = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_PUT = do_DELETE = _answer

            def log_message(self, *args: object) -> None:
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def client(self) -> spotipy.Spotify:
        sp = spotipy.Spotify(auth="fake-token", requests_session=sc._spotify_session(),
                             requests_timeout=5)
        sp.prefix = f"http://127.0.0.1:{self.server.server_address[1]}/"
        return sp


@pytest.fixture
def library() -> Iterator[FakeLibrary]:
    fake = FakeLibrary()
    yield fake
    fake.server.shutdown()
    fake.server.server_close()


@pytest.fixture
def likes(monkeypatch: pytest.MonkeyPatch, home: Path, library: FakeLibrary) -> FakeLikes:
    """406 likes on YT Music, saved through the real client functions into the fake library."""
    fake = FakeLikes(monkeypatch, home)
    fake.yt = [like(n) for n in range(406)]

    def match(sp: object, track: Track) -> MatchResult:
        fake.searched.append(track.track_id)
        return MatchResult(source_track=track, method="title_artist", confidence=0.9,
                           spotify_uri=f"spotify:track:{int(track.track_id[3:]):022d}")

    monkeypatch.setattr(cli, "match_track", match)
    monkeypatch.setattr(cli, "get_spotify_client", lambda config: library.client())
    monkeypatch.setattr(cli, "add_saved_tracks", sc.add_saved_tracks)
    monkeypatch.setattr(cli, "remove_saved_tracks", sc.remove_saved_tracks)
    return fake


def test_406_ids_are_saved_and_removed_within_the_limit(library: FakeLibrary) -> None:
    ids = [f"{n:022d}" for n in range(406)]
    failed: list[str] = []
    assert sc.add_saved_tracks(library.client(), ids, failed=failed) == 406
    assert failed == [] and len(library.saved) == 406
    assert sc.remove_saved_tracks(library.client(), ids, failed=failed) == 406
    assert failed == [] and library.saved == []
    assert max(library.sizes) <= LIBRARY_MAX and len(library.sizes) == 2 * 11


def test_sync_likes_saves_406_likes_in_one_run(likes: FakeLikes, library: FakeLibrary) -> None:
    sync_likes()  # exit 0: nothing was refused
    assert len(library.saved) == 406
    snapshot = json.loads((cfg.LIKES_SNAPSHOTS_DIR / "latest.json").read_text(encoding="utf-8"))
    assert snapshot["track_count"] == 406
    assert all(t.last_synced for t in read_enriched_csv(cfg.LIKES_ENRICHED_CSV))


def test_45_unlikes_at_once_are_mirrored(likes: FakeLikes, library: FakeLibrary) -> None:
    sync_likes()
    likes.yt = likes.yt[45:]  # below the mass-unsave guard, above the request limit
    sync_likes()
    assert len(library.saved) == 361


def test_likes_a_0_8_0_run_could_not_save_are_saved_without_a_search(
        likes: FakeLikes, library: FakeLibrary, monkeypatch: pytest.MonkeyPatch) -> None:
    # What issue #29 left behind: eight refused batches of 50, six likes saved
    with monkeypatch.context() as m:
        m.setattr(sc, "SPOTIFY_SAVED_TRACKS_BATCH", 50)
        with pytest.raises(SystemExit) as stop:
            sync_likes()
    assert stop.value.code == 1 and len(library.saved) == 6
    searches = len(likes.searched)
    sync_likes()
    assert len(library.saved) == 406 and len(likes.searched) == searches
    methods = {t.match_method for t in read_enriched_csv(cfg.LIKES_ENRICHED_CSV)}
    assert methods == {"title_artist"}  # the real match data, not "reused_from_playlist"

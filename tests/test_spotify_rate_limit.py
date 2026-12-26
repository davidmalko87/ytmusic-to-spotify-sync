"""
Spotify rate limits and failed requests, against a local HTTP server (no Spotify contact).
Author: David Malko
Date: 2026-10-21
Version: 0.8.0

spotipy's default session let urllib3 sleep out Retry-After on its own (up to
6 h per retry) and then report the 429 without headers, so long bans hung the
sync. These tests run real spotipy + urllib3 against 127.0.0.1.
"""

from __future__ import annotations

import http.server
import json
import threading
import time
from collections.abc import Iterator

import pytest
import requests
import spotipy

from playlist_sync import spotify_client as sc


class FakeSpotifyServer:
    """Answers each request with the next scripted (status, headers, body)."""

    def __init__(self) -> None:
        self.script: list[tuple[int, dict[str, str], dict]] = []
        self.hits = 0
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def _answer(self) -> None:
                # Drain the request body: closing a socket with unread data makes
                # Windows reset the connection (WinError 10053) before the client
                # reads the answer
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                outer.hits += 1
                status, headers, body = outer.script[min(outer.hits, len(outer.script)) - 1]
                data = json.dumps(body).encode("utf-8")
                self.send_response(status)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_PUT = do_DELETE = _answer

            def log_message(self, *args: object) -> None:
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def client(self) -> spotipy.Spotify:
        sp = spotipy.Spotify(auth="fake-token", requests_session=sc._spotify_session(),
                             requests_timeout=5)
        sp.prefix = self.url
        return sp


RATE_LIMITED = {"error": {"status": 429, "message": "API rate limit exceeded"}}
FOUND = {"tracks": {"items": [{"uri": "spotify:track:1"}]}}


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeSpotifyServer]:
    monkeypatch.setattr(sc, "SEARCH_DELAY_SEC", 0)
    fake = FakeSpotifyServer()
    yield fake
    fake.server.shutdown()


def test_long_ban_stops_at_once_with_the_real_wait(server: FakeSpotifyServer) -> None:
    server.script = [(429, {"Retry-After": "7200"}, RATE_LIMITED)]
    start = time.monotonic()
    with pytest.raises(sc.RateLimitError) as exc:
        sc.search_track(server.client(), "song")
    assert exc.value.retry_after == 7200
    assert server.hits == 1  # urllib3 no longer sleeps it out on its own
    assert time.monotonic() - start < 3


def test_short_wait_is_slept_then_the_search_continues(
    server: FakeSpotifyServer, monkeypatch: pytest.MonkeyPatch,
) -> None:
    slept: list[float] = []
    monkeypatch.setattr(sc.time, "sleep", slept.append)
    server.script = [(429, {"Retry-After": "2"}, RATE_LIMITED), (200, {}, FOUND)]
    assert sc.search_track(server.client(), "song") == [{"uri": "spotify:track:1"}]
    assert [s for s in slept if s] == [3]  # Retry-After + 1 (the 0 is the pre-search delay)


def test_server_errors_mean_unavailable_not_no_match(server: FakeSpotifyServer) -> None:
    server.script = [(503, {}, {"error": {"status": 503, "message": "down"}})]
    with pytest.raises(sc.SearchUnavailable):
        sc.search_track(server.client(), "song")


def test_unreachable_spotify_means_unavailable(
    server: FakeSpotifyServer, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sp = server.client()

    def refuse(*args: object, **kwargs: object) -> None:
        raise requests.exceptions.ConnectionError("connection refused")

    monkeypatch.setattr(sp._session, "request", refuse)  # a real refused port is slow on Windows
    with pytest.raises(sc.SearchUnavailable):
        sc.search_track(sp, "song")


def test_a_bad_query_is_still_just_no_results(server: FakeSpotifyServer) -> None:
    server.script = [(400, {}, {"error": {"status": 400, "message": "bad query"}})]
    assert sc.search_track(server.client(), "song") == []


def test_playlist_write_waits_out_a_short_429_and_retries(
    server: FakeSpotifyServer, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sc.time, "sleep", lambda s: None)
    server.script = [(429, {"Retry-After": "1"}, RATE_LIMITED), (201, {}, {"snapshot_id": "x"})]
    assert sc.add_tracks_to_playlist(server.client(), "pl", ["spotify:track:1"]) == 1


def test_playlist_write_raises_on_a_long_ban(server: FakeSpotifyServer) -> None:
    server.script = [(429, {"Retry-After": "86400"}, RATE_LIMITED)]
    with pytest.raises(sc.RateLimitError):
        sc.add_tracks_to_playlist(server.client(), "pl", ["spotify:track:1"])


# -- #17: server trouble in the metadata and genre lookups ----------------------

class FailingLookups:
    """A spotipy client whose lookup endpoints all answer with the same error."""

    def __init__(self, error: spotipy.SpotifyException) -> None:
        self.error, self.calls = error, 0

    def tracks(self, ids: list[str]) -> dict:
        self.calls += 1
        raise self.error

    artists = audio_features = tracks


MAX_RETRIES = spotipy.SpotifyException(429, -1, "Max Retries", headers=None)


@pytest.mark.parametrize("error", [MAX_RETRIES, spotipy.SpotifyException(502, -1, "bad gateway")])
def test_outage_stops_the_lookup_without_sleeping(error, monkeypatch: pytest.MonkeyPatch) -> None:
    slept: list[float] = []
    monkeypatch.setattr(sc, "SEARCH_DELAY_SEC", 0)
    monkeypatch.setattr(sc.time, "sleep", slept.append)
    sp = FailingLookups(error)
    failed: set[str] = set()
    ids = [f"id{n}" for n in range(120)]  # three batches
    assert sc.get_tracks_batch(sp, ids, failed=failed) == {}
    assert sp.calls == 1 and failed == set(ids)
    assert not any(slept)  # no 61 s wait per batch


def test_metadata_lost_to_an_outage_is_retried_next_run(monkeypatch: pytest.MonkeyPatch) -> None:
    from playlist_sync import enricher
    from playlist_sync.models import Track

    monkeypatch.setattr(sc.time, "sleep", lambda s: None)
    rows = [Track(title="A", artist="B", spotify_uri=f"spotify:track:id{n}") for n in range(3)]
    enricher.backfill_track_metadata(FailingLookups(MAX_RETRIES), rows)
    enricher.backfill_artist_genres(FailingLookups(MAX_RETRIES), rows)
    assert not any(t.spotify_metadata_attempted or t.spotify_genres_attempted for t in rows)


def test_a_403_lockout_is_still_recorded_as_attempted(monkeypatch: pytest.MonkeyPatch) -> None:
    from playlist_sync import enricher
    from playlist_sync.models import Track

    monkeypatch.setattr(sc.time, "sleep", lambda s: None)
    rows = [Track(title="A", artist="B", spotify_uri="spotify:track:id1")]
    enricher.backfill_track_metadata(FailingLookups(spotipy.SpotifyException(403, -1, "no")), rows)
    assert rows[0].spotify_metadata_attempted


# -- audio features: one request per track ----------------------------------------

class AudioFeatures:
    """Answers audio_features(); the errors in `script` come first, one per request."""

    def __init__(self, *script: spotipy.SpotifyException) -> None:
        self.script, self.asked = list(script), []

    def audio_features(self, ids: list[str]) -> list[dict]:
        self.asked += ids
        if self.script:
            raise self.script.pop(0)
        return [{"id": ids[0], "tempo": 120.0, "mode": 1}]


@pytest.mark.parametrize("error", [MAX_RETRIES, spotipy.SpotifyException(502, -1, "bad gateway")])
def test_outage_stops_the_audio_features_at_once(error, monkeypatch: pytest.MonkeyPatch) -> None:
    from playlist_sync import enricher
    from playlist_sync.models import Track

    monkeypatch.setattr(sc.time, "sleep", lambda s: None)
    rows = [Track(title="A", artist="B", spotify_uri=f"spotify:track:id{n}") for n in range(120)]
    sp = FailingLookups(error)
    enricher.enrich_with_audio_features(sp, rows)
    assert sp.calls == 1
    assert not any(t.audio_features_fetched for t in rows)  # asked again by the next run


def test_long_ban_during_audio_features_stops_the_backfill(monkeypatch) -> None:
    monkeypatch.setattr(sc.time, "sleep", lambda s: None)
    sp = FailingLookups(spotipy.SpotifyException(429, -1, "banned",
                                                 headers={"Retry-After": "7200"}))
    with pytest.raises(sc.RateLimitError):
        sc.get_audio_features_batch(sp, ["a", "b", "c"])
    assert sp.calls == 1


@pytest.mark.parametrize("stop", [
    spotipy.SpotifyException(429, -1, "banned", headers={"Retry-After": "7200"}),
    requests.exceptions.ConnectionError("reset"), KeyboardInterrupt(),
], ids=["long-ban", "no-network", "ctrl-c"])
def test_audio_features_fetched_before_a_stop_are_kept(monkeypatch, stop) -> None:
    from playlist_sync import enricher
    from playlist_sync.models import Track

    class StopsAfterTen(AudioFeatures):
        def audio_features(self, ids: list[str]) -> list[dict]:
            if len(self.asked) == 10:
                raise stop
            return super().audio_features(ids)

    monkeypatch.setattr(sc.time, "sleep", lambda s: None)
    rows = [Track(title="A", artist="B", spotify_uri=f"spotify:track:id{n}") for n in range(20)]
    with pytest.raises((sc.RateLimitError, requests.exceptions.ConnectionError,
                        KeyboardInterrupt)):
        enricher.enrich_with_audio_features(StopsAfterTen(), rows)
    assert [t.tempo for t in rows] == [120.0] * 10 + [0.0] * 10
    assert [t.audio_features_fetched for t in rows] == [True] * 10 + [False] * 10


def test_short_429_during_audio_features_is_waited_out(monkeypatch) -> None:
    slept: list[float] = []
    monkeypatch.setattr(sc, "SEARCH_DELAY_SEC", 0)
    monkeypatch.setattr(sc.time, "sleep", slept.append)
    sp = AudioFeatures(spotipy.SpotifyException(429, -1, "slow down",
                                                headers={"Retry-After": "2"}))
    assert sorted(sc.get_audio_features_batch(sp, ["a", "b"])) == ["a", "b"]
    assert sp.asked == ["a", "a", "b"] and [s for s in slept if s] == [3]


def test_audio_features_403_lockout_is_recorded_without_values(monkeypatch) -> None:
    from playlist_sync import enricher
    from playlist_sync.models import Track

    monkeypatch.setattr(sc.time, "sleep", lambda s: None)
    rows = [Track(title="A", artist="B", spotify_uri=f"spotify:track:id{n}") for n in range(5)]
    sp = FailingLookups(spotipy.SpotifyException(403, -1, "forbidden"))
    enricher.enrich_with_audio_features(sp, rows)
    assert sp.calls == 3 and all(t.audio_features_fetched for t in rows)
    assert {t.to_csv_row()["tempo"] for t in rows} == {""}


def test_two_rows_of_one_spotify_track_both_get_its_data(monkeypatch) -> None:
    from playlist_sync import enricher
    from playlist_sync.models import Track

    class Spotify(AudioFeatures):
        def tracks(self, ids: list[str]) -> dict:
            return {"tracks": [{"id": i, "duration_ms": 201000, "popularity": 50,
                                "external_ids": {"isrc": "USABC1234567"}} for i in ids]}

    monkeypatch.setattr(sc.time, "sleep", lambda s: None)
    # A song and its music video on YT Music, one track on Spotify
    rows = [Track(title=title, artist="B", spotify_uri="spotify:track:same")
            for title in ("A", "A (video)")]
    enricher.backfill_track_metadata(Spotify(), rows)
    enricher.enrich_with_audio_features(Spotify(), rows)
    assert [(t.isrc, t.popularity, t.tempo) for t in rows] == [("USABC1234567", 50, 120.0)] * 2


# -- #19 / G3: token refresh, Liked Songs writes ---------------------------------

def test_failed_token_refresh_during_search_is_unavailable(monkeypatch) -> None:
    from spotipy.exceptions import SpotifyOauthError

    class RefreshFails:
        def search(self, **kwargs: object) -> dict:
            raise SpotifyOauthError("error: server_error")

    monkeypatch.setattr(sc, "SEARCH_DELAY_SEC", 0)
    with pytest.raises(sc.SearchUnavailable):
        sc.search_track(RefreshFails(), "song")


def test_saved_tracks_write_reports_the_ids_it_could_not_save(monkeypatch) -> None:
    class Outage:
        def current_user_saved_tracks_add(self, ids: list[str]) -> None:
            raise MAX_RETRIES

    slept: list[float] = []
    monkeypatch.setattr(sc.time, "sleep", slept.append)
    failed: list[str] = []
    assert sc.add_saved_tracks(Outage(), ["a", "b"], failed=failed) == 0
    assert failed == ["a", "b"] and slept == []


def test_saved_tracks_write_waits_out_a_short_429(server: FakeSpotifyServer, monkeypatch) -> None:
    monkeypatch.setattr(sc.time, "sleep", lambda s: None)
    server.script = [(429, {"Retry-After": "1"}, RATE_LIMITED), (200, {}, {})]
    failed: list[str] = []
    assert sc.add_saved_tracks(server.client(), ["a"], failed=failed) == 1
    assert failed == [] and server.hits == 2


def test_unsave_waits_out_a_short_429(server: FakeSpotifyServer, monkeypatch) -> None:
    monkeypatch.setattr(sc.time, "sleep", lambda s: None)
    server.script = [(429, {"Retry-After": "1"}, RATE_LIMITED), (200, {}, {})]
    failed: list[str] = []
    assert sc.remove_saved_tracks(server.client(), ["a"], failed=failed) == 1
    assert failed == []

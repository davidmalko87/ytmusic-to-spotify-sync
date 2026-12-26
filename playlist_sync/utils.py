"""
Utility functions: text normalization, logging setup.
Author: David
Date: 2026-03-22
Version: see playlist_sync/__init__.py
"""

from __future__ import annotations

import contextlib
import html
import logging
import os
import re
import sys
import unicodedata
import uuid
from collections.abc import Callable
from logging.handlers import RotatingFileHandler
from pathlib import Path

from playlist_sync.config import LOG_FILE, ensure_home


def setup_logging(verbose: bool = False) -> logging.Logger:
    """Configure logging to file + console."""
    logger = logging.getLogger("playlist_sync")
    logger.setLevel(logging.DEBUG)

    # Prevent duplicate handlers on repeat calls
    if logger.handlers:
        return logger

    fmt = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    # File handler — always DEBUG, rotated at 5 MB with 3 backups. The settings
    # folder may not exist yet (first run of an installed copy, new PLAYLIST_SYNC_HOME).
    try:
        ensure_home()
        fh = RotatingFileHandler(LOG_FILE, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8")
    except OSError as e:
        print(f"Error: cannot write to the settings folder {LOG_FILE.parent} ({e}).")
        print("Check PLAYLIST_SYNC_HOME, or create that folder and try again.")
        sys.exit(1)
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(fmt)
    logger.addHandler(fh)

    # Console handler — INFO or DEBUG based on verbose
    ch = logging.StreamHandler()
    ch.setLevel(logging.DEBUG if verbose else logging.INFO)
    ch.setFormatter(fmt)
    logger.addHandler(ch)

    return logger


def write_atomically(path: Path, write: Callable[[Path], object]) -> None:
    """Let write() fill a temporary file beside path, then put it in path's place.

    A kill, a full disk or a power cut midway leaves the old file whole. Windows
    refuses to replace a file another program has open; write() then gets path
    itself, which works unless that program locks it (Excel: PermissionError).
    """
    if path.is_symlink():
        path = path.resolve()  # replacing the link would cut it off from its target
    # A new name every time: two runs at once must not write or delete one file
    tmp = path.with_name(f"tmp_{uuid.uuid4().hex[:8]}_{path.name}")
    try:
        write(tmp)
        with tmp.open("rb+") as fh:
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except PermissionError:
        write(path)
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)


def normalize_text(text: str) -> str:
    """Normalize track title/artist for search matching.

    - Decode HTML entities
    - Strip feat./ft. clauses
    - Remove parenthetical suffixes like (Radio Edit), (Remix)
    - Collapse whitespace
    - Lowercase
    """
    if not text:
        return ""

    text = html.unescape(text)
    text = unicodedata.normalize("NFC", text)

    # Strip feat./ft. clauses
    text = re.sub(r"\s*[\(\[]\s*(?:feat|ft)\.?\s+[^\)\]]+[\)\]]", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s+(?:feat|ft)\.?\s+.+$", "", text, flags=re.IGNORECASE)

    # Strip common parenthetical suffixes for better search
    text = re.sub(
        r"\s*[\(\[]\s*(?:radio\s+edit|original\s+mix|official\s+(?:video|audio))\s*[\)\]]",
        "", text, flags=re.IGNORECASE,
    )

    text = re.sub(r"\s+", " ", text).strip()
    return text.lower()


def normalize_for_search(title: str, artist: str) -> tuple[str, str]:
    """Return normalized (title, first_artist) for Spotify search."""
    norm_title = normalize_text(title)
    first_artist = artist.split(",")[0].strip() if artist else ""
    norm_artist = normalize_text(first_artist)
    return norm_title, norm_artist


def build_spotify_query(title: str, artist: str) -> str:
    """Build a Spotify search query string."""
    norm_title, norm_artist = normalize_for_search(title, artist)
    parts = []
    if norm_title:
        parts.append(f"track:{norm_title}")
    if norm_artist:
        parts.append(f"artist:{norm_artist}")
    return " ".join(parts)


def duration_close(dur_a_sec: float, dur_b_ms: int, tolerance_sec: float = 5.0) -> bool:
    """Check if two durations are within tolerance."""
    if dur_a_sec <= 0 or dur_b_ms <= 0:
        return True
    dur_b_sec = dur_b_ms / 1000.0
    return abs(dur_a_sec - dur_b_sec) <= tolerance_sec

"""
Snapshot-based diff engine for playlist state changes.
Author: David
Date: 2026-03-22
Version: see playlist_sync/__init__.py
"""

from __future__ import annotations

import logging

from playlist_sync.models import DiffResult, Track

logger = logging.getLogger("playlist_sync")


def diff_tracks(
    current: list[Track],
    previous: list[Track] | None,
) -> DiffResult:
    """Compare current playlist state against previous snapshot.

    On first run (no previous snapshot), all tracks are considered 'added'.
    """
    if previous is None:
        logger.info("No previous snapshot -- all %d tracks are new", len(current))
        return DiffResult(added=list(current), removed=[], unchanged=[])

    prev_map = {t.fingerprint: t for t in previous}
    curr_map = {t.fingerprint: t for t in current}

    # Walk the maps, not sets of their keys: a set's order is random per process,
    # and sync-likes saves the added likes in the order returned here
    return DiffResult(
        added=[t for k, t in curr_map.items() if k not in prev_map],
        removed=[t for k, t in prev_map.items() if k not in curr_map],
        unchanged=[t for k, t in curr_map.items() if k in prev_map],
    )

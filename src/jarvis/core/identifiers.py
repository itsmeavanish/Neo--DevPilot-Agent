"""
Canonical forms of the identifiers that cross module boundaries.
"""

from __future__ import annotations

__all__ = ["normalize_device_id"]


def normalize_device_id(device_id: str | None) -> str:
    """
    The canonical form of a Device id: trimmed and upper-case.

    A Device id arrives from a URL path, from a registration message, or —
    in older code and on already-paired phones — as the stored "pairing code",
    in any case and with whatever whitespace was copied along. Everything that
    keys on it (the agent registry, device credentials, phone sessions) matches
    it case-insensitively, so all of them go through this one function and
    cannot end up with two spellings of the same Device. None and "" give "".
    """
    return (device_id or "").strip().upper()

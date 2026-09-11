"""Timeout constants and deadline helpers."""

import time

DEFAULT_TIMEOUT = 10_000
DEFAULT_NAVIGATION_TIMEOUT = 30_000


def deadline_after(timeout_ms: float) -> float:
    return time.monotonic() + timeout_ms / 1000


def remaining_ms(deadline: float) -> float:
    return max(0.0, (deadline - time.monotonic()) * 1000)

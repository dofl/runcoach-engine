"""Test-only speedups. They change what a test costs, never what it checks.

- Password hashing uses few iterations. The real default is kept in `REAL_HASH_DEFAULTS` and guarded by
  `test_test_speedups.py`; production code is untouched.
- SQLite does not wait for the disk (`synchronous=OFF`). That only matters after a power cut, and every test
  database is thrown away.
"""

from __future__ import annotations

import sqlite3

import pytest

from db.base import hash_password

TEST_HASH_ITERATIONS = 1_000
REAL_HASH_DEFAULTS = hash_password.__defaults__
# Changing the defaults of the function object also covers every `from db import hash_password`.
hash_password.__defaults__ = (REAL_HASH_DEFAULTS[0], TEST_HASH_ITERATIONS)

_real_connect = sqlite3.connect


def _connect_without_fsync(*args, **kwargs):
    conn = _real_connect(*args, **kwargs)
    conn.execute("PRAGMA synchronous = OFF")
    return conn


sqlite3.connect = _connect_without_fsync

# Files that spend nearly all their time in the plan optimizer. `-m "not slow"` skips them for a quick check
# while developing; the full suite (no `-m`) always runs them.
SLOW_FILES = {
    "test_day_settings.py",
    "test_local_planner.py",
    "test_rest_after_long_run.py",
    "test_web_actions.py",
}


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "slow: plan-optimizer heavy; skip with -m 'not slow'")


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        if item.path.name in SLOW_FILES:
            item.add_marker(pytest.mark.slow)

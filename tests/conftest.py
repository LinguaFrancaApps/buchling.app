import os

import pytest


@pytest.fixture(autouse=True)
def _force_offline_generation(monkeypatch):
    """Keep the unit suite deterministic and offline.

    Chapter generation shells out to the `claude` CLI when it's on PATH; in the
    test suite we always want the deterministic wordbank fallback instead, so the
    tests neither touch the network nor spend subscription calls.
    """
    monkeypatch.setenv("WORDGUESS_OFFLINE", "1")
    # The reader is behind an OpenLibrary login gate; the offline suite can't do
    # a real login, so bypass the gate for route tests.
    monkeypatch.setenv("BUCHLING_SKIP_AUTH", "1")
    # The reader runs on Postgres; point every init_db() at the dev database.
    # The reader fixtures call db.init_db(":memory:"), which on Postgres means
    # "reconnect and reset the public schema" so each test starts clean.
    monkeypatch.setenv(
        "DATABASE_URL",
        os.environ.get("DATABASE_URL",
                       "postgresql://lingua:dev@127.0.0.1:55432/linguafranca"),
    )
    # Explicitly permit the destructive per-test schema reset (guarded in db.py
    # so production can never DROP SCHEMA even if DATABASE_URL points at it).
    monkeypatch.setenv("WORDGUESS_ALLOW_DB_RESET", "1")

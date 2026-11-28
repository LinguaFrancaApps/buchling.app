"""Verified, rotating PostgreSQL backups.

The Postgres counterpart of the SQLite ``backup.py`` — same contract, same
rotation guarantee. For each database we keep exactly two snapshots —
``<name>-current.dump`` and ``<name>-last.dump`` (custom-format ``pg_dump -Fc``
archives). Each run:

1. takes a consistent dump (``pg_dump -Fc`` runs inside one transaction snapshot,
   safe while the app is writing) to a temp file,
2. **verifies** it: the file is non-empty, ``pg_restore -l`` can read its table
   of contents (a truncated/corrupt archive fails here), and it lists at least as
   many ``TABLE`` entries as the live database currently has (a short dump is
   rejected),
3. only if verification passes, rotates: the old ``current`` becomes ``last``
   (atomically, replacing the previous ``last``) and the new dump becomes
   ``current``.

A dump that fails verification is discarded and the two existing good backups
are left untouched — so we never overwrite a working backup with a bad one. Run
it on a schedule (see the README); the rotation/verification logic is importable
and unit-testable, and restore is a plain ``pg_restore``.
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

DEFAULT_DSN = "postgresql://lingua:dev@127.0.0.1:55432/linguafranca"


def _default_dbs() -> list[str]:
    raw = os.environ.get("BACKUP_DBS")
    if raw:
        return [p.strip() for p in raw.split(",") if p.strip()]
    # Buchling's store: the DATABASE_URL DSN (reader runs on Postgres).
    return [os.environ.get("DATABASE_URL") or DEFAULT_DSN]


def _db_name(dsn: str) -> str:
    """The database name embedded in a DSN, for naming snapshot files."""
    path = urlparse(dsn).path.lstrip("/")
    return path or "database"


def _backup_dir(dbs: list[str]) -> Path:
    # Explicit BACKUP_DIR wins (e.g. a host-mounted /backups for off-container
    # copies); otherwise keep snapshots under ./backups.
    env = os.environ.get("BACKUP_DIR")
    if env:
        return Path(env)
    return Path("backups").resolve()


def _live_tables(dsn: str) -> int:
    """How many user tables the live database currently has."""
    import psycopg

    with psycopg.connect(dsn) as con:
        row = con.execute(
            "SELECT COUNT(*) FROM information_schema.tables "
            "WHERE table_schema NOT IN ('pg_catalog', 'information_schema') "
            "AND table_type = 'BASE TABLE'"
        ).fetchone()
    return int(row[0])


def dump(dsn: str, dst_path: str) -> None:
    """Consistent custom-format dump of a live PostgreSQL database."""
    subprocess.run(
        ["pg_dump", "--format=custom", "--no-owner", "--no-privileges",
         "--file", dst_path, "--dbname", dsn],
        check=True, capture_output=True, text=True,
    )


def _toc_tables(path: str) -> int:
    """Number of TABLE entries in a custom-format archive's table of contents."""
    out = subprocess.run(
        ["pg_restore", "--list", path],
        check=True, capture_output=True, text=True,
    ).stdout
    # Each TOC line for a table looks like: "123; 1259 16432 TABLE public foo lingua"
    return sum(1 for ln in out.splitlines()
               if " TABLE " in f" {ln} " and not ln.lstrip().startswith(";"))


def verify(path: str, min_tables: int = 0) -> tuple[bool, str]:
    """True only if the dump is non-empty, readable by pg_restore, and looks
    complete (>= min_tables tables in its table of contents)."""
    try:
        if os.path.getsize(path) == 0:
            return False, "empty file"
        tables = _toc_tables(path)
        if tables < min_tables:
            return False, f"only {tables} tables, expected >= {min_tables}"
    except subprocess.CalledProcessError as e:
        return False, f"pg_restore -l failed: {(e.stderr or '').strip()[:200]}"
    except Exception as e:  # noqa: BLE001 -- any failure means "not a good backup"
        return False, f"{type(e).__name__}: {e}"
    return True, "ok"


def backup_one(dsn: str, backup_dir: Path) -> dict:
    """Dump + verify + rotate one database. Returns a result dict; never rotates
    (and never raises) on a bad dump."""
    name = _db_name(dsn)
    result = {"db": dsn, "name": name, "ok": False, "detail": ""}

    backup_dir.mkdir(parents=True, exist_ok=True)
    current = backup_dir / f"{name}-current.dump"
    last = backup_dir / f"{name}-last.dump"
    tmp = backup_dir / f"{name}-new.{os.getpid()}.{int(time.time())}.tmp"

    try:
        try:
            expected = _live_tables(dsn)
        except Exception as e:  # noqa: BLE001 -- can't reach the DB
            result["detail"] = f"cannot reach source DB: {type(e).__name__}: {e}"
            return result
        try:
            dump(dsn, str(tmp))
        except subprocess.CalledProcessError as e:
            result["detail"] = f"pg_dump failed: {(e.stderr or '').strip()[:200]}"
            return result
        ok, detail = verify(str(tmp), min_tables=expected)
        if not ok:
            result["detail"] = f"verification failed: {detail}"
            return result
        # Verified -> rotate. os.replace is atomic and overwrites the target.
        if current.exists():
            os.replace(current, last)      # old current -> last (drops old last)
        os.replace(tmp, current)           # new verified dump -> current
        result.update(ok=True, detail=detail,
                      size=os.path.getsize(current), tables=expected)
        return result
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def main(argv: list[str] | None = None) -> int:
    dbs = (argv or sys.argv[1:]) or _default_dbs()
    backup_dir = _backup_dir(dbs)
    failures = 0
    for dsn in dbs:
        r = backup_one(dsn, backup_dir)
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        if r["ok"]:
            print(f"[{stamp}] OK   {r['name']}: current updated "
                  f"({r.get('size', 0)} bytes, {r.get('tables', 0)} tables), "
                  f"previous kept as {r['name']}-last.dump")
        else:
            failures += 1
            print(f"[{stamp}] FAIL {r['name']}: {r['detail']} "
                  f"-- existing backups left untouched", file=sys.stderr)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())

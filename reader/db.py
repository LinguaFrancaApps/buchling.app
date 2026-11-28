"""PostgreSQL data layer for the German graded reader.

Deliberately lightweight (``psycopg`` v3) -- no ORM, no migrations framework.
The schema is small and created on demand via ``init_db`` with plain
``CREATE TABLE IF NOT EXISTS`` DDL. A single process-wide connection is reused
because Flask-SocketIO runs in ``threading`` mode; every write goes through
``_write`` / an explicit ``with _lock`` block under a shared lock so concurrent
chapter generation and word-click updates don't interleave.

Progress is scoped per user (GitHub login) via composite primary keys on
``word_stats`` (user, lemma) and ``daily_progress`` (user, day).

Time is stored as ISO-8601 UTC strings (``YYYY-MM-DDTHH:MM:SS``) so date
bucketing ("learned today / this week") is plain string comparison and sorting.

Note: ``user`` is a reserved word in PostgreSQL, so the column keeps that name
but is always written quoted as ``"user"`` in SQL. Rows come back as dicts
(``psycopg.rows.dict_row``), so both ``row["col"]`` and ``dict(row)`` work.
"""

import json
import os
import threading
from datetime import datetime, timezone

import psycopg
from psycopg.rows import dict_row

# Default dev/local DSN; overridable via the DATABASE_URL env var.
DEFAULT_DSN = "postgresql://lingua:dev@127.0.0.1:55432/linguafranca"

_conn: "psycopg.Connection | None" = None
_lock = threading.RLock()


def utcnow() -> str:
    """Current time as an ISO-8601 UTC string (second resolution)."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def today() -> str:
    """Current UTC date as ``YYYY-MM-DD``."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


SCHEMA = """
CREATE TABLE IF NOT EXISTS stories (
    id              BIGINT  GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    title           TEXT    NOT NULL,
    prompt          TEXT    NOT NULL DEFAULT '',
    genre           TEXT    NOT NULL DEFAULT '',
    target_chapters INTEGER NOT NULL DEFAULT 5,
    open_ended      INTEGER NOT NULL DEFAULT 0,   -- serial that can run past target
    level           TEXT    NOT NULL DEFAULT 'A1',
    emoji           TEXT    NOT NULL DEFAULT '📖',
    author          TEXT    NOT NULL DEFAULT '',   -- who commissioned it (GitHub login)
    is_public       INTEGER NOT NULL DEFAULT 0,   -- browsable by everyone
    is_default      INTEGER NOT NULL DEFAULT 0,   -- auto-added to everyone's shelf
    rating          REAL,                          -- legacy single rating (see story_ratings)
    summary         TEXT    NOT NULL DEFAULT '',   -- rolling plot memory for continuity
    created_at      TEXT    NOT NULL,
    completed_at    TEXT                            -- set when final chapter is reached
);

-- Many-to-many: stories explicitly shared with specific people (beyond is_public).
CREATE TABLE IF NOT EXISTS story_access (
    story_id BIGINT  NOT NULL REFERENCES stories(id) ON DELETE CASCADE,
    login    TEXT    NOT NULL,
    PRIMARY KEY (story_id, login)
);

-- Per-user story ratings (0-5, half steps), so a public story can be rated by many.
CREATE TABLE IF NOT EXISTS story_ratings (
    story_id BIGINT  NOT NULL REFERENCES stories(id) ON DELETE CASCADE,
    login    TEXT    NOT NULL,
    rating   REAL    NOT NULL,
    PRIMARY KEY (story_id, login)
);

CREATE TABLE IF NOT EXISTS chapters (
    id           BIGINT  GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    story_id     BIGINT  NOT NULL REFERENCES stories(id) ON DELETE CASCADE,
    number       INTEGER NOT NULL,                 -- 1-based position in the story
    title        TEXT    NOT NULL,
    emoji        TEXT    NOT NULL DEFAULT '📄',
    body         TEXT    NOT NULL,                 -- JSON: {paragraphs, glossary, quiz}
    created_at   TEXT    NOT NULL,
    read_at      TEXT,                             -- first time marked read-through
    -- end-of-chapter feedback (nullable until the reader submits it):
    difficulty   TEXT,                             -- too_easy | just_right | too_hard
    entertaining TEXT,                             -- up | ok | down
    mistakes     TEXT,                             -- free-text mistake report
    note         TEXT,                             -- free-text story feedback
    UNIQUE (story_id, number)
);

-- One row per distinct surface word the reader has encountered. ``lemma`` is the
-- dictionary form we group by for "words known"; ``word`` is kept as the first
-- surface form seen, for display.
CREATE TABLE IF NOT EXISTS word_stats (
    "user"          TEXT NOT NULL DEFAULT 'local',  -- GitHub login; progress is per-user
    lemma           TEXT NOT NULL,
    word            TEXT NOT NULL,
    level           TEXT NOT NULL DEFAULT '?',
    gloss           TEXT NOT NULL DEFAULT '',
    times_seen      INTEGER NOT NULL DEFAULT 0,
    times_looked_up INTEGER NOT NULL DEFAULT 0,
    times_correct   INTEGER NOT NULL DEFAULT 0,     -- right in a quiz/practice question
    times_wrong     INTEGER NOT NULL DEFAULT 0,     -- wrong in a quiz/practice question
    last_correct    INTEGER,                         -- most recent evaluation: 1 right / 0 wrong
    last_practiced  TEXT,                           -- ISO time of last practice
    clean_streak    INTEGER NOT NULL DEFAULT 0,     -- sightings since the last lookup/wrong answer
    known           INTEGER NOT NULL DEFAULT 0,     -- the knowledge bit (does the reader know it?)
    known_on        TEXT,                            -- date `known` first flipped to 1
    first_seen      TEXT NOT NULL,
    last_seen       TEXT NOT NULL,
    learned_on      TEXT,                           -- (legacy, unused) old ratio-based known flag
    mastered_on     TEXT,                           -- (legacy, unused) old 10x mastery flag
    PRIMARY KEY ("user", lemma)
);

-- Persistent German->English dictionary, shared across every story/chapter. This
-- is reference data (a word's meaning), separate from word_stats (the reader's
-- progress): a lemma is translated at most once, ever, then reused everywhere.
CREATE TABLE IF NOT EXISTS dictionary (
    lemma      TEXT PRIMARY KEY,                 -- normalized surface form
    word       TEXT NOT NULL DEFAULT '',         -- a representative surface form
    level      TEXT NOT NULL DEFAULT '?',
    gloss      TEXT NOT NULL DEFAULT '',
    source     TEXT NOT NULL DEFAULT '',          -- glossary | seed | cli
    created_at TEXT NOT NULL
);

-- Daily counts so the dashboard's "words learned per day" chart is a cheap read.
CREATE TABLE IF NOT EXISTS daily_progress (
    "user"        TEXT NOT NULL DEFAULT 'local',
    day           TEXT NOT NULL,                    -- YYYY-MM-DD (UTC)
    words_learned INTEGER NOT NULL DEFAULT 0,
    words_seen    INTEGER NOT NULL DEFAULT 0,
    lookups       INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY ("user", day)
);

CREATE INDEX IF NOT EXISTS idx_chapters_story ON chapters(story_id, number);
CREATE INDEX IF NOT EXISTS idx_wordstats_user ON word_stats("user", times_looked_up DESC);
CREATE INDEX IF NOT EXISTS idx_stories_author ON stories(author);
CREATE INDEX IF NOT EXISTS idx_stories_public ON stories(is_public);
"""

# The one prior user's data is assigned to this login on migration, so Mek keeps
# his history when per-user scoping lands.
LEGACY_USER = "mekarpeles"

# Unified knowledge model: a word becomes "known" after this many consecutive
# positive signals (a clean sighting, or a correct quiz) with no negative signal
# (a lookup, a wrong answer, or "I don't know") in between. Any negative clears
# the streak and un-knows the word, so reclaiming it takes spaced repetition.
KNOWN_STREAK = int(os.environ.get("WORDGUESS_KNOWN_STREAK", "3"))


def init_db(dsn: str | None = None) -> "psycopg.Connection":
    """Open (creating the schema if needed) the reader database.

    Safe to call more than once; subsequent calls with no argument return the
    existing connection. Pass ``dsn=":memory:"`` in tests for an isolated DB:
    on Postgres that reconnects to the dev database and resets its ``public``
    schema so each test starts clean (mirroring the old in-memory SQLite DB).
    An explicit DSN connects to that database instead; otherwise the DSN comes
    from the ``DATABASE_URL`` env var, defaulting to ``DEFAULT_DSN``.
    """
    global _conn
    with _lock:
        fresh = dsn == ":memory:"
        if dsn is None and _conn is not None:
            return _conn
        target = dsn if (dsn is not None and not fresh) else os.environ.get(
            "DATABASE_URL", DEFAULT_DSN
        )
        # An explicit dsn (including the ":memory:" sentinel) always rebinds the
        # connection; the default path reuses a cached one.
        if _conn is not None and dsn is not None:
            try:
                _conn.close()
            except Exception:
                pass
            _conn = None
        if _conn is None:
            _conn = psycopg.connect(target, row_factory=dict_row)
        if fresh:
            # DROP SCHEMA is destructive; only the test harness may trigger it,
            # so a stray test run with DATABASE_URL pointed at prod can't wipe it.
            if not os.environ.get("WORDGUESS_ALLOW_DB_RESET"):
                raise RuntimeError(
                    "init_db(':memory:') resets the schema and requires "
                    "WORDGUESS_ALLOW_DB_RESET=1 (set only by the test harness); "
                    f"refusing to reset {target!r}."
                )
            _reset_schema(_conn)
        _ensure_schema(_conn)
        return _conn


def _reset_schema(conn: "psycopg.Connection") -> None:
    """Drop and recreate the ``public`` schema for a clean, isolated DB (tests)."""
    conn.rollback()  # clear any idle/aborted transaction before DDL
    conn.execute("DROP SCHEMA IF EXISTS public CASCADE; CREATE SCHEMA public;")
    conn.commit()


def _ensure_schema(conn: "psycopg.Connection") -> None:
    """Create any missing tables/indexes (idempotent)."""
    conn.execute(SCHEMA)  # psycopg runs multiple ;-separated statements (no params)
    conn.commit()


def get_db() -> "psycopg.Connection":
    """Return the live connection, initialising with defaults if necessary."""
    if _conn is None:
        return init_db()
    return _conn


def _write(sql: str, params: tuple = ()) -> None:
    """Run one write statement under the lock and commit. For single-statement
    writes only; multi-step writes keep their own ``with _lock`` block."""
    db = get_db()
    with _lock:
        try:
            db.execute(sql, params)
            db.commit()
        except Exception:
            db.rollback()
            raise


# --------------------------------------------------------------------------- #
# Stories & chapters
# --------------------------------------------------------------------------- #

DEFAULT_USER = "local"


def create_story(title, prompt, genre, target_chapters, open_ended, level,
                 emoji="📖", author="", is_public=False, is_default=False) -> int:
    db = get_db()
    with _lock:
        cur = db.execute(
            "INSERT INTO stories (title, prompt, genre, target_chapters, open_ended, "
            "level, emoji, author, is_public, is_default, created_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
            (title, prompt, genre, int(target_chapters), 1 if open_ended else 0,
             level, emoji, (author or "").strip().lower(), 1 if is_public else 0,
             1 if is_default else 0, utcnow()),
        )
        new_id = cur.fetchone()["id"]
        db.commit()
        return new_id


_STORY_SELECT = """
    SELECT s.*,
           (SELECT COUNT(*) FROM chapters c WHERE c.story_id = s.id) AS chapter_count,
           (SELECT COUNT(*) FROM chapters c WHERE c.story_id = s.id AND c.read_at IS NOT NULL)
               AS chapters_read,
           (SELECT rating FROM story_ratings r WHERE r.story_id = s.id AND r.login = %s)
               AS my_rating
    FROM stories s
"""


def list_stories(user: str = DEFAULT_USER) -> list[dict]:
    """The user's own stories plus any shared explicitly with them (NOT public)."""
    u = (user or "").strip().lower()
    db = get_db()
    rows = db.execute(
        _STORY_SELECT +
        "WHERE s.author = %s OR EXISTS (SELECT 1 FROM story_access a "
        "WHERE a.story_id = s.id AND a.login = %s) ORDER BY s.created_at DESC",
        (u, u, u),
    ).fetchall()
    return [dict(r) for r in rows]


def list_public_stories(user: str = DEFAULT_USER, limit: int | None = None) -> list[dict]:
    """Public, browsable stories (the featured set + anything shared to everyone)."""
    u = (user or "").strip().lower()
    db = get_db()
    sql = _STORY_SELECT + "WHERE s.is_public = 1 ORDER BY s.created_at ASC"
    if limit:
        sql += f" LIMIT {int(limit)}"
    return [dict(r) for r in db.execute(sql, (u,)).fetchall()]


def list_default_stories(user: str = DEFAULT_USER) -> list[dict]:
    """Public stories auto-added to everyone's shelf (excluding the user's own)."""
    u = (user or "").strip().lower()
    db = get_db()
    rows = db.execute(
        _STORY_SELECT + "WHERE s.is_public = 1 AND s.is_default = 1 AND s.author != %s "
        "ORDER BY s.created_at ASC",
        (u, u),
    ).fetchall()
    return [dict(r) for r in rows]


def count_public_stories() -> int:
    return get_db().execute(
        "SELECT COUNT(*) AS n FROM stories WHERE is_public = 1"
    ).fetchone()["n"]


def get_story(story_id: int) -> dict | None:
    db = get_db()
    row = db.execute("SELECT * FROM stories WHERE id = %s", (story_id,)).fetchone()
    return dict(row) if row else None


def can_view_story(story: dict | None, user: str) -> bool:
    """A user may read a story if it's public, theirs, or shared with them."""
    if not story:
        return False
    u = (user or "").strip().lower()
    if story.get("is_public") or (story.get("author") or "") == u:
        return True
    db = get_db()
    return db.execute(
        "SELECT 1 FROM story_access WHERE story_id = %s AND login = %s", (story["id"], u)
    ).fetchone() is not None


def is_story_owner(story: dict | None, user: str) -> bool:
    return bool(story) and (story.get("author") or "") == (user or "").strip().lower()


def share_story(story_id: int, login: str) -> None:
    _write("INSERT INTO story_access (story_id, login) VALUES (%s,%s) "
           "ON CONFLICT (story_id, login) DO NOTHING",
           (story_id, (login or "").strip().lower()))


def update_story_summary(story_id: int, summary: str) -> None:
    _write("UPDATE stories SET summary = %s WHERE id = %s", (summary, story_id))


def set_story_rating(story_id: int, user: str, rating) -> None:
    """Store a user's 0-5 star rating (0.5 steps) for a story, or clear with None."""
    u = (user or "").strip().lower()
    if rating is None:
        _write("DELETE FROM story_ratings WHERE story_id = %s AND login = %s",
               (story_id, u))
        return
    try:
        rating = max(0.0, min(5.0, round(float(rating) * 2) / 2))
    except (TypeError, ValueError):
        return
    _write(
        "INSERT INTO story_ratings (story_id, login, rating) VALUES (%s,%s,%s) "
        "ON CONFLICT (story_id, login) DO UPDATE SET rating = excluded.rating",
        (story_id, u, rating),
    )


def get_story_rating(story_id: int, user: str) -> float | None:
    row = get_db().execute(
        "SELECT rating FROM story_ratings WHERE story_id = %s AND login = %s",
        (story_id, (user or "").strip().lower()),
    ).fetchone()
    return row["rating"] if row else None


def word_stat_rows(lemmas: list[str], user: str = DEFAULT_USER) -> dict[str, dict]:
    """Return ``{lemma: row}`` of this user's word_stats for the given lemmas."""
    u = (user or "").strip().lower()
    clean = [(l or "").strip().lower() for l in lemmas]
    clean = [l for l in clean if l]
    if not clean:
        return {}
    db = get_db()
    out = {}
    for i in range(0, len(clean), 400):
        chunk = clean[i : i + 400]
        qs = ",".join(["%s"] * len(chunk))
        rows = db.execute(
            f'SELECT * FROM word_stats WHERE "user" = %s AND lemma IN ({qs})',
            [u, *chunk],
        ).fetchall()
        for r in rows:
            out[r["lemma"]] = dict(r)
    return out


def mark_story_completed(story_id: int) -> None:
    _write("UPDATE stories SET completed_at = %s WHERE id = %s AND completed_at IS NULL",
           (utcnow(), story_id))


def delete_story(story_id: int) -> None:
    _write("DELETE FROM stories WHERE id = %s", (story_id,))


def add_chapter(story_id, number, title, emoji, body: dict) -> int:
    db = get_db()
    with _lock:
        cur = db.execute(
            "INSERT INTO chapters (story_id, number, title, emoji, body, created_at) "
            "VALUES (%s,%s,%s,%s,%s,%s) RETURNING id",
            (story_id, number, title, emoji, json.dumps(body, ensure_ascii=False), utcnow()),
        )
        new_id = cur.fetchone()["id"]
        db.commit()
        return new_id


def list_chapters(story_id: int) -> list[dict]:
    db = get_db()
    rows = db.execute(
        "SELECT id, story_id, number, title, emoji, created_at, read_at, difficulty, "
        "entertaining FROM chapters WHERE story_id = %s ORDER BY number",
        (story_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def get_chapter(chapter_id: int) -> dict | None:
    db = get_db()
    row = db.execute("SELECT * FROM chapters WHERE id = %s", (chapter_id,)).fetchone()
    if not row:
        return None
    d = dict(row)
    d["body"] = json.loads(d["body"])
    return d


def get_chapter_by_number(story_id: int, number: int) -> dict | None:
    db = get_db()
    row = db.execute(
        "SELECT id FROM chapters WHERE story_id = %s AND number = %s", (story_id, number)
    ).fetchone()
    return get_chapter(row["id"]) if row else None


def chapter_count(story_id: int) -> int:
    db = get_db()
    return db.execute(
        "SELECT COUNT(*) AS n FROM chapters WHERE story_id = %s", (story_id,)
    ).fetchone()["n"]


def mark_chapter_read(chapter_id: int) -> None:
    _write("UPDATE chapters SET read_at = %s WHERE id = %s AND read_at IS NULL",
           (utcnow(), chapter_id))


def save_chapter_feedback(chapter_id, difficulty=None, entertaining=None,
                          mistakes=None, note=None) -> None:
    _write(
        "UPDATE chapters SET difficulty = COALESCE(%s, difficulty), "
        "entertaining = COALESCE(%s, entertaining), "
        "mistakes = COALESCE(%s, mistakes), note = COALESCE(%s, note) WHERE id = %s",
        (difficulty, entertaining, mistakes, note, chapter_id),
    )


# --------------------------------------------------------------------------- #
# Dictionary (shared gloss store)
# --------------------------------------------------------------------------- #

def dictionary_get_many(lemmas: list[str]) -> dict[str, dict]:
    """Return ``{lemma: {word, level, gloss, source}}`` for the lemmas we know."""
    clean = [(l or "").strip().lower() for l in lemmas]
    clean = [l for l in clean if l]
    if not clean:
        return {}
    db = get_db()
    out = {}
    # Chunk to keep the parameter list and query size reasonable.
    for i in range(0, len(clean), 400):
        chunk = clean[i : i + 400]
        qs = ",".join(["%s"] * len(chunk))
        rows = db.execute(
            f"SELECT lemma, word, level, gloss, source FROM dictionary "
            f"WHERE lemma IN ({qs})",
            chunk,
        ).fetchall()
        for r in rows:
            out[r["lemma"]] = dict(r)
    return out


def dictionary_put_many(entries: list[dict]) -> int:
    """Insert dictionary entries, ignoring any lemma that already has a gloss.

    ``entries`` are ``{lemma, word, level, gloss, source}`` dicts. Existing rows
    with a non-empty gloss are left untouched (a word is translated once). Returns
    the number of rows newly written.
    """
    db = get_db()
    now = utcnow()
    written = 0
    with _lock:
        for e in entries:
            lemma = (e.get("lemma") or e.get("word") or "").strip().lower()
            gloss = (e.get("gloss") or "").strip()
            # Keys must be a single clickable token (no phrases like "das brot").
            if not lemma or " " in lemma or not gloss:
                continue
            cur = db.execute(
                """
                INSERT INTO dictionary (lemma, word, level, gloss, source, created_at)
                VALUES (%s,%s,%s,%s,%s,%s)
                ON CONFLICT (lemma) DO UPDATE SET
                    gloss  = CASE WHEN dictionary.gloss = '' THEN excluded.gloss
                                  ELSE dictionary.gloss END,
                    level  = CASE WHEN dictionary.level = '?' THEN excluded.level
                                  ELSE dictionary.level END,
                    word   = CASE WHEN dictionary.word  = '' THEN excluded.word
                                  ELSE dictionary.word END,
                    source = CASE WHEN dictionary.gloss = '' THEN excluded.source
                                  ELSE dictionary.source END
                """,
                (lemma, e.get("word", lemma), e.get("level", "?"), gloss,
                 e.get("source", ""), now),
            )
            written += cur.rowcount or 0
        db.commit()
    return written


# --------------------------------------------------------------------------- #
# Word tracking
# --------------------------------------------------------------------------- #

# Back-compat alias: the old "known after N clean sightings" bar is now the streak.
KNOWN_MIN_SEEN = KNOWN_STREAK


def _bump_daily(db, user: str, field: str, amount: int) -> None:
    db.execute(
        f'INSERT INTO daily_progress ("user", day, {field}) VALUES (%s, %s, %s) '
        f'ON CONFLICT ("user", day) DO UPDATE SET {field} = daily_progress.{field} + %s',
        (user, today(), amount, amount),
    )


def _streak_up(db, user: str, lemma: str) -> None:
    """A positive signal (clean sighting or correct quiz): grow the streak and,
    when it reaches the threshold, mark the word known (once)."""
    db.execute(
        'UPDATE word_stats SET clean_streak = clean_streak + 1 '
        'WHERE "user" = %s AND lemma = %s',
        (user, lemma),
    )
    row = db.execute(
        'SELECT clean_streak, known FROM word_stats WHERE "user" = %s AND lemma = %s',
        (user, lemma),
    ).fetchone()
    if row and not row["known"] and row["clean_streak"] >= KNOWN_STREAK:
        db.execute(
            'UPDATE word_stats SET known = 1, known_on = %s WHERE "user" = %s AND lemma = %s',
            (today(), user, lemma),
        )
        _bump_daily(db, user, "words_learned", 1)


def _streak_reset(db, user: str, lemma: str) -> None:
    """A negative signal (lookup, wrong answer, or 'I don't know'): clear the
    streak and un-know the word, so reclaiming it needs spaced repetition."""
    db.execute(
        'UPDATE word_stats SET clean_streak = 0, known = 0 WHERE "user" = %s AND lemma = %s',
        (user, lemma),
    )


def record_seen(words: list[dict], user: str = DEFAULT_USER) -> None:
    """Record that a batch of words was displayed to this user."""
    if not words:
        return
    u = (user or DEFAULT_USER).strip().lower()
    db = get_db()
    now = utcnow()
    with _lock:
        seen_total = 0
        for w in words:
            lemma = (w.get("lemma") or w.get("word") or "").strip().lower()
            if not lemma:
                continue
            seen_total += 1
            db.execute(
                """
                INSERT INTO word_stats ("user", lemma, word, level, gloss, times_seen,
                                        first_seen, last_seen)
                VALUES (%s,%s,%s,%s,%s,1,%s,%s)
                ON CONFLICT ("user", lemma) DO UPDATE SET
                    times_seen = word_stats.times_seen + 1,
                    last_seen  = excluded.last_seen,
                    level      = CASE WHEN word_stats.level = '?' THEN excluded.level
                                      ELSE word_stats.level END,
                    gloss      = CASE WHEN word_stats.gloss = '' THEN excluded.gloss
                                      ELSE word_stats.gloss END
                """,
                (u, lemma, w.get("word", lemma), w.get("level", "?"), w.get("gloss", ""), now, now),
            )
            _streak_up(db, u, lemma)   # a clean sighting is a positive signal
        if seen_total:
            _bump_daily(db, u, "words_seen", seen_total)
        db.commit()


def record_lookup(lemma: str, word: str = "", level: str = "?", gloss: str = "",
                  user: str = DEFAULT_USER) -> dict:
    """Record that this user clicked a word to reveal its gloss."""
    lemma = (lemma or word).strip().lower()
    u = (user or DEFAULT_USER).strip().lower()
    db = get_db()
    now = utcnow()
    with _lock:
        db.execute(
            """
            INSERT INTO word_stats ("user", lemma, word, level, gloss, times_seen,
                                    times_looked_up, first_seen, last_seen)
            VALUES (%s,%s,%s,%s,%s,0,1,%s,%s)
            ON CONFLICT ("user", lemma) DO UPDATE SET
                times_looked_up = word_stats.times_looked_up + 1,
                last_seen = excluded.last_seen,
                gloss = CASE WHEN word_stats.gloss = '' THEN excluded.gloss
                             ELSE word_stats.gloss END
            """,
            (u, lemma, word or lemma, level, gloss, now, now),
        )
        _streak_reset(db, u, lemma)   # a lookup is a negative signal
        _bump_daily(db, u, "lookups", 1)
        db.commit()
        row = db.execute('SELECT * FROM word_stats WHERE "user" = %s AND lemma = %s',
                         (u, lemma)).fetchone()
        return dict(row)


def set_word_gloss(lemma: str, level: str, gloss: str, user: str = DEFAULT_USER) -> None:
    """Cache a gloss for one of this user's words, only if currently missing."""
    lemma = (lemma or "").strip().lower()
    gloss = (gloss or "").strip()
    if not lemma or not gloss:
        return
    db = get_db()
    with _lock:
        db.execute(
            "UPDATE word_stats SET "
            "gloss = CASE WHEN gloss = '' THEN %s ELSE gloss END, "
            "level = CASE WHEN level = '?' THEN %s ELSE level END "
            'WHERE "user" = %s AND lemma = %s',
            (gloss, level or "?", (user or DEFAULT_USER).strip().lower(), lemma),
        )
        db.commit()


# --------------------------------------------------------------------------- #
# Practice / review
# --------------------------------------------------------------------------- #

# A word's "needs review" score: every look-up and every wrong practice answer
# pushes it up; getting it right in practice pulls it down.
_DIFFICULTY = "(times_looked_up + 2 * times_wrong - times_correct)"


def practice_candidates(user: str = DEFAULT_USER, limit: int = 12) -> list[dict]:
    """This user's words most worth reviewing, hardest first.

    Only words the reader has met (seen or looked up) and that have a gloss.
    Ranked by difficulty, then least-recently practiced, then how often seen.
    """
    db = get_db()
    rows = db.execute(
        f"""
        SELECT lemma, word, level, gloss, times_seen, times_looked_up,
               times_correct, times_wrong, last_practiced
        FROM word_stats
        WHERE "user" = %s AND gloss != '' AND (times_seen > 0 OR times_looked_up > 0)
        ORDER BY {_DIFFICULTY} DESC, COALESCE(last_practiced, '') ASC,
                 times_seen DESC
        LIMIT %s
        """,
        ((user or DEFAULT_USER).strip().lower(), limit),
    ).fetchall()
    return [dict(r) for r in rows]


def practice_pool_size(user: str = DEFAULT_USER) -> int:
    """How many of this user's words are eligible for practice right now."""
    db = get_db()
    return db.execute(
        'SELECT COUNT(*) AS n FROM word_stats '
        'WHERE "user" = %s AND gloss != \'\' AND (times_seen > 0 OR times_looked_up > 0)',
        ((user or DEFAULT_USER).strip().lower(),),
    ).fetchone()["n"]


def distractor_pool(limit: int = 400) -> list[dict]:
    """A pool of {word, gloss, level} to draw wrong multiple-choice options from.

    Prefers the shared dictionary (bigger, cleaner), which exists for a single
    user alongside word_stats.
    """
    db = get_db()
    rows = db.execute(
        "SELECT word, gloss, level FROM dictionary WHERE gloss != '' AND word != '' "
        "LIMIT %s",
        (limit,),
    ).fetchall()
    return [dict(r) for r in rows]


def record_practice(lemma: str, correct: bool, user: str = DEFAULT_USER) -> None:
    """Record one practice answer for one of this user's words."""
    lemma = (lemma or "").strip().lower()
    if not lemma:
        return
    u = (user or DEFAULT_USER).strip().lower()
    field = "times_correct" if correct else "times_wrong"
    db = get_db()
    with _lock:
        db.execute(
            f"UPDATE word_stats SET {field} = {field} + 1, last_correct = %s, "
            'last_practiced = %s WHERE "user" = %s AND lemma = %s',
            (1 if correct else 0, utcnow(), u, lemma),
        )
        if correct:
            _streak_up(db, u, lemma)      # a correct quiz is a positive signal
        else:
            _streak_reset(db, u, lemma)   # wrong / "I don't know" clears the streak
        db.commit()


def wrong_words(user: str = DEFAULT_USER, limit: int = 20) -> list[dict]:
    """This user's words gotten wrong in practice, most-missed first."""
    db = get_db()
    rows = db.execute(
        'SELECT lemma, word, level, gloss, times_wrong, times_correct, '
        'times_looked_up FROM word_stats WHERE "user" = %s AND times_wrong > 0 '
        "ORDER BY times_wrong DESC, times_looked_up DESC LIMIT %s",
        ((user or DEFAULT_USER).strip().lower(), limit),
    ).fetchall()
    return [dict(r) for r in rows]


def seed_placement(user: str, known_rows: list[dict], seen_rows: list[dict]) -> None:
    """Seed a new reader's vocabulary from a placement test.

    ``known_rows`` (levels they've passed + words they confirmed) are marked known
    immediately (streak maxed). ``seen_rows`` (words they thought they knew but
    missed) are recorded as merely seen, so they enter the review pool. Both also
    populate the shared dictionary so practice distractors have material.
    """
    u = (user or DEFAULT_USER).strip().lower()
    db = get_db()
    now, day = utcnow(), today()
    dict_entries = []
    with _lock:
        for w in known_rows:
            lemma = (w.get("lemma") or "").strip().lower()
            if not lemma:
                continue
            db.execute(
                """
                INSERT INTO word_stats ("user", lemma, word, level, gloss, times_seen,
                                        clean_streak, known, known_on, first_seen, last_seen)
                VALUES (%s,%s,%s,%s,%s,%s,%s,1,%s,%s,%s)
                ON CONFLICT ("user", lemma) DO UPDATE SET
                    known = 1,
                    known_on = COALESCE(word_stats.known_on, excluded.known_on),
                    clean_streak = GREATEST(word_stats.clean_streak, %s),
                    gloss = CASE WHEN word_stats.gloss = '' THEN excluded.gloss ELSE word_stats.gloss END
                """,
                (u, lemma, w.get("word", lemma), w.get("level", "?"), w.get("gloss", ""),
                 KNOWN_STREAK, KNOWN_STREAK, day, now, now, KNOWN_STREAK),
            )
            dict_entries.append({**w, "lemma": lemma, "source": "seed"})
        for w in seen_rows:
            lemma = (w.get("lemma") or "").strip().lower()
            if not lemma:
                continue
            db.execute(
                """
                INSERT INTO word_stats ("user", lemma, word, level, gloss, times_seen,
                                        first_seen, last_seen)
                VALUES (%s,%s,%s,%s,%s,1,%s,%s)
                ON CONFLICT ("user", lemma) DO UPDATE SET
                    times_seen = word_stats.times_seen + 1,
                    last_seen = excluded.last_seen,
                    gloss = CASE WHEN word_stats.gloss = '' THEN excluded.gloss ELSE word_stats.gloss END
                """,
                (u, lemma, w.get("word", lemma), w.get("level", "?"), w.get("gloss", ""), now, now),
            )
            dict_entries.append({**w, "lemma": lemma, "source": "seed"})
        db.commit()
    if dict_entries:
        dictionary_put_many(dict_entries)


_WORD_FILTERS = {
    "read": ("times_seen > 0", "last_seen DESC"),
    "learned": ("known = 1", "COALESCE(known_on,'') DESC, last_seen DESC"),
    "hardest": ("(times_looked_up > 0 OR times_wrong > 0)",
                "(times_looked_up + 2 * times_wrong) DESC, times_seen DESC"),
    "learning": ("times_seen > 0 AND known = 0", "last_seen DESC"),
}


def list_words(user: str, kind: str = "read", limit: int = 60, offset: int = 0):
    """A page of this user's words for a given filter, plus the total count.
    Returns ``(rows, total)``. ``kind`` is one of _WORD_FILTERS."""
    where, order = _WORD_FILTERS.get(kind, _WORD_FILTERS["read"])
    u = (user or DEFAULT_USER).strip().lower()
    db = get_db()
    total = db.execute(
        f'SELECT COUNT(*) AS n FROM word_stats WHERE "user" = %s AND {where}', (u,)
    ).fetchone()["n"]
    rows = db.execute(
        f"SELECT lemma, word, level, gloss, times_seen, times_looked_up, times_wrong, "
        f"times_correct, clean_streak, known FROM word_stats "
        f'WHERE "user" = %s AND {where} ORDER BY {order} LIMIT %s OFFSET %s',
        (u, limit, offset),
    ).fetchall()
    return [dict(r) for r in rows], total


def known_lemmas(user: str = DEFAULT_USER) -> set[str]:
    """The lemmas this user knows (the `known` bit) -- drives generation difficulty."""
    db = get_db()
    rows = db.execute(
        'SELECT lemma FROM word_stats WHERE "user" = %s AND known = 1',
        ((user or DEFAULT_USER).strip().lower(),),
    ).fetchall()
    return {r["lemma"] for r in rows}


def seen_lemmas(user: str = DEFAULT_USER) -> set[str]:
    db = get_db()
    rows = db.execute('SELECT lemma FROM word_stats WHERE "user" = %s',
                      ((user or DEFAULT_USER).strip().lower(),)).fetchall()
    return {r["lemma"] for r in rows}

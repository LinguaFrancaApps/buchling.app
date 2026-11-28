"""Dashboard aggregations over the reader database.

All reads; nothing here mutates state. Date bucketing relies on ISO-8601 strings
sorting lexically, so "learned this week" is a string comparison against a cutoff.
Word/learning metrics are scoped to one user; story/chapter counts are global
(chapter read state isn't per-user yet).
"""

from datetime import datetime, timedelta, timezone

from . import db


def _cutoff(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")


def dashboard(user: str = db.DEFAULT_USER) -> dict:
    conn = db.get_db()
    u = (user or db.DEFAULT_USER).strip().lower()

    stories_completed = conn.execute(
        "SELECT COUNT(*) AS n FROM stories WHERE completed_at IS NOT NULL AND author = %s",
        (u,),
    ).fetchone()["n"]
    stories_total = conn.execute(
        "SELECT COUNT(*) AS n FROM stories WHERE author = %s", (u,)
    ).fetchone()["n"]
    chapters_read = conn.execute(
        "SELECT COUNT(*) AS n FROM chapters WHERE read_at IS NOT NULL"
    ).fetchone()["n"]

    words_known = conn.execute(
        "SELECT COUNT(*) AS n FROM word_stats WHERE \"user\" = %s AND known = 1",
        (u,),
    ).fetchone()["n"]

    def learned_since(days):
        return conn.execute(
            "SELECT COUNT(*) AS n FROM word_stats "
            "WHERE \"user\" = %s AND known_on IS NOT NULL AND known_on >= %s",
            (u, _cutoff(days)),
        ).fetchone()["n"]

    learned = {
        "today": learned_since(0), "week": learned_since(7),
        "month": learned_since(30), "year": learned_since(365),
    }

    # Per time window: distinct words *read* (encountered) and *learned* (mastered).
    def _window(days: int | None) -> dict:
        read_sql = "SELECT COUNT(*) AS n FROM word_stats WHERE \"user\" = %s AND times_seen > 0"
        learned_sql = "SELECT COUNT(*) AS n FROM word_stats WHERE \"user\" = %s AND known = 1"
        if days is None:
            read = conn.execute(read_sql, (u,)).fetchone()["n"]
            learned_n = conn.execute(learned_sql, (u,)).fetchone()["n"]
        else:
            cut = _cutoff(days)
            read = conn.execute(read_sql + " AND first_seen >= %s", (u, cut)).fetchone()["n"]
            learned_n = conn.execute(learned_sql + " AND known_on >= %s", (u, cut)).fetchone()["n"]
        return {"read": read, "learned": learned_n}

    windows = {"all": _window(None), "30d": _window(30), "7d": _window(7)}
    new_words = conn.execute(
        "SELECT COUNT(*) AS n FROM word_stats "
        "WHERE \"user\" = %s AND times_seen > 0 AND known = 0",
        (u,),
    ).fetchone()["n"]
    words_learned_total = windows["all"]["learned"]

    # Words-learned-per-day for the last 30 days, zero-filled for a clean chart.
    rows = {
        r["day"]: r["words_learned"]
        for r in conn.execute(
            "SELECT day, words_learned FROM daily_progress WHERE \"user\" = %s AND day >= %s ORDER BY day",
            (u, _cutoff(29)),
        ).fetchall()
    }
    series = []
    base = datetime.now(timezone.utc).date()
    for i in range(29, -1, -1):
        d = (base - timedelta(days=i)).strftime("%Y-%m-%d")
        series.append({"day": d, "count": rows.get(d, 0)})

    hardest = [
        dict(r)
        for r in conn.execute(
            "SELECT lemma, word, level, gloss, times_looked_up, times_seen "
            "FROM word_stats WHERE \"user\" = %s AND times_looked_up > 0 "
            "ORDER BY times_looked_up DESC, times_seen DESC LIMIT 20",
            (u,),
        ).fetchall()
    ]

    total_seen = conn.execute(
        "SELECT COUNT(*) AS n FROM word_stats WHERE \"user\" = %s", (u,)
    ).fetchone()["n"]
    total_lookups = conn.execute(
        "SELECT COALESCE(SUM(times_looked_up),0) AS n FROM word_stats WHERE \"user\" = %s", (u,)
    ).fetchone()["n"]

    by_level = {
        r["level"]: r["n"]
        for r in conn.execute(
            "SELECT level, COUNT(*) AS n FROM word_stats "
            "WHERE \"user\" = %s AND known = 1 GROUP BY level",
            (u,),
        ).fetchall()
    }

    wrong = db.wrong_words(u, limit=20)
    review_pool = db.practice_pool_size(u)

    return {
        "stories_completed": stories_completed,
        "stories_total": stories_total,
        "chapters_read": chapters_read,
        "words_known": words_known,
        "learned": learned,
        "windows": windows,
        "new_words": new_words,
        "words_learned_total": words_learned_total,
        "series": series,
        "hardest": hardest,
        "wrong": wrong,
        "review_pool": review_pool,
        "total_seen": total_seen,
        "total_lookups": total_lookups,
        "by_level": by_level,
        "known_streak": db.KNOWN_STREAK,
    }

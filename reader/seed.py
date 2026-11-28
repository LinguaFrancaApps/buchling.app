"""Seed a few public, A1 starter stories that everyone can browse.

Run once (idempotent -- skips stories that already exist):

    python -c "from reader.seed import seed_public_stories; seed_public_stories()"

Generation uses the normal pipeline (the bundled Claude CLI), so this spends
subscription calls and takes a few minutes. Stories are authored by the special
``buchling`` account and marked public.
"""

import logging

from . import db, routes

log = logging.getLogger("wordguess.reader.seed")

PUBLIC_AUTHOR = "buchling"

SEED_STORIES = [
    {"title": "Der verlorene Schlüssel", "emoji": "🔑", "genre": "mystery", "chapters": 3,
     "prompt": "A woman cannot find her house key and searches her flat and street; "
               "a kind neighbour helps her look. Warm, everyday, gentle suspense."},
    {"title": "Ein Tag am Meer", "emoji": "🏖️", "genre": "slice of life", "chapters": 3,
     "prompt": "A family spends a sunny day at the seaside: swimming, ice cream, and a "
               "small sandcastle contest. Cheerful and simple."},
    {"title": "Die Katze auf dem Dach", "emoji": "🐈", "genre": "adventure", "chapters": 3,
     "default": True,  # auto-added to everyone's shelf
     "prompt": "A child notices a cat stuck on a roof and figures out a gentle, clever "
               "way to help it down, with a neighbour's ladder."},
    {"title": "Pizza für Opa", "emoji": "🍕", "genre": "comedy", "chapters": 3,
     "prompt": "Two siblings secretly make a pizza for their grandfather's birthday and "
               "almost burn it, then save the day. Funny and warm."},
    {"title": "Der neue Roboter", "emoji": "🤖", "genre": "scifi", "chapters": 3,
     "prompt": "A friendly new household robot tries to help with chores and learns from "
               "funny little mistakes. Light, kind, and a bit silly."},
]


def _existing_id(title: str):
    row = db.get_db().execute(
        "SELECT id FROM stories WHERE author = %s AND title = %s",
        (PUBLIC_AUTHOR, title),
    ).fetchone()
    return row["id"] if row else None


def seed_public_stories(force: bool = False) -> list[int]:
    db.init_db()
    created = []
    for spec in SEED_STORIES:
        if not force and _existing_id(spec["title"]):
            log.info("seed: %r already exists, skipping", spec["title"])
            continue
        sid = db.create_story(
            title=spec["title"], prompt=spec["prompt"], genre=spec["genre"],
            target_chapters=spec["chapters"], open_ended=False, level="A1",
            emoji=spec["emoji"], author=PUBLIC_AUTHOR, is_public=True,
            is_default=spec.get("default", False),
        )
        log.info("seed: creating %r (id=%s)", spec["title"], sid)
        for n in range(1, spec["chapters"] + 1):
            story = db.get_story(sid)  # refresh rolling summary each chapter
            routes._generate_and_store(story, n)
            log.info("seed:   %r chapter %d done", spec["title"], n)
        created.append(sid)
    log.info("seed: created %d new public stories", len(created))
    return created


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    seed_public_stories()

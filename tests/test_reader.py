"""Tests for the German graded reader extension.

These run fully offline: generation falls back to the deterministic offline
chapter when no Anthropic credentials are present, so no network or API key is
required. Each test gets a fresh in-memory SQLite database.
"""

import pytest

from reader import db, generate, stats
from reader import wordbank_de as wb


@pytest.fixture
def fresh_db():
    # A new :memory: connection replaces the module-global one each test.
    db.init_db(":memory:")
    yield
    # Leave a clean default DB for anything that runs afterwards.
    db._conn = None


@pytest.fixture
def client(fresh_db):
    import app as appmod
    application, _socketio = appmod.create_app()
    application.testing = True
    return application.test_client()


# --------------------------------------------------------------------------- #
# Wordbank
# --------------------------------------------------------------------------- #

def test_normalize_strips_punctuation_and_lowercases():
    assert wb.normalize("Hund.") == "hund"
    assert wb.normalize("»Katze«") == "katze"
    assert wb.normalize("Straße,") == "straße"
    assert wb.normalize("!?") == ""


def test_level_and_gloss_lookup():
    assert wb.level_of("Hund") == "A1"
    assert wb.gloss_of("wald") == "forest"
    assert wb.level_of("nonexistentword") == "?"


def test_assess_level_ladder():
    assert wb.assess_level(set()) == "A1"
    # Knowing a big share of A1 + A2 but little B1 should land around A2.
    known = set(wb.words_at_level("A1")) | set(wb.words_at_level("A2"))
    assert wb.assess_level(known) in ("A2", "B1")


def test_next_level():
    assert wb.next_level("A1") == "A2"
    assert wb.next_level("C1") == "C1"  # clamps at the top


# --------------------------------------------------------------------------- #
# Word tracking / "known" logic
# --------------------------------------------------------------------------- #

def test_word_becomes_known_after_enough_clean_sightings(fresh_db):
    word = {"lemma": "katze", "word": "Katze", "level": "A1", "gloss": "cat"}
    for _ in range(db.KNOWN_MIN_SEEN):
        db.record_seen([word])
    assert "katze" in db.known_lemmas()


def test_heavily_looked_up_word_is_not_known(fresh_db):
    word = {"lemma": "wald", "word": "Wald", "level": "A2", "gloss": "forest"}
    for _ in range(5):
        db.record_seen([word])
        db.record_lookup("wald", "Wald", "A2", "forest")
    # Lookup ratio ~1.0 exceeds the threshold -> never counted as known.
    assert "wald" not in db.known_lemmas()


def test_lookup_increments_and_returns_stats(fresh_db):
    db.record_lookup("drache", "Drache", "B1", "dragon")
    row = db.record_lookup("drache", "Drache", "B1", "dragon")
    assert row["times_looked_up"] == 2
    assert row["gloss"] == "dragon"


def test_daily_progress_accumulates(fresh_db):
    db.record_seen([{"lemma": "hund", "word": "Hund", "level": "A1", "gloss": "dog"}])
    db.record_lookup("hund", "Hund", "A1", "dog")
    d = stats.dashboard()
    assert d["total_lookups"] == 1
    assert len(d["series"]) == 30  # 30-day zero-filled window


# --------------------------------------------------------------------------- #
# Generation (offline fallback)
# --------------------------------------------------------------------------- #

def test_offline_chapter_has_expected_shape(fresh_db):
    sid = db.create_story("Anna in Berlin", "p", "mystery", 3, False, "A1")
    story = db.get_story(sid)
    ch = generate.generate_chapter(story, 1, set(), "")
    assert ch["ai"] is False  # no credentials in test env
    assert ch["paragraphs"] and all(isinstance(p, str) for p in ch["paragraphs"])
    assert ch["title"] and ch["emoji"]
    assert isinstance(ch["glossary"], list)
    assert isinstance(ch["quiz"], list)


def test_offline_chapter_is_deterministic(fresh_db):
    sid = db.create_story("Anna", "p", "mystery", 3, False, "A1")
    story = db.get_story(sid)
    a = generate.generate_chapter(story, 2, set(), "")
    b = generate.generate_chapter(story, 2, set(), "")
    assert a["paragraphs"] == b["paragraphs"]


def test_extract_json_handles_fences_and_prose():
    text = 'Here you go:\n```json\n{"title": "Hallo", "paragraphs": ["x"]}\n```\nEnjoy!'
    data = generate._extract_json(text)
    assert data["title"] == "Hallo"


def test_normalise_clamps_quiz_answer_index():
    out = generate._normalise(
        {"paragraphs": ["x"], "quiz": [{"question": "q", "options": ["a", "b"], "answer": 9}]},
        "A1",
    )
    assert out["quiz"][0]["answer"] == 1  # clamped to last valid index


# --------------------------------------------------------------------------- #
# HTTP routes
# --------------------------------------------------------------------------- #

def test_pages_render(client):
    assert client.get("/").status_code == 200
    assert client.get("/dashboard").status_code == 200
    assert client.get("/new").status_code == 200


def test_create_story_generates_opening_chapter(client):
    r = client.post("/api/stories", json={
        "prompt": "a dragon who bakes bread", "genre": "fantasy",
        "level": "A1", "target_chapters": 2, "open_ended": False,
    })
    assert r.status_code == 200
    sid = r.get_json()["id"]
    assert db.chapter_count(sid) == 1
    assert client.get(f"/story/{sid}").status_code == 200
    assert client.get(f"/story/{sid}/chapter/1").status_code == 200


def test_cannot_generate_past_target(client):
    sid = client.post("/api/stories", json={
        "prompt": "x", "genre": "mystery", "level": "A1",
        "target_chapters": 1, "open_ended": False,
    }).get_json()["id"]
    # Chapter 1 was generated on create; the story is already at its target.
    r = client.post(f"/api/stories/{sid}/chapters", json={})
    assert r.status_code == 400
    assert db.get_story(sid)["completed_at"] is not None


def test_open_ended_story_can_exceed_target(client):
    sid = client.post("/api/stories", json={
        "prompt": "x", "genre": "mystery", "level": "A1",
        "target_chapters": 1, "open_ended": True,
    }).get_json()["id"]
    r = client.post(f"/api/stories/{sid}/chapters", json={})
    assert r.status_code == 200
    assert db.chapter_count(sid) == 2


def test_lookup_endpoint_records(client):
    r = client.post("/api/lookup", json={
        "lemma": "drache", "word": "Drache", "level": "B1", "gloss": "dragon",
    })
    assert r.status_code == 200
    assert r.get_json()["times_looked_up"] == 1


def test_lookup_translates_on_demand_when_no_gloss_known(client, monkeypatch):
    # A word with no glossary/wordbank/cache entry should trigger a context
    # translation, and the result should be returned and cached.
    calls = {}

    def fake_translate(word, context=""):
        calls["word"] = word
        calls["context"] = context
        return {"lemma": "quatschen", "level": "B2", "gloss": "to chatter"}

    monkeypatch.setattr(generate, "translate_word", fake_translate)
    r = client.post("/api/lookup", json={
        "lemma": "quatscht", "word": "quatscht",
        "context": "Sie quatscht den ganzen Tag.",
    })
    body = r.get_json()
    assert body["gloss"] == "to chatter"
    assert body["level"] == "B2"
    assert calls["word"] == "quatscht"
    assert "ganzen Tag" in calls["context"]
    # Cached: a second click returns the gloss without translating again.
    monkeypatch.setattr(generate, "translate_word", lambda *a, **k: None)
    again = client.post("/api/lookup", json={"lemma": "quatscht", "word": "quatscht"})
    assert again.get_json()["gloss"] == "to chatter"


def test_lookup_keeps_known_gloss_without_translating(client, monkeypatch):
    # If the client already has a gloss, we must not pay for a translation.
    monkeypatch.setattr(generate, "translate_word",
                        lambda *a, **k: pytest.fail("should not translate"))
    r = client.post("/api/lookup", json={
        "lemma": "drache", "word": "Drache", "level": "B1", "gloss": "dragon",
    })
    assert r.get_json()["gloss"] == "dragon"


def test_generate_quiz_is_offline_safe():
    # With generation forced offline, the isolated quiz generator must degrade to
    # an empty list (caller then keeps the inline quiz), never raise.
    assert generate.generate_quiz(["Anna geht nach Hause."]) == []
    assert generate.generate_quiz([]) == []


def test_normalise_quiz_drops_blank_and_short_items():
    raw = [
        {"question": "", "options": ["a", "b"], "answer": 0},        # no question
        {"question": "Ok?", "options": ["only one"], "answer": 0},    # too few options
        {"question": "Good?", "options": ["a", "b", "c"], "answer": 9},  # clamp answer
    ]
    out = generate._normalise_quiz(raw)
    assert len(out) == 1
    assert out[0]["question"] == "Good?"
    assert out[0]["answer"] == 2  # clamped to last valid index


def test_dictionary_roundtrip_and_writes_once(fresh_db):
    db.dictionary_put_many([
        {"lemma": "hund", "word": "Hund", "level": "A1", "gloss": "dog", "source": "cli"},
    ])
    got = db.dictionary_get_many(["hund", "unknown"])
    assert got["hund"]["gloss"] == "dog"
    assert "unknown" not in got
    # A second write must not overwrite an existing gloss (translate once, ever).
    db.dictionary_put_many([
        {"lemma": "hund", "word": "Hund", "level": "A1", "gloss": "hound", "source": "cli"},
    ])
    assert db.dictionary_get_many(["hund"])["hund"]["gloss"] == "dog"


def test_lookup_uses_shared_dictionary_without_translating(client, monkeypatch):
    db.dictionary_put_many([
        {"lemma": "gestern", "word": "gestern", "level": "A2",
         "gloss": "yesterday", "source": "cli"},
    ])
    monkeypatch.setattr(generate, "translate_word",
                        lambda *a, **k: pytest.fail("dictionary hit should not translate"))
    r = client.post("/api/lookup", json={"lemma": "gestern", "word": "gestern"})
    assert r.get_json()["gloss"] == "yesterday"


def test_generation_populates_shared_dictionary(client):
    # Even the offline draft glosses seed-wordbank words; those land in the
    # shared dictionary so later chapters/clicks reuse them for free.
    client.post("/api/stories", json={
        "prompt": "x", "genre": "mystery", "level": "A1", "target_chapters": 1,
    })
    n = db.get_db().execute("SELECT COUNT(*) AS n FROM dictionary").fetchone()["n"]
    assert n > 0


def test_practice_candidates_rank_hard_words_first(fresh_db):
    # Seed three met words with glosses, differing difficulty.
    db.record_seen([
        {"lemma": "hund", "word": "Hund", "level": "A1", "gloss": "dog"},
        {"lemma": "katze", "word": "Katze", "level": "A1", "gloss": "cat"},
        {"lemma": "baum", "word": "Baum", "level": "A1", "gloss": "tree"},
    ])
    for _ in range(5):
        db.record_lookup("hund", "Hund", "A1", "dog")   # much looked up -> hardest
    db.record_practice("katze", correct=False)          # one wrong
    cands = db.practice_candidates(limit=10)
    lemmas = [c["lemma"] for c in cands]
    assert lemmas[0] == "hund"
    assert "katze" in lemmas and "baum" in lemmas
    # A word with no gloss is never a candidate.
    db.record_seen([{"lemma": "xyz", "word": "xyz", "level": "?", "gloss": ""}])
    assert "xyz" not in [c["lemma"] for c in db.practice_candidates()]


def test_record_practice_counts_right_and_wrong(fresh_db):
    db.record_seen([{"lemma": "hund", "word": "Hund", "level": "A1", "gloss": "dog"}])
    db.record_practice("hund", correct=True)
    db.record_practice("hund", correct=False)
    db.record_practice("hund", correct=False)
    row = db.get_db().execute(
        "SELECT times_correct, times_wrong, last_practiced FROM word_stats WHERE lemma='hund'"
    ).fetchone()
    assert row["times_correct"] == 1
    assert row["times_wrong"] == 2
    assert row["last_practiced"]
    wrong = db.wrong_words()
    assert wrong and wrong[0]["lemma"] == "hund" and wrong[0]["times_wrong"] == 2


def test_practice_session_builds_valid_questions(client):
    for w in [("hund", "Hund", "dog"), ("katze", "Katze", "cat"),
              ("baum", "Baum", "tree"), ("haus", "Haus", "house")]:
        db.record_seen([{"lemma": w[0], "word": w[1], "level": "A1", "gloss": w[2]}])
        db.dictionary_put_many([{"lemma": w[0], "word": w[1], "level": "A1",
                                 "gloss": w[2], "source": "seed"}])
    res = client.post("/api/practice/session", json={"count": 4}).get_json()
    qs = res["questions"]
    assert qs
    for q in qs:
        assert q["options"][q["answer"]] in q["options"]
        assert q["ask"] in ("meaning", "word")
        # The correct option is the word or its gloss depending on direction.
        correct = q["options"][q["answer"]]
        assert correct in (q["word"], q["gloss"])


def test_practice_answer_records(client):
    db.record_seen([{"lemma": "hund", "word": "Hund", "level": "A1", "gloss": "dog"}])
    r = client.post("/api/practice/answer", json={"lemma": "hund", "correct": False})
    assert r.status_code == 200
    assert db.wrong_words()[0]["lemma"] == "hund"


def _wordrow(lemma, user="local"):
    return dict(db.get_db().execute(
        'SELECT * FROM word_stats WHERE "user" = %s AND lemma = %s', (user, lemma)
    ).fetchone())


def test_known_after_streak_of_clean_sightings(fresh_db):
    w = {"lemma": "haus", "word": "Haus", "level": "A1", "gloss": "house"}
    for _ in range(db.KNOWN_STREAK - 1):
        db.record_seen([w])
    assert _wordrow("haus")["known"] == 0
    db.record_seen([w])                 # reaches the streak -> known
    r = _wordrow("haus")
    assert r["known"] == 1 and r["clean_streak"] == db.KNOWN_STREAK


def test_lookup_resets_streak_and_unknows(fresh_db):
    w = {"lemma": "haus", "word": "Haus", "level": "A1", "gloss": "house"}
    for _ in range(db.KNOWN_STREAK):
        db.record_seen([w])
    assert _wordrow("haus")["known"] == 1
    db.record_lookup("haus", "Haus", "A1", "house")   # negative signal
    r = _wordrow("haus")
    assert r["known"] == 0 and r["clean_streak"] == 0
    assert "haus" not in db.known_lemmas("local")


def test_correct_quiz_counts_toward_streak_wrong_clears_it(fresh_db):
    w = {"lemma": "baum", "word": "Baum", "level": "A1", "gloss": "tree"}
    db.record_seen([w])                         # streak 1 (sighting)
    db.record_practice("baum", correct=True)    # streak 2 (correct quiz)
    assert _wordrow("baum")["known"] == 0
    db.record_practice("baum", correct=True)    # streak 3 -> known
    assert _wordrow("baum")["known"] == 1
    db.record_practice("baum", correct=False)   # a miss clears everything
    r = _wordrow("baum")
    assert r["known"] == 0 and r["clean_streak"] == 0
    # "I don't know" is also a miss (client posts correct=false) -> stays un-known.
    db.record_seen([w])                         # streak 1 again (reclaim takes repetition)
    assert _wordrow("baum")["known"] == 0


def test_dashboard_windows_present(fresh_db):
    d = stats.dashboard()
    assert set(d["windows"]) == {"all", "30d", "7d"}
    assert "read" in d["windows"]["all"] and "learned" in d["windows"]["all"]
    assert "new_words" in d and "words_learned_total" in d


def test_set_story_rating_clamps_rounds_and_clears(fresh_db):
    sid = db.create_story("T", "", "", 1, False, "A1", author="alice")
    db.set_story_rating(sid, "alice", 4.3)             # -> nearest half = 4.5
    assert db.get_story_rating(sid, "alice") == 4.5
    db.set_story_rating(sid, "alice", 9)               # -> clamp to 5
    assert db.get_story_rating(sid, "alice") == 5.0
    db.set_story_rating(sid, "alice", None)
    assert db.get_story_rating(sid, "alice") is None
    # Ratings are per-user.
    db.set_story_rating(sid, "alice", 3)
    assert db.get_story_rating(sid, "bob") is None


def test_rating_api_sets_value(client):
    sid = client.post("/api/stories", json={
        "prompt": "x", "genre": "mystery", "level": "A1", "target_chapters": 1,
    }).get_json()["id"]
    r = client.post(f"/api/stories/{sid}/rating", json={"rating": 3.5})
    assert r.status_code == 200 and r.get_json()["rating"] == 3.5


def test_story_keywords_are_categorized(client):
    from reader import routes
    sid = client.post("/api/stories", json={
        "prompt": "x", "genre": "mystery", "level": "A1", "target_chapters": 1,
    }).get_json()["id"]
    kw = routes._story_keywords(sid)
    # Offline opening chapter has a glossary; none of those words are "seen" yet
    # (that's recorded client-side), so they classify as never-seen -> "new".
    assert kw, "expected some keywords from the opening chapter"
    assert all(w["category"] in ("new", "missed", "looked_up", "learning") for w in kw)
    assert "new" in {w["category"] for w in kw}


def test_story_visibility_private_public_and_shared(fresh_db):
    priv = db.create_story("Priv", "", "", 1, False, "A1", author="alice", is_public=False)
    pub = db.create_story("Pub", "", "", 1, False, "A1", author="alice", is_public=True)
    assert db.can_view_story(db.get_story(priv), "alice") is True
    assert db.can_view_story(db.get_story(priv), "bob") is False      # private
    assert db.can_view_story(db.get_story(pub), "bob") is True        # public
    # bob's own library excludes alice's private story...
    assert priv not in [s["id"] for s in db.list_stories("bob")]
    # ...but the public one is browsable by everyone.
    assert pub in [s["id"] for s in db.list_public_stories("bob")]
    # An explicit share grants access and surfaces it in bob's library.
    db.share_story(priv, "bob")
    assert db.can_view_story(db.get_story(priv), "bob") is True
    assert priv in [s["id"] for s in db.list_stories("bob")]


def test_word_stats_are_per_user(fresh_db):
    db.record_seen([{"lemma": "hund", "word": "Hund", "level": "A1", "gloss": "dog"}],
                   user="alice")
    assert "hund" in db.seen_lemmas("alice")
    assert "hund" not in db.seen_lemmas("bob")
    assert stats.dashboard("alice")["windows"]["all"]["read"] == 1
    assert stats.dashboard("bob")["windows"]["all"]["read"] == 0


def test_placement_start_returns_level_words_and_below(client):
    res = client.post("/api/placement/start", json={"level": "A2"}).get_json()
    assert res["level"] == "A2"
    assert res["words"] and all(w["level"] == "A2" for w in res["words"])
    assert res["below"]  # A1 lemmas are "below" A2


def test_placement_submit_seeds_known_and_seen(client):
    r = client.post("/api/placement/submit", json={
        "level": "A2",
        "known": ["katze"],     # confirmed known
        "seen": ["wald"],       # thought known, missed -> just seen
        "below": ["hund", "haus"],  # lower level -> assumed known
    })
    assert r.status_code == 200
    # Known + below are marked known for this user; seen is met but not known.
    known = db.known_lemmas("local")
    assert {"katze", "hund", "haus"} <= known
    assert "wald" not in known
    assert "wald" in db.seen_lemmas("local")
    # Placement words are now practiceable.
    assert db.practice_pool_size("local") >= 3


def test_looks_like_name_detects_proper_nouns():
    assert wb.looks_like_name("Mui", "Mui (a girl's name, the protagonist)")
    assert wb.looks_like_name("Nora", "Nora (a name)")
    assert wb.looks_like_name("Meier", "Meier")              # untranslated proper noun
    assert not wb.looks_like_name("Hund", "dog")             # common noun
    assert not wb.looks_like_name("Haus", "house")
    assert not wb.looks_like_name("Park", "park")            # cognate, NOT a name
    assert not wb.looks_like_name("Hand", "hand")
    assert wb.looks_like_name("CK", "")                      # all-caps initials
    assert not wb.looks_like_name("Name", "name")            # the actual word "name"
    assert not wb.looks_like_name("gehen", "to go")


def test_seen_endpoint_skips_names(client):
    client.post("/api/chapters/1/seen", json={"words": [
        {"lemma": "mui", "word": "Mui", "level": "?", "gloss": "Mui (a name)"},
        {"lemma": "hund", "word": "Hund", "level": "A1", "gloss": "dog"},
    ]})
    seen = db.seen_lemmas("local")
    assert "hund" in seen and "mui" not in seen


def test_default_story_is_on_every_shelf(client):
    sid = db.create_story("Featured", "", "", 1, False, "A1",
                          author="buchling", is_public=True, is_default=True)
    # Appears on another user's shelf (Continue), not just Browse.
    assert sid in [s["id"] for s in db.list_default_stories("local")]
    html = client.get("/").get_data(as_text=True)   # 'local' user's Read page
    assert "Featured" in html
    # ...but the owner doesn't get it duplicated onto their own shelf.
    assert sid not in [s["id"] for s in db.list_default_stories("buchling")]


def test_feedback_endpoint_persists(client):
    sid = client.post("/api/stories", json={
        "prompt": "x", "genre": "mystery", "level": "A1", "target_chapters": 2,
    }).get_json()["id"]
    chapter = db.get_chapter_by_number(sid, 1)
    client.post(f"/api/chapters/{chapter['id']}/feedback", json={
        "difficulty": "just_right", "entertaining": "up", "mistakes": "none",
    })
    refreshed = db.get_chapter(chapter["id"])
    assert refreshed["difficulty"] == "just_right"
    assert refreshed["entertaining"] == "up"


def test_delete_story(client):
    sid = client.post("/api/stories", json={
        "prompt": "x", "genre": "mystery", "level": "A1", "target_chapters": 2,
    }).get_json()["id"]
    assert client.delete(f"/api/stories/{sid}").status_code == 200
    assert db.get_story(sid) is None

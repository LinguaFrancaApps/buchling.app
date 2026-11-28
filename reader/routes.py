"""Flask Blueprint for the German graded reader.

Pages are server-rendered Jinja templates under ``templates/reader/``; the
interactive bits (clickable glosses, pagination, TTS, quiz, feedback) are
vanilla JS in ``static/js/reader.js`` -- no build step, matching the rest of the
app. JSON endpoints under ``/api`` drive word tracking and chapter generation.
"""

import json
import os
import random
import re

from flask import (
    Blueprint, Response, abort, current_app, g, jsonify, make_response, redirect,
    render_template, request, url_for,
)

from . import auth, db, generate, stats
from . import wordbank_de as wb

bp = Blueprint("reader", __name__)


# --------------------------------------------------------------------------- #
# Authentication gate
# --------------------------------------------------------------------------- #
# Buchling is exposed publicly (Tailscale Funnel), so every page and API call
# requires a signed `buchling` cookie, issued only after an OpenLibrary login by
# the one allowed account. `/login` and `/logout` are the only open endpoints;
# static assets are served by Flask's app-level route and aren't gated here.

_OPEN_ENDPOINTS = {
    "reader.login", "reader.logout",
    "reader.github_start", "reader.github_callback",
    "reader.manifest", "reader.service_worker",
}


# --------------------------------------------------------------------------- #
# PWA: web app manifest + service worker (public, so the browser can install it)
# --------------------------------------------------------------------------- #

_MANIFEST = {
    "name": "Buchling — German Reader",
    "short_name": "Buchling",
    "description": "Learn German by reading short stories.",
    "start_url": "/",
    "scope": "/",
    "display": "standalone",
    "orientation": "portrait",
    "background_color": "#faf6ef",
    "theme_color": "#b5542b",
    "icons": [
        {"src": "/static/img/icon-192.png", "sizes": "192x192", "type": "image/png"},
        {"src": "/static/img/icon-512.png", "sizes": "512x512", "type": "image/png"},
        {"src": "/static/img/icon-maskable-512.png", "sizes": "512x512",
         "type": "image/png", "purpose": "maskable"},
    ],
    # Self-reference lets getInstalledRelatedApps() report that *this* PWA is
    # already installed (so the install button can switch to "how to open").
    # prefer_related_applications stays false so the PWA install is still offered.
    "related_applications": [
        {"platform": "webapp", "url": "https://buchling.app/manifest.webmanifest"},
    ],
    "prefer_related_applications": False,
}

# Minimal, safe service worker: only caches /static/ GETs (cache-first). It never
# intercepts pages/API/auth, so login and dynamic content always hit the network.
_SERVICE_WORKER = """
const CACHE = 'buchling-v4';
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', (e) => {
  e.waitUntil(caches.keys().then((ks) => Promise.all(ks.map((k) => caches.delete(k))))
    .then(() => self.clients.claim()));
});
// Network-FIRST for /static so code changes reach users immediately (cache is
// only an offline fallback); never touches pages/API/auth.
self.addEventListener('fetch', (e) => {
  if (e.request.method !== 'GET') return;
  const u = new URL(e.request.url);
  if (!u.pathname.startsWith('/static/')) return;
  e.respondWith(
    fetch(e.request).then((r) => {
      const copy = r.clone();
      caches.open(CACHE).then((c) => c.put(e.request, copy)).catch(() => {});
      return r;
    }).catch(() => caches.match(e.request))
  );
});
"""


@bp.route("/manifest.webmanifest")
def manifest():
    return Response(json.dumps(_MANIFEST), mimetype="application/manifest+json")


@bp.route("/sw.js")
def service_worker():
    resp = Response(_SERVICE_WORKER, mimetype="application/javascript")
    resp.headers["Service-Worker-Allowed"] = "/"
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@bp.before_request
def _require_login():
    if auth.gate_disabled():
        g.buchling_user = db.DEFAULT_USER
        return None
    if request.endpoint in _OPEN_ENDPOINTS:
        return None
    secret = current_app.config["SECRET_KEY"]
    identity = auth.verify_cookie_value(secret, request.cookies.get(auth.COOKIE_NAME))
    if identity:
        g.buchling_user = identity
        return None
    # Unauthenticated: JSON 401 for the API, redirect to login for pages.
    if request.path.startswith("/api/"):
        return jsonify({"error": "authentication required"}), 401
    return redirect(url_for("reader.login", next=request.full_path))


def _current_user() -> str:
    return (getattr(g, "buchling_user", None) or db.DEFAULT_USER).strip().lower()


def _deny_if_cannot_spend():
    """Return a 403 response if the current user may not spend Claude tokens.

    Used by generation/translation endpoints. Authenticated-but-not-allowlisted
    users can still read and practice; they just can't trigger model calls.
    """
    if auth.gate_disabled():
        return None
    if auth.can_spend(_current_user()):
        return None
    msg = ("You're signed in, but only allowlisted accounts can create or "
           "generate new content here.")
    if request.path.startswith("/api/"):
        return jsonify({"error": "not_allowed", "message": msg}), 403
    return render_template("reader/forbidden.html", message=msg), 403


@bp.route("/login", methods=["GET", "POST"])
def login():
    secret = current_app.config["SECRET_KEY"]
    # Already signed in? Skip the form.
    if auth.verify_cookie_value(secret, request.cookies.get(auth.COOKIE_NAME)):
        return redirect(url_for("reader.library"))

    next_url = request.values.get("next") or url_for("reader.library")

    # Production: GitHub OAuth is the only login path.
    if auth.github_enabled():
        return render_template(
            "reader/login.html", next=next_url, error=request.args.get("error"),
            github_url=url_for("reader.github_start", next=next_url),
        )

    # Local/dev fallback: shared-password form.
    if request.method == "POST":
        email = request.form.get("email", "")
        password = request.form.get("password", "")
        if auth.authenticate(email, password):
            resp = make_response(redirect(_safe_next(next_url)))
            _set_auth_cookie(resp, email.strip().lower())
            return resp
        return render_template(
            "reader/login.html", next=next_url,
            error="Sign-in failed. Check your email and password.",
        ), 401
    return render_template("reader/login.html", next=next_url, error=None)


def _oauth_redirect_uri() -> str:
    """The GitHub callback URL. Behind a double proxy (nginx -> Funnel) the request
    host is unreliable, so prefer an explicit BUCHLING_BASE_URL when set."""
    base = os.environ.get("BUCHLING_BASE_URL", "").rstrip("/")
    if base:
        return base + url_for("reader.github_callback")
    return url_for("reader.github_callback", _external=True)


@bp.route("/auth/github")
def github_start():
    secret = current_app.config["SECRET_KEY"]
    if not auth.github_enabled():
        return redirect(url_for("reader.login"))
    next_url = _safe_next(request.args.get("next") or url_for("reader.library"))
    return redirect(auth.github_authorize_url(secret, _oauth_redirect_uri(), next_url))


@bp.route("/auth/github/callback")
def github_callback():
    secret = current_app.config["SECRET_KEY"]
    if not auth.github_enabled():
        return redirect(url_for("reader.login"))
    next_url = auth.verify_oauth_state(secret, request.args.get("state", ""))
    if next_url is None:
        return redirect(url_for("reader.login", error="Sign-in expired. Please try again."))
    login_name = auth.github_exchange_code(
        _oauth_redirect_uri(), request.args.get("code", ""))
    if not login_name:
        return redirect(url_for("reader.login", error="GitHub sign-in failed."))
    resp = make_response(redirect(_safe_next(next_url)))
    _set_auth_cookie(resp, login_name)
    return resp


@bp.route("/logout")
def logout():
    resp = make_response(redirect(url_for("reader.login")))
    resp.delete_cookie(auth.COOKIE_NAME)
    return resp


def _set_auth_cookie(resp, identity: str) -> None:
    resp.set_cookie(
        auth.COOKIE_NAME,
        auth.issue_cookie_value(current_app.config["SECRET_KEY"], identity),
        max_age=auth.COOKIE_MAX_AGE,
        httponly=True, secure=True, samesite="Lax",
    )


def _safe_next(target: str) -> str:
    """Only allow same-site relative redirects after login."""
    if target and target.startswith("/") and not target.startswith("//"):
        return target
    return url_for("reader.library")


# --------------------------------------------------------------------------- #
# Pages
# --------------------------------------------------------------------------- #

@bp.route("/")
def library():
    u = _current_user()
    tab = request.args.get("tab", "continue")
    if tab not in ("continue", "browse", "finished"):
        tab = "continue"
    owned = db.list_stories(u)
    cont = [s for s in owned if not s["completed_at"]]
    fin = [s for s in owned if s["completed_at"]]
    # Featured public stories auto-appear on everyone's shelf (e.g. "Die Katze auf
    # dem Dach"); other public stories are discovered under Browse.
    defaults = db.list_default_stories(u)
    public = db.list_public_stories(u) if tab == "browse" else []
    return render_template(
        "reader/library.html", nav="library", tab=tab,
        cont=cont, fin=fin, defaults=defaults, public=public,
        n_cont=len(cont) + len(defaults), n_fin=len(fin),
        n_public=db.count_public_stories(), can_create=auth.can_spend(u),
    )


@bp.route("/browse")
def browse():
    return redirect(url_for("reader.library", tab="browse"))


@bp.route("/placement")
def placement():
    return render_template("reader/placement.html", nav="dashboard", levels=wb.LEVELS)


def _word_info(lemma: str) -> dict:
    lemma = (lemma or "").strip().lower()
    entry = wb.WORDS.get(lemma)
    if entry:
        level, gloss = entry
    else:
        level, gloss = wb.level_of(lemma), wb.gloss_of(lemma)
    return {"lemma": lemma, "word": lemma, "level": level or "?", "gloss": gloss or ""}


@bp.post("/api/placement/start")
def api_placement_start():
    """Return words at the chosen level to self-select, plus the lemmas below it
    (assumed known)."""
    data = request.get_json(force=True, silent=True) or {}
    level = data.get("level") if data.get("level") in wb.LEVELS else "A1"
    li = wb.LEVELS.index(level)
    at_level, below = [], []
    for lemma, (lv, gloss) in wb.WORDS.items():
        if lv == level:
            at_level.append({"lemma": lemma, "word": lemma, "gloss": gloss, "level": lv})
        elif wb.LEVELS.index(lv) < li:
            below.append(lemma)
    random.shuffle(at_level)
    return jsonify({"level": level, "words": at_level[:30], "below": below})


@bp.post("/api/placement/submit")
def api_placement_submit():
    """Seed the reader's vocabulary from their placement answers."""
    u = _current_user()
    data = request.get_json(force=True, silent=True) or {}
    known = [str(x) for x in (data.get("known") or [])]
    seen = [str(x) for x in (data.get("seen") or [])]
    below = [str(x) for x in (data.get("below") or [])]
    known_rows = [_word_info(l) for l in (below + known) if l]
    seen_rows = [_word_info(l) for l in seen if l]
    db.seed_placement(u, known_rows, seen_rows)
    return jsonify({"ok": True, "known": len(known_rows), "seen": len(seen_rows)})


@bp.route("/account")
def account():
    u = _current_user()
    return render_template(
        "reader/account.html", nav="account", username=u,
        can_create=auth.can_spend(u), github=auth.github_enabled(),
    )


@bp.route("/new")
def new_story_form():
    return render_template("reader/new.html")


@bp.route("/dashboard")
def dashboard():
    return render_template("reader/dashboard.html", data=stats.dashboard(_current_user()))


@bp.route("/practice")
def practice():
    return render_template("reader/practice.html", pool=db.practice_pool_size(_current_user()))


_WORD_PAGE_TITLES = {
    "read": "Words you've read", "learned": "Words you've learned",
    "hardest": "Your hardest words", "learning": "Words still learning",
}


@bp.route("/words")
def words():
    kind = request.args.get("filter", "read")
    if kind not in _WORD_PAGE_TITLES:
        kind = "read"
    try:
        page = max(1, int(request.args.get("page", 1)))
    except (TypeError, ValueError):
        page = 1
    per = 60
    rows, total = db.list_words(_current_user(), kind, limit=per, offset=(page - 1) * per)
    return render_template(
        "reader/words.html", nav="dashboard", kind=kind,
        title=_WORD_PAGE_TITLES[kind], rows=rows, total=total,
        page=page, pages=max(1, -(-total // per)),
    )


# --------------------------------------------------------------------------- #
# Practice question builder
# --------------------------------------------------------------------------- #

def _pick_distinct(pool: list[dict], key: str, avoid: set[str], n: int) -> list[dict]:
    """Pick up to n pool entries with distinct, non-avoided values for ``key``."""
    out, used = [], set(avoid)
    for p in pool:
        val = (p.get(key) or "").strip()
        low = val.lower()
        if not val or low in used:
            continue
        used.add(low)
        out.append(p)
        if len(out) >= n:
            break
    return out


def _practice_questions(n: int = 10, user: str = db.DEFAULT_USER) -> list[dict]:
    """Build multiple-choice review questions from the reader's own words.

    Each question is either "what does WORD mean?" (pick the gloss) or "which
    word means GLOSS?" (pick the German word). Distractors come from the reader's
    other words, so options are plausible. Built entirely from the DB -- no model
    call -- so practice is instant and free.
    """
    cands = db.practice_candidates(user, limit=n)
    if not cands:
        return []
    pool = db.distractor_pool()
    random.shuffle(pool)
    questions = []
    for c in cands:
        word, gloss = c["word"], c["gloss"]
        ask_meaning = random.random() < 0.5
        if ask_meaning:
            distract = _pick_distinct(pool, "gloss", {gloss.lower()}, 3)
            options = [gloss] + [d["gloss"] for d in distract]
        else:
            distract = _pick_distinct(pool, "word", {word.lower()}, 3)
            options = [word] + [d["word"] for d in distract]
        if len(options) < 2:
            continue  # not enough distractors yet
        correct = options[0]
        random.shuffle(options)
        questions.append({
            "lemma": c["lemma"],
            "ask": "meaning" if ask_meaning else "word",
            "prompt": word if ask_meaning else gloss,
            "options": options,
            "answer": options.index(correct),
            "word": word,
            "gloss": gloss,
            "level": c["level"],
        })
    return questions


@bp.route("/story/<int:story_id>")
def story_page(story_id):
    u = _current_user()
    story = db.get_story(story_id)
    if not story or not db.can_view_story(story, u):
        abort(404)
    chapters = db.list_chapters(story_id)
    return render_template(
        "reader/story.html", story=story, chapters=chapters,
        keywords=_story_keywords(story_id, u),
        is_owner=db.is_story_owner(story, u),
        my_rating=db.get_story_rating(story_id, u),
    )


# Category order + labels for the story "Keywords" tab.
_KW_ORDER = {"new": 0, "missed": 1, "looked_up": 2, "learning": 3}
_KW_LABEL = {
    "new": "never seen", "missed": "got wrong",
    "looked_up": "looked up", "learning": "still new",
}


def _story_keywords(story_id: int, user: str = db.DEFAULT_USER) -> list[dict]:
    """Study-worthy words in a story: never-seen, looked-up, missed, or still new
    (seen fewer than ~10 times). Each tagged with level, gloss, and category.
    Words the reader has already *learned* (mastered) are left out."""
    glosses: dict[str, dict] = {}
    for ch in db.list_chapters(story_id):
        body = (db.get_chapter(ch["id"]) or {}).get("body", {})
        for entry in body.get("glossary") or []:
            lemma = (entry.get("lemma") or "").strip().lower()
            if lemma and lemma not in glosses:
                glosses[lemma] = {
                    "word": entry.get("word") or lemma,
                    "level": entry.get("level") or "?",
                    "gloss": entry.get("gloss") or "",
                }
    stats_rows = db.word_stat_rows(list(glosses), user)
    out = []
    for lemma, info in glosses.items():
        if wb.looks_like_name(info["word"], info["gloss"], lemma):
            continue  # proper nouns aren't study vocabulary
        st = stats_rows.get(lemma)
        if st and st.get("mastered_on"):
            continue  # already learned -> not a keyword to study
        if not st or not st.get("times_seen"):
            cat = "new"
        elif st.get("times_wrong"):
            cat = "missed"
        elif st.get("times_looked_up"):
            cat = "looked_up"
        else:
            cat = "learning"
        out.append({**info, "lemma": lemma, "category": cat,
                    "category_label": _KW_LABEL[cat],
                    "times_seen": (st or {}).get("times_seen", 0)})
    out.sort(key=lambda w: (_KW_ORDER[w["category"]], w["word"].lower()))
    return out


@bp.route("/story/<int:story_id>/chapter/<int:number>")
def chapter_page(story_id, number):
    u = _current_user()
    story = db.get_story(story_id)
    if not story or not db.can_view_story(story, u):
        abort(404)
    chapter = db.get_chapter_by_number(story_id, number)
    if not chapter:
        # Not generated yet: generate on demand if it's the legitimate next one,
        # and only the owner may extend their story (and spend tokens).
        count = db.chapter_count(story_id)
        if number != count + 1:
            abort(404)
        if not db.is_story_owner(story, u):
            abort(404)
        denied = _deny_if_cannot_spend()
        if denied:
            return denied
        chapter = _generate_and_store(story, number)
    total = max(story["target_chapters"], db.chapter_count(story_id))
    return render_template(
        "reader/chapter.html", story=story, chapter=chapter,
        number=number, total=total,
        has_next=_has_next(story, number),
    )


# --------------------------------------------------------------------------- #
# Generation helpers
# --------------------------------------------------------------------------- #

def _has_next(story: dict, number: int) -> bool:
    if story.get("open_ended"):
        return True
    return number < story["target_chapters"] or number < db.chapter_count(story["id"])


_WORD_RE = re.compile(r"[0-9A-Za-zÀ-ÿ'’\-]+")


def _content_lemmas(paragraphs: list[str]) -> tuple[list[str], dict[str, str]]:
    """Distinct clickable lemmas across the chapter, in first-seen order.

    Mirrors the tokenisation in ``reader.js`` so the glossary keys line up with
    what the reader can actually click. Returns the ordered lemmas plus a map
    from each lemma to the first surface form it appeared as.
    """
    order: list[str] = []
    surface: dict[str, str] = {}
    for text in paragraphs:
        for tok in _WORD_RE.findall(text):
            lemma = wb.normalize(tok)
            if not lemma or lemma.isdigit():
                continue
            if lemma not in surface:
                surface[lemma] = tok
                order.append(lemma)
    return order, surface


def _complete_glossary(paragraphs: list[str], ai_glossary: list[dict]) -> list[dict]:
    """Ensure every clickable word in the chapter has a gloss, cheaply.

    Resolution order per word: the model's own chapter glossary (context-correct)
    -> the shared ``dictionary`` table -> the seed wordbank -> a single batch CLI
    translation for whatever is still missing. Everything newly resolved is
    written back to the dictionary, so each word is translated at most once ever
    and later chapters reuse it for free. Returns a glossary list (in reading
    order) covering every word that has a meaning.
    """
    order, surface = _content_lemmas(paragraphs)
    final: dict[str, dict] = {}
    persist: list[dict] = []

    def put(lemma, word, level, gloss, source):
        # Only single-token keys are reachable -- the reader clicks one word, so a
        # phrase key like "das Brot" or "macht ... an" could never match.
        if not lemma or " " in lemma:
            return
        final[lemma] = {"word": word or surface.get(lemma, lemma),
                        "lemma": lemma, "level": level or "?", "gloss": gloss}
        persist.append({**final[lemma], "source": source})

    # 1. Model's chapter glossary wins (it saw the word in context). Key by the
    #    normalized *surface* token -- the model's lemma may carry an article
    #    ("das Brot"), but the reader only ever clicks a single word ("Brot").
    for entry in ai_glossary:
        word = (entry.get("word") or "").strip()
        key = wb.normalize(word) or wb.normalize((entry.get("lemma") or "").strip())
        gloss = (entry.get("gloss") or "").strip()
        if key and gloss:
            put(key, word, entry.get("level"), gloss, "glossary")

    # 2. Shared dictionary for the rest.
    need = [l for l in order if l not in final]
    known = db.dictionary_get_many(need)
    for lemma in need:
        r = known.get(lemma)
        if r and r["gloss"]:
            # Already persisted; just surface it (don't re-persist).
            final[lemma] = {"word": r["word"] or surface.get(lemma, lemma),
                            "lemma": lemma, "level": r["level"], "gloss": r["gloss"]}

    # 3. Seed wordbank for the still-missing.
    cli_need = []
    for lemma in order:
        if lemma in final:
            continue
        wg = wb.gloss_of(lemma)
        if wg:
            put(lemma, surface.get(lemma), wb.level_of(lemma), wg, "seed")
        else:
            cli_need.append(lemma)

    # 4. One batch CLI call for everything that remains.
    if cli_need:
        translated = generate.translate_words(
            [surface.get(l, l) for l in cli_need], context=" ".join(paragraphs))
        for lemma in cli_need:
            hit = translated.get(lemma)
            if hit:
                put(lemma, hit["word"], hit["level"], hit["gloss"], "cli")

    if persist:
        db.dictionary_put_many(persist)
    return [final[l] for l in order if l in final]


def _clickable_texts(payload: dict) -> list[str]:
    """Every German string the reader can click a word in: body, title, quiz."""
    texts = list(payload.get("paragraphs") or [])
    if payload.get("title"):
        texts.append(payload["title"])
    for q in payload.get("quiz") or []:
        if q.get("question"):
            texts.append(q["question"])
        texts.extend(str(o) for o in (q.get("options") or []))
    return texts


def _generate_and_store(story: dict, number: int) -> dict:
    # Pitch difficulty at the commissioner's vocabulary.
    known = db.known_lemmas(story.get("author") or db.DEFAULT_USER)
    payload = generate.generate_chapter(story, number, known, story.get("summary", ""))
    # Rebuild the quiz in isolation from only this chapter's text, so it can never
    # ask about events from later chapters. Keep the inline quiz if this fails.
    if payload.get("ai"):
        fresh_quiz = generate.generate_quiz(payload["paragraphs"])
        if fresh_quiz:
            payload["quiz"] = fresh_quiz
    # Gloss every word the reader can click: prose + title + quiz questions/options.
    payload["glossary"] = _complete_glossary(
        _clickable_texts(payload), payload["glossary"])
    chapter_id = db.add_chapter(
        story["id"], number, payload["title"], payload["emoji"],
        {
            "paragraphs": payload["paragraphs"],
            "glossary": payload["glossary"],
            "quiz": payload["quiz"],
            "level": payload.get("level", story.get("level", "A1")),
            "ai": payload.get("ai", False),
        },
    )
    if payload.get("summary"):
        prior = story.get("summary", "")
        joined = (prior + " " + payload["summary"]).strip()
        db.update_story_summary(story["id"], joined[-2000:])  # keep it bounded
    if not story.get("open_ended") and number >= story["target_chapters"]:
        db.mark_story_completed(story["id"])
    return db.get_chapter(chapter_id)


# --------------------------------------------------------------------------- #
# JSON API
# --------------------------------------------------------------------------- #

@bp.post("/api/stories")
def api_create_story():
    denied = _deny_if_cannot_spend()
    if denied:
        return denied
    data = request.get_json(force=True, silent=True) or {}
    prompt = (data.get("prompt") or "").strip()
    genre = (data.get("genre") or "").strip()
    try:
        target = int(data.get("target_chapters", 5))
    except (TypeError, ValueError):
        target = 5
    target = max(1, min(target, 50))
    open_ended = bool(data.get("open_ended"))
    level = data.get("level") if data.get("level") in wb.LEVELS else "A1"

    meta = generate.generate_story_meta(prompt, genre)
    story_id = db.create_story(
        title=meta["title"], prompt=prompt, genre=genre,
        target_chapters=target, open_ended=open_ended, level=level,
        emoji=meta["emoji"], author=_current_user(), is_public=False,
    )
    story = db.get_story(story_id)
    # Generate the opening chapter right away so the library card is readable.
    _generate_and_store(story, 1)
    return jsonify({"id": story_id, "url": url_for("reader.story_page", story_id=story_id)})


@bp.post("/api/stories/<int:story_id>/chapters")
def api_next_chapter(story_id):
    denied = _deny_if_cannot_spend()
    if denied:
        return denied
    story = db.get_story(story_id)
    if not story:
        abort(404)
    if not db.is_story_owner(story, _current_user()):
        return jsonify({"error": "not_allowed",
                        "message": "Only the author can extend this story."}), 403
    count = db.chapter_count(story_id)
    # Cap non-serial stories at their target.
    if not story.get("open_ended") and count >= story["target_chapters"]:
        return jsonify({"error": "story complete"}), 400
    number = count + 1
    chapter = _generate_and_store(story, number)
    return jsonify({
        "number": number,
        "url": url_for("reader.chapter_page", story_id=story_id, number=number),
        "title": chapter["title"],
        "emoji": chapter["emoji"],
    })


@bp.delete("/api/stories/<int:story_id>")
def api_delete_story(story_id):
    story = db.get_story(story_id)
    if not story:
        abort(404)
    if not db.is_story_owner(story, _current_user()):
        return jsonify({"error": "not_allowed",
                        "message": "Only the author can delete this story."}), 403
    db.delete_story(story_id)
    return jsonify({"ok": True})


@bp.post("/api/stories/<int:story_id>/rating")
def api_rate_story(story_id):
    """Set/clear the current user's 0-5 star rating (half-stars) for a story."""
    u = _current_user()
    story = db.get_story(story_id)
    if not story or not db.can_view_story(story, u):
        abort(404)
    data = request.get_json(force=True, silent=True) or {}
    db.set_story_rating(story_id, u, data.get("rating"))
    return jsonify({"ok": True, "rating": db.get_story_rating(story_id, u)})


@bp.post("/api/chapters/<int:chapter_id>/seen")
def api_seen(chapter_id):
    """Record the words of a chapter as seen (called once when it's rendered)."""
    data = request.get_json(force=True, silent=True) or {}
    words = data.get("words") or []
    clean = [
        w for w in words
        if isinstance(w, dict) and (w.get("lemma") or w.get("word"))
        and not wb.looks_like_name(w.get("word", ""), w.get("gloss", ""), w.get("lemma", ""))
    ]
    db.record_seen(clean, _current_user())
    db.mark_chapter_read(chapter_id)
    return jsonify({"ok": True, "recorded": len(clean)})


@bp.post("/api/lookup")
def api_lookup():
    """Record a word click and return its updated stats + gloss.

    Gloss resolution order: the client's own gloss (from the chapter glossary),
    then the seed wordbank, then whatever was cached from a prior lookup. If none
    of those has a meaning for this word -- which is the common case, since the
    glossary only covers words above A1 -- we translate it on demand in context
    on the subscription CLI and cache the result so the next click is instant.
    """
    data = request.get_json(force=True, silent=True) or {}
    lemma = (data.get("lemma") or data.get("word") or "").strip()
    if not lemma:
        return jsonify({"error": "no word"}), 400
    key = lemma.lower()
    word = data.get("word", lemma)
    gloss = (data.get("gloss") or "").strip() or wb.gloss_of(lemma)
    level = data.get("level") or wb.level_of(lemma)

    # Shared dictionary: a word glossed in any earlier chapter is already here.
    if not gloss:
        d = db.dictionary_get_many([key]).get(key)
        if d and d["gloss"]:
            gloss, level = d["gloss"], (level or d["level"])

    # Proper nouns aren't vocabulary: show the gloss but don't track them.
    if wb.looks_like_name(word, gloss, key):
        return jsonify({"lemma": key, "gloss": gloss, "level": level or "?",
                        "times_looked_up": 0, "times_seen": 0, "name": True})

    row = db.record_lookup(lemma, word, level, gloss, _current_user())
    out_gloss = row["gloss"] or gloss
    out_level = row["level"] or level or "?"

    # Last resort: translate this one word in context, then cache it everywhere.
    # Only allowlisted users may spend tokens on a fresh translation; others still
    # get any cached/dictionary gloss, just not a new model call.
    if not out_gloss and auth.can_spend(_current_user()):
        hit = generate.translate_word(word, data.get("context", ""))
        if hit:
            out_gloss = hit["gloss"]
            if out_level in ("", "?"):
                out_level = hit["level"]
            db.set_word_gloss(lemma, out_level, out_gloss, _current_user())
            db.dictionary_put_many([{
                "lemma": key, "word": word, "level": out_level,
                "gloss": out_gloss, "source": "cli",
            }])

    return jsonify({
        "lemma": row["lemma"],
        "gloss": out_gloss,
        "level": out_level,
        "times_looked_up": row["times_looked_up"],
        "times_seen": row["times_seen"],
    })


@bp.post("/api/practice/session")
def api_practice_session():
    """Return a batch of multiple-choice review questions."""
    data = request.get_json(force=True, silent=True) or {}
    try:
        n = int(data.get("count", 10))
    except (TypeError, ValueError):
        n = 10
    n = max(1, min(n, 20))
    return jsonify({"questions": _practice_questions(n, _current_user())})


@bp.post("/api/practice/answer")
def api_practice_answer():
    """Record one practice answer (right/wrong) against a word."""
    data = request.get_json(force=True, silent=True) or {}
    lemma = (data.get("lemma") or "").strip()
    if not lemma:
        return jsonify({"error": "no word"}), 400
    db.record_practice(lemma, bool(data.get("correct")), _current_user())
    return jsonify({"ok": True})


@bp.post("/api/chapters/<int:chapter_id>/feedback")
def api_feedback(chapter_id):
    data = request.get_json(force=True, silent=True) or {}
    db.save_chapter_feedback(
        chapter_id,
        difficulty=_enum(data.get("difficulty"), {"too_easy", "just_right", "too_hard"}),
        entertaining=_enum(data.get("entertaining"), {"up", "ok", "down"}),
        mistakes=(data.get("mistakes") or "").strip() or None,
        note=(data.get("note") or "").strip() or None,
    )
    return jsonify({"ok": True})


def _enum(value, allowed):
    return value if value in allowed else None

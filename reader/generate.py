"""Chapter generation for the German graded reader.

Primary path: we shell out to the Claude Code CLI (``claude -p … --output-format
json``), which writes the next chapter as graded German, pitched just past the
words the reader already knows, and returns a structured payload -- paragraphs, a
per-word glossary, a short comprehension quiz, an emoji, and a one-line
plot-summary update for continuity.

Why the CLI and not the Messages API SDK? It lets Buchling run on a Claude
*subscription* (the ``sk-ant-oat01…`` token from ``claude setup-token``, supplied
to the CLI via ``CLAUDE_CODE_OAUTH_TOKEN``). Subscription tokens are honoured by
the Claude Code client but rejected (HTTP 429) on the raw Messages API, so the
CLI is the wrapper that makes them work -- the same mechanism GitHub Actions uses.
A Console API key still works too: set it in the environment and the CLI uses it.

Fallback path: if the CLI isn't installed or the call fails for any reason,
``generate_chapter`` returns a deterministic chapter stitched from the seed
wordbank. This keeps the whole app runnable and testable offline -- you still get
a (modest) story, just not an AI-authored one.

The model is whatever the CLI/subscription defaults to; override with
``WORDGUESS_CLI_MODEL`` (e.g. ``claude-sonnet-5-5``) if you want to pin one.
"""

import json
import os
import random
import re
import shutil
import subprocess
import tempfile

from . import wordbank_de as wb

# The CLI binary, an optional model to pin, and a wall-clock budget per call.
CLI = os.environ.get("WORDGUESS_CLI", "claude")
CLI_MODEL = os.environ.get("WORDGUESS_CLI_MODEL", "")  # empty => CLI/account default
CLI_TIMEOUT = int(os.environ.get("WORDGUESS_CLI_TIMEOUT", "180"))
# Single-word click-to-translate is interactive, so it gets a tighter budget than
# a full chapter generation.
CLI_LOOKUP_TIMEOUT = int(os.environ.get("WORDGUESS_CLI_LOOKUP_TIMEOUT", "45"))

# Paragraph budget by difficulty -- harder chapters run longer.
_PARAS_BY_LEVEL = {"A1": 2, "A2": 3, "B1": 4, "B2": 5, "C1": 5}


class GenerationError(RuntimeError):
    pass


def _claude_cli(prompt: str, timeout: int | None = None) -> dict:
    """Run one non-interactive Claude Code generation and return parsed JSON.

    Feeds ``prompt`` on stdin to ``claude -p --output-format json`` from an empty
    working directory (so no project ``CLAUDE.md`` / skills / MCP are loaded),
    then digs the model's reply out of the CLI's ``result`` envelope and extracts
    the embedded JSON object. Raises ``GenerationError`` on any failure so callers
    can fall back to an offline chapter.
    """
    if os.environ.get("WORDGUESS_OFFLINE"):
        raise GenerationError("offline mode forced via WORDGUESS_OFFLINE")
    if not shutil.which(CLI):
        raise GenerationError(f"claude CLI not found on PATH ({CLI!r})")

    budget = timeout or CLI_TIMEOUT
    cmd = [CLI, "-p", "--output-format", "json"]
    if CLI_MODEL:
        cmd += ["--model", CLI_MODEL]

    workdir = tempfile.mkdtemp(prefix="buchling-gen-")
    try:
        proc = subprocess.run(
            cmd, input=prompt, cwd=workdir,
            capture_output=True, text=True, timeout=budget,
        )
    except subprocess.TimeoutExpired as e:
        raise GenerationError(f"claude CLI timed out after {budget}s") from e
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

    if proc.returncode != 0:
        raise GenerationError(
            f"claude CLI exited {proc.returncode}: {proc.stderr.strip()[:300]}"
        )
    try:
        envelope = json.loads(proc.stdout)
    except json.JSONDecodeError as e:
        raise GenerationError(f"claude CLI gave non-JSON output: {e}") from e
    if envelope.get("is_error"):
        raise GenerationError(f"claude CLI reported error: {str(envelope.get('result'))[:300]}")
    result = envelope.get("result")
    if not isinstance(result, str) or not result.strip():
        raise GenerationError("claude CLI returned an empty result")
    return _extract_json(result)


# --------------------------------------------------------------------------- #
# Prompt construction
# --------------------------------------------------------------------------- #

def _system_prompt() -> str:
    return (
        "You are a master author of graded German readers, in the spirit of Du "
        "Chinese: you write genuine, engaging short fiction in German, carefully "
        "controlled to a learner's level. Your German is natural and correct -- "
        "never translated-sounding, never childish unless the story calls for it. "
        "You reuse vocabulary the reader already knows and introduce only a small, "
        "deliberate number of new words per chapter so comprehension stays high "
        "while the reader steadily grows. You always return valid JSON only."
    )


def _user_prompt(story: dict, number: int, known: set[str], recent_summary: str,
                 target_level: str, n_paras: int) -> str:
    known_sample = sorted(random.sample(sorted(known), min(len(known), 120))) if known else []
    is_final = (not story.get("open_ended")) and number >= story["target_chapters"]
    arc = (
        f"This is chapter {number} of {story['target_chapters']}."
        + (" It is the FINAL chapter -- bring the story to a satisfying close."
           if is_final else
           " Advance the plot and end on a gentle hook for the next chapter.")
    )
    if story.get("open_ended"):
        arc = (f"This is chapter {number} of an open-ended serial. Advance the plot "
               "and leave threads open for future chapters.")

    continuity = (f"\nSTORY SO FAR (continue consistently from this):\n{recent_summary}\n"
                  if recent_summary else "\nThis is the opening chapter.\n")

    known_line = (
        "VOCABULARY the reader already understands -- reuse these words and this "
        "grammar freely so comprehension stays high. Treat this ONLY as a word "
        "list, never as a source of plot, characters, or setting:\n"
        + ", ".join(known_sample)
        + "\nDo NOT carry over proper names, characters, places, or signature "
        "objects from this list (they are leftovers from other stories, e.g. a "
        "name, an animal, a prop). Invent fresh names and details that belong to "
        "THIS story's premise."
        if known_sample else
        "The reader is an absolute beginner -- assume only the most basic words."
    )

    return f"""Write the next chapter of a German graded reader.

STORY TITLE: {story['title']}
GENRE / PREMISE: {story.get('genre') or 'open'}
READER'S REQUEST: {story.get('prompt') or '(none given)'}
TARGET CEFR LEVEL: {target_level}
{arc}
{continuity}
{known_line}

CONSTRAINTS:
- Draw the setting, characters, and events ENTIRELY from the premise / reader's
  request above. Make this story clearly distinct from a generic one -- do NOT
  default to the same motifs (squirrels, nuts, forests, footprints, a "Frau
  Meier") unless the premise actually calls for them.
- Write {n_paras} short paragraph(s) of natural German at roughly {target_level} level.
- The German must be grammatically correct: articles, cases, gender, and
  adjective/verb agreement all accurate (e.g. nominative "ein" vs accusative
  "einen"). Do not let the title or any heading contain a grammar slip.
- Introduce at most 6-10 NEW words beyond the reader's known set; make their
  meaning guessable from context where you can.
- Keep sentences at a length appropriate to {target_level}.
- You may use 1-3 tasteful emoji inside the prose as visual support.

Return ONLY a JSON object with exactly these keys:
{{
  "title": "a short German chapter title",
  "emoji": "a single emoji representing this chapter",
  "paragraphs": ["paragraph 1", "paragraph 2", ...],
  "glossary": [
     {{"word": "surface form as it appears", "lemma": "dictionary form",
       "level": "A1|A2|B1|B2|C1", "gloss": "concise English meaning"}}
     // include EVERY content word that is above A1, plus any word a learner at
     // {target_level} might need. Omit trivial function words.
     // Each "gloss" must be the word's meaning AS USED in this chapter and
     // grammatically accurate for how it appears here (right sense of the verb,
     // right article/case, singular vs plural).
     // For a proper noun (a character or place name), gloss it as the name plus
     // "(a name)" -- e.g. "Nora (a name)" -- so it isn't tracked as vocabulary.
  ],
  "quiz": [
     {{"question": "a comprehension question in simple German",
       "options": ["A", "B", "C"], "answer": 0,
       "explanation": "one short English sentence"}}
     // exactly 3 questions, each with 3 options; "answer" is the 0-based index.
     // CRITICAL: every question and its correct answer must be answerable using
     // ONLY the paragraphs of THIS chapter above. Never ask about events, names,
     // places, or facts that are not stated in this chapter's text -- not from
     // the story-so-far summary, and nothing that only happens in a later chapter.
  ],
  "summary": "one or two English sentences capturing what happened, for continuity"
}}"""


# --------------------------------------------------------------------------- #
# Claude call
# --------------------------------------------------------------------------- #

def _extract_json(text: str) -> dict:
    """Pull the first balanced JSON object out of a model response."""
    text = text.strip()
    # Strip ```json fences if present.
    fence = re.match(r"^```(?:json)?\s*(.*?)\s*```$", text, re.DOTALL)
    if fence:
        text = fence.group(1).strip()
    start = text.find("{")
    if start == -1:
        raise GenerationError("no JSON object in model response")
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return json.loads(text[start : i + 1])
    raise GenerationError("unterminated JSON object in model response")


def _claude_chapter(story, number, known, recent_summary, target_level, n_paras) -> dict:
    # The CLI has no separate system channel in -p mode, so lead the user prompt
    # with the author persona, then the chapter brief.
    prompt = (
        _system_prompt()
        + "\n\n---\n\n"
        + _user_prompt(story, number, known, recent_summary, target_level, n_paras)
    )
    data = _claude_cli(prompt)
    return _normalise(data, target_level)


# --------------------------------------------------------------------------- #
# Offline fallback
# --------------------------------------------------------------------------- #

_FALLBACK_TEMPLATES = [
    "{name} wohnt in einer kleinen Stadt. {emoji} Jeden Tag geht {name} zur Arbeit "
    "und trinkt Kaffee. Heute ist das Wetter schön und die Sonne scheint.",
    "Am Morgen sieht {name} einen Hund auf der Straße. Der Hund ist klein und hat "
    "Hunger. {name} gibt dem Hund etwas Brot. Der Hund ist jetzt glücklich. 🐕",
    "Später geht {name} in den Wald. Dort ist es ruhig und kalt. {name} findet einen "
    "alten Weg und denkt: Wohin führt dieser Weg? Das ist ein kleines Rätsel. 🌲",
    "Am Abend kommt {name} nach Hause. {name} liest ein Buch und denkt an den Tag. "
    "Morgen wird ein neuer Tag mit neuen Wörtern. Gute Nacht! 🌙",
    "{name} trifft einen Freund am Markt. Sie sprechen über das Leben und lachen viel. "
    "Freunde sind wichtig, denkt {name}. Zusammen ist alles leichter.",
]


_OFFLINE_NAMES = ["Anna", "Max", "Lena", "Jonas", "Mia", "Paul", "Emma", "Leon"]
# Articles/short words that shouldn't be mistaken for the protagonist's name
# when deriving one from the story title.
_NAME_STOPWORDS = {"a", "an", "the", "der", "die", "das", "ein", "eine", "my", "la", "le"}


def _fallback_name(story: dict, rng: random.Random) -> str:
    """Pick a readable protagonist name for an offline draft.

    Prefer a proper-looking word from the title; otherwise a stable random
    German first name (seeded by story id, so a story keeps the same name).
    """
    for w in str(story.get("title", "")).split():
        cleaned = "".join(c for c in w if c.isalpha())
        if len(cleaned) >= 3 and cleaned.lower() not in _NAME_STOPWORDS:
            return cleaned[:16]
    return _OFFLINE_NAMES[story.get("id", 0) % len(_OFFLINE_NAMES)]


def _fallback_chapter(story, number, known, recent_summary, target_level, n_paras) -> dict:
    """A deterministic, offline chapter built from the seed wordbank."""
    rng = random.Random(f"{story['id']}:{number}")
    name = _fallback_name(story, rng)
    emoji = rng.choice(["📖", "🌞", "🚶", "🏙️", "🌧️", "✨"])
    paras = []
    for i in range(n_paras):
        tmpl = _FALLBACK_TEMPLATES[(number + i) % len(_FALLBACK_TEMPLATES)]
        paras.append(tmpl.format(name=name, emoji=emoji))

    # Glossary: every seed word that appears in the text, above A1 or otherwise useful.
    text = " ".join(paras)
    tokens = {wb.normalize(t) for t in re.findall(r"\w+", text, re.UNICODE)}
    glossary = [
        {"word": w, "lemma": w, "level": wb.level_of(w), "gloss": wb.gloss_of(w)}
        for w in sorted(tokens)
        if w in wb.WORDS
    ]
    quiz = [{
        "question": f"Worum geht es in Kapitel {number}?",
        "options": ["Um eine Reise", "Um einen Tag im Leben", "Um ein Haus"],
        "answer": 1,
        "explanation": "The chapter describes a day in the character's life.",
    }]
    return _normalise({
        "title": f"Kapitel {number}",
        "emoji": emoji,
        "paragraphs": paras,
        "glossary": glossary,
        "quiz": quiz,
        "summary": f"{name} erlebt einen ruhigen Tag (chapter {number}).",
    }, target_level)


# --------------------------------------------------------------------------- #
# Normalisation + public entry point
# --------------------------------------------------------------------------- #

def _normalise_quiz(raw) -> list[dict]:
    """Coerce a raw quiz list into clean {question, options, answer, explanation}."""
    quiz = []
    for q in (raw or [])[:5]:
        if not isinstance(q, dict):
            continue
        opts = [str(o) for o in (q.get("options") or []) if str(o).strip()]
        if len(opts) < 2:
            continue
        question = str(q.get("question") or "").strip()
        if not question:
            continue
        try:
            answer = int(q.get("answer", 0))
        except (TypeError, ValueError):
            answer = 0
        answer = max(0, min(answer, len(opts) - 1))
        quiz.append({
            "question": question,
            "options": opts,
            "answer": answer,
            "explanation": str(q.get("explanation") or "").strip(),
        })
    return quiz


def generate_quiz(paragraphs: list[str], n: int = 3) -> list[dict]:
    """Write a comprehension quiz from ONLY a chapter's text, in isolation.

    Deliberately given nothing but the finished paragraphs -- no story arc, no
    plot summary, no premise -- so the model cannot ask about events outside this
    chapter. Returns [] when the CLI is unavailable (offline / failure), so the
    caller keeps whatever quiz it already had.
    """
    text = "\n\n".join(p for p in paragraphs if str(p).strip()).strip()
    if not text:
        return []
    prompt = (
        "Below is the COMPLETE and ONLY text of one chapter from a German graded "
        f"reader. Write up to {n} short multiple-choice comprehension questions "
        "(in simple German) that check whether the reader understood THIS text.\n\n"
        "ABSOLUTE RULES:\n"
        "- Every question AND its correct answer must be verifiable directly from "
        "the text below -- a reader who read only this text must be able to answer.\n"
        "- Use NO outside knowledge. Do NOT ask about anything that is not "
        "explicitly stated in this text. Never ask about what might happen next or "
        "about events, people, or places not present in this text.\n"
        "- If the text is too short for good questions, write fewer (even zero).\n\n"
        f"CHAPTER TEXT:\n{text}\n\n"
        "Return ONLY a JSON object, no prose and no code fence:\n"
        '{"quiz": [{"question": "...", "options": ["A","B","C"], "answer": 0, '
        '"explanation": "one short English sentence"}]}'
    )
    try:
        data = _claude_cli(prompt, timeout=CLI_TIMEOUT)
    except Exception as e:  # noqa: BLE001 -- best-effort
        import logging
        logging.getLogger("wordguess.reader").info("quiz generation unavailable: %s", e)
        return []
    return _normalise_quiz(data.get("quiz"))


def _normalise(data: dict, target_level: str) -> dict:
    """Coerce a chapter payload into the shape the rest of the app expects."""
    paragraphs = [p.strip() for p in (data.get("paragraphs") or []) if str(p).strip()]
    if not paragraphs:
        paragraphs = ["(Dieses Kapitel ist leer.)"]

    glossary = []
    seen = set()
    for g in data.get("glossary") or []:
        if not isinstance(g, dict):
            continue
        word = str(g.get("word") or g.get("lemma") or "").strip()
        if not word:
            continue
        lemma = wb.normalize(str(g.get("lemma") or word))
        if lemma in seen:
            continue
        seen.add(lemma)
        glossary.append({
            "word": word,
            "lemma": lemma or word.lower(),
            "level": (g.get("level") or wb.level_of(lemma) or "?"),
            "gloss": str(g.get("gloss") or wb.gloss_of(lemma) or "").strip(),
        })

    quiz = _normalise_quiz(data.get("quiz"))

    return {
        "title": str(data.get("title") or "Kapitel").strip()[:120],
        "emoji": str(data.get("emoji") or "📄").strip()[:8] or "📄",
        "paragraphs": paragraphs,
        "glossary": glossary,
        "quiz": quiz,
        "summary": str(data.get("summary") or "").strip(),
        "level": target_level,
    }


def generate_chapter(story: dict, number: int, known: set[str],
                     recent_summary: str = "") -> dict:
    """Generate chapter ``number`` for ``story``.

    Pitches difficulty one notch above the reader's assessed level. Falls back to
    an offline chapter if Claude is unavailable, so a result is always returned.
    The returned dict has: title, emoji, paragraphs, glossary, quiz, summary,
    level, and an ``ai`` flag telling the UI whether it was model-authored.
    """
    assessed = wb.assess_level(known)
    # Story's chosen level wins if the reader set one explicitly higher.
    target_level = max(assessed, story.get("level", "A1"),
                       key=lambda l: wb.LEVELS.index(l) if l in wb.LEVELS else 0)
    n_paras = _PARAS_BY_LEVEL.get(target_level, 3)

    try:
        chapter = _claude_chapter(story, number, known, recent_summary,
                                  target_level, n_paras)
        chapter["ai"] = True
        return chapter
    except Exception as e:  # noqa: BLE001 -- any failure must still yield a chapter
        import logging
        logging.getLogger("wordguess.reader").warning(
            "chapter generation fell back to offline mode: %s", e
        )
        chapter = _fallback_chapter(story, number, known, recent_summary,
                                    target_level, n_paras)
        chapter["ai"] = False
        return chapter


def generate_story_meta(prompt: str, genre: str) -> dict:
    """Invent a short title + emoji for a new story from the reader's prompt.

    Offline fallback derives something reasonable from the prompt text.
    """
    if os.environ.get("WORDGUESS_OFFLINE"):
        return _meta_fallback(prompt, genre)
    try:
        data = _claude_cli(
            "Invent a short, catchy German book title (2-5 words) and one emoji "
            f"for a graded-reader story. Genre: {genre!r}. Reader's request: "
            f"{prompt!r}. Return ONLY JSON, no prose, no code fence: "
            '{"title": "...", "emoji": "..."}'
        )
        title = str(data.get("title") or "").strip()[:120]
        emoji = str(data.get("emoji") or "📖").strip()[:8]
        if title:
            return {"title": title, "emoji": emoji or "📖"}
    except Exception:  # noqa: BLE001
        pass
    return _meta_fallback(prompt, genre)


def translate_words(words: list[str], context: str = "") -> dict[str, dict]:
    """Translate many German words at once, in the context of a passage.

    Used at generation time to gloss a whole chapter's new vocabulary in a single
    CLI call. Returns ``{normalized_lemma: {word, lemma, level, gloss}}`` for the
    words that came back with a meaning; words that couldn't be translated are
    simply absent. Returns ``{}`` when the CLI is unavailable (offline / missing /
    timeout) so the caller falls back to whatever glosses it already has.
    """
    uniq: list[str] = []
    seen = set()
    for w in words:
        w = (w or "").strip()
        if w and w.lower() not in seen:
            seen.add(w.lower())
            uniq.append(w)
    if not uniq:
        return {}

    ctx = (context or "").strip()[:2500]
    numbered = "\n".join(f"{i + 1}. {w}" for i, w in enumerate(uniq))
    prompt = (
        "You are a precise German->English dictionary for a language learner. "
        "For EACH numbered German word below, give its meaning exactly as it is "
        "used in the passage (right sense, right article/case, singular vs "
        "plural).\n\nPASSAGE:\n" + (ctx or "(no passage)") + "\n\nWORDS:\n"
        + numbered + "\n\nReturn ONLY a JSON object, no prose and no code fence, "
        "with one entry per word in the same order:\n"
        '{"items": [{"word": "<the German word>", "lemma": "dictionary form", '
        '"level": "A1|A2|B1|B2|C1", "gloss": "concise English meaning, a few words"}]}'
    )
    try:
        data = _claude_cli(prompt, timeout=CLI_TIMEOUT)
    except Exception as e:  # noqa: BLE001 -- best-effort enrichment
        import logging
        logging.getLogger("wordguess.reader").info("batch word lookup unavailable: %s", e)
        return {}

    out: dict[str, dict] = {}
    for obj in (data.get("items") or []):
        if not isinstance(obj, dict):
            continue
        word = str(obj.get("word") or "").strip()
        gloss = str(obj.get("gloss") or "").strip()
        if not word or not gloss:
            continue
        key = wb.normalize(word)
        if not key:
            continue
        out[key] = {
            "word": word,
            "lemma": key,
            "level": str(obj.get("level") or "").strip() or "?",
            "gloss": gloss[:200],
        }
    return out


def translate_word(word: str, context: str = "") -> dict | None:
    """Translate one German word *in context* for a click-to-gloss lookup.

    Runs on the same subscription CLI as chapter generation, with a tighter
    timeout. Returns ``{"lemma", "level", "gloss"}`` or ``None`` if unavailable
    (offline, CLI missing, timeout, or an empty result) -- callers then just show
    whatever gloss they already had. Passing the surrounding sentence makes the
    gloss sense- and case-correct (e.g. a word's meaning here, not a generic one).
    """
    word = (word or "").strip()
    if not word:
        return None
    ctx = (context or "").strip()
    ctx_line = f'\n\nIt appears in this sentence:\n"{ctx[:400]}"' if ctx else ""
    prompt = (
        "You are a precise German->English dictionary for a language learner. "
        f'Give the meaning of the German word "{word}" exactly as it is used'
        f"{' in the sentence below' if ctx else ''}.{ctx_line}\n\n"
        "Return ONLY a JSON object, no prose and no code fence:\n"
        '{"lemma": "dictionary form (infinitive, or nominative singular with its '
        'article for nouns)", "level": "A1|A2|B1|B2|C1", '
        '"gloss": "concise English meaning in this context, a few words"}'
    )
    try:
        data = _claude_cli(prompt, timeout=CLI_LOOKUP_TIMEOUT)
    except Exception as e:  # noqa: BLE001 -- lookup is best-effort
        import logging
        logging.getLogger("wordguess.reader").info("word lookup unavailable: %s", e)
        return None
    gloss = str(data.get("gloss") or "").strip()
    if not gloss:
        return None
    return {
        "lemma": wb.normalize(str(data.get("lemma") or word)) or word.lower(),
        "level": str(data.get("level") or "").strip() or "?",
        "gloss": gloss[:200],
    }


def _meta_fallback(prompt: str, genre: str) -> dict:
    base = (prompt or genre or "Meine Geschichte").strip()
    title = base[:60].rstrip(".,!? ").title() or "Meine Geschichte"
    emoji = {"mystery": "🕵️", "fantasy": "🐉", "romance": "❤️", "adventure": "🗺️",
             "scifi": "🚀", "fairytale": "🏰", "comedy": "😄"}.get(genre.lower(), "📖")
    return {"title": title, "emoji": emoji}

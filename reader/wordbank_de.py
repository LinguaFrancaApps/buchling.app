"""Seed German vocabulary bucketed by CEFR level (A1 -> C1).

This is the *global* word table the dashboard counts against and the generator
uses to pitch difficulty. It is intentionally a curated starter set of the most
frequent German words rather than an exhaustive dictionary -- the reader's own
``word_stats`` grows organically as they read, and the generator returns a
per-chapter glossary for anything not listed here.

Each entry: ``lemma -> (level, english_gloss)``. Lemmas are lowercase dictionary
forms; nouns keep their article-free singular. ``normalize`` maps an arbitrary
surface token to a lookup key.
"""

import re
import unicodedata

# CEFR levels in ascending order; used for "next level up" difficulty targeting.
LEVELS = ["A1", "A2", "B1", "B2", "C1"]

# fmt: off
WORDS: dict[str, tuple[str, str]] = {
    # ---- A1: survival core -------------------------------------------------
    "ich": ("A1", "I"), "du": ("A1", "you (informal)"), "er": ("A1", "he"),
    "sie": ("A1", "she / they"), "es": ("A1", "it"), "wir": ("A1", "we"),
    "ihr": ("A1", "you (plural)"), "sein": ("A1", "to be"), "haben": ("A1", "to have"),
    "werden": ("A1", "to become"), "und": ("A1", "and"), "oder": ("A1", "or"),
    "aber": ("A1", "but"), "nicht": ("A1", "not"), "kein": ("A1", "no / none"),
    "ja": ("A1", "yes"), "nein": ("A1", "no"), "ein": ("A1", "a / one"),
    "der": ("A1", "the (m.)"), "die": ("A1", "the (f./pl.)"), "das": ("A1", "the (n.) / that"),
    "mann": ("A1", "man"), "frau": ("A1", "woman / Mrs."), "kind": ("A1", "child"),
    "haus": ("A1", "house"), "tag": ("A1", "day"), "nacht": ("A1", "night"),
    "zeit": ("A1", "time"), "jahr": ("A1", "year"), "wasser": ("A1", "water"),
    "brot": ("A1", "bread"), "essen": ("A1", "to eat / food"), "trinken": ("A1", "to drink"),
    "gehen": ("A1", "to go"), "kommen": ("A1", "to come"), "machen": ("A1", "to do / make"),
    "sehen": ("A1", "to see"), "sagen": ("A1", "to say"), "gut": ("A1", "good"),
    "schlecht": ("A1", "bad"), "groß": ("A1", "big / tall"), "klein": ("A1", "small"),
    "neu": ("A1", "new"), "alt": ("A1", "old"), "hier": ("A1", "here"),
    "da": ("A1", "there"), "heute": ("A1", "today"), "morgen": ("A1", "tomorrow / morning"),
    "hund": ("A1", "dog"), "katze": ("A1", "cat"), "stadt": ("A1", "city"),
    "schule": ("A1", "school"), "buch": ("A1", "book"), "freund": ("A1", "friend"),
    "mutter": ("A1", "mother"), "vater": ("A1", "father"), "name": ("A1", "name"),
    "hallo": ("A1", "hello"), "danke": ("A1", "thank you"), "bitte": ("A1", "please / you're welcome"),
    "wie": ("A1", "how / as"), "was": ("A1", "what"), "wer": ("A1", "who"),
    "wo": ("A1", "where"), "wann": ("A1", "when"), "warum": ("A1", "why"),
    "viel": ("A1", "much / a lot"), "wenig": ("A1", "little / few"), "mehr": ("A1", "more"),
    "auch": ("A1", "also"), "sehr": ("A1", "very"), "schön": ("A1", "beautiful / nice"),
    "lieben": ("A1", "to love"), "wohnen": ("A1", "to live / reside"), "arbeiten": ("A1", "to work"),
    "sprechen": ("A1", "to speak"), "lesen": ("A1", "to read"), "schreiben": ("A1", "to write"),

    # ---- A2: everyday life -------------------------------------------------
    "weil": ("A2", "because"), "wenn": ("A2", "if / when"), "dann": ("A2", "then"),
    "schon": ("A2", "already"), "noch": ("A2", "still / yet"), "immer": ("A2", "always"),
    "nie": ("A2", "never"), "oft": ("A2", "often"), "manchmal": ("A2", "sometimes"),
    "gestern": ("A2", "yesterday"), "woche": ("A2", "week"), "monat": ("A2", "month"),
    "stunde": ("A2", "hour"), "minute": ("A2", "minute"), "geld": ("A2", "money"),
    "arbeit": ("A2", "work / job"), "reise": ("A2", "trip / journey"), "zug": ("A2", "train"),
    "auto": ("A2", "car"), "straße": ("A2", "street"), "weg": ("A2", "way / path"),
    "markt": ("A2", "market"), "laden": ("A2", "shop"), "kaufen": ("A2", "to buy"),
    "verkaufen": ("A2", "to sell"), "bezahlen": ("A2", "to pay"), "kosten": ("A2", "to cost"),
    "wetter": ("A2", "weather"), "regen": ("A2", "rain"), "schnee": ("A2", "snow"),
    "sonne": ("A2", "sun"), "wind": ("A2", "wind"), "kalt": ("A2", "cold"),
    "warm": ("A2", "warm"), "heiß": ("A2", "hot"), "wald": ("A2", "forest"),
    "berg": ("A2", "mountain"), "fluss": ("A2", "river"), "meer": ("A2", "sea"),
    "tier": ("A2", "animal"), "vogel": ("A2", "bird"), "pferd": ("A2", "horse"),
    "finden": ("A2", "to find"), "suchen": ("A2", "to search"), "brauchen": ("A2", "to need"),
    "geben": ("A2", "to give"), "nehmen": ("A2", "to take"), "bringen": ("A2", "to bring"),
    "fragen": ("A2", "to ask"), "antworten": ("A2", "to answer"), "warten": ("A2", "to wait"),
    "bleiben": ("A2", "to stay"), "verstehen": ("A2", "to understand"), "wissen": ("A2", "to know"),
    "denken": ("A2", "to think"), "glauben": ("A2", "to believe"), "fühlen": ("A2", "to feel"),
    "spielen": ("A2", "to play"), "lernen": ("A2", "to learn"), "helfen": ("A2", "to help"),
    "zeigen": ("A2", "to show"), "öffnen": ("A2", "to open"), "schließen": ("A2", "to close"),
    "glücklich": ("A2", "happy"), "traurig": ("A2", "sad"), "müde": ("A2", "tired"),
    "wichtig": ("A2", "important"), "schnell": ("A2", "fast"), "langsam": ("A2", "slow"),
    "leicht": ("A2", "easy / light"), "schwer": ("A2", "hard / heavy"), "richtig": ("A2", "correct"),
    "falsch": ("A2", "wrong"), "zusammen": ("A2", "together"), "allein": ("A2", "alone"),

    # ---- B1: opinion, abstraction ------------------------------------------
    "obwohl": ("B1", "although"), "trotzdem": ("B1", "nevertheless"), "deshalb": ("B1", "therefore"),
    "außerdem": ("B1", "besides"), "jedoch": ("B1", "however"), "zwar": ("B1", "admittedly"),
    "erfahrung": ("B1", "experience"), "entscheidung": ("B1", "decision"), "meinung": ("B1", "opinion"),
    "gefühl": ("B1", "feeling"), "gedanke": ("B1", "thought"), "erinnerung": ("B1", "memory"),
    "zukunft": ("B1", "future"), "vergangenheit": ("B1", "past"), "gesellschaft": ("B1", "society"),
    "umwelt": ("B1", "environment"), "regierung": ("B1", "government"), "gesundheit": ("B1", "health"),
    "beziehung": ("B1", "relationship"), "möglichkeit": ("B1", "possibility"), "grund": ("B1", "reason"),
    "ziel": ("B1", "goal"), "lösung": ("B1", "solution"), "problem": ("B1", "problem"),
    "entwickeln": ("B1", "to develop"), "erklären": ("B1", "to explain"), "beschreiben": ("B1", "to describe"),
    "entscheiden": ("B1", "to decide"), "erreichen": ("B1", "to reach / achieve"), "vermeiden": ("B1", "to avoid"),
    "erlauben": ("B1", "to allow"), "verbieten": ("B1", "to forbid"), "sich erinnern": ("B1", "to remember"),
    "sich freuen": ("B1", "to be glad"), "sich ärgern": ("B1", "to get annoyed"), "vorschlagen": ("B1", "to suggest"),
    "plötzlich": ("B1", "suddenly"), "endlich": ("B1", "finally"), "eigentlich": ("B1", "actually"),
    "vielleicht": ("B1", "maybe"), "wahrscheinlich": ("B1", "probably"), "ungewöhnlich": ("B1", "unusual"),
    "neugierig": ("B1", "curious"), "vorsichtig": ("B1", "careful"), "mutig": ("B1", "brave"),

    # ---- B2+: nuance -------------------------------------------------------
    "dennoch": ("B2", "yet / nonetheless"), "angesichts": ("B2", "in view of"),
    "verantwortung": ("B2", "responsibility"), "bewusstsein": ("B2", "awareness"),
    "zusammenhang": ("B2", "connection / context"), "auswirkung": ("B2", "impact"),
    "wahrnehmen": ("B2", "to perceive"), "berücksichtigen": ("B2", "to take into account"),
    "verwirklichen": ("B2", "to realise / fulfil"), "nachdenklich": ("B2", "pensive"),
    "unvermeidlich": ("C1", "inevitable"), "beiläufig": ("C1", "casual / in passing"),
    "zwiespältig": ("C1", "ambivalent"), "verheißungsvoll": ("C1", "auspicious"),
}
# fmt: on

# Very common German function words that shouldn't count as "vocabulary to learn"
# when a reader clicks them -- still tracked, but treated as A1 by default.
_PUNCT_RE = re.compile(r"^[\W_]+|[\W_]+$", re.UNICODE)


_NAME_GLOSS_RE = re.compile(r"\bname\b|\bnamed\b|protagonist|surname|nickname|first name", re.I)
_NAME_EXCEPTIONS = {"name", "vorname", "nachname", "spitzname", "namen"}


def looks_like_name(word: str, gloss: str = "", lemma: str = "") -> bool:
    """Heuristic: is this a proper noun (a person/place name) rather than vocabulary?

    German capitalises every noun, so capitalisation alone can't tell a name from
    a common noun. We lean on the AI gloss, which marks names (e.g. "Mui (a girl's
    name)") or leaves a proper noun untranslated (gloss echoes the word).
    """
    w = (word or "").strip()
    lem = (lemma or w).strip().lower()
    g = (gloss or "").strip()
    if not w or lem in _NAME_EXCEPTIONS or not w[0].isalpha():
        return False
    if w.isupper() and len(w) >= 2:
        return True   # all-caps initials / acronym, e.g. "CK"
    if not w[0].isupper():
        return False
    if _NAME_GLOSS_RE.search(g):
        return True
    # Untranslated proper noun: the gloss echoes the word WITH its capital. This
    # is case-sensitive so German-English cognates (Park->"park", Hand->"hand")
    # are NOT mistaken for names.
    if g and g.strip(".").strip() == w:
        return True
    return False


def normalize(token: str) -> str:
    """Lowercase a surface token and strip surrounding punctuation/quotes.

    Keeps internal German letters (umlauts, ß) intact. Returns ``""`` for a
    token that is punctuation only.
    """
    if not token:
        return ""
    # Normalise unicode so "ﬀ"-style ligatures and combining marks compare equal.
    token = unicodedata.normalize("NFC", token)
    token = _PUNCT_RE.sub("", token)
    return token.lower()


def level_of(lemma: str) -> str:
    """CEFR level for a lemma, or ``'?'`` if unknown to the seed bank."""
    entry = WORDS.get(normalize(lemma))
    return entry[0] if entry else "?"


def gloss_of(lemma: str) -> str:
    entry = WORDS.get(normalize(lemma))
    return entry[1] if entry else ""


def words_at_level(level: str) -> list[str]:
    return [w for w, (lvl, _) in WORDS.items() if lvl == level]


def next_level(level: str) -> str:
    """The level one step above ``level`` (clamped at the top)."""
    try:
        i = LEVELS.index(level)
    except ValueError:
        return "A1"
    return LEVELS[min(i + 1, len(LEVELS) - 1)]


def assess_level(known: set[str]) -> str:
    """Estimate the reader's CEFR level from the lemmas they know.

    Simple threshold ladder: you're "at" a level once you know a solid share of
    the seed words up to and including it. New readers start at A1.
    """
    if not known:
        return "A1"
    known = {normalize(k) for k in known}
    reached = "A1"
    for level in LEVELS:
        pool = set(words_at_level(level))
        if not pool:
            continue
        coverage = len(pool & known) / len(pool)
        # Need to know ~60% of a level's core words to be credited with it.
        if coverage >= 0.6:
            reached = level
        else:
            break
    return reached

"""German graded-reader extension for wordguess.app.

A single-user, Du-Chinese-style reader for German: you describe the kind of
story you want, the app generates it chapter by chapter at a difficulty tuned
to the words you already know, and every word you read (and every word you look
up) is tracked so the next chapter can be pitched just past your current level.

Submodules:
  db            -- PostgreSQL schema + data-access helpers (psycopg v3).
  wordbank_de   -- the seed CEFR-tagged German vocabulary + lemmatisation.
  generate      -- Claude-backed chapter generation (graceful offline fallback).
  routes        -- the Flask Blueprint (library, reader, dashboard, APIs).
"""

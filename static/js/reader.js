/* Buchling reader — vanilla JS, no build step. Dispatches on window.READER.mode. */
(function () {
  "use strict";

  async function postJSON(url, body) {
    const r = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body || {}),
    });
    return r.json().catch(() => ({}));
  }

  // ----- German tokenisation (mirror of reader/wordbank_de.normalize) -----
  function normalize(token) {
    if (!token) return "";
    return token.normalize("NFC").replace(/^[^0-9A-Za-zÀ-ÿ]+|[^0-9A-Za-zÀ-ÿ]+$/g, "").toLowerCase();
  }

  // =======================================================================
  // New-story form
  // =======================================================================
  function initNew() {
    const form = document.getElementById("new-story");
    if (!form) return;
    const genreInput = form.querySelector('input[name="genre"]');
    form.querySelectorAll(".chip").forEach((chip) => {
      chip.addEventListener("click", () => {
        form.querySelectorAll(".chip").forEach((c) => c.classList.remove("on"));
        chip.classList.add("on");
        genreInput.value = chip.dataset.value;
      });
    });
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const btn = form.querySelector('button[type="submit"]');
      const hint = document.getElementById("new-hint");
      btn.disabled = true;
      hint.hidden = false;
      const payload = {
        prompt: form.prompt.value,
        genre: genreInput.value,
        level: form.level.value,
        target_chapters: form.target_chapters.value,
        open_ended: form.open_ended.checked,
      };
      const res = await postJSON("/api/stories", payload);
      if (res && res.url) window.location = res.url;
      else { btn.disabled = false; hint.textContent = "Something went wrong — try again."; }
    });
  }

  // =======================================================================
  // Library (delete)
  // =======================================================================
  function initLibrary() {
    document.querySelectorAll("[data-del]").forEach((btn) => {
      btn.addEventListener("click", async (e) => {
        e.preventDefault();
        if (!confirm("Delete this story and all its chapters?")) return;
        await fetch("/api/stories/" + btn.dataset.del, { method: "DELETE" });
        btn.closest(".story-card").remove();
      });
    });
  }

  // =======================================================================
  // Story page (generate next chapter)
  // =======================================================================
  function initStory() {
    const btn = document.getElementById("next-chapter");
    if (btn) {
      btn.addEventListener("click", async () => {
        const hint = document.getElementById("gen-hint");
        btn.disabled = true;
        hint.hidden = false;
        const res = await postJSON("/api/stories/" + btn.dataset.story + "/chapters", {});
        if (res && res.url) window.location = res.url;
        else {
          btn.disabled = false;
          hint.textContent = res && res.error === "story complete"
            ? "This story is complete."
            : (res && res.message) || "Generation failed — try again.";
        }
      });
    }
    initTabs();
    initRating();
    initKeywordAudio();
  }

  // ----- Chapters / Keywords tabs -----
  function initTabs() {
    const tabsEl = document.getElementById("story-tabs");
    if (!tabsEl) return;
    const tabs = tabsEl.querySelectorAll(".tab");
    const panels = document.querySelectorAll(".tab-panel");
    tabs.forEach((t) => t.addEventListener("click", () => {
      tabs.forEach((x) => x.classList.toggle("on", x === t));
      panels.forEach((p) => (p.hidden = p.dataset.panel !== t.dataset.tab));
    }));
  }

  // ----- Keyword 🔊 -----
  function initKeywordAudio() {
    let voice = null;
    function pick() {
      const v = window.speechSynthesis ? speechSynthesis.getVoices() : [];
      voice = v.find((x) => x.lang && x.lang.toLowerCase().startsWith("de")) || null;
    }
    if (window.speechSynthesis) { pick(); speechSynthesis.onvoiceschanged = pick; }
    document.querySelectorAll(".kw-say").forEach((el) => {
      el.addEventListener("click", () => {
        if (!window.speechSynthesis) return;
        speechSynthesis.cancel();
        const u = new SpeechSynthesisUtterance(el.dataset.say || "");
        u.lang = "de-DE"; if (voice) u.voice = voice; u.rate = 0.95;
        speechSynthesis.speak(u);
      });
    });
  }

  // ----- Star rating (0–5, half stars) -----
  function initRating() {
    const root = document.getElementById("story-rating");
    if (!root) return;
    const starsEl = root.querySelector(".stars");
    const clearBtn = root.querySelector(".rating-clear");
    let value = parseFloat(root.dataset.rating);
    if (isNaN(value)) value = 0;

    // Build 5 star cells.
    const cells = [];
    for (let i = 0; i < 5; i++) {
      const s = document.createElement("span");
      s.className = "star";
      s.textContent = "★";
      s.addEventListener("mousemove", (e) => paint(valueAt(i, e)));
      s.addEventListener("click", (e) => commit(valueAt(i, e)));
      starsEl.appendChild(s);
      cells.push(s);
    }
    starsEl.addEventListener("mouseleave", () => paint(value));

    function valueAt(i, e) {
      const r = e.currentTarget.getBoundingClientRect();
      return i + (e.clientX - r.left < r.width / 2 ? 0.5 : 1);
    }
    function paint(v) {
      cells.forEach((s, i) => {
        s.classList.toggle("full", v >= i + 1);
        s.classList.toggle("half", v >= i + 0.5 && v < i + 1);
      });
    }
    async function commit(v) {
      value = v;
      paint(value);
      clearBtn.hidden = false;
      await postJSON("/api/stories/" + root.dataset.story + "/rating", { rating: v });
    }
    clearBtn.addEventListener("click", async () => {
      value = 0; paint(0); clearBtn.hidden = true;
      await postJSON("/api/stories/" + root.dataset.story + "/rating", { rating: null });
    });

    paint(value);
    clearBtn.hidden = !(value > 0);
  }

  // =======================================================================
  // Chapter reader
  // =======================================================================
  function initChapter() {
    const shell = document.getElementById("reader");
    if (!shell) return;
    const data = JSON.parse(document.getElementById("chapter-data").textContent);
    const chapterId = shell.dataset.chapterId;

    // Glossary lookup by normalized lemma and by surface form.
    const glossMap = {};
    (data.glossary || []).forEach((g) => {
      const l = normalize(g.lemma || g.word);
      if (l) glossMap[l] = g;
      const w = normalize(g.word || "");
      if (w && !glossMap[w]) glossMap[w] = g;
    });

    // ---- Build pages: 1 paragraph per page (large type, book-like) ----
    const paras = data.paragraphs || [];
    const pagesEl = document.getElementById("pages");
    const pages = [];
    const seenWords = {}; // lemma -> {word, lemma, level, gloss}

    // Wrap every German word of `text` in a clickable .word span (punctuation and
    // emoji stay as plain text). Shared by the prose, the chapter title, and the
    // quiz questions, so unknown words are glossable everywhere -- not just in the
    // body.
    function fillClickable(parentEl, text) {
      (text || "").split(/(\s+)/).forEach((part) => {
        if (/^\s+$/.test(part) || part === "") { parentEl.appendChild(document.createTextNode(part)); return; }
        const m = part.match(/^([^0-9A-Za-zÀ-ÿ]*)([0-9A-Za-zÀ-ÿ'’-]*)([^0-9A-Za-zÀ-ÿ]*)$/);
        if (!m || !m[2]) { parentEl.appendChild(document.createTextNode(part)); return; }
        if (m[1]) parentEl.appendChild(document.createTextNode(m[1]));
        const span = document.createElement("span");
        span.className = "word";
        span.textContent = m[2];
        const lemma = normalize(m[2]);
        span.dataset.lemma = lemma;
        parentEl.appendChild(span);
        if (m[3]) parentEl.appendChild(document.createTextNode(m[3]));
        if (lemma && !seenWords[lemma]) {
          const g = glossMap[lemma] || {};
          seenWords[lemma] = { word: m[2], lemma, level: g.level || "?", gloss: g.gloss || "" };
        }
      });
    }

    paras.forEach((text) => {
      const p = document.createElement("div");
      p.className = "page-prose notranslate";
      // Mark the German prose so the browser's own machine-translation leaves it
      // alone -- otherwise Chrome/Safari rewrite the words and click-to-gloss
      // (which relies on the original German) breaks.
      p.lang = "de";
      p.translate = false;
      const para = document.createElement("p");
      fillClickable(para, text);
      p.appendChild(para);
      pages.push(p);
    });
    if (!pages.length) { const p = document.createElement("div"); p.className = "page-prose"; p.textContent = "…"; pages.push(p); }

    // The chapter title can hold unknown words too -- make it glossable.
    const titleEl = shell.querySelector(".chapter-title");
    if (titleEl) { const raw = titleEl.textContent; titleEl.textContent = ""; fillClickable(titleEl, raw); }

    const endcard = document.getElementById("endcard");
    // The quiz + feedback live on their OWN final page, after the last paragraph,
    // so finishing the last page of prose no longer jumps you into the quiz.
    const QUIZ = pages.length;        // index of the end-card page
    const steps = pages.length + 1;   // prose pages + the end-card page

    let current = 0;
    const dotsEl = document.getElementById("page-dots");
    for (let i = 0; i < steps; i++) {
      const d = document.createElement("span");
      d.className = i === QUIZ ? "dot quiz-dot" : "dot";
      if (i === QUIZ) d.title = "Quiz & feedback";
      d.addEventListener("click", () => showPage(i));
      dotsEl.appendChild(d);
    }

    const prevBtn = document.getElementById("prev-page");
    const nextBtn = document.getElementById("next-page");

    function showPage(i) {
      current = Math.max(0, Math.min(i, steps - 1));
      const onQuiz = current === QUIZ;
      pagesEl.hidden = onQuiz;
      endcard.hidden = !onQuiz;
      if (!onQuiz) {
        pagesEl.innerHTML = "";
        pagesEl.appendChild(pages[current]);
      }
      dotsEl.querySelectorAll(".dot").forEach((d, j) => d.classList.toggle("on", j === current));
      prevBtn.disabled = current === 0;
      nextBtn.hidden = onQuiz;  // on the quiz page, use the end-card's own buttons
      nextBtn.textContent = current === QUIZ - 1 ? "Finish reading ›" : "Next ›";
      window.scrollTo({ top: 0, behavior: "smooth" });
    }

    prevBtn.addEventListener("click", () => showPage(current - 1));
    nextBtn.addEventListener("click", () => showPage(current + 1));
    document.addEventListener("keydown", (e) => {
      if (e.key === "ArrowLeft") showPage(current - 1);
      else if (e.key === "ArrowRight") showPage(current + 1);
    });

    // ---- Word gloss popover + lookup tracking ----
    const pop = document.getElementById("gloss-pop");
    let popWord = null;

    shell.addEventListener("click", async (e) => {
      const span = e.target.closest(".word");
      if (!span) return;
      e.stopPropagation();
      popWord = span;
      const lemma = span.dataset.lemma;
      const g = glossMap[lemma] || seenWords[lemma] || {};
      // Show immediately: a known gloss, or a "looking up…" placeholder while the
      // server translates the word in context.
      showPop(span, span.textContent, g.level || "?", g.gloss || "⋯");
      span.classList.add("looked");
      const sentence = (span.closest("p, .q-text, .chapter-title") || {}).textContent || "";
      const res = await postJSON("/api/lookup", {
        lemma, word: span.textContent, level: g.level, gloss: g.gloss,
        context: sentence.slice(0, 400),
      });
      if (popWord === span) {
        const gloss = (res && res.gloss) || g.gloss || "(no translation found)";
        showPop(span, span.textContent, (res && res.level) || g.level || "?", gloss);
      }
    });

    function showPop(anchor, word, level, gloss) {
      pop.innerHTML =
        '<div><span class="gp-word"></span><span class="gp-level"></span>' +
        '<span class="gp-say" title="Say it">🔊</span></div><div class="gp-gloss"></div>';
      pop.querySelector(".gp-word").textContent = word;
      pop.querySelector(".gp-level").textContent = level && level !== "?" ? level : "";
      pop.querySelector(".gp-gloss").textContent = gloss || "(no gloss)";
      pop.querySelector(".gp-say").addEventListener("click", (ev) => { ev.stopPropagation(); speak(word); });
      pop.hidden = false;
      pop.classList.remove("below");
      const r = anchor.getBoundingClientRect();
      const vw = document.documentElement.clientWidth;
      const px = window.scrollX + r.left + r.width / 2;   // word centre (page coords)
      pop.style.left = "0px"; pop.style.top = "0px";
      const pw = pop.offsetWidth, ph = pop.offsetHeight;
      // Horizontal: clamp so the whole bubble stays on screen (mobile-safe).
      let left = px - pw / 2;
      left = Math.max(8, Math.min(left, window.scrollX + vw - pw - 8));
      // Vertical: prefer above the word; flip below if it would clip the top
      // of the viewport (e.g. tapping a word on the first line on a phone).
      const roomAbove = r.top - ph - 12;
      let top;
      if (roomAbove < 4) {
        pop.classList.add("below");
        top = window.scrollY + r.bottom + 10;
      } else {
        top = window.scrollY + r.top - ph - 10;
      }
      pop.style.left = left + "px";
      pop.style.top = top + "px";
      pop.style.setProperty("--arrow", (px - left) + "px");
    }
    document.addEventListener("click", () => { pop.hidden = true; popWord = null; });

    // ---- Record words seen (once) + mark chapter read ----
    postJSON("/api/chapters/" + chapterId + "/seen", { words: Object.values(seenWords) });

    // ---- Font sizing ----
    let size = parseFloat(localStorage.getItem("reader-size") || "1.6");
    function applySize() {
      document.documentElement.style.setProperty("--read-size", size + "rem");
      localStorage.setItem("reader-size", size);
    }
    applySize();
    document.getElementById("font-bigger").addEventListener("click", () => { size = Math.min(size + 0.15, 3); applySize(); });
    document.getElementById("font-smaller").addEventListener("click", () => { size = Math.max(size - 0.15, 1); applySize(); });

    // ---- Text-to-speech (Web Speech API, de-DE) ----
    const ttsBtn = document.getElementById("tts-toggle");
    let germanVoice = null;
    function pickVoice() {
      const voices = window.speechSynthesis ? speechSynthesis.getVoices() : [];
      germanVoice = voices.find((v) => v.lang && v.lang.toLowerCase().startsWith("de")) || null;
    }
    if (window.speechSynthesis) {
      pickVoice();
      speechSynthesis.onvoiceschanged = pickVoice;
    }
    function speak(text) {
      if (!window.speechSynthesis) return;
      speechSynthesis.cancel();
      const u = new SpeechSynthesisUtterance(text);
      u.lang = "de-DE";
      if (germanVoice) u.voice = germanVoice;
      u.rate = 0.95;
      speechSynthesis.speak(u);
    }
    let reading = false;
    ttsBtn.addEventListener("click", () => {
      if (!window.speechSynthesis) { alert("Your browser doesn't support speech synthesis."); return; }
      if (reading) { speechSynthesis.cancel(); reading = false; ttsBtn.classList.remove("on"); return; }
      reading = true; ttsBtn.classList.add("on");
      const text = (pages[current].textContent || "").trim();
      const u = new SpeechSynthesisUtterance(text);
      u.lang = "de-DE"; if (germanVoice) u.voice = germanVoice; u.rate = 0.95;
      u.onend = () => { reading = false; ttsBtn.classList.remove("on"); };
      speechSynthesis.speak(u);
    });

    // ---- Quiz ----
    buildQuiz(data.quiz || []);
    // Make the quiz *question* words glossable too. (Options stay plain text so a
    // tap still selects the answer rather than opening a gloss.)
    document.querySelectorAll("#quiz .q-text").forEach((qt) => {
      const raw = qt.textContent;
      qt.textContent = "";
      fillClickable(qt, raw);
    });

    // ---- Feedback ----
    initFeedback(chapterId);

    showPage(0);
  }

  function buildQuiz(quiz) {
    const el = document.getElementById("quiz");
    if (!quiz.length) { el.remove(); return; }
    const h = document.createElement("h3");
    h.textContent = "Quick check";
    el.appendChild(h);
    quiz.forEach((q) => {
      const box = document.createElement("div");
      box.className = "quiz-q";
      const qt = document.createElement("div");
      qt.className = "q-text";
      qt.textContent = q.question;
      box.appendChild(qt);
      let answered = false;
      q.options.forEach((opt, idx) => {
        const b = document.createElement("button");
        b.className = "quiz-opt";
        b.type = "button";
        b.textContent = opt;
        b.addEventListener("click", () => {
          if (answered) return;
          answered = true;
          const correct = idx === q.answer;
          b.classList.add(correct ? "correct" : "wrong");
          if (!correct) {
            const opts = box.querySelectorAll(".quiz-opt");
            if (opts[q.answer]) opts[q.answer].classList.add("correct");
          }
          if (q.explanation) {
            const ex = document.createElement("div");
            ex.className = "quiz-expl";
            ex.textContent = q.explanation;
            box.appendChild(ex);
          }
        });
        box.appendChild(b);
      });
      el.appendChild(box);
    });
  }

  function initFeedback(chapterId) {
    const form = document.getElementById("feedback");
    if (!form) return;
    const state = {};
    const saved = document.getElementById("fb-saved");
    let timer = null;
    function save() {
      clearTimeout(timer);
      timer = setTimeout(async () => {
        await postJSON("/api/chapters/" + chapterId + "/feedback", {
          difficulty: state.difficulty,
          entertaining: state.entertaining,
          mistakes: form.mistakes.value,
          note: form.note.value,
        });
        saved.hidden = false;
        setTimeout(() => (saved.hidden = true), 2000);
      }, 500);
    }
    form.querySelectorAll(".fb-group").forEach((group) => {
      const field = group.dataset.field;
      group.querySelectorAll("button").forEach((btn) => {
        btn.addEventListener("click", () => {
          group.querySelectorAll("button").forEach((b) => b.classList.remove("on"));
          btn.classList.add("on");
          state[field] = btn.dataset.value;
          save();
        });
      });
    });
    form.mistakes.addEventListener("change", save);
    form.note.addEventListener("change", save);

    const go = document.getElementById("go-next");
    if (go) {
      const shell = document.getElementById("reader");
      go.addEventListener("click", () => { window.location = shell.dataset.nextUrl; });
    }
  }

  // =======================================================================
  // Practice (vocabulary review — multiple choice)
  // =======================================================================
  function initPractice() {
    const root = document.getElementById("practice");
    if (!root) return;
    const modesEl = document.getElementById("practice-modes");
    const area = document.getElementById("practice-area");
    const pq = document.getElementById("pq");
    const progressEl = document.getElementById("pq-progress");
    const scoreEl = document.getElementById("pq-score");
    const doneEl = document.getElementById("practice-done");
    if (!modesEl || !area || !pq) return;   // pool == 0: template shows "go read"

    // German TTS.
    let germanVoice = null;
    function pickVoice() {
      const v = window.speechSynthesis ? speechSynthesis.getVoices() : [];
      germanVoice = v.find((x) => x.lang && x.lang.toLowerCase().startsWith("de")) || null;
    }
    if (window.speechSynthesis) { pickVoice(); speechSynthesis.onvoiceschanged = pickVoice; }
    function speak(t) {
      if (!window.speechSynthesis) return;
      speechSynthesis.cancel();
      const u = new SpeechSynthesisUtterance(t);
      u.lang = "de-DE"; if (germanVoice) u.voice = germanVoice; u.rate = 0.95;
      speechSynthesis.speak(u);
    }

    let mode = "quiz", questions = [], idx = 0, correctCount = 0;

    modesEl.querySelectorAll("[data-mode]").forEach((b) =>
      b.addEventListener("click", () => start(b.dataset.mode)));

    async function start(m) {
      mode = m;
      modesEl.hidden = true; doneEl.hidden = true; area.hidden = false;
      pq.innerHTML = "<p class='muted'>Loading your words…</p>";
      const res = await postJSON("/api/practice/session", { count: 10 });
      questions = (res && res.questions) || [];
      idx = 0; correctCount = 0;
      if (!questions.length) {
        pq.innerHTML = "<p class='muted'>Not enough distinct words to practice yet — read a little more and come back.</p>";
        return;
      }
      render();
    }

    function score() {
      scoreEl.textContent = (mode === "flash" ? "Knew: " : "Score: ") + correctCount + "/" + (idx + 1);
    }
    // Record one answer against the unified knowledge model (correct = positive).
    function record(lemma, correct) {
      if (correct) correctCount++;
      score();
      postJSON("/api/practice/answer", { lemma: lemma, correct: correct });
    }
    function nextBtn() {
      const cont = document.createElement("button");
      cont.className = "btn big";
      cont.textContent = idx + 1 < questions.length ? "Next ›" : "Finish ›";
      cont.addEventListener("click", () => { idx++; if (idx < questions.length) render(); else finish(); });
      pq.appendChild(cont);
    }

    function render() {
      const noun = mode === "flash" ? "Card " : "Question ";
      progressEl.textContent = noun + (idx + 1) + " of " + questions.length;
      scoreEl.textContent = (mode === "flash" ? "Knew: " : "Score: ") + correctCount + "/" + idx;
      pq.innerHTML = "";
      if (mode === "flash") renderCard(); else renderQ();
    }

    // ---- Flashcards: self-reported 👍 / 👎 ----
    function renderCard() {
      const q = questions[idx];
      const card = document.createElement("div");
      card.className = "flashcard";
      const w = document.createElement("div");
      w.className = "fc-word"; w.lang = "de"; w.textContent = q.word;
      const say = document.createElement("span");
      say.className = "pq-say"; say.title = "Say it"; say.textContent = " 🔊";
      say.addEventListener("click", () => speak(q.word));
      w.appendChild(say); card.appendChild(w);
      pq.appendChild(card);

      const showBtn = document.createElement("button");
      showBtn.className = "btn big"; showBtn.textContent = "Show answer";
      showBtn.addEventListener("click", () => {
        showBtn.remove();
        const ans = document.createElement("div");
        ans.className = "fc-answer"; ans.textContent = q.gloss || "(no gloss)";
        pq.appendChild(ans);
        const row = document.createElement("div");
        row.className = "fc-rate";
        const no = document.createElement("button");
        no.className = "btn ghost"; no.textContent = "👎 Didn't know";
        const yes = document.createElement("button");
        yes.className = "btn"; yes.textContent = "👍 Knew it";
        no.addEventListener("click", () => { record(q.lemma, false); row.remove(); ans.classList.add("miss"); nextBtn(); });
        yes.addEventListener("click", () => { record(q.lemma, true); row.remove(); ans.classList.add("hit"); nextBtn(); });
        row.appendChild(no); row.appendChild(yes); pq.appendChild(row);
      });
      pq.appendChild(showBtn);
    }

    // ---- Quiz: multiple choice (chosen === -1 is "I don't know") ----
    function renderQ() {
      const q = questions[idx];
      const prompt = document.createElement("div");
      prompt.className = "pq-prompt";
      if (q.ask === "meaning") {
        prompt.innerHTML = 'What does <b lang="de" class="pq-word"></b> mean? <span class="pq-say" title="Say it">🔊</span>';
        prompt.querySelector(".pq-word").textContent = q.prompt;
        prompt.querySelector(".pq-say").addEventListener("click", () => speak(q.word));
      } else {
        prompt.innerHTML = 'Which German word means “<b class="pq-gloss"></b>”?';
        prompt.querySelector(".pq-gloss").textContent = q.prompt;
      }
      pq.appendChild(prompt);

      let answered = false;
      function resolve(chosen) {
        if (answered) return; answered = true;
        const ok = chosen === q.answer;
        const opts = pq.querySelectorAll(".quiz-opt");
        opts.forEach((o) => o.classList.add("locked"));
        if (chosen >= 0 && opts[chosen]) opts[chosen].classList.add(ok ? "correct" : "wrong");
        if (!ok && opts[q.answer]) opts[q.answer].classList.add("correct");
        record(q.lemma, ok);
        const reveal = document.createElement("div");
        reveal.className = "pq-reveal";
        reveal.innerHTML = '<span lang="de" class="pq-de"></span> — <span class="pq-en"></span>';
        reveal.querySelector(".pq-de").textContent = q.word;
        reveal.querySelector(".pq-en").textContent = q.gloss;
        pq.appendChild(reveal);
        nextBtn();
      }
      q.options.forEach((opt, i) => {
        const b = document.createElement("button");
        b.className = "quiz-opt"; b.type = "button"; b.lang = "de"; b.textContent = opt;
        b.addEventListener("click", () => resolve(i));
        pq.appendChild(b);
      });
      const idk = document.createElement("button");
      idk.className = "quiz-opt idk"; idk.type = "button"; idk.textContent = "I don't know 🤷";
      idk.addEventListener("click", () => resolve(-1));
      pq.appendChild(idk);
    }

    function finish() {
      area.hidden = true; doneEl.hidden = false;
      const pct = Math.round((100 * correctCount) / questions.length);
      const verb = mode === "flash" ? "knew" : "got";
      doneEl.innerHTML = "<h2>Done! 🎉</h2><p class='lead'>You " + verb + " <b>" +
        correctCount + "/" + questions.length + "</b> (" + pct + "%).</p>";
      const again = document.createElement("button");
      again.className = "btn big"; again.textContent = "10 more";
      again.addEventListener("click", () => start(mode));
      doneEl.appendChild(again);
      const switchBtn = document.createElement("button");
      switchBtn.className = "btn ghost"; switchBtn.textContent = "Change mode";
      switchBtn.addEventListener("click", () => { doneEl.hidden = true; area.hidden = true; modesEl.hidden = false; });
      doneEl.appendChild(switchBtn);
    }
  }

  // =======================================================================
  // Dashboard (time-window toggle)
  // =======================================================================
  function initDashboard() {
    const tabsEl = document.getElementById("window-tabs");
    if (!tabsEl) return;
    const tabs = tabsEl.querySelectorAll(".tab");
    const windows = document.querySelectorAll(".window");
    tabs.forEach((t) => t.addEventListener("click", () => {
      tabs.forEach((x) => x.classList.toggle("on", x === t));
      windows.forEach((w) => (w.hidden = w.dataset.win !== t.dataset.win));
    }));
  }

  // =======================================================================
  // Placement test (onboarding — seed a baseline of known words)
  // =======================================================================
  function initPlacement() {
    const root = document.getElementById("placement");
    if (!root) return;
    const stepLevel = document.getElementById("pl-level");
    const stepSelect = document.getElementById("pl-select");
    const stepQuiz = document.getElementById("pl-quiz");
    const doneEl = document.getElementById("pl-done");
    const wordsEl = document.getElementById("pl-words");
    const contBtn = document.getElementById("pl-continue");
    const progressEl = document.getElementById("pl-progress");
    const qEl = document.getElementById("pl-q");

    let level = "A1", words = [], below = [], selected = [], quiz = [], qi = 0, known = [], seen = [];

    function shuffle(a) { for (let i = a.length - 1; i > 0; i--) { const j = Math.floor(Math.random() * (i + 1)); [a[i], a[j]] = [a[j], a[i]]; } }
    function show(step) { [stepLevel, stepSelect, stepQuiz, doneEl].forEach((s) => (s.hidden = true)); step.hidden = false; }

    root.querySelectorAll(".level-pick").forEach((b) => b.addEventListener("click", async () => {
      level = b.dataset.level;
      b.disabled = true;
      const res = await postJSON("/api/placement/start", { level });
      words = (res && res.words) || [];
      below = (res && res.below) || [];
      renderSelect();
    }));

    function renderSelect() {
      wordsEl.innerHTML = "";
      words.forEach((w) => {
        const chip = document.createElement("button");
        chip.type = "button"; chip.className = "pl-chip"; chip.lang = "de"; chip.textContent = w.word;
        chip._w = w;
        chip.addEventListener("click", () => chip.classList.toggle("on"));
        wordsEl.appendChild(chip);
      });
      show(stepSelect);
    }

    contBtn.addEventListener("click", () => {
      selected = Array.from(wordsEl.querySelectorAll(".pl-chip.on")).map((c) => c._w);
      if (!selected.length) { submit([], []); return; }
      const glosses = words.map((w) => w.gloss).filter(Boolean);
      quiz = selected.map((w) => {
        const distract = glosses.filter((g) => g.toLowerCase() !== (w.gloss || "").toLowerCase());
        shuffle(distract);
        const opts = [w.gloss].concat(distract.slice(0, 3));
        shuffle(opts);
        return { lemma: w.lemma, word: w.word, gloss: w.gloss, options: opts, answer: opts.indexOf(w.gloss) };
      });
      qi = 0; known = []; seen = []; show(stepQuiz); renderQ();
    });

    function advance() {
      const cont = document.createElement("button");
      cont.className = "btn big";
      cont.textContent = qi + 1 < quiz.length ? "Next ›" : "Finish ›";
      cont.addEventListener("click", () => { qi++; if (qi < quiz.length) renderQ(); else submit(known, seen); });
      qEl.appendChild(cont);
    }

    function renderQ() {
      const q = quiz[qi];
      progressEl.textContent = "Word " + (qi + 1) + " of " + quiz.length;
      qEl.innerHTML = "";
      const prompt = document.createElement("div");
      prompt.className = "pq-prompt";
      prompt.innerHTML = 'What does <b lang="de"></b> mean?';
      prompt.querySelector("b").textContent = q.word;
      qEl.appendChild(prompt);

      let answered = false;
      function resolve(chosen) {
        if (answered) return; answered = true;
        const ok = chosen === q.answer;
        const opts = qEl.querySelectorAll(".quiz-opt");
        opts.forEach((o) => o.classList.add("locked"));
        if (chosen >= 0 && opts[chosen]) opts[chosen].classList.add(ok ? "correct" : "wrong");
        if (!ok && opts[q.answer]) opts[q.answer].classList.add("correct");
        (ok ? known : seen).push(q.lemma);
        advance();
      }
      q.options.forEach((opt, i) => {
        const b = document.createElement("button");
        b.className = "quiz-opt"; b.type = "button"; b.lang = "de"; b.textContent = opt;
        b.addEventListener("click", () => resolve(i));
        qEl.appendChild(b);
      });
      const idk = document.createElement("button");
      idk.className = "quiz-opt idk"; idk.type = "button"; idk.textContent = "I don't know 🤷";
      idk.addEventListener("click", () => resolve(-1));
      qEl.appendChild(idk);
    }

    async function submit(knownL, seenL) {
      await postJSON("/api/placement/submit", { level: level, known: knownL, seen: seenL, below: below });
      const total = knownL.length + below.length;
      doneEl.innerHTML = "<h2>All set! 🎉</h2><p class='lead'>Added <b>" + total +
        "</b> words you know to your account.</p>";
      const prac = document.createElement("a");
      prac.className = "btn big"; prac.href = "/practice"; prac.textContent = "Practice your words";
      doneEl.appendChild(prac);
      const home = document.createElement("a");
      home.className = "btn ghost"; home.href = "/dashboard"; home.textContent = "Go to Home";
      doneEl.appendChild(home);
      show(doneEl);
    }
  }

  // ----- dispatch -----
  // Resolve the mode here, not at load time: the per-page `window.READER`
  // inline script runs AFTER this file's <script> tag, so reading it at IIFE
  // top would always see undefined.
  document.addEventListener("DOMContentLoaded", () => {
    const mode = (window.READER && window.READER.mode) || "";
    if (mode === "new") initNew();
    else if (mode === "story") initStory();
    else if (mode === "chapter") initChapter();
    else if (mode === "practice") initPractice();
    else if (mode === "dashboard") initDashboard();
    else if (mode === "placement") initPlacement();
    initLibrary();
  });
})();

#!/usr/bin/env python3
"""Write the Japanese AI dictionary (`ja.csv`) for every headword of every dictionary, with OpenCode's free models.

How it works (AGENTS.md, "translation reference, ai dictionaries", has the rules the rows must follow):

1. `--build` (done automatically on the first run) makes the work list: every simplified headword of the combined
   dictionaries (`main_readings.sqlite`, the same list the site uses, Wikipedia titles excluded), most frequent first.
2. Each run takes the next batch of words, gathers what every non-AI dictionary says about them, and asks the model
   to DRAFT the rows. A Python checker tests every rule a program can test; a failing draft goes back to the model
   once with the list of faults.
3. The SAME model then REVIEWS its own draft against the same sources and rules and returns the final rows, which
   are checked again. Only checked rows are kept.
4. When the free quota runs out (OpenCode answers "Free usage limit reached", with the time it resets) the run
   stores that time and stops; the hourly timer starts it again once that time has passed.

The model is called through `opencode run` (free models only work from OpenCode itself, a plain API call is
refused). It runs with OpenCode's normal agent, but from an empty folder, with a config whose only rule is "ask"
for every tool: a non-interactive run cannot ask, so every tool call is refused and the model only reads the
prompt. (Denying the tools instead removes them from the request, and the free service then refuses it.)

Every model in MODELS makes its own complete dictionary, one after the other in each run (each until its own
quota is gone). Files per model, in `data/ai-dictionaries/ja/<model name>/`: `work.sqlite` (the queue, every row,
every model answer's token count) and `ja.csv` (exported after every run, frequency order); logs in `archives/logs/`.

    python3 scripts/ai-dictionaries/translate_ja.py               # work until the quota runs out
    python3 scripts/ai-dictionaries/translate_ja.py --status      # progress, tokens, quota state
    python3 scripts/ai-dictionaries/translate_ja.py --batches 1   # one batch (testing)
    python3 scripts/ai-dictionaries/translate_ja.py --export      # rewrite ja.csv only
    python3 scripts/ai-dictionaries/translate_ja.py --redo 得 行  # put words back in the queue
"""

from __future__ import annotations

import argparse
import difflib
import unicodedata
import shutil
import fcntl
import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "lib"))
from runlog import Log  # noqa: E402

DICTS = ROOT / "data" / "dictionary-databases"
GENERATED = ROOT / "data" / "generated-indexes-optimizations"
JA_DIR = ROOT / "data" / "ai-dictionaries" / "ja"
STOP_FILE = JA_DIR / "STOP"  # `touch` it to end a run after the current batch
ONLY_WORDS: list[str] = []  # --words: a benchmark works only on these (in this order), in --bench-dir

# Every free model makes its OWN complete dictionary (maintainer's request 2026-11-25: try every free model after
# each reset, DeepSeek first, then beam, then the rest). Each model drafts AND reviews its own rows and has its own
# folder, queue and ja.csv. The free quota is counted per model, so a run works with one model until its quota is
# gone, then with the next. The list is read from `opencode models` at every run (every name ending in "-free"),
# so new free models join by themselves; FIRST_MODELS only sets the order.
FIRST_MODELS = ["opencode-go/beam-free"]
# On the maintainer's OpenCode Go plan and not free (2026-11-26: "use OpenCode Go's DeepSeek 4.1, not the personal
# one", "10 minutes only"): NEVER in the automatic list; run only when named, e.g.
# `--models opencode-go/deepseek-v4.1-flash --minutes 10`. (Until 2026-11-27 the hourly run took it first, without
# a time limit, and ran it for 12 hours.)
GO_MODELS = {"opencode-go/deepseek-v4.1-flash"}
# Never run: replaced by the Go plan's copy of the same model (maintainer, 2026-11-26).
SKIP_MODELS = {"opencode/deepseek-v4.1-flash-free", "opencode/beam-free"}
# Models that continue another model's dictionary (same model, other provider): {model: folder}.
# Since 2026-12-01 there is ONE dictionary, directly in data/ai-dictionaries/ja/ (ja.csv + work.sqlite; the per-model
# folders were merged and deleted, maintainer's request). GLM, Codex and Claude all work on it; every word records
# the model that wrote it (words.model, the 7th column of ja.csv). Any other model gets a folder of its own again.
SAME_DICTIONARY = {"opencode-go/glm-5.3-flash": ".", "codex/gpt-6-luna": ".", "claude/haiku": "."}
# Models run in "subagent mode" (maintainer, 2026-11-26: beam should use subagents as much as possible): one
# `opencode run` whose main agent starts SUBAGENT_GROUPS subagents in parallel, each doing one normal batch.
SUBAGENT_MODELS = {"opencode-go/beam-free"}  # DeepSeek runs with one agent (maintainer, 2026-11-26)
SUBAGENT_GROUPS = 8  # measured 2026-11-27: 4 groups 4.6 words/min, 8 groups 5.6-8 words/min
MODELS = FIRST_MODELS
MODEL = MODELS[0]
OUT_DIR = JA_DIR / "deepseek-v4.1-flash-free"
WORK_DB = OUT_DIR / "work.sqlite"
CSV_PATH = OUT_DIR / "ja.csv"


def model_slug(model: str) -> str:
    """Folder name of a model: "beam-free" for opencode/beam-free, "opencode-go--beam-free" for other providers
    (the same model name exists under several providers, e.g. beam-free and hy4-flash-free)."""
    if model in SAME_DICTIONARY:
        return SAME_DICTIONARY[model]
    provider, name = model.split("/", 1)
    return name if provider == "opencode" else f"{provider}--{name}"


def use_model(model: str) -> None:
    """Point every per-model path at `model` (data/ai-dictionaries/ja/<model name>/)."""
    global MODEL, OUT_DIR, WORK_DB, CSV_PATH
    MODEL = model
    OUT_DIR = JA_DIR / model_slug(model)
    WORK_DB = OUT_DIR / "work.sqlite"
    CSV_PATH = OUT_DIR / "ja.csv"
FIX_TIMEOUT = 600  # seconds for a fix call
CALL_TIMEOUT = 900  # seconds for one opencode call; a hung call is killed and retried
MAX_ATTEMPTS = 3  # a word whose batch failed this many times is set aside as "failed"
BATCH_WORDS = 12  # at most this many words per call ...
BATCH_CHARS = 9000  # ... and at most about this much source text
NO_REVIEW = False  # benchmark knob: keep the checked draft as the answer, without the review call

# --zen: send the prompts straight to the endpoint OpenCode itself uses (same Go-plan billing, no system prompt,
# many requests in flight). Measured 2026-11-28: glm-5.3-flash with reasoning_effort=low, 8 x 40 words,
# 663 words/min at $0.051 of the plan per 1000 words (the CLI path: 12.9 words/min, $0.52).
ZEN = False
ZEN_PARALLEL = 8  # requests in flight; each one carries BATCH_WORDS words
ZEN_EXTRA: dict = {}  # extra request fields, e.g. {"reasoning_effort": "low"}
ZEN_MAX_TOKENS = 16000
ZEN_URL = "https://opencode.ai/zen/v1/chat/completions"
ZEN_UA = "opencode/2.3.0 (linux x64) node/v24.22.3"
_ZEN_TOKEN = ""

# --codex: the Codex CLI, already signed in to the maintainer's ChatGPT account. Only gpt-6-luna is
# supported with that account (gpt-5.3-codex* is refused). Same queue as --zen, different billing.
CODEX = False
CODEX_EFFORT = "low"

# --claude: spend the maintainer's Claude Pro weekly quota on the same queue, with Haiku and low effort.
CLAUDE = False

# OpenCode is run from these folders (outside the git checkout, so no project AGENTS.md is sent to the model).
CACHE = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "yabai-ai-dict"
OC_CONFIG_DIR = CACHE / "opencode-config"
OC_CWD = CACHE / "empty-folder"
# OpenCode's own data folder stays the maintainer's (~/.local/share/opencode): the free quota is counted per data
# folder, and a separate one (used until 2026-11-26) quietly got a second quota. Sessions are stored archived.
OC_SUB_CONFIG_DIR = CACHE / "opencode-config-subagents"
# Subagent mode: subagents may read and write files, but only inside the empty folder (outside it OpenCode asks
# "external_directory", which a non-interactive run refuses); every other tool is still refused.
OC_SUB_CONFIG = {
    "$schema": "https://opencode.ai/config.json",
    "autoupdate": False,
    "permissions": [
        {"action": "*", "resource": "*", "effect": "ask"},
        {"action": "subagent", "resource": "*", "effect": "allow"},
        {"action": "read", "resource": "*", "effect": "allow"},
        {"action": "write", "resource": "*", "effect": "allow"},
        {"action": "edit", "resource": "*", "effect": "allow"},
    ],
}
OC_CONFIG = {
    "$schema": "https://opencode.ai/config.json",
    "autoupdate": False,
    # "ask" keeps the tools in the request (the free service wants OpenCode's normal request) but a
    # non-interactive run refuses every ask, so the model cannot run, read or write anything.
    "permissions": [{"action": "*", "resource": "*", "effect": "ask"}],
}

CJK = re.compile(r"^[〇㐀-䶿一-鿿豈-﫿\U00020000-\U0003134f]+$")
TONE_MARKS = "āáǎàēéěèīíǐìōóǒòūúǔùǖǘǚǜńňǹḿ"
NEUTRAL_COMPLEMENTS = {"起来", "出来", "下来", "上来", "过来", "回来", "进来", "开来", "下去", "上去", "出去", "过去",
                       "回去", "进去", "起去"}  # directional complements, whose toneless reading is real
PINYIN = re.compile(rf"^[a-züê{TONE_MARKS}']+$")
LATIN_OR_HANGUL = re.compile(r"[A-Za-z가-힯ᄀ-ᇿ]")


# ---------------------------------------------------------------- work list


def ro(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


def open_work() -> sqlite3.Connection:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(WORK_DB, timeout=60)
    db.executescript(
        """
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS words (
            simplified   TEXT PRIMARY KEY,
            traditionals TEXT NOT NULL,          -- JSON list of the traditional spellings
            main_reading TEXT NOT NULL,          -- the site's main reading (must get a row)
            rank         INTEGER NOT NULL,       -- work order: corpus frequency rank, unranked words after
            status       TEXT NOT NULL DEFAULT 'pending',  -- pending | done | nosource | failed
            attempts     INTEGER NOT NULL DEFAULT 0,
            draft        TEXT,                   -- the checked draft rows (before the review)
            rows         TEXT,                   -- the final rows, one CSV line each
            review_note  TEXT,                   -- what the review changed, in the model's words
            last_error   TEXT,
            updated      TEXT
        );
        CREATE INDEX IF NOT EXISTS words_queue ON words(status, rank);
        CREATE TABLE IF NOT EXISTS calls (
            id INTEGER PRIMARY KEY, at TEXT, kind TEXT, words INTEGER, ok INTEGER,
            input INTEGER, output INTEGER, reasoning INTEGER, cache_read INTEGER, seconds REAL, error TEXT
        );
        CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
        -- Every fault the checker found (hard and SOFT), to see which rules the model breaks most.
        CREATE TABLE IF NOT EXISTS faults (at TEXT, kind TEXT, word TEXT, fault TEXT);
        """
    )
    try:
        db.execute("ALTER TABLE words ADD COLUMN model TEXT")  # the model that wrote the word (2026-12-01)
    except sqlite3.OperationalError:
        pass  # already there
    return db


def build_worklist(db: sqlite3.Connection, log: Log) -> None:
    """Fill `words` from the combined headword list; words already in the table keep their state."""
    pairs = ro(GENERATED / "main_readings.sqlite")
    trads: dict[str, list[str]] = {}
    for trad, simp in pairs.execute("SELECT traditional, simplified FROM pairs ORDER BY simplified, traditional"):
        # Skip spellings with CJK compatibility ideographs (神 U+FA19 looks exactly like 神 and NFKC folds it):
        # the model cannot tell the two apart, so the second one was never answered.
        if CJK.match(simp) and CJK.match(trad) and unicodedata.normalize("NFKC", simp) == simp:
            trads.setdefault(simp, []).append(trad)
    main = dict(pairs.execute("SELECT simplified, reading FROM simplified"))
    freq = ro(GENERATED / "headwords.sqlite")
    rank = dict(freq.execute("SELECT word, freq_rank FROM headwords WHERE freq_rank IS NOT NULL"))
    # A word only Baidu (or another simplified-only source) lists has itself as its "traditional" spelling;
    # give it the OpenCC traditional form instead, so column 1 can show it.
    from opencc import OpenCC  # noqa: PLC0415 (only importable inside the project environment)

    s2t = OpenCC("s2t").convert
    for simp, ts in trads.items():
        if ts == [simp] and s2t(simp) != simp and CJK.match(s2t(simp)):
            trads[simp] = [s2t(simp)]
    rows = []
    for simp, ts in trads.items():
        if ONLY_WORDS and simp not in ONLY_WORDS:
            continue
        r = ONLY_WORDS.index(simp) if ONLY_WORDS else min([rank[w] for w in [simp, *ts] if w in rank] or [10_000_000 + len(simp)])
        rows.append((simp, json.dumps(ts, ensure_ascii=False), main.get(simp, ""), r))
    db.executemany("INSERT OR IGNORE INTO words (simplified, traditionals, main_reading, rank) VALUES (?,?,?,?)", rows)
    db.executemany("UPDATE words SET traditionals=?, main_reading=?, rank=? WHERE simplified=? AND status='pending'",
                   [(t, m, r, simp) for simp, t, m, r in rows])
    db.execute("INSERT OR REPLACE INTO meta VALUES ('built', ?)", (now(),))
    db.commit()
    log.ok(f"work list: {len(rows):,} headwords ({sum(1 for r in rows if r[3] < 10_000_000):,} with a frequency rank)")


# ---------------------------------------------------------------- sources


def clip(text: str, n: int) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[: n - 1] + "…"


def flat(reading: str) -> str:
    """Reading as one lower-case string: 'Zhōng guó' -> 'zhōngguó' (the form the rows use)."""
    return re.sub(r"[\s'’·\-]", "", reading.lower())


class Sources:
    """Read-only access to every non-AI dictionary (Wikipedia titles left out: they are names, not definitions)."""

    def __init__(self) -> None:
        self.cedict = ro(DICTS / "cedict.sqlite")
        self.wikt = ro(DICTS / "wiktionary.sqlite")
        self.zhw = ro(DICTS / "zhwiktionary.sqlite")
        self.jaw = ro(DICTS / "jpwiktionary.sqlite")
        self.uni = ro(DICTS / "unihan.sqlite")
        self.moe = ro(DICTS / "moe-taiwan" / "moe.sqlite")
        self.baidu = ro(DICTS / "baidu" / "baidu_clean.sqlite")

    def gather(self, simp: str, trads: list[str]) -> dict:
        """Everything the dictionaries say about one headword, plus the readings they allow and the
        Japanese Wiktionary senses the rows must not copy."""
        forms = list(dict.fromkeys([simp, *trads]))
        marks = ",".join("?" * len(forms))
        lines: list[str] = []
        readings: set[str] = set()
        ja_senses: list[str] = []

        for t, s, p, e in self.cedict.execute(
            f"SELECT traditional, simplified, pinyin, english FROM entries WHERE simplified IN ({marks}) "
            f"OR traditional IN ({marks})", forms + forms):
            readings.add(flat(p))
            lines.append(f"CC-CEDICT {s}[{t}] {p}: {clip(e, 400)}")
        for (p,) in self.wikt.execute(
            f"SELECT DISTINCT pinyin FROM readings WHERE word IN ({marks}) AND kind = 'mandarin'", forms):
            readings.add(flat(p))
        glosses = [g for (g,) in self.wikt.execute(
            f"SELECT gloss FROM wiktionary WHERE word IN ({marks}) AND gloss IS NOT NULL LIMIT 25", forms)]
        if glosses:
            lines.append("English Wiktionary: " + " | ".join(clip(g, 160) for g in glosses))
        for w, p in self.zhw.execute(f"SELECT word, pinyin FROM headwords WHERE word IN ({marks})", forms):
            if p:
                readings.add(flat(p))
        zs = [t for (t,) in self.zhw.execute(
            f"SELECT text FROM senses WHERE word IN ({marks}) ORDER BY word, position LIMIT 15", forms)]
        if zs:
            lines.append("Chinese Wiktionary: " + " | ".join(clip(t, 120) for t in zs))
        for t, r in self.jaw.execute(
            f"SELECT text, reading FROM senses WHERE word IN ({marks}) ORDER BY word, position", forms):
            if r:
                readings.add(flat(r))
            ja_senses.append(t)
        if ja_senses:
            lines.append("Japanese Wiktionary (meaning check only, NEVER reuse its wording): "
                         + " | ".join(clip(t, 120) for t in ja_senses[:15]))
        for w, m, d in self.uni.execute(f"SELECT word, mandarin, definition FROM chars WHERE word IN ({marks})", forms):
            for p in (m or "").split():
                readings.add(flat(p))
            if d:
                lines.append(f"Unihan {w} {m or ''}: {clip(d, 200)}")
        for table, senses, label, n in (("moe", "senses", "MOE concise (Taiwan)", 10),
                                        ("rev_moe", "rev_senses", "MOE revised (Taiwan)", 12)):
            ms = [t for (t,) in self.moe.execute(
                f"SELECT text FROM {senses} WHERE word IN ({marks}) ORDER BY word, position LIMIT {n}", forms)]
            if ms:
                # Quotations ("如：「...」", "《書》：「...」") are cut: only the definition is needed.
                lines.append(f"{label}: " + " | ".join(clip(re.split(r"如：|《", t)[0], 90) for t in ms))
        bs = list(self.baidu.execute(
            f"SELECT pinyin, text FROM senses_text WHERE word IN ({marks}) ORDER BY word, position LIMIT 20", forms))
        for (p,) in self.baidu.execute(f"SELECT DISTINCT pinyin FROM readings WHERE word IN ({marks})", forms):
            if p:
                readings.add(flat(p))
        if bs:
            lines.append("Baidu: " + " | ".join(f"[{p}] {clip(t, 110)}" for p, t in bs))
        readings.discard("")
        return {"lines": lines, "readings": readings, "ja": ja_senses}


# ---------------------------------------------------------------- prompts

RULES = """You write rows of a Chinese-Japanese learner's dictionary. Use NO tools: everything you need is in this
message, and every tool call is refused.

For each headword below, read what the dictionaries say and write one row per sense, in your own words, in Japanese.

Row format, exactly six fields separated by "; " (semicolon + space), nothing else on the line:
  1. headword: simplified, space, the traditional spelling of THIS sense in brackets: `细 [細]`, `人 [人]`,
     `干 [乾]` (dry) / `干 [幹]` (to do). Only spellings listed for the headword.
  2. alternate forms (variant spellings, same format `简 [繁]`, comma-separated), usually empty
  3. reading: Hanyu Pinyin with tone marks, lower case, no spaces: `qǐyè`, `dōngxi`, `nǚ'ér`. No tone numbers.
     A capitalised reading in a source is a name reading: write it in lower case.
  4. leave EMPTY (the program fills in the other readings)
  5. definition: natural Japanese dictionary style, one short sentence (two at most), ending with "。".
     Japanese only: no Latin letters, no pinyin, no Korean; Chinese words only when needed (a quoted pattern
     like 「～得～」 is fine). Say what the word does when it is a particle or bound form
     ("動作が結果に達したことを表す。"), never an empty placeholder like "（結果補語）～。".
     Use "、" "。" "～" (full-width); tags like （文語） only for register.
  6. synonyms: 0 to 3 real Japanese synonyms or near-synonyms separated by "、"; never the definition again,
     no grammar labels, affixes or digits. If there is no true synonym, give a close word different from the
     definition, or leave the field empty. Do not pad.

Rules:
- Every sense must be backed by at least one dictionary below. Never invent a sense, and never borrow one from a
  similar-looking character (你 does not mean "other"; 月 does not mean 月曜).
- Keep the common senses (the ones CC-CEDICT, Baidu and the Wiktionaries agree on); do not drop a common sense to
  make room for a rare one. You may leave out rare, archaic, dialect-only or name-only senses.
- Give each row the reading that belongs to its sense. Every reading you use must be one the dictionaries list.
  Ignore Taiwan-only readings and never write rows marked (Taiwan); MOE is listed only to check meanings.
- Do not copy Japanese Wiktionary: use it to check the meaning and the right Japanese word, then write your own
  definition, worded differently where you can. Accuracy comes first: when the accurate wording is close to
  Japanese Wiktionary (common in very common words like 的), keep the accurate wording rather than a worse one.
  But never IDENTICAL to a Japanese Wiktionary definition (a one-word gloss like "彼女" may coincide).
- Avoid near-miss words (末っ子 "youngest child" is wrong for 小 "young").
- Only real Japanese words: never a Chinese word just written in Japanese kanji (発泄 for 发泄, 看管 for 看管 are
  not Japanese; write 発散する、見張る). If unsure whether a kanji compound is Japanese, use a plainer word.
- Translate from the Chinese and English sources, not word for word; Japanese only.
- Cover EVERY headword below, each under its own `=== headword` line (use the simplified form exactly as given).
"""

FORMAT = """Answer with nothing but the blocks, in this exact shape (no code fences, no comments):

=== 得
得 [得]; ; dé; ; 手に入れる。獲得する。; 得る、獲得
得 [得]; ; děi; ; ～しなければならない。; 要る
=== 你
你 [你]; ; nǐ; ; 話し相手を指す二人称の代名詞。あなた。; あなた、君
"""


def word_block(w: dict) -> str:
    head = f"### {w['simplified']} (traditional spellings: {', '.join(w['traditionals'])}; main reading: " \
           f"{w['main_reading'] or '?'})"
    # One item per line: OpenCode's read tool (subagent mode) cuts lines longer than 2,000 characters.
    return head + "\n" + "\n".join(line.replace(" | ", "\n  | ") for line in w["src"]["lines"])


def draft_prompt(words: list[dict]) -> str:
    return RULES + "\nHEADWORDS AND SOURCES\n\n" + "\n\n".join(word_block(w) for w in words) + "\n\n" + FORMAT


def blank_col4(row: str) -> str:
    f = row.split("; ")
    return "; ".join(f[:3] + [""] + f[4:]) if len(f) == 6 else row


def review_prompt(words: list[dict]) -> str:
    # Column 4 is shown empty: the program fills it in, the model never writes it.
    drafts = "\n".join(f"=== {w['simplified']}\n" + "\n".join(blank_col4(r) for r in w["rows"]) for w in words)
    hints = "\n".join(f"{w['simplified']}: " + "; ".join(w["hints"]) for w in words if w.get("hints"))
    if hints:
        drafts += ("\n\nCHECKER NOTES (suggestions only): these definitions are close to Japanese Wiktionary. Reword them "
                   "if you can do it WITHOUT losing accuracy; if the accurate wording is simply the usual one, keep it.\n"
                   + hints)
    return (RULES + "\nHEADWORDS AND SOURCES\n\n" + "\n\n".join(word_block(w) for w in words)
            + "\n\nDRAFT ROWS (written earlier by you)\n\n" + drafts + "\n\n"
            + "REVIEW the draft as a strict editor. Check every row and every column against every rule and the "
              "sources: is each sense really in a source, is a common sense missing, is the reading right for that "
              "sense, is the Japanese natural and accurate, is any wording copied from Japanese Wiktionary, are the "
              "synonyms real and different from the definition? Fix every fault (rewrite, add or remove rows).\n"
            + "Answer with the FINAL rows for every headword in the same block shape, and after each block one "
              "line `CHANGES: ...` saying briefly what you changed (or `CHANGES: none`).\n\n" + FORMAT)


def repair_prompt(words: list[dict], text: str, faults: dict[str, list[str]], review: bool) -> str:
    base = review_prompt(words) if review else draft_prompt(words)
    listing = "\n".join(f"{w}: " + "; ".join(
        x.replace(SOFT, "(suggestion only: reword if accuracy stays the same, otherwise keep) ") for x in f)
        for w, f in faults.items())
    return (base + "\n\nYour previous answer was:\n\n" + text.strip()
            + "\n\nA checker found these faults:\n" + listing
            + "\n\nAnswer again with the complete corrected blocks for EVERY headword (same shape).")


# ---------------------------------------------------------------- checking


def parse_blocks(text: str) -> tuple[dict[str, list[str]], dict[str, str]]:
    """{word: [row lines]} and {word: CHANGES note} from a model answer."""
    blocks: dict[str, list[str]] = {}
    notes: dict[str, str] = {}
    current = None
    for line in text.splitlines():
        line = line.strip().strip("`")
        if not line:
            continue
        m = re.match(r"^===\s*(\S+)", line)
        if m:
            current = m.group(1)
            blocks.setdefault(current, [])
        elif line.upper().startswith("CHANGES:") and current:
            notes[current] = line.split(":", 1)[1].strip()
        elif current and ";" in line:
            blocks[current].append(line)
    return blocks, notes


def norm_text(s: str) -> str:
    return re.sub(r"[\s。、，,.!！?？（）()「」『』～~・:：;；]", "", s)


_TONE_SETS = {"a": "āáǎà", "e": "ēéěè", "i": "īíǐì", "o": "ōóǒò", "u": "ūúǔù", "ü": "ǖǘǚǜ"}
# The model sometimes copies a source's odd glyphs: script g (U+0261), breve instead of caron (ă), or the
# source's tone numbers. Normalising them here recovers words that would otherwise fail three times.
_READING_MAP = str.maketrans({"ɡ": "g", "ă": "ǎ", "ĕ": "ě", "ĭ": "ǐ", "ŏ": "ǒ", "ŭ": "ǔ",
                              "Ă": "Ǎ", "Ĕ": "Ě", "Ĭ": "Ǐ", "Ŏ": "Ǒ", "Ŭ": "Ǔ", "v": "ü", "V": "Ü",
                              "ɑ": "a", "Ǝ": "e", "ɔ": "o"})


def _mark_tone(syl: str, tone: int) -> str:
    """pinyin syllable + tone number -> tone marks (shi4 -> shì); tone 5 (neutral) drops the digit."""
    if tone == 5 or not syl:
        return syl
    at = next((i for i, c in enumerate(syl) if c in "ae"), -1)
    if at < 0 and "ou" in syl:
        at = syl.index("o")
    if at < 0:
        at = max((i for i, c in enumerate(syl) if c in "iuü"), default=-1)
    if at < 0:
        return syl
    base = syl[at]
    marked = _TONE_SETS[base][tone - 1]
    return syl[:at] + marked + syl[at + 1:]


def canon_reading(r: str) -> str:
    """One canonical spelling: no spaces, script letters fixed, tone numbers turned into marks, first
    alternative when a source lists two with '/', combining marks removed."""
    r = unicodedata.normalize("NFC", r).translate(_READING_MAP)
    r = re.sub(r"[\u0300-\u036f]", "", r)
    r = r.replace("u:", "ü").replace("’", "'").replace("‘", "'").split("/")[0]
    r = re.sub(r"\s+", "", r)
    r = re.sub(rf"[^a-züê{TONE_MARKS}']+", "", r)  # a reading may carry a stray CJK char ("𤑺lǐ")
    return re.sub(r"([a-zü]+)([1-5])", lambda m: _mark_tone(m.group(1), int(m.group(2))), r)


SOFT = "SOFT: "  # marks a checker note that is only a suggestion


def check_word(w: dict, lines: list[str]) -> tuple[list[str], list[str]]:
    """Check one headword's rows; return (clean rows with column 4 filled in, faults)."""
    faults: list[str] = []
    simp, trads = w["simplified"], set(w["traditionals"]) | {w["simplified"]}
    allowed = w["src"]["readings"]
    ja = [norm_text(s) for s in w["src"]["ja"]]
    rows = []
    for line in lines:
        f = [x.strip() for x in line.split(";")]
        if len(f) != 6:
            faults.append(f"row must have exactly 6 fields, got {len(f)}: {line}")
            continue
        m = re.match(r"^(\S+) \[(\S+)\]$", f[0])
        if not m or m.group(1) != simp or m.group(2) not in trads:
            faults.append(f"field 1 must be `{simp} [traditional]` with one of {sorted(trads)}: {f[0]!r}")
            continue
        for alt in filter(None, (a.strip() for a in f[1].split(","))):
            if not re.match(r"^\S+ \[\S+\]$", alt) or not CJK.match(alt.replace(" [", "").rstrip("]")):
                faults.append(f"alternate form must look like `简 [繁]`: {alt!r}")
        # Spaces are removed by the program ("shí dài" -> "shídài"): beam copies the sources' spaced pinyin, and
        # this alone was 501 of the first day's draft faults (each one a whole fix call).
        r = canon_reading(f[2])
        letters = {canon_reading(a) for a in allowed}
        if not PINYIN.match(r) or r != r.lower():
            faults.append(f"reading must be lower-case tone-marked pinyin without spaces: {r!r}")
        elif allowed and r.replace("'", "") not in {a.replace("'", "") for a in letters}:
            faults.append(f"reading {r!r} is not one the dictionaries list ({', '.join(sorted(allowed)[:12])})")
        elif not any(c in TONE_MARKS for c in r) and (
                r not in letters or (len(simp) > 1 and simp not in NEUTRAL_COMPLEMENTS
                                     and any(any(c in TONE_MARKS for c in a) for a in allowed))):
            # (when no source gives this word any toned reading, the toneless one is all there is: allowed)
            # A wholly toneless reading is right only for a one-character neutral-tone word (的 de, 头 tou, 儿 r)
            # or a directional complement (起来 qilai); for other words it was a toneless spelling copied from a
            # source ("zheli" for 这里, "shaguo"; found 2026-12-01).
            faults.append(f"reading {r!r} has no tone mark; give the word's toned reading")
        d, syn = f[4], f[5]
        # A register tag after the last 。 ("確かに。（書面語）") moves to the front ("（書面語）確かに。"):
        # same content, and it saves a fix call.
        m_tag = re.match(r"^(.*。)\s*(（[^（）]{1,8}）)$", d)
        if m_tag:
            d = m_tag.group(2) + m_tag.group(1)
        if not d.endswith("。"):
            faults.append(f"definition must end with 。: {d!r}")
        if LATIN_OR_HANGUL.search(d) or LATIN_OR_HANGUL.search(syn) or re.search(r"[0-9０-９]", syn):
            faults.append(f"no Latin letters, Hangul or digits in definition/synonyms: {d!r} / {syn!r}")
        # A Taiwan-only row ("（台湾）", "台湾で用いる"), not a definition that merely names Taiwan (台湾, 台北).
        # Also "主に台湾・香港で用いる", "台湾方言で…", "台湾語の…" (38 rows slipped through until 2026-12-01).
        if ("Taiwan" in line or re.search(r"[（(](台湾|臺灣)[^）)]*[)）]|(台湾|臺灣)(・香港|や香港)?(で|の方言|方言)"
                                          r"|主に(台湾|臺灣|香港)|台湾語の", d)) \
                and not re.search(r"[台臺]", simp):
            faults.append(f"no Taiwan/Hong Kong-only rows: drop this sense if the word has others; if it is the word's "
                          f"only meaning, keep the meaning but do not name the region: {d!r}")
        core = re.sub(r"（[^）]*）", "", d)
        if len(norm_text(core)) < 2:
            faults.append(f"definition is an empty placeholder: {d!r}")
        if d.count("。") > 2 or len(d) > 140:
            faults.append(f"definition too long (one short sentence, two at most): {d!r}")
        nd = norm_text(d)
        for s in ja:
            if len(nd) > 6 and nd == s:
                # Identical is never allowed (maintainer, 2026-11-25); a short gloss (6 characters or less,
                # "彼女") may coincide because there is only one way to say it.
                faults.append(f"definition is identical to Japanese Wiktionary; write it in your own words: {d!r}")
                break
            if len(nd) > 6 and ((len(s) >= 12 and s in nd) or any(
                    nd[i:i + 12] in s for i in range(0, max(0, len(nd) - 11)))):
                # Close (a shared 12-character run) is only a suggestion (maintainer, 2026-11-25: different wording
                # where possible, but never at the cost of accuracy; very common words may be close).
                faults.append(f"{SOFT}definition is close to Japanese Wiktionary wording: {d!r}")
                break
        syns = [x.strip() for x in re.split(r"[、,，]", syn) if x.strip()]
        # A synonym the definition already contains is dropped, not a fault ("道徳。人として…" + 道徳).
        syns = [x for x in syns if re.sub(r"[\s～]", "", x) not in re.sub(r"[\s。、，,（）()「」～]", "", d)]
        if len(syns) > 3:
            faults.append(f"at most 3 synonyms: {syn!r}")
        if any(norm_text(x) == nd or norm_text(x) == norm_text(core) for x in syns):
            faults.append(f"a synonym repeats the definition: {syn!r}")
        rows.append([f[0], ", ".join(a.strip() for a in f[1].split(",") if a.strip()), r, "", d, "、".join(syns)])
    if not rows and not faults:
        faults.append("no rows")
    seen, unique = set(), []
    for row in rows:
        key = (row[0], row[2], norm_text(row[4]))
        if key in seen:
            continue  # the same row twice is harmless: drop it instead of failing the word
        seen.add(key)
        unique.append(row)
    rows = unique
    # The same sense written twice in other words ("動詞の後に置かれ、上への動きを表す。" and "…上方向への動きを
    # 表す。"): 1,291 headwords had such pairs on 2026-12-01. Same headword and reading, 75% alike.
    for i, a in enumerate(rows):
        for b in rows[i + 1:]:
            if a[0] == b[0] and a[2] == b[2] and difflib.SequenceMatcher(
                    None, norm_text(a[4]), norm_text(b[4])).ratio() >= 0.75:
                faults.append(f"two rows give the same sense; merge them into one: {a[4]!r} / {b[4]!r}")
                break
    main = canon_reading(w["main_reading"])
    allowed_c = {canon_reading(a).replace("'", "") for a in allowed}
    if rows and main and main.replace("'", "") in allowed_c \
            and not any(row[2].replace("'", "") == main.replace("'", "") for row in rows):
        faults.append(f"the main reading {main} has no row (keep its common senses)")
    # Column 4: the other readings this headword spelling has rows for (rules 3 and 4, filled in by the program).
    by_head: dict[str, list[str]] = {}
    for row in rows:
        by_head.setdefault(row[0], [])
        if row[2] not in by_head[row[0]]:
            by_head[row[0]].append(row[2])
    for row in rows:
        row[3] = ", ".join(x for x in by_head[row[0]] if x != row[2])
    return ["; ".join(row) for row in rows], faults


def check_answer(words: list[dict], text: str) -> tuple[dict[str, list[str]], dict[str, list[str]], dict[str, str]]:
    blocks, notes = parse_blocks(text)
    good, faults = {}, {}
    for w in words:
        if w["simplified"] not in blocks:
            faults[w["simplified"]] = [f"missing block `=== {w['simplified']}`"]
            continue
        rows, f = check_word(w, blocks[w["simplified"]])
        hard = [x for x in f if not x.startswith(SOFT)]
        w["hints"] = [x[len(SOFT):] for x in f if x.startswith(SOFT)]
        if hard:
            faults[w["simplified"]] = hard[:8] + [x for x in f if x.startswith(SOFT)][:3]
        else:
            good[w["simplified"]] = rows
    return good, faults, notes


# ---------------------------------------------------------------- the model


class ModelUnavailable(Exception):
    """OpenCode lists the model but will not serve it ("Model unavailable"); try it again in a few hours."""


def free_models() -> list[str]:
    """Every free model OpenCode offers now, FIRST_MODELS first; FIRST_MODELS if the list cannot be read."""
    try:
        out = subprocess.run(["opencode", "models"], capture_output=True, text=True, timeout=120,
                             env=dict(os.environ, OPENCODE_DISABLE_AUTOUPDATE="1")).stdout
    except (OSError, subprocess.TimeoutExpired):
        return FIRST_MODELS
    listed = {m.strip() for m in out.splitlines()}
    found = [m for m in listed if re.match(r"^[\w.-]+/[\w.-]+-free$", m)]
    found = [m for m in found if m not in SKIP_MODELS]
    return list(dict.fromkeys([m for m in FIRST_MODELS if m in found] + sorted(found))) or FIRST_MODELS


class QuotaReached(Exception):
    def __init__(self, retry_ms: int) -> None:
        super().__init__(f"free quota reached, resets in {retry_ms / 3_600_000:.1f} h")
        self.retry_ms = retry_ms


def setup_opencode() -> None:
    OC_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    OC_CWD.mkdir(parents=True, exist_ok=True)
    (OC_CONFIG_DIR / "opencode.json").write_text(json.dumps(OC_CONFIG, indent=2))
    OC_SUB_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    (OC_SUB_CONFIG_DIR / "opencode.json").write_text(json.dumps(OC_SUB_CONFIG, indent=2))


def ask_model(db: sqlite3.Connection, kind: str, prompt: str, n_words: int, log: Log) -> str:
    """One `opencode run`; returns the answer text. Raises QuotaReached or RuntimeError."""
    # The prompt goes in a file next to the empty folder (an argument this long can exceed the system limit).
    prompt_file = CACHE / f"prompt-{model_slug(MODEL)}.txt"
    prompt_file.write_text(prompt)
    return run_opencode(db, kind, ["-f", str(prompt_file),
                                   "The attached file is the whole task. Do exactly what it says; answer with the "
                                   "blocks only."], OC_CONFIG_DIR, n_words, log)


def ask_parallel(db: sqlite3.Connection, kind: str, prompts: list[str], n_words: int, log: Log) -> list[str]:
    """Subagent mode: one `opencode run` whose main agent hands every prompt to its own subagent, in parallel.
    The prompts are files in jobs/ inside the empty folder; each subagent writes its answer to jobs/out/.
    Returns one answer per prompt ("" when a subagent wrote nothing). Raises QuotaReached or RuntimeError."""
    jobs = OC_CWD / "jobs" / model_slug(MODEL)  # per model, so two models can run at the same time
    shutil.rmtree(jobs, ignore_errors=True)
    (jobs / "out").mkdir(parents=True)
    names = [f"g{i + 1}.txt" for i in range(len(prompts))]
    for name, prompt in zip(names, prompts):
        (jobs / name).write_text(prompt)
    rel = jobs.relative_to(OC_CWD)
    files = ", ".join(f"{rel}/{n}" for n in names)
    message = (f"There are {len(names)} task files in this folder: {files}. Launch {len(names)} general subagents "
               f"IN PARALLEL with the subagent tool, one per file. Tell each subagent exactly: 'Use the read tool on "
               f"{rel}/<file> and read ALL of it, do exactly what it says, then use the write tool to write your "
               f"complete answer, and nothing else, to {rel}/out/<same file name>. Use no other tools.' Do not read "
               "or answer the task files yourself. The subagents run in the background and you receive a <subagent> "
               f"message when each one finishes: do NOT reply DONE and do NOT end your turn until you have received "
               f"the finished message of ALL {len(names)} subagents (ending early kills the unfinished ones). Then "
               "reply DONE.")
    try:
        run_opencode(db, kind, [message], OC_SUB_CONFIG_DIR, n_words, log, need_text=False)
    except RuntimeError as e:
        # A subagent sometimes hangs until the timeout; keep what the others already wrote (the missing groups
        # come back as "missing block" faults and go to the fix call), and only give up when nothing came.
        if "did not answer" not in str(e):
            raise
        log.warn(f"  {kind}: {e}; using the answers the subagents already wrote")
    out = [(jobs / "out" / n).read_text() if (jobs / "out" / n).exists() else "" for n in names]
    if not any(out):
        raise RuntimeError("subagent mode: no subagent wrote an answer")
    return out


def run_opencode(db, kind: str, args: list[str], config_dir: Path, n_words: int, log: Log,
                 need_text: bool = True) -> str:
    # PWD too: OpenCode takes its project folder from $PWD, not from the process's real working directory, so
    # without it the project was this checkout (its AGENTS.md went into every prompt until 2026-11-26, and
    # subagents could not find jobs/).
    env = dict(os.environ, OPENCODE_CONFIG_DIR=str(config_dir), OPENCODE_DISABLE_CLAUDE_CODE="1",
               OPENCODE_DISABLE_AUTOUPDATE="1", PWD=str(OC_CWD))
    cmd = ["opencode", "run", "--standalone", "--archived", "--format", "json", "-m", MODEL,
           "--print-logs", "--log-level", "warn", "--title", f"yabai ja dictionary {kind}", *args]
    # The events (stdout) and OpenCode's own warnings (stderr: rate limits, retries, provider errors) go to files,
    # kept for the last call of each model and kind, also when the call times out (to see why it hung).
    stem = CACHE / "calls" / f"{model_slug(MODEL)}-{kind}"
    stem.parent.mkdir(parents=True, exist_ok=True)
    limit = CALL_TIMEOUT if "fix" not in kind else FIX_TIMEOUT  # a fix call has few words: a shorter limit
    t0 = time.time()
    with open(f"{stem}.jsonl", "w") as fo, open(f"{stem}.stderr.log", "w") as fe:
        proc = subprocess.Popen(cmd, cwd=OC_CWD, env=env, stdout=fo, stderr=fe, text=True, start_new_session=True)
        try:
            proc.wait(timeout=limit)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
            record_call(db, kind, n_words, False, {}, time.time() - t0, "timeout")
            shutil.copy(f"{stem}.stderr.log", f"{stem}.timeout-{int(t0)}.stderr.log")
            shutil.copy(f"{stem}.jsonl", f"{stem}.timeout-{int(t0)}.jsonl")
            raise RuntimeError(f"opencode did not answer within {limit}s (log: {stem}.timeout-{int(t0)}.*)")
    out = Path(f"{stem}.jsonl").read_text()
    texts, tokens, error = [], {"input": 0, "output": 0, "reasoning": 0, "cache_read": 0}, None
    for line in out.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        part = event.get("part") or {}
        if part.get("type") == "text":
            texts.append(part.get("text", ""))
        if event.get("type") == "step_finish":
            tk = part.get("tokens") or {}
            for k in ("input", "output", "reasoning"):
                tokens[k] += tk.get(k) or 0
            tokens["cache_read"] += (tk.get("cache") or {}).get("read") or 0
            # Some models (gpt-6-luna, Haiku) report nearly all of the prompt as cache WRITE, not input.
            tokens["cache_write"] = tokens.get("cache_write", 0) + ((tk.get("cache") or {}).get("write") or 0)
        if event.get("type") == "error":
            error = event.get("error") or {}
    seconds = time.time() - t0
    if error:
        record_call(db, kind, n_words, False, tokens, seconds, json.dumps(error)[:500])
        if error.get("type") == "provider.free-limit" or "FreeUsageLimit" in json.dumps(error):
            raise QuotaReached(int(error.get("retryAfterMs") or 3_600_000))
        if "unavailable" in str(error.get("message", "")).lower():
            raise ModelUnavailable(error.get("message"))
        raise RuntimeError(f"opencode error: {error.get('message') or error}")
    text = texts[-1] if texts else ""
    record_call(db, kind, n_words, bool(text), tokens, seconds, None if text else "empty answer")
    if not text and need_text:
        raise RuntimeError(f"empty answer (exit {proc.returncode}): {out[-300:]!r}")
    log.info(f"  {kind}: {seconds:.0f}s, {tokens['input'] + tokens['cache_read']:,} in / "
             f"{tokens['output'] + tokens['reasoning']:,} out tokens")
    return text


_PRICES: dict | None = None


def call_cost(tk: dict) -> float:
    """US dollars of one call at the model's list price (OpenCode's models.json, dollars per million tokens):
    input, output + reasoning, cache read and cache write each at their own price. 0 for a free model."""
    global _PRICES
    if _PRICES is None:
        try:
            _PRICES = json.load(open(Path.home() / ".cache" / "opencode" / "models.json"))
        except (OSError, ValueError):
            _PRICES = {}
    provider, name = MODEL.split("/", 1)
    c = ((_PRICES.get(provider) or {}).get("models", {}).get(name) or {}).get("cost") or {}
    return (tk.get("input", 0) * (c.get("input") or 0) + (tk.get("output", 0) + tk.get("reasoning", 0)) * (c.get("output") or 0)
            + tk.get("cache_read", 0) * (c.get("cache_read") or 0)
            + tk.get("cache_write", 0) * (c.get("cache_write") or c.get("input") or 0)) / 1e6


def record_call(db, kind, n, ok, tk, seconds, error, cost=None) -> None:
    for column in ("cache_write INTEGER", "cost REAL"):
        try:
            db.execute(f"ALTER TABLE calls ADD COLUMN {column}")
        except sqlite3.OperationalError:
            pass  # already there
    db.execute("INSERT INTO calls (at, kind, words, ok, input, output, reasoning, cache_read, cache_write, cost, "
               "seconds, error) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
               (now(), kind, n, int(ok), tk.get("input", 0), tk.get("output", 0), tk.get("reasoning", 0),
                tk.get("cache_read", 0), tk.get("cache_write", 0), call_cost(tk) if cost is None else cost,
                round(seconds, 1), error))
    db.commit()


def record_faults(db, kind: str, words: list[dict], faults: dict[str, list[str]]) -> None:
    rows = [(now(), kind, w, f) for w, fs in faults.items() for f in fs]
    rows += [(now(), kind, x["simplified"], SOFT + h) for x in words if x["simplified"] not in faults
             for h in x.get("hints", [])]
    db.executemany("INSERT INTO faults VALUES (?,?,?,?)", rows)
    db.commit()


# ---------------------------------------------------------------- direct zen API (--zen)


def zen_token() -> str:
    """The Go plan's OAuth access token, read from OpenCode's own credential table (read only)."""
    path = Path.home() / ".local/share/opencode/opencode.db"
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        row = db.execute("select value from credential where integration_id='opencode' and active=1").fetchone()
    finally:
        db.close()
    if not row:
        raise RuntimeError("no OpenCode credential found; log in with `opencode auth login`")
    return json.loads(row[0])["access"]


def _retry_ms(text: str) -> int:
    m = re.search(r"retryAfterMs\"?\s*[:=]\s*(\d+)", text)
    # No hint from the server: a bare 429 here is an upstream rate limit, not the plan quota (the console showed
    # 1% of the 5-hour window), so wait 10 minutes instead of an hour.
    return int(m.group(1)) if m else 600_000


def zen_call(prompt: str, retries: int = 2) -> dict:
    """One request to the endpoint OpenCode itself uses (x-opencode-session). Returns the text and the plan cost
    (`usage.opencode.allowance`, the number the subscription's limits count). Raises QuotaReached."""
    global _ZEN_TOKEN
    payload = {"model": MODEL, "messages": [{"role": "user", "content": prompt}], "max_tokens": ZEN_MAX_TOKENS}
    payload.update(ZEN_EXTRA)
    body = json.dumps(payload).encode()
    last, t0 = "", time.time()
    for attempt in range(retries + 1):
        req = urllib.request.Request(ZEN_URL, data=body, headers={
            "Authorization": "Bearer " + (_ZEN_TOKEN or zen_token()),
            "Content-Type": "application/json",
            "User-Agent": ZEN_UA,
            "x-opencode-session": f"ses_yabai{int(time.time() * 1000) % 10 ** 12}",
        })
        try:
            with urllib.request.urlopen(req, timeout=CALL_TIMEOUT) as r:
                data = json.load(r)
        except urllib.error.HTTPError as e:
            text = e.read().decode("utf-8", "replace")[:400]
            if e.code == 401:
                _ZEN_TOKEN = zen_token()  # OpenCode refreshed it; read the new one and retry
            if e.code == 429 or "free usage limit" in text.lower() or "insufficient balance" in text.lower():
                raise QuotaReached(_retry_ms(text))
            last = f"HTTP {e.code}: {text}"
            if attempt < retries:
                time.sleep(5 * (attempt + 1))
                continue
            return {"text": "", "tokens": {}, "cost": 0.0, "seconds": time.time() - t0, "error": last}
        except OSError as e:  # timeouts, connection resets
            last = str(e)[:200]
            if attempt < retries:
                time.sleep(5 * (attempt + 1))
                continue
            return {"text": "", "tokens": {}, "cost": 0.0, "seconds": time.time() - t0, "error": last}
        choice = (data.get("choices") or [{}])[0]
        text = (choice.get("message") or {}).get("content") or ""
        usage = data.get("usage") or {}
        oc = usage.get("opencode") or {}
        tk = oc.get("tokens") or {}
        tokens = {"input": usage.get("prompt_tokens") or 0,
                  "output": usage.get("completion_tokens") or 0,
                  "reasoning": (usage.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0,
                  "cache_read": (usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0,
                  "cache_write": (tk.get("cache_write_5m") or 0) + (tk.get("cache_write_1h") or 0)}
        if not text:
            last = f"empty answer (finish {choice.get('finish_reason')})"
            if attempt < retries:
                time.sleep(3)
                continue
        return {"text": text, "tokens": tokens, "cost": oc.get("allowance") or 0.0,
                "seconds": time.time() - t0, "error": None if text else last}
    return {"text": "", "tokens": {}, "cost": 0.0, "seconds": time.time() - t0, "error": last}


def claude_call(prompt: str) -> dict:
    """One `claude -p` with Haiku/low effort; the JSON output carries tokens and the price of the call."""
    cmd = ["claude", "-p", "--model", "haiku", "--effort", "low",
           "--output-format", "json", "--no-session-persistence"]
    t0 = time.time()
    try:
        p = subprocess.run(cmd, input=prompt, text=True, capture_output=True, timeout=CALL_TIMEOUT,
                           cwd=OC_CWD,
                           env=dict(os.environ, PATH="/run/wrappers/bin:/run/current-system/sw/bin:" + os.environ["PATH"]))
    except subprocess.TimeoutExpired:
        return {"text": "", "tokens": {}, "cost": 0.0, "seconds": time.time() - t0, "error": "timeout"}
    raw = p.stdout[p.stdout.find("{"):] if "{" in p.stdout else ""
    try:
        d = json.loads(raw)
    except ValueError:
        return {"text": "", "tokens": {}, "cost": 0.0, "seconds": time.time() - t0,
                "error": (p.stderr or p.stdout)[-300:]}
    text = d.get("result") or ""
    err = f"{d.get('api_error_status') or ''} {(p.stderr or '')[-200:]}"
    if d.get("is_error") or any(w in err.lower() for w in ("limit", "429", "quota", "exceeded")):
        return {"quota": 3_600_000, "error": err[:200]}
    u = d.get("usage") or {}
    tokens = {"input": u.get("input_tokens") or 0,
              "output": u.get("output_tokens") or 0,
              "reasoning": u.get("output_tokens_details", {}).get("thinking_tokens") or 0,
              "cache_read": u.get("cache_read_input_tokens") or 0,
              "cache_write": u.get("cache_creation_input_tokens") or 0}
    return {"text": text, "tokens": tokens, "cost": d.get("total_cost_usd") or 0.0,
            "seconds": time.time() - t0, "error": None if text else "empty answer"}


def codex_call(prompt: str) -> dict:
    """One `codex exec` with the answer in -o (stdout only has the answer); tokens used are on stderr."""
    stem = CACHE / "calls" / f"codex-{model_slug(MODEL)}-{int(time.time() * 1000) % 10 ** 8}"
    stem.parent.mkdir(parents=True, exist_ok=True)
    outfile = stem.with_suffix(".txt")
    model = MODEL.split("/", 1)[1]
    cmd = ["codex", "exec", "--skip-git-repo-check", "-m", model,
           "-c", f"model_reasoning_effort='{CODEX_EFFORT}'", "-C", str(OC_CWD),
           "--color", "never", "-o", str(outfile), "-"]
    t0 = time.time()
    try:
        p = subprocess.run(cmd, input=prompt, text=True, capture_output=True, timeout=CALL_TIMEOUT)
    except subprocess.TimeoutExpired:
        return {"text": "", "tokens": {}, "cost": 0.0, "seconds": time.time() - t0, "error": "timeout"}
    text = outfile.read_text() if outfile.exists() else p.stdout.strip()
    outfile.unlink(missing_ok=True)
    m = re.search(r"tokens used\s*\n\s*([\d,]+)", p.stderr)
    tokens = {"input": 0, "output": int(m.group(1).replace(",", "")) if m else 0,
              "reasoning": 0, "cache_read": 0, "cache_write": 0}
    errtxt = (p.stderr or "")[-400:] + (p.stdout or "")[-200:]
    if any(w in errtxt.lower() for w in ("usage limit", "rate limit", "quota", "exceeded", "insufficient")):
        return {"quota": 3_600_000, "error": errtxt[-200:]}
    error = None if p.returncode == 0 and text else (errtxt if p.returncode else "empty answer")
    return {"text": text, "tokens": tokens, "cost": 0.0, "seconds": time.time() - t0, "error": error}


def ask_parallel_many(db, kind: str, prompts: list[str], n_words: int, log: Log, call) -> list[str]:
    """Run several independent calls at once; record each answer/token count in the main thread."""
    per = max(1, round(n_words / max(len(prompts), 1)))
    results: list[dict] = [{} for _ in prompts]

    def run_one(i: int, prompt: str) -> None:
        try:
            results[i] = call(prompt)
        except QuotaReached as e:
            results[i] = {"quota": e.retry_ms}
        except Exception as e:  # noqa: BLE001 - one bad prompt must not kill the batch
            results[i] = {"text": "", "tokens": {}, "cost": 0.0, "seconds": 0.0, "error": str(e)[:200]}

    with ThreadPoolExecutor(max_workers=min(ZEN_PARALLEL, len(prompts))) as pool:
        list(pool.map(lambda p: run_one(p[0], p[1]), list(enumerate(prompts))))

    quota, texts = None, []
    for res in results:
        if "quota" in res:
            quota = res["quota"]
            texts.append("")
            continue
        record_call(db, kind, per, bool(res.get("text")), res.get("tokens", {}), res.get("seconds", 0),
                    res.get("error"), cost=res.get("cost", 0.0))
        if res.get("text"):
            log.info(f"  {kind}: {res['seconds']:.0f}s, {res['tokens'].get('output', 0):,} tokens")
        else:
            log.warn(f"  {kind}: no answer ({res.get('error')})")
        texts.append(res.get("text", ""))
    if quota:
        raise QuotaReached(quota)
    if prompts and not any(texts):
        # Never turn an outage (all calls empty) into "failed" words: those words would be set aside after
        # MAX_ATTEMPTS and need a manual --retry-failed. Rest the model and let the caller retry instead.
        raise RuntimeError("no answers from any call; not marking these words as failed")
    return texts


def ask_zen_many(db, kind: str, prompts: list[str], n_words: int, log: Log) -> list[str]:
    """All prompts at once, ZEN_PARALLEL requests in flight (Go plan)."""
    return ask_parallel_many(db, kind, prompts, n_words, log, zen_call)


def ask_codex_many(db, kind: str, prompts: list[str], n_words: int, log: Log) -> list[str]:
    """All prompts at once, ZEN_PARALLEL `codex exec` processes (ChatGPT account)."""
    return ask_parallel_many(db, kind, prompts, n_words, log, codex_call)


def ask_claude_many(db, kind: str, prompts: list[str], n_words: int, log: Log) -> list[str]:
    """All prompts at once, ZEN_PARALLEL `claude -p` processes (Claude Pro weekly quota)."""
    return ask_parallel_many(db, kind, prompts, n_words, log, claude_call)


def ask_many(db, kind: str, prompts: list[str], n_words: int, log: Log) -> list[str]:
    """Answers to several prompts: in one subagent run for a subagent model, otherwise one call each."""
    if ZEN:
        return ask_zen_many(db, kind, prompts, n_words, log)
    if CODEX:
        return ask_codex_many(db, kind, prompts, n_words, log)
    if CLAUDE:
        return ask_claude_many(db, kind, prompts, n_words, log)
    if MODEL in SUBAGENT_MODELS and len(prompts) > 1:
        return ask_parallel(db, kind, prompts, n_words, log)
    return [ask_model(db, kind, p, n_words, log) for p in prompts]


def ask_checked(db, kind: str, groups: list[list[dict]], log: Log) -> tuple[dict, dict, dict]:
    """Ask (one prompt per group of words), check, and give the model one chance to fix what the checker found."""
    review = kind == "review"
    n = sum(len(g) for g in groups)
    texts = ask_many(db, kind, [review_prompt(g) if review else draft_prompt(g) for g in groups], n, log)
    good, faults, notes, fix_groups, fix_prompts = {}, {}, {}, [], []
    for group, text in zip(groups, texts):
        g_good, g_faults, g_notes = check_answer(group, text)
        record_faults(db, kind, group, g_faults)
        good.update(g_good)
        notes.update(g_notes)
        faults.update(g_faults)
        if g_faults:
            bad = [w for w in group if w["simplified"] in g_faults]
            fix_groups.append(bad)
            fix_prompts.append(repair_prompt(bad, text, g_faults, review))
    if fix_groups:
        log.warn(f"  {kind}: {len(faults)} word(s) failed the checker, asking for a fix: "
                 + " | ".join(f"{w}: {f[0]}" for w, f in list(faults.items())[:3]))
        texts2 = ask_many(db, kind + "-fix", fix_prompts, sum(len(g) for g in fix_groups), log)
        for bad, text2 in zip(fix_groups, texts2):
            g_good, g_faults, g_notes = check_answer(bad, text2)
            record_faults(db, kind + "-fix", bad, g_faults)
            good.update(g_good)
            notes.update(g_notes)
            for w in bad:
                faults.pop(w["simplified"], None)
            faults.update(g_faults)
    return good, faults, notes


# ---------------------------------------------------------------- the run


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def next_groups(db: sqlite3.Connection, sources: Sources) -> list[list[dict]]:
    """The next batch, or ZEN_PARALLEL batches (one request each) for --zen, or SUBAGENT_GROUPS for a subagent model."""
    n = ZEN_PARALLEL if (ZEN or CODEX or CLAUDE) else (SUBAGENT_GROUPS if MODEL in SUBAGENT_MODELS else 1)
    groups, taken = [], set()
    for _ in range(n):
        words = next_batch(db, sources, taken)
        if not words:
            break
        groups.append(words)
        taken.update(w["simplified"] for w in words)
    return groups


def next_batch(db: sqlite3.Connection, sources: Sources, skip: set = frozenset()) -> list[dict]:
    words, chars = [], 0
    for simp, trads, main, attempts in db.execute(
            "SELECT simplified, traditionals, main_reading, attempts FROM words WHERE status = 'pending' "
            f"ORDER BY rank, simplified LIMIT {200 + len(skip)}"):
        if simp in skip:
            continue
        w = {"simplified": simp, "traditionals": json.loads(trads), "main_reading": main}
        w["src"] = sources.gather(simp, w["traditionals"])
        if not w["src"]["lines"]:
            db.execute("UPDATE words SET status='nosource', updated=? WHERE simplified=?", (now(), simp))
            continue
        size = sum(len(x) for x in w["src"]["lines"])
        if words and (chars + size > BATCH_CHARS or len(words) >= BATCH_WORDS):
            break
        words.append(w)
        chars += size
    db.commit()
    return words


def run_batch(db: sqlite3.Connection, groups: list[list[dict]], log: Log) -> None:
    words = [w for g in groups for w in g]
    log.step(f"batch ({len(groups)} group{'s' if len(groups) > 1 else ''}): {' '.join(w['simplified'] for w in words)}")
    drafted, faults, _ = ask_checked(db, "draft", groups, log)
    for w in words:
        if w["simplified"] in drafted:
            w["rows"] = drafted[w["simplified"]]
    ready = [g2 for g2 in ([w for w in g if "rows" in w] for g in groups) if g2]
    if NO_REVIEW:
        # Benchmark knob: one call per batch instead of draft + review (see --no-review).
        reviewed, rfaults, notes = drafted, {}, {}
    else:
        reviewed, rfaults, notes = ask_checked(db, "review", ready, log) if ready else ({}, {}, {})
    for w in words:
        s = w["simplified"]
        if s in reviewed:
            db.execute("UPDATE words SET status='done', draft=?, rows=?, review_note=?, last_error=NULL, updated=?, "
                       "model=? WHERE simplified=?", ("\n".join(w["rows"]), "\n".join(reviewed[s]),
                                                     notes.get(s, ""), now(), MODEL, s))
        else:
            why = "; ".join((faults.get(s) or rfaults.get(s) or ["review failed"])[:3])
            db.execute("UPDATE words SET attempts=attempts+1, last_error=?, updated=?, "
                       f"status=CASE WHEN attempts+1 >= {MAX_ATTEMPTS} THEN 'failed' ELSE 'pending' END "
                       "WHERE simplified=?", (why, now(), s))
    db.commit()
    log.ok(f"  done {len(reviewed)}/{len(words)}"
           + (f"; review changed: " + " | ".join(f"{k}: {v}" for k, v in notes.items()
                                                  if v and v.lower() != "none")[:400] if notes else ""))


def export_csv(db: sqlite3.Connection, log: Log) -> None:
    # A 7th column names the model that wrote the word (words.model).
    lines = [f"{r}; {model or ''}" for rows, model in db.execute(
        "SELECT rows, model FROM words WHERE status='done' ORDER BY rank, simplified") for r in rows.splitlines()]
    tmp = CSV_PATH.with_suffix(".tmp")
    tmp.write_text("".join(line + "\n" for line in lines), encoding="utf-8")
    tmp.replace(CSV_PATH)
    log.ok(f"wrote {CSV_PATH.relative_to(ROOT)}: {len(lines):,} rows")


def status(db: sqlite3.Connection) -> None:
    for s, n in db.execute("SELECT status, count(*) FROM words GROUP BY status ORDER BY 2 DESC"):
        print(f"{s:10} {n:>9,}")
    for day, calls, ok, tin, tout in db.execute(
            "SELECT substr(at,1,10), count(*), sum(ok), sum(input+cache_read), sum(output+reasoning) FROM calls "
            "GROUP BY 1 ORDER BY 1 DESC LIMIT 7"):
        print(f"{day} (UTC): {calls} calls, {ok} answered, {tin:,} tokens in, {tout:,} out")
    row = db.execute("SELECT value FROM meta WHERE key='limited_until'").fetchone()
    if row:
        print("quota resets:", row[0])


def main() -> int:
    global SUBAGENT_GROUPS, JA_DIR, ONLY_WORDS, BATCH_WORDS, BATCH_CHARS, NO_REVIEW, ZEN, ZEN_PARALLEL, ZEN_EXTRA, CODEX, CLAUDE
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--models", nargs="+", metavar="MODEL",
                    help="models to work with, in this order (default: every free model, DeepSeek and beam first)")
    ap.add_argument("--build", action="store_true", help="(re)read the headword list; keeps finished words")
    ap.add_argument("--bench-dir", type=Path, help="benchmark: keep every model's folder under this directory")
    ap.add_argument("--words", nargs="+", default=[], help="benchmark: only these words (with --bench-dir)")
    ap.add_argument("--batch-words", type=int, default=0, help=f"words per call (default {BATCH_WORDS})")
    ap.add_argument("--batch-chars", type=int, default=0, help=f"source characters per call (default {BATCH_CHARS})")
    ap.add_argument("--no-review", action="store_true",
                    help="one call per batch: keep the checked draft, no review call (benchmark knob)")
    ap.add_argument("--zen", action="store_true",
                    help="send the prompts straight to OpenCode's zen endpoint (Go plan), in parallel, no system prompt")
    ap.add_argument("--zen-parallel", type=int, default=0, help=f"requests in flight with --zen (default {ZEN_PARALLEL})")
    ap.add_argument("--reasoning", metavar="LEVEL",
                    help="--zen only: set reasoning_effort (low/minimal; glm-5.3-flash needs it to answer at all)")
    ap.add_argument("--codex", action="store_true",
                    help="use the signed-in Codex CLI (ChatGPT account) with gpt-6-luna, continuing the same queue")
    ap.add_argument("--claude", action="store_true",
                    help="use Claude Code with Haiku/low effort on the Claude Pro quota, continuing the same queue")
    ap.add_argument("--subagents", action="store_true", help="subagent mode for every model of this run")
    ap.add_argument("--groups", type=int, default=0, help=f"subagents per call in subagent mode (default {SUBAGENT_GROUPS})")
    ap.add_argument("--minutes", type=float, default=0, help="start no new batch after N minutes per model")
    ap.add_argument("--batches", type=int, default=0, help="stop after N batches per model (0 = until its quota runs out)")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--export", action="store_true", help="only rewrite ja.csv")
    ap.add_argument("--redo", nargs="+", metavar="WORD", help="put these words back in the queue")
    ap.add_argument("--retry-failed", action="store_true", help="put every failed word back in the queue")
    ap.add_argument("--ignore-quota-wait", action="store_true", help="try now even if the quota was used up")
    args = ap.parse_args()
    if args.bench_dir:
        JA_DIR, ONLY_WORDS = args.bench_dir.resolve(), args.words
    elif args.words:
        sys.exit("--words needs --bench-dir (it would replace a real dictionary's word list)")
    if args.codex and not args.models:
        args.models = ["codex/gpt-6-luna"]
    if args.claude and not args.models:
        args.models = ["claude/haiku"]
    args.models = args.models or free_models()
    if not args.minutes and len(args.models) > 1 and not args.bench_dir:
        # The hourly run: at most 55 minutes per model, so a model whose quota never ends (hungerg-free ran from
        # 14:07 to midnight on 2026-11-27) cannot keep the next runs, and beam, from starting.
        args.minutes = 55
    SUBAGENT_GROUPS = args.groups or SUBAGENT_GROUPS
    BATCH_WORDS = args.batch_words or BATCH_WORDS
    BATCH_CHARS = args.batch_chars or BATCH_CHARS
    NO_REVIEW = args.no_review
    ZEN = args.zen and not args.codex and not args.claude
    ZEN_PARALLEL = args.zen_parallel or ZEN_PARALLEL
    if args.reasoning:
        ZEN_EXTRA["reasoning_effort"] = args.reasoning
    CODEX = args.codex
    CLAUDE = args.claude
    if args.subagents:
        SUBAGENT_MODELS.update(args.models)

    if args.status:
        for model in args.models:
            use_model(model)
            print(f"== {model}")
            status(open_work())
        return 0
    # OpenCC needs the project's environment (nix develop + uv), like the other scripts.
    from envsetup import ensure_project_environment  # noqa: PLC0415

    ensure_project_environment(str(Path(__file__).resolve()), sys.argv[1:])
    # Nothing to do while every model's quota is used up: say so on the terminal only, without a log file (the
    # hourly timer would otherwise push the logs of real work out of the 20 kept).
    if not CODEX and not CLAUDE and not (args.build or args.export or args.redo or args.retry_failed or args.ignore_quota_wait):
        waiting = []
        for model in args.models:
            use_model(model)
            if WORK_DB.exists():
                row = sqlite3.connect(WORK_DB).execute(
                    "SELECT value FROM meta WHERE key='limited_until'").fetchone()
                if row and datetime.fromisoformat(row[0]) > datetime.now(timezone.utc):
                    waiting.append(row[0])
        if len(waiting) == len(args.models):
            print(f"every model's free quota is used up; the first comes back at {min(waiting)} (UTC)")
            return 0
    log = Log("translate_ja")
    log.header("Japanese AI dictionary", sys.argv)
    JA_DIR.mkdir(parents=True, exist_ok=True)
    STOP_FILE.unlink(missing_ok=True)
    setup_opencode()
    sources = None
    for model in args.models:
        use_model(model)
        log.step(f"model {model} ({OUT_DIR.relative_to(ROOT)})")
        db = open_work()
        # One run per model folder at a time (another run, e.g. the hourly timer's, may be working with it).
        lock = open(OUT_DIR / "run.lock", "w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log.skip(f"another run is working with {OUT_DIR.name}; skipping it")
            continue
        if args.build or not db.execute("SELECT 1 FROM words LIMIT 1").fetchone():
            build_worklist(db, log)
        if args.redo:
            db.executemany("UPDATE words SET status='pending', attempts=0 WHERE simplified=?", [(w,) for w in args.redo])
        if args.retry_failed:
            db.execute("UPDATE words SET status='pending', attempts=0 WHERE status='failed'")
        db.commit()
        if args.build or args.export or args.redo or args.retry_failed:
            export_csv(db, log)
            continue
        if STOP_FILE.exists():
            break
        sources = sources or Sources()
        run_model(db, sources, args, log)
    log.close(0)
    return 0


def run_model(db: sqlite3.Connection, sources: Sources, args, log: Log) -> None:
    """Work with the current model until its quota runs out, the STOP file appears or every word is done."""
    row = db.execute("SELECT value FROM meta WHERE key='limited_until'").fetchone()
    if row and not CODEX and not CLAUDE and not args.ignore_quota_wait and datetime.fromisoformat(row[0]) > datetime.now(timezone.utc):
        log.skip(f"free quota of {MODEL} used up until {row[0]}; skipping it (--ignore-quota-wait to try anyway)")
        return
    done = errors_in_a_row = 0
    deadline = time.time() + 60 * (args.minutes or 0)  # checked before each batch; a batch is never cut short
    try:
        while not args.batches or done < args.batches:
            if STOP_FILE.exists():
                log.warn("STOP file found; ending the run")
                break
            if args.minutes and time.time() > deadline:
                log.ok(f"{args.minutes} minutes are up for {MODEL}")
                break
            words = next_groups(db, sources)
            if not words:
                log.ok("every word is done")
                break
            try:
                run_batch(db, words, log)
                errors_in_a_row = 0
                db.execute("DELETE FROM meta WHERE key='limited_until'")
                db.commit()
            except (QuotaReached, ModelUnavailable) as q:
                wait_ms = q.retry_ms if isinstance(q, QuotaReached) else 6 * 3_600_000
                until = datetime.fromtimestamp(time.time() + wait_ms / 1000, timezone.utc)
                db.execute("INSERT OR REPLACE INTO meta VALUES ('limited_until', ?)",
                           (until.isoformat(timespec="seconds"),))
                db.commit()
                log.warn(f"{MODEL}: {q}; skipping it until {until.astimezone():%Y-%m-%d %H:%M %Z} (the hourly timer resumes)")
                break
            except RuntimeError as e:
                if "did not answer" in str(e) or "no subagent wrote" in str(e):
                    # The free beam is throttled silently after heavy use (2026-11-27: requests held with no
                    # answer and no 429, even from the maintainer's own OpenCode): rest the model for an hour
                    # instead of five more 15-minute retries.
                    until = datetime.fromtimestamp(time.time() + 3600, timezone.utc)
                    db.execute("INSERT OR REPLACE INTO meta VALUES ('limited_until', ?)",
                               (until.isoformat(timespec="seconds"),))
                    db.commit()
                    log.warn(f"{MODEL}: {e}; looks throttled, resting it until {until.astimezone():%H:%M}")
                    break
                errors_in_a_row += 1
                log.error(f"  {e}")
                if errors_in_a_row >= 5:
                    log.error("5 errors in a row; stopping this model (the next timer run tries again)")
                    break
                time.sleep(60 * errors_in_a_row)
                continue
            done += 1
    finally:
        export_csv(db, log)
        status(db)


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Build data/dictionary-databases/ja_ai.sqlite, the "日本語 (AI生成)" dictionary, from the AI dictionary's ja.csv.

The CSV is made by scripts/ai-dictionaries/translate_ja.py (AGENTS.md, "The Japanese file"): one sense per line,
fields separated by "; ": headword `简 [繁]`, alternate forms, reading, other readings, Japanese definition,
synonyms, and the model that wrote it. Every headword gets a row under its simplified AND its traditional spelling (like the Wiktionaries, whose
pages exist under either), each with its own senses, so a search by either spelling finds it.

Usage (from the project root):
    uv run python scripts/download-dictionaries/import_ja_ai.py
    uv run python scripts/download-dictionaries/import_ja_ai.py --input data/ai-dictionaries/ja/<model>/ja.csv
"""

from __future__ import annotations

import argparse
import re
import datetime
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_INPUT = ROOT / "data" / "ai-dictionaries" / "ja" / "ja.csv"
DEFAULT_DB = ROOT / "data" / "dictionary-databases" / "ja_ai.sqlite"
CEDICT_DB = ROOT / "data" / "dictionary-databases" / "cedict.sqlite"
sys.path.insert(0, str(ROOT))
from yabai_search import db  # noqa: E402
from yabai_search.pinyin import split_pinyin_unambiguous, to_toneless  # noqa: E402


def cedict_syllables() -> set[str]:
    """Every pinyin syllable CC-CEDICT uses, to space the CSV's run-together readings (xuéxí -> xué xí)."""
    connection = sqlite3.connect(f"file:{CEDICT_DB}?mode=ro", uri=True)
    try:
        # Toneless, as the splitter compares toneless pieces ("xue", not "xué").
        return {to_toneless(token.lower()) for (pinyin,) in connection.execute("SELECT pinyin FROM entries")
                for token in (pinyin or "").split()} - {""}
    finally:
        connection.close()

SCHEMA = """
DROP TABLE IF EXISTS headwords;
DROP TABLE IF EXISTS senses;
DROP TABLE IF EXISTS classifiers;
DROP TABLE IF EXISTS meta;
CREATE TABLE headwords (
    word        TEXT PRIMARY KEY,
    traditional TEXT NOT NULL,
    simplified  TEXT NOT NULL,
    pinyin      TEXT NOT NULL DEFAULT ''   -- the reading of the word's first sense
);
CREATE INDEX idx_headwords_traditional ON headwords(traditional);
CREATE INDEX idx_headwords_simplified ON headwords(simplified);
CREATE TABLE senses (
    word     TEXT NOT NULL,
    position INTEGER NOT NULL,
    text     TEXT NOT NULL,                -- the definition, then its synonyms after a space
    reading  TEXT NOT NULL DEFAULT ''      -- the reading this sense belongs to
);
CREATE INDEX idx_senses_word ON senses(word);
CREATE TABLE classifiers (word TEXT NOT NULL, traditional TEXT, simplified TEXT, codes TEXT, note TEXT);
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
"""


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--input", type=Path, default=DEFAULT_INPUT, help="the ja.csv to import")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    args = parser.parse_args()

    # {spelling: (simplified, traditional, [(reading, text), ...])}, in the CSV's (frequency) order.
    words: dict[str, tuple[str, str, list[tuple[str, str]]]] = {}
    bad = 0
    syllables = cedict_syllables()
    with open(args.input, encoding="utf-8") as handle:
        for line in handle:
            fields = [field.strip() for field in line.rstrip("\n").split(";")]
            # Six fields, plus a 7th naming the model that wrote the word (not shown on the site).
            if len(fields) not in (6, 7) or " [" not in fields[0]:
                bad += 1
                continue
            simp, trad = fields[0].split(" [", 1)
            trad = trad.rstrip("]")
            reading, definition, synonyms = fields[2], fields[4], fields[5]
            # Spaced like the other dictionaries, but only when the split is certain (as entries.sqlite does).
            reading = split_pinyin_unambiguous(reading, syllables) or reading
            # The synonyms right after the definition, without those the definition already says
            # ("道徳。人として守るべき行いの規範。" + "道徳" shows 道徳 once).
            plain = re.sub(r"[\s。、，,（）()「」～]", "", definition)
            extra = [x for x in re.split(r"[、,，]", synonyms) if x.strip() and re.sub(r"[\s～]", "", x) not in plain]
            text = definition + (" " + "、".join(x.strip() for x in extra) if extra else "")
            for spelling in dict.fromkeys([simp, trad]):
                words.setdefault(spelling, (simp, trad, []))[2].append((reading, text))
    args.db.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(args.db)
    try:
        connection.executescript(SCHEMA)
        connection.executemany(
            "INSERT INTO headwords (word, traditional, simplified, pinyin) VALUES (?, ?, ?, ?)",
            [(word, trad, simp, senses[0][0]) for word, (simp, trad, senses) in words.items()],
        )
        connection.executemany(
            "INSERT INTO senses (word, position, text, reading) VALUES (?, ?, ?, ?)",
            [(word, i + 1, text, reading) for word, (_s, _t, senses) in words.items()
             for i, (reading, text) in enumerate(senses)],
        )
        connection.commit()
        # The readings the site's fast pinyin preview searches, precomputed with the site's own functions and
        # indexed (db._anchor_pinyin_prefix): sorting 765 thousand readings in memory took 9 s and 400 MB on the
        # first pinyin search of every server process.
        if args.db.resolve() == db.JA_AI_DB_PATH.resolve():
            connection.executescript(
                "DROP TABLE IF EXISTS pinyin_keys;"
                "CREATE TABLE pinyin_keys (word TEXT, simplified TEXT, marked TEXT, toneless TEXT, numeric TEXT);"
            )
            connection.executemany("INSERT INTO pinyin_keys VALUES (?, ?, ?, ?, ?)", db.anchor_pinyin_key_rows("ja_ai"))
            connection.execute("CREATE INDEX idx_pinyin_keys_toneless ON pinyin_keys(toneless)")
        connection.execute("INSERT INTO meta (key, value) VALUES ('updated', ?)", (datetime.date.today().isoformat(),))
        connection.execute("INSERT INTO meta (key, value) VALUES ('source', ?)", (str(args.input.relative_to(ROOT)),))
        connection.commit()
        connection.execute("VACUUM")
        senses = connection.execute("SELECT COUNT(*) FROM senses").fetchone()[0]
        print(f"done: {len(words):,} headwords (both spellings), {senses:,} senses; {bad} malformed lines skipped",
              file=sys.stderr)
    finally:
        connection.close()


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import _indexes  # rebuilds the derived indexes when the import is done (--no-indexes skips it)

    sys.exit(_indexes.run(main))

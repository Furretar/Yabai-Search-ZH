#!/usr/bin/env python3
"""Build the headword readings shown together below a dictionary entry."""
from __future__ import annotations

import argparse
from collections import defaultdict
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
import unicodedata

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from yabai_search import db  # noqa: E402
from yabai_search.pinyin import is_pinyin_token, numeric_to_marked  # noqa: E402

_BRACKET = r"\[[^\]]+\]"
_NOTE = re.compile(rf"\b(?:pr\.|pronounced)\s*({_BRACKET}(?:\s*[,;]\s*{_BRACKET})*)", re.IGNORECASE)
_NUMERIC = re.compile(r"[A-Za-züÜ:]+[1-5](?:[\s\-’']*[A-Za-züÜ:]+[1-5])*")
_BARE_NOTE = re.compile(r"(?:^|[\s,;]+)\[([A-Za-züÜ:]+[1-5](?:\s+[A-Za-züÜ:]+[1-5])*)\]")


def cedict_notes(text: str):
    """Read an explicit pronunciation note and any bracketed continuations."""
    text = text or ""
    for match in _NOTE.finditer(text):
        for raw in re.findall(r"\[([^\]]+)\]", match[1]):
            if _NUMERIC.fullmatch(raw.strip()):
                yield numeric_to_marked(" ".join(re.findall(r"[A-Za-züÜ:]+[1-5]", raw)))
    for raw in _BARE_NOTE.findall(_NOTE.sub("", text)):
        yield numeric_to_marked(raw)


def query(path: Path, sql: str):
    if path.is_file():
        connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            yield from connection.execute(sql)
        finally:
            connection.close()


def collect() -> dict[str, dict[str, str]]:
    readings: dict[str, dict[str, str]] = defaultdict(dict)

    def add(word: str, pinyin: str) -> None:
        key = db._alternate_reading_key(pinyin)
        if key:
            readings[word].setdefault(key, pinyin)

    cedict: dict[str, set[str]] = defaultdict(set)
    for traditional, simplified, pinyin, english in query(
        db.DB_PATH, "SELECT traditional, simplified, pinyin, english_normalized FROM entries ORDER BY id"
    ):
        notes = list(cedict_notes(english))
        key = db._alternate_reading_key(pinyin)
        for word in dict.fromkeys((traditional, simplified)):
            cedict[word].add(key)
            for reading in notes:
                add(word, reading)

    for word, raw, pinyin in query(
        db.WIKTIONARY_DB_PATH,
        "SELECT word, pinyin, COALESCE(NULLIF(pinyin_spaced, ''), pinyin) FROM readings "
        "WHERE kind='mandarin' AND pinyin <> '' ORDER BY id",
    ):
        # Wiktionary's splitter can turn an erhua syllable (juér) into ju ér.
        # Keep the suffix attached when the headword has no separate 兒.
        tokens = pinyin.split()
        if (raw.endswith("ér") and pinyin.endswith(" ér") and len(tokens) == len(word) + 1
                and not word.endswith(("儿", "兒"))):
            pinyin = " ".join(tokens[:-2] + [tokens[-2] + tokens[-1]])
        if db._alternate_reading_key(pinyin) in cedict.get(word, ()):
            continue
        # Bad syllable splitting can leave a combining mark on its own.
        if all((is_pinyin_token(token) or token.isupper() or
                (token.endswith("r") and is_pinyin_token(token[:-1])))
               and not unicodedata.combining(token[0]) for token in pinyin.split()):
            add(word, pinyin)

    moe_readings: dict[str, dict[str, str]] = defaultdict(dict)
    explicit = set()
    tables = {name for name, in query(db.MOE_DB_PATH, "SELECT name FROM sqlite_master WHERE type='table'")}
    for table in ("moe", "rev_moe", "alternate_readings", "rev_alternate_readings"):
        if table not in tables:
            continue
        for word, pinyin in query(db.MOE_DB_PATH, f"SELECT word, pinyin FROM {table} WHERE pinyin <> ''"):
            pinyin = " ".join(pinyin.split())
            moe_readings[word].setdefault(db._alternate_reading_key(pinyin), pinyin)
            if table.endswith("alternate_readings"):
                explicit.add(word)
    for word, options in moe_readings.items():
        if len(options) > 1 or word in explicit:
            for pinyin in options.values():
                add(word, pinyin)
    return readings


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=db.ALTERNATE_READINGS_DB_PATH)
    output = parser.parse_args().output
    output.parent.mkdir(parents=True, exist_ok=True)
    readings = collect()
    with tempfile.TemporaryDirectory(dir=output.parent) as directory:
        tmp = Path(directory) / output.name
        connection = sqlite3.connect(tmp)
        try:
            connection.executescript(
                "CREATE TABLE readings (word TEXT NOT NULL, position INTEGER NOT NULL, pinyin TEXT NOT NULL,"
                " PRIMARY KEY (word, position)) WITHOUT ROWID;"
                "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
            )
            connection.executemany(
                "INSERT INTO readings VALUES (?, ?, ?)",
                ((word, position, pinyin) for word, values in sorted(readings.items())
                 for position, pinyin in enumerate(values.values())),
            )
            connection.execute("INSERT INTO meta VALUES ('signature', ?)", (db.alternate_readings_signature(),))
            connection.commit()
        finally:
            connection.close()
        tmp.replace(output)
    print(f"{sum(map(len, readings.values())):,} readings for {len(readings):,} headwords → {output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

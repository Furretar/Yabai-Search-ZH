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
from yabai_search.pinyin import is_pinyin_token, numeric_to_marked, to_numeric, to_toneless  # noqa: E402

_BRACKET = r"\[[^\]]+\]"
_NOTE = re.compile(rf"\b(?:pr\.|pronounced)\s*({_BRACKET}(?:\s*[,;]\s*{_BRACKET})*)", re.IGNORECASE)
_NUMERIC = re.compile(r"[A-Za-züÜ:]+[1-5](?:[\s\-’']*[A-Za-züÜ:]+[1-5])*")
_BARE_NOTE = re.compile(r"(?:^|[\s,;]+)\[([A-Za-züÜ:]+[1-5](?:\s+[A-Za-züÜ:]+[1-5])*)\]")


def cedict_note_readings(text: str):
    """(reading, taiwan) for every explicit pronunciation note and any bracketed continuations.

    `taiwan` is True for a "Taiwan pr. [...]" note: the pinyin search matches such a reading only with
    the Taiwan toggle, as it matches the prefilled Taiwan readings.
    """
    text = text or ""
    for match in _NOTE.finditer(text):
        taiwan = text[: match.start()].rstrip().lower().endswith("taiwan")
        for raw in re.findall(r"\[([^\]]+)\]", match[1]):
            if _NUMERIC.fullmatch(raw.strip()):
                yield numeric_to_marked(" ".join(re.findall(r"[A-Za-züÜ:]+[1-5]", raw))), taiwan
    for raw in _BARE_NOTE.findall(_NOTE.sub("", text)):
        yield numeric_to_marked(raw), False


def cedict_notes(text: str):
    """Read an explicit pronunciation note and any bracketed continuations."""
    for reading, _taiwan in cedict_note_readings(text):
        yield reading


def query(path: Path, sql: str):
    if path.is_file():
        connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            yield from connection.execute(sql)
        finally:
            connection.close()


class Evidence:
    """What the sources say about each reading, for its region (see regions())."""

    def __init__(self) -> None:
        self.cedict_mainland: set[tuple[str, str]] = set()  # CEDICT's own reading or a non-Taiwan note
        self.cedict_taiwan: set[tuple[str, str]] = set()  # a "Taiwan pr." note
        self.cedict_own: dict[str, set[str]] = {}
        self.moe: dict[str, set[str]] = defaultdict(set)  # every MOE reading key, by word and its simplified form


def collect(evidence: Evidence | None = None) -> dict[str, dict[str, str]]:
    """{word: {reading key: reading}}. `evidence`, when given, is filled for regions()."""
    readings: dict[str, dict[str, str]] = defaultdict(dict)

    def add(word: str, pinyin: str, cedict_note: str | None = None) -> None:
        """cedict_note: "taiwan" for a "Taiwan pr." note, "mainland" for any other CEDICT note."""
        key = db._alternate_reading_key(pinyin)
        if key:
            readings[word].setdefault(key, pinyin)
            if evidence is not None and cedict_note == "taiwan":
                evidence.cedict_taiwan.add((word, key))
            elif evidence is not None and cedict_note == "mainland":
                evidence.cedict_mainland.add((word, key))

    cedict: dict[str, set[str]] = defaultdict(set)
    for traditional, simplified, pinyin, english in query(
        db.DB_PATH, "SELECT traditional, simplified, pinyin, english_normalized FROM entries ORDER BY id"
    ):
        notes = list(cedict_note_readings(english))
        key = db._alternate_reading_key(pinyin)
        for word in dict.fromkeys((traditional, simplified)):
            cedict[word].add(key)
            for reading, taiwan in notes:
                add(word, reading, "taiwan" if taiwan else "mainland")
    if evidence is not None:
        evidence.cedict_own = cedict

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
        if evidence is not None:
            for form in {word, db.to_simplified(word)}:
                evidence.moe[form].update(options)
    return readings


def regions(readings: dict[str, dict[str, str]], evidence: Evidence) -> dict[tuple[str, str], str]:
    """{(word, reading key): "" (both), "cn" (Mainland only) or "tw" (Taiwan only)}, for the pinyin search.

    Taiwan: MOE lists it, it is the prefilled Taiwan reading of one of the word's readings
    (taiwan_readings.sqlite), or a "Taiwan pr." note gives it. Mainland: it is not the Taiwan form of a
    DIFFERENT reading of the word (垃圾 lè sè is lā jī's), unless CEDICT gives it as a reading or a
    non-Taiwan note (血 xiě, "colloquial pr."). So 主角 zhǔ jiǎo (MOE 又音, Wiktionary) is both,
    垃圾 lè sè is Taiwan only and 垃圾袋 lā jī dài Mainland only.
    """
    pairs: dict[str, set[tuple[str, str]]] = defaultdict(set)  # word -> {(reading key, its Taiwan key)}
    for word, simplified, mainland, taiwan in query(
        db.TAIWAN_DB_PATH, "SELECT tw_word, tw_simplified, tw_mainland, tw_reading FROM readings"
    ):
        forms = [form for form in {word, simplified} if form in readings]
        if forms:
            pair = (db._alternate_reading_key(mainland), db._alternate_reading_key(taiwan))
            for form in forms:
                pairs[form].add(pair)
    result: dict[tuple[str, str], str] = {}
    for word, values in readings.items():
        word_pairs = pairs.get(word, set())
        taiwan_forms = {taiwan for _mainland, taiwan in word_pairs}
        for key in values:
            taiwan_ok = (
                key in evidence.moe.get(word, ())
                or key in taiwan_forms
                or (word, key) in evidence.cedict_taiwan
            )
            mainland_ok = (
                key in evidence.cedict_own.get(word, ())
                or (word, key) in evidence.cedict_mainland
                or not any(taiwan == key and mainland != key for mainland, taiwan in word_pairs)
            )
            result[(word, key)] = "" if taiwan_ok == mainland_ok else ("cn" if mainland_ok else "tw")
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=db.ALTERNATE_READINGS_DB_PATH)
    output = parser.parse_args().output
    output.parent.mkdir(parents=True, exist_ok=True)
    evidence = Evidence()
    readings = collect(evidence)
    region = regions(readings, evidence)
    with tempfile.TemporaryDirectory(dir=output.parent) as directory:
        tmp = Path(directory) / output.name
        connection = sqlite3.connect(tmp)
        try:
            # toneless and numeric are what the pinyin search matches on, spelled the way entries.sqlite spells
            # them (zhujiao, zhu3 jiao3); toneless is NOCASE so a prefix range can use its index. region is
            # "" (searched in both modes), "cn" (Mainland search only) or "tw" (Taiwan toggle only).
            connection.executescript(
                "CREATE TABLE readings (word TEXT NOT NULL, position INTEGER NOT NULL, pinyin TEXT NOT NULL,"
                " toneless TEXT NOT NULL COLLATE NOCASE, numeric TEXT NOT NULL, region TEXT NOT NULL,"
                " PRIMARY KEY (word, position)) WITHOUT ROWID;"
                "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
            )
            connection.executemany(
                "INSERT INTO readings VALUES (?, ?, ?, ?, ?, ?)",
                ((word, position, pinyin, to_toneless(pinyin), to_numeric(pinyin), region[(word, key)])
                 for word, values in sorted(readings.items())
                 for position, (key, pinyin) in enumerate(values.items())),
            )
            connection.execute("CREATE INDEX idx_readings_toneless ON readings(toneless)")
            connection.execute("INSERT INTO meta VALUES ('signature', ?)", (db.alternate_readings_signature(),))
            connection.commit()
        finally:
            connection.close()
        tmp.replace(output)
    print(f"{sum(map(len, readings.values())):,} readings for {len(readings):,} headwords → {output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

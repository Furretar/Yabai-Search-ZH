#!/usr/bin/env python3
"""Build a Yomitan dictionary ZIP from ja.csv beside this script or in the current directory.

Run `python3 export_yomitan.py` to write the ZIP to the current directory.
Pass a CSV path as a positional argument (as a file launcher would) to write the ZIP next to that file.
The CSV's pinyin is kept as written. Pass --db to export the site's readings with its syllable spacing.
Yomitan format 3: index.json plus term_bank_N.json files, each row
[term, reading, definition tags, deinflection rules, score, [definitions], sequence, term tags].
- One row per spelling (simplified and traditional) and reading, its senses as the definitions.
- score: higher for more frequent words (ja.csv's order), so Yomitan lists common
  words first.
- sequence: shared by the spellings of one word, so Yomitan can merge them.
"""

from __future__ import annotations

import argparse
import datetime
import json
import re
import sqlite3
import sys
import tempfile
import zipfile
from itertools import islice
from pathlib import Path

BANK_SIZE = 10_000  # rows per term_bank file, as Yomitan's own dictionaries do


def csv_senses(path: Path):
    with path.open(encoding="utf-8") as source:
        for number, line in enumerate(source, 1):
            fields = [field.strip() for field in line.split(";")]
            if len(fields) not in (6, 7) or " [" not in fields[0] or not fields[0].endswith("]"):
                raise ValueError(f"{path}:{number}: invalid dictionary row")
            simplified, traditional = fields[0][:-1].split(" [", 1)
            reading, definition, synonyms = fields[2], fields[4], fields[5]
            if definition and not definition.endswith("。"):
                definition = definition.rstrip(".．｡") + "。"
            plain = re.sub(r"[\s。、，,（）()「」～]", "", definition)
            extra = [
                synonym.strip() for synonym in re.split(r"[、,，]", synonyms)
                if synonym.strip() and re.sub(r"[\s～]", "", synonym) not in plain
            ]
            if extra:
                definition = f"{definition} {'、'.join(extra)}".strip()
                if not definition.endswith("。"):
                    definition += "。"
            for word in dict.fromkeys((simplified, traditional)):
                yield word, simplified, reading, definition


def database_senses(path: Path):
    connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        yield from connection.execute(
            "SELECT h.word, h.simplified, s.reading, s.text FROM headwords h JOIN senses s USING (word)"
            " ORDER BY h.rowid, s.position"
        )
    finally:
        connection.close()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    source = ap.add_mutually_exclusive_group()
    source.add_argument("csv", nargs="?", type=Path, help="CSV to export beside the input file")
    source.add_argument("--input", type=Path, help="CSV path (default: ja.csv)")
    source.add_argument("--db", type=Path, help="optionally read a site dictionary SQLite database")
    ap.add_argument("--out", type=Path)
    args = ap.parse_args()

    csv_path = Path("ja.csv")
    if not csv_path.is_file():
        csv_path = Path(__file__).with_name("ja.csv")
    if not csv_path.is_file():
        project_csv = csv_path.parent / "../../data/ai-dictionaries/ja/ja.csv"
        if project_csv.is_file():
            csv_path = project_csv
    records = database_senses(args.db) if args.db else csv_senses(args.csv or args.input or csv_path)
    out = args.out or (args.csv.parent if args.csv else Path.cwd()) / "ja_ai-yomitan.zip"
    words: dict[str, tuple[str, dict[str, list[str]]]] = {}
    sense_count = 0
    for word, simplified, reading, text in records:
        if word not in words:
            words[word] = simplified, {}
        words[word][1].setdefault(reading, []).append(text)
        sense_count += 1

    sequences: dict[str, int] = {}
    rows = (
        [word, reading, "", "", len(words) - rank, texts, sequences.setdefault(simplified, len(sequences) + 1), ""]
        for rank, (word, (simplified, readings)) in enumerate(words.items())
        for reading, texts in readings.items()
    )

    today = datetime.date.today().isoformat()
    index = {
        "title": "日本語 (AI生成)",
        "revision": f"yabai-ja-ai-{today}",
        "format": 3,
        "sequenced": True,
        "author": "Yabai Search",
        "url": "https://yabaisearch.org",
        "description": "中国語→日本語のAI生成辞書（Yabai Search）。定義はAIが書いたもので、誤りを含むことがあります。",
        "sourceLanguage": "zh",
        "targetLanguage": "ja",
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    entry_count = 0
    with tempfile.TemporaryDirectory(dir=out.parent) as directory:
        temporary = Path(directory) / out.name
        with zipfile.ZipFile(temporary, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("index.json", json.dumps(index, ensure_ascii=False, indent=1))
            for n, bank in enumerate(iter(lambda: list(islice(rows, BANK_SIZE)), []), 1):
                archive.writestr(f"term_bank_{n}.json", json.dumps(bank, ensure_ascii=False, separators=(",", ":")))
                entry_count += len(bank)
        temporary.replace(out)
    print(f"{out}: {entry_count:,} entries ({len(words):,} spellings, {sense_count:,} senses), "
          f"{out.stat().st_size / 1e6:.1f} MB", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())

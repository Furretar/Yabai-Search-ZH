#!/usr/bin/env python3
"""Export the "日本語 (AI生成)" dictionary (data/dictionary-databases/ja_ai.sqlite) as a Yomitan dictionary ZIP.

Built from the site's database rather than ja.csv, so the readings are spaced and the synonyms trimmed exactly as
the site shows them (import_ja_ai.py). Yomitan format 3: index.json plus term_bank_N.json files, each row
[term, reading, definition tags, deinflection rules, score, [definitions], sequence, term tags].
- One row per spelling (simplified and traditional) and reading, its senses as the definitions.
- score: higher for more frequent words (the database keeps ja.csv's frequency order), so Yomitan lists common
  words first.
- sequence: shared by the spellings of one word, so Yomitan can merge them.

    python3 scripts/ai-dictionaries/export_yomitan.py                 # -> data/ai-dictionaries/ja/ja_ai-yomitan.zip
    python3 scripts/ai-dictionaries/export_yomitan.py --out other.zip
"""

from __future__ import annotations

import argparse
import datetime
import json
import sqlite3
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DB = ROOT / "data" / "dictionary-databases" / "ja_ai.sqlite"
OUT = ROOT / "data" / "ai-dictionaries" / "ja" / "ja_ai-yomitan.zip"
BANK_SIZE = 10_000  # rows per term_bank file, as Yomitan's own dictionaries do


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", type=Path, default=DB)
    ap.add_argument("--out", type=Path, default=OUT)
    args = ap.parse_args()

    connection = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    try:
        headwords = connection.execute("SELECT word, simplified FROM headwords ORDER BY rowid").fetchall()
        senses: dict[str, list[tuple[str, str]]] = {}
        for word, reading, text in connection.execute("SELECT word, reading, text FROM senses ORDER BY word, position"):
            senses.setdefault(word, []).append((reading, text))
    finally:
        connection.close()

    rows, sequence_of = [], {}
    total = len(headwords)
    for rank, (word, simplified) in enumerate(headwords):
        sequence = sequence_of.setdefault(simplified, len(sequence_of) + 1)
        by_reading: dict[str, list[str]] = {}
        for reading, text in senses.get(word, []):
            by_reading.setdefault(reading, []).append(text)
        for reading, texts in by_reading.items():
            rows.append([word, reading, "", "", total - rank, texts, sequence, ""])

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
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(args.out, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("index.json", json.dumps(index, ensure_ascii=False, indent=1))
        for n, start in enumerate(range(0, len(rows), BANK_SIZE), 1):
            archive.writestr(f"term_bank_{n}.json",
                             json.dumps(rows[start:start + BANK_SIZE], ensure_ascii=False, separators=(",", ":")))
    print(f"{args.out}: {len(rows):,} entries ({total:,} spellings, {sum(map(len, senses.values())):,} senses), "
          f"{args.out.stat().st_size / 1e6:.1f} MB", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())

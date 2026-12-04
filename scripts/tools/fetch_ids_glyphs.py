#!/usr/bin/env python3
"""Download ready-made pictures of the characters the dictionaries write as IDS ("⿰亻革": 亻 left of 革).

Every IDS sequence in the dictionary databases is looked up once at zi.tools (its IDS search). When it names a
Unicode character (⿰亻革 is 𱎼, U+313BC), the picture is that character's SVG from GlyphWiki (glyphwiki.org, whose
glyphs are free to use). When the character is not in Unicode, zi.tools still returns a composed outline for the
sequence (GlyphWiki-style, 200 x 200 units), which is saved as an SVG. A sequence with neither is left to the
browser, which composes it from a font (static/glyphs.js).

Output (committed, served as static files): yabai_search/static/ids-glyphs/<hash>.svg and map.json
({sequence: {"file": "<hash>.svg", "char": "𱎼" or "", "source": "glyphwiki" | "zi.tools"}}).

    python3 scripts/tools/fetch_ids_glyphs.py            # look up the sequences not in map.json yet
    python3 scripts/tools/fetch_ids_glyphs.py --refresh  # look every sequence up again
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DICTS = ROOT / "data" / "dictionary-databases"
OUT = ROOT / "yabai_search" / "static" / "ids-glyphs"
UA = "yabai-search-ids-glyphs/1.0 (dictionary site; one request per character)"

ARITY = {c: 2 for c in "⿰⿱⿴⿵⿶⿷⿸⿹⿺⿻⿼⿽㇯"} | {"⿲": 3, "⿳": 3, "⿾": 1, "⿿": 1, "〾": 1}
NOT_A_PART = re.compile(r"[\s.,;:!?()\[\]{}\"'、。，；：（）「」/／]")
# Where the dictionaries keep text that can hold IDS (headwords and definitions).
SOURCES = [
    # Every headword of every dictionary (most IDS headwords are in English Wiktionary's readings table only).
    ("../generated-indexes-optimizations/entries.sqlite", "SELECT simplified || ' ' || traditional FROM entries"),
    ("wiktionary.sqlite", "SELECT word || ' ' || coalesce(gloss, '') FROM wiktionary"),
    ("wiktionary.sqlite", "SELECT word FROM readings"),
    ("zhwiktionary.sqlite", "SELECT word FROM headwords UNION ALL SELECT text FROM senses"),
    ("jpwiktionary.sqlite", "SELECT word FROM headwords UNION ALL SELECT text FROM senses"),
    ("cedict.sqlite", "SELECT simplified || ' ' || traditional || ' ' || english FROM entries"),
    ("moe-taiwan/moe.sqlite", "SELECT text FROM senses UNION ALL SELECT text FROM rev_senses"),
    ("baidu/baidu_clean.sqlite", "SELECT text FROM senses_text"),
    ("../ai-dictionaries/ja/ja_ai.sqlite", "SELECT text FROM senses"),
]


def parse(chars: list[str], i: int) -> int | None:
    """The end of the sequence starting at chars[i], or None (the same grammar as glyphs.js parseIds)."""
    if i >= len(chars):
        return None
    if chars[i] not in ARITY:
        return None if NOT_A_PART.match(chars[i]) else i + 1
    at = i + 1
    for _ in range(ARITY[chars[i]]):
        at = parse(chars, at)
        if at is None:
            return None
    return at


def sequences(text: str) -> list[str]:
    chars, out, i = list(text), [], 0
    while i < len(chars):
        if chars[i] in ARITY:
            end = parse(chars, i)
            if end and end - i >= 2:
                out.append("".join(chars[i:end]))
                i = end
                continue
        i += 1
    return out


def all_sequences() -> list[str]:
    found: set[str] = set()
    for name, sql in SOURCES:
        path = DICTS / name
        if not path.exists():
            continue
        connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            for (text,) in connection.execute(sql):
                if text and re.search("[⿰-⿿]", text):
                    found.update(sequences(text))
        finally:
            connection.close()
    return sorted(found)


def get(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(request, timeout=30) as response:
        return response.read()


def lookup(seq: str) -> tuple[str, str]:
    """(unicode character or "", outline path or "") for one sequence, from zi.tools."""
    data = json.loads(get("https://zi.tools/api/ids/lookupids/" + urllib.parse.quote(seq)))
    info = data.get(seq) or {}
    font = data.get("font") or {}
    for level in ("lv0", "lv1"):
        matches = (info.get(level) or {}).get("match_list") or []
        for char in matches:
            if len(char) == 1:
                return char, font.get(char, "")
    # Not in Unicode: the composed outline zi.tools keeps under the sequence (as written, or its own spelling).
    for key in [seq, (info.get("lv1") or {}).get("id", ""), (info.get("lv0") or {}).get("id", "")]:
        if key and font.get(key):
            return "", font[key]
    return "", ""


def outline_svg(path: str) -> str:
    """zi.tools separates the closed outlines of one glyph with "|"; SVG needs each closed (Z) before the next M."""
    d = " ".join(part.strip() + " Z" for part in path.split("|") if part.strip())
    return ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 200 200" width="200" height="200">'
            f'<path d="{d}" fill="black" fill-rule="nonzero"/></svg>\n')


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--refresh", action="store_true", help="look every sequence up again")
    args = ap.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    map_path = OUT / "map.json"
    table = {} if args.refresh or not map_path.exists() else json.loads(map_path.read_text())
    # The hand-picked Wikimedia Commons pictures of overrides.IDS_IMAGES come first (they are PNGs in
    # static/ids_images/; glyphs.js turns a picture without transparency into ink by its darkness).
    sys.path.insert(0, str(ROOT))
    from yabai_search.overrides import IDS_IMAGES  # noqa: PLC0415

    for seq, url in IDS_IMAGES.items():
        table[seq] = {"file": "../ids_images/" + url.rsplit("/", 1)[-1], "char": table.get(seq, {}).get("char", ""),
                      "source": "commons"}
    todo = [s for s in all_sequences() if s not in table]
    print(f"{len(todo)} sequence(s) to look up ({len(table)} already in map.json)")
    for seq in todo:
        file = hashlib.sha1(seq.encode()).hexdigest()[:12] + ".svg"
        try:
            char, path = lookup(seq)
            if char:
                svg = get(f"https://glyphwiki.org/glyph/u{ord(char):x}.svg").decode()
                source = "glyphwiki"
            elif path:
                svg, source = outline_svg(path), "zi.tools"
            else:
                print(f"  {seq}: no picture (the browser composes it)")
                time.sleep(0.5)
                continue
        except Exception as error:  # network trouble: leave it for the next run
            print(f"  {seq}: {error}")
            time.sleep(1)
            continue
        (OUT / file).write_text(svg)
        table[seq] = {"file": file, "char": char, "source": source}
        print(f"  {seq} -> {char or '(not in Unicode)'} [{source}]")
        time.sleep(0.5)
    map_path.write_text(json.dumps(table, ensure_ascii=False, indent=1, sort_keys=True) + "\n")
    print(f"map.json: {len(table)} picture(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())

import runpy
import sqlite3
from pathlib import Path

from yabai_search import db

ROOT = Path(__file__).resolve().parents[1]


def test_build_combines_cedict_wiktionary_and_moe(monkeypatch, tmp_path):
    cedict = tmp_path / "cedict.sqlite"
    with sqlite3.connect(cedict) as connection:
        connection.execute("CREATE TABLE entries (id, traditional, simplified, pinyin, english_normalized)")
        connection.execute("INSERT INTO entries VALUES (1, '血', '血', 'xuè', 'blood; colloquial pr. [xie3]')")
        connection.execute("INSERT INTO entries VALUES (2, '主角', '主角', 'zhǔ jué', 'leading role')")
    wiki = tmp_path / "wiktionary.sqlite"
    with sqlite3.connect(wiki) as connection:
        connection.execute("CREATE TABLE readings (id, word, pinyin, pinyin_spaced, kind)")
        connection.execute("INSERT INTO readings VALUES (1, '血', 'xuě', '', 'mandarin')")
        connection.execute("INSERT INTO readings VALUES (2, '血', 'xuè', '', 'mandarin')")
        connection.execute("INSERT INTO readings VALUES (3, '主角', 'zhǔjuér', 'zhǔ ju ér', 'mandarin')")
    moe = tmp_path / "moe.sqlite"
    with sqlite3.connect(moe) as connection:
        connection.execute("CREATE TABLE moe (word, pinyin)")
        connection.execute("INSERT INTO moe VALUES ('主角', 'zhǔ jué')")
        connection.execute("CREATE TABLE alternate_readings (word, pinyin)")
        connection.execute("INSERT INTO alternate_readings VALUES ('主角', 'zhǔ jiǎo')")
    monkeypatch.setattr(db, "DB_PATH", cedict)
    monkeypatch.setattr(db, "WIKTIONARY_DB_PATH", wiki)
    monkeypatch.setattr(db, "MOE_DB_PATH", moe)
    builder = runpy.run_path(str(ROOT / "scripts/generate-indexes-optimizations/build_alternate_readings.py"))

    readings = builder["collect"]()

    assert list(readings["血"].values()) == ["xiě", "xuě"]
    assert set(readings["主角"].values()) == {"zhǔ jué", "zhǔ jiǎo", "zhǔ juér"}
    assert list(builder["cedict_notes"]("also pr. [yi1mo2-yi1yang4]")) == ["yī mó yī yàng"]

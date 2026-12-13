import runpy
import sqlite3
from pathlib import Path

import pytest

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
    # A "Taiwan pr." reading is searched with the Taiwan toggle only.
    assert list(builder["cedict_note_readings"]("trash; Taiwan pr. [le4 se4]; colloquial pr. [xie3]")) == [
        ("lè sè", True),
        ("xiě", False),
    ]


# The search tests below run on the real data (skipped when it is not built).
requires_alternate_readings = pytest.mark.skipif(
    not (db.ALTERNATE_READINGS_DB_PATH.exists() and db._alternate_readings_ok()),
    reason="alternate_readings.sqlite missing or stale",
)


def _first_words(data, count):
    return [entry["simplified"] for entry in data["results"][:count]]


# The page always sends its dictionary selection, which makes the server re-rank by category and tier
# (rank_by_category): the alternate reading must count there too, or 主角 drops to tier 3.
PAGE_PARAMS = [{}, {"merge": "1", "dicts": "cedict,wiktionary"}, {"merge": "1", "dicts": "ja_ai,jpwiktionary"}]


@requires_alternate_readings
@pytest.mark.parametrize("params", PAGE_PARAMS)
@pytest.mark.parametrize("query", ["zhujiao", "zhu'jiao", "zhu3jiao3", "ㄓㄨˇ ㄐㄧㄠˇ"])
def test_pinyin_search_matches_also_pronounced_readings(search, query, params):
    # 主角 is zhǔ jué, also pronounced zhǔ jiǎo: it is the most frequent word with that reading.
    assert _first_words(search(query, **params), 1) == ["主角"]


@requires_alternate_readings
@pytest.mark.parametrize("params", PAGE_PARAMS)
@pytest.mark.parametrize("taiwan", ["false", "true"])
def test_lese_finds_garbage_first_in_both_regions(search, params, taiwan):
    # 垃圾 lists lè sè under "Also pronounced", so it is shown in Mainland mode too and must rank first (most frequent).
    data = search("lese", taiwan=taiwan, **params)
    assert _first_words(data, 1) == ["垃圾"]
    if params:
        assert data["results"][0]["tier"] == 1


@requires_alternate_readings
def test_pinyin_search_alternate_reading_works_with_taiwan_toggle(search):
    assert _first_words(search("zhujiao", taiwan=1), 1) == ["主角"]


@requires_alternate_readings
def test_single_character_alternate_readings_rank_after_own_readings(search):
    # 決 (jué) lists the rare reading xuè: it must not push the real xue words down.
    words = _first_words(search("xue"), 7)
    assert words[:3] == ["学", "雪", "血"]
    assert "决" not in words


@requires_alternate_readings
def test_word_found_by_its_own_reading_shows_once(search):
    # 血 is xuè (own reading) and xiě (lists xuě as an alternate): "xue" shows only the xuè row.
    rows = [entry for entry in search("xue")["results"] if entry["simplified"] == "血"]
    assert [entry["pinyin"] for entry in rows] == ["xuè"]

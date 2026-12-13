"""Tests for pinyin, Bopomofo, tones, fuzzy matching and wildcards."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from yabai_search.pinyin import to_numeric, to_toneless

DATA = Path(__file__).resolve().parents[1] / "data"

pytestmark = pytest.mark.skipif(
    not (DATA / "dictionary-databases" / "cedict.sqlite").exists(), reason="CEDICT database not built"
)

requires_moe = pytest.mark.skipif(
    not (DATA / "dictionary-databases" / "moe-taiwan" / "moe.sqlite").exists(),
    reason="MOE database not built",
)


def _words(data):
    return [entry["simplified"] for entry in data["results"]]


def test_toneless_pinyin_matches_both_syllable_splits(search, find_result):
    """dangan matches both dan'gan (单干) and dang'an (档案)."""
    data = search("dangan")
    assert data["pinyin_match"] is True
    assert find_result(data, "档案") is not None
    assert find_result(data, "单干") is not None


def test_apostrophe_pins_syllable_boundaries(search, find_result):
    """dan'gan finds 单干 but not 档案; dang'an finds 档案."""
    dan_gan = search("dan'gan")
    assert find_result(dan_gan, "单干") is not None
    assert find_result(dan_gan, "档案") is None
    dang_an = search("dang'an")
    assert find_result(dang_an, "档案") is not None


def test_tone_number_restricts_first_syllable(search):
    """shi4shi requires tone 4 on the first syllable but any tone on the second."""
    data = search("shi4shi")
    assert len(data["results"]) >= 5
    for entry in data["results"][:5]:
        assert to_numeric(entry["pinyin"]).split()[0] == "shi4"


def test_tone_numbers_restrict_both_syllables(search):
    """shi4shi4 requires tone 4 on both syllables."""
    data = search("shi4shi4")
    assert len(data["results"]) >= 4
    for entry in data["results"][:4]:
        assert to_numeric(entry["pinyin"]) == "shi4 shi4"


def test_tone_number_on_second_syllable(search):
    """shi2shi4 has tone 2 then tone 4 and finds 時事 among the results."""
    data = search("shi2shi4")
    assert any(
        entry["simplified"] == "时事"
        and to_numeric(entry["pinyin"]) == "shi2 shi4"
        for entry in data["results"][:5]
    )


def test_tone_five_matches_neutral_tone(search):
    """Tone 5 matches a neutral-tone syllable (试试)."""
    data = search("shi4shi5")
    assert data["results"][0]["simplified"] == "试试"
    assert to_numeric(data["results"][0]["pinyin"]) == "shi4 shi5"


def test_tonal_query_with_no_matches_offers_fuzzy(search):
    """A tonal query that finds nothing still offers tone-insensitive results."""
    data = search("dang4gan4")
    assert data["results"] == []
    assert data["total"] >= len(data["fuzzy"])
    assert data["total"] > 0
    assert data["fuzzy"]
    assert all("danggan" in to_toneless(entry["pinyin"]) for entry in data["fuzzy"])


def test_tonal_query_with_matches_also_offers_fuzzy(search):
    """Fuzzy rows are placed after the official rows, on the last page."""
    first = search("shi4shi")
    assert first["results"]
    assert first["fuzzy"] == []
    last_offset = ((first["total"] - 1) // 25) * 25
    last = search("shi4shi", offset=last_offset)
    assert last["total"] == first["total"]
    assert last["fuzzy"]
    assert len(last["results"]) + len(last["fuzzy"]) <= 25
    result_keys = {
        (entry["traditional"], entry["simplified"]) for entry in first["results"]
    }
    fuzzy_keys = {
        (entry["traditional"], entry["simplified"]) for entry in last["fuzzy"]
    }
    assert result_keys.isdisjoint(fuzzy_keys)


def test_tone_insensitive_fuzzy_contains_both_split_words(search, find_result):
    """dan4gan4 finds no tonal match but both 档案 and 单干 in fuzzy."""
    data = search("dan4gan4")
    assert data["results"] == []
    assert find_result(data, "档案", section="fuzzy") is not None
    assert find_result(data, "单干", section="fuzzy") is not None


def test_bopomofo_matches_tonal_pinyin(search):
    """Bopomofo is converted to numeric pinyin and follows the same ranking."""
    dan_gan = search("ㄉㄢㄍㄢˋ")
    assert dan_gan["pinyin_match"] is True
    assert dan_gan["results"][0]["simplified"] == "单干"
    dang_an = search("ㄉㄤˋㄢˋ")
    assert dang_an["results"][0]["simplified"] == "档案"


def test_bopomofo_spaces_do_not_change_results(search):
    """Whitespace between Bopomofo syllables is optional."""
    compact = search("ㄉㄢㄍㄢˋ")
    spaced = search("ㄉㄢ ㄍㄢˋ")
    assert compact["total"] == spaced["total"]
    assert _words(compact) == _words(spaced)


def test_pinyin_wildcard_prefix(search):
    """A latin wildcard matches toneless readings from the start."""
    data = search("shi*")
    assert data["pinyin_match"] is True
    assert data["results"]
    assert all(to_toneless(entry["pinyin"]).startswith("shi") for entry in data["results"])


def test_pinyin_wildcard_contains(search, find_result):
    """*xinu* matches readings containing xinu anywhere."""
    data = search("*xinu*")
    assert data["pinyin_match"] is True
    assert find_result(data, "喜怒哀乐") is not None
    assert all("xinu" in to_toneless(entry["pinyin"]) for entry in data["results"])


def test_chinese_wildcard_suffix(search):
    """*字 matches headwords ending with 字, exact 字 first."""
    data = search("*字", dicts="cedict,wiktionary")
    assert data["total"] > 50
    assert data["results"][0]["simplified"] == "字"
    from yabai_search import db
    tiers = [db._wildcard_tier([e["simplified"], e["traditional"]], "*字") for e in data["results"]]
    assert tiers == sorted(tiers)


def test_chinese_wildcard_prefix(search):
    """字* matches headwords starting with 字, exact 字 first."""
    data = search("字*", dicts="cedict,wiktionary")
    assert data["total"] > 50
    assert data["results"][0]["simplified"] == "字"
    from yabai_search import db
    tiers = [db._wildcard_tier([e["simplified"], e["traditional"]], "字*") for e in data["results"]]
    assert tiers == sorted(tiers)


def test_wildcard_handles_traditional_and_simplified_queries(search):
    """A traditional wildcard is converted to simplified before matching."""
    traditional = search("*檔", dicts="cedict,wiktionary")
    simplified = search("*档", dicts="cedict,wiktionary")
    assert traditional["total"] == simplified["total"]
    assert _words(traditional) == _words(simplified)


def test_annotate_normalizes_variant_characters(client):
    """A mixed-script spelling like 什麽 (麽 U+9EBD, not 麼) still gets a reading."""
    response = client.post("/api/annotate", json={"text": "什麽"})
    assert response.status_code == 200
    tokens = response.json()["tokens"]
    assert tokens[0]["text"] == "什麽"
    assert tokens[0]["entries"]
    assert tokens[0]["entries"][0]["pinyin"] == "shén me"


@pytest.mark.parametrize(
    "text, digits, reading",
    [("後來沉潛了3年", "3", "sān"), ("等了20分鐘", "20", "èr shí"), ("我有３個蘋果", "３", "sān")],
)
def test_annotate_looks_up_digits_as_chinese_numerals(client, text, digits, reading):
    """A number in digits is no headword: the parser looks it up as Chinese numerals (3 -> 三, 20 -> 二十),
    keeping the digits as the shown text."""
    response = client.post("/api/annotate", json={"text": text})
    assert response.status_code == 200
    token = next(token for token in response.json()["tokens"] if token["text"] == digits)
    assert token["entries"]
    assert token["entries"][0]["pinyin"] == reading


@requires_moe
def test_annotate_keeps_a_traditional_headword_together(client):
    """A traditional-only dictionary entry is not split in simplified input.

    MOE lists 縮頭縮腦. The space sends the simplified query to /api/annotate,
    so the segmenter must know that entry and convert it to 缩头缩脑.
    """
    response = client.post("/api/annotate", json={"text": "it's 缩头缩脑"})
    assert response.status_code == 200
    tokens = response.json()["tokens"]
    assert any(token["text"] == "缩头缩脑" for token in tokens)


def test_annotate_caches_the_text(client):
    """The parse endpoint caches repeated text."""
    text = "缓存命中测试短语甲乙丙丁戊己庚辛壬癸"

    first = client.post("/api/annotate", json={"text": text})
    assert first.status_code == 200
    debug = json.loads(first.headers["x-yabai-debug"])
    assert debug["chars"] == len(text)
    assert debug["tokens"] > 0
    assert debug["cache_hit"] is False

    second = client.post("/api/annotate", json={"text": text})
    assert second.status_code == 200
    assert json.loads(second.headers["x-yabai-debug"])["cache_hit"] is True


def test_annotate_entries_only_carry_renderer_fields(client):
    """The parser gets readings for tokens, not whole decorated entries."""
    response = client.post("/api/annotate", json={"text": "发展中国家"})
    entries = [entry for token in response.json()["tokens"] for entry in token["entries"]]
    assert entries
    expected = {
        "simplified",
        "traditional",
        "pinyin",
        "pinyin_taiwan",
        "pinyin_no_tone",
        "pinyin_label",
        "ids_images",
    }
    for entry in entries:
        # slim_entry omits fields that are empty, so this is a subset.
        assert set(entry) <= expected
        assert entry.get("pinyin")

"""The headword under the Simplified/Both/Traditional and Mainland/Both/Taiwan switches.

Runs the real headVariants() and variantGroupReading() of static/app.js in Node: every combination of the two
three-way switches, on a word whose forms and readings both differ (素质 sùzhì / 素質 sùzhí), one that differs only in
reading (消息), one only in form (国), and one that does not differ at all (的).
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
APP_JS = ROOT / "yabai_search" / "static" / "app.js"


def run_js(body: str) -> dict:
    if shutil.which("node") is None:
        pytest.skip("node is not installed")
    source = APP_JS.read_text(encoding="utf-8")
    start = source.index("function headVariants(entry) {")
    end = source.index("// When \"(漢)\" wraps onto its own line")
    script = f"""
const state = {{script: "simplified", taiwan: false, scriptBoth: false, regionBoth: false}};
{source[start:end]}
const entries = {{
  both: {{simplified: "素质", traditional: "素質", pinyin: "sù zhì", pinyin_taiwan: "sù zhí"}},
  reading: {{simplified: "消息", traditional: "消息", pinyin: "xiāo xi", pinyin_taiwan: "xiāo xí"}},
  form: {{simplified: "国", traditional: "國", pinyin: "guó", pinyin_taiwan: null}},
  same: {{simplified: "的", traditional: "的", pinyin: "de", pinyin_taiwan: null}},
}};
const show = (entry, script, region) => {{
  state.scriptBoth = script === "both";
  state.script = script === "traditional" ? "traditional" : "simplified";
  state.regionBoth = region === "both";
  state.taiwan = region === "taiwan";
  return headVariants(entry).map((v) => v.form + " " + v.reading).join(" | ");
}};
const out = {{}};
{body}
console.log(JSON.stringify(out));
"""
    result = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_single_choices_show_one_form_and_one_reading():
    out = run_js(
        """
        out.sc = show(entries.both, "simplified", "mainland");
        out.tc = show(entries.both, "traditional", "mainland");
        out.st = show(entries.both, "simplified", "taiwan");
        out.tt = show(entries.both, "traditional", "taiwan");
        """
    )
    assert out == {
        "sc": "素质 sù zhì",
        "tc": "素質 sù zhì",
        "st": "素质 sù zhí",
        "tt": "素質 sù zhí",
    }


def test_both_forms_and_both_readings_pair_up():
    """Simplified with the Mainland reading, then the traditional form with the Taiwan one."""
    out = run_js('out.both = show(entries.both, "both", "both");')
    assert out["both"] == "素质 sù zhì | 素質 sù zhí"


def test_one_switch_on_both_repeats_the_other_side():
    out = run_js(
        """
        out.forms = show(entries.both, "both", "mainland");
        out.forms_tw = show(entries.both, "both", "taiwan");
        out.readings = show(entries.both, "simplified", "both");
        out.readings_t = show(entries.both, "traditional", "both");
        """
    )
    assert out["forms"] == "素质 sù zhì | 素質 sù zhì"
    assert out["forms_tw"] == "素质 sù zhí | 素質 sù zhí"
    assert out["readings"] == "素质 sù zhì | 素质 sù zhí"
    assert out["readings_t"] == "素質 sù zhì | 素質 sù zhí"


def test_a_pair_that_repeats_the_first_shows_once():
    out = run_js(
        """
        out.same = show(entries.same, "both", "both");
        out.form_only = show(entries.form, "both", "both");
        out.reading_only = show(entries.reading, "both", "both");
        out.reading_simplified = show(entries.reading, "simplified", "both");
        out.form_same_reading = show(entries.form, "simplified", "both");
        """
    )
    assert out["same"] == "的 de"
    assert out["form_only"] == "国 guó | 國 guó"
    assert out["reading_only"] == "消息 xiāo xi | 消息 xiāo xí"
    assert out["reading_simplified"] == "消息 xiāo xi | 消息 xiāo xí"
    assert out["form_same_reading"] == "国 guó"


def test_a_dialect_reading_keeps_its_single_form():
    out = run_js(
        """
        state.scriptBoth = true; state.regionBoth = true;
        out.dialect = headVariants({...entries.both, pinyin_label: "Wu"}).length;
        out.pictures = headVariants({...entries.both, ids_images: ["x.gif"]}).length;
        """
    )
    assert out == {"dialect": 1, "pictures": 1}


def test_the_copy_reading_of_a_group_follows_its_variant():
    out = run_js(
        """
        const group = {pinyin: "zhǎng", pinyin_taiwan: "zhǎng"};
        out.mainland = variantGroupReading({pinyin: "sù zhì", pinyin_taiwan: "sù zhí"}, {region: "mainland", reading: "x"});
        out.taiwan = variantGroupReading({pinyin: "sù zhì", pinyin_taiwan: "sù zhí"}, {region: "taiwan", reading: "x"});
        out.taiwan_same = variantGroupReading({pinyin: "guó", pinyin_taiwan: null}, {region: "taiwan", reading: "x"});
        """
    )
    assert out == {"mainland": "sù zhì", "taiwan": "sù zhí", "taiwan_same": "guó"}


def test_the_switches_have_three_choices_in_the_page():
    html = (ROOT / "yabai_search" / "templates" / "index.html").read_text(encoding="utf-8")
    for choice in ("simplified", "both", "traditional"):
        assert f'data-script="{choice}"' in html
    for choice in ("china", "both", "taiwan"):
        assert f'data-region="{choice}"' in html
    assert "汉 (漢)" in html and "Taiwanese" in html
    # The Mainland flag sits over the Taiwan one (it comes later in the markup): China top left, Taiwan bottom right.
    assert html.index("flag flag-tw") < html.index("flag flag-cn")
    css = (ROOT / "yabai_search" / "static" / "style.css").read_text(encoding="utf-8")
    cn = css[css.index(".flag-stack .flag-cn {") :]
    cn = cn[: cn.index("}")]
    tw = css[css.index(".flag-stack .flag-tw {") :]
    tw = tw[: tw.index("}")]
    assert "top:" in cn and "left: 0;" in cn and "right:" not in cn
    assert "bottom:" in tw and "right: 0;" in tw and "left:" not in tw
    # The earlier Display Both Forms button is gone.
    assert "both-forms-button" not in html and "Display Both Forms" not in html


def test_the_second_form_and_its_brackets_wrap_as_one_unit():
    """"(漢)" must not split: the "(" stays with the form and the ")" never wraps alone onto a line."""
    js = APP_JS.read_text(encoding="utf-8")
    assert 'wrap.className = "variant-wrap";' in js
    assert 'wrap.append(paren("("), form, paren(")"));' in js
    css = (ROOT / "yabai_search" / "static" / "style.css").read_text(encoding="utf-8")
    block = css[css.index(".variant-wrap {") :]
    block = block[: block.index("}")]
    assert "display: inline-block;" in block and "white-space: nowrap;" in block


def test_a_wrapped_second_form_hangs_its_bracket_so_both_forms_line_up():
    """On a line of its own the "(" hangs one character to the left; the box keeps room so it is not clipped."""
    js = APP_JS.read_text(encoding="utf-8")
    body = js[js.index("function alignWrappedVariants() {") : js.index("function scheduleAlignVariants() {")]
    assert 'wrap.classList.toggle("wrapped", flags[index])' in body
    assert 'wrap.parentElement.classList.toggle("hangs-bracket", flags[index])' in body
    # Measured with the class off (the natural layout), then set.
    assert body.index('classList.remove("wrapped")') < body.index("getBoundingClientRect")
    assert "MutationObserver(scheduleAlignVariants)" in js and 'addEventListener("resize", scheduleAlignVariants)' in js
    css = (ROOT / "yabai_search" / "static" / "style.css").read_text(encoding="utf-8")
    hang = css[css.index(".variant-wrap.wrapped > .variant-paren:first-child {") :]
    hang = hang[: hang.index("}")]
    assert "position: absolute;" in hang and "right: 100%;" in hang
    room = css[css.index(".hanzi.hangs-bracket {") :]
    room = room[: room.index("}")]
    assert "padding-left: .6em;" in room and "margin-left: -.6em;" in room


def test_a_form_that_hangs_its_bracket_always_starts_a_line():
    """Hanging the "(" frees its width, which must not let the form slip back onto the first line over its neighbour."""
    css = (ROOT / "yabai_search" / "static" / "style.css").read_text(encoding="utf-8")
    block = css[css.index(".variant-wrap.wrapped {") :]
    block = block[: block.index("}")]
    assert "display: block;" in block

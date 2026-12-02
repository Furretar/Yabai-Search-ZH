"""Turn a word list into an Anki package (.apkg), standard library only.

The page sends the cards it already built (POST /api/wordlist/apkg: {"name": list name, "cards": [{"simplified",
"traditional", "pinyin", "definition"}]}, the definition as HTML); nothing is stored. An .apkg is a ZIP holding
"collection.anki2" (an SQLite database in Anki's schema version 11, which every Anki version imports) and "media"
(a JSON map of media files, empty here). The note type "Yabai Search" has the fields Simplified, Traditional, Pinyin
and Definition, and one card: the word on the front, reading and definition on the back. The deck is named after
the list. Note and model ids come from the list name, so importing the same list again updates its notes instead
of adding copies (Anki matches notes by guid).
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import sqlite3
import tempfile
import time
import urllib.parse
import zipfile
from pathlib import Path

from django.http import HttpResponse, HttpResponseBadRequest
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

MAX_CARDS = 20_000
FIELDS = ["Simplified", "Traditional", "Pinyin", "Definition"]
FRONT = '<div class="word">{{Simplified}}</div>'
BACK = (
    '{{FrontSide}}<hr id="answer"><div class="reading">{{Pinyin}}</div>'
    '{{#Traditional}}<div class="trad">{{Traditional}}</div>{{/Traditional}}<div class="def">{{Definition}}</div>'
)
CSS = (
    ".card{font-family:sans-serif;font-size:20px;text-align:center;color:black;background:white}"
    ".word{font-size:48px}.reading{font-size:24px;color:#c0392b}.trad{font-size:28px;color:#666}"
    ".def{text-align:left;margin-top:12px}"
)

SCHEMA = """
CREATE TABLE col (id integer primary key, crt integer not null, mod integer not null, scm integer not null,
    ver integer not null, dty integer not null, usn integer not null, ls integer not null, conf text not null,
    models text not null, decks text not null, dconf text not null, tags text not null);
CREATE TABLE notes (id integer primary key, guid text not null, mid integer not null, mod integer not null,
    usn integer not null, tags text not null, flds text not null, sfld integer not null, csum integer not null,
    flags integer not null, data text not null);
CREATE TABLE cards (id integer primary key, nid integer not null, did integer not null, ord integer not null,
    mod integer not null, usn integer not null, type integer not null, queue integer not null, due integer not null,
    ivl integer not null, factor integer not null, reps integer not null, lapses integer not null, left integer not null,
    odue integer not null, odid integer not null, flags integer not null, data text not null);
CREATE TABLE revlog (id integer primary key, cid integer not null, usn integer not null, ease integer not null,
    ivl integer not null, lastIvl integer not null, factor integer not null, time integer not null, type integer not null);
CREATE TABLE graves (usn integer not null, oid integer not null, type integer not null);
CREATE INDEX ix_notes_usn on notes (usn);
CREATE INDEX ix_cards_usn on cards (usn);
CREATE INDEX ix_revlog_usn on revlog (usn);
CREATE INDEX ix_cards_nid on cards (nid);
CREATE INDEX ix_cards_sched on cards (did, queue, due);
CREATE INDEX ix_revlog_cid on revlog (cid);
CREATE INDEX ix_notes_csum on notes (csum);
"""


def _stable_id(*parts: str) -> int:
    """A positive 52-bit id from text (Anki ids are millisecond-like integers; any unique value works)."""
    return int(hashlib.sha1("\x1f".join(parts).encode()).hexdigest()[:13], 16)


def _checksum(text: str) -> int:
    plain = re.sub(r"<[^>]+>", "", text).strip()
    return int(hashlib.sha1(plain.encode()).hexdigest()[:8], 16)


def _deck_options() -> dict:
    """Anki's default deck options (an import keeps the user's own when they already exist)."""
    return {"1": {
        "id": 1, "name": "Default", "mod": 0, "usn": 0, "maxTaken": 60, "autoplay": True, "timer": 0,
        "replayq": True, "dyn": False,
        "new": {"bury": True, "delays": [1, 10], "initialFactor": 2500, "ints": [1, 4, 7], "order": 1, "perDay": 20,
                "separate": True},
        "lapse": {"delays": [10], "leechAction": 0, "leechFails": 8, "minInt": 1, "mult": 0},
        "rev": {"bury": True, "ease4": 1.3, "fuzz": 0.05, "ivlFct": 1, "maxIvl": 36500, "minSpace": 1, "perDay": 100},
    }}


def build_apkg(name: str, cards: list[dict]) -> bytes:
    now = int(time.time())
    model_id = _stable_id("yabai-model-v1")
    deck_id = _stable_id("yabai-deck", name)
    deck = {
        "id": deck_id, "name": name, "mod": now, "usn": -1, "desc": "Exported from Yabai Search", "dyn": 0,
        "collapsed": False, "newToday": [0, 0], "revToday": [0, 0], "lrnToday": [0, 0], "timeToday": [0, 0],
        "conf": 1, "extendNew": 10, "extendRev": 50,
    }
    default_deck = dict(deck, id=1, name="Default", desc="")
    model = {
        "id": model_id, "name": "Yabai Search", "type": 0, "mod": now, "usn": -1, "sortf": 0, "did": deck_id,
        "tmpls": [{"name": "Card 1", "ord": 0, "qfmt": FRONT, "afmt": BACK, "did": None, "bqfmt": "", "bafmt": ""}],
        "flds": [{"name": field, "ord": i, "sticky": False, "rtl": False, "font": "Arial", "size": 20, "media": []}
                 for i, field in enumerate(FIELDS)],
        "css": CSS, "latexPre": "", "latexPost": "", "tags": [], "vers": [], "req": [[0, "any", [0]]],
    }
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "collection.anki2"
        connection = sqlite3.connect(path)
        try:
            connection.executescript(SCHEMA)
            connection.execute(
                "INSERT INTO col VALUES (1, ?, ?, ?, 11, 0, 0, 0, ?, ?, ?, ?, '{}')",
                (now, now * 1000, now * 1000, json.dumps({"nextPos": 1, "curModel": str(model_id)}),
                 json.dumps({str(model_id): model}), json.dumps({"1": default_deck, str(deck_id): deck}),
                 json.dumps(_deck_options())),
            )
            for position, card in enumerate(cards):
                fields = [str(card.get(key) or "") for key in ("simplified", "traditional", "pinyin", "definition")]
                note_id = _stable_id("yabai-note", name, fields[0], fields[1])
                guid = hashlib.sha1(f"yabai:{name}:{fields[0]}:{fields[1]}".encode()).hexdigest()[:20]
                connection.execute(
                    "INSERT OR REPLACE INTO notes VALUES (?, ?, ?, ?, -1, '', ?, ?, ?, 0, '')",
                    (note_id, guid, model_id, now, "\x1f".join(fields), fields[0], _checksum(fields[0])),
                )
                connection.execute(
                    "INSERT OR REPLACE INTO cards VALUES (?, ?, ?, 0, ?, -1, 0, 0, ?, 0, 0, 0, 0, 0, 0, 0, 0, '')",
                    (_stable_id("yabai-card", str(note_id)), note_id, deck_id, now, position + 1),
                )
            connection.commit()
        finally:
            connection.close()
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.write(path, "collection.anki2")
            archive.writestr("media", "{}")
        return out.getvalue()


@csrf_exempt  # changes nothing on the server: it only turns the posted cards into a file
@require_POST
def apkg(request):
    try:
        data = json.loads(request.body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return HttpResponseBadRequest("Send JSON.")
    if not isinstance(data, dict) or not isinstance(data.get("cards"), list):
        return HttpResponseBadRequest("Send {name, cards}.")
    cards = [card for card in data["cards"][:MAX_CARDS] if isinstance(card, dict)]
    name = re.sub(r"[\x00-\x1f]", "", str(data.get("name") or "Word list")).strip()[:100] or "Word list"
    body = build_apkg(name, cards)
    filename = re.sub(r'[\\/:*?"<>|]', "_", name) + ".apkg"
    response = HttpResponse(body, content_type="application/octet-stream")
    response["Content-Disposition"] = f"attachment; filename*=UTF-8''{urllib.parse.quote(filename)}"
    return response

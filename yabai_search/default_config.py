"""Every default of the website, in one place: which dictionaries and which display settings.

Edit the values here, not in the page's scripts or the views. The server reads them for the
search API's defaults, and the page receives both tables (JSON in the page) and uses them for
a first visit and for any setting the visitor has not saved. Importing this module is cheap and
Python caches it, so the values are read from memory at runtime - no per-request disk access.
"""

# default dictionaries for each language code
DEFAULTS: dict[str, list[str]] = {
    "EN": ["cedict", "wiktionary", "unihan"],
    "ZH": ["zhwiktionary", "baidu"],
    "TW": ["moe", "moe_revised"],
    "JP": ["jpwiktionary", "ja_ai"],
}

# default settings for a new user
SETTINGS: dict[str, object] = {
    "lang": "EN",  # default language english
    "script": "simplified",  # default script simplified
    "phonetic": "pinyin",  # default readings in pinyin
    "taiwan": False,  # default dialect is mainland
    "tone_coloring": True,  # show tone colors 
    "custom_dicts": False,  # custom dicts off
    "script_both": False, 
    "region_both": False, 
    "compact": False,  # one definition per language
    "auto_clipboard": False,  # search whatever is copied
}

# The same settings under the names the page's scripts use (state.toneColoring, ...).
PAGE_SETTINGS: dict[str, object] = {
    "lang": SETTINGS["lang"],
    "script": SETTINGS["script"],
    "phonetic": SETTINGS["phonetic"],
    "taiwan": SETTINGS["taiwan"],
    "toneColoring": SETTINGS["tone_coloring"],
    "customDicts": SETTINGS["custom_dicts"],
    "scriptBoth": SETTINGS["script_both"],
    "regionBoth": SETTINGS["region_both"],
    "compact": SETTINGS["compact"],
    "autoClipboard": SETTINGS["auto_clipboard"],
}

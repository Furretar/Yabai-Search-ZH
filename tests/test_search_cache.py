"""Contracts for cacheable search responses and the client fetch plan."""

from __future__ import annotations

import re
import threading
import time
from pathlib import Path

import pytest

from yabai_search import db

DATA = Path(__file__).resolve().parents[1] / "data"
APP_JS = Path(__file__).resolve().parents[1] / "yabai_search" / "static" / "app.js"

pytestmark = pytest.mark.skipif(
    not (DATA / "dictionary-databases" / "cedict.sqlite").exists(), reason="CEDICT database not built"
)


def test_data_version_is_a_short_stable_fingerprint():
    """The data version is a 10-character hex fingerprint of the data files."""
    first = db.data_version()
    assert re.fullmatch(r"[0-9a-f]{10}", first)
    assert db.data_version() == first


def test_search_version_is_data_plus_code_fingerprint():
    """The version is stable across restarts but changes with code or flags."""
    from yabai_search import services as app_main

    first = app_main.search_version()
    assert re.fullmatch(r"[0-9a-f]{10}-[0-9a-f]{8}", first)
    assert app_main.search_version() == first


def test_code_fingerprint_tracks_files_and_env(tmp_path, monkeypatch):
    """Editing a module or a result-affecting flag changes the fingerprint."""
    from yabai_search import services as app_main

    module = tmp_path / "search.py"
    module.write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setattr(app_main, "BASE", tmp_path)
    monkeypatch.delenv("YABAI_UNCAPPED", raising=False)
    base = app_main._code_fingerprint()
    assert app_main._code_fingerprint() == base

    module.write_text("x = 2\n", encoding="utf-8")
    assert app_main._code_fingerprint() != base

    monkeypatch.setenv("YABAI_UNCAPPED", "0")
    assert app_main._code_fingerprint() != base


def test_page_groups_copy_does_not_mutate_cached_rows():
    """Paging a cached list must not add `group` to the cached rows."""
    from yabai_search import services as app_main

    rows = [
        {"simplified": "了", "traditional": "了"},
        {"simplified": "了", "traditional": "瞭"},
    ]
    page, total = app_main._page_groups_copy(rows, 0, 25)
    assert total == 1
    assert [row["traditional"] for row in page] == ["了", "瞭"]
    assert all("group" in row for row in page)
    assert all("group" not in row for row in rows)


def test_rank_cache_single_flight(monkeypatch):
    """Eight threads asking for the same key compute it exactly once."""
    from yabai_search import services as app_main

    monkeypatch.setattr(app_main, "_RANK_CACHE_MAX_ROWS", 1000)
    monkeypatch.setattr(app_main, "_RANK_CACHE_STORE_ROWS", 500)
    app_main._rank_cache.clear()
    app_main._rank_cache_events.clear()
    calls = []
    lock = threading.Lock()

    def compute():
        with lock:
            calls.append(1)
        time.sleep(0.05)
        return ([{"simplified": "水"}], [], False, False, {}, {})

    statuses = []

    def worker():
        _state, status = app_main._rank_cache_get_or_compute(
            ("single-flight",), compute
        )
        statuses.append(status)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(calls) == 1
    assert statuses.count("miss") == 1
    assert statuses.count("hit") == 7


def test_rank_cache_skips_oversized_lists(monkeypatch):
    """A list larger than half the budget is returned but not stored."""
    from yabai_search import services as app_main

    monkeypatch.setattr(app_main, "_RANK_CACHE_MAX_ROWS", 10)
    monkeypatch.setattr(app_main, "_RANK_CACHE_STORE_ROWS", 5)
    app_main._rank_cache.clear()
    big = ([{"i": i} for i in range(6)], [], False, False, {}, {})
    state, status = app_main._rank_cache_get_or_compute(("big",), lambda: big)
    assert status == "miss"
    assert state is big
    assert ("big",) not in app_main._rank_cache


def test_rank_cache_evicts_least_recently_used(monkeypatch):
    """The row budget, not the entry count, decides what is evicted."""
    from yabai_search import services as app_main

    monkeypatch.setattr(app_main, "_RANK_CACHE_MAX_ROWS", 6)
    monkeypatch.setattr(app_main, "_RANK_CACHE_STORE_ROWS", 6)
    app_main._rank_cache.clear()
    for key in ("a", "b", "c"):
        value = ([{"i": 0}, {"i": 1}], [], False, False, {}, {})
        app_main._rank_cache_get_or_compute((key,), lambda value=value: value)
    assert list(app_main._rank_cache) == [("a",), ("b",), ("c",)]
    evicted = ([{"i": 0}, {"i": 1}], [], False, False, {}, {})
    app_main._rank_cache_get_or_compute(("d",), lambda: evicted)
    assert list(app_main._rank_cache) == [("b",), ("c",), ("d",)]


def test_search_results_are_identical_with_the_rank_cache_off(client, monkeypatch):
    """Turning the cache off changes timing only, never the rows."""
    from yabai_search import services as app_main

    app_main._rank_cache.clear()
    on = client.get(
        "/api/search", params={"q": "water", "limit": 25, "offset": 0}
    ).json()
    monkeypatch.setattr(app_main, "_RANK_CACHE_ENABLED", False)
    off = client.get(
        "/api/search", params={"q": "water", "limit": 25, "offset": 0}
    ).json()
    for key in ("results", "fuzzy", "total", "pinyin_match", "english_match"):
        assert on[key] == off[key]


def test_wildcard_results_are_identical_with_the_rank_cache_off(
    client, monkeypatch
):
    """The Chinese-wildcard cache also changes timing only."""
    from yabai_search import services as app_main

    app_main._rank_cache.clear()
    params = {"q": "?后", "limit": 25, "offset": 0}
    on = client.get("/api/search", params=params).json()
    monkeypatch.setattr(app_main, "_RANK_CACHE_ENABLED", False)
    off = client.get("/api/search", params=params).json()
    for key in ("results", "fuzzy", "total", "pinyin_match"):
        assert on[key] == off[key]


def test_search_api_is_cacheable_only_with_a_data_version(client):
    """A `dv` request may be cached; the same request without it may not."""
    response = client.get("/api/search", params={"q": "档案", "limit": 25, "dv": "test"})
    assert response.status_code == 200
    assert response.headers["cache-control"].startswith("public, max-age=86400")

    plain = client.get("/api/search", params={"q": "档案", "limit": 25})
    assert plain.status_code == 200
    assert "public" not in plain.headers.get("cache-control", "")


def test_errors_and_html_are_never_publicly_cached(client):
    """Validation errors and HTML pages stay out of shared caches."""
    bad = client.get("/api/search", params={"q": "档案", "limit": 0, "dv": "x"})
    assert bad.status_code == 422
    assert "public" not in bad.headers.get("cache-control", "")

    home = client.get("/")
    assert home.headers["cache-control"].startswith("no-store")
    assert 'name="data-version"' in home.text


def test_frontend_uses_the_data_version_and_parallel_tiers():
    """app.js reads the version, skips wasted tiers, and starts both together."""
    source = APP_JS.read_text(encoding="utf-8")
    assert 'meta[name="data-version"]' in source
    assert "DATA_VERSION" in source
    # One helper owns both tiers, and wildcard queries are detected client-side.
    assert "function fetchSearchPart(" in source
    assert "function completeInOneResponse(" in source
    # First page: the complete tier starts before the fast tier is awaited.
    assert 'fullPromise = fetchSearchPart("full", url);' in source
    # Three pages are warmed on each side of the current page.
    assert "const PREFETCH_RADIUS = 3;" in source
    assert "function prefetchAround(" in source


def test_a_repeated_page_is_answered_from_the_finished_response(client):
    """The second identical request returns the stored bytes; another page or data version does not."""
    from yabai_search import services

    services.response_cache_clear()
    url = "/api/search?q=%E4%BD%A0%E5%A5%BD&dicts=cedict&lang=EN"
    first = client.get(url)
    assert first.status_code == 200 and "X-Response-Cache" not in first.headers
    second = client.get(url)
    assert second.headers["X-Response-Cache"] == "hit"
    assert second.content == first.content
    assert "Server-Timing" in second.headers
    assert "X-Response-Cache" not in client.get(url + "&offset=25").headers
    # A new data or code version never reuses an old answer.
    old = services.search_version
    try:
        services.search_version = lambda: "other-version"
        assert "X-Response-Cache" not in client.get(url).headers
    finally:
        services.search_version = old
    services.response_cache_clear()


def test_a_slow_ranked_list_is_kept_on_disk_and_read_back(tmp_path, monkeypatch):
    """A slow search is stored under its exact key; a restart reads it instead of computing it."""
    from yabai_search import expensive_search_cache as result_cache, services

    monkeypatch.setattr(result_cache, "MAX_BYTES", 64 * 1024 * 1024)
    monkeypatch.setattr(result_cache, "MIN_SECONDS", 0.0)
    result_cache.reset_for_tests(local=tmp_path / "local.sqlite", shipped=tmp_path / "shipped.sqlite")
    try:
        key = ("zhi", False, ("cedict",), 25, "version-a")
        value = ([{"simplified": "之", "pinyin": "zhī"}], [], True, False)
        calls = []

        def compute():
            calls.append(1)
            return value

        with services._rank_cache_lock:
            services._rank_cache.clear()
        assert services._rank_cache_get_or_compute(key, compute) == (value, "miss")
        with services._rank_cache_lock:
            services._rank_cache.clear()  # a restart: memory is empty, the disk is not
        assert services._rank_cache_get_or_compute(key, compute) == (value, "disk")
        assert len(calls) == 1
        # Another data or code version is another key.
        other = (*key[:4], "version-b")
        assert services._rank_cache_get_or_compute(other, compute)[1] == "miss"
        # A quick search is not written.
        monkeypatch.setattr(result_cache, "MIN_SECONDS", 60.0)
        result_cache.put(("quick",), value, 0.01)
        assert result_cache.get(("quick",)) is None
    finally:
        with services._rank_cache_lock:
            services._rank_cache.clear()
        result_cache.reset_for_tests(
            local=result_cache.ROOT / "deploy" / "run" / "result_cache.sqlite",
            shipped=result_cache.ROOT / "data" / "generated-indexes-optimizations" / "result_cache.sqlite",
        )


def test_the_local_result_cache_stays_under_its_size_cap(tmp_path, monkeypatch):
    from yabai_search import expensive_search_cache as result_cache

    monkeypatch.setattr(result_cache, "MAX_BYTES", 40_000)
    monkeypatch.setattr(result_cache, "MIN_SECONDS", 0.0)
    result_cache.reset_for_tests(local=tmp_path / "local.sqlite", shipped=tmp_path / "none.sqlite")
    try:
        import os

        for i in range(12):
            result_cache.put((f"q{i}",), os.urandom(6000), 1.0)  # incompressible, about 6 KB each
        total = result_cache._open_local().execute("SELECT SUM(size) FROM results").fetchone()[0]
        assert total <= 40_000
        assert result_cache.get(("q11",)) is not None  # the newest survive
        assert result_cache.get(("q0",)) is None
    finally:
        result_cache.reset_for_tests(
            local=result_cache.ROOT / "deploy" / "run" / "result_cache.sqlite",
            shipped=result_cache.ROOT / "data" / "generated-indexes-optimizations" / "result_cache.sqlite",
        )


def test_the_prebuilt_result_cache_ranks_the_queries_by_how_searched_they_are():
    """The build keeps the most searched searches when the size budget cuts the file.

    A character is ranked by its corpus frequency and a pinyin syllable by the most common
    character that has it, so the common queries come first and the budget keeps them.
    """
    import importlib.util
    from pathlib import Path

    script = (
        Path(__file__).resolve().parents[1]
        / "scripts" / "generate-indexes-optimizations" / "build_result_cache.py"
    )
    spec = importlib.util.spec_from_file_location("build_result_cache", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    ranked = dict(module.queries(3000))
    assert ranked, "no queries to prebuild"
    # The everyday characters and their syllables are near the front.
    for common in ("的", "在", "是", "我", "有", "和", "de", "shi"):
        assert common in ranked, common
        assert ranked[common] < 200, f"{common} is not among the common queries"
    # A rare character is further back than the common ones.
    rare = max(ranked.values())
    assert rare > 200


def test_a_long_list_is_shortened_on_disk_without_changing_its_pages(tmp_path, monkeypatch):
    """Only the first groups of a long list go to disk; their pages are the same, a deeper page is computed."""
    from yabai_search import expensive_search_cache as result_cache, services

    monkeypatch.setattr(result_cache, "MAX_BYTES", 64 * 1024 * 1024)
    monkeypatch.setattr(result_cache, "MIN_SECONDS", 0.0)
    monkeypatch.setattr(services, "_STORED_GROUPS", 4)
    result_cache.reset_for_tests(local=tmp_path / "local.sqlite", shipped=tmp_path / "shipped.sqlite")
    # A later spelling of an early word (瞭 after 了) belongs to that word's group.
    rows = [{"simplified": s, "traditional": t} for s, t in
            [("了", "了"), ("一", "一"), ("人", "人"), ("了", "瞭"), ("大", "大"), ("中", "中"), ("一", "壹")]]
    value = (rows, [{"simplified": "x"}], True, False, {"raw": 7}, {})
    calls = []

    def compute():
        calls.append(1)
        return value

    try:
        with services._rank_cache_lock:
            services._rank_cache.clear()
        key = ("long", False, ("cedict",), 25, "v")
        services._rank_cache_get_or_compute(key, compute, need=2)
        with services._rank_cache_lock:
            services._rank_cache.clear()
        stored, status = services._rank_cache_get_or_compute(key, compute, need=2)
        assert status == "disk" and len(calls) == 1
        assert stored[4]["_stored"] == {"groups": 5, "fuzzy": 1, "upto": 4}
        # Every page inside the stored groups is the full list's page.
        for offset in range(0, 4):
            assert services._page_groups_copy(stored[0], offset, 4 - offset)[0] == \
                services._page_groups_copy(rows, offset, 4 - offset)[0]
        # A page past them is computed from the full list again.
        full, _status = services._rank_cache_get_or_compute(key, compute, need=6)
        assert full == value and len(calls) == 2
    finally:
        with services._rank_cache_lock:
            services._rank_cache.clear()
        result_cache.reset_for_tests(
            local=result_cache.ROOT / "deploy" / "run" / "result_cache.sqlite",
            shipped=result_cache.ROOT / "data" / "generated-indexes-optimizations" / "result_cache.sqlite",
        )

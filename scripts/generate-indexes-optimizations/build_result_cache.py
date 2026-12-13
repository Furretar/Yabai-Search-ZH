#!/usr/bin/env python3
"""Prebuild the ranked result lists of the heaviest searches (result_cache.sqlite).

A single character or a pinyin syllable matches thousands of rows, and a new query ranks all of
them: under a second on the laptop, 4 to 10 seconds on a tablet. This runs those queries once, here,
with each search language's default dictionaries, and ships the lists. The app reads a list only
when its key (query, dictionaries, data version, code version) matches exactly, so a stale file is
never wrong, only useless: rebuild it after any data or search-code change (regenerate_everything.py does).

Queries: the most frequent single characters (both scripts) and every pinyin syllable, with and
without its tone number, ranked by how searched they are (a syllable counts as common as the most
common character that has it). Only lists that took at least --min-ms to compute are kept, and of
those the most searched ones that fit in --max-mb.

Usage (from the project root):
    uv run python scripts/generate-indexes-optimizations/build_result_cache.py [--chars 1000] [--max-mb 200] [--jobs 12]
"""
from __future__ import annotations

import argparse
import re
import multiprocessing
import os
import sqlite3
import sys
import time
from pathlib import Path

CJK_RE = re.compile(r"[\u3400-\u9fff\uf900-\ufaff\U00020000-\U0003134f]")
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "django"))  # the Django project (yabai_site) lives in ./django
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "yabai_site.settings")
os.environ.setdefault("DJANGO_SECRET_KEY", "build-only")
os.environ.setdefault("YABAI_WARM_LOOKUPS", "0")
os.environ.setdefault("YABAI_WARM_PAGE_CACHE", "0")
os.environ.setdefault("YABAI_SQL_LOG", "0")

# The corpus rank of a word nobody has seen yet: it sorts last.
_NO_RANK = 10**9


def queries(chars: int) -> list[tuple[str, int]]:
    """The searches to prebuild, most searched first, as (query, rank).

    The rank is the position in that order, and the size budget keeps the first ones, so what
    is shipped is what people ask for. A character is ranked by its corpus frequency; a pinyin
    syllable by the most common character that has it, so the two kinds interleave the way
    people search them.
    """
    from yabai_search import db  # noqa: PLC0415

    scored: dict[str, int] = {}

    def add(text: str, score: int) -> None:
        """Remember the query with its best score (the lowest corpus rank)."""
        text = (text or "").strip()
        if not text:
            return
        if text not in scored or score < scored[text]:
            scored[text] = score

    connection = sqlite3.connect(f"file:{db.DB_PATH}?mode=ro", uri=True)
    try:
        column = db.FREQ_RANK_COLUMN
        for simplified, traditional, rank in connection.execute(
            "SELECT simplified, traditional, "
            f"MIN({column}) FROM entries WHERE length(simplified) = 1 "
            f"GROUP BY simplified, traditional ORDER BY MIN({column}) IS NULL, MIN({column}) LIMIT ?",
            (chars,),
        ):
            score = _NO_RANK if rank is None else int(rank)
            add(simplified, score)
            add(traditional, score)
        # A syllable is as common as the most common character that has it, and its tone form
        # as common as the syllable: the score is the best of the group, not of one row.
        syllable_scores: dict[str, int] = {}
        for toneless, numeric, rank in connection.execute(
            "SELECT pinyin_toneless, lower(pinyin_numeric), "
            f"MIN({column}) FROM entries WHERE length(simplified) = 1 "
            "GROUP BY pinyin_toneless, lower(pinyin_numeric)"
        ):
            score = _NO_RANK if rank is None else int(rank)
            if toneless and toneless.isalpha():
                if toneless not in syllable_scores or score < syllable_scores[toneless]:
                    syllable_scores[toneless] = score
            if numeric and " " not in numeric and numeric[-1:].isdigit():
                add(numeric, score)
        for toneless, score in syllable_scores.items():
            add(toneless, score)
            # A one- or two-letter start of a syllable ("a", "sh") matches tens of thousands of
            # rows: these are the slowest searches (10-40 s cold), far slower than any whole syllable.
            for size in (1, 2):
                if len(toneless) > size:
                    add(toneless[:size], score)
    finally:
        connection.close()
    ranked = sorted(scored, key=lambda text: (scored[text], text))
    return [(text, rank) for rank, text in enumerate(ranked)]


def _start() -> None:
    import django  # noqa: PLC0415

    django.setup()
    from yabai_search import expensive_search_cache as result_cache  # noqa: PLC0415

    result_cache.capture = []
    # The build computes every list itself. A list that is already on disk (the serving
    # machine's own cache, or the file of an earlier build) would be handed back at once and
    # never captured, so the build would miss exactly the searches that were made before it.
    result_cache.LOCAL_PATH = Path("/nonexistent/result_cache_local.sqlite")
    result_cache.SHIPPED_PATH = Path("/nonexistent/result_cache_shipped.sqlite")


def _run(job: tuple[int, str, str, str, bool]) -> tuple[int, str, str, float, list, str]:
    """One search in a worker: (rank, query, lang, seconds it took, captured lists, error or "")."""
    from yabai_search import expensive_search_cache as result_cache, services  # noqa: PLC0415

    rank, query, lang, dicts, taiwan = job
    lang = f"{lang}+TW" if taiwan else lang  # only for the progress lines; the search gets the bare code below
    result_cache.capture.clear()
    started = time.perf_counter()
    error = ""
    try:
        services.api_search(
            services.HeaderBag(), q=query, limit=25, taiwan=taiwan, offset=0, part="all",
            lang=lang.removesuffix("+TW"), dicts=dicts,
        )
    except Exception as exc:  # noqa: BLE001  (one bad query must not stop the build)
        error = repr(exc)
    return rank, query, lang, time.perf_counter() - started, list(result_cache.capture), error


def _clock(seconds: float) -> str:
    """12s, 3m05s, 1h02m."""
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m{seconds % 60:02d}s"
    return f"{seconds // 3600}h{seconds % 3600 // 60:02d}m"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chars", type=int, default=1000)
    parser.add_argument("--jobs", type=int, default=max(1, min(8, (os.cpu_count() or 2) // 2)),
                        help="worker processes (default: half the cores, at most 8, so the machine stays usable)")
    parser.add_argument("--scope", choices=["slow", "top"], default="slow",
                        help="slow (default): only the one- and two-letter pinyin starts, the slowest searches; "
                             "top: the --searches most searched queries of every kind")
    parser.add_argument("--slow-chars", type=int, default=150,
                        help="with --scope slow: how many of the commonest single characters to precompute")
    parser.add_argument("--searches", type=int, default=1000,
                        help="with --scope top: how many of the most searched queries to precompute (all three languages counted together)")
    parser.add_argument("--min-ms", type=float, default=60.0)
    parser.add_argument("--max-mb", type=float, default=200.0, help="size budget of the shipped file")
    args = parser.parse_args()
    try:
        os.nice(19)  # the workers inherit it: this build never competes with anything else
    except OSError:
        pass
    os.environ["YABAI_RESULT_CACHE_MIN_MS"] = str(args.min_ms)
    os.environ["YABAI_RESULT_CACHE_MB"] = "100000"

    import django  # noqa: PLC0415

    django.setup()
    from yabai_search import expensive_search_cache as result_cache, services  # noqa: PLC0415
    from yabai_search.default_config import DEFAULTS  # noqa: PLC0415

    print(f"version {services.search_version()}; collecting queries (--chars {args.chars}) ...", flush=True)
    collect_started = time.time()
    words = queries(args.chars)
    print(f"  {len(words):,} candidate queries in {time.time() - collect_started:.1f}s", flush=True)
    # Every search language, with the Taiwan reading toggle off and on: the toggle is part of the cache key, so
    # a list built without it was never used by someone searching with Taiwan readings ("ta" took seconds there).
    jobs = [
        (rank, word, lang, ",".join(DEFAULTS[lang]), taiwan)
        for lang in ("EN", "ZH", "TW", "JP")
        for taiwan in (False, True)
        for word, rank in words
    ]
    jobs.sort(key=lambda job: job[0])   # most searched first
    if args.scope == "slow":
        # The one- and two-letter pinyin starts, and the commonest single characters: with every Wikipedia and
        # Baidu title in the index a common character matches over 100,000 rows (5-10 s cold).
        chars = [job for job in jobs if len(job[1]) == 1 and CJK_RE.fullmatch(job[1])][: args.slow_chars * 4 * 2 * 2]
        jobs = [job for job in jobs if re.fullmatch(r"[a-z]{1,2}", job[1])] + chars
    else:
        jobs = jobs[: args.searches]
    # What is about to run, so a long build can be judged from its first lines.
    by_lang: dict[str, int] = {}
    pinyin_starts = sum(1 for job in jobs if re.fullmatch(r"[a-z]{1,2}", job[1]))
    for job in jobs:
        lang = f"{job[2]}+TW" if job[4] else job[2]  # +TW: with the Taiwan reading toggle
        by_lang[lang] = by_lang.get(lang, 0) + 1
    print(
        f"scope {args.scope}: {len(jobs):,} searches "
        f"({pinyin_starts:,} one/two-letter pinyin starts, {len(jobs) - pinyin_starts:,} other), "
        f"per language {', '.join(f'{lang} {count:,}' for lang, count in by_lang.items())}; "
        f"{args.jobs} workers at nice 19, keep lists >= {args.min_ms:.0f} ms, budget {args.max_mb:.0f} MB",
        flush=True,
    )
    print("  each line: done/total  query  language  seconds  lists kept  elapsed  remaining (estimate)", flush=True)
    started = time.time()
    temp = result_cache.SHIPPED_PATH.with_suffix(".tmp")
    temp.parent.mkdir(parents=True, exist_ok=True)
    temp.unlink(missing_ok=True)
    out = sqlite3.connect(temp)
    # The rank of the query (how searched it is) is kept beside the list: the size budget
    # drops the least searched lists first.
    out.execute(
        "CREATE TABLE results (key TEXT PRIMARY KEY, at REAL NOT NULL, seconds REAL NOT NULL, "
        "query TEXT NOT NULL, size INTEGER NOT NULL, body BLOB NOT NULL, rank INTEGER NOT NULL)"
    )
    out.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    out.execute("INSERT INTO meta VALUES ('version', ?)", (services.search_version(),))
    kept = 0
    kept_bytes = 0
    failed = 0
    slowest: list[tuple[float, str, str]] = []  # (seconds, query, lang), the 5 slowest so far
    print(f"starting {args.jobs} workers (each loads the search code and data first) ...", flush=True)
    # chunksize 1: a worker reports each search as it finishes, so the lines below come steadily.
    with multiprocessing.Pool(args.jobs, initializer=_start) as pool:
        for done, (rank, query, lang, took, rows, error) in enumerate(
            pool.imap_unordered(_run, jobs, chunksize=1), start=1
        ):
            for digest, seconds, list_query, blob in rows:
                out.execute(
                    "INSERT OR REPLACE INTO results (key, at, seconds, query, size, body, rank) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (digest, time.time(), seconds, list_query, len(blob), blob, rank),
                )
                kept += 1
                kept_bytes += len(blob)
            slowest = sorted(slowest + [(took, query, lang)], reverse=True)[:5]
            elapsed = time.time() - started
            remaining = elapsed / done * (len(jobs) - done)
            status = f"FAILED {error}" if error else f"{len(rows)} kept"
            failed += bool(error)
            print(
                f"  {done:>5,}/{len(jobs):,}  {query!r:8} {lang}  {took:6.2f}s  {status}  "
                f"elapsed {_clock(elapsed)}  remaining ~{_clock(remaining)}",
                flush=True,
            )
            if done % 25 == 0 or done == len(jobs):
                out.commit()
                print(
                    f"  -- {done:,}/{len(jobs):,} ({done / len(jobs):.0%}): {kept:,} lists, "
                    f"{kept_bytes / 1e6:.1f} MB, {failed} failed; slowest: "
                    + ", ".join(f"{q!r} {lg} {s:.1f}s" for s, q, lg in slowest),
                    flush=True,
                )
    out.commit()
    # Keep the most searched lists that fit the size budget: they are the ones worth shipping.
    budget = int(args.max_mb * 1024 * 1024)
    total = out.execute("SELECT COALESCE(SUM(size), 0) FROM results").fetchone()[0]
    dropped = 0
    print(f"size: {total / 1e6:.1f} MB of lists, budget {budget / 1e6:.0f} MB", flush=True)
    if total > budget:
        print("  over budget: dropping the least searched lists ...", flush=True)
        for rowid, size in out.execute(
            "SELECT rowid, size FROM results ORDER BY rank DESC, seconds DESC"
        ).fetchall():
            out.execute("DELETE FROM results WHERE rowid = ?", (rowid,))
            total -= size
            dropped += 1
            if total <= budget:
                break
        out.commit()
        print(f"  dropped {dropped:,} lists; compacting the file (VACUUM) ...", flush=True)
        out.execute("VACUUM")
    kept -= dropped
    out.close()
    os.replace(temp, result_cache.SHIPPED_PATH)
    size = result_cache.SHIPPED_PATH.stat().st_size / 1e6
    print(
        f"result cache: {kept:,} lists from {len(jobs):,} searches ({failed} failed), "
        f"{size:.0f} MB, {_clock(time.time() - started)}"
    )


if __name__ == "__main__":
    main()

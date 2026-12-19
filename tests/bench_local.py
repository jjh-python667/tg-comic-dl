"""Synthetic local I/O benchmark. Run from the project root with python -m tests.bench_local."""
from __future__ import annotations

import tempfile
import time
from pathlib import Path
from statistics import median

from src.channels import extract_channel_posts
from src.library import ComicLibrary
from src.tdl_engine import _measure_live_dir
from src.trial import count_trial_items


def measure(label, action, repetitions=3):
    samples = []
    for _ in range(repetitions):
        start = time.perf_counter()
        action()
        samples.append(round((time.perf_counter() - start) * 1000, 2))
    print(label, median(samples), "ms", samples)


def benchmark(root: Path) -> None:
    lib = ComicLibrary(root)
    with lib._connect() as db:
        db.executemany(
            "INSERT INTO comics(id,title,chat,post_id,created_at,updated_at,folder_path,page_count) "
            "VALUES (?,?,?,?,?,?,?,?)",
            ((str(i), f"item{i}", "other", i, i, i, str(root / str(i)), 10) for i in range(1, 3001)),
        )
    export = {"id": 12345678, "messages": [{"id": i, "file": "x.jpg"} for i in range(1, 201)]}
    measure("200 channel misses", lambda: extract_channel_posts(export, "mychat", limit=200, library=lib))
    measure("trial count 3000", lambda: count_trial_items(lib))
    measure("new path 3000", lambda: lib.record_comic(title="new", folder_path=root / str(time.time_ns())))

    # One-byte placeholders isolate enumeration, database and file I/O from decoding.
    pages = root / "folder"
    pages.mkdir()
    for i in range(350):
        (pages / f"{i}_p.jpg").write_bytes(b"x")
    measure("350 files snapshot", lambda: _measure_live_dir(pages), 7)
    comic = lib.record_comic(title="demo", folder_path=pages, page_count=350)

    def turn_pages():
        for i in range(12):
            page = lib.read_comic_page_bytes(comic.id, i)
            assert page and page[0] == b"x"

    measure("12 turns in 350 pages", turn_pages)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temp:
        benchmark(Path(temp))

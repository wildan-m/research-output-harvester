"""Measures the raw-line pre-filter on generated dumps shaped like the real ones.

    uv run python scripts/bench_prefilter.py --folder bench-corpus --records 1000000

Writes OpenAlex-shaped and Crossref-shaped gzip JSON Lines (background works of other
institutions, about 1.4 KB and 1.3 KB per record compressed, close to the real dumps' 1.45 KB
and 1.16 KB), with the institution's own works mixed in at about one in ten thousand. Then it
scans them with the code the pipeline runs and prints the timings. The generated files are
deleted at the end unless --keep is given.
"""

from __future__ import annotations

import argparse
import functools
import gzip
import json
import os
import platform
import random
import resource
import shutil
import statistics
import subprocess
import sys
import time
from multiprocessing import Pool
from pathlib import Path

import duckdb

from roh import crossref, openalex
from roh.config import load_settings
from roh.corpus import (
    AFFILIATIONS,
    HIT_NAME,
    background_crossref,
    background_work,
    crossref_record,
    openalex_work,
)
from roh.records import InstitutionMatcher
from roh.scan import LineFilter, candidate_lines, connect, load_values, scan

ROOT = Path(__file__).resolve().parent.parent
HIT_EVERY = 10_000


def _write_part(task: tuple[str, str, int, int]) -> dict:
    kind, path, first, count = task
    rng = random.Random(f"{kind}:{first}")
    affiliations = list(AFFILIATIONS.values())
    ours = mentions = known = 0
    with gzip.open(path, "wt", encoding="utf-8", compresslevel=6) as handle:
        for serial in range(first, first + count):
            if kind == "openalex":
                if serial % HIT_EVERY == 0:
                    record = openalex_work(
                        f"W95{serial:08d}",
                        f"Our paper {serial}",
                        2025,
                        (1, 2),
                        rng.choice(affiliations),
                        ror=rng.random() < 0.7,
                        doi=f"10.5555/ours.{serial}",
                    )
                    ours += 1
                elif serial % (HIT_EVERY * 5) == 7:
                    record = background_work(
                        rng, serial, "2026-01-01", title=f"A history of {HIT_NAME} in {serial}"
                    )
                    mentions += 1
                else:
                    record = background_work(rng, serial, "2026-01-01")
            else:
                if serial % HIT_EVERY == 0:
                    record = crossref_record(
                        f"10.5555/ours.{serial}",
                        "T",
                        2025,
                        (1,),
                        affiliation=rng.choice(affiliations),
                    )
                    ours += 1
                elif serial % HIT_EVERY == 5_000:
                    record = crossref_record(f"10.5555/known.{serial}", "T", 2025, (1,))
                    known += 1
                else:
                    record = background_crossref(rng, serial)
            handle.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
    return {"path": path, "records": count, "ours": ours, "mentions": mentions, "known": known}


def generate(kind: str, folder: Path, records: int, files: int) -> list[dict]:
    folder.mkdir(parents=True, exist_ok=True)
    per_file = records // files
    suffix = ".gz" if kind == "openalex" else ".jsonl.gz"
    tasks = [
        (kind, str(folder / f"part_{i:04d}{suffix}"), i * per_file, per_file) for i in range(files)
    ]
    with Pool(os.cpu_count()) as pool:
        return pool.map(_write_part, tasks)


def _machine() -> str:
    try:
        chip = subprocess.run(
            ["sysctl", "-n", "machdep.cpu.brand_string"], capture_output=True, text=True, check=True
        ).stdout.strip()
        memory = int(
            subprocess.run(
                ["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, check=True
            ).stdout
        )
        return f"{chip}, {os.cpu_count()} cores, {memory // 2**30} GB RAM, {platform.system()}"
    except (OSError, subprocess.CalledProcessError, ValueError):
        return f"{platform.processor() or platform.machine()}, {os.cpu_count()} cores"


def time_scan(paths, line_filter, temp_directory: Path, known=None, repeats=3) -> dict:
    timings = []
    for _ in range(repeats):
        con = connect(temp_directory=temp_directory)
        # A safety net: a plan that spills this much is a bug, and should fail, not fill the disk.
        con.execute("SET max_temp_directory_size = '1GB'")
        if known is not None:
            load_values(con, "known_dois", known)
        started = time.perf_counter()
        result = scan(con, paths, (), line_filter)
        timings.append(time.perf_counter() - started)
        lines = list(candidate_lines(con))
        con.close()
    return {
        "seconds": timings,
        "lines": result.lines,
        "candidates": result.candidates,
        "candidate_lines": lines,
    }


def _peak_rss_bytes() -> int:
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak if sys.platform == "darwin" else peak * 1024  # Linux reports kilobytes


def python_baseline(path: str, matcher, project) -> float:
    """Records per second when every line is decompressed and parsed in one Python process."""
    started = time.perf_counter()
    count = 0
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        for line in handle:
            project(json.loads(line), matcher)
            count += 1
    return count / (time.perf_counter() - started)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--folder", type=Path, default=ROOT / "bench-corpus")
    parser.add_argument("--records", type=int, default=1_000_000, help="records per source")
    parser.add_argument("--files", type=int, default=20, help="files per source")
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--keep", action="store_true", help="keep the generated files")
    parser.add_argument("--json", type=Path, help="also write the results here")
    args = parser.parse_args()

    settings = load_settings(ROOT / "config" / "harrowfield.yaml")
    matcher = InstitutionMatcher(settings.institution, settings.departments)
    text_filter = LineFilter(tuple(matcher.literal_needles()), matcher.name_needle_pattern())
    doi_filter = LineFilter(text_filter.literals, text_filter.pattern, doi_field=True)
    # the register's DOIs: those of the institution's records in the files, plus 50,000 others
    known = [f"10.5555/known.{n}" for n in range(5_000, args.records, HIT_EVERY)]
    known += [f"10.5555/elsewhere.{n}" for n in range(50_000)]
    known_set = frozenset(known)
    temp = args.folder / "duckdb-tmp"
    results: dict = {"machine": _machine(), "duckdb": duckdb.__version__, "scans": []}
    try:
        for kind in ("openalex", "crossref"):
            started = time.perf_counter()
            parts = generate(kind, args.folder / kind, args.records, args.files)
            paths = [p["path"] for p in parts]
            size = sum(Path(p).stat().st_size for p in paths)
            results[kind] = {
                "files": len(paths),
                "records": sum(p["records"] for p in parts),
                "compressed_bytes": size,
                "bytes_per_record": round(size / sum(p["records"] for p in parts)),
                "generation_seconds": round(time.perf_counter() - started, 1),
                "institution_records": sum(p["ours"] + p["known"] for p in parts),
            }
            if kind == "openalex":
                project = openalex.project_work
                variants = [("names and identifiers", text_filter, None)]
            else:
                project = functools.partial(crossref.project_crossref, known_dois=known_set)
                variants = [
                    ("names and identifiers", text_filter, None),
                    ("names, identifiers and known DOIs", doi_filter, known),
                ]
            for label, line_filter, known_values in variants:
                measured = time_scan(paths, line_filter, temp, known_values, args.repeats)
                selected = sum(
                    1
                    for line in measured["candidate_lines"]
                    if project(json.loads(line), matcher) is not None
                )
                median = statistics.median(measured["seconds"])
                results["scans"].append(
                    {
                        "source": kind,
                        "filter": label,
                        "records": measured["lines"],
                        "compressed_bytes": size,
                        "seconds": [round(t, 2) for t in measured["seconds"]],
                        "median_seconds": round(median, 2),
                        "compressed_mb_per_second": round(size / median / 1e6, 1),
                        "records_per_second": round(measured["lines"] / median),
                        "candidates": measured["candidates"],
                        "selected": selected,
                    }
                )
            results[kind]["python_parse_records_per_second"] = round(
                python_baseline(paths[0], matcher, project)
            )
            if not args.keep:
                shutil.rmtree(args.folder / kind, ignore_errors=True)
        results["peak_rss_bytes"] = _peak_rss_bytes()
    finally:
        if not args.keep:
            shutil.rmtree(args.folder, ignore_errors=True)

    print(f"Machine: {results['machine']}; DuckDB {results['duckdb']}")
    for kind in ("openalex", "crossref"):
        info = results[kind]
        print(
            f"{kind}: {info['records']:,} records in {info['files']} files, "
            f"{info['compressed_bytes'] / 1e9:.2f} GB compressed ({info['bytes_per_record']:,} "
            f"bytes per record), {info['institution_records']} of them the institution's; "
            f"one Python process parsing every line: "
            f"{info['python_parse_records_per_second']:,} records/s"
        )
    print(f"peak resident memory: {results['peak_rss_bytes'] / 2**30:.2f} GiB")
    print()
    print("| Source | Filter | Median (s) | Compressed MB/s | Records/s | Candidates | Selected |")
    print("| --- | --- | ---: | ---: | ---: | ---: | ---: |")
    for row in results["scans"]:
        print(
            f"| {row['source']} | {row['filter']} | {row['median_seconds']} "
            f"| {row['compressed_mb_per_second']} | {row['records_per_second']:,} "
            f"| {row['candidates']} | {row['selected']} |"
        )
    if args.json:
        args.json.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()

"""Per-run quality report, as JSON (stored with the run) and Markdown (for people)."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path


def _pct(part: int, whole: int) -> str:
    return f"{100 * part / whole:.1f}%" if whole else "n/a"


def _table(headers: list[str], rows: list[list[object]]) -> list[str]:
    lines = ["| " + " | ".join(headers) + " |", "|" + "|".join(" --- " for _ in headers) + "|"]
    lines += ["| " + " | ".join(str(cell) for cell in row) + " |" for row in rows]
    return lines


def _utc(moment: datetime | None) -> str | None:
    return moment.astimezone(UTC).isoformat(timespec="seconds") if moment else None


def build_report(run: Mapping, stages: Mapping[str, Mapping], register: Mapping) -> dict:
    """Assembles the report from the run row, per-stage counters and register statistics."""
    return {
        "run": {
            "id": run["id"],
            "started_at": _utc(run.get("started_at")),
            "finished_at": _utc(datetime.now(UTC)),
            "stages": list(run.get("stages") or []),
        },
        "stages": {name: dict(values) for name, values in stages.items()},
        "register": dict(register),
        "warnings": [note for values in stages.values() for note in values.get("warnings", [])],
    }


def render_markdown(report: Mapping) -> str:
    run = report["run"]
    out = [f"# Harvest run {run['id']}", ""]
    out.append(f"Started {run['started_at']}, finished {run['finished_at']}.")
    out.append(f"Stages: {', '.join(run['stages'])}.")
    out.append("")

    stages = report["stages"]
    scanned = [
        (name, s)
        for name, s in stages.items()
        if name in ("openalex", "crossref") and "lines_scanned" in s
    ]
    if scanned:
        out += ["## Dump scans", ""]
        rows = []
        for name, s in scanned:
            rows.append(
                [
                    name,
                    s.get("files", 0),
                    f"{s.get('lines_scanned', 0):,}",
                    f"{s.get('candidates', 0):,}",
                    f"{s.get('selected', 0):,}",
                    f"{s.get('seconds', 0):.1f} s",
                ]
            )
        out += _table(
            ["Source", "Files", "Lines scanned", "Pre-filter candidates", "Selected", "Time"], rows
        )
        out.append("")

    out += ["## Records by source this run", ""]
    rows = []
    for name in ("openalex", "repository", "crossref"):
        s = stages.get(name)
        if not s:
            continue
        if s.get("skipped"):
            rows.append([name, "skipped: " + s["skipped"], "", "", "", ""])
            continue
        rows.append(
            [
                name,
                s.get("new", 0),
                s.get("changed", 0),
                s.get("unchanged", 0),
                s.get("deleted", 0),
                s.get("watermark") or "",
            ]
        )
    out += _table(["Source", "New", "Changed", "Unchanged", "Deleted", "Watermark after run"], rows)
    out.append("")

    dump_note = stages.get("crossref", {}).get("dump")
    if dump_note:
        out.append(f"Crossref data file: {dump_note}.")
        out.append("")
    lookups = stages.get("crossref", {}).get("api")
    if lookups:
        out.append(
            f"Crossref REST lookups: {lookups['asked']} asked, {lookups['found']} found, "
            f"{lookups['not_found']} not held by Crossref."
        )
        out.append("")

    link = stages.get("link")
    if link:
        out += ["## Linkage", ""]
        out += _table(
            ["Evidence", "Edges"],
            [
                ["same DOI", link.get("doi_edges", 0)],
                ["version relation", link.get("relation_edges", 0)],
                ["scored match, accepted", link.get("fuzzy_edges", 0)],
                ["reviewer decision", link.get("decision_edges", 0)],
            ],
        )
        out.append("")
        out.append(
            f"{link.get('candidate_pairs', 0):,} candidate pairs scored; "
            f"{link.get('review_pairs', 0)} sent to review this run. "
            f"Works: {link.get('created', 0)} created, {link.get('updated', 0)} updated, "
            f"{link.get('merged', 0)} merged into others, {link.get('withdrawn', 0)} withdrawn."
        )
        out.append("")

    reg = report["register"]
    works = reg.get("works", {})
    out += ["## Register", ""]
    out.append(
        f"{works.get('active', 0)} works; {works.get('multi_record', 0)} are backed by more than "
        f"one record and {works.get('with_several_versions', 0)} hold more than one version "
        f"(preprint, accepted manuscript, published). Open review pairs: "
        f"{reg.get('review_open', 0)}."
    )
    out.append("")
    rows = []
    for name, s in reg.get("sources", {}).items():
        rows.append(
            [
                name,
                s["active"],
                s["deleted"],
                _pct(s["with_doi"], s["active"]),
                s["missing_title"],
                s["missing_year"],
            ]
        )
    out += _table(
        ["Source", "Active records", "Deleted", "DOI coverage", "No title", "No year"], rows
    )
    out.append("")

    out += ["### Works by source combination", ""]
    out += _table(["Sources", "Works"], [[k, v] for k, v in reg.get("source_mix", {}).items()])
    out.append("")
    out += ["### Why records were selected", ""]
    out += _table(
        ["Source:basis", "Records"], [[k, v] for k, v in reg.get("match_basis", {}).items()]
    )
    out.append("")
    out += ["### Languages", ""]
    out += _table(["Language", "Works"], [[k, v] for k, v in reg.get("languages", {}).items()])
    out.append("")
    out += ["### Open access", ""]
    out += _table(["Status", "Works"], [[k, v] for k, v in reg.get("open_access", {}).items()])
    out.append("")
    out += ["### Departments", ""]
    dep_rows = [[k, v] for k, v in reg.get("departments", {}).items()]
    dep_rows.append(["(none recognised)", reg.get("without_department", 0)])
    out += _table(["Department", "Works"], dep_rows)
    out.append("")

    if report.get("warnings"):
        out += ["## Warnings", ""]
        out += [f"- {note}" for note in report["warnings"]]
        out.append("")
    return "\n".join(out)


def write_report_files(report: Mapping, markdown: str, folder: Path) -> tuple[Path, Path]:
    folder.mkdir(parents=True, exist_ok=True)
    run_id = report["run"]["id"]
    json_path = folder / f"run-{run_id:04d}.json"
    md_path = folder / f"run-{run_id:04d}.md"
    json_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    md_path.write_text(markdown + "\n", encoding="utf-8")
    return json_path, md_path

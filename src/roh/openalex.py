"""OpenAlex works snapshot stage.

Snapshot layout, as checked against the public bucket (release of 2026-10-14)::

    s3://openalex/data/jsonl/works/
        manifest.json                          every data file, with byte and record counts
        deleted_ids.csv.gz                     cumulative deletion log: work_id,deleted_date
        updated_date=YYYY-MM-DD/part_NNNN.gz   gzip JSON Lines, one work per line

A work that changes moves out of its old partition into the partition of its new
``updated_date``. A copy that is current as of date X therefore only needs the partitions
dated X and later; X, the newest partition date read so far, is the stage's watermark. The
partition dated X itself is read again because a later release can add to it; files that a
successful run already scanned at the same size are skipped.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

import duckdb
import httpx

from .normalize import language_code, normalize_doi, openalex_id, surname_key
from .records import InstitutionMatcher, SourceRecord
from .scan import load_values, sql_str

log = logging.getLogger(__name__)

_PARTITION = re.compile(r"updated_date=(\d{4}-\d{2}-\d{2})")

# Large fields the register never reads. The abstract is kept as text instead of OpenAlex's
# inverted index.
_DROPPED_FIELDS = (
    "abstract_inverted_index",
    "referenced_works",
    "related_works",
    "counts_by_year",
    "concepts",
)


@dataclass(frozen=True)
class SnapshotFile:
    path: str  # local path or s3:// URL, as DuckDB will read it
    updated_date: str
    content_length: int | None = None
    record_count: int | None = None


@dataclass(frozen=True)
class Manifest:
    date: str | None
    files: tuple[SnapshotFile, ...]
    record_count: int | None = None
    content_length: int | None = None

    def signature(self) -> str:
        """Changes whenever the set of files changes; used to detect a release landing
        while a scan is running."""
        return f"{self.date}:{len(self.files)}:{self.content_length}:{self.record_count}"


def is_remote(location: str) -> bool:
    return location.startswith(("s3://", "http://", "https://"))


def _https_url(s3_url: str) -> str:
    bucket, _, key = s3_url[len("s3://") :].partition("/")
    return f"https://{bucket}.s3.amazonaws.com/{key}"


def _join(location: str, name: str) -> str:
    return f"{location.rstrip('/')}/{name}" if is_remote(location) else str(Path(location) / name)


def _localize(url: str, location: str) -> str:
    """Manifest URLs always point at the bucket; for a local copy, map them into it."""
    if is_remote(location):
        return url
    match = re.search(r"(updated_date=[^/]+/[^/]+)$", url)
    return str(Path(location) / match.group(1)) if match else url


def read_manifest(location: str, client: httpx.Client | None = None) -> Manifest:
    """Reads the works manifest of a snapshot location.

    ``location`` is the works folder: ``s3://openalex/data/jsonl/works`` or a local copy.
    A local folder without a manifest is listed directly.
    """
    manifest_path = _join(location, "manifest.json")
    payload: dict | None = None
    if is_remote(location):
        url = _https_url(manifest_path) if manifest_path.startswith("s3://") else manifest_path
        owned = client is None
        client = client or httpx.Client(timeout=60, follow_redirects=True)
        try:
            response = client.get(url)
            response.raise_for_status()
            payload = response.json()
        finally:
            if owned:
                client.close()
    elif Path(manifest_path).exists():
        payload = json.loads(Path(manifest_path).read_text(encoding="utf-8"))

    if payload is None:
        files = sorted(Path(location).glob("updated_date=*/*.gz"))
        listed = tuple(
            SnapshotFile(str(path), _PARTITION.search(str(path)).group(1), path.stat().st_size)
            for path in files
        )
        return Manifest(date=None, files=listed)

    # The current manifest lists "files"; the format used before 2026 listed "entries".
    entries = payload.get("files") or payload.get("entries") or []
    files = []
    for entry in entries:
        url = entry["url"]
        match = _PARTITION.search(url)
        if not match:
            continue
        meta = entry.get("meta") or {}
        files.append(
            SnapshotFile(
                path=_localize(url, location),
                updated_date=match.group(1),
                content_length=meta.get("content_length"),
                record_count=meta.get("record_count"),
            )
        )
    return Manifest(
        date=payload.get("date"),
        files=tuple(files),
        record_count=payload.get("record_count"),
        content_length=payload.get("content_length"),
    )


def select_files(
    manifest: Manifest,
    watermark: str | None,
    full: bool = False,
    already_scanned: set[tuple[str, int | None]] | frozenset = frozenset(),
) -> list[SnapshotFile]:
    """Files to scan: every file on a full run; otherwise the partitions dated on or after
    the watermark, minus files already scanned at the same size."""
    if full or not watermark:
        chosen = list(manifest.files)
    else:
        chosen = [
            f
            for f in manifest.files
            if f.updated_date >= watermark
            and not (f.content_length is not None and (f.path, f.content_length) in already_scanned)
        ]
    return sorted(chosen, key=lambda f: (f.updated_date, f.path))


def abstract_text(inverted_index: dict | None) -> str | None:
    """Rebuilds abstract text from OpenAlex's inverted index (word -> positions)."""
    if not inverted_index:
        return None
    positions: dict[int, str] = {}
    for word, places in inverted_index.items():
        for place in places or ():
            positions[int(place)] = word
    return " ".join(positions[i] for i in sorted(positions)) or None


def project_work(work: dict, matcher: InstitutionMatcher) -> SourceRecord | None:
    """The register's view of an OpenAlex work, or None when no authorship is ours.

    The selection is decided on the parsed record: the raw-line pre-filter also lets
    through works that only mention the institution (a title naming the town, say).
    """
    bases: set[str] = set()
    departments: list[str] = []
    for authorship in work.get("authorships") or []:
        ours = False
        for institution in authorship.get("institutions") or []:
            if matcher.is_our_ror(institution.get("ror")):
                ours = True
                bases.add("ror")
            elif matcher.is_our_openalex_id(institution.get("id")):
                ours = True
                bases.add("institution_id")
        raw_strings = authorship.get("raw_affiliation_strings") or []
        if any(matcher.names_affiliation(text) for text in raw_strings):
            ours = True
            bases.add("affiliation_name")
        if ours:
            for name in matcher.departments_in(raw_strings):
                if name not in departments:
                    departments.append(name)
    if not bases:
        return None
    basis = next(b for b in ("ror", "institution_id", "affiliation_name") if b in bases)

    authors = []
    for authorship in work.get("authorships") or []:
        name = (authorship.get("author") or {}).get("display_name") or authorship.get(
            "raw_author_name"
        )
        if name:
            authors.append(name)
    doi = normalize_doi(work.get("doi"))
    related = []
    for location in work.get("locations") or []:
        other = normalize_doi(location.get("doi"))
        if other and other != doi and other not in related:
            related.append(other)
    primary = work.get("primary_location") or {}
    source = primary.get("source") or {}

    raw = {key: value for key, value in work.items() if key not in _DROPPED_FIELDS}
    abstract = abstract_text(work.get("abstract_inverted_index"))
    if abstract:
        raw["abstract"] = abstract

    year = work.get("publication_year")
    return SourceRecord(
        source="openalex",
        source_id=openalex_id(work.get("id")) or "",
        title=work.get("title") or work.get("display_name"),
        doi=doi,
        publication_year=int(year) if isinstance(year, int) else None,
        work_type=work.get("type"),
        language=language_code(work.get("language")),
        oa_status=(work.get("open_access") or {}).get("oa_status"),
        version=primary.get("version"),
        venue=source.get("display_name"),
        authors=authors,
        surnames=[key for key in (surname_key(name) for name in authors) if key],
        departments=departments,
        related_dois=related,
        match_basis=basis,
        source_updated=work.get("updated_date"),
        raw=raw,
    )


def deleted_work_ids(
    con: duckdb.DuckDBPyConnection, location: str, register_ids: Sequence[str]
) -> list[str] | None:
    """Register works listed in the snapshot's deletion log, or None when the snapshot has
    no log (releases before 2026-09-23 did not carry one)."""
    log_path = _join(location, "deleted_ids.csv.gz")
    if not is_remote(location) and not Path(log_path).exists():
        return None
    if not register_ids:
        return []
    load_values(con, "register_ids", register_ids)
    try:
        rows = con.execute(
            f"""
            SELECT DISTINCT r.value
            FROM read_csv({sql_str(log_path)}, header = true, auto_detect = false,
                          columns = {{'work_id': 'VARCHAR', 'deleted_date': 'VARCHAR'}})
                 AS d
            JOIN register_ids r ON r.value = regexp_replace(d.work_id, '^https://openalex.org/', '')
            """
        ).fetchall()
    except (duckdb.IOException, duckdb.HTTPException):
        log.warning("no deletion log at %s", log_path)
        return None
    return sorted(row[0] for row in rows)


def merged_work_ids(
    con: duckdb.DuckDBPyConnection, pattern: str, register_ids: Sequence[str]
) -> list[str]:
    """Register works merged away according to legacy ``merged_ids/works/*.csv.gz`` files
    (``merge_date,id,merge_into_id``). The merge target already carries the merged work's
    data, so the merged id is simply retired."""
    if not register_ids:
        return []
    load_values(con, "register_ids", register_ids)
    rows = con.execute(
        f"""
        SELECT DISTINCT r.value
        FROM read_csv({sql_str(pattern)}, header = true, auto_detect = false,
                      columns = {{'merge_date': 'VARCHAR', 'id': 'VARCHAR',
                                  'merge_into_id': 'VARCHAR'}})
             AS m
        JOIN register_ids r ON r.value = regexp_replace(m.id, '^https://openalex.org/', '')
        """
    ).fetchall()
    return sorted(row[0] for row in rows)


def iter_records(lines: Iterable[str], matcher: InstitutionMatcher):
    """Parses candidate lines and yields the works that are the institution's."""
    for line in lines:
        try:
            work = json.loads(line)
        except json.JSONDecodeError:
            log.warning("skipping a line that is not valid JSON")
            continue
        record = project_work(work, matcher)
        if record is not None and record.source_id:
            yield record

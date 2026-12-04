"""Crossref public data file stage.

Crossref publishes all of its metadata once a year. The 2026 file (nearly 180 million
records, 208 GB compressed) is JSON Lines, shipped as a ``.tar`` through Academic Torrents
and a requester-pays S3 bucket. Older releases shipped each file as one gzip JSON document
holding a list of records under ``items``. This module reads both shapes, either from a
folder of extracted files (scanned in parallel by DuckDB) or straight out of the ``.tar``
(streamed member by member, so the release never has to be unpacked to disk).

Crossref affiliation coverage is patchy, so besides affiliation names and ROR ids the scan
also keeps every record whose DOI the register already holds from OpenAlex or the
repository: Crossref is then the authority for that DOI's type, dates and relations.
"""

from __future__ import annotations

import gzip
import io
import json
import logging
import re
import tarfile
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

from .normalize import fold, language_code, normalize_doi, strip_markup, surname_key
from .records import InstitutionMatcher, SourceRecord
from .scan import FileStats, ScanResult

log = logging.getLogger(__name__)

_DOI_FIELD = re.compile(r'"DOI"\s*:\s*"([^"]*)"')

_TYPES = {
    "journal-article": "article",
    "proceedings-article": "conference-paper",
    "book-chapter": "book-chapter",
    "book-section": "book-chapter",
    "book-part": "book-chapter",
    "book": "book",
    "monograph": "book",
    "edited-book": "book",
    "reference-book": "book",
    "dissertation": "dissertation",
    "dataset": "dataset",
    "report": "report",
    "report-component": "report",
    "peer-review": "peer-review",
    "reference-entry": "reference-entry",
    "standard": "standard",
    "journal-issue": "other",
    "component": "other",
}

# Crossref relation types that tie two DOIs together as versions of one work.
_VERSION_RELATIONS = (
    "is-preprint-of",
    "has-preprint",
    "is-version-of",
    "has-version",
    "is-identical-to",
)

_LINE_SUFFIXES = (".jsonl.gz",)
_DOCUMENT_SUFFIXES = (".json.gz",)


@dataclass(frozen=True)
class DumpFiles:
    line_files: tuple[str, ...]
    document_files: tuple[str, ...]


def list_dump_files(folder: str | Path) -> DumpFiles:
    """The data files of an extracted release folder, split by shape."""
    paths = sorted(str(p) for p in Path(folder).rglob("*.gz"))
    return DumpFiles(
        line_files=tuple(p for p in paths if p.endswith(_LINE_SUFFIXES)),
        document_files=tuple(p for p in paths if p.endswith(_DOCUMENT_SUFFIXES)),
    )


def dump_identity(path: str | Path) -> str:
    """Identifies a release, so an unchanged release is not scanned twice."""
    path = Path(path)
    if path.is_file():
        stat = path.stat()
        return f"{path.name}:{stat.st_size}:{int(stat.st_mtime)}"
    files = sorted(path.rglob("*.gz"))
    return f"{path.name}:{len(files)}:{sum(f.stat().st_size for f in files)}"


def _year(record: dict) -> int | None:
    for key in ("issued", "published", "published-online", "published-print", "posted", "created"):
        parts = (record.get(key) or {}).get("date-parts") or []
        if parts and parts[0] and isinstance(parts[0][0], int):
            return parts[0][0]
    return None


def _work_type(record: dict) -> str:
    kind = record.get("type")
    if kind == "posted-content":
        return "preprint" if record.get("subtype") in (None, "preprint") else "other"
    return _TYPES.get(kind or "", "other")


def project_crossref(
    record: dict, matcher: InstitutionMatcher, known_dois: set[str] | frozenset[str] = frozenset()
) -> SourceRecord | None:
    """The register's view of a Crossref record, or None when it is not the institution's
    (neither an affiliation of ours nor a DOI the register already holds)."""
    doi = normalize_doi(record.get("DOI"))
    if not doi:
        return None
    bases: set[str] = set()
    departments: list[str] = []
    authors: list[str] = []
    surnames: list[str] = []
    for author in record.get("author") or []:
        given, family = author.get("given"), author.get("family")
        display = " ".join(part for part in (given, family) if part) or author.get("name")
        if display:
            authors.append(display)
        key = fold(family) if family else surname_key(author.get("name"))
        if key:
            surnames.append(key)
        ours = False
        names = []
        for affiliation in author.get("affiliation") or []:
            name = affiliation.get("name") or ""
            names.append(name)
            # Newer deposits carry identifiers for affiliations, ROR among them.
            for ident in affiliation.get("id") or []:
                if str(ident.get("id-type", "")).upper() == "ROR" and matcher.is_our_ror(
                    ident.get("id")
                ):
                    ours = True
                    bases.add("ror")
            if matcher.names_affiliation(name):
                ours = True
                bases.add("affiliation_name")
        if ours:
            for dep in matcher.departments_in(names):
                if dep not in departments:
                    departments.append(dep)
    if not bases and doi in known_dois:
        bases.add("doi")
    if not bases:
        return None
    basis = next(b for b in ("ror", "affiliation_name", "doi") if b in bases)

    related = []
    relations = record.get("relation") or {}
    for relation in _VERSION_RELATIONS:
        for target in relations.get(relation) or []:
            if str(target.get("id-type", "")).lower() == "doi":
                other = normalize_doi(target.get("id"))
                if other and other != doi and other not in related:
                    related.append(other)

    titles = record.get("title") or record.get("original-title") or []
    title = strip_markup(titles[0]).strip() if titles else None
    venues = record.get("container-title") or []
    work_type = _work_type(record)
    raw = {key: value for key, value in record.items() if key != "reference"}
    return SourceRecord(
        source="crossref",
        source_id=doi,
        title=title or None,
        doi=doi,
        publication_year=_year(record),
        work_type=work_type,
        language=language_code(record.get("language")),
        oa_status=None,  # Crossref does not assess open access; OpenAlex does
        version="submittedVersion" if work_type == "preprint" else "publishedVersion",
        venue=(venues[0] if venues else record.get("group-title")) or None,
        authors=authors,
        surnames=surnames,
        departments=departments,
        related_dois=related,
        match_basis=basis,
        source_updated=(record.get("indexed") or record.get("deposited") or {}).get("date-time"),
        raw=raw,
    )


def iter_records(
    lines: Iterable[str], matcher: InstitutionMatcher, known_dois: set[str] | frozenset[str]
) -> Iterator[SourceRecord]:
    for line in lines:
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            log.warning("skipping a line that is not valid JSON")
            continue
        record = project_crossref(item, matcher, known_dois)
        if record is not None:
            yield record


class TarStream:
    """Reads a release ``.tar`` member by member and keeps candidate lines.

    Python-speed rather than DuckDB-speed, but it needs no free disk for the unpacked
    release: the only option on a machine that cannot hold 200 GB twice.
    """

    def __init__(self, path: str | Path, matcher: InstitutionMatcher, known_dois: set[str]):
        self.path = Path(path)
        self.known_dois = known_dois
        parts = [re.escape(literal) for literal in matcher.literal_needles()]
        names = matcher.name_needle_pattern()
        if names:
            parts.append(names.removeprefix("(?i)"))
        self._text = re.compile("|".join(parts), re.IGNORECASE) if parts else None
        self.result = ScanResult()

    def _is_candidate(self, line: str) -> bool:
        if self._text is not None and self._text.search(line):
            return True
        if not self.known_dois:
            return False
        # Cheap test first: is any "DOI" value in the line known (funder and cited DOIs too)?
        if not any(
            match.group(1).lower() in self.known_dois for match in _DOI_FIELD.finditer(line)
        ):
            return False
        # Then only the record's own DOI counts, as in the DuckDB scan (see scan.py).
        try:
            own = json.loads(line).get("DOI")
        except ValueError:
            return False
        return isinstance(own, str) and own.lower() in self.known_dois

    def lines(self) -> Iterator[str]:
        with tarfile.open(self.path, mode="r|*") as archive:
            for member in archive:
                if not member.isfile() or not member.name.endswith(
                    _LINE_SUFFIXES + _DOCUMENT_SUFFIXES
                ):
                    continue
                handle = archive.extractfile(member)
                if handle is None:
                    continue
                count = kept = 0
                with gzip.GzipFile(fileobj=handle) as compressed:
                    if member.name.endswith(_LINE_SUFFIXES):
                        records: Iterable[str] = io.TextIOWrapper(compressed, encoding="utf-8")
                    else:
                        document = json.load(compressed)
                        records = (
                            json.dumps(item, ensure_ascii=False, separators=(",", ":"))
                            for item in document.get("items") or []
                        )
                    for line in records:
                        count += 1
                        if self._is_candidate(line):
                            kept += 1
                            yield line
                self.result.files.append(FileStats(member.name, count, kept))

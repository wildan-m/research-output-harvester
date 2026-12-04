"""The record shape every source stage produces, and the institution matcher they share."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field

from .config import Department, Institution
from .normalize import content_hash, fold, openalex_id, ror_id, title_key

SOURCES = ("openalex", "crossref", "repository")

# Why a record was taken into the register. Kept per record so the quality report can show
# how much of the register rests on identifiers and how much on printed names.
MATCH_BASES = ("ror", "institution_id", "affiliation_name", "doi", "repository")


@dataclass(slots=True)
class SourceRecord:
    """One record from one source, projected onto the fields the register compares."""

    source: str
    source_id: str
    title: str | None = None
    doi: str | None = None
    publication_year: int | None = None
    work_type: str | None = None
    language: str | None = None
    oa_status: str | None = None
    version: str | None = None
    venue: str | None = None
    authors: list[str] = field(default_factory=list)
    surnames: list[str] = field(default_factory=list)
    departments: list[str] = field(default_factory=list)
    related_dois: list[str] = field(default_factory=list)
    match_basis: str | None = None
    source_updated: str | None = None
    raw: dict | None = None

    @property
    def title_key(self) -> str | None:
        return title_key(self.title)

    @property
    def rid(self) -> str:
        """Register-wide record id: ``source:source_id``."""
        return f"{self.source}:{self.source_id}"

    def fingerprint(self) -> str:
        """Hash of the fields the register uses.

        Volatile source fields (citation counts, indexing timestamps) are left out on
        purpose: a record that was only re-indexed upstream is not counted as changed.
        """
        return content_hash(
            {
                "doi": self.doi,
                "title": self.title,
                "year": self.publication_year,
                "type": self.work_type,
                "language": self.language,
                "oa_status": self.oa_status,
                "version": self.version,
                "venue": self.venue,
                "authors": self.authors,
                "departments": sorted(self.departments),
                "related_dois": sorted(self.related_dois),
            }
        )


def _name_pattern(names: Iterable[str]) -> str | None:
    """Alternation of affiliation names that tolerates punctuation and spacing differences."""
    parts = []
    for name in names:
        words = [re.escape(word) for word in name.split()]
        if words:
            parts.append(r"[\s,.\-]+".join(words))
    return "(?:" + "|".join(parts) + ")" if parts else None


class InstitutionMatcher:
    """Decides whether an authorship or affiliation belongs to the institution, and which
    department it names."""

    def __init__(self, institution: Institution, departments: Iterable[Department] = ()):
        self.institution = institution
        self.ror_ids = {r for r in (ror_id(v) for v in institution.ror_ids) if r}
        self.openalex_ids = {i for i in (openalex_id(v) for v in institution.openalex_ids) if i}
        pattern = _name_pattern(institution.affiliation_names)
        self.name_pattern = pattern
        self._name_re = re.compile(pattern, re.IGNORECASE) if pattern else None
        self.departments = tuple(departments)
        self._department_terms = [
            (dep.name, [term for term in (fold(m) for m in dep.match) if term])
            for dep in self.departments
        ]
        self._set_departments = {
            spec: dep.name for dep in self.departments for spec in dep.oai_sets
        }

    # identifiers -------------------------------------------------------------------------
    def is_our_ror(self, value: str | None) -> bool:
        return ror_id(value) in self.ror_ids if value else False

    def is_our_openalex_id(self, value: str | None) -> bool:
        return openalex_id(value) in self.openalex_ids if value else False

    # printed names ------------------------------------------------------------------------
    def names_affiliation(self, text: str | None) -> bool:
        return bool(text and self._name_re and self._name_re.search(text))

    def departments_in(self, texts: Iterable[str]) -> list[str]:
        """Departments named in affiliation strings, in configuration order."""
        folded = [fold(text) for text in texts if text]
        found = []
        for name, terms in self._department_terms:
            if any(term in text for text in folded for term in terms):
                found.append(name)
        return found

    def departments_for_sets(self, set_specs: Iterable[str]) -> list[str]:
        found = []
        for spec in set_specs:
            name = self._set_departments.get(spec)
            if name and name not in found:
                found.append(name)
        return found

    # pre-filter needles -------------------------------------------------------------------
    def literal_needles(self) -> list[str]:
        """Case-sensitive substrings for the raw-line pre-filter: identifiers as they are
        printed in the dumps (ROR ids are lower case, OpenAlex ids upper case)."""
        needles = sorted(self.ror_ids) + sorted(self.openalex_ids)
        return [needle for needle in needles if needle]

    def name_needle_pattern(self) -> str | None:
        """Case-insensitive RE2 pattern for the raw-line pre-filter.

        Besides each name as written, the pattern also carries its JSON-escaped form
        (``\\u30cf...``), so a dump written with ASCII-only escaping is filtered correctly too.
        """
        names = list(self.institution.affiliation_names)
        escaped = []
        for name in names:
            ascii_form = name.encode("ascii", "backslashreplace").decode("ascii")
            ascii_form = re.sub(r"\\x([0-9a-f]{2})", r"\\u00\1", ascii_form)
            if ascii_form != name:
                escaped.append(re.escape(ascii_form))
        pattern = _name_pattern(names)
        alternatives = [p for p in [pattern, *escaped] if p]
        if not alternatives:
            return None
        return "(?i)(?:" + "|".join(alternatives) + ")"

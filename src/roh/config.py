"""Configuration: one YAML file per institution register.

Values of the form ``env:NAME`` are read from the environment, so connection strings
never have to live in the file.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import yaml


class ConfigError(ValueError):
    """The configuration file is missing a value or holds one of the wrong shape."""


@dataclass(frozen=True)
class Department:
    name: str
    match: tuple[str, ...] = ()
    oai_sets: tuple[str, ...] = ()


@dataclass(frozen=True)
class Institution:
    name: str
    ror_ids: tuple[str, ...] = ()
    openalex_ids: tuple[str, ...] = ()
    affiliation_names: tuple[str, ...] = ()


@dataclass(frozen=True)
class OpenAlexSource:
    snapshot: str | None = None
    s3_region: str = "us-east-1"
    merged_ids: str | None = None  # optional glob of legacy merged_ids/works/*.csv.gz files


@dataclass(frozen=True)
class CrossrefSource:
    dump: str | None = None
    api_lookup: bool = True
    api_base: str = "https://api.crossref.org"
    api_mailto: str | None = None
    api_rate_per_second: float = 5.0
    api_max_lookups: int = 2000
    api_recheck_days: int = 30


@dataclass(frozen=True)
class RepositorySource:
    endpoint: str | None = None
    metadata_prefix: str = "oai_dc"
    set_spec: str | None = None


@dataclass(frozen=True)
class LinkageSettings:
    accept: float = 0.90
    review: float = 0.75
    max_block: int = 500
    year_window: int = 1


@dataclass(frozen=True)
class Settings:
    institution: Institution
    departments: tuple[Department, ...] = ()
    openalex: OpenAlexSource = field(default_factory=OpenAlexSource)
    crossref: CrossrefSource = field(default_factory=CrossrefSource)
    repository: RepositorySource = field(default_factory=RepositorySource)
    linkage: LinkageSettings = field(default_factory=LinkageSettings)
    database_url: str | None = None
    work_dir: Path = Path("state")
    duckdb_threads: int | None = None
    duckdb_memory_limit: str | None = None

    def with_overrides(self, **changes: Any) -> Settings:
        """A copy with some top-level values replaced (used by the CLI flags)."""
        return replace(self, **changes)


def _resolve(value: Any) -> Any:
    if isinstance(value, str) and value.startswith("env:"):
        return os.environ.get(value[4:]) or None
    return value


def _strings(raw: Any, where: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        raise ConfigError(f"{where} must be a list of strings")
    return tuple(item.strip() for item in raw if item.strip())


def _section(raw: dict[str, Any], key: str) -> dict[str, Any]:
    value = raw.get(key) or {}
    if not isinstance(value, dict):
        raise ConfigError(f"{key} must be a mapping")
    return value


def load_settings(path: str | Path) -> Settings:
    """Reads and validates a configuration file."""
    path = Path(path)
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except FileNotFoundError as exc:
        raise ConfigError(f"configuration file not found: {path}") from exc
    if not isinstance(raw, dict):
        raise ConfigError("the configuration file must hold a mapping")

    inst = _section(raw, "institution")
    if not inst.get("name"):
        raise ConfigError("institution.name is required")
    institution = Institution(
        name=str(inst["name"]),
        ror_ids=_strings(inst.get("ror_ids"), "institution.ror_ids"),
        openalex_ids=_strings(inst.get("openalex_ids"), "institution.openalex_ids"),
        affiliation_names=_strings(inst.get("affiliation_names"), "institution.affiliation_names"),
    )
    if not (institution.ror_ids or institution.openalex_ids or institution.affiliation_names):
        raise ConfigError(
            "the institution needs at least one ROR id, OpenAlex id or affiliation name"
        )

    departments = []
    for index, dep in enumerate(raw.get("departments") or []):
        if not isinstance(dep, dict) or not dep.get("name"):
            raise ConfigError(f"departments[{index}] needs a name")
        departments.append(
            Department(
                name=str(dep["name"]),
                match=_strings(dep.get("match"), f"departments[{index}].match"),
                oai_sets=_strings(dep.get("oai_sets"), f"departments[{index}].oai_sets"),
            )
        )

    sources = _section(raw, "sources")
    oa = sources.get("openalex") or {}
    cr = sources.get("crossref") or {}
    repo = sources.get("repository") or {}
    link = _section(raw, "linkage")
    storage = _section(raw, "storage")

    linkage = LinkageSettings(
        accept=float(link.get("accept", 0.90)),
        review=float(link.get("review", 0.75)),
        max_block=int(link.get("max_block", 500)),
        year_window=int(link.get("year_window", 1)),
    )
    if not 0 < linkage.review <= linkage.accept <= 1:
        raise ConfigError("linkage thresholds must satisfy 0 < review <= accept <= 1")

    threads = storage.get("duckdb_threads")
    return Settings(
        institution=institution,
        departments=tuple(departments),
        openalex=OpenAlexSource(
            snapshot=_resolve(oa.get("snapshot")),
            s3_region=str(oa.get("s3_region", "us-east-1")),
            merged_ids=_resolve(oa.get("merged_ids")),
        ),
        crossref=CrossrefSource(
            dump=_resolve(cr.get("dump")),
            api_lookup=bool(cr.get("api_lookup", True)),
            api_base=str(cr.get("api_base", "https://api.crossref.org")).rstrip("/"),
            api_mailto=_resolve(cr.get("api_mailto")),
            api_rate_per_second=float(cr.get("api_rate_per_second", 5.0)),
            api_max_lookups=int(cr.get("api_max_lookups", 2000)),
            api_recheck_days=int(cr.get("api_recheck_days", 30)),
        ),
        repository=RepositorySource(
            endpoint=_resolve(repo.get("endpoint")),
            metadata_prefix=str(repo.get("metadata_prefix", "oai_dc")),
            set_spec=repo.get("set"),
        ),
        linkage=linkage,
        database_url=_resolve(storage.get("database_url")),
        work_dir=Path(_resolve(storage.get("work_dir")) or "state"),
        duckdb_threads=int(threads) if threads else None,
        duckdb_memory_limit=storage.get("duckdb_memory_limit") or None,
    )

"""Synthetic corpus for the tests, the local run and the benchmark.

Everything in it is invented: the institution (Harrowfield Institute of Technology), the
other institutions, every identifier and every person. ROR ids contain letters ROR never
issues, DOIs sit under Crossref's 10.5555 test prefix, OpenAlex ids are made up (those
checked return 404 from the OpenAlex API), the repository lives under the reserved ``.test``
domain, and all authors are named "Test Author N".

The institution's papers are hidden among background works of other institutions and
written in the real file shapes: OpenAlex snapshot partitions with a manifest and a deletion
log, Crossref public data file JSON Lines, OAI-PMH records and Crossref REST API answers.
They cover the cases the register has to get right: the same paper in three sources, titles
in Japanese, Chinese, Russian, German, French and Spanish, affiliations printed in those
languages and only by name, preprints linked by a Crossref relation, by an OpenAlex location
or only by a similar title, a repository record that only nearly matches, two registered
versions that must stay apart, a JSON line written with ASCII-only escaping, a title that
merely mentions the institution, and DOIs Crossref does not hold.

There are two releases so incremental runs can be checked: release 2 adds partitions, moves
two works into newer partitions (one changed, one only re-indexed), deletes a work, adds a
paper and changes the repository.
"""

from __future__ import annotations

import gzip
import json
import random
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import yaml

HIT_NAME = "Harrowfield Institute of Technology"
HIT_ROR = "https://ror.org/0harrow00"
HIT_OPENALEX = "https://openalex.org/I9000000001"
REPOSITORY_HOST = "repository.harrowfield.test"

OTHER_INSTITUTIONS = (
    ("https://openalex.org/I9000000101", "https://ror.org/0northm00", "Northmere University", "GB"),
    ("https://openalex.org/I9000000102", "https://ror.org/0kestrel0", "Kestrel Polytechnic", "DE"),
    (
        "https://openalex.org/I9000000103",
        "https://ror.org/0vellan00",
        "Vellan Medical School",
        "JP",
    ),
    ("https://openalex.org/I9000000104", "https://ror.org/0quarry00", "Quarrington College", "US"),
)

AFFILIATIONS = {
    "civil_en": f"Department of Civil Engineering, {HIT_NAME}, Harrowfield",
    "computing_en": f"School of Computing, {HIT_NAME}, Harrowfield",
    "computing_variant": "School of Computing, Harrowfield Inst. of Technology",
    "life_en": f"School of Life Sciences, {HIT_NAME}",
    "civil_ja": "ハロウフィールド工科大学 土木工学科",
    "computing_ja": "ハロウフィールド工科大学 情報工学科",
    "civil_ru": "Кафедра строительства, Харроуфилдский технологический институт",
    "chemistry_de": "Fachbereich Chemie, Technische Hochschule Harrowfield",
    "physics_fr": "Département de physique, Institut de Technologie de Harrowfield",
    "life_es": "Departamento de Biología, Instituto Tecnológico de Harrowfield",
    "economics_zh": "哈罗菲尔德理工学院 经济学系",
}

RELEASE_DATES = {1: "2026-06-15", 2: "2026-09-14"}
PARTITIONS_RELEASE_1 = ("2025-11-03", "2026-01-12", "2026-03-20", "2026-05-02", "2026-06-15")
PARTITIONS_ADDED_IN_RELEASE_2 = ("2026-07-22", "2026-09-14")
JOURNAL = "Journal of Applied Test Engineering"

_WORDS = """
analysis model data system method study effect structure process design network control
learning performance measurement surface flow temperature energy material response signal
behaviour framework evaluation dynamic thermal optical neural stochastic adaptive robust
efficient scalable distributed nonlinear spectral quantum molecular cellular genetic
clinical urban coastal seismic acoustic magnetic electric chemical biological numerical
experimental theoretical comparative longitudinal regional global local spatial temporal
estimation prediction detection classification segmentation optimisation simulation
synthesis characterisation assessment monitoring inference reconstruction calibration
validation integration transport diffusion corrosion fatigue fracture stress strain porosity
permeability viscosity conductivity resistance stability uncertainty variability sensitivity
resilience sustainability efficiency accuracy reliability complexity concrete steel timber
polymer ceramic composite alloy membrane catalyst electrode sensor protein enzyme bacteria
virus tissue neuron gene receptor antibody vaccine pathogen policy market labour housing
education health migration inequality productivity trade river aquifer glacier wetland
forest soil sediment ocean atmosphere climate rainfall under across within between towards
beyond during after before among through against
""".split()

_CONCEPTS = (
    "Engineering",
    "Materials science",
    "Computer science",
    "Chemistry",
    "Physics",
    "Biology",
    "Medicine",
    "Economics",
    "Geology",
    "Environmental science",
    "Mathematics",
    "Psychology",
    "Sociology",
    "Geography",
    "Political science",
    "Art",
    "History",
    "Philosophy",
    "Business",
)


# --------------------------------------------------------------------------------------------
# filler shared by the institution's works and the background works


def _abstract_index(rng: random.Random, words: int) -> dict[str, list[int]]:
    index: dict[str, list[int]] = {}
    for position in range(words):
        index.setdefault(rng.choice(_WORDS), []).append(position)
    return index


def _filler(rng: random.Random) -> dict:
    """The large fields every OpenAlex work carries, sized like the real snapshot's."""
    return {
        "abstract_inverted_index": _abstract_index(rng, rng.randint(90, 230)),
        "referenced_works": [
            f"https://openalex.org/W{rng.randint(1_000_000_000, 4_999_999_999)}"
            for _ in range(rng.randint(0, 45))
        ],
        "related_works": [
            f"https://openalex.org/W{rng.randint(1_000_000_000, 4_999_999_999)}" for _ in range(10)
        ],
        "concepts": [
            {
                "id": f"https://openalex.org/C{rng.randint(10_000, 9_999_999)}",
                "wikidata": f"https://www.wikidata.org/wiki/Q{rng.randint(100, 9_999_999)}",
                "display_name": rng.choice(_CONCEPTS),
                "level": rng.randint(0, 3),
                "score": round(rng.random(), 6),
            }
            for _ in range(rng.randint(4, 12))
        ],
        "topics": [
            {
                "id": f"https://openalex.org/T{rng.randint(10_000, 14_999)}",
                "display_name": " ".join(rng.choice(_WORDS) for _ in range(4)).title(),
                "score": round(rng.random(), 4),
                "subfield": {"id": f"https://openalex.org/subfields/{rng.randint(1000, 3699)}"},
                "field": {"id": f"https://openalex.org/fields/{rng.randint(11, 36)}"},
                "domain": {"id": f"https://openalex.org/domains/{rng.randint(1, 4)}"},
            }
            for _ in range(rng.randint(1, 3))
        ],
        "keywords": [
            {"id": f"https://openalex.org/keywords/{w}", "display_name": w, "score": 0.5}
            for w in rng.sample(_WORDS, rng.randint(2, 6))
        ],
        "counts_by_year": [
            {"year": 2026 - i, "cited_by_count": rng.randint(0, 40)}
            for i in range(rng.randint(0, 6))
        ],
    }


def _institution(openalex_id: str, ror: str, name: str, country: str) -> dict:
    return {
        "id": openalex_id,
        "display_name": name,
        "ror": ror,
        "country_code": country,
        "type": "education",
        "lineage": [openalex_id],
    }


HIT_INSTITUTION = _institution(HIT_OPENALEX, HIT_ROR, HIT_NAME, "GB")


def _authorship(number: int, position: str, institutions: list[dict], raw: list[str]) -> dict:
    name = f"Test Author {number}"
    return {
        "author_position": position,
        "author": {
            "id": f"https://openalex.org/A{9_000_000_000 + number}",
            "display_name": name,
            "orcid": None,
        },
        "institutions": institutions,
        "countries": sorted({i["country_code"] for i in institutions}),
        "is_corresponding": position == "first",
        "raw_author_name": name,
        "raw_affiliation_strings": raw,
        "affiliations": [
            {"raw_affiliation_string": text, "institution_ids": [i["id"] for i in institutions]}
            for text in raw
        ],
    }


def _location(doi: str | None, venue: str, version: str, kind: str, landing: str | None) -> dict:
    return {
        "id": f"doi:{doi}" if doi else f"pmh:{landing}",
        "doi": f"https://doi.org/{doi}" if doi else None,
        "is_oa": version != "publishedVersion",
        "landing_page_url": f"https://doi.org/{doi}" if doi else landing,
        "pdf_url": None,
        "source": {
            "id": "https://openalex.org/S9000000001" if kind == "journal" else None,
            "display_name": venue,
            "type": kind,
        },
        "license": None,
        "version": version,
        "is_accepted": version != "submittedVersion",
        "is_published": version == "publishedVersion",
    }


def openalex_work(
    work_id: str,
    title: str,
    year: int,
    authors: Sequence[int],
    affiliation: str,
    *,
    doi: str | None = None,
    ror: bool = True,
    language: str = "en",
    work_type: str = "article",
    version: str = "publishedVersion",
    oa_status: str = "closed",
    updated: str = "2026-01-12",
    venue: str = JOURNAL,
    preprint_dois: Sequence[str] = (),
    cited_by: int = 4,
) -> dict:
    """An OpenAlex work by the institution. The last of three or more authors is a
    co-author from another institution, as in most real papers."""
    rng = random.Random(work_id)
    authorships = []
    for index, number in enumerate(authors):
        position = "first" if index == 0 else ("last" if index == len(authors) - 1 else "middle")
        if index == len(authors) - 1 and len(authors) >= 3:
            other = _institution(*OTHER_INSTITUTIONS[0])
            authorships.append(
                _authorship(number, position, [other], [f"{other['display_name']}, Northmere"])
            )
        else:
            authorships.append(
                _authorship(number, position, [HIT_INSTITUTION] if ror else [], [affiliation])
            )
    kind = "repository" if work_type == "dataset" else "journal"
    primary = _location(doi, venue, version, kind, f"https://{REPOSITORY_HOST}/{work_id}")
    locations = [primary] + [
        _location(d, "TestRxiv", "submittedVersion", "repository", None) for d in preprint_dois
    ]
    return {
        "id": f"https://openalex.org/{work_id}",
        "doi": f"https://doi.org/{doi}" if doi else None,
        "title": title,
        "display_name": title,
        "publication_year": year,
        "publication_date": f"{year}-03-01",
        "ids": {"openalex": f"https://openalex.org/{work_id}"}
        | ({"doi": f"https://doi.org/{doi}"} if doi else {}),
        "language": language,
        "type": work_type,
        "open_access": {
            "is_oa": oa_status != "closed",
            "oa_status": oa_status,
            "oa_url": None,
            "any_repository_has_fulltext": oa_status == "green",
        },
        "authorships": authorships,
        "primary_location": primary,
        "locations": locations,
        "locations_count": len(locations),
        "best_oa_location": None,
        "cited_by_count": cited_by,
        **_filler(rng),
        "is_retracted": False,
        "is_paratext": False,
        "created_date": f"{year}-03-05",
        "updated_date": f"{updated}T05:12:44.118903",
    }


def background_work(
    rng: random.Random, serial: int, updated: str, title: str | None = None
) -> dict:
    """A work by other institutions."""
    work_id = f"W{8_000_000_000 + serial}"
    year = rng.randint(1990, 2026)
    count = rng.choice((1, 2, 2, 3, 3, 4, 4, 5, 6, 8, 12))
    authorships = []
    for index in range(count):
        oa_id, ror, name, country = rng.choice(OTHER_INSTITUTIONS)
        department = " ".join(rng.choice(_WORDS) for _ in range(2)).title()
        raw = f"Department of {department}, {name}"
        position = "first" if index == 0 else ("last" if index == count - 1 else "middle")
        authorships.append(
            _authorship(
                10_000 + rng.randint(0, 999_999),
                position,
                [_institution(oa_id, ror, name, country)],
                [raw],
            )
        )
    title = title or " ".join(rng.choice(_WORDS) for _ in range(rng.randint(6, 14))).capitalize()
    doi = f"10.5555/bg.{serial}" if rng.random() < 0.85 else None
    venue = " ".join(rng.choice(_WORDS) for _ in range(3)).title()
    primary = _location(doi, venue, "publishedVersion", "journal", f"https://example.test/{serial}")
    return {
        "id": f"https://openalex.org/{work_id}",
        "doi": f"https://doi.org/{doi}" if doi else None,
        "title": title,
        "display_name": title,
        "publication_year": year,
        "publication_date": f"{year}-06-01",
        "ids": {"openalex": f"https://openalex.org/{work_id}"},
        "language": "en",
        "type": "article",
        "open_access": {"is_oa": False, "oa_status": "closed", "oa_url": None},
        "authorships": authorships,
        "primary_location": primary,
        "locations": [primary],
        "locations_count": 1,
        "best_oa_location": None,
        "cited_by_count": rng.randint(0, 200),
        **_filler(rng),
        "is_retracted": False,
        "is_paratext": False,
        "created_date": f"{year}-06-05",
        "updated_date": f"{updated}T03:00:00.000000",
    }


# --------------------------------------------------------------------------------------------
# Crossref


def crossref_record(
    doi: str,
    title: str,
    year: int,
    authors: Sequence[int],
    *,
    affiliation: str | None = None,
    ror: bool = False,
    kind: str = "journal-article",
    relations: dict | None = None,
    language: str = "en",
    venue: str = JOURNAL,
    funder: bool = False,
    references: Sequence[str] = (),
    month: int = 3,
) -> dict:
    """A Crossref record, keys in the order Crossref serialises them (``funder`` comes
    before ``DOI``, which matters to anything reading raw lines)."""
    affiliations = []
    if affiliation:
        entry: dict = {"name": affiliation}
        if ror:
            entry["id"] = [{"id": HIT_ROR, "id-type": "ROR", "asserted-by": "publisher"}]
        affiliations.append(entry)
    record: dict = {
        "indexed": {"date-parts": [[2026, 3, 30]], "date-time": "2026-03-30T04:11:09Z"},
        "reference-count": len(references),
        "publisher": "Test Publisher",
    }
    if funder:
        record["funder"] = [
            {
                "DOI": "10.13039/599999999",
                "name": "Test Research Council",
                "doi-asserted-by": "publisher",
                "award": ["TRC-0001"],
            }
        ]
    record |= {
        "content-domain": {"domain": [], "crossmark-restriction": False},
        "DOI": doi,
        "type": kind,
        "created": {
            "date-parts": [[year, month, 2]],
            "date-time": f"{year}-{month:02d}-02T09:00:00Z",
        },
        "source": "Crossref",
        "is-referenced-by-count": 2,
        "title": [title],
        "prefix": doi.split("/", 1)[0],
        "author": [
            {
                "given": "Test",
                "family": f"Author {number}",
                "sequence": "first" if index == 0 else "additional",
                "affiliation": affiliations,
            }
            for index, number in enumerate(authors)
        ],
        "member": "99999",
    }
    if references:
        record["reference"] = [
            {"key": f"ref{i}", "doi-asserted-by": "crossref", "DOI": target}
            for i, target in enumerate(references)
        ]
    if kind == "posted-content":
        record |= {
            "group-title": "TestRxiv",
            "subtype": "preprint",
            "posted": {"date-parts": [[year, month, 1]]},
        }
    else:
        record["container-title"] = [venue]
    record |= {
        "language": language,
        "deposited": {
            "date-parts": [[year, month, 3]],
            "date-time": f"{year}-{month:02d}-03T00:00:00Z",
        },
        "issued": {"date-parts": [[year, month]]},
        "published": {"date-parts": [[year, month]]},
        "URL": f"https://doi.org/{doi}",
        "relation": relations or {},
    }
    return record


def _words(rng: random.Random, low: int, high: int) -> str:
    return " ".join(rng.choice(_WORDS) for _ in range(rng.randint(low, high)))


def background_crossref(rng: random.Random, serial: int, cites: Sequence[str] = ()) -> dict:
    """A record by other institutions, with the bulky parts real deposits carry (abstract,
    licence and full-text links, a reference list with cited DOIs and unstructured text)."""
    count = rng.randint(1, 6)
    _oa_id, _ror, name, _country = rng.choice(OTHER_INSTITUTIONS)
    record = crossref_record(
        f"10.5555/cr.{serial}",
        _words(rng, 6, 14).capitalize(),
        rng.randint(1990, 2026),
        [20_000 + rng.randint(0, 999_999) for _ in range(count)],
        affiliation=f"{name}, Department of {rng.choice(_WORDS).title()}",
        venue=_words(rng, 3, 3).title(),
        funder=rng.random() < 0.3,
        month=rng.randint(1, 12),
    )
    cited = [*cites, *(f"10.5555/bg.{rng.randint(1, 10**7)}" for _ in range(rng.randint(0, 35)))]
    record["reference-count"] = len(cited)
    record["reference"] = [
        {
            "key": f"10.5555/cr.{serial}_bib{i}",
            "first-page": str(rng.randint(1, 900)),
            "article-title": _words(rng, 5, 12),
            "volume": str(rng.randint(1, 80)),
            "author": f"Author {rng.randint(1, 10**6)}",
            "year": str(rng.randint(1950, 2026)),
            "journal-title": _words(rng, 2, 4).title(),
            "DOI": target,
            "doi-asserted-by": "crossref",
        }
        for i, target in enumerate(cited)
    ]
    if rng.random() < 0.6:
        record["abstract"] = f"<jats:p>{_words(rng, 80, 220)}</jats:p>"
    record["license"] = [
        {
            "start": {"date-parts": [[2020, 1, 1]], "date-time": "2020-01-01T00:00:00Z"},
            "content-version": "vor",
            "delay-in-days": 0,
            "URL": "https://creativecommons.org/licenses/by/4.0/",
        }
    ]
    record["link"] = [
        {
            "URL": f"https://publisher.example.test/pdf/{serial}",
            "content-type": "application/pdf",
            "content-version": "vor",
            "intended-application": "text-mining",
        }
    ]
    return record


# --------------------------------------------------------------------------------------------
# repository


@dataclass(frozen=True)
class RepoRecord:
    identifier: str
    datestamp: str
    sets: tuple[str, ...] = ()
    metadata: dict[str, list[str]] = field(default_factory=dict)
    deleted: bool = False

    def to_json(self) -> dict:
        return {
            "identifier": self.identifier,
            "datestamp": self.datestamp,
            "sets": list(self.sets),
            "metadata": self.metadata,
            "deleted": self.deleted,
        }

    @classmethod
    def from_json(cls, data: dict) -> RepoRecord:
        return cls(
            data["identifier"],
            data["datestamp"],
            tuple(data.get("sets") or ()),
            data.get("metadata") or {},
            bool(data.get("deleted")),
        )


def repository_id(number: int) -> str:
    return f"oai:{REPOSITORY_HOST}:{number}"


def repo_record(
    number: int,
    title: str,
    *,
    year: int,
    creators: Sequence[int],
    datestamp: str,
    sets: Sequence[str],
    types: Sequence[str],
    doi: str | None = None,
    doi_in: str = "identifier",
    language: str = "eng",
    open_access: bool = True,
) -> RepoRecord:
    """An oai_dc record as DSpace-style repositories expose it: creators as "Family, Given",
    OpenAIRE vocabulary in dc:type and dc:rights, the DOI in dc:identifier or dc:relation."""
    identifiers = [f"https://{REPOSITORY_HOST}/handle/123456789/{number}"]
    metadata: dict[str, list[str]] = {
        "title": [title],
        "creator": [f"Author {n}, Test" for n in creators],
        "date": [f"{year}"],
        "type": [f"info:eu-repo/semantics/{t}" for t in types],
        "identifier": identifiers,
        "language": [language],
        "publisher": [HIT_NAME],
    }
    if doi and doi_in == "identifier":
        identifiers.append(f"https://doi.org/{doi}")
    elif doi:
        metadata["relation"] = [f"info:eu-repo/semantics/altIdentifier/doi/{doi}"]
    if open_access:
        metadata["rights"] = ["info:eu-repo/semantics/openAccess"]
    return RepoRecord(repository_id(number), datestamp, tuple(sets), metadata)


def deleted_repo_record(number: int, datestamp: str, sets: Sequence[str]) -> RepoRecord:
    return RepoRecord(repository_id(number), datestamp, tuple(sets), {}, deleted=True)


# --------------------------------------------------------------------------------------------
# the scenario


@dataclass
class Release:
    number: int
    date: str
    partitions: dict[str, list[dict]]
    deleted: list[tuple[str, str]]
    repository: list[RepoRecord]
    ascii_only: set[str] = field(default_factory=set)  # works written with \\u escapes


@dataclass
class Corpus:
    releases: dict[int, Release]
    crossref_file: list[dict]
    crossref_api: dict[str, dict]


def _papers(release: int) -> dict[str, tuple[str, dict]]:
    """The institution's OpenAlex works in a release: key -> (partition date, work)."""
    a = AFFILIATIONS
    p1_updated = "2026-07-22" if release == 2 else "2026-01-12"
    p2_updated = "2026-09-14" if release == 2 else "2026-03-20"
    works = {
        # same paper in all three sources; release 2 changes its open-access status
        "P1": openalex_work(
            "W9000000001",
            "Chloride diffusion in recycled aggregate concrete under cyclic wetting",
            2024,
            (1, 2, 3),
            a["civil_en"],
            doi="10.5555/hit-j.2024.001",
            oa_status="green" if release == 2 else "closed",
            updated=p1_updated,
        ),
        # Japanese title; the affiliation is only printed, OpenAlex did not resolve it;
        # release 2 only re-indexes it (citation count), which must not count as a change
        "P2": openalex_work(
            "W9000000002",
            "再生骨材コンクリートにおける塩化物イオンの拡散",
            2024,
            (4, 5),
            a["civil_ja"],
            doi="10.5555/hit-j.2024.002",
            ror=False,
            language="ja",
            updated=p2_updated,
            cited_by=9 if release == 2 else 4,
        ),
        # published version; its preprint is linked by a Crossref is-preprint-of relation
        "P3": openalex_work(
            "W9000000003",
            "Graph neural surrogates for groundwater flow in fractured rock",
            2024,
            (6, 7),
            a["computing_en"],
            doi="10.5555/hit-j.2024.003",
        ),
        # preprint and published version as separate works, linked only by title and authors
        "P4-preprint": openalex_work(
            "W9000000004",
            "Low-cost seismic sensing with smartphone accelerometers: a field study",
            2024,
            (8, 9, 10),
            a["civil_en"],
            doi="10.5555/hit-pre.2024.004",
            work_type="preprint",
            version="submittedVersion",
            venue="TestRxiv",
        ),
        "P4": openalex_work(
            "W9000000005",
            "Low-cost seismic sensing with smartphone accelerometers",
            2025,
            (8, 9, 10),
            a["civil_en"],
            doi="10.5555/hit-j.2025.004",
        ),
        # OpenAlex lists the preprint's DOI among the work's locations
        "P5": openalex_work(
            "W9000000006",
            "Hydrogen embrittlement of additively manufactured steel lattices",
            2025,
            (11, 12),
            a["civil_en"],
            doi="10.5555/hit-j.2025.006",
            preprint_dois=("10.5555/hit-pre.2024.006",),
        ),
        # a repository poster with a similar title: lands in the review queue
        "P6": openalex_work(
            "W9000000007",
            "Thermal performance of timber facades in cold climates",
            2023,
            (13, 14),
            a["civil_en"],
            doi="10.5555/hit-j.2023.007",
        ),
        # conference paper and journal version: same title, two DOIs, two works
        "P7-conference": openalex_work(
            "W9000000008",
            "Corrosion monitoring of steel bridges with fibre optic sensors",
            2022,
            (15, 16),
            a["civil_en"],
            doi="10.5555/hit-conf.2022.008",
            venue="Proceedings of the Test Conference on Structures",
        ),
        "P7": openalex_work(
            "W9000000009",
            "Corrosion monitoring of steel bridges with fibre optic sensors",
            2022,
            (15, 16),
            a["civil_en"],
            doi="10.5555/hit-j.2022.009",
        ),
        "P8": openalex_work(
            "W9000000010",
            "Моделирование морозного пучения грунтов основания",
            2023,
            (17, 18),
            a["civil_ru"],
            doi="10.5555/hit-j.2023.010",
            ror=False,
            language="ru",
        ),
        "P9": openalex_work(
            "W9000000011",
            "Über die Stabilität von Perowskit-Solarzellen unter Feuchtigkeit",
            2024,
            (19, 20),
            a["chemistry_de"],
            doi="10.5555/hit-j.2024.011",
            language="de",
        ),
        "P10": openalex_work(
            "W9000000012",
            "城市更新中的住房价格与通勤时间",
            2025,
            (21, 22),
            a["economics_zh"],
            doi="10.5555/hit-j.2025.012",
            ror=False,
            language="zh",
        ),
        # no DOI, affiliation printed with an abbreviation; deleted upstream in release 2
        "P11": openalex_work(
            "W9000000013",
            "Acoustic emission signatures of fatigue cracks in welded joints",
            2021,
            (23, 24),
            a["computing_variant"],
            ror=False,
        ),
        # written with ASCII-only escaping, so its Japanese affiliation is \\u30cf...
        "P12": openalex_work(
            "W9000000014",
            "Daylight glare assessment in lecture halls",
            2022,
            (25, 26),
            a["computing_ja"],
            doi="10.5555/hit-j.2022.014",
            ror=False,
        ),
        # a dataset whose DOI is not a Crossref DOI (the REST API answers 404)
        "P15": openalex_work(
            "W9000000016",
            "Field measurements of chloride profiles in harbour piers",
            2024,
            (1, 27),
            a["civil_en"],
            doi="10.5555/hit-data.2024.016",
            work_type="dataset",
        ),
        "P16": openalex_work(
            "W9000000017",
            "Diversidad microbiana en suelos de humedales restaurados",
            2023,
            (28, 29),
            a["life_es"],
            doi="10.5555/hit-j.2023.017",
            language="es",
        ),
        "P17": openalex_work(
            "W9000000018",
            "Mesure du rayonnement cosmique au sol avec des scintillateurs plastiques",
            2022,
            (30, 31),
            a["physics_fr"],
            doi="10.5555/hit-j.2022.018",
            language="fr",
        ),
    }
    partitions = {
        "P1": p1_updated,
        "P2": p2_updated,
        "P3": "2026-01-12",
        "P4-preprint": "2026-03-20",
        "P4": "2026-05-02",
        "P5": "2026-03-20",
        "P6": "2026-01-12",
        "P7-conference": "2026-03-20",
        "P7": "2026-03-20",
        "P8": "2025-11-03",
        "P9": "2026-05-02",
        "P10": "2026-06-15",
        "P11": "2025-11-03",
        "P12": "2026-05-02",
        "P15": "2026-05-02",
        "P16": "2026-06-15",
        "P17": "2025-11-03",
    }
    if release == 2:
        del works["P11"]
        works["P14"] = openalex_work(
            "W9000000015",
            "Self-healing bacterial mortar for masonry repair",
            2026,
            (32, 33),
            a["life_en"],
            doi="10.5555/hit-j.2026.015",
            updated="2026-09-14",
        )
        partitions["P14"] = "2026-09-14"
    return {key: (partitions[key], work) for key, work in works.items()}


def _crossref_file() -> list[dict]:
    """The institution's records in the annual Crossref file (cut in spring 2026)."""
    a = AFFILIATIONS
    return [
        crossref_record(
            "10.5555/hit-j.2024.001",
            "Chloride diffusion in recycled aggregate concrete under cyclic wetting",
            2024,
            (1, 2, 3),
            affiliation=a["civil_en"],
        ),
        # no affiliations deposited: kept because the DOI is in the register; funder first
        crossref_record(
            "10.5555/HIT-J.2024.002",
            "再生骨材コンクリートにおける塩化物イオンの拡散",
            2024,
            (4, 5),
            language="ja",
            funder=True,
        ),
        crossref_record(
            "10.5555/hit-j.2024.003",
            "Graph neural surrogates for groundwater flow in fractured rock",
            2024,
            (6, 7),
            affiliation=a["computing_en"],
        ),
        crossref_record(
            "10.5555/hit-pre.2023.003",
            "Graph neural surrogates for groundwater flow in fractured rock masses",
            2023,
            (6, 7),
            affiliation=a["computing_en"],
            kind="posted-content",
            relations={
                "is-preprint-of": [
                    {"id-type": "doi", "id": "10.5555/hit-j.2024.003", "asserted-by": "subject"}
                ]
            },
        ),
        crossref_record(
            "10.5555/hit-pre.2024.004",
            "Low-cost seismic sensing with smartphone accelerometers: a field study",
            2024,
            (8, 9, 10),
            kind="posted-content",
        ),
        crossref_record(
            "10.5555/hit-j.2025.004",
            "Low-cost seismic sensing with smartphone accelerometers",
            2025,
            (8, 9, 10),
            affiliation=a["civil_en"],
            funder=True,
        ),
        crossref_record(
            "10.5555/hit-j.2025.006",
            "Hydrogen embrittlement of additively manufactured steel lattices",
            2025,
            (11, 12),
            affiliation="Department of Civil Engineering",
            ror=True,
        ),
        crossref_record(
            "10.5555/hit-pre.2024.006",
            "Hydrogen embrittlement of additively manufactured steel lattices",
            2024,
            (11, 12),
            kind="posted-content",
        ),
        crossref_record(
            "10.5555/hit-j.2023.007",
            "Thermal performance of timber facades in cold climates",
            2023,
            (13, 14),
            affiliation=a["civil_en"],
        ),
        crossref_record(
            "10.5555/hit-conf.2022.008",
            "Corrosion monitoring of steel bridges with fibre optic sensors",
            2022,
            (15, 16),
            affiliation=a["civil_en"],
            kind="proceedings-article",
            venue="Proceedings of the Test Conference on Structures",
        ),
        crossref_record(
            "10.5555/hit-j.2022.009",
            "Corrosion monitoring of steel bridges with fibre optic sensors",
            2022,
            (15, 16),
            affiliation=a["civil_en"],
        ),
        crossref_record(
            "10.5555/hit-j.2023.010",
            "Моделирование морозного пучения грунтов основания",
            2023,
            (17, 18),
            affiliation=a["civil_ru"],
            language="ru",
        ),
        crossref_record(
            "10.5555/hit-j.2024.011",
            "Über die Stabilität von <i>Perowskit</i>-Solarzellen unter Feuchtigkeit",
            2024,
            (19, 20),
            affiliation=a["chemistry_de"],
            language="de",
        ),
        crossref_record(
            "10.5555/hit-j.2025.012",
            "城市更新中的住房价格与通勤时间",
            2025,
            (21, 22),
            language="zh",
        ),
        crossref_record(
            "10.5555/hit-j.2023.017",
            "Diversidad microbiana en suelos de humedales restaurados",
            2023,
            (28, 29),
            language="es",
            funder=True,
        ),
        crossref_record(
            "10.5555/hit-j.2022.018",
            "Mesure du rayonnement cosmique au sol avec des scintillateurs plastiques",
            2022,
            (30, 31),
            affiliation=a["physics_fr"],
            language="fr",
        ),
    ]


def _crossref_late() -> list[dict]:
    """Records Crossref holds that are not in the annual file (deposited after it was cut)."""
    a = AFFILIATIONS
    return [
        crossref_record(
            "10.5555/hit-j.2022.014",
            "Daylight glare assessment in lecture halls",
            2022,
            (25, 26),
            affiliation=a["computing_ja"],
        ),
        crossref_record(
            "10.5555/hit-j.2026.015",
            "Self-healing bacterial mortar for masonry repair",
            2026,
            (32, 33),
            affiliation=a["life_en"],
            month=8,
        ),
    ]


def _repository(release: int) -> list[RepoRecord]:
    article, accepted = "article", "acceptedVersion"
    records = {
        1001: repo_record(
            1001,
            "Chloride diffusion in recycled aggregate concrete under cyclic wetting",
            year=2024,
            creators=(1, 2, 3),
            datestamp="2024-06-10",
            sets=("dept:civil",),
            types=(article, accepted),
            doi="10.5555/hit-j.2024.001",
        ),
        # exported with half-width katakana by an older system; no DOI
        1002: repo_record(
            1002,
            "再生骨材ｺﾝｸﾘｰﾄにおける塩化物ｲｵﾝの拡散",
            year=2024,
            creators=(4, 5),
            datestamp="2024-09-01",
            sets=("dept:civil",),
            types=(article, accepted),
            language="jpn",
        ),
        1006: repo_record(
            1006,
            "Thermal behaviour of timber facades in cold regions",
            year=2023,
            creators=(13, 14),
            datestamp="2023-11-20",
            sets=("dept:civil",),
            types=("conferenceObject", "publishedVersion"),
        ),
        1007: repo_record(
            1007,
            "Corrosion monitoring of steel bridges with fibre optic sensors",
            year=2022,
            creators=(15, 16),
            datestamp="2022-12-01",
            sets=("dept:civil",),
            types=(article, accepted),
        ),
        # accents lost in an old export; fixed in release 2
        1009: repo_record(
            1009,
            "Uber die Stabilitat von Perowskit Solarzellen unter Feuchtigkeit",
            year=2024,
            creators=(19, 20),
            datestamp="2024-12-05",
            sets=("dept:chemistry",),
            types=(article, accepted),
            language="ger",
        ),
        1010: repo_record(
            1010,
            "城市更新中的住房价格与通勤时间",
            year=2025,
            creators=(21, 22),
            datestamp="2025-07-14",
            sets=("dept:economics",),
            types=(article, accepted),
            language="zho",
        ),
        1017: repo_record(
            1017,
            "Mesure du rayonnement cosmique au sol avec des scintillateurs plastiques",
            year=2022,
            creators=(30, 31),
            datestamp="2025-02-11",
            sets=("dept:physics",),
            types=(article, accepted),
            doi="10.5555/hit-j.2022.018",
            doi_in="relation",
            language="fre",
        ),
        1020: repo_record(
            1020,
            "Durability of geopolymer binders in sulphate environments",
            year=2025,
            creators=(34,),
            datestamp="2026-05-30",
            sets=("dept:civil",),
            types=("doctoralThesis", "publishedVersion"),
        ),
        # the same manuscript deposited twice; the copy is withdrawn in release 2
        1021: repo_record(
            1021,
            "Chloride diffusion in recycled aggregate concrete under cyclic wetting",
            year=2024,
            creators=(1, 2, 3),
            datestamp="2026-02-14",
            sets=("dept:civil",),
            types=(article, accepted),
            doi="10.5555/hit-j.2024.001",
        ),
    }
    if release == 2:
        records[1009] = repo_record(
            1009,
            "Über die Stabilität von Perowskit-Solarzellen unter Feuchtigkeit",
            year=2024,
            creators=(19, 20),
            datestamp="2026-07-03",
            sets=("dept:chemistry",),
            types=(article, accepted),
            language="ger",
        )
        records[1014] = repo_record(
            1014,
            "Self-healing bacterial mortar for masonry repair",
            year=2026,
            creators=(32, 33),
            datestamp="2026-09-10",
            sets=("dept:life",),
            types=(article, accepted),
            doi="10.5555/hit-j.2026.015",
        )
        records[1021] = deleted_repo_record(1021, "2026-08-19", ("dept:civil",))
    return sorted(records.values(), key=lambda r: (r.datestamp, r.identifier))


def build_corpus(background_per_partition: int = 250, crossref_background: int = 800) -> Corpus:
    """Both releases. Background works are generated from fixed seeds, so the corpus is the
    same on every machine."""
    releases: dict[int, Release] = {}
    for number in (1, 2):
        partitions: dict[str, list[dict]] = {}
        dates = PARTITIONS_RELEASE_1 + (PARTITIONS_ADDED_IN_RELEASE_2 if number == 2 else ())
        for index, date in enumerate(dates):
            rng = random.Random(f"background:{date}")
            partitions[date] = [
                background_work(rng, index * 100_000 + i, date)
                for i in range(background_per_partition)
            ]
        # a later release can add works to the partition of its predecessor's date
        if number == 2:
            rng = random.Random("late:2026-06-15")
            partitions["2026-06-15"].append(background_work(rng, 99_999_999, "2026-06-15"))
        # mentions the institution in its title, but nobody there wrote it
        partitions["2026-01-12"].append(
            background_work(
                random.Random("mention"),
                99_999_998,
                "2026-01-12",
                title=f"Flood records of the campus of {HIT_NAME}, 1890-1950",
            )
        )
        for date, work in _papers(number).values():
            partitions[date].append(work)
        for date, works in partitions.items():
            random.Random(f"order:{number}:{date}").shuffle(works)
        # the log is cumulative; it lists works that were never the institution's as well
        deleted = [("https://openalex.org/W8099999997", "2026-02-02")]
        if number == 2:
            deleted.append(("https://openalex.org/W9000000013", "2026-08-02"))
        releases[number] = Release(
            number=number,
            date=RELEASE_DATES[number],
            partitions=partitions,
            deleted=deleted,
            repository=_repository(number),
            ascii_only={"https://openalex.org/W9000000014"},
        )

    rng = random.Random("crossref-background")
    background = [
        # one background paper cites P1: its raw line holds a known DOI but is not ours
        background_crossref(rng, i, cites=("10.5555/HIT-J.2024.001",) if i == 7 else ())
        for i in range(crossref_background)
    ]
    crossref_file = background + _crossref_file()
    random.Random("crossref-order").shuffle(crossref_file)
    api = {record["DOI"].lower(): record for record in crossref_file + _crossref_late()}
    return Corpus(releases=releases, crossref_file=crossref_file, crossref_api=api)


# --------------------------------------------------------------------------------------------
# writing


def _dump(record: dict, ascii_only: bool = False) -> str:
    return json.dumps(record, ensure_ascii=ascii_only, separators=(",", ":"))


def write_openalex_release(release: Release, folder: Path, per_file: int = 200) -> Path:
    """Writes ``folder/works`` the way the snapshot is laid out, manifest included."""
    works_dir = folder / "works"
    entries = []
    for date in sorted(release.partitions):
        works = release.partitions[date]
        partition = works_dir / f"updated_date={date}"
        partition.mkdir(parents=True, exist_ok=True)
        for part, start in enumerate(range(0, len(works), per_file)):
            chunk = works[start : start + per_file]
            path = partition / f"part_{part:04d}.gz"
            with gzip.open(path, "wt", encoding="utf-8") as handle:
                for work in chunk:
                    handle.write(_dump(work, work["id"] in release.ascii_only) + "\n")
            entries.append(
                {
                    "url": f"s3://openalex/data/jsonl/works/updated_date={date}/{path.name}",
                    "meta": {"content_length": path.stat().st_size, "record_count": len(chunk)},
                }
            )
    manifest = {
        "date": release.date,
        "format": "jsonl",
        "entity": "works",
        "record_count": sum(e["meta"]["record_count"] for e in entries),
        "content_length": sum(e["meta"]["content_length"] for e in entries),
        "files": entries,
    }
    (works_dir / "manifest.json").write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    with gzip.open(works_dir / "deleted_ids.csv.gz", "wt", encoding="utf-8") as handle:
        handle.write("work_id,deleted_date\n")
        for work_id, date in release.deleted:
            handle.write(f"{work_id},{date}\n")
    return works_dir


def write_crossref_file(records: Sequence[dict], folder: Path, per_file: int = 500) -> Path:
    """The 2026 shape: gzip JSON Lines, one record per line."""
    folder.mkdir(parents=True, exist_ok=True)
    for index, start in enumerate(range(0, len(records), per_file)):
        with gzip.open(folder / f"{index:04d}.jsonl.gz", "wt", encoding="utf-8") as handle:
            for record in records[start : start + per_file]:
                handle.write(_dump(record) + "\n")
    return folder


def write_crossref_documents(records: Sequence[dict], folder: Path, per_file: int = 500) -> Path:
    """The shape of releases before 2025: each file one gzip JSON document, ``{"items": []}``."""
    folder.mkdir(parents=True, exist_ok=True)
    for index, start in enumerate(range(0, len(records), per_file)):
        with gzip.open(folder / f"{index}.json.gz", "wt", encoding="utf-8") as handle:
            json.dump({"items": list(records[start : start + per_file])}, handle)
    return folder


def write_repository(records: Iterable[RepoRecord], path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = [record.to_json() for record in records]
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    return path


def read_repository(path: Path) -> list[RepoRecord]:
    return [RepoRecord.from_json(item) for item in json.loads(path.read_text(encoding="utf-8"))]


def write_config(
    base_config: Path,
    path: Path,
    *,
    snapshot: Path,
    crossref: Path,
    endpoint: str,
    api_base: str,
    work_dir: Path,
) -> Path:
    """A copy of the institution's configuration pointed at corpus files and local servers."""
    config = yaml.safe_load(base_config.read_text(encoding="utf-8"))
    config["sources"] = {
        "openalex": {"snapshot": str(snapshot)},
        "crossref": {
            "dump": str(crossref),
            "api_lookup": True,
            "api_base": api_base,
            "api_mailto": "research-office@harrowfield.test",
            "api_rate_per_second": 50,
            "api_max_lookups": 2000,
            "api_recheck_days": 30,
        },
        "repository": {"endpoint": endpoint, "metadata_prefix": "oai_dc"},
    }
    config["storage"] = {"database_url": "env:DATABASE_URL", "work_dir": str(work_dir)}
    path.write_text(
        "# Generated by scripts/make_corpus.py: the fictional institution's configuration,\n"
        "# pointed at the synthetic corpus and the local stand-in servers.\n"
        + yaml.safe_dump(config, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return path


def write_corpus(
    corpus: Corpus, folder: Path, base_config: Path, port: int = 8765
) -> dict[str, Path]:
    """Writes everything a run needs. Returns the paths of interest, by name."""
    folder = folder.resolve()
    paths: dict[str, Path] = {}
    crossref = write_crossref_file(corpus.crossref_file, folder / "crossref" / "april-2026")
    paths["crossref"] = crossref
    api = folder / "crossref-api.json"
    api.write_text(json.dumps(corpus.crossref_api, ensure_ascii=False), encoding="utf-8")
    paths["crossref_api"] = api
    for number, release in corpus.releases.items():
        works = write_openalex_release(release, folder / "openalex" / f"release-{number}")
        paths[f"openalex_{number}"] = works
        paths[f"repository_{number}"] = write_repository(
            release.repository, folder / "repository" / f"release-{number}.json"
        )
        paths[f"config_{number}"] = write_config(
            base_config,
            folder / f"release-{number}.yaml",
            snapshot=works,
            crossref=crossref,
            endpoint=f"http://127.0.0.1:{port}/release-{number}/oai",
            api_base=f"http://127.0.0.1:{port}/crossref",
            work_dir=folder / "state",
        )
    return paths

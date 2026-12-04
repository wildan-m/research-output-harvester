"""Record linkage: one work per publication, across sources, versions and scripts.

Three kinds of evidence join records:

1. the same DOI, after normalisation;
2. a version relation: Crossref's ``is-preprint-of``/``has-preprint``/``is-version-of``
   links, and the secondary DOIs OpenAlex lists among a work's locations;
3. a scored match for records without such evidence. Candidate pairs come from blocking in
   DuckDB (records sharing one of their longest title tokens, within a year window, with
   over-common tokens dropped), and each pair is scored from title similarity (Jaro-Winkler
   on the folded title, blended with token overlap), author surname overlap and year distance.

Pairs scoring at or above ``accept`` are merged, unless the merge would put two different
published DOIs into one work (a scored match never overrides two registrations; such pairs
are held for review). Pairs between ``review`` and ``accept`` wait in a review queue for a
person to decide, and those decisions are honoured on later runs. Works are the connected
components of the accepted edges (union-find), and work ids are kept stable from run to run.
"""

from __future__ import annotations

import json
import logging
import tempfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import duckdb

from .config import LinkageSettings
from .normalize import blocking_tokens, tokens
from .scan import sql_str

log = logging.getLogger(__name__)

_SOURCE_RANK = {"crossref": 0, "openalex": 1, "repository": 2}
_ROLE_RANK = {"published": 0, "accepted_manuscript": 1, "preprint": 2}

# Titles this short ("Editorial", "Introduction") collide too easily to merge unseen.
MIN_TOKENS_TO_AUTO_ACCEPT = 3


@dataclass(frozen=True)
class LinkRecord:
    """The fields of a source record that linkage and the work summary need."""

    rid: str
    source: str
    doi: str | None = None
    title: str | None = None
    title_key: str | None = None
    publication_year: int | None = None
    work_type: str | None = None
    language: str | None = None
    oa_status: str | None = None
    version: str | None = None
    departments: tuple[str, ...] = ()
    surnames: tuple[str, ...] = ()
    related_dois: tuple[str, ...] = ()

    @property
    def role(self) -> str:
        return version_role(self.work_type, self.version)


def version_role(work_type: str | None, version: str | None) -> str:
    if work_type == "preprint" or version == "submittedVersion":
        return "preprint"
    if version == "acceptedVersion":
        return "accepted_manuscript"
    return "published"


@dataclass(frozen=True)
class Edge:
    left: str
    right: str
    rule: str  # doi | relation | fuzzy | decision
    score: float
    detail: Mapping[str, object] = field(default_factory=dict)


@dataclass
class LinkResult:
    clusters: list[list[str]]
    edges: list[Edge]
    review: list[Edge]
    stats: dict[str, int]

    def membership(self) -> dict[str, int]:
        """rid -> index of its cluster in ``clusters``."""
        return {rid: index for index, members in enumerate(self.clusters) for rid in members}


class UnionFind:
    def __init__(self, items: Iterable[str]):
        self.parent = {item: item for item in items}

    def find(self, item: str) -> str:
        root = item
        while self.parent[root] != root:
            root = self.parent[root]
        while self.parent[item] != root:  # path compression
            self.parent[item], item = root, self.parent[item]
        return root

    def union(self, left: str, right: str) -> bool:
        a, b = self.find(left), self.find(right)
        if a == b:
            return False
        if b < a:
            a, b = b, a
        self.parent[b] = a
        return True

    def groups(self) -> list[list[str]]:
        found: dict[str, list[str]] = {}
        for item in self.parent:
            found.setdefault(self.find(item), []).append(item)
        return sorted((sorted(members) for members in found.values()), key=lambda m: m[0])


def _load_input(
    con: duckdb.DuckDBPyConnection, records: Sequence[LinkRecord], folder: Path
) -> None:
    """Writes the linkage input to JSON Lines and loads it into DuckDB (scales to millions of
    records without holding Python tuples for every row)."""
    path = folder / "link_input.jsonl"
    with path.open("w", encoding="utf-8") as handle:
        for record in records:
            title_tokens = tokens(record.title_key)
            handle.write(
                json.dumps(
                    {
                        "rid": record.rid,
                        "source": record.source,
                        "doi": record.doi,
                        "title_key": record.title_key,
                        "tokens": title_tokens,
                        "block_tokens": blocking_tokens(title_tokens),
                        "year": record.publication_year,
                        "is_preprint": record.role == "preprint",
                        "surnames": sorted(set(record.surnames)),
                        "related_dois": list(record.related_dois),
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
    con.execute(
        f"""
        CREATE OR REPLACE TEMP TABLE link_input AS
        SELECT * FROM read_json({sql_str(str(path))}, format = 'newline_delimited', columns = {{
            'rid': 'VARCHAR', 'source': 'VARCHAR', 'doi': 'VARCHAR', 'title_key': 'VARCHAR',
            'tokens': 'VARCHAR[]', 'block_tokens': 'VARCHAR[]', 'year': 'INTEGER',
            'is_preprint': 'BOOLEAN', 'surnames': 'VARCHAR[]', 'related_dois': 'VARCHAR[]'
        }})
        """
    )


_SCORED_PAIRS = """
WITH block_keys AS (
    SELECT rid, unnest(block_tokens) AS tok, year FROM link_input
),
kept AS (
    SELECT k.* FROM block_keys k
    JOIN (SELECT tok FROM block_keys GROUP BY tok HAVING count(*) <= $max_block) USING (tok)
),
pairs AS (
    SELECT DISTINCT a.rid AS left_rid, b.rid AS right_rid
    FROM kept a JOIN kept b
      ON a.tok = b.tok AND a.rid < b.rid
     AND (a.year IS NULL OR b.year IS NULL OR abs(a.year - b.year) <= $year_window)
),
features AS (
    SELECT p.left_rid, p.right_rid,
           jaro_winkler_similarity(a.title_key, b.title_key) AS title_jw,
           len(list_intersect(a.tokens, b.tokens)) AS shared,
           len(list_distinct(list_concat(a.tokens, b.tokens))) AS union_size,
           least(len(a.tokens), len(b.tokens)) AS smaller,
           CASE WHEN len(a.surnames) = 0 OR len(b.surnames) = 0 THEN NULL
                ELSE len(list_intersect(a.surnames, b.surnames))
                     / least(len(a.surnames), len(b.surnames)) END AS author_overlap,
           CASE WHEN a.year IS NULL OR b.year IS NULL THEN 0.5
                ELSE greatest(0.0, 1.0 - 0.2 * abs(a.year - b.year)) END AS year_score,
           (a.doi IS NOT NULL AND b.doi IS NOT NULL AND a.doi <> b.doi
            AND a.is_preprint = b.is_preprint) AS doi_conflict
    FROM pairs p
    JOIN link_input a ON a.rid = p.left_rid
    JOIN link_input b ON b.rid = p.right_rid
),
scored AS (
    SELECT *,
           shared / greatest(union_size, 1) AS token_jaccard,
           shared / greatest(smaller, 1) AS token_overlap,
           0.5 * title_jw + 0.25 * (shared / greatest(union_size, 1))
               + 0.25 * (shared / greatest(smaller, 1)) AS title_sim
    FROM features
)
SELECT left_rid, right_rid, title_jw::DOUBLE, token_jaccard::DOUBLE, token_overlap::DOUBLE,
       author_overlap::DOUBLE, year_score::DOUBLE, smaller, doi_conflict,
       (CASE WHEN doi_conflict THEN 0.0
             WHEN author_overlap IS NULL THEN 0.85 * title_sim + 0.15 * year_score
             ELSE 0.6 * title_sim + 0.3 * author_overlap + 0.1 * year_score END)::DOUBLE AS score
FROM scored
WHERE NOT doi_conflict
"""


def link(
    records: Sequence[LinkRecord],
    settings: LinkageSettings,
    decisions: Mapping[tuple[str, str], str] | None = None,
    con: duckdb.DuckDBPyConnection | None = None,
    work_dir: Path | None = None,
) -> LinkResult:
    """Clusters the records into works.

    ``decisions`` maps a pair (left rid < right rid) to ``accepted`` or ``rejected``, as
    recorded from the review queue.
    """
    decisions = decisions or {}
    owned = con is None
    con = con or duckdb.connect()
    stats = {"records": len(records), "doi_edges": 0, "relation_edges": 0, "fuzzy_edges": 0}
    stats.update({"decision_edges": 0, "candidate_pairs": 0, "review_pairs": 0})
    stats.update({"rejected": 0, "held_doi_conflict": 0})
    if not records:
        return LinkResult([], [], [], stats)
    try:
        with tempfile.TemporaryDirectory(dir=work_dir) as folder:
            _load_input(con, records, Path(folder))
        doi_rows = con.execute(
            """
            SELECT rid, anchor FROM (
                SELECT rid, min(rid) OVER (PARTITION BY doi) AS anchor
                FROM link_input WHERE doi IS NOT NULL
            ) WHERE rid <> anchor
            """
        ).fetchall()
        relation_rows = con.execute(
            """
            SELECT DISTINCT least(a.rid, b.rid), greatest(a.rid, b.rid)
            FROM (SELECT rid, unnest(related_dois) AS other FROM link_input) a
            JOIN link_input b ON b.doi = a.other AND b.rid <> a.rid
            """
        ).fetchall()
        scored = con.execute(
            _SCORED_PAIRS,
            {"max_block": settings.max_block, "year_window": settings.year_window},
        ).fetchall()
    finally:
        if owned:
            con.close()

    edges = [Edge(anchor, rid, "doi", 1.0) for rid, anchor in doi_rows]
    edges += [Edge(left, right, "relation", 1.0) for left, right in relation_rows]
    stats["doi_edges"] = len(doi_rows)
    stats["relation_edges"] = len(relation_rows)
    stats["candidate_pairs"] = len(scored)

    forest = UnionFind(record.rid for record in records)
    # DOIs of published (non-preprint) records per cluster root. A scored match may not join
    # two clusters that already hold different published DOIs: two registered publications
    # are only one work when a DOI relation or a person says so.
    published: dict[str, set[str]] = {
        record.rid: {record.doi} for record in records if record.doi and record.role != "preprint"
    }

    def join(left: str, right: str) -> None:
        a, b = forest.find(left), forest.find(right)
        if a == b:
            return
        forest.union(a, b)
        merged = published.pop(a, set()) | published.pop(b, set())
        if merged:
            published[forest.find(a)] = merged

    def conflicting(left: str, right: str) -> bool:
        a, b = published.get(forest.find(left)), published.get(forest.find(right))
        return bool(a and b and a.isdisjoint(b))

    for edge in edges:
        join(edge.left, edge.right)
    rejected_pairs = []
    for (left, right), decision in sorted(decisions.items()):
        if left not in forest.parent or right not in forest.parent:
            continue  # a record of the pair has left the register
        if decision == "accepted":
            join(left, right)
            edges.append(Edge(left, right, "decision", 1.0))
            stats["decision_edges"] += 1
        elif decision == "rejected":
            rejected_pairs.append((left, right))

    def vetoed(left: str, right: str) -> bool:
        """A person rejected a pair that lies across these two clusters."""
        roots = {forest.find(left), forest.find(right)}
        return any({forest.find(a), forest.find(b)} == roots for a, b in rejected_pairs)

    review: list[Edge] = []
    for row in sorted(scored, key=lambda r: (-r[9], r[0], r[1])):
        left, right, jw, jaccard, overlap, authors, year, smaller, _conflict, score = row
        if score < settings.review:
            continue
        detail = {
            "title_jw": round(jw, 4),
            "token_jaccard": round(jaccard, 4),
            "token_overlap": round(overlap, 4),
            "author_overlap": None if authors is None else round(authors, 4),
            "year": round(year, 2),
        }
        if forest.find(left) == forest.find(right):
            continue  # already one work
        if vetoed(left, right):
            stats["rejected"] += 1
            continue
        edge = Edge(left, right, "fuzzy", round(score, 4), detail)
        if score < settings.accept or smaller < MIN_TOKENS_TO_AUTO_ACCEPT:
            review.append(edge)
        elif conflicting(left, right):
            stats["held_doi_conflict"] += 1
            review.append(Edge(left, right, "fuzzy", edge.score, {**detail, "held": "doi"}))
        else:
            join(left, right)
            edges.append(edge)
            stats["fuzzy_edges"] += 1

    # One review item per pair of works: the best-scoring record pair stands for the rest,
    # and a pair that ended up in one work through other evidence needs no review.
    best_by_works: dict[tuple[str, str], Edge] = {}
    for edge in review:
        a, b = sorted((forest.find(edge.left), forest.find(edge.right)))
        if a != b and (a, b) not in best_by_works:
            best_by_works[(a, b)] = edge  # review is already ordered best first
    review = sorted(best_by_works.values(), key=lambda e: (-e.score, e.left, e.right))
    stats["review_pairs"] = len(review)
    clusters = forest.groups()
    stats["works"] = len(clusters)
    stats["multi_record_works"] = sum(1 for c in clusters if len(c) > 1)
    log.info("linked %d records into %d works", len(records), len(clusters))
    return LinkResult(clusters, edges, review, stats)


def assign_work_ids(
    clusters: Sequence[Sequence[str]],
    previous: Mapping[str, int],
    new_id: Callable[[], int],
) -> tuple[dict[int, list[str]], dict[int, int | None]]:
    """Gives each cluster a work id, reusing ids from the previous run.

    A cluster keeps the smallest previous id among its members. When a previous work was
    split, the largest part keeps its id and the other parts get new ones. Returns the
    clusters by work id and the retired ids, each mapped to the work it was merged into
    (None when its records left the register).
    """
    claims: list[list[int]] = [
        sorted({previous[rid] for rid in members if rid in previous}) for members in clusters
    ]

    def better(a: int, b: int) -> bool:
        """Cluster a has the stronger claim: more records, or the smaller first record id."""
        if len(clusters[a]) != len(clusters[b]):
            return len(clusters[a]) > len(clusters[b])
        return clusters[a][0] < clusters[b][0]

    owner: dict[int, int] = {}
    for index, ids in enumerate(claims):
        for work_id in ids:
            current = owner.get(work_id)
            if current is None or better(index, current):
                owner[work_id] = index

    assigned: dict[int, list[str]] = {}
    kept_by_cluster: dict[int, int] = {}
    for index, members in enumerate(clusters):
        owned = [work_id for work_id in claims[index] if owner.get(work_id) == index]
        work_id = owned[0] if owned else new_id()
        assigned[work_id] = list(members)
        kept_by_cluster[index] = work_id

    retired: dict[int, int | None] = {}
    for work_id in set(previous.values()):
        if work_id in assigned:
            continue
        index = owner.get(work_id)
        retired[work_id] = kept_by_cluster[index] if index is not None else None
    return assigned, retired


def summarise(members: Sequence[LinkRecord]) -> dict:
    """The work's own fields, taken from its members in order of authority: the published
    version first, then records with a DOI, then Crossref, OpenAlex and the repository."""
    ordered = sorted(
        members,
        key=lambda r: (_ROLE_RANK[r.role], r.doi is None, _SOURCE_RANK.get(r.source, 9), r.rid),
    )

    def first(attribute: str):
        for record in ordered:
            value = getattr(record, attribute)
            if value not in (None, "", ()):
                return value
        return None

    # OpenAlex assesses open access for every work; the repository only knows its own copy.
    oa_status = next((r.oa_status for r in ordered if r.source == "openalex" and r.oa_status), None)
    oa_status = oa_status or first("oa_status")
    departments: list[str] = []
    for record in ordered:
        for name in record.departments:
            if name not in departments:
                departments.append(name)
    roles = sorted({record.role for record in members}, key=_ROLE_RANK.get)
    return {
        "doi": first("doi"),
        "title": first("title"),
        "publication_year": first("publication_year"),
        "work_type": next((r.work_type for r in ordered if r.work_type), None),
        "language": first("language"),
        "oa_status": oa_status,
        "departments": departments,
        "sources": sorted({record.source for record in members}),
        "versions": roles,
    }

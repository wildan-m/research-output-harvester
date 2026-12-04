"""PostgreSQL storage for the register.

Records arrive in batches through ``COPY`` into a temp table and are merged from there:
unchanged rows (same content hash) only get their ``last_seen_run`` touched, new and changed
rows are upserted. Each batch is one transaction; a stage moves its watermark only after
all of its batches are in, so a failed run is simply repeated.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from importlib import resources
from itertools import islice

import psycopg
from psycopg.types.json import Jsonb

from .linkage import Edge, LinkRecord, LinkResult, summarise
from .normalize import content_hash
from .records import SourceRecord

log = logging.getLogger(__name__)

_RECORD_COLUMNS = (
    "source",
    "source_id",
    "doi",
    "title",
    "title_key",
    "publication_year",
    "work_type",
    "language",
    "oa_status",
    "version",
    "venue",
    "authors",
    "surnames",
    "departments",
    "related_dois",
    "match_basis",
    "raw",
    "content_hash",
    "source_updated",
)
_UPDATABLE = [c for c in _RECORD_COLUMNS if c not in ("source", "source_id")]

_RULE_PRIORITY = {"doi": 0, "relation": 1, "decision": 2, "fuzzy": 3}


@dataclass
class UpsertCounts:
    new: int = 0
    changed: int = 0
    unchanged: int = 0

    def __iadd__(self, other: UpsertCounts) -> UpsertCounts:
        self.new += other.new
        self.changed += other.changed
        self.unchanged += other.unchanged
        return self

    @property
    def total(self) -> int:
        return self.new + self.changed + self.unchanged


@dataclass
class WorkCounts:
    created: int = 0
    updated: int = 0
    unchanged: int = 0
    merged: int = 0
    withdrawn: int = 0


def _batched(items: Iterable, size: int) -> Iterator[list]:
    iterator = iter(items)
    while batch := list(islice(iterator, size)):
        yield batch


def _migrations() -> list[tuple[str, str]]:
    folder = resources.files("roh") / "migrations"
    found = [
        (entry.name, entry.read_text(encoding="utf-8"))
        for entry in folder.iterdir()
        if entry.name.endswith(".sql")
    ]
    return sorted(found)


class Store:
    def __init__(self, dsn: str):
        self.conn = psycopg.connect(dsn, autocommit=True)

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # schema ---------------------------------------------------------------------------------
    def migrate(self) -> list[str]:
        """Applies migrations not applied yet, each in its own transaction."""
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migration "
            "(version text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
        )
        applied = {row[0] for row in self.conn.execute("SELECT version FROM schema_migration")}
        done = []
        for name, sql in _migrations():
            if name in applied:
                continue
            with self.conn.transaction():
                self.conn.execute(sql)
                self.conn.execute("INSERT INTO schema_migration (version) VALUES (%s)", (name,))
            done.append(name)
            log.info("applied migration %s", name)
        return done

    # runs -----------------------------------------------------------------------------------
    def start_run(self, stages: Sequence[str]) -> int:
        row = self.conn.execute(
            "INSERT INTO harvest_run (stages) VALUES (%s) RETURNING id", (list(stages),)
        ).fetchone()
        return int(row[0])

    def finish_run(
        self,
        run_id: int,
        status: str,
        report: Mapping | None = None,
        markdown: str | None = None,
        error: str | None = None,
    ) -> None:
        self.conn.execute(
            """UPDATE harvest_run
               SET status = %s, finished_at = now(), report = %s, report_markdown = %s, error = %s
               WHERE id = %s""",
            (status, Jsonb(report) if report is not None else None, markdown, error, run_id),
        )

    def run_info(self, run_id: int) -> dict:
        row = self.conn.execute(
            "SELECT id, started_at, finished_at, status, stages FROM harvest_run WHERE id = %s",
            (run_id,),
        ).fetchone()
        keys = ("id", "started_at", "finished_at", "status", "stages")
        return dict(zip(keys, row, strict=True))

    def stored_report(self, run_id: int | None = None) -> tuple[int, dict, str] | None:
        row = self.conn.execute(
            """SELECT id, report, report_markdown FROM harvest_run
               WHERE report IS NOT NULL AND (%s::bigint IS NULL OR id = %s::bigint)
               ORDER BY id DESC LIMIT 1""",
            (run_id, run_id),
        ).fetchone()
        return (int(row[0]), row[1], row[2]) if row else None

    # watermarks -----------------------------------------------------------------------------
    def watermark(self, name: str) -> str | None:
        row = self.conn.execute("SELECT value FROM watermark WHERE name = %s", (name,)).fetchone()
        return row[0] if row else None

    def set_watermark(self, name: str, value: str, run_id: int) -> None:
        self.conn.execute(
            """INSERT INTO watermark (name, value, run_id) VALUES (%s, %s, %s)
               ON CONFLICT (name) DO UPDATE
               SET value = EXCLUDED.value, run_id = EXCLUDED.run_id, updated_at = now()""",
            (name, value, run_id),
        )

    # source records -------------------------------------------------------------------------
    def upsert_records(
        self, records: Iterable[SourceRecord], run_id: int, batch_size: int = 5000
    ) -> UpsertCounts:
        counts = UpsertCounts()
        for batch in _batched(records, batch_size):
            counts += self._upsert_batch(batch, run_id)
        return counts

    def _upsert_batch(self, batch: Sequence[SourceRecord], run_id: int) -> UpsertCounts:
        columns = ", ".join(_RECORD_COLUMNS)
        with self.conn.transaction(), self.conn.cursor() as cur:
            cur.execute(
                """CREATE TEMP TABLE IF NOT EXISTS incoming_record (
                       source text, source_id text, doi text, title text, title_key text,
                       publication_year integer, work_type text, language text, oa_status text,
                       version text, venue text, authors jsonb, surnames text[],
                       departments text[], related_dois text[], match_basis text, raw jsonb,
                       content_hash text, source_updated text
                   ) ON COMMIT DELETE ROWS"""
            )
            with cur.copy(f"COPY incoming_record ({columns}) FROM STDIN") as copy:
                for r in batch:
                    copy.write_row(
                        (
                            r.source,
                            r.source_id,
                            r.doi,
                            r.title,
                            r.title_key,
                            r.publication_year,
                            r.work_type,
                            r.language,
                            r.oa_status,
                            r.version,
                            r.venue,
                            Jsonb(r.authors),
                            r.surnames,
                            r.departments,
                            r.related_dois,
                            r.match_basis,
                            Jsonb(r.raw or {}),
                            r.fingerprint(),
                            r.source_updated,
                        )
                    )
            # The same record twice in one batch (a dump can repeat one): keep the last copy.
            cur.execute(
                """DELETE FROM incoming_record a USING incoming_record b
                   WHERE a.source = b.source AND a.source_id = b.source_id AND a.ctid < b.ctid"""
            )
            new, changed, unchanged = cur.execute(
                """SELECT
                     count(*) FILTER (WHERE t.source_id IS NULL),
                     count(*) FILTER (WHERE t.source_id IS NOT NULL
                                        AND (t.content_hash <> i.content_hash OR t.deleted)),
                     count(*) FILTER (WHERE t.content_hash = i.content_hash AND NOT t.deleted)
                   FROM incoming_record i
                   LEFT JOIN source_record t ON t.source = i.source AND t.source_id = i.source_id"""
            ).fetchone()
            cur.execute(
                """UPDATE source_record t SET last_seen_run = %s
                   FROM incoming_record i
                   WHERE t.source = i.source AND t.source_id = i.source_id
                     AND t.content_hash = i.content_hash AND NOT t.deleted""",
                (run_id,),
            )
            updates = ", ".join(f"{c} = EXCLUDED.{c}" for c in _UPDATABLE)
            cur.execute(
                f"""INSERT INTO source_record
                        ({columns}, first_seen_run, last_seen_run, last_changed_run)
                    SELECT {", ".join("i." + c for c in _RECORD_COLUMNS)}, %(run)s, %(run)s, %(run)s
                    FROM incoming_record i
                    LEFT JOIN source_record t ON t.source = i.source AND t.source_id = i.source_id
                    WHERE t.source_id IS NULL OR t.content_hash <> i.content_hash OR t.deleted
                    ON CONFLICT (source, source_id) DO UPDATE SET {updates},
                        deleted = false, deleted_run = NULL,
                        last_seen_run = EXCLUDED.last_seen_run,
                        last_changed_run = EXCLUDED.last_changed_run""",
                {"run": run_id},
            )
        return UpsertCounts(new, changed, unchanged)

    def mark_deleted(self, source: str, source_ids: Iterable[str], run_id: int) -> int:
        """Tombstones records that a source reported deleted. Returns how many were live."""
        ids = list(dict.fromkeys(source_ids))
        if not ids:
            return 0
        with self.conn.transaction(), self.conn.cursor() as cur:
            cur.execute(
                "CREATE TEMP TABLE IF NOT EXISTS incoming_id (source_id text) ON COMMIT DELETE ROWS"
            )
            with cur.copy("COPY incoming_id (source_id) FROM STDIN") as copy:
                for source_id in ids:
                    copy.write_row((source_id,))
            cur.execute(
                """UPDATE source_record t
                   SET deleted = true, deleted_run = %(run)s, last_changed_run = %(run)s
                   FROM incoming_id i
                   WHERE t.source = %(source)s AND t.source_id = i.source_id AND NOT t.deleted""",
                {"run": run_id, "source": source},
            )
            return cur.rowcount

    def active_ids(self, source: str) -> list[str]:
        rows = self.conn.execute(
            "SELECT source_id FROM source_record WHERE source = %s AND NOT deleted ORDER BY 1",
            (source,),
        ).fetchall()
        return [row[0] for row in rows]

    def known_dois(self) -> set[str]:
        """DOIs the register holds from OpenAlex and the repository, including the version
        DOIs they point to: the Crossref stage keeps every Crossref record for these."""
        rows = self.conn.execute(
            """SELECT doi FROM source_record
               WHERE NOT deleted AND source <> 'crossref' AND doi IS NOT NULL
               UNION
               SELECT unnest(related_dois) FROM source_record
               WHERE NOT deleted AND source <> 'crossref'"""
        ).fetchall()
        return {row[0] for row in rows}

    def dois_without_crossref(self, recheck_days: int, limit: int) -> list[str]:
        rows = self.conn.execute(
            """SELECT DISTINCT s.doi FROM source_record s
               WHERE NOT s.deleted AND s.source <> 'crossref' AND s.doi IS NOT NULL
                 AND NOT EXISTS (SELECT 1 FROM source_record c
                                 WHERE c.source = 'crossref' AND c.source_id = s.doi)
                 AND NOT EXISTS (SELECT 1 FROM doi_lookup l WHERE l.doi = s.doi
                                 AND l.checked_at > now() - make_interval(days => %s))
               ORDER BY s.doi LIMIT %s""",
            (recheck_days, limit),
        ).fetchall()
        return [row[0] for row in rows]

    def record_lookups(self, results: Iterable[tuple[str, bool]], run_id: int) -> None:
        with self.conn.transaction(), self.conn.cursor() as cur:
            cur.executemany(
                """INSERT INTO doi_lookup (doi, found, run_id) VALUES (%s, %s, %s)
                   ON CONFLICT (doi) DO UPDATE
                   SET found = EXCLUDED.found, checked_at = now(), run_id = EXCLUDED.run_id""",
                [(doi, found, run_id) for doi, found in results],
            )

    def record_snapshot_files(self, source: str, rows: Iterable[Mapping], run_id: int) -> None:
        with self.conn.transaction(), self.conn.cursor() as cur:
            cur.executemany(
                """INSERT INTO snapshot_file (path, run_id, source, updated_date, content_length,
                                              record_count, lines_scanned, candidates)
                   VALUES (%(path)s, %(run)s, %(source)s, %(updated_date)s, %(content_length)s,
                           %(record_count)s, %(lines)s, %(candidates)s)
                   ON CONFLICT (path, run_id) DO NOTHING""",
                [{**row, "run": run_id, "source": source} for row in rows],
            )

    def scanned_files(self, source: str) -> set[tuple[str, int | None]]:
        """(path, size) of every dump file a successful run has already scanned."""
        rows = self.conn.execute(
            """SELECT DISTINCT f.path, f.content_length FROM snapshot_file f
               JOIN harvest_run r ON r.id = f.run_id
               WHERE f.source = %s AND r.status = 'succeeded'""",
            (source,),
        ).fetchall()
        return {(path, length) for path, length in rows}

    # linkage --------------------------------------------------------------------------------
    def link_records(self) -> list[LinkRecord]:
        rows = self.conn.execute(
            """SELECT source, source_id, doi, title, title_key, publication_year, work_type,
                      language, oa_status, version, departments, surnames, related_dois
               FROM source_record WHERE NOT deleted ORDER BY source, source_id"""
        ).fetchall()
        return [
            LinkRecord(
                rid=f"{source}:{source_id}",
                source=source,
                doi=doi,
                title=title,
                title_key=title_key,
                publication_year=year,
                work_type=work_type,
                language=language,
                oa_status=oa_status,
                version=version,
                departments=tuple(departments or ()),
                surnames=tuple(surnames or ()),
                related_dois=tuple(related or ()),
            )
            for (
                source,
                source_id,
                doi,
                title,
                title_key,
                year,
                work_type,
                language,
                oa_status,
                version,
                departments,
                surnames,
                related,
            ) in rows
        ]

    def previous_membership(self) -> dict[str, int]:
        rows = self.conn.execute(
            "SELECT source || ':' || source_id, work_id FROM work_member"
        ).fetchall()
        return {rid: int(work_id) for rid, work_id in rows}

    def allocate_work_ids(self, count: int) -> list[int]:
        """Reserves ``count`` new work ids (unused ones leave harmless gaps)."""
        rows = self.conn.execute(
            "SELECT nextval('work_id_seq') FROM generate_series(1, %s)", (count,)
        ).fetchall()
        return [int(row[0]) for row in rows]

    def review_decisions(self) -> dict[tuple[str, str], str]:
        rows = self.conn.execute(
            """SELECT left_rid, right_rid, status FROM match_review
               WHERE status IN ('accepted', 'rejected')"""
        ).fetchall()
        return {(left, right): status for left, right, status in rows}

    def write_works(
        self,
        assigned: Mapping[int, Sequence[str]],
        retired: Mapping[int, int | None],
        result: LinkResult,
        records: Mapping[str, LinkRecord],
        run_id: int,
    ) -> WorkCounts:
        """Replaces work membership with this run's clusters, in one transaction."""
        best: dict[str, Edge] = {}
        for edge in result.edges:
            for rid in (edge.left, edge.right):
                current = best.get(rid)
                key = (_RULE_PRIORITY[edge.rule], -edge.score)
                if current is None or key < (_RULE_PRIORITY[current.rule], -current.score):
                    best[rid] = edge

        summary_columns = (
            "doi",
            "title",
            "publication_year",
            "work_type",
            "language",
            "oa_status",
            "departments",
            "sources",
            "versions",
        )
        columns = ", ".join(summary_columns)
        counts = WorkCounts()
        with self.conn.transaction(), self.conn.cursor() as cur:
            cur.execute(
                """CREATE TEMP TABLE IF NOT EXISTS incoming_work (
                       id bigint, doi text, title text, publication_year integer,
                       work_type text, language text, oa_status text, departments text[],
                       sources text[], versions text[], summary_hash text
                   ) ON COMMIT DELETE ROWS"""
            )
            with cur.copy(f"COPY incoming_work (id, {columns}, summary_hash) FROM STDIN") as copy:
                for work_id, members in assigned.items():
                    summary = summarise([records[rid] for rid in members])
                    copy.write_row(
                        (
                            work_id,
                            *(summary[c] for c in summary_columns),
                            content_hash(summary),
                        )
                    )
            created, updated, unchanged = cur.execute(
                """SELECT count(*) FILTER (WHERE w.id IS NULL),
                          count(*) FILTER (WHERE w.id IS NOT NULL
                                             AND (w.summary_hash IS DISTINCT FROM i.summary_hash
                                                  OR w.status <> 'active')),
                          count(*) FILTER (WHERE w.summary_hash = i.summary_hash
                                             AND w.status = 'active')
                   FROM incoming_work i LEFT JOIN work w ON w.id = i.id"""
            ).fetchone()
            counts.created, counts.updated, counts.unchanged = created, updated, unchanged
            updates = ", ".join(f"{c} = EXCLUDED.{c}" for c in summary_columns)
            cur.execute(
                f"""INSERT INTO work (id, status, merged_into, {columns}, summary_hash,
                                      created_run, updated_run)
                    SELECT id, 'active', NULL, {columns}, summary_hash, %(run)s, %(run)s
                    FROM incoming_work
                    ON CONFLICT (id) DO UPDATE SET
                        status = 'active', merged_into = NULL, {updates},
                        summary_hash = EXCLUDED.summary_hash,
                        updated_run = CASE WHEN work.summary_hash IS DISTINCT FROM
                                                EXCLUDED.summary_hash
                                                OR work.status <> 'active'
                                           THEN EXCLUDED.updated_run
                                           ELSE work.updated_run END""",
                {"run": run_id},
            )
            cur.execute("DELETE FROM work_member")
            with cur.copy(
                "COPY work_member (source, source_id, work_id, match_rule, score, version_role) "
                "FROM STDIN"
            ) as copy:
                for work_id, members in assigned.items():
                    for rid in members:
                        source, source_id = rid.split(":", 1)
                        edge = best.get(rid) if len(members) > 1 else None
                        copy.write_row(
                            (
                                source,
                                source_id,
                                work_id,
                                edge.rule if edge else "anchor",
                                edge.score if edge else None,
                                records[rid].role,
                            )
                        )
            for work_id, successor in sorted(retired.items()):
                cur.execute(
                    """UPDATE work SET status = %s, merged_into = %s, updated_run = %s
                       WHERE id = %s AND status = 'active'""",
                    ("merged" if successor else "withdrawn", successor, run_id, work_id),
                )
                if cur.rowcount:
                    if successor:
                        counts.merged += 1
                    else:
                        counts.withdrawn += 1
        return counts

    def sync_review(self, review: Sequence[Edge], run_id: int) -> int:
        """Stores this run's review pairs; open pairs no longer in the queue are resolved."""
        with self.conn.transaction(), self.conn.cursor() as cur:
            cur.execute(
                """CREATE TEMP TABLE IF NOT EXISTS incoming_review
                   (left_rid text, right_rid text, score real, detail jsonb)
                   ON COMMIT DELETE ROWS"""
            )
            with cur.copy(
                "COPY incoming_review (left_rid, right_rid, score, detail) FROM STDIN"
            ) as copy:
                for edge in review:
                    copy.write_row((edge.left, edge.right, edge.score, Jsonb(dict(edge.detail))))
            cur.execute(
                """INSERT INTO match_review
                       (left_rid, right_rid, score, detail, first_run, last_run)
                   SELECT left_rid, right_rid, score, detail, %(run)s, %(run)s FROM incoming_review
                   ON CONFLICT (left_rid, right_rid) DO UPDATE SET
                       score = EXCLUDED.score, detail = EXCLUDED.detail,
                       last_run = EXCLUDED.last_run,
                       status = CASE WHEN match_review.status = 'resolved' THEN 'open'
                                     ELSE match_review.status END""",
                {"run": run_id},
            )
            cur.execute(
                """UPDATE match_review m SET status = 'resolved'
                   WHERE m.status = 'open' AND NOT EXISTS (
                       SELECT 1 FROM incoming_review i
                       WHERE i.left_rid = m.left_rid AND i.right_rid = m.right_rid)"""
            )
            open_pairs = cur.execute(
                "SELECT count(*) FROM match_review WHERE status = 'open'"
            ).fetchone()[0]
        return int(open_pairs)

    def review_queue(self, limit: int = 50) -> list[dict]:
        rows = self.conn.execute(
            """SELECT m.left_rid, m.right_rid, m.score, m.detail, l.title, r.title
               FROM match_review m
               LEFT JOIN source_record l ON l.source || ':' || l.source_id = m.left_rid
               LEFT JOIN source_record r ON r.source || ':' || r.source_id = m.right_rid
               WHERE m.status = 'open' ORDER BY m.score DESC, m.left_rid LIMIT %s""",
            (limit,),
        ).fetchall()
        keys = ("left", "right", "score", "detail", "left_title", "right_title")
        return [dict(zip(keys, row, strict=True)) for row in rows]

    def decide(self, left: str, right: str, decision: str, decided_by: str | None = None) -> None:
        if decision not in ("accepted", "rejected"):
            raise ValueError("decision must be 'accepted' or 'rejected'")
        left, right = sorted((left, right))
        last_run = self.conn.execute("SELECT max(id) FROM harvest_run").fetchone()[0]
        if last_run is None:
            raise RuntimeError("no run yet: decisions attach to an existing run")
        self.conn.execute(
            """INSERT INTO match_review (left_rid, right_rid, score, status, first_run, last_run,
                                         decided_at, decided_by)
               VALUES (%s, %s, 0, %s, %s, %s, now(), %s)
               ON CONFLICT (left_rid, right_rid) DO UPDATE SET
                   status = EXCLUDED.status, decided_at = now(),
                   decided_by = EXCLUDED.decided_by""",
            (left, right, decision, last_run, last_run, decided_by),
        )

    # reporting ------------------------------------------------------------------------------
    def register_stats(self) -> dict:
        sources = {}
        for row in self.conn.execute(
            """SELECT source,
                      count(*) FILTER (WHERE NOT deleted),
                      count(*) FILTER (WHERE deleted),
                      count(*) FILTER (WHERE NOT deleted AND doi IS NOT NULL),
                      count(*) FILTER (WHERE NOT deleted AND coalesce(title, '') = ''),
                      count(*) FILTER (WHERE NOT deleted AND publication_year IS NULL)
               FROM source_record GROUP BY source ORDER BY source"""
        ).fetchall():
            source, active, deleted, with_doi, no_title, no_year = row
            sources[source] = {
                "active": active,
                "deleted": deleted,
                "with_doi": with_doi,
                "missing_title": no_title,
                "missing_year": no_year,
            }
        bases = {
            f"{source}:{basis}": count
            for source, basis, count in self.conn.execute(
                """SELECT source, coalesce(match_basis, 'unknown'), count(*) FROM source_record
                   WHERE NOT deleted GROUP BY 1, 2 ORDER BY 1, 2"""
            ).fetchall()
        }
        works = self.conn.execute(
            """SELECT count(*) FILTER (WHERE status = 'active'),
                      count(*) FILTER (WHERE status = 'merged'),
                      count(*) FILTER (WHERE status = 'withdrawn')
               FROM work"""
        ).fetchone()
        mix = dict(
            self.conn.execute(
                """SELECT mix, count(*) FROM (
                       SELECT work_id, string_agg(DISTINCT source, '+' ORDER BY source) AS mix
                       FROM work_member GROUP BY work_id) m
                   GROUP BY mix ORDER BY count(*) DESC, mix"""
            ).fetchall()
        )
        multi = self.conn.execute(
            """SELECT count(*) FROM (SELECT work_id FROM work_member GROUP BY work_id
                                     HAVING count(*) > 1) m"""
        ).fetchone()[0]
        versions = self.conn.execute(
            "SELECT count(*) FROM work WHERE status = 'active' AND cardinality(versions) > 1"
        ).fetchone()[0]
        rules = dict(
            self.conn.execute(
                "SELECT match_rule, count(*) FROM work_member GROUP BY 1 ORDER BY 1"
            ).fetchall()
        )
        languages = dict(
            self.conn.execute(
                """SELECT coalesce(language, 'unknown'), count(*) FROM work
                   WHERE status = 'active' GROUP BY 1 ORDER BY 2 DESC, 1"""
            ).fetchall()
        )
        oa = dict(
            self.conn.execute(
                """SELECT coalesce(oa_status, 'unknown'), count(*) FROM work
                   WHERE status = 'active' GROUP BY 1 ORDER BY 2 DESC, 1"""
            ).fetchall()
        )
        departments = dict(
            self.conn.execute(
                """SELECT d, count(*) FROM work, unnest(departments) AS d
                   WHERE status = 'active' GROUP BY 1 ORDER BY 2 DESC, 1"""
            ).fetchall()
        )
        no_department = self.conn.execute(
            "SELECT count(*) FROM work WHERE status = 'active' AND cardinality(departments) = 0"
        ).fetchone()[0]
        review_open = self.conn.execute(
            "SELECT count(*) FROM match_review WHERE status = 'open'"
        ).fetchone()[0]
        return {
            "sources": sources,
            "match_basis": bases,
            "works": {
                "active": works[0],
                "merged_away": works[1],
                "withdrawn": works[2],
                "multi_record": multi,
                "with_several_versions": versions,
            },
            "source_mix": mix,
            "member_rules": rules,
            "languages": languages,
            "open_access": oa,
            "departments": departments,
            "without_department": no_department,
            "review_open": review_open,
        }

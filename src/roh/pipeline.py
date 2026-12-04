"""Runs the stages in order and records the run with its quality report.

Order: OpenAlex, then the repository, then Crossref (so its DOI filter already knows every
DOI the other two brought in), then linkage. Each stage moves its own watermark only once
its records are stored, so a run that fails part-way is simply run again.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path

import duckdb
import httpx

from . import crossref, openalex
from .config import Settings
from .crossref_api import CrossrefLookup
from .linkage import assign_work_ids, link
from .normalize import normalize_doi
from .oaipmh import OAIClient, project_record
from .records import InstitutionMatcher, SourceRecord
from .report import build_report, render_markdown, write_report_files
from .scan import LineFilter, candidate_lines, connect, load_values, scan
from .store import Store

log = logging.getLogger(__name__)

STAGES = ("openalex", "repository", "crossref", "link")


class _IdBlock:
    """Hands out work ids from the database sequence, fetched a block at a time."""

    def __init__(self, store: Store, size: int = 1000):
        self.store = store
        self.size = size
        self.pool: list[int] = []

    def __call__(self) -> int:
        if not self.pool:
            self.pool = self.store.allocate_work_ids(self.size)
        return self.pool.pop(0)


class Pipeline:
    def __init__(
        self,
        settings: Settings,
        store: Store,
        *,
        oai_http: httpx.Client | None = None,
        crossref_http: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.settings = settings
        self.store = store
        self.matcher = InstitutionMatcher(settings.institution, settings.departments)
        self.oai_http = oai_http
        self.crossref_http = crossref_http
        self.sleep = sleep

    def _duckdb(self, remote: bool = False) -> duckdb.DuckDBPyConnection:
        return connect(
            threads=self.settings.duckdb_threads,
            memory_limit=self.settings.duckdb_memory_limit,
            temp_directory=self.settings.work_dir / "duckdb-tmp",
            s3_region=self.settings.openalex.s3_region if remote else None,
        )

    def _line_filter(self, doi_field: bool = False) -> LineFilter:
        return LineFilter(
            literals=tuple(self.matcher.literal_needles()),
            pattern=self.matcher.name_needle_pattern(),
            doi_field=doi_field,
        )

    # ----------------------------------------------------------------------------------------
    def run(self, stages: Sequence[str] = STAGES, *, full: bool = False) -> tuple[int, dict, str]:
        unknown = set(stages) - set(STAGES)
        if unknown:
            raise ValueError(f"unknown stage(s): {', '.join(sorted(unknown))}")
        ordered = [stage for stage in STAGES if stage in stages]
        self.settings.work_dir.mkdir(parents=True, exist_ok=True)
        run_id = self.store.start_run(ordered)
        results: dict[str, dict] = {}
        try:
            for stage in ordered:
                started = time.monotonic()
                log.info("run %d: %s", run_id, stage)
                results[stage] = getattr(self, f"_stage_{stage}")(run_id, full)
                results[stage]["seconds"] = round(time.monotonic() - started, 2)
            report = build_report(self.store.run_info(run_id), results, self.store.register_stats())
            markdown = render_markdown(report)
            self.store.finish_run(run_id, "succeeded", report, markdown)
            write_report_files(report, markdown, self.settings.work_dir / "reports")
            return run_id, report, markdown
        except Exception as exc:
            try:
                self.store.finish_run(run_id, "failed", error=f"{type(exc).__name__}: {exc}")
            except Exception:  # the database itself may be what failed
                log.exception("could not record the failure of run %d", run_id)
            raise

    # OpenAlex ---------------------------------------------------------------------------------
    def _stage_openalex(self, run_id: int, full: bool) -> dict:
        cfg = self.settings.openalex
        if not cfg.snapshot:
            return {"skipped": "no snapshot configured"}
        warnings: list[str] = []
        previous = None if full else self.store.watermark("openalex.updated_date")
        manifest = openalex.read_manifest(cfg.snapshot)
        files = openalex.select_files(
            manifest, previous, full, self.store.scanned_files("openalex")
        )
        selected = 0

        con = self._duckdb(remote=openalex.is_remote(cfg.snapshot))
        try:
            result = scan(con, [f.path for f in files], (), self._line_filter())

            def records() -> Iterator[SourceRecord]:
                nonlocal selected
                for record in openalex.iter_records(candidate_lines(con), self.matcher):
                    selected += 1
                    yield record

            counts = self.store.upsert_records(records(), run_id)

            deleted = 0
            removed = openalex.deleted_work_ids(
                con, cfg.snapshot, self.store.active_ids("openalex")
            )
            if removed is None:
                warnings.append(
                    "the snapshot carries no deletion log, so works deleted upstream stay in "
                    "the register"
                )
            else:
                deleted += self.store.mark_deleted("openalex", removed, run_id)
            if cfg.merged_ids:
                merged = openalex.merged_work_ids(
                    con, cfg.merged_ids, self.store.active_ids("openalex")
                )
                deleted += self.store.mark_deleted("openalex", merged, run_id)
        finally:
            con.close()

        by_path = {f.path: f for f in files}
        rows = []
        for stat in result.files:
            meta = by_path.get(stat.path)
            rows.append(
                {
                    "path": stat.path,
                    "updated_date": meta.updated_date if meta else None,
                    "content_length": meta.content_length if meta else None,
                    "record_count": meta.record_count if meta else None,
                    "lines": stat.lines,
                    "candidates": stat.candidates,
                }
            )
            if meta and meta.record_count is not None and meta.record_count != stat.lines:
                warnings.append(
                    f"{stat.path}: the manifest lists {meta.record_count} records, "
                    f"the scan read {stat.lines} lines"
                )
        self.store.record_snapshot_files("openalex", rows, run_id)

        watermark = previous
        if files:
            newest = max(f.updated_date for f in files)
            after = openalex.read_manifest(cfg.snapshot)
            if after.signature() != manifest.signature():
                warnings.append(
                    "the snapshot manifest changed during the scan; the watermark stays where "
                    "it was and the next run reads these partitions again"
                )
            else:
                self.store.set_watermark("openalex.updated_date", newest, run_id)
                watermark = newest
        return {
            "manifest_date": manifest.date,
            "files": len(files),
            "bytes": sum(f.content_length or 0 for f in files),
            "lines_scanned": result.lines,
            "candidates": result.candidates,
            "selected": selected,
            "new": counts.new,
            "changed": counts.changed,
            "unchanged": counts.unchanged,
            "deleted": deleted,
            "watermark": watermark,
            "warnings": warnings,
        }

    # Repository -------------------------------------------------------------------------------
    def _stage_repository(self, run_id: int, full: bool) -> dict:
        cfg = self.settings.repository
        if not cfg.endpoint:
            return {"skipped": "no repository endpoint configured"}
        client = OAIClient(cfg.endpoint, client=self.oai_http, sleep=self.sleep)
        since = None if full else self.store.watermark("repository.datestamp")
        latest = since
        harvested = 0
        state: dict[str, bool] = {}  # identifier -> deleted, as of its last appearance

        def records(granularity: str) -> Iterator[SourceRecord]:
            nonlocal latest, harvested
            for record in client.list_records(
                cfg.metadata_prefix,
                from_=since,
                set_spec=cfg.set_spec,
                granularity=granularity,
            ):
                harvested += 1
                stamp = record.header.datestamp
                if stamp and (latest is None or stamp > latest):
                    latest = stamp
                state[record.header.identifier] = record.header.deleted
                if not record.header.deleted:
                    yield project_record(record, self.matcher)

        try:
            identify = client.identify()
            counts = self.store.upsert_records(records(identify.granularity), run_id)
        finally:
            client.close()
        gone = [identifier for identifier, deleted in state.items() if deleted]
        deleted = self.store.mark_deleted("repository", gone, run_id)
        if latest:
            self.store.set_watermark("repository.datestamp", latest, run_id)
        return {
            "granularity": identify.granularity,
            "requests": client.requests,
            "token_restarts": client.restarts,
            "harvested": harvested,
            "selected": harvested - len(gone),
            "new": counts.new,
            "changed": counts.changed,
            "unchanged": counts.unchanged,
            "deleted": deleted,
            "watermark": latest,
        }

    # Crossref ---------------------------------------------------------------------------------
    def _stage_crossref(self, run_id: int, full: bool) -> dict:
        cfg = self.settings.crossref
        out: dict = {"new": 0, "changed": 0, "unchanged": 0, "selected": 0, "warnings": []}
        known = self.store.known_dois()

        if cfg.dump:
            identity = crossref.dump_identity(cfg.dump)
            if not full and self.store.watermark("crossref.dump") == identity:
                out["dump"] = "unchanged since its last scan, not read again"
                out["watermark"] = identity
            else:
                out.update(self._scan_crossref_dump(cfg.dump, known, run_id))
                self.store.set_watermark("crossref.dump", identity, run_id)
                out["watermark"] = identity
        else:
            out["dump"] = "no dump configured"

        if cfg.api_lookup:
            dois = self.store.dois_without_crossref(cfg.api_recheck_days, cfg.api_max_lookups)
            if dois:
                lookup = CrossrefLookup(
                    cfg.api_base,
                    mailto=cfg.api_mailto,
                    rate_per_second=cfg.api_rate_per_second,
                    client=self.crossref_http,
                    sleep=self.sleep,
                )
                found: list[SourceRecord] = []
                results: list[tuple[str, bool]] = []
                try:
                    for doi in dois:
                        message = lookup.fetch(doi)
                        results.append((doi, message is not None))
                        if message:
                            # Asked for on purpose, so kept whatever its affiliations say; the
                            # answer may carry the DOI's primary form instead of an alias.
                            asked = {doi, normalize_doi(message.get("DOI")) or doi}
                            record = crossref.project_crossref(message, self.matcher, asked)
                            if record:
                                found.append(record)
                finally:
                    if self.crossref_http is None:
                        lookup.close()
                counts = self.store.upsert_records(found, run_id)
                self.store.record_lookups(results, run_id)
                out["new"] += counts.new
                out["changed"] += counts.changed
                out["unchanged"] += counts.unchanged
                out["api"] = {
                    "asked": len(dois),
                    "found": len(found),
                    "not_found": sum(1 for _, ok in results if not ok),
                }
        return out

    def _scan_crossref_dump(self, dump: str, known: set[str], run_id: int) -> dict:
        selected = 0

        def counted(records: Iterator[SourceRecord]) -> Iterator[SourceRecord]:
            nonlocal selected
            for record in records:
                selected += 1
                yield record

        if Path(dump).is_file():
            stream = crossref.TarStream(dump, self.matcher, known)
            counts = self.store.upsert_records(
                counted(crossref.iter_records(stream.lines(), self.matcher, known)), run_id
            )
            result = stream.result
        else:
            files = crossref.list_dump_files(dump)
            con = self._duckdb()
            try:
                load_values(con, "known_dois", sorted(known))
                result = scan(
                    con, files.line_files, files.document_files, self._line_filter(doi_field=True)
                )
                counts = self.store.upsert_records(
                    counted(crossref.iter_records(candidate_lines(con), self.matcher, known)),
                    run_id,
                )
            finally:
                con.close()
        self.store.record_snapshot_files(
            "crossref",
            [
                {
                    "path": stat.path,
                    "updated_date": None,
                    "content_length": None,
                    "record_count": None,
                    "lines": stat.lines,
                    "candidates": stat.candidates,
                }
                for stat in result.files
            ],
            run_id,
        )
        return {
            "files": len(result.files),
            "lines_scanned": result.lines,
            "candidates": result.candidates,
            "selected": selected,
            "new": counts.new,
            "changed": counts.changed,
            "unchanged": counts.unchanged,
        }

    # Linkage ----------------------------------------------------------------------------------
    def _stage_link(self, run_id: int, full: bool) -> dict:
        records = self.store.link_records()
        decisions = self.store.review_decisions()
        con = self._duckdb()
        try:
            result = link(
                records,
                self.settings.linkage,
                decisions,
                con=con,
                work_dir=self.settings.work_dir,
            )
        finally:
            con.close()
        previous = self.store.previous_membership()
        assigned, retired = assign_work_ids(result.clusters, previous, _IdBlock(self.store))
        counts = self.store.write_works(
            assigned, retired, result, {r.rid: r for r in records}, run_id
        )
        open_pairs = self.store.sync_review(result.review, run_id)
        return {
            **result.stats,
            "created": counts.created,
            "updated": counts.updated,
            "unchanged": counts.unchanged,
            "merged": counts.merged,
            "withdrawn": counts.withdrawn,
            "review_open": open_pairs,
        }

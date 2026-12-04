"""Raw-line scanning of large gzip JSON dumps with DuckDB.

The OpenAlex works snapshot (675.3 GB of gzip JSON Lines in the 2026-10-14 release) and the
Crossref public data file (208 GB compressed in 2026) are too large to parse record by record
in Python. The scanner reads every line as one opaque VARCHAR, keeps the lines that contain
one of the institution's needles (ROR ids, OpenAlex institution ids, affiliation names, or a
DOI already in the register) and hands only those candidate lines on to be parsed as JSON.
DuckDB decompresses and filters the files in parallel, one file per thread, and the same
query reads local files or objects in a public S3 bucket.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import duckdb

log = logging.getLogger(__name__)

# Lines are read as CSV with a single column. Raw control characters never occur inside valid
# JSON text (they must be escaped), so with U+0001 as the delimiter a line is never split.
DELIMITER = chr(1)
MAX_LINE_SIZE = 64 * 1024 * 1024  # a work with thousands of authors runs to several MB
MAX_DOCUMENT_SIZE = 1024 * 1024 * 1024  # older Crossref files hold one JSON document each

# The record's own DOI, from the parsed line. A regular expression cannot pick it out: in
# Crossref's key order the funder list (whose entries carry funder registry DOIs) comes before
# the record's "DOI" field, and the reference list after it carries cited DOIs. TRY keeps one
# malformed line from stopping a scan of the whole file; such a line just does not match.
_OWN_DOI = "lower(TRY(json_extract_string(line, '$.DOI')))"


def sql_str(value: str) -> str:
    """SQL string literal."""
    return "'" + value.replace("'", "''") + "'"


def sql_list(values: Sequence[str]) -> str:
    return "[" + ", ".join(sql_str(value) for value in values) + "]"


def connect(
    threads: int | None = None,
    memory_limit: str | None = None,
    temp_directory: str | Path | None = None,
    s3_region: str | None = None,
) -> duckdb.DuckDBPyConnection:
    """In-memory DuckDB connection tuned for long streaming scans."""
    con = duckdb.connect()
    # Output order does not matter for a filter; dropping it lets DuckDB stream more freely.
    con.execute("SET preserve_insertion_order = false")
    if threads:
        con.execute(f"SET threads = {int(threads)}")
    if memory_limit:
        con.execute(f"SET memory_limit = {sql_str(memory_limit)}")
    if temp_directory:
        Path(temp_directory).mkdir(parents=True, exist_ok=True)
        con.execute(f"SET temp_directory = {sql_str(str(temp_directory))}")
    if s3_region:
        # Anonymous access: the OpenAlex bucket is public, no AWS account is needed.
        con.execute(
            "CREATE OR REPLACE SECRET roh_public_s3 "
            f"(TYPE s3, PROVIDER config, REGION {sql_str(s3_region)})"
        )
    return con


@dataclass(frozen=True)
class LineFilter:
    """What makes a raw line a candidate.

    ``literals`` are matched case-sensitively (identifiers), ``pattern`` is an RE2 pattern
    (affiliation names, usually case-insensitive), and with ``doi_field`` a line also passes
    when the record's own top-level ``DOI`` is one of the DOIs in the ``known_dois`` table.
    """

    literals: tuple[str, ...] = ()
    pattern: str | None = None
    doi_field: bool = False

    def text_condition(self) -> str:
        """SQL condition on ``line``, with the needles inlined as quoted constants."""
        conditions = [f"strpos(line, {sql_str(literal)}) > 0" for literal in self.literals]
        if self.pattern:
            conditions.append(f"regexp_matches(line, {sql_str(self.pattern)})")
        return " OR ".join(conditions) or "false"


@dataclass(frozen=True)
class FileStats:
    path: str
    lines: int
    candidates: int


@dataclass
class ScanResult:
    files: list[FileStats] = field(default_factory=list)

    @property
    def lines(self) -> int:
        return sum(f.lines for f in self.files)

    @property
    def candidates(self) -> int:
        return sum(f.candidates for f in self.files)


def load_values(con: duckdb.DuckDBPyConnection, table: str, values: Sequence[str]) -> None:
    """(Re)creates a one-column VARCHAR table ``table(value)`` holding distinct values."""
    # One round trip: the values travel as a single list parameter and are unnested in SQL.
    con.execute(
        f"CREATE OR REPLACE TEMP TABLE {table} AS "
        "SELECT DISTINCT unnest(CAST(? AS VARCHAR[])) AS value",
        [list(values)],
    )


def scan(
    con: duckdb.DuckDBPyConnection,
    line_files: Sequence[str],
    document_files: Sequence[str] = (),
    line_filter: LineFilter = LineFilter(),
) -> ScanResult:
    """Scans the files once and keeps candidate lines in the table ``scan_result``.

    The table is a regular table of the (in-memory) database rather than a temp table, so a
    cursor can stream it while the connection itself runs other queries.

    ``line_files`` are gzip JSON Lines (OpenAlex parts, recent Crossref files);
    ``document_files`` are gzip JSON documents holding a list of records under ``items``
    (older Crossref releases). With ``line_filter.doi_field`` the caller must have loaded
    the table ``known_dois(value)`` with lower-case DOIs first.
    """
    sources = []
    if line_files:
        sources.append(
            "SELECT filename, line FROM read_csv("
            f"{sql_list(line_files)}, columns = {{'line': 'VARCHAR'}}, "
            f"delim = {sql_str(DELIMITER)}, quote = '', escape = '', header = false, "
            "auto_detect = false, compression = 'gzip', filename = true, "
            f"max_line_size = {MAX_LINE_SIZE})"
        )
    if document_files:
        sources.append(
            "SELECT filename, CAST(unnest(json_extract(json, '$.items[*]')) AS VARCHAR) AS line "
            f"FROM read_json_objects({sql_list(document_files)}, format = 'auto', "
            f"filename = true, compression = 'gzip', maximum_object_size = {MAX_DOCUMENT_SIZE})"
        )
    if not sources:
        con.execute(
            "CREATE OR REPLACE TABLE scan_result (filename VARCHAR, lines BIGINT, hits VARCHAR[])"
        )
        return ScanResult()

    text_hit = line_filter.text_condition()
    union = " UNION ALL ".join(sources)
    # One scalar test per line keeps the plan a stream: the DOI test is a hash lookup into
    # known_dois (a mark join), so no line is held in memory unless it is a candidate.
    doi_hit = f"{_OWN_DOI} IN (SELECT value FROM known_dois)" if line_filter.doi_field else "false"
    query = f"""
        CREATE OR REPLACE TABLE scan_result AS
        WITH src AS ({union}),
        marked AS (SELECT filename, line, ({text_hit}) OR ({doi_hit}) AS hit FROM src)
        SELECT filename, count(*) AS lines, list(line) FILTER (WHERE hit) AS hits
        FROM marked GROUP BY filename
    """
    con.execute(query)
    rows = con.execute(
        "SELECT filename, lines, coalesce(len(hits), 0) FROM scan_result ORDER BY filename"
    ).fetchall()
    result = ScanResult([FileStats(path, int(lines), int(hits)) for path, lines, hits in rows])
    log.info(
        "scanned %d files, %d lines, %d candidate lines",
        len(result.files),
        result.lines,
        result.candidates,
    )
    return result


def candidate_lines(con: duckdb.DuckDBPyConnection, batch: int = 2000) -> Iterator[str]:
    """Streams the candidate lines kept by the last :func:`scan`."""
    cursor = con.cursor()
    cursor.execute(
        "SELECT line FROM (SELECT unnest(hits) AS line FROM scan_result) WHERE line IS NOT NULL"
    )
    while rows := cursor.fetchmany(batch):
        for (line,) in rows:
            yield line

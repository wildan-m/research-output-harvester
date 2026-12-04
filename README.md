# Research Output Harvester

A batch pipeline that keeps one deduplicated publication register for a university research
office. It selects the institution's works from three sources, links the records that describe
the same work, and stores the register in PostgreSQL with a quality report for every run:

- the **OpenAlex works snapshot** (675.3 GB of gzip JSON Lines in the 2026-10-14 release),
  scanned in place from the public S3 bucket or from a local copy;
- the **Crossref public data file** (208 GB compressed in 2026), with Crossref REST lookups for
  DOIs that appear between two annual files;
- the institution's **repository**, harvested over OAI-PMH.

Records are selected by the institution's ROR and OpenAlex ids and by its name as authors print
it, in several languages and scripts. The register tracks departments, open-access status,
languages and versions (preprint, accepted manuscript, published), and keeps work ids stable
from run to run. Pairs the linker is unsure about wait in a review queue, and the decisions
made there are applied on later runs.

The institution here, Harrowfield Institute of Technology, is fictional, and so is every record
in the test corpus (see [About the data](#about-the-data)).

## How it works

```
OpenAlex snapshot ─── DuckDB raw-line scan ─── parse candidates ──┐
OAI-PMH repository ── ListRecords, resumption tokens, deletions ──┤
Crossref data file ── DuckDB raw-line scan, plus known DOIs ──────┼──► source_record (PostgreSQL)
Crossref REST API ─── lookups for DOIs without a Crossref record ─┘          │
                                                                             ▼
                      linkage: same DOI, version relations, scored matches ──► work, work_member,
                                                                               match_review
                                                                             │
                                                    quality report (Markdown and JSON) per run
```

A run executes the stages in this order: `openalex`, `repository`, `crossref`, `link`. Crossref
comes after the other two so that its filter already knows every DOI they brought in.

**Scanning the dumps.** Parsing hundreds of millions of JSON records in Python is the slow part,
so the dumps are filtered before anything is parsed. DuckDB reads every gzip file as raw lines
(one opaque text value per line), keeps the lines that contain one of the institution's
identifiers or match one of its names, and, for Crossref, the lines whose own DOI is already in
the register. Only those candidate lines are parsed and checked in Python. DuckDB decompresses
the files in parallel, and the same query reads local files or the public bucket.

**Selecting records.** A record belongs to the institution when an author's affiliation carries
its ROR id or OpenAlex institution id, or prints one of its names. Names are matched without
regard to case, tolerating dots, commas, hyphens and extra spaces between words, and also in the
`\uXXXX` form of a dump written with ASCII-only escaping. Crossref records are also selected
when their DOI is already in the register, because most Crossref deposits carry no affiliations
at all. Departments come from affiliation phrases in any of the configured languages, compared
after Unicode NFKC and case folding, and from the repository's set memberships. The reason each
record was selected (`ror`, `institution_id`, `affiliation_name`, `doi`, or `deposited` for the
repository's own records) is stored and counted in the report.

**Linking.** See [Linkage](#linkage).

| Module | Role |
| --- | --- |
| `roh/openalex.py` | snapshot manifest, partition selection, deletion log, projection of a work |
| `roh/crossref.py` | data file listing (JSON Lines, older JSON documents, or the release `.tar` read as a stream), projection |
| `roh/crossref_api.py` | single-DOI REST lookups: `mailto` contact, pacing, `Retry-After` |
| `roh/oaipmh.py` | OAI-PMH client: Identify, ListRecords, resumption tokens, deleted records, protocol errors, retries |
| `roh/scan.py` | the DuckDB raw-line scanner |
| `roh/normalize.py` | DOI, title, name and language normalisation; blocking tokens (bigrams for CJK titles) |
| `roh/records.py` | the common record shape and the institution matcher |
| `roh/linkage.py` | candidate pairs, scoring, union-find, stable work ids |
| `roh/store.py`, `roh/migrations/` | PostgreSQL schema, reads and writes |
| `roh/pipeline.py` | stage order, watermarks, run bookkeeping |
| `roh/report.py` | the quality report |
| `roh/cli.py` | the `roh` command |
| `roh/corpus.py`, `roh/standins.py` | the synthetic corpus, and OAI-PMH and Crossref REST stand-ins for the tests and the local run |

## Running it locally

The local run uses the synthetic corpus: two releases of an OpenAlex snapshot, a Crossref data
file, a repository served over OAI-PMH and a Crossref REST API stand-in. It needs Python 3.12,
[uv](https://docs.astral.sh/uv/) and a PostgreSQL server where you can create a database.

```sh
uv sync

# 1. Write the corpus and one configuration file per release.
uv run python scripts/make_corpus.py corpus

# 2. In a second terminal, serve the repository and the Crossref REST stand-ins
#    on 127.0.0.1:8765 (Ctrl-C stops them).
uv run python scripts/serve_local_sources.py corpus

# 3. Harvest release 1, then release 2, which is read incrementally.
createdb roh_local
export DATABASE_URL=postgresql://localhost/roh_local
uv run roh --config corpus/release-1.yaml run
uv run roh --config corpus/release-2.yaml run

# 4. Read the report, work through the review queue, relink.
uv run roh --config corpus/release-2.yaml report
uv run roh --config corpus/release-2.yaml review
uv run roh --config corpus/release-2.yaml decide openalex:W9000000007 \
    repository:oai:repository.harrowfield.test:1006 accept --by "research office"
uv run roh --config corpus/release-2.yaml link
```

The first run prints `run 1 succeeded: 18 works in the register, 2 pairs open for review`. The
reports are written to `corpus/state/reports/` and kept in the database (`roh report --run N`).

`scripts/local_run.py` does steps 1 to 3 in one go, with a private PostgreSQL started from the
`pgserver` package (dev group) in a temporary folder, and copies the two reports to
`docs/reports/`. The reports in that folder come from it.

All commands: `run [--full] [--stages ...]`, `openalex`, `oai`, `crossref`, `link`,
`report [--run N] [--format markdown|json]`, `review [--limit N]`,
`decide LEFT RIGHT accept|reject [--by NAME]` and `migrate`. Every command applies pending
migrations first. The database URL comes from `--database-url`, then `storage.database_url` in
the configuration, then `$DATABASE_URL`.

## Configuration

One YAML file per institution; [`config/harrowfield.yaml`](config/harrowfield.yaml) is the
full configuration of the fictional institution. Values written as `env:NAME` are read from
the environment.

| Key | Meaning |
| --- | --- |
| `institution.name` | display name |
| `institution.ror_ids`, `institution.openalex_ids` | identifiers matched in affiliations (exact) |
| `institution.affiliation_names` | printed names in every language authors use; matched after folding |
| `departments[].name` / `match` / `oai_sets` | a department, the affiliation phrases that name it, the repository sets that hold it |
| `sources.openalex.snapshot` | the works folder: `s3://openalex/data/jsonl/works` (read anonymously) or a local copy |
| `sources.openalex.s3_region` | region of the bucket |
| `sources.openalex.merged_ids` | optional glob of the legacy `merged_ids` files, for releases before 2026-09-23, which had no deletion log |
| `sources.crossref.dump` | the data file: the downloaded `.tar`, or a folder of its `.jsonl.gz` (or older `.json.gz`) files |
| `sources.crossref.api_lookup`, `api_base`, `api_mailto` | REST lookups on or off, API address, contact address sent with every request |
| `sources.crossref.api_rate_per_second`, `api_max_lookups`, `api_recheck_days` | request pace, lookups per run, days before a DOI Crossref did not know is asked again |
| `sources.repository.endpoint`, `metadata_prefix`, `set` | OAI-PMH base URL, metadata format (`oai_dc`), optional set to harvest |
| `linkage.accept`, `linkage.review` | score thresholds for merging and for the review queue (0.90 and 0.75) |
| `linkage.max_block`, `linkage.year_window` | blocking limits (see [Linkage](#linkage)) |
| `storage.database_url`, `storage.work_dir` | PostgreSQL URL; folder for reports and DuckDB spill files |
| `storage.duckdb_threads`, `storage.duckdb_memory_limit` | scan parallelism and memory cap (default: every core, DuckDB's default limit) |

## Incremental runs

| Source | Watermark | What a run reads |
| --- | --- | --- |
| OpenAlex | the newest `updated_date` partition read | partitions dated on or after the watermark, skipping files a successful run already scanned at the same size; then the deletion log (`deleted_ids.csv.gz`) is applied to the register |
| Repository | the newest datestamp harvested | `ListRecords` from the watermark (inclusive) at the granularity the repository declares in `Identify`; deleted headers become deletions |
| Crossref data file | the release's identity (name, file count, total size) | nothing while the release is unchanged; the whole file when a new one arrives |
| Crossref REST | a per-DOI lookup log | register DOIs without a Crossref record that were not asked within `api_recheck_days`, at most `api_max_lookups` per run |
| Linkage | none | the whole register, every run (it is institution-sized); work ids carry over |

OpenAlex moves a changed work out of its old partition into the partition of its new
`updated_date`, so a copy that is current as of date X only needs the partitions dated after X
([OpenAlex: keeping in sync](https://help.openalex.org/access/sync)). The harvester also reads
the partition dated X itself again, file by file, in case a later release added to it. As the
OpenAlex documentation advises, it reads the manifest again after the scan and only moves the
watermark when the manifest is unchanged.

Every record is stored with a hash of its content: a record seen again unchanged only gets its
`last_seen_run` updated, and changed records are upserted. A record that was deleted and comes
back counts as changed. Each stage moves its watermark only after all of its records are
stored, so a run that fails part-way is marked `failed` and can simply be run again. `--full`
ignores the watermarks.

## Linkage

Records are joined into works by three kinds of evidence, strongest first:

1. **the same DOI** after normalisation (lower case; `https://doi.org/`, `doi:` and
   `info:doi/` prefixes and URL-encoded slashes undone);
2. **a version relation**: Crossref's `is-preprint-of`, `has-preprint` and `is-version-of`
   links, and the other DOIs OpenAlex lists among a work's locations;
3. **a scored match**, for records with no such evidence, such as a repository record without a
   DOI.

Titles are compared in a folded form: markup removed, Unicode NFKC (so half-width katakana
equals full-width), case and accents folded, punctuation turned into spaces. Candidate pairs for
the scored match come from blocking in DuckDB: records that share one of their three longest
title tokens (bigrams for Chinese and Japanese titles) and lie within `year_window` years of
each other; tokens shared by more than `max_block` records are dropped as too common. Each pair
is scored:

- title similarity = 0.5 × Jaro-Winkler on the folded title + 0.25 × token Jaccard +
  0.25 × token overlap;
- score = 0.6 × title similarity + 0.3 × author surname overlap + 0.1 × year closeness, or
  0.85 × title similarity + 0.15 × year closeness when either record lists no authors;
- year closeness = 1 − 0.2 × the difference in years (0.5 when a year is missing);
- two records with different DOIs that are both preprints, or both not, are never scored.

Pairs scoring at or above `accept` (0.90) are merged, and pairs between `review` (0.75) and
`accept` go to the review queue. A pair above `accept` also goes to review instead when its
title has fewer than three tokens ("Editorial"), or when the merge would put two different
published DOIs into one work: a scored match never overrides two registrations. Works are the
connected components of the accepted links (union-find).

Work ids are kept from run to run. A work keeps the smallest previous id among its records;
when two works merge, the other id is marked `merged` and points to the surviving work; when a
work splits, its largest part keeps the id. A work whose records have all left the register is
marked `withdrawn` rather than deleted. A reviewer's `accept` joins the two works, and `reject`
keeps them apart on every later run.

## The quality report

Each run writes `run-NNNN.md` and `run-NNNN.json` to `storage.work_dir/reports/` and stores
both in `harvest_run`. [`docs/reports/`](docs/reports/) holds the two reports of the local run.

- **run**: id, start and end (UTC), stages run.
- **stages.openalex** and **stages.crossref**: files scanned (for OpenAlex also their bytes and
  the manifest date), lines scanned, pre-filter candidates, records selected after parsing,
  time; for Crossref also the REST lookups (asked, found, not held by Crossref) and whether the
  data file was read or skipped as unchanged.
- **stages.\*** for each source: records new, changed, unchanged and deleted in this run, and
  the watermark after the run; for the repository also the requests made, the granularity and
  how often an expired resumption token forced a restart.
- **stages.link**: links by evidence (same DOI, version relation, scored match, reviewer
  decision), candidate pairs scored, pairs sent to review, pairs held for a DOI conflict, works
  created, updated, merged and withdrawn.
- **register**: active works, works backed by more than one record, works holding more than one
  version; per source the active and deleted records, DOI coverage, records without a title or
  a year; works by source combination; records by selection basis; works by language, by
  open-access status and by department, and works with no department recognised; open review
  pairs.
- **warnings**: such as a manifest record count that does not match the lines read, a
  snapshot without a deletion log, or a manifest that changed during the scan.

## Database

`src/roh/migrations/` holds the schema; `roh migrate` (and every other command) applies the
files not yet recorded in `schema_migration`.

| Table | Holds |
| --- | --- |
| `harvest_run` | one row per run: stages, status, error, report (JSON and Markdown) |
| `source_record` | one row per source record: normalised fields, raw JSON, content hash, first/last seen and last changed run, deletion |
| `work`, `work_member` | the register: one row per work with its summary fields and status, and which records back it, by which rule |
| `match_review` | the review queue and the reviewers' decisions |
| `watermark`, `snapshot_file`, `doi_lookup` | incremental state: watermarks, OpenAlex files scanned, Crossref REST lookups |

Records arrive through `COPY` into temporary tables and are merged with `INSERT ... ON CONFLICT`,
one transaction per batch.

## Tests

```sh
uv run pytest                 # unit tests, plus the PostgreSQL tests when a server is available
uv run ruff check && uv run ruff format --check
```

The unit tests need nothing but the repository. The PostgreSQL tests (marker `postgres`) cover
the store and whole pipeline runs over both corpus releases: incremental counts, stable work
ids, a withdrawn work, review decisions, a `--full` rerun, a failed run that must not move a
watermark, and the command line against the stand-ins served over real HTTP. They run against
`TEST_DATABASE_URL` when it is set, creating and dropping a database per test; otherwise they
start a private PostgreSQL from the `pgserver` package (dev group) in a temporary folder, and
they are skipped when neither is possible. `.github/workflows/ci.yml` runs the lint and the
whole suite against a PostgreSQL service container.

## Performance

`scripts/bench_prefilter.py` writes gzip JSON Lines shaped like the two dumps (background works
of other institutions with the bulky fields real records carry, and the institution's own works
mixed in at one in ten thousand), scans them with the pipeline's own scanner, checks the
candidates with the pipeline's parsers, and deletes the files afterwards.

Measured on an Apple M4 Pro (12 cores, 24 GB RAM, macOS) with DuckDB 2.0.1, 999,984 records
per source in 48 files each, median of three scans:

| Files | Compressed size | Filter | Median | Compressed MB/s | Records/s | Candidates | Selected |
| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: |
| OpenAlex-shaped | 1.42 GB (1,418 B/record) | names and identifiers | 4.62 s | 307.0 | 216,493 | 120 | 100 |
| Crossref-shaped | 1.29 GB (1,289 B/record) | names and identifiers | 3.81 s | 338.1 | 262,318 | 100 | 100 |
| Crossref-shaped | 1.29 GB | names, identifiers and 50,100 known DOIs | 4.44 s | 290.6 | 225,452 | 200 | 200 |

- The 20 OpenAlex candidates that were not selected are background works whose titles mention
  the institution; the parser drops them.
- One Python process decompressing and parsing every line manages 19,153 records/s on the
  OpenAlex-shaped files and 23,119 on the Crossref-shaped ones, about ten times slower.
- Peak resident memory of the benchmark process was 3.24 GiB.
- The files were in the operating system's page cache. At the same rates the 675.3 GB snapshot
  would take about 37 minutes and the 208 GB Crossref file about 12, provided the disk or the
  network delivers 300 MB/s; that is an extrapolation, not a measurement. Reading the snapshot
  from S3, the network sets the pace.

To repeat it: `uv run python scripts/bench_prefilter.py --records 1000000 --files 48` (about
1.5 GB of free disk; `--json FILE` keeps the numbers).

## Source formats

Checked against the sources in December 2026:

- **OpenAlex snapshot**: `s3://openalex/data/jsonl/works/` holds `manifest.json` (per file: URL,
  `content_length`, `record_count`), `deleted_ids.csv.gz` (header `work_id,deleted_date`,
  cumulative) and `updated_date=YYYY-MM-DD/part_NNNN.gz`, one work per line. The 2026-10-14
  manifest lists 1,898 files, 464,765,485 works and 675,298,563,638 bytes. The deletion log has
  been in the public bucket since the 2026-09-23 release. The scanner and the OpenAlex parser
  were also run over real lines: all 489 works of one 2016 partition file (the count its
  manifest gives) and the first 6,157 works of a 2026-10-10 file; with the institution most
  frequent in those lines as the target, they selected the same 87 works an independent count
  finds.
- **Crossref public data file**: the 2026 file holds nearly 180 million records in JSON Lines,
  208 GB compressed ([Crossref, 17 March 2026](https://www.crossref.org/blog/2026-public-data-file-now-available/)).
  In Crossref's record layout the `funder` list, whose entries carry funder registry DOIs, comes
  before the record's own `DOI`, and the `reference` list with cited DOIs comes after it, so the
  scanner takes the record's own DOI from the parsed line rather than the first `"DOI"` in the
  text. Earlier releases were gzip JSON files holding many records each
  ([Crossref on its formats](https://www.crossref.org/blog/increasing-crossref-data-reusability-with-format-experiments/));
  the scanner reads those records from the `items` list, the layout of the REST API's list
  responses. That layout has not been checked against an actual older release.
- **Repository**: OAI-PMH 2.0 with unqualified Dublin Core (`oai_dc`), OpenAIRE vocabulary for
  types, versions and access rights where the repository uses it.

## About the data

Everything in the corpus is invented: the institution, the other institutions, every identifier
and every person. ROR ids contain letters ROR never issues, DOIs use Crossref's `10.5555` test
prefix, OpenAlex ids are made up, the repository lives under the reserved `.test` domain, and
authors are named "Test Author N". The corpus is written in the real file layouts and covers the
cases the register has to get right: the same paper in three sources, titles in Japanese,
Chinese, Russian, German, French and Spanish, affiliations printed only by name, preprints
linked by a relation, by an OpenAlex location or only by a similar title, a repository record
that only nearly matches, two registered versions that must stay apart, a JSON line written
with ASCII-only escaping, a title that merely mentions the institution, DOIs Crossref does not
hold, and a second release with new, changed, re-indexed and deleted works.

## License

Proprietary, all rights reserved. The repository is public so the code can be read; using, copying or distributing it needs written permission. See [LICENSE](LICENSE).

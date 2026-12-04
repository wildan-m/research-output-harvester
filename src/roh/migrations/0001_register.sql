-- Publication register schema.
--
-- source_record  one row per record per source, as last seen; deletions are tombstoned
-- work           one row per publication in the register; ids are stable across runs
-- work_member    which source records make up each work, and on what evidence
-- match_review   scored pairs waiting for (or holding) a person's decision
-- harvest_run    one row per run, with its quality report
-- watermark      where each source's next incremental run starts
-- snapshot_file  which dump files each run scanned, with line and candidate counts
-- doi_lookup     Crossref REST lookups, so a DOI Crossref does not hold is not asked again daily

CREATE TABLE harvest_run (
    id               bigserial PRIMARY KEY,
    started_at       timestamptz NOT NULL DEFAULT now(),
    finished_at      timestamptz,
    status           text NOT NULL DEFAULT 'running'
                     CHECK (status IN ('running', 'succeeded', 'failed')),
    stages           text[] NOT NULL,
    report           jsonb,
    report_markdown  text,
    error            text
);

CREATE TABLE source_record (
    source            text NOT NULL CHECK (source IN ('openalex', 'crossref', 'repository')),
    source_id         text NOT NULL,
    doi               text,
    title             text,
    title_key         text,
    publication_year  integer,
    work_type         text,
    language          text,
    oa_status         text,
    version           text,
    venue             text,
    authors           jsonb NOT NULL DEFAULT '[]',
    surnames          text[] NOT NULL DEFAULT '{}',
    departments       text[] NOT NULL DEFAULT '{}',
    related_dois      text[] NOT NULL DEFAULT '{}',
    match_basis       text,
    raw               jsonb NOT NULL,
    content_hash      text NOT NULL,
    source_updated    text,
    deleted           boolean NOT NULL DEFAULT false,
    first_seen_run    bigint NOT NULL REFERENCES harvest_run (id),
    last_seen_run     bigint NOT NULL REFERENCES harvest_run (id),
    last_changed_run  bigint NOT NULL REFERENCES harvest_run (id),
    deleted_run       bigint REFERENCES harvest_run (id),
    PRIMARY KEY (source, source_id)
);
CREATE INDEX source_record_doi_idx ON source_record (doi) WHERE doi IS NOT NULL;
CREATE INDEX source_record_active_idx ON source_record (source) WHERE NOT deleted;

CREATE SEQUENCE work_id_seq;

CREATE TABLE work (
    id                bigint PRIMARY KEY,
    status            text NOT NULL DEFAULT 'active'
                      CHECK (status IN ('active', 'merged', 'withdrawn')),
    merged_into       bigint REFERENCES work (id),
    doi               text,
    title             text,
    publication_year  integer,
    work_type         text,
    language          text,
    oa_status         text,
    departments       text[] NOT NULL DEFAULT '{}',
    sources           text[] NOT NULL DEFAULT '{}',
    versions          text[] NOT NULL DEFAULT '{}',
    summary_hash      text,
    created_run       bigint NOT NULL REFERENCES harvest_run (id),
    updated_run       bigint NOT NULL REFERENCES harvest_run (id)
);
CREATE INDEX work_doi_idx ON work (doi) WHERE doi IS NOT NULL;

CREATE TABLE work_member (
    source        text NOT NULL,
    source_id     text NOT NULL,
    work_id       bigint NOT NULL REFERENCES work (id),
    match_rule    text NOT NULL
                  CHECK (match_rule IN ('anchor', 'doi', 'relation', 'fuzzy', 'decision')),
    score         real,
    version_role  text NOT NULL,
    PRIMARY KEY (source, source_id),
    FOREIGN KEY (source, source_id) REFERENCES source_record (source, source_id)
);
CREATE INDEX work_member_work_idx ON work_member (work_id);

CREATE TABLE match_review (
    left_rid    text NOT NULL,
    right_rid   text NOT NULL,
    score       real NOT NULL,
    detail      jsonb NOT NULL DEFAULT '{}',
    status      text NOT NULL DEFAULT 'open'
                CHECK (status IN ('open', 'accepted', 'rejected', 'resolved')),
    first_run   bigint NOT NULL REFERENCES harvest_run (id),
    last_run    bigint NOT NULL REFERENCES harvest_run (id),
    decided_at  timestamptz,
    decided_by  text,
    PRIMARY KEY (left_rid, right_rid),
    CHECK (left_rid < right_rid)
);

CREATE TABLE watermark (
    name        text PRIMARY KEY,
    value       text NOT NULL,
    run_id      bigint NOT NULL REFERENCES harvest_run (id),
    updated_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE snapshot_file (
    path            text NOT NULL,
    run_id          bigint NOT NULL REFERENCES harvest_run (id),
    source          text NOT NULL,
    updated_date    text,
    content_length  bigint,
    record_count    bigint,
    lines_scanned   bigint NOT NULL,
    candidates      bigint NOT NULL,
    PRIMARY KEY (path, run_id)
);

CREATE TABLE doi_lookup (
    doi         text PRIMARY KEY,
    found       boolean NOT NULL,
    checked_at  timestamptz NOT NULL DEFAULT now(),
    run_id      bigint NOT NULL REFERENCES harvest_run (id)
);

import gzip
import json

import httpx

from roh import openalex
from roh.corpus import AFFILIATIONS, openalex_work
from roh.scan import connect


def test_project_work_selects_by_ror_and_reads_departments(matcher):
    work = openalex_work(
        "W9000000001",
        "A title",
        2024,
        (1, 2, 3),
        AFFILIATIONS["civil_en"],
        doi="10.5555/hit-j.2024.001",
        preprint_dois=("10.5555/hit-pre.2023.001",),
    )
    record = openalex.project_work(work, matcher)
    assert record.source_id == "W9000000001"
    assert record.match_basis == "ror"
    assert record.doi == "10.5555/hit-j.2024.001"
    assert record.related_dois == ["10.5555/hit-pre.2023.001"]
    assert record.departments == ["Civil Engineering"]
    # the third author is a co-author from another institution; still a listed author
    assert record.surnames == ["author 1", "author 2", "author 3"]
    assert record.version == "publishedVersion"
    assert "abstract_inverted_index" not in record.raw and record.raw["abstract"]
    assert "referenced_works" not in record.raw


def test_project_work_by_printed_name_only(matcher):
    work = openalex_work(
        "W9000000010",
        "Моделирование",
        2023,
        (17, 18),
        AFFILIATIONS["civil_ru"],
        ror=False,
        language="ru",
    )
    record = openalex.project_work(work, matcher)
    assert record.match_basis == "affiliation_name"
    assert record.language == "ru"
    assert record.departments == ["Civil Engineering"]


def test_project_work_by_institution_id_only(matcher):
    work = openalex_work("W9000000020", "T", 2020, (1,), "Somewhere else")
    work["authorships"][0]["institutions"][0]["ror"] = None
    assert openalex.project_work(work, matcher).match_basis == "institution_id"


def test_project_work_rejects_mentions_outside_authorships(matcher):
    work = openalex_work(
        "W9000000021",
        "Harrowfield Institute of Technology history",
        2020,
        (1,),
        "Elsewhere",
        ror=False,
    )
    assert openalex.project_work(work, matcher) is None


def test_abstract_text_rebuilds_word_order():
    assert openalex.abstract_text({"world": [1], "hello": [0, 2]}) == "hello world hello"
    assert openalex.abstract_text(None) is None


def _manifest(files):
    return openalex.Manifest("2026-09-14", tuple(files))


def test_select_files_by_watermark_and_scan_history():
    files = [
        openalex.SnapshotFile("p/updated_date=2026-06-14/part_0000.gz", "2026-06-14", 10),
        openalex.SnapshotFile("p/updated_date=2026-06-15/part_0000.gz", "2026-06-15", 20),
        openalex.SnapshotFile("p/updated_date=2026-06-15/part_0001.gz", "2026-06-15", 30),
        openalex.SnapshotFile("p/updated_date=2026-07-22/part_0000.gz", "2026-07-22", 40),
    ]
    manifest = _manifest(files)
    assert openalex.select_files(manifest, None) == files
    chosen = openalex.select_files(manifest, "2026-06-15")
    assert [f.updated_date for f in chosen] == ["2026-06-15", "2026-06-15", "2026-07-22"]
    # a file already scanned at the same size is skipped; one that grew is read again
    seen = {(files[1].path, 20), (files[2].path, 29)}
    chosen = openalex.select_files(manifest, "2026-06-15", already_scanned=seen)
    assert [f.path for f in chosen] == [files[2].path, files[3].path]
    assert openalex.select_files(manifest, "2026-06-15", full=True, already_scanned=seen) == files


def test_read_manifest_local_copy(corpus_paths):
    manifest = openalex.read_manifest(str(corpus_paths["openalex_2"]))
    assert manifest.date == "2026-09-14"
    assert all(f.path.startswith(str(corpus_paths["openalex_2"])) for f in manifest.files)
    assert sum(f.record_count for f in manifest.files) == manifest.record_count
    dates = {f.updated_date for f in manifest.files}
    assert {"2026-07-22", "2026-09-14"} <= dates


def test_read_manifest_lists_a_folder_without_one(tmp_path):
    partition = tmp_path / "updated_date=2026-01-02"
    partition.mkdir()
    with gzip.open(partition / "part_0000.gz", "wt") as handle:
        handle.write("{}\n")
    manifest = openalex.read_manifest(str(tmp_path))
    assert manifest.date is None
    assert [f.updated_date for f in manifest.files] == ["2026-01-02"]


def test_read_manifest_from_the_bucket_over_https():
    payload = {
        "date": "2026-10-14",
        "record_count": 2,
        "content_length": 30,
        "files": [
            {
                "url": "s3://openalex/data/jsonl/works/updated_date=2026-10-14/part_0000.gz",
                "meta": {"content_length": 30, "record_count": 2},
            }
        ],
    }
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, json=payload)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    manifest = openalex.read_manifest("s3://openalex/data/jsonl/works", client=client)
    assert seen == ["https://openalex.s3.amazonaws.com/data/jsonl/works/manifest.json"]
    assert manifest.files[0].path.startswith("s3://openalex/data/jsonl/works/updated_date=")
    assert manifest.signature() == "2026-10-14:1:30:2"


def test_deleted_and_merged_ids(tmp_path):
    con = connect()
    assert openalex.deleted_work_ids(con, str(tmp_path), ["W1"]) is None  # no log at all
    with gzip.open(tmp_path / "deleted_ids.csv.gz", "wt") as handle:
        handle.write("work_id,deleted_date\nhttps://openalex.org/W1,2026-08-02\nW3,2026-08-03\n")
    assert openalex.deleted_work_ids(con, str(tmp_path), ["W1", "W2", "W3"]) == ["W1", "W3"]
    assert openalex.deleted_work_ids(con, str(tmp_path), []) == []
    merged = tmp_path / "merged"
    merged.mkdir()
    with gzip.open(merged / "2026-01-01.csv.gz", "wt") as handle:
        handle.write("merge_date,id,merge_into_id\n2026-01-01,W2,W5\n")
    assert openalex.merged_work_ids(con, str(merged / "*.csv.gz"), ["W1", "W2"]) == ["W2"]


def test_iter_records_skips_broken_lines(matcher):
    good = json.dumps(openalex_work("W9000000001", "T", 2024, (1,), AFFILIATIONS["civil_en"]))
    other = json.dumps(openalex_work("W9000000002", "T", 2024, (1,), "Elsewhere", ror=False))
    records = list(openalex.iter_records(["{not json", good, other], matcher))
    assert [r.source_id for r in records] == ["W9000000001"]

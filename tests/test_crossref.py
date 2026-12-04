import io
import json
import tarfile
from pathlib import Path

from roh import crossref
from roh.corpus import AFFILIATIONS, crossref_record, write_crossref_documents
from roh.scan import LineFilter, candidate_lines, connect, load_values, scan


def test_project_by_ror_in_affiliation_identifiers(matcher):
    record = crossref_record(
        "10.5555/X.1", "T", 2025, (1, 2), affiliation="Department of Civil Engineering", ror=True
    )
    projected = crossref.project_crossref(record, matcher)
    assert projected.match_basis == "ror"
    assert projected.source_id == projected.doi == "10.5555/x.1"
    assert projected.departments == ["Civil Engineering"]
    assert projected.surnames == ["author 1", "author 2"]
    assert projected.oa_status is None


def test_project_by_name_or_known_doi(matcher):
    by_name = crossref_record("10.5555/x.2", "T", 2023, (1,), affiliation=AFFILIATIONS["civil_ru"])
    assert crossref.project_crossref(by_name, matcher).match_basis == "affiliation_name"
    bare = crossref_record("10.5555/X.3", "T", 2023, (1,))
    assert crossref.project_crossref(bare, matcher) is None
    assert crossref.project_crossref(bare, matcher, {"10.5555/x.3"}).match_basis == "doi"


def test_preprint_relations_types_titles_and_years(matcher):
    record = crossref_record(
        "10.5555/pre.1",
        "Graph <i>neural</i> surrogates &amp; more",
        2023,
        (6,),
        affiliation=AFFILIATIONS["computing_en"],
        kind="posted-content",
        relations={
            "is-preprint-of": [{"id-type": "doi", "id": "10.5555/J.1"}],
            "references": [{"id-type": "doi", "id": "10.5555/other"}],
        },
    )
    projected = crossref.project_crossref(record, matcher)
    assert projected.work_type == "preprint"
    assert projected.version == "submittedVersion"
    assert projected.related_dois == ["10.5555/j.1"]
    assert projected.title == "Graph neural surrogates & more"
    assert projected.publication_year == 2023
    assert projected.venue == "TestRxiv"
    proceedings = crossref_record(
        "10.5555/c.1",
        "T",
        2022,
        (1,),
        affiliation=AFFILIATIONS["civil_en"],
        kind="proceedings-article",
    )
    assert crossref.project_crossref(proceedings, matcher).work_type == "conference-paper"
    assert (
        "reference"
        not in crossref.project_crossref(
            crossref_record("10.5555/r.1", "T", 2022, (1,), references=["10.5555/a"]),
            matcher,
            {"10.5555/r.1"},
        ).raw
    )


def test_list_dump_files_and_identity(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "0000.jsonl.gz").write_bytes(b"")
    (tmp_path / "1.json.gz").write_bytes(b"")
    (tmp_path / "notes.txt").write_text("x")
    files = crossref.list_dump_files(tmp_path)
    assert [Path(p).name for p in files.line_files] == ["0000.jsonl.gz"]
    assert [Path(p).name for p in files.document_files] == ["1.json.gz"]
    assert crossref.dump_identity(tmp_path).startswith(f"{tmp_path.name}:2:")


def _tar_of(folder: Path, target: Path) -> Path:
    with tarfile.open(target, "w") as archive:
        for path in sorted(folder.rglob("*.gz")):
            archive.add(path, arcname=f"April 2026 Public Data File/{path.name}")
        info = tarfile.TarInfo("April 2026 Public Data File/README.txt")
        info.size = 5
        archive.addfile(info, io.BytesIO(b"hello"))
    return target


def test_tar_stream_and_duckdb_scan_agree(corpus_paths, matcher, tmp_path):
    known = {"10.5555/hit-j.2024.002", "10.5555/hit-j.2023.017", "10.5555/hit-j.2024.001"}
    folder = corpus_paths["crossref"]

    con = connect()
    load_values(con, "known_dois", sorted(known))
    files = crossref.list_dump_files(folder)
    line_filter = LineFilter(
        tuple(matcher.literal_needles()), matcher.name_needle_pattern(), doi_field=True
    )
    result = scan(con, files.line_files, files.document_files, line_filter)
    from_duckdb = sorted(r.doi for r in crossref.iter_records(candidate_lines(con), matcher, known))

    stream = crossref.TarStream(_tar_of(folder, tmp_path / "release.tar"), matcher, known)
    from_tar = sorted(r.doi for r in crossref.iter_records(stream.lines(), matcher, known))
    assert from_tar == from_duckdb
    assert (stream.result.lines, stream.result.candidates) == (result.lines, result.candidates)
    # funder DOIs precede the record's own DOI in these lines, and they are still found
    assert {"10.5555/hit-j.2024.002", "10.5555/hit-j.2023.017"} <= set(from_tar)
    # a background paper that cites a known DOI is not a candidate: only own DOIs count
    assert result.candidates == len(from_duckdb)


def test_legacy_documents_read_from_the_tar_too(matcher, tmp_path):
    records = [
        crossref_record("10.5555/l.1", "T", 2020, (1,), affiliation=AFFILIATIONS["civil_en"]),
        crossref_record("10.5555/l.2", "T", 2020, (1,)),
    ]
    folder = write_crossref_documents(records, tmp_path / "legacy")
    stream = crossref.TarStream(_tar_of(folder, tmp_path / "legacy.tar"), matcher, set())
    lines = list(stream.lines())
    assert [json.loads(line)["DOI"] for line in lines] == ["10.5555/l.1"]
    assert stream.result.lines == 2

import gzip
import json
from pathlib import Path

from roh.scan import LineFilter, candidate_lines, connect, load_values, scan


def _write_lines(path: Path, records, ascii_only=False) -> str:
    with gzip.open(path, "wt", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=ascii_only) + "\n")
    return str(path)


def _filter(matcher, doi_field=False) -> LineFilter:
    return LineFilter(
        literals=tuple(matcher.literal_needles()),
        pattern=matcher.name_needle_pattern(),
        doi_field=doi_field,
    )


def test_scan_keeps_lines_with_identifiers_or_names(tmp_path, matcher):
    tabbed = 'A "quoted", comma,\ttab title'
    first = _write_lines(
        tmp_path / "a.gz",
        [
            {"id": "W1", "institutions": [{"ror": "https://ror.org/0harrow00"}], "title": tabbed},
            {"id": "W2", "institutions": [{"ror": "https://ror.org/0northm00"}]},
            {"id": "W3", "raw": "School of Computing, Harrowfield Inst. of Technology"},
        ],
    )
    second = _write_lines(
        tmp_path / "b.gz",
        [{"id": "W4", "raw": "ハロウフィールド工科大学"}, {"id": "W5", "raw": "elsewhere"}],
        ascii_only=True,
    )
    con = connect(threads=2)
    result = scan(con, [first, second], (), _filter(matcher))
    assert [(Path(f.path).name, f.lines, f.candidates) for f in result.files] == [
        ("a.gz", 3, 2),
        ("b.gz", 2, 1),
    ]
    assert result.lines == 5 and result.candidates == 3
    kept = sorted(json.loads(line)["id"] for line in candidate_lines(con, batch=1))
    assert kept == ["W1", "W3", "W4"]
    # the line survives the trip intact: quotes, commas and tabs are not CSV syntax here
    assert any(tabbed in json.loads(line).get("title", "") for line in candidate_lines(con))


def test_scan_matches_the_records_own_doi(tmp_path, matcher):
    """In Crossref's key order the funder list, with funder registry DOIs, comes before the
    record's own "DOI", and cited DOIs come after it. Only the record's own DOI counts."""
    path = _write_lines(
        tmp_path / "0000.jsonl.gz",
        [
            {"funder": [{"DOI": "10.13039/599999999"}], "DOI": "10.5555/HIT-J.1", "type": "x"},
            {"DOI": "10.5555/cr.2", "reference": [{"key": "r", "DOI": "10.5555/hit-j.1"}]},
            {"funder": [{"DOI": "10.5555/hit-j.1"}], "DOI": "10.5555/cr.3"},
        ],
    )
    con = connect()
    load_values(con, "known_dois", ["10.5555/hit-j.1", "10.5555/hit-j.1"])
    result = scan(con, [path], (), _filter(matcher, doi_field=True))
    assert (result.lines, result.candidates) == (3, 1)
    assert [json.loads(line)["DOI"] for line in candidate_lines(con)] == ["10.5555/HIT-J.1"]


def test_a_malformed_line_does_not_stop_the_scan(tmp_path, matcher):
    path = tmp_path / "0001.jsonl.gz"
    with gzip.open(path, "wt", encoding="utf-8") as handle:
        handle.write('{"DOI": "10.5555/hit-j.1", "title": ["cut short\n')
        handle.write(json.dumps({"DOI": "10.5555/hit-j.2"}) + "\n")
    con = connect()
    load_values(con, "known_dois", ["10.5555/hit-j.1", "10.5555/hit-j.2"])
    result = scan(con, [str(path)], (), _filter(matcher, doi_field=True))
    assert (result.lines, result.candidates) == (2, 1)


def test_scan_reads_document_files(tmp_path, matcher):
    path = tmp_path / "0.json.gz"
    items = [
        {
            "DOI": "10.5555/a",
            "author": [{"affiliation": [{"name": "Harrowfield Institute of Technology"}]}],
        },
        {"DOI": "10.5555/b", "author": []},
    ]
    with gzip.open(path, "wt", encoding="utf-8") as handle:
        json.dump({"items": items}, handle)
    con = connect()
    load_values(con, "known_dois", ["10.5555/b"])
    result = scan(con, [], [str(path)], _filter(matcher, doi_field=True))
    assert (result.lines, result.candidates) == (2, 2)
    assert sorted(json.loads(line)["DOI"] for line in candidate_lines(con)) == [
        "10.5555/a",
        "10.5555/b",
    ]


def test_scan_of_nothing_is_empty(matcher):
    con = connect()
    result = scan(con, [], [], _filter(matcher))
    assert result.files == [] and list(candidate_lines(con)) == []


def test_candidates_stream_while_the_connection_is_used(tmp_path, matcher):
    path = _write_lines(
        tmp_path / "a.gz",
        [{"id": f"W{i}", "ror": "https://ror.org/0harrow00"} for i in range(5)],
    )
    con = connect()
    scan(con, [path], (), _filter(matcher))
    seen = []
    for line in candidate_lines(con, batch=2):
        seen.append(json.loads(line)["id"])
        con.execute("SELECT 1").fetchall()  # other work on the same connection
    assert sorted(seen) == [f"W{i}" for i in range(5)]

import json
import re

import duckdb

from roh.config import Department, Institution
from roh.records import InstitutionMatcher, SourceRecord


def test_identifier_matching_ignores_url_form_and_case(matcher):
    assert matcher.is_our_ror("https://ror.org/0harrow00")
    assert matcher.is_our_ror("0HARROW00")
    assert not matcher.is_our_ror("https://ror.org/0northm00")
    assert matcher.is_our_openalex_id("https://openalex.org/I9000000001")
    assert not matcher.is_our_openalex_id(None)


def test_printed_names_tolerate_punctuation_and_spacing(matcher):
    assert matcher.names_affiliation("Dept. X, Harrowfield  Institute of Technology, UK")
    assert matcher.names_affiliation("HARROWFIELD INST. OF TECHNOLOGY")
    assert matcher.names_affiliation("ハロウフィールド工科大学 土木工学科")
    assert matcher.names_affiliation("Кафедра, Харроуфилдский технологический институт")
    assert not matcher.names_affiliation("Northmere University")
    assert not matcher.names_affiliation("Harrowfield Road Primary School")


def test_departments_are_found_in_any_language(matcher):
    assert matcher.departments_in(["ハロウフィールド工科大学 土木工学科"]) == ["Civil Engineering"]
    assert matcher.departments_in(["Fachbereich Chemie, Technische Hochschule Harrowfield"]) == [
        "Chemistry"
    ]
    assert matcher.departments_in(["DÉPARTEMENT DE PHYSIQUE, Institut"]) == ["Physics"]
    assert matcher.departments_in(["哈罗菲尔德理工学院 经济学系"]) == ["Economics"]
    assert matcher.departments_in(["School of Computing; Department of Chemistry"]) == [
        "Computing",
        "Chemistry",
    ]
    assert matcher.departments_for_sets(["dept:life", "col_1", "dept:life"]) == ["Life Sciences"]


def test_name_needle_matches_raw_and_ascii_escaped_json(matcher):
    pattern = matcher.name_needle_pattern()
    raw = json.dumps({"a": "ハロウフィールド工科大学 情報工学科"}, ensure_ascii=False)
    escaped = json.dumps({"a": "ハロウフィールド工科大学 情報工学科"}, ensure_ascii=True)
    accented = json.dumps({"a": "Instituto Tecnológico de Harrowfield"}, ensure_ascii=True)
    assert "\\u30cf" in escaped
    con = duckdb.connect()
    for line in (raw, escaped, accented):
        assert con.execute("SELECT regexp_matches(?, ?)", [line, pattern]).fetchone()[0]
        assert re.search(pattern.removeprefix("(?i)"), line, re.IGNORECASE)
    assert not con.execute(
        "SELECT regexp_matches(?, ?)", ['{"a": "Northmere"}', pattern]
    ).fetchone()[0]


def test_literal_needles_are_bare_identifiers(matcher):
    assert matcher.literal_needles() == ["0harrow00", "I9000000001"]


def test_matcher_without_names():
    matcher = InstitutionMatcher(Institution("X", ror_ids=("https://ror.org/0abcdef00",)), [])
    assert matcher.name_needle_pattern() is None
    assert not matcher.names_affiliation("anything")
    assert matcher.departments_in(["anything"]) == []
    assert InstitutionMatcher(
        Institution("X", affiliation_names=("X Univ",)), [Department("D", ("Dept D",), ("s",))]
    ).departments_for_sets(["s"]) == ["D"]


def test_fingerprint_ignores_volatile_fields():
    base = SourceRecord("openalex", "W1", title="T", doi="10.5555/x", raw={"cited_by_count": 1})
    reindexed = SourceRecord(
        "openalex",
        "W1",
        title="T",
        doi="10.5555/x",
        raw={"cited_by_count": 9},
        source_updated="2026-09-14",
    )
    retitled = SourceRecord("openalex", "W1", title="T2", doi="10.5555/x")
    assert base.fingerprint() == reindexed.fingerprint()
    assert base.fingerprint() != retitled.fingerprint()
    assert base.rid == "openalex:W1"

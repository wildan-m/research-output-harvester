import json

from roh.report import render_markdown, write_report_files

REPORT = {
    "run": {
        "id": 7,
        "started_at": "2026-11-20T09:00:00+00:00",
        "finished_at": "2026-11-20T09:05:00+00:00",
        "stages": ["openalex", "repository", "crossref", "link"],
    },
    "stages": {
        "openalex": {
            "files": 160,
            "lines_scanned": 315805,
            "candidates": 40,
            "selected": 38,
            "new": 3,
            "changed": 1,
            "unchanged": 34,
            "deleted": 2,
            "watermark": "2026-10-14",
            "seconds": 61.5,
            "warnings": ["the manifest changed"],
        },
        "repository": {"skipped": "no repository endpoint configured"},
        "crossref": {
            "dump": "unchanged since its last scan, not read again",
            "new": 1,
            "changed": 0,
            "unchanged": 0,
            "api": {"asked": 2, "found": 1, "not_found": 1},
            "warnings": [],
        },
        "link": {
            "doi_edges": 5,
            "relation_edges": 1,
            "fuzzy_edges": 2,
            "decision_edges": 0,
            "candidate_pairs": 12,
            "review_pairs": 1,
            "created": 1,
            "updated": 2,
            "merged": 0,
            "withdrawn": 1,
        },
    },
    "register": {
        "sources": {
            "openalex": {
                "active": 38,
                "deleted": 2,
                "with_doi": 30,
                "missing_title": 0,
                "missing_year": 1,
            }
        },
        "match_basis": {"openalex:ror": 30, "openalex:affiliation_name": 8},
        "works": {
            "active": 35,
            "merged_away": 0,
            "withdrawn": 1,
            "multi_record": 3,
            "with_several_versions": 2,
        },
        "source_mix": {"openalex": 32, "crossref+openalex": 3},
        "member_rules": {"anchor": 32, "doi": 6},
        "languages": {"en": 30, "ja": 5},
        "open_access": {"closed": 20, "gold": 15},
        "departments": {"Civil Engineering": 20},
        "without_department": 15,
        "review_open": 1,
    },
    "warnings": ["the manifest changed"],
}


def test_markdown_report_sections():
    text = render_markdown(REPORT)
    assert text.startswith("# Harvest run 7")
    assert "| openalex | 160 | 315,805 | 40 | 38 | 61.5 s |" in text
    assert "| repository | skipped: no repository endpoint configured |" in text
    assert "Crossref data file: unchanged since its last scan, not read again." in text
    assert "Crossref REST lookups: 2 asked, 1 found, 1 not held by Crossref." in text
    assert "| openalex | 38 | 2 | 78.9% | 0 | 1 |" in text
    assert "| (none recognised) | 15 |" in text
    assert "## Warnings" in text and "- the manifest changed" in text


def test_report_files(tmp_path):
    json_path, md_path = write_report_files(REPORT, "# x", tmp_path / "reports")
    assert json_path.name == "run-0007.json" and md_path.name == "run-0007.md"
    assert json.loads(json_path.read_text())["run"]["id"] == 7

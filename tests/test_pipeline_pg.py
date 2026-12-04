"""The whole pipeline against PostgreSQL, over both releases of the synthetic corpus."""

import json
import socket
import threading
from pathlib import Path

import httpx
import pytest

from roh.cli import main
from roh.config import load_settings
from roh.corpus import build_corpus, write_corpus
from roh.pipeline import Pipeline
from roh.standins import CrossrefAPI, OAIRepository, local_server
from roh.store import Store

pytestmark = pytest.mark.postgres

REPO = "repository:oai:repository.harrowfield.test:"
CONFIG = Path(__file__).resolve().parent.parent / "config" / "harrowfield.yaml"


def _pipeline(store, corpus, corpus_paths, number, tmp_path, oai=None):
    settings = load_settings(corpus_paths[f"config_{number}"]).with_overrides(work_dir=tmp_path)
    repository = oai or OAIRepository(corpus.releases[number].repository, page_size=3)
    return Pipeline(
        settings,
        store,
        oai_http=httpx.Client(transport=httpx.MockTransport(repository)),
        crossref_http=httpx.Client(transport=httpx.MockTransport(CrossrefAPI(corpus.crossref_api))),
        sleep=lambda seconds: None,
    )


def _works(store):
    rows = store.conn.execute(
        """SELECT w.id, w.status, array_agg(m.source || ':' || m.source_id ORDER BY 1)
           FROM work w LEFT JOIN work_member m ON m.work_id = w.id GROUP BY w.id"""
    ).fetchall()
    return {
        work_id: (status, frozenset(r for r in members if r)) for work_id, status, members in rows
    }


def _work_of(works, rid):
    return next(work_id for work_id, (_s, members) in works.items() if rid in members)


@pytest.fixture
def store(database_url):
    with Store(database_url) as store:
        store.migrate()
        yield store


def test_two_releases_end_to_end(store, corpus, corpus_paths, tmp_path):
    release = corpus.releases[1]
    lines = sum(len(works) for works in release.partitions.values())

    run1, report, markdown = _pipeline(store, corpus, corpus_paths, 1, tmp_path).run()
    stages = report["stages"]
    assert stages["openalex"]["lines_scanned"] == lines
    # 17 works by the institution and one that only names it in its title
    assert (stages["openalex"]["candidates"], stages["openalex"]["selected"]) == (18, 17)
    assert stages["openalex"]["watermark"] == "2026-06-15"
    assert (stages["repository"]["harvested"], stages["repository"]["new"]) == (9, 9)
    # by name, ROR or known DOI; the background paper that cites one of ours is not picked up
    assert (stages["crossref"]["candidates"], stages["crossref"]["selected"]) == (16, 16)
    assert stages["crossref"]["api"] == {"asked": 2, "found": 1, "not_found": 1}
    assert report["register"]["works"]["active"] == 18
    assert report["register"]["review_open"] == 2
    assert (tmp_path / "reports" / f"run-{run1:04d}.md").read_text().startswith("# Harvest run")
    assert "Харроуфилдский" not in markdown  # the report summarises; it does not dump records

    works = _works(store)
    p1 = _work_of(works, "openalex:W9000000001")
    assert works[p1][1] == {
        "openalex:W9000000001",
        "crossref:10.5555/hit-j.2024.001",
        f"{REPO}1001",
        f"{REPO}1021",
    }
    assert works[_work_of(works, "openalex:W9000000002")][1] == {
        "openalex:W9000000002",
        "crossref:10.5555/hit-j.2024.002",
        f"{REPO}1002",
    }
    assert "crossref:10.5555/hit-pre.2023.003" in works[_work_of(works, "openalex:W9000000003")][1]
    assert works[_work_of(works, "openalex:W9000000005")][1] == {
        "openalex:W9000000004",
        "openalex:W9000000005",
        "crossref:10.5555/hit-pre.2024.004",
        "crossref:10.5555/hit-j.2025.004",
    }
    assert "crossref:10.5555/hit-pre.2024.006" in works[_work_of(works, "openalex:W9000000006")][1]
    for wid, repo in (("W9000000011", 1009), ("W9000000012", 1010), ("W9000000018", 1017)):
        assert f"{REPO}{repo}" in works[_work_of(works, f"openalex:{wid}")][1]
    # the poster and the paper stay apart, as do the conference and journal versions
    assert _work_of(works, f"{REPO}1006") != _work_of(works, "openalex:W9000000007")
    assert _work_of(works, "openalex:W9000000008") != _work_of(works, "openalex:W9000000009")
    row = store.conn.execute(
        "SELECT departments, versions, language FROM work WHERE id = %s",
        (_work_of(works, "openalex:W9000000002"),),
    ).fetchone()
    assert row == (["Civil Engineering"], ["published", "accepted_manuscript"], "ja")

    run2, report, _ = _pipeline(store, corpus, corpus_paths, 2, tmp_path).run()
    stages = report["stages"]
    oa = stages["openalex"]
    # P14 is new, P1 changed (open access), P2 was only re-indexed, the 06-15 partition is
    # read again; P11 was deleted upstream
    assert (oa["new"], oa["changed"], oa["unchanged"], oa["deleted"]) == (1, 1, 3, 1)
    assert oa["watermark"] == "2026-09-14"
    repo = stages["repository"]
    assert (repo["new"], repo["changed"], repo["unchanged"], repo["deleted"]) == (1, 1, 1, 1)
    assert stages["crossref"]["dump"].startswith("unchanged")
    assert stages["crossref"]["api"] == {"asked": 1, "found": 1, "not_found": 0}
    link = stages["link"]
    assert (link["created"], link["updated"], link["withdrawn"], link["merged"]) == (1, 1, 1, 0)

    after = _works(store)
    assert _work_of(after, "openalex:W9000000001") == p1  # ids are stable across runs
    assert after[p1][1] == {
        "openalex:W9000000001",
        "crossref:10.5555/hit-j.2024.001",
        f"{REPO}1001",
    }
    withdrawn = _work_of(works, "openalex:W9000000013")
    assert after[withdrawn] == ("withdrawn", frozenset())
    assert after[_work_of(after, "openalex:W9000000015")][1] == {
        "openalex:W9000000015",
        "crossref:10.5555/hit-j.2026.015",
        f"{REPO}1014",
    }
    assert store.conn.execute("SELECT oa_status FROM work WHERE id = %s", (p1,)).fetchone() == (
        "green",
    )
    statuses = store.conn.execute("SELECT status FROM harvest_run ORDER BY id").fetchall()
    assert statuses == [("succeeded",), ("succeeded",)] and run2 == run1 + 1


def test_review_decisions_change_the_register(store, corpus, corpus_paths, tmp_path):
    _pipeline(store, corpus, corpus_paths, 1, tmp_path).run()
    queue = store.review_queue()
    assert len(queue) == 2
    poster = next(p for p in queue if p["right"] == f"{REPO}1006")
    held = next(p for p in queue if p["right"] == f"{REPO}1007")
    assert held["detail"]["held"] == "doi"
    before = _works(store)
    poster_work = _work_of(before, f"{REPO}1006")

    store.decide(poster["left"], poster["right"], "accepted", "a reviewer")
    store.decide(held["left"], held["right"], "rejected", "a reviewer")
    _id, report, _ = _pipeline(store, corpus, corpus_paths, 1, tmp_path).run(["link"])
    assert report["stages"]["link"]["decision_edges"] == 1
    assert report["register"]["review_open"] == 0
    after = _works(store)
    assert _work_of(after, f"{REPO}1006") == _work_of(after, "openalex:W9000000007")
    status, merged_into = store.conn.execute(
        "SELECT status, merged_into FROM work WHERE id = %s", (poster_work,)
    ).fetchone()
    assert (status, merged_into) == ("merged", _work_of(after, "openalex:W9000000007"))


def test_full_run_rereads_and_finds_nothing_changed(store, corpus, corpus_paths, tmp_path):
    _pipeline(store, corpus, corpus_paths, 1, tmp_path).run()
    _id, report, _ = _pipeline(store, corpus, corpus_paths, 1, tmp_path).run(full=True)
    stages = report["stages"]
    assert (stages["openalex"]["new"], stages["openalex"]["changed"]) == (0, 0)
    assert stages["openalex"]["unchanged"] == 17
    assert (stages["crossref"]["new"], stages["crossref"]["unchanged"]) == (0, 16)
    assert stages["repository"]["unchanged"] == 9
    assert stages["link"]["created"] == 0 and stages["link"]["updated"] == 0


def test_failed_run_is_recorded_and_moves_no_watermark(store, corpus, corpus_paths, tmp_path):
    def broken(request):
        return httpx.Response(500)

    pipeline = _pipeline(store, corpus, corpus_paths, 1, tmp_path, oai=broken)
    with pytest.raises(Exception, match="HTTP 500"):
        pipeline.run(["openalex", "repository"])
    status, error = store.conn.execute("SELECT status, error FROM harvest_run").fetchone()
    assert status == "failed" and "RepositoryUnavailable" in error
    # the OpenAlex stage had finished, so its records and watermark stand
    assert store.watermark("openalex.updated_date") == "2026-06-15"
    assert store.watermark("repository.datestamp") is None
    assert store.scanned_files("openalex") == set()  # the run did not succeed


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def test_command_line_over_real_http(database_url, tmp_path, capsys):
    """The documented run path: make the corpus, serve the stand-ins, run the CLI."""
    port = _free_port()
    corpus = build_corpus(background_per_partition=40, crossref_background=100)
    paths = write_corpus(corpus, tmp_path / "corpus", CONFIG, port=port)
    server = local_server(tmp_path / "corpus", port)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = ["--config", str(paths["config_1"]), "--database-url", database_url]
        assert main([*base, "run"]) == 0
        assert "run 1 succeeded: 18 works in the register, 2 pairs open" in capsys.readouterr().out
        base2 = ["--config", str(paths["config_2"]), "--database-url", database_url]
        assert main([*base2, "oai"]) == 0
        assert main([*base2, "openalex"]) == 0
        assert main([*base2, "crossref"]) == 0
        assert main([*base2, "link"]) == 0
        capsys.readouterr()
        assert main([*base2, "report", "--format", "json"]) == 0
        report = json.loads(capsys.readouterr().out)
        assert report["run"]["stages"] == ["link"]
        assert report["register"]["works"]["active"] == 18
        assert main([*base2, "review"]) == 0
        out = capsys.readouterr().out
        assert "Thermal behaviour of timber facades in cold regions" in out
        assert main([*base2, "decide", "openalex:W9000000007", f"{REPO}1006", "reject"]) == 0
        assert main([*base2, "migrate"]) == 0
        assert "schema is up to date" in capsys.readouterr().out
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

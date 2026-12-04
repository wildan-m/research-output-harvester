import pytest

from roh.records import SourceRecord
from roh.store import Store

pytestmark = pytest.mark.postgres


def record(source_id, title="T", **kw):
    return SourceRecord("openalex", source_id, title=title, raw={"id": source_id}, **kw)


@pytest.fixture
def store(database_url):
    with Store(database_url) as store:
        store.migrate()
        yield store


def test_migrations_apply_once(database_url):
    with Store(database_url) as store:
        assert store.migrate() == ["0001_register.sql"]
        assert store.migrate() == []


def test_upsert_counts_new_changed_unchanged_by_content_hash(store):
    run1 = store.start_run(["openalex"])
    counts = store.upsert_records([record("W1"), record("W2"), record("W2", "T2")], run1)
    # the same record twice in one batch: the last copy wins
    assert (counts.new, counts.changed, counts.unchanged) == (2, 0, 0)
    assert store.conn.execute(
        "SELECT title FROM source_record WHERE source_id = 'W2'"
    ).fetchone() == ("T2",)

    run2 = store.start_run(["openalex"])
    reindexed = record("W1", source_updated="2026-09-14")
    reindexed.raw = {"id": "W1", "cited_by_count": 99}
    counts = store.upsert_records([reindexed, record("W2", "T3"), record("W3")], run2, batch_size=2)
    assert (counts.new, counts.changed, counts.unchanged) == (1, 1, 1)
    rows = {
        source_id: tuple(runs)
        for source_id, *runs in store.conn.execute(
            "SELECT source_id, first_seen_run, last_seen_run, last_changed_run FROM source_record"
        ).fetchall()
    }
    assert rows == {"W1": (run1, run2, run1), "W2": (run1, run2, run2), "W3": (run2, run2, run2)}


def test_deletion_and_return(store):
    run1 = store.start_run(["openalex"])
    store.upsert_records([record("W1"), record("W2")], run1)
    assert store.mark_deleted("openalex", ["W1", "W1", "W9"], run1) == 1
    assert store.mark_deleted("openalex", ["W1"], run1) == 0
    assert store.active_ids("openalex") == ["W2"]
    run2 = store.start_run(["openalex"])
    counts = store.upsert_records([record("W1")], run2)
    assert counts.changed == 1  # a deleted record that comes back counts as changed
    assert store.active_ids("openalex") == ["W1", "W2"]


def test_watermarks_and_scanned_files(store):
    run1 = store.start_run(["openalex"])
    assert store.watermark("openalex.updated_date") is None
    store.set_watermark("openalex.updated_date", "2026-06-15", run1)
    store.set_watermark("openalex.updated_date", "2026-09-14", run1)
    assert store.watermark("openalex.updated_date") == "2026-09-14"
    row = {
        "path": "p/a.gz",
        "updated_date": "2026-09-14",
        "content_length": 10,
        "record_count": 2,
        "lines": 2,
        "candidates": 1,
    }
    store.record_snapshot_files("openalex", [row], run1)
    assert store.scanned_files("openalex") == set()  # the run has not succeeded
    store.finish_run(run1, "succeeded", {"run": {"id": run1}}, "# report")
    assert store.scanned_files("openalex") == {("p/a.gz", 10)}
    assert store.stored_report()[0] == run1


def test_known_dois_and_lookup_bookkeeping(store):
    run1 = store.start_run(["crossref"])
    store.upsert_records(
        [
            record("W1", doi="10.5555/a", related_dois=["10.5555/pre.a"]),
            record("W2", doi="10.5555/b"),
            SourceRecord("crossref", "10.5555/b", doi="10.5555/b", raw={}),
        ],
        run1,
    )
    assert store.known_dois() == {"10.5555/a", "10.5555/pre.a", "10.5555/b"}
    assert store.dois_without_crossref(30, 100) == ["10.5555/a"]
    store.record_lookups([("10.5555/a", False)], run1)
    assert store.dois_without_crossref(30, 100) == []
    store.conn.execute("UPDATE doi_lookup SET checked_at = now() - interval '31 days'")
    assert store.dois_without_crossref(30, 100) == ["10.5555/a"]


def test_decide_needs_a_run_and_a_valid_decision(store):
    with pytest.raises(RuntimeError):
        store.decide("a:1", "b:2", "accepted")
    store.start_run(["link"])
    with pytest.raises(ValueError):
        store.decide("a:1", "b:2", "maybe")
    store.decide("b:2", "a:1", "rejected", "reviewer")
    assert store.review_decisions() == {("a:1", "b:2"): "rejected"}

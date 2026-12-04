from itertools import count

from roh.config import LinkageSettings
from roh.linkage import LinkRecord, UnionFind, assign_work_ids, link, summarise, version_role
from roh.normalize import title_key

SETTINGS = LinkageSettings()


def rec(rid, title, year=2024, doi=None, authors=("author 1", "author 2"), **kw):
    source = rid.split(":", 1)[0]
    return LinkRecord(
        rid=rid,
        source=source,
        doi=doi,
        title=title,
        title_key=title_key(title),
        publication_year=year,
        surnames=tuple(authors),
        **kw,
    )


def clusters_of(result):
    return sorted(sorted(c) for c in result.clusters)


def test_same_doi_joins_across_sources():
    result = link(
        [
            rec("openalex:W1", "Chloride diffusion in concrete", doi="10.5555/a"),
            rec("crossref:10.5555/a", "Chloride diffusion in concrete", doi="10.5555/a"),
            rec("repository:r1", "Something else entirely", doi="10.5555/a"),
        ],
        SETTINGS,
    )
    assert clusters_of(result) == [["crossref:10.5555/a", "openalex:W1", "repository:r1"]]
    assert result.stats["doi_edges"] == 2


def test_relation_joins_preprint_to_published():
    result = link(
        [
            rec("crossref:10.5555/j", "Graph surrogates for groundwater", doi="10.5555/j"),
            rec(
                "crossref:10.5555/p",
                "A rather different preprint title",
                doi="10.5555/p",
                work_type="preprint",
                related_dois=("10.5555/j",),
            ),
        ],
        SETTINGS,
    )
    assert len(result.clusters) == 1
    assert result.stats["relation_edges"] == 1


def test_scored_match_joins_a_repository_copy_and_a_preprint():
    result = link(
        [
            rec(
                "openalex:W5",
                "Low-cost seismic sensing with smartphone accelerometers",
                year=2025,
                doi="10.5555/j.4",
            ),
            rec(
                "openalex:W4",
                "Low-cost seismic sensing with smartphone accelerometers: a field study",
                year=2024,
                doi="10.5555/pre.4",
                work_type="preprint",
            ),
            rec(
                "repository:r9",
                "LOW COST SEISMIC SENSING WITH SMARTPHONE ACCELEROMETERS",
                year=2025,
                version="acceptedVersion",
            ),
        ],
        SETTINGS,
    )
    assert clusters_of(result) == [["openalex:W4", "openalex:W5", "repository:r9"]]
    assert result.stats["fuzzy_edges"] == 2
    scores = {(e.left, e.right): e.score for e in result.edges if e.rule == "fuzzy"}
    assert all(score >= SETTINGS.accept for score in scores.values())


def test_cjk_titles_match_through_bigrams():
    result = link(
        [
            rec("openalex:W2", "再生骨材コンクリートにおける塩化物イオンの拡散", doi="10.5555/j.2"),
            rec("repository:r2", "再生骨材ｺﾝｸﾘｰﾄにおける塩化物ｲｵﾝの拡散"),
        ],
        SETTINGS,
    )
    assert len(result.clusters) == 1


def test_similar_titles_go_to_review_not_into_one_work():
    result = link(
        [
            rec(
                "openalex:W7",
                "Thermal performance of timber facades in cold climates",
                year=2023,
                doi="10.5555/j.7",
            ),
            rec("repository:r6", "Thermal behaviour of timber facades in cold regions", year=2023),
        ],
        SETTINGS,
    )
    assert len(result.clusters) == 2
    assert [(e.left, e.right) for e in result.review] == [("openalex:W7", "repository:r6")]
    assert SETTINGS.review <= result.review[0].score < SETTINGS.accept
    assert set(result.review[0].detail) >= {"title_jw", "token_jaccard", "author_overlap", "year"}


def test_two_registered_versions_are_never_joined_by_a_score():
    title = "Corrosion monitoring of steel bridges with fibre optic sensors"
    result = link(
        [
            rec("openalex:W8", title, year=2022, doi="10.5555/conf.8"),
            rec("openalex:W9", title, year=2022, doi="10.5555/j.9"),
            rec("repository:r7", title, year=2022),
        ],
        SETTINGS,
    )
    assert clusters_of(result) == [["openalex:W8", "repository:r7"], ["openalex:W9"]]
    assert result.stats["held_doi_conflict"] == 1
    assert result.review[0].detail["held"] == "doi"


def test_decisions_are_honoured():
    records = [
        rec(
            "openalex:W7",
            "Thermal performance of timber facades in cold climates",
            year=2023,
            doi="10.5555/j.7",
        ),
        rec("repository:r6", "Thermal behaviour of timber facades in cold regions", year=2023),
        rec(
            "crossref:10.5555/j.7",
            "Thermal performance of timber facades in cold climates",
            year=2023,
            doi="10.5555/j.7",
        ),
    ]
    accepted = link(records, SETTINGS, {("openalex:W7", "repository:r6"): "accepted"})
    assert len(accepted.clusters) == 1 and accepted.review == []
    # rejecting one record pair vetoes the pair of works, so no other pair reopens it
    rejected = link(records, SETTINGS, {("crossref:10.5555/j.7", "repository:r6"): "rejected"})
    assert len(rejected.clusters) == 2 and rejected.review == []
    assert rejected.stats["rejected"] == 2


def test_short_titles_are_not_merged_without_a_person():
    result = link(
        [
            rec("openalex:W1", "Editorial", doi="10.5555/e.1", authors=()),
            rec("repository:r1", "Editorial", authors=()),
        ],
        LinkageSettings(max_block=500),
    )
    assert len(result.clusters) == 2


def test_empty_input():
    result = link([], SETTINGS)
    assert result.clusters == [] and result.review == []


def test_union_find():
    forest = UnionFind(["a", "b", "c", "d"])
    assert forest.union("b", "c") and forest.union("c", "d")
    assert not forest.union("b", "d")
    assert forest.groups() == [["a"], ["b", "c", "d"]]


def test_work_ids_are_stable_merge_split_and_withdraw():
    ids = count(100)
    previous = {"a": 1, "b": 1, "c": 2, "d": 3, "e": 4, "f": 4, "g": 4}
    clusters = [["a", "b", "c"], ["e", "f"], ["g"], ["h"]]
    assigned, retired = assign_work_ids(clusters, previous, lambda: next(ids))
    assert assigned == {1: ["a", "b", "c"], 4: ["e", "f"], 100: ["g"], 101: ["h"]}
    # 2 merged into 1; 3's only record left the register
    assert retired == {2: 1, 3: None}


def test_summary_prefers_published_doi_holders_and_openalex_oa():
    members = [
        LinkRecord(
            "repository:r1",
            "repository",
            title="Accepted copy",
            version="acceptedVersion",
            oa_status="green",
            departments=("Civil Engineering",),
            publication_year=2024,
        ),
        LinkRecord(
            "crossref:10.5555/a",
            "crossref",
            doi="10.5555/a",
            title="Published title",
            work_type="article",
            publication_year=2024,
            language="en",
        ),
        LinkRecord(
            "openalex:W1",
            "openalex",
            doi="10.5555/a",
            title="Published title (OpenAlex)",
            oa_status="closed",
            departments=("Computing",),
        ),
        LinkRecord(
            "crossref:10.5555/p",
            "crossref",
            doi="10.5555/p",
            work_type="preprint",
            title="Preprint title",
        ),
    ]
    summary = summarise(members)
    assert summary["doi"] == "10.5555/a"
    assert summary["title"] == "Published title"
    assert summary["oa_status"] == "closed"
    assert summary["departments"] == ["Computing", "Civil Engineering"]
    assert summary["sources"] == ["crossref", "openalex", "repository"]
    assert summary["versions"] == ["published", "accepted_manuscript", "preprint"]
    assert version_role("article", "submittedVersion") == "preprint"

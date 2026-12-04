from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path

import httpx
import pytest

from roh.corpus import deleted_repo_record, repo_record
from roh.oaipmh import (
    BadResumptionToken,
    OAIClient,
    OAIError,
    RepositoryUnavailable,
    format_datestamp,
    project_record,
)
from roh.standins import OAIRepository

ENDPOINT = "https://repository.harrowfield.test/oai/request"
FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _fixture_client(routes, seen):
    def handler(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        seen.append(params)
        key = params.get("resumptionToken") or params["verb"]
        name = routes[key]
        if isinstance(name, httpx.Response):
            return name
        return httpx.Response(200, content=(FIXTURES / "oai" / name).read_bytes())

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_identify_and_paged_list_records_from_fixture_files(matcher):
    seen = []
    routes = {
        "Identify": "identify.xml",
        "ListRecords": "listrecords-1.xml",
        "page-2-of-2": "listrecords-2.xml",
    }
    client = OAIClient(ENDPOINT, client=_fixture_client(routes, seen))
    identify = client.identify()
    assert identify.granularity == "YYYY-MM-DDThh:mm:ssZ"
    assert identify.deleted_record == "persistent"

    records = list(
        client.list_records(from_="2026-01-01", granularity=identify.granularity, set_spec="x")
    )
    assert seen[1] == {
        "verb": "ListRecords",
        "metadataPrefix": "oai_dc",
        "from": "2026-01-01T00:00:00Z",
        "set": "x",
    }
    assert seen[2] == {"verb": "ListRecords", "resumptionToken": "page-2-of-2"}
    assert [r.header.identifier.rsplit("/", 1)[1] for r in records] == ["2001", "2002", "1999"]
    assert records[2].header.deleted and records[2].metadata is None

    first = project_record(records[0], matcher)
    assert first.source_id == "oai:repository.harrowfield.test:123456789/2001"
    assert first.doi == "10.5555/hit-j.2024.001"
    assert first.publication_year == 2024  # the earliest dc:date, not the accession date
    assert (first.work_type, first.version) == ("article", "acceptedVersion")
    assert first.oa_status == "green"
    assert first.departments == ["Civil Engineering"]
    assert first.surnames == ["author 1", "author 2"]
    assert first.venue == "Journal of Applied Test Engineering"

    second = project_record(records[1], matcher)
    assert second.doi == "10.5555/hit-j.2022.014"  # from dc:relation
    assert second.language == "ja"
    assert second.work_type == "article"  # plain "Journal Article"
    assert second.oa_status is None  # restricted access
    assert second.departments == ["Computing"]


def test_no_records_match_is_an_empty_harvest():
    seen = []
    client = OAIClient(ENDPOINT, client=_fixture_client({"ListRecords": "norecords.xml"}, seen))
    assert list(client.list_records(from_="2026-11-20")) == []


def _records(count):
    return [
        repo_record(
            3000 + i,
            f"Title {i}",
            year=2024,
            creators=(1,),
            datestamp=f"2026-03-{i + 1:02d}",
            sets=("dept:civil",),
            types=("article",),
        )
        for i in range(count)
    ]


def test_expired_token_restarts_from_the_last_datestamp():
    repository = OAIRepository(_records(7), page_size=3, expire_token_after_pages=1)
    client = OAIClient(ENDPOINT, client=httpx.Client(transport=httpx.MockTransport(repository)))
    identifiers = [r.header.identifier for r in client.list_records(from_="2026-03-01")]
    assert client.restarts == 1
    # the first page is read again from its last datestamp; upserts make that harmless
    assert sorted(set(identifiers)) == [r.identifier for r in _records(7)]
    assert repository.requests[2] == {
        "verb": "ListRecords",
        "metadataPrefix": "oai_dc",
        "from": "2026-03-03",
    }


def test_token_restarts_are_capped():
    repository = OAIRepository(_records(7), page_size=2)
    repository.expire_token_after_pages = 0

    def always_expired(request):
        repository.expire_token_after_pages = 0
        return repository(request)

    client = OAIClient(
        ENDPOINT, client=httpx.Client(transport=httpx.MockTransport(always_expired)), max_restarts=2
    )
    with pytest.raises(BadResumptionToken):
        list(client.list_records())


def test_busy_repository_is_waited_for_with_a_capped_backoff():
    when = format_datetime(datetime.now(UTC) + timedelta(hours=2), usegmt=True)
    repository = OAIRepository(_records(2), busy_responses=2, retry_after="7")
    sleeps = []
    client = OAIClient(
        ENDPOINT,
        client=httpx.Client(transport=httpx.MockTransport(repository)),
        sleep=sleeps.append,
        max_wait=60,
    )
    assert len(list(client.list_records())) == 2
    assert sleeps == [7.0, 7.0]

    repository = OAIRepository(_records(2), busy_responses=1, retry_after=when)
    sleeps.clear()
    client = OAIClient(
        ENDPOINT,
        client=httpx.Client(transport=httpx.MockTransport(repository)),
        sleep=sleeps.append,
        max_wait=60,
    )
    client.identify()
    assert sleeps == [60]  # an HTTP-date two hours out is capped


def test_repository_that_stays_down():
    def down(request):
        return httpx.Response(503)

    sleeps = []
    client = OAIClient(
        ENDPOINT,
        client=httpx.Client(transport=httpx.MockTransport(down)),
        sleep=sleeps.append,
        max_retries=3,
    )
    with pytest.raises(RepositoryUnavailable):
        client.identify()
    assert sleeps == [1.0, 2.0, 4.0]  # no Retry-After: exponential


def test_protocol_errors_are_raised():
    repository = OAIRepository(_records(1))
    client = OAIClient(ENDPOINT, client=httpx.Client(transport=httpx.MockTransport(repository)))
    with pytest.raises(OAIError) as error:
        list(client.list_records("marcxml"))
    assert error.value.code == "cannotDisseminateFormat"


def test_until_set_and_deleted_records_through_the_stand_in():
    records = [
        *_records(4),
        deleted_repo_record(4000, "2026-03-03", ("dept:computing",)),
    ]
    repository = OAIRepository(records, page_size=2, granularity="YYYY-MM-DDThh:mm:ssZ")
    client = OAIClient(ENDPOINT, client=httpx.Client(transport=httpx.MockTransport(repository)))
    window = list(
        client.list_records(
            from_="2026-03-02", until="2026-03-03", granularity="YYYY-MM-DDThh:mm:ssZ"
        )
    )
    assert repository.requests[0]["until"] == "2026-03-03T00:00:00Z"
    # until is inclusive: records stamped at midnight on 03-03 are in, 03-04 is out
    assert [r.header.identifier[-4:] for r in window] == ["3001", "3002", "4000"]
    computing = list(client.list_records(set_spec="dept:computing"))
    assert [(r.header.identifier[-4:], r.header.deleted) for r in computing] == [("4000", True)]


@pytest.mark.parametrize(
    ("value", "granularity", "expected"),
    [
        ("2026-03-02", "YYYY-MM-DD", "2026-03-02"),
        ("2026-03-02T10:11:12Z", "YYYY-MM-DD", "2026-03-02"),
        ("2026-03-02", "YYYY-MM-DDThh:mm:ssZ", "2026-03-02T00:00:00Z"),
        ("2026-03-02T10:11:12Z", "YYYY-MM-DDThh:mm:ssZ", "2026-03-02T10:11:12Z"),
    ],
)
def test_format_datestamp(value, granularity, expected):
    assert format_datestamp(value, granularity) == expected


def test_thesis_and_poster_types(matcher):
    thesis = repo_record(
        1,
        "T",
        year=2025,
        creators=(1,),
        datestamp="2026-01-01",
        sets=(),
        types=("doctoralThesis", "publishedVersion"),
    )
    repository = OAIRepository([thesis])
    client = OAIClient(ENDPOINT, client=httpx.Client(transport=httpx.MockTransport(repository)))
    projected = project_record(next(client.list_records()), matcher)
    assert (projected.work_type, projected.version) == ("dissertation", "publishedVersion")

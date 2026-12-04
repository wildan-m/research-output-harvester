import httpx
import pytest

from roh.crossref_api import CrossrefLookup, CrossrefUnavailable
from roh.http import retry_after_seconds
from roh.standins import CrossrefAPI


class FakeClock:
    def __init__(self):
        self.now = 100.0
        self.sleeps = []

    def sleep(self, seconds):
        self.sleeps.append(round(seconds, 3))
        self.now += seconds

    def __call__(self):
        return self.now


def _lookup(api, clock, **kwargs):
    seen = []

    def handler(request):
        seen.append(request)
        return api(request)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    lookup = CrossrefLookup(
        "https://api.crossref.test/",
        mailto="office@harrowfield.test",
        client=client,
        sleep=clock.sleep,
        clock=clock,
        **kwargs,
    )
    return lookup, seen


def test_found_not_found_and_etiquette():
    api = CrossrefAPI({"10.5555/HIT-J.1": {"DOI": "10.5555/HIT-J.1", "title": ["T"]}})
    clock = FakeClock()
    lookup, seen = _lookup(api, clock, rate_per_second=2)
    assert lookup.fetch("10.5555/hit-j.1")["title"] == ["T"]
    assert lookup.fetch("10.5555/not-there") is None
    request = seen[0]
    assert request.url.path == "/works/10.5555/hit-j.1"
    assert request.url.params["mailto"] == "office@harrowfield.test"
    assert "mailto:office@harrowfield.test" in request.headers["User-Agent"]
    assert clock.sleeps == [0.5]  # second request paced to two per second


def test_rate_limit_answer_is_retried_after_the_given_delay():
    api = CrossrefAPI({"10.5555/a": {"DOI": "10.5555/a"}}, busy_responses=2)
    clock = FakeClock()
    lookup, _seen = _lookup(api, clock, rate_per_second=0)
    assert lookup.fetch("10.5555/a") == {"DOI": "10.5555/a"}
    assert clock.sleeps == [1.0, 1.0]


def test_gives_up_after_the_last_retry():
    clock = FakeClock()
    client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(502)))
    lookup = CrossrefLookup(
        client=client, sleep=clock.sleep, clock=clock, rate_per_second=0, max_retries=2
    )
    with pytest.raises(CrossrefUnavailable):
        lookup.fetch("10.5555/a")
    assert clock.sleeps == [1.0, 2.0]


def test_retry_after_forms():
    from datetime import UTC, datetime

    now = datetime(2026, 11, 20, 10, 0, 0, tzinfo=UTC)
    assert retry_after_seconds("120") == 120.0
    assert retry_after_seconds("Fri, 20 Nov 2026 10:00:30 GMT", now) == 30.0
    assert retry_after_seconds("Fri, 20 Nov 2026 09:00:00 GMT", now) == 0.0
    assert retry_after_seconds("soon") is None
    assert retry_after_seconds(None) is None

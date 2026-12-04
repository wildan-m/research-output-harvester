"""Single-DOI lookups through the Crossref REST API.

The public data file is annual. Between two files, DOIs that OpenAlex or the repository
bring into the register are looked up one at a time, so the weekly refresh does not have to
wait a year for Crossref's view of a new paper. Requests carry a ``mailto`` contact (the
etiquette Crossref asks of automated clients), are paced to a configurable rate and back
off on 429 and 5xx answers, honouring ``Retry-After``.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from urllib.parse import quote

import httpx

from . import __version__
from .http import retry_after_seconds

log = logging.getLogger(__name__)


class CrossrefUnavailable(RuntimeError):
    """The API kept refusing after every retry."""


class CrossrefLookup:
    def __init__(
        self,
        base_url: str = "https://api.crossref.org",
        *,
        mailto: str | None = None,
        rate_per_second: float = 5.0,
        client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        max_retries: int = 4,
        max_wait: float = 120.0,
    ):
        agent = f"research-output-harvester/{__version__}"
        if mailto:
            agent += f" (mailto:{mailto})"
        self.base_url = base_url.rstrip("/")
        self.mailto = mailto
        self.client = client or httpx.Client(timeout=30, follow_redirects=True)
        self.client.headers["User-Agent"] = agent
        self.interval = 1.0 / rate_per_second if rate_per_second > 0 else 0.0
        self.sleep = sleep
        self.clock = clock
        self.max_retries = max_retries
        self.max_wait = max_wait
        self._last_request = float("-inf")

    def _pace(self) -> None:
        wait = self._last_request + self.interval - self.clock()
        if wait > 0:
            self.sleep(wait)
        self._last_request = self.clock()

    def fetch(self, doi: str) -> dict | None:
        """The work record for a DOI, or None when Crossref does not hold it (404: the DOI
        may be registered with another agency, such as DataCite)."""
        url = f"{self.base_url}/works/{quote(doi, safe='/')}"
        params = {"mailto": self.mailto} if self.mailto else None
        for attempt in range(self.max_retries + 1):
            self._pace()
            try:
                response = self.client.get(url, params=params)
            except httpx.TransportError as exc:
                if attempt == self.max_retries:
                    raise CrossrefUnavailable(str(exc)) from exc
                self.sleep(min(2.0**attempt, self.max_wait))
                continue
            if response.status_code == 404:
                return None
            if response.status_code == 429 or response.status_code >= 500:
                if attempt == self.max_retries:
                    raise CrossrefUnavailable(f"HTTP {response.status_code} for {doi}")
                wait = retry_after_seconds(response.headers.get("Retry-After"))
                self.sleep(min(wait if wait is not None else 2.0**attempt, self.max_wait))
                continue
            response.raise_for_status()
            return response.json().get("message")
        raise CrossrefUnavailable(doi)  # pragma: no cover - the loop always returns or raises

    def close(self) -> None:
        self.client.close()

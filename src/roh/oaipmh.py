"""OAI-PMH harvesting of the institutional repository.

Covers what real repositories do in practice: resumption tokens, incremental ``from``
datestamps at the granularity the repository declares in ``Identify``, deleted records,
``noRecordsMatch`` for an empty window, tokens that expire mid-harvest
(``badResumptionToken``: the list is requested again from the last datestamp seen, which is
harmless because records are upserted), and ``503 Retry-After`` flow control with a capped
backoff. Responses are parsed with defusedxml, so a hostile or broken endpoint cannot make
the parser expand entities.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from xml.etree.ElementTree import Element

import httpx
from defusedxml import ElementTree

from .http import retry_after_seconds
from .normalize import find_doi, language_code, surname_key
from .records import InstitutionMatcher, SourceRecord

log = logging.getLogger(__name__)

NS = {
    "oai": "http://www.openarchives.org/OAI/2.0/",
    "oai_dc": "http://www.openarchives.org/OAI/2.0/oai_dc/",
    "dc": "http://purl.org/dc/elements/1.1/",
}
_DC = "{http://purl.org/dc/elements/1.1/}"
_YEAR = re.compile(r"\b(1[89]\d\d|20\d\d|2100)\b")

# info:eu-repo/semantics publication types (the OpenAIRE vocabulary most repositories use)
# and the plainer words DSpace and EPrints put in dc:type, compared without case, spaces,
# hyphens or underscores.
_TYPES = {
    "preprint": "preprint",
    "doctoralthesis": "dissertation",
    "masterthesis": "dissertation",
    "bachelorthesis": "dissertation",
    "thesis": "dissertation",
    "conferenceobject": "conference-paper",
    "conferencepaper": "conference-paper",
    "bookpart": "book-chapter",
    "bookchapter": "book-chapter",
    "book": "book",
    "workingpaper": "report",
    "report": "report",
    "dataset": "dataset",
    "review": "review",
    "article": "article",
    "journalarticle": "article",
}
_VERSIONS = {
    "submittedversion": "submittedVersion",
    "draft": "submittedVersion",
    "acceptedversion": "acceptedVersion",
    "publishedversion": "publishedVersion",
    "updatedversion": "publishedVersion",
}


class OAIError(RuntimeError):
    def __init__(self, code: str, message: str = ""):
        super().__init__(f"{code}: {message}".strip(": "))
        self.code = code


class NoRecordsMatch(OAIError):
    pass


class BadResumptionToken(OAIError):
    pass


class RepositoryUnavailable(RuntimeError):
    """The endpoint kept answering 503 or failing after every retry."""


@dataclass(frozen=True)
class Identify:
    repository_name: str | None
    granularity: str
    earliest_datestamp: str | None
    deleted_record: str | None


@dataclass
class Header:
    identifier: str
    datestamp: str
    set_specs: list[str] = field(default_factory=list)
    deleted: bool = False


@dataclass
class OAIRecord:
    header: Header
    metadata: dict[str, list[str]] | None = None


def _text(element: Element | None) -> str | None:
    if element is None or element.text is None:
        return None
    return element.text.strip() or None


def parse_header(element: Element) -> Header:
    return Header(
        identifier=_text(element.find("oai:identifier", NS)) or "",
        datestamp=_text(element.find("oai:datestamp", NS)) or "",
        set_specs=[t for t in (_text(s) for s in element.findall("oai:setSpec", NS)) if t],
        deleted=element.get("status") == "deleted",
    )


def parse_record(element: Element) -> OAIRecord:
    header = parse_header(element.find("oai:header", NS))
    if header.deleted:
        return OAIRecord(header)
    container = element.find("oai:metadata/oai_dc:dc", NS)
    metadata: dict[str, list[str]] = {}
    if container is not None:
        for child in container:
            if child.tag.startswith(_DC) and child.text and child.text.strip():
                metadata.setdefault(child.tag[len(_DC) :], []).append(child.text.strip())
    return OAIRecord(header, metadata)


def format_datestamp(value: str, granularity: str) -> str:
    """A datestamp at the repository's declared granularity."""
    if granularity == "YYYY-MM-DD":
        return value[:10]
    if len(value) == 10:
        return value + "T00:00:00Z"
    return value


class OAIClient:
    def __init__(
        self,
        endpoint: str,
        *,
        client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
        max_retries: int = 5,
        max_wait: float = 120.0,
        max_restarts: int = 3,
    ):
        self.endpoint = endpoint
        self.client = client or httpx.Client(timeout=120, follow_redirects=True)
        self.sleep = sleep
        self.max_retries = max_retries
        self.max_wait = max_wait
        self.max_restarts = max_restarts
        self.requests = 0
        self.restarts = 0
        self._owns_client = client is None

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

    def _request(self, params: dict[str, str]) -> Element:
        for attempt in range(self.max_retries + 1):
            try:
                response = self.client.get(self.endpoint, params=params)
                self.requests += 1
            except httpx.TransportError as exc:
                if attempt == self.max_retries:
                    raise RepositoryUnavailable(str(exc)) from exc
                self.sleep(min(2.0**attempt, self.max_wait))
                continue
            if response.status_code in (429, 503) or response.status_code >= 500:
                if attempt == self.max_retries:
                    raise RepositoryUnavailable(f"HTTP {response.status_code} from {self.endpoint}")
                wait = retry_after_seconds(response.headers.get("Retry-After"))
                self.sleep(min(wait if wait is not None else 2.0**attempt, self.max_wait))
                continue
            response.raise_for_status()
            root = ElementTree.fromstring(response.content)
            error = root.find("oai:error", NS)
            if error is not None:
                code = error.get("code") or "unknown"
                message = (error.text or "").strip()
                if code == "noRecordsMatch":
                    raise NoRecordsMatch(code, message)
                if code == "badResumptionToken":
                    raise BadResumptionToken(code, message)
                raise OAIError(code, message)
            return root
        raise RepositoryUnavailable(self.endpoint)  # pragma: no cover

    def identify(self) -> Identify:
        root = self._request({"verb": "Identify"})
        node = root.find("oai:Identify", NS)
        return Identify(
            repository_name=_text(node.find("oai:repositoryName", NS)),
            granularity=_text(node.find("oai:granularity", NS)) or "YYYY-MM-DD",
            earliest_datestamp=_text(node.find("oai:earliestDatestamp", NS)),
            deleted_record=_text(node.find("oai:deletedRecord", NS)),
        )

    def list_records(
        self,
        metadata_prefix: str = "oai_dc",
        *,
        from_: str | None = None,
        until: str | None = None,
        set_spec: str | None = None,
        granularity: str = "YYYY-MM-DD",
    ) -> Iterator[OAIRecord]:
        """Every record in the window, following resumption tokens to the end."""

        def first_page(since: str | None) -> dict[str, str]:
            params = {"verb": "ListRecords", "metadataPrefix": metadata_prefix}
            if since:
                params["from"] = format_datestamp(since, granularity)
            if until:
                params["until"] = format_datestamp(until, granularity)
            if set_spec:
                params["set"] = set_spec
            return params

        params = first_page(from_)
        last_datestamp = from_
        while True:
            try:
                root = self._request(params)
            except NoRecordsMatch:
                return
            except BadResumptionToken:
                if self.restarts >= self.max_restarts:
                    raise
                self.restarts += 1
                log.warning("resumption token expired; restarting from %s", last_datestamp)
                params = first_page(last_datestamp)
                continue
            listing = root.find("oai:ListRecords", NS)
            if listing is None:
                return
            for element in listing.findall("oai:record", NS):
                record = parse_record(element)
                if record.header.datestamp and (
                    last_datestamp is None or record.header.datestamp > last_datestamp
                ):
                    last_datestamp = record.header.datestamp
                yield record
            token = _text(listing.find("oai:resumptionToken", NS))
            if not token:
                return
            params = {"verb": "ListRecords", "resumptionToken": token}


def _first(metadata: dict[str, list[str]], key: str) -> str | None:
    values = metadata.get(key) or []
    return values[0] if values else None


def _classify(values: list[str], vocabulary: dict[str, str]) -> str | None:
    """First value (in the record's order) that the vocabulary knows."""
    for value in values:
        word = re.sub(r"[\s_\-]", "", value.rsplit("/", 1)[-1].lower())
        if word in vocabulary:
            return vocabulary[word]
    return None


def project_record(record: OAIRecord, matcher: InstitutionMatcher) -> SourceRecord:
    """The register's view of a repository record. Everything in the institution's own
    repository belongs to the register, so there is no selection step here."""
    metadata = record.metadata or {}
    identifiers = (metadata.get("identifier") or []) + (metadata.get("relation") or [])
    doi = next((d for d in (find_doi(value) for value in identifiers) if d), None)
    years = [int(m.group(1)) for value in metadata.get("date") or [] if (m := _YEAR.search(value))]
    types = metadata.get("type") or []
    creators = metadata.get("creator") or []
    rights = " ".join(metadata.get("rights") or []).lower()
    return SourceRecord(
        source="repository",
        source_id=record.header.identifier,
        title=_first(metadata, "title"),
        doi=doi,
        publication_year=min(years) if years else None,
        work_type=_classify(types, _TYPES) or ("other" if types else None),
        language=language_code(_first(metadata, "language")),
        # A copy in the institution's own repository that is open to read is green OA.
        oa_status="green" if "openaccess" in rights.replace(" ", "") else None,
        version=_classify(types, _VERSIONS),
        venue=_first(metadata, "source") or _first(metadata, "publisher"),
        authors=creators,
        surnames=[key for key in (surname_key(name) for name in creators) if key],
        departments=matcher.departments_for_sets(record.header.set_specs),
        related_dois=[],
        match_basis="deposited",  # in the institution's own repository
        source_updated=record.header.datestamp,
        raw={
            "header": {
                "identifier": record.header.identifier,
                "datestamp": record.header.datestamp,
                "setSpec": record.header.set_specs,
            },
            "metadata": metadata,
        },
    )

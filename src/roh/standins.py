"""Stand-ins for the two HTTP sources, serving the synthetic corpus.

``OAIRepository`` answers OAI-PMH requests (Identify and ListRecords in oai_dc) the way a
DSpace or EPrints endpoint does, including the awkward parts: paging with resumption tokens,
tokens that expire, ``503 Retry-After`` while the repository is busy, and protocol errors.
``CrossrefAPI`` answers the REST API's ``/works/{doi}`` route.

Both take a dict of query parameters (or a path) and return status, headers and body, so
tests can mount them on ``httpx.MockTransport`` and ``scripts/serve_local_sources.py`` can
serve them over real HTTP for the local run.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlsplit
from xml.etree import ElementTree as ET

import httpx

from .corpus import RepoRecord, read_repository

OAI = "http://www.openarchives.org/OAI/2.0/"
OAI_DC = "http://www.openarchives.org/OAI/2.0/oai_dc/"
DC = "http://purl.org/dc/elements/1.1/"
XSI = "http://www.w3.org/2001/XMLSchema-instance"
for _prefix, _uri in (("", OAI), ("oai_dc", OAI_DC), ("dc", DC), ("xsi", XSI)):
    ET.register_namespace(_prefix, _uri)

Response = tuple[int, dict[str, str], bytes]


def _q(namespace: str, tag: str) -> str:
    return f"{{{namespace}}}{tag}"


class OAIRepository:
    def __init__(
        self,
        records: Sequence[RepoRecord],
        *,
        base_url: str = "https://repository.harrowfield.test/oai/request",
        granularity: str = "YYYY-MM-DD",
        page_size: int = 4,
        busy_responses: int = 0,
        retry_after: str = "2",
        expire_token_after_pages: int | None = None,
    ):
        self.records = sorted(records, key=lambda r: (r.datestamp, r.identifier))
        self.base_url = base_url
        self.granularity = granularity
        self.page_size = page_size
        self.busy_responses = busy_responses
        self.retry_after = retry_after
        self.expire_token_after_pages = expire_token_after_pages
        self.pages_served = 0
        self.requests: list[dict[str, str]] = []

    # protocol --------------------------------------------------------------------------------
    def handle(self, params: Mapping[str, str]) -> Response:
        self.requests.append(dict(params))
        if self.busy_responses > 0:
            self.busy_responses -= 1
            return 503, {"Retry-After": self.retry_after, "Content-Type": "text/plain"}, b"busy"
        verb = params.get("verb")
        if verb == "Identify":
            return self._identify(params)
        if verb == "ListRecords":
            return self._list_records(params)
        return self._error(params, "badVerb", "Illegal OAI verb")

    def __call__(self, request: httpx.Request) -> httpx.Response:
        status, headers, body = self.handle(dict(request.url.params))
        return httpx.Response(status, headers=headers, content=body)

    # responses -------------------------------------------------------------------------------
    def _envelope(self, params: Mapping[str, str]) -> ET.Element:
        root = ET.Element(_q(OAI, "OAI-PMH"))
        root.set(
            _q(XSI, "schemaLocation"),
            f"{OAI} http://www.openarchives.org/OAI/2.0/OAI-PMH.xsd",
        )
        ET.SubElement(root, _q(OAI, "responseDate")).text = datetime.now(UTC).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        request = ET.SubElement(root, _q(OAI, "request"))
        for key in ("verb", "metadataPrefix", "from", "until", "set", "resumptionToken"):
            if params.get(key):
                request.set(key, params[key])
        request.text = self.base_url
        return root

    @staticmethod
    def _xml(root: ET.Element) -> Response:
        body = ET.tostring(root, encoding="utf-8", xml_declaration=True)
        return 200, {"Content-Type": "text/xml; charset=utf-8"}, body

    def _error(self, params: Mapping[str, str], code: str, message: str) -> Response:
        root = self._envelope(params)
        error = ET.SubElement(root, _q(OAI, "error"), {"code": code})
        error.text = message
        return self._xml(root)

    def _identify(self, params: Mapping[str, str]) -> Response:
        root = self._envelope(params)
        node = ET.SubElement(root, _q(OAI, "Identify"))
        earliest = self.records[0].datestamp if self.records else "2000-01-01"
        for tag, text in (
            ("repositoryName", "Harrowfield Research Repository"),
            ("baseURL", self.base_url),
            ("protocolVersion", "2.0"),
            ("adminEmail", "repository@harrowfield.test"),
            ("earliestDatestamp", self._stamp(earliest)),
            ("deletedRecord", "persistent"),
            ("granularity", self.granularity),
        ):
            ET.SubElement(node, _q(OAI, tag)).text = text
        return self._xml(root)

    def _stamp(self, datestamp: str) -> str:
        if self.granularity == "YYYY-MM-DD":
            return datestamp[:10]
        return datestamp if "T" in datestamp else datestamp + "T00:00:00Z"

    def _window(self, since: str | None, until: str | None, set_spec: str | None):
        def inside(record: RepoRecord) -> bool:
            stamp = self._stamp(record.datestamp)
            if since and stamp < since:
                return False
            if until and stamp > until:
                return False
            return not set_spec or set_spec in record.sets

        return [record for record in self.records if inside(record)]

    @staticmethod
    def _token(state: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(state).encode()).decode().rstrip("=")

    @staticmethod
    def _untoken(token: str) -> dict | None:
        try:
            padded = token + "=" * (-len(token) % 4)
            return json.loads(base64.urlsafe_b64decode(padded))
        except ValueError:
            return None

    def _list_records(self, params: Mapping[str, str]) -> Response:
        token = params.get("resumptionToken")
        if token:
            state = self._untoken(token)
            expired = (
                self.expire_token_after_pages is not None
                and self.pages_served >= self.expire_token_after_pages
            )
            if state is None or expired:
                self.expire_token_after_pages = None  # expires once
                return self._error(params, "badResumptionToken", "The token has expired")
        else:
            prefix = params.get("metadataPrefix")
            if not prefix:
                return self._error(params, "badArgument", "metadataPrefix is required")
            if prefix != "oai_dc":
                return self._error(params, "cannotDisseminateFormat", prefix)
            state = {
                "offset": 0,
                "from": params.get("from"),
                "until": params.get("until"),
                "set": params.get("set"),
            }
        matching = self._window(state["from"], state["until"], state["set"])
        if not matching:
            return self._error(params, "noRecordsMatch", "No records in this window")
        offset = state["offset"]
        page = matching[offset : offset + self.page_size]
        self.pages_served += 1

        root = self._envelope(params)
        listing = ET.SubElement(root, _q(OAI, "ListRecords"))
        for record in page:
            listing.append(self._record(record))
        rest = offset + len(page)
        token_attrs = {"cursor": str(offset), "completeListSize": str(len(matching))}
        resumption = ET.SubElement(listing, _q(OAI, "resumptionToken"), token_attrs)
        if rest < len(matching):
            resumption.text = self._token({**state, "offset": rest})
        return self._xml(root)

    def _record(self, record: RepoRecord) -> ET.Element:
        element = ET.Element(_q(OAI, "record"))
        header = ET.SubElement(element, _q(OAI, "header"))
        if record.deleted:
            header.set("status", "deleted")
        ET.SubElement(header, _q(OAI, "identifier")).text = record.identifier
        ET.SubElement(header, _q(OAI, "datestamp")).text = self._stamp(record.datestamp)
        for spec in record.sets:
            ET.SubElement(header, _q(OAI, "setSpec")).text = spec
        if record.deleted:
            return element
        metadata = ET.SubElement(element, _q(OAI, "metadata"))
        dc = ET.SubElement(metadata, _q(OAI_DC, "dc"))
        dc.set(
            _q(XSI, "schemaLocation"),
            f"{OAI_DC} http://www.openarchives.org/OAI/2.0/oai_dc.xsd",
        )
        for name, values in record.metadata.items():
            for value in values:
                ET.SubElement(dc, _q(DC, name)).text = value
        return element


class CrossrefAPI:
    """The REST API's ``/works/{doi}`` route over a dict of records keyed by DOI."""

    def __init__(self, records: Mapping[str, dict], *, busy_responses: int = 0):
        self.records = {doi.lower(): record for doi, record in records.items()}
        self.busy_responses = busy_responses
        self.requests: list[str] = []

    def handle(self, path: str) -> Response:
        if "/works/" not in path:
            return 404, {"Content-Type": "text/plain"}, b"Resource not found."
        doi = unquote(path.split("/works/", 1)[1]).lower()
        self.requests.append(doi)
        if self.busy_responses > 0:
            self.busy_responses -= 1
            return 429, {"Retry-After": "1", "Content-Type": "text/plain"}, b"Too many requests"
        record = self.records.get(doi)
        if record is None:
            return 404, {"Content-Type": "text/plain"}, b"Resource not found."
        body = {"status": "ok", "message-type": "work", "message-version": "1.0.0"}
        body["message"] = record
        return 200, {"Content-Type": "application/json"}, json.dumps(body).encode()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        status, headers, body = self.handle(request.url.path)
        return httpx.Response(status, headers=headers, content=body)


def local_server(folder: Path, port: int = 8765, host: str = "127.0.0.1") -> ThreadingHTTPServer:
    """An HTTP server for a corpus folder written by ``write_corpus``.

    Routes: ``/release-1/oai`` and ``/release-2/oai`` (OAI-PMH), ``/crossref/works/{doi}``.
    """
    repositories = {
        f"/release-{n}/oai": OAIRepository(
            read_repository(folder / "repository" / f"release-{n}.json"),
            base_url=f"http://{host}:{port}/release-{n}/oai",
        )
        for n in (1, 2)
    }
    crossref = CrossrefAPI(json.loads((folder / "crossref-api.json").read_text(encoding="utf-8")))

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            url = urlsplit(self.path)
            if url.path in repositories:
                status, headers, body = repositories[url.path].handle(dict(parse_qsl(url.query)))
            elif url.path.startswith("/crossref/"):
                status, headers, body = crossref.handle(unquote(url.path))
            else:
                status, headers, body = 404, {"Content-Type": "text/plain"}, b"not found"
            self.send_response(status)
            for key, value in headers.items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            """Quiet: one line per request would drown the harvest's own log."""

    return ThreadingHTTPServer((host, port), Handler)

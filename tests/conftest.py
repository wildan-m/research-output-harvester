"""Shared fixtures.

PostgreSQL tests need a server: ``TEST_DATABASE_URL`` (CI sets it to a service container),
or else the ``pgserver`` package from the dev group, which runs a private PostgreSQL in a
temporary folder. Each test gets a database of its own. Without either, those tests skip.
"""

from __future__ import annotations

import os
import shutil
import tempfile
import uuid
from collections.abc import Iterator
from pathlib import Path

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from roh.config import Settings, load_settings
from roh.corpus import Corpus, build_corpus, write_corpus
from roh.records import InstitutionMatcher

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "config" / "harrowfield.yaml"
FIXTURES = Path(__file__).resolve().parent / "fixtures"


@pytest.fixture(scope="session")
def settings() -> Settings:
    return load_settings(CONFIG)


@pytest.fixture(scope="session")
def matcher(settings: Settings) -> InstitutionMatcher:
    return InstitutionMatcher(settings.institution, settings.departments)


@pytest.fixture(scope="session")
def corpus() -> Corpus:
    return build_corpus(background_per_partition=120, crossref_background=300)


@pytest.fixture(scope="session")
def corpus_paths(corpus: Corpus, tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    return write_corpus(corpus, tmp_path_factory.mktemp("corpus"), CONFIG, port=8765)


@pytest.fixture(scope="session")
def postgres_admin_url() -> Iterator[str]:
    url = os.environ.get("TEST_DATABASE_URL")
    if url:
        yield url
        return
    try:
        import pgserver
    except ImportError:
        pytest.skip("PostgreSQL tests need TEST_DATABASE_URL or the pgserver package")
    folder = tempfile.mkdtemp(prefix="roh-pg-")
    server = pgserver.get_server(folder, cleanup_mode="stop")
    try:
        yield server.get_uri()
    finally:
        server.cleanup()
        shutil.rmtree(folder, ignore_errors=True)


@pytest.fixture
def database_url(postgres_admin_url: str) -> Iterator[str]:
    """A fresh, empty database for one test."""
    name = f"roh_test_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(postgres_admin_url, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    try:
        yield make_conninfo(postgres_admin_url, dbname=name)
    finally:
        with psycopg.connect(postgres_admin_url, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')

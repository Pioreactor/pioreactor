# -*- coding: utf-8 -*-
import contextlib
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlparse

import pytest
from flask import Flask
from flask import g
from flask.testing import FlaskClient
from msgspec import Struct
from msgspec import to_builtins
from pioreactor.mureq import Response
from pioreactor.web.app import _make_dicts
from pioreactor.web.app import create_app

REPO_ROOT = Path(__file__).resolve().parents[3]
SHARED_ASSETS_DIR = REPO_ROOT / "packaging" / "shared-assets"


@pytest.fixture(scope="session")
def routed_app() -> Flask:
    # Register the blueprints once. Each test still owns its context, database and client.
    return create_app()


@pytest.fixture(scope="session")
def example_database() -> Iterator[sqlite3.Connection]:
    # Run the SQL scripts once. Each test gets its own copy.
    with contextlib.closing(sqlite3.connect(":memory:")) as db:
        for path in (
            SHARED_ASSETS_DIR / "sql" / "create_tables.sql",
            Path(__file__).with_name("example_data.sql"),
        ):
            db.executescript(path.read_text(encoding="utf-8"))
        db.commit()
        yield db


def app_with_database(application: Flask, example_database: sqlite3.Connection) -> Iterator[Flask]:
    application.testing = True
    with application.app_context():
        db = g._app_database = sqlite3.connect(":memory:")
        example_database.backup(db)
        db.row_factory = _make_dicts
        yield application


@pytest.fixture
def app(routed_app: Flask, example_database: sqlite3.Connection) -> Iterator[Flask]:
    yield from app_with_database(routed_app, example_database)


@pytest.fixture
def fresh_app(example_database: sqlite3.Connection) -> Iterator[Flask]:
    """Tests that register their own request hooks need a new application."""
    yield from app_with_database(create_app(), example_database)


@pytest.fixture
def client(app: Flask) -> FlaskClient:
    return app.test_client()


class CapturedRequest:
    def __init__(self, method, url, headers, body, json):
        self.method = method
        self.url = url
        self.headers = headers
        self.body = body
        self.json = json

        r = urlparse(url)

        self.path = r.path

    def __lt__(self, other):
        return self.path < other.path

    def __repr__(self):
        return f"CaptureRequest(url={self.url}, method={self.method})"


@contextlib.contextmanager
def capture_requests():
    bucket = []

    def mock_request(method, url, **kwargs):
        # Capture the request details
        headers = kwargs.get("headers")
        body = kwargs.get("body", None)
        json = kwargs.get("json", None)
        if isinstance(json, Struct):
            json = to_builtins(json)
        bucket.append(CapturedRequest(method, url, headers, body, json))
        # Return a mock response object
        return Response(url, 200, {}, b'{"mocked": "response"}')

    # Patch the mureq.request method
    with patch("pioreactor.mureq.request", side_effect=mock_request):
        yield bucket

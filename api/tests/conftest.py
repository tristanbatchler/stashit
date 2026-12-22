"""Runs against a real, throwaway PostgreSQL database: every table in it is emptied between tests.

    TEST_DATABASE=stash_test TEST_DB_HOST=127.0.0.1 TEST_DB_PORT=5432 TEST_DB_USERNAME=stash \
        uv run pytest
"""

import hashlib
import os
import tempfile
from collections.abc import Iterator
from pathlib import Path

import psycopg
import pytest

import api

if "test" not in os.environ.get("TEST_DATABASE", ""):
    pytest.exit("Set TEST_DATABASE to a throwaway database with 'test' in its name", 2)

# Settings are read when the app is imported, from here instead of the real .env
root = Path(tempfile.mkdtemp())
(root / ".env").touch()
api.app_directory = root
os.environ.update(
    DB_DATABASE=os.environ["TEST_DATABASE"],
    DB_HOST=os.environ.get("TEST_DB_HOST", "127.0.0.1"),
    DB_PORT=os.environ.get("TEST_DB_PORT", "5432"),
    DB_USERNAME=os.environ.get("TEST_DB_USERNAME", "stash"),
    DB_PASSWORD=os.environ.get("TEST_DB_PASSWORD", "unused"),
    WEB_BASE_URL="https://testserver",
    API_BASE_URL="https://testserver",
    GOOGLE_CLIENT_ID="id",
    GOOGLE_CLIENT_SECRET="secret",
    ADMIN_EMAILS='["admin@example.com"]',
    APP_UPLOADS_DIRECTORY=str(root / "uploads"),
)

from fastapi.testclient import TestClient

from api import dependencies
from api.db.ops import db_conn_string
from api.main import app


@pytest.fixture(scope="session")
def running_app() -> Iterator[TestClient]:
    with TestClient(app, base_url="https://testserver") as client:
        yield client


@pytest.fixture
def db() -> Iterator[psycopg.Connection]:
    with psycopg.connect(db_conn_string, autocommit=True) as conn:
        yield conn


@pytest.fixture
def client(running_app: TestClient, db: psycopg.Connection) -> TestClient:
    db.execute("TRUNCATE users, stashes, oauth_states, ip_bans CASCADE")
    limiter = getattr(dependencies, "stash_miss_limiter", None)
    if limiter:
        limiter._misses.clear()
    running_app.cookies.clear()
    return running_app


def login(db: psycopg.Connection, name: str, is_admin: bool) -> dict[str, str]:
    db.execute(
        "WITH u AS (INSERT INTO users (google_sub, email, name, is_admin)"
        " VALUES (%s, %s, %s, %s) RETURNING id)"
        " INSERT INTO sessions (user_id, token_hash, expires)"
        " SELECT id, %s, now() + interval '1 day' FROM u",
        (name, f"{name}@example.com", name, is_admin, hashlib.sha256(name.encode()).hexdigest()),
    )
    return {"cookie": f"session={name}"}


@pytest.fixture
def admin(client: TestClient, db: psycopg.Connection) -> dict[str, str]:
    return login(db, "admin", True)


@pytest.fixture
def user(client: TestClient, db: psycopg.Connection) -> dict[str, str]:
    return login(db, "user", False)

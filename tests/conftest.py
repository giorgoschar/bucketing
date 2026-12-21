"""
Shared pytest fixtures.

Each test gets a fresh SQLite database created from the ORM metadata, with the
app's get_db dependency pointed at it. Tests never touch the developer's real
expenses.db.

Set TEST_DATABASE_URL (a disposable Postgres database) to run the same tests on
Postgres instead: its public schema is dropped and recreated for every test.
"""

import os
import re
import sys
from pathlib import Path

# Configure the app before importing it: settings are read at import time.
os.environ.setdefault("APP_SECRET_KEY", "test-secret-key-at-least-32-chars-long!!")
# DEBUG=true keeps session cookies non-Secure so TestClient (plain http) can
# round-trip them, and disables the production secret-strength guard.
os.environ.setdefault("DEBUG", "true")
os.environ.setdefault("ENABLE_SCHEDULER", "false")
os.environ.setdefault(
    "PANTRY_ENABLED", "true"
)  # the stock suites cover it; production keeps it off

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pyotp  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine, event, text  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402


@pytest.fixture(autouse=True)
def reset_rate_limiter():
    """Clear rate-limit counters between tests.

    The limiter is a module-level singleton with in-process storage, so without
    this the login limit (10 per 15 minutes) is consumed by earlier tests and
    later ones fail with 429 rather than for any real reason.
    """
    from app.core.ratelimit import limiter

    limiter.reset()
    yield
    limiter.reset()


@pytest.fixture(autouse=True)
def no_open_food_facts(monkeypatch):
    """Tests never reach Open Food Facts: the shared client is switched off
    (every lookup raises OpenFoodFactsUnavailable) unless a test installs its
    own fake or a MockTransport client."""
    from app.integrations import openfoodfacts

    monkeypatch.setattr(openfoodfacts, "_client", openfoodfacts.OpenFoodFactsClient(enabled=False))


TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")


def reset_pg_schema(url):
    """Empty a Postgres test database, including enum types."""
    eng = create_engine(url)
    with eng.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))
    eng.dispose()


@pytest.fixture()
def engine(tmp_path):
    """A throwaway database per test: SQLite with FK enforcement, or Postgres."""
    import app.models  # noqa: F401  (register the tables)
    from app.core.database import Base

    if TEST_DATABASE_URL:
        reset_pg_schema(TEST_DATABASE_URL)
        eng = create_engine(TEST_DATABASE_URL)
        Base.metadata.create_all(bind=eng)
        yield eng
        eng.dispose()
        return

    url = f"sqlite:///{tmp_path / 'test.db'}"
    eng = create_engine(url, connect_args={"check_same_thread": False})

    @event.listens_for(eng, "connect")
    def _fk(dbapi_conn, _rec):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    Base.metadata.create_all(bind=eng)
    yield eng
    eng.dispose()


@pytest.fixture()
def SessionLocal(engine):
    return sessionmaker(autocommit=False, autoflush=False, bind=engine)


@pytest.fixture()
def db(SessionLocal):
    session = SessionLocal()
    yield session
    session.close()


@pytest.fixture()
def app(engine, SessionLocal, monkeypatch):
    """The FastAPI app wired to the test database."""
    import app.core.database as database
    from app.main import app as fastapi_app

    monkeypatch.setattr(database, "engine", engine, raising=False)
    monkeypatch.setattr(database, "SessionLocal", SessionLocal, raising=False)

    def _get_db():
        session = SessionLocal()
        try:
            yield session
        finally:
            session.close()

    fastapi_app.dependency_overrides[database.get_db] = _get_db
    yield fastapi_app
    fastapi_app.dependency_overrides.clear()


@pytest.fixture()
def client(app):
    return TestClient(app, follow_redirects=False)


# ---------------------------------------------------------------------------
# Data factories
# ---------------------------------------------------------------------------

PASSWORD = "correct-horse-battery-staple"


@pytest.fixture()
def make_household(db):
    """Create a household with an enrolled owner. Returns a simple namespace."""
    from types import SimpleNamespace

    from app.auth import hash_password
    from app.models import Bucket, Household, HouseholdMember, MemberRole, User

    created = {"n": 0}

    def _make(name="Test Household", username=None, with_bucket=True):
        created["n"] += 1
        username = username or f"user{created['n']}"
        hh = Household(name=name, default_currency="EUR")
        db.add(hh)
        db.flush()

        secret = pyotp.random_base32()
        user = User(
            username=username,
            display_name=username.title(),
            email=f"{username}@example.com",
            password_hash=hash_password(PASSWORD),
            totp_secret=secret,
            totp_enabled=True,
            session_version=0,
        )
        db.add(user)
        db.flush()
        db.add(HouseholdMember(household_id=hh.id, user_id=user.id, role=MemberRole.owner))

        bucket = None
        if with_bucket:
            bucket = Bucket(household_id=hh.id, name=f"{name} Bucket")
            db.add(bucket)
            db.flush()

        db.commit()
        return SimpleNamespace(
            household_id=hh.id,
            user_id=user.id,
            username=username,
            secret=secret,
            bucket_id=bucket.id if bucket else None,
        )

    return _make


_ID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
    r"|[A-Za-z0-9_\-.]{20,}"
)


def without_ids(text):
    """`text` minus UUIDs and long opaque tokens (CSRF values, signed cookies,
    hashed asset names), so a "no 777 on this page" check can't trip on a
    random id that happens to contain those digits."""
    return _ID_RE.sub(" ", text)


def json_numbers(value):
    """Every number anywhere in a parsed JSON value (bools excluded)."""
    if isinstance(value, dict):
        for v in value.values():
            yield from json_numbers(v)
    elif isinstance(value, list):
        for v in value:
            yield from json_numbers(v)
    elif isinstance(value, int | float) and not isinstance(value, bool):
        yield value


def form_csrf(client, path):
    """GET an unauthenticated form and return its pre-session CSRF field as a
    dict to merge into the POST data: ``data={..., **form_csrf(client, "/login")}``."""
    import re

    r = client.get(path)
    m = re.search(r'name="_csrf_token" value="([^"]+)"', r.text)
    assert m, f"GET {path} ({r.status_code}) rendered no _csrf_token field"
    return {"_csrf_token": m.group(1)}


@pytest.fixture()
def login(client):
    """Log a user in through the real password + TOTP flow. Returns CSRF headers."""

    def _login(username, secret):
        r = client.post(
            "/login",
            data={"username": username, "password": PASSWORD, **form_csrf(client, "/login")},
        )
        assert r.status_code == 302, f"login failed: {r.status_code}"
        r = client.post(
            "/login/verify",
            data={"code": pyotp.TOTP(secret).now(), **form_csrf(client, "/login/verify")},
        )
        assert r.status_code == 302, f"totp verify failed: {r.status_code}"
        token = client.cookies.get("csrf_token")
        assert token, "no CSRF cookie issued after login"
        return {"X-CSRF-Token": token}

    return _login


@pytest.fixture()
def authed(client, make_household, login):
    """A logged-in owner with a household and one bucket."""
    hh = make_household()
    hh.headers = login(hh.username, hh.secret)
    return hh


@pytest.fixture()
def make_bill(db):
    """Create a recurring bill (+ optional occurrence) for a household."""
    from app.models import BillOccurrence, OccurrenceStatus, RecurringBill
    from app.scheduler import today_local

    def _make(
        household_id,
        bucket_id=None,
        *,
        amount=45,
        auto_pay=True,
        due=None,
        paid_by=None,
        occurrence=True,
        name="Internet",
        interval_months=1,
        occ_amount=None,
    ):
        bill = RecurringBill(
            household_id=household_id,
            bucket_id=bucket_id,
            name=name,
            amount=amount,
            currency="EUR",
            start_date=due or today_local(),
            interval_months=interval_months,
            is_auto_pay=auto_pay,
            is_active=True,
            paid_by_default=paid_by,
        )
        db.add(bill)
        db.flush()
        occ = None
        if occurrence:
            occ = BillOccurrence(
                bill_id=bill.id,
                due_date=due or today_local(),
                amount=occ_amount,
                status=OccurrenceStatus.unpaid,
            )
            db.add(occ)
            db.flush()
        db.commit()
        return bill, occ

    return _make

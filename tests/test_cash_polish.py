"""
Polish S3: idempotent cash saves (C5) and serialised recounts.
"""

import threading
import time
import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest

from app.core.clock import utcnow_naive
from app.models import CashMovement, Transaction
from app.services import cash as cash_svc
from app.services.cash import stash_balance
from tests.conftest import TEST_DATABASE_URL
from tests.test_cash_stash import _bearer, _move
from tests.test_isolation import _add_member_user

D = Decimal
JAN, FEB, MAR = date(2026, 1, 1), date(2026, 2, 1), date(2026, 3, 1)
JAN_END, FEB_END = date(2026, 1, 31), date(2026, 2, 28)
WALLETS = "/api/v1/cash/wallets"
MOVEMENTS = "/api/v1/cash/movements"


@pytest.fixture()
def duo(db, authed):
    member, secret = _add_member_user(db, authed.household_id, "flatmate")
    authed.partner_id = member.id
    return authed


# ---------------------------------------------------------------------------
# C5: client_id
# ---------------------------------------------------------------------------


def _post(client, ctx, user_id=None, **body):
    return client.post(MOVEMENTS, headers=_bearer(ctx, user_id or ctx.user_id), json=body)


def test_a_replay_returns_the_original_and_creates_nothing(client, db, authed):
    cid = str(uuid.uuid4())
    first = _post(client, authed, kind="stash_in", amount="50", client_id=cid)
    assert first.status_code == 201, first.text
    again = _post(client, authed, kind="stash_in", amount="50", client_id=cid)
    assert again.status_code == 201
    assert again.json() == first.json()
    assert db.query(CashMovement).count() == 1
    assert stash_balance(db, authed.household_id, authed.user_id) == D("50.00")
    assert db.get(CashMovement, first.json()["id"]).client_id == cid


def test_a_different_id_is_a_new_movement(client, db, authed):
    a = _post(client, authed, kind="stash_in", amount="50", client_id=str(uuid.uuid4()))
    b = _post(client, authed, kind="stash_in", amount="50", client_id=str(uuid.uuid4()))
    c = _post(client, authed, kind="stash_in", amount="50")  # no id: never deduplicated
    d = _post(client, authed, kind="stash_in", amount="50")
    assert len({r.json()["id"] for r in (a, b, c, d)}) == 4
    assert stash_balance(db, authed.household_id, authed.user_id) == D("200.00")


def test_a_take_and_log_replay_makes_no_second_expense(client, db, authed):
    _move(db, authed, "stash_in", 100, date(2026, 1, 1))
    cid = str(uuid.uuid4())
    body = dict(
        kind="take",
        amount="12.5",
        stash_owner_id=authed.user_id,
        spend_bucket_id=authed.bucket_id,
        movement_date="2026-01-02",
        client_id=cid,
    )
    first = _post(client, authed, **body)
    assert first.status_code == 201, first.text
    assert first.json()["transaction_id"]
    again = _post(client, authed, **body)
    assert again.status_code == 201 and again.json() == first.json()
    assert db.query(Transaction).count() == 1
    assert db.query(CashMovement).filter(CashMovement.kind == "take").count() == 1
    assert stash_balance(db, authed.household_id, authed.user_id) == D("87.50")


def test_a_take_and_log_replay_that_missed_the_movement_finds_the_expense(
    client, db, authed, monkeypatch
):
    """A replay racing the first save past the movement lookup still makes
    no second expense: the expense's own client_id answers it."""
    cid = str(uuid.uuid4())
    body = dict(kind="take", amount="5", spend_bucket_id=authed.bucket_id, client_id=cid)
    first = _post(client, authed, **body)
    assert first.status_code == 201, first.text
    monkeypatch.setattr(cash_svc, "find_movement_replay", lambda *a, **k: None)
    again = _post(client, authed, **body)
    assert again.status_code == 201, again.text
    assert again.json()["id"] == first.json()["id"]
    assert db.query(Transaction).count() == 1


def test_a_recount_replay_is_not_applied_twice(client, db, authed):
    _move(db, authed, "stash_in", 100, date(2026, 1, 1))
    cid = str(uuid.uuid4())
    first = _post(client, authed, kind="stash_count", amount="80", client_id=cid)
    assert first.status_code == 201, first.text
    _move(db, authed, "stash_in", 5, date(2026, 1, 3))  # then 85
    again = _post(client, authed, kind="stash_count", amount="80", client_id=cid)
    assert again.json() == first.json()
    assert stash_balance(db, authed.household_id, authed.user_id) == D("85.00")


def test_an_upper_case_id_is_the_same_id(client, db, authed):
    cid = str(uuid.uuid4())
    first = _post(client, authed, kind="stash_in", amount="5", client_id=cid.upper())
    again = _post(client, authed, kind="stash_in", amount="5", client_id=cid)
    assert first.json()["id"] == again.json()["id"]
    assert db.get(CashMovement, first.json()["id"]).client_id == cid


def test_a_cross_household_id_is_never_returned(client, db, authed, make_household):
    other = make_household(name="Other", username="outsider")
    cid = str(uuid.uuid4())
    theirs = _post(client, other, kind="stash_in", amount="500", client_id=cid)
    assert theirs.status_code == 201
    mine = _post(client, authed, kind="stash_in", amount="5", client_id=cid)
    assert mine.status_code == 201
    assert mine.json()["id"] != theirs.json()["id"] and mine.json()["amount"] == 5.0
    assert stash_balance(db, authed.household_id, authed.user_id) == D("5.00")


def test_another_members_id_is_a_409_not_their_movement(client, db, duo):
    cid = str(uuid.uuid4())
    assert _post(client, duo, kind="stash_in", amount="70", client_id=cid).status_code == 201
    r = _post(client, duo, duo.partner_id, kind="stash_in", amount="1", client_id=cid)
    assert r.status_code == 409
    assert "70" not in r.text
    assert db.query(CashMovement).count() == 1


def test_an_old_id_counts_again_after_24_hours(client, db, authed):
    cid = str(uuid.uuid4())
    first = _post(client, authed, kind="stash_in", amount="50", client_id=cid)
    mv = db.get(CashMovement, first.json()["id"])
    mv.created_at = utcnow_naive() - timedelta(hours=25)
    db.commit()
    again = _post(client, authed, kind="stash_in", amount="50", client_id=cid)
    assert again.status_code == 201 and again.json()["id"] != first.json()["id"]


@pytest.mark.parametrize(
    "cid",
    [
        "nope",
        "123",
        "6f1c2a3e-8b1d-11ef-9c3a-0242ac120002",  # version 1
        "x" * 37,
        " 3b2e8c1a-4f5d-4e6a-9b7c-1d2e3f4a5b6c",
    ],
)
def test_a_bad_client_id_is_422(client, db, authed, cid):
    r = _post(client, authed, kind="stash_in", amount="50", client_id=cid)
    assert r.status_code == 422
    assert db.query(CashMovement).count() == 0


@pytest.mark.skipif(not TEST_DATABASE_URL, reason="row locking needs Postgres")
def test_simultaneous_recounts_are_serialised(client, db, authed, monkeypatch):
    """Two recounts at once: without a lock both read the same balance and
    the stash ends at A + C - B. Serialised, it ends at the last count."""
    _move(db, authed, "stash_in", 100, date(2026, 1, 1))
    real = cash_svc.stash_balance

    def slow_balance(*a, **k):
        value = real(*a, **k)
        time.sleep(0.4)  # hold the read open so the two overlap
        return value

    monkeypatch.setattr(cash_svc, "stash_balance", slow_balance)
    results = []

    def recount(amount):
        r = _post(client, authed, kind="stash_count", amount=amount)
        results.append((amount, r.status_code))

    threads = [threading.Thread(target=recount, args=(a,)) for a in ("70", "40")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(s for _a, s in results) == [201, 201]
    monkeypatch.setattr(cash_svc, "stash_balance", real)
    db.expire_all()
    assert db.query(CashMovement).filter(CashMovement.kind == "stash_count").count() == 2
    assert stash_balance(db, authed.household_id, authed.user_id) in (D("70.00"), D("40.00"))


@pytest.mark.skipif(not TEST_DATABASE_URL, reason="row locking needs Postgres")
def test_simultaneous_replays_make_one_movement(client, db, authed, monkeypatch):
    _move(db, authed, "stash_in", 100, date(2026, 1, 1))
    real = cash_svc.stash_balance

    def slow_balance(*a, **k):
        value = real(*a, **k)
        time.sleep(0.4)
        return value

    monkeypatch.setattr(cash_svc, "stash_balance", slow_balance)
    cid = str(uuid.uuid4())
    codes = []

    def take():
        r = _post(
            client, authed, kind="take", amount="10", stash_owner_id=authed.user_id, client_id=cid
        )
        codes.append((r.status_code, r.json().get("id")))

    threads = [threading.Thread(target=take) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert [c for c, _ in codes] == [201, 201] and codes[0][1] == codes[1][1]
    monkeypatch.setattr(cash_svc, "stash_balance", real)
    db.expire_all()
    assert stash_balance(db, authed.household_id, authed.user_id) == D("90.00")

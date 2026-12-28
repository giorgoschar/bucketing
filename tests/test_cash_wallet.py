"""
The wallet is a balance: cash taken in, minus put back, minus cash spent.

* taking cash is not spending; only a logged expense is;
* a cash expense comes out of the wallet, or out of the stash when asked;
* a recount sets the balance, and what is missing can be logged as one expense.
"""

from datetime import date, timedelta
from decimal import Decimal

import pytest

from app.core.clock import local_today
from app.models import Transaction
from app.services import build_insights, stash_balance, wallet_balance
from app.services.insights import InsightFilters
from tests.test_cash_stash import _bearer, _cash, _move
from tests.test_isolation import _add_member_user

D = Decimal
URL = "/api/v1/cash/movements"


def _wallet(db, ctx, user=None):
    return wallet_balance(db, ctx.household_id, user or ctx.user_id)


def _spent(db, ctx, start="2026-01-01", end="2026-12-31"):
    data = build_insights(
        db, ctx.household_id, InsightFilters(preset="custom", start_date=start, end_date=end)
    )
    return data["summary"]["total_spent"]


def _spend(client, ctx, amount, **extra):
    r = client.post(
        "/api/v1/transactions",
        headers=_bearer(ctx, ctx.user_id),
        json={
            "bucket_id": ctx.bucket_id,
            "amount": str(amount),
            "type": "expense",
            "payment_method": "cash",
            "transaction_date": local_today().isoformat(),
            **extra,
        },
    )
    assert r.status_code == 201, r.text
    return r.json()


def _recount(client, ctx, amount, **extra):
    r = client.post(
        URL,
        headers=_bearer(ctx, ctx.user_id),
        json={"kind": "still_have", "amount": str(amount), **extra},
    )
    assert r.status_code == 201, r.text
    return r.json()


def test_taking_cash_moves_it_and_is_not_spending(db, authed):
    _move(db, authed, "stash_in", 300, date(2026, 1, 1))
    _move(db, authed, "take", 100, date(2026, 1, 2), stash_owner=authed.user_id)
    _move(db, authed, "take", 50, date(2026, 1, 3))  # ATM
    _move(db, authed, "put_back", 20, date(2026, 1, 4))
    assert stash_balance(db, authed.household_id, authed.user_id) == D("220.00")
    assert _wallet(db, authed) == D("130.00")
    assert _spent(db, authed) == D("0.00")


def test_months_of_withdrawing_and_spending_count_once(db, authed):
    for month in range(1, 7):
        _move(db, authed, "take", 200, date(2026, month, 1))
        _cash(db, authed, 120, date(2026, month, 5))
        _cash(db, authed, 70, date(2026, month, 20))
    assert _spent(db, authed) == D("1140.00")
    assert _wallet(db, authed) == D("60.00")


def test_a_cash_expense_comes_out_of_the_wallet_and_a_stash_one_does_not(client, db, authed):
    today = local_today()
    _move(db, authed, "stash_in", 100, today)
    _move(db, authed, "take", 50, today)
    _spend(client, authed, 20)
    assert _wallet(db, authed) == D("30.00")
    _spend(client, authed, 40, took_cash=True, take_from="stash")
    assert _wallet(db, authed) == D("30.00")
    assert stash_balance(db, authed.household_id, authed.user_id) == D("60.00")
    assert _spent(db, authed) == D("60.00")


def test_a_withdrawal_and_a_purchase_after_a_recount_the_same_day(client, db, authed):
    _recount(client, authed, 10)
    _move(db, authed, "take", 100, local_today())
    _spend(client, authed, 30)
    assert _wallet(db, authed) == D("80.00")
    assert _spent(db, authed) == D("30.00")


def test_cash_logged_late_for_a_day_before_the_recount_is_inside_it(db, authed):
    _move(db, authed, "take", 100, date(2026, 1, 1))
    _move(db, authed, "still_have", 40, date(2026, 1, 31))
    _cash(db, authed, 60, date(2026, 1, 20))
    assert _wallet(db, authed) == D("40.00")


def test_recount_logs_what_is_missing_as_one_expense(client, db, authed):
    today = local_today()
    _move(db, authed, "take", 100, today)
    _spend(client, authed, 25)
    mv = _recount(client, authed, 70, spend_bucket_id=authed.bucket_id)
    missing = db.query(Transaction).filter(Transaction.amount == D("5")).one()
    assert (missing.payment_method, missing.paid_by) == ("cash", authed.user_id)
    assert mv["transaction_id"] == missing.id
    assert _wallet(db, authed) == D("70.00")
    assert _spent(db, authed) == D("30.00")
    # The next purchase and the next recount start from the count.
    _spend(client, authed, 10)
    assert _wallet(db, authed) == D("60.00")
    _recount(client, authed, 58, spend_bucket_id=authed.bucket_id)
    assert _wallet(db, authed) == D("58.00")
    assert _spent(db, authed) == D("42.00")


def test_recount_reaches_back_past_the_month(client, db, authed):
    _move(db, authed, "take", 100, local_today() - timedelta(days=70))
    _recount(client, authed, 60, spend_bucket_id=authed.bucket_id)
    assert [t.amount for t in db.query(Transaction)] == [D("40")]


@pytest.mark.parametrize("counted", ["100", "130"])
def test_recount_with_nothing_missing_logs_no_expense(client, db, authed, counted):
    _move(db, authed, "take", 100, local_today())
    mv = _recount(client, authed, counted, spend_bucket_id=authed.bucket_id)
    assert mv["transaction_id"] is None
    assert db.query(Transaction).count() == 0
    assert _wallet(db, authed) == D(counted)


def test_recount_without_a_bucket_only_corrects_the_balance(client, db, authed):
    _move(db, authed, "take", 100, local_today())
    _recount(client, authed, 60)
    assert db.query(Transaction).count() == 0
    assert _wallet(db, authed) == D("60.00")


def test_a_recount_expense_can_be_edited_deleted_and_undone(client, db, authed):
    """It is an ordinary expense, not one a take pins to its payer; editing
    or deleting it never moves the counted balance."""
    h = _bearer(authed, authed.user_id)
    _move(db, authed, "take", 100, local_today())
    mv = _recount(client, authed, 60, spend_bucket_id=authed.bucket_id)
    url = f"/api/v1/transactions/{mv['transaction_id']}"
    r = client.put(
        url,
        headers=h,
        json={
            "bucket_id": authed.bucket_id,
            "amount": "35",
            "type": "expense",
            "payment_method": "cash",
            "paid_by": authed.user_id,
            "transaction_date": local_today().isoformat(),
        },
    )
    assert r.status_code == 200, r.text
    assert _wallet(db, authed) == D("60.00")
    assert client.delete(url, headers=h).status_code in (200, 204)
    assert _wallet(db, authed) == D("60.00")
    assert client.delete(f"{URL}/{mv['id']}", headers=h).status_code == 204
    assert _wallet(db, authed) == D("100.00")


def test_wallets_api_shows_the_balance_to_its_owner_only(client, db, authed):
    other = _add_member_user(db, authed.household_id, "flatmate")[0].id
    _move(db, authed, "take", 100, date(2026, 1, 1))
    _move(db, authed, "take", 40, date(2026, 1, 1), user=other)
    _cash(db, authed, 30, date(2026, 2, 1))
    body = client.get(
        "/api/v1/cash/wallets?month=2026-01", headers=_bearer(authed, authed.user_id)
    ).json()
    me, them = (m["wallet"] for m in body["members"])
    assert me == {"balance": 70.0, "taken": 100.0, "put_back": 0.0, "logged": 0.0, "outs": 0.0}
    assert them == {"balance": None, "taken": 40.0, "put_back": None, "logged": 0.0, "outs": 0.0}

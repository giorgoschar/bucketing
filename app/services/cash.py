"""
Cash: a private stash at home, and the wallet each member carries.

Cash moves stash -> wallet -> expense. Taking cash is not spending: only a
logged expense is. A cash expense comes out of its payer's wallet, or straight
out of their stash when they say so.

Movements (:class:`app.models.CashMovement`, kinds :class:`app.models.CashKind`),
each one member's (``user_id``):

* ``stash_in``   cash added to your own stash (saved, received, or an ATM
                 withdrawal kept at home);
* ``take``       cash into your wallet, from a stash (``stash_owner_id``: your
                 own or another member's) or from the bank (an ATM; NULL);
* ``put_back``   cash from your wallet back into your own stash;
* ``still_have`` a recount of your wallet: what was really in it then;
* ``out``        legacy, no longer offered: cash that left the wallet without
                 a logged expense; with a category it counts as spending there;
* ``stash_count`` a recount of your own stash: the owner says what is really
                 there and the row stores the signed correction (counted minus
                 the balance then; negative or zero too). Stash only: never a
                 wallet term, never Insights (:func:`record_stash_count`).

The stash is private::

    stash(owner) = stash_in(owner) - takes from owner's stash + put_back(owner)
                   + stash_count corrections(owner)

Only its owner sees the balance, the stash_ins and put_backs and the stash
history, which includes other members' takes from it ("Bob took €50").
Another member may take from it into their own wallet without seeing the
balance. Their take is never refused, even past what the stash holds: a
refusal would reveal the balance (:func:`require_stash_covers`). The stash
then goes negative and its owner is warned. Their takes stay in the owner's
history even after they delete them. A take from someone else's stash is not
a debt: nothing reaches settle-up. Household owners get no special access;
each member logs and deletes only their own movements.

The wallet is a balance too (:func:`wallet_balance`), its owner's alone::

    wallet = the latest still_have + takes - put_backs - outs - cash expenses,
             counting only what came after that still_have

"After" is a later date, or the same date and entered later: cash logged late
for a day before the recount is inside it. Without a recount everything counts
from the start. ``cash expenses`` are the active ones (``payment_method='cash'``)
credited to the member through :func:`app.services.money.paid_for`: the whole
amount when they paid, their own split for an own-share expense.

A recount can log what is missing as one cash expense
(:func:`recount_and_spend_rest`), linked to the still_have by
``transaction_id``: the count already leaves that cash out, so the expense
never comes out of the wallet again.

The household sees what each member took and logged in a month
(:func:`wallet_summaries`), not the balance.

"I took this from my stash" (:func:`withdraw_and_spend`, or ``took_cash`` on a
cash expense, single payer only) records a ``take`` into the payer's wallet,
from their own stash or the bank, linked to the expense by ``transaction_id``.
A linked pair nets out of the wallet: neither side enters the formula, while
the expense counts like any other and the take still comes out of the stash.
Deleting the expense soft-deletes the take; editing it keeps the take in step.
The take stays its taker's: the expense keeps them as its payer, and only they
may change what it took out of their stash (:func:`sync_linked_take`).

Currency: movements live in the household currency. There is no FX source for
cash, so the routes force ``currency`` to the household default (the API rejects
a different one); cash expenses enter in base currency (``to_base``).
"""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import and_, exists, or_, text
from sqlalchemy.orm import Session, joinedload

from app.core.clock import local_today, utcnow_naive
from app.core.money import ZERO, quantize
from app.models import (
    CashKind,
    CashMovement,
    Household,
    HouseholdMember,
    PaymentMethod,
    Transaction,
    TransactionSplit,
    TransactionType,
)
from app.services.money import paid_for, to_base

STASH_IN = CashKind.stash_in.value
TAKE = CashKind.take.value
PUT_BACK = CashKind.put_back.value
STILL_HAVE = CashKind.still_have.value
OUT = CashKind.out.value
STASH_COUNT = CashKind.stash_count.value

KINDS = tuple(k.value for k in CashKind)
# What can be logged through record_movement; ``out`` is legacy and only ever
# read, a ``stash_count`` goes through record_stash_count (API only).
LOGGABLE = (STASH_IN, TAKE, PUT_BACK, STILL_HAVE)
# The kinds that change a wallet. Never STASH_COUNT.
WALLET_KINDS = (TAKE, PUT_BACK, STILL_HAVE, OUT)

# Where "I took this from my stash" took the cash from.
FROM_STASH = "stash"
FROM_BANK = "bank"
TAKE_SOURCES = (FROM_STASH, FROM_BANK)

# Never says how much is in someone else's stash.
OWN_STASH_SHORT = "Not enough cash in your stash."

# An expense cash was taken for ("I took this from my stash").
TAKE_KEEPS_PAYER = (
    "Cash was taken for this expense, so it stays paid by whoever took it "
    "(or switch it away from cash)."
)
TAKE_AMOUNT_TAKERS = (
    "Cash was taken from a stash for this expense: only the person who "
    "took it can change the amount."
)


# ---------------------------------------------------------------------------
# The stash
# ---------------------------------------------------------------------------


def _stash_rows(owner_id: str):
    """Filter: the movements that make up ``owner_id``'s stash."""
    return or_(
        and_(CashMovement.user_id == owner_id, CashMovement.kind.in_((STASH_IN, PUT_BACK))),
        and_(CashMovement.kind == TAKE, CashMovement.stash_owner_id == owner_id),
        # A recount's amount is already signed.
        and_(CashMovement.user_id == owner_id, CashMovement.kind == STASH_COUNT),
    )


def stash_balance(db: Session, household_id: str, owner_id: str) -> Decimal:
    """What is in ``owner_id``'s stash now (all time, whatever the dates).

    Only ever shown to the owner (see the module docstring).
    """
    rows = db.query(CashMovement.kind, CashMovement.amount).filter(
        CashMovement.household_id == household_id,
        CashMovement.active(),
        _stash_rows(owner_id),
    )
    total = ZERO
    for kind, amount in rows:
        total += -Decimal(amount) if kind == TAKE else Decimal(amount)
    return quantize(total)


def require_stash_covers(
    db: Session,
    household_id: str,
    owner_id: str,
    amount: Decimal,
    actor_id: str,
    *,
    freed: Decimal = ZERO,
) -> None:
    """400 unless ``owner_id``'s stash holds ``amount`` (plus ``freed``: what an
    edited take already had out of it).

    Only checked when ``actor_id`` owns the stash. Someone else's take is never
    refused: accept-or-refuse would let them find the balance by trying
    amounts. Their take may push the stash below zero, which only its owner
    sees (the stash card warns them).
    """
    if actor_id != owner_id:
        return
    if stash_balance(db, household_id, owner_id) + freed < Decimal(amount):
        raise HTTPException(status_code=400, detail=OWN_STASH_SHORT)


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------


def add_movement(
    db: Session,
    household_id: str,
    user_id: str,
    kind: str,
    amount: Decimal,
    currency: str,
    movement_date: date,
    category_id: str | None = None,
    note: str | None = None,
    *,
    stash_owner_id: str | None = None,
    transaction_id: str | None = None,
    commit: bool = True,
    client_id: str | None = None,
) -> CashMovement:
    """Store a cash movement (and commit, unless ``commit=False``).

    Low level: callers check membership, amounts and the stash (see
    :func:`record_movement`). Only a ``take`` has a stash owner and only a
    legacy ``out`` a category.
    """
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {KINDS}")
    mv = CashMovement(
        household_id=household_id,
        user_id=user_id,
        kind=kind,
        stash_owner_id=stash_owner_id if kind == TAKE else None,
        amount=amount,
        currency=currency,
        movement_date=movement_date,
        category_id=(category_id or None) if kind == OUT else None,
        note=(note or "").strip() or None,
        transaction_id=transaction_id,
        client_id=client_id,
    )
    db.add(mv)
    if commit:
        db.commit()
        db.refresh(mv)
    else:
        db.flush()
    return mv


def _member_ids(db: Session, household_id: str) -> list[str]:
    return [
        uid
        for (uid,) in db.query(HouseholdMember.user_id).filter(
            HouseholdMember.household_id == household_id
        )
    ]


def record_movement(
    db: Session,
    *,
    household_id: str,
    actor_id: str,
    kind: str,
    amount: Decimal,
    currency: str,
    when: date,
    note: str | None = None,
    stash_owner_id: str | None = None,
    client_id: str | None = None,
) -> CashMovement:
    """Log one of the actor's own movements (the cash page and the API).

    A ``take`` from a stash (``stash_owner_id``, any member's) needs the stash
    to hold the amount. Raises HTTPException 400 for a kind that cannot be
    logged, a stash outside the household or a take bigger than its stash.
    """
    if kind not in LOGGABLE:
        raise HTTPException(status_code=400, detail=f"Kind must be one of: {', '.join(LOGGABLE)}.")
    owner = stash_owner_id if kind == TAKE else None
    if owner:
        if owner not in _member_ids(db, household_id):
            raise HTTPException(status_code=400, detail="That stash is not in this household.")
        require_stash_covers(db, household_id, owner, amount, actor_id)
    return add_movement(
        db,
        household_id,
        actor_id,
        kind,
        amount,
        currency,
        when,
        note=note,
        stash_owner_id=owner,
        client_id=client_id,
    )


def record_stash_count(
    db: Session,
    *,
    household_id: str,
    actor_id: str,
    counted: Decimal,
    when: date,
    note: str | None,
    currency: str | None = None,
    client_id: str | None = None,
) -> CashMovement:
    """Recount the actor's own stash: they counted ``counted`` (>= 0).

    Stores one ``stash_count`` row with the signed correction ``counted -
    stash_balance`` worked out now, in the same database transaction as the
    insert, so the balance afterwards is what was counted. A correction of 0
    is still stored ("counted, it matched"). ``currency`` defaults to the
    household's.
    """
    if Decimal(counted) < 0:
        raise HTTPException(status_code=400, detail="Count can't be negative")
    if currency is None:
        currency = db.get(Household, household_id).default_currency
    correction = quantize(Decimal(counted) - stash_balance(db, household_id, actor_id))
    return add_movement(
        db,
        household_id,
        actor_id,
        STASH_COUNT,
        correction,
        currency,
        when,
        note=note,
        client_id=client_id,
    )


REPLAY_WINDOW = timedelta(hours=24)


def lock_actor_cash(db: Session, actor_id: str) -> None:
    """Serialise one member's cash saves until the current database
    transaction ends: a Postgres advisory lock keyed on the member (their
    stash rows and wallet), so two recounts, or a save and its retry, never
    read the same balance or both miss each other's ``client_id``. A row
    lock could not stop a concurrent insert. SQLite serialises writes on its
    own, so there it does nothing."""
    if db.get_bind().dialect.name == "postgresql":
        db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
            {"k": f"cash:{actor_id}"},
        )


def find_movement_replay(db: Session, household_id: str, client_id: str) -> CashMovement | None:
    """The household's movement saved with ``client_id`` in the last 24 h
    (deleted ones too: a replay never makes a deleted save again)."""
    since = utcnow_naive() - REPLAY_WINDOW
    return (
        db.query(CashMovement)
        .filter(
            CashMovement.household_id == household_id,
            CashMovement.client_id == client_id,
            CashMovement.created_at >= since,
        )
        .order_by(CashMovement.created_at)
        .first()
    )


def delete_movement(db: Session, movement: CashMovement) -> None:
    """Soft delete: the row stays, it just stops counting."""
    movement.deleted_at = utcnow_naive()
    db.commit()


def delete_own_movement(db: Session, household_id: str, actor_id: str, movement_id: str) -> None:
    """Delete one of the actor's movements (the cash page and the API).

    404 for a movement the actor may not see, 403 for one they may see but
    is not theirs (another member's take from their stash), 400 when deleting
    an addition would leave their stash below zero. A recount counts as an
    addition when its correction was positive; deleting a negative (or zero)
    one only raises the stash, so it is always allowed.
    """
    mv = (
        db.query(CashMovement)
        .filter(
            CashMovement.id == movement_id,
            CashMovement.household_id == household_id,
            CashMovement.active(),
            _visible_to(actor_id),
        )
        .first()
    )
    if not mv:
        raise HTTPException(status_code=404, detail="Cash movement not found")
    if mv.user_id != actor_id:
        raise HTTPException(status_code=403, detail="You can only delete your own cash movements.")
    if (
        mv.kind in (STASH_IN, PUT_BACK, STASH_COUNT)
        and mv.amount > 0
        and stash_balance(db, household_id, actor_id) < mv.amount
    ):
        raise HTTPException(status_code=400, detail="That would leave your stash below zero.")
    delete_movement(db, mv)


# ---------------------------------------------------------------------------
# "I took this from my stash": a take linked to its cash expense
# ---------------------------------------------------------------------------


def _linked(db: Session, txn_id: str):
    # A take only: a recount's link (recount_and_spend_rest) pins nothing.
    return db.query(CashMovement).filter(
        CashMovement.kind == TAKE,
        CashMovement.transaction_id == txn_id,
        CashMovement.active(),
    )


def has_linked_take(db: Session, txn_id: str) -> bool:
    return db.query(_linked(db, txn_id).exists()).scalar()


def link_take(
    db: Session,
    txn: Transaction,
    taker_id: str,
    source: str,
    currency: str,
) -> CashMovement:
    """Record the take a cash expense was paid with, into ``taker_id``'s
    wallet from their stash (``source`` "stash") or the bank. Does not commit.
    """
    amount = quantize(to_base(txn.amount, txn.exchange_rate))
    owner = taker_id if source == FROM_STASH else None
    if owner:
        require_stash_covers(db, txn.household_id, owner, amount, taker_id)
    return add_movement(
        db,
        txn.household_id,
        taker_id,
        TAKE,
        amount,
        currency,
        txn.transaction_date,
        note="Taken for an expense",
        stash_owner_id=owner,
        transaction_id=txn.id,
        commit=False,
    )


def linked_taker(db: Session, txn_id: str) -> str | None:
    """Whose wallet the cash for an expense was taken into (None: no take)."""
    mv = _linked(db, txn_id).first()
    return mv.user_id if mv else None


def sync_linked_take(db: Session, txn: Transaction, actor_id: str) -> None:
    """Keep a linked take in step with its expense. Does not commit.

    A deleted expense, or one no longer paid in cash, drops the take (soft
    delete); otherwise the take follows the expense's base amount and date,
    as long as its stash still covers a bigger amount (400 otherwise, see
    :func:`require_stash_covers`).

    The take stays its taker's: the expense keeps them as its payer (400,
    :data:`TAKE_KEEPS_PAYER`), and only they may change what it took out of
    their stash (403 whatever the amount, so nobody else can move or probe
    the balance).
    """
    rows = _linked(db, txn.id).all()
    if not rows:
        return
    still_cash = (
        txn.deleted_at is None
        and txn.type == TransactionType.expense
        and txn.payment_method == PaymentMethod.cash.value
    )
    for mv in rows:
        if not still_cash:
            mv.deleted_at = utcnow_naive()
            continue
        if txn.paid_by != mv.user_id:
            raise HTTPException(status_code=400, detail=TAKE_KEEPS_PAYER)
        amount = quantize(to_base(txn.amount, txn.exchange_rate))
        if mv.stash_owner_id and amount != mv.amount and actor_id != mv.stash_owner_id:
            raise HTTPException(status_code=403, detail=TAKE_AMOUNT_TAKERS)
        if mv.stash_owner_id and amount > mv.amount:
            require_stash_covers(
                db, txn.household_id, mv.stash_owner_id, amount, actor_id, freed=Decimal(mv.amount)
            )
        mv.amount = amount
        mv.movement_date = txn.transaction_date


def withdraw_and_spend(
    db: Session,
    *,
    user,
    household_id: str,
    bucket,
    amount,
    source: str = FROM_STASH,
    when: date | None = None,
    category_id: str | None = None,
    notes: str | None = None,
    merchant: str | None = None,
    currency: str | None = None,
    client_id: str | None = None,
) -> Transaction:
    """Take cash for one purchase in one step.

    Creates the cash expense (paid by ``user``) and the matching ``take``
    into their wallet from their stash or the bank (``source``), linked, in
    one database transaction. Validation is the expense's
    (``TransactionCreate``); raises ``ValidationError`` / ``HTTPException``
    like :func:`app.services.transactions.create_transaction`.
    """
    from app.schemas import TransactionCreate
    from app.services.transactions import create_transaction

    data = TransactionCreate(
        bucket_id=bucket.id,
        amount=amount,
        currency=currency or "EUR",
        type=TransactionType.expense,
        paid_by=user.id,
        category_id=category_id,
        notes=notes,
        merchant=merchant,
        transaction_date=when,
        payment_method=PaymentMethod.cash.value,
        took_cash=True,
        take_from=source,
        # The expense's own idempotency key: a replay raises
        # DuplicateTransaction instead of making a second expense.
        client_id=client_id,
    )
    return create_transaction(db, household_id=household_id, bucket=bucket, user=user, data=data)


def recount_and_spend_rest(
    db: Session,
    *,
    user,
    household_id: str,
    bucket,
    counted: Decimal,
    when: date,
    category_id: str | None = None,
    note: str | None = None,
    currency: str,
    client_id: str | None = None,
) -> CashMovement:
    """Recount the wallet and log what is missing as one cash expense (none
    when nothing is), in one database transaction. The expense is linked to
    the still_have, which already leaves that cash out of the wallet."""
    from app.schemas import TransactionCreate
    from app.services.transactions import create_transaction

    missing = wallet_balance(db, household_id, user.id, as_of=when) - Decimal(counted)
    mv = add_movement(
        db,
        household_id,
        user.id,
        STILL_HAVE,
        counted,
        currency,
        when,
        note=note,
        client_id=client_id,
        commit=False,
    )
    if missing <= 0:
        db.commit()
        return mv
    data = TransactionCreate(
        bucket_id=bucket.id,
        amount=missing,
        currency=currency,
        type=TransactionType.expense,
        paid_by=user.id,
        category_id=category_id,
        notes=note or "Cash spent, not logged (wallet recount)",
        transaction_date=when,
        payment_method=PaymentMethod.cash.value,
    )
    create_transaction(
        db, household_id=household_id, bucket=bucket, user=user, data=data, recount=mv
    )  # links and commits both
    return mv


# ---------------------------------------------------------------------------
# Reading movements: each member sees their own, plus takes from their stash
# ---------------------------------------------------------------------------


def _visible_to(viewer_id: str):
    """Filter: the viewer's own movements and other members' takes from
    the viewer's stash. Nothing of anyone else's stash, ever."""
    return or_(
        CashMovement.user_id == viewer_id,
        and_(CashMovement.kind == TAKE, CashMovement.stash_owner_id == viewer_id),
    )


def list_movements(
    db: Session,
    household_id: str,
    viewer_id: str,
    *,
    member_id: str | None = None,
    start: date | None = None,
    end: date | None = None,
    limit: int = 100,
) -> list[CashMovement]:
    """Movements ``viewer_id`` may see, newest first (see :func:`_visible_to`);
    ``member_id`` narrows them to that member's. Active ones, plus other
    members' deleted takes from the viewer's stash, so a take can't vanish
    from the stash owner's history by being deleted (``deleted_at`` is set)."""
    q = db.query(CashMovement).filter(
        CashMovement.household_id == household_id,
        or_(
            CashMovement.active(),
            and_(
                CashMovement.kind == TAKE,
                CashMovement.stash_owner_id == viewer_id,
                CashMovement.user_id != viewer_id,
            ),
        ),
        _visible_to(viewer_id),
    )
    if member_id:
        q = q.filter(CashMovement.user_id == member_id)
    if start:
        q = q.filter(CashMovement.movement_date >= start)
    if end:
        q = q.filter(CashMovement.movement_date <= end)
    return (
        q.order_by(CashMovement.movement_date.desc(), CashMovement.created_at.desc())
        .limit(limit)
        .all()
    )


# ---------------------------------------------------------------------------
# The wallet
# ---------------------------------------------------------------------------


def _wallet_movements(db: Session, household_id: str, member_ids: list[str]):
    """Active wallet movements, without the takes linked to an expense: such
    a pair passes through the wallet and neither side enters its maths."""
    return db.query(CashMovement).filter(
        CashMovement.household_id == household_id,
        CashMovement.active(),
        CashMovement.user_id.in_(member_ids),
        CashMovement.kind.in_(WALLET_KINDS),
        or_(CashMovement.kind != TAKE, CashMovement.transaction_id.is_(None)),
    )


def _wallet_expenses(db: Session, household_id: str, member_ids: list[str]):
    """Active cash expenses credited to any of the members, without those a
    linked take paid for."""
    linked = exists().where(
        CashMovement.transaction_id == Transaction.id,
        CashMovement.kind == TAKE,
        CashMovement.active(),
    )
    return (
        db.query(Transaction)
        .filter(
            Transaction.household_id == household_id,
            Transaction.active(),
            Transaction.type == TransactionType.expense,
            Transaction.payment_method == PaymentMethod.cash.value,
            ~linked,
            or_(
                Transaction.paid_by.in_(member_ids),
                Transaction.splits.any(TransactionSplit.user_id.in_(member_ids)),
            ),
        )
        .options(joinedload(Transaction.splits))
    )


# Sort key for rows without a created_at (naive UTC, like the column).
_NEVER = datetime.combine(date.min, datetime.min.time())


def wallet_balance(
    db: Session, household_id: str, member_id: str, as_of: date | None = None
) -> Decimal:
    """What is in the member's wallet now, or at the end of ``as_of``: the
    latest recount and everything after it (see the module docstring). Below 0
    when more was logged than was ever taken. Only ever shown to the member.
    """
    movements = _wallet_movements(db, household_id, [member_id])
    expenses = _wallet_expenses(db, household_id, [member_id])
    if as_of:
        movements = movements.filter(CashMovement.movement_date <= as_of)
        expenses = expenses.filter(Transaction.transaction_date <= as_of)
    rows = movements.all()

    def when(m: CashMovement):
        return (m.movement_date, m.created_at or _NEVER)

    mark = max((m for m in rows if m.kind == STILL_HAVE), key=when, default=None)
    total = Decimal(mark.amount) if mark else ZERO
    for m in rows:
        if m.kind != STILL_HAVE and (mark is None or when(m) > when(mark)):
            total += Decimal(m.amount) if m.kind == TAKE else -Decimal(m.amount)
    # What a recount logged is already missing from its count.
    counted = {m.transaction_id for m in rows if m.kind == STILL_HAVE and m.transaction_id}
    for t in expenses:
        after = mark is None or (t.transaction_date, t.created_at or _NEVER) > when(mark)
        if after and t.id not in counted:
            total -= paid_for(t).get(member_id, ZERO)
    return quantize(total)


def wallet_summaries(
    db: Session,
    household_id: str,
    member_ids: list[str],
    start: date | None,
    end: date | None,
    *,
    viewer_id: str | None = None,
) -> dict[str, dict]:
    """What each member took and logged in [start, end], plus the viewer's
    own wallet ``balance`` now (None for anyone else).

    Household-visible, except that a put back is stash activity: for anyone
    but the member themselves (``viewer_id``) ``taken`` is net of it (floored
    at 0) and ``put_back`` is left out.
    """
    movements = _wallet_movements(db, household_id, member_ids)
    expenses = _wallet_expenses(db, household_id, member_ids)
    if start:
        movements = movements.filter(CashMovement.movement_date >= start)
        expenses = expenses.filter(Transaction.transaction_date >= start)
    if end:
        movements = movements.filter(CashMovement.movement_date <= end)
        expenses = expenses.filter(Transaction.transaction_date <= end)
    result = {
        uid: {"balance": None, "taken": ZERO, "put_back": ZERO, "logged": ZERO, "outs": ZERO}
        for uid in member_ids
    }
    term = {TAKE: "taken", PUT_BACK: "put_back", OUT: "outs"}
    for m in movements:
        if m.kind in term:
            result[m.user_id][term[m.kind]] += Decimal(m.amount)
    for t in expenses:
        for uid, amount in paid_for(t).items():
            if uid in result:
                result[uid]["logged"] += amount
    for uid, sums in result.items():
        if uid == viewer_id:
            sums["balance"] = wallet_balance(db, household_id, uid)
        else:
            # Floored: below 0 it would be the put back itself.
            sums["taken"] = max(sums["taken"] - sums.pop("put_back"), ZERO)
        for k, v in sums.items():
            sums[k] = None if v is None else quantize(v)
    return result


def wallet_summary(
    db: Session,
    household_id: str,
    member_id: str,
    start: date | None,
    end: date | None,
    *,
    viewer_id: str | None = None,
) -> dict:
    """One member's :func:`wallet_summaries` entry."""
    return wallet_summaries(db, household_id, [member_id], start, end, viewer_id=viewer_id)[
        member_id
    ]


# ---------------------------------------------------------------------------
# Insights: labelled legacy outs as spending
# ---------------------------------------------------------------------------


@dataclass
class CashSpend:
    """Cash spending that is not a logged expense, for one period and scope:
    the labelled legacy ``out`` movements, as (date, category_id, amount)."""

    outs: list = field(default_factory=list)

    @property
    def total(self) -> Decimal:
        return quantize(sum((a for _d, _c, a in self.outs), ZERO))

    def _by(self, key) -> dict:
        totals: dict = defaultdict(Decimal)
        for d, cid, a in self.outs:
            totals[key(d, cid)] += a
        return dict(totals)

    def by_month(self) -> dict:
        return self._by(lambda d, _cid: (d.year, d.month))

    def by_category(self) -> dict:
        return self._by(lambda _d, cid: cid)

    def by_category_month(self) -> dict:
        return self._by(lambda d, cid: (cid, d.year, d.month))


def cash_scope(db: Session, household_id: str, person: str | None) -> list[str]:
    """The members whose cash an insights view includes: everyone, or the
    Person filter's member."""
    return [person] if person else _member_ids(db, household_id)


def cash_spending(
    db: Session,
    household_id: str,
    start: date | None,
    end: date | None,
    scope: list[str],
    *,
    category_ids: list | None = None,
) -> CashSpend:
    """Labelled legacy outs of the members in ``scope`` in [start, end], only
    for ``category_ids`` when given. Cash in a wallet is not spending."""
    if not scope:
        return CashSpend()
    q = _wallet_movements(db, household_id, scope).filter(
        CashMovement.kind == OUT, CashMovement.category_id.is_not(None)
    )
    if start:
        q = q.filter(CashMovement.movement_date >= start)
    if end:
        q = q.filter(CashMovement.movement_date <= end)
    if category_ids:
        q = q.filter(CashMovement.category_id.in_(category_ids))
    return CashSpend(outs=[(m.movement_date, m.category_id, Decimal(m.amount)) for m in q])


# ---------------------------------------------------------------------------
# Misc
# ---------------------------------------------------------------------------


def parse_month(raw: str | None) -> tuple[date, date, str]:
    """``YYYY-MM`` (default: the current local month) -> (first day, last day, normalised)."""
    from calendar import monthrange

    if raw:
        try:
            y, m = (int(p) for p in raw.split("-"))
            first = date(y, m, 1)
        except (ValueError, TypeError):
            raise ValueError("Month must be YYYY-MM.") from None
    else:
        today = local_today()
        first = today.replace(day=1)
    last = first.replace(day=monthrange(first.year, first.month)[1])
    return first, last, first.strftime("%Y-%m")

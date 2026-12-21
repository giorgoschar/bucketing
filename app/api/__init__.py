"""
/api/v1 — JSON REST API for mobile and external clients.
All routes use JWT Bearer auth (see app/api_auth.py).
The existing HTML routes are completely untouched.
"""

from fastapi import APIRouter

from app.api import (
    auth,
    bills,
    buckets,
    bulk,
    cash,
    category_rules,
    dashboard,
    households,
    income,
    ingest,
    insights,
    matches,
    notification_prefs,
    notifications,
    personal_tokens,
    plan,
    recurring,
    search,
    security,
    settings,
    stock,
    transactions,
)
from app.core.config import settings as config

router = APIRouter(prefix="/api/v1")

router.include_router(auth.router)
router.include_router(dashboard.router)
router.include_router(bulk.router)  # before transactions: /transactions/bulk is not a txn id
router.include_router(transactions.router)
router.include_router(buckets.router)
# Household-wide settle up (defined alongside buckets, mounted at /settlement)
router.include_router(buckets._household_router)
router.include_router(bills.router)
router.include_router(cash.router)
router.include_router(income.router)
router.include_router(ingest.router)
router.include_router(insights.router)
router.include_router(notifications.router)
router.include_router(personal_tokens.router)
router.include_router(settings.router)
router.include_router(households.invites)
router.include_router(households.admin)
# 2d §7.4: owned here, consumed by 2b's composer.
router.include_router(category_rules.router)
router.include_router(category_rules.suggestion_router)
# 2d §7.5: 2FA set up, on and off from the new app.
router.include_router(security.router)
router.include_router(notification_prefs.router)
if config.pantry_enabled:
    router.include_router(stock.router)
    router.include_router(stock.products_router)

# Planning (spec §6.3)
router.include_router(recurring.router)
router.include_router(matches.router)
router.include_router(plan.router)
router.include_router(search.router)

"""Background mailbox sync.

There is no Celery beat in this stack, so, like the planner's sweep, one task
re-arms itself. Opening the mail page or restarting the worker revives it.
"""

import logging

from celery.signals import worker_ready
from sqlalchemy import select

from app.core.database import AsyncSessionLocal, SyncSessionLocal
from app.core.notifications import sync_redis_client
from app.core.scheduler import celery_app
from app.core.security import redis_client
from app.core.worker_loop import run_async
from app.modules.mail import services
from app.modules.mail.models import MailAccount

logger = logging.getLogger(__name__)

PERIOD_SECONDS = 300
# Letters taken per folder in one pass; the next pass takes what is left.
BATCH_LIMIT = 100
ARMED_KEY = "mail:sync:armed"
ARMED_TTL_SECONDS = PERIOD_SECONDS * 3
# One pass per window, whoever runs it, so a second loop dies out. Shorter than
# the period, so the one live loop always finds the window open.
PASS_KEY = "mail:sync:pass"
PASS_WINDOW_SECONDS = PERIOD_SECONDS - 30
# Held while one mailbox is being read, by the button or by the loop.
LOCK_TTL_SECONDS = 900


def lock_key(account_id: int) -> str:
    return f"mail:sync:account:{account_id}"


async def ensure_sync_armed() -> None:
    """Start the loop unless it is running. Never raises."""
    try:
        if await redis_client.set(ARMED_KEY, "1", ex=ARMED_TTL_SECONDS, nx=True):
            sync_all_accounts.apply_async(countdown=5)
    except Exception:
        logger.warning("mail sync could not be armed", exc_info=True)


async def _sync(account_id: int) -> dict | None:
    async with AsyncSessionLocal() as db:
        account = await db.get(MailAccount, account_id)
        if account is None or not account.is_active:
            return None
        return await services.sync_account(db, account.user_id, account, limit=BATCH_LIMIT)


def _sync_active_accounts() -> int:
    with SyncSessionLocal() as session:
        account_ids = list(
            session.execute(select(MailAccount.id).where(MailAccount.is_active.is_(True))).scalars()
        )
    redis = sync_redis_client()
    created = 0
    for account_id in account_ids:
        if not redis.set(lock_key(account_id), "1", ex=LOCK_TTL_SECONDS, nx=True):
            continue
        try:
            result = run_async(_sync(account_id))
            created += result["created"] if result else 0
        except Exception as exc:
            # One unreachable server must not keep the others from syncing.
            logger.warning("mail account %s did not sync: %s", account_id, exc)
        finally:
            redis.delete(lock_key(account_id))
    return created


@celery_app.task(name="mail.sync_all_accounts", ignore_result=True, max_retries=0)
def sync_all_accounts() -> None:
    redis = sync_redis_client()
    if not redis.set(PASS_KEY, "1", ex=PASS_WINDOW_SECONDS, nx=True):
        return
    redis.set(ARMED_KEY, "1", ex=ARMED_TTL_SECONDS)
    try:
        created = _sync_active_accounts()
        if created:
            logger.info("mail sync stored %d new letters", created)
    except Exception:
        logger.exception("mail sync pass failed")
    redis.set(ARMED_KEY, "1", ex=ARMED_TTL_SECONDS)
    sync_all_accounts.apply_async(countdown=PERIOD_SECONDS)


@worker_ready.connect(weak=False)
def arm_sync_on_worker_ready(**kwargs) -> None:
    try:
        if sync_redis_client().set(ARMED_KEY, "1", ex=ARMED_TTL_SECONDS, nx=True):
            sync_all_accounts.apply_async(countdown=60)
    except Exception:
        logger.warning("mail sync could not be armed on worker ready", exc_info=True)

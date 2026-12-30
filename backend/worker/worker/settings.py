import os

from arq import cron
from arq.connections import RedisSettings

from app.observability import logs as obs_logs
from worker.alert_job import check_alerts
from worker.crawl_job import crawl_source
from worker.document_purge_job import purge_deleted_documents
from worker.ingest_job import ingest_document
from worker.purge_job import close_idle_conversations, purge_expired

# OPS-01. arq configures logging from its CLI before any of our code runs, so a
# `configure()` in `on_startup` would leave the worker's own banner — the first lines
# it writes — as plain text beside our JSON. `--custom-log-dict` is called at exactly
# that moment, and it needs a dict, not a function (see the worker Dockerfile CMD).
LOG_CONFIG = obs_logs.dict_config()


async def ping(ctx: dict) -> str:
    return "pong"


class WorkerSettings:
    functions = [
        ping, ingest_document, crawl_source, purge_expired, close_idle_conversations,
        check_alerts, purge_deleted_documents,
    ]
    redis_settings = RedisSettings.from_dsn(
        os.environ.get("REDIS_URL", "redis://redis:6379/0")
    )
    # Retry with backoff rather than dropping work (KNOW-09 / ARCHITECTURE 20.4).
    max_tries = 5
    job_timeout = 900
    # Retention runs daily rather than continuously: the window is measured in days, so
    # a tighter schedule would only add load. `unique=True` stops overlapping runs if one
    # ever takes longer than a day.
    # OPS-04. Every minute, because a five-minute error-rate window has to be sampled
    # often enough to notice a spike inside it and the queue backlog has a five-minute
    # sustain condition. `unique=True` keeps it one evaluation per tick when §20.1's
    # second worker process is running. The sweep is not a compose service: everything it
    # needs is already in this image (HALT-09's measurement), and a container per loop
    # would be a new supply-chain surface for one query a minute.
    cron_jobs = [
        cron(purge_expired, hour=3, minute=15, unique=True),
        # M10 / KNOW-11. Same daily cadence as the retention purge: the window is 30
        # days, so a tighter schedule would add nothing.
        cron(purge_deleted_documents, hour=3, minute=45, unique=True),
        # Every five minutes: the idle timeout is 30 minutes, so a tighter schedule
        # would add no correctness and a daily one would leave an abandoned
        # conversation `active` for up to a day.
        cron(
            close_idle_conversations,
            minute={0, 5, 10, 15, 20, 25, 30, 35, 40, 45, 50, 55},
            unique=True,
        ),
        cron(check_alerts, second=0, unique=True),
    ]

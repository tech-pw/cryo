#!/usr/bin/env python3
"""Cryo CLI - Entry points for maintenance daemons.

Usage:
    cryo governor [--wave-interval SECS]
    cryo worker [--poll-interval SECS]
    cryo scheduler [--check-interval SECS]
    cryo scanner [--poll-interval SECS]
    cryo serve  # runs governor, worker, scheduler, and scanner queue consumer
    cryo purge-removed-tables [--older-than-days N] [--limit N] [--apply]
"""

from __future__ import annotations

import argparse
import logging
import signal
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime
from threading import Event, Thread
from typing import Any, NoReturn

from cryo.config import get_settings
from cryo.observability.logging import configure_logging
from cryo.observability.tracing import init_tracing, shutdown_tracing

settings = get_settings()
configure_logging(
    level="DEBUG" if settings.environment == "dev" else "INFO",
    json_format=settings.environment in {"staging", "prod"},
    environment=settings.environment,
)
logger = logging.getLogger("cryo")


def create_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cryo",
        description="Cryo Iceberg Maintenance Platform CLI",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    # Governor command
    gov_parser = subparsers.add_parser("governor", help="Run the admission governor")
    gov_parser.add_argument(
        "--wave-interval",
        type=int,
        default=30,
        help="Seconds between admission waves (default: 30)",
    )

    # Worker command
    worker_parser = subparsers.add_parser("worker", help="Run a maintenance worker")
    worker_parser.add_argument(
        "--poll-interval",
        type=int,
        default=5,
        help="Seconds between job polls (default: 5)",
    )

    # Scheduler command
    sched_parser = subparsers.add_parser("scheduler", help="Run the cron scheduler")
    sched_parser.add_argument(
        "--check-interval",
        type=int,
        default=60,
        help="Seconds between schedule checks (default: 60)",
    )

    scanner_parser = subparsers.add_parser(
        "scanner",
        help="Run the ad-hoc scan queue consumer",
    )
    scanner_parser.add_argument(
        "--poll-interval",
        type=int,
        default=5,
        help="Seconds between scan queue polls (default: 5)",
    )

    # Serve command (all-in-one)
    serve_parser = subparsers.add_parser(
        "serve",
        help="Run governor, worker, scheduler, and scanner queue consumer",
    )
    serve_parser.add_argument("--wave-interval", type=int, default=30)
    serve_parser.add_argument("--poll-interval", type=int, default=5)
    serve_parser.add_argument("--check-interval", type=int, default=60)

    events_parser = subparsers.add_parser("events", help="Run event watcher + consumer loop")
    events_parser.add_argument(
        "--poll-interval",
        type=int,
        default=5,
        help="Seconds between snapshot polls (default: 5)",
    )

    # Analysis command (recovery plan §2/§3, 2026-09-20): bounded one-shot K8s Job entrypoint,
    # NOT a daemon -- claims one AnalysisTask batch and exits, unlike every other subcommand
    # above which runs an indefinite loop. See cryo/analysis/runner.py for the full rationale.
    rotate_parser = subparsers.add_parser(
        "rotate-secret-key",
        help="Re-encrypt stored secrets with CRYO_SECRET_KEY (reads CRYO_SECRET_KEY_PREVIOUS)",
    )
    rotate_parser.add_argument(
        "--apply", action="store_true", help="Write changes. Without it, only count them."
    )

    purge_parser = subparsers.add_parser(
        "purge-removed-tables",
        help="Hard-delete tables removed from the catalog longer ago than the retention window",
    )
    purge_parser.add_argument(
        "--older-than-days",
        type=int,
        default=None,
        help="Retention window in days (default: CRYO_REMOVED_TABLE_PURGE_AFTER_DAYS)",
    )
    purge_parser.add_argument(
        "--limit", type=int, default=500, help="Maximum tables to delete (default: 500)"
    )
    purge_parser.add_argument(
        "--apply", action="store_true", help="Delete. Without it, only list what would go."
    )

    analysis_parser = subparsers.add_parser(
        "analysis",
        help="Run one bounded batch of a durable analysis task, then exit (K8s Job entrypoint)",
    )
    analysis_parser.add_argument(
        "task_type",
        choices=["benefit_score_sweep"],
        help="Which analysis task type to claim and process",
    )

    return parser


class DaemonRunner:
    """Base class for daemon loops with graceful shutdown.

    run() deliberately swallows every tick exception (a daemon that exits on one bad tick
    would be worse than one that logs and retries) -- but that means a daemon stuck
    failing every tick forever (e.g. a stale pooled connection throwing on every call)
    looks identical to a healthy one from the outside: the process stays alive, _stop
    never gets set. Confirmed live twice, 2026-10 (cryo-governor): a stale Redis
    connection after a CoreDNS blip failed every tick with the same
    "Temporary failure in name resolution" for the rest of the pod's life, with no probe
    wired to notice -- it took a human spotting zero admissions and manually restarting
    the pod, both times. consecutive_tick_failures lets a caller's readiness_check (see
    _run_with_signal) report unhealthy after N in a row, so Kubernetes can restart the
    pod itself instead of waiting for someone to notice.
    """

    def __init__(self, name: str, interval: int) -> None:
        self.name = name
        self.interval = interval
        self._stop = Event()
        self._logger = logging.getLogger(f"cryo.{name}")
        self.consecutive_tick_failures = 0
        # time.monotonic() when the tick now running began; None between ticks. Lets the
        # health check tell a loop that is hung inside one tick (a socket read on a dead
        # connection, a lock that never frees) from one that is merely idle between ticks --
        # see tick_stalled() and _run_with_signal's readiness check.
        self.tick_started_at: float | None = None
        # time.monotonic() of the last heartbeat() inside the running tick. A tick that
        # works through many items (a scanner-worker chunk of thousands of tables) calls
        # heartbeat() per item, so the stall check measures time without progress rather
        # than tick length. A plain float store, so worker threads may call it.
        self.last_heartbeat_at: float | None = None

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        self._logger.info("Starting %s (interval=%ds)", self.name, self.interval)
        while not self._stop.is_set():
            self.last_heartbeat_at = None
            self.tick_started_at = time.monotonic()
            try:
                self._tick()
                self.consecutive_tick_failures = 0
            except Exception:
                self.consecutive_tick_failures += 1
                self._logger.exception(
                    "Error in %s tick (%d consecutive)",
                    self.name,
                    self.consecutive_tick_failures,
                )
            finally:
                self.tick_started_at = None
            self._stop.wait(self.interval)
        self._logger.info("Stopped %s", self.name)

    def _tick(self) -> None:
        raise NotImplementedError

    def heartbeat(self) -> None:
        """Record progress inside the running tick; resets the tick's stall clock."""
        self.last_heartbeat_at = time.monotonic()

    def tick_stalled(self, stall_after_seconds: int, *, now: float | None = None) -> bool:
        """True when a tick has run longer than stall_after_seconds since it started or its
        last heartbeat(), whichever is later (0 = never)."""
        started = self.tick_started_at
        if stall_after_seconds <= 0 or started is None:
            return False
        beat = self.last_heartbeat_at
        last_progress = started if beat is None else max(started, beat)
        return ((time.monotonic() if now is None else now) - last_progress) > stall_after_seconds


class BenefitScoreUpdaterRunner(DaemonRunner):
    """Runs periodic AutoComp benefit score refreshes."""

    def __init__(self, interval: int | None = None) -> None:
        settings_interval = get_settings().benefit_score_update_interval_hours * 3600
        super().__init__(
            "benefit-score-updater",
            interval or settings_interval,
        )

    def _tick(self) -> None:
        if get_settings().benefit_score_sweep_via_k8s_jobs:
            self._tick_via_k8s_job()
            return

        from cryo.scheduler.benefit_score_updater import run_benefit_score_update

        partitions_updated = run_benefit_score_update()
        if partitions_updated:
            self._logger.info(
                "Updated benefit scores for %s partitions",
                partitions_updated,
            )

    def _tick_via_k8s_job(self) -> None:
        """Recovery plan §2: dispatch a bounded K8s Job instead of running the sweep in this
        scheduler process. This coordinator tick only ensures a due task exists and that a Job
        is out to work it -- it never itself loops over the fleet, so it cannot reproduce the
        OOM this whole mechanism replaces. If Job dispatch isn't available (e.g. running
        somewhere without in-cluster k8s credentials), logs and defers to the next tick rather
        than silently falling back to the in-process sweep, which would defeat the point of
        enabling this flag at all."""
        from cryo.analysis.dispatch import dispatch_analysis_job, k8s_dispatch_available
        from cryo.db.repositories.analysis_tasks import ensure_task_due, get_active_task
        from cryo.db.session import SessionLocal

        task_type = "benefit_score_sweep"
        now = datetime.now(UTC)
        with SessionLocal() as session:
            active = get_active_task(session, task_type=task_type, scope="fleet")
            if active is not None and active.external_job_ref and active.lease_until:
                lease_until = (
                    active.lease_until
                    if active.lease_until.tzinfo
                    else active.lease_until.replace(tzinfo=UTC)
                )
                if lease_until > now:
                    # A Job is out and its lease hasn't expired -- claim_due_task on the runner
                    # side would refuse a second claim anyway (see its own docstring), but
                    # checking here avoids creating a redundant Job pod every tick while one is
                    # already legitimately running. Once the lease expires (crashed Job, no
                    # heartbeat), this falls through and a fresh Job is dispatched -- the new
                    # Job's claim_due_task call will correctly reclaim the expired lease.
                    self._logger.debug(
                        "benefit_score_sweep task %s already has an outstanding Job (%s, "
                        "lease valid until %s); skipping dispatch this tick.",
                        active.id,
                        active.external_job_ref,
                        lease_until,
                    )
                    return
            task = active or ensure_task_due(session, task_type=task_type, scope="fleet")

            if not k8s_dispatch_available():
                self._logger.warning(
                    "benefit_score_sweep task %s is due but k8s Job dispatch is unavailable "
                    "(not running in-cluster, or kubernetes client missing) -- will retry "
                    "next tick rather than fall back to the in-process sweep.",
                    task.id,
                )
                return

            result = dispatch_analysis_job(task_type)
            if not result.ok:
                self._logger.error(
                    "Failed to dispatch analysis Job for benefit_score_sweep task %s: %s",
                    task.id,
                    result.error,
                )
                return

            task.external_job_ref = result.job_name
            session.commit()
            self._logger.info(
                "Dispatched analysis Job %s for benefit_score_sweep task %s",
                result.job_name,
                task.id,
            )


class EvolvingCatalogCleanupRunner(DaemonRunner):
    """Periodically deactivates orphaned '*_evolving' catalog entries.

    See deactivate_orphaned_evolving_catalog_entries's own docstring for the historical
    rename-artifact this cleans up. The fix existed since 2026-08-26 (ace7f4b) but was never
    wired to a scheduled runner -- confirmed live 2026-09-09 as the fleet's single worst
    repeat_failures pattern, still recurring daily (2,979 failures/1,323 tables in the trailing
    3 days) purely because nothing was ever calling the function in production.
    """

    def __init__(self, interval: int | None = None) -> None:
        settings_interval = get_settings().evolving_catalog_cleanup_interval_hours * 3600
        super().__init__("evolving-catalog-cleanup", interval or settings_interval)

    def _tick(self) -> None:
        from cryo.db.repositories.sources import deactivate_orphaned_evolving_catalog_entries
        from cryo.db.session import SessionLocal

        with SessionLocal() as session:
            deactivated = deactivate_orphaned_evolving_catalog_entries(session)
            session.commit()
            if deactivated:
                self._logger.info(
                    "Deactivated %s orphaned '*_evolving' catalog entr%s",
                    deactivated,
                    "y" if deactivated == 1 else "ies",
                )


class CostModelRefreshRunner(DaemonRunner):
    """Periodically retrains the learned cost model from audit_log realized savings.

    Live outage, 2026-09-10: refresh_cost_model_cache() used to run inline, unconditionally,
    on every single job completion on every worker pod (cryo/worker/worker.py) -- confirmed
    live as the real root cause of a fleet-wide worker OOM cascade (kernel-verified via
    /proc/1/smaps_rollup: Anonymous heap climbed ~1GB per ~6-10s until OOMKilled, and
    independently reproduced by OOMKilling a cryo-api pod via one call to
    /api/v1/ai/cost-model/evaluate, same build_outcome_dataset code path). A retrain is a
    batch operation, not something that belongs on the hottest per-job path in the system --
    moved here, matching EvolvingCatalogCleanupRunner's own fix shape immediately above.
    """

    def __init__(self, interval: int | None = None) -> None:
        settings_interval = get_settings().cost_model_refresh_interval_hours * 3600
        super().__init__("cost-model-refresh", interval or settings_interval)

    def _tick(self) -> None:
        from cryo.config import get_settings as _get_settings
        from cryo.db.session import SessionLocal
        from cryo.ml.cost_integration import refresh_cost_model_cache

        with SessionLocal() as session:
            refreshed = refresh_cost_model_cache(session, _get_settings())
            if refreshed:
                self._logger.info("Refreshed learned cost model cache")


class TrinoHotPresetRunner(DaemonRunner):
    """Daily repin of the top-N-by-Trino-query-frequency maintenance preset -- see
    cryo.scheduler.trino_hot_preset.repin_trino_hot_tables for the reconciliation logic.

    Repinning itself does not run any maintenance job -- it only updates which tables are
    eligible for the preset (TableAssignment). Actual job creation still goes through the
    normal cron-preset dispatch path (SchedulerService._dispatch_due_presets), gated by the
    preset's own rule (needs_compaction=true) and existing priority ordering, on whatever
    schedule_cron the preset itself is configured with.
    """

    def __init__(self, interval: int | None = None) -> None:
        settings_interval = get_settings().trino_hot_preset_repin_interval_hours * 3600
        super().__init__("trino-hot-preset-repin", interval or settings_interval)

    def _tick(self) -> None:
        from cryo.db.session import SessionLocal
        from cryo.scheduler.trino_hot_preset import (
            EmptyHotRankingError,
            repin_trino_hot_tables,
        )

        settings = get_settings()
        with SessionLocal() as session:
            try:
                result = repin_trino_hot_tables(
                    session,
                    preset_name=settings.trino_hot_preset_name,
                    limit=settings.trino_hot_preset_table_limit,
                )
            except EmptyHotRankingError:
                self._logger.error(
                    "Trino-hot preset %r left at yesterday's pins -- no query telemetry to "
                    "rank today. Maintenance continues on the existing set; investigate "
                    "telemetry ingest.",
                    settings.trino_hot_preset_name,
                )
                return
            except ValueError:
                self._logger.warning(
                    "Trino-hot preset %r not found -- seed it via "
                    "scripts/seed_trino_hot_preset.py before this runner can repin it.",
                    settings.trino_hot_preset_name,
                )
                return
            self._logger.info(
                "Trino-hot preset repin: pinned=%d unpinned=%d unchanged=%d "
                "reclaimed_from_disabled=%d (ranked by %s)",
                result.pinned,
                result.unpinned,
                result.unchanged,
                result.reclaimed_from_disabled,
                result.ranking_source,
            )


class AlertDispatcherRunner(DaemonRunner):
    """Checks owned/subscribed tables for SLA/data-quality breaches and notifies them."""

    def __init__(self, interval: int | None = None) -> None:
        settings_interval = get_settings().table_alert_dispatch_interval_hours * 3600
        super().__init__(
            "table-alert-dispatcher",
            interval or settings_interval,
        )

    def _tick(self) -> None:
        from cryo.scheduler.alert_dispatcher import run_alert_dispatch

        sent = run_alert_dispatch()
        if sent:
            self._logger.info("Dispatched %s table breach alert(s)", sent)


class S3LogIngestRunner(DaemonRunner):
    """Runs S3 request-cost ingestion for every enabled bucket, then prunes old daily rows.

    Opt-in per bucket (S3BucketLogConfig.enabled) -- a bucket with no config row, or one that's
    disabled, is simply skipped. See docs/s3-request-cost-tracking.md §10 for the capacity math
    this interval is meant to hold to (one query per enabled bucket per run, low tens of
    seconds each per §5's back-of-envelope estimate).
    """

    def __init__(self, interval: int | None = None) -> None:
        settings_interval = get_settings().s3_log_ingest_interval_hours * 3600
        super().__init__("s3-log-ingest", interval or settings_interval)

    def _tick(self) -> None:
        from cryo.db.session import SessionLocal
        from cryo.scanner.s3_request_cost_ingest import (
            prune_partition_access_daily,
            prune_s3_request_cost_daily,
            run_s3_ingest_tick,
        )

        settings = get_settings()
        with SessionLocal() as session:
            ingested = run_s3_ingest_tick(session)
            pruned = prune_s3_request_cost_daily(
                session, retention_days=settings.s3_request_cost_retention_days
            )
            # Same retention window as its sibling above -- see PartitionAccessDaily's
            # docstring for why this doesn't warrant its own separate setting.
            partition_pruned = prune_partition_access_daily(
                session, retention_days=settings.s3_request_cost_retention_days
            )
            session.commit()
            if ingested or pruned or partition_pruned:
                self._logger.info(
                    "S3 request-cost tick: ingested %s bucket(s), pruned %s stale row(s), "
                    "%s stale partition-access row(s)",
                    ingested,
                    pruned,
                    partition_pruned,
                )


def _post_maintenance_rescan(wiring: Any) -> Callable[[str], bool]:
    from cryo.db.repositories.continuous_store import SQLContinuousStore
    from cryo.db.session import SessionLocal

    store = SQLContinuousStore(SessionLocal)

    def request(table_id: str) -> bool:
        return store.request_rescan(
            table_id,
            redis_client=wiring.redis_client,
            trigger="post_maintenance",
            requested_by="system:worker",
        )

    return request


def _async_spark_registry(wiring: Any) -> Any:
    from cryo.queue.async_spark import RedisAsyncSparkRegistry

    return RedisAsyncSparkRegistry(wiring.redis_client)


class GovernorRunner(DaemonRunner):
    """Runs the admission governor wave loop."""

    # How often to re-run the orphaned-lock sweep after the mandatory startup pass.
    # A one-shot startup sweep only catches locks orphaned by a restart; it misses
    # locks orphaned mid-life by a dispatch-path exception (native_admit.py's
    # create_dispatch_record/pack_jobs/etc calls aren't all individually guarded --
    # hardened in admit_native_k8s_jobs, but a periodic safety net costs one cheap
    # Redis SCAN + a handful of DB lookups and catches whatever that hardening
    # doesn't). At larger table counts the absolute rate of these events rises even
    # if the per-operation rate doesn't, so don't rely on "only ever restarts once."
    _LOCK_RECONCILE_INTERVAL_SECONDS = 600

    # Spark-on-K8s cluster-mode driver pods are never owned by Cryo's wrapper
    # dispatch Job (see cryo.engines.spark.k8s.cleanup_stale_driver_pods's
    # docstring) so nothing else in the cluster ever deletes them -- confirmed
    # live, 2026-08-06: 3,276 accumulated with zero owner references. Listing is
    # a single cheap call; gate the sweep so it isn't repeated every 30s tick.
    _SPARK_POD_CLEANUP_INTERVAL_SECONDS = 600

    def __init__(self, interval: int = 30, wiring: Any = None) -> None:
        super().__init__("governor", interval)
        self._wiring: Any = wiring
        self._governor: Any = None
        self._last_lock_reconcile_at: float = 0.0
        self._last_spark_pod_cleanup_at: float = 0.0
        self._consecutive_native_watcher_failures: int = 0

    def _tick(self) -> None:
        governor = self._get_governor()
        if governor is None:
            self._logger.warning("Governor not available (missing dependencies)")
            return
        wiring = self._get_wiring()
        if wiring and not wiring.is_governor_leader():
            return

        now_monotonic = time.monotonic()
        if now_monotonic - self._last_lock_reconcile_at >= self._LOCK_RECONCILE_INTERVAL_SECONDS:
            self._reconcile_orphaned_table_locks(wiring)
            self._last_lock_reconcile_at = now_monotonic
        if (
            now_monotonic - self._last_spark_pod_cleanup_at
            >= self._SPARK_POD_CLEANUP_INTERVAL_SECONDS
        ):
            self._cleanup_stale_spark_driver_pods()
            self._last_spark_pod_cleanup_at = now_monotonic

        # Reconcile direct Kubernetes dispatches before admitting new work so a
        # restarted governor cannot duplicate a still-running Job whose DB
        # member status had not yet been advanced.
        self._tick_native_watcher(wiring)
        self._tick_async_spark_resolver(wiring)
        self._tick_scan_dispatch(wiring)
        result = governor.run_wave(now=datetime.now(UTC))
        if any(
            (result.admitted, result.deferred, result.blocked, result.orphaned, result.re_enqueued)
        ):
            self._logger.info(
                "Wave complete: admitted=%d, deferred=%d, blocked=%d, orphaned=%d, re_enqueued=%d",
                result.admitted,
                result.deferred,
                result.blocked,
                result.orphaned,
                result.re_enqueued,
            )

    def _tick_native_watcher(self, wiring: Any) -> None:
        try:
            from cryo.db.session import SessionLocal
            from cryo.engines.native.watcher import NativeJobWatcher

            watcher = NativeJobWatcher(
                session_factory=SessionLocal,
                lock_store=wiring.lock_store,
                mark_status=wiring.job_store.mark_status,
                record_audit=wiring.job_store.record_audit,
                cancel_pending=getattr(getattr(wiring, "queue", None), "cancel_pending", None),
                run_events=getattr(wiring, "run_events", None),
            )
            watch = watcher.tick()
            self._consecutive_native_watcher_failures = 0
            if watch.finalized:
                self._logger.info(
                    "Native JobWatcher: finalized=%d still_running=%d errors=%d",
                    watch.finalized,
                    watch.still_running,
                    watch.errors,
                )
        except Exception as exc:
            # Real incident, 2026-09-15/16: this used to be logger.debug (invisible in prod --
            # configure_logging sets INFO there) with no metric and no retry-vs-give-up
            # distinction. A run of transient failures (matching the same window's metastore/
            # cluster congestion) silently skipped every tick, leaving completed K8s Jobs'
            # MaintenanceJob rows stuck at status=running -- which then fed straight into
            # native_admit.py's metastore-capacity headroom as phantom load. Logging at
            # warning (with an escalating level after repeated failures) plus a counter gives
            # this failure mode the visibility every other reconciler in this file already has.
            from cryo.observability.metrics import native_watcher_tick_failures_total

            self._consecutive_native_watcher_failures += 1
            native_watcher_tick_failures_total.labels(exception_type=type(exc).__name__).inc()
            log = (
                self._logger.error
                if self._consecutive_native_watcher_failures >= 5
                else self._logger.warning
            )
            log(
                "Native JobWatcher tick failed (consecutive_failures=%d): %s",
                self._consecutive_native_watcher_failures,
                exc,
                exc_info=True,
            )

    def _cleanup_stale_spark_driver_pods(self) -> None:
        import os

        from cryo.engines.native.job_state import current_k8s_namespace
        from cryo.engines.spark.k8s import cleanup_stale_driver_pods

        try:
            namespace = current_k8s_namespace()
            older_than_seconds = int(
                os.environ.get("CRYO_SPARK_DRIVER_POD_CLEANUP_TTL_SECONDS", "3600")
            )
            deleted = cleanup_stale_driver_pods(
                namespace=namespace, older_than_seconds=older_than_seconds
            )
            if deleted:
                self._logger.info("Spark driver pod cleanup: deleted=%d", deleted)
        except Exception as exc:
            self._logger.debug("Spark driver pod cleanup tick skipped: %s", exc)

    def _tick_async_spark_resolver(self, wiring: Any) -> None:
        """Hand parked async Spark jobs back to the workers once their Spark Job ends (#435).

        Runs whether or not async dispatch is on, so jobs parked before it was turned off
        still finish. One bounded sorted-set read when nothing is parked.
        """
        try:
            from cryo.config import get_settings
            from cryo.governor.async_spark_resolver import resolve_parked_spark_jobs

            settings = get_settings()
            result = resolve_parked_spark_jobs(
                _async_spark_registry(wiring),
                wiring.queue,
                wiring.lock_store,
                wiring.job_store,
                limit=settings.async_spark_resolve_batch,
                poll_interval_seconds=settings.async_spark_poll_interval_seconds,
                resume_grace_seconds=settings.async_spark_resume_grace_seconds,
            )
            if result.handed_back or result.dropped or result.lookup_errors:
                self._logger.info(
                    "Async Spark resolve: examined=%d handed_back=%d running=%d dropped=%d "
                    "lookup_errors=%d",
                    result.examined,
                    result.handed_back,
                    result.still_running,
                    result.dropped,
                    result.lookup_errors,
                )
        except Exception as exc:
            self._logger.warning("Async Spark resolve tick failed: %s", exc)

    def _tick_scan_dispatch(self, wiring: Any) -> None:
        import os

        from cryo.governor.scan_admit import admit_scan_jobs, scan_job_dispatch_enabled

        if not scan_job_dispatch_enabled():
            return
        try:
            from cryo.db.session import SessionLocal
            from cryo.queue.scan_queue import RedisScanQueue

            queue = RedisScanQueue(wiring.redis_client)
            batch_size = int(os.environ.get("CRYO_SCANNER_JOB_DISPATCH_BATCH_SIZE", "1"))
            with SessionLocal() as session:
                result = admit_scan_jobs(
                    queue=queue,
                    session=session,
                    session_factory=SessionLocal,
                    max_dispatch=batch_size,
                )
            if result.admitted:
                self._logger.info("Scan dispatch: admitted=%d", result.admitted)
        except Exception as exc:
            self._logger.debug("Scan Job dispatch tick skipped: %s", exc)

    def _reconcile_orphaned_table_locks(self, wiring: Any) -> None:
        """Release table locks whose owning job isn't actually running.

        Governor's admission loop acquires a table lock in one step (governor.py's
        per-job loop) and only dispatches or safely defers-with-release in a later
        step (native_admit.py, processing the buffered jobs). If the process dies in
        that window -- e.g. a rollout restart mid-admission -- the lock is orphaned:
        no code path ever runs to release it, and it would otherwise sit until its
        TTL expires (up to lock_ttl_seconds, default 6h), blocking every future
        admission attempt for that table with "table_locked". Confirmed live,
        2026-07-22: two tables stuck exactly this way after repeated Governor
        restarts during same-day deploys. Runs on the leader's first tick and then every
        _LOCK_RECONCILE_INTERVAL_SECONDS (guarded by the caller), since it's a global
        sweep, not a per-tick concern.
        """
        try:
            from cryo.domain.enums import JobStatus

            lock_store = wiring.lock_store
            job_store = wiring.job_store
            released = 0
            for table_id, job_id in lock_store.list_table_locks():
                try:
                    record = job_store.get_job(job_id)
                except KeyError:
                    lock_store.release_table_lock(table_id, job_id)
                    released += 1
                    self._logger.info(
                        "Lock reconciliation: released table %s held by missing job %s",
                        table_id,
                        job_id,
                    )
                    continue
                # ADMITTED holds the lock too: the governor takes it at admission, and the job
                # may wait minutes for a worker. Releasing it lets a duplicate admit on top,
                # which the worker then has to defer.
                if record.status not in {JobStatus.RUNNING, JobStatus.ADMITTED}:
                    lock_store.release_table_lock(table_id, job_id)
                    released += 1
                    status = getattr(record.status, "value", record.status)
                    self._logger.info(
                        "Lock reconciliation: released table %s held by job %s (%s)",
                        table_id,
                        job_id,
                        status,
                    )
            if released:
                self._logger.info(
                    "Lock reconciliation: released %d orphaned table lock(s)",
                    released,
                )
        except Exception as exc:
            self._logger.warning("Table lock reconciliation failed: %s", exc)

    def _get_wiring(self) -> Any:
        if self._wiring is not None:
            return self._wiring
        from cryo.infra.wiring import build_runtime_wiring

        self._wiring = build_runtime_wiring()
        return self._wiring

    def _get_governor(self) -> Any:
        if self._governor is not None:
            return self._governor

        try:
            from cryo.governor import Governor, LiveCapacityProvider

            wiring = self._get_wiring()
            self._governor = Governor(
                queue=wiring.queue,
                lock_store=wiring.lock_store,
                store=wiring.job_store,
                # LiveCapacityProvider defaults to NativeJobStateReader (CRYO_K8S_NAMESPACE)
                # and falls back to Redis in-flight when not in-cluster.
                capacity_provider=LiveCapacityProvider(wiring.queue),
            )
            return self._governor
        except Exception as exc:
            self._logger.debug("Cannot initialize governor: %s", exc)
            return None


class WorkerRunner(DaemonRunner):
    """Runs the worker job processing loop."""

    def __init__(self, interval: int = 5, wiring: Any = None) -> None:
        super().__init__("worker", interval)
        self._wiring: Any = wiring
        self._worker: Any = None

    def _tick(self) -> None:
        worker = self._get_worker()
        if worker is None:
            self._logger.warning("Worker not available (missing dependencies)")
            return

        try:
            from cryo.config import get_settings
            from cryo.db.repositories.intents import IntentStore
            from cryo.db.repositories.job_steps import JobStepStore
            from cryo.db.session import SessionLocal
            from cryo.worker.intent_reconciler import IntentReconciler
            from cryo.worker.orphan_recovery import default_worker_holder_id, recover_orphaned_jobs

            wiring = self._get_wiring()
            step_ledger = JobStepStore(SessionLocal)
            if get_settings().durable_intents_enabled:
                IntentReconciler(
                    intents=IntentStore(SessionLocal),
                    jobs=wiring.job_store,
                    queue=wiring.queue,
                    step_ledger=step_ledger,
                ).run_once()
            recover_orphaned_jobs(
                store=wiring.job_store,
                queue=wiring.queue,
                lock_store=wiring.lock_store,
                step_ledger=step_ledger,
                holder_id=default_worker_holder_id(),
                is_async_parked=_async_spark_registry(wiring).is_parked,
            )
        except Exception as exc:
            self._logger.warning("Worker reconciliation tick failed: %s", exc)

        job = worker.process_next()
        if job is not None:
            self._logger.info(
                "Processed job %s for table %s: %s",
                job.id[:8],
                job.table_id,
                job.status.value,
            )

    def _get_wiring(self) -> Any:
        if self._wiring is not None:
            return self._wiring
        from cryo.infra.wiring import build_runtime_wiring

        self._wiring = build_runtime_wiring()
        return self._wiring

    def _get_worker(self) -> Any:
        if self._worker is not None:
            return self._worker

        try:
            from cryo.config import get_settings
            from cryo.db.repositories.intents import IntentStore
            from cryo.db.repositories.job_steps import JobStepStore
            from cryo.db.repositories.run_finalizer import finalize_open_runs
            from cryo.db.session import SessionLocal
            from cryo.worker.orphan_recovery import default_worker_holder_id
            from cryo.worker.worker import AsyncSparkDispatch, Worker
            from cryo.worker.writer_window import build_live_writer_commit_reader

            wiring = self._get_wiring()

            def finalize_finished_runs() -> None:
                finalize_open_runs(SessionLocal)

            settings = get_settings()
            self._worker = Worker(
                queue=wiring.queue,
                store=wiring.job_store,
                lock_store=wiring.lock_store,
                on_job_finished=finalize_finished_runs,
                run_events=wiring.run_events,
                step_ledger=JobStepStore(SessionLocal),
                intent_store=IntentStore(SessionLocal),
                async_spark=AsyncSparkDispatch(
                    registry=_async_spark_registry(wiring),
                    holder=default_worker_holder_id(),
                    enabled=settings.worker_async_spark_dispatch,
                    max_in_flight=settings.worker_async_spark_max_in_flight,
                    poll_interval_seconds=settings.async_spark_poll_interval_seconds,
                ),
                request_rescan=(
                    _post_maintenance_rescan(wiring)
                    if settings.maintenance_rescan_enabled
                    else None
                ),
                writer_commit_reader=(
                    build_live_writer_commit_reader(
                        timeout_seconds=settings.worker_writer_window_probe_timeout_seconds,
                        metadata_cache_seconds=(
                            settings.worker_writer_window_metadata_cache_seconds
                        ),
                    )
                    if settings.worker_writer_window_enabled
                    else None
                ),
            )
            return self._worker
        except Exception as exc:
            self._logger.debug("Cannot initialize worker: %s", exc)
            return None


class SchedulerRunner(DaemonRunner):
    """Runs the scheduler cron evaluation loop."""

    def __init__(self, interval: int = 60, wiring: Any = None) -> None:
        super().__init__("scheduler", interval)
        self._wiring: Any = wiring
        self._service: Any = None
        self._scan_service: Any = None

    def _tick(self) -> None:
        wiring = self._get_wiring()
        if wiring and not wiring.is_scheduler_leader():
            return
        service = self._get_service()
        if service is None:
            self._logger.warning("Scheduler not available")
            return
        result = service.tick()
        if result.runs_created:
            self._logger.info(
                "Scheduler tick: runs=%d jobs=%d presets=%s",
                result.runs_created,
                result.jobs_enqueued,
                ",".join(result.preset_ids),
            )
        scan_service = self._get_scan_service()
        if scan_service is not None:
            scan_result = scan_service.tick()
            if scan_result.runs_created:
                self._logger.info(
                    "Scanner schedule tick: run=%s chunks=%d",
                    scan_result.run_id,
                    scan_result.chunks_enqueued,
                )

    def _get_wiring(self) -> Any:
        if self._wiring is not None:
            return self._wiring
        from cryo.infra.wiring import build_runtime_wiring

        self._wiring = build_runtime_wiring()
        return self._wiring

    def _get_service(self) -> Any:
        if self._service is not None:
            return self._service

        try:
            from cryo.scheduler.service import SchedulerService

            wiring = self._get_wiring()
            self._service = SchedulerService(
                wiring.scheduler_store,
                wiring.queue,
                lock_store=wiring.lock_store,
                continuous=_continuous_dispatcher(wiring),
            )
            return self._service
        except Exception as exc:
            self._logger.debug("Cannot initialize scheduler: %s", exc)
            return None

    def _get_scan_service(self) -> Any:
        if self._scan_service is not None:
            return self._scan_service
        try:
            from cryo.queue.scan_queue import RedisScanQueue
            from cryo.scanner.scheduler import ScanSchedulerService

            wiring = self._get_wiring()
            self._scan_service = ScanSchedulerService(
                RedisScanQueue(wiring.redis_client),
                wiring.redis_client,
            )
            return self._scan_service
        except Exception as exc:
            self._logger.debug("Cannot initialize scanner scheduler: %s", exc)
            return None


def _continuous_dispatcher(wiring: Any) -> Any:
    settings = wiring.settings
    if not settings.continuous_maintenance_enabled:
        return None
    from cryo.db.repositories.continuous_store import SQLContinuousStore
    from cryo.db.session import SessionLocal
    from cryo.scheduler.continuous_dispatch import ContinuousDispatcher

    return ContinuousDispatcher(
        SQLContinuousStore(SessionLocal),
        wiring.redis_client,
        events_per_tick=settings.continuous_events_per_tick,
        evaluations_per_tick=settings.continuous_evaluations_per_tick,
        sweep_seconds=settings.continuous_drift_sweep_seconds,
        rescan_wait_seconds=settings.continuous_rescan_wait_seconds,
    )


class EventsRunner(DaemonRunner):
    """Runs hot-table watcher and Redis Streams consumer."""

    def __init__(self, interval: int = 5, wiring: Any = None) -> None:
        super().__init__("events", interval)
        self._wiring: Any = wiring
        self._watcher: Any = None

    def _tick(self) -> None:
        from cryo.events.service import poll_events_once

        watcher = self._get_watcher()
        if watcher is not None:
            watcher.poll_once()
        poll_events_once(self._get_wiring())

    def _get_wiring(self) -> Any:
        if self._wiring is not None:
            return self._wiring
        from cryo.infra.wiring import build_runtime_wiring

        self._wiring = build_runtime_wiring()
        return self._wiring

    def _get_watcher(self) -> Any:
        if self._watcher is not None:
            return self._watcher
        try:
            from cryo.events.service import build_event_watcher

            self._watcher = build_event_watcher(self._get_wiring())
            return self._watcher
        except Exception as exc:
            self._logger.warning("Cannot initialize event watcher: %s", exc)
            return None


class ScannerRunner(DaemonRunner):
    """Runs queued ad-hoc scanner requests."""

    _RECONCILE_INTERVAL_SECONDS = 60
    _STALE_CHUNK_SECONDS = 900

    def __init__(self, interval: int = 5, wiring: Any = None) -> None:
        super().__init__("scanner", interval)
        self._wiring: Any = wiring
        self._worker: Any = None
        self._last_reconcile_at: float = 0.0

    def _tick(self) -> None:
        self._maybe_reconcile_stale_chunks()
        worker = self._get_worker()
        if worker is None:
            self._logger.warning("Scanner worker not available")
            return
        result = worker.process_next()
        if result is not None and result.run_id:
            self._logger.info("Processed scan run %s: %s", result.run_id[:8], result.status)

    def _maybe_reconcile_stale_chunks(self) -> None:
        """Runs at most once every _RECONCILE_INTERVAL_SECONDS, not on every 5s poll tick --
        this is a periodic sweep, not per-tick work, so it shouldn't add DB load to every
        replica's tight poll loop."""
        now = time.monotonic()
        if now - self._last_reconcile_at < self._RECONCILE_INTERVAL_SECONDS:
            return
        self._last_reconcile_at = now
        try:
            from cryo.db.session import SessionLocal
            from cryo.queue.scan_queue import RedisScanQueue
            from cryo.scanner.control import reconcile_stale_scan_chunks

            wiring = self._get_wiring()
            reconciled = reconcile_stale_scan_chunks(
                SessionLocal,
                RedisScanQueue(wiring.redis_client),
                stale_after_seconds=self._STALE_CHUNK_SECONDS,
            )
            if reconciled:
                self._logger.warning("Re-queued %d stale scan chunk(s)", reconciled)
        except Exception:
            self._logger.exception("Failed to reconcile stale scan chunks")

    def _get_wiring(self) -> Any:
        if self._wiring is not None:
            return self._wiring
        from cryo.infra.wiring import build_runtime_wiring

        self._wiring = build_runtime_wiring()
        return self._wiring

    def _get_worker(self) -> Any:
        if self._worker is not None:
            return self._worker
        try:
            from cryo.queue.scan_queue import RedisScanQueue
            from cryo.scanner.worker import ScanWorker

            wiring = self._get_wiring()
            self._worker = ScanWorker(
                RedisScanQueue(wiring.redis_client),
                run_events=wiring.run_events,
                heartbeat=self.heartbeat,
            )
            return self._worker
        except Exception as exc:
            self._logger.debug("Cannot initialize scanner worker: %s", exc)
            return None


def run_governor(args: argparse.Namespace) -> NoReturn:
    runner = GovernorRunner(interval=args.wave_interval)
    _run_with_signal(runner, service_name="governor")


def run_worker(args: argparse.Namespace) -> NoReturn:
    runner = WorkerRunner(interval=args.poll_interval)
    _run_with_signal(runner, service_name="worker")


def run_scheduler(args: argparse.Namespace) -> NoReturn:
    from cryo.reporting.scheduler import ReportScheduler

    # Review finding F01, 2026-09-20: this function (the actual "cryo scheduler" production
    # entrypoint -- deploy/helm/cryo/templates/scheduler-deployment.yaml runs "cryo scheduler",
    # never "cryo serve") used to start benefit_score_updater_loop_sync directly, a raw loop
    # with NO knowledge of benefit_score_sweep_via_k8s_jobs at all. The flag check lived
    # entirely inside BenefitScoreUpdaterRunner._tick, which only run_serve's other_runners list
    # ever instantiated -- so enabling the flag in production changed nothing: the heavy
    # in-process sweep kept running exactly as before, on the one entrypoint that actually
    # matters. Using the same Runner class here (matching every other daemon in this function,
    # which already all use the DaemonRunner/_tick pattern) makes both CLI entrypoints share one
    # flag-aware code path instead of two independently-implemented loops that can drift.
    benefit_score_updater = BenefitScoreUpdaterRunner()
    updater_thread = Thread(
        target=benefit_score_updater.run, name="benefit-score-updater", daemon=True
    )
    updater_thread.start()

    alert_dispatcher = AlertDispatcherRunner()
    alert_thread = Thread(target=alert_dispatcher.run, name="table-alert-dispatcher", daemon=True)
    alert_thread.start()

    s3_log_ingest = S3LogIngestRunner()
    s3_log_ingest_thread = Thread(target=s3_log_ingest.run, name="s3-log-ingest", daemon=True)
    s3_log_ingest_thread.start()

    # Regression, confirmed live 2026-09-09: deactivate_orphaned_evolving_catalog_entries
    # (ace7f4b, 2026-08-26) was written, tested, and dry-run verified against production, but
    # was only ever wired into run_serve's other_runners list -- a CLI subcommand ("cryo
    # serve") that no Helm template actually starts (cryo-scheduler runs "cryo scheduler",
    # i.e. this function, via its own manual Thread-per-daemon pattern below; cryo-api runs
    # plain uvicorn). The fix therefore never ran in production at all, and the fleet's single
    # worst repeat_failures pattern (2,979 failures/1,323 tables in the trailing 3 days) kept
    # recurring indefinitely. Wired here, matching every sibling daemon in this function.
    evolving_cleanup = EvolvingCatalogCleanupRunner()
    evolving_cleanup_thread = Thread(
        target=evolving_cleanup.run, name="evolving-catalog-cleanup", daemon=True
    )
    evolving_cleanup_thread.start()

    # Live outage, 2026-09-10: refresh_cost_model_cache() used to run inline on every worker
    # job completion (cryo/worker/worker.py) -- confirmed live as the root cause of a
    # fleet-wide worker OOM cascade. Moved here, matching evolving_cleanup's own fix shape
    # immediately above.
    cost_model_refresh = CostModelRefreshRunner()
    cost_model_refresh_thread = Thread(
        target=cost_model_refresh.run, name="cost-model-refresh", daemon=True
    )
    cost_model_refresh_thread.start()

    # Fires SlackConfig rows' daily_report_cron (per-config, DB-driven -- distinct from the
    # AlertDispatcherRunner above, which is real-time per-table breach alerts). Previously only
    # reachable via a standalone `python -m cryo.reporting.scheduler` process that no deployment
    # path actually started.
    report_scheduler = ReportScheduler()
    report_thread = Thread(target=report_scheduler.run, name=report_scheduler.name, daemon=True)
    report_thread.start()

    trino_hot_preset = TrinoHotPresetRunner()
    trino_hot_preset_thread = Thread(
        target=trino_hot_preset.run, name="trino-hot-preset-repin", daemon=True
    )
    trino_hot_preset_thread.start()
    try:
        runner = SchedulerRunner(interval=args.check_interval)
        _run_with_signal(runner, service_name="scheduler")
    finally:
        benefit_score_updater.stop()
        updater_thread.join(timeout=5)
        alert_dispatcher.stop()
        alert_thread.join(timeout=5)
        s3_log_ingest.stop()
        s3_log_ingest_thread.join(timeout=5)
        evolving_cleanup.stop()
        evolving_cleanup_thread.join(timeout=5)
        cost_model_refresh.stop()
        cost_model_refresh_thread.join(timeout=5)
        trino_hot_preset.stop()
        trino_hot_preset_thread.join(timeout=5)
        report_scheduler.stop()
        report_thread.join(timeout=5)


def run_events(args: argparse.Namespace) -> NoReturn:
    runner = EventsRunner(interval=args.poll_interval)
    _run_with_signal(runner, service_name="events")


def run_scanner(args: argparse.Namespace) -> NoReturn:
    runner = ScannerRunner(interval=args.poll_interval)
    _run_with_signal(runner, service_name="scanner")


def run_serve(args: argparse.Namespace) -> NoReturn:
    """Run all daemons in separate threads with shared Redis/Postgres wiring."""
    from cryo.infra.wiring import build_runtime_wiring

    wiring = build_runtime_wiring()
    settings = get_settings()
    from cryo.observability.health_server import start_health_server

    health_services = (
        ("governor", settings.health_port),
        ("worker", settings.health_port + 1),
        ("scheduler", settings.health_port + 2),
        ("scanner", settings.health_port + 3),
    )
    from cryo.reporting.scheduler import ReportScheduler

    # Split so the health-check wiring below keeps precise DaemonRunner typing (it reaches into
    # runner._stop) -- ReportScheduler duck-types .run()/.stop()/.name but isn't a DaemonRunner
    # (its lifecycle is an async loop, not the sync _tick()/wait() shape the others share).
    core_runners: list[DaemonRunner] = [
        GovernorRunner(interval=args.wave_interval, wiring=wiring),
        WorkerRunner(interval=args.poll_interval, wiring=wiring),
        SchedulerRunner(interval=args.check_interval, wiring=wiring),
        ScannerRunner(interval=args.poll_interval, wiring=wiring),
    ]
    other_runners: list[DaemonRunner | ReportScheduler] = [
        BenefitScoreUpdaterRunner(),
        AlertDispatcherRunner(),
        S3LogIngestRunner(),
        EvolvingCatalogCleanupRunner(),
        TrinoHotPresetRunner(),
        ReportScheduler(),
    ]
    runners: list[DaemonRunner | ReportScheduler] = [*core_runners, *other_runners]
    for runner, (service_name, port) in zip(core_runners, health_services, strict=True):

        def _readiness(r: DaemonRunner = runner) -> bool:
            return not r._stop.is_set()

        start_health_server(
            port=port,
            service_name=service_name,
            readiness_check=_readiness,
        )

    threads: list[Thread] = []
    for bg_runner in runners:
        thread = Thread(target=bg_runner.run, name=bg_runner.name, daemon=True)
        thread.start()
        threads.append(thread)

    stop = Event()

    def handle_signal(signum: int, frame: object) -> None:
        logger.info("Received signal %d, shutting down...", signum)
        for bg_runner in runners:
            bg_runner.stop()
        stop.set()

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    logger.info(
        "Cryo serve started (governor + worker + scheduler + scanner + benefit scores + alerts)"
    )
    while not stop.is_set():
        time.sleep(1)

    for thread in threads:
        thread.join(timeout=5)

    logger.info("Shutdown complete")
    sys.exit(0)


def _worker_scale_metric() -> int:
    """Count of jobs that need a worker to make progress on them right now.

    This is the metric KEDA's cryo-worker ScaledObject scales on (see
    deploy/helm/cryo/templates/keda-worker-scaledobject.yaml). Worker-owned ADMITTED/RUNNING
    jobs each occupy exactly one worker for their full duration (process_next executes a
    job's entire plan synchronously before claiming another) -- so this count maps directly
    onto "how many worker replicas would let every active job make progress concurrently",
    which is exactly what a 1:1 target value on this metric gives KEDA.

    Regression, 2026-07-31: the previous trigger watched the Redis `cryo:admitted` list's
    *length*, which a worker pops within seconds of admission (long before the job itself
    finishes) -- so the list is back to 0 almost immediately even while every replica stays
    saturated for hours. KEDA saw "0 pending" and never scaled up, then reverted a manual
    scale-up 9 seconds after it was applied ("all metrics below target"), killing a worker
    mid-dispatch and orphaning the job it had just claimed.
    """
    from sqlalchemy import func, select

    from cryo.db.models import MaintenanceJob, MaintenanceRun
    from cryo.db.session import SessionLocal

    with SessionLocal() as session:
        # Batch lanes persist RUNNING jobs without dispatch_id, but the coordinator owns
        # their execution. Counting them scales idle workers for work they cannot claim.
        result = session.execute(
            select(func.count())
            .select_from(MaintenanceJob)
            .join(MaintenanceRun, MaintenanceRun.id == MaintenanceJob.run_id)
            .where(
                MaintenanceJob.status.in_(("admitted", "running")),
                MaintenanceJob.dispatch_id.is_(None),
                func.coalesce(MaintenanceRun.summary["pipeline"].as_string(), "") != "batch",
            )
        )
        return int(result.scalar() or 0)


def _scanner_scale_metric() -> int:
    """Count of ad-hoc scan chunks that need a scanner replica to make progress right now.

    Cost remediation plan §5, 2026-09-16 (docs/CRYO_UNUSED_COST_FIX_2026-09-16.md): the
    scanner-worker HPA was already at its floor of 3 replicas, CPU 0%/memory 68-80%, sitting
    mostly idle between ad-hoc scan bursts -- a fixed floor sized for the fleet's largest-ever
    burst, not actual demand. The cost doc explicitly warns against a pending-list-length-only
    trigger: RedisScanQueue.pending_count() drops to 0 the instant a chunk is claimed, long
    before that chunk's scan actually finishes (same blind spot _worker_scale_metric's own
    docstring describes for the worker's admitted/running count) -- so a queue-depth-only KEDA
    trigger would revert a scale-up mid-scan the same way the pre-2026-07-31 worker trigger did.

    Uses chunks_pending + chunks_running (MaintenanceRun.summary, kept live by
    cryo/db/repositories/scanner.py's chunk-status bookkeeping) across every open scan run
    instead -- this is "pending plus actively claimed", matching the cost doc's exact
    recommendation, and it stays elevated for a chunk's whole duration rather than dropping to
    zero the moment it's claimed.

    The count itself is pending_scan_chunk_count(); it moved to the scanner repository when
    the Deployment gained scale-to-zero, because KEDA also has to be able to ask the API for
    it at 0 replicas -- see that function and cryo/api/app.py's /scale-metric route.
    """
    from cryo.db.repositories.scanner import pending_scan_chunk_count
    from cryo.db.session import SessionLocal

    with SessionLocal() as session:
        return pending_scan_chunk_count(session)


def _run_with_signal(runner: DaemonRunner, *, service_name: str | None = None) -> NoReturn:
    settings = get_settings()
    init_tracing(settings, service_name=service_name or runner.name)
    from cryo.component_builds import start_component_reporter

    start_component_reporter(service_name or runner.name)
    if service_name and settings.health_port:
        from cryo.observability.health_server import start_health_server

        stall_after = settings.daemon_tick_stall_seconds

        scale_metric_providers: dict[str, Callable[[], int]] = {
            "worker": _worker_scale_metric,
            "scanner": _scanner_scale_metric,
        }

        def _readiness(r: DaemonRunner = runner) -> bool:
            # "not stopped" alone isn't enough -- a runner stuck failing every tick (stale
            # pooled connection, etc.) never sets _stop, so this previously reported healthy
            # for the rest of the pod's life. See DaemonRunner.run's docstring for the two
            # live incidents this is closing. No Deployment template wires a readinessProbe
            # at /healthz today (also see that same docstring) -- this is the code-side half;
            # the probe itself still needs wiring in deploy/helm/cryo and helm-repos/cryo.
            # A tick that never returns (hung on a dead connection) never bumps
            # consecutive_tick_failures either; CRYO_DAEMON_TICK_STALL_SECONDS (0 = off) turns
            # that into an unhealthy /healthz so the chart's liveness probe restarts the pod.
            return (
                not r._stop.is_set()
                and r.consecutive_tick_failures < 5
                and not r.tick_stalled(stall_after)
            )

        start_health_server(
            port=settings.health_port,
            service_name=service_name,
            readiness_check=_readiness,
            scale_metric_provider=scale_metric_providers.get(service_name),
        )

    def handle_signal(signum: int, frame: object) -> None:
        logger.info("Received signal %d, shutting down...", signum)
        runner.stop()

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    runner.run()
    shutdown_tracing()
    sys.exit(0)


def run_analysis(args: argparse.Namespace) -> NoReturn:
    """One-shot, non-daemon entrypoint -- see cryo/analysis/runner.py. Deliberately does not go
    through _run_with_signal (no health server, no daemon loop, no SIGTERM-triggered graceful
    stop): a K8s Job is expected to run to completion or be killed outright by
    activeDeadlineSeconds, not to receive a graceful-shutdown signal mid-batch."""
    from cryo.analysis.runner import main as analysis_main

    sys.exit(analysis_main([args.task_type]))


def run_rotate_secret_key(args: argparse.Namespace) -> NoReturn:
    from cryo.db import models  # noqa: F401 - registers every table on Base.metadata
    from cryo.db.base import Base
    from cryo.db.session import SessionLocal
    from cryo.security.key_rotation import rotate_secrets

    with SessionLocal() as session:
        report = rotate_secrets(session, Base.metadata, apply=args.apply)
    for name, count in sorted(report.rotated.items()):
        print(f"{name}: {count} to re-encrypt")
    for name, count in sorted(report.undecryptable.items()):
        print(f"{name}: {count} unreadable with CRYO_SECRET_KEY or CRYO_SECRET_KEY_PREVIOUS")
    if report.total_undecryptable:
        print("Nothing written: set CRYO_SECRET_KEY_PREVIOUS to the key these were encrypted with.")
        sys.exit(1)
    verb = "Re-encrypted" if args.apply else "Would re-encrypt (dry run; pass --apply)"
    print(f"{verb} {report.total_rotated} value(s).")
    sys.exit(0)


def run_purge_removed_tables(args: argparse.Namespace) -> NoReturn:
    from cryo.db.repositories.removed_table_purge import purge_candidates, purge_removed_tables
    from cryo.db.session import SessionLocal

    days = args.older_than_days or get_settings().removed_table_purge_after_days
    if days is None:
        print("Purge is off: pass --older-than-days or set CRYO_REMOVED_TABLE_PURGE_AFTER_DAYS.")
        sys.exit(2)
    if days < 7 or args.limit < 1:
        print("--older-than-days must be at least 7 and --limit at least 1.")
        sys.exit(2)
    with SessionLocal() as session:
        result = purge_removed_tables(
            session,
            days,
            max_tables=args.limit,
            dry_run=not args.apply,
            actor="cli",
        )
        if not args.apply:
            for candidate in purge_candidates(session, result.cutoff, args.limit):
                print(
                    f"{candidate.source_name}.{candidate.schema_name}.{candidate.table_name} "
                    f"removed {candidate.removed_at.isoformat()}"
                )
    if args.apply:
        print(
            f"Purged {result.purged} table(s); {result.failed} failed, {result.held} held by "
            f"an active job or intent, {result.remaining} left (raise --limit)."
        )
    else:
        print(
            f"Would purge {result.remaining} table(s) removed before {result.cutoff.isoformat()} "
            f"({result.held} held by an active job or intent). Dry run; pass --apply."
        )
    sys.exit(1 if result.failed else 0)


def main() -> NoReturn:
    parser = create_parser()
    args = parser.parse_args()

    commands = {
        "governor": run_governor,
        "worker": run_worker,
        "scheduler": run_scheduler,
        "scanner": run_scanner,
        "events": run_events,
        "serve": run_serve,
        "analysis": run_analysis,
        "rotate-secret-key": run_rotate_secret_key,
        "purge-removed-tables": run_purge_removed_tables,
    }

    handler = commands.get(args.command)
    if handler is None:
        parser.print_help()
        sys.exit(1)

    handler(args)


if __name__ == "__main__":
    main()

# Cryo — Low-Level Design (LLD)

Concrete contracts: repo layout, configuration, Postgres schema, domain models, engine interfaces,
the partition-aware planner algorithm, rendered SQL per engine/operation, API surface, and the
Governor/Scheduler logic. This is the build spec; `hld.md` is the map.

---

## 1. Repository layout

```
iceberg_compactor/                  # repo root (codename: Cryo)
├── pyproject.toml                  # backend package + tooling (ruff, mypy, pytest)
├── docker-compose.yml              # Cryo platform (postgres, redis, cryo-* services)
├── docker-compose.dev-datalake.yml # LOCAL/CI ONLY: minio, iceberg-rest, hms, trino, spark
├── docker-compose.observability.yml # optional prometheus, grafana, loki, promtail
├── Makefile                        # dev shortcuts (up, scan, api, worker, migrate, test)
├── deploy/
│   └── helm/cryo/                  # Helm chart (api, web, scheduler, governor, worker, scanner, redis)
├── migrations/                     # Alembic migrations
├── web/                            # React + TS + Vite + Radix/Tailwind frontend
│   ├── src/
│   │   ├── api/                    # generated client + hooks (TanStack Query)
│   │   ├── pages/                  # DatalakeHealth, TableExplorer, TableDetail, Presets, Runs, Settings
│   │   ├── components/             # FilterBar, BulkAssignBar, HealthBadge, RunConsole, PlanPreview
│   │   └── lib/
│   └── package.json
└── cryo/                           # Python backend package
    ├── config.py                   # pydantic-settings: env-driven config
    ├── db/
    │   ├── base.py                 # SQLAlchemy engine/session
    │   ├── models.py               # ORM models (see §3)
    │   └── repositories/           # data-access per aggregate
    ├── domain/
    │   ├── models.py               # pydantic domain DTOs (Plan, Operation, Predicate, Stats…)
    │   └── enums.py                # OperationType, EngineType, Mode, Priority, Grade, JobStatus
    ├── sources/                    # READ side
    │   ├── base.py                 # SourceCatalog interface
    │   ├── rest.py / hive.py / glue.py
    │   └── factory.py
    ├── engines/                    # WRITE side (kept separate per engine)
    │   ├── base.py                 # MaintenanceEngine interface (probe + render + execute)
    │   ├── trino/
    │   │   ├── client.py           # connection per coordinator
    │   │   ├── load.py             # system.runtime.queries probe
    │   │   ├── sql.py              # Trino SQL renderer
    │   │   └── engine.py
    │   └── spark/
    │       ├── emr.py              # EMR Serverless submit/poll (boto3)
    │       ├── sql.py              # Spark SQL renderer
    │       └── engine.py
    ├── planner/
    │   ├── partitions.py           # transform detection, predicate building
    │   ├── chunking.py             # GB-budget, partition-cap packer
    │   └── planner.py              # build MaintenancePlan (mode-aware)
    ├── cost/
    │   └── model.py                # pure cost + savings-projection math (no I/O) — see §16
    ├── scanner/
    │   ├── analyze.py              # PyIceberg manifest scan (port of stats batch)
    │   ├── health.py               # score/grade + thresholds
    │   ├── cost.py                 # storage cost + metadata-precise byte accounting (Tier 0/1)
    │   ├── orphans.py              # opt-in bounded storage LIST -> orphan bytes (Tier 2)
    │   └── run.py                  # chunked/resumable entrypoint (persists table_cost)
    ├── scheduler/
    │   ├── rules.py                # selection rule evaluation + effective-preset resolution
    │   └── scheduler.py            # cron eval -> runs -> jobs
    ├── governor/
    │   ├── admission.py            # capacity math (caps, budget, off-peak, cooldown, deadline)
    │   └── governor.py             # wave loop, dispatch, finalize
    ├── worker/
    │   └── worker.py               # consume job -> plan -> engine execute -> audit
    ├── reporting/
    │   ├── report.py               # HTML report (port) + Slack
    │   └── alerts.py               # drift/cost alerts
    ├── api/
    │   ├── app.py                  # FastAPI app factory
    │   ├── deps.py / security.py
    │   └── routers/                # sources, destinations, presets, assignments, tables,
    │                               # maintenance, runs, dashboards, ws
    └── queue/
        ├── redis_queue.py          # enqueue/dequeue, SKIP-LOCKED-style claim
        └── locks.py                # leader election + per-table locks
```

> **Rule of thumb:** anything that produces *Trino SQL* lives in `engines/trino/sql.py`; anything that
> produces *Spark SQL* lives in `engines/spark/sql.py`. The Planner never emits SQL strings.

---

## 2. Configuration (`cryo/config.py`)

`pydantic-settings`, env-driven (12-factor). Connection details for sources/destinations are stored
in the DB (encrypted secrets), not env — env is only for platform infra.

```python
class Settings(BaseSettings):
    database_url: str            # postgresql+psycopg://...
    redis_url: str               # redis://...
    secret_key: str              # JWT + field encryption
    environment: str = "dev"
    # scanner
    scan_num_chunks: int = 4
    scan_small_file_mb: float = 89.6          # 128 * 0.70 (parity with today)
    scan_needs_compaction_threshold: int = 128
    # cost & savings model (see §16)
    cost_price_per_gb_month: float = 0.023    # S3 Standard (parity); override per source region
    cost_use_gib: bool = True                 # True=GiB (1024^3, parity) | False=GB (1e9, true billing)
    cost_scan_tier: str = "metadata"          # per-scan default: heuristic | metadata | storage_truth
    cost_scan_max_snapshots: int = 200        # bound Tier-1 all-snapshot accounting; else -> heuristic
    cost_scan_max_manifests: int = 5000       # bound distinct manifests read for accounting
    cost_full_scan_every_hours: int = 168     # Tier-2 (orphan) cadence; 0 = only on demand
    cost_orphan_min_age_hours: int = 72       # ignore recently-written files as potential orphans
    cost_scan_max_list_keys: int = 1_000_000  # Tier-2 LIST guard; above -> orphan reported "unknown"
    default_retention_days: int = 7           # datalake-baseline expiry projection (parity: 7d)
    default_retain_last: int = 1
    s3_get_usd_per_1k: float = 0.0004         # request-cost model for optimize query savings
    s3_list_usd_per_1k: float = 0.005
    query_gets_per_file: float = 1.0          # GETs per data file per query (calibratable)
    # governor defaults (overridable per engine/preset)
    # Equal start/end (default 0/0) disables the off-peak gate — heavy modes anytime.
    offpeak_start_ist: int = 0
    offpeak_end_ist: int = 0
    default_per_replica_optimize_cap: int = 5
    wave_wait_sec: int = 300
```

Secrets for sources/destinations are encrypted at rest (Fernet/KMS) in their DB rows.

---

## 3. Data model (PostgreSQL)

All tables in schema `cryo`. Timestamps `timestamptz`. Flexible blobs as `jsonb`.

### 3.1 Connectivity

```sql
-- READ side: Iceberg catalogs
CREATE TABLE cryo.sources (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name          text UNIQUE NOT NULL,
    type          text NOT NULL,              -- 'rest' | 'hive' | 'glue' | 'polaris' | 'nessie'
    config        jsonb NOT NULL,             -- uri, warehouse, region, catalog name...
    secret_ref    text,                       -- encrypted credentials ref
    enabled       boolean NOT NULL DEFAULT true,
    maintenance_schema_names jsonb NOT NULL DEFAULT '[]'::jsonb,
                                              -- optional allowlist of Iceberg namespaces Cryo may
                                              -- scan and schedule for maintenance; empty = all
    created_at    timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now()
);

-- WRITE side: engines where maintenance executes
CREATE TABLE cryo.destinations (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name            text UNIQUE NOT NULL,
    engine          text NOT NULL,            -- 'trino' | 'spark_emr'
    config          jsonb NOT NULL,           -- trino: {coordinators:[...], port, user, catalog,
                                              --         catalog_bindings:[{source_id, trino_catalog?}],
                                              --         session:{...}, per_replica_cap}
                                              -- spark_emr: {application_id, role_arn, s3_logs,
                                              --             catalog_conf:{...}, slot_cap}
    secret_ref      text,
    offpeak_start   int,                       -- optional per-engine override (IST hour)
    offpeak_end     int,
    enabled         boolean NOT NULL DEFAULT true,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now()
);
```

### 3.2 Datalake (read side, produced by Scanner)

```sql
CREATE TABLE cryo.tables (
    id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    source_id        uuid NOT NULL REFERENCES cryo.sources(id),
    schema_name      text NOT NULL,
    table_name       text NOT NULL,
    first_seen_at    timestamptz NOT NULL DEFAULT now(),
    is_active        boolean NOT NULL DEFAULT true,
    removed_from_catalog_at timestamptz,         -- #120 soft delete: scanner found it gone from
                                              -- the catalog; cleared when the table is listed again
    removed_reason   text,                       -- e.g. 'not_found_in_catalog: <source>/<schema>'
    UNIQUE (source_id, schema_name, table_name)
);
```

Periodic loaders that load a table by name (layout analyzer and effectiveness check, property
autopilot, commit watcher) recognise a catalog "no such table" error through
`cryo.sources.missing.is_missing_table_error` and call `note_missing_table` (#561): one INFO
line, `cryo_table_load_skipped_total{component,reason}`, and the existing
`maintenance_retry_after` hold with reason `table_missing_from_catalog`. Their candidate
queries filter `is_active` and `table_not_held_missing()`. Tombstoning stays with the scan
reconcile above; the hold only stops per-tick retries until then.

Hard purge of tombstones is opt-in (#330, `removed_table_purge_after_days`, default off;
`cryo/db/repositories/removed_table_purge.py`). It deletes the `tables` row and relies on
foreign keys: every FK that a delete reaches from `cryo.tables` (directly or through a
cascade) has an `ON DELETE` action. A NOT NULL reference cascades (stats, jobs, intents,
query patterns, lineage). A nullable one is `SET NULL` (`audit_log.table_id`/`job_id`,
`query_logs`, AI and failure diagnostics), so the audit trail outlives the table. A new FK
to `tables`, `jobs` or a cascaded child must declare `ondelete`;
`tests/test_removed_table_purge_330.py` fails otherwise.

`TableRead` (API) exposes derived catalog fields without denormalizing them into `cryo.tables`:

- `catalog_name` — engine/catalog display name from the parent source config
- `source_name` — Cryo source record name
- `qualified_table_name` — `catalog.schema.table` for display, logs, and maintenance plans

```sql
-- latest stats (1 row per table; upserted each scan) — superset of iceberg_compaction_scan
CREATE TABLE cryo.table_stats (
    table_id                       uuid PRIMARY KEY REFERENCES cryo.tables(id) ON DELETE CASCADE,
    scan_at                        timestamptz NOT NULL,
    needs_compaction               boolean NOT NULL,
    compaction_priority            text NOT NULL,           -- HIGH | MEDIUM | LOW
    grade                          text NOT NULL,           -- A..F
    overall_score                  int  NOT NULL,
    total_files                    bigint NOT NULL,
    small_files_count              bigint NOT NULL,
    total_partitions               int,
    max_files_per_partition        int,
    avg_files_per_partition        double precision,
    partition_skew_ratio           double precision,
    total_records                  bigint,
    total_size_gb                  double precision NOT NULL,
    avg_file_size_mb               double precision,
    total_snapshots                int,
    total_delete_files             int,
    delete_file_pct                double precision,
    last_snapshot_committed_at     timestamptz,             -- latest Iceberg commit; indexed for freshness
    manifest_count                 int,
    partition_col                  text,
    partition_col_type             text,
    write_distribution_mode        text,
    has_sort_order                 boolean,
    target_file_size_bytes         bigint,
    estimated_monthly_s3_cost_usd  double precision,        -- Tier-0 heuristic (parity, always set)
    -- cost/savings summary (denormalized from table_cost for cheap explorer filter/sort)
    projected_monthly_s3_cost_usd  double precision,        -- after standard maintenance
    projected_savings_usd_month    double precision,        -- current - projected (storage)
    reclaimable_bytes              bigint,                  -- expire + orphan + optimize + manifests
    query_count_30d                bigint DEFAULT 0,        -- from query metrics (ranking)
    raw                            jsonb                    -- full stats dict for forward-compat
);
CREATE INDEX ON cryo.table_stats (last_snapshot_committed_at);

-- per-partition rewrite detail (drives the partition-aware planner)
CREATE TABLE cryo.table_partitions (
    id                              bigserial PRIMARY KEY,
    table_id                        uuid NOT NULL REFERENCES cryo.tables(id) ON DELETE CASCADE,
    scan_at                         timestamptz NOT NULL,
    partition_value                 text,
    files_per_partition             int,
    small_files_in_partition_count  int,
    partition_size_gb               double precision,
    compaction_status               text                    -- 'F' (needs) | 'T'
);
CREATE INDEX ON cryo.table_partitions (table_id, scan_at);

-- time series for drift/trend
CREATE TABLE cryo.table_stats_history (
    id                  bigserial PRIMARY KEY,
    table_id            uuid NOT NULL REFERENCES cryo.tables(id) ON DELETE CASCADE,
    scan_at             timestamptz NOT NULL,
    small_files_count   bigint,
    total_files         bigint,
    total_size_gb       double precision,
    grade               text,
    overall_score       int
);
CREATE INDEX ON cryo.table_stats_history (table_id, scan_at);

-- precise cost & savings breakdown (1 row per table, upserted by Scanner) — see §16
CREATE TABLE cryo.table_cost (
    table_id                    uuid PRIMARY KEY REFERENCES cryo.tables(id) ON DELETE CASCADE,
    scan_at                     timestamptz NOT NULL,
    precision                   text NOT NULL,             -- heuristic | metadata | storage_truth
    price_per_gb_month          double precision NOT NULL,
    -- storage decomposition (bytes)
    live_bytes                  bigint NOT NULL,           -- referenced by current snapshot
    dead_bytes                  bigint NOT NULL,           -- referenced only by expirable snapshots
    metadata_bytes              bigint NOT NULL,           -- manifests + lists + metadata.json + stats
    orphan_bytes                bigint,                    -- NULL unless storage_truth tier ran
    listed_bytes                bigint,                    -- actual LIST total; NULL unless Tier 2
    last_full_cost_scan_at      timestamptz,               -- last time the orphan LIST ran
    -- reclaim by operation (bytes) — disjoint by construction (no double counting)
    reclaim_expire_bytes        bigint NOT NULL DEFAULT 0,
    reclaim_orphan_bytes        bigint NOT NULL DEFAULT 0,
    reclaim_optimize_bytes      bigint NOT NULL DEFAULT 0, -- delete-file merge reclaim
    reclaim_manifests_bytes     bigint NOT NULL DEFAULT 0,
    -- money
    current_monthly_cost_usd        double precision NOT NULL,
    projected_monthly_cost_usd      double precision NOT NULL,
    projected_savings_usd_month     double precision NOT NULL,
    query_request_savings_usd_month double precision NOT NULL DEFAULT 0,  -- optimize, request-cost est.
    raw                         jsonb                      -- assumptions + per-op + per-snapshot detail
);

-- cost trend (savings realized/available over time)
CREATE TABLE cryo.table_cost_history (
    id                          bigserial PRIMARY KEY,
    table_id                    uuid NOT NULL REFERENCES cryo.tables(id) ON DELETE CASCADE,
    scan_at                     timestamptz NOT NULL,
    current_monthly_cost_usd    double precision,
    projected_savings_usd_month double precision,
    reclaimable_bytes           bigint,
    precision                   text
);
CREATE INDEX ON cryo.table_cost_history (table_id, scan_at);
```

> **Reclaimed-bytes sources (#538)**: every reclaim audit row with bytes carries
> `result_metrics.bytes_source` (`engine` | `scan_estimate` | `scan_confirmed`). Spark expire and
> orphan removal are priced from stored scan data by `cryo/maintenance/reclaim_measure.py`:
> `TableCost.raw.metadata.expire_ledger` (`snapshot_ts_ms`, `dead_bytes_by_last_ref_ms`) and
> `TableCost.raw.orphan_ledger` (`bytes_by_day`). The next scan confirms them in
> `persist_table_cost`. Realized totals use one function,
> `impact_signals.realized_bytes_summary`. `cryo.s3_bucket_status` caches per-bucket versioning
> and noncurrent-expiration state for the cost API. See `docs/cost-savings.md`.
>
> **Realized savings**: after a maintenance job, the Worker records `actual_bytes_freed` per
> operation on `cryo.audit_log` (new nullable column) so the UI can show *predicted vs realized*
> and the model can self-calibrate. This is additive to §3.4's `audit_log`.
>
> On Trino the value is the drop in `SUM(file_size_in_bytes)` over `catalog.schema."table$files"`
> read just before and just after the statement (optimize, convert_deletes, expire_data). These
> two live `$files` reads are the only exception to the no-live-scans rule, are best-effort (any
> failure leaves the value null), and never feed the planner. Trino `expire_snapshots` is not
> diffed: `$files` lists only the current snapshot, and expiry deletes files that only older
> snapshots hold, so the diff is always about zero. The engine leaves it null and
> `cryo/maintenance/reclaim_measure.py` prices it from the scan's expire ledger
> (`bytes_source: scan_estimate`), the same as Spark; the next scan confirms it (#591).

### 3.3 Presets, rules, assignments (binding layer)

```sql
CREATE TABLE cryo.presets (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name            text UNIQUE NOT NULL,           -- e.g. 'spark-large', 'trino-standard'
    description     text,
    destination_id  uuid NOT NULL REFERENCES cryo.destinations(id),
    mode            text NOT NULL DEFAULT 'standard', -- light | standard | deep
    operations      jsonb NOT NULL,                 -- ordered: ["optimize","expire_snapshots",...]
    params          jsonb NOT NULL DEFAULT '{}',    -- thresholds: file_size_mb, retention_days,
                                                    -- min_small_files, max_chunks,
                                                    -- retention_days, … (chunk_size_gb is
                                                    -- runtime-derived for native; planner
                                                    -- default 100 when unset)
                                                    -- max_partitions_per_chunk, retain_last
    schedule_cron   text,                            -- null = manual only
    priority        int NOT NULL DEFAULT 100,        -- higher wins when multiple rules match
    enabled         boolean NOT NULL DEFAULT true,
    guardrails      jsonb NOT NULL DEFAULT '{}',     -- max_table_files, max_table_gb, cooldown_hours
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now()
);

-- rule-based auto-matching (e.g. size_gb > 100 -> spark-large)
CREATE TABLE cryo.preset_rules (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    preset_id   uuid NOT NULL REFERENCES cryo.presets(id) ON DELETE CASCADE,
    predicate   jsonb NOT NULL,   -- structured filter (see §6.2): schema glob, size, small files...
    enabled     boolean NOT NULL DEFAULT true
);

-- explicit assignment (UI "select all matching -> assign"); overrides rules
CREATE TABLE cryo.table_assignments (
    table_id    uuid PRIMARY KEY REFERENCES cryo.tables(id) ON DELETE CASCADE,
    preset_id   uuid NOT NULL REFERENCES cryo.presets(id) ON DELETE CASCADE,
    assigned_by text,
    assigned_at timestamptz NOT NULL DEFAULT now(),
    pinned      boolean NOT NULL DEFAULT true   -- pinned beats rules
);
```

**Effective preset** for a table (`cryo/scheduler/rules.py::effective_preset`) =
1. its **pinned assignment** (`provenance = "assignment"`), else
2. the **highest-priority enabled rule** that matches its latest stats (`"rule"`, or
   `"rule_after_stale_pin"` when its pin points at a disabled/missing preset), else
3. the tenant's **default preset** (`is_default = true`, `"default"`), else none (`"none"`).

Ephemeral tables (`temp`/`tmp`/`scratch` schemas, `__dbt_tmp`, `_tmp` suffixes...) are never
rule-matched or defaulted; pins still win. Default routing is implicit: no `table_assignments`
row is written, so pinning or a matching rule moves a table off the default and unpinning moves
it back. `GET /api/v1/sla-status` reports the same value per row as `preset_provenance`;
its `has_preset` is `preset_provenance != "none"`, so a default-routed table counts as covered
and the SLA page labels it "Default preset" rather than "Assigned".

**Paused vs disabled (#119).** `presets.paused = true` holds the preset: it still wins
resolution (its tables keep showing it and are *not* re-routed), but the scheduler never lists
it as due and `build_scheduled_run` creates no jobs. Manual runs on it return 409 unless the
request sets `override_pause` (audited as `preset_pause_overridden`). `enabled = false` retires
the preset: pins to it fall through to rules, then the default. Pausing the default preset holds
every default-routed table; unsetting it (no replacement) leaves them with provenance `none`.
A default preset must have a `schedule_cron` (API returns 400 otherwise); migration
`20261026_1710` fills `0 2 * * *` on a default preset that has none. `POST
/presets/{id}/pause|resume|set-default|unset-default` (admin) and the same switches via `PATCH`
write one `audit_log` row each (actor, before/after, affected-table count). The scanner reports
`new_tables_on_default` in the scan run summary and audits `table_auto_assigned_default` per
new table (capped at 1,000 rows per scan chunk).

Bootstrap (migration `20260706_0011`, updated `20260707_0020`, `20260708_0022`,
`20260709_0026`): destination `native-datafusion` (`engine = native`,
`config.engine_impl = go` after backfill) and preset `default-native-deep`
(`mode = deep`, `is_default = false`, manual runs only when explicitly selected;
params include `retain_last = 4`; `chunk_size_gb` is derived at runtime from pod memory).

### 3.4 Runs, jobs, audit (write side)

```sql
CREATE TABLE cryo.runs (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    kind          text NOT NULL,                 -- see RunKind taxonomy below
    preset_id     uuid REFERENCES cryo.presets(id),
    trigger       text,                          -- user / cron / scan / mcp / api / layout-recommendation-apply
    status        text NOT NULL DEFAULT 'running',
    deadline_at   timestamptz,
    created_at    timestamptz NOT NULL DEFAULT now(),
    finished_at   timestamptz,
    summary       jsonb                          -- {ok, failed, deferred, skipped}
);

CREATE TABLE cryo.jobs (
    id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    run_id         uuid NOT NULL REFERENCES cryo.runs(id) ON DELETE CASCADE,
    table_id       uuid NOT NULL REFERENCES cryo.tables(id),
    destination_id uuid NOT NULL REFERENCES cryo.destinations(id),
    mode           text NOT NULL,
    plan           jsonb,                         -- the MaintenancePlan (operations + predicates)
    status         text NOT NULL DEFAULT 'queued',-- queued|admitted|running|succeeded|failed|skipped|deferred
    engine_ref     text,                          -- trino query id / EMR jobRunId
    replica        text,                          -- which Trino coordinator
    started_at     timestamptz,
    finished_at    timestamptz,
    error          text,
    operations     jsonb,                         -- explicit subset when dedupe trimmed the job; NULL = mode/run decides
    dedupe_key     text                           -- canonical effective operations; NULL = exempt (forced)
);
CREATE INDEX ON cryo.jobs (run_id, status);
-- one active job per (table, operation set); race backstop for the dedupe check
CREATE UNIQUE INDEX ux_jobs_active_table_ops ON cryo.jobs (table_id, dedupe_key)
    WHERE status IN ('queued','admitted','running','deferred') AND dedupe_key IS NOT NULL;

-- supersedes iceberg_maintenance_log
CREATE TABLE cryo.audit_log (
    id           bigserial PRIMARY KEY,
    ts           timestamptz NOT NULL DEFAULT now(),
    table_id     uuid REFERENCES cryo.tables(id),
    job_id       uuid REFERENCES cryo.jobs(id),
    action       text NOT NULL,                   -- expire_snapshots|optimize|remove_orphan_files|...
    status       text NOT NULL,                   -- OK | SKIPPED | FAILED
    engine       text,                            -- trino | spark_emr
    detail       text,
    duration_ms  bigint
);
CREATE INDEX ON cryo.audit_log (table_id, ts);

-- Deequ-style declarative rules checked from stored scan metadata (cryo/quality/constraints.py)
CREATE TABLE cryo.quality_constraints (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    table_id     uuid NOT NULL REFERENCES cryo.tables(id) ON DELETE CASCADE,
    name         text NOT NULL,
    kind         text NOT NULL,        -- size | completeness | range | size_change | freshness
    field_id     int,                  -- Iceberg field id; column kinds only
    column_name  text,                 -- display only; identity is field_id
    params       jsonb NOT NULL DEFAULT '{}',
    severity     text NOT NULL DEFAULT 'error',   -- error alerts; warning only shows
    enabled      boolean NOT NULL DEFAULT true,
    created_by   text,
    created_at   timestamptz NOT NULL DEFAULT now(),
    updated_at   timestamptz NOT NULL DEFAULT now(),
    UNIQUE (table_id, name)
);

-- Metrics repository: one row per rule per scanned snapshot, newest 100 per rule
CREATE TABLE cryo.quality_constraint_results (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    constraint_id uuid NOT NULL REFERENCES cryo.quality_constraints(id) ON DELETE CASCADE,
    table_id      uuid NOT NULL REFERENCES cryo.tables(id) ON DELETE CASCADE,
    evaluated_at  timestamptz NOT NULL,
    snapshot_id   bigint,              -- results are as of the scanned snapshot
    scanned_at    timestamptz,
    status        text NOT NULL,       -- passed | failed | unknown (missing metrics never pass)
    observed      jsonb NOT NULL DEFAULT '{}',
    reason        text,
    evidence      jsonb NOT NULL DEFAULT '{}'
);
CREATE INDEX ON cryo.quality_constraint_results (constraint_id, evaluated_at);
```

#### 3.4.1 `MaintenanceRun.kind` — canonical taxonomy

The `runs.kind` column is a free-text label written by the originating subsystem.
Verified observed values (live production, July 2026):

| `kind` value | Origin | Display in UI | Counted as |
|---|---|---|---|
| `"adhoc"` | Operator-triggered via API, MCP, layout-recommendation-apply (`cryo/api/routes.py:1469`, `cryo/api/extensions_helpers.py:267`, `cryo/api/routes_smart_maintenance.py:520`) | "Ad hoc" | Maintenance |
| `"scheduled"` | Cron-tick emission from the Scheduler (`cryo/db/repositories/scheduler_store.py:102`, `lld.md` §9 loop) | "Scheduled" | Maintenance |
| `"scan"` | Scanner-triggered batch (`cryo/db/repositories/datalake.py:753`) | "Scan" | Scan |

**Important:** `kind` is **not** an enum. Adding new values (e.g. a future
`"workflow"` for multi-step composite jobs) is non-breaking at the DB layer
because the column is `text NOT NULL` with no CHECK constraint. The UI must
therefore treat unknown values as "Other" rather than throwing.

**Display contract** (`web/src/components/status.tsx` and
`web/src/lib/operations.ts`): every operator-facing surface that renders a run
must look `kind` up through a single shared `formatRunKind(kind: string)`
helper so the label, color token, and icon stay consistent. The frontend
"Operations" IA merger (Part 1G of the frontend revamp plan) unified scan and
maintenance runs under `/operations/runs/:runId` — the distinction between
`"scan"` and `"adhoc"`/`"scheduled"` is preserved by the helper so the unified
page can show the correct workflow breadcrumb (`Operations › Scanner › Run …`
vs `Operations › {preset name} › Run …`).

**Filter taxonomy** (Operations Home run feed, `/operations`):
- `kind = scan` → "Scanner"
- `kind IN (adhoc, scheduled)` → "Maintenance"
- Default operator filter during incidents: `status = failed` (no `kind` filter, per Part 1E)

#### 3.4.2 `MaintenanceRun.status` — maintenance run lifecycle

`scheduled` (future `scheduled_at`) → `queued` → `running` → `succeeded | partial | failed`,
or `cancelled` from any open status.

- Runs are created `queued` (or `scheduled`). `SQLJobStore.mark_status` moves a `queued` run
  to `running` the first time one of its jobs is marked `admitted` or `running`, with one
  conditional `UPDATE ... WHERE status = 'queued'`, so concurrent admissions are idempotent
  and a `scheduled`, `cancelled` or finished run is never reopened.
- `finalize_open_runs` closes runs from either `queued` or `running`: a run whose jobs all
  ended without being admitted (skipped, deferred) never reaches `running`.
- An operation-scoped batch pass (`python -m cryo.maintenance.run --operations
  expire_snapshots`, #443) plans with `requested_operations`, ranks by `total_snapshots`,
  and packs at most `maintenance_ops_batch_size` tables per lane (`plan_batched_lanes`).
  Its jobs carry `plan.batch_operations` and are excluded from `job_starts_cooldown`.
  Per-table SQL, audit rows, locks and failure isolation are those of the full pass.
- Batch lanes resolve each table's catalog config from its **source**, as the worker does:
  `apply_source_catalog_config` (`cryo/engines/spark/k8s.py`) is shared by
  `SparkK8sEngine.with_source_config` and the coordinator. The source's URI and warehouse
  win, and its S3 keys apply when the destination has none (#569). Tables whose sources
  resolve differently get separate lanes (`LaneSpec.cfg`), with `max_lanes` split across
  the groups. A table with no source fails with one error and never reaches a lane.
- Batch runs (`cryo/maintenance/coordinator.py`) and smart-maintenance runs are created
  `running` directly. Scan runs use `accepted | queued | running` and their own terminal
  statuses (`cryo/db/repositories/scanner.py`).
- The `stuck_runs` health check treats every non-terminal status (`scheduled`, `accepted`,
  `queued`, `running`) as open and measures age from `scheduled_at` when set, else
  `created_at`.

---

## 4. Domain enums & DTOs (`cryo/domain`)

```python
class OperationType(str, Enum):
    EXPIRE_SNAPSHOTS = "expire_snapshots"
    REMOVE_ORPHAN_FILES = "remove_orphan_files"
    CONVERT_EQUALITY_DELETES = "convert_equality_deletes"
    CONVERT_DELETES = "convert_deletes"
    OPTIMIZE = "optimize"                 # = rewrite_data_files
    OPTIMIZE_MANIFESTS = "optimize_manifests"  # = rewrite_manifests
    COMPUTE_STATISTICS = "compute_statistics"
    REWRITE_POSITION_DELETES = "rewrite_position_deletes"
    EXPIRE_DATA = "expire_data"
    MIGRATE_PARTITION_SPEC = "migrate_partition_spec"  # on request only, approval-gated (§6.5)
    SET_TABLE_PROPERTIES = "set_table_properties"  # v3 property change job; in no mode, not in CORRECT_ORDER (#560)

class EngineType(str, Enum):
    TRINO = "trino"
    SPARK_EMR = "spark_emr"
    NATIVE = "native"
    FLINK = "flink"

class Mode(str, Enum):
    LIGHT = "light"; STANDARD = "standard"; DEEP = "deep"

class PartitionTransform(str, Enum):
    IDENTITY="identity"; DAY="day"; MONTH="month"; YEAR="year"; UNPARTITIONED="unpartitioned"

class CostPrecision(str, Enum):
    HEURISTIC = "heuristic"          # Tier 0: current-snapshot bytes + snapshot-overhead heuristic
    METADATA = "metadata"            # Tier 1: exact expiry/compaction/manifest reclaim from metadata
    STORAGE_TRUTH = "storage_truth"  # Tier 2: + orphan bytes from a bounded storage LIST

@dataclass
class PartitionPredicate:           # engine-agnostic; renderers turn this into a WHERE fragment
    base_column: str
    transform: PartitionTransform
    value: str                       # raw scan value (epoch-day int / 'YYYY-MM-DD' / identity str)
    col_type: str = ""

@dataclass
class Operation:
    type: OperationType
    params: dict                     # file_size_mb, retention_days, retain_last, ...
    predicates: list[PartitionPredicate] | None = None   # for chunked optimize (one chunk)

@dataclass
class MaintenancePlan:
    table_ref: str                   # catalog.schema.table
    mode: Mode
    operations: list[Operation]      # ordered, possibly multiple OPTIMIZE chunks
    notes: list[str]

@dataclass(frozen=True)
class StorageBreakdown:               # produced by the Scanner (bytes); input to the cost model
    live_bytes: int                   # referenced by current snapshot
    dead_bytes: int                   # referenced only by expirable snapshots
    metadata_bytes: int               # manifests + manifest lists + metadata.json + stats/puffin
    delete_bytes: int                 # delete files in current snapshot (merged by optimize)
    orphan_bytes: int | None = None   # None until the storage-truth tier runs
    listed_bytes: int | None = None   # actual LIST total (storage-truth tier only)

@dataclass(frozen=True)
class SavingsProjection:              # produced by cost/model.py (pure)
    precision: CostPrecision
    current_monthly_cost_usd: float
    projected_monthly_cost_usd: float
    projected_savings_usd_month: float
    reclaimable_bytes: int
    by_operation: dict[OperationType, float]      # usd/month saved, per op (disjoint)
    query_request_savings_usd_month: float = 0.0  # optimize only; request-cost estimate, shown apart
    assumptions: dict = field(default_factory=dict)
```

---

## 5. Sources (read side) — `cryo/sources`

```python
class SourceCatalog(Protocol):
    def list_tables(self) -> list[tuple[str, str]]: ...          # (schema, table)
    def load_table(self, schema: str, table: str): ...           # PyIceberg Table
```

- `rest.py`, `hive.py`, `glue.py` wrap `pyiceberg.catalog.load_catalog(...)` with the Source config.
- Table enumeration may also use Trino `information_schema` when a Trino destination is co-located
  (parity with `get_all_tables()` today), but the canonical path is PyIceberg from the Source.

---

## 6. Planner (`cryo/planner`) — the crown jewel, engine-agnostic

### 6.1 Inputs/outputs
- **Input:** table latest `table_stats` + `table_partitions` rows + `Mode` + resolved `params`.
- **Output:** a `MaintenancePlan` (ordered `Operation`s with structured `PartitionPredicate`s).
- **No engine I/O, no SQL strings.** Pure function → unit-testable.

### 6.2 Filter / predicate spec (shared by rules, explorer, planner)
A single JSON predicate grammar powers UI filters, preset rules, and bulk selection:
```json
{ "all": [
    {"field": "schema_name", "op": "in", "value": ["mart"]},
    {"field": "total_size_gb", "op": ">", "value": 100},
    {"field": "small_files_count", "op": ">=", "value": 1000},
    {"field": "grade", "op": "in", "value": ["D","F"]}
] }
```
Compiled to SQLAlchemy filters for the explorer/selection, and evaluated in-memory for rule matching.
Fields = columns of `table_stats` (+ `schema_name`/`table_name`), including the denormalized cost
summary fields `projected_savings_usd_month`, `projected_monthly_s3_cost_usd`, and
`reclaimable_bytes` — so "select all tables with projected savings > $50/mo → Run now" is one
selection spec. Ops: `=,!=,<,<=,>,>=,in,like,glob`.
Explorer-only storage fields (not usable in preset rules) come from `table_cost` through
`cryo/db/table_storage.py`, which Home's storage breakdown also uses: `live_bytes`,
`snapshot_bytes` (dead + retained history), `orphan_bytes` (null without an S3 listing),
`metadata_bytes`, `junk_bytes` (snapshot + orphans) and `bucket` (from `tables.location`).
They are sortable on `GET /tables`, and `bucket` is a `GET /tables/group-by` field.

### 6.3 OPTIMIZE planning algorithm (ported from `_partition_aware_optimize`)

Before any of the below: `optimize_min_interval_hours` (default 0, off) skips OPTIMIZE when
less than that many hours have passed since the table's last successful OPTIMIZE
(`hours_since_last_optimize`, populated by `_hours_since_last_optimize` for both the
single-table and scheduled paths). It does not apply when `delete_ratio_trigger` fires --
same reasoning as that trigger bypassing `min_small_files` itself: a high delete ratio needs
cleanup promptly, not on a schedule. Added because a preset's `min_small_files` can be low
enough (the seeded default preset uses 10) that ordinary daily file churn crosses it with
nothing meaningfully new to compact since the previous run (#617).
```
load partition_col, transform, table_small_files, table_total_size_gb, partitions
detect transform: suffix (_day/_month/_year) or $partitions introspection for date/timestamp
if unpartitioned:
    if table_small_files >= min_small_files -> 1 full-table OPTIMIZE (no predicates)
    else -> SKIP
elif table_total_size_gb <= chunk_size_gb:        # small-table bypass
    if table_small_files >= min_small_files -> 1 full-table OPTIMIZE
    else -> SKIP
    # chunk_size_gb is first capped at contended_chunk_size_gb (default 4) when the last
    # scan saw a regular overwrite/delete writer (§9.2), so such a table only takes the
    # bypass when it is that small.
else:
    candidates = partitions where small_files_in_partition_count >= min_small_files
    sort by (small_files DESC, size_gb ASC, value DESC)
    chunks = greedy_pack(candidates,
                         gb_budget=chunk_size_gb,
                         max_parts=max_partitions_per_chunk,
                         oversize_alone=True,
                         max_chunks=max_chunks)
    for chunk in chunks: emit OPTIMIZE Operation with chunk's PartitionPredicates
```
`chunking.py::greedy_pack` and `partitions.py::build_predicate` are direct ports of the Jinja logic,
now in testable Python. Transform → value mapping is preserved exactly (epoch-day math for `day`,
`(val//12, val%12)` for `month`, `val+1970` for `year`, identity equality otherwise).

### 6.4 Mode → operations (ported)
| Mode | Operations (in order) |
|------|-----------------------|
| light | `expire_snapshots` |
| standard | `optimize` (partition-aware), `expire_snapshots` |
| deep | `optimize` (partition-aware), `optimize_manifests`, `expire_snapshots`, `remove_orphan_files` |

**Deep is the default (#541).** New presets default to `mode = deep`, and migration
`20261113_1300` switches the seeded `default-spark-compact` preset from standard to deep only
when every seeded column (mode, operations, params, guardrails, description) is unchanged; an
edited default is left alone. Standard never planned orphan or manifest work, so a fleet on the
old default never removed orphans. The operation order is unchanged (parity call-out, AGENTS.md §5).

Two gates keep a nightly deep run cheap:

- **Orphan cadence** (`cryo/planner/orphan_cadence.py`, applied by
  `execution.gate_scheduled_orphan_removal`). `remove_orphan_files` is planned for a table at
  most once per `orphan_removal_cadence_days` (default 7; preset `params.orphan_cadence_days`
  overrides; 0 disables), counted in UTC days from the table's last successful
  `remove_orphan_files` audit row. Within that, a table runs only on its stagger slot,
  `crc32(table_id) mod N == epoch_day mod N`, so each night lists ~1/N of the fleet. A table
  never cleaned whose last listing found `>= orphan_catchup_min_bytes` orphan bytes
  (`TableCost.orphan_bytes`, else `reclaim_orphan_bytes`) runs ahead of its slot once; the
  scheduler's existing reclaimable-bytes ranking puts the largest backlogs first under the
  run's table cap. Skips leave a plan note with the next due date. Tables whose estimated root
  object count (referenced files + orphan bytes / average file size) exceeds
  `orphan_max_listing_keys` (default 5,000,000) are skipped with a note, since the listing runs
  on one Spark driver whose heap is capped at 4 GiB. Orphan retention is raised to at least 7
  days. An explicit `requested_operations` naming the op bypasses cadence and stagger only.
- **Manifest need.** Deep `optimize_manifests` is planned only when the scan's `manifest_count`
  is unknown or `>= params.min_manifests` (default 100, the checklist's manifest-bloat yellow).
  `manifest_only` mode and explicit requests are not gated.

The shared-location gate (fail closed when the overlap lookup fails), `gc.enabled=false`,
governor admission, per-table locks and deadlines are unchanged and still apply after cadence.

Operation order is enforced for correctness: compact first, then rewrite manifests, then
expire and remove orphans last, so a single run reclaims the space its own compaction freed.
`compute_statistics` (when enabled) runs immediately after `optimize`, because Puffin blobs
reference specific data files and would be stale otherwise.

The canonical sequence lives in exactly one place — `CORRECT_ORDER` in
`cryo/planner/guardrails.py`. `build_plan` sorts by it rather than hand-appending, presets are
normalised into it on write and read, and `web/src/lib/operationOrder.ts` mirrors it for the UI.

`migrate_partition_spec` sits between `rewrite_position_deletes` and `optimize` in
`CORRECT_ORDER` but belongs to no mode in `MODE_OPERATIONS` (§6.5).

### 6.5 Partition spec migration (`migrate_partition_spec`, #289)
After a partition spec change Iceberg writes new files with the default spec, and every older
file keeps the spec it was written with until something rewrites it. Routine `optimize` never
does: it picks partitions by small-file count, and an old-spec partition of well-sized files
has none.

**Scanner.** Both scanners read each data file's partition tuple with *its own* spec's fields
(not the default spec's), key older-spec rows as `spec=<id>/<key>`, and persist that spec's
fields on the row (`partition_fields`, `partition_spec_id`). Before this, the Go scanner
collapsed old-spec files into one `<nil>` bucket and the Python scanner mislabelled their
values. `raw["spec_migration"]` records `default_spec_id` and the old-spec
`old_spec_partitions` / `old_spec_files` / `old_spec_bytes` (data files only), computed over
every partition before the stored-row cap.

**Planner.** `_spec_migration_operations` plans only when `requested_operations` names the
operation. It selects rows whose `partition_spec_id` differs from `default_spec_id`, whatever
their small-file count; builds each predicate from the row's own fields (void fields of a
dropped column are left out); skips archived and delete-only partitions and unrenderable
predicates with a note; and packs them with `greedy_pack` under optimize's guardrails (write-aware
`chunk_size_gb`, `max_partitions_per_chunk`, `max_chunks`, oversize alone). Files written before
the table was partitioned carry no partition values, so only a whole-table rewrite reaches them,
planned only within the chunk budget. Each operation carries the resolved optimize params plus
`rewrite_all: true`.

**Approval.** `requires_approval` covers it by default. `job_store._job_record` sets
`params["approved_operations"]` from approved, unexecuted, unexpired `ApprovalRequest` rows
(never from a preset or override), and `build_execution_plan`'s `gate_unapproved_operations`
drops the operation with a note when none covers it. The governor's approval gate reads a stored
plan, which a job does not have at first admission, so this gate is the one that holds. The
first OK audit row marks the request executed: one approval covers one run.

**Engines.** Spark renders `rewrite_data_files(strategy => 'binpack', where => <old-spec
filters>, options => map('target-file-size-bytes', …, 'rewrite-all', 'true', …))` with no
`output-spec-id` (the default spec, even if it changed after the scan) and no table-property or
sort side effects. Default-spec files the filter also matches are rewritten too. Trino is
unsupported: `OPTIMIZE … WHERE` is enforced only when every spec still in use can enforce the
filter, and an old-spec partition filter cannot be, so `gate_engine_unsupported` drops it and the
renderer raises. The native engine routes it to its Spark fallback.

**API and UI.** `GET /tables/{id}/spec-migration` returns the counts, the live approval, the
baseline from the latest request's impact preview, the last run and whether the destination
engine can run it. `POST /tables/{id}/spec-migration/approval-request` (operator) creates the
request; an editor approves it under Decisions. `POST /tables/{id}/maintenance/operations` with
`migrate_partition_spec` returns 409 without an approved request. The Maintain tab's spec
migration card shows the remaining partitions, files and bytes, progress against the baseline,
and the request/run actions. The Path to grade A advisor lists old-spec partitions as their own
step and says a layout change's projection holds only after the migration.

**GC gate.** `build_execution_plan` drops `expire_snapshots` and `remove_orphan_files` when the
scan shows `gc.enabled` is false, and records a note on the plan. It reads
`raw.iceberg_properties["gc.enabled"]` with Java `Boolean.parseBoolean` semantics (only `true`,
case-insensitive, keeps GC on), and falls back to `raw.gc_enabled`. Compaction and manifest rewrite
are unaffected. GC off signals that the table's files may be shared, so deleting them is never
safe. Iceberg's own expire and orphan actions refuse such tables, and the gate keeps every engine
path consistent with that.

**External-files detection and gate (#618).** A table can be registered on files Iceberg never
wrote -- most often a Redshift `UNLOAD` or another external tool's output, added via
`add_files` and left living in the table root rather than under `<location>/data/`. Nothing
stops that other system from later replacing or removing the file, and Cryo's own orphan
cleanup had no signal that it should leave such files alone.

- **Detect** (`cryo/scanner/analyze.py::analyze_table`, `cryo/scanner/orphans.py::
  is_external_data_file`). For every live data file, the scanner compares its `file_path`
  against the table's own `<location>/data/` prefix, reusing `parse_s3_location`'s
  bucket/data-prefix split and `_normalize_s3_path`'s scheme-equivalence handling (so an
  `s3a://`-located table doesn't false-positive on an `s3://`-referenced file of its own).
  Non-S3 locations are treated as unknown, never as external. Counts land in
  `TableStats.raw`: `has_external_files` (bool), `external_files_count`, `external_files_bytes`.
- **Warn** (`TableStatsRead` computed fields of the same three names; Overview tab in
  `web/src/components/table-detail/OverviewTab.tsx`). The table page shows a warning banner
  with the count and size when `has_external_files` is true.
- **Orphan cleanup guard** (`cryo/planner/execution.py::gate_orphan_removal_on_external_files`,
  applied in `build_execution_plan` beside `gate_gc_disabled`). `remove_orphan_files` is
  dropped from the plan, with a note, whenever `has_external_files` is set -- same reasoning
  as `gate_orphan_removal_on_shared_location`: the engine's procedure lists the whole table
  root with no narrower prefix, so a file outside `data/` looks exactly like an orphan and
  gets deleted. `optimize`, `optimize_manifests`, and `expire_snapshots` are unaffected; they
  operate through table metadata and never delete a file another job placed outside `data/`.

Relocating such files into the table's own `data/` folder on compaction (so it stops depending
on them at all) is deliberately out of scope here -- proposed as a future opt-in, not a
behavior change forced on every table with external files today.

---

## 7. Engines (write side) — `cryo/engines`

### 7.1 Interface (`engines/base.py`)
```python
class MaintenanceEngine(Protocol):
    type: EngineType
    def probe_capacity(self) -> CapacitySnapshot: ...   # live load -> free slots
    def render(self, plan: MaintenancePlan) -> list[RenderedStatement]: ...  # dialect SQL
    def execute(self, stmt: RenderedStatement, ctx: ExecCtx) -> ExecResult: ...
    def session_setup(self) -> list[str]: ...           # SET SESSION ... (Trino) / conf (Spark)
```
`render()` is the ONLY place dialect SQL is produced; Trino and Spark have separate `sql.py`.

### 7.2 Trino renderer (`engines/trino/sql.py`) — parity with today
```python
# OPTIMIZE (chunked, partition-filtered)
ALTER TABLE {catalog}.{schema}.{table}
EXECUTE optimize(file_size_threshold => '{file_size_mb}MB')
[ WHERE {predicates joined by OR} ]

# expire
ALTER TABLE ... EXECUTE expire_snapshots(retention_threshold => '{retention}d', retain_last => {n})
# orphan
ALTER TABLE ... EXECUTE remove_orphan_files(retention_threshold => '{retention}d')
# manifests
ALTER TABLE ... EXECUTE optimize_manifests
```
Predicate rendering (transform-aware), examples:
- `month` → `(col >= DATE 'YYYY-MM-01' AND col < DATE 'next')`
- `day` (int epoch) → `(col >= DATE '1970-01-01' + INTERVAL 'N' DAY AND col < ... 'N+1' DAY)`
- `day` (date) → `(col >= DATE 'YYYY-MM-DD' AND col < DATE 'YYYY-MM-DD' + INTERVAL '1' DAY)`
- `year` → `(col >= DATE 'YYYY-01-01' AND col < DATE 'YYYY+1-01-01')`
- `identity` → `col = '<value>'`

Session setup before OPTIMIZE (ported): run `SET SESSION task_min_writer_count = 8` and
`SET SESSION writer_scaling_min_data_processed = '32MB'`. Trino does not expose
`<catalog>.target_max_file_size` as a session property in the local Trino 482 deployment; set
`iceberg.target-max-file-size=256MB` in the Iceberg catalog properties to control the writer target.
`optimize(file_size_threshold => ...)` remains the procedure threshold that selects candidate files
for rewrite.

Load probe (`engines/trino/load.py`): per-coordinator
```sql
SELECT count(*) FROM system.runtime.queries
WHERE state IN ('RUNNING','QUEUED') AND query LIKE '%EXECUTE optimize%'
  AND query NOT LIKE '%system.runtime.queries%'
```

### 7.3 Spark renderer (`engines/spark/sql.py`) — Iceberg stored procedures
Same plan → Spark SQL `CALL`s against the Iceberg catalog (`spark_catalog`/configured name):
```sql
-- OPTIMIZE == rewrite_data_files (partition filter via `where`, binpack target size via options)
CALL {cat}.system.rewrite_data_files(
  table => '{schema}.{table}',
  where => '{predicate sql}',
  options => map('target-file-size-bytes','{bytes}', 'min-input-files','{min}',
                 ['min-file-size-bytes','{params.min_file_size_mb}',]   -- binpack, < target
                 ['max-file-size-bytes','{target * params.max_file_size_ratio}',]  -- binpack, > 1.8x
                 'partial-progress.enabled','true', 'partial-progress.max-commits','{n}',
                 'max-concurrent-file-group-rewrites','{n}', 'rewrite-job-order','files-desc')
)
-- CONVERT_DELETES == rewrite_data_files(delete-file-threshold, ...[, 'remove-dangling-deletes','true'])
--   remove-dangling-deletes needs Iceberg >= 1.7: rendered only when params ask (batch does)
-- REWRITE_POSITION_DELETES
CALL {cat}.system.rewrite_position_delete_files(table=>'{schema}.{table}',
  options => map('partial-progress.enabled','true', 'partial-progress.max-commits','10',
                 'max-concurrent-file-group-rewrites','5', 'rewrite-job-order','files-desc'))
-- expire (protected snapshots: a tag, never a procedure; ";\n" = separate statement)
[ALTER TABLE {cat}.{schema}.{table} CREATE OR REPLACE TAG `cryo-protect-{id}` AS OF VERSION {id};]
CALL {cat}.system.expire_snapshots(table=>'{schema}.{table}', older_than => TIMESTAMP '{cutoff}', retain_last => {n}, stream_results => true)
-- orphan
CALL {cat}.system.remove_orphan_files(table=>'{schema}.{table}', older_than => TIMESTAMP '{cutoff}')
-- manifests
CALL {cat}.system.rewrite_manifests(table=>'{schema}.{table}')
-- COMPUTE_STATISTICS: compute_table_stats (a full-table NDV scan) only when compute_ndv is true;
-- bloom-filter columns become ALTER TABLE ... SET TBLPROPERTIES; nothing left = no statement
```
Every option key is checked by Iceberg against the action's valid-option set, so a renderer change
must only use keys the pinned Iceberg version accepts (see
`docs/SPARK_ENGINE_OPTIMIZATION_2026-09-25.md`).
The **same** `PartitionPredicate`s render to Spark SQL `where` strings (Spark accepts plain SQL date
literals: `col >= DATE '2025-05-18' AND col < DATE '2025-05-19'`, etc.). Chunking still applies
(one `rewrite_data_files` CALL per chunk) so big tables stay bounded on Spark too.

EMR Serverless adapter (`engines/spark/emr.py`): `boto3.client('emr-serverless')` →
`start_job_run(applicationId, executionRoleArn, jobDriver={sparkSubmit:{entryPoint: cryo_spark_runner.py,
sparkSubmitParameters: "--conf spark.sql.catalog... "}, ...})`; poll `get_job_run` until terminal;
fetch logs from the configured S3 location. Capacity = configured slot cap minus in-flight runs.

**Table properties on format-version 3 tables (#557, #560).** PyIceberg 0.11 raises
`NotImplementedError` on any commit to a v3 table, so `cryo/table_config/engine_route.py`
picks an engine destination for v3 property writes (the Path to A / Property recommendations
apply and the Config tab apply). The destination is the effective preset's destination if
capable, then its `sql_fallback_destination_id`, then any enabled Spark destination, then a
Trino destination bound to the source. No capable destination returns 409 and the UI hides
the apply action.

The change is not run inside the request (#560). `cryo/table_config/property_jobs.py`
creates a one-table adhoc run (no preset; `summary.operations = ["set_table_properties"]`,
`summary.table_properties = {set, remove, origin}`) and one job on the route's destination
(`operations = ["set_table_properties"]`, `dedupe_key = "set_table_properties"`,
`force_admit = true`), writes a `QUEUED` audit row carrying the job id, commits, and
enqueues. The API answers **202** with `status = "queued"`, `run_id` and `job_id`. A second
apply while one is active hits `ux_jobs_active_table_ops` and returns 409. The governor
admits it like other engine work: engine capacity, the per-table lock, pause, ABAC, PII and
QPP all apply; `force_admit` skips only the maintenance scheduling gates (cooldown, off-peak,
deadline, fleet GB budget), and the ROI gate skips property jobs. `job_store._job_record`
copies `summary.table_properties` into the job params; `build_execution_plan` sees
`requested_operations = ["set_table_properties"]` and calls
`planner/table_properties.py::build_property_plan`: one `SET_TABLE_PROPERTIES` operation with
`{"set": {...}}` and one with `{"remove": [...]}`, nothing else. Renderers:
`engines/spark/sql.py::_render_set_table_properties` (`ALTER TABLE ... SET TBLPROPERTIES` /
`UNSET TBLPROPERTIES IF EXISTS`, `\`-escaped literals) and
`engines/trino/sql.py::_render_set_table_properties` (only the keys in
`TRINO_ICEBERG_TABLE_PROPERTIES`, integer values, removals refused). Spark sizing is the
flat lightweight profile in local mode (`sizing._LIGHTWEIGHT_OPS`), and the Spark engine
does not retry a `ValidationException` / `AnalysisException` / `IllegalArgumentException`
for this operation. The worker audits each statement as `set_table_properties` and requests
the usual post-run rescan, which refreshes the stored properties. A finished property job
does not start the nightly cooldown (`selection.job_starts_cooldown`), and it is not a
reclaim action. The UI shows "Applying…" and polls `GET /jobs/{id}` until the job is
terminal. v1/v2 tables keep the synchronous PyIceberg path (200).
`CRYO_PYICEBERG_V3_WRITES=true` switches v3 back to PyIceberg once a release writes v3. The
property autopilot skips v3 tables (no engine job from a background sweep).

A tiny PySpark entrypoint (`cryo_spark_runner.py`, shipped to S3) receives the list of `CALL`
statements (as args/JSON) and executes them with the Iceberg-configured `SparkSession`.

---

## 8. Scanner (`cryo/scanner`) — port of `iceberg_table_stats_batch.py`

- `analyze.py`: per-table PyIceberg manifest stream (one pass, O(1) memory). Preserves: small-file
  thresholds (`128MB` compaction / `8MB` health), per-partition accumulation, delete-file metrics,
  manifest stats, properties, transform detection, `needs_compaction` + `priority` formulas.
- `health.py`: the exact `_compute_health_score` deductions (WARN −8 / CRIT −20) → score + A–F grade.
  *Fragmented partitions* (#518) grades **excess** files per partition, not the raw average:
  `avg_files_per_partition − max(1, ceil(avg_partition_bytes / (0.75 × target)))`, where target is
  the table's `write.target-file-size-bytes` (default 256 MiB) and 0.75 mirrors Iceberg
  `rewrite_data_files` `min-file-size-bytes`. Thresholds (50 / 200, size-scaled) and weights are
  unchanged; only the measured quantity changed. Inputs are stored scan stats only. Path to A
  projects the same quantity. See `docs/health-fragmented-partitions.md`.
  *Threshold overrides* (#552): `health_thresholds_for` builds its base from `HEALTH_THRESHOLDS`,
  then `CRYO_HEALTH_THRESHOLD_OVERRIDES` (fleet), then `tables.health_threshold_overrides` (carried
  in the scorer's stats as `health_threshold_overrides`), before size scaling and the file-floor /
  snapshot-rate adjustments. Scanner persistence re-grades a table that has its own overrides;
  `PUT /api/v1/tables/{id}/health-thresholds` (admin, audited as `table_health_thresholds`) re-grades
  the stored scan at once. `raw.health_threshold_sources` records each overridden limit with its
  default and source. With no overrides the score is byte-identical. Grades only: the planner
  never reads them.
  **Lifecycle (#519):** `cryo.tables.lifecycle` is `active` (default) or `archived`. For an
  archived table the "Stale table commits" check does not apply; no weight or threshold changes,
  and every other check is unchanged. The scanner scores every table as active, and
  `persistence.analysis_for_lifecycle` drops that one deduction before storing an archived
  table's grade; `PUT /api/v1/tables/{id}/lifecycle` (admin, typed table name, reason, audited as
  `table_lifecycle` with before/after in `result_metrics`) re-grades the stored scan at once via
  `health.apply_lifecycle`. Plans for archived tables drop
  `cryo.domain.lifecycle.ARCHIVED_EXCLUDED_OPERATIONS` (convert_equality_deletes, convert_deletes,
  rewrite_position_deletes, optimize, compute_statistics, expire_data, migrate_partition_spec)
  through the per-table exclusion path (`operation_exclusions.excluded_operations*`), so the
  planner stays pure. expire_snapshots, remove_orphan_files and optimize_manifests still run.
  Path to A replaces "Write to the table, or retire it" with an in-app `mark_archived` step
  (`set_lifecycle` action) and skips compaction/layout/property steps for archived tables. The
  filter spec accepts `lifecycle`. Design and sources: `docs/table-lifecycle.md`.
- `cost.py`: Tier-0 snapshot-overhead heuristic + `$0.023/GB-month` S3 estimate (parity, always set),
  **plus Tier-1 metadata byte accounting** — during the manifest stream it also walks retained
  snapshots' manifest lists (deduped, bounded by `cost_scan_max_snapshots/_manifests`) to split bytes
  into live / dead(expirable) / metadata and compute exact per-operation reclaim. No data reads, no
  S3 LIST. See §16.
- `orphans.py`: Tier-2 opt-in orphan estimation — a bounded, paginated storage LIST of the table's
  data prefix; `orphan_bytes = listed − referenced_by_any_retained_snapshot` (age-guarded by
  `cost_orphan_min_age_hours`). Runs on the `cost_full_scan_every_hours` cadence or on demand; the
  only step that spends S3 request cost. See §16.
- `run.py`: deterministic chunking (`i % num_chunks == chunk_id`), skip-already-scanned-today unless
  `full_scan`, batched upserts to Postgres (`tables`, `table_stats`, `table_partitions`, `table_cost`,
  history). Idempotent; retry-safe. `--cost-full-scan` opts a run into the Tier-2 orphan pass.
- Runs as K8s `CronJob` → parallel `Job` with `num_chunks` pods (mirrors today's 4 chunks).

---

## 9. Scheduler (`cryo/scheduler`)

```
on cron tick:
  for preset in enabled presets with due schedule_cron:
     candidates = resolve_tables(preset)            # rules + explicit assignments (effective preset == this preset)
     candidates = drop_recently_maintained(candidates, preset.guardrails.cooldown_hours)
     candidates = apply_priority_order(candidates)  # HIGH->MEDIUM->LOW, small_files DESC
     run = create_run(kind='scheduled', preset, deadline=window_end)
     for table in candidates[:budget_hint]:
         create_job(run, table, preset.destination, preset.mode, plan=None)  # plan built by worker
         enqueue(job)
```
**Run deadline** (`scheduler.py::_deadline_at`): `guardrails.deadline_minutes` when the preset sets
it; otherwise the preset's next cron fire after the run is built, held between
`CRYO_SCHEDULED_RUN_DEADLINE_MIN_MINUTES` (60) and `CRYO_SCHEDULED_RUN_DEADLINE_MAX_HOURS` (168),
and the cap alone when no fire falls inside it. Backlog batches get the same deadline, so no batch
outlives its cron period. Past the deadline the Governor defers the run's remaining jobs
(`deadline_near`); once the deferral grace is over the finalizer closes the run, and
`reconcile_deferred_jobs` marks each job still deferred under a closed run `skipped` with
`run_closed_while_deferred: <deferral reason>`, never `failed` — those jobs never ran (#383).
`CRYO_SCHEDULED_RUN_DEADLINE_MAX_HOURS=0` restores the old "no deadline unless the preset sets one".

`rules.py` provides `effective_preset(table)` and `tables_for_preset(preset)`. Budgeting is a *hint*;
the **Governor** enforces real limits at admission time. Leader-elected (Redis lock) so only one
scheduler is active.

Daily housekeeping after dispatch includes the retention prunes and, when
`removed_table_purge_after_days` is set, `_maybe_purge_removed_tables`: at most
`removed_table_purge_max_tables_per_tick` tombstones older than the window, oldest first,
one transaction and one `table_purged` audit row each, skipping tables with active jobs or
open intents. `cryo purge-removed-tables` runs the same purge by hand (dry run unless `--apply`).

### 9.1 Continuous (drift-triggered) presets (#77)

A preset's optional `continuous` JSONB block (`ContinuousSettings` in `cryo/api/schemas.py`,
parsed by `cryo/scheduler/continuous.py::parse_continuous`) adds a second trigger. NULL or
`enabled: false` keeps the preset cron-only.

```
cryo events (EventsRunner)
  watcher: LiveCatalogSnapshotProbe.load_table(t) per due table, <= events_probe_max_tables_per_poll
           walk snapshots current -> last seen; summary deltas; "replace" = maintenance
  consumer: apply_commit_delta(TableStats) + accumulate_drift(cryo.table_drift)
            XADD cryo:maintenance-eval {table_id, snapshot_id, writer_commits, ...}
scheduler tick (ContinuousDispatcher, after cron + backlog dispatch)
  XREADGROUP cryo-scheduler-continuous   (own pending first; NOGROUP -> recreate group)
  SET NX cryo:continuous:seen:{table}:{snapshot}   -> duplicates dropped
  ZADD NX cryo:continuous:pending {table: now}     -> one pending entry per table
  every continuous_drift_sweep_seconds: re-add table_drift rows with commits > 0
  for the soonest-due continuous_evaluations_per_tick tables:
     evaluate(config, drift, history):  threshold -> debounce/max_delay -> min_interval
                                        -> runs/hour -> runs/day -> maintenance commits/day
     active job for the table          -> continuous_coalesced (once per job), recheck later
     scan_at < drift.first_commit_at   -> request a one-table scan, wait <= rescan_wait
     build_scheduled_run([table], trigger="continuous:<signal>") -> _submit_run
```

Thresholds: `max_commits` (writer commits), `max_small_files_added`, `max_delete_file_ratio`
(`TableStats.delete_file_pct / 100`, kept current by commit deltas) and `max_score_drop`
(`table_drift.baseline_score - estimated_score`). The worker resets `table_drift` when a job
for the table ends `succeeded` or `skipped`.

Server-side validation rejects an enabled block with no threshold, `debounce_seconds >
max_delay_seconds`, a mode without `expire_snapshots` (`manifest_only`) and
`params.skip_operations` containing `expire_snapshots`: compaction commits snapshots, so a
continuous preset that never expires them grows the snapshot count it is meant to control.

A continuous job is an ordinary job. `MaintenanceJobRecord.run_trigger` carries the run's
trigger, and `Governor._signal_triggered` returns False for `continuous:*`, so drift jobs never
take the signal bypass in `_gate_admission`: cooldown, off-peak windows, deadlines, budget,
engine load and the per-table lock all apply. Audit actions: `continuous_trigger`,
`continuous_coalesced`, `continuous_deferred` (once per reason change), `continuous_rescan`.

Commit conflicts (any job, not only continuous ones). `cryo/engines/base.py::is_commit_conflict`
recognises a lost optimistic commit (Iceberg `CommitFailedException`, Spark "Found conflicting
files", REST "branch main has changed", Trino `ICEBERG_COMMIT_ERROR`) and never a
`CommitStateUnknownException`. The worker handles one in three steps:

```
1. retry   re-run the statement in place, worker_commit_conflict_retries times (default 1),
           backoff worker_commit_conflict_retry_backoff_seconds * attempt. Not for durable-intent
           jobs: their effect receipt resolves once per attempt.
2. re-plan every failure of the job a conflict -> DEFERRED "commit_conflict: n of K". The
           deferred-job reconciler re-queues it and the worker builds a new plan on its next run.
3. give up n > worker_commit_conflict_max_deferrals (K, default 3) -> FAILED, or PARTIAL if
           other operations landed, plus a commit_conflict_give_up audit row.
```

`n` is the count of the job's audit rows whose detail starts with `[commit_conflict]`. The count
comes from the audit log because the reconciler rewrites a deferred job's `error`. A conflict
mixed with any other failure follows the normal FAILED/PARTIAL path.

### 9.2 Writer window (external writers)

Commit-conflict handling protects Cryo's commit. It does nothing for the writer's commit. A
copy-on-write `overwrite` (MERGE/UPDATE/DELETE) plans the data files it will replace against the
snapshot it read. If a rewrite commits a `replace` that removes any of them first, the writer
fails with "Missing required files to delete". A merge-on-read row delta fails the same way when
the data files its deletes reference were rewritten. On 2026-11-14 and 2026-11-15 two hourly
ingestion DAGs failed all three attempts like this. The cause was a single full-table
`rewrite_data_files` of about 35 GB that committed 34-38 partial-progress groups over 66-112
minutes.

Pure cadence math lives in `cryo/planner/writer_window.py`. Writer commits are `overwrite` and
`delete` snapshots: appends never conflict, and `replace` is maintenance. Commits within
`run_gap_minutes` (10) form one writer run. The cadence is the median gap between run starts,
over the last `lookback_hours` (24). It needs at least `min_runs` (4) runs and an interval of at
most `max_interval_minutes` (360). With `lead` the time a writer reads before it commits
(`min(lead_minutes=15, interval/2)`):

```
no cadence, or now > last_run_start + 2*interval    -> UNTRACKED (run; writer absent/paused)
interval - run_span - lead - settle < min_window     -> NO_WINDOW (skip the rewrite)
now < last_run_end (or start + span) + settle        -> HOLD, retry_at = that + settle
closes_at = last_run_start + interval - lead
closes_at - now >= min_window_minutes (20)           -> OPEN until closes_at
otherwise                                            -> HOLD, retry_at = max(next run + span +
                                                        settle, now + overdue_poll_minutes)
```

Three places use it:

- **Planner.** `contended_chunk_size_gb(stats, params)` reads `raw.commit_signals.writer_cadence`.
  The scanner writes it via `commit_signals()`. Scans from before this change fall back to
  `data_commits` and `arrival_gap_p50_hours`. When the table has a regular writer, OPTIMIZE and
  `migrate_partition_spec` cap `chunk_size_gb` at `contended_chunk_size_gb` (default 4 GB) and add
  a plan note. `effective_optimize_chunk_size_gb` applies the same cap.
  **Parity note:** this narrows the small-table bypass for writer-contended tables only. Other
  tables plan exactly as before.
- **Worker.** Before each statement whose operation is in `DATA_REWRITE_OPERATIONS`, the worker
  loads the table's snapshot list from the catalog (`LiveCatalogSnapshotProbe.snapshot_commits`,
  one `load_table`, no manifests). The operations are optimize, convert_deletes,
  convert_equality_deletes, expire_data and migrate_partition_spec. Each verdict leads to:
  - HOLD: the job goes DEFERRED with `writer_window: <reason>; retry_at=<UTC>`. The step ledger
    skips chunks that already succeeded when the job comes back. Each hold writes a DEFERRED
    audit row; after `worker_writer_window_max_holds` (default 12) holds the step is treated
    as NO_WINDOW, so a writer that never leaves a gap cannot keep the job deferred forever.
  - NO_WINDOW: that operation's statements are skipped with a SKIPPED audit row. The gate
    working as designed is not a job failure (#600): the job ends SUCCEEDED if anything else
    ran, SKIPPED if nothing did. The job-level `error` field is left alone; the skip reason
    lives only on the audit row.
  - A catalog read that fails or times out (`worker_writer_window_probe_timeout_seconds`) fails
    open.
  The gate is checked again between chunks, so a multi-chunk job yields to the writer. The
  catalog read behind each check is cached per table for
  `worker_writer_window_metadata_cache_seconds` (default 5s, 0 disables it) so a chunked job
  checking the gate repeatedly shares one `load_table` instead of issuing a fresh one each
  time; the commit watcher's own probe does not share this cache.
- **Governor.** `_still_blocked_reason` keeps a `writer_window:` job deferred until its
  `retry_at`.

Switches: `CRYO_WORKER_WRITER_WINDOW_ENABLED` (default on). Per preset, `writer_window: false`
turns the gate and the chunk cap off, and a `writer_window: {...}` mapping overrides any policy
field (`lead_minutes`, `min_window_minutes`, `contended_chunk_size_gb`, ...). The metric
`cryo_worker_writer_window_total{verdict}` counts `untracked`, `open`, `hold`, `no_window` and
`probe_failed`. Native-engine plans (`_run_native_plan`) are not gated yet.

The worker also sets `min_file_size_mb` to `scan_small_file_mb` (89.6) unless the preset sets it,
as the batch coordinator already did. Without it, Spark's `rewrite_data_files` selected files
below 75% of the target (192 MB) rather than the scanner's small-file threshold. On 2026-11-14 a
table with 17 small files rewrote 213 of its 310 files.

---

## 10. Governor (`cryo/governor`) — wave scheduler / admission control

Ported from the Airflow `_maintain_tables` wave loop, generalized to multiple engines.
```
loop while pending or in_flight:
  reap finished jobs -> audit + counters
  if deadline_near(): defer remaining; break
  for each destination with pending jobs:
     cap        = destination.per_replica_cap (Trino, per coordinator) or slot_cap (EMR)
     live_used  = engine.probe_capacity()                    # runtime.queries / EMR runs
     local_used = redis in-flight for that destination
     free       = max(0, cap - max(live_used, local_used))
     free       = adapt_for_offpeak_and_load(free)           # adaptive budget
     dispatch min(free, pending) jobs (round-robin replicas for Trino) -> Worker
  sleep(wave_wait_sec)
finalize run summary
```
- **Per-table lock** (Redis) acquired at admission, released on completion → no double maintenance.
- **Off-peak**: heavy modes (standard/deep `optimize`,`remove_orphan_files`) blocked outside the
  destination off-peak window (IST hours); `light` allowed anytime. Missing engine off-peak, or
  equal start/end (including `0`/`0`), means no window — heavy modes may run at any hour.
- **Cooldown / deadline / adaptive budget / round-robin**: all preserved from today.
- **Re-queue keeps FIFO age**: every enqueue scores `fifo_priority(run.created_at)`; a re-queued job
  never outranks fresh work. Deferred jobs are re-queued only when real admission would take them
  and no earlier gate (lock, pause, intent, approval) still holds.
- **In-flight counters** are rebuilt from Postgres every 5 minutes; `defer()` returns the slot of an
  admitted/running job. Wave, purge and reaper scans are bounded and oldest-first.
- **Duplicate maintenance**: jobs for the same table are deduped by operation. Ad-hoc runs skip covered steps and report
  them (`force` overrides), cron runs filter before the budget cut, and a succeeded job supersedes
  queued jobs whose operations it covered.

---

## 11. Worker (`cryo/worker`)

```
job = claim_admitted_job()
acquire per-table lock (already held by governor handoff)
stats, partitions = load_latest(job.table_id)
if durable intents enabled:
    intent = load immutable current intent
    reject expired, superseded, stale-fence, changed-snapshot, changed-plan,
           changed-capability, or changed-approval execution
    plan = deserialize intent.canonical_plan       # never replan a bound intent
    attempt = begin_attempt(intent, fencing_epoch)
else:
    plan = planner.build_plan(stats, partitions, job.mode, preset.params)
    persist plan to jobs.plan
for effect in render_per_effect(plan):
    assert global/tenant/every-effect-destination pause is clear
    assert persisted cumulative intent budget allows another effect
    prepare effect receipt before submission
    execute exactly one external effect
    persist destination reference and observed result
    if outcome ambiguous: mark reconcile_required and stop without replay
    account observed duration/files/bytes/deletions; contain on budget breach
    audit and stream progress
mark job succeeded/failed; release lock; update live counters
```
Failure on one statement/table is caught, audited, and isolated (run continues). Engine ref (Trino
query id / EMR jobRunId) is recorded for traceability.

**Async Spark dispatch (opt-in, `worker_async_spark_dispatch`, #435).** For a Spark-on-K8s
statement of a job without a durable intent, the worker calls `SparkK8sEngine.execute_async`
instead of `execute`, parks the job in the Redis `AsyncSparkRegistry` and returns. The job keeps
`running`, its in-flight slot and its table lock. The governor leader's
`resolve_parked_spark_jobs` reads a bounded, oldest-due slice of parked jobs, renews their locks,
and calls `requeue_for_continuation` once the Spark Job ends. The worker that claims it (holding
the job-owner lease) collects the same `ExecResult` the blocking path produces and records it
through the same audit/ledger code, then submits the next statement or finalizes. Resumes use the
saved `jobs.plan`; statement *n+1* is submitted only after *n* resolves; orphan recovery skips
parked jobs. A per-worker cap (`worker_async_spark_max_in_flight`) falls back to the blocking path.
Design note: [`ASYNC_SPARK_DISPATCH.md`](../ASYNC_SPARK_DISPATCH.md).

### 11.1 Native K8s Job path (create-on-admit)

When a native destination has `config.k8s_dispatch=true` and the Governor is in-cluster:

1. Governor admission gates each table job as usual (cooldown, locks, ROI, QPP, ABAC).
2. Admissible jobs for the destination are **packed by `run_id`**: hot tables get a dedicated
   pod; cold tables share pods (serial execution). Resources come from
   `cryo.engines.native.resources.estimate_table_resources` (stats + planned ops; **no preset chunk**).
3. **Hard max memory request = 16Gi** (`MAX_POD_MEM_MIB`); config may only lower the ceiling.
4. **`chunk_size_gb` is derived from the dispatch `mem_mib`** (`chunk_size_gb_for_pod_mem`) and
   injected into `build_plan` so rewrite fills the pod. Shared pods use the shared mem for all members.
5. Governor creates a Kubernetes Job per `DispatchSpec`, persists `cryo.native_dispatches`, marks
   member jobs `running` with `engine_ref` = Job name — **no Worker claim**.
6. `NativeJobWatcher` (Governor tick) finalizes jobs from Job stdout / failure / OOM.
7. Offline/dev fallback: if not in-cluster, jobs are admitted to the Worker subprocess path
   (Worker also derives chunk from a stats-based estimate).

Ops covered in the pod: `expire_snapshots`, `remove_orphan_files`, `optimize` (rewrite).
`optimize_manifests` remains routed off-native.

### 11.2 Durable intent and external-effect contract

Migration `20260804_0036` adds:

- `maintenance_intents`: immutable, versioned plan/policy/approval/budget/capability binding;
- `maintenance_fences`: monotonic table epoch and current intent owner;
- `maintenance_attempts`: worker lineage, heartbeat, epoch, and terminal status;
- `effect_receipts`: write-ahead per-effect identity, submission reference, result, and probe state;
- `maintenance_control_state`: generation-stamped global/tenant/destination pause state.

Pause state is also enforced when durable intents are disabled:
the scheduler fires no presets under a global pause, the batch coordinator records a `skipped`
run when the global scope or its destination is paused, and the Worker defers a non-intent job
whose destination or the global scope is paused (`MaintenancePausedError` → `deferred`).

### 11.3 Operator exclusions

Migration `20261016_1200` adds `maintenance_exclusions(id, source_id → sources ON DELETE CASCADE,
schema_name, table_name NULL, reason, created_by, created_at)`, unique on
`(source_id, schema_name, coalesce(table_name, ''))`. `table_name IS NULL` covers the whole
schema. `cryo.db.repositories.exclusions.table_is_excluded()` is a correlated `EXISTS` over
`Table` and is applied in `selection.load_candidates` (including explicit `table_ids`), the
scheduler's table query, `MaintenanceRunService` (409 when nothing remains), and smart-maintenance
layout apply. `MaintenanceBlock.OPERATOR_EXCLUDED` surfaces it in maintenance status. Scans and
preset assignment ignore exclusions.

Per-operation exclusions are narrower. Migration `20261017_1200` adds
`table_operation_exclusions(table_id → tables ON DELETE CASCADE, operation, reason, created_by,
created_at)`, primary key `(table_id, operation)`. The table stays selected; `build_plan(...,
excluded_operations=...)` drops the named operations and notes it. `optimize` is dropped before the
`convert_deletes` and `compute_statistics` decisions. Every plan path passes them:
`build_execution_plan` (worker, intent binder), governor native admission, and the batch
coordinator's `build_table_work`. `MaintenanceJobRecord.excluded_operations` is loaded in
`_job_record` at plan time.

Intent idempotency covers the full non-temporal execution contract; expiry is deliberately excluded so
retrying the same scheduled job does not silently renew authority. A new scheduled job is the renewal
boundary. Receipt reuse verifies intent step, operation, destination, and effect strategy.

`prepared` receipts are reclaimable after a crash because no submission was recorded. `submitted` or
`unknown` receipts are not replayable: the level-triggered reconciler probes the destination when the
capability has a safe probe strategy, otherwise an operator must attest the outcome. A resolved current
intent re-enters normal Governor admission; reconciliation never dispatches directly.

Budgets are cumulative across receipts and attempts. Native plans and SQL fallback bundles execute one
operation/statement per submission so the Worker can enforce output-file, output-byte, duration, and
object-deletion containment between external effects.

---

## 12. API surface (FastAPI) — `cryo/api/routers`

Auth: JWT bearer; roles admin/operator/viewer. All list endpoints support server-side
filter/sort/paginate using the §6.2 predicate grammar.

```
# Connectivity
GET/POST/PATCH/DELETE  /api/v1/sources
GET/POST/PATCH/DELETE  /api/v1/destinations
POST                   /api/v1/destinations/{id}/test         # health check / probe
GET                    /api/v1/capabilities                   # canonical support contract

# Datalake & health
GET   /api/v1/tables                                          # ?filter=<predicate>&sort=&page=; rows carry a `maintenance` block
GET   /api/v1/tables/maintenance-funnel                       # latest nightly batch as Sankey nodes/links (per table)
GET   /api/v1/tables/{id}                                     # detail: stats, partitions, audit, cost
GET   /api/v1/tables/{id}/partitions
GET   /api/v1/tables/{id}/audit
GET   /api/v1/tables/{id}/history
GET   /api/v1/tables/{id}/cost                               # breakdown + projected savings by op
GET   /api/v1/tables/{id}/config                             # curated settings (value, source, reco,
        # direction-aware risk, editor, engine notes) + metadata; scan fallback is read-only
POST  /api/v1/tables/{id}/config/preview                     # risk/warnings/blocks per staged change
POST  /api/v1/tables/{id}/config/apply                       # operator (admin for min_role=admin);
        # one PyIceberg txn on the Source catalog + cryo.* overrides; audited; high risk needs
        # confirm + reason; stale expected_value rejected.
PUT   /api/v1/tables/{id}/config/operations                  # operator; per-table operation exclusions
        # (§11.3); audited; excluding a high-risk op needs confirm
GET   /api/v1/dashboards/datalake                             # grade dist, cost, drift, totals
        # ?hot_limit=1..20 (default 5): hot_at_risk = D/F tables by query_count_30d (fed by
        # table_query_activity, so iceberg_table query-log sources rank too); recently_improved =
        # grade rose after a succeeded job (runs in last 36h -> jobs finished in 24h, capped at 2000
        # tables, rescanned after the job); totals.running_jobs = admitted + running jobs
GET   /api/v1/dashboards/schema-cost
GET   /api/v1/dashboards/cost                                 # datalake current vs projected, savings
        # by operation + by schema, top savings opportunities, precision coverage
POST  /api/v1/scans                                           # trigger ad-hoc scan (optional scope)
        # body: {selection?, full_scan?, cost_full_scan?}  (cost_full_scan -> Tier-2 orphan pass)
GET/POST /api/v1/tables/{id}/quality-constraints              # rules + latest result + eligible columns
PATCH/DELETE /api/v1/quality-constraints/{id}                 # operator; audited
GET   /api/v1/quality-constraints/{id}/results                # result history, one per snapshot
POST  /api/v1/tables/{id}/quality-constraints/evaluate        # re-check against the latest scan

# Shared S3 warehouse-path anomalies (not ML fleet anomalies)
GET   /api/v1/anomalies/shared-s3                             # latest harvest snapshot
POST  /api/v1/anomalies/shared-s3/refresh                     # operator; live catalog harvest
POST  /api/v1/anomalies/shared-s3/notify                      # Slack only if overlapping groups exist

# Presets, rules, assignments
GET/POST/PATCH/DELETE  /api/v1/presets                       # stored `operations` is always the mode's list (MODE_OPERATIONS, CORRECT_ORDER); a sent list is ignored
POST  /api/v1/presets/{id}/simulate                           # -> {matched_count, total_size_gb, sample, orphan_backlog_bytes, orphan_backlog_tables}
GET   /api/v1/presets/modes                                   # -> {modes: [{mode, description, operations, recommended}], param_defaults: [{key, value, source}]}
GET/POST/DELETE        /api/v1/presets/{id}/rules
POST  /api/v1/assignments                                     # body: {selection, preset_id}
        # selection = {mode:"ids", ids:[...]} OR {mode:"filter", filter:<predicate>}
        # Trino presets rejected (400) when any selected table's source is not in
        # destination.config.catalog_bindings
DELETE /api/v1/assignments                                    # same selection grammar (unassign)
GET   /api/v1/tables/{id}/effective-preset                    # provenance: assignment | rule | default | none
GET   /api/v1/tables/{id}/compatible-presets                  # presets whose destination serves this catalog
        # (Trino: source must appear in catalog_bindings; non-Trino always included)

# Maintenance (ad-hoc) + preview
POST  /api/v1/maintenance/preview                             # dry-run -> per-table rendered SQL +
        # plan-accurate SavingsProjection (current/projected cost, savings by op) for the payload
POST  /api/v1/maintenance/run                                 # create adhoc run + jobs
GET   /api/v1/tables/{id}/spec-migration                      # old-spec counts, approval, last run (§6.5)
POST  /api/v1/tables/{id}/spec-migration/approval-request     # operator; idempotent
        # body accepts either table_ids:[...] OR selection:{mode:"filter", filter:<predicate>}
GET   /api/v1/maintenance/control                             # visible global/tenant/destination controls
POST  /api/v1/maintenance/control/pause                       # operator; global requires admin
POST  /api/v1/maintenance/control/resume
GET   /api/v1/maintenance/exclusions                          # viewer; with source_name, table_count
POST  /api/v1/maintenance/exclusions                          # operator; {source_id, schema_name, table_name?, reason}
DELETE /api/v1/maintenance/exclusions/{id}                    # operator; audited
GET   /api/v1/maintenance/duration-model                      # Ernest fit vs rate model, held-out MAPE
GET   /api/v1/maintenance/safety/summary
GET   /api/v1/maintenance/safety/intents
GET   /api/v1/maintenance/safety/effects                      # filter by state/ambiguous_only
POST  /api/v1/maintenance/safety/effects/{receipt_id}/resolve # audited operator attestation

# Runs & live monitoring
GET   /api/v1/runs                  GET /api/v1/runs/{id}      GET /api/v1/runs/{id}/jobs
        # /runs?pipeline=batch filters on summary.pipeline (Home reads the last 14 nightly runs)
                                    GET /api/v1/runs/{id}/dispatches  # native K8s Job packs
GET   /api/v1/jobs/{id}
POST  /api/v1/runs/{id}/cancel
POST  /api/v1/ws-tickets   {run_id} -> {ticket, expires_in_sec}  # single-use, 30 s, Redis GETDEL (#551)
WS    /api/v1/ws/runs/{id}?ticket=...                         # live job state / logs; or Authorization header
```

**Bulk assignment is a selection spec, not a list of IDs**, so "filter → select all 3,000 matches →
assign" is one transactional call that stays correct even as the datalake changes.

---

## 13. Frontend specifics (`web/`)

- **Table Explorer**: shared TanStack `DataTable` with row selection and a "select all matching
  filter" action that sends the *filter*, not page IDs. Column filters map to the predicate
  grammar. A sticky **BulkAssignBar** exposes assign and run actions.
- **DataTable** (`web/src/components/ui/data-table.tsx`) is built on TanStack Table v9 and registers
  only row selection, column visibility, column sizing and column resizing. Sorting, filtering and
  pagination are server-side, so their client features are not registered. Type page columns as
  `DataTableColumnDef<Row>`, which binds that feature set. A bare `ColumnDef` from
  `@tanstack/react-table` needs the feature generic and will not type-check against `DataTable`.
- **PlanPreview**: modal showing per-table rendered SQL (Trino/Spark) + chunk/partition/load estimate
  **and the plan-accurate projected savings by operation** before any execution.
- **RunConsole**: WebSocket-driven; per-engine concurrency gauges (Trino active OPTIMIZEs by replica,
  EMR slots), live job rows (running/queued/deferred/failed), log drawer; **realized-vs-projected
  savings** as jobs finish.
- **DatalakeHealth**: Recharts — grade distribution, cost by schema, drift list, top offenders, totals.
- **CostSavings**: Recharts — datalake current vs projected monthly cost, savings by operation, savings
  by schema, ranked "biggest savings opportunities" (→ select all → Run), precision-coverage badge.
- **TableDetail**: health card + partition table + snapshot/manifest stats + audit timeline +
  **cost breakdown & projected savings by operation** + "Run".
- **Connections / Capabilities**: renders the versioned engine-operation matrix from
  `GET /api/v1/capabilities`; conditional, fallback-only, configuration-only, and blocked paths
  remain visibly distinct.
- Data layer: TanStack Query; types generated from the OpenAPI schema.

---

## 14. Testing strategy
- **Unit (pure)**: planner (chunking, predicate building, transform math), health scoring, cost,
  rule evaluation, predicate→SQL renderers (golden tests for Trino *and* Spark).
- **Contract**: engine adapters against the local docker-compose (Trino + Spark) on seeded tables.
- **Integration**: scanner against MinIO+REST; scheduler→governor→worker happy path on local stack.
- **API**: FastAPI TestClient; selection/assignment transactional correctness.
- **e2e (smoke)**: docker-compose up → scan → assign preset → run → assert audit + file-count drop.
- Golden parity tests assert the Trino SQL matches today's dbt-rendered SQL for representative tables.
- **Cost & savings** (see §16): pure-model golden tests (crafted `StorageBreakdown` → expected
  `SavingsProjection`; heuristic tier == existing `estimate_storage_cost`); metadata-accounting tests
  on multi-snapshot fixtures assert exact expire reclaim (predicted == Iceberg's own deletion set);
  orphan tests seed unreferenced files in MinIO and assert detection + bounding; smoke asserts
  predicted savings reconcile with realized `actual_bytes_freed` within tolerance.

---

## 15. Security & ops
- Source/destination secrets encrypted at rest (Fernet/KMS); never returned by the API in clear.
- Trino over HTTPS + BasicAuth (as today); EMR via IAM role (`executionRoleArn`).
- Least-privilege: viewers read-only; operators can run/assign; admins manage connections/presets.
- Migrations via Alembic; blue/green-safe (additive first). Prometheus metrics + structured logs.
- All destructive Iceberg ops are guarded by Planner/preset guardrails (max files/GB, cooldown) and
  require an explicit `force` to bypass (audited).

---

## 16. Cost & savings projection (precise, cost-efficient)

Goal: show each table's **current monthly storage cost** and the **projected cost + savings once all
maintenance is done** (compaction/`optimize`, snapshot **expiry**, **orphan-file** removal, manifest
rewrite), rolled up by schema and datalake. Numbers must be **precise**; the scan must stay **cheap**.

The design resolves that tension with a **tiered scan** (cost grows only when precision demands it)
plus a **pure projection model** (`cost/model.py`) shared by the Scanner (datalake baseline) and the
API/Worker (plan-accurate). Reclaim is computed the way the engines actually compute deletions, so
projections match reality.

### 16.1 Byte accounting (what the Scanner produces)

A table's storage decomposes into disjoint buckets so per-op savings never double count:

| Bucket | Meaning | Reclaimed by |
|--------|---------|--------------|
| `live_bytes` | data files referenced by the **current** snapshot | (kept) |
| `delete_bytes` | delete files in the current snapshot | `optimize` (merged), then expiry |
| `dead_bytes` | data/delete/manifest files referenced **only** by snapshots the retention policy would expire | `expire_snapshots` |
| `metadata_bytes` | manifests + manifest lists + `metadata.json` versions + stats/puffin | `optimize_manifests` (partial) + expiry |
| `orphan_bytes` | files under the table prefix referenced by **no** snapshot (Tier 2 only) | `remove_orphan_files` |

`current_storage_bytes = live + delete + dead + metadata + orphan`.

### 16.2 Tiered scan (precise but cost-efficient)

**Tier 0 — heuristic (always, ~free).** The existing `estimate_storage_cost`: current-snapshot bytes
+ snapshot-overhead heuristic. Zero extra reads. Kept as `estimated_monthly_s3_cost_usd` (parity) and
the fallback when higher tiers are bounded out. `precision = heuristic`.

**Tier 1 — metadata-precise (default, cheap).** During the manifest stream the Scanner already does,
it *also* walks the manifest lists of retained snapshots (deduped by manifest path; bounded by
`cost_scan_max_snapshots` / `cost_scan_max_manifests`) to attribute every file to `live` vs `dead`
vs `metadata`. **No data reads, no S3 LIST.** Yields exact reclaim for expiry, compaction
(delete-file merge), and manifests. `precision = metadata`. If a table exceeds the bounds, that
table falls back to Tier 0 for `dead_bytes` and is flagged `precision = heuristic`.

**Tier 2 — storage-truth / orphans (opt-in, bounded, slow cadence).** `scanner/orphans.py` does a
paginated, prefix-scoped S3 LIST of the table's data location and computes
`orphan_bytes = listed_bytes − referenced_by_any_retained_snapshot_bytes`, ignoring files younger
than `cost_orphan_min_age_hours`. This is the **only** step that spends S3 request cost, so it is
gated by `cost_full_scan_every_hours` (or `--cost-full-scan` / API `cost_full_scan:true`) and skipped
for tables above `cost_scan_max_list_keys` (orphan reported as `unknown`). `precision = storage_truth`.
Between Tier-2 runs, the last known `orphan_bytes` is carried forward (flagged stale via
`last_full_cost_scan_at`) so dashboards stay complete without re-listing.

> Default daily scans = **Tier 0+1** → precise expiry/compaction/manifest savings with no LIST.
> Orphan precision is layered in periodically by Tier 2. That is the precise-yet-cheap balance.

### 16.3 Exact expiry reclaim (metadata only)

Replicates Iceberg's own expiry set from metadata — no engine call:
```
surviving = { s in snapshots : s is current
                              OR s.timestamp_ms >= now - retention_days
                              OR s in newest `retain_last` snapshots }
for each file f seen across all retained snapshots' manifests:
    referencing = { snapshots whose manifests reference f }
    if referencing ∩ surviving == ∅:  f is reclaimed by expire_snapshots
reclaim_expire_bytes = Σ size(f) over reclaimed files (data + delete + manifest + list)
```
`retention_days` / `retain_last` come from the effective preset params for plan-accurate runs, or
`default_retention_days` / `default_retain_last` (parity: 7d) for the datalake baseline.

### 16.4 Per-operation savings (`cost/model.py`, pure)

`bytes_to_usd(b) = b / (1024³ if cost_use_gib else 1e9) * price_per_gb_month`.

- `expire` → `bytes_to_usd(reclaim_expire_bytes)`.
- `remove_orphan_files` → `bytes_to_usd(orphan_bytes)` (0 / unknown until Tier 2).
- `optimize` (storage) → `bytes_to_usd(delete_bytes_merged)` — compaction rewrites small files into
  fewer large ones (data-byte-neutral) but drops applied delete files; the small-file bytes are
  reclaimed via the follow-on `expire`. Modeled conservatively so we never over-promise.
- `optimize` (request) → `query_request_savings_usd_month` = `Δfiles × query_gets_per_file ×
  query_count_30d × s3_get_usd_per_1k/1000`, where `Δfiles = small_files − ceil(small_bytes /
  target_file_size)`. Reported **separately** (it is an estimate, not storage).
- `optimize_manifests` → `bytes_to_usd(reclaim_manifests_bytes)` (small manifests consolidated).

`projected_savings_usd_month = Σ storage savings` (disjoint buckets → simple sum);
`projected_monthly_cost_usd = current_monthly_cost_usd − projected_savings_usd_month`.

### 16.5 Two entry points + calibration

- **Datalake baseline** (Scanner): standard-mode ops + default params → upsert `table_cost` +
  `table_cost_history` and the denormalized summary columns on `table_stats`. Powers dashboards and
  explorer filters ("if we ran standard maintenance").
- **Plan-accurate** (`/maintenance/preview`, Worker): the *actual* effective-preset params → exact
  projection for that plan, shown in PlanPreview.
- **Realized savings**: after a job the Worker records `actual_bytes_freed` per op (audit_log) —
  from the engine result or a cheap snapshot-summary re-read — for predicted-vs-realized display and
  to calibrate `query_gets_per_file` / the compaction heuristic over time.

### 16.6 Parity & precision notes
- `0.023/GB-month` and the snapshot-overhead heuristic are preserved as **Tier 0** (matches the ported
  stats batch). Expiry/orphan retention defaults `7d` match the reference macro
  (`retention_threshold => '7d'`).
- Billing precision knob: `cost_use_gib` switches GiB (parity with today's estimate) vs GB (10⁹, how
  S3 actually bills). Region price overridable per source.
- The cost model is **engine-agnostic and pure** (no SQL, no I/O) — same layering rule as the Planner.

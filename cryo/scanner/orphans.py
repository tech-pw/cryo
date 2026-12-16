from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlparse

import boto3

from cryo.config import Settings
from cryo.db.models import TableCost
from cryo.sources.locations import s3_client_kwargs_for_source_config

S3_LIST_KEYS_PER_PAGE = 1000


@dataclass(frozen=True)
class OrphanScanResult:
    orphan_bytes: int
    listed_bytes: int
    listed_keys: int
    last_full_cost_scan_at: datetime | None
    skipped_reason: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class OrphanScanPreflight:
    estimated_list_requests: int
    estimated_cost_usd: float
    estimated_files_to_scan: int
    partition_depth: int
    warning: str | None = None


def estimate_orphan_scan_cost(
    *,
    total_files: int,
    partition_depth: int,
    settings: Settings,
) -> OrphanScanPreflight:
    """Move 8: preflight S3 LIST request cost estimate before running an orphan scan.

    S3 LIST is paginated at 1,000 keys per request. Each partition prefix incurs one
    additional LIST request to enumerate CommonPrefixes. The estimate uses the table's
    total_file_count from the most recent scan (already collected, no extra S3 calls).

    The orphan scan itself is bounded by cost_scan_max_list_keys, so the estimate is
    capped accordingly.
    """
    capped_files = min(total_files, settings.cost_scan_max_list_keys)
    list_page_requests = (capped_files + S3_LIST_KEYS_PER_PAGE - 1) // S3_LIST_KEYS_PER_PAGE
    partition_requests = partition_depth
    total_requests = list_page_requests + partition_requests

    estimated_cost = (total_requests / 1000.0) * settings.s3_list_usd_per_1k

    warning: str | None = None
    if total_files > settings.cost_scan_max_list_keys:
        warning = (
            f"Table has ~{total_files:,} estimated files; orphan scan is capped at "
            f"{settings.cost_scan_max_list_keys:,} keys by cost_scan_max_list_keys. "
            f"Actual S3 request count may be higher for uncovered partitions."
        )
    elif estimated_cost > 1.0:
        warning = (
            f"Estimated S3 request cost ${estimated_cost:.2f} exceeds $1.00. "
            f"Consider increasing orphan_retention_days to reduce the scan scope, "
            f"or run during off-peak hours."
        )

    return OrphanScanPreflight(
        estimated_list_requests=total_requests,
        estimated_cost_usd=round(estimated_cost, 6),
        estimated_files_to_scan=capped_files,
        partition_depth=partition_depth,
        warning=warning,
    )


def should_run_orphan_scan(
    previous_cost: TableCost | None,
    scan_at: datetime,
    settings: Settings,
    *,
    force: bool = False,
) -> bool:
    if force:
        return True
    if settings.cost_full_scan_every_hours <= 0:
        return False
    if previous_cost is None or previous_cost.last_full_cost_scan_at is None:
        return True
    cadence = timedelta(hours=settings.cost_full_scan_every_hours)
    return scan_at - previous_cost.last_full_cost_scan_at >= cadence


def scan_orphans(
    table_obj: object,
    *,
    source_config: dict[str, Any],
    referenced_file_paths: dict[str, int],
    scan_at: datetime,
    settings: Settings,
) -> OrphanScanResult:
    location = table_location(table_obj)
    if not location:
        return OrphanScanResult(
            orphan_bytes=0,
            listed_bytes=0,
            listed_keys=0,
            last_full_cost_scan_at=None,
            skipped_reason="no_location",
        )

    bucket, prefix = parse_s3_location(location)
    if bucket is None:
        return OrphanScanResult(
            orphan_bytes=0,
            listed_bytes=0,
            listed_keys=0,
            last_full_cost_scan_at=None,
            skipped_reason="unsupported_location",
            raw={"location": location},
        )

    client = _s3_client(source_config)
    min_modified = scan_at - timedelta(hours=settings.cost_orphan_min_age_hours)
    listed_bytes = 0
    orphan_bytes = 0
    listed_keys = 0
    # Orphan bytes by object age (UTC day of LastModified), so a later remove_orphan_files
    # can be priced for its own cutoff without a second listing (#538).
    orphan_by_day: dict[int, list[int]] = {}
    paginator = client.get_paginator("list_objects_v2")

    # Scheme-agnostic (see _normalize_s3_path) -- referenced_file_paths keys come from manifest
    # file_path entries, which preserve whatever scheme the writer used (s3a/s3n are common for
    # Spark-written tables); comparing against a hardcoded "s3://" reconstruction here would
    # silently fail to match anything for those tables. Built once, not per-object.
    normalized_referenced = {_normalize_s3_path(path) for path in referenced_file_paths}

    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        for obj in page.get("Contents", []):
            listed_keys += 1
            if listed_keys > settings.cost_scan_max_list_keys:
                return OrphanScanResult(
                    orphan_bytes=0,
                    listed_bytes=listed_bytes,
                    listed_keys=listed_keys,
                    last_full_cost_scan_at=None,
                    skipped_reason="max_list_keys",
                    raw={"bucket": bucket, "prefix": prefix},
                )
            key = str(obj["Key"])
            size = int(obj.get("Size", 0) or 0)
            last_modified = obj.get("LastModified")
            modified: datetime | None = None
            if isinstance(last_modified, datetime):
                modified = (
                    last_modified if last_modified.tzinfo else last_modified.replace(tzinfo=UTC)
                )
                if modified > min_modified:
                    continue
            listed_bytes += size
            if f"{bucket}/{key}" not in normalized_referenced:
                orphan_bytes += size
                day = int(modified.timestamp()) // 86400 * 86400 if modified is not None else 0
                bucket_row = orphan_by_day.setdefault(day, [0, 0])
                bucket_row[0] += size
                bucket_row[1] += 1

    return OrphanScanResult(
        orphan_bytes=orphan_bytes,
        listed_bytes=listed_bytes,
        listed_keys=listed_keys,
        last_full_cost_scan_at=scan_at,
        raw={
            "bucket": bucket,
            "prefix": prefix,
            "orphan_ledger": {
                "listed_at": scan_at.isoformat(),
                "min_age_hours": settings.cost_orphan_min_age_hours,
                "bytes_by_day": sorted([day, b, n] for day, (b, n) in orphan_by_day.items()),
            },
        },
    )


def carry_forward_orphans(
    previous_cost: TableCost | None,
) -> tuple[int | None, int | None, datetime | None]:
    if previous_cost is None:
        return None, None, None
    return (
        previous_cost.orphan_bytes,
        previous_cost.listed_bytes,
        previous_cost.last_full_cost_scan_at,
    )


def table_location(table_obj: object) -> str | None:
    """Resolve the live S3 location of an Iceberg table object (its root, not the data/ subpath)."""
    location = getattr(table_obj, "location", None)
    if callable(location):
        try:
            location = location()
        except TypeError:
            location = None
    if location:
        return str(location)
    metadata = getattr(table_obj, "metadata", None)
    if metadata is not None:
        meta_location = getattr(metadata, "location", None)
        if meta_location:
            return str(meta_location)
    return None


_S3_SCHEMES = {"s3", "s3a", "s3n"}


def _normalize_s3_path(path: str) -> str:
    """Scheme-agnostic ``bucket/key`` form of an S3 URI, for equality comparison only.

    Manifest ``file_path`` entries preserve whatever scheme the writer used verbatim (s3a/s3n
    are the Hadoop/Spark-ecosystem conventions, common for Hive Metastore-backed tables written
    via Spark rather than AWS-native tooling -- see ``parse_s3_location``'s docstring, which
    already documents this exact scheme-equivalence issue for bucket/prefix discovery). Comparing
    a listed object's reconstructed URI against ``referenced_file_paths`` only works if both
    sides use the *same* scheme string; hardcoding one side to a single scheme silently breaks
    the comparison for every table using a different one -- every listed file then looks
    unreferenced, producing a false 100% "orphan" rate. Found 2026-08-05: every table with a
    completed orphan scan in production (11,281 tables, ~296TB) showed exactly
    ``orphan_bytes == listed_bytes``, i.e. this comparison was silently failing for 100% of
    objects on every scan, because the deployment's tables use ``s3a://`` while the listing side
    reconstructed ``s3://`` unconditionally.
    """
    parsed = urlparse(path)
    if parsed.scheme in _S3_SCHEMES:
        return f"{parsed.netloc}/{parsed.path.lstrip('/')}"
    return path


def parse_s3_location(location: str) -> tuple[str | None, str]:
    """Bucket + data-prefix from a table location URI.

    Accepts "s3://", "s3a://", and "s3n://" as equivalent -- they address the same bucket/key
    structure and differ only in which client library historically used the scheme (s3a/s3n are
    the Hadoop/Spark-ecosystem conventions, common for Hive Metastore-backed tables written via
    Spark rather than AWS-native tooling). Treating only "s3" as valid silently broke bucket
    discovery (S3LogConfigPanel) and orphan-file scanning (skipped_reason="unsupported_location"
    for every table) on any source using s3a://, with no error surfaced anywhere.
    """
    parsed = urlparse(location)
    # gs://, abfs://, hdfs://, and file:// are not listed. Callers record
    # skipped_reason=unsupported_location instead of reporting zero orphans.
    if parsed.scheme in _S3_SCHEMES:
        bucket = parsed.netloc
        prefix = parsed.path.lstrip("/")
        if prefix and not prefix.endswith("/"):
            prefix = f"{prefix}/"
        data_prefix = f"{prefix}data/" if prefix else "data/"
        return bucket, data_prefix
    return None, ""


def is_external_data_file(file_path: str, table_location: str) -> bool:
    """Whether a data file's path falls outside ``<table_location>/data/`` (#618).

    A table registered on files that were never written there by Iceberg -- most often a
    Redshift UNLOAD or another external tool's output left in place and pointed to via
    ``add_files`` -- is fragile: nothing stops a later job from deleting or moving what it
    considers "someone else's" file, and the orphan scanner (``scan_orphans`` below) would
    otherwise be the one doing exactly that, having no reason to think a file outside the
    table's own ``data/`` prefix is anything but an orphan. Mirrors ``parse_s3_location``'s own
    bucket/``data/``-prefix convention and reuses ``_normalize_s3_path`` for the same
    scheme-equivalence reason (s3/s3a/s3n) documented there, so a file written with a
    different scheme string than the table's own location doesn't falsely read as external.
    Non-S3 locations (table_location with no recognized scheme) can't be evaluated this way --
    callers should treat that as "unknown", not "external".
    """
    bucket, data_prefix = parse_s3_location(table_location)
    if bucket is None:
        return False
    normalized_file = _normalize_s3_path(file_path)
    expected_prefix = f"{bucket}/{data_prefix}"
    return not normalized_file.startswith(expected_prefix)


def _s3_client(source_config: dict[str, Any]) -> Any:
    """S3 client for this source. Config translation is shared (see locations.py); the
    boto3 call stays here so it remains this module's own patchable reference."""
    return boto3.client("s3", **s3_client_kwargs_for_source_config(source_config))

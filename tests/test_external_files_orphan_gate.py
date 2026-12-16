"""remove_orphan_files must not run on a table with files outside its own data/ folder (#618).

A table registered on files another system wrote (e.g. a Redshift UNLOAD left in the table
root and pointed to via add_files) depends on files Cryo's own orphan cleanup could otherwise
treat as unreferenced. The engine's remove_orphan_files procedure lists the whole table root
and takes no narrower prefix, so the only safe action -- same as the shared-location gate --
is not to run it for this table.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from cryo.domain.enums import EngineType, Mode, OperationType
from cryo.domain.models import MaintenancePlan, Operation
from cryo.planner.execution import (
    build_execution_plan,
    gate_orphan_removal_on_external_files,
    has_external_files_in_stats,
)

_STATS_WITH_EXTERNAL_FILES = {
    "schema_name": "demo",
    "table_name": "events",
    "small_files_count": 500,
    "total_size_gb": 10,
    "raw": {"has_external_files": True},
}

_STATS_WITHOUT_EXTERNAL_FILES = {
    "schema_name": "demo",
    "table_name": "events",
    "small_files_count": 500,
    "total_size_gb": 10,
    "raw": {"has_external_files": False},
}


@dataclass(frozen=True)
class _Destination:
    engine: EngineType = EngineType.SPARK_EMR
    config: dict[str, Any] = field(default_factory=dict)


_DESTINATION = _Destination()
_ALL_FOUR = (
    OperationType.OPTIMIZE,
    OperationType.OPTIMIZE_MANIFESTS,
    OperationType.EXPIRE_SNAPSHOTS,
    OperationType.REMOVE_ORPHAN_FILES,
)


def _plan_with(*operation_types: OperationType) -> MaintenancePlan:
    return MaintenancePlan(
        table_ref="sample.demo.events",
        mode=Mode.DEEP,
        operations=tuple(Operation(operation_type, {}) for operation_type in operation_types),
        notes=(),
    )


def test_has_external_files_in_stats_reads_the_raw_flag() -> None:
    assert has_external_files_in_stats(_STATS_WITH_EXTERNAL_FILES) is True
    assert has_external_files_in_stats(_STATS_WITHOUT_EXTERNAL_FILES) is False
    assert has_external_files_in_stats({}) is False


def test_gate_drops_orphan_removal_when_the_table_has_external_files() -> None:
    gated = gate_orphan_removal_on_external_files(
        _plan_with(OperationType.OPTIMIZE, OperationType.REMOVE_ORPHAN_FILES),
        has_external_files=True,
    )

    assert [operation.type for operation in gated.operations] == [OperationType.OPTIMIZE]
    assert any("outside its own data/ folder" in note for note in gated.notes)


def test_gate_leaves_every_other_operation_in_place() -> None:
    """Only orphan removal deletes by listing the table root; the other three operate through
    table metadata and never touch a file another job placed outside data/."""
    gated = gate_orphan_removal_on_external_files(
        _plan_with(*_ALL_FOUR),
        has_external_files=True,
    )

    assert [operation.type for operation in gated.operations] == [
        OperationType.OPTIMIZE,
        OperationType.OPTIMIZE_MANIFESTS,
        OperationType.EXPIRE_SNAPSHOTS,
    ]


def test_gate_is_a_no_op_for_a_table_without_external_files() -> None:
    plan = _plan_with(*_ALL_FOUR)

    assert gate_orphan_removal_on_external_files(plan, has_external_files=False) is plan


def test_build_execution_plan_applies_the_gate() -> None:
    plan = build_execution_plan(
        stats=_STATS_WITH_EXTERNAL_FILES,
        partitions=[],
        mode=Mode.DEEP,
        params={"min_small_files": 10},
        destination=_DESTINATION,
        operations=_ALL_FOUR,
    )

    assert all(
        operation.type is not OperationType.REMOVE_ORPHAN_FILES for operation in plan.operations
    )


def test_build_execution_plan_plans_orphan_removal_without_external_files() -> None:
    plan = build_execution_plan(
        stats=_STATS_WITHOUT_EXTERNAL_FILES,
        partitions=[],
        mode=Mode.DEEP,
        params={"min_small_files": 10},
        destination=_DESTINATION,
        operations=_ALL_FOUR,
    )

    assert any(operation.type is OperationType.REMOVE_ORPHAN_FILES for operation in plan.operations)

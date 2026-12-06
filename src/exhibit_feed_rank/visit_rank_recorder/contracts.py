"""Data contracts for M7 visit_rank_recorder."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class InvariantCheckItem:
    name: str
    passed: bool
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "passed": self.passed,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class ReconciliationReport:
    batch_id: str
    visitor_id: str
    policy_version: int
    expected_total_slots: int
    actual_slot_count: int
    target_theme_quota: dict[str, int]
    actual_theme_counts: dict[str, int]
    checks: tuple[InvariantCheckItem, ...]
    all_passed: bool
    # M8 whole-combo time-budget audit snapshot (budget, accounting, shrink decision).
    # Persisted inside the ledger's reconciliation JSON so the shrunk final combo and the
    # policy version are booked into the same ledger revision.
    time_budget: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "visitor_id": self.visitor_id,
            "policy_version": self.policy_version,
            "expected_total_slots": self.expected_total_slots,
            "actual_slot_count": self.actual_slot_count,
            "target_theme_quota": dict(self.target_theme_quota),
            "actual_theme_counts": dict(self.actual_theme_counts),
            "all_passed": self.all_passed,
            "checks": [c.to_dict() for c in self.checks],
            "time_budget": self.time_budget,
        }


@dataclass(frozen=True)
class RecordedScheduleLedger:
    batch_id: str
    visitor_id: str
    policy_version: int
    created_at: str
    reconciliation: ReconciliationReport
    exported_path: str | None
    ranked_items: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "visitor_id": self.visitor_id,
            "policy_version": self.policy_version,
            "created_at": self.created_at,
            "exported_path": self.exported_path,
            "reconciliation": self.reconciliation.to_dict(),
            "ranked_items": list(self.ranked_items),
        }

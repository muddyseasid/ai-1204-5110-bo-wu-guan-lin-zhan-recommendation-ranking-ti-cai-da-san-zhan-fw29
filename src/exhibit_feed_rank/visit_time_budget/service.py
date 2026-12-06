"""Public service facade for M8 visit_time_budget whole-combo time budget shrink."""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from exhibit_feed_rank.closing_decay_boost.contracts import ClosingScheduleResult, ScheduleRankedExhibit
from exhibit_feed_rank.curator_quota_book.contracts import GalleryQuotaPolicy
from exhibit_feed_rank.gallery_feature_pack.contracts import VisitorContext

from .contracts import ComboTimeAccounting, TimeBudgetConfig, TimeBudgetPlan
from .planner import VisitTimeBudgetPlanner, account_route


class VisitTimeBudgetService:
    """Facade for whole-order dwell + cross-hall walking budget enforcement and final shrink."""

    def __init__(
        self,
        config: TimeBudgetConfig | None = None,
        planner: VisitTimeBudgetPlanner | None = None,
    ) -> None:
        self._config = config or TimeBudgetConfig()
        self._planner = planner or VisitTimeBudgetPlanner(config=self._config)

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any] | None) -> "VisitTimeBudgetService":
        """Build the service from the ``time_budget`` section of the policy JSON config."""
        raw = raw or {}
        matrix_raw = raw.get("hall_walk_matrix") or {}
        hall_walk_matrix: dict[str, dict[str, float]] = {}
        if isinstance(matrix_raw, Mapping):
            for hall_key, row in matrix_raw.items():
                if isinstance(row, Mapping):
                    hall_walk_matrix[str(hall_key)] = {
                        str(dst): float(value)
                        for dst, value in row.items()
                        if value is not None
                    }

        def _bool(key: str, default: bool) -> bool:
            value = raw.get(key, default)
            if isinstance(value, bool):
                return value
            if value is None:
                return default
            return str(value).strip().lower() in ("1", "true", "yes", "on")

        config = TimeBudgetConfig(
            enabled=_bool("enabled", True),
            default_closing_hour=float(raw.get("default_closing_hour", 18.0)),
            default_remaining_minutes=float(raw.get("default_remaining_minutes", 240.0)),
            safety_buffer_minutes=float(raw.get("safety_buffer_minutes", 0.0)),
            default_dwell_minutes=float(raw.get("default_dwell_minutes", 30.0)),
            default_gate_walk_minutes=float(raw.get("default_gate_walk_minutes", 12.0)),
            same_hall_transfer_minutes=float(raw.get("same_hall_transfer_minutes", 2.0)),
            same_zone_transfer_minutes=float(raw.get("same_zone_transfer_minutes", 4.0)),
            cross_zone_transfer_minutes=float(raw.get("cross_zone_transfer_minutes", 9.0)),
            include_gate_access=_bool("include_gate_access", True),
            include_exit_walk=_bool("include_exit_walk", True),
            budget_tolerance_minutes=float(raw.get("budget_tolerance_minutes", 1e-6)),
            max_exhaustive_pool=int(raw.get("max_exhaustive_pool", 16)),
            hall_walk_matrix=hall_walk_matrix,
        )
        return cls(config=config)

    @property
    def config(self) -> TimeBudgetConfig:
        return self._config

    @property
    def planner(self) -> VisitTimeBudgetPlanner:
        return self._planner

    def plan_final_combo(
        self,
        schedule_result: ClosingScheduleResult,
        visitor: VisitorContext,
        policy: GalleryQuotaPolicy,
        request_overrides: Mapping[str, Any] | None = None,
    ) -> TimeBudgetPlan:
        """Shrink the M5 final slate into the budget-feasible window-compliant final combo."""
        return self._planner.plan(
            schedule_result=schedule_result,
            visitor=visitor,
            policy=policy,
            overrides=request_overrides,
        )

    def preview_route_time(
        self,
        ranked_items: Sequence[ScheduleRankedExhibit],
    ) -> ComboTimeAccounting:
        """Account dwell + walking for an explicit ordered sequence of schedule items."""
        return account_route(ranked_items, self._config)

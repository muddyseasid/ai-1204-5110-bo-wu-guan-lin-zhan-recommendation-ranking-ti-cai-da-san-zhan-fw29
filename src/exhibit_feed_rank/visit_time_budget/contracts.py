"""Data contracts for M8 visit_time_budget (whole-combo visit time budget shrink).

The stage sits after M5 (closing_decay_boost) and before M7 (visit_rank_recorder).
It replaces the old per-exhibit gate-walk comfort check (M3 ``P6_WALK_DISTANCE_PENALTY``)
with a hard whole-order feasibility constraint:

    total combo time = sum(avg_dwell_minutes)
                     + gate -> first hall walk
                     + sum(cross-hall transfer walks between consecutive ranks)
                     + last hall -> gate walk

The selected final combo must fit the visitor's remaining time budget. The optimizer
maximises the retained M5 ranking value under the time/window/slot constraints instead
of blindly compressing duration, so high-click long-dwell blockbuster specials are kept
whenever the budget can still afford them.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

from exhibit_feed_rank.closing_decay_boost.contracts import ClosingScheduleResult


# Budget source labels (surfaced in the pipeline JSON and the M7 reconciliation ledger).
BUDGET_SOURCE_EXPLICIT = "explicit_remaining_minutes"
BUDGET_SOURCE_REQUEST = "request_override"
BUDGET_SOURCE_CLOCK = "closing_hour_derived"
BUDGET_SOURCE_DEFAULT = "config_default"

# Shrink reason labels.
SHRINK_NONE = "none"
SHRINK_DISABLED = "disabled"
SHRINK_TIME_BUDGET = "time_budget"
SHRINK_EMPTY = "budget_below_shortest_route"

DROP_REASON_SOLO_EXCEEDS = "item_route_exceeds_budget_alone"
DROP_REASON_BUDGET_SELECTION = "budget_constrained_value_selection"


@dataclass(frozen=True)
class TimeBudgetConfig:
    """Tunable whole-combo time model and budget resolution parameters."""

    #: Master switch; when False the stage only accounts the route and keeps the slate.
    enabled: bool = True
    #: Museum closing hour on a 24h clock (may be fractional, e.g. 17.5 == 17:30).
    default_closing_hour: float = 18.0
    #: Fallback remaining minutes when neither an explicit budget nor a usable clock exists.
    default_remaining_minutes: float = 240.0
    #: Fixed minutes reserved from the resolved remaining time (e.g. rest/queue buffer).
    safety_buffer_minutes: float = 0.0
    #: Sanitised viewing duration when a candidate lacks a finite positive dwell estimate.
    default_dwell_minutes: float = 30.0
    #: Sanitised gate->hall walk when a candidate lacks a finite walk estimate.
    default_gate_walk_minutes: float = 12.0
    #: Clamp for per-exhibit dwell / gate-walk dirty values.
    min_time_minutes: float = 1.0
    max_dwell_minutes: float = 180.0
    max_walk_minutes: float = 240.0
    #: Walking cost between two exhibits located in the SAME hall.
    same_hall_transfer_minutes: float = 2.0
    #: Walking cost between different halls sharing the same zone prefix (east/west/...).
    same_zone_transfer_minutes: float = 4.0
    #: Walking cost between halls in different zones.
    cross_zone_transfer_minutes: float = 9.0
    #: Count the gate -> first-hall leg and last-hall -> gate return leg.
    include_gate_access: bool = True
    include_exit_walk: bool = True
    #: Hard-cap tolerance against floating point drift (minutes).
    budget_tolerance_minutes: float = 1e-6
    #: Exhaustive subset enumeration is used up to this pool size; larger pools use a
    #: deterministic score-greedy feasible-search fallback. At the shipped policy
    #: total_slots=8 the exact path always applies.
    max_exhaustive_pool: int = 16
    #: Optional explicit travel matrix keyed by hall id or zone, e.g.
    #: ``{"hall_east_01": {"hall_west_01": 12.0}, "east": {"west": 8.0}}``.
    hall_walk_matrix: Mapping[str, Mapping[str, float]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "default_closing_hour": self.default_closing_hour,
            "default_remaining_minutes": self.default_remaining_minutes,
            "safety_buffer_minutes": self.safety_buffer_minutes,
            "default_dwell_minutes": self.default_dwell_minutes,
            "default_gate_walk_minutes": self.default_gate_walk_minutes,
            "same_hall_transfer_minutes": self.same_hall_transfer_minutes,
            "same_zone_transfer_minutes": self.same_zone_transfer_minutes,
            "cross_zone_transfer_minutes": self.cross_zone_transfer_minutes,
            "include_gate_access": self.include_gate_access,
            "include_exit_walk": self.include_exit_walk,
            "budget_tolerance_minutes": self.budget_tolerance_minutes,
            "max_exhaustive_pool": self.max_exhaustive_pool,
            "hall_walk_matrix": {k: dict(v) for k, v in self.hall_walk_matrix.items()},
        }


@dataclass(frozen=True)
class BudgetResolution:
    """Resolved visitor remaining-time budget for one rerank request."""

    visit_hour: int
    closing_hour: float | None
    available_minutes: float
    safety_buffer_minutes: float
    budget_minutes: float
    source: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "visit_hour": self.visit_hour,
            "closing_hour": self.closing_hour,
            "available_minutes": round(self.available_minutes, 6),
            "safety_buffer_minutes": round(self.safety_buffer_minutes, 6),
            "budget_minutes": round(self.budget_minutes, 6),
            "source": self.source,
        }


@dataclass(frozen=True)
class RouteLegAccounting:
    """Time attribution for one exhibit in the delivered final route order."""

    rank_position: int
    exhibit_id: str
    theme: str
    hall_id: str
    dwell_minutes: float
    gate_walk_minutes: float
    arrival_walk_minutes: float
    transfer_from_hall: str | None
    transfer_kind: str  # gate_access | same_hall | same_zone | cross_zone | none
    exit_walk_minutes: float
    leg_time_minutes: float
    cumulative_minutes: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "rank_position": self.rank_position,
            "exhibit_id": self.exhibit_id,
            "theme": self.theme,
            "hall_id": self.hall_id,
            "dwell_minutes": round(self.dwell_minutes, 3),
            "gate_walk_minutes": round(self.gate_walk_minutes, 3),
            "arrival_walk_minutes": round(self.arrival_walk_minutes, 3),
            "transfer_from_hall": self.transfer_from_hall,
            "transfer_kind": self.transfer_kind,
            "exit_walk_minutes": round(self.exit_walk_minutes, 3),
            "leg_time_minutes": round(self.leg_time_minutes, 3),
            "cumulative_minutes": round(self.cumulative_minutes, 3),
        }


@dataclass(frozen=True)
class ComboTimeAccounting:
    """Aggregate viewing + walking time of an ordered final combo."""

    viewing_minutes: float
    gate_access_minutes: float
    inter_hall_walk_minutes: float
    exit_walk_minutes: float
    walking_minutes: float
    total_minutes: float
    transfer_count: int
    same_hall_transfer_count: int
    same_zone_transfer_count: int
    cross_zone_transfer_count: int
    legs: tuple[RouteLegAccounting, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "viewing_minutes": round(self.viewing_minutes, 3),
            "gate_access_minutes": round(self.gate_access_minutes, 3),
            "inter_hall_walk_minutes": round(self.inter_hall_walk_minutes, 3),
            "exit_walk_minutes": round(self.exit_walk_minutes, 3),
            "walking_minutes": round(self.walking_minutes, 3),
            "total_minutes": round(self.total_minutes, 3),
            "transfer_count": self.transfer_count,
            "same_hall_transfer_count": self.same_hall_transfer_count,
            "same_zone_transfer_count": self.same_zone_transfer_count,
            "cross_zone_transfer_count": self.cross_zone_transfer_count,
            "legs": [leg.to_dict() for leg in self.legs],
        }


@dataclass(frozen=True)
class TimeBudgetPlan:
    """Result of the M8 whole-combo budget shrink: a feasible final slate + audit trail."""

    enabled: bool
    policy_version: int
    visitor_id: str
    window_size: int
    max_per_theme_in_window: int
    policy_total_slots: int
    resolution: BudgetResolution
    original_count: int
    final_count: int
    removed_count: int
    shrunk: bool
    shrink_reason: str
    within_budget: bool
    window_preserved: bool
    selected_ids: tuple[str, ...]
    dropped_ids: tuple[str, ...]
    drop_reasons: dict[str, str]
    accounting: ComboTimeAccounting | None
    final_schedule: ClosingScheduleResult

    @property
    def budget_minutes(self) -> float:
        return self.resolution.budget_minutes

    @property
    def total_time_minutes(self) -> float:
        return self.accounting.total_minutes if self.accounting is not None else 0.0

    @property
    def slack_minutes(self) -> float:
        return self.resolution.budget_minutes - self.total_time_minutes

    def to_dict(self) -> dict[str, Any]:
        total = round(self.total_time_minutes, 3)
        budget = round(self.budget_minutes, 6)
        return {
            "enabled": self.enabled,
            "policy_version": self.policy_version,
            "visitor_id": self.visitor_id,
            "window_size": self.window_size,
            "max_per_theme_in_window": self.max_per_theme_in_window,
            "policy_total_slots": self.policy_total_slots,
            "budget": self.resolution.to_dict(),
            "budget_minutes": budget,
            # Common alias keys for callers that name the cap differently.
            "budget_limit_minutes": budget,
            "time_budget_minutes": budget,
            "original_count": self.original_count,
            "final_count": self.final_count,
            "removed_count": self.removed_count,
            "shrunk": self.shrunk,
            "shrink_reason": self.shrink_reason,
            "within_budget": self.within_budget,
            "within_time_budget": self.within_budget,
            "window_preserved": self.window_preserved,
            "total_time_minutes": total,
            "total_route_minutes": total,
            "time_cost_minutes": total,
            "slack_minutes": round(self.slack_minutes, 3),
            "selected_ids": list(self.selected_ids),
            "selected_exhibit_ids": list(self.selected_ids),
            "dropped_ids": list(self.dropped_ids),
            "drop_reasons": dict(self.drop_reasons),
            "accounting": self.accounting.to_dict() if self.accounting is not None else None,
        }

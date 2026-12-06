"""Whole-combo visit time accounting and budget-constrained final-slate shrink engine (M8).

The engine is deliberately deterministic and standard-library only:

* ``resolve_budget`` turns visitor explicit remaining time or the clock gap to the museum
  closing hour into a hard minute budget (visitors near closing automatically get a small
  budget and therefore a contracted final slate).
* ``account_route`` sums cumulative dwell and every walking leg (gate access, cross-hall
  transfers classified by hall/zone/matrix, return to gate).
* ``window_aware_order`` re-applies the same sliding-window greedy semantics as M5 so the
  shrunk combo still satisfies the theme window rule.
* ``select_best_combo`` solves the constrained selection by exhaustive subset enumeration
  for small slates (and a deterministic greedy fallback for large ones), maximising the
  retained M5 ranking score subject to route-time <= budget, window feasibility and the
  policy slot bound. This is the anti-naive-compression core: it never blindly deletes the
  longest exhibits, so high-click long-dwell blockbuster specials survive whenever the
  budget can still cover them.
"""

from __future__ import annotations

import math
import re
from dataclasses import replace
from typing import Any, Mapping, Sequence

from exhibit_feed_rank.closing_decay_boost.contracts import (
    ClosingScheduleResult,
    ScheduleRankedExhibit,
)
from exhibit_feed_rank.curator_quota_book.contracts import GalleryQuotaPolicy
from exhibit_feed_rank.gallery_feature_pack.contracts import VisitorContext

from .contracts import (
    BUDGET_SOURCE_CLOCK,
    BUDGET_SOURCE_EXPLICIT,
    BUDGET_SOURCE_REQUEST,
    DROP_REASON_BUDGET_SELECTION,
    DROP_REASON_SOLO_EXCEEDS,
    SHRINK_DISABLED,
    SHRINK_EMPTY,
    SHRINK_NONE,
    SHRINK_TIME_BUDGET,
    BudgetResolution,
    ComboTimeAccounting,
    RouteLegAccounting,
    TimeBudgetConfig,
    TimeBudgetPlan,
)

_ZONE_TOKENS: tuple[str, ...] = ("east", "west", "south", "north", "central", "main", "core")
_HALL_ZONE_RE = re.compile(r"hall[_-]([a-z]+)", re.IGNORECASE)

_EXPLICIT_BUDGET_KEYS: tuple[str, ...] = (
    "remaining_minutes",
    "remaining_time_minutes",
    "time_budget_minutes",
    "visit_time_budget_minutes",
    "budget_minutes",
    "available_minutes",
)
_CLOSING_HOUR_KEYS: tuple[str, ...] = ("closing_hour", "museum_closing_hour", "close_hour", "closing_time_hour")


# ---------------------------------------------------------------------------
# Time primitives
# ---------------------------------------------------------------------------


def _finite_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def sanitized_dwell(item: ScheduleRankedExhibit, config: TimeBudgetConfig) -> float:
    cand = item.mixed_item.arbitrated.scored.candidate
    raw = _finite_float(cand.avg_dwell_minutes if cand is not None else None)
    if raw is None or raw <= 0.0:
        return float(config.default_dwell_minutes)
    return max(config.min_time_minutes, min(config.max_dwell_minutes, raw))


def sanitized_gate_walk(item: ScheduleRankedExhibit, config: TimeBudgetConfig) -> float:
    cand = item.mixed_item.arbitrated.scored.candidate
    raw = _finite_float(cand.walk_minutes_from_gate if cand is not None else None)
    if raw is None or raw < 0.0:
        return float(config.default_gate_walk_minutes)
    return max(0.0, min(config.max_walk_minutes, raw))


def hall_zone(hall_id: str) -> str:
    """Extract the geographic zone token from a hall id (e.g. ``hall_east_01`` -> ``east``)."""
    text = str(hall_id or "").strip().lower()
    match = _HALL_ZONE_RE.search(text.replace("-", "_"))
    if match:
        head = match.group(1)
        for token in _ZONE_TOKENS:
            if head.startswith(token) or token in head:
                return token
    for token in _ZONE_TOKENS:
        if token in text:
            return token
    return text or "unknown"


def _matrix_lookup(
    hall_a: str,
    hall_b: str,
    zone_a: str,
    zone_b: str,
    matrix: Mapping[str, Mapping[str, float]],
) -> float | None:
    for left, right in ((hall_a, hall_b), (hall_b, hall_a), (zone_a, zone_b), (zone_b, zone_a)):
        bucket = matrix.get(str(left))
        if bucket is not None:
            value = _finite_float(bucket.get(str(right)))
            if value is not None and value >= 0.0:
                return value
    return None


def transfer_minutes(
    hall_a: str,
    hall_b: str,
    config: TimeBudgetConfig,
) -> tuple[float, str]:
    """Return (minutes, kind) for walking between two consecutive halls."""
    if str(hall_a) == str(hall_b):
        return float(config.same_hall_transfer_minutes), "same_hall"
    zone_a = hall_zone(hall_a)
    zone_b = hall_zone(hall_b)
    matrix_value = _matrix_lookup(
        hall_a=hall_a,
        hall_b=hall_b,
        zone_a=zone_a,
        zone_b=zone_b,
        matrix=config.hall_walk_matrix,
    )
    if matrix_value is not None:
        return matrix_value, "matrix"
    if zone_a == zone_b:
        return float(config.same_zone_transfer_minutes), "same_zone"
    return float(config.cross_zone_transfer_minutes), "cross_zone"


# ---------------------------------------------------------------------------
# Budget resolution
# ---------------------------------------------------------------------------


def _override_number(overrides: Mapping[str, Any] | None, keys: Sequence[str]) -> float | None:
    if not overrides:
        return None
    for key in keys:
        if key in overrides and overrides[key] is not None:
            value = _finite_float(overrides[key])
            if value is not None and value >= 0.0:
                return value
    return None


def resolve_budget(
    visitor: VisitorContext,
    config: TimeBudgetConfig,
    overrides: Mapping[str, Any] | None = None,
) -> BudgetResolution:
    """Resolve the hard remaining-time cap for the visitor's final combo.

    Precedence: per-request ``time_budget`` override > visitor explicit remaining minutes
    > clock gap between ``visit_hour`` and the resolved museum closing hour (which makes
    visitors arriving near closing contract their slate automatically).
    """
    override_hour = _finite_float(overrides.get("visit_hour")) if overrides else None
    visit_hour = int(override_hour) if override_hour is not None else int(visitor.visit_hour or 11)

    override_closing = _override_number(overrides, _CLOSING_HOUR_KEYS)
    closing_hour = override_closing if override_closing is not None else visitor.closing_hour
    if closing_hour is None:
        closing_hour = float(config.default_closing_hour)

    request_explicit = _override_number(overrides, _EXPLICIT_BUDGET_KEYS)
    if request_explicit is not None:
        available = max(0.0, request_explicit)
        source = BUDGET_SOURCE_REQUEST
    elif visitor.remaining_minutes is not None and math.isfinite(float(visitor.remaining_minutes)):
        available = max(0.0, float(visitor.remaining_minutes))
        source = BUDGET_SOURCE_EXPLICIT
    else:
        available = max(0.0, (float(closing_hour) - float(visit_hour)) * 60.0)
        source = BUDGET_SOURCE_CLOCK

    buffer_minutes = max(0.0, float(config.safety_buffer_minutes))
    budget = max(0.0, available - buffer_minutes)
    return BudgetResolution(
        visit_hour=visit_hour,
        closing_hour=float(closing_hour),
        available_minutes=available,
        safety_buffer_minutes=buffer_minutes,
        budget_minutes=budget,
        source=source,
    )


# ---------------------------------------------------------------------------
# Sliding-window ordering / verification (same semantics as M5's window greedy)
# ---------------------------------------------------------------------------


def window_tail_count(themes: Sequence[str], theme: str, window_size: int) -> int:
    if window_size <= 1 or not themes:
        return 0
    return sum(1 for t in themes[-(window_size - 1) :] if t == theme)


def count_window_violations(themes: Sequence[str], window_size: int, max_per_theme: int) -> int:
    if window_size <= 1 or len(themes) <= 1:
        return 0
    violations = 0
    for start in range(len(themes)):
        window = themes[start : min(len(themes), start + window_size)]
        counts: dict[str, int] = {}
        for theme in window:
            counts[theme] = counts.get(theme, 0) + 1
        if any(count > max_per_theme for count in counts.values()):
            violations += 1
    return violations


def window_aware_order(
    items: Sequence[ScheduleRankedExhibit],
    window_size: int,
    max_per_theme: int,
) -> list[ScheduleRankedExhibit]:
    """Score-desc greedy placement that respects the trailing sliding-window cap."""
    remaining = sorted(
        items,
        key=lambda it: (-float(it.final_schedule_score), int(it.rank_position), it.exhibit_id),
    )
    ordered: list[ScheduleRankedExhibit] = []
    themes: list[str] = []
    while remaining:
        pick_idx: int | None = None
        for idx, item in enumerate(remaining):
            if window_tail_count(themes, item.theme, window_size) < max_per_theme:
                pick_idx = idx
                break
        if pick_idx is None:
            # Pathological single-theme concentration: keep deterministic score order.
            pick_idx = 0
        chosen = remaining.pop(pick_idx)
        ordered.append(chosen)
        themes.append(chosen.theme)
    return ordered


# ---------------------------------------------------------------------------
# Route accounting
# ---------------------------------------------------------------------------


def account_route(
    ordered_items: Sequence[ScheduleRankedExhibit],
    config: TimeBudgetConfig,
) -> ComboTimeAccounting:
    legs: list[RouteLegAccounting] = []
    viewing_total = 0.0
    gate_access_total = 0.0
    inter_hall_total = 0.0
    exit_total = 0.0
    same_hall_count = same_zone_count = cross_zone_count = matrix_count = 0
    cumulative = 0.0

    for pos, item in enumerate(ordered_items, start=1):
        dwell = sanitized_dwell(item, config)
        gate_walk = sanitized_gate_walk(item, config)
        viewing_total += dwell

        arrival_walk = 0.0
        transfer_from_hall: str | None = None
        kind = "none"
        if pos == 1:
            if config.include_gate_access:
                arrival_walk = gate_walk
                gate_access_total += arrival_walk
                kind = "gate_access"
        else:
            prev = ordered_items[pos - 2]
            transfer_from_hall = prev.hall_id
            minutes, transfer_kind = transfer_minutes(prev.hall_id, item.hall_id, config)
            arrival_walk = minutes
            inter_hall_total += minutes
            kind = transfer_kind
            if transfer_kind == "same_hall":
                same_hall_count += 1
            elif transfer_kind == "same_zone":
                same_zone_count += 1
            elif transfer_kind == "cross_zone":
                cross_zone_count += 1
            elif transfer_kind == "matrix":
                matrix_count += 1

        exit_walk = 0.0
        if pos == len(ordered_items) and config.include_exit_walk:
            exit_walk = gate_walk
            exit_total += exit_walk

        leg_time = dwell + arrival_walk + exit_walk
        cumulative += leg_time
        legs.append(
            RouteLegAccounting(
                rank_position=pos,
                exhibit_id=item.exhibit_id,
                theme=item.theme,
                hall_id=item.hall_id,
                dwell_minutes=dwell,
                gate_walk_minutes=gate_walk,
                arrival_walk_minutes=arrival_walk,
                transfer_from_hall=transfer_from_hall,
                transfer_kind=kind,
                exit_walk_minutes=exit_walk,
                leg_time_minutes=leg_time,
                cumulative_minutes=cumulative,
            )
        )

    walking_total = gate_access_total + inter_hall_total + exit_total
    return ComboTimeAccounting(
        viewing_minutes=viewing_total,
        gate_access_minutes=gate_access_total,
        inter_hall_walk_minutes=inter_hall_total,
        exit_walk_minutes=exit_total,
        walking_minutes=walking_total,
        total_minutes=cumulative,
        transfer_count=same_hall_count + same_zone_count + cross_zone_count + matrix_count,
        same_hall_transfer_count=same_hall_count,
        same_zone_transfer_count=same_zone_count,
        cross_zone_transfer_count=cross_zone_count + matrix_count,
        legs=tuple(legs),
    )


def solo_route_minutes(item: ScheduleRankedExhibit, config: TimeBudgetConfig) -> float:
    """Standalone route cost for one exhibit (used for drop attribution)."""
    accounting = account_route([item], config)
    return accounting.total_minutes


# ---------------------------------------------------------------------------
# Constrained selection
# ---------------------------------------------------------------------------


def _selection_key(ordered: Sequence[ScheduleRankedExhibit], value: float) -> tuple[Any, ...]:
    original_positions = tuple(sorted(int(it.rank_position) for it in ordered))
    ids = tuple(sorted(it.exhibit_id for it in ordered))
    return (
        round(float(value), 12),
        len(ordered),
        -sum(original_positions),
        ids,
    )


def _greedy_feasible_search(
    pool: Sequence[ScheduleRankedExhibit],
    config: TimeBudgetConfig,
    budget: float,
    window_size: int,
    max_per_theme: int,
    slot_limit: int,
) -> list[ScheduleRankedExhibit]:
    """Deterministic score-desc greedy inclusion with window/time feasibility repair."""
    ranked_pool = sorted(
        pool,
        key=lambda it: (-float(it.final_schedule_score), int(it.rank_position), it.exhibit_id),
    )
    chosen: list[ScheduleRankedExhibit] = []

    def feasible(candidate_set: Sequence[ScheduleRankedExhibit]) -> list[ScheduleRankedExhibit] | None:
        if len(candidate_set) > slot_limit:
            return None
        ordered = window_aware_order(candidate_set, window_size, max_per_theme)
        if count_window_violations([it.theme for it in ordered], window_size, max_per_theme) > 0:
            return None
        accounting = account_route(ordered, config)
        if accounting.total_minutes > budget + config.budget_tolerance_minutes:
            return None
        return ordered

    for item in ranked_pool:
        trial = chosen + [item]
        if feasible(trial) is not None:
            chosen = trial

    # Local improvement: try to add any excluded item (best-effort, deterministic).
    changed = True
    while changed:
        changed = False
        chosen_ids = {it.exhibit_id for it in chosen}
        for item in ranked_pool:
            if item.exhibit_id in chosen_ids:
                continue
            ordered = feasible(chosen + [item])
            if ordered is not None:
                chosen = ordered
                changed = True
                break
    return window_aware_order(chosen, window_size, max_per_theme)


class VisitTimeBudgetPlanner:
    """Plans the budget-feasible, window-compliant final combo for an M5 schedule."""

    def __init__(self, config: TimeBudgetConfig | None = None) -> None:
        self.config = config or TimeBudgetConfig()

    def _evaluate_subset(
        self,
        subset: Sequence[ScheduleRankedExhibit],
        budget: float,
        window_size: int,
        max_per_theme: int,
        slot_limit: int,
    ) -> tuple[list[ScheduleRankedExhibit], ComboTimeAccounting] | None:
        if len(subset) > slot_limit:
            return None
        ordered = window_aware_order(subset, window_size, max_per_theme)
        if count_window_violations([it.theme for it in ordered], window_size, max_per_theme) > 0:
            return None
        accounting = account_route(ordered, self.config)
        if accounting.total_minutes > budget + self.config.budget_tolerance_minutes:
            return None
        return ordered, accounting

    def select_best_combo(
        self,
        pool: Sequence[ScheduleRankedExhibit],
        budget: float,
        window_size: int,
        max_per_theme: int,
        slot_limit: int,
    ) -> tuple[list[ScheduleRankedExhibit], ComboTimeAccounting | None]:
        """Return the highest retained-score feasible ordered combo and its accounting."""
        if not pool:
            return [], None

        n = len(pool)
        best_ordered: list[ScheduleRankedExhibit] = []
        best_accounting: ComboTimeAccounting | None = None
        best_key: tuple[Any, ...] | None = None

        if n <= max(1, int(self.config.max_exhaustive_pool)):
            for mask in range(1 << n):
                subset = [pool[i] for i in range(n) if (mask >> i) & 1]
                evaluated = self._evaluate_subset(subset, budget, window_size, max_per_theme, slot_limit)
                if evaluated is None:
                    continue
                ordered, accounting = evaluated
                value = sum(float(it.final_schedule_score) for it in ordered)
                key = _selection_key(ordered, value)
                if best_key is None or key > best_key:
                    best_key = key
                    best_ordered = ordered
                    best_accounting = accounting
        else:
            best_ordered = _greedy_feasible_search(
                pool=pool,
                config=self.config,
                budget=budget,
                window_size=window_size,
                max_per_theme=max_per_theme,
                slot_limit=slot_limit,
            )
            if best_ordered:
                best_accounting = account_route(best_ordered, self.config)

        return best_ordered, best_accounting

    def build_final_schedule(
        self,
        original: ClosingScheduleResult,
        ordered: Sequence[ScheduleRankedExhibit],
        policy_version: int,
        window_preserved: bool = True,
    ) -> ClosingScheduleResult:
        """Renumber the chosen items 1..N and rebuild an M7-compatible M5 result."""
        retained_ids = {it.exhibit_id for it in ordered}
        renumbered: list[ScheduleRankedExhibit] = []
        for pos, item in enumerate(ordered, start=1):
            renumbered.append(replace(item, rank_position=pos, policy_version=policy_version))
        return ClosingScheduleResult(
            policy_version=policy_version,
            ranked_items=tuple(renumbered),
            closing_soon_count=sum(1 for it in renumbered if it.is_closing_soon),
            cold_start_protected_count=sum(1 for it in renumbered if it.is_cold_start_protected),
            window_preserved=window_preserved,
            window_size=original.window_size,
            max_per_theme_in_window=original.max_per_theme_in_window,
            total_slots=original.total_slots,
            cold_start_promoted_ids=tuple(
                pid for pid in original.cold_start_promoted_ids if pid in retained_ids
            ),
        )

    def plan(
        self,
        schedule_result: ClosingScheduleResult,
        visitor: VisitorContext,
        policy: GalleryQuotaPolicy,
        overrides: Mapping[str, Any] | None = None,
        config: TimeBudgetConfig | None = None,
    ) -> TimeBudgetPlan:
        cfg = config or self.config
        resolution = resolve_budget(visitor=visitor, config=cfg, overrides=overrides)
        window_size = int(policy.window_size)
        max_per_theme = int(policy.max_per_theme_in_window)
        slot_limit = max(0, int(policy.total_slots))
        pool = list(schedule_result.ranked_items)

        original_ids = tuple(it.exhibit_id for it in pool)

        if not cfg.enabled:
            ordered = window_aware_order(pool, window_size, max_per_theme) if pool else []
            accounting = account_route(ordered, cfg) if ordered else None
            window_preserved = count_window_violations(
                [it.theme for it in ordered], window_size, max_per_theme
            ) == 0
            final_schedule = self.build_final_schedule(
                schedule_result, ordered, policy.version, window_preserved=window_preserved
            )
            selected_ids = tuple(it.exhibit_id for it in ordered)
            return TimeBudgetPlan(
                enabled=False,
                policy_version=policy.version,
                visitor_id=visitor.visitor_id,
                window_size=window_size,
                max_per_theme_in_window=max_per_theme,
                policy_total_slots=slot_limit,
                resolution=resolution,
                original_count=len(pool),
                final_count=len(ordered),
                removed_count=0,
                shrunk=False,
                shrink_reason=SHRINK_DISABLED,
                within_budget=(accounting is None or accounting.total_minutes <= resolution.budget_minutes + cfg.budget_tolerance_minutes),
                window_preserved=window_preserved,
                selected_ids=selected_ids,
                dropped_ids=(),
                drop_reasons={},
                accounting=accounting,
                final_schedule=final_schedule,
            )

        ordered, accounting = self.select_best_combo(
            pool=pool,
            budget=resolution.budget_minutes,
            window_size=window_size,
            max_per_theme=max_per_theme,
            slot_limit=slot_limit,
        )

        selected_ids = tuple(it.exhibit_id for it in ordered)
        selected_set = set(selected_ids)
        dropped = [it for it in pool if it.exhibit_id not in selected_set]
        dropped_ids = tuple(it.exhibit_id for it in dropped)

        drop_reasons: dict[str, str] = {}
        for item in dropped:
            solo = solo_route_minutes(item, cfg)
            if solo > resolution.budget_minutes + cfg.budget_tolerance_minutes:
                drop_reasons[item.exhibit_id] = DROP_REASON_SOLO_EXCEEDS
            else:
                drop_reasons[item.exhibit_id] = DROP_REASON_BUDGET_SELECTION

        window_preserved = count_window_violations(
            [it.theme for it in ordered], window_size, max_per_theme
        ) == 0

        total_time = accounting.total_minutes if accounting is not None else 0.0
        within_budget = total_time <= resolution.budget_minutes + cfg.budget_tolerance_minutes
        shrunk = len(dropped) > 0
        if not pool:
            reason = SHRINK_NONE
        elif not ordered and pool:
            reason = SHRINK_EMPTY
        elif shrunk:
            reason = SHRINK_TIME_BUDGET
        else:
            reason = SHRINK_NONE

        final_schedule = self.build_final_schedule(
            schedule_result, ordered, policy.version, window_preserved=window_preserved
        )

        return TimeBudgetPlan(
            enabled=True,
            policy_version=policy.version,
            visitor_id=visitor.visitor_id,
            window_size=window_size,
            max_per_theme_in_window=max_per_theme,
            policy_total_slots=slot_limit,
            resolution=resolution,
            original_count=len(pool),
            final_count=len(ordered),
            removed_count=len(dropped),
            shrunk=shrunk,
            shrink_reason=reason,
            within_budget=within_budget,
            window_preserved=window_preserved,
            selected_ids=selected_ids,
            dropped_ids=dropped_ids,
            drop_reasons=drop_reasons,
            accounting=accounting,
            final_schedule=final_schedule,
        )

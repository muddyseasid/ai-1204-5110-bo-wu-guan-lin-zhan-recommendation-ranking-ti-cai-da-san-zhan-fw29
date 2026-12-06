"""M8 visit_time_budget: whole-combo cumulative dwell + cross-hall walking budget shrink.

Public facade for the time-budget-constrained final combo planner. The stage consumes the
M5 ``ClosingScheduleResult`` (the current ranking entry's output), enforces the visitor's
remaining time budget with a value-maximising window-aware selection, and returns a new
M7-compatible ``ClosingScheduleResult`` together with a full audit ``TimeBudgetPlan`` that
the pipeline records into the same-version reconciliation ledger.
"""

from .contracts import (
    BUDGET_SOURCE_CLOCK,
    BUDGET_SOURCE_DEFAULT,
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
from .planner import (
    VisitTimeBudgetPlanner,
    account_route,
    count_window_violations,
    hall_zone,
    resolve_budget,
    transfer_minutes,
    window_aware_order,
)
from .service import VisitTimeBudgetService

# Descriptive aliases for callers that prefer "final combo shrinker" vocabulary.
FinalComboShrinker = VisitTimeBudgetPlanner
FinalComboTimePlanner = VisitTimeBudgetPlanner
FinalComboPlan = TimeBudgetPlan

__all__ = [
    "VisitTimeBudgetService",
    "VisitTimeBudgetPlanner",
    "FinalComboShrinker",
    "FinalComboTimePlanner",
    "TimeBudgetConfig",
    "TimeBudgetPlan",
    "FinalComboPlan",
    "BudgetResolution",
    "ComboTimeAccounting",
    "RouteLegAccounting",
    "resolve_budget",
    "account_route",
    "window_aware_order",
    "count_window_violations",
    "transfer_minutes",
    "hall_zone",
    "BUDGET_SOURCE_CLOCK",
    "BUDGET_SOURCE_DEFAULT",
    "BUDGET_SOURCE_EXPLICIT",
    "BUDGET_SOURCE_REQUEST",
    "SHRINK_NONE",
    "SHRINK_DISABLED",
    "SHRINK_TIME_BUDGET",
    "SHRINK_EMPTY",
    "DROP_REASON_BUDGET_SELECTION",
    "DROP_REASON_SOLO_EXCEEDS",
]

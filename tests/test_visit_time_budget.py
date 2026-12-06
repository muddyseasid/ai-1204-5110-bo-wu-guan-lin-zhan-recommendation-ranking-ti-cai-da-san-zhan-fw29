"""Unit and integration tests for M8 visit_time_budget whole-combo time budget shrink."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from exhibit_feed_rank.booking_ctr_scorer.contracts import ScoredExhibit
from exhibit_feed_rank.cli import MuseumRankPipeline, default_policy_config_path
from exhibit_feed_rank.closing_decay_boost.contracts import (
    ClosingScheduleResult,
    ScheduleRankedExhibit,
)
from exhibit_feed_rank.crowd_cap_arbiter.contracts import (
    ArbitratedExhibit,
    ArbitrationAction,
    ArbitrationDecision,
)
from exhibit_feed_rank.curator_quota_book.contracts import (
    GalleryQuotaPolicy,
    QuotaUpdateRequest,
)
from exhibit_feed_rank.gallery_feature_pack.contracts import (
    ExhibitCandidate,
    VisitorContext,
)
from exhibit_feed_rank.theme_window_mixer.contracts import MixedExhibitItem
from exhibit_feed_rank.theme_window_mixer.service import ThemeWindowMixerService
from exhibit_feed_rank.visit_time_budget import (
    TimeBudgetConfig,
    VisitTimeBudgetPlanner,
    VisitTimeBudgetService,
    account_route,
    count_window_violations,
    resolve_budget,
    window_aware_order,
)


def _candidate(
    exhibit_id: str,
    theme: str,
    hall_id: str,
    dwell: float | None,
    gate_walk: float | None,
) -> ExhibitCandidate:
    return ExhibitCandidate(
        exhibit_id=exhibit_id,
        title=exhibit_id,
        theme=theme,
        hall_id=hall_id,
        recall_channel="editorial",
        channel_raw_score=80.0,
        historical_ctr=0.2,
        booking_rate=0.35,
        avg_dwell_minutes=dwell,
        walk_minutes_from_gate=gate_walk,
        days_to_close=10.0,
        days_since_open=20.0,
        daily_impressions=2000,
        hall_live_visitors=40,
        hall_capacity=180,
    )


def _schedule_item(
    pos: int,
    exhibit_id: str,
    theme: str,
    hall_id: str,
    final_score: float,
    dwell: float | None = 30.0,
    gate_walk: float | None = 10.0,
    policy_version: int = 1,
) -> ScheduleRankedExhibit:
    cand = _candidate(exhibit_id, theme, hall_id, dwell, gate_walk)
    scored = ScoredExhibit(
        exhibit_id=exhibit_id,
        theme=theme,
        hall_id=hall_id,
        recall_channel="editorial",
        channel_raw_score=80.0,
        raw_logit=0.5,
        calibrated_logit=0.35,
        booking_prob=0.6,
        ranking_attention_weight=0.25,
        uncertainty_entropy=0.8,
        abstained=False,
        abstention_reason=None,
        quality_flags=(),
        candidate=cand,
    )
    decision = ArbitrationDecision(
        exhibit_id=exhibit_id,
        hall_id=hall_id,
        action=ArbitrationAction.ALLOW,
        winning_rule="P9_DEFAULT_ALLOW",
        winning_priority=0,
        triggered_rules=(),
        conflict_resolved=False,
        adjusted_score=0.6,
        effective_hall_cap=180,
        hall_live_visitors=40,
        hall_occupancy_ratio=40 / 180.0,
        policy_version=policy_version,
        reason="ok",
    )
    mixed = MixedExhibitItem(
        slot_index=pos,
        exhibit_id=exhibit_id,
        theme=theme,
        hall_id=hall_id,
        recall_channel="editorial",
        raw_channel_score=80.0,
        calibrated_channel_score=0.6,
        arbitrated_ctr_score=0.6,
        blended_score=0.6,
        window_theme_count=1,
        quota_bucket_used=1,
        quota_bucket_limit=2,
        diversity_deferred=False,
        policy_version=policy_version,
        arbitrated=ArbitratedExhibit(scored=scored, decision=decision),
    )
    return ScheduleRankedExhibit(
        rank_position=pos,
        exhibit_id=exhibit_id,
        title=exhibit_id,
        theme=theme,
        hall_id=hall_id,
        recall_channel="editorial",
        base_mixed_score=0.6,
        closing_boost=0.0,
        cold_start_boost=0.0,
        final_schedule_score=final_score,
        days_to_close=10.0,
        days_since_open=20.0,
        daily_impressions=2000,
        is_closing_soon=False,
        is_cold_start_protected=False,
        policy_version=policy_version,
        mixed_item=mixed,
    )


def _policy(version: int = 1, total_slots: int = 8, window_size: int = 3, max_per_theme: int = 1) -> GalleryQuotaPolicy:
    return GalleryQuotaPolicy(
        policy_id="museum-time-budget-test",
        version=version,
        total_slots=total_slots,
        window_size=window_size,
        max_per_theme_in_window=max_per_theme,
        hall_caps={},
        theme_weights={"calligraphy": 0.3, "bronze": 0.25, "ceramic": 0.25, "digital_art": 0.2},
        updated_by="test",
        updated_at="2026-01-01T00:00:00+00:00",
        reason="time budget tests",
    )


def _schedule(items: list[ScheduleRankedExhibit], version: int = 1, window_size: int = 3) -> ClosingScheduleResult:
    return ClosingScheduleResult(
        policy_version=version,
        ranked_items=tuple(items),
        closing_soon_count=0,
        cold_start_protected_count=0,
        window_preserved=True,
        window_size=window_size,
        max_per_theme_in_window=1,
        total_slots=8,
        cold_start_promoted_ids=(),
    )


def _cfg(**overrides) -> TimeBudgetConfig:
    base = dict(
        default_closing_hour=19.0,
        same_hall_transfer_minutes=2.0,
        same_zone_transfer_minutes=4.0,
        cross_zone_transfer_minutes=9.0,
        include_gate_access=True,
        include_exit_walk=True,
    )
    base.update(overrides)
    return TimeBudgetConfig(**base)


class TestBudgetResolution(unittest.TestCase):
    def test_explicit_visitor_remaining_takes_precedence(self) -> None:
        visitor = VisitorContext(visitor_id="v1", visit_hour=14, remaining_minutes=75.0)
        resolution = resolve_budget(visitor, _cfg())
        self.assertEqual(resolution.budget_minutes, 75.0)
        self.assertEqual(resolution.source, "explicit_remaining_minutes")

    def test_clock_gap_shrinks_budget_near_closing(self) -> None:
        early = resolve_budget(VisitorContext(visitor_id="v", visit_hour=10), _cfg())
        near = resolve_budget(VisitorContext(visitor_id="v", visit_hour=18), _cfg())
        self.assertEqual(early.budget_minutes, 9 * 60)  # 19 - 10
        self.assertEqual(near.budget_minutes, 60.0)  # 19 - 18
        self.assertEqual(near.source, "closing_hour_derived")

    def test_visitor_closing_hour_and_request_override(self) -> None:
        visitor = VisitorContext(visitor_id="v", visit_hour=16, closing_hour=17.0)
        resolution = resolve_budget(visitor, _cfg(default_closing_hour=19.0))
        self.assertEqual(resolution.budget_minutes, 60.0)
        override = resolve_budget(visitor, _cfg(), {"remaining_minutes": 30})
        self.assertEqual(override.budget_minutes, 30.0)
        self.assertEqual(override.source, "request_override")

    def test_past_closing_yields_zero_budget(self) -> None:
        resolution = resolve_budget(
            VisitorContext(visitor_id="v", visit_hour=20),
            _cfg(default_closing_hour=18.0),
        )
        self.assertEqual(resolution.budget_minutes, 0.0)

    def test_safety_buffer_reserved(self) -> None:
        resolution = resolve_budget(
            VisitorContext(visitor_id="v", visit_hour=14),
            _cfg(default_closing_hour=18.0, safety_buffer_minutes=15.0),
        )
        self.assertEqual(resolution.budget_minutes, 225.0)  # 240 - 15


class TestRouteAccounting(unittest.TestCase):
    def test_dwell_gate_transfers_and_exit_sum(self) -> None:
        items = [
            _schedule_item(1, "a", "calligraphy", "hall_east_01", 1.0, dwell=40.0, gate_walk=6.0),
            _schedule_item(2, "b", "bronze", "hall_west_01", 0.9, dwell=30.0, gate_walk=8.0),
            _schedule_item(3, "c", "ceramic", "hall_east_02", 0.8, dwell=20.0, gate_walk=5.0),
        ]
        acc = account_route(items, _cfg())
        # dwell 90; gate 6; cross east_01->west_01 = 9; cross west_01->east_02 = 9; exit 5
        self.assertAlmostEqual(acc.viewing_minutes, 90.0)
        self.assertAlmostEqual(acc.gate_access_minutes, 6.0)
        self.assertAlmostEqual(acc.inter_hall_walk_minutes, 18.0)
        self.assertAlmostEqual(acc.exit_walk_minutes, 5.0)
        self.assertAlmostEqual(acc.total_minutes, 119.0)
        self.assertEqual(acc.cross_zone_transfer_count, 2)
        self.assertEqual(acc.transfer_count, 2)
        # Running cumulative totals are monotonic and end at the grand total.
        self.assertAlmostEqual(acc.legs[-1].cumulative_minutes, acc.total_minutes)
        self.assertTrue(all(leg.cumulative_minutes > 0 for leg in acc.legs))

    def test_same_hall_and_same_zone_classification(self) -> None:
        items = [
            _schedule_item(1, "a", "ceramic", "hall_east_02", 1.0, 20.0, 5.0),
            _schedule_item(2, "b", "calligraphy", "hall_east_02", 0.9, 20.0, 5.0),
            _schedule_item(3, "c", "bronze", "hall_east_01", 0.8, 20.0, 5.0),
        ]
        acc = account_route(items, _cfg())
        # gate 5 + same_hall 2 + same_zone (east_02 -> east_01) 4 + exit 5; dwell 60
        self.assertAlmostEqual(acc.total_minutes, 76.0)
        self.assertEqual(acc.same_hall_transfer_count, 1)
        self.assertEqual(acc.same_zone_transfer_count, 1)

    def test_explicit_matrix_overrides_zone_estimate(self) -> None:
        cfg = _cfg(hall_walk_matrix={"hall_east_01": {"hall_west_01": 12.5}})
        items = [
            _schedule_item(1, "a", "calligraphy", "hall_east_01", 1.0, 10.0, 1.0),
            _schedule_item(2, "b", "bronze", "hall_west_01", 0.9, 10.0, 1.0),
        ]
        acc = account_route(items, cfg)
        # dwell 20 + gate 1 + matrix transfer 12.5 + exit 1
        self.assertAlmostEqual(acc.inter_hall_walk_minutes, 12.5)
        self.assertAlmostEqual(acc.total_minutes, 34.5)

    def test_missing_timing_fields_use_safe_defaults(self) -> None:
        item = _schedule_item(1, "dirty", "ceramic", "hall_x", 0.5, dwell=None, gate_walk=None)
        acc = account_route([item], _cfg(default_dwell_minutes=30.0, default_gate_walk_minutes=12.0))
        self.assertAlmostEqual(acc.viewing_minutes, 30.0)
        self.assertAlmostEqual(acc.gate_access_minutes, 12.0)
        self.assertAlmostEqual(acc.exit_walk_minutes, 12.0)


class TestWindowOrdering(unittest.TestCase):
    def test_greedy_keeps_sliding_window_distinct(self) -> None:
        items = [
            _schedule_item(1, "a", "calligraphy", "h1", 0.9, 10, 2),
            _schedule_item(2, "b", "calligraphy", "h2", 0.8, 10, 2),
            _schedule_item(3, "c", "bronze", "h3", 0.7, 10, 2),
            _schedule_item(4, "d", "ceramic", "h4", 0.6, 10, 2),
        ]
        ordered = window_aware_order(items, window_size=3, max_per_theme=1)
        themes = [it.theme for it in ordered]
        self.assertEqual(count_window_violations(themes, 3, 1), 0)
        # Highest score always leads.
        self.assertEqual(ordered[0].exhibit_id, "a")

    def test_two_same_theme_combo_is_window_infeasible(self) -> None:
        items = [
            _schedule_item(1, "a", "bronze", "h1", 0.9, 10, 2),
            _schedule_item(2, "b", "bronze", "h2", 0.8, 10, 2),
        ]
        ordered = window_aware_order(items, 3, 1)
        self.assertGreater(count_window_violations([it.theme for it in ordered], 3, 1), 0)


class TestPlannerShrink(unittest.TestCase):
    def _planner(self) -> VisitTimeBudgetPlanner:
        return VisitTimeBudgetPlanner(_cfg())

    def test_full_slate_kept_when_budget_generous(self) -> None:
        items = [
            _schedule_item(1, "a", "calligraphy", "hall_east_01", 1.0, 20, 4),
            _schedule_item(2, "b", "bronze", "hall_west_01", 0.9, 20, 4),
            _schedule_item(3, "c", "ceramic", "hall_east_02", 0.8, 20, 4),
        ]
        plan = self._planner().plan(_schedule(items), VisitorContext(visitor_id="v", visit_hour=10), _policy())
        self.assertEqual(plan.final_count, 3)
        self.assertFalse(plan.shrunk)
        self.assertEqual(plan.shrink_reason, "none")
        self.assertTrue(plan.within_budget)
        self.assertTrue(plan.window_preserved)
        self.assertEqual(plan.final_schedule.ranked_items[0].rank_position, 1)
        self.assertEqual([it.rank_position for it in plan.final_schedule.ranked_items], [1, 2, 3])

    def test_tight_budget_shrinks_and_never_exceeds_budget(self) -> None:
        items = [
            _schedule_item(i + 1, f"e{i}", theme, hall, score, dwell=40.0, gate_walk=8.0)
            for i, (theme, hall, score) in enumerate(
                [
                    ("calligraphy", "hall_east_01", 0.95),
                    ("bronze", "hall_west_01", 0.90),
                    ("ceramic", "hall_east_02", 0.85),
                    ("digital_art", "hall_south_digital", 0.80),
                    ("calligraphy", "hall_north_annex", 0.70),
                    ("bronze", "hall_west_02", 0.60),
                ]
            )
        ]
        visitor = VisitorContext(visitor_id="v", remaining_minutes=70.0)
        plan = self._planner().plan(_schedule(items), visitor, _policy())
        self.assertLess(plan.final_count, len(items))
        self.assertTrue(plan.shrunk)
        self.assertLessEqual(plan.total_time_minutes, plan.budget_minutes + 1e-6)
        self.assertTrue(plan.within_budget)
        self.assertTrue(plan.window_preserved)
        # Delivered schedule ids match the plan and ranks are contiguous.
        self.assertEqual(
            [it.exhibit_id for it in plan.final_schedule.ranked_items],
            list(plan.selected_ids),
        )
        self.assertEqual(
            [it.rank_position for it in plan.final_schedule.ranked_items],
            list(range(1, plan.final_count + 1)),
        )
        # Every emitted item carries the active policy version (same-version booking).
        self.assertTrue(all(it.policy_version == 1 for it in plan.final_schedule.ranked_items))

    def test_high_value_long_blockbuster_survives_naive_time_compression_trap(self) -> None:
        """Anti-naive proof: a high-score long-dwell blockbuster must be retained when the
        budget can afford it, whereas a longest-first compression would discard it in
        favour of three low-value short exhibits."""
        items = [
            _schedule_item(1, "blockbuster_long_cta", "calligraphy", "hall_east_01", 0.95, dwell=55.0, gate_walk=5.0),
            _schedule_item(2, "short_bronze", "bronze", "hall_west_02", 0.50, dwell=20.0, gate_walk=4.0),
            _schedule_item(3, "short_ceramic", "ceramic", "hall_east_02", 0.45, dwell=20.0, gate_walk=4.0),
            _schedule_item(4, "short_digital", "digital_art", "hall_south_digital", 0.40, dwell=20.0, gate_walk=4.0),
        ]
        visitor = VisitorContext(visitor_id="v", remaining_minutes=120.0)
        plan = self._planner().plan(_schedule(items), visitor, _policy())
        selected = set(plan.selected_ids)
        self.assertIn("blockbuster_long_cta", selected)
        self.assertLessEqual(plan.total_time_minutes, 120.0 + 1e-6)
        self.assertTrue(plan.window_preserved)

        retained_value = sum(
            next(it.final_schedule_score for it in items if it.exhibit_id == eid)
            for eid in plan.selected_ids
        )
        all_shorts_value = 0.50 + 0.45 + 0.40
        self.assertGreater(retained_value, all_shorts_value)
        # The optimum keeps the blockbuster plus at least one short companion.
        self.assertGreaterEqual(plan.final_count, 2)

    def test_budget_below_shortest_route_emits_safe_empty_combo(self) -> None:
        items = [
            _schedule_item(1, "long_one", "calligraphy", "hall_east_01", 0.9, dwell=50.0, gate_walk=10.0),
        ]
        visitor = VisitorContext(visitor_id="v", remaining_minutes=10.0)
        plan = self._planner().plan(_schedule(items), visitor, _policy())
        self.assertEqual(plan.final_count, 0)
        self.assertEqual(plan.shrink_reason, "budget_below_shortest_route")
        self.assertEqual(plan.final_schedule.ranked_items, ())
        self.assertTrue(plan.within_budget)
        self.assertIsNotNone(plan.accounting)
        self.assertEqual(plan.accounting.total_minutes, 0.0)
        self.assertEqual(plan.selected_ids, ())
        self.assertEqual(plan.dropped_ids, ("long_one",))

    def test_deterministic_plan_across_repeated_runs(self) -> None:
        items = [
            _schedule_item(i + 1, f"e{i}", t, h, 1.0 - 0.07 * i, dwell=25 + 3 * i, gate_walk=6 + i)
            for i, (t, h) in enumerate(
                [
                    ("calligraphy", "hall_east_01"),
                    ("bronze", "hall_west_01"),
                    ("ceramic", "hall_east_02"),
                    ("digital_art", "hall_south_digital"),
                    ("calligraphy", "hall_north_annex"),
                ]
            )
        ]
        visitor = VisitorContext(visitor_id="v", visit_hour=16)
        planner = self._planner()
        first = planner.plan(_schedule(items), visitor, _policy()).to_dict()
        second = planner.plan(_schedule(items), visitor, _policy()).to_dict()
        self.assertEqual(first["selected_ids"], second["selected_ids"])
        self.assertEqual(first["accounting"]["total_minutes"], second["accounting"]["total_minutes"])

    def test_disabled_config_keeps_slate_but_still_accounts(self) -> None:
        svc = VisitTimeBudgetService(_cfg(enabled=False))
        items = [_schedule_item(1, "a", "calligraphy", "hall_east_01", 0.9, 30, 6)]
        plan = svc.plan_final_combo(_schedule(items), VisitorContext(visitor_id="v"), _policy())
        self.assertFalse(plan.enabled)
        self.assertEqual(plan.shrink_reason, "disabled")
        self.assertEqual(plan.final_count, 1)
        self.assertIsNotNone(plan.accounting)


class TestServiceMapping(unittest.TestCase):
    def test_from_mapping_parses_config_and_matrix(self) -> None:
        svc = VisitTimeBudgetService.from_mapping(
            {
                "enabled": False,
                "default_closing_hour": 17.5,
                "cross_zone_transfer_minutes": 12,
                "hall_walk_matrix": {"east": {"west": 7.5}},
            }
        )
        self.assertFalse(svc.config.enabled)
        self.assertEqual(svc.config.default_closing_hour, 17.5)
        self.assertEqual(svc.config.cross_zone_transfer_minutes, 12.0)
        self.assertEqual(svc.config.hall_walk_matrix["east"]["west"], 7.5)

    def test_from_mapping_none_uses_defaults(self) -> None:
        svc = VisitTimeBudgetService.from_mapping(None)
        self.assertTrue(svc.config.enabled)
        self.assertEqual(svc.config.default_closing_hour, 18.0)


class TestPipelineIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="tb_pipeline_")
        self.tmp = Path(self._tmp.name)
        self.db_path = self.tmp / "tb_pipeline.db"
        self.policy_path = default_policy_config_path()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _normal_payload(self) -> dict:
        return json.loads(
            (Path(__file__).resolve().parents[1] / "sample_data" / "exhibit_candidates_normal.json").read_text(
                encoding="utf-8"
            )
        )

    def test_pipeline_delivers_budget_shrunk_window_compliant_ledger(self) -> None:
        pipeline = MuseumRankPipeline(db_path=self.db_path, policy_config_path=self.policy_path)
        payload = self._normal_payload()
        payload["visitor"]["remaining_minutes"] = 150.0
        result = pipeline.run_rerank(payload)

        tb = result["time_budget"]
        self.assertEqual(tb["budget_minutes"], 150.0)
        self.assertLessEqual(tb["total_time_minutes"], 150.0 + 1e-6)
        self.assertTrue(tb["within_budget"])
        self.assertTrue(tb["window_preserved"])

        final_ids = [it["exhibit_id"] for it in result["schedule"]["ranked_items"]]
        self.assertEqual(final_ids, tb["selected_ids"])
        self.assertLessEqual(len(final_ids), 8)
        # The pre-budget M5 slate is preserved for audit.
        self.assertGreaterEqual(result["schedule_before_time_budget"]["ranked_count"], len(final_ids))

        # Sliding-window invariant holds on the delivered combo via the public M4 checker.
        violations = ThemeWindowMixerService.evaluate_window_violations(
            [it["theme"] for it in result["schedule"]["ranked_items"]],
            window_size=tb["window_size"],
            max_per_theme=tb["max_per_theme_in_window"],
        )
        self.assertEqual(violations, 0)

        # M7 reconciliation is fully green and carries the new time-budget invariant + audit.
        self.assertTrue(result["reconciliation"]["all_passed"])
        check_by_name = {c["name"]: c for c in result["reconciliation"]["checks"]}
        self.assertIn("visit_time_budget_route", check_by_name)
        self.assertTrue(check_by_name["visit_time_budget_route"]["passed"])
        self.assertEqual(result["reconciliation"]["time_budget"]["policy_version"], result["policy_version"])

        # The persisted ledger (re-fetched from WAL) books the shrunk combo at the same version.
        ledger = pipeline.recorder_service.fetch_ledger(result["batch_id"])
        self.assertIsNotNone(ledger)
        assert ledger is not None
        self.assertEqual(ledger.policy_version, result["policy_version"])
        self.assertEqual([it["exhibit_id"] for it in ledger.ranked_items], final_ids)
        self.assertTrue(ledger.reconciliation.all_passed)
        self.assertIsNotNone(ledger.reconciliation.time_budget)

    def test_near_closing_payload_shrinks_through_existing_entry(self) -> None:
        pipeline = MuseumRankPipeline(db_path=self.db_path, policy_config_path=self.policy_path)
        payload = self._normal_payload()
        payload["visitor"]["visit_hour"] = 18  # default config closing hour 19 -> 60m budget
        result = pipeline.run_rerank(payload)
        tb = result["time_budget"]
        self.assertEqual(tb["budget_minutes"], 60.0)
        self.assertLessEqual(tb["total_time_minutes"], 60.0 + 1e-6)
        self.assertLess(result["schedule"]["ranked_count"], 8)
        self.assertTrue(result["reconciliation"]["all_passed"])

    def test_capacity_tightening_v2_shrinks_and_ledgers_same_version(self) -> None:
        pipeline = MuseumRankPipeline(db_path=self.db_path, policy_config_path=self.policy_path)
        payload = self._normal_payload()
        v1 = pipeline.run_rerank(payload)
        self.assertEqual(v1["policy_version"], 1)

        pipeline.quota_service.update_policy_optimistic(
            QuotaUpdateRequest(
                policy_id=pipeline.quota_service.policy_id,
                expected_version=1,
                total_slots=6,
                hall_caps={"hall_east_01": 100, "hall_west_01": 120},
                reason="holiday capacity tightening",
                updated_by="chief_curator",
            )
        )
        v2 = pipeline.run_rerank(payload)
        self.assertEqual(v2["policy_version"], 2)
        self.assertEqual(v2["reconciliation"]["policy_version"], 2)
        self.assertEqual(v2["time_budget"]["policy_version"], 2)
        self.assertTrue(v2["reconciliation"]["all_passed"])
        self.assertTrue(all(it["policy_version"] == 2 for it in v2["schedule"]["ranked_items"]))
        self.assertLessEqual(v2["schedule"]["ranked_count"], 6)

        ledger = pipeline.recorder_service.fetch_ledger(v2["batch_id"])
        assert ledger is not None
        self.assertEqual(ledger.policy_version, 2)
        self.assertEqual(ledger.reconciliation.time_budget["policy_version"], 2)
        self.assertTrue(
            {c.name: c.passed for c in ledger.reconciliation.checks}["visit_time_budget_route"]
        )

    def test_empty_candidates_still_reconcile_with_time_budget_stage(self) -> None:
        pipeline = MuseumRankPipeline(db_path=self.db_path, policy_config_path=self.policy_path)
        result = pipeline.run_rerank({"visitor": {"visitor_id": "vis_tb_empty"}, "candidates": []})
        self.assertEqual(result["schedule"]["ranked_count"], 0)
        self.assertEqual(result["time_budget"]["final_count"], 0)
        self.assertTrue(result["reconciliation"]["all_passed"])


if __name__ == "__main__":
    unittest.main()

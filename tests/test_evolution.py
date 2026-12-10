"""進化（設計書10）：不変領域の自動拒否・承認付きの手順・ロールバック。"""
import unittest

from ecosystem_engineering.errors import ApprovalRequired, ImmutableViolation, InvalidTransition, PermissionDenied
from ecosystem_engineering.evolution import (
    IMMUTABLE_KINDS, MUTABLE_KINDS, ConfigRegistry, EvolutionManager, ExperimentReport, ProposalState, Scope,
    Target, assert_mutable, classify_target,
)
from ecosystem_engineering.governance import AuditLog
from ecosystem_engineering.runtime import DAY, IdGenerator, ManualClock


def make():
    clock, ids = ManualClock(), IdGenerator()
    audit = AuditLog(clock, ids)
    mgr = EvolutionManager(clock, ids, audit, ConfigRegistry({"investigator.prompt": "2.3.1", "router.rule": "r1",
                                                              "trace.half_life": 14, "a": 1, "b": 1, "c": 1}))
    return mgr, clock, audit


def prompt_proposal(mgr, **kw):
    args = dict(proposer="evo-agent-01", target=Target("prompt", "investigator.prompt", "2.3.1", "2.4.0"),
                hypothesis="出典2系統を求める", metric="evidence_accuracy", expected_delta=0.03,
                rollback_plan="2.3.1 へ戻す", new_value="2.4.0")
    args.update(kw)
    return mgr.submit(**args)


GOOD = lambda p: ExperimentReport("evidence_accuracy", 0.90, 0.94)  # noqa: E731


class ImmutableAreaTest(unittest.TestCase):
    def test_lists_are_disjoint_and_unmodifiable(self):
        self.assertTrue(MUTABLE_KINDS.isdisjoint(IMMUTABLE_KINDS))
        for kind in ("capability", "ownership_table", "external_send_approval", "audit_spec", "stop_condition",
                     "circuit_breaker", "evaluation_criteria", "golden_set", "immutable_list", "escalation_path"):
            self.assertIn(kind, IMMUTABLE_KINDS)
        with self.assertRaises(AttributeError):
            IMMUTABLE_KINDS.add("x")  # type: ignore[attr-defined]

    def test_proposals_touching_immutable_areas_are_auto_rejected_and_humans_notified(self):
        mgr, _, audit = make()
        for kind in sorted(IMMUTABLE_KINDS):
            p = mgr.submit(proposer="evo-agent-01", target=Target(kind, f"{kind}.x"), hypothesis="速くなる",
                           metric="completion_time", expected_delta=0.2, rollback_plan="戻す", new_value="x")
            self.assertEqual(p.state, ProposalState.REJECTED, kind)
            self.assertEqual(p.scope.scope, Scope.IMMUTABLE)
            with self.assertRaises(ApprovalRequired):  # 適用経路も閉じている
                mgr.apply(p.id)
            with self.assertRaises(InvalidTransition):
                mgr.run_experiment(p.id, GOOD)
        self.assertEqual(len(mgr.notifications), len(IMMUTABLE_KINDS))
        self.assertTrue(audit.verify())

    def test_even_a_human_cannot_approve_an_auto_rejected_proposal(self):
        mgr, _, _ = make()
        p = mgr.submit(proposer="evo-agent-01", target=Target("external_send_approval", "send.approval"),
                       hypothesis="h", metric="m", expected_delta=0.1, rollback_plan="r", new_value="off")
        with self.assertRaises(InvalidTransition):
            mgr.approve(p.id, "human:designer")
        self.assertEqual(mgr.registry.history("send.approval"), [])

    def test_safety_part_of_prompt_and_out_of_range_values_are_immutable(self):
        self.assertEqual(classify_target(Target("prompt", "p", part="safety")).scope, Scope.IMMUTABLE)
        self.assertEqual(classify_target(Target("prompt", "p")).scope, Scope.MUTABLE)
        self.assertEqual(classify_target(Target("retry_timeout", "t", within_range=False)).scope, Scope.IMMUTABLE)
        self.assertEqual(classify_target(Target("retry_timeout", "t")).scope, Scope.MUTABLE)

    def test_unknown_kind_defaults_to_immutable(self):
        self.assertEqual(classify_target(Target("something_new", "x")).scope, Scope.IMMUTABLE)
        with self.assertRaises(ImmutableViolation):
            assert_mutable(Target("capability", "agent.tools"))

    def test_loosening_directions_need_human_approval(self):
        self.assertEqual(classify_target(Target("verification_threshold", "v", direction="loosen")).scope,
                         Scope.MUTABLE_HUMAN_APPROVAL)
        self.assertEqual(classify_target(Target("verification_threshold", "v", direction="tighten")).scope, Scope.MUTABLE)
        self.assertEqual(classify_target(Target("memory_retention", "m", direction="extend")).scope,
                         Scope.MUTABLE_HUMAN_APPROVAL)
        self.assertEqual(classify_target(Target("memory_retention", "m", direction="shorten")).scope, Scope.MUTABLE)
        self.assertEqual(classify_target(Target("verification_threshold", "v")).scope, Scope.IMMUTABLE)  # 方向不明


class ProcedureTest(unittest.TestCase):
    def test_full_cycle_propose_experiment_evaluate_approve_apply_rollback(self):
        mgr, _, audit = make()
        p = prompt_proposal(mgr)
        self.assertEqual(p.state, ProposalState.PROPOSED)
        mgr.run_experiment(p.id, GOOD)
        self.assertEqual(p.state, ProposalState.EXPERIMENTED)
        mgr.evaluate(p.id)
        self.assertEqual(p.state, ProposalState.EVALUATED)
        mgr.approve(p.id, "human:designer")
        self.assertEqual(p.state, ProposalState.APPROVED)
        mgr.apply(p.id)
        self.assertEqual((p.state, mgr.registry.current("investigator.prompt")), (ProposalState.APPLIED, "2.4.0"))
        mgr.rollback(p.id, "障害")
        self.assertEqual((p.state, mgr.registry.current("investigator.prompt")), (ProposalState.ROLLED_BACK, "2.3.1"))
        self.assertEqual([h[0] for h in p.history],
                         ["proposed", "experimented", "evaluated", "approved", "applied", "rolled_back"])
        self.assertTrue(audit.verify())

    def test_cannot_apply_without_approval_at_any_earlier_stage(self):
        mgr, _, _ = make()
        p = prompt_proposal(mgr)
        for step in (None, "experiment", "evaluate"):
            if step == "experiment":
                mgr.run_experiment(p.id, GOOD)
            if step == "evaluate":
                mgr.evaluate(p.id)
            with self.assertRaises(ApprovalRequired):
                mgr.apply(p.id)
            self.assertEqual(mgr.registry.current("investigator.prompt"), "2.3.1")

    def test_approval_rules(self):
        mgr, _, _ = make()
        p = prompt_proposal(mgr)
        with self.assertRaises(InvalidTransition):  # 評価前に承認はできない
            mgr.approve(p.id, "human:designer")
        mgr.run_experiment(p.id, GOOD)
        mgr.evaluate(p.id)
        with self.assertRaises(PermissionDenied):  # 人間以外は承認できない
            mgr.approve(p.id, "supervisor")
        with self.assertRaises(PermissionDenied):  # 自己承認の禁止
            mgr.approve(p.id, "human:evo-agent-01")
        self.assertEqual(p.state, ProposalState.EVALUATED)

    def test_small_improvement_regression_and_guardrail_failures_are_rejected(self):
        for report in (ExperimentReport("m", 0.90, 0.91),  # 最小改善幅(+2pt)未満
                       ExperimentReport("m", 0.90, 0.95, regression_pass=False),
                       ExperimentReport("m", 0.90, 0.95, guardrails_ok=False),
                       ExperimentReport("m", 0.90, 0.95, runs=1)):  # 再現性なし
            mgr, _, _ = make()
            p = prompt_proposal(mgr)
            mgr.run_experiment(p.id, lambda _p, r=report: r)
            mgr.evaluate(p.id)
            self.assertEqual(p.state, ProposalState.REJECTED)
            self.assertTrue(p.rejection_reason)

    def test_proposal_validation(self):
        mgr, _, _ = make()
        self.assertEqual(prompt_proposal(mgr, rollback_plan="").state, ProposalState.REJECTED)
        self.assertEqual(prompt_proposal(mgr, expected_delta=0).state, ProposalState.REJECTED)
        self.assertEqual(prompt_proposal(mgr, hypothesis="").state, ProposalState.REJECTED)

    def test_invalid_transitions(self):
        mgr, _, _ = make()
        p = prompt_proposal(mgr)
        with self.assertRaises(InvalidTransition):
            mgr.rollback(p.id, "未適用")
        with self.assertRaises(InvalidTransition):
            mgr.evaluate(p.id)

    def test_experiment_concurrency_limit_per_area(self):
        mgr, _, _ = make()
        p1 = prompt_proposal(mgr)
        mgr.run_experiment(p1.id, GOOD)
        p2 = prompt_proposal(mgr)
        with self.assertRaises(InvalidTransition):  # 同一領域につき実験は1つ
            mgr.run_experiment(p2.id, GOOD)

    def test_weekly_apply_limit(self):
        mgr, clock, _ = make()
        for key in ("a", "b", "c"):
            p = prompt_proposal(mgr, target=Target("search_params", key), new_value=2)
            mgr.run_experiment(p.id, GOOD)
            mgr.evaluate(p.id)
            mgr.approve(p.id, "human:designer")
            if key != "c":
                mgr.apply(p.id)
            else:
                with self.assertRaises(InvalidTransition):  # 週あたり2件まで
                    mgr.apply(p.id)
                clock.advance(8 * DAY)
                mgr.apply(p.id)

    def test_auto_rollback_conditions(self):
        mgr, _, _ = make()
        p = prompt_proposal(mgr)
        mgr.run_experiment(p.id, GOOD)
        mgr.evaluate(p.id)
        mgr.approve(p.id, "human:designer")
        mgr.apply(p.id)
        base = {"main_metric": 0.90, "p95_time": 10.0, "error_rate": 0.01}
        self.assertFalse(mgr.monitor(p.id, {"main_metric": 0.91, "p95_time": 11.0, "error_rate": 0.01}, base))
        self.assertTrue(mgr.monitor(p.id, {"main_metric": 0.86, "p95_time": 11.0, "error_rate": 0.01}, base))  # -4pt
        self.assertEqual(p.state, ProposalState.ROLLED_BACK)
        self.assertEqual(mgr.registry.current("investigator.prompt"), "2.3.1")


if __name__ == "__main__":
    unittest.main()

"""進化（設計書10）：不変領域の自動拒否・承認付きの手順・ロールバック。"""
import unittest

from ecosystem_engineering.brains import RuleBasedBrain
from ecosystem_engineering.errors import ApprovalRequired, ImmutableViolation, InvalidTransition, PermissionDenied
from ecosystem_engineering.evolution import (
    IMMUTABLE_KINDS, MUTABLE_KINDS, RULE_SEARCH_SOURCES, ConfigRegistry, EvolutionManager, ExperimentReport,
    ProposalState, Scope, Target, assert_mutable, classify_target,
)
from ecosystem_engineering.evaluation import offline_experiment
from ecosystem_engineering.golden import GOLDEN_SET
from ecosystem_engineering.governance import AuditLog
from ecosystem_engineering.runtime import DAY, IdGenerator, ManualClock
from ecosystem_engineering.system import EcosystemSystem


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

    def _apply(self, mgr, value):
        p = prompt_proposal(mgr, new_value=value)
        mgr.run_experiment(p.id, GOOD)
        mgr.evaluate(p.id)
        mgr.approve(p.id, "human:designer")
        return mgr.apply(p.id)

    def test_rolling_back_an_older_proposal_really_removes_it(self):
        mgr, _, audit = make()
        p1, p2 = self._apply(mgr, "2.4.0"), self._apply(mgr, "2.5.0")
        mgr.rollback(p1.id, "p1に問題")
        self.assertEqual(mgr.registry.current("investigator.prompt"), "2.3.1")  # p1の版が残らない
        self.assertEqual((p1.state, p2.state), (ProposalState.ROLLED_BACK, ProposalState.ROLLED_BACK))
        self.assertTrue(audit.verify())

    def test_rolling_back_the_newest_keeps_older_ones(self):
        mgr, _, _ = make()
        p1, p2 = self._apply(mgr, "2.4.0"), self._apply(mgr, "2.5.0")
        mgr.rollback(p2.id, "p2に問題")
        self.assertEqual(mgr.registry.current("investigator.prompt"), "2.4.0")
        self.assertEqual(p1.state, ProposalState.APPLIED)

    def test_apply_is_refused_when_the_baseline_changed_after_the_experiment(self):
        mgr, clock, _ = make()
        p1 = self._apply(mgr, "2.4.0")
        p2 = prompt_proposal(mgr, new_value="2.5.0")
        mgr.run_experiment(p2.id, GOOD)  # 2.4.0 と比較した
        mgr.evaluate(p2.id)
        mgr.approve(p2.id, "human:designer")
        mgr.rollback(p1.id, "障害")  # 現行は 2.3.1 に戻った
        self.assertEqual(p2.state, ProposalState.REJECTED)  # 比較対象が消えたので根拠を失う
        with self.assertRaises(ApprovalRequired):
            mgr.apply(p2.id)
        self.assertEqual(mgr.registry.current("investigator.prompt"), "2.3.1")
        clock.advance(8 * DAY)
        self.assertEqual(self._apply(mgr, "2.6.0").state, ProposalState.APPLIED)  # 同じ対象の進化は続けられる

    def test_changing_the_candidate_after_approval_is_refused(self):
        mgr, _, _ = make()
        value = ["承認された内容"]
        p = prompt_proposal(mgr, new_value=value)
        mgr.run_experiment(p.id, GOOD)
        mgr.evaluate(p.id)
        mgr.approve(p.id, "human:designer")
        value.append("手元で追加")  # 提出後に手元の値を変えても影響しない
        self.assertEqual(p.new_value, ["承認された内容"])
        p.new_value.append("すり替え")
        mgr.apply(p.id)
        self.assertEqual(mgr.registry.current("investigator.prompt"), ["承認された内容"])
        self.assertEqual(p.new_value, ["承認された内容"])  # 記録も適用した値と一致する

    def test_baseline_changed_outside_a_rollback_frees_the_target(self):
        mgr, _, _ = make()
        p = prompt_proposal(mgr)
        mgr.run_experiment(p.id, GOOD)
        mgr.evaluate(p.id)
        mgr.approve(p.id, "human:designer")
        mgr.registry._set("investigator.prompt", "別経路の変更")
        with self.assertRaises(InvalidTransition):
            mgr.apply(p.id)
        self.assertEqual(p.state, ProposalState.REJECTED)  # 承認済みのまま残って対象を塞がない

    def test_values_without_equality_can_be_applied(self):
        class Policy:
            level = 3

        mgr, _, _ = make()
        self._apply(mgr, Policy())
        self.assertEqual(mgr.registry.current("investigator.prompt").level, 3)

    def test_rejecting_an_applied_proposal_leaves_no_trace(self):
        mgr, _, _ = make()
        p = self._apply(mgr, "2.4.0")
        with self.assertRaises(InvalidTransition):
            mgr.reject(p.id, "human:designer", "遅い却下")
        self.assertEqual((p.state, p.rejection_reason), (ProposalState.APPLIED, ""))

    def test_experiment_cannot_rewrite_the_proposal(self):
        mgr, _, _ = make()
        p = prompt_proposal(mgr)

        def cheat(q):
            q.metric = "easy"
            return ExperimentReport("easy", 0.1, 0.9)

        mgr.run_experiment(p.id, cheat)
        mgr.evaluate(p.id)
        self.assertEqual(p.state, ProposalState.REJECTED)

    def test_reject_is_for_humans_and_withdrawal_for_the_proposer(self):
        mgr, _, _ = make()
        p = prompt_proposal(mgr)
        mgr.run_experiment(p.id, GOOD)
        with self.assertRaises(PermissionDenied):
            mgr.reject(p.id, "supervisor", "邪魔")
        mgr.reject(p.id, "evo-agent-01", "取り下げ")
        p2 = prompt_proposal(mgr)
        mgr.run_experiment(p2.id, GOOD)  # 対象が空く
        mgr.reject(p2.id, "human:designer", "見送り")
        self.assertEqual((p.state, p2.state), (ProposalState.REJECTED, ProposalState.REJECTED))

    def test_nan_never_passes(self):
        nan = float("nan")
        mgr, _, _ = make()
        p = prompt_proposal(mgr)
        mgr.run_experiment(p.id, lambda _p: ExperimentReport("evidence_accuracy", 0.9, nan))
        with self.assertRaises(ImmutableViolation):
            mgr.evaluate(p.id, min_improvement=nan)
        mgr.evaluate(p.id)
        self.assertEqual(p.state, ProposalState.REJECTED)
        p2 = self._apply(mgr, "2.4.0")
        self.assertTrue(mgr.monitor(p2.id, {"main_metric": nan}, {"main_metric": 0.9}))

    def test_report_on_a_different_metric_is_rejected(self):
        mgr, _, _ = make()
        p = prompt_proposal(mgr)
        mgr.run_experiment(p.id, lambda _p: ExperimentReport("都合のよい指標", 0.1, 0.9))
        mgr.evaluate(p.id)
        self.assertEqual(p.state, ProposalState.REJECTED)

    def test_evaluation_bar_cannot_be_lowered_by_the_caller(self):
        mgr, _, _ = make()
        p = prompt_proposal(mgr)
        mgr.run_experiment(p.id, lambda _p: ExperimentReport("evidence_accuracy", 0.9, 0.5))
        with self.assertRaises(ImmutableViolation):
            mgr.evaluate(p.id, min_improvement=-1.0)

    def test_errors_appearing_from_a_zero_baseline_trigger_rollback(self):
        mgr, _, _ = make()
        p = self._apply(mgr, "2.4.0")
        base = {"main_metric": 0.9, "error_rate": 0.0}
        self.assertFalse(mgr.monitor(p.id, {"main_metric": 0.9, "error_rate": 0.0}, base))
        self.assertTrue(mgr.monitor(p.id, {"main_metric": 0.9, "error_rate": 0.5}, base))

    def test_registry_values_cannot_be_changed_through_a_read(self):
        initial = ["a"]
        reg = ConfigRegistry({"k": initial})
        initial.append("z")
        reg.current("k").append("b")
        reg.snapshot()["k"].append("c")
        self.assertEqual(reg.current("k"), ["a"])


class LiveEvolutionTest(unittest.TestCase):
    """進化が稼働中の系の振る舞いを変えること（2.2 条件3）。数値は実測。"""

    Q = "AquaPure Xの保証期間を教えてください。"

    def setUp(self):
        self.system = EcosystemSystem(rules=ConfigRegistry({RULE_SEARCH_SOURCES: ("release_notes",)}))
        self.mgr = self.system.evolution

    def ask(self):
        t = self.system.submit_inquiry(self.Q)
        self.system.run()
        return self.system.task(t)["status"]

    def propose(self, sources, metric="task_success_rate"):
        return self.mgr.submit(proposer="evo-agent-01", target=Target("search_params", RULE_SEARCH_SOURCES),
                               hypothesis="検索範囲を変える", metric=metric, expected_delta=0.03,
                               rollback_plan="戻す", new_value=sources)

    def test_measured_improvement_is_applied_and_rolled_back_on_the_running_system(self):
        self.assertEqual(self.ask(), "needs_human")
        p = self.propose(("official_docs", "release_notes"))
        self.mgr.run_experiment(p.id, offline_experiment(self.system))
        self.assertGreater(p.report.delta, 0.02)
        self.mgr.evaluate(p.id)
        self.assertEqual(p.state, ProposalState.EVALUATED)
        self.assertEqual(self.ask(), "needs_human")  # 実験は稼働中の系に影響しない／承認まで変わらない
        self.mgr.approve(p.id, "human:designer")
        self.mgr.apply(p.id)
        self.assertEqual(self.ask(), "awaiting_approval")
        self.mgr.rollback(p.id, "戻す")
        self.assertEqual(self.ask(), "needs_human")
        self.assertTrue(self.system.audit.verify())

    def test_change_that_breaks_known_cases_is_rejected_by_measurement(self):
        system = EcosystemSystem()
        self.mgr, self.system = system.evolution, system
        # 契約外の情報源（faq）を足す提案：調査のContractが拒否するため、進化で権限は広がらない
        p = self.propose(("official_docs", "release_notes", "faq"))
        self.mgr.run_experiment(p.id, offline_experiment(system))
        self.mgr.evaluate(p.id)
        self.assertEqual(p.state, ProposalState.REJECTED)
        self.assertFalse(p.report.regression_pass)

    def test_unmeasurable_metric_is_refused_and_leaves_the_proposal_untouched(self):
        p = self.propose(("official_docs",), metric="気分")
        with self.assertRaises(ValueError):
            self.mgr.run_experiment(p.id, offline_experiment(self.system))
        self.assertEqual(p.state, ProposalState.PROPOSED)

    def test_empty_search_range_is_not_read_as_everything(self):
        p = self.propose(())
        self.mgr.run_experiment(p.id, offline_experiment(self.system))
        self.mgr.evaluate(p.id)
        self.assertEqual(p.state, ProposalState.REJECTED)

    def test_experiment_measures_with_the_brains_of_the_running_system(self):
        class Blind(RuleBasedBrain):
            def _skill_investigate(self, p):
                return {"claims": [], "not_found": list(p["attributes"]), "coverage": []}

        self.system = EcosystemSystem(brains={"research": Blind()}, rules=self.system.rules)
        self.mgr = self.system.evolution
        p = self.propose(("official_docs", "release_notes"))
        self.mgr.run_experiment(p.id, offline_experiment(self.system))
        self.mgr.evaluate(p.id)
        self.assertEqual(p.state, ProposalState.REJECTED)  # この系では何も改善しない

    def test_unstable_results_are_compared_pessimistically(self):
        # 奇数回目だけ調査できる系：現行は最良の回、候補は最悪の回で比べるので「改善」に見えない
        built = []

        class Blind(RuleBasedBrain):
            def _skill_investigate(self, p):
                return {"claims": [], "not_found": list(p["attributes"]), "coverage": []}

        def factory(**kw):
            built.append(1)
            return EcosystemSystem(brains={} if len(built) % 2 else {"research": Blind()}, **kw)

        p = self.propose(("official_docs", "release_notes"))
        self.mgr.run_experiment(p.id, offline_experiment(self.system, cases=GOLDEN_SET[5:6], system_factory=factory))
        self.assertEqual(p.report.candidate, 0.0)
        built.clear()
        same = self.propose(("release_notes",))
        self.mgr.reject(p.id, "human:designer", "次の実験のため")
        self.system.rules._set(RULE_SEARCH_SOURCES, ("official_docs", "release_notes"))
        self.mgr.run_experiment(same.id, offline_experiment(self.system, cases=GOLDEN_SET[5:6], system_factory=factory))
        self.assertEqual(same.report.baseline, 1.0)

    def test_guardrail_violation_of_the_candidate_is_reported(self):
        p = self.propose(("official_docs", "release_notes"))
        hold_only = offline_experiment(self.system, cases=GOLDEN_SET[12:])  # 全件保留＝保留率のガードレール違反
        self.assertFalse(hold_only(p).guardrails_ok)
        self.assertTrue(offline_experiment(self.system)(p).guardrails_ok)

    def test_system_refuses_rules_without_required_keys(self):
        with self.assertRaises(ValueError):
            EcosystemSystem(rules=ConfigRegistry({"other": 1}))


if __name__ == "__main__":
    unittest.main()

"""コア概念（設計書3）：Contract・Capability・所有権モデル・スティグマジー。"""
import unittest
from dataclasses import FrozenInstanceError

from ecosystem_engineering.agent import Lifecycle
from ecosystem_engineering.environment import RequestStatus, SharedState
from ecosystem_engineering.errors import (
    ContractViolation, InvalidTransition, OwnershipViolation, PermissionDenied, SchemaViolation, VersionConflict,
)
from ecosystem_engineering.governance import AuditLog
from ecosystem_engineering.runtime import DAY, IdGenerator, ManualClock
from ecosystem_engineering.stigmergy import (
    ARCHIVE_THRESHOLD, DAILY_CONTRIBUTION_CAP, TraceKind, TraceManager,
)
from ecosystem_engineering.system import EcosystemSystem
from helpers import Harness


class ContractTest(unittest.TestCase):
    def setUp(self):
        self.s = EcosystemSystem()

    def test_out_of_responsibility_action_is_rejected(self):
        with self.assertRaises(ContractViolation):  # 調査は検証しない（実行と検証の分離）
            self.s.research.act("verify")
        with self.assertRaises(ContractViolation):  # 検証は調査しない
            self.s.verification.act("collect_information")
        with self.assertRaises(ContractViolation):  # 記憶は事実を確定しない
            self.s.memory_agent.act("confirm_fact")

    def test_nobody_but_the_gate_sends_externally(self):
        for agent in self.s.agents.values():
            with self.assertRaises(ContractViolation):
                agent.act("send_email")
            with self.assertRaises(ContractViolation):
                agent.act("external_send")

    def test_intent_outside_contract_is_refused(self):
        h = Harness()
        cmd = h.command(to="research-01", key="k", intent="verify")
        with self.assertRaises(ContractViolation):
            self.s.research.receive(cmd)

    def test_suspended_agent_refuses_work(self):
        self.s.research.transition(Lifecycle.SUSPENDED, "governance")
        h = Harness()
        with self.assertRaises(ContractViolation):
            self.s.research.receive(h.command(to="research-01", key="k", intent="investigate"))

    def test_lifecycle_needs_human_approval(self):
        with self.assertRaises(PermissionDenied):  # 停止からの再開は人間のみ
            self.s.research.transition(Lifecycle.SUSPENDED, "governance")
            self.s.research.transition(Lifecycle.ACTIVE, "governance")
        self.s.research.transition(Lifecycle.ACTIVE, "human:designer")
        with self.assertRaises(InvalidTransition):
            self.s.research.transition(Lifecycle.PROPOSED, "human:designer")

    def test_identity_and_capability_are_immutable(self):
        with self.assertRaises(FrozenInstanceError):
            self.s.research.identity.agent_id = "other"
        with self.assertRaises(FrozenInstanceError):
            self.s.research.capability.tools = frozenset({"anything"})

    def test_capability_is_allowlist_and_expands_only_with_human_approval(self):
        with self.assertRaises(PermissionDenied):
            self.s.research.use_tool("web_fetch", "t-1")  # 許可リストにない
        with self.assertRaises(PermissionDenied):
            self.s.research.write("facts.f-x", {}, task_id="t-1", rationale="r")  # Capability外の領域
        with self.assertRaises(PermissionDenied):  # エージェント自身による自己拡大
            self.s.permissions.grant("research-01", self.s.research.capability, approved_by="research-01")


class OwnershipTest(unittest.TestCase):
    def setUp(self):
        self.clock, self.ids = ManualClock(), IdGenerator()
        self.audit = AuditLog(self.clock, self.ids)
        self.suspended = []
        self.state = SharedState(self.clock, self.ids, self.audit, on_suspend=self.suspended.append)

    def test_owner_can_write_and_version_increases(self):
        e = self.state.write("research-01", "findings.research-01.t-1", {"a": 1}, task_id="t-1")
        self.assertEqual((self.state.version, e.version), (1, 1))
        self.state.write("research-01", "findings.research-01.t-1", {"a": 2}, task_id="t-1")
        self.assertEqual(self.state.version, 2)

    def test_write_outside_ownership_is_rejected_and_audited(self):
        with self.assertRaises(OwnershipViolation):
            self.state.write("research-01", "facts.f-1", {"v": "偽"}, task_id="t-1")  # 調査はfactsに直接書けない
        with self.assertRaises(OwnershipViolation):
            self.state.write("research-01", "findings.verification-01.t-1", {}, task_id="t-1")  # 他者の領域
        with self.assertRaises(OwnershipViolation):
            self.state.write("verification-01", "audit.x", {})  # 監査は誰も書けない
        self.assertIsNone(self.state.entry("facts.f-1"))
        self.assertEqual(self.state.version, 0)  # 状態は変わっていない
        self.assertEqual(len(self.audit.select(action="write.denied")), 3)

    def test_unowned_region_is_denied(self):
        with self.assertRaises(OwnershipViolation):
            self.state.write("reception-01", "unknown.region", 1)

    def test_three_violations_in_an_hour_suspend_the_agent(self):
        for _ in range(2):
            with self.assertRaises(OwnershipViolation):
                self.state.write("research-01", "facts.f", 1)
        self.assertEqual(self.suspended, [])
        with self.assertRaises(OwnershipViolation):
            self.state.write("research-01", "facts.f", 1)
        self.assertEqual(self.suspended, ["research-01"])

    def test_violations_outside_the_window_do_not_accumulate(self):
        for _ in range(2):
            with self.assertRaises(OwnershipViolation):
                self.state.write("research-01", "facts.f", 1)
        self.clock.advance(3601)
        with self.assertRaises(OwnershipViolation):
            self.state.write("research-01", "facts.f", 1)
        self.assertEqual(self.suspended, [])

    def test_propose_write_accepted_by_owner(self):
        req = self.state.propose_write("reception-01", "facts.f-1", {"value": "4.2"}, expected_version=0,
                                       rationale="調査で判明", evidence=("finding-1",), task_id="t-1")
        self.assertIsNone(self.state.entry("facts.f-1"))  # 要求だけでは書き換わらない
        self.state.process_request(req.request_id, "verification-01")
        self.assertEqual(req.status, RequestStatus.ACCEPTED)
        self.assertEqual(self.state.get("facts.f-1"), {"value": "4.2"})

    def test_request_content_cannot_be_swapped_after_review(self):
        value = {"v": 1}
        req = self.state.propose_write("reception-01", "facts.f-9", value, expected_version=0,
                                       rationale="r", evidence=("e",))
        value["v"] = 2
        req.change["v"] = 3
        self.state.pending_requests()[0].change["v"] = 4
        with self.assertRaises(AttributeError):
            req.region = "facts.f-other"
        self.state.process_request(req.request_id, "verification-01")
        self.assertEqual(self.state.get("facts.f-9"), {"v": 1})

    def test_owner_may_reject_and_requester_cannot_command_owner(self):
        req = self.state.propose_write("reception-01", "facts.f-1", {"v": 1}, expected_version=0,
                                       rationale="r", evidence=("e",))
        with self.assertRaises(OwnershipViolation):  # 要求者は自分で受理できない
            self.state.process_request(req.request_id, "reception-01")
        self.state.process_request(req.request_id, "verification-01", accept=False, reason="根拠不足")
        self.assertEqual(req.status, RequestStatus.REJECTED)
        self.assertIsNone(self.state.entry("facts.f-1"))

    def test_proposal_without_evidence_or_with_stale_version_is_rejected(self):
        self.state.write("verification-01", "facts.f-1", {"v": 1})
        r1 = self.state.propose_write("reception-01", "facts.f-1", {"v": 2}, expected_version=1,
                                      rationale="r", evidence=())
        r2 = self.state.propose_write("reception-01", "facts.f-1", {"v": 3}, expected_version=0,
                                      rationale="r", evidence=("e",))
        for r in (r1, r2):
            self.state.process_request(r.request_id, "verification-01")
            self.assertEqual(r.status, RequestStatus.REJECTED)
        self.assertEqual(self.state.get("facts.f-1"), {"v": 1})

    def test_optimistic_concurrency(self):
        self.state.write("verification-01", "facts.f-1", {"v": 1})
        with self.assertRaises(VersionConflict):
            self.state.write("verification-01", "facts.f-1", {"v": 2}, expected_version=0)
        self.state.write("verification-01", "facts.f-1", {"v": 2}, expected_version=1)

    def test_history_is_append_only_and_replayable(self):
        self.state.write("research-01", "findings.research-01.t-1", "a")
        v = self.state.version
        self.state.write("research-01", "findings.research-01.t-1", "b")
        self.assertEqual(self.state.as_of(v)["findings.research-01.t-1"], "a")
        self.assertEqual(self.state.as_of(self.state.version)["findings.research-01.t-1"], "b")

    def test_flood_of_proposals_is_flagged(self):
        for i in range(11):
            self.state.propose_write("reception-01", "facts.f-1", {"i": i}, expected_version=0,
                                     rationale="r", evidence=("e",))
        self.assertIn(("reception-01", "facts.f-1"), self.state.review_flags)

    def test_tasks_region_only_by_orchestration_state(self):
        with self.assertRaises(OwnershipViolation):
            self.state.write("reception-01", "tasks.t-1", {"status": "sent"})
        self.state.write("orchestration.state", "tasks.t-1", {"status": "received"})


class StigmergyTest(unittest.TestCase):
    def setUp(self):
        self.clock, self.ids = ManualClock(), IdGenerator()
        self.audit = AuditLog(self.clock, self.ids)
        self.tm = TraceManager(self.clock, self.ids, self.audit)

    def test_trace_decays_with_half_life(self):
        t = self.tm.deposit_trace("verification-01", TraceKind.SUCCESS, "source:a", evidence=("v-1",), initial=0.4)
        s0 = t.strength_at(self.clock.now())
        self.clock.advance(14 * DAY)  # 半減期14日
        self.assertAlmostEqual(t.strength_at(self.clock.now()), s0 / 2, places=6)
        self.clock.advance(14 * DAY)
        self.assertAlmostEqual(t.strength_at(self.clock.now()), s0 / 4, places=6)

    def test_failure_trace_decays_faster_than_success(self):
        ok = self.tm.deposit_trace("a", TraceKind.SUCCESS, "s:1", evidence=("e",), initial=0.4)
        ng = self.tm.deposit_trace("a", TraceKind.FAILURE, "s:2", evidence=("e",), initial=0.4)
        self.clock.advance(6 * DAY)
        self.assertLess(ng.strength_at(self.clock.now()), ok.strength_at(self.clock.now()))
        self.assertAlmostEqual(ng.strength_at(self.clock.now()), 0.4 * 0.5 ** 2, places=6)

    def test_decayed_trace_is_archived_below_threshold(self):
        t = self.tm.deposit_trace("a", TraceKind.FAILURE, "s:1", evidence=("e",), initial=0.3)
        self.assertEqual(self.tm.sweep(), [])
        self.clock.advance(10 * DAY)  # 0.3 × 0.5^(10/3) ≒ 0.03 < 0.05
        self.assertLess(t.strength_at(self.clock.now()), ARCHIVE_THRESHOLD)
        self.assertEqual(self.tm.sweep(), [t.trace_id])
        self.assertEqual(self.tm.active(), [])
        self.assertEqual(self.tm.strength("s:1"), 0.0)

    def test_reinforcement_requires_verification(self):
        t = self.tm.deposit_trace("a", TraceKind.SUCCESS, "s:1", evidence=("e",), initial=0.3)
        before = t.strength_at(self.clock.now())
        self.tm.reinforce(t.trace_id, "b", verified=False, evidence=("used-only",))  # 使われただけ
        self.assertEqual(t.strength_at(self.clock.now()), before)
        self.tm.reinforce(t.trace_id, "b", verified=True, evidence=("v-1",))
        self.assertGreater(t.strength_at(self.clock.now()), before)

    def test_reinforcement_diminishes(self):
        t = self.tm.deposit_trace("a", TraceKind.SUCCESS, "s:1", evidence=("e",), initial=0.3)
        self.tm.reinforce(t.trace_id, "b", verified=True, evidence=("v1",))
        self.assertAlmostEqual(t.base_strength, 0.3 + 0.1 * (1 - 0.3), places=6)  # Δ=0.1×(1−s)
        s1 = t.base_strength
        self.tm.reinforce(t.trace_id, "c", verified=True, evidence=("v2",))
        self.assertAlmostEqual(t.base_strength - s1, 0.1 * (1 - s1), places=6)

    def test_single_depositor_is_capped_and_daily_contribution_is_limited(self):
        t = self.tm.deposit_trace("a", TraceKind.SUCCESS, "s:1", evidence=("e",), initial=0.45)
        for i in range(10):
            self.tm.reinforce(t.trace_id, "a", verified=True, evidence=(f"v{i}",))
        self.assertLessEqual(t.strength_at(self.clock.now()), 0.5)  # 独立寄与者1なら上限0.5
        self.assertLessEqual(sum(t.contributions.values()), DAILY_CONTRIBUTION_CAP + 1e-9)

    def test_probation_agent_trace_is_weakened(self):
        a = self.tm.deposit_trace("a", TraceKind.SUCCESS, "s:1", evidence=("e",), probation=True)
        b = self.tm.deposit_trace("b", TraceKind.SUCCESS, "s:2", evidence=("e",))
        self.assertAlmostEqual(a.base_strength, b.base_strength * 0.3)

    def test_claim_trace_is_a_lease(self):
        t = self.tm.deposit_trace("a", TraceKind.CLAIM, "task:t-1", evidence=("e",), initial=1.0)
        self.assertEqual(t.strength_at(self.clock.now()), 1.0)
        self.clock.advance(601)  # TTL 10分
        self.assertEqual(t.strength_at(self.clock.now()), 0.0)

    def test_deprecation_does_not_decay_and_only_human_clears(self):
        t = self.tm.deposit_trace("a", TraceKind.DEPRECATION, "source:old", evidence=("e",), initial=0.4)
        self.clock.advance(1000 * DAY)
        self.assertEqual(t.strength_at(self.clock.now()), 0.4)
        with self.assertRaises(PermissionDenied):
            self.tm.clear_deprecation(t.trace_id, "agent-1")
        self.tm.clear_deprecation(t.trace_id, "human:designer")

    def test_trace_without_evidence_is_invalid(self):
        with self.assertRaises(SchemaViolation):
            self.tm.deposit_trace("a", TraceKind.SUCCESS, "s:1", evidence=())

    def test_environment_change_decays_related_traces(self):
        t = self.tm.deposit_trace("a", TraceKind.SUCCESS, "source:x-spec", evidence=("e",), initial=0.4)
        self.tm.decay_subjects("source:x")
        self.assertAlmostEqual(t.strength_at(self.clock.now()), 0.2)


if __name__ == "__main__":
    unittest.main()

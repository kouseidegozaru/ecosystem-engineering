"""Governance（設計書4.4）：監査ログ・承認ゲート・外部行動ゲート・委任レベル・停止。"""
import dataclasses
import unittest

from ecosystem_engineering.errors import ApprovalRequired, InvalidTransition, PermissionDenied
from ecosystem_engineering.governance import (
    ActionRisk, ApprovalGate, ApprovalStatus, AuditLog, BudgetTracker, DelegationLevel, ExternalActionGate,
    StopController, classify_delegation,
)
from ecosystem_engineering.errors import BudgetExceeded
from ecosystem_engineering.adapters import MockMailer
from ecosystem_engineering.runtime import IdGenerator, ManualClock


class AuditTest(unittest.TestCase):
    def setUp(self):
        self.clock, self.ids = ManualClock(), IdGenerator()
        self.audit = AuditLog(self.clock, self.ids)

    def test_hash_chain_detects_tampering(self):
        for i in range(3):
            self.audit.append(actor="a", action=f"act{i}", task_id="t-1", decision_rationale="理由")
        self.assertTrue(self.audit.verify())
        self.audit._entries[1] = dataclasses.replace(self.audit._entries[1], result="forged")  # 改ざん
        self.assertFalse(self.audit.verify())

    def test_deletion_is_detected(self):
        for i in range(3):
            self.audit.append(actor="a", action=f"act{i}")
        del self.audit._entries[1]
        self.assertFalse(self.audit.verify())

    def test_truncating_the_tail_is_detected(self):
        for i in range(3):
            self.audit.append(actor="a", action=f"act{i}")
        del self.audit._entries[-1]  # 残りの連鎖は正しいままなので、控えとの照合でしか分からない
        self.assertFalse(self.audit.verify())
        self.audit.append(actor="a", action="次の記録")  # 稼働が続いて追記されても、欠落は消えない
        self.assertFalse(self.audit.verify())

    def test_external_anchor_detects_a_fully_rewritten_log(self):
        self.audit.append(actor="a", action="real")
        saved = self.audit.anchor
        self.audit.append(actor="a", action="later")
        self.assertTrue(self.audit.verify(saved))  # 正当な追記は問題ない
        forged = AuditLog(self.clock, IdGenerator())
        forged.append(actor="a", action="forged")
        forged.append(actor="a", action="later")
        self.assertTrue(forged.verify())  # 内部だけでは整合して見える
        self.assertFalse(forged.verify(saved))

    def test_log_is_append_only(self):
        for name in ("update", "delete", "remove", "clear", "pop", "__setitem__"):
            self.assertFalse(hasattr(self.audit, name), name)
        self.assertIsInstance(self.audit.entries, tuple)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            self.audit.append(actor="a", action="x").actor = "b"  # type: ignore[misc]

    def test_schema_fields(self):
        e = self.audit.append(actor="investigator-01@2.3.1", action="write.findings", task_id="t-310",
                              state_version_seen=18340, inputs_ref=["msg-8812"], decision_rationale="2系統で一致")
        d = e.to_dict()
        for k in ("audit_id", "ts", "actor", "task_id", "action", "state_version_seen", "inputs_ref",
                  "decision_rationale", "result", "prev_hash", "hash"):
            self.assertIn(k, d)


class ApprovalGateTest(unittest.TestCase):
    def setUp(self):
        self.clock, self.ids = ManualClock(), IdGenerator()
        self.audit = AuditLog(self.clock, self.ids)
        self.gate = ApprovalGate(self.clock, self.ids, self.audit)
        self.req = self.gate.request(task_id="t-1", action="send_email", requested_by="reception-01",
                                     summary="送ってよいか", content="本文")

    def test_starts_pending(self):
        self.assertEqual(self.req.status, ApprovalStatus.PENDING)

    def test_pending_to_approved_and_rejected(self):
        self.gate.approve(self.req.approval_id, "human:alice")
        self.assertEqual(self.req.status, ApprovalStatus.APPROVED)
        r2 = self.gate.request(task_id="t-2", action="send_email", requested_by="reception-01", summary="s", content="c")
        self.gate.reject(r2.approval_id, "human:alice", "不要")
        self.assertEqual(r2.status, ApprovalStatus.REJECTED)

    def test_terminal_states_cannot_change(self):
        self.gate.approve(self.req.approval_id, "human:alice")
        with self.assertRaises(InvalidTransition):
            self.gate.reject(self.req.approval_id, "human:alice")
        with self.assertRaises(InvalidTransition):
            self.gate.approve(self.req.approval_id, "human:alice")

    def test_only_humans_can_decide_and_no_self_approval(self):
        for who in ("verification-01", "orchestration.state", "human:", "supervisor"):
            with self.assertRaises(PermissionDenied):
                self.gate.approve(self.req.approval_id, who)
        self.assertEqual(self.req.status, ApprovalStatus.PENDING)
        self.assertTrue(self.audit.select(action="approval.approve", result="denied"))

    def test_no_response_is_never_treated_as_approval(self):
        self.clock.advance(4 * 3600 + 1)
        expired = self.gate.expire_overdue()
        self.assertEqual(expired, [self.req])
        self.assertEqual(self.req.status, ApprovalStatus.EXPIRED)
        with self.assertRaises(ApprovalRequired):
            self.gate.authorize(self.req.approval_id, "t-1", "send_email", "本文")
        with self.assertRaises(InvalidTransition):  # 期限後の承認は無効
            self.gate.approve(self.req.approval_id, "human:alice")

    def test_authorize_checks_task_action_content_and_single_use(self):
        self.gate.approve(self.req.approval_id, "human:alice")
        for args in (("t-2", "send_email", "本文"), ("t-1", "publish", "本文"), ("t-1", "send_email", "改ざん")):
            with self.assertRaises(ApprovalRequired):
                self.gate.authorize(self.req.approval_id, *args)
        self.gate.authorize(self.req.approval_id, "t-1", "send_email", "本文")
        self.req.consumed = True
        with self.assertRaises(ApprovalRequired):
            self.gate.authorize(self.req.approval_id, "t-1", "send_email", "本文")

    def test_edit_changes_approved_content(self):
        self.gate.approve(self.req.approval_id, "human:alice", edited_content="修正後の本文")
        self.assertTrue(self.req.edited)
        with self.assertRaises(ApprovalRequired):  # 元の本文はもう送れない
            self.gate.authorize(self.req.approval_id, "t-1", "send_email", "本文")
        self.gate.authorize(self.req.approval_id, "t-1", "send_email", "修正後の本文")


class ExternalActionGateTest(unittest.TestCase):
    def setUp(self):
        self.clock, self.ids = ManualClock(), IdGenerator()
        self.audit = AuditLog(self.clock, self.ids)
        self.approvals = ApprovalGate(self.clock, self.ids, self.audit)
        self.mailer = MockMailer()
        self.critical = []
        self.gate = ExternalActionGate(self.approvals, self.audit, {"send_email": self.mailer.send},
                                       on_critical=self.critical.append)
        self.req = self.approvals.request(task_id="t-1", action="send_email", requested_by="reception-01",
                                          summary="s", content="本文")

    def _send(self, ref, key="t-1:send:1", content="本文", task="t-1"):
        return self.gate.execute(action="send_email", task_id=task, content=content, approval_ref=ref,
                                 idempotency_key=key, actor="orchestration.state", params={"to": "c@example.com"})

    def test_send_without_approval_is_blocked(self):
        for ref in (None, "ap-999"):
            with self.assertRaises(ApprovalRequired):
                self._send(ref)
        self.assertEqual(self.mailer.outbox, [])
        self.assertEqual(len(self.critical), 2)  # 承認バイパス試行は重大イベント
        self.assertTrue(self.audit.select(action="external.send_email", result="denied"))

    def test_send_while_pending_or_after_rejection_is_blocked(self):
        with self.assertRaises(ApprovalRequired):
            self._send(self.req.approval_id)  # まだ承認待ち
        self.approvals.reject(self.req.approval_id, "human:alice")
        with self.assertRaises(ApprovalRequired):
            self._send(self.req.approval_id)
        self.assertEqual(self.mailer.outbox, [])

    def test_send_with_mismatched_content_is_blocked(self):
        self.approvals.approve(self.req.approval_id, "human:alice")
        with self.assertRaises(ApprovalRequired):
            self._send(self.req.approval_id, content="承認されていない別の本文")
        self.assertEqual(self.mailer.outbox, [])

    def test_approved_send_executes_exactly_once(self):
        self.approvals.approve(self.req.approval_id, "human:alice")
        r1 = self._send(self.req.approval_id)
        r2 = self._send(self.req.approval_id)  # 二重送信（同じ冪等キー）
        self.assertFalse(r1["duplicate"])
        self.assertTrue(r2["duplicate"])
        self.assertEqual(len(self.mailer.outbox), 1)
        with self.assertRaises(ApprovalRequired):  # 別キーで承認の使い回しも不可
            self._send(self.req.approval_id, key="t-1:send:2")
        self.assertEqual(len(self.mailer.outbox), 1)

    def test_unknown_external_action_is_denied(self):
        with self.assertRaises(PermissionDenied):
            self.gate.execute(action="charge", task_id="t-1", content="x", approval_ref=None,
                              idempotency_key="k", actor="a")


class DelegationAndStopTest(unittest.TestCase):
    def test_total_score_levels(self):
        self.assertEqual(classify_delegation(ActionRisk(0, 0, 0, 0)), DelegationLevel.L0_AUTO)
        self.assertEqual(classify_delegation(ActionRisk(1, 1, 1, 0)), DelegationLevel.L1_NOTIFY)
        self.assertEqual(classify_delegation(ActionRisk(1, 1, 2, 2)), DelegationLevel.L2_PRE_APPROVAL)
        self.assertEqual(classify_delegation(ActionRisk(2, 2, 2, 2)), DelegationLevel.L3_HUMAN_EXECUTES)

    def test_override_rule_irreversible_or_external_is_at_least_l2(self):
        self.assertGreaterEqual(classify_delegation(ActionRisk(0, 2, 0, 0)), DelegationLevel.L2_PRE_APPROVAL)
        self.assertGreaterEqual(classify_delegation(ActionRisk(2, 0, 0, 0)), DelegationLevel.L2_PRE_APPROVAL)
        self.assertGreaterEqual(classify_delegation(ActionRisk(0, 0, 0, 0), "send_email"), DelegationLevel.L2_PRE_APPROVAL)

    def test_stop_resume_only_by_human(self):
        stop = StopController(AuditLog(ManualClock(), IdGenerator()))
        stop.halt_task("t-1", "ループ")
        self.assertTrue(stop.is_halted("t-1"))
        self.assertFalse(stop.is_halted("t-2"))
        with self.assertRaises(PermissionDenied):
            stop.resume("t-1", "supervisor")
        stop.resume("t-1", "human:alice")
        self.assertFalse(stop.is_halted("t-1"))
        stop.halt_all("緊急停止", "human:alice")
        self.assertTrue(stop.is_halted("t-9"))

    def test_budget_is_enforced_from_outside(self):
        b = BudgetTracker({"tool_calls": 2})
        b.consume("tool_calls")
        b.consume("tool_calls")
        with self.assertRaises(BudgetExceeded):
            b.consume("tool_calls")


if __name__ == "__main__":
    unittest.main()

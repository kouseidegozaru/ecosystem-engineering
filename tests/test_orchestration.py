"""Orchestration（設計書4.2・8・11）：Router・Scheduler・Supervisor・サーキットブレーカー。"""
import inspect
import unittest

from ecosystem_engineering.errors import CircuitOpen, QueueFull, RoutingError, TaskHalted
from ecosystem_engineering.messages import Envelope, Priority
from ecosystem_engineering.orchestration import CircuitBreaker, Router, Scheduler, Supervisor
from ecosystem_engineering.runtime import ManualClock
from helpers import Harness


class RouterTest(unittest.TestCase):
    def setUp(self):
        self.h = Harness()
        self.avail = {"w-1": True, "w-2": True}
        self.r = Router(lambda a: self.avail.get(a, True))
        self.r.register("w-1", "worker")
        self.r.register("w-2", "worker")
        self.r.add_rule("do_work", "worker")

    def test_route_by_recipient_role_and_intent_rule(self):
        self.assertEqual(self.r.route(self.h.command(to="w-2", key="1")), "w-2")
        self.assertIn(self.r.route(self.h.command(to="worker", key="2")), ("w-1", "w-2"))
        self.assertIn(self.r.route(self.h.event(intent="do_work")), ("w-1", "w-2"))

    def test_load_is_balanced(self):
        picked = [self.r.route(self.h.command(to="worker", key=str(i))) for i in range(6)]
        self.assertEqual(picked.count("w-1"), 3)

    def test_unavailable_agent_is_skipped(self):
        self.avail["w-1"] = False
        for i in range(3):
            self.assertEqual(self.r.route(self.h.command(to="worker", key=str(i))), "w-2")
        with self.assertRaises(RoutingError):
            self.r.route(self.h.command(to="w-1", key="x"))
        self.avail["w-2"] = False
        with self.assertRaises(RoutingError):
            self.r.route(self.h.command(to="worker", key="y"))

    def test_unknown_destination_or_missing_rule(self):
        with self.assertRaises(RoutingError):
            self.r.route(self.h.command(to="nobody", key="z"))
        with self.assertRaises(RoutingError):
            self.r.route(self.h.command(to=None, key="z", intent="no_rule"))
        self.assertIsNone(self.r.route(self.h.event(intent="no_rule")))  # 購読者のいないEventは観測のみ


class SchedulerTest(unittest.TestCase):
    def setUp(self):
        self.h = Harness()
        self.s = Scheduler(self.h.clock, max_queue=3)

    def test_priority_then_deadline_then_fifo(self):
        self.s.enqueue(self.h.command(to="b", key="1", deadline_in=100, priority=Priority.NORMAL))
        self.s.enqueue(self.h.command(to="b", key="2", deadline_in=50, priority=Priority.NORMAL))
        self.s.enqueue(self.h.command(to="b", key="3", deadline_in=500, priority=Priority.URGENT))
        order = [self.s.pop_ready().msg.idempotency_key for _ in range(3)]
        self.assertEqual(order, ["3", "2", "1"])

    def test_not_before_is_respected(self):
        self.s.enqueue(self.h.command(to="b", key="1"), not_before=self.h.clock.now() + 10)
        self.assertIsNone(self.s.pop_ready())
        self.h.clock.advance(10)
        self.assertIsNotNone(self.s.pop_ready())

    def test_low_priority_is_aged_up_after_5_minutes(self):
        item = self.s.enqueue(self.h.command(to="b", key="low", priority=Priority.LOW))
        self.assertEqual(self.s.effective_priority(item, self.h.clock.now()), Priority.LOW)
        self.h.clock.advance(301)  # 待ち5分超：1段上げる（飢餓の防止）
        self.assertEqual(self.s.effective_priority(item, self.h.clock.now()), Priority.NORMAL)
        urgent = self.s.enqueue(self.h.command(to="b", key="urgent", priority=Priority.NORMAL, deadline_in=9999))
        # 同順位になったので、締切が早い（元から待っていた）lowが先に出る
        self.assertEqual(self.s.pop_ready().msg.idempotency_key, "low")
        self.assertIs(self.s.pop_ready(), urgent)

    def test_queue_limit(self):
        for i in range(3):
            self.s.enqueue(self.h.command(to="b", key=str(i)))
        with self.assertRaises(QueueFull):
            self.s.enqueue(self.h.command(to="b", key="over"))


class CircuitBreakerTest(unittest.TestCase):
    def setUp(self):
        self.clock = ManualClock()
        self.cb = CircuitBreaker(self.clock)

    def test_opens_when_failure_ratio_exceeds_30_percent(self):
        for _ in range(7):
            self.cb.record_outcome(True)
        for _ in range(2):
            self.cb.record_outcome(False)
        self.assertEqual(self.cb.state, "closed")  # 2/9 = 22%
        self.cb.record_outcome(False)  # 3/10 = 30%（超ではない）
        self.assertEqual(self.cb.state, "closed")
        self.cb.record_outcome(False)  # 4/11 = 36%
        self.assertEqual(self.cb.state, "open")
        self.assertFalse(self.cb.allow())

    def test_half_open_after_cooldown_and_closes_on_success(self):
        for _ in range(5):
            self.cb.record_outcome(False)
        self.assertFalse(self.cb.allow())
        self.clock.advance(301)
        self.assertTrue(self.cb.allow())  # 半開：1件だけ通す
        self.assertFalse(self.cb.allow())
        self.cb.record_outcome(True)
        self.assertEqual(self.cb.state, "closed")

    def test_half_open_failure_reopens(self):
        for _ in range(5):
            self.cb.record_outcome(False)
        self.clock.advance(301)
        self.cb.allow()
        self.cb.record_outcome(False)
        self.assertEqual(self.cb.state, "open")

    def test_critical_event_opens_immediately_and_needs_human_to_close(self):
        self.cb.trip_critical("承認バイパス試行")
        self.assertEqual(self.cb.state, "open")
        self.clock.advance(10_000)
        self.assertFalse(self.cb.allow())  # 時間では再開しない
        with self.assertRaises(PermissionError):
            self.cb.close_by_human("supervisor")
        self.cb.close_by_human("human:alice")
        self.assertTrue(self.cb.allow())

    def test_supervisor_blocks_only_new_intake(self):
        h = Harness()
        h.breaker.trip_critical("test")
        entry = h.event(intent="inquiry_received").envelope()
        with self.assertRaises(CircuitOpen):
            h.supervisor.admit(entry)
        h.supervisor.admit(h.command(to="b", key="k", intent="verify").envelope())  # 既存タスクは安全に完了させる
        with self.assertRaises(CircuitOpen):
            h.supervisor.admit_new_task()


class SupervisorBoundaryTest(unittest.TestCase):
    """監督者は内容の正解判断をしない。それをコード構造で確認する（8.1）。"""

    def test_supervisor_only_sees_envelopes_without_content(self):
        fields = {f for f in Envelope.__dataclass_fields__}
        self.assertTrue({"payload", "rationale", "evidence"}.isdisjoint(fields))
        for name in ("admit", "observe"):
            params = list(inspect.signature(getattr(Supervisor, name)).parameters)
            self.assertEqual(params, ["self", "env"])

    def test_supervisor_holds_no_reference_to_content_or_approvals(self):
        h = Harness()
        held = {type(v).__name__ for v in vars(h.supervisor).values()}
        for forbidden in ("SharedState", "MemoryStore", "ApprovalGate", "ExternalActionGate", "Agent", "PermissionChecker"):
            self.assertNotIn(forbidden, held)

    def test_supervisor_has_no_judging_or_approving_methods(self):
        public = {n for n in dir(Supervisor) if not n.startswith("_")}
        for forbidden in ("approve", "verify", "judge", "decide_fact", "write", "draft", "investigate", "grant"):
            self.assertNotIn(forbidden, public)

    def test_escalation_format_and_default_is_reject(self):
        h = Harness()
        esc = h.supervisor.escalate("t-1", "L3", "送信してよいか", decision_needed=("approve_send", "edit", "reject"),
                                    options=({"id": "reject", "effect": "送信しない"},), evidence=("f-1",))
        self.assertEqual(esc.default_on_timeout, "reject")
        self.assertTrue(esc.what_unknown)
        h.clock.advance(601)
        raised = h.supervisor.tick()  # 制限時間超過で上位へ。ただし承認扱いにはしない
        self.assertEqual(raised, [esc])
        self.assertEqual((esc.level, esc.default_on_timeout, esc.resolved), ("L4", "reject", False))

    def test_halt_blocks_admission(self):
        h = Harness()
        h.supervisor.halt("t-1", "停止")
        with self.assertRaises(TaskHalted):
            h.supervisor.admit(h.command(to="b", key="k").envelope())


if __name__ == "__main__":
    unittest.main()

"""通信（設計書5）：冪等性・タイムアウト・再試行・デッドレター・ループ検知。"""
import unittest

from ecosystem_engineering.errors import ContractViolation, SchemaViolation, TransientError
from ecosystem_engineering.messages import Command, Event, Query
from helpers import Harness


class MessageTypesTest(unittest.TestCase):
    def test_command_requires_idempotency_key_and_deadline(self):
        h = Harness()
        with self.assertRaises(SchemaViolation):
            Command(message_id="m", task_id="t", sender="a@1", intent="x", rationale="r", evidence=("e",),
                    idempotency_key="", deadline=1.0)
        with self.assertRaises(SchemaViolation):  # 無期限は禁止
            Command(message_id="m", task_id="t", sender="a@1", intent="x", rationale="r", evidence=("e",),
                    idempotency_key="k", deadline=None)
        with self.assertRaises(SchemaViolation):  # 再試行は最大3回
            h.command(to="b", key="k", max_retries=4)

    def test_common_fields_are_required(self):
        with self.assertRaises(SchemaViolation):
            Event(message_id="m", task_id="", sender="a@1", intent="x", rationale="r", evidence=("e",))
        with self.assertRaises(SchemaViolation):  # 根拠なき依頼
            Event(message_id="m", task_id="t", sender="a@1", intent="x", rationale="r", evidence=())

    def test_three_kinds_are_distinct_types(self):
        self.assertEqual({Command.kind, Event.kind, Query.kind}, {"command", "event", "query"})

    def test_envelope_hides_payload(self):
        h = Harness()
        env = h.command(to="b", key="k", payload={"secret": 1}).envelope()
        self.assertFalse(hasattr(env, "payload"))
        self.assertFalse(hasattr(env, "evidence"))


class IdempotencyTest(unittest.TestCase):
    def test_same_key_is_processed_once(self):
        h = Harness()
        calls = []
        h.add("b", lambda m: calls.append(m.message_id) or [])
        h.bus.publish(h.command(to="b", key="t-1:send:abc"))
        h.bus.publish(h.command(to="b", key="t-1:send:abc"))  # 再送（別message_id・同じ冪等キー）
        h.bus.run_until_idle()
        self.assertEqual(len(calls), 1)
        self.assertEqual(h.bus.stats.duplicates_suppressed, 1)

    def test_different_key_is_processed_again(self):
        h = Harness()
        calls = []
        h.add("b", lambda m: calls.append(1) or [])
        h.bus.publish(h.command(to="b", key="k1"))
        h.bus.publish(h.command(to="b", key="k2"))
        h.bus.run_until_idle()
        self.assertEqual(len(calls), 2)

    def test_key_expires_after_retention(self):
        h = Harness()
        calls = []
        h.add("b", lambda m: calls.append(1) or [])
        h.bus.publish(h.command(to="b", key="k"))
        h.bus.run_until_idle()
        h.clock.advance(25 * 3600)  # 保持期間（24時間）経過
        h.bus.publish(h.command(to="b", key="k"))
        h.bus.run_until_idle()
        self.assertEqual(len(calls), 2)


class TimeoutAndRetryTest(unittest.TestCase):
    def test_slow_handler_times_out_and_is_dead_lettered_after_3_retries(self):
        h = Harness()
        calls, produced = [], []

        def slow(m):
            calls.append(1)
            h.clock.advance(50)  # タイムアウト(10秒)超過
            return [h.event(intent="late_result")]

        h.add("b", slow, timeout=10)
        h.add("sink", lambda m: produced.append(m) or [], role="sink")
        h.router.add_rule("late_result", "sink")
        h.bus.publish(h.command(to="b", key="k"))
        h.bus.run_until_idle()
        self.assertEqual(len(calls), 4)  # 初回＋再試行3回
        self.assertEqual(h.bus.stats.timeouts, 4)
        self.assertEqual(len(h.bus.dead_letters), 1)
        self.assertEqual(h.bus.dead_letters[0].reason, "retries_exhausted")
        self.assertEqual(len(h.bus.dead_letters[0].history), 4)
        self.assertEqual(produced, [])  # タイムアウトした結果は破棄（切り離し）

    def test_transient_error_recovers_within_retries(self):
        h = Harness()
        state = {"n": 0}

        def flaky(m):
            state["n"] += 1
            if state["n"] <= 2:
                raise TransientError("一時障害")
            return []

        h.add("b", flaky)
        h.bus.publish(h.command(to="b", key="k"))
        t0 = h.clock.now()
        h.bus.run_until_idle()
        self.assertEqual(state["n"], 3)
        self.assertEqual(h.bus.stats.retries_by_task["t-1"], 2)
        self.assertEqual(h.bus.dead_letters, [])
        self.assertGreaterEqual(h.clock.now() - t0, 2 * 0.75 + 4 * 0.75)  # バックオフ 2秒→4秒（ジッタ±25%）

    def test_logical_error_is_not_retried(self):
        h = Harness()
        calls = []

        def refuse(m):
            calls.append(1)
            raise ContractViolation("契約外")

        rejections = []
        h.add("a-1", lambda m: rejections.append(m.intent) or [])
        h.add("b", refuse)
        h.bus.publish(h.command(to="b", key="k", sender="a-1"))
        h.bus.run_until_idle()
        self.assertEqual(len(calls), 1)  # 論理的エラーの再試行は0回
        self.assertEqual(rejections, ["reject_command"])  # 送信者に拒否応答が返る
        self.assertEqual(h.bus.dead_letters, [])

    def test_expired_deadline_is_not_executed(self):
        h = Harness()
        calls = []
        h.add("b", lambda m: calls.append(1) or [])
        cmd = h.command(to="b", key="k", deadline_in=5)
        h.bus.publish(cmd)
        h.clock.advance(60)
        h.bus.run_until_idle()
        self.assertEqual(calls, [])
        self.assertTrue(h.audit.select(action="command.rejected"))

    def test_task_retry_budget(self):
        h = Harness()
        h.add("b", lambda m: (_ for _ in ()).throw(TransientError("x")))
        for i in range(4):
            h.bus.publish(h.command(to="b", key=f"k{i}"))
        h.bus.run_until_idle()
        self.assertLessEqual(h.bus.stats.retries_by_task["t-1"], 10)  # タスクあたり総再試行10回
        self.assertEqual(len(h.bus.dead_letters), 4)

    def test_queue_full_goes_to_dead_letter(self):
        h = Harness(max_queue=2)
        h.add("b", lambda m: [])
        for i in range(3):
            h.bus.publish(h.command(to="b", key=f"k{i}"))
        self.assertEqual(len(h.bus.dead_letters), 1)
        self.assertTrue(h.bus.dead_letters[0].reason.startswith("queue_full"))


class LoopDetectionTest(unittest.TestCase):
    def _ring(self, h, names):
        n = len(names)
        for i, name in enumerate(names):
            nxt = names[(i + 1) % n]

            def fwd(m, me=name, nxt=nxt):
                return [h.command(to=nxt, key=f"{m.message_id}:fwd", sender=me, hop=m.hop_count + 1)]

            h.add(name, fwd)

    def test_infinite_ring_is_cut_by_hop_limit(self):
        h = Harness()
        self._ring(h, ["a", "b", "c"])
        h.bus.publish(h.command(to="a", key="start", sender="a"))
        steps = h.bus.run_until_idle(max_steps=200)
        self.assertLess(steps, 20)  # 暴走せず止まる
        self.assertEqual(len(h.bus.dead_letters), 1)
        self.assertIn("hop", h.bus.dead_letters[0].reason)
        self.assertTrue(h.bus.dead_letters[0].reason.startswith("loop_detected"))
        self.assertTrue(h.supervisor.is_halted("t-1"))  # 停止
        self.assertTrue(h.supervisor.escalations)  # 人間へ上げる
        self.assertEqual(h.supervisor.loop_detector.detections, 1)

    def test_ping_pong_is_cut_by_round_trip_limit(self):
        h = Harness()
        self._ring(h, ["a", "b"])
        h.bus.publish(h.command(to="b", key="start", sender="a"))
        h.bus.run_until_idle(max_steps=200)
        self.assertEqual(len(h.bus.dead_letters), 1)
        self.assertIn("往復", h.bus.dead_letters[0].reason)

    def test_repeated_state_is_detected(self):
        from ecosystem_engineering.errors import LoopDetected
        h = Harness()
        det = h.supervisor.loop_detector
        det.observe_state("t-1", ("investigating", 1))
        det.observe_state("t-1", ("verifying", 1))
        det.observe_state("t-1", ("investigating", 1))
        det.observe_state("t-1", ("investigating", 1))
        with self.assertRaises(LoopDetected):
            det.observe_state("t-1", ("investigating", 1))  # 同一状態が3回連続

    def test_halted_task_messages_are_dropped(self):
        h = Harness()
        calls = []
        h.add("b", lambda m: calls.append(1) or [])
        h.supervisor.halt("t-1", "テスト停止")
        h.bus.publish(h.command(to="b", key="k"))
        h.bus.run_until_idle()
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()

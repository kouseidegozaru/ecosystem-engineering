"""Orchestration層：Router・Scheduler・Supervisor・ループ検知・サーキットブレーカー・タスク状態。

対応章：設計書 4.2（State・Router・Scheduler）、8（監督と競合解決・エスカレーション）、
11.1（局所化・サーキットブレーカー）、11.2（ループ検知）。

**Supervisorは正解を出さない。** 振り分け・停止・エスカレーションだけを担う（8.1）。
これをコード構造で示すため、Supervisor は ``Envelope``（payload・根拠を含まない封筒）しか
受け取らず、共有状態・記憶・成果物への参照を一切持たない。
"""
from __future__ import annotations

import hashlib
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Sequence

from .environment import SharedState
from .errors import CircuitOpen, LoopDetected, QueueFull, RoutingError, TaskHalted
from .governance import AuditLog, StopController
from .messages import Envelope, Message, Priority
from .runtime import Clock, IdGenerator, iso

# --------------------------------------------------------------------------
# Router（振り分け）
# --------------------------------------------------------------------------
class Router:
    """recipient（agent_id／role）または intent の規則（rules.routing）で宛先を決める。"""

    def __init__(self, is_available: Callable[[str], bool] = lambda agent_id: True) -> None:
        self._is_available = is_available
        self._roles: dict[str, list[str]] = defaultdict(list)
        self._agents: dict[str, str] = {}
        self._rules: dict[str, str] = {}
        self.route_counts: dict[str, int] = defaultdict(int)

    def register(self, agent_id: str, role: str) -> None:
        self._agents[agent_id] = role
        self._roles[role].append(agent_id)

    def add_rule(self, intent: str, role: str) -> None:
        self._rules[intent] = role

    def _pick(self, role: str) -> str:
        cands = [a for a in self._roles.get(role, []) if self._is_available(a)]
        if not cands:
            raise RoutingError(f"role {role} に稼働中のエージェントがいない")
        return min(cands, key=lambda a: (self.route_counts[a], a))  # 偏りを避ける（負荷の少ない順）

    def route(self, msg: Message) -> str | None:
        """宛先agent_idを返す。購読者のいないEventは None（観測のみ）。"""
        target: str | None = None
        if msg.recipient is not None:
            if msg.recipient in self._agents:
                if not self._is_available(msg.recipient):
                    raise RoutingError(f"{msg.recipient} は停止中")
                target = msg.recipient
            elif msg.recipient in self._roles:
                target = self._pick(msg.recipient)
            else:
                raise RoutingError(f"宛先 {msg.recipient} が未登録")
        elif msg.intent in self._rules:
            target = self._pick(self._rules[msg.intent])
        elif msg.kind == "event":
            return None
        else:
            raise RoutingError(f"intent {msg.intent} の振り分け規則がない")
        self.route_counts[target] += 1
        return target


# --------------------------------------------------------------------------
# Scheduler（期限・優先度）
# --------------------------------------------------------------------------
@dataclass
class QueueItem:
    msg: Message
    not_before: float
    enqueued_at: float
    attempt: int = 0
    history: list[str] = field(default_factory=list)
    seq: int = 0


class Scheduler:
    """優先度→期限→到着順。待ち5分超の低優先度は1段上げる（エイジング）。キュー上限20。"""

    AGING_SEC = 300.0

    def __init__(self, clock: Clock, max_queue: int = 20) -> None:
        self._clock = clock
        self._max = max_queue
        self._items: list[QueueItem] = []
        self._seq = 0

    def __len__(self) -> int:
        return len(self._items)

    def enqueue(self, msg: Message, *, not_before: float | None = None, attempt: int = 0,
                history: list[str] | None = None, enqueued_at: float | None = None) -> QueueItem:
        if len(self._items) >= self._max:
            raise QueueFull(f"キュー待ち上限 {self._max}")
        now = self._clock.now()
        self._seq += 1
        item = QueueItem(msg, now if not_before is None else not_before,
                         now if enqueued_at is None else enqueued_at, attempt, history or [], self._seq)
        self._items.append(item)
        return item

    def effective_priority(self, item: QueueItem, now: float) -> int:
        p = int(item.msg.priority)
        if item.msg.priority is Priority.LOW and now - item.enqueued_at > self.AGING_SEC:
            p += 1
        return p

    def pop_ready(self) -> QueueItem | None:
        now = self._clock.now()
        ready = [i for i in self._items if i.not_before <= now]
        if not ready:
            return None
        best = min(ready, key=lambda i: (
            -self.effective_priority(i, now),
            getattr(i.msg, "deadline", None) if getattr(i.msg, "deadline", None) is not None else float("inf"),
            i.seq,
        ))
        self._items.remove(best)
        return best

    def next_ready_time(self) -> float | None:
        return min((i.not_before for i in self._items), default=None)


# --------------------------------------------------------------------------
# ループ検知（11.2）— 上限は必ず外側から強制する
# --------------------------------------------------------------------------
class LoopDetector:
    def __init__(self, max_hops: int = 8, max_round_trips: int = 4, state_repeat: int = 3) -> None:
        self.max_hops = max_hops
        self.max_round_trips = max_round_trips
        self.state_repeat = state_repeat
        self._pair_counts: dict[tuple[str, frozenset[str]], int] = defaultdict(int)
        self._states: dict[str, list[str]] = defaultdict(list)
        self.detections = 0

    def check_message(self, env: Envelope) -> None:
        if env.hop_count > self.max_hops:
            self.detections += 1
            raise LoopDetected(f"hop数 {env.hop_count} が上限 {self.max_hops} を超過")
        if env.recipient and env.recipient != env.sender_id:
            key = (env.task_id, frozenset({env.sender_id, env.recipient}))
            self._pair_counts[key] += 1
            if self._pair_counts[key] > 2 * self.max_round_trips:  # 1往復=2通
                self.detections += 1
                raise LoopDetected(
                    f"{env.sender_id}⇄{env.recipient} の往復が上限 {self.max_round_trips} を超過"
                )

    def observe_state(self, task_id: str, state: Any) -> None:
        """状態のハッシュが直近N回の観測で再出現したら検知。"""
        h = hashlib.sha256(repr(state).encode()).hexdigest()
        seen = self._states[task_id]
        seen.append(h)
        if seen[-self.state_repeat:].count(h) >= self.state_repeat and len(seen) >= self.state_repeat:
            self.detections += 1
            raise LoopDetected(f"同一状態が {self.state_repeat} 回連続で再出現")


# --------------------------------------------------------------------------
# サーキットブレーカー（11.1）
# --------------------------------------------------------------------------
class CircuitBreaker:
    """closed → open → half_open → closed。直近20タスク中の失敗30%超、または重大イベント1件で開く。

    重大イベントによる open は人間が閉じるまで再開しない。
    """

    def __init__(self, clock: Clock, *, window: int = 20, failure_ratio: float = 0.3,
                 min_samples: int = 5, cooldown_sec: float = 300.0) -> None:
        self._clock = clock
        self._window = window
        self._ratio = failure_ratio
        self._min = min_samples
        self._cooldown = cooldown_sec
        self._results: list[bool] = []
        self.state = "closed"
        self.opened_at: float | None = None
        self.critical = False
        self.reason = ""
        self._probe_inflight = False

    def record_outcome(self, success: bool) -> None:
        if self.state == "half_open":
            self._probe_inflight = False
            if success:
                self.state, self.reason = "closed", ""
                self._results.clear()
            else:
                self._open("半開の試行が失敗")
            return
        self._results = (self._results + [success])[-self._window:]
        fails = self._results.count(False)
        if len(self._results) >= self._min and fails / len(self._results) > self._ratio:
            self._open(f"失敗率 {fails}/{len(self._results)}")

    def trip_critical(self, reason: str) -> None:
        self.critical = True
        self._open(f"重大イベント: {reason}")

    def _open(self, reason: str) -> None:
        self.state, self.opened_at, self.reason = "open", self._clock.now(), reason
        self._probe_inflight = False

    def would_allow(self) -> bool:
        """状態を変えずに、いま新規受付を通せるかを返す。"""
        if self.state == "closed":
            return True
        if self.state == "open":
            return (not self.critical and self.opened_at is not None
                    and self._clock.now() - self.opened_at >= self._cooldown)
        return not self._probe_inflight

    def close_by_human(self, by: str) -> None:
        if not by.startswith("human:"):
            raise PermissionError("ブレーカーを閉じられるのは人間のみ")
        self.state, self.critical, self.reason = "closed", False, ""
        self._results.clear()

    def allow(self) -> bool:
        """新規受付を通してよいか。open の5分後は半開（1件だけ通す）。"""
        if self.state == "closed":
            return True
        if self.state == "open":
            if not self.critical and self.opened_at is not None and \
                    self._clock.now() - self.opened_at >= self._cooldown:
                self.state = "half_open"
            else:
                return False
        if self.state == "half_open" and not self._probe_inflight:
            self._probe_inflight = True
            return True
        return False


# --------------------------------------------------------------------------
# Supervisor（振り分け・停止・エスカレーションのみ）
# --------------------------------------------------------------------------
@dataclass
class Escalation:
    """人間に30秒で状況を把握させるための起票フォーマット（8.3）。"""

    id: str
    level: str
    task_id: str
    summary: str
    decision_needed: tuple[str, ...]
    options: tuple[dict[str, str], ...]
    recommendation: dict[str, Any] | None
    evidence: tuple[str, ...]
    risks: tuple[str, ...]
    what_unknown: tuple[str, ...]
    created_at: float
    default_on_timeout: str = "reject"  # 返事がなければ不承認。承認されたとはみなさない
    resolved: bool = False


ESCALATION_LIMIT_SEC = {"L0": 30.0, "L1": 120.0, "L2": 180.0, "L3": 600.0, "L4": 86_400.0}
_NEXT_LEVEL = {"L0": "L1", "L1": "L2", "L2": "L3", "L3": "L4"}


class Supervisor:
    """やること：振り分けの確認・停止・エスカレーション起票・統計。

    やらないこと（構造上できない）：成果物の作成、検証結果の変更、事実の裁定、承認の代行、
    所有領域の書換え、自分のContract／権限の変更。これらに必要な参照（共有状態・記憶・
    承認ゲート）をコンストラクタで受け取らないため、呼びたくても呼べない。
    """

    ENTRY_INTENTS = frozenset({"inquiry_received"})  # 新規受付（ブレーカーで止める対象）
    ESCALATE_INTENTS = frozenset({"task_needs_human"})

    def __init__(self, *, clock: Clock, ids: IdGenerator, audit: AuditLog, stop: StopController,
                 loop_detector: LoopDetector, breaker: CircuitBreaker) -> None:
        self._clock = clock
        self._ids = ids
        self._audit = audit
        self._stop = stop
        self.loop_detector = loop_detector
        self.breaker = breaker
        self.escalations: list[Escalation] = []
        self.stats: dict[str, int] = defaultdict(int)

    # --- 受付の可否（封筒だけを見る） -------------------------------------------------
    def admit(self, env: Envelope) -> None:
        if self._stop.is_halted(env.task_id):
            raise TaskHalted(self._stop.reason(env.task_id) or "halted")
        self.loop_detector.check_message(env)
        if env.intent in self.ENTRY_INTENTS and not self.breaker.allow():
            raise CircuitOpen(self.breaker.reason or "breaker open")
        self.stats["admitted"] += 1

    def admit_new_task(self) -> None:
        """新規タスク受付の入口でブレーカーを確認する。"""
        if not self.breaker.would_allow():
            self.stats["refused"] += 1
            raise CircuitOpen(self.breaker.reason or "breaker open")

    def is_halted(self, task_id: str) -> bool:
        return self._stop.is_halted(task_id)

    # --- 停止 -------------------------------------------------------------------
    def halt(self, task_id: str, reason: str) -> None:
        self._stop.halt_task(task_id, reason, by="supervisor")

    def report_critical(self, reason: str) -> None:
        self.breaker.trip_critical(reason)
        self._audit.append(actor="supervisor", action="breaker.open", result="critical", decision_rationale=reason)

    def record_task_outcome(self, success: bool) -> None:
        self.breaker.record_outcome(success)

    # --- エスカレーション -------------------------------------------------------------
    def escalate(self, task_id: str, level: str, summary: str, *, decision_needed: Sequence[str],
                 options: Sequence[dict[str, str]], recommendation: dict[str, Any] | None = None,
                 evidence: Iterable[str] = (), risks: Iterable[str] = (),
                 what_unknown: Iterable[str] = ("内容の正否は監督者が判断していない",)) -> Escalation:
        esc = Escalation(
            id=self._ids.next("esc"), level=level, task_id=task_id, summary=summary,
            decision_needed=tuple(decision_needed), options=tuple(options), recommendation=recommendation,
            evidence=tuple(evidence), risks=tuple(risks), what_unknown=tuple(what_unknown),
            created_at=self._clock.now(),
        )
        self.escalations.append(esc)
        self._audit.append(actor="supervisor", action="escalate", task_id=task_id,
                           decision_rationale=f"{level}: {summary}", inputs_ref=[esc.id])
        return esc

    def observe(self, env: Envelope) -> None:
        """封筒のintentだけを見て起票する（内容は見ない）。"""
        if env.intent in self.ESCALATE_INTENTS:
            self.escalate(
                env.task_id, "L3", f"{env.sender_id} が人間の判断を要請した（{env.intent}）",
                decision_needed=("reject", "edit", "retry"),
                options=({"id": "reject", "effect": "タスクを終了し回答しない"},
                         {"id": "edit", "effect": "人間が回答方針を決める"},
                         {"id": "retry", "effect": "条件を変えて再実行する"}),
                evidence=(env.message_id,),
            )

    def on_dead_letter(self, task_id: str, reason: str, *, message_id: str) -> None:
        """デッドレター発生時：ループなら停止、いずれも人間へ上げる。内容の判断はしない。"""
        self.stats["dead_letters"] += 1
        self.breaker.record_outcome(False)
        if reason.startswith("loop_detected"):
            self.halt(task_id, reason)
            level = "L2"
        else:
            level = "L3"
        self.escalate(task_id, level, f"メッセージが配送できずデッドレター化: {reason}",
                      decision_needed=("retry", "close"),
                      options=({"id": "retry", "effect": "原因を確認して再投入する"},
                               {"id": "close", "effect": "タスクを終了する"}),
                      evidence=(message_id,))

    def on_unanswered_reject(self, task_id: str, intent: str, code: str, *, message_id: str) -> None:
        """拒否を返す相手がいないとき：人間へ上げる。拒否が正しいかは判断しない。"""
        self.escalate(task_id, "L3", f"{intent} が拒否され、対処する送信者がいない: {code}",
                      decision_needed=("retry", "close"),
                      options=({"id": "retry", "effect": "原因を解消して再投入する"},
                               {"id": "close", "effect": "タスクを終了する"}),
                      evidence=(message_id,))

    def on_stalled(self, task_id: str) -> None:
        """失敗の報告もないまま続きが途絶えたとき（停止中にメッセージが捨てられた等）：人間へ上げる。"""
        self.escalate(task_id, "L3", "続きの処理がないままタスクが止まった", decision_needed=("retry", "close"),
                      options=({"id": "retry", "effect": "問い合わせを再投入する"},
                               {"id": "close", "effect": "タスクを終了する"}),
                      evidence=(f"task:{task_id}",))

    def tick(self) -> list[Escalation]:
        """制限時間を超えた未解決の起票を次の段へ上げる。人間が応答しなくても承認扱いにはしない。"""
        now = self._clock.now()
        raised = []
        for e in self.escalations:
            if not e.resolved and e.level in _NEXT_LEVEL and now - e.created_at > ESCALATION_LIMIT_SEC[e.level]:
                e.level, e.created_at = _NEXT_LEVEL[e.level], now
                raised.append(e)
        return raised


# --------------------------------------------------------------------------
# State（タスク状態の一元管理）。tasks.* の所有者は orchestration.state
# --------------------------------------------------------------------------
TASK_STATUS_BY_INTENT = {
    "inquiry_received": "received",
    "investigate": "investigating",
    "verify": "verifying",
    "verify_draft": "verifying_draft",
    "request_approval": "awaiting_approval",
    "email_sent": "sent",
    "approval_rejected": "closed_rejected",
    "approval_expired": "closed_expired",
    "task_needs_human": "needs_human",
}
TERMINAL_STATUSES = frozenset({"completed", "closed_rejected", "closed_expired", "needs_human"})
AFTER_NEEDS_HUMAN = frozenset({"awaiting_approval", "sent"})
_MERGE_KEYS = ("verification_id", "fact_ids", "draft_ref", "approval_id")


class TaskStateManager:
    """イベントを受けて tasks.* を更新する唯一の主体。各エージェントはイベントを出すだけ。"""

    OWNER = "orchestration.state"

    def __init__(self, state: SharedState, clock: Clock, supervisor: Supervisor | None = None) -> None:
        self._state = state
        self._clock = clock
        self._supervisor = supervisor
        self.timeline: dict[str, dict[str, float]] = defaultdict(dict)

    def region(self, task_id: str) -> str:
        return f"tasks.{task_id}"

    def get(self, task_id: str) -> dict[str, Any]:
        return dict(self._state.get(self.region(task_id), {}))

    def settle(self, task_id: str, status: str, reason: str, evidence: str) -> None:
        """続きの処理がないタスクの状態を確定する（メッセージを介さず所有者が直接書く）。"""
        rec, now = self.get(task_id), self._clock.now()
        rec.update(status=status, reason=reason, updated_at=iso(now))
        self.timeline[task_id].setdefault(status, now)
        self._state.write(self.OWNER, self.region(task_id), rec, task_id=task_id,
                          rationale="続きの処理がないタスクの状態を確定", evidence=(evidence,))

    @staticmethod
    def _may_move(cur: str | None, to: str) -> bool:
        if cur == "needs_human":  # 人間の判断待ちの後でも、承認依頼と送信は実際に起きた事実なので記録する
            return to in AFTER_NEEDS_HUMAN
        if cur == "awaiting_approval" and to == "needs_human":
            return False  # 既に人間の判断待ち。別の要求が拒否されても、生きている承認依頼を隠さない
        if cur == "sent":
            return to == "completed"  # 送信は取り消せない事実。後から来た拒否で「未送信」に見せない
        return cur not in TERMINAL_STATUSES

    def observe(self, msg: Message) -> None:
        status = TASK_STATUS_BY_INTENT.get(msg.intent)
        rec = self.get(msg.task_id)
        if status is None and msg.intent == "memory_updated" and rec.get("status") == "sent":
            status = "completed"
        if status is None and not any(k in msg.payload for k in _MERGE_KEYS):
            return
        now = self._clock.now()
        if status and self._may_move(rec.get("status"), status):
            if rec.get("status") == "needs_human":
                rec.pop("reason", None)
            rec["status"] = status
            self.timeline[msg.task_id].setdefault(status, now)
            rec["attempts"] = rec.get("attempts", 0) + (1 if status == "investigating" else 0)
        for k in _MERGE_KEYS:
            if k in msg.payload:
                rec[k] = msg.payload[k]
        if status in ("needs_human", "closed_rejected") and rec.get("status") == status and "reason" in msg.payload:
            rec["reason"] = msg.payload["reason"]
        rec["updated_at"] = iso(now)
        entry = self._state.entry(self.region(msg.task_id))
        self._state.write(
            self.OWNER, self.region(msg.task_id), rec, task_id=msg.task_id,
            expected_version=entry.version if entry else 0,
            rationale=f"{msg.intent} を受けて状態を更新", evidence=(msg.message_id,),
        )
        if self._supervisor and status:
            self._supervisor.loop_detector.observe_state(
                msg.task_id, (rec.get("status"), rec.get("attempts"), msg.sender_id)
            )

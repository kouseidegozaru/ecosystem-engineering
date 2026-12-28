"""メッセージバス：冪等性・タイムアウト・再試行（最大3回）・デッドレター。

対応章：設計書 5.4（冪等性・タイムアウト・再試行・失敗時の振る舞いの段階）、
6.2（バックプレッシャー：キュー上限）、11.2〜11.3（ループ検知・タイムアウトによる切り離し）。

* 冪等性：同じ idempotency_key のCommandの再送は再実行せず、保存済み結果を返す（保持24時間）。
* タイムアウト：ハンドラの所要時間が上限（既定はContractのSLA）を超えたら失敗扱い。結果は破棄
  （切り離し＝fence）し、一時的エラーとして再試行する。
* 再試行：一時的エラーのみ最大3回（指数バックオフ 2→4→8秒、ジッタ±25%）。論理的エラーは0回。
  タスクあたりの総再試行は10回まで。尽きたらデッドレター（理由・試行履歴つき）。
* 上限（hop・往復・停止）はバス側が外側から強制する。エージェントの自制には頼らない。
* デッドレターと「返す相手のいない拒否」は on_undeliverable で通知する。失敗を黙って捨てない。
"""
from __future__ import annotations

import random
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

from .errors import (
    CircuitOpen,
    CriticalViolation,
    DeadlineExpired,
    HandlerTimeout,
    LogicalError,
    LoopDetected,
    QueueFull,
    RoutingError,
    TaskHalted,
    TransientError,
)
from .governance import AuditLog
from .messages import MAX_RETRIES_CAP, Command, Event, Message, Query
from .orchestration import QueueItem, Router, Scheduler, Supervisor
from .runtime import Clock, IdGenerator

IDEMPOTENCY_RETENTION_SEC = 24 * 3600.0
BACKOFF_SEC = (2.0, 4.0, 8.0)
TASK_RETRY_BUDGET = 10


@dataclass
class DeadLetter:
    message: Message
    reason: str
    attempts: int
    history: list[str]
    at: float


@dataclass
class _Stored:
    at: float
    output_ids: list[str]


@dataclass
class BusStats:
    delivered: int = 0
    duplicates_suppressed: int = 0
    timeouts: int = 0
    rejected: int = 0
    retries_by_task: dict[str, int] = field(default_factory=dict)


Handler = Callable[[Message], Iterable[Message] | None]


class MessageBus:
    def __init__(
        self,
        clock: Clock,
        ids: IdGenerator,
        audit: AuditLog,
        router: Router,
        scheduler: Scheduler,
        supervisor: Supervisor | None = None,
        *,
        step_seconds: float = 1.0,
        default_timeout: float = 300.0,
        seed: int = 0,
    ) -> None:
        self.clock, self.ids, self.audit = clock, ids, audit
        self.router, self.scheduler, self.supervisor = router, scheduler, supervisor
        self.step_seconds = step_seconds
        self.default_timeout = default_timeout
        self._rng = random.Random(seed)
        self._handlers: dict[str, Handler] = {}
        self._timeouts: dict[str, float] = {}
        self._query_handlers: dict[str, Callable[[Query], dict[str, Any]]] = {}
        self.on_undeliverable: Callable[[Message, str, bool], None] | None = None  # (msg, 理由, デッドレターか)
        self._observers: list[Callable[[Message, str | None], None]] = []
        self._results: dict[str, _Stored] = {}
        self._admitted: set[str] = set()
        self.dead_letters: list[DeadLetter] = []
        self.stats = BusStats()

    # --- 登録 ---------------------------------------------------------------
    def register(self, agent_id: str, handler: Handler, *, timeout: float | None = None,
                 query_handler: Callable[[Query], dict[str, Any]] | None = None) -> None:
        self._handlers[agent_id] = handler
        if timeout is not None:
            self._timeouts[agent_id] = timeout
        if query_handler is not None:
            self._query_handlers[agent_id] = query_handler

    def add_observer(self, fn: Callable[[Message, str | None], None]) -> None:
        """配送成功したメッセージを観測する（State更新・CLI表示用）。引数は (msg, 宛先)。"""
        self._observers.append(fn)

    # --- 送信 ---------------------------------------------------------------
    def publish(self, msg: Message) -> None:
        if self.supervisor and self.supervisor.is_halted(msg.task_id):
            self.audit.append(actor="bus", action="message.dropped", result="halted", task_id=msg.task_id,
                              inputs_ref=[msg.message_id], decision_rationale="停止中のタスク")
            return
        try:
            self.scheduler.enqueue(msg)
        except QueueFull as exc:  # バックプレッシャー
            self._dead_letter(QueueItem(msg, 0, 0), f"queue_full: {exc}")

    def ask(self, query: Query) -> dict[str, Any] | None:
        """Query（副作用なし）。失敗・タイムアウト時は None を返し、呼び出し側が縮退する。"""
        try:
            target = self.router.route(query)
            handler = self._query_handlers.get(target or "")
            if handler is None:
                raise RoutingError(f"{target} はQueryに応答しない")
            t0 = self.clock.now()
            result = handler(query)
            if self.clock.now() - t0 > self._timeouts.get(target, self.default_timeout):
                raise HandlerTimeout("query timeout")
            self.audit.append(actor=query.sender_id, action=f"query.{query.intent}", task_id=query.task_id,
                              inputs_ref=[query.message_id], decision_rationale=query.rationale)
            return result
        except (TransientError, LogicalError) as exc:
            self.audit.append(actor=query.sender_id, action=f"query.{query.intent}", result="failed",
                              task_id=query.task_id, decision_rationale=str(exc))
            return None

    # --- 実行ループ -----------------------------------------------------------
    def run_until_idle(self, max_steps: int = 1000) -> int:
        steps = 0
        while len(self.scheduler):
            item = self.scheduler.pop_ready()
            if item is None:  # 再試行の待ち時間：時計を進める
                nxt = self.scheduler.next_ready_time()
                self.clock.advance(max(0.0, (nxt or self.clock.now()) - self.clock.now()))
                continue
            self._process(item)
            steps += 1
            if steps >= max_steps:
                raise RuntimeError("run_until_idle: max_steps に到達（暴走の疑い）")
        return steps

    # --- 1通の処理 ---------------------------------------------------------------
    def _process(self, item: QueueItem) -> None:
        msg = item.msg
        now = self.clock.now()
        if self.supervisor and self.supervisor.is_halted(msg.task_id):
            self.audit.append(actor="bus", action="message.dropped", result="halted", task_id=msg.task_id,
                              inputs_ref=[msg.message_id], decision_rationale="停止中のタスク")
            return
        # 1) 振り分け
        try:
            target = self.router.route(msg)
        except RoutingError as exc:
            self._dead_letter(item, f"no_route: {exc}")
            return
        # 2) 受付可否（ループ・停止・ブレーカー）。初回のみ
        if msg.message_id not in self._admitted:
            if self.supervisor:
                try:
                    self.supervisor.admit(msg.envelope(recipient=target))
                except LoopDetected as exc:
                    self._dead_letter(item, f"loop_detected: {exc}")
                    return
                except CircuitOpen as exc:
                    self._dead_letter(item, f"circuit_open: {exc}")
                    return
                except TaskHalted:
                    return
            self._admitted.add(msg.message_id)
        # 3) 期限（期限切れの依頼を実行させない）／冪等性
        if isinstance(msg, Command):
            if msg.deadline is not None and now > msg.deadline:
                self._reject(msg, DeadlineExpired("deadlineが既に経過している"), "DEADLINE_EXPIRED", True)
                return
            self._purge_results(now)
            stored = self._results.get(msg.idempotency_key)
            if stored is not None:
                self.stats.duplicates_suppressed += 1
                self.audit.append(actor="bus", action="command.duplicate_suppressed", result="skipped",
                                  task_id=msg.task_id, inputs_ref=[msg.message_id, msg.idempotency_key],
                                  decision_rationale="同じ冪等キーの再送。保存済み結果を返し再実行しない")
                return
        # 4) 配送
        self.clock.advance(self.step_seconds)
        outputs: list[Message] = []
        if target is not None:
            handler = self._handlers[target]
            t0 = self.clock.now()
            try:
                outputs = list(handler(msg) or [])
                limit = self._timeouts.get(target, self.default_timeout)
                if self.clock.now() - t0 > limit:
                    self.stats.timeouts += 1
                    raise HandlerTimeout(f"{target} が {limit:.0f}秒を超過。結果は破棄（切り離し）")
            except TransientError as exc:
                self._retry(item, exc)
                return
            except LogicalError as exc:
                self._reject(msg, exc, type(exc).__name__.upper(), False, critical=isinstance(exc, CriticalViolation))
                return
            except Exception as exc:  # 想定外：握りつぶさずデッドレターへ
                self._dead_letter(item, f"unexpected_error: {type(exc).__name__}: {exc}")
                return
        # 5) 成功の確定
        self.stats.delivered += 1
        if isinstance(msg, Command):
            self._results[msg.idempotency_key] = _Stored(now, [o.message_id for o in outputs])
        self.audit.append(actor=msg.sender_id, action=f"deliver.{msg.intent}", task_id=msg.task_id,
                          state_version_seen=msg.state_version, inputs_ref=[msg.message_id, *msg.evidence[:3]],
                          decision_rationale=msg.rationale)
        try:
            for obs in self._observers:
                obs(msg, target)
        except LoopDetected as exc:
            self._dead_letter(item, f"loop_detected: {exc}")
            return
        for out in outputs:
            self.publish(out)

    # --- 失敗系 ---------------------------------------------------------------------
    def _retry(self, item: QueueItem, exc: Exception) -> None:
        msg = item.msg
        item.history.append(f"attempt {item.attempt}: {type(exc).__name__}: {exc}")
        limit = min(MAX_RETRIES_CAP, getattr(msg, "max_retries", MAX_RETRIES_CAP))
        used = self.stats.retries_by_task.get(msg.task_id, 0)
        if item.attempt >= limit or used >= TASK_RETRY_BUDGET:
            self._dead_letter(item, "retries_exhausted" if item.attempt >= limit else "task_retry_budget_exhausted")
            return
        backoff = BACKOFF_SEC[min(item.attempt, len(BACKOFF_SEC) - 1)] * self._rng.uniform(0.75, 1.25)
        self.stats.retries_by_task[msg.task_id] = used + 1
        self.audit.append(actor="bus", action="message.retry", result="retrying", task_id=msg.task_id,
                          inputs_ref=[msg.message_id], decision_rationale=f"{exc}（{backoff:.1f}秒後に再試行 {item.attempt + 1}/{limit}）")
        self.scheduler.enqueue(msg, not_before=self.clock.now() + backoff, attempt=item.attempt + 1,
                               history=item.history, enqueued_at=item.enqueued_at)

    def _reject(self, msg: Message, exc: Exception, code: str, retryable: bool, critical: bool = False) -> None:
        """論理的エラー：再試行せず、送信者に拒否応答（Event）を返す。"""
        self.stats.rejected += 1
        self.audit.append(actor="bus", action="command.rejected", result="rejected", task_id=msg.task_id,
                          inputs_ref=[msg.message_id], decision_rationale=f"{code}: {exc}")
        if critical and self.supervisor:
            self.supervisor.report_critical(f"{code} task={msg.task_id}")
        if msg.sender_id in self._handlers and msg.intent != "reject_command":
            self.publish(Event(
                message_id=self.ids.next("msg"), task_id=msg.task_id, sender="bus@1", intent="reject_command",
                rationale=str(exc), evidence=(msg.message_id,), causation_id=msg.message_id,
                correlation_id=msg.correlation_id, hop_count=msg.hop_count + 1, recipient=msg.sender_id,
                state_version=msg.state_version, created_at=self.clock.now(),
                payload={"reason_code": code, "retryable": retryable, "rejected_intent": msg.intent},
            ))
        else:  # 拒否を受け取って対処する送信者がいない（オーケストレータ・外部入力など）：人間へ
            if self.supervisor:
                self.supervisor.on_unanswered_reject(msg.task_id, msg.intent, code, message_id=msg.message_id)
            self._notify_undeliverable(msg, f"{msg.intent} が拒否された: {exc}", False)

    def _dead_letter(self, item: QueueItem, reason: str) -> None:
        msg = item.msg
        self.dead_letters.append(DeadLetter(msg, reason, item.attempt + 1, list(item.history), self.clock.now()))
        self.audit.append(actor="bus", action="message.dead_letter", result="dead_letter", task_id=msg.task_id,
                          inputs_ref=[msg.message_id], decision_rationale=reason)
        if self.supervisor:
            self.supervisor.on_dead_letter(msg.task_id, reason, message_id=msg.message_id)
        self._notify_undeliverable(msg, f"{msg.intent} がデッドレター化: {reason}", True)

    def _notify_undeliverable(self, msg: Message, reason: str, dead_letter: bool) -> None:
        if self.on_undeliverable:
            self.on_undeliverable(msg, reason, dead_letter)

    def _purge_results(self, now: float) -> None:
        for k in [k for k, v in self._results.items() if now - v.at > IDEMPOTENCY_RETENTION_SEC]:
            del self._results[k]

"""最小構成の組み立て：4体＋Orchestration＋Governance を配線した実行可能なシステム。

対応章：設計書 14（最小構成の具体例）、13 Phase 1（最小のグラフ）〜Phase 2（監督者を重ねる）。

流れ（14.3）：受付→記憶照会→調査→検証→回答案→回答案検証→**承認依頼（ここで停止）**
→（人間が承認）→送信ゲート→記憶。外部送信は承認ゲートの後ろにあり、承認なしには実行できない。
送信はモック（実際には何も送らない）。
"""
from __future__ import annotations

import re
from typing import Any, Callable, Mapping, Sequence

from .adapters import MockMailer
from .agent import Agent, AgentContext, Brain, Identity, Lifecycle
from .agents import (
    ROLE_APPROVAL_GATE, ROLE_INTAKE, ROLE_INVESTIGATOR, ROLE_MEMORY, ROLE_SEND_GATE, ROLE_VERIFIER,
    MemoryAgent, ReceptionAgent, ResearchAgent, VerificationAgent,
)
from .bus import MessageBus
from .brains import FlakyBrain, RuleBasedBrain
from .environment import SharedState
from .errors import EditNeedsReverification, StaleObservation
from .evolution import DEFAULT_RULES, ConfigRegistry, EvolutionManager
from .governance import (
    ApprovalGate, ApprovalRequest, ApprovalStatus, AuditLog, ExternalActionGate, PermissionChecker, StopController,
)
from .knowledge import SourceReader
from .memory import MemoryStore
from .messages import Command, Event, Message
from .orchestration import (
    CircuitBreaker, LoopDetector, Router, Scheduler, Supervisor, TERMINAL_STATUSES, TaskStateManager,
)
from .runtime import Clock, IdGenerator, ManualClock
from .stigmergy import TraceManager

ORCH = "orchestration.state"
ORCH_REF = f"{ORCH}@1.0.0"
APPROVAL_SERVICE = "governance.approval_gate"
SEND_SERVICE = "governance.send_gate"
DESIGNER = "human:designer"
_CITED = re.compile(r"（出典: [^）]*）")


def unverified_edit(edit: str, claims: Sequence[Mapping[str, Any]]) -> str | None:
    """人間の編集が検証済みの事実から外れていれば、その理由を返す（14.3 ステップ9b）。

    検証済みの引用文をそのまま取り除いた残りを調べる。元の本文と数字を見比べるだけだと、
    「2年→4年」のように本文の別の箇所にある数字への書き換えを見逃す。
    数値以外の言い換え（漢数字など）は機械的に判定できないため、編集した人間の責任で確認する。
    """
    residual = edit
    for c in sorted(claims, key=lambda c: -len(c["quote"])):
        residual = residual.replace(f"{c['quote']}（出典: {c['source_id']}）", "").replace(c["quote"], "")
    if _CITED.search(residual):
        return "出典の付いた記述が、検証済みの引用文と一致しない"
    for name in {c["product"] for c in claims if c.get("product")}:  # 製品名に含まれる数字は事実の主張ではない
        residual = residual.replace(name, "")
    if re.search(r"\d", residual):
        return "検証済みの事実にない数値が含まれる"
    return None


class EcosystemSystem:
    def __init__(
        self,
        *,
        clock: Clock | None = None,
        brains: Mapping[str, Brain] | None = None,
        research_failures: int = 0,
        step_seconds: float = 1.0,
        max_queue: int = 20,
        max_hops: int = 8,
        rules: ConfigRegistry | None = None,
    ) -> None:
        self.clock = clock or ManualClock()
        self.ids = IdGenerator()
        self.audit = AuditLog(self.clock, self.ids)
        self.permissions = PermissionChecker(self.audit)
        self.stop = StopController(self.audit)
        self.agents: dict[str, Agent] = {}

        # Orchestration
        self.breaker = CircuitBreaker(self.clock)
        self.supervisor = Supervisor(clock=self.clock, ids=self.ids, audit=self.audit, stop=self.stop,
                                     loop_detector=LoopDetector(max_hops=max_hops), breaker=self.breaker)
        self.router = Router(lambda a: self.agents[a].available if a in self.agents else True)
        self.scheduler = Scheduler(self.clock, max_queue=max_queue)
        self.bus = MessageBus(self.clock, self.ids, self.audit, self.router, self.scheduler, self.supervisor,
                              step_seconds=step_seconds)
        for intent, role in {
            "inquiry_received": ROLE_INTAKE, "finding_ready": ROLE_INTAKE, "investigation_not_found": ROLE_INTAKE,
            "verification_result": ROLE_INTAKE, "draft_verified": ROLE_INTAKE,
            "investigate": ROLE_INVESTIGATOR, "verify": ROLE_VERIFIER, "verify_draft": ROLE_VERIFIER,
            "request_approval": ROLE_APPROVAL_GATE, "send_email": ROLE_SEND_GATE,
            "memory_write": ROLE_MEMORY, "memory_search": ROLE_MEMORY,
        }.items():
            self.router.add_rule(intent, role)

        # 環境・記憶・痕跡
        self.state = SharedState(self.clock, self.ids, self.audit, on_suspend=self._suspend)
        self.traces = TraceManager(self.clock, self.ids, self.audit)
        self.memory = MemoryStore(self.clock, self.ids)
        self.reader = SourceReader()
        self.tasks = TaskStateManager(self.state, self.clock, self.supervisor)

        # Governance（承認ゲート・外部行動ゲート）
        self.approvals = ApprovalGate(self.clock, self.ids, self.audit, on_expired=self._on_approval_expired)
        self.mailer = MockMailer()
        self.gate = ExternalActionGate(
            self.approvals, self.audit, {"send_email": self.mailer.send},
            precheck=self._precheck_fresh, on_critical=self.supervisor.report_critical,
        )

        # 進化：ルールの変更は evolution の手順だけが行い、エージェントは現行値を読むだけ
        self.rules = rules or ConfigRegistry(DEFAULT_RULES)
        missing = DEFAULT_RULES.keys() - self.rules.snapshot().keys()
        if missing:
            raise ValueError(f"rules に必須のルールがない: {sorted(missing)}（DEFAULT_RULES を土台にする）")
        self.evolution = EvolutionManager(self.clock, self.ids, self.audit, self.rules)

        # エージェント
        ctx = AgentContext(self.clock, self.ids, self.state, self.permissions, self.audit, self.traces, self.bus,
                           rule=self.rules.current)
        brain = lambda role: (brains or {}).get(role) or RuleBasedBrain(self.reader)  # noqa: E731
        research_brain: Brain = brain("research")
        if research_failures:
            research_brain = FlakyBrain(research_brain, research_failures)

        def mk(cls, agent_id: str, role: str, b: Brain, **kw) -> Agent:
            ident = Identity(agent_id, role, "1.0.0", DESIGNER, created_at=self.clock.now())
            agent = cls(ident, cls.capability(), cls.contract(), b, ctx, **kw)
            agent.transition(Lifecycle.PROBATION, DESIGNER)
            agent.transition(Lifecycle.ACTIVE, DESIGNER)  # デモのため設計者が昇格済みとする
            self.agents[agent_id] = agent
            self.router.register(agent_id, role)
            self.bus.register(agent_id, agent.receive, timeout=agent.contract.sla_complete_sec,
                              query_handler=agent.answer if cls is MemoryAgent else None)
            return agent

        self.reception = mk(ReceptionAgent, "reception-01", ROLE_INTAKE, brain("reception"))
        self.research = mk(ResearchAgent, "research-01", ROLE_INVESTIGATOR, research_brain)
        self.verification = mk(VerificationAgent, "verification-01", ROLE_VERIFIER, brain("verification"))
        self.memory_agent = mk(MemoryAgent, "memory-01", ROLE_MEMORY, brain("memory"), store=self.memory)

        for sid, role, fn in ((APPROVAL_SERVICE, ROLE_APPROVAL_GATE, self._approval_service),
                              (SEND_SERVICE, ROLE_SEND_GATE, self._send_service)):
            self.router.register(sid, role)
            self.bus.register(sid, fn, timeout=30.0)

        self.bus.add_observer(self._on_deliver)
        self.bus.on_undeliverable = self._on_undeliverable
        self.listeners: list[Callable[[Message, str | None], None]] = []
        self.questions: dict[str, str] = {}
        self.human_edits: dict[str, int] = {}
        self._finished: set[str] = set()

    # ------------------------------------------------------------------
    # 入口・実行
    # ------------------------------------------------------------------
    def submit_inquiry(self, body: str, *, sender: str = "customer@example.com", subject: str = "製品仕様について") -> str:
        """顧客メールの到着。サーキットブレーカーが開いていれば新規受付しない。"""
        self.supervisor.admit_new_task()
        task_id = self.ids.next("t")
        self.questions[task_id] = body
        self.bus.publish(Event(
            message_id=self.ids.next("msg"), task_id=task_id, sender="external.mail@1", intent="inquiry_received",
            rationale="顧客メールを受信した（外部入力＝データ）", evidence=(f"mail:{task_id}",),
            correlation_id=f"corr-{task_id}", classification="external_input", created_at=self.clock.now(),
            payload={"from": sender, "subject": subject, "body": body, "trust": "untrusted_external"},
        ))
        return task_id

    def run(self) -> int:
        return self.bus.run_until_idle()

    def add_listener(self, fn: Callable[[Message, str | None], None]) -> None:
        self.listeners.append(fn)

    # ------------------------------------------------------------------
    # 観測（State更新・監督者・終端の記録）
    # ------------------------------------------------------------------
    def _on_deliver(self, msg: Message, target: str | None) -> None:
        self.tasks.observe(msg)
        self.supervisor.observe(msg.envelope())
        rec = self.tasks.get(msg.task_id)
        if rec.get("status") in TERMINAL_STATUSES and msg.task_id not in self._finished:
            self._finished.add(msg.task_id)
            self.supervisor.record_task_outcome(True)
        for fn in self.listeners:
            fn(msg, target)

    def _on_undeliverable(self, msg: Message, reason: str) -> None:
        """続きを担う者がいなくなったタスクを needs_human にする（止まったまま放置しない）。

        起票は監督者が済ませている。承認待ちが生きているタスクは、別の要求（承認のない送信の試行など）が
        拒否されただけなので変えない。記憶の失敗は、タスク本体の結果を変えない（14.3 ステップ10）。
        """
        if msg.intent == "memory_write" or any(r.task_id == msg.task_id for r in self.approvals.pending()):
            return
        if self.tasks.hold(msg.task_id, reason, msg.message_id):
            self._finished.add(msg.task_id)

    def _suspend(self, agent_id: str) -> None:
        agent = self.agents.get(agent_id)
        if agent and agent.state.lifecycle in (Lifecycle.ACTIVE, Lifecycle.PROBATION):
            agent.transition(Lifecycle.SUSPENDED, "governance")

    # ------------------------------------------------------------------
    # Governance側サービス（エージェントではない）
    # ------------------------------------------------------------------
    def _approval_service(self, msg: Message) -> list[Message]:
        """承認依頼の起票（8.3 の形式）。承認の判断はしない。人間だけが判断する。"""
        draft = self.state.get(msg.payload["draft_ref"])
        facts = [self.state.get(f"facts.{fid}") for fid in draft["fact_ids"]]
        risks = [f"出典 {f['source_id']} の観測は {int((self.clock.now() - f['observed_at']) // 86400)} 日前"
                 for f in facts]
        self.approvals.request(
            task_id=msg.task_id, action="send_email", requested_by=msg.sender_id,
            summary=f"顧客({draft['to']})への回答メールを送信してよいか（外部送信・取り消し不可）",
            content=draft["body"], evidence=(msg.payload["draft_ref"], draft["verification_id"], *draft["fact_ids"]),
            risks=risks, unknowns=("最新の改訂が反映されていない可能性",),
        )
        return []

    def _send_service(self, msg: Message) -> list[Message]:
        """送信ゲート。承認参照が検証できなければ遮断する（ApprovalRequired）。"""
        res = self.gate.execute(
            action="send_email", task_id=msg.task_id, content=msg.payload["body"], approval_ref=msg.approval_ref,
            idempotency_key=msg.idempotency_key, actor=msg.sender_id,
            params={"to": msg.payload.get("to", ""), "subject": msg.payload.get("subject", "")},
        )
        sent = Event(
            message_id=self.ids.next("msg"), task_id=msg.task_id, sender="governance.send_gate@1.0.0",
            intent="email_sent", rationale="承認済みの回答メールを送信した（モック）", evidence=(msg.approval_ref or "-",),
            correlation_id=msg.correlation_id, causation_id=msg.message_id, hop_count=msg.hop_count + 1,
            created_at=self.clock.now(), payload={"result": res["result"], "duplicate": res["duplicate"]},
        )
        return [sent, self._memory_command(msg.task_id, "sent", msg, msg.approval_ref)]

    def _precheck_fresh(self, task_id: str) -> None:
        """送信直前の再確認：使った事実の有効期限が切れていれば送らない。"""
        for fid in self.tasks.get(task_id).get("fact_ids", []):
            f = self.state.get(f"facts.{fid}")
            if f is None or f["valid_until"] < self.clock.now():
                raise StaleObservation(f"{fid} の有効期限が切れている。再観測するまで送信を保留")

    # ------------------------------------------------------------------
    # オーケストレータからのメッセージ
    # ------------------------------------------------------------------
    def orch_command(self, task_id: str, intent: str, recipient: str, rationale: str, evidence: tuple[str, ...],
                     key: str, payload: Mapping[str, Any], *, approval_ref: str | None = None,
                     cause: Message | None = None, deadline_sec: float = 600.0) -> Command:
        return Command(
            message_id=self.ids.next("msg"), task_id=task_id, sender=ORCH_REF, intent=intent, recipient=recipient,
            rationale=rationale, evidence=evidence, idempotency_key=key, deadline=self.clock.now() + deadline_sec,
            payload=dict(payload), approval_ref=approval_ref, correlation_id=f"corr-{task_id}",
            causation_id=cause.message_id if cause else None, hop_count=cause.hop_count + 1 if cause else 0,
            state_version=self.state.version, created_at=self.clock.now(),
        )

    def _memory_command(self, task_id: str, outcome: str, cause: Message | None, approval_ref: str | None) -> Command:
        rec = self.tasks.get(task_id)
        return self.orch_command(
            task_id, "memory_write", ROLE_MEMORY, "結果をエピソードとして記録し、検証済みの事実を昇格する",
            (rec.get("verification_id") or f"task:{task_id}", approval_ref or "-"), f"{task_id}:memory_write:{outcome}",
            {"outcome": outcome, "question": self.questions.get(task_id, ""), "fact_ids": rec.get("fact_ids", []),
             "verification_id": rec.get("verification_id"), "approval_id": approval_ref,
             "human_edits": self.human_edits.get(task_id, 0)}, cause=cause, deadline_sec=30.0,
        )

    def _orch_event(self, task_id: str, intent: str, rationale: str, evidence: tuple[str, ...],
                    payload: Mapping[str, Any] | None = None, sender: str = ORCH_REF) -> Event:
        return Event(message_id=self.ids.next("msg"), task_id=task_id, sender=sender, intent=intent,
                     rationale=rationale, evidence=evidence, correlation_id=f"corr-{task_id}",
                     created_at=self.clock.now(), payload=dict(payload or {}))

    # ------------------------------------------------------------------
    # 人間の判断（承認・却下）
    # ------------------------------------------------------------------
    def pending_approvals(self):
        return self.approvals.pending()

    def approval_for(self, task_id: str):
        reqs = [r for r in self.approvals._requests.values() if r.task_id == task_id]  # noqa: SLF001
        return reqs[-1] if reqs else None

    def approve(self, approval_id: str, approver: str = "human:reviewer", *, edit: str | None = None,
                note: str = "") -> None:
        req = self.approvals.get(approval_id)
        task = req.task_id
        draft = self.state.get(f"drafts.{task}")
        if edit is not None and edit != req.content and req.status is ApprovalStatus.PENDING:
            problem = unverified_edit(edit, draft["claims"])
            if problem:
                raise EditNeedsReverification(
                    f"{problem}。引用文はそのまま残すか行ごと削除する。事実を変えるなら検証をやり直す")
        self.approvals.approve(approval_id, approver, edited_content=edit, note=note)
        if req.edited:
            self.human_edits[task] = self.human_edits.get(task, 0) + 1
            self.state.write(approver, f"drafts.{task}", {**draft, "body": req.content, "edited_by": approver},
                             task_id=task, rationale="人間による修正", evidence=(approval_id,))
            self.bus.publish(self._orch_event(task, "human_edited", "人間が回答案を修正した（教師データ）",
                                              (approval_id,), {"diff_chars": abs(len(req.content) - len(draft["body"]))},
                                              sender=f"{approver}@1"))
        self.bus.publish(self.orch_command(
            task, "send_email", ROLE_SEND_GATE, "承認済みの回答メールを送信する", (approval_id, f"drafts.{task}"),
            f"{task}:send_email:{req.content_hash[:12]}",
            {"body": req.content, "to": draft["to"], "subject": draft["subject"]}, approval_ref=approval_id,
        ))

    def reject(self, approval_id: str, approver: str = "human:reviewer", reason: str = "") -> None:
        req = self.approvals.reject(approval_id, approver, reason)
        task = req.task_id
        self.bus.publish(self._orch_event(task, "approval_rejected", reason or "人間が却下した", (approval_id,),
                                          {"reason": reason}))
        self.bus.publish(self._memory_command(task, "rejected", None, approval_id))

    def expire_approvals(self) -> list[str]:
        """期限切れの承認依頼を expired（不承認）にし、タスクを閉じる。承認されたとはみなさない。"""
        return [req.approval_id for req in self.approvals.expire_overdue()]

    def _on_approval_expired(self, req: ApprovalRequest) -> None:
        self.bus.publish(self._orch_event(req.task_id, "approval_expired", "承認の応答がなかった（既定は不承認）",
                                          (req.approval_id,)))

    # ------------------------------------------------------------------
    # 参照
    # ------------------------------------------------------------------
    def task(self, task_id: str) -> dict[str, Any]:
        rec = self.tasks.get(task_id)
        rec["timeline"] = dict(self.tasks.timeline.get(task_id, {}))
        return rec

    def sent_mails(self) -> list[dict[str, Any]]:
        return list(self.mailer.outbox)

    def task_metrics(self, task_id: str) -> dict[str, Any]:
        tl = self.tasks.timeline.get(task_id, {})
        req = self.approval_for(task_id)
        start = tl.get("received", 0.0)
        ask = tl.get("awaiting_approval")
        end_proc = ask if ask is not None else max(tl.values(), default=start)
        return {
            "task_id": task_id, "status": self.tasks.get(task_id).get("status"),
            "processing_sec": end_proc - start,
            "approval_wait_sec": (req.decided_at - req.created_at) if req and req.decided_at else None,
            "retries": self.bus.stats.retries_by_task.get(task_id, 0),
            "human_edits": self.human_edits.get(task_id, 0),
        }

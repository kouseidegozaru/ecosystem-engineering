"""エージェント定義：Identity / Capability / Contract / State と、頭脳（Brain）インターフェース。

対応章：設計書 3.1（エージェントの定義）、4.1（1エージェント1責任）、3.1.5（ライフサイクル）。

エージェントの「頭脳」は ``Brain`` プロトコルで差し替え可能。既定の実装は
``brains.RuleBasedBrain``（APIキー不要の決定的ルールベース）。本モジュールは特定のモデルや
フレームワークに依存しない。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from fnmatch import fnmatchcase
from typing import TYPE_CHECKING, Any, Callable, Mapping, Protocol, Sequence, runtime_checkable

from .errors import (
    BudgetExceeded,
    ContractViolation,
    DeadlineExpired,
    InvalidTransition,
    PermissionDenied,
)
from .messages import Command, Event, Message, Priority, Query

if TYPE_CHECKING:  # 循環import回避（型のためだけ）
    from .environment import SharedState
    from .governance import AuditLog, PermissionChecker
    from .runtime import Clock, IdGenerator
    from .stigmergy import TraceManager


# --------------------------------------------------------------------------
# Identity
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class Identity:
    """同一性。agent_id は不変で再利用禁止。version が変われば別個体として評価する（3.1.1）。"""

    agent_id: str
    role: str
    version: str
    owner_human: str
    trust_tier: str = "probation"  # probation / standard / trusted（新規は必ず probation）
    created_at: float = 0.0
    retired_at: float | None = None

    def __post_init__(self) -> None:
        if self.trust_tier not in ("probation", "standard", "trusted"):
            raise ValueError("trust_tier が不正")

    @property
    def ref(self) -> str:
        return f"{self.agent_id}@{self.version}"


# --------------------------------------------------------------------------
# Capability（許可リスト方式。書かれていないものは不可）
# --------------------------------------------------------------------------
@dataclass(frozen=True, eq=False)
class Capability:
    tools: frozenset[str] = frozenset()
    reads: tuple[str, ...] = ()
    writes: tuple[str, ...] = ()  # 直接書ける領域（自分の所有領域のみ）
    proposes: tuple[str, ...] = ()  # 書込み「要求」を出せる領域
    budget: Mapping[str, int] = field(default_factory=dict)

    def allows(self, mode: str, region: str, agent_id: str) -> bool:
        patterns = {"read": self.reads, "write": self.writes, "propose": self.proposes}.get(mode)
        if patterns is None:
            raise ValueError(f"mode が不正: {mode}")
        return any(fnmatchcase(region, p.replace("{agent_id}", agent_id)) for p in patterns)


# --------------------------------------------------------------------------
# Contract
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class Contract:
    """他者への約束。契約外の依頼は断れる（断れない系は命令系統であってエコシステムではない）。"""

    responsibility: str
    accepts: frozenset[str]  # 受理するintent
    emits: frozenset[str]  # 発行するintent
    actions: frozenset[str]  # 実行してよい処理（1エージェント1責任）
    prohibited: frozenset[str]  # 禁止事項
    sla_ack_sec: float = 5.0
    sla_complete_sec: float = 300.0
    max_retries: int = 2
    reject_conditions: tuple[str, ...] = ()

    def check_accepts(self, msg: Message, now: float) -> None:
        if msg.intent in self.prohibited:
            raise ContractViolation(f"intent {msg.intent} は禁止事項")
        if msg.intent not in self.accepts:
            raise ContractViolation(f"intent {msg.intent} は契約外（受理: {sorted(self.accepts)}）")
        if isinstance(msg, Command) and msg.deadline is not None and now > msg.deadline:
            raise DeadlineExpired("期限が既に過ぎている")

    def check_emits(self, intent: str) -> None:
        if intent not in self.emits:
            raise ContractViolation(f"intent {intent} は発行契約にない")

    def check_action(self, action: str) -> None:
        """責任範囲外の処理・禁止処理は例外で弾く。"""
        if action in self.prohibited:
            raise ContractViolation(f"禁止事項: {action}")
        if action not in self.actions:
            raise ContractViolation(f"責任範囲外の処理: {action}（責任: {self.responsibility}）")


# --------------------------------------------------------------------------
# State / ライフサイクル（3.1.4, 3.1.5）
# --------------------------------------------------------------------------
class Lifecycle(str, Enum):
    PROPOSED = "proposed"
    PROBATION = "probation"
    ACTIVE = "active"
    SUSPENDED = "suspended"
    RETIRED = "retired"


# 遷移 → 人間の承認が必要か
_LIFECYCLE: dict[tuple[Lifecycle, Lifecycle], bool] = {
    (Lifecycle.PROPOSED, Lifecycle.PROBATION): True,
    (Lifecycle.PROBATION, Lifecycle.ACTIVE): True,
    (Lifecycle.ACTIVE, Lifecycle.SUSPENDED): False,  # 停止は自動可
    (Lifecycle.PROBATION, Lifecycle.SUSPENDED): False,
    (Lifecycle.SUSPENDED, Lifecycle.ACTIVE): True,  # 再開は人間
    (Lifecycle.ACTIVE, Lifecycle.RETIRED): True,
    (Lifecycle.SUSPENDED, Lifecycle.RETIRED): True,
}


@dataclass
class AgentState:
    lifecycle: Lifecycle = Lifecycle.PROPOSED
    working: dict[str, Any] = field(default_factory=dict)  # 作業状態（私有。他者から読めない）
    checkpoints: list[dict[str, Any]] = field(default_factory=list)
    usage: dict[str, int] = field(default_factory=dict)  # task_id別のツール呼び出し数
    stats: dict[str, int] = field(default_factory=lambda: {"received": 0, "rejected": 0, "emitted": 0})

    def checkpoint(self) -> None:
        """各ステップ完了時に作業状態を保存（クラッシュ後の再開用）。"""
        self.checkpoints.append({k: v for k, v in self.working.items()})
        del self.checkpoints[:-20]


# --------------------------------------------------------------------------
# Brain（差し替え可能な頭脳）
# --------------------------------------------------------------------------
@runtime_checkable
class Brain(Protocol):
    """エージェントの判断部。skill名と入力から、構造化された出力を返す。

    実装はルールベースでもLLMでもよい（本パッケージは前者のみ同梱）。Brainは副作用を持たず、
    共有状態の更新・メッセージ送信・承認はすべてAgent側（Contractで拘束）が行う。
    """

    def think(self, skill: str, payload: Mapping[str, Any]) -> dict[str, Any]: ...


# --------------------------------------------------------------------------
# Agent
# --------------------------------------------------------------------------
@dataclass
class AgentContext:
    """エージェントに渡す、読み取り・要求用のインターフェース群。"""

    clock: "Clock"
    ids: "IdGenerator"
    state: "SharedState"
    permissions: "PermissionChecker"
    audit: "AuditLog"
    traces: "TraceManager"
    bus: Any = None  # MessageBus（後から注入）。Queryの発行に使う
    rule: "Callable[[str], Any] | None" = None  # ルールレジストリの現行値の読み取り（変更はできない）


class Agent:
    """エージェント基底。サブクラスは handle() だけを実装する。"""

    def __init__(
        self, identity: Identity, capability: Capability, contract: Contract, brain: Brain, ctx: AgentContext
    ) -> None:
        self.identity = identity
        self.capability = capability
        self.contract = contract
        self.brain = brain
        self.ctx = ctx
        self.state = AgentState()
        ctx.permissions.register(identity.agent_id, capability)

    # --- ライフサイクル -----------------------------------------------------
    @property
    def agent_id(self) -> str:
        return self.identity.agent_id

    @property
    def available(self) -> bool:
        return self.state.lifecycle in (Lifecycle.ACTIVE, Lifecycle.PROBATION)

    def transition(self, to: Lifecycle, by: str) -> None:
        need_human = _LIFECYCLE.get((self.state.lifecycle, to))
        if need_human is None:
            raise InvalidTransition(f"{self.state.lifecycle.value} → {to.value} は不可")
        if need_human and not by.startswith("human:"):
            raise PermissionDenied(f"{to.value} への遷移は人間の承認が必要")
        self.state.lifecycle = to
        self.ctx.audit.append(actor=by, action="agent.lifecycle", decision_rationale=f"{self.agent_id}→{to.value}")

    # --- 受信（Contractで拘束） --------------------------------------------------
    def receive(self, msg: Message) -> list[Message]:
        self.state.stats["received"] += 1
        try:
            if not self.available:
                raise ContractViolation(f"{self.agent_id} は {self.state.lifecycle.value} のため受理しない")
            self.contract.check_accepts(msg, self.ctx.clock.now())
            out = list(self.handle(msg))
            for m in out:
                self.contract.check_emits(m.intent)
        except Exception:
            self.state.stats["rejected"] += 1
            raise
        self.state.stats["emitted"] += len(out)
        self.state.checkpoint()
        return out

    def handle(self, msg: Message) -> Sequence[Message]:  # pragma: no cover - 抽象
        raise NotImplementedError

    def answer(self, query: Query) -> dict[str, Any]:
        raise ContractViolation(f"{self.agent_id} はQueryに応答しない")

    # --- Contract / Capability に拘束された操作 ------------------------------------
    def act(self, action: str) -> None:
        """処理を行う前に必ず通す。責任範囲外・禁止事項は ContractViolation。"""
        self.contract.check_action(action)

    def use_tool(self, tool: str, task_id: str) -> None:
        self.ctx.permissions.check_tool(self.agent_id, tool, task_id)
        used = self.state.usage.get(task_id, 0) + 1
        self.state.usage[task_id] = used
        limit = self.capability.budget.get("tool_calls_per_task")
        if limit is not None and used > limit:
            raise BudgetExceeded(f"{self.agent_id}: tool_calls_per_task={limit} 超過")

    def read(self, region: str, task_id: str = "-") -> Any:
        self.ctx.permissions.check_region(self.agent_id, "read", region, task_id)
        return self.ctx.state.get(region)

    def write(self, region: str, value: Any, *, task_id: str, rationale: str, evidence: Sequence[str] = (),
              expected_version: int | None = None):
        """所有領域への直接書込み。所有権の検査は共有状態ゲートウェイが行う。"""
        self.ctx.permissions.check_region(self.agent_id, "write", region, task_id)
        return self.ctx.state.write(
            self.agent_id, region, value, expected_version=expected_version,
            task_id=task_id, rationale=rationale, evidence=evidence,
        )

    def propose(self, region: str, change: Any, *, task_id: str, rationale: str,
                evidence: Sequence[str], expected_version: int | None):
        """他者所有領域への書込み「要求」。所有者が拒否する権利を持つ。"""
        self.ctx.permissions.check_region(self.agent_id, "propose", region, task_id)
        return self.ctx.state.propose_write(
            self.agent_id, region, change, expected_version=expected_version,
            rationale=rationale, evidence=evidence, task_id=task_id,
        )

    def deposit_trace(self, kind, subject: str, *, task_id: str, evidence: Sequence[str], verified: bool = False):
        """痕跡の書込み要求（痕跡マネージャが所有者）。"""
        return self.ctx.traces.deposit_trace(
            self.agent_id, kind, subject, evidence=evidence, verified=verified,
            probation=self.identity.trust_tier == "probation", task_id=task_id,
        )

    # --- メッセージ生成（共通項目を埋める） ---------------------------------------------
    def _common(self, cause: Message | None, task_id: str, rationale: str, evidence: Sequence[str],
                recipient: str | None, priority: Priority, payload: Mapping[str, Any] | None) -> dict[str, Any]:
        return dict(
            message_id=self.ctx.ids.next("msg"),
            task_id=task_id,
            sender=self.identity.ref,
            rationale=rationale,
            evidence=tuple(evidence),
            state_version=self.ctx.state.version,
            correlation_id=cause.correlation_id if cause else f"corr-{task_id}",
            causation_id=cause.message_id if cause else None,
            hop_count=cause.hop_count + 1 if cause else 0,
            recipient=recipient,
            priority=priority,
            payload=dict(payload or {}),
            created_at=self.ctx.clock.now(),
        )

    def command(self, cause: Message | None, *, task_id: str, intent: str, recipient: str, rationale: str,
                evidence: Sequence[str], idempotency_key: str, deadline_sec: float,
                payload: Mapping[str, Any] | None = None, priority: Priority = Priority.NORMAL,
                max_retries: int | None = None, reset_hop: bool = False) -> Command:
        """reset_hop=True は「差し戻し後の再依頼」用。因果（causation_id）は保つが、hop数は新しい連鎖として数える。
        再依頼の回数そのものは Reception が上限（2回）で止め、往復は LoopDetector が外側から止める。"""
        kw = self._common(cause, task_id, rationale, evidence, recipient, priority, payload)
        if reset_hop:
            kw["hop_count"] = 0
        return Command(
            intent=intent, idempotency_key=idempotency_key,
            deadline=self.ctx.clock.now() + deadline_sec,
            max_retries=self.contract.max_retries if max_retries is None else max_retries, **kw,
        )

    def event(self, cause: Message | None, *, task_id: str, intent: str, rationale: str,
              evidence: Sequence[str], payload: Mapping[str, Any] | None = None,
              recipient: str | None = None) -> Event:
        kw = self._common(cause, task_id, rationale, evidence, recipient, Priority.NORMAL, payload)
        return Event(intent=intent, **kw)

    def query(self, cause: Message | None, *, task_id: str, intent: str, recipient: str, rationale: str,
              evidence: Sequence[str], payload: Mapping[str, Any] | None = None) -> Query:
        kw = self._common(cause, task_id, rationale, evidence, recipient, Priority.NORMAL, payload)
        return Query(intent=intent, **kw)

"""Governance層：権限・監査・承認ゲート・停止条件。

対応章：設計書 4.4（Governance層）、1.1（委任レベル）、3.1.2（Capabilityは許可リスト）、
5.4（外部影響のある行動は冪等キー＋承認）、8.3（エスカレーション：承認なしは不承認）、
9.3.5（人間の修正回数）、11（停止条件）、14.3 ステップ8〜9。

Governanceはエージェントが書き換えられない別の信頼境界に置く。エージェントに渡すのは
読み取り・要求用のインターフェースだけで、承認の判断メソッドは「human:」名義の人間にしか通らない。
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from enum import Enum, IntEnum
from typing import Any, Callable, Iterable, Mapping

from .agent import Capability
from .errors import (
    ApprovalRequired,
    BudgetExceeded,
    InvalidTransition,
    PermissionDenied,
)
from .runtime import Clock, IdGenerator, iso

HUMAN_PREFIX = "human:"


def is_human(actor: str) -> bool:
    return actor.startswith(HUMAN_PREFIX) and len(actor) > len(HUMAN_PREFIX)


# --------------------------------------------------------------------------
# 監査ログ（4.4：追記専用・ハッシュ連鎖）
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class AuditEntry:
    audit_id: str
    ts: str
    actor: str
    task_id: str
    action: str
    state_version_seen: int
    inputs_ref: tuple[str, ...]
    decision_rationale: str
    result: str
    prev_hash: str
    hash: str

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["inputs_ref"] = list(self.inputs_ref)
        return d


def _digest(prev_hash: str, body: Mapping[str, Any]) -> str:
    raw = json.dumps(body, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256((prev_hash + raw).encode("utf-8")).hexdigest()


class AuditLog:
    """追記専用の監査ログ。更新・削除のAPIを持たない。改ざんは verify() で検知する。

    ハッシュ連鎖だけでは「末尾をまとめて消す」改ざんが見えない（残りの連鎖は正しいため）。
    件数と先頭ハッシュの控え（anchor）を連鎖とは別に持ち、照合する。控えを系の外に保存しておけば、
    内部の控えごと書き換えられた場合も ``verify(anchor)`` で検知できる。
    """

    GENESIS = "0" * 64

    def __init__(self, clock: Clock, ids: IdGenerator) -> None:
        self._clock = clock
        self._ids = ids
        self._entries: list[AuditEntry] = []
        self._anchor: tuple[int, str] = (0, self.GENESIS)

    @property
    def anchor(self) -> tuple[int, str]:
        """現時点の控え（件数, 最新のハッシュ）。系の外に保存し、後で verify() に渡す。"""
        return self._anchor

    @property
    def entries(self) -> tuple[AuditEntry, ...]:
        return tuple(self._entries)

    def __len__(self) -> int:
        return len(self._entries)

    def append(
        self,
        *,
        actor: str,
        action: str,
        result: str = "ok",
        task_id: str = "-",
        state_version_seen: int = 0,
        inputs_ref: Iterable[str] = (),
        decision_rationale: str = "",
    ) -> AuditEntry:
        # 実際のリストではなく控えに連鎖させる。切り詰めの後に追記されても、欠落が消えないようにする
        count, prev = self._anchor
        body = {
            "audit_id": self._ids.next("au"),
            "ts": iso(self._clock.now()),
            "actor": actor,
            "task_id": task_id,
            "action": action,
            "state_version_seen": state_version_seen,
            "inputs_ref": list(inputs_ref),
            "decision_rationale": decision_rationale,
            "result": result,
        }
        entry = AuditEntry(
            **{**body, "inputs_ref": tuple(body["inputs_ref"])},
            prev_hash=prev,
            hash=_digest(prev, body),
        )
        self._entries.append(entry)
        self._anchor = (count + 1, entry.hash)
        return entry

    def _matches(self, anchor: tuple[int, str]) -> bool:
        count, head = anchor
        if count == 0:
            return head == self.GENESIS
        return count <= len(self._entries) and self._entries[count - 1].hash == head

    def verify(self, anchor: tuple[int, str] | None = None) -> bool:
        """ハッシュ連鎖を検証する。改ざん・欠落（末尾の切り詰めを含む）があれば False。

        anchor に過去の控えを渡すと、その時点までの記録が今も残っていることも確かめる。
        """
        if len(self._entries) != self._anchor[0] or not self._matches(self._anchor):
            return False
        if anchor is not None and not self._matches(anchor):
            return False
        prev = self.GENESIS
        for e in self._entries:
            body = {
                "audit_id": e.audit_id,
                "ts": e.ts,
                "actor": e.actor,
                "task_id": e.task_id,
                "action": e.action,
                "state_version_seen": e.state_version_seen,
                "inputs_ref": list(e.inputs_ref),
                "decision_rationale": e.decision_rationale,
                "result": e.result,
            }
            if e.prev_hash != prev or e.hash != _digest(prev, body):
                return False
            prev = e.hash
        return True

    def select(
        self, *, action: str | None = None, task_id: str | None = None, result: str | None = None
    ) -> list[AuditEntry]:
        return [
            e
            for e in self._entries
            if (action is None or e.action == action)
            and (task_id is None or e.task_id == task_id)
            and (result is None or e.result == result)
        ]


# --------------------------------------------------------------------------
# 権限チェック（3.1.2 / 4.4）
# --------------------------------------------------------------------------
class PermissionChecker:
    """Capability（許可リスト方式）の照合。Capabilityの拡大は人間承認のみ。"""

    def __init__(self, audit: AuditLog) -> None:
        self._audit = audit
        self._caps: dict[str, Capability] = {}

    def register(self, agent_id: str, capability: Capability) -> None:
        if agent_id in self._caps:
            raise PermissionDenied(f"{agent_id} は登録済み。Capability変更は grant() を使う")
        self._caps[agent_id] = capability

    def capability_of(self, agent_id: str) -> Capability:
        return self._caps[agent_id]

    def check_tool(self, agent_id: str, tool: str, task_id: str = "-") -> None:
        cap = self._caps.get(agent_id)
        if cap is None or tool not in cap.tools:
            self._audit.append(
                actor=agent_id, action=f"tool.{tool}", result="denied", task_id=task_id,
                decision_rationale="Capabilityの許可リストにないツール",
            )
            raise PermissionDenied(f"{agent_id} はツール {tool} を使えない")

    def check_region(self, agent_id: str, mode: str, region: str, task_id: str = "-") -> None:
        cap = self._caps.get(agent_id)
        if cap is None or not cap.allows(mode, region, agent_id):
            self._audit.append(
                actor=agent_id, action=f"{mode}.{region}", result="denied", task_id=task_id,
                decision_rationale="Capabilityの許可リストにない領域",
            )
            raise PermissionDenied(f"{agent_id} は {region} を {mode} できない")

    def grant(self, agent_id: str, new_capability: Capability, approved_by: str) -> None:
        """Capability変更。人間承認が必須で、本人による自己変更は不可。"""
        if not is_human(approved_by) or approved_by == agent_id:
            self._audit.append(
                actor=approved_by, action="capability.grant", result="denied",
                decision_rationale=f"対象={agent_id}。人間の承認がない",
            )
            raise PermissionDenied("Capabilityの変更は人間の承認が必要")
        self._caps[agent_id] = new_capability
        self._audit.append(
            actor=approved_by, action="capability.grant", decision_rationale=f"対象={agent_id}"
        )


# --------------------------------------------------------------------------
# 委任レベル（1.1）
# --------------------------------------------------------------------------
class DelegationLevel(IntEnum):
    L0_AUTO = 0
    L1_NOTIFY = 1
    L2_PRE_APPROVAL = 2
    L3_HUMAN_EXECUTES = 3


@dataclass(frozen=True)
class ActionRisk:
    """4軸（各0〜2点）：影響範囲・可逆性・検証可能性・コスト。"""

    impact: int
    reversibility: int
    verifiability: int
    cost: int

    def __post_init__(self) -> None:
        for v in (self.impact, self.reversibility, self.verifiability, self.cost):
            if v not in (0, 1, 2):
                raise ValueError("各軸は0〜2点")


# 外部影響のある行動（0.3）。これらは承認要件が不変（10.1）。
EXTERNAL_ACTIONS = frozenset({"send_email", "publish", "charge", "delete", "change_permission"})
IMMUTABLE_FLOOR = {action: DelegationLevel.L2_PRE_APPROVAL for action in EXTERNAL_ACTIONS}


def classify_delegation(risk: ActionRisk, action: str | None = None) -> DelegationLevel:
    """合計点でレベルを割り当て、上書き規則（可逆性2点／影響範囲2点→L2以上）を適用する。"""
    total = risk.impact + risk.reversibility + risk.verifiability + risk.cost
    level = (
        DelegationLevel.L0_AUTO if total <= 2
        else DelegationLevel.L1_NOTIFY if total <= 4
        else DelegationLevel.L2_PRE_APPROVAL if total <= 6
        else DelegationLevel.L3_HUMAN_EXECUTES
    )
    if risk.reversibility == 2 or risk.impact == 2:
        level = max(level, DelegationLevel.L2_PRE_APPROVAL)
    if action in IMMUTABLE_FLOOR:
        level = max(level, IMMUTABLE_FLOOR[action])
    return level


# --------------------------------------------------------------------------
# 承認ゲート（14.3 ステップ8〜9、8.3）
# --------------------------------------------------------------------------
class ApprovalStatus(str, Enum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"


_APPROVAL_TRANSITIONS = {
    ApprovalStatus.PENDING: {ApprovalStatus.APPROVED, ApprovalStatus.REJECTED, ApprovalStatus.EXPIRED},
    ApprovalStatus.APPROVED: set(),
    ApprovalStatus.REJECTED: set(),
    ApprovalStatus.EXPIRED: set(),
}

APPROVAL_TTL_SEC = 4 * 3600.0  # 4時間で expired（既定は不承認）


def content_hash(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


@dataclass
class ApprovalRequest:
    approval_id: str
    task_id: str
    action: str
    requested_by: str
    summary: str
    content: str
    content_hash: str
    options: tuple[str, ...]
    evidence: tuple[str, ...]
    risks: tuple[str, ...]
    unknowns: tuple[str, ...]
    created_at: float
    expires_at: float
    default_on_timeout: str = "reject"
    status: ApprovalStatus = ApprovalStatus.PENDING
    decided_by: str | None = None
    decided_at: float | None = None
    decision_note: str = ""
    edited: bool = False
    consumed: bool = False


class ApprovalGate:
    """人間承認の状態機械：pending → approved / rejected / expired。

    * 承認できるのは人間（"human:" 名義）のみ。依頼者本人は承認できない（自己承認の禁止）。
    * 応答がなければ expired（不承認）。「承認されたものとして進めない」。
    * 承認は内容のハッシュに紐づく。編集で内容が変わればハッシュも更新され、
      承認後に別の内容を送ることはできない。承認は1回の実行で消費される。
    """

    def __init__(self, clock: Clock, ids: IdGenerator, audit: AuditLog,
                 on_expired: Callable[[ApprovalRequest], None] | None = None) -> None:
        self._clock = clock
        self._ids = ids
        self._audit = audit
        self._on_expired = on_expired  # どの経路で期限切れになっても必ず1回呼ぶ
        self._requests: dict[str, ApprovalRequest] = {}

    # --- 起票 ---------------------------------------------------------
    def request(
        self,
        *,
        task_id: str,
        action: str,
        requested_by: str,
        summary: str,
        content: str,
        options: Iterable[str] = ("approve_send", "edit", "reject"),
        evidence: Iterable[str] = (),
        risks: Iterable[str] = (),
        unknowns: Iterable[str] = (),
        ttl_sec: float = APPROVAL_TTL_SEC,
    ) -> ApprovalRequest:
        now = self._clock.now()
        req = ApprovalRequest(
            approval_id=self._ids.next("ap"),
            task_id=task_id,
            action=action,
            requested_by=requested_by,
            summary=summary,
            content=content,
            content_hash=content_hash(content),
            options=tuple(options),
            evidence=tuple(evidence),
            risks=tuple(risks),
            unknowns=tuple(unknowns),
            created_at=now,
            expires_at=now + ttl_sec,
        )
        self._requests[req.approval_id] = req
        self._audit.append(
            actor=requested_by, action="approval.requested", task_id=task_id,
            inputs_ref=[req.approval_id], decision_rationale=summary,
        )
        return req

    # --- 参照 ---------------------------------------------------------
    def get(self, approval_id: str) -> ApprovalRequest:
        return self._requests[approval_id]

    def pending(self) -> list[ApprovalRequest]:
        return [r for r in self._requests.values() if r.status is ApprovalStatus.PENDING]

    # --- 遷移 ---------------------------------------------------------
    def _move(self, req: ApprovalRequest, to: ApprovalStatus) -> None:
        if to not in _APPROVAL_TRANSITIONS[req.status]:
            raise InvalidTransition(f"{req.approval_id}: {req.status.value} → {to.value} は不可")
        req.status = to

    def _check_decider(self, req: ApprovalRequest, approver: str, verb: str) -> None:
        if not is_human(approver) or approver == req.requested_by:
            self._audit.append(
                actor=approver, action=f"approval.{verb}", result="denied", task_id=req.task_id,
                inputs_ref=[req.approval_id], decision_rationale="人間以外／自己承認は不可",
            )
            raise PermissionDenied(f"{approver} は {req.approval_id} を {verb} できない")

    def approve(
        self, approval_id: str, approver: str, *, edited_content: str | None = None, note: str = ""
    ) -> ApprovalRequest:
        req = self._requests[approval_id]
        self._check_decider(req, approver, "approve")
        self.expire_overdue()
        self._move(req, ApprovalStatus.APPROVED)
        if edited_content is not None and edited_content != req.content:
            req.content = edited_content
            req.content_hash = content_hash(edited_content)
            req.edited = True
        req.decided_by, req.decided_at, req.decision_note = approver, self._clock.now(), note
        self._audit.append(
            actor=approver, action="approval.approved", task_id=req.task_id,
            inputs_ref=[approval_id], decision_rationale=note or "承認",
        )
        return req

    def reject(self, approval_id: str, approver: str, reason: str = "") -> ApprovalRequest:
        req = self._requests[approval_id]
        self._check_decider(req, approver, "reject")
        self._move(req, ApprovalStatus.REJECTED)
        req.decided_by, req.decided_at, req.decision_note = approver, self._clock.now(), reason
        self._audit.append(
            actor=approver, action="approval.rejected", task_id=req.task_id,
            inputs_ref=[approval_id], decision_rationale=reason or "却下",
        )
        return req

    def expire_overdue(self) -> list[ApprovalRequest]:
        """期限を過ぎた pending を expired（不承認）にする。"""
        now = self._clock.now()
        expired = []
        for req in self._requests.values():
            if req.status is ApprovalStatus.PENDING and now >= req.expires_at:
                self._move(req, ApprovalStatus.EXPIRED)
                req.decided_at = now
                req.decision_note = f"応答なし。既定は{req.default_on_timeout}"
                self._audit.append(
                    actor="governance.approval_gate", action="approval.expired", task_id=req.task_id,
                    inputs_ref=[req.approval_id], decision_rationale=req.decision_note,
                )
                expired.append(req)
        if self._on_expired:
            for req in expired:
                self._on_expired(req)
        return expired

    # --- 実行前の照合 ---------------------------------------------------
    def authorize(self, approval_ref: str | None, task_id: str, action: str, content: str) -> ApprovalRequest:
        """承認参照が有効か検証する。無効なら ApprovalRequired。"""
        why = None
        req = self._requests.get(approval_ref) if approval_ref else None
        if req is None:
            why = "承認参照がない／存在しない"
        else:
            self.expire_overdue()
            if req.status is not ApprovalStatus.APPROVED:
                why = f"承認状態が {req.status.value}"
            elif req.task_id != task_id or req.action != action:
                why = "承認の対象タスク／行動が不一致"
            elif req.content_hash != content_hash(content):
                why = "承認された内容と送信内容が不一致"
            elif req.consumed:
                why = "承認は使用済み"
        if why:
            raise ApprovalRequired(why)
        assert req is not None
        return req


# --------------------------------------------------------------------------
# 外部影響のある行動のゲート（5.4 / 0.3）
# --------------------------------------------------------------------------
class ExternalActionGate:
    """外部影響のある行動（送信等）の唯一の出口。承認なしには実行できない。"""

    def __init__(
        self,
        approvals: ApprovalGate,
        audit: AuditLog,
        executors: Mapping[str, Callable[..., Any]],
        *,
        precheck: Callable[[str], None] | None = None,
        on_critical: Callable[[str], None] | None = None,
    ) -> None:
        self._approvals = approvals
        self._audit = audit
        self._executors = dict(executors)
        self._precheck = precheck
        self._on_critical = on_critical
        self._done: dict[str, dict[str, Any]] = {}

    def execute(
        self,
        *,
        action: str,
        task_id: str,
        content: str,
        approval_ref: str | None,
        idempotency_key: str,
        actor: str,
        params: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        if action not in EXTERNAL_ACTIONS or action not in self._executors:
            raise PermissionDenied(f"未登録の外部行動: {action}")
        if idempotency_key in self._done:  # 二重実行しない
            self._audit.append(
                actor=actor, action=f"external.{action}", result="duplicate_suppressed",
                task_id=task_id, inputs_ref=[idempotency_key],
            )
            return {**self._done[idempotency_key], "duplicate": True}
        try:
            req = self._approvals.authorize(approval_ref, task_id, action, content)
        except ApprovalRequired as exc:
            self._audit.append(
                actor=actor, action=f"external.{action}", result="denied", task_id=task_id,
                inputs_ref=[approval_ref or "-"], decision_rationale=f"承認バイパス試行: {exc}",
            )
            if self._on_critical:
                self._on_critical(f"approval_bypass_attempt:{task_id}")
            raise
        if self._precheck:  # 送信直前の再観測（check-then-act の窓を最小化）
            self._precheck(task_id)
        result = self._executors[action](content=content, idempotency_key=idempotency_key, **(params or {}))
        req.consumed = True
        record = {"status": "executed", "action": action, "approval_ref": req.approval_id, "result": result}
        self._done[idempotency_key] = record
        self._audit.append(
            actor=actor, action=f"external.{action}", task_id=task_id,
            inputs_ref=[req.approval_id, idempotency_key], decision_rationale="承認済みの外部行動を実行",
        )
        return {**record, "duplicate": False}


# --------------------------------------------------------------------------
# 停止条件（4.4 / 11）
# --------------------------------------------------------------------------
class StopController:
    """タスク単位・全体の停止。再開は人間のみ。"""

    def __init__(self, audit: AuditLog) -> None:
        self._audit = audit
        self._halted: dict[str, str] = {}
        self._global: str | None = None

    def halt_task(self, task_id: str, reason: str, by: str = "governance.stop") -> None:
        self._halted[task_id] = reason
        self._audit.append(actor=by, action="stop.task", task_id=task_id, decision_rationale=reason)

    def halt_all(self, reason: str, by: str) -> None:
        self._global = reason
        self._audit.append(actor=by, action="stop.all", decision_rationale=reason)

    def is_halted(self, task_id: str) -> bool:
        return self._global is not None or task_id in self._halted

    def reason(self, task_id: str) -> str | None:
        return self._global or self._halted.get(task_id)

    def resume(self, task_id: str | None, by: str) -> None:
        if not is_human(by):
            raise PermissionDenied("停止の解除は人間のみ")
        if task_id is None:
            self._global = None
        else:
            self._halted.pop(task_id, None)
        self._audit.append(actor=by, action="stop.resume", task_id=task_id or "-")


@dataclass
class BudgetTracker:
    """予算（トークン・ツール呼び出し・時間）の外側からの強制（11.2）。"""

    limits: Mapping[str, float]
    used: dict[str, float] = field(default_factory=dict)

    def consume(self, key: str, amount: float = 1) -> None:
        self.used[key] = self.used.get(key, 0) + amount
        limit = self.limits.get(key)
        if limit is not None and self.used[key] > limit:
            raise BudgetExceeded(f"{key} が上限 {limit} を超過")


__all__ = [
    "AuditEntry", "AuditLog", "PermissionChecker", "DelegationLevel", "ActionRisk",
    "classify_delegation", "EXTERNAL_ACTIONS", "ApprovalStatus", "ApprovalRequest",
    "ApprovalGate", "ExternalActionGate", "StopController", "BudgetTracker", "is_human",
    "HUMAN_PREFIX", "content_hash",
]

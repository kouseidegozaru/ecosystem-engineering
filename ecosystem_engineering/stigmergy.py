"""スティグマジー（間接協調）：痕跡の種類・強度・減衰・強化。

対応章：設計書 3.3（間接協調）、3.2.2（tracesの所有者は痕跡マネージャ。各エージェントは
deposit_trace を「要求」する）。

* 減衰：strength(t) = strength0 × 0.5^(経過日数 / half_life_days)。0.05未満は無効（archive）。
* 強化：Δ = 0.1 × (1 − strength)（逓減）。**検証を通過した成功のみ**が強化する。
  1エージェントが1痕跡に1日で寄与できるのは最大0.2。
* 独立寄与者が1の痕跡の強度は上限0.5。probation中のエージェントの痕跡は×0.3。
* 痕跡は事実ではなくヒントである（外部影響のある行動の根拠にしてはならない）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Sequence

from .errors import PermissionDenied, SchemaViolation
from .governance import AuditLog, is_human
from .runtime import DAY, Clock, IdGenerator

ARCHIVE_THRESHOLD = 0.05
SINGLE_DEPOSITOR_CAP = 0.5
DAILY_CONTRIBUTION_CAP = 0.2
PROBATION_FACTOR = 0.3
CLAIM_TTL_SEC = 600.0


class TraceKind(str, Enum):
    SUCCESS = "success_trace"
    FAILURE = "failure_trace"
    CLAIM = "claim_trace"
    ATTENTION = "attention_trace"
    DEPRECATION = "deprecation_trace"


HALF_LIFE_DAYS: dict[TraceKind, float | None] = {
    TraceKind.SUCCESS: 14.0,
    TraceKind.FAILURE: 3.0,  # 短く（一時障害の過剰回避を避ける）
    TraceKind.CLAIM: None,  # TTL（リース）
    TraceKind.ATTENTION: None,  # 解消まで残る
    TraceKind.DEPRECATION: None,  # 人間のみ解除
}


@dataclass
class Trace:
    trace_id: str
    kind: TraceKind
    subject: str
    base_strength: float  # last_reinforced_at 時点の強度
    half_life_days: float | None
    deposited_by: str
    deposit_evidence: tuple[str, ...]
    created_at: float
    last_reinforced_at: float
    reinforcement_count: int = 0
    depositors: set[str] = field(default_factory=set)
    expires_at: float | None = None  # claim のリース期限
    archived: bool = False
    contributions: dict[tuple[str, int], float] = field(default_factory=dict)

    @property
    def independent_depositors(self) -> int:
        return len(self.depositors)

    def strength_at(self, now: float) -> float:
        if self.archived:
            return 0.0
        if self.kind is TraceKind.CLAIM:
            return self.base_strength if self.expires_at is not None and now < self.expires_at else 0.0
        s = self.base_strength
        if self.half_life_days:
            elapsed_days = max(0.0, now - self.last_reinforced_at) / DAY
            s = s * 0.5 ** (elapsed_days / self.half_life_days)
        if self.independent_depositors <= 1:
            s = min(s, SINGLE_DEPOSITOR_CAP)
        return s


class TraceManager:
    """痕跡の所有者（Governance管理下のサービス）。"""

    OWNER = "governance.trace_manager"

    def __init__(self, clock: Clock, ids: IdGenerator, audit: AuditLog) -> None:
        self._clock = clock
        self._ids = ids
        self._audit = audit
        self._traces: dict[str, Trace] = {}

    # --- 預入れ要求 ---------------------------------------------------------
    def deposit_trace(
        self,
        actor: str,
        kind: TraceKind,
        subject: str,
        *,
        evidence: Sequence[str],
        verified: bool = False,
        probation: bool = False,
        initial: float = 0.3,
        task_id: str = "-",
    ) -> Trace | None:
        """痕跡の預入れ要求。根拠（検証ID等）がなければ無効。既存なら強化として扱う。"""
        if not evidence:
            raise SchemaViolation("痕跡には根拠（deposit_evidence）が必須")
        existing = self._find(kind, subject)
        if existing is not None:
            return self.reinforce(existing.trace_id, actor, verified=verified, evidence=evidence)
        now = self._clock.now()
        strength = initial * (PROBATION_FACTOR if probation else 1.0)
        trace = Trace(
            trace_id=self._ids.next("tr"), kind=kind, subject=subject, base_strength=strength,
            half_life_days=HALF_LIFE_DAYS[kind], deposited_by=actor, deposit_evidence=tuple(evidence),
            created_at=now, last_reinforced_at=now, depositors={actor},
            expires_at=now + CLAIM_TTL_SEC if kind is TraceKind.CLAIM else None,
        )
        self._traces[trace.trace_id] = trace
        self._audit.append(
            actor=actor, action="trace.deposit", task_id=task_id, inputs_ref=[trace.trace_id, *evidence],
            decision_rationale=f"{kind.value} {subject}",
        )
        return trace

    def reinforce(self, trace_id: str, actor: str, *, verified: bool, evidence: Sequence[str]) -> Trace:
        """強化。success_trace は検証を通過した場合のみ（使われた回数では強化しない）。"""
        t = self._traces[trace_id]
        if not evidence:
            raise SchemaViolation("強化には根拠が必要")
        if t.kind is TraceKind.SUCCESS and not verified:
            self._audit.append(
                actor=actor, action="trace.reinforce", result="ignored",
                inputs_ref=[trace_id], decision_rationale="検証を通過していない成功は強化しない",
            )
            return t
        if t.kind is TraceKind.DEPRECATION:
            raise PermissionDenied("deprecation_trace は人間のみが操作できる")
        now = self._clock.now()
        current = t.strength_at(now)
        delta = 0.1 * (1.0 - current)
        key = (actor, int(now // DAY))
        used = t.contributions.get(key, 0.0)
        delta = max(0.0, min(delta, DAILY_CONTRIBUTION_CAP - used))
        t.contributions[key] = used + delta
        t.base_strength = min(1.0, current + delta)
        t.last_reinforced_at = now
        t.reinforcement_count += 1
        t.depositors.add(actor)
        if t.kind is TraceKind.CLAIM:  # 心拍でリース更新
            t.expires_at = now + CLAIM_TTL_SEC
        self._audit.append(
            actor=actor, action="trace.reinforce", inputs_ref=[trace_id, *evidence],
            decision_rationale=f"+{delta:.3f}",
        )
        return t

    # --- 参照・保守 ------------------------------------------------------------
    def _find(self, kind: TraceKind, subject: str) -> Trace | None:
        for t in self._traces.values():
            if t.kind is kind and t.subject == subject and not t.archived:
                return t
        return None

    def strength(self, subject: str, kind: TraceKind | None = None) -> float:
        """subjectに対する痕跡強度の合計的な目安（最大値）。ヒントであり事実ではない。"""
        now = self._clock.now()
        vals = [
            t.strength_at(now) for t in self._traces.values()
            if t.subject == subject and (kind is None or t.kind is kind) and not t.archived
        ]
        vals = [v for v in vals if v >= ARCHIVE_THRESHOLD]
        return max(vals) if vals else 0.0

    def active(self) -> list[Trace]:
        now = self._clock.now()
        return [t for t in self._traces.values() if not t.archived and t.strength_at(now) >= ARCHIVE_THRESHOLD]

    def get(self, trace_id: str) -> Trace:
        return self._traces[trace_id]

    def sweep(self) -> list[str]:
        """0.05未満の痕跡を archive する。"""
        now = self._clock.now()
        gone = []
        for t in self._traces.values():
            if not t.archived and t.kind is not TraceKind.DEPRECATION and t.strength_at(now) < ARCHIVE_THRESHOLD:
                t.archived = True
                gone.append(t.trace_id)
        return gone

    def decay_subjects(self, prefix: str, factor: float = 0.5) -> int:
        """環境の変化イベント（版更新など）で関連痕跡を一括減衰（×0.5）。古い成功の固着を防ぐ。"""
        now = self._clock.now()
        n = 0
        for t in self._traces.values():
            if t.subject.startswith(prefix) and not t.archived and t.kind is not TraceKind.DEPRECATION:
                t.base_strength = t.strength_at(now) * factor
                t.last_reinforced_at = now
                n += 1
        return n

    def clear_deprecation(self, trace_id: str, by: str) -> None:
        t = self._traces[trace_id]
        if t.kind is not TraceKind.DEPRECATION or not is_human(by):
            raise PermissionDenied("deprecation_trace の解除は人間のみ")
        t.archived = True

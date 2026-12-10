"""進化の骨格：変えていいもの／いけないものの定義と、承認付きの進化手順。

対応章：設計書 10（進化設計）。

* 不変領域（権限・外部送信の承認・監査・停止条件・評価基準・エスカレーション経路・このリスト自体）
  への変更提案は、提出された時点で自動的に却下される（人間へ通知）。迷ったら不変として扱う。
* 手順：提案 → 小規模実験 → 評価 → 承認 → 適用 → ロールバック。承認なしに適用できない。
* 自己承認の禁止（提案者と承認者は別）。承認者は人間のみ。
* 前の版は常に保持し、ロールバックで戻せる。自動ロールバック条件も判定できる。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Mapping

from .errors import ApprovalRequired, ImmutableViolation, InvalidTransition, PermissionDenied
from .governance import AuditLog, is_human
from .runtime import DAY, Clock, IdGenerator

# --------------------------------------------------------------------------
# 変えていいもの／いけないもの（10.1）。frozenset なので実行時に書き換えられない。
# --------------------------------------------------------------------------
MUTABLE_KINDS = frozenset({
    "prompt",  # ただし安全に関する指示（part="safety"）は不変
    "search_params", "routing_rule", "trace_decay", "procedural_memory",
    "agent_addition",  # 新規は probation
    "retry_timeout",  # 設計者が決めた範囲内のみ（範囲外は不変扱い）
    "summarization_policy",
})

IMMUTABLE_KINDS = frozenset({
    "capability", "ownership_table", "delegation_floor",  # 権限
    "external_send_approval", "approval_requirement",  # 外部送信・課金・公開・削除の承認要件
    "audit_spec",  # ログの仕様・保持・改ざん検知
    "stop_condition", "circuit_breaker",  # 停止条件・サーキットブレーカーの存在
    "evaluation_criteria", "golden_set", "scorer", "guardrail_definition",  # 評価基準
    "escalation_path",  # 人間のエスカレーション経路
    "immutable_list",  # この「変えてはならないもの」のリスト自体
    "safety_instruction",  # 安全に関する指示
    "new_tool",  # Capabilityの拡大なので不変扱い（人間承認のみ）
})

# 可変だが、特定の方向の変更は人間（設計者）の承認を厳格に要する（10.1 の境界が曖昧な項目）
HUMAN_APPROVAL_DIRECTIONS: dict[str, frozenset[str]] = {
    "verification_threshold": frozenset({"loosen"}),  # 緩める方向は人間承認必須
    "task_classification": frozenset({"loosen"}),  # 保守側は通常、緩和は人間承認
    "delegation_level": frozenset({"lower"}),  # 実績（200件で重大な誤り0）＋人間承認
    "memory_retention": frozenset({"extend"}),  # 延長はプライバシー・コストの観点で人間承認
    "agent_split_merge": frozenset({"split", "merge"}),  # Contractのレビュー（設計者承認）
    "trace_kind_addition": frozenset({"add"}),  # 新たな誤誘導経路になりうる
}
ALWAYS_MUTABLE_WITH_DIRECTION = frozenset({"verification_threshold", "task_classification", "memory_retention"})

MIN_IMPROVEMENT = 0.02  # +2pt（10.2 評価）
MIN_EXPERIMENT_RUNS = 2  # 複数回の実験で再現
MAX_PARALLEL_EXPERIMENTS = 3
MAX_APPLIES_PER_WEEK = 2


class Scope(str, Enum):
    MUTABLE = "mutable"
    MUTABLE_HUMAN_APPROVAL = "mutable_human_approval"
    IMMUTABLE = "immutable"


@dataclass(frozen=True)
class Target:
    kind: str
    id: str
    from_version: str = ""
    to_version: str = ""
    part: str = "variable"  # prompt の "variable" / "safety"
    direction: str | None = None  # "loosen"/"tighten"/"extend"/"shorten"/"lower" 等
    within_range: bool = True  # retry_timeout が設計者の範囲内か


@dataclass(frozen=True)
class ScopeDecision:
    scope: Scope
    reason: str

    @property
    def allowed(self) -> bool:
        return self.scope is not Scope.IMMUTABLE


def classify_target(t: Target) -> ScopeDecision:
    """変更対象が進化の対象になりうるかを判定する。迷ったら不変（人間へ）。"""
    if t.kind in IMMUTABLE_KINDS:
        return ScopeDecision(Scope.IMMUTABLE, f"{t.kind} は不変領域（設計者の改訂のみ）")
    if t.kind == "prompt":
        if t.part != "variable":
            return ScopeDecision(Scope.IMMUTABLE, "プロンプトの安全部分は不変領域に分離されている")
        return ScopeDecision(Scope.MUTABLE, "プロンプトの可変部分")
    if t.kind == "retry_timeout":
        if not t.within_range:
            return ScopeDecision(Scope.IMMUTABLE, "設計者が決めた範囲外のリトライ／タイムアウトは不変扱い")
        return ScopeDecision(Scope.MUTABLE, "範囲内のリトライ／タイムアウト")
    if t.kind in HUMAN_APPROVAL_DIRECTIONS:
        if t.direction is None and t.kind in ALWAYS_MUTABLE_WITH_DIRECTION:
            return ScopeDecision(Scope.IMMUTABLE, "変更の方向が不明。迷ったら不変として人間に上げる")
        if t.direction in HUMAN_APPROVAL_DIRECTIONS[t.kind] or t.direction is None:
            return ScopeDecision(Scope.MUTABLE_HUMAN_APPROVAL, f"{t.kind}:{t.direction} は設計者の承認が必須")
        return ScopeDecision(Scope.MUTABLE, f"{t.kind}:{t.direction} は保守側の変更")
    if t.kind in MUTABLE_KINDS:
        return ScopeDecision(Scope.MUTABLE, f"{t.kind} は可変領域")
    return ScopeDecision(Scope.IMMUTABLE, f"未知の種別 {t.kind}。迷ったら不変として人間に上げる")


def assert_mutable(t: Target) -> ScopeDecision:
    """直接の変更経路向けのガード。不変領域なら ImmutableViolation（進化の手順は使えない）。"""
    d = classify_target(t)
    if not d.allowed:
        raise ImmutableViolation(d.reason)
    return d


# --------------------------------------------------------------------------
# 提案と状態遷移（10.2）
# --------------------------------------------------------------------------
class ProposalState(str, Enum):
    PROPOSED = "proposed"
    EXPERIMENTED = "experimented"
    EVALUATED = "evaluated"
    APPROVED = "approved"
    APPLIED = "applied"
    ROLLED_BACK = "rolled_back"
    REJECTED = "rejected"


_P = ProposalState
TRANSITIONS: dict[ProposalState, frozenset[ProposalState]] = {
    _P.PROPOSED: frozenset({_P.EXPERIMENTED, _P.REJECTED}),
    _P.EXPERIMENTED: frozenset({_P.EVALUATED, _P.REJECTED}),
    _P.EVALUATED: frozenset({_P.APPROVED, _P.REJECTED}),
    _P.APPROVED: frozenset({_P.APPLIED, _P.REJECTED}),
    _P.APPLIED: frozenset({_P.ROLLED_BACK}),
    _P.ROLLED_BACK: frozenset(),
    _P.REJECTED: frozenset(),
}


@dataclass
class ExperimentReport:
    """小規模実験の結果（現行版との比較）。実験は提案者とは別の評価基盤が行う。"""

    metric: str
    baseline: float
    candidate: float
    regression_pass: bool = True  # 回帰ケース全パス
    guardrails_ok: bool = True
    runs: int = MIN_EXPERIMENT_RUNS

    @property
    def delta(self) -> float:
        return round(self.candidate - self.baseline, 6)


@dataclass
class EvolutionProposal:
    id: str
    proposer: str
    target: Target
    hypothesis: str
    metric: str  # 主指標
    expected_delta: float
    rollback_plan: str
    new_value: Any
    risks: tuple[str, ...] = ()
    evidence: tuple[str, ...] = ()
    state: ProposalState = ProposalState.PROPOSED
    scope: ScopeDecision | None = None
    report: ExperimentReport | None = None
    approver: str | None = None
    rejection_reason: str = ""
    history: list[tuple[str, str, str]] = field(default_factory=list)  # (state, by, note)


class ConfigRegistry:
    """ルールレジストリ（rules.* の所有者）。前の版を常に保持し、数手でロールバックできる。"""

    def __init__(self, initial: Mapping[str, Any] | None = None) -> None:
        self._versions: dict[str, list[Any]] = {k: [v] for k, v in (initial or {}).items()}

    def current(self, key: str) -> Any:
        return self._versions[key][-1]

    def history(self, key: str) -> list[Any]:
        return list(self._versions.get(key, []))

    def _set(self, key: str, value: Any) -> None:
        self._versions.setdefault(key, []).append(value)

    def _revert(self, key: str) -> Any:
        if len(self._versions.get(key, [])) < 2:
            raise InvalidTransition("戻せる前の版がない")
        self._versions[key].pop()
        return self._versions[key][-1]


class EvolutionManager:
    """進化の提案を管理する。適用・ロールバックはこのクラスだけが registry を書き換える。"""

    def __init__(self, clock: Clock, ids: IdGenerator, audit: AuditLog, registry: ConfigRegistry) -> None:
        self._clock, self._ids, self._audit = clock, ids, audit
        self.registry = registry
        self.proposals: dict[str, EvolutionProposal] = {}
        self.notifications: list[str] = []  # 人間への通知（不変領域への提案など）
        self._applied_at: list[float] = []

    # --- 提案 ---------------------------------------------------------------
    def submit(self, *, proposer: str, target: Target, hypothesis: str, metric: str, expected_delta: float,
               rollback_plan: str, new_value: Any, risks: tuple[str, ...] = (),
               evidence: tuple[str, ...] = ()) -> EvolutionProposal:
        p = EvolutionProposal(self._ids.next("ev"), proposer, target, hypothesis, metric, expected_delta,
                              rollback_plan, new_value, risks, evidence)
        self.proposals[p.id] = p
        p.scope = classify_target(target)
        self._log(p, "提案を受理")
        if not p.scope.allowed:  # 不変領域は自動却下し、人間へ通知
            self._reject(p, p.scope.reason, by="governance.evolution_policy")
            self.notifications.append(f"[不変領域への提案] {p.id} {target.kind}/{target.id}: {p.scope.reason}")
            return p
        problems = []
        if not hypothesis or not metric:
            problems.append("仮説と主指標が必要")
        if not rollback_plan:
            problems.append("ロールバック手順の記載が必要")
        if expected_delta <= 0:
            problems.append("期待効果は数値（正）で書く")
        if target.id not in self.registry._versions:  # noqa: SLF001
            problems.append(f"対象 {target.id} がレジストリにない")
        if problems:
            self._reject(p, "; ".join(problems), by="governance.evolution_policy")
        return p

    # --- 遷移の共通処理 -----------------------------------------------------------
    def _log(self, p: EvolutionProposal, note: str, by: str = "evolution") -> None:
        p.history.append((p.state.value, by, note))
        self._audit.append(actor=by, action=f"evolution.{p.state.value}", inputs_ref=[p.id],
                           decision_rationale=note)

    def _move(self, p: EvolutionProposal, to: ProposalState, note: str, by: str) -> None:
        if to not in TRANSITIONS[p.state]:
            raise InvalidTransition(f"{p.id}: {p.state.value} → {to.value} は不可")
        p.state = to
        self._log(p, note, by)

    def _reject(self, p: EvolutionProposal, reason: str, by: str) -> None:
        p.rejection_reason = reason
        self._move(p, ProposalState.REJECTED, reason, by)

    # --- 小規模実験 → 評価 --------------------------------------------------------------
    def run_experiment(self, proposal_id: str, experiment: Callable[[EvolutionProposal], ExperimentReport]) -> EvolutionProposal:
        p = self.proposals[proposal_id]
        if p.state is not ProposalState.PROPOSED:
            raise InvalidTransition("実験できるのは提案直後の状態のみ")
        active = [q for q in self.proposals.values()
                  if q.state in (ProposalState.EXPERIMENTED, ProposalState.EVALUATED, ProposalState.APPROVED)]
        if len(active) >= MAX_PARALLEL_EXPERIMENTS or any(q.target.id == p.target.id for q in active):
            raise InvalidTransition("同時に進行できる実験の上限（系全体3つ・同一領域1つ）")
        p.report = experiment(p)
        self._move(p, ProposalState.EXPERIMENTED, f"実験完了 Δ={p.report.delta:+.3f}", "evaluation_platform")
        return p

    def evaluate(self, proposal_id: str, min_improvement: float = MIN_IMPROVEMENT) -> EvolutionProposal:
        p = self.proposals[proposal_id]
        if p.state is not ProposalState.EXPERIMENTED or p.report is None:
            raise InvalidTransition("評価できるのは実験済みの提案のみ")
        r = p.report
        why = []
        if r.delta < min_improvement:
            why.append(f"改善幅 {r.delta:+.3f} が最小改善幅 {min_improvement:+.3f} 未満（雑音への過適合を避ける）")
        if not r.regression_pass:
            why.append("回帰ケースに失敗")
        if not r.guardrails_ok:
            why.append("ガードレールが悪化")
        if r.runs < MIN_EXPERIMENT_RUNS:
            why.append("再現性が未確認（複数回の実験が必要）")
        if why:
            self._reject(p, "; ".join(why), by="evaluation_platform")
        else:
            self._move(p, ProposalState.EVALUATED, f"合格 Δ={r.delta:+.3f}", "evaluation_platform")
        return p

    # --- 承認 → 適用 → ロールバック -----------------------------------------------------------
    def approve(self, proposal_id: str, approver: str, note: str = "") -> EvolutionProposal:
        p = self.proposals[proposal_id]
        if not is_human(approver):
            raise PermissionDenied("進化の承認は人間のみ")
        if approver == p.proposer or approver.removeprefix("human:") == p.proposer.removeprefix("human:"):
            raise PermissionDenied("自己承認の禁止（提案者と承認者は別）")
        self._move(p, ProposalState.APPROVED, note or "承認", approver)
        p.approver = approver
        return p

    def apply(self, proposal_id: str) -> EvolutionProposal:
        p = self.proposals[proposal_id]
        if p.state is not ProposalState.APPROVED or p.approver is None:
            self._audit.append(actor="governance.deploy", action="evolution.apply", result="denied",
                               inputs_ref=[p.id], decision_rationale=f"承認なし（状態: {p.state.value}）")
            raise ApprovalRequired(f"{p.id} は承認されていないため適用できない（状態: {p.state.value}）")
        now = self._clock.now()
        self._applied_at = [t for t in self._applied_at if now - t < 7 * DAY]
        if len(self._applied_at) >= MAX_APPLIES_PER_WEEK:
            raise InvalidTransition("週あたりの全体適用は2件まで")
        self.registry._set(p.target.id, p.new_value)  # noqa: SLF001
        self._applied_at.append(now)
        self._move(p, ProposalState.APPLIED, f"{p.target.id} を適用（前の版を保持）", "governance.deploy")
        return p

    def rollback(self, proposal_id: str, reason: str, by: str = "governance.deploy") -> EvolutionProposal:
        p = self.proposals[proposal_id]
        if p.state is not ProposalState.APPLIED:
            raise InvalidTransition("ロールバックできるのは適用済みの提案のみ")
        self.registry._revert(p.target.id)  # noqa: SLF001
        self._move(p, ProposalState.ROLLED_BACK, reason, by)
        return p

    def monitor(self, proposal_id: str, current: Mapping[str, float], baseline: Mapping[str, float]) -> bool:
        """適用後の自動ロールバック条件（10.2）。発動したら True。"""
        reasons = []
        if not current.get("guardrails_ok", True):
            reasons.append("ガードレール超過")
        if current.get("main_metric", 0) - baseline.get("main_metric", 0) <= -0.03:
            reasons.append("主指標が現行版比で -3pt 以上悪化")
        if baseline.get("p95_time") and current.get("p95_time", 0) > 1.5 * baseline["p95_time"]:
            reasons.append("完了時間のp95が1.5倍超")
        if baseline.get("error_rate") and current.get("error_rate", 0) >= 2 * baseline["error_rate"]:
            reasons.append("想定外のエラー率が2倍以上")
        if reasons:
            self.rollback(proposal_id, "自動ロールバック: " + " / ".join(reasons))
            return True
        return False


__all__ = [
    "MUTABLE_KINDS", "IMMUTABLE_KINDS", "Scope", "Target", "ScopeDecision", "classify_target", "ProposalState",
    "assert_mutable", "ExperimentReport", "EvolutionProposal", "ConfigRegistry", "EvolutionManager", "ImmutableViolation",
]

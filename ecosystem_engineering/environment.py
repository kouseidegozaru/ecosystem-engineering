"""環境（共有状態）：バージョン付き共有状態と所有権モデル。

対応章：設計書 3.2（環境の定義・現実のバージョン・楽観的並行制御）、
3.4（共有状態への書き込み権限の分離：所有権表・書込み要求の経路・違反検知）。

* すべての書込みは SharedState（ゲートウェイ）経由。所有者だけが直接書ける。
* 非所有者は propose_write で「要求」を出し、所有者が受理／却下する（所有者に命令はできない）。
* 無権限書込みは拒否＋監査記録。1時間内に3回でエージェントを suspended（コールバック）。
* 更新は単調増加の state_version を進め、履歴は追記型。任意の版を as_of() で再現できる。
* 値は書込み時も読取り時も複製する。読んだ値を手元で変えても、共有状態・履歴には影響しない
  （複製しないと、読めるだけの主体が所有権・版・監査を素通りして書き換えられてしまう）。
"""
from __future__ import annotations

import re
from copy import deepcopy
from dataclasses import dataclass, replace
from enum import Enum
from fnmatch import fnmatchcase
from typing import Any, Callable, Sequence

from .errors import OwnershipViolation, VersionConflict
from .governance import AuditLog
from .runtime import Clock, IdGenerator

_TOKEN = re.compile(r"(\{agent_id\}|\*)")


def _compile(pattern: str) -> re.Pattern[str]:
    out = []
    for part in _TOKEN.split(pattern):
        if part == "{agent_id}":
            out.append(r"(?P<agent_id>[^.]+)")
        elif part == "*":
            out.append(".*")
        else:
            out.append(re.escape(part))
    return re.compile("^" + "".join(out) + "$")


@dataclass(frozen=True)
class OwnershipRule:
    region: str  # 例 "findings.{agent_id}.*"
    owners: tuple[str, ...]  # 例 ("{agent_id}",) / ("verification-*", "human:*")


class OwnershipTable:
    """所有権表（3.4.2）。先に一致した規則が適用される。所有者の記述は fnmatch。"""

    def __init__(self, rules: Sequence[OwnershipRule]) -> None:
        self._rules = [(_compile(r.region), r) for r in rules]

    def owners_of(self, region: str) -> tuple[str, ...] | None:
        for rx, rule in self._rules:
            m = rx.match(region)
            if m:
                groups = m.groupdict()
                return tuple(o.replace("{agent_id}", groups.get("agent_id", "")) for o in rule.owners)
        return None

    def is_owner(self, actor: str, region: str) -> bool:
        owners = self.owners_of(region)
        return bool(owners) and any(fnmatchcase(actor, o) for o in owners)


def default_ownership() -> OwnershipTable:
    """設計書 3.4.2 ／ 14.2 に対応する所有権表。"""
    return OwnershipTable([
        OwnershipRule("tasks.*", ("orchestration.state",)),
        OwnershipRule("findings.{agent_id}.*", ("{agent_id}",)),
        OwnershipRule("facts.*", ("verification-*", "human:*")),  # 昇格権限は検証系のみ
        OwnershipRule("drafts.*", ("reception-*", "human:*")),
        OwnershipRule("verifications.*", ("verification-*",)),
        OwnershipRule("memory.*", ("memory-*",)),
        OwnershipRule("traces.*", ("governance.trace_manager",)),
        OwnershipRule("rules.*", ("governance.rule_registry",)),  # 変更は承認フロー経由のみ
        OwnershipRule("audit.*", ("governance.audit",)),  # 追記のみ。共有状態からは誰も書けない
    ])


@dataclass(frozen=True)
class Entry:
    region: str
    value: Any
    version: int  # この領域の改訂番号
    state_version: int  # 書込み時点の全体の論理時計
    writer: str
    updated_at: float


@dataclass(frozen=True)
class HistoryRecord:
    state_version: int
    region: str
    value: Any
    writer: str
    at: float


class RequestStatus(str, Enum):
    PENDING = "pending"
    ACCEPTED = "accepted"
    REJECTED = "rejected"


@dataclass(frozen=True)
class WriteRequest:
    """書込み要求。審査の後に対象や中身を差し替えられないよう、渡した側からは変更できない。
    状態（status / reason）を更新するのは SharedState だけ。"""

    request_id: str
    requester: str
    region: str
    _change: Any
    expected_version: int | None
    rationale: str
    evidence: tuple[str, ...]
    task_id: str
    status: RequestStatus = RequestStatus.PENDING
    reason: str = ""

    @property
    def change(self) -> Any:
        """変更内容の複製。審査の後に中身を差し替えても、書き込まれる値は変わらない。"""
        return deepcopy(self._change)

    def _decide(self, status: RequestStatus, reason: str = "") -> None:
        object.__setattr__(self, "status", status)
        object.__setattr__(self, "reason", reason)


class SharedState:
    """共有状態ゲートウェイ。"""

    VIOLATION_LIMIT = 3  # 1時間内にこの回数で suspended
    VIOLATION_WINDOW = 3600.0
    PROPOSAL_REVIEW_LIMIT = 10  # 同一領域への提案が1時間に10件超でレビュー対象

    def __init__(
        self,
        clock: Clock,
        ids: IdGenerator,
        audit: AuditLog,
        ownership: OwnershipTable | None = None,
        on_suspend: Callable[[str], None] | None = None,
    ) -> None:
        self._clock = clock
        self._ids = ids
        self._audit = audit
        self.ownership = ownership or default_ownership()
        self._on_suspend = on_suspend
        self._entries: dict[str, Entry] = {}
        self._history: list[HistoryRecord] = []
        self._version = 0
        self._requests: dict[str, WriteRequest] = {}
        self._violations: dict[str, list[float]] = {}
        self._proposals: dict[tuple[str, str], list[float]] = {}
        self.review_flags: list[tuple[str, str]] = []

    # --- 参照 ---------------------------------------------------------------
    @property
    def version(self) -> int:
        return self._version

    def entry(self, region: str) -> Entry | None:
        e = self._entries.get(region)
        return replace(e, value=deepcopy(e.value)) if e else None

    def get(self, region: str, default: Any = None) -> Any:
        e = self._entries.get(region)
        return deepcopy(e.value) if e else default

    def regions(self, prefix: str = "") -> list[str]:
        return sorted(r for r in self._entries if r.startswith(prefix))

    @property
    def history(self) -> tuple[HistoryRecord, ...]:
        return tuple(replace(r, value=deepcopy(r.value)) for r in self._history)

    def as_of(self, state_version: int) -> dict[str, Any]:
        """履歴から任意の版の状態を再現する（監査・説明可能性）。"""
        snap: dict[str, Any] = {}
        for rec in self._history:
            if rec.state_version <= state_version:
                snap[rec.region] = rec.value
        return deepcopy(snap)

    @property
    def violations(self) -> dict[str, list[float]]:
        return {k: list(v) for k, v in self._violations.items()}

    # --- 直接書込み（所有者のみ） ---------------------------------------------------
    def write(
        self,
        actor: str,
        region: str,
        value: Any,
        *,
        expected_version: int | None = None,
        rationale: str = "",
        evidence: Sequence[str] = (),
        task_id: str = "-",
    ) -> Entry:
        if not self.ownership.is_owner(actor, region):
            self._violation(actor, region, task_id, "直接書込み")
        return self._apply(actor, region, value, expected_version, rationale, evidence, task_id)

    def _violation(self, actor: str, region: str, task_id: str, what: str) -> None:
        now = self._clock.now()
        times = [t for t in self._violations.get(actor, []) if now - t < self.VIOLATION_WINDOW]
        times.append(now)
        self._violations[actor] = times
        owners = self.ownership.owners_of(region)
        self._audit.append(
            actor=actor, action="write.denied", result="denied", task_id=task_id,
            state_version_seen=self._version, inputs_ref=[region],
            decision_rationale=f"{what}は所有者のみ（所有者: {owners}）。要求は propose_write で",
        )
        if len(times) >= self.VIOLATION_LIMIT and self._on_suspend:
            self._audit.append(
                actor="governance", action="agent.suspend", task_id=task_id,
                decision_rationale=f"{actor}: 無権限書込み {len(times)} 回/1時間",
            )
            self._on_suspend(actor)
        raise OwnershipViolation(f"{actor} は {region} の所有者ではない")

    def _apply(self, actor, region, value, expected_version, rationale, evidence, task_id) -> Entry:
        cur = self._entries.get(region)
        if expected_version is not None and (cur.version if cur else 0) != expected_version:
            self._audit.append(
                actor=actor, action="write.conflict", result="rejected", task_id=task_id,
                state_version_seen=self._version, inputs_ref=[region],
                decision_rationale=f"expected_version={expected_version} 実際={cur.version if cur else 0}",
            )
            raise VersionConflict(f"{region}: 版不一致。再読込してやり直す")
        self._version += 1
        now = self._clock.now()
        value = deepcopy(value)  # 書き手が後から手元の値を変えても、記録済みの現実は変わらない
        entry = Entry(region, value, (cur.version if cur else 0) + 1, self._version, actor, now)
        self._entries[region] = entry
        self._history.append(HistoryRecord(self._version, region, value, actor, now))
        self._audit.append(
            actor=actor, action=f"write.{region.split('.', 1)[0]}", task_id=task_id,
            state_version_seen=self._version, inputs_ref=[region, *evidence],
            decision_rationale=rationale or "書込み",
        )
        return replace(entry, value=deepcopy(value))

    # --- 書込み要求（非所有者の経路） ----------------------------------------------------
    def propose_write(
        self,
        requester: str,
        region: str,
        change: Any,
        *,
        expected_version: int | None,
        rationale: str,
        evidence: Sequence[str],
        task_id: str = "-",
    ) -> WriteRequest:
        now = self._clock.now()
        key = (requester, region)
        times = [t for t in self._proposals.get(key, []) if now - t < 3600] + [now]
        self._proposals[key] = times
        if len(times) > self.PROPOSAL_REVIEW_LIMIT and key not in self.review_flags:
            self.review_flags.append(key)  # 提案の量産による実質的な書き換えの検知
        req = WriteRequest(
            self._ids.next("wr"), requester, region, deepcopy(change), expected_version, rationale,
            tuple(evidence), task_id,
        )
        self._requests[req.request_id] = req
        self._audit.append(
            actor=requester, action="write.proposed", task_id=task_id, inputs_ref=[region, req.request_id],
            decision_rationale=rationale,
        )
        return req

    def pending_requests(self, region_prefix: str = "") -> list[WriteRequest]:
        return [r for r in self._requests.values()
                if r.status is RequestStatus.PENDING and r.region.startswith(region_prefix)]

    def process_request(self, request_id: str, owner: str, *, accept: bool = True, reason: str = "") -> WriteRequest:
        """所有者による審査。スキーマ／根拠／版整合を検査し、受理すれば書込む。

        所有者は拒否する権利を持つ（accept=False）。所有者以外の呼び出しは違反。
        """
        req = self._requests[request_id]
        if not self.ownership.is_owner(owner, req.region):
            self._violation(owner, req.region, req.task_id, "要求の審査")
        problems = []
        if req.change is None:
            problems.append("変更内容がない")
        if not req.rationale or not req.evidence:
            problems.append("根拠がない")
        cur = self._entries.get(req.region)
        if req.expected_version is None or (cur.version if cur else 0) != req.expected_version:
            problems.append("版が不一致または未指定")
        if not accept:
            problems.append(reason or "所有者が拒否")
        if problems:
            req._decide(RequestStatus.REJECTED, "; ".join(problems))
            self._audit.append(
                actor=owner, action="write_rejected", result="rejected", task_id=req.task_id,
                inputs_ref=[req.region, request_id], decision_rationale=req.reason,
            )
            return req
        self._apply(owner, req.region, req.change, req.expected_version, req.rationale, req.evidence, req.task_id)
        req._decide(RequestStatus.ACCEPTED)
        return req

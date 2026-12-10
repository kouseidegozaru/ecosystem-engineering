"""Knowledge / Memory層：エピソード・意味・手続きの3層記憶、忘却、矛盾解決。

対応章：設計書 4.3（3層の記憶・記憶エントリのスキーマ・忘却の設計・矛盾時の優先順位・壊れる場所）。

* 各記憶は valid_until（必須）と confidence を持つ。期限切れは stale（検索の既定対象から除外）。
* 90日未使用で confidence×0.8、180日未使用で archive。エピソードは90日で archive（要約化）。
* 意味記憶は検証ID（verified_by）なしでは書けない（記憶の汚染防止）。
* 手続き記憶は人間／評価の承認で初めて active。外部由来のものは昇格禁止（指示注入対策）。
* 矛盾は ``resolve_conflict`` の優先順位（4.3.4）で解決し、決まらなければ disputed にして人間へ。
* 物理削除は人間承認のみ。汚染が見つかれば由来をたどって派生記憶を一括隔離できる。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Callable, Iterable, Sequence

from .errors import MemoryRejected, PermissionDenied
from .governance import is_human
from .runtime import DAY, Clock, IdGenerator


class Layer(str, Enum):
    EPISODIC = "episodic"
    SEMANTIC = "semantic"
    PROCEDURAL = "procedural"


class MemStatus(str, Enum):
    ACTIVE = "active"
    DISPUTED = "disputed"
    STALE = "stale"
    QUARANTINED = "quarantined"
    ARCHIVED = "archived"
    PROPOSED = "proposed"  # 手続き記憶：承認待ち
    UNDER_REVIEW = "under_review"  # 手続き記憶：成績低下


# 検証強度（4.3.4 の4）
VERIFY_SELF, VERIFY_OTHER_AGENT, VERIFY_MECHANICAL = 1, 2, 3

EPISODIC_RETENTION_DAYS = 90
UNUSED_DECAY_DAYS = 90
UNUSED_ARCHIVE_DAYS = 180
REVERIFY_LEAD_DAYS = 14


@dataclass
class MemoryEntry:
    memory_id: str
    layer: Layer
    content: str
    valid_until: float  # 必須
    subject: str = ""  # 矛盾判定のキー（例 "AquaPure X:warranty"）
    confidence: float = 0.5
    valid_from: float = 0.0
    status: MemStatus = MemStatus.ACTIVE
    created_by: str = ""
    verified_by: str | None = None
    sources: tuple[str, ...] = ()
    from_episodes: tuple[str, ...] = ()
    derived_from: tuple[str, ...] = ()  # 由来の記憶ID（汚染時の一括隔離用）
    supersedes: str | None = None
    human_confirmed: bool = False
    verification_strength: int = VERIFY_SELF
    primary_source: bool = False
    observed_at: float = 0.0
    external_origin: bool = False
    approved_by: str | None = None
    last_used_at: float = 0.0
    last_decay_at: float = 0.0
    use_count: int = 0
    created_at: float = 0.0

    @property
    def independent_sources(self) -> int:
        return len(set(self.sources))


@dataclass(frozen=True)
class Resolution:
    winner: MemoryEntry | None
    rule: str  # 決め手になった規則名。決まらなければ "unresolved"
    disputed: tuple[MemoryEntry, ...] = ()


def _rules(now: float) -> list[tuple[str, Callable[[MemoryEntry], float]]]:
    """4.3.4 の優先順位（上から順）。6（新しさ）を2〜5より上にしない。"""
    return [
        ("human_confirmed", lambda e: 1.0 if e.human_confirmed else 0.0),
        ("within_validity", lambda e: 1.0 if e.valid_until >= now else 0.0),
        ("independent_sources", lambda e: float(e.independent_sources)),
        ("verification_strength", lambda e: float(e.verification_strength)),
        ("primary_source", lambda e: 1.0 if e.primary_source else 0.0),
        ("newer_observation", lambda e: e.observed_at),
        ("confidence", lambda e: e.confidence),
    ]


def resolve_conflict(entries: Sequence[MemoryEntry], now: float) -> Resolution:
    """同じ対象に食い違う記憶があるとき、優先順位を上から順に適用する。多数決は使わない。"""
    if not entries:
        return Resolution(None, "empty")
    if len({e.content for e in entries}) == 1:  # 食い違いなし
        return Resolution(max(entries, key=lambda e: e.confidence), "no_conflict")
    remaining = list(entries)
    for name, key in _rules(now):
        best = max(key(e) for e in remaining)
        top = [e for e in remaining if key(e) == best]
        if len(top) < len(remaining) and len({e.content for e in top}) == 1:
            return Resolution(top[0], name)
        remaining = top
        if len(remaining) == 1:
            return Resolution(remaining[0], name)
    # 決まらない：どちらも採用せず disputed → 人間へ（8.2）
    return Resolution(None, "unresolved", tuple(remaining))


class MemoryStore:
    """3層記憶ストア。書込み主体は記憶エージェント（所有者）だけ。"""

    def __init__(self, clock: Clock, ids: IdGenerator) -> None:
        self._clock = clock
        self._ids = ids
        self._entries: dict[str, MemoryEntry] = {}

    # --- 書込み ---------------------------------------------------------------
    def add_episode(self, content: str, *, created_by: str, subject: str = "", sources: Iterable[str] = ()) -> MemoryEntry:
        now = self._clock.now()
        return self._put(MemoryEntry(
            memory_id=self._ids.next("m"), layer=Layer.EPISODIC, content=content, subject=subject,
            valid_until=now + EPISODIC_RETENTION_DAYS * DAY, valid_from=now, created_by=created_by,
            sources=tuple(sources), confidence=1.0, created_at=now, last_used_at=now, last_decay_at=now,
        ))

    def add_semantic(
        self, content: str, *, subject: str, created_by: str, verified_by: str | None, valid_until: float,
        confidence: float, sources: Sequence[str], verification_strength: int = VERIFY_OTHER_AGENT,
        primary_source: bool = False, observed_at: float | None = None, from_episodes: Sequence[str] = (),
        derived_from: Sequence[str] = (),
    ) -> MemoryEntry:
        """意味記憶。検証ID（verified_by）がなければ拒否（検証済みのみ昇格）。"""
        if not verified_by:
            raise MemoryRejected("検証IDのない意味記憶への書込み要求は拒否する")
        if not sources:
            raise MemoryRejected("出典のない意味記憶は作れない")
        now = self._clock.now()
        if valid_until <= now:
            raise MemoryRejected("valid_until が過去。期限のない／切れた記憶は作れない")
        return self._put(MemoryEntry(
            memory_id=self._ids.next("m"), layer=Layer.SEMANTIC, content=content, subject=subject,
            valid_until=valid_until, valid_from=now, confidence=confidence, created_by=created_by,
            verified_by=verified_by, sources=tuple(sources), from_episodes=tuple(from_episodes),
            derived_from=tuple(derived_from), verification_strength=verification_strength,
            primary_source=primary_source, observed_at=observed_at if observed_at is not None else now,
            created_at=now, last_used_at=now, last_decay_at=now,
        ))

    def propose_procedure(self, content: str, *, subject: str, created_by: str, from_episodes: Sequence[str] = (),
                          external_origin: bool = False, valid_days: int = 365) -> MemoryEntry:
        """手続き記憶は提案として登録する（承認されるまで active にならない）。"""
        if external_origin:
            raise MemoryRejected("外部由来のデータは手続き記憶へ昇格できない（指示注入対策）")
        now = self._clock.now()
        return self._put(MemoryEntry(
            memory_id=self._ids.next("m"), layer=Layer.PROCEDURAL, content=content, subject=subject,
            valid_until=now + valid_days * DAY, valid_from=now, status=MemStatus.PROPOSED,
            created_by=created_by, from_episodes=tuple(from_episodes), confidence=0.5,
            created_at=now, last_used_at=now, last_decay_at=now,
        ))

    def approve_procedure(self, memory_id: str, approver: str) -> MemoryEntry:
        e = self._entries[memory_id]
        if e.layer is not Layer.PROCEDURAL or e.status is not MemStatus.PROPOSED:
            raise MemoryRejected("承認待ちの手続き記憶ではない")
        if not is_human(approver):
            raise PermissionDenied("手続き記憶の昇格は人間（または評価）の承認が必要")
        e.status, e.approved_by = MemStatus.ACTIVE, approver
        return e

    def _put(self, e: MemoryEntry) -> MemoryEntry:
        self._entries[e.memory_id] = e
        return e

    # --- 検索 ---------------------------------------------------------------
    def get(self, memory_id: str) -> MemoryEntry:
        return self._entries[memory_id]

    def all(self) -> list[MemoryEntry]:
        return list(self._entries.values())

    def search(self, *, subject: str | None = None, layer: Layer | None = None,
               include_stale: bool = False) -> list[MemoryEntry]:
        """既定では active のみ（stale/archived/quarantined/disputed/proposed は除外）。"""
        now = self._clock.now()
        hits = []
        for e in self._entries.values():
            if layer is not None and e.layer is not layer:
                continue
            if subject is not None and e.subject != subject:
                continue
            if e.status is MemStatus.ACTIVE and e.valid_until >= now:
                hits.append(e)
            elif include_stale and e.status is MemStatus.STALE:
                hits.append(e)
        for e in hits:
            e.use_count += 1
            e.last_used_at = now
        return sorted(hits, key=lambda e: (-e.confidence, e.memory_id))

    # --- 忘却（4.3.3） --------------------------------------------------------------
    def sweep(self) -> dict[str, list[str]]:
        """期限切れ→stale、未使用の減衰、古いものは archive。忘却は欠陥ではなく機能。"""
        now = self._clock.now()
        report: dict[str, list[str]] = {"stale": [], "decayed": [], "archived": []}
        for e in self._entries.values():
            if e.status in (MemStatus.ARCHIVED, MemStatus.QUARANTINED):
                continue
            idle = (now - e.last_used_at) / DAY
            if e.layer is Layer.EPISODIC and now > e.valid_until:
                e.status, e.content = MemStatus.ARCHIVED, e.content[:60] + "…（要約）"
                report["archived"].append(e.memory_id)
                continue
            if idle >= UNUSED_ARCHIVE_DAYS:
                e.status = MemStatus.ARCHIVED
                report["archived"].append(e.memory_id)
                continue
            if e.status is MemStatus.ACTIVE and now > e.valid_until:
                e.status = MemStatus.STALE
                report["stale"].append(e.memory_id)
            if idle >= UNUSED_DECAY_DAYS and (now - e.last_decay_at) / DAY >= UNUSED_DECAY_DAYS:
                e.confidence *= 0.8
                e.last_decay_at = now
                report["decayed"].append(e.memory_id)
        return report

    def reverification_queue(self) -> list[MemoryEntry]:
        """有効期限の14日前に再検証キューへ。"""
        now = self._clock.now()
        return [e for e in self._entries.values()
                if e.layer is Layer.SEMANTIC and e.status is MemStatus.ACTIVE
                and 0 <= e.valid_until - now <= REVERIFY_LEAD_DAYS * DAY]

    def delete(self, memory_id: str, approver: str) -> None:
        """意味記憶の物理削除は人間承認のみ。通常は archive。"""
        e = self._entries[memory_id]
        if e.layer is Layer.SEMANTIC and not is_human(approver):
            raise PermissionDenied("意味記憶の物理削除は人間承認が必要。通常は archive")
        del self._entries[memory_id]

    # --- 矛盾・汚染 -----------------------------------------------------------------
    def resolve(self, subject: str) -> Resolution:
        """同一subjectの記憶の食い違いを解決する。敗者は archived（supersedes 記録）、
        決まらなければ全て disputed にして人間へ。"""
        now = self._clock.now()
        cands = [e for e in self._entries.values()
                 if e.subject == subject and e.layer is Layer.SEMANTIC
                 and e.status in (MemStatus.ACTIVE, MemStatus.STALE, MemStatus.DISPUTED)]
        res = resolve_conflict(cands, now)
        if res.winner is not None:
            for e in cands:
                if e is not res.winner and e.content != res.winner.content:
                    e.status = MemStatus.ARCHIVED
                    res.winner.supersedes = res.winner.supersedes or e.memory_id
            if res.winner.status is MemStatus.DISPUTED:
                res.winner.status = MemStatus.ACTIVE
        else:
            for e in res.disputed:
                e.status = MemStatus.DISPUTED
        return res

    def quarantine(self, memory_id: str) -> list[str]:
        """汚染された記憶と、由来をたどった派生記憶を一括隔離する。"""
        hit, frontier = [], [memory_id]
        while frontier:
            cur = frontier.pop()
            e = self._entries.get(cur)
            if e is None or e.status is MemStatus.QUARANTINED:
                continue
            e.status = MemStatus.QUARANTINED
            hit.append(cur)
            frontier.extend(x.memory_id for x in self._entries.values() if cur in x.derived_from)
        return hit

    def quarantine_by_episode(self, episode_id: str) -> list[str]:
        out: list[str] = []
        for e in list(self._entries.values()):
            if episode_id in e.from_episodes:
                out.extend(self.quarantine(e.memory_id))
        return out

"""通信メッセージ：Command / Event / Query の3種と共通項目。

対応章：設計書 5.1（3種類のメッセージ）、5.2（共通項目）、5.3（スキーマ例）。

* Command … 未来の要求。idempotency_key と deadline が必須（無期限は禁止）。
* Event   … 過去の事実の通知。送信者は誰が反応するか知らない。
* Query   … 現在の参照。副作用なし。
共通：task_id・sender・intent・rationale/evidence・version(schema＋state_version)・
correlation_id/causation_id・hop_count・approval_ref。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any, ClassVar, Mapping

from .errors import SchemaViolation

SCHEMA_VERSION = "v1"
MAX_RETRIES_CAP = 3  # 5.4：一時的エラーの再試行上限


class Priority(IntEnum):
    LOW = 0
    NORMAL = 1
    HIGH = 2
    URGENT = 3


@dataclass(frozen=True)
class Envelope:
    """メッセージの封筒（中身を含まない）。

    Supervisorが見られるのはこれだけ。payload・rationale・evidence を持たないので、
    監督者は構造上、内容の正解判断ができない（8.1）。
    """

    message_id: str
    kind: str
    task_id: str
    sender_id: str
    recipient: str | None
    intent: str
    hop_count: int
    priority: Priority
    deadline: float | None


@dataclass(frozen=True, kw_only=True)
class Message:
    message_id: str
    task_id: str
    sender: str  # "agent_id@version"
    intent: str
    rationale: str
    evidence: tuple[str, ...]
    state_version: int = 0
    schema_version: str = SCHEMA_VERSION
    correlation_id: str = ""
    causation_id: str | None = None
    hop_count: int = 0
    recipient: str | None = None  # agent_id または role。None の場合は intent で振り分け
    priority: Priority = Priority.NORMAL
    payload: Mapping[str, Any] = field(default_factory=dict)
    approval_ref: str | None = None
    classification: str = "internal"
    created_at: float = 0.0

    kind: ClassVar[str] = "message"

    def __post_init__(self) -> None:
        for name in ("message_id", "task_id", "sender", "intent", "rationale"):
            if not getattr(self, name):
                raise SchemaViolation(f"{self.kind}: {name} は必須")
        if not self.evidence:
            raise SchemaViolation(f"{self.kind}: evidence（根拠）は必須。根拠なき依頼は拒否できる")
        if self.hop_count < 0:
            raise SchemaViolation("hop_count は0以上")

    @property
    def sender_id(self) -> str:
        return self.sender.split("@", 1)[0]

    def envelope(self, recipient: str | None = None) -> Envelope:
        return Envelope(
            message_id=self.message_id,
            kind=self.kind,
            task_id=self.task_id,
            sender_id=self.sender_id,
            recipient=recipient if recipient is not None else self.recipient,
            intent=self.intent,
            hop_count=self.hop_count,
            priority=self.priority,
            deadline=getattr(self, "deadline", None),
        )


@dataclass(frozen=True, kw_only=True)
class Command(Message):
    """「これをやってほしい」。受理／拒否／完了／失敗の応答義務あり。"""

    idempotency_key: str = ""
    deadline: float | None = None
    max_retries: int = MAX_RETRIES_CAP

    kind: ClassVar[str] = "command"

    def __post_init__(self) -> None:
        super().__post_init__()
        if not self.idempotency_key:
            raise SchemaViolation("command: idempotency_key は必須")
        if self.deadline is None:
            raise SchemaViolation("command: deadline は必須（無期限は禁止）")
        if not 0 <= self.max_retries <= MAX_RETRIES_CAP:
            raise SchemaViolation(f"command: max_retries は0〜{MAX_RETRIES_CAP}")


@dataclass(frozen=True, kw_only=True)
class Event(Message):
    """「これが起きた」。過去形の事実の通知。"""

    kind: ClassVar[str] = "event"


@dataclass(frozen=True, kw_only=True)
class Query(Message):
    """「これを教えて」。副作用なし。応答は読み取りのみ。"""

    kind: ClassVar[str] = "query"

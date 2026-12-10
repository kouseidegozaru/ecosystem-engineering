"""外部アクションのモック。実際には何も送信しない。

対応章：設計書 5.4（外部側にも冪等キーを渡す）、14（実際のメール送信はせず「送信したことにする」）。
"""
from __future__ import annotations

from typing import Any


class MockMailer:
    """送信したことにするだけのモックメーラー。ネットワークアクセスは一切しない。"""

    def __init__(self) -> None:
        self.outbox: list[dict[str, Any]] = []
        self._keys: set[str] = set()

    def send(self, *, content: str, idempotency_key: str, to: str = "", subject: str = "") -> dict[str, Any]:
        if idempotency_key in self._keys:  # 外部側の冪等性（二重送信の最後の砦）
            return {"status": "duplicate_ignored", "idempotency_key": idempotency_key}
        self._keys.add(idempotency_key)
        mail = {"to": to, "subject": subject, "body": content, "idempotency_key": idempotency_key}
        self.outbox.append(mail)
        return {"status": "sent(mock)", "message_no": len(self.outbox)}

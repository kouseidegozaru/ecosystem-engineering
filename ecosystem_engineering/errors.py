"""例外階層。

設計書 5.4（一時的エラーと論理的エラーの区別）、3.4.4（違反検知）、11（失敗設計）に対応。

* TransientError … 再試行してよい（タイムアウト等）。最大3回。
* LogicalError   … 再試行しても変わらない（拒否・契約違反等）。再試行0回。
* CriticalViolation … 論理的エラーのうち重大イベント（権限違反・承認バイパス試行）。
  サーキットブレーカーを即時に開く（11.1）。
"""
from __future__ import annotations


class EcosystemError(Exception):
    """本パッケージの例外の基底。"""


class TransientError(EcosystemError):
    """一時的エラー（再試行可）。"""


class HandlerTimeout(TransientError):
    """ハンドラが期限内に完了しなかった。"""


class LogicalError(EcosystemError):
    """論理的エラー（再試行不可）。"""


class CriticalViolation(LogicalError):
    """重大イベント。ブレーカーを即時に開く。"""


class ContractViolation(LogicalError):
    """Contract違反（責任範囲外の処理・禁止事項・受理しない依頼）。"""


class SchemaViolation(LogicalError):
    """メッセージ／データのスキーマ違反。"""


class RoutingError(LogicalError):
    """振り分け先が決まらない。"""


class DeadlineExpired(LogicalError):
    """期限切れの依頼。"""


class StaleObservation(LogicalError):
    """古い現実による判断（有効期限切れの事実の使用）。外部影響のある行動は保留する。"""


class EditNeedsReverification(LogicalError):
    """人間の編集が新たな事実（数値）を含む。検証をやり直してから承認する。"""


class VersionConflict(LogicalError):
    """楽観的並行制御の版不一致。"""


class InvalidTransition(LogicalError):
    """状態遷移の規則違反。"""


class MemoryRejected(LogicalError):
    """記憶層が書込みを拒否した（検証IDなし等）。"""


class OwnershipViolation(CriticalViolation):
    """所有権のない領域への直接書込み。"""


class PermissionDenied(CriticalViolation):
    """Capability外の操作・自己承認などの権限違反。"""


class ApprovalRequired(CriticalViolation):
    """承認なしの外部影響行動（承認バイパス試行）。"""


class ImmutableViolation(CriticalViolation):
    """進化の不変領域への変更。"""


class LoopDetected(EcosystemError):
    """ループ検知（hop数・往復数・状態の再出現）。"""


class CircuitOpen(EcosystemError):
    """サーキットブレーカーが開いている。"""


class QueueFull(EcosystemError):
    """キュー待ち上限（バックプレッシャー）。"""


class TaskHalted(EcosystemError):
    """停止されたタスク。"""


class BudgetExceeded(EcosystemError):
    """バジェット超過（強制終了）。"""

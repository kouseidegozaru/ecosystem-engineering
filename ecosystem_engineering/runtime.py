"""共通ランタイム：時計とID採番。

設計書 11.4（ログによる説明可能性・リプレイ）に対応。時計とIDを注入可能にし、
同じ入力から同じ経路・同じログを再現できるようにする（テストも決定的になる）。
"""
from __future__ import annotations

import time
from collections import defaultdict
from datetime import datetime, timezone

DAY = 86_400.0
EPOCH0 = datetime(2026, 12, 10, 9, 0, 0, tzinfo=timezone.utc).timestamp()


def iso(ts: float) -> str:
    """UNIX秒 → ISO8601(UTC)。"""
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def day(n: float) -> float:
    """EPOCH0 から n 日後の時刻（負なら過去）。コーパス等の固定データ用。"""
    return EPOCH0 + n * DAY


class Clock:
    """時計インターフェース。"""

    def now(self) -> float:
        raise NotImplementedError

    def advance(self, seconds: float) -> None:
        raise NotImplementedError


class ManualClock(Clock):
    """手動で進める論理時計（既定。決定的）。"""

    def __init__(self, start: float = EPOCH0) -> None:
        self._t = float(start)

    def now(self) -> float:
        return self._t

    def advance(self, seconds: float) -> None:
        if seconds < 0:
            raise ValueError("時間は巻き戻せない")
        self._t += seconds


class SystemClock(Clock):
    """実時間の時計。"""

    def now(self) -> float:
        return time.time()

    def advance(self, seconds: float) -> None:
        time.sleep(max(0.0, seconds))


class IdGenerator:
    """接頭辞ごとの連番ID（msg-1, t-1, ap-1 ...）。"""

    def __init__(self) -> None:
        self._counters: dict[str, int] = defaultdict(int)

    def next(self, prefix: str) -> str:
        self._counters[prefix] += 1
        return f"{prefix}-{self._counters[prefix]}"

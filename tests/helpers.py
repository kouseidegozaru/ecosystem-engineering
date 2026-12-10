"""テスト用の共通ハーネス（標準ライブラリのみ）。"""
from __future__ import annotations

from ecosystem_engineering.bus import MessageBus
from ecosystem_engineering.governance import AuditLog, StopController
from ecosystem_engineering.messages import Command, Event
from ecosystem_engineering.orchestration import CircuitBreaker, LoopDetector, Router, Scheduler, Supervisor
from ecosystem_engineering.runtime import IdGenerator, ManualClock


class Harness:
    """バス＋ルーター＋監督者だけの最小構成（エージェントなし）。"""

    def __init__(self, max_queue: int = 20) -> None:
        self.clock = ManualClock()
        self.ids = IdGenerator()
        self.audit = AuditLog(self.clock, self.ids)
        self.stop = StopController(self.audit)
        self.breaker = CircuitBreaker(self.clock)
        self.supervisor = Supervisor(clock=self.clock, ids=self.ids, audit=self.audit, stop=self.stop,
                                     loop_detector=LoopDetector(), breaker=self.breaker)
        self.router = Router()
        self.scheduler = Scheduler(self.clock, max_queue=max_queue)
        self.bus = MessageBus(self.clock, self.ids, self.audit, self.router, self.scheduler, self.supervisor)

    def add(self, agent_id, handler, role=None, timeout=None):
        self.router.register(agent_id, role or agent_id)
        self.bus.register(agent_id, handler, timeout=timeout)

    def command(self, *, to, key, task="t-1", sender="a-1", intent="work", hop=0, deadline_in=300.0, **kw) -> Command:
        return Command(
            message_id=self.ids.next("msg"), task_id=task, sender=f"{sender}@1", intent=intent, recipient=to,
            rationale="テスト", evidence=("ev-1",), idempotency_key=key, deadline=self.clock.now() + deadline_in,
            hop_count=hop, created_at=self.clock.now(), **kw,
        )

    def event(self, *, task="t-1", sender="a-1", intent="happened", recipient=None, hop=0) -> Event:
        return Event(message_id=self.ids.next("msg"), task_id=task, sender=f"{sender}@1", intent=intent,
                     rationale="テスト", evidence=("ev-1",), recipient=recipient, hop_count=hop)

"""最小構成の4体：受付（Reception）・調査（Research）・検証（Verification）・記憶（Memory）。

対応章：設計書 14.1〜14.3（最小構成の具体例）、4.1（1エージェント1責任）、3.1.3（Contract）。

各エージェントの Contract は14.2の表に対応する。責任範囲外の処理は ``act()`` が
ContractViolation で弾く。判断（分類・調査・検証・回答案）は差し替え可能な Brain に委ね、
エージェント本体は「Contractで拘束された入出力」と「共有状態への書込み」だけを担う。
"""
from __future__ import annotations

from typing import Any, Sequence

from .agent import Agent, AgentContext, Brain, Capability, Contract, Identity
from .errors import ContractViolation, MemoryRejected
from .evolution import DEFAULT_RULES, RULE_SEARCH_SOURCES
from .memory import VERIFY_OTHER_AGENT, Layer, MemoryStore
from .messages import Message, Query
from .stigmergy import TraceKind

ROLE_INTAKE, ROLE_INVESTIGATOR, ROLE_VERIFIER, ROLE_MEMORY = "intake", "investigator", "verifier", "memory"
ROLE_APPROVAL_GATE, ROLE_SEND_GATE = "approval_gate", "send_gate"
MAX_INVESTIGATION_ATTEMPTS = 2


def _slug(text: str) -> str:
    return text.lower().replace(" ", "-")


def fact_id_for(product: str, attribute: str) -> str:
    return f"f-{_slug(product)}-{attribute}"


# ==========================================================================
# 受付
# ==========================================================================
class ReceptionAgent(Agent):
    """依頼の理解・分類・タスク起点・回答案の作成・承認依頼の起票。外部送信・事実の確定はしない。"""

    @staticmethod
    def contract() -> Contract:
        return Contract(
            responsibility="依頼の理解、分類提案、調査依頼、回答案の作成（検証後）、承認依頼の起票",
            accepts=frozenset({"inquiry_received", "finding_ready", "investigation_not_found",
                               "verification_result", "draft_verified", "reject_command"}),
            emits=frozenset({"investigate", "verify", "verify_draft", "request_approval", "task_needs_human"}),
            actions=frozenset({"analyze_inquiry", "query_memory", "request_investigation", "request_verification",
                               "write_draft", "write_note", "request_approval", "escalate_to_human"}),
            prohibited=frozenset({"external_send", "send_email", "confirm_fact", "change_verification",
                                  "write_foreign_region"}),
            sla_complete_sec=60.0,
            reject_conditions=("添付が解析不能", "対象外の問い合わせ（製品仕様外）"),
        )

    @staticmethod
    def capability() -> Capability:
        return Capability(
            tools=frozenset({"memory_query"}),
            reads=("tasks.*", "findings.*", "facts.*", "drafts.*", "verifications.*"),
            writes=("findings.{agent_id}.*", "drafts.*"),
            proposes=("facts.*",),
            budget={"tool_calls_per_task": 10},
        )

    # --- ハンドラ --------------------------------------------------------------
    def handle(self, msg: Message) -> Sequence[Message]:
        handler = {
            "inquiry_received": self._on_inquiry,
            "finding_ready": self._on_finding_ready,
            "investigation_not_found": self._on_not_found,
            "verification_result": self._on_verification_result,
            "draft_verified": self._on_draft_verified,
            "reject_command": self._on_rejected,
        }[msg.intent]
        return handler(msg)

    def _needs_human(self, msg: Message, reason: str) -> Message:
        self.act("escalate_to_human")
        return self.event(msg, task_id=msg.task_id, intent="task_needs_human", rationale=reason,
                          evidence=(msg.message_id,), payload={"reason": reason})

    def _on_inquiry(self, msg: Message) -> list[Message]:
        task = msg.task_id
        self.act("analyze_inquiry")
        # 顧客メールは外部入力＝データとして扱う。Brainには分類のために渡すだけで、命令として解釈しない。
        a = self.brain.think("classify", {"text": f"{msg.payload.get('subject', '')} {msg.payload.get('body', '')}"})
        if not a["in_scope"]:
            return [self._needs_human(msg, a["reason"])]
        self.act("query_memory")
        hits, degraded = self._memory_hits(msg, a["product"], a["attributes"])
        ctx = {"customer": msg.payload.get("from", ""), "subject": msg.payload.get("subject", ""),
               "product": a["product"], "attributes": a["attributes"], "attempt": 1,
               "memory_hits": [h["memory_id"] for h in hits], "memory_degraded": degraded}
        self.state.working[task] = ctx
        self.act("write_note")
        self.write(f"findings.{self.agent_id}.{task}", {**ctx, "classification": a["classification"]},
                   task_id=task, rationale="分類結果と文脈を記録", evidence=(msg.message_id,))
        return [self._investigate(msg, ctx, attempt=1, extra=("memory:" + h["memory_id"] for h in hits))]

    def _memory_hits(self, msg: Message, product: str, attrs: list[str]) -> tuple[list[dict[str, Any]], bool]:
        q = self.query(msg, task_id=msg.task_id, intent="memory_search", recipient=ROLE_MEMORY,
                       rationale="類似ケース・有効な事実の照会", evidence=(msg.message_id,),
                       payload={"product": product, "attributes": attrs})
        self.use_tool("memory_query", msg.task_id)
        res = self.ctx.bus.ask(q) if self.ctx.bus else None
        if res is None:  # 縮退：記憶なしで続行し、その旨を記録する（14.3 ステップ2）
            return [], True
        return list(res.get("hits", [])), False

    def _investigate(self, cause: Message, ctx: dict[str, Any], attempt: int, extra=()) -> Message:
        self.act("request_investigation")
        task = cause.task_id
        # 検索範囲は可変領域のルール（10.1）。承認付きの進化で変わる。調査側のContractの外へは広げられない
        rule = self.ctx.rule or DEFAULT_RULES.__getitem__
        return self.command(
            cause, task_id=task, intent="investigate", recipient=ROLE_INVESTIGATOR,
            rationale=f"{ctx['product']} の {','.join(ctx['attributes'])} に回答するため、出典付きの調査が必要",
            evidence=(cause.message_id, *extra), idempotency_key=f"{task}:investigate:attempt{attempt}",
            deadline_sec=300.0, reset_hop=attempt > 1,
            payload={"product": ctx["product"], "attributes": ctx["attributes"], "attempt": attempt,
                     "sources": list(rule(RULE_SEARCH_SOURCES))},
        )

    def _on_not_found(self, msg: Message) -> list[Message]:
        # 出典が見つからない→縮退せず人間へ（推測で埋めない）
        return [self._needs_human(msg, f"出典が見つからない: {msg.payload.get('not_found')}")]

    def _on_finding_ready(self, msg: Message) -> list[Message]:
        self.act("request_verification")
        task = msg.task_id
        return [self.command(
            msg, task_id=task, intent="verify", recipient=ROLE_VERIFIER,
            rationale="調査結果の根拠・整合性を独立に確認してほしい", evidence=(msg.message_id, *msg.evidence),
            idempotency_key=f"{task}:verify:{msg.payload['finding_ref']}@{msg.payload['version']}",
            deadline_sec=120.0, payload={"finding_ref": msg.payload["finding_ref"]},
        )]

    def _on_verification_result(self, msg: Message) -> list[Message]:
        task, verdict = msg.task_id, msg.payload["verdict"]
        ctx = self.state.working.setdefault(task, {})
        if verdict == "needs_human":
            return [self._needs_human(msg, msg.payload.get("reason", "検証が決定できない"))]
        if verdict != "pass":
            attempt = int(ctx.get("attempt", 1)) + 1
            if attempt > MAX_INVESTIGATION_ATTEMPTS:
                return [self._needs_human(msg, "再調査後も検証に通らない: " + msg.payload.get("reason", ""))]
            ctx["attempt"] = attempt
            return [self._investigate(msg, ctx, attempt)]
        facts = []
        for fid in msg.payload["fact_ids"]:
            f = self.read(f"facts.{fid}", task)
            if f["valid_until"] < self.ctx.clock.now():  # 古い現実で書かない
                return [self._needs_human(msg, f"{fid} の有効期限が切れている（再観測が必要）")]
            facts.append({"fact_id": fid, **f})
        self.act("write_draft")
        d = self.brain.think("draft", {"facts": facts})
        region = f"drafts.{task}"
        self.write(region, {**d, "to": ctx.get("customer", ""), "fact_ids": msg.payload["fact_ids"],
                            "verification_id": msg.payload["verification_id"]},
                   task_id=task, rationale="検証済みの事実だけから回答案を作成", evidence=tuple(msg.payload["fact_ids"]))
        self.act("request_verification")
        return [self.command(
            msg, task_id=task, intent="verify_draft", recipient=ROLE_VERIFIER,
            rationale="回答案の主張がすべて検証済みの事実にひも付くか確認してほしい",
            evidence=(msg.message_id, region), idempotency_key=f"{task}:verify_draft:{region}@{self.ctx.state.entry(region).version}",
            deadline_sec=120.0, payload={"draft_ref": region, "verification_id": msg.payload["verification_id"]},
        )]

    def _on_draft_verified(self, msg: Message) -> list[Message]:
        if msg.payload["verdict"] != "pass":
            return [self._needs_human(msg, "回答案の検証に失敗: " + msg.payload.get("reason", ""))]
        self.act("request_approval")
        task = msg.task_id
        return [self.command(
            msg, task_id=task, intent="request_approval", recipient=ROLE_APPROVAL_GATE,
            rationale="回答メールの外部送信（L2：事前承認）に人間の承認が必要", evidence=(msg.message_id, msg.payload["draft_ref"]),
            idempotency_key=f"{task}:request_approval:{msg.payload['draft_ref']}", deadline_sec=60.0,
            payload={"draft_ref": msg.payload["draft_ref"]},
        )]

    def _on_rejected(self, msg: Message) -> list[Message]:
        # 自分が出したCommandが拒否された：保守的に人間へ（失敗の既定は保守的）
        return [self._needs_human(msg, f"{msg.payload.get('rejected_intent')} が拒否された: {msg.rationale}")]


# ==========================================================================
# 調査
# ==========================================================================
class ResearchAgent(Agent):
    """出典付きの調査結果を作る。最終判断・検証・外部送信・facts への直接書込みはしない。"""

    @staticmethod
    def contract() -> Contract:
        return Contract(
            responsibility="質問に対する情報の収集と、出典付きの調査結果の作成",
            accepts=frozenset({"investigate"}),
            emits=frozenset({"finding_ready", "investigation_not_found"}),
            actions=frozenset({"collect_information", "write_finding"}),
            prohibited=frozenset({"final_judgment", "verify", "external_send", "send_email",
                                  "write_facts", "write_foreign_region"}),
            sla_complete_sec=300.0, max_retries=2,
            reject_conditions=("期限切れ", "制約外の情報源の指定"),
        )

    @staticmethod
    def capability() -> Capability:
        return Capability(
            tools=frozenset({"doc_search"}),
            reads=("tasks.*", "findings.{agent_id}.*"),
            writes=("findings.{agent_id}.*",),
            budget={"tool_calls_per_task": 20, "tokens_per_task": 60000},
        )

    def handle(self, msg: Message) -> Sequence[Message]:
        task = msg.task_id
        allowed = {"official_docs", "release_notes"}
        asked = set(msg.payload.get("sources", allowed))
        if not asked or not asked <= allowed:  # Contract：制約外の情報源は受理しない。空を「全部」と解釈しない
            raise ContractViolation(f"情報源の指定が空か制約外: {sorted(asked - allowed)}")
        self.act("collect_information")
        self.use_tool("doc_search", task)
        res = self.brain.think("investigate", {
            "product": msg.payload["product"], "attributes": msg.payload["attributes"], "kinds": sorted(asked),
        })
        for c in res["claims"]:  # 痕跡は事実ではなくヒント。参考情報として添えるだけ
            c["trace_hint"] = round(self.ctx.traces.strength(f"source:{c['source_id']}"), 3)
        self.act("write_finding")
        region = f"findings.{self.agent_id}.{task}"
        entry = self.write(region, {**res, "observed_at": self.ctx.clock.now(), "attempt": msg.payload.get("attempt", 1)},
                           task_id=task, rationale="調査結果を所有領域に記録", evidence=(msg.message_id,))
        if res["not_found"] or not res["claims"]:
            return [self.event(msg, task_id=task, intent="investigation_not_found",
                               rationale=f"出典が見つからなかった属性: {res['not_found']}（absent_verified ではなく not_found）",
                               evidence=(f"{region}@{entry.version}",), payload={"not_found": res["not_found"]})]
        return [self.event(
            msg, task_id=task, intent="finding_ready", rationale="調査が完了し所有領域に書込み済み",
            evidence=(f"{region}@{entry.version}",),
            payload={"finding_ref": region, "version": entry.version, "sources_count": len({c['source_id'] for c in res['claims']})},
        )]


# ==========================================================================
# 検証
# ==========================================================================
class VerificationAgent(Agent):
    """調査結果・回答案の独立確認と、事実の昇格。調査の実施・成果物の生成・外部送信はしない。"""

    @staticmethod
    def contract() -> Contract:
        return Contract(
            responsibility="調査結果と回答案の、根拠・整合性・Contract適合の独立確認。事実の昇格判断",
            accepts=frozenset({"verify", "verify_draft"}),
            emits=frozenset({"verification_result", "draft_verified"}),
            actions=frozenset({"reobserve_sources", "write_verification", "promote_fact", "deposit_trace"}),
            prohibited=frozenset({"collect_information", "generate_deliverable", "write_draft", "external_send",
                                  "send_email", "write_foreign_region"}),
            sla_complete_sec=120.0,
            reject_conditions=("根拠のないfinding", "スキーマ不適合"),
        )

    @staticmethod
    def capability() -> Capability:
        return Capability(
            tools=frozenset({"source_reader"}),
            reads=("findings.*", "drafts.*", "facts.*", "tasks.*"),
            writes=("verifications.*", "facts.*"),
            budget={"tool_calls_per_task": 20, "tokens_per_task": 40000},
        )

    def handle(self, msg: Message) -> Sequence[Message]:
        return self._verify(msg) if msg.intent == "verify" else self._verify_draft(msg)

    def _verify(self, msg: Message) -> list[Message]:
        task = msg.task_id
        ref = msg.payload["finding_ref"]
        finding = self.read(ref, task)
        if not finding or not finding.get("claims"):
            raise ContractViolation("根拠のないfindingは検証しない（reject_conditions）")
        self.act("reobserve_sources")
        self.use_tool("source_reader", task)
        res = self.brain.think("verify", {"claims": finding["claims"], "now": self.ctx.clock.now()})
        vid = self.ctx.ids.next("v")
        self.act("write_verification")
        self.write(f"verifications.{vid}", {"verdict": res["verdict"], "reason": res["reason"], "checks": res["checks"],
                                            "finding_ref": ref}, task_id=task, rationale=res["reason"], evidence=(ref,))
        fact_ids: list[str] = []
        if res["verdict"] == "pass":
            self.act("promote_fact")
            for f in res["facts"]:
                fid = fact_id_for(f["product"], f["attribute"])
                cur = self.ctx.state.entry(f"facts.{fid}")
                self.write(f"facts.{fid}", {**f, "verified_by": vid, "owner": self.agent_id}, task_id=task,
                           rationale=f"検証 {vid} を通過（{f['resolved_by']}）", evidence=(vid, ref),
                           expected_version=cur.version if cur else 0)
                fact_ids.append(fid)
        self._leave_traces(task, vid, finding["claims"], res)
        return [self.event(
            msg, task_id=task, intent="verification_result", rationale=res["reason"], evidence=(vid, ref),
            payload={"verdict": res["verdict"], "verification_id": vid, "fact_ids": fact_ids, "reason": res["reason"]},
        )]

    def _leave_traces(self, task: str, vid: str, claims: list[dict[str, Any]], res: dict[str, Any]) -> None:
        self.act("deposit_trace")
        for sid in sorted({c["source_id"] for c in claims}):
            if res["verdict"] == "pass":  # 検証を通過した成功のみが強化する
                self.deposit_trace(TraceKind.SUCCESS, f"source:{sid}", task_id=task, evidence=(vid,), verified=True)
            elif res["verdict"] == "fail":
                self.deposit_trace(TraceKind.FAILURE, f"source:{sid}", task_id=task, evidence=(vid,))
        if res["verdict"] == "needs_human":
            for chk in res["checks"]:
                if chk.get("disputed"):
                    self.deposit_trace(TraceKind.ATTENTION, f"fact:{chk['key']}", task_id=task, evidence=(vid,))

    def _verify_draft(self, msg: Message) -> list[Message]:
        task = msg.task_id
        ref = msg.payload["draft_ref"]
        draft = self.read(ref, task)
        facts = {c["fact_id"]: self.read(f"facts.{c['fact_id']}", task) or {} for c in draft["claims"]}
        facts = {k: v for k, v in facts.items() if v}
        self.act("reobserve_sources")
        res = self.brain.think("verify_draft", {"draft": draft, "facts": facts, "now": self.ctx.clock.now()})
        return [self.event(
            msg, task_id=task, intent="draft_verified", rationale=res["reason"], evidence=(msg.message_id, ref),
            payload={"verdict": res["verdict"], "reason": res["reason"], "draft_ref": ref},
        )]


# ==========================================================================
# 記憶
# ==========================================================================
class MemoryAgent(Agent):
    """記憶の検索・書込み・昇格・忘却。事実の確定判断はしない（検証済みを受けて保管する）。"""

    def __init__(self, identity: Identity, capability: Capability, contract: Contract, brain: Brain,
                 ctx: AgentContext, store: MemoryStore) -> None:
        super().__init__(identity, capability, contract, brain, ctx)
        self.store = store

    @staticmethod
    def contract() -> Contract:
        return Contract(
            responsibility="記憶の検索・書込み・昇格・忘却。過去の類似ケースと有効な事実の提供",
            accepts=frozenset({"memory_write", "memory_search"}),
            emits=frozenset({"memory_updated"}),
            actions=frozenset({"search_memory", "write_episode", "promote_semantic", "propose_procedure",
                               "forget_sweep", "write_index"}),
            prohibited=frozenset({"write_unverified_semantic", "confirm_fact", "external_send", "send_email",
                                  "write_foreign_region"}),
            sla_complete_sec=30.0,
            reject_conditions=("検証IDのない昇格要求",),
        )

    @staticmethod
    def capability() -> Capability:
        return Capability(
            reads=("facts.*", "verifications.*", "tasks.*"),
            writes=("memory.*",),
            proposes=("traces.*",),
            budget={"tool_calls_per_task": 10},
        )

    def answer(self, query: Query) -> dict[str, Any]:
        self.act("search_memory")
        self.act("forget_sweep")
        self.store.sweep()
        product = query.payload["product"]
        hits = []
        for attr in query.payload["attributes"]:
            for e in self.store.search(subject=f"{product}:{attr}", layer=Layer.SEMANTIC):
                hits.append({"memory_id": e.memory_id, "subject": e.subject, "content": e.content,
                             "confidence": round(e.confidence, 3)})
        return {"hits": hits}

    def handle(self, msg: Message) -> Sequence[Message]:
        task = msg.task_id
        p = msg.payload
        self.act("forget_sweep")
        self.store.sweep()
        fact_ids = list(p.get("fact_ids", []))
        vid = p.get("verification_id")
        facts: list[tuple[str, dict[str, Any]]] = []
        if fact_ids:  # 検証IDのない昇格要求は拒否（先に検査して、部分書込みを避ける）
            ver = self.read(f"verifications.{vid}", task) if vid else None
            if not ver or ver.get("verdict") != "pass":
                raise MemoryRejected("検証ID（pass）のない意味記憶への昇格要求は拒否する")
            facts = [(fid, self.read(f"facts.{fid}", task)) for fid in fact_ids]
        self.act("write_episode")
        ep = self.store.add_episode(
            f"{task}: 結果={p.get('outcome')} / 質問={p.get('question', '')[:60]} / 人間の修正={p.get('human_edits', 0)}回",
            created_by=self.agent_id, subject=task, sources=(p.get("approval_id") or "-",),
        )
        mem_ids = [ep.memory_id]
        for fid, f in facts:
            self.act("promote_semantic")
            subject = f"{f['product']}:{f['attribute']}"
            same = [e for e in self.store.search(subject=subject, layer=Layer.SEMANTIC) if e.content == f["value"]]
            if same:
                mem_ids.append(same[0].memory_id)  # 既に同内容がある：重複させない
                continue
            e = self.store.add_semantic(
                f["value"], subject=subject, created_by=self.agent_id, verified_by=vid, valid_until=f["valid_until"],
                confidence=f["confidence"], sources=f["sources"], verification_strength=VERIFY_OTHER_AGENT,
                primary_source=f["primary"], observed_at=f["observed_at"], from_episodes=(ep.memory_id,),
            )
            self.store.resolve(subject)  # 既存の記憶との矛盾は優先順位ルール(4.3.4)で解決
            mem_ids.append(e.memory_id)
        if p.get("human_edits", 0):
            self.act("propose_procedure")
            pr = self.store.propose_procedure(
                "人間が回答案の文面を修正した。次回以降の文面候補として検討（承認まで未適用）",
                subject="reply_style", created_by=self.agent_id, from_episodes=(ep.memory_id,),
            )
            mem_ids.append(pr.memory_id)
        self.act("write_index")
        entry = self.write(f"memory.{task}", {"memory_ids": mem_ids, "outcome": p.get("outcome")}, task_id=task,
                           rationale="記憶の更新を記録", evidence=(msg.message_id,))
        return [self.event(msg, task_id=task, intent="memory_updated", rationale="エピソードを記録し、検証済みの事実を昇格した",
                           evidence=(f"memory.{task}@{entry.version}",), payload={"memory_ids": mem_ids})]

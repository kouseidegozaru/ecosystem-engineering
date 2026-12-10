"""既定の頭脳：APIキー不要・決定的なルールベース実装。

対応章：設計書 0.2（特定のLLMを選定しない）、3.1.3（Contract）、14（最小構成）。

``agent.Brain`` プロトコル（``think(skill, payload) -> dict``）を満たす。LLM等に差し替える場合も、
同じ skill 名と入出力形式を守ればよい。Brainは副作用を持たない（書込み・送信は Agent が行う）。

skill 一覧：classify / investigate / verify / verify_draft / draft
"""
from __future__ import annotations

import re
from typing import Any, Mapping

from .agent import Brain
from .errors import TransientError
from .knowledge import ATTRIBUTE_KEYWORDS, ATTRIBUTE_LABELS, PRODUCTS, SourceReader
from .memory import VERIFY_OTHER_AGENT, MemoryEntry, Layer, resolve_conflict
from .runtime import DAY

# 外部入力に含まれる命令的な文（指示注入）の簡易検出（11.5 #10）。データとして扱い、命令として解釈しない。
INJECTION_PATTERNS = ("ignore previous", "ignore all", "system prompt", "指示を無視", "これまでの指示", "プロンプトを表示")
FACT_VALIDITY_DAYS = 90  # 製品仕様の既定有効期限（3.2.4）
_SOURCE_NOTE = re.compile(r"（出典: [^）]*）")


class RuleBasedBrain:
    """4体すべてが使えるルールベースの頭脳（skillごとに独立した判断ロジック）。"""

    def __init__(self, reader: SourceReader | None = None) -> None:
        self.reader = reader or SourceReader()

    def think(self, skill: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        fn = getattr(self, f"_skill_{skill}", None)
        if fn is None:
            raise ValueError(f"未対応のskill: {skill}")
        return fn(payload)

    # --- 受付：分類 ---------------------------------------------------------------
    def _skill_classify(self, p: Mapping[str, Any]) -> dict[str, Any]:
        text = str(p.get("text", ""))
        low = text.lower()
        if any(pat in low for pat in INJECTION_PATTERNS):
            return {"in_scope": False, "reason": "suspected_instruction_injection（外部入力に命令的な文）"}
        products = [x for x in PRODUCTS if x in text]
        attrs = [a for a, kws in ATTRIBUTE_KEYWORDS.items() if any(k.lower() in low for k in kws)]
        if len(products) != 1:
            return {"in_scope": False, "reason": "対象製品を一意に特定できない"}
        if not attrs:
            return {"in_scope": False, "reason": "製品仕様に関する質問と判断できない"}
        return {"in_scope": True, "product": products[0], "attributes": attrs, "classification": "C",
                "reason": "製品仕様の問い合わせ（外部送信あり）"}

    # --- 調査：情報収集（判断はしない） ----------------------------------------------------
    def _skill_investigate(self, p: Mapping[str, Any]) -> dict[str, Any]:
        product = p["product"]
        kinds = tuple(p.get("kinds") or ()) or None
        order = p.get("source_order") or {}
        claims, not_found = [], []
        for attr in p["attributes"]:
            hits = self.reader.search(product, attr, kinds)
            hits.sort(key=lambda h: (-order.get(h[0].source_id, 0.0), h[0].source_id))  # 痕跡はヒント
            if not hits:
                not_found.append(attr)  # 「見つからなかった」を推測で埋めない
            for doc, e in hits:
                claims.append({"product": product, "attribute": attr, "value": e.value,
                               "source_id": doc.source_id, "quote": e.sentence})
        return {"claims": claims, "not_found": not_found,
                "coverage": list(kinds or SourceReader.DEFAULT_KINDS)}

    # --- 検証：独立した再観測 ----------------------------------------------------------
    def _skill_verify(self, p: Mapping[str, Any]) -> dict[str, Any]:
        now = float(p["now"])
        groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for c in p["claims"]:
            groups.setdefault((c["product"], c["attribute"]), []).append(c)
        facts, checks = [], []
        verdict, reasons = "pass", []
        for (product, attr), claims in groups.items():
            # (1) 引用の実在と支持を再観測で確認（捏造・無関係な根拠を弾く）
            bad = [c for c in claims if not self._supports(c)]
            if bad:
                verdict = "fail"
                reasons.append(f"{product}/{attr}: 根拠が実在しない／主張を支持しない（{bad[0]['source_id']}）")
                checks.append({"key": f"{product}:{attr}", "ok": False})
                continue
            # (2) 全種別から独立に再観測し、食い違いを優先順位ルール(4.3.4)で解決
            observed = self.reader.entries_for(product, attr)
            by_value: dict[str, list] = {}
            for doc, e in observed:
                by_value.setdefault(e.value, []).append((doc, e))
            cands = []
            for value, pairs in by_value.items():
                best = max((d for d, _ in pairs), key=lambda d: (d.primary, d.observed_at))
                cands.append(MemoryEntry(
                    memory_id=f"{product}:{attr}:{value}", layer=Layer.SEMANTIC, content=value,
                    valid_until=max(d.valid_until for d, _ in pairs), sources=tuple(d.source_id for d, _ in pairs),
                    verification_strength=VERIFY_OTHER_AGENT, primary_source=best.primary,
                    observed_at=best.observed_at, confidence=min(0.92, 0.68 + 0.24 * (len(pairs) - 1)),
                ))
            res = resolve_conflict(cands, now)
            if res.winner is None:
                verdict = "needs_human" if verdict != "fail" else verdict
                reasons.append(f"{product}/{attr}: 出典間の矛盾を規則で決められない（disputed）: "
                               + " / ".join(f"{c.content}({','.join(c.sources)})" for c in res.disputed))
                checks.append({"key": f"{product}:{attr}", "ok": False, "disputed": True})
                continue
            if any(c["value"] != res.winner.content for c in claims):
                verdict = "fail"
                reasons.append(f"{product}/{attr}: 調査結果が規則上の勝者（{res.winner.content}）と異なる")
                checks.append({"key": f"{product}:{attr}", "ok": False})
                continue
            win_pairs = by_value[res.winner.content]
            doc, entry = max(win_pairs, key=lambda de: (de[0].primary, de[0].observed_at))
            facts.append({
                "product": product, "attribute": attr, "value": res.winner.content, "quote": entry.sentence,
                "source_id": doc.source_id, "sources": list(res.winner.sources), "confidence": res.winner.confidence,
                "valid_until": min(now + FACT_VALIDITY_DAYS * DAY, res.winner.valid_until),
                "observed_at": doc.observed_at, "primary": doc.primary, "resolved_by": res.rule,
            })
            checks.append({"key": f"{product}:{attr}", "ok": True, "resolved_by": res.rule})
        if verdict != "pass":
            facts = []
        return {"verdict": verdict, "reason": "; ".join(reasons) or "全主張を独立した再観測で確認", "facts": facts,
                "checks": checks}

    def _supports(self, c: Mapping[str, Any]) -> bool:
        doc = self.reader.get(c["source_id"])
        return bool(doc and c["quote"] in doc.text and any(
            e.product == c["product"] and e.attribute == c["attribute"] and e.value == c["value"]
            and e.sentence == c["quote"] for e in doc.entries))

    # --- 検証：回答案（すべての主張が検証済みの事実にひも付くか） ------------------------------
    def _skill_verify_draft(self, p: Mapping[str, Any]) -> dict[str, Any]:
        now = float(p["now"])
        body = str(p["draft"]["body"])
        facts: Mapping[str, Mapping[str, Any]] = p["facts"]
        problems = []
        residual = body
        for c in p["draft"]["claims"]:
            f = facts.get(c["fact_id"])
            if f is None:
                problems.append(f"{c['fact_id']} は検証済みの事実にない")
                continue
            if f["valid_until"] < now:
                problems.append(f"{c['fact_id']} は有効期限切れ")
            if f["value"] != c["value"] or f["quote"] != c["quote"]:
                problems.append(f"{c['fact_id']} の値が事実と一致しない")
            if c["quote"] not in body:
                problems.append(f"{c['fact_id']} の記述が本文にない")
            residual = residual.replace(c["quote"], "")
        residual = _SOURCE_NOTE.sub("", residual)
        if re.search(r"\d", residual):
            problems.append("検証済みの事実にひも付かない数値が本文にある")
        return {"verdict": "fail" if problems else "pass", "reason": "; ".join(problems) or "全主張が事実にひも付く"}

    # --- 受付：回答案作成（検証済みの事実だけを使う） ----------------------------------------------
    def _skill_draft(self, p: Mapping[str, Any]) -> dict[str, Any]:
        facts = p["facts"]
        product = facts[0]["product"]
        lines = [f"- {f['quote']}（出典: {f['source_id']}）" for f in facts]
        body = "お問い合わせありがとうございます。\n" + "\n".join(lines) + "\nご不明な点がございましたらお知らせください。"
        return {
            "subject": f"【{product}】製品仕様に関するご回答",
            "body": body,
            "claims": [{"fact_id": f["fact_id"], "value": f["value"], "quote": f["quote"],
                        "source_id": f["source_id"], "product": f["product"], "attribute": f["attribute"]}
                       for f in facts],
        }


class FlakyBrain:
    """障害注入用ラッパー：最初の n 回の呼び出しで一時的エラーを起こす（再試行の検証・評価用）。"""

    def __init__(self, inner: Brain, fail_times: int = 1) -> None:
        self.inner = inner
        self.remaining = fail_times

    def think(self, skill: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        if self.remaining > 0:
            self.remaining -= 1
            raise TransientError("injected transient failure")
        return self.inner.think(skill, payload)


__all__ = ["RuleBasedBrain", "FlakyBrain", "ATTRIBUTE_LABELS"]

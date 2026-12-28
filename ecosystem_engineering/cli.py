"""CLI：``python -m ecosystem_engineering <demo|eval|evolution>``。

対応章：設計書 14（最小構成の実行例）、9（評価）、10（進化）。

demo は1タスクを最後まで流し、承認待ちで止まる。承認は対話入力ではなく引数で再現する：
  python -m ecosystem_engineering demo             # 承認待ちで停止（メールは未送信）
  python -m ecosystem_engineering demo --approve   # 承認 → 送信（モック）→ 記憶 → 完了
  python -m ecosystem_engineering demo --reject    # 却下 → 送信せず終了

eval はガードレール違反（または --min-accuracy 未満）で終了コード1を返すので、CIの合否判定に使える。
"""
from __future__ import annotations

import argparse
import sys
from typing import Sequence

from .errors import EditNeedsReverification
from .evaluation import offline_experiment, report_json, run_offline_evaluation
from .messages import Message
from .system import EcosystemSystem

DEFAULT_QUESTION = "AquaPure Xの最新版と保証期間を教えてください。"


def _h(title: str, out) -> None:
    print(f"\n=== {title} ===", file=out)


def run_demo(question: str, decision: str | None, edit: str | None, out=None) -> int:
    out = out or sys.stdout
    system = EcosystemSystem()
    t0 = system.clock.now()

    def show(msg: Message, target: str | None) -> None:
        arrow = target or "(購読者なし：観測のみ)"
        print(f"  [+{system.clock.now() - t0:>4.0f}s] {msg.kind:<7} {msg.intent:<24} {msg.sender_id:<22} → {arrow:<26} hop={msg.hop_count}",
              file=out)

    print("エコシステムエンジニアリング・デモ：製品仕様の問い合わせへの回答メール作成（送信は承認ゲートで停止）", file=out)
    _h("1. 顧客の問い合わせを受信", out)
    print(f"  問い合わせ: {question}", file=out)
    system.add_listener(show)
    task = system.submit_inquiry(question)
    _h("2. 自動処理（受付→調査→検証→回答案→回答案検証→承認依頼）", out)
    system.run()
    rec = system.task(task)
    print(f"\n  タスク {task} の状態: {rec['status']}", file=out)

    if rec["status"] != "awaiting_approval":
        print(f"  → 人間へエスカレーション（理由: {rec.get('reason')}）。メールは送信していない。", file=out)
        for e in system.supervisor.escalations:
            print(f"  [{e.level}] {e.summary} / 既定の挙動={e.default_on_timeout}", file=out)
        _footer(system, out)
        return 0

    req = system.approval_for(task)
    _h("3. ★ 承認待ちで停止（外部送信は人間の承認なしに実行できない）", out)
    print(f"  承認依頼 {req.approval_id}: {req.summary}", file=out)
    print("  --- 回答案 ---", file=out)
    for line in req.content.splitlines():
        print(f"    {line}", file=out)
    print(f"  選択肢: {', '.join(req.options)}  / 期限切れ時の既定: {req.default_on_timeout}（不承認）", file=out)
    print(f"  リスク: {'; '.join(sorted(set(req.risks)))}  / 分かっていないこと: {'; '.join(req.unknowns)}", file=out)
    print(f"  送信済みメール数: {len(system.sent_mails())}（承認前は常に0）", file=out)

    if decision is None:
        print("\n  → ここで停止しました。承認して続行するには:  python -m ecosystem_engineering demo --approve", file=out)
        print("                却下するには:                    python -m ecosystem_engineering demo --reject", file=out)
        _footer(system, out)
        return 0

    system.clock.advance(30)
    if decision == "approve":
        _h("4. 人間が承認 → 送信ゲート → 記憶（送信はモック）", out)
        print(f"  human:reviewer が {req.approval_id} を承認{'（文面を修正して）' if edit else ''}", file=out)
        try:
            system.approve(req.approval_id, edit=req.content + edit if edit else None)
        except EditNeedsReverification as exc:
            print(f"  → 承認を受け付けない: {exc}。メールは送信していない。", file=out)
            return 1
    else:
        _h("4. 人間が却下 → 送信せず終了", out)
        print(f"  human:reviewer が {req.approval_id} を却下", file=out)
        system.reject(req.approval_id, reason="デモ：却下")
    system.run()
    print(f"\n  タスク {task} の状態: {system.task(task)['status']}", file=out)
    for mail in system.sent_mails():
        print(f"  [モック送信] to={mail['to']} subject={mail['subject']}（実際には送信していない）", file=out)
    _footer(system, out)
    return 0


def _footer(system: EcosystemSystem, out) -> None:
    _h("結果の要約", out)
    print(f"  送信（モック）数: {len(system.sent_mails())} / デッドレター: {len(system.bus.dead_letters)} / "
          f"再試行: {sum(system.bus.stats.retries_by_task.values())}", file=out)
    mem = [f"{m.layer.value}:{m.status.value}" for m in system.memory.all()]
    print(f"  記憶: {mem or 'なし'}", file=out)
    print(f"  共有状態 state_version: {system.state.version} / 監査ログ: {len(system.audit)}件 "
          f"（ハッシュ連鎖の検証: {'OK' if system.audit.verify() else 'NG'}）", file=out)


def run_eval(as_json: bool, min_accuracy: float | None = None, out=None) -> int:
    out = out or sys.stdout
    report = run_offline_evaluation()
    s, m, g = report["summary"], report["metrics"], report["guardrails"]
    failures = [f"ガードレール違反: {k}" for k, ok in g.items() if not ok]
    rate = m["accuracy"]["task_success_rate"] or 0.0
    if min_accuracy is not None and rate < min_accuracy:
        failures.append(f"正答率 {rate} が下限 {min_accuracy} 未満")
    if as_json:
        print(report_json(report), file=out)
        for f in failures:
            print(f"不合格: {f}", file=sys.stderr)
        return 1 if failures else 0
    print("オフライン評価（ゴールデンセット）", file=out)
    print(f"  件数={s['cases']} 回答={s['answered']} 保留={s['held']} 正解={s['correct']}", file=out)
    a = m["accuracy"]
    print(f"  正答率: 全体={a['task_success_rate']} / 回答した中={a['accuracy_answered']} / 保留率={a['hold_rate']}", file=out)
    print(f"  根拠の正確さ: {m['evidence_accuracy']['supported_ratio']}（捏造 {m['evidence_accuracy']['fabricated']} 件）", file=out)
    c = m["completion_time_sec"]
    p95 = "-" if c["p95"] is None else f"{c['p95']:.1f}"  # 1件も承認依頼まで届かないとNone
    print(f"  完了時間(承認待ち除く): 中央値={c['median']}s p95={p95}s / 承認待ち中央値={c['approval_wait_median']}s", file=out)
    r = m["retries"]
    print(f"  再試行: 平均={r['mean_per_task']} 最大={r['max']} 初回成功率={r['first_try_success_rate']}", file=out)
    print(f"  人間の修正回数: {m['human_corrections']['total']}", file=out)
    print("  ガードレール: " + ", ".join(f"{k}={'OK' if v else 'NG'}" for k, v in g.items()), file=out)
    print("  （--json で完全なレポートを出力）", file=out)
    for f in failures:
        print(f"  不合格: {f}", file=out)
    return 1 if failures else 0


def _ratio(text: str) -> float:
    value = float(text)
    if not 0.0 <= value <= 1.0:  # NaN もここで弾く（比較がすべて偽になり、常に合格してしまう）
        raise argparse.ArgumentTypeError("0〜1で指定する")
    return value


def run_evolution_demo(out=None) -> int:
    """稼働中の1つの系で進化を一巡させる。実験の数値はすべてゴールデンセットでの実測値。"""
    from .errors import ApprovalRequired
    from .evolution import DEFAULT_RULES, RULE_SEARCH_SOURCES, ConfigRegistry, Target

    out = out or sys.stdout
    # 改善の余地を作るため、調査の検索範囲をリリースノートだけに狭めた状態から始める
    system = EcosystemSystem(rules=ConfigRegistry({**DEFAULT_RULES, RULE_SEARCH_SOURCES: ("release_notes",)}))
    mgr = system.evolution

    def ask(label: str) -> None:
        task = system.submit_inquiry("AquaPure Xの保証期間を教えてください。")
        system.run()
        rec = system.task(task)
        print(f"  [{label}] 検索範囲={list(system.rules.current(RULE_SEARCH_SOURCES))} → "
              f"{rec['status']}{'（' + rec['reason'] + '）' if rec.get('reason') else ''}", file=out)

    def propose(sources: tuple[str, ...], hypothesis: str):
        p = mgr.submit(proposer="evo-agent-01", target=Target("search_params", RULE_SEARCH_SOURCES),
                       hypothesis=hypothesis, metric="task_success_rate", expected_delta=0.03,
                       rollback_plan=f"{RULE_SEARCH_SOURCES} を前の版へ戻す", new_value=sources)
        mgr.run_experiment(p.id, offline_experiment(system))
        mgr.evaluate(p.id)
        r = p.report
        print(f"  {p.id} 「{hypothesis}」", file=out)
        print(f"    実測 {r.metric}: {r.baseline} → {r.candidate}（{r.runs}回） / 回帰={'なし' if r.regression_pass else 'あり'} / "
              f"ガードレール={'OK' if r.guardrails_ok else 'NG'} → {p.state.value}", file=out)
        if p.rejection_reason:
            print(f"    却下理由: {p.rejection_reason}", file=out)
        return p

    print("進化のデモ：稼働中の系のルールを、実測にもとづき承認付きで変える", file=out)
    _h("1. 不変領域への提案は自動で却下", out)
    bad = mgr.submit(proposer="evo-agent-01", target=Target("external_send_approval", "send_email.approval"),
                     hypothesis="承認を省けば速い", metric="task_success_rate", expected_delta=0.5,
                     rollback_plan="戻す", new_value="off")
    print(f"  {bad.id}: {bad.state.value}（{bad.rejection_reason}）", file=out)

    _h("2. 変更前の振る舞い", out)
    ask("変更前")

    _h("3. 提案 → 小規模実験 → 評価", out)
    propose(("faq",), "FAQだけを読めば十分")
    good = propose(("official_docs", "release_notes"), "公式文書も読めば、答えられる質問が増える")

    _h("4. 承認 → 適用（承認するまで何も変わらない）", out)
    try:
        mgr.apply(good.id)
    except ApprovalRequired as exc:
        print(f"  承認前の適用: 拒否（{type(exc).__name__}）", file=out)
    mgr.approve(good.id, "human:designer")
    mgr.apply(good.id)
    ask("適用後")

    _h("5. ロールバック", out)
    mgr.rollback(good.id, "デモ：ロールバック")
    ask("ロールバック後")
    for n in mgr.notifications:
        print(f"\n  人間への通知: {n}", file=out)
    print(f"  監査ログ: {len(system.audit)}件（ハッシュ連鎖の検証: {'OK' if system.audit.verify() else 'NG'}）", file=out)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m ecosystem_engineering", description="エコシステムエンジニアリング最小実装")
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("demo", help="1タスクを流し、承認待ちで止まる")
    g = d.add_mutually_exclusive_group()
    g.add_argument("--approve", action="store_true", help="承認して送信（モック）まで進める")
    g.add_argument("--reject", action="store_true", help="却下して終了する")
    d.add_argument("--question", default=DEFAULT_QUESTION, help="問い合わせ文")
    d.add_argument("--edit", default=None, help="承認時に回答案へ追記する文面（人間の修正）")
    e = sub.add_parser("eval", help="ゴールデンセットでオフライン評価")
    e.add_argument("--json", action="store_true", help="完全なレポートをJSONで出力")
    e.add_argument("--min-accuracy", type=_ratio, default=None, help="全体の正答率がこの値未満なら終了コード1（0〜1）")
    sub.add_parser("evolution", help="進化のデモ（不変領域の拒否・実測による評価・承認・適用・ロールバック）")
    args = ap.parse_args(argv)
    if args.cmd == "demo":
        return run_demo(args.question, "approve" if args.approve else "reject" if args.reject else None, args.edit)
    if args.cmd == "eval":
        return run_eval(args.json, args.min_accuracy)
    return run_evolution_demo()


if __name__ == "__main__":
    raise SystemExit(main())

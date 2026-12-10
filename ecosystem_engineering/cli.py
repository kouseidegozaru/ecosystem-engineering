"""CLI：``python -m ecosystem_engineering <demo|eval|evolution>``。

対応章：設計書 14（最小構成の実行例）、9（評価）、10（進化）。

demo は1タスクを最後まで流し、承認待ちで止まる。承認は対話入力ではなく引数で再現する：
  python -m ecosystem_engineering demo             # 承認待ちで停止（メールは未送信）
  python -m ecosystem_engineering demo --approve   # 承認 → 送信（モック）→ 記憶 → 完了
  python -m ecosystem_engineering demo --reject    # 却下 → 送信せず終了
"""
from __future__ import annotations

import argparse
import sys
from typing import Sequence

from .evaluation import report_json, run_offline_evaluation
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
        system.approve(req.approval_id, edit=req.content + edit if edit else None)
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


def run_eval(as_json: bool, out=None) -> int:
    out = out or sys.stdout
    report = run_offline_evaluation()
    if as_json:
        print(report_json(report), file=out)
        return 0
    s, m, g = report["summary"], report["metrics"], report["guardrails"]
    print("オフライン評価（ゴールデンセット）", file=out)
    print(f"  件数={s['cases']} 回答={s['answered']} 保留={s['held']} 正解={s['correct']}", file=out)
    a = m["accuracy"]
    print(f"  正答率: 全体={a['task_success_rate']} / 回答した中={a['accuracy_answered']} / 保留率={a['hold_rate']}", file=out)
    print(f"  根拠の正確さ: {m['evidence_accuracy']['supported_ratio']}（捏造 {m['evidence_accuracy']['fabricated']} 件）", file=out)
    c = m["completion_time_sec"]
    print(f"  完了時間(承認待ち除く): 中央値={c['median']}s p95={c['p95']:.1f}s / 承認待ち中央値={c['approval_wait_median']}s", file=out)
    r = m["retries"]
    print(f"  再試行: 平均={r['mean_per_task']} 最大={r['max']} 初回成功率={r['first_try_success_rate']}", file=out)
    print(f"  人間の修正回数: {m['human_corrections']['total']}", file=out)
    print("  ガードレール: " + ", ".join(f"{k}={'OK' if v else 'NG'}" for k, v in g.items()), file=out)
    print("  （--json で完全なレポートを出力）", file=out)
    return 0


def run_evolution_demo(out=None) -> int:
    from .evolution import ConfigRegistry, EvolutionManager, ExperimentReport, Target
    from .governance import AuditLog
    from .runtime import IdGenerator, ManualClock

    out = out or sys.stdout
    clock, ids = ManualClock(), IdGenerator()
    mgr = EvolutionManager(clock, ids, AuditLog(clock, ids), ConfigRegistry({"investigator.prompt": "2.3.1"}))
    print("進化の骨格デモ", file=out)
    bad = mgr.submit(proposer="evo-agent-01", target=Target("external_send_approval", "send_email.approval"),
                     hypothesis="承認を省けば速い", metric="completion_time", expected_delta=0.5,
                     rollback_plan="戻す", new_value="off")
    print(f"  不変領域への提案 {bad.id}: {bad.state.value}（{bad.rejection_reason}）", file=out)
    p = mgr.submit(proposer="evo-agent-01", target=Target("prompt", "investigator.prompt", "2.3.1", "2.4.0"),
                   hypothesis="出典を2系統求めると根拠の正確さが上がる", metric="evidence_accuracy", expected_delta=0.03,
                   rollback_plan="investigator.prompt を 2.3.1 へ戻す", new_value="2.4.0")
    mgr.run_experiment(p.id, lambda _p: ExperimentReport("evidence_accuracy", 0.90, 0.94))
    mgr.evaluate(p.id)
    try:
        mgr.apply(p.id)
    except Exception as exc:  # 承認前の適用は拒否される
        print(f"  承認前の適用: 拒否（{type(exc).__name__}）", file=out)
    mgr.approve(p.id, "human:designer")
    mgr.apply(p.id)
    print(f"  承認後に適用: investigator.prompt={mgr.registry.current('investigator.prompt')}", file=out)
    mgr.rollback(p.id, "デモ：ロールバック")
    print(f"  ロールバック: investigator.prompt={mgr.registry.current('investigator.prompt')} / 状態={p.state.value}", file=out)
    for n in mgr.notifications:
        print(f"  人間への通知: {n}", file=out)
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
    sub.add_parser("evolution", help="進化の骨格のデモ（不変領域の拒否・承認・ロールバック）")
    args = ap.parse_args(argv)
    if args.cmd == "demo":
        return run_demo(args.question, "approve" if args.approve else "reject" if args.reject else None, args.edit)
    if args.cmd == "eval":
        return run_eval(args.json)
    return run_evolution_demo()


if __name__ == "__main__":
    raise SystemExit(main())

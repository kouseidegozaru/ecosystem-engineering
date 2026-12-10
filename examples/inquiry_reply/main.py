"""スターター例：製品仕様の問い合わせに回答する4体エコシステム。

テンプレートから新しいリポジトリを作った人が、最初に書き換える場所の見本です。
中核ライブラリ ``ecosystem_engineering`` は変更せず、公開API
（``EcosystemSystem``）だけを使って1タスクを流します。

実行（リポジトリのルートから）:
    python examples/inquiry_reply/main.py            # 承認待ちで停止（送信しない）
    python examples/inquiry_reply/main.py --approve  # 承認してモック送信まで進める
    python examples/inquiry_reply/main.py --reject   # 却下して送信せず終わる

自分のプロジェクトにするには:
    1. ``ecosystem_engineering/knowledge.py`` の製品知識を自分のデータに差し替える
    2. ``ecosystem_engineering/brains.py`` の頭脳を、自分のLLMやルールに差し替える
    3. ``ecosystem_engineering/adapters.py`` のモック送信を、承認ゲートの内側で
       本物の外部アクションに差し替える（承認ゲート自体は外さないこと）
詳しくは ``docs/template-guide.md`` を参照。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

# テンプレートをコピーした直後（pip install していない状態）でも動くように、
# リポジトリのルートを import パスへ入れる。
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from ecosystem_engineering.system import EcosystemSystem  # noqa: E402

DEFAULT_QUESTION = "AquaPure Xの最新版と保証期間を教えてください。"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="問い合わせ回答エコシステム（スターター例）")
    parser.add_argument("--question", default=DEFAULT_QUESTION, help="顧客の問い合わせ文")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--approve", action="store_true", help="人間の承認をシミュレートして送信まで進める")
    group.add_argument("--reject", action="store_true", help="人間の却下をシミュレートして送信せず終わる")
    args = parser.parse_args(argv)

    system = EcosystemSystem()
    task_id = system.submit_inquiry(args.question)
    system.run()

    record = system.task(task_id)
    print(f"タスク {task_id} の状態: {record['status']}")
    print(f"送信済みメール数: {len(system.sent_mails())}（承認前は常に0）")

    if record["status"] != "awaiting_approval":
        print("承認待ちにはならず、エスカレーションまたは保留で終わりました。")
        return 0

    request = system.approval_for(task_id)
    print(f"\n承認依頼 {request.approval_id}: {request.summary}")
    print("--- 回答案 ---")
    print(request.content)

    if not (args.approve or args.reject):
        print("\nここで停止しました。--approve で承認、--reject で却下をシミュレートできます。")
        return 0

    if args.approve:
        system.approve(request.approval_id)
        print("\n人間が承認しました。送信ゲートを通します。")
    else:
        system.reject(request.approval_id, reason="例：却下")
        print("\n人間が却下しました。送信しません。")

    system.run()
    print(f"最終状態: {system.task(task_id)['status']}")
    for mail in system.sent_mails():
        print(f"[モック送信] to={mail['to']} subject={mail['subject']}（実際には送信していない）")
    print(f"監査ログ: {len(system.audit)}件 / ハッシュ連鎖の検証: {'OK' if system.audit.verify() else 'NG'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

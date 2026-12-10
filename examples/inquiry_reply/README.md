# 例：問い合わせ回答エコシステム（スターター）

受付・調査・検証・記憶の4体が、製品仕様の問い合わせへの回答メールを作り、
送信は人間の承認ゲートで止まる、最小構成の実行例です（設計書14章）。

## 実行

リポジトリのルートから:

```bash
python examples/inquiry_reply/main.py            # 承認待ちで停止（送信しない）
python examples/inquiry_reply/main.py --approve  # 承認 → モック送信 → 完了
python examples/inquiry_reply/main.py --reject   # 却下 → 送信せず終了
python examples/inquiry_reply/main.py --question "AquaPure Xの保証期間は？"
```

本体デモ（`python -m ecosystem_engineering demo`）と同じ仕組みを、
公開APIだけを使って外部から駆動する形に書き直したものです。
自分のタスクに作り替えるときの出発点にしてください。

## 書き換える場所

| 変えたいこと | 場所 |
|---|---|
| 製品知識・根拠データ | `ecosystem_engineering/knowledge.py` |
| エージェントの頭脳（LLM等） | `ecosystem_engineering/brains.py` のインターフェース実装 |
| 本物の外部送信 | `ecosystem_engineering/adapters.py`（承認ゲートの内側でのみ差し替える） |
| 新しいエージェント | `ecosystem_engineering/agents.py` に1責任で追加し、Contractを書く |

承認ゲート・監査ログ・権限チェックは不変領域です。差し替え対象にしないでください
（設計書10章、`docs/template-guide.md`）。

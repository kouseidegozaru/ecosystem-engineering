# ecosystem-engineering

A zero-dependency Python reference implementation of *ecosystem engineering*: designing, evaluating and — with human approval — evolving multi-agent systems.
Standard library only, no LLM or API key required (agent "brains" are pluggable; the default is deterministic and rule-based).

## これは何か

複数のAIエージェントが共有の環境を介して相互作用し、その結果としてルールも変わりうる系を、**壊れずに運用し、改善し続ける**ための設計を、実際に動くコードにしたものです。設計の全体は [`docs/ecosystem-engineering-design.md`](docs/ecosystem-engineering-design.md) にあり、本リポジトリはその Phase 0〜1 を中心に、Phase 2〜4 の骨格まで実装しています。

### 設計思想（要約）

- **大原則**：最終判断と、外部へ影響がある行動（外部送信・課金・公開・削除・権限変更）の承認は、常に人間が持つ。エージェントは「提案・準備・下ごしらえ」まで。この原則は進化の対象外。
- **1エージェント1責任**：実行と検証、記憶と検証を分け、Contract（契約）違反は例外で弾く。
- **所有権モデル**：共有状態は所有者だけが直接書ける。他者は「書き込み要求」を出し、所有者が拒否する権利を持つ。違反は検知して監査に残す。
- **監督者は正解を出さない**：振り分け・停止・エスカレーションだけ。内容を見られないようコード構造で制限している（`Envelope` に payload がない）。
- **失敗の既定は保守的**：不明なら送らない、未検証を検証済みにしない、承認の応答がなければ送らない（期限切れ＝不承認）。
- **評価は Phase 0 から**：ゴールデンセットで正答率・根拠の正確さ・完了時間・再試行・人間の修正回数を測り、ガードレールで Goodhart 化を牽制する。
- **止まったままにしない**：配送できない、拒否を受け取る相手がいない、承認が期限切れになったタスクも、必ず行き先を決める。送信済み・却下・期限切れならその状態で閉じ、それ以外は「人間待ち」にして起票する。人間が止めたタスクは、停止を解除した後の `run()` で確定する。
- **編集の検査には限界がある**：承認時の編集は、新しい数値（電話番号や「2営業日以内」も含む）、出典の改変、検証済みの引用文の書き換えを機械的に拒否する。大きく言い換えた文、数字を使わない新しい主張、引用文を残したままの打ち消しは見つけられないので、編集した人間が確認する。
- **進化は承認付き**：権限・外部送信の承認・監査・停止条件・評価基準は不変領域。可変領域でも 提案 → 小規模実験 → 評価 → 承認 → 適用 → ロールバック を踏む。

### ハーネス → ループ → グラフ → エコシステム

| 段階 | 何を足すか | 本実装での位置 |
|---|---|---|
| ハーネス | 1体のエージェントを道具・権限・ログで囲う | `agent.py`（Identity / Capability / Contract / State）、`governance.py` |
| ループ | 観測→判断→行動の反復と、その上限 | `bus.py` の再試行・タイムアウト、`orchestration.LoopDetector` |
| グラフ | 複数エージェントを固定の流れで繋ぐ | `agents.py` の4体＋`system.py` のパイプライン（Phase 1） |
| エコシステム | 共有環境・間接協調・権限分離・進化 | `environment.py`、`stigmergy.py`、`memory.py`、`evolution.py` |

エコシステムと呼べる条件（独立判断・間接影響・ルールの変化）は、それぞれ Contract で「断れる」こと、共有状態と痕跡を介した協調、承認付きの進化手順で担保しています（設計書 2.2）。

## テンプレートとして使う

このリポジトリは **Template repository** です。**Use this template → Create a new repository** で、履歴を引き継がずに中身だけをコピーした自分のリポジトリを作れます。

```bash
gh repo create my-ecosystem --template kouseidegozaru/ecosystem-engineering --public --clone
```

自分のプロジェクトにする手順とチェックリストは [`docs/template-guide.md`](docs/template-guide.md)、最初に書き換える場所の見本は [`examples/inquiry_reply/`](examples/inquiry_reply/) にあります。

## 構成

```
ecosystem_engineering/   中核ライブラリ（下表）
examples/inquiry_reply/  スターター例：公開APIだけで4体を駆動する単体スクリプト
tests/                   中核の検証（失敗系を含む）
docs/                    設計書とテンプレートガイド
```

`ecosystem_engineering/` 配下。各モジュールの docstring に対応する設計書の章を書いています。

| モジュール | 内容 | 設計書 |
|---|---|---|
| `agent.py` | Identity / Capability / Contract / State、ライフサイクル、`Brain` プロトコル | 3.1, 4.1 |
| `environment.py` | バージョン付き共有状態、所有権表、書き込み要求、違反検知 | 3.2, 3.4 |
| `stigmergy.py` | 痕跡の種類・強度・減衰・強化 | 3.3 |
| `messages.py` / `bus.py` | Command / Event / Query、冪等性、タイムアウト、再試行（最大3回）、デッドレター | 5, 6 |
| `orchestration.py` | Router、Scheduler、Supervisor、ループ検知、サーキットブレーカー、タスク状態 | 4.2, 8, 11 |
| `memory.py` | エピソード／意味／手続きの3層記憶、忘却、矛盾解決 | 4.3 |
| `governance.py` | 権限チェック、追記専用の監査ログ（ハッシュ連鎖）、承認ゲート、外部行動ゲート、停止条件 | 4.4, 1.1 |
| `evaluation.py` / `golden.py` | ゴールデンセット（15件）によるオフライン評価、進化の提案の実測（`offline_experiment`） | 9 |
| `evolution.py` | 不変／可変の定義、稼働中の系が読むルール、`EvolutionProposal` の状態遷移、ロールバック | 10 |
| `agents.py` / `brains.py` / `system.py` | 受付・調査・検証・記憶の4体、ルールベースの頭脳、全体の配線 | 14 |
| `knowledge.py` / `adapters.py` | デモ用のモック文書コーパス、モックメーラー（実送信なし） | 14 |
| `cli.py` | `demo` / `eval` / `evolution` | 14 |

エージェントの頭脳は `agent.Brain`（`think(skill, payload) -> dict`）を満たせば差し替えられます。同梱の `RuleBasedBrain` はAPIキー不要で決定的です。特定のモデルやフレームワークには依存しません。

## クイックスタート

必要なのは Python 3.12 のみです（`pip install` 不要）。

```bash
# 1タスクを流し、承認待ちで停止する（メールは未送信）
python -m ecosystem_engineering demo

# 承認 → 送信（モック）→ 記憶 → 完了まで進める
python -m ecosystem_engineering demo --approve

# 却下して終了する／別の問い合わせで試す
python -m ecosystem_engineering demo --reject
python -m ecosystem_engineering demo --approve --question "AquaPure Miniの対応OSを教えてください。"

# ゴールデンセットでオフライン評価（--json で完全なレポート）
# ガードレール違反、または正答率が --min-accuracy 未満なら終了コード1
python -m ecosystem_engineering eval --min-accuracy 1.0

# 進化：稼働中の系のルールを、実測 → 承認 → 適用 → ロールバックで変える
python -m ecosystem_engineering evolution
```

題材は設計書14と同じ「製品仕様の問い合わせへの回答メール作成」です。受付 → 調査 → 検証 → 回答案 → 回答案の検証 → **承認依頼（ここで停止）** と進み、人間が承認して初めて送信ゲートが動きます。送信は「送信したことにする」モックで、実際には何も送りません。承認は対話入力ではなく引数で再現できます。

### テスト

```bash
python -m unittest discover -s tests -v
```

失敗系（ループ検知、タイムアウト、冪等性、権限外書き込みの拒否、承認なし外部送信の拒否、不変領域への進化提案の拒否、記憶の期限切れ忘却、痕跡の減衰）を含みます。同じ検証（テスト・評価・デモ・スターター例）を [CI](.github/workflows/ci.yml) でも実行します。

## 設計書

[`docs/ecosystem-engineering-design.md`](docs/ecosystem-engineering-design.md) ／ テンプレートの使い方は [`docs/template-guide.md`](docs/template-guide.md)

## ライセンス

[MIT](LICENSE)

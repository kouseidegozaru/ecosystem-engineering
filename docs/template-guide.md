# テンプレートガイド：このリポジトリから自分のプロジェクトを作る

このリポジトリは GitHub の **Template repository** です。
フォークと違い、履歴や元リポジトリとの関係を引き継がず、中身だけをコピーした
新しいリポジトリを作れます。

## 1. 新しいリポジトリを作る

1. GitHub でこのリポジトリを開き、緑の **Use this template → Create a new repository** を押す
2. リポジトリ名と公開範囲を決めて作成する
3. 作成された自分のリポジトリを clone する

コマンドラインなら:

```bash
gh repo create my-ecosystem --template kouseidegozaru/ecosystem-engineering --public --clone
```

## 2. まず動かす（インストール不要）

```bash
python -m unittest discover -s tests -v          # テスト
python -m ecosystem_engineering demo             # 承認待ちで止まるデモ
python -m ecosystem_engineering demo --approve   # 承認して完了まで
python -m ecosystem_engineering evolution        # ルールを実測・承認付きで変えるデモ
python examples/inquiry_reply/main.py --approve  # スターター例
```

Python 3.12 以上、標準ライブラリのみ。APIキーも外部サービスも要りません。

## 3. 自分のプロジェクトにするチェックリスト

上から順に。終わるまで中核の仕組み（Governance、監査、承認ゲート）には触らないこと。

- [ ] `pyproject.toml` の `name` / `description` を自分のプロジェクトに変える
- [ ] `README.md` の冒頭を自分のプロジェクトの説明に書き換える（このガイドへの参照は消してよい）
- [ ] `LICENSE` の著作権者名を変える
- [ ] `ecosystem_engineering/knowledge.py` の製品知識を自分のデータに差し替える
- [ ] ゴールデンセット（`ecosystem_engineering/golden.py`）を自分のタスクの正解付き事例に差し替え、`python -m ecosystem_engineering eval` で測れることを確認する
- [ ] `.github/workflows/ci.yml` の `--min-accuracy` を、自分のタスクの現在の正答率に合わせる（同梱の題材は決定的なので 1.0）
- [ ] `ecosystem_engineering/brains.py` の頭脳を自分のLLM／ルールに差し替える（インターフェースは維持する）
- [ ] 新しいエージェントは1責任で追加し、Contract（責任・入力・出力・禁止事項）を先に書く
- [ ] 本物の外部送信は `ecosystem_engineering/adapters.py` を承認ゲートの内側で差し替える。承認なしに外部へ出る経路を新しく作らない
- [ ] パッケージ名を変える場合は `ecosystem_engineering/` のリネームと import の一括置換を行い、全テストが通ることを確認する

## 4. 変えてはいけないもの（不変領域）

設計書10章の通り、次のものはテンプレート利用者も「自分のプロジェクトだから」と
外してはいけない前提です。外すと、この設計が守ろうとしているものが崩れます。

- 外部への影響がある行動への **人間の承認ゲート**
- **監査ログ**（追記専用・ハッシュ連鎖）
- **権限と所有権モデル**（共有状態への書き込み分離）
- **停止条件**（ループ検知、サーキットブレーカー）
- **評価基準そのもの**（進化の対象にしない）

変えていいのは、プロンプト／頭脳、検索方法、振り分けルール、知識データ、
エージェントの追加です。変更は 提案 → 小規模実験 → 評価 → 承認 → 適用 → ロールバック
の手順で入れてください（`ecosystem_engineering/evolution.py`）。

### 進化の対象になるルールを増やす

稼働中の系が読むルールは `evolution.DEFAULT_RULES` にあります（同梱は調査の検索範囲
`search.sources` のみ）。増やすときは、そこにキーと初期値を足し、エージェント側で
`self.ctx.rule("キー")` を読みます。固定値のままのコードは、提案を適用しても変わりません。

```python
from ecosystem_engineering.evaluation import offline_experiment
from ecosystem_engineering.evolution import RULE_SEARCH_SOURCES, Target

mgr = system.evolution
p = mgr.submit(proposer="evo-agent-01", target=Target("search_params", RULE_SEARCH_SOURCES),
               hypothesis="...", metric="task_success_rate", expected_delta=0.03,
               rollback_plan="前の版へ戻す", new_value=("official_docs",))
mgr.run_experiment(p.id, offline_experiment(system))  # 現行と候補を、稼働中と同じ頭脳でゴールデンセットにかけて実測
mgr.evaluate(p.id)                                          # 改善不足・回帰・ガードレール違反は却下
if p.state.value == "evaluated":
    mgr.approve(p.id, "human:designer")                     # 提案者以外の人間だけが承認できる
    mgr.apply(p.id)                                         # 次のタスクから効く。mgr.rollback(p.id, "理由") で戻る
```

### 承認時の編集でできること・できないこと

`system.approve(..., edit=...)` は、検証済みの事実から外れた編集を `EditNeedsReverification` で拒否します。

- 通る：挨拶や署名の変更、検証済みの行を丸ごと削除、「保証については別途ご連絡します」のような書き直し
- 拒否：検証済みの引用文の書き換え、出典の改変、新しい数値（電話番号、「2営業日以内」、段落番号も含む）

拒否された数値を送る必要があるなら、出典付きで `knowledge.py` に加え、検証を通してください。
送信側（`adapters.py`）で文面を付け足すのは避けてください。人間が承認していない内容が送られてしまいます。

## 5. 構成

```
ecosystem_engineering/   中核ライブラリ（設計書の各章に対応するモジュール）
examples/inquiry_reply/  最初に書き換える場所の見本（スターター例）
tests/                   中核の検証（失敗系を含む）
docs/                    設計書とこのガイド
```

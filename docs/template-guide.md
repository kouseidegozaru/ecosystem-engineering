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
python -m unittest discover -s tests -v          # 163件のテスト
python -m ecosystem_engineering demo             # 承認待ちで止まるデモ
python -m ecosystem_engineering demo --approve   # 承認して完了まで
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

## 5. 構成

```
ecosystem_engineering/   中核ライブラリ（設計書の各章に対応するモジュール）
examples/inquiry_reply/  最初に書き換える場所の見本（スターター例）
tests/                   中核の検証（失敗系を含む）
docs/                    設計書とこのガイド
```

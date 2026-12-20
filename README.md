# NAI — AWS 上に自作した、個人用の AI アシスタント

NAI は、Amazon Bedrock（Claude）を使った自分専用の AI チャットです。
画面からサーバー、データベース、自動デプロイまでを、AWS のサーバーレスで一から作りました。
機能はバージョンごとに少しずつ追加しています。各版は Git のタグ（`v1`〜）で確認できます。

> **あなたも自分専用の NAI を使えます。** 自分の AWS アカウントに、ブラウザだけで入れられます。
> 手順は **[INSTALL.md](INSTALL.md)** を見てください（AWS CloudShell でコマンド2行）。

## できること

| 版 | 機能 |
|---|---|
| v1 | AI とのチャット（Markdown 表示） |
| v2 | ログイン（Amazon Cognito） |
| v3 | 会話の保存と一覧（DynamoDB） |
| v3.5 | 回答を1文字ずつ表示するストリーミング |
| v4 | モデルの切り替え（性能の★表示）、使用料の表示、今月の AWS 請求額（1日1回取得） |
| v5 | ファイルの保存（S3）と、会話への添付（PDF・画像など） |
| v6 | プロジェクト（指示文・参考ファイル・いつも使うエージェント） |
| v7 | エージェントを自分で作る（指示・モデル・道具を選ぶ） |
| v7.1 / v7.2 | スキル（作業手順のひな形）とナレッジ（資料からの検索） |
| v8 | おまかせ：質問に合うエージェントを AI が自動で選ぶ |
| v9 | バトラー：天気・ニュース・電車の遅れ、毎朝のお知らせメール |
| v10 | 家計簿：レシート写真の読み取り、予算との比較、CSV 出力、チャットで記帳 |
| v11 | バトラー（お出かけ）：お店探し・商品比較・ホテル探し・出張の予定 |
| v12 | GitHub Actions による自動テストと自動デプロイ（OIDC） |
| v13 | AIデジタル部：AI の部員たちが、依頼からアプリを作ってデプロイする |
| v14 | バトラー：予定（Google カレンダー）と TODO |
| v15 | マイク入力、モデルの追加 |
| v16 | バトラー：通訳（話す→訳す→読み上げ）、だれでも自分の AWS に入れられるインストーラ |

## 構成

```mermaid
flowchart LR
  U[ブラウザ] -->|HTTPS| F[Lambda 関数 URL<br/>ストリーミング]
  F --> W[Flask + Lambda Web Adapter]
  W --> B[Amazon Bedrock<br/>Claude]
  W --> D[(DynamoDB<br/>会話・家計簿・設定ほか)]
  W --> S[(S3<br/>ファイル)]
  W --> P[Parameter Store<br/>外部サービスの鍵]
  U -->|ログイン| C[Cognito]
  E[EventBridge Scheduler] --> BR[お知らせ Lambda] --> SNS[SNS メール]
  E --> CO[請求額 Lambda] --> CE[Cost Explorer]
  GH[GitHub Actions] -->|OIDC| CF[SAM / CloudFormation]
```

- **言語・フレームワーク**: Python 3.12、Flask、素の HTML / JavaScript
- **AWS**: Lambda（関数 URL・ストリーミング）、Bedrock（Converse / ConverseStream・Tool use）、DynamoDB、S3、Cognito、SNS、EventBridge Scheduler、Cost Explorer、Systems Manager Parameter Store
- **インフラのコード化**: AWS SAM（`template.yaml`）
- **CI/CD**: GitHub Actions（pytest → ビルド → `sam deploy`）
- **外部 API**: 気象庁、Google ニュース RSS、公共交通オープンデータセンター、ホットペッパーグルメ Webサービス、楽天ウェブサービス

## 工夫したところ

- **使用料が見える**: トークン数から1回ごとの料金を計算して表示し、月の予算（3,000円）に近づくと色で知らせます。料金は小数の誤差を避けるため「100万分の1ドル」の整数で保存しています。
- **エージェントと道具**: Bedrock の Tool use で、計算・ファイル読み込み・天気・家計簿などの「道具」を AI が自分で使います。エージェントごとに使える道具を選べます。
- **おまかせ（自動振り分け）**: 安いモデル（Haiku）に質問を読ませ、合うエージェントを選ばせます。
- **鍵を公開しない**: 外部サービスの鍵は Parameter Store に保存し、リポジトリには置きません。GitHub から AWS へは OIDC で一時的な許可を借りるので、AWS の鍵も GitHub に置いていません。
- **安く動かす**: すべてサーバーレス・従量課金です（DynamoDB はオンデマンド）。

## 動かし方

ふつうに使うだけなら、**[INSTALL.md](INSTALL.md)** の手順（`tools/install.sh`）がかんたんです。
以下は、開発する人向けの手順です。

### 1. 必要なもの

- AWS アカウント（東京リージョン、Bedrock の Claude が使えること）
- AWS CLI、AWS SAM CLI、Python 3.12

### 2. 初回のデプロイ

```
python -m venv .venv
.venv\Scripts\pip install -r src\web\requirements-local.txt
aws ssm put-parameter --name /nai/flask-secret-key --type SecureString --value <長いランダムな文字列>
.venv\Scripts\python tools\build_web.py
sam deploy
```

出力された `AppUrl` を開くと、ログイン画面が出ます。

### 3. 外部サービスの鍵（使う機能だけ）

鍵がなくても NAI は動きます。登録していない機能は「キー未登録」と答えます。

| 機能 | Parameter Store の名前 | 中身 |
|---|---|---|
| 電車の遅れ | `/nai/odpt-key` | 公共交通オープンデータセンターの鍵 |
| お店探し | `/nai/hotpepper-key` | ホットペッパーグルメ Webサービスの鍵 |
| 商品・ホテル探し | `/nai/rakuten` | `{"application_id": "...", "access_key": "pk_...", "referer": "<NAI の URL>"}` |

鍵を登録・変更したあとは、もう一度デプロイしてください（動いている Lambda が古い鍵を覚えているため）。

### 4. 毎朝のお知らせメール

```
aws sns subscribe --topic-arn <BriefingTopicArn> --protocol email --notification-endpoint <メールアドレス>
```

### 5. 自動デプロイ（GitHub Actions）

1. OIDC の役割を作る（1回だけ）
   ```
   aws cloudformation deploy --template-file deploy/github-oidc.yaml --stack-name nai-github-oidc --capabilities CAPABILITY_NAMED_IAM --parameter-overrides GitHubRepo=<owner>/<repo>
   ```
2. 出力の `DeployRoleArn` を、GitHub の Settings → Secrets and variables → Actions に `AWS_DEPLOY_ROLE_ARN` として登録する
3. 以後は `main` に push するだけで、テスト → デプロイが自動で動く

## テスト

```
.venv\Scripts\pip install pytest
.venv\Scripts\python -m pytest -q tests
```

AWS や外部サービスにはつながずに、計算・料金・Markdown の安全性・家計簿・道具の設定などを確かめます。

## クレジット

Powered by ホットペッパーグルメ Webサービス ／ Supported by Rakuten Developers ／ 天気予報は気象庁のデータを利用しています。

## ライセンス

MIT License（[LICENSE](LICENSE)）

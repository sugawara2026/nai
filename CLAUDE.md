# NAI

## 概要

Amazon Bedrock（Claude など）を使った、個人用の AI チャットアプリ。
Flask を AWS Lambda（関数 URL・ストリーミング）で動かす。Python 3.12、東京リージョン（ap-northeast-1）。
家計簿・バトラー（天気、予定など）・AIデジタル部（AI がアプリを作る）の機能もある。

| 場所 | 内容 |
|---|---|
| `src/web/app.py` | Flask 本体（画面と API の入口） |
| `src/web/config.py` | 使うモデル・料金の計算・AI への指示の設定 |
| `src/web/templates/index.html` | 画面（HTML / JavaScript） |
| `src/web/dept*.py` | AIデジタル部 |
| `src/web/` のほかの `.py` | 機能ごとの部品（役割は各ファイルの先頭に書いてある） |
| `src/cost/` | AWS の請求額を毎日取る Lambda |
| `tests/` | pytest のテスト |
| `tools/` | ビルド、モデル確認、インストール用 |
| `deploy/` | GitHub Actions 用と AIデジタル部用の IAM 役割 |
| `template.yaml` | AWS の構成（SAM） |
| `.github/workflows/deploy.yml` | 自動テストと自動デプロイ |

## コマンド

`nai` フォルダで、PowerShell から実行する。

```powershell
# 準備（初回だけ）
python -m venv .venv
.venv\Scripts\pip install -r src\web\requirements-local.txt
.venv\Scripts\pip install pytest

# 起動（ログインなし。http://127.0.0.1:5000 を開く。止めるときは Ctrl+C）
.venv\Scripts\python src\web\app.py

# テスト（AWS にはつながらない）
.venv\Scripts\python -m pytest -q tests

# 使えるモデルの確認（AWS へのログインが必要。1モデル 0.1 円未満の料金がかかる）
.venv\Scripts\python tools\check_models.py
```

- PC で起動しても、チャットや保存は本物の AWS（Bedrock・DynamoDB・S3）を使う。料金がかかり、本番のデータも変わる
- Windows では、次の4件のテストが失敗する（Linux 用のコマンドを使うため。2026-12-30 に確認）。これ以外の失敗は、変更が原因でないか調べる
  - `test_check_runs_real_tests`
  - `test_flow_fixes_until_tests_pass`
  - `test_review_fail_goes_back_through_tests`
  - `test_review_limit_and_one_more_round`

## 進め方

- 返答とコードのコメントは日本語で書く
- 手順は、押す場所と入力内容まで1つずつ説明する
- 大きな変更は、先に計画を見せて確認を取る
- 頼まれた範囲だけを変更する
- 分からないことは推測せず、調べるか質問する
- 動作を確認するまで「完了」と言わない

## 注意

- **main に push すると、自動で本番に反映される。push の前に必ず確認を取る**
  （テストに通ると、そのままデプロイされる。`.md` と `docs/` だけの変更では動かない）
- **リポジトリは公開。** API キー、AWS アカウント ID、個人情報を書かない（コミットメッセージにも）
  - 外部サービスの鍵は、Parameter Store（`/nai/...`）に置く
- AWS 料金は月 3,000 円以内。料金が増える変更は、事前に知らせる
- 確認なしで削除しない（ファイル、AWS のリソース、データのどれも）

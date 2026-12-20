#!/usr/bin/env bash
# NAI を、自分の AWS アカウントに入れる（または新しい版に更新する）
#
# AWS CloudShell（東京リージョン）で、nai フォルダの中から実行する:
#     bash tools/install.sh
#
# やること:
#   1. 必要な道具（SAM CLI）があるか確かめる
#   2. Bedrock の Claude が、このアカウントで使えるか確かめる
#   3. ログイン用の秘密の鍵を作る（初回だけ）
#   4. NAI を組み立てて、AWS に送る（10分ほど）
#   5. ログインするユーザーを作る（初回だけ。仮パスワードがメールで届く）
#   6. 毎朝のお知らせメールを申し込む（希望したときだけ）
# 何度実行しても大丈夫。2回目以降は「更新」になる。
set -euo pipefail

REGION="ap-northeast-1"
STACK="${NAI_STACK:-nai}"
export AWS_REGION="$REGION" AWS_DEFAULT_REGION="$REGION"
cd "$(dirname "$0")/.."

say()  { printf '\n\033[1;34m== %s\033[0m\n' "$*"; }
ok()   { printf '\033[1;32m  OK\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m  注意\033[0m %s\n' "$*"; }
fail() { printf '\n\033[1;31m  エラー\033[0m %s\n' "$*"; exit 1; }

# ---- 1. 道具 ----
say "1/6 必要な道具を確かめています"
command -v aws >/dev/null || fail "AWS CLI がありません。AWS CloudShell で実行してください。"
command -v python3 >/dev/null || fail "Python 3 がありません。AWS CloudShell で実行してください。"
if ! command -v sam >/dev/null; then
  warn "SAM CLI がないので入れます（1〜2分）"
  python3 -m pip install --user --quiet aws-sam-cli
  export PATH="$HOME/.local/bin:$PATH"
  command -v sam >/dev/null || fail "SAM CLI を入れられませんでした。"
fi
ACCOUNT=$(aws sts get-caller-identity --query Account --output text) || fail "AWS にログインしていません。"
ok "AWS アカウント ${ACCOUNT:0:4}******** / リージョン $REGION"

# ---- 2. Bedrock ----
say "2/6 Bedrock の Claude が使えるか確かめています"
check_model() {
  aws bedrock-runtime converse --model-id "$1" \
    --messages '[{"role":"user","content":[{"text":"hi"}]}]' \
    --inference-config '{"maxTokens":5}' >/dev/null 2>/tmp/nai-bedrock-err
}
BEDROCK_OK=1
for m in jp.anthropic.claude-haiku-4-5-20251001-v1:0 jp.anthropic.claude-sonnet-4-6; do
  if check_model "$m"; then
    ok "$m"
  else
    BEDROCK_OK=0
    warn "$m が使えません: $(head -c 300 /tmp/nai-bedrock-err)"
  fi
done
if [ "$BEDROCK_OK" = 0 ]; then
  cat <<'EOS'

  Claude がまだ使えません。次を確かめてから、もう一度このコマンドを実行してください。
   - AWS の画面で「Amazon Bedrock」を開き、Claude を初めて使うときの
     「ユースケースの申請（use case details）」を出す（数分で使えるようになります）
   - 無料プランのアカウントで使えない場合は、有料プランへの切り替えが必要なことがあります
  （くわしくは INSTALL.md の「Claude が使えないとき」）
EOS
  read -r -p "  このまま続けますか？ NAI は入りますが、AI は答えません [y/N] " ans
  [[ "$ans" =~ ^[Yy]$ ]] || exit 1
fi

# ---- 3. 秘密の鍵 ----
say "3/6 ログイン用の秘密の鍵を用意しています"
if aws ssm get-parameter --name /nai/flask-secret-key >/dev/null 2>&1; then
  ok "作成済み"
else
  aws ssm put-parameter --name /nai/flask-secret-key --type SecureString \
    --value "$(python3 -c 'import secrets; print(secrets.token_hex(32))')" >/dev/null
  ok "作りました（/nai/flask-secret-key）"
fi

# ---- 4. 組み立てと送信 ----
say "4/6 NAI を組み立てています"
python3 tools/build_web.py
say "4/6 AWS に送っています（初回は10分ほどかかります。画面はそのままにしてください）"
sam deploy --stack-name "$STACK" --region "$REGION" --resolve-s3 --s3-prefix "$STACK" \
  --capabilities CAPABILITY_IAM --no-confirm-changeset --no-fail-on-empty-changeset

out() {
  aws cloudformation describe-stacks --stack-name "$STACK" \
    --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text
}
APP_URL=$(out AppUrl)
POOL_ID=$(out UserPoolId)
TOPIC_ARN=$(out BriefingTopicArn)
ok "NAI の URL: $APP_URL"

# ---- 5. ユーザー ----
say "5/6 ログインするユーザー"
USERS=$(aws cognito-idp list-users --user-pool-id "$POOL_ID" --query 'length(Users)' --output text)
EMAIL=""
if [ "$USERS" != "0" ]; then
  ok "ユーザーは作成済みです（$USERS 人）"
else
  read -r -p "  ログインに使うメールアドレスを入力してください: " EMAIL
  [ -n "$EMAIL" ] || fail "メールアドレスが空です。もう一度実行してください。"
  aws cognito-idp admin-create-user --user-pool-id "$POOL_ID" --username "$EMAIL" \
    --user-attributes Name=email,Value="$EMAIL" Name=email_verified,Value=true \
    --desired-delivery-mediums EMAIL >/dev/null
  ok "作りました。$EMAIL に仮パスワードのメールが届きます"
fi

# ---- 6. 毎朝のお知らせメール ----
say "6/6 毎朝のお知らせメール（あとで NAI の 🎩 から届く時刻を決められます）"
SUBS=$(aws sns list-subscriptions-by-topic --topic-arn "$TOPIC_ARN" --query 'length(Subscriptions)' --output text)
if [ "$SUBS" != "0" ]; then
  ok "申し込み済みです"
else
  read -r -p "  お知らせをメールで受け取りますか？ [y/N] " ans
  if [[ "$ans" =~ ^[Yy]$ ]]; then
    [ -n "$EMAIL" ] || read -r -p "  受け取るメールアドレス: " EMAIL
    aws sns subscribe --topic-arn "$TOPIC_ARN" --protocol email --notification-endpoint "$EMAIL" >/dev/null
    ok "AWS から確認メールが届きます。メールの「Confirm subscription」を押してください"
  else
    ok "申し込みませんでした（あとで受け取りたくなったら、もう一度このコマンドを実行してください）"
  fi
fi

cat <<EOS

$(printf '\033[1;32m')完了しました！$(printf '\033[0m')

  NAI の URL : $APP_URL
  （スマホのブラウザでも開けます。ブックマークしておきましょう）

  初めてのログイン:
   1. 上の URL を開く
   2. メールに届いたメールアドレスと仮パスワードでログイン
   3. 新しいパスワード（12文字以上・大文字・小文字・数字を入れる）を決める

  新しい版に更新するとき:
   cd ~/nai && git pull && bash tools/install.sh
EOS

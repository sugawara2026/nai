"""NAI: Bedrock の Claude と会話するチャット画面（Flask）

自分の PC で動かすとき（ログインなし）:
    .venv\\Scripts\\python src\\web\\app.py
ブラウザで http://127.0.0.1:5000 を開く

AWS 上では lambda_handler.py から起動され、Cognito のログインが必要になる。
"""
import os
import secrets
from datetime import timedelta

import boto3
from botocore.exceptions import BotoCoreError, ClientError, NoCredentialsError
from flask import Flask, jsonify, render_template, request, session

import config
from auth import auth_enabled, bp as auth_bp, login_required
from markdown_render import to_html

app = Flask(__name__)
app.register_blueprint(auth_bp)


def load_secret_key():
    """Cookie を改ざんされないようにするための秘密の鍵を用意する"""
    if not auth_enabled():
        return secrets.token_hex(32)  # 自分の PC で動かすときは毎回作る
    ssm = boto3.client("ssm")
    param = ssm.get_parameter(Name=os.environ["NAI_SECRET_KEY_PARAM"], WithDecryption=True)
    return param["Parameter"]["Value"]


app.config.update(
    SECRET_KEY=load_secret_key(),
    PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=auth_enabled(),
)

_bedrock = None


def bedrock():
    """Bedrock に接続する部品（1回作ったら使い回す）"""
    global _bedrock
    if _bedrock is None:
        _bedrock = boto3.client("bedrock-runtime", region_name=config.REGION)
    return _bedrock


@app.get("/")
@login_required
def index():
    """チャット画面を表示する"""
    return render_template(
        "index.html",
        model_name=config.MODEL_NAME,
        user=session.get("user", ""),
        auth_enabled=auth_enabled(),
    )


def check_messages(messages):
    """画面から届いた会話の中身をチェックする。問題があればエラー文を返す"""
    if not isinstance(messages, list) or not messages:
        return "会話の内容が空です。"
    if len(messages) > config.MAX_MESSAGES:
        return f"会話が長くなりすぎました（{config.MAX_MESSAGES} 発言まで）。「新しい会話」で始め直してください。"
    expected = "user"
    for m in messages:
        if not isinstance(m, dict) or m.get("role") != expected:
            return "会話の順番が正しくありません。「新しい会話」で始め直してください。"
        text = m.get("text")
        if not isinstance(text, str) or not text.strip():
            return "空のメッセージは送れません。"
        if len(text) > config.MAX_CHARS_PER_MESSAGE:
            return f"1つのメッセージは {config.MAX_CHARS_PER_MESSAGE} 文字までです。"
        expected = "assistant" if expected == "user" else "user"
    if messages[-1]["role"] != "user":
        return "最後はあなたの発言である必要があります。"
    return None


# Bedrock のエラーを、わかりやすい日本語に置き換える表
ERROR_MESSAGES = {
    "AccessDeniedException": "モデルを使う権限がありません。Claude の利用申請（利用目的フォーム）が済んでいるか確認してください。",
    "ValidationException": "リクエストの内容が受け付けられませんでした。config.py のモデル ID が正しいか確認してください。",
    "ResourceNotFoundException": "モデルが見つかりません。config.py のモデル ID が正しいか確認してください。",
    "ThrottlingException": "混み合っています。少し待ってからもう一度送ってください。",
    "ServiceUnavailableException": "Bedrock が一時的に使えません。少し待ってからもう一度送ってください。",
    "ModelTimeoutException": "回答に時間がかかりすぎました。もう一度送ってください。",
}


@app.post("/api/chat")
@login_required
def chat():
    """画面から会話を受け取り、Claude の回答を返す"""
    if not config.MODEL_ID:
        return jsonify(error="config.py の MODEL_ID が空です。モデル ID を設定してください。"), 500

    data = request.get_json(silent=True) or {}
    messages = data.get("messages")
    problem = check_messages(messages)
    if problem:
        return jsonify(error=problem), 400

    try:
        response = bedrock().converse(
            modelId=config.MODEL_ID,
            system=[{"text": config.SYSTEM_PROMPT}],
            messages=[{"role": m["role"], "content": [{"text": m["text"]}]} for m in messages],
            inferenceConfig={"maxTokens": config.MAX_TOKENS},
        )
    except NoCredentialsError:
        return jsonify(error="AWS にログインしていません。ターミナルで aws login を実行してください。"), 500
    except ClientError as e:
        code = e.response.get("Error", {}).get("Code", "")
        detail = e.response.get("Error", {}).get("Message", "")
        message = ERROR_MESSAGES.get(code, "Bedrock でエラーが起きました。")
        app.logger.warning("Bedrock error %s: %s", code, detail)
        return jsonify(error=f"{message}（{code}）"), 502
    except BotoCoreError as e:
        app.logger.warning("AWS connection error: %s", e)
        return jsonify(error="AWS に接続できませんでした。aws login をやり直すか、ネットワークを確認してください。"), 502

    blocks = response["output"]["message"]["content"]
    reply = "".join(b.get("text", "") for b in blocks)
    usage = response.get("usage", {})
    return jsonify(reply=reply, reply_html=to_html(reply), usage=usage)


if __name__ == "__main__":
    # 自分の PC だけから開けるように 127.0.0.1 で起動する
    app.run(host="127.0.0.1", port=5000, debug=True)

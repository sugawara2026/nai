"""NAI: Bedrock の Claude と会話するチャット画面（Flask）

自分の PC で動かすとき（ログインなし）:
    .venv\\Scripts\\python src\\web\\app.py
ブラウザで http://127.0.0.1:5000 を開く

AWS 上では lambda_handler.py から起動され、Cognito のログインが必要になる。
"""
import json
import os
import re
import secrets
from datetime import datetime, timedelta, timezone

import boto3
from botocore.exceptions import BotoCoreError, ClientError, NoCredentialsError
from flask import (
    Flask, Response, abort, jsonify, redirect, render_template, request, session, stream_with_context,
)

import config
import files
import projects
import store
from auth import auth_enabled, bp as auth_bp, login_required
from markdown_render import to_html

JST = timezone(timedelta(hours=9))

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
    MAX_CONTENT_LENGTH=5 * 1024 * 1024,  # アップロードは 5MB まで受け付ける（ファイル本体は 4MB まで）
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
        models=public_models(),
        default_model_id=config.DEFAULT_MODEL_ID,
        user=session.get("user", ""),
        auth_enabled=auth_enabled(),
    )


def public_models():
    """画面に渡すモデルの一覧（出力 1,000 文字あたりのおおよその料金も付ける）"""
    result = []
    for m in config.MODELS:
        # 日本語はおおよそ 1 文字 ≒ 1 トークンとして計算する
        per_1000_chars = 1000 * m["output_usd"] / 1_000_000 * config.USD_JPY
        result.append({**m, "jpy_per_1000_chars": round(per_1000_chars, 1)})
    return result


def jpy(micro):
    """100万分の1ドル → 円（小数第2位まで）"""
    return round(config.micro_usd_to_jpy(micro), 2)


# 1回の問い合わせで Claude に渡せるファイルの上限（超えた分は古いものから省略する）
MAX_DOCUMENTS_PER_REQUEST = 5
MAX_IMAGES_PER_REQUEST = 20


def build_messages(past, text, attached, project_files):
    """Claude に送る会話を組み立てる

    - これまでの発言（新しい方から最大 MAX_MESSAGES 件）。前に添付したファイルも、もう一度渡す
    - 今回の発言。プロジェクトの参考ファイルと、今回の添付ファイルを、文章の前に付ける
    - ファイルの数が上限を超えたら、古い発言のファイルから省略する
    """
    items = past[-config.MAX_MESSAGES:]
    while items and items[0]["role"] != "user":
        items = items[1:]  # Claude には、あなたの発言から始まる形で渡す必要がある

    # まずは「どのファイルを付けるか」だけを並べる（中身はあとで、必要な分だけ S3 から読む）
    plan = []
    for m in items:
        if m["role"] == "user" and m.get("file_ids"):
            found = [f for f in (files.get(fid) for fid in m["file_ids"]) if f]
            note = ""
            if len(found) < len(m["file_ids"]):
                note = f"\n\n（添付ファイル {len(m['file_ids']) - len(found)} 件は削除されたため、読めません）"
            plan.append(("user", found, m["text"] + note))
        else:
            plan.append((m["role"], [], m["text"]))
    plan.append(("user", list(project_files) + list(attached), text))

    # 新しい発言から順に数えて、上限を超えたファイルは「省略しました」という文に置き換える
    docs = images = 0
    keep = set()
    for i in range(len(plan) - 1, -1, -1):
        for f in plan[i][1]:
            kind = files.ALLOWED[f["ext"]][0]
            if kind == "image" and images < MAX_IMAGES_PER_REQUEST:
                images += 1
                keep.add((i, f["file_id"]))
            elif kind == "document" and docs < MAX_DOCUMENTS_PER_REQUEST:
                docs += 1
                keep.add((i, f["file_id"]))

    # 実際に Claude に送る形にする（文書の名前は、1回の問い合わせの中で重ならないよう通し番号にする）
    messages, number = [], 0
    for i, (role, file_items, body) in enumerate(plan):
        blocks, skipped = [], []
        for f in file_items:
            if (i, f["file_id"]) in keep:
                number += 1
                blocks.append(files.content_block(f, number))
            else:
                skipped.append(f["name"])
        if skipped:
            body += "\n\n（ファイル「" + "」「".join(skipped) + "」は、数の上限のため省略しました）"
        blocks.append({"text": body})
        messages.append({"role": role, "content": blocks})
    return messages


def system_prompt(project):
    """AI への指示。プロジェクトの会話なら、プロジェクトの指示文も足す"""
    prompt = config.SYSTEM_PROMPT
    if project and project.get("instructions", "").strip():
        prompt += "\n\n# このプロジェクトでの指示\n" + project["instructions"].strip()
    return prompt


# Bedrock のエラーを、わかりやすい日本語に置き換える表
ERROR_MESSAGES = {
    "AccessDeniedException": "モデルを使う権限がありません。Claude の利用申請（利用目的フォーム）が済んでいるか確認してください。",
    "ValidationException": "リクエストの内容が受け付けられませんでした。config.py のモデル ID が正しいか確認してください。",
    "ResourceNotFoundException": "モデルが見つかりません。このアカウントで使えるモデルか、tools\\check_models.py で確認してください。",
    "ThrottlingException": "混み合っています。少し待ってからもう一度送ってください。",
    "ServiceUnavailableException": "Bedrock が一時的に使えません。少し待ってからもう一度送ってください。",
    "ModelTimeoutException": "回答に時間がかかりすぎました。もう一度送ってください。",
}


def aws_error_message(e, what):
    """AWS のエラーを、画面に出す日本語のメッセージと状態コードに変える"""
    if isinstance(e, NoCredentialsError):
        return "AWS にログインしていません。ターミナルで aws login を実行してください。", 500
    if isinstance(e, ClientError):
        code = e.response.get("Error", {}).get("Code", "")
        detail = e.response.get("Error", {}).get("Message", "")
        app.logger.warning("%s error %s: %s", what, code, detail)
        if what == "Bedrock":
            message = ERROR_MESSAGES.get(code, "Bedrock でエラーが起きました。")
        else:
            message = f"{what} でエラーが起きました。"
        return f"{message}（{code}）", 502
    app.logger.warning("AWS connection error: %s", e)
    return "AWS に接続できませんでした。aws login をやり直すか、ネットワークを確認してください。", 502


def aws_error(e, what):
    message, status = aws_error_message(e, what)
    return jsonify(error=message), status


def valid_id(conversation_id):
    return isinstance(conversation_id, str) and re.fullmatch(r"[0-9a-f]{32}", conversation_id) is not None


@app.get("/api/conversations")
@login_required
def conversations():
    """会話の一覧"""
    try:
        project_id = request.args.get("project_id") or None
        if project_id is not None and not valid_id(project_id):
            abort(400)
        return jsonify(conversations=store.list_conversations(project_id))
    except (BotoCoreError, ClientError) as e:
        return aws_error(e, "DynamoDB")


@app.get("/api/conversations/<conversation_id>")
@login_required
def conversation(conversation_id):
    """1つの会話の中身（発言の一覧）"""
    if not valid_id(conversation_id):
        abort(404)
    try:
        conv = store.get_conversation(conversation_id)
        if not conv:
            return jsonify(error="会話が見つかりません。削除された可能性があります。"), 404
        items = store.get_messages(conversation_id)
    except (BotoCoreError, ClientError) as e:
        return aws_error(e, "DynamoDB")
    names = {m["id"]: m["name"] for m in config.MODELS}
    messages = []
    for m in items:
        msg = {"role": m["role"], "text": m["text"], "html": ""}
        if m["role"] == "user" and m.get("file_ids"):
            msg["files"] = []
            for fid in m["file_ids"]:
                item = files.get(fid)
                msg["files"].append({"id": fid, "name": item["name"] if item else "（削除済み）"})
        if m["role"] == "assistant":
            msg["html"] = to_html(m["text"])
            msg["cost_jpy"] = jpy(int(m.get("cost_micro_usd", 0)))
            msg["model_name"] = names.get(m.get("model_id", ""), m.get("model_id", ""))
        messages.append(msg)
    return jsonify(
        id=conversation_id, title=conv.get("title", ""), messages=messages,
        model_id=conv.get("model_id", ""), total_jpy=jpy(int(conv.get("cost_micro_usd", 0))),
        project_id=conv.get("project_id"),
    )


@app.patch("/api/conversations/<conversation_id>")
@login_required
def rename(conversation_id):
    """会話のタイトルを変える"""
    if not valid_id(conversation_id):
        abort(404)
    title = ((request.get_json(silent=True) or {}).get("title") or "").strip()
    if not title or len(title) > 100:
        return jsonify(error="タイトルは1〜100文字で入力してください。"), 400
    try:
        store.rename_conversation(conversation_id, title)
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return jsonify(error="会話が見つかりません。削除された可能性があります。"), 404
        return aws_error(e, "DynamoDB")
    except BotoCoreError as e:
        return aws_error(e, "DynamoDB")
    return jsonify(ok=True, title=title)


@app.delete("/api/conversations/<conversation_id>")
@login_required
def delete(conversation_id):
    """会話を削除する"""
    if not valid_id(conversation_id):
        abort(404)
    try:
        store.delete_conversation(conversation_id)
    except (BotoCoreError, ClientError) as e:
        return aws_error(e, "DynamoDB")
    return jsonify(ok=True)


def check_project_input(data):
    """プロジェクトの入力をチェックする。(名前, 指示文, ファイルID の一覧, エラー文) を返す"""
    name = (data.get("name") or "").strip()
    instructions = (data.get("instructions") or "").strip()
    file_ids = data.get("file_ids") or []
    if not name or len(name) > projects.MAX_NAME:
        return None, None, None, f"名前は1〜{projects.MAX_NAME}文字で入力してください。"
    if len(instructions) > projects.MAX_INSTRUCTIONS:
        return None, None, None, f"指示文は {projects.MAX_INSTRUCTIONS} 文字までです。"
    if not isinstance(file_ids, list) or len(file_ids) > projects.MAX_FILES \
            or not all(valid_id(f) for f in file_ids):
        return None, None, None, f"参考ファイルは {projects.MAX_FILES} 件までです。"
    return name, instructions, list(dict.fromkeys(file_ids)), None


@app.get("/api/projects")
@login_required
def project_list():
    """プロジェクトの一覧（名前順）"""
    try:
        return jsonify(projects=projects.list_all())
    except (BotoCoreError, ClientError) as e:
        return aws_error(e, "DynamoDB")


@app.post("/api/projects")
@login_required
def project_create():
    """プロジェクトを作る"""
    name, instructions, file_ids, problem = check_project_input(request.get_json(silent=True) or {})
    if problem:
        return jsonify(error=problem), 400
    try:
        return jsonify(project=projects.create(name, instructions, file_ids))
    except (BotoCoreError, ClientError) as e:
        return aws_error(e, "DynamoDB")


@app.patch("/api/projects/<project_id>")
@login_required
def project_update(project_id):
    """プロジェクトの名前・指示文・参考ファイルを変える"""
    if not valid_id(project_id):
        abort(404)
    name, instructions, file_ids, problem = check_project_input(request.get_json(silent=True) or {})
    if problem:
        return jsonify(error=problem), 400
    try:
        projects.update(project_id, name, instructions, file_ids)
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return jsonify(error="プロジェクトが見つかりません。削除された可能性があります。"), 404
        return aws_error(e, "DynamoDB")
    except BotoCoreError as e:
        return aws_error(e, "DynamoDB")
    return jsonify(ok=True)


@app.delete("/api/projects/<project_id>")
@login_required
def project_delete(project_id):
    """プロジェクトを削除する（中の会話は消さず、「プロジェクトなし」に戻す）"""
    if not valid_id(project_id):
        abort(404)
    try:
        store.clear_project(project_id)
        projects.delete(project_id)
    except (BotoCoreError, ClientError) as e:
        return aws_error(e, "DynamoDB")
    return jsonify(ok=True)


@app.get("/api/files")
@login_required
def file_list():
    """ファイルの一覧（新しい順）"""
    try:
        return jsonify(files=files.list_all())
    except (BotoCoreError, ClientError) as e:
        return aws_error(e, "DynamoDB")


@app.post("/api/files")
@login_required
def file_upload():
    """ファイルをアップロードする"""
    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify(error="ファイルが選ばれていません。"), 400
    data = f.read()
    problem = files.check_upload(f.filename, len(data))
    if problem:
        return jsonify(error=problem), 400
    try:
        return jsonify(file=files.save(f.filename, data))
    except (BotoCoreError, ClientError) as e:
        return aws_error(e, "S3")


@app.post("/api/files/from-text")
@login_required
def file_from_text():
    """AI の回答を Markdown ファイルとして保存する"""
    data = request.get_json(silent=True) or {}
    text = data.get("text")
    conversation_id = data.get("conversation_id")
    if not isinstance(text, str) or not text.strip():
        return jsonify(error="保存する内容がありません。"), 400
    if conversation_id is not None and not valid_id(conversation_id):
        conversation_id = None
    name = data.get("name") or ("NAI_" + datetime.now(JST).strftime("%Y%m%d_%H%M%S") + ".md")
    name = re.sub(r'[\\/:*?"<>|]', "_", str(name))[:100]
    if not name.endswith(".md"):
        name += ".md"
    try:
        return jsonify(file=files.save(name, text.encode("utf-8"), kind="output", conversation_id=conversation_id))
    except (BotoCoreError, ClientError) as e:
        return aws_error(e, "S3")


@app.get("/api/files/<file_id>/download")
@login_required
def file_download(file_id):
    """ファイルをダウンロードする（S3 の一時的な URL に移動する）"""
    if not valid_id(file_id):
        abort(404)
    try:
        item = files.get(file_id)
        if not item:
            abort(404)
        return redirect(files.download_url(item))
    except (BotoCoreError, ClientError) as e:
        return aws_error(e, "S3")


@app.delete("/api/files/<file_id>")
@login_required
def file_delete(file_id):
    """ファイルを削除する"""
    if not valid_id(file_id):
        abort(404)
    try:
        files.delete(file_id)
    except (BotoCoreError, ClientError) as e:
        return aws_error(e, "S3")
    return jsonify(ok=True)


@app.errorhandler(413)
def too_large(e):
    return jsonify(error="ファイルが大きすぎます（4MB まで）。"), 413


@app.get("/api/usage")
@login_required
def usage():
    """今月の使用料（Bedrock 分の概算）と、AWS の請求額（1日1回取得）"""
    try:
        u = store.get_monthly_usage()
    except (BotoCoreError, ClientError) as e:
        return aws_error(e, "DynamoDB")
    bill = u["aws_bill_usd"]
    return jsonify(
        month_jpy=jpy(u["bedrock_micro_usd"]),
        budget_jpy=config.BUDGET_JPY,
        aws_bill_jpy=round(float(bill) * config.USD_JPY) if bill is not None else None,
        aws_bill_updated_at=u["aws_bill_updated_at"],
    )


@app.get("/healthz")
def healthz():
    """起動確認用（Lambda Web Adapter が NAI の準備ができたかを確かめる）"""
    return "ok"


def ndjson(obj):
    """1行に1つの JSON を書く形（NDJSON）で、画面に少しずつ送る"""
    return json.dumps(obj, ensure_ascii=False) + "\n"


@app.post("/api/chat")
@login_required
def chat():
    """あなたの発言を受け取り、Claude の回答を少しずつ（ストリーミングで）返して、最後に保存する"""
    data = request.get_json(silent=True) or {}
    model = config.find_model(data.get("model_id") or config.DEFAULT_MODEL_ID)
    if not model:
        return jsonify(error="選ばれたモデルが一覧にありません。画面を再読み込みしてください。"), 400
    text = data.get("text")
    conversation_id = data.get("conversation_id")
    if not isinstance(text, str) or not text.strip():
        return jsonify(error="空のメッセージは送れません。"), 400
    if len(text) > config.MAX_CHARS_PER_MESSAGE:
        return jsonify(error=f"1つのメッセージは {config.MAX_CHARS_PER_MESSAGE} 文字までです。"), 400
    if conversation_id is not None and not valid_id(conversation_id):
        return jsonify(error="会話の指定が正しくありません。"), 400
    file_ids = data.get("file_ids") or []
    if not isinstance(file_ids, list) or len(file_ids) > files.MAX_FILES_PER_MESSAGE \
            or not all(valid_id(f) for f in file_ids):
        return jsonify(error=f"添付できるファイルは {files.MAX_FILES_PER_MESSAGE} 件までです。"), 400
    project_id = data.get("project_id")  # 新しい会話を、このプロジェクトに入れる
    if project_id is not None and not valid_id(project_id):
        return jsonify(error="プロジェクトの指定が正しくありません。"), 400

    # これまでの会話を読み込む（新しい会話なら空）
    try:
        past = []
        if conversation_id:
            conv = store.get_conversation(conversation_id)
            if not conv:
                return jsonify(error="会話が見つかりません。削除された可能性があります。"), 404
            project_id = conv.get("project_id")  # 続きの会話は、会話が入っているプロジェクトを使う
            past = store.get_messages(conversation_id)
        project = projects.get(project_id) if project_id else None
        if project_id and not project:
            project_id = None  # プロジェクトが削除されていたら、プロジェクトなしで続ける
        project_files = [f for f in (files.get(fid) for fid in (project or {}).get("file_ids", [])) if f]
        attached = []
        for fid in file_ids:
            item = files.get(fid)
            if not item:
                return jsonify(error="添付したファイルが見つかりません。削除された可能性があります。"), 404
            attached.append(item)
        history = build_messages(past, text, attached, project_files)
    except (BotoCoreError, ClientError) as e:
        return aws_error(e, "S3/DynamoDB")

    def generate():
        nonlocal conversation_id
        parts, usage = [], {}
        # Claude の回答を、届いた分から順に画面へ送る
        try:
            response = bedrock().converse_stream(
                modelId=model["id"],
                system=[{"text": system_prompt(project)}],
                messages=history,
                inferenceConfig={"maxTokens": config.MAX_TOKENS},
            )
            for event in response["stream"]:
                if "contentBlockDelta" in event:
                    piece = event["contentBlockDelta"]["delta"].get("text", "")
                    if piece:
                        parts.append(piece)
                        yield ndjson({"type": "delta", "text": piece})
                elif "metadata" in event:
                    usage = event["metadata"].get("usage", {})
        except (BotoCoreError, ClientError) as e:
            message, _ = aws_error_message(e, "Bedrock")
            yield ndjson({"type": "error", "error": message})
            return

        reply = "".join(parts)
        input_tokens = usage.get("inputTokens", 0)
        output_tokens = usage.get("outputTokens", 0)
        cost = config.cost_micro_usd(model, input_tokens, output_tokens)
        # 回答が全部届いたら、あなたの発言と回答の両方を保存する
        try:
            title = None
            if not conversation_id:
                conv = store.create_conversation(text, model["id"], project_id)
                conversation_id, title = conv["conversation_id"], conv["title"]
            store.add_exchange(
                conversation_id, text, reply, model["id"], input_tokens, output_tokens, cost, file_ids,
            )
            conversation_total = store.touch_conversation(conversation_id, model["id"], cost)
            month_total = store.add_monthly_usage(cost)
        except (BotoCoreError, ClientError) as e:
            message, _ = aws_error_message(e, "DynamoDB")
            yield ndjson({"type": "error", "error": "回答は届きましたが、保存に失敗しました。" + message})
            return

        yield ndjson({
            "type": "done", "conversation_id": conversation_id, "title": title,
            "reply_html": to_html(reply), "usage": usage, "model_name": model["name"],
            "cost_jpy": jpy(cost), "conversation_jpy": jpy(conversation_total), "month_jpy": jpy(month_total),
        })

    return Response(
        stream_with_context(generate()),
        mimetype="application/x-ndjson",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


if __name__ == "__main__":
    # 自分の PC だけから開けるように 127.0.0.1 で起動する
    app.run(host="127.0.0.1", port=5000, debug=True, threaded=True)

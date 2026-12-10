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

import agents
import butler
import config
import dept
import dept_battle
import dept_deploy
import dept_projects
import dept_talk
import dept_work
import files
import gcal
import todo
import household
import interpret
import outing
import projects
import router
import skills
import store
import tools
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
        # 安いモデルは 0.0 円にならないよう、1円未満は小数2けたまで出す
        result.append({**m, "jpy_per_1000_chars": round(per_1000_chars, 1 if per_1000_chars >= 1 else 2)})
    return result


def jpy(micro):
    """100万分の1ドル → 円（小数第2位まで）"""
    return round(config.micro_usd_to_jpy(micro), 2)


# 1回の問い合わせで Claude に渡せるファイルの上限（超えた分は古いものから省略する）
MAX_DOCUMENTS_PER_REQUEST = 5
MAX_IMAGES_PER_REQUEST = 20


def build_messages(past, text, attached, project_files, images=True, documents=True):
    """Claude に送る会話を組み立てる

    - これまでの発言（新しい方から最大 MAX_MESSAGES 件）。前に添付したファイルも、もう一度渡す
    - 今回の発言。プロジェクトの参考ファイルと、今回の添付ファイルを、文章の前に付ける
    - ファイルの数が上限を超えたら、古い発言のファイルから省略する
    - 画像を見られないモデルには画像を渡さず、文書を読めないモデルには文書を文字にして渡す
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
            if (i, f["file_id"]) not in keep:
                skipped.append(f["name"])
            elif files.ALLOWED[f["ext"]][0] == "image" and not images:
                body += f"\n\n（画像「{f['name']}」は、このモデルでは見られません）"
            elif files.ALLOWED[f["ext"]][0] == "document" and not documents:
                try:
                    content = files.extract_text(f)[:20000]
                    blocks.append({"text": f"【添付ファイル：{f['name']}】\n{content}"})
                except ValueError as e:
                    body += f"\n\n（ファイル「{f['name']}」は、このモデルでは読めません：{e}）"
            else:
                number += 1
                blocks.append(files.content_block(f, number))
        if skipped:
            body += "\n\n（ファイル「" + "」「".join(skipped) + "」は、数の上限のため省略しました）"
        blocks.append({"text": body})
        messages.append({"role": role, "content": blocks})
    return messages


def system_prompt(project, agent=None, context=None):
    """AI への指示。プロジェクトの指示文と、エージェントの役割・スキル・ナレッジも足す"""
    prompt = config.SYSTEM_PROMPT
    if project and project.get("instructions", "").strip():
        prompt += "\n\n# このプロジェクトでの指示\n" + project["instructions"].strip()
    if agent:
        prompt += f"\n\n# あなたの役割\nあなたは「{agent['name']}」というエージェントです。"
        if agent.get("instructions", "").strip():
            prompt += "\n" + agent["instructions"].strip()
        if agent.get("tools"):
            prompt += "\n\n# 道具（ツール）について\n必要なときは、用意された道具を使ってください。"
            prompt += "\n「できない」と答える前に、使える道具で解決できないか必ず考えてください。"
            for key in agent["tools"]:
                hint = tools.PROMPT_HINTS.get(key)
                if hint:
                    prompt += "\n- " + hint
        context = context or {}
        if context.get("skill_list"):
            prompt += "\n\n# 使えるスキル\n依頼に合うスキルがあれば、作業を始める前に load_skill で本文を読み、その手順やひな形に従ってください。"
            for sk in context["skill_list"]:
                prompt += f"\n- {sk['name']}：{sk.get('description') or '（説明なし）'}"
        if context.get("knowledge"):
            prompt += "\n\n# ナレッジ（あなた専用の資料）\n資料に書かれていそうな質問には、答える前に search_knowledge で調べてください。"
            prompt += "答えには、根拠にした資料の名前を添えてください。資料に見つからないことは、推測で断定しないでください。"
            prompt += "\n資料：" + "、".join(f["name"] for f in context["knowledge"])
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
        if what == "Bedrock" and code == "AccessDeniedException" and "not available for this account" in detail:
            message = "このモデルは、このアカウントではまだ使えません（AWS 側で使えるようになるのを待っています）。ほかのモデルを選んでください。"
        elif what == "Bedrock":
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
    try:
        agent_names = {a["id"]: a["name"] for a in agents.list_all()}
    except (BotoCoreError, ClientError) as e:
        return aws_error(e, "DynamoDB")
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
            msg["tools_used"] = list(m.get("tools_used", []))
            if m.get("agent_id"):
                a = agent_names.get(m["agent_id"])
                msg["agent_name"] = a or "（削除されたエージェント）"
        messages.append(msg)
    return jsonify(
        id=conversation_id, title=conv.get("title", ""), messages=messages,
        model_id=conv.get("model_id", ""), total_jpy=jpy(int(conv.get("cost_micro_usd", 0))),
        project_id=conv.get("project_id"), agent_id=conv.get("agent_id") or "",
        auto_route=bool(conv.get("auto_route")),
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


def project_default_agent(data):
    agent_id = data.get("default_agent_id") or ""
    return agent_id if agent_id == "auto" or valid_id(agent_id) else ""


def check_skill_input(data):
    name = (data.get("name") or "").strip()
    description = (data.get("description") or "").strip()
    body = (data.get("body") or "").strip()
    if not name or len(name) > skills.MAX_NAME:
        return None, f"名前は1〜{skills.MAX_NAME}文字で入力してください。"
    if len(description) > skills.MAX_DESCRIPTION:
        return None, f"説明は {skills.MAX_DESCRIPTION} 文字までです。"
    if not body or len(body) > skills.MAX_BODY:
        return None, f"本文は1〜{skills.MAX_BODY}文字で入力してください。"
    return {"name": name, "description": description, "body": body}, None


@app.get("/api/skills")
@login_required
def skill_list():
    try:
        return jsonify(skills=skills.list_all())
    except (BotoCoreError, ClientError) as e:
        return aws_error(e, "DynamoDB")


@app.post("/api/skills")
@login_required
def skill_create():
    values, problem = check_skill_input(request.get_json(silent=True) or {})
    if problem:
        return jsonify(error=problem), 400
    try:
        if any(sk["name"] == values["name"] for sk in skills.list_all()):
            return jsonify(error="同じ名前のスキルがあります。別の名前にしてください。"), 400
        return jsonify(skill=skills.create(**values))
    except (BotoCoreError, ClientError) as e:
        return aws_error(e, "DynamoDB")


@app.patch("/api/skills/<skill_id>")
@login_required
def skill_update(skill_id):
    if not valid_id(skill_id):
        abort(404)
    values, problem = check_skill_input(request.get_json(silent=True) or {})
    if problem:
        return jsonify(error=problem), 400
    try:
        if any(sk["name"] == values["name"] and sk["id"] != skill_id for sk in skills.list_all()):
            return jsonify(error="同じ名前のスキルがあります。別の名前にしてください。"), 400
        skills.update(skill_id, **values)
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return jsonify(error="スキルが見つかりません。削除された可能性があります。"), 404
        return aws_error(e, "DynamoDB")
    except BotoCoreError as e:
        return aws_error(e, "DynamoDB")
    return jsonify(ok=True)


@app.delete("/api/skills/<skill_id>")
@login_required
def skill_delete(skill_id):
    if not valid_id(skill_id):
        abort(404)
    try:
        skills.delete(skill_id)
    except (BotoCoreError, ClientError) as e:
        return aws_error(e, "DynamoDB")
    return jsonify(ok=True)


def check_agent_input(data):
    """エージェントの入力をチェックする。(値の辞書, エラー文) を返す"""
    name = (data.get("name") or "").strip()
    description = (data.get("description") or "").strip()
    instructions = (data.get("instructions") or "").strip()
    model_id = data.get("model_id") or config.DEFAULT_MODEL_ID
    toolbox = data.get("tools") or []
    if not name or len(name) > agents.MAX_NAME:
        return None, f"名前は1〜{agents.MAX_NAME}文字で入力してください。"
    if len(description) > agents.MAX_DESCRIPTION:
        return None, f"説明は {agents.MAX_DESCRIPTION} 文字までです。"
    if len(instructions) > agents.MAX_INSTRUCTIONS:
        return None, f"役割（指示文）は {agents.MAX_INSTRUCTIONS} 文字までです。"
    if not config.find_model(model_id):
        return None, "モデルが一覧にありません。"
    if not isinstance(toolbox, list) or any(t not in tools.TOOLBOX_KEYS for t in toolbox):
        return None, "道具の指定が正しくありません。"
    skill_ids = data.get("skills") or []
    if not isinstance(skill_ids, list) or len(skill_ids) > agents.MAX_SKILLS \
            or not all(valid_id(x) for x in skill_ids):
        return None, f"スキルは {agents.MAX_SKILLS} 件までです。"
    knowledge_ids = data.get("knowledge") or []
    if not isinstance(knowledge_ids, list) or len(knowledge_ids) > agents.MAX_KNOWLEDGE \
            or not all(valid_id(x) for x in knowledge_ids):
        return None, f"ナレッジの資料は {agents.MAX_KNOWLEDGE} 件までです。"
    values = {
        "name": name, "description": description, "instructions": instructions,
        "model_id": model_id, "tools": [t for t in tools.TOOLBOX_KEYS if t in toolbox],
        "skills": list(dict.fromkeys(skill_ids)), "knowledge": list(dict.fromkeys(knowledge_ids)),
    }
    return values, None


@app.get("/api/agents")
@login_required
def agent_list():
    """エージェントの一覧（名前順）と、道具箱の一覧"""
    try:
        return jsonify(agents=agents.list_all(), toolbox=[
            {"key": t["key"], "label": t["label"], "description": t["description"]} for t in tools.TOOLBOX
        ])
    except (BotoCoreError, ClientError) as e:
        return aws_error(e, "DynamoDB")


@app.post("/api/agents")
@login_required
def agent_create():
    """エージェントを作る"""
    values, problem = check_agent_input(request.get_json(silent=True) or {})
    if problem:
        return jsonify(error=problem), 400
    try:
        return jsonify(agent=agents.create(**values))
    except (BotoCoreError, ClientError) as e:
        return aws_error(e, "DynamoDB")


@app.patch("/api/agents/<agent_id>")
@login_required
def agent_update(agent_id):
    """エージェントの設定を変える"""
    if not valid_id(agent_id):
        abort(404)
    values, problem = check_agent_input(request.get_json(silent=True) or {})
    if problem:
        return jsonify(error=problem), 400
    try:
        agents.update(agent_id, **values)
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return jsonify(error="エージェントが見つかりません。削除された可能性があります。"), 404
        return aws_error(e, "DynamoDB")
    except BotoCoreError as e:
        return aws_error(e, "DynamoDB")
    return jsonify(ok=True)


@app.post("/api/agents/<agent_id>/copy")
@login_required
def agent_copy(agent_id):
    """エージェントをコピーする（名前に「のコピー」を付ける）"""
    if not valid_id(agent_id):
        abort(404)
    try:
        a = agents.get(agent_id)
        if not a:
            return jsonify(error="エージェントが見つかりません。"), 404
        name = (a["name"] + "のコピー")[:agents.MAX_NAME]
        return jsonify(agent=agents.create(
            name, a.get("description", ""), a.get("instructions", ""), a.get("model_id", ""), a.get("tools", []),
            a.get("skills", []), a.get("knowledge", []),
        ))
    except (BotoCoreError, ClientError) as e:
        return aws_error(e, "DynamoDB")


@app.delete("/api/agents/<agent_id>")
@login_required
def agent_delete(agent_id):
    """エージェントを削除する"""
    if not valid_id(agent_id):
        abort(404)
    try:
        agents.delete(agent_id)
    except (BotoCoreError, ClientError) as e:
        return aws_error(e, "DynamoDB")
    return jsonify(ok=True)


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
    data = request.get_json(silent=True) or {}
    name, instructions, file_ids, problem = check_project_input(data)
    if problem:
        return jsonify(error=problem), 400
    try:
        return jsonify(project=projects.create(name, instructions, file_ids, project_default_agent(data)))
    except (BotoCoreError, ClientError) as e:
        return aws_error(e, "DynamoDB")


@app.patch("/api/projects/<project_id>")
@login_required
def project_update(project_id):
    """プロジェクトの名前・指示文・参考ファイルを変える"""
    if not valid_id(project_id):
        abort(404)
    data = request.get_json(silent=True) or {}
    name, instructions, file_ids, problem = check_project_input(data)
    if problem:
        return jsonify(error=problem), 400
    try:
        projects.update(project_id, name, instructions, file_ids, project_default_agent(data))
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


BUTLER_AGENT = {
    "name": "バトラー",
    "description": "天気・電車の遅れ・ニュースなど、毎日の暮らしの情報を調べて教えてくれる執事",
    "instructions": "あなたは主人に仕える、有能で礼儀正しい執事です。丁寧語で、結論を先に、簡潔にお答えします。"
                    "天気・電車・ニュースなど、今の情報は必ず道具で確かめてからお答えください。"
                    "家計簿の記帳と、支出のご相談も承ります。"
                    "お店・商品・ホテル探しや出張の手配のお手伝いもいたしますが、予約や購入は主人ご自身にお願いします。",
    "tools": ["datetime", "calc", "weather", "news", "train", "household", "gourmet", "shopping", "travel",
              "schedule", "todo"],
}


@app.get("/api/butler")
@login_required
def butler_get():
    """バトラーの設定と、最後のお知らせ"""
    try:
        settings = butler.get_settings()
    except (BotoCoreError, ClientError) as e:
        return aws_error(e, "DynamoDB")
    settings["odpt_ready"] = butler.odpt_ready()
    settings["email_ready"] = bool(butler.TOPIC_ARN)
    settings["keys"] = outing.status()
    try:
        settings["trips"] = outing.list_trips()
    except (BotoCoreError, ClientError):
        settings["trips"] = []
    return jsonify(settings)


@app.get("/api/butler/areas")
@login_required
def butler_areas():
    """天気予報の地域の一覧（気象庁）"""
    try:
        return jsonify(areas=butler.areas())
    except Exception as e:
        return jsonify(error=f"気象庁の地域一覧を取得できませんでした（{e}）"), 502


@app.put("/api/butler")
@login_required
def butler_save():
    """バトラーの設定を保存する。バトラーのエージェントがまだなければ作る"""
    data = request.get_json(silent=True) or {}
    split = lambda v: [x.strip() for x in re.split(r"[,、，\n]", v or "") if x.strip()]  # noqa: E731
    lines, keywords = split(data.get("lines")), split(data.get("keywords"))
    notify_time = str(data.get("notify_time") or "06:30")
    if len(lines) > 10 or any(len(x) > 30 for x in lines):
        return jsonify(error="路線は10個まで、1つ30文字までです。"), 400
    if len(keywords) > 5 or any(len(x) > 30 for x in keywords):
        return jsonify(error="ニュースのキーワードは5個まで、1つ30文字までです。"), 400
    if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", notify_time):
        return jsonify(error="お知らせの時刻は 06:30 のような形で入力してください。"), 400
    try:
        area = next((a for a in butler.areas() if a["code"] == data.get("area_code")), None)
    except Exception as e:
        return jsonify(error=f"気象庁の地域一覧を取得できませんでした（{e}）"), 502
    if not area:
        return jsonify(error="地域を選んでください。"), 400
    try:
        butler.save_settings({
            "area_code": area["code"], "area_name": area["name"], "lines": lines, "keywords": keywords,
            "notify_time": notify_time, "notify_enabled": bool(data.get("notify_enabled")),
        })
        created = False
        existing = next((a for a in agents.list_items() if a["name"] == BUTLER_AGENT["name"]), None)
        if not existing:
            agents.create(
                BUTLER_AGENT["name"], BUTLER_AGENT["description"], BUTLER_AGENT["instructions"],
                config.DEFAULT_MODEL_ID, BUTLER_AGENT["tools"],
            )
            created = True
        else:
            # 新しい版で増えた道具（v10 の家計簿など）を、すでにあるバトラーにも足す
            have = list(existing.get("tools", []))
            missing = [t for t in BUTLER_AGENT["tools"] if t not in have]
            if missing:
                agents.update(
                    existing["agent_id"], existing["name"], existing.get("description", ""),
                    existing.get("instructions", ""), existing.get("model_id", config.DEFAULT_MODEL_ID),
                    have + missing, existing.get("skills", []), existing.get("knowledge", []),
                )
    except (BotoCoreError, ClientError) as e:
        return aws_error(e, "DynamoDB")
    return jsonify(ok=True, agent_created=created)


@app.post("/api/butler/briefing")
@login_required
def butler_briefing():
    """今すぐお知らせを作る（メールにも送るかは選べる）"""
    data = request.get_json(silent=True) or {}
    try:
        text, cost = butler.compose_briefing(bedrock())
        butler.save_briefing(text)
        store.add_monthly_usage(cost)
        emailed = butler.send_email(text) if data.get("email") else False
    except (BotoCoreError, ClientError) as e:
        return aws_error(e, "Bedrock/SNS")
    return jsonify(text=text, emailed=emailed, cost_jpy=jpy(cost))


@app.post("/api/butler/translate")
@login_required
def butler_translate():
    """通訳（v16）：文章を訳す。会話の履歴には残さない"""
    data = request.get_json(silent=True) or {}
    try:
        r = interpret.translate(bedrock(), data.get("text"), str(data.get("to") or "auto"),
                                str(data.get("partner") or "en"))
    except ValueError as e:
        return jsonify(error=str(e)), 400
    except (BotoCoreError, ClientError) as e:
        return aws_error(e, "Bedrock")
    try:
        store.add_monthly_usage(r["cost"])
    except (BotoCoreError, ClientError):
        pass  # 使用料の記録に失敗しても、訳は返す
    return jsonify(text=r["text"], to=r["to"], speech_lang=r["speech_lang"], cost_jpy=jpy(r["cost"]))


# ---- AIデジタル部（v13） ----

@app.get("/api/dept")
@login_required
def dept_get():
    """部員の名簿"""
    try:
        members = dept.get_members()
    except (BotoCoreError, ClientError) as e:
        return aws_error(e, "DynamoDB")
    return jsonify(members=[dept.public(m) for m in members],
                   ready=all(m.get("agent_id") for m in members))


@app.post("/api/dept/setup")
@login_required
def dept_setup():
    """部員のエージェントを作る（まだの人だけ）"""
    try:
        created = dept.setup()
        members = dept.get_members()
    except (BotoCoreError, ClientError) as e:
        return aws_error(e, "DynamoDB")
    return jsonify(created=created, members=[dept.public(m) for m in members], ready=True)


@app.put("/api/dept/members/<member_id>")
@login_required
def dept_member_update(member_id):
    """部員の名前・性格・口ぐせ・モデルを直す"""
    try:
        m = dept.update_member(member_id, request.get_json(silent=True) or {})
    except ValueError as e:
        return jsonify(error=str(e)), 400
    except (BotoCoreError, ClientError) as e:
        return aws_error(e, "DynamoDB")
    if not m:
        return jsonify(error="その部員は見つかりません。"), 404
    return jsonify(member=dept.public(m))


# ---- AIデジタル部：依頼と案件（v13 D2） ----

def _project_out(item, with_history=False):
    out = dept_projects.public(item, with_history)
    out["deploy"] = dept_deploy.public(item)
    if with_history:
        out["files"] = [files.public(f) for f in (files.get(fid) for fid in out["file_ids"]) if f]
    return out


@app.get("/api/dept/projects")
@login_required
def dept_projects_list():
    try:
        items = dept_projects.list_all()
    except (BotoCoreError, ClientError) as e:
        return aws_error(e, "DynamoDB")
    return jsonify(projects=[_project_out(i) for i in items], stages=dept_projects.STAGES,
                   users_choices=dept_projects.USERS_CHOICES)


@app.post("/api/dept/projects")
@login_required
def dept_projects_create():
    """依頼フォームから案件を作る。リーダーが受付のひと言を返し、メールでも知らせる"""
    values = request.get_json(silent=True) or {}
    try:
        for fid in values.get("file_ids") or []:
            if not valid_id(str(fid)) or not files.get(str(fid)):
                return jsonify(error="参考ファイルが見つかりません。削除された可能性があります。"), 400
        item = dept_projects.create(values)
    except ValueError as e:
        return jsonify(error=str(e)), 400
    except (BotoCoreError, ClientError) as e:
        return aws_error(e, "DynamoDB")

    # リーダーの受付のひと言（失敗しても案件はできている）
    try:
        leader = next(m for m in dept.get_members() if m["id"] == "m01")
        model = config.find_model(leader["model_id"]) or config.find_model(config.DEFAULT_MODEL_ID)
        res = bedrock().converse(
            modelId=model["id"],
            messages=[{"role": "user", "content": [{"text": dept_projects.leader_ack_prompt(item, leader)}]}],
            inferenceConfig={"maxTokens": 600},
        )
        text = "".join(b.get("text", "") for b in res["output"]["message"]["content"]).strip()
        usage = res.get("usage", {})
        cost = config.cost_micro_usd(model, usage.get("inputTokens", 0), usage.get("outputTokens", 0))
        store.add_monthly_usage(cost)
        dept_projects.append_history(item["project_id"], leader["id"], leader["name"], text or "受け付けました。")
        dept_projects.add_cost_atomic(item["project_id"], cost, "受付")
    except (BotoCoreError, ClientError, StopIteration) as e:
        app.logger.warning("Leader ack failed: %s", e)
    try:
        item = dept_projects.get(item["project_id"])
        last = item["history"][-1]["text"]
        dept_projects.notify("new project", f"新しい案件「{item['title']}」を受け付けました。\n\n{last}")
    except (BotoCoreError, ClientError) as e:
        app.logger.warning("Notify failed: %s", e)
    # 部員の作業を裏で始める（要件定義へ）
    try:
        if item["status"] == "進行中":
            dept_work.kick(item["project_id"])
    except (BotoCoreError, ClientError) as e:
        app.logger.warning("Kick failed: %s", e)
    return jsonify(project=_project_out(item, with_history=True))


@app.route("/api/dept/projects/<project_id>", methods=["GET", "PUT", "DELETE"])
@login_required
def dept_project_one(project_id):
    if not valid_id(project_id):
        return jsonify(error="案件の指定が正しくありません。"), 400
    try:
        if request.method == "DELETE":
            dept_work.delete_artifacts(project_id)
            dept_projects.delete(project_id)
            return jsonify(ok=True)
        if request.method == "PUT":
            values = request.get_json(silent=True) or {}
            for fid in values.get("file_ids") or []:
                if not valid_id(str(fid)) or not files.get(str(fid)):
                    return jsonify(error="参考ファイルが見つかりません。"), 400
            item, resumed = dept_projects.update_basic(project_id, values)
            if resumed:
                dept_work.kick(project_id)
        else:
            item = dept_projects.get(project_id)
    except ValueError as e:
        return jsonify(error=str(e)), 400
    except (BotoCoreError, ClientError) as e:
        return aws_error(e, "DynamoDB")
    if not item:
        return jsonify(error="その案件は見つかりません。"), 404
    return jsonify(project=_project_out(item, with_history=True))


@app.post("/api/dept/projects/<project_id>/cancel")
@login_required
def dept_project_cancel(project_id):
    if not valid_id(project_id):
        return jsonify(error="案件の指定が正しくありません。"), 400
    try:
        item = dept_projects.cancel(project_id)
    except (BotoCoreError, ClientError) as e:
        return aws_error(e, "DynamoDB")
    if not item:
        return jsonify(error="その案件は見つかりません。"), 404
    return jsonify(project=_project_out(item, with_history=True))


@app.post("/api/dept/projects/<project_id>/<action>")
@login_required
def dept_project_action(project_id, action):
    """部長の操作：承認 / やり直し / コメント / 再開 / このまま完成"""
    if not valid_id(project_id) or action not in (
            "approve", "redo", "comment", "resume", "finish", "deploy", "teardown", "fixtests", "judge"):
        return jsonify(error="操作の指定が正しくありません。"), 400
    data = request.get_json(silent=True) or {}
    try:
        if action == "approve":
            dept_work.approve(project_id, data.get("battle_files"), data.get("battle_models"))
        elif action == "judge":
            dept_battle.judge(project_id, data.get("choice"))
        elif action == "redo":
            dept_work.redo(project_id, data.get("reason"))
        elif action == "resume":
            dept_work.resume(project_id)
        elif action == "finish":
            dept_work.finish_anyway(project_id)
        elif action == "deploy":
            dept_deploy.start(project_id, "deploy", skip_tests=bool(data.get("skip_tests")))
        elif action == "teardown":
            dept_deploy.start(project_id, "delete")
        elif action == "fixtests":
            dept_deploy.fix_from_tests(project_id)
        else:
            text = str(data.get("text", "")).strip()[:2000]
            if not text:
                return jsonify(error="コメントを入力してください。"), 400
            if not dept_projects.get(project_id):
                return jsonify(error="その案件は見つかりません。"), 404
            dept_projects.append_history(project_id, "", "部長", text)
        item = dept_projects.get(project_id)
    except ValueError as e:
        return jsonify(error=str(e)), 400
    except (BotoCoreError, ClientError) as e:
        return aws_error(e, "AWS")
    return jsonify(project=_project_out(item, with_history=True))


@app.get("/api/dept/projects/<project_id>/artifact")
@login_required
def dept_project_artifact(project_id):
    """成果物を1つ読む（?path=docs/requirements.md）"""
    path = request.args.get("path", "")
    if not valid_id(project_id):
        return jsonify(error="案件の指定が正しくありません。"), 400
    try:
        item = dept_projects.get(project_id)
        if not item or path not in (item.get("artifacts") or {}):
            return jsonify(error="その成果物は見つかりません。"), 404
        return jsonify(path=path, text=dept_work.read_artifact(project_id, path))
    except (BotoCoreError, ClientError) as e:
        return aws_error(e, "S3")


@app.get("/api/dept/projects/<project_id>/zip")
@login_required
def dept_project_zip(project_id):
    """成果物をまとめて zip でダウンロードする"""
    if not valid_id(project_id):
        return jsonify(error="案件の指定が正しくありません。"), 400
    try:
        item = dept_projects.get(project_id)
        if not item or not item.get("artifacts"):
            return jsonify(error="ダウンロードできる成果物がまだありません。"), 404
        data = dept_work.make_zip(item)
    except (BotoCoreError, ClientError) as e:
        return aws_error(e, "S3")
    name = "dept-" + datetime.now(JST).strftime("%Y%m%d") + "-" + project_id[:8] + ".zip"
    return Response(data, mimetype="application/zip",
                    headers={"Content-Disposition": f"attachment; filename={name}"})


# ---- AIデジタル部：会議・雑談・部の覚えておくこと（v13 D4） ----

@app.get("/api/dept/talks")
@login_required
def dept_talks_list():
    try:
        talks = [dept_talk.public_talk(t) for t in dept_talk.list_talks()]
        lessons = dept_talk.get_lessons()
        chat = dept_talk.chat_settings()
    except (BotoCoreError, ClientError) as e:
        return aws_error(e, "DynamoDB")
    return jsonify(talks=talks, lessons=lessons, chat=chat)


@app.route("/api/dept/talks/<talk_id>", methods=["GET", "PUT", "DELETE"])
@login_required
def dept_talk_one(talk_id):
    if not valid_id(talk_id):
        return jsonify(error="会議の指定が正しくありません。"), 400
    try:
        if request.method == "DELETE":
            dept_talk.delete_talk(talk_id)
            return jsonify(ok=True)
        if request.method == "PUT":
            dept_talk.update_minutes(talk_id, (request.get_json(silent=True) or {}).get("minutes"))
        item = dept_talk.get_talk(talk_id)
    except ValueError as e:
        return jsonify(error=str(e)), 400
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return jsonify(error="その会議は見つかりません。"), 404
        return aws_error(e, "DynamoDB")
    except BotoCoreError as e:
        return aws_error(e, "DynamoDB")
    if not item:
        return jsonify(error="その会議は見つかりません。"), 404
    return jsonify(talk=dept_talk.public_talk(item, full=True))


@app.route("/api/dept/chat", methods=["POST", "PUT"])
@login_required
def dept_chat():
    """POST：今すぐ雑談させる / PUT：毎日の雑談のオン・オフ"""
    try:
        if request.method == "PUT":
            dept_talk.set_chat_enabled((request.get_json(silent=True) or {}).get("enabled", True))
            return jsonify(chat=dept_talk.chat_settings())
        recent = [p["title"] for p in dept_projects.list_all()[:3]]
        item = dept_talk.run_chat(recent)
    except (BotoCoreError, ClientError) as e:
        return aws_error(e, "AWS")
    return jsonify(talk=dept_talk.public_talk(item, full=True))


@app.route("/api/dept/lessons", methods=["POST"])
@app.route("/api/dept/lessons/<lesson_id>", methods=["DELETE"])
@login_required
def dept_lessons(lesson_id=None):
    """部の覚えておくこと：部長が足す / 消す"""
    try:
        if request.method == "DELETE":
            lessons = dept_talk.delete_lesson(lesson_id)
        else:
            text = str((request.get_json(silent=True) or {}).get("text", "")).strip()
            if not text:
                return jsonify(error="覚えておくことを入力してください。"), 400
            lessons = dept_talk.save_lessons(dept_talk.get_lessons() + [{"text": text, "from": "部長"}])
    except (BotoCoreError, ClientError) as e:
        return aws_error(e, "DynamoDB")
    return jsonify(lessons=lessons)


@app.get("/api/dept/battles")
@login_required
def dept_battles():
    """モデルの対決の成績"""
    try:
        return jsonify(stats=dept_battle.stats(), recent=dept_battle.recent(),
                       default_models=dept_battle.DEFAULT_MODELS)
    except (BotoCoreError, ClientError) as e:
        return aws_error(e, "DynamoDB")


# ---- 予定（Google カレンダー）と TODO（v14） ----

@app.get("/api/schedule")
@login_required
def schedule_get():
    """月の予定（Google カレンダー）・出張・TODO と、接続の状態"""
    month = request.args.get("month") or datetime.now(JST).strftime("%Y-%m")
    try:
        first = datetime.strptime(month + "-01", "%Y-%m-%d")
    except ValueError:
        return jsonify(error="月は 2026-12 のような形で指定してください。"), 400
    last = (first.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
    events, error = [], ""
    if gcal.ready():
        try:
            events = gcal.list_events(first.strftime("%Y-%m-%d"), last.strftime("%Y-%m-%d"))
        except RuntimeError as e:
            error = str(e)
    try:
        trips = outing.list_trips(include_past=True)
        todos = todo.list_todos()
    except (BotoCoreError, ClientError) as e:
        return aws_error(e, "DynamoDB")
    return jsonify(month=month, events=events, error=error, trips=trips, todos=todos,
                   google={"ready": gcal.ready(), "service_account": gcal.service_account_email()})


@app.post("/api/schedule/events")
@login_required
def schedule_add():
    d = request.get_json(silent=True) or {}
    try:
        ev = gcal.add_event(d.get("title"), d.get("start"), d.get("end", ""), d.get("location", ""), d.get("memo", ""))
    except ValueError as e:
        return jsonify(error=str(e)), 400
    except RuntimeError as e:
        return jsonify(error=str(e)), 502
    return jsonify(event=ev)


@app.delete("/api/schedule/events/<path:event_id>")
@login_required
def schedule_delete(event_id):
    try:
        gcal.delete_event(event_id)
    except RuntimeError as e:
        return jsonify(error=str(e)), 502
    return jsonify(ok=True)


@app.route("/api/todos", methods=["GET", "POST"])
@app.route("/api/todos/<todo_id>", methods=["PUT", "DELETE"])
@login_required
def todos_api(todo_id=None):
    d = request.get_json(silent=True) or {}
    try:
        if request.method == "POST":
            todo.add(d.get("title"), d.get("due", ""))
        elif request.method == "PUT":
            if not todo.update(todo_id, d):
                return jsonify(error="その TODO は見つかりません。"), 404
        elif request.method == "DELETE":
            todo.delete(todo_id)
        return jsonify(todos=todo.list_todos())
    except ValueError as e:
        return jsonify(error=str(e)), 400
    except (BotoCoreError, ClientError) as e:
        return aws_error(e, "DynamoDB")


# ---- 出張の予定（v11） ----

@app.post("/api/trips")
@login_required
def trip_add():
    d = request.get_json(silent=True) or {}
    try:
        trip = outing.add_trip(d.get("start"), d.get("end"), d.get("area_name"), d.get("place"), d.get("note"))
    except ValueError as e:
        return jsonify(error=str(e)), 400
    except (BotoCoreError, ClientError) as e:
        return aws_error(e, "DynamoDB")
    return jsonify(trip=trip, trips=outing.list_trips())


@app.delete("/api/trips/<trip_id>")
@login_required
def trip_delete(trip_id):
    try:
        outing.delete_trip(trip_id)
        return jsonify(trips=outing.list_trips())
    except (BotoCoreError, ClientError) as e:
        return aws_error(e, "DynamoDB")


# ---- 家計簿（v10） ----

RECEIPT_FORMATS = {"jpg": "jpeg", "jpeg": "jpeg", "png": "png", "webp": "webp", "gif": "gif"}
RECEIPT_MAX_BYTES = 3_750_000


@app.get("/api/household")
@login_required
def household_get():
    """月の記録・集計と、分類・予算の設定"""
    try:
        month = household.check_month(request.args.get("month"))
        settings = household.get_settings()
        entries = household.list_month(month)
        summary = household.summary(month, entries=entries, settings=settings)
    except ValueError as e:
        return jsonify(error=str(e)), 400
    except (BotoCoreError, ClientError) as e:
        return aws_error(e, "DynamoDB")
    return jsonify(month=month, entries=entries, summary=summary, settings=settings)


@app.post("/api/household")
@login_required
def household_add():
    """記録を1件追加する"""
    d = request.get_json(silent=True) or {}
    try:
        entry = household.add(d.get("date"), d.get("kind"), d.get("amount"), d.get("category"), d.get("memo"),
                              source="receipt" if d.get("source") == "receipt" else "manual")
    except ValueError as e:
        return jsonify(error=str(e)), 400
    except (BotoCoreError, ClientError) as e:
        return aws_error(e, "DynamoDB")
    return jsonify(entry=entry)


@app.route("/api/household/<month>/<entry_id>", methods=["PUT", "DELETE"])
@login_required
def household_entry(month, entry_id):
    """記録を直す・消す"""
    try:
        if request.method == "DELETE":
            household.delete(month, entry_id)
            return jsonify(ok=True)
        entry = household.update(month, entry_id, request.get_json(silent=True) or {})
    except ValueError as e:
        return jsonify(error=str(e)), 400
    except (BotoCoreError, ClientError) as e:
        return aws_error(e, "DynamoDB")
    if not entry:
        return jsonify(error="その記録は見つかりません。"), 404
    return jsonify(entry=entry)


@app.put("/api/household/settings")
@login_required
def household_settings():
    """分類と予算を保存する"""
    d = request.get_json(silent=True) or {}
    try:
        settings = household.save_settings(d.get("expense") or [], d.get("income") or [])
    except (ValueError, TypeError) as e:
        return jsonify(error=str(e) or "入力が正しくありません。"), 400
    except (BotoCoreError, ClientError) as e:
        return aws_error(e, "DynamoDB")
    return jsonify(settings=settings)


@app.post("/api/household/receipt")
@login_required
def household_receipt():
    """レシートの写真を AI に読ませて、記録の下書きを作る（保存はしない）"""
    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify(error="写真を選んでください。"), 400
    ext = f.filename.rsplit(".", 1)[-1].lower() if "." in f.filename else ""
    image_format = RECEIPT_FORMATS.get(ext)
    if not image_format:
        return jsonify(error="写真は JPEG・PNG・WebP・GIF に対応しています。"), 400
    data = f.read()
    if not data or len(data) > RECEIPT_MAX_BYTES:
        return jsonify(error="写真が大きすぎます（3.75MB まで）。"), 400
    try:
        draft, cost = household.read_receipt(bedrock(), data, image_format)
        store.add_monthly_usage(cost)
    except (BotoCoreError, ClientError) as e:
        return aws_error(e, "Bedrock")
    if "error" in draft:
        return jsonify(error=draft["error"], cost_jpy=jpy(cost)), 422
    return jsonify(draft=draft, cost_jpy=jpy(cost))


@app.get("/api/household/csv")
@login_required
def household_csv():
    """月の記録を CSV でダウンロードする"""
    try:
        month = household.check_month(request.args.get("month"))
        body = household.to_csv(month)
    except ValueError as e:
        return jsonify(error=str(e)), 400
    except (BotoCoreError, ClientError) as e:
        return aws_error(e, "DynamoDB")
    return Response(body, mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename=household-{month}.csv"})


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


# 1回の質問で、AI が道具を使ってよい最大の回数（使いすぎ・無限ループ防止）
MAX_TOOL_ROUNDS = 6


@app.post("/api/chat")
@login_required
def chat():
    """あなたの発言を受け取り、Claude の回答を少しずつ（ストリーミングで）返して、最後に保存する

    エージェントを選んでいるときは、AI が道具を使いたいと言ったら NAI が実行して結果を返し、
    AI がそれを見て答えを続ける（これを最大 MAX_TOOL_ROUNDS 回くり返す）。
    """
    data = request.get_json(silent=True) or {}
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
    agent_id = data.get("agent_id") or None  # 使うエージェント（なしでもよい。"auto" ならおまかせ）
    auto = agent_id == "auto"
    if auto:
        agent_id = None
    if agent_id is not None and not valid_id(agent_id):
        return jsonify(error="エージェントの指定が正しくありません。"), 400

    # これまでの会話・プロジェクト・エージェントを読み込む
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
        agent = agents.get(agent_id) if agent_id else None
        if agent_id and not agent:
            return jsonify(error="選んだエージェントが見つかりません。削除された可能性があります。"), 404
        project_files = [f for f in (files.get(fid) for fid in (project or {}).get("file_ids", [])) if f]
        attached = []
        for fid in file_ids:
            item = files.get(fid)
            if not item:
                return jsonify(error="添付したファイルが見つかりません。削除された可能性があります。"), 404
            attached.append(item)
        messages = build_messages(past, text, attached, project_files)
    except (BotoCoreError, ClientError) as e:
        return aws_error(e, "S3/DynamoDB")

    def prepare(agent):
        """エージェントに合わせて、モデル・スキル・ナレッジ・道具を用意する"""
        # エージェントを選んでいれば、エージェントのモデルを使う
        model = config.find_model((agent or {}).get("model_id") or data.get("model_id") or config.DEFAULT_MODEL_ID)
        if not model:
            raise ValueError("モデルが一覧にありません。画面を再読み込みするか、エージェントの設定を見直してください。")
        toolbox = list((agent or {}).get("tools", []))
        # エージェントのスキルとナレッジを読み込む（削除されたものは飛ばす）
        context = {"skills": {}, "skill_list": [], "knowledge": []}
        if agent:
            for sid in agent.get("skills", []):
                sk = skills.get(sid)
                if sk:
                    context["skills"][sk["name"]] = sk.get("body", "")
                    context["skill_list"].append(sk)
            context["knowledge"] = [f for f in (files.get(fid) for fid in agent.get("knowledge", [])) if f]
        return model, context, tools.tool_config(toolbox, context), set(tools.tool_names(toolbox, context))

    prepared = None
    if not auto:  # エージェントが決まっているときは、先に用意しておく（問題があればすぐ知らせる）
        try:
            prepared = prepare(agent)
        except ValueError as e:
            return jsonify(error=str(e)), 400
        except (BotoCoreError, ClientError) as e:
            return aws_error(e, "DynamoDB")

    def generate():
        nonlocal conversation_id, agent, agent_id, messages
        parts, tools_used = [], []
        input_tokens = output_tokens = 0
        route_cost = 0

        # おまかせのときは、まずリーダー役の AI に担当のエージェントを選んでもらう
        if auto:
            try:
                items = agents.list_items()
                skill_names = {sk["id"]: sk["name"] for sk in skills.list_all()}
                agent, reason, r_in, r_out = router.choose(bedrock(), text, past, items, skill_names)
                router_model = config.find_model(config.ROUTER_MODEL_ID)
                if router_model:
                    route_cost = config.cost_micro_usd(router_model, r_in, r_out)
            except (BotoCoreError, ClientError) as e:
                agent, reason = None, "振り分けに失敗したため、エージェントなしで答えます"
                app.logger.warning("Router error: %s", e)
            agent_id = agent["agent_id"] if agent else None
            yield ndjson({"type": "route", "agent_name": (agent or {}).get("name", ""), "reason": reason})
        try:
            model, context, tool_config, allowed_tools = prepared or prepare(agent)
        except ValueError as e:
            yield ndjson({"type": "error", "error": str(e)})
            return
        except (BotoCoreError, ClientError) as e:
            message, _ = aws_error_message(e, "DynamoDB")
            yield ndjson({"type": "error", "error": message})
            return

        can_images, can_docs = model.get("images", True), model.get("documents", True)
        if (not can_images or not can_docs) and (attached or project_files or any(m.get("file_ids") for m in past)):
            try:  # 画像や文書を直接読めないモデルには、読める形にして渡し直す
                messages = build_messages(past, text, attached, project_files, images=can_images, documents=can_docs)
            except (BotoCoreError, ClientError) as e:
                message, _ = aws_error_message(e, "S3")
                yield ndjson({"type": "error", "error": message})
                return

        try:
            for round_no in range(MAX_TOOL_ROUNDS + 1):
                request_args = {
                    "modelId": model["id"],
                    "system": [{"text": system_prompt(project, agent, context)}],
                    "messages": messages,
                    "inferenceConfig": {"maxTokens": config.MAX_TOKENS},
                }
                if tool_config:
                    request_args["toolConfig"] = tool_config
                response = bedrock().converse_stream(**request_args)

                # 1回分の返事を受け取る（文章は画面へ流し、道具の依頼はためておく）
                blocks, current, stop_reason = [], None, None
                need_break = bool(parts)  # 道具を使ったあとの続きの文章は、1行あけてつなげる
                for event in response["stream"]:
                    if "contentBlockStart" in event:
                        start = event["contentBlockStart"].get("start", {})
                        if "toolUse" in start:
                            current = {"toolUse": {
                                "toolUseId": start["toolUse"]["toolUseId"],
                                "name": start["toolUse"]["name"], "input": "",
                            }}
                    elif "contentBlockDelta" in event:
                        delta = event["contentBlockDelta"]["delta"]
                        if "text" in delta and delta["text"]:
                            if current is None or "text" not in current:
                                current = {"text": ""}
                            current["text"] += delta["text"]
                            if need_break:
                                need_break = False
                                parts.append("\n\n")
                                yield ndjson({"type": "delta", "text": "\n\n"})
                            parts.append(delta["text"])
                            yield ndjson({"type": "delta", "text": delta["text"]})
                        elif "toolUse" in delta and current and "toolUse" in current:
                            current["toolUse"]["input"] += delta["toolUse"].get("input", "")
                    elif "contentBlockStop" in event:
                        if current:
                            blocks.append(current)
                        current = None
                    elif "messageStop" in event:
                        stop_reason = event["messageStop"].get("stopReason")
                    elif "metadata" in event:
                        u = event["metadata"].get("usage", {})
                        input_tokens += u.get("inputTokens", 0)
                        output_tokens += u.get("outputTokens", 0)
                if current:
                    blocks.append(current)

                if stop_reason != "tool_use":
                    break
                if round_no == MAX_TOOL_ROUNDS:
                    parts.append("\n\n（道具を使う回数の上限に達したため、ここで止めました）")
                    break

                # AI が道具を使いたいと言ってきたので、実行して結果を返す
                for b in blocks:
                    if "toolUse" in b:
                        try:
                            b["toolUse"]["input"] = json.loads(b["toolUse"]["input"] or "{}")
                        except json.JSONDecodeError:
                            b["toolUse"]["input"] = {}
                messages.append({"role": "assistant", "content": blocks})
                results = []
                for b in blocks:
                    if "toolUse" not in b:
                        continue
                    name = b["toolUse"]["name"]
                    label = tools.LABELS.get(name, name)
                    if name in allowed_tools and label not in tools_used:
                        tools_used.append(label)
                    yield ndjson({"type": "tool", "name": label})
                    result, ok = tools.run(name, b["toolUse"]["input"], allowed_tools, context)
                    results.append({"toolResult": {
                        "toolUseId": b["toolUse"]["toolUseId"],
                        "content": [{"json": result}],
                        "status": "success" if ok else "error",
                    }})
                messages.append({"role": "user", "content": results})
        except (BotoCoreError, ClientError) as e:
            message, _ = aws_error_message(e, "Bedrock")
            yield ndjson({"type": "error", "error": message})
            return

        reply = "".join(parts).strip()
        cost = config.cost_micro_usd(model, input_tokens, output_tokens) + route_cost
        # 回答が全部届いたら、あなたの発言と回答の両方を保存する
        try:
            title = None
            if not conversation_id:
                conv = store.create_conversation(text, model["id"], project_id, agent_id, auto)
                conversation_id, title = conv["conversation_id"], conv["title"]
            store.add_exchange(
                conversation_id, text, reply, model["id"], input_tokens, output_tokens, cost, file_ids,
                agent_id, tools_used,
            )
            conversation_total = store.touch_conversation(conversation_id, model["id"], cost, agent_id, auto)
            month_total = store.add_monthly_usage(cost)
        except (BotoCoreError, ClientError) as e:
            message, _ = aws_error_message(e, "DynamoDB")
            yield ndjson({"type": "error", "error": "回答は届きましたが、保存に失敗しました。" + message})
            return

        yield ndjson({
            "type": "done", "conversation_id": conversation_id, "title": title,
            "reply_html": to_html(reply), "reply": reply,
            "usage": {"inputTokens": input_tokens, "outputTokens": output_tokens},
            "model_name": model["name"], "agent_name": (agent or {}).get("name", ""), "tools_used": tools_used,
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

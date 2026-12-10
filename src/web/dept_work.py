"""NAI v13: AIデジタル部（D3：部員が案件の作業を進める）

裏で動く Lambda（nai-dept-worker）が、案件を1段階ずつ進める。
- 1回の起動で、時間（Lambda の上限 15分）に余裕がある間だけ作業し、続きがあれば自分をもう一度起動する
- 要件定義・設計が終わったら「承認待ち」で止まり、部長の承認を待つ（メールで知らせる）
- 実装は1ファイルずつ：日向・鉄（Haiku 5.5）が下書き → 白石（Claude）が仕上げ。インフラ（template.yaml）は大地が書く
- レビューで問題があれば実装に差し戻す（2回まで）。超えたら止めて部長に相談する
- 成果物は S3 の dept/<案件ID>/<ファイル名> に置く
- D4：実装の前にキックオフ会議、完成の前に振り返り会議を開く（dept_talk.py）。
  部員への指示には「部の覚えておくこと」と、キックオフ会議の議事録（部長が直していれば直したもの）を入れる
"""
import io
import json
import os
import re
import uuid
import zipfile
from datetime import datetime, timedelta, timezone

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

import config
import dept
import dept_battle
import dept_projects as dp
import dept_talk
import files
import store

JST = timezone(timedelta(hours=9))
WORKER_NAME = os.environ.get("NAI_DEPT_WORKER", "")
MAX_FILES = 10
MAX_CONTEXT_CHARS = 60_000   # 部員に渡す資料（コードなど）の長さの上限
SAFE_MARGIN_MS = 5 * 60 * 1000  # 次の作業を始めるのに必要な残り時間（5分）

SMALL_APP_RULES = """# この部で作るアプリの決まり（小さなアプリ）
- 画面は4枚まで。ファイルは全部で10個まで
- 画面：HTML / CSS / JavaScript（backend/static/index.html の1ページ。必要なら backend/static/app.js と style.css に分ける）
- 裏側：Python 3.12 の Lambda 1つ（backend/app.py、ハンドラーは app.lambda_handler）。
  GET / では backend/static/index.html を返し、API は /api/... で受ける。Lambda の関数 URL（認証なし）で公開する
- データ：DynamoDB（オンデマンド）。表の名前は環境変数で Lambda に渡す
- インフラ：AWS SAM（template.yaml。CodeUri は backend/、Runtime は python3.12）。権限は必要最小限。
  Outputs に AppUrl（関数 URL）を必ず出す。表やバケットに固定の名前を付けない（同じアカウントに何個も作れるように）
  関数 URL の Cors は、画面と API が同じ URL なので基本は付けない。付けるなら AllowMethods に OPTIONS は入れない
  （使えるのは GET, PUT, HEAD, POST, PATCH, DELETE, * だけ）
- boto3 以外のライブラリを使うときは backend/requirements.txt に書く
- 外部の有料サービスや、API キーが必要なサービスは使わない
- ログインが必要そうなら、作らずに「確認事項」として部長に聞く
"""

_bedrock = None
_lambda = None


def bedrock():
    global _bedrock
    if _bedrock is None:
        _bedrock = boto3.client("bedrock-runtime", region_name=config.REGION,
                                config=Config(read_timeout=840, connect_timeout=10, retries={"max_attempts": 2}))
    return _bedrock


# ---- 起動 ----

def kick(project_id):
    """作業を裏で始める（すぐ戻る）。NAI_DEPT_WORKER がなければ（手元で試すとき）別スレッドで動かす"""
    event = {"project_id": project_id}
    if WORKER_NAME:
        global _lambda
        if _lambda is None:
            _lambda = boto3.client("lambda", region_name=config.REGION)
        _lambda.invoke(FunctionName=WORKER_NAME, InvocationType="Event", Payload=json.dumps(event).encode())
    else:
        import threading
        threading.Thread(target=lambda_handler, args=(event, None), daemon=True).start()


def lambda_handler(event, context):
    if event.get("source") == "aws.codebuild":  # D5：デプロイ（CodeBuild）が終わった知らせ
        import dept_deploy
        return dept_deploy.handle_build(event)
    project_id = event.get("project_id", "")
    run_id = uuid.uuid4().hex
    if not project_id or not dp.try_lock(project_id, run_id):
        return {"skipped": True}
    again = False
    try:
        again = run(project_id, context)
    except Exception as e:  # 想定外のエラーは、案件を止めて部長に知らせる
        dp.update_fields(project_id, {"status": "一時停止", "pause_reason": "error"})
        dp.append_history(project_id, "m01", "真田 誠一",
                          f"作業中にエラーが起きたため、止めました（{type(e).__name__}: {str(e)[:300]}）。"
                          "時間をおいて「再開」を押してください。")
        _notify(project_id, "error", "作業中にエラーが起きたため、案件を止めました。NAI の画面で確認してください。")
    finally:
        dp.unlock(project_id, run_id)
    if again:
        kick(project_id)
    return {"continue": again}


def _time_left_ms(context):
    return context.get_remaining_time_in_millis() if context else 10 ** 9


def run(project_id, context):
    """時間がある間、段階を進める。続きを別の起動に任せるときは True を返す"""
    while True:
        item = dp.get(project_id)
        if not item or item["status"] != "進行中":
            return False
        if _time_left_ms(context) < SAFE_MARGIN_MS:
            return True
        step(item)


# ---- 1つ分の作業 ----

def step(item):
    stage = item["stage"]
    if stage == "受付":
        _advance(item, "要件定義")
    elif stage == "要件定義":
        do_requirements(item)
    elif stage == "設計":
        do_design(item)
    elif stage == "実装":
        do_implementation_unit(item)
    elif stage == "テスト":
        do_test(item)
    elif stage == "レビュー":
        do_review(item)
    elif stage == "完成":
        do_finish(item)


def _advance(item, stage, **fields):
    dp.update_fields(item["project_id"], {"stage": stage, "working_member": "", **fields})


def _member(member_id):
    return next(m for m in dept.get_members() if m["id"] == member_id)


def _working(item, member, text):
    dp.update_fields(item["project_id"], {"working_on": text, "working_member": member["id"]})


def _notify(project_id, subject, text):
    try:
        item = dp.get(project_id) or {}
        dp.notify(subject, f"案件「{item.get('title', '')}」\n\n{text}")
    except (BotoCoreError, ClientError):
        pass


def ask(item, member, prompt, max_tokens=4000, images=None, part=""):
    """部員（のモデル）に作業を頼む。料金は案件と今月の使用料（part があれば内訳）に足す。(文章, 止まったか) を返す"""
    model = config.find_model(member["model_id"]) or config.find_model(config.DEFAULT_MODEL_ID)
    system = (
        f"あなたは AIデジタル部の {member['name']}（担当：{member['role']}）です。性格：{member['personality']}\n"
        f"仕事：{dept.ROLE_DUTIES.get(member['role'], '')}\n"
        "成果物の中身は正確さを最優先にし、性格は「部長への報告」のひと言にだけ出してください。\n\n" + SMALL_APP_RULES
    )
    lessons = dept_talk.lessons_text()
    if lessons:
        system += "\n" + lessons
    content = []
    if images and model.get("images", True):
        content.extend(images)
    content.append({"text": prompt})
    res = bedrock().converse(
        modelId=model["id"], system=[{"text": system}],
        messages=[{"role": "user", "content": content}],
        inferenceConfig={"maxTokens": max_tokens},
    )
    text = "".join(b.get("text", "") for b in res["output"]["message"]["content"]).strip()
    usage = res.get("usage", {})
    cost = config.cost_micro_usd(model, usage.get("inputTokens", 0), usage.get("outputTokens", 0))
    store.add_monthly_usage(cost)
    msg = dp.add_cost_atomic(item["project_id"], cost, part or item.get("stage", ""))
    stopped = bool(msg) and "止めました" in msg
    if msg:
        _notify(item["project_id"], "budget", msg)
    return text, stopped


REPORT_MARK = "---部長への報告---"
REPORT_RULE = f"\n\n最後に「{REPORT_MARK}」と書いた行のあとに、部長へのひと言（1〜2文、あなたらしい口調で）を書いてください。"


def split_report(text):
    if REPORT_MARK in text:
        body, report = text.rsplit(REPORT_MARK, 1)
        return body.strip(), report.strip()
    return text.strip(), ""


def code_block(text):
    """``` で囲まれた部分を取り出す（いくつかあれば一番長いもの）。なければ全体"""
    blocks = re.findall(r"```[^\n`]*\n(.*?)```", text, re.S)
    return max(blocks, key=len).rstrip() + "\n" if blocks else text.strip() + "\n"


def json_block(text):
    for raw in reversed(re.findall(r"```json\s*\n(.*?)```", text, re.S)):
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            continue
    return None


# ---- 成果物（S3） ----

def _key(project_id, path):
    return f"dept/{project_id}/{path}"


def save_artifact(item, path, text, stage, member_id):
    data = text.encode("utf-8")
    files.s3().put_object(Bucket=files.bucket(), Key=_key(item["project_id"], path), Body=data)
    dp.set_artifact(item["project_id"], path, {"stage": stage, "by": member_id, "size": len(data),
                                                "at": datetime.now(JST).isoformat(timespec="seconds")})


def read_artifact(project_id, path):
    obj = files.s3().get_object(Bucket=files.bucket(), Key=_key(project_id, path))
    return obj["Body"].read().decode("utf-8", errors="replace")


def delete_artifacts(project_id):
    prefix = f"dept/{project_id}/"
    res = files.s3().list_objects_v2(Bucket=files.bucket(), Prefix=prefix)
    keys = [{"Key": o["Key"]} for o in res.get("Contents", [])]
    if keys:
        files.s3().delete_objects(Bucket=files.bucket(), Delete={"Objects": keys})


def make_zip(item):
    """完成品（下書きと会議用の文書を除く）を zip にまとめる"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for path in sorted((item.get("artifacts") or {})):
            if path.startswith("drafts/"):
                continue
            z.writestr(path, read_artifact(item["project_id"], path))
    return buf.getvalue()


# ---- 資料をまとめる ----

def boss_notes(item):
    notes = [h["text"] for h in item.get("history", []) if h.get("name") == "部長" and h["text"] != "依頼を出しました。"]
    return "\n".join(f"- {n}" for n in notes[-20:]) or "（なし）"


def request_text(item):
    return (f"案件名：{item['title']}\n作りたいもの：{item['request']}\n使う人：{item['users']}\n"
            f"期限：{item.get('deadline') or 'なし'}\n\n部長からのコメント・指示：\n{boss_notes(item)}")


def reference_material(item):
    """参考ファイル：文書は文字にし、画像は（見られるモデルのために）画像として渡す"""
    texts, images = [], []
    for fid in item.get("file_ids", []):
        f = files.get(fid)
        if not f:
            continue
        kind = files.ALLOWED.get(f["ext"], ("", ""))[0]
        if kind == "image" and len(images) < 5:
            images.append(files.content_block(f, len(images) + 1))
            texts.append(f"（画像「{f['name']}」を添付しています）")
        else:
            try:
                texts.append(f"【参考ファイル：{f['name']}】\n{files.extract_text(f)[:15000]}")
            except ValueError:
                texts.append(f"（参考ファイル「{f['name']}」は読めませんでした）")
    return "\n\n".join(texts), images


def code_bundle(item, limit=MAX_CONTEXT_CHARS):
    parts, total = [], 0
    for path in sorted((item.get("artifacts") or {})):
        if path.startswith(("drafts/", "docs/")):
            continue
        body = read_artifact(item["project_id"], path)
        chunk = f"=== {path} ===\n{body}"
        if total + len(chunk) > limit:
            parts.append(f"=== {path} ===（長いため省略）")
            continue
        parts.append(chunk)
        total += len(chunk)
    return "\n\n".join(parts)


# ---- 各段階 ----

def do_requirements(item):
    m = _member("m02")
    _working(item, m, "要件定義書を書いています")
    refs, images = reference_material(item)
    redo = item.get("redo_note", "")
    prompt = (
        "部長の依頼を、要件定義書（Markdown）にまとめてください。\n"
        "見出しは次の順：1. 目的 / 2. 使う人 / 3. 機能の一覧（番号付き、優先度 必須・できれば）/ "
        "4. 画面の一覧（4枚まで）/ 5. 扱うデータ / 6. 制約（予算・期限・この部の決まり）/ 7. 確認事項（部長に聞きたいこと）\n"
        "決まりに合わない要望は、無理に入れずに「確認事項」に書いてください。\n\n"
        f"# 依頼\n{request_text(item)}\n\n# 参考ファイル\n{refs or '（なし）'}"
        + (f"\n\n# 部長からのやり直しの指示（必ず反映する）\n{redo}" if redo else "")
        + REPORT_RULE
    )
    text, stopped = ask(item, m, prompt, max_tokens=4000, images=images)
    body, report = split_report(text)
    save_artifact(item, "docs/requirements.md", body + "\n", "要件定義", m["id"])
    dp.append_history(item["project_id"], m["id"], m["name"], (report or "要件定義書をまとめました。")
                      + "\n（成果物：docs/requirements.md）")
    if stopped:
        return
    _wait_approval(item, "要件定義")


def do_design(item):
    m = _member("m03")
    _working(item, m, "設計書を書いています")
    req = read_artifact(item["project_id"], "docs/requirements.md")
    redo = item.get("redo_note", "")
    prompt = (
        "承認された要件定義書から、設計書（Markdown）を書いてください。\n"
        "見出し：1. 全体の構成（AWS の部品と流れ）/ 2. 画面ごとの動き / 3. API（パス・入力・出力）/ "
        "4. データ（DynamoDB の表とキー）/ 5. 権限 / 6. 料金の見積もり（月）/ 7. ファイルの一覧\n"
        f"最後に、作るファイルの一覧を ```json のコードブロックで、次の形で書いてください（{MAX_FILES}個まで）。\n"
        '{"files": [{"path": "backend/app.py", "owner": "back", "purpose": "API の本体"}, ...]}\n'
        "owner は front（画面）/ back（裏側の Python）/ infra（template.yaml）のどれか。"
        "template.yaml と backend/app.py と backend/static/index.html は必ず入れる。"
        "boto3 以外のライブラリを使うなら backend/requirements.txt（owner は back）も入れる。テストと README は入れない。\n\n"
        f"# 要件定義書\n{req}\n\n# 部長からのコメント・指示\n{boss_notes(item)}"
        + (f"\n\n# 部長からのやり直しの指示（必ず反映する）\n{redo}" if redo else "")
        + REPORT_RULE
    )
    text, stopped = ask(item, m, prompt, max_tokens=6000)
    body, report = split_report(text)
    plan = clean_plan((json_block(body) or {}).get("files", []))
    save_artifact(item, "docs/design.md", body + "\n", "設計", m["id"])
    dp.update_fields(item["project_id"], {"plan": plan})
    dp.append_history(item["project_id"], m["id"], m["name"],
                      (report or "設計書をまとめました。") + f"\n（成果物：docs/design.md。作るファイル {len(plan)}個）")
    if stopped:
        return
    if not plan:
        dp.update_fields(item["project_id"], {"status": "一時停止", "pause_reason": "error"})
        dp.append_history(item["project_id"], "m01", "真田 誠一",
                          "設計書から作るファイルの一覧を読み取れませんでした。「やり直し」で設計をやり直してください。")
        return
    _wait_approval(item, "設計")


def clean_plan(raw):
    plan, seen = [], set()
    for f in raw if isinstance(raw, list) else []:
        path = str(f.get("path", "")).strip().lstrip("/")
        if not re.fullmatch(r"[A-Za-z0-9_./-]{1,80}", path) or ".." in path or path in seen \
                or path.startswith(("drafts/", "docs/", "tests/")) or path.lower() == "readme.md":
            continue
        owner = f.get("owner") if f.get("owner") in ("front", "back", "infra") else (
            "infra" if path.endswith((".yaml", ".yml", ".toml")) else
            "front" if path.startswith(("frontend/", "backend/static/")) or path.endswith((".html", ".css", ".js"))
            else "back")
        plan.append({"path": path, "owner": owner, "purpose": str(f.get("purpose", ""))[:200]})
        seen.add(path)
        if len(plan) >= MAX_FILES:
            break
    return plan


def _wait_approval(item, stage):
    dp.update_fields(item["project_id"], {"status": "承認待ち", "working_member": "", "redo_note": ""})
    _notify(item["project_id"], "approval", f"「{stage}」が終わりました。NAI の画面で内容を確かめて、承認かやり直しを選んでください。")


def start_implementation(project_id, queue, mode, feedback=""):
    dp.update_fields(project_id, {"stage": "実装", "impl_queue": queue, "impl_mode": mode,
                                  "review_feedback": feedback, "working_member": ""})


def _meeting(item, kind, material):
    """会議を開き、料金を案件に足す。止まったら True"""
    fuzuki = _member("m10")
    _working(item, fuzuki, ("キックオフ会議" if kind == "kickoff" else "振り返り会議") + "をしています")
    cost, n_lessons = dept_talk.meeting_for_project(item, kind, material)
    msg = dp.add_cost_atomic(item["project_id"], cost, "会議")
    note = "（「会議・雑談」タブで読めます）"
    if kind == "kickoff":
        dp.append_history(item["project_id"], fuzuki["id"], fuzuki["name"], "キックオフ会議の議事録、置いておきますね。" + note)
    else:
        dp.append_history(item["project_id"], fuzuki["id"], fuzuki["name"],
                          f"振り返り会議の議事録、置いておきますね。学びを{n_lessons}つ「部の覚えておくこと」に足しました。" + note)
    if msg:
        _notify(item["project_id"], "budget", msg)
    return bool(msg) and "止めました" in msg


def do_implementation_unit(item):
    """実装を1ファイル分だけ進める（最初にキックオフ会議）"""
    if item.get("impl_mode") == "draft" and not item.get("kickoff_done"):
        _meeting(item, "kickoff", read_artifact(item["project_id"], "docs/design.md"))
        dp.update_fields(item["project_id"], {"kickoff_done": True})
        return
    if item.get("pending_battle") and item["pending_battle"].get("choice"):  # D6：判定が出た対決の続き
        dept_battle.finish(item)
        return
    queue = list(item.get("impl_queue") or [])
    if not queue:
        rin = _member("m06")
        first = item.get("impl_mode") == "draft"
        dp.append_history(item["project_id"], rin["id"], rin["name"],
                          "実装、ひととおり仕上げました。テストに回します。" if first
                          else "指摘された所、直しておきました。もう一度レビューをお願いします。")
        _advance(item, "テスト" if first else "レビュー")
        return
    path = queue[0]
    plan = {f["path"]: f for f in item.get("plan", [])}
    f = plan.get(path, {"path": path, "owner": "infra" if path.endswith((".yaml", ".yml")) else "back", "purpose": ""})
    fixing = item.get("impl_mode") == "fix"
    base = impl_context(item, path, f["owner"], item.get("review_feedback", "") if fixing else "")
    part = "修正" if fixing else "実装"
    stopped = False
    if not fixing and path in (item.get("battle_files") or []):
        dept_battle.run(item, path, f, base)  # D6：2つのモデルで書き比べて、部長の判定を待つ
        return
    if fixing:
        # 差し戻し・テストやデプロイの失敗：白石が、指摘されたファイルだけを直す
        rin = _member("m06")
        _working(item, rin, f"{path} を直しています")
        current = read_artifact(item["project_id"], path) if path in (item.get("artifacts") or {}) else ""
        prompt = (base + f"# 指摘された問題\n{item.get('review_feedback', '')}\n\n"
                  f"# 直すファイル：{path}\n```\n{current}\n```\n\n"
                  "このファイルに直す所がなければ、1行目に「OK」とだけ書いてください。"
                  "直す所があれば、直したこのファイルの完全な中身を1つのコードブロックで書いてください。" + REPORT_RULE)
        text, stopped = ask(item, rin, prompt, max_tokens=8000, part=part)
        body, report = split_report(text)
        fixed = finished_code(body, current)
        if fixed != current:
            save_artifact(item, path, fixed, "実装", rin["id"])
        if report:
            dp.append_history(item["project_id"], rin["id"], rin["name"], f"{path}：{report}")
    elif f["owner"] == "infra":
        mamoru = _member("m07")
        _working(item, mamoru, f"{path} を書いています")
        prompt = (base + f"# 書くファイル：{path}（{f['purpose']}）\n"
                  "AWS SAM のテンプレートを、権限は最小限・料金は安く書いてください。"
                  "このファイルの完全な中身を1つのコードブロックで書いてください。" + REPORT_RULE)
        text, stopped = ask(item, mamoru, prompt, max_tokens=6000, part=part)
        body, report = split_report(text)
        save_artifact(item, path, code_block(body), "実装", mamoru["id"])
        if report:
            dp.append_history(item["project_id"], mamoru["id"], mamoru["name"], f"{path}：{report}")
    else:
        # 下書き（Haiku）→ 点検（Sonnet）。直す所があるときだけ、白石が書き直す
        drafter = _member("m04" if f["owner"] == "front" else "m05")
        _working(item, drafter, f"{path} の下書きを書いています")
        prompt = (base + f"# 書くファイル：{path}（{f['purpose']}）\n"
                  "このファイルの完全な中身を1つのコードブロックで書いてください。説明は短く。" + REPORT_RULE)
        text, stopped = ask(item, drafter, prompt, max_tokens=8000, part=part)
        body, report = split_report(text)
        draft = code_block(body)
        save_artifact(item, "drafts/" + path, draft, "実装", drafter["id"])
        if report:
            dp.append_history(item["project_id"], drafter["id"], drafter["name"], f"{path}：{report}")
        if not stopped:
            rin = _member("m06")
            _working(item, rin, f"{path} を点検しています")
            prompt = (base + f"# 点検するファイル：{path}（{f['purpose']}）\n"
                      f"# {drafter['name']}さんの下書き\n```\n{draft}\n```\n\n"
                      "下書きを点検してください。動かない誤り・抜け・危ない書き方がなければ、1行目に「OK」とだけ書いてください"
                      "（細かい好みの違いでは直さない）。直す所があるときだけ、完成版の完全な中身を1つのコードブロックで書いてください。"
                      + REPORT_RULE)
            text, stopped = ask(item, rin, prompt, max_tokens=8000, part=part)
            body, report = split_report(text)
            final = finished_code(body, draft)
            save_artifact(item, path, final, "実装", rin["id"] if final != draft else drafter["id"])
            note = report or ("下書きのままで大丈夫でした。" if final == draft else "直しておきました。")
            dp.append_history(item["project_id"], rin["id"], rin["name"],
                              f"{path}：{note}" + ("（下書きをそのまま採用）" if final == draft else ""))
    if not stopped:
        dp.update_fields(item["project_id"], {"impl_queue": queue[1:]})


def finished_code(body, fallback):
    """点検の答えから、完成版のコードを取り出す。「OK」やコードブロックなしなら、元のままにする"""
    if re.search(r"```[^\n`]*\n.*?```", body, re.S):
        return code_block(body)
    return fallback


# ファイルの種類ごとに、一緒に読ませる関係のファイル（料金を下げるため、全部は読ませない）
RELATED = {"front": ["backend/app.py"], "back": ["template.yaml"], "infra": ["backend/app.py"]}
RELATED_LIMIT = 12_000


def impl_context(item, path, owner, feedback=""):
    """実装の部員に渡す資料：設計書・要件の要点・ファイルの一覧・関係するファイルだけ"""
    pid = item["project_id"]
    arts = item.get("artifacts") or {}
    req = read_artifact(pid, "docs/requirements.md")
    design = read_artifact(pid, "docs/design.md")
    kickoff = dept_talk.project_minutes(pid, "kickoff")
    files_list = "\n".join(f"- {f['path']}（{f.get('purpose', '')}）" + ("　※できている" if f["path"] in arts else "")
                           for f in item.get("plan", []))
    related = [p for p in RELATED.get(owner, []) if p != path]
    if path.startswith("tests/"):
        related = ["backend/app.py"]
    related += [p for p in sorted(arts) if p != path and p not in related and not p.startswith(("drafts/", "docs/"))
                and p in feedback]  # 指摘の中に名前が出てくるファイル
    parts, total = [], 0
    for p in related:
        if p not in arts:
            continue
        body = read_artifact(pid, p)
        if total + len(body) > RELATED_LIMIT:
            parts.append(f"=== {p} ===（長いため省略）")
            continue
        parts.append(f"=== {p} ===\n{body}")
        total += len(body)
    return (f"# 要件定義書（要点）\n{req[:3000]}\n\n# 設計書\n{design}\n\n# 部長からのコメント・指示\n{boss_notes(item)}\n\n"
            + (f"# キックオフ会議の議事録（要点）\n{kickoff[:2000]}\n\n" if kickoff else "")
            + f"# 作るファイルの一覧\n{files_list}\n\n"
            + (f"# 関係するファイル\n" + "\n\n".join(parts) + "\n\n" if parts else ""))


def do_test(item):
    m = _member("m08")
    _working(item, m, "テストを書いています")
    prompt = (
        "設計書とコードを読んで、pytest のテストを書いてください（tests/test_app.py の1ファイル）。\n"
        "AWS には本当にはつながず、boto3 の呼び出しは unittest.mock で置き換えてください。"
        "テストは PYTHONPATH に backend を入れて動かすので、`import app` で backend/app.py を読み込んでください。"
        "環境変数（表の名前など）は、import の前に os.environ に入れておいてください。"
        "正常な入力だけでなく、空・長すぎる・おかしな形の入力も必ず試してください。\n"
        "テストの完全な中身を1つのコードブロックで書き、そのあとにテストの観点を箇条書きで書いてください。\n\n"
        f"# 設計書\n{read_artifact(item['project_id'], 'docs/design.md')}\n\n# コード\n{code_bundle(item)}"
        + REPORT_RULE
    )
    text, stopped = ask(item, m, prompt, max_tokens=8000)
    body, report = split_report(text)
    save_artifact(item, "tests/test_app.py", code_block(body), "テスト", m["id"])
    dp.append_history(item["project_id"], m["id"], m["name"], (report or "テストを書きました。") + "\n（成果物：tests/test_app.py）")
    if not stopped:
        _advance(item, "レビュー")


def do_review(item):
    m = _member("m09")
    _working(item, m, "コードを点検しています")
    prompt = (
        "要件定義書・設計書・コード・テストを点検し、レビュー結果（Markdown）を書いてください。\n"
        "見る点：要件どおりか / 動かない誤り / 鍵や個人情報の漏れ / 危ない書き方（入力の確かめ不足など）/ 権限の付けすぎ / 料金。\n"
        "細かい好みの問題では差し戻さず、動かない・危ない問題があるときだけ差し戻してください。\n"
        "最後に判定を ```json のコードブロックで次の形で書いてください。\n"
        '{"verdict": "pass" または "fail", "fix": [{"path": "直すファイル", "problem": "問題と直し方"}]}\n\n'
        f"# 要件定義書\n{read_artifact(item['project_id'], 'docs/requirements.md')}\n\n"
        f"# 設計書\n{read_artifact(item['project_id'], 'docs/design.md')}\n\n# コードとテスト\n{code_bundle(item)}"
        + REPORT_RULE
    )
    text, stopped = ask(item, m, prompt, max_tokens=5000)
    body, report = split_report(text)
    rework = int((item.get("rework") or {}).get("実装", 0))
    save_artifact(item, f"docs/review-{rework + 1}.md", body + "\n", "レビュー", m["id"])
    verdict = json_block(body) or {"verdict": "pass", "fix": []}
    fixes = [x for x in verdict.get("fix", []) if isinstance(x, dict) and x.get("path") in (item.get("artifacts") or {})]
    dp.append_history(item["project_id"], m["id"], m["name"], report or "点検しました。")
    if stopped:
        return
    if verdict.get("verdict") != "fail" or not fixes:
        _advance(item, "完成")
        return
    if rework >= dp.MAX_REWORK:
        dp.update_fields(item["project_id"], {"status": "一時停止", "pause_reason": "rework", "working_member": ""})
        dp.append_history(item["project_id"], "m01", "真田 誠一",
                          f"レビューの差し戻しが上限（{dp.MAX_REWORK}回）に達したので、作業を止めました。"
                          "レビュー結果を見て、このまま完成にするか、指示を書いて「再開」するかを決めてください。")
        _notify(item["project_id"], "rework limit", "レビューの差し戻しが上限に達したので、案件を止めました。")
        return
    feedback = "\n".join(f"- {x['path']}：{x.get('problem', '')}" for x in fixes)
    rw = dict(item.get("rework") or {})
    rw["実装"] = rework + 1
    dp.update_fields(item["project_id"], {"rework": rw})
    dp.append_history(item["project_id"], "m01", "真田 誠一",
                      f"氷室さんの指摘を受けて、実装に差し戻します（{rework + 1}回目 / 上限 {dp.MAX_REWORK}回）。")
    start_implementation(item["project_id"], [x["path"] for x in fixes], "fix", feedback)


def do_finish(item):
    """完成：README → 振り返り会議 → 完成の報告、の順に1つずつ進める"""
    step_name = item.get("finish_step") or "readme"
    if step_name == "readme":
        fuzuki = _member("m10")
        _working(item, fuzuki, "README を書いています")
        paths = "\n".join(f"- {p}" for p in sorted(item.get("artifacts") or {}) if not p.startswith("drafts/"))
        prompt = (
            "完成したアプリの README.md を書いてください。見出し：概要 / できること / 構成 / ファイルの説明 / "
            "デプロイの手順（sam build と sam deploy --guided、Windows の PowerShell 向け）/ テストの動かし方 / 注意。\n"
            "専門用語には短い説明を付け、初めての人にもわかるように書いてください。\n\n"
            f"# 要件定義書\n{read_artifact(item['project_id'], 'docs/requirements.md')}\n\n"
            f"# 設計書\n{read_artifact(item['project_id'], 'docs/design.md')}\n\n# ファイル\n{paths}"
            + REPORT_RULE
        )
        text, stopped = ask(item, fuzuki, prompt, max_tokens=4000)
        body, report = split_report(text)
        save_artifact(item, "README.md", body + "\n", "完成", fuzuki["id"])
        dp.append_history(item["project_id"], fuzuki["id"], fuzuki["name"], report or "README を置いておきますね。")
        dp.update_fields(item["project_id"], {"finish_step": "retro"})
        return
    if step_name == "retro":
        fresh = dp.get(item["project_id"])
        log = "\n".join(f"{h['name']}：{h['text'][:200]}" for h in fresh.get("history", [])[-40:])
        _meeting(fresh, "retro", f"# 作業の記録\n{log}\n\n# 差し戻しの回数\n{dict(fresh.get('rework') or {})}")
        dp.update_fields(item["project_id"], {"finish_step": "report"})
        return
    leader = _member("m01")
    _working(item, leader, "完成の報告をまとめています")
    fresh = dp.get(item["project_id"])
    log = "\n".join(f"{h['name']}：{h['text'][:200]}" for h in fresh.get("history", [])[-30:])
    retro = dept_talk.project_minutes(item["project_id"], "retro")
    text, _ = ask(fresh, leader, (
        "案件が完成しました。部長への完成報告を書いてください（5〜8文、丁寧語、見出しなし）。"
        "できたもの、工夫した点、差し戻しがあればその内容、振り返りで出た学び、次に部長にしてほしいこと"
        "（zip をダウンロードして中身を確かめる。AWS へのデプロイは D5 で部が行えるようになる）を含めてください。\n\n"
        f"# 案件\n{request_text(fresh)}\n\n# 作業の記録\n{log}\n\n# 振り返り会議の議事録\n{retro or '（なし）'}"),
        max_tokens=1200)
    text = split_report(text)[0]
    dp.append_history(item["project_id"], leader["id"], leader["name"], text)
    dp.update_fields(item["project_id"], {"status": "完了", "working_member": ""})
    _notify(item["project_id"], "completed", "案件が完成しました。NAI の画面で成果物をダウンロードできます。\n\n" + text)


# ---- 部長の操作 ----

def approve(project_id, battle_files=None, battle_models=None):
    item = dp.get(project_id)
    if not item or item["status"] != "承認待ち" or item.get("pending_battle"):
        raise ValueError("承認できる状態ではありません。")
    stage = item["stage"]
    if stage == "設計":  # D6：対決させるファイルとモデル
        files, models = dept_battle.check_setup(item.get("plan", []), battle_files, battle_models)
        dp.update_fields(project_id, {"battle_files": files, "battle_models": models})
        if files:
            names = "、".join((config.find_model(m) or {}).get("name", m) for m in models)
            dp.append_history(project_id, "", "部長", f"対決させるファイル：{'、'.join(files)}（{names}）")
    approvals = dict(item.get("approvals") or {})
    approvals[stage] = datetime.now(JST).isoformat(timespec="seconds")
    dp.update_fields(project_id, {"approvals": approvals, "status": "進行中"})
    dp.append_history(project_id, "", "部長", f"「{stage}」を承認しました。")
    if stage == "要件定義":
        _advance(item, "設計")
    elif stage == "設計":
        queue = [f["path"] for f in item.get("plan", [])]
        start_implementation(project_id, queue, "draft")
    kick(project_id)


def redo(project_id, reason):
    item = dp.get(project_id)
    if not item or item["status"] != "承認待ち" or item.get("pending_battle"):
        raise ValueError("やり直しを頼める状態ではありません。")
    reason = str(reason or "").strip()[:2000]
    if not reason:
        raise ValueError("やり直してほしい点を書いてください。")
    stage = item["stage"]
    rw = dict(item.get("rework") or {})
    rw[stage] = int(rw.get(stage, 0)) + 1
    dp.update_fields(project_id, {"status": "進行中", "rework": rw, "redo_note": reason})
    dp.append_history(project_id, "", "部長", f"「{stage}」のやり直しをお願いします：{reason}")
    kick(project_id)


def resume(project_id):
    """エラーや差し戻しの上限で止まった案件を、もう一度進める"""
    item = dp.get(project_id)
    if not item or item["status"] != "一時停止":
        raise ValueError("止まっている案件ではありません。")
    if item.get("pause_reason") == "budget" and dp.cost_jpy(item) >= int(item["budget_jpy"]):
        raise ValueError("上限金額に達しています。「依頼を直す」で上限金額を上げてください。")
    fields = {"status": "進行中", "pause_reason": ""}
    if item.get("pause_reason") == "rework":
        rw = dict(item.get("rework") or {})
        rw["実装"] = 0
        fields["rework"] = rw  # 部長の判断で、差し戻しの回数を数え直す
    dp.update_fields(project_id, fields)
    dp.append_history(project_id, "", "部長", "再開してください。")
    kick(project_id)


def finish_anyway(project_id):
    """差し戻しの上限で止まった案件を、そのまま完成に進める"""
    item = dp.get(project_id)
    if not item or item["status"] != "一時停止" or item.get("pause_reason") != "rework":
        raise ValueError("この操作はできません。")
    dp.update_fields(project_id, {"status": "進行中", "pause_reason": "", "stage": "完成"})
    dp.append_history(project_id, "", "部長", "このまま完成に進めてください。")
    kick(project_id)

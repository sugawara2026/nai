"""NAI v13: AIデジタル部（D3：部員が案件の作業を進める）

裏で動く Lambda（nai-dept-worker）が、案件を1段階ずつ進める。
- 1回の起動で、時間（Lambda の上限 15分）に余裕がある間だけ作業し、続きがあれば自分をもう一度起動する
- 要件定義・設計が終わったら「承認待ち」で止まり、部長の承認を待つ（メールで知らせる）
- 実装は白石が1人で、全部のファイルとテストをまとめて書く（分担すると、コードとテストが食い違いやすいため）
- 書いたら CodeBuild で実際にテストを動かし（dept_deploy.start_check）、通るまで白石が直す（MAX_TEST_FIX 回まで）
- テストが通ってから氷室がレビューする。差し戻すのは「動かない・危ない」だけ（2回まで）。超えたら止めて部長に相談する
  2回目からのレビューは、前の指摘が直ったかと、直した所だけを見る（毎回ゼロから見ると、いつまでも終わらないため）
- 成果物は S3 の dept/<案件ID>/<ファイル名> に置く
- D4：実装の前にキックオフ会議、完成の前に振り返り会議を開く（dept_talk.py）。
  部員への指示には「部の覚えておくこと」と、キックオフ会議の議事録（部長が直していれば直したもの）を入れる
"""
import difflib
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
LONG_MARGIN_MS = 11 * 60 * 1000  # コードをまとめて書く作業（実装・テストの直し）に必要な残り時間（11分）
TEST_PATH = "tests/test_app.py"
MAX_TEST_FIX = 4             # テストが通らないとき、続けて直す回数の上限
CHECK_STALE = timedelta(minutes=40)  # テストの結果がこれより長く届かなければ、動かし直す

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
- 関数 URL は !GetAtt <関数の論理ID>Url.FunctionUrl で取り出す（例：AppFunction なら AppFunctionUrl.FunctionUrl。これが正しい書き方）
- 個人用の小さなアプリなので、頼まれていない機能や、起こりそうにないことへの備えは作り込まない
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
                                config=Config(read_timeout=840, connect_timeout=10, retries={"max_attempts": 2},
                                              tcp_keepalive=True))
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
        if waiting_check(item):  # テストを動かしている間は待つ（終わると handle_build が起こしてくれる）
            return False
        need = LONG_MARGIN_MS if item["stage"] in ("実装", "テスト") else SAFE_MARGIN_MS
        if _time_left_ms(context) < need:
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
    """部員（のモデル）に作業を頼む。(文章, 止まったか) を返す"""
    text, stopped, _ = ask_full(item, member, prompt, max_tokens, images, part)
    return text, stopped


def ask_full(item, member, prompt, max_tokens=4000, images=None, part=""):
    """部員（のモデル）に作業を頼む。料金は案件と今月の使用料（part があれば内訳）に足す。
    (文章, 止まったか, 長さの上限で途中で切れたか) を返す"""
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
    return text, stopped, res.get("stopReason") == "max_tokens"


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
    dp.update_fields(project_id, {"stage": "実装", "impl_queue": queue, "impl_mode": mode, "impl_empty": 0, "fix_more": 0,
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


def code_limits(member):
    """白石さんのモデルに合わせた（1回に書ける長さ, 一度に読ませる資料の文字数）"""
    if "anthropic.claude" in member["model_id"]:
        return 24_000, 120_000
    return 8_000, MAX_CONTEXT_CHARS


FILE_RE = re.compile(r"^<<<FILE[ \t]+([^\n>]+?)[ \t]*>>>[ \t]*\n(.*?)^<<<END>>>[ \t]*$", re.S | re.M)
EDIT_RE = re.compile(r"^<<<EDIT[ \t]+([^\n>]+?)[ \t]*>>>[ \t]*\n(.*?)^<<<TO>>>[ \t]*\n(.*?)^<<<END>>>[ \t]*$", re.S | re.M)
EDIT_RULE = (
    "直し方は2つあります。直す所が少ないファイルは、必ず EDIT で、変わる所だけを書いてください（料金を下げるため）。\n"
    "<<<EDIT backend/app.py>>>\n（今のコードの、直す所。空白も改行もそのまま写す。ファイルの中で1か所だけに決まる長さにする）\n"
    "<<<TO>>>\n（新しいコード）\n<<<END>>>\n"
    "同じファイルに EDIT をいくつ書いてもかまいません。半分以上を書き直すときや新しいファイルだけ、FILE で全部を書きます。\n")
FILE_RULE = (
    "ファイルは、1つずつ次の形で書いてください。中身は省略せず、完全に書くこと（「以下同じ」などは禁止）。\n"
    "<<<FILE backend/app.py>>>\n（このファイルの完全な中身）\n<<<END>>>\n")
TEST_RULES = (
    f"# テスト（{TEST_PATH}）の決まり\n"
    "- pytest で書く。PYTHONPATH に backend が入っているので、`import app` で backend/app.py を読み込む\n"
    "- 環境変数（表の名前など）は、import の前に os.environ に入れておく\n"
    "- AWS には本当にはつながない。boto3 の呼び出しは unittest.mock で置き換える\n"
    "- 正常な入力だけでなく、空・長すぎる・範囲外・おかしな形（null や配列）の入力と、保存に失敗したときも試す\n"
    "- 大事なものに絞って、全部で25件・200行くらいまでにする（似た入力は parametrize でまとめる）\n")
QUALITY_RULES = (
    "# 画面の決まり\n"
    "- index.html に viewport の meta を入れ、スマホ（幅 390px）でもはみ出さず、小さくならずに使えるようにする\n"
    "- index.html が読み込む JS・CSS は、backend/app.py が必ず返せるようにする\n"
    "- 途中の操作（リセット・連打・通信中・タイマーの待ち時間）で、前の処理が新しい画面に影響しないようにする\n"
    "- サーバーから届いた値は innerHTML に入れず、textContent で表示する\n")


def split_files(text):
    """答えから {パス: 中身} を取り出す。最後まで書けているファイルだけを返す（途中で切れたものは入らない）"""
    out = {}
    for path, body in FILE_RE.findall(text):
        path = path.strip().strip("`").lstrip("/")
        fenced = re.fullmatch(r"\s*```[^\n`]*\n(.*?)\n?```\s*", body, re.S)
        if fenced:
            body = fenced.group(1)
        out[path] = body.strip("\n") + "\n"
    return out


def outside_files(text):
    """ファイルの中身を除いた、説明と報告の部分"""
    return re.sub(r"^<<<(FILE|EDIT) .*", "", EDIT_RE.sub("", FILE_RE.sub("", text)), flags=re.S | re.M).strip()


def split_edits(text):
    """答えから、部分的な書き換え [(パス, 元の部分, 新しい部分)] を取り出す"""
    return [(p.strip().strip("`").lstrip("/"), old, new) for p, old, new in EDIT_RE.findall(FILE_RE.sub("", text))]


def apply_edit(code, old, new):
    """元の部分がちょうど1か所だけ見つかったら置き換える。見つからない・いくつもあるときは None"""
    old, new = old.strip("\n"), new.strip("\n")
    if not old.strip() or code.count(old) != 1:
        return None
    return code.replace(old, new)


def writable(path, allowed):
    """白石さんが書いてよいファイルか（案件のファイル・テスト・部品の一覧だけ）"""
    return ".." not in path and (path in allowed or path in (TEST_PATH, "backend/requirements.txt"))


def do_implementation_unit(item):
    """実装：キックオフ会議 → 対決（あれば） → 白石さんが残り全部とテストをまとめて書く"""
    if item.get("impl_mode") == "fix":
        do_fix(item, item.get("review_feedback", ""), "直しておきました。もう一度テストを動かします。")
        return
    pid = item["project_id"]
    if item.get("impl_mode") == "draft" and not item.get("kickoff_done"):
        _meeting(item, "kickoff", read_artifact(pid, "docs/design.md"))
        dp.update_fields(pid, {"kickoff_done": True})
        return
    if item.get("pending_battle") and item["pending_battle"].get("choice"):  # D6：判定が出た対決の続き
        dept_battle.finish(item)
        return
    queue = list(item.get("impl_queue") or [])
    arts = item.get("artifacts") or {}
    if TEST_PATH not in arts and TEST_PATH not in queue:
        queue.append(TEST_PATH)
    rin = _member("m06")
    if not queue:
        dp.append_history(pid, rin["id"], rin["name"], "実装、全部書き終わりました。テストを動かして確かめます。")
        _go_test(pid)
        return
    plan = {f["path"]: f for f in item.get("plan", [])}
    for path in queue:  # D6：対決のファイルを先に済ませる（2つのモデルで書き比べて、部長の判定を待つ）
        if path in (item.get("battle_files") or []):
            f = plan.get(path, {"path": path, "owner": "back", "purpose": ""})
            dept_battle.run(item, path, f, impl_context(item, path, f["owner"]))
            return
    _working(item, rin, f"コードとテストを書いています（残り{len(queue)}ファイル）")
    max_tokens, limit = code_limits(rin)
    todo = "\n".join(f"- {q}（{plan.get(q, {}).get('purpose', '') or 'pytest のテスト'}）" for q in queue)
    prompt = (
        whole_context(item, limit) + TEST_RULES + "\n" + QUALITY_RULES + "\n"
        f"# これから書くファイル\n{todo}\n\n"
        "上のファイルを、あなた1人で全部、上から順に書いてください。"
        "「今あるファイル」は書き直さず、それに合わせてください。ファイルどうしの名前・項目・URL を必ずそろえること。\n"
        + FILE_RULE + REPORT_RULE)
    text, stopped, cut = ask_full(item, rin, prompt, max_tokens=max_tokens, part="実装")
    written = {p: c for p, c in split_files(text).items() if p in queue}
    for path, code in written.items():
        save_artifact(item, path, code, "テスト" if path == TEST_PATH else "実装", rin["id"])
    rest = [q for q in queue if q not in written]
    empty = 0 if written else int(item.get("impl_empty", 0)) + 1
    dp.update_fields(pid, {"impl_queue": rest, "impl_empty": empty})
    report = split_report(outside_files(text))[1]
    note = "書いたファイル：" + "、".join(written) if written else "ファイルを1つも書き終えられませんでした。"
    if rest and written:
        note += f"\n残り{len(rest)}ファイルを続けて書きます。" + ("（長いので、分けて書いています）" if cut else "")
    dp.append_history(pid, rin["id"], rin["name"], (report + "\n" if report else "") + note)
    if empty >= 2 and not stopped:
        _pause(item, "error", "白石さんの答えからコードを読み取れませんでした（ファイルが長すぎるか、書き方が違います）。"
               "「使うモデル」を見直すか、指示を足して「再開」を押してください。")


def _go_test(pid):
    """テストの段階へ。数え直して、最初から動かす"""
    dp.update_fields(pid, {"stage": "テスト", "working_member": "", "impl_queue": [], "impl_empty": 0, "fix_more": 0,
                           "test_tries": 0, "check": {}})


def _pause(item, reason, text):
    dp.update_fields(item["project_id"], {"status": "一時停止", "pause_reason": reason, "working_member": ""})
    dp.append_history(item["project_id"], "m01", "真田 誠一", text)
    _notify(item["project_id"], reason, text)


def whole_context(item, limit):
    """白石さんに渡す資料：要件・設計・指示・今あるコードを、全部まとめて"""
    pid = item["project_id"]
    kickoff = dept_talk.project_minutes(pid, "kickoff")
    code = code_bundle(item, limit)
    return (f"# 要件定義書\n{read_artifact(pid, 'docs/requirements.md')}\n\n"
            f"# 設計書\n{read_artifact(pid, 'docs/design.md')}\n\n# 部長からのコメント・指示\n{boss_notes(item)}\n\n"
            + (f"# キックオフ会議の議事録（要点）\n{kickoff[:2000]}\n\n" if kickoff else "")
            + (f"# 今あるファイル\n{code}\n\n" if code else ""))


def do_fix(item, feedback, done_text, test_log=False):
    """白石さんが全部のファイルを見渡して直す（レビューの指摘・テストやデプロイの失敗）。直したファイルの一覧を返す"""
    pid = item["project_id"]
    rin = _member("m06")
    _working(item, rin, "失敗を調べて、直しています" if test_log else "指摘された所を直しています")
    max_tokens, limit = code_limits(rin)
    prompt = (
        whole_context(item, limit) + TEST_RULES + "\n" + QUALITY_RULES + "\n"
        + ("# 実際に動かしたテストの結果（失敗）\n" if test_log else "# 指摘された問題\n") + f"{feedback}\n\n"
        + ("" if test_log else "指摘が間違っている（今のままで正しく動く）と思ったら、直さずに、その理由を報告に書いてください。"
                               "指摘されていない所は変えないでください。\n") +
        "原因を突き止めてから直してください。コードとテストを見比べ、間違っているほうを直すこと。"
        "テストを消したり、確かめる内容を弱めたりして通してはいけません。"
        "テストのほうを直したときは、なぜテストが間違っていたのかを報告に書いてください。\n"
        "書くのは、直したファイルだけです。長さが足りなければ、大事なファイルから書いてください。\n" + EDIT_RULE + FILE_RULE + REPORT_RULE)
    text, stopped, cut = ask_full(item, rin, prompt, max_tokens=max_tokens, part="修正")
    allowed = {p for p in (item.get("artifacts") or {}) if not p.startswith(("drafts/", "docs/")) and p != "README.md"} \
        | {f["path"] for f in item.get("plan", [])}
    new_code = {p: c for p, c in split_files(text).items() if writable(p, allowed)}
    missed = []  # 置き換える所が見つからなかった書き換え
    for path, old, new in split_edits(text):
        if not writable(path, allowed):
            continue
        code = new_code.get(path)
        if code is None and path in (item.get("artifacts") or {}):
            code = read_artifact(pid, path)
        fixed = apply_edit(code or "", old, new)
        if fixed is None:
            missed.append(f"- {path}：\n{old[:300]}")
        else:
            new_code[path] = fixed
    changed = list(new_code)
    for path, code in new_code.items():
        save_artifact(item, path, code, "テスト" if path == TEST_PATH else "実装", rin["id"])
    report = split_report(outside_files(text))[1]
    dp.append_history(pid, rin["id"], rin["name"], (report + "\n" if report else "") + (
        "直したファイル：" + "、".join(changed) if changed else "直したファイルはありません。"))
    miss_note = ("\n\n（前回の EDIT のうち、次のものは元のコードが見つからず、直っていません。今のコードをよく見て書き直してください）\n"
                 + "\n".join(missed)) if missed else ""
    if test_log and missed and not changed:
        dp.update_fields(pid, {"check": {**(item.get("check") or {}), "log": feedback + miss_note}})
    if not test_log:
        more = int(item.get("fix_more", 0))
        if ((cut and changed) or missed) and more < 2:  # 途中で切れた・置き換えに失敗したら、残りを続けて直す
            done = f"\n\n（{'、'.join(changed)} は直しました。まだ直っていない所だけを続けてください）" if changed else ""
            dp.update_fields(pid, {"fix_more": more + 1, "review_feedback": feedback + done + miss_note})
            return changed
        if cut and not changed:
            if not stopped:
                _pause(item, "error", "直したコードが長すぎて、途中で切れました。古いコードのまま進めないように止めています。"
                       "白石さんのモデルを見直すか、指示を足して「再開」を押してください。")
            return changed
        dp.append_history(pid, rin["id"], rin["name"], done_text)
        dp.update_fields(pid, {"fix_report": report[:1500]})  # 指摘への返事（次のレビューで氷室さんが読む）
        _go_test(pid)
    return changed


# ファイルの種類ごとに、一緒に読ませる関係のファイル（料金を下げるため、全部は読ませない）
RELATED = {"front": ["backend/app.py"], "back": ["template.yaml"], "infra": ["backend/app.py"]}
RELATED_LIMIT = 12_000


def impl_context(item, path, owner):
    """対決で1ファイルだけ書くときの資料：設計書・要件の要点・ファイルの一覧・関係するファイルだけ"""
    pid = item["project_id"]
    arts = item.get("artifacts") or {}
    req = read_artifact(pid, "docs/requirements.md")
    design = read_artifact(pid, "docs/design.md")
    kickoff = dept_talk.project_minutes(pid, "kickoff")
    files_list = "\n".join(f"- {f['path']}（{f.get('purpose', '')}）" + ("　※できている" if f["path"] in arts else "")
                           for f in item.get("plan", []))
    related = [p for p in RELATED.get(owner, []) if p != path]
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
            + ("# 関係するファイル\n" + "\n\n".join(parts) + "\n\n" if parts else ""))


def waiting_check(item):
    """テストを動かしている最中か（結果が長く届かないときは、動かし直すために False を返す）"""
    check = item.get("check") or {}
    if item.get("stage") != "テスト" or check.get("state") != "running":
        return False
    try:
        return datetime.now(JST) - datetime.fromisoformat(check["started_at"]) < CHECK_STALE
    except (KeyError, ValueError):
        return False


def do_test(item):
    """テスト：CodeBuild で実際に動かす。通らなければ白石さんが直して、また動かす"""
    import dept_deploy
    pid = item["project_id"]
    check = item.get("check") or {}
    state = check.get("state", "")
    if state == "passed":
        dp.append_history(pid, "m06", _member("m06")["name"], "テストが全部通りました。レビューをお願いします。")
        _advance(item, "レビュー", check={})
        return
    if state == "error":
        dp.update_fields(pid, {"check": {}})
        _pause(item, "error", f"テストを動かせませんでした（{check.get('log', '')[-300:]}）。時間をおいて「再開」を押してください。")
        return
    if state != "failed":  # まだ動かしていない（または、結果が届かなかった）
        _working(item, _member("m06"), "テストを動かす準備をしています")
        dept_deploy.start_check(item)
        return
    tries = int(item.get("test_tries", 0))
    if tries >= MAX_TEST_FIX:
        _pause(item, "tests", f"テストが通るまで{MAX_TEST_FIX}回直しましたが、まだ通りません。作業を止めました。\n"
               f"最後の結果：\n{check.get('log', '')[-1200:]}\n\n"
               "指示を書いて「再開」するか、このまま完成にするかを決めてください。")
        return
    changed = do_fix(item, check.get("log", ""), "", test_log=True)
    # 直したら動かし直す。何も直せなかったら、同じ結果を見てもう一度考える（どちらも1回に数える）
    dp.update_fields(pid, {"test_tries": tries + 1, **({"check": {}} if changed else {})})


REVIEW_KINDS = {"broken": "動かない", "danger": "危ない", "minor": "できれば"}
REVIEW_RULE = (
    "# 判定の決まり\n"
    "- broken（動かない）：ふつうに使うと、間違った結果になる・止まる・要件の機能が使えない\n"
    "- danger（危ない）：鍵や個人情報の漏れ、他人のデータの読み書き、料金が大きくふくらむおそれ\n"
    "- minor（できれば）：それ以外の全部。書き方の好み、もっと絞れる権限、足したほうがよいテスト、将来の備え、"
    "要件に書いていない使い勝手など\n"
    "- broken と danger は、scenario に「何をすると、何が起きるか」を具体的に書けるものだけ。"
    "「場合がある」「かもしれない」としか書けないものは minor にする\n"
    "- テスト（pytest）・JavaScript の文法・template.yaml の文法と参照名・画面のファイルが届くことは、"
    "機械が実際に確かめて合格しています。これらを「動かない」と指摘しないこと\n"
    "- 認証なしの公開と、DynamoDBCrudPolicy のような SAM の標準の権限（自分の表だけ）は、この部で認めています\n"
    "- 指摘がなければ、fix は空の配列にする。無理に探さない\n\n"
    "# 書き方\n"
    "問題のある所だけを短く書く（全体で600字まで）。問題のない項目の一覧や表は書かない。\n"
    "最後に判定を ```json のコードブロックで次の形で書いてください。\n"
    '{"fix": [{"path": "直すファイル", "kind": "broken / danger / minor", "scenario": "何をすると何が起きるか", '
    '"problem": "問題と直し方"}]}\n\n')


def _reviewed_key(pid):
    return f"dept/{pid}/_build/reviewed.json"


def code_files(item):
    return {p: read_artifact(item["project_id"], p) for p in sorted(item.get("artifacts") or {})
            if not p.startswith(("drafts/", "docs/")) and p != "README.md"}


def save_reviewed(item):
    """レビューしたときのコードを残しておく（次のレビューで、変わった所だけを見るため）"""
    files.s3().put_object(Bucket=files.bucket(), Key=_reviewed_key(item["project_id"]),
                          Body=json.dumps(code_files(item), ensure_ascii=False).encode("utf-8"))


def changes_since_review(item):
    """前のレビューから変わった所（diff）。前の記録がなければ None"""
    try:
        obj = files.s3().get_object(Bucket=files.bucket(), Key=_reviewed_key(item["project_id"]))
        before = json.loads(obj["Body"].read())
    except Exception:
        return None
    now, parts = code_files(item), []
    for path in sorted(set(before) | set(now)):
        a, b = before.get(path, ""), now.get(path, "")
        if a != b:
            parts.append("".join(difflib.unified_diff(
                a.splitlines(True), b.splitlines(True), f"前/{path}", f"今/{path}", n=8)))
    return "\n".join(parts) or "（変わった所はありません）"


def read_verdict(body):
    """レビューの答えから指摘の一覧を取り出す。読めなければ None（合格とはみなさない）"""
    data = json_block(body)
    if not isinstance(data, dict) or not isinstance(data.get("fix"), list):
        return None
    out = []
    for x in data["fix"]:
        if not isinstance(x, dict) or not str(x.get("problem", "")).strip():
            continue
        kind = str(x.get("kind", "")).strip().lower()
        scenario = str(x.get("scenario", "")).strip()
        if kind not in REVIEW_KINDS or (kind != "minor" and not scenario):
            kind = "minor"  # 何が起きるかを書けない指摘では差し戻さない
        out.append({"path": str(x.get("path", ""))[:100], "kind": kind, "scenario": scenario[:500],
                    "problem": str(x["problem"])[:1000]})
    return out


def do_review(item):
    """1回目は全部を見る。2回目からは、前の指摘が直ったかと、変わった所だけを見る"""
    pid = item["project_id"]
    m = _member("m09")
    open_points = item.get("review_points") or []
    diff = changes_since_review(item) if open_points else None
    if diff is None:
        _working(item, m, "コードを点検しています")
        prompt = (
            "要件定義書・設計書・コード・テストを点検してください。\n"
            "見る点：要件どおりか / 動かない誤り / 鍵や個人情報の漏れ / 危ない書き方 / テストが要件を確かめているか。\n"
            "画面は、頭の中で1手ずつ動かして確かめること：途中の操作（リセット・連打・待ち時間中の操作）、エラーのとき、スマホの幅。\n"
            "2回目からは直した所しか見ません。差し戻すべき問題は、今回ですべて挙げてください。\n\n" + REVIEW_RULE
            + f"# 要件定義書\n{read_artifact(pid, 'docs/requirements.md')}\n\n"
            f"# 設計書\n{read_artifact(pid, 'docs/design.md')}\n\n# コードとテスト\n{code_bundle(item, code_limits(m)[1])}"
            + REPORT_RULE)
    else:
        _working(item, m, "直した所を確かめています")
        points = "\n".join(f"{i}. {x['path']}：{x['problem']}（{x.get('scenario', '')}）" for i, x in enumerate(open_points, 1))
        prompt = (
            "前回あなたが差し戻した指摘が直ったかを確かめてください。見るのは次の2つだけです。\n"
            "1. 前回の指摘が直ったか（まだなら、もう一度 fix に入れる）\n"
            "2. 今回変わった所が、新しく何かを壊していないか\n"
            "変わっていない所への新しい指摘はしないこと。白石さんの返事に筋が通っていれば、その指摘は取り下げてください。\n\n"
            + REVIEW_RULE + f"# 前回の指摘\n{points}\n\n# 白石さんの返事\n{item.get('fix_report') or '（なし）'}\n\n"
            f"# 部長からのコメント・指示\n{boss_notes(item)}\n\n# 変わった所（diff）\n{diff[:code_limits(m)[1]]}" + REPORT_RULE)
    text, stopped = ask(item, m, prompt, max_tokens=4000)
    body, report = split_report(text)
    rework = int((item.get("rework") or {}).get("実装", 0))
    number = int(item.get("review_count", 0)) + 1
    save_artifact(item, f"docs/review-{number}.md", body + "\n", "レビュー", m["id"])
    dp.update_fields(pid, {"review_count": number})
    dp.append_history(pid, m["id"], m["name"], report or "点検しました。")
    points = read_verdict(body)
    if points is None:  # 判定が読めないときに「合格」にしない
        again = int(item.get("review_retry", 0)) + 1
        dp.update_fields(pid, {"review_retry": again % 2})
        if again >= 2 and not stopped:
            _pause(item, "error", "レビューの判定を読み取れませんでした。「再開」を押すと、もう一度レビューします。")
        return
    save_reviewed(item)
    must = [x for x in points if x["kind"] != "minor"]
    minor = [x for x in points if x["kind"] == "minor"]
    dp.update_fields(pid, {"review_points": must, "review_retry": 0, "fix_report": ""})
    if minor:
        dp.append_history(pid, m["id"], m["name"], "差し戻すほどではないけれど、次に直すとよい所です：\n"
                          + "\n".join(f"- {x['path']}：{x['problem'][:200]}" for x in minor[:5]))
    if not must:
        dp.update_fields(pid, {"stage": "完成", "working_member": ""})
        return
    listing = "\n".join(f"- {x['path']}（{REVIEW_KINDS[x['kind']]}）：{x['problem']}\n  起きること：{x['scenario']}" for x in must)
    if rework >= dp.MAX_REWORK:
        # 残った指摘は review_points にあるので、「再開」すると、まずそこを直す
        dp.update_fields(pid, {"review_feedback": listing})
        if not stopped:
            _pause(item, "rework", f"レビューの差し戻しが上限（{dp.MAX_REWORK}回）に達したので、作業を止めました。残っている指摘：\n{listing}\n\n"
                   "このまま完成にするか、「再開」（あと1回だけ直します）かを決めてください。")
        return
    rw = dict(item.get("rework") or {})
    rw["実装"] = rework + 1
    dp.update_fields(pid, {"rework": rw})
    dp.append_history(pid, "m01", "真田 誠一",
                      f"氷室さんの指摘を受けて、実装に差し戻します（{rework + 1}回目 / 上限 {dp.MAX_REWORK}回）。\n{listing}")
    start_implementation(pid, [], "fix", listing)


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
        queue = [f["path"] for f in item.get("plan", [])] + [TEST_PATH]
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
        rw["実装"] = dp.MAX_REWORK  # 数え直さない。残った指摘をあと1回だけ直して、レビューも1回だけ
        fields.update({"rework": rw, "stage": "実装", "impl_mode": "fix", "impl_queue": [], "fix_more": 0})
    if item.get("pause_reason") == "tests":
        fields["test_tries"] = 0  # 直す回数を数え直して、最後の結果から続ける
    if item.get("pause_reason") == "error":
        fields["impl_empty"] = 0
        if (item.get("check") or {}).get("state") == "running":
            fields["check"] = {}  # 動かし始めに失敗したテストは、最初から
    dp.update_fields(project_id, fields)
    dp.append_history(project_id, "", "部長", "再開してください。")
    kick(project_id)


def finish_anyway(project_id):
    """差し戻しの上限で止まった案件を、そのまま完成に進める"""
    item = dp.get(project_id)
    if not item or item["status"] != "一時停止" or item.get("pause_reason") not in ("rework", "tests"):
        raise ValueError("この操作はできません。")
    dp.update_fields(project_id, {"status": "進行中", "pause_reason": "", "stage": "完成"})
    dp.append_history(project_id, "", "部長", "このまま完成に進めてください。")
    kick(project_id)

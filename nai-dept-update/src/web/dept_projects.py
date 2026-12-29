"""NAI v13: AIデジタル部（D2：依頼と案件）

部長（ユーザー）が依頼フォームから出した依頼を「案件」として管理する（DynamoDB: nai-dept-projects）。
- 段階: 受付 → 要件定義 → 設計 → 実装 → テスト → レビュー → 完成
- 部長の承認は「要件定義」と「設計」が終わったときの2回
- 差し戻し（やり直し）は、同じ段階で2回まで。超えたら止めて部長に相談する
- 上限金額（円）は案件ごと。8割で知らせ、超えそうなら止めて部長の判断を待つ
- 部員が作業を進める仕組み（D3）は dept_work.py。作業中に部長がコメントや上限金額を変えても
  消えないように、保存は「必要な項目だけ書き換える」（update_item）で行う
- 成果物（文書・コード）は S3 の dept/<案件ID>/ に置き、案件には一覧（artifacts）だけを持つ
"""
import os
import uuid
from datetime import datetime, timedelta, timezone

import boto3

import config

JST = timezone(timedelta(hours=9))
PROJECTS_TABLE = os.environ.get("NAI_DEPT_PROJECTS_TABLE", "nai-dept-projects")
TOPIC_ARN = os.environ.get("NAI_BRIEFING_TOPIC_ARN", "")

STAGES = ["受付", "要件定義", "設計", "実装", "テスト", "レビュー", "完成"]
APPROVAL_STAGES = ["要件定義", "設計"]
MAX_REWORK = 2
ALERT_RATIO = 0.8

# 状態：進行中 / 承認待ち / 一時停止（上限金額・差し戻しの上限・テストが通らない） / 完了 / 中止
STATUSES = ["進行中", "承認待ち", "一時停止", "完了", "中止"]

# 段階ごとの担当（部員の id。dept.DEFAULT_MEMBERS と同じ）
STAGE_OWNERS = {
    "受付": "m01", "要件定義": "m02", "設計": "m03", "実装": "m06",
    "テスト": "m06", "レビュー": "m09", "完成": "m01",
}

USERS_CHOICES = ["自分だけ", "家族", "社内の数人", "社内の多くの人", "一般公開"]
MAX_BUDGET_JPY = 100_000
MAX_FILES = 10

_db = None


def _table():
    global _db
    if _db is None:
        _db = boto3.resource("dynamodb", region_name=config.REGION)
    return _db.Table(PROJECTS_TABLE)


def _now():
    return datetime.now(JST).isoformat(timespec="seconds")


def _check(values, partial=False):
    """依頼フォームの入力を確かめて整える"""
    out = {}
    if not partial or "title" in values:
        title = str(values.get("title", "")).strip()[:60]
        if not title:
            raise ValueError("案件名を入力してください。")
        out["title"] = title
    if not partial or "request" in values:
        req = str(values.get("request", "")).strip()[:4000]
        if not req:
            raise ValueError("作りたいものを入力してください。")
        out["request"] = req
    if not partial or "users" in values:
        users = str(values.get("users", "")).strip()[:50]
        if not users:
            raise ValueError("使う人を選んでください。")
        out["users"] = users
    if not partial or "budget_jpy" in values:
        try:
            budget = int(str(values.get("budget_jpy", "")).replace(",", "").replace("円", ""))
        except ValueError:
            raise ValueError("上限金額は数字（円）で入力してください。")
        if budget < 10 or budget > MAX_BUDGET_JPY:
            raise ValueError(f"上限金額は 10円〜{MAX_BUDGET_JPY:,}円で入力してください。")
        out["budget_jpy"] = budget
    if not partial or "deadline" in values:
        deadline = str(values.get("deadline") or "").strip()
        if deadline:
            try:
                deadline = datetime.strptime(deadline, "%Y-%m-%d").strftime("%Y-%m-%d")
            except ValueError:
                raise ValueError("期限は 2026-12-31 のような形で入力してください。")
        out["deadline"] = deadline
    if not partial or "file_ids" in values:
        ids = [str(x) for x in (values.get("file_ids") or [])][:MAX_FILES]
        out["file_ids"] = ids
    return out


def create(values):
    data = _check(values)
    now = _now()
    item = {
        "project_id": uuid.uuid4().hex,
        **data,
        "stage": "受付",
        "status": "進行中",
        "cost_micro_usd": 0,
        "alerted": False,
        "rework": {},
        "approvals": {s: "" for s in APPROVAL_STAGES},
        "history": [{"at": now, "member_id": "", "name": "部長", "text": "依頼を出しました。"}],
        "artifacts": {},
        "running": "",
        "created_at": now,
        "updated_at": now,
    }
    _table().put_item(Item=item)
    return item


def get(project_id):
    return _table().get_item(Key={"project_id": project_id}).get("Item")


def list_all():
    items, start = [], None
    while True:
        kwargs = {"ExclusiveStartKey": start} if start else {}
        res = _table().scan(**kwargs)
        items.extend(res.get("Items", []))
        start = res.get("LastEvaluatedKey")
        if not start:
            break
    return sorted(items, key=lambda i: i.get("created_at", ""), reverse=True)


def _put(item):
    item["updated_at"] = _now()
    _table().put_item(Item=item)
    return item


def update_basic(project_id, values):
    """依頼の内容（案件名・作りたいもの・使う人・上限金額・期限・参考ファイル）を直す。
    上限金額を上げて止まっていた案件が再開できるようになったら、resumed=True を返す"""
    item = get(project_id)
    if not item:
        return None, False
    if item["status"] in ("完了", "中止"):
        raise ValueError("完了・中止した案件は直せません。")
    data = _check(values, partial=True)
    changed = {k: v for k, v in data.items() if v != item.get(k)}
    if not changed:
        return item, False
    update_fields(project_id, changed)
    append_history(project_id, "", "部長", "依頼の内容を直しました。")
    resumed = False
    if "budget_jpy" in changed and item["status"] == "一時停止" and cost_jpy(item) < changed["budget_jpy"] \
            and item.get("pause_reason") == "budget":
        update_fields(project_id, {"status": "進行中", "pause_reason": "", "alerted": False})
        append_history(project_id, "", "部長", f"上限金額を {changed['budget_jpy']:,}円 に上げました。続けてください。")
        resumed = True
    return get(project_id), resumed


def cancel(project_id):
    item = get(project_id)
    if not item:
        return None
    if item["status"] != "中止":
        update_fields(project_id, {"status": "中止"})
        append_history(project_id, "", "部長", "案件を中止しました。")
    return get(project_id)


# ---- 必要な項目だけ書き換える（作業中の部員と、部長の操作がぶつからないように） ----

def update_fields(project_id, fields):
    if not fields:
        return
    names, values, sets = {"#u": "updated_at"}, {":u": _now()}, ["#u = :u"]
    for i, (k, v) in enumerate(fields.items()):
        names[f"#f{i}"] = k
        values[f":v{i}"] = v
        sets.append(f"#f{i} = :v{i}")
    _table().update_item(Key={"project_id": project_id}, UpdateExpression="SET " + ", ".join(sets),
                         ExpressionAttributeNames=names, ExpressionAttributeValues=values)


def append_history(project_id, member_id, name, text):
    entry = {"at": _now(), "member_id": member_id, "name": name, "text": str(text)[:3000]}
    _table().update_item(
        Key={"project_id": project_id},
        UpdateExpression="SET #h = list_append(if_not_exists(#h, :empty), :e), #u = :u",
        ExpressionAttributeNames={"#h": "history", "#u": "updated_at"},
        ExpressionAttributeValues={":e": [entry], ":empty": [], ":u": _now()},
    )


def set_artifact(project_id, path, meta):
    """成果物の一覧に1つ足す（同じ名前なら上書き）"""
    _table().update_item(
        Key={"project_id": project_id},
        UpdateExpression="SET #a = if_not_exists(#a, :empty)",
        ExpressionAttributeNames={"#a": "artifacts"}, ExpressionAttributeValues={":empty": {}},
    )
    _table().update_item(
        Key={"project_id": project_id},
        UpdateExpression="SET #a.#p = :m",
        ExpressionAttributeNames={"#a": "artifacts", "#p": path}, ExpressionAttributeValues={":m": meta},
    )


# 料金の内訳を記録する項目の名前（段階ごと。会議は別に数える）
COST_PARTS = {"受付": "cs_intake", "要件定義": "cs_req", "設計": "cs_design", "実装": "cs_impl", "テスト": "cs_test",
              "レビュー": "cs_review", "完成": "cs_finish", "会議": "cs_meeting", "修正": "cs_fix", "対決": "cs_battle"}


def add_cost_atomic(project_id, micro_usd, part=""):
    """料金を足して（part があれば内訳にも）、上限の8割・上限到達を確かめる。知らせる文を返す（なければ空）"""
    expr, values = "ADD cost_micro_usd :c", {":c": int(micro_usd)}
    names = {}
    if part in COST_PARTS:
        expr += ", #p :c"
        names["#p"] = COST_PARTS[part]
    kwargs = {"ExpressionAttributeNames": names} if names else {}
    res = _table().update_item(
        Key={"project_id": project_id}, UpdateExpression=expr,
        ExpressionAttributeValues=values, ReturnValues="ALL_NEW", **kwargs)
    item = res["Attributes"]
    used, budget = cost_jpy(item), int(item["budget_jpy"])
    if used >= budget and item["status"] in ("進行中", "承認待ち"):
        update_fields(project_id, {"status": "一時停止", "pause_reason": "budget"})
        msg = f"使った金額（約{used:.0f}円）が上限金額（{budget:,}円）に達したので、作業を止めました。"
        append_history(project_id, "m01", "真田 誠一", msg + "続けるときは「依頼を直す」で上限金額を上げてください。")
        return msg
    if used >= budget * ALERT_RATIO and not item.get("alerted"):
        update_fields(project_id, {"alerted": True})
        msg = f"使った金額が約{used:.0f}円になり、上限金額（{budget:,}円）の8割を超えました。"
        append_history(project_id, "m01", "真田 誠一", msg)
        return msg
    return ""


def try_lock(project_id, run_id, stale_minutes=20):
    """作業の番を取る（同じ案件を2つの作業が同時に進めないように）。取れたら True"""
    stale = (datetime.now(JST) - timedelta(minutes=stale_minutes)).isoformat(timespec="seconds")
    try:
        _table().update_item(
            Key={"project_id": project_id},
            UpdateExpression="SET running = :r, running_since = :t",
            ConditionExpression="attribute_not_exists(running) OR running = :e OR running = :r OR running_since < :s",
            ExpressionAttributeValues={":r": run_id, ":t": _now(), ":e": "", ":s": stale},
        )
        return True
    except _table().meta.client.exceptions.ConditionalCheckFailedException:
        return False


def unlock(project_id, run_id):
    try:
        _table().update_item(
            Key={"project_id": project_id}, UpdateExpression="SET running = :e, working_on = :e",
            ConditionExpression="running = :r", ExpressionAttributeValues={":e": "", ":r": run_id})
    except _table().meta.client.exceptions.ConditionalCheckFailedException:
        pass


def delete(project_id):
    _table().delete_item(Key={"project_id": project_id})


def add_history(item, member_id, name, text):
    item.setdefault("history", []).append({"at": _now(), "member_id": member_id, "name": name, "text": text[:2000]})
    item["history"] = item["history"][-200:]


def cost_jpy(item):
    return config.micro_usd_to_jpy(int(item.get("cost_micro_usd", 0)))


def add_cost(item, micro_usd):
    """AI の料金を案件に足す。上限の8割で知らせ、上限を超えたら一時停止にする。知らせる文を返す"""
    item["cost_micro_usd"] = int(item.get("cost_micro_usd", 0)) + int(micro_usd)
    used, budget = cost_jpy(item), int(item["budget_jpy"])
    if used >= budget and item["status"] == "進行中":
        item["status"] = "一時停止"
        item["pause_reason"] = "budget"
        msg = f"使った金額（約{used:.0f}円）が上限金額（{budget:,}円）に達したので、作業を止めました。"
        add_history(item, "m01", "真田 誠一", msg + "続けるときは上限金額を上げてください。")
        return msg
    if used >= budget * ALERT_RATIO and not item.get("alerted"):
        item["alerted"] = True
        msg = f"使った金額が約{used:.0f}円になり、上限金額（{budget:,}円）の8割を超えました。"
        add_history(item, "m01", "真田 誠一", msg)
        return msg
    return ""


def public(item, with_history=False):
    stage = item.get("stage", "受付")
    out = {
        "id": item["project_id"],
        "title": item["title"],
        "request": item["request"],
        "users": item["users"],
        "budget_jpy": int(item["budget_jpy"]),
        "deadline": item.get("deadline", ""),
        "file_ids": list(item.get("file_ids", [])),
        "stage": stage,
        "stage_index": STAGES.index(stage) if stage in STAGES else 0,
        "status": item.get("status", "進行中"),
        "cost_jpy": round(cost_jpy(item), 1),
        "cost_parts": [{"part": k, "jpy": round(config.micro_usd_to_jpy(int(item.get(v, 0))), 1)}
                       for k, v in COST_PARTS.items() if int(item.get(v, 0))],
        "approvals": dict(item.get("approvals", {})),
        "rework": {k: int(v) for k, v in item.get("rework", {}).items()},
        "owner_id": item.get("working_member") or STAGE_OWNERS.get(stage, "m01"),
        "running": bool(item.get("running")),
        "plan": [{"path": f["path"], "owner": f.get("owner", ""), "purpose": f.get("purpose", "")}
                 for f in item.get("plan", [])],
        "battle_files": list(item.get("battle_files", [])),
        "battle": _battle_public(item.get("pending_battle")),
        "working_on": item.get("working_on", ""),
        "pause_reason": item.get("pause_reason", ""),
        "checking": stage == "テスト" and (item.get("check") or {}).get("state") == "running",
        "test_tries": int(item.get("test_tries", 0)),
        "artifacts": sorted(
            [{"path": k, "stage": v.get("stage", ""), "by": v.get("by", ""), "size": int(v.get("size", 0)),
              "at": v.get("at", "")} for k, v in (item.get("artifacts") or {}).items()],
            key=lambda a: (STAGES.index(a["stage"]) if a["stage"] in STAGES else 99, a["path"])),
        "created_at": item.get("created_at", ""),
        "updated_at": item.get("updated_at", ""),
    }
    if with_history:
        out["history"] = list(item.get("history", []))
    return out


def _battle_public(b):
    """判定待ちの対決。どちらのモデルが書いたかは、判定まで見せない"""
    if not b:
        return None
    return {"path": b["path"], "left": "drafts/battle-left/" + b["path"], "right": "drafts/battle-right/" + b["path"],
            "choice": b.get("choice", "")}


def notify(subject, text):
    """部の知らせをメール（SNS）で届ける。件名は英数字だけにする（SNS の決まり）"""
    if not TOPIC_ARN:
        return False
    boto3.client("sns", region_name=config.REGION).publish(
        TopicArn=TOPIC_ARN, Subject=("NAI Digital Dept: " + subject)[:99], Message=text)
    return True


def leader_ack_prompt(item, leader):
    """受付のときに、リーダーが部長に返すひと言を作るための指示"""
    return (
        f"あなたは AIデジタル部のリーダー、{leader['name']}です。性格：{leader['personality']}\n"
        "部長から次の依頼が届きました。受け付けたことを部長に伝えてください。\n"
        "- 3〜5文、丁寧語で。最初に依頼の要点を一言でまとめる\n"
        "- このあとすぐ要件定義担当の早瀬 詩織さんが要件定義書にまとめ、できたら部長に確認をお願いする流れを伝える\n"
        "- 気になる点があれば「要件定義書の確認事項に入れておきます」と伝える（ここでは質問しない）\n"
        "- 見出しや箇条書きは使わない\n\n"
        f"案件名：{item['title']}\n作りたいもの：{item['request']}\n使う人：{item['users']}\n"
        f"上限金額：{int(item['budget_jpy']):,}円\n期限：{item.get('deadline') or 'なし'}\n"
        f"参考ファイル：{len(item.get('file_ids', []))}件"
    )

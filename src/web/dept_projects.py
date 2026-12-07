"""NAI v13: AIデジタル部（D2：依頼と案件）

部長（ユーザー）が依頼フォームから出した依頼を「案件」として管理する（DynamoDB: nai-dept-projects）。
- 段階: 受付 → 要件定義 → 設計 → 実装 → テスト → レビュー → 完成
- 部長の承認は「要件定義」と「設計」が終わったときの2回
- 差し戻し（やり直し）は、同じ段階で2回まで。超えたら止めて部長に相談する
- 上限金額（円）は案件ごと。8割で知らせ、超えそうなら止めて部長の判断を待つ
- 実際に部員が作業を進める仕組みは D3 で作る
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

# 状態：進行中 / 承認待ち / 一時停止（上限金額や差し戻しの上限） / 完了 / 中止
STATUSES = ["進行中", "承認待ち", "一時停止", "完了", "中止"]

# 段階ごとの担当（部員の id。dept.DEFAULT_MEMBERS と同じ）
STAGE_OWNERS = {
    "受付": "m01", "要件定義": "m02", "設計": "m03", "実装": "m06",
    "テスト": "m08", "レビュー": "m09", "完成": "m01",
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
    """依頼の内容（案件名・作りたいもの・使う人・上限金額・期限・参考ファイル）を直す"""
    item = get(project_id)
    if not item:
        return None
    if item["status"] in ("完了", "中止"):
        raise ValueError("完了・中止した案件は直せません。")
    data = _check(values, partial=True)
    changed = [k for k in data if data[k] != item.get(k)]
    item.update(data)
    if changed:
        add_history(item, "", "部長", "依頼の内容を直しました。")
    # 上限金額を上げて、使った金額が上限を下回ったら、止めていた案件を再開できるようにする
    if "budget_jpy" in data and item["status"] == "一時停止" and cost_jpy(item) < item["budget_jpy"]:
        item["status"] = "進行中"
        add_history(item, "", "部長", f"上限金額を {item['budget_jpy']:,}円 に上げて、再開しました。")
    return _put(item)


def cancel(project_id):
    item = get(project_id)
    if not item:
        return None
    if item["status"] != "中止":
        item["status"] = "中止"
        add_history(item, "", "部長", "案件を中止しました。")
    return _put(item)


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
        "approvals": dict(item.get("approvals", {})),
        "rework": {k: int(v) for k, v in item.get("rework", {}).items()},
        "owner_id": STAGE_OWNERS.get(stage, "m01"),
        "created_at": item.get("created_at", ""),
        "updated_at": item.get("updated_at", ""),
    }
    if with_history:
        out["history"] = list(item.get("history", []))
    return out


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
        "- 次は要件定義担当の早瀬 詩織さんがまとめ、部長に確認をお願いする流れであることを伝える\n"
        "- 気になる点や確認したい点があれば1つだけ質問する（なければ質問しない）\n"
        "- 見出しや箇条書きは使わない\n\n"
        f"案件名：{item['title']}\n作りたいもの：{item['request']}\n使う人：{item['users']}\n"
        f"上限金額：{int(item['budget_jpy']):,}円\n期限：{item.get('deadline') or 'なし'}\n"
        f"参考ファイル：{len(item.get('file_ids', []))}件"
    )

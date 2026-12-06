"""NAI v10: 家計簿

- 1件の記録 = 日付・収入か支出か・金額（円）・分類・メモ
- 記録は DynamoDB（nai-household）に、月ごと（PK: month = "2026-12"）に並べて保存する
  SK: entry_id = "2026-12-06_<ランダム>" なので、月の中で日付順に並ぶ
- 分類と月の予算は nai-settings（key = "household"）に保存する
- レシートの写真は AI（Haiku）に読ませて、日付・金額・店名・分類の下書きを作る
"""
import csv
import io
import os
import re
import uuid
from datetime import datetime, timedelta, timezone

import boto3
from boto3.dynamodb.conditions import Key

import config

JST = timezone(timedelta(hours=9))
HOUSEHOLD_TABLE = os.environ.get("NAI_HOUSEHOLD_TABLE", "nai-household")
SETTINGS_TABLE = os.environ.get("NAI_SETTINGS_TABLE", "nai-settings")
SETTINGS_KEY = "household"
MAX_AMOUNT = 100_000_000  # 1件の上限（1億円）
MAX_ENTRIES_PER_MONTH = 2000

DEFAULT_EXPENSE = [
    {"name": "食費", "budget": 0}, {"name": "日用品", "budget": 0}, {"name": "交通費", "budget": 0},
    {"name": "住居・光熱", "budget": 0}, {"name": "通信", "budget": 0}, {"name": "医療", "budget": 0},
    {"name": "趣味・娯楽", "budget": 0}, {"name": "交際費", "budget": 0}, {"name": "衣服", "budget": 0},
    {"name": "その他", "budget": 0},
]
DEFAULT_INCOME = ["給与", "その他収入"]
KINDS = {"expense": "支出", "income": "収入"}

_db = None


def _resource():
    global _db
    if _db is None:
        _db = boto3.resource("dynamodb", region_name=config.REGION)
    return _db


def _entries():
    return _resource().Table(HOUSEHOLD_TABLE)


def _settings():
    return _resource().Table(SETTINGS_TABLE)


def now():
    return datetime.now(JST)


def this_month():
    return now().strftime("%Y-%m")


def check_month(month):
    month = str(month or "").strip() or this_month()
    if not re.fullmatch(r"20\d\d-(0[1-9]|1[0-2])", month):
        raise ValueError("月は 2026-12 のような形で指定してください。")
    return month


def check_date(value):
    value = str(value or "").strip() or now().strftime("%Y-%m-%d")
    value = value.replace("/", "-")
    try:
        return datetime.strptime(value, "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        raise ValueError("日付は 2026-12-06 のような形で指定してください。")


# ---- 分類と予算 ----

def get_settings():
    item = _settings().get_item(Key={"key": SETTINGS_KEY}).get("Item") or {}
    expense = [{"name": c["name"], "budget": int(c.get("budget", 0))} for c in item.get("expense", DEFAULT_EXPENSE)]
    income = list(item.get("income", DEFAULT_INCOME))
    return {"expense": expense, "income": income}


def save_settings(expense, income):
    """分類と予算を保存する。expense = [{"name", "budget"}], income = ["給与", ...]"""
    names = set()
    clean_expense = []
    for c in expense:
        name = str(c.get("name", "")).strip()[:20]
        if not name or name in names:
            continue
        names.add(name)
        budget = int(c.get("budget") or 0)
        if budget < 0 or budget > MAX_AMOUNT:
            raise ValueError("予算は 0〜1億円で入力してください。")
        clean_expense.append({"name": name, "budget": budget})
    clean_income = []
    for c in income:
        name = str(c).strip()[:20]
        if name and name not in clean_income:
            clean_income.append(name)
    if not clean_expense or not clean_income:
        raise ValueError("支出と収入の分類は、それぞれ1つ以上必要です。")
    if len(clean_expense) > 30 or len(clean_income) > 10:
        raise ValueError("分類は支出30個・収入10個までです。")
    _settings().put_item(Item={"key": SETTINGS_KEY, "expense": clean_expense, "income": clean_income})
    return {"expense": clean_expense, "income": clean_income}


# ---- 記録 ----

def _clean(date, kind, amount, category, memo, settings=None):
    """入力を確かめて、保存する形に整える"""
    kind = str(kind or "expense")
    if kind not in KINDS:
        raise ValueError("kind は expense（支出）か income（収入）です。")
    try:
        amount = int(round(float(str(amount).replace(",", "").replace("円", "").replace("¥", ""))))
    except ValueError:
        raise ValueError("金額は数字で入力してください。")
    if amount <= 0 or amount > MAX_AMOUNT:
        raise ValueError("金額は 1円〜1億円で入力してください。")
    settings = settings or get_settings()
    allowed = [c["name"] for c in settings["expense"]] if kind == "expense" else settings["income"]
    category = str(category or "").strip()
    if category not in allowed:
        category = "その他" if kind == "expense" and "その他" in allowed else allowed[-1]
    return {
        "date": check_date(date), "kind": kind, "amount": amount,
        "category": category, "memo": str(memo or "").strip()[:100],
    }


def public(item):
    return {
        "id": item["entry_id"], "month": item["month"], "date": item["date"], "kind": item["kind"],
        "amount": int(item["amount"]), "category": item["category"], "memo": item.get("memo", ""),
        "source": item.get("source", "manual"),
    }


def add(date, kind, amount, category, memo="", source="manual"):
    data = _clean(date, kind, amount, category, memo)
    month = data["date"][:7]
    item = dict(data, month=month, entry_id=f"{data['date']}_{uuid.uuid4().hex[:12]}",
                source=source, created_at=now().isoformat(timespec="seconds"))
    _entries().put_item(Item=item)
    return public(item)


def get(month, entry_id):
    return _entries().get_item(Key={"month": month, "entry_id": entry_id}).get("Item")


def update(month, entry_id, values):
    """記録を直す。日付が変わると並び順のキーも変わるので、作り直す"""
    old = get(check_month(month), entry_id)
    if not old:
        return None
    data = _clean(values.get("date", old["date"]), values.get("kind", old["kind"]),
                  values.get("amount", old["amount"]), values.get("category", old["category"]),
                  values.get("memo", old.get("memo", "")))
    if data["date"] == old["date"]:
        item = dict(old, **data)
    else:
        item = dict(old, **data, month=data["date"][:7], entry_id=f"{data['date']}_{uuid.uuid4().hex[:12]}")
        _entries().delete_item(Key={"month": old["month"], "entry_id": old["entry_id"]})
    _entries().put_item(Item=item)
    return public(item)


def delete(month, entry_id):
    _entries().delete_item(Key={"month": check_month(month), "entry_id": entry_id})


def list_month(month):
    month = check_month(month)
    items, start = [], None
    while True:
        kwargs = {"KeyConditionExpression": Key("month").eq(month)}
        if start:
            kwargs["ExclusiveStartKey"] = start
        res = _entries().query(**kwargs)
        items.extend(res.get("Items", []))
        start = res.get("LastEvaluatedKey")
        if not start or len(items) >= MAX_ENTRIES_PER_MONTH:
            break
    return [public(i) for i in items]


def summary(month, entries=None, settings=None):
    """月の合計。分類ごとの支出と予算、収入、差し引き"""
    month = check_month(month)
    entries = list_month(month) if entries is None else entries
    settings = settings or get_settings()
    spent, income_by = {}, {}
    for e in entries:
        target = spent if e["kind"] == "expense" else income_by
        target[e["category"]] = target.get(e["category"], 0) + e["amount"]
    categories = []
    for c in settings["expense"]:
        categories.append({"category": c["name"], "amount": spent.pop(c["name"], 0), "budget": c["budget"]})
    for name, amount in spent.items():  # 分類を消したあとに残っている記録
        categories.append({"category": name, "amount": amount, "budget": 0})
    expense = sum(c["amount"] for c in categories)
    income = sum(income_by.values())
    budget = sum(c["budget"] for c in categories)
    return {
        "month": month, "expense": expense, "income": income, "balance": income - expense,
        "budget": budget, "count": len(entries),
        "categories": categories,
        "income_categories": [{"category": k, "amount": v} for k, v in income_by.items()],
    }


def to_csv(month):
    """Excel で開けるように、BOM 付きの UTF-8 にする"""
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["日付", "収支", "分類", "金額", "メモ"])
    for e in list_month(month):
        w.writerow([e["date"], KINDS[e["kind"]], e["category"], e["amount"], e["memo"]])
    return "﻿" + out.getvalue()


# ---- レシートの読み取り ----

RECEIPT_TOOL = {
    "name": "record_receipt",
    "description": "レシートから読み取った内容を記録する",
    "inputSchema": {"json": {
        "type": "object",
        "properties": {
            "is_receipt": {"type": "boolean", "description": "レシートや領収書の画像なら true"},
            "date": {"type": "string", "description": "日付 YYYY-MM-DD。読めなければ空"},
            "amount": {"type": "integer", "description": "支払った合計金額（税込、円）"},
            "store": {"type": "string", "description": "店名"},
            "category": {"type": "string", "description": "分類（指定の一覧から1つ）"},
            "items": {"type": "string", "description": "主な品目を短く（例：牛乳、パン ほか3点）"},
        },
        "required": ["is_receipt", "amount", "category"],
    }},
}


def read_receipt(bedrock, data, image_format):
    """レシートの写真を AI に読ませる。(下書き, 料金 micro USD) を返す"""
    settings = get_settings()
    names = [c["name"] for c in settings["expense"]]
    model = config.find_model(config.ROUTER_MODEL_ID)
    response = bedrock.converse(
        modelId=model["id"],
        system=[{"text": (
            "あなたは家計簿の記帳係です。画像のレシートを読み取り、record_receipt で記録してください。\n"
            f"- 分類は次から1つ選ぶ: {'、'.join(names)}\n"
            f"- 年が書かれていなければ {now().year} 年とする。今日は {now().strftime('%Y-%m-%d')}\n"
            "- 金額は値引き後・税込の支払い合計。レシートでなければ is_receipt を false にする"
        )}],
        messages=[{"role": "user", "content": [
            {"image": {"format": image_format, "source": {"bytes": data}}},
            {"text": "このレシートを読み取ってください。"},
        ]}],
        toolConfig={"tools": [{"toolSpec": RECEIPT_TOOL}], "toolChoice": {"tool": {"name": "record_receipt"}}},
        inferenceConfig={"maxTokens": 500},
    )
    usage = response.get("usage", {})
    cost = config.cost_micro_usd(model, usage.get("inputTokens", 0), usage.get("outputTokens", 0))
    got = {}
    for b in response["output"]["message"]["content"]:
        if "toolUse" in b:
            got = b["toolUse"]["input"]
    if not got.get("is_receipt", False):
        return {"error": "レシートとして読み取れませんでした。明るい場所で、全体が写るように撮ってください。"}, cost
    try:
        date = check_date(got.get("date"))
    except ValueError:
        date = now().strftime("%Y-%m-%d")
    category = got.get("category") if got.get("category") in names else ("その他" if "その他" in names else names[-1])
    memo = " ".join(x for x in [str(got.get("store", "")).strip(), str(got.get("items", "")).strip()] if x)[:100]
    return {"date": date, "kind": "expense", "amount": int(got.get("amount") or 0),
            "category": category, "memo": memo}, cost


# ---- バトラー・チャット向けの短いまとめ ----

def brief(month=None):
    """お知らせやチャットで使う、今月の支出のまとめ（予算に近い・超えた分類を目立たせる）"""
    s = summary(month or this_month())
    if not s["count"]:
        return {"month": s["month"], "note": "この月の記録はまだありません。"}
    watch = []
    for c in s["categories"]:
        if c["budget"] and c["amount"] >= c["budget"] * 0.8:
            watch.append({"category": c["category"], "spent": c["amount"], "budget": c["budget"],
                          "status": "予算超え" if c["amount"] > c["budget"] else "予算の8割以上"})
    return {"month": s["month"], "expense": s["expense"], "income": s["income"], "budget": s["budget"],
            "balance": s["balance"], "watch": watch}

"""NAI v14: バトラーの TODO（やること）

NAI の中（DynamoDB の nai-settings、key = "todos"）に持つ。
1件 = 名前・期限（なくてもよい）・終わったか。終わってから30日たったものは自動で片付ける。
"""
import os
import uuid
from datetime import datetime, timedelta, timezone

import boto3

import config

JST = timezone(timedelta(hours=9))
SETTINGS_TABLE = os.environ.get("NAI_SETTINGS_TABLE", "nai-settings")
KEY = "todos"
MAX_TODOS = 300

_db = None


def _table():
    global _db
    if _db is None:
        _db = boto3.resource("dynamodb", region_name=config.REGION)
    return _db.Table(SETTINGS_TABLE)


def _now():
    return datetime.now(JST)


def _check_due(value):
    value = str(value or "").strip().replace("/", "-")
    if not value:
        return ""
    try:
        return datetime.strptime(value[:10], "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        raise ValueError("期限は 2026-12-10 のような形で指定してください。")


def _load():
    item = _table().get_item(Key={"key": KEY}).get("Item") or {}
    return list(item.get("todos", []))


def _save(todos):
    old = (_now() - timedelta(days=30)).isoformat()
    todos = [t for t in todos if not (t.get("done") and t.get("done_at", "") < old)]  # 古い終わったものは片付ける
    _table().put_item(Item={"key": KEY, "todos": todos[-MAX_TODOS:]})


def sort_key(t):
    # 終わっていないもの → 期限が近い順（期限なしは後ろ）→ 作った順
    return (bool(t.get("done")), t.get("due") or "9999-12-31", t.get("created_at", ""))


def list_todos(include_done=True):
    todos = sorted(_load(), key=sort_key)
    return todos if include_done else [t for t in todos if not t.get("done")]


def add(title, due=""):
    title = str(title or "").strip()[:200]
    if not title:
        raise ValueError("やることを入れてください。")
    todos = _load()
    if len([t for t in todos if not t.get("done")]) >= MAX_TODOS:
        raise ValueError("TODO が多すぎます。終わったものを片付けてください。")
    t = {"id": uuid.uuid4().hex[:12], "title": title, "due": _check_due(due), "done": False,
         "created_at": _now().isoformat(timespec="seconds"), "done_at": ""}
    todos.append(t)
    _save(todos)
    return t


def update(todo_id, values):
    todos = _load()
    t = next((x for x in todos if x["id"] == todo_id), None)
    if not t:
        return None
    if "title" in values:
        title = str(values["title"] or "").strip()[:200]
        if not title:
            raise ValueError("やることを入れてください。")
        t["title"] = title
    if "due" in values:
        t["due"] = _check_due(values["due"])
    if "done" in values:
        t["done"] = bool(values["done"])
        t["done_at"] = _now().isoformat(timespec="seconds") if t["done"] else ""
    _save(todos)
    return t


def delete(todo_id):
    todos = _load()
    left = [t for t in todos if t["id"] != todo_id]
    _save(left)
    return len(left) != len(todos)


def find(text):
    """名前の一部から、終わっていない TODO を探す（チャットで「〇〇終わった」と言われたとき用）"""
    text = str(text or "").strip()
    return [t for t in list_todos(include_done=False) if text and text in t["title"]]


def brief(days=2):
    """毎朝のお知らせ用：期限切れと、days 日以内が期限のもの"""
    today = _now().strftime("%Y-%m-%d")
    limit = (_now() + timedelta(days=days)).strftime("%Y-%m-%d")
    open_todos = list_todos(include_done=False)
    return {
        "overdue": [t["title"] + f"（期限 {t['due']}）" for t in open_todos if t.get("due") and t["due"] < today],
        "soon": [t["title"] + f"（期限 {t['due']}）" for t in open_todos if t.get("due") and today <= t["due"] <= limit],
        "open_count": len(open_todos),
    }

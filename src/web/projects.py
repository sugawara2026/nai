"""NAI v6: プロジェクト（DynamoDB: nai-projects）

プロジェクトは「名前」「指示文」「参考ファイル」を持ち、
その中の会話すべてで、指示文と参考ファイルが AI に渡される。
"""
import os
import uuid
from datetime import datetime, timedelta, timezone

import boto3

import config

JST = timezone(timedelta(hours=9))
PROJECTS_TABLE = os.environ.get("NAI_PROJECTS_TABLE", "nai-projects")

MAX_NAME = 50
MAX_INSTRUCTIONS = 4000
MAX_FILES = 5

_db = None


def table():
    global _db
    if _db is None:
        _db = boto3.resource("dynamodb", region_name=config.REGION)
    return _db.Table(PROJECTS_TABLE)


def _now():
    return datetime.now(JST).isoformat(timespec="seconds")


def public(item):
    return {
        "id": item["project_id"],
        "name": item.get("name", ""),
        "instructions": item.get("instructions", ""),
        "file_ids": list(item.get("file_ids", [])),
        "default_agent_id": item.get("default_agent_id") or "",
        "updated_at": item.get("updated_at", ""),
    }


def get(project_id):
    return table().get_item(Key={"project_id": project_id}).get("Item")


def list_all():
    items, kwargs = [], {}
    while True:
        res = table().scan(**kwargs)
        items.extend(res.get("Items", []))
        if "LastEvaluatedKey" not in res:
            break
        kwargs["ExclusiveStartKey"] = res["LastEvaluatedKey"]
    items.sort(key=lambda x: x.get("name", ""))
    return [public(i) for i in items]


def create(name, instructions="", file_ids=None, default_agent_id=""):
    now = _now()
    item = {
        "project_id": uuid.uuid4().hex,
        "name": name,
        "instructions": instructions,
        "file_ids": list(file_ids or []),
        "default_agent_id": default_agent_id or "",
        "created_at": now,
        "updated_at": now,
    }
    table().put_item(Item=item)
    return public(item)


def update(project_id, name, instructions, file_ids, default_agent_id=""):
    table().update_item(
        Key={"project_id": project_id},
        UpdateExpression="SET #n = :n, instructions = :i, file_ids = :f, default_agent_id = :a, updated_at = :u",
        ExpressionAttributeNames={"#n": "name"},
        ExpressionAttributeValues={
            ":n": name, ":i": instructions, ":f": list(file_ids), ":a": default_agent_id or "", ":u": _now(),
        },
        ConditionExpression="attribute_exists(project_id)",
    )


def delete(project_id):
    table().delete_item(Key={"project_id": project_id})

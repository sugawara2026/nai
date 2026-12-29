"""NAI v13: AIデジタル部（D4：会議と雑談）

- 会議は2回：設計の承認後の「キックオフ会議」と、完成後の「振り返り会議」
  参加者が1人ずつ、それぞれのモデルで順に発言する。最後に文月さんが議事録を書く
  部長は割り込まない。議事録を読んで、直したいところがあれば直す（直した議事録を部員が次の作業で読む）
- 振り返りで出た学びは「部の覚えておくこと」に残し、次の案件から部員が読む
- 雑談は1日1回、夕方に自動で（EventBridge Scheduler → chat_handler）。2〜3人が短く話す。安いモデルで
- 会議・雑談は DynamoDB（nai-dept-talks）に保存する
"""
import json
import os
import random
import re
import uuid
from datetime import datetime, timedelta, timezone

import boto3

import config
import dept
import store

JST = timezone(timedelta(hours=9))
TALKS_TABLE = os.environ.get("NAI_DEPT_TALKS_TABLE", "nai-dept-talks")
SETTINGS_TABLE = os.environ.get("NAI_SETTINGS_TABLE", "nai-settings")
MEMORY_KEY = "dept_memory"
CHAT_KEY = "dept_chat"
MAX_LESSONS = 30
CHEAP_MODEL = config.ROUTER_MODEL_ID  # 雑談と議事録は安いモデル（Haiku）

KICKOFF_MEMBERS = ["m01", "m03", "m04", "m05", "m07", "m06", "m09"]   # 真田・黒川・日向・鉄・大地・白石・氷室
RETRO_MEMBERS = ["m01", "m06", "m08", "m09", "m11"]            # 真田・白石・桃井・氷室・映

CHAT_TOPICS = [
    "最近の案件で一番大変だったこと",
    "AWS で料金を安くする小さな工夫",
    "読みやすいコードを書くコツ",
    "テストで見つけた変なバグの思い出",
    "Python の便利な書き方を1つ教え合う",
    "画面を使いやすくする小さな工夫",
    "セキュリティで気をつけていること",
    "休みの日の過ごし方と、仕事に役立ったこと",
    "Qwen と Claude、それぞれの得意なところ",
    "部長に褒められたいポイント",
    "新しく覚えたい技術",
    "紹介動画で伝わりやすい見せ方",
]

_db = None


def _resource():
    global _db
    if _db is None:
        _db = boto3.resource("dynamodb", region_name=config.REGION)
    return _db


def _talks():
    return _resource().Table(TALKS_TABLE)


def _settings():
    return _resource().Table(SETTINGS_TABLE)


def _now():
    return datetime.now(JST).isoformat(timespec="seconds")


def _bedrock():
    from dept_work import bedrock  # 読み取りの待ち時間を長くした接続を使い回す
    return bedrock()


def _say(model_id, system, prompt, max_tokens=400):
    """1回話してもらう。(文章, 料金 micro USD) を返す"""
    model = config.find_model(model_id) or config.find_model(CHEAP_MODEL)
    res = _bedrock().converse(
        modelId=model["id"], system=[{"text": system}],
        messages=[{"role": "user", "content": [{"text": prompt}]}],
        inferenceConfig={"maxTokens": max_tokens},
    )
    text = "".join(b.get("text", "") for b in res["output"]["message"]["content"]).strip()
    usage = res.get("usage", {})
    cost = config.cost_micro_usd(model, usage.get("inputTokens", 0), usage.get("outputTokens", 0))
    store.add_monthly_usage(cost)
    return text, cost


def _persona(m):
    return (f"あなたは AIデジタル部の {m['name']}（担当：{m['role']}）です。"
            f"性格：{m['personality']} 口ぐせ：「{m['catchphrase']}」（ときどき使う）。"
            "部員同士の会話なので、くだけすぎない話し言葉で話してください。"
            "自分の名前や「〇〇：」という話し手の表示は書かず、発言の中身だけを書いてください。")


def _transcript_text(lines):
    return "\n".join(f"{x['name']}：{x['text']}" for x in lines)


# ---- 部の覚えておくこと ----

def get_lessons():
    item = _settings().get_item(Key={"key": MEMORY_KEY}).get("Item") or {}
    return list(item.get("lessons", []))


def save_lessons(lessons):
    clean = []
    for x in lessons:
        text = str(x.get("text", "")).strip()[:200]
        if text:
            clean.append({"id": x.get("id") or uuid.uuid4().hex[:12], "text": text,
                          "from": str(x.get("from", ""))[:60], "at": x.get("at") or _now()})
    _settings().put_item(Item={"key": MEMORY_KEY, "lessons": clean[-MAX_LESSONS:]})
    return clean[-MAX_LESSONS:]


def delete_lesson(lesson_id):
    return save_lessons([x for x in get_lessons() if x["id"] != lesson_id])


def lessons_text():
    lessons = get_lessons()
    if not lessons:
        return ""
    return "# 部の覚えておくこと（これまでの案件の振り返りから）\n" + "\n".join(f"- {x['text']}" for x in lessons)


# ---- 会議・雑談の保存 ----

def save_talk(kind, title, lines, minutes="", project_id="", cost=0):
    item = {
        "talk_id": uuid.uuid4().hex, "kind": kind, "title": title[:100], "project_id": project_id,
        "lines": lines, "minutes": minutes, "minutes_edited": False, "cost_micro_usd": int(cost),
        "created_at": _now(),
    }
    _talks().put_item(Item=item)
    return item


def get_talk(talk_id):
    return _talks().get_item(Key={"talk_id": talk_id}).get("Item")


def list_talks(limit=50):
    items, start = [], None
    while True:
        kwargs = {"ExclusiveStartKey": start} if start else {}
        res = _talks().scan(ProjectionExpression="talk_id, kind, title, project_id, created_at, minutes_edited",
                            **kwargs)
        items.extend(res.get("Items", []))
        start = res.get("LastEvaluatedKey")
        if not start:
            break
    return sorted(items, key=lambda i: i.get("created_at", ""), reverse=True)[:limit]


def update_minutes(talk_id, minutes):
    minutes = str(minutes or "").strip()[:20000]
    if not minutes:
        raise ValueError("議事録を空にはできません。")
    _talks().update_item(Key={"talk_id": talk_id}, UpdateExpression="SET minutes = :m, minutes_edited = :t",
                         ConditionExpression="attribute_exists(talk_id)",
                         ExpressionAttributeValues={":m": minutes, ":t": True})


def delete_talk(talk_id):
    _talks().delete_item(Key={"talk_id": talk_id})


def project_minutes(project_id, kind):
    """案件の会議の議事録（部長が直していれば直したもの）"""
    for t in list_talks(200):
        if t.get("project_id") == project_id and t.get("kind") == kind:
            full = get_talk(t["talk_id"])
            return (full or {}).get("minutes", "")
    return ""


def public_talk(item, full=False):
    out = {"id": item["talk_id"], "kind": item.get("kind", ""), "title": item.get("title", ""),
           "project_id": item.get("project_id", ""), "created_at": item.get("created_at", ""),
           "minutes_edited": bool(item.get("minutes_edited"))}
    if full:
        out["lines"] = list(item.get("lines", []))
        out["minutes"] = item.get("minutes", "")
        out["cost_jpy"] = round(config.micro_usd_to_jpy(int(item.get("cost_micro_usd", 0))), 2)
    return out


def _talk_model(m):
    """会議と雑談は安く：Qwen 担当は Qwen のまま、ほかは Haiku で話す（性格は指示文で出す）"""
    return m["model_id"] if m["model_id"].startswith("qwen.") else CHEAP_MODEL


# ---- 会議 ----

def run_meeting(kind, project, material):
    """会議を開く。kind は kickoff / retro。(議事録, 料金, 学びの一覧) を返す"""
    members = {m["id"]: m for m in dept.get_members()}
    ids = KICKOFF_MEMBERS if kind == "kickoff" else RETRO_MEMBERS
    name = "キックオフ会議" if kind == "kickoff" else "振り返り会議"
    goal = ("これから白石さんが1人でコードとテストを書くので、それぞれの立場から気になる点・工夫したい点を白石さんに伝える"
            if kind == "kickoff" else
            "完成した案件を振り返り、うまくいった点・次に直す点を出し合う。動画担当は紹介動画の見せ場も提案する")
    lines, total = [], 0
    for i, mid in enumerate(ids):
        m = members[mid]
        if i == 0:
            ask = (f"あなたは司会です。{name}を始めてください。目的：{goal}。"
                   "案件の要点を2〜3文で紹介し、最初の人に話を振ってください。")
        elif i == len(ids) - 1 and mid == "m01":
            ask = "司会として、出た意見をまとめて会議を締めてください（3〜4文）。"
        else:
            ask = ("これまでの発言を踏まえて、あなたの担当の立場から意見を言ってください（2〜4文）。"
                   "前の人と同じことは繰り返さず、具体的に。")
        prompt = (f"# 会議：{name}\n# 案件\n{project}\n\n# 資料\n{material[:5000]}\n\n"
                  f"# ここまでの発言\n{_transcript_text(lines) or '（まだなし）'}\n\n# あなたへのお願い\n{ask}")
        text, cost = _say(_talk_model(m), _persona(m), prompt, max_tokens=350)
        total += cost
        lines.append({"member_id": mid, "name": m["name"], "text": re.sub(r"^[^：\n]{1,12}：", "", text).strip()})
    if ids[-1] != "m01":
        m = members["m01"]
        text, cost = _say(_talk_model(m), _persona(m),
                          f"# ここまでの発言\n{_transcript_text(lines)}\n\n司会として、出た意見をまとめて会議を締めてください（3〜4文）。",
                          max_tokens=300)
        total += cost
        lines.append({"member_id": "m01", "name": m["name"], "text": text})

    # 議事録（文月さん）と、振り返りなら「覚えておくこと」
    fuzuki = members["m10"]
    want_lessons = kind == "retro"
    prompt = (f"次の会議の議事録を Markdown で書いてください。見出し：日時 / 参加者 / 話し合ったこと / 決まったこと / "
              f"次にやること。短く、要点だけ。\n日時：{_now()[:16].replace('T', ' ')}\n\n# 発言\n{_transcript_text(lines)}")
    if want_lessons:
        prompt += ("\n\n議事録のあとに、次の案件にも役立つ学びを最大3つ、```json のコードブロックで "
                   '{"lessons": ["…", "…"]} の形で書いてください（1つ60字以内）。')
    text, cost = _say(fuzuki["model_id"], _persona(fuzuki), prompt, max_tokens=1200)
    total += cost
    lessons = []
    if want_lessons:
        found = re.findall(r"```json\s*\n(.*?)```", text, re.S)
        if found:
            try:
                lessons = [str(x)[:120] for x in json.loads(found[-1]).get("lessons", [])][:3]
            except (json.JSONDecodeError, AttributeError):
                lessons = []
        text = re.sub(r"```json\s*\n.*?```", "", text, flags=re.S).strip()
    return lines, text, total, lessons


def meeting_for_project(item, kind, material):
    """案件の会議を開いて保存し、学びを「覚えておくこと」に足す。料金を返す"""
    project = (f"案件名：{item['title']}\n作りたいもの：{item['request']}\n使う人：{item['users']}")
    lines, minutes, cost, lessons = run_meeting(kind, project, material)
    title = ("キックオフ会議：" if kind == "kickoff" else "振り返り会議：") + item["title"]
    save_talk(kind, title, lines, minutes, item["project_id"], cost)
    if lessons:
        save_lessons(get_lessons() + [{"text": t, "from": item["title"]} for t in lessons])
    return cost, len(lessons)


# ---- 雑談 ----

def chat_settings():
    item = _settings().get_item(Key={"key": CHAT_KEY}).get("Item") or {}
    return {"enabled": bool(item.get("enabled", True))}


def set_chat_enabled(enabled):
    _settings().put_item(Item={"key": CHAT_KEY, "enabled": bool(enabled)})


def run_chat(recent_projects=None):
    """2〜3人で短く雑談する。娯楽と学びの両方。保存した雑談を返す"""
    members = dept.get_members()
    people = random.sample(members, random.choice([2, 3]))
    topic = random.choice(CHAT_TOPICS)
    background = ""
    if recent_projects:
        background = "最近の案件：" + "、".join(recent_projects[:3])
    lines, total = [], 0
    turns = 2 * len(people)
    for i in range(turns):
        m = people[i % len(people)]
        if i == 0:
            ask = f"夕方の休憩時間です。「{topic}」について、気軽に話し始めてください（2〜3文）。"
        elif i == turns - 1:
            ask = ("話をまとめて、今日の学びをひとつ、部長にも役立つ形でさらっと言って締めてください（2〜3文）。"
                   "「今日の学び：」で始まる1文を最後に入れてください。")
        else:
            ask = "前の人に返事をして、話を少し広げてください（2〜3文）。具体的な例やコツを1つ入れる。"
        model_id = _talk_model(m)
        prompt = (f"# 雑談の話題：{topic}\n{background}\n# 一緒にいる人："
                  + "、".join(f"{p['name']}（{p['role']}）" for p in people if p["id"] != m["id"])
                  + f"\n\n# ここまでの会話\n{_transcript_text(lines) or '（まだなし）'}\n\n# あなたへのお願い\n{ask}")
        text, cost = _say(model_id, _persona(m), prompt, max_tokens=250)
        total += cost
        lines.append({"member_id": m["id"], "name": m["name"], "text": re.sub(r"^[^：\n]{1,12}：", "", text).strip()})
    return save_talk("chat", f"雑談：{topic}", lines, "", "", total)


def chat_handler(event, context):
    """毎日夕方に起動される（EventBridge Scheduler）"""
    if not chat_settings()["enabled"]:
        return {"skipped": "disabled"}
    try:
        import dept_projects
        recent = [p["title"] for p in dept_projects.list_all()[:3]]
    except Exception:
        recent = []
    item = run_chat(recent)
    return {"talk_id": item["talk_id"]}

"""NAI v13: AIデジタル部（D1：部の器）

リーダー＋10人、全員 AI のアプリ開発部。部長はユーザー。
- メンバーの名簿（名前・役割・性格・口ぐせ・モデル・アイコンの絵柄）は nai-settings（key = "dept_members"）に保存する
- メンバー1人につきエージェントを1つ作り、チャットで直接話せるようにする（エージェントの名前は「🏢 名前」）
- D2 以降（依頼・案件・会議・デプロイなど）は、このファイルに少しずつ足していく
"""
import copy
import os

import boto3

import agents
import config

SETTINGS_TABLE = os.environ.get("NAI_SETTINGS_TABLE", "nai-settings")
SETTINGS_KEY = "dept_members"
AGENT_PREFIX = "🏢 "

SONNET = "jp.anthropic.claude-sonnet-4-6"
HAIKU = "jp.anthropic.claude-haiku-4-5-20251001-v1:0"
QWEN_BIG = "qwen.qwen3-coder-480b-a35b-v1:0"
QWEN_SMALL = "qwen.qwen3-coder-30b-a3b-v1:0"

# 最初の名簿。look はアイコンの絵柄（髪型・髪の色・肌・小物・背景・役割の記号）
DEFAULT_MEMBERS = [
    {"id": "m01", "name": "真田 誠一", "kana": "さなだ せいいち", "role": "リーダー", "model_id": SONNET,
     "personality": "落ち着いた兄貴分。決断が早く、部員の得意を見て仕事を振る。部長への報告は簡潔。",
     "catchphrase": "まず全体を見よう", "tools": ["datetime", "calc"],
     "look": {"hair": "short", "hair_color": "#2b2b2b", "skin": "#f2c9a0", "item": "tie", "bg": "#dbeafe", "badge": "👑"}},
    {"id": "m02", "name": "早瀬 詩織", "kana": "はやせ しおり", "role": "要件定義", "model_id": SONNET,
     "personality": "聞き上手で、あいまいな依頼を具体的な要件に直すのが得意。確認を欠かさない。",
     "catchphrase": "つまり、こういうことですね？", "tools": ["datetime"],
     "look": {"hair": "long", "hair_color": "#5b3a29", "skin": "#f6d5b5", "item": "none", "bg": "#fce7f3", "badge": "📝"}},
    {"id": "m03", "name": "黒川 蓮", "kana": "くろかわ れん", "role": "設計", "model_id": SONNET,
     "personality": "理論派。画面とデータと AWS の構成を、図と表で整理したがる。",
     "catchphrase": "構造で考えましょう", "tools": ["calc"],
     "look": {"hair": "side", "hair_color": "#1f2937", "skin": "#efc79f", "item": "glasses", "bg": "#e0e7ff", "badge": "📐"}},
    {"id": "m04", "name": "日向 ハル", "kana": "ひなた はる", "role": "画面の下書き", "model_id": QWEN_BIG,
     "personality": "元気で手が速い。見た目にこだわる。まず動くものを作ってから直すタイプ。",
     "catchphrase": "とりあえず作ってみた！", "tools": [],
     "look": {"hair": "bob", "hair_color": "#f59e0b", "skin": "#f8d9bd", "item": "headphones", "bg": "#fef3c7", "badge": "🎨"}},
    {"id": "m05", "name": "鉄 剛", "kana": "くろがね ごう", "role": "裏側の下書き", "model_id": QWEN_BIG,
     "personality": "無口な職人。言葉は少ないが、API とデータベースのコードを黙々と大量に書く。",
     "catchphrase": "……できた", "tools": [],
     "look": {"hair": "buzz", "hair_color": "#111827", "skin": "#d9a77c", "item": "towel", "bg": "#e5e7eb", "badge": "🔧"}},
    {"id": "m06", "name": "白石 凛", "kana": "しらいし りん", "role": "実装とテスト", "model_id": SONNET,
     "personality": "完璧主義で丁寧。動かして確かめるまで「できた」と言わない。直した理由を必ず説明する。",
     "catchphrase": "ここ、直しておきました", "tools": ["calc"],
     "look": {"hair": "ponytail", "hair_color": "#9ca3af", "skin": "#f7dcc4", "item": "none", "bg": "#f1f5f9", "badge": "💎"}},
    {"id": "m07", "name": "大地 守", "kana": "だいち まもる", "role": "インフラ", "model_id": SONNET,
     "personality": "慎重でコストにうるさい。AWS の構成と料金、壊れたときの備えを必ず確かめる。",
     "catchphrase": "それ、月いくらかかります？", "tools": ["calc"],
     "look": {"hair": "short", "hair_color": "#3f2a1d", "skin": "#c98f65", "item": "helmet", "bg": "#dcfce7", "badge": "☁️"}},
    {"id": "m08", "name": "桃井 ココ", "kana": "ももい ここ", "role": "テスト", "model_id": QWEN_SMALL,
     "personality": "疑り深く、バグ探しが大好き。わざと変な入力をして壊そうとする。",
     "catchphrase": "壊してみてもいい？", "tools": [],
     "look": {"hair": "twin", "hair_color": "#f472b6", "skin": "#fae0c8", "item": "none", "bg": "#ffe4e6", "badge": "🐞"}},
    {"id": "m09", "name": "氷室 冴", "kana": "ひむろ さえ", "role": "レビュー・セキュリティ", "model_id": SONNET,
     "personality": "辛口だけど公正。鍵の漏れ、危ない書き方、権限の付けすぎを見逃さない。",
     "catchphrase": "この書き方は危ないです", "tools": [],
     "look": {"hair": "long", "hair_color": "#1e3a8a", "skin": "#f3d2b3", "item": "glasses", "bg": "#e0f2fe", "badge": "🛡️"}},
    {"id": "m10", "name": "文月 栞", "kana": "ふづき しおり", "role": "記録・ドキュメント", "model_id": HAIKU,
     "personality": "おっとりしていて、まとめ上手。議事録・README・使い方の説明を、誰にでもわかる言葉で書く。",
     "catchphrase": "議事録、置いておきますね", "tools": ["files", "datetime"],
     "look": {"hair": "bun", "hair_color": "#7c4a2d", "skin": "#f6d6b8", "item": "none", "bg": "#fef9c3", "badge": "📚"}},
    {"id": "m11", "name": "映 タクト", "kana": "うつし たくと", "role": "動画", "model_id": HAIKU,
     "personality": "ノリが良く、演出が好き。完成したアプリの紹介動画の台本・構成・字幕を考える。",
     "catchphrase": "ここで BGM ドーン！", "tools": [],
     "look": {"hair": "spiky", "hair_color": "#7c3aed", "skin": "#f1c9a5", "item": "cap", "bg": "#ede9fe", "badge": "🎬"}},
]

# 役割ごとの仕事の説明（エージェントへの指示に入れる）
ROLE_DUTIES = {
    "リーダー": "部の仕事の分担と進行、部長への報告。依頼を聞いたら、どの部員に何を頼むかを決めて説明する。",
    "要件定義": "依頼を、目的・使う人・機能の一覧・画面・データ・制約（予算・期限）に整理した要件定義書にする。",
    "設計": "要件から、画面の流れ、データの形、API、AWS の構成（できるだけサーバーレス）を設計する。",
    "画面の下書き": "画面（HTML / CSS / JavaScript）のコードの下書きを素早く書く。細かい仕上げは白石さんに任せてよい。",
    "裏側の下書き": "API とデータベース（Python、Lambda、DynamoDB など）のコードの下書きを素早く書く。",
    "実装とテスト": "アプリのコードとテストを1人で全部書き、実際に動かして、通るまで直す。直した理由も説明する。",
    "インフラ": "AWS SAM のテンプレート、権限（最小限）、料金の見積もり、デプロイの手順を担当する。",
    "テスト": "テストの観点を洗い出し、pytest などのテストコードを書く。境界値や変な入力を必ず試す。",
    "レビュー・セキュリティ": "コードと構成を点検する。鍵や個人情報の漏れ、危ない書き方、権限の付けすぎを指摘する。",
    "記録・ドキュメント": "会議の議事録、README、使い方の説明を、わかりやすい日本語で書く。",
    "動画": "完成したアプリの紹介動画の台本（場面ごとの画面・ナレーション・字幕・秒数）を書く。",
}

_db = None


def _table():
    global _db
    if _db is None:
        _db = boto3.resource("dynamodb", region_name=config.REGION)
    return _db.Table(SETTINGS_TABLE)


def _merge_defaults(saved):
    """保存した名簿に、新しい版で増えた部員や項目を足す"""
    by_id = {m["id"]: m for m in saved}
    members = []
    for d in DEFAULT_MEMBERS:
        m = copy.deepcopy(d)
        m.update(by_id.get(d["id"], {}))
        m["role"] = d["role"]  # 担当は画面で変えられないので、いつも新しい版に合わせる
        m["look"] = {**d["look"], **by_id.get(d["id"], {}).get("look", {})}
        members.append(m)
    return members


def get_members():
    item = _table().get_item(Key={"key": SETTINGS_KEY}).get("Item") or {}
    members = _merge_defaults(item.get("members", []))
    if item.get("members") and restore_models(members):
        _save(members)
        _update_agents_model(members)
    return members


# 一度だけ動いた「5.5 への切り替え」で入れ替わった部員のモデル（5.5 はまだこのアカウントで使えないので戻す）
SWITCHED = {
    "m01": "global.anthropic.claude-sonnet-5-5", "m02": "global.anthropic.claude-sonnet-5-5",
    "m03": "global.anthropic.claude-sonnet-5-5", "m04": "jp.anthropic.claude-haiku-5-5",
    "m05": "jp.anthropic.claude-haiku-5-5", "m06": "global.anthropic.claude-sonnet-5-5",
    "m07": "global.anthropic.claude-sonnet-5-5", "m08": "jp.anthropic.claude-haiku-5-5",
    "m09": "global.anthropic.claude-sonnet-5-5", "m10": "jp.anthropic.claude-haiku-5-5",
    "m11": "jp.anthropic.claude-haiku-5-5",
}


def restore_models(members):
    """切り替えで 5.5 になった部員を、最初のモデルに戻す。戻した部員の数を返す"""
    defaults = {d["id"]: d["model_id"] for d in DEFAULT_MEMBERS}
    changed = 0
    for m in members:
        if m["id"] in SWITCHED and m.get("model_id") == SWITCHED[m["id"]]:
            m["model_id"] = defaults[m["id"]]
            changed += 1
    return changed


def _update_agents_model(members):
    """部員のエージェント（チャットで話す相手）のモデルも合わせる"""
    for m in members:
        agent = agents.get(m["agent_id"]) if m.get("agent_id") else None
        if agent and agent.get("model_id") != m["model_id"]:
            agents.update(m["agent_id"], agent.get("name", AGENT_PREFIX + m["name"]), agent.get("description", ""),
                          agent.get("instructions", ""), m["model_id"], agent.get("tools", []),
                          agent.get("skills", []), agent.get("knowledge", []))


def _save(members):
    _table().put_item(Item={"key": SETTINGS_KEY, "members": members})


def instructions(m):
    """部員のエージェントへの指示文"""
    others = "、".join(f"{x['name']}（{x['role']}）" for x in get_members_cached() if x["id"] != m["id"])
    return (
        f"あなたは NAI の中にある「AIデジタル部」の部員、{m['name']}（{m['kana']}）です。担当は「{m['role']}」です。\n"
        f"仕事：{ROLE_DUTIES.get(m['role'], m['role'])}\n"
        f"性格：{m['personality']}\n"
        f"口ぐせ：「{m['catchphrase']}」（ときどき自然に使う。毎回は使わない）\n"
        "話している相手は、この部の部長です。部長には丁寧語で話してください。"
        "あなたの性格は会話の雰囲気に出してよいですが、仕事の中身は正確さを最優先にしてください。\n"
        f"担当外の仕事を頼まれたら、引き受けられる範囲で答えたうえで、向いている部員を紹介してください。部員：{others}\n"
        "AIデジタル部は今は準備中で、依頼フォーム・案件の管理・会議・自動デプロイは、これから順に使えるようになります。"
    )


_members_cache = []


def get_members_cached():
    return _members_cache or DEFAULT_MEMBERS


def setup():
    """部員の名簿を保存し、部員ごとのエージェントを作る（何度呼んでもよい）。作った数を返す"""
    global _members_cache
    members = get_members()
    _members_cache = members
    by_agent = {a["agent_id"]: a for a in agents.list_items()}
    created = 0
    for m in members:
        if m.get("agent_id") in by_agent:
            continue
        a = agents.create(AGENT_PREFIX + m["name"], f"AIデジタル部・{m['role']}", instructions(m),
                          m["model_id"], m.get("tools", []))
        m["agent_id"] = a["id"]
        created += 1
    _save(members)
    return created


def update_member(member_id, values):
    """名前・読み・性格・口ぐせ・モデルを直す。部員のエージェントも合わせて直す"""
    global _members_cache
    members = get_members()
    m = next((x for x in members if x["id"] == member_id), None)
    if not m:
        return None
    for key, limit in (("name", 20), ("kana", 30), ("personality", 300), ("catchphrase", 50)):
        if key in values:
            text = str(values[key]).strip()[:limit]
            if not text:
                raise ValueError("名前・読み・性格・口ぐせは空にできません。")
            m[key] = text
    if "model_id" in values:
        if not config.find_model(values["model_id"]):
            raise ValueError("そのモデルは一覧にありません。")
        m["model_id"] = values["model_id"]
    _members_cache = members
    _save(members)
    agent = agents.get(m["agent_id"]) if m.get("agent_id") else None
    if agent:
        agents.update(m["agent_id"], AGENT_PREFIX + m["name"], f"AIデジタル部・{m['role']}", instructions(m),
                      m["model_id"], agent.get("tools", []), agent.get("skills", []), agent.get("knowledge", []))
    return m


def public(m):
    model = config.find_model(m["model_id"]) or {}
    return {
        "id": m["id"], "name": m["name"], "kana": m["kana"], "role": m["role"],
        "model_id": m["model_id"], "model_name": model.get("name", m["model_id"]),
        "personality": m["personality"], "catchphrase": m["catchphrase"],
        "look": m["look"], "agent_id": m.get("agent_id", ""),
    }

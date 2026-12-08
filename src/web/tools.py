"""NAI v7: エージェントの道具箱

AI（Claude）は「この道具を、この入力で使いたい」と伝えてくる。
NAI はここにある関数でそれを実行し、結果を AI に返す。

道具箱（画面で選ぶ単位）と、AI に見せる道具（関数）の関係:
  files    : ファイル読み込み → list_files, read_file
  calc     : 計算             → calculator
  datetime : 日時の取得       → get_datetime
  weather / news / train : バトラーの情報（v9）
  household: 家計簿           → add_household_entry, get_household_summary, list_household_entries（v10）
  gourmet  : グルメ           → search_restaurants（v11）
  shopping : 買い物           → search_products（v11）
  travel   : 出張・お出かけ   → search_hotels, make_route_link, add_trip, list_trips, delete_trip（v11）
  schedule : 予定（Google カレンダー）→ list_events, add_event, delete_event（v14）
  todo     : TODO             → add_todo, list_todos, complete_todo, delete_todo（v14）
"""
import ast
import math
import operator
from datetime import datetime, timedelta, timezone

import butler
import files
import household
import knowledge
import outing
import gcal
import todo

JST = timezone(timedelta(hours=9))
MAX_READ_CHARS = 20000  # 1回に読むファイルの最大文字数

# 画面に出す道具箱の一覧
TOOLBOX = [
    {
        "key": "files",
        "label": "ファイル読み込み",
        "description": "保存してあるファイルの一覧を見て、中身（テキスト・CSV・Markdown・HTML・PDF）を読む",
        "tools": ["list_files", "read_file"],
    },
    {
        "key": "calc",
        "label": "計算",
        "description": "四則演算、累乗、平方根などを正確に計算する",
        "tools": ["calculator"],
    },
    {
        "key": "datetime",
        "label": "日時の取得",
        "description": "今の日付・時刻・曜日（日本時間）を調べる",
        "tools": ["get_datetime"],
    },
    {
        "key": "weather",
        "label": "天気",
        "description": "気象庁の天気予報（今日〜あさっての天気、降水確率、気温）を調べる",
        "tools": ["get_weather"],
    },
    {
        "key": "news",
        "label": "ニュース",
        "description": "キーワードで最近のニュースの見出しとリンクを探す（Google ニュース）",
        "tools": ["search_news"],
    },
    {
        "key": "train",
        "label": "電車の運行情報",
        "description": "電車の遅れ・運休の情報を調べる（公共交通オープンデータセンター。キーの登録が必要）",
        "tools": ["get_train_status"],
    },
    {
        "key": "household",
        "label": "家計簿",
        "description": "家計簿に収入・支出を記録し、月の合計や予算との比較、記録の一覧を調べる",
        "tools": ["add_household_entry", "get_household_summary", "list_household_entries"],
    },
    {
        "key": "gourmet",
        "label": "グルメ",
        "description": "ホットペッパーで、場所・料理・条件からお店を探す（キーの登録が必要）",
        "tools": ["search_restaurants"],
    },
    {
        "key": "shopping",
        "label": "買い物",
        "description": "楽天市場で商品を探して、値段・レビュー・送料を比べる（キーの登録が必要。購入はしない）",
        "tools": ["search_products"],
    },
    {
        "key": "travel",
        "label": "出張・お出かけ",
        "description": "出張の予定の登録、楽天トラベルでホテル探し、Google マップの経路のリンク作り",
        "tools": ["search_hotels", "make_route_link", "add_trip", "list_trips", "delete_trip"],
    },
    {
        "key": "schedule",
        "label": "予定",
        "description": "Google カレンダーの予定を見る・登録する・消す",
        "tools": ["list_events", "add_event", "delete_event"],
    },
    {
        "key": "todo",
        "label": "TODO",
        "description": "やること（TODO）を登録する・一覧を見る・終わったことにする・消す",
        "tools": ["add_todo", "list_todos", "complete_todo", "delete_todo"],
    },
]
TOOLBOX_KEYS = [t["key"] for t in TOOLBOX]

# 道具を持つエージェントに、AI への指示として付け足す説明
PROMPT_HINTS = {
    "files": "ユーザーが NAI に保存（アップロード）したファイルは、list_files で一覧を調べ、read_file で中身を読めます。"
             "「ファイル」「資料」「保存している〇〇」「PDF」などの話が出たら、まず list_files で一覧を確認してください。"
             "あなたが読めるのは NAI に保存されたファイルだけです（ユーザーのパソコンの中は読めません）。",
    "calc": "金額・割合・合計など、正確さが必要な計算は、暗算せずに必ず calculator を使ってください。",
    "datetime": "「今日」「明日」「今週」「何曜日」など、日付や時刻が関わるときは、必ず get_datetime で確かめてください。",
    "weather": "天気・気温・傘の要否を聞かれたら、get_weather で気象庁の予報を確かめてください。"
               "地域の指定がなければ、主人の住む地域（バトラー設定）の予報になります。",
    "news": "最近の出来事やニュースを聞かれたら、search_news で確かめ、見出しとリンクを添えて答えてください。"
            "あなたの知識は古い可能性があるので、最新の情報は必ず道具で調べてください。",
    "train": "電車の遅れや運休を聞かれたら、get_train_status で確かめてください。",
    "household": "「〇〇で△△円使った」「給料が入った」などと言われたら、add_household_entry で家計簿に記録し、"
                 "記録した日付・分類・金額を一言で伝えてください。日付の指定がなければ今日になります。"
                 "金額がわからないときは記録せずに聞き返してください。"
                 "支出や予算について聞かれたら、get_household_summary や list_household_entries で確かめてから答えてください。",
    "gourmet": "お店を聞かれたら search_restaurants で探し、候補を3〜5件、店名・ジャンル・予算・アクセスとリンクを添えて紹介してください。"
               "予約はできないので、リンク先で予約するよう案内してください。"
               "ホットペッパーの情報を使ったら、最後に「Powered by ホットペッパーグルメ Webサービス」と書いてください。",
    "shopping": "商品を聞かれたら search_products で探し（必要なら並び順を変えて何回か）、値段・レビュー・送料・ポイントを表で比べて、"
                "おすすめを理由つきで答えてください。購入はできないので、リンク先で買うよう案内してください。"
                "楽天の情報を使ったら、最後に「Supported by Rakuten Developers」と書いてください。",
    "schedule": "予定を言われたら、日時を get_datetime で確かめてから add_event で Google カレンダーに登録し、"
                "登録した日時と名前を一言で伝えてください。予定を聞かれたら list_events で確かめてから答えてください。"
                "消すときは、list_events で ID を確かめ、消してよいか部長に確認してから delete_event を使ってください。",
    "todo": "「〇〇しなきゃ」「〇〇までに△△」と言われたら add_todo で登録してください（期限は get_datetime で確かめる）。"
            "「〇〇終わった」と言われたら list_todos で ID を確かめて complete_todo を使ってください。",
    "travel": "出張の予定を言われたら add_trip で登録してください（日付は get_datetime で確かめる）。"
              "ホテルは search_hotels、経路は make_route_link でリンクを作り、行き先の天気は get_weather で調べてください。"
              "予約はできないので、リンク先で予約するよう案内してください。"
              "楽天トラベルの情報を使ったら、最後に「Supported by Rakuten Developers」と書いてください。",
}

# 画面に「〇〇を使っています」と出すときの名前
LABELS = {
    "load_skill": "スキルの読み込み",
    "search_knowledge": "ナレッジ検索",
    "list_files": "ファイル一覧",
    "read_file": "ファイル読み込み",
    "calculator": "計算",
    "get_datetime": "日時の取得",
    "get_weather": "天気",
    "search_news": "ニュース",
    "get_train_status": "電車の運行情報",
    "add_household_entry": "家計簿に記録",
    "get_household_summary": "家計簿の集計",
    "list_household_entries": "家計簿の一覧",
    "search_restaurants": "お店探し",
    "search_products": "商品探し",
    "search_hotels": "ホテル探し",
    "make_route_link": "経路のリンク",
    "add_trip": "出張の登録",
    "list_trips": "出張の予定",
    "delete_trip": "出張の取り消し",
    "list_events": "予定を見る",
    "add_event": "予定の登録",
    "delete_event": "予定の削除",
    "add_todo": "TODO の登録",
    "list_todos": "TODO を見る",
    "complete_todo": "TODO を完了",
    "delete_todo": "TODO の削除",
}

# AI に見せる道具の説明（Bedrock の toolSpec の形）
SPECS = {
    "list_files": {
        "name": "list_files",
        "description": "ユーザーが NAI に保存しているファイルの一覧（ID、名前、大きさ、保存日時）を返す。"
                       "ファイルの中身を読む前に、どのファイルがあるか調べるときに使う。",
        "inputSchema": {"json": {"type": "object", "properties": {}}},
    },
    "read_file": {
        "name": "read_file",
        "description": "保存しているファイルの中身をテキストとして読む。テキスト、Markdown、CSV、HTML、PDF に対応。"
                       "file_id は list_files で調べた ID を使う。",
        "inputSchema": {"json": {
            "type": "object",
            "properties": {"file_id": {"type": "string", "description": "読むファイルの ID"}},
            "required": ["file_id"],
        }},
    },
    "calculator": {
        "name": "calculator",
        "description": "数式を正確に計算する。使える記号: + - * / // % ** と括弧。"
                       "使える関数: sqrt, abs, round, min, max, floor, ceil, log, log10, exp, sin, cos, tan。定数: pi, e。"
                       "金額や割合など、正確さが必要な計算では必ず使う。",
        "inputSchema": {"json": {
            "type": "object",
            "properties": {"expression": {"type": "string", "description": "計算する式。例: (1200 * 1.1) + 350"}},
            "required": ["expression"],
        }},
    },
    "get_weather": {
        "name": "get_weather",
        "description": "気象庁の天気予報を調べる。今日〜あさっての天気、6時間ごとの降水確率、気温を返す。",
        "inputSchema": {"json": {
            "type": "object",
            "properties": {"area": {"type": "string", "description": "都道府県名（例：大阪府）。省略すると主人の住む地域"}},
        }},
    },
    "search_news": {
        "name": "search_news",
        "description": "キーワードで、ここ2日ほどのニュースの見出し・出どころ・リンクを探す。",
        "inputSchema": {"json": {
            "type": "object",
            "properties": {"keywords": {
                "type": "array", "items": {"type": "string"},
                "description": "探すキーワード（最大5個）。省略するとバトラー設定のキーワード",
            }},
        }},
    },
    "get_train_status": {
        "name": "get_train_status",
        "description": "電車の運行情報（遅れ・運休など）を調べる。",
        "inputSchema": {"json": {
            "type": "object",
            "properties": {"lines": {
                "type": "array", "items": {"type": "string"},
                "description": "路線名（例：山手線、銀座線）。省略するとバトラー設定の路線",
            }},
        }},
    },
    "add_household_entry": {
        "name": "add_household_entry",
        "description": "家計簿に収入または支出を1件記録する。記録した内容を返す。",
        "inputSchema": {"json": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["expense", "income"], "description": "expense=支出、income=収入"},
                "amount": {"type": "integer", "description": "金額（円）"},
                "category": {"type": "string", "description": "分類。get_household_summary で分類の一覧がわかる。"
                                                            "支出の例：食費、日用品、交通費。合わなければ「その他」"},
                "memo": {"type": "string", "description": "メモ（店名や品目など）"},
                "date": {"type": "string", "description": "日付 YYYY-MM-DD。省略すると今日"},
            },
            "required": ["kind", "amount", "category"],
        }},
    },
    "get_household_summary": {
        "name": "get_household_summary",
        "description": "家計簿の月の集計を返す。支出・収入・差し引きの合計、分類ごとの支出と予算、使える分類の一覧。",
        "inputSchema": {"json": {
            "type": "object",
            "properties": {"month": {"type": "string", "description": "月 YYYY-MM。省略すると今月"}},
        }},
    },
    "list_household_entries": {
        "name": "list_household_entries",
        "description": "家計簿の月の記録を日付順に返す。分類で絞り込める。",
        "inputSchema": {"json": {
            "type": "object",
            "properties": {
                "month": {"type": "string", "description": "月 YYYY-MM。省略すると今月"},
                "category": {"type": "string", "description": "この分類だけにする（省略するとすべて）"},
            },
        }},
    },
    "search_restaurants": {
        "name": "search_restaurants",
        "description": "ホットペッパーグルメで飲食店を探す。店名・ジャンル・予算・アクセス・営業時間・個室の有無・リンクを返す。",
        "inputSchema": {"json": {
            "type": "object",
            "properties": {
                "keyword": {"type": "string", "description": "場所と料理などをスペース区切りで（例：新宿 焼き鳥、梅田 イタリアン 女子会）"},
                "count": {"type": "integer", "description": "件数（1〜20、既定 10）"},
                "private_room": {"type": "boolean", "description": "個室ありに絞る"},
                "lunch": {"type": "boolean", "description": "ランチありに絞る"},
            },
            "required": ["keyword"],
        }},
    },
    "search_products": {
        "name": "search_products",
        "description": "楽天市場で商品を探す。商品名・価格・ショップ・レビュー平均と件数・ポイント倍率・送料無料か・リンクを返す。",
        "inputSchema": {"json": {
            "type": "object",
            "properties": {
                "keyword": {"type": "string", "description": "商品のキーワード（例：電気ケトル 1L）"},
                "sort": {"type": "string", "enum": list(outing.ITEM_SORTS),
                         "description": "並び順: standard=おすすめ, price_asc=安い順, price_desc=高い順, "
                                        "review_count=レビュー件数順, review_average=レビュー評価順"},
                "min_price": {"type": "integer", "description": "最低価格（円）"},
                "max_price": {"type": "integer", "description": "最高価格（円）"},
                "hits": {"type": "integer", "description": "件数（1〜30、既定 10）"},
            },
            "required": ["keyword"],
        }},
    },
    "search_hotels": {
        "name": "search_hotels",
        "description": "楽天トラベルでホテル・旅館を探す。施設名・最安料金の目安・レビュー・最寄駅・アクセス・リンクを返す。",
        "inputSchema": {"json": {
            "type": "object",
            "properties": {
                "keyword": {"type": "string", "description": "場所や駅名、施設名（例：大阪 梅田、名古屋駅）"},
                "sort": {"type": "string", "enum": ["standard", "price_asc"], "description": "standard=おすすめ, price_asc=安い順"},
                "hits": {"type": "integer", "description": "件数（1〜30、既定 10）"},
            },
            "required": ["keyword"],
        }},
    },
    "make_route_link": {
        "name": "make_route_link",
        "description": "電車での経路を調べる Google マップのリンクを作る（時刻表の検索はしない）。",
        "inputSchema": {"json": {
            "type": "object",
            "properties": {
                "origin": {"type": "string", "description": "出発地（例：渋谷駅）"},
                "destination": {"type": "string", "description": "目的地（例：新大阪駅）"},
                "arrive_by": {"type": "string", "description": "着きたい時刻（例：10:00）。省略可"},
            },
            "required": ["origin", "destination"],
        }},
    },
    "add_trip": {
        "name": "add_trip",
        "description": "出張の予定を登録する。登録すると、出発の前日と当日の毎朝のお知らせで、行き先の天気を伝える。",
        "inputSchema": {"json": {
            "type": "object",
            "properties": {
                "start": {"type": "string", "description": "出発日 YYYY-MM-DD"},
                "end": {"type": "string", "description": "帰着日 YYYY-MM-DD（日帰りなら出発日と同じ）"},
                "area_name": {"type": "string", "description": "行き先の都道府県（例：大阪府）"},
                "place": {"type": "string", "description": "行き先の詳しい場所（例：梅田、新大阪）"},
                "note": {"type": "string", "description": "メモ（用件、訪問先など）"},
            },
            "required": ["start", "area_name"],
        }},
    },
    "list_trips": {
        "name": "list_trips",
        "description": "これからの出張の予定（帰着日が今日以降）を返す。",
        "inputSchema": {"json": {"type": "object", "properties": {}}},
    },
    "delete_trip": {
        "name": "delete_trip",
        "description": "出張の予定を取り消す。trip_id は list_trips で調べる。",
        "inputSchema": {"json": {
            "type": "object",
            "properties": {"trip_id": {"type": "string", "description": "取り消す予定の ID"}},
            "required": ["trip_id"],
        }},
    },
    "list_events": {
        "name": "list_events",
        "description": "Google カレンダーの予定を、期間を指定して返す（ID・名前・始まり・終わり・終日か・場所）。",
        "inputSchema": {"json": {
            "type": "object",
            "properties": {
                "start_date": {"type": "string", "description": "最初の日 YYYY-MM-DD（省略すると今日）"},
                "end_date": {"type": "string", "description": "最後の日 YYYY-MM-DD（省略すると最初の日から7日後）"},
            },
        }},
    },
    "add_event": {
        "name": "add_event",
        "description": "Google カレンダーに予定を登録する。",
        "inputSchema": {"json": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "予定の名前（例：歯医者）"},
                "start": {"type": "string", "description": "始まり「YYYY-MM-DD HH:MM」。終日の予定なら「YYYY-MM-DD」"},
                "end": {"type": "string", "description": "終わり（省略すると1時間。終日なら最後の日 YYYY-MM-DD）"},
                "location": {"type": "string", "description": "場所"},
                "memo": {"type": "string", "description": "メモ"},
            },
            "required": ["title", "start"],
        }},
    },
    "delete_event": {
        "name": "delete_event",
        "description": "Google カレンダーの予定を消す。event_id は list_events で調べる。",
        "inputSchema": {"json": {
            "type": "object",
            "properties": {"event_id": {"type": "string", "description": "消す予定の ID"}},
            "required": ["event_id"],
        }},
    },
    "add_todo": {
        "name": "add_todo",
        "description": "TODO（やること）を登録する。",
        "inputSchema": {"json": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "やること（例：見積もりを出す）"},
                "due": {"type": "string", "description": "期限 YYYY-MM-DD（なければ省略）"},
            },
            "required": ["title"],
        }},
    },
    "list_todos": {
        "name": "list_todos",
        "description": "TODO の一覧を返す（終わっていないものが先、期限が近い順）。",
        "inputSchema": {"json": {
            "type": "object",
            "properties": {"include_done": {"type": "boolean", "description": "終わったものも含める（既定 false）"}},
        }},
    },
    "complete_todo": {
        "name": "complete_todo",
        "description": "TODO を終わったことにする。todo_id は list_todos で調べる。",
        "inputSchema": {"json": {
            "type": "object",
            "properties": {"todo_id": {"type": "string", "description": "終わった TODO の ID"}},
            "required": ["todo_id"],
        }},
    },
    "delete_todo": {
        "name": "delete_todo",
        "description": "TODO を消す。todo_id は list_todos で調べる。",
        "inputSchema": {"json": {
            "type": "object",
            "properties": {"todo_id": {"type": "string", "description": "消す TODO の ID"}},
            "required": ["todo_id"],
        }},
    },
    "get_datetime": {
        "name": "get_datetime",
        "description": "今の日付・時刻・曜日（日本時間）を返す。「今日」「明日」「何曜日」などを答えるときに使う。",
        "inputSchema": {"json": {"type": "object", "properties": {}}},
    },
}


def tool_names(toolbox_keys, context=None):
    """エージェントの道具箱・スキル・ナレッジから、AI に見せる道具の名前の一覧を作る"""
    names = []
    for box in TOOLBOX:
        if box["key"] in toolbox_keys:
            names.extend(box["tools"])
    if context and context.get("skills"):
        names.append("load_skill")
    if context and context.get("knowledge"):
        names.append("search_knowledge")
    return names


def _dynamic_spec(name, context):
    """スキルとナレッジの道具は、エージェントごとに中身が変わるので、その場で作る"""
    if name == "load_skill":
        return {
            "name": "load_skill",
            "description": "スキル（作業の手順やひな形）の本文を読む。システムの指示にある「使えるスキル」の中から、"
                           "今の依頼に合うものがあれば、作業を始める前に必ず読んで、その手順に従う。",
            "inputSchema": {"json": {
                "type": "object",
                "properties": {"skill_name": {
                    "type": "string", "enum": sorted(context["skills"].keys()), "description": "読むスキルの名前",
                }},
                "required": ["skill_name"],
            }},
        }
    if name == "search_knowledge":
        return {
            "name": "search_knowledge",
            "description": "エージェントのナレッジ（登録された資料）から、質問に関係する部分を探す。"
                           "資料に書かれていそうな質問には、答える前に必ずこれで調べる。"
                           "見つからなければ、言葉を変えて何回か探してよい。",
            "inputSchema": {"json": {
                "type": "object",
                "properties": {"query": {"type": "string", "description": "探す言葉や質問（例：経費精算 締め日）"}},
                "required": ["query"],
            }},
        }
    return SPECS[name]


def tool_config(toolbox_keys, context=None):
    """Bedrock に渡す toolConfig。道具がなければ None"""
    names = tool_names(toolbox_keys, context)
    if not names:
        return None
    return {"tools": [{"toolSpec": _dynamic_spec(n, context or {})} for n in names]}


def run(name, args, allowed, context=None):
    """道具を実行する。(結果, 成功したか) を返す"""
    context = context or {}
    if name not in allowed:
        return {"error": f"道具 {name} は、このエージェントでは使えません。"}, False
    try:
        if name == "load_skill":
            skill_name = str(args.get("skill_name", ""))
            body = context.get("skills", {}).get(skill_name)
            if body is None:
                return {"error": f"スキル「{skill_name}」はありません。"}, False
            return {"skill_name": skill_name, "body": body}, True
        if name == "search_knowledge":
            return knowledge.search(str(args.get("query", "")), context.get("knowledge", [])), True
        if name == "list_files":
            return {"files": files.list_all()}, True
        if name == "read_file":
            return read_file(str(args.get("file_id", ""))), True
        if name == "calculator":
            return {"expression": args.get("expression", ""), "result": calculate(str(args.get("expression", "")))}, True
        if name == "get_weather":
            return butler.weather(str(args.get("area", ""))), True
        if name == "search_news":
            kws = args.get("keywords") or None
            return butler.news([str(k) for k in kws][:5] if isinstance(kws, list) else None), True
        if name == "get_train_status":
            lines = args.get("lines") or None
            return butler.trains([str(x) for x in lines][:10] if isinstance(lines, list) else None), True
        if name == "add_household_entry":
            entry = household.add(args.get("date"), args.get("kind", "expense"), args.get("amount"),
                                  args.get("category"), args.get("memo", ""), source="chat")
            return {"recorded": entry}, True
        if name == "get_household_summary":
            settings = household.get_settings()
            result = household.summary(args.get("month"), settings=settings)
            result["expense_category_names"] = [c["name"] for c in settings["expense"]]
            result["income_category_names"] = settings["income"]
            return result, True
        if name == "list_household_entries":
            entries = household.list_month(args.get("month"))
            if args.get("category"):
                entries = [e for e in entries if e["category"] == args["category"]]
            return {"entries": entries[-200:], "count": len(entries)}, True
        if name == "search_restaurants":
            r = outing.restaurants(args.get("keyword"), args.get("count", 10),
                                   bool(args.get("private_room")), bool(args.get("lunch")))
            return r, "error" not in r
        if name == "search_products":
            r = outing.products(args.get("keyword"), args.get("sort", "standard"),
                                args.get("min_price"), args.get("max_price"), args.get("hits", 10))
            return r, "error" not in r
        if name == "search_hotels":
            r = outing.hotels(args.get("keyword"), args.get("sort", "standard"), args.get("hits", 10))
            return r, "error" not in r
        if name == "make_route_link":
            r = outing.route_link(args.get("origin"), args.get("destination"), args.get("arrive_by", ""))
            return r, "error" not in r
        if name == "add_trip":
            return {"registered": outing.add_trip(args.get("start"), args.get("end"), args.get("area_name"),
                                                  args.get("place", ""), args.get("note", ""))}, True
        if name == "list_trips":
            return {"trips": outing.list_trips()}, True
        if name == "delete_trip":
            ok = outing.delete_trip(str(args.get("trip_id", "")))
            return ({"deleted": True}, True) if ok else ({"error": "その予定は見つかりません。"}, False)
        if name == "list_events":
            start = args.get("start_date") or datetime.now(JST).strftime("%Y-%m-%d")
            end = args.get("end_date") or (datetime.strptime(start, "%Y-%m-%d") + timedelta(days=7)).strftime("%Y-%m-%d")
            try:
                return {"events": gcal.list_events(start, end)}, True
            except RuntimeError as e:
                return {"error": str(e)}, False
        if name == "add_event":
            try:
                return {"added": gcal.add_event(args.get("title"), args.get("start"), args.get("end", ""),
                                                args.get("location", ""), args.get("memo", ""))}, True
            except RuntimeError as e:
                return {"error": str(e)}, False
        if name == "delete_event":
            try:
                return {"deleted": gcal.delete_event(args.get("event_id", ""))}, True
            except RuntimeError as e:
                return {"error": str(e)}, False
        if name == "add_todo":
            return {"added": todo.add(args.get("title"), args.get("due", ""))}, True
        if name == "list_todos":
            return {"todos": todo.list_todos(bool(args.get("include_done")))}, True
        if name == "complete_todo":
            t = todo.update(str(args.get("todo_id", "")), {"done": True})
            return ({"completed": t}, True) if t else ({"error": "その TODO は見つかりません。"}, False)
        if name == "delete_todo":
            ok = todo.delete(str(args.get("todo_id", "")))
            return ({"deleted": True}, True) if ok else ({"error": "その TODO は見つかりません。"}, False)
        if name == "get_datetime":
            now = datetime.now(JST)
            return {
                "datetime": now.isoformat(timespec="minutes"),
                "weekday": "月火水木金土日"[now.weekday()] + "曜日",
                "timezone": "Asia/Tokyo",
            }, True
    except Exception as e:  # 道具の失敗は AI に伝えて、AI に判断してもらう
        return {"error": str(e)}, False
    return {"error": f"道具 {name} はありません。"}, False


# ---- ファイル読み込み ----

def read_file(file_id):
    item = files.get(file_id) if file_id else None
    if not item:
        raise ValueError("そのファイルは見つかりません。list_files で ID を確認してください。")
    try:
        text = files.extract_text(item)
    except ValueError as e:
        raise ValueError(f"{e} 会話に直接添付してください。")
    truncated = len(text) > MAX_READ_CHARS
    return {
        "name": item["name"],
        "content": text[:MAX_READ_CHARS],
        "truncated": truncated,
        "note": f"長いので最初の {MAX_READ_CHARS} 文字だけ読みました。" if truncated else "",
    }


# ---- 計算（安全のため、数式以外は受け付けない） ----

_OPERATORS = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod, ast.Pow: operator.pow,
    ast.USub: operator.neg, ast.UAdd: operator.pos,
}
_FUNCTIONS = {
    "sqrt": math.sqrt, "abs": abs, "round": round, "min": min, "max": max, "floor": math.floor,
    "ceil": math.ceil, "log": math.log, "log10": math.log10, "exp": math.exp,
    "sin": math.sin, "cos": math.cos, "tan": math.tan,
}
_CONSTANTS = {"pi": math.pi, "e": math.e}


def calculate(expression):
    if len(expression) > 500:
        raise ValueError("式が長すぎます。")
    tree = ast.parse(expression.replace("×", "*").replace("÷", "/").replace("^", "**"), mode="eval")
    return _eval(tree.body)


def _eval(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return node.value
    if isinstance(node, ast.BinOp) and type(node.op) in _OPERATORS:
        left, right = _eval(node.left), _eval(node.right)
        if isinstance(node.op, ast.Pow) and abs(right) > 100:
            raise ValueError("累乗が大きすぎます。")
        return _OPERATORS[type(node.op)](left, right)
    if isinstance(node, ast.UnaryOp) and type(node.op) in _OPERATORS:
        return _OPERATORS[type(node.op)](_eval(node.operand))
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _FUNCTIONS \
            and not node.keywords:
        return _FUNCTIONS[node.func.id](*[_eval(a) for a in node.args])
    if isinstance(node, ast.Name) and node.id in _CONSTANTS:
        return _CONSTANTS[node.id]
    raise ValueError("計算できない式です（数字・演算子・決められた関数だけ使えます）。")

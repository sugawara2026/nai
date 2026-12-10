"""NAI v13: AIデジタル部（D6：モデルの対決）

- 設計の承認のとき、部長が「対決させるファイル」と「対戦する2つのモデル」を選ぶ
- 実装でそのファイルの番が来たら、2つのモデルが同じ指示で別々に書く
  どちらを左右に出すかはランダムにし、判定までどのモデルが書いたかは見せない
- 部長が「左の勝ち／右の勝ち／引き分け」を選ぶと、勝ったほうのコードを使う
  引き分けなら、白石さんが両方を読んで良いところを合わせて仕上げる
- 結果は nai-settings（key = "dept_battles"）に記録し、モデルごとの勝率と料金を出す
"""
import os
import random
from datetime import datetime, timedelta, timezone

import boto3

import config

JST = timezone(timedelta(hours=9))
SETTINGS_TABLE = os.environ.get("NAI_SETTINGS_TABLE", "nai-settings")
RECORDS_KEY = "dept_battles"
MAX_RECORDS = 300
DEFAULT_MODELS = ["jp.anthropic.claude-haiku-5-5", "global.anthropic.claude-sonnet-5-5"]  # v16：安い Haiku と賢い Sonnet の対決

_db = None


def _table():
    global _db
    if _db is None:
        _db = boto3.resource("dynamodb", region_name=config.REGION)
    return _db.Table(SETTINGS_TABLE)


def check_setup(plan, files, models):
    """承認のときに選ばれた対決の設定を確かめる"""
    paths = {f["path"] for f in plan}
    files = [str(p) for p in (files or []) if str(p) in paths]
    if not files:
        return [], []
    models = [str(m) for m in (models or DEFAULT_MODELS)][:2]
    if len(models) != 2 or models[0] == models[1]:
        raise ValueError("対戦する2つのモデルは、違うものを選んでください。")
    for m in models:
        if not config.find_model(m):
            raise ValueError("対戦するモデルが一覧にありません。")
    return files, models


def contestant(model_id, owner):
    """対戦するモデルを、部員（いなければゲスト）として表す"""
    import dept
    members = dept.get_members()
    # その種類のファイルの担当で、同じモデルを使っている部員がいれば、その人が出る
    prefer = {"front": ["m04", "m06"], "back": ["m05", "m06"], "infra": ["m07", "m06"]}.get(owner, ["m06"])
    for mid in prefer + [m["id"] for m in members]:
        m = next((x for x in members if x["id"] == mid), None)
        if m and m["model_id"] == model_id:
            return m
    model = config.find_model(model_id) or {}
    return {"id": "guest", "name": f"ゲスト（{model.get('name', model_id)}）", "kana": "", "role": "実装（対決）",
            "model_id": model_id, "personality": "腕試しに来た外部の挑戦者。礼儀正しく、勝負に真剣。",
            "catchphrase": "よろしくお願いします"}


# ---- 記録と成績 ----

def records():
    item = _table().get_item(Key={"key": RECORDS_KEY}).get("Item") or {}
    return list(item.get("records", []))


def add_record(rec):
    recs = records() + [rec]
    _table().put_item(Item={"key": RECORDS_KEY, "records": recs[-MAX_RECORDS:]})


def stats():
    """モデルごとの勝ち・負け・引き分け・勝率・1回あたりの料金"""
    table = {}
    for r in records():
        for side in ("left", "right"):
            mid = r[side]["model_id"]
            s = table.setdefault(mid, {"model_id": mid, "wins": 0, "losses": 0, "draws": 0, "cost_micro_usd": 0})
            s["cost_micro_usd"] += int(r[side].get("cost", 0))
            if r["choice"] == "draw":
                s["draws"] += 1
            elif r["choice"] == side:
                s["wins"] += 1
            else:
                s["losses"] += 1
    out = []
    for s in table.values():
        games = s["wins"] + s["losses"] + s["draws"]
        model = config.find_model(s["model_id"]) or {}
        out.append({
            "model_id": s["model_id"], "name": model.get("name", s["model_id"]),
            "games": games, "wins": s["wins"], "losses": s["losses"], "draws": s["draws"],
            "win_rate": round((s["wins"] + 0.5 * s["draws"]) / games * 100) if games else 0,
            "avg_cost_jpy": round(config.micro_usd_to_jpy(s["cost_micro_usd"]) / games, 1) if games else 0,
        })
    return sorted(out, key=lambda x: (-x["win_rate"], -x["games"]))


def recent(limit=30):
    out = []
    for r in reversed(records()[-limit:]):
        name = lambda side: (config.find_model(r[side]["model_id"]) or {}).get("name", r[side]["model_id"])
        winner = "引き分け" if r["choice"] == "draw" else name(r["choice"])
        out.append({"at": r["at"], "project": r.get("project", ""), "path": r["path"],
                    "left": name("left"), "right": name("right"), "winner": winner})
    return out


# ---- 対決の実行（作業係の中で動く） ----

def run(item, path, f, base):
    """2つのモデルに同じファイルを書かせ、判定待ちにする。止まったら True"""
    import dept_projects as dp
    import dept_work as dw
    models = list(item.get("battle_models") or DEFAULT_MODELS)
    random.shuffle(models)  # どちらを左に出すかはランダム
    sides = {}
    prompt = (base + f"# 書くファイル：{path}（{f.get('purpose', '')}）\n"
              "このファイルの完全な中身を1つのコードブロックで書いてください。説明は短く。"
              "これは別のモデルとの書き比べです。部長が読みやすさ・正しさ・安全さで判定します。")
    for side, model_id in zip(("left", "right"), models):
        m = contestant(model_id, f.get("owner", "back"))
        dw._working(item, m if m["id"] != "guest" else dw._member("m06"), f"{path} を書き比べています（対決）")
        before = int((dp.get(item["project_id"]) or {}).get("cs_battle", 0))
        text, stopped = dw.ask(item, m, prompt, max_tokens=8000, part="対決")
        after = int((dp.get(item["project_id"]) or {}).get("cs_battle", 0))
        code = dw.code_block(dw.split_report(text)[0])
        dw.save_artifact(item, f"drafts/battle-{side}/{path}", code, "実装", m["id"])
        sides[side] = {"model_id": model_id, "member": m["name"], "cost": after - before}
        if stopped:
            return True
    dp.update_fields(item["project_id"], {
        "pending_battle": {"path": path, "left": sides["left"], "right": sides["right"], "choice": ""},
        "status": "承認待ち"})
    dp.append_history(item["project_id"], "m01", "真田 誠一",
                      f"{path} の書き比べができました。どちらが書いたかは伏せてあります。左右を読み比べて、判定をお願いします。")
    dw._notify(item["project_id"], "battle", f"{path} の書き比べができました。NAI の画面で判定してください。")
    return True


def judge(project_id, choice):
    """部長の判定を受け付けて、作業係に続きを頼む"""
    import dept_projects as dp
    import dept_work as dw
    item = dp.get(project_id)
    b = (item or {}).get("pending_battle")
    if not b or item["status"] != "承認待ち" or b.get("choice"):
        raise ValueError("判定できる対決はありません。")
    if choice not in ("left", "right", "draw"):
        raise ValueError("判定は left / right / draw のどれかです。")
    b["choice"] = choice
    dp.update_fields(project_id, {"pending_battle": b, "status": "進行中"})
    label = {"left": "左の勝ち", "right": "右の勝ち", "draw": "引き分け"}[choice]
    name = lambda side: (config.find_model(b[side]["model_id"]) or {}).get("name", b[side]["model_id"])
    dp.append_history(project_id, "", "部長", f"{b['path']} の判定：{label}")
    dp.append_history(project_id, "m01", "真田 誠一",
                      f"種明かしです。左は {name('left')}（{b['left']['member']}）、右は {name('right')}（{b['right']['member']}）でした。")
    add_record({"at": datetime.now(JST).isoformat(timespec="seconds"), "project": item["title"], "path": b["path"],
                "left": b["left"], "right": b["right"], "choice": choice})
    dw.kick(project_id)


def finish(item):
    """判定のあと：勝ったほうを採用する（引き分けなら白石さんが合わせて仕上げる）"""
    import dept_projects as dp
    import dept_work as dw
    b = item["pending_battle"]
    path = b["path"]
    pid = item["project_id"]
    stopped = False
    if b["choice"] in ("left", "right"):
        code = dw.read_artifact(pid, f"drafts/battle-{b['choice']}/{path}")
        dw.save_artifact(item, path, code, "実装", "m06")
    else:
        rin = dw._member("m06")
        dw._working(item, rin, f"{path} を、引き分けの2つから仕上げています")
        left = dw.read_artifact(pid, f"drafts/battle-left/{path}")
        right = dw.read_artifact(pid, f"drafts/battle-right/{path}")
        text, stopped = dw.ask(item, rin, (
            f"# 書き比べで引き分けになったファイル：{path}\n# 案A\n```\n{left}\n```\n# 案B\n```\n{right}\n```\n\n"
            "2つの良いところを合わせて、完成版の完全な中身を1つのコードブロックで書いてください。" + dw.REPORT_RULE),
            max_tokens=8000, part="対決")
        body, report = dw.split_report(text)
        dw.save_artifact(item, path, dw.code_block(body), "実装", rin["id"])
        if report:
            dp.append_history(pid, rin["id"], rin["name"], f"{path}：{report}")
    if not stopped:
        queue = list(item.get("impl_queue") or [])
        dp.update_fields(pid, {"pending_battle": None, "impl_queue": [p for p in queue if p != path]})

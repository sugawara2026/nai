"""NAI の基本テスト（AWS や外部サービスにはつながない）

GitHub Actions で、デプロイの前に毎回動く。1つでも失敗したらデプロイしない。
"""
import pytest

import config
import household
import knowledge
import outing
import tools
from markdown_render import to_html


# ---- 計算の道具 ----

def test_calculator_basic():
    assert tools.calculate("(1200 * 1.1) + 350") == pytest.approx(1670)
    assert tools.calculate("sqrt(16) + 2 ** 3") == 12
    assert tools.calculate("1000×3÷4") == 750


@pytest.mark.parametrize("bad", ["__import__('os')", "open('x')", "().__class__", "a + 1"])
def test_calculator_rejects_code(bad):
    with pytest.raises(Exception):
        tools.calculate(bad)


# ---- 料金の計算 ----

def test_cost_is_integer_micro_usd():
    model = config.find_model(config.DEFAULT_MODEL_ID)
    cost = config.cost_micro_usd(model, 1000, 500)
    assert isinstance(cost, int) and cost > 0
    assert config.micro_usd_to_jpy(1_000_000) == config.USD_JPY


def test_every_model_has_display_fields():
    for m in config.MODELS:
        for key in ("id", "name", "input_usd", "output_usd", "intelligence", "speed", "strengths"):
            assert key in m, (m.get("name"), key)


# ---- 画面に出す Markdown は安全か ----

def test_markdown_escapes_script():
    html = to_html("こんにちは<script>alert(1)</script>")
    assert "<script>" not in html


def test_markdown_blocks_javascript_links():
    html = to_html("[押して](javascript:alert(1))")
    assert "javascript:" not in html


# ---- ナレッジ検索 ----

def test_knowledge_finds_relevant_chunk(monkeypatch):
    monkeypatch.setattr(knowledge.files, "extract_text",
                        lambda item: "経費精算の締め日は毎月25日です。交通費は翌月払い。" * 3)
    knowledge._cache.clear()
    result = knowledge.search("経費精算 締め日", [{"file_id": "f1", "name": "社内規程.txt"}])
    assert result["results"] and "締め日" in result["results"][0]["excerpt"]


# ---- 道具の設定 ----

def test_every_tool_has_spec_and_label():
    for box in tools.TOOLBOX:
        for name in box["tools"]:
            assert name in tools.SPECS, name
            assert name in tools.LABELS, name
        assert box["key"] in tools.PROMPT_HINTS, box["key"]


def test_tool_not_allowed_is_refused():
    result, ok = tools.run("calculator", {"expression": "1+1"}, allowed=set())
    assert not ok and "error" in result


# ---- 家計簿 ----

def test_household_dates_and_months():
    assert household.check_date("2026/12/6") == "2026-12-06"
    assert household.check_month("2026-12") == "2026-12"
    with pytest.raises(ValueError):
        household.check_month("2026-13")
    with pytest.raises(ValueError):
        household.check_date("きのう")


def test_household_clean_amount_and_category():
    settings = {"expense": [{"name": "食費", "budget": 0}, {"name": "その他", "budget": 0}], "income": ["給与"]}
    data = household._clean("2026-12-06", "expense", "1,280円", "謎の分類", "", settings)
    assert data["amount"] == 1280 and data["category"] == "その他"
    with pytest.raises(ValueError):
        household._clean("2026-12-06", "expense", 0, "食費", "", settings)


def test_household_summary_with_budget(monkeypatch):
    settings = {"expense": [{"name": "食費", "budget": 1000}], "income": ["給与"]}
    entries = [
        {"kind": "expense", "category": "食費", "amount": 900},
        {"kind": "income", "category": "給与", "amount": 5000},
    ]
    s = household.summary("2026-12", entries=entries, settings=settings)
    assert (s["expense"], s["income"], s["balance"], s["budget"]) == (900, 5000, 4100, 1000)


# ---- お出かけ ----

def test_route_link_is_google_maps():
    r = outing.route_link("渋谷駅", "新大阪駅")
    assert r["google_maps"].startswith("https://www.google.com/maps/dir/?api=1")


def test_outing_without_keys_returns_error(monkeypatch):
    monkeypatch.setattr(outing, "_param", lambda name, as_json=False: {} if as_json else "")
    assert "error" in outing.restaurants("渋谷 焼肉")
    assert "error" in outing.products("電気ケトル")
    assert "error" in outing.hotels("大阪 梅田")


# ---- 画面 ----

def test_healthz_and_index():
    import app as nai_app
    client = nai_app.app.test_client()
    assert client.get("/healthz").data == b"ok"
    page = client.get("/")
    assert page.status_code == 200 and "NAI" in page.get_data(as_text=True)


# ---- AIデジタル部 ----

def test_dept_members_are_complete():
    import dept
    assert len(dept.DEFAULT_MEMBERS) == 11
    assert len({m["id"] for m in dept.DEFAULT_MEMBERS}) == 11
    for m in dept.DEFAULT_MEMBERS:
        assert config.find_model(m["model_id"]), m["model_id"]
        assert m["role"] in dept.ROLE_DUTIES
        assert len(dept.AGENT_PREFIX + m["name"]) <= 30
        for key in m["tools"]:
            assert key in tools.TOOLBOX_KEYS


def test_dept_merge_keeps_edits_and_adds_new_members():
    import dept
    merged = dept._merge_defaults([{"id": "m01", "name": "変更後", "agent_id": "a1"}])
    assert merged[0]["name"] == "変更後" and merged[0]["agent_id"] == "a1"
    assert merged[0]["look"]["badge"] == "👑"
    assert len(merged) == 11


def test_text_only_models_get_files_as_text(monkeypatch):
    import app as nai_app
    item = {"file_id": "f1", "name": "memo.txt", "ext": "txt"}
    monkeypatch.setattr(nai_app.files, "extract_text", lambda f: "中身のテキスト")
    msgs = nai_app.build_messages([], "要約して", [item], [], images=False, documents=False)
    blocks = msgs[-1]["content"]
    assert all("document" not in b and "image" not in b for b in blocks)
    assert "中身のテキスト" in blocks[0]["text"]


# ---- AIデジタル部：依頼と案件 ----

def test_project_form_checks():
    import dept_projects as dp
    ok = dp._check({"title": "備品アプリ", "request": "貸し出しを記録", "users": "自分だけ",
                    "budget_jpy": "1,000円", "deadline": "2026-12-31", "file_ids": []})
    assert ok["budget_jpy"] == 1000 and ok["deadline"] == "2026-12-31"
    for bad in ({"title": ""}, {"budget_jpy": "5"}, {"budget_jpy": "abc"}, {"deadline": "来週"}):
        values = {"title": "a", "request": "b", "users": "c", "budget_jpy": 500, **bad}
        with pytest.raises(ValueError):
            dp._check(values)


def test_project_budget_alert_and_stop():
    import dept_projects as dp
    item = {"budget_jpy": 100, "cost_micro_usd": 0, "status": "進行中", "history": []}
    one_yen = 1_000_000 // config.USD_JPY + 1  # 約1円分（micro USD）
    assert dp.add_cost(item, one_yen * 50) == ""
    assert "8割" in dp.add_cost(item, one_yen * 35)
    assert item["status"] == "進行中"
    assert "止めました" in dp.add_cost(item, one_yen * 20)
    assert item["status"] == "一時停止"


def test_project_stages_have_owners():
    import dept
    import dept_projects as dp
    ids = {m["id"] for m in dept.DEFAULT_MEMBERS}
    for stage in dp.STAGES:
        assert dp.STAGE_OWNERS[stage] in ids
    assert set(dp.APPROVAL_STAGES) <= set(dp.STAGES)


# ---- AIデジタル部：部員の作業 ----

def test_work_parsers():
    import dept_work as dw
    text = "説明\n```python\nprint(1)\n```\n" + dw.REPORT_MARK + "\nできた！"
    body, report = dw.split_report(text)
    assert report == "できた！" and dw.code_block(body) == "print(1)\n"
    assert dw.json_block('結果\n```json\n{"verdict": "pass"}\n```') == {"verdict": "pass"}
    assert dw.json_block("```json\n{壊れた\n```") is None


def test_work_plan_is_safe():
    import dept_work as dw
    plan = dw.clean_plan([
        {"path": "backend/app.py", "owner": "back"},
        {"path": "../secret", "owner": "back"},
        {"path": "/etc/passwd"},
        {"path": "docs/x.md"},
        {"path": "frontend/index.html"},
        {"path": "template.yaml"},
        {"path": "backend/app.py"},
    ])
    assert [f["path"] for f in plan] == ["backend/app.py", "etc/passwd", "frontend/index.html", "template.yaml"]
    assert {f["path"]: f["owner"] for f in plan}["template.yaml"] == "infra"
    assert len(dw.clean_plan([{"path": f"f{i}.py"} for i in range(30)])) == dw.MAX_FILES


# ---- AIデジタル部：会議・雑談 ----

def test_meeting_members_and_topics():
    import dept
    import dept_talk as dt
    ids = {m["id"] for m in dept.DEFAULT_MEMBERS}
    assert set(dt.KICKOFF_MEMBERS) <= ids and set(dt.RETRO_MEMBERS) <= ids
    assert dt.KICKOFF_MEMBERS[0] == "m01" and dt.RETRO_MEMBERS[0] == "m01"  # 司会はリーダー
    assert len(dt.CHAT_TOPICS) >= 10


def test_lessons_are_capped(monkeypatch):
    import dept_talk as dt
    saved = {}

    class FakeTable:
        def put_item(self, Item):
            saved["item"] = Item

    monkeypatch.setattr(dt, "_settings", lambda: FakeTable())
    out = dt.save_lessons([{"text": f"学び{i}"} for i in range(50)] + [{"text": "   "}])
    assert len(out) == dt.MAX_LESSONS and out[-1]["text"] == "学び49"
    assert saved["item"]["key"] == dt.MEMORY_KEY


# ---- AIデジタル部：デプロイ ----

def test_deploy_names_and_script():
    import os

    import dept_deploy as dd
    n = dd.names("0123456789abcdef0123456789abcdef")
    assert n == {"stack": "dept-01234567", "repo": "nai-dept-01234567"}
    assert os.path.exists(dd.SCRIPT_PATH)
    src = open(dd.SCRIPT_PATH, encoding="utf-8").read()
    assert "SECRETS" in src  # トークンをログに出さない


def test_build_script_masks_token():
    import importlib.util

    import dept_deploy as dd
    spec = importlib.util.spec_from_file_location("nai_build", dd.SCRIPT_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.SECRETS.append("ghp_abc")
    assert mod.mask("push https://x:ghp_abc@github.com") == "push https://x:***@github.com"


def test_build_script_writes_missing_requirements(tmp_path, monkeypatch):
    import importlib.util

    import dept_deploy as dd
    spec = importlib.util.spec_from_file_location("nai_build2", dd.SCRIPT_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    backend = tmp_path / "backend"
    backend.mkdir()
    (backend / "app.py").write_text("import json\nimport boto3\nimport bcrypt\nimport jwt\nfrom helpers import x\n")
    (backend / "helpers.py").write_text("x = 1\n")
    monkeypatch.setattr(mod, "APP", str(tmp_path))
    assert mod.ensure_requirements() == ["PyJWT", "bcrypt"]
    assert (backend / "requirements.txt").read_text().split() == ["PyJWT", "bcrypt"]
    assert mod.ensure_requirements() == []  # もうあるときは何もしない


# ---- 料金を下げる工夫 ----

def test_finished_code_keeps_draft_when_ok():
    import dept_work as dw
    assert dw.finished_code("OK", "draft\n") == "draft\n"
    assert dw.finished_code("問題ありません", "draft\n") == "draft\n"
    assert dw.finished_code("直しました\n```python\nfixed()\n```", "draft\n") == "fixed()\n"


def test_fix_only_files_in_log():
    import dept_deploy as dd
    item = {"artifacts": {p: {} for p in ["backend/app.py", "backend/static/index.html", "template.yaml",
                                           "tests/test_app.py", "README.md", "drafts/backend/app.py"]}}
    assert dd.files_in_log(item, "template.yaml: Unknown property") == ["template.yaml"]
    assert dd.files_in_log(item, "FAILED test_app.py::test_x") == ["tests/test_app.py", "backend/app.py"]


def test_meetings_use_cheap_model():
    import dept_talk as dt
    assert dt._talk_model({"model_id": "jp.anthropic.claude-sonnet-4-6"}) == dt.CHEAP_MODEL
    assert dt._talk_model({"model_id": "qwen.qwen3-coder-480b-a35b-v1:0"}).startswith("qwen.")


# ---- AIデジタル部：対決 ----

def test_battle_setup_checks():
    import dept_battle as db
    plan = [{"path": "backend/app.py"}, {"path": "template.yaml"}]
    assert db.check_setup(plan, [], None) == ([], [])
    files, models = db.check_setup(plan, ["backend/app.py", "nope.py"], None)
    assert files == ["backend/app.py"] and models == db.DEFAULT_MODELS
    with pytest.raises(ValueError):
        db.check_setup(plan, ["backend/app.py"], ["deepseek.v3.2", "deepseek.v3.2"])
    with pytest.raises(ValueError):
        db.check_setup(plan, ["backend/app.py"], ["deepseek.v3.2", "no-such-model"])


def test_battle_stats(monkeypatch):
    import dept_battle as db
    a, b = "qwen.qwen3-coder-480b-a35b-v1:0", "jp.anthropic.claude-sonnet-4-6"
    recs = [
        {"at": "2026-12-08T10:00:00", "path": "x", "left": {"model_id": a, "cost": 1000}, "right": {"model_id": b, "cost": 9000}, "choice": "left"},
        {"at": "2026-12-08T11:00:00", "path": "y", "left": {"model_id": b, "cost": 9000}, "right": {"model_id": a, "cost": 1000}, "choice": "draw"},
    ]
    monkeypatch.setattr(db, "records", lambda: recs)
    s = {x["model_id"]: x for x in db.stats()}
    assert (s[a]["wins"], s[a]["draws"], s[a]["win_rate"]) == (1, 1, 75)
    assert (s[b]["losses"], s[b]["draws"], s[b]["win_rate"]) == (1, 1, 25)
    assert db.recent()[0]["winner"] == "引き分け"


# ---- v14：予定（Google カレンダー）と TODO ----

def test_gcal_event_bodies(monkeypatch):
    import gcal
    sent = []

    def fake_call(method, path, params=None, body=None):
        sent.append(body)
        return {"id": "e1", "summary": body["summary"], "start": body["start"], "end": body["end"]}

    monkeypatch.setattr(gcal, "_call", fake_call)
    monkeypatch.setattr(gcal, "_cal", lambda: "/calendars/me")
    ev = gcal.add_event("歯医者", "2026-12-09 10:00")
    assert (ev["start"], ev["end"], ev["all_day"]) == ("2026-12-09 10:00", "2026-12-09 11:00", False)
    gcal.add_event("旅行", "2026-12-12", "2026-12-13")
    assert sent[-1]["start"] == {"date": "2026-12-12"} and sent[-1]["end"] == {"date": "2026-12-14"}
    with pytest.raises(ValueError):
        gcal.add_event("x", "明日")
    with pytest.raises(ValueError):
        gcal.add_event("x", "2026-12-09 10:00", "2026-12-09 09:00")


def test_todo_order_and_brief(monkeypatch):
    import copy

    import todo

    class FakeTable:
        data = {}

        def get_item(self, Key):
            v = self.data.get(Key["key"])
            return {"Item": copy.deepcopy(v)} if v else {}

        def put_item(self, Item):
            self.data[Item["key"]] = copy.deepcopy(Item)

    monkeypatch.setattr(todo, "_table", lambda: FakeTable())
    a = todo.add("見積もり", "2099-01-10")
    b = todo.add("牛乳")
    todo.add("古い", "2000-01-01")
    assert [t["title"] for t in todo.list_todos()] == ["古い", "見積もり", "牛乳"]
    todo.update(b["id"], {"done": True})
    assert [t["title"] for t in todo.list_todos(include_done=False)] == ["古い", "見積もり"]
    assert todo.brief()["overdue"] == ["古い（期限 2000-01-01）"]
    assert todo.delete(a["id"]) and not todo.delete("nope")
    with pytest.raises(ValueError):
        todo.add("x", "来週")


# ---- 通訳（v16） ----

def test_interpret_decides_direction():
    import interpret
    assert interpret.decide_target("こんにちは、元気ですか", "auto", "en") == "en"
    assert interpret.decide_target("Where is the station?", "auto", "en") == "ja"
    assert interpret.decide_target("Hello", "ko", "en") == "ko"
    assert interpret.decide_target("ありがとう", "auto", "ja") == "en"  # 相手が日本語はおかしいので英語にする


def test_interpret_translate_with_fake_bedrock():
    import interpret

    class FakeBedrock:
        def converse(self, **kw):
            assert "英語" in kw["system"][0]["text"]
            return {"output": {"message": {"content": [{"text": " Thank you. "}]}},
                    "usage": {"inputTokens": 100, "outputTokens": 10}}

    r = interpret.translate(FakeBedrock(), "ありがとう", "auto", "en")
    assert r["text"] == "Thank you." and r["to"] == "en" and r["speech_lang"] == "en-US" and r["cost"] > 0
    with pytest.raises(ValueError):
        interpret.translate(FakeBedrock(), "   ")
    with pytest.raises(ValueError):
        interpret.translate(FakeBedrock(), "あ" * 2001)


# ---- モデルの見直し（v16） ----

def test_dept_upgrade_models_keeps_custom_choice():
    import copy
    import dept
    members = copy.deepcopy(dept.DEFAULT_MEMBERS)
    for m in members:
        m["model_id"] = dept.OLD_DEFAULTS[m["id"]]
    members[0]["model_id"] = "jp.anthropic.claude-opus-5-5"  # 部長が変えた部員はそのまま
    assert dept.upgrade_models(members) == len(members) - 1
    assert members[0]["model_id"] == "jp.anthropic.claude-opus-5-5"
    assert {m["model_id"] for m in members[1:]} <= {dept.SONNET, dept.HAIKU}
    assert dept.upgrade_models(members) == 0  # 2回目は何もしない
    for m in dept.DEFAULT_MEMBERS:
        assert config.find_model(m["model_id"]), m["id"]
    assert config.find_model(config.ROUTER_MODEL_ID) and config.find_model(config.DEFAULT_MODEL_ID)

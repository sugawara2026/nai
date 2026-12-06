"""NAI v8: 自動振り分け（リーダー役の AI）

エージェントの一覧（名前・説明・道具・スキル）と、あなたの質問を見て、
一番ふさわしいエージェントを1人選ぶ。ふさわしいものがなければ「なし」を選ぶ。

答えの形がぶれないように、「choose_agent」という道具を必ず使わせて、選んだ結果を受け取る。
"""
import config
import tools

NONE = "none"


def _agent_line(agent, skill_names):
    """リーダーに見せるエージェントの紹介文"""
    labels = [t["label"] for t in tools.TOOLBOX if t["key"] in agent.get("tools", [])]
    parts = [f"- id: {agent['agent_id']}", f"  名前: {agent.get('name', '')}"]
    parts.append(f"  説明: {agent.get('description') or '（説明なし）'}")
    if agent.get("instructions"):
        parts.append(f"  役割: {agent['instructions'][:200]}")
    if labels:
        parts.append(f"  道具: {'、'.join(labels)}")
    if skill_names:
        parts.append(f"  スキル: {'、'.join(skill_names)}")
    if agent.get("knowledge"):
        parts.append(f"  ナレッジ: 資料 {len(agent['knowledge'])} 件")
    return "\n".join(parts)


def choose(bedrock, text, recent, agent_items, skill_names_by_id):
    """ふさわしいエージェントを選ぶ。(選んだエージェント or None, 理由, 入力トークン, 出力トークン) を返す"""
    if not agent_items:
        return None, "エージェントが登録されていないため", 0, 0

    ids = [a["agent_id"] for a in agent_items]
    catalog = "\n".join(
        _agent_line(a, [skill_names_by_id[s] for s in a.get("skills", []) if s in skill_names_by_id])
        for a in agent_items
    )
    system = (
        "あなたは NAI の受付係（リーダー）です。ユーザーの依頼を読み、下のエージェントの中から、"
        "その依頼を一番上手に処理できるエージェントを1人選んでください。\n"
        "- 説明・役割・道具・スキル・ナレッジを手がかりにする\n"
        "- 雑談や一般的な質問など、どのエージェントにも当てはまらないときは none を選ぶ\n"
        "- 直前の会話の流れも考える（続きの質問なら、同じ担当がふさわしいことが多い）\n"
        "- 理由は日本語で、30文字くらいで短く書く\n\n"
        "# エージェントの一覧\n" + catalog
    )
    history = ""
    for m in recent[-4:]:
        who = "ユーザー" if m["role"] == "user" else "AI"
        history += f"{who}: {m['text'][:300]}\n"
    prompt = (f"# 直前の会話\n{history}\n" if history else "") + f"# 今回の依頼\n{text[:2000]}"

    response = bedrock.converse(
        modelId=config.ROUTER_MODEL_ID,
        system=[{"text": system}],
        messages=[{"role": "user", "content": [{"text": prompt}]}],
        inferenceConfig={"maxTokens": 300},
        toolConfig={
            "tools": [{"toolSpec": {
                "name": "choose_agent",
                "description": "依頼を任せるエージェントを決める",
                "inputSchema": {"json": {
                    "type": "object",
                    "properties": {
                        "agent_id": {"type": "string", "enum": ids + [NONE], "description": "選んだエージェントの id。合うものがなければ none"},
                        "reason": {"type": "string", "description": "選んだ理由（日本語で短く）"},
                    },
                    "required": ["agent_id", "reason"],
                }},
            }}],
            "toolChoice": {"tool": {"name": "choose_agent"}},
        },
    )
    usage = response.get("usage", {})
    chosen, reason = NONE, ""
    for block in response["output"]["message"]["content"]:
        if "toolUse" in block:
            chosen = block["toolUse"]["input"].get("agent_id", NONE)
            reason = block["toolUse"]["input"].get("reason", "")
    agent = next((a for a in agent_items if a["agent_id"] == chosen), None)
    return agent, reason, usage.get("inputTokens", 0), usage.get("outputTokens", 0)

"""バトラーの通訳（v16）

話した言葉・書いた文章を、AI（Haiku）で訳す。
- to="ja" / "en" / "zh" / "ko" … その言語に訳す
- to="auto" … 日本語なら相手の言語（partner）へ、それ以外なら日本語へ訳す
訳した結果は会話の履歴には残さない（料金だけ今月の使用料に足す）。
"""
import re

import config

# 言語のコード → (名前, ブラウザの読み上げ・音声認識で使う言語)
LANGS = {
    "ja": ("日本語", "ja-JP"),
    "en": ("英語", "en-US"),
    "zh": ("中国語（簡体字）", "zh-CN"),
    "ko": ("韓国語", "ko-KR"),
}
MAX_CHARS = 2000

_KANA = re.compile(r"[぀-ヿ]")  # ひらがな・カタカナ


def looks_japanese(text):
    """ひらがな・カタカナが入っていれば日本語とみなす（漢字だけだと中国語と区別できないため）"""
    return bool(_KANA.search(text or ""))


def decide_target(text, to, partner="en"):
    """どの言語に訳すかを決める"""
    if partner not in LANGS or partner == "ja":
        partner = "en"
    if to in LANGS:
        return to
    return partner if looks_japanese(text) else "ja"


def translate(bedrock, text, to="auto", partner="en"):
    """訳す。{"text": 訳, "to": 言語コード, "speech_lang": 読み上げ用, "cost": micro USD} を返す"""
    text = (text or "").strip()
    if not text:
        raise ValueError("訳す文章がありません。")
    if len(text) > MAX_CHARS:
        raise ValueError(f"一度に訳せるのは {MAX_CHARS} 文字までです。")
    target = decide_target(text, to, partner)
    name, speech = LANGS[target]
    model = config.find_model(config.ROUTER_MODEL_ID)
    response = bedrock.converse(
        modelId=model["id"],
        system=[{"text": (
            f"あなたはプロの通訳です。渡された文章を{name}に訳してください。\n"
            "- 訳した文章だけを出す。説明・注釈・かぎかっこ・ローマ字の読みは付けない\n"
            "- 話し言葉は自然な話し言葉に。ていねいさは元の文章に合わせる\n"
            "- 音声認識の文字なので、言い間違いや句読点の抜けは意味が通るように補って訳す\n"
            f"- 文章がすでに{name}なら、そのまま返す"
        )}],
        messages=[{"role": "user", "content": [{"text": text}]}],
        inferenceConfig={"maxTokens": 2000, "temperature": 0.2},
    )
    out = "".join(b.get("text", "") for b in response["output"]["message"]["content"]).strip()
    usage = response.get("usage", {})
    cost = config.cost_micro_usd(model, usage.get("inputTokens", 0), usage.get("outputTokens", 0))
    return {"text": out, "to": target, "speech_lang": speech, "cost": cost}

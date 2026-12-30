"""NAI の設定ファイル

ここの値を書き換えると、使うモデルや料金の計算、AI への指示を変えられます。
"""

# AWS のリージョン（東京）
REGION = "ap-northeast-1"

# 画面で選べるモデルの一覧
#   id          : Bedrock のモデル ID か推論プロファイル ID（tools/check_models.py で使えるか確認できる）
#   name        : 画面に表示する名前
#   provider    : 作った会社（画面ではこの順にまとめて表示する）
#   intelligence: 賢さ（★1〜5）  ← 自分の感覚で書いてOK
#   speed       : 速さ（★1〜5）  ← 自分の感覚で書いてOK
#   input_usd   : 入力 100万トークンあたりの料金（ドル）
#   output_usd  : 出力 100万トークンあたりの料金（ドル）
#   strengths   : 得意分野
#   images      : 画像をそのまま見られるか（書かなければ True）。False なら画像は渡さない
#   documents   : PDF などの文書をそのまま読めるか（書かなければ True）。False なら文字にして渡す
# 料金は概算（東京の値が見つからないものは米国の公開価格を目安にした）。
# 正確な値は AWS の「Amazon Bedrock の料金」のページで確認して書き換える。
# （jp. で始まるものは国内で処理するぶん、global. より少し高い）
MODELS = [
    # ---- Anthropic（Claude）：画像も文書（PDF など）もそのまま読める ----
    # Opus 5.5・Sonnet 5.5・Haiku 5.5 は、このアカウントで使えるようになるまでは、選ぶと「まだ使えません」と出る
    {
        "id": "jp.anthropic.claude-opus-5-5",
        "name": "Claude Opus 5.5",
        "provider": "Anthropic",
        "intelligence": 5,
        "speed": 2,
        "input_usd": 4.40,
        "output_usd": 22.00,
        "strengths": "難しい仕事、長い文書、プログラム、画像（いちばん賢い）",
    },
    # Sonnet 5.5 は global（世界のどこかで処理）だけ。こちらも使えるようになるまでは「まだ使えません」と出る
    {
        "id": "global.anthropic.claude-sonnet-5-5",
        "name": "Claude Sonnet 5.5",
        "provider": "Anthropic",
        "intelligence": 5,
        "speed": 4,
        "input_usd": 2.00,
        "output_usd": 10.00,
        "strengths": "文章、プログラム、調べもの、画像（新しくて安い）",
    },
    # Opus 4.6 は jp. の ID がなく、global（世界のどこかで処理）だけ
    {
        "id": "global.anthropic.claude-opus-4-6-v1",
        "name": "Claude Opus 4.6",
        "provider": "Anthropic",
        "intelligence": 5,
        "speed": 3,
        "input_usd": 5.00,
        "output_usd": 25.00,
        "strengths": "難しい仕事、長い文書、プログラム、画像（いま使える中でいちばん賢い）",
    },
    {
        "id": "jp.anthropic.claude-sonnet-4-6",
        "name": "Claude Sonnet 4.6",
        "provider": "Anthropic",
        "intelligence": 4,
        "speed": 3,
        "input_usd": 3.30,
        "output_usd": 16.50,
        "strengths": "文章、プログラム、調べもの、画像",
    },
    {
        "id": "jp.anthropic.claude-haiku-5-5",
        "name": "Claude Haiku 5.5",
        "provider": "Anthropic",
        "intelligence": 4,
        "speed": 5,
        "input_usd": 0.11,   # 10万トークンまでの料金（それを超える長い文章は高くなる）
        "output_usd": 0.55,
        "strengths": "要約、ちょっとした質問、翻訳、画像（とても安くて速い）",
    },
    {
        "id": "jp.anthropic.claude-haiku-4-5-20251001-v1:0",
        "name": "Claude Haiku 4.5",
        "provider": "Anthropic",
        "intelligence": 3,
        "speed": 5,
        "input_usd": 1.10,
        "output_usd": 5.50,
        "strengths": "要約、ちょっとした質問、翻訳、画像",
    },
    # ---- Amazon（Nova）----
    {
        "id": "jp.amazon.nova-2-lite-v1:0",
        "name": "Amazon Nova 2 Lite",
        "provider": "Amazon",
        "intelligence": 3,
        "speed": 5,
        "input_usd": 0.33,
        "output_usd": 2.75,
        "strengths": "速くて安い、画像・動画の理解",
    },
    {
        "id": "apac.amazon.nova-pro-v1:0",
        "name": "Amazon Nova Pro",
        "provider": "Amazon",
        "intelligence": 3,
        "speed": 4,
        "input_usd": 0.80,
        "output_usd": 3.20,
        "strengths": "バランス型、画像・文書の理解",
    },
    {
        "id": "apac.amazon.nova-micro-v1:0",
        "name": "Amazon Nova Micro",
        "provider": "Amazon",
        "intelligence": 1,
        "speed": 5,
        "input_usd": 0.035,
        "output_usd": 0.14,
        "strengths": "とても安い、短い質問・分類",
        "images": False,
        "documents": False,
    },
    # ---- OpenAI（オープンモデル）----
    {
        "id": "openai.gpt-oss-120b-1:0",
        "name": "OpenAI gpt-oss 120B",
        "provider": "OpenAI",
        "intelligence": 3,
        "speed": 4,
        "input_usd": 0.15,
        "output_usd": 0.60,
        "strengths": "考える力、プログラム（安い）",
        "images": False,
        "documents": False,
    },
    {
        "id": "openai.gpt-oss-20b-1:0",
        "name": "OpenAI gpt-oss 20B",
        "provider": "OpenAI",
        "intelligence": 2,
        "speed": 5,
        "input_usd": 0.07,
        "output_usd": 0.30,
        "strengths": "とても安い、簡単な質問",
        "images": False,
        "documents": False,
    },
    # ---- DeepSeek ----
    {
        "id": "deepseek.v3.2",
        "name": "DeepSeek V3.2",
        "provider": "DeepSeek",
        "intelligence": 4,
        "speed": 3,
        "input_usd": 0.74,
        "output_usd": 2.22,
        "strengths": "考える力、数学、プログラム",
        "images": False,
        "documents": False,
    },
    # ---- Mistral AI ----
    {
        "id": "mistral.mistral-large-3-675b-instruct",
        "name": "Mistral Large 3",
        "provider": "Mistral AI",
        "intelligence": 4,
        "speed": 3,
        "input_usd": 0.50,
        "output_usd": 1.50,
        "strengths": "文章、多言語、画像",
        "documents": False,
    },
    # ---- Moonshot AI ----
    {
        "id": "moonshotai.kimi-k2.5",
        "name": "Kimi K2.5",
        "provider": "Moonshot AI",
        "intelligence": 4,
        "speed": 3,
        "input_usd": 0.60,
        "output_usd": 3.00,
        "strengths": "エージェント作業、プログラム、画像",
        "documents": False,
    },
    # ---- Z.AI ----
    {
        "id": "zai.glm-5",
        "name": "GLM-5",
        "provider": "Z.AI",
        "intelligence": 4,
        "speed": 3,
        "input_usd": 1.00,
        "output_usd": 3.20,
        "strengths": "プログラム、考える力",
        "images": False,
        "documents": False,
    },
    # ---- Qwen（v13 AIデジタル部の下書き・テスト担当）----
    {
        "id": "qwen.qwen3-235b-a22b-2507-v1:0",
        "name": "Qwen3 235B",
        "provider": "Qwen",
        "intelligence": 3,
        "speed": 4,
        "input_usd": 0.22,
        "output_usd": 0.88,
        "strengths": "多言語、文章（安い）",
        "images": False,
        "documents": False,
    },
    {
        "id": "qwen.qwen3-coder-480b-a35b-v1:0",
        "name": "Qwen3 Coder 480B",
        "provider": "Qwen",
        "intelligence": 3,
        "speed": 4,
        "input_usd": 0.45,
        "output_usd": 1.80,
        "strengths": "プログラムの下書き（安い）",
        "images": False,
        "documents": False,
    },
    {
        "id": "qwen.qwen3-coder-30b-a3b-v1:0",
        "name": "Qwen3 Coder 30B",
        "provider": "Qwen",
        "intelligence": 2,
        "speed": 5,
        "input_usd": 0.15,
        "output_usd": 0.60,
        "strengths": "テスト、簡単なプログラム（とても安い）",
        "images": False,
        "documents": False,
    },
]

# 新しい会話で最初に選ばれているモデル
DEFAULT_MODEL_ID = "jp.anthropic.claude-sonnet-4-6"

# 自動振り分け（おまかせ）で、エージェントを選ぶリーダー役のモデル（速くて安いもの）
ROUTER_MODEL_ID = "jp.anthropic.claude-haiku-4-5-20251001-v1:0"

# 円に直すときのレート（1ドル＝何円）。ときどき手で更新する
USD_JPY = 155

# 月の予算（円）。画面に「今月 〇〇円 / 予算 3,000円」と表示する
BUDGET_JPY = 3000

# AI への指示（システムプロンプト）
SYSTEM_PROMPT = (
    "あなたは NAI という名前の、親切なアシスタントです。"
    "日本語で、わかりやすく簡潔に答えてください。"
)

# 1回の回答の最大の長さ（トークン数）
MAX_TOKENS = 4000

# 1回の会話で AI に渡す発言の最大数と、1つの発言の最大文字数（使いすぎ防止）
MAX_MESSAGES = 40
MAX_CHARS_PER_MESSAGE = 10000


def find_model(model_id):
    """モデル ID から、一覧の中のモデルを探す（見つからなければ None）"""
    for m in MODELS:
        if m["id"] == model_id:
            return m
    return None


def cost_micro_usd(model, input_tokens, output_tokens):
    """料金を「100万分の1ドル」単位の整数で計算する（小数の誤差を避けるため）"""
    return round(input_tokens * model["input_usd"] + output_tokens * model["output_usd"])


def micro_usd_to_jpy(micro):
    """100万分の1ドル → 円"""
    return micro / 1_000_000 * USD_JPY

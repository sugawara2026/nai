"""NAI の設定ファイル

ここの値を書き換えると、使うモデルや料金の計算、AI への指示を変えられます。
"""

# AWS のリージョン（東京）
REGION = "ap-northeast-1"

# 画面で選べるモデルの一覧
#   id          : Bedrock の推論プロファイル ID（tools/check_models.py で使えるか確認できる）
#   name        : 画面に表示する名前
#   intelligence: 賢さ（★1〜5）  ← 自分の感覚で書いてOK
#   speed       : 速さ（★1〜5）  ← 自分の感覚で書いてOK
#   input_usd   : 入力 100万トークンあたりの料金（ドル）
#   output_usd  : 出力 100万トークンあたりの料金（ドル）
#   strengths   : 得意分野
# 料金は概算。正確な値は AWS の「Amazon Bedrock の料金」のページで確認して書き換える。
# （jp. で始まるものは国内で処理するぶん、global. より少し高い）
MODELS = [
    {
        "id": "jp.anthropic.claude-sonnet-4-6",
        "name": "Claude Sonnet 4.6",
        "intelligence": 4,
        "speed": 3,
        "input_usd": 3.30,
        "output_usd": 16.50,
        "strengths": "文章、プログラム、調べもの、画像",
    },
    {
        "id": "jp.anthropic.claude-haiku-4-5-20251001-v1:0",
        "name": "Claude Haiku 4.5",
        "intelligence": 3,
        "speed": 5,
        "input_usd": 1.10,
        "output_usd": 5.50,
        "strengths": "要約、ちょっとした質問、翻訳、画像",
    },
    # Qwen（v13 AIデジタル部の下書き・テスト担当）。画像やファイルの添付は文字にして渡す（text_only）
    # 料金は米国リージョンの公開価格を目安にした概算。東京の正確な値は AWS の料金ページで確認する
    {
        "id": "qwen.qwen3-coder-480b-a35b-v1:0",
        "name": "Qwen3 Coder 480B",
        "intelligence": 3,
        "speed": 4,
        "input_usd": 0.45,
        "output_usd": 1.80,
        "strengths": "プログラムの下書き（安い）",
        "text_only": True,
    },
    {
        "id": "qwen.qwen3-coder-30b-a3b-v1:0",
        "name": "Qwen3 Coder 30B",
        "intelligence": 2,
        "speed": 5,
        "input_usd": 0.15,
        "output_usd": 0.60,
        "strengths": "テスト、簡単なプログラム（とても安い）",
        "text_only": True,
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

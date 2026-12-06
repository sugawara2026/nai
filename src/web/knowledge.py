"""NAI v7.2: ナレッジ（かんたん版）

エージェントに登録した資料（保存済みファイル）から、質問に関係する部分だけを探す。
資料を短いかたまり（チャンク）に分け、質問の言葉がどれだけ含まれるかで点数を付ける。
日本語は単語の区切りがないので、2文字ずつ（例：「経費」「費精」「精算」）に分けて比べる。

資料が増えて探す精度が足りなくなったら、Bedrock ナレッジベース（意味の近さで探す）に入れ替える。
"""
import re

import files

CHUNK_SIZE = 600     # 1つのかたまりの文字数
CHUNK_OVERLAP = 100  # かたまり同士を少し重ねる（文の途中で切れても見つかるように）
TOP_K = 5            # 返すかたまりの数

# 読み込んだ資料を覚えておく（Lambda が起動している間は、同じ資料を S3 から読み直さない）
_cache = {}


def _chunks(item):
    key = (item["file_id"], item.get("created_at", ""))
    if key not in _cache:
        text = files.extract_text(item)
        text = re.sub(r"[ \t]+", " ", text)
        chunks, start = [], 0
        while start < len(text):
            chunk = text[start:start + CHUNK_SIZE].strip()
            if chunk:
                chunks.append(chunk)
            start += CHUNK_SIZE - CHUNK_OVERLAP
        _cache[key] = chunks
    return _cache[key]


def _terms(query):
    """質問を、比べるための言葉に分ける（英数字は単語、日本語は2文字ずつ）"""
    q = query.lower()
    words = set(w for w in re.findall(r"[a-z0-9][a-z0-9\-_.]+", q))
    japanese = re.sub(r"[a-z0-9\s\W_]", "", q)
    bigrams = set(japanese[i:i + 2] for i in range(len(japanese) - 1))
    if len(japanese) == 1:
        bigrams.add(japanese)
    return words | bigrams


def search(query, items):
    """資料の中から、質問に関係するかたまりを点数の高い順に返す"""
    terms = _terms(query)
    if not terms:
        raise ValueError("検索する言葉を入れてください。")
    scored, problems = [], []
    for item in items:
        try:
            for chunk in _chunks(item):
                low = chunk.lower()
                score = sum(low.count(t) for t in terms)
                if score:
                    scored.append((score, item["name"], chunk))
        except Exception as e:  # 読めない資料があっても、ほかの資料は探す
            problems.append(f"{item['name']}：{e}")
    scored.sort(key=lambda x: x[0], reverse=True)
    result = {
        "query": query,
        "results": [{"file": name, "excerpt": chunk, "score": score} for score, name, chunk in scored[:TOP_K]],
    }
    if not result["results"]:
        result["note"] = "関係しそうな部分は見つかりませんでした。別の言葉で探し直すか、資料にない内容だと伝えてください。"
    if problems:
        result["unreadable"] = problems
    return result

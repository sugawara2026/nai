"""AI の回答（マークダウン）を、画面に表示できる安全な HTML に変換する

安全のために、次の2つを行う:
  1. 回答の中に HTML のタグが書かれていても、タグとして扱わず文字として表示する
  2. リンクと画像は http / https / mailto だけを許可する（javascript: などは消す）
"""
import markdown
from markdown.extensions import Extension
from markdown.treeprocessors import Treeprocessor

ALLOWED_SCHEMES = ("http://", "https://", "mailto:")


def _is_safe_url(url):
    return url.strip().lower().startswith(ALLOWED_SCHEMES)


class _SafeLinks(Treeprocessor):
    """リンクと画像の URL をチェックする"""

    def run(self, root):
        for a in root.iter("a"):
            href = a.get("href", "")
            if _is_safe_url(href):
                a.set("target", "_blank")
                a.set("rel", "noopener noreferrer")
            else:
                a.attrib.pop("href", None)
        for img in list(root.iter("img")):
            if not _is_safe_url(img.get("src", "")):
                img.attrib.pop("src", None)
        return None


class _SafeExtension(Extension):
    def extendMarkdown(self, md):
        # 回答の中の HTML タグを、タグとして扱わないようにする
        md.preprocessors.deregister("html_block")
        md.inlinePatterns.deregister("html")
        md.treeprocessors.register(_SafeLinks(md), "safe_links", 0)


def to_html(text):
    """マークダウンの文字を、安全な HTML に変換する"""
    md = markdown.Markdown(
        extensions=["fenced_code", "tables", "sane_lists", "nl2br", _SafeExtension()],
    )
    return md.convert(text)

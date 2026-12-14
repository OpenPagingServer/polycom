"""Render Open Paging Server's long-message Markdown for Polycom text pushes."""

import re
from itertools import count
from urllib.parse import urlsplit
from xml.sax.saxutils import escape

from ._mistune.inline_parser import InlineParser
from ._mistune.markdown import Markdown
from ._mistune.util import unescape


INDENT = "&#160;&#160;"
INVALID_XML = re.compile(r"[^\x09\x0a\x0d\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


def escape_phone_text(value):
    return escape(INVALID_XML.sub("\ufffd", value))


def escape_phone_attribute(value):
    return escape_phone_text(value).replace('"', "&#34;")


def _paging_variable(parser, match, state):
    state.append_token({"type": "paging_variable", "raw": match.group()})
    return match.end()


def _make_parser():
    inline = InlineParser()
    # Match the main editor's literal treatment of unexpanded paging variables.
    inline.register("paging_variable", r"\$\{[A-Za-z0-9_+\-]+(?::[^{}\r\n]*)?\}", _paging_variable, before="escape")
    return Markdown(inline=inline)


_parse = _make_parser()


def _inline_lines(tokens, links_allowed=True):
    markup = []
    for token in tokens:
        kind = token["type"]
        raw = token.get("raw", "")
        if kind in ("softbreak", "linebreak"):
            markup.append("\n")
        elif kind == "codespan":
            markup.append("`" + escape_phone_text(raw) + "`")
        elif kind in ("text", "inline_html", "paging_variable"):
            markup.append(escape_phone_text(unescape(raw) if kind == "text" else raw))
        else:
            # XHTML forbids nested anchors. Image descriptions are display text.
            child_links_allowed = links_allowed and kind not in ("link", "image")
            label = "\n".join(_inline_lines(token.get("children", []), child_links_allowed))
            if kind in ("strong", "emphasis"):
                tag = "b" if kind == "strong" else "u"
                label = "\n".join(f"<{tag}>{line}</{tag}>" for line in label.split("\n"))
            elif kind == "link" and links_allowed:
                url = token["attrs"]["url"]
                # Older phones can also interpret links as phone control commands.
                try:
                    parsed = urlsplit(url)
                    allowed = parsed.scheme in ("http", "https") and parsed.hostname
                except ValueError:
                    allowed = False
                if allowed:
                    href = escape_phone_attribute(url)
                    label = "\n".join(f'<a href="{href}">{line}</a>' for line in label.split("\n"))
            # Image tokens contribute their alt text, which works with any firmware.
            markup.append(label)
    return "".join(markup).split("\n")


def _block_lines(tokens, gap=True):
    lines = []
    for token in tokens:
        kind = token["type"]
        children = token.get("children", [])
        if kind == "blank_line":
            continue
        if kind in ("paragraph", "block_text", "heading"):
            block = _inline_lines(children)
            if kind == "heading":
                block = [f"<b>{line}</b>" for line in block]
        elif kind == "list":
            attrs = token["attrs"]
            numbers = count(attrs.get("start", 1))
            block = []
            for item in children:
                item_lines = _block_lines(item["children"], gap=False) or [""]
                marker = f"{next(numbers)}." if attrs["ordered"] else "-"
                block.append(f"{marker} {item_lines[0]}")
                block.extend(INDENT + line for line in item_lines[1:])
        elif kind == "block_quote":
            block = ["&gt; " + line for line in _block_lines(children)]
        elif kind == "block_code":
            raw = token["raw"].removesuffix("\n").expandtabs(4)
            block = [INDENT + escape_phone_text(line).replace(" ", "&#160;") for line in raw.split("\n")]
        elif kind == "thematic_break":
            block = ["<hr/>"]
        else:
            block = escape_phone_text(token.get("raw", "").removesuffix("\n")).split("\n")
        if lines and gap:
            lines.append("")
        lines.extend(block)
    return lines


def render_phone_markdown(message):
    source = "" if message is None else str(message)
    return "<br/>".join(_block_lines(_parse(INVALID_XML.sub("\ufffd", source))))

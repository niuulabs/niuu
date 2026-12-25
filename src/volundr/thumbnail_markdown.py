"""Markdown to a styled HTML page for attachment thumbnails (LEX-3062, design §4).

Forge renders a Markdown attachment's poster the way the Lexi app previews it: the
text rendered as CommonMark (plus tables and strikethrough) in the Lexi preview
style, then screenshotted like any HTML attachment. Raw HTML in the Markdown is
escaped, never rendered, and links are not followed (the screenshot refuses every
request anyway).

The colours, type and spacing are the Lexi design tokens (``DS.Surface``,
``DS.Text``, ``DS.Blue``; lexi-ios ``tools/design/tokens.json``, iOS dark values),
so the poster matches the preview it opens into.
"""

from __future__ import annotations

import html

from markdown_it import MarkdownIt

#: The Lexi preview style for rendered Markdown (dark, the app's default).
LEXI_PREVIEW_CSS = """
:root { color-scheme: dark; }
html, body { margin: 0; padding: 0; background: #0A0E1A; }
body {
  color: #E8ECF4;
  font: 17px/1.5 -apple-system, "SF Pro Text", "Inter", "Helvetica Neue", "DejaVu Sans",
    Arial, sans-serif;
  padding: 40px 44px;
  -webkit-font-smoothing: antialiased;
  overflow-wrap: anywhere;
}
h1, h2, h3, h4, h5, h6 { color: #E8ECF4; line-height: 1.25; margin: 1.1em 0 0.5em; }
h1 { font-size: 30px; font-weight: 700; margin-top: 0; }
h2 { font-size: 24px; font-weight: 650; border-bottom: 1px solid #1E2940; padding-bottom: 6px; }
h3 { font-size: 20px; font-weight: 600; }
h4, h5, h6 { font-size: 17px; font-weight: 600; color: #8B95A8; }
p, ul, ol, blockquote, table, pre { margin: 0 0 14px; }
ul, ol { padding-left: 26px; }
li { margin: 4px 0; }
a { color: #60A5FA; text-decoration: none; }
strong { color: #EDEFF6; }
code {
  font: 15px/1.45 "SF Mono", "JetBrains Mono", "DejaVu Sans Mono", Menlo, monospace;
  background: #141B2D; border-radius: 5px; padding: 1px 5px;
}
pre { background: #0B1120; border: 1px solid #1E2940; border-radius: 10px; padding: 14px 16px; }
pre code { background: none; padding: 0; }
blockquote { border-left: 3px solid #3B82F6; color: #8B95A8; margin-left: 0; padding: 2px 16px; }
hr { border: 0; border-top: 1px solid #1E2940; margin: 22px 0; }
table { border-collapse: collapse; width: 100%; }
th, td { border: 1px solid #1E2940; padding: 7px 10px; text-align: left; }
th { background: #141B2D; font-weight: 600; }
img { max-width: 100%; }
del { color: #5A6478; }
"""

_RENDERER = MarkdownIt("commonmark", {"html": False, "linkify": False, "typographer": True})
_RENDERER.enable(["table", "strikethrough"])


def markdown_document(text: str, *, title: str = "") -> str:
    """A complete HTML page for ``text`` in the Lexi preview style."""
    body = _RENDERER.render(text)
    return (
        '<!doctype html><html><head><meta charset="utf-8">'
        f"<title>{html.escape(title)}</title>"
        f"<style>{LEXI_PREVIEW_CSS}</style></head>"
        f"<body>{body}</body></html>"
    )

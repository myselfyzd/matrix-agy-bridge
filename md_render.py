"""Minimal Markdown to Matrix-safe HTML renderer (stdlib only)."""

from __future__ import annotations

import html
import re


def _render_inline(text: str) -> str:
    """Render inline markdown: code spans, links, bold, italic, strikethrough."""
    # Extract inline code spans first to protect them from further formatting.
    code_tokens: list[str] = []

    def _stash_code(match: re.Match[str]) -> str:
        code_tokens.append(f"<code>{html.escape(match.group(1))}</code>")
        return f"\x00CODE{len(code_tokens) - 1}\x00"

    text = re.sub(r"`([^`\n]+)`", _stash_code, text)

    # Escape remaining HTML
    text = html.escape(text, quote=False)

    # Markdown links [label](url) - allow http/https/mailto only
    def _render_link(match: re.Match[str]) -> str:
        label = match.group(1)
        url = match.group(2).strip()
        if re.match(r"^(https?://|mailto:)", url, re.IGNORECASE):
            safe_url = html.escape(url, quote=True)
            return f'<a href="{safe_url}">{label}</a>'
        return match.group(0)

    text = re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)", _render_link, text)

    # Bold (**text** or __text__)
    text = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", text)
    text = re.sub(r"__(.+?)__", r"<strong>\1</strong>", text)

    # Strikethrough (~~text~~)
    text = re.sub(r"~~(.+?)~~", r"<del>\1</del>", text)

    # Italic (*text*) - avoid matching inside words/underscores
    text = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"<em>\1</em>", text)

    # Restore code spans
    for idx, token in enumerate(code_tokens):
        text = text.replace(f"\x00CODE{idx}\x00", token)

    return text


def markdown_to_html(md: str) -> str:
    """Convert common Markdown constructs to clean HTML supported by Element/Matrix."""
    lines = md.replace("\r\n", "\n").split("\n")
    out: list[str] = []
    i = 0
    n = len(lines)

    while i < n:
        line = lines[i]

        # Fenced code block
        fence_match = re.match(r"^```([a-zA-Z0-9_+-]*)\s*$", line)
        if fence_match:
            lang = fence_match.group(1).strip()
            code_lines: list[str] = []
            i += 1
            while i < n and not re.match(r"^```\s*$", lines[i]):
                code_lines.append(lines[i])
                i += 1
            if i < n:
                i += 1  # consume closing fence
            escaped_code = html.escape("\n".join(code_lines))
            if lang:
                safe_lang = html.escape(lang, quote=True)
                out.append(
                    f'<pre><code class="language-{safe_lang}">{escaped_code}</code></pre>'
                )
            else:
                out.append(f"<pre><code>{escaped_code}</code></pre>")
            continue

        # Blank line
        if not line.strip():
            i += 1
            continue

        # Heading
        heading_match = re.match(r"^(#{1,6})\s+(.+)$", line)
        if heading_match:
            level = len(heading_match.group(1))
            content = _render_inline(heading_match.group(2).strip())
            out.append(f"<h{level}>{content}</h{level}>")
            i += 1
            continue

        # Horizontal rule
        if re.match(r"^(\*{3,}|-{3,}|_{3,})\s*$", line):
            out.append("<hr/>")
            i += 1
            continue

        # Blockquote
        if line.startswith(">"):
            quote_lines: list[str] = []
            while i < n and lines[i].startswith(">"):
                quote_lines.append(re.sub(r"^>\s?", "", lines[i]))
                i += 1
            rendered = "<br/>".join(_render_inline(q) for q in quote_lines)
            out.append(f"<blockquote><p>{rendered}</p></blockquote>")
            continue

        # Unordered list
        if re.match(r"^\s*[-*+]\s+", line):
            items: list[str] = []
            while i < n and re.match(r"^\s*[-*+]\s+", lines[i]):
                item_text = re.sub(r"^\s*[-*+]\s+", "", lines[i])
                items.append(f"<li>{_render_inline(item_text)}</li>")
                i += 1
            out.append("<ul>" + "".join(items) + "</ul>")
            continue

        # Ordered list
        if re.match(r"^\s*\d+\.\s+", line):
            items = []
            while i < n and re.match(r"^\s*\d+\.\s+", lines[i]):
                item_text = re.sub(r"^\s*\d+\.\s+", "", lines[i])
                items.append(f"<li>{_render_inline(item_text)}</li>")
                i += 1
            out.append("<ol>" + "".join(items) + "</ol>")
            continue

        # Paragraph (collect consecutive plain lines)
        para_lines: list[str] = []
        while (
            i < n
            and lines[i].strip()
            and not re.match(r"^```", lines[i])
            and not re.match(r"^#{1,6}\s+", lines[i])
            and not lines[i].startswith(">")
            and not re.match(r"^\s*[-*+]\s+", lines[i])
            and not re.match(r"^\s*\d+\.\s+", lines[i])
            and not re.match(r"^(\*{3,}|-{3,}|_{3,})\s*$", lines[i])
        ):
            para_lines.append(_render_inline(lines[i]))
            i += 1
        out.append("<p>" + "<br/>".join(para_lines) + "</p>")

    return "\n".join(out)

"""Render Markdown as Telegram text and MessageEntity spans."""

import re
from dataclasses import dataclass, field
from functools import lru_cache


PART_LIMIT = 1800
STYLES = {"strong": "bold", "em": "italic", "s": "strikethrough"}


@lru_cache(maxsize=1)
def markdown_parser():
    try:
        from markdown_it import MarkdownIt
        from markdown_it.tree import SyntaxTreeNode
    except ModuleNotFoundError:
        return None
    return MarkdownIt("commonmark", {"html": False}).enable("strikethrough"), SyntaxTreeNode


def utf16_length(text):
    return len(text.encode("utf-16-le")) // 2


@dataclass
class Layout:
    fragments: list[str] = field(default_factory=list)
    spans: list[tuple[int, int, dict]] = field(default_factory=list)
    length: int = 0

    def append(self, text):
        self.fragments.append(text)
        self.length += len(text)

    def mark(self, start, kind, **metadata):
        if self.length > start:
            self.spans.append((start, self.length, {"type": kind, **metadata}))

    def inline(self, node):
        kind = node.type
        start = self.length
        if kind in {"softbreak", "hardbreak"}:
            self.append("\n")
        elif kind in {"text", "code_inline"}:
            self.append(node.content)
            if kind == "code_inline":
                self.mark(start, "code")
        else:
            for child in node.children:
                self.inline(child)
            if kind in STYLES:
                self.mark(start, STYLES[kind])
            elif kind == "link":
                url = node.attrs.get("href", "")
                if url.startswith(("https://", "http://", "mailto:")):
                    self.mark(start, "text_link", url=url)

    def blocks(self, nodes, separator="\n\n", depth=0):
        for index, node in enumerate(node for node in nodes if node.type != "hr"):
            if index:
                self.append(separator)
            self.block(node, depth)

    def block(self, node, depth):
        kind = node.type
        start = self.length
        if kind in {"heading", "paragraph"}:
            for child in node.children:
                self.inline(child)
            if kind == "heading":
                self.mark(start, "bold")
        elif kind in {"bullet_list", "ordered_list"}:
            first = int(node.attrs.get("start", 1))
            for index, item in enumerate(node.children):
                if index:
                    self.append("\n")
                marker = f"{first + index}. " if kind == "ordered_list" else "• "
                self.append("  " * depth + marker)
                self.blocks(item.children, "\n", depth + 1)
        elif kind in {"fence", "code_block"}:
            self.append(node.content.rstrip("\n"))
            language = node.info.split(maxsplit=1)
            details = {"language": language[0]} if language and re.fullmatch(r"[a-zA-Z0-9_+#.-]{1,30}", language[0]) else {}
            self.mark(start, "pre", **details)
        elif kind == "blockquote":
            self.append("› ")
            self.blocks(node.children, "\n› ", depth)
        else:
            self.blocks(node.children, depth=depth)


def formatted_spans(spans):
    code = [(start, end) for start, end, mark in spans if mark["type"] in {"code", "pre"}]
    for start, end, mark in spans:
        if mark["type"] in {"code", "pre"}:
            yield start, end, mark
            continue
        # Telegram blocks overlapping formatting inside inline or fenced code.
        for code_start, code_end in code:
            if code_end <= start or code_start >= end:
                continue
            if start < code_start:
                yield start, code_start, mark
            start = code_end
        if start < end:
            yield start, end, mark


def split_text(text):
    start = 0
    while start < len(text):
        end = min(start + PART_LIMIT, len(text))
        if end < len(text):
            natural = text.rfind("\n", end - 300, end)
            if natural < 0:
                natural = text.rfind(" ", end - 300, end)
            if natural >= start:
                end = natural + 1
        yield start, end
        start = end


def transport_parts(text, spans):
    parts = []
    for left, right in split_text(text):
        raw = text[left:right]
        part = raw.strip("\n")
        if not part.strip():
            continue
        start = left + len(raw) - len(raw.lstrip("\n"))
        end = start + len(part)
        entities = []
        for begin, stop, mark in spans:
            begin = max(start, begin)
            stop = min(end, stop)
            if stop <= begin:
                continue
            segment = text[begin:stop]
            leading = len(segment) - len(segment.lstrip())
            length = utf16_length(segment.strip())
            if length:
                entity = {**mark, "offset": utf16_length(text[start:begin + leading]), "length": length}
                if entity not in entities:
                    entities.append(entity)
        payload = {"text": part}
        if entities:
            payload["entities"] = sorted(entities, key=lambda entity: (entity["offset"], -entity["length"]))
        parts.append(payload)
    return parts


def format_markdown(text):
    parser = markdown_parser()
    if parser:
        engine, tree = parser
        layout = Layout()
        layout.blocks(tree(engine.parse(text)).children)
        rendered = "".join(layout.fragments)
        if rendered.strip():
            return transport_parts(rendered, list(formatted_spans(layout.spans)))
    return transport_parts(text, []) or [{"text": "Запрос завершился без ответа."}]


def legacy_parts(text):
    return [{"text": text[i:i + PART_LIMIT]} for i in range(0, len(text), PART_LIMIT)]

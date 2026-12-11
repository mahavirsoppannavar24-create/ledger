"""A small element tree shared by the OFX and CAMT parsers.

Two front ends produce it: a tolerant tokenizer for OFX 1.x SGML (leaf elements are not
closed) and ``defusedxml`` for XML documents (OFX 2.x, CAMT.053). Every node remembers the line
it started on so parse errors can name the offending record.

XML never goes through the standard library parser directly: ``defusedxml`` refuses entity
declarations, external entities and DTDs, which statement files have no reason to contain.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Final
from xml.etree.ElementTree import Element, TreeBuilder
from xml.etree.ElementTree import ParseError as XmlParseError

from defusedxml import DefusedXmlException
from defusedxml.ElementTree import DefusedXMLParser

from ledger.errors import ParseError


@dataclass(slots=True)
class Node:
    tag: str
    line: int
    text: str = ""
    attrs: dict[str, str] = field(default_factory=dict)
    children: list[Node] = field(default_factory=list)

    def child(self, name: str) -> Node | None:
        for node in self.children:
            if node.tag == name:
                return node
        return None

    def all(self, name: str) -> Iterator[Node]:
        return (node for node in self.children if node.tag == name)

    def path(self, *names: str) -> Node | None:
        """First node reached by following ``names`` through first matching children."""
        current: Node | None = self
        for name in names:
            if current is None:
                return None
            current = current.child(name)
        return current

    def paths(self, *names: str) -> Iterator[Node]:
        """Every node reached by following ``names`` (fan-out at each level)."""
        level: list[Node] = [self]
        for name in names:
            level = [match for node in level for match in node.all(name)]
        return iter(level)

    def value(self, *names: str) -> str | None:
        """Stripped text of the node at ``names``; ``None`` when absent or blank."""
        node = self.path(*names) if names else self
        if node is None:
            return None
        stripped = node.text.strip()
        return stripped or None


# --------------------------------------------------------------------------------------------
# OFX 1.x SGML
# --------------------------------------------------------------------------------------------

_TAG_RE: Final = re.compile(r"<(/?)([A-Za-z][A-Za-z0-9_.]*)>")
_ENTITY_RE: Final = re.compile(r"&(#[0-9]+|#[xX][0-9a-fA-F]+|amp|lt|gt|quot|apos);")
_NAMED_ENTITIES: Final = {"amp": "&", "lt": "<", "gt": ">", "quot": '"', "apos": "'"}


def _unescape(text: str) -> str:
    """Decode the five predefined entities and numeric references; leave anything else alone.

    SGML OFX files in the wild contain bare ampersands ("AT&T"), which are kept verbatim.
    """

    def replace(match: re.Match[str]) -> str:
        body = match.group(1)
        if body in _NAMED_ENTITIES:
            return _NAMED_ENTITIES[body]
        try:
            code = int(body[2:], 16) if body[1] in "xX" else int(body[1:])
            return chr(code)
        except (ValueError, OverflowError):
            return match.group(0)

    return _ENTITY_RE.sub(replace, text)


def parse_sgml(text: str, *, source: str, first_line: int = 1) -> Node:
    """Parse OFX 1.x SGML (everything from the ``<OFX>`` tag on).

    Leaf elements carry text and have no closing tag; aggregates are closed. An element with no
    text is taken for an aggregate and pushed; if a closing tag for an ancestor arrives while it
    is still open and it has no children it was an empty leaf. A file that ends with the root
    still open was truncated and is rejected rather than half-read.
    """
    root: Node | None = None
    stack: list[Node] = []
    pending_leaf: Node | None = None  # last leaf, in case a producer closes leaves explicitly
    finished = False
    matches = list(_TAG_RE.finditer(text))
    line = first_line
    scanned = 0

    for index, match in enumerate(matches):
        line += text.count("\n", scanned, match.start())
        scanned = match.start()
        closing, name = match.group(1) == "/", match.group(2).upper()
        if closing:
            if pending_leaf is not None and pending_leaf.tag == name:
                pending_leaf = None
                continue
            pending_leaf = None
            position = next((i for i in range(len(stack) - 1, -1, -1) if stack[i].tag == name), -1)
            if position < 0:
                raise ParseError(f"unexpected closing tag </{name}>", source=source, line=line)
            for dangling in stack[position + 1 :]:
                if dangling.children:
                    raise ParseError(
                        f"element <{dangling.tag}> opened at line {dangling.line} is not closed",
                        source=source,
                        line=dangling.line,
                        field=dangling.tag,
                    )
            del stack[position:]
            if not stack:
                if text[match.end() :].strip():
                    raise ParseError(
                        "content after the closing </OFX> tag", source=source, line=line
                    )
                finished = True
                break
            continue
        pending_leaf = None
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        node = Node(tag=name, line=line, text=_unescape(text[match.end() : end]).strip())
        if stack:
            stack[-1].children.append(node)
        elif root is None:
            root = node
        else:
            raise ParseError("more than one root element", source=source, line=line)
        if node.text and node is not root:
            pending_leaf = node
        else:
            stack.append(node)

    if root is None:
        raise ParseError("no <OFX> element found", source=source)
    if not finished:
        unfinished = next((n for n in reversed(stack) if n.children), root)
        raise ParseError(
            f"unexpected end of file: element <{unfinished.tag}> opened at line "
            f"{unfinished.line} is not closed (truncated file?)",
            source=source,
            line=unfinished.line,
            field=unfinished.tag,
        )
    return root


# --------------------------------------------------------------------------------------------
# XML (defusedxml)
# --------------------------------------------------------------------------------------------


class _LineBuilder(TreeBuilder):
    """TreeBuilder recording the source line of every element it starts."""

    def __init__(self) -> None:
        super().__init__()
        self.lines: dict[int, int] = {}
        self.parser: DefusedXMLParser | None = None

    def start(self, tag: str, attrs: dict[str, str]) -> Element:
        element = super().start(tag, attrs)
        if self.parser is not None:
            self.lines[id(element)] = int(self.parser.parser.CurrentLineNumber)
        return element


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def parse_xml(data: bytes, *, source: str) -> tuple[Node, str]:
    """Parse XML into a ``Node`` tree with namespace prefixes dropped.

    Returns the tree and the root element's namespace URI ('' when it has none).
    """
    builder = _LineBuilder()
    parser = DefusedXMLParser(target=builder, forbid_dtd=True, forbid_entities=True)
    builder.parser = parser
    try:
        parser.feed(data)
        root_element = parser.close()
    except DefusedXmlException as exc:
        raise ParseError(
            f"XML construct refused for safety ({exc.__class__.__name__})", source=source
        ) from None
    except XmlParseError as exc:
        position = getattr(exc, "position", None)
        raise ParseError(
            f"malformed XML: {exc}", source=source, line=position[0] if position else None
        ) from None
    except (ValueError, LookupError) as exc:  # unknown or invalid encoding declaration
        raise ParseError(f"cannot decode XML: {exc}", source=source) from None

    def convert(element: Element) -> Node:
        node = Node(
            tag=_local(element.tag),
            line=builder.lines.get(id(element), 0),
            text=(element.text or "").strip() if len(element) == 0 else "",
            attrs={_local(k): v for k, v in element.attrib.items()},
        )
        node.children = [convert(c) for c in element]
        return node

    namespace = root_element.tag[1:].split("}", 1)[0] if root_element.tag.startswith("{") else ""
    return convert(root_element), namespace

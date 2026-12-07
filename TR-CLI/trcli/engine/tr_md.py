"""TR 원고: a Hancom document as Markdown an AI can edit directly.

The exporter turns the HWPML tree TR already reads into 원고.md. Every paragraph line
ends with the paragraph's TR id ({#P0012}); tables, boxes and text boxes carry the id
of their object. Character formatting that differs from the paragraph's own look is
written inline (**굵게**, <u>밑줄</u>, [글]{.c12} for any other character shape) and
objects inside a line become ⟦…⟧ tokens. tr_mdcompile reads an edited copy back,
compares it with the original manuscript and writes TR edit operations; tr_mdops
applies them so untouched text keeps its exact runs, shapes and objects.

The inline serializer and parser are exact inverses: parse(serialize(atoms)) == atoms.
"""

import re
from collections import Counter
from dataclasses import dataclass, field


VERSION = 2
MANUSCRIPT = "원고.md"
ORIGINAL = "manuscript.md"          # the exported manuscript, kept in .tr for comparison
PROFILE = "양식프로필.json"
END_MARK = "<!-- TR 원고 끝 -->"
HEAD_MARK = "<!-- TR 원고"
FURNITURE_MARK = "<!-- ===== 쪽마다 반복되는 영역"

BOLD, ITALIC, UNDER, STRIKE, SUP, SUB, HILITE = "b", "i", "u", "s", "sup", "sub", "hl"
# Wrapping order of a formatted segment, outermost first.
MARK_ORDER = (HILITE, UNDER, STRIKE, BOLD, ITALIC, SUP, SUB)
SHAPE_FLAGS = {"BOLD": BOLD, "ITALIC": ITALIC, "UNDERLINE": UNDER, "STRIKEOUT": STRIKE,
               "SUPERSCRIPT": SUP, "SUBSCRIPT": SUB}
TAG_MARKS = {"b": BOLD, "strong": BOLD, "i": ITALIC, "em": ITALIC, "u": UNDER, "s": STRIKE,
             "del": STRIKE, "sup": SUP, "sub": SUB, "mark": HILITE}
MARK_TAGS = {BOLD: "b", ITALIC: "i", UNDER: "u", STRIKE: "s", SUP: "sup", SUB: "sub", HILITE: "mark"}
DELIMITERS = {BOLD: "**", ITALIC: "*", STRIKE: "~~", HILITE: "=="}

WHITESPACE = " \t　 "
CHAR_SPECIALS = {"FWSPACE": "　", "NBSPACE": " ", "TAB": "\t"}
SPECIAL_TAGS = {value: key for key, value in CHAR_SPECIALS.items()}
SHAPES = {"RECTANGLE", "ELLIPSE", "LINE", "POLYGON", "ARC", "CURVE", "CONNECTLINE",
          "CONTAINER", "TEXTART", "OLE"}
FURNITURE = {"HEADER": "머리말", "FOOTER": "꼬리말"}
NOTES = {"FOOTNOTE": "각주", "ENDNOTE": "미주"}
PAGE_BREAK, COLUMN_BREAK = "⟦쪽 나눔⟧", "⟦단 나눔⟧"
TOKEN_KINDS = {"그림", "도형", "수식", "쪽번호", "번호", "각주", "미주", "겹침", "줄바꿈"}
PREFIX_TOKENS = {"번호", "글머리표"}

# Escapes the inline parser understands. Everything else after a backslash is literal.
ESCAPABLE = set("\\*~=<>[]{}|⟦⟧#:!`")
INLINE_TAG = re.compile(r"<(/?)(b|strong|i|em|u|s|del|sup|sub|mark)>", re.IGNORECASE)
SPAN_END = re.compile(r"\]\{(?:(?:\.(c\d+))(?:[ \t]+\.(s\d+))?|\.(s\d+))\}")
TOKEN_LABEL = re.compile(r"^(\S+?)(?:\s+([A-Z]\d{4}))?(?:\s*:\s*(.*))?$", re.S)
ANCHOR = re.compile(r"(?:^|[ \t])\{\s*([#+])\s*([A-Z]\d{4}|N[0-9A-Za-z_]{1,24})\s*\}[ \t]*$")
FENCE = re.compile(r"^(:{3,})[ \t]*(.*?)[ \t]*$")
HEADING = re.compile(r"^(#{1,6})[ \t]+(.*)$")
IMAGE_LINE = re.compile(r"^!\[([^\]]*)\]\(([^)\s]+)\)\s*(?:\{\s*([#+])\s*([A-Z]\d{4})\s*\})?\s*$")
LIST_MARKER = re.compile(
    r"^[ \t　]*("
    r"[□■◇◆○●◎◦•∙·‣▶▷►▸☐☑※✓✔\-–—＊*]"
    r"|[①-⑳]|[ⓐ-ⓩ]|[㉠-㉭]|[㈀-㈍]|[⑴-⒇]"
    r"|\(?\d{1,3}[.)]|\(\d{1,3}\)"
    r"|\(?[가-힣][.)]|\([가-힣]\)"
    r"|[ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ]+\.?"
    r"|\[[^\]\s]{1,4}\]"
    r")[ \t　]")


# ----------------------------------------------------------------- inline atoms
class Atom:
    """One character or one ⟦token⟧ of a paragraph, with its inline formatting."""

    __slots__ = ("kind", "value", "marks", "cls", "label", "style")

    def __init__(self, kind, value, marks=frozenset(), cls=None, label=None, style=None):
        self.kind = kind            # "c" character, "t" token
        self.value = value          # the character, or the token key ("그림 I0003")
        self.marks = marks
        self.cls = cls              # "c12": an absolute character shape
        self.label = label          # full token text ("그림 I0003: [A]")
        self.style = style          # "s7": a named character style

    @property
    def key(self):
        if self.kind == "t":
            return ("t", self.value)
        return ("c", " " if self.value in " 　 " else self.value)

    def same(self, other):
        return (self.kind, self.value, self.marks, self.cls, self.style) == (
            other.kind, other.value, other.marks, other.cls, other.style)

    def __repr__(self):
        return f"Atom({self.kind}{self.value!r}{sorted(self.marks) if self.marks else ''}{self.cls or ''})"


def token_key(label):
    match = TOKEN_LABEL.match(label.strip())
    if not match:
        return None
    kind, ident, detail = match.groups()
    if kind not in TOKEN_KINDS | PREFIX_TOKENS:
        return None
    if ident:
        return f"{kind} {ident}"
    if kind == "겹침" and detail is not None:
        return f"겹침: {detail.strip()}"
    return kind


def _escape_text(text, in_table=False, in_span=False):
    out = []
    length = len(text)
    for index, char in enumerate(text):
        nxt = text[index + 1] if index + 1 < length else ""
        if char == "\\" or char in "⟦⟧" or char == "*":
            out.append("\\" + char)
        elif char in "~=" and nxt == char:
            out.append("\\" + char)
        elif char == "<" and (INLINE_TAG.match(text, index) or text.startswith(("<br", "<table", "<td", "<tr", "<th", "</t"), index)):
            out.append("\\<")
        elif char in "[]" and in_span:
            out.append("\\" + char)
        elif char == "]" and text.startswith("{.", index + 1):
            out.append("\\]")
        elif char == "{" and nxt in "#+":
            out.append("\\{")
        elif char == "|" and in_table:
            out.append("\\|")
        else:
            out.append(char)
    return "".join(out)


def _delimiter_ok(text):
    """True when **x** style delimiters around this text parse back unambiguously."""
    return bool(text) and text[0] not in WHITESPACE and text[-1] not in WHITESPACE


def serialize_inline(atoms, *, in_table=False):
    """Write atoms as TR inline Markdown."""
    out = []
    index = 0
    count = len(atoms)
    while index < count:
        atom = atoms[index]
        if atom.kind == "t":
            out.append("⟦" + (atom.label or atom.value).replace("⟧", "") + "⟧")
            index += 1
            continue
        end = index
        while (end < count and atoms[end].kind == "c" and atoms[end].marks == atom.marks
               and atoms[end].cls == atom.cls and atoms[end].style == atom.style):
            end += 1
        raw = "".join(item.value for item in atoms[index:end])
        classes = " ".join(f".{value}" for value in (atom.cls, atom.style) if value)
        text = _escape_text(raw, in_table, bool(classes))
        if classes:
            text = f"[{text}]{{{classes}}}"
        plain_ok = _delimiter_ok(raw)
        for mark in reversed(MARK_ORDER):
            if mark not in atom.marks:
                continue
            if mark in DELIMITERS and plain_ok:
                delimiter = DELIMITERS[mark]
                text = f"{delimiter}{text}{delimiter}"
            else:
                tag = MARK_TAGS[mark]
                text = f"<{tag}>{text}</{tag}>"
        out.append(text)
        index = end
    return "".join(out)


def parse_inline(text):
    """Read TR inline Markdown back into atoms."""
    pieces = []        # [type, value, extra]; types: c (char), t (token), d (delimiter)
    length = len(text)
    index = 0
    while index < length:
        char = text[index]
        if char == "\\" and index + 1 < length and text[index + 1] in ESCAPABLE:
            pieces.append(["c", text[index + 1], None])
            index += 2
            continue
        if char == "⟦":
            close = text.find("⟧", index + 1)
            if close != -1:
                label = text[index + 1:close]
                key = token_key(label)
                if key is not None:
                    pieces.append(["t", key, label.strip()])
                    index = close + 1
                    continue
        if char == "<":
            match = INLINE_TAG.match(text, index)
            if match:
                closing, name = match.group(1) == "/", match.group(2).lower()
                pieces.append(["d", "tag", {"mark": TAG_MARKS[name], "close": closing, "raw": match.group(0)}])
                index = match.end()
                continue
        if char == "*":
            end = index
            while end < length and text[end] == "*":
                end += 1
            run = text[index:end]
            if len(run) <= 3:
                before = text[index - 1] if index else ""
                after = text[end] if end < length else ""
                pieces.append(["d", "star", {"n": len(run), "raw": run,
                                             "open": bool(after) and after not in WHITESPACE,
                                             "close": bool(before) and before not in WHITESPACE}])
            else:
                pieces.extend(["c", star, None] for star in run)
            index = end
            continue
        if char in "~=" and text.startswith(char * 2, index):
            before = text[index - 1] if index else ""
            after = text[index + 2] if index + 2 < length else ""
            pieces.append(["d", "pair", {"mark": STRIKE if char == "~" else HILITE, "raw": char * 2,
                                         "open": bool(after) and after not in WHITESPACE,
                                         "close": bool(before) and before not in WHITESPACE}])
            index += 2
            continue
        if char == "[":
            pieces.append(["d", "lbr", {"raw": "["}])
            index += 1
            continue
        if char == "]":
            match = SPAN_END.match(text, index)
            if match:
                shape, style, style_only = match.groups()
                pieces.append(["d", "rbr", {"raw": match.group(0), "format": (shape, style or style_only)}])
                index = match.end()
            else:
                pieces.append(["d", "rbr", {"raw": "]"}])
                index += 1
            continue
        pieces.append(["c", char, None])
        index += 1

    def literal(piece):
        if piece[0] == "lit":
            return
        piece[0], piece[1], piece[2] = "lit", piece[2]["raw"], None

    # Brackets: only a closing bracket followed by style references makes a span.
    stack = []
    for piece in pieces:
        if piece[0] != "d":
            continue
        if piece[1] == "lbr":
            stack.append(piece)
        elif piece[1] == "rbr":
            if stack:
                opener = stack.pop()
                if "format" in piece[2]:
                    opener[1], opener[2] = "span_open", piece[2]
                    piece[1] = "span_close"
                else:
                    literal(opener)
                    literal(piece)
            else:
                literal(piece)
    for opener in stack:
        literal(opener)

    # Emphasis delimiters and tags share one stack so formatting nests properly.
    opened = []          # [mark, piece]
    def close_mark(mark):
        for position in range(len(opened) - 1, -1, -1):
            if opened[position][0] == mark:
                for _, stray in opened[position + 1:]:
                    literal(stray)
                opener = opened[position][1]
                del opened[position:]
                return opener
        return None

    for piece in pieces:
        if piece[0] != "d" or piece[1] in ("span_open", "span_close"):
            continue
        kind, info = piece[1], piece[2]
        if kind == "tag":
            if info["close"]:
                if close_mark(info["mark"]) is not None:
                    piece[1] = "close"
                    piece[2] = {"marks": [info["mark"]], "raw": info["raw"]}
                else:
                    literal(piece)
            else:
                opened.append([info["mark"], piece])
                piece[1] = "open"
                piece[2] = {"marks": [info["mark"]], "raw": info["raw"]}
            continue
        if kind == "pair":
            mark = info["mark"]
            if info["close"] and any(entry[0] == mark for entry in opened):
                close_mark(mark)
                piece[1], piece[2] = "close", {"marks": [mark], "raw": info["raw"]}
            elif info["open"]:
                opened.append([mark, piece])
                piece[1], piece[2] = "open", {"marks": [mark], "raw": info["raw"]}
            else:
                literal(piece)
            continue
        # star runs
        count = info["n"]
        wanted = {1: [ITALIC], 2: [BOLD], 3: [BOLD, ITALIC]}[count]
        open_marks = [entry[0] for entry in opened]
        if info["close"] and all(mark in open_marks for mark in wanted):
            for mark in reversed(sorted(wanted, key=lambda m: open_marks.index(m))):
                close_mark(mark)
            piece[1], piece[2] = "close", {"marks": wanted, "raw": info["raw"]}
        elif info["open"]:
            for mark in wanted:
                opened.append([mark, piece])
            piece[1], piece[2] = "open", {"marks": wanted, "raw": info["raw"]}
        else:
            literal(piece)
    for _, stray in opened:
        literal(stray)

    atoms = []
    active = []
    spans = []
    for piece in pieces:
        kind = piece[0]
        if kind in ("c", "lit"):
            shape, style = spans[-1] if spans else (None, None)
            for char in piece[1]:
                atoms.append(Atom("c", char, frozenset(active), shape, style=style))
        elif kind == "t":
            atoms.append(Atom("t", piece[1], frozenset(), None, piece[2]))
        elif kind == "d":
            if piece[1] == "open":
                active.extend(piece[2]["marks"])
            elif piece[1] == "close":
                for mark in piece[2]["marks"]:
                    if mark in active:
                        active.reverse()
                        active.remove(mark)
                        active.reverse()
            elif piece[1] == "span_open":
                spans.append(piece[2]["format"])
            elif piece[1] == "span_close":
                if spans:
                    spans.pop()
    return atoms


def plain_text(atoms):
    return "".join(atom.value if atom.kind == "c" else "" for atom in atoms)


# ----------------------------------------------------------------- shapes
class ShapeBook:
    """Character shapes of a document: flags, names and the marks a run shows inline."""

    def __init__(self, root):
        self.root = root
        self.shapes = {shape.get("Id"): shape for shape in
                       root.findall("HEAD/MAPPINGTABLE/CHARSHAPELIST/CHARSHAPE")}
        self.faces = {}
        faces = root.find("HEAD/MAPPINGTABLE/FACENAMELIST")
        if faces is not None:
            for group in faces.findall("FONTFACE"):
                self.faces[group.get("Lang")] = {font.get("Id"): font.get("Name", "") for font in group.findall("FONT")}
        self._marks = {}
        self._core = {}

    def flags(self, shape_id):
        shape = self.shapes.get(shape_id)
        if shape is None:
            return frozenset()
        found = set()
        for child in shape:
            mark = SHAPE_FLAGS.get(child.tag)
            if mark is None:
                continue
            if child.tag in ("UNDERLINE", "STRIKEOUT") and child.get("Type", "Bottom") in ("None", "none"):
                continue
            found.add(mark)
        return frozenset(found)

    def core(self, shape_id):
        """A signature of the shape without the flag elements."""
        if shape_id not in self._core:
            shape = self.shapes.get(shape_id)
            if shape is None:
                self._core[shape_id] = ("missing", shape_id)
            else:
                attributes = tuple(sorted((k, v) for k, v in shape.attrib.items() if k != "Id"))
                children = tuple(
                    (child.tag, tuple(sorted(child.attrib.items())))
                    for child in shape if child.tag not in SHAPE_FLAGS)
                self._core[shape_id] = (attributes, children)
        return self._core[shape_id]

    def marks(self, shape_id, base_id):
        """(marks, cls) for a run of shape_id inside a paragraph whose own shape is base_id."""
        key = (shape_id, base_id)
        if key not in self._marks:
            if shape_id == base_id:
                result = (frozenset(), None)
            else:
                own, base = self.flags(shape_id), self.flags(base_id)
                if base <= own and self.core(shape_id) == self.core(base_id) and self._flag_detail_same(shape_id, base_id):
                    result = (own - base, None)
                else:
                    result = (frozenset(), f"c{shape_id}")
            self._marks[key] = result
        return self._marks[key]

    def _flag_detail_same(self, shape_id, base_id):
        """Flags the base also has must be identical (same underline type and colour)."""
        own = {child.tag: child.attrib for child in self.shapes.get(shape_id, []) if child.tag in SHAPE_FLAGS}
        base = {child.tag: child.attrib for child in self.shapes.get(base_id, []) if child.tag in SHAPE_FLAGS}
        return all(own.get(tag) == attrib for tag, attrib in base.items())

    def visible_border(self, fill_id):
        if not hasattr(self, "_fills"):
            self._fills = {fill.get("Id"): fill for fill in
                           self.root.findall("HEAD/MAPPINGTABLE/BORDERFILLLIST/BORDERFILL")}
        fill = self._fills.get(fill_id)
        if fill is None:
            return False
        for side in ("LEFTBORDER", "RIGHTBORDER", "TOPBORDER", "BOTTOMBORDER"):
            border = fill.find(side)
            if border is not None and border.get("Type", "None") != "None":
                return True
        return False

    def describe(self, shape_id):
        shape = self.shapes.get(shape_id)
        if shape is None:
            return "(없음)"
        parts = []
        font_ids = shape.find("FONTID")
        if font_ids is not None:
            name = self.faces.get("Hangul", {}).get(font_ids.get("Hangul"))
            if name:
                parts.append(name)
        try:
            parts.append(f"{int(shape.get('Height', '1000')) / 100:g}pt")
        except ValueError:
            pass
        names = {BOLD: "굵게", ITALIC: "기울임", UNDER: "밑줄", STRIKE: "취소선", SUP: "위첨자", SUB: "아래첨자"}
        parts.extend(names[mark] for mark in MARK_ORDER if mark in self.flags(shape_id) and mark in names)
        color = color_hex(shape.get("TextColor"))
        if color and color != "#000000":
            parts.append(f"글자색 {color}")
        shade = color_hex(shape.get("ShadeColor"))
        if shade and shade not in ("#FFFFFF",):
            parts.append(f"배경 {shade}")
        ratio = shape.find("RATIO")
        if ratio is not None and ratio.get("Hangul", "100") != "100":
            parts.append(f"장평 {ratio.get('Hangul')}%")
        spacing = shape.find("CHARSPACING")
        if spacing is not None and spacing.get("Hangul", "0") != "0":
            parts.append(f"자간 {spacing.get('Hangul')}%")
        if self.visible_border(shape.get("BorderFillId", "0")):
            parts.append("글자 테두리")
        return " ".join(parts)


def color_hex(value):
    """Hancom colours are stored as 0x00BBGGRR integers; None for 'no colour'."""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    if number < 0 or number >= 0xFF000000:
        return None
    red, green, blue = number & 0xFF, (number >> 8) & 0xFF, (number >> 16) & 0xFF
    return f"#{red:02X}{green:02X}{blue:02X}"


# ----------------------------------------------------------------- paragraph items
@dataclass
class Item:
    """One piece of a native paragraph in document order.

    kind: "char" (a character of a CHAR, including tab and wide spaces), "token" (an
    object or break shown as ⟦…⟧), "hidden" (a zero-width control kept in place) or
    "block" (an object written as its own block after the paragraph; zero-width inline).
    """
    kind: str
    shape: str
    char: str = ""
    style: str = None          # CHAR Style attribute (character style)
    mark: object = None        # MARKPENBEGIN element active over this character
    element: object = None     # control or special element
    level: str = "text"        # "text": a TEXT child, "char": a CHAR child
    label: str = None
    block: str = None          # block kind for "block" items


def dominant_shape(paragraph):
    lengths = Counter()
    for run in paragraph.findall("TEXT"):
        count = 0
        for char in run.findall("CHAR"):
            count += len((char.text or "").strip(WHITESPACE))
            for child in char:
                count += len((child.tail or "").strip(WHITESPACE))
        lengths[run.get("CharShape", "0")] += count
    if lengths and max(lengths.values()):
        return max(lengths.items(), key=lambda item: item[1])[0]
    runs = paragraph.findall("TEXT")
    return runs[-1].get("CharShape", "0") if runs else "0"


def has_text_frame(element):
    """A drawing object that holds paragraphs (글상자), or a group holding one."""
    if element.tag == "CONTAINER":
        return any(child.tag in SHAPES and has_text_frame(child) for child in element)
    return element.find("DRAWINGOBJECT/DRAWTEXT/PARALIST") is not None


def owned_paralist(element):
    """The paragraph list an element holds directly (note, header, master page, text box, cell)."""
    if element.tag in SHAPES:
        return element.find("DRAWINGOBJECT/DRAWTEXT/PARALIST")
    return element.find("PARALIST")


class Labels:
    """TR ids for document elements plus synthetic ids for page furniture and notes."""

    def __init__(self, document):
        self.document = document
        self.of = dict(document.labels)
        self.element = dict(document.ids)
        counters = Counter()
        for element in document.body.iter():
            prefix = None
            if element.tag in FURNITURE:
                prefix = "H"
            elif element.tag == "MASTERPAGE":
                prefix = "M"
            elif element.tag in NOTES:
                prefix = "F"
            if prefix:
                counters[prefix] += 1
                label = f"{prefix}{counters[prefix]:04d}"
                self.of[element] = label
                self.element[label] = element


def paragraph_items(document, paragraph, labels=None):
    """The paragraph's content as Items, in document order."""
    labels = labels or Labels(document)
    items = []
    highlighter = None
    for run in paragraph.findall("TEXT"):
        shape = run.get("CharShape", "0")
        for node in run:
            if node.tag == "CHAR":
                style = node.get("Style")
                for char in node.text or "":
                    items.append(Item("char", shape, char, style, highlighter))
                for child in node:
                    tag = child.tag
                    if tag in CHAR_SPECIALS:
                        items.append(Item("char", shape, CHAR_SPECIALS[tag], style, highlighter, child, "char"))
                    elif tag == "LINEBREAK":
                        items.append(Item("token", shape, style=style, element=child, level="char", label="줄바꿈"))
                    elif tag == "MARKPENBEGIN":
                        highlighter = child
                    elif tag == "MARKPENEND":
                        highlighter = None
                    else:
                        items.append(Item("hidden", shape, style=style, element=child, level="char"))
                    for char in child.tail or "":
                        items.append(Item("char", shape, char, style, highlighter))
                continue
            items.append(control_item(document, node, shape, labels))
    return items


def control_item(document, node, shape, labels):
    tag = node.tag
    label = labels.of.get(node)
    if tag == "TABLE":
        return Item("block", shape, element=node, block="table", label=label)
    if tag == "PICTURE":
        comment = (node.findtext("SHAPEOBJECT/SHAPECOMMENT") or "").strip()
        text = f"그림 {label}" + (f": {comment}" if comment and len(comment) <= 40 else "")
        return Item("token", shape, element=node, label=text)
    if tag == "EQUATION":
        script = " ".join((node.findtext("SCRIPT") or "").split())
        text = f"수식 {label}" + (f": {script[:80]}" if script else "")
        return Item("token", shape, element=node, label=text)
    if tag in SHAPES:
        if has_text_frame(node):
            return Item("block", shape, element=node, block="textbox", label=label)
        return Item("token", shape, element=node, label=f"도형 {label}")
    if tag == "AUTONUM":
        return Item("token", shape, element=node, label="쪽번호" if node.get("NumberType") == "Page" else "번호")
    if tag in NOTES:
        return Item("token", shape, element=node, label=f"{NOTES[tag]} {labels.of.get(node)}", block="note")
    if tag in FURNITURE:
        return Item("block", shape, element=node, block="furniture", label=labels.of.get(node))
    if tag == "COMPOSE":
        text = (node.text or "").strip()
        return Item("token", shape, element=node, label=f"겹침: {text}")
    return Item("hidden", shape, element=node)


def items_to_atoms(items, book, base, *, exact=False):
    """Visible atoms of a paragraph, and for each atom the index of its Item."""
    atoms, owners = [], []
    for index, item in enumerate(items):
        if item.kind == "char":
            style = f"s{item.style}" if exact and item.style is not None else None
            if exact:
                cls = f"c{item.shape}" if item.shape != base or style else None
                marks = frozenset()
            else:
                marks, cls = book.marks(item.shape, base)
            if item.mark is not None:
                marks = marks | {HILITE}
            atoms.append(Atom("c", item.char, frozenset(marks), cls, style=style))
            owners.append(index)
        elif item.kind == "token":
            key = token_key(item.label)
            atoms.append(Atom("t", key, frozenset(), None, item.label))
            owners.append(index)
    return atoms, owners


def heading_level(document, paragraph, cache):
    shape_id = paragraph.get("ParaShape", "0")
    if shape_id not in cache:
        shape = document.root.find(f"HEAD/MAPPINGTABLE/PARASHAPELIST/PARASHAPE[@Id='{shape_id}']")
        kind, level = ("None", 0)
        if shape is not None:
            kind = shape.get("HeadingType", "None")
            try:
                level = int(shape.get("Level", "0"))
            except ValueError:
                level = 0
        cache[shape_id] = (kind, level)
    return cache[shape_id]


def escape_line_start(text):
    if text.startswith(("#", ":::", "|", "<table", "![", "<!--", "{#", "{+")):
        return "\\" + text
    return text


# ----------------------------------------------------------------- exporter
class ManuscriptWriter:
    def __init__(self, document, project_id="", source_name="", exemplars=None):
        self.document = document
        self.project_id = project_id
        self.source_name = source_name
        self.exemplars = list(exemplars or [])
        self.book = ShapeBook(document.root)
        self.labels = Labels(document)
        self.used_classes = Counter()
        self.heading_cache = {}
        self.furniture = []
        self.stats = Counter()

    # -- public
    def write(self):
        from .tr_formatting import markdown_reference

        body = []
        sections = self.document.body.findall("SECTION")
        for number, section in enumerate(sections, 1):
            if len(sections) > 1:
                body.append(f"<!-- 구역 {self.labels.of.get(section, number)} -->")
            body.extend(self.container(section, 0))
        lines = self.header()
        lines.extend(body)
        if self.furniture:
            lines.append(f"{FURNITURE_MARK}(머리말·꼬리말·바탕쪽). 고칠 때만 손대세요 ===== -->")
            lines.extend(self.furniture)
        lines.append(markdown_reference(self.document, self.book))
        lines.append("```tr-edit\n[]\n```")
        lines.append(END_MARK)
        return "\n\n".join(lines) + "\n"

    def header(self):
        guide = [
            f"{HEAD_MARK} {VERSION}판 · 프로젝트 {self.project_id} · 원본 {self.source_name}",
            "이 파일은 한글 문서를 Markdown으로 옮긴 원고입니다. 같은 형식으로 돌려주면 TR이 원본의 지정된 위치에 변경 사항을 적용합니다.",
            "1. 빈 줄로 나뉜 한 덩어리가 한글 문단 하나입니다. 글은 자유롭게 고치세요.",
            "2. 줄 끝의 {#P0012} 같은 표지는 원본 서식을 찾는 열쇠입니다. 고친 문단에도 그대로 두고, 지우거나 바꾸지 마세요.",
            "3. 새 문단을 넣을 때는 모양이 같아야 할 문단의 표지를 + 로 바꿔 {+P0012}처럼 붙이세요. 표지 없이 쓰면 앞 문단 모양을 따릅니다.",
            "4. 문단을 지우려면 그 문단을 표지째 지우세요. 맨 끝의 「TR 원고 끝」 줄은 꼭 남기세요(없으면 TR은 빠진 문단을 지우지 않고 남깁니다).",
            "5. [글]{.c12 .s8}의 c12는 실제 글자 모양, s8은 한글에서 이름을 붙인 글자 스타일입니다. 기본 글자 모양과 문단 스타일은 아래 「한글 서식 참조」에 있습니다. 문구만 바꿀 때는 대괄호 안을 고치세요. [글]{.s8}은 s8의 기본 글자 모양을 적용합니다. **굵게**, *기울임*, <u>밑줄</u>, ~~취소선~~, ==형광펜==, <sup>위첨자</sup>, <sub>아래첨자</sub>로 꾸밀 수 있습니다. 문자 그대로의 * 는 \\* 로 씁니다.",
            "6. ⟦그림 I0003⟧ 같은 ⟦ ⟧ 표시는 그림·도형·쪽 번호 같은 개체 자리입니다. 옮기거나 지울 수 있고, 지우면 개체도 지워집니다. 새 그림은 ![설명](파일명.png) 한 줄로 쓰고 그림 파일을 TR 창에 함께 놓으세요.",
            "7. | 칸 | 표는 칸 글을 고치고 행을 더하거나 뺄 수 있습니다. 칸 안의 문단은 <br>로 나눕니다. ::: 상자 … ::: 는 테두리 상자(<보기> 등), ::: 표 / :::: 칸 은 큰 틀 표, ::: 글상자 는 글상자입니다. 여는 줄과 닫는 ::: 줄은 그대로 두세요.",
            "8. 쪽이나 단을 나누려면 문단 바로 위에 ⟦쪽 나눔⟧ 또는 ⟦단 나눔⟧ 한 줄을 둡니다.",
            "9. 돌려줄 때는 이 안내를 포함한 원고 전체를 .md 파일(예: 원고_수정.md)로 주세요. 파일을 만들 수 없으면 원고 전체를 ```markdown 코드 블록 하나로 보여 주세요. 고치지 않은 부분도 줄이거나 생략하지 마세요.",
            "10. 한글에서 이름을 붙인 스타일, 글꼴·크기, 문단 모양, 메모를 바꿀 때는 맨 아래 tr-edit 배열에 필요한 명령만 쓰세요. 사용 가능한 명령과 예시는 「한글 서식 참조」에 있습니다. 참조 정보는 그대로 두세요.",
        ]
        if self.exemplars:
            guide.append("11. 새로 넣는 문단·상자·표의 모양은 아래 견본 표지로 고를 수 있습니다. 표지 없이 쓰면 바로 앞뒤 문단 모양을 따릅니다.")
            guide.extend(line.replace("-->", "->") for line in self.exemplars)
        return ["\n".join(guide) + "\n-->"]

    # -- containers
    def container(self, parent, depth, *, in_furniture=False):
        lines = []
        for child in parent:
            if child.tag == "P":
                lines.extend(self.paragraph(child, depth, in_furniture=in_furniture))
            elif child.tag == "PARALIST":
                lines.extend(self.container(child, depth, in_furniture=in_furniture))
        return lines

    def paragraph_line(self, paragraph, items):
        base = dominant_shape(paragraph)
        atoms, _ = items_to_atoms(items, self.book, base, exact=True)
        for atom in atoms:
            if atom.cls:
                self.used_classes[atom.cls] += 1
        text = serialize_inline(atoms)
        kind, level = heading_level(self.document, paragraph, self.heading_cache)
        prefix = ""
        if kind == "Outline":
            prefix = "#" * min(6, level + 1) + " "
        elif kind == "Number":
            prefix = "⟦번호⟧ "
        elif kind == "Bullet":
            prefix = "⟦글머리표⟧ "
        if not prefix:
            text = escape_line_start(text)
        return prefix + text, atoms

    def paragraph(self, paragraph, depth, *, in_furniture=False):
        label = self.labels.of.get(paragraph, "")
        items = paragraph_items(self.document, paragraph, self.labels)
        text, atoms = self.paragraph_line(paragraph, items)
        blocks = [item for item in items if item.kind == "block" or item.block == "note"]
        block_items = [item for item in items if item.kind == "block"]
        shown_blocks = [item for item in block_items if item.block in ("table", "textbox")]
        show_line = bool(atoms) or not block_items
        lines = []
        if show_line or shown_blocks:
            if paragraph.get("PageBreak") == "true":
                lines.append(PAGE_BREAK)
            if paragraph.get("ColumnBreak") == "true":
                lines.append(COLUMN_BREAK)
        if show_line:
            lines.append(f"{text} {{#{label}}}" if text else f"{{#{label}}}")
            self.stats["paragraphs"] += 1
        for item in blocks:
            element = item.element
            if item.block == "table":
                lines.extend(self.table(element, depth, in_furniture=in_furniture))
            elif item.block == "textbox":
                lines.extend(self.textbox(element, depth, in_furniture=in_furniture))
            elif item.block == "note":
                inner = self.container_of(element, depth + 1, in_furniture=in_furniture)
                lines.append(self.div(depth, f"{NOTES[element.tag]} {{#{self.labels.of.get(element)}}}", inner))
            elif item.block == "furniture":
                inner = self.container_of(element, 1, in_furniture=True)
                self.furniture.append(self.div(0, f"{FURNITURE[element.tag]} {{#{self.labels.of.get(element)}}}", inner))
        # Master pages live in the section definition.
        for secdef in paragraph.findall("TEXT/SECDEF"):
            for master in secdef.findall("MASTERPAGE"):
                inner = self.container_of(master, 1, in_furniture=True)
                which = {"Both": "모든 쪽", "Even": "짝수 쪽", "Odd": "홀수 쪽"}.get(master.get("Type"), master.get("Type", ""))
                self.furniture.append(self.div(0, f"바탕쪽 {which} {{#{self.labels.of.get(master)}}}", inner))
        return lines

    def container_of(self, element, depth, *, in_furniture=False):
        paralist = owned_paralist(element)
        return self.container(paralist, depth, in_furniture=in_furniture) if paralist is not None else []

    @staticmethod
    def div(depth, label, inner):
        fence = ":" * (3 + depth)
        if not inner:
            return f"{fence} {label}\n{fence}"
        return f"{fence} {label}\n\n" + "\n\n".join(inner) + f"\n\n{fence}"

    def textbox(self, element, depth, *, in_furniture=False):
        if element.tag == "CONTAINER":
            lines = []
            for child in element:
                if child.tag in SHAPES and has_text_frame(child):
                    lines.extend(self.textbox(child, depth, in_furniture=in_furniture))
            return lines
        label = self.labels.of.get(element, "")
        inner = self.container_of(element, depth + 1, in_furniture=in_furniture)
        self.stats["textboxes"] += 1
        return [self.div(depth, f"글상자 {{#{label}}}", inner)]

    # -- tables
    def table(self, table, depth, *, in_furniture=False):
        label = self.labels.of.get(table, "")
        cells = [cell for row in table.findall("ROW") for cell in row.findall("CELL")]
        rows = int(table.get("RowCount", "0") or 0)
        cols = int(table.get("ColCount", "0") or 0)
        self.stats["tables"] += 1
        if rows == 1 and cols == 1 and len(cells) == 1:
            inner = self.container(cells[0].find("PARALIST"), depth + 1, in_furniture=in_furniture) \
                if cells[0].find("PARALIST") is not None else []
            return [self.div(depth, f"상자 {{#{label}}}", inner)]
        mode = table_mode(self.document, table)
        if mode == "frame":
            parts = []
            for cell in cells:
                r, c = int(cell.get("RowAddr", "0")) + 1, int(cell.get("ColAddr", "0")) + 1
                inner = self.container(cell.find("PARALIST"), depth + 2, in_furniture=in_furniture) \
                    if cell.find("PARALIST") is not None else []
                parts.append(self.div(depth + 1, f"칸 {r},{c}", inner))
            fence = ":" * (3 + depth)
            return [f"{fence} 표 {{#{label}}}\n\n" + "\n\n".join(parts) + f"\n\n{fence}"]
        grid = []
        for row in table.findall("ROW"):
            line = []
            for cell in row.findall("CELL"):
                line.append({
                    "row": int(cell.get("RowAddr", "0")), "col": int(cell.get("ColAddr", "0")),
                    "rowspan": int(cell.get("RowSpan", "1") or 1), "colspan": int(cell.get("ColSpan", "1") or 1),
                    "text": self.cell_text(cell, mode),
                })
            grid.append(line)
        if mode == "pipe":
            return [f"{{#{label}}}\n" + pipe_table(grid)]
        return [html_table(grid, label)]

    def cell_text(self, cell, mode):
        paralist = cell.find("PARALIST")
        if paralist is None:
            return ""
        texts = []
        for paragraph in paralist.findall("P"):
            items = paragraph_items(self.document, paragraph, self.labels)
            base = dominant_shape(paragraph)
            atoms, _ = items_to_atoms(items, self.book, base, exact=True)
            for atom in atoms:
                if atom.cls:
                    self.used_classes[atom.cls] += 1
            texts.append(serialize_inline(atoms, in_table=True))
        return "<br>".join(texts)


def table_mode(document, table):
    """pipe (plain grid), html (merged cells) or frame (cells holding blocks or long text)."""
    merged = False
    for row in table.findall("ROW"):
        for cell in row.findall("CELL"):
            if cell.get("RowSpan", "1") != "1" or cell.get("ColSpan", "1") != "1":
                merged = True
            paralist = cell.find("PARALIST")
            if paralist is None:
                continue
            paragraphs = paralist.findall("P")
            if len(paragraphs) > 4:
                return "frame"
            length = 0
            for paragraph in paragraphs:
                for run in paragraph.findall("TEXT"):
                    for node in run:
                        if node.tag == "CHAR":
                            length += len("".join(node.itertext()))
                        elif node.tag in ("TABLE",) or node.tag in SHAPES and has_text_frame(node) \
                                or node.tag in FURNITURE or node.tag in NOTES:
                            return "frame"
                if paragraph.get("PageBreak") == "true" or paragraph.get("ColumnBreak") == "true":
                    return "frame"
            if length > 300:
                return "frame"
    return "html" if merged else "pipe"


def pipe_table(grid):
    columns = max((cell["col"] + cell["colspan"] for row in grid for cell in row), default=1)
    lines = []
    for number, row in enumerate(grid):
        texts = [""] * columns
        for cell in row:
            texts[cell["col"]] = cell["text"]
        lines.append("| " + " | ".join(texts) + " |")
        if number == 0:
            lines.append("|" + " --- |" * columns)
    return "\n".join(lines)


def html_table(grid, label):
    lines = [f'<table id="{label}">']
    for row in grid:
        cells = []
        for cell in row:
            attributes = ""
            if cell["rowspan"] > 1:
                attributes += f' rowspan="{cell["rowspan"]}"'
            if cell["colspan"] > 1:
                attributes += f' colspan="{cell["colspan"]}"'
            cells.append(f"<td{attributes}>{cell['text']}</td>")
        lines.append("<tr>" + "".join(cells) + "</tr>")
    lines.append("</table>")
    return "\n".join(lines)


def export_manuscript(document, project_id="", source_name="", exemplars=None):
    writer = ManuscriptWriter(document, project_id, source_name, exemplars)
    return writer.write(), writer


# ----------------------------------------------------------------- parser
@dataclass
class Node:
    kind: str                      # para, table, div, image
    anchor: tuple = None           # ("#", "P0012") / ("+", "P0012") / None
    text: str = ""                 # para: inline markdown
    heading: int = 0
    prefix: str = ""               # ⟦번호⟧ / ⟦글머리표⟧
    page_break: bool = False
    column_break: bool = False
    label: str = ""                # div label (상자, 표, 칸 1,2, 글상자, 머리말 …)
    children: list = field(default_factory=list)
    rows: list = None              # table: list of rows of cell dicts
    mode: str = ""                 # table: pipe / html
    line: int = 0
    alt: str = ""                  # image
    path: str = ""                 # image

    @property
    def ident(self):
        return self.anchor[1] if self.anchor else None


DIV_LABEL = re.compile(r"^(.*?)\s*(\{\s*([#+])\s*([A-Z]\d{4}|N[0-9A-Za-z_]{1,24})\s*\})?\s*$")


class ManuscriptError(ValueError):
    pass


def strip_fences(text):
    """Remove a surrounding ```markdown code fence an AI may have added."""
    lines = text.splitlines()
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    if len(lines) >= 2 and re.match(r"^```+\s*(markdown|md)?\s*$", lines[0].strip(), re.I) \
            and re.match(r"^```+\s*$", lines[-1].strip()):
        lines = lines[1:-1]
    return "\n".join(lines)


def parse_manuscript(text):
    """Parse a TR manuscript into a tree of Nodes. Returns (root Node, info dict)."""
    text = strip_fences(text.replace("\r\n", "\n").replace("\r", "\n").lstrip("﻿"))
    lines = text.split("\n")
    last_content_line = text.rstrip().count("\n") + 1
    info = {"complete": False, "project_id": None, "version": None, "furniture_at": None, "format_edits": []}
    root = Node("div", label="문서")
    stack = [root]
    pending = {"page": False, "column": False, "table_anchor": None}
    paragraph_lines = []
    paragraph_start = 0

    def flush():
        nonlocal paragraph_lines
        if not paragraph_lines:
            return
        joined = " ".join(line.strip(" ") if index else line.rstrip(" ")
                          for index, line in enumerate(paragraph_lines))
        add_paragraph(joined, paragraph_start)
        paragraph_lines = []

    def add_paragraph(line, number):
        anchor = None
        match = ANCHOR.search(line)
        if match:
            anchor = (match.group(1), match.group(2))
            line = line[:match.start()]
            if line.endswith((" ", "\t")) and match.group(0)[:1] in " \t":
                pass
        node = Node("para", anchor=anchor, line=number)
        heading = HEADING.match(line)
        if heading:
            node.heading = len(heading.group(1))
            line = heading.group(2)
        for token in ("⟦번호⟧ ", "⟦글머리표⟧ "):
            if line.startswith(token):
                node.prefix = token.strip()
                line = line[len(token):]
                break
        if line.startswith((r"\#", r"\:::", r"\|", r"\![", r"\<!--")):
            line = line[1:]
        node.text = line
        node.page_break, node.column_break = pending["page"], pending["column"]
        pending["page"] = pending["column"] = False
        stack[-1].children.append(node)

    index = 0
    in_comment = False
    found_edits = False
    while index < len(lines):
        raw = lines[index]
        stripped = raw.strip()
        number = index + 1
        if in_comment:
            if "-->" in raw:
                in_comment = False
            index += 1
            continue
        if stripped.startswith("<!--"):
            flush()
            if stripped.startswith(HEAD_MARK):
                match = re.search(r"프로젝트\s+([0-9a-fA-F-]{8,})", stripped)
                if match:
                    info["project_id"] = match.group(1)
                version = re.search(r"(\d+)판", stripped)
                if version:
                    info["version"] = int(version.group(1))
            if stripped == END_MARK and number == last_content_line:
                info["complete"] = True
            if stripped.startswith(FURNITURE_MARK[:10]):
                info["furniture_at"] = number
            if "-->" not in stripped[4:]:
                in_comment = True
            index += 1
            continue
        if stripped in ("```tr-reference", "```tr-edit"):
            flush()
            end = next((offset for offset in range(index + 1, len(lines))
                        if lines[offset].strip() == "```"), None)
            if end is None:
                raise ManuscriptError(f"{number}번째 줄: {stripped[3:]} 블록을 ``` 줄로 닫아 주세요.")
            if stripped == "```tr-edit":
                from .tr_formatting import parse_format_edits

                if found_edits or len(stack) != 1:
                    raise ManuscriptError(f"{number}번째 줄: tr-edit 블록은 원고 맨 아래에 한 번만 쓰세요.")
                info["format_edits"] = parse_format_edits("\n".join(lines[index + 1:end]), number)
                found_edits = True
            index = end + 1
            continue
        if not stripped:
            flush()
            index += 1
            continue
        if stripped in (PAGE_BREAK, COLUMN_BREAK):
            flush()
            pending["page" if stripped == PAGE_BREAK else "column"] = True
            index += 1
            continue
        fence = FENCE.match(stripped)
        if fence:
            flush()
            label = fence.group(2)
            if not label:
                if len(stack) > 1:
                    stack.pop()
                index += 1
                continue
            match = DIV_LABEL.match(label)
            node = Node("div", label=match.group(1).strip(), line=number)
            if match.group(3):
                node.anchor = (match.group(3), match.group(4))
            node.page_break, node.column_break = pending["page"], pending["column"]
            pending["page"] = pending["column"] = False
            stack[-1].children.append(node)
            stack.append(node)
            index += 1
            continue
        if stripped.startswith("|"):
            flush()
            block = []
            while index < len(lines) and lines[index].strip().startswith("|"):
                block.append(lines[index].strip())
                index += 1
            node = Node("table", mode="pipe", rows=parse_pipe(block), line=number,
                        anchor=pending["table_anchor"])
            pending["table_anchor"] = None
            node.page_break, node.column_break = pending["page"], pending["column"]
            pending["page"] = pending["column"] = False
            stack[-1].children.append(node)
            continue
        if stripped.lower().startswith("<table"):
            flush()
            block = []
            depth = 0
            while index < len(lines):
                current = lines[index]
                depth += len(re.findall(r"<table\b", current, re.I)) - len(re.findall(r"</table\s*>", current, re.I))
                block.append(current)
                index += 1
                if depth <= 0:
                    break
            html = "\n".join(block)
            match = re.match(r"\s*<table[^>]*\bid\s*=\s*[\"']?([+#]?)([A-Z]\d{4}|N[0-9A-Za-z_]{1,24})", html, re.I)
            anchor = None
            if match:
                anchor = ("+" if match.group(1) == "+" else "#", match.group(2))
            elif pending["table_anchor"]:
                anchor = pending["table_anchor"]
            pending["table_anchor"] = None
            node = Node("table", mode="html", rows=parse_html_table(html), line=number, anchor=anchor)
            node.page_break, node.column_break = pending["page"], pending["column"]
            pending["page"] = pending["column"] = False
            stack[-1].children.append(node)
            continue
        image = IMAGE_LINE.match(stripped)
        if image and not paragraph_lines:
            node = Node("image", alt=image.group(1), path=image.group(2), line=number)
            if image.group(3):
                node.anchor = (image.group(3), image.group(4))
            stack[-1].children.append(node)
            index += 1
            continue
        anchor_only = re.fullmatch(r"\{\s*([#+])\s*(T\d{4})\s*\}", stripped)
        if anchor_only and not paragraph_lines:
            pending["table_anchor"] = (anchor_only.group(1), anchor_only.group(2))
            index += 1
            continue
        if not paragraph_lines:
            paragraph_start = number
        paragraph_lines.append(raw.rstrip("\n"))
        if ANCHOR.search(raw):
            flush()
        index += 1
    flush()
    return root, info


def split_pipe_row(line):
    cells, current, index = [], [], 0
    line = line.strip()
    if line.startswith("|"):
        line = line[1:]
    if line.endswith("|") and not line.endswith("\\|"):
        line = line[:-1]
    while index < len(line):
        char = line[index]
        if char == "\\" and index + 1 < len(line):
            current.append(line[index:index + 2])
            index += 2
            continue
        if char == "|":
            cells.append("".join(current))
            current = []
        else:
            current.append(char)
        index += 1
    cells.append("".join(current))
    return [cell.strip(" ") for cell in cells]


def parse_pipe(block):
    rows = []
    for number, line in enumerate(block):
        cells = split_pipe_row(line)
        if number == 1 and all(re.fullmatch(r"\s*:?-{3,}:?\s*", cell or "") for cell in cells):
            continue
        rows.append([{"text": cell, "rowspan": 1, "colspan": 1} for cell in cells])
    return rows


HTML_PART = re.compile(r"<(/?)(table|tr|td|th|tbody|thead|tfoot)\b([^>]*)>", re.I)


def parse_html_table(html):
    rows = []
    row = None
    cell = None
    position = 0
    depth = 0
    for match in HTML_PART.finditer(html):
        closing, tag, attributes = match.group(1) == "/", match.group(2).lower(), match.group(3)
        if cell is not None:
            cell["text"] += html[position:match.start()]
        position = match.end()
        if tag == "table":
            depth += -1 if closing else 1
            continue
        if depth != 1:
            continue
        if tag == "tr":
            if closing:
                row = None
            else:
                row = []
                rows.append(row)
        elif tag in ("td", "th"):
            if closing:
                cell = None
            else:
                if row is None:
                    row = []
                    rows.append(row)
                spans = {key.lower(): int(value) for key, value in
                         re.findall(r"(rowspan|colspan)\s*=\s*[\"']?(\d+)", attributes, re.I)}
                cell = {"text": "", "rowspan": spans.get("rowspan", 1), "colspan": spans.get("colspan", 1)}
                row.append(cell)
    for line in rows:
        for item in line:
            item["text"] = " ".join(part.strip() for part in item["text"].split("\n")).strip()
    return rows


def cell_paragraphs(text):
    """Split a table cell's markdown into paragraph strings at <br>."""
    return re.split(r"<br\s*/?>", text, flags=re.I) if text else [""]


def grid_of(rows):
    """Place parsed table cells on a grid: [(row, col, rowspan, colspan, text)]."""
    taken = set()
    placed = []
    for r, row in enumerate(rows):
        c = 0
        for cell in row:
            while (r, c) in taken:
                c += 1
            rowspan, colspan = max(1, cell.get("rowspan", 1)), max(1, cell.get("colspan", 1))
            for dr in range(rowspan):
                for dc in range(colspan):
                    taken.add((r + dr, c + dc))
            placed.append((r, c, rowspan, colspan, cell["text"]))
            c += colspan
    return placed


def walk_nodes(node):
    yield node
    for child in node.children:
        yield from walk_nodes(child)

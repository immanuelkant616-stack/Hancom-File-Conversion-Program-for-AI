"""Edit operations behind TR 원고 (tr_md): text rewrites that keep runs, clones of
exemplar paragraphs and tables, block moves and table row rebuilds on HWPML.

set_text       rewrite a paragraph from TR inline Markdown. Untouched characters keep
               their exact character shape, style and highlighter; objects shown as ⟦…⟧
               tokens move with the text; hidden controls (fields, column settings)
               stay where they were.
add_paragraphs new paragraphs cloned from exemplar paragraphs ("like"), so paragraph
               shape, list marker run and base character shape match the original.
move_block     move a paragraph, or the paragraph that carries a table or text box.
delete_block   delete a paragraph, or an object and its now-empty carrier paragraph.
set_table_rows keep, rewrite, clone and drop table rows (cell text keeps its runs).
add_table      a new table copying an existing table's borders, fills and cell styles.
set_style      give a paragraph another paragraph's paragraph shape and style.
"""

import difflib
from copy import deepcopy
from xml.etree import ElementTree as ET

from . import tr_md
from .tr_md import (Atom, HILITE, ShapeBook, Labels, CHAR_SPECIALS, SPECIAL_TAGS, LIST_MARKER,
                   dominant_shape, items_to_atoms, paragraph_items, parse_inline)


EXACT_OPERATIONS = {"set_text", "add_paragraphs", "set_table_rows", "add_table"}
MD_FIELDS = {
    "set_text": ({"target", "text"}, {"exact"}),
    "add_paragraphs": ({"target", "paragraphs"}, {"position", "ids", "exact"}),
    "move_block": ({"target", "anchor"}, {"position"}),
    "delete_block": ({"target"}, set()),
    "set_table_rows": ({"target", "rows"}, {"exact"}),
    "add_table": ({"target", "like", "cells"}, {"position", "id", "exact"}),
    "set_style": ({"target", "like"}, set()),
}

FLAG_TAGS = {tr_md.BOLD: "BOLD", tr_md.ITALIC: "ITALIC", tr_md.UNDER: "UNDERLINE",
             tr_md.STRIKE: "STRIKEOUT", tr_md.SUP: "SUPERSCRIPT", tr_md.SUB: "SUBSCRIPT"}
FLAG_ATTRIBUTES = {"UNDERLINE": {"Color": "0", "Shape": "Solid", "Type": "Bottom"},
                   "STRIKEOUT": {"Color": "0", "Shape": "Solid", "Type": "Continuous"}}
# Child order of CHARSHAPE in HWPML 2.x.
SHAPE_ORDER = ["FONTID", "RATIO", "CHARSPACING", "RELSIZE", "CHAROFFSET", "ITALIC", "BOLD",
               "UNDERLINE", "STRIKEOUT", "OUTLINE", "SHADOW", "EMBOSS", "ENGRAVE",
               "SUPERSCRIPT", "SUBSCRIPT"]
DEFAULT_HIGHLIGHT = "65535"   # yellow, 0x00BBGGRR
PROTECTED_CONTROLS = {"SECDEF", "COLDEF"}


class Context:
    """Per-document helpers kept across operations (shape book, labels)."""

    def __init__(self, doc):
        self.doc = doc
        self.book = ShapeBook(doc.root)
        self.labels = Labels(doc)

    def refresh_shapes(self):
        self.book = ShapeBook(self.doc.root)


def context(doc):
    ctx = getattr(doc, "_md_context", None)
    if ctx is None:
        ctx = Context(doc)
        doc._md_context = ctx
    return ctx


def apply_md(doc, operation):
    if "exact" in operation and type(operation["exact"]) is not bool:
        raise ValueError("exact는 참 또는 거짓이어야 합니다.")
    HANDLERS[operation["op"]](doc, operation)


# ----------------------------------------------------------------- shapes
def flag_variant(doc, shape_id, add, remove=()):
    """Id of a character shape like shape_id with flags added/removed (dedupes identical shapes)."""
    ctx = context(doc)
    have = ctx.book.flags(shape_id)
    add = {mark for mark in add if mark in FLAG_TAGS and mark not in have}
    remove = {mark for mark in remove if mark in FLAG_TAGS and mark in have}
    if not add and not remove:
        return shape_id
    styles = doc.root.find("HEAD/MAPPINGTABLE/CHARSHAPELIST")
    shapes = styles.findall("CHARSHAPE")
    original = next((shape for shape in shapes if shape.get("Id") == shape_id), None)
    if original is None:
        return shape_id
    clone = deepcopy(original)
    if tr_md.SUP in add:
        remove.add(tr_md.SUB)
    if tr_md.SUB in add:
        remove.add(tr_md.SUP)
    for mark in remove:
        for child in clone.findall(FLAG_TAGS[mark]):
            clone.remove(child)
    for mark in add:
        tag = FLAG_TAGS[mark]
        element = ET.Element(tag, FLAG_ATTRIBUTES.get(tag, {}))
        position = len(clone)
        rank = SHAPE_ORDER.index(tag)
        for index, child in enumerate(clone):
            if child.tag in SHAPE_ORDER and SHAPE_ORDER.index(child.tag) > rank:
                position = index
                break
        clone.insert(position, element)

    def signature(style):
        copy = deepcopy(style)
        copy.attrib.pop("Id", None)
        return ET.tostring(copy)

    wanted = signature(clone)
    for style in shapes:
        if signature(style) == wanted:
            return style.get("Id")
    identifier = str(max((int(style.get("Id", "0")) for style in shapes), default=-1) + 1)
    clone.set("Id", identifier)
    styles.append(clone)
    styles.set("Count", str(len(shapes) + 1))
    ctx.refresh_shapes()
    return identifier


def resolve_shape(doc, atom, base, *, exact=False):
    """Character shape for a new or re-marked atom: its class (or the base) plus its marks."""
    ctx = context(doc)
    start = base
    style = None
    if atom.style:
        from .tr_formatting import named_style

        style = named_style(doc, atom.style, "Char")
        start = style.get("CharShape", "0")
    if atom.cls:
        if atom.cls[1:] in ctx.book.shapes:
            start = atom.cls[1:]
        elif exact or atom.style:
            raise ValueError(f"원본에 {atom.cls} 글자 모양이 없습니다.")
    marks = set(atom.marks) - {HILITE}
    return flag_variant(doc, start, marks), style.get("Id") if style is not None else None


# ----------------------------------------------------------------- paragraph rewrite
class Entry:
    __slots__ = ("kind", "shape", "char", "style", "mark", "element", "level")

    def __init__(self, kind, shape, char="", style=None, mark=None, element=None, level="text"):
        self.kind, self.shape, self.char, self.style = kind, shape, char, style
        self.mark, self.element, self.level = mark, element, level


def marker_length(atoms):
    """Number of leading atoms that form a list marker such as '□ ', '① ', '1. '."""
    text = "".join(atom.value if atom.kind == "c" else "￼" for atom in atoms)
    match = LIST_MARKER.match(text)
    return match.end() if match else 0


def marker_class(text):
    match = LIST_MARKER.match(text or "")
    if not match:
        return ""
    marker = match.group(1)
    groups = [("□■◇◆☐☑", "□"), ("○●◎◦", "○"), ("-–—", "-"), ("·∙•‣", "·"), ("※", "※"),
              ("▶▷►▸", "▶"), ("✓✔", "✓"), ("＊*", "*")]
    for chars, name in groups:
        if marker in chars:
            return name
    first = marker[0]
    if "①" <= first <= "⑳":
        return "①"
    if "ⓐ" <= first <= "ⓩ":
        return "ⓐ"
    if "㉠" <= first <= "㉭":
        return "㉠"
    if "㈀" <= first <= "㈍":
        return "㈀"
    if "⑴" <= first <= "⒇":
        return "⑴"
    if first in "ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ":
        return "Ⅰ"
    if first == "[":
        return "[A]"
    import re
    if re.fullmatch(r"\(\d+\)", marker):
        return "(1)"
    if re.fullmatch(r"\d+[.)]", marker):
        return "1" + marker[-1]
    if re.fullmatch(r"\(\d+[.)]", marker):
        return "(1" + marker[-1]
    if re.fullmatch(r"\([가-힣]\)", marker):
        return "(가)"
    if re.fullmatch(r"[가-힣][.)]", marker):
        return "가" + marker[-1]
    return marker


def align(old_atoms, new_atoms, fresh):
    """For each new atom: (old index or None, how) with how in equal/replace/insert."""
    result = [(None, "insert")] * len(new_atoms)
    if fresh:
        old_marker, new_marker = marker_length(old_atoms), marker_length(new_atoms)
        if old_marker and new_marker:
            old_text = "".join(a.value for a in old_atoms[:old_marker] if a.kind == "c")
            new_text = "".join(a.value for a in new_atoms[:new_marker] if a.kind == "c")
            if marker_class(old_text) == marker_class(new_text):
                for index in range(new_marker):
                    result[index] = (min(index, old_marker - 1), "replace")
        return result
    matcher = difflib.SequenceMatcher(None, [a.key for a in old_atoms], [a.key for a in new_atoms],
                                      autojunk=False)
    result = list(result)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            for offset in range(j2 - j1):
                result[j1 + offset] = (i1 + offset, "equal")
        elif tag == "replace":
            span = i2 - i1
            for offset in range(j2 - j1):
                result[j1 + offset] = (i1 + min(offset, span - 1), "replace")
    return result


def rewrite_paragraph(doc, paragraph, text, *, fresh=False, exact=False):
    """Replace the paragraph's content with TR inline Markdown, keeping its formatting."""
    ctx = context(doc)
    items = paragraph_items(doc, paragraph, ctx.labels)
    base = dominant_shape(paragraph)
    old_atoms, owners = items_to_atoms(items, ctx.book, base, exact=exact)
    new_atoms = parse_inline(text)
    if not fresh and len(old_atoms) == len(new_atoms) and all(a.same(b) for a, b in zip(old_atoms, new_atoms)):
        return
    mapping = align(old_atoms, new_atoms, fresh)
    tokens_by_key = {}
    for index, atom in enumerate(old_atoms):
        if atom.kind == "t":
            tokens_by_key.setdefault(atom.value, []).append(index)
    used_tokens = set()

    entries_new = []
    new_position_of_old = {}
    previous = None
    reused = set()
    for j, atom in enumerate(new_atoms):
        old_index, how = mapping[j]
        source = items[owners[old_index]] if old_index is not None else None
        if atom.kind == "t":
            entry = token_entry(doc, atom, old_atoms, items, owners, old_index, how, tokens_by_key,
                                used_tokens, base, previous)
            if entry is None:
                continue
            entries_new.append(entry)
            if old_index is not None and how == "equal":
                new_position_of_old[old_index] = len(entries_new) - 1
            previous = entry
            continue
        if source is not None and source.kind == "char" and how == "equal" and atom.same(old_atoms[old_index]):
            shape, style = source.shape, source.style
        else:
            shape, style = resolve_shape(doc, atom, base, exact=exact)
            if not exact and not atom.style:
                if source is not None and source.kind == "char" and source.shape == shape:
                    style = source.style
                elif source is None and previous is not None and previous.kind == "char" and previous.shape == shape:
                    style = previous.style
        mark = None
        if HILITE in atom.marks:
            if source is not None and source.mark is not None:
                mark = source.mark
            elif previous is not None and previous.mark is not None:
                mark = previous.mark
            else:
                mark = ET.Element("MARKPENBEGIN", Color=DEFAULT_HIGHLIGHT)
        special = None
        if atom.value in SPECIAL_TAGS:
            if (source is not None and how == "equal" and source.element is not None
                    and source.char == atom.value and id(source.element) not in reused):
                special = source.element
                reused.add(id(source.element))
            else:
                special = ET.Element(SPECIAL_TAGS[atom.value])
        entry = Entry("char", shape, atom.value, style, mark, special, "char" if special is not None else "text")
        entries_new.append(entry)
        if old_index is not None and how in ("equal", "replace"):
            new_position_of_old.setdefault(old_index, len(entries_new) - 1)
        previous = entry

    # Hidden controls keep their place relative to the surviving text.
    hidden = []
    visible_seen = 0
    for index, item in enumerate(items):
        if item.kind in ("char", "token"):
            visible_seen += 1
            continue
        if fresh:
            continue
        if item.kind == "block" or item.kind == "hidden":
            hidden.append((visible_seen, item))
    inserts = {}
    for next_visible, item in hidden:
        if next_visible == 0:
            position = 0
        else:
            position = len(entries_new)
            for old_index in range(next_visible, len(old_atoms)):
                if old_index in new_position_of_old:
                    position = new_position_of_old[old_index]
                    break
        level = item.level
        inserts.setdefault(position, []).append(
            Entry("control" if level == "text" else "charlevel", item.shape, style=item.style,
                  element=item.element, level=level))
    entries = []
    for position in range(len(entries_new) + 1):
        entries.extend(inserts.get(position, []))
        if position < len(entries_new):
            entries.append(entries_new[position])
    build_runs(paragraph, entries, base)


def token_entry(doc, atom, old_atoms, items, owners, old_index, how, tokens_by_key, used_tokens,
                base, previous):
    key = atom.value
    candidate = None
    if old_index is not None and how == "equal" and old_atoms[old_index].value == key:
        candidate = old_index
    elif key in tokens_by_key:
        candidate = next((index for index in tokens_by_key[key] if index not in used_tokens), None)
    if candidate is not None and candidate not in used_tokens:
        used_tokens.add(candidate)
        item = items[owners[candidate]]
        kind = "control" if item.level == "text" else "charlevel"
        return Entry(kind, item.shape, style=item.style, element=item.element, level=item.level)
    shape = previous.shape if previous is not None else base
    if key == "줄바꿈":
        return Entry("charlevel", shape, element=ET.Element("LINEBREAK"), level="char")
    parts = key.split(" ")
    if len(parts) == 2 and parts[1][:1] in "IO":
        element = doc.ids.get(parts[1])
        if element is not None and element.tag != "TABLE":
            parent = doc.parent(element)
            if parent is not None and parent.tag == "TEXT":
                parent.remove(element)
                return Entry("control", shape, element=element)
    return None


def build_runs(paragraph, entries, base):
    """Write entries back as TEXT runs, CHAR groups, specials and highlighter marks."""
    for run in paragraph.findall("TEXT"):
        paragraph.remove(run)
    text_run = None
    char = None
    open_mark = None

    def start_text(shape):
        nonlocal text_run, char
        if text_run is None or text_run.get("CharShape") != shape:
            text_run = ET.SubElement(paragraph, "TEXT", {"CharShape": shape})
            char = None

    def start_char(style):
        nonlocal char
        if char is None or char.get("Style") != style:
            char = ET.SubElement(text_run, "CHAR")
            if style is not None:
                char.set("Style", style)

    def add_text(value):
        if len(char):
            char[-1].tail = (char[-1].tail or "") + value
        else:
            char.text = (char.text or "") + value

    for entry in entries:
        if entry.kind in ("char", "charlevel"):
            wanted = entry.mark if entry.kind == "char" else open_mark
            start_text(entry.shape)
            start_char(entry.style)
            if wanted is not open_mark:
                if open_mark is not None:
                    ET.SubElement(char, "MARKPENEND")
                if wanted is not None:
                    char.append(ET.Element("MARKPENBEGIN", dict(wanted.attrib)))
                open_mark = wanted
            if entry.kind == "charlevel":
                element = entry.element
                element.tail = None
                char.append(element)
            elif entry.element is not None:
                element = entry.element
                element.tail = None
                char.append(element)
            else:
                add_text(entry.char)
        else:
            start_text(entry.shape)
            element = entry.element
            element.tail = None
            text_run.append(element)
            char = None
    if open_mark is not None:
        if char is None:
            char = ET.SubElement(text_run, "CHAR")
        ET.SubElement(char, "MARKPENEND")
    runs = paragraph.findall("TEXT")
    if not runs:
        ET.SubElement(paragraph, "TEXT", {"CharShape": base})
    for run in paragraph.findall("TEXT"):
        if len(run) and run[-1].tag != "CHAR":
            ET.SubElement(run, "CHAR")


# ----------------------------------------------------------------- helpers
def carrier(doc, element):
    """The paragraph that holds an element (the element itself for paragraphs)."""
    node = element
    while node is not None and node.tag != "P":
        node = doc.parent(node)
    return node


def resolve(doc, label, categories=("paragraph", "table", "picture", "object")):
    if not isinstance(label, str):
        raise ValueError("대상 ID를 문자열로 입력하세요.")
    element = doc.ids.get(label)
    if element is None:
        element = context(doc).labels.element.get(label)
    if element is None:
        raise ValueError(f"{label}에 해당하는 대상이 없습니다.")
    if doc.parent(element) is None:
        raise ValueError(f"{label}은 앞선 편집에서 삭제되었습니다.")
    return element


def clone_paragraph(like):
    node = deepcopy(like)
    node.attrib.pop("InstId", None)
    for key in ("PageBreak", "ColumnBreak"):
        if key in node.attrib:
            node.set(key, "false")
    for run in node.findall("TEXT"):
        for child in list(run):
            if child.tag != "CHAR":
                run.remove(child)
                continue
            for inner in list(child):
                if inner.tag not in CHAR_SPECIALS:
                    tr_md_remove_inline(child, inner)
    return node


def tr_md_remove_inline(parent, child):
    tail = child.tail or ""
    children = list(parent)
    index = children.index(child)
    if tail:
        if index:
            children[index - 1].tail = (children[index - 1].tail or "") + tail
        else:
            parent.text = (parent.text or "") + tail
    parent.remove(child)


def protected(paragraph):
    return any(child.tag in PROTECTED_CONTROLS for run in paragraph.findall("TEXT") for child in run)


def insert_near(doc, anchor_label, nodes, position):
    anchor = carrier(doc, resolve(doc, anchor_label))
    if anchor is None:
        raise ValueError(f"{anchor_label} 근처에 넣을 문단을 찾을 수 없습니다.")
    parent = doc.parent(anchor)
    if position not in ("before", "after"):
        raise ValueError("position은 before 또는 after여야 합니다.")
    if position == "before" and protected(anchor):
        position = "after"
    index = list(parent).index(anchor) + (position == "after")
    for offset, node in enumerate(nodes):
        parent.insert(index + offset, node)
        remember(doc, node, parent)


def remember(doc, node, parent):
    cache = getattr(doc, "_parent_cache", None)
    if cache is None:
        return
    cache[node] = parent
    for element in node.iter():
        for child in element:
            cache[child] = element


# ----------------------------------------------------------------- operations
def _set_text(doc, operation):
    paragraph = doc.get(operation["target"], "paragraph")
    text = operation["text"]
    if not isinstance(text, str) or "\n" in text:
        raise ValueError("text는 줄바꿈 없는 문자열이어야 합니다.")
    rewrite_paragraph(doc, paragraph, text, exact=operation.get("exact", False))


def _set_style(doc, operation):
    paragraph = doc.get(operation["target"], "paragraph")
    like = doc.get(operation["like"], "paragraph")
    paragraph.set("ParaShape", like.get("ParaShape", "0"))
    paragraph.set("Style", like.get("Style", "0"))


def _add_paragraphs(doc, operation):
    specs = operation["paragraphs"]
    if not isinstance(specs, list) or not specs:
        raise ValueError("paragraphs에는 새 문단을 하나 이상 담은 배열을 입력하세요.")
    ids = operation.get("ids")
    if ids is not None and (not isinstance(ids, list) or len(ids) != len(specs)):
        raise ValueError("ids는 paragraphs와 같은 길이의 배열이어야 합니다.")
    nodes = []
    for spec in specs:
        if isinstance(spec, str):
            spec = {"text": spec}
        if not isinstance(spec, dict) or not isinstance(spec.get("text", ""), str):
            raise ValueError("paragraphs의 항목은 문자열이거나 {text, like} 객체여야 합니다.")
        like_label = spec.get("like")
        if like_label is None:
            like = carrier(doc, resolve(doc, operation["target"]))
        else:
            like = doc.get(like_label, "paragraph")
        node = clone_paragraph(like)
        rewrite_paragraph(doc, node, spec.get("text", ""), fresh=True, exact=operation.get("exact", False))
        if spec.get("page_break"):
            node.set("PageBreak", "true")
        if spec.get("column_break"):
            node.set("ColumnBreak", "true")
        nodes.append(node)
    insert_near(doc, operation["target"], nodes, operation.get("position", "after"))
    for node, label in zip(nodes, ids or [None] * len(nodes)):
        doc.register(label, node, "paragraph")


def _move_block(doc, operation):
    element = resolve(doc, operation["target"])
    node = carrier(doc, element)
    if node is None:
        raise ValueError("옮길 문단을 찾을 수 없습니다.")
    if protected(node):
        raise ValueError("구역·단 설정이 든 문단은 옮길 수 없습니다.")
    parent = doc.parent(node)
    if len(parent.findall("P")) == 1:
        raise ValueError("칸이나 상자의 마지막 문단은 옮길 수 없습니다.")
    parent.remove(node)
    insert_near(doc, operation["anchor"], [node], operation.get("position", "after"))


def _delete_block(doc, operation):
    from .tr_objects import can_delete_object

    label = operation["target"]
    element = resolve(doc, label)
    if element.tag == "P":
        parent = doc.parent(element)
        if protected(element) or len(parent.findall("P")) == 1:
            rewrite_paragraph(doc, element, "")
            return
        parent.remove(element)
        return
    holder = doc.parent(element)
    paragraph = carrier(doc, element)
    if not can_delete_object(element, holder):
        raise ValueError(f"{label}은 지울 수 없는 개체입니다.")
    holder.remove(element)
    if paragraph is None:
        return
    parent = doc.parent(paragraph)
    has_text = any((char.text or "").strip() or len(char) for char in paragraph.iter("CHAR"))
    has_controls = any(child.tag != "CHAR" for run in paragraph.findall("TEXT") for child in run)
    if not has_text and not has_controls and parent is not None and len(parent.findall("P")) > 1:
        parent.remove(paragraph)


def _cell_texts(value):
    if isinstance(value, str):
        return [value]
    if isinstance(value, list) and all(isinstance(item, (str, dict)) for item in value):
        return value
    raise ValueError("칸 내용은 문단 문자열의 배열이어야 합니다.")


def set_cell_paragraphs(doc, cell, texts, *, fresh=False, exact=False):
    paralist = cell.find("PARALIST")
    if paralist is None:
        raise ValueError("칸에 문단 목록이 없습니다.")
    texts = _cell_texts(texts)
    old = paralist.findall("P")
    ctx = context(doc)
    for index, spec in enumerate(texts):
        text = spec if isinstance(spec, str) else spec.get("text", "")
        like_label = None if isinstance(spec, str) else spec.get("like")
        if index < len(old) and like_label is None:
            paragraph = old[index]
            if fresh:
                rewrite_paragraph(doc, paragraph, text, fresh=True, exact=exact)
            else:
                items = paragraph_items(doc, paragraph, ctx.labels)
                atoms, _ = items_to_atoms(items, ctx.book, dominant_shape(paragraph), exact=exact)
                if tr_md.serialize_inline(atoms, in_table=True) != text:
                    rewrite_paragraph(doc, paragraph, text, exact=exact)
        else:
            like = doc.get(like_label, "paragraph") if like_label else old[min(index, len(old) - 1)]
            node = clone_paragraph(like)
            rewrite_paragraph(doc, node, text, fresh=True, exact=exact)
            paralist.append(node)
            remember(doc, node, paralist)
    for extra in old[len(texts):]:
        if len(paralist.findall("P")) > 1 and not protected(extra):
            paralist.remove(extra)


def fill_cell(doc, cell, texts, *, exact=False):
    """Replace a cloned cell's paragraphs with new text, cloning the cell's own paragraphs."""
    paralist = cell.find("PARALIST")
    if paralist is None:
        return
    models = paralist.findall("P") or [ET.Element("P", ParaShape="0", Style="0")]
    for paragraph in paralist.findall("P"):
        paralist.remove(paragraph)
    for index, spec in enumerate(_cell_texts(texts) or [""]):
        text = spec if isinstance(spec, str) else spec.get("text", "")
        like = spec.get("like") if isinstance(spec, dict) else None
        model = doc.get(like, "paragraph") if like else models[min(index, len(models) - 1)]
        node = clone_paragraph(model)
        rewrite_paragraph(doc, node, text, fresh=True, exact=exact)
        paralist.append(node)


def _set_table_rows(doc, operation):
    table = doc.get(operation["target"], "table")
    specs = operation["rows"]
    exact = operation.get("exact", False)
    if not isinstance(specs, list) or not specs:
        raise ValueError("rows에는 행 설명을 하나 이상 담은 배열을 입력하세요.")
    rows = table.findall("ROW")
    count = len(rows)
    spans = [(int(cell.get("RowAddr", "0")), int(cell.get("RowSpan", "1") or 1))
             for row in rows for cell in row.findall("CELL") if int(cell.get("RowSpan", "1") or 1) > 1]
    kept = [spec["row"] for spec in specs if isinstance(spec, dict) and "row" in spec]
    if len(set(kept)) != len(kept):
        raise ValueError("같은 행을 두 번 쓸 수 없습니다.")
    if spans:
        order = [spec.get("row") for spec in specs if isinstance(spec, dict)]
        for start, length in spans:
            block = list(range(start + 1, start + length + 1))
            present = [row for row in block if row in kept]
            if present and present != block:
                raise ValueError("세로로 합친 칸이 걸친 행은 따로 지울 수 없습니다.")
            if present:
                at = order.index(block[0])
                if order[at:at + length] != block:
                    raise ValueError("세로로 합친 칸이 걸친 행 사이에는 행을 넣을 수 없습니다.")
    new_rows = []
    for spec in specs:
        if not isinstance(spec, dict):
            raise ValueError("rows의 항목은 객체여야 합니다.")
        if "row" in spec:
            number = spec["row"]
            if type(number) is not int or not 1 <= number <= count:
                raise ValueError(f"표에 {number}행이 없습니다.")
            row = rows[number - 1]
            cells = spec.get("cells") or {}
            if not isinstance(cells, dict):
                raise ValueError("기존 행의 cells는 {열 번호: [문단…]} 객체여야 합니다.")
            for column, texts in cells.items():
                cell = next((node for node in row.findall("CELL")
                             if int(node.get("ColAddr", "-1")) == int(column) - 1), None)
                if cell is None:
                    raise ValueError(f"{number}행 {column}열 칸을 찾을 수 없습니다.")
                set_cell_paragraphs(doc, cell, texts, exact=exact)
            new_rows.append(row)
        elif "like" in spec:
            number = spec["like"]
            if type(number) is not int or not 1 <= number <= count:
                raise ValueError(f"본뜰 {number}행이 없습니다.")
            model = rows[number - 1]
            if any(int(cell.get("RowSpan", "1") or 1) > 1 for cell in model.findall("CELL")):
                raise ValueError("세로로 합친 칸이 있는 행은 본떠 새 행을 만들 수 없습니다.")
            row = deepcopy(model)
            cells = spec.get("cells") or []
            row_cells = row.findall("CELL")
            if len(cells) > len(row_cells):
                raise ValueError(f"새 행의 칸이 {len(cells)}개인데 본뜬 행은 {len(row_cells)}칸입니다.")
            for cell, texts in zip(row_cells, cells + [[""]] * (len(row_cells) - len(cells))):
                fill_cell(doc, cell, texts, exact=exact)
            new_rows.append(row)
        else:
            raise ValueError("rows의 항목에는 row(기존 행) 또는 like(본뜰 행)가 있어야 합니다.")
    first = list(table).index(rows[0])
    for row in rows:
        table.remove(row)
    for offset, row in enumerate(new_rows):
        table.insert(first + offset, row)
        remember(doc, row, table)
    old_numbers = {id(row): number for number, row in enumerate(rows)}
    for number, row in enumerate(new_rows):
        for cell in row.findall("CELL"):
            cell.set("RowAddr", str(number))
    table.set("RowCount", str(len(new_rows)))
    fix_table_height(table)


def fix_table_height(table):
    height = 0
    for row in table.findall("ROW"):
        cells = [cell for cell in row.findall("CELL") if cell.get("RowSpan", "1") == "1"]
        if cells:
            height += max(int(cell.get("Height", "0") or 0) for cell in cells)
    size = table.find("SHAPEOBJECT/SIZE")
    if size is not None and height:
        size.set("Height", str(height))


def _fresh_instance_ids(doc, element):
    taken = {int(value) for node in doc.root.iter() for key in ("InstId", "InstID")
             if (value := node.get(key, "")).isdecimal()}
    candidate = max(taken, default=10_000) + 1
    for node in element.iter():
        for key in ("InstId", "InstID"):
            if node.get(key, "").isdecimal():
                while candidate in taken:
                    candidate += 1
                node.set(key, str(candidate))
                taken.add(candidate)


def _add_table(doc, operation):
    like = doc.get(operation["like"], "table")
    cells = operation["cells"]
    exact = operation.get("exact", False)
    if (not isinstance(cells, list) or not cells or not all(isinstance(row, list) and row for row in cells)):
        raise ValueError("cells에는 행마다 칸 내용을 담은 2차원 배열을 입력하세요.")
    columns = max(len(row) for row in cells)
    table = deepcopy(like)
    model_rows = table.findall("ROW")
    model_grid = {}
    for row in model_rows:
        for cell in row.findall("CELL"):
            r, c = int(cell.get("RowAddr", "0")), int(cell.get("ColAddr", "0"))
            for dr in range(int(cell.get("RowSpan", "1") or 1)):
                for dc in range(int(cell.get("ColSpan", "1") or 1)):
                    model_grid.setdefault((r + dr, c + dc), cell)
    model_count = len(model_rows)
    model_columns = int(like.get("ColCount", "1") or 1)
    plain = all(cell.get("RowSpan", "1") == "1" and cell.get("ColSpan", "1") == "1"
                for row in model_rows for cell in row.findall("CELL"))
    size = table.find("SHAPEOBJECT/SIZE")
    total = int(size.get("Width", "0")) if size is not None else 0
    if plain and columns == model_columns:
        widths = [int(model_grid[(0, c)].get("Width", "0") or 0) for c in range(columns)]
    else:
        widths = [max(1, total // columns)] * columns
    for row in model_rows:
        table.remove(row)
    insert_at = len(list(table))
    new_rows = []
    for r, row_cells in enumerate(cells):
        if r == 0 or model_count == 1:
            model_r = 0
        elif model_count == 2:
            model_r = 1
        else:
            model_r = 1 + (r - 1) % (model_count - 1)
        row = ET.Element("ROW")
        for c in range(columns):
            model_cell = model_grid.get((model_r, min(c, model_columns - 1)))
            if model_cell is None:
                model_cell = next(iter(model_grid.values()))
            cell = deepcopy(model_cell)
            cell.set("RowAddr", str(r))
            cell.set("ColAddr", str(c))
            cell.set("RowSpan", "1")
            cell.set("ColSpan", "1")
            cell.set("Width", str(widths[c]))
            fill_cell(doc, cell, row_cells[c] if c < len(row_cells) else [""], exact=exact)
            row.append(cell)
        new_rows.append(row)
    for offset, row in enumerate(new_rows):
        table.insert(insert_at + offset, row)
    table.set("RowCount", str(len(new_rows)))
    table.set("ColCount", str(columns))
    if size is not None:
        size.set("Width", str(sum(widths)))
    fix_table_height(table)
    position = table.find("SHAPEOBJECT/POSITION")
    if position is not None and position.get("TreatAsChar") != "true" and position.get("VertRelTo") in ("Paper", "Page"):
        position.set("VertRelTo", "Para")
        position.set("VertOffset", "0")
    _fresh_instance_ids(doc, table)
    like_carrier = carrier(doc, like)
    holder = clone_paragraph(like_carrier) if like_carrier is not None else ET.Element("P", ParaShape="0", Style="0")
    for run in holder.findall("TEXT"):
        holder.remove(run)
    shape = like_carrier.findall("TEXT")[0].get("CharShape", "0") if like_carrier is not None and like_carrier.findall("TEXT") else "0"
    run = ET.SubElement(holder, "TEXT", {"CharShape": shape})
    run.append(table)
    ET.SubElement(run, "CHAR")
    insert_near(doc, operation["target"], [holder], operation.get("position", "after"))
    doc.register(operation.get("id"), table, "table")


HANDLERS = {
    "set_text": _set_text,
    "add_paragraphs": _add_paragraphs,
    "move_block": _move_block,
    "delete_block": _delete_block,
    "set_table_rows": _set_table_rows,
    "add_table": _add_table,
    "set_style": _set_style,
}

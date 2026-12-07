"""Native HWPML memo fields, their anchors and editable text."""

import json
import time
from dataclasses import dataclass
from xml.etree import ElementTree as ET

from .tr_core import char_value, remove_inline, require_text, set_char, text_selection


MEMO_FIELDS = {
    "add_memo": ({"target", "anchor", "text"}, {"occurrence", "author"}),
    "edit_memo": ({"target", "text"}, set()),
    "delete_memo": ({"target"}, set()),
}


@dataclass(frozen=True)
class Position:
    paragraph: ET.Element
    ordinal: int
    offset: int


def memo_ends(document):
    """Pair memo boundaries by FieldId, with a stack for older HWPML ends without IDs."""
    starts, ends, open_ids = [], {}, {}
    for element in document.body.iter():
        if element.get("Type") != "Memo":
            continue
        identifier = element.get("FieldId")
        if element.tag == "FIELDBEGIN":
            starts.append(element)
            if identifier:
                open_ids.setdefault(identifier, []).append(element)
        elif element.tag == "FIELDEND":
            candidates = open_ids.get(identifier, []) if identifier else starts
            if not candidates:
                raise ValueError("시작 표시와 연결할 수 없는 메모 끝 표시가 있습니다.")
            start = candidates[-1]
            starts.remove(start)
            start_id = start.get("FieldId")
            if start_id:
                open_ids[start_id].remove(start)
            ends[start] = (document.parent(element), element)
    if starts:
        raise ValueError("끝 표시가 없는 메모가 있습니다.")
    return ends


def memo_positions(document):
    positions = {}
    for ordinal, paragraph in enumerate(document.body.iter("P")):
        offset = 0
        for run in paragraph.findall("TEXT"):
            for element in run:
                if element.tag == "CHAR":
                    offset += len(char_value(element))
                elif element.tag in {"FIELDBEGIN", "FIELDEND"} and element.get("Type") == "Memo":
                    positions[element] = Position(paragraph, ordinal, offset)
    return positions


def memo_author(field):
    parts = field.get("Command", "").split("/", 6)
    return parts[5] if len(parts) > 5 and parts[0] == "MEMO" else ""


def memo_text(document, field):
    return "\n".join(document.plain_text(paragraph) for paragraph in field.findall("PARALIST/P"))


def memo_reference_lines(document):
    positions = memo_positions(document)
    rows = ["\n메모 (MEM, 본문과 별도의 한글 메모)"]
    if not positions:
        return rows + ["메모 없음"]
    try:
        ends = memo_ends(document)
    except ValueError as error:
        rows.append(f"{error} 연결이 확인된 원본을 사용해야 메모를 수정할 수 있습니다.")
        ends = {}
    for field, start in positions.items():
        if field.tag != "FIELDBEGIN":
            continue
        pair = ends.get(field)
        end = positions.get(pair[1]) if pair is not None else None
        place = document.labels[start.paragraph]
        if end is not None and end.paragraph is start.paragraph:
            anchor = document.plain_text(start.paragraph)[start.offset:end.offset]
            place += f" {start.offset}~{end.offset} (0부터 세는 문자 위치)"
        elif end is not None:
            anchor = (document.plain_text(start.paragraph)[start.offset:] + " … "
                      + document.plain_text(end.paragraph)[:end.offset])
            place += f" {start.offset} ~ {document.labels[end.paragraph]} {end.offset}"
        else:
            anchor = ""
        data = {"anchor": anchor, "author": memo_author(field), "text": memo_text(document, field)}
        rows.append(f"{document.labels[field]} {place} " + json.dumps(data, ensure_ascii=False))
    return rows


def memo_signature(document):
    """Compare memo contents and annotated spans across native save renumbering."""
    ends = memo_ends(document)
    positions = memo_positions(document)
    signature = []
    for field, start in positions.items():
        if field not in ends:
            continue
        stop = positions[ends[field][1]]
        signature.append((start.ordinal, start.offset, stop.ordinal, stop.offset,
                          memo_author(field), memo_text(document, field)))
    return signature


def validated_memo_lines(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("메모 text에는 내용을 입력하세요. 메모를 지울 때는 delete_memo를 쓰세요.")
    return [require_text(line, "메모 text") for line in value.replace("\r\n", "\n").split("\n")]


def memo_paragraph(document):
    styles = document.root.findall("HEAD/MAPPINGTABLE/STYLELIST/STYLE")
    style = next((item for item in styles if item.get("Type") == "Para"
                  and (item.get("EngName") == "Memo" or item.get("Name") == "메모")), None)
    attrs = {"ParaShape": "0", "Style": "0"}
    if style is not None:
        attrs = {"ParaShape": style.get("ParaShape", "0"), "Style": style.get("Id", "0")}
    paragraph = ET.Element("P", attrs)
    run = ET.SubElement(paragraph, "TEXT", CharShape=style.get("CharShape", "0") if style is not None else "0")
    ET.SubElement(run, "CHAR")
    return paragraph


def write_memo_body(document, field, lines):
    from .tr_md import Atom, serialize_inline
    from .tr_mdops import clone_paragraph, protected, rewrite_paragraph

    container = field.find("PARALIST")
    if container is None:
        raise ValueError("이 메모의 한글 본문을 찾을 수 없습니다.")
    existing = container.findall("P")
    extra = existing[len(lines):]
    changed = [paragraph for index, paragraph in enumerate(existing)
               if index >= len(lines) or document.plain_text(paragraph) != lines[index]]
    if any(protected(paragraph) or document.has_controls(paragraph) for paragraph in changed):
        raise ValueError("이 메모에는 글 이외의 개체 또는 조판 설정이 있습니다. 한글에서 해당 메모 본문을 고쳐 주세요.")
    for index, line in enumerate(lines):
        if index < len(existing):
            paragraph = existing[index]
            if document.plain_text(paragraph) == line:
                continue
        else:
            paragraph = clone_paragraph(existing[-1]) if existing else memo_paragraph(document)
            container.append(paragraph)
        rewrite_paragraph(document, paragraph, serialize_inline([Atom("c", char) for char in line]))
    for paragraph in extra:
        container.remove(paragraph)


def insert_boundary(document, char, offset, marker):
    run = document.parent(char)
    position = list(run).index(char)
    value = char_value(char)
    if offset == 0:
        run.insert(position, marker)
        return
    if offset < len(value):
        tail = ET.Element("CHAR", dict(char.attrib))
        set_char(tail, value[offset:])
        set_char(char, value[:offset])
        run.insert(position + 1, tail)
    run.insert(position + 1, marker)
    if run[-1] is marker:
        ET.SubElement(run, "CHAR")


def add_memo(document, operation):
    paragraph = document.get(operation["target"], "paragraph")
    if any(parent.tag == "FIELDBEGIN" and parent.get("Type") == "Memo"
           and paragraph in parent.iter("P") for parent in document.body.iter("FIELDBEGIN")):
        raise ValueError("다른 메모 안에 메모를 추가할 수 없습니다.")
    anchor = require_text(operation["anchor"], "anchor")
    occurrence = operation.get("occurrence")
    if "occurrence" in operation and (type(occurrence) is not int or occurrence < 1):
        raise ValueError("occurrence에는 1부터 시작하는 정수를 입력하세요.")
    selection = text_selection(paragraph, anchor, occurrence)
    lines = validated_memo_lines(operation["text"])
    author = require_text(operation.get("author", "TR"), "author").strip()
    if not author or any(char in author for char in "/\\;"):
        raise ValueError("author에는 /, 역슬래시, 세미콜론을 제외한 이름을 입력하세요.")
    used = {int(value) for item in document.root.iter() for attr in ("FieldId", "InstId")
            if (value := item.get(attr, "")).isdigit()}
    identifiers = (str(value) for value in range(0x20000000, 0x40000000) if value not in used)
    field_id, instance_id = next(identifiers), next(identifiers)
    number = 1 + max((int(item.get("Zorder", "0")) for item in document.body.iter("FIELDBEGIN")
                      if item.get("Type") == "Memo" and item.get("Zorder", "").isdigit()), default=0)
    filetime = time.time_ns() // 100 + 116444736000000000
    command = f"MEMO/65535/{number}/{filetime & 0xffffffff}/{filetime >> 32}/{author}/\\;;"
    attributes = {"Editable": "true", "FieldId": field_id, "Property": "0", "Type": "Memo", "Zorder": str(number)}
    field = ET.Element("FIELDBEGIN", {**attributes, "Dirty": "true", "Command": command, "InstId": instance_id})
    ET.SubElement(field, "PARALIST", LineWrap="Break", LinkListID="0", LinkListIDNext="0",
                  TextDirection="0", VertAlign="Top")
    write_memo_body(document, field, lines)
    last, _, end = selection[-1]
    first, start, _ = selection[0]
    insert_boundary(document, last, end, ET.Element("FIELDEND", attributes))
    insert_boundary(document, first, start, field)


def apply_memo(document, operation):
    action = operation["op"]
    if action == "add_memo":
        add_memo(document, operation)
        return
    field = document.get(operation["target"], "memo")
    end = memo_ends(document).get(field)
    if end is None:
        raise ValueError("메모가 이미 삭제되었거나 본문과 연결되지 않습니다.")
    if action == "edit_memo":
        write_memo_body(document, field, validated_memo_lines(operation["text"]))
    else:
        remove_inline(*end)
        remove_inline(document.parent(field), field)

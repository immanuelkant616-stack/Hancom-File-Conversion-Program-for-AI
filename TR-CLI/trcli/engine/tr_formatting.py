"""Named Hangul styles and the native format references shown in a TR manuscript."""

import json
import re
from collections import defaultdict
from xml.etree import ElementTree as ET

from .tr_core import char_value, require_text, styled_run, text_selection
from .tr_md import CHAR_SPECIALS, color_hex, dominant_shape


MAPPING = "HEAD/MAPPINGTABLE/"
STYLE_PATH = MAPPING + "STYLELIST/STYLE"
FORMAT_OPERATIONS = {"apply_named_style", "format_text", "format_paragraph",
                     "add_memo", "edit_memo", "delete_memo"}
NAMED_STYLE_FIELDS = {"apply_named_style": ({"target", "style"}, {"text", "occurrence"})}
LANGUAGE_LABELS = {"Hangul": "한글", "Latin": "영문", "Hanja": "한자", "Japanese": "일어",
                   "Other": "기타", "Symbol": "기호", "User": "사용자"}


def parse_format_edits(value, line):
    def unique_keys(pairs):
        data = dict(pairs)
        if len(data) != len(pairs):
            raise ValueError("같은 키가 두 번 쓰였습니다.")
        return data

    try:
        operations = json.loads(value, object_pairs_hook=unique_keys)
    except ValueError as error:
        raise ValueError(f"{line}번째 줄의 tr-edit 배열을 읽을 수 없습니다. {error}") from error
    if not isinstance(operations, list) or any(
        not isinstance(op, dict) or not isinstance(op.get("op"), str) or op["op"] not in FORMAT_OPERATIONS
        for op in operations
    ):
        raise ValueError(f"{line}번째 줄의 tr-edit에는 {', '.join(sorted(FORMAT_OPERATIONS))} 명령만 배열로 넣으세요.")
    return operations


def named_style(document, value, kind):
    value = require_text(value, "style")
    identifier = re.fullmatch(r"s(\d+)", value)
    styles = document.root.findall(STYLE_PATH)
    if identifier:
        matches = [style for style in styles if style.get("Id") == identifier.group(1)]
    else:
        matches = [style for style in styles if style.get("Name") == value or style.get("EngName") == value]
    matches = [style for style in matches if style.get("Type") == kind]
    if len(matches) != 1:
        label = "문단" if kind == "Para" else "글자"
        raise ValueError(f"{label} 스타일 {value!r}을 하나로 특정할 수 없습니다. 원고의 s 번호를 확인하세요.")
    return matches[0]


def apply_named_style(document, operation):
    paragraph = document.get(operation["target"], "paragraph")
    if "text" in operation:
        shape = named_style(document, operation["style"], "Char")
        occurrence = operation.get("occurrence")
        if "occurrence" in operation and (type(occurrence) is not int or occurrence < 1):
            raise ValueError("occurrence에는 1부터 시작하는 정수를 입력하세요.")
        selection = text_selection(paragraph, require_text(operation["text"], "text"), occurrence)
        for char, start, end in selection:
            run = document.parent(char)
            styled_run(paragraph, run, char, start, end, shape.get("CharShape", "0"), style=shape.get("Id"))
        return
    if "occurrence" in operation:
        raise ValueError("occurrence는 text와 함께 써야 합니다.")
    style = named_style(document, operation["style"], "Para")
    old = next((item for item in document.root.findall(STYLE_PATH)
                if item.get("Id") == paragraph.get("Style", "0")), None)
    old_shape = old.get("CharShape", "0") if old is not None else dominant_shape(paragraph)
    paragraph.set("Style", style.get("Id"))
    paragraph.set("ParaShape", style.get("ParaShape", "0"))
    new_shape = style.get("CharShape", "0")
    for run in paragraph.findall("TEXT"):
        if run.get("CharShape", "0") != old_shape:
            continue
        chars = run.findall("CHAR")
        if all(char.get("Style") is None for char in chars):
            run.set("CharShape", new_shape)
        else:
            for char in chars:
                if char.get("Style") is None:
                    styled_run(paragraph, document.parent(char), char, 0, len(char_value(char)), new_shape)


def language_values(values):
    groups = defaultdict(list)
    for language, value in values.items():
        groups[value].append(LANGUAGE_LABELS.get(language, language))
    if len(groups) == 1:
        return next(iter(groups))
    return ", ".join(f"{'/'.join(languages)}={value}" for value, languages in groups.items())


def describe_character(book, shape_id):
    shape = book.shapes[shape_id]
    font_ids = shape.find("FONTID")
    parts = []
    if font_ids is not None and font_ids.attrib:
        fonts = {lang: book.faces.get(lang, {}).get(ref, f"ID {ref}") for lang, ref in font_ids.attrib.items()}
        parts.append(language_values(fonts))
    height = shape.get("Height")
    if height is not None:
        parts.append(f"{int(height) / 100:g}pt")
    parts.append(f"글자색 {color_hex(shape.get('TextColor')) or '기본'}")
    shade = color_hex(shape.get("ShadeColor"))
    if shade:
        parts.append(f"배경 {shade}")
    for tag, label, normal in (("RATIO", "장평", "100"), ("CHARSPACING", "자간", "0"),
                               ("RELSIZE", "상대 크기", "100"), ("CHAROFFSET", "글자 위치", "0")):
        group = shape.find(tag)
        if group is not None and any(value != normal for value in group.attrib.values()):
            parts.append(f"{label} {language_values({lang: value + '%' for lang, value in group.attrib.items()})}")
    for tag, label in (("BOLD", "굵게"), ("ITALIC", "기울임"), ("SUPERSCRIPT", "위첨자"),
                       ("SUBSCRIPT", "아래첨자"), ("UNDERLINE", "밑줄"), ("STRIKEOUT", "취소선")):
        detail = shape.find(tag)
        if detail is not None and detail.get("Type", "").casefold() != "none":
            values = [detail.get("Type"), detail.get("Shape"), color_hex(detail.get("Color"))]
            values = [value for value in values if value]
            parts.append(f"{label} {' / '.join(values)}" if values else label)
    return " · ".join(parts)


def native_format_profile(document):
    paths = {"named_styles": "STYLELIST/STYLE", "characters": "CHARSHAPELIST/CHARSHAPE",
             "paragraphs": "PARASHAPELIST/PARASHAPE", "fonts": "FACENAMELIST/FONTFACE",
             "memo_shapes": "MEMOSHAPELIST/MEMO"}
    return {label: [ET.tostring(element, encoding="unicode").strip()
                    for element in document.root.findall(MAPPING + path)] for label, path in paths.items()}


def split_styled_inline_controls(document):
    """Hancom 2018 loses some named styles in a CHAR mixing text with space controls."""
    for run in document.body.iter("TEXT"):
        for char in run.findall("CHAR"):
            if char.get("Style") is None or not any(child.tag in CHAR_SPECIALS for child in char):
                continue
            parts = []
            if char.text:
                segment = ET.Element("CHAR", dict(char.attrib))
                segment.text = char.text
                parts.append(segment)
            for child in char:
                segment = ET.Element("CHAR", dict(char.attrib))
                tail, child.tail = child.tail, None
                segment.append(child)
                parts.append(segment)
                if tail:
                    segment = ET.Element("CHAR", dict(char.attrib))
                    segment.text = tail
                    parts.append(segment)
            position = list(run).index(char)
            run.remove(char)
            for offset, segment in enumerate(parts):
                run.insert(position + offset, segment)


def typography_signature(document):
    from .tr_profile import Profiler

    profile = Profiler(document)
    characters = {identifier: describe_character(profile.book, identifier) for identifier in profile.book.shapes}
    paragraphs = {identifier: profile.paragraph_look(identifier) for identifier in profile.para_shapes}
    names = {identifier: (style.get("Name"), style.get("EngName"), style.get("Type"))
             for identifier, style in profile.styles.items()}
    signature = []
    for paragraph in document.body.iter("P"):
        spans = []
        for run in paragraph.findall("TEXT"):
            shape = characters.get(run.get("CharShape", "0"))
            for char in run.findall("CHAR"):
                size = len(char_value(char))
                if not size:
                    continue
                appearance = (shape, names.get(char.get("Style")))
                if spans and appearance == spans[-1][0]:
                    spans[-1][1] += size
                else:
                    spans.append([appearance, size])
        signature.append((names.get(paragraph.get("Style", "0")),
                          paragraphs.get(paragraph.get("ParaShape", "0")), spans))
    return signature


def markdown_reference(document, book):
    from .tr_memos import memo_reference_lines
    from .tr_profile import Profiler

    profile = Profiler(document)
    rows = ["한글 서식 참조", "아래 정보는 원본의 서식 이름과 적용 위치입니다.",
            "문단 스타일 변경: {\"op\":\"apply_named_style\",\"target\":\"P0012\",\"style\":\"지문\"}",
            "글자 스타일 변경: {\"op\":\"apply_named_style\",\"target\":\"P0012\",\"text\":\"대상 문구\",\"style\":\"밑줄\"}",
            "글자 직접 서식: {\"op\":\"format_text\",\"target\":\"P0012\",\"text\":\"대상 문구\",\"font\":\"함초롬바탕\",\"size_pt\":11,\"underline\":true}",
            "문단 직접 서식: {\"op\":\"format_paragraph\",\"target\":\"P0012\",\"align\":\"left\",\"line_spacing_percent\":160,\"indent_pt\":8}",
            "메모 추가: {\"op\":\"add_memo\",\"target\":\"P0012\",\"anchor\":\"대상 문구\",\"text\":\"검토 의견\"}",
            "메모 수정: {\"op\":\"edit_memo\",\"target\":\"MEM0001\",\"text\":\"수정한 의견\"}",
            "메모 삭제: {\"op\":\"delete_memo\",\"target\":\"MEM0001\"}",
            "같은 문구가 반복되면 occurrence에 1부터 세는 순번을 지정하세요. text와 anchor는 본문 수정을 반영한 뒤의 문구를 쓰세요.",
            "\n이름을 붙인 스타일 (s)"]
    chars, paras = set(), set()
    for style in profile.styles.values():
        shape, para = style.get("CharShape", "0"), style.get("ParaShape")
        kind = "문단" if style.get("Type") == "Para" else "글자"
        rows.append(f"s{style.get('Id')} {style.get('Name', '')} [{kind}] c{shape}" + (f" p{para}" if para is not None else ""))
        chars.add(shape)
        if para is not None:
            paras.add(para)
    rows.append("\n문단별 서식 (표시 순서는 문서 내부 순서)")
    for paragraph in document.body.iter("P"):
        shape, para = dominant_shape(paragraph), paragraph.get("ParaShape", "0")
        label = document.labels[paragraph]
        style = paragraph.get("Style", "0")
        text = " ".join(document.plain_text(paragraph).split())
        excerpt = text[:28] + ("…" if len(text) > 28 else "")
        place = profile.place(paragraph)
        parent = profile.parents.get(paragraph)
        cell = profile.parents.get(parent)
        if cell is not None and cell.tag == "CELL":
            table = profile.parents.get(profile.parents.get(cell))
            row = int(cell.get("RowAddr", "0")) + 1
            column = int(cell.get("ColAddr", "0")) + 1
            place = f"{document.labels.get(table, '표')} {row}행 {column}열"
        rows.append(f"{label} s{style} p{para} 기본 c{shape} [{place}] {excerpt}")
        paras.add(para)
        chars.update(run.get("CharShape", "0") for run in paragraph.findall("TEXT"))
    rows.append("\n문단 모양 (p, 거리 단위 pt)")
    for identifier in profile.para_shapes:
        if identifier in paras:
            data = profile.paragraph_look(identifier)
            rows.append(f"p{identifier} " + json.dumps(data, ensure_ascii=False, separators=(",", ":")))
    rows.append("\n글자 모양 (c)")
    for identifier in book.shapes:
        if identifier in chars:
            rows.append(f"c{identifier} {describe_character(book, identifier)}")
    rows.extend(memo_reference_lines(document))
    return "```tr-reference\n" + "\n".join(rows) + "\n```"

"""양식 프로필: the reusable look of a Hangul document, read from its HWPML.

The profile is written next to 원고.md as 양식프로필.json. It records page setup, the
fonts in use, groups of paragraphs that look alike (with exemplar ids an AI can name
as {+P0012} when it adds text), character classes and tables. TR itself rebuilds the
document from the original HWPML; the profile is the human/AI-readable summary of it.
"""

import json
from collections import Counter

from . import tr_md
from .tr_mdops import marker_class

HWPUNIT_PER_MM = 7200 / 25.4
PARAMARGIN_PER_PT = 200
ALIGN = {"Justify": "양쪽", "Left": "왼쪽", "Right": "오른쪽", "Center": "가운데",
         "Distribute": "배분", "DistributeSpace": "나눔"}
PAPERS = {"A4": (210, 297), "A3": (297, 420), "A5": (148, 210), "B4": (257, 364), "B5": (182, 257),
          "Letter": (215.9, 279.4), "Legal": (215.9, 355.6), "4·6배판": (188, 257), "국배판": (210, 297)}
GROUP_LIMIT = 120
PLACE_ORDER = ("본문", "상자", "표 칸", "글상자", "각주·미주", "머리말·꼬리말", "바탕쪽")


def mm(value):
    try:
        return round(int(value or 0) / HWPUNIT_PER_MM, 1)
    except ValueError:
        return 0.0


def points(value):
    try:
        return round(int(value or 0) / PARAMARGIN_PER_PT, 1)
    except ValueError:
        return 0.0


def paper_name(width, height):
    short, long = sorted((width, height))
    for name, (w, h) in PAPERS.items():
        if abs(short - w) <= 1.5 and abs(long - h) <= 1.5:
            return name
    return f"{width}×{height}mm"


def clean(text, limit=36):
    text = " ".join(text.split()).replace("-->", "->")
    return text if len(text) <= limit else text[:limit - 1] + "…"


class Profiler:
    def __init__(self, document):
        self.document = document
        self.root = document.root
        self.book = tr_md.ShapeBook(self.root)
        self.labels = tr_md.Labels(document)
        self.parents = {child: parent for parent in self.root.iter() for child in parent}
        self.para_shapes = {shape.get("Id"): shape for shape in
                            self.root.findall("HEAD/MAPPINGTABLE/PARASHAPELIST/PARASHAPE")}
        self.styles = {style.get("Id"): style for style in self.root.findall("HEAD/MAPPINGTABLE/STYLELIST/STYLE")}
        self.heading_cache = {}
        self.omitted_groups = 0

    # -- where a paragraph lives
    def place(self, paragraph):
        node = self.parents.get(paragraph)
        while node is not None:
            tag = node.tag
            if tag == "CELL":
                table = node
                while table is not None and table.tag != "TABLE":
                    table = self.parents.get(table)
                if table is not None and table.get("RowCount") == "1" and table.get("ColCount") == "1":
                    return "상자"
                return "표 칸"
            if tag in tr_md.SHAPES:
                return "글상자"
            if tag in tr_md.FURNITURE:
                return "머리말·꼬리말"
            if tag == "MASTERPAGE":
                return "바탕쪽"
            if tag in tr_md.NOTES:
                return "각주·미주"
            if tag == "SECTION":
                return "본문"
            node = self.parents.get(node)
        return "본문"

    # -- parts
    def pages(self):
        result = []
        for number, secdef in enumerate(self.root.iter("SECDEF"), 1):
            page = secdef.find("PAGEDEF")
            if page is None:
                continue
            width, height = mm(page.get("Width")), mm(page.get("Height"))
            margin = page.find("PAGEMARGIN")
            margins = {key.lower(): mm(margin.get(key)) for key in
                       ("Top", "Bottom", "Left", "Right", "Header", "Footer", "Gutter")} if margin is not None else {}
            entry = {"section": number, "paper": paper_name(width, height), "paper_mm": [width, height],
                     "landscape": page.get("Landscape", "0") not in ("0", "false"), "margins_mm": margins}
            paragraph = self.parents.get(self.parents.get(secdef))
            column = paragraph.find("TEXT/COLDEF") if paragraph is not None else None
            if column is not None:
                entry["columns"] = int(column.get("Count", "1") or 1)
                if entry["columns"] > 1:
                    entry["column_gap_mm"] = mm(column.get("SameGap"))
            entry["master_pages"] = len(secdef.findall("MASTERPAGE"))
            result.append(entry)
        return result

    def paragraph_look(self, shape_id):
        shape = self.para_shapes.get(shape_id)
        if shape is None:
            return {}
        look = {"align": ALIGN.get(shape.get("Align"), shape.get("Align", ""))}
        margin = shape.find("PARAMARGIN")
        if margin is not None:
            if margin.get("LineSpacingType", "Percent") == "Percent":
                look["line_spacing"] = f"{margin.get('LineSpacing', '160')}%"
            else:
                look["line_spacing"] = {"type": margin.get("LineSpacingType"), "value": margin.get("LineSpacing")}
            for key, name in (("Indent", "indent_pt"), ("Left", "left_pt"), ("Right", "right_pt"),
                              ("Prev", "space_before_pt"), ("Next", "space_after_pt")):
                value = points(margin.get(key))
                if value:
                    look[name] = value
        if shape.get("HeadingType", "None") != "None":
            look["heading"] = {"type": shape.get("HeadingType"), "level": int(shape.get("Level", "0") or 0) + 1}
        return look

    def paragraph_groups(self):
        groups = {}
        order = []
        for paragraph in self.document.body.iter("P"):
            label = self.labels.of.get(paragraph)
            if not label:
                continue
            items = tr_md.paragraph_items(self.document, paragraph, self.labels)
            base = tr_md.dominant_shape(paragraph)
            atoms, _ = tr_md.items_to_atoms(items, self.book, base)
            text = tr_md.plain_text(atoms).strip()
            if not text:
                continue
            kind, level = tr_md.heading_level(self.document, paragraph, self.heading_cache)
            marker = marker_class(text)
            place = self.place(paragraph)
            key = (paragraph.get("ParaShape", "0"), paragraph.get("Style", "0"), base, kind, level, marker, place)
            group = groups.get(key)
            if group is None:
                group = groups[key] = {"count": 0, "examples": [], "sample": clean(text)}
                order.append(key)
            group["count"] += 1
            if len(group["examples"]) < 3:
                group["examples"].append(label)
        result = []
        for key in order:
            para_shape, style, base, kind, level, marker, place = key
            group = groups[key]
            if kind == "Outline":
                role = f"제목 {level + 1}"
            elif kind == "Number":
                role = "번호 문단"
            elif kind == "Bullet":
                role = "글머리표 문단"
            elif marker:
                role = f"{marker} 목록"
            else:
                role = "본문"
            style_name = self.styles.get(style)
            entry = {"role": role if place == "본문" else f"{place} {role}", "place": place,
                     "example": group["examples"][0], "examples": group["examples"], "count": group["count"],
                     "sample": group["sample"], "style": style_name.get("Name") if style_name is not None else "",
                     "font": self.book.describe(base), **self.paragraph_look(para_shape)}
            result.append(entry)
        result.sort(key=lambda entry: (PLACE_ORDER.index(entry["place"]) if entry["place"] in PLACE_ORDER else 9,
                                       -entry["count"]))
        if len(result) > GROUP_LIMIT:
            # Converted PDFs give almost every paragraph its own shape; keep the common looks.
            kept = sorted(result, key=lambda entry: -entry["count"])[:GROUP_LIMIT]
            self.omitted_groups = len(result) - len(kept)
            result = [entry for entry in result if entry in kept]
        return result

    def tables(self):
        result = []
        for label, element in self.document.ids.items():
            if element.tag != "TABLE":
                continue
            rows, cols = int(element.get("RowCount", "0") or 0), int(element.get("ColCount", "0") or 0)
            if rows == 1 and cols == 1:
                kind = "상자"
            else:
                kind = {"pipe": "표", "html": "합친 칸 표", "frame": "틀 표"}[tr_md.table_mode(self.document, element)]
            size = element.find("SHAPEOBJECT/SIZE")
            position = element.find("SHAPEOBJECT/POSITION")
            sample = ""
            for paragraph in element.iter("P"):
                items = tr_md.paragraph_items(self.document, paragraph, self.labels)
                atoms, _ = tr_md.items_to_atoms(items, self.book, tr_md.dominant_shape(paragraph))
                sample = tr_md.plain_text(atoms).strip()
                if sample:
                    break
            result.append({"id": label, "kind": kind, "rows": rows, "cols": cols,
                           "width_mm": mm(size.get("Width")) if size is not None else None,
                           "inline": position is not None and position.get("TreatAsChar") == "true",
                           "place": self.place(self.carrier(element)), "sample": clean(sample)})
        return result

    def carrier(self, element):
        node = self.parents.get(element)
        while node is not None and node.tag != "P":
            node = self.parents.get(node)
        return node if node is not None else element

    def fonts(self):
        usage = Counter()
        for run in self.document.body.iter("TEXT"):
            length = sum(len("".join(char.itertext())) for char in run.findall("CHAR"))
            if length:
                usage[run.get("CharShape", "0")] += length
        names = Counter()
        for shape_id, count in usage.items():
            shape = self.book.shapes.get(shape_id)
            font = shape.find("FONTID") if shape is not None else None
            name = self.book.faces.get("Hangul", {}).get(font.get("Hangul")) if font is not None else None
            if name:
                names[name] += count
        total = sum(names.values()) or 1
        return [{"name": name, "share": round(count * 100 / total, 1)} for name, count in names.most_common()]

    def objects(self):
        body = self.document.body
        count = lambda tags: sum(1 for node in body.iter() if node.tag in tags)
        return {
            "tables": count({"TABLE"}), "pictures": count({"PICTURE"}), "equations": count({"EQUATION"}),
            "textboxes": sum(1 for node in body.iter() if node.tag in tr_md.SHAPES and tr_md.has_text_frame(node)
                             and node.tag != "CONTAINER"),
            "footnotes": count(set(tr_md.NOTES)), "headers_footers": count(set(tr_md.FURNITURE)),
            "master_pages": count({"MASTERPAGE"}),
        }


def build_profile(document, project_id="", source_name="", classes=None):
    profiler = Profiler(document)
    profile = {
        "version": 1, "project_id": project_id, "source": source_name,
        "pages": profiler.pages(), "fonts": profiler.fonts(), "objects": profiler.objects(),
        "paragraph_styles": profiler.paragraph_groups(), "tables": profiler.tables(),
    }
    if profiler.omitted_groups:
        profile["paragraph_styles_omitted"] = profiler.omitted_groups
    if classes:
        profile["char_classes"] = {cls: profiler.book.describe(cls[1:]) for cls in classes}
    return profile


def exemplar_lines(profile, limit=10):
    """Lines for the 원고 header: which anchors to name for new paragraphs and boxes."""
    lines = []
    seen_roles = set()
    for entry in profile["paragraph_styles"]:
        if entry["place"] in ("각주·미주", "머리말·꼬리말", "바탕쪽") or entry["role"] in seen_roles:
            continue
        if entry["count"] < 2 and not entry["role"].startswith(("제목", "번호", "글머리표")):
            continue
        seen_roles.add(entry["role"])
        description = f"{entry['align']} 정렬, {entry['font']}" if entry.get("align") else entry["font"]
        lines.append(f"   - {entry['role']} ({description}): "
                     f"{{+{entry['example']}}}  예) {entry['sample']}")
        if len(lines) >= limit:
            break
    kinds = {}
    for table in profile["tables"]:
        if table["place"] != "본문":
            continue
        kinds.setdefault(table["kind"], table)
    for kind, table in kinds.items():
        if kind == "상자":
            lines.append(f"   - 상자: ::: 상자 {{+{table['id']}}}  예) {table['sample']}")
        elif kind in ("표", "합친 칸 표"):
            lines.append(f"   - {kind}({table['cols']}열): 표 바로 위 줄에 {{+{table['id']}}}  예) {table['sample']}")
    return lines


def write_profile(path, profile):
    path.write_text(json.dumps(profile, ensure_ascii=False, indent=1), encoding="utf-8")

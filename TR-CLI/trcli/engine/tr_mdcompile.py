"""Turn an edited TR 원고 (원고.md) into TR edit operations.

The original manuscript (exported from the project's HWPML) and the edited one are
parsed with the same reader. Blocks are matched by their {#id} anchors; blocks whose
anchor the AI dropped are matched by position and similarity inside the gap between
anchored neighbours. Then, per container (document body, box, cell, text box, header…):

- changed paragraphs → set_text (run-preserving), page/column breaks → format_paragraph
- new paragraphs → add_paragraphs cloned from an exemplar: {+P0012}, else a neighbour with
  the same heading level / list marker, else a paragraph of that kind nearby
- reordered blocks → move_block (only blocks outside the longest kept order move)
- missing blocks → delete_block when the end mark is present. A partial manuscript
  keeps missing blocks and reports them.
- tables → set_table_rows (cell text, added/removed rows) or a cloned replacement table
"""

import bisect
import difflib
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from .tr_md import cell_paragraphs, grid_of, parse_inline, parse_manuscript, plain_text, walk_nodes
from .tr_mdops import EXACT_OPERATIONS, marker_class, protected

SKIPPED_DIVS = ("각주", "미주", "머리말", "꼬리말", "바탕쪽")
CELL = re.compile(r"칸\s*(\d+)\s*,\s*(\d+)")


@dataclass
class Report:
    changed: int = 0
    added: int = 0
    deleted: int = 0
    moved: int = 0
    tables: int = 0
    format_edits: int = 0
    kept_missing: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    assets: list = field(default_factory=list)
    complete: bool = False
    original_blocks: int = 0

    @property
    def large_deletion(self):
        return self.deleted > max(20, self.original_blocks * 0.3)

    @property
    def empty(self):
        return not (self.changed or self.added or self.deleted or self.moved or self.tables or self.format_edits)

    def summary(self):
        parts = []
        if self.changed:
            parts.append(f"{self.changed}곳 수정")
        if self.added:
            parts.append(f"{self.added}개 추가")
        if self.deleted:
            parts.append(f"{self.deleted}개 삭제")
        if self.moved:
            parts.append(f"{self.moved}개 이동")
        if self.tables:
            parts.append(f"표 {self.tables}개 변경")
        if self.format_edits:
            parts.append(f"서식·메모 명령 {self.format_edits}건")
        return ", ".join(parts) if parts else "바뀐 내용 없음"


# ----------------------------------------------------------------- helpers
def first_word(label):
    return label.split()[0] if label and label.split() else ""


def inline_key(text):
    """Comparable form of an inline text: equal keys print the same in Hangul."""
    return tuple((atom.kind, atom.key, atom.marks, atom.cls, atom.style) for atom in parse_inline((text or "").strip()))


def same_inline(a, b):
    return a == b or inline_key(a) == inline_key(b)


def cell_key(text):
    return tuple(inline_key(part) for part in cell_paragraphs(text or ""))


def similarity(a, b):
    if a == b:
        return 1.0
    if not a or not b:
        return 0.0
    matcher = difflib.SequenceMatcher(None, a, b, autojunk=False)
    if matcher.real_quick_ratio() < 0.3:
        return matcher.real_quick_ratio() * 0.5
    return matcher.ratio()


def node_text(node):
    if node.kind == "para":
        return plain_text(parse_inline(node.text))
    if node.kind == "table":
        return " ".join(plain_text(parse_inline(cell["text"].replace("<br>", " ")))
                        for row in node.rows or [] for cell in row)
    if node.kind == "div":
        return " ".join(node_text(child) for child in node.children)[:600]
    if node.kind == "image":
        return node.alt
    return ""


def cell_container(div, parent_key):
    match = CELL.match(div.label)
    return f"{parent_key}:{match.group(1)},{match.group(2)}" if match and parent_key else None


def sequence(container):
    """Block children of a container that take part in its order."""
    result = []
    for child in container.children:
        if child.kind == "div" and (child.label.startswith(SKIPPED_DIVS) or child.label.startswith("칸")
                                    or (child.ident or "")[:1] in ("F", "H", "M")):
            continue
        result.append(child)
    return result


def rows_of(placed, count):
    rows = [[] for _ in range(count)]
    for r, c, rowspan, colspan, text in placed:
        while r >= len(rows):
            rows.append([])
        rows[r].append((c, rowspan, colspan, text))
    return rows


def longest_increasing(values):
    """Indexes of a longest strictly increasing subsequence; negative values never take part."""
    tails, tail_values, previous = [], [], [None] * len(values)
    for index, value in enumerate(values):
        if value < 0:
            continue
        slot = bisect.bisect_left(tail_values, value)
        if slot > 0:
            previous[index] = tails[slot - 1]
        if slot == len(tails):
            tails.append(index)
            tail_values.append(value)
        else:
            tails[slot] = index
            tail_values[slot] = value
    result = []
    index = tails[-1] if tails else None
    while index is not None:
        result.append(index)
        index = previous[index]
    return result[::-1]


class Index:
    """The original manuscript: nodes by id, containers by key, document order."""

    def __init__(self, root):
        self.nodes, self.order, self.container_of = {}, {}, {}
        self.containers = {"body": root}
        self._walk(root, "body")

    def _walk(self, container, key):
        for child in container.children:
            if child.anchor and child.ident not in self.nodes:
                self.nodes[child.ident] = child
                self.order[child.ident] = len(self.order)
                self.container_of[child.ident] = key
            if child.kind != "div":
                continue
            if child.label.startswith("칸"):
                cell = cell_container(child, key)
                if cell:
                    self.containers[cell] = child
                    self._walk(child, cell)
            elif child.anchor:
                self.containers[child.ident] = child
                self._walk(child, child.ident)


# ----------------------------------------------------------------- compiler
class Compiler:
    def __init__(self, document, original_md, edited_md):
        self.document = document
        self.original_root, self.original_info = parse_manuscript(original_md)
        self.edited_root, self.edited_info = parse_manuscript(edited_md)
        self.index = Index(self.original_root)
        self.report = Report(complete=self.edited_info["complete"], original_blocks=len(self.index.nodes))
        self.ops_text, self.ops_structure, self.deletes = [], [], []
        self.counter = 0
        self.matched = {}            # id(edited node) -> original id
        self.claimed = set()
        self.edited_key = {}         # id(edited div) -> container key
        self.inferred = set()
        self.new_kinds = {}          # new id -> paragraph / table / picture
        self.new_order = {}          # new id -> document order near which it was created
        self.replaced = {}           # table id -> replacement table id
        self.remaining = {}
        self.info_cache = {}
        self.parents = {child: parent for parent in document.root.iter() for child in parent}

    # -- entry point
    def compile(self):
        edited_id, original_id = self.edited_info["project_id"], self.original_info["project_id"]
        if edited_id and original_id and edited_id != original_id:
            raise ValueError("이 원고는 다른 TR 프로젝트에서 나온 것입니다. 원고 맨 위의 프로젝트 번호를 확인해 주세요.")
        self.resolve_duplicates()
        self.assign_keys(self.edited_root, "body")
        edited_containers = {"body": self.edited_root}
        for node in walk_nodes(self.edited_root):
            key = self.edited_key.get(id(node))
            if key and key not in edited_containers:
                edited_containers[key] = node
                if key not in self.index.containers:
                    self.warn(f"{node.line}번째 줄: 원본 표 {key.split(':')[0]}에 없는 칸({node.label})은 반영하지 못했습니다.")
        pairs = [(key, sequence(original), sequence(edited_containers[key]))
                 for key, original in self.index.containers.items() if key in edited_containers]
        for _, _, edited_seq in pairs:
            self.match_anchors(edited_seq)
        for _, original_seq, edited_seq in pairs:
            self.match_gaps(original_seq, edited_seq)
        for key, original_seq, edited_seq in pairs:
            self.container_ops(key, original_seq, edited_seq)
        self.deletions(pairs)
        deletes = [operation for _, operation in sorted(self.deletes, key=lambda item: item[0])]
        operations = self.ops_text + self.ops_structure + deletes
        exact = (self.original_info["version"] or 1) >= 2
        for operation in operations:
            operation.pop("_chain", None)
            if exact and operation["op"] in EXACT_OPERATIONS:
                operation["exact"] = True
        format_edits = self.edited_info["format_edits"]
        if format_edits:
            operations.extend(format_edits)
            self.report.format_edits = len(format_edits)
        seen = set()
        self.report.warnings = [w for w in self.report.warnings if not (w in seen or seen.add(w))]
        return operations, self.report

    def warn(self, message):
        self.report.warnings.append(message)

    def new_id(self, kind, near=None):
        self.counter += 1
        ident = f"N{self.counter}"
        self.new_kinds[ident] = kind
        self.new_order[ident] = self.order_of(near)
        return ident

    def order_of(self, ident):
        if ident is None:
            return 0
        if ident in self.index.order:
            return self.index.order[ident]
        return self.new_order.get(ident, 0)

    # -- anchors and containers
    def resolve_duplicates(self):
        seen = defaultdict(list)
        for node in walk_nodes(self.edited_root):
            if node.anchor and node.anchor[0] == "#":
                seen[node.ident].append(node)
        for ident, nodes in seen.items():
            original = self.index.nodes.get(ident)
            if original is None:
                exists = self.document.ids.get(ident) is not None
                for node in nodes:
                    node.anchor = ("+", ident) if exists else None
                continue
            if len(nodes) == 1:
                continue
            reference = node_text(original)
            candidates = [node for node in nodes if self.compatible(original, node)] or nodes
            best = max(candidates, key=lambda node: similarity(node_text(node), reference))
            for node in nodes:
                if node is not best:
                    node.anchor = ("+", ident)

    def assign_keys(self, container, key):
        self.edited_key[id(container)] = key
        for child in container.children:
            if child.kind != "div":
                continue
            if child.label.startswith("칸"):
                child_key = cell_container(child, key)
            elif child.anchor and child.anchor[0] == "#" and child.ident in self.index.containers:
                child_key = child.ident
            elif child.anchor is None:
                child_key = self.infer_key(child)
            else:
                child_key = None
            self.assign_keys(child, child_key)

    def infer_key(self, div):
        votes = Counter()
        for node in walk_nodes(div):
            if node is div or not node.anchor or node.anchor[0] != "#":
                continue
            key = self.index.container_of.get(node.ident)
            if key and key != "body":
                votes[key.split(":")[0]] += 1
        for key, _ in votes.most_common():
            original = self.index.containers.get(key)
            if original is not None and key not in self.inferred and first_word(original.label) == first_word(div.label):
                self.inferred.add(key)
                return key
        return None

    @staticmethod
    def compatible(original, edited):
        if original.kind != edited.kind:
            return False
        return original.kind != "div" or first_word(original.label) == first_word(edited.label)

    def match_anchors(self, edited_seq):
        for node in edited_seq:
            ident = None
            if node.anchor and node.anchor[0] == "#":
                ident = node.ident
            elif node.kind == "div" and node.anchor is None:
                ident = self.edited_key.get(id(node))
            original = self.index.nodes.get(ident) if ident else None
            if original is not None and ident not in self.claimed and self.compatible(original, node):
                self.matched[id(node)] = ident
                self.claimed.add(ident)

    def match_gaps(self, original_seq, edited_seq):
        """Pair unanchored edited blocks with unclaimed originals between matched neighbours."""
        position = {node.ident: index for index, node in enumerate(original_seq) if node.anchor}
        gap, last = [], -1

        def settle(upper):
            originals = [node for node in original_seq[last + 1:upper]
                         if node.anchor and node.ident not in self.claimed]
            edits = [node for node in gap if node.anchor is None and id(node) not in self.matched]
            if originals and edits:
                self.pair(originals, edits)

        for node in edited_seq:
            ident = self.matched.get(id(node))
            if ident is not None and ident in position and position[ident] > last:
                settle(position[ident])
                gap, last = [], position[ident]
            else:
                gap.append(node)
        settle(len(original_seq))

    def pair(self, originals, edits):
        if len(originals) == len(edits) and all(self.compatible(o, e) for o, e in zip(originals, edits)):
            for original, edited in zip(originals, edits):
                self.matched[id(edited)] = original.ident
                self.claimed.add(original.ident)
            return
        start = 0
        for edited in edits:
            target = node_text(edited)
            best, best_score = None, 0.0
            for index in range(start, len(originals)):
                original = originals[index]
                if original.ident in self.claimed or not self.compatible(original, edited):
                    continue
                score = similarity(node_text(original), target)
                if score > best_score:
                    best, best_score = index, score
            if best is not None and best_score >= 0.5:
                self.matched[id(edited)] = originals[best].ident
                self.claimed.add(originals[best].ident)
                start = best + 1

    # -- document facts
    def element(self, ident):
        return self.document.ids.get(ident)

    def carrier_of(self, element):
        node = element
        while node is not None and node.tag != "P":
            node = self.parents.get(node)
        return node

    def paragraph_label(self, ident):
        """The paragraph that holds a block (the block itself when it is a paragraph)."""
        element = self.element(ident)
        if element is None:
            return None
        if element.tag == "P":
            return ident
        return self.document.labels.get(self.carrier_of(element))

    def implicit(self, paragraph):
        """A carrier paragraph with no text of its own and a single object."""
        for run in paragraph.findall("TEXT"):
            for char in run.findall("CHAR"):
                if (char.text or "").strip() or any((child.tail or "").strip() for child in char):
                    return False
        controls = [child for run in paragraph.findall("TEXT") for child in run if child.tag != "CHAR"]
        return len(controls) == 1

    def is_protected(self, ident):
        label = self.paragraph_label(ident)
        element = self.element(label) if label else None
        return element is not None and protected(element)

    def movable(self, ident, key):
        element = self.element(ident)
        if element is None:
            return False
        paragraph = element if element.tag == "P" else self.carrier_of(element)
        if paragraph is None or protected(paragraph):
            return False
        if paragraph is not element and not self.implicit(paragraph):
            return False
        parent = self.parents.get(paragraph)
        if parent is None:
            return False
        count = self.remaining.setdefault(id(parent), len(parent.findall("P")))
        if count <= 1:
            return False
        if self.index.container_of.get(ident) != key:
            self.remaining[id(parent)] = count - 1
        return True

    # -- per container
    def container_ops(self, key, original_seq, edited_seq):
        positions = {node.ident: index for index, node in enumerate(original_seq) if node.anchor}
        for node in edited_seq:
            ident = self.matched.get(id(node))
            if ident is None:
                continue
            original = self.index.nodes[ident]
            if node.kind == "para":
                self.paragraph_edit(ident, original, node)
                continue
            if node.kind == "table":
                self.table_edit(ident, original, node)
            self.break_edit(ident, original, node)
        kept = [(index, self.matched[id(node)]) for index, node in enumerate(edited_seq) if id(node) in self.matched]
        values = [positions.get(ident, -1) for _, ident in kept]
        stable = {kept[i][1] for i in longest_increasing(values)}
        placed = []
        for index, node in enumerate(edited_seq):
            ident = self.matched.get(id(node))
            if ident is None:
                placed.extend(self.new_block(node, placed, edited_seq, index, original_seq, key, stable))
                continue
            if ident not in stable:
                anchor, position = self.anchor_for(placed, edited_seq, index, original_seq, stable)
                if ident in self.replaced or anchor is None or not self.movable(ident, key):
                    self.warn(f"{ident}: 옮길 수 없는 블록이라 제자리에 두었습니다.")
                else:
                    self.ops_structure.append({"op": "move_block", "target": ident,
                                               "anchor": anchor, "position": position})
                    self.report.moved += 1
            placed.append(self.replaced.get(ident, ident))

    def anchor_for(self, placed, edited_seq, index, original_seq, stable):
        if placed:
            return placed[-1], "after"
        for node in edited_seq[index + 1:]:
            ident = self.matched.get(id(node))
            if ident in stable:
                return self.replaced.get(ident, ident), "before"
        for node in original_seq:
            if node.anchor and node.ident not in self.claimed:
                return node.ident, "before"
        return None, "after"

    # -- paragraphs
    def paragraph_edit(self, ident, original, node):
        if not same_inline(node.text, original.text):
            self.ops_text.append({"op": "set_text", "target": ident, "text": node.text})
            self.report.changed += 1
        self.break_edit(ident, original, node)
        if node.heading != original.heading or node.prefix != original.prefix:
            like = self.style_exemplar(node, ident)
            if like:
                self.ops_text.append({"op": "set_style", "target": ident, "like": like})
                self.report.changed += 1
            else:
                self.warn(f"{ident}: 바꾼 제목 수준·번호 모양과 같은 원본 문단이 없어 문단 모양은 그대로 두었습니다.")

    def break_edit(self, ident, original, node):
        if (node.page_break, node.column_break) == (original.page_break, original.column_break):
            return
        target = self.paragraph_label(ident)
        if target is None:
            return
        self.ops_text.append({"op": "format_paragraph", "target": target,
                              "page_break": node.page_break, "column_break": node.column_break})
        self.report.changed += 1

    def info(self, ident):
        cached = self.info_cache.get(ident)
        if cached is None:
            original = self.index.nodes[ident]
            cached = (original.heading, original.prefix, marker_class(plain_text(parse_inline(original.text))))
            self.info_cache[ident] = cached
        return cached

    def paragraphs(self, predicate):
        return [ident for ident, node in self.index.nodes.items()
                if node.kind == "para" and node.text and predicate(ident)]

    def nearest(self, idents, reference):
        return min(idents, key=lambda ident: abs(self.index.order[ident] - reference), default=None)

    def style_exemplar(self, node, exclude):
        wanted = (node.heading, node.prefix, marker_class(plain_text(parse_inline(node.text))))
        pool = self.paragraphs(lambda ident: ident != exclude and self.info(ident) == wanted)
        if not pool:
            pool = self.paragraphs(lambda ident: ident != exclude and self.info(ident)[:2] == wanted[:2])
        return self.nearest(pool, self.order_of(exclude))

    def paragraph_exemplar(self, node, key, edited_seq, index):
        """Original paragraph whose look a new paragraph copies."""
        if node.anchor and node.anchor[0] == "+":
            element = self.element(node.ident)
            if element is not None and element.tag == "P":
                return node.ident
        wanted = (node.heading, node.prefix, marker_class(plain_text(parse_inline(node.text))))
        neighbours = []
        for other in list(reversed(edited_seq[:index])) + list(edited_seq[index + 1:]):
            if other.kind != "para":
                continue
            ident = self.matched.get(id(other))
            if ident is None and other.anchor and other.anchor[0] == "+":
                ident = other.ident
            if ident in self.index.nodes and self.index.nodes[ident].kind == "para":
                neighbours.append(ident)
        reference = self.order_of(neighbours[0]) if neighbours else 0
        for ident in neighbours:
            if self.info(ident) == wanted and self.index.nodes[ident].text:
                return ident
        local = self.paragraphs(lambda ident: self.index.container_of.get(ident) == key and self.info(ident) == wanted)
        if local:
            return self.nearest(local, reference)
        plain = wanted == (0, "", "")
        if not plain:
            anywhere = self.paragraphs(lambda ident: self.info(ident) == wanted)
            if not anywhere:
                anywhere = self.paragraphs(lambda ident: self.info(ident)[:2] == wanted[:2])
            if anywhere:
                return self.nearest(anywhere, reference)
            if node.heading or node.prefix:
                self.warn(f"{node.line}번째 줄: 같은 제목 수준·번호 모양의 원본 문단이 없어 본문 모양으로 넣었습니다.")
        for ident in neighbours:
            if self.info(ident) == (0, "", "") and self.index.nodes[ident].text:
                return ident
        if neighbours:
            return neighbours[0]
        local = self.paragraphs(lambda ident: self.index.container_of.get(ident) == key)
        if local:
            return self.nearest(local, reference)
        body = self.paragraphs(lambda ident: self.info(ident) == (0, "", ""))
        return self.nearest(body, reference) if body else None

    # -- new blocks
    def new_block(self, node, placed, edited_seq, index, original_seq, key, stable):
        anchor, position = self.anchor_for(placed, edited_seq, index, original_seq, stable)
        if anchor is None:
            self.warn(f"{node.line}번째 줄: 넣을 자리를 찾지 못해 건너뛰었습니다.")
            return []
        if position == "before" and self.is_protected(anchor):
            self.warn(f"{node.line}번째 줄: 구역 첫 문단 앞에는 넣을 수 없어 그 문단 바로 뒤에 넣었습니다.")
        if position == "after" and self.splits_carrier(anchor, edited_seq, index):
            self.warn(f"{node.line}번째 줄: {anchor} 문단과 그 문단에 붙은 표·상자 사이에는 넣을 수 없어 "
                      "표·상자 뒤에 넣었습니다.")
        if node.kind == "para":
            created = self.new_paragraph(node, anchor, position, key, edited_seq, index)
        elif node.kind == "table":
            created = self.new_table(node, anchor, position)
        elif node.kind == "image":
            created = self.new_image(node, anchor, position)
        elif node.kind == "div" and first_word(node.label) == "상자":
            created = self.new_box(node, anchor, position)
        elif node.kind == "div" and first_word(node.label) == "표":
            return self.new_frame(node, anchor, position, key)
        elif node.kind == "div" and first_word(node.label) in SKIPPED_DIVS:
            self.warn(f"{node.line}번째 줄: 새 {first_word(node.label)}은(는) 만들 수 없어 건너뛰었습니다.")
            created = None
        else:
            return self.flatten(node, anchor, position, key)
        return [created] if created else []

    def splits_carrier(self, anchor, edited_seq, index):
        """True when the next block after a new one is an object held by the anchor paragraph."""
        element = self.element(anchor)
        if element is None or element.tag != "P":
            return False
        for node in edited_seq[index + 1:]:
            ident = self.matched.get(id(node))
            if ident is None:
                continue
            block = self.element(ident)
            return block is not None and block.tag != "P" and self.carrier_of(block) is element
        return False

    def chain(self, anchor, position, spec, ident):
        last = self.ops_structure[-1] if self.ops_structure else None
        if last and last["op"] == "add_paragraphs" and last.get("_chain") == anchor and position == "after":
            last["paragraphs"].append(spec)
            last["ids"].append(ident)
            last["_chain"] = ident
        else:
            self.ops_structure.append({"op": "add_paragraphs", "target": anchor, "position": position,
                                       "paragraphs": [spec], "ids": [ident], "_chain": ident})

    def new_paragraph(self, node, anchor, position, key, edited_seq, index):
        like = self.paragraph_exemplar(node, key, edited_seq, index)
        if like is None:
            self.warn(f"{node.line}번째 줄: 본뜰 문단이 없어 건너뛰었습니다.")
            return None
        ident = self.new_id("paragraph", anchor)
        spec = {"text": node.text, "like": like}
        if node.page_break:
            spec["page_break"] = True
        if node.column_break:
            spec["column_break"] = True
        self.chain(anchor, position, spec, ident)
        self.report.added += 1
        return ident

    def flatten(self, node, anchor, position, key):
        """A block TR cannot create (a new text box…): keep its paragraphs as body paragraphs."""
        self.warn(f"{node.line}번째 줄: 새 '{node.label or node.kind}'은(는) 만들 수 없어 안의 문단만 본문에 넣었습니다.")
        created = []
        paragraphs = [child for child in walk_nodes(node) if child.kind == "para"]
        for number, child in enumerate(paragraphs):
            like = None
            if child.anchor:
                element = self.element(child.ident)
                like = child.ident if element is not None and element.tag == "P" else None
            like = like or self.paragraph_exemplar(child, key, paragraphs, number)
            if like is None:
                continue
            ident = self.new_id("paragraph", anchor)
            self.chain(anchor, position, {"text": child.text, "like": like}, ident)
            anchor, position = ident, "after"
            created.append(ident)
            self.report.added += 1
        return created

    def kind_of(self, ident):
        original = self.index.nodes.get(ident)
        if original is None:
            return None
        if original.kind == "table":
            return "table"
        return {"상자": "box", "표": "frame"}.get(first_word(original.label))

    def table_like(self, node, columns, anchor, kind):
        """Original table to clone for a new one; kind is table (grid), box (1×1) or frame."""
        if node.anchor:
            element = self.element(node.ident)
            found = self.kind_of(node.ident)
            if element is not None and element.tag == "TABLE" and (found == "box") == (kind == "box"):
                return node.ident
        reference = self.order_of(anchor)
        best, best_score = None, None
        for ident in self.index.nodes:
            element = self.element(ident)
            found = self.kind_of(ident)
            if element is None or element.tag != "TABLE" or found is None or (kind == "box") != (found == "box"):
                continue
            cols = int(element.get("ColCount", "0") or 0)
            score = (found != kind, cols != columns, abs(self.index.order[ident] - reference))
            if best is None or score < best_score:
                best, best_score = ident, score
        return best

    def add_table_op(self, anchor, position, like, cells, near):
        ident = self.new_id("table", near)
        self.ops_structure.append({"op": "add_table", "target": anchor, "position": position,
                                   "like": like, "cells": cells, "id": ident})
        self.report.added += 1
        return ident

    def plain_table(self, anchor, position, cells):
        target, where = self.paragraph_target(anchor, position)
        if target is None:
            self.warn("새 표를 넣을 문단을 찾지 못해 건너뛰었습니다.")
            return None
        flat = [["\n".join(plain_text(parse_inline(text if isinstance(text, str) else text.get("text", ""))).strip()
                           for text in cell) for cell in row] for row in cells]
        ident = self.new_id("table", anchor)
        self.ops_structure.append({"op": "insert_table", "target": target, "position": where,
                                   "cells": flat, "header_row": len(flat) > 1, "id": ident})
        self.report.added += 1
        return ident

    def grid_cells(self, node):
        placed = grid_of(node.rows or [])
        if not placed:
            return None
        rows = 1 + max(r + rs - 1 for r, _, rs, _, _ in placed)
        cols = 1 + max(c + cs - 1 for _, c, _, cs, _ in placed)
        if any(rs > 1 or cs > 1 for _, _, rs, cs, _ in placed):
            self.warn(f"{node.line}번째 줄: 새 표의 합친 칸은 나누어 넣었습니다(글은 첫 칸에).")
        cells = [[[""] for _ in range(cols)] for _ in range(rows)]
        for r, c, _, _, text in placed:
            cells[r][c] = cell_paragraphs(text)
        return cells

    def new_table(self, node, anchor, position):
        cells = self.grid_cells(node)
        if not cells:
            return None
        like = self.table_like(node, len(cells[0]), anchor, "table")
        self.report.tables += 1
        if like:
            return self.add_table_op(anchor, position, like, cells, anchor)
        return self.plain_table(anchor, position, cells)

    def paragraph_specs(self, container):
        specs = []
        for child in container.children:
            if child.kind == "para":
                spec = {"text": child.text}
                if child.anchor:
                    element = self.element(child.ident)
                    if element is not None and element.tag == "P":
                        spec["like"] = child.ident
                specs.append(spec)
            else:
                self.warn(f"{child.line}번째 줄: 새 상자·칸 안의 표나 상자는 아직 만들 수 없어 건너뛰었습니다.")
        return specs or [{"text": ""}]

    def new_box(self, node, anchor, position):
        paragraphs = self.paragraph_specs(node)
        like = self.table_like(node, 1, anchor, "box")
        if like:
            return self.add_table_op(anchor, position, like, [[paragraphs]], anchor)
        return self.plain_table(anchor, position, [[paragraphs]])

    def new_frame(self, node, anchor, position, key):
        cells = {}
        for child in node.children:
            match = CELL.match(child.label) if child.kind == "div" else None
            if match:
                cells[(int(match.group(1)), int(match.group(2)))] = self.paragraph_specs(child)
        if not cells:
            return self.flatten(node, anchor, position, key)
        rows = max(r for r, _ in cells)
        cols = max(c for _, c in cells)
        grid = [[cells.get((r, c), [""]) for c in range(1, cols + 1)] for r in range(1, rows + 1)]
        like = self.table_like(node, cols, anchor, "frame")
        self.report.tables += 1
        created = self.add_table_op(anchor, position, like, grid, anchor) if like \
            else self.plain_table(anchor, position, grid)
        return [created] if created else []

    def paragraph_target(self, anchor, position):
        """insert_image / insert_table need a paragraph to stand next to."""
        if anchor in self.new_kinds:
            return (anchor, position) if self.new_kinds[anchor] == "paragraph" else (None, position)
        label = self.paragraph_label(anchor)
        if label is None:
            return None, position
        if position == "before" and protected(self.element(label)):
            position = "after"
        return label, position

    def new_image(self, node, anchor, position):
        target, where = self.paragraph_target(anchor, position)
        if target is None:
            self.warn(f"{node.line}번째 줄: 그림을 넣을 문단을 찾지 못해 건너뛰었습니다.")
            return None
        name = Path(node.path.replace("\\", "/")).name
        if not name:
            self.warn(f"{node.line}번째 줄: 그림 파일 이름이 없어 건너뛰었습니다.")
            return None
        ident = self.new_id("picture", anchor)
        self.ops_structure.append({"op": "insert_image", "target": target, "asset": name,
                                   "position": where, "id": ident})
        self.report.assets.append(node.path)
        self.report.added += 1
        return ident

    # -- tables
    def table_edit(self, ident, original, node):
        old = grid_of(original.rows or [])
        new = grid_of(node.rows or [])
        old_keys = [(r, c, rs, cs, cell_key(text)) for r, c, rs, cs, text in old]
        new_keys = [(r, c, rs, cs, cell_key(text)) for r, c, rs, cs, text in new]
        if old_keys == new_keys:
            return
        if not new:
            self.warn(f"{ident}: 빈 표로 바꾼 편집은 반영하지 않았습니다. 표를 지우려면 표 전체를 지우세요.")
            return
        old_rows = rows_of(old, len(original.rows or []))
        new_rows = rows_of(new, len(node.rows or []))
        layout = lambda placed: [(r, c, rs, cs) for r, c, rs, cs, _ in placed]
        plan = self.row_specs(old_rows, new_rows)
        if layout(old) == layout(new):
            specs, changed = [], 0
            for number, (old_row, new_row) in enumerate(zip(old_rows, new_rows), 1):
                cells = {str(c + 1): cell_paragraphs(text) for (c, _, _, text), (_, _, _, before)
                         in zip(new_row, old_row) if cell_key(text) != cell_key(before)}
                changed += len(cells)
                specs.append({"row": number, "cells": cells} if cells else {"row": number})
            # Rows deleted and added in equal number keep the layout; prefer the row plan
            # when it rewrites fewer cells, so each row keeps its own formatting.
            columns = max((len(row) for row in new_rows), default=1)
            if plan is None or plan[3] + (plan[1] + plan[2]) * columns >= changed:
                self.ops_text.append({"op": "set_table_rows", "target": ident, "rows": specs})
                self.report.changed += changed
                self.report.tables += 1
                return
        if plan is not None:
            specs, added, deleted, changed = plan
            self.ops_text.append({"op": "set_table_rows", "target": ident, "rows": specs})
            self.report.added += added
            self.report.deleted += deleted
            self.report.changed += changed
            self.report.tables += 1
            return
        if any(rs > 1 or cs > 1 for _, _, rs, cs, _ in new):
            self.warn(f"{ident}: 합친 칸의 배치를 바꾼 표 편집은 반영하지 못했습니다. 칸 글만 고쳐 주세요.")
            return
        cells = self.grid_cells(node)
        replacement = self.add_table_op(ident, "after", ident, cells, ident)
        self.report.added -= 1
        self.replaced[ident] = replacement
        self.deletes.append((0, {"op": "delete_block", "target": ident}))
        self.report.tables += 1

    def row_specs(self, old_rows, new_rows):
        """Row plan for a table whose rows were added or removed (each row keeps a known layout)."""
        shape = lambda row: tuple((c, rs, cs) for c, rs, cs, _ in row)
        keys = lambda row: tuple(cell_key(text) for *_, text in row)
        old_shapes = [shape(row) for row in old_rows]
        if any(shape(row) not in old_shapes for row in new_rows):
            return None
        matcher = difflib.SequenceMatcher(None, [keys(row) for row in old_rows], [keys(row) for row in new_rows],
                                          autojunk=False)
        specs, added, deleted, changed = [], 0, 0, 0
        last_kept = None
        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if tag == "equal":
                specs.extend({"row": i1 + offset + 1} for offset in range(i2 - i1))
                last_kept = i2 - 1
                continue
            pairs = {}
            if tag == "replace":
                for offset in range(min(i2 - i1, j2 - j1)):
                    if shape(old_rows[i1 + offset]) == shape(new_rows[j1 + offset]):
                        pairs[j1 + offset] = i1 + offset
            deleted += (i2 - i1) - len(pairs)
            for j in range(j1, j2):
                new_row = new_rows[j]
                if j in pairs:
                    i = pairs[j]
                    cells = {str(c + 1): cell_paragraphs(text) for (c, _, _, text), (_, _, _, before)
                             in zip(new_row, old_rows[i]) if cell_key(text) != cell_key(before)}
                    changed += len(cells)
                    specs.append({"row": i + 1, "cells": cells} if cells else {"row": i + 1})
                    last_kept = i
                    continue
                like = None
                for candidate in ([last_kept] if last_kept is not None else []) + list(range(len(old_rows))):
                    if old_shapes[candidate] == shape(new_row) and \
                            not any(rs > 1 for _, rs, _, _ in old_rows[candidate]):
                        like = candidate
                        break
                if like is None:
                    return None
                specs.append({"like": like + 1, "cells": [cell_paragraphs(text) for *_, text in new_row]})
                added += 1
        if not self.rows_keep_merges(old_rows, specs):
            return None
        return specs, added, deleted, changed

    @staticmethod
    def rows_keep_merges(old_rows, specs):
        kept = [spec["row"] for spec in specs if "row" in spec]
        order = [spec.get("row") for spec in specs]
        for r, row in enumerate(old_rows):
            for _, rowspan, _, _ in row:
                if rowspan <= 1:
                    continue
                block = list(range(r + 1, r + rowspan + 1))
                present = [number for number in block if number in kept]
                if present and present != block:
                    return False
                if present:
                    at = order.index(block[0])
                    if order[at:at + rowspan] != block:
                        return False
        return True

    # -- deletions
    def deletions(self, pairs):
        from .tr_objects import can_delete_object

        complete = self.report.complete
        for _, original_seq, _ in pairs:
            for node in original_seq:
                if not node.anchor or node.ident in self.claimed:
                    continue
                ident = node.ident
                if not complete:
                    self.report.kept_missing.append(ident)
                    continue
                element = self.element(ident)
                if element is None:
                    continue
                if element.tag == "P":
                    if self.carries_kept_block(element):
                        if node.text:
                            self.ops_text.append({"op": "set_text", "target": ident, "text": ""})
                            self.report.changed += 1
                        continue
                    self.deletes.append((1, {"op": "delete_block", "target": ident}))
                elif can_delete_object(element, self.parents.get(element)):
                    self.deletes.append((0, {"op": "delete_block", "target": ident}))
                else:
                    self.warn(f"{ident}: 지울 수 없는 개체라 남겨 두었습니다.")
                    continue
                self.report.deleted += 1

    def carries_kept_block(self, paragraph):
        for run in paragraph.findall("TEXT"):
            for child in run:
                label = self.document.labels.get(child)
                if label and label in self.claimed:
                    return True
        return False


def compile_manuscript(document, original_md, edited_md):
    """Return (operations, report) that turn the original manuscript into the edited one."""
    return Compiler(document, original_md, edited_md).compile()


def manuscript_request(document, original_md, edited_md, project_id):
    """An ordinary TR edit request plus the comparison report (summary and warnings)."""
    operations, report = compile_manuscript(document, original_md, edited_md)
    return {"version": 1, "project_id": project_id, "operations": operations, "notes": []}, report


def report_lines(report):
    """Human-readable lines describing what the comparison did and what it could not do."""
    lines = [f"원고 비교: {report.summary()}"]
    if report.kept_missing:
        lines.append(f"원고에 보이지 않는 문단·표 {len(report.kept_missing)}개는 지우지 않고 남겼습니다 "
                     "(원고 끝 표시가 없어 일부만 돌려준 원고로 보았습니다).")
    lines.extend(report.warnings)
    return lines

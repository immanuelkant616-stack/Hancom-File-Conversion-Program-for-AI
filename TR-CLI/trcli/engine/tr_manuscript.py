"""원고.md workflow: write the manuscript and format profile, read a returned manuscript.

export:  원고.md (for the AI), .tr/manuscript.md (untouched copy, the reference for
         comparison) and 양식프로필.json (page setup, fonts, paragraph/table exemplars).
return:  the edited 원고 is compared with the untouched copy and turned into ordinary
         TR operations, which apply_project then applies to the original HWPML.
"""

import re
import shutil
from pathlib import Path

from . import tr_md
from .tr_core import LOCAL, Document, read_json
from .tr_mdcompile import manuscript_request
from .tr_formatting import native_format_profile
from .tr_profile import build_profile, exemplar_lines, write_profile

MANUSCRIPT = tr_md.MANUSCRIPT        # 원고.md
ORIGINAL = tr_md.ORIGINAL            # .tr/manuscript.md
PROFILE = tr_md.PROFILE              # 양식프로필.json
PROJECT_ID = re.compile(r"<!--\s*TR 원고[^\n]*?프로젝트\s+([0-9a-fA-F-]{8,})")
ANCHOR_LINE = re.compile(r"\{\s*#\s*[PT]\d{4}\s*\}[ \t]*$", re.M)


class LargeDeletion(ValueError):
    """The returned manuscript lacks many original blocks; the user should confirm first."""

    def __init__(self, report):
        super().__init__(
            f"돌려받은 원고에서 원본 문단·표 {report.deleted}개가 빠져 있습니다 "
            f"(원본 {report.original_blocks}개). AI가 원고를 줄여서 돌려준 것은 아닌지 확인해 주세요.")
        self.report = report


def write_manuscript(folder, document, project_id, source_name, *, keep_existing=False):
    """Write 원고.md, its untouched copy and 양식프로필.json into a project folder."""
    folder = Path(folder)
    profile = build_profile(document, project_id, source_name)
    text, writer = tr_md.export_manuscript(document, project_id, source_name, exemplar_lines(profile))
    if writer.used_classes:
        profile["char_classes"] = {cls: writer.book.describe(cls[1:])
                                   for cls in sorted(writer.used_classes, key=lambda name: int(name[1:]))}
    profile["manuscript"] = dict(writer.stats)
    profile["native_format"] = native_format_profile(document)
    (folder / LOCAL).mkdir(exist_ok=True)
    (folder / LOCAL / ORIGINAL).write_text(text, encoding="utf-8")
    if not (keep_existing and (folder / MANUSCRIPT).exists()):
        (folder / MANUSCRIPT).write_text(text, encoding="utf-8")
    if not (keep_existing and (folder / PROFILE).exists()):
        write_profile(folder / PROFILE, profile)
    return writer.stats


def ensure_manuscript(project):
    """원고.md for a project; projects made before the manuscript existed get one now."""
    project = Path(project)
    path, original = project / MANUSCRIPT, project / LOCAL / ORIGINAL
    if original.is_file():
        if not path.is_file():
            shutil.copyfile(original, path)
        return path
    meta = read_json(project / LOCAL / "project.json")
    document = Document.read(project / LOCAL / "source.xml", project)
    write_manuscript(project, document, meta["project_id"], meta.get("source_name", ""), keep_existing=True)
    return path


def read_text(path):
    data = Path(path).read_bytes()
    for encoding in ("utf-8-sig", "utf-16"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ValueError("원고를 UTF-8로 저장한 뒤 다시 놓아 주세요.")


def looks_like_manuscript(text):
    head = text.lstrip("﻿")
    stripped = head.strip()
    if stripped.startswith("{") and '"operations"' in stripped:
        return False
    last_line = tr_md.strip_fences(head).rstrip().rsplit("\n", 1)[-1].strip()
    if (last_line == tr_md.END_MARK
            or any(line.lstrip().startswith(tr_md.HEAD_MARK) for line in head[:6000].splitlines())):
        return True
    return len(ANCHOR_LINE.findall(head)) >= 3


def manuscript_project_id(text):
    match = PROJECT_ID.search(text[:6000])
    return match.group(1) if match else None


def compile_for_project(project, edited_text, *, allow_large_delete=False):
    """(request, report) turning the project's original into the edited manuscript."""
    project = Path(project)
    meta = read_json(project / LOCAL / "project.json")
    ensure_manuscript(project)
    original = (project / LOCAL / ORIGINAL).read_text(encoding="utf-8")
    document = Document.read(project / LOCAL / "source.xml", project)
    request, report = manuscript_request(document, original, edited_text, meta["project_id"])
    if report.large_deletion and not allow_large_delete:
        raise LargeDeletion(report)
    return request, report

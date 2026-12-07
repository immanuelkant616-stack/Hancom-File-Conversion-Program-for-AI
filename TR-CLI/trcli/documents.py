"""Shared file operations used by the CLI and the MCP tools."""

import os
from dataclasses import dataclass
from itertools import count
from pathlib import Path
from xml.etree.ElementTree import ParseError

from .engine import tr_core, tr_manuscript
from .engine._files import work_directory
from .engine.tr_mdcompile import report_lines


ARTIFACTS = {
    "manuscript": tr_manuscript.MANUSCRIPT,
    "guide": tr_core.AI_DOCUMENT,
    "text": tr_core.TEXT_DOCUMENT,
    "profile": tr_manuscript.PROFILE,
    "preview": tr_core.PREVIEW,
    "converted": "PDF변환.hwp",
}
TEXT_ARTIFACTS = ("manuscript", "guide", "text", "profile")
INPUT_FORMATS = tr_core.FORMATS | {".pdf"}
WORK_ERRORS = (OSError, ValueError, RuntimeError, ParseError)


def free_path(directory, stem, suffix=""):
    for number in count(1):
        qualifier = "" if number == 1 else f" ({number})"
        path = directory / f"{stem[:90]}{qualifier}{suffix}"
        if not os.path.lexists(path):
            return path


@dataclass
class Edits:
    project: Path
    source_xml: Path
    source_format: str
    request: dict
    comparison: object = None


def failures_from(items):
    return [{"index": number, "operation": operation, "error": error} for number, operation, error in items]


class Documents:
    def __init__(self, workspace, *, confined=False):
        self.workspace = Path(workspace).expanduser().resolve()
        self.confined = confined

    def path(self, raw):
        value = Path(raw).expanduser()
        path = (self.workspace / value).resolve()
        if self.confined and not path.is_relative_to(self.workspace):
            raise ValueError(f"MCP 작업 폴더 안의 경로를 지정하세요. 작업 폴더 {self.workspace}")
        return path

    @staticmethod
    def member(folder, name):
        path = (folder / name).resolve()
        if not path.is_relative_to(folder):
            raise ValueError(f"프로젝트 내부 파일의 위치를 확인하세요. {name}")
        return path

    def project(self, value):
        folder = self.path(value)
        metadata = self.member(folder, Path(tr_core.LOCAL) / "project.json")
        if not metadata.is_file():
            raise ValueError(f"TR 프로젝트 폴더를 찾을 수 없습니다. {folder}")
        data = tr_core.read_json(metadata)
        if (not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1
                or not isinstance(data.get("format"), str) or data["format"] not in tr_core.FORMATS
                or not isinstance(data.get("project_id"), str) or not data["project_id"]):
            raise ValueError("TR 프로젝트 정보의 버전이나 원본 형식을 확인하세요.")
        return folder, data

    def inspect(self, project):
        folder, data = self.project(project)
        artifacts = {}
        for part, name in ARTIFACTS.items():
            path = self.member(folder, name)
            if path.is_file():
                artifacts[part] = str(path)
        return {"project": str(folder), "project_id": data["project_id"], "source_format": data["format"],
                "source_name": data.get("pdf_name") or data.get("source_name"), "artifacts": artifacts}

    def export(self, source, project=None, *, progress=None):
        source = self.path(source)
        if not source.is_file() or source.suffix.lower() not in INPUT_FORMATS:
            raise ValueError(f"편집할 HWP, HWPX, HML 또는 PDF 파일을 지정하세요. {source}")
        folder = self.path(project) if project is not None else free_path(self.workspace, source.stem + "_TR")
        if os.path.lexists(folder):
            raise ValueError(f"아직 존재하지 않는 프로젝트 폴더를 지정하세요. {folder}")
        folder.parent.mkdir(parents=True, exist_ok=True)
        if source.suffix.lower() == ".pdf":
            from .engine.tr_pdf import convert_pdf

            converted_name = ARTIFACTS["converted"]
            with work_directory(prefix="tr-cli-pdf-", dir=folder.parent) as temporary:
                converted = Path(temporary) / converted_name
                convert_pdf(source, converted, progress=progress)
                message = tr_core.export_project(converted, folder, pdf_origin=(source.name, converted_name))
        else:
            message = tr_core.export_project(source, folder)
        return {**self.inspect(folder), "message": message}

    def read(self, project, part="manuscript", *, offset=0, length=None):
        if part not in TEXT_ARTIFACTS:
            raise ValueError("part는 manuscript, guide, text, profile 중 하나여야 합니다.")
        if type(offset) is not int or offset < 0 or (length is not None and (type(length) is not int or length < 1)):
            raise ValueError("offset은 0 이상의 정수, length는 1 이상의 정수여야 합니다.")
        folder, _ = self.project(project)
        path = self.member(folder, ARTIFACTS[part])
        contents = tr_manuscript.read_text(path)
        end = len(contents) if length is None else min(len(contents), offset + length)
        return {"project": str(folder), "part": part, "path": str(path), "offset": offset,
                "total_chars": len(contents), "next_offset": end if end < len(contents) else None,
                "content": contents[offset:end]}

    def prepare(self, project, *, edits_file=None, manuscript=None, operations=None,
                json_request=None, allow_large_delete=False):
        """Load the original and a returned Markdown file or edit command array."""
        folder, info = self.project(project)
        provided = sum(item is not None for item in (edits_file, manuscript, operations, json_request))
        if provided != 1:
            raise ValueError("edits_file, manuscript, operations 중 하나를 지정하세요.")

        source_xml = self.member(folder, Path(tr_core.LOCAL) / "source.xml")
        source_format = info["format"]
        snapshot = self.member(folder, Path(tr_core.LOCAL) / f"original{source_format}")
        self.member(folder, "assets")
        if (tr_core.file_hash(source_xml) != info.get("xml_sha256")
                or tr_core.file_hash(snapshot) != info.get("snapshot_sha256")):
            raise ValueError("보관한 원본 또는 문서 데이터가 변경되었습니다. 원본을 다시 내보내세요.")

        request, comparison = json_request, None
        if edits_file is not None:
            content = tr_manuscript.read_text(self.path(edits_file))
            if tr_manuscript.looks_like_manuscript(content):
                manuscript = content
            else:
                request = tr_core.parse_edit_text(content)
        if manuscript is not None:
            if not tr_manuscript.looks_like_manuscript(manuscript):
                raise ValueError("export에서 생성한 TR 원고를 수정해 넣어 주세요.")
            for name in (ARTIFACTS["manuscript"], Path(tr_core.LOCAL) / tr_manuscript.ORIGINAL):
                if not self.member(folder, name).is_file():
                    raise ValueError("프로젝트의 원본 원고가 없습니다. 원본을 다시 내보내세요.")
            request, report = tr_manuscript.compile_for_project(folder, manuscript, allow_large_delete=allow_large_delete)
            comparison = {"summary": report.summary(), "messages": report_lines(report), "complete": report.complete,
                          "kept_missing": len(report.kept_missing)}
        if operations is not None:
            request = {"version": 1, "project_id": info["project_id"], "operations": operations}
        tr_core.normalize_request(request)
        if request["project_id"] != info["project_id"]:
            raise ValueError("다른 프로젝트에서 만든 편집 JSON입니다. 원본과 편집 파일을 확인하세요.")
        return Edits(folder, source_xml, source_format, request, comparison)

    def plan(self, project, **edit_input):
        edits = self.prepare(project, **edit_input)
        operations, notes, warnings = tr_core.normalize_request(edits.request)

        def load_original():
            return tr_core.Document.read(edits.source_xml, edits.project)

        _, failures = tr_core.apply_edits(load_original(), operations, strict=False, rebuild=load_original)
        return {"project": str(edits.project), "ready": not failures, "total": len(operations),
                "applicable": len(operations) - len(failures), "failures": failures_from(failures),
                "notes": notes, "warnings": warnings, "comparison": edits.comparison}

    def apply(self, project, *, output=None, pdf=None, allow_partial=False, **edit_input):
        edits = self.prepare(project, **edit_input)
        if output is None:
            result = free_path(edits.project, "편집본", edits.source_format)
        else:
            result = self.path(output)
        preview = self.path(pdf) if pdf is not None else None
        if result.suffix.lower() not in tr_core.FORMATS or (preview is not None and preview.suffix.lower() != ".pdf"):
            raise ValueError("결과는 .hwp, .hwpx 또는 .hml, 미리보기는 .pdf로 지정하세요.")
        for path in (result, preview):
            if path is not None:
                if os.path.lexists(path):
                    raise ValueError(f"새 결과 파일명을 지정하세요. {path} 파일이 있습니다.")
                path.parent.mkdir(parents=True, exist_ok=True)
        with work_directory(prefix="tr-cli-edits-", dir=edits.project) as temporary:
            request_file = Path(temporary) / "edit.json"
            tr_core.write_json(request_file, edits.request)
            report = tr_core.apply_project(edits.project, request_file, result, pdf=preview, strict=not allow_partial)
        return {"project": str(edits.project), "output": str(result), "pdf": str(preview) if report.preview_saved else None,
                "total": report.total, "applied": report.applied, "failures": failures_from(report.failures),
                "warnings": report.warnings, "notes": report.notes, "unresolved": report.unresolved,
                "comparison": edits.comparison}

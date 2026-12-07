"""Terminal entry point for TR document work."""

import argparse
import importlib.util
import json
import os
import sys
from pathlib import Path

from . import __version__
from .documents import Documents, TEXT_ARTIFACTS, WORK_ERRORS
from .engine import tr_core, tr_manuscript


def parser_for_cli():
    parser = argparse.ArgumentParser(prog="tr", description="한글 문서를 AI와 교정하는 TR 명령줄 도구")
    parser.add_argument("--version", action="version", version=f"TR CLI {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)

    def command(name, help_text, *, as_json=True, workspace_required=False):
        sub = commands.add_parser(name, help=help_text, description=help_text)
        sub.add_argument("--workspace", type=Path, default=Path.cwd(), required=workspace_required,
                         help="상대 경로의 기준이 될 작업 폴더")
        if as_json:
            sub.add_argument("--json", action="store_true", help="결과를 JSON으로 출력")
        return sub

    export = command("export", "원본에서 작업 폴더와 AI용 원고를 생성")
    export.add_argument("source", nargs="+", help="HWP, HWPX, HML 또는 PDF 파일")
    export.add_argument("--project", help="원본이 하나일 때 새 프로젝트 폴더 이름")

    inspect = command("inspect", "프로젝트 정보와 생성 파일 경로를 확인")
    inspect.add_argument("project")

    read = command("read", "프로젝트 원고·안내·텍스트·서식 정보를 출력")
    read.add_argument("project")
    read.add_argument("--part", choices=TEXT_ARTIFACTS, default="manuscript")
    read.add_argument("--offset", type=int, default=0, help="출력을 시작할 문자 위치. 첫 글자는 0")
    read.add_argument("--length", type=int, help="읽을 최대 글자 수")

    plan = command("plan", "편집 파일을 읽어 변경 수와 적용 오류를 미리 확인")
    apply = command("apply", "수정 원고 또는 편집 JSON을 적용해 새 파일을 저장")
    for sub in (plan, apply):
        sub.add_argument("project")
        sub.add_argument("edits", help="수정 Markdown 또는 편집 JSON 경로. '-'는 표준 입력")
        sub.add_argument("--allow-large-delete", action="store_true", help="원고에서 빠진 문단을 대량 삭제하는 편집 적용")
    apply.add_argument("-o", "--output", help="새 HWP, HWPX 또는 HML 파일 경로")
    apply.add_argument("--pdf", help="함께 저장할 PDF 미리보기 경로")
    apply.add_argument("--allow-partial", action="store_true", help="실패한 명령을 보고하고 적용 가능한 편집만 저장")

    command("mcp", "로컬 MCP 서버를 표준 입출력으로 실행", as_json=False, workspace_required=True)
    config = command("mcp-config", "클라이언트에 넣을 MCP 설정을 출력", as_json=False)
    config.add_argument("client", choices=("codex", "claude"))
    doctor = command("doctor", "Python, 한글 자동화, PDF 구성 요소를 확인")
    doctor.add_argument("--probe", action="store_true", help="한글에서 빈 문서 데이터를 읽어 연결을 확인")
    return parser


def emit(data):
    print(json.dumps(data, ensure_ascii=False, indent=2))


def run_export(documents, args):
    if args.project is not None and len(args.source) != 1:
        raise ValueError("--project는 원본을 하나 선택했을 때 쓸 수 있습니다.")
    successes, errors = [], []
    for source in args.source:
        try:
            successes.append(documents.export(source, args.project, progress=lambda message: print(message, file=sys.stderr)))
        except WORK_ERRORS as error:
            errors.append({"source": source, "error": str(error)})
    if args.json:
        emit({"projects": successes, "errors": errors})
    else:
        for result in successes:
            print(f"원고 생성 · {result['artifacts']['manuscript']}")
        for error in errors:
            print(f"{error['source']} · {error['error']}", file=sys.stderr)
    return int(bool(errors))


def edit_inputs(args):
    if args.edits != "-":
        return {"edits_file": args.edits}
    text = sys.stdin.buffer.read().decode("utf-8-sig")
    if tr_manuscript.looks_like_manuscript(text):
        return {"manuscript": text}
    return {"json_request": tr_core.parse_edit_text(text)}


def run_edits(documents, args):
    details = edit_inputs(args)
    details["allow_large_delete"] = args.allow_large_delete
    if args.command == "plan":
        result = documents.plan(args.project, **details)
        if not args.json:
            print(f"적용 가능 {result['applicable']}/{result['total']}건")
        status = 0 if result["ready"] else 1
    else:
        result = documents.apply(args.project, output=args.output, pdf=args.pdf,
                                 allow_partial=args.allow_partial, **details)
        if not args.json:
            print(f"편집 {result['applied']}/{result['total']}건 저장 · {result['output']}")
            if result["pdf"]:
                print(f"미리보기 · {result['pdf']}")
        status = 2 if result["failures"] else 0
    if args.json:
        emit(result)
    else:
        if result["comparison"]:
            for message in result["comparison"]["messages"]:
                print(message)
        for warning in result["warnings"]:
            print(warning, file=sys.stderr)
        for failure in result["failures"]:
            print(f"{failure['index']}번째 편집 · {failure['error']}", file=sys.stderr)
    return status


def config_text(client, workspace):
    executable = str(Path(sys.executable).resolve())
    launcher = str(Path(__file__).resolve().parents[1] / "tr.py")
    arguments = [launcher, "mcp", "--workspace", str(workspace)]
    if client == "claude":
        return json.dumps({"mcpServers": {"tr": {"command": executable, "args": arguments}}},
                          ensure_ascii=False, indent=2)
    return ("[mcp_servers.tr]\n"
            f"command = {json.dumps(executable, ensure_ascii=False)}\n"
            f"args = {json.dumps(arguments, ensure_ascii=False)}\n"
            "startup_timeout_sec = 15\n"
            "tool_timeout_sec = 240")


def environment(probe):
    automation = False
    if os.name == "nt":
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, r"HWPFrame.HwpObject\CLSID", 0,
                                winreg.KEY_READ | winreg.KEY_WOW64_32KEY):
                automation = True
        except OSError:
            pass
    pdf = bool(importlib.util.find_spec("pymupdf")
               or (Path(tr_core.__file__).parent / "tr_lib" / "pymupdf").is_dir())
    details = {"python": sys.version.split()[0], "windows": os.name == "nt", "hancom_registered": automation,
               "pymupdf_available": pdf}
    if probe:
        from .engine._files import work_directory

        try:
            with work_directory(prefix="tr-cli-probe-") as temporary:
                blank = Path(temporary) / "blank.hml"
                tr_core.hancom("blank", blank, blank)
                tr_core.Document.read(blank, blank.parent)
            details["native_probe"] = {"ok": True}
        except WORK_ERRORS as error:
            details["native_probe"] = {"ok": False, "error": str(error)}
    return details


def run(args):
    documents = Documents(args.workspace, confined=args.command == "mcp")
    if args.command == "export":
        return run_export(documents, args)
    if args.command in ("plan", "apply"):
        return run_edits(documents, args)
    if args.command == "mcp":
        from .mcp_server import serve

        return serve(documents)
    if args.command == "mcp-config":
        print(config_text(args.client, documents.workspace))
    elif args.command == "read":
        result = documents.read(args.project, args.part, offset=args.offset, length=args.length)
        if args.json:
            emit(result)
        else:
            sys.stdout.write(result["content"])
    elif args.command == "inspect":
        result = documents.inspect(args.project)
        if args.json:
            emit(result)
        else:
            print(f"{result['source_name']} · {result['project']}")
            for part, path in result["artifacts"].items():
                print(f"{part} · {path}")
    else:
        result = environment(args.probe)
        if args.json:
            emit(result)
        else:
            print(f"Python {result['python']}")
            print(f"한글 자동화 등록 · {'확인' if result['hancom_registered'] else '미확인'}")
            print(f"PyMuPDF · {'설치됨' if result['pymupdf_available'] else '미설치'}")
            if args.probe:
                native = result["native_probe"]
                print(f"한글 문서 읽기 · {'성공' if native['ok'] else native['error']}")
        return int(not result.get("native_probe", {}).get("ok", True))
    return 0


def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
    sys.stderr.reconfigure(encoding="utf-8", errors="backslashreplace")
    args = parser_for_cli().parse_args()
    try:
        return run(args)
    except WORK_ERRORS as error:
        if getattr(args, "json", False):
            emit({"error": str(error)})
        else:
            print(str(error), file=sys.stderr)
        return 1

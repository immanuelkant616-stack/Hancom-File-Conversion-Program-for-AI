"""Local MCP tools over newline-delimited UTF-8 JSON-RPC on stdio."""

import json
import logging
import sys
from dataclasses import dataclass
from typing import Callable

from . import __version__
from .documents import TEXT_ARTIFACTS, WORK_ERRORS


MODERN = "2026-07-28"
LEGACY = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
PROTOCOL = "io.modelcontextprotocol/protocolVersion"
CLIENT_INFO = "io.modelcontextprotocol/clientInfo"
CLIENT_CAPABILITIES = "io.modelcontextprotocol/clientCapabilities"
SERVER_INFO = {"name": "tr-cli", "version": __version__}
CAPABILITIES = {"tools": {"listChanged": False}}
INSTRUCTIONS = ("원본을 tr_export로 한 번 내보낸 뒤 응답의 project 경로를 사용하세요. "
                "tr_read(manuscript)는 문단 표지가 있는 원고를, tr_read(guide)는 편집 명령 문법을 제공합니다. "
                "진행 중인 교정은 tr_plan으로 확인하고 tr_apply로 새 문서에 저장할 수 있습니다. "
                "Markdown 전체, 편집 파일 경로 또는 operations 배열 중 하나를 전달하세요.")
MAX_FRAME_BYTES = 8 * 1024 * 1024


class RpcError(Exception):
    def __init__(self, code, message, data=None):
        super().__init__(message)
        self.code = code
        self.data = data


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    properties: dict
    required: tuple
    action: Callable
    writes_files: bool = False
    edit_input: bool = False

    def descriptor(self):
        schema = {"type": "object", "properties": self.properties, "required": list(self.required),
                  "additionalProperties": False}
        if self.edit_input:
            schema["oneOf"] = [{"required": [field]} for field in ("edits_file", "manuscript", "operations")]
        return {"name": self.name, "description": self.description, "inputSchema": schema,
                "annotations": {"readOnlyHint": not self.writes_files, "destructiveHint": False,
                                "idempotentHint": not self.writes_files, "openWorldHint": False}}

    def validate(self, arguments):
        missing = set(self.required) - arguments.keys()
        unknown = arguments.keys() - self.properties.keys()
        if missing or unknown:
            raise ValueError(f"도구 입력을 확인하세요. 빠진 항목 {sorted(missing)}, 알 수 없는 항목 {sorted(unknown)}")
        python_types = {"string": str, "integer": int, "boolean": bool, "array": list}
        for name, value in arguments.items():
            rule = self.properties[name]
            if type(value) is not python_types[rule["type"]]:
                raise ValueError(f"{name}에는 {rule['type']} 값을 넣으세요.")
            if "enum" in rule and value not in rule["enum"]:
                raise ValueError(f"{name}에는 {rule['enum']} 중 하나를 넣으세요.")
            if "minLength" in rule and not value.strip():
                raise ValueError(f"{name}을 입력하세요.")
            if (("minimum" in rule and value < rule["minimum"])
                    or ("maximum" in rule and value > rule["maximum"])):
                raise ValueError(f"{name}이 허용 범위를 벗어났습니다.")
            if name == "operations" and any(not isinstance(item, dict) for item in value):
                raise ValueError("operations에는 편집 명령 객체를 넣으세요.")


def path_field(description):
    return {"type": "string", "minLength": 1, "description": description}


def document_tools(documents):
    project = path_field("tr_export가 반환한 프로젝트 폴더 경로")
    edit_fields = {
        "project": project,
        "edits_file": path_field("수정 원고 또는 TR 편집 JSON 파일의 경로"),
        "manuscript": {"type": "string", "description": "문단 ID와 TR 원고 끝 표지가 든 수정 Markdown 전체"},
        "operations": {"type": "array", "items": {"type": "object"},
                       "description": "TR 편집 명령의 배열. 명령 문법은 tr_read의 guide 항목을 참고합니다."},
        "allow_large_delete": {"type": "boolean", "default": False, "description": "요청에 포함된 대량 문단 삭제를 허용"},
    }

    def read_project(project, part="manuscript", offset=0, length=16000):
        return documents.read(project, part, offset=offset, length=length)

    definitions = [
        Tool("tr_export", "HWP·HWPX·HML·PDF 원본을 TR 프로젝트와 AI용 원고로 내보냅니다.",
             {"source": path_field("작업 폴더 안의 원본 문서 경로"),
              "project": path_field("새 프로젝트 폴더 경로. 기본값은 원본 이름으로 만든 폴더")},
             ("source",), documents.export, writes_files=True),
        Tool("tr_inspect", "원본 이름과 종류, 원고와 서식 정보의 경로를 읽습니다.",
             {"project": project}, ("project",), documents.inspect),
        Tool("tr_read", "프로젝트의 원고, 편집 안내, 텍스트 또는 서식 정보를 읽습니다. 다음 위치는 next_offset입니다.",
             {"project": project, "part": {"type": "string", "enum": list(TEXT_ARTIFACTS), "default": "manuscript"},
              "offset": {"type": "integer", "minimum": 0, "default": 0},
              "length": {"type": "integer", "minimum": 1, "maximum": 32000, "default": 16000}},
             ("project",), read_project),
        Tool("tr_plan", "변경 사항과 실패 사유를 검토합니다. 편집 파일, 원고 또는 명령 배열 중 하나를 선택합니다.",
             edit_fields, ("project",), documents.plan, edit_input=True),
        Tool("tr_apply", "편집을 적용해 새 HWP·HWPX·HML 파일을 저장합니다. 기존 파일은 덮어쓰기 없이 보존합니다.",
             {**edit_fields, "output": path_field("새 결과 파일 경로. 생략하면 프로젝트 폴더에 편집본 생성"),
              "pdf": path_field("선택 사항. HWP·HWPX 저장과 함께 생성할 새 PDF 파일 경로"),
              "allow_partial": {"type": "boolean", "default": False, "description": "성공한 명령만 적용한 파일도 저장"}},
             ("project",), documents.apply, writes_files=True, edit_input=True),
    ]
    return {tool.name: tool for tool in definitions}


class Server:
    def __init__(self, documents):
        self.tools = document_tools(documents)
        self.legacy_version = None

    def dispatch(self, method, params):
        meta = params.get("_meta", {})
        if not isinstance(meta, dict):
            raise RpcError(-32602, "_meta must be an object")
        modern = method == "server/discover" or PROTOCOL in meta
        if modern:
            requested = meta.get(PROTOCOL)
            if not isinstance(requested, str):
                raise RpcError(-32602, "Missing protocol version in _meta")
            if requested != MODERN:
                raise RpcError(-32022, "Unsupported protocol version", {"requested": requested, "supported": [MODERN, *LEGACY]})
            if not isinstance(meta.get(CLIENT_INFO), dict) or not isinstance(meta.get(CLIENT_CAPABILITIES), dict):
                raise RpcError(-32602, "Client metadata is required")
        elif method == "initialize":
            requested = params.get("protocolVersion")
            if not isinstance(requested, str):
                raise RpcError(-32602, "Missing protocolVersion")
            self.legacy_version = requested if requested in LEGACY else LEGACY[0]
            return {"protocolVersion": self.legacy_version, "capabilities": CAPABILITIES,
                    "serverInfo": SERVER_INFO, "instructions": INSTRUCTIONS}

        if method == "server/discover":
            result = {"supportedVersions": [MODERN, *LEGACY], "capabilities": CAPABILITIES,
                      "_meta": {"io.modelcontextprotocol/serverInfo": SERVER_INFO}, "instructions": INSTRUCTIONS}
        elif method == "ping":
            result = {}
        elif not modern and self.legacy_version is None:
            raise RpcError(-32600, "Initialize the MCP connection first")
        elif method == "tools/list":
            result = {"tools": [tool.descriptor() for tool in self.tools.values()]}
        elif method == "tools/call":
            modern_or_structured = modern or self.legacy_version in LEGACY[:2]
            result = self.call_tool(params, structured=modern_or_structured)
        else:
            raise RpcError(-32601, "Method not found")
        if modern:
            result["resultType"] = "complete"
        return result

    def call_tool(self, params, *, structured):
        name, arguments = params.get("name"), params.get("arguments", {})
        if not isinstance(name, str) or name not in self.tools or not isinstance(arguments, dict):
            raise RpcError(-32602, "Unknown tool or invalid arguments")
        tool = self.tools[name]
        try:
            tool.validate(arguments)
            result = tool.action(**arguments)
        except WORK_ERRORS as error:
            return {"content": [{"type": "text", "text": str(error)}], "isError": True}
        markdown = result.pop("content") if name == "tr_read" else None
        content = [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}]
        if markdown is not None:
            content.append({"type": "text", "text": markdown})
        reply = {"content": content}
        if structured:
            reply["structuredContent"] = result
        return reply

    def handle(self, message):
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
            return error_reply(None, RpcError(-32600, "Invalid request"))
        if "id" not in message:
            return None
        identifier = message["id"]
        if type(identifier) not in (str, int):
            return error_reply(None, RpcError(-32600, "Invalid request ID"))
        params = message.get("params", {})
        if not isinstance(params, dict):
            return error_reply(identifier, RpcError(-32602, "Params must be an object"))
        try:
            result = self.dispatch(message["method"], params)
        except RpcError as error:
            return error_reply(identifier, error)
        except Exception:
            logging.exception("TR MCP request failed")
            return error_reply(identifier, RpcError(-32603, "Internal error"))
        return {"jsonrpc": "2.0", "id": identifier, "result": result}


def error_reply(identifier, error):
    data = {"code": error.code, "message": str(error)}
    if error.data is not None:
        data["data"] = error.data
    return {"jsonrpc": "2.0", "id": identifier, "error": data}


def parse_frame(frame):
    def invalid_constant(_):
        raise ValueError("Invalid JSON constant")

    return json.loads(frame.decode("utf-8"), parse_constant=invalid_constant)


def serve(documents):
    server = Server(documents)
    stdin, stdout = sys.stdin.buffer, sys.stdout.buffer
    while frame := stdin.readline(MAX_FRAME_BYTES + 1):
        if len(frame) > MAX_FRAME_BYTES:
            while frame and not frame.endswith(b"\n"):
                frame = stdin.readline(MAX_FRAME_BYTES + 1)
            reply = error_reply(None, RpcError(-32700, "Request exceeds the stdio frame size"))
        else:
            try:
                message = parse_frame(frame)
            except (UnicodeError, ValueError, RecursionError):
                reply = error_reply(None, RpcError(-32700, "Parse error"))
            else:
                reply = server.handle(message)
        if reply is not None:
            # ASCII JSON also preserves valid stdout for malformed input with lone surrogates.
            stdout.write(json.dumps(reply, separators=(",", ":"), allow_nan=False).encode("ascii") + b"\n")
            stdout.flush()
    return 0

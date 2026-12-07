import json
import subprocess
import sys
import tomllib
import unittest
from pathlib import Path
from xml.etree import ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from trcli.engine._files import work_directory


SOURCE = """<?xml version="1.0" encoding="utf-8"?>
<HWPML Version="2.8" Style="embed"><HEAD><MAPPINGTABLE>
<FACENAMELIST><FONTFACE Lang="Hangul"><FONT Id="0" Name="함초롬바탕"/></FONTFACE>
<FONTFACE Lang="Latin"><FONT Id="0" Name="함초롬바탕"/></FONTFACE></FACENAMELIST>
<CHARSHAPELIST Count="1"><CHARSHAPE Id="0" Height="1000" TextColor="0">
<FONTID Hangul="0" Latin="0"/></CHARSHAPE></CHARSHAPELIST>
<PARASHAPELIST Count="1"><PARASHAPE Id="0" Align="Justify"><PARAMARGIN LineSpacing="160" LineSpacingType="Percent"/></PARASHAPE></PARASHAPELIST>
<STYLELIST Count="1"><STYLE Id="0" Name="지문" Type="Para" ParaShape="0" CharShape="0"/></STYLELIST>
</MAPPINGTABLE></HEAD><BODY><SECTION><P Style="0" ParaShape="0"><TEXT CharShape="0"><CHAR>검토할 지문입니다.</CHAR>
</TEXT></P></SECTION></BODY></HWPML>"""


def call_cli(*arguments, workspace, stdin=""):
    return subprocess.run([sys.executable, str(ROOT / "tr.py"), *arguments, "--workspace", str(workspace)],
                          capture_output=True, text=True, encoding="utf-8", input=stdin, cwd=workspace, timeout=25)


def rpc(number, method, params=None):
    return {"jsonrpc": "2.0", "id": number, "method": method, "params": params or {}}


def invoke(number, name, **arguments):
    return rpc(number, "tools/call", {"name": name, "arguments": arguments})


class CommandAndMcpTests(unittest.TestCase):
    def setUp(self):
        directory = work_directory(prefix="tr-cli-test-")
        self.addCleanup(directory.__exit__, None, None, None)
        self.workspace = Path(directory.__enter__())
        self.source = self.workspace / "연습 문서.hml"
        self.source.write_text(SOURCE, encoding="utf-8")

    def cli(self, *arguments, stdin="", expected=0):
        response = call_cli(*arguments, workspace=self.workspace, stdin=stdin)
        self.assertEqual(response.returncode, expected, response.stderr or response.stdout)
        return response.stdout

    def mcp(self, messages):
        lines = [json.dumps(m, ensure_ascii=False) if isinstance(m, dict) else m for m in messages]
        stdout = self.cli("mcp", stdin="\n".join(lines) + "\n")
        return {message["id"]: message for line in stdout.splitlines() if (message := json.loads(line))}

    def test_markdown_round_trip_and_existing_output(self):
        exported = json.loads(self.cli("export", self.source.name, "--project", "연습", "--json"))["projects"][0]
        manuscript = self.cli("read", "연습")
        self.assertIn("{#P0001}", manuscript)
        self.assertTrue(Path(exported["artifacts"]["guide"]).is_file())
        edited = manuscript.replace("검토할 지문입니다. {#P0001}", "교정한 지문입니다. {#P0001}")
        plan = json.loads(self.cli("plan", "연습", "-", "--json", stdin=edited))
        self.assertEqual((plan["ready"], plan["applicable"]), (True, 1))
        result = json.loads(self.cli("apply", "연습", "-", "-o", "결과.hml", "--json", stdin=edited))
        output = Path(result["output"])
        self.assertEqual(ET.parse(output).findtext("BODY/SECTION/P/TEXT/CHAR"), "교정한 지문입니다.")
        self.assertEqual(self.source.read_text(encoding="utf-8"), SOURCE)
        first = output.read_bytes()
        self.cli("apply", "연습", "-", "-o", output.name, "--json", stdin=edited, expected=1)
        self.assertEqual(output.read_bytes(), first)

    def test_legacy_mcp_document_flow(self):
        operations = [
            {"op": "format_text", "target": "P0001", "text": "검토할", "size_pt": 12, "underline": True},
            {"op": "add_memo", "target": "P0001", "anchor": "검토할", "text": "의견"},
        ]
        replies = self.mcp([
            rpc(1, "initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                                  "clientInfo": {"name": "test-host", "version": "0.1"}}),
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            rpc(2, "tools/list"),
            invoke(3, "tr_export", source=self.source.name, project="대상"),
            invoke(4, "tr_read", project="대상", part="text", offset=0, length=4),
            invoke(5, "tr_read", project="대상", part="text", offset=4),
            invoke(6, "tr_plan", project="대상", operations=operations),
            invoke(7, "tr_apply", project="대상", operations=operations),
            invoke(8, "tr_export", source=str(self.workspace.parent / "outside.hml")),
            invoke(9, "tr_plan", project="대상", operations=[{"op": "delete_memo", "target": "MEM9999"}]),
            "unparseable",
            rpc(10, "ping"),
        ])
        self.assertEqual(replies[1]["result"]["protocolVersion"], "2025-11-25")
        self.assertEqual(len(replies[2]["result"]["tools"]), 5)
        self.assertEqual(replies[4]["result"]["structuredContent"]["next_offset"], 4)
        combined = "".join(replies[number]["result"]["content"][1]["text"] for number in (4, 5))
        self.assertIn("검토할 지문입니다.", combined)
        self.assertEqual(replies[6]["result"]["structuredContent"]["applicable"], 2)
        output = Path(replies[7]["result"]["structuredContent"]["output"])
        tree = ET.parse(output)
        self.assertIsNotNone(tree.find("HEAD/MAPPINGTABLE/CHARSHAPELIST/CHARSHAPE[@Height='1200']/UNDERLINE"))
        self.assertEqual(tree.findtext(".//FIELDBEGIN[@Type='Memo']/PARALIST/P/TEXT/CHAR"), "의견")
        self.assertTrue(replies[8]["result"]["isError"])
        self.assertIn("작업 폴더 안의", replies[8]["result"]["content"][0]["text"])
        self.assertFalse(replies[9]["result"]["structuredContent"]["ready"])
        self.assertEqual(replies[None]["error"]["code"], -32700)
        self.assertEqual(replies[10]["result"], {})

    def test_modern_mcp_and_client_configs(self):
        metadata = {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
                    "io.modelcontextprotocol/clientInfo": {"name": "test-host", "version": "0.1"},
                    "io.modelcontextprotocol/clientCapabilities": {}}
        replies = self.mcp([
            rpc(1, "server/discover", {"_meta": metadata}),
            rpc(2, "tools/list", {"_meta": metadata}),
            rpc(3, "tools/list", {"_meta": {**metadata, "io.modelcontextprotocol/protocolVersion": "1900-01-01"}}),
        ])
        self.assertIn("2026-07-28", replies[1]["result"]["supportedVersions"])
        self.assertEqual(replies[2]["result"]["resultType"], "complete")
        self.assertEqual(replies[3]["error"]["code"], -32022)
        codex = tomllib.loads(self.cli("mcp-config", "codex"))["mcp_servers"]["tr"]
        claude = json.loads(self.cli("mcp-config", "claude"))["mcpServers"]["tr"]
        self.assertEqual(codex["command"], claude["command"])
        self.assertEqual(codex["args"], claude["args"])
        self.assertTrue(Path(codex["args"][0]).is_file())


if __name__ == "__main__":
    unittest.main()

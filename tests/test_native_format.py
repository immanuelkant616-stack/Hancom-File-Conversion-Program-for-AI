import json
import sys
import unittest
from pathlib import Path
from xml.etree import ElementTree as ET

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tr_core import Document, apply_edits
from tr_formatting import split_styled_inline_controls, typography_signature
from tr_md import export_manuscript
from tr_mdcompile import compile_manuscript
from tr_memos import memo_signature


def sample():
    xml = """
    <HWPML><HEAD><MAPPINGTABLE>
      <FACENAMELIST><FONTFACE Lang="Hangul"><FONT Id="0" Name="함초롬바탕"/></FONTFACE>
        <FONTFACE Lang="Latin"><FONT Id="0" Name="함초롬바탕"/></FONTFACE></FACENAMELIST>
      <CHARSHAPELIST Count="2">
        <CHARSHAPE Id="0" Height="1000" TextColor="0"><FONTID Hangul="0" Latin="0"/></CHARSHAPE>
        <CHARSHAPE Id="1" Height="1000" TextColor="0"><FONTID Hangul="0" Latin="0"/>
          <UNDERLINE Type="Bottom" Shape="Solid" Color="0"/></CHARSHAPE>
      </CHARSHAPELIST>
      <PARASHAPELIST Count="2">
        <PARASHAPE Id="0" Align="Justify"><PARAMARGIN LineSpacingType="Percent" LineSpacing="160"/></PARASHAPE>
        <PARASHAPE Id="1" Align="Left"><PARAMARGIN LineSpacingType="Percent" LineSpacing="150"/></PARASHAPE>
      </PARASHAPELIST>
      <STYLELIST>
        <STYLE Id="0" Name="지문" Type="Para" ParaShape="0" CharShape="0"/>
        <STYLE Id="1" Name="문제" Type="Para" ParaShape="1" CharShape="0"/>
        <STYLE Id="2" Name="밑줄" Type="Char" CharShape="1"/>
      </STYLELIST>
    </MAPPINGTABLE></HEAD><BODY><SECTION>
      <P Style="0" ParaShape="0"><TEXT CharShape="0"><CHAR>본문 </CHAR></TEXT>
        <TEXT CharShape="1"><CHAR Style="2">조건<FWSPACE/>문구</CHAR></TEXT>
        <TEXT CharShape="0"><CHAR> 편집 대상</CHAR></TEXT></P>
      <P Style="1" ParaShape="1"><TEXT CharShape="0"><CHAR>다른 문단</CHAR></TEXT></P>
    </SECTION></BODY></HWPML>"""
    return Document(ET.fromstring(xml), Path.cwd())


class NativeFormatTests(unittest.TestCase):
    def test_original_spans_survive_markdown_text_edits(self):
        doc = sample()
        before, _ = export_manuscript(doc)
        self.assertIn("[조건　문구]{.c1 .s2}", before)
        self.assertIn("s2 밑줄 [글자] c1", before)
        self.assertEqual(compile_manuscript(doc, before, before)[0], [])
        after = before.replace("[조건　문구]{.c1 .s2}", "[조건　검토]{.c1 .s2}")
        operations, _ = compile_manuscript(doc, before, after)
        result, _ = apply_edits(doc, operations)
        styled = result.ids["P0001"].find("TEXT/CHAR[@Style='2']")
        self.assertEqual(styled.find("FWSPACE").tail, "검토")

    def test_style_and_memo_commands_in_markdown(self):
        doc = sample()
        before, _ = export_manuscript(doc)
        edits = [
            {"op": "apply_named_style", "target": "P0001", "style": "문제"},
            {"op": "format_text", "target": "P0001", "text": "문구", "size_pt": 12.5, "underline": True},
            {"op": "add_memo", "target": "P0001", "anchor": "편집 대상", "text": "의견"},
        ]
        after = before.replace("```tr-edit\n[]", "```tr-edit\n" + json.dumps(edits, ensure_ascii=False))
        operations, report = compile_manuscript(doc, before, after)
        self.assertFalse(report.empty)
        result, _ = apply_edits(doc, operations)
        self.assertEqual(result.ids["P0001"].get("Style"), "1")
        self.assertEqual(memo_signature(result), [(0, 9, 0, 14, "TR", "의견")])
        result = Document(result.root, doc.project)
        result, _ = apply_edits(result, [{"op": "edit_memo", "target": "MEM0001", "text": "수정\n두 번째"}])
        self.assertEqual(memo_signature(result)[0][-1], "수정\n두 번째")
        apply_edits(result, [{"op": "delete_memo", "target": "MEM0001"}])
        self.assertEqual(memo_signature(result), [])
        self.assertEqual(result.plain_text(result.ids["P0001"]), "본문 조건　문구 편집 대상")

    def test_save_preparation_preserves_style_around_native_spaces(self):
        doc = sample()
        before = typography_signature(doc)
        split_styled_inline_controls(doc)
        run = doc.ids["P0001"].find("TEXT[@CharShape='1']")
        self.assertEqual([(char.text, char.get("Style")) for char in run], [("조건", "2"), (None, "2"), ("문구", "2")])
        self.assertEqual(typography_signature(doc), before)
        split_styled_inline_controls(doc)
        self.assertEqual(typography_signature(doc), before)


if __name__ == "__main__":
    unittest.main()

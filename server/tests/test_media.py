#!/usr/bin/env python3
"""Synthetic parser and media safety regression tests."""
from __future__ import annotations

import tempfile
import unittest
from unittest import mock
from pathlib import Path

from media_resolver import MediaResolver, safe_filename, sniff
from message_parser import parse_message
from document_reader import read_document


def _ftyp(major: bytes, *compatible: bytes) -> str:
    payload = b"ftyp" + major + b"\0\0\0\0" + b"".join(compatible)
    return (len(payload) + 4).to_bytes(4, "big").hex() + payload.hex()


class FakeMediaClient:
    def __init__(self, export_path: Path, export_data: bytes | None, copied: bool = True):
        self.export_path = export_path
        self.export_data = export_data
        self.copied = copied
        self.output_name = ""

    def media_find(self, paths: list[str]) -> dict[str, object]:
        return {
            "exists": True,
            "relative_path": paths[0],
            "size": 3,
            "mtime": 1,
            "magic_hex": _ftyp(b"zzzz"),
        }

    def media_copy(self, relative_path: str, output_name: str) -> dict[str, object]:
        self.output_name = output_name
        if not self.copied:
            return {"copied": False}
        if self.export_data is not None:
            self.export_path.write_bytes(self.export_data)
        return {"copied": True, "export_path": str(self.export_path)}


class MessageParserTest(unittest.TestCase):
    def test_file_metadata_and_traversal_guard(self) -> None:
        raw = {
            "id": 1, "msg_id": 1, "session_id": "123@chatroom", "type": 49,
            "content": 'member:\n<msg><appmsg><title>../secret.docx</title><type>6</type>'
                       '<appattach><totallen>42</totallen><fileext>docx</fileext></appattach></appmsg></msg>',
        }
        parsed = parse_message(raw)
        self.assertEqual(parsed["kind"], "file")
        self.assertEqual(parsed["details"]["size"], 42)
        for candidate in parsed["candidates"]:
            self.assertNotIn("..", candidate["relative_path"].split("/"))

    def test_image_thumbnail_path(self) -> None:
        parsed = parse_message({
            "id": 2, "msg_id": 2, "session_id": "u", "type": 3,
            "img_path": "THUMBNAIL_DIRPATH://th_35ff935ecae2375545f2dde8be1065cc",
            "content": "<msg><img cdnthumbwidth=\"239\" cdnthumbheight=\"533\" /></msg>",
        })
        self.assertEqual(
            parsed["candidates"][0]["relative_path"],
            "image2/35/ff/th_35ff935ecae2375545f2dde8be1065cc",
        )
        self.assertEqual(parsed["details"]["width"], 239)

    def test_voice_hash_path_and_duration(self) -> None:
        parsed = parse_message({
            "id": 3, "msg_id": 3, "session_id": "u", "type": 34,
            "img_path": "amr_472235121826184725627d4102",
            "content": '<msg><voicemsg voicelength="7228" length="12792" /></msg>',
        })
        self.assertEqual(
            parsed["candidates"][0]["relative_path"],
            "voice2/b1/ce/msg_amr_472235121826184725627d4102.amr",
        )
        self.assertEqual(parsed["details"]["duration_seconds"], 7.2)

    def test_escaped_forward(self) -> None:
        raw = (
            '<msg><appmsg><title>示例聊天记录</title><type>19</type>'
            '<recorditem>&lt;recordinfo&gt;&lt;datalist count="2"&gt;'
            '&lt;dataitem datatype="1" dataid="a"&gt;&lt;datadesc&gt;第一条&lt;/datadesc&gt;'
            '&lt;sourcename&gt;甲&lt;/sourcename&gt;&lt;/dataitem&gt;'
            '&lt;dataitem datatype="1" dataid="b"&gt;&lt;datadesc&gt;第二条&lt;/datadesc&gt;'
            '&lt;sourcename&gt;乙&lt;/sourcename&gt;&lt;/dataitem&gt;'
            '&lt;/datalist&gt;&lt;/recordinfo&gt;</recorditem></appmsg></msg>'
        )
        parsed = parse_message({"id": 4, "msg_id": 4, "session_id": "u", "type": 49, "content": raw})
        forward = parsed["details"]["forward"]
        self.assertEqual(forward["count"], 2)
        self.assertEqual(forward["items"][0]["text"], "第一条")
        self.assertEqual(forward["items"][1]["source"], "乙")

    def test_quote(self) -> None:
        raw = (
            '<msg><appmsg><title>我的回复</title><type>57</type>'
            '<refermsg><displayname>甲</displayname><content>被引用的话</content>'
            '<chatusr>wxid_test</chatusr><createtime>123</createtime></refermsg>'
            '</appmsg></msg>'
        )
        parsed = parse_message({"id": 5, "msg_id": 5, "session_id": "u", "type": 49, "content": raw})
        self.assertEqual(parsed["details"]["quote"]["original"], "被引用的话")
        self.assertIn("被引用的话", parsed["summary"])

    def test_magic_sniff(self) -> None:
        self.assertEqual(sniff("ffd8ffe0")["format"], "jpeg")
        self.assertEqual(sniff("02232153494c4b5f5633")["format"], "silk")
        self.assertEqual(sniff("255044462d")["format"], "pdf")
        self.assertEqual(safe_filename("../secret.docx"), "secret.docx")

    def test_isobmff_brands(self) -> None:
        cases = (
            (b"heic", "heic", "image/heic", ".heic"),
            (b"avif", "avif", "image/avif", ".avif"),
            (b"M4A ", "m4a", "audio/mp4", ".m4a"),
            (b"isom", "mp4", "video/mp4", ".mp4"),
            (b"qt  ", "quicktime", "video/quicktime", ".mov"),
        )
        for brand, expected_format, mime, extension in cases:
            with self.subTest(brand=brand):
                result = sniff(_ftyp(brand))
                self.assertEqual(result["format"], expected_format)
                self.assertEqual(result["mime"], mime)
                self.assertEqual(result["extension"], extension)
        unknown = sniff(_ftyp(b"zzzz"))
        self.assertEqual(unknown["format"], "isobmff")
        self.assertEqual(unknown["extension"], "")

    def test_friend_verify_self_closing_xml(self) -> None:
        parsed = parse_message({
            "id": 6,
            "msg_id": 6,
            "session_id": "wxid_receiver",
            "type": 37,
            "content": '<msg fromusername="wxid_applicant" fromnickname="合成申请人" '
                       'content="我是测试群里的甲" scene="6" ticket="synthetic-ticket"/>',
        })
        self.assertEqual(parsed["kind"], "friend_verify")
        self.assertEqual(parsed["details"]["from_username"], "wxid_applicant")
        self.assertEqual(parsed["details"]["from_nickname"], "合成申请人")
        self.assertEqual(parsed["details"]["content"], "我是测试群里的甲")
        self.assertIn("合成申请人", parsed["summary"])
        self.assertIn("我是测试群里的甲", parsed["summary"])

    def test_html_text_extraction(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "sample.html"
            path.write_text("<style>x</style><h1>标题</h1><p>正文</p><script>bad()</script>", encoding="utf-8")
            result = read_document(path)
            self.assertTrue(result["readable"])
            self.assertIn("正文", result["text"])
            self.assertNotIn("bad()", result["text"])

    def test_text_reads_bounded_stream(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "large.txt"
            path.write_bytes("abcdefgh".encode("utf-8"))
            with mock.patch.object(Path, "read_bytes", side_effect=AssertionError("unbounded read")):
                result = read_document(path, max_bytes=5)
            self.assertTrue(result["readable"])
            self.assertTrue(result["truncated"])
            self.assertEqual(result["limit_reasons"], ["max_bytes"])
            self.assertEqual(result["bytes_read"], 5)
            self.assertTrue(result["text"].startswith("abcde"))

    def test_text_multibyte_boundary_and_gb18030(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            utf8 = Path(root) / "utf8.txt"
            utf8.write_bytes("甲乙丙丁".encode("utf-8"))
            result = read_document(utf8, max_bytes=8)
            self.assertTrue(result["readable"])
            self.assertTrue(result["truncated"])
            self.assertTrue(result["text"].startswith("甲乙"))

            gb18030 = Path(root) / "gb18030.txt"
            gb18030.write_bytes("合成中文".encode("gb18030"))
            result = read_document(gb18030)
            self.assertTrue(result["readable"])
            self.assertFalse(result["truncated"])
            self.assertEqual(result["text"], "合成中文")

    def test_pdf_and_office_size_limit_precedes_parsing(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            for extension in (".pdf", ".docx", ".pptx", ".xlsx"):
                with self.subTest(extension=extension):
                    path = Path(root) / f"oversize{extension}"
                    path.write_bytes(b"not-a-real-document")
                    result = read_document(path, max_bytes=8)
                    self.assertFalse(result["readable"])
                    self.assertEqual(result["error"], "file_too_large")
                    self.assertEqual(result["max_bytes"], 8)

    def test_document_size_limit_environment(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "oversize.pdf"
            path.write_bytes(b"0123456789")
            with mock.patch.dict("os.environ", {"WECHAT_MCP_MAX_DOCUMENT_BYTES": "4"}):
                result = read_document(path)
            self.assertFalse(result["readable"])
            self.assertEqual(result["error"], "file_too_large")

    def test_xlsx_sheet_and_row_limits(self) -> None:
        from openpyxl import Workbook

        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "limits.xlsx"
            book = Workbook()
            first = book.active
            first.title = "LongSheet"
            for row in range(201):
                first.cell(row=row + 1, column=1, value=row)
            for index in range(10):
                book.create_sheet(f"Sheet{index + 2}")
            book.save(path)
            book.close()

            result = read_document(path)
            self.assertTrue(result["readable"])
            self.assertTrue(result["truncated"])
            self.assertEqual(result["sheets"], 11)
            self.assertEqual(result["rows_read"], 200)
            self.assertEqual(result["limit_reasons"], ["max_sheets", "max_rows_per_sheet"])
            self.assertEqual(result["row_limited_sheets"], ["LongSheet"])
            self.assertEqual(result["limits"], {"max_sheets": 10, "max_rows_per_sheet": 200})

    def test_export_failure_preserves_local_availability(self) -> None:
        parsed = {
            "msg_id": 7,
            "kind": "file",
            "candidates": [{"kind": "file", "relative_path": "attachment/synthetic", "name": "clip"}],
        }
        cases = (
            ("safe_copy_failed", None, False),
            ("copied_file_missing", None, True),
            ("copy_size_mismatch", b"xx", True),
        )
        with tempfile.TemporaryDirectory() as root:
            for error, export_data, copied in cases:
                with self.subTest(error=error):
                    client = FakeMediaClient(Path(root) / error, export_data, copied=copied)
                    result = MediaResolver(client=client).export(parsed)  # type: ignore[arg-type]
                    self.assertTrue(result["available_local"])
                    self.assertFalse(result["exported"])
                    self.assertEqual(result["error"], error)

    def test_unknown_isobmff_does_not_gain_mp4_suffix(self) -> None:
        parsed = {
            "msg_id": 8,
            "kind": "file",
            "candidates": [{"kind": "file", "relative_path": "attachment/synthetic", "name": "clip"}],
        }
        with tempfile.TemporaryDirectory() as root:
            client = FakeMediaClient(Path(root) / "export", b"abc")
            result = MediaResolver(client=client).export(parsed)  # type: ignore[arg-type]
            self.assertTrue(result["exported"])
            self.assertTrue(result["available_local"])
            self.assertEqual(client.output_name, "8_clip")


if __name__ == "__main__":
    unittest.main()

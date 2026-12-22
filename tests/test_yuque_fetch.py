"""用本地响应验证只读脚本和主 CLI 的文件契约，不访问网络。"""

import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import quote

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import yuque
import yuque_fetch as reader


URL = "https://www.yuque.com/team/book/doc"
BOOKS = {"data": [{"slug": "book", "id": 1, "namespace": "team/book"}]}
DOC = {"data": {"book_id": 1, "slug": "doc", "id": 2, "title": "样例", "type": "Table"}}
SCHEMA = {"data": {"sheet": [{"id": "s", "columns": [
    {"id": "a", "name": "状态", "type": "select", "options": None},
    {"id": "b", "name": "版本", "type": "multiSelect", "options": None},
]}]}}
FIRST = {"data": [{"uuid": "x", "sheet_id": "s", "data": '{"a":{"value":"v"},"userId":1}'}],
         "total": 2, "hasMore": True, "users": [{"id": 1}]}
LAST = {"data": [{"uuid": "y", "sheet_id": "s", "data": {"b": {"value": ["m"]}}}], "hasMore": False}


class TestReadOnly(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.out = Path(root.name) / "out"
        env = patch.dict(os.environ, YUQUE_SESSION=" fake-token\n")
        env.start()
        self.addCleanup(env.stop)

    def load(self, name):
        return json.loads((self.out / name).read_bytes())

    def test_standalone_and_cli_without_site_packages(self):
        for script, args in (("yuque.py", ["read"]), ("yuque_fetch.py", [])):
            result = subprocess.run([sys.executable, "-BS", str(SCRIPTS / script), *args, "--help"],
                                    check=True, capture_output=True, text=True)
            self.assertIn("--out", result.stdout)
        self.assertNotIn("publish", result.stdout)

    def test_standard_library_read_list_and_toc(self):
        with patch.object(yuque, "requests", None), \
             patch.object(reader.ReadClient, "_get", return_value=(200, "text/markdown", b"# Read")):
            self.assertEqual(yuque.read_url(URL, output_format="text")["text"], "# Read")
            with patch.object(reader.ReadClient, "request_json", side_effect=[
                BOOKS, {"data": [{"slug": "doc", "id": 2}]}, BOOKS, {"data": []},
            ]):
                self.assertEqual(yuque.list_book(URL)["docs"][0]["url"], URL)
                self.assertEqual(yuque.toc_book(URL)["nodes"], [])
            with self.assertRaisesRegex(reader.YuqueError, "requests"):
                yuque.YuqueClient("https://www.yuque.com")

    def test_only_get_no_redirect_and_no_cookie_in_error(self):
        with patch.object(reader, "build_opener") as opener:
            client = reader.ReadClient("https://www.yuque.com")
            for method in ("POST", "PUT", "DELETE"):
                with self.assertRaises(reader.YuqueError):
                    client.request_json(method, "/api/docs")
            with self.assertRaises(reader.YuqueError):
                client.read_markdown("https://other.yuque.com/team/book/doc")
            opener.return_value.open.assert_not_called()
            self.assertIsNone(reader.NoRedirect().redirect_request(None, None, 302, "", {}, URL))
            opener.return_value.open.side_effect = ValueError("header: _yuque_session=fake-token")
            with patch("sys.stderr", new_callable=io.StringIO) as err:
                self.assertEqual(reader.run_fetch(URL, self.out, True, 10), 1)
                self.assertNotIn("fake-token", err.getvalue())
            request = opener.return_value.open.call_args.args[0]
            self.assertEqual(request.get_method(), "GET")
            self.assertEqual(request.get_header("Cookie"), "_yuque_session=fake-token")
        for bad in ("   ", "x\ny", "x;other=1", "token\x7f"):
            with patch.dict(os.environ, YUQUE_SESSION=bad), self.assertRaises(reader.YuqueError):
                reader.ReadClient("https://www.yuque.com")

    def test_markdown_bytes_temp_directory_and_no_overwrite(self):
        body = b'\xef\xbb\xbf{"info":100,"error":3}\r\n'
        with patch.object(reader.tempfile, "tempdir", str(self.out.parent)), \
             patch.object(reader.ReadClient, "_get", return_value=(200, "text/markdown", body)) as get, \
             patch("sys.stdout", new_callable=io.StringIO) as out, patch.object(sys, "argv", ["fetch", URL]):
            self.assertEqual(reader.main(), 0)
            summary = json.loads(out.getvalue())
            self.assertEqual(summary["mode"], "markdown")
            directory = Path(summary["directory"])
            get.assert_called_once_with(URL + "/markdown", reader.MARKDOWN_OPTIONS)
            self.assertEqual((directory / "document.md").read_bytes(), body)
            with self.assertRaises(reader.YuqueError):
                reader.output_directory(directory)
            self.assertEqual((directory / "document.md").read_bytes(), body)

    def test_table_files_for_quarterly_audit(self):
        responses = [BOOKS, DOC, SCHEMA, FIRST, LAST]
        with patch.object(reader.ReadClient, "_get", return_value=(404, "text/html", b"missing")), \
             patch.object(reader.ReadClient, "request_json", side_effect=responses) as api, \
             patch("sys.stdout", new_callable=io.StringIO) as output, \
             patch.object(sys, "argv", ["yuque", "read", URL, "--out", str(self.out), "--page-size", "1"]):
            self.assertEqual(yuque.main(), 0)
            summary = json.loads(output.getvalue())
        self.assertEqual((summary["mode"], summary["records"], summary["pages"]), ("table", 2, 2))
        self.assertEqual([c.kwargs["params"]["offset"] for c in api.call_args_list[-2:]], [0, 1])
        self.assertEqual(self.load("document.json"), DOC)
        self.assertEqual(self.load("table.json"), SCHEMA)
        self.assertEqual(self.load("page-1.json"), FIRST)
        self.assertEqual(self.load("page-2.json"), LAST)
        self.assertEqual(self.load("records.json"), {"data": FIRST["data"] + LAST["data"],
                                                  "hasMore": False, "users": FIRST["users"]})
        self.assertEqual([r["fields"] for r in self.load("rows.json")],
                         [{"状态": "v", "版本": None}, {"状态": None, "版本": ["m"]}])
        self.assertEqual(self.out.stat().st_mode & 0o777, 0o700)
        self.assertTrue(all(p.stat().st_mode & 0o777 == 0o600 for p in self.out.iterdir()))

    def test_incomplete_pages_do_not_leave_merged_results(self):
        for i, last in enumerate((reader.YuqueError("offline"), dict(LAST, total=3),
                                  dict(LAST, data=[]), dict(LAST, hasMore=None))):
            folder = self.out / str(i)
            with patch.object(reader.ReadClient, "request_json", side_effect=[BOOKS, DOC, SCHEMA, FIRST, last]), \
                 patch("sys.stderr", new_callable=io.StringIO):
                self.assertEqual(reader.run_fetch(URL, folder, True, 1), 1)
            self.assertTrue((folder / "page-1.json").exists())
            self.assertFalse((folder / "records.json").exists())
            self.assertFalse((folder / "rows.json").exists())

    def test_read_identity_accepts_sparse_and_string_ids(self):
        for i, fields in enumerate(({"slug": "doc"}, {"book_id": 1},
                                    {"book_id": "1", "slug": "doc"}, {"book_id": None, "slug": "doc"})):
            draft = {"data": {"id": 7, "title": "Draft", "content": None, **fields}}
            with self.subTest(fields=fields), patch.object(yuque, "requests", None), \
                 patch.object(reader.ReadClient, "request_json", side_effect=[BOOKS, draft] * 2):
                result = yuque.read_url(URL)
                self.assertEqual(result["content_state"], "not_exposed_or_empty")
                folder = reader.output_directory(self.out / str(i))
                reader.fetch(URL, folder, True)
                self.assertEqual(json.loads((folder / "document.json").read_bytes()), draft)

    def test_read_identity_rejects_explicit_conflicts(self):
        for fields in ({"book_id": "2"}, {"slug": "other"}, {"book_id": True}):
            doc = {"data": {**DOC["data"], **fields}}
            with self.subTest(fields=fields), patch.object(yuque, "requests", None), \
                 patch.object(reader.ReadClient, "request_json", side_effect=[BOOKS, doc] * 2):
                with self.assertRaisesRegex(reader.YuqueError, "不匹配"):
                    yuque.read_url(URL)
                with self.assertRaisesRegex(reader.YuqueError, "不匹配"):
                    reader.fetch(URL, reader.output_directory(self.out), True)
                self.assertFalse((self.out / "document.json").exists())

    def test_interrupted_write_preserves_pages_without_partial_results(self):
        original = os.fdopen

        def fail_records_write(fd, *args, **kwargs):
            stream = original(fd, *args, **kwargs)
            write = stream.write

            def interrupted(data):
                if b'"users"' in data and b'"uuid": "y"' in data:
                    write(data[:32])
                    raise OSError("simulated disk full")
                return write(data)

            stream.write = interrupted
            return stream

        responses = [BOOKS, DOC, SCHEMA, FIRST, LAST]
        with patch.object(reader.ReadClient, "request_json", side_effect=responses), \
             patch.object(reader.os, "fdopen", side_effect=fail_records_write), \
             patch("sys.stderr", new_callable=io.StringIO):
            self.assertEqual(reader.run_fetch(URL, self.out, True, 1), 1)
        self.assertEqual(self.load("page-1.json"), FIRST)
        self.assertEqual(self.load("page-2.json"), LAST)
        self.assertEqual({p.name for p in self.out.iterdir()},
                         {"document.json", "table.json", "page-1.json", "page-2.json"})

    def test_save_does_not_overwrite_or_leave_failed_serialization(self):
        reader.output_directory(self.out)
        reader.save(self.out, "document.md", b"original")
        with self.assertRaises(FileExistsError):
            reader.save(self.out, "document.md", b"replacement")
        with self.assertRaises(TypeError):
            reader.save(self.out, "invalid.json", {"bad": object()})
        self.assertEqual((self.out / "document.md").read_bytes(), b"original")
        self.assertEqual(list(self.out.iterdir()), [self.out / "document.md"])

    def test_refresh_replaces_schema_for_saved_rows(self):
        old = {"data": {"sheet": [{"id": "s", "columns": []}]}}
        with patch.object(reader.ReadClient, "request_json", side_effect=[BOOKS, DOC, old, FIRST, LAST, SCHEMA]):
            reader.fetch(URL, reader.output_directory(self.out), True, 1)
        self.assertEqual(self.load("table-original.json"), old)
        self.assertEqual(self.load("table.json"), SCHEMA)
        self.assertEqual(len(self.load("rows.json")), 2)

    def test_failed_schema_refresh_keeps_original(self):
        old = {"data": {"sheet": [{"id": "s", "columns": []}]}}
        reader.save(reader.output_directory(self.out), "table.json", old)
        with patch.object(reader.os, "fsync", side_effect=OSError("disk full")), self.assertRaises(OSError):
            reader._save_files(self.out, {"table.json": SCHEMA}, refresh_schema=True)
        self.assertEqual(self.load("table.json"), old)
        self.assertEqual(list(self.out.iterdir()), [self.out / "table.json"])

    def test_document_ocr_and_identity(self):
        image = {"src": "https://example.org/1", "search": "图", "ocrLocations": [{"text": "图"}]}
        card = '<card name="image" value="data:' + quote(json.dumps(image)) + '"></card>'
        doc = {"data": dict(DOC["data"], type="Doc", content=card)}
        with patch.object(reader.ReadClient, "request_json", side_effect=[BOOKS, doc]):
            summary = reader.fetch(URL, reader.output_directory(self.out), True)
        self.assertEqual(summary["images"], 1)
        self.assertEqual(self.load("images.json"), [image])
        self.assertEqual(self.load("document.json"), doc)
        with patch.object(reader.ReadClient, "request_json", side_effect=[BOOKS, doc]), \
             self.assertRaises(reader.YuqueError):
            reader.fetch(URL + "2", self.out, True)

    def test_note_and_book_files(self):
        note = {"data": {"title": "note", "content": "<p>Hello</p>"}}
        docs = {"data": [{"slug": "doc"}]}
        for mode, path, responses in (("note", "team/notes/123", [note]), ("book", "team/book", [BOOKS, docs])):
            directory = reader.output_directory(self.out / mode)
            with patch.object(reader.ReadClient, "request_json", side_effect=responses):
                summary = reader.fetch("https://www.yuque.com/" + path, directory)
            self.assertEqual(summary["mode"], mode)
            self.assertEqual(self.load(f"{mode}/{mode}.json"), responses[-1])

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
DRAFT = dict(DOC["data"], type="Doc", draft_version=30, title_draft="草稿标题",
             content="发布版", body="发布版", body_asl="发布版", word_count=0,
             body_draft="<p>新正文</p>", body_draft_asl="<p>Lake 原文</p>",
             collab={"token": "private-token"}, password="private-password")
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
            self.assertIn("--draft", result.stdout)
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
        doc = dict(DOC["data"], type="Doc", published_at="2026-12-01", content_modified=True)
        with patch.object(reader.tempfile, "tempdir", str(self.out.parent)), \
             patch.object(reader.ReadClient, "_get", return_value=(200, "text/markdown", body)) as get, \
             patch.object(reader.ReadClient, "request_json", side_effect=[BOOKS, {"data": doc}]) as api, \
             patch("sys.stderr", new_callable=io.StringIO) as err, \
             patch("sys.stdout", new_callable=io.StringIO) as out, patch.object(sys, "argv", ["fetch", URL]):
            self.assertEqual(reader.main(), 0)
            summary = json.loads(out.getvalue())
            self.assertEqual(summary["mode"], "markdown")
            self.assertTrue(summary["has_unpublished_changes"])
            self.assertEqual(err.getvalue().strip(), summary["notice"])
            api.assert_called_with("GET", "/api/docs/doc", params={"book_id": 1})
            directory = Path(summary["directory"])
            get.assert_called_once_with(URL + "/markdown", reader.MARKDOWN_OPTIONS)
            self.assertEqual((directory / "document.md").read_bytes(), body)
            with self.assertRaises(reader.YuqueError):
                reader.output_directory(directory)
            self.assertEqual((directory / "document.md").read_bytes(), body)

    def test_notice_only_for_published_doc_with_confirmed_changes(self):
        doc = dict(DOC["data"], type="Doc", published_at="2026-12-01", content_modified=True,
                   content="<p>发布版</p>", draft_version=107, status=0)
        for change in ({"published_at": None}, {"content_modified": False}, {"content_modified": None},
                       {"content_modified": "false"}, {"type": "Table"}, {"format": "laketable"}):
            with self.subTest(change=change):
                self.assertEqual(reader.draft_notice({**doc, **change}), {})
        with patch.object(yuque, "requests", None), patch.object(reader.ReadClient, "request_json",
                side_effect=[BOOKS, {"data": doc}, BOOKS, {"data": doc}]) as api:
            result = yuque.read_url(URL)
            self.assertEqual(result["text"], "发布版")
            self.assertTrue(result["has_unpublished_changes"])
            summary = reader.fetch(URL, reader.output_directory(self.out), force_api=True)
            self.assertEqual(summary["notice"], result["notice"])
            self.assertEqual(self.load("document.json"), {"data": doc})
            self.assertEqual(api.call_count, 4)

    def test_published_read_never_uses_draft_as_lake_body(self):
        for published_lake in ("发布版 Lake", ""):
            doc = dict(DRAFT, published_at="2026-12-01", status=0, content_modified=True,
                       content="", body="", body_asl=published_lake)
            with self.subTest(lake=published_lake), patch.object(yuque, "requests", None), \
                 patch.object(reader.ReadClient, "request_json", side_effect=[BOOKS, {"data": doc}]), \
                 patch("sys.stdout", new_callable=io.StringIO) as out:
                result = yuque.read_url(URL, output_format="raw")
                self.assertTrue(result["has_unpublished_changes"])
                self.assertEqual(result["content_lake"], published_lake)
                yuque.print_result(result, "raw")
                self.assertEqual(out.getvalue(), published_lake + "\n")

    def test_draft_text_keeps_images_indentation_and_literal_entities(self):
        body = ('<p>  示例  </p><img src="a"><img src="b"/>'
                '<pre><code>if x &lt; 2:\n    <span>print("&amp;lt;")</span>\n\n\treturn</code></pre>'
                '<p>末尾 &amp;amp;</p><card name="image"></card>')
        doc = dict(DRAFT, body_draft=body)
        with patch.object(reader.ReadClient, "request_json", side_effect=[BOOKS, {"data": doc}]):
            result = yuque.read_url(URL, draft=True)
        self.assertEqual(result["content_html"], body)
        self.assertEqual(result["text"], '示例\n[图片]\n[图片]\nif x < 2:\n    print("&lt;")\n\n\treturn\n末尾 &amp;\n[图片]')
        self.assertEqual(yuque.html_to_text('<img src="only.png">'), "[图片]")

    def test_empty_unpublished_doc_reads_draft_automatically(self):
        empty = dict(DOC["data"], type="Doc", status=0, published_at=None, content=" ", body_asl="")
        for fmt in ("text", "json", "raw", "files"):
            with self.subTest(fmt=fmt), patch.object(yuque, "requests", None), \
                 patch.object(reader.ReadClient, "read_markdown", return_value=None), \
                 patch.object(reader.ReadClient, "request_json",
                              side_effect=[BOOKS, {"data": empty}, {"data": DRAFT}]) as api:
                if fmt == "files":
                    result = reader.fetch(URL, reader.output_directory(self.out))
                    self.assertEqual(result["mode"], "draft")
                    self.assertEqual(self.load("document.json")["data"]["body_draft"], DRAFT["body_draft"])
                else:
                    result = yuque.read_url(URL, output_format=fmt)
                    self.assertEqual((result["source"], result["text"]), ("draft", "新正文"))
                self.assertEqual(result["draft_version"], 30)
                self.assertNotIn("notice", result)
                self.assertEqual(api.call_count, 3)
                api.assert_called_with("GET", "/api/docs/doc", params={"book_id": 1, "mode": "edit"})

    def test_auto_draft_requires_unpublished_empty_document(self):
        doc = dict(DOC["data"], type="Doc")
        self.assertTrue(reader.should_read_draft(dict(doc, published_at=None)))
        self.assertTrue(reader.should_read_draft(dict(doc, published_at=None, body_draft_asl="仅有草稿")))
        self.assertFalse(reader.should_read_draft(doc))
        for changes in ({"status": 1}, {"status": "published"}, {"published_at": "2026-12-01"},
                        {"first_published_at": "2026-12-01"}, {"type": "Table"}, {"format": "laketable"},
                        {"content": "正文"}, {"body_html": "<img>"}, {"body": "正文"}, {"body_asl": "Lake"}):
            with self.subTest(changes=changes):
                data = {**doc, "status": 0, "published_at": None, **changes}
                self.assertFalse(reader.should_read_draft(data))

    def test_auto_draft_permission_failure_is_reported(self):
        empty = dict(DOC["data"], type="Doc", status=0, content="")
        with patch.object(yuque, "requests", None), patch.object(reader.ReadClient, "request_json",
                side_effect=[BOOKS, {"data": empty}, reader.YuqueHttpError(403, "无权限")]), \
             self.assertRaisesRegex(reader.YuqueError, "无权限"):
            yuque.read_url(URL, force_api=True)

    def test_draft_cli_selects_only_editor_content(self):
        for fmt in ("text", "json", "raw"):
            with self.subTest(fmt=fmt), patch.object(reader.ReadClient, "read_markdown") as export, \
                 patch.object(reader.ReadClient, "request_json", side_effect=[BOOKS, {"data": DRAFT}]) as api, \
                 patch.object(sys, "argv", ["yuque", "read", URL, "--draft", "--format", fmt]), \
                 patch("sys.stdout", new_callable=io.StringIO) as out:
                self.assertEqual(yuque.main(), 0)
                export.assert_not_called()
                api.assert_called_with("GET", "/api/docs/doc", params={"book_id": 1, "mode": "edit"})
                output = out.getvalue()
                self.assertNotIn("发布版", output)
                self.assertNotIn("private-", output)
                if fmt == "text":
                    self.assertEqual(output, "草稿标题\n草稿版本：30\n\n新正文\n")
                elif fmt == "raw":
                    self.assertEqual(output.strip(), DRAFT["body_draft"])
                else:
                    result = json.loads(output)
                    self.assertEqual(result["content_lake"], DRAFT["body_draft_asl"])
                    self.assertEqual(result["text"], "新正文")
                    self.assertEqual(result["source"], "draft")

    def test_draft_lake_only_and_filtered_files(self):
        image = {"search": "草稿图片"}
        lake = '<card name="image" value="data:' + quote(json.dumps(image)) + '"></card>'
        doc = {"data": dict(DRAFT, body_draft=None, body_draft_asl=lake)}
        with patch.object(reader.ReadClient, "request_json", side_effect=[BOOKS, doc]):
            result = yuque.read_url(URL, draft=True)
            self.assertEqual(result["content_state"], "lake_only")
            self.assertEqual(result["content_html"], "")
            self.assertEqual(result["content_lake"], lake)
        for main, argv in ((reader.main, ["fetch"]), (yuque.main, ["yuque", "read"])):
            folder = self.out / argv[0]
            with patch.object(reader.ReadClient, "request_json", side_effect=[BOOKS, doc]), \
                 patch.object(sys, "argv", argv + [URL, "--draft", "--out", str(folder)]), \
                 patch("sys.stdout", new_callable=io.StringIO) as out:
                self.assertEqual(main(), 0)
                summary = json.loads(out.getvalue())
                self.assertEqual((summary["mode"], summary["draft_version"]), ("draft", 30))
                saved = self.load(folder / "document.json")
                self.assertEqual(saved["data"]["body_draft_asl"], lake)
                self.assertNotIn("private-", json.dumps(saved))
                self.assertNotIn("body_asl", saved["data"])
                self.assertEqual(self.load(folder / "images.json"), [image])

    def test_draft_rejects_missing_body_version_wrong_document_or_table(self):
        for changes in ({"body_draft": " ", "body_draft_asl": None}, {"draft_version": None},
                        {"slug": "another"}, {"book_id": 3}, {"type": "Table"}):
            with self.subTest(changes=changes), patch.object(reader.ReadClient, "request_json",
                    side_effect=[BOOKS, {"data": dict(DRAFT, **changes)}]), self.assertRaises(reader.YuqueError):
                yuque.read_url(URL, draft=True)
        for path in ("team/book", "team/notes/1"):
            with patch.object(reader.ReadClient, "request_json") as api, self.assertRaises(reader.YuqueError):
                yuque.read_url("https://www.yuque.com/" + path, draft=True)
            api.assert_not_called()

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

import io
import json
import os
import subprocess
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import Mock, patch

from pypdf import PdfWriter
from pypdf.generic import DictionaryObject, NameObject, DecodedStreamObject

import research_reader as reader
from url_enricher import EnrichmentError


def pdf_bytes(*texts, password=None):
    writer = PdfWriter()
    for text in texts:
        page = writer.add_blank_page(width=300, height=300)
        font = DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"), NameObject("/BaseFont"): NameObject("/Helvetica")})
        page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})})
        stream = DecodedStreamObject()
        stream.set_data(f"BT /F1 12 Tf 20 200 Td ({text}) Tj ET".encode())
        page[NameObject("/Contents")] = writer._add_object(stream)
    if password:
        writer.encrypt(password)
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


class DocumentReaderTests(unittest.TestCase):
    def test_small_container_never_starts_local_chromium(self):
        with patch.object(reader, "_container_memory", return_value=(512 * 1024 * 1024, 400 * 1024 * 1024)), patch.dict(os.environ, {"NOEMA_RESEARCH_BROWSER_CDP_URL": ""}), patch.object(reader.subprocess, "Popen") as start:
            with self.assertRaisesRegex(EnrichmentError, "browser_memory_unavailable"):
                reader.read_public_document("https://example.org/", render_js=True)
        start.assert_not_called()

    def test_pdf_budget_leaves_memory_for_the_bot(self):
        process = Mock()
        process.communicate.return_value = (json.dumps({"ok": True, "text": "PDF"}), "")
        process.returncode = 0
        process.poll.return_value = 0
        with patch.object(reader, "_container_memory", return_value=(512 * 1024 * 1024, 400 * 1024 * 1024)), patch.object(reader.subprocess, "Popen", return_value=process):
            reader.read_public_document("https://example.org/document.pdf")
        request = json.loads(process.communicate.call_args.args[0])
        self.assertEqual(304 * 1024 * 1024, request["memory_budget"])

    def test_pdf_pages_are_real_text_and_have_continuation(self):
        raw = pdf_bytes("First page research", "Second page result")
        with patch.object(reader.HttpUrlEnricher, "fetch_document", return_value=("https://example.org/document.pdf", raw, "utf-8", "application/pdf")):
            first = reader._read_http("https://example.org/document.pdf", 1, 0)
            second = reader._read_http("https://example.org/document.pdf", 2, 0)
        self.assertIn("First page research", first["text"])
        self.assertEqual(("pdf", 2, 2), (first["reader"], first["total_pages"], first["next_page"]))
        self.assertIn("Second page result", second["text"])
        self.assertIsNone(second["next_page"])

    def test_encrypted_and_image_only_pdf_are_honest_failures(self):
        for raw, error in ((pdf_bytes("Secret", password="password"), "pdf_encrypted"), (pdf_bytes(""), "pdf_no_text")):
            with patch.object(reader.HttpUrlEnricher, "fetch_document", return_value=("https://example.org/p.pdf", raw, "utf-8", "application/pdf")):
                with self.assertRaisesRegex(EnrichmentError, error):
                    reader._read_http("https://example.org/p.pdf", 1, 0)

    def test_html_excerpt_continues_without_skipping_text(self):
        raw = ("<html><title>Research</title><body>" + "word " * 4000 + "</body></html>").encode()
        with patch.object(reader.HttpUrlEnricher, "fetch_document", return_value=("https://example.org/", raw, "utf-8", "text/html")):
            first = reader._read_http("https://example.org/", 1, 0)
            second = reader._read_http("https://example.org/", 1, first["next_offset"])
        self.assertEqual(12000, len(first["text"]))
        self.assertTrue(first["truncated"])
        self.assertIsNone(second["next_offset"])
        large = reader._excerpt("x" * 300000, 240000)
        self.assertTrue(large["source_truncated"])
        self.assertIsNone(large["next_offset"])

    def test_invalid_ranges_and_internal_urls_do_not_start_process(self):
        with patch.object(reader.subprocess, "Popen") as start:
            for arguments in ({"page": 0}, {"offset": -1}, {"render_js": "true"}, {"render_js": True, "page": 2}):
                with self.assertRaises(EnrichmentError):
                    reader.read_public_document("https://example.org/", **arguments)
            with self.assertRaises(EnrichmentError):
                reader.read_public_document("http://169.254.169.254/")
            start.assert_not_called()

    def test_worker_does_not_inherit_credentials_or_app_database_path(self):
        process = Mock()
        process.communicate.return_value = (json.dumps({"ok": True, "text": "Read"}), "")
        process.returncode = 0
        process.poll.return_value = 0
        with patch.dict(os.environ, {"OPENROUTER_API_KEY": "private", "TELEGRAM_BOT_TOKEN": "private", "DATA_DIR": "private"}), patch.object(reader.subprocess, "Popen", return_value=process) as start:
            self.assertEqual("Read", reader.read_public_document("https://example.org/")["text"])
        environment = start.call_args.kwargs["env"]
        self.assertFalse({"OPENROUTER_API_KEY", "TELEGRAM_BOT_TOKEN", "DATA_DIR"} & set(environment))
        self.assertIn("-I", start.call_args.args[0])

    def test_busy_reader_does_not_queue_unbounded_browser_work(self):
        self.assertTrue(reader._READER_SLOT.acquire(blocking=False))
        try:
            with self.assertRaisesRegex(EnrichmentError, "reader_busy"):
                reader.read_public_document("https://example.org/", render_js=True)
        finally:
            reader._READER_SLOT.release()

    def test_timeout_kills_worker_and_releases_slot(self):
        process = Mock(pid=123456789)
        process.communicate.side_effect = [subprocess.TimeoutExpired("worker", 1), ("", "")]
        process.poll.return_value = None
        with patch.object(reader.subprocess, "Popen", return_value=process), patch.object(reader.time, "monotonic", side_effect=[0, 31]):
            with self.assertRaisesRegex(EnrichmentError, "reader_timeout"):
                reader.read_public_document("https://example.org/")
        process.kill.assert_called_once()
        self.assertTrue(reader._READER_SLOT.acquire(blocking=False))
        reader._READER_SLOT.release()

    def test_browser_network_guard_rejects_writes_and_private_targets(self):
        request = SimpleNamespace(method="POST", resource_type="fetch", url="https://example.org/")
        self.assertFalse(reader._browser_request_allowed(request))
        request.method = "GET"
        request.url = "http://169.254.169.254/"
        self.assertFalse(reader._browser_request_allowed(request))

    def test_memory_limit_terminates_reader_and_releases_slot(self):
        process = Mock(pid=123456789)
        process.communicate.side_effect = [subprocess.TimeoutExpired("worker", 1), ("", "")]
        process.poll.return_value = None
        root = Mock()
        root.children.return_value = []
        root.is_running.return_value = True
        root.memory_info.return_value = SimpleNamespace(rss=reader.RSS_LIMIT + 1)
        with patch.object(reader.subprocess, "Popen", return_value=process), patch("psutil.Process", return_value=root):
            with self.assertRaisesRegex(EnrichmentError, "reader_memory_limit"):
                reader.read_public_document("https://example.org/", render_js=True)
        process.kill.assert_called_once()
        self.assertTrue(reader._READER_SLOT.acquire(blocking=False))
        reader._READER_SLOT.release()


class JavaScriptReaderTests(unittest.TestCase):
    def test_operator_remote_browser_uses_a_fresh_context_and_closes_it(self):
        playwright = Mock()
        browser = playwright.chromium.connect_over_cdp.return_value
        context = browser.new_context.return_value
        page = context.new_page.return_value
        page.url = "https://example.org/research"
        page.goto.return_value.status = 200
        page.locator.return_value.inner_text.return_value = "Research source from a clean browser context"
        page.title.return_value = "Research"
        manager = Mock()
        manager.__enter__ = Mock(return_value=playwright)
        manager.__exit__ = Mock(return_value=False)
        with patch.dict(os.environ, {"NOEMA_RESEARCH_BROWSER_CDP_URL": "wss://browser.example.org/operator-endpoint"}), patch("playwright.sync_api.sync_playwright", return_value=manager), patch.object(reader, "_check_url"):
            result = reader._read_browser(page.url, 0)
        self.assertEqual("javascript", result["reader"])
        playwright.chromium.launch.assert_not_called()
        context.close.assert_called_once()
        browser.close.assert_called_once()
        self.assertTrue(browser.new_context.call_args.kwargs["service_workers"] == "block")

    def test_real_chromium_reads_hydrated_text_and_blocks_page_writes(self):
        received = []
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                received.append(("GET", self.path))
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(b'''<html><body><div id="root">Loading</div><script>
setTimeout(()=>document.querySelector('#root').textContent='Hydrated scientific source with a verified result and more than forty characters',200);
fetch('/write',{method:'POST',body:'must never reach server'}).catch(()=>{});
fetch('http://169.254.169.254/latest/meta-data/').catch(()=>{});
</script></body></html>''')
            def do_POST(self):
                received.append(("POST", self.path))
                self.send_response(200)
                self.end_headers()
            def log_message(self, *args):
                pass
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        original = reader._check_url
        def test_url_gate(url):
            if url.startswith(f"http://127.0.0.1:{server.server_port}/"):
                return
            original(url)
        try:
            with patch.object(reader, "_check_url", side_effect=test_url_gate):
                result = reader._read_browser(f"http://127.0.0.1:{server.server_port}/", 0)
            self.assertEqual("javascript", result["reader"])
            self.assertIn("Hydrated scientific source", result["text"])
            self.assertFalse(any(method == "POST" for method, _ in received))
        finally:
            server.shutdown()
            server.server_close()

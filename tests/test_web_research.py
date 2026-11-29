import sqlite3
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import bot
from artifact_service import ArtifactService
from streaming_runtime import ToolPackResolver, artifact_request_extension, enforce_artifact_request, agent_tool_choice, MAX_AGENT_ROUNDS
from url_enricher import EnrichmentError, UrlEnrichment


class WebResearchTests(unittest.TestCase):
    def test_file_delivery_allows_prerequisite_research_and_has_final_delivery_guard(self):
        artifact = {"type": "function", "function": {"name": "artifact_create"}}
        self.assertEqual("required", agent_tool_choice(artifact, 0, needs_artifact=True))
        self.assertEqual("auto", agent_tool_choice(artifact, 1, needs_artifact=True))
        self.assertEqual(artifact, agent_tool_choice(artifact, MAX_AGENT_ROUNDS - 2, needs_artifact=True))
        self.assertEqual(artifact, agent_tool_choice(artifact, 2, needs_artifact=True, force_artifact=True))
        self.assertEqual("auto", agent_tool_choice(artifact, 2, needs_artifact=True, has_artifact=True))

    def test_agent_can_read_multiple_sources_before_creating_requested_file(self):
        calls = ["internet_search", "internet_read", "internet_search", "internet_read", "internet_read", "artifact_create"]
        choices = []
        def provider(owner, messages, tools, choice):
            choices.append(choice)
            name = calls.pop(0)
            arguments = {"filename": "report.txt", "content": "Verified sources"} if name == "artifact_create" else {}
            return {"role": "assistant", "content": "", "tool_calls": [{"id": str(len(choices)), "function": {"name": name, "arguments": json.dumps(arguments)}}]}
        def execute(owner, name, arguments):
            if name == "artifact_create":
                return {"ok": True, "tool": name, "artifact": {"artifact_id": "trial", "filename": "report.txt"}}
            return {"ok": True, "tool": name, "text": "Source finding"}
        with patch.object(bot, "record_user_request"), patch.object(bot, "system_prompt", return_value="system"), patch.object(bot, "conversation_context", return_value=[]), patch.object(bot, "add_message"), patch.dict(bot._LAST_RETRIEVAL, {}, clear=True), patch.object(bot, "call_or", side_effect=provider), patch.object(bot, "execute_tool", side_effect=execute), patch.object(bot, "artifact_store"):
            bot.ask(11, "Исследуй источники и сделай файл report.txt")
        self.assertEqual(6, len(choices))
        self.assertEqual(["auto"] * 4, choices[1:5])

    def test_agent_searches_reads_then_answers_from_tool_results(self):
        def tool(name, args):
            return {"role": "assistant", "content": "", "tool_calls": [{"id": name, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}
        responses = [
            tool("internet_search", {"query": "original research"}),
            tool("internet_read", {"url": "https://example.org/research"}),
            {"role": "assistant", "content": "Источник сообщает результат: https://example.org/research"},
        ]
        page = UrlEnrichment(url="https://example.org/research", title="Original research", page_text="Primary source finding")
        seen_tool_outputs = []
        def provider(owner, messages, tools, choice):
            seen_tool_outputs.append([json.loads(message["content"]) for message in messages if message.get("role") == "tool"])
            return responses.pop(0)
        with patch.object(bot, "record_user_request"), patch.object(bot, "system_prompt", return_value="system"), patch.object(bot, "conversation_context", return_value=[]), patch.object(bot, "add_message"), patch.dict(bot._LAST_RETRIEVAL, {}, clear=True), patch.object(bot, "call_or", side_effect=provider), patch.object(bot, "web_search_live", return_value={"ok": True, "results": [{"title": "Original research", "url": page.url}]}), patch.object(bot, "read_public_document", return_value={"ok": True, "url": page.url, "text": page.page_text}):
            answer = bot.ask(11, "Найди в интернете научную статью и объясни результат")
        self.assertIn(page.url, answer)
        self.assertEqual("search_snippet", seen_tool_outputs[1][0]["evidence_level"])
        self.assertEqual("Primary source finding", seen_tool_outputs[2][1]["text"])

    def test_research_and_shopping_are_not_short_circuited_to_a_link_dump(self):
        with patch.object(bot, "web_search_live") as search, patch.object(bot, "search_products_live") as products:
            for text in ("найди в интернете исследования сна", "подбери объявления на Авито до 5000 руб", "исследуй последние новости и сравни источники"):
                self.assertIsNone(bot.direct_live_request(text))
            search.assert_not_called()
            products.assert_not_called()

    def test_search_site_is_enforced_and_results_are_snippets(self):
        results = {"ok": True, "results": [
            {"title": "Объявление", "url": "https://www.avito.ru/item/123", "snippet": "Цена в поиске"},
            {"title": "Дубликат", "url": "https://www.avito.ru/item/123"},
            {"title": "Другой сайт", "url": "https://avito.ru.other.example/item"},
            {"title": "Внутренняя ссылка", "url": "http://127.0.0.1"},
        ]}
        with patch.object(bot, "web_search_live", return_value=results) as search:
            found = bot.internet_search(11, "велосипед Москва", site="avito.ru")
        self.assertEqual("велосипед Москва site:avito.ru", search.call_args.args[0])
        self.assertEqual(1, len(found["results"]))
        self.assertEqual("search_snippet", found["evidence_level"])
        self.assertIn("retrieved_at", found)

    def test_invalid_site_and_empty_search_do_not_contact_provider(self):
        with patch.object(bot, "web_search_live") as search:
            self.assertFalse(bot.internet_search(11, "", site="avito.ru")["ok"])
            self.assertFalse(bot.internet_search(11, "test", site="avito.ru OR anything")["ok"])
            search.assert_not_called()

    def test_failed_search_remains_failure(self):
        with patch.object(bot, "web_search_live", return_value={"ok": False, "results": []}):
            self.assertFalse(bot.internet_search(11, "test")["ok"])

    def test_read_is_bounded_and_explicitly_untrusted(self):
        page = UrlEnrichment(url="https://example.org/paper", title="Research", page_text="Abstract " * 2000)
        with patch.object(bot, "read_public_document", return_value={"text": page.page_text}):
            result = bot.execute_tool(11, "internet_read", {"url": page.url})
        self.assertTrue(result["ok"])
        self.assertEqual(12000, len(result["text"]))
        self.assertTrue(result["untrusted_content"])
        self.assertEqual("page_excerpt", result["evidence_level"])
        self.assertNotIn("canonical_url", result)

    def test_reader_blocks_private_urls_credentials_and_non_http(self):
        with patch.object(bot, "read_public_document") as adapter:
            for url in ("http://127.0.0.1/", "http://169.254.169.254/", "file:///etc/passwd", "https://user:secret@example.org/"):
                self.assertFalse(bot.internet_read(11, url)["ok"])
            adapter.assert_not_called()

    def test_reader_reports_denied_pdf_and_failure_without_private_text(self):
        for message, expected in (("http_403", "http_403"), ("not_html:application/pdf", "not_html"), ("decode_failed:private", "page_unavailable")):
            with patch.object(bot, "read_public_document", side_effect=EnrichmentError(message)):
                result = bot.internet_read(11, "https://example.org/paper")
            self.assertFalse(result["ok"])
            self.assertEqual(expected, result["error"])
            self.assertNotIn("private", str(result))

    def test_research_read_and_code_artifact_are_available(self):
        names = ToolPackResolver().select_names("Напиши server.go файлом")
        self.assertTrue({"internet_search", "internet_read", "get_weather", "artifact_create"} <= names)
        self.assertEqual(".go", artifact_request_extension("Напиши server.go файлом"))
        self.assertEqual("service.go", enforce_artifact_request({"filename": "service.docx"}, "Напиши server.go файлом")["filename"])
        self.assertEqual("", artifact_request_extension("Объясни server.go"))

    def test_code_and_config_files_preserve_exact_contents_and_archive_structure(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as directory:
            db = Path(directory) / "artifacts.db"
            def connection():
                result = sqlite3.connect(db)
                result.row_factory = sqlite3.Row
                return result
            service = ArtifactService(connection, Path(directory) / "files")
            code = 'package main\nfunc main() {\n\tprintln("a*b", `quoted`)\n}\n'
            config = 'services:\n  app:\n    environment:\n      VALUE: "a*b"\n'
            for name, content in (("main.go", code), ("compose.yml", config)):
                item = service.create(11, name, content)
                path = service.metadata(item["artifact_id"], 11, include_path=True)["local_path"]
                self.assertEqual(content.encode(), Path(path).read_bytes())
            item = service.create(11, "project.zip", files=[{"name": "src/main.go", "content": code}, {"name": "compose.yml", "content": config}])
            path = service.metadata(item["artifact_id"], 11, include_path=True)["local_path"]
            with zipfile.ZipFile(path) as archive:
                self.assertEqual(code.encode(), archive.read("src/main.go"))
            with self.assertRaises(PermissionError):
                service.metadata(item["artifact_id"], 22)

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import bot
from semantic_runtime import SemanticRuntimeResult


class IPhoneDispatchTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.database = patch.object(bot, "DB", Path(self.temporary.name) / "iphone.sqlite3")
        self.database.start()
        bot.init_db()

    def tearDown(self):
        self.database.stop()
        self.temporary.cleanup()

    def test_semantic_handled_shortcut_uses_shared_history_and_never_legacy(self):
        result = SemanticRuntimeResult("READ_ANSWER", handled=True, reply="Точный ответ")
        with patch.object(bot, "run_semantic_production_turn", return_value=result) as semantic, patch.object(bot, "_stream_agent_response_legacy", side_effect=AssertionError("legacy")), patch.object(bot, "ask", side_effect=AssertionError("old ask")):
            ok, answer = bot.quick_action_result(701, "note", {"text": "Что я сохранял?"}, request_id="iphone-trusted")
        self.assertEqual((True, "Точный ответ"), (ok, answer))
        self.assertEqual("iphone-trusted", semantic.call_args.kwargs["request_id"])
        self.assertIn("messages", semantic.call_args.kwargs["conversation_context"])
        self.assertEqual(["Что я сохранял?", "Точный ответ"], [item["content"] for item in bot.history(701)])

    def test_disabled_semantic_falls_back_once_through_shared_stream(self):
        result = SemanticRuntimeResult("FALLBACK_TO_LEGACY", failure_category="disabled")
        with patch.object(bot, "run_semantic_production_turn", return_value=result), patch.object(bot, "schedule_semantic_shadow_turn"), patch.object(bot, "_stream_agent_response_legacy", return_value=iter([{"type": "done", "text": "Ответ legacy"}])) as legacy, patch.object(bot, "ask", side_effect=AssertionError("old ask")):
            self.assertEqual((True, "Ответ legacy"), bot.quick_action_result(701, "note", {"text": "Вопрос"}))
        legacy.assert_called_once()

    def test_claimed_semantic_failure_never_retries_through_legacy(self):
        result = SemanticRuntimeResult("FAILURE_AFTER_EXECUTION_STARTED", handled=True, reply="Проверь данные перед повтором", execution_started=True)
        with patch.object(bot, "run_semantic_production_turn", return_value=result), patch.object(bot, "_stream_agent_response_legacy", side_effect=AssertionError("must not write again")):
            self.assertEqual((True, result.reply), bot.quick_action_result(701, "note", {"text": "Добавь задачу"}))

    def test_shortcut_request_ids_are_stable_and_owner_device_scoped(self):
        first = bot.quick_action_request_id(701, "device-a", "run-uuid")
        self.assertEqual(first, bot.quick_action_request_id(701, "device-a", "run-uuid"))
        self.assertNotEqual(first, bot.quick_action_request_id(702, "device-a", "run-uuid"))
        self.assertNotEqual(first, bot.quick_action_request_id(701, "device-b", "run-uuid"))
        self.assertNotEqual(bot.quick_action_request_id(701, "device-a"), bot.quick_action_request_id(701, "device-a"))

    def test_empty_shortcut_text_does_not_execute(self):
        with patch.object(bot, "stream_agent_response") as stream:
            self.assertFalse(bot.quick_action_result(701, "note", {"text": ""})[0])
        stream.assert_not_called()


class IPhoneFeedbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_long_reply_is_chunked_for_telegram_and_kept_in_http_response(self):
        message = "Подробный ответ " * 1000
        request = SimpleNamespace(app={"telegram_app": SimpleNamespace(bot=SimpleNamespace())})
        send = AsyncMock(return_value=SimpleNamespace(message_id=1))
        with patch.object(bot, "telegram_send_with_retry", new=send), patch.object(bot, "live_ui_text", side_effect=lambda text: text):
            response = await bot.send_quick_action_feedback(request, 701, True, message)
        self.assertEqual(200, response.status)
        self.assertGreater(send.await_count, 1)
        self.assertTrue(all(len(call.kwargs["text"]) <= 4096 for call in send.await_args_list))

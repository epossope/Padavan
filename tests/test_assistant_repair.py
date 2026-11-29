import asyncio
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import bot
from plan_runtime import BotDomainServices, PlanExecutor, PlanValidator, ValidatedAction
from semantic_core import ActionRequest, EntityReference, SemanticPlan
from streaming_runtime import ToolPackResolver


class AssistantRepairTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = patch.object(bot, "DB", Path(self.temp.name) / "repair.db")
        self.db.start()
        bot.init_db()

    def tearDown(self):
        self.db.stop()
        self.temp.cleanup()

    def test_birthday_short_name_updates_same_identity_and_keeps_avatar_and_history(self):
        person = bot.person_upsert(11, "Семён Петров", aliases=["Сёма"])
        with bot.conn() as connection:
            connection.execute("UPDATE people SET avatar_file_id=77 WHERE id=?", (person["id"],))
        bot.person_interaction(11, person_id=person["id"], interaction="Работаем над ТЦ Наш")
        plan = SemanticPlan("birthday", "commit", actions=[ActionRequest(
            "person", "upsert", fields={"birthday": "11-16"}, entity_refs=[EntityReference("person", "Семён")], action_id="person"
        )])
        validated = PlanValidator(bot.person_entity_resolver()).validate(
            11, plan, conversation_context={}, now=datetime.now(), timezone="Europe/Moscow", request_id="birthday"
        )
        result = PlanExecutor(BotDomainServices(bot), bot.conn).execute(validated, timezone_name="Europe/Moscow")
        self.assertEqual("EXECUTED", result.status)
        profiles = bot.get_people(11)["people"]
        self.assertEqual(1, len(profiles))
        self.assertEqual((person["id"], "11-16", 77), (profiles[0]["id"], profiles[0]["birthday"], profiles[0]["avatar_file_id"]))
        self.assertEqual("Работаем над ТЦ Наш", profiles[0]["recent_interactions"][0]["interaction"])
        self.assertEqual(person["id"], bot.person_upsert(11, "Сёма", notes="Друг")["id"])
        self.assertEqual(person["id"], bot.person_upsert(11, "Семен", notes="Вариант из голосового ввода")["id"])

    def test_foreign_or_deleted_resolved_id_never_creates_a_person(self):
        person = bot.person_upsert(22, "Семён")
        action = ValidatedAction("p", "person", "upsert", {"birthday": "11-16"}, [EntityReference("person", "Семён", resolved_id=person["id"])], [])
        self.assertFalse(BotDomainServices(bot).write(11, action, {}, "Europe/Moscow")["ok"])
        self.assertEqual([], bot.get_people(11)["people"])

    def test_ambiguous_short_name_does_not_create_third_person(self):
        bot.person_upsert(11, "Семён Петров")
        bot.person_upsert(11, "Семён Иванов")
        self.assertFalse(bot.person_upsert(11, "Семён", birthday="11-16")["ok"])
        self.assertEqual(2, len(bot.get_people(11)["people"]))

    def test_project_profile_lookup_is_unicode_case_insensitive_and_owner_scoped(self):
        bot.person_upsert(11, "Семён", projects="ТЦ Наш")
        bot.person_upsert(22, "Чужой", projects="ТЦ Наш")
        self.assertEqual(["Семён"], [p["name"] for p in bot.person_list(11, query="НАШ")["items"]])

    def test_reminder_delivery_is_once_and_keeps_original_time(self):
        original = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
        reminder = bot.save_reminder(11, "Начало дропсов", original)
        bot.mark_reminder_delivered(reminder["id"], 123, False)
        with bot.conn() as connection:
            row = dict(connection.execute("SELECT * FROM reminders WHERE id=?", (reminder["id"],)).fetchone())
        self.assertTrue(row["sent"])
        self.assertEqual("", row["next_followup_at"])
        self.assertEqual(datetime.fromisoformat(original), datetime.fromisoformat(row["remind_at_utc"]))
        with bot.conn() as connection:
            connection.execute("UPDATE reminders SET next_followup_at=? WHERE id=?", (original, reminder["id"]))
        self.assertEqual(([], []), bot.due_reminder_rows(datetime.now(timezone.utc).isoformat()))

    def test_research_and_people_read_tools_available_for_paraphrases(self):
        for question in ("Исследуй варианты ремонта", "А кто работал со мной над Наш?", "А в другом городе?"):
            names = ToolPackResolver().select_names(question)
            self.assertTrue({"internet_search", "get_weather", "get_people"} <= names)

    def test_invalid_origin_keeps_navigation_and_timezone_callback(self):
        with patch.object(bot, "QUICK_ACTIONS_BASE_URL", "http://run-podavan"), patch.object(bot, "app_setting", return_value=""), patch.object(bot, "reply_emoji_palette", return_value=[]):
            text, more = bot.more_page()
            settings = bot.settings_keyboard(11)
        self.assertTrue(any(button.callback_data == "menu:people" for row in more.inline_keyboard for button in row))
        self.assertTrue(any(button.callback_data == "settings:timezone" for row in settings.inline_keyboard for button in row))
        self.assertFalse(any(button.web_app for row in more.inline_keyboard for button in row))


class MenuRepairTests(unittest.IsolatedAsyncioTestCase):
    async def test_menu_interrupts_pending_input_and_accepts_variation_selector(self):
        message = SimpleNamespace(text="⚙\ufe0e Настройки", delete=AsyncMock())
        update = SimpleNamespace(effective_message=message, effective_chat=SimpleNamespace(id=11), effective_user=None)
        context = SimpleNamespace(user_data={"awaiting_task_text": True, "awaiting_personal_api_key": True})
        with patch.object(bot, "register_bot_user"), patch.object(bot, "settings_keyboard", return_value=None), patch.object(bot, "replace_active_ui", new=AsyncMock()) as show:
            await bot.text_handler(update, context)
        show.assert_awaited_once()
        self.assertEqual({}, context.user_data)

    async def test_telegram_rejected_webapp_falls_back_once_without_losing_menu(self):
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
        markup = InlineKeyboardMarkup([[InlineKeyboardButton("App", web_app=WebAppInfo("https://example.org/app"))], [InlineKeyboardButton("Люди", callback_data="menu:people")]])
        send = AsyncMock(side_effect=[bot.BadRequest("BUTTON_URL_INVALID"), SimpleNamespace(message_id=1)])
        context = SimpleNamespace(bot=SimpleNamespace(delete_message=AsyncMock()))
        update = SimpleNamespace(effective_chat=SimpleNamespace(id=11))
        with patch.object(bot, "active_ui_message_id", return_value=None), patch.object(bot, "set_active_ui_message_id"), patch.object(bot, "live_ui_text", side_effect=lambda text: text), patch.object(bot, "live_markup", side_effect=lambda value: value), patch.object(bot, "telegram_send_with_retry", new=send):
            await bot.replace_active_ui(update, context, "Меню", markup)
        self.assertEqual(2, send.await_count)
        self.assertEqual("menu:people", send.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data)

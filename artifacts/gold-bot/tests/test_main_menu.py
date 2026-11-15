"""Tests for the Telegram dashboard keyboard."""
import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from telegram import InlineKeyboardMarkup
from src.handlers import callbacks
from src.utils.keyboards import main_menu_keyboard


class MainMenuTests(unittest.IsolatedAsyncioTestCase):
    def test_dashboard_uses_inline_gold_actions(self):
        keyboard = main_menu_keyboard()

        self.assertIsInstance(keyboard, InlineKeyboardMarkup)
        buttons = [button for row in keyboard.inline_keyboard for button in row]
        actions = {button.callback_data for button in buttons}

        self.assertIn("menu:analyze", actions)
        self.assertIn("menu:confirmation", actions)
        self.assertIn("menu:signal", actions)
        self.assertIn("menu:active", actions)
        self.assertIn("menu:history", actions)
        self.assertIn("menu:alerts", actions)
        self.assertIn("menu:settings", actions)
        self.assertIn("menu:help", actions)
        self.assertTrue(all(button.text for button in buttons))

    async def test_home_callback_restores_dashboard(self):
        query = SimpleNamespace(
            data="menu:home",
            from_user=SimpleNamespace(first_name="Gold"),
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        update = SimpleNamespace(
            callback_query=query,
            effective_chat=SimpleNamespace(id=123),
        )
        context = SimpleNamespace(user_data={})

        with patch.object(callbacks, "welcome_text", return_value="Gold dashboard"):
            await callbacks.handle_callback(update, context)

        query.answer.assert_awaited_once()
        query.edit_message_text.assert_awaited_once()
        args = query.edit_message_text.await_args.args
        kwargs = query.edit_message_text.await_args.kwargs
        self.assertEqual(args[0], "Gold dashboard")
        self.assertIsInstance(kwargs["reply_markup"], InlineKeyboardMarkup)

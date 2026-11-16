"""Tests for the Telegram reply-keyboard menu."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from telegram import ReplyKeyboardMarkup
from src.utils.keyboards import main_menu_keyboard


class MainMenuTests(unittest.TestCase):
    def test_menu_matches_previous_reply_keyboard(self):
        keyboard = main_menu_keyboard()

        self.assertIsInstance(keyboard, ReplyKeyboardMarkup)
        self.assertEqual(
            [[button.text for button in row] for row in keyboard.keyboard],
            [
                ["Recommend", "Analyze"],
                ["Signal", "Trend"],
                ["Levels", "Outlook"],
                ["Active", "News"],
                ["History", "Mode"],
                ["🔔 Alerts", "Settings"],
            ],
        )
        self.assertTrue(keyboard.resize_keyboard)
        self.assertFalse(keyboard.one_time_keyboard)

"""Unit and handler tests for db.py and bot.py."""

import os
import re
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from telegram import User

import bot
from bot import (
    format_anonymous_media_caption,
    format_anonymous_text_message,
    format_sender_header,
    format_sent_timestamps,
)
from db import BotDatabase


class TestBotDatabase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp_dir.name) / "test.db"
        self.db = BotDatabase(self.db_path, database_url="")

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_record_start_and_users(self) -> None:
        c1 = self.db.record_start(555, 555, "alice", "Alice", start_param="ref_6261812670")
        c2 = self.db.record_start(555, 555, "alice_new", "Alice B", start_param="ref_6261812670")
        self.assertEqual(c1, 1)
        self.assertEqual(c2, 2)
        users = self.db.get_recent_users()
        self.assertEqual(len(users), 1)
        self.assertEqual(users[0]["username"], "alice_new")
        self.assertEqual(users[0]["start_count"], 2)

    def test_generate_request_id_format(self) -> None:
        req_id = self.db.generate_request_id()
        self.assertRegex(req_id, r"^#\d{6}$")

    def test_record_and_lookup_sender_across_all_msg_ids(self) -> None:
        self.db.record_message(
            owner_msg_id=101,
            sender_id=555,
            sender_username="alice",
            sender_name="Alice",
            chat_id=555,
            content_preview="hello",
            request_id="#123456",
            info_msg_id=102,
            meta_msg_id=103,
        )
        self.assertEqual(self.db.get_sender_for_owner_message(101), 555)
        self.assertEqual(self.db.get_sender_for_owner_message(102), 555)
        self.assertEqual(self.db.get_sender_for_owner_message(103), 555)
        self.assertIsNone(self.db.get_sender_for_owner_message(999))
        # Ensure single message only counts once in stats
        self.assertEqual(self.db.get_stats(), (1, 0, 1, 1, 0))

    def test_sqlite_migration_from_legacy_schema(self) -> None:
        legacy_path = Path(self.tmp_dir.name) / "legacy.db"
        conn = sqlite3.connect(legacy_path)
        conn.execute(
            """
            CREATE TABLE messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_msg_id INTEGER NOT NULL,
                sender_id INTEGER NOT NULL,
                sender_username TEXT,
                sender_name TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.commit()
        conn.close()

        migrated = BotDatabase(legacy_path, database_url="")
        migrated.record_message(
            owner_msg_id=201,
            sender_id=777,
            sender_username="bob",
            sender_name="Bob",
            chat_id=777,
            request_id="#654321",
            info_msg_id=202,
        )
        self.assertEqual(migrated.get_sender_for_owner_message(201), 777)
        self.assertEqual(migrated.get_sender_for_owner_message(202), 777)

    def test_block_and_unblock(self) -> None:
        self.assertFalse(self.db.is_blocked(42))
        self.db.block_user(42)
        self.assertTrue(self.db.is_blocked(42))
        self.assertTrue(self.db.unblock_user(42))
        self.assertFalse(self.db.is_blocked(42))
        self.assertFalse(self.db.unblock_user(42))

    def test_stats_and_export(self) -> None:
        self.db.record_start(10, 10, "u1", "User 1", "ref_1")
        self.db.record_message(1, 10, "u1", "User 1", chat_id=10, content_preview="hi", request_id="#111111", info_msg_id=11)
        self.db.record_message(2, 10, "u1", "User 1", chat_id=10, content_preview="yo", request_id="#222222", info_msg_id=12)
        self.db.record_message(3, 20, None, "User 2", chat_id=20, content_preview="hey", request_id="#333333", info_msg_id=13)
        self.db.block_user(99)
        self.assertEqual(self.db.get_stats(), (2, 1, 3, 2, 1))
        exported = self.db.export_all()
        self.assertEqual(len(exported["users"]), 2)
        self.assertEqual(len(exported["start_logs"]), 1)
        self.assertEqual(len(exported["messages"]), 3)
        self.assertEqual(len(exported["blocked_users"]), 1)

    def test_format_timestamps_iran_and_utc(self) -> None:
        dt = datetime(2026, 12, 16, 18, 5, 10, tzinfo=timezone.utc)
        iran_str, utc_str = format_sent_timestamps(dt)
        self.assertEqual(utc_str, "2026-12-16 18:05:10")
        self.assertEqual(iran_str, "2026-12-16 21:35:10")

    def test_anonymous_formatting_has_no_sender_info_and_escapes_html(self) -> None:
        anon_text = format_anonymous_text_message(
            "<hello & world>",
            "#123456",
            "2026-12-16 21:35:10",
            "2026-12-16 18:05:10",
        )
        self.assertIn("#123456", anon_text)
        self.assertIn("2026-12-16 21:35:10", anon_text)
        self.assertIn("2026-12-16 18:05:10", anon_text)
        self.assertIn("&lt;hello &amp; world&gt;", anon_text)
        self.assertNotIn("tg://user", anon_text)

        anon_cap = format_anonymous_media_caption(
            "photo <1>",
            "#654321",
            "2026-12-16 21:35:10",
            "2026-12-16 18:05:10",
        )
        self.assertIn("photo &lt;1&gt;", anon_cap)
        self.assertIn("#654321", anon_cap)
        self.assertNotIn("tg://user", anon_cap)

    def test_format_sender_header_escapes_html(self) -> None:
        user = User(id=777, first_name="<Evil>", last_name="&Co", is_bot=False, username="evil_user")
        header = format_sender_header(user, chat_id=888, request_id="#123456")
        self.assertIn("&lt;Evil&gt; &amp;Co", header)
        self.assertIn("@evil_user", header)
        self.assertIn("777", header)
        self.assertIn("888", header)
        self.assertIn("#123456", header)


class TestBotMessageFlow(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp_dir.name) / "flow.db"
        self.test_db = BotDatabase(self.db_path, database_url="")

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    async def test_text_message_sends_anonymous_then_replied_info_and_routes_reply(self) -> None:
        sent_messages: list[dict] = []
        next_msg_id = 500

        async def fake_send_message(**kwargs):
            nonlocal next_msg_id
            next_msg_id += 1
            sent_messages.append({"message_id": next_msg_id, **kwargs})
            return SimpleNamespace(message_id=next_msg_id)

        context = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock(side_effect=fake_send_message)))
        sender = User(id=555, first_name="Alice", is_bot=False, username="alice_u")
        incoming = SimpleNamespace(
            text="Secret hello",
            caption=None,
            photo=None,
            video=None,
            animation=None,
            document=None,
            audio=None,
            voice=None,
            date=datetime(2026, 12, 16, 18, 5, 10, tzinfo=timezone.utc),
            chat_id=555,
            message_id=10,
            reply_text=AsyncMock(),
        )
        update = SimpleNamespace(effective_message=incoming, effective_user=sender)

        with patch.object(bot, "db", self.test_db), patch.dict(os.environ, {"OWNER_CHAT_ID": "99999"}):
            await bot.handle_incoming_message(update, context)

            # 2 messages sent to owner: anonymous message + replied sender info
            self.assertEqual(len(sent_messages), 2)
            anon_sent, info_sent = sent_messages[0], sent_messages[1]

            # 1) Anonymous message must contain text, request id, and Iran/UTC times, and NO sender details
            self.assertEqual(anon_sent["chat_id"], 99999)
            self.assertIn("Secret hello", anon_sent["text"])
            self.assertRegex(anon_sent["text"], r"#\d{6}")
            self.assertIn("2026-12-16 21:35:10", anon_sent["text"])
            self.assertIn("2026-12-16 18:05:10", anon_sent["text"])
            self.assertNotIn("Alice", anon_sent["text"])
            self.assertNotIn("alice_u", anon_sent["text"])
            self.assertNotIn("555", anon_sent["text"])

            # 2) Info message must reply directly to the anonymous message and show sender details
            self.assertEqual(info_sent["chat_id"], 99999)
            self.assertEqual(info_sent["reply_to_message_id"], anon_sent["message_id"])
            self.assertIn("Alice", info_sent["text"])
            self.assertIn("@alice_u", info_sent["text"])
            self.assertIn("555", info_sent["text"])

            # Matching request ID in both messages
            req_id = re.search(r"#\d{6}", anon_sent["text"]).group(0)
            self.assertIn(req_id, info_sent["text"])

            # Owner replying to EITHER anon_msg OR info_msg reaches sender 555
            owner = User(id=99999, first_name="Owner", is_bot=False)
            for target_id in (anon_sent["message_id"], info_sent["message_id"]):
                reply_msg = SimpleNamespace(
                    text="Got it!",
                    reply_to_message=SimpleNamespace(message_id=target_id),
                    reply_text=AsyncMock(),
                    copy=AsyncMock(),
                )
                owner_update = SimpleNamespace(effective_message=reply_msg, effective_user=owner)
                await bot.handle_incoming_message(owner_update, context)
                self.assertEqual(sent_messages[-1]["chat_id"], 555)
                self.assertIn("Got it!", sent_messages[-1]["text"])

    async def test_captionable_media_and_sticker_flows(self) -> None:
        sent_messages: list[dict] = []
        next_msg_id = 800

        async def fake_send_message(**kwargs):
            nonlocal next_msg_id
            next_msg_id += 1
            sent_messages.append({"kind": "text", "message_id": next_msg_id, **kwargs})
            return SimpleNamespace(message_id=next_msg_id)

        async def fake_copy(**kwargs):
            nonlocal next_msg_id
            next_msg_id += 1
            sent_messages.append({"kind": "copy", "message_id": next_msg_id, **kwargs})
            return SimpleNamespace(message_id=next_msg_id)

        context = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock(side_effect=fake_send_message)))
        sender = User(id=666, first_name="Bob", is_bot=False, username="bob_u")

        with patch.object(bot, "db", self.test_db), patch.dict(os.environ, {"OWNER_CHAT_ID": "99999"}):
            # Photo with caption -> 1 copied photo with anonymous caption + 1 replied info message
            photo_msg = MagicMock(
                text=None,
                caption="Nice pic",
                photo=[object()],
                video=None,
                animation=None,
                document=None,
                audio=None,
                voice=None,
                date=datetime(2026, 12, 16, 18, 5, 10, tzinfo=timezone.utc),
                chat_id=666,
                message_id=20,
                copy=AsyncMock(side_effect=fake_copy),
                reply_text=AsyncMock(),
            )
            await bot.handle_incoming_message(
                SimpleNamespace(effective_message=photo_msg, effective_user=sender),
                context,
            )
            self.assertEqual(len(sent_messages), 2)
            self.assertEqual(sent_messages[0]["kind"], "copy")
            self.assertIn("Nice pic", sent_messages[0]["caption"])
            self.assertRegex(sent_messages[0]["caption"], r"#\d{6}")
            self.assertNotIn("bob_u", sent_messages[0]["caption"])
            self.assertEqual(sent_messages[1]["reply_to_message_id"], sent_messages[0]["message_id"])
            self.assertIn("@bob_u", sent_messages[1]["text"])

            sent_messages.clear()

            # Sticker (non-captionable) -> copied cleanly + anonymous metadata reply + sender info reply
            sticker_msg = MagicMock(
                text=None,
                caption=None,
                photo=None,
                video=None,
                animation=None,
                document=None,
                audio=None,
                voice=None,
                date=datetime(2026, 12, 16, 18, 5, 10, tzinfo=timezone.utc),
                chat_id=666,
                message_id=21,
                copy=AsyncMock(side_effect=fake_copy),
                reply_text=AsyncMock(),
            )
            await bot.handle_incoming_message(
                SimpleNamespace(effective_message=sticker_msg, effective_user=sender),
                context,
            )
            self.assertEqual(len(sent_messages), 3)
            self.assertEqual(sent_messages[0]["kind"], "copy")
            self.assertNotIn("caption", sent_messages[0])
            self.assertEqual(sent_messages[1]["reply_to_message_id"], sent_messages[0]["message_id"])
            self.assertNotIn("bob_u", sent_messages[1]["text"])
            self.assertRegex(sent_messages[1]["text"], r"#\d{6}")
            self.assertEqual(sent_messages[2]["reply_to_message_id"], sent_messages[0]["message_id"])
            self.assertIn("@bob_u", sent_messages[2]["text"])


if __name__ == "__main__":
    unittest.main()

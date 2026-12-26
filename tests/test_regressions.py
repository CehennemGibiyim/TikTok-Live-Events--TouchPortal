import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import http.client
import io
import json
import os
import queue
import sqlite3
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import urllib.request
import websockets
from unittest.mock import MagicMock, patch

_TEST_ROOT = tempfile.TemporaryDirectory(prefix="tiktok-plugin-tests-")
os.environ["TIKTOK_LIVE_DB_PATH"] = os.path.join(_TEST_ROOT.name, "global.db")

import main as plugin_main
import web_server


def make_client(test_case, db_path=None):
    if db_path is None:
        tmpdir = tempfile.TemporaryDirectory()
        test_case.addCleanup(tmpdir.cleanup)
        db_path = os.path.join(tmpdir.name, "stream.db")
    return plugin_main.TikTok_Client(db_path=db_path)


@contextmanager
def transaction_connection(connection):
    """Preserve sqlite transaction semantics and close deterministically."""
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def make_user(nickname="Viewer", user_id=1001):
    return types.SimpleNamespace(
        nickname=nickname,
        user_id=user_id,
        info=types.SimpleNamespace(followers=10, follow_role=0),
        avatar=types.SimpleNamespace(urls=[]),
    )


def connect_client(client):
    client.tiktok = MagicMock()
    client.tiktok.room_id = 12345
    client.tiktok.room_info = {"share_url": "https://www.tiktok.com/@viewer/live"}
    asyncio.run(client.on_connect(types.SimpleNamespace()))


def comment(client, text="hello", user=None):
    asyncio.run(client.on_comment(types.SimpleNamespace(user=user or make_user(), comment=text)))


def gift(client, diamonds=100):
    asyncio.run(
        client.on_gift(
            types.SimpleNamespace(
                user=make_user(),
                gift=types.SimpleNamespace(
                    id=1,
                    count=1,
                    repeat_end=1,
                    info=types.SimpleNamespace(type=1, name="Rose", diamond_count=diamonds),
                ),
            )
        )
    )


class RegressionTestCase(unittest.TestCase):
    def setUp(self):
        self.tp_patch = patch.object(plugin_main, "TPClient", MagicMock())
        self.tp_patch.start()
        self.addCleanup(self.tp_patch.stop)



class TestPersistenceAndSessions(RegressionTestCase):
    def test_settings_survive_restart_and_blank_webhook_is_not_a_clear(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "settings.db")
            client = make_client(self, db_path)
            client.set_goal("Diamonds", 7777)
            client.set_wheel_items(["A", "B"])
            client.set_moderation(["BadWord"], True)
            client.set_automation_config({
                "slowModeSec": 9,
                "welcomeEnabled": True,
                "discordWebhookUrl": "https://discord.com/api/webhooks/1/secret",
            })
            client.obs.update_rules({"bigGiftScene": "VIP"})

            restored = make_client(self, db_path)
            self.assertEqual(restored.goals["Diamonds"], 7777)
            self.assertEqual(restored.wheel_items, ["A", "B"])
            self.assertEqual(restored.blocked_words, ["badword"])
            self.assertTrue(restored.block_links)
            self.assertEqual(restored.slow_mode_sec, 9)
            self.assertTrue(restored.welcome_enabled)
            self.assertEqual(restored.obs.rules["bigGiftScene"], "VIP")
            self.assertTrue(restored.discord_webhook_url)

            restored.set_automation_config({"slowModeSec": 4, "discordWebhookUrl": ""})
            self.assertEqual(restored.slow_mode_sec, 4)
            self.assertTrue(restored.discord_webhook_url)
            restored.set_automation_config({"clearDiscordWebhook": True})
            self.assertEqual(restored.discord_webhook_url, "")

    def test_client_startup_does_not_rewrite_persistent_settings(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "settings.db")
            client = make_client(self, path)
            client.obs.update_rules({"bigGiftScene": "VIPScene"})
            with patch.object(plugin_main.StreamDatabase, "set_setting", autospec=True) as write:
                restored = make_client(self, path)
            write.assert_not_called()
            self.assertEqual(restored.obs.rules["bigGiftScene"], "VIPScene")

    def test_session_save_is_idempotent_and_username_change_saves_old_channel(self):
        client = make_client(self)
        client.Username = "old_channel"
        connect_client(client)
        comment(client)
        gift(client)
        asyncio.run(client.on_live_end(types.SimpleNamespace()))
        client.stop_TikTok_Thread()
        client.stop_TikTok_Thread()
        self.assertEqual(len(client.db.list_sessions()), 1)

        other = make_client(self)
        other.Username = "old_channel"
        connect_client(other)
        comment(other)
        other.isalive = True  # simulate the supervisor without starting a socket
        old_tk = plugin_main.tk
        plugin_main.tk = other
        try:
            plugin_main.handleSettings([{"TikTok Username": "new_channel"}])
        finally:
            plugin_main.tk = old_tk
        rows = other.db.list_sessions()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["channel"], "old_channel")
        self.assertEqual(other.Username, "new_channel")
        self.assertEqual(other.total_messages, 0)

    def test_partial_settings_do_not_clear_username_or_session(self):
        client = make_client(self)
        client.Username = "channel"
        client.isalive = True
        client._session_active = True
        client.session_started_at = time.time() - 60
        with patch.object(plugin_main, "tk", client):
            plugin_main.handleSettings([{"Big Gift Diamond Threshold": "250"}])
        self.assertEqual(client.Username, "channel")
        self.assertTrue(client._session_active)
        self.assertEqual(client.big_gift_threshold, 250)
        client.isalive = False
        client._session_active = False

    def test_reconnect_preserves_session_and_sends_live_webhook_once(self):
        client = make_client(self)
        client.Username = "channel"
        client.discord_webhook_url = "https://discord.com/api/webhooks/1/secret"
        with patch.object(client, "send_discord_webhook") as webhook:
            connect_client(client)
            started = client.session_started_at
            client.session_started_at -= 3600
            connect_client(client)
        self.assertEqual(webhook.call_count, 1)
        self.assertEqual(client.session_started_at, started - 3600)
        client.stop_timer_loop()

    def test_clear_resets_uptime_and_peak_viewers(self):
        client = make_client(self)
        emitted = {}
        observer = lambda key, value: emitted.__setitem__(key, value)
        plugin_main.STATE_OBSERVERS.append(observer)
        try:
            connect_client(client)
            client.session_started_at -= 100
            client.peak_viewers = 50
            client.clear_session_states()
            prefix = f"{plugin_main.PLUGIN_ID}.state."
            self.assertEqual(emitted[prefix + "streamUptime"], "0")
            self.assertEqual(emitted[prefix + "streamUptimeFormatted"], "00:00:00")
            self.assertEqual(emitted[prefix + "streamPeakViewers"], "0")
        finally:
            plugin_main.STATE_OBSERVERS.remove(observer)
            client.stop_timer_loop()

    def test_first_connect_starts_session_even_when_supervisor_is_alive(self):
        client = make_client(self)
        client.isalive = True  # retry supervisor exists, but TikTok is not connected
        client.session_started_at = None
        connect_client(client)
        self.assertTrue(client._session_active)
        self.assertIsNotNone(client.session_started_at)
        client.stop_timer_loop()
        client.isalive = False

    def test_clear_while_retrying_does_not_start_uptime(self):
        client = make_client(self)
        client.isalive = True
        client._session_active = False
        client.session_started_at = None
        client.clear_session_states()
        self.assertFalse(client._session_active)
        self.assertIsNone(client.session_started_at)
        self.assertIsNone(client.current_session_id)
        client.isalive = False

    def test_stop_and_live_end_retire_the_saved_session_id(self):
        for end_live in (False, True):
            with self.subTest(end_live=end_live):
                client = make_client(self)
                connect_client(client)
                comment(client)
                client.save_current_session()
                session_id = client.current_session_id
                self.assertIsNotNone(session_id)
                if end_live:
                    asyncio.run(client.on_live_end(types.SimpleNamespace()))
                    asyncio.run(client.on_live_end(types.SimpleNamespace()))
                client.stop_TikTok_Thread()
                client.stop_TikTok_Thread()
                self.assertIsNone(client.current_session_id)
                self.assertEqual(len(client.db.list_sessions()), 1)
                self.assertEqual(client.db.list_sessions()[0]["id"], session_id)


class TestDataSafety(RegressionTestCase):
    def test_demo_events_do_not_pollute_real_data(self):
        client = make_client(self)
        client.trigger_test_event("BigGift")
        web_server.run_demo_burst(client)
        self.assertEqual(client.total_diamonds, 0)
        self.assertEqual(client.total_messages, 0)
        self.assertEqual(client.get_loyalty_state()["totalUsers"], 0)
        self.assertEqual(client.db.list_sessions(), [])
        self.assertEqual(client.filtered_count, 0)
        self.assertEqual(client.peak_viewers, 0)

    def test_demo_connect_end_and_stop_do_not_create_history(self):
        client = make_client(self)
        client.tiktok = MagicMock()
        client.tiktok.room_id = 12345
        client.tiktok.room_info = {"share_url": "https://www.tiktok.com/@demo/live"}
        with client.demo_event_context():
            asyncio.run(client.on_connect(types.SimpleNamespace()))
            web_server.run_demo_burst(client)
            asyncio.run(client.on_live_end(types.SimpleNamespace()))
        client.stop_TikTok_Thread()
        self.assertEqual(client.db.list_sessions(), [])
        self.assertEqual(list(client.analytics_series), [])
        self.assertEqual(client.peak_viewers, 0)
        self.assertEqual(client.total_messages, 0)

    def test_demo_commands_do_not_read_real_data_or_change_cooldowns(self):
        client = make_client(self)
        client.add_loyalty_points("real", 500)
        client.save_custom_command("secret", "REAL RESPONSE", 0)
        with (
            patch.object(client.db, "get_user_points", wraps=client.db.get_user_points) as get_points,
            patch.object(client.db, "get_top_loyalty", wraps=client.db.get_top_loyalty) as get_top,
            patch.object(client.db, "list_custom_commands", wraps=client.db.list_custom_commands) as list_commands,
            patch.object(client.obs, "handle_tiktok_event") as obs_event,
            patch.object(client, "spin_wheel") as spin,
            patch.object(client, "redeem_reward") as redeem,
        ):
            with client.demo_event_context():
                for text in ("!puan", "!top", "!secret", "!cark", "!odul song"):
                    comment(client, text)
            get_points.assert_not_called()
            get_top.assert_not_called()
            list_commands.assert_not_called()
            obs_event.assert_not_called()
            spin.assert_not_called()
            redeem.assert_not_called()
        self.assertEqual(client._command_last_used, {})
        self.assertEqual(client._custom_cmd_cooldowns, {})

    def test_gift_rule_test_does_not_switch_live_obs(self):
        client = make_client(self)
        client.save_gift_rule({
            "id": "rule",
            "giftName": "Lion",
            "minDiamonds": 100,
            "obsScene": "VIP",
            "obsSourceScene": "Scene",
            "obsSourceName": "Source",
        })
        with (
            patch.object(client.obs, "switch_scene") as switch,
            patch.object(client.obs, "toggle_source") as toggle,
        ):
            self.assertIsNotNone(client.test_gift_rule("rule"))
            switch.assert_not_called()
            toggle.assert_not_called()
        self.assertEqual(client.last_gift_alert["seq"], 1)

    def test_nickname_points_use_existing_user_id_row(self):
        client = make_client(self)
        comment(client, user=make_user("Ayse", 1001))
        client.add_loyalty_points("Ayse", 500)
        self.assertEqual(client.db.get_user_points("1001")["points"], 502)
        self.assertEqual(client.get_loyalty_state()["totalUsers"], 1)

    def test_restore_is_absolute_and_includes_sessions(self):
        client = make_client(self)
        client.add_loyalty_points("viewer", 100)
        client.save_current_session()
        backup = client.export_config_backup()
        client.import_config_backup(backup)
        client.import_config_backup(backup)
        self.assertEqual(client.db.get_user_points("viewer")["points"], 100)

        restored = make_client(self)
        restored.import_config_backup(backup)
        self.assertEqual(restored.db.get_user_points("viewer")["points"], 100)
        self.assertEqual(len(restored.db.list_sessions()), 1)

    def test_partial_legacy_restore_preserves_existing_loyalty_rows(self):
        client = make_client(self)
        client.add_loyalty_points("keep", 50)
        client.add_loyalty_points("replace", 10)
        counts = client.import_config_backup({
            "loyaltyPoints": [
                {"user_key": "replace", "nickname": "Renamed", "points": 75},
                {"user_key": "new", "nickname": "New", "points": "25"},
            ],
        })
        self.assertEqual(counts["loyaltyPoints"], 2)
        self.assertEqual(client.db.get_user_points("keep")["points"], 50)
        self.assertEqual(client.db.get_user_points("replace")["points"], 75)
        self.assertEqual(client.db.get_user_points("replace")["nickname"], "Renamed")
        self.assertEqual(client.db.get_user_points("new")["points"], 25)

    def test_malformed_restore_rolls_back_every_database_section(self):
        client = make_client(self)
        client.add_loyalty_points("keep", 50)
        client.save_gift_rule({"id": "existing", "giftName": "Rose", "minDiamonds": 1})
        before = {k: v for k, v in client.export_config_backup().items() if k != "exportedAt"}
        malformed = {
            "schemaVersion": 140,
            "giftRules": [{"id": "new-rule", "giftName": "Lion", "minDiamonds": 100}],
            "customCommands": [{"command": "bad", "response": "Bad", "cooldown": "not-a-number"}],
            "timers": [],
            "rewards": [],
            "loyaltyPoints": [{"user_key": "keep", "points": 999}],
            "sessions": [],
            "settings": {"goals": {"Diamonds": 500}},
        }
        with self.assertRaises(ValueError):
            client.import_config_backup(malformed)
        after = {k: v for k, v in client.export_config_backup().items() if k != "exportedAt"}
        self.assertEqual(after, before)
        self.assertEqual(client.db.list_gift_rules(), before["giftRules"])

    def test_invalid_settings_also_roll_back_database_restore(self):
        client = make_client(self)
        client.add_loyalty_points("keep", 50)
        before = {k: v for k, v in client.export_config_backup().items() if k != "exportedAt"}
        with self.assertRaises(ValueError):
            client.import_config_backup({
                "loyaltyPoints": [{"user_key": "keep", "points": 999}],
                "settings": {"goals": {"Diamonds": "not-a-number"}},
            })
        after = {k: v for k, v in client.export_config_backup().items() if k != "exportedAt"}
        self.assertEqual(after, before)
        self.assertEqual(client.db.get_user_points("keep")["points"], 50)

    def test_invalid_webhook_url_also_rolls_back_restore(self):
        client = make_client(self)
        client.add_loyalty_points("keep", 50)
        before = {k: v for k, v in client.export_config_backup().items() if k != "exportedAt"}
        with self.assertRaises(ValueError):
            client.import_config_backup({
                "loyaltyPoints": [{"user_key": "keep", "points": 999}],
                "settings": {
                    "automation": {"discordWebhookUrl": "http://127.0.0.1:8080/api/webhooks/1/token"},
                },
            })
        after = {k: v for k, v in client.export_config_backup().items() if k != "exportedAt"}
        self.assertEqual(after, before)

    def test_full_restore_preserves_loyalty_row_needed_by_pending_refund(self):
        client = make_client(self)
        client.save_reward({"id": "song", "title": "Song", "cost": 100})
        client.add_loyalty_points("viewer", 100)
        redemption = client.redeem_reward("viewer", "viewer", "Song")
        empty_full_backup = {
            "schemaVersion": 140,
            "giftRules": [],
            "customCommands": [],
            "timers": [],
            "rewards": [],
            "loyaltyPoints": [],
            "sessions": [],
        }
        client.import_config_backup(empty_full_backup)
        self.assertIsNotNone(client.db.get_user_points("viewer"))
        self.assertTrue(client.resolve_redemption(redemption["id"], "cancelled"))
        self.assertEqual(client.db.get_user_points("viewer")["points"], 100)

    def test_cancel_refund_refreshes_touchportal_loyalty_state(self):
        client = make_client(self)
        client.save_reward({"id": "song", "title": "Song", "cost": 100})
        client.add_loyalty_points("viewer", 100)
        redemption = client.redeem_reward("viewer", "viewer", "Song")
        plugin_main.TPClient.reset_mock()

        self.assertTrue(client.resolve_redemption(redemption["id"], "cancelled"))

        calls = {c.args[0]: c.args[1] for c in plugin_main.TPClient.stateUpdate.call_args_list}
        prefix = f"{plugin_main.PLUGIN_ID}.state.loyalty"
        self.assertEqual(calls.get(f"{prefix}.Top1User"), "viewer")
        self.assertEqual(calls.get(f"{prefix}.Top1Points"), "100")

    def test_clear_and_restore_refresh_touchportal_loyalty_state(self):
        client = make_client(self)
        client.save_reward({"id": "song", "title": "Song", "cost": 100})
        client.add_loyalty_points("viewer", 100)
        client.redeem_reward("viewer", "viewer", "Song")
        plugin_main.TPClient.reset_mock()

        client.clear_redemptions()
        calls = {c.args[0]: c.args[1] for c in plugin_main.TPClient.stateUpdate.call_args_list}
        prefix = f"{plugin_main.PLUGIN_ID}.state.loyalty"
        self.assertEqual(calls.get(f"{prefix}.Top1Points"), "100")

        backup = client.export_config_backup()
        backup["loyaltyPoints"] = []
        plugin_main.TPClient.reset_mock()
        client.import_config_backup(backup)
        calls = {c.args[0]: c.args[1] for c in plugin_main.TPClient.stateUpdate.call_args_list}
        self.assertEqual(calls.get(f"{prefix}.Top1User"), "")
        self.assertEqual(calls.get(f"{prefix}.Top1Points"), "0")

    def test_touchportal_connect_restores_persisted_loyalty_state(self):
        client = make_client(self)
        client.add_loyalty_points("persisted", 75)
        plugin_main.TPClient.reset_mock()
        with patch.object(plugin_main, "tk", client), patch.object(
            plugin_main, "plugin_update_check", return_value=(False, None)
        ):
            plugin_main.onConnect({})

        calls = {c.args[0]: c.args[1] for c in plugin_main.TPClient.stateUpdate.call_args_list}
        prefix = f"{plugin_main.PLUGIN_ID}.state.loyalty"
        self.assertEqual(calls.get(f"{prefix}.Top1User"), "persisted")
        self.assertEqual(calls.get(f"{prefix}.Top1Points"), "75")

    def test_touchportal_connect_restores_goal_and_automation_states(self):
        client = make_client(self)
        client.set_goal("Diamonds", 250)
        client.set_goal("Followers", 500)
        client.set_goal("Likes", 750)
        client.set_automation_config({
            "slowModeSec": 9,
            "discordWebhookUrl": "https://discord.com/api/webhooks/123/token",
        })
        plugin_main.TPClient.reset_mock()

        with patch.object(plugin_main, "tk", client), patch.object(
            plugin_main, "plugin_update_check", return_value=(False, None)
        ):
            plugin_main.onConnect({})

        calls = {c.args[0]: c.args[1] for c in plugin_main.TPClient.stateUpdate.call_args_list}
        prefix = f"{plugin_main.PLUGIN_ID}.state"
        self.assertEqual(calls.get(f"{prefix}.goal.DiamondsTarget"), "250")
        self.assertEqual(calls.get(f"{prefix}.goal.FollowersTarget"), "500")
        self.assertEqual(calls.get(f"{prefix}.goal.LikesTarget"), "750")
        self.assertEqual(calls.get(f"{prefix}.goal.DiamondsProgress"), "0")
        self.assertEqual(calls.get(f"{prefix}.chat.SlowModeSec"), "9")
        self.assertEqual(calls.get(f"{prefix}.automation.WebhookStatus"), "Ready")

    def test_settings_preserve_zero_cooldown_and_clamp_gift_threshold(self):
        client = make_client(self)
        with patch.object(plugin_main, "tk", client):
            plugin_main.handleSettings([{
                "Chat Command Cooldown (sec)": 0,
                "Big Gift Diamond Threshold": 0,
            }])
            self.assertEqual(client.command_cooldown, 0.0)
            self.assertEqual(client.big_gift_threshold, 1)

            # TouchPortal normally supplies strings; both representations must
            # preserve an explicit zero rather than treating it as missing.
            plugin_main.handleSettings([{
                "Chat Command Cooldown (sec)": "0",
                "Big Gift Diamond Threshold": "0",
            }])
            self.assertEqual(client.command_cooldown, 0.0)
            self.assertEqual(client.big_gift_threshold, 1)

            plugin_main.handleSettings([{
                "Chat Command Cooldown (sec)": "not-a-number",
                "Big Gift Diamond Threshold": "not-a-number",
            }])
            self.assertEqual(client.command_cooldown, 0.0)
            self.assertEqual(client.big_gift_threshold, 1)

            plugin_main.handleSettings([{
                "Chat Command Cooldown (sec)": "",
                "Big Gift Diamond Threshold": "",
            }])
            self.assertEqual(client.command_cooldown, 3.0)
            self.assertEqual(client.big_gift_threshold, 100)

    def test_free_redemption_can_cancel_without_loyalty_row(self):
        client = make_client(self)
        # Legacy databases could contain zero-cost rewards even though the
        # current dashboard clamps new rewards to a minimum cost of one.
        with client.db._transaction(immediate=True) as conn:
            conn.execute(
                "INSERT INTO loyalty_rewards (reward_id, title, cost) VALUES ('free', 'Free', 0)"
            )
        client.add_loyalty_points("viewer", 0)
        redemption = client.redeem_reward("viewer", "viewer", "Free")
        with client.db._transaction(immediate=True) as conn:
            conn.execute("DELETE FROM loyalty_points WHERE user_key = 'viewer'")

        self.assertTrue(client.resolve_redemption(redemption["id"], "cancelled"))
        self.assertEqual(client.db.list_redemptions()[0]["status"], "cancelled")

    def test_clear_redemptions_refunds_pending_but_not_completed(self):
        client = make_client(self)
        client.save_reward({"id": "song", "title": "Song", "cost": 100})
        client.add_loyalty_points("pending", 100)
        client.add_loyalty_points("completed", 100)
        pending = client.redeem_reward("pending", "pending", "Song")
        completed = client.redeem_reward("completed", "completed", "Song")
        self.assertTrue(client.resolve_redemption(completed["id"], "done"))
        client.db.clear_redemptions()
        self.assertEqual(client.db.list_redemptions(), [])
        self.assertEqual(client.db.get_user_points("pending")["points"], 100)
        self.assertEqual(client.db.get_user_points("completed")["points"], 0)
        self.assertFalse(client.resolve_redemption(pending["id"], "cancelled"))

    def test_webhook_url_validation_and_redirects_are_blocked(self):
        client = make_client(self)
        valid = "https://discord.com/api/webhooks/123/token"
        client.set_automation_config({"discordWebhookUrl": valid})
        for invalid in (
            "http://discord.com/api/webhooks/123/token",
            "https://example.com/api/webhooks/123/token",
            "https://discord.com.example.com/api/webhooks/123/token",
            "https://user@discord.com/api/webhooks/123/token",
            "https://discord.com:444/api/webhooks/123/token",
            "https://discord.com/not-webhooks/123/token",
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                client.set_automation_config({"discordWebhookUrl": invalid})
            self.assertEqual(client.discord_webhook_url, valid)

        response = types.SimpleNamespace(status_code=302)
        with patch("main.requests.post", return_value=response) as post:
            self.assertFalse(client.send_discord_webhook("test", blocking=True))
        self.assertFalse(post.call_args.kwargs.get("allow_redirects", True))

        client.discord_webhook_url = "http://127.0.0.1:8080/api/webhooks/1/token"
        with patch("main.requests.post") as post:
            self.assertFalse(client.send_discord_webhook("test", blocking=True))
        post.assert_not_called()

    def test_redemptions_are_fifo_and_cancel_refunds_once(self):
        client = make_client(self)
        client.save_reward({"id": "song", "title": "Song", "cost": 100})
        client.add_loyalty_points("first", 100)
        client.add_loyalty_points("second", 100)
        first = client.redeem_reward("first", "first", "Song")
        time.sleep(0.01)
        second = client.redeem_reward("second", "second", "Song")
        self.assertEqual(client.process_next_redemption()["id"], first["id"])
        client.resolve_redemption(second["id"], "cancelled")
        client.resolve_redemption(second["id"], "cancelled")
        self.assertFalse(client.resolve_redemption(second["id"], "pending"))
        # Repeating the same terminal request is idempotent, but cannot refund
        # a second time or reopen the redemption.
        self.assertTrue(client.resolve_redemption(second["id"], "cancelled"))
        self.assertEqual(client.db.get_user_points("second")["points"], 100)

    def test_redemption_insert_failure_rolls_back_point_deduction(self):
        client = make_client(self)
        client.save_reward({"id": "song", "title": "Song", "cost": 100})
        client.add_loyalty_points("viewer", 100)
        with client.db._lock, transaction_connection(client.db._connect()) as conn:
            conn.execute(
                """
                CREATE TRIGGER reject_redemption BEFORE INSERT ON reward_redemptions
                BEGIN SELECT RAISE(ABORT, 'simulated insert failure'); END
                """
            )
            conn.commit()
        with self.assertRaises(sqlite3.IntegrityError):
            client.redeem_reward("viewer", "viewer", "Song")
        self.assertEqual(client.db.get_user_points("viewer")["points"], 100)
        self.assertEqual(client.db.list_redemptions(), [])

    def test_concurrent_cancel_refunds_only_once_across_db_instances(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "shared.db")
            first = make_client(self, path)
            second = make_client(self, path)
            first.save_reward({"id": "song", "title": "Song", "cost": 100})
            first.add_loyalty_points("viewer", 100)
            redemption = first.redeem_reward("viewer", "viewer", "Song")
            barrier = threading.Barrier(2)

            def cancel(client):
                barrier.wait()
                return client.resolve_redemption(redemption["id"], "cancelled")

            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(cancel, (first, second)))
            self.assertEqual(results, [True, True])
            self.assertEqual(first.db.get_user_points("viewer")["points"], 100)
            self.assertEqual(first.db.list_redemptions()[0]["status"], "cancelled")

    def test_concurrent_redemptions_cannot_spend_the_same_balance_twice(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "shared.db")
            first = make_client(self, path)
            second = make_client(self, path)
            first.save_reward({"id": "song", "title": "Song", "cost": 100})
            first.add_loyalty_points("viewer", 100)
            barrier = threading.Barrier(2)

            def redeem(client):
                barrier.wait()
                return client.redeem_reward("viewer", "viewer", "Song")

            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(redeem, (first, second)))
            self.assertEqual(sum(result is not None for result in results), 1)
            self.assertEqual(first.db.get_user_points("viewer")["points"], 0)
            self.assertEqual(len(first.db.list_redemptions()), 1)

    def test_fifo_is_not_limited_by_dashboard_page_size(self):
        client = make_client(self)
        reward = {"id": "free", "title": "Free", "cost": 1}
        client.db.save_reward(reward)
        # Insert directly to isolate queue ordering from loyalty balance setup.
        with client.db._lock, transaction_connection(client.db._connect()) as conn:
            for index in range(105):
                conn.execute(
                    """
                    INSERT INTO reward_redemptions (
                        redemption_id, user_key, nickname, reward_id, reward_title,
                        cost, status, created_at
                    ) VALUES (?, ?, ?, 'free', 'Free', 1, 'done', ?)
                    """,
                    (f"done-{index}", str(index), str(index), float(2000 + index)),
                )
            conn.execute(
                """
                INSERT INTO reward_redemptions (
                    redemption_id, user_key, nickname, reward_id, reward_title,
                    cost, status, created_at
                ) VALUES ('oldest-pending', 'oldest', 'Oldest', 'free', 'Free', 1, 'pending', 1000)
                """
            )
            conn.commit()
        self.assertEqual(client.process_next_redemption()["id"], "oldest-pending")

    def test_more_than_100_pending_redemptions_are_claimed_exactly_once(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "queue.db")
            clients = [make_client(self, path), make_client(self, path)]
            with clients[0].db._lock, transaction_connection(
                clients[0].db._connect()
            ) as conn:
                conn.execute(
                    "INSERT INTO loyalty_rewards (reward_id, title, cost) VALUES ('free', 'Free', 1)"
                )
                for index in range(105):
                    conn.execute(
                        """
                        INSERT INTO reward_redemptions (
                            redemption_id, user_key, nickname, reward_id, reward_title,
                            cost, status, created_at
                        ) VALUES (?, ?, ?, 'free', 'Free', 1, 'pending', ?)
                        """,
                        (f"pending-{index}", str(index), str(index), float(index)),
                    )
                conn.commit()
            barrier = threading.Barrier(8)

            def drain(index):
                client = clients[index % 2]
                barrier.wait()
                claimed = []
                while True:
                    row = client.process_next_redemption()
                    if row is None:
                        return claimed
                    claimed.append(row["id"])

            with ThreadPoolExecutor(max_workers=8) as pool:
                batches = list(pool.map(drain, range(8)))
            claimed = [red_id for batch in batches for red_id in batch]
            self.assertEqual(len(claimed), 105)
            self.assertEqual(len(set(claimed)), 105)
            self.assertTrue(all(row["status"] == "done" for row in clients[0].db.list_redemptions(200)))

    def test_point_deduction_is_atomic_and_insufficient_balance_is_unchanged(self):
        client = make_client(self)
        client.add_loyalty_points("viewer", 100)
        spent = client.db.spend_points("viewer", 30)
        self.assertEqual(spent["points"], 70)
        self.assertIsNone(client.db.spend_points("viewer", 100))
        self.assertEqual(client.db.get_user_points("viewer")["points"], 70)

    def test_backup_export_has_no_500_user_or_100_session_cap(self):
        client = make_client(self)
        with client.db._lock, transaction_connection(client.db._connect()) as conn:
            for index in range(505):
                conn.execute(
                    "INSERT INTO loyalty_points (user_key, nickname, points) VALUES (?, ?, 1)",
                    (f"user-{index}", f"User {index}"),
                )
                conn.execute(
                    """
                    INSERT INTO session_history (
                        session_id, channel, started_at, ended_at
                    ) VALUES (?, 'channel', ?, ?)
                    """,
                    (f"session-{index}", float(index), float(index + 1)),
                )
            conn.commit()
        backup = client.export_config_backup()
        self.assertEqual(len(backup["loyaltyPoints"]), 505)
        self.assertEqual(len(backup["sessions"]), 505)

    def test_backup_export_uses_one_shared_read_snapshot(self):
        client = make_client(self)
        client.add_loyalty_points("viewer", 10)
        with transaction_connection(sqlite3.connect(client.db.db_path)) as conn:
            conn.execute("PRAGMA journal_mode=WAL")

        first_read = threading.Event()
        writer_done = threading.Event()
        self.addCleanup(writer_done.set)
        original_list = client.db.list_custom_commands

        def pause_after_first_read():
            first_read.set()
            if not writer_done.wait(3):
                raise RuntimeError("timed out waiting for concurrent writer")
            return original_list()

        client.db.list_custom_commands = pause_after_first_read
        with ThreadPoolExecutor(max_workers=1) as pool:
            export = pool.submit(client.db.export_backup)
            self.assertTrue(first_read.wait(2), "export did not start")
            writer = plugin_main.StreamDatabase(client.db.db_path)
            writer.add_points("viewer", "viewer", 5)
            writer_done.set()
            backup = export.result(timeout=3)

        self.assertEqual(backup["loyaltyPoints"][0]["points"], 10)
        self.assertEqual(client.db.get_user_points("viewer")["points"], 15)


class TestWebRegressions(RegressionTestCase):
    def setUp(self):
        super().setUp()
        self.client = make_client(self)
        self.server, self.store = web_server.start_web_server("127.0.0.1", 0, self.client)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self._remove_observer)

    def _remove_observer(self):
        if self.store.on_state_update in plugin_main.STATE_OBSERVERS:
            plugin_main.STATE_OBSERVERS.remove(self.store.on_state_update)

    def post(self, path, payload=None, raw=None):
        data = raw if raw is not None else json.dumps(payload or {}).encode("utf-8")
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read() or b"{}")

    def test_invalid_numbers_are_400_and_zero_cooldown_is_preserved(self):
        status, response = self.post("/api/gift-rules", {
            "action": "save", "rule": {"giftName": "Rose", "minDiamonds": "not-a-number"},
        })
        self.assertEqual(status, 400)
        self.assertFalse(response["ok"])

        status, response = self.post("/api/commands", {
            "action": "save", "command": "hello", "response": "Hi", "cooldown": 0,
        })
        self.assertEqual(status, 200)
        self.assertEqual(response["snapshot"]["commands"][0]["cooldown"], 0)

    def test_oversized_body_returns_413_instead_of_silent_success(self):
        with patch.object(web_server, "MAX_JSON_BODY_BYTES", 1024):
            status, response = self.post("/api/restore", raw=b"x" * 1025)
        self.assertEqual(status, 413)
        self.assertFalse(response["ok"])

    def test_inactive_or_empty_manual_session_save_is_conflict(self):
        status, response = self.post("/api/sessions", {"action": "save"})
        self.assertEqual(status, 409)
        self.assertFalse(response["ok"])
        self.assertEqual(self.client.db.list_sessions(), [])

        connect_client(self.client)
        status, response = self.post("/api/sessions", {"action": "save"})
        self.assertEqual(status, 409)
        self.assertEqual(self.client.db.list_sessions(), [])

        comment(self.client)
        status, response = self.post("/api/sessions", {"action": "save"})
        self.assertEqual(status, 200)
        self.assertEqual(len(self.client.db.list_sessions()), 1)
        self.client.stop_TikTok_Thread()
        status, response = self.post("/api/sessions", {"action": "save"})
        self.assertEqual(status, 409)
        self.assertEqual(len(self.client.db.list_sessions()), 1)

    def test_invalid_redemption_status_is_a_client_error(self):
        self.client.save_reward({"id": "song", "title": "Song", "cost": 100})
        self.client.add_loyalty_points("viewer", 100)
        redemption = self.client.redeem_reward("viewer", "viewer", "Song")
        status, response = self.post("/api/rewards", {
            "action": "resolve", "id": redemption["id"], "status": "not-a-status",
        })
        self.assertEqual(status, 400)
        self.assertFalse(response["ok"])
        self.assertEqual(self.client.db.list_redemptions()[0]["status"], "pending")
        self.assertEqual(self.client.db.get_user_points("viewer")["points"], 0)

    def test_resolve_refund_conflict_is_409_and_rolls_back(self):
        self.client.save_reward({"id": "song", "title": "Song", "cost": 100})
        self.client.add_loyalty_points("viewer", 100)
        redemption = self.client.redeem_reward("viewer", "viewer", "Song")
        with self.client.db._transaction(immediate=True) as conn:
            conn.execute("DELETE FROM loyalty_points WHERE user_key = 'viewer'")

        status, response = self.post("/api/rewards", {
            "action": "resolve", "id": redemption["id"], "status": "cancelled",
        })

        self.assertEqual(status, 409)
        self.assertFalse(response["ok"])
        self.assertIn("loyalty", response["error"].lower())
        self.assertEqual(self.client.db.list_redemptions()[0]["status"], "pending")

    def test_clear_redemptions_refund_conflict_is_409_and_rolls_back(self):
        self.client.save_reward({"id": "song", "title": "Song", "cost": 100})
        self.client.add_loyalty_points("viewer", 100)
        redemption = self.client.redeem_reward("viewer", "viewer", "Song")
        status, response = self.post("/api/rewards", {"action": "clear_redemptions"})
        self.assertEqual(status, 200)
        self.assertEqual(self.client.db.get_user_points("viewer")["points"], 100)

        redemption = self.client.redeem_reward("viewer", "viewer", "Song")
        with self.client.db._transaction(immediate=True) as conn:
            conn.execute("DELETE FROM loyalty_points WHERE user_key = 'viewer'")
        status, response = self.post("/api/rewards", {"action": "clear_redemptions"})
        self.assertEqual(status, 409)
        self.assertFalse(response["ok"])
        self.assertIn("loyalty", response["error"].lower())
        self.assertEqual(self.client.db.list_redemptions()[0]["id"], redemption["id"])
        self.assertEqual(self.client.db.list_redemptions()[0]["status"], "pending")

    def test_auth_token_protects_live_get_exports_and_sse(self):
        server, store = web_server.start_web_server(
            "127.0.0.1", 0, self.client, auth_token="secret"
        )
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            for path in ("/api/status", "/api/export.json", "/api/export.csv", "/api/sessions.csv", "/api/backup.json", "/api/events"):
                with self.subTest(path=path):
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5)
                    self.assertEqual(ctx.exception.code, 401)
            for path in ("/api/health", "/api/catalog"):
                with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as response:
                    self.assertEqual(response.status, 200)
            request = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/status",
                headers={"X-API-Token": "secret"},
            )
            with urllib.request.urlopen(request, timeout=5) as response:
                self.assertEqual(response.status, 200)
        finally:
            if store.on_state_update in plugin_main.STATE_OBSERVERS:
                plugin_main.STATE_OBSERVERS.remove(store.on_state_update)
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_static_files_cannot_escape_through_prefix_or_symlink(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            docs = os.path.join(tmpdir, "docs")
            sibling = os.path.join(tmpdir, "docs-secret")
            os.makedirs(docs)
            os.makedirs(sibling)
            with open(os.path.join(docs, "index.html"), "w", encoding="utf-8") as handle:
                handle.write("public")
            with open(os.path.join(sibling, "secret.txt"), "w", encoding="utf-8") as handle:
                handle.write("secret")
            os.symlink(os.path.join(sibling, "secret.txt"), os.path.join(docs, "leak.txt"))

            store = web_server.DashboardStore(self.client)
            handler = web_server.create_handler(store, docs_dir=docs)
            server = web_server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                for path in ("/../docs-secret/secret.txt", "/leak.txt"):
                    with self.subTest(path=path):
                        conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
                        conn.request("GET", path)
                        response = conn.getresponse()
                        body = response.read()
                        conn.close()
                        self.assertEqual(response.status, 403)
                        self.assertNotIn(b"secret", body)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

    def test_store_close_retires_sse_and_persistent_connections(self):
        store = web_server.DashboardStore(self.client)
        subscriber = store.subscribe()
        connection = MagicMock()
        store.register_connection(connection)
        store.close()
        store.close()
        self.assertIsNone(subscriber.get_nowait())
        connection.shutdown.assert_called_once()
        late_connection = MagicMock()
        store.register_connection(late_connection)
        late_connection.shutdown.assert_called_once()

    def test_sse_keepalive_wakes_and_unsubscribes(self):
        class FakeQueue:
            def __init__(self):
                self.calls = 0

            def get(self, timeout):
                self.calls += 1
                if self.calls == 1:
                    raise queue.Empty
                return None

        class FakeStore:
            def __init__(self):
                self.queue = FakeQueue()
                self.unsubscribed = []

            def subscribe(self):
                return self.queue

            def snapshot(self):
                return {"metrics": {}}

            def unsubscribe(self, subscriber):
                self.unsubscribed.append(subscriber)

        fake_store = FakeStore()
        with patch.dict(os.environ, {
            "TIKTOK_DASHBOARD_TOKEN": "",
            "TIKTOK_DASHBOARD_TRUSTED_PROXIES": "",
        }):
            handler_cls = web_server.create_handler(fake_store)
        handler = object.__new__(handler_cls)
        handler.wfile = io.BytesIO()
        handler.send_response = MagicMock()
        handler.send_header = MagicMock()
        handler.end_headers = MagicMock()
        handler._send_cors_headers = MagicMock()

        handler._handle_sse()

        self.assertIn(b": keepalive\n\n", handler.wfile.getvalue())
        self.assertEqual(fake_store.queue.calls, 2)
        self.assertEqual(fake_store.unsubscribed, [fake_store.queue])

    def test_sse_subscriber_queue_is_bounded_and_drops_oldest(self):
        store = web_server.DashboardStore(self.client)
        self.addCleanup(store.close)
        subscriber = store.subscribe()
        for sequence in range(205):
            store._push_queue(subscriber, {"sequence": sequence})

        self.assertEqual(subscriber.qsize(), 200)
        self.assertEqual(subscriber.get_nowait(), {"sequence": 5})

    def test_backend_instance_id_distinguishes_restarted_event_sequences(self):
        restarted = web_server.DashboardStore(self.client)
        state_id = f"{plugin_main.PLUGIN_ID}.state.newFollower"
        self.store.on_state_update(state_id, "True")
        restarted.on_state_update(state_id, "True")
        first = self.store.snapshot()
        second = restarted.snapshot()
        self.assertNotEqual(first["instanceId"], second["instanceId"])
        self.assertEqual(first["events"][0]["id"], 1)
        self.assertEqual(second["events"][0]["id"], 1)

    def test_custom_events_reach_feed_and_analytics_is_sampled(self):
        self.client.send_announcement("Title", "Message")
        self.client.spin_wheel("Tester")
        kinds = [event["kind"] for event in self.store.snapshot()["events"]]
        self.assertIn("timerAnnouncement", kinds)
        self.assertIn("wheelSpun", kinds)

        client = make_client(self)
        with patch("main.time.monotonic", return_value=100.0):
            for _ in range(40):
                client._record_analytics_point()
        self.assertEqual(len(client.analytics_series), 1)
        with patch("main.time.monotonic", return_value=106.0):
            client._record_analytics_point()
        self.assertEqual(len(client.analytics_series), 2)


class TestOBSReconnect(unittest.TestCase):
    def test_obs_socket_reconnects_after_server_restart(self):
        async def scenario():
            from obs_client import OBSWebSocketClient

            connections = []

            async def handler(ws):
                connections.append(ws)
                try:
                    await ws.send(json.dumps({"op": 0, "d": {"rpcVersion": 1}}))
                    identify = json.loads(await ws.recv())
                    self.assertEqual(identify.get("op"), 1)
                    await ws.send(json.dumps({"op": 2, "d": {"negotiatedRpcVersion": 1}}))
                    while True:
                        message = json.loads(await ws.recv())
                        if message.get("op") == 6:
                            await ws.send(json.dumps({
                                "op": 7,
                                "d": {
                                    "requestId": message["d"]["requestId"],
                                    "requestType": message["d"]["requestType"],
                                    "requestStatus": {"result": True, "code": 0},
                                    "responseData": {"scenes": [], "currentProgramSceneName": ""},
                                },
                            }))
                except websockets.ConnectionClosed:
                    pass

            server = await websockets.serve(handler, "127.0.0.1", 0)
            port = server.sockets[0].getsockname()[1]
            client = OBSWebSocketClient()
            client.reconnect_delay = 0.05

            async def wait_until(predicate, timeout=3):
                async def poll():
                    while not predicate():
                        await asyncio.sleep(0.02)
                await asyncio.wait_for(poll(), timeout)

            try:
                client.connect(f"ws://127.0.0.1:{port}")
                await wait_until(lambda: client.connected and len(connections) == 1)
                await connections[0].close()
                server.close()
                await server.wait_closed()
                await asyncio.sleep(0.15)

                server = await websockets.serve(handler, "127.0.0.1", port)
                await wait_until(lambda: client.connected and len(connections) >= 2)
                self.assertGreaterEqual(len(connections), 2)
            finally:
                await asyncio.to_thread(client.disconnect)
                server.close()
                await server.wait_closed()

        asyncio.run(asyncio.wait_for(scenario(), timeout=10))


if __name__ == "__main__":
    unittest.main()

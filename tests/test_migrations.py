import os
import sqlite3
import tempfile
import unittest

from storage import StreamDatabase


# Exact table definitions shipped in v1.1.0. Later releases added tables, but
# did not alter these columns, so upgrades must preserve their existing rows.
V110_TABLES = (
    """
    CREATE TABLE loyalty_points (
        user_key TEXT PRIMARY KEY,
        nickname TEXT NOT NULL,
        points INTEGER NOT NULL DEFAULT 0,
        messages_count INTEGER NOT NULL DEFAULT 0,
        likes_count INTEGER NOT NULL DEFAULT 0,
        diamonds_count INTEGER NOT NULL DEFAULT 0,
        updated_at REAL NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE gift_rules (
        rule_id TEXT PRIMARY KEY,
        gift_name TEXT NOT NULL DEFAULT '',
        min_diamonds INTEGER NOT NULL DEFAULT 1,
        tts_template TEXT NOT NULL DEFAULT '',
        sound_preset TEXT NOT NULL DEFAULT 'chime',
        custom_audio TEXT NOT NULL DEFAULT '',
        obs_scene TEXT NOT NULL DEFAULT '',
        obs_source_scene TEXT NOT NULL DEFAULT '',
        obs_source_name TEXT NOT NULL DEFAULT '',
        obs_source_duration INTEGER NOT NULL DEFAULT 5
    )
    """,
)

# Tables added by v1.2.0 and v1.3.0, with their original released definitions.
V130_ADDITIONAL_TABLES = (
    """
    CREATE TABLE custom_commands (
        cmd_name TEXT PRIMARY KEY,
        response_text TEXT NOT NULL,
        cooldown_sec INTEGER NOT NULL DEFAULT 5,
        show_overlay INTEGER NOT NULL DEFAULT 1
    )
    """,
    """
    CREATE TABLE scheduled_timers (
        timer_id TEXT PRIMARY KEY,
        title TEXT NOT NULL,
        message_text TEXT NOT NULL,
        interval_sec INTEGER NOT NULL DEFAULT 180,
        enabled INTEGER NOT NULL DEFAULT 1
    )
    """,
    """
    CREATE TABLE session_history (
        session_id TEXT PRIMARY KEY,
        channel TEXT NOT NULL,
        started_at REAL NOT NULL,
        ended_at REAL NOT NULL,
        peak_viewers INTEGER NOT NULL DEFAULT 0,
        total_likes INTEGER NOT NULL DEFAULT 0,
        total_followers INTEGER NOT NULL DEFAULT 0,
        total_diamonds INTEGER NOT NULL DEFAULT 0,
        total_messages INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE loyalty_rewards (
        reward_id TEXT PRIMARY KEY,
        title TEXT NOT NULL,
        cost INTEGER NOT NULL DEFAULT 100,
        cmd_alias TEXT NOT NULL DEFAULT '',
        tts_text TEXT NOT NULL DEFAULT '',
        obs_scene TEXT NOT NULL DEFAULT '',
        enabled INTEGER NOT NULL DEFAULT 1
    )
    """,
    """
    CREATE TABLE reward_redemptions (
        redemption_id TEXT PRIMARY KEY,
        user_key TEXT NOT NULL,
        nickname TEXT NOT NULL,
        reward_id TEXT NOT NULL,
        reward_title TEXT NOT NULL,
        cost INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL DEFAULT 'pending',
        created_at REAL NOT NULL
    )
    """,
)


class TestReleasedDatabaseUpgrades(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory(prefix="tiktok-db-upgrade-")
        self.addCleanup(self.tmpdir.cleanup)
        self.db_path = os.path.join(self.tmpdir.name, "legacy.db")

    def create_legacy_db(self, tables):
        conn = sqlite3.connect(self.db_path)
        try:
            for statement in tables:
                conn.execute(statement)
            conn.commit()
            return conn
        except Exception:
            conn.close()
            raise

    def test_v110_upgrade_preserves_rows_and_adds_new_features(self):
        conn = self.create_legacy_db(V110_TABLES)
        conn.execute(
            """
            INSERT INTO loyalty_points (
                user_key, nickname, points, messages_count, likes_count,
                diamonds_count, updated_at
            ) VALUES ('viewer', 'Viewer', 50, 4, 3, 2, 10)
            """
        )
        conn.execute(
            """
            INSERT INTO gift_rules (
                rule_id, gift_name, min_diamonds, tts_template, sound_preset,
                custom_audio, obs_scene, obs_source_scene, obs_source_name,
                obs_source_duration
            ) VALUES ('rose', 'Rose', 5, '{user} sent {gift}', 'chime',
                      'legacy.mp3', 'Scene', 'Scene', 'Source', 7)
            """
        )
        conn.commit()
        conn.close()

        db = StreamDatabase(self.db_path)

        self.assertEqual(db.get_user_points("viewer")["points"], 50)
        rule = db.list_gift_rules()[0]
        self.assertEqual(rule["customAudio"], "legacy.mp3")
        self.assertEqual(rule["obsSourceDuration"], 7)

        with db._transaction() as conn:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
        self.assertTrue({
            "custom_commands",
            "scheduled_timers",
            "session_history",
            "loyalty_rewards",
            "reward_redemptions",
            "plugin_settings",
        }.issubset(tables))

        db.set_setting("goals", {"Diamonds": 25})
        self.assertEqual(db.get_setting("goals"), {"Diamonds": 25})
        db.save_reward({"id": "song", "title": "Song", "cost": 10})
        redemption = db.redeem_reward("viewer", "Viewer", db.list_rewards()[0])
        self.assertIsNotNone(redemption)
        self.assertEqual(db.get_user_points("viewer")["points"], 40)

    def test_v130_pending_redemption_survives_upgrade_and_refunds_once(self):
        conn = self.create_legacy_db(V110_TABLES + V130_ADDITIONAL_TABLES)
        conn.execute(
            """
            INSERT INTO loyalty_points (
                user_key, nickname, points, messages_count, likes_count,
                diamonds_count, updated_at
            ) VALUES ('viewer', 'Viewer', 0, 0, 0, 0, 10)
            """
        )
        conn.execute(
            "INSERT INTO loyalty_rewards (reward_id, title, cost) VALUES ('song', 'Song', 100)"
        )
        conn.execute(
            """
            INSERT INTO reward_redemptions (
                redemption_id, user_key, nickname, reward_id, reward_title,
                cost, status, created_at
            ) VALUES ('red_legacy', 'viewer', 'Viewer', 'song', 'Song',
                      100, 'pending', 20)
            """
        )
        conn.commit()
        conn.close()

        db = StreamDatabase(self.db_path)

        self.assertEqual(db.list_redemptions()[0]["status"], "pending")
        self.assertTrue(db.update_redemption_status("red_legacy", "cancelled"))
        self.assertEqual(db.get_user_points("viewer")["points"], 100)
        self.assertTrue(db.update_redemption_status("red_legacy", "cancelled"))
        self.assertEqual(db.get_user_points("viewer")["points"], 100)
        self.assertEqual(db.list_redemptions()[0]["status"], "cancelled")

        # Reopening the upgraded database must not repeat the refund or discard
        # the newly added settings store.
        db.set_setting("wheelItems", ["A", "B"])
        reopened = StreamDatabase(self.db_path)
        self.assertEqual(reopened.get_user_points("viewer")["points"], 100)
        self.assertEqual(reopened.get_setting("wheelItems"), ["A", "B"])
        self.assertEqual(reopened.list_redemptions()[0]["status"], "cancelled")


if __name__ == "__main__":
    unittest.main()

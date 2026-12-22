"""Persistent SQLite storage for viewer loyalty points and gift trigger rules."""

import json
import os
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from typing import Any, Dict, List, Optional


DEFAULT_DB_PATH = os.path.join(os.getcwd(), "data", "stream_data.db")


class LoyaltyAccountMissingError(ValueError):
    """A paid redemption cannot be refunded without its loyalty account."""


class StreamDatabase:
    """Thread-safe SQLite helper for loyalty points and gift trigger rules."""

    def __init__(self, db_path: Optional[str] = None) -> None:
        # Resolve the default at construction time, not at import time.  The
        # plugin can be started from a different working directory (and tests
        # commonly change cwd), so an import-time path is surprisingly sticky.
        self.db_path = (
            db_path
            or os.environ.get("TIKTOK_LIVE_DB_PATH")
            or os.path.join(os.getcwd(), "data", "stream_data.db")
        )
        # Reentrant because a restore calls the normal upsert methods inside one
        # outer transaction.  The connection is thread-local so independent
        # clients/threads never share a SQLite transaction accidentally.
        self._lock = threading.RLock()
        self._local = threading.local()
        parent = os.path.dirname(os.path.abspath(self.db_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    @contextmanager
    def _transaction(self, immediate: bool = False):
        """Commit once at the outermost boundary; roll back the whole restore."""
        with self._lock:
            existing = getattr(self._local, "connection", None)
            if existing is not None:
                yield existing
                return
            conn = self._connect()
            try:
                if immediate:
                    conn.execute("BEGIN IMMEDIATE")
                self._local.connection = conn
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                self._local.connection = None
                conn.close()

    def _init_schema(self) -> None:
        with self._transaction() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS loyalty_points (
                    user_key TEXT PRIMARY KEY,
                    nickname TEXT NOT NULL,
                    points INTEGER NOT NULL DEFAULT 0,
                    messages_count INTEGER NOT NULL DEFAULT 0,
                    likes_count INTEGER NOT NULL DEFAULT 0,
                    diamonds_count INTEGER NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL DEFAULT 0
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS gift_rules (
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
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS custom_commands (
                    cmd_name TEXT PRIMARY KEY,
                    response_text TEXT NOT NULL,
                    cooldown_sec INTEGER NOT NULL DEFAULT 5,
                    show_overlay INTEGER NOT NULL DEFAULT 1
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS scheduled_timers (
                    timer_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    message_text TEXT NOT NULL,
                    interval_sec INTEGER NOT NULL DEFAULT 180,
                    enabled INTEGER NOT NULL DEFAULT 1
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS session_history (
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
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS loyalty_rewards (
                    reward_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    cost INTEGER NOT NULL DEFAULT 100,
                    cmd_alias TEXT NOT NULL DEFAULT '',
                    tts_text TEXT NOT NULL DEFAULT '',
                    obs_scene TEXT NOT NULL DEFAULT '',
                    enabled INTEGER NOT NULL DEFAULT 1
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS reward_redemptions (
                    redemption_id TEXT PRIMARY KEY,
                    user_key TEXT NOT NULL,
                    nickname TEXT NOT NULL,
                    reward_id TEXT NOT NULL,
                    reward_title TEXT NOT NULL,
                    cost INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at REAL NOT NULL
                )
                """
            )
            # Small JSON key/value store for settings which used to live only
            # in memory (goals, wheel slices, moderation, automation, OBS).
            # Keeping it in SQLite makes a restart non-destructive and also
            # gives backups one consistent place to restore from.
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS plugin_settings (
                    setting_key TEXT PRIMARY KEY,
                    setting_value TEXT NOT NULL,
                    updated_at REAL NOT NULL DEFAULT 0
                )
                """
            )

    @staticmethod
    def _find_loyalty_row(conn: sqlite3.Connection, identifier: str) -> Optional[sqlite3.Row]:
        """Find a viewer by immutable id first, then by nickname.

        Older versions could create one row for a user id and another for the
        same viewer's typed nickname.  Exact id matches always win; nickname
        matches use the most recently updated row deterministically.
        """
        clean = str(identifier or "").strip()
        if not clean:
            return None
        return conn.execute(
            """
            SELECT user_key, nickname, points, messages_count, likes_count, diamonds_count, updated_at
            FROM loyalty_points
            WHERE user_key = ? OR LOWER(nickname) = LOWER(?)
            ORDER BY CASE WHEN user_key = ? THEN 0 ELSE 1 END, updated_at DESC
            LIMIT 1
            """,
            (clean, clean, clean),
        ).fetchone()

    def add_points(
        self,
        user_key: str,
        nickname: str,
        delta_points: int,
        messages_delta: int = 0,
        likes_delta: int = 0,
        diamonds_delta: int = 0,
    ) -> int:
        clean_key = str(user_key or nickname or "anon").strip()
        clean_nick = str(nickname or clean_key).strip()
        now = time.time()
        with self._transaction(immediate=True) as conn:
            existing = self._find_loyalty_row(conn, clean_key)
            if existing is not None:
                # A dashboard/TP action often supplies a nickname while the
                # event handler supplies a numeric user id.  Re-use the existing
                # row instead of creating a second loyalty account.
                clean_key = str(existing["user_key"])
                if not clean_nick:
                    clean_nick = str(existing["nickname"])
            conn.execute(
                """
                INSERT INTO loyalty_points (
                    user_key, nickname, points, messages_count, likes_count, diamonds_count, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_key) DO UPDATE SET
                    nickname = CASE WHEN excluded.nickname != '' THEN excluded.nickname ELSE loyalty_points.nickname END,
                    points = MAX(0, loyalty_points.points + excluded.points),
                    messages_count = loyalty_points.messages_count + excluded.messages_count,
                    likes_count = loyalty_points.likes_count + excluded.likes_count,
                    diamonds_count = loyalty_points.diamonds_count + excluded.diamonds_count,
                    updated_at = excluded.updated_at
                """,
                (clean_key, clean_nick, max(0, int(delta_points)), messages_delta, likes_delta, diamonds_delta, now),
            )
            row = conn.execute(
                "SELECT points FROM loyalty_points WHERE user_key = ?", (clean_key,)
            ).fetchone()
            return int(row["points"]) if row else 0

    def replace_loyalty_points(self, rows: List[Dict[str, Any]]) -> int:
        """Replace a full snapshot without orphaning pending redemption refunds."""
        clean_rows = [row for row in rows if isinstance(row, dict) and str(row.get("user_key") or "").strip()]
        now = time.time()
        with self._transaction(immediate=True) as conn:
            conn.execute(
                """
                DELETE FROM loyalty_points
                WHERE NOT EXISTS (
                    SELECT 1 FROM reward_redemptions
                    WHERE reward_redemptions.status = 'pending'
                      AND (
                          reward_redemptions.user_key = loyalty_points.user_key
                          OR LOWER(reward_redemptions.user_key) = LOWER(loyalty_points.nickname)
                      )
                )
                """
            )
            for row in clean_rows:
                identifier = str(row.get("user_key") or "").strip()
                nickname = str(row.get("nickname") or identifier).strip()
                conn.execute(
                    """
                    INSERT INTO loyalty_points (
                        user_key, nickname, points, messages_count, likes_count, diamonds_count, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(user_key) DO UPDATE SET
                        nickname = excluded.nickname,
                        points = MAX(0, excluded.points),
                        messages_count = MAX(0, excluded.messages_count),
                        likes_count = MAX(0, excluded.likes_count),
                        diamonds_count = MAX(0, excluded.diamonds_count),
                        updated_at = excluded.updated_at
                    """,
                    (
                        identifier,
                        nickname,
                        max(0, int(row.get("points") or 0)),
                        max(0, int(row.get("messages_count") or 0)),
                        max(0, int(row.get("likes_count") or 0)),
                        max(0, int(row.get("diamonds_count") or 0)),
                        now,
                    ),
                )
        return len(clean_rows)

    def restore_loyalty_points(self, row: Dict[str, Any]) -> bool:
        """Restore a backup row as an absolute balance, not a delta.

        ``add_points`` is intentionally additive for live events.  Using it for
        a backup made restoring the same file twice double everybody's points.
        """
        if not isinstance(row, dict) or not str(row.get("user_key") or "").strip():
            return False
        identifier = str(row.get("user_key") or "").strip()
        nickname = str(row.get("nickname") or identifier).strip()
        now = time.time()
        with self._transaction(immediate=True) as conn:
            existing = self._find_loyalty_row(conn, identifier)
            key = str(existing["user_key"]) if existing is not None else identifier
            conn.execute(
                """
                INSERT INTO loyalty_points (
                    user_key, nickname, points, messages_count, likes_count, diamonds_count, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_key) DO UPDATE SET
                    nickname = excluded.nickname,
                    points = MAX(0, excluded.points),
                    messages_count = MAX(0, excluded.messages_count),
                    likes_count = MAX(0, excluded.likes_count),
                    diamonds_count = MAX(0, excluded.diamonds_count),
                    updated_at = excluded.updated_at
                """,
                (
                    key,
                    nickname,
                    max(0, int(row.get("points") or 0)),
                    max(0, int(row.get("messages_count") or 0)),
                    max(0, int(row.get("likes_count") or 0)),
                    max(0, int(row.get("diamonds_count") or 0)),
                    now,
                ),
            )
        return True

    def get_user_points(self, identifier: str) -> Optional[Dict[str, Any]]:
        clean = str(identifier or "").strip()
        if not clean:
            return None
        with self._transaction() as conn:
            row = self._find_loyalty_row(conn, clean)
            return dict(row) if row else None

    def get_top_loyalty(self, limit: int = 10) -> List[Dict[str, Any]]:
        with self._transaction() as conn:
            rows = conn.execute(
                """
                SELECT user_key, nickname, points, messages_count, likes_count, diamonds_count
                FROM loyalty_points
                ORDER BY points DESC, updated_at DESC
                LIMIT ?
                """,
                (max(1, int(limit)),),
            ).fetchall()
            return [dict(r) for r in rows]

    def count_loyalty_users(self) -> int:
        with self._transaction() as conn:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM loyalty_points").fetchone()
            return int(row["cnt"]) if row else 0

    def reset_loyalty(self) -> None:
        with self._transaction() as conn:
            conn.execute("DELETE FROM loyalty_points")

    def spend_points(self, identifier: str, cost: int) -> Optional[Dict[str, Any]]:
        """Atomically deduct `cost` points if the user has enough balance."""
        clean = str(identifier or "").strip()
        need = max(0, int(cost or 0))
        if not clean:
            return None
        with self._transaction(immediate=True) as conn:
            row = self._find_loyalty_row(conn, clean)
            if not row or int(row["points"]) < need:
                return None
            updated = conn.execute(
                """
                UPDATE loyalty_points SET points = points - ?, updated_at = ?
                WHERE user_key = ? AND points >= ?
                """,
                (need, time.time(), row["user_key"], need),
            )
            if updated.rowcount != 1:
                return None
            return {
                "user_key": row["user_key"],
                "nickname": row["nickname"],
                "points": int(row["points"]) - need,
            }

    def list_gift_rules(self) -> List[Dict[str, Any]]:
        with self._transaction() as conn:
            rows = conn.execute(
                """
                SELECT rule_id, gift_name, min_diamonds, tts_template, sound_preset,
                       custom_audio, obs_scene, obs_source_scene, obs_source_name, obs_source_duration
                FROM gift_rules
                ORDER BY min_diamonds DESC, rule_id ASC
                """
            ).fetchall()
            return [
                {
                    "id": r["rule_id"],
                    "giftName": r["gift_name"],
                    "minDiamonds": r["min_diamonds"],
                    "ttsTemplate": r["tts_template"],
                    "soundPreset": r["sound_preset"],
                    "customAudio": r["custom_audio"],
                    "obsScene": r["obs_scene"],
                    "obsSourceScene": r["obs_source_scene"],
                    "obsSourceName": r["obs_source_name"],
                    "obsSourceDuration": r["obs_source_duration"],
                }
                for r in rows
            ]

    def save_gift_rule(self, rule: Dict[str, Any]) -> Dict[str, Any]:
        rule_id = str(rule.get("id") or f"rule_{uuid.uuid4().hex}").strip()
        gift_name = str(rule.get("giftName") or "").strip()
        min_diamonds = max(1, int(rule.get("minDiamonds") or 1))
        tts_template = str(rule.get("ttsTemplate") or "{user} {count}x {gift} gönderdi!").strip()
        sound_preset = str(rule.get("soundPreset") or "chime").strip()
        custom_audio = str(rule.get("customAudio") or "").strip()
        obs_scene = str(rule.get("obsScene") or "").strip()
        obs_source_scene = str(rule.get("obsSourceScene") or "").strip()
        obs_source_name = str(rule.get("obsSourceName") or "").strip()
        obs_source_duration = max(0, int(rule.get("obsSourceDuration") or 5))

        with self._transaction() as conn:
            conn.execute(
                """
                INSERT INTO gift_rules (
                    rule_id, gift_name, min_diamonds, tts_template, sound_preset,
                    custom_audio, obs_scene, obs_source_scene, obs_source_name, obs_source_duration
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(rule_id) DO UPDATE SET
                    gift_name = excluded.gift_name,
                    min_diamonds = excluded.min_diamonds,
                    tts_template = excluded.tts_template,
                    sound_preset = excluded.sound_preset,
                    custom_audio = excluded.custom_audio,
                    obs_scene = excluded.obs_scene,
                    obs_source_scene = excluded.obs_source_scene,
                    obs_source_name = excluded.obs_source_name,
                    obs_source_duration = excluded.obs_source_duration
                """,
                (
                    rule_id,
                    gift_name,
                    min_diamonds,
                    tts_template,
                    sound_preset,
                    custom_audio,
                    obs_scene,
                    obs_source_scene,
                    obs_source_name,
                    obs_source_duration,
                ),
            )
        return {
            "id": rule_id,
            "giftName": gift_name,
            "minDiamonds": min_diamonds,
            "ttsTemplate": tts_template,
            "soundPreset": sound_preset,
            "customAudio": custom_audio,
            "obsScene": obs_scene,
            "obsSourceScene": obs_source_scene,
            "obsSourceName": obs_source_name,
            "obsSourceDuration": obs_source_duration,
        }

    def delete_gift_rule(self, rule_id: str) -> None:
        with self._transaction() as conn:
            conn.execute("DELETE FROM gift_rules WHERE rule_id = ?", (str(rule_id),))

    # --- Custom Chat Commands --- #
    def list_custom_commands(self) -> List[Dict[str, Any]]:
        with self._transaction() as conn:
            rows = conn.execute(
                "SELECT cmd_name, response_text, cooldown_sec, show_overlay FROM custom_commands ORDER BY cmd_name ASC"
            ).fetchall()
            return [
                {
                    "command": r["cmd_name"],
                    "response": r["response_text"],
                    "cooldown": r["cooldown_sec"],
                    "showOverlay": bool(r["show_overlay"]),
                }
                for r in rows
            ]

    def save_custom_command(self, cmd_name: str, response_text: str, cooldown_sec: int = 5, show_overlay: bool = True) -> Dict[str, Any]:
        clean_cmd = str(cmd_name or "").strip().lstrip("!").lower()
        clean_resp = str(response_text or "").strip()
        cd = max(0, int(cooldown_sec or 0))
        with self._transaction() as conn:
            conn.execute(
                """
                INSERT INTO custom_commands (cmd_name, response_text, cooldown_sec, show_overlay)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(cmd_name) DO UPDATE SET
                    response_text = excluded.response_text,
                    cooldown_sec = excluded.cooldown_sec,
                    show_overlay = excluded.show_overlay
                """,
                (clean_cmd, clean_resp, cd, 1 if show_overlay else 0),
            )
        return {"command": clean_cmd, "response": clean_resp, "cooldown": cd, "showOverlay": bool(show_overlay)}

    def delete_custom_command(self, cmd_name: str) -> None:
        clean_cmd = str(cmd_name or "").strip().lstrip("!").lower()
        with self._transaction() as conn:
            conn.execute("DELETE FROM custom_commands WHERE cmd_name = ?", (clean_cmd,))

    # --- Scheduled Timers --- #
    def list_timers(self) -> List[Dict[str, Any]]:
        with self._transaction() as conn:
            rows = conn.execute(
                "SELECT timer_id, title, message_text, interval_sec, enabled FROM scheduled_timers ORDER BY timer_id ASC"
            ).fetchall()
            return [
                {
                    "id": r["timer_id"],
                    "title": r["title"],
                    "message": r["message_text"],
                    "intervalSec": r["interval_sec"],
                    "enabled": bool(r["enabled"]),
                }
                for r in rows
            ]

    def save_timer(self, timer: Dict[str, Any]) -> Dict[str, Any]:
        tid = str(timer.get("id") or f"timer_{uuid.uuid4().hex}").strip()
        title = str(timer.get("title") or "Duyuru").strip()
        msg = str(timer.get("message") or "").strip()
        interval = max(10, int(timer.get("intervalSec") or 180))
        enabled = bool(timer.get("enabled", True))
        with self._transaction() as conn:
            conn.execute(
                """
                INSERT INTO scheduled_timers (timer_id, title, message_text, interval_sec, enabled)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(timer_id) DO UPDATE SET
                    title = excluded.title,
                    message_text = excluded.message_text,
                    interval_sec = excluded.interval_sec,
                    enabled = excluded.enabled
                """,
                (tid, title, msg, interval, 1 if enabled else 0),
            )
        return {"id": tid, "title": title, "message": msg, "intervalSec": interval, "enabled": enabled}

    def delete_timer(self, timer_id: str) -> None:
        with self._transaction() as conn:
            conn.execute("DELETE FROM scheduled_timers WHERE timer_id = ?", (str(timer_id),))

    # --- Session History --- #
    def save_session(self, record: Dict[str, Any]) -> Dict[str, Any]:
        sid = str(record.get("id") or f"sess_{uuid.uuid4().hex}")
        channel = str(record.get("channel") or "Unknown")
        started_at = float(record.get("startedAt") or time.time())
        ended_at = float(record.get("endedAt") or time.time())
        peak_viewers = int(record.get("peakViewers") or 0)
        total_likes = int(record.get("totalLikes") or 0)
        total_followers = int(record.get("totalFollowers") or 0)
        total_diamonds = int(record.get("totalDiamonds") or 0)
        total_messages = int(record.get("totalMessages") or 0)
        with self._transaction() as conn:
            conn.execute(
                """
                INSERT INTO session_history (
                    session_id, channel, started_at, ended_at,
                    peak_viewers, total_likes, total_followers, total_diamonds, total_messages
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    ended_at = excluded.ended_at,
                    peak_viewers = excluded.peak_viewers,
                    total_likes = excluded.total_likes,
                    total_followers = excluded.total_followers,
                    total_diamonds = excluded.total_diamonds,
                    total_messages = excluded.total_messages
                """,
                (sid, channel, started_at, ended_at, peak_viewers, total_likes, total_followers, total_diamonds, total_messages),
            )
        return {
            "id": sid,
            "channel": channel,
            "startedAt": started_at,
            "endedAt": ended_at,
            "peakViewers": peak_viewers,
            "totalLikes": total_likes,
            "totalFollowers": total_followers,
            "totalDiamonds": total_diamonds,
            "totalMessages": total_messages,
        }

    def list_sessions(self, limit: int = 20) -> List[Dict[str, Any]]:
        with self._transaction() as conn:
            rows = conn.execute(
                """
                SELECT session_id, channel, started_at, ended_at,
                       peak_viewers, total_likes, total_followers, total_diamonds, total_messages
                FROM session_history
                ORDER BY ended_at DESC
                LIMIT ?
                """,
                (max(1, int(limit)),),
            ).fetchall()
            return [
                {
                    "id": r["session_id"],
                    "channel": r["channel"],
                    "startedAt": r["started_at"],
                    "endedAt": r["ended_at"],
                    "peakViewers": r["peak_viewers"],
                    "totalLikes": r["total_likes"],
                    "totalFollowers": r["total_followers"],
                    "totalDiamonds": r["total_diamonds"],
                    "totalMessages": r["total_messages"],
                }
                for r in rows
            ]

    def delete_session(self, session_id: str) -> None:
        with self._transaction() as conn:
            conn.execute("DELETE FROM session_history WHERE session_id = ?", (str(session_id),))

    def clear_sessions(self) -> None:
        with self._transaction() as conn:
            conn.execute("DELETE FROM session_history")

    # --- Loyalty Rewards Shop & Redemptions --- #
    def list_rewards(self) -> List[Dict[str, Any]]:
        with self._transaction() as conn:
            rows = conn.execute(
                """
                SELECT reward_id, title, cost, cmd_alias, tts_text, obs_scene, enabled
                FROM loyalty_rewards
                ORDER BY cost ASC, title ASC
                """
            ).fetchall()
            return [
                {
                    "id": r["reward_id"],
                    "title": r["title"],
                    "cost": r["cost"],
                    "alias": r["cmd_alias"],
                    "ttsText": r["tts_text"],
                    "obsScene": r["obs_scene"],
                    "enabled": bool(r["enabled"]),
                }
                for r in rows
            ]

    def save_reward(self, reward: Dict[str, Any]) -> Dict[str, Any]:
        rid = str(reward.get("id") or f"rew_{uuid.uuid4().hex}").strip()
        title = str(reward.get("title") or "").strip()
        cost = max(1, int(reward.get("cost") or 100))
        alias = str(reward.get("alias") or "").strip().lstrip("!").lower()
        tts = str(reward.get("ttsText") or "").strip()
        obs_scene = str(reward.get("obsScene") or "").strip()
        enabled = bool(reward.get("enabled", True))
        with self._transaction() as conn:
            conn.execute(
                """
                INSERT INTO loyalty_rewards (reward_id, title, cost, cmd_alias, tts_text, obs_scene, enabled)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(reward_id) DO UPDATE SET
                    title = excluded.title,
                    cost = excluded.cost,
                    cmd_alias = excluded.cmd_alias,
                    tts_text = excluded.tts_text,
                    obs_scene = excluded.obs_scene,
                    enabled = excluded.enabled
                """,
                (rid, title, cost, alias, tts, obs_scene, 1 if enabled else 0),
            )
        return {
            "id": rid,
            "title": title,
            "cost": cost,
            "alias": alias,
            "ttsText": tts,
            "obsScene": obs_scene,
            "enabled": enabled,
        }

    def delete_reward(self, reward_id: str) -> None:
        with self._transaction() as conn:
            conn.execute("DELETE FROM loyalty_rewards WHERE reward_id = ?", (str(reward_id),))

    def create_redemption(self, user_key: str, nickname: str, reward: Dict[str, Any]) -> Dict[str, Any]:
        red_id = f"red_{uuid.uuid4().hex}"
        now = time.time()
        with self._transaction() as conn:
            conn.execute(
                """
                INSERT INTO reward_redemptions (
                    redemption_id, user_key, nickname, reward_id, reward_title, cost, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)
                """,
                (red_id, str(user_key), str(nickname), str(reward["id"]), str(reward["title"]), int(reward["cost"]), now),
            )
        return {
            "id": red_id,
            "userKey": str(user_key),
            "nickname": str(nickname),
            "rewardId": str(reward["id"]),
            "rewardTitle": str(reward["title"]),
            "cost": int(reward["cost"]),
            "status": "pending",
            "createdAt": now,
        }

    def redeem_reward(self, user_key: str, nickname: str, reward: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Charge the viewer and insert their redemption in one transaction."""
        cost = max(0, int(reward.get("cost") or 0))
        red_id = f"red_{uuid.uuid4().hex}"
        now = time.time()
        with self._transaction(immediate=True) as conn:
            spent = None
            # Preserve the old id-then-nickname fallback, including the case
            # where the first matching row has an insufficient balance.
            for identifier in dict.fromkeys((str(user_key or ""), str(nickname or ""))):
                if not identifier:
                    continue
                candidate = self._find_loyalty_row(conn, identifier)
                if candidate is not None and int(candidate["points"]) >= cost:
                    spent = candidate
                    break
            if spent is None:
                return None
            updated = conn.execute(
                """
                UPDATE loyalty_points SET points = points - ?, updated_at = ?
                WHERE user_key = ? AND points >= ?
                """,
                (cost, now, spent["user_key"], cost),
            )
            if updated.rowcount != 1:
                return None
            conn.execute(
                """
                INSERT INTO reward_redemptions (
                    redemption_id, user_key, nickname, reward_id, reward_title, cost, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)
                """,
                (
                    red_id,
                    str(spent["user_key"]),
                    str(spent["nickname"]),
                    str(reward["id"]),
                    str(reward["title"]),
                    cost,
                    now,
                ),
            )
        return {
            "id": red_id,
            "userKey": str(spent["user_key"]),
            "nickname": str(spent["nickname"]),
            "rewardId": str(reward["id"]),
            "rewardTitle": str(reward["title"]),
            "cost": cost,
            "status": "pending",
            "createdAt": now,
        }

    def list_redemptions(self, limit: int = 30) -> List[Dict[str, Any]]:
        with self._transaction() as conn:
            rows = conn.execute(
                """
                SELECT redemption_id, user_key, nickname, reward_id, reward_title, cost, status, created_at
                FROM reward_redemptions
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (max(1, int(limit)),),
            ).fetchall()
            return [
                {
                    "id": r["redemption_id"],
                    "userKey": r["user_key"],
                    "nickname": r["nickname"],
                    "rewardId": r["reward_id"],
                    "rewardTitle": r["reward_title"],
                    "cost": r["cost"],
                    "status": r["status"],
                    "createdAt": r["created_at"],
                }
                for r in rows
            ]

    def complete_next_pending_redemption(self) -> Optional[Dict[str, Any]]:
        """Atomically claim the oldest pending redemption, without a UI cap."""
        with self._transaction(immediate=True) as conn:
            row = conn.execute(
                """
                SELECT redemption_id, user_key, nickname, reward_id, reward_title, cost, created_at
                FROM reward_redemptions
                WHERE status = 'pending'
                ORDER BY created_at ASC, rowid ASC
                LIMIT 1
                """
            ).fetchone()
            if row is None:
                return None
            updated = conn.execute(
                "UPDATE reward_redemptions SET status = 'done' WHERE redemption_id = ? AND status = 'pending'",
                (row["redemption_id"],),
            )
            if updated.rowcount != 1:
                return None
            return {
                "id": row["redemption_id"],
                "userKey": row["user_key"],
                "nickname": row["nickname"],
                "rewardId": row["reward_id"],
                "rewardTitle": row["reward_title"],
                "cost": row["cost"],
                "status": "done",
                "createdAt": row["created_at"],
            }

    def update_redemption_status(self, redemption_id: str, status: str) -> bool:
        clean_status = str(status or "done").strip().lower()
        if clean_status not in ("pending", "done", "cancelled"):
            raise ValueError("status must be pending, done, or cancelled")
        with self._transaction(immediate=True) as conn:
            row = conn.execute(
                "SELECT status, user_key, cost FROM reward_redemptions WHERE redemption_id = ?",
                (str(redemption_id),),
            ).fetchone()
            if row is None:
                return False
            if row["status"] == clean_status:
                return True
            # Done/cancelled are terminal.  In particular, reopening a cancelled
            # row and cancelling it again must never produce a second refund.
            if row["status"] != "pending" or clean_status == "pending":
                return False
            # Cancelling a pending redemption returns its points exactly once.
            # Completed redemptions are not refunded by changing their status.
            if clean_status == "cancelled" and row["status"] == "pending":
                # The redemption may reference a renamed/nickname-keyed loyalty
                # row.  Never silently lose a refund because that exact key no
                # longer exists after an import or older-version migration.
                loyalty = self._find_loyalty_row(conn, str(row["user_key"]))
                cost = max(0, int(row["cost"] or 0))
                if loyalty is None:
                    if cost:
                        # Do not invent a replacement balance or mark the request
                        # cancelled: the caller must restore the account first.
                        raise LoyaltyAccountMissingError(
                            "Cannot refund a paid redemption without its loyalty row"
                        )
                else:
                    conn.execute(
                        "UPDATE loyalty_points SET points = points + ?, updated_at = ? WHERE user_key = ?",
                        (cost, time.time(), loyalty["user_key"]),
                    )
            cur = conn.execute(
                """
                UPDATE reward_redemptions SET status = ?
                WHERE redemption_id = ? AND status = 'pending'
                """,
                (clean_status, str(redemption_id)),
            )
            return cur.rowcount > 0

    def clear_redemptions(self) -> None:
        """Clear history while returning every still-pending payment."""
        with self._transaction(immediate=True) as conn:
            pending = conn.execute(
                "SELECT user_key, cost FROM reward_redemptions WHERE status = 'pending'"
            ).fetchall()
            for row in pending:
                cost = max(0, int(row["cost"] or 0))
                loyalty = self._find_loyalty_row(conn, str(row["user_key"]))
                if cost and loyalty is None:
                    raise LoyaltyAccountMissingError(
                        "Cannot clear a paid redemption without its loyalty row"
                    )
                if loyalty is not None:
                    conn.execute(
                        "UPDATE loyalty_points SET points = points + ?, updated_at = ? WHERE user_key = ?",
                        (cost, time.time(), loyalty["user_key"]),
                    )
            conn.execute("DELETE FROM reward_redemptions")

    # --- Small persistent plugin settings --- #
    def get_setting(self, key: str, default: Any = None) -> Any:
        clean_key = str(key or "").strip()
        if not clean_key:
            return default
        with self._transaction() as conn:
            row = conn.execute(
                "SELECT setting_value FROM plugin_settings WHERE setting_key = ?",
                (clean_key,),
            ).fetchone()
        if row is None:
            return default
        try:
            return json.loads(row["setting_value"])
        except (TypeError, ValueError, json.JSONDecodeError):
            return default

    def set_setting(self, key: str, value: Any) -> None:
        clean_key = str(key or "").strip()
        if not clean_key:
            return
        encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        with self._transaction() as conn:
            conn.execute(
                """
                INSERT INTO plugin_settings (setting_key, setting_value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(setting_key) DO UPDATE SET
                    setting_value = excluded.setting_value,
                    updated_at = excluded.updated_at
                """,
                (clean_key, encoded, time.time()),
            )

    def list_all_loyalty(self) -> List[Dict[str, Any]]:
        with self._transaction() as conn:
            rows = conn.execute(
                """
                SELECT user_key, nickname, points, messages_count, likes_count, diamonds_count, updated_at
                FROM loyalty_points ORDER BY updated_at DESC
                """
            ).fetchall()
            return [dict(row) for row in rows]

    def list_all_sessions(self) -> List[Dict[str, Any]]:
        with self._transaction() as conn:
            rows = conn.execute(
                """
                SELECT session_id, channel, started_at, ended_at,
                       peak_viewers, total_likes, total_followers, total_diamonds, total_messages
                FROM session_history ORDER BY started_at DESC
                """
            ).fetchall()
            return [
                {
                    "id": row["session_id"],
                    "channel": row["channel"],
                    "startedAt": row["started_at"],
                    "endedAt": row["ended_at"],
                    "peakViewers": row["peak_viewers"],
                    "totalLikes": row["total_likes"],
                    "totalFollowers": row["total_followers"],
                    "totalDiamonds": row["total_diamonds"],
                    "totalMessages": row["total_messages"],
                }
                for row in rows
            ]

    # --- Backup & Restore --- #
    def export_backup(self) -> Dict[str, Any]:
        # Keep every section on one SQLite read snapshot while live events continue.
        # sqlite3's legacy mode does not begin a transaction for SELECT alone;
        # without this explicit BEGIN each nested list_* call could see a newer commit.
        with self._transaction() as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN")
            return {
                "schemaVersion": 140,
                "exportedAt": time.time(),
                "giftRules": self.list_gift_rules(),
                "customCommands": self.list_custom_commands(),
                "timers": self.list_timers(),
                "rewards": self.list_rewards(),
                "loyaltyPoints": self.list_all_loyalty(),
                "sessions": self.list_all_sessions(),
            }

    def _normalize_backup_settings(self, settings: Any) -> Dict[str, Any]:
        """Validate and merge partial settings without mutating live state."""
        if settings is None:
            return {}
        if not isinstance(settings, dict):
            raise ValueError("settings must be an object")
        normalized: Dict[str, Any] = {}

        if "goals" in settings:
            raw = settings["goals"]
            if not isinstance(raw, dict):
                raise ValueError("settings.goals must be an object")
            merged = self.get_setting("goals", {})
            merged = dict(merged) if isinstance(merged, dict) else {}
            merged.update(raw)
            normalized["goals"] = {str(k): max(1, int(v)) for k, v in merged.items()}

        if settings.get("wheelItems"):
            raw = settings["wheelItems"]
            if not isinstance(raw, list):
                raise ValueError("settings.wheelItems must be a list")
            items = [str(item).strip() for item in raw if str(item).strip()]
            if len(items) < 2:
                raise ValueError("settings.wheelItems needs at least 2 items")
            normalized["wheelItems"] = items[:16]

        if "moderation" in settings:
            raw = settings["moderation"]
            if not isinstance(raw, dict):
                raise ValueError("settings.moderation must be an object")
            merged = self.get_setting("moderation", {})
            merged = dict(merged) if isinstance(merged, dict) else {}
            merged.update(raw)
            words = merged.get("blockedWords", [])
            if not isinstance(words, list):
                raise ValueError("settings.moderation.blockedWords must be a list")
            normalized["moderation"] = {
                "blockedWords": [str(word).strip().lower() for word in words if str(word).strip()],
                "blockLinks": bool(merged.get("blockLinks", False)),
            }

        if settings.get("automation"):
            raw = settings["automation"]
            if not isinstance(raw, dict):
                raise ValueError("settings.automation must be an object")
            current = self.get_setting("automation", {})
            merged = dict(current) if isinstance(current, dict) else {}
            update = dict(raw)
            # Blank dashboard fields mean "keep the existing secret" unless the
            # caller explicitly asks to clear it.  Exported backups omit it.
            if "discordWebhookUrl" in update and not str(update.get("discordWebhookUrl") or "").strip():
                if not update.get("clearDiscordWebhook"):
                    update.pop("discordWebhookUrl")
            merged.update(update)
            if merged.get("clearDiscordWebhook"):
                merged["discordWebhookUrl"] = ""
            merged.pop("clearDiscordWebhook", None)
            if "slowModeSec" in merged:
                merged["slowModeSec"] = max(0, int(merged.get("slowModeSec") or 0))
            for key in ("welcomeEnabled", "discordNotifyLive", "discordNotifyBigGift", "discordNotifySummary"):
                if key in merged:
                    merged[key] = bool(merged[key])
            if "welcomeTemplate" in merged:
                merged["welcomeTemplate"] = str(merged.get("welcomeTemplate") or "").strip()
            normalized["automation"] = merged

        if settings.get("obsRules"):
            raw = settings["obsRules"]
            if not isinstance(raw, dict):
                raise ValueError("settings.obsRules must be an object")
            current = self.get_setting("obsRules", {})
            merged = dict(current) if isinstance(current, dict) else {}
            merged.update(raw)
            if "bigGiftSourceDuration" in merged:
                merged["bigGiftSourceDuration"] = max(0, int(merged.get("bigGiftSourceDuration") or 0))
            if "allowSceneCommand" in merged:
                merged["allowSceneCommand"] = bool(merged["allowSceneCommand"])
            normalized["obsRules"] = merged
        return normalized

    def import_backup(self, data: Dict[str, Any], include_points: bool = True) -> Dict[str, int]:
        counts = {
            "giftRules": 0,
            "customCommands": 0,
            "timers": 0,
            "rewards": 0,
            "loyaltyPoints": 0,
            "sessions": 0,
        }
        if not isinstance(data, dict):
            raise ValueError("Backup must be a JSON object")
        sections = ("giftRules", "customCommands", "timers", "rewards", "loyaltyPoints", "sessions")
        full_snapshot = "schemaVersion" in data and all(key in data for key in sections)
        rows_by_section: Dict[str, List[Dict[str, Any]]] = {}
        for key in sections:
            raw = data.get(key, [])
            if raw is None and not full_snapshot:
                raw = []
            if not isinstance(raw, list):
                raise ValueError(f"{key} must be a list")
            rows: List[Dict[str, Any]] = []
            for index, row in enumerate(raw):
                if not isinstance(row, dict):
                    raise ValueError(f"{key}[{index}] must be an object")
                rows.append(dict(row))
            rows_by_section[key] = rows

        # A legacy/partial file is a merge.  Only a complete, versioned export
        # may replace the loyalty table; either way all writes share one transaction.
        with self._transaction(immediate=True):
            normalized_settings = self._normalize_backup_settings(data.get("settings"))
            for rule in rows_by_section["giftRules"]:
                self.save_gift_rule(rule)
                counts["giftRules"] += 1
            for cmd in rows_by_section["customCommands"]:
                if not cmd.get("command") or not cmd.get("response"):
                    raise ValueError("Each custom command needs command and response")
                raw_cooldown = cmd.get("cooldown", 5)
                self.save_custom_command(
                    cmd["command"],
                    cmd["response"],
                    5 if raw_cooldown in (None, "") else int(raw_cooldown),
                    bool(cmd.get("showOverlay", True)),
                )
                counts["customCommands"] += 1
            for timer in rows_by_section["timers"]:
                if not timer.get("message"):
                    raise ValueError("Each timer needs a message")
                self.save_timer(timer)
                counts["timers"] += 1
            for reward in rows_by_section["rewards"]:
                if not reward.get("title"):
                    raise ValueError("Each reward needs a title")
                self.save_reward(reward)
                counts["rewards"] += 1
            if include_points:
                points = rows_by_section["loyaltyPoints"]
                for row in points:
                    # Accept the camelCase key used by some early export tools.
                    if not row.get("user_key") and row.get("userKey"):
                        row["user_key"] = row["userKey"]
                    if not str(row.get("user_key") or "").strip():
                        raise ValueError("Each loyalty row needs user_key")
                if full_snapshot:
                    counts["loyaltyPoints"] = self.replace_loyalty_points(points)
                else:
                    for row in points:
                        if not self.restore_loyalty_points(row):
                            raise ValueError("Invalid loyalty row")
                        counts["loyaltyPoints"] += 1
            for session in rows_by_section["sessions"]:
                if not session.get("id"):
                    raise ValueError("Each session needs an id")
                self.save_session(session)
                counts["sessions"] += 1
            for key, value in normalized_settings.items():
                self.set_setting(key, value)
        return counts

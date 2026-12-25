"""Web dashboard server for TikTok Live Events -- TouchPortal.

Serves the web UI from ./docs and exposes a live JSON + SSE API backed by
TikTok_Client from main.py. Designed to work standalone (without TouchPortal
Desktop running) or alongside TouchPortal.
"""

from __future__ import annotations

import asyncio
import csv
import hmac
import io
import ipaddress
import json
import math
import mimetypes
import os
import queue
import random
import socket
import sys
import threading
import time
import types
import uuid
from argparse import ArgumentParser
from collections import deque
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, Iterable, List, Optional
from urllib.parse import unquote, urlparse

from TPPEntry import PLUGIN_ID
from scripts.generate_web_data import build_catalog
from storage import LoyaltyAccountMissingError


def _load_plugin_main():
    """Keep a real import for PyInstaller, but call it only when needed."""
    import main as plugin_module

    return plugin_module


class _LazyPluginMain:
    """Defer plugin initialization without caching replaceable module globals."""

    def __getattr__(self, name: str) -> Any:
        return getattr(_load_plugin_main(), name)


plugin_main = _LazyPluginMain()

ROOT_DIR = os.path.dirname(os.path.abspath(__file__))


def _resolve_docs_dir() -> str:
    candidates = [
        os.path.join(os.getcwd(), "docs"),
        os.path.join(ROOT_DIR, "docs"),
    ]
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(os.path.join(meipass, "docs"))
    for candidate in candidates:
        if os.path.isdir(candidate):
            return candidate
    return os.path.join(ROOT_DIR, "docs")


DOCS_DIR = _resolve_docs_dir()
MAX_JSON_BODY_BYTES = 16 * 1024 * 1024
AUTH_MAX_FAILURES = 5
AUTH_WINDOW_SECONDS = 15 * 60


def _tokens_equal(provided: str, expected: str) -> bool:
    """Compare UTF-8 tokens without data-dependent string comparison."""
    try:
        provided_bytes = provided.encode("utf-8")
        expected_bytes = expected.encode("utf-8")
    except UnicodeEncodeError:
        # Malformed Unicode is an invalid credential, not a server error.
        return False
    return hmac.compare_digest(provided_bytes, expected_bytes)


_IPV4_MAPPED_BLOCK = ipaddress.ip_network("::ffff:0:0/96")


def _normalize_proxy_network(network):
    """Apply the same IPv4-mapped normalization to networks and addresses."""
    if network.version == 6 and network.subnet_of(_IPV4_MAPPED_BLOCK):
        mapped = network.network_address.ipv4_mapped
        if mapped is not None:
            return ipaddress.ip_network(f"{mapped}/{network.prefixlen - 96}")
    return network


def parse_trusted_proxies(entries: Optional[Iterable[str]]) -> tuple:
    """Parse explicit proxy IPs/CIDRs; invalid configuration fails startup."""
    if entries is None:
        return ()
    if isinstance(entries, str):
        entries = (entries,)
    networks = []
    for entry in entries:
        for value in str(entry).split(","):
            value = value.strip()
            if not value:
                continue
            try:
                network = ipaddress.ip_network(value, strict=True)
                networks.append(_normalize_proxy_network(network))
            except ValueError as exc:
                raise ValueError(f"Invalid trusted proxy IP/CIDR: {value!r}") from exc
    return tuple(networks)


def _parse_ip(value: Optional[str]):
    if not value or not value.strip():
        return None
    try:
        address = ipaddress.ip_address(value.strip())
    except ValueError:
        return None
    # Treat IPv4-mapped IPv6 peers and forwarded addresses consistently.
    return getattr(address, "ipv4_mapped", None) or address


def _is_trusted_proxy(address, networks: tuple) -> bool:
    return any(
        address.version == network.version and address in network
        for network in networks
    )


def _resolve_client_ip(
    peer: str,
    forwarded_for: Optional[str],
    trusted_proxies: tuple,
) -> str:
    """Resolve a limiter key without trusting spoofable forwarding headers.

    Forwarding headers are considered only when the socket peer is explicitly
    trusted. The chain is walked right-to-left and the closest untrusted hop is
    used. Malformed hops encountered during that walk and entirely trusted
    chains fail closed to the socket peer; values farther left are irrelevant
    once the client has been selected.
    """
    peer_ip = _parse_ip(peer)
    if peer_ip is None:
        return str(peer)
    peer_key = str(peer_ip)
    if not _is_trusted_proxy(peer_ip, trusted_proxies) or not forwarded_for:
        return peer_key

    # Stop at the closest untrusted hop. Values farther left are spoofable and
    # must not change the limiter identity, even when they are malformed.
    for value in reversed(forwarded_for.split(",")):
        address = _parse_ip(value)
        if address is None:
            return peer_key
        if not _is_trusted_proxy(address, trusted_proxies):
            return str(address)
    return peer_key


class AuthRateLimiter:
    """Thread-safe sliding-window budget for explicit auth failures."""

    def __init__(
        self,
        max_failures: int = AUTH_MAX_FAILURES,
        window_seconds: float = AUTH_WINDOW_SECONDS,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        if int(max_failures) < 1 or float(window_seconds) <= 0:
            raise ValueError("Auth rate-limit values must be positive")
        self.max_failures = int(max_failures)
        self.window_seconds = float(window_seconds)
        self._clock = clock or time.monotonic
        self._failures: Dict[str, deque] = {}
        self._last_prune = self._clock()
        self._lock = threading.Lock()

    def _prune_locked(self, key: str, now: float) -> Optional[deque]:
        failures = self._failures.get(key)
        if failures is None:
            return None
        cutoff = now - self.window_seconds
        while failures and failures[0] <= cutoff:
            failures.popleft()
        if not failures:
            self._failures.pop(key, None)
            return None
        return failures

    def _prune_all_expired_locked(self, now: float) -> None:
        # Avoid a background thread and bound full scans to once per window.
        if now - self._last_prune < self.window_seconds:
            return
        for key in list(self._failures):
            self._prune_locked(key, now)
        self._last_prune = now

    def retry_after(self, key: str) -> float:
        """Return seconds until this client can try again, or zero."""
        with self._lock:
            now = self._clock()
            self._prune_all_expired_locked(now)
            failures = self._prune_locked(key, now)
            if failures is None or len(failures) < self.max_failures:
                return 0.0
            return max(0.0, self.window_seconds - (now - failures[0]))

    def record_failure(self, key: str) -> float:
        """Record an explicit bad credential and return any new lockout delay."""
        with self._lock:
            now = self._clock()
            self._prune_all_expired_locked(now)
            failures = self._prune_locked(key, now)
            if failures is None:
                failures = deque()
                self._failures[key] = failures
            if len(failures) >= self.max_failures:
                return max(0.0, self.window_seconds - (now - failures[0]))
            failures.append(now)
            if len(failures) < self.max_failures:
                return 0.0
            return max(0.0, self.window_seconds - (now - failures[0]))

    def reset(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)


class RequestBodyError(Exception):
    def __init__(self, message: str, status: int = HTTPStatus.BAD_REQUEST) -> None:
        super().__init__(message)
        self.status = int(status)


class DashboardStore:
    """Thread-safe snapshot and SSE broadcaster for plugin state updates."""

    def __init__(self, client: plugin_main.TikTok_Client) -> None:
        self.client = client
        self.instance_id = uuid.uuid4().hex
        self._lock = threading.Lock()
        self.states: Dict[str, str] = {
            f"{PLUGIN_ID}.state.plugin_status": "Disconnected",
        }
        self.recent_events: deque = deque(maxlen=50)
        self._event_seq: int = 0
        self._subscribers: List[queue.Queue] = []
        self._connections = set()
        self._closed = False

    def on_state_update(self, state_id: str, value: str) -> None:
        now_ts = time.strftime("%H:%M:%S")
        event_record: Optional[Dict[str, Any]] = None

        with self._lock:
            self.states[state_id] = value
            short_key = state_id.replace(f"{PLUGIN_ID}.state.", "")
            if value == "True" and short_key in {
                "newFollower",
                "newLike",
                "newShare",
                "newMoreShare",
                "newComment",
                "newGift",
                "newJoin",
                "newEnvelope",
                "newEmote",
                "newQuestion",
                "userRankingUpdate",
                "rankingUpdate",
                "micBattleStart",
                "micBattleUpdate",
                "chatCommand",
                "bigGift",
                "introMessage",
                "liveEnded",
                "pollUpdate",
                "giveawayWinner",
                "loyaltyQuery",
                "giftAlert",
                "messagePinned",
                "customCommandTriggered",
                "timerAnnouncement",
                "wheelSpun",
                "rewardRedeemed",
                "welcomeTriggered",
            }:
                event_record = self._build_event_record(short_key, now_ts)
                self._event_seq += 1
                event_record["id"] = self._event_seq
                self.recent_events.appendleft(event_record)

            subs = list(self._subscribers)

        payload = {"type": "state", "id": state_id, "value": value, "time": now_ts}
        for q in subs:
            self._push_queue(q, payload)
            if event_record is not None:
                self._push_queue(q, {"type": "event", "event": event_record})

    def _build_event_record(self, event_key: str, timestamp: str) -> Dict[str, Any]:
        p = f"{PLUGIN_ID}.state.{event_key}"
        name = self.states.get(f"{p}.Name", "")
        summary = ""
        if event_key == "newComment":
            summary = self.states.get(f"{p}.Message", "")
        elif event_key == "newLike":
            summary = f"+{self.states.get(f'{p}.TimesLiked', '1')} likes"
        elif event_key == "newGift":
            summary = f"{self.states.get(f'{p}.TotalGifts', '1')}x {self.states.get(f'{p}.GiftName', 'Gift')}"
        elif event_key == "newMoreShare":
            summary = f"Shared to {self.states.get(f'{p}.Amount', '5')}+ viewers"
        elif event_key == "newEnvelope":
            summary = f"{self.states.get(f'{p}.Coins', '0')} coins"
        elif event_key == "newEmote":
            summary = f"Emote {self.states.get(f'{p}.EmoteID', '')}"
        elif event_key == "newQuestion":
            summary = self.states.get(f"{p}.Question", "")
        elif event_key == "newJoin":
            through = self.states.get(f"{p}.ThroughShare", "False")
            summary = "Joined via share link" if through == "True" else "Joined stream"
        elif event_key == "userRankingUpdate":
            summary = self.states.get(f"{p}.Label", "") or f"Rank #{self.states.get(f'{p}.Rank', '')}"
        elif event_key == "rankingUpdate":
            summary = self.states.get(f"{PLUGIN_ID}.state.rankingUpdate.Label", "")
        elif event_key in {"micBattleStart", "micBattleUpdate"}:
            name = self.states.get(f"{PLUGIN_ID}.state.micBattle.Users", "Mic Battle")
            h1 = self.states.get(f"{PLUGIN_ID}.state.micBattle.Host1.Points", "0")
            h2 = self.states.get(f"{PLUGIN_ID}.state.micBattle.Host2.Points", "0")
            summary = f"{self.states.get(f'{PLUGIN_ID}.state.micBattle.Status', '')} ({h1} vs {h2})"
        elif event_key == "chatCommand":
            name = self.states.get(f"{PLUGIN_ID}.state.chatCommand.User", "")
            cmd = self.states.get(f"{PLUGIN_ID}.state.chatCommand.Command", "")
            args = self.states.get(f"{PLUGIN_ID}.state.chatCommand.Args", "")
            summary = f"!{cmd} {args}".strip()
        elif event_key == "bigGift":
            name = self.states.get(f"{PLUGIN_ID}.state.bigGift.Name", "")
            summary = f"{self.states.get(f'{PLUGIN_ID}.state.bigGift.TotalGifts', '1')}x {self.states.get(f'{PLUGIN_ID}.state.bigGift.GiftName', 'Gift')} ({self.states.get(f'{PLUGIN_ID}.state.bigGift.TotalDiamonds', '0')} 💎)"
        elif event_key == "introMessage":
            name = self.states.get(f"{PLUGIN_ID}.state.introMessage.Title", "Stream Intro")
            summary = self.states.get(f"{PLUGIN_ID}.state.introMessage.Content", "")
        elif event_key == "liveEnded":
            name = self.client.Username or "Stream"
            summary = "Live stream ended"
        elif event_key == "pollUpdate":
            name = self.states.get(f"{PLUGIN_ID}.state.poll.Question", "Poll")
            v1 = self.states.get(f"{PLUGIN_ID}.state.poll.Option1Votes", "0")
            v2 = self.states.get(f"{PLUGIN_ID}.state.poll.Option2Votes", "0")
            summary = f"{self.states.get(f'{PLUGIN_ID}.state.poll.Option1', '1')}: {v1} | {self.states.get(f'{PLUGIN_ID}.state.poll.Option2', '2')}: {v2}"
        elif event_key == "giveawayWinner":
            name = self.states.get(f"{PLUGIN_ID}.state.giveaway.Winner", "")
            summary = f"Won giveaway ({self.states.get(f'{PLUGIN_ID}.state.giveaway.Keyword', '!katil')})"
        elif event_key == "loyaltyQuery":
            name = self.states.get(f"{PLUGIN_ID}.state.loyalty.LastQueryUser", "")
            summary = f"{self.states.get(f'{PLUGIN_ID}.state.loyalty.LastQueryPoints', '0')} puan"
        elif event_key == "giftAlert":
            name = "Gift Trigger"
            summary = self.states.get(f"{PLUGIN_ID}.state.giftAlert.CustomText", "")
        elif event_key == "messagePinned":
            name = self.states.get(f"{PLUGIN_ID}.state.pinned.User", "")
            summary = f"📌 {self.states.get(f'{PLUGIN_ID}.state.pinned.Text', '')}"
        elif event_key == "customCommandTriggered":
            name = self.states.get(f"{PLUGIN_ID}.state.customCommand.User", "")
            cmd = self.states.get(f"{PLUGIN_ID}.state.customCommand.Name", "")
            resp = self.states.get(f"{PLUGIN_ID}.state.customCommand.Response", "")
            summary = f"!{cmd} → {resp}".strip()
        elif event_key == "timerAnnouncement":
            name = self.states.get(f"{PLUGIN_ID}.state.timer.Title", "Duyuru")
            summary = self.states.get(f"{PLUGIN_ID}.state.timer.Message", "")
        elif event_key == "wheelSpun":
            name = self.states.get(f"{PLUGIN_ID}.state.wheel.LastTriggeredBy", "Streamer")
            summary = f"🎡 {self.states.get(f'{PLUGIN_ID}.state.wheel.LastResult', '')}"
        elif event_key == "rewardRedeemed":
            name = self.states.get(f"{PLUGIN_ID}.state.reward.LastUser", "")
            summary = f"🎁 {self.states.get(f'{PLUGIN_ID}.state.reward.LastTitle', '')} (-{self.states.get(f'{PLUGIN_ID}.state.reward.LastCost', '0')} pts)"
        elif event_key == "welcomeTriggered":
            name = self.states.get(f"{PLUGIN_ID}.state.automation.LastWelcomeUser", "")
            summary = "👋 Welcome triggered"

        return {
            "kind": event_key,
            "user": name,
            "summary": summary,
            "time": timestamp,
        }

    @staticmethod
    def _push_queue(q: queue.Queue, item: Dict[str, Any]) -> None:
        try:
            q.put_nowait(item)
        except queue.Full:
            try:
                q.get_nowait()
                q.put_nowait(item)
            except queue.Empty:
                pass

    def register_connection(self, connection: socket.socket) -> None:
        with self._lock:
            if self._closed:
                try:
                    connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            else:
                self._connections.add(connection)

    def unregister_connection(self, connection: socket.socket) -> None:
        with self._lock:
            self._connections.discard(connection)

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=200)
        with self._lock:
            if self._closed:
                q.put_nowait(None)
            else:
                self._subscribers.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            if q in self._subscribers:
                self._subscribers.remove(q)

    def close(self) -> None:
        """Wake and detach every SSE subscriber before the HTTP socket closes."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            subscribers = list(self._subscribers)
            connections = list(self._connections)
            self._subscribers.clear()
            self._connections.clear()
        for q in subscribers:
            try:
                q.put_nowait(None)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(None)
                except (queue.Empty, queue.Full):
                    pass
        for connection in connections:
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def clear_events(self) -> None:
        with self._lock:
            self.recent_events.clear()

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            states_copy = dict(self.states)
            events_copy = list(self.recent_events)

        messages = []
        for idx in range(1, 6):
            username = states_copy.get(f"{PLUGIN_ID}.state.message_{idx}.Username", "")
            text = states_copy.get(f"{PLUGIN_ID}.state.message_{idx}.Message", "")
            if username or text:
                messages.append({
                    "slot": idx,
                    "username": username,
                    "userId": states_copy.get(f"{PLUGIN_ID}.state.message_{idx}.UserID", ""),
                    "message": text,
                    "followers": states_copy.get(f"{PLUGIN_ID}.state.message_{idx}.Followers", ""),
                    "followerRole": states_copy.get(f"{PLUGIN_ID}.state.message_{idx}.FollowerRole", ""),
                    "avatar": states_copy.get(f"{PLUGIN_ID}.state.message_{idx}.Avatar", ""),
                })

        top_viewers = []
        for idx in range(1, 6):
            v_name = states_copy.get(f"{PLUGIN_ID}.state.top_viewer_{idx}.Name", "")
            coins = states_copy.get(f"{PLUGIN_ID}.state.top_viewer_{idx}.CoinsGiven", "")
            if v_name or coins:
                top_viewers.append({
                    "rank": idx,
                    "name": v_name,
                    "userId": states_copy.get(f"{PLUGIN_ID}.state.top_viewer_{idx}.UserID", ""),
                    "coinsGiven": coins,
                })

        goals_cfg = getattr(self.client, "goals", {"Diamonds": 1000, "Followers": 5000, "Likes": 10000})
        cur_diamonds = getattr(self.client, "total_diamonds", 0)
        cur_followers = getattr(self.client, "current_followers", 0)
        cur_likes = getattr(self.client, "current_likes", 0)

        def _goal_entry(gtype: str, current_val: int) -> Dict[str, Any]:
            target_val = max(1, int(goals_cfg.get(gtype, 1000) or 1000))
            progress_val = min(100, int((max(0, current_val) / target_val) * 100))
            return {"current": current_val, "target": target_val, "progress": progress_val}

        leaderboard = (
            self.client.get_leaderboard()
            if hasattr(self.client, "get_leaderboard")
            else {"topGifters": [], "topChatters": []}
        )

        return {
            "instanceId": self.instance_id,
            "status": states_copy.get(f"{PLUGIN_ID}.state.plugin_status", "Disconnected"),
            "username": self.client.Username or "",
            "isAlive": bool(self.client.isalive),
            "sessionActive": bool(getattr(self.client, "_session_active", False)),
            "lastError": getattr(self.client, "last_error", ""),
            "metrics": {
                "viewers": states_copy.get(f"{PLUGIN_ID}.state.viewer_count", "0") or "0",
                "likes": states_copy.get(f"{PLUGIN_ID}.state.like_count", "0") or "0",
                "followers": states_copy.get(f"{PLUGIN_ID}.state.follower_count", "0") or "0",
                "shareUrl": states_copy.get(f"{PLUGIN_ID}.state.ShareURL", ""),
                "totalDiamonds": states_copy.get(f"{PLUGIN_ID}.state.session.TotalDiamonds", "0") or "0",
                "commentsPerMin": states_copy.get(f"{PLUGIN_ID}.state.session.CommentsPerMin", "0") or "0",
                "likesPerMin": states_copy.get(f"{PLUGIN_ID}.state.session.LikesPerMin", "0") or "0",
                "streamUptimeFormatted": states_copy.get(f"{PLUGIN_ID}.state.streamUptimeFormatted", "00:00:00"),
                "peakViewers": states_copy.get(f"{PLUGIN_ID}.state.streamPeakViewers", "0"),
            },
            "goals": {
                "diamonds": _goal_entry("Diamonds", cur_diamonds),
                "followers": _goal_entry("Followers", cur_followers),
                "likes": _goal_entry("Likes", cur_likes),
            },
            "leaderboard": leaderboard,
            "poll": self.client.get_poll_state() if hasattr(self.client, "get_poll_state") else {},
            "giveaway": self.client.get_giveaway_state() if hasattr(self.client, "get_giveaway_state") else {},
            "moderation": self.client.get_moderation_state() if hasattr(self.client, "get_moderation_state") else {},
            "obs": self.client.obs.status() if hasattr(self.client, "obs") else {},
            "loyalty": self.client.get_loyalty_state() if hasattr(self.client, "get_loyalty_state") else {"top": [], "totalUsers": 0},
            "giftRules": self.client.get_gift_rules() if hasattr(self.client, "get_gift_rules") else [],
            "giftAlert": getattr(self.client, "last_gift_alert", {}),
            "pinned": self.client.get_pinned_state() if hasattr(self.client, "get_pinned_state") else {"active": False},
            "commands": self.client.get_custom_commands() if hasattr(self.client, "get_custom_commands") else [],
            "timers": self.client.get_timers() if hasattr(self.client, "get_timers") else [],
            "customAlert": getattr(self.client, "last_custom_alert", {}),
            "fxTrigger": getattr(self.client, "last_fx", {}),
            "analytics": self.client.get_analytics_state() if hasattr(self.client, "get_analytics_state") else {"peakViewers": 0, "totalMessages": 0, "series": [], "history": []},
            "wheel": self.client.get_wheel_state() if hasattr(self.client, "get_wheel_state") else {"seq": 0, "items": [], "winnerIndex": 0, "winnerLabel": ""},
            "rewards": self.client.get_rewards_state() if hasattr(self.client, "get_rewards_state") else {"items": [], "redemptions": []},
            "automation": self.client.get_automation_state() if hasattr(self.client, "get_automation_state") else {"slowModeSec": 0, "welcomeEnabled": False, "discordConfigured": False, "webhookStatus": "Not Configured"},
            "messages": messages,
            "topViewers": top_viewers,
            "events": events_copy,
            "states": states_copy,
        }


def run_demo_burst(client: plugin_main.TikTok_Client) -> None:
    """Emit realistic sample TikTok Live events through TikTok_Client handlers."""

    def _user(name: str, uid: int, followers: int, role: int = 1):
        return types.SimpleNamespace(
            nickname=name,
            user_id=uid,
            info=types.SimpleNamespace(followers=followers, follow_role=role),
            avatar=types.SimpleNamespace(urls=[]),
        )

    async def _emit():
        client.set_status("Demo Mode")
        sample_users = [
            _user("AyseLive", 1001, 1420, 2),
            _user("MertGaming", 1002, 580, 1),
            _user("ZeynepTR", 1003, 9300, 1),
            _user("KaanTech", 1004, 310, 0),
        ]
        u = random.choice(sample_users)
        sample_comments = [
            "Yayin harika gidiyor!",
            "Selamlar herkese 👋",
            "!tts TouchPortal baglantisi cok akici!",
            "!sahne oyun sahnesine gecelim",
            "Hediyeler geliyor 🚀",
        ]
        if getattr(client, "poll_active", False):
            sample_comments.extend(["!1", "!2", "!1"])
        if getattr(client, "giveaway_active", False) and getattr(client, "giveaway_keyword", ""):
            sample_comments.extend([client.giveaway_keyword, client.giveaway_keyword])
        await client.on_join(
            types.SimpleNamespace(
                user=u,
                through_share=random.choice([True, False]),
                total_viewers=random.randint(85, 240),
            )
        )
        await client.on_comment(
            types.SimpleNamespace(user=u, comment=random.choice(sample_comments))
        )
        await client.on_like(
            types.SimpleNamespace(
                user=random.choice(sample_users),
                likes=random.randint(3, 15),
                total_likes=random.randint(1200, 9800),
            )
        )
        await client.on_follow(
            types.SimpleNamespace(
                user=random.choice(sample_users),
                total_followers=random.randint(4500, 4900),
            )
        )
        await client.on_gift(
            types.SimpleNamespace(
                user=random.choice(sample_users),
                gift=types.SimpleNamespace(
                    id=5655,
                    count=random.choice([1, 5, 10]),
                    repeat_end=1,
                    info=types.SimpleNamespace(
                        type=1,
                        name=random.choice(["Rose", "GG", "Lion"]),
                        diamond_count=random.choice([1, 5, 100]),
                    ),
                ),
            )
        )
        await client.on_viewercountUpdate(
            types.SimpleNamespace(
                viewer_count=random.randint(90, 260),
                top_viewers=[
                    types.SimpleNamespace(user=sample_users[2], coins_given=1450),
                    types.SimpleNamespace(user=sample_users[0], coins_given=620),
                    types.SimpleNamespace(user=sample_users[1], coins_given=210),
                ],
            )
        )

    with client.demo_event_context():
        asyncio.run(_emit())


def _load_catalog_safe(docs_dir: str) -> Dict[str, Any]:
    for candidate_entry in (
        os.path.join(os.getcwd(), "entry.tp"),
        os.path.join(ROOT_DIR, "entry.tp"),
    ):
        if os.path.isfile(candidate_entry):
            try:
                return build_catalog(candidate_entry)
            except Exception:
                pass
    catalog_json = os.path.join(docs_dir, "data", "plugin-catalog.json")
    if os.path.isfile(catalog_json):
        with open(catalog_json, "r", encoding="utf-8") as f:
            return json.load(f)
    return {"plugin": {}, "settings": [], "categories": [], "stats": {}}


def create_handler(
    store: DashboardStore,
    docs_dir: str = DOCS_DIR,
    auth_token: str = "",
    trusted_proxies: Optional[Iterable[str]] = None,
):
    catalog_cache = _load_catalog_safe(docs_dir)
    expected_token = (auth_token or os.environ.get("TIKTOK_DASHBOARD_TOKEN", "")).strip()
    if trusted_proxies is None:
        trusted_proxies = os.environ.get("TIKTOK_DASHBOARD_TRUSTED_PROXIES", "")
    trusted_proxy_networks = parse_trusted_proxies(trusted_proxies)
    auth_limiter = AuthRateLimiter(
        max_failures=AUTH_MAX_FAILURES,
        window_seconds=AUTH_WINDOW_SECONDS,
    )

    class DashboardHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def setup(self) -> None:
            super().setup()
            store.register_connection(self.connection)

        def finish(self) -> None:
            try:
                super().finish()
            finally:
                store.unregister_connection(self.connection)

        def log_message(self, format: str, *args: Any) -> None:
            plugin_main.g_log.debug("WebServer: " + (format % args))

        def _send_cors_headers(self) -> None:
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, X-API-Token, Authorization")

        def _provided_token(self) -> str:
            hdr = (self.headers.get("X-API-Token") or "").strip()
            if not hdr:
                auth_hdr = (self.headers.get("Authorization") or "").strip()
                if auth_hdr.lower().startswith("bearer "):
                    hdr = auth_hdr[7:].strip()
            return hdr

        def _send_auth_error(self, message: str, retry_after: float = 0.0) -> None:
            if retry_after <= 0:
                self._send_json({"ok": False, "error": message}, HTTPStatus.UNAUTHORIZED)
                return
            retry_seconds = max(1, math.ceil(retry_after))
            self._send_json(
                {
                    "ok": False,
                    "error": "Too many failed authentication attempts; try again later",
                    "retryAfter": retry_seconds,
                },
                HTTPStatus.TOO_MANY_REQUESTS,
                {"Retry-After": str(retry_seconds)},
            )

        def _authorize(
            self,
            provided: Optional[str] = None,
            unauthorized_message: str = "Unauthorized (missing or invalid X-API-Token)",
        ) -> bool:
            if not expected_token:
                return True
            # Forwarded headers are opt-in and accepted only from explicitly
            # trusted socket peers; direct clients cannot spoof their budget.
            # Repeated field lines have the same list semantics as one
            # comma-separated field, so preserve all of them in wire order.
            forwarded_values = self.headers.get_all("X-Forwarded-For", [])
            forwarded_for = ", ".join(forwarded_values) if forwarded_values else None
            client_key = _resolve_client_ip(
                str(self.client_address[0]),
                forwarded_for,
                trusted_proxy_networks,
            )
            retry_after = auth_limiter.retry_after(client_key)
            if retry_after > 0:
                self._send_auth_error("Too many failed authentication attempts", retry_after)
                return False

            token = self._provided_token() if provided is None else str(provided).strip()
            if token and _tokens_equal(token, expected_token):
                auth_limiter.reset(client_key)
                return True

            # Missing credentials receive 401 but do not consume the budget;
            # this avoids locking out a user merely refreshing the login page.
            retry_after = auth_limiter.record_failure(client_key) if token else 0.0
            self._send_auth_error(unauthorized_message, retry_after)
            return False

        def _send_json(
            self,
            data: Any,
            status: int = HTTPStatus.OK,
            extra_headers: Optional[Dict[str, str]] = None,
        ) -> None:
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self._send_cors_headers()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for name, value in (extra_headers or {}).items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        def _read_json_body(self) -> Dict[str, Any]:
            try:
                length = int(self.headers.get("Content-Length", "0") or 0)
            except ValueError as exc:
                raise RequestBodyError("Invalid Content-Length") from exc
            if length < 0:
                raise RequestBodyError("Invalid Content-Length")
            if length > MAX_JSON_BODY_BYTES:
                # Drain the declared body before answering.  Otherwise a client
                # still writing a large restore can see a broken pipe instead of
                # the useful 413 JSON response.
                remaining = length
                while remaining > 0:
                    chunk = self.rfile.read(min(65536, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                self.close_connection = True
                raise RequestBodyError("JSON body is too large (maximum 16 MiB)", HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
            if length == 0:
                return {}
            raw = self.rfile.read(length)
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise RequestBodyError("Request body must be valid JSON") from exc
            if not isinstance(parsed, dict):
                raise RequestBodyError("Request body must be a JSON object")
            return parsed

        def do_OPTIONS(self) -> None:
            self.send_response(HTTPStatus.NO_CONTENT)
            self._send_cors_headers()
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self) -> None:
            path = urlparse(self.path).path

            if path == "/api/health":
                self._send_json({"ok": True, "mode": "live-server", "authRequired": bool(expected_token)})
                return
            if path in {
                "/api/status",
                "/api/export.json",
                "/api/export.csv",
                "/api/sessions.csv",
                "/api/backup.json",
                "/api/events",
            } and not self._authorize():
                return
            if path == "/api/catalog":
                self._send_json(catalog_cache)
                return
            if path == "/api/status":
                self._send_json(store.snapshot())
                return
            if path == "/api/export.json":
                snap = store.snapshot()
                body = json.dumps(snap, indent=2, ensure_ascii=False).encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self._send_cors_headers()
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Disposition", 'attachment; filename="tiktok-live-events.json"')
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if path == "/api/export.csv":
                snap = store.snapshot()
                buf = io.StringIO()
                writer = csv.writer(buf)
                writer.writerow(["time", "kind", "user", "summary"])
                for ev in snap.get("events", []):
                    writer.writerow([ev.get("time", ""), ev.get("kind", ""), ev.get("user", ""), ev.get("summary", "")])
                body = buf.getvalue().encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self._send_cors_headers()
                self.send_header("Content-Type", "text/csv; charset=utf-8")
                self.send_header("Content-Disposition", 'attachment; filename="tiktok-live-events.csv"')
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if path == "/api/sessions.csv":
                snap = store.snapshot()
                buf = io.StringIO()
                writer = csv.writer(buf)
                writer.writerow(["session_id", "channel", "started_at", "ended_at", "peak_viewers", "total_diamonds", "total_likes", "total_messages"])
                for s in snap.get("analytics", {}).get("history", []):
                    writer.writerow([
                        s.get("id", ""),
                        s.get("channel", ""),
                        s.get("startedAt", ""),
                        s.get("endedAt", ""),
                        s.get("peakViewers", 0),
                        s.get("totalDiamonds", 0),
                        s.get("totalLikes", 0),
                        s.get("totalMessages", 0),
                    ])
                body = buf.getvalue().encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self._send_cors_headers()
                self.send_header("Content-Type", "text/csv; charset=utf-8")
                self.send_header("Content-Disposition", 'attachment; filename="tiktok-sessions-history.csv"')
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if path == "/api/backup.json":
                # Authorization was checked with the other protected GET routes.
                backup = store.client.export_config_backup() if hasattr(store.client, "export_config_backup") else {}
                body = json.dumps(backup, indent=2, ensure_ascii=False).encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self._send_cors_headers()
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Disposition", 'attachment; filename="tiktok-live-backup.json"')
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if path == "/api/events":
                self._handle_sse()
                return

            self._serve_static(path)

        def do_POST(self) -> None:
            try:
                self._do_POST()
            except RequestBodyError as exc:
                self._send_json({"ok": False, "error": str(exc)}, exc.status)
            except (TypeError, ValueError) as exc:
                # Bad numeric fields are client errors, not a dropped HTTP
                # connection.  Keep the message useful for form validation.
                self._send_json({"ok": False, "error": f"Invalid value: {exc}"}, HTTPStatus.BAD_REQUEST)
            except (BrokenPipeError, ConnectionResetError):
                return
            except Exception as exc:
                plugin_main.g_log.error(f"Web POST {self.path} failed: {exc}")
                try:
                    self._send_json({"ok": False, "error": "Internal server error"}, HTTPStatus.INTERNAL_SERVER_ERROR)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        def _do_POST(self) -> None:
            path = urlparse(self.path).path
            body = self._read_json_body()

            if path == "/api/auth":
                raw_token = body.get("token")
                if raw_token is None or raw_token == "":
                    raw_token = self.headers.get("X-API-Token")
                provided = "" if raw_token is None else str(raw_token).strip()
                if self._authorize(provided, "Invalid API token"):
                    self._send_json({"ok": True, "authRequired": bool(expected_token)})
                return

            if not self._authorize():
                return

            if path == "/api/connect":
                username = str(body.get("username") or "").strip()
                if not username:
                    self._send_json({"ok": False, "error": "Username is required"}, HTTPStatus.BAD_REQUEST)
                    return
                channel_changed = store.client.Username != username
                if store.client.isalive:
                    store.client.stop_TikTok_Thread()
                if channel_changed:
                    store.clear_events()
                    store.client.clear_session_states()
                store.client.Username = username
                store.client.start_thread()
                self._send_json({"ok": True, "snapshot": store.snapshot()})
                return

            if path == "/api/disconnect":
                store.client.stop_TikTok_Thread()
                self._send_json({"ok": True, "snapshot": store.snapshot()})
                return

            if path == "/api/demo":
                run_demo_burst(store.client)
                self._send_json({"ok": True, "snapshot": store.snapshot()})
                return

            if path == "/api/clear":
                store.clear_events()
                store.client.clear_session_states()
                self._send_json({"ok": True, "snapshot": store.snapshot()})
                return

            if path == "/api/goals":
                updated = False
                for g_key, g_name in (("diamonds", "Diamonds"), ("followers", "Followers"), ("likes", "Likes")):
                    if g_key in body:
                        try:
                            store.client.set_goal(g_name, int(body[g_key]))
                            updated = True
                        except (TypeError, ValueError):
                            pass
                if not updated:
                    self._send_json({"ok": False, "error": "Provide diamonds, followers, or likes target"}, HTTPStatus.BAD_REQUEST)
                    return
                self._send_json({"ok": True, "snapshot": store.snapshot()})
                return

            if path == "/api/poll":
                action = str(body.get("action") or "").strip().lower()
                if action == "start":
                    store.client.start_poll(
                        str(body.get("question") or "Next?"),
                        str(body.get("option1") or "Option 1"),
                        str(body.get("option2") or "Option 2"),
                    )
                elif action == "stop":
                    store.client.stop_poll()
                else:
                    self._send_json({"ok": False, "error": "action must be start or stop"}, HTTPStatus.BAD_REQUEST)
                    return
                self._send_json({"ok": True, "snapshot": store.snapshot()})
                return

            if path == "/api/giveaway":
                action = str(body.get("action") or "").strip().lower()
                if action == "start":
                    store.client.start_giveaway(str(body.get("keyword") or "!katil"))
                elif action == "draw":
                    winner = store.client.draw_giveaway_winner()
                    if winner is None:
                        self._send_json({"ok": False, "error": "No giveaway entries yet"}, HTTPStatus.BAD_REQUEST)
                        return
                elif action == "stop":
                    store.client.stop_giveaway()
                else:
                    self._send_json({"ok": False, "error": "action must be start, draw, or stop"}, HTTPStatus.BAD_REQUEST)
                    return
                self._send_json({"ok": True, "snapshot": store.snapshot()})
                return

            if path == "/api/moderation":
                raw_words = body.get("blockedWords")
                if isinstance(raw_words, str):
                    words = [w.strip() for w in raw_words.split(",") if w.strip()]
                elif isinstance(raw_words, list):
                    words = [str(w).strip() for w in raw_words if str(w).strip()]
                else:
                    words = store.client.blocked_words
                block_links = bool(body.get("blockLinks", store.client.block_links))
                store.client.set_moderation(words, block_links)
                self._send_json({"ok": True, "snapshot": store.snapshot()})
                return

            if path == "/api/obs":
                action = str(body.get("action") or "").strip().lower()
                if action == "connect":
                    store.client.obs.connect(body.get("url"), body.get("password"))
                elif action == "disconnect":
                    store.client.obs.disconnect()
                elif action == "rules":
                    store.client.obs.update_rules(body.get("rules") or body)
                elif action == "switchscene":
                    store.client.obs.switch_scene(str(body.get("sceneName") or ""))
                elif action == "togglesource":
                    store.client.obs.toggle_source(
                        str(body.get("sceneName") or ""),
                        str(body.get("sourceName") or ""),
                        bool(body.get("enabled", True)),
                        int(body.get("duration") or 0),
                    )
                else:
                    self._send_json({"ok": False, "error": "Unknown OBS action"}, HTTPStatus.BAD_REQUEST)
                    return
                self._send_json({"ok": True, "snapshot": store.snapshot()})
                return

            if path == "/api/loyalty":
                action = str(body.get("action") or "").strip().lower()
                if action == "add":
                    user = str(body.get("user") or "").strip()
                    try:
                        pts = int(body.get("points") or 0)
                    except (TypeError, ValueError):
                        pts = 0
                    if not user or pts <= 0:
                        self._send_json({"ok": False, "error": "Valid user and positive points required"}, HTTPStatus.BAD_REQUEST)
                        return
                    store.client.add_loyalty_points(user, pts)
                elif action == "reset":
                    store.client.reset_loyalty_points()
                else:
                    self._send_json({"ok": False, "error": "action must be add or reset"}, HTTPStatus.BAD_REQUEST)
                    return
                self._send_json({"ok": True, "snapshot": store.snapshot()})
                return

            if path == "/api/gift-rules":
                action = str(body.get("action") or "").strip().lower()
                if action == "save":
                    rule_data = body.get("rule") or body
                    store.client.save_gift_rule(rule_data)
                elif action == "delete":
                    rid = str(body.get("id") or "").strip()
                    if not rid:
                        self._send_json({"ok": False, "error": "Rule id required"}, HTTPStatus.BAD_REQUEST)
                        return
                    store.client.delete_gift_rule(rid)
                elif action == "test":
                    rid = str(body.get("id") or "").strip()
                    if not store.client.test_gift_rule(rid):
                        self._send_json({"ok": False, "error": "Rule not found"}, HTTPStatus.BAD_REQUEST)
                        return
                else:
                    self._send_json({"ok": False, "error": "action must be save, delete, or test"}, HTTPStatus.BAD_REQUEST)
                    return
                self._send_json({"ok": True, "snapshot": store.snapshot()})
                return

            if path == "/api/pin":
                action = str(body.get("action") or "pin").strip().lower()
                if action == "unpin":
                    store.client.unpin_message()
                elif action == "pin_latest":
                    if not store.client.pin_latest_message():
                        self._send_json({"ok": False, "error": "No messages to pin"}, HTTPStatus.BAD_REQUEST)
                        return
                elif action == "pin":
                    text = str(body.get("text") or "").strip()
                    if not text:
                        self._send_json({"ok": False, "error": "text is required"}, HTTPStatus.BAD_REQUEST)
                        return
                    store.client.pin_message(
                        str(body.get("user") or "İzleyici"),
                        text,
                        str(body.get("kind") or "comment"),
                        str(body.get("avatar") or ""),
                    )
                else:
                    self._send_json({"ok": False, "error": "action must be pin, pin_latest, or unpin"}, HTTPStatus.BAD_REQUEST)
                    return
                self._send_json({"ok": True, "snapshot": store.snapshot()})
                return

            if path == "/api/commands":
                action = str(body.get("action") or "save").strip().lower()
                if action == "save":
                    cmd = str(body.get("command") or "").strip().lstrip("!")
                    resp = str(body.get("response") or "").strip()
                    if not cmd or not resp:
                        self._send_json({"ok": False, "error": "command and response are required"}, HTTPStatus.BAD_REQUEST)
                        return
                    raw_cooldown = body.get("cooldown", 5)
                    cd = 5 if raw_cooldown in (None, "") else int(raw_cooldown)
                    if cd < 0:
                        raise ValueError("cooldown must be >= 0")
                    store.client.save_custom_command(cmd, resp, cd, bool(body.get("showOverlay", True)))
                elif action == "delete":
                    cmd = str(body.get("command") or "").strip().lstrip("!")
                    if not cmd:
                        self._send_json({"ok": False, "error": "command is required"}, HTTPStatus.BAD_REQUEST)
                        return
                    store.client.delete_custom_command(cmd)
                else:
                    self._send_json({"ok": False, "error": "action must be save or delete"}, HTTPStatus.BAD_REQUEST)
                    return
                self._send_json({"ok": True, "snapshot": store.snapshot()})
                return

            if path == "/api/timers":
                action = str(body.get("action") or "save").strip().lower()
                if action == "save":
                    timer_data = body.get("timer") or body
                    if not str(timer_data.get("message") or "").strip():
                        self._send_json({"ok": False, "error": "message is required"}, HTTPStatus.BAD_REQUEST)
                        return
                    store.client.save_timer(timer_data)
                elif action == "delete":
                    tid = str(body.get("id") or "").strip()
                    if not tid:
                        self._send_json({"ok": False, "error": "id is required"}, HTTPStatus.BAD_REQUEST)
                        return
                    store.client.delete_timer(tid)
                elif action == "trigger":
                    tid = str(body.get("id") or "").strip()
                    if tid:
                        if not store.client.trigger_timer(tid):
                            self._send_json({"ok": False, "error": "timer not found"}, HTTPStatus.BAD_REQUEST)
                            return
                    else:
                        msg = str(body.get("message") or "").strip()
                        if not msg:
                            self._send_json({"ok": False, "error": "id or message required"}, HTTPStatus.BAD_REQUEST)
                            return
                        store.client.send_announcement(str(body.get("title") or "Duyuru"), msg, "timer")
                else:
                    self._send_json({"ok": False, "error": "action must be save, delete, or trigger"}, HTTPStatus.BAD_REQUEST)
                    return
                self._send_json({"ok": True, "snapshot": store.snapshot()})
                return

            if path == "/api/sessions":
                action = str(body.get("action") or "save").strip().lower()
                if action == "save":
                    try:
                        store.client.save_current_session(require_active=True)
                    except ValueError as exc:
                        self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.CONFLICT)
                        return
                elif action == "delete":
                    sid = str(body.get("id") or "").strip()
                    if sid:
                        store.client.db.delete_session(sid)
                elif action == "clear":
                    store.client.db.clear_sessions()
                else:
                    self._send_json({"ok": False, "error": "action must be save, delete, or clear"}, HTTPStatus.BAD_REQUEST)
                    return
                self._send_json({"ok": True, "snapshot": store.snapshot()})
                return

            if path == "/api/fx":
                kind = str(body.get("kind") or "confetti").strip()
                store.client.trigger_fx(kind)
                self._send_json({"ok": True, "snapshot": store.snapshot()})
                return

            if path == "/api/wheel":
                action = str(body.get("action") or "spin").strip().lower()
                if action == "set_items":
                    raw_items = body.get("items")
                    if isinstance(raw_items, str):
                        items = [x.strip() for x in raw_items.split(",") if x.strip()]
                    elif isinstance(raw_items, list):
                        items = [str(x).strip() for x in raw_items if str(x).strip()]
                    else:
                        items = []
                    if len(items) < 2:
                        self._send_json({"ok": False, "error": "At least 2 wheel items required"}, HTTPStatus.BAD_REQUEST)
                        return
                    store.client.set_wheel_items(items)
                elif action == "spin":
                    who = str(body.get("triggeredBy") or "Dashboard").strip()
                    store.client.spin_wheel(who)
                else:
                    self._send_json({"ok": False, "error": "action must be set_items or spin"}, HTTPStatus.BAD_REQUEST)
                    return
                self._send_json({"ok": True, "snapshot": store.snapshot()})
                return

            if path == "/api/rewards":
                action = str(body.get("action") or "save").strip().lower()
                if action == "save":
                    reward_data = body.get("reward") or body
                    if not str(reward_data.get("title") or "").strip():
                        self._send_json({"ok": False, "error": "title is required"}, HTTPStatus.BAD_REQUEST)
                        return
                    store.client.save_reward(reward_data)
                elif action == "delete":
                    rid = str(body.get("id") or "").strip()
                    if not rid:
                        self._send_json({"ok": False, "error": "id required"}, HTTPStatus.BAD_REQUEST)
                        return
                    store.client.delete_reward(rid)
                elif action == "redeem":
                    user = str(body.get("user") or "").strip()
                    query = str(body.get("reward") or body.get("id") or "").strip()
                    if not user or not query:
                        self._send_json({"ok": False, "error": "user and reward required"}, HTTPStatus.BAD_REQUEST)
                        return
                    res = store.client.redeem_reward(user, user, query)
                    if not res:
                        self._send_json({"ok": False, "error": "Insufficient points or reward not found"}, HTTPStatus.BAD_REQUEST)
                        return
                elif action == "resolve":
                    red_id = str(body.get("id") or "").strip()
                    status = str(body.get("status") or "done").strip()
                    if not red_id:
                        self._send_json({"ok": False, "error": "id required"}, HTTPStatus.BAD_REQUEST)
                        return
                    try:
                        resolved = store.client.resolve_redemption(red_id, status)
                    except LoyaltyAccountMissingError as exc:
                        # Preserve the pending request; restoring the loyalty
                        # account is required before its refund can be applied.
                        self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.CONFLICT)
                        return
                    if not resolved:
                        self._send_json({
                            "ok": False,
                            "error": "redemption not found or status transition not allowed",
                        }, HTTPStatus.BAD_REQUEST)
                        return
                elif action == "clear_redemptions":
                    try:
                        store.client.clear_redemptions()
                    except LoyaltyAccountMissingError as exc:
                        # A paid pending row without its loyalty account cannot be
                        # refunded safely. Preserve the queue and report a state conflict.
                        self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.CONFLICT)
                        return
                else:
                    self._send_json({"ok": False, "error": "invalid rewards action"}, HTTPStatus.BAD_REQUEST)
                    return
                self._send_json({"ok": True, "snapshot": store.snapshot()})
                return

            if path == "/api/automation":
                action = str(body.get("action") or "save").strip().lower()
                if action == "save":
                    store.client.set_automation_config(body)
                elif action == "test_webhook":
                    msg = str(body.get("message") or "TikTok Live TouchPortal test bildirimi! 🚀").strip()
                    if body.get("discordWebhookUrl"):
                        store.client.set_automation_config({"discordWebhookUrl": body.get("discordWebhookUrl")})
                    if not store.client.send_discord_webhook(msg, title="🧪 Test Bildirimi", blocking=True):
                        self._send_json({"ok": False, "error": f"Webhook failed ({store.client.webhook_status})"}, HTTPStatus.BAD_REQUEST)
                        return
                else:
                    self._send_json({"ok": False, "error": "action must be save or test_webhook"}, HTTPStatus.BAD_REQUEST)
                    return
                self._send_json({"ok": True, "snapshot": store.snapshot()})
                return

            if path == "/api/restore":
                payload = body.get("backup") if isinstance(body.get("backup"), dict) else body
                counts = store.client.import_config_backup(payload)
                self._send_json({"ok": True, "counts": counts, "snapshot": store.snapshot()})
                return

            self._send_json({"ok": False, "error": "Not found"}, HTTPStatus.NOT_FOUND)

        def _handle_sse(self) -> None:
            self.send_response(HTTPStatus.OK)
            self._send_cors_headers()
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()

            q = store.subscribe()
            try:
                init_payload = json.dumps({"type": "snapshot", "snapshot": store.snapshot()}, ensure_ascii=False)
                self.wfile.write(f"data: {init_payload}\n\n".encode("utf-8"))
                self.wfile.flush()

                while True:
                    try:
                        item = q.get(timeout=15)
                        if item is None:
                            break
                        msg = json.dumps(item, ensure_ascii=False)
                        self.wfile.write(f"data: {msg}\n\n".encode("utf-8"))
                        self.wfile.flush()
                    except queue.Empty:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                store.unsubscribe(q)

        def _serve_static(self, req_path: str) -> None:
            rel = "index.html" if req_path in ("", "/") else unquote(req_path).lstrip("/")
            docs_root = os.path.realpath(docs_dir)

            def contained(path: str) -> bool:
                try:
                    return os.path.commonpath((docs_root, os.path.realpath(path))) == docs_root
                except ValueError:
                    return False

            if "\x00" in rel:
                self.send_error(HTTPStatus.FORBIDDEN)
                return
            norm = os.path.realpath(os.path.join(docs_root, rel))
            if not contained(norm):
                self.send_error(HTTPStatus.FORBIDDEN)
                return

            if os.path.isdir(norm):
                norm = os.path.realpath(os.path.join(norm, "index.html"))
                if not contained(norm):
                    self.send_error(HTTPStatus.FORBIDDEN)
                    return

            if not os.path.isfile(norm):
                # Allow serving root TikTokLive.png as fallback
                root_asset = os.path.normpath(os.path.join(ROOT_DIR, rel))
                if rel == "TikTokLive.png" and os.path.isfile(root_asset):
                    norm = root_asset
                else:
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return

            ctype, _ = mimetypes.guess_type(norm)
            with open(norm, "rb") as f:
                content = f.read()

            self.send_response(HTTPStatus.OK)
            self._send_cors_headers()
            self.send_header("Content-Type", ctype or "application/octet-stream")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

    return DashboardHandler


class DashboardHTTPServer(ThreadingHTTPServer):
    """HTTP server which retires persistent connections with its store."""

    def __init__(self, server_address, handler_cls, store: DashboardStore) -> None:
        self.dashboard_store = store
        if ":" in server_address[0]:
            # Select the family before TCPServer creates and binds the socket.
            self.address_family = socket.AF_INET6
        super().__init__(server_address, handler_cls)

    def server_close(self) -> None:
        self.dashboard_store.close()
        super().server_close()


def start_web_server(
    host: str = "0.0.0.0",
    port: int = 8080,
    client: Optional[plugin_main.TikTok_Client] = None,
    auth_token: str = "",
    trusted_proxies: Optional[Iterable[str]] = None,
) -> tuple[ThreadingHTTPServer, DashboardStore]:
    target_client = client or plugin_main.tk
    store = DashboardStore(target_client)
    if store.on_state_update not in plugin_main.STATE_OBSERVERS:
        plugin_main.STATE_OBSERVERS.append(store.on_state_update)

    handler_cls = create_handler(
        store,
        auth_token=auth_token,
        trusted_proxies=trusted_proxies,
    )
    ThreadingHTTPServer.allow_reuse_address = True
    server = DashboardHTTPServer((host, port), handler_cls, store)
    return server, store


def main() -> int:
    parser = ArgumentParser(description="Run the TikTok Live Events web dashboard.")
    parser.add_argument("--host", default="0.0.0.0", help="Bind address (default: 0.0.0.0)")
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("PORT", "8080")),
        help="HTTP port (default: 8080)",
    )
    parser.add_argument("--username", default="", help="Optional TikTok username to auto-connect.")
    parser.add_argument("--auth-token", default="", help="Optional API token protecting POST/backup endpoints.")
    parser.add_argument(
        "--trusted-proxy",
        action="append",
        default=None,
        metavar="IP/CIDR",
        help="Trust forwarding headers only from this proxy; repeat for multiple proxies.",
    )
    opts = parser.parse_args()

    server, _ = start_web_server(
        host=opts.host,
        port=opts.port,
        auth_token=opts.auth_token,
        trusted_proxies=opts.trusted_proxy,
    )
    if opts.username.strip():
        plugin_main.tk.Username = opts.username.strip()
        plugin_main.tk.start_thread()

    print(f"TikTok Live Events Web Dashboard listening on http://{opts.host}:{opts.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        plugin_main.tk.stop_TikTok_Thread()
        server.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

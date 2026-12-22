import asyncio
import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

# Keep module-level plugin state away from the user's real database.
_TEST_ROOT = tempfile.TemporaryDirectory(prefix="tiktok-v7-compat-tests-")
os.environ["TIKTOK_LIVE_DB_PATH"] = os.path.join(_TEST_ROOT.name, "global.db")

import main as plugin_main
import TPPEntry
from tiktok_compat import normalize_comment, normalize_follow, normalize_gift, normalize_like


class TestEventNormalizers(unittest.TestCase):
    def test_v7_fields_are_mapped_without_mutating_source_objects(self):
        user = types.SimpleNamespace(
            id=42,
            nickname="Alice",
            display_id="alice_live",
            sec_uid="secure-id",
            avatar_thumb=types.SimpleNamespace(url_list=["https://img.test/avatar.jpg"]),
            follow_info=types.SimpleNamespace(
                follower_count=99,
                following_count=7,
                follow_status=2,
            ),
        )
        gift = types.SimpleNamespace(id=5655, type=1, name="Rose", diamond_count=1)
        comment = types.SimpleNamespace(user=user, content="Merhaba")
        like = types.SimpleNamespace(user=user, count=7, total=700)
        follow = types.SimpleNamespace(user=user, follow_count=100)
        gift_event = types.SimpleNamespace(
            user=user,
            gift=gift,
            gift_id=5655,
            repeat_count=5,
            repeat_end=1,
        )

        normalized_comment = normalize_comment(comment)
        normalized_like = normalize_like(like)
        normalized_follow = normalize_follow(follow)
        normalized_gift = normalize_gift(gift_event)

        self.assertEqual(normalized_comment.comment, "Merhaba")
        self.assertEqual(normalized_comment.user.user_id, 42)
        self.assertEqual(normalized_comment.user.unique_id, "alice_live")
        self.assertEqual(normalized_comment.user.info.followers, 99)
        self.assertEqual(normalized_comment.user.info.following, 7)
        self.assertEqual(normalized_comment.user.info.follow_role, 2)
        self.assertEqual(
            normalized_comment.user.avatar.urls,
            ["https://img.test/avatar.jpg"],
        )
        self.assertEqual((normalized_like.likes, normalized_like.total_likes), (7, 700))
        self.assertEqual(normalized_follow.total_followers, 100)
        self.assertEqual(normalized_gift.gift.id, 5655)
        self.assertEqual(normalized_gift.gift.count, 5)
        self.assertEqual(normalized_gift.gift.repeat_end, 1)
        self.assertIs(normalized_gift.gift.info, gift)
        self.assertEqual(normalized_gift.gift.info.name, "Rose")

        # Normalization is an adapter, not an in-place upgrade of SDK objects.
        self.assertFalse(hasattr(comment, "comment"))
        self.assertFalse(hasattr(like, "likes"))
        self.assertFalse(hasattr(follow, "total_followers"))
        self.assertFalse(hasattr(gift, "count"))
        self.assertFalse(hasattr(user, "user_id"))

    def test_legacy_v5_shapes_remain_supported(self):
        user = types.SimpleNamespace(
            user_id=7,
            nickname="Legacy",
            unique_id="legacy",
            avatar=types.SimpleNamespace(urls=["https://img.test/legacy.jpg"]),
            info=types.SimpleNamespace(followers=12, following=3, follow_role=1),
        )
        legacy_gift = types.SimpleNamespace(
            id=1,
            count=2,
            repeat_end=1,
            info=types.SimpleNamespace(type=1, name="Rose", diamond_count=1),
        )
        comment = normalize_comment(types.SimpleNamespace(user=user, comment="legacy"))
        like = normalize_like(types.SimpleNamespace(user=user, likes=3, total_likes=30))
        follow = normalize_follow(types.SimpleNamespace(user=user, total_followers=40))
        gift = normalize_gift(types.SimpleNamespace(user=user, gift=legacy_gift))

        self.assertEqual(comment.comment, "legacy")
        self.assertEqual(comment.user.info.followers, 12)
        self.assertEqual(comment.user.avatar.urls, ["https://img.test/legacy.jpg"])
        self.assertEqual((like.likes, like.total_likes), (3, 30))
        self.assertEqual(follow.total_followers, 40)
        self.assertEqual((gift.gift.count, gift.gift.repeat_end), (2, 1))
        self.assertIs(gift.gift.info, legacy_gift.info)


class TestSyntheticV7Handlers(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory(prefix="tiktok-v7-handler-")
        self.addCleanup(self.tmpdir.cleanup)
        self.tp_patch = patch.object(plugin_main, "TPClient", MagicMock())
        self.mock_tp = self.tp_patch.start()
        self.addCleanup(self.tp_patch.stop)
        self.client = plugin_main.TikTok_Client(
            db_path=os.path.join(self.tmpdir.name, "stream.db")
        )
        self.addCleanup(self.client.stop_TikTok_Thread)
        self.avatar_patch = patch.object(
            self.client,
            "_get_image_base64",
            new=AsyncMock(return_value=None),
        )
        self.avatar_patch.start()
        self.addCleanup(self.avatar_patch.stop)
        self.user = types.SimpleNamespace(
            id=42,
            nickname="V7 Viewer",
            display_id="v7_viewer",
            sec_uid="secure-id",
            avatar_thumb=types.SimpleNamespace(url_list=[]),
            follow_info=types.SimpleNamespace(
                follower_count=99,
                following_count=7,
                follow_status=2,
            ),
        )

    def state(self, name):
        return dict(
            (call.args[0], call.args[1])
            for call in self.mock_tp.stateUpdate.call_args_list
        )[f"{TPPEntry.PLUGIN_ID}.state.{name}"]

    async def test_comment_like_and_follow_reach_existing_states(self):
        await self.client.on_comment(
            types.SimpleNamespace(user=self.user, content="hello from v7")
        )
        await self.client.on_like(
            types.SimpleNamespace(user=self.user, count=7, total=700)
        )
        await self.client.on_follow(
            types.SimpleNamespace(user=self.user, follow_count=100)
        )

        self.assertEqual(self.state("newComment.Message"), "hello from v7")
        self.assertEqual(self.state("newComment.Name"), "V7 Viewer")
        self.assertEqual(self.state("newComment.UserID"), "42")
        self.assertEqual(self.state("newComment.Followers"), "99")
        self.assertEqual(self.state("message_1.FollowerRole"), "2")
        self.assertEqual(self.state("newLike.TimesLiked"), "7")
        self.assertEqual(self.state("like_count"), "700")
        self.assertEqual(self.state("follower_count"), "100")

    async def test_v7_gift_repeat_fields_and_direct_metadata(self):
        self.client.big_gift_threshold = 10
        gift = types.SimpleNamespace(id=5655, type=1, name="Rose", diamond_count=2)
        await self.client.on_gift(
            types.SimpleNamespace(
                user=self.user,
                gift=gift,
                gift_id=5655,
                repeat_count=3,
                repeat_end=0,
            )
        )
        self.assertEqual(self.mock_tp.stateUpdate.call_count, 0)

        await self.client.on_gift(
            types.SimpleNamespace(
                user=self.user,
                gift=gift,
                gift_id=5655,
                repeat_count=5,
                repeat_end=1,
            )
        )
        self.assertEqual(self.state("newGift.GiftID"), "5655")
        self.assertEqual(self.state("newGift.GiftName"), "Rose")
        self.assertEqual(self.state("newGift.TotalGifts"), "5")
        self.assertEqual(self.state("newGift.DiamondCount"), "2")
        self.assertEqual(self.state("bigGift.TotalDiamonds"), "10")


class TestRealTikTokLiveV7Objects(unittest.TestCase):
    def test_real_v7_protobuf_events_normalize_in_isolated_process(self):
        v7_path = os.environ.get("TIKTOK_V7_TEST_PATH")
        if not v7_path:
            self.skipTest(
                "Set TIKTOK_V7_TEST_PATH to an isolated TikTokLive 7 install "
                "to run real protobuf compatibility checks"
            )
        if not os.path.isdir(v7_path):
            self.fail(f"TIKTOK_V7_TEST_PATH is not a directory: {v7_path}")

        # -I prevents the repository's pinned v5 environment and user site
        # packages from leaking into this check. Only normalizers are imported;
        # this is deliberately an event compatibility test, not a v7 client test.
        program = r'''
import json
import sys
from importlib.metadata import distribution
sys.path.insert(0, sys.argv[1])
sys.path.insert(0, sys.argv[2])
assert distribution("TikTokLive").version == "7.0.1"
from TikTokLive.events.proto_events import CommentEvent, GiftEvent, LikeEvent
from TikTokLive.events.custom_events import FollowEvent
from TikTokLive.proto.custom_proto import ExtendedGift, ExtendedUser
from TikTokLiveProto.v3.webcast.model.base import ImageModel
from TikTokLiveProto.v3.webcast.model.base.user import FollowInfo
from tiktok_compat import normalize_comment, normalize_follow, normalize_gift, normalize_like
user = ExtendedUser(
    id=42,
    nickname="Alice",
    display_id="alice_live",
    sec_uid="secure-id",
    avatar_thumb=ImageModel(url_list=["https://img.test/avatar.jpg"]),
    follow_info=FollowInfo(follower_count=99, following_count=7, follow_status=2),
)
gift = ExtendedGift(id=5655, type=1, name="Rose", diamond_count=2)
comment = normalize_comment(CommentEvent(user=user, content="hello v7"))
like = normalize_like(LikeEvent(user=user, count=7, total=700))
follow = normalize_follow(FollowEvent(user=user, follow_count=100))
pending = normalize_gift(GiftEvent(user=user, gift=gift, gift_id=5655, repeat_count=3, repeat_end=0))
finished = normalize_gift(GiftEvent(user=user, gift=gift, gift_id=5655, repeat_count=5, repeat_end=1))
result = {
    "comment": comment.comment,
    "user_id": comment.user.user_id,
    "nickname": comment.user.nickname,
    "followers": comment.user.info.followers,
    "follow_role": comment.user.info.follow_role,
    "avatar": comment.user.avatar.urls,
    "likes": like.likes,
    "total_likes": like.total_likes,
    "followers_total": follow.total_followers,
    "pending": [pending.gift.count, pending.gift.repeat_end],
    "finished": [finished.gift.count, finished.gift.repeat_end],
    "gift": [finished.gift.id, finished.gift.info.name, finished.gift.info.diamond_count],
}
assert result == {
    "comment": "hello v7",
    "user_id": 42,
    "nickname": "Alice",
    "followers": 99,
    "follow_role": 2,
    "avatar": ["https://img.test/avatar.jpg"],
    "likes": 7,
    "total_likes": 700,
    "followers_total": 100,
    "pending": [3, 0],
    "finished": [5, 1],
    "gift": [5655, "Rose", 2],
}, result
print(json.dumps(result, sort_keys=True))
'''
        completed = subprocess.run(
            [sys.executable, "-I", "-c", program, v7_path, os.path.dirname(os.path.dirname(__file__))],
            text=True,
            capture_output=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(
            completed.returncode,
            0,
            msg=f"stdout:\n{completed.stdout}\nstderr:\n{completed.stderr}",
        )
        self.assertIn('"comment": "hello v7"', completed.stdout)


if __name__ == "__main__":
    unittest.main()

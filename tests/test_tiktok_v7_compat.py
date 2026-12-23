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
from tiktok_compat import (
    normalize_comment,
    normalize_follow,
    normalize_gift,
    normalize_join,
    normalize_like,
    normalize_mic_battle_start,
    normalize_mic_battle_update,
    normalize_share,
    normalize_viewer_update,
)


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

    def test_v7_social_join_viewer_and_battle_fields_are_mapped(self):
        user = types.SimpleNamespace(
            id=42,
            nickname="Alice",
            display_id="alice_live",
            avatar_thumb=types.SimpleNamespace(url_list=[]),
        )
        share = normalize_share(types.SimpleNamespace(
            user=user,
            share_count=3,
            common=types.SimpleNamespace(
                display_text=types.SimpleNamespace(key="pm_mt_guidance_viewer_7_share")
            ),
        ))
        join = normalize_join(types.SimpleNamespace(
            user=user,
            member_count=88,
            common=types.SimpleNamespace(
                display_text=types.SimpleNamespace(key="pm_mt_join_message_other_viewer")
            ),
        ))
        viewer = normalize_viewer_update(types.SimpleNamespace(
            total=91,
            ranks=[types.SimpleNamespace(score=123, user=user)],
        ))

        self.assertEqual(share.amount, 7)
        self.assertEqual(share.user.user_id, 42)
        self.assertEqual(join.total_viewers, 88)
        self.assertTrue(join.through_share)
        self.assertEqual(viewer.viewer_count, 91)
        self.assertEqual(viewer.top_viewers[0].coins_given, 123)
        self.assertEqual(viewer.top_viewers[0].user.nickname, "Alice")

        def battle_user(user_id, name):
            return types.SimpleNamespace(
                user_id=user_id,
                nick_name=name,
                display_id=name.lower(),
                avatar_thumb=types.SimpleNamespace(url_list=[]),
            )

        start = normalize_mic_battle_start(types.SimpleNamespace(
            action=4,
            anchors_info=[
                types.SimpleNamespace(value=types.SimpleNamespace(user=battle_user(11, "Host A"))),
                types.SimpleNamespace(value=types.SimpleNamespace(user=battle_user(22, "Host B"))),
            ],
        ))
        update = normalize_mic_battle_update(types.SimpleNamespace(
            battle_settings=types.SimpleNamespace(status=1),
            armies=[
                types.SimpleNamespace(
                    key=11,
                    value=types.SimpleNamespace(anchor_id_str="11", hostscore=123),
                ),
                types.SimpleNamespace(
                    key=22,
                    value=types.SimpleNamespace(anchor_id_str="22", hostscore=456),
                ),
            ],
        ))
        finished = normalize_mic_battle_update(types.SimpleNamespace(
            action=5,
            battle_result={11: types.SimpleNamespace(user_id=11, score=50)},
        ))

        self.assertEqual([u.user_id for u in start.battle_users], [11, 22])
        self.assertEqual([u.nickname for u in start.battle_users], ["Host A", "Host B"])
        self.assertEqual(update.battle_status, 1)
        self.assertEqual(
            [(a.host_user_id, a.points) for a in update.battle_armies],
            [("11", 123), ("22", 456)],
        )
        self.assertEqual(finished.battle_status, 2)
        self.assertEqual(
            [(a.host_user_id, a.points) for a in finished.battle_armies],
            [(11, 50)],
        )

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

    def test_legacy_social_viewer_and_battle_shapes_remain_supported(self):
        user = types.SimpleNamespace(
            user_id=7,
            nickname="Legacy",
            avatar=types.SimpleNamespace(urls=[]),
            info=types.SimpleNamespace(followers=12, follow_role=1),
        )
        share = normalize_share(types.SimpleNamespace(user=user, amount=4))
        join = normalize_join(types.SimpleNamespace(
            user=user,
            through_share=True,
            total_viewers=10,
        ))
        viewer = normalize_viewer_update(types.SimpleNamespace(
            viewer_count=10,
            top_viewers=[types.SimpleNamespace(user=user, coins_given=5)],
        ))
        start = normalize_mic_battle_start(types.SimpleNamespace(battle_users=[user]))
        update = normalize_mic_battle_update(types.SimpleNamespace(
            battle_status=2,
            battle_armies=[types.SimpleNamespace(host_user_id=7, points=9)],
        ))

        self.assertEqual(share.amount, 4)
        self.assertTrue(join.through_share)
        self.assertEqual(join.total_viewers, 10)
        self.assertEqual(viewer.viewer_count, 10)
        self.assertEqual(viewer.top_viewers[0].coins_given, 5)
        self.assertEqual(start.battle_users[0].user_id, 7)
        self.assertEqual(update.battle_status, 2)
        self.assertEqual(update.battle_armies[0].host_user_id, 7)
        self.assertEqual(update.battle_armies[0].points, 9)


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

    async def test_v7_share_join_and_viewer_reach_existing_states(self):
        await self.client.on_share(types.SimpleNamespace(user=self.user, share_count=1))
        await self.client.on_share(types.SimpleNamespace(
            user=self.user,
            common=types.SimpleNamespace(
                display_text=types.SimpleNamespace(key="pm_mt_guidance_viewer_7_share")
            ),
        ))
        await self.client.on_join(types.SimpleNamespace(
            user=self.user,
            member_count=88,
            common=types.SimpleNamespace(
                display_text=types.SimpleNamespace(key="pm_mt_join_message_other_viewer")
            ),
        ))
        await self.client.on_viewercountUpdate(types.SimpleNamespace(
            total=91,
            ranks=[types.SimpleNamespace(score=123, user=self.user)],
        ))

        self.assertEqual(self.state("newShare.Name"), "V7 Viewer")
        self.assertEqual(self.state("newMoreShare.Amount"), "7")
        self.assertEqual(self.state("newJoin.Name"), "V7 Viewer")
        self.assertEqual(self.state("newJoin.ThroughShare"), "True")
        self.assertEqual(self.state("viewer_count"), "91")
        self.assertEqual(self.state("top_viewer_1.Name"), "V7 Viewer")
        self.assertEqual(self.state("top_viewer_1.UserID"), "42")
        self.assertEqual(self.state("top_viewer_1.CoinsGiven"), "123")

    async def test_v7_mic_battle_start_update_and_result_fallback(self):
        def anchor(user_id, name):
            return types.SimpleNamespace(
                value=types.SimpleNamespace(
                    user=types.SimpleNamespace(
                        user_id=user_id,
                        nick_name=name,
                        display_id=name.lower(),
                        avatar_thumb=types.SimpleNamespace(url_list=[]),
                    )
                )
            )

        await self.client.on_mic_battle_start(types.SimpleNamespace(
            action=4,
            anchors_info=[anchor(11, "Host A"), anchor(22, "Host B")],
        ))
        self.assertEqual(self.state("micBattle.Status"), "Ongoing")
        self.assertEqual(self.state("micBattle.Users"), "Host A, Host B")
        self.assertEqual(self.state("micBattle.Host1.UserID"), "11")
        self.assertEqual(self.state("micBattle.Host2.UserID"), "22")

        await self.client.on_mic_battle_update(types.SimpleNamespace(
            battle_settings=types.SimpleNamespace(status=1),
            armies=[
                types.SimpleNamespace(
                    key=11,
                    value=types.SimpleNamespace(anchor_id_str="11", hostscore=123),
                ),
                types.SimpleNamespace(
                    key=22,
                    value=types.SimpleNamespace(anchor_id_str="22", hostscore=456),
                ),
            ],
        ))
        self.assertEqual(self.state("micBattle.Host1.Points"), "123")
        self.assertEqual(self.state("micBattle.Host2.Points"), "456")

        await self.client.on_mic_battle_update(types.SimpleNamespace(
            action=5,
            battle_result={11: types.SimpleNamespace(user_id=11, score=50)},
        ))
        self.assertEqual(self.state("micBattle.Status"), "Ended")
        self.assertEqual(self.state("micBattle.Host1.Points"), "50")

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

    def test_real_v7_expanded_events_and_mock_client_lifecycle(self):
        v7_path = os.environ.get("TIKTOK_V7_TEST_PATH")
        if not v7_path:
            self.skipTest("Set TIKTOK_V7_TEST_PATH to run the isolated v7 client probe")
        program = r'''
import asyncio
import sys
sys.path.insert(0, sys.argv[1])
sys.path.insert(0, sys.argv[2])
from TikTokLive import TikTokLiveClient
from TikTokLive.events.proto_events import CommentEvent, JoinEvent, RoomUserSeqEvent, LinkMicBattleEvent
from TikTokLive.events.custom_events import ShareEvent
from TikTokLive.proto.custom_proto import ExtendedUser
from TikTokLiveProto.v3.webcast.shared.message import CommonMessageData
from TikTokLiveProto.v3.webcast.model.message.common import Text
from TikTokLiveProto.v3.webcast.model.message import Contributor
from TikTokLiveProto.v3.webcast.model.base import ImageModel
from TikTokLiveProto.v3.webcast.model.base.user import User
from TikTokLiveProto.v3.webcast.model.live.match import BattleBaseUserInfo, BattleUserInfo
from TikTokLiveProto.v3.webcast.model.message.battle import BattleUserInfoWrapper, UserArmiesWrapper, BattleUserArmies, BattleResult, BattleSetting
from TikTokLiveProto.v3.webcast.im import LinkMicBattleBattleAction
from tiktok_compat import normalize_comment, normalize_share, normalize_join, normalize_viewer_update, normalize_mic_battle_start, normalize_mic_battle_update

user = ExtendedUser(id=42, nickname="Alice", display_id="alice", avatar_thumb=ImageModel(url_list=["https://img/a"]))
share = normalize_share(ShareEvent(user=user, common=CommonMessageData(display_text=Text(key="pm_mt_guidance_viewer_7_share"))))
join = normalize_join(JoinEvent(user=user, member_count=88, common=CommonMessageData(display_text=Text(key="pm_mt_join_message_other_viewer"))))
viewer = normalize_viewer_update(RoomUserSeqEvent(total=91, ranks=[Contributor(score=123, user=User(id=42, nickname="Alice"))]))
assert share.amount == 7
assert join.total_viewers == 88 and join.through_share is True
assert viewer.viewer_count == 91 and viewer.top_viewers[0].coins_given == 123
assert viewer.top_viewers[0].user.user_id == 42

def anchor(uid, name):
    return BattleUserInfoWrapper(key=uid, value=BattleUserInfo(user=BattleBaseUserInfo(user_id=uid, nick_name=name, display_id=name.lower())))

start = normalize_mic_battle_start(LinkMicBattleEvent(action=LinkMicBattleBattleAction.OPEN, anchors_info=[anchor(11, "Host A"), anchor(22, "Host B")]))
update = normalize_mic_battle_update(LinkMicBattleEvent(battle_settings=BattleSetting(status=1), armies=[UserArmiesWrapper(key=11, value=BattleUserArmies(anchor_id_str="11", hostscore=123))]))
finished = normalize_mic_battle_update(LinkMicBattleEvent(action=LinkMicBattleBattleAction.FINISH, battle_result={11: BattleResult(user_id=11, score=50)}))
assert [u.user_id for u in start.battle_users] == [11, 22]
assert [u.nickname for u in start.battle_users] == ["Host A", "Host B"]
assert update.battle_status == 1 and update.battle_armies[0].points == 123
assert finished.battle_status == 2 and finished.battle_armies[0].points == 50
print("REAL_V7_EXPANDED_EVENTS_PASSED")

# No network is used: connect is replaced before run, and dispatch is a local
# pyee emission. This probes constructor/API compatibility, not live access.
client = TikTokLiveClient("@synthetic_user")
assert client.unique_id == "synthetic_user"
loop = client._asyncio_loop
try:
    captured = {}
    async def fake_connect(**kwargs):
        captured.update(kwargs)
        return "mock-task"
    client.connect = fake_connect
    assert client.run(process_connect_events=False, fetch_room_info=True) == "mock-task"
    assert captured["process_connect_events"] is False
    assert captured["fetch_room_info"] is True

    async def dispatch():
        seen = []
        async def handler(event):
            seen.append(normalize_comment(event).comment)
        client.add_listener(CommentEvent, handler)
        client.emit(CommentEvent.get_type(), CommentEvent(user=user, content="mock-dispatch"))
        for _ in range(50):
            if seen:
                break
            await asyncio.sleep(0.01)
        assert seen == ["mock-dispatch"], seen
    loop.run_until_complete(dispatch())
    print("REAL_V7_MOCK_CLIENT_LIFECYCLE_PASSED")
finally:
    if not loop.is_closed():
        loop.run_until_complete(client._web.close())
        loop.close()
'''
        completed = subprocess.run(
            [sys.executable, "-I", "-c", program, v7_path, os.path.dirname(os.path.dirname(__file__))],
            text=True,
            capture_output=True,
            timeout=90,
            check=False,
        )
        self.assertEqual(
            completed.returncode,
            0,
            msg=f"stdout:\n{completed.stdout}\nstderr:\n{completed.stderr}",
        )
        self.assertIn("REAL_V7_EXPANDED_EVENTS_PASSED", completed.stdout)
        self.assertIn("REAL_V7_MOCK_CLIENT_LIFECYCLE_PASSED", completed.stdout)


if __name__ == "__main__":
    unittest.main()

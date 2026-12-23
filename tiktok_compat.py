"""Small, dependency-free event normalizers for TikTokLive API generations.

The plugin's handlers historically consume TikTokLive 5's flattened objects.
TikTokLive 7 moves several values to different fields and exposes protobuf
models directly.  These helpers read attributes without calling ``to_dict()``
or mutating upstream objects, so the same normalization can be tested with
synthetic objects and real v7 protobuf instances in an isolated interpreter.
"""

from types import SimpleNamespace
from typing import Any, Optional


def _first(obj: Any, names: tuple[str, ...], default: Any = None) -> Any:
    if obj is None:
        return default
    for name in names:
        value = getattr(obj, name, None)
        if value is not None:
            return value
    return default


def _normalize_avatar(user: Any) -> SimpleNamespace:
    candidates = [
        getattr(user, name, None)
        for name in ("avatar", "avatar_medium", "avatar_large", "avatar_thumb")
    ]
    for avatar in candidates:
        if avatar is None:
            continue
        urls = _first(avatar, ("urls", "url_list"), []) or []
        if urls:
            return SimpleNamespace(
                urls=list(urls),
                uri=getattr(avatar, "uri", None),
                raw=avatar,
            )
    # Preserve an explicitly supplied but empty v5 avatar container.
    avatar = next((item for item in candidates if item is not None), None)
    return SimpleNamespace(
        urls=list(_first(avatar, ("urls", "url_list"), []) or []),
        uri=getattr(avatar, "uri", None),
        raw=avatar,
    )


def normalize_user(user: Any) -> Optional[SimpleNamespace]:
    """Return the user shape consumed by the existing plugin handlers."""
    if user is None:
        return None
    info = getattr(user, "info", None)
    follow_info = getattr(user, "follow_info", None)

    followers = _first(info, ("followers",), None)
    if followers is None:
        followers = _first(follow_info, ("follower_count", "followers"), "")
    follow_role = _first(info, ("follow_role",), None)
    if follow_role is None:
        follow_role = _first(follow_info, ("follow_status", "follow_role"), "")
    following = _first(info, ("following",), None)
    if following is None:
        following = _first(follow_info, ("following_count", "following"), "")

    nickname = _first(user, ("nickname", "nick_name", "username", "display_id"), "") or ""
    return SimpleNamespace(
        user_id=_first(user, ("user_id", "id"), ""),
        nickname=nickname,
        unique_id=_first(user, ("unique_id", "display_id", "username"), "") or "",
        sec_uid=getattr(user, "sec_uid", "") or "",
        avatar=_normalize_avatar(user),
        info=SimpleNamespace(
            followers=followers,
            follow_role=follow_role,
            following=following,
        ),
        badges=_first(user, ("badges", "badge_list"), []) or [],
        raw=user,
    )


def normalize_comment(event: Any) -> SimpleNamespace:
    """Map v5 ``comment`` and v7 ``content`` to the legacy comment field."""
    return SimpleNamespace(
        user=normalize_user(getattr(event, "user", None)),
        comment=_first(event, ("content", "comment"), "") or "",
        raw=event,
    )


def normalize_like(event: Any) -> SimpleNamespace:
    """Map v7 ``count``/``total`` to v5 ``likes``/``total_likes``."""
    return SimpleNamespace(
        user=normalize_user(getattr(event, "user", None)),
        likes=_first(event, ("likes", "count"), 1),
        total_likes=_first(event, ("total_likes", "total"), ""),
        raw=event,
    )


def normalize_follow(event: Any) -> SimpleNamespace:
    """Map v7 ``follow_count`` to v5 ``total_followers``."""
    return SimpleNamespace(
        user=normalize_user(getattr(event, "user", None)),
        total_followers=_first(event, ("total_followers", "follow_count"), ""),
        raw=event,
    )


def normalize_gift(event: Any) -> SimpleNamespace:
    """Flatten v7's event-level repeat fields and direct gift metadata.

    v5 stores count/repeat_end on ``event.gift`` and metadata on
    ``event.gift.info``. v7 stores repeat fields on the event and exposes name,
    type and diamond_count directly on ``event.gift``.
    """
    raw_gift = getattr(event, "gift", None)
    info = getattr(raw_gift, "info", None)
    if info is None:
        info = raw_gift

    gift_id = _first(raw_gift, ("id",), None)
    if gift_id is None:
        gift_id = _first(event, ("gift_id",), "")
    count = _first(event, ("repeat_count",), None)
    if count is None:
        count = _first(raw_gift, ("count", "repeat_count"), 1)
    repeat_end = _first(event, ("repeat_end",), None)
    if repeat_end is None:
        repeat_end = _first(raw_gift, ("repeat_end", "repeatEnd"), 0)

    gift = SimpleNamespace(
        id=gift_id,
        count=count,
        repeat_end=repeat_end,
        info=info,
        raw=raw_gift,
    )
    return SimpleNamespace(
        user=normalize_user(getattr(event, "user", None)),
        gift=gift,
        raw=event,
    )


def _computed(obj: Any, name: str, default: Any = None) -> Any:
    """Read an SDK computed property without letting optional parsing fail."""
    try:
        return getattr(obj, name, default)
    except (AttributeError, IndexError, TypeError, ValueError):
        return default


def _display_type(event: Any) -> str:
    direct = getattr(event, "display_type", "") or ""
    if direct:
        return str(direct)
    common = getattr(event, "common", None)
    display_text = getattr(common, "display_text", None)
    return str(_first(display_text, ("key", "display_type"), "") or "")


def _share_amount(event: Any) -> Optional[int]:
    amount = _computed(event, "amount")
    if amount is None:
        amount = _computed(event, "users_joined")
    if amount is not None:
        return amount
    display = _display_type(event)
    try:
        return int(display.split("pm_mt_guidance_viewer_")[1].split("_share")[0])
    except (IndexError, TypeError, ValueError):
        return None


def normalize_share(event: Any) -> SimpleNamespace:
    """Normalize share and more-share while keeping their meanings distinct."""
    return SimpleNamespace(
        user=normalize_user(getattr(event, "user", None)),
        amount=_share_amount(event),
        share_count=_first(event, ("share_count",), ""),
        raw=event,
    )


def normalize_join(event: Any) -> SimpleNamespace:
    """Map v7 member_count and common join markers to legacy join fields."""
    through_share = _computed(event, "through_share")
    if through_share is None:
        through_share = _display_type(event) == "pm_mt_join_message_other_viewer"
    return SimpleNamespace(
        user=normalize_user(getattr(event, "user", None)),
        total_viewers=_first(event, ("total_viewers", "member_count", "total_user"), ""),
        through_share=bool(through_share),
        raw=event,
    )


def normalize_viewer_update(event: Any) -> SimpleNamespace:
    """Map RoomUserSeq total/ranks to legacy viewer_count/top_viewers."""
    raw_viewers = _first(event, ("top_viewers", "ranks", "seats"), []) or []
    if isinstance(raw_viewers, dict):
        raw_viewers = list(raw_viewers.values())
    top_viewers = []
    for entry in raw_viewers:
        top_viewers.append(SimpleNamespace(
            user=normalize_user(getattr(entry, "user", None)),
            coins_given=_first(entry, ("coins_given", "score", "diamond_score"), ""),
            raw=entry,
        ))
    return SimpleNamespace(
        viewer_count=_first(event, ("viewer_count", "total", "total_user"), 0),
        top_viewers=top_viewers,
        raw=event,
    )


def normalize_mic_battle_start(event: Any) -> SimpleNamespace:
    """Flatten legacy battle_users or v7 anchors_info wrappers."""
    raw_users = getattr(event, "battle_users", None)
    if raw_users is None:
        raw_users = getattr(event, "anchors_info", None) or []
    users = []
    for entry in raw_users:
        value = getattr(entry, "value", None)
        if value is not None:
            raw_user = getattr(value, "user", None) or value
        else:
            raw_user = entry
        user = normalize_user(raw_user)
        if user is not None:
            users.append(user)
    return SimpleNamespace(battle_users=users, raw=event)


def _battle_status(event: Any) -> Optional[int]:
    legacy_status = getattr(event, "battle_status", None)
    if legacy_status is not None:
        return int(legacy_status)

    # LinkMicBattleBattleAction: OPEN=4, FINISH=5, CUT_SHORT=6.
    action = getattr(event, "action", None)
    try:
        action_code = int(action)
    except (TypeError, ValueError):
        action_code = None
    if action_code in (4, 5, 6):
        return 1 if action_code == 4 else 2

    settings = getattr(event, "battle_settings", None)
    status = getattr(settings, "status", None)
    return int(status) if status is not None else None


def _normalize_army(entry: Any, key: Any) -> SimpleNamespace:
    value = getattr(entry, "value", None)
    source = value if value is not None else entry
    host_user_id = _first(source, ("host_user_id", "anchor_id_str", "user_id"), None)
    if host_user_id is None or host_user_id == "":
        host_user_id = key
    points = _first(source, ("points", "hostscore", "score", "diamond_score"), "")
    return SimpleNamespace(host_user_id=host_user_id, points=points, raw=entry)


def normalize_mic_battle_update(event: Any) -> SimpleNamespace:
    """Normalize legacy armies, v7 army wrappers, and battle_result fallback."""
    raw_armies = getattr(event, "battle_armies", None)
    if raw_armies is None:
        raw_armies = getattr(event, "armies", None)
    if not raw_armies:
        raw_armies = getattr(event, "battle_result", None) or {}

    items = raw_armies.items() if isinstance(raw_armies, dict) else enumerate(raw_armies)
    armies = [_normalize_army(entry, key) for key, entry in items]
    return SimpleNamespace(
        battle_status=_battle_status(event),
        battle_armies=armies,
        raw=event,
    )

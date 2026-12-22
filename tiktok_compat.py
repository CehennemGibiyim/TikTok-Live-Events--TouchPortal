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

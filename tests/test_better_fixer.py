"""After a repost, a fixer that shows more of the post (video over image over text) replaces the first one."""
import asyncio
import types

import pytest

from test_reddit import FakeSession
from test_watch_embeds import FakeHook, embed

IG_RULE = {"domain": "instagram.com", "replacement": ["ig.reaper113.xyz", "kkinstagram.com", "vxinstagram.com"]}
IG = "https://www.instagram.com/reel/AbC/"
OURS = "https://ig.reaper113.xyz/reel/AbC/"
VX = "https://vxinstagram.com/reel/AbC/"
COVER = '<meta name="twitter:card" content="summary_large_image"><meta property="og:image" content="https://cdn/cover.jpg">'
VIDEO = '<meta name="twitter:card" content="player"><meta property="og:video" content="https://cdn/v.mp4">'
# uuinstagram: claims a video, but its /videos/ link serves the cover JPEG
FAKE_VIDEO = '<meta name="twitter:card" content="player"><meta property="og:video" content="/videos/AbC/1">'
PLAYS = {"cdn/v.mp4": (206, "", "video/mp4")}


@pytest.fixture
def bot(bot_closures, monkeypatch):
    import bot as bot_module

    monkeypatch.setattr(bot_module, "EMBED_CHECK_AFTER", 0)
    FakeSession.pages, FakeSession.requested = {}, []
    monkeypatch.setattr(bot_module.aiohttp, "ClientSession", FakeSession)
    return bot_closures


def after_repost(bot, previews, content=f"look {OURS}"):
    hook = FakeHook(content, previews)
    sent = types.SimpleNamespace(id=1, content=content, embeds=[])
    steps = {IG: []}
    asyncio.run(bot["after_repost"](hook, sent, {IG: OURS}, {IG: IG_RULE}, steps, None))
    return hook, steps[IG]


def test_a_cover_frame_is_replaced_by_the_video(bot):
    FakeSession.pages = {"ig.reaper113.xyz": (200, COVER), "kkinstagram.com": (200, COVER), "vxinstagram.com": (200, VIDEO), **PLAYS}
    hook, steps = after_repost(bot, [[embed(VX)]])
    assert hook.edits == [f"look {VX}"]
    assert steps == ["⬆️ `vxinstagram.com` shows the video where `ig.reaper113.xyz` showed an image: switched to it"]


def test_a_video_stays(bot):
    FakeSession.pages = {"ig.reaper113.xyz": (200, VIDEO), "vxinstagram.com": (200, VIDEO), **PLAYS}
    hook, steps = after_repost(bot, [[embed(OURS)]])
    assert hook.edits == [] and steps == []
    assert FakeSession.requested == [OURS, "https://cdn/v.mp4"]  # only the current fixer (and its video) was checked


def test_a_fake_video_never_wins(bot):
    FakeSession.pages = {"ig.reaper113.xyz": (200, COVER), "kkinstagram.com": (404, ""), "vxinstagram.com": (404, ""),
                         "uuinstagram.com/reel": (200, FAKE_VIDEO), "uuinstagram.com/videos": (206, "", "image/jpeg")}
    rule = {"domain": "instagram.com", "replacement": [*IG_RULE["replacement"], "uuinstagram.com"]}
    hook = FakeHook(f"look {OURS}", [[embed(OURS)]])
    sent = types.SimpleNamespace(id=1, content=f"look {OURS}", embeds=[])
    asyncio.run(bot["after_repost"](hook, sent, {IG: OURS}, {IG: rule}, {IG: []}, None))
    assert hook.edits == []


def test_current_not_answering_changes_nothing(bot):
    FakeSession.pages = {"ig.reaper113.xyz": (502, ""), "vxinstagram.com": (200, VIDEO), **PLAYS}
    hook, steps = after_repost(bot, [[embed(OURS)]])
    assert hook.edits == []


def test_nothing_better_leaves_it(bot):
    FakeSession.pages = {"ig.reaper113.xyz": (200, COVER), "kkinstagram.com": (200, COVER)}
    hook, steps = after_repost(bot, [[embed(OURS)]])
    assert hook.edits == []


def test_edited_meanwhile_is_left_alone(bot):
    FakeSession.pages = {"ig.reaper113.xyz": (200, COVER), "vxinstagram.com": (200, VIDEO)}
    hook = FakeHook("someone changed it", [[]])
    sent = types.SimpleNamespace(id=1, content=f"look {OURS}", embeds=[])
    asyncio.run(bot["after_repost"](hook, sent, {IG: OURS}, {IG: IG_RULE}, {IG: []}, None))
    assert hook.edits == []


def test_no_preview_never_swaps_a_video_for_less(bot):
    # Discord was slow with our video: the check must not move it to a cover image or a fake video
    FakeSession.pages = {"ig.reaper113.xyz": (200, VIDEO), "kkinstagram.com": (200, COVER), "vxinstagram.com": (404, ""),
                         "uuinstagram.com/reel": (200, FAKE_VIDEO), "uuinstagram.com/videos": (206, "", "image/jpeg"), **PLAYS}
    rule = {"domain": "instagram.com", "replacement": [*IG_RULE["replacement"], "uuinstagram.com"]}
    steps = []
    assert asyncio.run(bot["next_fixer"](IG, rule, OURS + "?r=1", steps)) is None
    assert steps[0] == "✗ `kkinstagram.com`: shows only an image, `ig.reaper113.xyz` has the video"
    assert steps[-1] == "✗ `uuinstagram.com`: shows only a text card, `ig.reaper113.xyz` has the video"


def test_no_preview_and_ours_broken_takes_any_working_fixer(bot):
    FakeSession.pages = {"ig.reaper113.xyz": (502, ""), "kkinstagram.com": (200, COVER)}
    steps = []
    assert asyncio.run(bot["next_fixer"](IG, IG_RULE, OURS, steps)) == "https://kkinstagram.com/reel/AbC/"

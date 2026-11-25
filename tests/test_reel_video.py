"""A reel no fixer has the video of (Instagram gives them all its cover frame) gets the video
downloaded with yt-dlp and attached to the repost."""
import asyncio
import types

import pytest

from test_bot import FakeYtDlp
from test_reddit import FakeSession
from test_watch_embeds import embed

IG_RULE = {"domain": "instagram.com", "replacement": ["ig.reaper113.xyz", "kkinstagram.com", "uuinstagram.com"]}
REEL = "https://www.instagram.com/reel/AbC/"
OURS = "https://ig.reaper113.xyz/reel/AbC/"
COVER = '<meta name="twitter:card" content="summary_large_image"><meta property="og:image" content="https://cdn/cover.jpg">'
VIDEO = '<meta name="twitter:card" content="player"><meta property="og:video" content="https://cdn/v.mp4">'
FAKE_VIDEO = '<meta name="twitter:card" content="player"><meta property="og:video" content="/videos/AbC/1">'
EVERYONE_COVER = {"ig.reaper113.xyz": (200, COVER), "kkinstagram.com": (200, COVER),
                  "uuinstagram.com/reel": (200, FAKE_VIDEO), "uuinstagram.com/videos": (206, "", "image/jpeg")}


class Hook:
    def __init__(self, content):
        self.content, self.edits = content, []

    async def fetch_message(self, mid, **kw):
        # Discord previewed the link (the later preview check has nothing to do)
        link = self.content.split()[-1].strip("<>")
        return types.SimpleNamespace(id=mid, content=self.content, embeds=[embed(link)])

    async def edit_message(self, mid, content=None, attachments=None, embeds=None, **kw):
        self.content = content
        self.edits.append((content, [a.filename for a in attachments] if attachments is not None else None))
        self.embeds = [e.to_dict() for e in embeds or []]


@pytest.fixture
def bot(bot_closures, monkeypatch):
    import bot as bot_module

    monkeypatch.setattr(bot_module, "EMBED_CHECK_AFTER", 0)
    FakeSession.pages, FakeSession.requested = {}, []
    monkeypatch.setattr(bot_module.aiohttp, "ClientSession", FakeSession)
    return bot_closures


def after_repost(bot, monkeypatch, url=REEL, fixed=OURS, room=10_000, ytdlp=None):
    import bot as bot_module

    fake = ytdlp or FakeYtDlp(size=3000)
    monkeypatch.setattr(bot_module.asyncio, "create_subprocess_exec", fake)
    hook = Hook(f"look {fixed}")
    sent = types.SimpleNamespace(id=1, content=f"look {fixed}", embeds=[], attachments=[])
    steps = {url: []}
    asyncio.run(bot["after_repost"](hook, sent, {url: fixed}, {url: IG_RULE}, steps, None, room))
    return hook, steps[url], fake


def test_cover_only_reel_gets_its_video_attached(bot, monkeypatch):
    FakeSession.pages = dict(EVERYONE_COVER)
    hook, steps, fake = after_repost(bot, monkeypatch)
    assert hook.edits == [(f"look <{OURS}>", ["ig_AbC.mp4"])]
    assert steps[-1].startswith("📥 no fixer had the reel's video, only its cover, so the video was downloaded and attached")
    assert fake.args[-1] == REEL


def test_reel_with_a_video_is_left_alone(bot, monkeypatch):
    FakeSession.pages = {"ig.reaper113.xyz": (200, VIDEO), "cdn/v.mp4": (206, "", "video/mp4")}
    hook, steps, fake = after_repost(bot, monkeypatch)
    assert hook.edits == [] and fake.args is None


def test_photo_posts_are_not_downloaded(bot, monkeypatch):
    FakeSession.pages = dict(EVERYONE_COVER)
    post, ours = "https://www.instagram.com/p/AbC/", "https://ig.reaper113.xyz/p/AbC/"
    hook, steps, fake = after_repost(bot, monkeypatch, url=post, fixed=ours)
    assert hook.edits == [] and fake.args is None


def test_download_failing_leaves_the_cover(bot, monkeypatch):
    FakeSession.pages = dict(EVERYONE_COVER)
    hook, steps, _ = after_repost(bot, monkeypatch, ytdlp=FakeYtDlp(error="Requested content is not available"))
    assert hook.edits == []
    assert steps[-1] == "✗ download fallback: Requested content is not available"


def test_no_room_no_download(bot, monkeypatch):
    FakeSession.pages = dict(EVERYONE_COVER)
    hook, steps, fake = after_repost(bot, monkeypatch, room=0)
    assert hook.edits == [] and fake.args is None


def test_the_attached_video_keeps_the_caption_and_its_translation(bot, monkeypatch):
    import json

    post = {"post_id": "AbC", "username": "someone", "caption": "これはテスト", "caption_translated": "This is a test",
            "caption_lang": "ja", "caption_lang_name": "Japanese", "media": [{"type": "image", "url": "https://cdn/cover.jpg"}]}
    # first match wins in FakeSession, so the API path goes before the plain host
    FakeSession.pages = {"ig.reaper113.xyz/api/p/AbC": (200, json.dumps(post), "application/json"), **EVERYONE_COVER}
    hook, steps, _ = after_repost(bot, monkeypatch)
    assert hook.edits == [(f"look <{OURS}>", ["ig_AbC.mp4"])]
    card = hook.embeds[0]
    assert card["author"]["name"] == "@someone"
    assert card["description"] == "📑 Translated from Japanese\n\nThis is a test\n\n**Original:** これはテスト"
    assert card["url"] == "https://www.instagram.com/reel/AbC/"

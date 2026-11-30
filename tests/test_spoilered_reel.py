"""A spoilered Instagram link has no preview, so its media is attached (spoilered). For a reel
Instagram gives only the cover of, that must be the video, not the cover."""
import asyncio
import json
import types

import discord
import pytest

from test_bot import Channel, FakeYtDlp
from test_reddit import FakeSession, LinkMessage

IG = {"domain": "instagram.com", "replacement": ["ig.reaper113.xyz", "kkinstagram.com"]}
COVER_PAGE = '<meta name="twitter:card" content="summary_large_image"><meta property="og:image" content="https://cdn/cover.jpg">'


def api(*kinds):
    return json.dumps({"username": "someone", "caption": "これはテスト", "caption_translated": "This is a test",
                       "caption_lang_name": "Japanese",
                       "media": [{"type": k, "url": f"https://cdn/{k}{i}"} for i, k in enumerate(kinds)]})


@pytest.fixture
def bot(bot_closures, monkeypatch):
    import bot as bot_module

    monkeypatch.setattr(discord, "Thread", type("FakeThread", (), {}))
    monkeypatch.setattr(bot_module, "EMBED_CHECK_AFTER", 0)
    monkeypatch.setattr(bot_module.aiohttp, "ClientSession", FakeSession)
    FakeSession.requested = []
    bot_closures["url_rules"].clear()
    bot_closures["url_rules"].append(IG)
    return bot_closures


class Stored:
    """The repost as Discord keeps it: edits replace its files, everything else stays."""

    def __init__(self, content, files):
        self.content, self.embeds, self.id = content, [], 5001
        self.jump_url = "https://discord.com/channels/7/1/5001"
        self.attachments = [types.SimpleNamespace(filename=f.filename, size=10) for f in files]


def repost(bot, monkeypatch, text, *kinds, ytdlp=None, tamper=None):
    """Send text through the bot and wait for its background work.
    Returns (text, files as first sent, files in the end, card, every edit, the yt-dlp stand-in)."""
    import bot as bot_module

    FakeSession.pages = {
        "/api/p/AbC": (200, api(*kinds), "application/json"),
        "cdn/image": (200, "jpeg bytes", "image/jpeg"), "cdn/video": (200, "mp4 bytes", "video/mp4"),
        "ig.reaper113.xyz": (200, COVER_PAGE), "kkinstagram.com": (200, COVER_PAGE),
    }
    fake = ytdlp or FakeYtDlp(size=3000)
    monkeypatch.setattr(bot_module.asyncio, "create_subprocess_exec", fake)
    channel, box, edits = Channel(), {}, []

    async def send(content=discord.utils.MISSING, **kw):
        box["first"], box["card"] = [(f.filename, f.spoiler) for f in kw["files"]], kw.get("embed")
        box["msg"] = Stored(content, kw["files"])
        return box["msg"]

    async def fetch_message(mid, **kw):
        if tamper:
            tamper(box["msg"])
        return box["msg"]

    async def edit_message(mid, attachments=None, **kw):
        edits.append(kw)
        box["msg"].attachments = list(attachments)

    channel.hook.send, channel.hook.fetch_message, channel.hook.edit_message = send, fetch_message, edit_message
    msg = LinkMessage(text, channel)

    async def go():
        await bot["fix_links"](msg, text)
        while bot["watch_tasks"]:
            await asyncio.gather(*bot["watch_tasks"])

    asyncio.run(go())
    return box["msg"].content, box["first"], [a.filename for a in box["msg"].attachments], box["card"], edits, fake


REEL = "||https://www.instagram.com/reel/AbC/||"


def test_cover_goes_out_at_once_then_becomes_the_video(bot, monkeypatch):
    content, first, final, card, edits, fake = repost(bot, monkeypatch, f"wow {REEL}", "image")
    assert first == [("SPOILER_AbC_1.jpg", True)]           # nothing held the repost up
    assert final == ["SPOILER_ig_AbC.mp4"]                  # and the video is spoilered too
    assert fake.args[-1] == "https://www.instagram.com/reel/AbC/"
    assert edits == [{}]                                    # files only: text, card and buttons untouched
    assert content == "wow ||<https://ig.reaper113.xyz/reel/AbC/>||"
    assert card.description.startswith("||") and card.description.endswith("||") and "This is a test" in card.description


def test_cover_stays_when_the_download_fails(bot, monkeypatch):
    _c, first, final, _card, edits, _f = repost(bot, monkeypatch, REEL, "image", ytdlp=FakeYtDlp(error="login required"))
    assert final == ["SPOILER_AbC_1.jpg"] and edits == []


def test_nothing_is_added_when_the_cover_is_gone(bot, monkeypatch):
    def remove_files(message):
        message.attachments = []

    _c, _first, final, _card, edits, _f = repost(bot, monkeypatch, REEL, "image", tamper=remove_files)
    assert final == [] and edits == []


@pytest.mark.parametrize("text, kinds, expected", [
    (REEL, ["video"], ["SPOILER_AbC_1.mp4"]),                                               # InstaFix has the video
    ("||https://www.instagram.com/p/AbC/||", ["image"], ["SPOILER_AbC_1.jpg"]),             # a photo post
    ("||https://www.instagram.com/p/AbC/||", ["image", "video"], ["SPOILER_AbC_1.jpg", "SPOILER_AbC_2.mp4"]),
])
def test_other_spoilered_posts_are_not_downloaded(bot, monkeypatch, text, kinds, expected):
    _c, _first, final, _card, edits, fake = repost(bot, monkeypatch, text, *kinds)
    assert final == expected and edits == [] and fake.args is None

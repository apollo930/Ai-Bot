"""Caption clearing keeps media, ownership checks, and the rest of the repost intact."""

import asyncio
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import discord
import pytest

from test_bot import Channel, FakeThread, FakeYtDlp, Followup, Response
from test_reddit import FakeSession, LinkMessage
from test_reel_video import EVERYONE_COVER, Hook as ReelHook, IG_RULE, OURS, REEL


def components(done=False):
    return [discord.ActionRow({"type": 1, "components": [
        {"type": 2, "style": 5, "url": REEL, "emoji": {"name": "📷"}},
        {"type": 2, "style": 2, "custom_id": "revert:42", "emoji": {"name": "↩️"}},
        {"type": 2, "style": 2, "custom_id": f"{'clearcaptiondone' if done else 'clearcaption'}:42", "label": "Clear caption", "emoji": {"name": "🧹"}},
        {"type": 2, "style": 4, "custom_id": "dellink:42", "emoji": {"name": "🗑️"}},
    ]})]


def card():
    result = discord.Embed(url=REEL, title="rubbish", description="Translated caption\nOriginal caption")
    result.add_field(name="more rubbish", value="spam")
    result.set_author(name="@creator", url="https://instagram.com/creator/")
    result.set_footer(text="+ 1 video on Instagram")
    return result


def preview():
    return discord.Embed.from_dict({"type": "video", "url": OURS, "title": "@creator", "description": "rubbish caption",
                                    "video": {"url": "https://cdn.example/video.mp4"}})


class Hook:
    def __init__(self, embeds, content=f"my message <{OURS}>"):
        self.message = NS(id=9, content=content, embeds=embeds, components=components(), attachments=[])
        self.edits, self.fetches, self.files = [], [], []
        self.change_on_second_fetch = False

    async def fetch_message(self, mid, **kwargs):
        self.fetches.append(kwargs)
        if self.change_on_second_fetch and len(self.fetches) == 2:
            self.message.content = "someone edited this"
        return NS(**vars(self.message))

    async def edit_message(self, mid, **kwargs):
        self.edits.append(kwargs)
        self.files = [(item.filename, item.fp.getvalue()) for item in kwargs["attachments"] if isinstance(item, discord.File)]
        for key in ("content", "embeds", "attachments"):
            setattr(self.message, key, kwargs[key])
        self.message.components = [discord.ActionRow(row) for row in kwargs["view"].to_components()]


@pytest.fixture
def bot(bot_closures):
    bot_closures["url_rules"].append(IG_RULE)
    return bot_closures


def press(bot, monkeypatch, hook, user=42, mod=False, thread=False):
    channel = FakeThread(Channel()) if thread else Channel()
    monkeypatch.setattr(discord, "Thread", FakeThread)
    fetch = AsyncMock(return_value=hook)
    monkeypatch.setattr(bot["client"], "fetch_webhook", fetch)
    response = Response()
    interaction = NS(data={"custom_id": "clearcaption:42"},
                     message=NS(id=9, webhook_id=77, channel=channel), guild=NS(filesize_limit=10_000),
                     user=NS(id=user, display_name="Poster", guild_permissions=NS(manage_messages=mod)),
                     response=response, followup=Followup(response))
    asyncio.run(bot["on_interaction"](interaction))
    return response.messages[-1][0], fetch, interaction


def test_attached_media_keeps_author_footer_attachments_message_and_buttons(bot, monkeypatch):
    hook = Hook([card(), discord.Embed(title="Unrelated", description="Keep this")])
    attachment = NS(id=1, size=50, filename="video.mp4")
    hook.message.attachments = [attachment]
    text, _, _ = press(bot, monkeypatch, hook)
    assert text == "🧹 Caption cleared; the media is kept."
    edit = hook.edits[0]
    cleaned = edit["embeds"][0]
    assert cleaned.description is None and cleaned.title is None and not cleaned.fields
    assert cleaned.author.name == "@creator" and cleaned.footer.text == "+ 1 video on Instagram"
    assert edit["embeds"][1].description == "Keep this"
    assert edit["attachments"] == [attachment]
    assert edit["content"] == f"my message <{OURS}>"
    assert edit["allowed_mentions"].to_dict() == {"parse": []}
    assert [item.custom_id for item in edit["view"].children] == [None, "revert:42", "clearcaptiondone:42", "dellink:42"]
    assert bot["captions_cleared"](hook.message)


def test_only_owner_or_moderator_can_clear_a_caption(bot, monkeypatch):
    hook = Hook([card()])
    text, fetch, _ = press(bot, monkeypatch, hook, user=7)
    assert text == "Only the poster or a mod can do that."
    fetch.assert_not_called()
    assert not hook.edits
    text, _, _ = press(bot, monkeypatch, hook, user=7, mod=True)
    assert text == "🧹 Caption cleared; the media is kept."


class MediaResponse:
    def __init__(self, data=b"video bytes", content_type="video/mp4"):
        self.status, self.content_length, self.content_type = 200, len(data), content_type
        self.data = data

    async def read(self):
        return self.data

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


def media_session(monkeypatch, response):
    import bot

    monkeypatch.setattr(bot.aiohttp, "ClientSession", lambda **kwargs: NS(closed=False, get=lambda *args, **kw: response))


def test_generated_video_is_attached_before_its_captioned_link_is_hidden(bot, monkeypatch):
    media_session(monkeypatch, MediaResponse())
    hook = Hook([preview()], content=f"look {OURS} and <{OURS}>")
    text, _, _ = press(bot, monkeypatch, hook)
    assert text == "🧹 Caption cleared; the media is kept."
    assert hook.files == [("ig_AbC.mp4", b"video bytes")]
    assert hook.edits[0]["content"] == f"look <{OURS}> and <{OURS}>"
    assert hook.edits[0]["embeds"] == []
    assert hook.edits[0]["attachments"][0].fp.closed


def test_video_download_failure_leaves_caption_and_video_untouched(bot, monkeypatch):
    import bot as bot_module

    media_session(monkeypatch, MediaResponse(b"x" * 20_000))
    monkeypatch.setattr(bot_module.asyncio, "create_subprocess_exec", FakeYtDlp(error="not available"))
    hook = Hook([preview()], content=f"look {OURS}")
    text, _, _ = press(bot, monkeypatch, hook)
    assert "caption and video were left unchanged" in text
    assert not hook.edits and hook.message.embeds[0].description == "rubbish caption"


def test_fake_video_response_uses_video_fallback_instead_of_attaching_a_photo(bot, monkeypatch):
    import bot as bot_module

    media_session(monkeypatch, MediaResponse(b"cover image", "image/jpeg"))
    fake = FakeYtDlp(size=1000)
    monkeypatch.setattr(bot_module.asyncio, "create_subprocess_exec", fake)
    hook = Hook([preview()], content=f"look {OURS}")
    text, _, _ = press(bot, monkeypatch, hook)
    assert text == "🧹 Caption cleared; the media is kept."
    assert fake.args[-1] == REEL
    assert hook.files == [("ig_AbC.mp4", b"\0" * 1000)]


def test_thread_is_passed_to_fetches_and_edit(bot, monkeypatch):
    hook = Hook([card()])
    _, _, interaction = press(bot, monkeypatch, hook, thread=True)
    assert all(fetch == {"thread": interaction.message.channel} for fetch in hook.fetches)
    assert hook.edits[0]["thread"] is interaction.message.channel


def test_concurrent_edit_is_not_overwritten(bot, monkeypatch):
    hook = Hook([card()])
    hook.change_on_second_fetch = True
    text, _, _ = press(bot, monkeypatch, hook)
    assert "repost changed" in text
    assert not hook.edits and hook.message.content == "someone edited this"


def test_image_preview_keeps_its_picture(bot, monkeypatch):
    image = discord.Embed.from_dict({"type": "image", "url": OURS, "description": "caption", "thumbnail": {"url": "https://cdn/photo.jpg"}})
    hook = Hook([image])
    press(bot, monkeypatch, hook)
    assert hook.edits[0]["embeds"][0].image.url == "https://cdn/photo.jpg"
    assert not hook.edits[0]["embeds"][0].description


def test_caption_only_card_without_author_is_removed_but_file_remains(bot, monkeypatch):
    hook = Hook([discord.Embed(url=REEL, description="spam")])
    attachment = NS(size=100, filename="video.mp4")
    hook.message.attachments = [attachment]
    press(bot, monkeypatch, hook)
    assert hook.edits[0]["embeds"] == [] and hook.edits[0]["attachments"] == [attachment]


@pytest.mark.parametrize("kind", ["video", "rich"])
def test_unrelated_native_preview_is_not_removed(bot, monkeypatch, kind):
    hook = Hook([card(), discord.Embed.from_dict({"type": kind, "url": "https://youtube.com/watch?v=abc", "video": {"url": "https://player"}})])
    text, _, _ = press(bot, monkeypatch, hook)
    assert "another generated preview" in text and not hook.edits


def test_background_reel_upgrade_respects_persisted_clear_choice(bot, monkeypatch):
    import bot as bot_module

    post = {"username": "creator", "caption": "spam", "caption_translated": "translated spam"}
    FakeSession.pages = {"ig.reaper113.xyz/api/p/AbC": (200, json.dumps(post), "application/json"), **EVERYONE_COVER}
    monkeypatch.setattr(bot_module.aiohttp, "ClientSession", FakeSession)
    monkeypatch.setattr(bot_module.asyncio, "create_subprocess_exec", FakeYtDlp(size=1000))

    class ClearedHook(ReelHook):
        async def fetch_message(self, mid, **kwargs):
            result = await super().fetch_message(mid, **kwargs)
            result.components = components(done=True)
            return result

    hook = ClearedHook(f"look {OURS}")
    asyncio.run(bot["apply_better"](hook, 9, hook.content, {REEL: OURS}, {REEL: IG_RULE}, {REEL: []}, None, 10_000))
    assert len(hook.edits) == 1
    assert hook.embeds[0]["author"]["name"] == "@creator"
    assert "description" not in hook.embeds[0]


def test_new_instagram_repost_has_caption_button(bot, monkeypatch):
    import bot as bot_module

    monkeypatch.setattr(bot_module.aiohttp, "ClientSession", FakeSession)
    FakeSession.pages = {"ig.reaper113.xyz/reel/AbC": (200, '<meta property="og:video" content="https://cdn/video.mp4">')}
    channel = Channel()

    async def send(content, **kwargs):
        channel.hook.sent.append((content, kwargs))
        return NS(id=1000, content=content, embeds=[], attachments=[], jump_url="https://discord.com/channels/7/1/1000")

    channel.hook.send = send
    message = LinkMessage(REEL, channel)
    asyncio.run(bot["fix_links"](message, REEL))
    view = channel.hook.sent[0][1]["view"]
    assert any(item.custom_id == "clearcaption:42" and item.label == "Clear caption" for item in view.children)

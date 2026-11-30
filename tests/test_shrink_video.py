"""A reel's video over the server's upload limit is re-encoded to fit (only in the background)."""
import asyncio
import os

import pytest

import utils


class Tools:
    """Stands in for yt-dlp, ffprobe and ffmpeg."""

    def __init__(self, size=3000, seconds="50.0", small=900, ffmpeg_ok=True):
        self.size, self.seconds, self.small, self.ffmpeg_ok, self.calls = size, seconds, small, ffmpeg_ok, {}

    async def __call__(self, *args, **kw):
        tool = "yt_dlp" if "yt_dlp" in args else next(os.path.basename(a) for a in args if os.path.basename(a) in ("ffprobe", "ffmpeg"))
        self.calls[tool] = args
        out, code = b"", 0
        if tool == "yt_dlp":
            path = args[args.index("-o") + 1].replace("%(ext)s", "mp4")
            if self.size > int(args[args.index("--max-filesize") + 1]):
                out = b""  # yt-dlp skips it
            else:
                with open(path, "wb") as f:
                    f.write(b"\0" * self.size)
                out = path.encode()
        elif tool == "ffprobe":
            out = self.seconds.encode()
        elif self.ffmpeg_ok:
            with open(args[-1], "wb") as f:
                f.write(b"\1" * self.small)
        else:
            code = 1

        class Proc:
            returncode = code

            async def communicate(self):
                return out, b""

            def kill(self):
                pass
        return Proc()


@pytest.fixture
def bot(bot_closures, monkeypatch):
    import bot as bot_module

    monkeypatch.setattr(bot_module.shutil, "which", lambda name: f"/usr/bin/{name}")
    return bot_closures


def get(bot, monkeypatch, tools, room=1000, shrink=True):
    import bot as bot_module

    monkeypatch.setattr(bot_module.asyncio, "create_subprocess_exec", tools)
    monkeypatch.setattr(bot_module, "SHRINK_SOURCE_MAX", 10_000)
    monkeypatch.setattr(utils, "shrink_plan", lambda seconds, max_bytes: (1_300_000, 720) if seconds < 100 else None)
    steps = []
    f = asyncio.run(bot["download_video"]("https://www.instagram.com/reel/AbC/", room, True, steps, shrink=shrink))
    return f, steps


def test_too_big_is_made_smaller(bot, monkeypatch):
    tools = Tools(size=3000, small=900)
    f, steps = get(bot, monkeypatch, tools)
    assert f.filename == "SPOILER_ig_AbC.mp4" and f.spoiler and f.fp.getvalue() == b"\1" * 900
    assert "made smaller from" in steps[-1]
    args = tools.calls["ffmpeg"]
    assert args[:3] == ("/usr/bin/nice", "-n", "15") and args[args.index("-b:v") + 1] == "1300000" and "libx264" in args


def test_one_that_fits_is_not_touched(bot, monkeypatch):
    tools = Tools(size=800)
    f, steps = get(bot, monkeypatch, tools)
    assert len(f.fp.getvalue()) == 800 and set(tools.calls) == {"yt_dlp"} and "made smaller" not in steps[-1]


def test_never_before_the_repost(bot, monkeypatch):
    tools = Tools(size=3000)
    f, _steps = get(bot, monkeypatch, tools, shrink=False)
    assert f is None and set(tools.calls) == {"yt_dlp"}
    assert tools.calls["yt_dlp"][tools.calls["yt_dlp"].index("--max-filesize") + 1] == "1000"


@pytest.mark.parametrize("tools, said", [
    (Tools(seconds="500"), "too long"), (Tools(seconds="N/A"), "too long"), (Tools(ffmpeg_ok=False), "didn't work"),
    (Tools(small=1001), "didn't work"),
])
def test_gives_up_cleanly(bot, monkeypatch, tools, said):
    f, steps = get(bot, monkeypatch, tools)
    assert f is None and said in steps[-1]


def test_huge_source_and_missing_ffmpeg(bot, monkeypatch):
    tools = Tools(size=20_000)
    assert get(bot, monkeypatch, tools)[0] is None and set(tools.calls) == {"yt_dlp"}
    import bot as bot_module

    monkeypatch.setattr(bot_module.shutil, "which", lambda name: None)
    f, steps = get(bot, monkeypatch, Tools(size=3000))
    assert f is None and "ffmpeg isn't installed" in steps[-1]


def test_a_hung_encode_is_killed(bot, monkeypatch):
    import bot as bot_module

    killed = []

    class Hung:
        returncode = None

        async def communicate(self):
            await asyncio.sleep(60)

        def kill(self):
            killed.append(True)

    async def start(*a, **kw):
        return Hung()

    monkeypatch.setattr(bot_module.asyncio, "create_subprocess_exec", start)
    assert asyncio.run(bot["run_tool"](["ffmpeg"], 0.05)) is None and killed == [True]

import discord, os, utils, json, asyncio, time, aiohttp, io, glob, re, shutil, sys, tempfile, urllib.parse
from discord.ext import tasks
from dotenv import load_dotenv
from typing import Literal
from reaction_stats import ReactionTracker, parse_scan_limit
from reaction_report import ReactionReport, add_scan_status
from hall_of_fame import HallOfFame
from reaction_media import ImageCompressionError, SOURCE_MAX_BYTES, prepare_upload

ReactionChannel = discord.TextChannel | discord.VoiceChannel | discord.StageChannel | discord.Thread

async def send_message(message, user_message, is_private):
	try:
		response=utils.get_response(user_message)
		await message.author.send(response) if is_private else await message.channel.send(response)

	except Exception as e:
		print("Error: " + str(e))


WORKING, FAILED = "⏳", "⚠️"  # reactions on the poster's message while fixing / when nothing could be fixed
SHOW_WORKING_AFTER = 1.5  # seconds: fast fixes never flash a reaction
DETAILS_KEPT = 300  # fixes whose details "Apps → Embed details" can still show
# Link buttons show only an emoji: the logo from emojis/btn_<kind>.png, or these until it's uploaded
PLAIN_BUTTON_EMOJI = {
	"instagram": "📸", "x": "✖️", "download": "⬇️",
	"spotify": "🟢", "applemusic": "🍎", "youtubemusic": "▶️", "songlink": "🔗",
}
# Saved reactions (/addai): uploaded files live here (gitignored; the bots' failover syncs data/)
REACTIONS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "reactions")
REACTION_NAME_RE = re.compile(r"[\w-]{1,32}")
REACTION_TRIGGER_RE = re.compile(r";([\w-]{1,32})(?:\s+(<@!?\d+>))?")  # ;name, optionally with one @mention
FALLBACK_TIMEOUT = 60  # seconds yt-dlp gets to fetch a post's video when no fixer embeds it
SHRINK_SOURCE_MAX = 80 * 2**20  # a reel over the upload limit is re-encoded to fit, up to this size
SHRINK_TIMEOUT = 300  # seconds ffmpeg gets for it (a 55 s reel takes the Pi about 50 s)
# Discord fetches each link's preview itself, and now and then gets nothing even though the check
# before reposting passed (our fixers run on two machines and Discord may reach the other one, or a
# first fetch is too slow). The repost is looked at again after EMBED_CHECK_AFTER seconds.
EMBED_CHECK_AFTER = 8
EMBED_RETRIES = 2  # 1: the same fixer again (a slightly different URL makes Discord refetch), 2: the next fixer
FIXLINKS_SCAN = 300  # /fixlinks looks this many messages back for reposts
OWN_EMBED_HOSTS = {"www.instagram.com", "instagram.com", "x.com"}  # urls of embeds the bot attaches itself (galleries)
DEAD_STATUSES = {404, 410, 451}  # gone for good (403 isn't: some sites refuse bots but work for people)


def run_discord_bot():

		intents = discord.Intents.default()
		intents.message_content = True
		intents.presences = False
		intents.members = True
		client = discord.Client(intents=intents)
		tree = discord.app_commands.CommandTree(client)

		@tasks.loop(seconds=60)
		async def update_presence():
			reaction_tracker.heartbeat([g.id for g in client.guilds])  # for the catch-up after a restart
			cpu_temp = utils.get_cpu_temp()
			await client.change_presence(activity=discord.Activity(type=discord.ActivityType.listening, name=f"your feelings @{cpu_temp}"))

		@client.event
		async def on_ready():
			nonlocal url_rules, reactions
			cpu_temp = utils.get_cpu_temp()
			await client.change_presence(activity=discord.Activity(type=discord.ActivityType.listening, name=f"your feelings @{cpu_temp}"))
			if not update_presence.is_running():
				update_presence.start()
			if not check_reactions.is_running():
				check_reactions.start()
			for guild in client.guilds:
				reaction_tracker.note_gap(guild.id)
			# reactions while the bot was away: recheck messages from just before then (not full history)
			reaction_tracker.start_catchup(client.guilds)
			for guild in client.guilds:
				if guild.system_channel:
					await guild.system_channel.send("Bot is online!")
			try:
				with open("config.json") as f:
					data = json.load(f)
					url_rules.clear()
					url_rules.extend(data.get("url_rules", []))
					fixer_names.clear()
					fixer_names.update(data.get("fixer_names", {}))
					reactions.clear()
					reactions.update(data.get("reactions", {}))
			except FileNotFoundError:
				print("No config.json found", flush=True)
			try:
				if GUILD_ID:
					g = discord.Object(id=int(GUILD_ID))
					tree.clear_commands(guild=g)
					await tree.sync(guild=g)
					tree.copy_global_to(guild=g)
					synced = await tree.sync(guild=g)
				else:
					synced = await tree.sync()
				print(f"Synced {len(synced)} command(s)", flush=True)
			except Exception as e:
				print(f"Slash command sync failed: {e}", flush=True)
			await load_button_emojis()
			print(f"{client.user} is ready!", flush=True)

		@client.event
		async def on_resumed():
			for guild in client.guilds:
				reaction_tracker.note_gap(guild.id)
			reaction_tracker.start_catchup(client.guilds)

		async def load_button_emojis():
			"""Logo emojis for the link buttons: emojis/*.png, uploaded once as the bot's own
			application emojis (usable in every server). Missing ones fall back to plain emojis."""
			try:
				have = {e.name: e for e in await client.fetch_application_emojis()}
				for path in sorted(glob.glob(os.path.join(os.path.dirname(os.path.abspath(__file__)), "emojis", "*.png"))):
					name = os.path.splitext(os.path.basename(path))[0]
					if name not in have:
						with open(path, "rb") as f:
							have[name] = await client.create_application_emoji(name=name, image=f.read())
						print(f"Uploaded button emoji :{name}:", flush=True)
				app_emojis.update(have)
			except Exception as e:
				print(f"Button emojis unavailable, using plain ones: {e}", flush=True)

		def button_emoji(kind: str):
			return app_emojis.get(f"btn_{kind}") or PLAIN_BUTTON_EMOJI[kind]

		async def read_page(resp, limit: int = 256 * 1024) -> str:
			"""The first `limit` bytes of a page. resp.content.read(n) only returns what has arrived
			so far, and some sites (vxreddit) send the page in pieces, so this reads on until the limit."""
			body = bytearray()
			async for chunk in resp.content.iter_chunked(64 * 1024):
				body += chunk
				if len(body) >= limit:
					break
			return bytes(body[:limit]).decode("utf-8", errors="replace")

		async def embed_problem(url: str, page: dict | None = None, origin: str | None = None, text_ok: bool = False) -> str | None:
			"""None if Discord would get a media embed from this fixer URL, else what went wrong.
			page, when given, gets the post's language as the fixer page states it (FxEmbed's <html lang>)
			and what media the post has ("video", "image" or None, for the Download button).
			origin is the site the link came from (the rule's domain)."""
			nonlocal http
			if http is None or http.closed:
				http = aiohttp.ClientSession(headers={"User-Agent": utils.PROBE_UA})
			try:
				async with http.get(url, timeout=aiohttp.ClientTimeout(total=10), max_redirects=5) as resp:
					# A fixer that can't get the post often redirects to the post itself. Instagram then
					# serves its login page, whose og:image would pass the media check below.
					if origin and resp.url.host and utils.matches_domain(resp.url.host, origin):
						return f"sent back to {resp.url.host} (it couldn't get the post)"
					if resp.status != 200:
						return f"HTTP {resp.status}"
					# kkinstagram-style fixers redirect Discordbot straight to the media file
					if resp.content_type.startswith(("image/", "video/")):
						if page is not None:
							page["media"] = resp.content_type.split("/")[0]
							page["rank"] = 3 if page["media"] == "video" else 2
						return None
					if "html" not in resp.content_type:
						return f"answered with {resp.content_type}"
					html = await read_page(resp)
					error = utils.fixer_error(html)
					if error:
						return f"it couldn't get the post ({utils.clip(error, 80)})"
					if page is not None:
						page["lang"] = utils.page_lang(html)
						page["media"] = utils.page_media(html)
						page["rank"] = utils.page_rank(html)
						video = utils.page_video_url(html)
						page["video_url"] = urllib.parse.urljoin(str(resp.url), video) if video else None
					if utils.has_embed_media(html) or (text_ok and utils.has_text_embed(html)):
						return None
					return "no image/video in its page (post not found or blocked)"
			except TimeoutError:
				return "timed out (10s)"
			except Exception as e:
				print(f"Probe failed for {url}: {e.__class__.__name__}", flush=True)
				return f"couldn't connect ({e.__class__.__name__})"

		async def resolve(url: str, rule: dict, steps: list) -> tuple[str | None, str | None]:
			"""(first fixer URL for url that embeds, its media kind), trying the rule's hosts in order.
			When none works on a site whose own embed works (Reddit, see utils.OWN_EMBED_SITES):
			(None, utils.KEEP_ORIGINAL). Each attempt goes into steps, for "Apps → Embed details"."""
			hit = fixed_cache.get(url)
			if hit and time.time() - hit[0] < 600:
				steps.append(f"✓ `{utils.host_of(hit[1])}`: worked for this link in the last 10 min, reused")
				return hit[1], hit[2]
			text_ok = utils.own_embed_works(rule)
			candidates = [(host, utils.fix_url(url, rule, host), "") for host in utils.rule_hosts(rule)]
			checked, pages = {}, {}
			if utils.x_status(url) and candidates:
				# Our FxEmbed translates through the private translator, so non-English posts go
				# there first. FxEmbed fixers (fixupx, ours) state the post's language in their page.
				first = candidates[0][1]
				pages[first] = {}
				checked[first] = await embed_problem(first, pages[first], rule.get("domain"), text_ok)
				lang = pages[first].get("lang")
				if utils.needs_translation(lang):
					candidates.insert(0, (FXEMBED_HOST, utils.translated_x_url(url, FXEMBED_HOST), f", translated from `{lang}`"))
			for host, candidate, note in candidates:
				if candidate not in checked:
					pages[candidate] = {}
					checked[candidate] = await embed_problem(candidate, pages[candidate], rule.get("domain"), text_ok)
				problem = checked[candidate]
				if problem is None:
					steps.append(f"✓ `{host}`: used{note}")
					media = pages[candidate].get("media")
					if len(fixed_cache) > 500:
						fixed_cache.clear()
					fixed_cache[url] = (time.time(), candidate, media)
					return candidate, media
				steps.append(f"✗ `{host}`: {problem}")
				print(f"Fixer {host} has no embed for {url}: {problem}", flush=True)
			if text_ok:
				# the site's own embed still works (a card at least), so the link stays as it is
				steps.append("✓ kept the original link: no fixer could show it, and its own embed works")
				return None, utils.KEEP_ORIGINAL
			return None, None

		async def run_tool(args: list[str], timeout: float) -> str | None:
			"""A program's output, or None when it failed or ran over timeout (it's killed then)."""
			proc = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
			try:
				out, _err = await asyncio.wait_for(proc.communicate(), timeout)
			except TimeoutError:
				return None
			finally:
				if proc.returncode is None:  # timed out, or the bot is stopping
					proc.kill()
			return out.decode(errors="replace") if proc.returncode == 0 else None

		async def shrink_video(path: str, max_bytes: int, folder: str, steps: list) -> str | None:
			"""A copy of the video at path that fits max_bytes (H.264 + AAC, which Discord plays
			everywhere), or None. One at a time and at low priority: the fixers run on the same Pi."""
			ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
			if not ffmpeg or not ffprobe:
				steps.append("✗ the video is over this server's upload limit, and ffmpeg isn't installed to make it smaller")
				return None
			seconds = await run_tool([ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path], 30)
			try:
				plan = utils.shrink_plan(float(seconds or 0), max_bytes)
			except ValueError:
				plan = None
			if not plan:
				steps.append("✗ the video is over this server's upload limit, and too long to make it fit")
				return None
			bitrate, width = plan
			small = os.path.join(folder, "small.mp4")
			nice = shutil.which("nice")
			async with shrink_slot:
				done = await run_tool([
					*([nice, "-n", "15"] if nice else []), ffmpeg, "-nostdin", "-v", "error", "-y", "-i", path,
					"-vf", f"scale='trunc(min({width},iw)/2)*2':-2", "-c:v", "libx264", "-preset", "veryfast",
					"-b:v", str(bitrate), "-maxrate", str(bitrate * 5 // 4), "-bufsize", str(bitrate * 2), "-pix_fmt", "yuv420p",
					"-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart", small,
				], SHRINK_TIMEOUT)
			if done is None or not os.path.isfile(small) or os.path.getsize(small) > max_bytes:
				steps.append("✗ the video is over this server's upload limit, and making it smaller didn't work")
				return None
			return small

		async def download_video(url: str, max_bytes: int, spoiler: bool, steps: list, why: str = "no fixer worked",
				shrink: bool = False) -> discord.File | None:
			"""Last resort when no fixer embeds a post: fetch its video with yt-dlp (a separate process,
			at most max_bytes and FALLBACK_TIMEOUT seconds) to attach to the repost. With shrink, one
			over max_bytes is re-encoded to fit (shrink_video: up to minutes, so only in the background)."""
			if max_bytes <= 0:
				return None
			fetch_max = max(max_bytes, SHRINK_SOURCE_MAX) if shrink else max_bytes
			with tempfile.TemporaryDirectory() as tmp:
				proc = await asyncio.create_subprocess_exec(
					sys.executable, "-m", "yt_dlp", "--quiet", "--no-warnings", "--no-playlist",
					"--max-filesize", str(fetch_max),
					"-f", f"b[ext=mp4][filesize<{max_bytes}]/b[filesize<{max_bytes}]/b[ext=mp4]/b",
					"-o", os.path.join(tmp, "video.%(ext)s"), "--print", "after_move:filepath", url,
					stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
				)
				try:
					out, err = await asyncio.wait_for(proc.communicate(), FALLBACK_TIMEOUT)
				except TimeoutError:
					proc.kill()
					await proc.wait()
					steps.append(f"✗ download fallback: timed out ({FALLBACK_TIMEOUT}s)")
					return None
				lines = out.decode(errors="replace").strip().splitlines()
				path = lines[-1] if lines else ""
				if proc.returncode != 0 or not path or not os.path.isfile(path):
					why = (err.decode(errors="replace").strip().splitlines() or ["no video, or over the upload limit"])[-1]
					steps.append(f"✗ download fallback: {utils.clip(why.removeprefix('ERROR: '), 150)}")
					return None
				size = os.path.getsize(path)
				shrunk = ""
				if size > max_bytes:
					if not shrink:
						steps.append("✗ download fallback: the video is over this server's upload limit")
						return None
					small = await shrink_video(path, max_bytes, tmp, steps)
					if not small:
						return None
					shrunk = f", made smaller from {size / 2**20:.1f} MB to fit"
					path, size = small, os.path.getsize(small)
				with open(path, "rb") as f:
					data = f.read()
			steps.append(f"📥 {why}, so the video was downloaded and attached ({size / 2**20:.1f} MB, yt-dlp{shrunk})")
			name = utils.link_key(url).replace(":", "_").replace("/", "_")[:60]
			return discord.File(io.BytesIO(data), filename=f"{name}{os.path.splitext(path)[1]}", spoiler=spoiler)

		async def fetch_file(urls: list[str], size_limit: int, filename: str, spoiler: bool, required_type: str | None = None) -> discord.File | None:
			"""The first of urls that downloads within size_limit, as a file named filename + its extension."""
			nonlocal http
			if http is None or http.closed:
				http = aiohttp.ClientSession(headers={"User-Agent": utils.PROBE_UA})
			for url in urls:
				try:
					async with http.get(url, timeout=aiohttp.ClientTimeout(total=40)) as resp:
						if resp.status != 200 or (resp.content_length or 0) > size_limit:
							continue
						if required_type and not resp.content_type.startswith(required_type):
							continue
						data = await resp.read()
						if len(data) > size_limit:
							continue
						ext = {"image/png": ".png", "image/webp": ".webp", "image/gif": ".gif", "video/mp4": ".mp4"}.get(resp.content_type, ".mp4" if "video" in resp.content_type else ".jpg")
						return discord.File(io.BytesIO(data), filename=f"{filename}{ext}", spoiler=spoiler)
				except Exception as e:
					print(f"Download failed for {url}: {e.__class__.__name__}", flush=True)
			return None

		async def x_media(url: str, room: int, size_limit: int):
			"""For an X link inside spoiler bars (Discord doesn't preview those): (files, embed, total)
			with the post's photos and videos from our FxEmbed's API, spoilered, so they can be
			revealed with a click. Each video is the best MP4 that fits the upload limit. None if
			it's not an X post, has no media, or nothing could be fetched."""
			status = utils.x_status(url)
			if not status or room <= 0:
				return None
			tweet = ((await get_json(f"{FXEMBED_API}/status/{status[1]}", {})) or {}).get("tweet") or {}
			plan = utils.x_media_plan(tweet, size_limit, room)
			if not plan:
				return None
			got = await asyncio.gather(*(fetch_file(urls, size_limit, f"x_{status[1]}_{i + 1}", True) for i, (_kind, urls) in enumerate(plan)))
			files = [f for f in got if f]
			if not files:
				return None
			author = tweet.get("author") or {}
			embed = discord.Embed(url=f"https://x.com/{status[0]}/status/{status[1]}", color=0x000000)
			if author.get("screen_name"):
				embed.set_author(name=f"{author.get('name') or author['screen_name']} (@{author['screen_name']})", url=f"https://x.com/{author['screen_name']}")
			if tweet.get("text"):
				embed.description = f"||{utils.clip(tweet['text'], 300)}||"
			total = len((tweet.get("media") or {}).get("all") or [])
			if total > len(files):
				embed.set_footer(text=f"+ {total - len(files)} more on X")
			return files, embed, total

		async def instafix_post(url: str) -> dict | None:
			"""InstaFix's JSON for an Instagram post (/api/p/<code>: media, username, caption and its
			English translation), or None."""
			code = utils.instagram_shortcode(url)
			if not INSTAFIX_API or not code:
				return None
			nonlocal http
			if http is None or http.closed:
				http = aiohttp.ClientSession(headers={"User-Agent": utils.PROBE_UA})
			try:
				async with http.get(f"{INSTAFIX_API}/api/p/{code}", timeout=aiohttp.ClientTimeout(total=10)) as resp:
					if resp.status != 200:
						return None
					return await resp.json(content_type=None)
			except Exception as e:
				print(f"InstaFix API failed for {code}: {e.__class__.__name__}", flush=True)
				return None

		def caption_embed(url: str, post: dict, spoiler: bool = False) -> discord.Embed:
			"""The card that goes with media the bot attaches itself (a carousel's photos, a reel's
			video): the @author, and the caption, or its English translation plus the original when
			InstaFix translated it. Its link is instagram.com, so the preview check skips it."""
			embed = discord.Embed(url=utils.instagram_url(url), color=0xE1306C)
			if post.get("username"):
				embed.set_author(name=f"@{post['username']}", url=f"https://www.instagram.com/{post['username']}/")
			caption = (post.get("caption") or "").strip()
			translated = (post.get("caption_translated") or "").strip()
			if translated:
				# InstaFix adds the English translation when the caption is in another language
				lang = post.get("caption_lang_name") or post.get("caption_lang")
				embed.description = (
					f"📑 Translated from {lang}\n\n{utils.clip(translated, 500)}"
					f"\n\n**Original:** {utils.clip(caption, 250)}"
				)
			elif caption:
				embed.description = utils.clip(caption, 300)
			if spoiler and embed.description:
				embed.description = f"||{embed.description}||"
			return embed

		def captions_cleared(message) -> bool:
			# The button stores this per-message choice in Discord, including across restarts.
			return any((getattr(item, "custom_id", None) or "").startswith("clearcaptiondone:")
				for row in getattr(message, "components", []) for item in getattr(row, "children", []))

		def without_caption(embed):
			"""An editable rich card without its caption; retain author, media and gallery counts."""
			data = embed.to_dict()
			for key in ("title", "description", "fields", "provider", "video"):
				data.pop(key, None)
			data["type"] = "rich"
			if embed.type == "image" and not data.get("image") and data.get("thumbnail"):
				data["image"] = data.pop("thumbnail")
			clean = discord.Embed.from_dict(data)
			return clean if len(clean) or clean.image.url or clean.thumbnail.url else None

		async def instagram_gallery(url: str, room: int, size_limit: int, spoiler: bool = False):
			"""For an Instagram carousel: (files, embed, total items), so the repost carries the
			real photos and videos, in order, as a Discord gallery instead of one grid image
			(videos play inline). Items over the upload limit are left out and counted in the
			footer. With spoiler (the link was inside ||spoiler bars||) the files are spoilered and so
			is the caption, and single posts get this too (Discord doesn't preview a spoilered link).
			None for single photos and reels otherwise, or when INSTAFIX_API isn't set."""
			code = utils.instagram_shortcode(url)
			if not INSTAFIX_API or not code or room <= 0:
				return None
			post = await instafix_post(url)
			if not post:
				return None
			media = [m for m in post.get("media") or [] if m.get("type") in ("image", "video") and m.get("url")]
			# single posts too when spoilered: Discord doesn't preview a link inside spoiler bars
			if len(media) < (1 if spoiler else 2):
				return None
			exts = {"image/png": ".png", "image/webp": ".webp", "video/mp4": ".mp4"}

			async def download(i, item):
				video = item["type"] == "video"
				try:
					async with http.get(item["url"], timeout=aiohttp.ClientTimeout(total=40 if video else 20)) as resp:
						if resp.status != 200 or (resp.content_length or 0) > size_limit:
							return None
						data = await resp.read()
						if len(data) > size_limit:
							return None
						ext = exts.get(resp.content_type, ".mp4" if video else ".jpg")
						return discord.File(io.BytesIO(data), filename=f"{code}_{i + 1}{ext}", spoiler=spoiler)
				except Exception as e:
					print(f"{item['type'].title()} download failed for {code}: {e.__class__.__name__}", flush=True)
					return None

			got = await asyncio.gather(*(download(i, m) for i, m in enumerate(media[:room])))
			files = [f for f in got if f]
			if not files:
				return None
			embed = caption_embed(url, post, spoiler)
			# what isn't attached: too big to upload, failed to download, or past the 10-file cap
			missing = [m["type"] for m, f in zip(media, got, strict=False) if not f] + [m["type"] for m in media[room:]]
			parts = []
			for kind, word in (("image", "photo"), ("video", "video")):
				n = missing.count(kind)
				if n:
					parts.append(f"{n} {word}{'s' if n > 1 else ''}")
			if parts:
				embed.set_footer(text=f"+ {' and '.join(parts)} on Instagram")
			return files, embed, len(media)

		async def get_json(endpoint: str, params: dict):
			"""GET endpoint?params and parse JSON (whatever its content type), or None."""
			nonlocal http
			if http is None or http.closed:
				http = aiohttp.ClientSession(headers={"User-Agent": utils.PROBE_UA})
			try:
				async with http.get(endpoint, params=params, timeout=aiohttp.ClientTimeout(total=8)) as resp:
					return await resp.json(content_type=None) if resp.status == 200 else None
			except Exception as e:
				print(f"Request failed for {endpoint}: {e.__class__.__name__}", flush=True)
				return None

		async def song_name(platform: str, sid: str) -> str | None:
			"""'Artist Title' for a song, from the platform's own public metadata."""
			nonlocal http
			if platform == "apple":
				data = await get_json("https://itunes.apple.com/lookup", {"id": sid, "country": APPLE_COUNTRY})
				hit = (data or {}).get("results") or []
				return f"{hit[0].get('artistName', '')} {hit[0].get('trackName', '')}".strip() if hit else None
			if platform == "ytmusic":
				data = await get_json("https://www.youtube.com/oembed", {"url": f"https://www.youtube.com/watch?v={sid}", "format": "json"})
				if not data:
					return None
				artist = (data.get("author_name") or "").removesuffix(" - Topic")
				title = data.get("title") or ""
				return utils.clean_song(title if artist.lower() in title.lower() else f"{artist} {title}")
			# Spotify: its track page names the song (og:title) and the artist (music:musician_description)
			if http is None or http.closed:
				http = aiohttp.ClientSession(headers={"User-Agent": utils.PROBE_UA})
			try:
				async with http.get(f"https://open.spotify.com/track/{sid}", timeout=aiohttp.ClientTimeout(total=8)) as resp:
					html = await read_page(resp) if resp.status == 200 else ""
			except Exception as e:
				print(f"Spotify page failed for {sid}: {e.__class__.__name__}", flush=True)
				return None
			title = utils.meta_content(html, "og:title")
			artist = utils.meta_content(html, "music:musician_description") or ""
			return f"{artist} {title}".strip() if title else None

		async def music_links(url: str, steps: list) -> list[tuple[str, str]] | None:
			"""Buttons for a single-song link on the other platforms, or None if the song can't be named."""
			platform, sid = utils.music_track(url)
			song = await song_name(platform, sid)
			if not song:
				steps.append("✗ 🎵 couldn't read the song's name, so no buttons for other platforms")
				return None
			apple_url = None
			if platform != "apple":
				data = await get_json("https://itunes.apple.com/search", {"term": song, "entity": "song", "limit": 1, "country": APPLE_COUNTRY})
				hit = (data or {}).get("results") or []
				apple_url = hit[0].get("trackViewUrl") if hit else None
			steps.append(f"🎵 “{song}”: buttons for the other platforms{'' if apple_url or platform == 'apple' else ' (not found on Apple Music)'}")
			return utils.music_buttons(url, platform, song, apple_url)

		async def fix_links(message, user_message):
			links = utils.find_links(user_message, url_rules)[:5]
			music = utils.find_music_links(user_message)[:2]
			if not (links or music) or message.flags.suppress_embeds:
				return
			limit = message.guild.filesize_limit
			if sum(a.size for a in message.attachments) > limit:
				return
			unique = {url: rule for _s, _e, url, rule in links}
			steps = {u: [] for u in [*unique, *music]}
			marker = asyncio.create_task(mark_working(message))
			try:
				fixed_any, sent = await repost_fixed(message, user_message, links, unique, limit, steps, music)
			finally:
				marker.cancel()
			remember_details(steps, message.id, sent.id if sent else None)
			if not fixed_any and not unique:
				await set_reaction(message, None)  # only song links, and none could be named: leave it be
			elif not fixed_any:
				await set_reaction(message, FAILED)  # left as is; Apps → Embed details says why
			elif sent is None:
				await set_reaction(message, None)  # nothing was reposted, so the original stays: clear ⏳
			return sent

		async def mark_working(message):
			"""⏳ on the poster's message, only if fixing takes a moment."""
			await asyncio.sleep(SHOW_WORKING_AFTER)
			try:
				await message.add_reaction(WORKING)
			except discord.HTTPException:
				pass

		async def set_reaction(message, emoji):
			try:
				await message.remove_reaction(WORKING, client.user)
				if emoji:
					await message.add_reaction(emoji)
			except discord.HTTPException:
				pass

		def remember_details(steps, *message_ids):
			for mid in message_ids:
				if mid:
					fix_details[mid] = steps
			while len(fix_details) > DETAILS_KEPT:
				fix_details.pop(next(iter(fix_details)))

		async def video_plays(video_url: str) -> bool:
			"""True if a page's video link really serves a video. uuinstagram's /videos/ link, for
			one, redirects to the reel's cover JPEG when Instagram withholds the video."""
			nonlocal http
			if http is None or http.closed:
				http = aiohttp.ClientSession(headers={"User-Agent": utils.PROBE_UA})
			try:
				async with http.get(video_url, headers={"Range": "bytes=0-1023"}, timeout=aiohttp.ClientTimeout(total=15), max_redirects=5) as resp:
					return resp.status in (200, 206) and resp.content_type.startswith("video/")
			except Exception:
				return False

		async def shown(candidate: str, rule: dict) -> tuple[int | None, str | None]:
			"""(how much this fixer's page really shows Discord: utils.RANK_NAMES, or None when it
			doesn't work, what went wrong). A page that claims a video Discord can't play counts as
			a bare text card, since that's all Discord shows for it."""
			page = {}
			problem = await embed_problem(candidate, page, rule.get("domain"), utils.own_embed_works(rule))
			if problem is not None:
				return None, problem
			rank = page.get("rank", 0)
			if rank == 3 and page.get("video_url") and not await video_plays(page["video_url"]):
				return 1, None
			return rank, None

		async def next_fixer(url: str, rule: dict, current: str, steps: list) -> str | None:
			"""After Discord showed no preview for current: the rule's next fixer that works and shows
			at least as much as current would (never a cover image or a bare card in place of a
			video), or for a site whose own embed works (Reddit) the original link. None if neither."""
			hosts = utils.rule_hosts(rule)
			host = utils.host_of(current)
			have, _ = await shown(current, rule)  # None: current doesn't answer us either
			for other in hosts[hosts.index(host) + 1:] if host in hosts else []:
				candidate = utils.fix_url(url, rule, other)
				rank, problem = await shown(candidate, rule)
				if rank is None:
					steps.append(f"✗ `{other}`: {problem}")
				elif have is not None and rank < have:
					steps.append(f"✗ `{other}`: shows only {utils.RANK_NAMES[rank]}, `{host}` has {utils.RANK_NAMES[have]}")
				else:
					steps.append(f"↻ switched to `{other}`")
					print(f"Switched {url} from {host} to {other} (no preview from Discord)", flush=True)
					return candidate
			if utils.own_embed_works(rule):
				steps.append("↻ switched back to the original link (its own embed)")
				return url
			return None

		async def better_fixer(url: str, rule: dict, current: str, steps: list) -> tuple[str | None, int | None]:
			"""(another of the rule's fixers that really shows more of this post than current does (a
			playable video over an image, an image over a text card) or None, how much the link shows
			then: utils.RANK_NAMES, None when current doesn't answer the check). Asked after the repost
			is out, so the first fixer that works never holds it up: Instagram sometimes gives ours
			only a reel's cover frame while another fixer still gets the video. Nothing changes when
			current already shows the video or doesn't answer the check."""
			hosts = utils.rule_hosts(rule)
			host = utils.host_of(current)
			have, _ = await shown(current, rule)
			if have is None or have >= 3 or host not in hosts or len(hosts) < 2:
				return None, have
			best, best_rank = None, have
			for other in hosts:
				if other == host:
					continue
				candidate = utils.fix_url(url, rule, other)
				rank, _ = await shown(candidate, rule)
				if rank is not None and rank > best_rank:
					best, best_rank = candidate, rank
					if rank >= 3:
						break
			if best:
				steps.append(f"⬆️ `{utils.host_of(best)}` shows {utils.RANK_NAMES[best_rank]} where `{host}` showed {utils.RANK_NAMES[have]}: switched to it")
				print(f"Switched {url} from {host} to {utils.host_of(best)} (rank {have} -> {best_rank})", flush=True)
			return best, best_rank

		def in_background(coro):
			task = asyncio.create_task(coro)
			watch_tasks.add(task)  # kept, so it isn't garbage-collected while running
			task.add_done_callback(watch_tasks.discard)

		async def apply_better(webhook, message_id: int, content: str, watched: dict, rules: dict, steps: dict, thread,
				room: int = 0, attachments=()) -> str | None:
			"""Switch the repost's links to better fixers where there are any (better_fixer). An
			Instagram reel that no fixer shows the video of (Instagram gives them all only the cover
			frame) gets the video downloaded with yt-dlp and attached instead, within room bytes,
			one per repost, with the link's still-image preview hidden; that link then leaves
			watched. Returns the repost's text afterwards, or None when it was deleted or edited
			meanwhile."""
			found = await asyncio.gather(*(better_fixer(u, rules[u], f, steps[u]) for u, f in watched.items()))
			new, files, cards = content, [], []
			for (url, fixed), (better, rank) in zip(list(watched.items()), found):
				if better:
					new = new.replace(fixed, better)
					watched[url] = fixed = better
				if rank is not None and rank < 3 and utils.instagram_reel(url) and not files:
					video = await download_video(url, room, False, steps[url], why="no fixer had the reel's video, only its cover", shrink=True)
					if video:
						files.append(video)
						new = new.replace(fixed, f"<{fixed}>")
						del watched[url]
						# the hidden preview carried the caption (and its translation): keep it as a card
						post = await instafix_post(url)
						if post and (post.get("caption") or post.get("username")):
							cards.append(caption_embed(url, post))
						print(f"Attached the video of {url} (no fixer had it)", flush=True)
			if new == content and not files:
				return content
			where = {"thread": thread} if thread else {}
			try:
				current = await webhook.fetch_message(message_id, **where)
				if current.content != content:
					return None  # edited with "Edit repost": leave it alone
				if files:
					if captions_cleared(current):
						cards = [clean for card in cards if (clean := without_caption(card)) is not None]
					extra = {"embeds": cards} if cards else {}
					await webhook.edit_message(message_id, content=new, attachments=[*attachments, *files], **extra, **where)
				else:
					await webhook.edit_message(message_id, content=new, **where)
			except discord.HTTPException as e:
				print(f"Couldn't update repost {message_id}: {e}", flush=True)
				return None
			return new

		async def replace_cover(webhook, sent, url: str, covers: set, room: int, steps: dict, thread) -> str:
			"""For a spoilered reel posted with only its cover (a spoilered link has no preview, so its
			media is attached, and Instagram gave InstaFix just the cover): put the video there
			instead, spoilered like the cover. The text, card and buttons stay as they are.
			"attached", "failed" (no video to be had) or "skipped" (deleted, or the cover is gone)."""
			spoiler = all(name.startswith("SPOILER_") for name in covers)
			video = await download_video(url, room, spoiler, steps[url], why="Instagram gave only the reel's cover", shrink=True)
			if not video:
				return "failed"
			where = {"thread": thread} if thread else {}
			try:
				current = await webhook.fetch_message(sent.id, **where)
				keep = [a for a in current.attachments if a.filename not in covers]
				if len(keep) == len(current.attachments):
					return "skipped"  # the cover isn't there any more
				await webhook.edit_message(sent.id, attachments=[*keep, video], **where)
				print(f"Replaced the spoilered cover of {url} with its video", flush=True)
			except discord.HTTPException as e:
				print(f"Couldn't update repost {sent.id}: {e}", flush=True)
				return "skipped"
			return "attached"

		async def after_repost(webhook, sent, watched: dict, rules: dict, steps: dict, thread, room: int = 0):
			"""In the background after a repost: better fixers (or the reel's video attached) first,
			then the preview check."""
			content = await apply_better(webhook, sent.id, sent.content, watched, rules, steps, thread, room, getattr(sent, "attachments", None) or [])
			if content is not None and watched:
				await watch_embeds(webhook, sent, watched, rules, steps, thread, content=content)

		async def watch_embeds(webhook, sent, watched: dict, rules: dict, steps: dict, thread,
				first_wait: float | None = None, own: set | None = None, content: str | None = None) -> str:
			"""Make sure Discord previewed the repost's fixed links. watched maps each original
			link to the fixer URL in the repost. For one without a preview (or with Instagram's
			login page, what a fixer's redirect gives), the URL is edited so Discord fetches it
			again; if that fails too, the next fixer is used.
			Returns "fine" (previewed at the first look), "fixed", "failed" or "skipped" (deleted or
			edited meanwhile). own: URLs of embeds the bot attached itself (a gallery's). content: the
			repost's text when it was just edited (apply_better), else sent.content."""
			content = content if content is not None else sent.content
			own = {e.url for e in sent.embeds} if own is None else own
			where = {"thread": thread} if thread else {}
			for attempt in range(EMBED_RETRIES + 1):
				await asyncio.sleep(EMBED_CHECK_AFTER if attempt or first_wait is None else first_wait)
				try:
					current = await webhook.fetch_message(sent.id, **where)
				except discord.HTTPException:
					return "skipped"  # deleted, or Discord unreachable
				if current.content != content:
					return "skipped"  # edited with "Edit repost": leave it alone
				embeds = [e.to_dict() for e in current.embeds if e.url not in own]
				missing = {u: f for u, f in watched.items() if not utils.preview_ok(f, embeds, len(watched) == 1)}
				for url in watched.keys() - missing.keys():
					if attempt:
						steps[url].append("✓ Discord showed the preview this time")
				if not missing:
					return "fixed" if attempt else "fine"
				if attempt == EMBED_RETRIES:
					for url in missing:
						steps[url].append("✗ Discord still showed no preview")
					return "failed"
				for url, fixed in missing.items():
					if attempt == 0:
						steps[url].append(f"↻ Discord showed no preview for `{utils.host_of(fixed)}` after {EMBED_CHECK_AFTER}s: asked it again")
						new = utils.recrawl_url(fixed)
					else:
						new = await next_fixer(url, rules[url], fixed, steps[url])
					if new:
						content = content.replace(fixed, new)
						watched[url] = new
					else:
						steps[url].append("✗ no other fixer works for it")
						del watched[url]
				if not watched:
					return "failed"
				try:
					await webhook.edit_message(sent.id, content=content, **where)
				except discord.HTTPException as e:
					print(f"Couldn't edit repost {sent.id} for a new preview: {e}", flush=True)
					return "skipped"
			return "failed"

		async def repost_fixed(message, user_message, links, unique, limit, steps, music):
			"""Repost with fixed links and buttons for song links. Returns (fixed_any, the repost or None)."""
			results, songs = await asyncio.gather(
				asyncio.gather(*(resolve(u, r, steps[u]) for u, r in unique.items())),
				asyncio.gather(*(music_links(u, steps[u]) for u in music)),
			)
			song_buttons = {u: b for u, b in zip(music, songs) if b}
			chosen = {u: fixed for u, (fixed, _media) in zip(unique, results) if fixed}
			media = {u: kind for u, (_fixed, kind) in zip(unique, results)}
			# Reddit links no fixer could show stay as they are (Discord's own card)
			kept = {u for u, kind in media.items() if kind == utils.KEEP_ORIGINAL}

			# One multi-photo Instagram post per message becomes a real gallery (attachments cap at 10).
			# A link inside ||spoiler bars|| gets spoilered files, or the photos would show openly.
			spoilered = {url for start, _e, url, _r in links if utils.in_spoiler(user_message, start)}
			# Discord doesn't preview a link inside spoiler bars, so a spoilered post's media is attached
			# (spoilered) for any Instagram or X post, not just carousels.
			gallery, gallery_url = None, None
			for url in unique:
				source = INSTAFIX_API
				gallery = await instagram_gallery(url, 10 - len(message.attachments), limit, url in spoilered)
				if not gallery and url in spoilered:
					source = FXEMBED_API
					gallery = await x_media(url, 10 - len(message.attachments), limit)
				if gallery:
					gallery_url = url
					steps[url].append(f"📷 attached {len(gallery[0])} of {gallery[2]} photos/videos (via `{utils.host_of(source)}`)")
					# the media is attached, so the link itself shouldn't embed too: <> stops Discord
					# previewing it, and it shows our fixer's address like every other repost
					chosen[url] = f"<{utils.fix_url(url, {}, utils.host_of(INSTAFIX_API))}>" if source == INSTAFIX_API else f"<{chosen.get(url, url)}>"
					break
			# Last resort for a post no fixer could embed: attach its video (one per message, to stay quick).
			# The link is then kept from embedding, since all it would show is a login page or an error.
			room = limit - sum(a.size for a in message.attachments)
			fallback = None
			for url in unique:
				# also for a spoilered link no gallery covered: its preview wouldn't show anyway
				if not gallery and url not in kept and (url not in chosen or url in spoilered):
					fallback = await download_video(url, room, url in spoilered, steps[url])
					if fallback:
						chosen[url] = f"<{chosen.get(url, url)}>"
						break
			if not chosen and not song_buttons:
				# no fixer works right now: leave the original alone (it gets ⚠️, Reddit included)
				return False, None
			transformed = utils.rewrite_links(user_message, links, chosen)
			# 🔁 for posts someone already shared here, linking to that first repost
			keys = {utils.link_key(u) for u in [*chosen, *song_buttons]}
			keys.update(utils.link_key(u) for u in utils.find_youtube_links(user_message))
			for key, (jump_url, name, posted_at) in seen_links.earlier(message.guild.id, keys).items():
				# [text](<url>): a bare message link makes Discord preview the whole earlier repost (embed and all)
				transformed += f"\n-# 🔁 [posted before](<{jump_url}>) by {discord.utils.escape_markdown(name)} <t:{posted_at}:R>"
			ref = message.reference.resolved if message.reference else None
			if isinstance(ref, discord.Message):
				transformed = f"-# ↪ replying to [{ref.author.display_name}]({ref.jump_url})\n{transformed}"
			if len(transformed) > 2000:
				steps[next(iter(steps))].append("✗ the fixed message would be over 2000 characters, so it wasn't reposted")
				return True, None
			try:
				ch = message.channel.parent if isinstance(message.channel, discord.Thread) else message.channel
				webhooks = await ch.webhooks()
				webhook = discord.utils.get(webhooks, name="IG Cleaner")
				if not webhook:
					webhook = await ch.create_webhook(name="IG Cleaner")
				kwargs = {"username": utils.webhook_name(message.author.display_name), "avatar_url": message.author.display_avatar.url}
				if isinstance(message.channel, discord.Thread):
					kwargs["thread"] = message.channel

				def buttons_view():
					view = discord.ui.View(timeout=None)
					# Instagram and X links get a button to the post itself (2x speed, replies, the rest of a long carousel)
					buttons = [(u, utils.open_button(u)) for u in unique if u in chosen]
					for url, (site, link) in [(u, b) for u, b in buttons if b][:4]:
						label = f"All {gallery[2]}" if url == gallery_url and gallery[2] > len(gallery[0]) else None
						view.add_item(discord.ui.Button(label=label, emoji=button_emoji(site), url=link))
						# the photos of a gallery are attached already, so it doesn't get a Download button
						download = None if url == gallery_url else utils.download_link(url, media.get(url), FXEMBED_HOST, INSTAFIX_API, chosen.get(url))
						if download:
							view.add_item(discord.ui.Button(emoji=button_emoji("download"), url=download))
					# ↩️ puts the original links back (Discord's own embed) when the fixed one isn't wanted
					if any(not chosen[u].startswith("<") for u in chosen):
						view.add_item(discord.ui.Button(emoji="↩️", style=discord.ButtonStyle.secondary,
							custom_id=f"revert:{message.author.id}"))
					if any(utils.instagram_shortcode(u) for u in chosen):
						view.add_item(discord.ui.Button(emoji="🧹", style=discord.ButtonStyle.secondary,
							custom_id=f"clearcaption:{message.author.id}"))
					for buttons in song_buttons.values():
						for platform, link in buttons:
							view.add_item(discord.ui.Button(emoji=button_emoji(platform), url=link))
					view.add_item(discord.ui.Button(
						emoji="🗑️",
						style=discord.ButtonStyle.danger,
						custom_id=f"dellink:{message.author.id}",
					))
					return view

				async def send():
					files = [await a.to_file(spoiler=a.is_spoiler()) for a in message.attachments]
					if gallery:
						files += [discord.File(io.BytesIO(f.fp.getvalue()), filename=f.filename, spoiler=f.spoiler) for f in gallery[0]]
						kwargs["embed"] = gallery[1]
					if fallback:
						files.append(discord.File(io.BytesIO(fallback.fp.getvalue()), filename=fallback.filename, spoiler=fallback.spoiler))
					return await webhook.send(transformed, view=buttons_view(), files=files, wait=True, **kwargs)

				try:
					sent = await send()
				except discord.HTTPException as e:
					if not app_emojis or "emoji" not in str(e).lower():
						raise
					# Discord refused the logo emojis: use the plain ones from now on
					print(f"Logo emojis rejected, switching to plain ones: {e}", flush=True)
					app_emojis.clear()
					sent = await send()
			except discord.HTTPException as e:
				print(f"Link repost failed in #{message.channel}: {e}", flush=True)
				steps[next(iter(steps))].append(f"✗ reposting failed: {e}")
				return True, None
			# Send first, delete second: if the delete fails, drop the repost instead of losing the message.
			try:
				await message.delete()
			except discord.HTTPException as e:
				if not isinstance(e, discord.NotFound):
					print(f"Couldn't delete original in #{message.channel}: {e}", flush=True)
				await sent.delete()
				return True, None
			seen_links.remember(message.guild.id, keys, sent.id, sent.jump_url, message.author.display_name)
			repost_owners.add(sent.id, message.author.id)
			# links Discord should preview: fixed ones shown openly (not <suppressed>, spoilered or a gallery's)
			watched = {u: f for u, f in chosen.items() if not f.startswith("<") and u not in spoilered and u != gallery_url}
			if watched:
				# room for a reel's video, unless a gallery or the download fallback already went with it
				spare = 0 if (gallery or fallback) else room - sum(a.size for a in getattr(sent, "attachments", None) or [])
				in_background(after_repost(webhook, sent, watched, unique, steps, kwargs.get("thread"), spare))
			# a spoilered reel that went out with only its cover gets its video
			if gallery and gallery_url in spoilered and utils.instagram_reel(gallery_url):
				covers = {f.filename for f in gallery[0]}
				if not any(name.endswith(".mp4") for name in covers):
					in_background(replace_cover(webhook, sent, gallery_url, covers, room, steps, kwargs.get("thread")))
			return True, sent

		async def note_youtube_reposts(message, text):
			"""Track videos even when no link fixer is needed; leave the original post intact."""
			keys = {utils.link_key(url) for url in utils.find_youtube_links(text)}
			if not keys or message.flags.suppress_embeds:
				return
			earlier = seen_links.earlier(message.guild.id, sorted(keys))
			# Record the original before sending any notice, including when replies aren't allowed.
			seen_links.remember(message.guild.id, keys, message.id, message.jump_url, message.author.display_name)
			notices, linked = [], set()
			for jump_url, name, posted_at in earlier.values():
				if jump_url == message.jump_url or jump_url in linked:
					continue
				linked.add(jump_url)
				notices.append(f"-# 🔁 [posted before](<{jump_url}>) by {discord.utils.escape_markdown(name)} <t:{posted_at}:R>")
			if notices:
				try:
					await message.reply(utils.fit_items(notices, 2000, sep="\n"), mention_author=False,
						allowed_mentions=discord.AllowedMentions.none(), suppress_embeds=True)
				except discord.HTTPException as error:
					print(f"YouTube repost notice failed in #{message.channel}: {error}", flush=True)

		@client.event
		async def on_message(message):
			if message.author==client.user:
				return

			username = str(message.author.name)
			user_message = str(message.content) if message.content else "<no message>"
			channel = str(message.channel)

			if user_message.startswith('\\'):
				return

			if (message.reference and message.guild and not message.webhook_id and not message.author.bot
					and utils.fixlink_command(user_message)):
				await fixlink_reply(message)
				return

			if not message.webhook_id and not message.author.bot and message.guild:
				if await reaction_from_message(message):
					return
				sent = await fix_links(message, user_message)
				if sent is None:
					await note_youtube_reposts(message, user_message)

			if user_message[0] == '.':
				rest = user_message[1:].strip()
				cmd = rest.split()[0].lower() if rest else ""
				if cmd in ("hello", "hey", "hi", "yo", "sup", "wassup", "hola", "inspire", "motivate") or "depressed" in rest.lower():
					print(f"{username} said: '{user_message}' in {channel}")
					user_message = user_message[1:]
					await send_message(message, user_message, False)

		async def fixlink_reply(message):
			"""A reply saying "fixlink": fix the replied-to message's links, show the result for a
			few seconds, and remove the "fixlink" message so the chat stays clean."""
			ref = message.reference.resolved
			if not isinstance(ref, discord.Message):
				try:
					ref = await message.channel.fetch_message(message.reference.message_id)
				except discord.HTTPException:
					ref = None
			_, fixer = utils.fixlink_command(message.content)
			async with message.channel.typing():
				if not ref:
					result = "I can't find the message you replied to."
				elif fixer:
					result = await switch_fixer(ref, fixer)
				else:
					result = await fix_one(ref, "fixlink reply")
			try:
				await message.delete()
			except discord.HTTPException:
				pass
			try:
				await message.channel.send(f"-# 🔧 {result}", delete_after=8, allowed_mentions=discord.AllowedMentions.none())
			except discord.HTTPException:
				pass

		@client.event
		async def on_raw_message_delete(payload):
			await reaction_tracker.delete_messages([payload.message_id])
			seen_links.forget(payload.message_id)  # a deleted repost no longer counts as posted before
			repost_owners.forget(payload.message_id)
			reverted_links.forget(payload.message_id)
			hall_of_fame.forget(payload.message_id)

		@client.event
		async def on_raw_bulk_message_delete(payload):
			await reaction_tracker.delete_messages(payload.message_ids)
			for message_id in payload.message_ids:
				seen_links.forget(message_id)
				repost_owners.forget(message_id)

		@client.event
		async def on_guild_channel_delete(channel):
			await reaction_tracker.delete_channel(channel.id)
			for thread in getattr(channel, "threads", []):
				await reaction_tracker.delete_channel(thread.id)

		@client.event
		async def on_raw_thread_delete(payload):
			await reaction_tracker.delete_channel(payload.thread_id)

		# Raw events also cover messages outside Discord.py's in-memory message cache.
		@client.event
		async def on_raw_reaction_add(payload):
			await reaction_tracker.on_reaction(payload)

		@client.event
		async def on_raw_reaction_remove(payload):
			await reaction_tracker.on_reaction(payload)

		@client.event
		async def on_raw_reaction_clear(payload):
			await reaction_tracker.on_reaction(payload)

		@client.event
		async def on_raw_reaction_clear_emoji(payload):
			await reaction_tracker.on_reaction(payload)

		@client.event
		async def on_interaction(interaction: discord.Interaction):
			if not interaction.data or "custom_id" not in interaction.data:
				return
			cid = interaction.data["custom_id"]
			if not cid.startswith(("dellink:", "revert:", "redo:", "clearcaption:", "clearcaptiondone:")):
				return
			author_id = int(cid.split(":", 1)[1])
			if interaction.user.id != author_id and not interaction.user.guild_permissions.manage_messages:
				await interaction.response.send_message("Only the poster or a mod can do that.", ephemeral=True)
				return
			if cid.startswith(("clearcaption:", "clearcaptiondone:")):
				await clear_caption(interaction)
				return
			if cid.startswith(("revert:", "redo:")):
				await revert_repost(interaction, redo=cid.startswith("redo:"))
				return
			await interaction.response.defer()
			await interaction.message.delete()

		async def clear_caption(interaction):
			"""Clear Instagram captions without throwing away an embedded or attached video."""
			await interaction.response.defer(ephemeral=True, thinking=True)
			files = []
			try:
				message = interaction.message
				webhook = await client.fetch_webhook(message.webhook_id)
				where = {"thread": message.channel} if isinstance(message.channel, discord.Thread) else {}
				current = await webhook.fetch_message(message.id, **where)
				content = current.content
				attachments = list(current.attachments)
				room = interaction.guild.filesize_limit - sum(a.size for a in attachments)
				embeds, hidden, changed = [], set(), False
				for embed in current.embeds:
					url = embed.url or ""
					rule = utils.fixer_rule(url, url_rules)
					original = utils.original_link(url, rule) if rule else url
					code = utils.instagram_shortcode(original)
					if not code:
						if embed.type not in (None, "rich") or embed.video.url:
							raise ValueError("This message has another generated preview. Its caption can't be cleared safely without changing that preview.")
						embeds.append(embed)
						continue
					original = utils.instagram_url(original)
					changed |= bool(embed.title or embed.description or embed.fields)
					if embed.video.url or embed.type == "video":
						if room <= 0 or len(attachments) + len(files) >= 10:
							raise ValueError("There isn't room to keep the video as an attachment. The post was left unchanged.")
						file = await fetch_file([embed.video.url], room, f"ig_{code}", False, required_type="video/") if embed.video.url else None
						if not file:
							file = await download_video(original, room, False, [], why="clearing the caption")
						if not file:
							raise ValueError("Couldn't keep the video within this server's upload limit. The caption and video were left unchanged.")
						files.append(file)
						room -= file.fp.getbuffer().nbytes
						hidden.add(code)
						changed = True
					else:
						clean = without_caption(embed)
						if clean is not None:
							embeds.append(clean)
				if not changed:
					raise ValueError("No Instagram caption is showing. If the preview is still loading, try again once it appears.")
				if hidden:
					# Suppress just the Instagram links whose videos are now retained as files.
					rules = [{"domain": "instagram.com"}] + [{"domain": h} for r in url_rules
						if utils.matches_domain(r["domain"], "instagram.com") for h in utils.rule_hosts(r)]
					matched = set()
					for start, end, url, _ in reversed(utils.find_links(content, rules)):
						rule = utils.fixer_rule(url, url_rules)
						original = utils.original_link(url, rule) if rule else url
						code = utils.instagram_shortcode(original)
						if code in hidden:
							content = content[:start] + f"<{url}>" + content[end:]
							matched.add(code)
					if matched != hidden:
						raise ValueError("Couldn't isolate the video's preview link safely. The post was left unchanged.")
				if len(content) > 2000:
					raise ValueError("Keeping the video would exceed Discord's message length limit. The post was left unchanged.")
				view = discord.ui.View.from_message(current, timeout=None)
				for item in view.children:
					if (getattr(item, "custom_id", None) or "").startswith(("clearcaption:", "clearcaptiondone:")):
						item.custom_id = f"clearcaptiondone:{interaction.data['custom_id'].split(':', 1)[1]}"
				# Downloads can take time: refuse to overwrite a simultaneous edit or another click.
				latest = await webhook.fetch_message(message.id, **where)
				if latest.content != current.content or captions_cleared(latest) != captions_cleared(current):
					raise ValueError("The repost changed while the media was loading. Try again on the updated message.")
				await webhook.edit_message(message.id, content=content, embeds=embeds,
					attachments=[*attachments, *files], view=view, allowed_mentions=discord.AllowedMentions.none(), **where)
				for steps in (fix_details.get(message.id) or {}).values():
					steps.append(f"🧹 Instagram caption cleared by {interaction.user.display_name}")
				await interaction.followup.send("🧹 Caption cleared; the media is kept.", ephemeral=True)
			except ValueError as error:
				await interaction.followup.send(str(error), ephemeral=True)
			except discord.HTTPException as error:
				await interaction.followup.send(f"Couldn't clear the caption: {error.text or error.status}", ephemeral=True)
			finally:
				for file in files:
					file.close()
					file.fp.close()

		async def revert_repost(interaction, redo=False):
			"""↩️ on a repost: put the original links back (instagram.com, x.com, reddit.com...), so
			Discord shows its own embed; the button turns into ↪️, which puts the fixed links back."""
			message = interaction.message
			if redo:
				pairs = reverted_links.pop(message.id) or []
				content = utils.redo_links(message.content, pairs)
				nothing = "There's nothing to redo here."
			else:
				content, pairs = utils.revert_links(message.content, url_rules)
				nothing = "There's no fixed link left to revert."
			if content == message.content:
				await interaction.response.send_message(nothing, ephemeral=True)
				return
			owner = interaction.data["custom_id"].split(":", 1)[1]
			view = discord.ui.View.from_message(message, timeout=None)
			items = list(view.children)
			view.clear_items()
			for item in items:  # same buttons in the same order, with ↩️ and ↪️ swapped
				if (getattr(item, "custom_id", None) or "").startswith(("revert:", "redo:")):
					item = discord.ui.Button(emoji="↩️" if redo else "↪️", style=discord.ButtonStyle.secondary,
						custom_id=f"{'revert' if redo else 'redo'}:{owner}")
				view.add_item(item)
			await interaction.response.edit_message(content=content, view=view)
			if not redo:
				reverted_links.save(message.id, pairs)
			what = "↪️ fixed links put back" if redo else "↩️ reverted to the original link"
			for url_steps in (fix_details.get(message.id) or {}).values():
				url_steps.append(f"{what} by {interaction.user.display_name}")

		load_dotenv()
		GUILD_ID = os.environ.get("GUILD_ID")
		# InstaFix instance with the /api/p/<id> endpoint, used for multi-photo Instagram galleries
		INSTAFIX_API = "https://ig.reaper113.xyz"
		# Our FxEmbed instance: it translates non-English posts (link + /en) through the translator on the same server
		FXEMBED_HOST = "x.reaper113.xyz"
		FXEMBED_API = "https://xapi.reaper113.xyz"  # its JSON API: a post's photos and videos, for spoilered X links
		APPLE_COUNTRY = "IN"  # Apple Music store the "Apple Music" button links into
		url_rules = []
		fixer_names = {}  # custom short name -> fixer host, for "fixlink <name>" (config.json "fixer_names")
		fixed_cache = {}
		fix_details = {}  # message id (original and repost) -> per-link attempt lines
		shrink_slot = asyncio.Semaphore(1)  # one video re-encode at a time
		watch_tasks = set()  # running watch_embeds checks (kept here so they aren't garbage-collected)
		seen_links = utils.SeenLinks("links.db")
		repost_owners = utils.RepostOwners("links.db")
		reverted_links = utils.RevertedLinks("links.db")  # what ↩️ took out, for ↪️
		app_emojis = {}  # name -> the bot's application emoji (button logos from emojis/)
		http = None
		reactions = {}
		dead_reactions = {}  # name -> what the last check got from its link (shown in /listai)

		@tree.context_menu(name="Embed details")
		async def embed_details(interaction: discord.Interaction, message: discord.Message):
			"""Right-click a message → Apps → Embed details: what the link fixer did, only for you."""
			steps = fix_details.get(message.id)
			if not steps:
				await interaction.response.send_message(
					"No link fixing happened on this message, or it was too long ago "
					f"(details are kept for the last {DETAILS_KEPT} fixes since the bot started).",
					ephemeral=True,
				)
				return
			lines = ["**Embed fixing**"]
			for url, url_steps in steps.items():
				lines.append(utils.short_link(url))
				lines += [f"- {step}" for step in url_steps] or ["- nothing tried"]
			await interaction.response.send_message("\n".join(lines)[:2000], ephemeral=True)

		def repost_owner(message: discord.Message) -> int | None:
			"""Who a repost of ours belongs to: recorded when it was sent, or (for reposts from before
			that) the poster id in its Delete button."""
			if not message.webhook_id:
				return None
			owner = repost_owners.owner(message.id)
			if owner is not None:
				return owner
			for row in message.components:
				for item in getattr(row, "children", []):
					cid = getattr(item, "custom_id", None) or ""
					if cid.startswith("dellink:"):
						owner = int(cid.split(":", 1)[1])
						# a few old reposts of reposts hold the webhook's own id there: no person
						return None if owner == message.webhook_id else owner
			return None

		reaction_tracker = ReactionTracker(client, repost_owner)
		reaction_tracker.repost_owner_id = repost_owners.owner  # live reactions on reposts need no message fetch
		hall_of_fame = HallOfFame(client, reaction_tracker.store)
		reaction_tracker.on_change = hall_of_fame.on_change

		halloffame = discord.app_commands.Group(name="halloffame", description="Repost messages lots of people react to",
			guild_only=True, default_permissions=discord.Permissions(manage_guild=True))

		@halloffame.command(name="set", description="Turn it on: where to post, and how many people must react")
		@discord.app_commands.describe(channel="Where famous messages go",
			threshold="How many different people must react (not counting the author or bots); default 5")
		async def halloffame_set(interaction: discord.Interaction, channel: discord.TextChannel,
				threshold: discord.app_commands.Range[int, 2, 50] = 5):
			if not channel.permissions_for(interaction.guild.me).send_messages:
				await interaction.response.send_message(f"I can't post in {channel.mention}.", ephemeral=True)
				return
			hall_of_fame.configure(interaction.guild_id, channel.id, threshold)
			await interaction.response.send_message(
				f"🏆 Hall of fame is on: messages from the last week that {threshold} different people react to "
				f"get posted in {channel.mention}, from any channel.", ephemeral=True)

		@halloffame.command(name="off", description="Turn the hall of fame off")
		async def halloffame_off(interaction: discord.Interaction):
			hall_of_fame.disable(interaction.guild_id)
			await interaction.response.send_message("Hall of fame is off. Earlier posts stay.", ephemeral=True)

		tree.add_command(halloffame)

		async def readable_for(interaction, channel):
			"""(channel ids the asker can read, or None for a single selected channel; how to send the
			answer). Server-wide totals leave out channels the asker can't see. Threads the bot has no
			record of in memory are looked up first, so then the answer is deferred (Discord waits 3 s)."""
			async def send_now(**kwargs):
				await interaction.response.send_message(**kwargs)

			if channel is not None:
				return None, send_now
			readable, unknown = reaction_tracker.readable_now(interaction.guild_id, interaction.user)
			if not unknown:
				return readable, send_now
			await interaction.response.defer(thinking=True)
			readable |= await reaction_tracker.readable_after_lookup(unknown, interaction.user)

			async def send_later(**kwargs):
				kwargs.pop("ephemeral", None)
				await interaction.edit_original_response(**kwargs)

			return readable, send_later

		async def check_reaction_channel(interaction, channel):
			if channel is not None:
				perms = channel.permissions_for(interaction.user)
				if not perms.view_channel or not perms.read_message_history:
					await interaction.response.send_message("Choose a channel or thread where you can read message history.", ephemeral=True)
					return False
			return True

		@tree.command(name="reactionscan", description="Scan old messages for reaction totals (admins only)")
		@discord.app_commands.guild_only()
		@discord.app_commands.default_permissions(administrator=True)
		@discord.app_commands.describe(limit="Last N messages, e.g. 1000, or inf for all history (per channel if server-wide)",
			channel="Channel/thread to scan (defaults to the current channel)",
			all_channels="Scan every accessible channel and thread instead of just one")
		async def reaction_scan(interaction: discord.Interaction, limit: str, channel: ReactionChannel = None, all_channels: bool = False):
			if not interaction.user.guild_permissions.administrator:
				await interaction.response.send_message("Only server administrators can run reaction scans.", ephemeral=True)
				return
			try:
				message_limit = parse_scan_limit(limit)
			except ValueError as error:
				await interaction.response.send_message(str(error), ephemeral=True)
				return
			if all_channels and channel is not None:
				await interaction.response.send_message("Choose either a channel or all_channels, not both.", ephemeral=True)
				return
			selected = None if all_channels else channel or interaction.channel
			if selected is None and not all_channels:
				await interaction.response.send_message("Choose a channel or thread to scan.", ephemeral=True)
				return
			if selected is not None:
				if not hasattr(selected, "history"):
					await interaction.response.send_message("Choose a channel or thread with message history.", ephemeral=True)
					return
				if not await check_reaction_channel(interaction, selected):
					return
				perms = selected.permissions_for(interaction.guild.me)
				if not perms.view_channel or not perms.read_message_history:
					await interaction.response.send_message("I need View Channel and Read Message History there to scan it.", ephemeral=True)
					return
			if not reaction_tracker.start_scan(interaction.guild, message_limit, selected):
				await interaction.response.send_message("A reaction scan is already running. Check /reactions for progress.", ephemeral=True)
				return
			scope = "every accessible channel/thread" if selected is None else selected.mention
			amount = "all history" if message_limit is None else f"the last {message_limit:,} messages"
			if all_channels and message_limit is not None:
				amount += " per channel/thread"
			await interaction.response.send_message(f"Started scanning {amount} in {scope}. Check /reactions or /reactionboard for progress. Older saved totals outside this range are kept.", ephemeral=True)

		@tree.command(name="reactions", description="Reactions someone received, and the 5 they use most")
		@discord.app_commands.guild_only()
		@discord.app_commands.describe(user="Whose reactions to show (defaults to you)", channel="Only this channel or thread (defaults to the whole server)")
		async def reaction_totals(interaction: discord.Interaction, user: discord.Member = None, channel: ReactionChannel = None):
			if not await check_reaction_channel(interaction, channel):
				return
			user = user or interaction.user
			readable, send = await readable_for(interaction, channel)
			total, breakdown, top = reaction_tracker.store.summary(interaction.guild_id, user.id, channel.id if channel else None, readable)
			most_reacted = None
			if top:
				channel_id, message_id, count = top
				top_channel = channel or client.get_channel(channel_id)
				if top_channel and (perms := top_channel.permissions_for(interaction.user)).view_channel and perms.read_message_history:
					most_reacted = (f"https://discord.com/channels/{interaction.guild_id}/{channel_id}/{message_id}", count)
			sent = reaction_tracker.store.sent_summary(interaction.guild_id, user.id, channel.id if channel else None, readable)
			report = ReactionReport(interaction, user, total, breakdown, channel, most_reacted, reaction_tracker, sent)
			await send(embed=report.embed(), view=report if report.pages > 1 else None,
				allowed_mentions=discord.AllowedMentions.none())

		user_names = {}  # user id -> name for people no longer in the server (None: Discord doesn't know them)

		async def person(guild, user_id):
			"""A mention for a member; for someone who left, their name (a raw <@id> would show)."""
			if guild is None or guild.get_member(user_id) is not None:
				return f"<@{user_id}>"
			if user_id not in user_names:
				user = client.get_user(user_id)
				if user is None:
					try:
						user = await asyncio.wait_for(client.fetch_user(user_id), 1.5)
					except (discord.HTTPException, TimeoutError):
						user = None
				user_names[user_id] = discord.utils.escape_markdown(user.display_name) if user else None
			name = user_names[user_id]
			return f"{name} (left)" if name else "former member"

		@tree.command(name="reactionboard", description="Rank people by reactions received or sent")
		@discord.app_commands.guild_only()
		@discord.app_commands.describe(emoji="Optional emoji filter: Unicode emoji, custom emoji, or custom emoji ID", channel="Only this channel or thread (defaults to the whole server)",
			sort="Rank by reactions received or given (defaults to received)")
		async def reaction_board(interaction: discord.Interaction, emoji: str = None, channel: ReactionChannel = None, sort: Literal["received", "sent"] = "received"):
			if not await check_reaction_channel(interaction, channel):
				return
			readable, send = await readable_for(interaction, channel)
			rows = reaction_tracker.store.leaderboard(interaction.guild_id, emoji, channel.id if channel else None, readable, sort=sort)
			heading = "Total sent · most-used emoji" if sort == "sent" else "Total received · top emoji"
			embed = discord.Embed(title="Reaction leaderboard · Sent" if sort == "sent" else "Reaction leaderboard", color=0x5865F2,
				description=(heading + "\n\n" + "\n".join(
					[f"**{rank}.** {await person(client.get_guild(interaction.guild_id), user_id)} — **{count:,}** · {top_emoji}"
					for rank, (user_id, count, top_emoji) in enumerate(rows, 1)])) if rows else "No reactions counted for this selection yet.")
			if emoji:
				embed.add_field(name="Emoji filter", value=emoji[:100])
			if channel is not None:
				embed.add_field(name="Channel filter", value=channel.mention)
			add_scan_status(embed, reaction_tracker, interaction.guild_id)
			embed.set_footer(text="Bots and self-reactions excluded" + (" · only channels you can read count" if channel is None else ""))
			await send(embed=embed, allowed_mentions=discord.AllowedMentions.none())

		class EditRepost(discord.ui.Modal, title="Edit repost"):
			def __init__(self, message: discord.Message):
				super().__init__()
				self.message = message
				# a repost with files or a gallery can lose its text; one without can't
				self.text = discord.ui.TextInput(
					label="Message", style=discord.TextStyle.paragraph, default=message.content[:2000] or None,
					max_length=2000, required=not (message.attachments or message.embeds),
				)
				self.add_item(self.text)

			async def on_submit(self, interaction: discord.Interaction):
				try:
					webhook = await client.fetch_webhook(self.message.webhook_id)
					thread = self.message.channel if isinstance(self.message.channel, discord.Thread) else discord.utils.MISSING
					await webhook.edit_message(self.message.id, content=self.text.value, thread=thread)
				except discord.HTTPException as e:
					await interaction.response.send_message(f"Couldn't edit it: {e.text or e.status}", ephemeral=True)
					return
				await interaction.response.send_message("✏️ Edited.", ephemeral=True)

		async def repost_webhook(channel):
			"""(this channel's repost webhook or None, the thread when channel is one)."""
			thread = channel if isinstance(channel, discord.Thread) else None
			try:
				return discord.utils.get(await (thread.parent if thread else channel).webhooks(), name="IG Cleaner"), thread
			except (discord.HTTPException, AttributeError):
				return None, thread

		async def recheck_repost(message, webhook, thread, how: str) -> str | None:
			"""The preview repair (watch_embeds) on one repost, right away. None if it has no
			openly shown fixer links."""
			links = utils.fixer_links(message.content, url_rules)
			if not links:
				return None
			steps = fix_details.get(message.id) or {}
			watched, rules = {}, {}
			for fixed, rule, original in links:
				steps.setdefault(original, []).append(f"🔎 {how}: checked again")
				watched[original], rules[original] = fixed, rule
			own = {e.url for e in message.embeds if e.url and utils.host_of(e.url) in OWN_EMBED_HOSTS}
			limit = getattr(getattr(message, "guild", None), "filesize_limit", 0) or 0
			kept = getattr(message, "attachments", None) or []
			room = limit if not kept else 0  # one video per repost: none when it has files already
			content = await apply_better(webhook, message.id, message.content, watched, rules, steps, thread, room, kept)
			if content is None:
				return "skipped"
			if not watched:
				remember_details(steps, message.id)
				return "attached"  # the reel's video
			# after switching to a better fixer, give Discord the usual moment to fetch the new preview
			wait = 0 if content == message.content else EMBED_CHECK_AFTER
			result = await watch_embeds(webhook, message, watched, rules, steps, thread, first_wait=wait, own=own, content=content)
			remember_details(steps, message.id)
			return result

		async def recheck_hidden(message, webhook, thread, how: str) -> str | None:
			"""The same for a repost whose links are all hidden (spoilered, or <suppressed> because
			their media is attached): a reel still showing only its cover gets its video.
			"has video" when there's nothing to do, None when there's no reel to fix."""
			files = getattr(message, "attachments", None) or []
			_text, pairs = utils.revert_links(message.content, url_rules)
			reels = [original for _fixed, original in pairs if utils.instagram_reel(original)]
			for url in reels:
				code = utils.instagram_shortcode(url)
				cover = re.compile(rf"(?:SPOILER_)?{re.escape(code)}_\d+\.(?:jpe?g|png|webp)", re.IGNORECASE)
				covers = {a.filename for a in files if cover.fullmatch(a.filename)}
				if covers:
					steps = fix_details.get(message.id) or {}
					steps.setdefault(url, []).append(f"🔎 {how}: checked again")
					limit = getattr(getattr(message, "guild", None), "filesize_limit", 0) or 0
					room = limit - sum(a.size for a in files if a.filename not in covers)
					result = await replace_cover(webhook, message, url, covers, room, steps, thread)
					remember_details(steps, message.id)
					return result
			if reels and any(a.filename.lower().endswith((".mp4", ".mov", ".webm")) for a in files):
				return "has video"
			return None

		async def switch_fixer(message, name: str) -> str:
			"""A "fixlink kk"-style reply: move the repost's links to the fixer named (or "original" for
			the plain link), without checking it first. Reposts are webhook messages nobody can edit
			by hand, so this is the manual override."""
			webhook, thread = await repost_webhook(message.channel)
			if not message.webhook_id or not webhook or message.webhook_id != webhook.id:
				return "That isn't one of my reposts (for a normal message, reply with just `fixlink`)."
			links = utils.fixer_links(message.content, url_rules)
			if not links:
				return "That repost has no links I can switch."
			content, done, steps = message.content, [], fix_details.get(message.id) or {}
			for fixed, rule, original in links:
				if name in utils.ORIGINAL_NAMES:
					new = original
				else:
					host = utils.pick_host(rule, name, fixer_names)
					if not host:
						continue
					new = utils.fix_url(original, rule, host)
				if new != fixed:
					content = content.replace(fixed, new)
					done.append(utils.host_of(new))
					steps.setdefault(original, []).append(f"✋ switched to `{utils.host_of(new)}` by a fixlink reply")
			if not done:
				hosts = list(dict.fromkeys(h for _f, r, _o in links for h in utils.rule_hosts(r)))
				numbered = ", ".join(f"`{i}` {h}" for i, h in enumerate(hosts, 1))
				return f"No fixer called `{name}` for that link. Try a number ({numbered}), a name, or `original`."
			where = {"thread": thread} if thread else {}
			try:
				await webhook.edit_message(message.id, content=content, **where)
			except discord.HTTPException as e:
				return f"Couldn't edit it: {e}"
			remember_details(steps, message.id)
			return f"Switched to {', '.join(dict.fromkeys(done))}."

		async def fix_one(message, how: str) -> str:
			"""Fix one message's links on request (a "fixlink" reply, or Apps → Fix links): a repost of
			ours gets the preview repair, and someone's message the bot left alone is fixed again.
			Returns what happened, to tell the asker."""
			if message.webhook_id:
				webhook, thread = await repost_webhook(message.channel)
				if not webhook or message.webhook_id != webhook.id:
					return "That isn't one of my reposts."
				result = await recheck_repost(message, webhook, thread, how) or await recheck_hidden(message, webhook, thread, how)
				return {
					None: "That repost has no links I can fix (its photos or videos are attached already).",
					"attached": "Fixed: its video is attached now.",
					"has video": "Its video is attached already.",
					"fine": "Its preview is fine already.",
					"fixed": "Fixed: Discord shows the preview now.",
					"failed": "Still no preview, sorry. Right-click it → Apps → Embed details shows what was tried.",
					"skipped": "It was deleted or edited meanwhile.",
				}[result]
			if message.author.bot or not message.guild:
				return "I only fix links in people's messages and in my reposts."
			# a link someone already put on a fixer (ig.reaper113.xyz/…) counts as the original link
			text, _pairs = utils.revert_links(message.content, url_rules)
			if not utils.find_links(text, url_rules):
				return "That message has no links I fix."
			sent = await fix_links(message, text)
			if sent:
				return "Fixed: reposted it with working links."
			return "No fixer could do better for it right now. Right-click it → Apps → Embed details shows why."

		@tree.command(name="fixlinks", description="Recheck my latest repost(s) here and fix links Discord didn't preview")
		@discord.app_commands.describe(count="How many of the latest reposts in this channel to check (default 1, up to 50)")
		async def fixlinks(interaction: discord.Interaction, count: discord.app_commands.Range[int, 1, 50] = 1):
			channel = interaction.channel
			await interaction.response.defer(ephemeral=True, thinking=True)
			webhook, thread = await repost_webhook(channel)
			reposts = []
			if webhook:
				async for message in channel.history(limit=FIXLINKS_SCAN):
					if message.webhook_id == webhook.id and utils.fixer_links(message.content, url_rules):
						reposts.append(message)
						if len(reposts) >= count:
							break
			if not reposts:
				await interaction.followup.send(f"No reposts of mine with previewed links in the last {FIXLINKS_SCAN} messages here.", ephemeral=True)
				return
			slots = asyncio.Semaphore(3)  # a few at a time: edits in one channel share a rate limit

			async def check(message):
				async with slots:
					return await recheck_repost(message, webhook, thread, "/fixlinks")

			results = await asyncio.gather(*(check(m) for m in reposts))
			counts = {r: results.count(r) for r in ("fine", "fixed", "failed", "skipped")}
			counts["fixed"] += results.count("attached")
			what = "the last repost" if len(reposts) == 1 else f"the last {len(reposts)} reposts"
			lines = [f"Checked {what} here: {counts['fine']} fine, {counts['fixed']} fixed."]
			failed = [m.jump_url for m, r in zip(reposts, results) if r == "failed"]
			if failed:
				lines.append(f"Still no preview ({len(failed)}): " + " ".join(f"[link](<{u}>)" for u in failed[:10]))
				lines.append("-# Right-click one → Apps → Embed details shows what was tried.")
			if counts["skipped"]:
				lines.append(f"-# {counts['skipped']} skipped (deleted or edited meanwhile).")
			await interaction.followup.send("\n".join(lines)[:2000], ephemeral=True)

		@tree.context_menu(name="Fix links")
		async def fix_links_menu(interaction: discord.Interaction, message: discord.Message):
			"""Right-click a message → Apps → Fix links: fix just that one (a repost or a left-alone message)."""
			await interaction.response.defer(ephemeral=True, thinking=True)
			await interaction.followup.send(await fix_one(message, "Apps → Fix links"), ephemeral=True)

		@tree.context_menu(name="Edit repost")
		async def edit_repost(interaction: discord.Interaction, message: discord.Message):
			"""Right-click a repost → Apps → Edit repost: change its text (only whoever it's posted as)."""
			owner = repost_owner(message)
			if owner is None:
				await interaction.response.send_message("That isn't one of my reposts.", ephemeral=True)
				return
			if interaction.user.id != owner:
				await interaction.response.send_message("Only the person it was posted as can edit it.", ephemeral=True)
				return
			await interaction.response.send_modal(EditRepost(message))

		urlrule = discord.app_commands.Group(name="urlrule", description="Manage URL replacement rules")

		async def autocomplete_domains(interaction: discord.Interaction, current: str) -> list[discord.app_commands.Choice[str]]:
			return [
				discord.app_commands.Choice(name=r["domain"], value=r["domain"])
				for r in url_rules if current.lower() in r["domain"].lower()
			][:25]

		@urlrule.command(name="add", description="Add a URL replacement rule")
		@discord.app_commands.describe(replacement="Fixer host, or several separated by commas to try in order")
		@discord.app_commands.default_permissions(manage_guild=True)
		async def urlrule_add(interaction: discord.Interaction, domain: str, replacement: str, drop: str = None):
			nonlocal url_rules
			for rule in url_rules:
				if rule["domain"] == domain:
					await interaction.response.send_message(f"Rule for `{domain}` already exists", ephemeral=True)
					return
			hosts = [h.strip() for h in replacement.split(",") if h.strip()]
			if not hosts:
				await interaction.response.send_message("Give at least one replacement host", ephemeral=True)
				return
			rule = {"domain": domain, "replacement": hosts if len(hosts) > 1 else hosts[0]}
			if drop:
				rule["drop"] = [p.strip() for p in drop.split(",") if p.strip()]
			url_rules.append(rule)
			data = {}
			try:
				with open("config.json") as f:
					data = json.load(f)
			except (FileNotFoundError, json.JSONDecodeError):
				pass
			data["url_rules"] = url_rules.copy()
			with open("config.json", "w") as f:
				json.dump(data, f)
			await interaction.response.send_message(f"✅ Rule added: `{domain}` → " + " → ".join(f"`{h}`" for h in hosts), ephemeral=True)

		@urlrule.command(name="remove", description="Remove a URL replacement rule")
		@discord.app_commands.autocomplete(domain=autocomplete_domains)
		@discord.app_commands.default_permissions(manage_guild=True)
		async def urlrule_remove(interaction: discord.Interaction, domain: str):
			nonlocal url_rules
			for i, rule in enumerate(url_rules):
				if rule["domain"] == domain:
					url_rules.pop(i)
					data = {}
					try:
						with open("config.json") as f:
							data = json.load(f)
					except (FileNotFoundError, json.JSONDecodeError):
						pass
					data["url_rules"] = url_rules.copy()
					with open("config.json", "w") as f:
						json.dump(data, f)
					await interaction.response.send_message(f"✅ Rule removed: `{domain}`", ephemeral=True)
					return
			await interaction.response.send_message(f"No rule found for `{domain}`", ephemeral=True)

		@urlrule.command(name="list", description="List all URL replacement rules")
		async def urlrule_list(interaction: discord.Interaction):
			nonlocal url_rules
			if not url_rules:
				await interaction.response.send_message("No rules configured.", ephemeral=True)
				return
			lines = [
				f"{i+1}. `{r['domain']}` → " + " → ".join(f"`{n}` {h}" for n, h in enumerate(utils.rule_hosts(r), 1)) + (f" (drop: {', '.join(r['drop'])})" if r.get("drop") else "")
				for i, r in enumerate(url_rules)
			]
			if fixer_names:
				lines.append("Names for `fixlink <name>`: " + ", ".join(f"`{n}` → {h}" for n, h in sorted(fixer_names.items())))
			lines.append("-# Reply to a repost with `fixlink <number|name|original>` to switch its link.")
			await interaction.response.send_message("\n".join(lines), ephemeral=True			)

		def save_fixer_names():
			data = {}
			try:
				with open("config.json") as f:
					data = json.load(f)  # keep url_rules, reactions and anything else saved there
			except (FileNotFoundError, json.JSONDecodeError):
				pass
			data["fixer_names"] = dict(fixer_names)
			with open("config.json", "w") as f:
				json.dump(data, f)

		@urlrule.command(name="name", description="Give a fixer a short name for \"fixlink <name>\" replies (no host: remove the name)")
		@discord.app_commands.describe(name="Short name, e.g. main, kk, backup", host="Fixer host from a rule, e.g. ig.reaper113.xyz")
		@discord.app_commands.default_permissions(manage_guild=True)
		async def urlrule_name(interaction: discord.Interaction, name: str, host: str = None):
			name = name.lower().strip()
			if not re.fullmatch(r"[a-z0-9_-]{1,20}", name) or name.isdigit():
				await interaction.response.send_message("Names are 1–20 letters, digits, `-` or `_`, and not just a number (numbers already mean the fixer's place in the rule).", ephemeral=True)
				return
			if not host:
				if fixer_names.pop(name, None) is None:
					await interaction.response.send_message(f"No fixer is called `{name}`.", ephemeral=True)
					return
				save_fixer_names()
				await interaction.response.send_message(f"✅ Removed the name `{name}`.", ephemeral=True)
				return
			host = host.lower().strip()
			if not any(host in utils.rule_hosts(r) for r in url_rules):
				await interaction.response.send_message(f"`{host}` isn't a fixer in any rule (see `/urlrule list`).", ephemeral=True)
				return
			fixer_names[name] = host
			save_fixer_names()
			await interaction.response.send_message(f"✅ `fixlink {name}` now switches a repost to `{host}`.", ephemeral=True)

		tree.add_command(urlrule)

		# --- saved reactions: /addai, /ai, /removeai, /listai and ;name in a message ---

		def save_reactions():
			data = {}
			try:
				with open("config.json") as f:
					data = json.load(f)  # keep url_rules and anything else saved there
			except (FileNotFoundError, json.JSONDecodeError):
				pass
			data["reactions"] = dict(reactions)
			with open("config.json", "w") as f:
				json.dump(data, f)

		def reaction_file(name: str) -> str | None:
			"""Path of a reaction saved as an uploaded file, or None for a link."""
			value = reactions.get(name, "")
			return os.path.join(REACTIONS_DIR, value[5:]) if value.startswith("file:") else None

		def drop_reaction_file(name: str):
			path = reaction_file(name)
			if path and os.path.exists(path):
				os.remove(path)

		async def link_problem(url: str) -> str | None:
			"""What's wrong with a saved link, or None if it works or we can't tell (our network)."""
			nonlocal http
			if http is None or http.closed:
				http = aiohttp.ClientSession(headers={"User-Agent": utils.PROBE_UA})
			try:
				async with http.get(url, timeout=aiohttp.ClientTimeout(total=8), headers={"Range": "bytes=0-0"}) as resp:
					return f"HTTP {resp.status}" if resp.status in DEAD_STATUSES else None
			except Exception as e:
				print(f"Reaction link check failed for {url}: {e.__class__.__name__}", flush=True)
				return None

		async def download_upload(url: str, max_bytes: int) -> tuple[bytes, str] | None:
			"""(data, extension) of a Discord attachment link, or None if it expired or is too big."""
			nonlocal http
			if http is None or http.closed:
				http = aiohttp.ClientSession(headers={"User-Agent": utils.PROBE_UA})
			try:
				async with http.get(url, timeout=aiohttp.ClientTimeout(total=30)) as resp:
					if resp.status != 200 or (resp.content_length or 0) > max_bytes:
						return None
					data = bytearray()
					async for chunk in resp.content.iter_chunked(64 * 1024):
						data.extend(chunk)
						if len(data) > max_bytes:
							return None
			except Exception as e:
				print(f"Reaction download failed for {url}: {e.__class__.__name__}", flush=True)
				return None
			return bytes(data), utils.reaction_extension(url)

		def store_reaction_file(name: str, data: bytes, ext: str):
			drop_reaction_file(name)
			os.makedirs(REACTIONS_DIR, exist_ok=True)
			with open(os.path.join(REACTIONS_DIR, name + ext), "wb") as f:
				f.write(data)
			reactions[name] = f"file:{name}{ext}"
			dead_reactions.pop(name, None)

		async def webhook_for(channel) -> tuple[discord.Webhook, dict]:
			"""The bot's "IG Cleaner" webhook for channel, plus the send() kwargs to post into it.
			Webhooks belong to the parent channel; a thread is reached with thread=."""
			parent = channel.parent if isinstance(channel, discord.Thread) else channel
			webhook = discord.utils.get(await parent.webhooks(), name="IG Cleaner")
			if not webhook:
				webhook = await parent.create_webhook(name="IG Cleaner")
			return webhook, ({"thread": channel} if isinstance(channel, discord.Thread) else {})

		async def send_reaction(channel, member, name: str, target: str | None = None, reply_to=None) -> str | None:
			"""Post a saved reaction as member. None when sent, else why not (to show the user)."""
			value = reactions.get(name)
			if value is None:
				return f"No reaction named `{name}`."
			path = reaction_file(name)
			if path and not os.path.exists(path):
				return f"`{name}`'s file is missing. Add it again with /addai."
			if path and os.path.getsize(path) > channel.guild.filesize_limit:
				return f"`{name}`'s file is over this server's current upload limit ({channel.guild.filesize_limit / 2**20:g} MiB)."
			if not path:
				problem = await link_problem(value)
				if problem:
					dead_reactions[name] = problem
					return f"`{name}`'s link is dead ({problem}). Add it again with /addai (uploading the file keeps it from dying)."
			lines = []
			if isinstance(reply_to, discord.Message):
				lines.append(f"-# ↪ replying to [{reply_to.author.display_name}]({reply_to.jump_url})")
			lines.append(" ".join(x for x in (target, None if path else value) if x))
			webhook, kwargs = await webhook_for(channel)
			sent = await webhook.send(
				"\n".join(line for line in lines if line) or discord.utils.MISSING,
				file=discord.File(path) if path else discord.utils.MISSING,
				username=utils.webhook_name(member.display_name),
				avatar_url=member.display_avatar.url,
				wait=True,
				**kwargs,
			)
			repost_owners.add(sent.id, member.id)
			return None

		async def reaction_from_message(message) -> bool:
			"""A message that's just ;name (optionally with one @mention) posts that reaction as its
			author and is deleted. True if it was one."""
			m = REACTION_TRIGGER_RE.fullmatch(message.content.strip())
			if not m or message.attachments:
				return False
			name = {k.lower(): k for k in reactions}.get(m.group(1).lower())
			if not name:
				return False
			ref = message.reference.resolved if message.reference else None
			problem = await send_reaction(message.channel, message.author, name, m.group(2), ref)
			if problem:
				try:
					await message.reply(problem, delete_after=15, mention_author=False)
				except discord.HTTPException:
					pass
				return True
			try:
				await message.delete()
			except discord.HTTPException:
				pass
			return True

		@tasks.loop(hours=24)
		async def check_reactions():
			"""Daily: note which saved links stopped working (shown in /listai)."""
			for name, value in list(reactions.items()):
				if value.startswith("file:"):
					continue
				problem = await link_problem(value)
				if problem:
					dead_reactions[name] = problem
				else:
					dead_reactions.pop(name, None)
			if dead_reactions:
				print(f"Dead reaction links: {', '.join(sorted(dead_reactions))}", flush=True)

		async def _autocomplete_reactions(interaction: discord.Interaction, current: str) -> list[discord.app_commands.Choice[str]]:
			return [
				discord.app_commands.Choice(name=name, value=name)
				for name in sorted(reactions) if current.lower() in name.lower()
			][:25]

		@tree.command(name="addai", description="Save a reaction: a link, or upload the GIF/image/video itself")
		@discord.app_commands.describe(
			name="What to call it (letters, digits, _ and -); type ;name in a message to post it",
			link="A link to the GIF/image (Tenor, Giphy, ...)",
			file="Or upload it: kept by the bot, so it never stops working",
		)
		@discord.app_commands.default_permissions(manage_guild=True)
		async def add_react(interaction: discord.Interaction, name: str, link: str | None = None, file: discord.Attachment | None = None):
			if not REACTION_NAME_RE.fullmatch(name):
				await interaction.response.send_message("Names can only have letters, digits, `_` and `-` (up to 32).", ephemeral=True)
				return
			if not link and not file:
				await interaction.response.send_message("Give a link or upload a file.", ephemeral=True)
				return
			await interaction.response.defer(ephemeral=True)
			# Saved files are reposted through a server webhook, so use the server's limit,
			# even if the uploader's Nitro account can attach larger files.
			limit = interaction.guild.filesize_limit if interaction.guild else discord.utils.DEFAULT_FILE_SIZE_LIMIT_BYTES
			input_limit = max(limit, SOURCE_MAX_BYTES)
			upload = None
			if file:
				if file.size > input_limit:
					await interaction.followup.send(f"That original is over {input_limit / 2**20:g} MiB. Resize it before adding it.", ephemeral=True)
					return
				upload = (await file.read(), utils.reaction_extension(file.filename))
				kind = "uploaded file"
			elif not link.startswith(("http://", "https://")):
				await interaction.followup.send("Links must start with http:// or https://", ephemeral=True)
				return
			elif utils.is_discord_upload(link):
				# Discord's file links expire after about a day, so keep the file itself
				got = await download_upload(link, input_limit)
				if not got:
					await interaction.followup.send(f"That Discord file link couldn't be downloaded (it may have expired or be over {input_limit / 2**20:g} MiB).", ephemeral=True)
					return
				upload = got
				kind = "file (Discord links expire, so the bot keeps a copy)"
			else:
				problem = await link_problem(link)
				if problem:
					await interaction.followup.send(f"That link doesn't work ({problem}).", ephemeral=True)
					return
				drop_reaction_file(name)
				reactions[name] = link
				dead_reactions.pop(name, None)
				kind = "link"
			if upload is not None:
				data, ext = upload
				original_size = len(data)
				try:
					# Image decoding and encoding must not block Discord events or heartbeats.
					data, ext = await asyncio.to_thread(prepare_upload, data, ext, limit)
				except ImageCompressionError as error:
					await interaction.followup.send(f"That file is over this server's upload limit ({limit / 2**20:g} MiB). {error}", ephemeral=True)
					return
				store_reaction_file(name, data, ext)
				if len(data) < original_size:
					kind = f"compressed image: {original_size / 2**20:.2f} → {len(data) / 2**20:.2f} MiB"
			save_reactions()
			await interaction.followup.send(f"✅ Saved `{name}` ({kind}). Post it with `/ai {name}` or by typing `;{name}`.", ephemeral=True)

		@tree.command(name="removeai", description="Delete a saved reaction")
		@discord.app_commands.autocomplete(name=_autocomplete_reactions)
		@discord.app_commands.default_permissions(manage_guild=True)
		async def remove_react(interaction: discord.Interaction, name: str):
			if name not in reactions:
				await interaction.response.send_message(f"No reaction named `{name}`.", ephemeral=True)
				return
			drop_reaction_file(name)
			del reactions[name]
			dead_reactions.pop(name, None)
			save_reactions()
			await interaction.response.send_message(f"🗑️ Removed `{name}`.", ephemeral=True)

		@tree.command(name="listai", description="List the saved reactions")
		async def list_reacts(interaction: discord.Interaction):
			if not reactions:
				await interaction.response.send_message("No reactions saved yet. Add one with /addai.", ephemeral=True)
				return
			# dead ones first, so they get fixed; one embed (a message's embeds share a 6000-character cap)
			names = sorted(reactions, key=lambda n: (n not in dead_reactions, n.lower()))
			items = [
				f"`{name}`" + (" 📎" if reactions[name].startswith("file:") else "") + (f" ⚠️ dead ({dead_reactions[name]})" if name in dead_reactions else "")
				for name in names
			]
			embed = discord.Embed(title=f"Saved reactions ({len(reactions)})", description=utils.fit_items(items, 4000), color=0x5865F2)
			embed.set_footer(text="Post one: /ai <name> or type ;name · 📎 = uploaded file, kept by the bot")
			await interaction.response.send_message(embed=embed, ephemeral=True)

		@tree.command(name="ai", description="Send a saved reaction")
		@discord.app_commands.autocomplete(name=_autocomplete_reactions)
		async def react(interaction: discord.Interaction, name: str, target: discord.Member = None):
			await interaction.response.defer(ephemeral=True)
			problem = await send_reaction(interaction.channel, interaction.user, name, target.mention if target else None)
			await interaction.followup.send(problem or "✅", ephemeral=True)

		client.run(os.environ['BOT_TOKEN'])

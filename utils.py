import html as html_lib, random, requests, json, os, re, sqlite3, time, urllib.parse
from dotenv import load_dotenv
load_dotenv()

def get_cpu_temp() -> str:
    with open("/sys/class/thermal/thermal_zone0/temp") as f:
        temp = int(f.read().strip()) / 1000
    return f"{temp:.1f}°C"

def get_quote():
	response = requests.get("https://zenquotes.io/api/random")
	json_data = json.loads(response.text)
	quote = "`" + json_data[0]['q'] + "`" + " -" + json_data[0]['a']
	return quote

KEEP_PARAMS = {"v", "t", "list", "index", "start", "time_continue", "img_index", "story_item"}

# Stops at whitespace and at the characters Discord markup wraps links in
# (<> suppress, || spoiler, ` code), so those never end up inside the URL.
URL_RE = re.compile(r'https?://[^\s<>|`"]+', re.IGNORECASE)
CODE_RE = re.compile(r'```.*?```|`[^`\n]*`', re.DOTALL)
# Discord's crawler identifies as Discordbot; fixers key their embed HTML off it.
PROBE_UA = "Mozilla/5.0 (compatible; Discordbot/2.0; +https://discordapp.com)"
EMBED_MEDIA_KEYS = {
    "og:image", "og:image:url", "og:image:secure_url",
    "og:video", "og:video:url", "og:video:secure_url",
    "twitter:image", "twitter:player", "twitter:player:stream",
}
META_RE = re.compile(r"<meta\b[^>]*>", re.IGNORECASE)
# FxEmbed (fixupx, x.reaper113.xyz) gives Discord photos/videos through a Mastodon-style
# ActivityPub link instead of og:image/og:video, and only adds it when the post was found.
ACTIVITY_RE = re.compile(r"<link\b[^>]*application/activity\+json[^>]*>", re.IGNORECASE)
ATTR_RE = re.compile(r"""([\w:-]+)\s*=\s*(?:"([^"]*)"|'([^']*)')""")


def rule_hosts(rule: dict) -> list[str]:
    """A rule's fixer hosts in the order to try them. Older config.json rules
    hold one string; newer ones a list (from "/urlrule add" with commas)."""
    r = rule["replacement"]
    hosts = r if isinstance(r, list) else r.split(",")
    return [h.strip() for h in hosts if h.strip()]


def matches_domain(host: str, domain: str) -> bool:
    host, domain = host.lower(), domain.lower()
    if host == domain or host.endswith("." + domain):
        return True
    # "www.threads.com" style rules should also catch the bare domain
    return domain.startswith("www.") and host == domain[4:]


def find_links(text: str, rules: list[dict]) -> list[tuple[int, int, str, dict]]:
    """Every link in text that some rule covers, as (start, end, url, rule).
    Skips links the poster kept from embedding (<https://...>) and code spans."""
    code = [m.span() for m in CODE_RE.finditer(text)]
    found = []
    for m in URL_RE.finditer(text):
        start = m.start()
        if any(a <= start < b for a, b in code) or (start > 0 and text[start - 1] == "<"):
            continue
        url = m.group().rstrip(".,;:!?'*")
        if url.endswith(")") and url.count("(") < url.count(")"):
            url = url[:-1]
        parsed = urllib.parse.urlparse(url)
        if not parsed.hostname or not parsed.path.strip("/"):
            continue
        for rule in rules:
            if matches_domain(parsed.hostname, rule["domain"]):
                found.append((start, start + len(url), url, rule))
                break
    return found


def fixer_rule(url: str, rules: list[dict]) -> dict | None:
    """The rule whose fixer hosts include url's host (a link in one of our reposts), or None."""
    host = urllib.parse.urlparse(url).hostname or ""
    return next((r for r in rules if any(matches_domain(host, h) for h in rule_hosts(r))), None)


# FxEmbed's translated form of a post (.../status/<id>/en), added by translated_x_url
FX_TRANSLATED_RE = re.compile(r"(/status/\d+)/[a-z]{2}(?:-[a-z]{2,4})?/?$", re.IGNORECASE)


def original_link(url: str, rule: dict) -> str:
    """A fixer URL moved back onto the rule's own site: without our retry marker (r=) and
    without FxEmbed's translation suffix (/en)."""
    parsed = urllib.parse.urlparse(url)
    query = urllib.parse.urlencode([(k, v) for k, v in urllib.parse.parse_qsl(parsed.query) if k != "r"])
    path = FX_TRANSLATED_RE.sub(r"\1", parsed.path)
    return urllib.parse.urlunparse(parsed._replace(scheme="https", netloc=rule["domain"], path=path, query=query))


def fixer_links(text: str, rules: list[dict]) -> list[tuple[str, dict, str]]:
    """Fixer links shown openly in one of our reposts, as (fixer URL, rule, original link).
    Leaves out <suppressed> and spoilered links (Discord previews neither)."""
    found = []
    for start, _end, url, _rule in find_links(text, [{"domain": h} for r in rules for h in rule_hosts(r)]):
        if in_spoiler(text, start):
            continue
        rule = fixer_rule(url, rules)
        if rule is not None:
            found.append((url, rule, original_link(url, rule)))
    return found


def revert_links(text: str, rules: list[dict]) -> tuple[str, list[tuple[str, str]]]:
    """text with every fixer link (suppressed and spoilered ones too) back on its original site,
    and the (fixer URL, original) pairs changed, so redo_links can put them back."""
    pairs = []

    def back(m):
        url = m.group().rstrip(".,;:!?'*")
        rule = fixer_rule(url, rules)
        if not rule:
            return m.group()
        original = original_link(url, rule)
        pairs.append((url, original))
        return original + m.group()[len(url):]

    return URL_RE.sub(back, text), pairs


def redo_links(text: str, pairs) -> str:
    """Undo revert_links: each original link (in order) back to its fixer URL."""
    for fixed, original in pairs:
        at = text.find(original)
        if at != -1:
            text = text[:at] + fixed + text[at + len(original):]
    return text


def spoiler_spans(text: str) -> list[tuple[int, int]]:
    """(start, end) of each ||spoiler|| in text, as Discord pairs the bars: first with second,
    third with fourth. Bars inside code spans don't count."""
    code = [m.span() for m in CODE_RE.finditer(text)]
    bars = [i for i in (m.start() for m in re.finditer(r"\|\|", text)) if not any(a <= i < b for a, b in code)]
    return [(bars[i], bars[i + 1] + 2) for i in range(0, len(bars) - 1, 2)]


def in_spoiler(text: str, pos: int) -> bool:
    return any(a <= pos < b for a, b in spoiler_spans(text))


def fix_url(url: str, rule: dict, host: str) -> str:
    """url moved onto fixer host, keeping only whitelisted query params.
    The whole host is swapped (www.instagram.com -> ig.example.com, not www.ig.example.com)."""
    parsed = urllib.parse.urlparse(url)
    allowed = KEEP_PARAMS - set(rule.get("drop", []))
    clean_query = "&".join(
        f"{k}={v}" for k, v in urllib.parse.parse_qsl(parsed.query) if k in allowed
    )
    return urllib.parse.urlunparse(parsed._replace(scheme="https", netloc=host, query=clean_query, fragment=""))


def has_embed_media(html: str) -> bool:
    """True if the page gives Discord an image/video to embed. A fixer that
    couldn't fetch the post usually still answers 200, just without media tags."""
    if ACTIVITY_RE.search(html or ""):
        return True
    for tag in META_RE.findall(html or ""):
        attrs = {k.lower(): dq or sq for k, dq, sq in ATTR_RE.findall(tag)}
        name = (attrs.get("property") or attrs.get("name") or "").lower()
        if name in EMBED_MEDIA_KEYS and (attrs.get("content") or "").strip():
            return True
    return False


def rewrite_links(text: str, links, chosen: dict) -> str:
    """Swap each link for chosen[url]; links without a working fixer stay as they were."""
    out, last = [], 0
    for start, end, url, _rule in links:
        if url in chosen:
            out.append(text[last:start])
            out.append(chosen[url])
            last = end
    out.append(text[last:])
    return "".join(out)


IG_POST_RE = re.compile(r"^/(?:[\w.]+/)?(?:p|reel|reels|tv)/([A-Za-z0-9_-]+)")


IG_REEL_RE = re.compile(r"^/(?:[\w.]+/)?(?:reel|reels|tv)/[A-Za-z0-9_-]+")


def shrink_plan(seconds: float, max_bytes: int) -> tuple[int, int] | None:
    """(video bitrate, width) that makes a video of this length fit max_bytes with 96 kbps of
    sound, or None when it's too long to look like anything. 8% is left for the container
    and for the encoder overshooting."""
    if seconds <= 0:
        return None
    bitrate = int(max_bytes * 0.92 * 8 / seconds) - 96_000
    if bitrate < 250_000:
        return None
    return bitrate, 720 if bitrate >= 900_000 else 540 if bitrate >= 500_000 else 360


def instagram_reel(url: str) -> bool:
    """True for an Instagram reel link (/reel/, /reels/, /tv/), the posts that are always videos."""
    parsed = urllib.parse.urlparse(url)
    return bool(parsed.hostname and matches_domain(parsed.hostname, "instagram.com") and IG_REEL_RE.match(parsed.path))


def instagram_shortcode(url: str) -> str | None:
    """Post id from an Instagram post/reel URL, or None (profiles, stories, share links)."""
    parsed = urllib.parse.urlparse(url)
    if not parsed.hostname or not matches_domain(parsed.hostname, "instagram.com"):
        return None
    m = IG_POST_RE.match(parsed.path)
    return m.group(1) if m else None


X_STATUS_RE = re.compile(r"^/([\w]+)/status(?:es)?/(\d+)")
# X's lang values that aren't a language: und (unknown), zxx (no text), qme (media/links only),
# qam (mentions only), qht (hashtags only), qct (cashtags only), qst (very short), art (emoji/symbols)
NOT_A_LANGUAGE = {"", "und", "zxx", "qme", "qam", "qht", "qct", "qst", "art"}


HTML_LANG_RE = re.compile(r"<html\b[^>]*\blang\s*=\s*[\"']?([\w-]+)", re.IGNORECASE)


def page_lang(html: str) -> str | None:
    """The lang attribute of a page's <html> tag (FxEmbed sets it to the post's language)."""
    m = HTML_LANG_RE.search(html or "")
    return m.group(1) if m else None


VIDEO_KEYS = {"og:video", "og:video:url", "og:video:secure_url", "twitter:player", "twitter:player:stream"}
IMAGE_KEYS = {"og:image", "og:image:url", "og:image:secure_url", "twitter:image"}
RANK_NAMES = {0: "nothing", 1: "a text card", 2: "an image", 3: "the video"}


def page_rank(html: str) -> int:
    """How much a fixer page shows Discord: 3 a video, 2 an image, 1 only text.
    FxEmbed's ActivityPub link counts as 3: Discord then shows the post's own photos and videos."""
    if ACTIVITY_RE.search(html or ""):
        return 3
    keys = set()
    for tag in META_RE.findall(html or ""):
        attrs = {k.lower(): dq or sq for k, dq, sq in ATTR_RE.findall(tag)}
        if (attrs.get("content") or "").strip():
            keys.add((attrs.get("property") or attrs.get("name") or "").lower())
    if keys & VIDEO_KEYS:
        return 3
    if keys & IMAGE_KEYS:
        return 2
    return 1


CARD_RE = re.compile(r"""<meta\b[^>]*\b(?:name|property)\s*=\s*["']twitter:card["'][^>]*>""", re.IGNORECASE)


VIDEO_URL_KEYS = ("og:video:secure_url", "og:video:url", "og:video", "twitter:player:stream")


def page_video_url(html: str) -> str | None:
    """The video a fixer page points Discord at (may be relative), or None."""
    for key in VIDEO_URL_KEYS:
        found = meta_content(html, key)
        if found:
            return found
    return None


# Short names for fixers in "fixlink <name>": the first host of the link's rule that the
# name starts (or is part of) wins, so "kk" -> kkinstagram.com, "vx" -> vxinstagram.com or
# vxtwitter.com, "uu", "ig" -> ig.reaper113.xyz, "x" -> x.reaper113.xyz.
FIXER_ALIASES = {"ours": "reaper113", "our": "reaper113", "mine": "reaper113", "instafix": "reaper113",
                 "fxembed": "reaper113", "fx": "fixupx"}
ORIGINAL_NAMES = {"original", "orig", "og", "instagram", "insta", "twitter", "reddit", "none", "plain"}
FIXLINK_WORDS = {"fixlink", "fixlinks", "fixembed", "fixembeds"}


def fixlink_command(text: str) -> tuple[bool, str | None] | None:
    """(True, fixer name or None) for a "fixlink" / "fixembed [name]" message, else None."""
    words = (text or "").lower().split()
    if not words or words[0] not in FIXLINK_WORDS or len(words) > 2:
        return None
    return True, (words[1] if len(words) == 2 else None)


MAIN_NAMES = {"main", "default", "first", "primary"}  # the rule's first fixer


def pick_host(rule: dict, name: str, custom: dict | None = None) -> str | None:
    """The rule's fixer host a short name means, or None. In order: a number (its place in the
    rule: "1" is the first fixer, "2" the next), "main"/"default", a custom name from
    /urlrule name (config.json "fixer_names", used only when that host is in this rule), the
    built-in nicknames ("ours", "fx"), then the first host the name starts or is part of
    ("k"/"kk" -> kkinstagram.com, "uu", "vx")."""
    hosts = rule_hosts(rule)
    name = (name or "").lower().strip()
    if not name:
        return None
    if name.isdigit():
        return hosts[int(name) - 1] if 1 <= int(name) <= len(hosts) else None
    if name in MAIN_NAMES:
        return hosts[0] if hosts else None
    mapped = (custom or {}).get(name)
    if mapped and mapped in hosts:
        return mapped
    name = FIXER_ALIASES.get(name, name)
    return (next((h for h in hosts if h == name or h.startswith(name)), None)
            or next((h for h in hosts if name in h), None))


def page_media(html: str) -> str | None:
    """"video", "image" or None (text only) from a fixer page's twitter:card."""
    m = CARD_RE.search(html or "")
    attrs = {k.lower(): dq or sq for k, dq, sq in ATTR_RE.findall(m.group(0))} if m else {}
    card = attrs.get("content", "")
    return "video" if card == "player" else "image" if card == "summary_large_image" else None


def fixer_error(html: str) -> str | None:
    """The error a fixer page reports instead of a post, e.g. vxreddit's
    "Internal server error: HTTPError: HTTP Error 403: Forbidden" when Reddit blocks it."""
    description = meta_content(html, "og:description") or ""
    return description if description.startswith("Internal server error") else None


def has_text_embed(html: str) -> bool:
    """True if a fixer page describes the post in text (a vxreddit text post has no image)."""
    return bool(meta_content(html, "og:description") or meta_content(html, "og:site_name"))


# Sites whose own Discord embed works without a fixer: Reddit draws a card for every post. Their
# links still go through the fixer (vxreddit: playable videos, galleries, votes), where a page
# that shows the post in text counts as working; but when no fixer can show a post, the original
# link stays as it is (⚠️ like any unfixed link, but no download attempt) and Discord shows its own card.
OWN_EMBED_SITES = {"reddit.com"}
KEEP_ORIGINAL = "original"


def own_embed_works(rule: dict) -> bool:
    return (rule.get("domain") or "").lower().removeprefix("www.") in OWN_EMBED_SITES


def x_status(url: str) -> tuple[str, str] | None:
    """(user, status id) from an x.com/twitter.com post URL, or None."""
    parsed = urllib.parse.urlparse(url)
    host = parsed.hostname or ""
    if not (matches_domain(host, "x.com") or matches_domain(host, "twitter.com")):
        return None
    m = X_STATUS_RE.match(parsed.path)
    return (m.group(1), m.group(2)) if m else None


def needs_translation(lang: str | None) -> bool:
    """True for a post language other than English (X's lang codes)."""
    lang = (lang or "").lower()
    return lang not in NOT_A_LANGUAGE and not lang.startswith("en")


def translated_x_url(url: str, host: str) -> str | None:
    """The post on an FxEmbed host with /en added, which makes FxEmbed translate it to English."""
    status = x_status(url)
    return f"https://{host}/{status[0]}/status/{status[1]}/en" if status else None


def instagram_url(url: str) -> str:
    """The post on instagram.com itself, minus tracking params (for the "Open on Instagram" button)."""
    parsed = urllib.parse.urlparse(url)
    query = "&".join(f"{k}={v}" for k, v in urllib.parse.parse_qsl(parsed.query) if k == "img_index")
    return urllib.parse.urlunparse(parsed._replace(scheme="https", netloc="www.instagram.com", query=query, fragment=""))


def open_button(url: str) -> tuple[str, str] | None:
    """(site, link) for a button that opens the post on its own site, for the sites that get one."""
    if instagram_shortcode(url):
        return "instagram", instagram_url(url)
    parsed = urllib.parse.urlparse(url)
    host = parsed.hostname or ""
    if (matches_domain(host, "x.com") or matches_domain(host, "twitter.com")) and "/status/" in parsed.path:
        return "x", urllib.parse.urlunparse(("https", "x.com", parsed.path, "", "", ""))
    return None


def host_of(url: str) -> str:
    return urllib.parse.urlparse(url).hostname or url


def short_link(url: str) -> str:
    """Compact label for a link in status notices: host plus a short path, not clickable."""
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").removeprefix("www.")
    path = parsed.path.rstrip("/")
    if len(path) > 30:
        path = path[:29] + "…"
    return f"`{host}{path}`"


REACTION_EXTENSIONS = {".gif", ".png", ".jpg", ".jpeg", ".webp", ".mp4", ".mov", ".webm"}


def reaction_extension(name_or_url: str) -> str:
    """File extension to store an uploaded reaction under (.gif when it can't tell)."""
    ext = os.path.splitext(urllib.parse.urlparse(name_or_url).path)[1].lower()
    return ext if ext in REACTION_EXTENSIONS else ".gif"


def is_discord_upload(url: str) -> bool:
    """A link to a file uploaded to Discord. These expire after about a day."""
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    return host in ("cdn.discordapp.com", "media.discordapp.net") and parsed.path.startswith(("/attachments/", "/ephemeral-attachments/"))


def fit_items(items: list[str], limit: int, sep: str = " · ") -> str:
    """Join as many leading items as fit in limit characters, then "…and N more" for the rest."""
    shown, used = [], 0
    for item in items:
        rest = len(items) - len(shown) - 1
        tail = len(f"{sep}…and {rest} more") if rest else 0
        cost = len(item) + (len(sep) if shown else 0)
        if used + cost + tail > limit:
            break
        shown.append(item)
        used += cost
    text = sep.join(shown)
    extra = len(items) - len(shown)
    if extra:
        text += (sep if text else "") + f"…and {extra} more"
    return text[:limit]


def webhook_name(name: str) -> str:
    """Discord rejects webhook usernames containing "discord" or "clyde"."""
    name = re.sub(r"discord|clyde", "", name or "", flags=re.IGNORECASE).strip()[:80]
    return name or "someone"

def get_response(message:str) -> str:
	p_message = message.lower()

	if p_message.split()[0] in ["hello", "hey", "hi", "yo", "sup", "wassup", "hola"]:
		return "_Hello, there!_"
	
	elif p_message.split()[0] in  ["inspire", "motivate"] or "depressed" in p_message.split():
		return get_quote()
	
	else:
		return "Uhh, dk what you're saying, bruh."


def clip(text: str, limit: int) -> str:
    """text cut to at most limit characters, with "..." when cut."""
    return text if len(text) <= limit else text[:limit - 3] + "..."


# Single-song links that get buttons for the other platforms (albums and playlists don't)
MUSIC_DOMAINS = [{"domain": d} for d in ("open.spotify.com", "music.apple.com", "music.youtube.com")]
SPOTIFY_TRACK_RE = re.compile(r"^/(?:intl-[\w-]+/)?track/([A-Za-z0-9]+)")
APPLE_SONG_RE = re.compile(r"/song/(?:[^/]+/)?(\d+)")


def music_track(url: str) -> tuple[str, str] | None:
    """("spotify" | "apple" | "ytmusic", id) for a single-song link, else None."""
    parsed = urllib.parse.urlparse(url)
    host = parsed.hostname or ""
    query = urllib.parse.parse_qs(parsed.query)
    if host == "open.spotify.com":
        m = SPOTIFY_TRACK_RE.match(parsed.path)
        return ("spotify", m.group(1)) if m else None
    if host == "music.apple.com":
        if query.get("i"):
            return "apple", query["i"][0]
        m = APPLE_SONG_RE.search(parsed.path)
        return ("apple", m.group(1)) if m else None
    if host == "music.youtube.com" and parsed.path == "/watch" and query.get("v"):
        return "ytmusic", query["v"][0]
    return None


def find_music_links(text: str) -> list[str]:
    """Single-song Spotify / Apple Music / YouTube Music links in text, same skipping rules as find_links."""
    return [url for _s, _e, url, _r in find_links(text, MUSIC_DOMAINS) if music_track(url)]


def music_buttons(url: str, platform: str, song: str, apple_url: str | None) -> list[tuple[str, str]]:
    """(platform, link) buttons for the song on the other platforms. Apple Music links straight to the
    song (found with Apple's search API); Spotify and YouTube Music open a search for it."""
    buttons = []
    if platform != "spotify":
        buttons.append(("spotify", f"https://open.spotify.com/search/{urllib.parse.quote(song)}"))
    if platform != "apple" and apple_url:
        buttons.append(("applemusic", apple_url))
    if platform != "ytmusic":
        buttons.append(("youtubemusic", f"https://music.youtube.com/search?q={urllib.parse.quote_plus(song)}"))
    platform_id = music_track(url)
    if platform_id and platform_id[0] == "spotify":
        url = f"https://open.spotify.com/track/{platform_id[1]}"  # without ?si= tracking
    elif platform_id and platform_id[0] == "ytmusic":
        url = f"https://music.youtube.com/watch?v={platform_id[1]}"
    buttons.append(("songlink", f"https://song.link/{url}"))
    return buttons


# "(Official Video)", "[4K]", "(Lyrics)" and similar video-title extras that spoil a song search
VIDEO_EXTRAS_RE = re.compile(
    r"\s*[(\[][^)\]]*\b(official|video|audio|lyrics?|visuali[sz]er|4k|hd|mv|m/v)\b[^)\]]*[)\]]", re.IGNORECASE
)

TRAILING_EXTRAS_RE = re.compile(r"\s+official(\s+(music|lyric))?\s+(video|audio)\s*$", re.IGNORECASE)


def clean_song(name: str) -> str:
    """A video title tidied into a song search: extras dropped, "Artist - Title" dash removed."""
    name = TRAILING_EXTRAS_RE.sub("", VIDEO_EXTRAS_RE.sub("", name))
    return re.sub(r"\s+", " ", name.replace(" - ", " ")).strip()


def meta_content(html: str, key: str) -> str | None:
    """content of the <meta property|name=key> tag, unescaped."""
    for tag in META_RE.findall(html or ""):
        attrs = {k.lower(): dq or sq for k, dq, sq in ATTR_RE.findall(tag)}
        if (attrs.get("property") or attrs.get("name") or "").lower() == key:
            return html_lib.unescape(attrs.get("content") or "").strip() or None
    return None


def x_media_plan(tweet: dict, size_limit: int, room: int) -> list[tuple[str, list[str]]]:
    """[(kind, candidate URLs best first)] for a post's photos and videos, from FxEmbed's API
    ("tweet"), at most room of them. A video's candidates are its MP4s that should fit
    size_limit (estimated from bitrate and duration), best first; all its MP4s when the
    duration is unknown, and its main URL when it lists none."""
    media = tweet.get("media") or {}
    videos = {v.get("url"): v for v in media.get("videos") or []}
    plan = []
    for item in (media.get("all") or [])[:room]:
        if item.get("type") == "photo" and item.get("url"):
            plan.append(("image", [item["url"]]))
        elif item.get("type") in ("video", "gif"):
            video = videos.get(item.get("url")) or item
            mp4s = sorted(
                (f for f in video.get("formats") or video.get("variants") or [] if f.get("container") == "mp4" and f.get("url")),
                key=lambda f: int(f.get("bitrate") or 0),
                reverse=True,
            )
            duration = float(video.get("duration") or 0)
            fits = [f["url"] for f in mp4s if not duration or int(f.get("bitrate") or 0) * duration / 8 * 1.1 <= size_limit]
            plan.append(("video", fits if mp4s else ([video["url"]] if video.get("url") else [])))
    return [(kind, urls) for kind, urls in plan if urls]


def download_link(url: str, media: str | None, x_host: str, instafix: str, via: str | None = None) -> str | None:
    """Link that opens the post's media file itself (best quality), for the Download button.
    Both fixers resolve it fresh on every click, so the button keeps working after CDN links expire.
    via is the fixer link the repost uses: an Instagram post gets InstaFix's download only when
    InstaFix is what embedded it (when it fell back to another fixer, InstaFix can't get it)."""
    if media not in ("video", "image"):
        return None
    status = x_status(url)
    if status:
        # FxEmbed sends /status/<id>.mp4 to the post's first video or photo, whichever it has
        return f"https://{x_host}/{status[0]}/status/{status[1]}.mp4"
    code = instagram_shortcode(url)
    if code and instafix and (via is None or host_of(via) == host_of(instafix)):
        return f"{instafix}/{'videos' if media == 'video' else 'images'}/{code}/1"
    return None


def _same_url(a: str, b: str) -> bool:
    pa, pb = urllib.parse.urlparse(a or ""), urllib.parse.urlparse(b or "")
    return (pa.netloc.lower(), pa.path.rstrip("/"), pa.query) == (pb.netloc.lower(), pb.path.rstrip("/"), pb.query)


def preview_ok(link: str, embeds: list[dict], only_link: bool = False) -> bool:
    """True if Discord made a working preview for link, given the message's embeds (as dicts).
    Instagram's login page doesn't count: that's what a fixer's redirect to instagram.com gives.
    With only_link (one previewed link in the message), an embed whose URL differs still counts."""
    for e in embeds:
        if not (_same_url(e.get("url", ""), link) or only_link):
            continue
        provider = (e.get("provider") or {}).get("name") or ""
        if provider == "Instagram" or (e.get("title") or "").startswith("Login • Instagram"):
            return False
        return True
    return False


def recrawl_url(url: str) -> str:
    """url with a retry marker (r=1, r=2, ...), so Discord sees a new link and fetches it again.
    Fixers ignore the extra query parameter."""
    parsed = urllib.parse.urlparse(url)
    params = [(k, v) for k, v in urllib.parse.parse_qsl(parsed.query) if k != "r"]
    tries = next((int(v) for k, v in urllib.parse.parse_qsl(parsed.query) if k == "r" and v.isdigit()), 0)
    params.append(("r", str(tries + 1)))
    return urllib.parse.urlunparse(parsed._replace(query=urllib.parse.urlencode(params)))


def youtube_video_id(url: str) -> str | None:
    """Video ID across YouTube's watch, short, Shorts, live and embed URLs."""
    try:
        parsed = urllib.parse.urlparse(url)
        host = (parsed.hostname or "").lower().removeprefix("www.").removeprefix("m.")
        if parsed.scheme not in ("http", "https"):
            return None
        parts = parsed.path.strip("/").split("/")
        if host == "youtu.be" and len(parts) == 1:
            video_id = parts[0]
        elif host in ("youtube.com", "music.youtube.com", "youtube-nocookie.com"):
            if parsed.path.rstrip("/") == "/watch" and host != "youtube-nocookie.com":
                video_id = urllib.parse.parse_qs(parsed.query).get("v", [""])[0]
            elif len(parts) == 2 and parts[0] in ("shorts", "live", "embed", "v"):
                video_id = parts[1]
            else:
                return None
        else:
            return None
    except ValueError:
        return None
    return video_id if re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id) else None


def find_youtube_links(text: str) -> list[str]:
    """Video links using the same code/preview-suppression exclusions as link fixing."""
    rules = [{"domain": host} for host in ("youtube.com", "youtu.be", "youtube-nocookie.com")]
    return [url for _start, _end, url, _rule in find_links(text, rules) if youtube_video_id(url)]


def link_key(url: str) -> str:
    """Same key for every link to one post (x.com and twitter.com, tracking params, www.)."""
    status = x_status(url)
    if status:
        return f"x:{status[1]}"
    code = instagram_shortcode(url)
    if code:
        return f"ig:{code}"
    video_id = youtube_video_id(url)
    if video_id:
        # Keep the existing YouTube Music prefix so its saved history also matches video links.
        return f"ytmusic:{video_id}"
    song = music_track(url)
    if song:
        return f"{song[0]}:{song[1]}"
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").removeprefix("www.").removeprefix("m.")
    query = "&".join(f"{k}={v}" for k, v in urllib.parse.parse_qsl(parsed.query) if k in KEEP_PARAMS)
    return f"{host}{parsed.path.rstrip('/')}" + (f"?{query}" if query else "")


class RepostOwners:
    """Who each of the bot's webhook posts (link reposts, reactions) belongs to, so only they
    can edit it ("Edit repost"). Same SQLite file as SeenLinks."""

    KEEP = 50_000

    def __init__(self, path: str):
        self.db = sqlite3.connect(path)
        self.db.execute("CREATE TABLE IF NOT EXISTS reposts (message_id INTEGER PRIMARY KEY, author_id INTEGER, posted_at INTEGER)")
        self.db.commit()

    def add(self, message_id: int, author_id: int):
        self.db.execute("INSERT OR REPLACE INTO reposts VALUES (?, ?, ?)", (message_id, author_id, int(time.time())))
        self.db.execute(
            "DELETE FROM reposts WHERE message_id IN (SELECT message_id FROM reposts ORDER BY posted_at DESC LIMIT -1 OFFSET ?)",
            (self.KEEP,),
        )
        self.db.commit()

    def owner(self, message_id: int) -> int | None:
        row = self.db.execute("SELECT author_id FROM reposts WHERE message_id = ?", (message_id,)).fetchone()
        return row[0] if row else None

    def forget(self, message_id: int):
        self.db.execute("DELETE FROM reposts WHERE message_id = ?", (message_id,))
        self.db.commit()


class RevertedLinks:
    """Fixer links a repost's ↩️ took out, so its ↪️ can put them back (survives restarts)."""

    def __init__(self, path: str):
        self.db = sqlite3.connect(path)
        self.db.execute("CREATE TABLE IF NOT EXISTS reverted_links (message_id INTEGER PRIMARY KEY, pairs TEXT NOT NULL)")
        self.db.commit()

    def save(self, message_id: int, pairs):
        self.db.execute("INSERT OR REPLACE INTO reverted_links VALUES (?, ?)", (message_id, json.dumps(pairs)))
        self.db.commit()

    def pop(self, message_id: int):
        row = self.db.execute("SELECT pairs FROM reverted_links WHERE message_id = ?", (message_id,)).fetchone()
        self.forget(message_id)
        return [tuple(p) for p in json.loads(row[0])] if row else None

    def forget(self, message_id: int):
        self.db.execute("DELETE FROM reverted_links WHERE message_id = ?", (message_id,))
        self.db.commit()


class SeenLinks:
    """First repost of each post per server, so a later share can say "posted before" and link to it.
    Kept in SQLite next to config.json so it survives restarts and deploys."""

    def __init__(self, path: str):
        self.db = sqlite3.connect(path)
        self.db.execute("""CREATE TABLE IF NOT EXISTS seen (
            guild_id INTEGER, key TEXT, message_id INTEGER, jump_url TEXT, author TEXT, posted_at INTEGER,
            PRIMARY KEY (guild_id, key))""")
        self.db.execute("CREATE INDEX IF NOT EXISTS seen_message ON seen (message_id)")
        self.db.commit()

    def earlier(self, guild_id: int, keys) -> dict[str, tuple[str, str, int]]:
        """key -> (jump url, author name, unix time) for the keys posted here before."""
        keys = list(keys)
        if not keys:
            return {}
        rows = self.db.execute(
            f"SELECT key, jump_url, author, posted_at FROM seen WHERE guild_id = ? AND key IN ({','.join('?' * len(keys))})",
            [guild_id, *keys],
        )
        return {key: (jump, author, posted_at) for key, jump, author, posted_at in rows}

    def remember(self, guild_id: int, keys, message_id: int, jump_url: str, author: str):
        """Keeps the first post of each key; later reposts don't replace it."""
        now = int(time.time())
        self.db.executemany(
            "INSERT OR IGNORE INTO seen VALUES (?, ?, ?, ?, ?, ?)",
            [(guild_id, key, message_id, jump_url, author, now) for key in keys],
        )
        self.db.commit()

    def forget(self, message_id: int):
        self.db.execute("DELETE FROM seen WHERE message_id = ?", (message_id,))
        self.db.commit()

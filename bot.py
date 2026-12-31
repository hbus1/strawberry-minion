#!/usr/bin/env python3
"""
TikTok Live Notifications bot — copied from the JARVIS bot, TikTok part only.

Features:
  - Members register their TikTok with:  !addtiktok @YourHandle
  - !removetiktok removes your own; staff: !removetiktok @Handle removes anyone.
  - !tiktoklist shows who is being watched.
  - Checks every 30 seconds; when someone goes live it posts an alert (@everyone only for handles in everyone_ping_handles)
  - Handles in everyone_ping_handles also get new-post alerts (@everyone, direct link to the video)
    with the live link in the going-live channel. One alert per live
    (30-minute cooldown + flap guard so repeats don't spam).
  - The watch list is stored in a pinned do-not-delete bot message in the
    private #bot-commands channel, so it survives restarts.
  - Uses the unofficial TikTokLive library; a failed check is skipped,
    never posted as a false alert.

Token comes from the DISCORD_TOKEN environment variable. Never put it in code.
Server/channels are found by NAME from config.json, so no IDs to hard-code.
"""

import asyncio
import json
import os
import re
import time
import urllib.request
from pathlib import Path

import discord
from discord.ext import tasks

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
HANDLES_PATH = BASE_DIR / "data" / "tiktok_handles.json"

# ---------------------------------------------------------------- config ----

def load_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return default

def save_json(path, data):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(data, indent=2), encoding="utf-8")

CONFIG = load_json(CONFIG_PATH, {})

GUILD_NAME = CONFIG.get("guild_name", "")
LIVE_CHANNEL_ENDSWITH = CONFIG.get("live_channel_endswith", "going-live-now")
COMMANDS_CHANNEL_ENDSWITH = CONFIG.get("commands_channel_endswith", "bot-commands")
STAFF_ROLE_NAME = CONFIG.get("staff_role_name", "Lab Mods")
# Only these handles ping @everyone; everyone else posts quietly.
EVERYONE_PING_HANDLES = {h.lower().lstrip("@") for h in CONFIG.get("everyone_ping_handles", [])}
TIKTOK_POLL_SECONDS = int(CONFIG.get("tiktok_poll_seconds", 180))
POST_POLL_SECONDS = int(CONFIG.get("post_poll_seconds", 300))

# ------------------------------------------------------------------ bot -----

intents = discord.Intents.default()
intents.members = True
intents.message_content = True

bot = discord.Client(intents=intents)

handles = load_json(HANDLES_PATH, {})      # {"discord_user_id": "tiktok_handle"}
live_now = set()                           # handles currently known to be live
last_alert_at = {}                         # handle -> epoch of last alert (anti-spam)
offline_streak = {}                        # handle -> consecutive not-live checks
post_video_counts = {}                     # handle -> last seen video count (post alerts)
ALERT_COOLDOWN_SECONDS = 600               # min 10 min between alerts per handle
last_room_id = {}                          # handle -> room id of current live


def find_channel(guild, name_endswith):
    for ch in guild.text_channels:
        if ch.name.endswith(name_endswith):
            return ch
    return None



# --- Discord 429 backoff (2026-12-31) ---
# Render free shares an egress IP; Discord global-rate-limits it, so all
# three bots get 429s untouched. On any 429, go quiet 30 min: no replies,
# no alerts, no poking Discord, instead of feeding the block.
DISCORD_COOLDOWN_UNTIL = 0.0

def _in_cooldown():
    return time.time() < DISCORD_COOLDOWN_UNTIL

def _note_429(where):
    global DISCORD_COOLDOWN_UNTIL
    DISCORD_COOLDOWN_UNTIL = time.time() + 1800
    print(f"[bot] Discord 429 in {where}; quiet for 30 minutes", flush=True)

@bot.event
async def on_error(event, *args, **kwargs):
    import sys
    exc = sys.exc_info()[1]
    if isinstance(exc, discord.HTTPException) and exc.status == 429:
        _note_429(event)
        return
    raise exc

@bot.event
async def on_ready():
    print(f"[bot] logged in as {bot.user} ({bot.user.id})", flush=True)
    for guild in bot.guilds:
        print(f"[bot] in server: {guild.name} ({guild.id})", flush=True)
        if not GUILD_NAME or guild.name == GUILD_NAME:
            await load_handles_from_discord(guild)
            await ensure_commands_post(guild)
    if not tiktok_watch_loop.is_running():
        tiktok_watch_loop.start()
    if not post_watch_loop.is_running():
        post_watch_loop.start()


# ------------------------------------------- persistent handle storage ----
# The watched-handle list lives in a bot message in the private
# #bot-commands channel (the "fridge note"), so it survives restarts on
# hosts with ephemeral disks (Render free). The local JSON file is only a
# cache/fallback.

HANDLES_MARKER = "TIKTOK_HANDLES_DO_NOT_DELETE"
_handles_msg_id = None


def _handles_note_text():
    return ("📌 **TikTok watch list** (the bot reads this on startup — "
            "don't delete this message)\n"
            f"`{HANDLES_MARKER}`\n```json\n{json.dumps(handles)}\n```")


async def _find_handles_message(guild):
    global _handles_msg_id
    channel = find_channel(guild, COMMANDS_CHANNEL_ENDSWITH)
    if channel is None:
        return None, None
    if _handles_msg_id:
        try:
            return channel, await channel.fetch_message(_handles_msg_id)
        except Exception:
            _handles_msg_id = None
    async for msg in channel.history(limit=50):
        if msg.author == bot.user and HANDLES_MARKER in msg.content:
            _handles_msg_id = msg.id
            return channel, msg
    return channel, None


async def load_handles_from_discord(guild):
    """Merge the fridge-note list into memory on startup."""
    try:
        channel, msg = await _find_handles_message(guild)
        if msg is None:
            if handles:
                await save_handles_to_discord(guild)
            return
        m = re.search(r"```json\s*(\{.*?\})\s*```", msg.content, re.S)
        if m:
            stored = json.loads(m.group(1))
            if isinstance(stored, dict):
                handles.update({str(k): str(v) for k, v in stored.items()})
                save_json(HANDLES_PATH, handles)
                print(f"[tiktok] loaded {len(handles)} handle(s) from Discord note")
    except Exception as e:
        print(f"[tiktok] could not load handles from Discord: {e}")


async def save_handles_to_discord(guild):
    """Write the current list to the fridge note (create it if needed)."""
    global _handles_msg_id
    try:
        channel, msg = await _find_handles_message(guild)
        if channel is None:
            print("[tiktok] bot-commands channel not found; list kept in file only")
            return
        if msg is None:
            msg = await channel.send(_handles_note_text())
            _handles_msg_id = msg.id
            try:
                await msg.pin()
            except Exception:
                pass
        else:
            await msg.edit(content=_handles_note_text())
    except Exception as e:
        print(f"[tiktok] could not save handles to Discord: {e}")



# -------------------------------------------------- tiktok live watching ----

try:
    from TikTokLive import TikTokLiveClient
    TIKTOK_AVAILABLE = True
except Exception as e:
    print(f"[tiktok] TikTokLive not available ({e}); live notifications disabled")
    TIKTOK_AVAILABLE = False


def _make_tiktok_client(handle):
    """Create a TikTokLiveClient with the no_proxy env vars scrubbed.

    Some hosts (including this bot's test environment) set NO_PROXY with a
    bracketed IPv6 entry that httpx cannot parse, which makes client
    construction throw. httpx reads those variables only when the client is
    created, so scrub just NO_PROXY/no_proxy for the construction and
    restore them right after. The real http proxies stay in place.
    """
    proxy_keys = [k for k in os.environ if k.lower() == "no_proxy"]
    saved = {k: os.environ.pop(k) for k in proxy_keys}
    try:
        return TikTokLiveClient(unique_id=handle)
    finally:
        os.environ.update(saved)


async def check_handle_live(handle):
    """Return True/False if the handle is live, or None if the check failed."""
    if not TIKTOK_AVAILABLE:
        return None, ""
    try:
        client = _make_tiktok_client(handle)
        is_live = client.is_live()
        if asyncio.iscoroutine(is_live):
            is_live = await is_live
        return bool(is_live), str(getattr(client, "room_id", "") or "")
    except Exception as e:
        print(f"[tiktok] check failed for {handle}: {e}")
        return None, ""


@tasks.loop(seconds=TIKTOK_POLL_SECONDS)
async def tiktok_watch_loop():
    if _in_cooldown():
        return
    guild = discord.utils.get(bot.guilds, name=GUILD_NAME) if GUILD_NAME else (bot.guilds[0] if bot.guilds else None)
    if guild is None or not handles:
        return
    channel = find_channel(guild, LIVE_CHANNEL_ENDSWITH)
    if channel is None:
        return
    for user_id, handle in list(handles.items()):
        result, room_id = await check_handle_live(handle)
        if result is None:
            continue
        if result:
            offline_streak[handle] = 0
            # A new room id means he ended and restarted: that is a new
            # live and should post again, cooldown or not (2026-12-26).
            restarted = bool(room_id and last_room_id.get(handle)
                             and room_id != last_room_id[handle])
            if room_id:
                last_room_id[handle] = room_id
            if handle in live_now and not restarted:
                continue
            if not restarted and time.time() - last_alert_at.get(handle, 0) < ALERT_COOLDOWN_SECONDS:
                live_now.add(handle)  # already alerted recently; don't spam
                continue
            who = f"@{handle}"  # plain username, never pings that person
            ping = handle.lower() in EVERYONE_PING_HANDLES
            try:
                await channel.send(
                    f"{'@everyone ' if ping else ''}🚀 {who} is **LIVE on TikTok** right now — go tap the screen and share!\n"
                    f"https://www.tiktok.com/@{handle}/live",
                    allowed_mentions=discord.AllowedMentions(everyone=ping, users=False, roles=False),
                )
                live_now.add(handle)
                last_alert_at[handle] = time.time()
                print(f"[tiktok] LIVE alert posted for {handle}")
            except Exception as e:
                print(f"[tiktok] failed to post live alert for {handle}: {e}")
        elif handle in live_now:
            # TikTok checks flap; require ~3 min of not-live checks in a row
            # before treating the live as over, so one bad check
            # doesn't trigger a repeat alert.
            offline_streak[handle] = offline_streak.get(handle, 0) + 1
            if offline_streak[handle] >= 6:
                live_now.discard(handle)
                offline_streak[handle] = 0
                print(f"[tiktok] {handle} is no longer live")




# ------------------------------------------------------------ post checks ---
def fetch_video_count(handle):
    """Public video count from the profile page, or None if it fails."""
    req = urllib.request.Request(
        f"https://www.tiktok.com/@{handle}",
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                               "AppleWebKit/537.36 Chrome/131 Safari/537.36",
                 "Accept-Language": "en-US"})
    html = urllib.request.urlopen(req, timeout=15).read().decode("utf-8", "ignore")
    m = re.search(r'id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>',
                  html, re.S)
    if not m:
        return None
    data = json.loads(m.group(1))
    stats = (data["__DEFAULT_SCOPE__"]["webapp.user-detail"]
             ["userInfo"]["stats"])
    return int(stats["videoCount"])


def fetch_latest_video_url(handle):
    """Direct link to the newest video, via TikTok's public embed page.

    The profile page hides the video list, but the embed page lists recent
    videos (pinned ones first, so take the biggest ID = newest). Returns
    None if it fails; caller falls back to the profile link.
    """
    # TikTok sometimes 429s the embed page (seen 2026-12-29 on Pingy
    # Detail: a post alert fell back to the profile link). This only runs
    # when a new post is detected, so retrying a few times with a pause
    # and a different user-agent is cheap and keeps the direct link.
    user_agents = [
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 Chrome/131 Safari/537.36",
        "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1",
    ]
    for attempt in range(4):
        if attempt:
            time.sleep(2 * attempt)
        req = urllib.request.Request(
            f"https://www.tiktok.com/embed/@{handle}",
            headers={"User-Agent": user_agents[attempt % len(user_agents)],
                     "Accept-Language": "en-US"})
        try:
            html = urllib.request.urlopen(req, timeout=15).read().decode("utf-8", "ignore")
        except Exception as e:
            print(f"[tiktok] embed lookup attempt {attempt + 1} failed for {handle}: {e}")
            continue
        ids = re.findall(r"/video/(\d{15,})", html)
        if ids:
            newest = max(ids, key=int)
            return f"https://www.tiktok.com/@{handle}/video/{newest}"
        print(f"[tiktok] embed lookup attempt {attempt + 1} found no videos for {handle}")
    return None


@tasks.loop(seconds=POST_POLL_SECONDS)
async def post_watch_loop():
    if _in_cooldown():
        return
    """New-post alerts (@everyone) for the everyone-ping handles only."""
    guild = discord.utils.get(bot.guilds, name=GUILD_NAME) if GUILD_NAME else (bot.guilds[0] if bot.guilds else None)
    if guild is None:
        return
    channel = find_channel(guild, LIVE_CHANNEL_ENDSWITH)
    if channel is None:
        return
    watched = {h for h in handles.values() if h.lower() in EVERYONE_PING_HANDLES}
    watched |= EVERYONE_PING_HANDLES
    for handle in sorted(watched):
        try:
            count = await asyncio.to_thread(fetch_video_count, handle)
        except Exception as e:
            print(f"[tiktok] post check failed for {handle}: {e}")
            continue
        if count is None:
            continue
        old = post_video_counts.get(handle)
        if old is None:
            post_video_counts[handle] = count  # baseline; no alert for old videos
            print(f"[tiktok] post baseline for {handle}: {count} videos")
            continue
        if count > old:
            try:
                link = None
                try:
                    link = await asyncio.to_thread(fetch_latest_video_url, handle)
                except Exception as e:
                    print(f"[tiktok] latest-video lookup failed for {handle}: {e}")
                await channel.send(
                    f"@everyone 🎬 @{handle} just posted a **new TikTok** — go show it some love!\n"
                    f"{link or f'https://www.tiktok.com/@{handle}'}",
                    allowed_mentions=discord.AllowedMentions(everyone=True, users=False, roles=False),
                )
                post_video_counts[handle] = count
                print(f"[tiktok] POST alert posted for {handle} ({old} -> {count})")
            except Exception as e:
                print(f"[tiktok] failed to post alert for {handle}: {e}")
        elif count != old:
            post_video_counts[handle] = count  # videos deleted; just resync


# ---------------------------------------------------------------- commands --

@bot.event
async def on_message(message):
    if message.author.bot:
        return
    if _in_cooldown():
        return
    content = message.content.strip()

    if content.lower().startswith("!addtiktok"):
        parts = content.split()
        if len(parts) != 2:
            await message.reply("Usage: `!addtiktok @YourTikTokHandle`")
            return
        handle = parts[1].lstrip("@").strip()
        handles[str(message.author.id)] = handle
        save_json(HANDLES_PATH, handles)
        if message.guild:
            await save_handles_to_discord(message.guild)
        await message.reply(
            f"✅ Got it — I'll watch **@{handle}** and post in #{LIVE_CHANNEL_ENDSWITH} when you start a TikTok Live."
        )
        print(f"[tiktok] registered {message.author} -> @{handle}")

    elif content.lower().startswith("!removetiktok"):
        parts = content.split()
        if len(parts) == 2:
            # !removetiktok @handle — staff can remove anyone by handle.
            target = parts[1].lstrip("@").strip().lower()
            member = message.author
            is_staff = (
                message.guild and (
                    member.id == message.guild.owner_id
                    or member.guild_permissions.administrator
                    or discord.utils.get(member.roles, name=STAFF_ROLE_NAME) is not None
                )
            )
            removed = [uid for uid, h in handles.items() if h.lower() == target]
            if removed and (is_staff or str(message.author.id) in removed):
                for uid in removed:
                    handles.pop(uid, None)
                live_now.discard(target)
                save_json(HANDLES_PATH, handles)
                if message.guild:
                    await save_handles_to_discord(message.guild)
                await message.reply(f"✅ Removed **@{target}** — I won't watch that TikTok anymore.")
            elif removed:
                await message.reply("Only staff can remove someone else's TikTok. Use `!removetiktok` with nothing after it to remove your own.")
            else:
                await message.reply(f"**@{target}** isn't on the watch list.")
        elif handles.pop(str(message.author.id), None):
            save_json(HANDLES_PATH, handles)
            if message.guild:
                await save_handles_to_discord(message.guild)
            await message.reply("✅ Removed — I won't watch your TikTok anymore.")
        else:
            await message.reply("You don't have a TikTok handle registered.")

    elif content.lower().startswith("!tiktoklist"):
        if not handles:
            await message.reply("Nobody has registered a TikTok handle yet. Use `!addtiktok @YourHandle`.")
            return
        lines = []
        for uid, h in handles.items():
            member = message.guild.get_member(int(uid))
            name = member.display_name if member else uid
            lines.append(f"• {name} → @{h}")
        await message.reply("**Watched TikTok handles:**\n" + "\n".join(lines))



COMMANDS_MARKER = "STRAWBERRY_MINION_COMMANDS"
COMMANDS_TEXT = (
    "🍓 **STRAWBERRY MINION COMMANDS**\n\n"
    "`!addtiktok @Handle` — watch a TikTok and post in #tiktok when it goes live\n"
    "🍓 @hadesgamingx lives AND new posts ping @everyone in #tiktok, with a direct link\n"
    "`!removetiktok` — stop watching your TikTok (Moderator: `!removetiktok @Handle` removes anyone)\n"
    "`!tiktoklist` — see who's being watched\n\n"
    "📌 Don't delete her TikTok watch list message — that's her memory.\n"
    f"`{COMMANDS_MARKER}`"
)


async def ensure_commands_post(guild):
    """Post the commands list in #bot-commands if it is not there yet."""
    try:
        channel = find_channel(guild, COMMANDS_CHANNEL_ENDSWITH)
        if channel is None:
            print("[commands] bot-commands channel not found or not visible")
            return
        async for msg in channel.history(limit=50):
            if msg.author == bot.user and COMMANDS_MARKER in msg.content:
                if msg.content != COMMANDS_TEXT:
                    await msg.edit(content=COMMANDS_TEXT)
                return
        await channel.send(COMMANDS_TEXT)
        print(f"[commands] posted commands list in #{channel.name}")
    except Exception as e:
        print(f"[commands] could not post commands list: {e}")



async def _loop_429_handler(exc):
    if isinstance(exc, discord.HTTPException) and exc.status == 429:
        _note_429('watch loop')
        return
    raise exc

@tiktok_watch_loop.error
async def _tiktok_watch_loop_error(exc):
    await _loop_429_handler(exc)

@post_watch_loop.error
async def _post_watch_loop_error(exc):
    await _loop_429_handler(exc)

# ------------------------------------------------------------- keep-alive ---
# Free web hosts (Render) require the service to listen on $PORT and will
# sleep it when idle; an external pinger (e.g. UptimeRobot) hitting this
# tiny HTTP endpoint keeps the bot awake. Only starts when PORT is set, so
# local/PC runs are unaffected.

def _start_keep_alive():
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class Handler(BaseHTTPRequestHandler):
        def do_HEAD(self):
            self.send_response(200)
            self.end_headers()

        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"TikTok Live bot is running.")

        def log_message(self, *args):
            pass

    port = int(os.environ["PORT"])
    server = HTTPServer(("0.0.0.0", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"[keep-alive] listening on port {port}")


def main():
    token = os.environ.get("DISCORD_TOKEN")
    if not token:
        raise SystemExit("DISCORD_TOKEN environment variable is not set.")
    if os.environ.get("PORT"):
        _start_keep_alive()
    try:
        bot.run(token)
    except discord.HTTPException as e:
        if e.status != 429:
            raise
        # Discord rate-limited the login (seen 2026-12-29). Crashing here
        # makes Render restart us every minute or so, and every restart
        # pokes Discord again, which keeps the block alive. Instead stay
        # up quietly (keep-alive still answers) for 30 minutes, then exit
        # so Render restarts us for one fresh try. (10 min was not enough
        # on 2026-12-29; block lasted hours, so wait longer between tries.)
        print("[bot] Discord 429 at login; waiting 30 minutes before exit "
              "so we stop poking it")
        time.sleep(1800)
        raise SystemExit("Discord 429 cooldown done; restarting for one retry")


if __name__ == "__main__":
    main()

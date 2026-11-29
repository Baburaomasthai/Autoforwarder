"""
Auto Forwarder Bot  (Telethon / MTProto + MongoDB)

Users  : /start /help /id /cancel  +  button menus (routes: source channel -> many destinations)
Admins : /admin  ->  Stats, Broadcast, Force Join (incl. private request-to-join links), Welcome Setup,
         Premium Emoji, Ban / Unban, Export Users, Settings (maintenance, font, limits, new-user alerts)

ENV  : API_ID, API_HASH (my.telegram.org), BOT_TOKEN (@BotFather), MONGO_URI,
       ADMIN_IDS (comma-separated Telegram IDs; OWNER_ID also accepted),
       optional: MAX_ROUTES (default 5), MAX_DESTS (default 5), BUTTON_STYLES=0 to disable colours,
                 KEEPALIVE_URL (Render sets RENDER_EXTERNAL_URL automatically)
"""
import asyncio
import html
import json
import logging
import os
import re
import struct
import tempfile
import time
from datetime import datetime, timezone

import aiohttp
from aiohttp import web
from bson import ObjectId
from pymongo import AsyncMongoClient
from telethon import TelegramClient, errors, events, functions, types, utils
from telethon.extensions import html as tl_html
from telethon.sessions import StringSession
from telethon.utils import get_peer_id
from telethon.tl.tlobject import TLObject as _TLObject

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
log = logging.getLogger("fwd-bot")

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
BOT_TOKEN = os.environ["BOT_TOKEN"]
MONGO_URI = os.environ["MONGO_URI"]
_ids = os.environ.get("ADMIN_IDS") or os.environ.get("OWNER_ID", "")
ADMIN_IDS = {int(x) for x in _ids.replace(" ", "").split(",") if x and x != "0"}

BOT_USERNAME = ""
users = routes = maps = settings = force_col = reqs = None  # Mongo collections, set in main()

# ───────────────────────── config (stored in Mongo: settings/{_id: "config"}) ─────────────────────────
config = {
    "font": "bold",
    "maintenance": False,
    "new_user_alert": True,
    "forwarded": 0,
    "max_routes": int(os.getenv("MAX_ROUTES", "5")),
    "max_dests": int(os.getenv("MAX_DESTS", "5")),
}


def esc(x) -> str:
    return html.escape(str(x), quote=False)


# ───────────────────────── stylish fonts ─────────────────────────
_SMALL_CAPS = "ᴀʙᴄᴅᴇꜰɢʜɪᴊᴋʟᴍɴᴏᴘǫʀꜱᴛᴜᴠᴡxʏᴢ"
MAP_BOLD: dict = {}
for _i in range(26):
    MAP_BOLD[65 + _i] = chr(0x1D5D4 + _i)
    MAP_BOLD[97 + _i] = chr(0x1D5EE + _i)
for _i in range(10):
    MAP_BOLD[48 + _i] = chr(0x1D7EC + _i)
MAP_CAPS = {}
for _i, _ch in enumerate(_SMALL_CAPS):
    MAP_CAPS[97 + _i] = _ch
    MAP_CAPS[65 + _i] = _ch
FONT_MAPS = {"caps": MAP_CAPS, "bold": MAP_BOLD, "plain": {}}
FONT_LABELS = {"caps": "Small Caps", "bold": "Bold Sans", "plain": "Plain"}


def ft(text: str) -> str:
    """Headings: 𝗕𝗼𝗹𝗱 𝗦𝗮𝗻𝘀."""
    return text.translate(MAP_BOLD)


def sf(text: str) -> str:
    """Button labels: the admin-selected body font."""
    return text.translate(FONT_MAPS.get(config.get("font", "bold"), MAP_BOLD))


_TAG_RE = re.compile(r"(<[^>]*>)")
_SKIP_OPEN = re.compile(r"<(code|pre|a)\b", re.I)
_SKIP_CLOSE = re.compile(r"</(code|pre|a)\s*>", re.I)
_PROTECT_RE = re.compile(r"(&#?\w+;|https?://\S+|t\.me/\S+|(?<![\w/])/[A-Za-z_]\w*|@\w+)")


def stylize(text: str) -> str:
    table = FONT_MAPS.get(config.get("font", "bold"), MAP_BOLD)
    if not table:
        return text
    out, skip = [], 0
    for part in _TAG_RE.split(text):
        if not part:
            continue
        if _TAG_RE.fullmatch(part):
            if _SKIP_OPEN.match(part):
                skip += 1
            elif _SKIP_CLOSE.match(part):
                skip = max(0, skip - 1)
            out.append(part)
        elif skip:
            out.append(part)
        else:
            out.append("".join(seg if i % 2 else seg.translate(table) for i, seg in enumerate(_PROTECT_RE.split(part))))
    return "".join(out)


# ───────────────────────── premium (custom) emoji ─────────────────────────
emoji_map: dict = {}
_emoji_re = None
ICONS_OK = True


def rebuild_emoji():
    global _emoji_re
    emoji_map.clear()
    try:
        pairs = json.loads(config.get("emoji_json") or "{}")
    except Exception:
        pairs = {}
    for key, doc_id in pairs.items():
        if not key:
            continue
        doc_id = int(doc_id)
        emoji_map[key] = doc_id
        base = key.replace("\ufe0f", "")
        if base:
            emoji_map.setdefault(base, doc_id)
            emoji_map.setdefault(base + "\ufe0f", doc_id)
    keys = sorted(emoji_map, key=len, reverse=True)
    _emoji_re = re.compile("|".join(re.escape(k) for k in keys)) if keys else None


def utf16_len(s: str) -> int:
    return len(s.encode("utf-16-le")) // 2


def add_custom_emoji(text, entities):
    if not _emoji_re or not text:
        return text, entities
    extra, u16, pos = [], 0, 0
    for m in _emoji_re.finditer(text):
        u16 += utf16_len(text[pos:m.start()])
        length = utf16_len(m.group())
        extra.append(types.MessageEntityCustomEmoji(offset=u16, length=length, document_id=emoji_map[m.group()]))
        u16 += length
        pos = m.end()
    if extra:
        entities = sorted(list(entities) + extra, key=lambda e: e.offset)
    return text, entities


class StyledHTML:
    """Parse mode for the bot's OWN texts: HTML + stylish font + premium emoji.
    Forwarded channel posts never go through this (they keep their original formatting)."""

    @staticmethod
    def parse(message):
        text, entities = tl_html.parse(stylize(message))
        return add_custom_emoji(text, entities)

    @staticmethod
    def unparse(text, entities):
        return tl_html.unparse(text, entities)


# ───────────────────────── colourful buttons (raw TL, layer 222+) ─────────────────────────
STYLE_API = os.environ.get("BUTTON_STYLES", "1").strip().lower() not in ("0", "off", "false", "no")
_STYLE_BIT = {"blue": 1, "red": 2, "green": 4}
_GREEN = {"new", "check_join", "adm_fadd", "bc_copy", "bc_fwd", "adm_wvid", "adm_wprev", "adm_eadd"}
_GREEN_PRE = ("add:",)
_RED = {"stop", "adm_close", "bc_cancel", "adm_ban", "adm_wrmv", "adm_eclr"}
_RED_PRE = ("rm:", "del:", "delok:", "fdel_")
style_state: dict = {"colors": None, "icons": None, "error": None}


def _styles_on() -> bool:
    return STYLE_API and style_state["colors"] is not False


def _auto_color(label: str, data: str):
    if "⬅️" in label or data == "noop":
        return None
    if data in _GREEN or data.startswith(_GREEN_PRE):
        return "green"
    if data in _RED or data.startswith(_RED_PRE):
        return "red"
    return "blue"


def _split_icon(label: str):
    if _emoji_re:
        m = _emoji_re.match(label)
        if m:
            rest = label[m.end():].lstrip()
            if rest:
                return rest, emoji_map[m.group()]
    return label, None


def _style_bytes(color, icon=None):
    flags = _STYLE_BIT.get(color, 0) | (8 if icon else 0)
    out = struct.pack("<II", 0x4FDD3430, flags)
    if icon:
        out += struct.pack("<q", int(icon))
    return out


def _parts(b):
    color, icon = b._sb
    if not _styles_on():
        return b._plain, None
    if icon and not ICONS_OK:
        icon = None
    if color not in _STYLE_BIT and not icon:
        return b._plain, None
    return (b._rest if icon else b._plain), _style_bytes(color, icon)


_VECTOR = 0x1CB5C415
_ser = _TLObject.serialize_bytes


class StyledButton(_TLObject):
    SUBCLASS_OF_ID = 0xBAD74A3

    def __init__(self, kind, plain, rest, payload, color, icon):
        self.kind = kind
        self.text = plain
        self._plain, self._rest, self._sb = plain, rest, (color, icon)
        self.data = payload if kind == "cb" else None
        self.url = payload if kind == "url" else None
        self.CONSTRUCTOR_ID = 0xE62BC960 if kind == "cb" else 0xD80C25EC

    def to_dict(self):
        return {"_": "StyledButton", "kind": self.kind, "text": self.text, "data": self.data,
                "url": self.url, "style": self._sb}

    def _bytes(self):
        text, sb = _parts(self)
        payload = self.data if self.kind == "cb" else self.url
        head = struct.pack("<II", self.CONSTRUCTOR_ID, (1 << 10) if sb else 0)
        return b"".join((head, sb or b"", _ser(text), _ser(payload)))


class StyledMarkup(_TLObject):
    CONSTRUCTOR_ID = 0x48A30254
    SUBCLASS_OF_ID = 0xE2E10EF2

    def __init__(self, rows):
        self.rows = rows

    def to_dict(self):
        return {"_": "StyledMarkup", "rows": [[b.to_dict() for b in r] for r in self.rows]}

    def _bytes(self):
        out = [struct.pack("<IIi", self.CONSTRUCTOR_ID, _VECTOR, len(self.rows))]
        for r in self.rows:
            out.append(struct.pack("<IIi", 0x77608B83, _VECTOR, len(r)))
            out.extend(b._bytes() for b in r)
        return b"".join(out)


def btn(label: str, data: str, color="auto"):
    if color == "auto":
        color = _auto_color(label, data)
    rest, icon = _split_icon(label)
    return StyledButton("cb", sf(label), sf(rest), data.encode(), color, icon)


def ubtn(label: str, url: str, color="blue"):
    rest, icon = _split_icon(label)
    return StyledButton("url", sf(label), sf(rest), url, color, icon)


def _markup(buttons):
    if not buttons or not isinstance(buttons, (list, tuple, StyledButton)):
        return buttons
    rows = buttons if isinstance(buttons, (list, tuple)) else [buttons]
    if not all(isinstance(r, (list, tuple)) for r in rows):
        rows = [rows]
    rows = [list(r) for r in rows if r]
    if not rows or not all(isinstance(b, StyledButton) for r in rows for b in r):
        return buttons
    return StyledMarkup(rows)


def _flat(buttons):
    if not buttons:
        return []
    if not isinstance(buttons, (list, tuple)):
        buttons = [buttons]
    out = []
    for r in buttons:
        out.extend(r if isinstance(r, (list, tuple)) else [r])
    return out


def _styled_info(buttons):
    col = ico = False
    if not _styles_on():
        return False, False
    for b in _flat(buttons):
        sb = getattr(b, "_sb", None)
        if sb:
            col = col or sb[0] in _STYLE_BIT
            ico = ico or bool(sb[1] and ICONS_OK)
    return col, ico


_NOT_STYLE = tuple(
    e for e in (
        getattr(errors, n, None) for n in (
            "MessageNotModifiedError", "FloodWaitError", "UserIsBlockedError", "PeerIdInvalidError",
            "InputUserDeactivatedError", "MessageIdInvalidError", "MessageDeleteForbiddenError",
            "ChatWriteForbiddenError", "UserDeactivatedError", "MessageEditTimeExpiredError",
            "MessageAuthorRequiredError", "SlowModeWaitError",
        )
    ) if isinstance(e, type)
)


async def _send_styled(fn, args, kwargs):
    """Send/edit with coloured buttons; if Telegram refuses: drop premium icons, then colours, and retry."""
    global ICONS_OK
    buttons = kwargs.get("buttons")
    col, ico = _styled_info(buttons)
    if "buttons" in kwargs:
        kwargs = {**kwargs, "buttons": _markup(buttons)}
    try:
        m = await fn(*args, **kwargs)
    except errors.RPCError as e:
        if (not col and not ico) or (_NOT_STYLE and isinstance(e, _NOT_STYLE)):
            raise
        err = f"{type(e).__name__}: {e}"
        if ico:
            ICONS_OK = False
            try:
                m = await fn(*args, **kwargs)
                style_state.update(icons=False, error=err)
                if col:
                    style_state["colors"] = True
                return m
            except errors.RPCError:
                pass
        prev = style_state["colors"]
        style_state["colors"] = False
        try:
            m = await fn(*args, **kwargs)
        except errors.RPCError:
            style_state["colors"] = prev
            if ico:
                ICONS_OK = True
            raise e
        style_state["error"] = err
        log.warning("Telegram rejected coloured buttons (%s) - plain buttons from now on.", err)
        return m
    if col:
        style_state.update(colors=True, error=None)
    if ico:
        style_state["icons"] = True
    return m


class StyledClient(TelegramClient):
    async def send_message(self, *args, **kwargs):
        return await _send_styled(super().send_message, args, kwargs)

    async def send_file(self, *args, **kwargs):
        return await _send_styled(super().send_file, args, kwargs)

    async def edit_message(self, *args, **kwargs):
        return await _send_styled(super().edit_message, args, kwargs)


bot = StyledClient(StringSession(), API_ID, API_HASH)
bot.parse_mode = StyledHTML()

# background tasks are kept referenced so Python never garbage-collects them mid-run
_tasks: set = set()


def spawn(coro):
    t = asyncio.ensure_future(coro)
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)
    return t


# ───────────────────────── Mongo layer ─────────────────────────
banned_ids: set = set()
force_cache: list = []
seen_users: dict = {}
fwd_buffer = 0
fwd_flushed_at = time.time()


async def load_caches():
    doc = await settings.find_one({"_id": "config"})
    if doc:
        config.update({k: v for k, v in doc.items() if k != "_id"})
    config["forwarded"] = int(config.get("forwarded") or 0)
    rebuild_emoji()
    banned_ids.clear()
    async for d in users.find({"banned": True}, {"_id": 1}):
        banned_ids.add(int(d["_id"]))
    await refresh_force()


async def refresh_force():
    rows = [d async for d in force_col.find({})]
    rows.sort(key=lambda r: r.get("created", 0))
    force_cache[:] = rows
    _mcache.clear()


async def set_config(key, value):
    config[key] = value
    await settings.update_one({"_id": "config"}, {"$set": {key: value}}, upsert=True)


async def flush_forwarded():
    global fwd_buffer, fwd_flushed_at
    if fwd_buffer:
        n, fwd_buffer = fwd_buffer, 0
        fwd_flushed_at = time.time()
        try:
            await settings.update_one({"_id": "config"}, {"$inc": {"forwarded": n}}, upsert=True)
        except Exception as e:
            fwd_buffer += n
            log.warning("could not flush counter: %s", e)


async def bump(n=1):
    global fwd_buffer
    config["forwarded"] += n
    fwd_buffer += n
    if fwd_buffer >= 50 or time.time() - fwd_flushed_at > 120:
        await flush_forwarded()


async def track_user(sender):
    if sender is None:
        return
    uid = sender.id
    now = time.time()
    last = seen_users.get(uid)
    if last and now - last < 300:
        return
    try:
        username = getattr(sender, "username", "") or ""
        res = await users.update_one(
            {"_id": uid},
            {"$set": {"first_name": getattr(sender, "first_name", "") or "", "username": username,
                      "username_lower": username.lower(), "last_active": int(now), "blocked": False,
                      "ah": getattr(sender, "access_hash", None)},
             "$setOnInsert": {"joined": int(now), "banned": False}},
            upsert=True,
        )
        seen_users[uid] = now
        if res.upserted_id is not None and config.get("new_user_alert", True):
            spawn(alert_new_user(sender))
    except Exception as e:
        log.warning("track_user failed: %s", e)


async def alert_new_user(sender):
    total = await users.count_documents({})
    name = esc(getattr(sender, "first_name", "") or "?")
    uname = f" (@{sender.username})" if getattr(sender, "username", None) else ""
    for a in ADMIN_IDS:
        try:
            await bot.send_message(a, f"🆕 <b>{ft('New user')}</b>\n{name}{uname}\n🆔 <code>{sender.id}</code>\n👥 Total: <b>{total}</b>")
        except Exception:
            pass


def user_peer(uid, ah):
    return types.InputPeerUser(uid, ah) if ah else uid


def chan_peer(d):
    """Stored channel dict -> InputPeerChannel (works after restarts: no entity cache needed)."""
    if d.get("cid") and d.get("ah") is not None:
        return types.InputPeerChannel(d["cid"], d["ah"])
    return None


async def any_peer(d):
    p = chan_peer(d)
    if p:
        return p
    try:  # routes saved by the old bot have no access hash
        return await bot.get_input_entity(d["id"])
    except Exception:
        return None


# ───────────────────────── force join (supports private request-to-join links) ─────────────────────────
_mcache: dict = {}   # uid -> (time, ok)
_notified: dict = {}


async def is_member(uid, ch, peer=None) -> bool:
    try:
        res = await bot(functions.channels.GetParticipantRequest(
            channel=types.InputChannel(ch["cid"], ch["ah"]),
            participant=peer or await bot.get_input_entity(uid)))
        return not isinstance(res.participant, (types.ChannelParticipantLeft, types.ChannelParticipantBanned))
    except errors.UserNotParticipantError:
        return False
    except Exception as e:  # bot removed / channel gone -> never lock users out
        log.warning("membership check failed for %s in %s: %s", uid, ch.get("title"), e)
        return True


async def missing_channels(uid, peer=None):
    miss = []
    for ch in force_cache:
        if await is_member(uid, ch, peer):
            continue
        # request-link channels: a sent join request counts as joined
        if ch.get("mode") == "request" and await reqs.find_one({"_id": f"{ch['_id']}_{uid}"}):
            continue
        miss.append(ch)
    return miss


async def owner_ok(uid) -> bool:
    """May this route owner's routes run? (not banned, still in the force-join channels)"""
    if uid in banned_ids:
        return False
    if uid in ADMIN_IDS or not force_cache:
        return True
    t = _mcache.get(uid)
    if t and time.time() - t[0] < 300:
        return t[1]
    u = await users.find_one({"_id": uid}, {"ah": 1}) or {}
    ok = not await missing_channels(uid, user_peer(uid, u.get("ah")))
    _mcache[uid] = (time.time(), ok)
    return ok


async def notify_paused(uid):
    if time.time() - _notified.get(uid, 0) < 3600:
        return
    _notified[uid] = time.time()
    try:
        u = await users.find_one({"_id": uid}, {"ah": 1}) or {}
        await bot.send_message(
            user_peer(uid, u.get("ah")),
            f"⚠️ <b>{ft('Forwarding paused')}</b>\nYou left a required channel. Send /start and join again to resume.")
    except Exception:
        pass


@bot.on(events.Raw(types.UpdateBotChatInviteRequester))
async def on_join_request(update):
    chat_id = get_peer_id(update.peer)
    if not any(c["_id"] == chat_id for c in force_cache):
        return
    await reqs.update_one(
        {"_id": f"{chat_id}_{update.user_id}"},
        {"$set": {"chat_id": chat_id, "user_id": update.user_id, "ts": datetime.now(timezone.utc)}},
        upsert=True)
    _mcache.pop(update.user_id, None)
    log.info("join request stored: %s -> %s", update.user_id, chat_id)


def join_buttons(missing):
    joins = [ubtn("📢 Join", ch["link"], "blue") for ch in missing]
    rows = [joins[i:i + 2] for i in range(0, len(joins), 2)]
    rows.append([btn("✅ I've Joined", "check_join", "green")])
    return rows


async def gate(event, with_video=False) -> bool:
    uid = event.sender_id
    sender = await event.get_sender()
    await track_user(sender)
    if uid in ADMIN_IDS:
        return True
    if uid in banned_ids:
        await bot.send_message(uid, f"🚫 <b>{ft('You are banned from using this bot.')}</b>")
        return False
    if config.get("maintenance"):
        await bot.send_message(uid, f"🛠 <b>{ft('Bot is under maintenance. Try again later.')}</b>")
        return False
    try:
        peer = await event.get_input_sender()
    except Exception:
        peer = None
    missing = await missing_channels(uid, peer)
    if missing:
        has_req = any(c.get("mode") == "request" for c in missing)
        text = (
            f"😍 <b>Hey {esc(getattr(sender, 'first_name', '') or 'there')}! Welcome!</b>\n\n"
            "🔴 <b>Join all channels below to use the bot</b>\n"
            + ("📨 <i>For private channels, just send a join request.</i>\n" if has_req else "")
            + "\n✅ <b>Then tap I've Joined</b>"
        )
        if with_video:
            await send_with_media(uid, text, join_buttons(missing))
        else:
            await bot.send_message(uid, text, buttons=join_buttons(missing))
        return False
    return True


# ───────────────────────── texts / menus ─────────────────────────
DEFAULT_WELCOME = (
    f"<b>{ft('Auto Forwarder Bot')}</b>\n\n"
    "Hey <b>{name}</b> 👋\n\n"
    "✨ <b>Features</b>\n"
    "⚡ Auto-forward posts from one channel to many\n"
    "🔀 Multiple routes: different sources, different destinations\n"
    "🎬 Text, photos, videos, files &amp; albums\n"
    "✏️ Edit sync &amp; 🗑 delete sync\n"
    "🏷 No “Forwarded from” tag\n"
    "🎛 Everything with simple buttons"
)

HELP_TEXT = (
    f"<b>{ft('How to use')}</b>\n\n"
    "1️⃣ Make me <b>admin</b> in your source channel.\n"
    "2️⃣ Make me <b>admin</b> in each destination with <i>Post Messages</i> "
    "(add <i>Edit</i> + <i>Delete Messages</i> for sync).\n"
    "3️⃣ Tap <b>New Route</b> → send the source → send destinations.\n\n"
    f"<b>{ft('Route options')}</b>\n"
    "⏸ Pause – stop forwarding for a while\n"
    "✏️ Edit Sync – edits in the source update the copies\n"
    "🗑 Delete Sync – deleting in the source deletes the copies\n"
    "🏷 Forward Tag – show “Forwarded from” (edit sync can't work with it)\n\n"
    f"<b>{ft('Commands')}</b>\n"
    "/start - Main menu\n/help - This help\n/id - Your Telegram ID\n/cancel - Cancel the current step"
)

VIDEO_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "welcome.mp4")


def welcome_text(name):
    return (config.get("welcome_text") or DEFAULT_WELCOME).replace("{name}", esc(name or "there"))


def link_row():
    links = []
    if config.get("support_link"):
        links.append(ubtn("🆘 Support", config["support_link"], "green"))
    if config.get("updates_link"):
        links.append(ubtn("📣 Updates", config["updates_link"], "blue"))
    return links


async def home_view(uid):
    rs = [r async for r in routes.find({"uid": uid})]
    text = (
        f"⚙️ <b>{ft('Your Routes')}</b>\n\n"
        "1️⃣ Make me <b>admin</b> in your channels\n"
        "2️⃣ Tap <b>New Route</b> and send the source channel\n"
        "3️⃣ Add destination channels\n\n"
        f"📊 Routes: <b>{len(rs)}/{config['max_routes']}</b>"
    )
    rows = [[btn(f"{'⏸' if r.get('paused') else '📥'} {r['source']['title'][:24]} → {len(r['dests'])}",
                 f"r:{r['_id']}")] for r in rs]
    rows.append([btn("➕ New Route", "new"), btn("📋 Help", "help")])
    if link_row():
        rows.append(link_row())
    if uid in ADMIN_IDS:
        rows.append([btn("🛡 Admin Panel", "adm_home")])
    return text, rows


def onoff(v):
    return "ON ✅" if v else "OFF ❌"


def route_view(r):
    rid = str(r["_id"])
    md = config["max_dests"]
    dl = "\n".join(f"  • {esc(d['title'])}" + ("" if chan_peer(d) else " ⚠️") for d in r["dests"]) or "  None yet"
    text = (
        f"📥 <b>{ft('Source')}</b>: {esc(r['source']['title'])}\n\n"
        f"📤 <b>{ft('Destinations')}</b> ({len(r['dests'])}/{md}):\n{dl}\n\n"
        f"▶️ Status: <b>{'Paused ⏸' if r.get('paused') else 'Running ✅'}</b>\n"
        f"✏️ Edit Sync: <b>{onoff(r.get('edit_sync', True))}</b>\n"
        f"🗑 Delete Sync: <b>{onoff(r.get('delete_sync', True))}</b>\n"
        f"🏷 Forward Tag: <b>{onoff(r.get('tag', False))}</b>"
    )
    if any(not chan_peer(d) for d in r["dests"]):
        text += "\n\n⚠️ <i>Remove and re-add the marked destinations once (saved by the old bot).</i>"
    rows = [[btn(f"❌ {d['title'][:28]}", f"rm:{rid}:{d['id']}")] for d in r["dests"]]
    if len(r["dests"]) < md:
        rows.append([btn("➕ Add Destination", f"add:{rid}")])
    rows.append([btn("▶️ Resume" if r.get("paused") else "⏸ Pause", f"p:{rid}"),
                 btn(f"✏️ Edit Sync: {'ON' if r.get('edit_sync', True) else 'OFF'}", f"te:{rid}")])
    rows.append([btn(f"🗑 Delete Sync: {'ON' if r.get('delete_sync', True) else 'OFF'}", f"td:{rid}"),
                 btn(f"🏷 Tag: {'ON' if r.get('tag', False) else 'OFF'}", f"tt:{rid}")])
    rows.append([btn("🗑 Delete Route", f"del:{rid}")])
    rows.append([btn("⬅️ Back", "home")])
    return text, rows


async def send_with_media(chat_id, text, buttons):
    media = config.get("welcome_media")
    if media and media.get("file_id"):
        try:
            return await bot.send_file(chat_id, media["file_id"], caption=text, buttons=buttons)
        except Exception as e:
            log.warning("welcome media failed (%s) - text only", e)
    elif os.path.exists(VIDEO_PATH):  # old welcome.mp4 next to bot.py: upload once, then reuse its file id
        try:
            m = await bot.send_file(chat_id, VIDEO_PATH, caption=text, buttons=buttons, supports_streaming=True)
            await set_config("welcome_media", {"file_id": utils.pack_bot_file_id(m.media), "kind": "video"})
            return m
        except Exception as e:
            log.warning("welcome.mp4 upload failed: %s", e)
    return await bot.send_message(chat_id, text, buttons=buttons)


async def send_welcome(chat_id, uid, name):
    _, rows = await home_view(uid)
    await send_with_media(chat_id, welcome_text(name), rows)


async def show(event, text, buttons=None):
    """Edit the button's message; if it carries media (welcome video), replace it with a text message."""
    try:
        msg = await event.get_message()
    except Exception:
        msg = None
    media = getattr(msg, "media", None)
    if media is not None and not isinstance(media, types.MessageMediaWebPage):
        try:
            await msg.delete()
        except Exception:
            pass
        return await bot.send_message(event.chat_id, text, buttons=buttons)
    try:
        return await event.edit(text, buttons=buttons)
    except errors.MessageNotModifiedError:
        return msg


def get_oid(rid):
    try:
        return ObjectId(rid)
    except Exception:
        return None


async def get_route(rid, uid):
    oid = get_oid(rid)
    return await routes.find_one({"_id": oid, "uid": uid}) if oid else None


# ───────────────────────── user commands ─────────────────────────
waiting: dict = {}    # user -> {"mode": "src"} | {"mode": "dest", "rid": ...}
awaiting: dict = {}   # admin -> admin input mode


@bot.on(events.NewMessage(pattern=r"^/start", func=lambda e: e.is_private))
async def cmd_start(event):
    waiting.pop(event.sender_id, None)
    if not await gate(event, with_video=True):
        return
    sender = await event.get_sender()
    await send_welcome(event.chat_id, event.sender_id, getattr(sender, "first_name", "") or "")


@bot.on(events.NewMessage(pattern=r"^/help", func=lambda e: e.is_private))
async def cmd_help(event):
    if await gate(event):
        await event.respond(HELP_TEXT, buttons=[[btn("⬅️ Back", "home")]])


@bot.on(events.NewMessage(pattern=r"^/id(@\w+)?\s*$", func=lambda e: e.is_private))
async def cmd_id(event):
    if await gate(event):
        await event.respond(f"🆔 <b>{ft('Your ID')}</b>: <code>{event.sender_id}</code>")


@bot.on(events.NewMessage(pattern=r"^/cancel", func=lambda e: e.is_private))
async def cmd_cancel(event):
    uid = event.sender_id
    waiting.pop(uid, None)
    was_admin = awaiting.pop(uid, None)
    if was_admin:
        return await event.respond("❌ Cancelled.", buttons=admin_menu())
    _, rows = await home_view(uid)
    await event.respond("❌ Cancelled.", buttons=rows)


# ───────────────────────── buttons ─────────────────────────
ADMIN_PREFIXES = ("adm_", "bc_", "fdel_", "fch_", "fmode_", "set_")


@bot.on(events.CallbackQuery)
async def on_button(event):
    data = event.data.decode()
    uid = event.sender_id

    if data == "check_join":
        _mcache.pop(uid, None)
        try:
            peer = await event.get_input_sender()
        except Exception:
            peer = None
        if await missing_channels(uid, peer):
            return await event.answer("⚠️ You haven't joined all required channels yet!", alert=True)
        await event.answer()
        try:
            await (await event.get_message()).delete()
        except Exception:
            pass
        if await gate(event):
            sender = await event.get_sender()
            await send_welcome(event.chat_id, uid, getattr(sender, "first_name", "") or "")
        return

    try:
        await event.answer()
    except Exception:
        pass
    if data == "noop":
        return
    if data.startswith(ADMIN_PREFIXES):
        if uid in ADMIN_IDS:
            await admin_callback(event, data, uid)
        return
    if not await gate(event):
        return
    waiting.pop(uid, None)
    p = data.split(":")
    a = p[0]

    if a == "home":
        return await show(event, *(await home_view(uid)))
    if a == "help":
        return await show(event, HELP_TEXT, [[btn("⬅️ Back", "home")]])
    if a == "new":
        if await routes.count_documents({"uid": uid}) >= config["max_routes"]:
            return await event.answer(f"Limit reached: max {config['max_routes']} routes.", alert=True)
        waiting[uid] = {"mode": "src"}
        return await show(event,
                          f"📥 <b>{ft('Send the source channel')}</b>\n\n"
                          "Forward any post from it, or send its @username / link / ID.\n"
                          "<i>You and the bot must both be admins there.</i>",
                          [[btn("⬅️ Cancel", "home")]])

    if len(p) < 2:
        return
    rid = p[1]
    r = await get_route(rid, uid)
    if not r:
        await event.answer("Route not found.", alert=True)
        return await show(event, *(await home_view(uid)))

    if a == "r":
        view = route_view(r)
    elif a == "add":
        waiting[uid] = {"mode": "dest", "rid": rid}
        view = (f"📤 <b>{ft('Send a destination channel')}</b>\n\n"
                "Forward any post from it, or send its @username / link / ID.\n"
                "<i>You can add several, one after another.</i>",
                [[btn("✅ Done", f"r:{rid}", "green")]])
    elif a in ("rm", "p", "te", "td", "tt"):
        if a == "rm":
            upd = {"$pull": {"dests": {"id": int(p[2])}}}
        else:
            field, default = {"p": ("paused", False), "te": ("edit_sync", True),
                              "td": ("delete_sync", True), "tt": ("tag", False)}[a]
            upd = {"$set": {field: not r.get(field, default)}}
        await routes.update_one({"_id": r["_id"]}, upd)
        view = route_view(await get_route(rid, uid))
    elif a == "del":
        view = (f"🗑 <b>{ft('Delete this route?')}</b>\n\n{esc(r['source']['title'])}",
                [[btn("✅ Yes, delete", f"delok:{rid}", "red"), btn("❌ No", f"r:{rid}", "blue")]])
    elif a == "delok":
        await routes.delete_one({"_id": r["_id"]})
        await maps.delete_many({"rid": rid})
        view = await home_view(uid)
    else:
        return
    await show(event, *view)


# ───────────────────────── channel lookup ─────────────────────────
async def bot_rights(peer):
    """None if the bot isn't admin, else a dict of its rights."""
    try:
        res = await bot(functions.channels.GetParticipantRequest(channel=peer, participant=types.InputPeerSelf()))
    except Exception:
        return None
    part = res.participant
    if isinstance(part, types.ChannelParticipantCreator):
        return {"post": True, "edit": True, "delete": True, "invite": True}
    if isinstance(part, types.ChannelParticipantAdmin):
        r = part.admin_rights
        return {"post": bool(r.post_messages), "edit": bool(r.edit_messages),
                "delete": bool(r.delete_messages), "invite": bool(r.invite_users)}
    return None


async def find_channel(msg):
    """Channel entity from a forwarded post, @username, t.me link or -100 ID."""
    ent, ref = None, None
    if msg.fwd_from:
        fid = msg.fwd_from.from_id
        if isinstance(fid, types.PeerChannel):
            ent = getattr(msg.forward, "chat", None)
            if ent is None or getattr(ent, "min", False):
                ref = fid
                ent = None
    else:
        t = (msg.raw_text or "").strip()
        m = re.search(r"(?:t\.me|telegram\.me)/([A-Za-z0-9_]{4,})/?$", t)
        if m:
            ref = m.group(1)
        elif re.fullmatch(r"-?\d+", t):
            ref = int(t)
        elif t.startswith("@"):
            ref = t[1:]
    if ent is None and ref is not None:
        try:
            ent = await bot.get_entity(ref)
        except Exception:
            ent = None
    return ent


async def resolve_channel(event, need_post=False):
    """-> (channel dict, rights, None) or (None, None, error text)."""
    ent = await find_channel(event.message)
    if not isinstance(ent, types.Channel) or not ent.broadcast:
        return None, None, ("❌ Channel not found. Make me admin there, then forward a post from it "
                            "or send its @username / ID.")
    peer = types.InputPeerChannel(ent.id, ent.access_hash)
    rights = await bot_rights(peer)
    if rights is None:
        return None, None, f"❌ Make me an <b>admin</b> in <b>{esc(ent.title)}</b> first."
    if need_post and not rights["post"]:
        return None, None, f"❌ Give me the <b>Post Messages</b> right in <b>{esc(ent.title)}</b>."
    try:
        res = await bot(functions.channels.GetParticipantRequest(channel=peer, participant=await event.get_input_sender()))
        is_admin = isinstance(res.participant, (types.ChannelParticipantCreator, types.ChannelParticipantAdmin))
    except Exception:
        is_admin = False
    if not is_admin and event.sender_id not in ADMIN_IDS:
        return None, None, f"❌ You are not an admin of <b>{esc(ent.title)}</b>."
    return {"id": get_peer_id(ent), "cid": ent.id, "ah": ent.access_hash, "title": ent.title}, rights, None


# ───────────────────────── private text input ─────────────────────────
@bot.on(events.NewMessage(func=lambda e: e.is_private))
async def on_private(event):
    uid = event.sender_id
    if (event.raw_text or "").strip().startswith("/"):
        return  # commands have their own handlers
    if uid in ADMIN_IDS and uid in awaiting:
        return await admin_input(event)
    w = waiting.get(uid)
    if not w:
        return
    if not await gate(event):
        waiting.pop(uid, None)
        return

    ch, rights, err = await resolve_channel(event, need_post=(w["mode"] == "dest"))
    if err:
        return await event.respond(err)

    if w["mode"] == "src":
        if await routes.count_documents({"uid": uid}) >= config["max_routes"]:
            waiting.pop(uid, None)
            return await event.respond(f"⚠️ Limit reached: max {config['max_routes']} routes.")
        if await routes.find_one({"uid": uid, "source.id": ch["id"]}):
            return await event.respond("⚠️ A route for this source already exists. Add destinations inside it.")
        res = await routes.insert_one({"uid": uid, "source": ch, "dests": [], "edit_sync": True,
                                       "delete_sync": True, "paused": False, "tag": False,
                                       "created": int(time.time())})
        rid = str(res.inserted_id)
        waiting[uid] = {"mode": "dest", "rid": rid}
        return await event.respond(
            f"✅ <b>{ft('Source set')}</b>: {esc(ch['title'])}\n\n"
            "Now send the destination channels (forward a post or send @username / ID).",
            buttons=[[btn("✅ Done", f"r:{rid}", "green")]])

    rid = w["rid"]
    r = await get_route(rid, uid)
    if not r:
        waiting.pop(uid, None)
        return await event.respond("Route not found. Send /start.")
    if ch["id"] == r["source"]["id"]:
        return await event.respond("⚠️ The source can't be a destination.")
    if any(d["id"] == ch["id"] for d in r["dests"]):
        return await event.respond("⚠️ Already added.")
    if len(r["dests"]) >= config["max_dests"]:
        return await event.respond(f"⚠️ Limit reached: max {config['max_dests']} destinations.")
    await routes.update_one({"_id": r["_id"]}, {"$push": {"dests": ch}})
    note = ""
    if not rights["edit"] or not rights["delete"]:
        note = "\n<i>Tip: give me Edit + Delete Messages rights there for edit/delete sync.</i>"
    await event.respond(f"✅ <b>{ft('Added')}</b>: {esc(ch['title'])}\nSend more or tap Done.{note}",
                        buttons=[[btn("✅ Done", f"r:{rid}", "green")]])


# ───────────────────────── forwarding engine ─────────────────────────
send_sem = asyncio.Semaphore(10)
warned: set = set()
_BLOCKED = tuple(e for e in (getattr(errors, n, None) for n in (
    "ChatWriteForbiddenError", "ChatAdminRequiredError", "ChannelPrivateError",
    "UserBannedInChannelError", "ChatSendMediaForbiddenError")) if isinstance(e, type))


async def warn_owner(r, d, text):
    key = (str(r["_id"]), d["id"])
    if key in warned:
        return
    warned.add(key)
    try:
        u = await users.find_one({"_id": r["uid"]}, {"ah": 1}) or {}
        await bot.send_message(user_peer(r["uid"], u.get("ah")), text)
    except Exception:
        pass


async def deliver(peer, src_peer, msgs, tag, reply):
    ids = [m.id for m in msgs]
    if reply and not tag:  # keep the reply chain: copy instead of forward
        try:
            if len(msgs) == 1:
                return [await bot.send_message(peer, msgs[0], reply_to=reply)]
            res = await bot.send_file(peer, [m.media for m in msgs], caption=[m.message or "" for m in msgs],
                                      reply_to=reply, parse_mode=None)
            return res if isinstance(res, list) else [res]
        except Exception as e:
            log.info("copy with reply failed (%s) - forwarding without reply", e)
    res = await bot.forward_messages(peer, ids, from_peer=src_peer, drop_author=not tag)
    return res if isinstance(res, list) else [res]


async def run_route(r, msgs):
    rid = str(r["_id"])
    src_peer = await msgs[0].get_input_chat()
    reply_src = next((m.reply_to_msg_id for m in msgs if m.reply_to_msg_id), None)
    for d in r["dests"]:
        peer = await any_peer(d)
        if peer is None:
            await warn_owner(r, d, f"⚠️ Please remove and re-add <b>{esc(d['title'])}</b> in your route "
                                   f"<b>{esc(r['source']['title'])}</b> (/start).")
            continue
        reply = None
        if reply_src:
            mp = await maps.find_one({"rid": rid, "dest": d["id"], "src": reply_src})
            reply = mp["dmsg"] if mp else None
        for attempt in range(2):
            try:
                async with send_sem:
                    res = await deliver(peer, src_peer, msgs, r.get("tag", False), reply)
                now = datetime.now(timezone.utc)
                docs = [{"rid": rid, "src_chat": r["source"]["id"], "src": m.id, "dest": d["id"],
                         "dmsg": x.id, "ts": now} for m, x in zip(msgs, res) if x is not None]
                if docs:
                    await maps.insert_many(docs)
                    await bump(len(docs))
                warned.discard((rid, d["id"]))
                break
            except errors.FloodWaitError as e:
                if attempt or e.seconds > 600:
                    log.warning("flood wait %ss on %s - skipped", e.seconds, d["title"])
                    break
                await asyncio.sleep(e.seconds + 1)
            except _BLOCKED:
                await warn_owner(r, d, f"⚠️ I can't post in <b>{esc(d['title'])}</b>. "
                                       "Check that I'm admin with <i>Post Messages</i>.")
                break
            except Exception as e:
                log.warning("forward error -> %s: %s", d["title"], e)
                break


async def handle_post(chat_id, msgs):
    async for r in routes.find({"source.id": chat_id, "paused": {"$ne": True}}):
        if not r["dests"]:
            continue
        if not await owner_ok(r["uid"]):
            spawn(notify_paused(r["uid"]))
            continue
        spawn(run_route(r, msgs))


def _is_channel_post(e):
    return e.is_channel and not e.is_group


@bot.on(events.NewMessage(func=lambda e: _is_channel_post(e) and not e.message.grouped_id and not e.message.action))
async def on_post(event):
    await handle_post(event.chat_id, [event.message])


@bot.on(events.Album(func=_is_channel_post))
async def on_album(event):
    await handle_post(event.chat_id, sorted(event.messages, key=lambda m: m.id))


@bot.on(events.MessageEdited(func=_is_channel_post))
async def on_edit(event):
    m = event.message
    async for r in routes.find({"source.id": event.chat_id, "edit_sync": {"$ne": False},
                                "tag": {"$ne": True}, "paused": {"$ne": True}}):
        dmap = {d["id"]: d for d in r["dests"]}
        async for mp in maps.find({"rid": str(r["_id"]), "src": m.id}):
            d = dmap.get(mp["dest"])
            peer = await any_peer(d) if d else None
            if peer is None:
                continue
            try:
                await bot.edit_message(peer, mp["dmsg"], text=m.message or "",
                                       formatting_entities=list(m.entities or []),
                                       link_preview=isinstance(m.media, types.MessageMediaWebPage))
            except errors.MessageNotModifiedError:
                pass
            except Exception as e:
                log.info("edit sync failed -> %s: %s", d["title"], e)


@bot.on(events.MessageDeleted)
async def on_delete(event):
    if not event.chat_id or not event.deleted_ids:
        return
    async for r in routes.find({"source.id": event.chat_id, "delete_sync": {"$ne": False}}):
        rid = str(r["_id"])
        dmap = {d["id"]: d for d in r["dests"]}
        by_dest: dict = {}
        async for mp in maps.find({"rid": rid, "src": {"$in": list(event.deleted_ids)}}):
            by_dest.setdefault(mp["dest"], []).append(mp["dmsg"])
        for dest, ids in by_dest.items():
            d = dmap.get(dest)
            peer = await any_peer(d) if d else None
            if peer is None:
                continue
            try:
                await bot.delete_messages(peer, ids)
            except Exception as e:
                log.info("delete sync failed -> %s: %s", d["title"], e)
        await maps.delete_many({"rid": rid, "src": {"$in": list(event.deleted_ids)}})


# ───────────────────────── admin panel ─────────────────────────
bc_draft: dict = {}
running_tasks: dict = {}
ADMIN_TEXT = f"🛡 <b>{ft('Admin Panel')}</b>\n\nChoose an option:"


def admin_menu():
    return [
        [btn("📊 Stats", "adm_stats"), btn("📢 Broadcast", "adm_bc")],
        [btn("🔒 Force Join", "adm_force"), btn("🎬 Welcome Setup", "adm_welcome")],
        [btn("💎 Premium Emoji", "adm_emoji"), btn("🚫 Ban / Unban", "adm_ban")],
        [btn("📤 Export Users", "adm_export"), btn("⚙️ Settings", "adm_settings")],
        [btn("❌ Close", "adm_close")],
    ]


async def safe_edit(event, *args, **kwargs):
    try:
        await event.edit(*args, **kwargs)
    except errors.MessageNotModifiedError:
        pass


@bot.on(events.NewMessage(pattern=r"^/admin", func=lambda e: e.is_private and e.sender_id in ADMIN_IDS))
async def cmd_admin(event):
    awaiting.pop(event.sender_id, None)
    await event.respond(ADMIN_TEXT, buttons=admin_menu())


def bc_buttons(pin):
    return [
        [btn("📨 Send as Copy", "bc_copy"), btn("↪️ Send as Forward", "bc_fwd")],
        [btn(f"📌 Pin: {'ON' if pin else 'OFF'}", "bc_pin")],
        [btn("❌ Cancel", "bc_cancel")],
    ]


async def show_force(event):
    text = f"🔒 <b>{ft('Force Join Channels')}</b>\n\n"
    text += "\n".join(
        f"{i}. {esc(c['title'])} — {'📨 request link' if c.get('mode') == 'request' else '🔗 direct link'}"
        for i, c in enumerate(force_cache, 1)) or "None set — users can use the bot freely."
    text += "\n\n<i>Request link: users only send a join request and that counts as joined.</i>"
    rows = [[btn(f"🔒 {c['title'][:26]}", f"fch_{c['_id']}")] for c in force_cache]
    rows += [[btn("➕ Add Channel", "adm_fadd")], [btn("⬅️ Back", "adm_home")]]
    await safe_edit(event, text, buttons=rows)


async def show_force_channel(event, cid):
    ch = next((c for c in force_cache if c["_id"] == cid), None)
    if not ch:
        return await show_force(event)
    mode = ch.get("mode", "direct")
    text = (f"🔒 <b>{esc(ch['title'])}</b>\n\n"
            f"🆔 <code>{ch['_id']}</code>\n"
            f"🔗 Link: <code>{esc(ch['link'])}</code>\n"
            f"Mode: <b>{'📨 Request to join' if mode == 'request' else '🔗 Direct join'}</b>\n"
            f"Requests stored: <b>{await reqs.count_documents({'chat_id': cid})}</b>")
    await safe_edit(event, text, buttons=[
        [btn("🔁 Switch to Direct link" if mode == "request" else "🔁 Switch to Request link", f"fmode_{cid}")],
        [btn("🗑 Remove", f"fdel_{cid}")],
        [btn("⬅️ Back", "adm_force")],
    ])


async def make_link(ch, mode, username=None):
    if mode == "direct" and username:
        return f"https://t.me/{username}"
    inv = await bot(functions.messages.ExportChatInviteRequest(
        peer=types.InputPeerChannel(ch["cid"], ch["ah"]), request_needed=(mode == "request"),
        title="Force Join"))
    return inv.link


async def show_settings(event):
    await safe_edit(event, f"⚙️ <b>{ft('Settings')}</b>", buttons=[
        [btn(f"🛠 Maintenance: {'ON' if config.get('maintenance') else 'OFF'}", "set_maint")],
        [btn(f"🔤 Font: {FONT_LABELS.get(config.get('font', 'bold'), 'Bold Sans')}", "set_font")],
        [btn(f"🆕 New-user alert: {'ON' if config.get('new_user_alert', True) else 'OFF'}", "set_alert")],
        [btn(f"🔀 Max routes: {config['max_routes']}", "set_lr"),
         btn(f"📤 Max dests: {config['max_dests']}", "set_ld")],
        [btn("⬅️ Back", "adm_home")],
    ])


async def show_welcome_setup(event):
    media = config.get("welcome_media")
    text = (
        f"🎬 <b>{ft('Welcome Setup')}</b>\n\n"
        f"🎞 Media: <b>{esc(media.get('kind', 'set')) if media else 'not set'}</b>\n"
        f"📝 Text: <b>{'custom' if config.get('welcome_text') else 'default'}</b>\n"
        f"🆘 Support link: <b>{esc(config.get('support_link') or 'not set')}</b>\n"
        f"📣 Updates link: <b>{esc(config.get('updates_link') or 'not set')}</b>"
    )
    await safe_edit(event, text, buttons=[
        [btn("🎬 Set Video", "adm_wvid"), btn("📝 Set Text", "adm_wtxt")],
        [btn("👁 Preview", "adm_wprev"), btn("🗑 Remove Video", "adm_wrmv")],
        [btn("🆘 Support Link", "adm_wsup"), btn("📣 Updates Link", "adm_wupd")],
        [btn("♻️ Reset Text", "adm_wrst")],
        [btn("⬅️ Back", "adm_home")],
    ])


premium_status: dict = {"text": None}


async def probe_styles(chat_id) -> bool:
    style_state.update(colors=None, error=None)
    try:
        m = await bot.send_message(chat_id, ".", buttons=[[btn("Test", "noop", "green")]], silent=True)
    except Exception as e:
        log.info("style probe could not message %s: %s", chat_id, e)
        return False
    try:
        await m.delete()
    except Exception:
        pass
    return True


async def probe_premium(chat_id):
    global ICONS_OK
    premium_status["text"] = None
    style_state["icons"] = None
    ICONS_OK = True
    if not emoji_map:
        return
    sample = next(iter(emoji_map))
    try:
        m = await bot.send_message(chat_id, sample, silent=True)
        premium_status["text"] = any(isinstance(e, types.MessageEntityCustomEmoji) for e in (m.entities or []))
        await m.delete()
    except Exception as e:
        log.info("premium text probe failed: %s", e)
    if _styles_on():
        try:
            m = await bot.send_message(chat_id, ".", buttons=[[btn(f"{sample} Test", "noop", "green")]], silent=True)
            await m.delete()
        except Exception as e:
            log.info("premium icon probe failed: %s", e)


def _tick(v, ok="✅ working"):
    return ok if v else ("⚠️ not accepted by Telegram" if v is False else "❔ not tested")


def emoji_status_text():
    text = (f"Premium emoji in text: <b>{_tick(premium_status['text'])}</b>\n"
            f"Button colours: <b>{_tick(style_state['colors'], '✅ accepted')}</b>\n"
            f"Premium icons on buttons: <b>{_tick(style_state['icons'])}</b>")
    if not emoji_map:
        text += "\n<i>No premium emoji saved yet - tap Add Emoji.</i>"
    if style_state.get("error"):
        text += f"\n<i>Telegram said: {esc(style_state['error'])}</i>"
    return text


async def show_emoji_panel(event):
    try:
        n = len(json.loads(config.get("emoji_json") or "{}"))
    except Exception:
        n = 0
    text = (f"💎 <b>{ft('Premium Emoji')}</b>\n\nSaved: <b>{n}</b>\n{emoji_status_text()}\n\n"
            "Send me a message with premium emoji. Each one replaces its normal version everywhere "
            "(texts and button icons).\n\n"
            "Used in the bot: ✅ ❌ ⚡ ➕ 📥 📤 ⏸ ▶️ ✏️ 🗑 🏷 📋 🛡 📊 📢 🔒 🎬 ⚙️ 🆘 📣 😍 🔴 👋 ✨\n\n"
            "<i>Works only if the bot's owner account has Telegram Premium (or the bot has a Fragment "
            "username). Otherwise normal emoji are used.</i>")
    await safe_edit(event, text, buttons=[
        [btn("➕ Add Emoji", "adm_eadd"), btn("📋 Saved", "adm_elist")],
        [btn("🧪 Test", "adm_etest"), btn("🧹 Clear All", "adm_eclr")],
        [btn("⬅️ Back", "adm_home")],
    ])


async def stats_text():
    now = int(time.time())
    await flush_forwarded()
    total = await users.count_documents({})
    new24 = await users.count_documents({"joined": {"$gt": now - 86400}})
    active24 = await users.count_documents({"last_active": {"$gt": now - 86400}})
    blocked = await users.count_documents({"blocked": True})
    n_routes = paused = n_dests = 0
    owners = set()
    async for r in routes.find({}, {"dests": 1, "paused": 1, "uid": 1}):
        n_routes += 1
        paused += bool(r.get("paused"))
        n_dests += len(r.get("dests", []))
        owners.add(r.get("uid"))
    return (
        f"📊 <b>{ft('Bot Statistics')}</b>\n\n"
        f"👥 Total users: <b>{total}</b>\n"
        f"🆕 New (24h): <b>{new24}</b>\n"
        f"🟢 Active (24h): <b>{active24}</b>\n"
        f"🚫 Banned: <b>{len(banned_ids)}</b>\n"
        f"⛔ Blocked the bot: <b>{blocked}</b>\n\n"
        f"🔀 Routes: <b>{n_routes}</b> (⏸ {paused} paused)\n"
        f"👤 Users with routes: <b>{len(owners)}</b>\n"
        f"📤 Destinations: <b>{n_dests}</b>\n"
        f"⚡ Posts forwarded: <b>{config['forwarded']}</b>\n"
        f"🔒 Force-join channels: <b>{len(force_cache)}</b>"
    )


async def admin_callback(event, data, uid):
    if data == "adm_home":
        awaiting.pop(uid, None)
        await show(event, ADMIN_TEXT, admin_menu())
    elif data == "adm_close":
        awaiting.pop(uid, None)
        await event.delete()
    elif data == "adm_stats":
        await safe_edit(event, await stats_text(),
                        buttons=[[btn("🔄 Refresh", "adm_stats"), btn("⬅️ Back", "adm_home")]])
    elif data == "adm_force":
        await show_force(event)
    elif data == "adm_fadd":
        awaiting[uid] = "fadd"
        await safe_edit(event,
                        f"➕ <b>{ft('Add force-join channel')}</b>\n\n"
                        "Make the bot <b>admin</b> there with the <i>Invite Users</i> right.\n\n"
                        "Then forward any post from the channel, or send its @username / -100… ID.\n\n"
                        "Private channels get a <b>request-to-join</b> link automatically "
                        "(you can switch it later).\n\n/cancel to abort",
                        buttons=[[btn("⬅️ Back", "adm_force")]])
    elif data.startswith("fch_"):
        await show_force_channel(event, int(data[4:]))
    elif data.startswith("fmode_"):
        cid = int(data[6:])
        ch = next((c for c in force_cache if c["_id"] == cid), None)
        if ch:
            new = "direct" if ch.get("mode") == "request" else "request"
            try:
                ent = await bot.get_entity(types.InputPeerChannel(ch["cid"], ch["ah"]))
                link = await make_link(ch, new, getattr(ent, "username", None))
                await force_col.update_one({"_id": cid}, {"$set": {"mode": new, "link": link}})
                await refresh_force()
            except Exception as e:
                await event.answer(f"Couldn't create link: {type(e).__name__}. Give the bot Invite Users.", alert=True)
        await show_force_channel(event, cid)
    elif data.startswith("fdel_"):
        cid = int(data[5:])
        await force_col.delete_one({"_id": cid})
        await reqs.delete_many({"chat_id": cid})
        await refresh_force()
        await show_force(event)
    elif data == "adm_ban":
        awaiting[uid] = "ban"
        await safe_edit(event,
                        f"🚫 <b>{ft('Ban / Unban')}</b>\n\nSend the user's ID or @username, or forward their message. "
                        "Sending again toggles the ban. Banned users' routes stop too.\n\n/cancel to abort",
                        buttons=[[btn("⬅️ Back", "adm_home")]])
    elif data == "adm_bc":
        awaiting[uid] = "bc"
        n = await users.count_documents({"banned": {"$ne": True}, "blocked": {"$ne": True}})
        await safe_edit(event,
                        f"📢 <b>{ft('Broadcast')}</b>\n\nSend the message to broadcast — text, photo, video, "
                        f"document, anything.\nRecipients: <b>{n}</b>\n\n/cancel to abort",
                        buttons=[[btn("⬅️ Back", "adm_home")]])
    elif data == "bc_pin":
        draft = bc_draft.get(uid)
        if draft:
            draft["pin"] = not draft["pin"]
            await safe_edit(event, buttons=bc_buttons(draft["pin"]))
    elif data in ("bc_copy", "bc_fwd"):
        draft = bc_draft.pop(uid, None)
        if not draft:
            return await safe_edit(event, "⌛ Draft expired. Open /admin → Broadcast again.")
        old = running_tasks.get(uid)
        if old and not old.done():
            return await event.answer("A broadcast is already running.", alert=True)
        await safe_edit(event, f"🚀 <b>{ft('Broadcast started')}</b>")
        running_tasks[uid] = spawn(do_broadcast(uid, draft["msg_id"], data == "bc_fwd", draft["pin"]))
    elif data == "bc_cancel":
        bc_draft.pop(uid, None)
        await safe_edit(event, "❌ Broadcast cancelled.", buttons=[[btn("⬅️ Back", "adm_home")]])
    elif data == "adm_export":
        n = 0
        with tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False, encoding="utf-8") as f:
            path = f.name
            f.write("user_id,username,first_name,joined_unix,banned,blocked,routes\n")
            counts: dict = {}
            async for r in routes.find({}, {"uid": 1}):
                counts[r["uid"]] = counts.get(r["uid"], 0) + 1
            async for d in users.find({}):
                name = (d.get("first_name") or "").replace(",", " ").replace("\n", " ")
                f.write(f"{d['_id']},{d.get('username') or ''},{name},{d.get('joined', '')},"
                        f"{int(bool(d.get('banned')))},{int(bool(d.get('blocked')))},{counts.get(d['_id'], 0)}\n")
                n += 1
        try:
            await bot.send_file(uid, path, caption=f"📤 {n} users", file_name="users_export.csv")
        finally:
            os.remove(path)
    elif data == "adm_settings":
        await show_settings(event)
    elif data == "set_maint":
        await set_config("maintenance", not config.get("maintenance", False))
        await show_settings(event)
    elif data == "set_alert":
        await set_config("new_user_alert", not config.get("new_user_alert", True))
        await show_settings(event)
    elif data == "set_font":
        order = ["caps", "bold", "plain"]
        cur = config.get("font", "bold")
        await set_config("font", order[(order.index(cur) + 1) % 3 if cur in order else 0])
        await show_settings(event)
    elif data in ("set_lr", "set_ld"):
        awaiting[uid] = data
        what = "routes per user" if data == "set_lr" else "destinations per route"
        await safe_edit(event, f"🔢 Send the new max <b>{what}</b> (1–100).\n\n/cancel to abort",
                        buttons=[[btn("⬅️ Back", "adm_settings")]])
    elif data == "adm_emoji":
        awaiting.pop(uid, None)
        await show_emoji_panel(event)
    elif data == "adm_eadd":
        awaiting[uid] = "emoji"
        await safe_edit(event, f"💎 <b>{ft('Add premium emoji')}</b>\n\nSend a message containing the premium "
                               "versions of the emoji you want.\n\n/cancel to abort",
                        buttons=[[btn("⬅️ Back", "adm_emoji")]])
    elif data == "adm_elist":
        try:
            pairs = json.loads(config.get("emoji_json") or "{}")
        except Exception:
            pairs = {}
        body = "\n".join(f"{k} → <code>{v}</code>" for k, v in list(pairs.items())[:40]) or "None saved yet."
        await safe_edit(event, f"📋 <b>{ft('Saved premium emoji')}</b>\n\n{body}",
                        buttons=[[btn("⬅️ Back", "adm_emoji")]])
    elif data == "adm_etest":
        await safe_edit(event, f"🧪 {ft('Testing…')}")
        await probe_styles(uid)
        await probe_premium(uid)
        await show_emoji_panel(event)
    elif data == "adm_eclr":
        await set_config("emoji_json", None)
        rebuild_emoji()
        premium_status["text"] = None
        style_state["icons"] = None
        await show_emoji_panel(event)
    elif data == "adm_welcome":
        awaiting.pop(uid, None)
        await show_welcome_setup(event)
    elif data == "adm_wvid":
        awaiting[uid] = "wvid"
        await safe_edit(event, f"🎬 <b>{ft('Set welcome video')}</b>\n\nSend a short video, GIF or photo.\n\n/cancel to abort",
                        buttons=[[btn("⬅️ Back", "adm_welcome")]])
    elif data == "adm_wtxt":
        awaiting[uid] = "wtxt"
        await safe_edit(event, f"📝 <b>{ft('Set welcome text')}</b>\n\nSend the text shown on /start. Bold/italic is kept. "
                               "Write <code>{name}</code> for the user's first name. Max 700 characters.\n\n/cancel to abort",
                        buttons=[[btn("⬅️ Back", "adm_welcome")]])
    elif data in ("adm_wsup", "adm_wupd"):
        awaiting[uid] = "wsup" if data == "adm_wsup" else "wupd"
        label = "Support" if data == "adm_wsup" else "Updates"
        await safe_edit(event, f"🔗 <b>{ft(label + ' link')}</b>\n\nSend a link (<code>https://…</code> or "
                               "<code>t.me/…</code>), or <code>off</code> to remove it.\n\n/cancel to abort",
                        buttons=[[btn("⬅️ Back", "adm_welcome")]])
    elif data == "adm_wprev":
        await send_welcome(uid, uid, "Admin")
    elif data == "adm_wrmv":
        await set_config("welcome_media", None)
        await show_welcome_setup(event)
    elif data == "adm_wrst":
        await set_config("welcome_text", None)
        await show_welcome_setup(event)


@bot.on(events.CallbackQuery(data=b"stop"))
async def on_stop(event):
    task = running_tasks.get(event.sender_id)
    if task and not task.done():
        task.cancel()


async def admin_input(event):
    uid = event.sender_id
    mode = awaiting.pop(uid)
    text = (event.raw_text or "").strip()

    if mode == "bc":
        bc_draft[uid] = {"msg_id": event.id, "pin": False}
        n = await users.count_documents({"banned": {"$ne": True}, "blocked": {"$ne": True}})
        await event.reply(f"📢 <b>{ft('Ready to broadcast')}</b> to <b>{n}</b> users.\nHow should it be delivered?",
                          buttons=bc_buttons(False))
    elif mode == "fadd":
        await add_force_channel(event)
    elif mode == "ban":
        await toggle_ban(event)
    elif mode == "emoji":
        await save_premium_emoji(event)
    elif mode == "wvid":
        await save_welcome_media(event)
    elif mode == "wtxt":
        body = (event.message.text or "").strip()
        if not body or len(text) > 700:
            awaiting[uid] = "wtxt"
            return await event.respond("❌ Send text of 1–700 characters (/cancel).")
        await set_config("welcome_text", body)
        await event.respond(f"✅ <b>{ft('Welcome text saved')}</b>",
                            buttons=[[btn("👁 Preview", "adm_wprev"), btn("🎬 Welcome Setup", "adm_welcome")]])
    elif mode in ("wsup", "wupd"):
        key = "support_link" if mode == "wsup" else "updates_link"
        link = text
        if link.lower() in ("off", "none", "remove"):
            link = None
        else:
            if re.match(r"^(t\.me|telegram\.me)/", link, re.I):
                link = "https://" + link
            if not re.match(r"^https?://\S+\.\S+$", link):
                awaiting[uid] = mode
                return await event.respond("❌ That doesn't look like a link. Try again, or send <code>off</code> (/cancel).")
        await set_config(key, link)
        await event.respond(f"✅ <b>{ft('Saved')}</b>",
                            buttons=[[btn("👁 Preview", "adm_wprev"), btn("🎬 Welcome Setup", "adm_welcome")]])
    elif mode in ("set_lr", "set_ld"):
        if not text.isdigit() or not 1 <= int(text) <= 100:
            awaiting[uid] = mode
            return await event.respond("❌ Send a number from 1 to 100 (/cancel).")
        await set_config("max_routes" if mode == "set_lr" else "max_dests", int(text))
        await event.respond(f"✅ <b>{ft('Saved')}</b>", buttons=[[btn("⚙️ Settings", "adm_settings")]])


async def add_force_channel(event):
    uid = event.sender_id
    ent = await find_channel(event.message)
    if not isinstance(ent, types.Channel):
        awaiting[uid] = "fadd"
        return await event.respond("❌ Channel not found. Make the bot admin there, then forward a post from it (/cancel).")
    peer = types.InputPeerChannel(ent.id, ent.access_hash)
    rights = await bot_rights(peer)
    if rights is None:
        awaiting[uid] = "fadd"
        return await event.respond(f"❌ The bot is not an admin in <b>{esc(ent.title)}</b> yet (/cancel).")
    chat_id = get_peer_id(ent)
    if any(c["_id"] == chat_id for c in force_cache):
        return await event.respond("⚠️ Already added.", buttons=[[btn("🔒 Force Join List", "adm_force")]])
    ch = {"_id": chat_id, "cid": ent.id, "ah": ent.access_hash, "title": ent.title,
          "mode": "direct" if ent.username else "request", "created": int(time.time())}
    try:
        ch["link"] = await make_link(ch, ch["mode"], ent.username)
    except Exception:
        awaiting[uid] = "fadd"
        return await event.respond(f"❌ Give the bot the <b>Invite Users</b> admin right in <b>{esc(ent.title)}</b> "
                                   "so it can create the join link, then send it again (/cancel).")
    await force_col.insert_one(ch)
    await refresh_force()
    await event.respond(
        f"✅ <b>{ft('Added')}</b>: {esc(ent.title)}\n"
        f"Mode: <b>{'📨 request to join' if ch['mode'] == 'request' else '🔗 direct join'}</b>\n"
        "Users must join (or request to join) before using the bot.",
        buttons=[[btn("🔒 Force Join List", "adm_force"), btn("🛡 Panel", "adm_home")]])


async def toggle_ban(event):
    msg = event.message
    target = None
    if msg.fwd_from and isinstance(msg.fwd_from.from_id, types.PeerUser):
        target = msg.fwd_from.from_id.user_id
    else:
        t = (msg.raw_text or "").strip()
        if re.fullmatch(r"\d+", t):
            target = int(t)
        elif t.startswith("@"):
            d = await users.find_one({"username_lower": t[1:].lower()}, {"_id": 1})
            target = int(d["_id"]) if d else None
    if target is None:
        awaiting[event.sender_id] = "ban"
        return await event.respond("❌ User not found. Send a numeric ID, a known @username, or forward their message (/cancel).")
    if target in ADMIN_IDS:
        return await event.respond("❌ You can't ban an admin.")
    doc = await users.find_one({"_id": target})
    new = True if not doc else not bool(doc.get("banned"))
    now = int(time.time())
    await users.update_one({"_id": target}, {"$set": {"banned": new},
                                             "$setOnInsert": {"joined": now, "last_active": now, "blocked": False}},
                           upsert=True)
    (banned_ids.add if new else banned_ids.discard)(target)
    _mcache.pop(target, None)
    await event.respond(f"{'🚫 Banned' if new else '✅ Unbanned'} <code>{target}</code>",
                        buttons=[[btn("🚫 Ban / Unban another", "adm_ban"), btn("🛡 Panel", "adm_home")]])


async def save_premium_emoji(event):
    uid = event.sender_id
    msg = event.message
    ents = [e for e in (msg.entities or []) if isinstance(e, types.MessageEntityCustomEmoji)]
    if not ents:
        awaiting[uid] = "emoji"
        return await event.respond("❌ No premium emoji in that message. Send one with premium emoji (/cancel).")
    inner = utils.get_inner_text(msg.raw_text or "", ents)
    try:
        pairs = json.loads(config.get("emoji_json") or "{}")
    except Exception:
        pairs = {}
    added = []
    for ent, ch in zip(ents, inner):
        ch = ch.strip()
        if ch:
            pairs[ch] = int(ent.document_id)
            added.append(ch)
    await set_config("emoji_json", json.dumps(pairs, ensure_ascii=False))
    rebuild_emoji()
    await event.respond(f"✅ <b>{ft('Saved')}</b> {len(added)}: {' '.join(added)}\n\n⏳ Testing with Telegram…")
    await probe_styles(uid)
    await probe_premium(uid)
    await event.respond(f"💎 <b>{ft('Premium Emoji')}</b>\n\n{emoji_status_text()}",
                        buttons=[[btn("➕ Add More", "adm_eadd"), btn("💎 Premium Emoji", "adm_emoji")]])


async def save_welcome_media(event):
    msg = event.message
    kind = "video" if msg.video else "gif" if msg.gif else "photo" if msg.photo else None
    if not kind and msg.document and (getattr(msg.file, "mime_type", "") or "").startswith("video/"):
        kind = "video"
    file_id = utils.pack_bot_file_id(msg.media) if kind else None
    if not file_id:
        awaiting[event.sender_id] = "wvid"
        return await event.respond("❌ Please send a video, GIF or photo (/cancel).")
    await set_config("welcome_media", {"file_id": file_id, "kind": kind})
    await event.respond(f"✅ <b>{ft('Welcome media saved')}</b> ({kind})",
                        buttons=[[btn("👁 Preview", "adm_wprev"), btn("🎬 Welcome Setup", "adm_welcome")]])


async def do_broadcast(admin_id, msg_id, as_forward, pin):
    targets = [(int(d["_id"]), d.get("ah")) async for d in
               users.find({"banned": {"$ne": True}, "blocked": {"$ne": True}}, {"ah": 1})]
    status = await bot.send_message(admin_id, f"📢 <b>{ft('Broadcasting…')}</b> 0 / {len(targets)}",
                                    buttons=[[btn("🛑 Stop", "stop")]])
    sent = failed = 0
    blocked_ids = []
    try:
        for i, (u, ah) in enumerate(targets, 1):
            for _ in range(2):
                try:
                    m = await bot.forward_messages(user_peer(u, ah), msg_id, from_peer=admin_id,
                                                   drop_author=not as_forward)
                    sent += 1
                    if pin:
                        try:
                            await bot.pin_message(user_peer(u, ah), m, notify=False)
                        except Exception:
                            pass
                    break
                except errors.FloodWaitError as e:
                    await asyncio.sleep(e.seconds + 1)
                except (errors.UserIsBlockedError, errors.InputUserDeactivatedError):
                    blocked_ids.append(u)
                    break
                except Exception:
                    failed += 1
                    break
            else:
                failed += 1
            if i % 50 == 0:
                try:
                    await status.edit(f"📢 <b>{ft('Broadcasting…')}</b> {i} / {len(targets)}",
                                      buttons=[[btn("🛑 Stop", "stop")]])
                except Exception:
                    pass
            await asyncio.sleep(0.05)
    except asyncio.CancelledError:
        if blocked_ids:
            await users.update_many({"_id": {"$in": blocked_ids}}, {"$set": {"blocked": True}})
        await status.edit(f"🛑 <b>{ft('Broadcast stopped')}</b>\nSent: {sent} | Blocked: {len(blocked_ids)} | Failed: {failed}")
        raise
    if blocked_ids:
        await users.update_many({"_id": {"$in": blocked_ids}}, {"$set": {"blocked": True}})
    await status.edit(f"✅ <b>{ft('Broadcast finished')}</b>\n\n📨 Sent: <b>{sent}</b>\n"
                      f"⛔ Blocked/deleted: <b>{len(blocked_ids)}</b>\n❌ Failed: <b>{failed}</b>",
                      buttons=[[btn("🛡 Panel", "adm_home")]])


# ───────────────────────── web server + keep-alive + main ─────────────────────────
async def start_web():
    async def health(_):
        return web.Response(text="ok")

    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/health", health)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.environ.get("PORT", "10000"))
    await web.TCPSite(runner, "0.0.0.0", port).start()
    log.info("Health server on :%s", port)


async def keep_alive():
    """Self-ping every 9 min so Render's free plan doesn't sleep (MTProto needs a live connection)."""
    base = os.environ.get("RENDER_EXTERNAL_URL") or os.environ.get("KEEPALIVE_URL")
    if not base:
        return
    url = base.rstrip("/") + "/health"
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as s:
        while True:
            await asyncio.sleep(540)
            try:
                async with s.get(url) as r:
                    log.info("keep-alive → %s", r.status)
            except Exception as e:
                log.warning("keep-alive failed: %s", e)


async def main():
    global users, routes, maps, settings, force_col, reqs, BOT_USERNAME
    await start_web()
    spawn(keep_alive())
    if not ADMIN_IDS:
        log.warning("ADMIN_IDS is empty — admin panel disabled.")
    db = AsyncMongoClient(MONGO_URI)["fwdbot"]
    users, routes, maps, settings = db["users"], db["routes"], db["maps"], db["settings"]
    force_col, reqs = db["force_channels"], db["join_requests"]
    await routes.create_index("uid")
    await routes.create_index("source.id")
    await maps.create_index([("rid", 1), ("src", 1)])
    await maps.create_index("ts", expireAfterSeconds=7 * 86400)       # mappings kept 7 days
    await reqs.create_index("chat_id")
    await reqs.create_index("ts", expireAfterSeconds=30 * 86400)      # join requests count for 30 days
    await users.create_index("username_lower")
    await load_caches()

    attempt = 0
    while True:
        try:
            await bot.start(bot_token=BOT_TOKEN)
            break
        except (ValueError, ConnectionError, OSError, asyncio.TimeoutError) as e:
            attempt += 1
            wait = min(15 * attempt, 120)
            log.warning("Telegram login failed (%s) - retry in %ds", e, wait)
            try:
                await bot.disconnect()
            except Exception:
                pass
            await asyncio.sleep(wait)
    BOT_USERNAME = (await bot.get_me()).username
    if STYLE_API:
        for a in ADMIN_IDS:
            if await probe_styles(a):
                if emoji_map:
                    await probe_premium(a)
                break
    log.info("Bot @%s is running", BOT_USERNAME)
    try:
        await bot.run_until_disconnected()
    finally:
        await flush_forwarded()


if __name__ == "__main__":
    bot.loop.run_until_complete(main())

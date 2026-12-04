"""
One-Time Invite Link Generator Bot (telebot + MongoDB) — UI v2
- Owner only
- Works with channels and groups/supergroups
- Fully button controlled
- Every link is limited to 1 member (member_limit=1)

Env vars: BOT_TOKEN, OWNER_ID, MONGO_URL
Optional:  DB_NAME, LOG_CHANNEL (chat id or @username), LOG_DAYS (default 30), LOG_FILE
"""
import html
import logging
import os
import re
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from logging.handlers import RotatingFileHandler
from datetime import datetime, timezone

import telebot
from pymongo import MongoClient, ReturnDocument
from telebot import types

BOT_TOKEN = os.environ["BOT_TOKEN"]
OWNER_ID = int(os.environ["OWNER_ID"])
MONGO_URL = os.environ["MONGO_URL"]
DB_NAME = os.environ.get("DB_NAME", "onetime_bot")
_raw = os.environ.get("LOG_CHANNEL", "-1004394879168").strip()
LOG_CHANNEL = int(_raw) if re.fullmatch(r"-?\d+", _raw) else (_raw or None)
LOG_DAYS = int(os.environ.get("LOG_DAYS", "30"))
LOG_FILE = os.environ.get("LOG_FILE", "logs/bot.log")

os.makedirs(os.path.dirname(LOG_FILE) or ".", exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[
        logging.StreamHandler(),
        RotatingFileHandler(LOG_FILE, maxBytes=1_000_000, backupCount=3, encoding="utf-8"),
    ],
)
log = logging.getLogger("onetime-bot")


class ErrHandler(telebot.ExceptionHandler):
    """Log every unhandled handler error to file, DB and the log channel."""

    def handle(self, exception):
        log.exception("Handler error", exc_info=exception)
        log_event("error", f"{type(exception).__name__}: {exception}")
        return True

bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML", disable_web_page_preview=True, exception_handler=ErrHandler())

# ───────────────────────── MongoDB ─────────────────────────
mongo = MongoClient(MONGO_URL, tz_aware=True, serverSelectionTimeoutMS=10000)
db = mongo[DB_NAME]
chats_col = db["chats"]        # {_id: chat_id, title, type}
links_col = db["links"]        # {id, chat_id, title, link, created, status, used_by}
counters = db["counters"]      # {_id: "links", seq}
settings_col = db["settings"]  # {_id: "last", cid, n}
logs_col = db["logs"]          # {ts, kind, text}  (auto-deleted after LOG_DAYS)
links_col.create_index("id", unique=True)
links_col.create_index("link")
links_col.create_index("status")
logs_col.create_index("ts", expireAfterSeconds=LOG_DAYS * 86400)

BOT_ID = bot.get_me().id
awaiting = set()   # OWNER_ID in here = waiting for a chat to be sent
PAGE = 5
LINE = "━━━━━━━━━━━━━━━"
KIND_ICON = {"link_created": "🔗", "link_used": "✅", "link_revoked": "🚫", "chat_added": "➕",
             "chat_removed": "🗑", "security": "🛡", "error": "⚠️", "system": "⚙️"}
FILTERS = {
    "all": {},
    "links": {"kind": {"$regex": "^link_"}},
    "chats": {"kind": {"$regex": "^chat_"}},
    "alerts": {"kind": {"$in": ["security", "error"]}},
}
_sec_seen = {}
STATUS_ICON = {"active": "🟢", "used": "✅", "revoked": "🚫"}


# ───────────────────────── helpers ─────────────────────────
def esc(s) -> str:
    return html.escape(str(s))


def B(text, data):
    return types.InlineKeyboardButton(text, callback_data=data)


def kb(rows):
    m = types.InlineKeyboardMarkup()
    for r in rows:
        m.row(*r)
    return m


HOME = [B("🏠 Menu", "menu")]


def card(title, body=""):
    return f"<b>{title}</b>\n{LINE}\n{body}".rstrip()


def chat_icon(ctype):
    return "📢" if ctype == "channel" else "👥"


def short(s, n=22):
    return s if len(s) <= n else s[: n - 1] + "…"


def next_link_id() -> int:
    doc = counters.find_one_and_update(
        {"_id": "links"}, {"$inc": {"seq": 1}}, upsert=True, return_document=ReturnDocument.AFTER
    )
    return doc["seq"]


def log_event(kind, text):
    """Write to file, MongoDB and (optionally) the log channel. Never raises."""
    log.info("[%s] %s", kind, text)
    try:
        logs_col.insert_one({"ts": datetime.now(timezone.utc), "kind": kind, "text": text})
    except Exception as e:
        log.warning("log db write failed: %s", e)
    if LOG_CHANNEL:
        try:
            bot.send_message(LOG_CHANNEL, f"{KIND_ICON.get(kind, '•')} <b>{kind}</b>\n{esc(text)}")
        except Exception as e:
            log.warning("log channel send failed: %s", e)


def log_security(user, what):
    """Record blocked non-owner access (throttled to 1/min per user)."""
    now = time.time()
    if now - _sec_seen.get(user.id, 0) < 60:
        return
    _sec_seen[user.id] = now
    log_event("security", f"Blocked {user.full_name} (@{user.username}, id {user.id}): {what}")


def save_chat(chat):
    chats_col.update_one(
        {"_id": chat.id},
        {"$set": {"title": chat.title or str(chat.id), "type": chat.type}},
        upsert=True,
    )


def show(call, text, markup):
    """Edit the button message in place; fall back to a new message."""
    try:
        bot.edit_message_text(text, call.message.chat.id, call.message.message_id, reply_markup=markup)
    except Exception as e:
        if "not modified" in str(e).lower():
            return
        bot.send_message(call.message.chat.id, text, reply_markup=markup)


def pager(prefix, page, pages):
    row = []
    if page > 0:
        row.append(B("◀️", f"{prefix}:{page - 1}"))
    row.append(B(f"{page + 1}/{pages}", "noop"))
    if page < pages - 1:
        row.append(B("▶️", f"{prefix}:{page + 1}"))
    return row


def verify_and_save_chat(ref):
    chat = bot.get_chat(ref)
    if chat.type not in ("channel", "group", "supergroup"):
        raise ValueError("That is not a channel or group.")
    me = bot.get_chat_member(chat.id, BOT_ID)
    if me.status != "administrator":
        raise ValueError("Bot is not an admin there. Make it admin first.")
    if not getattr(me, "can_invite_users", False):
        raise ValueError("Bot is admin but lacks the <b>Invite users via link</b> permission.")
    save_chat(chat)
    return chat


def is_owner_msg(m) -> bool:
    return bool(m.from_user and m.from_user.id == OWNER_ID)


# ───────────────────────── views ─────────────────────────
def menu_view():
    n_chats = chats_col.count_documents({})
    act = links_col.count_documents({"status": "active"})
    used = links_col.count_documents({"status": "used"})
    rev = links_col.count_documents({"status": "revoked"})
    text = card(
        "🔐 One-Time Link Bot",
        f"📢 Chats  <b>{n_chats}</b>\n"
        f"🟢 Active <b>{act}</b>  ·  ✅ Used <b>{used}</b>  ·  🚫 Revoked <b>{rev}</b>\n"
        f"{LINE}\n"
        "Every link admits <b>exactly 1 member</b>.",
    )
    rows = []
    last = settings_col.find_one({"_id": "last"})
    if last:
        c = chats_col.find_one({"_id": last["cid"]})
        if c:
            rows.append(
                [B(f"⚡ Quick · {last['n']}× {short(c['title'], 22)}", f"go:{last['cid']}:{last['n']}")]
            )
    rows += [
        [B("🔗 New Link", "gen")],
        [B("📢 Chats", "chats"), B("➕ Add Chat", "addchat")],
        [B("🟢 Active Links", "links:0"), B("📜 History", "hist:0")],
        [B("🧾 Logs", "logs:all:0"), B("🔄 Refresh", "menu")],
    ]
    return text, kb(rows)


def do_create(call, cid, n):
    c = chats_col.find_one({"_id": cid})
    title = c["title"] if c else str(cid)
    made, err = [], None
    for _ in range(n):
        try:
            inv = bot.create_chat_invite_link(cid, name="one-time", member_limit=1)
        except Exception as e:
            err = str(e)
            break
        lid = next_link_id()
        links_col.insert_one(
            {
                "id": lid, "chat_id": cid, "title": title, "link": inv.invite_link,
                "created": datetime.now(timezone.utc),
                "status": "active", "used_by": None,
            }
        )
        made.append((lid, inv.invite_link))

    if not made:
        log_event("error", f"Link creation failed for {title}: {err}")
        show(
            call,
            card("❌ Couldn't create links", f"<code>{esc(err)}</code>\n\nMake sure I'm admin with <i>Invite users via link</i>."),
            kb([[B("⬅️ Back", "gen")], HOME]),
        )
        return

    log_event("link_created", f"{len(made)} link(s) #{made[0][0]}–#{made[-1][0]} for {title}" + (f" (stopped early: {err})" if err else ""))
    settings_col.update_one({"_id": "last"}, {"$set": {"cid": cid, "n": n}}, upsert=True)
    body = (
        f"{chat_icon(c['type'] if c else 'channel')} <b>{esc(title)}</b>\n"
        f"👥 Limit: 1 member per link\n{LINE}\n"
        + "\n\n".join(f"<b>#{lid}</b>\n<code>{esc(url)}</code>" for lid, url in made)
    )
    if err:
        body += f"\n\n⚠️ Stopped early: <code>{esc(err)}</code>"
    show(
        call,
        card(f"✅ {len(made)} link{'s' if len(made) > 1 else ''} created", body),
        kb([[B("🔁 Same again", f"go:{cid}:{n}")], [B("🟢 Active Links", "links:0"), B("🏠 Menu", "menu")]]),
    )


# ───────────────────────── /start & messages ─────────────────────────
@bot.message_handler(commands=["start"], chat_types=["private"])
def cmd_start(m):
    if not is_owner_msg(m):
        log_security(m.from_user, "/start")
        bot.send_message(m.chat.id, "⛔ <b>Private bot</b>\nOnly the owner can use this.")
        return
    awaiting.discard(OWNER_ID)
    text, markup = menu_view()
    bot.send_message(m.chat.id, text, reply_markup=markup)


@bot.message_handler(
    func=lambda m: True,
    chat_types=["private"],
    content_types=["text", "photo", "video", "document", "audio", "voice", "sticker", "animation", "video_note", "poll"],
)
def on_message(m):
    if not is_owner_msg(m):
        return
    if OWNER_ID not in awaiting or (m.text and m.text.startswith("/")):
        text, markup = menu_view()
        bot.send_message(m.chat.id, text, reply_markup=markup)
        return

    ref = None
    origin = getattr(m, "forward_origin", None)
    if origin is not None:
        c = getattr(origin, "chat", None) or getattr(origin, "sender_chat", None)
        if c:
            ref = c.id
    if ref is None and getattr(m, "forward_from_chat", None):
        ref = m.forward_from_chat.id
    if ref is None and m.text:
        t = m.text.strip()
        mt = re.search(r"(?:t\.me/|@)([A-Za-z0-9_]{4,})$", t)
        if re.fullmatch(r"-?\d+", t):
            ref = int(t)
        elif mt and "/+" not in t and "joinchat" not in t:
            ref = "@" + mt.group(1)

    cancel = kb([[B("✖️ Cancel", "menu")]])
    if ref is None:
        bot.send_message(m.chat.id, "❌ Send a <b>chat ID</b>, an <b>@username</b>, or <b>forward a message</b> from the channel.", reply_markup=cancel)
        return
    try:
        chat = verify_and_save_chat(ref)
    except Exception as e:
        bot.send_message(m.chat.id, f"❌ {e}", reply_markup=cancel)
        return

    awaiting.discard(OWNER_ID)
    log_event("chat_added", f"{chat.title} ({chat.id}) added manually")
    bot.send_message(
        m.chat.id,
        card("✅ Chat added", f"{chat_icon(chat.type)} <b>{esc(chat.title)}</b>"),
        reply_markup=kb([[B("🔗 Generate Link", f"gc:{chat.id}")], HOME]),
    )


# ───────────────────────── auto-detect chats ─────────────────────────
@bot.my_chat_member_handler()
def on_my_chat_member(upd):
    chat = upd.chat
    if chat.type == "private":
        return
    new = upd.new_chat_member

    if upd.from_user.id != OWNER_ID:   # added by someone else → leave
        if new.status in ("administrator", "member"):
            log_event("security", f"{upd.from_user.full_name} (id {upd.from_user.id}) added bot to {chat.title} ({chat.id}) — left")
            try:
                bot.leave_chat(chat.id)
            except Exception:
                pass
        return

    if new.status == "administrator" and getattr(new, "can_invite_users", False):
        save_chat(chat)
        log_event("chat_added", f"{chat.title} ({chat.id}) auto-added")
        bot.send_message(
            OWNER_ID,
            card("✅ Chat auto-added", f"{chat_icon(chat.type)} <b>{esc(chat.title)}</b>"),
            reply_markup=kb([[B("🔗 Generate Link", f"gc:{chat.id}")]]),
        )
    elif new.status in ("left", "kicked"):
        chats_col.delete_one({"_id": chat.id})
        log_event("chat_removed", f"Bot removed from {chat.title} ({chat.id})")
        bot.send_message(OWNER_ID, f"ℹ️ Removed from <b>{esc(chat.title)}</b>.")


# ───────────────────────── detect link usage ─────────────────────────
@bot.chat_member_handler()
def on_chat_member(upd):
    inv = getattr(upd, "invite_link", None)
    if not inv:
        return
    old, new = upd.old_chat_member.status, upd.new_chat_member.status
    if new not in ("member", "restricted") or old not in ("left", "kicked"):
        return
    rec = links_col.find_one({"link": inv.invite_link, "status": "active"})
    if not rec:
        return
    u = upd.new_chat_member.user
    log_event("link_used", f"#{rec['id']} used by {u.full_name} ({u.id}) in {rec['title']}")
    links_col.update_one({"id": rec["id"]}, {"$set": {"status": "used", "used_by": f"{u.full_name} ({u.id})"}})
    try:
        bot.revoke_chat_invite_link(rec["chat_id"], rec["link"])
    except Exception:
        pass
    bot.send_message(
        OWNER_ID,
        card(
            f"✅ Link #{rec['id']} used",
            f"👤 <a href='tg://user?id={u.id}'>{esc(u.full_name)}</a>\n"
            f"📢 {esc(rec['title'])}\n🔒 Link is now dead.",
        ),
    )


# ───────────────────────── buttons ─────────────────────────
@bot.callback_query_handler(func=lambda c: True)
def on_button(call):
    if call.from_user.id != OWNER_ID:
        log_security(call.from_user, "button press")
        bot.answer_callback_query(call.id, "⛔ Owner only", show_alert=True)
        return
    bot.answer_callback_query(call.id)
    p = call.data.split(":")
    a = p[0]

    if a == "noop":
        return

    # ── home ──
    if a == "menu":
        awaiting.discard(OWNER_ID)
        text, markup = menu_view()
        show(call, text, markup)

    # ── chats ──
    elif a == "chats":
        chats = list(chats_col.find())
        if not chats:
            show(call, card("📢 Chats", "No chats yet.\nTap <b>Add Chat</b> to begin."), kb([[B("➕ Add Chat", "addchat")], HOME]))
            return
        rows = []
        for c in chats:
            n = links_col.count_documents({"chat_id": c["_id"], "status": "active"})
            rows.append([B(f"{chat_icon(c['type'])} {short(c['title'])} · {n}🟢", f"gc:{c['_id']}"), B("🗑", f"rmc:{c['_id']}")])
        rows += [[B("➕ Add Chat", "addchat")], HOME]
        show(call, card("📢 Your chats", "Tap a chat to generate links.\n🗑 removes it from the bot."), kb(rows))

    elif a == "rmc":
        c = chats_col.find_one({"_id": int(p[1])})
        show(
            call,
            card("🗑 Remove chat?", f"<b>{esc(c['title'] if c else p[1])}</b>\nExisting links stay valid until used or revoked."),
            kb([[B("✅ Yes, remove", f"rmy:{p[1]}"), B("✖️ Cancel", "chats")]]),
        )

    elif a == "rmy":
        chats_col.delete_one({"_id": int(p[1])})
        log_event("chat_removed", f"{p[1]} removed manually")
        show(call, card("🗑 Chat removed"), kb([[B("📢 Chats", "chats")], HOME]))

    elif a == "addchat":
        awaiting.add(OWNER_ID)
        show(
            call,
            card(
                "➕ Add chat",
                "<b>Option 1</b> · Make me admin with <i>Invite users via link</i> — I detect it automatically.\n\n"
                "<b>Option 2</b> · Send here:\n• the <b>@username</b>\n• the numeric <b>chat ID</b>\n• or <b>forward</b> any message from the channel",
            ),
            kb([[B("✖️ Cancel", "menu")]]),
        )

    # ── generate flow ──
    elif a == "gen":
        chats = list(chats_col.find())
        if not chats:
            show(call, card("🔗 New link", "No chats yet. Add one first."), kb([[B("➕ Add Chat", "addchat")], HOME]))
            return
        rows = [[B(f"{chat_icon(c['type'])} {short(c['title'], 30)}", f"gc:{c['_id']}")] for c in chats]
        rows.append(HOME)
        show(call, card("🔗 New link  ·  Step 1/2", "Choose a chat:"), kb(rows))

    elif a == "gc":
        cid = int(p[1])
        c = chats_col.find_one({"_id": cid})
        show(
            call,
            card("🔗 New link  ·  Step 2/2", f"{chat_icon(c['type']) if c else '📢'} <b>{esc(c['title'] if c else cid)}</b>\nHow many one-time links?"),
            kb(
                [
                    [B("1", f"gn:{cid}:1"), B("3", f"gn:{cid}:3"), B("5", f"gn:{cid}:5")],
                    [B("10", f"gn:{cid}:10"), B("20", f"gn:{cid}:20")],
                    [B("⬅️ Back", "gen")],
                ]
            ),
        )

    elif a == "gn":  # confirm screen
        cid, n = int(p[1]), int(p[2])
        c = chats_col.find_one({"_id": cid})
        show(
            call,
            card(
                "📝 Confirm",
                f"{chat_icon(c['type']) if c else '📢'} <b>{esc(c['title'] if c else cid)}</b>\n"
                f"🔗 Links: <b>{n}</b>\n👥 Limit: <b>1 member per link</b>",
            ),
            kb([[B("✅ Create", f"go:{cid}:{n}")], [B("⬅️ Change", f"gc:{cid}"), B("✖️ Cancel", "menu")]]),
        )

    elif a == "go":
        do_create(call, int(p[1]), int(p[2]))

    # ── active links ──
    elif a == "links":
        page = int(p[1]) if len(p) > 1 else 0
        q = {"status": "active"}
        total = links_col.count_documents(q)
        if not total:
            show(call, card("🟢 Active links", "Nothing active right now."), kb([[B("🔗 New Link", "gen")], HOME]))
            return
        pages = -(-total // PAGE)
        page = min(max(page, 0), pages - 1)
        items = list(links_col.find(q).sort("id", -1).skip(page * PAGE).limit(PAGE))
        body = "\n\n".join(
            f"🟢 <b>#{l['id']}</b> · {esc(short(l['title'], 26))}\n<code>{esc(l['link'])}</code>"
            for l in items
        )
        rows = [[B(f"🚫 #{l['id']}", f"rv:{l['id']}") for l in items[i:i + 3]] for i in range(0, len(items), 3)]
        if pages > 1:
            rows.append(pager("links", page, pages))
        rows.append([B("🚫 Revoke all", "rvall")])
        rows.append(HOME)
        show(call, card(f"🟢 Active links · {total}", body), kb(rows))

    elif a == "rv":
        rec = links_col.find_one({"id": int(p[1]), "status": "active"})
        if rec:
            try:
                bot.revoke_chat_invite_link(rec["chat_id"], rec["link"])
            except Exception as e:
                log.warning("revoke failed: %s", e)
            links_col.update_one({"id": rec["id"]}, {"$set": {"status": "revoked"}})
        if rec:
            log_event("link_revoked", f"#{p[1]} revoked ({rec['title']})")
        show(call, card(f"🚫 Link #{p[1]} revoked"), kb([[B("🟢 Active Links", "links:0")], HOME]))

    elif a == "rvall":
        n = links_col.count_documents({"status": "active"})
        show(
            call,
            card("🚫 Revoke all?", f"This kills <b>{n}</b> active link{'s' if n != 1 else ''}. Can't be undone."),
            kb([[B("✅ Yes, revoke all", "rvally"), B("✖️ Cancel", "links:0")]]),
        )

    elif a == "rvally":
        count = 0
        for rec in links_col.find({"status": "active"}):
            try:
                bot.revoke_chat_invite_link(rec["chat_id"], rec["link"])
            except Exception:
                pass
            links_col.update_one({"id": rec["id"]}, {"$set": {"status": "revoked"}})
            count += 1
        log_event("link_revoked", f"Revoked all active links ({count})")
        show(call, card(f"🚫 Revoked {count} link{'s' if count != 1 else ''}"), kb([HOME]))

    # ── history ──
    elif a == "hist":
        page = int(p[1]) if len(p) > 1 else 0
        total = links_col.count_documents({})
        if not total:
            show(call, card("📜 History", "No links created yet."), kb([[B("🔗 New Link", "gen")], HOME]))
            return
        pages = -(-total // 8)
        page = min(max(page, 0), pages - 1)
        items = list(links_col.find().sort("id", -1).skip(page * 8).limit(8))
        lines = []
        for l in items:
            extra = f"\n      ↳ {esc(l['used_by'])}" if l.get("used_by") else ""
            lines.append(f"{STATUS_ICON.get(l['status'], '•')} <b>#{l['id']}</b> · {esc(short(l['title'], 20))} · {l['status']}{extra}")
        rows = []
        if pages > 1:
            rows.append(pager("hist", page, pages))
        rows.append(HOME)
        show(call, card(f"📜 History · {total}", "\n".join(lines)), kb(rows))

    # ── logs ──
    elif a == "logs":
        flt, page = p[1], int(p[2])
        q = FILTERS.get(flt, {})
        tabs = [
            B(("• " if k == flt else "") + lbl, f"logs:{k}:0")
            for k, lbl in (("all", "All"), ("links", "Links"), ("chats", "Chats"), ("alerts", "Alerts"))
        ]
        total = logs_col.count_documents(q)
        if not total:
            show(call, card("🧾 Logs", "No entries yet."), kb([tabs, HOME]))
            return
        pages = -(-total // 8)
        page = min(max(page, 0), pages - 1)
        items = list(logs_col.find(q).sort("ts", -1).skip(page * 8).limit(8))
        lines = [
            f"{KIND_ICON.get(l['kind'], '•')} <code>{l['ts'].strftime('%d %b %H:%M')}</code> {esc(l['text'])}"
            for l in items
        ]
        rows = [tabs]
        if pages > 1:
            rows.append(pager(f"logs:{flt}", page, pages))
        rows.append([B("🗑 Clear logs", "logclr")])
        rows.append(HOME)
        show(call, card(f"🧾 Logs · {total}  (UTC)", "\n".join(lines)), kb(rows))

    elif a == "logclr":
        show(
            call,
            card("🗑 Clear all logs?", "This deletes the activity log. Links and chats are not affected."),
            kb([[B("✅ Yes, clear", "logclry"), B("✖️ Cancel", "logs:all:0")]]),
        )

    elif a == "logclry":
        logs_col.delete_many({})
        log_event("system", "Logs cleared by owner")
        show(call, card("🗑 Logs cleared"), kb([HOME]))


# ───────────────────────── web server (Render needs an open port) ─────────────────────────
class Health(BaseHTTPRequestHandler):
    def _ok(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()

    def do_GET(self):
        self._ok()
        self.wfile.write(b"OK")

    def do_HEAD(self):
        self._ok()

    def log_message(self, *args):  # keep the console quiet
        pass


def start_web():
    port = int(os.environ.get("PORT", "10000"))
    log.info("Health server on port %s", port)
    HTTPServer(("0.0.0.0", port), Health).serve_forever()


def keep_alive():
    """Ping our own public URL every 10 min (helps Render's free tier stay awake)."""
    url = os.environ.get("RENDER_EXTERNAL_URL")
    if not url:
        return
    while True:
        time.sleep(600)
        try:
            urllib.request.urlopen(url, timeout=15).read()
        except Exception as e:
            log.warning("keep-alive failed: %s", e)


# ───────────────────────── run ─────────────────────────
if __name__ == "__main__":
    threading.Thread(target=start_web, daemon=True).start()
    threading.Thread(target=keep_alive, daemon=True).start()
    log_event("system", f"Bot started as @{bot.get_me().username}")
    bot.infinity_polling(
        allowed_updates=["message", "callback_query", "my_chat_member", "chat_member"],
        skip_pending=True,
    )

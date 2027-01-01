"""
Dejaf Tadlu - Telegram Ordering Bot
Browse catalog, cart, checkout. Order summary goes to shop owner.
"""

import os
from pathlib import Path
import asyncio
import logging
import uuid
from dotenv import load_dotenv

from aiohttp import web

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    KeyboardButton,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
)
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

from products import PRODUCTS
try:
    from products import CATEGORIES
except ImportError:
    CATEGORIES = []
if not CATEGORIES:
    CATEGORIES = sorted({p.get("cat") for p in PRODUCTS if p.get("cat")})

PRODUCTS_BY_ID = {int(p["id"]): p for p in PRODUCTS if p.get("id") is not None}
carts = {}
checkout_state = {}
# Website → bot cart handoff (token from /start=w……)
pending_web_orders = {}  # token -> {items, totals, ...}
pending_sell_listings = {}  # listing_id -> sell data awaiting owner approval
sell_state = {}  # C2C: users listing items to sell

# Payment on delivery only — no online payment gateway
HAS_CHAPA = False

load_dotenv()
BOT_TOKEN = (os.getenv("BOT_TOKEN") or "").strip()
OWNER_CHAT_ID = (os.getenv("OWNER_CHAT_ID") or "").strip()
# Public channel for approved posts
# === Standard interlink: Channel <-> Bot ===
# Public channel (approved C2C listings only):
DEFAULT_CHANNEL = "@etc12tell4"
CHANNEL_LINK = "https://t.me/etc12tell4"
# Bot username WITHOUT @ (private chat for forms). Override on Render if different.
BOT_USERNAME = (os.getenv("BOT_USERNAME") or "Tadeluonlinshoppingbot").lstrip("@")  # set on Render if different
MARKET_CHANNEL_ID = (os.getenv("MARKET_CHANNEL_ID") or DEFAULT_CHANNEL).strip()
# Orders go to OWNER via the bot — leave empty unless you want a second private place
ORDER_CHANNEL_ID = (os.getenv("ORDER_CHANNEL_ID") or "").strip()

def bot_private_link(start_param=None):
    """https://t.me/BotUsername or https://t.me/BotUsername?start=sell"""
    url = "https://t.me/" + BOT_USERNAME
    if start_param:
        url += "?start=" + str(start_param)
    return url

def sell_deep_link():
    """Channel button target: opens bot private chat on the sell form."""
    return bot_private_link("sell")
# Shared secret for website/admin → bot notify routes (same as site BOT_NOTIFY_SECRET)
NOTIFY_SECRET = (os.getenv("NOTIFY_SECRET") or os.getenv("BOT_NOTIFY_SECRET") or "").strip()


def normalize_chat_id(cid):
    """Accept @channel, numeric string, or int for Telegram send_*."""
    if cid is None or cid == "":
        return None
    if isinstance(cid, int):
        return cid
    s = str(cid).strip()
    if not s:
        return None
    # @username channels work as strings
    if s.startswith("@"):
        return s
    # numeric channel / user id
    if s.lstrip("-").isdigit():
        return int(s)
    return s
VAT_RATE = 0.15
SHOP_NAME = "Dejaf Tadlu"
WEBSITE_URL = os.getenv("WEBSITE_URL", "https://itshpen-svg.github.io/").rstrip("/") + "/"
PHOTO_BASE_URL = (os.getenv("PHOTO_BASE_URL") or os.getenv("WEBSITE_URL") or "https://itshpen-svg.github.io/").rstrip("/") + "/"
PORT = int(os.getenv("PORT", "10000"))

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO
)
logger = logging.getLogger(__name__)

# Folder where bot.py lives (photos/ is next to it on Render)
BASE_DIR = Path(__file__).resolve().parent


def is_photo_url(path_str):
    s = (path_str or "").strip().lower()
    return s.startswith("http://") or s.startswith("https://")


def resolve_photo(path_str):
    """Return Path to a local photo file, or None. URLs are handled separately."""
    if not path_str or is_photo_url(path_str):
        return None
    name = Path(path_str).name
    candidates = [
        BASE_DIR / path_str,
        BASE_DIR / name,
        BASE_DIR / "photos" / name,
        Path.cwd() / path_str,
        Path.cwd() / name,
        Path.cwd() / "photos" / name,
        Path("/opt/render/project/src") / name,
        Path("/opt/render/project/src") / path_str,
        Path("/opt/render/project/src/photos") / name,
    ]
    for c in candidates:
        try:
            if c.is_file():
                return c
        except OSError:
            continue
    return None



async def send_product_photo(context, chat_id, product):
    """Send one product photo (local file or public URL) with Add button."""
    raw = (product.get("photo") or "").strip()
    caption = safe_text(product.get("name"), "Product") + chr(10) + fmt_etb(unit_price(product))
    markup = product_photo_keyboard(product)

    async def _send(photo_src):
        await context.bot.send_photo(
            chat_id=chat_id, photo=photo_src, caption=caption, reply_markup=markup
        )

    try:
        if is_photo_url(raw):
            await _send(raw)
            return True

        path = resolve_photo(raw)
        if path:
            with open(path, "rb") as photo_file:
                await _send(photo_file)
            return True

        if raw:
            url = PHOTO_BASE_URL + raw.lstrip("/")
            logger.info("Trying photo URL for id=%s: %s", product.get("id"), url)
            await _send(url)
            return True

        logger.error("No photo path for id=%s", product.get("id"))
        return False
    except Exception as e:
        logger.error("send_product_photo failed id=%s raw=%s: %s", product.get("id"), raw, e)
        return False




def fmt_etb(amount):
    return "ETB {:,.2f}".format(amount)


def unit_price(product):
    return product["sale"] if product["sale"] is not None else product["price"]


def cart_key(chat_id):
    """Stable cart key (int when possible)."""
    try:
        return int(chat_id)
    except (TypeError, ValueError):
        return chat_id





def channel_menu_keyboard(bot_username=None):
    """Channel menu for all members.

    - Browse / Asbeza / Cart / Checkout / Website → open the WEBSITE (not the bot)
    - Sell an item → private bot only: https://t.me/BOT?start=sell
    - Approved C2C listings are posted on the channel by the bot after you approve
    """
    me = (bot_username or "Tadeluonlineshoppingbot").lstrip("@")
    web = (WEBSITE_URL or "").rstrip("/")
    if not web:
        web = "https://itshpen-svg.github.io"
    # Deep links on the static shop (hashes work on single-page index)
    browse = web + "/#catalog"
    asbeza = web + "/#packagesStrip"
    cart = web + "/#cart"
    checkout = web + "/#cart"
    sell = "https://t.me/%s?start=sell" % me
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("Browse categories", url=browse)],
            [InlineKeyboardButton("Weekly Asbeza", url=asbeza)],
            [InlineKeyboardButton("View cart", url=cart)],
            [InlineKeyboardButton("Checkout", url=checkout)],
            [InlineKeyboardButton("Visit our website", url=web)],
            [InlineKeyboardButton("Sell an item", url=sell)],
        ]
    )


def channel_menu_text():
    return (
        "Dejaf Tadlu — channel menu\n\n"
        "Browse categories · Weekly Asbeza · View cart · Checkout\n"
        "→ open on the website\n\n"
        "Visit our website → online shop\n\n"
        "Sell an item → bot only (fill form in private chat)\n"
        "https://t.me/Tadeluonlineshoppingbot?start=sell\n\n"
        "Approved seller goods are posted on this channel."
    )


def is_private_chat(update):
    """Shop + sell forms only in private chat with the bot — not in the public channel."""
    chat = update.effective_chat
    if not chat:
        return False
    return chat.type == "private"


async def redirect_to_private(update, context, action="shop or sell"):
    """Channel/group: show full menu buttons. Sell form only in private bot."""
    me = (context.bot.username or "Tadeluonlineshoppingbot").lstrip("@")
    text = channel_menu_text()
    kb = channel_menu_keyboard(me)
    chat_id = update.effective_chat.id if update.effective_chat else None
    if update.callback_query:
        try:
            await update.callback_query.answer()
        except Exception:
            pass
        try:
            await update.callback_query.message.reply_text(text, reply_markup=kb)
        except Exception:
            if chat_id:
                await context.bot.send_message(chat_id=chat_id, text=text, reply_markup=kb)
    elif update.message:
        await update.message.reply_text(text, reply_markup=kb)


def cart_lines(chat_id):
    cart = carts.get(cart_key(chat_id), {})
    lines = []
    for pid, qty in cart.items():
        try:
            pid_i = int(pid)
        except (TypeError, ValueError):
            pid_i = pid
        p = PRODUCTS_BY_ID.get(pid_i) or PRODUCTS_BY_ID.get(pid)
        if not p or qty <= 0:
            continue
        price = unit_price(p)
        lines.append({"product": p, "qty": qty, "unit": price, "line_total": price * qty})
    return lines


def cart_totals(chat_id):
    lines = cart_lines(chat_id)
    subtotal = sum(l["line_total"] for l in lines)
    vat = subtotal * VAT_RATE
    total = subtotal + vat
    return subtotal, vat, total


def main_menu_keyboard(chat_id=None):
    buttons = [
        [InlineKeyboardButton("🛍 Browse Categories", callback_data="menu:categories")],
        [InlineKeyboardButton("🥬 Weekly Asbeza", callback_data="menu:asbeza")],
        [InlineKeyboardButton("🛒 View Cart", callback_data="menu:cart")],
        [InlineKeyboardButton("📦 Sell an item (C2C)", callback_data="menu:sell")],
    ]
    if chat_id is not None and cart_lines(chat_id):
        buttons.append([InlineKeyboardButton("✅ Checkout", callback_data="checkout:start")])
        buttons.append([InlineKeyboardButton("🗑 Clear Cart", callback_data="cart:clear")])
    buttons.append([InlineKeyboardButton("🌐 Visit Our Website", url=WEBSITE_URL)])
    return InlineKeyboardMarkup(buttons)


def reply_main_keyboard():
    """Always-visible bottom menu (works even if inline buttons fail)."""
    return ReplyKeyboardMarkup(
        [
            ["Browse Categories", "Weekly Asbeza"],
            ["View Cart", "Checkout"],
            ["Sell an item", "Visit Website"],
            ["Help"],
        ],
        resize_keyboard=True,
    )



def categories_keyboard():
    buttons = []
    row = []
    for i, cat in enumerate(CATEGORIES, 1):
        row.append(InlineKeyboardButton(cat, callback_data="cat:" + cat))
        if i % 2 == 0:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)
    buttons.append([InlineKeyboardButton("⬅ Back", callback_data="menu:main")])
    return InlineKeyboardMarkup(buttons)


def norm_btn(s):
    """Normalize reply-keyboard text (strip spaces / invisible chars)."""
    s = (s or "").replace("\u200b", "").replace("\ufeff", "").strip()
    s = " ".join(s.split())
    return s.lower()


def safe_text(value, fallback="…"):

    """Telegram rejects empty message text/captions."""
    s = (value or "").strip()
    return s if s else fallback


def photo_products_in(cat):

    return [p for p in PRODUCTS if p["cat"] == cat and p.get("photo")]


def text_products_in(cat):
    return [
        p for p in PRODUCTS
        if p["cat"] == cat and not p.get("photo") and not p.get("builder")
    ]


def products_keyboard(cat):
    """Always list products in a category (buttons work even if photos fail)."""
    buttons = []
    items = [p for p in PRODUCTS if p.get("cat") == cat and not p.get("builder")]
    if not items:
        buttons.append([InlineKeyboardButton("(No items in this category)", callback_data="menu:categories")])
    for p in items:
        price = unit_price(p)
        label = (p.get("name") or "Item")[:40] + " - " + fmt_etb(price)
        buttons.append([InlineKeyboardButton(label, callback_data="add:" + str(p["id"]))])
    buttons.append([InlineKeyboardButton("⬅ Categories", callback_data="menu:categories")])
    buttons.append([InlineKeyboardButton("🛒 View Cart", callback_data="menu:cart")])
    return InlineKeyboardMarkup(buttons)


def product_photo_keyboard(product):
    price = unit_price(product)
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("Add - " + fmt_etb(price), callback_data="add:" + str(product["id"]))]]
    )


def cart_keyboard(chat_id):
    buttons = []
    for line in cart_lines(chat_id):
        pid = line["product"]["id"]
        name = line["product"]["name"]
        short = name if len(name) <= 22 else name[:20] + ".."
        buttons.append(
            [
                InlineKeyboardButton("-", callback_data="dec:" + str(pid)),
                InlineKeyboardButton(short + " x" + str(line["qty"]), callback_data="noop"),
                InlineKeyboardButton("+", callback_data="inc:" + str(pid)),
            ]
        )
    if cart_lines(chat_id):
        buttons.append([InlineKeyboardButton("✅ Checkout", callback_data="checkout:start")])
        buttons.append([InlineKeyboardButton("🗑 Clear Cart", callback_data="cart:clear")])
    buttons.append([InlineKeyboardButton("🌐 Visit Our Website", url=WEBSITE_URL)])
    buttons.append([InlineKeyboardButton("⬅ Back", callback_data="menu:main")])
    return InlineKeyboardMarkup(buttons)


def cart_text(chat_id):
    lines = cart_lines(chat_id)
    if not lines:
        return "Your cart is empty. Browse the catalog to add something!"
    parts = ["Your Cart", ""]
    for l in lines:
        parts.append(
            str(l["qty"]) + " x " + l["product"]["name"] + " - " + fmt_etb(l["line_total"])
        )
    subtotal, vat, total = cart_totals(chat_id)
    parts.append("")
    parts.append("Subtotal: " + fmt_etb(subtotal))
    parts.append("VAT (15%): " + fmt_etb(vat))
    parts.append("Total: " + fmt_etb(total))
    return "\n".join(parts)


async def send_cart_photo_album(context, chat_id):
    lines = cart_lines(chat_id)
    photo_lines = [l for l in lines if l["product"].get("photo")]
    if not photo_lines:
        return
    media = []
    opened = []
    try:
        for l in photo_lines[:10]:
            path = resolve_photo(l["product"].get("photo"))
            if not path:
                logger.error("Missing photo for cart item: %s", l["product"].get("photo"))
                continue
            try:
                f = open(path, "rb")
            except OSError as e:
                logger.error("Missing photo: %s (%s)", path, e)
                continue
            opened.append(f)
            media.append(InputMediaPhoto(f, caption=l["product"]["name"] + " x" + str(l["qty"])))
        if len(media) == 1:
            await context.bot.send_photo(chat_id=chat_id, photo=media[0].media, caption=media[0].caption)
        elif len(media) >= 2:
            await context.bot.send_media_group(chat_id=chat_id, media=media)
    finally:
        for f in opened:
            f.close()


async def start(update, context):
    chat_id = update.effective_chat.id
    try:
        if not is_private_chat(update):
            await redirect_to_private(update, context, "start shopping or selling")
            return
        checkout_state.pop(chat_id, None)
        try:
            checkout_state.pop(cart_key(chat_id), None)
        except Exception:
            pass
        payload = context.args[0] if context.args else None
        loaded = 0
        skipped = False

        # Deep links from channel menu buttons → private bot flows
        if payload:
            pl = str(payload).lower().strip()
            if pl in ("sell", "c2c", "sellitem", "sell_item"):
                await sell_cmd(update, context)
                return
            if pl in ("categories", "browse", "shop", "menu"):
                await update.message.reply_text(
                    "Choose a department:",
                    reply_markup=categories_keyboard(),
                )
                await update.message.reply_text("Menu:", reply_markup=reply_main_keyboard())
                return
            if pl in ("asbeza", "weekly", "grocery"):
                await show_grocery_asbeza(context, chat_id, edit_query=None)
                await update.message.reply_text("Menu:", reply_markup=reply_main_keyboard())
                return
            if pl in ("cart", "viewcart", "basket"):
                if not cart_lines(chat_id):
                    await update.message.reply_text(
                        "Your cart is empty.",
                        reply_markup=cart_keyboard(chat_id),
                    )
                else:
                    await update.message.reply_text(
                        cart_text(chat_id),
                        reply_markup=cart_keyboard(chat_id),
                    )
                await update.message.reply_text("Menu:", reply_markup=reply_main_keyboard())
                return
            if pl in ("checkout", "order"):
                if not cart_lines(chat_id):
                    await update.message.reply_text(
                        "Your cart is empty. Add items first (Browse Categories).",
                        reply_markup=reply_main_keyboard(),
                    )
                else:
                    checkout_state[cart_key(chat_id)] = {"stage": "name"}
                    await update.message.reply_text(
                        "Checkout\n\nPlease send your full name.",
                        reply_markup=ReplyKeyboardRemove(),
                    )
                return
            if pl in ("website", "web", "site"):
                await update.message.reply_text(
                    "Our website:\n" + WEBSITE_URL,
                    reply_markup=InlineKeyboardMarkup(
                        [[InlineKeyboardButton("Open website", url=WEBSITE_URL.rstrip("/"))]]
                    ),
                )
                return

        if payload:
            ck = cart_key(chat_id)
            carts.setdefault(ck, {})
            # A) Website token (w……) saved by /notify/website-order
            pending = pending_web_orders.get(payload) or pending_web_orders.get(payload.lstrip())
            if pending and isinstance(pending, dict):
                for it in (pending.get("items") or []):
                    try:
                        pid = int(it.get("id"))
                        qty = int(it.get("qty") or 1)
                    except (TypeError, ValueError):
                        skipped = True
                        continue
                    p = PRODUCTS_BY_ID.get(pid)
                    if not p or qty <= 0 or p.get("builder"):
                        # Still count by name-only items as skipped for catalog match
                        skipped = True
                        continue
                    carts[ck][pid] = carts[ck].get(pid, 0) + qty
                    loaded += 1
                # one-time use
                pending_web_orders.pop(payload, None)
            else:
                # B) Classic short link: id_qty-id_qty-...
                for part in payload.split("-"):
                    try:
                        pid_str, qty_str = part.split("_")
                        pid, qty = int(pid_str), int(qty_str)
                    except (ValueError, IndexError):
                        skipped = True
                        continue
                    p = PRODUCTS_BY_ID.get(pid)
                    if not p or qty <= 0 or p.get("builder"):
                        skipped = True
                        continue
                    carts[ck][pid] = carts[ck].get(pid, 0) + qty
                    loaded += 1

        if loaded > 0:
            note = ""
            if skipped:
                note = "\n\nSome items could not be loaded. Please re-add anything missing."
            await update.message.reply_text(
                "Selam! Welcome to " + SHOP_NAME + "\n\n"
                "We loaded " + str(loaded) + " item(s) from your website cart." + note + "\n\n"
                "Review it below, then checkout when ready.",
                reply_markup=reply_main_keyboard(),
            )
            await update.message.reply_text(
                cart_text(chat_id),
                reply_markup=cart_keyboard(chat_id),
            )
            return

        await update.message.reply_text(
            "Selam! Welcome to " + SHOP_NAME + "\n\n"
            "Buy from the shop or sell your own goods (C2C).\n\n"
            "Bottom menu:\n"
            "• Browse Categories — shop\n"
            "• Weekly Asbeza — grocery basket\n"
            "• View Cart / Checkout — order\n"
            "• Sell an item — list what you have\n"
            "• Visit Website — " + WEBSITE_URL + "\n\n"
            "Commands: /sell  /cancel  /help\n"
            "Payment (shop orders): Cash on Delivery.",
            reply_markup=reply_main_keyboard(),
        )
        await update.message.reply_text(
            "Quick menu:",
            reply_markup=main_menu_keyboard(chat_id),
        )
    except Exception as e:
        logger.exception("start failed: %s", e)
        try:
            await update.message.reply_text(
                "Bot error on /start. Try again or check Render logs.",
                reply_markup=reply_main_keyboard(),
            )
        except Exception:
            pass


async def myid(update, context):




    await update.message.reply_text(
        "Your chat ID is: " + str(update.effective_chat.id) + "\n\n"
        "If you are the shop owner, put this in .env as OWNER_CHAT_ID and restart."
    )



async def photos_debug(update, context):
    """Owner can run /photos to see if image files are on the server."""
    photos_dir = BASE_DIR / "photos"
    lines = [
        "Photo debug",
        "BASE_DIR: " + str(BASE_DIR),
        "cwd: " + str(Path.cwd()),
        "photos dir exists: " + str(photos_dir.is_dir()),
    ]
    if photos_dir.is_dir():
        files = sorted(list(photos_dir.glob("*.jpg")) + list(photos_dir.glob("*.jpeg")) + list(photos_dir.glob("*.png")))
        lines.append("image count: " + str(len(files)))
        lines.append("sample: " + ", ".join(f.name for f in files[:15]))
    else:
        top = list(BASE_DIR.iterdir())[:30]
        lines.append("top files: " + ", ".join(p.name for p in top))
    with_photo = [p for p in PRODUCTS if p.get("photo")]
    root_jpgs = sorted(BASE_DIR.glob("*.jpg"))
    lines.append("root jpg count: " + str(len(root_jpgs)))
    lines.append("root sample: " + ", ".join(p.name for p in root_jpgs[:12]))
    lines.append("products with photo field: " + str(len(with_photo)))
    await update.message.reply_text(chr(10).join(lines)[:3500])



async def cancel(update, context):
    chat_id = update.effective_chat.id
    was_sell = (sell_state.pop(cart_key(chat_id), None) is not None) or (sell_state.pop(chat_id, None) is not None)
    was_checkout = checkout_state.pop(chat_id, None) is not None
    if was_sell:
        await update.message.reply_text(
            "Sell listing cancelled.",
            reply_markup=reply_main_keyboard(),
        )
        return
    if was_checkout:
        await update.message.reply_text(
            "Checkout cancelled.",
            reply_markup=reply_main_keyboard(),
        )
        return
    await update.message.reply_text(
        "What would you like to do?",
        reply_markup=reply_main_keyboard(),
    )


async def show_grocery_asbeza(context, chat_id, edit_query=None):
    tip = (
        "Weekly Asbeza\n\n"
        "Add vegetables and staples from the list below.\n"
        "Your cart total updates as you add.\n\n"
        "Payment: Cash on Delivery (pay when you receive your order)"
    )
    if edit_query:
        try:
            await edit_query.edit_message_text(tip, reply_markup=products_keyboard("Grocery"))
        except Exception as e:
            logger.warning("asbeza edit failed: %s", e)
            await context.bot.send_message(
                chat_id=chat_id, text=tip, reply_markup=products_keyboard("Grocery")
            )
    else:
        await context.bot.send_message(
            chat_id=chat_id, text=tip, reply_markup=products_keyboard("Grocery")
        )
    for p in photo_products_in("Grocery"):
        ok = await send_product_photo(context, chat_id, p)
        if not ok:
            await context.bot.send_message(
                chat_id=chat_id,
                text=safe_text(p.get("name"), "Product") + " - " + fmt_etb(unit_price(p)),
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("Add", callback_data="add:" + str(p["id"]))]]
                ),
            )



async def safe_edit(query, text, reply_markup=None):
    """Edit callback message, or send a new one if edit is not possible."""
    text = safe_text(text, "Menu")
    try:
        await query.edit_message_text(text, reply_markup=reply_markup)
        return
    except Exception as e:
        logger.warning("edit_message_text failed: %s — sending new message", e)
        chat_id = query.message.chat_id
        await query.get_bot().send_message(
            chat_id=chat_id, text=text, reply_markup=reply_markup
        )


async def on_button(update, context):
    query = update.callback_query
    try:
        await query.answer()
    except Exception as e:
        logger.warning("query.answer failed: %s", e)
    chat_id = query.message.chat_id
    data = query.data or ""
    logger.info("button: %s chat=%s", data, chat_id)

    # Approve/reject may be used by owner in private chat only (already checked)
    # Shop buttons only work in private chat
    if not is_private_chat(update) and not (data.startswith("sellok:") or data.startswith("sellno:")):
        await redirect_to_private(update, context, "use the menu")
        return

    if data == "noop":
        return


    # C2C approve / reject (owner only) — channel gets posts only when approved
    if data.startswith("sellok:") or data.startswith("sellno:"):
        listing_id = data.split(":", 1)[1].strip()
        owner_id = normalize_chat_id(OWNER_CHAT_ID) if OWNER_CHAT_ID else None
        if owner_id is not None and cart_key(chat_id) != cart_key(owner_id) and str(chat_id) != str(owner_id):
            await query.answer("Only the shop owner can approve listings.", show_alert=True)
            return
        listing = pending_sell_listings.get(listing_id)
        if not listing:
            await query.answer("Listing not found or already handled.", show_alert=True)
            try:
                await query.edit_message_reply_markup(reply_markup=None)
            except Exception:
                pass
            return

        if data.startswith("sellno:"):
            pending_sell_listings.pop(listing_id, None)
            await query.answer("Rejected")
            try:
                await query.edit_message_caption(caption=(query.message.caption or "") + "\n\n❌ REJECTED") if query.message.caption else None
            except Exception:
                pass
            try:
                if query.message.text:
                    await query.edit_message_text(query.message.text + "\n\n❌ REJECTED")
                elif query.message.caption:
                    await query.edit_message_caption(caption=query.message.caption + "\n\n❌ REJECTED", reply_markup=None)
            except Exception:
                try:
                    await query.edit_message_reply_markup(reply_markup=None)
                except Exception:
                    pass
            seller = listing.get("seller_chat_id")
            if seller:
                try:
                    await context.bot.send_message(
                        chat_id=seller,
                        text=(
                            "Your C2C listing was not approved.\n"
                            "Item: %s\n"
                            "You can try again with /sell or Sell an item."
                        ) % listing.get("name", "Item"),
                    )
                except Exception:
                    pass
            return

        # Approve → post to public channel only
        pending_sell_listings.pop(listing_id, None)
        public_text = (
            "🛍️ For sale (C2C) · approved\n\n"
            "%s\n"
            "Price: %s\n"
            "%s"
            "Contact seller: %s\n"
            "%s"
            "\nVia Dejaf Tadlu · " + CHANNEL_LINK + ""
        ) % (
            listing.get("name", "Item"),
            listing.get("price", "—"),
            ("Details: " + listing["desc"] + "\n") if listing.get("desc") else "",
            listing.get("contact") or listing.get("uname") or "contact via Telegram",
            ("Telegram: " + listing["uname"] + "\n") if listing.get("uname") else "",
        )
        ch = MARKET_CHANNEL_ID or DEFAULT_CHANNEL
        posted = False
        if ch:
            try:
                cid = normalize_chat_id(ch)
                photo = listing.get("photo_file_id")
                if photo:
                    await context.bot.send_photo(chat_id=cid, photo=photo, caption=public_text[:1024])
                else:
                    await context.bot.send_message(chat_id=cid, text=public_text)
                posted = True
                logger.info("Approved C2C %s posted to channel %s", listing_id, cid)
            except Exception as e:
                logger.exception("Failed to post approved listing: %s", e)
                await query.answer("Failed to post to channel. Check bot is channel admin.", show_alert=True)
                return
        await query.answer("Approved & posted to channel" if posted else "Approved")
        try:
            if query.message.caption:
                await query.edit_message_caption(
                    caption=query.message.caption + "\n\n✅ APPROVED → channel",
                    reply_markup=None,
                )
            elif query.message.text:
                await query.edit_message_text(
                    query.message.text + "\n\n✅ APPROVED → channel",
                    reply_markup=None,
                )
        except Exception:
            try:
                await query.edit_message_reply_markup(reply_markup=None)
            except Exception:
                pass
        seller = listing.get("seller_chat_id")
        if seller:
            try:
                await context.bot.send_message(
                    chat_id=seller,
                    text=(
                        "✅ Your listing was approved and posted on the channel!\n\n"
                        "Item: %s\n"
                        "Channel: " + CHANNEL_LINK + "\n\n"
                        "Buyers may contact you using the details you provided."
                    ) % listing.get("name", "Item"),
                )
            except Exception:
                pass
        return


    if data == "menu:main":
        await safe_edit(
            query,
            SHOP_NAME + "\n\nWhat would you like to do?",
            main_menu_keyboard(chat_id),
        )
        return

    if data == "menu:categories":
        await safe_edit(query, "Choose a department:", categories_keyboard())
        return

    if data == "menu:asbeza":
        try:
            await show_grocery_asbeza(context, chat_id, edit_query=query)
        except Exception as e:
            logger.error("asbeza failed: %s", e)
            await show_grocery_asbeza(context, chat_id, edit_query=None)
        return

    if data.startswith("cat:"):
        cat = data.split(":", 1)[1].strip()
        if not cat:
            await query.edit_message_text(
                "Choose a department:",
                reply_markup=categories_keyboard(),
            )
            return
        photo_items = photo_products_in(cat)
        header = safe_text(cat, "Products")
        # Always show tappable product list first
        await query.edit_message_text(
            header + "\n\nTap an item to add · photos may follow below",
            reply_markup=products_keyboard(cat),
        )
        for p in photo_items:
            ok = await send_product_photo(context, chat_id, p)
            if not ok:
                await context.bot.send_message(
                    chat_id=chat_id,
                    text=safe_text(p.get("name"), "Product") + " - " + fmt_etb(unit_price(p)),
                    reply_markup=InlineKeyboardMarkup(
                        [[InlineKeyboardButton("Add", callback_data="add:" + str(p["id"]))]]
                    ),
                )
        if photo_items:
            await context.bot.send_message(
                chat_id=chat_id,
                text="That's everything in this department.",
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("⬅ Categories", callback_data="menu:categories")]]
                ),
            )
        return

    if data.startswith("add:"):
        try:
            pid = int(data.split(":", 1)[1])
        except ValueError:
            await query.answer(text="Invalid item", show_alert=True)
            return
        p = PRODUCTS_BY_ID.get(pid)
        if not p:
            await query.answer(text="Item not found in catalog", show_alert=True)
            logger.warning("add: unknown product id %s (catalog has %s items)", pid, len(PRODUCTS_BY_ID))
            return
        if p.get("builder"):
            await show_grocery_asbeza(context, chat_id)
            return
        ck = cart_key(chat_id)
        carts.setdefault(ck, {})
        carts[ck][pid] = carts[ck].get(pid, 0) + 1
        n = sum(carts[ck].values())
        await query.answer(text="Added ✓ Cart: %s item(s)" % n, show_alert=False)
        return

    if data.startswith("inc:"):
        pid = int(data.split(":", 1)[1])
        ck = cart_key(chat_id)
        carts.setdefault(ck, {})
        carts[ck][pid] = carts[ck].get(pid, 0) + 1
        await query.edit_message_text(cart_text(chat_id), reply_markup=cart_keyboard(chat_id))
        return

    if data.startswith("dec:"):
        pid = int(data.split(":", 1)[1])
        ck = cart_key(chat_id)
        if ck in carts and pid in carts[ck]:
            carts[ck][pid] -= 1
            if carts[ck][pid] <= 0:
                del carts[ck][pid]
        await query.edit_message_text(cart_text(chat_id), reply_markup=cart_keyboard(chat_id))
        return

    if data == "cart:clear":
        carts[cart_key(chat_id)] = {}
        await query.edit_message_text(
            "Cart cleared.\n\nWhat would you like to do?",
            reply_markup=main_menu_keyboard(chat_id),
        )
        return

    if data == "menu:sell":
        sell_state[cart_key(chat_id)] = {"stage": "name"}
        await context.bot.send_message(
            chat_id=chat_id,
            text=(
                "📦 Sell your item (C2C)\n\n"
                "Fill the details HERE in the bot (not in the channel).\n"
                "When you finish, we post it to the public channel.\n\n"
                "Step 1/4 — Item name\n"
                "Send the name of what you are selling.\n\n"
                "Send /cancel to stop."
            ),
            reply_markup=ReplyKeyboardRemove(),
        )
        return

    if data == "menu:cart":
        if not cart_lines(chat_id):
            await safe_edit(query, "Your cart is empty.", cart_keyboard(chat_id))
            return
        await safe_edit(query, cart_text(chat_id), cart_keyboard(chat_id))
        await send_cart_photo_album(context, chat_id)
        return

    if data == "checkout:start":
        if not cart_lines(chat_id):
            await query.edit_message_text(
                "Your cart is empty.\n\n"
                "Open Browse Categories → tap Add on items, then Checkout.",
                reply_markup=main_menu_keyboard(chat_id),
            )
            return
        checkout_state[chat_id] = {"stage": "name"}
        await query.edit_message_text("Checkout\n\nPlease send your full name.")
        return


async def on_text(update, context):
    chat_id = update.effective_chat.id
    try:
        # Public channel / groups: do not run shop or sell forms here
        if not is_private_chat(update):
            raw_g = (update.message.text or "")
            t_g = norm_btn(raw_g)
            if t_g in (
                "sell an item", "sell", "i want to sell",
                "browse categories", "categories", "weekly asbeza", "asbeza",
                "view cart", "cart", "checkout", "help", "visit website", "website",
            ) or t_g.startswith("/"):
                await redirect_to_private(update, context, "sell or shop")
            return

        raw = (update.message.text or "")
        text = norm_btn(raw)
        logger.info("text from %s: %r -> %r", chat_id, raw[:60], text[:60])

        # --- C2C Sell flow ---
        if text in ("sell an item", "sell", "i want to sell"):
            await sell_cmd(update, context)
            return

        st_sell = sell_state.get(cart_key(chat_id)) or sell_state.get(chat_id)
        if st_sell:
            stage = st_sell.get("stage")
            original = (update.message.text or "").strip()
            if stage == "name":
                st_sell["name"] = original
                st_sell["stage"] = "price"
                await update.message.reply_text(
                    "Step 2/4 - Asking price?\n"
                    "Send amount in ETB (e.g. 2500) or text like negotiable."
                )
                return
            if stage == "price":
                st_sell["price"] = original
                st_sell["stage"] = "desc"
                await update.message.reply_text(
                    "Step 3/4 - Short description\n"
                    "Condition, size, location in Addis, etc.\n"
                    "Or send Skip."
                )
                return
            if stage == "desc":
                if not original.lower().startswith("skip"):
                    st_sell["desc"] = original
                else:
                    st_sell["desc"] = ""
                st_sell["stage"] = "photo"
                await update.message.reply_text(
                    "Optional photo - send a picture of the item now.\n"
                    "Or send Skip to continue without a photo."
                )
                return
            if stage == "photo":
                if original.lower().startswith("skip"):
                    st_sell["stage"] = "contact"
                    await update.message.reply_text(
                        "Step 4/4 - Contact\n"
                        "Send phone (09...) or Telegram username."
                    )
                else:
                    await update.message.reply_text(
                        "Please send a photo, or type Skip."
                    )
                return
            if stage == "contact":
                st_sell["contact"] = original
                await finish_sell_listing(update, context, chat_id)
                return

        # Menu (always)
        if text in ("browse categories", "categories", "browse category"):
            checkout_state.pop(chat_id, None)
            await update.message.reply_text(
                "Choose a department:",
                reply_markup=categories_keyboard(),
            )
            await update.message.reply_text(
                "Menu:",
                reply_markup=reply_main_keyboard(),
            )
            return

        if text in ("weekly asbeza", "asbeza", "weekly asbaz", "asbaz"):
            checkout_state.pop(chat_id, None)
            await show_grocery_asbeza(context, chat_id, edit_query=None)
            await update.message.reply_text("Menu:", reply_markup=reply_main_keyboard())
            return

        if text in ("view cart", "cart"):
            checkout_state.pop(chat_id, None)
            if not cart_lines(chat_id):
                await update.message.reply_text(
                    "Your cart is empty.",
                    reply_markup=cart_keyboard(chat_id),
                )
            else:
                await update.message.reply_text(
                    cart_text(chat_id),
                    reply_markup=cart_keyboard(chat_id),
                )
                await send_cart_photo_album(context, chat_id)
            await update.message.reply_text("Menu:", reply_markup=reply_main_keyboard())
            return

        if text == "checkout":
            if not cart_lines(chat_id):
                await update.message.reply_text(
                    "Your cart is empty.\n\n"
                    "1) Tap Browse Categories or Weekly Asbeza\n"
                    "2) Tap Add on an item\n"
                    "3) Then Checkout again\n\n"
                    "Tip: after Add you should see \"Added ✓ Cart: …\"",
                    reply_markup=reply_main_keyboard(),
                )
                return
            checkout_state[chat_id] = {"stage": "name"}
            await update.message.reply_text(
                "Checkout\n\nPlease send your full name.",
                reply_markup=ReplyKeyboardRemove(),
            )
            return

        if text in ("visit website", "website", "visit our website"):
            await update.message.reply_text(
                "Our website:\n" + WEBSITE_URL,
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("Open website", url=WEBSITE_URL)]]
                ),
            )
            await update.message.reply_text("Menu:", reply_markup=reply_main_keyboard())
            return

        if text in ("help", "/help"):
            await update.message.reply_text(
                SHOP_NAME + "\n\n"
                "BUY\n"
                "• Browse Categories — shop by department\n"
                "• Weekly Asbeza — grocery basket\n"
                "• View Cart / Checkout — order\n"
                "• Visit Website — " + WEBSITE_URL + "\n\n"
                "SELL (C2C)\n"
                "• Sell an item or /sell — fill details in the bot\n"
                "  After submit, listing goes to " + CHANNEL_LINK + "\n\n"
                "Payment (shop): Cash on Delivery.\n"
                "/cancel — stop checkout or sell flow.",
                reply_markup=reply_main_keyboard(),
            )
            return

        # Checkout stages
        state = checkout_state.get(chat_id)
        if not state:
            await update.message.reply_text(
                "I got: " + raw[:50] + "\n\n"
                "Please tap: Browse Categories | Weekly Asbeza | View Cart | Website",
                reply_markup=reply_main_keyboard(),
            )
            return

        original = (update.message.text or "").strip()

        if state.get("stage") == "name":
            state["name"] = original
            state["stage"] = "address"
            loc_kb = ReplyKeyboardMarkup(
                [
                    [KeyboardButton("Share my location", request_location=True)],
                    [KeyboardButton("Skip — type address instead")],
                ],
                resize_keyboard=True,
                one_time_keyboard=True,
            )
            await update.message.reply_text(
                "Thanks, " + original + ".\n\n"
                "Send your delivery address in Addis Ababa,\n"
                "or tap Share my location.",
                reply_markup=loc_kb,
            )
            return

        if state.get("stage") == "address":
            if original.startswith("Skip"):
                await update.message.reply_text(
                    "Please type your delivery address in Addis Ababa.",
                    reply_markup=ReplyKeyboardRemove(),
                )
                return
            state["address"] = original
            state["stage"] = "contact"
            kb = ReplyKeyboardMarkup(
                [[KeyboardButton("Share my phone number", request_contact=True)]],
                resize_keyboard=True,
                one_time_keyboard=True,
            )
            await update.message.reply_text(
                "Please share your phone number (or type it).",
                reply_markup=kb,
            )
            return

        if state.get("stage") == "contact":
            state["contact"] = original
            await finish_checkout(update, context, chat_id)
            return

        checkout_state.pop(chat_id, None)
        await update.message.reply_text(
            "Please use the menu.",
            reply_markup=reply_main_keyboard(),
        )
    except Exception as e:
        logger.exception("on_text error: %s", e)
        try:
            await update.message.reply_text(
                "Something went wrong. Send /start and try again.",
                reply_markup=reply_main_keyboard(),
            )
        except Exception:
            pass


async def on_location(update, context):


    chat_id = update.effective_chat.id
    state = checkout_state.get(chat_id)
    if not state or state.get("stage") != "address":
        return
    loc = update.message.location
    if not loc:
        await update.message.reply_text("Could not read location. Please type your address.")
        return
    state["address"] = (
        "Location: "
        + str(round(loc.latitude, 6))
        + ", "
        + str(round(loc.longitude, 6))
        + " (map pin from customer)"
    )
    state["stage"] = "contact"
    kb = ReplyKeyboardMarkup(
        [[KeyboardButton("Share my phone number", request_contact=True)]],
        resize_keyboard=True,
        one_time_keyboard=True,
    )
    await update.message.reply_text(
        "Location saved. Please share your phone number (or type it).",
        reply_markup=kb,
    )


async def on_contact(update, context):
    chat_id = update.effective_chat.id
    state = checkout_state.get(chat_id)
    if not state or state.get("stage") != "contact":
        return
    contact = update.message.contact
    state["contact"] = contact.phone_number if contact else "unknown"
    await finish_checkout(update, context, chat_id)


async def finish_checkout(update, context, chat_id):
    state = checkout_state.pop(chat_id, {})
    lines = cart_lines(chat_id)
    if not lines:
        await update.message.reply_text("Your cart is empty.", reply_markup=ReplyKeyboardRemove())
        await update.message.reply_text(
            "What would you like to do?", reply_markup=main_menu_keyboard(chat_id)
        )
        return

    subtotal, vat, total = cart_totals(chat_id)
    name = state.get("name", "-")
    address = state.get("address", "-")
    contact = state.get("contact", "-")
    order_id = "DJT-" + uuid.uuid4().hex[:8].upper()

    summary_lines = [
        str(l["qty"]) + " x " + l["product"]["name"] + " - " + fmt_etb(l["line_total"])
        for l in lines
    ]
    summary = (
        "Order " + order_id + "\n"
        "Customer: " + name + "\n"
        "Phone: " + str(contact) + "\n"
        "Address: " + address + "\n\n"
        + "\n".join(summary_lines)
        + "\n\nSubtotal: " + fmt_etb(subtotal)
        + "\nVAT (15%): " + fmt_etb(vat)
        + "\nTotal: " + fmt_etb(total)
        + "\n\nPayment: Cash on Delivery (pay when you receive)"
    )

    # Orders → owner via the bot (private). NOT the public channel.
    notify_text = "NEW ORDER\n\n" + summary + "\n\n— Dejaf Tadlu bot"
    targets = []
    if OWNER_CHAT_ID:
        targets.append(("owner", OWNER_CHAT_ID))
    else:
        logger.error(
            "OWNER_CHAT_ID is not set — order %s cannot reach you. "
            "Send /myid to the bot and set OWNER_CHAT_ID on Render.",
            order_id,
        )
    if ORDER_CHANNEL_ID:
        targets.append(("order-channel", ORDER_CHANNEL_ID))

    for label, target in targets:
        try:
            chat_target = normalize_chat_id(target)
            await context.bot.send_message(chat_id=chat_target, text=notify_text)
            logger.info("Order %s notified %s -> %s", order_id, label, target)
        except Exception as e:
            logger.error(
                "Failed to notify %s (%s) for order %s: %s",
                label,
                target,
                order_id,
                e,
            )

    carts[chat_id] = {}
    await update.message.reply_text("Order received. Thank you!", reply_markup=ReplyKeyboardRemove())
    await update.message.reply_text(
        "We got your order (" + order_id + ").\n"
        "Payment: Cash on Delivery — pay when your order arrives.\nWe will call/message you to confirm delivery.\n\n" + summary,
        reply_markup=main_menu_keyboard(chat_id),
    )




def format_channel_product_caption(product):
    """Photo caption for channel: name, price, details, website."""
    name = product.get("name") or "Item"
    cat = product.get("cat") or ""
    desc = (product.get("desc") or "")[:280]
    price = product.get("sale") if product.get("sale") is not None else product.get("price")
    try:
        price_s = "ETB %s" % price if price is not None else ""
        if product.get("sale") is not None and product.get("price") is not None:
            price_s = "ETB %s (was %s)" % (product.get("sale"), product.get("price"))
    except Exception:
        price_s = ""
    link = (WEBSITE_URL or "").rstrip("/")
    parts = ["🛍 " + str(name)]
    if cat:
        parts.append(str(cat))
    if price_s:
        parts.append(price_s)
    if desc:
        parts.append("")
        parts.append(desc)
    if link:
        parts.append("")
        parts.append("🛒 " + link)
    parts.append("— Dejaf Tadlu")
    return "\n".join(parts)[:1024]


async def post_product_to_channel(bot, product):
    """Post one website/catalog product (photo + details) to the public channel."""
    ch = MARKET_CHANNEL_ID or DEFAULT_CHANNEL
    chat_id = normalize_chat_id(ch)
    if chat_id is None:
        return False
    caption = format_channel_product_caption(product)
    raw = (product.get("photo") or product.get("img") or "").strip()
    try:
        # 1) Public URL
        if raw and (raw.startswith("http://") or raw.startswith("https://")):
            await bot.send_photo(chat_id=chat_id, photo=raw, caption=caption)
            return True
        # 2) Local photos/ folder on Render
        path = resolve_photo(raw) if raw else None
        if path and path.is_file():
            with open(path, "rb") as f:
                await bot.send_photo(chat_id=chat_id, photo=f, caption=caption)
            return True
        # 3) Build URL from PHOTO_BASE_URL + relative path
        if raw:
            url = PHOTO_BASE_URL.rstrip("/") + "/" + raw.lstrip("/")
            # common layout: photos/1.jpg on GitHub pages
            if not raw.startswith("photos/"):
                url2 = PHOTO_BASE_URL.rstrip("/") + "/photos/" + Path(raw).name
            else:
                url2 = url
            try:
                await bot.send_photo(chat_id=chat_id, photo=url2, caption=caption)
                return True
            except Exception:
                await bot.send_photo(chat_id=chat_id, photo=url, caption=caption)
                return True
        # No photo — text only
        await bot.send_message(chat_id=chat_id, text=caption)
        return True
    except Exception as e:
        logger.exception("post_product_to_channel id=%s: %s", product.get("id"), e)
        try:
            await bot.send_message(chat_id=chat_id, text=caption)
            return True
        except Exception:
            return False


async def post_to_channel(bot, text, photo_url=None):
    """Public posts (new products from Admin, etc.) → channel only."""
    ch = MARKET_CHANNEL_ID or DEFAULT_CHANNEL
    chat_id = normalize_chat_id(ch)
    if chat_id is None:
        logger.warning("No MARKET_CHANNEL_ID — skip channel post")
        return False
    try:
        if photo_url and (str(photo_url).startswith("http://") or str(photo_url).startswith("https://")):
            await bot.send_photo(chat_id=chat_id, photo=photo_url, caption=text[:1024])
        else:
            await bot.send_message(chat_id=chat_id, text=text)
        logger.info("Posted to channel %s", chat_id)
        return True
    except Exception as e:
        logger.exception("Failed post to channel %s: %s", chat_id, e)
        return False


def cors_headers():
    return {
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "POST, OPTIONS, GET",
        "Access-Control-Allow-Headers": "Content-Type, X-Notify-Secret",
    }


async def notify_options(request):
    return web.Response(status=204, headers=cors_headers())

def check_notify_secret(request):
    if not NOTIFY_SECRET:
        return True  # allow if not configured (dev only)
    hdr = (request.headers.get("X-Notify-Secret") or request.headers.get("X-Bot-Secret") or "").strip()
    q = (request.rel_url.query.get("secret") or "").strip()
    return hdr == NOTIFY_SECRET or q == NOTIFY_SECRET


async def notify_new_product(request):
    """Admin/website: POST JSON {name, price, desc, img, cat, url} → Telegram channel."""
    if not check_notify_secret(request):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401, headers=cors_headers())
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "invalid json"}, status=400, headers=cors_headers())
    name = (data.get("name") or "New product").strip()
    price = data.get("price")
    sale = data.get("sale")
    desc = (data.get("desc") or "").strip()
    cat = (data.get("cat") or "").strip()
    img = (data.get("img") or data.get("photo") or "").strip()
    link = (data.get("url") or WEBSITE_URL or "").strip()
    price_line = ""
    try:
        if sale is not None and sale != "":
            price_line = "ETB %s (was %s)" % (sale, price)
        elif price is not None and price != "":
            price_line = "ETB %s" % price
    except Exception:
        price_line = str(price or "")
    text = (
        "🛍 " + name
        + (("\n" + cat) if cat else "")
        + (("\n" + price_line) if price_line else "")
        + (("\n\n" + desc[:280]) if desc else "")
        + (("\n\n🛒 " + link) if link else "")
        + "\n— Dejaf Tadlu"
    )
    # Resolve relative photo paths to GitHub raw if needed
    photo_url = img
    if img and not img.startswith("http"):
        photo_url = PHOTO_BASE_URL + img.lstrip("/")
    app = request.app.get("ptb")
    if not app:
        return web.json_response({"ok": False, "error": "bot not ready"}, status=503, headers=cors_headers())
    await post_to_channel(app.bot, text, photo_url=photo_url or None)
    return web.json_response({"ok": True}, headers=cors_headers())


async def notify_website_order(request):
    """Website cart → store for /start token + message owner via bot."""
    if not check_notify_secret(request):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401, headers=cors_headers())
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "invalid json"}, status=400, headers=cors_headers())

    token = (data.get("token") or data.get("order_id") or "").strip()
    if token:
        # Keep so /start=token can load full cart in the bot
        pending_web_orders[token] = data
        logger.info("Stored pending web order token=%s items=%s", token, len(data.get("items") or []))

    items = data.get("items") or []
    lines = []
    for it in items:
        lines.append(
            "- %s x%s · ETB %s"
            % (it.get("name", "?"), it.get("qty", 1), it.get("lineTotal", ""))
        )
    text = (
        "NEW ORDER (Website)\n\n"
        + ("Order: %s\n" % (data.get("order_id") or token or "—"))
        + ("\n".join(lines) if lines else "(no items)")
        + "\n\nSubtotal: %s\nVAT: %s\nDelivery: %s\nTotal: %s"
        % (
            data.get("subtotal", ""),
            data.get("vat", ""),
            data.get("delivery", ""),
            data.get("total", ""),
        )
    )
    if data.get("zoneLabel"):
        text += "\nZone: %s" % data.get("zoneLabel")
    if data.get("note"):
        text += "\nNote: %s" % data.get("note")
    text += "\n\n— Dejaf Tadlu website"

    app = request.app.get("ptb")
    if not app:
        return web.json_response({"ok": False, "error": "bot not ready"}, status=503, headers=cors_headers())

    targets = []
    if OWNER_CHAT_ID:
        targets.append(OWNER_CHAT_ID)
    else:
        logger.error("OWNER_CHAT_ID missing — website order not delivered to you")
    if ORDER_CHANNEL_ID:
        targets.append(ORDER_CHANNEL_ID)

    seen = set()
    for cid in targets:
        cid = normalize_chat_id(cid)
        if cid is None or cid in seen:
            continue
        seen.add(cid)
        try:
            await app.bot.send_message(chat_id=cid, text=text)
            logger.info("website-order → %s", cid)
        except Exception as e:
            logger.exception("website-order notify failed (%s): %s", cid, e)

    return web.json_response(
        {"ok": True, "order_id": data.get("order_id") or token, "token": token},
        headers=cors_headers(),
    )




async def postall_cmd(update, context):
    """Owner: post ALL catalog products (photo + details) to the Telegram channel."""
    if not is_private_chat(update):
        return
    chat_id = update.effective_chat.id
    owner = normalize_chat_id(OWNER_CHAT_ID) if OWNER_CHAT_ID else None
    if owner is not None and cart_key(chat_id) != cart_key(owner) and str(chat_id) != str(owner):
        await update.message.reply_text("Only the shop owner can run /postall.")
        return
    items = [p for p in PRODUCTS if not p.get("builder")]
    await update.message.reply_text(
        "Posting %s products to the channel (photo + details)…\nThis may take a few minutes."
        % len(items)
    )
    ok = 0
    fail = 0
    import asyncio
    for p in items:
        try:
            if await post_product_to_channel(context.bot, p):
                ok += 1
            else:
                fail += 1
        except Exception:
            fail += 1
        await asyncio.sleep(0.4)  # avoid Telegram flood limits
    await update.message.reply_text(
        "Done.\nPosted: %s\nFailed: %s\nChannel: https://t.me/etc12tell4" % (ok, fail)
    )


async def postcat_cmd(update, context):
    """Owner: /postcat Coffee — post one category to the channel."""
    if not is_private_chat(update):
        return
    chat_id = update.effective_chat.id
    owner = normalize_chat_id(OWNER_CHAT_ID) if OWNER_CHAT_ID else None
    if owner is not None and cart_key(chat_id) != cart_key(owner) and str(chat_id) != str(owner):
        await update.message.reply_text("Only the shop owner can run /postcat.")
        return
    if not context.args:
        cats = sorted({p.get("cat") for p in PRODUCTS if p.get("cat")})
        await update.message.reply_text(
            "Usage: /postcat CategoryName\n\nCategories:\n" + "\n".join(cats[:40])
        )
        return
    want = " ".join(context.args).strip().lower()
    items = [
        p for p in PRODUCTS
        if not p.get("builder") and (p.get("cat") or "").lower() == want
    ]
    if not items:
        # partial match
        items = [
            p for p in PRODUCTS
            if not p.get("builder") and want in (p.get("cat") or "").lower()
        ]
    if not items:
        await update.message.reply_text("No products in that category.")
        return
    await update.message.reply_text("Posting %s items…" % len(items))
    import asyncio
    ok = 0
    for p in items:
        if await post_product_to_channel(context.bot, p):
            ok += 1
        await asyncio.sleep(0.4)
    await update.message.reply_text("Posted %s / %s to the channel." % (ok, len(items)))


async def channelpost_cmd(update, context):
    """Post full button menu to the public channel for all members."""
    if not is_private_chat(update):
        await update.message.reply_text("Run /channelpost in a private chat with the bot.")
        return
    me = (await context.bot.get_me()).username or "Tadeluonlineshoppingbot"
    text = channel_menu_text()
    kb = channel_menu_keyboard(me)

    await update.message.reply_text("Preview (same post goes to the channel):")
    await update.message.reply_text(text, reply_markup=kb)

    ch = MARKET_CHANNEL_ID or DEFAULT_CHANNEL or "@etc12tell4"
    try:
        cid = normalize_chat_id(ch)
        await context.bot.send_message(chat_id=cid, text=text, reply_markup=kb)
        await update.message.reply_text(
            "✅ Menu with all buttons posted to the channel.\n"
            "Pin that message in the channel so members always see it.\n\n"
            "Sell an item opens the private bot — form is never filled on the channel."
        )
    except Exception as e:
        logger.exception("channelpost failed: %s", e)
        await update.message.reply_text(
            "Could not post to channel: %s\n\n"
            "1) Add the bot as channel admin (Post messages)\n"
            "2) Set MARKET_CHANNEL_ID=@etc12tell4 on Render\n"
            "3) Forward the preview message above into the channel yourself"
            % e
        )


async def sell_cmd(update, context):
    """Seller fills details in private chat with the bot; channel only after approval."""
    if not is_private_chat(update):
        await redirect_to_private(update, context, "sell an item")
        return
    chat_id = update.effective_chat.id
    sell_state[cart_key(chat_id)] = {"stage": "name"}
    await update.message.reply_text(
        "📦 Sell your item (C2C)\n\n"
        "Fill your details HERE in this chat (not on the channel).\n"
        "Steps: name → price → description → photo → contact.\n"
        "When finished, the owner reviews it. Only approved items are posted to:\n"
        + CHANNEL_LINK + "\n\n"
        "Step 1/4 — Item name\n"
        "Send the name (e.g. iPhone 11 64GB).\n\n"
        "Send /cancel anytime to stop.",
        reply_markup=ReplyKeyboardRemove(),
    )


async def sellform_cmd(update, context):
    """Same as /sell — guided form in the bot."""
    await sell_cmd(update, context)


async def finish_sell_listing(update, context, chat_id):
    """Seller finished form → notify OWNER only. Channel post only after approve."""
    import uuid as _uuid
    st = sell_state.pop(cart_key(chat_id), None) or sell_state.pop(chat_id, None) or {}
    name = (st.get("name") or "Item").strip()
    price = (st.get("price") or "—").strip()
    desc = (st.get("desc") or "").strip()
    contact = (st.get("contact") or "").strip()
    user = update.effective_user
    uname = ("@" + user.username) if user and user.username else ""
    uid = user.id if user else chat_id
    photo = st.get("photo_file_id")
    listing_id = "S" + _uuid.uuid4().hex[:8].upper()

    pending_sell_listings[listing_id] = {
        "name": name,
        "price": price,
        "desc": desc,
        "contact": contact,
        "uname": uname,
        "uid": uid,
        "seller_chat_id": chat_id,
        "photo_file_id": photo,
    }

    owner_text = (
        "📦 C2C SELL REQUEST — needs your approval\n\n"
        "Listing ID: %s\n"
        "Item: %s\n"
        "Price: %s\n"
        "%s"
        "Contact: %s\n"
        "Telegram: %s (id %s)\n\n"
        "If you Approve → post goes to " + CHANNEL_LINK + "\n"
        "If you Reject → seller is told, nothing is posted on the channel.\n"
        "— Dejaf Tadlu"
    ) % (
        listing_id,
        name,
        price,
        ("Details: " + desc + "\n") if desc else "",
        contact or "—",
        uname or "—",
        uid,
    )

    approve_kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✅ Approve → channel", callback_data="sellok:" + listing_id),
                InlineKeyboardButton("❌ Reject", callback_data="sellno:" + listing_id),
            ]
        ]
    )

    if OWNER_CHAT_ID:
        try:
            oid = normalize_chat_id(OWNER_CHAT_ID)
            if photo:
                await context.bot.send_photo(
                    chat_id=oid, photo=photo, caption=owner_text[:1024], reply_markup=approve_kb
                )
            else:
                await context.bot.send_message(
                    chat_id=oid, text=owner_text, reply_markup=approve_kb
                )
            logger.info("C2C request %s → owner for approval", listing_id)
        except Exception as e:
            logger.exception("C2C owner notify failed: %s", e)
    else:
        logger.error("OWNER_CHAT_ID not set — cannot approve C2C listings")

    # Do NOT post to public channel here — only after Approve
    await update.message.reply_text(
        "Thanks! Your listing was submitted for review.\n\n"
        "Listing ID: " + listing_id + "\n"
        "Dejaf Tadlu will check it. If approved, it will appear on:\n"
        "" + CHANNEL_LINK + "\n\n"
        "You will get a message when it is approved or rejected.",
        reply_markup=reply_main_keyboard(),
    )


async def on_photo(update, context):
    """Photo during /sell flow (private chat only)."""
    if not is_private_chat(update):
        return
    chat_id = update.effective_chat.id
    st = sell_state.get(cart_key(chat_id)) or sell_state.get(chat_id)
    if not st:
        return
    if st.get("stage") != "photo":
        return
    photo = update.message.photo[-1] if update.message.photo else None
    if photo:
        st["photo_file_id"] = photo.file_id
    st["stage"] = "contact"
    await update.message.reply_text(
        "Photo saved.\n\n"
        "Step 4/4 — How can buyers reach you?\n"
        "Send phone number (e.g. 09xx xxx xxx) or Telegram username.",
    )



async def health(request):
    return web.Response(text="Dejaf Tadlu bot is running.")


async def post_init(application):
    """HTTP health + notify endpoints (website/admin → Telegram)."""
    aio = web.Application()
    aio["ptb"] = application
    aio.router.add_get("/", health)
    aio.router.add_get("/health", health)
    aio.router.add_route("OPTIONS", "/notify/new-product", notify_options)
    aio.router.add_route("OPTIONS", "/notify/website-order", notify_options)
    aio.router.add_post("/notify/new-product", notify_new_product)
    aio.router.add_post("/notify/website-order", notify_website_order)
    runner = web.AppRunner(aio)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    try:
        await site.start()
        logger.info(
            "HTTP on port %s (health + /notify/new-product + /notify/website-order)",
            PORT,
        )
    except OSError as e:
        logger.warning("Health server not started: %s", e)


def main():
    if not BOT_TOKEN:
        print("BOT_TOKEN is not set. Add BOT_TOKEN in Render Environment.")
        raise SystemExit(1)

    if OWNER_CHAT_ID:
        logger.info("Owner notifications enabled -> OWNER_CHAT_ID=%s", OWNER_CHAT_ID)
    else:
        logger.warning(
            "OWNER_CHAT_ID is empty — you will NOT receive NEW ORDER messages. "
            "Set it on Render from /myid."
        )
    logger.info("Orders → OWNER_CHAT_ID only (bot private). Public posts → %s", MARKET_CHANNEL_ID or DEFAULT_CHANNEL)
    if ORDER_CHANNEL_ID:
        logger.info("Optional ORDER_CHANNEL_ID also set: %s", ORDER_CHANNEL_ID)

    # Python 3.12+ / 3.14 on Render: create a main-thread event loop first
    try:
        loop = asyncio.get_event_loop()
        if loop.is_closed():
            raise RuntimeError("loop closed")
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

    application = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .build()
    )
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("sell", sell_cmd))
    application.add_handler(CommandHandler("channelpost", channelpost_cmd))
    application.add_handler(CommandHandler("postall", postall_cmd))
    application.add_handler(CommandHandler("postcat", postcat_cmd))
    application.add_handler(CommandHandler("sellform", sellform_cmd))
    application.add_handler(CommandHandler("myid", myid))
    application.add_handler(CommandHandler("photos", photos_debug))
    application.add_handler(CommandHandler("cancel", cancel))
    application.add_handler(CallbackQueryHandler(on_button))
    application.add_handler(MessageHandler(filters.CONTACT, on_contact))
    application.add_handler(MessageHandler(filters.LOCATION, on_location))
    application.add_handler(MessageHandler(filters.PHOTO, on_photo))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))

    photos_dir = BASE_DIR / "photos"
    n_photos = len(list(photos_dir.glob("*.jpg"))) if photos_dir.is_dir() else 0
    logger.info("Photo folder: %s (%s jpg files)", photos_dir, n_photos)
    if n_photos == 0:
        logger.warning("No photos/*.jpg found — Telegram will not show product images")
    logger.info("Catalog: %s products, categories=%s", len(PRODUCTS), CATEGORIES)
    logger.info("Channel %s | Bot @%s | NOTIFY_SECRET=%s", CHANNEL_LINK, BOT_USERNAME, bool(NOTIFY_SECRET))
    logger.info("INTERLINK channel=%s bot=@%s sell=%s", CHANNEL_LINK, BOT_USERNAME, sell_deep_link())
    logger.info("Starting bot (polling)...")
    application.run_polling(
        allowed_updates=Update.ALL_TYPES,
        drop_pending_updates=True,
        close_loop=False,
    )


if __name__ == "__main__":
    main()

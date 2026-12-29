# handlers/start_handler.py
import uuid
from urllib.parse import urlencode

from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    WebAppInfo,
    ReplyKeyboardMarkup,
)

from TELEGRAM_BOT_API.core.config import *
from TELEGRAM_BOT_API.utils.cart_utils import *
from TELEGRAM_BOT_API.utils.kitchen_utils import *
from TELEGRAM_BOT_API.core.config import _request_with_retry

tg_user_data = {}


async def handle_join_session(update, context, session_token):
    user_session = await get_user_session(update.effective_chat.id)
    restaurant_id = user_session.get('current_rid')
    idempotency_key = str(uuid.uuid4())

    payload = {
        "platform": "telegram",
        "user_id": update.effective_user.id,
        "session_token": session_token,
        "restaurant_id": restaurant_id,
        "idempotency_key": idempotency_key,
    }

    response, success = await _request_with_retry(
        method="POST",
        url="http://web:8000/restaurants/dine-in/request-join/",
        json=payload,
        headers={"X-INTERNAL-API-KEY": INTERNAL_API_KEY},
    )

    if not success or response is None:
        return {"ok": False, "recoverable": True, "error": "Network error"}

    try:
        data = response.json()
    except Exception:
        data = {}

    if 200 <= response.status_code < 300:
        return {"ok": True, "data": data}

    if response.status_code == 409:
        return {"ok": False, "recoverable": False, "error": data.get("error", "Conflict")}

    if response.status_code == 400:
        return {"ok": False, "recoverable": False, "error": data.get("error", "Bad request")}

    if 400 <= response.status_code < 500:
        return {
            "ok": False,
            "recoverable": False,
            "error": data.get("error", f"API returned {response.status_code}"),
        }

    return {"ok": False, "recoverable": True, "error": f"Unexpected status {response.status_code}"}


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    restaurant_data = await get_user_session(update.effective_chat.id)
    restaurant_id = restaurant_data.get('current_rid')
    restaurant_name = restaurant_data.get('restaurant_name')
    image = restaurant_data.get('image')

    business_type = (restaurant_data.get('business_type') or "").lower()
    vendor_type = (restaurant_data.get('vendor_type') or "").lower()
    service_mode = (restaurant_data.get('service_mode') or "").lower()

    chat_id = update.effective_chat.id
    user_id = update.effective_user.id
    first_name = update.effective_chat.first_name
    username = update.effective_user.username

    # --- REGISTER USER ---
    registration = await telegram_registration(
        telegram_id=user_id,
        first_name=first_name,
        username=username,
        restaurant_id=restaurant_id,
    )

    if not registration or not registration.get("ok"):
        if registration and not registration.get("recoverable"):
            logger.error(f"Registration failed permanently: {registration.get('error')}")
            await update.message.reply_text("❌ Network error, please Try again.")
            return
        raise Exception("Registration temporarily failed, will retry")

    payload = context.args[0] if context.args else None
    participant_uuid = None
    is_join_flow = False

    # --- HANDLE JOIN LINK ---
    if payload and payload.startswith("join_"):
        is_join_flow = True
        session_token = payload.replace("join_", "")
        join_result = await handle_join_session(update, context, session_token)

        if not join_result.get("ok"):
            if join_result.get("recoverable"):
                raise Exception(f"Join failed: {join_result.get('error')}")
            else:
                logger.error(f"Join failed permanently: {join_result.get('error')}")
                await context.bot.send_message(
                    chat_id=chat_id,
                    text=(
                        "😔 <b>We couldn't connect you to the table.</b>\n\n"
                        "The link may have expired, or the table is no longer active.\n\n"
                        "👉 Please ask the host to share a fresh link, or scan the QR code again."
                    ),
                    parse_mode='HTML',
                )
                return

        join_data = join_result.get("data") or {}
        participant_uuid = join_data.get("participant_uuid")

        # Save session token
        await redis_client.set(
            f"user_session_token:{restaurant_id}:{user_id}",
            session_token,
            ex=86400,
        )

        # Save participant_uuid so later /start clicks can also pass ?p=
        if participant_uuid:
            await redis_client.set(
                f"user_participant_uuid:{restaurant_id}:{user_id}",
                participant_uuid,
                ex=86400,
            )

    # --- CHECK EXISTING JOIN SESSION IN REDIS ---
    has_join_session = await redis_client.get(f"user_session_token:{restaurant_id}:{user_id}")

    if not participant_uuid and has_join_session:
        p_bytes = await redis_client.get(f"user_participant_uuid:{restaurant_id}:{user_id}")
        if p_bytes:
            participant_uuid = p_bytes.decode()

    # --- BUILD WEBAPP URL (former menu_keyboard approach) ---
    if business_type == "vendor":
        web_mode = "delivery"
        button_text = "🛍️ Browse Products"
    else:
        # restaurant
        if is_join_flow or has_join_session:
            web_mode = "dine_in"
            button_text = "🍽️ View Dine-in Menu"
        elif service_mode == "dine_in":
            web_mode = "dine_in"
            button_text = "🍽️ View Dine-in Menu"
        elif service_mode == "delivery":
            web_mode = "delivery"
            button_text = "🚚 View Delivery Menu"
        else:
            web_mode = "delivery"
            button_text = "🛒 Browse Menu & Order"

    query_params = {
        "mode": web_mode,
        "platform": "telegram",
    }

    if has_join_session or is_join_flow:
        query_params["join"] = "true"

    if participant_uuid:
        query_params["p"] = participant_uuid

    # Use /api/menu/<restaurant_id>/ as in your former approach
    web_app_url = f"{NGROK_DJANGO.rstrip('/')}/api/menu/{restaurant_id}/?{urlencode(query_params)}"

    inline_keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                text=button_text,
                web_app=WebAppInfo(url=web_app_url),
            )
        ]
    ])

    # --- SEND WELCOME MESSAGE + WEBAPP BUTTON ---
    # Telegram only allows ONE reply_markup per message.
    # Send welcome photo/text first (no keyboard or minimal), then WebApp button message.
    welcome_text = (
        f"👋 <b>Hey {first_name}!</b>\n\n"
        f"Welcome to <b>{restaurant_name}</b>\n\n"
        "👇 <i>Tap below to open the menu and place your order:</i>"
    )

    default_image = "https://images.unsplash.com/photo-1517248135467-4c7edcad34c4?q=80&w=1000&auto=format&fit=crop"

    if image:
        base_url = NGROK_DJANGO.rstrip('/')
        image_path = image.lstrip('/')
        image_url = f"{base_url}/{image_path}"
    else:
        image_url = default_image

    try:
        import httpx
        async with httpx.AsyncClient() as client:
            img_response = await client.get(
                image_url,
                headers={"ngrok-skip-browser-warning": "true"},
                timeout=10.0,
            )
            img_response.raise_for_status()
            image_bytes = img_response.content

        await context.bot.send_photo(
            chat_id=chat_id,
            photo=image_bytes,
            caption=welcome_text,
            parse_mode="HTML",
        )
    except Exception as e:
        logger.error(f"Failed to send photo, falling back to text: {e}")
        await context.bot.send_message(
            chat_id=chat_id,
            text=welcome_text,
            parse_mode="HTML",
        )

    # WebApp button message (InlineKeyboard with web_app)
    await context.bot.send_message(
        chat_id=chat_id,
        text=(
            "🍽️ <b>Welcome to our Menu!</b>\n\n"
            "Explore our delicious offerings, customize your meal, and place your order directly through the app.\n\n"
            "👇 <i>Tap the button below to get started:</i>"
        ),
        reply_markup=inline_keyboard,
        parse_mode="HTML",
    )


async def telegram_registration(telegram_id, first_name, username, restaurant_id):
    payload = {
        "telegram_id": int(telegram_id),
        "first_name": str(first_name),
        "username": str(username),
        "restaurant_id": str(restaurant_id),
    }

    url = "http://web:8000/userauths/register_user/restaurant/telegram/"
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
    }

    try:
        response, success = await _request_with_retry(
            method="POST",
            url=url,
            json=payload,
            headers=headers,
            timeout=30.0,
        )

        if not success or response is None:
            logger.warning("Registration network/5xx failure for telegram_id=%s", telegram_id)
            return {"ok": False, "recoverable": True, "error": "Network error"}

        try:
            data = response.json()
        except Exception:
            data = {}

        if response.status_code == 400:
            logger.error("Registration 400 for telegram_id=%s: %s", telegram_id, data)
            return {"ok": False, "recoverable": False, "error": data.get("error", "Bad request")}

        if 200 <= response.status_code < 300:
            logger.info("User registration successful: %s", data)
            return {"ok": True, "data": data}

        logger.error("Registration %d for telegram_id=%s: %s", response.status_code, telegram_id, data)
        return {
            "ok": False,
            "recoverable": False,
            "error": data.get("error", f"API returned {response.status_code}"),
        }

    except Exception as e:
        logger.exception("Registration exception for telegram_id=%s", telegram_id)
        return {"ok": False, "recoverable": True, "error": str(e)}
from FACEBOOK_BOT_API.manager.fb_manager import dispatch_event
from TELEGRAM_BOT_API.manager.bot_manager import get_bot
from TELEGRAM_BOT_API.core.config import get_user_session, save_user_session
from TELEGRAM_BOT_API.services.restaurant_cache import get_restaurant
from pywa_async import WhatsApp
import httpx


from TELEGRAM_BOT_API.PYOGRAM.setup_telegram_group.main import setup_restaurant_telegram
from TELEGRAM_BOT_API.PYOGRAM.disbursement.main import setup_daily_restaurant_disbursement
from TELEGRAM_BOT_API.PYOGRAM.invoice_messaging.main import setup_invoice_reminders


from WHATSAPP_BOT_API.manager.wa_manager import get_wa_client
# from UNOFFICIAL_WHATSAPP_API.manager.wa_manager import get_wa_client
# from UNOFFICIAL_WHATSAPP_API.services.restaurant_cache import get_restaurant
import json
from COMMON.redis import redis_client
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Bot, Update
from COMMON.config import *
from COMMON.logger_config import *
import asyncio
import socket
import uuid







async def handle_telegram_update(ctx, update_data: dict, restaurant: dict):
    try:
        logger.info(f"ctx:  {ctx}")
        
        # 🤖 1. Get the Bot Instance (Ideally from worker context 'ctx')
        try:
            bot_app = await get_bot(restaurant['bot_token'])
            logger.info(f"group bot app: {bot_app}")
        except Exception as e:
            logger.error(f"Failed to get bot instance: {e}")
            raise
        
        # 🔁 2. Reconstruct the Update Object
        try:
            update = Update.de_json(update_data, bot_app.bot)
        except Exception as e:
            logger.error(f"Failed to reconstruct update: {e}")
            raise 
        
        # 🔥 ADD THIS DEBUG
        if update.message and update.message.text:
            logger.info(f"📨 Processing message: {update.message.text}")
            if update.message.text.startswith('/gencode'):
                logger.info("🔥 /gencode command detected!")
        
        # 🧠 3. Session Logic (Moved from FastAPI to Worker)
        if update.effective_user:
            try:
                user_id = update.effective_user.id
                logger.info(f"user_id group: {user_id}")
                user_session = await get_user_session(user_id)
                
                user_session.update({
                    "current_rid": restaurant["rid"],
                    "restaurant_name": restaurant["bot_name"],
                    "image": restaurant['image'],
                    "business_type": restaurant["business_type"],
                    "service_mode": restaurant["service_mode"],
                    "max_tables": restaurant["max_tables"],
                    "vendor_type": restaurant['vendor_type'],
                    "time_zone": restaurant["time_zone"],
                    "kitchen_chat_id": restaurant.get("kitchen_chat_id"),
                })
                
                await save_user_session(user_id, user_session)
            except Exception as e:
                logger.error(f"Failed to save user session: {e}")
                raise
        
        # ⚡ 4. Process the Handlers (start, echo, payment, etc.)
        try:
            await bot_app.process_update(update)
        except Exception as e:
            logger.error(f"Failed to process update: {e}")
            raise
            
    except Exception as e:
        logger.exception(f"Unexpected error in handle_telegram_update: {e}")
        raise


MAX_PICKUP_ATTEMPTS  = 5    # XAUTOCLAIM pickups before give-up
MAX_INTERNAL_RETRIES = 3    # retries per pickup
LOCK_TTL             = 120  # must be > longest task
ATTEMPT_KEY_TTL      = 3600


async def process_stream_message(
    message_id: str, task: dict, stream_name: str, group_name: str, result_key: str
):

    # --- unpack ---
    restaurant_id     = task["restaurant_id"]
    restaurant_name   = task["restaurant_name"]
    bot_username      = task["bot_username"]
    owner_telegram_id = task["owner_telegram_id"]
    owner_name        = task.get("owner_name", "Restaurant Owner")
    service_mode      = (task.get("service_mode") or "").lower()

    attempt_key = f"telegram:setup:attempts:{message_id}"
    lock_key    = f"telegram:setup:lock:{restaurant_id}"

    # --- 1. count pickup attempts (atomic) ---
    attempt_count = await redis_client.incr(attempt_key)
    await redis_client.expire(attempt_key, ATTEMPT_KEY_TTL)

    # --- 2. give up if too many pickups ---
    if attempt_count > MAX_PICKUP_ATTEMPTS:
        logger.warning("Giving up | restaurant=%s | attempts=%d", restaurant_name, attempt_count)

        await redis_client.xack(stream_name, group_name, message_id)  # clear PEL
        await redis_client.xdel(stream_name, message_id)              # clear stream

        await redis_client.lpush(result_key, json.dumps({
            "restaurant_id":   restaurant_id,
            "restaurant_name": restaurant_name,
            "status":          "failed",
            "error":           f"Max pickup attempts exceeded ({MAX_PICKUP_ATTEMPTS})",
            "attempts":        attempt_count,
        }))
        await redis_client.delete(attempt_key)
        return

    # --- 3. acquire lock (atomic SET NX EX — one call, no race) ---
    token = uuid.uuid4().hex
    acquired = await redis_client.set(lock_key, token, nx=True, ex=LOCK_TTL)

    if not acquired:
        logger.info("Locked by another worker | restaurant=%s", restaurant_id)
        # Do NOT XACK. Message stays pending → XAUTOCLAIM retries it later.
        return

    # --- 4. do the work, with internal retries ---
    try:
        for retry in range(1, MAX_INTERNAL_RETRIES + 1):
            try:
                logger.info("Processing | restaurant=%s | retry=%d/%d | attempt=%d/%d",
                            restaurant_name, retry, MAX_INTERNAL_RETRIES,
                            attempt_count, MAX_PICKUP_ATTEMPTS)

                result = await setup_restaurant_telegram(
                    restaurant_name   = restaurant_name,
                    bot_username      = bot_username,
                    owner_telegram_id = owner_telegram_id,
                    owner_name        = owner_name,
                    service_mode      = service_mode,
                )

                # --- SUCCESS ---
                await redis_client.xack(stream_name, group_name, message_id)
                await redis_client.lpush(result_key, json.dumps({
                    "restaurant_id":   restaurant_id,
                    "restaurant_name": restaurant_name,
                    "status":          "success",
                    "service_mode":    service_mode,
                    "result":          result,
                    "attempts":        attempt_count,
                }))
                await redis_client.delete(attempt_key)
                logger.info("Success | restaurant=%s", restaurant_name)
                return

            except Exception:
                logger.exception("Retry %d/%d failed | restaurant=%s", retry, MAX_INTERNAL_RETRIES, restaurant_name)
                if retry < MAX_INTERNAL_RETRIES:
                    await asyncio.sleep(2 * retry)   # 2s, 4s

        # all internal retries failed → leave pending for XAUTOCLAIM
        logger.warning("All retries failed | restaurant=%s | will retry later",
                       restaurant_name)

    finally:
        # --- 5. release lock ONLY if we still own it ---
        current = await redis_client.get(lock_key)
        if current == token:
            await redis_client.delete(lock_key)



async def process_daily_disbursement_message(
        message_id: str, task_raw: dict, stream_name: str, group_name: str, result_key: str
    ):
    
    # 👇 FIX 1: Extract and parse the JSON from the "data" field
    # If redis_client uses decode_responses=True, it's task_raw["data"]. If not, it's task_raw[b"data"]
    raw_data = task_raw.get("data") or task_raw.get(b"data")
    task = json.loads(raw_data)

    # --- unpack ---
    restaurant_name = task["restaurant_name"]
    restaurant_id   = task["restaurant_id"]
    owner_username  = task["owner_telegram_username"] 
    bank_name       = task["bank_name"]
    account_number  = task["account_number"]
    transfer_total  = task["transfer_total"]
    platform_fee    = task["platform_fee"]
    net_amount      = task["net_amount"]
    
    # We use the restaurant_name as the lock key to prevent double messaging
    lock_key = f"telegram:disbursement:lock:{restaurant_id}"
    attempt_key = f"telegram:disbursement:attempts:{message_id}"

    # --- 1. count pickup attempts (atomic) ---
    attempt_count = await redis_client.incr(attempt_key)
    await redis_client.expire(attempt_key, ATTEMPT_KEY_TTL) # expire in 1 hr

    # --- 2. give up if too many pickups ---
    if attempt_count > MAX_PICKUP_ATTEMPTS:
        logger.warning("Giving up | restaurant=%s | attempts=%d", restaurant_name, attempt_count)

        await redis_client.xack(stream_name, group_name, message_id)  
        await redis_client.xdel(stream_name, message_id)              

        await redis_client.lpush(result_key, json.dumps({
            "restaurant_name": restaurant_name,
            "restaurant_id":   restaurant_id,
            "status":          "failed",
            "error":           f"Max pickup attempts exceeded ({MAX_PICKUP_ATTEMPTS})",
            "attempts":        attempt_count,
        }))

        await redis_client.delete(attempt_key)
        return

    # --- 3. acquire lock ---
    token = uuid.uuid4().hex
    acquired = await redis_client.set(lock_key, token, nx=True, ex=LOCK_TTL)

    if not acquired:
        logger.info("Locked by another worker | restaurant=%s", restaurant_name)
        return

    # --- 4. do the work, with internal retries ---
    try:
        for retry in range(1, MAX_INTERNAL_RETRIES + 1):
            try:
                logger.info("Sending Disbursement Message | restaurant=%s | retry=%d/%d",
                            restaurant_name, retry, MAX_INTERNAL_RETRIES
                )

                # 👇 FIX 2: Removed the 'app' argument since your setup function uses the global app
                result = await setup_daily_restaurant_disbursement(
                    restaurant_name=restaurant_name,
                    owner_username=owner_username,
                    bank_name=bank_name,
                    account_number=account_number,
                    transfer_total=transfer_total,
                    platform_fee=platform_fee,
                    net_amount=net_amount
                )

                # --- SUCCESS ---
                await redis_client.xack(stream_name, group_name, message_id)
                await redis_client.lpush(result_key, json.dumps({
                    "restaurant_name": restaurant_name,
                    "restaurant_id":   restaurant_id,
                    "status":          "success",
                    "attempts":        attempt_count,
                }))

                await redis_client.delete(attempt_key)
                logger.info("Success sending message | restaurant=%s", restaurant_name)
                return

            except Exception as e:
                logger.exception("Retry %d/%d failed | restaurant=%s | Error: %s", retry, MAX_INTERNAL_RETRIES, restaurant_name, str(e))
                if retry < MAX_INTERNAL_RETRIES:
                    await asyncio.sleep(2 * retry)

        logger.warning("All retries failed | restaurant=%s | will retry later", restaurant_name)

    finally:
        current = await redis_client.get(lock_key)
        if current == token:
            await redis_client.delete(lock_key)






async def process_invoice_reminder_message(
        message_id: str, task_raw: dict, stream_name: str, group_name: str, result_key: str
):
    
    # Parse payload
    raw_data = task_raw.get("data") or task_raw.get(b"data")
    task = json.loads(raw_data)

    restaurant_name = task["restaurant_name"]
    restaurant_id   = task["restaurant_id"]
    owner_username  = task["owner_telegram_username"]
    message_type    = task["message_type"]
    month           = task["month"]
    amount_due      = task["amount_due"]
    due_date        = task["due_date"]
    days_remaining  = task["days_remaining"]
    invoice_id      = task["invoice_id"]
    
    lock_key = f"telegram:invoice_lock:{restaurant_id}"
    attempt_key = f"telegram:invoice_attempts:{message_id}"

    # --- 1. Count pickup attempts ---
    attempt_count = await redis_client.incr(attempt_key)
    await redis_client.expire(attempt_key, ATTEMPT_KEY_TTL)

    if attempt_count > MAX_PICKUP_ATTEMPTS:
        await redis_client.xack(stream_name, group_name, message_id)  
        await redis_client.xdel(stream_name, message_id)   
        await redis_client.lpush(result_key, json.dumps({
            "restaurant_name": restaurant_name,
            "restaurant_id":   restaurant_id,
            "status":          "failed",
            "error":           f"Max pickup attempts exceeded ({MAX_PICKUP_ATTEMPTS})",
            "attempts":        attempt_count,
        }))           
        await redis_client.delete(attempt_key)
        return

    # --- 2. Acquire lock ---
    token = uuid.uuid4().hex
    acquired = await redis_client.set(lock_key, token, nx=True, ex=LOCK_TTL)

    if not acquired:
        return

    # --- 3. Format and Send Message ---
    try:
        for retry in range(1, MAX_INTERNAL_RETRIES + 1):
            try:

                result = await setup_invoice_reminders(
                    restaurant_name=restaurant_name,
                    owner_username=owner_username,
                    message_type=message_type,
                    month=month,
                    amount_due=amount_due,
                    due_date=due_date,
                    days_remaining=days_remaining,
                    invoice_id=invoice_id,
                    restaurant_id=restaurant_id
                )

                # --- SUCCESS ---
                await redis_client.xack(stream_name, group_name, message_id)
                await redis_client.lpush(result_key, json.dumps({
                    "restaurant_name": restaurant_name,
                    "restaurant_id":   restaurant_id,
                    "status":          "success",
                    "attempts":        attempt_count,
                }))
                await redis_client.delete(attempt_key)
                return

            except Exception as e:
                logger.exception("Retry %d/%d failed | restaurant=%s | Error: %s", retry, MAX_INTERNAL_RETRIES, restaurant_name, str(e))
                if retry < MAX_INTERNAL_RETRIES:
                    await asyncio.sleep(2 * retry)

    finally:
        current = await redis_client.get(lock_key)
        if current == token:
            await redis_client.delete(lock_key)



async def run_worker_loop(stream_name: str, group_name: str, result_key: str, handler_func):
    consumer_name = socket.gethostname()
    logger.info(f"Starting Worker for {stream_name}")

    while True:
        try:
            # 1. Recover abandoned
            recovered_data = await redis_client.xautoclaim(
                stream_name, group_name, consumer_name,
                min_idle_time=60000, start_id="0-0", count=1,
            )
            if recovered_data[1]:
                for msg_id, task_raw in recovered_data[1]:
                    await handler_func(msg_id, task_raw, stream_name, group_name, result_key)
                continue

            # 2. Read new messages
            messages = await redis_client.xreadgroup(
                groupname=group_name, consumername=consumer_name,
                streams={stream_name: ">"}, count=1, block=5000,
            )
            if not messages:
                continue

            for _, stream_messages in messages:
                for msg_id, task_raw in stream_messages:
                    await handler_func(msg_id, task_raw, stream_name, group_name, result_key)

        except Exception as e:
            logger.exception(f"Worker crashed for {stream_name}: {e}")
            await asyncio.sleep(5)



async def handle_whatsapp_update(ctx, update_data: dict, raw_payload: bytes, signature: str, restaurant: dict):
    """
    ARQ Task for handling WhatsApp updates.
    """
    logger.info(f"🚀 Processing WhatsApp update for RID: {restaurant['rid']}")

    # 🤖 1. Get the Pywa Client Instance
    # The client already has all handlers (message, buttons, etc.) attached
    wa_client = await get_wa_client(
        phone_id=restaurant["wa_phone_id"],
        token=restaurant["wa_token"],
    )

    # 🧠 2. Session Logic (Extract WAID from parsed JSON)
    try:
        # Webhook -> entry -> changes -> value
        value = update_data["entry"][0]["changes"][0]["value"]

        # Only process actual user messages
        if "messages" in value:
            user_info = value["messages"][0]
            wa_id = user_info["from"]  # e.g. 2349063938743

            logger.info(f"👤 User WAID: {wa_id}")

            # Fetch and update session
            user_session = await get_user_session(wa_id)
            user_session.update({
                "current_rid": restaurant["rid"],
                "phone_id": restaurant["wa_phone_id"],
                "restaurant_name": restaurant["bot_name"],
                "business_type": restaurant["business_type"],
                "service_mode": restaurant["service_mode"],
                "max_tables": restaurant["max_tables"],
                "time_zone": restaurant["time_zone"],
                "kitchen_chat_id": restaurant.get("kitchen_chat_id"),
            })

            await save_user_session(wa_id, user_session)

    except (KeyError, IndexError, Exception):
        # Status updates (sent, delivered, read) do not contain message data
        pass

    # ⚡ 3. Process the Webhook Through pywa_async
    # Since you created the client with server=None, use webhook_update_handler()
    try:
        await wa_client.webhook_update_handler(
            update=raw_payload,
            hmac_header=signature,
        )
        logger.info("✅ WhatsApp handlers executed successfully")
    except Exception:
        logger.exception("❌ Error in Pywa handler")
        raise




async def handle_facebook_update(ctx, event, restaurant):

    # Log all context keys
    logger.info(f"ctx keys: {ctx.keys()}")
    logger.info(f"ctx items: {ctx.items()}")

    try:
        logger.info("✅ Facebook event received")

        await dispatch_event(event, restaurant)

        logger.info("✅ Facebook handlers executed successfully")

    except Exception:
        logger.exception("❌ Error in Facebook handler")
        raise

    
    


async def notify_telegram_payment_request(ctx,
    payment_key, customer_user_id, table, total,
    vat_amount, grand_total, payment_type, emoji,
    waiter_telegram_id, waiter_username, kitchen_chat_id,
    restaurant_id,
):
    """
    Sends a payment request notification to the restaurant's Telegram staff group.

    Multi-tenant safe:
        - Each restaurant gets its own cached Bot instance.
        - Bot cache key is unique per restaurant.
        - No Bot is recreated unless necessary.
    """

    try:
        restaurant = await get_restaurant(restaurant_id)

        if not restaurant:
            logger.error("Restaurant %s not found.", restaurant_id)
            raise

        bot_token = restaurant.get("bot_token")

        if not bot_token:
            logger.error("Restaurant %s has no Telegram bot token.", restaurant_id)
            return

        bot = Bot(token=bot_token)
        await bot.initialize()


        logger.info("Using Telegram bot for restaurant %s", restaurant_id)

        keyboard = InlineKeyboardMarkup(
            [[
                InlineKeyboardButton(
                    "✅ Confirm Payment",
                    callback_data=f"confirm-payment_{payment_key}_{customer_user_id}",
                )
            ]]
        )

        waiter_message = (
            f"💳 <b>PAYMENT REQUEST</b> 💳\n\n"
            f"Table: <code>{table}</code>\n"
            f"Subtotal: <b>₦{total:,}</b>\n"
            f"VAT(7.5%): <b>₦{vat_amount:,}</b>\n\n"
            f"Grand Total: <b>₦{grand_total:,}</b>\n\n"
            f"Method: {emoji} {payment_type.upper()}\n\n"
            f"👨‍💼 <i>Waiter, please proceed to Table {table}.</i>"
        )

        await bot.send_message(
            chat_id=kitchen_chat_id,
            text=waiter_message,
            parse_mode="HTML",
            reply_markup=keyboard,
        )

        logger.info(
            "Payment notification sent | "
            "Restaurant=%s | Table=%s | Method=%s | Customer=%s",
            restaurant_id,
            table,
            payment_type,
            customer_user_id,
        )

    except Exception:
        logger.exception(
            "Failed to send Telegram payment notification "
            "for restaurant %s",
            restaurant_id,
        )
        raise

    finally:
        await bot.shutdown()

async def notify_whatsapp_payment_confirmed(
    ctx,
    customer_user_id: str,
    table: str,
    grand_total: int,
    restaurant_id: int,
):
    """
    ARQ task.

    Sends a payment confirmation message to a WhatsApp customer
    using the restaurant's own WhatsApp Business credentials.
    """

    try:
        # Get restaurant credentials
        restaurant = await get_restaurant(restaurant_id)

        if not restaurant:
            logger.error(
                "Restaurant not found. restaurant_id=%s",
                restaurant_id,
            )
            raise

        wa_token = restaurant.get("wa_token")
        wa_phone_id = restaurant.get("wa_phone_id")

        if not wa_token or not wa_phone_id:
            logger.error(
                "Missing WhatsApp credentials for restaurant_id=%s",
                restaurant_id,
            )
            return

        session = httpx.AsyncClient(
            timeout=httpx.Timeout(
                connect=30.0,
                read=30.0,
                write=30.0,
                pool=30.0,
            )
        )

        # Create a WhatsApp client for this restaurant
        client = WhatsApp(
            phone_id=wa_phone_id,
            token=wa_token,
            session=session
        )

        # Customer message
        message = (
            "✅ *Payment Confirmed!*\n\n"
            f"Table: *{table}*\n"
            f"Total: *₦{grand_total:,}*\n\n"
            "Thank you for dining with us! 🍽️"
        )

        # Send message
        await client.send_message(
            to=customer_user_id,
            text=message,
        )

        logger.info(
            "WhatsApp payment confirmation sent successfully | "
            "Restaurant=%s | Customer=%s | Table=%s",
            restaurant_id,
            customer_user_id,
            table,
        )

    except Exception:
        logger.exception(
            "Failed sending WhatsApp payment confirmation | "
            "Restaurant=%s | Customer=%s",
            restaurant_id,
            customer_user_id,
        )
        raise


# # ARQ_WORKER/tasks.py

# import json
# from COMMON.redis import redis_client
# from UNOFFICIAL_WHATSAPP_API.services.restaurant_cache import get_restaurant
# from UNOFFICIAL_WHATSAPP_API.handlers.echo_handler import echo
# from UNOFFICIAL_WHATSAPP_API.handlers.button_handler import handle_order_buttons

# async def process_whatsapp_messages(ctx):
#     print("🔥 process_whatsapp_messages started — waiting for messages...")
    
#     while True:
#         _, data = await redis_client.brpop('whatsapp:incoming')
#         msg = json.loads(data)

#         rid = msg['rid']
#         wa_id = msg['wa_id']
#         text = msg['text']
#         push_name = msg.get('push_name', '')
#         msg_type = msg.get('message_type', 'conversation')

#         print(f"📩 [{rid}] {wa_id} ({push_name}): {text[:100]}")

#         restaurant = await get_restaurant(rid)
#         if not restaurant:
#             print(f"❌ Restaurant not found: {rid}")
#             continue

#         result = None
#         if msg_type == 'buttons_response':
#             callback_data = msg.get('callback_data', '')
#             result = await handle_order_buttons(wa_id, callback_data, restaurant)
#         else:
#             result = await echo(wa_id, text, push_name, restaurant)

#         if result:
#             key = f'whatsapp:outbound:{rid}'
#             payload = json.dumps({
#                 'wa_id': wa_id,
#                 'text': result.get('text'),
#                 'buttons': result.get('buttons'),
#             })
#             print(f"📤 Pushing to {key}: {payload[:100]}")
#             await redis_client.lpush(key, payload)
#             print(f"📤 Push complete")



# from contextlib import asynccontextmanager
# BOTFATHER_LOCK_KEY = "lock:botfather"


# @asynccontextmanager # 👉 “This function is used like a controlled block (enter + exit safely)”
# async def botfather_lock(redis): # redis → your Redis client connection
    
#     # This creates a redis lock object i.e “A digital padlock stored inside Redis”
#     lock = redis.lock(
#         BOTFATHER_LOCK_KEY, # the key that all workers share/use, “Everyone who wants BotFather must request THIS SAME KEY”
#         timeout=300, # auto-release if worker using the lock dies
#         blocking_timeout=120  # wait max 2 min if busy
#     )

#     # 👉 “Did I successfully get the lock?” True → you got the lock (you can proceed), False → someone else i.e another worker already has it (you are blocked or rejected)
#     acquired  = await lock.acquire()

#     # is acquired is false
#     if not acquired:
#         raise Exception("Bot is busy")
    
#     try:
#         yield
#     finally:
#         await lock.release()


# async def create_telegram_bot(ctx, rid):

#     while True:
#         _, data = await redis_client.brpop('telegram:incoming')
#         task = json.loads(data)
#         print('task_msg: ', task)

#         async with botfather_lock(ctx["redis"]):
#             await process_telegram_task(ctx, task)



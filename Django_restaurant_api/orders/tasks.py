from decimal import Decimal
from operator import is_
from time import time
import token
from httpx import Response, request
from userAuths.models import TelegramUser
from restaurants.models import Restaurant
from celery import shared_task, group
from celery.signals import worker_ready
from django.db.models import Q
from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup, InputFile
from .models import KITCHEN_STATUS_CHOICES, OrderBatch, CheckoutSession
from .redis_client import redis_client
from django.db import transaction
from dateutil import parser
from django.utils import timezone
from django.db.transaction import on_commit
import uuid
from celery.exceptions import SoftTimeLimitExceeded
from .redis_client import redis_client
from django.db.models import OuterRef, Subquery, Sum, Value, F
from django.core.cache import cache
from pywa import WhatsApp  # ← synchronous version
from pywa.types import Button
from payments.tasks import reconcile_pending_payments

import logging
logger = logging.getLogger(__name__)

# # In your bot initialization or helper
# from telegram.request import HTTPXRequest
# request = HTTPXRequest(connect_timeout=3.0, read_timeout=5.0)

# -----------------------------------------
# 1️⃣ Retry unsent notifications on worker start
# -----------------------------------------
@worker_ready.connect # @worker_ready.connect → run when Celery worker starts
def at_start(sender, **kwargs):
    """Runs immediately when Celery worker starts."""
    # retry_unsent_orders_notifications.delay()
    # retry_unsent_payment_notifications.delay()
    # reconcile_pending_payments.delay()

# ---------------------------
# Main retry task: pushes tasks in bulk
# ---------------------------
@shared_task(bind=True, max_retries=3)
def retry_unsent_payment_notifications(self):
    try:
        # 1. Fetch only IDs lazily (Saves memory)
        pending_sessions = (
            CheckoutSession.objects.filter(
                payment_status="paid",
                notification_sent=False
            )
            .values_list('id', flat=True)
            .iterator(chunk_size=100) 
        )

        task_count = 0
        
        # 2. Loop and push to Redis one by one
        for session_id in pending_sessions:
            send_receipt_safe.delay(session_id)
            task_count += 1

        if task_count == 0:
            logger.info("No pending sessions to retry.")
        else:
            logger.info(f"✅ Pushed {task_count} send_receipt_safe tasks to workers one by one.")

    except Exception as exc:
        # This handles errors pushing tasks to the broker
        logger.error(f"Failed to push send_receipt_safe tasks: {exc}")
        if self.request.retries < 3:
            raise self.retry(exc=exc, countdown=min(2 ** self.request.retries, 60))
        
        
@shared_task
def retry_unsent_orders_notifications():

    # 👇 OPTIMIZED: No model instantiation, fetches exactly 3 columns
    unsent_orders = OrderBatch.objects.filter(
        Q(notified_kitchen=False) | Q(notified_user=False)
    ).values_list('restaurant__rid', 'bid', 'telegram_user__telegram_id')

    for rid, bid, telegram_id in unsent_orders:
        
        # Skip if there's no telegram ID (e.g., WhatsApp users where ID is on a different field)
        if telegram_id:
            send_order_notifications.delay(rid, bid, telegram_id)



# -----------------------------------------
# 2️⃣ Main Celery task (FULL TRY/EXCEPT)
# -----------------------------------------

# | Setting         | Meaning                                   |
# | --------------- | ------------------------------------------|
# | autoretry_for=(Exception,) | 🔹 autoretry_for=(Exception,)  |
# | `max_retries=5`            | Try again up to 5 times         |
# | `countdown=3`              | Wait 3 seconds between retries |

@shared_task(bind=True)
def send_order_notifications(self, rid, order_bid, telegram_id):
    try:
        with transaction.atomic():
            
            # 👇 OPTIMIZED: Pre-load all relations and items into memory
            order = (
                OrderBatch.objects
                .select_for_update()
                .select_related('restaurant', 'telegram_user', 'checkout_session')
                .prefetch_related('items__product')
                .get(bid=order_bid, restaurant__rid=rid)
            )

            if order.notified_kitchen and order.notified_user:
                return 

            # Now this holds the fully loaded object with all relations
            order_data = order 
            
    except OrderBatch.DoesNotExist:
        return

    # 2. THE NETWORK CALL: Outside the lock (Fast!)
    try:
        _send_order_notifications(order_data, telegram_id)
    except Exception as exc:
        if self.request.retries < 5:
            logger.info(f"Retrying order {order_bid} ({self.request.retries + 1}/5)...")
            raise self.retry(exc=exc, countdown=3)


# -----------------------------------------
# 4️⃣ Sync helper
# -----------------------------------------
def _send_order_notifications(order, telegram_id):
    TOKEN = order.restaurant.get_bot_token()

    # --- SECTION 1: KITCHEN ---
    kitchen_lock = f"lock_kitchen_{order.bid}"

    if not order.notified_kitchen:

        # 👇 If the key does NOT exist: It creates the key, sets the value, sets the timer, and returns True.
        # 👇 If the key ALREADY exists: It does absolutely nothing to the key. It just returns False.
        kitchen_lock_acquired = cache.add(kitchen_lock, "locked", timeout=60)
        
        if kitchen_lock_acquired:
            try:
                send_to_kitchen_for_celery(order, TOKEN)
                order.notified_kitchen = True
                order.save(update_fields=["notified_kitchen"])
            finally:
                cache.delete(kitchen_lock)
        else:
            logger.info(f"Kitchen notification for {order.bid} is locked by another worker.")

    # --- SECTION 2: USER ---
    user_lock = f"lock_user_{order.bid}"
    
    if not order.notified_user:
        
        # 👇 Same here for the user lock
        user_lock_acquired = cache.add(user_lock, "locked", timeout=60)
        
        if user_lock_acquired:
            try:
                send_user_message_for_celery(order, telegram_id, TOKEN)
                order.notified_user = True
                order.save(update_fields=["notified_user"])
            finally:
                cache.delete(user_lock)
        else:
            logger.info(f"User notification for {order.bid} is locked by another worker.")   

# -----------------------------------------
# 5️⃣ Telegram helpers
# -----------------------------------------
def send_to_kitchen_for_celery(order, TOKEN):
    bot = Bot(token=TOKEN)

    # 👇 OPTIMIZATION 1: Evaluate the items ONCE into a list
    items = list(order.items.all())
    
    # 👇 OPTIMIZATION 2: Format numbers nicely (e.g., 5,000.00)
    lines = [
        f"{item.quantity}X - {item.product.title} - ₦{(item.price * item.quantity):,.2f}"
        for item in items
    ]
    total = sum(item.price * item.quantity for item in items)
    
    service_mode = order.checkout_session.service_mode.lower() if order.checkout_session.service_mode else None
    
    # Start building the message
    kitchen_text = (
        f"🔥 NEW ORDER RECEIVED\n\n"
        f"👤 Customer: {order.telegram_user.first_name}\n"
        f"📱 Platform: {order.platform}\n\n" 
        f"🆔 BATCH ID: {order.bid}\n\n"
    )
    
    # 🔥 Add mode-specific information
    if service_mode == "dine_in":
        kitchen_text += f"📋 Table Number: {order.dine_in_table_number}\n\n"
    
    elif service_mode == "delivery":
        kitchen_text += (
            f"🚚 Delivery Details\n"
            f"   👤 Name: {order.checkout_session.delivery_full_name}\n"
            f"   📞 Phone: {order.checkout_session.delivery_phone}\n"
            f"   📍 Address: {order.checkout_session.delivery_address}\n"
            f"   💳 Payment: {order.checkout_session.payment_status.upper()}\n\n"
        )

        if order.checkout_session.delivery_landmark:
            kitchen_text += f"   🗺️ Landmark: {order.checkout_session.delivery_landmark}\n"
        if order.checkout_session.delivery_instructions:
            kitchen_text += f"   📝 Instructions: {order.checkout_session.delivery_instructions}\n"
        kitchen_text += "\n"
    
    # Add items and total
    kitchen_text += (
        f"📦 Items:\n" + "\n".join(lines) +
        f"\n\n——————————\n*Total: ₦{total:,.2f}*\n\n"
        "⏳ Status: Pending"
    )
        
    # Define chat IDs for different service modes
    chat_ids = {
        "dine_in": order.restaurant.kitchen_chat_id,
        "delivery": order.restaurant.delivery_chat_id
    }

    chat_id = chat_ids.get(service_mode)

    if not chat_id:
        logger.error(f"No chat ID configured for service mode: {service_mode}")
        return

    # 👇 OPTIMIZATION 3: Dynamically select the keyboard, then send the message ONCE
    if service_mode == "delivery":
        reply_markup = InlineKeyboardMarkup([
            [InlineKeyboardButton("🚚 Mark as Out for Delivery", callback_data=f"out_for_delivery_{order.bid}_{order.restaurant.rid}")]
        ])
    else:
        reply_markup = InlineKeyboardMarkup([
            [InlineKeyboardButton("⏳🔄 Processing", callback_data=f"processing_{order.bid}_{order.restaurant.rid}")]
        ])

    # Send the message (ONLY ONCE)
    bot.send_message(
        chat_id=chat_id,
        text=kitchen_text,
        reply_markup=reply_markup
    )


def send_user_message_for_celery(order, telegram_id, TOKEN):
    """
    Send order confirmation to Telegram or WhatsApp.
    """
    
    # 👇 OPTIMIZATION 1: Evaluate queryset once
    items = list(order.items.all())
    
    lines = []
    total_price = Decimal('0.00')

    # 👇 OPTIMIZATION 2: Single loop does both math and text generation
    for item in items:
        subtotal = Decimal(item.price) * item.quantity
        total_price += subtotal

        # 👇 OPTIMIZATION 3: Consistent formatting (:,.2f)
        lines.append(f"{item.quantity}X - {item.product.title} - ₦{subtotal:,.2f}")

    summary = (
        "🧾 *Your New Order Summary*\n\n"
        + "\n".join(lines)
        + f"\n\n——————————\n*Total: ₦{total_price:,.2f}*\n\n"
        + "🍽️ Order sent to the kitchen! 🎉🎉🎉\n\n"
        + "What would you like to do next?"
    )

    platform = (order.platform or "").lower()

    # ==========================================================
    # TELEGRAM
    # ==========================================================
    if platform == "telegram":
        bot = Bot(token=TOKEN)
        bot.send_message(
            chat_id=telegram_id,
            text=summary,
            reply_markup=None,
            parse_mode="Markdown",
        )
        logger.info(f"Telegram notification sent to {telegram_id}")

    # ==========================================================
    # WHATSAPP
    # ==========================================================
    elif platform == "whatsapp":
        whatsapp_id = order.telegram_user.whatsapp_id

        if not whatsapp_id:
            logger.warning("No WhatsApp ID found for this user.")
            return

        try:
            wa = WhatsApp(
                phone_id=order.restaurant.whatsapp_phone_number_id,
                token=order.restaurant.whatsapp_access_token,
            )

            buttons = keyboard_button(order.restaurant)

            wa.send_message(
                to=whatsapp_id,
                text=summary,
                buttons=buttons
            )

            logger.info(f"WhatsApp notification sent to {whatsapp_id}")

        except Exception as e:
            logger.exception(f"Failed to send WhatsApp notification to {whatsapp_id}: {e}")

    # ==========================================================
    # UNKNOWN PLATFORM
    # ==========================================================
    else:
        logger.warning(f"Unsupported platform: {platform}")


def keyboard_button(restaurant):
    
    business_type = restaurant.business_type
    service_mode = restaurant.service_mode
    buttons=None

    # --- BUSINESS-SPECIFIC KEYBOARD ---
    if business_type == "restaurant":

        if service_mode == "delivery":
            buttons = [
                Button(title="🍽 Order Food", callback_data="order_food"),
                Button(title="📦 Track Order", callback_data="track_order"),
                Button(title="📞 Contact Staff", callback_data="contact_staff"),
            ]

        elif service_mode in ["dine_in", "both"]:
            buttons = [
                Button(title="🍽 Order Food", callback_data="order_food"),
                Button(title="📞 Contact Staff", callback_data="contact_staff"),
                Button(title="🛍️✅💳 Checkout/Pay", callback_data="checkout"),
            ]

    elif business_type == "vendor":

        vendor_type = restaurant.vendor_type

        if vendor_type == "goods":
            buttons = [
                Button(title="🛍️ Browse Products", callback_data="browse_products"),
                Button(title="📦 Track Order", callback_data="track_order"),
                Button(title="📞 Contact Staff", callback_data="contact_staff"),
            ]

        elif vendor_type == "cooked_food":
            buttons = [
                Button(title="🍽 Order Food", callback_data="order_food"),
                Button(title="📦 Track Order", callback_data="track_order"),
                Button(title="📞 Contact Staff", callback_data="contact_staff"),
            ]

        else:
            buttons = [
                Button(title="🛍️ Browse Products", callback_data="browse_products"),
                Button(title="📦 Track Order", callback_data="track_order"),
                Button(title="📞 Contact Staff", callback_data="contact_staff"),
            ]

    else:
        buttons = [
            Button(title="🍽 Order Food", callback_data="order_food"),
            Button(title="📦 Track Order", callback_data="track_order"),
            Button(title="📞 Contact Staff", callback_data="contact_staff"),
        ]
    return buttons


# ---------------------------
# Worker task: handles sending receipt
# ---------------------------
@shared_task(bind=True, soft_time_limit=200, max_retries=3)
def send_receipt_safe(self, session_id):
    try:
        session = CheckoutSession.objects.get(id=session_id)

        # Idempotency: only send if not already sent
        if session.notification_sent:
            return

        # Send receipt
        send_receipt_to_user(session)

        # Mark as sent
        session.notification_sent = True
        session.save(update_fields=["notification_sent"])
    
    except CheckoutSession.DoesNotExist:
        return

    except SoftTimeLimitExceeded:
        logger.warning(f"Soft time limit exceeded for session {session_id}, retrying...")
        raise self.retry(exc=SoftTimeLimitExceeded(), countdown=1)

    except Exception as exc:
        logger.error(f"Failed to send receipt for session {session_id}: {exc}")
        if self.request.retries >= 3:
            logger.error(f"Max retries reached for {session_id}")
            return
        raise self.retry(exc=exc, countdown=min(2 ** self.request.retries, 3600))


def send_receipt_to_user(session):
    photo_url = "/app/orders/photo_2026-01-09 14.59.50.jpeg"
    token = session.restaurant.get_bot_token()
    bot = Bot(token=token)

    with open(photo_url, "rb") as photo:
        input_file = InputFile(photo)

        bot.send_photo(
            chat_id=session.telegram_user.telegram_id,
            caption="🎉 Your payment has been received! Thank you for choosing our service! 🍽️😊",
            photo=input_file
        )



# tasks.py
from django.utils import timezone
from telegram.error import RetryAfter


@shared_task
def send_weekly_reminder():

    restaurants = list(
        Restaurant.objects
        .filter(is_bot_active=True, is_accepting_orders=True).only('rid')
        .values_list('rid', flat=True)
    )

    restaurant_chunk_size = 20

    for index, i in enumerate(range(0, len(restaurants), restaurant_chunk_size)): # [0, 10, 20, 30, 40, 50, 60, 70, 80, 90, len(restaurants)]
        restaurant_batch = restaurants[i:i + restaurant_chunk_size]
        
        logger.info(f"Processing batch {index + 1}: {restaurant_batch}")

        for rid in restaurant_batch:
            _send_weekly_reminder_to_restaurant.delay(rid)


@shared_task(bind=True, max_retries=3, rate_limit="20/s")
def _send_weekly_reminder_to_restaurant(self, rid):
    restaurant = Restaurant.objects.filter(rid=rid).only('bot_token').first()
    
    # Get the bot object for the restaurant
    bot = Bot(token=restaurant.get_bot_token())

    # membership = restaurant.restaurantmembership_set.filter(is_active=True).select_related('user')
    # membership = RestaurantMembership.objects.filter(restaurant=restaurant, is_active=True).select_related('user')
    # membership = RestaurantMembership.objects.filter(restaurant__rid=rid, is_active=True).select_related('user')
    # users = TelegramUser.objects.filter(restaurantmembership__restaurant__rid=rid, restaurantmembership__is_active=True).distinct()
    
    users = list(
        TelegramUser.objects.filter(
            users__restaurant=restaurant,      # ← Use 'users' (related_name)
            users__is_active=True              # ← Use 'users'
        )
        .order_by('id')
        .values_list('telegram_id', flat=True)
    )

    chunk_size = 20

    for i in range(0, len(users), chunk_size): # [0, 20, 40, 60, 80, 100..., len(users)]
        telegram_ids_batch = users[i:i + chunk_size]

        for telegram_id in list(telegram_ids_batch):
            try:
                bot.send_message(
                    chat_id=telegram_id,
                    text="⏰ Weekly Reminder: Don't forget to check your orders and update your menu! 🍽️📋"
                )

            except RetryAfter as e:
                logger.warning(f"Rate limit hit for {telegram_id}, retrying after {e.timeout} seconds...")
                raise self.retry(exc=e, countdown=e.timeout + 2)
            
            except Exception as e:
                logger.error(f"Failed to send reminder to {telegram_id}: {e}")
                raise self.retry(exc=e, countdown=2)

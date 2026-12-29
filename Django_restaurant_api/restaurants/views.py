from calendar import weekday
from decimal import Decimal
from .throttles import TelegramWhatsappScopedThrottle
from .models import DineInSessionParticipant, Restaurant, DineInOTPSession, RestaurantDeliveryOpeningHours, RestaurantMembership
from rest_framework.decorators import api_view
from rest_framework.response import Response
from django.conf import settings
from django.utils import timezone
from orders.models import Category
from rest_framework import status
from django.shortcuts import get_object_or_404
import logging
from userAuths.models import TelegramUser
from django.shortcuts import render
from django.db import IntegrityError, transaction, OperationalError
from rest_framework.views import APIView
from django.db.models import Q
import redis
from .tasks import retry_join_notification, notify_host_whatsapp, notify_host_telegram
# views.py
from django.http import StreamingHttpResponse
import json
import time

logger = logging.getLogger(__name__)
redis_client = redis.Redis.from_url(settings.REDIS_URL)


@api_view(["GET"])
def get_restaurant_internal(request, platform, rid=None):

    # 🔐 INTERNAL SECURITY
    api_key = request.headers.get("X-INTERNAL-API-KEY")
    if api_key != settings.INTERNAL_API_KEY:
        return Response({"error": "unauthorized"}, status=403)
    
    phone_id = request.headers.get("X-PHONE-ID") 
    page_id = request.headers.get("X-PAGE-ID")
    ig_business_id = request.headers.get("X-IG-BUSINESS-ID")

    if not platform:
        return Response({"error": "Wrong data"}, status=404)
    
    platform = platform.lower()

    if platform in ['telegram', 'whatsapp2']:
        restaurant = Restaurant.objects.filter(rid=rid).first()
    elif platform == 'whatsapp':
        restaurant = Restaurant.objects.filter(whatsapp_phone_number_id=phone_id).first()
    elif platform == "facebook":
        restaurant = Restaurant.objects.filter(facebook_page_id=page_id).first()
    else:
        return Response({"error": "platform not found"}, status=404)
    
    # elif platform == "instagram":
    #     restaurant = Restaurant.objects.filter(instagram_business_account_id=ig_business_id).first()

    # ✅ CHECK FIRST BEFORE ACCESSING
    if not restaurant:
        return Response({}, status=404)
    
    print('restaurant data: ', restaurant.rid)
    print('restaurant name: ', restaurant.name)

    if not restaurant:
        return Response({}, status=404)
        
    # 👉 This returns an integer from 0 to 6
    day_of_week = timezone.now().weekday()  # Get current day of week (0=Monday, 6=Sunday)
    
    delivery_opening_hours = restaurant.delivery_opening_hours.filter(
        day_of_week=day_of_week
    ).first()

    open_time = delivery_opening_hours.open_time if delivery_opening_hours else None
    close_time = delivery_opening_hours.close_time if delivery_opening_hours else None

    data = {

        # Telegram specific fields
        "rid": restaurant.rid,
        "bot_token": restaurant.get_bot_token(),  # ✅ REQUIRED
        "bot_name": restaurant.name,
        "image": restaurant.image.url if restaurant.image else None,
        "webhook_secret_token": str(restaurant.webhook_secret_token),
        "is_bot_active": restaurant.is_bot_active,
        "is_accepting_orders": restaurant.is_accepting_orders,
        
        # General Fields
        "service_mode": restaurant.service_mode,
        "business_type": restaurant.business_type,
        "max_tables": restaurant.max_tables,
        "open_time": open_time,
        "close_time": close_time,
        "time_zone": restaurant.timezone,
        "vendor_type": restaurant.vendor_type,
        "is_closed": delivery_opening_hours.is_closed if delivery_opening_hours else None,
        'kitchen_chat_id': restaurant.kitchen_chat_id,

        # WhatsApp Specifics
        "wa_token": restaurant.whatsapp_access_token, # Your EncryptedField
        "wa_phone_id": restaurant.whatsapp_phone_number_id,
        "wa_waba_id": restaurant.whatsapp_business_account_id,
        "is_wa_active": restaurant.is_whatsapp_active,

        # Facebook
        "fb_token": restaurant.facebook_page_access_token,
        "fb_page_id": restaurant.facebook_page_id,
        "is_fb_active": restaurant.is_facebook_active,

        # # Instagram
        # "ig_token": restaurant.instagram_access_token,
        # "ig_business_id": restaurant.instagram_business_account_id,
        # "ig_username": restaurant.instagram_username,
        # "is_ig_active": restaurant.is_instagram_active,
    }

    print("data: ", data)

    return Response(data)


# 📅 Mapping (VERY IMPORTANT)

# timezone.now().weekday() returns:
# | Value | Day       |
# | ----- | --------- |
# | 0     | Monday    |
# | 1     | Tuesday   |
# | 2     | Wednesday |
# | 3     | Thursday  |
# | 4     | Friday    |
# | 5     | Saturday  |
# | 6     | Sunday    |




from telegram import Bot, ChatMember
from telegram.error import TelegramError

def is_user_in_group(chat_id: int, user_id: int, bot_token: str) -> bool:
    bot = Bot(token=bot_token)
    try:
        member = bot.get_chat_member(chat_id=chat_id, user_id=user_id)
        print("member data: ", member)
        return member.status in (
                ChatMember.CREATOR,
                ChatMember.ADMINISTRATOR,
                ChatMember.MEMBER,
            )
    
    except TelegramError:
        return False
    except Exception as e:
        return False


class GenerateOTPForTableAPIView(APIView):
    """
    Step 2: Waiter generates OTP for a table
    POST /api/dine-in/generate-otp/
    """

    def post(self, request):
        waiter_telegram_id = request.data.get('waiter_telegram_id')
        restaurant_id = request.data.get('restaurant_id')
        table_number = request.data.get('table_number')
        waiter_username = request.data.get('waiter_username')

        if not all([waiter_username, waiter_telegram_id, restaurant_id, table_number]):
            return Response({
                "error": "Missing required fields"
            }, status=status.HTTP_400_BAD_REQUEST)

        restaurant = get_object_or_404(Restaurant, rid=restaurant_id)

        is_group_member = is_user_in_group(restaurant.kitchen_chat_id, waiter_telegram_id, restaurant.bot_token)
        print("is_group_member: ", is_group_member)
        
        if not is_group_member:
            return Response({
                "success": False,
                "error": "❌ Failed to generate OTP. Please try again.",
            }, status=status.HTTP_400_BAD_REQUEST)

        now = timezone.now()

        # 🔥 CHECK 1: Is this table actively occupied?
        is_verified = DineInOTPSession.objects.filter(
            restaurant=restaurant,
            table_number=table_number,
            status='verified',
        ).exists()

        if is_verified:
            return Response({
                "success": False,
                "error": f"Table {table_number} is currently occupied. Please wait for the session to finish.",
                "code": "TABLE_IN_USE"
            }, status=status.HTTP_409_CONFLICT)

        # 🔥 CHECK 2: Is there a live pending OTP?
        has_active_otp = DineInOTPSession.objects.filter(
            restaurant=restaurant,
            table_number=table_number,
            status='pending',
            otp_expires_at__gt=now,
        ).exists()

        if has_active_otp:
            return Response({
                "success": False,
                "error": f"Table {table_number} already has an active OTP. Please use it or wait for expiry.",
                "code": "ACTIVE_OTP_EXISTS"
            }, status=status.HTTP_409_CONFLICT)

        # ✅ CLEANUP: Mark all expired pending sessions as 'expired'
        with transaction.atomic():
            expired_count = DineInOTPSession.objects.filter(
                restaurant=restaurant,
                table_number=table_number,
                status='pending',
                otp_expires_at__lt=now,
            ).update(status='expired')

            if expired_count > 0:
                logger.info(
                    f"Cleaned up {expired_count} expired OTP session(s) "
                    f"for Table {table_number} at {restaurant.name}"
                )

            # ✅ Now create the fresh session
            dine_session = DineInOTPSession.create_session(
                restaurant=restaurant,
                table_number=table_number,
                waiter_telegram_id=waiter_telegram_id,
                waiter_username=waiter_username,
            )

            otp = dine_session.generate_otp()

        logger.info(f"OTP generated for Table {table_number} by waiter {waiter_telegram_id}")

        return Response({
            "success": True,
            # "session_id": session.session_id,
            "otp_code": otp,
            "expires_in": 60,
            "waiter_username": dine_session.waiter_username or "waiter",
            "message": f"OTP {otp} generated for Table {table_number}"
        }, status=201)

    


class VerifyOTPAPIView(APIView):
    """
    Step 3: Customer verifies OTP
    POST /api/dine-in/verify-otp/
    """

    throttle_classes = [TelegramWhatsappScopedThrottle]
    throttle_scope = "kitchen_otp"

    def post(self, request):

        user_id = request.data.get('user_id')
        restaurant_id = request.data.get('restaurant_id')
        otp_code = request.data.get('otp_code')
        platform = (request.data.get('platform') or "").lower()

        if not all([user_id, restaurant_id, otp_code]):
            return Response({"error": "Missing required fields"}, status=400)

        print("user resolution")
        # ---------------- USER RESOLUTION ----------------
        if platform == "telegram":
            active_user = TelegramUser.objects.filter(telegram_id=user_id).first()
            print("telegram active user: ", active_user)
        elif platform == "whatsapp":
            active_user = TelegramUser.objects.filter(whatsapp_id=user_id).first()
            print("whatsapp active user: ", active_user)

        else:
            return Response({"error": "Invalid platform"}, status=status.HTTP_400_BAD_REQUEST)
        
        if not active_user:
            return Response({"error": "User not registered"}, status=status.HTTP_404_NOT_FOUND)        

        # Check membership
        if not RestaurantMembership.objects.filter(
            customer_user=active_user,
            restaurant__rid=restaurant_id
        ).exists():
            return Response({"error": "User not linked to this restaurant"}, status=status.HTTP_403_FORBIDDEN)
       
        print("i am a member.......")
        # ---------------- OTP VERIFICATION ----------------
        try:
            with transaction.atomic():

                dine_session = (
                    DineInOTPSession.objects.select_related('restaurant')
                    .select_for_update()
                    .filter(
                        restaurant__rid=restaurant_id,
                        otp_code=otp_code,
                        status='pending',
                        otp_expires_at__gt=timezone.now()
                    )
                    .order_by('-created_at')
                    .first()
                )

                if not dine_session:
                    return Response({"error": "Invalid or expired OTP"}, status=400)

                if dine_session.status != "pending":
                    return Response({"error": "Session already used"}, status=400)

                if dine_session.user is not None:
                    return Response({"error": "This OTP has already being used"}, status=400)

                if dine_session.waiter_telegram_id is None:
                    return Response({"error": "Invalid session"}, status=400)

                # Verify the table session for the host
                dine_session.verify(active_user=active_user, platform=platform)

                # Create the host as an accepted participant so the host also has
                # a participant_uuid capability token for dine-in ordering.
                host_participant = DineInSessionParticipant.objects.create(
                    session=dine_session,
                    user=active_user,
                    status='accepted',
                    is_host=True,
                    platform=platform,
                    resolved_at=timezone.now(),
                )

        except Exception:
            return Response({"error": "Server error"}, status=500)
        
        # Send the table session link to the host user
        try:
            join_link = f"{settings.NGROK_DJANGO}/restaurants/join/{dine_session.session_token}/"

            message = (
                f"You're verified at Table {dine_session.table_number}, {dine_session.restaurant.name}.\n\n"
                f"Share this link with your friends so they can join:\n{join_link}"
            )
            if platform == "telegram":
                send_host_telegram_message(chat_id=user_id, session=dine_session, message=message)
            elif platform == "whatsapp":
                send_host_whatsapp_message(recipient_id=user_id, session=dine_session, message=message)
        except Exception:
            logger.warning(f"Failed to send join link for session {dine_session.session_id}", exc_info=True)
            # don't fail the request — customer is still verified, just missed the link message

        return Response({
            "success": True,
            "message": f"Verified! You are at Table {dine_session.table_number}",
            "table_number": dine_session.table_number,
            "waiter_name": dine_session.waiter_username or "waiter",
            "participant_uuid": host_participant.participant_uuid,
            "is_host": host_participant.is_host,
        })

verify_otp_api_view = VerifyOTPAPIView.as_view()


import requests
from django.conf import settings


def send_host_telegram_message(chat_id, session, message):

    url = f"https://api.telegram.org/bot{session.restaurant.bot_token}/sendMessage"

    payload = {
        "chat_id": chat_id,
        "text": message,
    }
    response = requests.post(url, json=payload, timeout=30)
    response.raise_for_status()
    return response.json()


def send_host_whatsapp_message(recipient_id, session, message):

    url = f"https://graph.facebook.com/v19.0/{session.restaurant.whatsapp_phone_number_id}/messages"
    headers = {"Authorization": f"Bearer {session.restaurant.whatsapp_access_token}"}
    
    payload = {
        "messaging_product": "whatsapp",
        "to": recipient_id,
        "type": "text",
        "text": {
            "body": message
        }
    }
    response = requests.post(url, json=payload, headers=headers, timeout=30)
    response.raise_for_status()
    return response.json()


def join_landing_redirect(request, session_token):
    dine_session = get_object_or_404(DineInOTPSession, session_token=session_token, status='verified')
    
    # Remove @ if it exists
    bot_username = dine_session.restaurant.bot_username
    if bot_username and bot_username.startswith('@'):
        bot_username = bot_username[1:]  # Remove the @
    
    context = {
        'table_number': dine_session.table_number,
        'restaurant_name': dine_session.restaurant.name,
        'whatsapp_link': f"https://wa.me/{dine_session.restaurant.whatsapp_business_phone}?text=join_{session_token}",
        'telegram_link': f"https://t.me/{bot_username}?start=join_{session_token}",
    }
    
    return render(request, 'restaurant/join_landing.html', context)




class RequestJoinTableAPIView(APIView):
    """
    POST /restaurant/dine-in/request-join/
    Called when a guest taps the host's shared link.
    """

    def post(self, request):
        user_id = request.data.get('user_id')
        restaurant_id = request.data.get('restaurant_id')
        session_token = request.data.get('session_token')
        platform = (request.data.get('platform') or "").lower()
        idempotency_key = request.data.get('idempotency_key')

        # Smart fallback: browser requests have no session_token in body
        if session_token is None:
            session_token_bytes = redis_client.get(
                f"user_session_token:{restaurant_id}:{user_id}"
            )
            if session_token_bytes:
                session_token = session_token_bytes.decode()
        else:
            # Internal security for Telegram/WhatsApp bot requests
            api_key = request.headers.get("X-INTERNAL-API-KEY")
            if api_key != settings.INTERNAL_API_KEY:
                return Response({"error": "unauthorized"}, status=403)

        if not all([user_id, session_token, platform, restaurant_id]):
            return Response({"error": "Missing required fields"}, status=400)

        if platform == "telegram":
            active_user = TelegramUser.objects.filter(telegram_id=user_id).first()
        elif platform == "whatsapp":
            active_user = TelegramUser.objects.filter(whatsapp_id=user_id).first()
        else:
            return Response({"error": "Invalid platform"}, status=400)

        if not active_user:
            return Response({"error": "User not registered"}, status=404)

        restaurant = get_object_or_404(Restaurant, rid=restaurant_id)

        if not RestaurantMembership.objects.filter(
            customer_user=active_user,
            restaurant__rid=restaurant_id,
        ).exists():
            return Response(
                {"error": "User not linked to this restaurant"},
                status=status.HTTP_403_FORBIDDEN,
            )

        # Idempotency check (Redis cache; safe read)
        if idempotency_key:
            idempotent_result = redis_client.get(f"join_idempotent:{idempotency_key}")
            if idempotent_result:
                return Response(json.loads(idempotent_result), status=200)

        # ─── FAST READ WITHOUT LOCK ───
        dine_session = (
            DineInOTPSession.objects
            .select_related('restaurant')
            .filter(
                session_token=session_token,
                restaurant=restaurant,
                status='verified',
            )
            .first()
        )

        if not dine_session:
            return Response({"error": "Session not found or not verified"}, status=404)

        # Host protection
        if dine_session.user == active_user:
            print("echendujosh: ", active_user)
            response_data = {
                "success": True,
                "status": "accepted",
                "message": "You are already the host of this table",
                "participant_uuid": None,
                "table_number": dine_session.table_number,
            }
            self._cache_idempotency(idempotency_key, response_data)
            return Response(response_data, status=200)

        # Already pending / accepted → return existing UUID and reseed Redis
        existing = (
            DineInSessionParticipant.objects
            .filter(
                session=dine_session,
                user=active_user,
                status__in=['pending', 'accepted'],
            )
            .only('participant_uuid', 'status')
            .first()
        )

        if existing:
            response_data = {
                "success": True,
                "status": existing.status,
                "message": (
                    "Request already pending"
                    if existing.status == 'pending'
                    else "You are already part of this table"
                ),
                "participant_uuid": existing.participant_uuid,
                "table_number": dine_session.table_number,
            }
            self._safe_redis_join_status(
                existing.participant_uuid,
                existing.status,
                dine_session.table_number,
            )
            self._cache_idempotency(idempotency_key, response_data)
            return Response(response_data, status=200)

        # ─── NARROW ATOMIC: LOCK + WRITE ───
        participant = None
        is_new_participant = False
        participant_uuid = None
        status_value = 'pending'

        try:
            with transaction.atomic():
                dine_session_locked = (
                    DineInOTPSession.objects
                    .select_for_update(of=('self',))
                    .only('id', 'table_number')
                    .get(id=dine_session.id)
                )

                existing_locked = (
                    DineInSessionParticipant.objects
                    .filter(
                        session=dine_session_locked,
                        user=active_user,
                        status__in=['pending', 'accepted'],
                    )
                    .only('participant_uuid', 'status')
                    .first()
                )

                if existing_locked:
                    participant_uuid = existing_locked.participant_uuid
                    status_value = existing_locked.status
                else:
                    participant = DineInSessionParticipant.objects.create(
                        session=dine_session_locked,
                        user=active_user,
                        status='pending',
                        platform=platform,
                        is_host=False,
                    )
                    is_new_participant = True
                    participant_uuid = participant.participant_uuid
                    status_value = 'pending'

                    def _write_join_redis(p_uuid=participant_uuid, t_num=dine_session_locked.table_number):
                        self._safe_redis_join_status(p_uuid, 'pending', t_num)

                    transaction.on_commit(_write_join_redis)

        except IntegrityError:

            # Unique active constraint raced in — fetch existing and return directly.
            # Do NOT fall through to notification code.
            try:
                existing = (
                    DineInSessionParticipant.objects
                    .filter(
                        session=dine_session,
                        user=active_user,
                        status__in=['pending', 'accepted'],
                    )
                    .only('participant_uuid', 'status')
                    .first()
                )

            except Exception as query_err:
                logger.exception(f"Fallback query after IntegrityError failed: {query_err}")
                return Response({"error": "Server error"}, status=500)

            if not existing or not existing.participant_uuid:
                logger.error(
                    f"IntegrityError but no active participant found for session {dine_session.id}, user {active_user.id}"
                )
                return Response(
                    {"error": "Could not process join request. Please try again."},
                    status=409,
                )

            response_data = {
                "success": True,
                "status": existing.status,
                "message": (
                    "Request already pending"
                    if existing.status == 'pending'
                    else "You are already part of this table"
                ),
                "participant_uuid": existing.participant_uuid,
                "table_number": dine_session.table_number,
            }
            self._safe_redis_join_status(
                existing.participant_uuid,
                existing.status,
                dine_session.table_number,
            )
            self._cache_idempotency(idempotency_key, response_data)
            return Response(response_data, status=200)

        except Exception as e:
            logger.exception(f"Error processing join request: {e}")
            return Response({"error": "Server error"}, status=500)

        
        # ─── Only newly created participant triggers notification ───
        if is_new_participant and participant and participant.status == 'pending':
            notification_sent = self._send_notification_with_retry(
                session=dine_session,
                participant=participant,
                active_user=active_user,
                platform=platform,
                max_retries=3,
            )
            if not notification_sent:
                retry_join_notification.delay(
                    participant.id, dine_session.id, active_user.id, platform
                )
                logger.warning(
                    f"Notification failed for participant {participant.id}, queued for retry"
                )

        response_data = {
            "success": True,
            "message": (
                "Request sent. Waiting for host to accept."
                if status_value == 'pending'
                else "You are already part of this table"
            ),
            "participant_uuid": participant_uuid,
            "table_number": dine_session.table_number,
        }
        self._cache_idempotency(idempotency_key, response_data)
        return Response(response_data, status=201 if is_new_participant else 200)


    # ─── helpers (no transaction dependency) ───
    def _safe_redis_join_status(self, participant_uuid, status_value, table_number):
        if not participant_uuid:
            return
        try:
            redis_client.set(
                f"join:{participant_uuid}",
                json.dumps({
                    "status": status_value,
                    "participant_uuid": participant_uuid if status_value != 'declined' else None,
                    "table_number": table_number,
                }),
                ex=86400,
            )
        except Exception as redis_err:
            logger.warning(f"Redis join write failed for {participant_uuid}: {redis_err}")

    def _cache_idempotency(self, idempotency_key, response_data):
        if not idempotency_key:
            return
        try:
            redis_client.setex(
                f"join_idempotent:{idempotency_key}",
                3600,
                json.dumps(response_data),
            )
        except Exception as redis_err:
            logger.warning(f"Redis idempotency write failed: {redis_err}")

    def _send_notification_with_retry(self, session, participant, active_user, platform, max_retries=3):
        for attempt in range(max_retries):
            try:
                if platform == "telegram":
                    notify_host_telegram(
                        chat_id=session.user.telegram_id,
                        text=(
                            f"{active_user.username} wants to be verified at "
                            f"Table {session.table_number}\n\nplatform: {platform}"
                        ),
                        participant_id=participant.id,
                        session=session,
                    )
                elif platform == "whatsapp":
                    notify_host_whatsapp(
                        recipient_id=session.user.whatsapp_id,
                        text=(
                            f"{active_user.username} wants to be verified at "
                            f"Table {session.table_number}\n\nplatform: {platform}"
                        ),
                        participant_id=participant.id,
                        session=session,
                    )
                logger.info(f"Notification sent successfully (attempt {attempt + 1})")
                return True

            except Exception as e:
                logger.warning(f"Notification attempt {attempt + 1} failed: {e}")
                if attempt < max_retries - 1:
                    time.sleep(2 ** attempt)
                else:
                    return False
        return False


request_to_join_table_api_view = RequestJoinTableAPIView.as_view()



class RespondToJoinRequestAPIView(APIView):
    """
    POST /api/dine-in/respond-join-request/
    """

    def post(self, request):
        host_user_id = request.data.get('host_user_id')
        participant_id = request.data.get('participant_id')
        action = (request.data.get('action') or "").lower()
        platform = (request.data.get('platform') or "").lower()

        if not all([host_user_id, participant_id, action]):
            return Response({"success": False, "error": "Missing required fields", "code": "MISSING_FIELDS"}, status=400)

        if platform not in ('telegram', 'whatsapp'):
            return Response({"success": False, "error": "Invalid platform", "code": "INVALID_PLATFORM"}, status=400)

        if action not in ('accept', 'decline'):
            return Response({"success": False, "error": "Invalid action", "code": "INVALID_ACTION"}, status=400)

        # ─── 1. FAST READ WITHOUT LOCK ───
        participant = (
            DineInSessionParticipant.objects
            .select_related('session', 'session__user', 'user')
            .filter(id=participant_id)
            .first()
        )

        if not participant:
            return Response({"success": False, "error": "Request not found", "code": "NOT_FOUND"}, status=404)

        if participant.is_host:
            return Response({
                "success": False,
                "error": "Host participant cannot be accepted, declined, or removed.",
                "code": "HOST_PROTECTED",
            }, status=403)

        if participant.status != 'pending':
            return Response({
                "success": False,
                "error": f"Request already {participant.status}",
                "code": "ALREADY_RESOLVED",
                "status": participant.status,
            }, status=409)

        dine_session = participant.session

        if not dine_session.user:
            return Response({"success": False, "error": "Session host is missing.", "code": "SESSION_INVALID"}, status=400)

        # ─── 2. VERIFY HOST IDENTITY ───
        is_host = False
        if platform == 'telegram':
            is_host = dine_session.user.telegram_id == int(host_user_id)
        elif platform == 'whatsapp':
            is_host = str(dine_session.user.whatsapp_id) == str(host_user_id)

        if not is_host:
            return Response({
                "success": False,
                "error": "Only the host can respond to this request",
                "code": "NOT_HOST",
            }, status=403)

        # ─── 3. NARROW ATOMIC: LOCK + RE-CHECK + WRITE ───
        try:
            with transaction.atomic():
                locked_participant = (
                    DineInSessionParticipant.objects
                    .select_for_update(of=('self',))
                    .select_related('session')
                    .get(id=participant_id)
                )

                # Re-check under lock
                if locked_participant.is_host:
                    return Response({
                        "success": False,
                        "error": "Host participant cannot be modified.",
                        "code": "HOST_PROTECTED",
                    }, status=403)

                if locked_participant.status != 'pending':
                    return Response({
                        "success": False,
                        "error": f"Request already {locked_participant.status}",
                        "code": "ALREADY_RESOLVED",
                        "status": locked_participant.status,
                    }, status=409)

                if action == 'accept':
                    locked_participant.accept()
                    redis_payload = {
                        "status": "accepted",
                        "participant_uuid": locked_participant.participant_uuid,
                        "table_number": dine_session.table_number,
                    }
                else:
                    locked_participant.decline()
                    redis_payload = {
                        "status": "declined",
                        "participant_uuid": None,
                        "table_number": dine_session.table_number,
                    }

                participant_uuid = locked_participant.participant_uuid

                # Redis ONLY after commit, isolated from DB outcome
                def _push_redis():
                    try:
                        redis_client.set(
                            f"join:{participant_uuid}",
                            json.dumps(redis_payload),
                            ex=86400,
                        )
                    except Exception as redis_err:
                        logger.warning(f"Redis write failed for {participant_uuid}: {redis_err}")

                transaction.on_commit(_push_redis)

        except IntegrityError:
            return Response({
                "success": False,
                "error": "A participant record already exists for this user and session.",
                "code": "ACTIVE_CONFLICT",
            }, status=409)

        except Exception as e:
            logger.exception(f"Error applying action: {e}")
            return Response({"success": False, "error": "Server error", "code": "SERVER_ERROR"}, status=500)

        return Response({
            "success": True,
            "status": participant.status,
            "user": participant.user.username or participant.user.telegram_id,
        }, status=200)


respond_to_join_api_view = RespondToJoinRequestAPIView.as_view()



def sse_join_status(request, participant_uuid):
    def event_stream():
        last_status = None

        while True:
            try:
                join_data_bytes = redis_client.get(f"join:{participant_uuid}")

                if join_data_bytes is None:
                    event_data = {'participant': None, 'error': 'No join request found'}
                    yield f"data: {json.dumps(event_data)}\n\n"
                    break

                join_data = json.loads(join_data_bytes.decode())
                status = join_data.get('status')

                if status != last_status:
                    last_status = status
                    event_data = {
                        'status': status,
                        'participant_uuid': join_data.get('participant_uuid'),
                        'table_number': join_data.get('table_number'),
                    }
                    yield f"data: {json.dumps(event_data)}\n\n"

                    if status in ['accepted', 'declined']:
                        break

                time.sleep(1)

            except Exception as e:
                logger.error(f"SSE error: {e}")
                yield f"data: {json.dumps({'error': str(e)})}\n\n"
                break

    response = StreamingHttpResponse(event_stream(), content_type='text/event-stream')
    response['Cache-Control'] = 'no-cache'
    response['X-Accel-Buffering'] = 'no'
    return response

import hashlib
import hmac
from urllib.parse import unquote
from django.conf import settings
from restaurants.models import DineInSessionParticipant, Restaurant, DineInOTPSession
from rest_framework.authentication import BaseAuthentication
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.response import Response  # ✅ CORRECT
from rest_framework import status
import json




def verify_telegram_init_data(init_data: str, restaurant):
    """
    Verifies Telegram Web App init_data according to Telegram docs.
    Returns (is_valid, data_dict).
    """

    if not init_data:
        return False, {}
    
    try:
        parsed_data = {}
        
        # Step 1: Parse key=value pairs
        for item in init_data.split("&"):
            key, value = item.split("=", 1)
            parsed_data[key] = value

        # Step 2: Extract Telegram's hash
        received_hash = parsed_data.pop("hash", None)
        if not received_hash:
            return False, {}

        # Step 3: Build the data_check_string with URL-decoded values
        data_check_string = "\n".join(
            f"{key}={unquote(value)}" for key, value in sorted(parsed_data.items())
        )

        # Step 4: First HMAC (key=WebAppData, message=BOT_TOKEN)
        secret_key = hmac.new(
            key=b"WebAppData",
            msg=restaurant.get_bot_token().encode(),
            digestmod=hashlib.sha256
        ).digest()

        # Step 5: Second HMAC (key=secret_key, message=data_check_string)
        calculated_hash = hmac.new(
            secret_key,
            data_check_string.encode(),
            hashlib.sha256
        ).hexdigest()

        if calculated_hash != received_hash:
            return False, {}

        # print("Received hash:", received_hash)
        # print("Calculated hash:", calculated_hash)
        # print("Data check string:", repr(data_check_string))
        # print("Secret key (hex):", secret_key.hex())

        # Step 6: Return validation result
        return calculated_hash == received_hash, {
            key: unquote(value) for key, value in parsed_data.items()
        }
    except Exception as e:
        return False, {}


# class TelegramWhatsappAuthentication(BaseAuthentication):

#     def authenticate(self, request):
#         session_id = request.data.get('session_id')
#         restaurant_id = request.parser_context["kwargs"].get("restaurant_id")
#         platform = (request.data.get('platform') or "").lower()
#         whatsapp_id = request.data.get("user_id")
#         mode = (request.data.get('mode') or "").lower()

#         if not all([restaurant_id, platform, mode]):
#             raise AuthenticationFailed("Missing session authentication data")

#         restaurant = Restaurant.objects.filter(rid=restaurant_id).only('business_type', 'bot_token').first()
#         if not restaurant:
#             raise AuthenticationFailed("Missing Restaurant")

#         # ========== WHATSAPP ==========
#         if platform == 'whatsapp':
#             if mode == 'dine_in' and session_id:
#                 session = DineInOTPSession.objects.filter(
#                     status='verified',
#                     session_id=session_id,
#                     restaurant=restaurant,
#                     participants__status='accepted',
#                     participants__pat_id='accepted',

#                 ).select_related('user', 'restaurant').first()

#                 if not session:
#                     raise AuthenticationFailed("Invalid session")

#                 # ✅ Guard against null user
#                 is_host = bool(session.user and session.user.whatsapp_id == whatsapp_id)
                
#                 is_participant = DineInSessionParticipant.objects.filter(
#                     session=session,
#                     user__whatsapp_id=whatsapp_id,
#                     status='accepted',
#                 ).exists()

#                 if not (is_host or is_participant):
#                     raise AuthenticationFailed("You are not part of this session")

#                 request.dine_session = session

#             request.whatsapp_user_id = whatsapp_id
#             return (whatsapp_id, None)

#         # ========== TELEGRAM ==========
#         if platform == 'telegram':
#             init_data = request.data.get("init_data")
#             is_valid, data = verify_telegram_init_data(init_data, restaurant)
#             if not is_valid:
#                 raise AuthenticationFailed("Invalid Telegram data")

#             user_data = json.loads(data["user"])
#             telegram_id = user_data.get("id")
#             if not telegram_id:
#                 raise AuthenticationFailed("Telegram user not found")

#             if mode == 'dine_in' and session_id:
#                 session = DineInOTPSession.objects.filter(
#                     status='verified',
#                     session_id=session_id,
#                     restaurant=restaurant,
#                     participants__status='accepted',
#                 ).select_related('user', 'restaurant').first()

#                 if not session:
#                     raise AuthenticationFailed("Invalid session")

#                 # ✅ Guard against null user
#                 is_host = bool(session.user and session.user.telegram_id == telegram_id)

#                 is_participant = session.participants.filter(
#                     user__telegram_id=telegram_id,
#                     status='accepted'
#                 ).exists()

#                 if not (is_host or is_participant):
#                     raise AuthenticationFailed("You are not part of this session")

#                 request.dine_session = session

#             request.telegram_user_id = telegram_id
#             return (telegram_id, None)

#         raise AuthenticationFailed("Unsupported platform")



class TelegramWhatsappAuthentication(BaseAuthentication):

    def authenticate(self, request):
        
        # Accept UUID from JSON body or header (products/categories use header)
        participant_uuid = (
            request.data.get('participant_uuid')
            or request.headers.get('X-Participant-UUID')
        )

        restaurant_id = request.parser_context["kwargs"].get("restaurant_id")
        platform = (request.data.get('platform') or "").lower()
        whatsapp_id = request.data.get("user_id")
        mode = (request.data.get('mode') or "").lower()
        # session_id = request.data.get('session_id')  # optional cross-check

        if not all([restaurant_id, platform, mode]):
            raise AuthenticationFailed("Missing session authentication data")

        restaurant = (
            Restaurant.objects
            .filter(rid=restaurant_id)
            .only('id', 'business_type', 'bot_token')
            .first()
        )
        if not restaurant:
            raise AuthenticationFailed("Missing Restaurant")

        # ========== WHATSAPP ==========
        if platform == 'whatsapp':
            if not whatsapp_id:
                raise AuthenticationFailed("Missing whatsapp user_id")

            if mode == 'dine_in':
                participant = self._get_dine_participant(
                    participant_uuid=participant_uuid,
                    restaurant=restaurant,
                    # session_id=session_id,
                    platform='whatsapp',
                    platform_user_id=str(whatsapp_id),
                )
                request.dine_participant = participant
                request.dine_session = participant.session

            request.whatsapp_user_id = whatsapp_id
            return (whatsapp_id, None)

        # ========== TELEGRAM ==========
        if platform == 'telegram':
            init_data = request.data.get("init_data")
            is_valid, data = verify_telegram_init_data(init_data, restaurant)
            if not is_valid:
                raise AuthenticationFailed("Invalid Telegram data")

            user_data = json.loads(data["user"])
            telegram_id = user_data.get("id")
            if not telegram_id:
                raise AuthenticationFailed("Telegram user not found")

            if mode == 'dine_in':
                participant = self._get_dine_participant(
                    participant_uuid=participant_uuid,
                    restaurant=restaurant,
                    # session_id=session_id,
                    platform='telegram',
                    platform_user_id=str(telegram_id),
                )
                request.dine_participant = participant
                request.dine_session = participant.session

            request.telegram_user_id = telegram_id
            return (telegram_id, None)

        raise AuthenticationFailed("Unsupported platform")

    # ------------------------------------------------------------
    # Shared dine-in participant authorization
    # ------------------------------------------------------------
    def _get_dine_participant(
        self, *, participant_uuid, restaurant, platform, platform_user_id
    ):
        if not participant_uuid:
            raise AuthenticationFailed({
                "error": "participant_uuid is required for dine-in.",
                "code": "NOT_ACCEPTED",
                "session": False,
            })

        participant = (
            DineInSessionParticipant.objects
            .select_related('session', 'session__restaurant', 'user')
            .filter(participant_uuid=participant_uuid)
            .first()
        )

        if not participant:
            raise AuthenticationFailed({
                "error": "Invalid participant token.",
                "code": "NOT_ACCEPTED",
                "session": False,
            })

        # Specific state checks
        if participant.status == 'removed':
            raise AuthenticationFailed({
                "error": "You were removed from this table.",
                "code": "PARTICIPANT_REMOVED",
                "session": False,
            })

        if participant.status != 'accepted':
            raise AuthenticationFailed({
                "error": "You are not accepted at this table.",
                "code": "NOT_ACCEPTED",
                "session": False,
            })

        dine_session = participant.session

        if dine_session.status != 'verified':
            raise AuthenticationFailed({
                "error": "Table session is no longer active.",
                "code": "SESSION_INVALID",
                "session": False,
            })

        if dine_session.restaurant_id != restaurant.id:
            raise AuthenticationFailed({
                "error": "Participant does not belong to this restaurant.",
                "code": "NOT_ACCEPTED",
                "session": False,
            })

        # Optional cross-check: if client also sent session_id, it must match
        # if session_id and session.session_id != session_id:
        #     raise AuthenticationFailed({
        #         "error": "Participant does not belong to this session.",
        #         "code": "SESSION_MISMATCH",
        #         "session": False,
        #     })

        # Verify participant.user matches the authenticated platform identity
        user = participant.user
        if platform == 'telegram':
            if not user or str(user.telegram_id) != platform_user_id:
                raise AuthenticationFailed({
                    "error": "Participant does not belong to this Telegram user.",
                    "code": "NOT_ACCEPTED",
                    "session": False,
                })
        elif platform == 'whatsapp':
            if not user or str(user.whatsapp_id) != platform_user_id:
                raise AuthenticationFailed({
                    "error": "Participant does not belong to this WhatsApp user.",
                    "code": "NOT_ACCEPTED",
                    "session": False,
                })

        return participant
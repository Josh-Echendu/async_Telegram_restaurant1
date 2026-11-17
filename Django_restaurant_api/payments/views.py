import hashlib
import hmac
import json
import logging
from sys import platform
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods
from django.shortcuts import get_object_or_404, render

from django.utils import timezone
from decimal import Decimal
from django.conf import settings

from .service import pos_payment_amounts, verify_vpay_webhook
from orders.models import CheckoutSession, OrderBatch
from rest_framework.views import APIView
from django.db import transaction
from restaurants.models import Restaurant, RestaurantMembership
from userAuths.models import TelegramUser
from rest_framework.response import Response  # ✅ CORRECT
from rest_framework import status  # ✅ CORRECT
from .models import POSConfig
from django.db.models import OuterRef, Subquery, Sum, Value, F
from decimal import Decimal, ROUND_HALF_UP
import math
from .service import calculate_payment_amounts, generate_transaction_reference

import requests
from .services.moniepoint import moniepoint_push_payment
from .services.opay import opay_push_and_wait      # When ready
from .services.palmpay import palmpay_push_and_wait    # When ready


logger = logging.getLogger(__name__)
import time
import json
import logging
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.http import JsonResponse, HttpResponseBadRequest
from django.views.decorators.csrf import csrf_exempt
from rest_framework.views import APIView

from orders.models import OrderBatch
from orders.models import CheckoutSession
from .service import verify_vpay_webhook

logger = logging.getLogger(__name__)

from django.db import transaction, IntegrityError

import redis
redis_client = redis.Redis.from_url(settings.REDIS_URL)

from django.http import HttpResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST


class VPayWebhookAPIView(APIView):

    def post(self, request, *args, **kwargs):
        """
        Handle VPay payment confirmation webhook.
        
        VPay sends a POST request when a payment is completed.
        We find the CheckoutSession by transactionref and mark everything as paid.
        """

        print("request data: ", request.data)
        if not verify_vpay_webhook(request):
            logger.warning("Webhook verification failed")
            return JsonResponse({'status': 'error', 'message': 'Invalid signature'}, status=403)

        for attempt in range(3):
            try:
                data = json.loads(request.body)
                logger.debug(f"Received VPay webhook data: {data}")

                transaction_ref = data.get('transactionref')
                transaction_status = data.get('transaction_status')  # Only for card
                amount_paid = data.get('amount')  # Amount in cents
                fee = data.get('fee')
                session_id = data.get('session_id')

                logger.info(
                    f"Webhook received: ref={transaction_ref}, "
                    f"status={transaction_status}, amount={amount_paid}"
                )

                # Step 1: Find the checkout session
                session = get_object_or_404(
                    CheckoutSession,
                    transaction_reference=transaction_ref
                )

                # Step 2: Determine if payment was successful
                is_successful = False

                if transaction_status is not None:  # This IS a card payment
                    is_successful = transaction_status == 'success'
                else:  # No transaction_status field = bank transfer
                    is_successful = True  # Bank transfer: webhook only fires on success

                if not is_successful:
                    logger.info(f"Payment failed for session {session.session_id}")
                    return JsonResponse({'status': 'ok', 'message': 'Recorded failed payment'})

                # Step 3: Verify amount matches expected (with tolerance for rounding)
                if session.expected_amount:
                    expected = float(session.expected_amount)
                    if amount_paid and abs(float(amount_paid) - expected) > 1.0:
                        logger.warning(
                            f"Amount mismatch for session {session.session_id}: "
                            f"expected={expected}, received={amount_paid}"
                        )
                        return JsonResponse({'status': 'error', 'message': 'Amount mismatch'}, status=400)

                with transaction.atomic():
                    # Step 4: Mark session and order batch as paid
                    session.payment_status = 'paid'
                    session.paid_at = timezone.now()
                    session.amount_received = amount_paid if amount_paid else None
                    session.is_active = False
                    session.bank_fee = fee if fee else None
                    session.bank_choice = 'vpay'
                    session.webhook_payload = data
                    session.save()

                    # Step 5: Update all OrderBatches in this session
                    updated_count = OrderBatch.objects.filter(
                        checkout_session=session
                    ).update(payment_status='paid')


                # Remove the user's active session from Redis
                if session.platform == 'telegram':
                    redis_key = f"telegram_dine_user_session:{session.restaurant.rid}:{session.telegram_user.telegram_id}"
                elif session.platform == 'whatsapp':
                    redis_key = f"whatsapp_dine_user_session:{session.restaurant.rid}:{session.telegram_user.whatsapp_id}"
                else:
                    redis_key = None

                if redis_key:
                    redis_client.delete(redis_key)

                logger.info(
                    f"Session {session.session_id} marked as paid. "
                    f"{updated_count} order batches updated."
                )

                # Step 6: Send kitchen notification for each paid order
                from orders.tasks import send_order_notifications

                paid_batches = session.session_batches.filter(
                    checkout_session=session,
                    payment_status='paid'
                )

                for batch in paid_batches:
                    if batch.restaurant and batch.telegram_user:
                        send_order_notifications.delay(
                            batch.restaurant.rid,
                            batch.bid,
                            batch.telegram_user.telegram_id,
                        )
                        logger.info(f"Kitchen notification queued for batch {batch.bid}")

                return JsonResponse({'status': 'ok', 'message': 'Payment recorded successfully'})

            except CheckoutSession.DoesNotExist:
                logger.error(f"CheckoutSession not found for transactionref: {transaction_ref}")
                return JsonResponse({'status': 'error', 'message': 'Session not found'}, status=404)

            except Exception as e:
                logger.exception(f"Webhook processing failed (attempt {attempt + 1}/3): {e}")
                if attempt < 2:
                    time.sleep(1)
                else:
                    return JsonResponse({'status': 'error', 'message': 'Internal error'}, status=500)

        return JsonResponse({'status': 'error', 'message': 'Internal error'}, status=500)


vpay_webhook_api_view = csrf_exempt(VPayWebhookAPIView.as_view())


def save_session_with_unique_reference(session, max_retries=3):
    """Save session with retry on transaction_reference collision."""
    for attempt in range(max_retries):
        with transaction.atomic():
            try:
                session.transaction_reference = generate_transaction_reference(session.session_id)
                session.save(update_fields=['transaction_reference'])
                return session
            except IntegrityError:
                if attempt == max_retries - 1:
                    raise
                # Generate a new reference and retry
                continue
    return session

import math # Ensure this is imported if used elsewhere



def dine_in_paymentview(request, restaurant_id, session_id, platform):
    """
    Handles dine-in payment. Renders payment page if unpaid, receipt if paid.
    """
    restaurant = get_object_or_404(Restaurant, rid=restaurant_id)
    
    # Remove the strict 'unpaid' filter so we can detect paid sessions too
    session = CheckoutSession.objects.filter(
        restaurant=restaurant,
        session_id=session_id,
        service_mode='dine_in',
        platform=platform,
    ).first()
    
    if not session:
        return HttpResponseBadRequest("No dine-in checkout session found.", status=400)
    
    # Calculate totals and get batches
    total_price = session.session_batches.aggregate(total=Sum('total_price'))['total'] or 0
    amounts = calculate_payment_amounts(total_price, 'dine_in', restaurant)
    print("amounts: ", amounts)
    batches = session.session_batches.order_by('-id')
    
    # 👇 CHECK IF ALREADY PAID
    if session.payment_status == 'paid':

        # Get the exact amount that was charged
        final_paid = session.amount_received or amounts['transfer_total']
        
        context = {
            "session": session,
            # 👇 EXACT FEE CALCULATION (Subtotal + Fee = Total)
            "fee_total": final_paid - total_price, 
            "total_price": total_price,
            "grand_total": amounts['grand_total'],
            "transfer_total": final_paid,
            "amount_paid": final_paid,
            "batches": batches,
            "paid_at": session.paid_at,
        }
        return render(request, "restaurant/dine_in_receipt.html", context)
    
    # IF UNPAID, render the original payment page
    session.payment_in_progress = True
    session.save(update_fields=['payment_in_progress'])
    
    context = {
        "session": session,
        "grand_total": amounts['grand_total'],

        # 👇 EXACT FEE CALCULATION (Subtotal + Fee = Total)
        "fee_total": amounts['transfer_total'] - total_price, 
        "transfer_total": amounts['transfer_total'],
        "total_price": total_price,
        "batches": batches.filter(payment_status='unpaid'),
    }
    
    return render(request, "restaurant/dine_in_payment.html", context)


class CreatePaymentSessionAPIView(APIView):

    def post(self, request):
        try:
            checkout_session_id = request.data.get('session_id')
            payment_method = request.data.get('payment_method')
            
            if not checkout_session_id or not payment_method:
                return Response({'error': 'Missing checkout_session_id or payment_method'}, status=status.HTTP_400_BAD_REQUEST)
            
            session = get_object_or_404(CheckoutSession, session_id=checkout_session_id, is_active=True, service_mode='dine_in')
            
            total_price = session.session_batches.aggregate(total=Sum('total_price'))['total'] or 0
            amounts = calculate_payment_amounts(total_price, 'dine_in', session.restaurant)
            
            if payment_method == 'card':
                return Response({'error': 'Card payment is not supported via DVA yet'}, status=status.HTTP_400_BAD_REQUEST)

            final_amount = amounts['transfer_total']
            bank_fee = amounts['transfer_fee']
            
            # 1. SET THE CONSTANTS
            SQUAD_DURATION = 300      # Squad's actual 30 minutes
            REDIS_TTL = 240           # 29 minutes (60s latency buffer)

            # CLEAR ANY EXISTING PAYMENT STATUS IN REDIS
            redis_client.delete(f"payment_status:{checkout_session_id}")
            
            redis_key = f"active_squad_account:{checkout_session_id}"
            cached_data = redis_client.get(redis_key)
            
            # 2. CHECK REDIS FOR AN EXISTING ACTIVE ACCOUNT
            if cached_data:
                cached_account = json.loads(cached_data.decode())
                
                if cached_account.get('expected_raw_total') == float(total_price):
                    created_at = cached_account.get('created_at')  # Now a float timestamp
                    
                    if created_at:

                        # 👇 SIMPLE FLOAT MATH
                        elapsed_seconds = time.time() - created_at
                        remaining_seconds = int(SQUAD_DURATION - elapsed_seconds)
                        
                        if remaining_seconds > 0:
                            print(f"🔁 Reusing existing Virtual Account. {remaining_seconds}s left.")
                            cached_account['expires_in_seconds'] = remaining_seconds
                            return Response(cached_account, status=status.HTTP_200_OK)
                        else:
                            print(f"🗑️ Cached account expired based on math. Deleting.")
                            redis_client.delete(redis_key)
                    else:
                        print(f"🔁 Reusing existing Virtual Account (fallback legacy).")
                        return Response(cached_account, status=status.HTTP_200_OK)
                else:
                    print(f"🗑️ Cart amount changed. Deleting old account.")
                    redis_client.delete(redis_key)
                    return Response({'error': 'Cart amount changed. Please refresh and try again.'}, status=status.HTTP_400_BAD_REQUEST)

            # 3. NO CACHED ACCOUNT -> GENERATE A NEW ONE
            session.vat_amount = amounts['vat']
            session.expected_amount = final_amount
            session.bank_fee = bank_fee
            session.transaction_type = 'transfer'
            
            session = save_session_with_unique_reference(session)
            session.save()
            
            # ===== SQUAD API INTEGRATION =====
            squad_url = "https://sandbox-api-d.squadco.com/virtual-account/initiate-dynamic-virtual-account"
            headers = {
                "Authorization": f"Bearer {settings.SQUAD_SECRET_KEY}",
                "Content-Type": "application/json"
            }
            
            payload = {
                "amount": int(final_amount * 100), # Squad expects kobo
                "transaction_ref": session.transaction_reference,
                "duration": SQUAD_DURATION,
                "email": 'customer@example.com'
            }
            
            squad_response = requests.post(squad_url, json=payload, headers=headers, timeout=15)
            squad_data = squad_response.json()
            print("squad data: ", squad_data)
            
            if squad_response.status_code != 200 or not squad_data.get('success'):
                return Response({'error': 'Failed to generate Virtual Account'}, status=status.HTTP_400_BAD_REQUEST)
            
            virtual_account = squad_data.get('data', {})
            
            # 4. PREPARE THE RESPONSE AND CACHE IT IN REDIS
            response_data = {
                'success': True,
                'transaction_reference': session.transaction_reference,
                'final_amount': float(final_amount),
                'bank_name': virtual_account.get('bank', 'GTBank'),
                'account_number': virtual_account.get('account_number'),
                'account_name': virtual_account.get('account_name', 'FORK & CO.'),
                'expires_in_seconds': SQUAD_DURATION, 
                'created_at': time.time(), # 👈 Just a simple float timestamp
                'expected_raw_total': float(total_price),
            }
            
            # Save to Redis for 1740 seconds (The 60s buffer)
            redis_client.setex(redis_key, REDIS_TTL, json.dumps(response_data))
            
            return Response(response_data, status=status.HTTP_200_OK)
            
        except Exception as e:
            print(f"Payment Session Error: {e}")
            return Response({'error': "Internal server error"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

create_payment_session = CreatePaymentSessionAPIView.as_view()



@csrf_exempt
@require_POST
def squad_webhook(request):
    try:
        # 1. Get signature from header
        signature = request.headers.get('x-squad-encrypted-body')
        if not signature:
            print("❌ Webhook rejected: Missing signature header")
            return HttpResponse(status=400)

        # 2. Parse payload
        payload = json.loads(request.body)
        transaction_ref = payload.get("transaction_reference")
        merchant_ref = payload.get("merchant_reference")
        amount_received = payload.get("amount_received")
        squad_status = payload.get("transaction_status", "").lower()

        if not all([transaction_ref, merchant_ref, amount_received]):
            print("❌ Webhook rejected: Missing required fields")
            return HttpResponse(status=400)

        # 3. Verify signature
        verification_data = {
            "transaction_reference": transaction_ref,
            "amount_received": amount_received,
            "merchant_reference": merchant_ref,
        }

        json_string = json.dumps(verification_data, separators=(',', ':'))
        expected_hash = hmac.new(
            settings.SQUAD_SECRET_KEY.encode('utf-8'),
            json_string.encode('utf-8'),
            hashlib.sha512
        ).hexdigest()

        if not hmac.compare_digest(expected_hash, signature):
            print("❌ Webhook rejected: Signature mismatch")
            return HttpResponse(status=401)

        messages = {
            "success": "Payment received successfully.",
            "mismatch": "We received the wrong amount. A refund has been processed. Please transfer the exact total.",
            "expired": "This account has expired. Any funds sent will be refunded."
        }

        # 4. Handle the status atomically — neat and unified
        if squad_status in ['success', 'mismatch', 'expired']:
            with transaction.atomic():
                session = (
                    CheckoutSession.objects
                    .select_for_update()
                    .filter(transaction_reference=merchant_ref)
                    .first()
                )

                if session:
                    session.webhook_payload = payload

                    if squad_status == 'success':
                        session.payment_status = 'paid'
                        session.payment_in_progress = False
                        session.paid_at = timezone.now()
                        session.amount_received = Decimal(amount_received)
                        session.is_active = False
                        session.bank_choice = 'gtb'
                        session.transaction_type = 'transfer'
                        session.save(update_fields=[
                            'payment_status', 'payment_in_progress', 
                            'webhook_payload', 'paid_at', 'amount_received',
                            'is_active', 'transaction_type', 'bank_choice'
                        ])
                        
                        # Update all OrderBatches in this session
                        updated_count = OrderBatch.objects.filter(
                            checkout_session=session
                        ).update(payment_status='paid')

                        # ✅ Update related dine_session separately
                        if session.dine_session:
                            session.dine_session.status = 'expired'
                            session.dine_session.save(update_fields=['status'])

                        # Remove the user's active session from Redis
                        if session.platform == 'telegram':
                            redis_key = f"telegram_dine_user_session:{session.restaurant.rid}:{session.telegram_user.telegram_id}"
                        elif session.platform == 'whatsapp':
                            redis_key = f"whatsapp_dine_user_session:{session.restaurant.rid}:{session.telegram_user.whatsapp_id}"
                        else:
                            redis_key = None

                        if redis_key:
                            redis_client.delete(redis_key)

                        logger.info(
                            f"Session {session.session_id} marked as paid. "
                            f"{updated_count} order batches updated."
                        )
                        
                    elif squad_status in ['mismatch', 'expired']:
                        
                        # Keep the session open but reset the in_progress flag so they can retry
                        session.payment_in_progress = True
                        session.save(update_fields=[
                            'payment_in_progress', 'webhook_payload'
                        ])

                    print(f"✅ Webhook received: {squad_status} for {merchant_ref}")

                    # PUSH ANY STATUS TO REDIS
                    redis_client.setex(
                        f"payment_status:{session.session_id}",
                        600,
                        json.dumps({
                            "status": squad_status,
                            "session_id": session.session_id,
                            "message": messages.get(squad_status, f"Payment {squad_status}.")
                        })
                    )

                    # Clear the cached active virtual account so a new one is generated if needed
                    redis_client.delete(f"active_squad_account:{session.session_id}")
                    
                    return HttpResponse(status=200)

                else:
                    print(f"⚠️ Session not found for merchant_ref {merchant_ref}")
                    return HttpResponse(status=200)

        # Any other status (PENDING, FAILED) — just acknowledge
        print(f"ℹ️ Unhandled status '{squad_status}' for {merchant_ref}")
        return HttpResponse(status=200)

    except json.JSONDecodeError:
        print("❌ Webhook rejected: Invalid JSON body")
        return HttpResponse(status=400)
    except Exception as e:
        print(f"❌ Webhook error: {e}")
        return HttpResponse(status=500)



from django.http import StreamingHttpResponse


def sse_payment_status(request, checkout_session_id):
    def event_stream():
        last_status = None
        
        while True:
            try:
                status_bytes = redis_client.get(f"payment_status:{checkout_session_id}")
                
                if status_bytes:
                    data = json.loads(status_bytes.decode())
                    status = data.get('status')
                    
                    # Only send if the status has changed
                    if status != last_status:
                        last_status = status
                        yield f"data: {json.dumps(data)}\n\n"
                        
                        # ONLY CLOSE THE CONNECTION FOR SUCCESS OR EXPIRED
                        if status in ['success', 'expired']:
                            break
                            
                        # If it's a mismatch, we do NOT break. 
                        # The loop continues, waiting for the customer to try again.
                            
                time.sleep(1)
                
            except Exception as e:
                print(f"SSE payment error: {e}")
                yield f"data: {json.dumps({'error': str(e)})}\n\n"
                break
    
    response = StreamingHttpResponse(event_stream(), content_type='text/event-stream')
    response['Cache-Control'] = 'no-cache'
    response['X-Accel-Buffering'] = 'no'
    return response


class RequeryPaymentStatusAPIView(APIView):
    def post(self, request):
        checkout_session_id = request.data.get('session_id')
        if not checkout_session_id:
            return Response({'error': 'Missing session_id'}, status=status.HTTP_400_BAD_REQUEST)

        session = get_object_or_404(CheckoutSession, session_id=checkout_session_id)

        # 1. Check local DB first (Webhook might have already processed it)
        if session.payment_status == 'paid':
            return Response({'status': 'success', 'message': 'Already paid'}, status=status.HTTP_200_OK)

        # 2. If unpaid, Re-query Squad
        squad_url = f"https://sandbox-api-d.squadco.com/virtual-account/get-dynamic-virtual-account-transactions/{session.transaction_reference}"
        headers = {
            "Authorization": f"Bearer {settings.SQUAD_SECRET_KEY}",
            "Content-Type": "application/json"
        }

        try:
            response = requests.get(squad_url, headers=headers, timeout=10)
            squad_data = response.json()
            print("squad data: ", squad_data)
            
            if response.status_code == 200 and squad_data.get('success'):
                rows = squad_data.get('data', {}).get('rows', [])
                
                # Parse the transaction attempts (latest first)
                latest_status = 'pending'
                amount_received = None

                # Look for success first, otherwise take the latest status
                for row in rows:
                    status_str = row.get('transaction_status', '').upper()
                    if status_str == 'SUCCESS':
                        latest_status = 'success'
                        amount_received = row.get('amount_received')
                        break
                    elif status_str in ['MISMATCH', 'EXPIRED'] and latest_status == 'pending':
                        latest_status = status_str.lower()

                # 3. Update DB & SSE if a terminal state was found
                if latest_status in ['success', 'mismatch', 'expired']:
                    process_squad_payment_status(session, latest_status, amount_received)
                    return Response({'status': latest_status}, status=status.HTTP_200_OK)

            # If still pending, just return pending
            return Response({'status': 'pending'}, status=status.HTTP_200_OK)

        except Exception as e:
            print(f"Re-query error: {e}")
            return Response({'error': 'Failed to re-query Squad'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

requery_payment_status = RequeryPaymentStatusAPIView.as_view()


class HandlePaymentSelection(APIView):

    @transaction.atomic
    def post(self, request, *args, **kwargs):
        
        session_id = request.data.get('session_id')
        payment_type = (request.data.get('payment_type') or "").lower()

        if not session_id:
            return Response({"error": "Missing session_id"}, status=400)
        
        if payment_type not in ['pos', 'cash']:
            return Response({"error": "Invalid payment type. Must be 'pos' or 'cash'"}, status=400)

        # ✅ Get session directly
        session = get_object_or_404(CheckoutSession, session_id=session_id, is_active=True, service_mode="dine_in")

        # ✅ Session already has user, restaurant, everything
        if payment_type == 'cash':
            session.transaction_type = "cash"
        elif payment_type == 'pos':
            session.transaction_type = "pos"

        final_amount = session.session_batches.filter(payment_status='unpaid').aggregate(
            total=Sum('total_price')
        )['total'] or Decimal('0.00')
        final_amount = final_amount.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

        session.expected_amount = final_amount
        session.vat_amount = math.ceil(final_amount * Decimal('0.075'))
        session.payment_in_progress = True
        session.save()

        # ✅ Get table number from latest order
        last_order = session.session_batches.latest('date_created')

        data = {
            "session_id": session.session_id,
            "table_number": last_order.dine_in_table_number,
            "restaurant_id": session.restaurant.rid,
            "total": final_amount,
            "vat": session.vat_amount,
            "grand_total": math.ceil(final_amount + session.vat_amount),
            "kitchen_chat_id": session.restaurant.kitchen_chat_id,
            "waiter_telegram_id": session.dine_session.waiter_telegram_id,
            "waiter_username": session.dine_session.waiter_username,
        }

        return Response({
            "success": True,
            "message": f"Payment type set to {payment_type} for session {session.session_id}",
            "data": data
        }, status=201)

handle_payment_selection_api_view = HandlePaymentSelection.as_view()


class SavePosCashAPIView(APIView):

    @transaction.atomic
    def post(self, request, *args, **kwargs):
        try:
            session_id = request.data.get('session_id')
            waiter_id = request.data.get('waiter_in_charge')
            payment_method = request.data.get('payment_method')

            if not session_id:
                return Response({"error": "Missing session_id"}, status=400)
            
            # ✅ Get session directly
            session = get_object_or_404(
                CheckoutSession.objects.select_related('dine_session'),
                session_id=session_id, 
                is_active=True, 
                service_mode='dine_in', 
                payment_in_progress=True
            )

            if payment_method == 'cash':
                session.transaction_type = 'cash'

            elif payment_method == 'pos':
                session.transaction_type = 'pos'

            # ✅ Mark as paid
            session.payment_status = 'paid'
            session.amount_received = session.expected_amount
            session.payment_in_progress = False  # ✅ FIXED: Should be False
            session.is_active = False
            session.waiter_for_payment = waiter_id
            session.paid_at = timezone.now()

            session.save(update_fields=[
                'payment_status', 
                'amount_received', 
                'payment_in_progress',
                'waiter_for_payment',
                'is_active',
                'paid_at',
                "transaction_type"
            ])
            
            OrderBatch.objects.filter(checkout_session=session).update(payment_status='paid')

            # ✅ Update related dine_session separately
            if session.dine_session:
                session.dine_session.status = 'expired'
                session.dine_session.save(update_fields=['status'])

            data = {
                "payment_status": 'paid',
                "amount_received": session.amount_received,
                "payment_in_progress": False,
            }

            # ✅ Send payment notification message here using a cron job
            
            return Response({
                "success": True,
                "message": f"Payment status set to Paid for session {session.session_id}",
                "data": data
            }, status=201)
        
        except Exception as e:
            return Response(
                {'error': str(e)},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

save_pos_cash_api_view = SavePosCashAPIView.as_view()
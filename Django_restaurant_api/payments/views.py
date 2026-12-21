import hashlib
import hmac
from sys import platform
from django.views.decorators.csrf import csrf_exempt
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from decimal import Decimal
from django.conf import settings
from orders.models import CheckoutSession, OrderBatch
from rest_framework.views import APIView
from restaurants.models import Restaurant, RestaurantMembership, AuditLog
from rest_framework.response import Response  # ✅ CORRECT
from rest_framework import status  # ✅ CORRECT
from .models import AuditInvoice
from django.db.models import OuterRef, Subquery, Sum, Value, F
from decimal import Decimal, ROUND_HALF_UP
import math
from .service import calculate_payment_amounts, save_unique_reference
import requests
import time
import json
import logging
from django.http import JsonResponse, HttpResponseBadRequest
from orders.models import OrderBatch
from orders.models import CheckoutSession
from django.db import transaction, IntegrityError
import redis
from django.http import HttpResponse
from django.views.decorators.http import require_POST
from django.urls import reverse
import math # Ensure this is imported if used elsewhere
from .utils import (
    check_squad_transaction_status, create_ledger_entry, 
    process_invoice_payment_status, process_squad_payment_status
)


logger = logging.getLogger(__name__)
redis_client = redis.Redis.from_url(settings.REDIS_URL)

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

        # 4. Handle the status atomically with prefix routing
        if squad_status in ['success', 'mismatch', 'expired']:
            
            # =====================================================================
            # 👇 ROUTE 1: INVOICE (Starts with INV_)
            # =====================================================================
            if merchant_ref.startswith('INV_'):
                with transaction.atomic():
                    invoice = (
                        AuditInvoice.objects
                        .select_for_update(of=('self',))
                        .select_related('restaurant')
                        .filter(transaction_ref=merchant_ref)
                        .first()
                    )
                    
                    if invoice:
                        # Delegate to the new function!
                        process_invoice_payment_status(
                            invoice=invoice,
                            squad_status=squad_status,
                            amount_received=amount_received,
                            webhook_payload=payload
                        )
                        return HttpResponse(status=200) # 👈 FIX 1: Added closing parenthesis
                    
                    print(f"⚠️ Invoice not found for merchant_ref {merchant_ref}")
                    return HttpResponse(status=200)

            # =====================================================================
            # 👇 ROUTE 2: ORDER (Starts with FORK)
            # =====================================================================
            elif merchant_ref.startswith('FORK'):
                with transaction.atomic():
                    session = (
                        CheckoutSession.objects
                        .select_for_update(of=('self',)) # 👈 FIX 2: Added select_for_update
                        .select_related('dine_session', 'restaurant')
                        .filter(transaction_reference=merchant_ref)
                        .first()
                    )
                    
                    if session:
                        process_squad_payment_status(
                            session=session,
                            squad_status=squad_status,
                            amount_received=amount_received,
                            webhook_payload=payload,
                        )
                        print(f"✅ Order Webhook processed {squad_status} for {merchant_ref}")
                        return HttpResponse(status=200)
                        
                    print(f"⚠️ Session not found for merchant_ref {merchant_ref}")
                    return HttpResponse(status=200)

            # =====================================================================
            # 👇 ROUTE 3: UNKNOWN PREFIX
            # =====================================================================
            else:
                print(f"⚠️ Unknown merchant_ref prefix: {merchant_ref}")
                return HttpResponse(status=200)

        # Any other status (PENDING, FAILED) — just acknowledge
        print(f"ℹ️ Unhandled status '{squad_status}' for {merchant_ref}")
        return HttpResponse(status=200)

    except json.JSONDecodeError:
        print("❌ Webhook rejected: Invalid JSON body")
        return HttpResponse(status=400)
    except Exception as e:
        print(f"❌ Webhook error: {e}")
        # transaction.set_rollback(True)  # <-- Forces DB rollback!
        return HttpResponse(status=500)
    

from django.http import StreamingHttpResponse


def sse_payment_status(request, checkout_session_id=None, invoice_id=None):
    def event_stream():
        last_status = None
        
        while True:
            try:
                status_bytes = redis_client.get(f"payment_status:{checkout_session_id or invoice_id}")
                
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



class RequeryInvoiceStatusAPIView(APIView):
    
    def post(self, request):

        invoice_id = request.data.get('invoice_id')

        if not invoice_id:
            return Response({'error': 'Missing parameters'}, status=status.HTTP_400_BAD_REQUEST)

        # 1. Fetch Invoice (Ultra-Fast: No Python Model created yet)
        invoice_data = AuditInvoice.objects.filter(invoice_id=invoice_id).values('pk', 'status', 'transaction_ref').first()

        if not invoice_data:
            return Response({'error': 'Invoice not found'}, status=status.HTTP_404_NOT_FOUND)

        if invoice_data['status'] == 'paid':
            return Response({'status': 'success', 'message': 'Already paid'}, status=status.HTTP_200_OK)

        # 2. Re-query Squad (NO LOCKS HELD - Safe!)
        try:
            latest_status, amount_received, rows = check_squad_transaction_status(invoice_data.get('transaction_ref'))
            
            if latest_status in ['success', 'mismatch', 'expired']:
                
                # 3. NOW lock the row and update it
                with transaction.atomic():
                    locked_invoice = (
                        AuditInvoice.objects
                        .select_for_update(of=('self',))
                        .select_related('restaurant')
                        .get(pk=invoice_data['pk'])
                    )
                    
                    # Double-check idempotency inside the lock
                    if locked_invoice.status != 'paid':
                        process_invoice_payment_status(locked_invoice, latest_status, amount_received, webhook_payload=rows)

                # 4. Push to Redis so the frontend SSE picks it up instantly
                redis_client.setex(
                    f"payment_status:{invoice_id}",
                    600,
                    json.dumps({
                        "status": latest_status,
                        "transaction_ref": invoice_data.get('transaction_ref'),
                        "message": "Invoice payment processed successfully."
                    })
                )
                
                return Response({'status': latest_status}, status=status.HTTP_200_OK)

            return Response({'status': 'pending'}, status=status.HTTP_200_OK)

        except Exception as e:
            print(f"Invoice Re-query error: {e}")
            return Response({'error': 'Failed to re-query Squad'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        
requery_invoice_status_api_view = RequeryInvoiceStatusAPIView.as_view()



class RequeryPaymentStatusAPIView(APIView):
    
    def post(self, request):
        checkout_session_id = request.data.get('session_id')
        if not checkout_session_id:
            return Response({'error': 'Missing session_id'}, status=status.HTTP_400_BAD_REQUEST)

        # 1. Fetch WITHOUT locking (Ultra-Fast: No Python Model created)
        session_data = (
            CheckoutSession.objects
            .filter(session_id=checkout_session_id)
            .values('pk', 'transaction_reference', 'payment_status')
            .first()
        )

        if not session_data:
            return Response({'error': 'Session not Found'}, status=status.HTTP_400_BAD_REQUEST)

        if session_data['payment_status'] == 'paid':
            return Response({'status': 'success', 'message': 'Already paid'}, status=status.HTTP_200_OK)

        if not session_data['transaction_reference']:
            return Response({'status': 'pending', 'message': 'Transaction not found.'}, status=status.HTTP_200_OK)

        # 2. Re-query Squad (NO LOCKS HELD - Safe!)
        try:
            latest_status, amount_received, rows = check_squad_transaction_status(session_data['transaction_reference'])
            
            if latest_status in ['success', 'mismatch', 'expired']:
                
                # 3. NOW lock the row and update it
                with transaction.atomic():

                    # Use session_data['pk'] here
                    locked_session = (
                        CheckoutSession.objects
                        .select_related('dine_session', 'restaurant')
                        .select_for_update(of=('self',)) 
                        .get(pk=session_data['pk'])
                    )
                    
                    # Double-check idempotency inside the lock
                    if locked_session.payment_status != 'paid':
                        process_squad_payment_status(locked_session, latest_status, amount_received, webhook_payload=rows)
                
                return Response({'status': latest_status}, status=status.HTTP_200_OK)

            return Response({'status': 'pending'}, status=status.HTTP_200_OK)

        except Exception as e:
            print(f"Re-query error: {e}")
            # transaction.set_rollback(True)  # <-- Forces DB rollback!
            return Response({'error': 'Failed to re-query Squad'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

requery_payment_status_api_view = RequeryPaymentStatusAPIView.as_view()

class CreatePaymentSessionAPIView(APIView):

    def post(self, request):
        try:
            checkout_session_id = request.data.get('session_id')
            payment_method = request.data.get('payment_method')
            service_mode = request.data.get('service_mode')
            
            if not checkout_session_id or not payment_method or not service_mode:
                return Response({'error': 'Missing parameters'}, status=status.HTTP_400_BAD_REQUEST)
            
            # 1. Fetch Session
            session = (
                CheckoutSession.objects
                .select_related('restaurant')
                .filter(session_id=checkout_session_id)
                .first()
            )
            if not session:
                return Response({'error': 'Session not Found'}, status=status.HTTP_400_BAD_REQUEST)

            # 2. If DB says paid, redirect immediately
            if session.payment_status == 'paid':
                url_name = "delivery-receipt" if session.service_mode == "delivery" else "create-payment"
                receipt_url = reverse(url_name, kwargs={
                    'restaurant_id': session.restaurant.rid,
                    'platform': session.platform,
                    'session_id': session.session_id
                })
                return Response({
                    'success': True, 
                    'redirect_to_receipt': True,
                    'receipt_url': receipt_url,
                    'message': 'This session is already paid.'
                }, status=status.HTTP_200_OK)

            if not session.is_active:
                return Response({'error': 'This checkout session is closed.'}, status=status.HTTP_400_BAD_REQUEST)

            # 3. Calculate Totals
            total_price = session.session_batches.aggregate(total=Sum('total_price'))['total'] or 0
            amounts = calculate_payment_amounts(total_price, service_mode, session.restaurant)
            
            if payment_method == 'card':
                return Response({'error': 'Card payment is not supported via DVA yet'}, status=status.HTTP_400_BAD_REQUEST)

            final_amount = amounts['transfer_total']
            bank_fee = amounts['transfer_fee']
            
            SQUAD_DURATION = 300      # 5 minutes
            REDIS_TTL = 240           # 4 minutes (60s buffer)
            
            redis_key = f"active_squad_account:{checkout_session_id}"

            # =====================================================================
            # 👇 FIX: CHECK SQUAD FIRST (If a transaction ref exists)
            # =====================================================================
            if session.transaction_reference:
                print(f"🔍 Checking Squad for existing reference: {session.transaction_reference}")
                squad_status, amount_received, rows = check_squad_transaction_status(session.transaction_reference)
                
                if squad_status == 'success':
                    print("✅ Found successful payment on Squad! Updating DB...")
                                        
                    with transaction.atomic():
                        locked_session = (
                            CheckoutSession.objects
                            .select_related('dine_session', 'restaurant')
                            .select_for_update(of=('self',))
                            .get(pk=session.pk)
                        )
                        
                        if locked_session.payment_status != 'paid':
                            process_squad_payment_status(locked_session, 'success', amount_received, webhook_payload=rows)

                    session.refresh_from_db() 

                    url_name = "delivery-receipt" if session.service_mode == "delivery" else "create-payment"
                    receipt_url = reverse(url_name, kwargs={
                        'restaurant_id': session.restaurant.rid,
                        'platform': session.platform,
                        'session_id': session.session_id
                    })

                    return Response({
                        'success': True, 
                        'redirect_to_receipt': True,
                        'receipt_url': receipt_url,
                    }, status=status.HTTP_200_OK)
                    
                elif squad_status in ['expired', 'mismatch']:
                    print(f"🗑️ Squad says previous ref is {squad_status}. Generating new one.")
                    # Clear old Redis cache so we generate a new VA
                    redis_client.delete(redis_key)
                    
                elif squad_status == 'pending':
                    print("⏳ Squad says previous ref is pending. Checking Redis for active VA.")

            # =====================================================================
            # 👇 OPTIMIZATION 1: CHECK REDIS (If Squad says pending or no ref exists)
            # =====================================================================
            cached_data = redis_client.get(redis_key)

            if cached_data:
                cached_account = json.loads(cached_data.decode())
                created_at = cached_account.get('created_at')
                
                if created_at:
                    elapsed_seconds = time.time() - created_at
                    remaining_seconds = int(SQUAD_DURATION - elapsed_seconds)
                    
                    if remaining_seconds > 0:
                        cached_account['expires_in_seconds'] = remaining_seconds

                        if service_mode == 'dine_in':
                            print(f"🔁 Reusing existing Dine-In VA. {remaining_seconds}s left.")
                            return Response(cached_account, status=status.HTTP_200_OK)

                        is_total_price_same = bool(cached_account.get('expected_raw_total') == float(total_price))
                        if is_total_price_same:
                            print(f"🔁 Reusing existing Delivery VA. {remaining_seconds}s left.")
                            return Response(cached_account, status=status.HTTP_200_OK)
                        
                        print("🔄 Delivery amount changed. Deleting old VA.")
                        redis_client.delete(redis_key)
                    else:
                        print("🗑️ Cached VA expired. Deleting.")
                        redis_client.delete(redis_key)
                else:
                    return Response(cached_account, status=status.HTTP_200_OK)

            # =====================================================================
            # 👇 OPTIMIZATION 3: GENERATE NEW VA
            # =====================================================================
            # Clear any old error status
            redis_client.delete(f"payment_status:{checkout_session_id}")
            
            with transaction.atomic():
                session.vat_amount = amounts['vat']
                session.expected_amount = final_amount
                session.bank_fee = bank_fee
                session.transaction_type = 'transfer'
                
                session.save(update_fields=[
                    'vat_amount', 'expected_amount',
                    'bank_fee', 'transaction_type'
                ])
            
            session = save_unique_reference(session=session)

            squad_url = "https://sandbox-api-d.squadco.com/virtual-account/initiate-dynamic-virtual-account"
            headers = {
                "Authorization": f"Bearer {settings.SQUAD_SECRET_KEY}",
                "Content-Type": "application/json"
            }
            
            payload = {
                "amount": int(final_amount * 100),
                "transaction_ref": session.transaction_reference,
                "duration": SQUAD_DURATION,
                "email": 'customer@example.com'
            }
            
            squad_response = requests.post(squad_url, json=payload, headers=headers, timeout=15)
            squad_data = squad_response.json()
            
            if squad_response.status_code != 200 or not squad_data.get('success'):
                return Response({'error': 'Failed to generate Virtual Account'}, status=status.HTTP_400_BAD_REQUEST)
            
            virtual_account = squad_data.get('data', {})
            session.squad_data = virtual_account
            session.save(update_fields=['squad_data'])

            url_name = "delivery-receipt" if session.service_mode == "delivery" else "create-payment"
            receipt_url = reverse(url_name, kwargs={
                'restaurant_id': session.restaurant.rid,
                'platform': session.platform,
                'session_id': session.session_id
            })

            response_data = {
                'success': True,
                'transaction_reference': session.transaction_reference,
                'final_amount': float(final_amount),
                'bank_name': virtual_account.get('bank', 'GTBank'),
                'account_number': virtual_account.get('account_number'),
                'account_name': virtual_account.get('account_name', 'FORK & CO.'),
                'expires_in_seconds': SQUAD_DURATION, 
                'created_at': time.time(),
                "receipt_url": receipt_url,
                'expected_raw_total': float(total_price),
            }
            
            redis_client.setex(redis_key, REDIS_TTL, json.dumps(response_data))
            return Response(response_data, status=status.HTTP_200_OK)
            
        except Exception as e:
            print(f"Payment Session Error: {e}")
            # transaction.set_rollback(True)  # <-- Forces DB rollback!
            return Response({'error': "Internal server error"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

create_payment_session = CreatePaymentSessionAPIView.as_view()



class CreateInvoicePaymentSessionAPIView(APIView):

    def post(self, request):
        try:
            invoice_id = request.data.get('invoice_id')
            
            if not invoice_id:
                return Response({'error': 'Missing invoice_id'}, status=status.HTTP_400_BAD_REQUEST)

            invoice = AuditInvoice.objects.select_related('restaurant').filter(invoice_id=invoice_id).first()
            if not invoice:
                return Response({'error': 'Invoice not found'}, status=status.HTTP_404_NOT_FOUND)

            if invoice.status == 'paid':
                receipt_url = reverse('create-invoice-payment', kwargs={
                    'restaurant_id': invoice.restaurant.rid,
                    'invoice_id': invoice.invoice_id
                })
                return Response({
                    'success': True,
                    'redirect_to_receipt': True,
                    'receipt_url': receipt_url,
                    'message': 'This invoice is already paid.'
                }, status=status.HTTP_200_OK)

            SQUAD_DURATION = 300      # 5 minutes
            REDIS_TTL = 240           # 4 minutes
            final_amount = invoice.total_amount_due
            redis_key = f"active_squad_account:{invoice.invoice_id}"

            # =====================================================================
            # 👇 STEP 1: CHECK SQUAD FIRST (If a transaction ref exists)
            # =====================================================================
            if invoice.transaction_ref:
                print(f"🔍 Checking Squad for existing invoice ref: {invoice.transaction_ref}")
                squad_status, amount_received, rows = check_squad_transaction_status(invoice.transaction_ref)
                
                if squad_status == 'success':
                    print("✅ Found successful invoice payment on Squad! Updating DB...")
                                        
                    with transaction.atomic():
                        locked_invoice = (
                            AuditInvoice.objects
                            .select_for_update(of=('self',))
                            .select_related('restaurant')
                            .get(pk=invoice.pk)
                        )
                        
                        if locked_invoice.status != 'paid':
                            process_invoice_payment_status(locked_invoice, squad_status, amount_received, webhook_payload=rows)

                    invoice.refresh_from_db() 

                    receipt_url = reverse('create-invoice-payment', kwargs={
                        'restaurant_id': invoice.restaurant.rid,
                        'invoice_id': invoice.invoice_id
                    })
                    return Response({
                        'success': True,
                        'redirect_to_receipt': True,
                        'receipt_url': receipt_url,
                        'message': 'This invoice is already paid.'
                    }, status=status.HTTP_200_OK)
                    
                elif squad_status in ['expired', 'mismatch']:
                    print(f"🗑️ Squad says previous invoice ref is {squad_status}. Generating new one.")
                    # 👇 Clear the Redis cache so we don't reuse a dead VA
                    redis_client.delete(redis_key)
                    
                elif squad_status == 'pending':
                    print("⏳ Squad says previous invoice ref is pending. Checking Redis.")

            # =====================================================================
            # 👇 STEP 2: CHECK REDIS (If Squad says pending or no ref exists)
            # =====================================================================
            cached_data = redis_client.get(redis_key)

            if cached_data:
                cached_account = json.loads(cached_data.decode())
                created_at = cached_account.get('created_at')
                
                if created_at:
                    elapsed_seconds = time.time() - created_at
                    remaining_seconds = int(SQUAD_DURATION - elapsed_seconds)
                    
                    if remaining_seconds > 0:
                        print(f"🔁 Reusing existing Invoice VA. {remaining_seconds}s left.")
                        cached_account['expires_in_seconds'] = remaining_seconds
                        return Response(cached_account, status=status.HTTP_200_OK)
                    else:
                        print("🗑️ Cached Invoice VA expired. Deleting.")
                        redis_client.delete(redis_key)

            # =====================================================================
            # 👇 STEP 3: GENERATE NEW VA
            # =====================================================================
            print("Generating a brand new Virtual Account for invoice...")
            
            # Clear any old error status
            redis_client.delete(f"payment_status:{invoice.invoice_id}")
            
            # Generate unique transaction ref (e.g., INV_ABC123-XYZ)
            invoice = save_unique_reference(invoice=invoice)

            member = RestaurantMembership.objects.filter(
                restaurant=invoice.restaurant,
                role='owner'
            ).select_related('user').first()

            user = member.user if member else None
            email = user.email if user and user.email else 'owner@example.com'

            squad_url = "https://sandbox-api-d.squadco.com/virtual-account/initiate-dynamic-virtual-account"
            headers = {
                "Authorization": f"Bearer {settings.SQUAD_SECRET_KEY}",
                "Content-Type": "application/json"
            }
            
            payload = {
                "amount": int(final_amount * 100),
                "transaction_ref": invoice.transaction_ref,
                "duration": SQUAD_DURATION,
                "email": email
            }
            
            squad_response = requests.post(squad_url, json=payload, headers=headers, timeout=15)
            squad_data = squad_response.json()
            
            if squad_response.status_code != 200 or not squad_data.get('success'):
                return Response({'error': 'Failed to generate Virtual Account'}, status=status.HTTP_400_BAD_REQUEST)
            
            virtual_account = squad_data.get('data', {})
            
            invoice.squad_data = virtual_account
            invoice.save(update_fields=['squad_data'])

            receipt_url = reverse('create-invoice-payment', kwargs={
                'restaurant_id': invoice.restaurant.rid,
                'invoice_id': invoice.invoice_id
            })

            response_data = {
                'success': True,
                'transaction_reference': invoice.transaction_ref,
                'final_amount': float(final_amount),
                'bank_name': virtual_account.get('bank', 'GTBank'),
                'account_number': virtual_account.get('account_number'),
                'account_name': virtual_account.get('account_name', invoice.restaurant.name),
                'expires_in_seconds': SQUAD_DURATION, 
                'receipt_url': receipt_url,
                'created_at': time.time(),
            }
            
            # Cache in Redis
            redis_client.setex(redis_key, REDIS_TTL, json.dumps(response_data))
            return Response(response_data, status=status.HTTP_200_OK)
            
        except Exception as e:
            print(f"Invoice Payment Session Error: {e}")
            # transaction.set_rollback(True)  # <-- Forces DB rollback!
            return Response({'error': "Internal server error"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

create_invoice_payment_api_view = CreateInvoicePaymentSessionAPIView.as_view()



def pay_invoice_view(request, restaurant_id, invoice_id):
    
    # 1. Fetch the restaurant and invoice
    restaurant = get_object_or_404(Restaurant, rid=restaurant_id)
    invoice = get_object_or_404(AuditInvoice, invoice_id=invoice_id, restaurant=restaurant)

    # 2. If already paid, show the success receipt
    if invoice.status == 'paid':
        return render(request, 'restaurant/invoice_receipt.html', {
            'restaurant': restaurant,
            'invoice': invoice
        })

    # 3. Render the payment page
    context = {
        'restaurant': restaurant,
        'invoice': invoice,
        'amount_formatted': f"{invoice.total_amount_due:,.2f}",
        'month_name': invoice.month.strftime("%B %Y"),
    }
    
    return render(request, 'pay_invoice.html', context)


redis_client = redis.Redis.from_url(settings.REDIS_URL)



def delivery_receipt_view(request, restaurant_id, platform, session_id):
    session = get_object_or_404(CheckoutSession, session_id=session_id)
    batches = session.session_batches.all()
    
    # Recalculate amounts to display the exact breakdown
    total_price = batches.aggregate(total=Sum('total_price'))['total'] or 0
    amounts = calculate_payment_amounts(total_price, 'delivery', session.restaurant)

    context = {
        'session': session,
        'batches': batches,
        'paid_at': session.paid_at,
        'amount_paid': amounts['transfer_total'], # The final amount the user paid
        'total_price': amounts['total_price'],    # Subtotal
        'delivery_fee': session.restaurant.delivery_fee, # Delivery Fee
        'transfer_fee': amounts['transfer_fee'],  # The 0.25% bank fee
    }
    return render(request, 'restaurant/delivery_receipt.html', context)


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

            now = timezone.now()

            # ✅ Mark as paid
            session.payment_status = 'paid'
            session.amount_received = session.expected_amount
            session.payment_in_progress = False  # ✅ FIXED: Should be False
            session.is_active = False
            session.waiter_for_payment = waiter_id
            session.paid_at = now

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
                session.dine_session.closed_at = now
                session.dine_session.save(update_fields=['status', 'closed_at'])

            payment_method = session.transaction_type

            # Call the ledger!
            create_ledger_entry(session, payment_method)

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




def verify_waiter_group_membership(chat_id, user_id, bot_token):
    """
    Verify a Telegram user is a member of the restaurant's waiter group.
    Returns (is_member: bool, status: str | None, member: ChatMember | None).
    """
    try:
        bot = Bot(token=bot_token)
        member = bot.get_chat_member(chat_id=chat_id, user_id=user_id)
        status = member.status
        is_member = status in (
            ChatMember.CREATOR,
            ChatMember.ADMINISTRATOR,
            ChatMember.MEMBER,
        )
        return is_member, status, member
    except TelegramError as e:
        logger.warning(f"Telegram error verifying waiter group membership: {e}")
        return False, None, None
    except Exception as e:
        logger.exception(f"Unexpected error verifying waiter group membership: {e}")
        return False, None, None



class SavePosCashWaiterAPIView(APIView):
    ACCEPTED_PAYMENT_METHODS = ('cash', 'pos')

    def post(self, request, *args, **kwargs):
        try:
            # ─── 1. PARSE PAYLOAD ───
            session_id = request.data.get('session_id')
            payment_method = (request.data.get('payment_method') or '').lower()
            raw_waiter_id = request.data.get('waiter_in_charge')
            restaurant_id = request.data.get('restaurant_id')

            # ─── 2. VALIDATE ───
            if not session_id:
                return Response({"error": "Missing session_id."}, status=400)

            if payment_method not in self.ACCEPTED_PAYMENT_METHODS:
                return Response(
                    {"error": f"payment_method must be one of {self.ACCEPTED_PAYMENT_METHODS}."},
                    status=400,
                )

            try:
                waiter_telegram_id = int(raw_waiter_id)
            except (TypeError, ValueError):
                return Response(
                    {"error": "waiter_in_charge must be a valid Telegram ID."},
                    status=400,
                )

            if not restaurant_id:
                return Response({"error": "Missing restaurant_id."}, status=400)

            # ─── 3. LOOK UP RESTAURANT ───
            restaurant = Restaurant.objects.filter(rid=restaurant_id).first()
            if not restaurant:
                return Response({"error": "Restaurant does not exist."}, status=404)

            if not restaurant.kitchen_chat_id:
                return Response(
                    {"error": "Restaurant has no waiter group configured."},
                    status=400,
                )

            bot_token = restaurant.get_bot_token()
            if not bot_token:
                return Response(
                    {"error": "Restaurant bot token not configured."},
                    status=400,
                )

            # ─── 4. VERIFY GROUP MEMBERSHIP (network — outside transaction) ───
            is_member, member_status, member_data = verify_waiter_group_membership(
                chat_id=restaurant.kitchen_chat_id,
                user_id=waiter_telegram_id,
                bot_token=bot_token,
            )

            if not is_member:
                return Response({
                    "success": False,
                    "error": "Waiter is not a member of the official waiter group.",
                }, status=403)

            # ─── 5. TRANSACTION: LOCK, VERIFY OWNERSHIP, MARK PAID ───
            with transaction.atomic():
                try:
                    checkout_session = (
                        CheckoutSession.objects
                        .select_for_update(of=('self',))
                        .select_related('dine_session', 'dine_session__restaurant')
                        .get(session_id=session_id, service_mode='dine_in')
                    )
                except CheckoutSession.DoesNotExist:
                    return Response({"error": "Checkout session not found."}, status=404)

                dine_session = checkout_session.dine_session
                if not dine_session:
                    return Response(
                        {"error": "No dine-in session attached to this checkout."},
                        status=400,
                    )

                # Waiter ownership — must run BEFORE idempotency so a wrong waiter
                # never learns the payment status of someone else's table.
                if not dine_session.waiter_telegram_id:
                    return Response(
                        {"error": "This session has no recorded waiter."},
                        status=400,
                    )

                if waiter_telegram_id != dine_session.waiter_telegram_id:
                    return Response({
                        "error": "This table belongs to another waiter. Ask a manager to close it.",
                    }, status=403)

                # Idempotency — same waiter clicked twice
                if checkout_session.payment_status == 'paid':
                    return Response({
                        "success": True,
                        "already_paid": True,
                        "message": "This session was already marked as paid.",
                    }, status=200)

                # State checks
                if not checkout_session.is_active or not checkout_session.payment_in_progress:
                    return Response(
                        {"error": "This session is no longer awaiting payment."},
                        status=400,
                    )

                if dine_session.status in ('cancelled', 'expired'):
                    return Response(
                        {"error": f"Cannot pay: session is already {dine_session.status}."},
                        status=400,
                    )

                # Snapshot order batches BEFORE mutating
                batches_snapshot = []
                total_ordered_value = Decimal('0.00')

                for batch in OrderBatch.objects.filter(checkout_session=checkout_session):
                    batches_snapshot.append({
                        "batch_id": batch.bid,
                        "status": batch.status,
                        "total_price": str(batch.total_price),
                    })
                    total_ordered_value += batch.total_price

                # Mark paid
                now = timezone.now()
                checkout_session.transaction_type = payment_method
                checkout_session.payment_status = 'paid'
                checkout_session.amount_received = checkout_session.expected_amount
                checkout_session.payment_in_progress = False
                checkout_session.is_active = False
                checkout_session.waiter_for_payment = waiter_telegram_id
                checkout_session.paid_at = now
                checkout_session.save(update_fields=[
                    'transaction_type',
                    'payment_status',
                    'amount_received',
                    'payment_in_progress',
                    'is_active',
                    'waiter_for_payment',
                    'paid_at',
                ])

                OrderBatch.objects.filter(
                    checkout_session=checkout_session
                ).update(payment_status='paid')

                dine_session.status = 'expired'
                dine_session.closed_at = now
                dine_session.save(update_fields=['status', 'closed_at'])

                create_ledger_entry(checkout_session, payment_method)

                member_dict = member_data.to_dict() if member_data else {}
                member_user = member_dict.get('user') or {}

                performed_by_username = (
                    member_user.get('username')
                    or dine_session.waiter_username
                    or ""
                )

                performed_by_name = (
                    member_user.get('first_name')
                    or performed_by_username
                    or "Unknown Waiter"
                )

                snapshot_data = {
                    
                    # Session snapshot
                    "table_number": dine_session.table_number,
                    "waiter_telegram_id": dine_session.waiter_telegram_id,
                    "waiter_username": dine_session.waiter_username,
                    "checkout_session_id": checkout_session.session_id,
                    "total_orders_value": float(total_ordered_value),
                    "order_batches": batches_snapshot,
                    "payment_method": payment_method,

                    # Performer snapshot
                    "performed_by_type": "telegram_waiter",
                    "performed_by_telegram_id": waiter_telegram_id,
                    "performed_by_telegram_username": performed_by_username,
                    "performed_by_name": performed_by_name,
                    "performed_by_role": "waiter",
                    "performed_by_role_display": "Waiter",

                    # Verification evidence
                    "telegram_chat_id": restaurant.kitchen_chat_id,
                    "telegram_member_status": member_status,
                    "telegram_member_verified_at": now.isoformat(),
                }

                AuditLog.objects.create(
                    dine_session=dine_session,
                    action='MANUAL_PAID',
                    performed_by=None,
                    snapshot_data=snapshot_data,
                    reason=f"Marked as paid via {payment_method} by waiter",
                )

                logger.info(
                    f"Table {dine_session.table_number} "
                    f"(session {checkout_session.session_id}) "
                    f"marked paid via {payment_method} by waiter "
                    f"telegram_id={waiter_telegram_id} (status={member_status}). "
                    f"Total: ₦{total_ordered_value:,.2f}"
                )

            # ─── 6. RESPONSE (outside transaction — already committed) ───
            return Response({
                "success": True,
                "message": f"Payment recorded via {payment_method}.",
                "data": {
                    "payment_status": "paid",
                    "amount_received": str(checkout_session.amount_received),
                    "payment_in_progress": False,
                    "transaction_type": payment_method,
                },
            }, status=201)

        except Exception as e:
            logger.exception(f"SavePosCashWaiterAPIView error: {e}")
            return Response(
                {"error": "Internal server error."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


save_pos_cash_waiter_api_view = SavePosCashWaiterAPIView.as_view()
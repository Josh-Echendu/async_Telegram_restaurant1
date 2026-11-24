import json
import redis
from django.utils import timezone
from django.conf import settings
from orders.models import OrderBatch, CheckoutSession
from django.db import transaction
from orders.tasks import send_receipt_safe
from decimal import Decimal, ROUND_DOWN
from .models import LedgerEntry


redis_client = redis.Redis.from_url(settings.REDIS_URL)




def create_ledger_entry(session, payment_method):
    
    # Determine the gross amount based on how it was paid
    gross = Decimal(str(session.amount_received or session.expected_amount))
    
    if gross <= 0:
        return

    fee = (gross * Decimal('0.01')).quantize(Decimal('0.01'), rounding=ROUND_DOWN)
    net = gross - fee
    
    # Determine status based on payment method
    status = 'pending_payout' if payment_method == 'transfer' else 'pending_invoice'

    LedgerEntry.objects.get_or_create(
        checkout_session=session,
        defaults={
            'restaurant': session.restaurant,
            'payment_method': payment_method,
            'gross_amount': gross,
            'platform_fee': fee,
            'net_amount': net,
            'status': status
        }
    )



@transaction.atomic
def process_squad_payment_status(session, squad_status, amount_received=None, webhook_payload=None):
    """
    Reusable function to handle a payment status update from Squad.
    Used by Webhook, Re-query API, and Celery Cron Job.
    """
    if not session:
        return False

    squad_status = squad_status.lower()
    
    # Idempotency check
    if session.payment_status == 'paid':
        return True

    if squad_status and  squad_status == 'expired':
        latest_status, amount_received, rows = check_squad_transaction_status(session.transaction_reference)

        if latest_status == 'success':
            squad_status = latest_status
            webhook_payload = rows

    if webhook_payload:
        session.webhook_payload = webhook_payload

    if squad_status == 'success':
        session.payment_status = 'paid'
        session.payment_in_progress = False
        session.paid_at = timezone.now()
        
        if amount_received:
            session.amount_received = Decimal(str(amount_received))
            
        session.is_active = False
        session.bank_choice = 'squad'
        session.transaction_type = 'transfer'
        
        session.save(update_fields=[
            'payment_status', 'payment_in_progress', 'webhook_payload', 
            'paid_at', 'amount_received', 'is_active', 'transaction_type', 'bank_choice'
        ])
        
        # Update all OrderBatches in this session
        OrderBatch.objects.filter(checkout_session=session).update(payment_status='paid')

        # Expire the dine-in session
        if session.dine_session:
            session.dine_session.status = 'expired'
            session.dine_session.save(update_fields=['status'])

        # =====================================================================
        # 👇 HERE IS THE MAGIC: CREATE THE LEDGER ENTRY
        # =====================================================================
        # Since this is a webhook/requery, the payment method is definitely 'transfer'
        create_ledger_entry(session, payment_method='transfer')


        # 1. Fetches participants and their users in ONE query
        participants = list(
            session.dine_session.participants
            .select_related('user')
            .filter(status='accepted')
        )

        # 2. Define your exact function
        def clear_user_session(session, participant):
            redis_key = None
            if participant.platform == 'telegram':
                redis_key = f"telegram_dine_user_session:{session.restaurant.rid}:{participant.user.telegram_id}"
            elif participant.platform == 'whatsapp':
                redis_key = f"whatsapp_dine_user_session:{session.restaurant.rid}:{participant.user.whatsapp_id}"

            if redis_key:
                redis_client.delete(redis_key)
            

        # 3. Wrap the list comprehension in transaction.on_commit
        transaction.on_commit(lambda: [clear_user_session(session, p) for p in participants])
        transaction.on_commit(lambda: send_receipt_safe.delay(session.id))

    elif squad_status in ['mismatch', 'expired']:
        # Keep the session open but reset the in_progress flag so they can retry
        session.payment_in_progress = True
        session.save(update_fields=['payment_in_progress', 'webhook_payload'])

    # PUSH STATUS TO REDIS FOR SSE
    messages = {
        "success": "Payment received successfully.",
        "mismatch": "We received the wrong amount. A refund has been processed.",
        "expired": "This account has expired. Any funds sent will be refunded."
    }
    
    def push_to_redis():

        # 1. Push status for the SSE stream
        redis_client.setex(
            f"payment_status:{session.session_id}",
            600,
            json.dumps({
                "status": squad_status,
                "session_id": session.session_id,
                "message": messages.get(squad_status, f"Payment {squad_status}.")
            })
        )

        # 2. Clear the cached active virtual account
        redis_client.delete(f"active_squad_account:{session.session_id}")
        print(f"✅ Redis updated for session {session.session_id} -> {squad_status}")

    # Run Redis push ONLY if the database commits successfully
    transaction.on_commit(push_to_redis)
    
    return True


# The 24-Hour Delay Rule: Do not send money to restaurants instantly. Let the money sit in your Squad account for 24 to 48 hours. This gives you a buffer window to catch any immediate disputes or refund requests before the money leaves your hands.

# Keep a 5% Rollover: When you calculate what to pay a restaurant, hold back 5% of their earnings. If they earned ₦100,000, pay them ₦95,000. Keep the ₦5,000 in your platform account. This acts as your mini-reserve for chargebacks without you having to build a complex escrow system.

# The Daily Celery Cron Job: Just like your reconcile_pending_payments, write ONE simple Celery task that runs at 2:00 AM every day. It loops through all restaurants, sums up their paid orders from yesterday, subtracts your platform fee and the 5% holdback, and calls the Squad Transfer API.

# Manual Override: Build a simple button in your Django Admin that says "Force Payout". If the Celery job fails, or a restaurant is screaming on WhatsApp, you can log in, click the button, and send the money manually.






import logging
import time
import requests
from django.conf import settings

logger = logging.getLogger(__name__)


def check_squad_transaction_status(transaction_reference, max_retries=3):
    """
    Reusable function to query Squad and extract the latest transaction status.
    Retries only on 500 and 429 (up to max_retries attempts total).

    Returns: (status_string, amount_received, squad_data_rows)
    """
    squad_url = f"https://sandbox-api-d.squadco.com/virtual-account/get-dynamic-virtual-account-transactions/{transaction_reference}"
    headers = {
        "Authorization": f"Bearer {settings.SQUAD_SECRET_KEY}",
        "Content-Type": "application/json",
    }

    RETRYABLE = {500, 429}

    for attempt in range(1, max_retries + 1):
        try:
            response = requests.get(squad_url, headers=headers, timeout=10)

            # Retry only on 500 / 429
            if response.status_code in RETRYABLE and attempt < max_retries:
                logger.warning(
                    "Squad returned %s for %s (attempt %s/%s) — retrying",
                    response.status_code, transaction_reference,
                    attempt, max_retries,
                )
                time.sleep(2 ** attempt)  # 2s, 4s
                continue

            squad_data = response.json()
            print("check_squad_transaction_status: ", squad_data)

            if not squad_data.get('success'):
                logger.warning(
                    "Squad returned success=false for %s: %s",
                    transaction_reference, squad_data.get('message'),
                )
                return 'pending', None, []

            rows = squad_data.get('data', {}).get('rows', [])

            latest_status = 'pending'
            amount_received = None

            # 1. Scan for SUCCESS (highest priority)
            for row in rows:
                if row.get('transaction_status', '').upper() == 'SUCCESS':
                    latest_status = 'success'
                    amount_received = row.get('amount_received')
                    break

            # 2. If no success, take the first MISMATCH or EXPIRED
            if latest_status == 'pending':
                for row in rows:
                    status_str = row.get('transaction_status', '').upper()
                    if status_str in ['MISMATCH', 'EXPIRED']:
                        latest_status = status_str.lower()
                        break
            
            return latest_status, amount_received, rows

        except Exception as e:
            logger.error(
                "Squad request error for %s (attempt %s/%s): %s",
                transaction_reference, attempt, max_retries, e,
            )
            return 'pending', None, []

    # Reached only if every attempt hit 500/429
    logger.error(
        "Squad retries exhausted for %s after %s attempts",
        transaction_reference, max_retries,
    )
    return 'pending', None, []
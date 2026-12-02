import json
import redis
from django.utils import timezone
from django.conf import settings
from orders.models import OrderBatch, CheckoutSession
from django.db import transaction
from decimal import Decimal, ROUND_DOWN
from .models import LedgerEntry
import requests
import time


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

    if squad_status and squad_status == 'expired':
        latest_status, amount_received, rows = check_squad_transaction_status(session.transaction_reference)
        if latest_status == 'success':
            squad_status = 'success'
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

        # =====================================================================
        # 👇 CREATE THE LEDGER ENTRY (Runs for ALL transfers)
        # =====================================================================
        create_ledger_entry(session, payment_method='transfer')

        # =====================================================================
        # 👇 DINE-IN SPECIFIC LOGIC (Table session, participants, Redis cleanup)
        # =====================================================================
        if session.service_mode == 'dine_in' and session.dine_session:
            # 1. Expire the dine-in session
            session.dine_session.status = 'expired'
            session.dine_session.save(update_fields=['status'])

            # 2. Fetch participants
            participants = list(
                session.dine_session.participants
                .select_related('user')
                .filter(status='accepted')
            )

            # 3. Define the cleanup function
            def clear_user_session(session, participant):
                redis_key = None
                if participant.platform == 'telegram':
                    redis_key = f"telegram_dine_user_session:{session.restaurant.rid}:{participant.user.telegram_id}"
                elif participant.platform == 'whatsapp':
                    redis_key = f"whatsapp_dine_user_session:{session.restaurant.rid}:{participant.user.whatsapp_id}"

                if redis_key:
                    redis_client.delete(redis_key)

            # 4. Push to Redis ONLY after the transaction succeeds
            if participants:
                transaction.on_commit(lambda: [clear_user_session(session, p) for p in participants])
        
        elif session.service_mode == 'delivery':
            order = session.orderbatch_set.first()
            
            if order:
                from orders.tasks import send_order_notifications
                transaction.on_commit(lambda: send_order_notifications.delay(session.restaurant.rid, order.bid))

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


def process_invoice_payment_status(invoice, squad_status, amount_received=None, webhook_payload=None):
    """
    Reusable function to handle Invoice payment updates.
    Used by Webhook and Re-query APIs.
    """
    squad_status = squad_status.lower()

    # 1. Idempotency check
    if invoice.status == 'paid':
        return True

    # 2. Check if expired was actually a success FIRST
    if squad_status == 'expired' and invoice.transaction_ref:

        print(f"🔍 Checking Squad to ensure {invoice.transaction_ref} isn't actually a success...")
        latest_status, actual_amount, rows = check_squad_transaction_status(invoice.transaction_ref)
        
        if latest_status == 'success':
            squad_status = 'success'
            amount_received = actual_amount
            webhook_payload = rows

    if webhook_payload:
        invoice.webhook_payload = webhook_payload

    # 3. Handle Database Updates
    if squad_status == 'success':

        # Mark as Paid
        invoice.status = 'paid'
        invoice.save(update_fields=['status', 'webhook_payload'])
        
        # Unlock the Restaurant
        restaurant = invoice.restaurant
        restaurant.is_bot_active = True
        restaurant.is_whatsapp_active = True # 👈 Correct field name
        restaurant.save(update_fields=['is_bot_active', 'is_whatsapp_active'])
        
        print(f"✅ Invoice {invoice.invoice_id} marked as PAID.")
        
        # Optional: Trigger Telegram Notification
        # transaction.on_commit(lambda: push_unlock_message_to_telegram_stream(restaurant))

    elif squad_status in ['mismatch', 'expired']:
        # Keep status as pending/overdue, just save payload for debugging
        invoice.save(update_fields=['webhook_payload'])
        print(f"⚠️ Invoice {invoice.invoice_id} status is {squad_status}.")

    # 4. ONLY ONE REDIS CALL TO PUSH TO SSE
    messages = {
        "success": "Invoice payment received successfully.",
        "mismatch": "We received the wrong amount. A refund has been processed.",
        "expired": "This account has expired. Any funds sent will be refunded."
    }

    def push_to_redis():
        redis_client.setex(
            f"payment_status:{invoice.invoice_id}",
            600,
            json.dumps({
                "status": squad_status,
                "invoice_id": invoice.invoice_id,
                "message": messages.get(squad_status, f"Payment {squad_status}.")
            })
        )

    # Run Redis push ONLY if the database commits successfully
    transaction.on_commit(push_to_redis)
    
    return True




import logging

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





def push_disbursement_to_telegram_stream(restaurant, transfer_total, platform_fee, net_payout):
    owner_telegram_username = restaurant.owner_telegram_username

    if not owner_telegram_username:
        return 

    # Ensure the username has the @ symbol for Pyrogram
    if not owner_telegram_username.startswith('@'):
        owner_telegram_username = f"@{owner_telegram_username}"

    payload = {
        "event_type": "DAILY_DISBURSEMENT",
        "status": "success",
        "restaurant_id": restaurant.id,
        "restaurant_name": restaurant.name,
        "account_number": restaurant.account_number,
        "bank_name": restaurant.bank_name,

        # ONLY TRANSFER AMOUNTS
        "transfer_total": f"{transfer_total:,.2f}",
        "platform_fee": f"{platform_fee:,.2f}",
        "net_amount": f"{net_payout:,.2f}",
        
        "owner_telegram_username": owner_telegram_username
    }

    redis_client.xadd(
        "telegram:daily_disbursement",
        {"data": json.dumps(payload)},
        maxlen=2000,
        approximate=True 
    )



def push_invoice_reminder_to_telegram_stream(invoice, message_type, reminder_day, days_remaining):
    restaurant = invoice.restaurant
    owner_telegram_username = restaurant.owner_telegram_username

    if not owner_telegram_username:
        return 

    if not owner_telegram_username.startswith('@'):
        owner_telegram_username = f"@{owner_telegram_username}"

    payload = {
        "event_type": "INVOICE_REMINDER",
        "message_type": message_type, # "REMINDER", "URGENT", "FINAL_WARNING"
        "reminder_day": reminder_day,
        "days_remaining": max(0, days_remaining), # Prevent negative numbers
        
        "restaurant_id": restaurant.id,
        "restaurant_name": restaurant.name,
        "owner_telegram_username": owner_telegram_username,
        
        "month": invoice.month.strftime("%B %Y"),
        "amount_due": f"{invoice.total_amount_due:,.2f}",
        "due_date": invoice.due_date.strftime("%d %b %Y"),
        "business_type": restaurant.business_type,
        "invoice_id": invoice.invoice_id
    }

    redis_client.xadd(
        "telegram:invoice_reminders", # 👈 NEW ISOLATED STREAM
        {"data": json.dumps(payload)},
        maxlen=2000 
    )


# def push_unlock_message_to_telegram_stream():
#     pass

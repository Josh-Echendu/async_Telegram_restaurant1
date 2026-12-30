import json
import redis
from django.utils import timezone
from django.conf import settings
from orders.models import OrderBatch, CheckoutSession
from django.db import transaction
from decimal import Decimal, ROUND_UP 
from .models import LedgerEntry
import requests
import time
from datetime import datetime, timedelta


redis_client = redis.Redis.from_url(settings.REDIS_URL)


def create_ledger_entry(session, payment_method):
    gross = Decimal(str(session.amount_received or session.expected_amount or 0))
    if gross <= 0:
        return

    restaurant = session.restaurant
    business_type = (restaurant.business_type or "").lower()

    vat = Decimal(str(session.vat_amount or 0))
    bank_fee = Decimal(str(session.bank_fee or 0))
    delivery_fee = Decimal(str(session.delivery_fee or 0))

    subtotal = Decimal('0.00')
    commission = Decimal('0.00')

    if session.service_mode == 'delivery' or business_type == 'vendor':
        subtotal = gross - bank_fee - delivery_fee

        trial_start = restaurant.bot_created or restaurant.created_at
        if trial_start:
            days_active = (timezone.localdate() - trial_start.date()).days
            if days_active >= 30:
                commission = (subtotal * Decimal('0.01')).quantize(Decimal('0.01'), rounding=ROUND_UP)
    else:
        # Dine_in order
        subtotal = gross - vat - bank_fee
        commission = (subtotal * Decimal('0.01')).quantize(Decimal('0.01'), rounding=ROUND_UP)

    if payment_method == 'transfer':
        if session.service_mode == 'delivery' or business_type == 'vendor':
            
            # Add delivery fee back so vendor doesn't lose it
            restaurant_payout = (subtotal - commission) + delivery_fee
        else:
            # Restaurant gets food (minus 1%) + full VAT
            restaurant_payout = (subtotal - commission) + vat

        # Restaurant gets their food (minus 1%) + full VAT.
        # Platform keeps commission + bank_fee (Squad fee comes out of bank_fee externally).
        platform_fee = commission + bank_fee
        net_amount = restaurant_payout
        status = 'pending_payout'
    else:
    
        # Cash / POS: restaurant already holds gross.
        # Restaurant owes platform = 1% commission + bank_fee service fee.
        platform_fee = commission + bank_fee
        net_amount = Decimal('0.00') # no payout from platform
        status = 'pending_invoice'

    LedgerEntry.objects.get_or_create(
        checkout_session=session,
        defaults={
            'restaurant': restaurant,
            'payment_method': payment_method,
            'gross_amount': gross,
            'platform_fee': platform_fee,
            'net_amount': net_amount,
            'status': status,
        }
    )


from django.utils.dateparse import parse_datetime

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

    if squad_status == 'expired':
        latest_status, amount_received, rows = check_squad_transaction_status(session.transaction_reference)
        if latest_status == 'success':
            squad_status = 'success'
            webhook_payload = rows

    if webhook_payload:
        session.webhook_payload = webhook_payload

    if squad_status == 'success':

        now = timezone.now()
        session.payment_status = 'paid'
        session.payment_in_progress = False
        session.paid_at = now

        if amount_received:
            session.amount_received = Decimal(str(amount_received))
        else:
            session.amount_received = Decimal(str(session.expected_amount))

            # Use webhook_payload (works for both expired fallback and requery API)
            if isinstance(webhook_payload, list):
                paid_at_str = next(
                    (
                        row.get('created_at')
                        for row in webhook_payload
                        if (row.get('transaction_status') or '').lower() == 'success'
                    ),
                    None,
                )
                if paid_at_str:

                    # parse_datetime() converts that string into a Python datetime object:
                    parsed = parse_datetime(paid_at_str)
                    if parsed:
                        session.paid_at = parsed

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
            session.dine_session.closed_at = now
            session.dine_session.save(update_fields=['status', 'closed_at'])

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
        restaurant.is_accepting_orders = True

        # 👇 FIXED BILLING LOGIC HERE
        if restaurant.business_type == 'vendor':
            now = timezone.now()
            
            # If they pay BEFORE the due date, extend from the old due date
            if invoice.due_date and invoice.due_date > now:
                restaurant.next_billing_date = invoice.due_date + timedelta(days=30)
            else:
                # If they pay LATE, extend from today
                restaurant.next_billing_date = now + timedelta(days=30)

        if restaurant.business_type == 'vendor':

            now = timezone.now()
            
            # 👇 FIX: Compare date to date
            if invoice.due_date and invoice.due_date >= now.date():
                
                # They paid EARLY or ON TIME. Anchor to the immutable due_date. We add 30 days, and combine it with the exact time they paid today.
                target_date = invoice.due_date + timedelta(days=30)

                restaurant.next_billing_date = timezone.make_aware(datetime.combine(target_date, now.time()))
            else:

                # They paid LATE. Extend from today.
                restaurant.next_billing_date = now + timedelta(days=30)
            
        restaurant.save(update_fields=[
            'next_billing_date',
            'is_accepting_orders'
        ])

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

    RETRYABLE = {500, 502, 503, 504, 429}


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



def check_squad_payout_status(transaction_reference, max_retries=3):
    """
    Query Squad for the status of a payout.
    Returns: (status_string, data_or_message)
    status_string can be: 'success', 'failed', or 'processing'
    """
    url = "https://sandbox-api-d.squadco.com/payout/requery"
    headers = {
        "Authorization": f"Bearer {settings.SQUAD_SECRET_KEY}",
        "Content-Type": "application/json"
    }
    payload = {"transaction_reference": transaction_reference}

    # Retry on 500-level errors or 429 (Rate Limit)
    RETRYABLE = {500, 502, 503, 504, 429}

    for attempt in range(1, max_retries + 1):
        try:
            response = requests.post(url, json=payload, headers=headers, timeout=15)

            # Retry if we hit a server error or rate limit
            if response.status_code in RETRYABLE and attempt < max_retries:
                logger.warning(
                    f"Squad Payout Requery returned {response.status_code} for {transaction_reference} "
                    f"(attempt {attempt}/{max_retries}) — retrying..."
                )
                time.sleep(2 ** attempt)  # Exponential backoff: 2s, 4s
                continue

            data = response.json()

            # 1. SUCCESS (Squad confirms the money left)
            if response.status_code == 200 and data.get('success'):
                return 'success', data.get('data', {})

            # 2. NOT FOUND (Squad has no record of this reference)
            elif response.status_code == 404:
                return 'failed', data.get('message', 'Transaction not found')

            # 3. OTHER ERRORS (Invalid keys, missing params, etc.)
            else:
                return 'failed', data.get('message', 'Unknown API error')

        except requests.RequestException as e:
            logger.error(f"Network error checking payout {transaction_reference} (attempt {attempt}/{max_retries}): {e}")
            if attempt == max_retries:

                # If the network fails completely, we don't know the status. Leave as 'processing'.
                return 'processing', str(e)
            time.sleep(2 ** attempt)
            
        except Exception as e:
            logger.error(f"Unexpected error checking payout {transaction_reference}: {e}")
            if attempt == max_retries:
                
                # If the network fails completely, we don't know the status. Leave as 'processing'.
                return 'failed', str(e)
            time.sleep(2 ** attempt)


    return 'processing', 'Max retries reached'


def verify_squad_account_name(bank_code, account_number, max_retries=3):
    """
    Calls Squad API to verify the account name before initiating a payout.
    Returns: (success_bool, account_name, error_message)
    """
    url = "https://sandbox-api-d.squadco.com/payout/account/lookup"
    headers = {
        "Authorization": f"Bearer {settings.SQUAD_SECRET_KEY}",
        "Content-Type": "application/json"
    }
    payload = {
        "bank_code": bank_code,
        "account_number": account_number
    }

    # Retry on 500-level errors or 429 (Rate Limit)
    RETRYABLE = {500, 502, 503, 504, 429}

    for attempt in range(1, max_retries + 1):
        try:
            # Using POST as specified in the Squad docs
            response = requests.post(url, json=payload, headers=headers, timeout=25)

            # Retry if we hit a server error or rate limit
            if response.status_code in RETRYABLE and attempt < max_retries:
                logger.warning(
                    f"Squad Lookup returned {response.status_code} for {account_number} "
                    f"(attempt {attempt}/{max_retries}) — retrying..."
                )
                time.sleep(2 ** attempt)  # Exponential backoff: 2s, 4s
                continue

            data = response.json()

            # 1. SUCCESS (Account found)
            if response.status_code == 200 and data.get('success'):
                account_name = data.get('data', {}).get('account_name')
                return True, account_name, None

            # 2. CLIENT ERRORS (401, 403, 404, 400)
            else:
                error_msg = data.get('message', 'Unknown lookup error')
                logger.error(f"Squad Lookup failed for {account_number}: {error_msg}")
                return False, None, error_msg

        except requests.RequestException as e:
            logger.error(f"Network error during lookup for {account_number} (attempt {attempt}/{max_retries}): {e}")
            if attempt == max_retries:
                return False, None, "Network error. Could not reach Squad."
            time.sleep(2 ** attempt)
            
        except Exception as e:
            logger.error(f"Unexpected error during lookup for {account_number}: {e}")
            if attempt == max_retries:
                return False, None, "Unexpected error."
            time.sleep(2 ** attempt)

    return False, None, "Max retries reached."


def initiate_squad_transfer(restaurant, amount, transaction_reference, max_retries=3):
    """
    Initiates a fund transfer via Squad API.
    Returns: (success_bool, message_or_data)
    """
    url = "https://sandbox-api-d.squadco.com/payout/transfer"
    
    headers = {
        "Authorization": f"Bearer {settings.SQUAD_SECRET_KEY}",
        "Content-Type": "application/json"
    }

    # ⚠️ IMPORTANT: Squad requires the Merchant ID to be appended to the reference.
    # Ensure your `transaction_reference` generation logic includes this. 
    # e.g., "SBS5B8VU36_12345"
    
    payload = {
        "remark": f"Payout to {restaurant.name}",
        "bank_code": restaurant.bank_code,
        "currency_id": "NGN",
        "amount": str(amount), # Squad requires this as a string
        "account_number": restaurant.account_number,
        "transaction_reference": transaction_reference,
        "account_name": restaurant.bank_account_name
    }

    # Codes that should trigger an immediate retry
    RETRYABLE_CODES = {500, 502, 503, 504, 429}

    for attempt in range(1, max_retries + 1):
        try:
            response = requests.post(url, json=payload, headers=headers, timeout=20)
            data = response.json()

            # 1. Handle immediate retries for server errors / rate limits
            if response.status_code in RETRYABLE_CODES and attempt < max_retries:
                logger.warning(
                    f"Squad Transfer returned {response.status_code} for {transaction_reference} "
                    f"(attempt {attempt}/{max_retries}) — retrying..."
                )
                time.sleep(2 ** attempt)  # Exponential backoff: 2s, 4s
                continue

            # 2. SUCCESS
            if response.status_code == 200 and data.get('success'):
                return True, data.get('data', {})

            # 3. HANDLE SPECIFIC ERROR CODES
            status_code = response.status_code
            error_msg = data.get('message', 'Unknown error')
            
            if status_code == 424:
                # Timeout/Failed - This means we MUST requery to find out the true status
                logger.error(f"Squad Transfer TIMEOUT (424) for {transaction_reference}. Must requery.")
                return False, "424_Timeout"
                
            elif status_code == 400:
                logger.error(f"Squad Transfer Bad Request (400) for {transaction_reference}: {error_msg}")
                return False, f"Bad Request: {error_msg}"
                
            elif status_code in [401, 403]:
                logger.critical(f"Squad Transfer Auth Error ({status_code}) - Check your API Keys!")
                return False, "Authentication failed. Check API keys."
                
            elif status_code == 404:
                return False, "Not Found"
                
            elif status_code == 412:
                return False, "Reversed"
                
            elif status_code == 422:
                return False, "Unprocessed"
                
            else:
                return False, f"Failed with status {status_code}: {error_msg}"

        except requests.RequestException as e:
            logger.error(f"Network error on Transfer for {transaction_reference} (attempt {attempt}/{max_retries}): {e}")
            if attempt == max_retries:
                return False, f"Network Error: {str(e)}"
            time.sleep(2 ** attempt)
            
        except Exception as e:
            logger.error(f"Unexpected error on Transfer for {transaction_reference} (attempt {attempt}/{max_retries}): {e}")
            if attempt == max_retries:
                return False, f"Unexpected Error: {str(e)}"
            time.sleep(2 ** attempt)

    return False, "Max retries reached."



def push_disbursement_to_telegram_stream(restaurant, transfer_total, platform_fee, net_payout):
    owner_telegram_id = restaurant.owner_telegram_id

    if not owner_telegram_id:
        return 

    payload = {
        "event_type": "DAILY_DISBURSEMENT",
        "status": "success",
        "restaurant_id": restaurant.rid,
        "restaurant_name": restaurant.name,
        "account_number": restaurant.account_number,
        "bank_name": restaurant.bank_name,

        # ONLY TRANSFER AMOUNTS
        "transfer_total": f"{transfer_total:,.2f}",
        "platform_fee": f"{platform_fee:,.2f}",
        "net_amount": f"{net_payout:,.2f}",
        
        "owner_telegram_id": owner_telegram_id
    }

    redis_client.xadd(
        "telegram:daily_disbursement",
        {"data": json.dumps(payload)},
        maxlen=2000,
        approximate=True 
    )



def push_invoice_reminder_to_telegram_stream(invoice, message_type, reminder_day, days_remaining):
    restaurant = invoice.restaurant
    owner_telegram_id = restaurant.owner_telegram_id
    business_type = restaurant.business_type

    if not owner_telegram_id:
        return 

    payload = {
        "event_type": "INVOICE_REMINDER",
        "message_type": message_type, # "REMINDER", "URGENT", "FINAL_WARNING"
        "reminder_day": reminder_day,
        "days_remaining": max(0, days_remaining), # Prevent negative numbers
        
        "restaurant_id": restaurant.rid,
        "restaurant_name": restaurant.name,
        "owner_telegram_id": owner_telegram_id,
        
        "month": invoice.month.strftime("%B %Y"),
        "amount_due": f"{invoice.total_amount_due:,.2f}",
        "due_date": invoice.due_date.strftime("%d %b %Y"),
        "business_type": business_type,
        "invoice_id": invoice.invoice_id
    }

    redis_client.xadd(
        "telegram:invoice_reminders", # 👈 NEW ISOLATED STREAM
        {"data": json.dumps(payload)},
        maxlen=200
    )


# def push_unlock_message_to_telegram_stream():
#     pass
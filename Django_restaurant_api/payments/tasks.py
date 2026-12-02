from decimal import Decimal
import uuid

from restaurants.models import Restaurant
from celery import shared_task, group
from celery.signals import worker_ready
from django.db import transaction
from celery.exceptions import SoftTimeLimitExceeded
from django.db.models import OuterRef, Subquery, Sum, Value, F, Q
from datetime import datetime, timedelta
from typing import Optional
from django.conf import settings
from datetime import timedelta
from django.utils import timezone
from orders.models import CheckoutSession
from .utils import check_squad_transaction_status, process_squad_payment_status, push_disbursement_to_telegram_stream, push_invoice_reminder_to_telegram_stream
from .models import LedgerEntry, Payout, AuditInvoice


@shared_task(bind=True, max_retries=3)
def reconcile_pending_payments(self):
    cutoff_max_age = timezone.now() - timedelta(hours=24)
    
    # 👇 OPTIMIZATION 2: Use .iterator() to stream results instead of loading all into memory.
    # [
    #     (1, 'FORK-123'),
    #     (2, 'FORK-456')
    # ]
    pending_sessions = CheckoutSession.objects.filter(
        payment_status='unpaid',
        is_active=True,
        payment_in_progress=True,
        date_created__gte=cutoff_max_age,
        transaction_reference__isnull=False 
    ).values_list('id', 'transaction_reference').iterator(chunk_size=500)

    for id, transaction_reference in pending_sessions:
        
        # 1. Re-query Squad (NO LOCKS HELD - Safe!)
        latest_status, amount_received, rows = check_squad_transaction_status(transaction_reference)
        
        if latest_status in ['success', 'mismatch', 'expired']:
            
            # 2. NOW lock the row and update it
            with transaction.atomic():

                # 👇 Here we DO fetch the full model + related tables because 
                # process_squad_payment_status needs them
                locked_session = (
                    CheckoutSession.objects
                    .select_related('dine_session', 'restaurant')
                    .select_for_update(of=('self',)) 
                    .get(pk=id)
                )
                
                # Double-check idempotency inside the lock
                if locked_session.payment_status != 'paid':
                    process_squad_payment_status(
                        locked_session, 
                        latest_status, 
                        amount_received, 
                        webhook_payload=rows
                    )
                    print(f"✅ Background Job: Updated {locked_session.session_id} to {latest_status}")
                else:
                    print(f"ℹ️ Background Job: {locked_session.session_id} was already processed.")




@shared_task(bind=True, max_retries=3)
def disburse_daily_transfers(self):
    logger.info("🚀 Starting daily transfer disbursement...")
    
    restaurants_with_pending = (
        LedgerEntry.objects
        .filter(status='pending_payout', payment_method='transfer')
        .values_list('restaurant_id', flat=True)
        .distinct()
    )

    for restaurant_id in restaurants_with_pending:
        try:
            with transaction.atomic():
                pending_entries = list(
                    LedgerEntry.objects
                    .select_for_update(skip_locked=True)
                    # 👇 FIX 4: Added select_related so we don't hit the DB again for bank details
                    .select_related('restaurant') 
                    .filter(restaurant_id=restaurant_id, status='pending_payout', payment_method='transfer')
                )
                
                if not pending_entries:
                    continue
                    
                restaurant = pending_entries[0].restaurant
                
                gross_amount = sum(entry.gross_amount for entry in pending_entries)
                total_net = sum(entry.net_amount for entry in pending_entries)
                platform_fee = sum(entry.platform_fee for entry in pending_entries)
                
                if total_net < Decimal('100.00'):
                    continue
                    
                if not all([restaurant.bank_code, restaurant.account_number]):
                    logger.warning(f"Missing bank details for {restaurant.rid}. Skipping.")
                    continue

                reference = f"PAYOUT-{restaurant.rid}-{uuid.uuid4().hex[:8].upper()}"
                payout = Payout.objects.create(
                    restaurant=restaurant,
                    amount=total_net,
                    reference=reference,
                    status='processing'
                )
                
                # Assign the new values in memory
                for entry in pending_entries:
                    entry.status = 'paid_out'
                    entry.payout = payout

                # 👇 Bulk update in ONE database query
                LedgerEntry.objects.bulk_update(pending_entries, ['status', 'payout'])

            # Call Squad API OUTSIDE the lock
            success, msg = initiate_squad_transfer(restaurant, total_net, reference)
            
            with transaction.atomic():
                if success:
                    payout.status = 'success'
                    payout.processed_at = timezone.now()
                    payout.save()
                    logger.info(f"✅ Transfer payout success for {restaurant.rid}: ₦{total_net}")

                else:
                    payout.status = 'failed'
                    payout.failure_reason = msg
                    payout.save()
                    # Revert entries so they try again tomorrow
                    LedgerEntry.objects.filter(payout=payout).update(status='pending_payout')
                    logger.error(f"❌ Transfer payout failed for {restaurant.rid}: {msg}")


            # 👇 FIX: Push to Telegram OUTSIDE the DB transaction
            # If this fails, the DB has already safely saved the successful payout.
            if success:
                try:
                    push_disbursement_to_telegram_stream(restaurant, gross_amount, platform_fee, total_net)
                except Exception as e:
                    # If Redis is down, log it, but DO NOT crash the Celery task.
                    logger.error(f"⚠️ Failed to push Telegram stream for {restaurant.rid}: {e}")

        except Exception as e:
            logger.error(f"Unexpected error processing restaurant {restaurant_id}: {e}")




@shared_task(bind=True, max_retries=3)
@transaction.atomic()
def generate_monthly_invoices(self):
    logger.info("🚀 Starting monthly invoice generation...")

    today = timezone.now().date()
    first_day_this_month = today.replace(day=1)
    last_month_end = first_day_this_month - timedelta(days=1)
    last_month_start = last_month_end.replace(day=1) 

    active_restaurants = (
        LedgerEntry.objects
        .filter(created_at__date__gte=last_month_start, created_at__date__lte=last_month_end)
        .values_list('restaurant__rid', flat=True)
        .distinct()
    )

    for rid in active_restaurants:
        restaurant = Restaurant.objects.get(rid=rid)
        business_type = (restaurant.business_type or "").lower()

        # 👇 NEW LOGIC: Handle Vendors vs Restaurants
        if business_type == 'vendor':

            # VENDORS: Flat ₦6,500 fee, no math, no cash/pos
            amount_to_invoice = Decimal('6500.00')
            cash_pos_fee = Decimal('0.00')
            retainer_shortfall = Decimal('6500.00') # Storing the flat fee here
            
        else:

            # RESTAURANTS: The original retainer + cash/pos math
            transfer_fees = LedgerEntry.objects.filter(
                restaurant=restaurant,
                payment_method='transfer',
                created_at__date__gte=last_month_start,
                created_at__date__lte=last_month_end
            ).aggregate(total=Sum('platform_fee'))['total'] or Decimal('0.00')

            cash_pos_fee = LedgerEntry.objects.filter(
                restaurant=restaurant,
                payment_method__in=['cash', 'pos'],
                status='pending_invoice', 
                created_at__date__gte=last_month_start,
                created_at__date__lte=last_month_end
            ).aggregate(total=Sum('platform_fee'))['total'] or Decimal('0.00')

            total_fees = transfer_fees + cash_pos_fee

            MINIMUM_RETAINER = Decimal('25000.00')
            retainer_shortfall = Decimal('0.00')

            if total_fees < MINIMUM_RETAINER:
                retainer_shortfall = MINIMUM_RETAINER - total_fees

            amount_to_invoice = cash_pos_fee + retainer_shortfall

            if amount_to_invoice <= 0:
                continue # They owe nothing (Restaurants only)

        # 3. Create the Invoice (Runs for both Vendors and Restaurants)
        AuditInvoice.objects.create(
            restaurant=restaurant,
            month=last_month_start,
            cash_pos_fee=cash_pos_fee,
            retainer_shortfall=retainer_shortfall,
            total_amount_due=amount_to_invoice,
            due_date=today + timedelta(days=7)
        )

        # 4. Mark the Cash/POS entries as invoiced (Will be 0 for vendors)
        LedgerEntry.objects.filter(
            restaurant=restaurant,
            payment_method__in=['cash', 'pos'],
            status='pending_invoice',
            created_at__date__gte=last_month_start,
            created_at__date__lte=last_month_end
        ).update(status='invoiced')

        logger.info(f"📄 Generated invoice for {restaurant.rid} ({business_type}): ₦{amount_to_invoice}")



import logging

logger = logging.getLogger(__name__)

@shared_task(bind=True, max_retries=3)
def send_invoice_reminders(self):
    logger.info("🔔 Starting daily invoice reminder check...")
    
    today = timezone.now().date()
    
    # Fetch ONLY pending or overdue invoices
    pending_invoices = AuditInvoice.objects.filter(
        status__in=['pending']
    ).select_related('restaurant')

    for invoice in pending_invoices:

        # 1. Calculate exact days remaining until the due_date
        days_remaining = (invoice.due_date - today).days

        # 2. Calculate days since the invoice was created
        # Example: Created_at on Nov 1. Today is Nov 3. Days = 2.
        days_since_issue = (today - invoice.created_at.date()).days
        
        reminder_day = None
        message_type = ""

        # 3. Determine the milestone
        if days_since_issue >= 6 and invoice.last_reminder_day < 6:
            reminder_day = 6
            message_type = "FINAL_WARNING"
        elif days_since_issue >= 4 and invoice.last_reminder_day < 4:
            reminder_day = 4
            message_type = "URGENT"
        elif days_since_issue >= 2 and invoice.last_reminder_day < 2:
            reminder_day = 2
            message_type = "REMINDER"
        elif days_since_issue >= 0 and invoice.last_reminder_day == 0:
            # Day 0 is tricky, we might already have sent it upon creation.
            # If you send it immediately upon creation, ignore Day 0.
            reminder_day = 0
            message_type = "FRIENDLY_NOTICE"

        # 4. If a milestone is hit, push to Redis
        if reminder_day:
            push_invoice_reminder_to_telegram_stream(
                invoice=invoice,
                message_type=message_type,
                reminder_day=reminder_day,
                days_remaining= max(0, days_remaining) 
            )
            
            # 5. Mark as sent so we don't send it again tomorrow
            invoice.last_reminder_day = reminder_day
            invoice.save(update_fields=['last_reminder_day'])
            logger.info(f"📨 Queued {message_type} for {invoice.restaurant.name}")


@shared_task(bind=True, max_retries=3)
def mark_invoices_overdue(self):
    today = timezone.now().date()
    
    # Find pending invoices where the due date has strictly passed
    overdue_invoices = AuditInvoice.objects.filter(
        status='pending',
        due_date__lt=today
    )

    if not overdue_invoices:
        return

    # Bulk update is much faster and safer
    updated_count = overdue_invoices.update(status='overdue')
    
    if updated_count > 0:
        logger.info(f"⚠️ Marked {updated_count} invoices as OVERDUE.")



@shared_task(bind=True, max_retries=3)
def enforce_invoice_payments(self):
    today = timezone.now().date()
    
    # 1. Get distinct restaurant IDs that need locking
    # Note: We add 'restaurant__is_bot_active=True' so we don't waste DB writes on already locked bots
    restaurant_ids = list(
        AuditInvoice.objects.filter(
            status='overdue',
            due_date__lt=today,
            # restaurant__is_bot_active=True
        ).values_list('restaurant_id', flat=True).distinct()
    )

    if not restaurant_ids:
        return # Nothing to do

    # 2. Bulk update the restaurants (Takes milliseconds)
    with transaction.atomic():
        updated_count = Restaurant.objects.filter(id__in=restaurant_ids).update(
            is_bot_active=False,
            is_whatsapp_active=False
        )
        
    # 3. Log the result so you have a paper trail
    logger.warning(
        f"🔒 Locked {updated_count} bots due to unpaid invoices. "
        f"Restaurant IDs: {restaurant_ids}"
    )



# app.conf.beat_schedule = {
#     'disburse-daily-transfers': {
#         'task': 'orders.tasks.disburse_daily_transfers',
#         'schedule': crontab(hour=6, minute=0), # 6 AM Daily
#     },

#     'generate-monthly-invoices': {
#         'task': 'orders.tasks.generate_monthly_invoices',
#         'schedule': crontab(hour=7, minute=0, day_of_month=1), # 7:00 AM on the 1st
#     },

#     'send-invoice-reminders': {
#         'task': 'orders.tasks.send_invoice_reminders',
#         'schedule': crontab(hour=8, minute=0), # 8 AM Daily
#     },

#     'mark-invoices-overdue': {
#         'task': 'orders.tasks.mark_invoices_overdue',
#         'schedule': crontab(hour=9, minute=0), # 9 AM Daily
#     },

#     'enforce-invoice-payments': {
#         'task': 'orders.tasks.enforce_invoice_payments',
#         'schedule': crontab(hour=10, minute=0), # 10 AM Daily
#     },
# }




# In your Celery Beat schedule (celery.py):
# app.conf.beat_schedule = {
#     'requery-pending-payments-every-15-mins': {
#         'task': 'payments.tasks.reconcile_pending_payments',
#         'schedule': 900.0, # 15 minutes
#     },
# }
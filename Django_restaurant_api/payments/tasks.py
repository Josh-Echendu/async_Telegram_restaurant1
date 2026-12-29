from decimal import Decimal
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
from .utils import (
    check_squad_transaction_status, process_squad_payment_status,
    push_disbursement_to_telegram_stream, push_invoice_reminder_to_telegram_stream,
    verify_squad_account_name, check_squad_payout_status, initiate_squad_transfer
)
from .models import LedgerEntry, Payout, AuditInvoice
from .service import save_unique_reference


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
            payout = None
            total_net = Decimal('0.00')
            
            # 👇 1. FETCH RESTAURANT FIRST (No locks)
            restaurant = Restaurant.objects.filter(id=restaurant_id).first()
            if not restaurant:
                continue

            if not all([restaurant.bank_code, restaurant.account_number]):
                logger.warning(f"Missing bank details for {restaurant.rid}. Skipping.")
                continue

            # 👇 2. NETWORK LOOKUP (NO LOCKS HELD)
            is_valid, account_name, error = verify_squad_account_name(
                restaurant.bank_code, restaurant.account_number
            )

            if not is_valid:
                logger.error(f"❌ Account Lookup failed for {restaurant.rid}: {error}")
                continue 

            if account_name and restaurant.bank_account_name:
                if account_name.strip().lower() != restaurant.bank_account_name.strip().lower():
                    logger.warning(
                        f"⚠️ Name mismatch for {restaurant.rid}. "
                        f"DB: '{restaurant.bank_account_name}' | Squad: '{account_name}'. Skipping payout."
                    )
                    continue

            # 👇 3. NOW OPEN THE TRANSACTION (Fast operations only)
            with transaction.atomic():
                pending_entries = list(
                    LedgerEntry.objects
                    .select_for_update(skip_locked=True)                    
                    .filter(restaurant_id=restaurant_id, status='pending_payout', payment_method='transfer')
                )
                
                if not pending_entries:
                    continue
                    
                gross_amount = sum(entry.gross_amount for entry in pending_entries)
                total_net = sum(entry.net_amount for entry in pending_entries)
                platform_fee = sum(entry.platform_fee for entry in pending_entries)
                
                if total_net < Decimal('100.00'):
                    continue
                                
                payout = Payout.objects.create(
                    restaurant=restaurant, 
                    amount=total_net, 
                    status='processing'
                )
                payout = save_unique_reference(payout=payout)
                
                for entry in pending_entries:
                    entry.status = 'processing'
                    entry.payout = payout

                LedgerEntry.objects.bulk_update(pending_entries, ['status', 'payout'])

            # 👇 4. CALL SQUAD TRANSFER API (NO LOCKS HELD)
            success, msg = initiate_squad_transfer(restaurant, total_net, payout.reference)
            
            with transaction.atomic():

                # Lock the payout row to safely update it
                locked_payout = Payout.objects.select_for_update().get(pk=payout.pk)
                
                if success:
                    locked_payout.status = 'success'
                    locked_payout.processed_at = timezone.now()
                    locked_payout.save()
                    
                    LedgerEntry.objects.filter(payout=locked_payout).update(status='paid_out')
                    logger.info(f"✅ Transfer payout success for {restaurant.rid}: ₦{total_net}")

                else:
                    locked_payout.status = 'failed'
                    locked_payout.failure_reason = msg
                    locked_payout.save()
                    # Note: LedgerEntry remains 'processing' so the reconciler picks it up
                    logger.error(f"❌ Transfer failed for {restaurant.rid}: {msg}. Reconciler will handle it.")

            # 👇 5. SEND TELEGRAM MESSAGE (NO LOCKS HELD)
            if success:
                try:
                    push_disbursement_to_telegram_stream(restaurant, gross_amount, platform_fee, total_net)
                except Exception as e:
                    logger.error(f"⚠️ Failed to push Telegram stream for {restaurant.rid}: {e}")

        except Exception as e:
            logger.error(f"Unexpected error processing restaurant {restaurant_id}: {e}")



def _send_reconciled_telegram_message(restaurant, entries):
    """Helper function to send the Telegram message after a successful reconciliation."""
    gross_amount = sum(entry.gross_amount for entry in entries)
    total_net = sum(entry.net_amount for entry in entries)
    platform_fee = sum(entry.platform_fee for entry in entries)
    
    push_disbursement_to_telegram_stream(restaurant, gross_amount, platform_fee, total_net)


@shared_task(bind=True, max_retries=3)
def reconcile_stuck_payouts(self):
    logger.info("🔄 Checking for stuck payouts...")

    cutoff = timezone.now() - timedelta(hours=1)
    
    stuck_payouts = Payout.objects.filter(
        status__in=['failed', 'processing'],
        created_at__lt=cutoff, 
    ).select_related('restaurant').iterator(chunk_size=100)

    for payout in stuck_payouts:
        restaurant = payout.restaurant
        
        # 2. Ask Squad for the truth (Network I/O - NO LOCKS HELD)
        squad_status, data_or_msg = check_squad_payout_status(payout.reference)

        # ─── CASE A: Squad says it was a SUCCESS ───
        if squad_status == 'success':
            with transaction.atomic():
                locked_payout = Payout.objects.select_for_update().get(pk=payout.pk)
                
                if locked_payout.status != 'success':
                    locked_payout.status = 'success'
                    locked_payout.processed_at = timezone.now()
                    locked_payout.save()
                    
                    # 👇 FIX 1: Fetch the actual entries BEFORE updating them
                    entries = list(LedgerEntry.objects.filter(payout=locked_payout))
                    LedgerEntry.objects.filter(payout=locked_payout).update(status='paid_out')
                    
                    logger.info(f"✅ Reconciled: Payout {payout.reference} was successful.")

                    # 👇 FIX 2: Bind variables by value in the lambda
                    transaction.on_commit(lambda r=restaurant, e=entries: _send_reconciled_telegram_message(r, e))


        # ─── CASE B: Squad confirms it FAILED ───
        elif squad_status == 'failed':

            if payout.retry_count >= 3:
                logger.error(f"🛑 Payout {payout.reference} failed 3 times permanently. Giving up.")

                # Revert the LedgerEntry so the restaurant can fix their bank details
                LedgerEntry.objects.filter(payout=payout).update(status='pending_payout')
                continue

            logger.info(f"🔄 Squad says {payout.reference} failed. Retrying transfer...")
            
            # 3. Retry the transfer (Network I/O - NO LOCKS HELD)
            success, retry_msg = initiate_squad_transfer(restaurant, payout.amount, payout.reference)
            
            if success:
                with transaction.atomic():
                    locked_payout = Payout.objects.select_for_update().get(pk=payout.pk)
                    locked_payout.status = 'success'
                    locked_payout.processed_at = timezone.now()
                    locked_payout.save()
                    
                    # 👇 FIX 1: Fetch the actual entries
                    entries = list(LedgerEntry.objects.filter(payout=locked_payout))
                    LedgerEntry.objects.filter(payout=locked_payout).update(status='paid_out')
                    
                    logger.info(f"✅ Retry success for {payout.reference}.")

                    # 👇 FIX 2: Bind variables
                    transaction.on_commit(lambda r=restaurant, e=entries: _send_reconciled_telegram_message(r, e))
            else:
                with transaction.atomic():
                    locked_payout = Payout.objects.select_for_update().get(pk=payout.pk)
                    locked_payout.failure_reason = retry_msg
                    locked_payout.retry_count += 1 # 👈 Increment
                    locked_payout.save()
                    logger.warning(f"⚠️ Retry failed again for {payout.reference}.")
        
        # ─── CASE C: We don't know yet (Network timeout / 500) ───
        elif squad_status == 'processing':
            logger.info(f"⏳ Payout {payout.reference} is still in limbo. Will check again later.")




@shared_task(bind=True, max_retries=3)
@transaction.atomic()
def process_vendor_billing_cycle(self):
    logger.info("🚀 Starting daily vendor billing cycle check...")
    
    # 👇 Use localdate() to avoid time-drift
    today = timezone.localdate()
    
    vendors = Restaurant.objects.filter(
        business_type='vendor', 
        next_billing_date__isnull=False, 
        bot_created__isnull=False
    )

    for vendor in vendors:

        # 👇 Extract the pure date from the DateTimeField
        billing_date = vendor.next_billing_date.date()
        
        # 👇 Now the math is exact (e.g., Dec 30 - Dec 23 = 7 days)
        days_until_due = (billing_date - today).days

        # 👇 ONLY create invoice if it's 7 days (or less) before the due date
        if 0 <= days_until_due <= 7:
            
            # 👇 Compare Date to Date
            invoice_exists = AuditInvoice.objects.filter(
                restaurant=vendor, 
                due_date=billing_date
            ).exists()

            billing_month = billing_date.replace(day=1)

            if not invoice_exists:
                AuditInvoice.objects.create(
                    restaurant=vendor,
                    month=billing_month, 
                    cash_pos_fee=Decimal('0.00'),
                    retainer_shortfall=Decimal('6500.00'),
                    total_amount_due=Decimal('6500.00'),
                    due_date=billing_date, # 👈 Pass the pure date
                    status='pending'
                )
                logger.info(f"📄 Generated ₦6,500 vendor invoice for {vendor.rid} due on {billing_date}")




@shared_task(bind=True, max_retries=3)
@transaction.atomic()
def generate_monthly_invoices(self):
    logger.info("🚀 Starting monthly invoice generation for RESTAURANTS...")

    # 2026-12-29  (Date object) 
    today = timezone.localdate()

    # 2026-12-01  (Date object)
    first_day_this_month = today.replace(day=1)

    # 2026-11-30  (Date object)
    last_month_end = first_day_this_month - timedelta(days=1)
    
    # 2026-11-01  (Date object)
    last_month_start = last_month_end.replace(day=1)

    active_restaurants = (
        LedgerEntry.objects
        .filter(
            created_at__date__gte=last_month_start,
            created_at__date__lte=last_month_end,
            restaurant__business_type='restaurant',
        )
        .values_list('restaurant__rid', flat=True)
        .distinct()
    )

    MINIMUM_RETAINER = Decimal('50000.00')

    for rid in active_restaurants:
        try:
            with transaction.atomic():
                restaurant = Restaurant.objects.get(rid=rid)

                # Avoid duplicates if task runs twice
                if AuditInvoice.objects.filter(
                    restaurant=restaurant,
                    month=last_month_start,
                ).exists():
                    logger.info(f"⏭️ Invoice already exists for {restaurant.rid} — skipping")
                    continue

                transfer_fees = (
                    LedgerEntry.objects
                    .filter(
                        restaurant=restaurant,
                        payment_method='transfer',
                        created_at__date__gte=last_month_start,
                        created_at__date__lte=last_month_end,
                    )
                    .aggregate(total=Sum('platform_fee'))['total']
                    or Decimal('0.00')
                )

                cash_pos_entries = LedgerEntry.objects.filter(
                    restaurant=restaurant,
                    payment_method__in=['cash', 'pos'],
                    status='pending_invoice',
                    created_at__date__gte=last_month_start,
                    created_at__date__lte=last_month_end,
                )

                cash_pos_fee = (
                    cash_pos_entries.aggregate(total=Sum('platform_fee'))['total']
                    or Decimal('0.00')
                )

                total_fees = transfer_fees + cash_pos_fee

                retainer_shortfall = Decimal('0.00')
                if total_fees < MINIMUM_RETAINER:
                    retainer_shortfall = MINIMUM_RETAINER - total_fees

                amount_to_invoice = cash_pos_fee + retainer_shortfall

                if amount_to_invoice > 0:
                    AuditInvoice.objects.create(
                        restaurant=restaurant,
                        month=last_month_start,
                        cash_pos_fee=cash_pos_fee,
                        retainer_shortfall=retainer_shortfall,
                        total_amount_due=amount_to_invoice,
                        due_date=today + timedelta(days=7),
                    )
                    logger.info(
                        f"📄 Invoice created for {restaurant.rid}: "
                        f"₦{amount_to_invoice} "
                        f"(cash_pos={cash_pos_fee}, shortfall={retainer_shortfall})"
                    )
                else:
                    logger.info(f"✅ {restaurant.rid} owes nothing this month")

                # Always mark pending cash/pos entries as invoiced,
                # even if fee happened to be zero, so they don't linger.
                cash_pos_entries.update(status='invoiced')

        except Exception as e:
            logger.exception(f"❌ Failed generating invoice for {rid}: {e}")
            # Optional: continue to next restaurant instead of aborting all
            continue

import logging

logger = logging.getLogger(__name__)

@shared_task(bind=True, max_retries=3)
def send_invoice_reminders(self):
    logger.info("🔔 Starting daily invoice reminder check...")
    
    today = timezone.now().date()
    
    # Fetch ONLY pending or overdue invoices
    pending_invoices = AuditInvoice.objects.filter(
        status__in=['pending'],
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
        elif days_since_issue >= 0 and invoice.last_reminder_day < 0:
            pass
            # Day 0 is tricky, we might already have sent it upon creation.
            # If you send it immediately upon creation, ignore Day 0.
            # reminder_day = 0
            # message_type = "FRIENDLY_NOTICE"

        # 4. If a milestone is hit, push to Redis
        if reminder_day:
            push_invoice_reminder_to_telegram_stream(
                invoice=invoice,
                message_type=message_type,
                reminder_day=reminder_day,
                days_remaining= max(0, days_remaining),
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
        due_date__lt=today,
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
            restaurant__is_accepting_orders=True
        ).values_list('restaurant_id', flat=True).distinct()
    )

    if not restaurant_ids:
        return # Nothing to do

    # 2. Bulk update the restaurants (Takes milliseconds)
    with transaction.atomic():
        updated_count = Restaurant.objects.filter(id__in=restaurant_ids).update(
            is_accepting_orders=False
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
#         'schedule': crontab(hour=7, minute=0, day_of_month=1), # 1st of month
#     },
#     'process-vendor-billing-cycle': {
#         'task': 'orders.tasks.process_vendor_billing_cycle',
#         'schedule': crontab(hour=7, minute=30), # 7:30 AM Daily 👈 NEW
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
#     'reconcile-stuck-payouts': {
#         'task': 'orders.tasks.reconcile_stuck_payouts',
#         # Runs at :00 and :30 of every hour (e.g., 6:00, 6:30, 7:00, 7:30)
#         'schedule': crontab(minute='0,30'), 
#     },
# }


# # In your Celery Beat schedule (celery.py):
# # app.conf.beat_schedule = {
# #     'requery-pending-payments-every-15-mins': {
# #         'task': 'payments.tasks.reconcile_pending_payments',
# #         'schedule': 900.0, # 15 minutes
# #     },
# # }
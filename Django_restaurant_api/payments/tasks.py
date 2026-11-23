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
from .utils import check_squad_transaction_status, process_squad_payment_status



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


# In your Celery Beat schedule (celery.py):
# app.conf.beat_schedule = {
#     'requery-pending-payments-every-15-mins': {
#         'task': 'payments.tasks.reconcile_pending_payments',
#         'schedule': 900.0, # 15 minutes
#     },
# }
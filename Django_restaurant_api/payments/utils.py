import json
import redis
from decimal import Decimal
from django.utils import timezone
from django.conf import settings
from orders.models import OrderBatch

redis_client = redis.Redis.from_url(settings.REDIS_URL)

def process_squad_payment_status(session, squad_status, amount_received=None, webhook_payload=None):
    """
    Reusable function to handle a payment status update from Squad.
    Used by Webhook, Re-query API, and Celery Cron Job.
    """
    if not session:
        return False

    squad_status = squad_status.lower()
    
    # If session is already paid, do nothing (Idempotency)
    if session.payment_status == 'paid':
        return True

    if webhook_payload:
        session.webhook_payload = webhook_payload

    if squad_status == 'success':
        session.payment_status = 'paid'
        session.payment_in_progress = False
        session.paid_at = timezone.now()
        
        if amount_received:
            session.amount_received = Decimal(str(amount_received))
            
        session.is_active = False
        session.bank_choice = 'gtb'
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

        # Remove user's active session from Redis
        if session.platform == 'telegram':
            redis_key = f"telegram_dine_user_session:{session.restaurant.rid}:{session.telegram_user.telegram_id}"
            redis_client.delete(redis_key)
        elif session.platform == 'whatsapp':
            redis_key = f"whatsapp_dine_user_session:{session.restaurant.rid}:{session.telegram_user.whatsapp_id}"
            redis_client.delete(redis_key)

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
    
    redis_client.setex(
        f"payment_status:{session.session_id}",
        600,
        json.dumps({
            "status": squad_status,
            "session_id": session.session_id,
            "message": messages.get(squad_status, f"Payment {squad_status}.")
        })
    )

    # Clear the cached active virtual account so a new one can be generated if needed
    redis_client.delete(f"active_squad_account:{session.session_id}")
    
    return True
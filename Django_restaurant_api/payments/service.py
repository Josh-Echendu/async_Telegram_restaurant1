import uuid
import hashlib
import hmac
import logging
from decimal import Decimal, ROUND_UP
from django.conf import settings
from django.urls import reverse
import jwt
from django.db import transaction, IntegrityError



def save_unique_reference(session=None, invoice=None, payout=None, max_retries=3):
    """Save session or invoice with retry on transaction_reference collision."""
    for attempt in range(max_retries):
        
        # 👇 transaction.atomic() inside the loop is perfect
        with transaction.atomic():
            try:
                if session:
                    session.transaction_reference = generate_transaction_reference(session.session_id)
                    session.save(update_fields=['transaction_reference'])
                    return session
                elif invoice:
                    invoice.transaction_ref = generate_transaction_reference(invoice.invoice_id)
                    invoice.save(update_fields=['transaction_ref'])
                    return invoice
                elif payout:
                    payout.reference = generate_transaction_reference(payout.payout_pid)
                    payout.save(update_fields=['reference'])
                    return payout
            except IntegrityError:
                if attempt == max_retries - 1:
                    raise
                continue
                
    return session or invoice or payout # 👈 Safe fallback return



def generate_transaction_reference(id_val):
    """
    Generate a unique, idempotent transaction reference.
    Format: FORK-ses_...-uuid or INV_...-uuid
    """
    if not id_val:
        return None
        
    unique_suffix = uuid.uuid4().hex[:12]
    clean_id = str(id_val).lower()

    if clean_id.startswith('ses'):
        return f"FORK-{clean_id}-{unique_suffix}"
    elif clean_id.startswith('inv_'):
        return f"{clean_id}-{unique_suffix}".upper()
    elif clean_id.startswith('payout_'):
        return f"{settings.SQUAD_MERCHANT_ID}-{clean_id}-{unique_suffix}".upper()
    else:
        # Fallback just in case
        return f"REF-{clean_id}-{unique_suffix}".upper()



import math


# SQUAD_BASE_RATE = Decimal('0.0025')
# SQUAD_VAT_RATE = Decimal('0.075')
# SQUAD_TOTAL_RATE = SQUAD_BASE_RATE * (Decimal('1') + SQUAD_VAT_RATE)  # 0.0026875

# SQUAD_CAP_BASE_FEE = Decimal('1000')
# SQUAD_CAP_TOTAL_FEE = SQUAD_CAP_BASE_FEE * (Decimal('1') + SQUAD_VAT_RATE)  # 1075
# SQUAD_CAP_GROSS_THRESHOLD = Decimal('400000') - SQUAD_CAP_TOTAL_FEE  # 398925

# if grand_total <= SQUAD_CAP_GROSS_THRESHOLD:
#     transfer_total = math.ceil(grand_total / (Decimal('1') - SQUAD_TOTAL_RATE))
# else:
#     transfer_total = math.ceil(grand_total + SQUAD_CAP_TOTAL_FEE)

# transfer_fee = transfer_total - grand_total


def calculate_payment_amounts(subtotal, service_mode, restaurant):
    delivery_fee = Decimal('0.00')
    vat = Decimal('0.00')
    
    if service_mode == 'delivery':
        delivery_fee = Decimal(str(restaurant.delivery_fee)) if restaurant.delivery_fee else Decimal('0.00')
        grand_total = subtotal + delivery_fee
    else:
        # Calculate VAT and round to 2 decimal places
        vat = (subtotal * Decimal('0.075')).quantize(Decimal('0.01'), rounding=ROUND_UP)
        grand_total = subtotal + vat

    # Transfer Fee: Squad 0.25% + 7.5% VAT on that fee (0.26875% effective), capped at ₦1,000 base (₦1,075 total)
    SQUAD_TOTAL_RATE = Decimal('0.0026875')          # 0.25% * 1.075 (0.25% * 1 + 7.5%)
    SQUAD_CAP_TOTAL_FEE = Decimal('1075.00')         # 1000 base + 75 VAT
    SQUAD_CAP_GROSS_THRESHOLD = Decimal('398925.00') # 400,000 - 1,075


    if grand_total <= SQUAD_CAP_GROSS_THRESHOLD:
        transfer_total = math.ceil(grand_total / (Decimal('1') - SQUAD_TOTAL_RATE))
    else:
        transfer_total = math.ceil(grand_total + SQUAD_CAP_TOTAL_FEE)

    transfer_fee = Decimal(str(transfer_total)) - grand_total

    card_fee_raw = grand_total * Decimal('0.015')
    card_fee = math.ceil(card_fee_raw)
    card_total = grand_total + Decimal(card_fee)

    return {
        'total_price': subtotal,
        'vat': vat,
        'grand_total': grand_total,
        'transfer_fee': transfer_fee,
        'transfer_total': transfer_total,
        'card_fee': card_fee,
        'card_total': math.ceil(card_total),
    }
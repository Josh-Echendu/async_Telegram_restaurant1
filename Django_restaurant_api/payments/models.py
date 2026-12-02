from django.core.exceptions import ValidationError
import uuid
from django.db import models
from django.utils import timezone
from decimal import Decimal

class LedgerEntry(models.Model):

    PAYMENT_METHODS = (
        ('transfer', 'Bank Transfer'),
        ('cash', 'Cash'),
        ('pos', 'POS'),
    )

    STATUS_CHOICES = (
        ('pending_payout', 'Pending Payout'), 
        ('paid_out', 'Paid Out'),             
        ('pending_invoice', 'Pending Invoice'), 
        ('invoiced', 'Invoiced'),             
    )
    
    restaurant = models.ForeignKey('restaurants.Restaurant', on_delete=models.PROTECT, related_name='ledger_entries',
        help_text="The restaurant this financial record belongs to."
    )

    checkout_session = models.OneToOneField('orders.CheckoutSession', on_delete=models.PROTECT, related_name='ledger_entry',
        help_text="The specific customer order and payment this ledger entry is tracking."
    )

    payout = models.ForeignKey('Payout', on_delete=models.SET_NULL, null=True, blank=True, related_name='ledger_payout',
        help_text="The specific bank transfer batch that paid out this entry (Leave blank for Cash/POS orders)."
    )
    
    payment_method = models.CharField(max_length=20, choices=PAYMENT_METHODS,
        help_text="How the customer paid for this order (Bank Transfer, Cash, or POS)."
    )

    gross_amount = models.DecimalField(max_digits=12, decimal_places=2,
        help_text="The total amount the customer paid for the order before any platform fees."
    )

    platform_fee = models.DecimalField(max_digits=12, decimal_places=2,
        help_text="The (1%) fraud-audit fee the platform keeps from this order."
    ) 

    net_amount = models.DecimalField(max_digits=12, decimal_places=2,
        help_text="The amount owed to the restaurant(99%) (Gross Amount minus Platform Fee)."
    ) 
    
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending_payout', db_index=True,
        help_text="The current state of these funds (Waiting for bank payout or waiting for monthly invoice)."
    )

    created_at = models.DateTimeField(auto_now_add=True,
        help_text="The exact date and time this ledger entry was generated."
    )
    

    class Meta:
        indexes = [
            models.Index(fields=['restaurant', 'status']),
            models.Index(fields=['payment_method', 'status']),
        ]


class Payout(models.Model):

    STATUS_CHOICES = (
        ('processing', 'Processing'),
        ('success', 'Success'),
        ('failed', 'Failed'),
    )
    
    restaurant = models.ForeignKey('restaurants.Restaurant', on_delete=models.PROTECT, related_name='payouts',
        help_text="The restaurant receiving this bank transfer."
    )

    amount = models.DecimalField(max_digits=12, decimal_places=2,
        help_text="The total net amount being transferred to the restaurant's bank account."
    )

    reference = models.CharField(max_length=100, unique=True, db_index=True,
        help_text="A unique reference ID sent to Squad to prevent accidental double payments."
    ) 

    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='processing', db_index=True,
        help_text="The current state of the bank transfer (Processing, Successful, or Failed)."
    )

    failure_reason = models.TextField(null=True, blank=True,
        help_text="If the transfer failed, the reason why (e.g., incorrect account number or insufficient funds)."
    )

    created_at = models.DateTimeField(auto_now_add=True,
        help_text="When this payout request was first initiated."
    )

    processed_at = models.DateTimeField(null=True, blank=True,
        help_text="When the bank successfully confirmed the transfer."
    )

ALPHABET = "abcdefghijklmnopqrstuvwxyz123456789"
from shortuuid.django_fields import ShortUUIDField


class AuditInvoice(models.Model):

    STATUS_CHOICES = (
        ('pending', 'Pending Payment'),
        ('paid', 'Paid'),
        ('overdue', 'Overdue'),
    )

    invoice_id = ShortUUIDField(unique=True, length=35, alphabet=ALPHABET, prefix='INV_')
    transaction_ref = models.CharField(max_length=100, unique=True, null=True, blank=True)
    webhook_payload = models.JSONField(null=True, blank=True)
    squad_data = models.JSONField(null=True, blank=True)

    restaurant = models.ForeignKey(
        'restaurants.Restaurant', 
        on_delete=models.PROTECT, 
        related_name='invoices',
        help_text="The restaurant being billed for their Cash and POS audit fees."
    )
    month = models.DateField(
        help_text="The specific month these audit fees apply to (e.g., 2026-11-01)."
    ) 
    cash_pos_fee = models.DecimalField(
        max_digits=12, 
        decimal_places=2,
        help_text="The accumulated (1%) fee from Cash and POS orders for that month."
    ) 
    retainer_shortfall = models.DecimalField(
        max_digits=12, 
        decimal_places=2,
        help_text="The top-up amount billed if their total monthly fee was less than the ₦25,000 minimum retainer."
    ) 
    total_amount_due = models.DecimalField(
        max_digits=12, 
        decimal_places=2,
        help_text="The final amount the restaurant owes (Cash/POS fees + Minimum retainer shortfall)."
    )
    
    status = models.CharField(
        max_length=20, 
        choices=STATUS_CHOICES, 
        default='pending', 
        db_index=True,
        help_text="The payment status of this invoice (Pending, Paid, or Overdue)."
    )

    last_reminder_day = models.PositiveSmallIntegerField(default=0,
        help_text="Tracks the last reminder sent (0, 2, 4, 6) to prevent sending duplicate messages."
    )

    due_date = models.DateField(
        help_text="The deadline for payment. If missed, their Telegram/WhatsApp bot will be locked."
    )
    created_at = models.DateTimeField(
        auto_now_add=True,
        help_text="When this invoice was automatically generated by the system."
    )



# Create your models here.
class POSConfig(models.Model):
    BRAND_CHOICES = (
        ('moniepoint', 'Moniepoint'),
        ('opay', 'Opay'),
        ('palmpay', 'Palmpay'),
    )

    restaurant = models.ForeignKey('restaurants.Restaurant', on_delete=models.CASCADE, related_name='pos_configs', db_index=True)
    brand = models.CharField(max_length=20, choices=BRAND_CHOICES, db_index=True)
    terminal_identifier = models.CharField(max_length=100, help_text="Terminal serial number or merchant ID from the POS provider")
    is_active = models.BooleanField(default=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "POS Configuration"
        verbose_name_plural = "POS Configurations"

        constraints = [
            # A restaurant can only have ONE config per brand i.e One row per brand per restaurant.
            models.UniqueConstraint(
                fields=['restaurant', 'brand'],
                name='unique_restaurant_brand'
            ),
        ]

        indexes = [
            models.Index(fields=['restaurant', 'is_active']),
        ]

    def clean(self):
        # Terminal identifier must not be empty or whitespace-only
        if self.terminal_identifier:
            self.terminal_identifier = self.terminal_identifier.strip()
        
        if not self.terminal_identifier:
            raise ValidationError({
                'terminal_identifier': 'Terminal identifier cannot be empty.'
            })

        # Prevent duplicate active configs for same brand (extra safety)
        if self.is_active:
            existing = POSConfig.objects.filter(restaurant=self.restaurant, brand=self.brand, is_active=True)

            if self.pk:
                existing = existing.exclude(pk=self.pk)

            if existing.exists():
                raise ValidationError({
                    'brand': f"An active {self.get_brand_display()} config already exists for this restaurant."
                })

    def save(self, *args, **kwargs):

        # Always run full clean before save
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self):
        status = "Active" if self.is_active else "Inactive"
        return f"{self.restaurant.name} - {self.get_brand_display()} ({status})"

from django.contrib import admin

# Register your models here.

from .models import AuditInvoice
from django.utils.html import format_html



class AuditInvoiceAdmin(admin.ModelAdmin):
    list_display = (
        'restaurant', 'status', 'get_billing_month', 
        'retainer_shortfall', 'total_amount_due', 'due_date'
    )

    # ✅ Custom method to display the month nicely
    @admin.display(description='Billing Month', ordering='month')
    def get_billing_month(self, obj):
        if obj.month:
            return obj.month.strftime('%B %Y') # Returns "December 2026"
        return "-"


admin.site.register(AuditInvoice, AuditInvoiceAdmin)

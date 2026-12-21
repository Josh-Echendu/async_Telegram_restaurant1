from django.contrib import admin
from .models import Restaurant, AuditLog, RestaurantDeliveryOpeningHours, RestaurantMembership, DineInOTPSession, DineInSessionParticipant


class RestaurantAdmin(admin.ModelAdmin):
    list_display = ['rid', 'name', 'description', 'image', 'business_type', 'service_mode']
    
class RestaurantDeliveryOpeningHoursAdmin(admin.ModelAdmin):
    list_display = ['restaurant', 'day_of_week', 'open_time', 'close_time', 'is_closed']

class RestaurantMembershipAdmin(admin.ModelAdmin):
    list_display = ['restaurant', 'user', 'is_active', 'role', 'date_joined']


class DineInOTPSessionAdmin(admin.ModelAdmin):
    list_display = ['restaurant', 'user__username', 'status', 'table_number', 'waiter_username']

    def get_service_mode(self, obj):
        # Assuming the OneToOne field is named `restaurant` or similar
        # Adjust the accessor to match your actual field name
        if obj.checkout_session:
            return obj.checkout_session.service_mode
        return "-"
    get_service_mode.short_description = "checkout Service Mode"
    get_service_mode.admin_order_field = 'checkout_session__service_mode'  # enables sorting

    
class DineInSessionParticipantAdmin(admin.ModelAdmin):
    list_display = ['session__restaurant', 'user__username', 'status', 'session__table_number']



class AuditLogAdmin(admin.ModelAdmin):
    list_display = ('created_at', 'action', 'dine_session', 'get_performed_by', 'reason')
    list_filter = ('action', 'created_at')
    search_fields = (
        'dine_session__session_id',
        'performed_by__email', 'performed_by__first_name',
        'performed_by__last_name', 'performed_by__username',
        'reason',
    )
    # readonly_fields = (
    #     'dine_session', 'action', 'performed_by',
    #     'snapshot_data', 'reason', 'created_at',
    # )
    # ordering = ('-created_at',)
    # list_select_related = ('dine_session', 'performed_by')

    # def has_add_permission(self, request): return False
    # def has_change_permission(self, request, obj=None): return False
    # def has_delete_permission(self, request, obj=None): return False

    @admin.display(description="Performed By")
    def get_performed_by(self, obj):
        if not obj.performed_by:
            return "System"
        return obj.performed_by.get_full_name() or obj.performed_by.email


admin.site.register(Restaurant, RestaurantAdmin)
admin.site.register(RestaurantDeliveryOpeningHours, RestaurantDeliveryOpeningHoursAdmin)
admin.site.register(RestaurantMembership, RestaurantMembershipAdmin)
admin.site.register(DineInOTPSession, DineInOTPSessionAdmin)
admin.site.register(DineInSessionParticipant, DineInSessionParticipantAdmin)
admin.site.register(AuditLog, AuditLogAdmin)

from django.contrib import admin
from .models import Restaurant, RestaurantDeliveryOpeningHours, RestaurantMembership, DineInOTPSession, DineInSessionParticipant


class RestaurantAdmin(admin.ModelAdmin):
    list_display = ['rid', 'name', 'description', 'image', 'business_type', 'service_mode']
    
class RestaurantDeliveryOpeningHoursAdmin(admin.ModelAdmin):
    list_display = ['restaurant', 'day_of_week', 'open_time', 'close_time', 'is_closed']

class RestaurantMembershipAdmin(admin.ModelAdmin):
    list_display = ['restaurant', 'user', 'is_active', 'date_joined']

class DineInOTPSessionAdmin(admin.ModelAdmin):
    list_display = ['restaurant', 'user__username', 'status', '', 'table_number', 'waiter_username']


class DineInOTPSessionAdmin(admin.ModelAdmin):
    list_display = ['restaurant', 'user__username', 'status', 'get_service_mode', 'table_number', 'waiter_username']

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


admin.site.register(Restaurant, RestaurantAdmin)
admin.site.register(RestaurantDeliveryOpeningHours, RestaurantDeliveryOpeningHoursAdmin)
admin.site.register(RestaurantMembership, RestaurantMembershipAdmin)
admin.site.register(DineInOTPSession, DineInOTPSessionAdmin)
admin.site.register(DineInSessionParticipant, DineInSessionParticipantAdmin)

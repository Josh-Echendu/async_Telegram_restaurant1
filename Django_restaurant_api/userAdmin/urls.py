from django.urls import path
from .views import (change_order_status, categories, add_category, disconnect_telegram, 
                    edit_category, delete_category, dashboard,
                    edit_product, products, add_product, delete_product,
                    delivery_hours, settings_telegram_callback, toggle_product_active, update_delivery_hours, dine_in_orders, delivery_orders,
                    dine_in_order_details, delivery_order_details, shop_settings,
                    metaoauthhandshake_api_view, update_account_settings,
                    update_business_settings, update_operations_settings, update_bank_settings,
                    update_bot_settings, toggle_shop_status, invite_manager, remove_manager, verify_bank_account, verify_bot_token, 
                    billing_settings_view, cancel_dine_in_session, audit_dashboard_view, notify_waiter_view, save_pos_cash_manager_override
                    
)

app_name = "useradmin"

urlpatterns = [
    path("dashboard/", dashboard, name="dashboard"),

    path("products/", products, name="dashboard-products"),
    path("add_product/", add_product, name="dashboard-add-products"),

    path("categories/", categories, name="dashboard-categories"),
    path("add-category/", add_category, name="dashboard-add-category"),
    path("edit-category/<str:cid>/", edit_category, name="edit-category"),
    path("delete-category/<str:cid>/", delete_category, name="delete-category"),

    path("edit_product/<str:pid>/", edit_product, name="edit-products"),
    path("delete_product/<str:pid>/", delete_product, name="delete-products"),
    path("toggle_product_active/<str:pid>/", toggle_product_active, name="toggle-product-active"),

    path("delivery-hours/", delivery_hours, name="delivery-hours"),
    path("delivery-hours/update/", update_delivery_hours, name="update-delivery-hours"),

    path("dine_orders/", dine_in_orders, name="dashboard-dine_in-orders"),
    path("delivery_orders/", delivery_orders, name="dashboard-delivery-orders"),

    path("orders/dine-in/<str:session_id>/", dine_in_order_details, name="dine-in-order-details"),
    path("orders/delivery/<str:session_id>/", delivery_order_details, name="delivery-order-details"),

    path('invite-manager/', invite_manager, name='invite-manager'),
    path('api/billing', billing_settings_view, name='billing'),
    path('remove-manager/<int:membership_id>/', remove_manager, name='remove-manager'),

    path("audit/notify-waiter/", notify_waiter_view, name="notify-waiter"),


    # settings url
    path("shop-settings/", shop_settings, name="shop-settings"),
    path('settings/account/', update_account_settings, name='update-account-settings'),
    path('settings/business/', update_business_settings, name='update-business-settings'),
    path('settings/toggle-shop-status/', toggle_shop_status, name='toggle-shop-status'),
    path('settings/operations/', update_operations_settings, name='update-operations-settings'),

    path('settings/verify-bank-account/', verify_bank_account, name='verify-bank-account'),
    path('settings/bank/', update_bank_settings, name='update-bank-settings'),

    path('settings/bot/', update_bot_settings, name='update-bot-settings'),
    path('settings/verify-bot-token/', verify_bot_token, name='verify-bot-token'),
    path('settings/telegram-callback/', settings_telegram_callback, name='settings-telegram-callback'),
    path('settings/disconnect-telegram/', disconnect_telegram, name='disconnect-telegram'),


    path('cancel-session/', cancel_dine_in_session, name='cancel-dine-in-session'),
    path('audit/', audit_dashboard_view, name='audit-dashboard'),
    path('audit/session/save-pos-cash/', save_pos_cash_manager_override, name='save-pos-cash-manager-override'),

    # meta callback
    path('api/v1/auth/meta-callback/', metaoauthhandshake_api_view, name='meta-callback'),

    path("change_status/<str:bid>/", change_order_status, name="order-change-status"),
]
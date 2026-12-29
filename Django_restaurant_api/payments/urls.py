from django.urls import path

from .views import (
                    dine_in_paymentview, create_payment_session, 
                    handle_payment_selection_api_view, requery_payment_status_api_view, save_pos_cash_waiter_api_view, sse_payment_status, squad_webhook,
                    pay_invoice_view, create_invoice_payment_api_view, delivery_receipt_view, requery_invoice_status_api_view
                    )   


urlpatterns = [

    # payment webhook endpoints

    path('sse/status/<str:checkout_session_id>/', sse_payment_status, name='sse_payment_status'),
    path('sse/invoice-status/<str:invoice_id>/', sse_payment_status, name='sse_payment_status'),
    path('webhook/squad/', squad_webhook, name='squad_webhook'),
    path('api/requery-status/', requery_payment_status_api_view, name='requery_status'),
    path('api/requery-invoice-status/', requery_invoice_status_api_view, name='requery_invoice_status'),
    
    
    path('pay-invoice/<str:restaurant_id>/<str:invoice_id>', pay_invoice_view, name='create-invoice-payment'),


    path('<str:restaurant_id>/<str:platform>/<str:session_id>/', dine_in_paymentview, name='create-payment'),
    
    path('api/create-payment-session/', create_payment_session, name='create-payment-session'),
    path('api/create-invoice-session/', create_invoice_payment_api_view, name='create-invoice-session'),    
    
    path(
        'receipt/<str:restaurant_id>/<str:platform>/<str:session_id>/',
        delivery_receipt_view,
        name='delivery-receipt'
    ),
    
    path('api/handle-payment-selection/', handle_payment_selection_api_view, name='handle-payment-selection'),
    path('api/save-pos-cash/', save_pos_cash_waiter_api_view, name='save-pos-cash'),
]
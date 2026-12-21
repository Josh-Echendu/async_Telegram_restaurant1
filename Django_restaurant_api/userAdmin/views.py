from datetime import date, timedelta, time  # For TimeField defaults
from django.db.models.functions import TruncDate
from decimal import Decimal
from payments.utils import create_ledger_entry
from rest_framework.views import APIView
from rest_framework.permissions import AllowAny
from django.db.models import Sum, OuterRef, Subquery, Count
from rest_framework.response import Response
from rest_framework import status
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib import messages
from django.core.paginator import Paginator
import math
from django.db import transaction, IntegrityError
from django.core.cache import cache
import redis
from django.urls import reverse
from django.conf import settings
import requests
from telegram import Bot
from telegram.error import TelegramError
from orders.models import KITCHEN_STATUS_CHOICES, OrderBatch, Product, OrderBatchItem, Category, CheckoutSession
from userAuths.models import InviteStaff, TelegramUser, AdminUser
from .forms import AddProductForm, AddCategoryForm
from .decorators import admin_required, owner_required
from django.views.decorators.http import require_POST

from django.core.exceptions import PermissionDenied
from payments.service import calculate_payment_amounts

from restaurants.models import (
    Restaurant, RestaurantDeliveryOpeningHours, 
    RestaurantMembership, AuditLog, DineInOTPSession, DineInSessionParticipant
)
from django.views.decorators.http import require_POST
from django.views.decorators.csrf import csrf_protect, ensure_csrf_cookie
from django.http import JsonResponse
from django.db.models import Count, Q
import json
import logging
import httpx
from django.contrib import messages
from django.utils import timezone
from datetime import timedelta
import uuid
from django.http import JsonResponse
from django.views.decorators.cache import never_cache

from django.contrib.auth.decorators import login_required
from django.views.decorators.csrf import csrf_exempt
import hashlib
import hmac
from datetime import date, timedelta, datetime, time
from django.db.models import Sum
from django.core.paginator import Paginator
from payments.models import LedgerEntry, Payout, AuditInvoice




logger = logging.getLogger(__name__)



def get_admin_restaurant(request):
    """
    Get the active RestaurantMembership for the logged-in user.
    Returns the membership object.
    """
    membership = RestaurantMembership.objects.filter(
        user=request.user,
        is_active=True,
        role__in=['owner', 'manager'],
    ).select_related('restaurant').first()

    if not membership:
        raise PermissionDenied("You do not have an active restaurant.")

    request.session['restaurant_id'] = membership.restaurant.rid
    return membership



@never_cache
@admin_required
@owner_required
def invite_manager(request, restaurant_id=None):
    membership = get_admin_restaurant(request)
    restaurant = membership.restaurant

    if restaurant.service_mode != 'dine_in':
        messages.error(request, "Only dine-in restaurants can invite managers.")
        return redirect('useradmin:dashboard')

    # 1. Handle Generate Link (AJAX POST)
    if request.method == 'POST' and request.headers.get('x-requested-with') == 'XMLHttpRequest':
       
        # Delete old links
        InviteStaff.objects.filter(restaurant=restaurant).delete()

        # Create new link
        new_invite = InviteStaff.objects.create(
            restaurant=restaurant,
            token=str(uuid.uuid4()),
            expires_at=timezone.now() + timedelta(days=7)
        )
        
        # Build the new URL
        new_url = f"{settings.NGROK_DJANGO}/userauths/manager_login/?token={new_invite.token}&restaurant_id={restaurant.rid}&role=manager"

        # Return JSON instead of redirecting
        return JsonResponse({
            "success": True,
            "invite_url": new_url,
            "message": "New link generated successfully!"
        })

    # 2. Handle Normal Page Load (GET)
    managers = RestaurantMembership.objects.filter(
        restaurant=restaurant, role='manager', user__isnull=False
    ).select_related('user')

    active_invite = InviteStaff.objects.filter(
        restaurant=restaurant, expires_at__gt=timezone.now()
    ).order_by('-created_at').first()

    invite_url = None
    if active_invite:
        invite_url = f"{settings.NGROK_DJANGO}/userauths/manager_login/?token={active_invite.token}&restaurant_id={restaurant.rid}&role=manager"

    context = {
        'restaurant': restaurant,
        'managers': managers,
        'invite_url': invite_url,
    }
    return render(request, 'useradmin/invite_manager.html', context)


@admin_required
@require_POST
@owner_required
def remove_manager(request, membership_id):
    # Only the owner can remove managers (security check)
    # (You can adjust this if managers should be able to remove other managers)
    try:

        # Extract the membership row
        membership = RestaurantMembership.objects.get(id=membership_id, role='manager')
        
        # Verify the person making the request is the owner of this restaurant
        owner_membership = RestaurantMembership.objects.filter(
            user=request.user, 
            restaurant=membership.restaurant, 
            role='owner'
        ).exists()
        
        if not owner_membership:
            return JsonResponse({"success": False, "error": "Only the owner can remove managers."}, status=403)
            
        membership.delete()
        AdminUser.objects.filter(id=membership.user.id).delete()  # Optional: delete the user account if you want
        return JsonResponse({"success": True})
        
    except RestaurantMembership.DoesNotExist:
        return JsonResponse({"success": False, "error": "Manager not found."}, status=404)

    

@admin_required
def dashboard(request, restaurant_id=None):
    """
    Admin dashboard view for a restaurant.
    Hybrid URL + session approach:
    - Try to get restaurant_id from URL first.
    - If missing, fallback to session.
    - Validate that logged-in admin owns the restaurant.
    """

    membership = get_admin_restaurant(request)
    restaurant = membership.restaurant

    # 5️⃣ All-time revenue (paid only)
    revenue = (
        OrderBatch.objects.filter(
            checkout_session__restaurant=restaurant,
            payment_status='paid'
        ).aggregate(total=Sum('total_price'))['total'] or Decimal('0.00')
    )

    # 6️⃣ Total orders (all batches)
    total_orders_count = OrderBatch.objects.filter(
        checkout_session__restaurant=restaurant
    ).count()

    # 7️⃣ All products
    all_products = Product.objects.select_related('category').filter(restaurant=restaurant)

    # 8️⃣ New customers this month
    # new_customers = TelegramUser.objects.filter(
    #     users__restaurant=restaurant,
    #     users__is_active=True
    # ).order_by('-date_created')[:10]

    # Latest checkout sessions (not batches)
    latest_orders = (
        CheckoutSession.objects
        .filter(restaurant=restaurant)
        .select_related('telegram_user')
        .annotate(
            total_batch_price=Sum('session_batches__total_price')
        )
        .order_by('-date_created')[:10]
    )
 
    # 🔟 Monthly revenue
    today = date.today()
    this_month = today.month
    this_year = today.year

    print("this_month: ", this_month)
    print("this_year: ", this_year)
    print("timezone.now(): ", timezone.now())

    monthly_revenue = (
        OrderBatch.objects.filter(
            checkout_session__restaurant=restaurant,
            checkout_session__date_created__month=this_month,
            checkout_session__date_created__year=this_year,
            payment_status='paid'
        ).aggregate(total=Sum('total_price'))['total'] or Decimal('0.00')
    )

    print("monthly_revenue: ", monthly_revenue)

    dine_in_count = CheckoutSession.objects.filter(
        restaurant=restaurant,
        service_mode='dine_in',
        date_created__date=today,
    ).count()

    delivery_count = CheckoutSession.objects.filter(
        restaurant=restaurant,
        service_mode='delivery',
        payment_status='paid',
        date_created__date=today,
    ).count()

    context = {
        "revenue": revenue.quantize(Decimal('0.01')),
        "monthly_revenue": monthly_revenue.quantize(Decimal('0.01')),
        "total_orders_count": total_orders_count,
        "all_products": all_products,
        "latest_orders": latest_orders,
        "restaurant_id": restaurant_id,
        "restaurant": restaurant,
        "support": settings.SUPPORT_USERNAME,
        "dine_in_count": dine_in_count,
        "delivery_count": delivery_count
    }

    return render(request, "useradmin/dashboard.html", context)

        # serializer = DashboardSerializer(data)
        # return Response(serializer.data, status=status.HTTP_200_OK)



@admin_required 
def products(request, restaurant_id=None):
    membership = get_admin_restaurant(request)
    restaurant = membership.restaurant

    
    products_list = Product.objects.filter(restaurant=restaurant).order_by('-id')
    
    # Filter by stock status
    status = request.GET.get('status', 'all')
    if status == 'in_stock':
        products_list = products_list.filter(in_stock=True)
    elif status == 'out_of_stock':
        products_list = products_list.filter(in_stock=False)
    
    paginator = Paginator(products_list, 5)
    page = request.GET.get('page')
    products = paginator.get_page(page)
    
    context = {
        'products': products,
        'current_status': status,
    }
    return render(request, "useradmin/products.html", context)

@admin_required
@owner_required
def add_product(request, restaurant_id=None):
    membership = get_admin_restaurant(request)
    restaurant = membership.restaurant

    
    if request.method == "POST":
        form = AddProductForm(request.POST, request.FILES, restaurant=restaurant)
        if form.is_valid():
            new_product = form.save(commit=False)
            new_product.restaurant = restaurant
            new_product.save()
            return redirect("useradmin:dashboard-products")
    else:
        form = AddProductForm(restaurant=restaurant)

    return render(request, "useradmin/add-products.html", {"form": form})



@admin_required
def edit_product(request, pid, restaurant_id=None):
    membership = get_admin_restaurant(request)
    restaurant = membership.restaurant

    
    product = get_object_or_404(
        Product,
        pid=pid,
        restaurant=restaurant
    )

    # Check if the user is a manager
    is_manager = False
    membership = RestaurantMembership.objects.filter(user=request.user, restaurant=restaurant).first()
    if membership and membership.role == 'manager':
        is_manager = True

    if request.method == "POST":
        if is_manager:
            # ✅ MANAGER FLOW: Only update stock status, bypass the form validation
            new_stock_status = request.POST.get('in_stock') == 'on'
            product.in_stock = new_stock_status
            product.save(update_fields=['in_stock'])
            
            messages.success(request, "Stock status updated successfully!")
            return redirect("useradmin:dashboard-products")
        else:
            # ✅ OWNER FLOW: Process the full form normally
            form = AddProductForm(
                request.POST,
                request.FILES,
                instance=product,
                restaurant=restaurant,
            )
            if form.is_valid():
                updated_product = form.save(commit=False)
                updated_product.restaurant = restaurant
                updated_product.save()
                
                messages.success(request, "Product updated successfully!")
                return redirect("useradmin:dashboard-products")
    else:
        form = AddProductForm(
            instance=product,
            restaurant=restaurant,
        )

    return render(
        request,
        "useradmin/edit-products.html",
        {
            "form": form,
            "product": product,
            "restaurant": restaurant,
        }
    )


@admin_required
@owner_required
def add_category(request, restaurant_id=None):
    membership = get_admin_restaurant(request)
    restaurant = membership.restaurant

    
    if request.method == 'POST':
        form = AddCategoryForm(
            request.POST,
            request.FILES,
            restaurant=restaurant,
            business_type=business_type,
        )
        if form.is_valid():
            form.save()
            messages.success(request, 'Category created successfully!')
            return redirect('useradmin:dashboard-categories')
    else:
        form = AddCategoryForm(
            restaurant=restaurant,
            business_type=business_type,
        )

    context = {
        'form': form,
        'business_type': business_type,
    }
    return render(request, 'useradmin/add-category.html', context)


@admin_required
def categories(request, restaurant_id=None):
    membership = get_admin_restaurant(request)
    restaurant = membership.restaurant

    categories_list = Category.objects.filter(restaurant=restaurant).order_by('title')
    paginator = Paginator(categories_list, 5)
    page = request.GET.get('page')
    categories = paginator.get_page(page)
    return render(request, "useradmin/categories.html", {"categories": categories})


@admin_required
@owner_required
def edit_category(request, cid, restaurant_id=None):
    membership = get_admin_restaurant(request)
    restaurant = membership.restaurant

    
    category = get_object_or_404(
        Category,
        cid=cid,
        restaurant=restaurant
    )

    if request.method == "POST":
        form = AddCategoryForm(
            request.POST,
            request.FILES,
            instance=category,
            restaurant=restaurant,
            business_type=restaurant.business_type,
        )
        if form.is_valid():
            form.save()
            return redirect("useradmin:dashboard-categories")
    else:
        form = AddCategoryForm(
            instance=category,
            restaurant=restaurant,
            business_type=restaurant.business_type,
        )

    return render(
        request,
        "useradmin/edit-category.html",
        {
            "form": form,
            "category": category,
            "business_type": restaurant.business_type,
        }
    )

    
@owner_required
def delete_category(request, cid, restaurant_id=None):
    membership = get_admin_restaurant(request)
    restaurant = membership.restaurant

    category = get_object_or_404(Category, cid=cid, restaurant=restaurant)
    category.delete()
    return redirect ("useradmin:dashboard-categories")


@admin_required
@require_POST
@owner_required
def delete_product(request, pid, restaurant_id=None):
    membership = get_admin_restaurant(request)
    restaurant = membership.restaurant

    product = get_object_or_404(Product, pid=pid, restaurant=restaurant)
    product.delete()
    return redirect ("useradmin:dashboard-products")



def toggle_product_active(request, pid, restaurant_id=None):
    membership = get_admin_restaurant(request)
    restaurant = membership.restaurant

    if request.method == 'POST':
        product = get_object_or_404(Product, pid=pid, restaurant=restaurant)
        
        # Flip the status
        product.is_active = not product.is_active
        product.save(update_fields=['is_active'])
        
        if product.is_active:
            messages.success(request, f'"{product.title}" has been restored to the menu.')
        else:
            messages.warning(request, f'"{product.title}" has been archived and removed from the menu.')
            
    return redirect('useradmin:dashboard-products') # Redirect back to the list


# @admin_required
# def orders(request, restaurant_id=None):
#     # Using timezone.now() is safer for Django's settings
#     this_month = timezone.now().month
#     current_year = timezone.now().year

#     restaurant = get_admin_restaurant(request, restaurant_id)
    
#     # 1. Define the subquery correctly
#     # We filter by the 'batch' field matching the 'pk' of the OrderBatch from the outer query
    
#     values = OrderBatchItem.objects.all().values('batch')
#     print("values....: ", values)

#     qty_subquery = OrderBatchItem.objects.filter(
#         batch=OuterRef('pk')
#     ).values('batch').annotate(
#         total_qty=Sum('quantity')
#     ).values('total_qty')

#     # 2. Define the base queryset
#     orders = (
#         OrderBatch.objects
#         .filter(
#             date_created__year=current_year,
#             date_created__month=this_month,
#             restaurant=restaurant
#         )
#         .select_related('restaurant', 'telegram_user')
#         .order_by('-id')
#         .annotate(order_qty=Subquery(qty_subquery)) # Wrap it in Subquery
#     )

#     # 2. Reuse the queryset for the aggregation
#     # This keeps your code DRY (Don't Repeat Yourself)
#     quantity_data = orders.aggregate(total_qty=Sum('items__quantity'))
#     quantity = quantity_data['total_qty'] or 0
    
#     context = {
#         "orders": orders,
#         "quantity": quantity,
#     }
#     return render(request, "useradmin/orders.html", context)






@admin_required
def dine_in_orders(request, restaurant_id=None):
    membership = get_admin_restaurant(request)
    restaurant = membership.restaurant

        
    batch_total_subquery = (
        OrderBatch.objects
        .filter(checkout_session=OuterRef('pk'))
        .values('checkout_session')
        .annotate(total=Sum('total_price'))
        .values('total')
    )

    # item_count_subquery = (
    #     OrderBatchItem.objects
    #     .filter(batch__checkout_session=OuterRef('pk'))
    #     .values('batch__checkout_session')
    #     .annotate(c=Count('id'))
    #     .values('c')
    # )

    sessions = (
        CheckoutSession.objects
        .select_related(
            'restaurant',
            'telegram_user',
            'dine_session', 
            'dine_session__user'
        )
        .filter(restaurant=restaurant, service_mode='dine_in')
        .prefetch_related(
            'session_batches__items__product', # ✅ Children of checkout
            # 'dine_session__participant' # ✅ participants of dineotpsession
            )
        .annotate(
            total_batch_price=Subquery(batch_total_subquery),
            # item_count=Subquery(item_count_subquery),
            item_count=Count('session_batches__items', distinct=True),
            participant_count=Count(
                'dine_session__participants',
                filter=Q(dine_session__participants__status='accepted'),
                distinct=True
            ),  # ✅ Aggregate in DB
        )
        .order_by('-date_created')
    )

    if restaurant.business_type == 'hotel':
        sessions = sessions.filter(payment_status='paid')
    
    # Status filter — only for restaurant
    status = 'all'
    if restaurant.business_type == 'restaurant':
        status = request.GET.get('status', 'all').lower()
        if status == 'paid':
            sessions = sessions.filter(payment_status='paid')
        elif status == 'unpaid':
            sessions = sessions.filter(payment_status='unpaid')
    
    # Date filter
    selected_date = request.GET.get('date', '')
    if selected_date:
        if selected_date == 'this_week':
            today = date.today()
            start_of_week = today - timedelta(days=today.weekday())
            sessions = sessions.filter(date_created__date__gte=start_of_week)
        else:
            sessions = sessions.filter(date_created__date=selected_date)

    # Stats — from filtered sessions
    session_ids = sessions.values_list('id', flat=True)

    # total_batches = OrderBatch.objects.filter(checkout_session__id__in=session_ids).count()
    # paid_batches = OrderBatch.objects.filter(checkout_session__id__in=session_ids, payment_status='paid').count()
    # unpaid_batches = OrderBatch.objects.filter(checkout_session__id__in=session_ids, payment_status='unpaid').count()
    # total_revenue = OrderBatch.objects.filter(checkout_session__id__in=session_ids, payment_status='paid').aggregate(total=Sum('total_price'))['total'] or 0


    stats = OrderBatch.objects.filter(
        checkout_session__id__in=session_ids,
    ).aggregate(
        total_batches=Count('id'),
        paid_batches=Count('id', filter=Q(payment_status='paid')),
        unpaid_batches=Count('id', filter=Q(payment_status='unpaid')),
        total_revenue=Sum('total_price', filter=Q(payment_status='paid')),
    )

    total_batches = stats['total_batches']
    paid_batches = stats['paid_batches']
    unpaid_batches = stats['unpaid_batches']
    total_revenue = stats['total_revenue'] or 0

    total_vat_price=sessions.aggregate(vat=Sum('vat_amount'))['vat'] or 0
    paginator = Paginator(sessions, 2)
    page = request.GET.get('page')
    orders = paginator.get_page(page)

    today = date.today()
    yesterday = today - timedelta(days=1)


    
    context = {
        'orders': orders,
        'current_mode': 'dine_in',
        'current_status': status,
        'restaurant': restaurant,
        "total_vat_price": total_vat_price,
        'total_orders': total_batches,
        'paid_orders': paid_batches,
        'unpaid_orders': unpaid_batches,
        'total_revenue': total_revenue,
        'selected_date': selected_date,
        'today_str': today.isoformat(),
        'yesterday_str': yesterday.isoformat(),
    }

    return render(request, 'useradmin/dine_in_orders.html', context)





@admin_required
def delivery_orders(request, restaurant_id=None):
    membership = get_admin_restaurant(request)
    restaurant = membership.restaurant
        
    sessions = (
        CheckoutSession.objects
        .select_related('restaurant', 'telegram_user')
        .filter(restaurant=restaurant, service_mode='delivery', payment_status='paid')
        .prefetch_related('session_batches__items__product')
        .annotate(
            total_batch_price=Sum('session_batches__total_price'),
        )
        .order_by('-date_created')
    )
    
    # Date filter
    selected_date = request.GET.get('date', '')
    if selected_date:
        if selected_date == 'this_week':
            today = date.today()
            start_of_week = today - timedelta(days=today.weekday())
            sessions = sessions.filter(date_created__date__gte=start_of_week)
        else:
            sessions = sessions.filter(date_created__date=selected_date)
            

    # # Stats — from filtered sessions
    # session_ids = sessions.values_list('id', flat=True)
    # total_batches = OrderBatch.objects.filter(checkout_session__id__in=session_ids).count()
    # paid_batches = OrderBatch.objects.filter(checkout_session__id__in=session_ids, payment_status='paid').count()
    # unpaid_batches = OrderBatch.objects.filter(checkout_session__id__in=session_ids, payment_status='unpaid').count()
    # total_revenue = OrderBatch.objects.filter(checkout_session__id__in=session_ids, payment_status='paid').aggregate(total=Sum('total_price'))['total'] or 0
    

    session_ids = sessions.values_list('id', flat=True)

    stats = OrderBatch.objects.filter(
        checkout_session__id__in=session_ids,
    ).aggregate(
        total_batches=Count('id'),
        paid_batches=Count('id', filter=Q(payment_status='paid')),
        unpaid_batches=Count('id', filter=Q(payment_status='unpaid')),
        total_revenue=Sum('total_price', filter=Q(payment_status='paid')),
    )

    # Get delivery_fee from CheckoutSession
    delivery_fee = CheckoutSession.objects.filter(
        id__in=session_ids,
        payment_status='paid'
    ).aggregate(
        total_delivery_fee=Sum('delivery_fee')
    )['total_delivery_fee'] or 0
    print("total_delivery_fee", delivery_fee)

    total_batches = stats['total_batches']
    paid_batches = stats['paid_batches']
    unpaid_batches = stats['unpaid_batches']
    total_revenue = stats['total_revenue'] or 0
    

    total_vat_price=sessions.aggregate(vat=Sum('vat_amount'))['vat'] or 0
    paginator = Paginator(sessions, 2)
    page = request.GET.get('page')
    orders = paginator.get_page(page)

    today = date.today()
    yesterday = today - timedelta(days=1)


    
    context = {
        'orders': orders,
        'current_mode': 'delivery',
        'current_status': 'paid',
        "total_vat_price": total_vat_price,
        'restaurant': restaurant,
        'total_orders': total_batches,
        'paid_orders': paid_batches,
        'unpaid_orders': unpaid_batches,
        'total_revenue': total_revenue,
        'selected_date': selected_date,
        'today_str': today.isoformat(),
        'yesterday_str': yesterday.isoformat(),
        'delivery_fee': delivery_fee
    }

    return render(request, 'useradmin/delivery_orders.html', context)



@admin_required
def dine_in_order_details(request, session_id, restaurant_id=None):
    membership = get_admin_restaurant(request)
    restaurant = membership.restaurant
        
    session = get_object_or_404(
        CheckoutSession.objects
        .select_related('telegram_user', 'restaurant', 'dine_session', 'dine_session__user')
        .prefetch_related(
            'session_batches__items__product',
            'session_batches__telegram_user',
            'dine_session__participants__user',
        )
        .annotate(
            total_batch_price=Sum('session_batches__total_price'),
        ),
        session_id=session_id,
        restaurant=restaurant,
        service_mode='dine_in'
    )
    
    # ✅ Dine session context
    dine_session = session.dine_session
    host = dine_session.user if dine_session else None
    participants = (
        dine_session.participants.filter(status='accepted').select_related('user')
        if dine_session else []
    )
    participant_count = participants.count() if dine_session else 0

    declined_participants = []
    if dine_session:
        for p in dine_session.participants.filter(status='declined').select_related('user'):
            total = (
                session.session_batches
                .filter(telegram_user=p.user)
                .aggregate(t=Sum('total_price'))['t'] or 0
            )
            if total > 0:
                declined_participants.append({
                    'user': p.user,
                    'resolved_at': p.resolved_at,
                    'total': total,
                })

    declined_user_ids = [item['user'].id for item in declined_participants]
    subtotal = session.total_batch_price or 0
    
    batches = []
    for batch in session.session_batches.all():
        items = [] 
        for item in batch.items.all():
            items.append({
                'product': item.product,
                'price': item.price,
                'quantity': item.quantity,
                'multiply_price': item.price * item.quantity,
            })
        batches.append({
            'bid': batch.bid,
            'user': batch.telegram_user,        # ✅ ADD user
            'items': items,
            'total_price': batch.total_price,
            'status': batch.status,
            'payment_status': batch.payment_status,
            'notified_kitchen': batch.notified_kitchen,
            'notified_user': batch.notified_user,
        })
    
    items_count = sum(len(b['items']) for b in batches)
    
    vat_amount = session.vat_amount or 0
    bank_fee = session.bank_fee or 0
    grand_total = subtotal + vat_amount + bank_fee
    
    context = {
        'order': session,
        'batches': batches,
        'subtotal': subtotal,
        'vat_amount': vat_amount,
        'grand_total': grand_total,
        'bank_fee': bank_fee,
        
        # ✅ NEW
        'dine_session': dine_session,
        'host': host,
        'participants': participants,
        'declined_participants': declined_participants,
        'declined_user_ids': declined_user_ids,
        'items_count': items_count,
        'participant_count': participant_count,
    }
    return render(request, 'useradmin/dine_in_order_details.html', context)



@admin_required
def delivery_order_details(request, session_id, restaurant_id=None):
    membership = get_admin_restaurant(request)
    restaurant = membership.restaurant

    session = get_object_or_404(
        CheckoutSession.objects
        .select_related('telegram_user', 'restaurant')
        .prefetch_related('session_batches__items__product')
        .annotate(
            total_batch_price=Sum('session_batches__total_price')
        ),
        session_id=session_id,
        restaurant=restaurant,
        service_mode='delivery',
        payment_status='paid'
    )
    
    order_items = []
    for batch in session.session_batches.all():
        for item in batch.items.all():
            order_items.append({
                'product': item.product,
                'price': item.price,
                'quantity': item.quantity,
                'multiply_price': item.price * item.quantity,
            })
    
    context = {
        'order': session,
        'order_items': order_items,
        'vat_amount': session.vat_amount or 0,
    }
    return render(request, 'useradmin/delivery_order_details.html', context)



# Bot: "Order confirmed! 🍽️
#       Jollof Rice - ₦2,000
#       Chicken - ₦1,500
#       Total: ₦3,500
      
#       Reply STOP to opt out of messages"

# Actually honor "STOP" messages. If a customer opts out, flag them. Don't send confirmations to opted-out numbers. 
# This is a WhatsApp requirement, not optional.

# Don't send identical message templates. Add slight variations — timestamps, order IDs, restaurant names.
# Identical messages across multiple bots look like a bot farm.


@admin_required
@owner_required
def shop_settings(request, restaurant_id=None):
    membership = get_admin_restaurant(request)
    restaurant = membership.restaurant

    app_id = settings.META_APP_ID
    app_config = settings.META_CONFIG_ID

    context = {
        "restaurant": restaurant,
        "app_id": app_id,
        "app_config": app_config,
    }

    return render(request, 'useradmin/settings.html', context)

@admin_required
@require_POST
@owner_required
@transaction.atomic
def update_account_settings(request, restaurant_id=None):
    membership = get_admin_restaurant(request)
    restaurant = membership.restaurant

    first_name = request.POST.get('first_name')
    last_name = request.POST.get('last_name')
    phone_number = request.POST.get('phone_number')
    
    # Validation
    if not first_name:
        return JsonResponse({'error': 'First name is required.'}, status=400)
    if not last_name:
        return JsonResponse({'error': 'Last Name is required.'}, status=400)
    if not phone_number:
        return JsonResponse({'error': 'Phone Number is required.'}, status=400)
    
    restaurant.first_name = first_name
    restaurant.last_name = last_name
    restaurant.phone_number = phone_number
    restaurant.save()
    
    return JsonResponse({'success': True})



@admin_required
@require_POST
@transaction.atomic
@require_POST
@owner_required
def update_business_settings(request, restaurant_id=None):
    membership = get_admin_restaurant(request)
    restaurant = membership.restaurant

    name = request.POST.get('name')
    description = request.POST.get('description')
    state = request.POST.get('state')
    lga = request.POST.get('lga')
    address = request.POST.get('address')
    
    # ✅ REMOVE THIS LINE
    # if 'image' not in request.FILES:
    #     return JsonResponse({'error': 'No Business Logo provided.'}, status=400)

    if not name:
        return JsonResponse({'error': 'Business name is required.'}, status=400)
    
    if not address:
        return JsonResponse({'error': 'Business address is required.'}, status=400)
    
    if not state:
        return JsonResponse({'error': 'Business state is required.'}, status=400)
    
    if not lga:
        return JsonResponse({'error': 'Business lga is required.'}, status=400)
    
    restaurant.name = name
    restaurant.description = description
    restaurant.state = state
    restaurant.lga = lga
    restaurant.address = address
    
    # ✅ Only upload if a new image is provided
    if 'image' in request.FILES:
        restaurant.image = request.FILES['image']
    
    restaurant.save()
    
    return JsonResponse({'success': True})

# @admin_required
# @owner_required
# @require_POST
# @transaction.atomic
# def update_operations_settings(request, restaurant_id=None):
#     restaurant = get_admin_restaurant(request, restaurant_id)
#     business_type = (restaurant.business_type or "").lower()

#     service_mode = request.POST.get('service_mode')
#     delivery_fee = request.POST.get('delivery_fee')
#     max_tables = int(request.POST.get('max_tables')) if request.POST.get('max_tables') else None
#     vendor_type = request.POST.get('vendor_type')
    
#     if service_mode not in ['dine_in', 'delivery', 'both']:
#         return JsonResponse({'error': 'Invalid service mode.'}, status=400)
    
#     # Vendor must have vendor_type
#     if business_type == 'vendor' and not vendor_type:
#         return JsonResponse({'error': 'Vendor type is required.'}, status=400)
    
#     # Only require delivery_fee if service_mode includes delivery
#     if service_mode in ['delivery', 'both'] and not delivery_fee:
#         return JsonResponse({'error': 'Delivery fee is required for delivery mode.'}, status=400)
    
#     # Only require max_tables if business is restaurant AND service includes dine_in
#     if business_type == 'restaurant' and service_mode in ['dine_in', 'both'] and not max_tables:
#         return JsonResponse({'error': 'Max tables is required for dine-in mode.'}, status=400)
    
#     restaurant.service_mode = service_mode
#     restaurant.delivery_fee = delivery_fee
#     restaurant.max_tables = max_tables
#     restaurant.vendor_type = vendor_type
#     restaurant.save()
#     print("vendor_type: ", vendor_type)
    
#     return JsonResponse({'success': True})



@admin_required
@owner_required
@require_POST
@transaction.atomic
def update_operations_settings(request, restaurant_id=None):
    membership = get_admin_restaurant(request)
    restaurant = membership.restaurant

    # ── Business type: only settable once, during onboarding ──
    posted_business_type = (request.POST.get('business_type') or '').strip().lower()

    if not restaurant.business_type:
        
        # Onboarding: must choose a type, and it's locked from now on
        if posted_business_type not in ('restaurant', 'vendor'):
            return JsonResponse(
                {'error': 'Please select a valid business type (Restaurant or Vendor).'},
                status=400,
            )
        restaurant.business_type = posted_business_type
    else:
        # Already registered: reject any attempt to change it
        if posted_business_type and posted_business_type != restaurant.business_type:
            return JsonResponse(
                {'error': 'Business type cannot be changed after registration.'},
                status=400,
            )
        # If the client didn't send it, fall back to what's on the record
        business_type = restaurant.business_type

    business_type = restaurant.business_type  # single source of truth

    # ── Read inputs ──
    delivery_fee_raw = request.POST.get('delivery_fee')
    max_tables_raw = request.POST.get('max_tables')
    vendor_type = (request.POST.get('vendor_type') or '').strip() or None

    # ── VENDOR: forced to delivery, needs vendor_type + delivery_fee ──
    if business_type == 'vendor':
        if not vendor_type or vendor_type not in ('cooked_food', 'goods'):
            return JsonResponse({'error': 'Vendor type is required.'}, status=400)

        try:
            delivery_fee = float(delivery_fee_raw) if delivery_fee_raw not in (None, '', '0') else 0
        except (TypeError, ValueError):
            return JsonResponse({'error': 'Delivery fee must be a number.'}, status=400)

        if delivery_fee <= 0:
            return JsonResponse({'error': 'Delivery fee is required for vendors.'}, status=400)

        restaurant.service_mode = 'delivery'
        restaurant.vendor_type = vendor_type
        restaurant.delivery_fee = delivery_fee
        restaurant.max_tables = 0
        restaurant.save()
        return JsonResponse({'success': True})

    # ── RESTAURANT: forced to dine_in, needs max_tables ──
    if business_type == 'restaurant':
        if not max_tables_raw:
            return JsonResponse({'error': 'Max tables is required for dine-in restaurants.'}, status=400)
        try:
            max_tables = int(max_tables_raw)
        except (TypeError, ValueError):
            return JsonResponse({'error': 'Max tables must be a whole number.'}, status=400)

        if max_tables < 1:
            return JsonResponse({'error': 'Restaurant must have at least 1 table.'}, status=400)

        restaurant.service_mode = 'dine_in'
        restaurant.max_tables = max_tables
        restaurant.delivery_fee = 0
        restaurant.save()
        return JsonResponse({'success': True})

    return JsonResponse({'error': 'Unknown business type.'}, status=400)
 




@csrf_protect
@require_POST
@admin_required
@owner_required
def verify_bank_account(request):
    bank_code = request.POST.get('bank_code')
    account_number = request.POST.get('account_number')

    if not bank_code or not account_number:
        return JsonResponse({'error': 'Bank and account number are required.'}, status=400)

    # Replace with your actual Squad Secret Key in settings.py
    squad_secret_key = settings.SQUAD_SECRET_KEY 
    url = "https://sandbox-api-d.squadco.com/payout/account/lookup"

    headers = {
        "Authorization": f"Bearer {squad_secret_key}",
        "Content-Type": "application/json"
    }
    payload = {
        "bank_code": bank_code,
        "account_number": account_number
    }

    try:
        response = requests.post(url, json=payload, headers=headers, timeout=10)
        data = response.json()
        print("look up data: ", data)
        
        if response.status_code == 200 and data.get('success'):
            return JsonResponse({
                'success': True,
                'account_name': data['data']['account_name']
            })
        else:
            return JsonResponse({'error': data.get('message', 'Verification failed')}, status=400)
    except Exception as e:
        return JsonResponse({'error': 'Could not connect to verification service.'}, status=500)



@admin_required
@require_POST
@transaction.atomic
@owner_required
def update_bank_settings(request, restaurant_id=None):
    membership = get_admin_restaurant(request)
    restaurant = membership.restaurant

    bank_account_name = request.POST.get('bank_account_name')
    bank_account_number = request.POST.get('bank_account_number')
    bank_name = request.POST.get('bank_name')
    bank_code = request.POST.get('bank_code')

    if not bank_account_name:
        return JsonResponse({'error': 'bank_account_name is required.'}, status=400)
    
    if not bank_account_number:
        return JsonResponse({'error': 'bank_account_number is required.'}, status=400)
    if not bank_name:
        return JsonResponse({'error': 'bank_name is required.'}, status=400)
    if not bank_code:
        return JsonResponse({'error': 'bank_code is required.'}, status=400)
    
    restaurant.bank_account_name = bank_account_name
    restaurant.bank_account_number = bank_account_number
    restaurant.bank_name = bank_name
    restaurant.bank_code = bank_code
    restaurant.save()
    
    return JsonResponse({'success': True})


@admin_required
@require_POST
@transaction.atomic
@owner_required
def toggle_shop_status(request, restaurant_id=None):
    membership = get_admin_restaurant(request)
    restaurant = membership.restaurant

    is_accepting_orders = request.POST.get('is_accepting_orders') == 'true'
    print("is_accepting_orders: ", is_accepting_orders)
    restaurant.is_accepting_orders = is_accepting_orders
    restaurant.save()
    
    return JsonResponse({'success': True})




@admin_required
@owner_required
@require_POST
def verify_bot_token(request):
    bot_token = request.POST.get('bot_token')
    if not bot_token:
        return JsonResponse({'error': 'Token is required'}, status=400)

    try:
        # Call Telegram API
        response = requests.get(f"https://api.telegram.org/bot{bot_token}/getMe", timeout=30)
        data = response.json()

        if data.get('ok'):
            username = data['result']['username']
            return JsonResponse({'success': True, 'username': username})
        else:
            return JsonResponse({'error': 'Invalid bot token.'}, status=400)

    except requests.RequestException:
        return JsonResponse({'error': 'Failed to connect to Telegram API.'}, status=502)
    except Exception as e:
        return JsonResponse({'error': 'Failed to connect to Telegram API.'}, status=500)



@csrf_exempt
@admin_required
@transaction.atomic
@owner_required
def settings_telegram_callback(request):
    
    # 1. Grab the data from the URL
    data = request.GET.dict()
    print("Telegram callback data: ", data)
    received_hash = data.pop('hash', None)
    
    if not received_hash:
        messages.error(request, "Authentication failed: Missing hash.")
        return redirect('useradmin:shop-settings')

    # 2. Verify Hash (EXACTLY like your manager login)
    check_string = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
    secret_key = hashlib.sha256(settings.TELEGRAM_BOT_TOKEN.encode()).digest()
    calculated_hash = hmac.new(secret_key, check_string.encode(), hashlib.sha256).hexdigest()

    if not hmac.compare_digest(calculated_hash, received_hash):
        messages.error(request, "Authentication failed: Invalid signature.")
        return redirect('useradmin:shop-settings')

    # 3. Extract Data
    telegram_id = int(data.get('id'))
    username = data.get('username', data.get('first_name'))

    # 4. Find the restaurant and save
    membership = get_admin_restaurant(request)
    restaurant = membership.restaurant
    
    if restaurant:

        restaurant.owner_telegram_id = telegram_id
        restaurant.owner_telegram_username = username
        restaurant.save()
        
        # ✅ RETURN THE MESSAGE IN THE JSON RESPONSE
        return JsonResponse({
            'success': True, 
            'telegram_id': telegram_id, 
            'username': username,
            'message': f'Telegram connected successfully as @{username}!'
        })
    
    return JsonResponse({'error': 'Restaurant not found.'}, status=404)

from django.views.decorators.http import require_GET

@require_GET
@admin_required
@owner_required
def disconnect_telegram(request):
    
    # Find the restaurant for the current logged-in owner
    membership = get_admin_restaurant(request)
    restaurant = membership.restaurant

    if restaurant:
        restaurant.owner_telegram_username = None
        restaurant.owner_telegram_id = None
        restaurant.save()

    return JsonResponse({'success': True, 'message': 'Telegram disconnected successfully.'})


@admin_required
@require_POST
@transaction.atomic
@owner_required
def update_bot_settings(request, restaurant_id=None):
    membership = get_admin_restaurant(request)
    restaurant = membership.restaurant
    
    bot_token = request.POST.get('bot_token')
    
    if not bot_token:
        return JsonResponse({'error': 'bot_token is required.'}, status=400)
    
    if not restaurant.owner_telegram_id:
        return JsonResponse({'error': 'Please connect your Telegram account first.'}, status=400)

    # Verify token with Telegram
    try:
        response = requests.get(f"https://api.telegram.org/bot{bot_token}/getMe", timeout=20)
        data = response.json()
        if not data.get('ok'):
            return JsonResponse({'error': 'Invalid bot token. Telegram rejected it.'}, status=400)
        real_username = data['result']['username']
        real_bot_id = data['result']['id']
    except requests.RequestException:
        return JsonResponse({'error': 'Failed to connect to Telegram API.'}, status=502)
    except Exception:
        return JsonResponse({'error': 'An unexpected error occurred.'}, status=500)

    # ✅ Billing Logic: Only start the clock on the FIRST bot creation
    if not restaurant.bot_created:
        now = timezone.now()
        restaurant.bot_created = now
        restaurant.next_billing_date = now + timedelta(days=30) 
        
        logger.info(f"💰 Billing cycle started for {restaurant.name}. Next payment due: {restaurant.next_billing_date}")
    
    # Save bot details
    restaurant.bot_username = real_username
    restaurant.bot_token = bot_token
    restaurant.bot_id = real_bot_id
    restaurant.save()        
    
    return JsonResponse({'success': True})




@admin_required
@owner_required
def billing_settings_view(request):
    membership = get_admin_restaurant(request)
    restaurant = membership.restaurant

    # ✅ Find any pending or overdue invoice
    active_invoice = AuditInvoice.objects.filter(
        restaurant=restaurant,
        status__in=['pending', 'overdue']
    ).order_by('-created_at').first()

    # Determine the UI state based on the invoice found
    invoice_state = 'none'
    if active_invoice:
        invoice_state = active_invoice.status

    context = {
        'restaurant': restaurant,
        'active_invoice': active_invoice,
        'invoice_state': invoice_state,
        'has_bot': bool(restaurant.bot_id),
    }
    print("invoice data: ", context)
    
    return render(request, 'useradmin/billing.html', context)















def queue_telegram_setup(restaurant, dine_id, delivery_id):
    """Helper function to push the setup task to Redis"""
    task_data = {
        "restaurant_id": restaurant.rid,
        "restaurant_name": restaurant.name,
        "bot_username": restaurant.bot_username,
        "bot_id": restaurant.bot_id,
        "owner_telegram_id": restaurant.owner_telegram_id,
        "owner_name": restaurant.first_name,
        "service_mode": restaurant.service_mode,
        "dine_in_group_id": dine_id,
        "delivery_group_id": delivery_id,
    }
    print("task data: ",  task_data)
    
    # Redis XADD values must be str/bytes/int/float — never None
    task_data = {k: "" if v is None else str(v) for k, v in task_data.items()}

    try:
        r = redis.Redis.from_url(settings.REDIS_URL)
        r.xadd("telegram:setup", task_data, maxlen=100, approximate=True)
        logger.info(f"📦 Telegram setup queued for {restaurant.name}")
    except Exception as e:
        logger.error(f"Failed to queue Telegram setup for {restaurant.name}: {e}")
        raise  # Re-raise so the view knows it failed!




@csrf_protect
@require_POST
@transaction.atomic
@admin_required
def cancel_dine_in_session(request):
    """
    Traditional Django view to cancel a dine-in session.
    Returns JSON responses for AJAX calls from the frontend.
    """
    try:
        # ─── 1. GET MEMBERSHIP ───
        membership = get_admin_restaurant(request)
        if not membership:
            return JsonResponse({"error": "No restaurant associated with this account."}, status=403)

        restaurant = membership.restaurant

        # ─── 2. PARSE REQUEST ───
        if request.content_type == 'application/json':
            data = json.loads(request.body)
            session_id = data.get('session_id')
            reason = data.get('reason', '').strip()
        else:
            session_id = request.POST.get('session_id')
            reason = request.POST.get('reason', '').strip()

        if not session_id:
            return JsonResponse({"error": "Missing session_id."}, status=400)
        if not reason:
            return JsonResponse({"error": "A cancellation reason is mandatory."}, status=400)

        # ─── 3. FETCH SESSION ───
        try:
            dine_session = DineInOTPSession.objects.select_for_update().select_related('restaurant').get(
                session_id=session_id,
                restaurant=restaurant # 🔒 Scope to this restaurant
            )
        except DineInOTPSession.DoesNotExist:
            return JsonResponse({"error": "Session not found or does not belong to your restaurant."}, status=404)

        # ─── 4. STATE CHECKS ───
        if dine_session.status in ['cancelled', 'expired']:
            return JsonResponse({"error": f"Cannot cancel a session that is already {dine_session.status}."}, status=400)
        
        checkout_session = getattr(dine_session, 'checkout_session', None)
        if checkout_session and checkout_session.payment_status == 'paid':
            return JsonResponse({"error": "Cannot cancel: Payment has already been completed."}, status=400)

        # ─── 5. CAPTURE FRAUD SNAPSHOT ───
        batches = []
        total_ordered_value = Decimal('0.00')
        
        if checkout_session:
            order_batches = OrderBatch.objects.filter(checkout_session=checkout_session)
            for batch in order_batches:
                batches.append({
                    "batch_id": batch.bid,
                    "status": batch.status,
                    "total_price": str(batch.total_price)
                })
                total_ordered_value += batch.total_price


        snapshot_data = {
            "table_number": dine_session.table_number,
            "waiter_telegram_id": dine_session.waiter_telegram_id,
            "waiter_username": dine_session.waiter_username,
            "checkout_session_id": checkout_session.session_id,
            "total_orders_value": float(total_ordered_value),
            "order_batches": batches,
            "payment_method": None,

            # ─── Performer snapshot (frozen at action time) ───
            "performed_by_type": "admin_user",
            "performed_by_id": request.user.id,
            "performed_by_email": request.user.email or None,
            "performed_by_name": request.user.get_full_name() or request.user.email,
            "performed_by_role": membership.role,
            "performed_by_role_display": membership.get_role_display(),
        }


        # ─── 6. PROCESS CANCELLATION ───
        now = timezone.now()
        dine_session.status = 'cancelled'
        dine_session.cancelled_by = request.user
        dine_session.cancellation_reason = reason
        dine_session.cancelled_at = now
        dine_session.closed_at = now
        dine_session.save(update_fields=[
            'status', 'cancelled_by', 
            'cancellation_reason', 'cancelled_at', 'closed_at'
        ])

        if checkout_session:
            checkout_session.is_active = False
            checkout_session.payment_in_progress = False
            checkout_session.save(update_fields=['is_active', 'payment_in_progress'])

        dine_session.participants.filter(status='accepted').update(
            status='removed', 
            removed_at=timezone.now()
        )

        # ─── 7. IMMUTABLE AUDIT LOG ───
        AuditLog.objects.create(
            dine_session=dine_session,
            action='CANCELLED',
            performed_by=request.user,
            snapshot_data=snapshot_data,
            reason=reason
        )

        # ─── 8. RESPONSE ───
        fraud_flag = "SUSPICIOUS" if total_ordered_value > 0 else "NORMAL"
        
        # 👈 FIX: Use get_full_name() instead of email
        logger.info(
            f"Session {session_id} cancelled by {request.user.get_full_name()} ({membership.role}). "
            f"Reason: {reason}. Flag: {fraud_flag}. Value: ₦{total_ordered_value:,.2f}"
        )

        return JsonResponse({
            "success": True,
            "message": "Table session cancelled successfully.",
            "fraud_flag": fraud_flag,
            "total_orders_value": float(total_ordered_value) # 👈 FIX: Cast to float
        }, status=200)

    except Exception as e:
        logger.exception(f"Unexpected error in cancellation view: {e}")
        return JsonResponse({"error": "Internal server error."}, status=500)










def _build_table_timeline(dine_session):
    """
    Build the chronological timeline for a single session.
    Returns: (timeline_events, financials_dict)
    """
    events = []
    kitchen_total = Decimal('0.00')
    vat_amount = Decimal('0.00')
    bank_fee = Decimal('0.00')
    financial_total = Decimal('0.00')

    # ─── 1. Table Opened ───
    events.append({
        "time": dine_session.created_at,
        "title": "Table Opened",
        "description": f"Waiter: {dine_session.waiter_username}",
        "icon": "🪑",
        "is_alert": False,
    })

    # ─── 2. Host verified (customer who opened the table session) ───
    if dine_session.verified_at and dine_session.user:
        host_user = dine_session.user
        raw_username = (host_user.username or "").strip()
        if raw_username.lower() == "none":
            raw_username = ""
        host_name = (
            raw_username
            or (host_user.first_name or "").strip()
            or "Unknown Host"
        )

        events.append({
            "time": dine_session.verified_at,
            "title": f"{host_name} opened table",
            "description": "Host verified the table session",
            "icon": "👑",
            "is_alert": False,
        })

    # ─── 3. Participants (status-aware) ───
    for participant in dine_session.participants.all():
        user = participant.user

        if not user:
            username = "Unknown User"
        else:
            raw_username = (user.username or "").strip()
            if raw_username.lower() == "none":
                raw_username = ""

            username = (
                raw_username
                or (user.first_name or "").strip()
                or "Unknown User"
            )

        if participant.status == 'pending':
            events.append({
                "time": participant.requested_at,
                "title": f"{username} requested to join",
                "description": "Awaiting host approval",
                "icon": "📩",
                "is_alert": False,
            })

        elif participant.status == 'accepted':
            events.append({
                "time": participant.resolved_at or participant.requested_at,
                "title": f"{username} joined",
                "description": "Participant connected to table",
                "icon": "👥",
                "is_alert": False,
            })

        elif participant.status == 'declined':
            events.append({
                "time": participant.resolved_at or participant.requested_at,
                "title": f"{username} was declined",
                "description": "Host declined the join request",
                "icon": "❌",
                "is_alert": False,
            })

        elif participant.status == 'removed':
            events.append({
                "time": participant.removed_at or participant.requested_at,
                "title": f"{username} was removed",
                "description": "Removed from the table after joining",
                "icon": "🚪",
                "is_alert": False,
            })

    # ─── 3. Orders & financial breakdown ───
    checkout = getattr(dine_session, 'checkout_session', None)

    if checkout:
        for batch in checkout.session_batches.all():
            kitchen_total += batch.total_price
            events.append({
                "time": batch.date_created,
                "title": f"Order [#{batch.bid}] Sent",
                "description": f"Food: ₦{batch.total_price:,.2f}",
                "icon": "📝",
                "is_alert": False,
            })

        # 👇 THE ONLY RULE
        if checkout.payment_status == 'paid' and checkout.amount_received:
            financial_total = checkout.amount_received
            vat_amount = checkout.vat_amount or Decimal('0.00')
            bank_fee = checkout.bank_fee or Decimal('0.00')
        elif kitchen_total > 0:
            amounts = calculate_payment_amounts(
                kitchen_total, 'dine_in', dine_session.restaurant
            )
            financial_total = amounts['transfer_total']
            vat_amount = amounts['vat']
            bank_fee = amounts['transfer_fee']

        # ─── 4. Transfer payment received (webhook / re-query / cron) ───
        # Manual cash/POS payments are recorded via AuditLog — skip this
        # event for those, otherwise the timeline shows two payment events
        # for the same table (one "Transfer Payment Received" + one
        # "Marked as Paid (CASH)").
        if checkout.paid_at and checkout.transaction_type == 'transfer':
            events.append({
                "time": checkout.paid_at,
                "title": "Transfer Payment Received",
                "description": (
                    f"Method: {checkout.get_transaction_type_display() or 'Transfer'} | "
                    f"₦{financial_total:,.2f}"
                ),
                "icon": "✅",
                "is_alert": False,
            })

    # ─── 5. Audit logs ───
    for log in dine_session.audit_logs.all():
        snapshot = log.snapshot_data or {}
        performer_type = snapshot.get('performed_by_type')
        snapshot_name = snapshot.get('performed_by_name') or ""
        snapshot_role_display = snapshot.get('performed_by_role_display') or ""
        snapshot_payment_method = snapshot.get('payment_method') or ""
        is_manager_override = snapshot.get('is_manager_override', False)

        # ─── Resolve performer (snapshot first, legacy fallback) ───
        performer_name = "System"
        role_suffix = ""

        if performer_type == 'telegram_waiter':
            performer_name = snapshot_name or "Unknown Waiter"
            if snapshot_role_display:
                role_suffix = f" ({snapshot_role_display})"

        elif performer_type == 'admin_user':
            performer_name = snapshot_name or "Unknown Admin"
            if snapshot_role_display:
                role_suffix = f" ({snapshot_role_display})"

        elif log.performed_by:
            # Legacy admin log written before snapshot fields existed.
            # Use the prefetched memberships list — do NOT call .filter()
            # on the manager, it bypasses the prefetch cache and fires
            # a new query per audit log.
            performer_name = log.performed_by.get_full_name() or log.performed_by.email

            membership = next(
                (
                    candidate
                    for candidate in log.performed_by.memberships.all()
                    if candidate.restaurant_id == dine_session.restaurant_id
                ),
                None,
            )
            if membership:
                role_suffix = f" ({membership.get_role_display()})"

        # ─── Action-specific rendering ───
        action = log.action
        is_alert = False
        icon = "🚨"
        title = log.get_action_display()

        if action == 'CANCELLED':
            # Per business rule: every cancellation is suspicious,
            # regardless of whether food was ordered.
            is_alert = True
            icon = "🚫"
            title = "Session Cancelled"

        elif action == 'MANUAL_PAID':
            # Manual cash/POS close is always suspicious — it bypasses the
            # transfer flow, so the owner should be able to see it at a glance.
            is_alert = True

            method_label = (
                snapshot_payment_method.upper()
                if snapshot_payment_method
                else "CASH/POS"
            )

            if is_manager_override:
                title = f"Manager Override — Marked as Paid ({method_label})"
                icon = "💳"
            else:
                title = f"Marked as Paid ({method_label})"
                icon = "💰"

        elif action == 'TABLE_CHANGED':
            title = "Table Number Changed"
            icon = "🔄"

        # ─── Description parts ───
        parts = [f"By {performer_name}{role_suffix}"]

        if action == 'MANUAL_PAID':
            parts.append(f"Amount: ₦{financial_total:,.2f}")
            if snapshot_payment_method:
                parts.append(f"Method: {snapshot_payment_method.upper()}")

        if log.reason and action == 'CANCELLED':
            # Cancellation reason is user-provided context — always show.
            # For MANUAL_PAID, the reason is auto-generated and already
            # captured by the method + performer fields above.
            parts.append(f"Reason: {log.reason}")

        if action == 'CANCELLED' and kitchen_total > 0:
            charges = abs(financial_total - kitchen_total)
            parts.append(
                f"Uncollected: ₦{financial_total:,.2f} "
                f"(Food ₦{kitchen_total:,.2f} + VAT & Service Fee ₦{charges:,.2f})"
            )

        events.append({
            "time": log.created_at,
            "title": title,
            "description": " | ".join(parts),
            "icon": icon,
            "is_alert": is_alert,
        })

    events.sort(key=lambda x: x["time"])

    return events, {
        "food": kitchen_total,
        "vat": vat_amount,
        "bank_fee": bank_fee,
        "total": financial_total,
    }

    
# @admin_required
# def audit_dashboard_view(request):
#     membership = get_admin_restaurant(request)
#     restaurant = membership.restaurant
#     today = timezone.now().date()

#     # ─── 2. KPI AGGREGATIONS ───
#     base_batch_query = OrderBatch.objects.filter(
#         restaurant=restaurant,
#         date_created__date=today,
#         checkout_session__payment_status='paid'
#     )

#     total_revenue = base_batch_query.aggregate(Sum('total_price'))['total_price__sum'] or 0

#     total_cash_pos = base_batch_query.filter(
#         checkout_session__transaction_type__in=['cash', 'pos']
#     ).aggregate(Sum('total_price'))['total_price__sum'] or 0

#     total_transfer = base_batch_query.filter(
#         checkout_session__transaction_type='transfer'
#     ).aggregate(Sum('total_price'))['total_price__sum'] or 0



#     # ─── 3. SESSIONS & FRAUD DETECTION ───
#     dine_sessions_today = DineInOTPSession.objects.filter(
#         restaurant=restaurant,
#         status__in=['verified', 'expired', 'cancelled'],
#     ).select_related(
#         'checkout_session',
#         'cancelled_by',
#     ).prefetch_related(
#         'participants',
#         'participants__user',
#         'audit_logs',
#         'audit_logs__performed_by',
#         'audit_logs__performed_by__memberships',
#         'checkout_session__session_batches',
#         'checkout_session__session_batches__telegram_user'
#     ).order_by('-id')


#     dine_sessions_data = []
#     suspicious_count = 0

#     for dine_session in dine_sessions_today:
#         timeline, financials = _build_table_timeline(dine_session)

#         kitchen_total = financials['food']

#         fraud_flag = "NORMAL"
#         # if dine_session.status == 'cancelled' and kitchen_total > 0:
#         if dine_session.status == 'cancelled':
#             fraud_flag = "CRITICAL"
#             suspicious_count += 1
#         elif dine_session.audit_logs.filter(action='MANUAL_PAID').exists():
#             fraud_flag = "SUSPICIOUS"
#             suspicious_count += 1

#         checkout = getattr(dine_session, 'checkout_session', None)
#         checkout_session_id = checkout.session_id if checkout else None

#         transaction_type = checkout.transaction_type if checkout else None
#         checkout_url = (
#             reverse('useradmin:dine-in-order-details',
#                     kwargs={'session_id': checkout.session_id})
#             if checkout else None
#         )

#         dine_sessions_data.append({
#             "id": dine_session.session_id,
#             "checkout_session_id": checkout_session_id,
#             "table_number": dine_session.table_number,
#             "waiter_name": dine_session.waiter_username,
#             "waiter_telegram_id": dine_session.waiter_telegram_id,   # 👈 ADD THIS LINE

#             "opened_at": dine_session.created_at,
#             "closed_at": dine_session.closed_at,
#             "status": dine_session.status,
#             "amount": financials['total'],
#             "kitchen_value": financials['food'],
#             "vat_service_fee": financials['total'] - financials['food'],  # 👈 this
            
#             "transaction_type": transaction_type,   # 👈 new
#             "checkout_url": checkout_url,           # 👈 new
#             "fraud_flag": fraud_flag,
#             "timeline": timeline,
#         })

#     # ─── 4. LEADERBOARD (placeholder) ───
#     leaderboard = [
#         {"name": "John Doe", "orders_count": 50, "shrinkage": 15, "unaccounted_value": 50000},
#         {"name": "Sarah Jane", "orders_count": 40, "shrinkage": 1, "unaccounted_value": 2000},
#     ]

#     context = {
#         "total_revenue": total_revenue,
#         "total_cash_pos": total_cash_pos,
#         "total_transfer": total_transfer,
#         "suspicious_count": suspicious_count,
#         "sessions": dine_sessions_data,
#         "leaderboard": leaderboard,
#     }

#     return render(request, 'useradmin/audit_dashboard2.html', context)


# manual_paid_logs = AuditLog.objects.filter(
#     dine_session_id=OuterRef('pk'),  # Replace with your actual ForeignKey field name
#     action='MANUAL_PAID',
# )

# suspicious_count = dine_sessions_today.filter(
#     Q(status='cancelled') | Exists(manual_paid_logs)
# ).count()


from django.db.models import (
    BooleanField, Case, Count, Exists, OuterRef, Q, Sum, Value, When,
)

@admin_required
def audit_dashboard_view(request):
    membership = get_admin_restaurant(request)
    restaurant = membership.restaurant
    today = timezone.now().date()

    # ─── KPI AGGREGATIONS (unchanged) ───
    base_batch_query = OrderBatch.objects.filter(
        restaurant=restaurant,
        date_created__date=today,
        checkout_session__payment_status='paid'
    )
    total_revenue = base_batch_query.aggregate(Sum('total_price'))['total_price__sum'] or 0
    total_cash_pos = base_batch_query.filter(
        checkout_session__transaction_type__in=['cash', 'pos']
    ).aggregate(Sum('total_price'))['total_price__sum'] or 0
    total_transfer = base_batch_query.filter(
        checkout_session__transaction_type='transfer'
    ).aggregate(Sum('total_price'))['total_price__sum'] or 0

    manual_paid_logs = AuditLog.objects.filter(
        dine_session_id=OuterRef('pk'),
        action='MANUAL_PAID',
    )

    # ─── BASE QUERYSET (used for counts + filtered views) ───
    base_sessions = DineInOTPSession.objects.filter(
        restaurant=restaurant,
        # created_at__date=today,
    ).exclude(
        status='pending',
    ).select_related(
        'checkout_session',
        'cancelled_by',
    ).prefetch_related(
        'participants',
        'participants__user',
        'audit_logs',
        'audit_logs__performed_by',
        'audit_logs__performed_by__memberships',
        'checkout_session__session_batches',
        'checkout_session__session_batches__telegram_user',
    ).annotate(
        is_suspicious=Case(
            When(Q(status='cancelled') | Exists(manual_paid_logs), then=Value(True)),
            default=Value(False),
            output_fields=BooleanField(),
        )
    ).order_by('-id')

    # ─── COUNTS (one query, used for KPI + tab badges) ───
    counts = base_sessions.aggregate(
        paid=Count('id', filter=Q(checkout_session__payment_status='paid')),
        cancelled=Count('id', filter=Q(status='cancelled')),
        unpaid=Count(
            'id',
            filter=(
                Q(checkout_session__payment_status='unpaid')
                | Q(checkout_session__isnull=True)
            ) & ~Q(status='cancelled'),
        ),
        suspicious=Count('id', filter=Q(is_suspicious=True)),
    )

    bucket_counts = {
        "paid": counts['paid'],
        "unpaid": counts['unpaid'],
        "cancelled": counts['cancelled'],
    }
    suspicious_count = counts['suspicious']

    # ─── TAB FILTER (default: unpaid — the actionable tab) ───
    status = (request.GET.get('status') or 'unpaid').lower()

    if status == 'paid':
        dine_sessions_today = base_sessions.filter(
            checkout_session__payment_status='paid'
        )
    elif status == 'cancelled':
        dine_sessions_today = base_sessions.filter(status='cancelled')
    else:
        status = 'unpaid'
        dine_sessions_today = base_sessions.filter(
            Q(checkout_session__payment_status='unpaid')
            | Q(checkout_session__isnull=True)
        ).exclude(status='cancelled')

    # ─── BUILD CARDS ───
    dine_sessions_data = []

    for dine_session in dine_sessions_today:
        timeline, financials = _build_table_timeline(dine_session)

        fraud_flag = "NORMAL"
        if dine_session.is_suspicious:
            if dine_session.status == 'cancelled':
                fraud_flag = "CRITICAL"
            else:
                fraud_flag = "SUSPICIOUS"

        checkout = getattr(dine_session, 'checkout_session', None)
        payment_status = checkout.payment_status if checkout else 'unpaid'

        checkout_url = (
            reverse('useradmin:dine-in-order-details',
                    kwargs={'session_id': checkout.session_id})
            if checkout else None
        )

        dine_sessions_data.append({
            "id": dine_session.session_id,
            "checkout_session_id": checkout.session_id if checkout else None,
            "table_number": dine_session.table_number,
            "waiter_name": dine_session.waiter_username,
            "waiter_telegram_id": dine_session.waiter_telegram_id,

            "opened_at": dine_session.created_at,
            "closed_at": dine_session.closed_at,
            "status": dine_session.status,
            "payment_status": payment_status,
            "amount": financials['total'],
            "kitchen_value": financials['food'],
            "vat_service_fee": financials['total'] - financials['food'],

            "transaction_type": checkout.transaction_type if checkout else None,
            "checkout_url": checkout_url,
            "fraud_flag": fraud_flag,
            "timeline": timeline,
        })

    context = {
        "total_revenue": total_revenue,
        "total_cash_pos": total_cash_pos,
        "total_transfer": total_transfer,
        "suspicious_count": suspicious_count,
        "sessions": dine_sessions_data,

        # Tab state
        "restaurant": restaurant,
        "status_filter": status,
        "bucket_counts": bucket_counts,
    }

    return render(request, 'useradmin/audit_dashboard2.html', context)



@csrf_protect
@require_POST
@admin_required
def save_pos_cash_manager_override(request):
    """
    Manager/Owner override view to mark a dine-in table as paid via cash or POS.

    This is a traditional Django view (JsonResponse) for the audit dashboard.
    Unlike the waiter endpoint, managers and owners can close ANY table in
    their restaurant — waiter isolation does not apply here. The audit log
    records who overrode the table so the timeline reads:

        "By John Doe (Manager)"   or   "By Sarah Jane (Owner)"

    Scope is enforced: a manager can only close tables belonging to their
    own restaurant (via `get_admin_restaurant`).

    Endpoint is intentionally separate from `SavePosCashWaiterAPIView`
    because:
      - Waiters are unauthenticated Telegram users → group + ownership checks
      - Managers are Django-auth users → trust request.user + membership role
      - Mixing both in one endpoint would create an ambiguous performer snapshot
    """

    ACCEPTED_PAYMENT_METHODS = ('cash', 'pos')

    try:
        # ─── 1. GET MEMBERSHIP ───
        membership = get_admin_restaurant(request)
        if not membership:
            return JsonResponse(
                {"error": "No restaurant associated with this account."},
                status=403,
            )

        restaurant = membership.restaurant

        # ─── 2. PARSE REQUEST (JSON or form-encoded) ───
        if request.content_type == 'application/json':
            data = json.loads(request.body)
        else:
            data = request.POST

        session_id = data.get('session_id')
        payment_method = (data.get('payment_method') or '').lower()

        if not session_id:
            return JsonResponse({"error": "Missing session_id."}, status=400)

        if payment_method not in ACCEPTED_PAYMENT_METHODS:
            return JsonResponse(
                {"error": f"payment_method must be one of {ACCEPTED_PAYMENT_METHODS}."},
                status=400,
            )

        # ─── 3. TRANSACTION: LOCK, VERIFY, MARK PAID ───
        with transaction.atomic():
            try:
                checkout_session = (
                    CheckoutSession.objects
                    .select_for_update(of=('self',))
                    .select_related('dine_session', 'dine_session__restaurant')
                    .get(
                        session_id=session_id,
                        restaurant=restaurant,          # 🔒 scoped to this restaurant
                        service_mode='dine_in',
                    )
                )
            except CheckoutSession.DoesNotExist:
                return JsonResponse(
                    {"error": "Checkout session not found or does not belong to your restaurant."},
                    status=404,
                )

            dine_session = checkout_session.dine_session
            if not dine_session:
                return JsonResponse(
                    {"error": "No dine-in session attached to this checkout."},
                    status=400,
                )

            # Idempotency — a double-click on the dashboard
            if checkout_session.payment_status == 'paid':
                return JsonResponse({
                    "success": True,
                    "already_paid": True,
                    "message": "This session was already marked as paid.",
                }, status=200)

            # State checks
            if not checkout_session.is_active or not checkout_session.payment_in_progress:
                return JsonResponse(
                    {"error": "This session is no longer awaiting payment."},
                    status=400,
                )

            if dine_session.status in ('cancelled', 'expired'):
                return JsonResponse(
                    {"error": f"Cannot pay: session is already {dine_session.status}."},
                    status=400,
                )

            # ─── 4. SNAPSHOT ORDER BATCHES BEFORE MUTATING ───
            batches_snapshot = []
            total_ordered_value = Decimal('0.00')

            for batch in OrderBatch.objects.filter(checkout_session=checkout_session):
                batches_snapshot.append({
                    "batch_id": batch.bid,
                    "status": batch.status,
                    "total_price": str(batch.total_price),
                })
                total_ordered_value += batch.total_price

            # ─── 5. MARK PAID ───
            now = timezone.now()

            checkout_session.transaction_type = payment_method
            checkout_session.payment_status = 'paid'
            checkout_session.amount_received = checkout_session.expected_amount
            checkout_session.payment_in_progress = False
            checkout_session.is_active = False
            checkout_session.waiter_for_payment = dine_session.waiter_telegram_id
            checkout_session.paid_at = now

            checkout_session.save(update_fields=[
                'transaction_type',
                'payment_status',
                'amount_received',
                'payment_in_progress',
                'is_active',
                'waiter_for_payment',
                'paid_at',
            ])

            OrderBatch.objects.filter(
                checkout_session=checkout_session
            ).update(payment_status='paid')

            dine_session.status = 'expired'
            dine_session.closed_at = now
            dine_session.save(update_fields=['status', 'closed_at'])

            # ─── 6. LEDGER ───
            create_ledger_entry(checkout_session, payment_method)

            # ─── 7. AUDIT LOG (manager/owner snapshot) ───
            snapshot_data = {

                # Session snapshot
                "table_number": dine_session.table_number,
                "waiter_telegram_id": dine_session.waiter_telegram_id,
                "waiter_username": dine_session.waiter_username,
                "checkout_session_id": checkout_session.session_id,
                "total_orders_value": float(total_ordered_value),
                "order_batches": batches_snapshot,
                "payment_method": payment_method,

                # Performer snapshot
                "performed_by_type": "admin_user",
                "performed_by_id": request.user.id,
                "performed_by_email": request.user.email or None,
                "performed_by_name": request.user.get_full_name() or request.user.email,
                "performed_by_role": membership.role,
                "performed_by_role_display": membership.get_role_display(),

                # Override marker (manager closed a table they did not open)
                "is_manager_override": True,
            }

            AuditLog.objects.create(
                dine_session=dine_session,
                action='MANUAL_PAID',
                performed_by=request.user,
                snapshot_data=snapshot_data,
                reason=f"Marked as paid via {payment_method} by {membership.get_role_display()}",
            )

            logger.info(
                f"Table {dine_session.table_number} "
                f"(session {checkout_session.session_id}) "
                f"marked paid via {payment_method} by "
                f"{request.user.get_full_name() or request.user.email} "
                f"({membership.get_role_display()}). "
                f"Total: ₦{total_ordered_value:,.2f}"
            )

        # ─── 8. RESPONSE ───
        return JsonResponse({
            "success": True,
            "message": f"Payment recorded via {payment_method}.",
            "data": {
                "payment_status": "paid",
                "amount_received": str(checkout_session.amount_received),
                "payment_in_progress": False,
                "transaction_type": payment_method,
            },
        }, status=201)

    except Exception as e:
        logger.exception(f"save_pos_cash_manager_override error: {e}")
        return JsonResponse({"error": "Internal server error."}, status=500)


@csrf_protect
@require_POST
@admin_required
def notify_waiter_view(request):
    membership = get_admin_restaurant(request)
    if not membership:
        return JsonResponse({"error": "No restaurant on this account."}, status=403)

    restaurant = membership.restaurant
    session_id = (request.POST.get("session_id") or "").strip()
    if not session_id:
        return JsonResponse({"error": "Missing session_id."}, status=400)

    try:
        dine_session = DineInOTPSession.objects.get(
            session_id=session_id, restaurant=restaurant
        )
    except DineInOTPSession.DoesNotExist:
        return JsonResponse({"error": "Session not found."}, status=404)

    waiter_id = dine_session.waiter_telegram_id
    if not waiter_id:
        return JsonResponse({"error": "No waiter ID on this session."}, status=400)

    token = restaurant.get_bot_token()
    requester = request.user.get_full_name() or request.user.email or "Manager"
    role = membership.role.title()
    text = (
        f"🔔 Restaurant {role} wants to see you\n"
        f"Table {dine_session.table_number} · {restaurant.name}\n"
    )

    bot = Bot(token=token)

    try:
        bot.send_message(chat_id=waiter_id, text=text, timeout=10)
    except TelegramError as e:
        logger.warning("Waiter DM failed for %s: %s", waiter_id, e)

    # Fallback: mention in the restaurant group
    group_id = restaurant.kitchen_chat_id
    if group_id:
        try:
            bot.send_message(
                chat_id=group_id,
                text=f"{text}\n[Waiter](tg://user?id={waiter_id})",
                parse_mode="Markdown",
                timeout=10,
            )
            return JsonResponse({"success": True, "via": "group"})
        except TelegramError as e:
            logger.error("Group fallback failed: %s", e)

    return JsonResponse({"error": "Could not reach waiter."}, status=502)




class MetaOauthHandshakeView(APIView):

    @transaction.atomic
    @owner_required
    def post(self, request, *args, **kwargs):
        try:
            data = json.loads(request.body)
        except json.JSONDecodeError:
            return JsonResponse({'error': 'Invalid JSON'}, status=400)

        code = data.get('code')
        restaurant_rid = data.get('restaurant_slug')

        if not code or not restaurant_rid:
            return JsonResponse({'error': 'Missing code or restaurant ID'}, status=400)

        # Rate limit
        cache_key = f'meta_onboarding:{restaurant_rid}'
        if cache.get(cache_key):
            return JsonResponse({'error': 'Please wait before trying again.'}, status=429)
        cache.set(cache_key, True, 60)

        # Get restaurant
        try:
            restaurant = Restaurant.objects.get(rid=restaurant_rid)
        except Restaurant.DoesNotExist:
            return JsonResponse({'error': 'Restaurant not found'}, status=404)

        # Block re-connection
        if restaurant.is_whatsapp_active and restaurant.whatsapp_phone_number_id:
            return JsonResponse({
                'error': 'WhatsApp is already connected.',
            }, status=400)

        # ------------------------------------------------------------------
        # Step 1 ONLY: Exchange code for access token (fast, 1 API call)
        # ------------------------------------------------------------------
        token_url = 'https://graph.facebook.com/v20.0/oauth/access_token'
        token_params = {
            'client_id': settings.META_APP_ID,
            'client_secret': settings.META_APP_SECRET,
            'code': code,
            # 'redirect_uri': settings.META_REDIRECT_URI,
        }

        for i in range(3):
            try:
                token_response = httpx.get(token_url, params=token_params, timeout=10)
                token_data = token_response.json()

                if 'access_token' not in token_data:
                    return JsonResponse({
                        'error': 'Failed to get access token. Please try again.',
                        'details': token_data,
                    }, status=400)

                access_token = token_data['access_token']

            except Exception as e:
                logger.debug(f"failed to get access token for restaurant={restaurant.name} with an id={restaurant_rid}" , e)

                if i == 2:
                    return JsonResponse({
                        'error': 'Connection to Meta failed. Please try again.',
                    }, status=500)

        # ------------------------------------------------------------------
        # Save token immediately — Steps 2-4 run in background
        # ------------------------------------------------------------------
        restaurant.whatsapp_access_token = access_token
        restaurant.whatsapp_setup_status = 'pending'  # New field (see below)
        restaurant.save(update_fields=['whatsapp_access_token', 'whatsapp_setup_status'])

        # Queue the remaining steps as a background task
        from .tasks import complete_whatsapp_onboarding
        complete_whatsapp_onboarding.delay(restaurant_rid)

        return JsonResponse({
            'success': True,
            'message': 'WhatsApp is being set up. This may take a minute.',
        })

metaoauthhandshake_api_view = MetaOauthHandshakeView.as_view()


@admin_required
@require_POST
@transaction.atomic
def change_order_status(request, bid, restaurant_id=None):

    membership = get_admin_restaurant(request)
    restaurant = membership.restaurant

    if request.method == "POST":
        order = get_object_or_404(
            OrderBatch.objects.select_related('checkout_session'),
            bid=bid,
            restaurant=restaurant
        )

        new_status = request.POST.get("status")

        if new_status in dict(KITCHEN_STATUS_CHOICES):
            order.status = new_status
            order.save(update_fields=["status"])

            messages.success(
                request,
                f"Order status updated successfully to {new_status}."
            )
    else:
        messages.error(request, "Invalid status.")

    return redirect("useradmin:dine-in-order-details", session_id=order.checkout_session.session_id)



@ensure_csrf_cookie
@admin_required
@owner_required
def delivery_hours(request, restaurant_id=None):
    membership = get_admin_restaurant(request)
    restaurant = membership.restaurant

    # Block non-delivery restaurants
    if restaurant.business_type not in ('restaurant', 'vendor'):
        messages.error(request, "Delivery hours are only available for restaurants and vendors.")
        return redirect('useradmin:dashboard')
    
    if restaurant.business_type == 'restaurant' and restaurant.service_mode not in ('delivery', 'both'):
        messages.error(request, "Your restaurant does not offer delivery. Update your service mode first.")
        return redirect('useradmin:dashboard')
    
    for day in range(7):
        # Sunday = both None (closed), Mon-Sat = 9-5
        if day == 6:
            defaults = {'open_time': None, 'close_time': None}
        else:
            defaults = {'open_time': time(9, 0), 'close_time': time(17, 0)}
        
        RestaurantDeliveryOpeningHours.objects.get_or_create(
            restaurant=restaurant,
            day_of_week=day,
            defaults=defaults,
        )
    
    hours = RestaurantDeliveryOpeningHours.objects.filter(
        restaurant=restaurant
    ).order_by('day_of_week')
    
    context = {
        'hours': hours,
        'restaurant': restaurant,
    }
    return render(request, 'useradmin/delivery-hours.html', context)


@require_POST
@admin_required
@owner_required
def update_delivery_hours(request, restaurant_id=None):
    membership = get_admin_restaurant(request)
    restaurant = membership.restaurant

    day = int(request.POST.get('day_of_week'))
    open_time = request.POST.get('open_time') or None
    close_time = request.POST.get('close_time') or None
    print("request data: ", request.POST)
    
    hour, _ = RestaurantDeliveryOpeningHours.objects.get_or_create(
        restaurant=restaurant,
        day_of_week=day,
    )
    
    # Both empty = closed. Both filled = open.
    if open_time and close_time:
        hour.open_time = open_time
        hour.close_time = close_time
    else:
        hour.open_time = None
        hour.close_time = None
    
    hour.save()
    
    return JsonResponse({'success': True})

from datetime import date, timedelta, time  # For TimeField defaults
from django.db.models.functions import TruncDate
from decimal import Decimal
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
from django.conf import settings
from orders.models import KITCHEN_STATUS_CHOICES, OrderBatch, Product, OrderBatchItem, Category, CheckoutSession
from userAuths.models import InviteStaff, TelegramUser, AdminUser
from .forms import AddProductForm, AddCategoryForm
from .decorators import admin_required, owner_required
from django.views.decorators.http import require_POST
from django.utils import timezone

from django.core.exceptions import PermissionDenied
from restaurants.models import Restaurant, RestaurantDeliveryOpeningHours, RestaurantMembership
from django.views.decorators.http import require_POST
from django.views.decorators.csrf import ensure_csrf_cookie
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




logger = logging.getLogger(__name__)



def get_admin_restaurant(request, restaurant_id=None):
    """
    Production: Get the restaurant attached to the logged-in user.
    """
    # 1. Look up the user's active membership in the database
    membership = RestaurantMembership.objects.filter(
        user=request.user,
        is_active=True
    ).select_related('restaurant').first()

    # 2. If no membership exists, block them
    if not membership:
        raise PermissionDenied("You do not have an active restaurant.")

    # 3. Save it to the session (just in case other parts of your code need it)
    request.session['restaurant_id'] = membership.restaurant.rid

    # 4. Return the restaurant!
    return membership.restaurant


@never_cache
@admin_required
@owner_required
def invite_manager(request, restaurant_id=None):
    restaurant = get_admin_restaurant(request, restaurant_id)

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

    restaurant = get_admin_restaurant(request, restaurant_id)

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
    restaurant = get_admin_restaurant(request, restaurant_id)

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
    restaurant = get_admin_restaurant(request, restaurant_id)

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
    restaurant = get_admin_restaurant(request, restaurant_id)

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
    restaurant = get_admin_restaurant(request, restaurant_id)
    business_type = restaurant.business_type  # 'restaurant', 'vendor', or 'hotel'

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
    restaurant = get_admin_restaurant(request, restaurant_id)
    categories_list = Category.objects.filter(restaurant=restaurant).order_by('title')
    paginator = Paginator(categories_list, 5)
    page = request.GET.get('page')
    categories = paginator.get_page(page)
    return render(request, "useradmin/categories.html", {"categories": categories})


@admin_required
@owner_required
def edit_category(request, cid, restaurant_id=None):
    restaurant = get_admin_restaurant(request, restaurant_id)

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
    restaurant = get_admin_restaurant(request, restaurant_id)
    category = get_object_or_404(Category, cid=cid, restaurant=restaurant)
    category.delete()
    return redirect ("useradmin:dashboard-categories")


@admin_required
@require_POST
@owner_required
def delete_product(request, pid, restaurant_id=None):
    restaurant = get_admin_restaurant(request, restaurant_id)
    product = get_object_or_404(Product, pid=pid, restaurant=restaurant)
    product.delete()
    return redirect ("useradmin:dashboard-products")



def toggle_product_active(request, pid, restaurant_id=None):
    restaurant = get_admin_restaurant(request, restaurant_id)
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



from datetime import date, timedelta
from django.db.models import Sum
from django.core.paginator import Paginator



@admin_required
def dine_in_orders(request, restaurant_id=None):
    restaurant = get_admin_restaurant(request, restaurant_id)
    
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
    restaurant = get_admin_restaurant(request, restaurant_id)
    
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
    restaurant = get_admin_restaurant(request, restaurant_id)
    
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
    restaurant = get_admin_restaurant(request, restaurant_id)
    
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




@admin_required
@owner_required
def pos_config(request, restaurant_id=None):
    restaurant = get_admin_restaurant(request, restaurant_id)
    return render(request, 'useradmin/pos_config.html', {'restaurant': restaurant})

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
    restaurant = get_admin_restaurant(request)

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
    restaurant = get_admin_restaurant(request, restaurant_id)
    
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
    restaurant = get_admin_restaurant(request, restaurant_id)
    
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
    restaurant = get_admin_restaurant(request, restaurant_id)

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
 

@admin_required
@require_POST
@transaction.atomic
@owner_required
def update_bank_settings(request, restaurant_id=None):
    restaurant = get_admin_restaurant(request, restaurant_id)
    
    bank_account_name = request.POST.get('bank_account_name')
    bank_account_number = request.POST.get('bank_account_number')

    if not bank_account_name:
        return JsonResponse({'error': 'bank_account_name is required.'}, status=400)
    
    if not bank_account_number:
        return JsonResponse({'error': 'bank_account_number is required.'}, status=400)
    
    restaurant.bank_account_name = bank_account_name
    restaurant.bank_account_number = bank_account_number
    restaurant.save()
    
    return JsonResponse({'success': True})


# userAdmin/views.py
@admin_required
@require_POST
@transaction.atomic
@owner_required
def toggle_shop_status(request, restaurant_id=None):
    restaurant = get_admin_restaurant(request, restaurant_id)
    
    is_accepting_orders = request.POST.get('is_accepting_orders') == 'true'
    print("is_accepting_orders: ", is_accepting_orders)
    restaurant.is_accepting_orders = is_accepting_orders
    restaurant.save()
    
    return JsonResponse({'success': True})

@admin_required
@require_POST
@transaction.atomic
@owner_required
def update_bot_settings(request, restaurant_id=None):
    restaurant = get_admin_restaurant(request, restaurant_id)
    
    bot_username = request.POST.get('bot_username')
    bot_token = request.POST.get('bot_token')
    owner_telegram_username = request.POST.get('owner_telegram_username')

    if not bot_username:
        return JsonResponse({'error': 'bot_username is required.'}, status=400)

    if not bot_username.startswith('@') or not bot_username.endswith(('_bot', 'Bot')):
        return JsonResponse({'error': 'bot_username must start with @ or end with _bot or Bot'}, status=400)
    
    if not bot_token:
        return JsonResponse({'error': 'bot_token is required.'}, status=400)
    
    if not owner_telegram_username:
        return JsonResponse({'error': 'owner_telegram_username is required.'}, status=400)
    
    
    restaurant.bot_username = bot_username
    restaurant.bot_token = bot_token
    restaurant.owner_telegram_username = owner_telegram_username
    restaurant.save()
    
    # Queue Telegram setup if needed
    if bot_username and bot_token and owner_telegram_username:
        # # Check if groups already exist based on service_mode
        # has_dine_in_group = restaurant.service_mode in ['dine_in', 'both'] and restaurant.kitchen_chat_id
        # has_delivery_group = restaurant.service_mode in ['delivery', 'both'] and restaurant.delivery_chat_id
        

        # if has_dine_in_group or has_delivery_group:
        #     logger.info(f"⏭️ Skipping Telegram setup for {restaurant.name} — groups already exist")
        #     print(f"⏭️ Skipping Telegram setup for {restaurant.name} — groups already exist")

        # else:
        task_data = {
            "restaurant_id": restaurant.rid,
            "restaurant_name": restaurant.name,
            "bot_username": restaurant.bot_username,
            "owner_telegram_id": restaurant.owner_telegram_username,
            "owner_name": restaurant.first_name,
            "service_mode": restaurant.service_mode
        }
        r = redis.Redis.from_url(settings.REDIS_URL)

        # PUSH TO REDIS STREAMS AND Keep ONLY THE last 100 messages
        r.xadd("telegram:setup", task_data, maxlen=100, approximate=True)
        logger.info(f"📦 Telegram setup queued for {restaurant.name}")
    
    return JsonResponse({'success': True})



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

    restaurant = get_admin_restaurant(request, restaurant_id)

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
    restaurant = get_admin_restaurant(request, restaurant_id)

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
    restaurant = get_admin_restaurant(request, restaurant_id)
    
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

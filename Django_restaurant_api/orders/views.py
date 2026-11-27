from datetime import timedelta
import time
from unicodedata import name
from django.utils import timezone
import pytz
from decimal import Decimal, ROUND_HALF_UP
from django.shortcuts import render
import uuid
import requests
from django.shortcuts import redirect

from payments.service import calculate_payment_amounts, generate_transaction_reference, get_vpay_public_key
from restaurants.services import get_coords

from .utils import is_delivery_available
from .authentication import TelegramWhatsappAuthentication
from restaurants.models import RestaurantDeliveryOpeningHours, RestaurantMembership
from .redis_client import redis_client
from userAuths.models import TelegramUser
from rest_framework.generics import (
    CreateAPIView, ListAPIView, RetrieveAPIView, ListCreateAPIView, RetrieveUpdateDestroyAPIView
)
from django.db import OperationalError
from rest_framework.response import Response  # ✅ CORRECT
from .serializers import CartSerializer, CategorySerializer, OrderBatchSerializer, ProductSerializer
from .models import KITCHEN_STATUS_CHOICES, Cart, Category, OrderBatch, OrderBatchItem, Product, Restaurant, CheckoutSession
from rest_framework.permissions import IsAuthenticated , AllowAny
import json
from rest_framework.pagination import LimitOffsetPagination 
from rest_framework.views import APIView
from django.shortcuts import get_object_or_404
from django.core.cache import cache
from django.db.models import OuterRef, Subquery, Sum, Value, F
from django.db.models.functions import Coalesce
from django.http import Http404
from rest_framework import status
from django.db import transaction, IntegrityError
from .tasks import send_order_notifications
from .throttles import TelegramWhatsappScopedThrottle  # import the custom throttle
from .virtual_account import initiate_dynamic_virtual_account
from dateutil import parser
from django.conf import settings
from restaurants.models import DineInOTPSession
import secrets

import logging
logger = logging.getLogger(__name__)


def restaurant_detail(request, restaurant_id):
    platform = request.session.get('platform') or request.GET.get("platform")
    
    user_id = None
    mode = None
    table_number = None
    
    # ✅ Get restaurant FIRST (needed for both platforms)
    restaurant = get_object_or_404(Restaurant.objects.only('max_tables'), rid=restaurant_id)
    
    # =========================================
    # WHATSAPP (session-driven)
    # =========================================
    if platform == "whatsapp":
        
        # 🔥 Ensure session belongs to this restaurant
        if request.session.get('restaurant_id') != restaurant_id:
            request.session.flush()
            return redirect(f"/whatsapp/login/{restaurant_id}/")
        
        user_id = request.session.get('user_id')
        mode = request.session.get('mode')

        
        # 🔥 Must have user_id in session
        if not user_id:
            return redirect(f"/whatsapp/login/{restaurant_id}/")
    
    # =========================================
    # TELEGRAM (init_data / frontend-driven)
    # =========================================
    elif platform == "telegram":
        mode = (request.GET.get("mode") or "").lower()
        table_number = request.GET.get("table") if mode == "dine_in" else None

    context = {
        "mode": mode,
        "platform": platform,
        "restaurant_id": restaurant_id,
        "table_number": table_number,
        "user_id": user_id,
        'max_tables': restaurant.max_tables or 10,  # ✅ Now restaurant always exists!
        'business_type': restaurant.business_type,  # ✅ Now restaurant always exists!
        'fincra_public_key': 'pk_test_NmFlODQ4MzdiNTE0YTIzMjJhNDBjODUwOjoxNDMyNDc=',  # ✅ Pass FINCRA public key to template
    }
    print("context: ", context)

    return render(request, "restaurant/restaurant_detail.html", context)



class CategoryListApiView(ListAPIView):
    serializer_class = CategorySerializer
    permission_classes = [AllowAny]
    pagination_class = None  # No pagination, we want all categories

    def list(self, request, *args, **kwargs):
        session_id = request.headers.get("X-Session-ID")
        restaurant_id = self.kwargs.get("restaurant_id")
        mode = request.GET.get('mode')

        if mode:
            mode = mode.lower()

        if not restaurant_id:
            return Response({"error": "restaurant is missing"}, status=404)

        restaurant = (
            get_object_or_404(
                Restaurant.objects.only('name', 'business_type', 'service_mode', 'image'),
                rid=restaurant_id
            )
        )
        
        business_type = (restaurant.business_type or "").lower()

        # Session validation for restaurant that has dine-in
        if mode == 'dine_in' and business_type == 'restaurant':
            if not session_id:
                return Response({
                    "error": "Session is required for dine-in",
                    "session": False
                }, status=401)
            
            session = DineInOTPSession.objects.filter(
                session_id=session_id,
                restaurant=restaurant,
                status='verified',
            ).only('session_id').first()

            if not session:
                return Response({
                    "error": "Invalid or expired session",
                    "session": False
                    }, status=401)

        categories = Category.objects.filter(restaurant=restaurant)
        serializers = CategorySerializer(categories, many=True)
        print("serialized: ", serializers.data)

        return Response({
            "categories": serializers.data,
            "restaurant_name": restaurant.name,
            "business_type": restaurant.business_type,
            "service_mode": restaurant.service_mode,
            "delivery_fee": restaurant.delivery_fee,

            # Use .url to get the string path instead of the file object
            "restaurant_image": restaurant.image.url if restaurant.image else None        
        }, status=200)

category_list_api_view = CategoryListApiView.as_view()


# OuterRef → used inside a Subquery to refer to a field from the outer/main query.
# Subquery → lets you embed a query inside another query, basically “I want this small query’s result for each row of my main query.”

# Custom pagination for Telegram bot
class TelegramLimitOffsetPagination(LimitOffsetPagination):
    default_limit = 9      # how many items per "page"
    max_limit = 9          # max items the bot can fetch at once


class CategoryProductsApiView(ListAPIView):
    queryset = Product.objects.all()
    serializer_class = ProductSerializer
    permission_classes = [AllowAny]
            
    def list(self, request, *args, **kwargs):
        mode = request.GET.get('mode')
        if mode:
            mode = mode.lower()

        session_id = request.headers.get("X-Session-ID")
        print('session_id: ', session_id)
        restaurant_id = self.kwargs.get("restaurant_id")
        category_id = self.kwargs.get("category_id")

        if not restaurant_id:
            return Response({"error": "Restaurant is missing"}, status=404)

        restaurant = get_object_or_404(Restaurant.objects.only('rid', 'business_type'), rid=restaurant_id)
        business_type = (restaurant.business_type or "").lower()

        # Session validation for dine-in
        if mode == 'dine_in' and business_type == 'restaurant':
            if not session_id:
                return Response({
                    "error": "Session ID required for dine-in",
                    "session": False
                }, status=401)
            
            session = DineInOTPSession.objects.filter(
                session_id=session_id,
                restaurant__rid=restaurant_id,
                status='verified',
            ).only('session_id').first()

            if not session:
                return Response({
                    "error": "Invalid or expired session",
                    "session": False
                }, status=401)

        # ✅ Get all products with BOTH annotations
        all_products = Product.objects.filter(
            restaurant=restaurant
        ).select_related('category').order_by('-date').annotate(
            prep_time_minutes=F('category__prep_time_minutes'),
            prep_days=F('category__prep_day'),
        )

        # Serialize all products
        all_data = ProductSerializer(all_products, many=True).data

        if category_id == "all":
            return Response({
                "category_products": all_data,
                "all": all_data,
            })

        # Filter by category
        category_products = all_products.filter(
            category__cid=category_id
        )
        category_data = ProductSerializer(category_products, many=True).data

        return Response({
            "category_products": category_data,
            "all": all_data
        })
        
    
category_product_api_view = CategoryProductsApiView.as_view()
    

class AddToCartAPIView(APIView): 
    permission_classes = [AllowAny]

    @transaction.atomic
    def post(self, request):
        try:
            print("requests: ", request)
            product_id = int(request.data.get("id"))
            telegram_id = int(request.data.get("telegram_id"))
        except (TypeError, ValueError):

            # ✅ Bad request if ID or quantity is invalid
            return Response(
                {"error": "Invalid product ID or quantity or telegram_id"}, 
                status=status.HTTP_400_BAD_REQUEST
            )
        
        try:
            telegram_user = TelegramUser.objects.get(telegram_id=telegram_id)
        except TelegramUser.DoesNotExist:
            return Response(
                {"detail": "Telegram user does not exist."},
                status=status.HTTP_404_NOT_FOUND
            )

        try:
            # If exactly one row is found → returns it, If zero rows are found → raises Http404
            product = get_object_or_404(Product.objects.only('id', 'title', 'price'), pk=product_id, in_stock=True) # if Product exists but out of stock, Raises 404
        except Http404:
            Cart.objects.filter(product_id=product_id, telegram_user=telegram_user).delete()
            return Response(
                {"error": "Product not found"}, 
                status=status.HTTP_404_NOT_FOUND
            )
        
        # try:
        #     product = Product.objects.get(pk=product_id, in_stock=True)
        # except Product.DoesNotExist:
        #     Cart.objects.filter(product_id=product_id).delete()
        #     return Response(
        #         {"error": "Product no longer available and was removed from your cart."},
        #         status=410  # Gone
        #     )

        
        try:
            # 🚀 Atomic insert or update
            cart_item, created = Cart.objects.select_for_update().get_or_create( # Created: True if newly created, False if already existed
                product=product,
                telegram_user=telegram_user,
                defaults={'quantity': int(1)}, # 👉 defaults only applies when creating, not when fetching.
            )
            if not created: # if cart already exist
                
                # ⚡ Atomic DB-level increment (no race condition)
                Cart.objects.filter(pk=cart_item.pk, telegram_user=telegram_user).update(quantity=F("quantity") + int(1))# 🧠 What is F("quantity")?: "Use the current value of the quantity column."
                cart_item.refresh_from_db(fields=['quantity']) # “Reload the latest quantity from the database into cart_item.quantity.”
                print("already created")
        
        except Exception as e:
            return Response(
                {"error": str(e)},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        # ✅ Success → 201 CREATED if new, 200 OK if updated
        return Response(
            {
                "product_name": cart_item.product.title,
                "quantity": cart_item.quantity,
                'price': product.price,
                "total_price": cart_item.multiply_price(),
                "message": "Added to cart successfully!"
            },
            status = status.HTTP_201_CREATED if created else status.HTTP_200_OK
        )
add_to_cart_view = AddToCartAPIView.as_view()

# Cart.objects.select_related('product') → performs a SQL JOIN between Cart and Product.
# .only("id", "quantity", "price", "product__title") → fetches only these columns from both tables

# SELECT cart.id, cart.quantity, cart.price, product.title
# FROM cart
# JOIN product ON cart.product_id = product.id
# WHERE cart.id = 1;

class DecreaseCartAPIView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        try:
            product_id = int(request.data.get("id"))
            telegram_id = int(request.data.get('telegram_id'))

        except (TypeError, ValueError):
            return Response({"error": "Invalid product ID or telegram_id"}, status=status.HTTP_400_BAD_REQUEST)
        
        try:
            telegram_user = TelegramUser.objects.get(telegram_id=telegram_id)
        except TelegramUser.DoesNotExist:
            return Response(
                {"detail": "Telegram user does not exist."},
                status=status.HTTP_404_NOT_FOUND
            )
        try:
            # Fetches only needed columns → less memory usage
            get_object_or_404(Product.objects.only('id', 'title', 'price'), pk=product_id, in_stock=True)
        except Http404:
            Cart.objects.filter(product_id=product_id, telegram_user=telegram_user).delete()
            return Response(
                {"error": "Product not found"}, 
                status=status.HTTP_404_NOT_FOUND
            )

        # ⚡ Single fast query (JOIN product, fetch only needed fields)
        try:
            cart_item = get_object_or_404(
                Cart.objects.select_related("product").only(
                    "id", "quantity", "product__title", "product__price"
                ),
                telegram_user=telegram_user,
                product_id=product_id,
            )
        except Http404:
            return Response({"error": "Cart item not found"}, status=status.HTTP_200_OK)

        # 🚀 Atomic DB-level decrement
        updated = Cart.objects.filter(pk=cart_item.pk, quantity__gt=0, telegram_user=telegram_user).update(
            quantity=F("quantity") - 1
        )

        if not updated:
            return Response({"message": "Item already zero"}, status=status.HTTP_200_OK)

        # 🔄 Reload only quantity column
        cart_item.refresh_from_db(fields=["quantity"])

        # 🧹 Delete if quantity reached zero
        if cart_item.quantity == 0:
            product_title = cart_item.product.title
            product_price = cart_item.product.price
            cart_item.delete()
            return Response({
                "product_name": product_title,
                "quantity": 0,
                "price": product_price,
                "total_price": 0,
                "message": "Item removed from cart",
            },
            status=status.HTTP_200_OK
        )

        return Response({
            "product_name": cart_item.product.title,
            "quantity": cart_item.quantity,
            "price": cart_item.product.price,
            "total_price": cart_item.multiply_price(),
            "message": "Quantity decreased",

        },
        status=status.HTTP_200_OK
    )
remove_cart_view = DecreaseCartAPIView.as_view()

class CartListApiView(ListAPIView):
    queryset = Cart.objects.all()
    serializer_class = CartSerializer
    permission_classes = [AllowAny]
    pagination_class = None   # ✅ disables pagination for this view


    def get_queryset(self, *args, **kwargs):
        telegram_id = self.kwargs.get('telegram_id')
        
        try:
            telegram_id = int(telegram_id)
        except (TypeError, ValueError):
            raise Http404("Invalid telegram_id")

        telegram_user, created = TelegramUser.objects.get_or_create(
            telegram_id=telegram_id
        )
        cart_data = (
            Cart.objects
            .select_related('product')
            .filter(telegram_user=telegram_user)
            .only(
                'product__id', 
                'quantity', 
                'product__title', 
                'product__price', 
                'product__image'
            )
            .annotate(total_price=F('quantity') * F('product__price'))
        )
        print("cart_data in get_queryset: ", cart_data)
        return cart_data     
cart_list_api_view = CartListApiView.as_view()


import hashlib
import hmac
from urllib.parse import unquote
from django.conf import settings

def verify_telegram_init_data(init_data: str, restaurant_id: str):
    """
    Verifies Telegram Web App init_data according to Telegram docs.
    Returns (is_valid, data_dict).
    """
    try: 
        # Optimized: Only fetches the ID and bot_token from the DB
        restaurant = Restaurant.objects.only('bot_token').get(rid=restaurant_id)
    except Restaurant.DoesNotExist: return Response({"error": "Restaurant not found"}, status=status.HTTP_400_BAD_REQUEST)
    
    parsed_data = {}
    
    # Step 1: Parse key=value pairs
    for item in init_data.split("&"):
        key, value = item.split("=", 1)
        parsed_data[key] = value

    # Step 2: Extract Telegram's hash
    received_hash = parsed_data.pop("hash", None)
    if not received_hash:
        return False, {}

    # Step 3: Build the data_check_string with URL-decoded values
    data_check_string = "\n".join(
        f"{key}={unquote(value)}" for key, value in sorted(parsed_data.items())
    )

    # Step 4: First HMAC (key=WebAppData, message=BOT_TOKEN)
    secret_key = hmac.new(
        key=b"WebAppData",
        msg=restaurant.get_bot_token().encode(),
        digestmod=hashlib.sha256
    ).digest()

    # Step 5: Second HMAC (key=secret_key, message=data_check_string)
    calculated_hash = hmac.new(
        secret_key,
        data_check_string.encode(),
        hashlib.sha256
    ).hexdigest()

    # print("Received hash:", received_hash)
    # print("Calculated hash:", calculated_hash)
    # print("Data check string:", repr(data_check_string))
    # print("Secret key (hex):", secret_key.hex())

    # Step 6: Return validation result
    return calculated_hash == received_hash, {
        key: unquote(value) for key, value in parsed_data.items()
    }

class OrderPreviewAPIView(APIView):
    permission_classes = [AllowAny]

    def post(self, request, *args, **kwargs):

        try:
            cart_items = request.data.get('cart_items')
            restaurant_id = str(self.kwargs.get("restaurant_id"))
            delivery_info = request.data.get("delivery_info")   # ← NEW for delivery
        except (TypeError, ValueError):
            return Response({"error": "Invalid cart_items ID or resturant ID"}, status=status.HTTP_400_BAD_REQUEST)

        # 1️⃣ Validate cart isn't empty
        if not cart_items:
            return Response({
                "success": False,
                "message": "Cart is empty",
                "empty_cart": True,
            }, status=status.HTTP_400_BAD_REQUEST)
        
        city = delivery_info.get("lga")
        state = delivery_info.get("state")
        phone = delivery_info.get("phone")
        first_name = delivery_info.get("firstName")
        last_name = delivery_info.get("lastName")
        address = delivery_info.get("address")

        if not all([city, state, phone, first_name, last_name, address]):
            return Response({
                "success": False,
                "message": "Missing delivery information. Please provide city, state, phone, line1, first name, and last name.",
                "missing_delivery_info": True,
            }, status=status.HTTP_400_BAD_REQUEST)
        
        if phone and (len(phone) != 10 or not phone.isdigit() or phone.startswith('0') or phone.startswith('+')):
            return Response({
                "success": False,
                "message": "Invalid phone number. Please enter a valid 10-digit phone number without leading zeros.",
                "invalid_phone": True,
            }, status=status.HTTP_400_BAD_REQUEST)

        # Validate cart items structure
        for item in cart_items:
            if not item.get('pid') or not item.get('quantity'):
                return Response({"error": "Invalid cart item: missing pid or quantity"}, status=status.HTTP_400_BAD_REQUEST)
            if int(item.get('quantity', 0)) <= 0:
                return Response({"error": f"Invalid quantity for product {item.get('pid')}"}, status=status.HTTP_400_BAD_REQUEST)
    
        
        # Extract all cart pid's
        product_pids = [item.get("pid") for item in cart_items]
        
        # Get the restaurant
        restaurant = get_object_or_404(Restaurant, rid=restaurant_id)
        business_type = (restaurant.business_type or "").lower()
        
        # check delivery availability for restaurants only
        if business_type == "restaurant":
            is_available, message = is_delivery_available(restaurant)
            if not is_available:
                return Response({
                    "success": False,
                    "message": message,
                    "delivery_unavailable": True
                }, status=status.HTTP_400_BAD_REQUEST)

        try:
            # Get all instock products for the particular restaurant and the selected products in the cart
            all_restaurant_products = restaurant.restaurant_products.filter(
                pid__in=product_pids,
            ).select_related('category').only("price", "pid", "title", "in_stock", "category")
        
            valid_products = [item for item in all_restaurant_products if item.in_stock]
            invalid_products = [item for item in all_restaurant_products if not item.in_stock]

            # ✅ Only populate if there are invalid products
            if invalid_products:
                removed_items = [item.title for item in invalid_products]
                removed_pids = [item.pid for item in invalid_products]

                # ✅ Now safe to check (will be False if no invalid products)
                if removed_items:
                    return Response({
                        "success": False,
                        "out_of_stock": True,
                        "message": "Some items were out of stock and removed from your cart",
                        "removed_items": removed_items,
                        'product_ids': removed_pids
                    }, status=status.HTTP_200_OK)

            # {5: <Product object 5>, 8: <Product object 8>, 12: <Product object 12>}
            product_map = { p.pid: p for p in valid_products }
            print("product_map: ", product_map)

            if not product_map:
                return Response({
                    "success": False,
                    "out_of_stock": True,
                    "message": "All selected products are unavailable",
                    "product_ids": product_pids,
                }, status=status.HTTP_200_OK)
                
            # 3️⃣ Rebuild cart_items safely from DB truth
            safe_items = [ item for item in cart_items if item.get('pid') in product_map ]
            print("safe_items: ", safe_items)

            prep_times = []
            prep_days = []
            total_price = Decimal('0.00')

            for item in safe_items:
                product = product_map.get(item.get('pid'))
                qty = max(1, int(item.get("quantity", 1)))
                price = product.price
                
                item_total = qty * price          # ← per-item subtotal
                total_price += item_total         # ← running total (for your own use)

                # Restaurant / Vendor prep time logic
                if product.category.prep_time_minutes:
                    prep_times.append(product.category.prep_time_minutes)
                    continue
                
                elif product.category.prep_day:
                    prep_days.append(product.category.prep_day)

            if restaurant.business_type == 'restaurant' or restaurant.vendor_type == 'cooked_food':
                print("cooked food logged!!!!!")
                success, msg, coords = get_coords(lga=city, state=state)  # Test the geocoding function with the provided delivery info
                if not success:
                    return Response({
                        "success": False,
                        "message": f"Geocoding failed pick a proper address",
                        "geocoding_failed": True
                    }, status=status.HTTP_400_BAD_REQUEST)
                
                customer_lat = coords.get("lat")
                customer_lng = coords.get("lng")

                restaurant_lat = restaurant.latitude
                restaurant_lng = restaurant.longitude

                distance = haversine(restaurant_lat, restaurant_lng, customer_lat, customer_lng)
                print(f"Calculated distance: {distance} km")
                business_type = (restaurant.business_type or "").lower()
                
                if business_type == 'restaurant' and distance > restaurant.max_delivery_radius_km:
                    return Response({
                        "success": False,
                        "message": f"Sorry, we only deliver within {restaurant.max_delivery_radius_km}km. Your location is {distance:.1f}km away."
                    }, status=status.HTTP_400_BAD_REQUEST)

            
            amounts = calculate_payment_amounts(total_price, 'delivery', restaurant)
            print("preview amount: ", amounts)

            # 8️⃣ Ensure delivery_fee is Decimal
            delivery_fee = Decimal(str(restaurant.delivery_fee)) if restaurant.delivery_fee else Decimal('0.00')

            # 🔟 Calculate max prep time
            max_prep_time = max(prep_times) if prep_times else restaurant.average_preparation_time
            
            max_prep_days = max(prep_days) if prep_days else 0
            
            prep_days_display = None
            
            if max_prep_days == 0:
                prep_days_display = "Same day"
            elif max_prep_days == 1:
                prep_days_display = "1 day"
            elif max_prep_days > 1:
                prep_days_display = f"{max_prep_days} days"
            
            print("success")
            data = {
                "success": True,
                "delivery_fee": delivery_fee,
                "vat": amounts['vat'],

                "subtotal": total_price,
                "transfer_total": amounts['transfer_total'],
                "fee_total": math.ceil((amounts['transfer_total'] - total_price) - delivery_fee), 

                # Restaurant Fields
                "prep_time_minutes": max_prep_time,
                "prep_time_display": f"{max_prep_time} min",

                # Vendor Fields
                "prep_days": max_prep_days,
                "prep_days_display": prep_days_display
            }
            print("preview data: ", data)
            return Response(data, status=status.HTTP_200_OK)

        except Exception as e:
            logger.exception(f"Unexpected error in order preview: {e}")
            return Response(
                {"message": "Internal server error."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

preview_order_api_view = OrderPreviewAPIView.as_view()


import math

def haversine(lat1, lng1, lat2, lng2):
    """Return distance in kilometers between two coordinates."""
    R = 6371
    print("haversine: ", lat1, lng1, lat2, lng2)
    dlat = math.radians(lat2 - lat1)
    dlng = math.radians(lng2 - lng1)
    a = (math.sin(dlat / 2) ** 2 +
         math.cos(math.radians(lat1)) *
         math.cos(math.radians(lat2)) *
         math.sin(dlng / 2) ** 2)
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    return R * c

class OrderBatchListCreateAPIView(APIView):
    throttle_scope = "send_kitchen"            # Tells DRF which limit to use
    throttle_classes = [TelegramWhatsappScopedThrottle]  # Use our custom Telegram ID throttle
    authentication_classes = [TelegramWhatsappAuthentication]  # Custom auth to verify Telegram init_data
    permission_classes = [AllowAny]

    @transaction.atomic
    def post(self, request, *args, **kwargs):
        """
        Idempotent order creation.
        Same idempotency_key = same order forever.
        
        Create a new order batch along with OrderBatchItems.
        Uses transaction.atomic to ensure all-or-nothing behavior.
        """
        try:
            restaurant_id = self.kwargs.get("restaurant_id")
            cart_items = request.data.get('cart_items')
            idempotency_key = str(request.data.get('idempotency_key'))
            service_mode = str(request.data.get("mode") or "").lower()
            table_number = str(request.data.get("table_number")) if service_mode == "dine_in" else None
            delivery_info = request.data.get("delivery_info")   # ← NEW for delivery            
            platform = (request.data.get('platform') or "").lower()
            payment_method = (request.data.get("payment_method") or "").lower()

        except (TypeError, ValueError) as e:
            return Response({"error": f"Invalid data: {str(e)}"}, status=status.HTTP_400_BAD_REQUEST)
            
        if not cart_items: return Response({"message": "Cart is empty"}, status=status.HTTP_400_BAD_REQUEST)
        if not idempotency_key: return Response({"error": "Missing idempotency key"}, status=status.HTTP_400_BAD_REQUEST)
                    
        if service_mode == "delivery" and delivery_info is None: return Response({"message": "Missing Delivery information for a delivery order"})

        # Validate cart items structure
        for item in cart_items:
            if not item.get('pid') or not item.get('quantity'):
                return Response({"error": "Invalid cart item: missing pid or quantity"}, status=status.HTTP_400_BAD_REQUEST)
            if int(item.get('quantity', 0)) <= 0:
                return Response({"error": f"Invalid quantity for product {item.get('pid')}"}, status=status.HTTP_400_BAD_REQUEST)
    
        restaurant = get_object_or_404(Restaurant, rid=restaurant_id)
        business_type = (restaurant.business_type or "").lower()

        if business_type == 'restaurant' and service_mode == 'dine_in':            
            if not table_number: return Response({"message": "Missing table number for dine-in order"}, status=status.HTTP_400_BAD_REQUEST)
            payment_method = None
        else:
            if payment_method not in ['card', 'transfer']:
                return Response({'success': False, 'message': 'Invalid parameters'}, status=400)
        
        # Fast fail - restaurant accepting orders?
        if not restaurant.is_accepting_orders or not restaurant.is_bot_active:
            return Response({"message": "Restaurant is not accepting orders at the moment"}, status=status.HTTP_400_BAD_REQUEST)

        delivery_fee = None

        # 🔥 ADD THIS BLOCK 🔥 Check delivery hours (ONLY for delivery mode)
        if service_mode == 'delivery':
            delivery_fee = Decimal(str(restaurant.delivery_fee)) if restaurant.delivery_fee else Decimal('0.00')
            is_available, message = is_delivery_available(restaurant)
            if not is_available:
                return Response({
                    "error": "no delivery today",
                    "message": message,
                    "delivery_unavailable": True,
                    "code": "DELIVERY_NOT_AVAILABLE"
                }, status=status.HTTP_400_BAD_REQUEST)

        user = None
        # 2️⃣ Get telegram User
        if platform.lower() == 'telegram':
            user = get_object_or_404(TelegramUser, telegram_id=request.user) # request.user is set by TelegramAuthentication to be the telegram_id

        if platform.lower() == 'whatsapp':
            user = get_object_or_404(TelegramUser, whatsapp_id=request.user) # request.user is set by TelegramAuthentication to be the whatsapp_id

        membership_exists = RestaurantMembership.objects.filter(
            customer_user=user,
            restaurant=restaurant
        ).exists()

        if not membership_exists:
            return Response(
                {"message": "User not linked to this restaurant"},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        # 🔒 Lock existing order if already created
        existing_batch = (
            OrderBatch.objects
            .select_for_update()
            .filter(telegram_user=user, idempotency_key=idempotency_key, restaurant=restaurant)
            .first()
        )

        if existing_batch:
            serializer = OrderBatchSerializer(existing_batch)
            existing_data = {
                "message": "order batch created successfully",
                "data": serializer.data,
                "success": True,
            }
            return Response(existing_data, status=status.HTTP_201_CREATED)

        product_pids = [item.get("pid") for item in cart_items]
        print("product_pids: ", product_pids)

        try:
            all_restaurant_products = restaurant.restaurant_products.filter(
                pid__in=product_pids,
            ).select_for_update(nowait=True).only("price", "pid", "title", "in_stock")

            valid_products = [item for item in all_restaurant_products if item.in_stock]
            invalid_items = [item for item in all_restaurant_products if not item.in_stock]            

            # ✅ Initialize variables with default values
            removed_items = []
            removed_pids = []
            
            if invalid_items:
                removed_items = [item.title for item in invalid_items]
                removed_pids = [item.pid for item in invalid_items]

                if removed_items:
                    return Response({
                        "success": False,
                        "out_of_stock": True,
                        "message": "Some items were out of stock and removed from your cart",
                        "removed_items": removed_items,
                        'product_ids': removed_pids
                    }, status=status.HTTP_200_OK)
            
            # {5: <Product object 5>, 8: <Product object 8>, 12: <Product object 12>}
            product_map = { p.pid: p for p in valid_products}
            print("product_map: ", product_map)

            if not product_map:
                return Response({
                    "success": False,
                    "out_of_stock": True,
                    "message": "All selected products are unavailable",
                    "product_ids": product_pids,
                }, status=status.HTTP_200_OK)
            
            # 3️⃣ Rebuild cart_items safely from DB truth
            safe_items = [item for item in cart_items if item.get('pid') in product_map]
            print("safe_items: ", safe_items)

            # 4️⃣ Calculate total price from DB prices
            total_price = Decimal('0.00')
            for item in safe_items:
                product = product_map.get(item.get('pid'))
                qty = max(1, int(item.get("quantity", 1)))
                total_price += product.price * qty
            
            amounts = calculate_payment_amounts(total_price, service_mode, restaurant)
            print("full amounts: ", amounts)
            print("total_price_123: ", total_price)

            session, final_amount, error_message = self.create_order_session(
                dine_session=request.dine_session if hasattr(request, 'dine_session') else None,
                restaurant=restaurant,
                user=user,
                service_mode=service_mode, 
                delivery_info=delivery_info,
                platform=platform,
                payment_method=payment_method,
                delivery_fee=delivery_fee ,
                amounts=amounts,
                business_type=business_type
            )

            # ✅ FIX: Check error_message directly
            if error_message:
                print("payment in process BRO")
                return Response({"blocked": True, "error": error_message}, status=200)
            
            
            # 👇 KEEP THIS: Delete the old batch so the sum is always accurate
            if service_mode == 'delivery':
                OrderBatch.objects.filter(checkout_session=session).delete()

            # CheckoutSession (ses8F21)
                # ├── OrderBatch A91X2
                # ├── OrderBatch B72JK
                # └── OrderBatch K91PQ
            # 5️⃣ 🔥 Idempotent create
            order_batch = OrderBatch.objects.create(
                checkout_session=session,
                restaurant=restaurant,
                removed_cart_items=removed_items,
                idempotency_key=idempotency_key,
                telegram_user=user,
                total_price=total_price,
                status='pending', # kitchen status
                payment_status='unpaid',  # payment workflow,
                platform=platform,
                dine_in_table_number=None if business_type == 'hotel' else table_number
            )

            # 6️⃣ Create OrderBatchItems
            batch_items = [
                OrderBatchItem(
                    batch=order_batch,
                    product=product_map.get(item.get('pid')),
                    quantity=max(1, int(item.get("quantity", 1))),
                    price=product_map[item.get("pid")].price  # price per item
                )
                for item in safe_items
            ]
            OrderBatchItem.objects.bulk_create(batch_items, batch_size=100)

            if business_type == 'restaurant' and service_mode == 'dine_in':
                
                # Send notification
                send_order_notifications.delay(restaurant.rid, order_batch.bid, order_batch.telegram_user.telegram_id)
                
                # Store session_id in Redis for PTB to retrieve
                import redis
                redis_client = redis.Redis.from_url(settings.REDIS_URL)

                if platform == 'telegram':
                    redis_key = f"telegram_dine_user_session:{restaurant.rid}:{user.telegram_id}"
                elif platform == 'whatsapp':
                    redis_key = f"whatsapp_dine_user_session:{restaurant.rid}:{user.whatsapp_id}"
                                
                data = json.dumps({
                    "session_id": session.session_id,
                    "restaurant_id": restaurant.rid,
                    "platform": platform,

                })

                # ✅ Store with expiry (24 hours)
                redis_client.setex(redis_key, 86400, data)  # 86400 seconds = 24 hours
                print(f"✅ Stored session {session.session_id} in Redis for user {user.telegram_id or user.whatsapp_id}")
            
                data = {
                    "success": True,
                    "message": "Order batch created successfully",
                    "batch_id": order_batch.bid,
                    "removed_items": removed_items
                }
                
                return Response(data, status=status.HTTP_201_CREATED)

            else:
                # Delivery or Hotel
                data = {
                    "success": True,
                    "message": "Order batch created successfully",
                    "session_id": session.session_id,
                    "removed_items": removed_items,
                    "final_amount": final_amount,
                }
                
                return Response(data, status=status.HTTP_201_CREATED)
        except IntegrityError as e:
            
            # Race condition: someone else already created it
            batch = get_object_or_404(OrderBatch, telegram_user=user, idempotency_key=idempotency_key, restaurant=restaurant)
            serializer = OrderBatchSerializer(batch)
            return Response(serializer.data, status=status.HTTP_200_OK)

        except OperationalError:
            
            # Lock couldn't be acquired - another order in progress
            return Response({
                "message": "Another order is being processed. Please wait 2 seconds and try again.",
                "retry_after": 2,
                "code": "LOCK_CONFLICT"
            }, status=status.HTTP_409_CONFLICT)
        
        except Exception as e:
            logger.exception(f"Unexpected error creating order batch for user {user.id}: {e}")
            return Response(
                {"message": "Internal server error."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

    # 3. In your order creation logic
    def create_order_session(
            self, restaurant, user, service_mode, platform, payment_method,
            amounts, business_type, dine_session=None,
            delivery_info=None, delivery_fee=None
        ):

        final_amount = Decimal('0.00')
        charges = Decimal('0.00')
        
        if payment_method == "transfer":
            final_amount = amounts['transfer_total']
            charges = amounts['transfer_fee']
        elif payment_method == "card": 
            final_amount = amounts["card_total"]
            charges = amounts['card_fee']
                
        # 🔥 NEW: Handle sessions based on service_mode
        if service_mode == 'delivery':

            # 1. Look for existing active delivery session
            session = CheckoutSession.objects.filter(
                restaurant=restaurant,
                telegram_user=user,
                service_mode='delivery',
                is_active=True,
                payment_status='unpaid', 
                platform=platform,
            ).order_by('-date_created').first()

            first_name = delivery_info.get('firstName', '')
            last_name = delivery_info.get('lastName', '')
            full_name = f"{first_name} {last_name}".strip()

            if not session:
                # 2. Create a fresh session if none exists
                session = CheckoutSession.objects.create(
                    restaurant=restaurant,
                    telegram_user=user,
                    service_mode='delivery',
                    is_active=True,
                    payment_status='unpaid',
                    platform=platform,
                    delivery_fee=delivery_fee,
                    delivery_full_name=full_name,
                    delivery_phone=delivery_info.get('phone'),
                    delivery_address=delivery_info.get('address'),
                    delivery_landmark=delivery_info.get('landmark', ''),
                    delivery_instructions=delivery_info.get('specialInstructions', '')
                )
            else:
                # 3. Update the existing session with new delivery info and totals
                session.delivery_fee = delivery_fee
                session.delivery_full_name = full_name
                session.delivery_phone = delivery_info.get('phone')
                session.delivery_address = delivery_info.get('address')
                session.delivery_landmark = delivery_info.get('landmark', '')
                session.delivery_instructions = delivery_info.get('specialInstructions', '')
                session.save()





        else:  # DINE_IN MODE (Restaurant or Hotel)
                
            # Restaurant dine-in: Reuse active session (postpay, multiple orders)
            session = CheckoutSession.objects.filter(
                restaurant=restaurant,
                dine_session=dine_session,              # ✅ CHANGE: Use table session
                service_mode='dine_in',
                is_active=True,
                payment_status='unpaid',
            ).order_by('-date_created').first()

            if session and session.payment_in_progress:
                return session, final_amount, "Payment in progress. Complete payment first."

            if not session:
                session = CheckoutSession.objects.create(
                    restaurant=restaurant,
                    telegram_user=user,
                    service_mode='dine_in',
                    is_active=True,
                    payment_status='unpaid',
                    platform=platform,
                    transaction_type=payment_method,
                    dine_session=dine_session
                )

        return session, final_amount, None
    

def save_session_with_unique_reference(session, max_retries=3):
    """Save session with retry on transaction_reference collision."""
    
    for attempt in range(max_retries):
        try:
            session.transaction_reference = generate_transaction_reference(session.session_id)
            session.save(update_fields=['transaction_reference'])
            return session
        except IntegrityError:
            if attempt == max_retries - 1:
                raise
            # Generate a new reference and retry
            continue
    return session

orderbatch_list_create_view =  OrderBatchListCreateAPIView.as_view()






from django.db.models import Q
from rest_framework.views import APIView
from rest_framework.response import Response
from django.shortcuts import get_object_or_404

class CheckPaymentSessionAPIView(APIView):

    def post(self, request):
        user_id = request.data.get("user_id")
        restaurant_id = request.data.get("restaurant_id")
        platform = (request.data.get("platform") or "").lower()
        print("request data checkpayment: ", request.data)

        restaurant = get_object_or_404(Restaurant, rid=restaurant_id)

        user = None
        if platform == 'telegram':
            user = TelegramUser.objects.get(telegram_id=user_id)
        elif platform == 'whatsapp':
            user = TelegramUser.objects.get(whatsapp_id=user_id)

        membership_exists = RestaurantMembership.objects.filter(
            customer_user=user,
            restaurant=restaurant
        ).exists()
        
        if not membership_exists:
            return Response({"error": "User not linked to this restaurant"}, status=404)

        # Check if the user is the host OR an accepted participant
        active_payment = CheckoutSession.objects.filter(
            Q(dine_session__user=user) | 
            Q(dine_session__participants__user=user, dine_session__participants__status='accepted'),
            restaurant=restaurant,
            is_active=True,
            service_mode='dine_in',
            payment_in_progress=True
        ).select_related('dine_session').first()
        print("active_payment: ", active_payment)

        # 👇 SAFE RETURN: Check if active_payment exists before accessing fields
        if active_payment:
            return Response({
                "has_active_payment": True,
                "session_id": active_payment.dine_session.session_id,
                "table_number": active_payment.dine_session.table_number # Get table number from the OTP session
            })
        
        return Response({
            "has_active_payment": False,
            "session_id": None,
            "table_number": None
        })

check_payment_session_api_view = CheckPaymentSessionAPIView.as_view()


class UpdateBatchStatusAPIView(APIView):
    permission_classes = [AllowAny]

    def patch(self, request, *args, **kwargs):
        batch_id = str(request.data.get("batch_id", ""))
        new_status = str(request.data.get("status", ""))
        rid = str(request.data.get("restaurant_id", ""))
        print("rid baby: ", rid)
        print("batch_id baby: ", batch_id)

        # ✅ Basic validation
        if not batch_id or not new_status or not rid:
            return Response({"error": "restaurant_id, batch_id and status are required"}, status=status.HTTP_400_BAD_REQUEST)

        if new_status not in dict(KITCHEN_STATUS_CHOICES):
            return Response({"error": "Invalid status value"}, status=status.HTTP_400_BAD_REQUEST)

        # ✅ Lock the row to avoid race conditions
        with transaction.atomic():
            try:
                order = OrderBatch.objects.get(bid=batch_id, restaurant__rid=rid)
            except OrderBatch.DoesNotExist:
                return Response({"error": "Batch not found"}, status=status.HTTP_404_NOT_FOUND)
            
            print("order baby: ", order)
            
            # 🔹 Handle network retry / repeated clicks safely first
            if new_status == "processing" and order.status == "processing":
                return Response({
                    "batch_id": order.bid,
                    "status": order.status,
                    "message": f"Duplicate processing update ignored for {order.bid}"
                }, status=status.HTTP_200_OK)

            # 🔹 Handle duplicate Celery sends next
            if new_status == "processing" and order.status != "pending":
                # Log duplicate click for audit
                logger.warning(f"Duplicate processing attempt for batch {batch_id} (current status: {order.status})")

                # Optional: store last click in Redis
                redis_client.set(f"batch:{batch_id}:duplicate_click", 1, ex=60)  # expires in 60 sec

                # Return 409 Conflict instead of 400
                return Response(
                    {"error": f"Cannot move from {order.status} to {new_status}"},
                    status=status.HTTP_409_CONFLICT
                )

            # ✅ Safe status update
            order.status = new_status
            order.save(update_fields=["status"])

        logger.info(f"Batch {batch_id} updated successfully to {new_status}")

        return Response({
            "batch_id": order.bid,
            "status": order.status,
            "message": f"Order status updated to {new_status}"
        })

update_batch_status_api_view = UpdateBatchStatusAPIView.as_view()


class OrderBatchesListView(APIView):

    def get(self, request, *args, **kwargs):

        session_id = kwargs.get('session_id', None)
        restaurant_id = kwargs.get('restaurant_id', None)

        # 🔐 INTERNAL SECURITY
        api_key = request.headers.get("X-INTERNAL-API-KEY")
        if api_key != settings.INTERNAL_API_KEY:
            return Response({"error": "unauthorized"}, status=403)

        # 1. Get restaurant
        restaurant = get_object_or_404(Restaurant, rid=restaurant_id)

        # 2. Get session from database
        session = (
            CheckoutSession.objects
            .select_related('restaurant', 'telegram_user', 'dine_session', 'dine_session__user')
            .filter(
                session_id=session_id,
                payment_status='unpaid',
                restaurant=restaurant,
                is_active=True,
                service_mode='dine_in',
            )
            .prefetch_related(
                'session_batches__items__product',
                'session_batches__telegram_user',
                'dine_session__participants__user',
            )
            .order_by('-date_created')
            .first()
        )

        if not session:
            return Response({
                "found": False,
                "error": "Session not found",
                "message": "You have no active session, please order some items.",
            }, status=404)

        # ✅ Dine session context
        dine_session = session.dine_session
        host = dine_session.user if dine_session else None

        participants = (
            dine_session.participants.filter(status='accepted').select_related('user')
            if dine_session else []
        )
        participant_count = participants.count() if dine_session else 0

        # ✅ Declined participants with orders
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
                        'user_id': p.user.id,
                        'first_name': p.user.first_name or p.user.username or 'Guest',
                        'username': p.user.username,
                        'resolved_at': p.resolved_at.isoformat() if p.resolved_at else None,
                        'total': float(total),
                    })

        # ✅ Subtotal & totals
        subtotal = (
            session.session_batches
            .aggregate(t=Sum('total_price'))['t'] or 0
        )

        # ✅ Batches (flat list — grouped by user via regroup on frontend)
        batches = []
        for batch in session.session_batches.all():
            items = [
                {
                    'product_id': item.product.pid,
                    'product_title': item.product.title,
                    'price': float(item.price),
                    'quantity': item.quantity,
                    'multiply_price': float(item.price * item.quantity),
                }
                for item in batch.items.all()
            ]
            batches.append({
                'bid': batch.bid,
                'user_first_name': (
                    batch.telegram_user.first_name
                    or batch.telegram_user.username
                    or 'Guest'
                ) if batch.telegram_user else 'Guest',
                'user_username': batch.telegram_user.username if batch.telegram_user else None,
                'is_host': batch.telegram_user == host if batch.telegram_user else False,
                'items': items,
                'item_count': len(items),
                'total_price': float(batch.total_price),
            })

        items_count = sum(b['item_count'] for b in batches)

        return Response({
            "found": True,

            # Dine session info
            "dine_session": {
                "table_number": dine_session.table_number if dine_session else None,
                "session_id": dine_session.session_id if dine_session else None,
                "waiter_username": dine_session.waiter_username if dine_session else None,
                "waiter_telegram_id": dine_session.waiter_telegram_id if dine_session else None,
            } if dine_session else None,

            # Host
            "host": {
                # "user_id": host.id,
                "first_name": host.first_name or host.username or 'Host',
                "username": host.username,
            } if host else None,

            # accepted Participants
            "participants": [
                {
                    # "user_id": p.user.id,
                    "first_name": p.user.first_name or p.user.username or 'Guest',
                    "username": p.user.username,
                    "resolved_at": p.resolved_at.isoformat() if p.resolved_at else None,
                }
                for p in participants
            ],
            "participant_count": participant_count,

            # Declined users with orders
            "declined_participants": declined_participants,

            # Orders
            "batches": batches,
            "items_count": items_count,

            # Bill totals
            "subtotal": float(subtotal),
            "message": "Session loaded successfully.",
        }, status=200)


batch_list_api_view = OrderBatchesListView.as_view()



# Break it into layers:

# Layer 1: Your restaurant ordering + batching system (already done).

# Layer 2: Payment collection via DVAs (Squad/GTCO integration).

# Layer 3: Settlement to restaurants (your ledger + payouts).

# Test each layer in isolation

# Use sandbox for DVAs → simulate payments → check webhooks.

# Once that works, only then connect to your live merchant account.

# Think like a ledger

# All incoming money = tracked per order.

# Settlement = calculated from ledger → transfer.

# That way, you always know who’s owed what.


# How disbursement to restaurants works

# Since the restaurants are using your bot as a service, your bot controls the backend tracking of orders and payments.

# You can implement your own payout logic, for example:

# At the end of the day / week / month, calculate how much money each restaurant is owed based on their orders.

# Initiate transfers from your GTB merchant account to each restaurant’s individual account (could be GTB or any other bank).

# Optionally, keep a ledger or “settlement table” in your database for transparency, showing:

# | Restaurant | Amount Received | Amount Paid | Pending Balance |
# | ---------- | --------------- | ----------- | --------------- |
# | A          | 50,000          | 50,000      | 0               |
# | B          | 35,000          | 35,000      | 0               |



# 08068856286
# grievance.office@xiaomi.com
# 0816 472 0993: anita






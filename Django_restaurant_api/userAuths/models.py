from django.db import models
from django.contrib.auth.models import AbstractBaseUser, BaseUserManager, PermissionsMixin
from django.utils import timezone
from datetime import timedelta
import secrets
from orders.redis_client import redis_client


class UserAccountManager(BaseUserManager):
    def create_user(self, email, password=None, **extra_fields):
        if not email:
            raise ValueError("The Email field must be set")

        email = self.normalize_email(email)
        user = self.model(email=email, **extra_fields)
        user.set_password(password)
        user.save(using=self._db)
        return user

    def create_superuser(self, email, password=None, **extra_fields):
        extra_fields.setdefault("is_staff", True)
        extra_fields.setdefault("is_superuser", True)
        extra_fields.setdefault("is_active", True)

        if extra_fields.get("is_staff") is not True:
            raise ValueError("Superuser must have is_staff=True.")
        if extra_fields.get("is_superuser") is not True:
            raise ValueError("Superuser must have is_superuser=True.")

        return self.create_user(email, password, **extra_fields)


class AdminUser(AbstractBaseUser, PermissionsMixin):
    # ❌ REMOVED: restaurant = models.ForeignKey(...) - Let RestaurantMembership handle this.

    email = models.EmailField(max_length=200, unique=True, null=True, blank=True)

    # Indicates whether this user can log into the Django admin site.
    is_staff = models.BooleanField(default=True)
    is_active = models.BooleanField(default=True)
    is_superuser = models.BooleanField(default=False)
    date_created = models.DateTimeField(auto_now_add=True)
    last_login = models.DateTimeField(blank=True, null=True)

    # ==========================================
    # ✅ NEW: TELEGRAM LOGIN FIELDS
    # ==========================================
    telegram_id = models.BigIntegerField(
        unique=True, 
        null=True, 
        blank=True, 
        db_index=True,
        help_text="Telegram User ID for Managers"
    )
    first_name = models.CharField(max_length=100, blank=True, null=True)
    last_name = models.CharField(max_length=100, blank=True, null=True)
    username = models.CharField(max_length=100, blank=True, null=True)
    photo_url = models.URLField(
        max_length=500, 
        null=True, 
        blank=True,
        help_text="Profile picture from Telegram"
    )
    auth_date = models.DateTimeField(
        null=True, 
        blank=True,
        help_text="Last time the user logged in via Telegram"
    )

    objects = UserAccountManager()

    USERNAME_FIELD = 'email'

    def get_full_name(self):

        # If it's a Telegram manager, use their Telegram name
        if self.telegram_id and self.first_name:
            return f"{self.first_name} {self.last_name or ''}".strip()

        # owner Email address
        return f"{self.email}"
    
    def __str__(self):
        if self.telegram_id:
            return f"{self.first_name}"
        return self.email


import uuid
from django.utils import timezone
from datetime import timedelta

class InviteStaff(models.Model):
    restaurant = models.ForeignKey("restaurants.Restaurant", on_delete=models.CASCADE, db_index=True)
    token = models.CharField(max_length=64, unique=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    expires_at = models.DateTimeField()
    
    def save(self, *args, **kwargs):
        if not self.token:
            self.token = str(uuid.uuid4())
        if not self.expires_at:
            self.expires_at = timezone.now() + timedelta(hours=24) # 24 hours
        super().save(*args, **kwargs)

    def is_valid(self):
        return timezone.now() < self.expires_at


      
class TelegramUser(models.Model):
    
    # Telegram fields
    telegram_id = models.BigIntegerField(unique=True, null=True, blank=True, db_index=True)

    # WhatsApp fields
    whatsapp_id = models.CharField(max_length=100, unique=True, null=True, blank=True, db_index=True)
    phone_number = models.CharField(max_length=20, null=True, blank=True)
    
    # Common fields
    first_name = models.CharField(max_length=100, blank=True)
    username = models.CharField(max_length=100, blank=True)
    is_active = models.BooleanField(default=True)
    
    date_created = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        if self.telegram_id:
            return str(self.telegram_id)
        return self.whatsapp_id or str(self.id)
    
    class Meta:
        indexes = [
            models.Index(fields=["telegram_id"]),
            models.Index(fields=["whatsapp_id"]),
            models.Index(fields=["phone_number"]),
        ]


# ============================================
# WHATSAPP TOKEN MODEL
# ============================================
class AuthToken(models.Model):
    PLATFORM_CHOICES = (
        ("whatsapp", "WhatsApp"),
        ("telegram", "Telegram"),
    )

    token = models.CharField(max_length=120, unique=True, db_index=True)
    user_id = models.CharField(max_length=100, db_index=True)
    platform = models.CharField(max_length=20, choices=PLATFORM_CHOICES)
    restaurant = models.ForeignKey("restaurants.Restaurant", on_delete=models.CASCADE, db_index=True)
    expires_at = models.DateTimeField(db_index=True)
    is_used = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    mode = models.CharField(max_length=20, null=True, blank=True)

    def is_valid(self):
        from django.utils import timezone
        return (not self.is_used) and self.expires_at > timezone.now()

    def use(self):
        self.is_used = True
        self.save(update_fields=['is_used'])

    @staticmethod
    def generate(user_id, platform, restaurant, mode=None):
        import secrets
        from django.utils import timezone
        from datetime import timedelta
        
        # ✅ REMOVED Redis storage here - keep only DB
        return AuthToken.objects.create(
            token=secrets.token_urlsafe(32),
            user_id=user_id,
            platform=platform,
            restaurant=restaurant,
            mode=mode,
            is_used=False,
            expires_at=timezone.now() + timedelta(minutes=5),
        )



# | Field          | True → Meaning            | False → Meaning                     |
# | -------------- | ------------------------- | ----------------------------------- |
# | `is_staff`     | Can log into Django admin | Cannot log in admin                 |
# | `is_superuser` | Has full permissions      | Permissions limited by groups/roles |
# | `is_active`    | Account is active         | Cannot log in (soft delete)         |





# Ahhh I see exactly where the confusion is coming from 😅 — this is super common when mixing **Django’s auth system** with **custom user models like your TelegramUser**. Let’s break it down clearly.

# ---

# ### 1️⃣ What `self.request.user` usually means

# In a **DRF view**, when you use:

# ```python
# queryset = Cart.objects.filter(user=self.request.user)
# ```

# `self.request.user` refers to **the currently authenticated Django user** — i.e., someone logged in via Django’s authentication system (`AbstractBaseUser`, `AdminUser`, or the default `User`).

# This works perfectly if your app only uses Django auth users.

# ---

# ### 2️⃣ Why it doesn’t work for Telegram users

# Your Telegram users **aren’t Django users**. They only exist in your `TelegramUser` table. When the bot calls your DRF endpoint, `self.request.user` is **not set** unless you do extra work to authenticate them.

# So if you tried:

# ```python
# Cart.objects.filter(user=self.request.user)
# ```

# for a Telegram user, `self.request.user` will be either:

# * `AnonymousUser` (if the bot isn’t sending a token or Django session), or
# * Not relevant at all.

# Result? Wrong queries, or your cart won’t match the Telegram user.

# ---

# ### 3️⃣ The correct approach for your setup

# Instead of relying on `self.request.user`, you **must explicitly link models to `TelegramUser`**. For example:

# ```python
# class Cart(models.Model):
#     telegram_user = models.ForeignKey(TelegramUser, on_delete=models.CASCADE)
#     product = models.ForeignKey(Product, on_delete=models.CASCADE)
#     quantity = models.PositiveIntegerField(default=1)
# ```

# Then in your DRF view, use the Telegram user object to filter:

# ```python
# telegram_user = TelegramUser.objects.get(telegram_id=request.data['telegram_id'])
# cart_items = Cart.objects.filter(telegram_user=telegram_user)
# ```

# ✅ This ensures that **all cart operations are scoped to that Telegram user**, not any Django auth user.

# ---

# ### 4️⃣ When `self.request.user` is okay

# You **can** still use `self.request.user` in your **AdminUser / React portal**, because your admin portal users will log in via Django auth.

# So your system will have **two separate “user contexts”**:

# | Context              | Model        | Access       |
# | -------------------- | ------------ | ------------ |
# | Telegram Bot         | TelegramUser | Cart, Orders |
# | Admin Portal (React) | AdminUser    | Products     |

# They never overlap. Telegram users don’t touch `AdminUser`. AdminUser doesn’t have a cart.

# ---

# ### ✅ Key takeaway

# * `self.request.user` → only works for Django-authenticated users.
# * Telegram bot users → use `TelegramUser` explicitly in all cart/order queries.
# * This separation keeps your bot logic safe and avoids accidentally mixing admin and Telegram users.

# ---

# If you want, I can **rewrite your DRF Cart/OrderBatch view** the way it should work **with TelegramUser instead of `request.user`**, so you can see it fully in action.

# Do you want me to do that?

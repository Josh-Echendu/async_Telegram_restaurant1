

from pathlib import Path
import os
from dotenv import load_dotenv

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent

load_dotenv(BASE_DIR.parent / ".env")

# Django settings for restaurant_api project.
SECRET_KEY = os.getenv("DJANGO_SECRET_KEY")
DEBUG = os.getenv("DEBUG") == "True"
FIELD_ENCRYPTION_KEY = os.getenv("FIELD_ENCRYPTION_KEY")


# NGROK URLs for local development
NGROK_DJANGO =  os.getenv("NGROK_DJANGO") # your DRF server
NGROK_FAST_API = os.getenv('NGROK_FAST_API')
NGROK_WHATSAPP_FAST_API = os.getenv('NGROK_WHATSAPP_FAST_API')


# WhatsApp/Telegram internal API key for verifying requests and support
INTERNAL_API_KEY = os.getenv("INTERNAL_API_KEY")
SUPPORT_USERNAME = os.getenv("SUPPORT_USERNAME")



# Terminal settings
TERMINAL_PUBLIC_KEY = os.getenv("TERMINAL_PUBLIC_KEY")
TERMINAL_SECRET_KEY = os.getenv("TERMINAL_SECRET_KEY")


# Meta settings
META_APP_ID = os.getenv('META_APP_ID') 
META_CONFIG_ID = os.getenv('META_CONFIG_ID')
META_APP_SECRET = os.getenv('META_APP_SECRET')
META_REDIRECT_URI = os.getenv('META_REDIRECT_URI')



# Quick-start development settings - unsuitable for production
# See https://docs.djangoproject.com/en/6.0/howto/deployment/checklist/

# SECURITY WARNING: keep the secret key used in production secret!

# SECURITY WARNING: don't run with debug turned on in production!
DEBUG = True

ALLOWED_HOSTS = [
    "127.0.0.1",
    "localhost",
    "web",
    ".ngrok-free.app",  # allow all ngrok subdomains
]

CSRF_TRUSTED_ORIGINS = [
    "https://*.ngrok-free.app",
]

# CSRF_TRUSTED_ORIGINS = [
#     "https://d37d-159-26-119-220.ngrok-free.app",
# ]


# Application definition
INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',

    # Third-party
    'rest_framework',
    'django.contrib.humanize',
    'bootstrap4',
    'widget_tweaks',
    'django_celery_results',
    'encrypted_model_fields',
    'django_celery_beat',


    # Your apps
    'orders',
    'userAuths',
    'userAdmin',
    'restaurants',
    'payments',


    # auth apps
    'allauth',
    'allauth.account',
    'allauth.socialaccount',
    'allauth.socialaccount.providers.google',
    'allauth.socialaccount.providers.telegram',

]


AUTHENTICATION_BACKENDS = [
    
    # Needed to login by username in Django admin, regardless of `allauth`
    'django.contrib.auth.backends.ModelBackend',

    # `allauth` specific authentication methods, such as login by email
    'allauth.account.auth_backends.AuthenticationBackend',
]

SOCIALACCOUNT_PROVIDERS = {
    'google': {
        'EMAIL_AUTHENTICATION': True,
        'SCOPE': [
            'profile',
            'email',
        ],
        'AUTH_PARAMS': {
            'access_type': 'online', # Use online if you don't need background refresh token
            "prompt": "select_account",  # <--- Add this

        }
    }
}

# settings.py
# This allows the Telegram popup to communicate back to your site
SECURE_CROSS_ORIGIN_OPENER_POLICY = "same-origin-allow-popups"
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")


# Login via email
ACCOUNT_LOGIN_METHODS = {"email"}

# Your AdminUser has no username field
ACCOUNT_USER_MODEL_USERNAME_FIELD = None

# Google-only: no password, no signup form fields
ACCOUNT_SIGNUP_FIELDS = ["email*"]

# No password at all
ACCOUNT_PASSWORD_REQUIRED = False

# No email verification flow
ACCOUNT_EMAIL_VERIFICATION = 'none'
ACCOUNT_UNIQUE_EMAIL = True



MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',

    # Add the account middleware:
    "allauth.account.middleware.AccountMiddleware",

    # Restaurant onboarding middleware
    'userAuths.middleware.OwnerOnboardingMiddleware', # ✅ Add this at the bottom

]

CORS_ALLOWED_ORIGINS = [
    'http://localhost:5173',
]
ROOT_URLCONF = 'restaurant_api.urls'


TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [os.path.join(BASE_DIR, 'templates')],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'userAdmin.context_processors.restaurant_context',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ],
        },
    },
]

WSGI_APPLICATION = 'restaurant_api.wsgi.application'

# Only send cookies over HTTPS
SESSION_COOKIE_SECURE = True

# Prevent JavaScript from reading session cookie
SESSION_COOKIE_HTTPONLY = True

# # Optional: limit session to a single browser
# SESSION_EXPIRE_AT_BROWSER_CLOSE = True

# Recommended: use signed cookies for extra integrity
SESSION_ENGINE = 'django.contrib.sessions.backends.signed_cookies'


# ============================================
# DJANGO SESSIONS CONFIGURATION (settings.py)
# ============================================

# Session engine (database-backed for production)
SESSION_ENGINE = 'django.contrib.sessions.backends.db'

# Session cookie settings (SECURE!)
SESSION_COOKIE_AGE = 86400  # 24 hours in seconds
SESSION_COOKIE_SECURE = True  # Only send over HTTPS
SESSION_COOKIE_HTTPONLY = True  # Cannot be accessed by JavaScript
SESSION_COOKIE_SAMESITE = 'Lax'  # CSRF protection
SESSION_EXPIRE_AT_BROWSER_CLOSE = False  # Keep session after browser close
SESSION_SAVE_EVERY_REQUEST = True  # Refresh expiry on every request

# Required for production
CSRF_COOKIE_SECURE = True
CSRF_COOKIE_HTTPONLY = True
CSRF_COOKIE_SAMESITE = 'Lax'

# Database
# https://docs.djangoproject.com/en/6.0/ref/settings/#databases


DATABASES = {
    "default": {
        "ENGINE": os.getenv("DB_ENGINE", "django.db.backends.sqlite3"),
        "NAME": os.getenv("DB_NAME"),
        "USER": os.getenv("DB_USER"),
        "PASSWORD": os.getenv("DB_PASSWORD"),
        "HOST": os.getenv("DB_HOST"),
        "PORT": os.getenv("DB_PORT"),
        "CONN_MAX_AGE": 1200, # 👉 Django will keep a database connection open for 10 minutes instead of opening a new one for every request.
    }
}


# DATABASES = {
#     "default": {
#         "ENGINE": os.getenv("DB_ENGINE", "django.db.backends.sqlite3"),
#         "NAME": "restaurant_db_8p25",
#         "USER": "restaurant_db_8p25_user",
#         "PASSWORD": "IU6bHfw6uiWolpZe5gmCxvhxWx8bTDQm",
#         "HOST": "dpg-d6dg86f5r7bs73b0mkgg-a.oregon-postgres.render.com",
#         "PORT": os.getenv("DB_PORT"),
#         "CONN_MAX_AGE": 1200, # 👉 Django will keep a database connection open for 10 minutes instead of opening a new one for every request.
#     }
# }


# DATABASES = {
#     'default': {
#         'ENGINE': 'django.db.backends.sqlite3',
#         'NAME': BASE_DIR / 'db.sqlite3',
#     }
# }


EMAIL_BACKEND = 'django.core.mail.backends.smtp.EmailBackend'
EMAIL_HOST = 'smtp.gmail.com'
EMAIL_PORT = 587
EMAIL_USE_TLS = True
EMAIL_HOST_USER = 'echendujosh@gmail.com'
EMAIL_HOST_PASSWORD = 'epvd vi sj svtu kpes'



# Optional: fix auto-field warnings
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

# Password validation
# https://docs.djangoproject.com/en/6.0/ref/settings/#auth-password-validators

AUTH_PASSWORD_VALIDATORS = [
    {
        'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator',
    },
]


# Internationalization
# https://docs.djangoproject.com/en/6.0/topics/i18n/

LANGUAGE_CODE = 'en-us'

TIME_ZONE = 'UTC'

USE_I18N = True

USE_TZ = True


# Static files (CSS, JavaScript, Images)
# https://docs.djangoproject.com/en/6.0/howto/static-files/


# | Type       | Examples                              |
# | ---------- | ------------------------------------- |
# | **STATIC** | CSS, JS, logos, icons                 |
# | **MEDIA**  | Product images, profile pics, uploads |


STATIC_URL = 'static/'

# When you run: python manage.py collectstatic, Django gathers all static files from every app and dumps them into: /staticfiles/
STATIC_ROOT = os.path.join(BASE_DIR, 'staticfiles')

# This tells Django: "Also look inside /static/ for my CSS, JS, images."
STATICFILES_DIRS = [os.path.join(BASE_DIR, 'static')] 




# All uploaded files go into: /media/ e.g: media/burger.jpg
MEDIA_ROOT = os.path.join(BASE_DIR / 'media')

# When browser requests an uploaded file, it will use: http://localhost:8000/media/burger.jpg

MEDIA_URL = '/media/'



REST_FRAMEWORK = {
    'DEFAULT_AUTHENTICATION_CLASSES': (
        'rest_framework_simplejwt.authentication.JWTAuthentication',
    ),
}

from django.urls import reverse_lazy

AUTH_USER_MODEL = 'userAuths.AdminUser'
LOGIN_REDIRECT_URL = reverse_lazy('useradmin:dashboard')
LOGIN_URL = reverse_lazy('userauths:admin_login')
LOGOUT_REDIRECT_URL = reverse_lazy('userauths:admin_login')

REST_FRAMEWORK = {
    # 'DEFAULT_PAGINATION_CLASS': 'rest_framework.pagination.LimitOffsetPagination',
    # 'PAGE_SIZE': 3,
    # "DEFAULT_THROTTLE_CLASSES": [
    #     "orders.throttles.TelegramScopedThrottle",
    # ],
    "DEFAULT_THROTTLE_RATES": {
        "send_kitchen": "1000/minute",  # only 1 request per 60 seconds per user
        "kitchen_otp": "190/hour",
    },
}


# Celery settings
CELERYD_PREFETCH_MULTIPLIER = 1

# Celery settings
CELERY_BROKER_URL = os.getenv('CELERY_BROKER_URL')       # For sending tasks to Celery
CELERY_RESULT_BACKEND = os.getenv('CELERY_RESULT_BACKEND')  # For storing Celery task results

# gives us access to more detailed task results (like status, start time, end time, etc.) instead of just the return value.
CELERY_RESULT_EXTENDED = True  # Store additional metadata like task start time, end time, etc.

# Telegram bot / general Redis
REDIS_URL = os.getenv('REDIS_URL')            # Separate Redis DB for Telegram message_ids


# Optional: task serialization
CELERY_ACCEPT_CONTENT = ['json']
CELERY_TASK_SERIALIZER = 'json'
CELERY_RESULT_SERIALIZER = 'json'
CELERY_TIMEZONE = 'Africa/Lagos'  # Or your timezone
TASK_TRACK_STARTED = True


# Concurrency: number of tasks each worker can run simultaneously
CELERY_WORKER_CONCURRENCY = 5

# How many tasks a worker prefetches at once (1 = fair distribution)
CELERY_WORKER_PREFETCH_MULTIPLIER = 1

# Only acknowledge a task **after it finishes successfully**
CELERY_TASK_ACKS_LATE = True

# If worker crashes mid-task, tell broker to requeue task
CELERY_TASK_REJECT_ON_WORKER_LOST = True

# Limit how many tasks a or each worker will process before restarting to prevent memory leak 
CELERY_WORKER_MAX_TASKS_PER_CHILD = 100

# Soft time limit (raises exception for graceful stop)
CELERY_TASK_SOFT_TIME_LIMIT = 200

# Track when task starts (useful for monitoring)
CELERY_TASK_TRACK_STARTED = True

# Disable worker rate limits (improves throughput)
CELERY_WORKER_DISABLE_RATE_LIMITS = True # i.e remove speed bumbs(remove rate-limiting by celery)



# --------------------------- Here is for celery-beat (periodic tasks scheduler)-------------------------------------------

# This tells celery: 👉 “Don’t use the default in-memory schedule — use the database instead.”
CELERY_BEAT_SCHEDULER = 'django_celery_beat.schedulers:DatabaseScheduler'


# To this:
# TIME_ZONE = 'Africa/Lagos'  # Nigeria timezone (UTC+1)



# VPay Settings
VPAY_SANDBOX_PUBLIC_KEY = os.getenv('VPAY_SANDBOX_PUBLIC_KEY')
VPAY_SANDBOX_SECRET_KEY = os.getenv('VPAY_SANDBOX_SECRET_KEY')
VPAY_LIVE_PUBLIC_KEY = os.getenv('VPAY_LIVE_PUBLIC_KEY')
VPAY_LIVE_SECRET_KEY = os.getenv('VPAY_LIVE_SECRET_KEY')
VPAY_WEBHOOK_SECRET = os.getenv('VPAY_WEBHOOK_SECRET')
VPAY_DOMAIN = 'live'  # or 'sandbox'


# Fincra Settings
FINCRA_PUBLIC_API_KEY = os.getenv('FINCRA_PUBLIC_API_KEY')
FINCRA_WEBHOOK_SECRET = os.getenv('FINCRA_WEBHOOK_SECRET')
FINCRA_SECRET_API_KEY = os.getenv('FINCRA_SECRET_API_KEY')


SQUAD_SANDBOX_BASE_URL = os.getenv("SQUAD_SANDBOX_BASE_URL", "https://sandbox-api-d.squadco.com")
SQUAD_SECRET_KEY=os.getenv("SQUAD_SECRET_KEY")
SQUAD_PUBLIC_KEY=os.getenv("SQUAD_PUBLIC_KEY")



MONIEPOINT_CONFIG = {
    "BASE_URL": "https://channel.moniepoint.com",
    "CLIENT_ID": os.getenv("CLIENT_ID"),
    "CLIENT_SECRET": os.getenv("CLIENT_SECRET"),
    "AUTH_ENDPOINT": "/v1/auth",
    "TRANSACTION_ENDPOINT": "/v1/transactions",
    "STATUS_ENDPOINT": "/v1/transactions/merchants/{merchant_reference}",
    
    # Production tuning
    "REQUEST_TIMEOUT": 15,           # seconds - HTTP request timeout
    "TOKEN_REFRESH_BUFFER": 300,     # refresh token 5 minutes before expiry
    "POLL_MAX_ATTEMPTS": 20,         # max status check attempts
    "POLL_INTERVAL": 5,              # seconds between polls
    "POLL_TIMEOUT": 120,             # total seconds before giving up
    
    # Retry config
    "MAX_RETRIES": 3,
    "RETRY_BACKOFF_FACTOR": 0.5,     # exponential backoff multiplier
    "RETRY_STATUSES": [429, 500, 502, 503, 504],  # statuses to retry on
}


VPAY_CONFIG = {
    "BASE_URL": "https://kola.vpay.africa",
    "PUBLIC_KEY": os.getenv("VPAY_LIVE_PUBLIC_KEY"),
    "USERNAME": os.getenv("VPAY_USERNAME"),
    "PASSWORD": os.getenv("VPAY_PASSWORD"),
    
    # Re-query token caching
    "ACCESS_TOKEN_CACHE_KEY": "vpay:access_token",
    
    # HTTP settings
    "REQUEST_TIMEOUT": 15,
    "MAX_RETRIES": 3,
    "RETRY_BACKOFF_FACTOR": 0.5,
    "RETRY_STATUSES": [429, 500, 502, 503, 504],
}
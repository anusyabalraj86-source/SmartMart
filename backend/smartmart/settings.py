"""
Settings for the SmartMart 360 backend.

Everything a beginner may want to change is in the "EASY SETTINGS" block.
Values can also be set with environment variables (see README.txt).
"""
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent      # .../smartmart-control/backend
PROJECT_DIR = BASE_DIR.parent                          # .../smartmart-control  (holds index.html)

# ---------------------------------------------------------------- EASY SETTINGS
STORE_NAME = os.environ.get("SMARTMART_STORE_NAME", "SMART MART 360")
TIME_ZONE = os.environ.get("SMARTMART_TIME_ZONE", "Asia/Kolkata")

# Stock prediction defaults (can be overridden from the dashboard)
PRED_LEAD_TIME_DAYS = 3        # days between placing an order and receiving it
PRED_COVER_DAYS = 7            # how many days of sales one order should cover
PRED_SERVICE_Z = 1.65          # 1.65 = about 95% chance of not running out
PRED_HISTORY_DAYS = 56         # look-back window for sales history
# ------------------------------------------------------------------------------

# How much history each browser downloads. Reports and PDF/Excel exports always read the FULL database.
STATE_BILL_DAYS = int(os.environ.get("SMARTMART_STATE_BILL_DAYS", "90"))
STATE_FOOT_DAYS = int(os.environ.get("SMARTMART_STATE_FOOT_DAYS", "60"))
POLL_SECONDS = 3               # how often an open browser asks the server "did anything change?"

DEV_SECRET = "dev-only-secret-key-change-me-before-real-use"
SECRET_KEY = os.environ.get("SMARTMART_SECRET_KEY", DEV_SECRET)
DEBUG = os.environ.get("SMARTMART_DEBUG", "1") == "1"
ALLOWED_HOSTS = [h.strip() for h in os.environ.get("SMARTMART_ALLOWED_HOSTS", "*").split(",") if h.strip()]
if not DEBUG and SECRET_KEY == DEV_SECRET:
    raise RuntimeError("Set the SMARTMART_SECRET_KEY environment variable before running with SMARTMART_DEBUG=0.")
# Needed when you open the site through an HTTPS tunnel / your own domain, e.g. https://shop.example.com
CSRF_TRUSTED_ORIGINS = [o.strip() for o in os.environ.get("SMARTMART_TRUSTED_ORIGINS", "").split(",") if o.strip()]

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "rest_framework",
    "core",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "smartmart.urls"
TEMPLATES = [{
    "BACKEND": "django.template.backends.django.DjangoTemplates",
    "DIRS": [],
    "APP_DIRS": True,
    "OPTIONS": {"context_processors": [
        "django.template.context_processors.request",
        "django.contrib.auth.context_processors.auth",
        "django.contrib.messages.context_processors.messages",
    ]},
}]
WSGI_APPLICATION = "smartmart.wsgi.application"

DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": BASE_DIR / "db.sqlite3"}}

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator", "OPTIONS": {"min_length": 8}},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

# ---- sessions and cookies (login is a normal Django session; passwords are hashed with PBKDF2)
SESSION_COOKIE_AGE = 60 * 60 * 24 * 14
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
CSRF_COOKIE_SAMESITE = "Lax"          # the page reads this cookie and sends it back in the X-CSRFToken header
SESSION_COOKIE_SECURE = CSRF_COOKIE_SECURE = not DEBUG
SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = "DENY"
LANGUAGE_CODE = "en-us"
USE_I18N = False
USE_TZ = True
STATIC_URL = "static/"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
DATA_UPLOAD_MAX_MEMORY_SIZE = 50 * 1024 * 1024   # full-state sync can be a few MB

REST_FRAMEWORK = {
    # Session login + CSRF protection. Every shop endpoint also checks the user's shop and role (core/permissions.py).
    "DEFAULT_AUTHENTICATION_CLASSES": ["core.permissions.SessionAuth"],
    "DEFAULT_PERMISSION_CLASSES": ["core.permissions.ShopPermission"],
    "DEFAULT_RENDERER_CLASSES": ["rest_framework.renderers.JSONRenderer"],
    "DEFAULT_PARSER_CLASSES": ["rest_framework.parsers.JSONParser"],
    "DEFAULT_THROTTLE_RATES": {"auth": os.environ.get("SMARTMART_AUTH_RATE", "30/min")},   # login / register / join-by-code attempts per IP
    "URL_FORMAT_OVERRIDE": None,   # we use ?format=pdf|xlsx|json ourselves for report downloads
}

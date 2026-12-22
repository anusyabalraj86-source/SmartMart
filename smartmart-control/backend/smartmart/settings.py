
"""
Settings for the SmartMart backend.
Supports SQLite locally and PostgreSQL online (Render / Neon).
"""

import os
from pathlib import Path
import dj_database_url

BASE_DIR = Path(__file__).resolve().parent.parent
PROJECT_DIR = BASE_DIR.parent

# ----------------------------------------------------------------
# EASY SETTINGS
# ----------------------------------------------------------------

STORE_NAME = os.environ.get("SMARTMART_STORE_NAME", "SmartMart")
TIME_ZONE = os.environ.get("SMARTMART_TIME_ZONE", "Asia/Kolkata")

PRED_LEAD_TIME_DAYS = 3
PRED_COVER_DAYS = 7
PRED_SERVICE_Z = 1.65
PRED_HISTORY_DAYS = 56

STATE_BILL_DAYS = int(os.environ.get("SMARTMART_STATE_BILL_DAYS", "90"))
STATE_FOOT_DAYS = int(os.environ.get("SMARTMART_STATE_FOOT_DAYS", "60"))
POLL_SECONDS = 3

# ----------------------------------------------------------------
# SECURITY
# ----------------------------------------------------------------

DEV_SECRET = "dev-only-secret-key-change-me-before-real-use"

SECRET_KEY = os.environ.get("SMARTMART_SECRET_KEY", DEV_SECRET)
DEBUG = os.environ.get("SMARTMART_DEBUG", "1") == "1"

ALLOWED_HOSTS = [
    h.strip()
    for h in os.environ.get("SMARTMART_ALLOWED_HOSTS", "localhost,127.0.0.1").split(",")
    if h.strip()
]

CSRF_TRUSTED_ORIGINS = [
    o.strip()
    for o in os.environ.get("SMARTMART_TRUSTED_ORIGINS", "").split(",")
    if o.strip()
]

if not DEBUG and SECRET_KEY == DEV_SECRET:
    raise RuntimeError(
        "Set SMARTMART_SECRET_KEY before running in production."
    )

# ----------------------------------------------------------------
# APPLICATIONS
# ----------------------------------------------------------------

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "rest_framework",
    "corsheaders",
    "core",
   
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "corsheaders.middleware.CorsMiddleware",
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
    "OPTIONS": {
        "context_processors": [
            "django.template.context_processors.request",
            "django.contrib.auth.context_processors.auth",
            "django.contrib.messages.context_processors.messages",
        ],
    },
}]

WSGI_APPLICATION = "smartmart.wsgi.application"

# ----------------------------------------------------------------
# DATABASE
# ----------------------------------------------------------------

DATABASE_URL = os.environ.get("DATABASE_URL")

if DATABASE_URL:
    DATABASES = {
        "default": dj_database_url.parse(
            DATABASE_URL,
            conn_max_age=0,
            conn_health_checks=True,
        )
    }
else:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": BASE_DIR / "db.sqlite3",
        }
    }

# ----------------------------------------------------------------
# PASSWORD VALIDATION
# ----------------------------------------------------------------

AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"
    },
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
        "OPTIONS": {"min_length": 8},
    },
    {
        "NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"
    },
    {
        "NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"
    },
]

# ----------------------------------------------------------------
# SESSIONS AND COOKIES
# ----------------------------------------------------------------

SESSION_COOKIE_AGE = 60 * 60 * 24 * 14
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
CSRF_COOKIE_SAMESITE = "Lax"

SESSION_COOKIE_SECURE = not DEBUG
CSRF_COOKIE_SECURE = not DEBUG

SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = "DENY"

# ----------------------------------------------------------------
# LANGUAGE AND STATIC FILES
# ----------------------------------------------------------------

LANGUAGE_CODE = "en-us"
USE_I18N = False
USE_TZ = True

TIME_ZONE = TIME_ZONE

STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"

# ----------------------------------------------------------------
# FILE UPLOADS
# ----------------------------------------------------------------

DATA_UPLOAD_MAX_MEMORY_SIZE = 50 * 1024 * 1024
FILE_UPLOAD_MAX_MEMORY_SIZE = 10 * 1024 * 1024

# ----------------------------------------------------------------
# REST FRAMEWORK
# ----------------------------------------------------------------

REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "core.permissions.SessionAuth"
    ],
    "DEFAULT_PERMISSION_CLASSES": [
        "core.permissions.ShopPermission"
    ],
    "DEFAULT_RENDERER_CLASSES": [
        "rest_framework.renderers.JSONRenderer"
    ],
    "DEFAULT_PARSER_CLASSES": [
        "rest_framework.parsers.JSONParser"
    ],
    "DEFAULT_THROTTLE_RATES": {
        "auth": os.environ.get("SMARTMART_AUTH_RATE", "30/min")
    },
    "URL_FORMAT_OVERRIDE": None,
}

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "corsheaders.middleware.CorsMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]



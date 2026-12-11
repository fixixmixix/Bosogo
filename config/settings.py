import os
import re
from ipaddress import ip_network
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlsplit

from django.core.validators import validate_email


BASE_DIR = Path(__file__).resolve().parent.parent
SECRET_KEY = os.environ["DJANGO_SECRET_KEY"]
DEBUG = os.getenv("DJANGO_DEBUG", "0") == "1"
ALLOWED_HOSTS = [
    host.strip()
    for host in os.getenv("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1").split(",")
    if host.strip()
]
CSRF_TRUSTED_ORIGINS = [
    origin.strip()
    for origin in os.getenv("DJANGO_CSRF_TRUSTED_ORIGINS", "").split(",")
    if origin.strip()
]
if os.getenv("RAILWAY_PUBLIC_DOMAIN"):
    ALLOWED_HOSTS.extend((os.environ["RAILWAY_PUBLIC_DOMAIN"], "healthcheck.railway.app"))
if os.getenv("BOSOGO_BEHIND_HTTPS_PROXY") == "1":
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    CSRF_COOKIE_SECURE = SESSION_COOKIE_SECURE = True
    SECURE_SSL_REDIRECT = True
    SECURE_REDIRECT_EXEMPT = [r"^healthz$"]
    SECURE_HSTS_SECONDS = 3600

LOGIN_URL = "owner_login"
BOSOGO_PROMISE_ENGINE_ENABLED = os.getenv("BOSOGO_PROMISE_ENGINE_ENABLED", "1") == "1"
BOSOGO_STOREFRONT_POSTS_PER_MINUTE = int(os.getenv("BOSOGO_STOREFRONT_POSTS_PER_MINUTE", "20"))
if not 1 <= BOSOGO_STOREFRONT_POSTS_PER_MINUTE <= 2**31 - 1:
    raise ValueError("BOSOGO_STOREFRONT_POSTS_PER_MINUTE must be a positive PostgreSQL integer.")
BOSOGO_TRUSTED_PROXY_NETWORKS = tuple(
    ip_network(network.strip())
    for network in os.getenv("BOSOGO_TRUSTED_PROXY_NETWORKS", "").split(",")
    if network.strip()
)
LOGIN_REDIRECT_URL = "owner_home"
LOGOUT_REDIRECT_URL = "owner_login"
BOSOGO_WEATHER_CONTACT_EMAIL = os.getenv("BOSOGO_WEATHER_CONTACT_EMAIL", "").strip()
if BOSOGO_WEATHER_CONTACT_EMAIL:
    validate_email(BOSOGO_WEATHER_CONTACT_EMAIL)
BOSOGO_SUPPORT_EMAIL = os.getenv("BOSOGO_SUPPORT_EMAIL", "").strip()
if BOSOGO_SUPPORT_EMAIL:
    validate_email(BOSOGO_SUPPORT_EMAIL)
# Public address of the site (https://example.org): the bot uses it for "open in the cabinet" buttons.
BOSOGO_PUBLIC_URL = os.getenv("BOSOGO_PUBLIC_URL", "").strip().rstrip("/")
if BOSOGO_PUBLIC_URL and not re.fullmatch(r"https?://[^\s/]+", BOSOGO_PUBLIC_URL):
    raise ValueError("BOSOGO_PUBLIC_URL must be a site address such as https://example.org.")
TELEGRAM_BOT_USERNAME = os.getenv("TELEGRAM_BOT_USERNAME", "").strip().lstrip("@")
if TELEGRAM_BOT_USERNAME and not re.fullmatch(r"[a-zA-Z0-9_]{5,32}", TELEGRAM_BOT_USERNAME):
    raise ValueError("TELEGRAM_BOT_USERNAME must contain 5–32 letters, digits or underscores.")

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "bookings",
]
BOSOGO_WEB_SENTRY_DSN = os.getenv("BOSOGO_WEB_SENTRY_DSN", "").strip()

MIDDLEWARE = [
    "config.monitoring.WebErrorMonitoring",
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.locale.LocaleMiddleware",
    "bookings.language.GuestLanguageMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]
ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "bookings.language.guest_languages",
            ],
        },
    },
]

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "HOST": os.getenv("POSTGRES_HOST", "localhost"),
        "PORT": os.getenv("POSTGRES_PORT", "5432"),
        "NAME": os.getenv("POSTGRES_DB", "bosogo"),
        "USER": os.getenv("POSTGRES_USER", "bosogo"),
        "PASSWORD": os.getenv("POSTGRES_PASSWORD", ""),
        "OPTIONS": {"connect_timeout": 3},
    },
}
if os.getenv("DATABASE_URL"):
    database = urlsplit(os.environ["DATABASE_URL"])
    if database.scheme not in ("postgres", "postgresql"):
        raise ValueError("DATABASE_URL must use PostgreSQL.")
    DATABASES["default"].update(
        HOST=database.hostname or "localhost",
        PORT=database.port or 5432,
        NAME=unquote(database.path.lstrip("/")),
        USER=unquote(database.username or ""),
        PASSWORD=unquote(database.password or ""),
        OPTIONS={"connect_timeout": 3, **dict(parse_qsl(database.query))},
    )
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "ru"
# The guest pages (storefront, reservation, passport) are translated into Kyrgyz.
# The owner cabinet stays in Russian for now.
LANGUAGES = [("ru", "Русский"), ("ky", "Кыргызча"), ("en", "English")]
LOCALE_PATHS = [BASE_DIR / "locale"]
TIME_ZONE = "Asia/Bishkek"
USE_TZ = True
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {
        "BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage",
    },
}
SECURE_REFERRER_POLICY = "same-origin"

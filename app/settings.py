"""
Django settings for app project.

The project is a JSON API for the Weather-Aware Truck Routing app. All
third-party provider settings (OSRM, Open-Meteo) and the CORS allow list are
configured through environment variables so the same code runs locally and on
Vercel without changes.
"""
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def _env_list(name, default=''):
    return [item.strip() for item in os.environ.get(name, default).split(',') if item.strip()]


def _env_bool(name, default=False):
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {'1', 'true', 'yes', 'on'}


def _env_float(name, default):
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return float(default)


def _env_int(name, default):
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return int(default)


DEBUG = os.environ.get('DJANGO_DEBUG', '').lower() in {'1', 'true', 'yes', 'on'}

SECRET_KEY = os.environ.get(
    'DJANGO_SECRET_KEY',
    'dev-secret-key-change-in-production',
)

ALLOWED_HOSTS = [
    host.strip()
    for host in (
        os.environ.get('DJANGO_ALLOWED_HOSTS', '').split(',')
        + [
            os.environ.get('VERCEL_URL', ''),
            os.environ.get('VERCEL_PROJECT_PRODUCTION_URL', ''),
        ]
    )
    if host.strip()
]
if DEBUG:
    ALLOWED_HOSTS.extend(['localhost', '127.0.0.1', '[::1]'])

INSTALLED_APPS = [
    'django.contrib.staticfiles',
    'app',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'app.middleware.CorsMiddleware',
    'django.middleware.gzip.GZipMiddleware',
    'django.middleware.common.CommonMiddleware',
]

ROOT_URLCONF = 'app.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.request',
            ],
        },
    },
]

WSGI_APPLICATION = 'app.wsgi.application'

DATABASES = {}

CACHES = {
    'default': {
        'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
        'LOCATION': 'spotter-weather-routing',
    },
}

LANGUAGE_CODE = 'en-us'
TIME_ZONE = 'UTC'
USE_I18N = True
USE_TZ = True

STATIC_URL = '/static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'

# ---------------------------------------------------------------------------
# Spotter API configuration
# ---------------------------------------------------------------------------

# CORS: browser requests come from the Next.js app (localhost:3001 locally,
# *.vercel.app in production). Anything listed here is allowed in addition to
# Vercel deployment hostnames when ALLOW_VERCEL_APP_ORIGINS is enabled.
FRONTEND_ALLOWED_ORIGINS = _env_list(
    'FRONTEND_ALLOWED_ORIGINS',
    'http://localhost:3001,http://127.0.0.1:3001,https://spotter-frontend-hamed.vercel.app',
)
ALLOW_VERCEL_APP_ORIGINS = _env_bool('ALLOW_VERCEL_APP_ORIGINS', True)

# Upstream providers (all keyless / open data).
OSRM_BASE_URL = os.environ.get('OSRM_BASE_URL', 'https://router.project-osrm.org').rstrip('/')
OSRM_PROFILE = os.environ.get('OSRM_PROFILE', 'driving')
OPEN_METEO_FORECAST_URL = os.environ.get(
    'OPEN_METEO_FORECAST_URL', 'https://api.open-meteo.com/v1/forecast'
)
OPEN_METEO_GEOCODING_URL = os.environ.get(
    'OPEN_METEO_GEOCODING_URL', 'https://geocoding-api.open-meteo.com/v1/search'
)

# HTTP behaviour. Kept short so a Vercel function always answers in time.
HTTP_TIMEOUT_SECONDS = _env_float('SPOTTER_HTTP_TIMEOUT', 8.0)
ROUTING_TIMEOUT_SECONDS = _env_float('SPOTTER_ROUTING_TIMEOUT', 12.0)
WEATHER_TIMEOUT_SECONDS = _env_float('SPOTTER_WEATHER_TIMEOUT', 10.0)
HTTP_RETRY_ATTEMPTS = _env_int('SPOTTER_HTTP_RETRIES', 3)

# Cache TTLs (seconds). Weather/route data is stable on these horizons.
ROUTING_CACHE_SECONDS = _env_int('ROUTING_CACHE_SECONDS', 600)
WEATHER_CACHE_SECONDS = _env_int('WEATHER_CACHE_SECONDS', 900)
HEATMAP_CACHE_SECONDS = _env_int('HEATMAP_CACHE_SECONDS', 600)

# Planning limits.
SAMPLE_INTERVAL_OPTIONS = (10, 25, 50)
DEFAULT_SAMPLE_INTERVAL_MILES = 25
MAX_CHECKPOINTS_PER_ROUTE = _env_int('MAX_CHECKPOINTS_PER_ROUTE', 400)
MAX_ROUTE_OPTIONS = 3
MAX_LOAD_LBS = _env_int('MAX_LOAD_LBS', 120000)
FORECAST_HORIZON_DAYS = 16  # Open-Meteo free forecast horizon.
HEATMAP_MAX_HOURS = 48
HEATMAP_MAX_CELLS = _env_int('HEATMAP_MAX_CELLS', 240)

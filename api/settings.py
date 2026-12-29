"""
Django settings for api project.
"""

import ipaddress
import logging
import os
from pathlib import Path

import requests
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger(__name__)


def _get_ec2_private_ip() -> str | None:
    if os.getenv('AWS_EC2_METADATA_DISABLED', '').lower() == 'true':
        return None

    try:
        token_response = requests.put(
            'http://169.254.169.254/latest/api/token',
            headers={'X-aws-ec2-metadata-token-ttl-seconds': '21600'},
            timeout=1,
        )
        token_response.raise_for_status()
        token = token_response.text.strip()

        ip_response = requests.get(
            'http://169.254.169.254/latest/meta-data/local-ipv4',
            headers={'X-aws-ec2-metadata-token': token},
            timeout=1,
        )
        ip_response.raise_for_status()
        private_ip = ip_response.text.strip()
        ipaddress.IPv4Address(private_ip)
        return private_ip
    except (requests.RequestException, ValueError) as error:
        logger.warning('Unable to retrieve EC2 private IP for ALLOWED_HOSTS: %s', error)
        return None

GOOGLE_OAUTH_CLIENT_IDS = tuple(
    client_id.strip()
    for client_id in os.getenv('GOOGLE_OAUTH_CLIENT_IDS', '').split(',')
    if client_id.strip()
)

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent

KYC_S3_BUCKET_NAME = os.getenv("KYC_S3_BUCKET_NAME", "").strip()
KYC_S3_REGION_NAME = os.getenv("KYC_S3_REGION_NAME", "eu-north-1").strip()
KYC_LOCAL_STORAGE_ROOT = os.getenv("KYC_LOCAL_STORAGE_ROOT", str(BASE_DIR / "private-media"))


# Quick-start development settings - unsuitable for production
# See https://docs.djangoproject.com/en/4.1/howto/deployment/checklist/

# SECURITY WARNING: keep the secret key used in production secret!
SECRET_KEY = 'django-insecure-=cldztbc4jg&xl0!x673!*v2_=p$$eu)=7*f#d0#zs$44xx-h^'

# SECURITY WARNING: don't run with debug turned on in production!
DEBUG = True

# Check if we're in Vercel build mode
VERCEL_BUILD = os.getenv('VERCEL_BUILD') == '1'

ALLOWED_HOSTS = ['www.wildwash.co.ke', 'api.wildwash.co.ke', 'wildwash-backend-env.eba-h8s6kh2m.eu-north-1.elasticbeanstalk.com', '13.63.23.153', '127.0.0.1', 'localhost', '.vercel.app', 'wildwash.kibeezy.com', 'wildwash.co.ke', 'rain.wildwash.co.ke', '8000-firebase-wild-wash-apigit-1760697854679.cluster-lu4mup47g5gm4rtyvhzpwbfadi.cloudworkstations.dev', '3000-firebase-wildwashgit-1760698481871.cluster-ikslh4rdsnbqsvu5nw3v4dqjj2.cloudworkstations.dev']
EC2_PRIVATE_IP = _get_ec2_private_ip()
if EC2_PRIVATE_IP:
    ALLOWED_HOSTS.append(EC2_PRIVATE_IP)


# Application definition

INSTALLED_APPS = [
    'api',
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'users',
    'services',
    'orders',
    'notifications',
    'payments',
    'riders',
    'offers',
    'subscriptions',
    'financing',
    'chat',
    'channels',
    'rest_framework',
    'rest_framework.authtoken',
    'corsheaders',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'corsheaders.middleware.CorsMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'api.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ],
        },
    },
]

WSGI_APPLICATION = 'api.wsgi.app'
ASGI_APPLICATION = 'api.asgi.application'

CHANNEL_REDIS_URL = os.getenv('CHANNEL_REDIS_URL') or os.getenv('REDIS_URL')
VOICE_CONTEXT_REDIS_URL = (
    os.getenv('VOICE_CONTEXT_REDIS_URL') or CHANNEL_REDIS_URL
)
if CHANNEL_REDIS_URL:
    CHANNEL_LAYERS = {
        'default': {
            'BACKEND': 'channels_redis.core.RedisChannelLayer',
            'CONFIG': {'hosts': [CHANNEL_REDIS_URL]},
        },
    }
else:
    CHANNEL_LAYERS = {
        'default': {
            'BACKEND': 'channels.layers.InMemoryChannelLayer',
        },
    }


REST_FRAMEWORK = {
    'DEFAULT_AUTHENTICATION_CLASSES': [
        'rest_framework.authentication.TokenAuthentication',
        'rest_framework.authentication.SessionAuthentication',
    ],
    'DEFAULT_PERMISSION_CLASSES': [
        'rest_framework.permissions.IsAuthenticated',
    ],
    'TOKEN_EXPIRED_AFTER_SECONDS': 30 * 24 * 60 * 60,  # 30 days to match NextAuth session maxAge
    'DEFAULT_PAGINATION_CLASS': 'rest_framework.pagination.PageNumberPagination',
    'PAGE_SIZE': 50,  # Reduced from 100 for faster load times
    'DEFAULT_FILTER_BACKENDS': [
        'rest_framework.filters.SearchFilter',
        'rest_framework.filters.OrderingFilter',
    ],
}

# Database
# https://docs.djangoproject.com/en/4.1/ref/settings/#databases
# Note: Django modules for using databases are not support in serverless
# environments like Vercel. You can use a database over HTTP, hosted elsewhere.

# Check if we're in a Vercel build environment without DB credentials
if os.getenv('DB_HOST'):
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.postgresql',
            'NAME': os.getenv('DB_NAME'),
            'USER': os.getenv('DB_USER'),
            'PASSWORD': os.getenv('DB_PASSWORD'),
            'HOST': os.getenv('DB_HOST'),
            'PORT': os.getenv('DB_PORT'),
        }
    }
else:
    # Fallback to SQLite for builds/development without proper DB setup
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': os.path.join(BASE_DIR, 'db.sqlite3'),
        }
    }


AUTH_USER_MODEL = "users.User"

# Password validation
# https://docs.djangoproject.com/en/4.1/ref/settings/#auth-password-validators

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
# https://docs.djangoproject.com/en/4.1/topics/i18n/

LANGUAGE_CODE = 'en-us'

TIME_ZONE = 'UTC'

USE_I18N = True

USE_TZ = True


# Static files (CSS, JavaScript, Images)
# https://docs.djangoproject.com/en/4.1/howto/static-files/

STATIC_URL = '/static/'
STATIC_ROOT = os.path.join(BASE_DIR, 'staticfiles')

# Use basic StaticFilesStorage - simpler and works better with WhiteNoise
# WhiteNoise will handle caching and compression automatically
STATICFILES_STORAGE = 'django.contrib.staticfiles.storage.StaticFilesStorage'

# Allow staticfiles to be not found in development
STATICFILES_FINDERS = [
    'django.contrib.staticfiles.finders.FileSystemFinder',
    'django.contrib.staticfiles.finders.AppDirectoriesFinder',
]

# Default primary key field type
# https://docs.djangoproject.com/en/4.1/ref/settings/#default-auto-field

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'


# CSRF settings - Configure for token-based authentication from frontend
CSRF_COOKIE_DOMAIN = None
CSRF_COOKIE_SECURE = os.getenv('CSRF_COOKIE_SECURE', 'False').lower() == 'true'  # True in production
CSRF_COOKIE_SAMESITE = 'Lax'
CSRF_COOKIE_HTTPONLY = False
CSRF_USE_SESSIONS = False
CSRF_TRUSTED_ORIGINS = [
    "https://api.wildwash.co.ke",
    "http://localhost:3000",
    "http://127.0.0.1:8000",
    "https://www.wildwash.co.ke",
    "https://wildwash.co.ke",
    "https://wildwash.kibeezy.com",
    "https://8000-firebase-wild-wash-apigit-1760697854679.cluster-lu4mup47g5gm4rtyvhzpwbfadi.cloudworkstations.dev",
    "https://3000-firebase-wildwashgit-1760698481871.cluster-ikslh4rdsnbqsvu5nw3v4dqjj2.cloudworkstations.dev"
]


# Allow all origins temporarily for testing
CORS_ALLOW_ALL_ORIGINS = True


CORS_ALLOWED_ORIGINS = [
    "https://9000-firebase-wildwashgit-1760698481871.cluster-ikslh4rdsnbqsvu5nw3v4dqjj2.cloudworkstations.dev",
    "https://8000-firebase-wild-wash-apigit-1760697854679.cluster-lu4mup47g5gm4rtyvhzpwbfadi.cloudworkstations.dev",
    "http://wildwash.kibeezy.com",
    "https://www.wildwash.co.ke",
    "https://3000-firebase-wildwashgit-1760698481871.cluster-ikslh4rdsnbqsvu5nw3v4dqjj2.cloudworkstations.dev",
    "https://wildwash.kibeezy.com",
    "https://wildwash.co.ke",
    "https://api.wildwash.co.ke",    
    "http://localhost:3000",
    "http://127.0.0.1:3000",
    "http://127.0.0.1:8000",
]
CORS_ALLOW_CREDENTIALS = True
from corsheaders.defaults import default_headers

# Ensure the Authorization header (and other common headers) are allowed in CORS
CORS_ALLOW_HEADERS = list(default_headers) + [
    'authorization',
    'last-event-id',
]


# Allow all HTTP methods
CORS_ALLOW_METHODS = [
    'DELETE',
    'GET',
    'OPTIONS',
    'PATCH',
    'POST',
    'PUT',
]


# M-Pesa Configuration
MPESA_CONSUMER_KEY = os.getenv('MPESA_CONSUMER_KEY', '')
MPESA_CONSUMER_SECRET = os.getenv('MPESA_CONSUMER_SECRET', '')
MPESA_BUSINESS_SHORTCODE = os.getenv('MPESA_BUSINESS_SHORTCODE', '')
MPESA_PASSKEY = os.getenv('MPESA_PASSKEY', '')
MPESA_CALLBACK_URL = os.getenv('MPESA_CALLBACK_URL', 'https://api.wildwash.co.ke/api/payments/mpesa/callback/')
MPESA_ENVIRONMENT = os.getenv('MPESA_ENVIRONMENT', 'production').lower()

# Daraja B2C payouts. SecurityCredential must be the RSA-encrypted initiator
# password generated with Safaricom's certificate; do not store the raw password.
MPESA_B2C_INITIATOR_NAME = os.getenv('MPESA_B2C_INITIATOR_NAME', '')
MPESA_B2C_SECURITY_CREDENTIAL = os.getenv('MPESA_B2C_SECURITY_CREDENTIAL', '')
MPESA_B2C_SHORTCODE = os.getenv('MPESA_B2C_SHORTCODE', MPESA_BUSINESS_SHORTCODE)
MPESA_B2C_COMMAND_ID = os.getenv('MPESA_B2C_COMMAND_ID', 'BusinessPayment')
MPESA_B2C_RESULT_URL = os.getenv('MPESA_B2C_RESULT_URL', '')
MPESA_B2C_TIMEOUT_URL = os.getenv('MPESA_B2C_TIMEOUT_URL', '')
MPESA_B2C_CALLBACK_TOKEN = os.getenv('MPESA_B2C_CALLBACK_TOKEN', '')

# Africa's Talking Configuration
AFRICAS_TALKING_API_KEY = os.getenv('AFRICAS_TALKING_API_KEY', '')
AFRICAS_TALKING_USERNAME = os.getenv('AFRICAS_TALKING_USERNAME', 'sandbox')
AFRICAS_TALKING_SENDER_ID = os.getenv('AFRICAS_TALKING_SENDER_ID', 'WILDWASH')
ADMIN_PHONE_NUMBER = os.getenv('ADMIN_PHONE_NUMBER', '')
ADMIN_PHONE_NUMBERS = tuple(dict.fromkeys(
    phone.strip()
    for phone in os.getenv('ADMIN_PHONE_NUMBERS', ADMIN_PHONE_NUMBER).split(',') + ['0718693484']
    if phone.strip()
))

# Voice receptionist integration. The events URL secret protects Sautikit's
# unsigned webhook; Vapi uses a separate Bearer credential for context retrieval.
SAUTIKIT_API_BASE_URL = os.getenv(
    'SAUTIKIT_API_BASE_URL',
    'https://api.sautikit.com',
).rstrip('/')
SAUTIKIT_API_TOKEN = os.getenv('SAUTIKIT_API_TOKEN', '').strip()
SAUTIKIT_WEBHOOK_SECRET = os.getenv('SAUTIKIT_WEBHOOK_SECRET', '').strip()
SAUTIKIT_WILDWASH_NUMBER = os.getenv(
    'SAUTIKIT_WILDWASH_NUMBER',
    '+254709094711',
).strip()
VAPI_SERVER_SECRET = os.getenv('VAPI_SERVER_SECRET', '').strip()
WILDWASH_CALL_CONTEXT_TTL = int(os.getenv('WILDWASH_CALL_CONTEXT_TTL', '900'))
if WILDWASH_CALL_CONTEXT_TTL <= 0:
    raise ValueError('WILDWASH_CALL_CONTEXT_TTL must be a positive number of seconds.')

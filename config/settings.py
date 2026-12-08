import os
import sys
from datetime import timedelta
from pathlib import Path
from typing import Any

from django.core.exceptions import ImproperlyConfigured

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent

# Local `.env` support. ------------------------------------------------------
# A deployed host gets configuration as real environment variables; a developer
# checkout keeps it in the git-ignored root `.env`. Reading that file here means
# `python manage.py migrate --settings=config.settings` reaches the deployed
# database without exporting a dozen variables first. Parsed literally — never
# executed as shell, because the secret key contains `$`, `(`, `)` and `%` — and
# `setdefault`, so a variable the process already has always wins.
_ENV_FILE = BASE_DIR.parent / '.env'
_TEST_RUN = 'test' in sys.argv
if _ENV_FILE.exists():
    for _line in _ENV_FILE.read_text(encoding='utf-8', errors='replace').splitlines():
        _line = _line.strip()
        if not _line or _line.startswith('#') or '=' not in _line:
            continue
        _key, _value = _line.split('=', 1)
        _key = _key.strip()
        # A test run must not inherit this machine's evidence bucket. The suite
        # asserts local-disk storage, and with a bucket configured the upload
        # test writes a real object; CI has no `.env`, so skipping it here is
        # what makes a developer's run behave the same as CI.
        if _TEST_RUN and _key.startswith('EVIDENCE_'):
            continue
        if _key.isidentifier():
            os.environ.setdefault(_key, _value.strip())


# Quick-start development settings - unsuitable for production
# See https://docs.djangoproject.com/en/6.0/howto/deployment/checklist/

# SECURITY WARNING: keep the secret key used in production secret!
# Production must set DJANGO_SECRET_KEY (the host's service variable). There is
# deliberately no committed fallback: this key signs the JWT access/refresh
# tokens AND the emailed permit Approve/Reject links (permits/notifications.py
# signs them with django.core.signing, whose default signer is SECRET_KEY), so
# a published default lets anyone who can read this repository forge both. The
# check that refuses to boot without it sits after DEBUG below, which is what
# knows whether this is a development or test run.
SECRET_KEY = os.getenv('DJANGO_SECRET_KEY', '').strip()

# SECURITY WARNING: don't run with debug turned on in production!
# Default: DEBUG OFF. A host that forgets this variable must come up safe, not
# in debug. Leaving it on 404'd with the URLconf and a traceback (observed on the
# live service, 2026-10-09) and, through ftth_hld.config._default_engine_url(),
# silently pointed the HLD/LLD engine at http://127.0.0.1:8080 in production.
# Local development sets DJANGO_DEBUG=true explicitly -- see `.env`,
# `.env.example` and ../start-servers.sh -- so this default is only reached by a
# host that did not set it.
DEBUG = os.getenv('DJANGO_DEBUG', 'false').lower() == 'true'

# Comma-separated at deploy time. A wildcard is refused once DEBUG is off: it
# switches Host-header validation off entirely, so a service that did set the
# variable was still answering for every name pointed at it (found by the
# 2026-10-22 audit). Local development needs no variable at all, and a host
# that forgets it in production falls back to the one name this app answers on
# instead of to "any name".
_ALLOWED_HOSTS_ENV = os.getenv('DJANGO_ALLOWED_HOSTS', '').strip()
if _ALLOWED_HOSTS_ENV:
    ALLOWED_HOSTS = [h.strip() for h in _ALLOWED_HOSTS_ENV.split(',') if h.strip()]
    if not DEBUG and '*' in ALLOWED_HOSTS:
        wildcard_refused = (
            'DJANGO_ALLOWED_HOSTS must list the real hostname(s) when DJANGO_DEBUG '
            'is off — "*" turns Host-header validation off.'
        )
        raise ImproperlyConfigured(wildcard_refused)
else:
    ALLOWED_HOSTS = (
        ['localhost', '127.0.0.1', '[::1]', 'testserver']
        if DEBUG
        else ['fiber-backend-wml3.onrender.com']
    )

# Same rule for the key: a host that forgot it must refuse to start rather than
# run on a value every reader of this repository knows. Development and the
# test suite keep a throwaway key so a checkout and CI need no setup; a
# deployed process (DEBUG off, not `manage.py test`) does not.
if not SECRET_KEY:
    if DEBUG or _TEST_RUN:
        SECRET_KEY = 'django-insecure-development-only-not-for-deployment'
    else:
        missing_secret = (
            'DJANGO_SECRET_KEY is not set. It signs the JWT access/refresh tokens '
            'and the emailed permit action links, so a default would make both '
            'forgeable by anyone with the source.'
        )
        raise ImproperlyConfigured(missing_secret)


# Application definition

INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'rest_framework',
    # Revocation: needed for the logout route and for ROTATE_REFRESH_TOKENS /
    # BLACKLIST_AFTER_ROTATION below. Without it an issued refresh token cannot
    # be withdrawn, so a lost phone stays signed in for its full 30 days.
    'rest_framework_simplejwt.token_blacklist',
    'corsheaders',
    'users',
    'projects',
    'assignments',
    'ftth_hld',
    'ftth_lld',
    'permits',
    'survey',
    'notifications',
    # Supervision-only models (evidence photos today): kept in its own app so the
    # design stages never import it, and so the whole app can be pointed at its
    # own schema or deployment later.
    'supervision',
]

MIDDLEWARE = [
    'corsheaders.middleware.CorsMiddleware',
    'django.middleware.security.SecurityMiddleware',
    # Refuses an oversized photo upload on CONTENT_LENGTH, before DRF parses the
    # multipart body to a temp file.
    'config.upload_limits.RequestBodyLimitMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'config.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ],
        },
    },
]

WSGI_APPLICATION = 'config.wsgi.application'


# Database
# https://docs.djangoproject.com/en/6.0/ref/settings/#databases

# ---------------------------------------------------------------------------
# Database configuration
# ---------------------------------------------------------------------------
# Production: uses two remote PostgreSQL databases (business + GIS) on Zeabur.
# Local dev:   uses a single local Docker PostGIS with gis + business schemas.
#              Switch by setting FTTH_DB=local or uncommenting the local block.
# ---------------------------------------------------------------------------

if os.getenv('FTTH_DB', '').lower() in ('local', 'dev', 'docker'):
    # Local development — share Docker PostGIS with the FastAPI engine.
    # The Docker postgis service runs on localhost:5432 with database "ftth".
    # Django creates its tables in the "business" schema (search_path order).
    # The FastAPI engine uses the "gis" schema for spatial tables.
    # PASSWORD may legitimately be None (no password) — hence Any values.
    DATABASES: dict[str, Any] = {
        'default': {
            'ENGINE': 'django.db.backends.postgresql',
            'NAME': os.getenv('PGDATABASE', 'ftth'),
            'USER': os.getenv('PGUSER', 'ftth'),
            'PASSWORD': os.getenv('PGPASSWORD', 'ftth'),
            'HOST': os.getenv('PGHOST', 'localhost'),
            'PORT': os.getenv('PGPORT', '5432'),
            'OPTIONS': {'options': '-c search_path=business,public'},
        },
    }
else:
    # Production — cloud PostgreSQL with business + gis schemas.
    # Every credential below comes from the environment (.env locally, the
    # service's env when deployed); none of it is defaulted — see PGPASSWORD.
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.postgresql',
            'NAME': os.getenv('PGDATABASE', 'zeabur'),
            'USER': os.getenv('PGUSER', 'root'),
            # From the environment only (.env locally, the host's env when
            # deployed) -- no committed fallback. docs/DEPLOY.md, "No credential
            # fallback, and a bounded database connect".
            'PASSWORD': os.getenv('PGPASSWORD'),
            'HOST': os.getenv('PGHOST', '91.98.18.217'),
            'PORT': os.getenv('PGPORT', '32467'),
            # Remote database: bound the connect so a stall cannot pin a worker
            # (and the liveness probe that shares it). docs/DEPLOY.md, "No
            # credential fallback, and a bounded database connect".
            'OPTIONS': {
                'options': '-c search_path=business,public',
                'connect_timeout': 5,
            },
        },
    }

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

AUTH_USER_MODEL = 'users.User'

# Internationalization
# https://docs.djangoproject.com/en/6.0/topics/i18n/

LANGUAGE_CODE = 'en-us'

TIME_ZONE = 'UTC'

USE_I18N = True

USE_TZ = True


# Static files (CSS, JavaScript, Images)
# https://docs.djangoproject.com/en/6.0/howto/static-files/

STATIC_URL = 'static/'

# collectstatic had no target directory, so a container build could not gather
# the admin/DRF assets. Pinned explicitly for deploy.
STATIC_ROOT = BASE_DIR / 'staticfiles'

# WhiteNoise serves the collected static files straight from gunicorn, so the
# container needs no separate web server or CDN for /static/.
# CompressedStaticFilesStorage (not the Manifest variant) is used on purpose:
# the manifest variant hard-fails the build if a template references a missing
# file, which would make deploys brittle for a repo this size.
STORAGES = {
    'default': {
        'BACKEND': 'django.core.files.storage.FileSystemStorage',
    },
    'staticfiles': {
        'BACKEND': 'whitenoise.storage.CompressedStaticFilesStorage',
    },
}

# Development never runs collectstatic, so WhiteNoise would warn about the
# missing STATIC_ROOT on every boot. Autorefresh makes it read through the app
# finders instead. It evaluates to False in production (DEBUG=false), where it
# serves the collected STATIC_ROOT as normal.
WHITENOISE_AUTOREFRESH = DEBUG

# Media files (user uploads)
MEDIA_URL = '/media/'
MEDIA_ROOT = BASE_DIR / 'media'

# ── Evidence media (supervision photos) ──────────────────────────────────────
# Rows stay in PostgreSQL; only the bytes move (INTEGRATION_PLAN.md §6.2). With
# EVIDENCE_S3_BUCKET set they go to any S3-compatible bucket — Cloudflare R2 by
# default, since evidence is read far more often than written and R2 charges no
# egress. Left empty they stay on local disk, so dev and CI need no credentials.
#
# On R2 the endpoint is the account's r2.cloudflarestorage.com host and the
# region is `auto`; B2, Wasabi, S3 and MinIO each want their own pair. The full
# list of variables is in docs/DEPLOY.md.
EVIDENCE_S3_BUCKET = os.getenv('EVIDENCE_S3_BUCKET', '')
EVIDENCE_S3_ENDPOINT_URL = os.getenv('EVIDENCE_S3_ENDPOINT_URL', '')
EVIDENCE_S3_REGION = os.getenv('EVIDENCE_S3_REGION', 'auto')
EVIDENCE_S3_ACCESS_KEY_ID = os.getenv('EVIDENCE_S3_ACCESS_KEY_ID', '')
EVIDENCE_S3_SECRET_ACCESS_KEY = os.getenv('EVIDENCE_S3_SECRET_ACCESS_KEY', '')
# A CDN/public bucket domain (e.g. https://media.example.com); unset means the
# API hands out short-lived presigned URLs instead of public links.
EVIDENCE_PUBLIC_BASE_URL = os.getenv('EVIDENCE_PUBLIC_BASE_URL', '')

EVIDENCE_PRESIGN_SECONDS = int(os.getenv('EVIDENCE_PRESIGN_SECONDS', '3600'))
# Per-file cap, checked before the bytes are read in full.
EVIDENCE_MAX_BYTES = int(os.getenv('EVIDENCE_MAX_BYTES', str(10 * 1024 * 1024)))
# The largest body a photo endpoint may receive: one gallery batch of maximal
# photos, plus multipart overhead. Spans have no photo-count cap, so a gallery
# grows one request at a time; this still bounds any single request.
MAX_PHOTO_UPLOAD_BYTES = int(os.getenv('MAX_PHOTO_UPLOAD_BYTES', str(21 * EVIDENCE_MAX_BYTES)))

# CORS Configuration
CORS_ALLOW_CREDENTIALS = True

# Set CORS_ALLOW_ALL_ORIGINS=true in the environment if you want to allow any origin (dev only).
CORS_ALLOW_ALL_ORIGINS = os.getenv('CORS_ALLOW_ALL_ORIGINS', 'false').lower() == 'true'

CORS_ALLOWED_ORIGINS = [
    # The admin/engineer UI's GitLab Pages home.  It is the origin
    # fibre-fe deploys to, so a preflight from it must not depend on a host
    # env var being set correctly: leaving it out is what made every browser
    # call fail while both services were healthy.  `EXTRA_CORS_ORIGINS`
    # below stays the mechanism for a host that moves.
    'https://fibre-fe-98f8e0.gitlab.io',
    # The survey app's Render deployment.  Its web bundle is baked with this
    # backend's host, so this is the origin its browser calls come from.
    # Committing it keeps a redeploy from depending on EXTRA_CORS_ORIGINS being
    # set correctly in the platform dashboard -- the failure that already cost
    # the GitLab Pages origin above.
    'https://fibre-survey-web.onrender.com',
    'http://localhost:3000',
    # The same frontend served on the loopback address. Opening the UI at
    # 127.0.0.1:3000 while the API is called as localhost:8000 is a different
    # origin, and without this entry every login and page load failed the
    # preflight while both services were up.
    'http://127.0.0.1:3000',
    'http://localhost:8081',
    'http://127.0.0.1:8081',
]

# Extra browser origins supplied at deploy time (comma-separated), so moving
# the frontend to a new host needs an env var rather than a code change.
CORS_ALLOWED_ORIGINS += [
    o.strip() for o in os.getenv('EXTRA_CORS_ORIGINS', '').split(',') if o.strip()
]

# Allow any https *.zeabur.app subdomain (future frontend/other services on
# Zeabur).  Explicit origins above still take precedence for non-Zeabur domains.
CORS_ALLOWED_ORIGIN_REGEXES = [
    r'^https://[a-z0-9-]+\.zeabur\.app$',
]

# A package download is a 200 with a valid ZIP even when half its contract is
# missing, so the X-Package-* response headers are the only warning the reader
# gets.  The browser can only read them if they are exposed: without this list
# a cross-origin fetch sees an empty header set and the UI stays silent about
# the same gap the archive reports in PACKAGE_REPORT.txt.
CORS_EXPOSE_HEADERS = [
    'X-Package-Complete',
    'X-Package-Bundled',
    'X-Package-Missing',
    'X-Package-Missing-Names',
]

CSRF_TRUSTED_ORIGINS = [
    # Same origin as above: a cross-origin POST from the Pages UI is rejected
    # by CSRF before it reaches a view unless it is trusted here too.
    'https://fibre-fe-98f8e0.gitlab.io',
    'https://fibre-survey-web.onrender.com',
    'http://localhost:3000',
    'http://127.0.0.1:3000',
    'http://localhost:8081',
]

# Extra CSRF-trusted origins at deploy time (comma-separated).
CSRF_TRUSTED_ORIGINS += [
    o.strip() for o in os.getenv('EXTRA_CSRF_TRUSTED_ORIGINS', '').split(',') if o.strip()
]

# REST Framework + JWT Config
REST_FRAMEWORK = {
    'DEFAULT_AUTHENTICATION_CLASSES': (
        'rest_framework_simplejwt.authentication.JWTAuthentication',
    ),
    'DEFAULT_PERMISSION_CLASSES': ('rest_framework.permissions.IsAuthenticated',),
}

SIMPLE_JWT = {
    'ACCESS_TOKEN_LIFETIME': timedelta(hours=12),
    # Refresh must OUTLIVE the access token — it is the renewal credential.
    # 30 days = "stay logged in on the survey device for a month", with the
    # 401→refresh path in apiFetch renewing the 12h access token silently.
    'REFRESH_TOKEN_LIFETIME': timedelta(days=30),
    'AUTH_HEADER_TYPES': ('Bearer',),
    # Every refresh issues a new token and retires the old one, so a leaked
    # refresh token stops working as soon as the real client renews — and
    # `POST /api/users/logout/` can withdraw one immediately.
    'ROTATE_REFRESH_TOKENS': True,
    'BLACKLIST_AFTER_ROTATION': True,
}


# ---------------------------------------------------------------------------
# Email — permit review notifications (permits/notifications.py)
# ---------------------------------------------------------------------------
# Degrades rather than fails, like every other permit integration (see
# `.env.example`): with no credentials the messages are printed to the console
# instead of reaching for the network, and with no PERMIT_NOTIFY_EMAIL nobody
# is emailed at all. Local development therefore needs nothing configured.
#
# Three transports, chosen from the environment in this order:
#
# * RESEND_API_KEY set -> the HTTPS email API (config.email_backend).
#   Render's free plan refuses outbound SMTP on 25/465/587, which is why the
#   deployed service failed every send with `OSError: [Errno 101] Network is
#   unreachable` while the same Gmail credential worked locally. Port 443 is
#   not blocked, so this is the deployed transport.
# * EMAIL_HOST_USER set -> SMTP (a Gmail *app password* in development; Gmail
#   rejects the account password).
# * neither -> console backend: the message is printed, not sent.
_RESEND_API_KEY = os.getenv('RESEND_API_KEY', '').strip()
_EMAIL_HOST_USER = os.getenv('EMAIL_HOST_USER', '')
EMAIL_HOST = os.getenv('EMAIL_HOST', 'smtp.gmail.com')
EMAIL_PORT = int(os.getenv('EMAIL_PORT', '587'))
EMAIL_USE_TLS = os.getenv('EMAIL_USE_TLS', 'true').lower() == 'true'
EMAIL_HOST_USER = _EMAIL_HOST_USER
EMAIL_HOST_PASSWORD = os.getenv('EMAIL_HOST_PASSWORD', '')
# A stalled SMTP handshake (or HTTP call) must not pin a worker (same reasoning
# as the bounded database connect above).
EMAIL_TIMEOUT = int(os.getenv('EMAIL_TIMEOUT', '20'))
# Resend's API key, read by config.email_backend.ResendEmailBackend.
RESEND_API_KEY = _RESEND_API_KEY
# Sender. Resend requires a verified domain in the From; onboarding@resend.dev
# works without one but only delivers to the Resend account's own address.
# Gmail instead refuses a From that is not the authenticated account (or a
# verified alias), so there the authenticated address is the sender.
DEFAULT_FROM_EMAIL = os.getenv(
    'DEFAULT_FROM_EMAIL',
    'onboarding@resend.dev'
    if _RESEND_API_KEY
    else (_EMAIL_HOST_USER or 'ftth-permits@localhost'),
)
# HTTPS first: a key means a host that cannot open an SMTP port still emails.
# Smtp only once a credential exists — an unconfigured host prints instead of
# failing on a rejected connection.
EMAIL_BACKEND = os.getenv(
    'EMAIL_BACKEND',
    'config.email_backend.ResendEmailBackend'
    if _RESEND_API_KEY
    else (
        'django.core.mail.backends.smtp.EmailBackend'
        if _EMAIL_HOST_USER
        else 'django.core.mail.backends.console.EmailBackend'
    ),
)

# Who gets the permit review notifications (comma-separated for more than one
# reviewer). Empty = the whole notification layer is inert.
PERMIT_NOTIFY_EMAIL = os.getenv('PERMIT_NOTIFY_EMAIL', '')
# Absolute, publicly reachable base URL of THIS backend — the one-click
# Approve/Reject links in an email are opened from a mail client, which cannot
# resolve 127.0.0.1.  The deployed Render host is committed here for the same
# reason as PERMITS_TRACKER_URL below: an email link that only works when a
# host env var was remembered is a broken link, and a reviewer opening the
# mail from a phone cannot reach 127.0.0.1 at all.  Set it to '' on a host that
# must not carry the buttons (they then degrade to tracker links), or override
# it when the backend moves.  Under DEBUG an explicitly empty value still
# falls back to http://localhost:8000 for local testing.
PERMITS_PUBLIC_BASE_URL = os.getenv(
    'PERMITS_PUBLIC_BASE_URL', 'https://fibre-backend-wml3.onrender.com'
)
# The planner UI, linked from every notification email. The public Pages host
# is committed here for the same reason it is in CORS_ALLOWED_ORIGINS: a link
# that only works when a host env var is set correctly is a broken link.
PERMITS_TRACKER_URL = os.getenv(
    'PERMITS_TRACKER_URL', 'https://fibre-fe-98f8e0.gitlab.io/ftth-permits.html'
)
# How long an emailed Approve/Reject link stays usable (default 14 days).
PERMIT_ACTION_TOKEN_MAX_AGE = int(os.getenv('PERMIT_ACTION_TOKEN_MAX_AGE', str(60 * 60 * 24 * 14)))

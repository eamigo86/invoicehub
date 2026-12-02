"""Django settings, fully driven by environment variables.

A dotenv file is read when present; its path defaults to .env at the project root and can be
overridden with the ENV_FILE variable.
"""

import os
from pathlib import Path

import environ  # type: ignore[import-untyped]

from config.mail import build_mailers
from core.roles import validate_role_name

BASE_DIR = Path(__file__).resolve().parent.parent

env = environ.Env()
_env_file = Path(os.environ.get("ENV_FILE", BASE_DIR / ".env"))
if _env_file.is_file():
    environ.Env.read_env(_env_file)

SECRET_KEY: str = env("SECRET_KEY")
DEBUG: bool = env.bool("DEBUG", default=False)
ALLOWED_HOSTS: list[str] = env.list("ALLOWED_HOSTS", default=[])

DATABASES = {"default": env.db("DATABASE_URL")}
DATABASES["default"]["ENGINE"] = "tenancy.db_backend"
DATABASES["default"]["ATOMIC_REQUESTS"] = True
DATABASE_APP_ROLE: str = validate_role_name(env("DATABASE_APP_ROLE", default="invoicehub_app"))
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

CELERY_BROKER_URL: str = env("CELERY_BROKER_URL", default="redis://localhost:6390/0")

# Off by default: remitmatch alpha accuracy was measured on synthetic data only, so every
# proposal waits in the review queue until a deployment opts in.
RECONCILIATION_AUTO_APPLY: bool = env.bool("RECONCILIATION_AUTO_APPLY", default=False)

# AI assistant (RFC 0006). The key comes only from the environment; without it LLM calls fail
# with a clear error and the rest of the app works.
OPENROUTER_BASE_URL: str = env("OPENROUTER_BASE_URL", default="https://openrouter.ai/api/v1")
OPENROUTER_API_KEY: str = env("OPENROUTER_API_KEY", default="")
LLM_CHEAP_MODEL: str = env("LLM_CHEAP_MODEL", default="anthropic/claude-haiku-5.5")
LLM_CAPABLE_MODEL: str = env("LLM_CAPABLE_MODEL", default="anthropic/claude-sonnet-5.5")
# OpenRouter answers from this model, within the same request, when the chosen one fails. Another
# vendor, with tools and structured outputs; empty turns the fallback off.
LLM_FALLBACK_MODEL: str = env("LLM_FALLBACK_MODEL", default="google/gemini-3.8-flash")
# Models asked for JSON-schema output; any other model receives the schema in a system message.
# The fallback gets the request of the chosen model, so it has to support JSON-schema output too.
LLM_STRUCTURED_OUTPUT_MODELS: list[str] = env.list(
    "LLM_STRUCTURED_OUTPUT_MODELS",
    default=[LLM_CHEAP_MODEL, LLM_CAPABLE_MODEL, LLM_FALLBACK_MODEL],
)
# Monthly caps in millionths of a dollar, like LLMCall.cost_micros. Once this month's (UTC) spend
# reaches either cap, model calls are refused; the global cap protects the public demo.
LLM_TENANT_MONTHLY_BUDGET_MICROS: int = env.int(
    "LLM_TENANT_MONTHLY_BUDGET_MICROS", default=5_000_000
)
LLM_GLOBAL_MONTHLY_BUDGET_MICROS: int = env.int(
    "LLM_GLOBAL_MONTHLY_BUDGET_MICROS", default=50_000_000
)

CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.redis.RedisCache",
        # A different Redis database than the Celery broker.
        "LOCATION": env("CACHE_URL", default="redis://localhost:6390/1"),
    }
}
GRAPHIQL_TOKEN: str = env("GRAPHIQL_TOKEN", default="")
# Demo only. The public read-only token that the GraphiQL page at /graphiql/ sends; empty turns
# the page off. seed_demo creates the matching token for the demo tenant.
GRAPHQL_RATE_LIMIT_PER_MINUTE: int = env.int("GRAPHQL_RATE_LIMIT_PER_MINUTE", default=600)

MAILERS = build_mailers(env("EMAIL_URL", default="consolemail://"))
DEFAULT_FROM_EMAIL: str = env("DEFAULT_FROM_EMAIL", default="InvoiceHub <no-reply@localhost>")

INSTALLED_APPS = [
    "unfold",
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.postgres",  # ArrayField of tenancy.ApiToken
    "allauth",
    "allauth.account",
    "django_graphex",
    "core",
    "tenancy",
    "accounts",
    "billing",
    "reconciliation",
    "assistant",
    "api",
    "web",
]

AUTH_USER_MODEL = "accounts.User"

AUTHENTICATION_BACKENDS = [
    "django.contrib.auth.backends.ModelBackend",
    "allauth.account.auth_backends.AuthenticationBackend",
]

# allauth: email and password only; the username stays on the model and allauth fills it in.
ACCOUNT_LOGIN_METHODS = {"email"}
ACCOUNT_SIGNUP_FIELDS = ["email*", "password1*", "password2*"]
ACCOUNT_EMAIL_VERIFICATION = "mandatory"
ACCOUNT_UNIQUE_EMAIL = True
LOGIN_REDIRECT_URL = "web:dashboard"

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "tenancy.middleware.TenantMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "allauth.account.middleware.AccountMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "core.context_processors.allauth_unfold_context",
                "web.context_processors.active_tenant",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
# The Docker image builds the Tailwind CSS into this directory, outside /app so that the Compose
# bind mount of the repository does not hide it. It exists only inside the image; local runs
# without Docker skip it and use a static/css/app.css built by hand.
BUILT_STATIC_DIR = Path(env("BUILT_STATIC_DIR", default="/opt/invoicehub-static"))
STATICFILES_DIRS = [BASE_DIR / "static", *([BUILT_STATIC_DIR] if BUILT_STATIC_DIR.is_dir() else [])]
STATIC_ROOT = BASE_DIR / "staticfiles"

# Uploaded and generated files (invoice PDFs). Local disk for now; GCS comes with the infra slice.
MEDIA_ROOT = Path(env("MEDIA_ROOT", default=str(BASE_DIR / "media")))
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
}

UNFOLD = {
    "SITE_TITLE": "InvoiceHub",
    "SITE_HEADER": "InvoiceHub",
    "SITE_URL": "/tenants/",
    "SITE_DROPDOWN": [{"icon": "swap_horiz", "title": "Switch tenant", "link": "/tenants/"}],
}

DJANGO_GRAPHEX = {
    "SCHEMA": "api.schema.schema",
    "DEFAULT_PAGE_SIZE": 50,
    "MAX_PAGE_SIZE": 100,
    # Depth: the deepest path of the schema is five levels (invoices, results, allocations,
    # results, payment), so 6 leaves one level of slack. Cost: graphex charges 1 for each object
    # or list field and 1 for each requested row, and multiplies what a page selects by its size,
    # so the RFC overdue-invoices shape with customer, lines and allocations costs 15,302 for a
    # page of 50 and 30,602 for a full page of 100. The budget fits the full page and refuses two
    # aliased copies (61,204), and caps id-only aliased full pages at 346 (34,600 rows).
    "MAX_QUERY_DEPTH": 6,
    "MAX_QUERY_COST": 35_000,
}

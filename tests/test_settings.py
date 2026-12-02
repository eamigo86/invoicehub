"""Settings are driven by the environment, proven in clean subprocesses."""

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DUMP = (
    "import json, django; from django.conf import settings; "
    "print(json.dumps({'db': settings.DATABASES['default'], 'debug': settings.DEBUG, "
    "'role': settings.DATABASE_APP_ROLE, 'tz': settings.TIME_ZONE, 'tzon': settings.USE_TZ, "
    "'user_model': settings.AUTH_USER_MODEL, 'mailers': settings.MAILERS, "
    "'graphiql': settings.GRAPHIQL_TOKEN, 'static': settings.STATICFILES_DIRS, "
    "'llm': [settings.OPENROUTER_BASE_URL, settings.OPENROUTER_API_KEY, settings.LLM_CHEAP_MODEL, "
    "settings.LLM_CAPABLE_MODEL, settings.LLM_STRUCTURED_OUTPUT_MODELS, "
    "settings.LLM_FALLBACK_MODEL], "
    "'budget': [settings.LLM_TENANT_MONTHLY_BUDGET_MICROS, "
    "settings.LLM_GLOBAL_MONTHLY_BUDGET_MICROS]}, default=str))"
)


def run_settings(extra: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """Load the settings in a subprocess without any dotenv file.

    Args:
        extra: Environment variables to expose to the subprocess.

    Returns:
        The completed process with captured text output.
    """
    env = {
        "PATH": os.environ["PATH"],
        "ENV_FILE": "/nonexistent/.env",
        "DJANGO_SETTINGS_MODULE": "config.settings",
        **extra,
    }
    return subprocess.run(
        [sys.executable, "-c", DUMP],
        env=env,
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )


def test_values_come_from_environment() -> None:
    """Database, debug flag and app role are parsed from environment variables."""
    result = run_settings(
        {
            "SECRET_KEY": "k",
            "DEBUG": "true",
            "DATABASE_URL": "postgres://u:p@dbhost:6543/mydb",
            "DATABASE_APP_ROLE": "custom_role",
            "EMAIL_URL": "smtp://mailhost:2525",
        }
    )
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    db = data["db"]
    assert (db["NAME"], db["USER"], db["HOST"], str(db["PORT"])) == ("mydb", "u", "dbhost", "6543")
    assert data["debug"] is True
    assert data["role"] == "custom_role"
    assert (data["tz"], data["tzon"]) == ("UTC", True)
    assert data["user_model"] == "accounts.User"
    assert data["mailers"]["default"]["OPTIONS"] == {"host": "mailhost", "port": 2525}


def test_defaults_when_optional_values_missing() -> None:
    """Debug defaults to off and the app role to invoicehub_app."""
    result = run_settings({"SECRET_KEY": "k", "DATABASE_URL": "postgres://u:p@h:1/d"})
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert data["debug"] is False
    assert data["role"] == "invoicehub_app"
    assert data["graphiql"] == ""


def test_graphiql_token_comes_from_the_environment() -> None:
    """GRAPHIQL_TOKEN is read from the environment and is empty by default, which hides GraphiQL."""
    result = run_settings(
        {"SECRET_KEY": "k", "DATABASE_URL": "postgres://u:p@h:1/d", "GRAPHIQL_TOKEN": "ih_demo"}
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["graphiql"] == "ih_demo"


def test_llm_settings_default_to_no_key_two_models_and_a_fallback() -> None:
    """Without a key LLM calls fail clearly; both models and the fallback get JSON-schema output."""
    result = run_settings({"SECRET_KEY": "k", "DATABASE_URL": "postgres://u:p@h:1/d"})
    assert result.returncode == 0, result.stderr
    base_url, key, cheap, capable, structured, fallback = json.loads(result.stdout)["llm"]
    assert base_url == "https://openrouter.ai/api/v1"
    assert key == ""
    assert (cheap, capable) == ("anthropic/claude-haiku-5.5", "anthropic/claude-sonnet-5.5")
    assert fallback == "google/gemini-3.8-flash"
    assert structured == [cheap, capable, fallback]


def test_llm_budgets_default_to_five_and_fifty_dollars() -> None:
    """The monthly caps are in millionths of a dollar: 5 per tenant and 50 for the platform."""
    result = run_settings({"SECRET_KEY": "k", "DATABASE_URL": "postgres://u:p@h:1/d"})
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["budget"] == [5_000_000, 50_000_000]


def test_llm_budgets_come_from_the_environment() -> None:
    """Both monthly caps are read from the environment as integers."""
    result = run_settings(
        {
            "SECRET_KEY": "k",
            "DATABASE_URL": "postgres://u:p@h:1/d",
            "LLM_TENANT_MONTHLY_BUDGET_MICROS": "123",
            "LLM_GLOBAL_MONTHLY_BUDGET_MICROS": "456",
        }
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["budget"] == [123, 456]


def test_llm_settings_come_from_the_environment() -> None:
    """The endpoint, key, models, structured-output list and fallback come from the environment."""
    result = run_settings(
        {
            "SECRET_KEY": "k",
            "DATABASE_URL": "postgres://u:p@h:1/d",
            "OPENROUTER_BASE_URL": "http://gateway.test/v1",
            "OPENROUTER_API_KEY": "test-key-not-real",
            "LLM_CHEAP_MODEL": "vendor/small",
            "LLM_CAPABLE_MODEL": "vendor/large",
            "LLM_STRUCTURED_OUTPUT_MODELS": "vendor/a,vendor/b",
            "LLM_FALLBACK_MODEL": "vendor/backup",
        }
    )
    assert result.returncode == 0, result.stderr
    llm = json.loads(result.stdout)["llm"]
    assert llm == [
        "http://gateway.test/v1",
        "test-key-not-real",
        "vendor/small",
        "vendor/large",
        ["vendor/a", "vendor/b"],
        "vendor/backup",
    ]


def test_missing_secret_key_fails() -> None:
    """Without SECRET_KEY the settings refuse to load."""
    result = run_settings({"DATABASE_URL": "postgres://u:p@h:1/d"})
    assert result.returncode != 0
    assert "ImproperlyConfigured" in result.stderr


def test_env_file_override_is_read(tmp_path: Path) -> None:
    """ENV_FILE points the settings at a dotenv file whose values are used.

    Args:
        tmp_path: Temporary directory provided by pytest.
    """
    dotenv = tmp_path / "custom.env"
    dotenv.write_text(
        "SECRET_KEY=from-file\nDATABASE_URL=postgres://u:p@filehost:1/filedb\nDEBUG=1\n"
    )
    env = {
        "PATH": os.environ["PATH"],
        "ENV_FILE": str(dotenv),
        "DJANGO_SETTINGS_MODULE": "config.settings",
    }
    result = subprocess.run(
        [sys.executable, "-c", DUMP],
        env=env,
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert data["db"]["HOST"] == "filehost"
    assert data["debug"] is True


def test_the_built_css_directory_is_served_only_when_it_exists(tmp_path: Path) -> None:
    """The image-built CSS directory joins STATICFILES_DIRS when present, so local runs skip it.

    Args:
        tmp_path: Temporary directory standing in for the directory of the image.
    """
    base = {"SECRET_KEY": "k", "DATABASE_URL": "postgres://u:p@h:1/d"}
    absent = run_settings({**base, "BUILT_STATIC_DIR": str(tmp_path / "missing")})
    present = run_settings({**base, "BUILT_STATIC_DIR": str(tmp_path)})
    assert absent.returncode == 0, absent.stderr
    assert present.returncode == 0, present.stderr
    assert json.loads(absent.stdout)["static"] == [str(ROOT / "static")]
    assert json.loads(present.stdout)["static"] == [str(ROOT / "static"), str(tmp_path)]

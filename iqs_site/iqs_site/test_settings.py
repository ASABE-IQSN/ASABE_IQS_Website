"""Settings for running tests without MySQL, Redis or the shared dev database.

    python manage.py test --settings=iqs_site.test_settings
"""
import os

for _k in ("DB_NAME", "DB_USER", "DB_PASSWORD", "DB_HOST", "DB_PORT", "DJANGO_SECRET_KEY",
           "EMAIL_HOST_USER", "EMAIL_HOST_PASSWORD", "APIURL"):
    os.environ.setdefault(_k, "test")

from .settings import *  # noqa: E402,F401,F403

DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}}
CACHES = {"default": {"BACKEND": "django.core.cache.backends.dummy.DummyCache"}}
# It saves page views from a thread of its own, which locks the tests' shared SQLite database
# at random moments.
MIDDLEWARE = [m for m in MIDDLEWARE if m != "iqs_site.middleware.PageViewMiddleware"]  # noqa: F405
CELERY_TASK_ALWAYS_EAGER = True
ALLOWED_HOSTS = ["*"]
LOGGING = {"version": 1, "disable_existing_loggers": False}
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.InMemoryStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
}
TEST_RUNNER = "iqs_site.test_runner.LegacyTablesRunner"


class _NoMigrations:
    """Build tables straight from the models; the legacy ones have no migrations."""

    def __contains__(self, app):
        return True

    def __getitem__(self, app):
        return None


MIGRATION_MODULES = _NoMigrations()

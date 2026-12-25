from django.apps import apps
from django.test.runner import DiscoverRunner


class LegacyTablesRunner(DiscoverRunner):
    """Also create tables for the unmanaged legacy models in the test DB."""

    def setup_test_environment(self, **kwargs):
        for model in apps.get_models():
            model._meta.managed = True
        super().setup_test_environment(**kwargs)

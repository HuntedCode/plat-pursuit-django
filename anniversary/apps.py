from django.apps import AppConfig


class AnniversaryConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'anniversary'
    verbose_name = 'Anniversary'

    def ready(self):
        from . import campaign  # noqa: F401 -- registers the signal that drops the cached homepage card

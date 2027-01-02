from django.apps import AppConfig


class GuestbookConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'guestbook'
    verbose_name = 'Anniversary guestbook'

    def ready(self):
        from . import signals  # noqa: F401 -- hides and erases signatures when the account or PSN profile changes

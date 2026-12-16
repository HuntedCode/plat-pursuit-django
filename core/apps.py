from django.apps import AppConfig


class CoreConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "core"

    def ready(self):
        # Every process loads this app (web, worker, crons), so this is where uncaught exceptions and
        # command output stop printing email addresses. The logging side is the formatter in LOGGING.
        from plat_pursuit.logging_filters import install_command_output_redaction, install_exception_hooks
        install_exception_hooks()
        install_command_output_redaction()

# The admin app config lives in `core/admin_apps.py`, NOT here. Django treats every AppConfig
# subclass in an `apps` module as a candidate default, so importing `AdminConfig` to subclass it
# made this module declare two and refuse to load.

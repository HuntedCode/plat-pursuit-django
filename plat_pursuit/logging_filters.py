"""What reaches the server logs: bot noise is dropped, and email addresses never get through.

`SuppressBotMagnet405` drops log records whose only signal value is "a botnet exists," keeping the
console focused on records that can actually drive incident response or product decisions.

`RedactingFormatter`, `install_exception_hooks` and `install_command_output_redaction` are the last line of the logging rule in
docs/guides/security.md: our own code logs ids, not addresses (tests/engine/test_log_privacy.py holds
it to that), and these catch what our code does not write itself, such as a database error whose
detail quotes the address, or an exception from a library.
"""
import functools
import inspect
import logging
import re
import sys
import threading
import traceback

#: An email address, plain or URL-encoded. Loose on purpose: redacting something that only looks like
#: an address costs nothing, and missing a real one is the failure this exists to prevent. Every part is
#: bounded (the lengths an address may have), so a long token in a line cannot make the search slow.
EMAIL_PATTERN = re.compile(
    r'[\w.%+-]{1,64}(?:@|%40)[\w-]{1,63}(?:\.[\w-]{1,63}){0,8}\.[A-Za-z]{2,24}'
)
REDACTED_EMAIL = '[email]'


def redact_emails(text):
    """`text` with every email address replaced by REDACTED_EMAIL."""
    if '@' not in text and '%40' not in text:
        return text   # the common case, and no search at all
    return EMAIL_PATTERN.sub(REDACTED_EMAIL, text)


class RedactingFormatter(logging.Formatter):
    """Redacts the FINAL text of a record: the message, its arguments and any traceback.

    Redacting `record.msg` in a filter would miss the arguments of a %-style call and the traceback,
    which the formatter adds afterwards; a database duplicate-key error quotes the address there.
    """

    def format(self, record):
        return redact_emails(super().format(record))


def _write_redacted_traceback(header, exc_type, exc_value, exc_traceback):
    text = ''.join(traceback.format_exception(exc_type, exc_value, exc_traceback))
    sys.stderr.write(redact_emails(header + text))


def _excepthook(exc_type, exc_value, exc_traceback):
    """An exception nobody caught, in a command or a script: Python prints it without logging."""
    _write_redacted_traceback('', exc_type, exc_value, exc_traceback)


def _thread_excepthook(args):
    """The same for a thread (the TokenKeeper worker runs several). SystemExit stays silent, as by default."""
    if args.exc_type is SystemExit:
        return
    name = args.thread.name if args.thread is not None else 'unknown'
    _write_redacted_traceback(f'Exception in thread {name}:\n', args.exc_type, args.exc_value, args.exc_traceback)


def install_exception_hooks():
    """Make uncaught exceptions print redacted. Called once from CoreConfig.ready, in every process."""
    sys.excepthook = _excepthook
    threading.excepthook = _thread_excepthook


#: Set on a command's OutputWrapper when what it writes should be redacted.
REDACT_ATTRIBUTE = '_pp_redact'


def _redacting(write):
    @functools.wraps(write)
    def redacted_write(self, msg='', style_func=None, ending=None):
        if isinstance(msg, str) and getattr(self, REDACT_ATTRIBUTE, False):
            msg = redact_emails(msg)
        return write(self, msg, style_func, ending)
    redacted_write.redacts = True
    return redacted_write


def is_project_command(command):
    """A command from this project's own code, not from Django or an installed library."""
    from pathlib import Path

    from django.conf import settings
    path = Path(inspect.getfile(type(command))).resolve()
    if {'site-packages', 'dist-packages'} & set(path.parts):
        return False
    return path.is_relative_to(Path(settings.BASE_DIR).resolve())


def _marking(init):
    @functools.wraps(init)
    def marking_init(self, *args, **kwargs):
        init(self, *args, **kwargs)
        setattr(self.stderr, REDACT_ATTRIBUTE, True)
        setattr(self.stdout, REDACT_ATTRIBUTE, is_project_command(self))
    marking_init.marks_output = True
    return marking_init


def install_command_output_redaction():
    """Make management-command output redacted. Called once from CoreConfig.ready, in every process.

    `self.stdout.write` and `self.stderr.write` bypass logging, and Render stores what crons print. An
    exception's text there (`Failed: {exc}`) can quote an address, and so can the `CommandError` Django
    prints itself (through the command's stderr).

    What is redacted: everything our own commands write, and what any command writes to stderr. What is
    NOT: the stdout of Django's and libraries' commands, because it can be data (`dumpdata` writes every
    address in the users table, and a backup must keep them). Django creates the wrappers itself, so the
    write method is wrapped on the class and each command marks its own two wrappers when it is made.
    """
    from django.core.management.base import BaseCommand, OutputWrapper
    if not getattr(OutputWrapper.write, 'redacts', False):
        OutputWrapper.write = _redacting(OutputWrapper.write)
    if not getattr(BaseCommand.__init__, 'marks_output', False):
        BaseCommand.__init__ = _marking(BaseCommand.__init__)


# Bot-magnet URLs: paths that scripted scanners spray with method-mismatched
# requests dozens of times per minute. Each one is a known-rejected route
# (405 / 404) so the warning carries no diagnostic value.
#
# Patterns:
#   /accounts/confirm-email/   -> allauth's keyless verification-sent landing
#                                 page (GET only). Bots POST hoping to bypass
#                                 the <key> requirement.
#   /xmlrpc.php                -> WordPress pingback / brute-force probe; we
#                                 don't run WordPress.
#   /wp-login.php, /wp-admin*  -> WordPress login probes; ditto.
BOT_MAGNET_405_PATTERN = re.compile(
    r'Method Not Allowed \([A-Z]+\): /'
    r'(accounts/confirm-email/|xmlrpc\.php|wp-login\.php|wp-admin)',
    re.IGNORECASE,
)


class SuppressBotMagnet405(logging.Filter):
    """Drop 405-Method-Not-Allowed warnings on known bot-magnet URLs.

    Narrow on purpose: only swallows the specific message pattern Django emits
    from `django.request` when a request hits a route with the wrong method on
    one of the URLs in BOT_MAGNET_405_PATTERN. Everything else (real 405s on
    real endpoints, 500s, debug output) flows through untouched.
    """

    def filter(self, record):
        return not BOT_MAGNET_405_PATTERN.search(record.getMessage())

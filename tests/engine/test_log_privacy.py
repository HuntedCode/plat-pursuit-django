"""Member email addresses never reach the server logs (docs/guides/security.md, "The logging rule").

Two layers, tested separately:

1. OUR CODE writes ids, not addresses. A scan of the source fails when text that goes to a log, to a
   command's output, into an exception message or into a variable is built from an email value, or
   from a whole user object (`str(user)` IS the address: USERNAME_FIELD is "email"). The few places
   that may show an address to the person who already has it (a staff toast, an admin message) are
   listed, with the reason, in ALLOWED.
2. WHAT LEAVES ANYWAY is redacted at the end: the console formatter redacts the final text of every
   record, tracebacks included, and uncaught exceptions and command output print redacted. That catches
   what our code does not write itself, such as a database error quoting the address.
"""
import ast
import io
import logging
import sys
import threading

import pytest
from django.conf import settings
from django.core.management.base import BaseCommand

from plat_pursuit import logging_filters
from plat_pursuit.logging_filters import REDACTED_EMAIL, RedactingFormatter, SuppressBotMagnet405, redact_emails
from tests.engine._tree import source_files

ADDRESS = 'jo.hunter+psn@example.co.uk'

LOG_METHODS = {'debug', 'info', 'warning', 'warn', 'error', 'exception', 'critical', 'log'}

#: Where an address may be formatted into text, as `(file, enclosing function)`: shown only to the
#: person who already has it, never logged.
ALLOWED = {
    ('api/subscription_admin_views.py', 'post'): 'the staff toast after a force deactivate names the member',
    ('notifications/models.py', '__str__'): 'admin display of a notification',
    ('users/models.py', '__str__'): 'admin display of a subscription period',
    ('users/admin.py', 'resend_confirmation_email'): 'admin message to the staff member who clicked',
    ('users/views.py', 'fix_signup_address'): 'prefills the sign-up form for the visitor who typed it',
    ('core/management/commands/test_email_system.py', 'handle'): 'echoes the address staff typed on the command line',
    ('challenges/management/commands/delete_challenge.py', '_find'): '`user` is the PSN name given with --user',
}


def _is_email_name(name):
    """`email`, `user_email`, `to_emails`, `email_address`... but not a count or a settings constant."""
    if name.isupper():
        return False   # DEFAULT_FROM_EMAIL, ALERT_EMAIL: our own addresses
    lowered = name.lower()
    return lowered in ('email', 'emails', 'email_address') or lowered.endswith(('_email', '_emails'))


def _is_user_object(node):
    """`user`, `request.user`, `created_by_user`: formatting one prints its email."""
    tail = node.id if isinstance(node, ast.Name) else node.attr if isinstance(node, ast.Attribute) else ''
    return tail == 'user' or tail.endswith('_user')


#: Calls whose result says nothing about the address: `len(to_emails)` is a count.
HARMLESS_CALLS = {'len', 'bool', 'int', 'type', 'id', 'hash'}


def _email_values(node):
    """The email-named values whose CONTENT ends up in the text.

    Only the value itself counts: `user.email` and `to_emails[0]` do, but `email_address.pk` (an id)
    and `len(to_emails)` (a count) do not. A method call on an address still does (`email.lower()`).
    """
    if isinstance(node, ast.Name):
        if _is_email_name(node.id):
            yield node.id
    elif isinstance(node, ast.Attribute):
        if _is_email_name(node.attr):
            yield node.attr
    elif isinstance(node, ast.Subscript):
        yield from _email_values(node.value)
        yield from _email_key(node.slice)   # row['email']
    elif isinstance(node, ast.Call):
        func = node.func
        if isinstance(func, ast.Name) and func.id in HARMLESS_CALLS:
            return
        if isinstance(func, ast.Attribute) and func.attr == 'get' and node.args:
            yield from _email_key(node.args[0])   # recipient.get('email')
        if isinstance(func, ast.Attribute):
            yield from _email_values(func.value)
        for arg in list(node.args) + [k.value for k in node.keywords]:
            yield from _email_values(arg)
    else:
        for child in ast.iter_child_nodes(node):
            yield from _email_values(child)


def _email_key(node):
    """A dict key that names an address: `'email'`, `'to_email'`."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str) and _is_email_name(node.value):
        yield node.value


def _formatted(node):
    """The expressions an f-string, a %-format or a .format() call turns into text."""
    if isinstance(node, ast.JoinedStr):
        return [v.value for v in node.values if isinstance(v, ast.FormattedValue)]
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod) and isinstance(node.left, ast.Constant):
        return [node.right]
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == 'format'
            and isinstance(node.func.value, ast.Constant)):
        return list(node.args) + [k.value for k in node.keywords]
    return []


def _writes_text(call):
    """A log call, a print, or a command writing its output."""
    func = call.func
    if isinstance(func, ast.Name):
        return func.id == 'print'
    if not isinstance(func, ast.Attribute):
        return False
    if func.attr in LOG_METHODS:
        target = func.value
        base = target.id if isinstance(target, ast.Name) else getattr(target, 'attr', '')
        return 'log' in base.lower()
    return func.attr == 'write' and isinstance(func.value, ast.Attribute) and func.value.attr in ('stdout', 'stderr')


def offences(source, rel='<source>'):
    """Every place in `source` that turns an address into text, as `rel:line: why`, minus ALLOWED."""
    tree = ast.parse(source)
    found = []

    def visit(node, function):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            function = node.name
        if (rel, function) not in ALLOWED:
            # Any text built from an address, whatever it is for: a label written later still leaks.
            for expr in _formatted(node):
                names = sorted(set(_email_values(expr)))
                if names:
                    found.append(f'{rel}:{node.lineno}: formats {", ".join(names)}')
            # A whole user object formatted into logged text, or an address passed as a %s argument.
            if isinstance(node, ast.Call) and _writes_text(node):
                for arg in node.args:
                    # Nested too: self.stdout.write(self.style.ERROR(f"{user}")).
                    for sub in ast.walk(arg):
                        for expr in _formatted(sub) or ([sub] if sub is arg else []):
                            if _is_user_object(expr):
                                found.append(f'{rel}:{node.lineno}: writes a user object (its str() is the email)')
                for arg in node.args:
                    # Formatted text is reported above; this is an address passed as it is.
                    if not _formatted(arg) and any(True for _ in _email_values(arg)):
                        found.append(f'{rel}:{node.lineno}: passes an address as a log argument')
            if isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call):
                for arg in node.exc.args:
                    for expr in _formatted(arg):
                        if _is_user_object(expr):
                            found.append(f'{rel}:{node.lineno}: puts a user object in an exception message')
        for child in ast.iter_child_nodes(node):
            visit(child, function)

    visit(tree, None)
    return found


# ── 1. our code ──────────────────────────────────────────────────────────────────────────────────────────

def test_no_code_turns_an_address_into_text():
    found = []
    for path, rel in source_files('*.py', skip_dirs={'tests', 'migrations'}):
        found += offences(path.read_text(encoding='utf-8'), rel)
    assert not found, ('Write the user id instead (docs/guides/security.md, "The logging rule"):\n'
                       + '\n'.join(found))


def test_every_allowed_place_still_exists():
    """An entry for a function that moved or was renamed would quietly allow nothing, or the wrong thing."""
    functions = {}
    for path, rel in source_files('*.py', skip_dirs={'tests', 'migrations'}):
        if any(rel == allowed_rel for allowed_rel, _ in ALLOWED):
            functions[rel] = {n.name for n in ast.walk(ast.parse(path.read_text(encoding='utf-8')))
                              if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    missing = [f'{rel} {fn}' for rel, fn in ALLOWED if fn not in functions.get(rel, set())]
    assert not missing, f'ALLOWED names functions that do not exist: {missing}'


@pytest.mark.parametrize('line', [
    'logger.info(f"Sent to {user.email}")',
    'logger.info("Sent to %s", user.email)',
    'logger.exception("Failed for %s" % to_email)',
    'logger.info("Sent to {}".format(email))',
    'logger.warning(f"Skipping {user}")',
    'log.error(f"Skipping {request.user}")',
    'print(f"{customer_email}")',
    'self.stdout.write(f"  {user.email} done")',
    'self.stderr.write(f"Failed for {recipient_emails}")',
    'label = f"{user.email} ({psn})"',
    'raise CommandError(f"No access for {user}")',
    'raise ValueError("No member %s" % member.email)',
    'logger.exception(f"Failed for {recipient.get(\'email\')}")',
    'logger.info(f"Sent to {row[\'to_email\']}")',
    'self.stdout.write(self.style.ERROR(f"Failed for {user}"))',
    'self.stdout.write(user.email)',
    'logger.info(to_emails)',
])
def test_the_scan_catches_each_way_an_address_gets_out(line):
    assert offences(f'def handle():\n    {line}\n'), line


@pytest.mark.parametrize('line', [
    'logger.info(f"Sent to user {user.pk}")',
    'logger.info(f"{emails_sent} emails sent, {email_count} queued")',
    'logger.info(f"From {settings.DEFAULT_FROM_EMAIL}")',
    'logger.info(f"Profile {profile.psn_username} synced")',
    'send_mail(subject, body, to=[user.email])',
    'EmailService.send_html_email(subject="Hi", to_emails=[user.email])',
    'logger.info(f"{len(row[\'email\'])} characters, settings {data.get(\'email_opt_in\')}")',
    'self.stdout.write(self.style.SUCCESS(f"Done for user {user.pk}"))',
])
def test_the_scan_leaves_ids_counts_and_sending_alone(line):
    assert not offences(f'def handle():\n    {line}\n'), line


def test_an_allowed_place_is_allowed_only_in_its_own_function():
    source = 'def post():\n    return f"Deactivated {user.email}"\n\ndef other():\n    return f"{user.email}"\n'
    found = offences(source, 'api/subscription_admin_views.py')
    assert len(found) == 1 and ':5:' in found[0]


# ── 2. what leaves anyway ────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize('text, expected', [
    (ADDRESS, REDACTED_EMAIL), ('Jo.Hunter@Example.COM', REDACTED_EMAIL), ('jo%40example.com', REDACTED_EMAIL),
    (f'<{ADDRESS}>', f'<{REDACTED_EMAIL}>'), (f'Key (email)=({ADDRESS})', f'Key (email)=({REDACTED_EMAIL})'),
])
def test_addresses_are_redacted(text, expected):
    assert redact_emails(f'before {text} after') == f'before {expected} after'


def test_ordinary_text_is_left_alone():
    text = 'user 42 synced 3 games in 1.5s at 12:00, see /accounts/login/?next=/ (v2.1)'
    assert redact_emails(text) == text


def _record(msg, args=(), exc_info=None):
    return logging.LogRecord('users', logging.ERROR, __file__, 1, msg, args, exc_info)


def test_the_formatter_redacts_arguments_and_tracebacks():
    """A database duplicate-key error quotes the address in its detail; it arrives in the traceback."""
    try:
        raise ValueError(f'duplicate key value violates unique constraint\nDETAIL: Key (email)=({ADDRESS})')
    except ValueError:
        exc_info = sys.exc_info()
    formatter = RedactingFormatter('{levelname} {name} {message}', style='{')
    out = formatter.format(_record('Signup failed for %s', (ADDRESS,), exc_info))
    assert ADDRESS not in out
    assert out.count(REDACTED_EMAIL) == 2 and 'Traceback' in out


def _our_consoles():
    """The handlers settings.LOGGING made (pytest adds its own capture handlers beside them)."""
    handlers = logging.getLogger().handlers + logging.getLogger('django').handlers
    return [h for h in handlers if isinstance(h, logging.StreamHandler)
            and any(isinstance(f, SuppressBotMagnet405) for f in h.filters)]


def test_every_console_handler_redacts():
    """The root handler and the `django` logger's own: both must use the formatter, or one route stays open."""
    consoles = _our_consoles()
    assert consoles and all(isinstance(h.formatter, RedactingFormatter) for h in consoles)


def test_every_configured_handler_uses_the_redacting_formatter():
    """A handler added to LOGGING later must not print unredacted lines."""
    formatters = settings.LOGGING['formatters']
    for name, handler in settings.LOGGING['handlers'].items():
        formatter = formatters.get(handler.get('formatter'), {})
        assert formatter.get('class') == 'plat_pursuit.logging_filters.RedactingFormatter', name


def test_redaction_stays_fast_on_long_lines():
    """It runs under the handler lock, so a slow search would stall every thread's logging."""
    import time
    lines = ['a' * 40_000, 'x@' + 'a.a.' * 10_000, 'b' * 40_000 + '@example.com', ('jo%40' + 'c' * 60) * 500]
    started = time.perf_counter()
    for line in lines:
        redact_emails(line)
    assert time.perf_counter() - started < 1


class _OurCommand(BaseCommand):
    """Defined in this project's code, so it counts as one of ours."""


def test_our_command_output_is_redacted():
    """self.stdout.write bypasses logging, and Render stores what crons print (an SMTP error quotes the address)."""
    out, err = io.StringIO(), io.StringIO()
    command = _OurCommand(stdout=out, stderr=err)
    command.stdout.write(f'Failed for user 42: refused {ADDRESS}')
    command.stderr.write(f'Refused {ADDRESS}')
    for stream in (out, err):
        assert ADDRESS not in stream.getvalue() and REDACTED_EMAIL in stream.getvalue()


def test_redacted_output_keeps_its_form():
    """Styling and line endings pass through unchanged; only the address changes."""
    out = io.StringIO()
    command = _OurCommand(stdout=out)
    command.stdout.write('3 sent', ending='')
    command.stdout.write(' / done', style_func=str.upper)
    assert out.getvalue() == '3 sent / DONE\n'


@pytest.mark.django_db
def test_a_library_commands_data_is_left_alone():
    """dumpdata writes every address in the users table to stdout, and a backup must keep them. Its errors
    (stderr) are still redacted."""
    from django.core.management.commands.dumpdata import Command as DumpData

    from tests.factories import UserFactory
    UserFactory(email=ADDRESS)
    out, err = io.StringIO(), io.StringIO()
    command = DumpData(stdout=out, stderr=err)
    command.run_from_argv(['manage.py', 'dumpdata', 'users.customuser'])
    assert ADDRESS in out.getvalue()
    command.stderr.write(f'Refused {ADDRESS}')
    assert ADDRESS not in err.getvalue()
    assert not logging_filters.is_project_command(command) and logging_filters.is_project_command(_OurCommand())


@pytest.mark.django_db   # run_from_argv closes the database connections afterwards
def test_a_command_error_prints_redacted(capsys):
    """Django prints a CommandError itself, through its own OutputWrapper, so the excepthook never sees it."""
    from django.core.management.base import BaseCommand, CommandError

    class Failing(BaseCommand):
        def handle(self, *args, **options):
            raise CommandError(f'No account for {ADDRESS}')

    with pytest.raises(SystemExit) as exit_:
        Failing().run_from_argv(['manage.py', 'failing'])
    assert exit_.value.code == 1, 'the failure exit status is kept'
    err = capsys.readouterr().err
    assert ADDRESS not in err and f'CommandError: No account for {REDACTED_EMAIL}' in err


def test_an_uncaught_exception_still_exits_with_failure():
    """In a real process: the hook changes what is printed, never the exit status a cron reports."""
    import subprocess
    script = ('from plat_pursuit.logging_filters import install_exception_hooks\n'
              'install_exception_hooks()\n'
              f'raise ValueError("No account for {ADDRESS}")\n')
    run = subprocess.run([sys.executable, '-c', script], cwd=settings.BASE_DIR, capture_output=True, text=True,
                         timeout=60)
    assert run.returncode == 1
    assert 'Traceback' in run.stderr and f'ValueError: No account for {REDACTED_EMAIL}' in run.stderr
    assert ADDRESS not in run.stderr


def test_a_logged_exception_reaches_the_console_redacted(monkeypatch):
    """End to end, through the configured handler: what Render would store."""
    handler = _our_consoles()[0]
    stream = io.StringIO()
    monkeypatch.setattr(handler, 'stream', stream)
    try:
        raise RuntimeError(f'Stripe refused the customer {ADDRESS}')
    except RuntimeError:
        logging.getLogger('users.services.subscription_service').exception('Job failed for %s', ADDRESS)
    out = stream.getvalue()
    assert 'Job failed' in out and ADDRESS not in out and REDACTED_EMAIL in out


def test_both_hooks_are_installed_at_startup(monkeypatch):
    """CoreConfig.ready runs in every process. (pytest swaps the thread hook per test, so this asks ready itself.)"""
    from django.apps import apps
    monkeypatch.setattr(sys, 'excepthook', sys.__excepthook__)
    monkeypatch.setattr(threading, 'excepthook', threading.__excepthook__)
    from django.core.management.base import OutputWrapper
    monkeypatch.setattr(OutputWrapper, 'write', getattr(OutputWrapper.write, '__wrapped__', OutputWrapper.write))
    monkeypatch.setattr(BaseCommand, '__init__', getattr(BaseCommand.__init__, '__wrapped__', BaseCommand.__init__))
    apps.get_app_config('core').ready()
    assert sys.excepthook is logging_filters._excepthook
    assert threading.excepthook is logging_filters._thread_excepthook
    assert getattr(OutputWrapper.write, 'redacts', False), 'command output is redacted'
    assert getattr(BaseCommand.__init__, 'marks_output', False), 'each command marks its own output'


def test_uncaught_exceptions_print_redacted(capsys):
    try:
        raise RuntimeError(f'No member {ADDRESS}')
    except RuntimeError:
        sys.excepthook(*sys.exc_info())
    err = capsys.readouterr().err
    assert 'RuntimeError' in err and ADDRESS not in err and REDACTED_EMAIL in err


def _thread_died(exc):
    try:
        raise exc
    except BaseException:
        exc_type, exc_value, exc_traceback = sys.exc_info()
    thread = threading.Thread(name='sync-worker-1')
    logging_filters._thread_excepthook(threading.ExceptHookArgs((exc_type, exc_value, exc_traceback, thread)))


def test_a_thread_that_dies_prints_redacted(capsys):
    _thread_died(RuntimeError(f'No member {ADDRESS}'))
    err = capsys.readouterr().err
    assert 'Exception in thread sync-worker-1' in err and 'RuntimeError' in err
    assert ADDRESS not in err and REDACTED_EMAIL in err


def test_a_thread_that_exits_stays_quiet(capsys):
    _thread_died(SystemExit(0))
    assert capsys.readouterr().err == ''

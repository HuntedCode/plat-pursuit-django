"""Is this database ready for the guestbook? For `check_guestbook` and for the switches, which cannot be turned on while anything is wrong.

IT ONLY LOOKS. Nothing here writes, and the command runs it in a transaction the database itself keeps read-only.

IT TRUSTS NO SINGLE SIGN. `showmigrations` says what the code knows about, so it leaves out records of an earlier draft, and it says nothing about
what is really there: a record without tables, tables without a record, a link that was restored but does not work. So the records and
the objects are both read, and anything that is not exactly one of the two states below is a problem. Columns and links are compared in full. Of the
other rules, which no draft and no restore changes, it is the name that counts and that it is in force: PostgreSQL words the same rule differently from
version to version, and a false alarm would stop a good deploy.

| Stage    | Passes when                                                                                                     |
|----------|-----------------------------------------------------------------------------------------------------------------|
| `before` | There is no record and no object of the guestbook at all. Or it is already installed, and `after` passes        |
| `after`  | The one record, exactly these tables, columns and rules, nothing else, and the four links that erase with the account, working |
"""
from django.apps import apps
from django.conf import settings
from django.db import connection

MIGRATION = '0001_guestbook'

_ACCOUNT = 'FOREIGN KEY ({}) REFERENCES {}(id) ON DELETE CASCADE'


def _links():
    """The four, by name: (table, definition). Written out again here and not read from the migration: what is checked is what the database has."""
    accounts = apps.get_model(settings.AUTH_USER_MODEL)._meta.db_table
    return {
        'guestbook_preview_goes_with_account': ('guestbook_openpreview', _ACCOUNT.format('user_id', accounts)),
        'guestbook_signature_goes_with_account': ('guestbook_signature', _ACCOUNT.format('user_id', accounts)),
        'guestbook_report_goes_with_account': ('guestbook_signaturereport', _ACCOUNT.format('reporter_id', accounts)),
        'guestbook_report_goes_with_signature': ('guestbook_signaturereport', _ACCOUNT.format('signature_id', 'guestbook_signature')),
    }


def _rows(sql, params=()):
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        return cursor.fetchall()


def _records():
    """Every record of a guestbook migration, known to this code or not. None if the database keeps no such records."""
    if _rows("SELECT to_regclass('django_migrations')")[0][0] is None:
        return None
    return [name for name, in _rows("SELECT name FROM django_migrations WHERE app = 'guestbook' ORDER BY id")]


def _objects():
    """Everything called guestbook-something in any schema, as (kind, name). Triggers of ours on other tables too."""
    return _rows("""
        SELECT CASE WHEN c.relkind IN ('r', 'p', 'v', 'm', 'f') THEN 'table' ELSE 'index or sequence' END, c.oid::regclass::text
          FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
         WHERE c.relname LIKE 'guestbook%%' AND n.nspname !~ '^(pg_|information_schema$)' AND c.relkind <> 'c'
        UNION ALL SELECT 'function', p.oid::regprocedure::text FROM pg_proc p WHERE p.proname LIKE 'guestbook%%'
        UNION ALL SELECT 'trigger', t.tgname || ' on ' || t.tgrelid::regclass::text FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid
                   WHERE NOT t.tgisinternal AND (t.tgname LIKE 'guestbook%%' OR c.relname LIKE 'guestbook%%')
        UNION ALL SELECT 'type', y.oid::regtype::text FROM pg_type y WHERE y.typname LIKE 'guestbook%%' AND y.typtype IN ('e', 'd')
        ORDER BY 1, 2""")


def _listed(items):
    return ', '.join(items)


def is_installed():
    return bool(_records())


def before():
    """What stands in the way of `migrate`. Empty if nothing does."""
    records, objects = _records(), _objects()
    if records is None:
        return ['This database keeps no record of migrations. Is it the right one?']
    if records == [MIGRATION]:
        return after()
    problems = []
    if records:
        problems.append(f'Records of other guestbook migrations: {_listed(records)}.')
    if objects:
        problems.append(f'Left over from another version: {_listed(f"{kind} {name}" for kind, name in objects)}.')
    return problems


def after():
    """What is not as the migration leaves it. Empty if the guestbook can be used."""
    records, objects = _records(), _objects()
    if records != [MIGRATION]:
        return [f'The records of guestbook migrations should be {MIGRATION} and nothing else. They are: {_listed(records or ["none"])}.']
    tables = {model._meta.db_table: model for model in apps.get_app_config('guestbook').get_models()}
    found = {name for kind, name in objects if kind == 'table'}
    problems = [f'There is no table {name}.' for name in sorted(set(tables) - found)]
    if strays := [f'{kind} {name}' for kind, name in objects if kind != 'index or sequence' and not (kind == 'table' and name in tables)]:
        problems.append(f'Left over from another version: {_listed(strays)}.')
    for name in sorted(set(tables) & found):
        problems += _columns(tables[name]) + _rules(tables[name])
    return problems + (_erasing() if set(tables) <= found else [])


def _columns(model):
    table = model._meta.db_table
    there = {(name, kind, not_null) for name, kind, not_null in _rows(
        'SELECT attname, format_type(atttypid, atttypmod), attnotnull FROM pg_attribute '
        'WHERE attrelid = %s::regclass AND attnum > 0 AND NOT attisdropped', [table])}
    wanted = {(field.column, field.db_type(connection).replace('varchar', 'character varying'), not field.null) for field in model._meta.local_fields}
    return [f'The columns of {table} differ: {_listed(sorted({name for name, *_ in there ^ wanted}))}.'] if there != wanted else []


def _rules(model):
    """The promises the database keeps by itself, such as that a closed signature has no words left. Names, and that each is really in force."""
    table = model._meta.db_table
    working = {name for name, in _rows(
        'SELECT conname FROM pg_constraint WHERE conrelid = %s::regclass AND convalidated UNION '
        'SELECT indexrelid::regclass::text FROM pg_index WHERE indrelid = %s::regclass AND indisvalid AND indisready', [table, table])}
    known = {rule.name for rule in [*model._meta.constraints, *model._meta.indexes]}
    limits = {name for name, in _rows(
        "SELECT conname FROM pg_constraint WHERE conrelid = %s::regclass AND contype IN ('c', 'u', 'x') UNION "
        'SELECT c.relname FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid WHERE i.indrelid = %s::regclass AND i.indisunique AND NOT i.indisprimary',
        [table, table])}
    of_columns = {f'{table}_{field.column}_check' for field in model._meta.local_fields if field.db_check(connection)}
    problems = []
    if missing := known - working:
        problems.append(f'Missing or not in force on {table}: {_listed(sorted(missing))}.')
    if extra := limits - known - of_columns:
        problems.append(f'Rules nobody expects on {table}: {_listed(sorted(extra))}.')
    return problems


def _erasing():
    """Deleting an account erases what it wrote, by these four links and no others. The definition names the column, the account table and what
    happens on deletion, and says so if the link is unchecked or only looks at the end. What does the erasing is a trigger that
    the database makes for each link, which a restore can leave switched off."""
    wanted = _links()
    there = {name: (table, definition) for name, table, definition in _rows(
        "SELECT conname, conrelid::regclass::text, pg_get_constraintdef(oid) FROM pg_constraint WHERE contype = 'f' AND (conrelid IN "
        "(SELECT oid FROM pg_class WHERE relname LIKE 'guestbook%%') OR confrelid IN (SELECT oid FROM pg_class WHERE relname LIKE 'guestbook%%'))")}
    problems = [f'The link {name} on {table} is missing or different, so deleting an account may not erase everything.'
                for name, (table, definition) in sorted(wanted.items()) if there.get(name) != (table, definition)]
    if extra := sorted(set(there) - set(wanted)):
        problems.append(f'Links nobody expects: {_listed(extra)}.')
    off = _rows("SELECT DISTINCT c.conname FROM pg_trigger t JOIN pg_constraint c ON c.oid = t.tgconstraint "
                "WHERE c.conname = ANY(%s) AND t.tgenabled NOT IN ('O', 'A') ORDER BY 1", [list(wanted)])
    return problems + [f'The link {name} is switched off, so deleting an account does not erase everything.' for name, in off]


def standing():
    """For the last line of the check: (accepting, showing, live signatures, how many would be public with Showing on)."""
    from . import rules
    from .models import GuestbookSettings, Signature
    switches = GuestbookSettings.load()
    return switches.accepting, switches.showing, Signature.objects.live().count(), rules.publishable()


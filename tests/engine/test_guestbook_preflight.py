"""`check_guestbook`: may the migration run, and did it leave everything that erases? Each way a database can be wrong is made for real here, and has to be
found. It says READY only for the two states it knows."""
import re
from pathlib import Path

import pytest
from django.conf import settings
from django.core.management import CommandError, call_command
from django.db import DatabaseError, connection, transaction

from guestbook import preflight
from guestbook.models import GuestbookSettings, OpenPreview, Signature, SignatureReport
from tests.engine.test_guestbook import owner  # noqa: F401 -- a fixture
from tests.engine.test_guestbook_races import uninstalled, who  # noqa: F401 -- fixtures
from tests.factories import UserFactory
from tests.guestbook_helpers import make_guestbook, member, placeholder_deadline, signature_by  # noqa: F401 -- a fixture
from trophies.models import Profile

REAL = pytest.mark.django_db(transaction=True, serialized_rollback=True)


def sql(statement, params=None):
    with connection.cursor() as cursor:
        cursor.execute(statement, params)


def _check(stage, capsys):
    """What it says, and whether it lets you go on."""
    try:
        call_command('check_guestbook', stage)
    except CommandError as error:
        return False, str(error)
    return True, capsys.readouterr().out


def _record(name):
    return f"INSERT INTO django_migrations (app, name, applied) VALUES ('guestbook', '{name}', now())"


# ── Before the migration ──────────────────────────────────────────────────────────────────────────────────────

@REAL
def test_a_database_that_never_had_it_is_ready_and_then_whole(uninstalled, capsys):  # noqa: F811
    ready, said = _check('before', capsys)
    assert ready and 'never installed here' in said
    ready, said = _check('after', capsys)
    assert not ready and 'They are: none.' in said, 'nobody serves it before the migration ran'
    call_command('migrate', 'guestbook', verbosity=0)
    for stage in ('before', 'after'):
        ready, said = _check(stage, capsys)
        assert ready and '0001_guestbook is installed, whole' in said


OURS = "CREATE FUNCTION {} RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NULL; END $$"
LEFT_BEHIND = {
    'a record of an early draft, without anything else': ([_record('0002_watch_identity')], ["DELETE FROM django_migrations WHERE app = 'guestbook'"],
                                                          '0002_watch_identity'),
    'a record of the last draft, without its tables': ([_record('0001_time_capsule')], ["DELETE FROM django_migrations WHERE app = 'guestbook'"],
                                                       '0001_time_capsule'),
    'one table without a record': (['CREATE TABLE guestbook_identityversion (id int)'], ['DROP TABLE guestbook_identityversion'],
                                   'table guestbook_identityversion'),
    'a table in another schema': (['CREATE SCHEMA elsewhere', 'CREATE TABLE elsewhere.guestbook_signature (id int)'], ['DROP SCHEMA elsewhere CASCADE'],
                                  'table elsewhere.guestbook_signature'),
    'a function': ([OURS.format('guestbook_identity_changed()')], ['DROP FUNCTION guestbook_identity_changed()'], 'function guestbook_identity_changed()'),
    'a trigger on the accounts': ([OURS.format('placeholder()'), 'CREATE TRIGGER guestbook_account_deleted AFTER DELETE ON users_customuser FOR EACH ROW '
                                   'EXECUTE FUNCTION placeholder()'], ['DROP FUNCTION placeholder() CASCADE'],
                                  'trigger guestbook_account_deleted on users_customuser'),
}


@REAL
@pytest.mark.parametrize('left', LEFT_BEHIND)
def test_anything_an_earlier_draft_left_behind_stops_it(uninstalled, capsys, left):  # noqa: F811
    """`showmigrations` shows none of these: it lists only what the code knows. The migration refuses them by itself too."""
    made, undo, named = LEFT_BEHIND[left]
    for statement in made:
        sql(statement)
    try:
        ready, said = _check('before', capsys)
        assert not ready and named in said and 'Do not go on' in said
        tables = set(connection.introspection.table_names())
        with pytest.raises(DatabaseError, match='An earlier draft'):
            call_command('migrate', 'guestbook', verbosity=0)
        assert set(connection.introspection.table_names()) == tables
    finally:
        for statement in undo:
            sql(statement)
    assert _check('before', capsys)[0]


@pytest.mark.django_db
def test_a_database_without_records_of_migrations_is_the_wrong_one(capsys):
    sql('ALTER TABLE django_migrations RENAME TO renamed')
    ready, said = _check('before', capsys)
    assert not ready and 'Is it the right one?' in said
    assert not _check('after', capsys)[0]


# ── After it ──────────────────────────────────────────────────────────────────────────────────────────────────

ACCOUNT = 'FOREIGN KEY (user_id) REFERENCES users_customuser (id)'


def _again(table, name, definition):
    return f'ALTER TABLE {table} DROP CONSTRAINT {name}', f'ALTER TABLE {table} ADD CONSTRAINT {name} {definition}'


BROKEN = {
    'the record is the last draft\'s': (["UPDATE django_migrations SET name = '0001_time_capsule' WHERE app = 'guestbook'"], '0001_time_capsule'),
    'two records': ([_record('0003_erase_with_account')], '0003_erase_with_account'),
    'the same record twice': ([_record('0001_guestbook')], '0001_guestbook, 0001_guestbook'),
    'no record': (["DELETE FROM django_migrations WHERE app = 'guestbook'"], 'They are: none'),
    'a table is missing': (['DROP TABLE guestbook_openpreview'], 'no table guestbook_openpreview'),
    'one table too many': (['CREATE TABLE guestbook_identityversion (id int)'], 'table guestbook_identityversion'),
    'a column is missing': (['ALTER TABLE guestbook_signature DROP COLUMN recovery'], 'columns of guestbook_signature differ: recovery'),
    'a column too many': (['ALTER TABLE guestbook_signature ADD COLUMN profile_id int'], 'differ: profile_id'),
    'a column of another kind': (['ALTER TABLE guestbook_signature ALTER COLUMN question TYPE varchar(100)'], 'differ: question'),
    'closed words may stay': (['ALTER TABLE guestbook_signature DROP CONSTRAINT guestbook_closed_text_is_erased'], 'guestbook_closed_text_is_erased'),
    'a limit nobody made': (['ALTER TABLE guestbook_signature ADD CONSTRAINT shorter CHECK (length(text) < 50)'], 'nobody expects on guestbook_signature: shorter'),
    'an index that allows less': (['CREATE UNIQUE INDEX one_each ON guestbook_signature (user_id)'], 'nobody expects on guestbook_signature: one_each'),
    'two at once': (['DROP INDEX guestbook_one_live_signature'], 'guestbook_one_live_signature'),
    'a trigger of an earlier draft': ([OURS.format('guestbook_old()'), 'CREATE TRIGGER old AFTER DELETE ON guestbook_signature FOR EACH ROW EXECUTE FUNCTION '
                                       'guestbook_old()'], 'trigger old on guestbook_signature'),
    'a link that stops a deletion': (_again('guestbook_openpreview', 'guestbook_preview_goes_with_account', ACCOUNT), 'guestbook_preview_goes_with_account'),
    'a link that was never checked': (_again('guestbook_signature', 'guestbook_signature_goes_with_account', f'{ACCOUNT} ON DELETE CASCADE NOT VALID'),
                                      'guestbook_signature_goes_with_account'),
    'a link that leaves the row without its account': (_again('guestbook_signature', 'guestbook_signature_goes_with_account', f'{ACCOUNT} ON DELETE SET NULL'),
                                                       'guestbook_signature_goes_with_account'),
    'a link by another column': (_again('guestbook_signaturereport', 'guestbook_report_goes_with_account',
                                        'FOREIGN KEY (signature_id) REFERENCES users_customuser (id) ON DELETE CASCADE'), 'guestbook_report_goes_with_account'),
    'a fifth link': (['ALTER TABLE guestbook_signature ADD CONSTRAINT extra FOREIGN KEY (user_id) REFERENCES users_customuser (id)'], 'nobody expects: extra'),
    'deleting an account fires nothing': (['ALTER TABLE users_customuser DISABLE TRIGGER ALL'], 'guestbook_signature_goes_with_account is switched off'),
}


@pytest.mark.django_db
@pytest.mark.parametrize('how', BROKEN)
def test_anything_that_is_not_as_the_migration_left_it_stops_it(capsys, owner, how):  # noqa: F811
    """And nobody can switch the guestbook on meanwhile, whether or not anybody ran the command."""
    statements, named = BROKEN[how]
    for statement in statements:
        sql(statement)
    for stage in ('before', 'after'):
        if stage == 'before' and how == 'no record':
            named_now = 'Left over from another version'
        else:
            named_now = named
        ready, said = _check(stage, capsys)
        assert not ready and named_now in said
    page = owner.post('/admin/guestbook/guestbooksettings/add/', {'accepting': 'on', 'seen': ''})
    assert 'nothing can be switched on' in page.content.decode() and not GuestbookSettings.objects.exists()


@pytest.mark.django_db
@pytest.mark.parametrize('link', preflight._links())
def test_each_of_the_four_links_is_looked_at(capsys, link):
    table, _ = preflight._links()[link]
    sql(f'ALTER TABLE {table} DROP CONSTRAINT {link}')
    ready, said = _check('after', capsys)
    assert not ready and f'The link {link} on {table} is missing' in said


@pytest.mark.django_db
@pytest.mark.parametrize('left_on', [[], ['accepting'], ['showing']], ids=['both', 'showing alone', 'accepting alone'])
def test_switching_off_is_always_possible_and_back_on_is_not(owner, left_on):  # noqa: F811
    make_guestbook()
    url = '/admin/guestbook/guestbooksettings/1/change/'
    sql('ALTER TABLE guestbook_signature DROP CONSTRAINT guestbook_signature_goes_with_account')

    def save(names):
        seen = owner.get(url).context['adminform'].form.initial['seen']
        page = owner.post(url, {**dict.fromkeys(names, 'on'), 'seen': seen})
        switches = GuestbookSettings.load()
        return page.status_code, [name for name in ('accepting', 'showing') if getattr(switches, name)]
    assert save(left_on) == (302, left_on)
    assert save(['accepting', 'showing']) == (200, left_on)


@pytest.mark.django_db
def test_it_says_how_things_stand(capsys):
    make_guestbook(accepting=False)
    signature_by(member())
    signature_by(member('Placeholder-Two'), status='pending')
    ready, said = _check('after', capsys)
    assert ready and 'Accepting is off. Showing is on. Signatures waiting or approved: 2. Would be public with Showing on: 1.' in said


@REAL
@pytest.mark.parametrize('stage', ['before', 'after'])
def test_it_cannot_write_even_if_it_tried(who, stage, monkeypatch):  # noqa: F811
    from guestbook.management.commands import check_guestbook
    monkeypatch.setitem(check_guestbook.STAGES, stage, lambda: sql('DELETE FROM guestbook_guestbooksettings'))
    with pytest.raises(DatabaseError, match='read-only'):
        call_command('check_guestbook', stage)
    assert GuestbookSettings.objects.exists()
    monkeypatch.undo()
    call_command('check_guestbook', stage)
    with transaction.atomic():
        GuestbookSettings.load().save()      # and leaves nothing of that behind for what comes after


# ── While older code runs ─────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.django_db
def test_the_statement_for_withdrawing_by_hand_closes_that_one_and_nothing_else():
    """The one in the document, as it stands there."""
    make_guestbook()
    mine, other = member(), member('Placeholder-Two')
    signature, kept = signature_by(mine, text='Take it back.'), [signature_by(mine, n=4).pk, signature_by(other).pk]
    SignatureReport.objects.create(signature=signature, reporter=other.user, reason='spam')
    text = (Path(settings.BASE_DIR) / 'docs/features/anniversary-guestbook.md').read_text(encoding='utf-8')
    block = re.search(r'```sql\nBEGIN;\n(.*?)COMMIT;\n```', text, re.S)[1]
    for name, value in {'<account>': mine.user_id, '<entry>': 3}.items():
        assert name in block
        block = block.replace(name, str(value))
    sql(block)
    signature.refresh_from_db()
    assert (signature.status, signature.text, signature.shown_as) == ('withdrawn', '', '') and not SignatureReport.objects.exists()
    assert sorted(Signature.objects.live().values_list('pk', flat=True)) == sorted(kept)


@pytest.mark.django_db
def test_the_links_work_and_not_only_look_right():
    """What the check stands for, done once."""
    make_guestbook()
    mine, other = member(), member('Placeholder-Two')
    SignatureReport.objects.create(signature=signature_by(other), reporter=mine.user, reason='spam')
    SignatureReport.objects.create(signature=signature_by(mine), reporter=UserFactory(), reason='spam')
    OpenPreview.objects.create(user=mine.user, position=4)
    Profile.objects.filter(pk=mine.pk).update(user=None, is_linked=False)
    sql('DELETE FROM users_customuser WHERE id = %s', [mine.user.pk])
    assert Signature.objects.count() == 1 and not SignatureReport.objects.exists() and not OpenPreview.objects.exists()

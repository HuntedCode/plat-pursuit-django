"""What a member is told, what is logged and what happens to the session when deleting an account goes wrong: before the deletion is final, as it
becomes final, and after. On a real connection with real commits, because the difference between the last two is a commit.

Run with the guestbook switched off, never switched on, and on: none of it may depend on that."""
import logging

import pytest
from django.contrib.auth.signals import user_logged_out
from django.contrib.sessions.backends.db import SessionStore
from django.contrib.sessions.models import Session
from django.core.cache import cache
from django.db import DatabaseError, OperationalError, connection, transaction
from django.test import Client
from django.urls import reverse

from guestbook.models import GuestbookSettings, Signature
from tests.guestbook_helpers import make_guestbook, member, signature_by
from trophies.models import Profile
from users.models import CustomUser

pytestmark = pytest.mark.django_db(transaction=True, serialized_rollback=True)

UNDONE, KEPT = 'nothing has been deleted', 'your account is as it was'


@pytest.fixture(params=['never switched on', 'off', 'on'], autouse=True)
def switches(request):
    cache.clear()
    make_guestbook(accepting=request.param == 'on', showing=request.param == 'on')
    if request.param == 'never switched on':
        GuestbookSettings.objects.all().delete()


@pytest.fixture
def leaver():
    """A member who signed, signed in on two devices."""
    who = member()
    who.user.set_password('placeholder')
    who.user.save()
    signature_by(who, text='My own words.')
    return who


def _browser(user):
    client = Client(raise_request_exception=False)
    client.force_login(user)
    return client


def _leave(client):
    return client.post(reverse('settings'), {'action': 'delete_account', 'password': 'placeholder'})


def _is_gone(who):
    """All of it: the account, its signature, and nothing of it signed in."""
    gone = not CustomUser.objects.filter(pk=who.user.pk).exists()
    assert gone is not Signature.objects.exists(), 'the signature goes with the account, and only with it'
    assert Profile.objects.get(pk=who.pk).user_id == (None if gone else who.user.pk)
    return gone


#: An error can quote the row it stopped at. By name, because the log does show the line of code that raised it.
QUOTED = 'My own words.'


def _broken(*args, **kwargs):
    raise OperationalError(QUOTED)


def _said(caplog):
    """What the log says went wrong, which never holds what the database or the member said."""
    said = [record.getMessage() for record in caplog.records if record.levelno >= logging.ERROR and 'Account deletion' in record.getMessage()]
    assert 'My own words' not in caplog.text
    return said


def _ends_as_a_goodbye(client, response):
    assert response.status_code == 302 and response.url == reverse('account_deleted')
    page = client.get(response.url)
    assert page.status_code == 200 and not page.context['user'].is_authenticated
    assert UNDONE not in page.content.decode()
    assert client.get(reverse('settings')).status_code == 302, 'signed out'


# ── After it is final ─────────────────────────────────────────────────────────────────────────────────────────

def _a_receiver_fails(monkeypatch):
    def broken(**kwargs):
        raise RuntimeError(QUOTED)
    user_logged_out.connect(broken, weak=False, dispatch_uid='placeholder')
    return lambda: user_logged_out.disconnect(dispatch_uid='placeholder')


def _the_session_table_fails(monkeypatch):
    for name in ('delete', 'save'):
        monkeypatch.setattr(SessionStore, name, _broken)


@pytest.mark.parametrize('fault', [lambda m: m.setattr(SessionStore, 'delete', _broken), _the_session_table_fails, _a_receiver_fails],
                         ids=['the session stays', 'sessions cannot be written at all', 'something that listens for signing out'])
def test_a_deletion_that_is_final_is_never_called_undone(leaver, caplog, fault):
    """The account is gone. Signing its browser out is housekeeping, and cannot bring it back."""
    client, elsewhere = _browser(leaver.user), _browser(leaver.user)
    with pytest.MonkeyPatch.context() as patched:
        tidy = fault(patched)
        try:
            response = _leave(client)
        finally:
            tidy and tidy()
    assert _is_gone(leaver)
    assert client.cookies['sessionid'].value == '', 'the browser is told to forget the session'
    _ends_as_a_goodbye(client, response)
    assert elsewhere.get(reverse('settings')).status_code == 302, 'and no other device is signed in to it'
    said = _said(caplog)
    assert len(said) == 1 and 'DONE' in said[0] and str(leaver.user.pk) in said[0] and 'undone' not in said[0]


def test_a_session_left_behind_opens_nothing(leaver):
    client = _browser(leaver.user)
    key = client.cookies['sessionid'].value
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(SessionStore, 'delete', _broken)
        _leave(client)
    assert Session.objects.filter(pk=key).exists(), 'it could not be deleted'
    thief = Client()
    thief.cookies['sessionid'] = key
    assert thief.get(reverse('settings')).status_code == 302


def test_work_queued_for_after_the_commit_that_fails_does_not_undo_it_either(leaver, caplog, monkeypatch):
    unlink = Profile.unlink_user

    def unlink_and_queue(self):
        unlink(self)
        transaction.on_commit(_broken)
    monkeypatch.setattr(Profile, 'unlink_user', unlink_and_queue)
    client = _browser(leaver.user)
    response = _leave(client)
    assert _is_gone(leaver)
    _ends_as_a_goodbye(client, response)
    assert 'DONE' in _said(caplog)[0]


# ── As it becomes final ───────────────────────────────────────────────────────────────────────────────────────

def _commit(monkeypatch, really):
    """The connection is lost during the commit of the deletion. Whether the database did it is anybody's guess from the error."""
    commit = connection.commit

    def lost():
        monkeypatch.setattr(connection, 'commit', commit)
        if really:
            commit()
        raise OperationalError('server closed the connection unexpectedly')
    unlink = Profile.unlink_user

    def then_lose_it(self):
        unlink(self)
        monkeypatch.setattr(connection, 'commit', lost)
    monkeypatch.setattr(Profile, 'unlink_user', then_lose_it)


@pytest.mark.parametrize('really', [True, False], ids=['it was committed', 'it was not'])
def test_a_connection_lost_during_the_commit_is_looked_into(leaver, caplog, monkeypatch, really):
    _commit(monkeypatch, really)
    client = _browser(leaver.user)
    response = _leave(client)
    assert _is_gone(leaver) is really
    if really:
        _ends_as_a_goodbye(client, response)
        assert 'DONE' in _said(caplog)[0]
    else:
        page = client.get(response.url)
        assert UNDONE in page.content.decode() and page.context['user'] == leaver.user
        assert 'FAILED' in _said(caplog)[0]


@pytest.mark.parametrize('really', [True, False], ids=['it was committed', 'it was not'])
def test_when_nobody_can_tell_it_says_so_and_how_to_find_out(leaver, caplog, monkeypatch, really):
    from users.views import SettingsView
    _commit(monkeypatch, really)
    monkeypatch.setattr(SettingsView, '_is_gone', staticmethod(lambda pk: None))
    client = _browser(leaver.user)
    response = _leave(client)
    assert _is_gone(leaver) is really
    page = client.get(response.url, follow=True).content.decode()
    assert UNDONE not in page and 'could not confirm' in page
    assert ('name="login"' in page) is really, 'signed out if it was deleted, as the message says'
    assert 'UNCERTAIN' in _said(caplog)[0]


# ── Before it is final ────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize('error', [OperationalError, DatabaseError, RuntimeError])
def test_a_deletion_that_is_undone_keeps_the_member_signed_in_and_works_the_next_time(leaver, caplog, error):
    client = _browser(leaver.user)

    def fails(self):
        raise error(QUOTED)
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(CustomUser, 'delete', fails)
        response = _leave(client)
    assert not _is_gone(leaver) and response.url == reverse('settings')
    page = client.get(response.url)
    assert UNDONE in page.content.decode() and KEPT in page.content.decode() and page.context['user'] == leaver.user
    said = _said(caplog)
    assert len(said) == 1 and 'FAILED' in said[0] and error.__name__ in said[0]
    _ends_as_a_goodbye(client, _leave(client))
    assert _is_gone(leaver)


def test_an_account_that_goes_well_says_nothing_to_the_log(leaver, caplog):
    client, elsewhere = _browser(leaver.user), _browser(leaver.user)
    _ends_as_a_goodbye(client, _leave(client))
    assert _is_gone(leaver) and not _said(caplog)
    assert elsewhere.get(reverse('settings')).status_code == 302
    assert _leave(elsewhere).status_code == 302, 'a second press from another device is no error'

"""Making and signing a placeholder guestbook, for the guestbook tests. Nothing here is, or may become, campaign content."""
import datetime as dt
import re

import pytest

from anniversary.models import AnniversaryEntry
from guestbook import services
from guestbook.models import GuestbookSettings, Signature
from tests.anniversary_campaign import EASTERN, make_campaign, release
from tests.factories import ProfileFactory


#: The campaign these tests run is in 2032, so its last day is too. `test_guestbook_deadline.py` tests the real one.
CLOSES = dt.datetime(2032, 4, 1, tzinfo=EASTERN)


@pytest.fixture(autouse=True)
def placeholder_deadline(monkeypatch):
    monkeypatch.setattr('guestbook.rules.CLOSES_AT', CLOSES)


def question(n):
    return f'Placeholder question {n}?'


def address(n):
    return f'/anniversary/2027/guestbook/{n}/'


def set_switches(accepting=True, showing=True):
    switches = GuestbookSettings.load()
    switches.accepting, switches.showing = accepting, showing
    switches.save()
    return switches


def make_guestbook(**switches):
    """A finished campaign with a question on all nine entries, and both switches on."""
    rows = make_campaign()
    for n in rows:
        AnniversaryEntry.objects.filter(position=n).update(prompt=question(n))
    set_switches(**switches)
    return rows


def member(name='Placeholder-One', **fields):
    return ProfileFactory(**{'display_psn_username': name, 'psn_username': name.lower(), 'account_id': f'psn-{name.removeprefix("Placeholder-")}', **fields})


def signature_by(who, n=3, text='Placeholder answer.', **fields):
    """One written straight into the table, approved, for tests that are not about signing."""
    return Signature.objects.create(**{'user': who.user, 'position': n, 'attempt': 1, 'text': text, 'shown_as': who.display_psn_username,
                                       'signed_on': dt.date(2032, 3, 19), 'question': AnniversaryEntry.objects.get(position=n).prompt,
                                       'status': 'approved', 'consent_version': 1, 'consented_at': release(7), **fields})


def press(client, n, step, **data):
    return client.post(address(n), {'step': step, **data})


def hand_in(client, n, text='Placeholder answer.'):
    """Preview, tick, sign: the whole way a member goes."""
    seen = press(client, n, 'preview', text=text).context['preview']
    return press(client, n, 'agree', token=seen.token, agreed='yes')


def on_the_list(page, *signatures):
    """What ticking `signatures` on this page of the founder's list sends: each with the version its row showed."""
    shown = dict(re.findall(r'name="(reviewed-\d+)" value="([^"]*)"', page.content.decode()))
    return {'_selected_action': [s.pk for s in signatures]} | {name: shown[name] for s in signatures if (name := f'reviewed-{s.pk}') in shown}


def read_now(pk):
    """The version somebody reading the signature at this moment sees."""
    return Signature.objects.get(pk=pk).version


def approve(pk):
    return services.approve(pk, read_now(pk))


def recover(**switches):
    """As after `recover_guestbook` and switching on again: nothing agreed to before this counts any more."""
    GuestbookSettings.recover()
    return set_switches(**switches)


def withdraw(user, pk):
    """Confirmed on a page opened this moment."""
    return services.withdraw(user, pk, services.to_withdraw(Signature.objects.get(pk=pk)))


def press_withdraw(client, signature, **options):
    return client.post(f'/anniversary/2027/guestbook/mine/{signature.pk}/withdraw/',
                       {'seen': services.to_withdraw(Signature.objects.get(pk=signature.pk))}, **options)


def press_report(client, signature, **data):
    return client.post(f'/anniversary/2027/guestbook/report/{signature.pk}/',
                       {'seen': services.to_report(Signature.objects.get(pk=signature.pk)), **data})


def decline(pk):
    return services.decline(pk, read_now(pk))


def take_down(pk):
    return services.take_down(pk, read_now(pk))

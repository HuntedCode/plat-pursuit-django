"""Making and signing a placeholder guestbook, for the guestbook tests. Nothing here is, or may become, campaign content."""
from anniversary.models import AnniversaryEntry
from guestbook.models import GuestbookSettings
from tests.anniversary_campaign import make_campaign
from tests.factories import ProfileFactory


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
    return ProfileFactory(display_psn_username=name, psn_username=name.lower(), **fields)


def press(client, n, step, **data):
    return client.post(address(n), {'step': step, **data})


def hand_in(client, n, text='Placeholder answer.'):
    """Preview, tick, sign: the whole way a member goes."""
    seen = press(client, n, 'preview', text=text).context['preview']
    return press(client, n, 'agree', token=seen.token, agreed='yes')

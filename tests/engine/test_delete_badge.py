"""`delete_badge`: a badge series (or one badge of it) goes with everything that joins it by slug, and nothing else."""
from decimal import Decimal

import pytest
from django.core.management import CommandError, call_command
from django.urls import reverse
from django.utils import timezone

from art_reveal.models import ArtRevealEvent, ArtRevealItem
from fundraiser.models import Donation, DonationBadgeClaim, Fundraiser
from tests.factories import (
    BadgeSeriesFactory, CuratedBadgeFactory, GroupBadgeFactory, PlatformGroupFactory, ProfileFactory, StageFactory,
)
from trophies.models import (
    BadgeSeries, GroupBadge, SeriesBadgeStanding, SeriesEditionStanding, Stage, Title, UserGroupBadge, UserTitle,
)

pytestmark = pytest.mark.django_db


def _hold(badge, profile=None, title=None):
    profile = profile or ProfileFactory()
    UserGroupBadge.objects.create(profile=profile, group_badge=badge)
    if title:
        UserTitle.objects.get_or_create(profile=profile, title=title, defaults={'source_type': 'badge_series'})
    return profile


@pytest.fixture
def pair():
    """The owner's case: the kept series, and the franchise badge of the same subject that goes."""
    out = {}
    for slug in ('crash', 'crash-fr'):
        series = BadgeSeriesFactory(series_slug=slug, name='Crash', title=Title.objects.create(name=f'Title {slug}'))
        StageFactory(series_slug=slug, stage_number=1)
        badge = GroupBadgeFactory(series=series, platform_group=PlatformGroupFactory(key='ultra-hd', name='Ultra HD'))
        holder = _hold(badge, title=series.title)
        SeriesBadgeStanding.objects.create(profile=holder, series_slug=slug, xp=1100)
        SeriesEditionStanding.objects.create(profile=holder, series_slug=slug, platform_group_key='ultra-hd', xp=1100)
        out[slug] = {'series': series, 'badge': badge, 'holder': holder}
    return out


def _left(slug):
    return {
        'series': BadgeSeries.objects.filter(series_slug=slug).exists(),
        'holds': UserGroupBadge.objects.filter(group_badge__series__series_slug=slug).exists(),
        'stages': Stage.objects.filter(series_slug=slug).exists(),
        'standings': SeriesBadgeStanding.objects.filter(series_slug=slug).exists(),
        'editions': SeriesEditionStanding.objects.filter(series_slug=slug).exists(),
        'titles': UserTitle.objects.filter(title__name=f'Title {slug}').exists(),
    }


def test_it_only_shows_what_would_go_until_confirmed(pair, capsys):
    call_command('delete_badge', 'crash-fr')
    out = capsys.readouterr().out
    assert 'Nothing deleted' in out and '1 lose it, 0 keep it' in out and 'stop working' in out
    assert all(_left('crash-fr').values())


def test_everything_of_the_series_goes_and_nothing_of_another(pair):
    call_command('delete_badge', 'crash-fr', '--confirm')
    assert not any(_left('crash-fr').values())
    assert all(_left('crash').values())


def test_a_title_another_held_badge_gives_is_kept(pair):
    """Deleting the old badge must not take a title its holder also earns from the one that replaced it."""
    title = pair['crash-fr']['series'].title
    curated = CuratedBadgeFactory(series=pair['crash']['series'], name='Mainline', title=title)
    keeps, loses = pair['crash-fr']['holder'], _hold(pair['crash-fr']['badge'], title=title)
    _hold(curated, profile=keeps)
    call_command('delete_badge', 'crash-fr', '--confirm')
    assert list(UserTitle.objects.filter(title=title).values_list('profile_id', flat=True)) == [keeps.id]
    assert not UserTitle.objects.filter(profile=loses).exists()


def test_a_one_off_award_is_not_this_commands_to_take(pair):
    title = pair['crash-fr']['series'].title
    special = ProfileFactory()
    UserTitle.objects.create(profile=special, title=title, source_type='milestone')
    call_command('delete_badge', 'crash-fr', '--confirm')
    assert list(UserTitle.objects.filter(title=title).values_list('profile_id', flat=True)) == [special.id]


def test_one_badge_goes_and_the_series_stays(pair):
    title = Title.objects.create(name='N. Sane')
    curated = CuratedBadgeFactory(series=pair['crash']['series'], name='Mainline', title=title,
                                  stages=list(Stage.objects.filter(series_slug='crash')))
    holder = _hold(curated, title=title)
    call_command('delete_badge', 'crash', '--badge', 'mainline', '--confirm')
    assert not GroupBadge.objects.filter(pk=curated.pk).exists()
    assert not UserTitle.objects.filter(profile=holder).exists()
    assert all(_left('crash').values())


def test_one_edition_takes_only_its_own_board_rows(pair):
    other = SeriesEditionStanding.objects.create(
        profile=pair['crash']['holder'], series_slug='crash', platform_group_key='legacy-hd', xp=500)
    call_command('delete_badge', 'crash', '--badge', 'ultra-hd', '--confirm')
    assert list(SeriesEditionStanding.objects.filter(series_slug='crash')) == [other]


def test_old_links_go_to_the_series_that_took_its_place(client, pair):
    call_command('delete_badge', 'crash-fr', '--replaced-by', 'crash', '--confirm')
    response = client.get(reverse('badge_detail', args=['crash-fr']), {'group': 'ultra-hd'})
    assert response.status_code == 301
    assert response.url == reverse('badge_detail', args=['crash']) + '?group=ultra-hd'

    profile = pair['crash']['holder']
    client.force_login(profile.user)
    response = client.get(reverse('badge_detail_with_profile', args=['crash-fr', profile.psn_username]),
                          headers={'cf-ray': 'test'})
    assert response.url == reverse('badge_detail_with_profile', args=['crash', profile.psn_username])


def test_the_preview_says_who_would_be_left_without_the_replacement(pair, capsys):
    """The last look before holders of the old badge lose it: its stages may ask for more on the kept series, or an
    edition may be missing there."""
    old, kept = pair['crash-fr'], pair['crash']
    _hold(kept['badge'], profile=old['holder'])                                    # has the same edition there
    _hold(CuratedBadgeFactory(series=kept['series'], name='Mainline'), profile=_hold(old['badge']))   # only another
    _hold(old['badge'])                                                            # has nothing there
    hidden = GroupBadgeFactory(series=kept['series'], platform_group=PlatformGroupFactory(key='legacy-hd'),
                               is_live=False)
    _hold(hidden, profile=_hold(old['badge']))                                     # only a badge nobody can see
    call_command('delete_badge', 'crash-fr', '--replaced-by', 'crash')
    assert ('Ultra HD: 4 hold it. In crash, 3 of them lack Ultra HD and 2 hold no badge at all'
            in capsys.readouterr().out)


def test_links_follow_a_series_replaced_twice(client, pair):
    GroupBadgeFactory(series=BadgeSeriesFactory(series_slug='crash-all'))
    call_command('delete_badge', 'crash-fr', '--replaced-by', 'crash', '--confirm')
    call_command('delete_badge', 'crash', '--replaced-by', 'crash-all', '--confirm')
    for slug in ('crash-fr', 'crash'):
        assert client.get(reverse('badge_detail', args=[slug])).url == reverse('badge_detail', args=['crash-all'])


def test_a_link_never_leads_to_a_series_that_is_not_out_yet(client, pair):
    hidden = BadgeSeriesFactory(series_slug='hidden', former_slugs=['old-link'])
    assert hidden.former_slugs and client.get(reverse('badge_detail', args=['old-link'])).status_code != 301


def test_it_is_refused_while_another_series_shows_its_art(pair):
    pair['crash-fr']['series'].artwork_source = pair['crash']['series']
    pair['crash-fr']['series'].save()
    with pytest.raises(CommandError, match='crash-fr'):
        call_command('delete_badge', 'crash', '--confirm')
    assert all(_left('crash').values())


def test_it_is_refused_while_a_donor_claim_names_it(pair):
    fundraiser = Fundraiser.objects.create(name='Art', slug='art', start_date=timezone.now())
    donation = Donation.objects.create(fundraiser=fundraiser, amount=Decimal('10.00'), provider='stripe')
    DonationBadgeClaim.objects.create(donation=donation, series=pair['crash']['series'], series_slug='crash',
                                      series_name='Crash')
    with pytest.raises(CommandError, match='donor'):
        call_command('delete_badge', 'crash', '--confirm')
    assert all(_left('crash').values())


def test_it_is_refused_while_it_is_in_an_art_reveal(pair):
    event = ArtRevealEvent.objects.create(name='Reveal', slug='reveal', started_at=timezone.now())
    ArtRevealItem.objects.create(event=event, series=pair['crash']['series'], order=1)
    with pytest.raises(CommandError, match='art reveal'):
        call_command('delete_badge', 'crash', '--confirm')
    assert all(_left('crash').values())


@pytest.mark.parametrize('args, message', [
    (['nope'], 'No badge series'),
    (['crash', '--badge', 'nope'], 'It has: ultra-hd'),
    (['crash', '--replaced-by', 'crash'], 'by itself'),
    (['crash', '--badge', 'ultra-hd', '--replaced-by', 'crash-fr'], 'whole series'),
])
def test_mistakes_are_refused(pair, args, message):
    with pytest.raises(CommandError, match=message):
        call_command('delete_badge', *args, '--confirm')
    assert all(_left('crash').values())

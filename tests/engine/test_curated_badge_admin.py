"""Making curated badges on a series' Django admin page, and what that page no longer lets staff do (delete)."""
import pytest
from django.urls import reverse

from tests.factories import (
    BadgeSeriesFactory, ConceptBundleFactory, ConceptFactory, ConceptTrophyGroupFactory, CuratedBadgeFactory,
    GroupBadgeFactory, StageFactory, UserFactory,
)
from trophies.models import GroupBadge, PlatformGroup

pytestmark = pytest.mark.django_db


@pytest.fixture
def owner(client):
    user = UserFactory()
    user.is_superuser = user.is_staff = True
    user.save()
    client.force_login(user)
    return client


@pytest.fixture
def series(production_editions):
    series = BadgeSeriesFactory(series_slug='crash', name='Crash Bandicoot')
    GroupBadgeFactory(series=series, platform_group=production_editions[0])
    return series


def _save(client, series, main=(), curated=(), saved_curated=0, existing=None):
    """Post the series page with rows for its two inlines. `main`: platform group ids for new main editions.
    `existing`: the saved main editions as the form sends them, when not as they are saved."""
    data = {'name': series.name, 'series_slug': series.series_slug, 'badge_type': 'series', 'completion_policy': 'all',
            'min_required': 0, 'description': ''}
    existing = existing or list(series.group_badges.filter(is_curated=False))
    rows = [{'id': gb.pk, 'platform_group': gb.platform_group_id, 'is_live': 'on'} for gb in existing]
    rows += [{'platform_group': pk} for pk in main]
    for prefix, forms, initial in (('group_badges', rows, len(existing)), ('group_badges-2', curated, saved_curated)):
        data.update({f'{prefix}-TOTAL_FORMS': len(forms), f'{prefix}-INITIAL_FORMS': initial})
        for i, row in enumerate(forms):
            data.update({f'{prefix}-{i}-series': series.pk, **{f'{prefix}-{i}-{k}': v for k, v in row.items()}})
    return client.post(reverse('admin:trophies_badgeseries_change', args=[series.pk]), data)


def _errors(response):
    return [str(error) for inline in response.context['inline_admin_formsets'] for form in inline.formset.errors
            for errors in form.values() for error in errors]


def test_a_curated_badge_is_made_with_its_stages(owner, series):
    stage = StageFactory(series_slug='crash', stage_number=1)
    response = _save(owner, series, curated=[{'name': 'Mainline', 'stages': [stage.pk], 'is_live': 'on'}])
    assert response.status_code == 302, _errors(response)
    badge = series.group_badges.get(is_curated=True)
    assert (badge.name, badge.key, badge.is_live, list(badge.stages.all())) == ('Mainline', 'mainline', True, [stage])
    assert badge.platform_group.key == 'curated'


def test_the_stage_picker_offers_only_the_series_own_stages(owner, series):
    ours, other = StageFactory(series_slug='crash', stage_number=1), StageFactory(series_slug='spyro', stage_number=1)
    response = _save(owner, series, curated=[{'name': 'Mainline', 'stages': [other.pk]}])
    assert response.status_code == 200 and not GroupBadge.objects.filter(is_curated=True).exists()
    page = owner.get(reverse('admin:trophies_badgeseries_change', args=[series.pk]))
    field = page.context['inline_admin_formsets'][1].formset.empty_form.fields['stages']
    assert list(field.queryset) == [ours]


def test_the_stage_picker_names_each_stage(owner, series):
    """By number and name, so nobody has to look up what "crash - Stage 3" is. Untitled stages go by what they hold."""
    def stage(number, **kwargs):
        return StageFactory(series_slug='crash', stage_number=number, **kwargs)

    stage(1, title='Crash Bandicoot').concepts.add(ConceptFactory(unified_title='Crash Bandicoot (PS1)'))
    stage(2, title='Crash Bash', is_bonus=True)
    stage(3).concepts.add(ConceptFactory(unified_title='Crash Team Racing'))
    ConceptBundleFactory(stage=stage(4), label='PS3 Episodic')
    stage(5).trophy_groups.add(ConceptTrophyGroupFactory(
        display_name='Lost Levels', concept=ConceptFactory(unified_title='Crash Trilogy')))
    stage(6)
    page = owner.get(reverse('admin:trophies_badgeseries_change', args=[series.pk]))
    field = page.context['inline_admin_formsets'][1].formset.empty_form.fields['stages']
    names = ['1. Crash Bandicoot', '2. Crash Bash (bonus)', '3. Crash Team Racing', '4. PS3 Episodic',
             '5. Lost Levels (Crash Trilogy)', '6. Untitled stage']
    assert [label for _, label in field.choices] == names
    assert all(f'>{name}</option>' in page.content.decode() for name in names)


def test_the_stage_picker_costs_the_same_however_many_stages(owner, series, django_assert_num_queries):
    for number in range(1, 13):
        StageFactory(series_slug='crash', stage_number=number).concepts.add(ConceptFactory())
    page = owner.get(reverse('admin:trophies_badgeseries_change', args=[series.pk]))
    field = page.context['inline_admin_formsets'][1].formset.empty_form.fields['stages']
    with django_assert_num_queries(4):                  # the stages, then one read for each thing that can name them
        assert sum(1 for _ in field.choices) == 12


@pytest.mark.parametrize('rows, message', [
    ([{'name': '', 'is_live': 'on'}], 'required'),
    ([{'name': '!!!'}], 'letters or numbers'),
    ([{'name': 'Ultra HD'}], 'too close to'),
    ([{'name': 'Mainline'}, {'name': 'mainline!'}], 'too close to'),
    ([{'name': 'ultra hd'}], 'too close to'),
    ([{'name': 'Mainline', 'is_live': 'on'}], 'before making it live'),
])
def test_a_bad_row_is_a_message_and_never_a_crash(owner, series, rows, message):
    response = _save(owner, series, curated=rows)
    assert response.status_code == 200
    assert any(message in error for error in _errors(response)), _errors(response)
    assert not GroupBadge.objects.filter(is_curated=True).exists()


def test_a_renamed_badge_keeps_its_link_and_the_link_stays_taken(owner, series):
    saved = CuratedBadgeFactory(series=series, name='Mainline', is_live=False)
    renamed = {'id': saved.pk, 'name': 'The Main Games'}
    response = _save(owner, series, saved_curated=1, curated=[renamed, {'name': 'Mainline'}])
    assert response.status_code == 200 and any('too close to' in error for error in _errors(response))
    assert _save(owner, series, saved_curated=1, curated=[renamed]).status_code == 302
    saved.refresh_from_db()
    assert (saved.name, saved.key) == ('The Main Games', 'mainline')


@pytest.mark.parametrize('name', ['ULTRA HD', 'racing'])
def test_a_rename_never_takes_a_name_the_series_already_uses(owner, series, name):
    """The name is how a hunter tells a series' badges apart, whatever their links are."""
    saved, racing = (CuratedBadgeFactory(series=series, name=n, is_live=False) for n in ('Mainline', 'Racing'))
    rows = [{'id': saved.pk, 'name': name}, {'id': racing.pk, 'name': 'Racing'}]
    response = _save(owner, series, saved_curated=2, curated=rows)
    assert response.status_code == 200 and any('too close to' in error for error in _errors(response))


def _bonus_only(series):
    return CuratedBadgeFactory(series=series, name='Extras', is_live=False,
                               stages=[StageFactory(series_slug='crash', stage_number=1, is_bonus=True)])


def test_a_badge_of_bonus_stages_alone_never_goes_live(owner, series):
    """Bonus stages are never required, so it could not be earned. Nor can one with no stages. Every way staff have of
    making one live asks."""
    extras, empty = _bonus_only(series), CuratedBadgeFactory(series=series, name='Empty', is_live=False)
    fine = CuratedBadgeFactory(series=series, name='Mainline', is_live=False,
                               stages=[StageFactory(series_slug='crash', stage_number=2)])

    response = _save(owner, series, saved_curated=1, curated=[
        {'id': extras.pk, 'name': 'Extras', 'is_live': 'on', 'stages': [s.pk for s in extras.stages.all()]}])
    assert any('before making it live' in error for error in _errors(response))

    response = owner.post(reverse('admin:trophies_groupbadge_change', args=[extras.pk]), {'is_live': 'on'})
    assert response.status_code == 200 and 'before making it live' in response.content.decode()

    listing = reverse('admin:trophies_groupbadge_changelist')
    rows = [extras, fine]
    response = owner.post(listing + '?is_curated__exact=1&q=crash', {
        'form-TOTAL_FORMS': 2, 'form-INITIAL_FORMS': 2, '_save': 'Save',
        **{f'form-{i}-id': gb.pk for i, gb in enumerate(rows)}, 'form-0-is_live': 'on', 'form-1-is_live': 'on'})
    assert response.status_code == 200 and 'before making it live' in response.content.decode()

    response = owner.post(listing, {'action': 'mark_live', '_selected_action': [extras.pk, empty.pk, fine.pk]},
                          follow=True)
    assert 'Left hidden' in response.content.decode()
    assert list(GroupBadge.objects.filter(is_curated=True, is_live=True)) == [fine]


def test_a_live_badge_that_lost_its_stages_never_blocks_other_edits(owner, series):
    """Its last stage was deleted on the stage's own page. The rule is about making a badge live, not about a save
    that is about something else."""
    hollow = CuratedBadgeFactory(series=series, name='Hollow', is_live=True)
    other = CuratedBadgeFactory(series=series, name='Mainline', is_live=False,
                                stages=[StageFactory(series_slug='crash', stage_number=2)])
    series.name = 'Crash'
    rows = [{'id': hollow.pk, 'name': 'Hollow', 'is_live': 'on'},
            {'id': other.pk, 'name': 'Mainline', 'stages': [s.pk for s in other.stages.all()]}]
    response = _save(owner, series, saved_curated=2, curated=rows)
    assert response.status_code == 302, _errors(response)

    listing = reverse('admin:trophies_groupbadge_changelist')
    response = owner.post(listing + '?is_curated__exact=1', {
        'form-TOTAL_FORMS': 2, 'form-INITIAL_FORMS': 2, '_save': 'Save', 'form-0-id': hollow.pk,
        'form-0-is_live': 'on', 'form-1-id': other.pk, 'form-1-is_live': 'on'})
    assert response.status_code == 302
    response = owner.post(listing, {'action': 'mark_live', '_selected_action': [hollow.pk]}, follow=True)
    assert 'Left hidden' not in response.content.decode()           # it is live already: nothing to refuse
    assert GroupBadge.objects.filter(is_curated=True, is_live=True).count() == 2


def test_the_curated_platform_group_stays_and_no_key_changes(owner, series):
    """Every curated badge is made on that row, and every badge stores its group's key."""
    curated = PlatformGroup.objects.get(key=PlatformGroup.CURATED_KEY)
    assert owner.post(reverse('admin:trophies_platformgroup_delete', args=[curated.pk]),
                      {'post': 'yes'}).status_code == 403
    group = series.group_badges.get().platform_group
    owner.post(reverse('admin:trophies_platformgroup_change', args=[group.pk]),
               {'key': 'renamed', 'name': 'Ultra HD!', 'platforms': 'PS4,PS5', 'medallion_shape': group.medallion_shape,
                'backing_key': group.backing_key, 'sort_order': 1, 'is_active': 'on'})
    group.refresh_from_db()
    assert (group.key, group.name) == ('ultra-hd', 'Ultra HD!')


def test_a_second_badge_for_one_platform_group_is_a_message(owner, series, production_editions):
    ultra, legacy = production_editions
    response = _save(owner, series, main=[ultra.pk])
    assert response.status_code == 200 and any('already has' in error for error in _errors(response))
    assert _save(owner, series, main=[legacy.pk]).status_code == 302
    assert series.group_badges.get(platform_group=legacy).key == 'legacy-hd'


def test_a_saved_main_edition_never_changes_platform_group(owner, series, production_editions):
    """Its key is stored once: a moved badge would read and write its progress under the old edition's name."""
    ultra, legacy = production_editions
    badge = series.group_badges.get()
    badge.platform_group = legacy                        # what the post below says, not what is saved
    assert _save(owner, series, existing=[badge]).status_code == 302
    badge.refresh_from_db()
    assert (badge.platform_group, badge.key) == (ultra, 'ultra-hd')


def test_badges_are_not_deleted_from_the_admin(owner, series):
    """A row deleted there leaves stages, points rows and titles behind: `delete_badge` does it."""
    badge = series.group_badges.get()
    for model, pk in (('badgeseries', series.pk), ('groupbadge', badge.pk)):
        assert owner.post(reverse(f'admin:trophies_{model}_delete', args=[pk]), {'post': 'yes'}).status_code == 403
    assert owner.get(reverse('admin:trophies_groupbadge_add')).status_code == 403
    assert owner.get(reverse('admin:trophies_groupbadge_change', args=[badge.pk])).status_code == 200

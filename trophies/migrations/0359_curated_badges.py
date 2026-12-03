
"""Curated badges: hand-picked badges inside a series, beside its main editions (Legacy HD, Ultra HD).

Seeds the one PlatformGroup row every curated badge points at for its medallion's look. It is INACTIVE: everything
that offers or creates editions reads `is_active=True`, so it never becomes an edition of its own.
Gives every existing badge its `key`: its platform group's, which is what stored progress is already keyed on.
See docs/architecture/badge-system.md.
"""
import django.contrib.postgres.fields
import django.db.models.deletion
from django.db import migrations, models
from django.db.models import OuterRef, Subquery


def seed_curated_group(apps, schema_editor):
    apps.get_model('trophies', 'PlatformGroup').objects.get_or_create(key='curated', defaults={
        'name': 'Curated', 'platforms': ['PS3', 'PSVITA', 'PS4', 'PS5'], 'exclude_delisted': False,
        'sort_order': 100, 'is_active': False,
    })


def unseed_curated_group(apps, schema_editor):
    # PROTECT stops this while any curated badge exists: deleting those is a person's decision, not a rollback's.
    apps.get_model('trophies', 'PlatformGroup').objects.filter(key='curated').delete()


def fill_keys(apps, schema_editor):
    PlatformGroup = apps.get_model('trophies', 'PlatformGroup')
    apps.get_model('trophies', 'GroupBadge').objects.update(
        key=Subquery(PlatformGroup.objects.filter(pk=OuterRef('platform_group_id')).values('key')[:1]))


class Migration(migrations.Migration):

    dependencies = [
        ('trophies', '0358_curated_trophy_groups'),
    ]

    operations = [
        migrations.AlterUniqueTogether(
            name='groupbadge',
            unique_together=set(),
        ),
        migrations.AddField(
            model_name='badgeseries',
            name='former_slugs',
            field=django.contrib.postgres.fields.ArrayField(base_field=models.SlugField(max_length=100), blank=True, default=list, help_text='Slugs of deleted series this one replaced. Their old badge links redirect here. Written by `delete_badge --replaced-by`.', size=None),
        ),
        migrations.AddField(
            model_name='groupbadge',
            name='is_curated',
            field=models.BooleanField(default=False, editable=False, help_text="A hand-picked badge over some of the series' stages, across every platform."),
        ),
        migrations.AddField(
            model_name='groupbadge',
            name='key',
            field=models.SlugField(default='x', editable=False, help_text="Which badge of the series this is: the platform group's key, or the curated badge's slugified name. Set once.", max_length=60),
            preserve_default=False,
        ),
        migrations.AddField(
            model_name='groupbadge',
            name='name',
            field=models.CharField(blank=True, default='', help_text="Curated badges only: what it is called inside its series, e.g. 'Mainline'.", max_length=60),
        ),
        migrations.AddField(
            model_name='groupbadge',
            name='stages',
            field=models.ManyToManyField(blank=True, help_text='Curated badges only: the stages it asks for. None picked means it cannot be earned.', related_name='curated_badges', to='trophies.stage'),
        ),
        migrations.AddField(
            model_name='groupbadge',
            name='title',
            field=models.ForeignKey(blank=True, help_text='Curated badges only: the title earning it gives. Blank gives none; the series title comes from its main editions only.', null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='curated_group_badges', to='trophies.title'),
        ),
        migrations.AlterField(
            model_name='badgeseries',
            name='title',
            field=models.ForeignKey(blank=True, help_text="Given for earning ANY of the series' main editions (Legacy HD, Ultra HD). A curated badge gives its own title, or none.", null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='badge_series', to='trophies.title'),
        ),
        migrations.AlterField(
            model_name='seriesbadgestanding',
            name='group_progress',
            field=models.JSONField(blank=True, default=dict, help_text="Per-badge read-model {GroupBadge.key: [stages_cleared, gating_count]} for every EARNABLE badge (gating_count > 0), started or not, so an untouched one still carries its denominator. Lets the Collection show each badge's own progress without a live eval."),
        ),
        migrations.RunPython(seed_curated_group, unseed_curated_group),
        migrations.RunPython(fill_keys, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name='groupbadge',
            constraint=models.UniqueConstraint(condition=models.Q(('is_curated', False)), fields=('series', 'platform_group'), name='groupbadge_one_per_edition'),
        ),
        migrations.AddConstraint(
            model_name='groupbadge',
            constraint=models.UniqueConstraint(fields=('series', 'key'), name='groupbadge_key_once_per_series'),
        ),
        migrations.AddConstraint(
            model_name='groupbadge',
            constraint=models.CheckConstraint(condition=models.Q(('is_curated', False), models.Q(('name', ''), _negated=True), _connector='OR'), name='groupbadge_curated_is_named'),
        ),
    ]

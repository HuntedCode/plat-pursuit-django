"""One badge series per subject: the 'franchise' badge type folds into 'series' (owner, 2026-12).

Any series still typed 'franchise' becomes 'series'. Its franchise, stages, badges and hunters are untouched.
The legacy `Badge` table keeps its own old types. See docs/architecture/badge-system.md.
"""
import django.db.models.deletion
from django.db import migrations, models


def franchise_to_series(apps, schema_editor):
    apps.get_model('trophies', 'BadgeSeries').objects.filter(badge_type='franchise').update(badge_type='series')


class Migration(migrations.Migration):

    dependencies = [
        ('trophies', '0359_curated_badges'),
    ]

    operations = [
        migrations.RunPython(franchise_to_series, migrations.RunPython.noop),
        migrations.AlterField(
            model_name='badgeseries',
            name='artwork_source',
            field=models.ForeignKey(blank=True, help_text="Borrow this OTHER series' artwork instead of holding your own, where one subject deserves one piece of art. The funder credit travels with it, so the donor is credited on both. A series pointing here is refused by BOTH the fundraiser's picker and its claim endpoint; claim the SOURCE and both badges light up.", null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='artwork_dependents', to='trophies.badgeseries'),
        ),
        migrations.AlterField(
            model_name='badgeseries',
            name='badge_type',
            field=models.CharField(choices=[('series', 'Series'), ('collection', 'Collection'), ('developer', 'Developer'), ('user', 'User'), ('event', 'Event'), ('megamix', 'Megamix')], default='series', help_text='Attribution/flavor (drives subject name and display label). All types share one earn engine.', max_length=12),
        ),
    ]

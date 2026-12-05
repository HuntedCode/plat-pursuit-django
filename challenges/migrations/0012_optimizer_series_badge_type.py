"""Saved Optimizer answers that count every 'franchise' badge now count every 'series' badge (the type is gone,
trophies 0360).

Left alone, the saved type would be dropped on reading: the plan would reopen with no badges ticked, and a free hunter
could not tick Series without it counting as a new plan for the week.
"""
from django.db import migrations


def franchise_to_series(apps, schema_editor):
    for name in ('OptimizerAllowance', 'OptimizerDraft'):
        model = apps.get_model('challenges', name)
        for row in model.objects.filter(answers__badge_types__contains=['franchise']).only('pk', 'answers').iterator():
            types = {'series' if t == 'franchise' else t for t in row.answers['badge_types']}
            # .update(), not save(): a draft's `updated_at` is the "saved on" date its hunter sees.
            model.objects.filter(pk=row.pk).update(answers={**row.answers, 'badge_types': sorted(types)})


class Migration(migrations.Migration):

    dependencies = [
        ('challenges', '0011_optimizer_draft'),
    ]

    operations = [
        migrations.RunPython(franchise_to_series, migrations.RunPython.noop),
    ]

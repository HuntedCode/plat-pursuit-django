from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand
from django.db.models import Exists, OuterRef

from guestbook.models import Signature, SignatureReport


class Command(BaseCommand):
    help = ('Erase guestbook signatures whose account is gone. Only needed once the guestbook is back after a rollback: the older '
            'code deletes accounts without knowing about them. They are never shown in the meantime.')

    def handle(self, **options):
        accounts = get_user_model().objects
        erased = Signature.objects.filter(~Exists(accounts.filter(pk=OuterRef('user_id')))).delete()[1].get('guestbook.Signature', 0)
        SignatureReport.objects.filter(~Exists(accounts.filter(pk=OuterRef('reporter_id'))), reporter_id__isnull=False).update(
            reporter=None, details='')
        self.stdout.write(f'Erased {erased} signature{"" if erased == 1 else "s"} left by deleted accounts.')

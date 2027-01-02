from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Exists, OuterRef

from guestbook import watch
from guestbook.models import GuestbookSettings, IdentityVersion, Signature, SignatureReport
from trophies.models import Profile


class Command(BaseCommand):
    help = ('Make the guestbook safe to switch on again after older code has run, or after the database was restored from a backup. '
            'Switches it off, erases what deleted accounts left behind, and checks that the database is keeping watch. After a '
            'restore use --hold: nobody can tell who has withdrawn or changed since the backup was made.')

    def add_arguments(self, parser):
        parser.add_argument('--hold', action='store_true', help='Hide every signature until its writer agrees to it again.')

    @transaction.atomic
    def handle(self, *, hold, **options):
        GuestbookSettings.hold()
        for switches in GuestbookSettings.objects.all():
            switches.accepting = switches.showing = False
            switches.save()
        gone = ~Exists(get_user_model().objects.filter(pk=OuterRef('user_id')))
        erased = Signature.objects.filter(gone).delete()[1].get('guestbook.Signature', 0)
        unsigned = SignatureReport.objects.filter(~Exists(get_user_model().objects.filter(pk=OuterRef('reporter_id'))), reporter_id__isnull=False)
        unsigned = unsigned.update(reporter=None, details='')
        IdentityVersion.objects.filter(~Exists(Profile.objects.filter(pk=OuterRef('pk')))).delete()
        kept = watch.is_kept()
        held = Signature.objects.live().exclude(identity_version=None).update(identity_version=None) if hold or not kept else 0
        self.stdout.write(f'Both switches are off. Erased, because the account is gone: {erased} signatures, and the name and words on '
                          f'{unsigned} reports. Hidden until the writer agrees again: {held}.')
        if not kept:
            self.stdout.write('THE DATABASE IS NOT KEEPING WATCH, so nobody knows what changed meanwhile and every signature is held. Run '
                              '"migrate guestbook 0001" and then "migrate guestbook", and this command again.')

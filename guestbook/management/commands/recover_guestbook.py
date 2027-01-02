from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.utils import timezone

from guestbook import services
from guestbook.models import GuestbookSettings, OpenPreview, Signature


class Command(BaseCommand):
    help = ('Run after the database was restored from a backup, before the site is opened again. Switches the guestbook off, makes every '
            'agreement and preview from before this moment void, and hides each signature until its writer agrees to it again. With '
            '--closed, first erases those the lost database says were withdrawn, declined or taken down.')

    def add_arguments(self, parser):
        parser.add_argument('--closed', metavar='FILE', help=(
            'The closed signatures of the database that was replaced, one to a line, as "account entry try outcome". How to get them: '
            '"Restoring the database" in docs/features/anniversary-guestbook.md.'))

    @transaction.atomic
    def handle(self, *, closed=None, **options):
        GuestbookSettings.hold()
        with connection.cursor() as cursor:      # waits for anybody signing or deciding right now, and nobody starts until this is done
            tables = ', '.join(connection.ops.quote_name(model._meta.db_table) for model in (OpenPreview, Signature))
            cursor.execute(f'LOCK TABLE {tables} IN EXCLUSIVE MODE')
        erased, missing = self._close(closed) if closed else (0, [])
        OpenPreview.objects.all().delete()
        switches = GuestbookSettings.load()
        switches.accepting = switches.showing = False
        switches.recovered_at = timezone.now()
        switches.save()
        self.stdout.write(f'Both switches are off and every open preview is void. Erased, because they were closed after the backup was made: {erased}. '
                          f'Hidden until the writer agrees again: {Signature.objects.live().count()}.')

        if missing:
            self.stdout.write(f'Taken down since, but made after the backup, so nothing here stops these accounts from signing again: {", ".join(missing)}. '
                              'To stop one, restrict it on its staff page.')

    @staticmethod
    def _close(path):
        """By account, entry and try, never by number: a restored database gives the same numbers out again."""
        erased, missing, outcomes = 0, [], set(Signature.Status.values) - set(Signature.LIVE)
        with open(path, encoding='utf-8') as lines:
            for number, line in enumerate(lines, 1):
                match line.split():
                    case []:
                        continue
                    case [user, position, attempt, outcome] if outcome in outcomes and all(map(str.isdecimal, (user, position, attempt))):
                        signature = Signature.objects.filter(user_id=user, position=position, attempt=attempt).first()
                        if signature is None and outcome == Signature.Status.REMOVED:
                            missing.append(f'account {user} on entry {position}')
                        elif signature and signature.is_live:
                            services.close(signature, outcome)
                            erased += 1
                    case _:
                        raise CommandError(f'Line {number} is not "account entry try outcome". Nothing was changed.')
        return erased, missing

from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction

from guestbook import preflight

STAGES = {'before': preflight.before, 'after': preflight.after}


class Command(BaseCommand):
    help = ('Looks whether this database is ready for the guestbook, and changes nothing. "before": can the migration run? "after": is everything '
            'there, and does deleting an account erase what it wrote? Ends with an error, and says why, unless every answer is clear.')

    def add_arguments(self, parser):
        parser.add_argument('stage', choices=STAGES, help='"before" running migrate, or "after" it and before the site is opened.')

    def handle(self, *, stage, **options):
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute('SET TRANSACTION READ ONLY')
            problems, installed = STAGES[stage](), preflight.is_installed()
            standing = preflight.standing() if installed and not problems else None
            transaction.set_rollback(True)      # there is nothing to keep
        if problems:
            raise CommandError('NOT READY. Do not go on.\n' + '\n'.join(f'- {problem}' for problem in problems))
        if standing is None:
            self.stdout.write('READY. The guestbook was never installed here. Run migrate, then check_guestbook after.')
            return
        accepting, showing, live, would_show = standing
        self.stdout.write(f'READY. {preflight.MIGRATION} is installed, whole, and the four links that erase with the account work. '
                          f'Accepting is {"on" if accepting else "off"}. Showing is {"on" if showing else "off"}. '
                          f'Signatures waiting or approved: {live}. Would be public with Showing on: {would_show}.')

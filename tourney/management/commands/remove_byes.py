from django.core.management.base import BaseCommand
from django.db import transaction
from tourney.models import Match, Tournament


class Command(BaseCommand):
    help = 'Remove bye matches, and any results recorded for them, from a tournament'

    def add_arguments(self, parser):
        parser.add_argument('tournament_code', type=str,
                            help='Code of the tournament to remove byes from')
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Preview changes without applying them',
        )

    def handle(self, *args, **options):
        tournament_code = options['tournament_code']
        dry_run = options['dry_run']

        try:
            tournament = Tournament.objects.get(code=tournament_code)
        except Tournament.DoesNotExist:
            self.stdout.write(
                self.style.ERROR(f'Tournament with code "{tournament_code}" does not exist')
            )
            return

        if dry_run:
            self.stdout.write(self.style.WARNING('DRY RUN MODE - No changes will be made'))

        bye_matches = list(Match.objects.filter(
            round__stage__tournament=tournament,
            player_two__isnull=True,
        ).select_related('player_one__player', 'round__stage'))

        self.stdout.write(f'Found {len(bye_matches)} byes in "{tournament.name}" ({tournament.code})\n')
        for match in bye_matches:
            self.stdout.write(f'  - {match}')

        if not dry_run:
            with transaction.atomic():
                Match.objects.filter(pk__in=[match.pk for match in bye_matches]).delete()

        self.stdout.write(self.style.SUCCESS('Bye removal complete'))

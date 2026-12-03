from django.core.management.base import BaseCommand
from tourney.models import Tournament
from tourney.pairing_strategies.round_robin_scheduled import RoundRobinScheduledPairingStrategy
from tourney.round_robin_completion import apply_round_repack


class Command(BaseCommand):
    help = 'Move round robin matches into as few rounds as possible, then remove the emptied rounds'

    def add_arguments(self, parser):
        parser.add_argument('tournament_code', type=str,
                            help='Code of the tournament to repack')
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

        round_robin_stages = list(tournament.stages.filter(
            pairing_strategy=RoundRobinScheduledPairingStrategy.name).order_by('order'))
        if not round_robin_stages:
            self.stdout.write(f'No round robin stages in "{tournament.name}" ({tournament.code})')
            return

        for stage in round_robin_stages:
            self.repack_stage(stage, dry_run)

        self.stdout.write(self.style.SUCCESS('Round repack complete'))

    def repack_stage(self, stage, dry_run):
        repack_plan = stage.get_pairing_strategy().plan_round_repack(stage)
        if repack_plan is None:
            self.stdout.write(f'Stage "{stage.name}": already as compact as it can be\n')
            return

        current_round_count = len(repack_plan.kept_rounds) + len(repack_plan.removed_rounds)
        self.stdout.write(
            f'Stage "{stage.name}": {current_round_count} rounds -> {len(repack_plan.kept_rounds)} rounds, '
            f'moving {len(repack_plan.moves)} matches'
        )
        for move in repack_plan.moves:
            self.stdout.write(
                f'  - {self.describe_match(move.match)}: Round {move.from_round.order} -> Round {move.to_round.order}')
        for removed_round in repack_plan.removed_rounds:
            self.stdout.write(f'  - Remove Round {removed_round.order}')
        self.stdout.write('')

        if not dry_run:
            apply_round_repack(stage, repack_plan)

    def describe_match(self, match):
        player_one_name = match.player_one.player.get_display_name()
        if match.player_two is None:
            return f'{player_one_name} (BYE)'
        return f'{player_one_name} vs {match.player_two.player.get_display_name()}'

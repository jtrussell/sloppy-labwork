from django.core.management.base import BaseCommand
from django.db import transaction

from ghostform.hooks import update_response_context
from ghostform.models import Response
from tourney.models import MatchResult
from tourney.result_forms import build_result_context, get_result_context_key


RESULT_CONTEXT_KEY_PREFIX = get_result_context_key('')


class Command(BaseCommand):
    help = 'Rebuild the match context stored on result form responses from the current match results'

    def add_arguments(self, parser):
        parser.add_argument(
            '--tournament',
            dest='tournament_code',
            help='Only refresh responses for the tournament with this code',
        )
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Preview changes without applying them',
        )

    def handle(self, *args, **options):
        dry_run = options['dry_run']
        if dry_run:
            self.stdout.write(self.style.WARNING('DRY RUN MODE - No changes will be made'))

        results = self.find_results_with_linked_responses(options['tournament_code'])
        self.stdout.write(f'Found {len(results)} match results with linked responses\n')

        refreshed_response_count = 0
        with transaction.atomic():
            for result in results:
                context_key = get_result_context_key(result.match_id)
                if dry_run:
                    self.stdout.write(f'  - {context_key}: {build_result_context(result)}')
                    continue
                refreshed_response_count += update_response_context(
                    context_key, build_result_context(result))

        self.stdout.write(self.style.SUCCESS(f'Refreshed {refreshed_response_count} responses'))

    def find_results_with_linked_responses(self, tournament_code):
        linked_context_keys = Response.objects.filter(
            context_key__startswith=RESULT_CONTEXT_KEY_PREFIX, is_context_removed=False,
        ).values_list('context_key', flat=True).distinct()
        linked_match_ids = {
            int(context_key.removeprefix(RESULT_CONTEXT_KEY_PREFIX)) for context_key in linked_context_keys
        }
        results = MatchResult.objects.filter(match_id__in=linked_match_ids).select_related(
            'match__round__stage__tournament',
            'match__player_one__player__user',
            'match__player_two__player__user',
            'winner__player__user',
        )
        if tournament_code:
            results = results.filter(match__round__stage__tournament__code=tournament_code)
        return list(results)

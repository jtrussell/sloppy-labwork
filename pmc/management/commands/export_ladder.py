import json

from django.core.management.base import BaseCommand, CommandError
from django.core.serializers.json import DjangoJSONEncoder
from django.db.models import Q
from django.utils import timezone

from pmc.models import Ladder, LadderChallenge, PlaygroupMember

LADDER_SETTING_FIELDS = (
    'challenges_enabled',
    'challenge_range',
    'open_challenge_limit',
    'response_window_days',
    'rematch_cooldown_days',
    'allow_ties',
    'next_available_enabled',
)


class Command(BaseCommand):
    help = 'Export a ladder, its current standings and its full challenge history as JSON. Read-only.'

    def add_arguments(self, parser):
        parser.add_argument('ladder_id', type=int, help='ID of the ladder to export')
        parser.add_argument('--indent', type=int, default=2, help='JSON indentation, 0 for compact output')

    def handle(self, *args, **options):
        try:
            ladder = Ladder.objects.select_related('playgroup').get(pk=options['ladder_id'])
        except Ladder.DoesNotExist:
            raise CommandError(f'Ladder with ID {options["ladder_id"]} does not exist')

        export = {
            'exported_on': timezone.now(),
            'ladder': self.describe_ladder(ladder),
            'members': self.describe_members(ladder),
            'entries': self.describe_entries(ladder),
            'challenges': self.describe_challenges(ladder),
        }
        self.stdout.write(json.dumps(export, cls=DjangoJSONEncoder, indent=options['indent'] or None))

    def describe_ladder(self, ladder):
        return {
            'id': ladder.pk,
            'name': ladder.name,
            'playgroup_id': ladder.playgroup_id,
            'playgroup_name': ladder.playgroup.name,
            'created_on': ladder.created_on,
            'settings': {field: getattr(ladder, field) for field in LADDER_SETTING_FIELDS},
        }

    def describe_members(self, ladder):
        members = PlaygroupMember.objects.filter(
            Q(ladder_entries__ladder=ladder)
            | Q(matches_as_player_one__ladder_challenge__ladder=ladder)
            | Q(matches_as_player_two__ladder_challenge__ladder=ladder)
        ).select_related('user').distinct().order_by('pk')
        return [
            {
                'id': member.pk,
                'username': member.user.username,
                'nickname': member.nickname,
            }
            for member in members
        ]

    def describe_entries(self, ladder):
        return [
            {
                'member_id': entry.member_id,
                'position': entry.position,
                'position_since': entry.position_since,
                'joined_on': entry.joined_on,
                'madlad_count': entry.madlad_count,
                'next_available_requested_on': entry.next_available_requested_on,
            }
            for entry in ladder.entries.order_by('position', 'pk')
        ]

    def describe_challenges(self, ladder):
        challenges = ladder.challenges.select_related('match__result').order_by('issued_on', 'pk')
        return [self.describe_challenge(challenge) for challenge in challenges]

    def describe_challenge(self, challenge):
        match = challenge.match
        return {
            'id': challenge.pk,
            'status': LadderChallenge.ChallengeStatuses(challenge.status).name,
            'was_issued': challenge.was_issued,
            'challenger_id': match.player_one_id,
            'defender_id': match.player_two_id,
            'issued_on': challenge.issued_on,
            'respond_by': challenge.respond_by,
            'resolved_on': challenge.resolved_on,
            'challenger_rank_before': challenge.challenger_rank_before,
            'challenger_rank_after': challenge.challenger_rank_after,
            'result': self.describe_result(match.result) if match.has_result() else None,
        }

    def describe_result(self, result):
        return {
            'winner_id': result.winner_id,
            'is_forfeit': result.is_forfeit,
            'recorded_by_user_id': result.recorded_by_id,
            'recorded_on': result.created_on,
            'voided_on': result.voided_on,
        }

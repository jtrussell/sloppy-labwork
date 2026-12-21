from datetime import timedelta

from allauth.account.models import EmailAddress
from django.conf import settings
from django.contrib.auth.models import User
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from pmc.models import BoxLeague, BoxMatch, Feature, Playgroup, PlaygroupFeature, PlaygroupMember


LEAGUE_NAME = 'Demo Pyramid League'
PLAYER_COUNT = 28
PLAYERS_PER_BOX = 4
DEMO_PASSWORD = 'demo'
DEMO_EMAIL_DOMAIN = 'example.com'
ORGANIZER_USERNAME = 'demo-organizer'
NEWCOMER_USERNAME = 'demo-newcomer'
TIE_EVERY_NTH_MATCH = 7
UNPLAYED_EVERY_NTH_MATCH = 3


class Command(BaseCommand):
    help = (
        'Creates a demo box league: three tiers in a pyramid (1, 2 and 4 boxes), a completed session, '
        'an active session, players leaving after it, a dropped player, and a staff preview of the next session.')

    def add_arguments(self, parser):
        parser.add_argument('--playgroup', default='demo-box-league',
                            help='Slug of the playgroup to use. Created if it does not exist.')
        parser.add_argument('--staff', action='append', default=[],
                            help='Username of an existing user to add as playgroup staff. Repeatable.')

    def handle(self, *args, **options):
        if not settings.DEBUG:
            raise CommandError(
                'Demo data uses a well-known password, so this only runs with DEBUG on.')
        with transaction.atomic():
            playgroup = self.get_playgroup(options['playgroup'])
            if playgroup.box_leagues.filter(name=LEAGUE_NAME).exists():
                raise CommandError(
                    f'{playgroup.name} already has a league named {LEAGUE_NAME}.')
            organizer = self.get_member(
                playgroup, ORGANIZER_USERNAME, is_staff=True)
            for username in options['staff']:
                self.add_existing_staff(playgroup, username)
            players = [
                self.get_member(playgroup, f'demo-player-{number:02d}')
                for number in range(1, PLAYER_COUNT + 1)
            ]
            league = self.make_league(playgroup, organizer, players)

        self.stdout.write(self.style.SUCCESS(
            f'Created {league.name} in {playgroup.name} (/pmc/pg/{playgroup.slug}/box-leagues/{league.pk}/).'))
        self.stdout.write(
            f'Sign in with <username>@{DEMO_EMAIL_DOMAIN} as {ORGANIZER_USERNAME} (staff) or '
            f'demo-player-01 to demo-player-{PLAYER_COUNT:02d}; the password is "{DEMO_PASSWORD}".')
        for line in self.describe(league):
            self.stdout.write(f'  {line}')

    def get_playgroup(self, slug):
        playgroup, _created = Playgroup.objects.get_or_create(
            slug=slug, defaults={'name': 'Demo Box League Group'})
        PlaygroupFeature.objects.update_or_create(
            playgroup=playgroup,
            feature=Feature.objects.get(key=Feature.Keys.BOX_LEAGUES),
            defaults={'is_enabled': True},
        )
        return playgroup

    def get_member(self, playgroup, username, is_staff=False):
        email = f'{username}@{DEMO_EMAIL_DOMAIN}'
        user, created = User.objects.get_or_create(
            username=username, defaults={'email': email})
        if created:
            user.set_password(DEMO_PASSWORD)
            user.save()
            EmailAddress.objects.create(
                user=user, email=email, verified=True, primary=True)
        member, _created = PlaygroupMember.objects.get_or_create(
            playgroup=playgroup, user=user, defaults={'is_staff': is_staff})
        return member

    def add_existing_staff(self, playgroup, username):
        try:
            user = User.objects.get(username=username)
        except User.DoesNotExist:
            raise CommandError(f'No user named {username}.')
        PlaygroupMember.objects.update_or_create(
            playgroup=playgroup, user=user, defaults={'is_staff': True})

    def make_league(self, playgroup, organizer, players):
        today = timezone.localdate()
        league = BoxLeague.objects.create(
            playgroup=playgroup,
            name=LEAGUE_NAME,
            description=(
                'A demo league. **Gold** has one box, **Silver** two and **Bronze** four. '
                'Play everyone in your box once each session.'),
            layout=BoxLeague.Layouts.PYRAMID,
            target_box_size=PLAYERS_PER_BOX,
            created_by=organizer.user,
        )
        league.rename_tiers(['Gold', 'Silver', 'Bronze'])
        for player in players:
            league.join(player)

        league.plan_next_session()
        first_session = league.start_session(
            today - timedelta(days=60), today - timedelta(days=30), allow_ties=True)
        self.record_results(league, first_session, leave_some_unplayed=False)

        league.plan_next_session()
        second_session = league.start_session(
            today - timedelta(days=29), today + timedelta(days=3))
        self.record_results(league, second_session, leave_some_unplayed=True)

        for leaving_player in self.players_leaving(second_session):
            league.leave(leaving_player)
        league.drop_from_session(self.player_dropping(second_session), organizer.user)
        league.join(self.get_member(playgroup, NEWCOMER_USERNAME))
        league.plan_next_session()
        return league

    def record_results(self, league, session, leave_some_unplayed):
        box_matches = BoxMatch.objects.filter(box__session=session).select_related(
            'match__player_one__user', 'match__player_two__user').order_by('pk')
        for match_index, box_match in enumerate(box_matches, start=1):
            if leave_some_unplayed and match_index % UNPLAYED_EVERY_NTH_MATCH == 0:
                continue
            match = box_match.match
            stronger_player = min(
                match.player_one, match.player_two, key=lambda member: member.user.username)
            is_tie = session.allow_ties and match_index % TIE_EVERY_NTH_MATCH == 0
            winner = None if is_tie else stronger_player
            league.record_result(box_match, winner, stronger_player.user)

    def players_leaving(self, session):
        summaries = session.get_box_summaries()
        top_box, bottom_box = summaries[0], summaries[-1]
        return [top_box.standings[1].member, bottom_box.standings[0].member]

    def player_dropping(self, session):
        silver_box = session.get_box_summaries()[1]
        return silver_box.standings[-1].member

    def names_of(self, member_ids):
        return ', '.join(sorted(
            str(member) for member in PlaygroupMember.objects.filter(pk__in=member_ids).select_related('user')))

    def describe(self, league):
        active_session = league.get_active_session()
        preview = league.get_proposed_session()
        dropped_member_ids = active_session.get_dropped_member_ids()
        leaving_member_ids = active_session.get_leaving_member_ids() - dropped_member_ids
        return [
            f'Session {active_session.number} is active with some results still to record.',
            f'Leaving after session {active_session.number}: {self.names_of(leaving_member_ids)}.',
            f'Dropped from session {active_session.number}: {self.names_of(dropped_member_ids)}.',
            f'{NEWCOMER_USERNAME} joined mid-session and is waiting for the next one.',
            f'Session {preview.number} is a staff-only preview, ready to adjust and start.',
        ]

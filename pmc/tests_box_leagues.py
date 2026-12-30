from datetime import date, timedelta
from itertools import combinations

from django.contrib.auth.models import User
from django.contrib.messages import get_messages
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import (
    Box, BoxLeague, BoxLeagueRuleViolation, BoxLeagueSession, BoxMatch, Feature, Match, MatchResult,
    Playgroup, PlaygroupFeature, PlaygroupMember,
)


SIMPLE_STORAGES = {
    'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
    'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
}


class BoxLeagueTestBase(TestCase):
    def setUp(self):
        self.playgroup = Playgroup.objects.create(name='Box Group', slug='box-group')
        self.enable_box_leagues_for(self.playgroup)
        self.organizer = self.create_member('organizer', is_staff=True)
        self.players = [self.create_member(f'player{number}') for number in range(1, 10)]
        self.league = BoxLeague.objects.create(
            playgroup=self.playgroup, name='Winter League', target_box_size=3)
        self.league.rename_tiers(['Gold', 'Silver', 'Bronze'])
        for player in self.players:
            self.league.join(player)

    def use_pyramid(self):
        self.league.layout = BoxLeague.Layouts.PYRAMID
        self.league.save()

    def enable_box_leagues_for(self, playgroup):
        PlaygroupFeature.objects.create(
            playgroup=playgroup, feature=Feature.objects.get(key=Feature.Keys.BOX_LEAGUES))

    def create_member(self, username, playgroup=None, is_staff=False):
        return PlaygroupMember.objects.create(
            playgroup=playgroup or self.playgroup,
            user=User.objects.create_user(username=username),
            is_staff=is_staff,
        )

    def player(self, number):
        return self.players[number - 1]

    def start_next_session(self, allow_ties=False):
        if self.league.get_proposed_session() is None:
            self.league.plan_next_session()
        return self.league.start_session(date(2026, 10, 1), date(2026, 11, 1), allow_ties=allow_ties)

    def allow_ties_in(self, session):
        session.allow_ties = True
        session.save()

    def empty_box_named(self, session, name):
        box = self.summary_named(session, name).box
        box.assignments.all().delete()
        return box

    def summary_named(self, session, name):
        return next(summary for summary in session.get_box_summaries() if summary.name == name)

    def usernames_in(self, session, name):
        return [standing.member.user.username for standing in self.summary_named(session, name).standings]

    def box_names_by_username(self, session):
        return {
            standing.member.user.username: summary.name
            for summary in session.get_box_summaries()
            for standing in summary.standings
        }

    def box_match_between(self, session, first, second):
        return BoxMatch.objects.select_related('match__player_one', 'match__player_two').get(
            box__session=session,
            match__player_one__in=[first, second],
            match__player_two__in=[first, second],
        )

    def record(self, session, winner, loser):
        self.league.record_result(self.box_match_between(session, winner, loser), winner, winner.user)

    def play_out(self, session, ranked_players):
        for stronger, weaker in combinations(ranked_players, 2):
            self.record(session, stronger, weaker)


class BoxLeagueTierTests(BoxLeagueTestBase):
    def test_unnamed_tiers_get_default_names(self):
        self.league.rename_tiers(['', 'Silver'])
        proposal = self.league.plan_next_session()
        self.assertEqual(
            [summary.name for summary in proposal.get_box_summaries()], ['Tier 1', 'Silver', 'Tier 3'])

    def test_pyramid_boxes_are_lettered_within_a_tier(self):
        self.use_pyramid()
        proposal = self.league.plan_next_session()
        self.assertEqual(
            [summary.name for summary in proposal.get_box_summaries()],
            ['Gold', 'Silver A', 'Silver B'])

    def test_league_tier_names_only_name_new_tiers(self):
        session = self.start_next_session()
        self.league.rename_tiers(['Diamond', 'Silver', 'Bronze', 'Iron'])
        self.assertEqual(set(self.usernames_in(session, 'Gold')), {'player1', 'player2', 'player3'})
        self.league.add_box(session, 4)
        self.assertEqual(session.get_box_summaries()[-1].name, 'Iron')

    def test_a_tier_with_one_box_shows_only_the_tier_name(self):
        session = self.start_next_session()
        added_box = self.league.add_box(session, 1)
        self.assertEqual(
            [summary.name for summary in session.get_box_summaries()][:2], ['Gold A', 'Gold B'])
        self.league.remove_box(added_box)
        self.assertEqual(session.get_box_summaries()[0].name, 'Gold')

    def test_unplayed_active_boxes_order_players_reproducibly(self):
        session = self.start_next_session()
        self.assertEqual(self.usernames_in(session, 'Gold'), self.usernames_in(session, 'Gold'))

    def test_suggested_end_date_respects_month_lengths(self):
        self.assertEqual(self.league.suggested_end_date(date(2026, 1, 31)), date(2026, 2, 28))
        self.assertEqual(self.league.suggested_end_date(date(2026, 12, 15)), date(2027, 1, 15))
        self.league.session_length_months = 3
        self.assertEqual(self.league.suggested_end_date(date(2026, 11, 30)), date(2027, 2, 28))


class BoxLeagueLifecycleTests(BoxLeagueTestBase):
    def test_first_proposal_places_players_in_join_order(self):
        proposal = self.league.plan_next_session()
        self.assertTrue(proposal.is_proposed())
        self.assertEqual(proposal.number, 1)
        self.assertEqual(self.usernames_in(proposal, 'Gold'), ['player1', 'player2', 'player3'])
        self.assertEqual(self.usernames_in(proposal, 'Bronze'), ['player7', 'player8', 'player9'])
        self.assertFalse(Match.objects.exists())

    def test_only_one_proposal_at_a_time(self):
        self.league.plan_next_session()
        with self.assertRaisesMessage(BoxLeagueRuleViolation, 'preview already exists'):
            self.league.plan_next_session()

    def test_starting_creates_every_pairing_in_each_box(self):
        session = self.start_next_session()
        self.assertTrue(session.is_active())
        self.assertEqual(session.starts_on, date(2026, 10, 1))
        self.assertEqual(BoxMatch.objects.filter(box__session=session).count(), 9)

    def test_starting_the_next_session_completes_the_previous_one(self):
        first_session = self.start_next_session()
        second_session = self.start_next_session()
        first_session.refresh_from_db()
        self.assertTrue(first_session.is_completed())
        self.assertTrue(second_session.is_active())
        self.assertEqual(second_session.number, 2)

    def test_session_cannot_end_before_it_starts(self):
        self.league.plan_next_session()
        with self.assertRaisesMessage(BoxLeagueRuleViolation, 'end on or after'):
            self.league.start_session(date(2026, 10, 2), date(2026, 10, 1))

    def test_starting_requires_placed_players_and_drops_empty_boxes(self):
        empty_league = BoxLeague.objects.create(playgroup=self.playgroup, name='Empty League')
        empty_league.plan_next_session()
        with self.assertRaisesMessage(BoxLeagueRuleViolation, 'Place at least one player'):
            empty_league.start_session(date(2026, 10, 1), date(2026, 11, 1))

        proposal = self.league.plan_next_session()
        for player in self.players[3:]:
            self.league.leave(player)
        session = self.league.start_session(date(2026, 10, 1), date(2026, 11, 1))
        self.assertEqual([summary.name for summary in session.get_box_summaries()], ['Gold'])

    def test_database_allows_one_proposed_session_per_league(self):
        self.league.plan_next_session()
        with self.assertRaises(IntegrityError), transaction.atomic():
            BoxLeagueSession.objects.create(
                league=self.league, number=99, status=BoxLeagueSession.SessionStatuses.PROPOSED)

    def test_discarding_a_proposal(self):
        self.league.plan_next_session()
        self.league.discard_proposal()
        self.assertFalse(BoxLeagueSession.objects.exists())

    def test_sessions_link_backwards_and_forwards(self):
        first_session = self.start_next_session()
        second_session = self.start_next_session()
        proposal = self.league.plan_next_session()
        self.assertIsNone(first_session.get_previous_session())
        self.assertEqual(first_session.get_next_session(), second_session)
        self.assertEqual(second_session.get_previous_session(), first_session)
        self.assertEqual(second_session.get_next_session(), proposal)
        self.assertIsNone(proposal.get_next_session())


class BoxLeagueMovementTests(BoxLeagueTestBase):
    def setUp(self):
        super().setUp()
        self.session = self.start_next_session()
        self.play_out(self.session, [self.player(1), self.player(2), self.player(3)])
        self.play_out(self.session, [self.player(4), self.player(5), self.player(6)])
        self.play_out(self.session, [self.player(7), self.player(8), self.player(9)])

    def test_standings_mark_promotion_and_relegation_zones(self):
        gold = self.summary_named(self.session, 'Gold')
        silver = self.summary_named(self.session, 'Silver')
        bronze = self.summary_named(self.session, 'Bronze')
        self.assertEqual([standing.points for standing in gold.standings], [4, 2, 0])
        self.assertEqual([standing.is_relegated for standing in gold.standings], [False, False, True])
        self.assertFalse(any(standing.is_promoted for standing in gold.standings))
        self.assertEqual([standing.is_promoted for standing in silver.standings], [True, False, False])
        self.assertEqual([standing.is_relegated for standing in silver.standings], [False, False, True])
        self.assertEqual([standing.is_promoted for standing in bronze.standings], [True, False, False])
        self.assertFalse(any(standing.is_relegated for standing in bronze.standings))

    def test_next_session_promotes_and_relegates_one_per_box(self):
        proposal = self.league.plan_next_session()
        self.assertEqual(self.usernames_in(proposal, 'Gold'), ['player1', 'player2', 'player4'])
        self.assertEqual(self.usernames_in(proposal, 'Silver'), ['player3', 'player5', 'player7'])
        self.assertEqual(self.usernames_in(proposal, 'Bronze'), ['player6', 'player8', 'player9'])

    def test_next_proposal_keeps_the_shape_when_the_league_layout_changes(self):
        self.use_pyramid()
        proposal = self.league.plan_next_session()
        self.assertEqual(
            [summary.name for summary in proposal.get_box_summaries()], ['Gold', 'Silver', 'Bronze'])

    def test_each_box_follows_its_own_counts(self):
        silver_box = self.summary_named(self.session, 'Silver').box
        silver_box.promotion_count = 2
        silver_box.relegation_count = 0
        silver_box.save()
        silver = self.summary_named(self.session, 'Silver')
        self.assertEqual([standing.is_promoted for standing in silver.standings], [True, True, False])
        self.assertFalse(any(standing.is_relegated for standing in silver.standings))
        proposal = self.league.plan_next_session()
        self.assertEqual(
            self.usernames_in(proposal, 'Gold'), ['player1', 'player2', 'player4', 'player5'])
        self.assertEqual(self.usernames_in(proposal, 'Silver'), ['player3', 'player6', 'player7'])
        self.assertEqual(self.usernames_in(proposal, 'Bronze'), ['player8', 'player9'])

    def test_boxes_without_movement_keep_everyone_in_place(self):
        Box.objects.filter(session=self.session).update(promotion_count=0, relegation_count=0)
        self.league.leave(self.player(2))
        proposal = self.league.plan_next_session()
        self.assertEqual(self.usernames_in(proposal, 'Gold'), ['player1', 'player3'])
        self.assertEqual(self.usernames_in(proposal, 'Silver'), ['player4', 'player5', 'player6'])
        self.assertEqual(self.usernames_in(proposal, 'Bronze'), ['player7', 'player8', 'player9'])

    def test_next_proposal_copies_box_names_and_counts(self):
        bronze_box = self.summary_named(self.session, 'Bronze').box
        bronze_box.name = 'Rookies'
        bronze_box.promotion_count = 2
        bronze_box.save()
        proposal = self.league.plan_next_session()
        proposed_bronze_box = self.summary_named(proposal, 'Bronze').box
        self.assertEqual(proposed_bronze_box.name, 'Rookies')
        self.assertEqual(proposed_bronze_box.promotion_count, 2)

    def test_rebalance_keeps_a_hand_made_shape(self):
        proposal = self.league.plan_next_session()
        self.league.add_box(proposal, 3)
        self.league.rebalance_proposal()
        self.assertEqual(
            [summary.name for summary in proposal.get_box_summaries()],
            ['Gold', 'Silver', 'Bronze A', 'Bronze B'])
        self.assertEqual(len(self.box_names_by_username(proposal)), 9)
        self.assertEqual(self.usernames_in(proposal, 'Gold'), ['player1', 'player2', 'player4'])


class BoxLeagueSizingTests(BoxLeagueTestBase):
    def test_box_count_follows_the_target_box_size(self):
        self.assertEqual(self.league.suggested_box_count(9), 3)
        self.assertEqual(self.league.suggested_box_count(1), 1)
        self.league.target_box_size = 5
        self.assertEqual(self.league.suggested_box_count(100), 20)

    def test_a_growing_league_keeps_its_boxes_and_adds_newcomers_at_the_bottom(self):
        self.start_next_session()
        for number in range(10, 16):
            self.league.join(self.create_member(f'player{number}'))
        proposal = self.league.plan_next_session()
        self.assertEqual(len(proposal.get_box_summaries()), 3)
        self.assertEqual(len(self.usernames_in(proposal, 'Bronze')), 9)

    def test_pyramid_shape_scales_with_players(self):
        self.use_pyramid()
        for number in range(10, 22):
            self.league.join(self.create_member(f'player{number}'))
        proposal = self.league.plan_next_session()
        self.assertEqual(
            [summary.name for summary in proposal.get_box_summaries()],
            ['Gold', 'Silver A', 'Silver B', 'Bronze A', 'Bronze B', 'Bronze C', 'Bronze D'])

    def test_first_session_boxes_take_the_league_counts(self):
        self.use_pyramid()
        self.league.promotion_count = 2
        self.league.save()
        proposal = self.league.plan_next_session()
        gold_box = self.summary_named(proposal, 'Gold').box
        silver_box = self.summary_named(proposal, 'Silver A').box
        self.assertEqual((gold_box.promotion_count, gold_box.relegation_count), (2, 2))
        self.assertEqual((silver_box.promotion_count, silver_box.relegation_count), (2, 1))

    def test_rebalancing_the_first_proposal_keeps_a_hand_made_shape(self):
        proposal = self.league.plan_next_session()
        self.league.remove_box(self.empty_box_named(proposal, 'Bronze'))
        self.league.rebalance_proposal()
        self.assertEqual(len(proposal.get_box_summaries()), 2)
        self.assertEqual(len(self.box_names_by_username(proposal)), 9)

    def test_adding_and_removing_boxes_mid_session(self):
        session = self.start_next_session()
        added_box = self.league.add_box(session, 2)
        self.assertEqual(
            [summary.name for summary in session.get_box_summaries()],
            ['Gold', 'Silver A', 'Silver B', 'Bronze'])
        self.league.remove_box(added_box)
        self.assertEqual(len(session.get_box_summaries()), 3)

    def test_new_bottom_tier_and_level_limits(self):
        session = self.start_next_session()
        self.league.add_box(session, 4)
        self.assertEqual(session.get_box_summaries()[-1].name, 'Tier 4')
        with self.assertRaisesMessage(BoxLeagueRuleViolation, 'existing tier or a new bottom tier'):
            self.league.add_box(session, 7)

    def test_boxes_with_players_cannot_be_removed(self):
        session = self.start_next_session()
        with self.assertRaisesMessage(BoxLeagueRuleViolation, 'Move everyone out'):
            self.league.remove_box(self.summary_named(session, 'Gold').box)


class BoxLeaguePyramidMovementTests(BoxLeagueTestBase):
    def test_top_box_sends_two_down_and_each_lower_box_sends_one_up(self):
        self.use_pyramid()
        session = self.start_next_session()
        self.assertEqual(set(self.usernames_in(session, 'Silver A')), {'player4', 'player7', 'player8'})
        self.play_out(session, [self.player(1), self.player(2), self.player(3)])
        self.play_out(session, [self.player(4), self.player(7), self.player(8)])
        self.play_out(session, [self.player(5), self.player(6), self.player(9)])

        gold = self.summary_named(session, 'Gold')
        self.assertEqual([standing.is_relegated for standing in gold.standings], [False, True, True])

        proposal = self.league.plan_next_session()
        self.assertEqual(set(self.usernames_in(proposal, 'Gold')), {'player1', 'player4', 'player5'})


class BoxLeagueProposalTests(BoxLeagueTestBase):
    def setUp(self):
        super().setUp()
        self.session = self.start_next_session()
        self.proposal = self.league.plan_next_session()

    def test_rebalance_places_the_whole_roster(self):
        bronze = self.summary_named(self.proposal, 'Bronze').box
        self.league.assign_to_box(self.player(1), bronze)
        self.league.rebalance_proposal()
        self.assertEqual(
            [len(summary.standings) for summary in self.proposal.get_box_summaries()], [3, 3, 3])

    def test_joining_during_a_proposal_places_in_the_bottom_tier(self):
        newcomer = self.create_member('newcomer')
        self.league.join(newcomer)
        self.assertEqual(self.box_names_by_username(self.proposal)['newcomer'], 'Bronze')
        self.assertNotIn('newcomer', self.box_names_by_username(self.session))

    def test_leaving_during_a_proposal_survives_a_rebalance(self):
        self.league.leave(self.player(2))
        self.assertNotIn('player2', self.box_names_by_username(self.proposal))
        self.league.rebalance_proposal()
        self.assertNotIn('player2', self.box_names_by_username(self.proposal))
        self.assertIn('player2', self.box_names_by_username(self.session))

    def test_proposal_goes_stale_when_the_roster_changes(self):
        self.assertFalse(self.proposal.is_stale_proposal())
        self.league.leave(self.player(2))
        self.assertTrue(self.proposal.is_stale_proposal())

    def test_proposal_goes_stale_when_boxes_change_mid_session(self):
        bronze = self.summary_named(self.session, 'Bronze').box
        self.league.assign_to_box(self.player(1), bronze)
        self.assertTrue(self.proposal.is_stale_proposal())

    def test_proposal_goes_stale_when_results_change(self):
        self.assertFalse(self.proposal.is_stale_proposal())
        self.record(self.session, self.player(1), self.player(2))
        self.assertTrue(self.proposal.is_stale_proposal())
        self.league.rebalance_proposal()
        self.proposal.refresh_from_db()
        self.assertFalse(self.proposal.is_stale_proposal())

    def test_placing_a_player_in_the_proposal_moves_them(self):
        bronze = self.summary_named(self.proposal, 'Bronze').box
        self.league.assign_to_box(self.player(1), bronze)
        self.assertEqual(self.box_names_by_username(self.proposal)['player1'], 'Bronze')


class BoxLeagueMidSessionTests(BoxLeagueTestBase):
    def setUp(self):
        super().setUp()
        self.session = self.start_next_session()
        self.record(self.session, self.player(1), self.player(3))
        self.silver = self.summary_named(self.session, 'Silver').box
        self.gold = self.summary_named(self.session, 'Gold').box

    def matches_involving(self, member):
        return Match.objects.filter(box_match__box__session=self.session).filter(
            player_one=member) | Match.objects.filter(
            box_match__box__session=self.session).filter(player_two=member)

    def test_moving_keeps_played_results_and_replaces_unplayed_matches(self):
        self.league.assign_to_box(self.player(3), self.silver)

        self.assertTrue(Match.objects.filter(pk=self.box_match_between(
            self.session, self.player(1), self.player(3)).match_id).exists())
        self.assertFalse(BoxMatch.objects.filter(
            box=self.gold, match__player_one__in=[self.player(2), self.player(3)],
            match__player_two__in=[self.player(2), self.player(3)]).exists())
        self.assertEqual(BoxMatch.objects.filter(box=self.silver).count(), 6)

        gold_standings = self.summary_named(self.session, 'Gold').standings
        self.assertEqual([standing.member for standing in gold_standings], [self.player(1), self.player(2)])
        self.assertEqual(gold_standings[0].played, 0)

    def test_moving_back_does_not_duplicate_played_pairings(self):
        self.league.assign_to_box(self.player(3), self.silver)
        self.league.assign_to_box(self.player(3), self.gold)
        self.assertEqual(self.matches_involving(self.player(3)).count(), 2)
        self.assertEqual(BoxMatch.objects.filter(box=self.silver).count(), 3)

    def test_pair_moved_together_keeps_their_result(self):
        self.league.assign_to_box(self.player(1), self.silver)
        self.league.assign_to_box(self.player(3), self.silver)
        silver_standings = self.summary_named(self.session, 'Silver').standings
        winner_standing = next(standing for standing in silver_standings if standing.member == self.player(1))
        self.assertEqual((winner_standing.played, winner_standing.points), (1, 2))

    def test_adding_a_new_player_into_a_box_creates_their_matches(self):
        newcomer = self.create_member('newcomer')
        bronze = self.summary_named(self.session, 'Bronze').box
        self.league.assign_to_box(newcomer, bronze)
        self.assertTrue(self.league.is_on_roster(newcomer))
        self.assertEqual(BoxMatch.objects.filter(box=bronze).count(), 6)

    def test_dropping_forfeits_pending_games_and_keeps_recorded_ones(self):
        self.league.drop_from_session(self.player(3), self.player(3).user)

        recorded = self.box_match_between(self.session, self.player(1), self.player(3)).match.result
        self.assertEqual((recorded.winner, recorded.is_forfeit), (self.player(1), False))
        forfeited = self.box_match_between(self.session, self.player(2), self.player(3)).match.result
        self.assertEqual((forfeited.winner, forfeited.is_forfeit), (self.player(2), True))

        gold_standings = self.summary_named(self.session, 'Gold').standings
        dropped_standing = next(standing for standing in gold_standings if standing.member == self.player(3))
        self.assertTrue(dropped_standing.is_dropped)
        self.assertEqual((dropped_standing.played, dropped_standing.points), (2, 0))
        self.assertTrue(self.league.is_on_roster(self.player(3)))

    def test_dropping_needs_a_live_spot_in_the_running_session(self):
        self.league.drop_from_session(self.player(3), self.player(3).user)
        with self.assertRaisesMessage(BoxLeagueRuleViolation, 'already dropped'):
            self.league.drop_from_session(self.player(3), self.player(3).user)
        with self.assertRaisesMessage(BoxLeagueRuleViolation, 'not playing in the current session'):
            self.league.drop_from_session(self.organizer, self.organizer.user)

    def test_dropped_players_cannot_be_moved(self):
        self.league.drop_from_session(self.player(3), self.player(3).user)
        with self.assertRaisesMessage(BoxLeagueRuleViolation, 'cannot be moved'):
            self.league.assign_to_box(self.player(3), self.silver)

    def test_new_arrivals_get_no_games_against_dropped_players(self):
        self.league.drop_from_session(self.player(3), self.player(3).user)
        newcomer = self.create_member('newcomer')
        self.league.assign_to_box(newcomer, self.gold)
        self.assertEqual(self.matches_involving(newcomer).count(), 2)
        self.assertFalse(self.matches_involving(newcomer).filter(result__isnull=False).exists())

    def test_forfeit_against_a_dropped_player_can_be_changed_but_not_cleared(self):
        self.league.drop_from_session(self.player(3), self.player(3).user)
        forfeited = self.box_match_between(self.session, self.player(2), self.player(3))
        with self.assertRaisesMessage(BoxLeagueRuleViolation, 'Change the result instead'):
            self.league.clear_result(forfeited, self.organizer.user)
        self.league.change_result(forfeited, self.player(3), self.organizer.user)
        forfeited.match.refresh_from_db()
        self.assertEqual(
            (forfeited.match.result.winner, forfeited.match.result.is_forfeit), (self.player(3), False))

    def test_dropped_players_take_no_movement_slot_and_restart_at_the_bottom(self):
        self.record(self.session, self.player(1), self.player(2))
        self.league.drop_from_session(self.player(3), self.player(3).user)

        gold_standings = self.summary_named(self.session, 'Gold').standings
        self.assertEqual(
            [(standing.member, standing.is_relegated) for standing in gold_standings],
            [(self.player(1), False), (self.player(2), True), (self.player(3), False)])

        proposal = self.league.plan_next_session()
        box_names = self.box_names_by_username(proposal)
        self.assertEqual(len(box_names), 9)
        self.assertEqual(box_names['player3'], 'Bronze')
        self.assertEqual(self.usernames_in(proposal, 'Bronze')[-1], 'player3')

    def test_leaving_players_finish_the_session_without_a_movement_slot(self):
        self.record(self.session, self.player(1), self.player(2))
        self.record(self.session, self.player(2), self.player(3))
        self.league.leave(self.player(3))

        gold_standings = self.summary_named(self.session, 'Gold').standings
        self.assertEqual(
            [(standing.member, standing.is_relegated, standing.is_leaving) for standing in gold_standings],
            [(self.player(1), False, False), (self.player(2), True, False), (self.player(3), False, True)])
        self.assertEqual(self.matches_involving(self.player(3)).count(), 2)

        proposal = self.league.plan_next_session()
        self.assertNotIn('player3', self.box_names_by_username(proposal))

    def test_rejoining_before_the_next_session_keeps_the_running_session_spot(self):
        self.league.leave(self.player(3))
        self.league.join(self.player(3))
        self.assertIn('player3', self.usernames_in(self.session, 'Gold'))
        gold_standings = self.summary_named(self.session, 'Gold').standings
        self.assertFalse(any(standing.is_leaving for standing in gold_standings))
        proposal = self.league.plan_next_session()
        self.assertIn('player3', self.box_names_by_username(proposal))

    def test_leaving_markers_are_not_shown_for_completed_sessions(self):
        self.league.leave(self.player(3))
        self.start_next_session()
        self.session.refresh_from_db()
        gold_standings = self.summary_named(self.session, 'Gold').standings
        self.assertFalse(any(standing.is_leaving for standing in gold_standings))

    def test_leaving_keeps_the_running_session_and_leaves_the_proposal(self):
        proposal = self.league.plan_next_session()
        self.league.leave(self.player(5))
        self.assertFalse(self.league.is_on_roster(self.player(5)))
        self.assertIn('player5', self.box_names_by_username(self.session))
        self.assertNotIn('player5', self.box_names_by_username(proposal))
        with self.assertRaisesMessage(BoxLeagueRuleViolation, 'is not in this league'):
            self.league.leave(self.player(5))

    def test_completed_sessions_cannot_be_changed(self):
        self.start_next_session()
        with self.assertRaisesMessage(BoxLeagueRuleViolation, 'Completed sessions cannot be changed'):
            self.league.assign_to_box(self.player(3), self.silver)


class BoxLeagueResultTests(BoxLeagueTestBase):
    def setUp(self):
        super().setUp()
        self.session = self.start_next_session()
        self.box_match = self.box_match_between(self.session, self.player(1), self.player(2))

    def test_participant_records_a_tie(self):
        self.allow_ties_in(self.session)
        self.league.record_result(self.box_match, None, self.player(2).user)
        gold = self.summary_named(self.session, 'Gold')
        self.assertEqual([standing.points for standing in gold.standings[:2]], [1, 1])

    def test_tie_cannot_be_recorded_unless_the_session_allows_ties(self):
        with self.assertRaisesMessage(BoxLeagueRuleViolation, 'Ties are not allowed in this session.'):
            self.league.record_result(self.box_match, None, self.player(2).user)
        self.assertFalse(MatchResult.objects.filter(match=self.box_match.match).exists())

    def test_result_cannot_be_changed_to_a_tie_unless_the_session_allows_ties(self):
        self.league.record_result(self.box_match, self.player(1), self.player(1).user)
        with self.assertRaisesMessage(BoxLeagueRuleViolation, 'Ties are not allowed in this session.'):
            self.league.change_result(self.box_match, None, self.organizer.user)
        self.assertEqual(MatchResult.objects.get(match=self.box_match.match).winner, self.player(1))

    def test_outsider_cannot_record(self):
        with self.assertRaises(PermissionDenied):
            self.league.record_result(self.box_match, self.player(1), self.player(5).user)

    def test_result_can_only_be_recorded_once(self):
        self.league.record_result(self.box_match, self.player(1), self.player(1).user)
        with self.assertRaisesMessage(BoxLeagueRuleViolation, 'already has a result'):
            self.league.record_result(self.box_match, self.player(2), self.player(2).user)

    def test_winner_must_be_in_the_match(self):
        with self.assertRaisesMessage(BoxLeagueRuleViolation, 'must be one of the players'):
            self.league.record_result(self.box_match, self.player(3), self.organizer.user)

    def test_completed_session_rejects_results(self):
        self.start_next_session()
        with self.assertRaisesMessage(BoxLeagueRuleViolation, 'only be recorded while the session is active'):
            self.league.record_result(self.box_match, self.player(1), self.player(1).user)

    def test_organizer_changes_and_clears_results(self):
        self.league.record_result(self.box_match, self.player(1), self.player(1).user)
        self.league.change_result(self.box_match, self.player(2), self.organizer.user)
        self.box_match.match.refresh_from_db()
        self.assertEqual(self.box_match.match.result.winner, self.player(2))

        self.league.clear_result(self.box_match, self.organizer.user)
        self.box_match = BoxMatch.objects.get(pk=self.box_match.pk)
        self.assertFalse(self.box_match.match.has_result())
        self.league.record_result(self.box_match, self.player(1), self.player(1).user)

    def test_players_cannot_change_or_clear(self):
        self.league.record_result(self.box_match, self.player(1), self.player(1).user)
        with self.assertRaises(PermissionDenied):
            self.league.change_result(self.box_match, self.player(2), self.player(2).user)
        with self.assertRaises(PermissionDenied):
            self.league.clear_result(self.box_match, self.player(2).user)

    def test_organizer_marks_and_unmarks_a_forfeit(self):
        self.league.record_result(self.box_match, self.player(1), self.player(1).user)
        self.league.change_result(self.box_match, self.player(1), self.organizer.user, is_forfeit=True)
        self.box_match.match.refresh_from_db()
        self.assertTrue(self.box_match.match.result.is_forfeit)
        self.league.change_result(self.box_match, self.player(1), self.organizer.user)
        self.box_match.match.refresh_from_db()
        self.assertFalse(self.box_match.match.result.is_forfeit)

    def test_a_forfeit_needs_a_winner(self):
        with self.assertRaisesMessage(BoxLeagueRuleViolation, 'A forfeit needs a winner'):
            self.league.record_result(self.box_match, None, self.organizer.user, is_forfeit=True)


@override_settings(STORAGES=SIMPLE_STORAGES)
class BoxLeagueViewTests(BoxLeagueTestBase):
    def league_url(self, name, *args):
        return reverse(name, args=[self.playgroup.slug, self.league.pk, *args])

    def message_texts(self, response):
        return [str(message) for message in get_messages(response.wsgi_request)]

    def test_disabled_feature_redirects_to_the_playgroup(self):
        PlaygroupFeature.objects.filter(playgroup=self.playgroup).update(is_enabled=False)
        self.client.force_login(self.organizer.user)
        playgroup_url = reverse('pmc-pg-detail', args=[self.playgroup.slug])
        self.assertRedirects(
            self.client.get(reverse('pmc-pg-box-leagues', args=[self.playgroup.slug])), playgroup_url)
        self.assertRedirects(self.client.get(self.league_url('pmc-pg-box-league-manage')), playgroup_url)
        response = self.client.get(playgroup_url)
        self.assertNotIn('Play', [str(link['name']) for link in response.context['nav_links']])
        self.assertRedirects(
            self.client.get(reverse('pmc-pg-play', args=[self.playgroup.slug])), playgroup_url)

    def test_non_members_are_redirected_to_the_playgroup(self):
        outsider = User.objects.create_user(username='outsider')
        self.client.force_login(outsider)
        playgroup_url = reverse('pmc-pg-detail', args=[self.playgroup.slug])
        for box_league_page_url in (
                reverse('pmc-pg-box-leagues', args=[self.playgroup.slug]),
                self.league_url('pmc-pg-box-league-detail')):
            response = self.client.get(box_league_page_url)
            self.assertRedirects(response, playgroup_url)
            self.assertIn('Box leagues are only available to playgroup members.',
                          self.message_texts(response))

    def sessions_tab_url(self):
        return self.league_url('pmc-pg-box-league-manage') + '?tab=sessions'

    def test_organizer_tools_are_sent_to_staff_only(self):
        self.start_next_session()
        self.client.force_login(self.organizer.user)
        organizer_response = self.client.get(self.sessions_tab_url())
        self.assertContains(organizer_response, 'place-player-dialog')
        self.assertIsNotNone(organizer_response.context['assignment_form'])
        self.client.force_login(self.player(1).user)
        self.assertNotEqual(self.client.get(self.sessions_tab_url()).status_code, 200)
        player_response = self.client.get(self.league_url('pmc-pg-box-league-detail'), follow=True)
        self.assertNotContains(player_response, 'place-player-dialog')
        self.assertIsNone(player_response.context['assignment_form'])
        self.assertIsNone(player_response.context['add_box_form'])

    def test_running_session_page_has_no_staff_card(self):
        session = self.start_next_session()
        self.client.force_login(self.organizer.user)
        response = self.client.get(self.league_url('pmc-pg-box-league-session', session.number))
        self.assertNotContains(response, 'card--staff')
        self.assertNotContains(response, 'place-player-dialog')
        self.assertIsNone(response.context['assignment_form'])
        self.assertContains(response, self.league_url('pmc-pg-box-league-manage'))

    def test_preview_page_keeps_its_staff_card(self):
        proposal = self.league.plan_next_session()
        self.client.force_login(self.organizer.user)
        response = self.client.get(self.league_url('pmc-pg-box-league-session', proposal.number))
        self.assertContains(response, 'card--staff')
        self.assertContains(response, 'Start Session')
        self.assertContains(response, 'Discard preview')
        self.assertContains(response, 'place-player-dialog')

    def test_sessions_tab_offers_organizer_actions_on_the_running_session_only(self):
        first_session = self.start_next_session()
        second_session = self.start_next_session()
        self.league.plan_next_session()
        self.client.force_login(self.organizer.user)
        response = self.client.get(self.sessions_tab_url())
        self.assertEqual(response.context['organized_session'], second_session)
        self.assertContains(response, f'Actions for session {second_session.number}')
        self.assertNotContains(response, f'Actions for session {first_session.number}')
        self.assertContains(response, 'Actions for session', count=1)
        for dialog_id in ('place-player-dialog', 'add-box-dialog', 'rename-tier-dialog'):
            self.assertContains(response, f'id="{dialog_id}"')
        self.assertContains(response, self.league_url('pmc-pg-box-league-assign', second_session.number))
        self.assertContains(response, 'name="return_to" value="sessions"')

    def test_sessions_tab_has_no_organizer_actions_without_a_running_session(self):
        self.league.plan_next_session()
        self.client.force_login(self.organizer.user)
        response = self.client.get(self.sessions_tab_url())
        self.assertNotIn('organized_session', response.context)
        self.assertNotContains(response, 'Actions for session')
        self.assertNotContains(response, 'place-player-dialog')

    def test_players_tab_does_not_carry_the_session_dialogs(self):
        self.start_next_session()
        self.client.force_login(self.organizer.user)
        response = self.client.get(self.league_url('pmc-pg-box-league-manage'))
        self.assertNotContains(response, 'place-player-dialog')

    def test_actions_from_the_sessions_tab_return_to_it(self):
        session = self.start_next_session()
        bronze = self.summary_named(session, 'Bronze').box
        self.client.force_login(self.organizer.user)

        response = self.client.post(self.league_url('pmc-pg-box-league-assign', session.number), {
            'member': self.player(1).pk,
            'box': bronze.pk,
            'return_to': 'sessions',
        })
        self.assertRedirects(response, self.sessions_tab_url())
        self.assertEqual(self.box_names_by_username(session)['player1'], 'Bronze')

        response = self.client.post(
            self.league_url('pmc-pg-box-league-box-add', session.number),
            {'level': bronze.level, 'return_to': 'sessions'})
        self.assertRedirects(response, self.sessions_tab_url())

        response = self.client.post(
            self.league_url('pmc-pg-box-league-tier-rename', session.number),
            {'level': 1, 'name': 'Platinum', 'return_to': 'sessions'})
        self.assertRedirects(response, self.sessions_tab_url())
        self.assertEqual(session.tiers.get(level=1).name, 'Platinum')

        response = self.client.post(
            self.league_url('pmc-pg-box-league-assign', session.number), {'return_to': 'sessions'})
        self.assertRedirects(response, self.sessions_tab_url())

    def test_sessions_tab_return_is_ignored_for_a_preview(self):
        proposal = self.league.plan_next_session()
        self.client.force_login(self.organizer.user)
        response = self.client.post(self.league_url('pmc-pg-box-league-assign', proposal.number), {
            'member': self.player(1).pk,
            'box': self.summary_named(proposal, 'Bronze').box.pk,
            'return_to': 'sessions',
        })
        self.assertRedirects(response, self.league_url('pmc-pg-box-league-session', proposal.number))

    def test_session_page_puts_the_next_step_above_the_description_and_boxes(self):
        self.league.description = 'Meet **Thursdays** at 6pm.'
        self.league.save()
        session = self.start_next_session()
        self.client.force_login(self.player(1).user)
        page = self.client.get(self.league_url('pmc-pg-box-league-session', session.number)).content.decode()
        self.assertLess(page.index('next-step'), page.index('<div class="split">'))
        self.assertLess(page.index('<div class="split">'), page.index('<strong>Thursdays</strong>'))
        self.assertLess(page.index('<strong>Thursdays</strong>'), page.index('aria-label="Tiers"'))

    def test_session_page_without_a_description_is_one_column(self):
        session = self.start_next_session()
        self.client.force_login(self.player(1).user)
        response = self.client.get(self.league_url('pmc-pg-box-league-session', session.number))
        self.assertNotContains(response, 'class="split"')
        self.assertContains(response, 'aria-label="Tiers"')

    def test_all_boxes_page_shows_every_tier(self):
        session = self.start_next_session()
        self.client.force_login(self.player(5).user)
        response = self.client.get(self.league_url('pmc-pg-box-league-boxes', session.number))
        self.assertEqual([tier.name for tier in response.context['tiers']], ['Gold', 'Silver', 'Bronze'])
        for box_name in ('Gold', 'Silver', 'Bronze'):
            self.assertContains(response, self.box_url(session, box_name))
        self.assertContains(response, 'Silver (you)')
        self.assertContains(response, self.league_url('pmc-pg-box-league-session', session.number))
        active_names = [str(link['name']) for link in response.context['nav_links'] if link['is_active']]
        self.assertEqual(active_names, ['Play'])

    def test_all_boxes_page_groups_pyramid_boxes_by_tier(self):
        self.use_pyramid()
        session = self.start_next_session()
        self.client.force_login(self.player(1).user)
        response = self.client.get(self.league_url('pmc-pg-box-league-boxes', session.number))
        self.assertEqual(
            [[summary.name for summary in tier.summaries] for tier in response.context['tiers']],
            [['Gold'], ['Silver A', 'Silver B']])
        self.assertContains(response, '2 boxes')

    def test_session_page_links_to_all_boxes_when_there_are_several_tiers(self):
        session = self.start_next_session()
        all_boxes_url = self.league_url('pmc-pg-box-league-boxes', session.number)
        self.client.force_login(self.player(1).user)
        response = self.client.get(self.league_url('pmc-pg-box-league-session', session.number))
        self.assertContains(response, f'href="{all_boxes_url}"')

        small_league = BoxLeague.objects.create(
            playgroup=self.playgroup, name='Small League', target_box_size=4)
        for number in (1, 2, 3):
            small_league.join(self.player(number))
        small_league.plan_next_session()
        small_session = small_league.start_session(date(2026, 10, 1), date(2026, 11, 1))
        small_league_urls = {'slug': self.playgroup.slug, 'league_id': small_league.pk, 'number': small_session.number}
        response = self.client.get(reverse('pmc-pg-box-league-session', kwargs=small_league_urls))
        self.assertEqual(len(response.context['tiers']), 1)
        small_all_boxes_url = reverse('pmc-pg-box-league-boxes', kwargs=small_league_urls)
        self.assertNotIn(f'href="{small_all_boxes_url}"', response.content.decode())

    def test_all_boxes_page_of_a_preview_is_hidden_from_players(self):
        proposal = self.league.plan_next_session()
        all_boxes_url = self.league_url('pmc-pg-box-league-boxes', proposal.number)
        self.client.force_login(self.player(1).user)
        self.assertEqual(self.client.get(all_boxes_url).status_code, 404)
        self.client.force_login(self.organizer.user)
        response = self.client.get(all_boxes_url)
        self.assertContains(response, 'staff-strip')
        self.assertContains(response, 'View box')

    def test_all_boxes_page_redirects_non_members(self):
        session = self.start_next_session()
        self.client.force_login(User.objects.create_user(username='outsider'))
        response = self.client.get(self.league_url('pmc-pg-box-league-boxes', session.number))
        self.assertRedirects(response, reverse('pmc-pg-detail', args=[self.playgroup.slug]))

    def test_nav_and_playgroup_page_show_box_leagues_when_enabled(self):
        self.client.force_login(self.player(1).user)
        response = self.client.get(reverse('pmc-pg-detail', args=[self.playgroup.slug]))
        self.assertIn('Play', [str(link['name']) for link in response.context['nav_links']])
        self.assertContains(response, 'Winter League')

    def test_play_page_lists_only_enabled_formats(self):
        self.client.force_login(self.player(1).user)
        response = self.client.get(reverse('pmc-pg-play', args=[self.playgroup.slug]))
        self.assertContains(response, 'Winter League')
        self.assertIsNone(response.context['ladders'])
        self.assertNotContains(response, 'Add Ladder')

    def test_play_link_is_active_on_box_league_pages(self):
        session = self.start_next_session()
        self.client.force_login(self.player(1).user)
        response = self.client.get(self.league_url('pmc-pg-box-league-session', session.number))
        active_names = [str(link['name']) for link in response.context['nav_links'] if link['is_active']]
        self.assertEqual(active_names, ['Play'])

    def test_next_step_points_players_to_their_next_game(self):
        session = self.start_next_session()
        self.client.force_login(self.player(1).user)
        response = self.client.get(self.league_url('pmc-pg-box-league-session', session.number))
        self.assertEqual(response.context['viewer_games_left'], 2)
        self.assertContains(response, self.league_url(
            'pmc-pg-box-league-match-result', response.context['viewer_next_match'].pk))

    def test_preview_next_step_tells_playing_staff_where_they_are_placed(self):
        self.league.join(self.organizer)
        proposal = self.league.plan_next_session()
        self.client.force_login(self.organizer.user)
        response = self.client.get(self.league_url('pmc-pg-box-league-session', proposal.number))
        self.assertContains(response, "You're placed in Bronze in the session 1 preview.")
        self.assertFalse(response.context['next_step_is_due'])
        self.assertNotContains(response, 'pulse-dot')
        self.assertNotContains(response, 'Confirm I')

    def test_unplayed_games_make_the_next_step_due(self):
        session = self.start_next_session()
        self.client.force_login(self.player(1).user)
        response = self.client.get(self.league_url('pmc-pg-box-league-session', session.number))
        self.assertTrue(response.context['next_step_is_due'])
        self.assertContains(response, 'Your move')

        self.play_out(session, [self.player(1), self.player(2), self.player(3)])
        response = self.client.get(self.league_url('pmc-pg-box-league-session', session.number))
        self.assertFalse(response.context['next_step_is_due'])

    def test_next_step_names_the_next_opponent_and_when_results_are_due(self):
        session = self.start_next_session()
        self.client.force_login(self.player(1).user)
        response = self.client.get(self.league_url('pmc-pg-box-league-session', session.number))
        opponent = response.context['viewer_next_match'].match.get_opponent(self.player(1))
        self.assertEqual(response.context['viewer_next_opponent'], opponent)
        self.assertContains(response, f'Next up: {opponent}.')
        self.assertContains(response, 'left to record by')
        self.assertContains(response, "<strong>You're in Gold.</strong>", html=True)

    def test_next_step_shows_the_viewers_rank_once_they_have_played(self):
        session = self.start_next_session()
        self.record(session, self.player(1), self.player(2))
        self.client.force_login(self.player(1).user)
        response = self.client.get(self.league_url('pmc-pg-box-league-session', session.number))
        self.assertContains(response, "<strong>You're 1st in Gold.</strong>", html=True)

    def test_completed_session_tells_players_where_they_finished(self):
        first_session = self.start_next_session()
        self.play_out(first_session, [self.player(4), self.player(5), self.player(6)])
        self.start_next_session()
        self.client.force_login(self.player(4).user)
        response = self.client.get(self.league_url('pmc-pg-box-league-session', first_session.number))
        self.assertContains(response, 'You finished 1st in Silver</strong> and moved up.')

    def test_preview_is_hidden_from_players(self):
        session = self.start_next_session()
        proposal = self.league.plan_next_session()
        preview_url = self.league_url('pmc-pg-box-league-session', proposal.number)
        preview_box_url = self.league_url(
            'pmc-pg-box-league-box', proposal.number, self.summary_named(proposal, 'Gold').box.pk)
        active_session_url = self.league_url('pmc-pg-box-league-session', session.number)
        self.client.force_login(self.player(1).user)
        self.assertEqual(self.client.get(preview_url).status_code, 404)
        self.assertEqual(self.client.get(preview_box_url).status_code, 404)
        self.assertEqual(self.client.get(self.league_url('pmc-pg-box-league-proposal')).status_code, 403)
        self.assertRedirects(self.client.get(self.league_url('pmc-pg-box-league-detail')), active_session_url)
        response = self.client.get(active_session_url)
        self.assertNotContains(response, preview_url)
        self.assertNotContains(response, 'Preview')
        self.assertIsNone(response.context['next_session'])

    def test_first_preview_is_hidden_from_players(self):
        proposal = self.league.plan_next_session()
        self.assertIsNone(self.league.get_current_session())
        self.client.force_login(self.player(1).user)
        response = self.client.get(self.league_url('pmc-pg-box-league-detail'))
        self.assertContains(response, 'No sessions yet')
        self.assertNotContains(response, self.league_url('pmc-pg-box-league-session', proposal.number))

    def test_staff_reach_the_preview_from_the_sessions_tab_and_the_current_session(self):
        session = self.start_next_session()
        active_session_url = self.league_url('pmc-pg-box-league-session', session.number)
        self.client.force_login(self.organizer.user)
        self.assertNotContains(self.client.get(active_session_url), 'Preview Next Session')
        self.assertContains(self.client.get(self.sessions_tab_url()), 'Preview Next Session')

        response = self.client.post(self.league_url('pmc-pg-box-league-plan'), follow=True)
        proposal = self.league.get_proposed_session()
        preview_url = self.league_url('pmc-pg-box-league-session', proposal.number)
        self.assertEqual(response.redirect_chain[-1][0], preview_url)
        self.assertContains(response, 'Start Session')
        self.assertContains(response, 'place-player-dialog')
        self.assertContains(response, 'staff-strip')
        self.assertRedirects(self.client.get(self.league_url('pmc-pg-box-league-detail')), active_session_url)
        response = self.client.get(active_session_url)
        self.assertContains(response, preview_url)
        self.assertContains(response, f'Session {proposal.number} (Preview)')
        response = self.client.get(self.sessions_tab_url())
        self.assertContains(response, 'Review Preview')
        self.assertContains(response, preview_url)

    def test_staff_preview_the_first_session_from_the_sessions_tab(self):
        self.client.force_login(self.organizer.user)
        response = self.client.get(self.league_url('pmc-pg-box-league-detail'))
        self.assertContains(response, 'No sessions yet')
        self.assertNotContains(response, 'Preview Next Session')
        self.assertContains(response, self.league_url('pmc-pg-box-league-manage'))
        self.assertContains(self.client.get(self.sessions_tab_url()), 'Preview Next Session')

    def departure_url(self):
        return self.league_url('pmc-pg-box-league-leave')

    def is_dropped(self, session, member):
        return session.assignments.get(member=member).is_dropped()

    def test_player_drops_from_the_session_through_the_dialog(self):
        session = self.start_next_session()
        session_url = self.league_url('pmc-pg-box-league-session', session.number)
        self.client.force_login(self.player(1).user)
        response = self.client.get(session_url)
        self.assertContains(response, 'departure-dialog')
        self.assertContains(response, 'Drop from session 1')
        self.assertContains(response, 'your 2 remaining games are recorded as wins')
        self.assertContains(response, 'Leave the league after this session')

        response = self.client.post(self.departure_url(), {'drop_from_session': 'on'})
        self.assertIn('You have dropped from this session.', self.message_texts(response))
        self.assertTrue(self.is_dropped(session, self.player(1)))
        self.assertTrue(self.league.is_on_roster(self.player(1)))

        response = self.client.get(session_url)
        self.assertContains(response, "You've dropped from session 1.")
        self.assertContains(response, "You'll be placed in the next session.")
        self.assertNotContains(response, 'Drop from session 1')
        self.assertFalse(response.context['next_step_is_due'])
        self.assertContains(response, '<span class="player__note">Dropped</span>', html=True)

    def test_player_leaves_after_the_session_and_can_change_their_mind(self):
        session = self.start_next_session()
        session_url = self.league_url('pmc-pg-box-league-session', session.number)
        self.client.force_login(self.player(1).user)
        response = self.client.post(self.departure_url(), {'leave_league': 'on'})
        self.assertIn('You have left the league.', self.message_texts(response))
        self.assertFalse(self.league.is_on_roster(self.player(1)))
        self.assertFalse(self.is_dropped(session, self.player(1)))

        response = self.client.get(session_url)
        self.assertContains(response, "You've left the league")
        self.assertContains(response, 'Open Match')
        self.assertContains(response, 'Stay in the League')
        self.assertContains(response, 'Drop from session 1')
        self.assertNotContains(response, 'Leave the league after this session')
        self.assertContains(response, '<span class="player__note">Leaving</span>', html=True)

        self.client.post(self.league_url('pmc-pg-box-league-join'))
        self.assertTrue(self.league.is_on_roster(self.player(1)))
        self.assertNotContains(self.client.get(session_url), 'Stay in the League')

    def test_player_drops_and_leaves_together(self):
        session = self.start_next_session()
        self.client.force_login(self.player(1).user)
        response = self.client.post(
            self.departure_url(), {'drop_from_session': 'on', 'leave_league': 'on'})
        self.assertIn('You have dropped from this session and left the league.', self.message_texts(response))
        self.assertTrue(self.is_dropped(session, self.player(1)))
        self.assertFalse(self.league.is_on_roster(self.player(1)))

        response = self.client.get(self.league_url('pmc-pg-box-league-session', session.number))
        self.assertContains(response, "You've dropped from session 1 and left the league.")
        self.assertContains(response, 'Join League')
        self.assertNotContains(response, 'departure-dialog')

    def test_departure_needs_a_choice(self):
        session = self.start_next_session()
        self.client.force_login(self.player(1).user)
        response = self.client.post(self.departure_url(), {})
        self.assertIn('Choose at least one option.', self.message_texts(response))
        self.assertTrue(self.league.is_on_roster(self.player(1)))
        self.assertFalse(self.is_dropped(session, self.player(1)))

    def test_departure_is_refused_for_players_outside_the_league(self):
        self.start_next_session()
        self.client.force_login(self.organizer.user)
        response = self.client.post(self.departure_url(), {'leave_league': 'on'})
        self.assertIn('You are not in this league.', self.message_texts(response))

    def test_players_cannot_drop_twice_by_posting_again(self):
        session = self.start_next_session()
        self.league.drop_from_session(self.player(1), self.player(1).user)
        self.client.force_login(self.player(1).user)
        response = self.client.post(self.departure_url(), {'drop_from_session': 'on'})
        self.assertIn('Choose at least one option.', self.message_texts(response))
        self.assertTrue(self.is_dropped(session, self.player(1)))

    def test_staff_drop_a_player_from_the_manage_page(self):
        session = self.start_next_session()
        drop_url = self.league_url('pmc-pg-box-league-member-drop', self.player(1).pk)
        self.client.force_login(self.player(2).user)
        self.assertEqual(self.client.post(drop_url).status_code, 403)
        self.assertFalse(self.is_dropped(session, self.player(1)))

        self.client.force_login(self.organizer.user)
        response = self.client.post(drop_url, HTTP_HX_REQUEST='true')
        self.assertEqual(response['HX-Redirect'], self.league_url('pmc-pg-box-league-manage'))
        self.assertTrue(self.is_dropped(session, self.player(1)))
        response = self.client.get(self.league_url('pmc-pg-box-league-manage'))
        self.assertContains(response, '<span class="chip chip--outline">Dropped</span>', html=True)
        self.assertNotContains(response, drop_url)

    def test_manage_page_keeps_listing_players_who_are_finishing_the_session(self):
        self.start_next_session()
        self.league.leave(self.player(1))
        self.client.force_login(self.organizer.user)
        response = self.client.get(self.league_url('pmc-pg-box-league-manage'))
        self.assertContains(response, '<span class="chip chip--outline">Leaving</span>', html=True)
        self.assertContains(response, self.league_url('pmc-pg-box-league-member-drop', self.player(1).pk))
        self.assertNotContains(
            response, self.league_url('pmc-pg-box-league-member-remove', self.player(1).pk))

    def test_staff_record_a_forfeit_through_the_result_form(self):
        session = self.start_next_session(allow_ties=True)
        box_match = self.box_match_between(session, self.player(1), self.player(2))
        result_url = self.league_url('pmc-pg-box-league-match-result', box_match.pk)

        self.client.force_login(self.player(1).user)
        self.assertNotContains(self.client.get(result_url), 'Record as a forfeit win')
        self.client.post(result_url, {'outcome': 'player_one', 'is_forfeit': 'on'})
        box_match.match.refresh_from_db()
        self.assertFalse(box_match.match.result.is_forfeit)

        self.client.force_login(self.organizer.user)
        self.assertContains(self.client.get(result_url), 'Record as a forfeit win')
        response = self.client.post(result_url, {'outcome': 'tie', 'is_forfeit': 'on'})
        self.assertContains(response, 'A forfeit needs a winner.')
        self.client.post(result_url, {'outcome': 'player_one', 'is_forfeit': 'on'})
        box_match.match.refresh_from_db()
        self.assertTrue(box_match.match.result.is_forfeit)
        self.assertTrue(self.client.get(result_url).context['form'].initial['is_forfeit'])
        self.assertContains(
            self.client.get(self.box_url(session, 'Gold')),
            '<span class="chip chip--outline">Forfeit</span>', html=True)

    def test_result_page_offers_no_clearing_once_a_player_has_dropped(self):
        session = self.start_next_session()
        self.league.drop_from_session(self.player(2), self.player(2).user)
        box_match = self.box_match_between(session, self.player(1), self.player(2))
        self.client.force_login(self.organizer.user)
        response = self.client.get(self.league_url('pmc-pg-box-league-match-result', box_match.pk))
        self.assertNotContains(response, 'Clear this result')

    def box_url(self, session, box_name):
        return self.league_url(
            'pmc-pg-box-league-box', session.number, self.summary_named(session, box_name).box.pk)

    def test_session_page_opens_on_the_viewers_tier(self):
        session = self.start_next_session()
        self.client.force_login(self.player(5).user)
        response = self.client.get(self.league_url('pmc-pg-box-league-session', session.number))
        self.assertEqual(response.context['selected_tier'].name, 'Silver')
        self.assertEqual([tier.name for tier in response.context['tiers']], ['Gold', 'Silver', 'Bronze'])
        self.assertContains(response, 'Silver (you)')
        self.assertContains(response, self.box_url(session, 'Silver'))
        self.assertNotContains(response, self.box_url(session, 'Gold'))

    def test_session_page_opens_on_the_top_tier_for_viewers_without_a_box(self):
        session = self.start_next_session()
        self.client.force_login(self.organizer.user)
        response = self.client.get(self.league_url('pmc-pg-box-league-session', session.number))
        self.assertEqual(response.context['selected_tier'].name, 'Gold')

    def test_session_page_switches_tiers(self):
        session = self.start_next_session()
        self.client.force_login(self.player(1).user)
        session_url = self.league_url('pmc-pg-box-league-session', session.number)
        response = self.client.get(session_url + '?tier=3')
        self.assertEqual(response.context['selected_tier'].name, 'Bronze')
        self.assertContains(response, self.box_url(session, 'Bronze'))
        self.assertContains(response, reverse(
            'pmc-pg-member-detail', args=[self.playgroup.slug, self.player(7).user.username]))

    def test_session_page_ignores_unknown_tiers(self):
        session = self.start_next_session()
        self.client.force_login(self.player(1).user)
        session_url = self.league_url('pmc-pg-box-league-session', session.number)
        for unknown_tier in ('99', 'gold', ''):
            response = self.client.get(session_url, {'tier': unknown_tier})
            self.assertEqual(response.context['selected_tier'].name, 'Gold')

    def test_session_page_shows_how_many_games_each_box_has_played(self):
        session = self.start_next_session()
        self.record(session, self.player(1), self.player(2))
        self.client.force_login(self.player(1).user)
        response = self.client.get(self.league_url('pmc-pg-box-league-session', session.number))
        self.assertContains(response, '1 of 3 games played')

    def test_preview_session_page_has_tiers_and_no_game_counts(self):
        proposal = self.league.plan_next_session()
        self.client.force_login(self.organizer.user)
        response = self.client.get(self.league_url('pmc-pg-box-league-session', proposal.number))
        self.assertEqual(response.context['selected_tier'].name, 'Gold')
        self.assertContains(response, 'View box')
        self.assertNotContains(response, 'games played')

    def test_box_page_shows_standings_games_to_play_and_results(self):
        session = self.start_next_session()
        self.record(session, self.player(1), self.player(2))
        self.client.force_login(self.player(1).user)
        response = self.client.get(self.box_url(session, 'Gold'))
        self.assertEqual(response.context['summary'].name, 'Gold')
        self.assertEqual(len(response.context['unplayed_matches']), 2)
        self.assertEqual(
            [len(result_day.box_matches) for result_day in response.context['result_days']], [1])
        self.assertContains(response, f'{self.player(1)} beat {self.player(2)}')
        self.assertContains(response, 'Your box')
        self.assertContains(response, 'Your rank')
        self.assertContains(response, '1/3')
        self.assertContains(response, 'Bottom 1 moves down to Silver.')
        self.assertContains(response, self.league_url(
            'pmc-pg-box-league-match-result',
            self.box_match_between(session, self.player(1), self.player(3)).pk))
        self.assertContains(
            response, self.league_url('pmc-pg-box-league-session', session.number) + '?tier=1')

    def test_box_page_for_another_box_has_no_next_step_or_record_links(self):
        session = self.start_next_session()
        self.client.force_login(self.player(1).user)
        response = self.client.get(self.box_url(session, 'Silver'))
        self.assertNotContains(response, 'Your box')
        self.assertNotContains(response, 'next-step')
        self.assertNotContains(response, 'Open match')
        self.assertContains(response, 'Top 1 moves up to Gold.')
        self.assertContains(response, self.box_url(session, 'Gold'))
        self.assertContains(response, self.box_url(session, 'Bronze'))

    def test_box_page_lists_only_games_between_current_box_players(self):
        session = self.start_next_session()
        self.record(session, self.player(1), self.player(2))
        self.league.assign_to_box(self.player(2), self.summary_named(session, 'Bronze').box)
        self.client.force_login(self.player(1).user)
        response = self.client.get(self.box_url(session, 'Gold'))
        self.assertEqual(response.context['result_days'], [])
        self.assertEqual(len(response.context['unplayed_matches']), 1)
        self.assertContains(response, '0/1')

    def test_box_page_dates_a_changed_result_by_its_latest_change(self):
        session = self.start_next_session()
        box_match = self.box_match_between(session, self.player(1), self.player(2))
        self.league.record_result(box_match, self.player(1), self.player(1).user)
        MatchResult.objects.filter(match=box_match.match).update(
            created_on=timezone.now() - timedelta(days=5), updated_on=timezone.now() - timedelta(days=5))
        box_match.match.refresh_from_db()
        self.league.change_result(box_match, self.player(2), self.organizer.user)
        self.client.force_login(self.player(1).user)
        response = self.client.get(self.box_url(session, 'Gold'))
        self.assertEqual(
            [result_day.day for result_day in response.context['result_days']], [timezone.localdate()])

    def test_box_page_lets_staff_change_results(self):
        session = self.start_next_session()
        self.record(session, self.player(1), self.player(2))
        self.client.force_login(self.organizer.user)
        response = self.client.get(self.box_url(session, 'Gold'))
        self.assertContains(response, 'Change result')

    def test_preview_box_page_lists_players_only(self):
        proposal = self.league.plan_next_session()
        self.client.force_login(self.organizer.user)
        response = self.client.get(self.box_url(proposal, 'Gold'))
        self.assertContains(response, 'Preview Players')
        self.assertNotContains(response, 'Not yet')
        self.assertNotContains(response, 'Latest Results')
        self.assertNotContains(response, 'Still to Play')

    def test_completed_box_page_is_read_only(self):
        first_session = self.start_next_session()
        self.record(first_session, self.player(1), self.player(2))
        self.start_next_session()
        self.client.force_login(self.organizer.user)
        response = self.client.get(self.box_url(first_session, 'Gold'))
        self.assertContains(response, 'Latest Results')
        self.assertNotContains(response, 'Still to Play')
        self.assertNotContains(response, 'Change result')

    def test_box_from_another_session_is_not_found(self):
        first_session = self.start_next_session()
        second_session = self.start_next_session()
        first_gold = self.summary_named(first_session, 'Gold').box
        self.client.force_login(self.player(1).user)
        response = self.client.get(
            self.league_url('pmc-pg-box-league-box', second_session.number, first_gold.pk))
        self.assertEqual(response.status_code, 404)

    def test_box_page_redirects_non_members_to_the_playgroup(self):
        session = self.start_next_session()
        self.client.force_login(User.objects.create_user(username='outsider'))
        response = self.client.get(self.box_url(session, 'Gold'))
        self.assertRedirects(response, reverse('pmc-pg-detail', args=[self.playgroup.slug]))

    def test_recording_changing_and_clearing_a_result_return_to_the_box_page(self):
        session = self.start_next_session()
        box_match = self.box_match_between(session, self.player(1), self.player(2))
        result_url = self.league_url('pmc-pg-box-league-match-result', box_match.pk)
        gold_url = self.box_url(session, 'Gold')

        self.client.force_login(self.player(1).user)
        self.assertContains(self.client.get(result_url), f'href="{gold_url}"')
        self.assertRedirects(self.client.post(result_url, {'outcome': 'player_one'}), gold_url)
        self.assertRedirects(self.client.get(result_url), gold_url)

        self.client.force_login(self.organizer.user)
        self.assertRedirects(self.client.post(result_url, {'outcome': 'player_two'}), gold_url)
        self.assertRedirects(
            self.client.post(self.league_url('pmc-pg-box-league-match-clear', box_match.pk)), gold_url)

    def test_recording_in_a_completed_session_returns_to_the_box_page(self):
        first_session = self.start_next_session()
        box_match = self.box_match_between(first_session, self.player(1), self.player(2))
        self.start_next_session()
        self.client.force_login(self.player(1).user)
        response = self.client.get(self.league_url('pmc-pg-box-league-match-result', box_match.pk))
        self.assertRedirects(response, self.box_url(first_session, 'Gold'))

    def test_match_result_page_shows_when_the_result_is_due(self):
        session = self.start_next_session()
        box_match = self.box_match_between(session, self.player(1), self.player(2))
        self.client.force_login(self.player(1).user)
        response = self.client.get(self.league_url('pmc-pg-box-league-match-result', box_match.pk))
        self.assertContains(response, 'Result due')

    def test_session_page_explains_how_the_league_works(self):
        self.client.force_login(self.player(1).user)
        response = self.client.get(self.league_url('pmc-pg-box-league-detail'))
        self.assertContains(response, '<li>3 per box</li>', html=True)
        self.assertContains(response, '<li>1-month sessions</li>', html=True)

    def test_box_page_explains_movement_from_its_own_counts(self):
        session = self.start_next_session()
        silver_box = self.summary_named(session, 'Silver').box
        silver_box.promotion_count = 2
        silver_box.relegation_count = 0
        silver_box.save()
        self.client.force_login(self.player(1).user)
        response = self.client.get(
            self.league_url('pmc-pg-box-league-box', session.number, silver_box.pk))
        self.assertContains(response, 'Top 2 move up to Gold.')
        self.assertNotContains(response, 'down to')

    def test_session_page_shows_the_league_description_as_markdown(self):
        self.league.description = 'Meet **Thursdays** at 6pm.'
        self.league.save()
        session = self.start_next_session()
        self.client.force_login(self.player(1).user)
        response = self.client.get(self.league_url('pmc-pg-box-league-session', session.number))
        self.assertContains(response, '<strong>Thursdays</strong>')

    def test_organizers_set_the_league_description(self):
        self.client.force_login(self.organizer.user)
        self.client.post(reverse('pmc-pg-box-league-new', args=[self.playgroup.slug]), {
            'name': 'Spring League',
            'description': 'Bring two decks.',
            'layout': 'linear',
            'target_box_size': 4,
            'promotion_count': 1,
            'relegation_count': 1,
            'session_length_months': 1,
        })
        self.assertEqual(BoxLeague.objects.get(name='Spring League').description, 'Bring two decks.')

    def test_manage_tabs(self):
        self.start_next_session()
        self.client.force_login(self.organizer.user)
        response = self.client.get(self.league_url('pmc-pg-box-league-manage') + '?tab=sessions')
        self.assertEqual(response.context['active_tab'], 'sessions')
        self.assertContains(response, 'Preview Next Session')
        response = self.client.get(self.league_url('pmc-pg-box-league-manage'))
        self.assertEqual(response.context['active_tab'], 'players')
        self.assertContains(response, 'Drop from session 1')

    def test_add_and_remove_box_views(self):
        proposal = self.league.plan_next_session()
        self.client.force_login(self.organizer.user)
        self.client.post(self.league_url('pmc-pg-box-league-box-add', proposal.number), {'level': 3})
        self.assertEqual(len(proposal.get_box_summaries()), 4)
        empty_box = proposal.get_box_summaries()[-1].box
        self.client.post(self.league_url('pmc-pg-box-league-box-remove', proposal.number, empty_box.pk))
        self.assertEqual(len(proposal.get_box_summaries()), 3)

    def test_rename_tier_view_renames_the_session_tier_only(self):
        proposal = self.league.plan_next_session()
        rename_url = self.league_url('pmc-pg-box-league-tier-rename', proposal.number)
        self.client.force_login(self.player(1).user)
        self.client.post(rename_url, {'level': 1, 'name': 'Platinum'})
        self.assertEqual(proposal.tiers.get(level=1).name, 'Gold')
        self.client.force_login(self.organizer.user)
        self.client.post(rename_url, {'level': 1, 'name': '   '})
        self.assertEqual(proposal.tiers.get(level=1).name, 'Gold')
        self.client.post(rename_url, {'level': 1, 'name': ' Platinum '})
        self.assertEqual(proposal.tiers.get(level=1).name, 'Platinum')
        self.assertEqual(proposal.get_box_summaries()[0].name, 'Platinum')
        self.assertEqual(self.league.get_tier_name(1), 'Gold')

    def test_renamed_tier_is_carried_into_the_next_proposal(self):
        session = self.start_next_session()
        self.league.rename_tier(session, 1, 'Platinum')
        proposal = self.league.plan_next_session()
        self.assertEqual(proposal.tiers.get(level=1).name, 'Platinum')

    def test_completed_session_tiers_cannot_be_renamed(self):
        first_session = self.start_next_session()
        self.start_next_session()
        with self.assertRaises(BoxLeagueRuleViolation):
            self.league.rename_tier(first_session, 1, 'Platinum')

    def test_league_home_redirects_to_the_current_session(self):
        session = self.start_next_session()
        self.client.force_login(self.player(1).user)
        response = self.client.get(self.league_url('pmc-pg-box-league-detail'))
        self.assertRedirects(response, self.league_url('pmc-pg-box-league-session', session.number))

    def test_league_home_without_sessions_renders_an_empty_state(self):
        self.client.force_login(self.player(1).user)
        response = self.client.get(self.league_url('pmc-pg-box-league-detail'))
        self.assertContains(response, 'No sessions yet')

    def test_session_page_shows_your_box_and_session_links(self):
        first_session = self.start_next_session()
        second_session = self.start_next_session()
        self.client.force_login(self.player(5).user)
        response = self.client.get(self.league_url('pmc-pg-box-league-session', second_session.number))
        self.assertEqual(response.context['viewer_summary'].name, 'Silver')
        self.assertContains(response, self.league_url('pmc-pg-box-league-session', first_session.number))

    def test_result_form_offers_a_tie_only_when_the_session_allows_ties(self):
        session = self.start_next_session()
        box_match = self.box_match_between(session, self.player(1), self.player(2))
        result_url = self.league_url('pmc-pg-box-league-match-result', box_match.pk)
        self.client.force_login(self.player(2).user)

        def outcome_values():
            return [value for value, _label in self.client.get(result_url).context['form'].fields['outcome'].choices]

        self.assertNotIn('tie', outcome_values())
        self.client.post(result_url, {'outcome': 'tie'})
        box_match.match.refresh_from_db()
        self.assertFalse(box_match.match.has_result())

        self.allow_ties_in(session)
        self.assertIn('tie', outcome_values())

    def test_standings_show_ties_only_when_the_session_allows_ties(self):
        session = self.start_next_session()
        self.record(session, self.player(1), self.player(2))
        self.client.force_login(self.player(1).user)
        box_url = self.box_url(session, 'Gold')

        response = self.client.get(box_url)
        self.assertContains(response, '<th class="n table__wide">W-L</th>', html=True)
        self.assertContains(response, '<td class="n table__wide">1-0</td>', html=True)

        self.allow_ties_in(session)
        response = self.client.get(box_url)
        self.assertContains(response, '<th class="n table__wide">W-T-L</th>', html=True)
        self.assertContains(response, '<td class="n table__wide">1-0-0</td>', html=True)

    def test_record_result_view_for_participants_only(self):
        session = self.start_next_session(allow_ties=True)
        box_match = self.box_match_between(session, self.player(1), self.player(2))
        result_url = self.league_url('pmc-pg-box-league-match-result', box_match.pk)

        self.client.force_login(self.player(5).user)
        self.assertEqual(self.client.get(result_url).status_code, 403)

        self.client.force_login(self.player(2).user)
        self.client.post(result_url, {'outcome': 'tie'})
        box_match.match.refresh_from_db()
        self.assertTrue(box_match.match.result.is_tie())

        response = self.client.get(result_url)
        self.assertIn('This match already has a result. Ask an organizer to change it.',
                      self.message_texts(response))

    def test_organizer_changes_and_clears_a_result_through_views(self):
        session = self.start_next_session()
        box_match = self.box_match_between(session, self.player(1), self.player(2))
        self.league.record_result(box_match, self.player(1), self.player(1).user)
        self.client.force_login(self.organizer.user)
        result_url = self.league_url('pmc-pg-box-league-match-result', box_match.pk)

        response = self.client.get(result_url)
        self.assertEqual(response.context['form'].initial['outcome'], 'player_one')
        self.client.post(result_url, {'outcome': 'player_two'})
        box_match.match.refresh_from_db()
        self.assertEqual(box_match.match.result.winner, self.player(2))

        self.client.post(self.league_url('pmc-pg-box-league-match-clear', box_match.pk))
        self.assertFalse(Match.objects.get(pk=box_match.match_id).has_result())

    def test_create_league(self):
        self.client.force_login(self.organizer.user)
        response = self.client.post(reverse('pmc-pg-box-league-new', args=[self.playgroup.slug]), {
            'name': 'Spring League',
            'layout': 'pyramid',
            'target_box_size': 4,
            'promotion_count': 1,
            'relegation_count': 1,
            'session_length_months': 1,
        })
        league = BoxLeague.objects.get(name='Spring League')
        self.assertRedirects(response, reverse(
            'pmc-pg-box-league-manage', args=[self.playgroup.slug, league.pk]))
        self.assertEqual((league.layout, league.target_box_size), ('pyramid', 4))

    def test_create_league_requires_at_least_two_players_per_box(self):
        self.client.force_login(self.organizer.user)
        response = self.client.post(reverse('pmc-pg-box-league-new', args=[self.playgroup.slug]), {
            'name': 'Tiny League',
            'layout': 'linear',
            'target_box_size': 1,
            'promotion_count': 1,
            'relegation_count': 1,
            'session_length_months': 1,
        })
        self.assertEqual(response.status_code, 200)
        self.assertFalse(BoxLeague.objects.filter(name='Tiny League').exists())

    def test_edit_league_renames_tiers(self):
        self.client.force_login(self.organizer.user)
        response = self.client.post(self.league_url('pmc-pg-box-league-edit'), {
            'name': 'Winter League',
            'layout': 'linear',
            'target_box_size': 3,
            'promotion_count': 1,
            'relegation_count': 1,
            'session_length_months': 1,
            'tiers-TOTAL_FORMS': 4,
            'tiers-INITIAL_FORMS': 3,
            'tiers-MIN_NUM_FORMS': 0,
            'tiers-MAX_NUM_FORMS': 1000,
            'tiers-0-name': 'Champions',
            'tiers-1-name': 'Challengers',
            'tiers-2-name': 'Bronze',
            'tiers-2-DELETE': 'on',
            'tiers-3-name': '',
        })
        self.assertRedirects(response, self.league_url('pmc-pg-box-league-edit'))
        self.assertEqual(
            [(tier.level, tier.name) for tier in self.league.get_tiers()],
            [(1, 'Champions'), (2, 'Challengers')])

    def test_settings_page_adds_and_removes_tier_names_without_saving_between(self):
        self.client.force_login(self.organizer.user)
        settings_page = self.client.get(self.league_url('pmc-pg-box-league-edit'))
        self.assertContains(settings_page, 'data-tier-add')
        self.assertContains(settings_page, 'data-tier-remove', count=4)
        self.assertContains(settings_page, 'tiers-__prefix__-name')
        self.assertEqual(settings_page.context['tier_formset'].total_form_count(), 3)

    def test_edit_league_adds_several_tiers_in_one_save(self):
        self.client.force_login(self.organizer.user)
        self.client.post(self.league_url('pmc-pg-box-league-edit'), {
            'name': 'Winter League',
            'layout': 'linear',
            'target_box_size': 3,
            'promotion_count': 1,
            'relegation_count': 1,
            'session_length_months': 1,
            'tiers-TOTAL_FORMS': 5,
            'tiers-INITIAL_FORMS': 3,
            'tiers-0-name': 'Gold',
            'tiers-1-name': 'Silver',
            'tiers-2-name': 'Bronze',
            'tiers-3-name': 'Iron',
            'tiers-4-name': 'Tin',
        })
        self.assertEqual(
            [tier.name for tier in self.league.get_tiers()],
            ['Gold', 'Silver', 'Bronze', 'Iron', 'Tin'])

    def test_start_session_view_suggests_dates_and_starts(self):
        self.league.plan_next_session()
        self.client.force_login(self.organizer.user)
        start_url = self.league_url('pmc-pg-box-league-start')
        response = self.client.get(start_url)
        initial = response.context['form'].initial
        self.assertEqual(initial['ends_on'], self.league.suggested_end_date(initial['starts_on']))

        self.client.post(start_url, {'starts_on': '2026-10-01', 'ends_on': '2026-11-01'})
        self.assertTrue(self.league.get_active_session().is_active())
        self.assertFalse(self.league.get_active_session().allow_ties)

    def test_start_session_view_can_allow_ties(self):
        self.league.plan_next_session()
        self.client.force_login(self.organizer.user)
        self.client.post(self.league_url('pmc-pg-box-league-start'), {
            'starts_on': '2026-10-01', 'ends_on': '2026-11-01', 'allow_ties': 'on'})
        self.assertTrue(self.league.get_active_session().allow_ties)

    def test_assign_view_moves_a_player(self):
        session = self.start_next_session()
        bronze = self.summary_named(session, 'Bronze').box
        self.client.force_login(self.organizer.user)
        self.client.post(self.league_url('pmc-pg-box-league-assign', session.number), {
            'member': self.player(1).pk,
            'box': bronze.pk,
        })
        self.assertEqual(self.box_names_by_username(session)['player1'], 'Bronze')

    def test_assign_view_adds_a_new_player_straight_into_a_box(self):
        session = self.start_next_session()
        newcomer = self.create_member('newcomer')
        bronze = self.summary_named(session, 'Bronze').box
        self.client.force_login(self.organizer.user)
        self.client.post(self.league_url('pmc-pg-box-league-assign', session.number), {
            'member': newcomer.pk,
            'box': bronze.pk,
        })
        self.assertTrue(self.league.is_on_roster(newcomer))
        self.assertEqual(self.box_names_by_username(session)['newcomer'], 'Bronze')

    def test_board_is_for_staff_and_needs_a_proposal(self):
        board_url = self.league_url('pmc-pg-box-league-arrange')
        self.client.force_login(self.organizer.user)
        self.assertRedirects(
            self.client.get(board_url), self.league_url('pmc-pg-box-league-detail'),
            fetch_redirect_response=False)

        self.league.plan_next_session()
        response = self.client.get(board_url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [board_tier.name for board_tier in response.context['board_tiers']],
            ['Gold', 'Silver', 'Bronze'])
        self.assertContains(response, 'name="return_to" value="arrange"')

        self.client.force_login(self.player(1).user)
        self.assertNotEqual(self.client.get(board_url).status_code, 200)

    def test_board_shows_where_each_player_came_from(self):
        first_session = self.start_next_session()
        self.league.drop_from_session(self.player(2), self.organizer.user)
        newcomer = self.create_member('newcomer')
        self.league.join(newcomer)
        self.league.plan_next_session()
        self.client.force_login(self.organizer.user)
        response = self.client.get(self.league_url('pmc-pg-box-league-arrange'))
        origins_by_username = {
            board_player.member.user.username: board_player.origin
            for board_tier in response.context['board_tiers']
            for board_box in board_tier.boxes
            for board_player in board_box.players
        }
        previous_box_names = self.box_names_by_username(first_session)
        self.assertEqual(origins_by_username['player1'], (previous_box_names['player1'], False))
        self.assertEqual(origins_by_username['player2'], (previous_box_names['player2'], True))
        self.assertIsNone(origins_by_username['newcomer'])
        self.assertContains(response, f'Was {previous_box_names["player1"]}')
        self.assertContains(response, 'Dropped')
        self.assertContains(response, 'New')

    def test_players_who_skipped_a_session_are_returning(self):
        self.start_next_session()
        self.league.leave(self.player(1))
        self.start_next_session()
        self.league.join(self.player(1))
        proposal = self.league.plan_next_session()
        origins = proposal.get_player_origins_by_member_id()
        self.assertEqual(origins[self.player(1).pk], (None, False))
        self.assertIsNotNone(origins[self.player(2).pk].previous_box_name)

    def test_everyone_is_new_in_the_first_session(self):
        proposal = self.league.plan_next_session()
        self.assertEqual(proposal.get_player_origins_by_member_id(), {})

    def test_moves_from_the_board_return_to_the_board(self):
        proposal = self.league.plan_next_session()
        bronze = self.summary_named(proposal, 'Bronze').box
        board_url = self.league_url('pmc-pg-box-league-arrange')
        self.client.force_login(self.organizer.user)

        response = self.client.post(self.league_url('pmc-pg-box-league-assign', proposal.number), {
            'member': self.player(1).pk,
            'box': bronze.pk,
            'return_to': 'arrange',
        })
        self.assertRedirects(response, board_url)
        self.assertEqual(self.box_names_by_username(proposal)['player1'], 'Bronze')

        response = self.client.post(self.league_url('pmc-pg-box-league-assign', proposal.number), {
            'member': self.player(1).pk,
            'return_to': 'arrange',
        })
        self.assertRedirects(response, board_url)

        response = self.client.post(
            self.league_url('pmc-pg-box-league-rebalance'), {'return_to': 'arrange'})
        self.assertRedirects(response, board_url)

        response = self.client.post(self.league_url('pmc-pg-box-league-assign', proposal.number), {
            'member': self.player(1).pk,
            'box': bronze.pk,
            'return_to': 'https://example.com/',
        })
        self.assertRedirects(
            response, self.league_url('pmc-pg-box-league-session', proposal.number))

    def test_board_return_is_ignored_for_a_running_session(self):
        session = self.start_next_session()
        self.league.plan_next_session()
        bronze = self.summary_named(session, 'Bronze').box
        self.client.force_login(self.organizer.user)
        response = self.client.post(self.league_url('pmc-pg-box-league-assign', session.number), {
            'member': self.player(1).pk,
            'box': bronze.pk,
            'return_to': 'arrange',
        })
        self.assertRedirects(response, self.league_url('pmc-pg-box-league-session', session.number))

    def test_preview_dialogs_carry_the_tier_in_view(self):
        proposal = self.league.plan_next_session()
        bronze = self.summary_named(proposal, 'Bronze').box
        self.client.force_login(self.organizer.user)
        response = self.client.get(
            self.league_url('pmc-pg-box-league-session', proposal.number), {'tier': bronze.level})
        self.assertContains(response, f'name="tier" value="{bronze.level}"')

    def test_staff_actions_return_to_the_tier_in_view(self):
        session = self.start_next_session()
        bronze = self.summary_named(session, 'Bronze').box
        session_url = self.league_url('pmc-pg-box-league-session', session.number)
        bronze_tier_url = f'{session_url}?tier={bronze.level}'
        self.client.force_login(self.organizer.user)

        response = self.client.post(self.league_url('pmc-pg-box-league-assign', session.number), {
            'member': self.player(1).pk,
            'box': bronze.pk,
            'tier': bronze.level,
        })
        self.assertRedirects(response, bronze_tier_url)

        response = self.client.post(
            self.league_url('pmc-pg-box-league-box-add', session.number),
            {'level': bronze.level, 'tier': bronze.level})
        self.assertRedirects(response, bronze_tier_url)

        empty_box = session.get_box_summaries()[-1].box
        response = self.client.post(
            self.league_url('pmc-pg-box-league-box-remove', session.number, empty_box.pk),
            {'tier': bronze.level}, HTTP_HX_REQUEST='true')
        self.assertEqual(response['HX-Redirect'], bronze_tier_url)

    def test_proposal_actions_return_to_the_tier_in_view(self):
        proposal = self.league.plan_next_session()
        bottom_level = proposal.get_box_summaries()[-1].box.level
        bottom_tier_url = f"{self.league_url('pmc-pg-box-league-session', proposal.number)}?tier={bottom_level}"
        self.client.force_login(self.organizer.user)

        response = self.client.post(
            self.league_url('pmc-pg-box-league-rebalance'), {'tier': bottom_level}, follow=True)
        self.assertEqual(response.redirect_chain[-1][0], bottom_tier_url)

    def test_staff_actions_ignore_a_malformed_tier(self):
        session = self.start_next_session()
        self.client.force_login(self.organizer.user)
        response = self.client.post(self.league_url('pmc-pg-box-league-assign', session.number), {
            'member': self.player(1).pk,
            'box': self.summary_named(session, 'Bronze').box.pk,
            'tier': 'x&next=1',
        })
        self.assertRedirects(response, self.league_url('pmc-pg-box-league-session', session.number))

    def test_box_match_from_another_league_is_not_found(self):
        other_league = BoxLeague.objects.create(playgroup=self.playgroup, name='Other League')
        other_league.join(self.player(1))
        other_league.join(self.player(2))
        other_league.plan_next_session()
        other_session = other_league.start_session(date(2026, 10, 1), date(2026, 11, 1))
        other_box_match = BoxMatch.objects.get(box__session=other_session)
        self.client.force_login(self.player(1).user)
        response = self.client.get(
            self.league_url('pmc-pg-box-league-match-result', other_box_match.pk))
        self.assertEqual(response.status_code, 404)

    def test_staff_actions_are_forbidden_for_players(self):
        self.client.force_login(self.player(1).user)
        self.assertEqual(self.client.get(self.league_url('pmc-pg-box-league-manage')).status_code, 403)
        self.assertEqual(self.client.post(self.league_url('pmc-pg-box-league-plan')).status_code, 403)
        self.assertFalse(BoxLeagueSession.objects.exists())

    def test_join_and_leave_views(self):
        newcomer = self.create_member('newcomer')
        self.client.force_login(newcomer.user)
        self.client.post(self.league_url('pmc-pg-box-league-join'))
        self.assertTrue(self.league.is_on_roster(newcomer))
        response = self.client.post(
            self.league_url('pmc-pg-box-league-leave'), {'leave_league': 'on'}, HTTP_HX_REQUEST='true')
        self.assertEqual(response['HX-Redirect'], self.league_url('pmc-pg-box-league-detail'))
        self.assertFalse(self.league.is_on_roster(newcomer))

    def test_global_playgroups_have_no_box_leagues(self):
        global_playgroup = Playgroup.objects.create(name='Global', slug='global', is_global=True)
        self.enable_box_leagues_for(global_playgroup)
        self.client.force_login(self.player(1).user)
        response = self.client.get(reverse('pmc-pg-box-leagues', args=[global_playgroup.slug]))
        self.assertEqual(response.status_code, 404)

    def test_league_from_another_playgroup_is_not_found(self):
        other_playgroup = Playgroup.objects.create(name='Other', slug='other')
        self.enable_box_leagues_for(other_playgroup)
        other_member = self.create_member('other-member', playgroup=other_playgroup)
        self.client.force_login(other_member.user)
        response = self.client.get(
            reverse('pmc-pg-box-league-manage', args=[other_playgroup.slug, self.league.pk]))
        self.assertIn(response.status_code, (403, 404))
        response = self.client.get(
            reverse('pmc-pg-box-league-detail', args=[other_playgroup.slug, self.league.pk]))
        self.assertEqual(response.status_code, 404)

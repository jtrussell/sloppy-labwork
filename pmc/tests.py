from allauth.account.models import EmailAddress
from django.core import mail
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase, override_settings
from django.contrib.auth.models import User
from datetime import date, timedelta
from .models import (
    Event, EventResult, RankingPoints, Leaderboard, LeaderboardSeason,
    LeaderboardSeasonPeriod, PlayerRank, Playgroup, PlaygroupEvent,
    RankingPointsMapVersion, RankingPointsMap, RankingPointsService,
    EventFormat, AwardBase, Achievement, Trophy, AwardAssignmentService,
    EventResultDeck, AwardCredit, LevelBreakpoint, AchievementTier,
    PlaygroupQuerySet, PlaygroupVenue, Venue, PlaygroupMember, Avatar,
    get_activity_level
)
from .models import Ladder, LadderChallenge, LadderEntry, LadderRuleViolation, describe_top_spot, describe_rounded_time_until, TOP_SPOT_DESCRIPTIONS
from .models import Feature, PlaygroupFeature
from django.contrib.messages import get_messages
from django.core.exceptions import PermissionDenied
from django.utils import timezone
from .forms import PmcProfileForm, PmcProfilePrivacyForm
from .templatetags.pmc_extras import markdown_sanitized, relative_event_day
from django.urls import reverse
from decks.models import House, Set, Deck
import os
import uuid
from unittest import mock


class TopNPerMonthRankingTest(TestCase):
    """
    Tests for the top_n_per_month ranking calculation.

    This test verifies that rankings only consider the top N results
    within each calendar month of the ranking period, rather than the
    top N results across the entire period.
    """

    def setUp(self):
        self.create_ranking_points_map()
        self.create_users()
        self.create_playgroup()
        self.create_leaderboard()

    def create_ranking_points_map(self):
        """Create a basic ranking points map version and entries."""
        self.version = RankingPointsMapVersion.objects.create(
            name='Test Version',
            effective_on=date(2025, 1, 1)
        )

        for max_players in [3, 4, 8, 16, 32, 64]:
            RankingPointsMap.objects.create(
                max_players=max_players,
                finishing_position=1,
                points=100,
                version=self.version
            )
            RankingPointsMap.objects.create(
                max_players=max_players,
                finishing_position=2,
                points=80,
                version=self.version
            )
            RankingPointsMap.objects.create(
                max_players=max_players,
                finishing_position=3,
                points=60,
                version=self.version
            )

    def create_users(self):
        """Create test users."""
        self.user_a = User.objects.create_user(
            username='user_a',
            email='a@test.com'
        )
        self.user_b = User.objects.create_user(
            username='user_b',
            email='b@test.com'
        )

    def create_playgroup(self):
        """Create a test playgroup."""
        self.playgroup = Playgroup.objects.create(
            name='Test Playgroup',
            slug='test-playgroup'
        )

    def create_leaderboard(self):
        """Create a test leaderboard with a month-based frequency."""
        self.leaderboard = Leaderboard.objects.create(
            name='Monthly Rankings',
            sort_order=1,
            period_frequency=LeaderboardSeasonPeriod.FrequencyOptions.MONTH
        )

    def create_event_and_result(self, user, finishing_position, event_date, points_value):
        """Helper to create an event and result for a user."""
        event = Event.objects.create(
            name=f'Event on {event_date}',
            start_date=event_date,
            player_count=3
        )
        PlaygroupEvent.objects.create(
            playgroup=self.playgroup,
            event=event
        )

        result = EventResult.objects.create(
            user=user,
            event=event,
            finishing_position=finishing_position,
            num_wins=0,
            num_losses=0
        )

        RankingPoints.objects.create(
            result=result,
            points=points_value
        )

        return event, result

    def test_top_n_per_month_limits_results_per_calendar_month(self):
        """
        Test that with top_n_per_month=2, only the top 2 results
        in each calendar month are counted.

        Scenario:
        - Period spans January and February 2025
        - User A has 4 results in January (100, 100, 80, 80 points)
        - User A has 0 results in February
        - With top_n_per_month=2:
          * January: 100 + 100 = 200 points (from top 2)
          * February: 0 points
          * Total: 200 points, Average: 200/2 = 100
        - With old top_n=2 behavior: 100 + 100 = 200 (from top 2 globally)
        """
        # Create events in January 2025
        jan_1 = self.create_event_and_result(
            self.user_a, 1, date(2025, 1, 5), 100
        )
        jan_2 = self.create_event_and_result(
            self.user_a, 1, date(2025, 1, 12), 100
        )
        jan_3 = self.create_event_and_result(
            self.user_a, 2, date(2025, 1, 19), 80
        )
        jan_4 = self.create_event_and_result(
            self.user_a, 2, date(2025, 1, 26), 80
        )

        # Get the ranking period (January 2025)
        period = self.leaderboard.get_period_for_date(date(2025, 1, 15))

        # Calculate rankings with top_n_per_month=2
        rankings = RankingPointsService.assign_points_for_leaderboard(
            self.leaderboard,
            period,
            top_n_per_month=2
        )

        # Verify user A's ranking
        user_a_rank = PlayerRank.objects.get(
            user=self.user_a,
            leaderboard=self.leaderboard,
            period=period,
            playgroup=None
        )

        # Should have only top 2 results (100 + 100 = 200)
        self.assertEqual(user_a_rank.total_points, 200)
        self.assertEqual(user_a_rank.num_results, 2)
        self.assertEqual(user_a_rank.average_points, 100)

    def test_top_n_per_month_across_multiple_months(self):
        """
        Test that top_n_per_month properly limits results when
        a period spans multiple months.

        Scenario:
        - Period spans January 2025
        - User A: 3 results in January (100, 80, 60 points)
        - With top_n_per_month=2:
          * January: top 2 = 100 + 80 = 180
          * Total: 180 points from 2 results
          * Average: 180/2 = 90
        """
        # January results
        self.create_event_and_result(self.user_a, 1, date(2025, 1, 5), 100)
        self.create_event_and_result(self.user_a, 2, date(2025, 1, 12), 80)
        self.create_event_and_result(self.user_a, 3, date(2025, 1, 19), 60)

        # Get January period
        period = self.leaderboard.get_period_for_date(date(2025, 1, 15))
        # Create next period so ranking calculation knows when January ends
        LeaderboardSeasonPeriod.objects.get_or_create(
            name='February 2025',
            start_date=date(2025, 2, 1),
            season=period.season,
            frequency=self.leaderboard.period_frequency
        )

        # Calculate rankings
        rankings = RankingPointsService.assign_points_for_leaderboard(
            self.leaderboard,
            period,
            top_n_per_month=2
        )

        # Verify user A's ranking for January period
        user_a_rank = PlayerRank.objects.get(
            user=self.user_a,
            leaderboard=self.leaderboard,
            period=period,
            playgroup=None
        )

        # Should have 2 results from January only (100 + 80 = 180)
        self.assertEqual(user_a_rank.total_points, 180)
        self.assertEqual(user_a_rank.num_results, 2)
        self.assertEqual(user_a_rank.average_points, 90)

    def test_top_n_per_month_affects_ranking_order(self):
        """
        Test that rankings change when using top_n_per_month vs old top_n.

        Scenario:
        - User A: 4 results in January (100, 100, 80, 80 points) = 440 total
        - User B: 2 results in January (95, 95 points) = 190 total
        - With old top_n=2: User A (200), User B (190) -> A ranks first
        - With top_n_per_month=2: User A (200), User B (190) -> A ranks first
        - But if we add:
        - User A: 2 results in January (100, 100, 80, 80 points)
        - User B: 4 results in January (95, 95, 90, 90 points)
        - With old top_n=2: User A (200), User B (190) -> A ranks first
        - With top_n_per_month=2: User A (200), User B (190) -> A ranks first

        This test verifies the basic ranking order with per-month limiting.
        """
        # User A: 4 results in January
        self.create_event_and_result(self.user_a, 1, date(2025, 1, 5), 100)
        self.create_event_and_result(self.user_a, 1, date(2025, 1, 12), 100)
        self.create_event_and_result(self.user_a, 2, date(2025, 1, 19), 80)
        self.create_event_and_result(self.user_a, 2, date(2025, 1, 26), 80)

        # User B: 2 results in January (both high-scoring)
        self.create_event_and_result(self.user_b, 1, date(2025, 1, 5), 95)
        self.create_event_and_result(self.user_b, 1, date(2025, 1, 12), 95)

        # Get January period
        period = self.leaderboard.get_period_for_date(date(2025, 1, 15))

        # Calculate rankings
        rankings = RankingPointsService.assign_points_for_leaderboard(
            self.leaderboard,
            period,
            top_n_per_month=2
        )

        # Verify rankings
        user_a_rank = PlayerRank.objects.get(
            user=self.user_a,
            leaderboard=self.leaderboard,
            period=period,
            playgroup=None
        )
        user_b_rank = PlayerRank.objects.get(
            user=self.user_b,
            leaderboard=self.leaderboard,
            period=period,
            playgroup=None
        )

        # User A should have 200 points, User B should have 190
        self.assertEqual(user_a_rank.total_points, 200)
        self.assertEqual(user_b_rank.total_points, 190)

        # User A should rank higher
        self.assertEqual(user_a_rank.rank, 1)
        self.assertEqual(user_b_rank.rank, 2)

    def test_top_n_per_month_only_applies_to_global_rankings(self):
        """
        Test that top_n_per_month only limits global rankings, not playgroup rankings.

        Scenario:
        - User A has 4 results in January (100, 100, 80, 80 points)
        - With top_n_per_month=2:
          * Global: 100 + 100 = 200 points (limited to top 2)
          * Playgroup: 100 + 100 + 80 + 80 = 360 points (all results)
        """
        self.create_event_and_result(self.user_a, 1, date(2025, 1, 5), 100)
        self.create_event_and_result(self.user_a, 1, date(2025, 1, 12), 100)
        self.create_event_and_result(self.user_a, 2, date(2025, 1, 19), 80)
        self.create_event_and_result(self.user_a, 2, date(2025, 1, 26), 80)

        period = self.leaderboard.get_period_for_date(date(2025, 1, 15))

        RankingPointsService.assign_points_for_leaderboard(
            self.leaderboard,
            period,
            top_n_per_month=2
        )

        global_rank = PlayerRank.objects.get(
            user=self.user_a,
            leaderboard=self.leaderboard,
            period=period,
            playgroup=None
        )
        self.assertEqual(global_rank.total_points, 200)
        self.assertEqual(global_rank.num_results, 2)

        playgroup_rank = PlayerRank.objects.get(
            user=self.user_a,
            leaderboard=self.leaderboard,
            period=period,
            playgroup=self.playgroup
        )
        self.assertEqual(playgroup_rank.total_points, 360)
        self.assertEqual(playgroup_rank.num_results, 4)


class DummyAward:
    """Helper class to test criteria without needing actual Award objects."""

    def __init__(self, criteria, mode=AwardBase.ModeOptions.ANY, house=None):
        self.criteria = criteria
        self.mode = mode
        self.house = house


class AwardCriteriaTestBase(TestCase):
    """Base class with common setup for award criteria tests."""

    def setUp(self):
        self.user = User.objects.create_user(
            username='testuser',
            email='test@example.com'
        )
        self.playgroup = Playgroup.objects.create(
            name='Test Playgroup',
            slug='test-playgroup'
        )
        self.premier_playgroup = Playgroup.objects.create(
            name='Premier Tournaments',
            slug='premier-tournaments'
        )

    def create_event(self, start_date, player_count=8, is_casual=False,
                     is_digital=False, format_name=None, playgroup=None,
                     is_excluded_from_global_rankings=False):
        """Helper to create an event."""
        event = Event.objects.create(
            name=f'Event on {start_date}',
            start_date=start_date,
            player_count=player_count,
            is_casual=is_casual,
            is_digital=is_digital,
            is_excluded_from_global_rankings=is_excluded_from_global_rankings
        )

        if format_name:
            event_format, _ = EventFormat.objects.get_or_create(name=format_name)
            event.format = event_format
            event.save()

        if playgroup:
            PlaygroupEvent.objects.create(playgroup=playgroup, event=event)

        return event

    def create_result(self, event, user=None, finishing_position=1,
                      num_wins=3, num_losses=2):
        """Helper to create an event result."""
        if user is None:
            user = self.user
        return EventResult.objects.create(
            event=event,
            user=user,
            finishing_position=finishing_position,
            num_wins=num_wins,
            num_losses=num_losses
        )

    def get_criteria_value(self, criteria_type, mode=AwardBase.ModeOptions.ANY, house=None):
        """Helper to get criteria value for the test user."""
        award = DummyAward(criteria_type, mode, house)
        return AwardAssignmentService.get_user_criteria_value(self.user, award)


class BasicMatchAndEventCountingTests(AwardCriteriaTestBase):
    """Tests for criteria 0-10: basic match and event counting."""

    def test_event_matches_counts_all_matches(self):
        """Criteria 0: event_matches should count wins + losses."""
        event = self.create_event(date(2025, 1, 1))
        self.create_result(event, num_wins=3, num_losses=2)

        value = self.get_criteria_value(AwardBase.CriteriaTypeOptions.event_matches)
        self.assertEqual(value, 5)

    def test_event_matches_multiple_events(self):
        """Criteria 0: Should sum matches across multiple events."""
        event1 = self.create_event(date(2025, 1, 1))
        self.create_result(event1, num_wins=3, num_losses=2)

        event2 = self.create_event(date(2025, 1, 8))
        self.create_result(event2, num_wins=4, num_losses=1)

        value = self.get_criteria_value(AwardBase.CriteriaTypeOptions.event_matches)
        self.assertEqual(value, 10)

    def test_sealed_event_matches_only_counts_sealed_format(self):
        """Criteria 1: sealed_event_matches should only count Sealed format."""
        sealed_event = self.create_event(date(2025, 1, 1), format_name='Sealed')
        self.create_result(sealed_event, num_wins=3, num_losses=2)

        archon_event = self.create_event(date(2025, 1, 8), format_name='Archon')
        self.create_result(archon_event, num_wins=4, num_losses=1)

        value = self.get_criteria_value(AwardBase.CriteriaTypeOptions.sealed_event_matches)
        self.assertEqual(value, 5)

    def test_tournament_match_wins_excludes_casual_events(self):
        """Criteria 5: tournament_match_wins should exclude casual events."""
        tournament = self.create_event(date(2025, 1, 1), is_casual=False)
        self.create_result(tournament, num_wins=5, num_losses=2)

        casual = self.create_event(date(2025, 1, 8), is_casual=True)
        self.create_result(casual, num_wins=3, num_losses=0)

        value = self.get_criteria_value(AwardBase.CriteriaTypeOptions.tournament_match_wins)
        self.assertEqual(value, 5)

    def test_events_counts_all_participations(self):
        """Criteria 10: events should count all event participations."""
        for i in range(5):
            event = self.create_event(date(2025, 1, i + 1))
            self.create_result(event)

        value = self.get_criteria_value(AwardBase.CriteriaTypeOptions.events)
        self.assertEqual(value, 5)


class PlacementCriteriaTests(AwardCriteriaTestBase):
    """Tests for criteria 11-16: tournament placement awards."""

    def test_win_tournament_3_to_5_players(self):
        """Criteria 11: Should count 1st place in 3-5 player tournaments."""
        event_3 = self.create_event(date(2025, 1, 1), player_count=3)
        self.create_result(event_3, finishing_position=1)

        event_5 = self.create_event(date(2025, 1, 2), player_count=5)
        self.create_result(event_5, finishing_position=1)

        event_6 = self.create_event(date(2025, 1, 3), player_count=6)
        self.create_result(event_6, finishing_position=1)

        value = self.get_criteria_value(AwardBase.CriteriaTypeOptions.win_a_tournament_3_to_5)
        self.assertEqual(value, 2)

    def test_win_tournament_excludes_global_rankings(self):
        """Criteria 11 & 12: Should exclude tournaments in global rankings."""
        global_event = self.create_event(
            date(2025, 1, 1),
            player_count=4,
            is_excluded_from_global_rankings=False
        )
        self.create_result(global_event, finishing_position=1)

        local_event = self.create_event(
            date(2025, 1, 2),
            player_count=4,
            is_excluded_from_global_rankings=True
        )
        self.create_result(local_event, finishing_position=1)

        value = self.get_criteria_value(AwardBase.CriteriaTypeOptions.win_a_tournament_3_to_5)
        self.assertEqual(value, 1)

    def test_win_tournament_6_plus_players(self):
        """Criteria 12: Should count 1st place in 6+ player tournaments."""
        event_6 = self.create_event(date(2025, 1, 1), player_count=6)
        self.create_result(event_6, finishing_position=1)

        event_20 = self.create_event(date(2025, 1, 2), player_count=20)
        self.create_result(event_20, finishing_position=1)

        event_5 = self.create_event(date(2025, 1, 3), player_count=5)
        self.create_result(event_5, finishing_position=1)

        value = self.get_criteria_value(AwardBase.CriteriaTypeOptions.win_a_tournament_6_plus)
        self.assertEqual(value, 2)

    def test_second_place_6_plus_players(self):
        """Criteria 13: Should count 2nd place in 6+ player tournaments."""
        event_6 = self.create_event(date(2025, 1, 1), player_count=6)
        self.create_result(event_6, finishing_position=2)

        event_5 = self.create_event(date(2025, 1, 2), player_count=5)
        self.create_result(event_5, finishing_position=2)

        value = self.get_criteria_value(AwardBase.CriteriaTypeOptions.second_place_a_tournament_6_plus)
        self.assertEqual(value, 1)

    def test_third_place_6_to_10_players(self):
        """Criteria 14: Should count 3rd place in 6-10 player tournaments."""
        event_6 = self.create_event(date(2025, 1, 1), player_count=6)
        self.create_result(event_6, finishing_position=3)

        event_10 = self.create_event(date(2025, 1, 2), player_count=10)
        self.create_result(event_10, finishing_position=3)

        event_11 = self.create_event(date(2025, 1, 3), player_count=11)
        self.create_result(event_11, finishing_position=3)

        event_5 = self.create_event(date(2025, 1, 4), player_count=5)
        self.create_result(event_5, finishing_position=3)

        value = self.get_criteria_value(AwardBase.CriteriaTypeOptions.third_place_a_tournament_6_plus)
        self.assertEqual(value, 2)

    def test_top_four_11_plus_players(self):
        """Criteria 15: Should count 3rd-4th place in 11+ player tournaments."""
        event_11 = self.create_event(date(2025, 1, 1), player_count=11)
        self.create_result(event_11, finishing_position=3)

        event_20 = self.create_event(date(2025, 1, 2), player_count=20)
        self.create_result(event_20, finishing_position=4)

        event_10 = self.create_event(date(2025, 1, 3), player_count=10)
        self.create_result(event_10, finishing_position=3)

        value = self.get_criteria_value(AwardBase.CriteriaTypeOptions.top_four_a_tournament_11_plus)
        self.assertEqual(value, 2)

    def test_top_eight_11_plus_players(self):
        """Criteria 16: Should count 5th-8th place in 11+ player tournaments."""
        event_11 = self.create_event(date(2025, 1, 1), player_count=11)
        self.create_result(event_11, finishing_position=5)

        event_20 = self.create_event(date(2025, 1, 2), player_count=20)
        self.create_result(event_20, finishing_position=8)

        event_same = self.create_event(date(2025, 1, 3), player_count=15)
        self.create_result(event_same, finishing_position=4)

        value = self.get_criteria_value(AwardBase.CriteriaTypeOptions.top_eight_a_tournament_11_plus)
        self.assertEqual(value, 2)

    def test_placement_criteria_non_overlapping(self):
        """Verify placement criteria don't overlap for same tournament."""
        event = self.create_event(date(2025, 1, 1), player_count=15)
        self.create_result(event, finishing_position=3)

        top_four = self.get_criteria_value(AwardBase.CriteriaTypeOptions.top_four_a_tournament_11_plus)
        top_eight = self.get_criteria_value(AwardBase.CriteriaTypeOptions.top_eight_a_tournament_11_plus)
        third_place = self.get_criteria_value(AwardBase.CriteriaTypeOptions.third_place_a_tournament_6_plus)

        self.assertEqual(top_four, 1)
        self.assertEqual(top_eight, 0)
        self.assertEqual(third_place, 0)


class ModeCriteriaTests(AwardCriteriaTestBase):
    """Tests for mode filtering (IN_PERSON, ONLINE, ANY)."""

    def test_in_person_mode_excludes_digital_events(self):
        """IN_PERSON mode should exclude digital events."""
        in_person = self.create_event(date(2025, 1, 1), is_digital=False)
        self.create_result(in_person, num_wins=3, num_losses=2)

        digital = self.create_event(date(2025, 1, 2), is_digital=True)
        self.create_result(digital, num_wins=4, num_losses=1)

        value = self.get_criteria_value(
            AwardBase.CriteriaTypeOptions.event_matches,
            mode=AwardBase.ModeOptions.IN_PERSON
        )
        self.assertEqual(value, 5)

    def test_online_mode_excludes_in_person_events(self):
        """ONLINE mode should exclude in-person events."""
        in_person = self.create_event(date(2025, 1, 1), is_digital=False)
        self.create_result(in_person, num_wins=3, num_losses=2)

        digital = self.create_event(date(2025, 1, 2), is_digital=True)
        self.create_result(digital, num_wins=4, num_losses=1)

        value = self.get_criteria_value(
            AwardBase.CriteriaTypeOptions.event_matches,
            mode=AwardBase.ModeOptions.ONLINE
        )
        self.assertEqual(value, 5)

    def test_any_mode_includes_all_events(self):
        """ANY mode should include both digital and in-person events."""
        in_person = self.create_event(date(2025, 1, 1), is_digital=False)
        self.create_result(in_person, num_wins=3, num_losses=2)

        digital = self.create_event(date(2025, 1, 2), is_digital=True)
        self.create_result(digital, num_wins=4, num_losses=1)

        value = self.get_criteria_value(
            AwardBase.CriteriaTypeOptions.event_matches,
            mode=AwardBase.ModeOptions.ANY
        )
        self.assertEqual(value, 10)


class LevelCriteriaTests(AwardCriteriaTestBase):
    """Tests for criteria 20: level."""

    def test_level_criteria_returns_user_level(self):
        """Criteria 20: Should return user's current level."""
        LevelBreakpoint.objects.create(level=1, required_xp=0)
        LevelBreakpoint.objects.create(level=2, required_xp=100)
        LevelBreakpoint.objects.create(level=3, required_xp=500)

        event = self.create_event(date(2025, 1, 1))
        self.create_result(event, num_wins=10, num_losses=0)

        value = self.get_criteria_value(AwardBase.CriteriaTypeOptions.level)
        self.assertGreaterEqual(value, 1)


class CalendarMonthCriteriaTests(AwardCriteriaTestBase):
    """Tests for criteria 21: events_at_group_in_calendar_month."""

    def test_counts_months_with_4_plus_events_at_same_playgroup(self):
        """Should count months with 4+ events at a single playgroup."""
        for i in range(4):
            event = self.create_event(
                date(2025, 1, i + 1),
                playgroup=self.playgroup
            )
            self.create_result(event)

        value = self.get_criteria_value(
            AwardBase.CriteriaTypeOptions.events_at_group_in_calendar_month
        )
        self.assertEqual(value, 1)

    def test_does_not_count_months_with_less_than_4_events(self):
        """Should not count months with fewer than 4 events."""
        for i in range(3):
            event = self.create_event(
                date(2025, 1, i + 1),
                playgroup=self.playgroup
            )
            self.create_result(event)

        value = self.get_criteria_value(
            AwardBase.CriteriaTypeOptions.events_at_group_in_calendar_month
        )
        self.assertEqual(value, 0)

    def test_counts_multiple_playgroups_in_same_month_separately(self):
        """Should count each qualifying (month, playgroup) pair."""
        playgroup2 = Playgroup.objects.create(name='PG2', slug='pg2')

        for i in range(4):
            event1 = self.create_event(
                date(2025, 1, i + 1),
                playgroup=self.playgroup
            )
            self.create_result(event1)

            event2 = self.create_event(
                date(2025, 1, i + 10),
                playgroup=playgroup2
            )
            self.create_result(event2)

        value = self.get_criteria_value(
            AwardBase.CriteriaTypeOptions.events_at_group_in_calendar_month
        )
        self.assertEqual(value, 2)

    def test_counts_different_months_separately(self):
        """Should count qualifying months across different months."""
        for i in range(4):
            jan_event = self.create_event(
                date(2025, 1, i + 1),
                playgroup=self.playgroup
            )
            self.create_result(jan_event)

            feb_event = self.create_event(
                date(2025, 2, i + 1),
                playgroup=self.playgroup
            )
            self.create_result(feb_event)

        value = self.get_criteria_value(
            AwardBase.CriteriaTypeOptions.events_at_group_in_calendar_month
        )
        self.assertEqual(value, 2)


class HouseCriteriaTests(AwardCriteriaTestBase):
    """Tests for criteria 22: tournament_match_wins_with_house."""

    def setUp(self):
        super().setUp()
        self.house_brobnar = House.objects.create(name='Brobnar', src='http://example.com')
        self.house_logos = House.objects.create(name='Logos', src='http://example.com')
        self.set = Set.objects.create(id=1, name='Test Set', src='http://example.com')

    def test_counts_wins_with_specific_house(self):
        """Should count tournament match wins with decks containing the house."""
        deck = Deck.objects.create(
            id=uuid.uuid4(),
            name='Test Deck',
            house_1=self.house_brobnar,
            house_2=self.house_logos,
            set=self.set
        )

        event = self.create_event(date(2025, 1, 1), is_casual=False)
        result = self.create_result(event, num_wins=5, num_losses=2)
        EventResultDeck.objects.create(
            event_result=result,
            deck=deck,
            was_played=True
        )

        value = self.get_criteria_value(
            AwardBase.CriteriaTypeOptions.tournament_match_wins_with_house,
            house=self.house_brobnar
        )
        self.assertEqual(value, 5)

    def test_does_not_count_wins_without_house(self):
        """Should not count wins with decks not containing the house."""
        deck = Deck.objects.create(
            id=uuid.uuid4(),
            name='Test Deck',
            house_1=self.house_logos,
            set=self.set
        )

        event = self.create_event(date(2025, 1, 1), is_casual=False)
        result = self.create_result(event, num_wins=5, num_losses=2)
        EventResultDeck.objects.create(
            event_result=result,
            deck=deck,
            was_played=True
        )

        value = self.get_criteria_value(
            AwardBase.CriteriaTypeOptions.tournament_match_wins_with_house,
            house=self.house_brobnar
        )
        self.assertEqual(value, 0)

    def test_does_not_count_unplayed_decks(self):
        """Should not count wins from decks marked as not played."""
        deck = Deck.objects.create(
            id=uuid.uuid4(),
            name='Test Deck',
            house_1=self.house_brobnar,
            set=self.set
        )

        event = self.create_event(date(2025, 1, 1), is_casual=False)
        result = self.create_result(event, num_wins=5, num_losses=2)
        EventResultDeck.objects.create(
            event_result=result,
            deck=deck,
            was_played=False
        )

        value = self.get_criteria_value(
            AwardBase.CriteriaTypeOptions.tournament_match_wins_with_house,
            house=self.house_brobnar
        )
        self.assertEqual(value, 0)

    def test_counts_house_in_any_slot(self):
        """Should count house in any of the three deck slots."""
        for house_slot in [1, 2, 3]:
            deck_kwargs = {
                'id': uuid.uuid4(),
                'name': f'Deck {house_slot}',
                'set': self.set,
                f'house_{house_slot}': self.house_brobnar
            }
            deck = Deck.objects.create(**deck_kwargs)

            event = self.create_event(date(2025, 1, house_slot), is_casual=False)
            result = self.create_result(event, num_wins=3, num_losses=0)
            EventResultDeck.objects.create(
                event_result=result,
                deck=deck,
                was_played=True
            )

        value = self.get_criteria_value(
            AwardBase.CriteriaTypeOptions.tournament_match_wins_with_house,
            house=self.house_brobnar
        )
        self.assertEqual(value, 9)

    def test_does_not_double_count_multiple_decks_same_event(self):
        """Should not double-count wins when multiple decks with house played."""
        deck1 = Deck.objects.create(
            id=uuid.uuid4(),
            name='Deck 1',
            house_1=self.house_brobnar,
            set=self.set
        )
        deck2 = Deck.objects.create(
            id=uuid.uuid4(),
            name='Deck 2',
            house_1=self.house_brobnar,
            set=self.set
        )

        event = self.create_event(date(2025, 1, 1), is_casual=False)
        result = self.create_result(event, num_wins=5, num_losses=2)
        EventResultDeck.objects.create(event_result=result, deck=deck1, was_played=True)
        EventResultDeck.objects.create(event_result=result, deck=deck2, was_played=True)

        value = self.get_criteria_value(
            AwardBase.CriteriaTypeOptions.tournament_match_wins_with_house,
            house=self.house_brobnar
        )
        self.assertEqual(value, 5)


class SetCriteriaTests(AwardCriteriaTestBase):
    """Tests for criteria 23: sets_with_ten_tournament_match_wins."""

    def setUp(self):
        super().setUp()
        self.set1 = Set.objects.create(id=1, name='Set 1', src='http://example.com')
        self.set2 = Set.objects.create(id=2, name='Set 2', src='http://example.com')

    def test_counts_sets_with_10_plus_wins(self):
        """Should count sets with 10+ total tournament match wins."""
        deck1 = Deck.objects.create(id=uuid.uuid4(), name='Deck 1', set=self.set1)
        deck2 = Deck.objects.create(id=uuid.uuid4(), name='Deck 2', set=self.set1)

        event1 = self.create_event(date(2025, 1, 1), is_casual=False)
        result1 = self.create_result(event1, num_wins=6, num_losses=0)
        EventResultDeck.objects.create(event_result=result1, deck=deck1, was_played=True)

        event2 = self.create_event(date(2025, 1, 2), is_casual=False)
        result2 = self.create_result(event2, num_wins=4, num_losses=0)
        EventResultDeck.objects.create(event_result=result2, deck=deck2, was_played=True)

        value = self.get_criteria_value(
            AwardBase.CriteriaTypeOptions.sets_with_ten_tournament_match_wins
        )
        self.assertEqual(value, 1)

    def test_does_not_count_sets_with_less_than_10_wins(self):
        """Should not count sets with fewer than 10 wins."""
        deck = Deck.objects.create(id=uuid.uuid4(), name='Deck 1', set=self.set1)

        event = self.create_event(date(2025, 1, 1), is_casual=False)
        result = self.create_result(event, num_wins=9, num_losses=0)
        EventResultDeck.objects.create(event_result=result, deck=deck, was_played=True)

        value = self.get_criteria_value(
            AwardBase.CriteriaTypeOptions.sets_with_ten_tournament_match_wins
        )
        self.assertEqual(value, 0)

    def test_counts_multiple_sets_separately(self):
        """Should count each qualifying set separately."""
        deck1 = Deck.objects.create(id=uuid.uuid4(), name='Deck 1', set=self.set1)
        deck2 = Deck.objects.create(id=uuid.uuid4(), name='Deck 2', set=self.set2)

        for deck in [deck1, deck2]:
            for i in range(2):
                event = self.create_event(date(2025, 1, i + 1), is_casual=False)
                result = self.create_result(event, num_wins=5, num_losses=0)
                EventResultDeck.objects.create(event_result=result, deck=deck, was_played=True)

        value = self.get_criteria_value(
            AwardBase.CriteriaTypeOptions.sets_with_ten_tournament_match_wins
        )
        self.assertEqual(value, 2)

    def test_excludes_casual_events(self):
        """Should only count tournament wins, not casual event wins."""
        deck = Deck.objects.create(id=uuid.uuid4(), name='Deck 1', set=self.set1)

        casual = self.create_event(date(2025, 1, 1), is_casual=True)
        casual_result = self.create_result(casual, num_wins=10, num_losses=0)
        EventResultDeck.objects.create(event_result=casual_result, deck=deck, was_played=True)

        value = self.get_criteria_value(
            AwardBase.CriteriaTypeOptions.sets_with_ten_tournament_match_wins
        )
        self.assertEqual(value, 0)


class PremierTournamentCriteriaTests(AwardCriteriaTestBase):
    """Tests for criteria 37: participate_in_premier_tournament."""

    def test_counts_premier_tournament_participations(self):
        """Should count participations in Premier Tournaments playgroup."""
        premier_event = self.create_event(
            date(2025, 1, 1),
            is_casual=False,
            playgroup=self.premier_playgroup
        )
        self.create_result(premier_event)

        regular_event = self.create_event(
            date(2025, 1, 2),
            is_casual=False,
            playgroup=self.playgroup
        )
        self.create_result(regular_event)

        value = self.get_criteria_value(
            AwardBase.CriteriaTypeOptions.participate_in_premier_tournament
        )
        self.assertEqual(value, 1)

    def test_excludes_casual_premier_events(self):
        """Should exclude casual events even in Premier Tournaments playgroup."""
        premier_casual = self.create_event(
            date(2025, 1, 1),
            is_casual=True,
            playgroup=self.premier_playgroup
        )
        self.create_result(premier_casual)

        value = self.get_criteria_value(
            AwardBase.CriteriaTypeOptions.participate_in_premier_tournament
        )
        self.assertEqual(value, 0)


class LeaderboardCriteriaTests(AwardCriteriaTestBase):
    """Tests for leaderboard ranking criteria (24-36)."""

    def setUp(self):
        super().setUp()
        self.season_leaderboard = Leaderboard.objects.create(
            name='Season',
            sort_order=1,
            period_frequency=LeaderboardSeasonPeriod.FrequencyOptions.SEASON
        )
        self.monthly_leaderboard = Leaderboard.objects.create(
            name='Month',
            sort_order=2,
            period_frequency=LeaderboardSeasonPeriod.FrequencyOptions.MONTH
        )
        self.season = LeaderboardSeason.objects.create(name='2024-2025', sort_order=1)
        self.period = LeaderboardSeasonPeriod.objects.create(
            name='2024-2025',
            start_date=date(2024, 12, 1),
            season=self.season,
            frequency=LeaderboardSeasonPeriod.FrequencyOptions.SEASON,
            is_locked=True
        )

    def test_playgroup_season_first_place(self):
        """Criteria 24: Should count 1st place finishes on playgroup season leaderboards."""
        PlayerRank.objects.create(
            user=self.user,
            playgroup=self.playgroup,
            rank=1,
            leaderboard=self.season_leaderboard,
            period=self.period,
            total_points=100,
            num_results=5
        )

        value = self.get_criteria_value(
            AwardBase.CriteriaTypeOptions.playgroup_leaderboard_season_first_place
        )
        self.assertEqual(value, 1)

    def test_playgroup_season_excludes_premier_playgroup(self):
        """Playgroup season criteria should exclude Premier Tournaments playgroup."""
        PlayerRank.objects.create(
            user=self.user,
            playgroup=self.premier_playgroup,
            rank=1,
            leaderboard=self.season_leaderboard,
            period=self.period,
            total_points=100,
            num_results=5
        )

        value = self.get_criteria_value(
            AwardBase.CriteriaTypeOptions.playgroup_leaderboard_season_first_place
        )
        self.assertEqual(value, 0)

    def test_playgroup_season_top_five_requires_min_players(self):
        """Criteria 27: Should require minimum 10 players for top 5."""
        PlayerRank.objects.create(
            user=self.user,
            playgroup=self.playgroup,
            rank=5,
            leaderboard=self.season_leaderboard,
            period=self.period,
            total_points=80,
            num_results=5
        )

        for i in range(8):
            other_user = User.objects.create_user(username=f'user{i}')
            PlayerRank.objects.create(
                user=other_user,
                playgroup=self.playgroup,
                rank=i + 6,
                leaderboard=self.season_leaderboard,
                period=self.period,
                total_points=50,
                num_results=3
            )

        value = self.get_criteria_value(
            AwardBase.CriteriaTypeOptions.playgroup_leaderboard_season_top_five
        )
        self.assertEqual(value, 0)

        PlayerRank.objects.create(
            user=User.objects.create_user(username='user9'),
            playgroup=self.playgroup,
            rank=14,
            leaderboard=self.season_leaderboard,
            period=self.period,
            total_points=30,
            num_results=2
        )

        value = self.get_criteria_value(
            AwardBase.CriteriaTypeOptions.playgroup_leaderboard_season_top_five
        )
        self.assertEqual(value, 1)

    def test_global_monthly_first_place(self):
        """Criteria 33: Should count 1st place on global monthly leaderboard."""
        monthly_period = LeaderboardSeasonPeriod.objects.create(
            name='January 2025',
            start_date=date(2025, 1, 1),
            season=self.season,
            frequency=LeaderboardSeasonPeriod.FrequencyOptions.MONTH,
            is_locked=True
        )

        PlayerRank.objects.create(
            user=self.user,
            playgroup=None,
            rank=1,
            leaderboard=self.monthly_leaderboard,
            period=monthly_period,
            total_points=100,
            num_results=5
        )

        value = self.get_criteria_value(
            AwardBase.CriteriaTypeOptions.global_leaderboard_monthly_first_place
        )
        self.assertEqual(value, 1)

    def test_global_season_top_ten(self):
        """Criteria 30: Should count 2nd-10th place on global season leaderboard."""
        PlayerRank.objects.create(
            user=self.user,
            playgroup=None,
            rank=5,
            leaderboard=self.season_leaderboard,
            period=self.period,
            total_points=100,
            num_results=5
        )

        value = self.get_criteria_value(
            AwardBase.CriteriaTypeOptions.global_leaderboard_season_top_ten
        )
        self.assertEqual(value, 1)


class AwardCreditTests(AwardCriteriaTestBase):
    """Tests for manual award credits added to criteria values."""

    def test_award_credit_adds_to_criteria_value(self):
        """Award credits should add to the calculated criteria value."""
        event = self.create_event(date(2025, 1, 1))
        self.create_result(event, num_wins=3, num_losses=2)

        AwardCredit.objects.create(
            user=self.user,
            criteria=AwardBase.CriteriaTypeOptions.event_matches,
            amount=10,
            notes='Manual adjustment'
        )

        value = self.get_criteria_value(AwardBase.CriteriaTypeOptions.event_matches)
        self.assertEqual(value, 15)

    def test_multiple_award_credits_sum(self):
        """Multiple award credits should sum together."""
        AwardCredit.objects.create(
            user=self.user,
            criteria=AwardBase.CriteriaTypeOptions.events,
            amount=5
        )
        AwardCredit.objects.create(
            user=self.user,
            criteria=AwardBase.CriteriaTypeOptions.events,
            amount=3
        )

        value = self.get_criteria_value(AwardBase.CriteriaTypeOptions.events)
        self.assertEqual(value, 8)


class LeaderboardPeriodLockingTest(TestCase):

    def setUp(self):
        self.season = LeaderboardSeason.objects.create(name='Test Season')

    def test_should_be_locked_returns_true_for_old_periods(self):
        old_period = LeaderboardSeasonPeriod.objects.create(
            name='January 2025',
            start_date=date.today() - timedelta(days=40),
            season=self.season,
            frequency=LeaderboardSeasonPeriod.FrequencyOptions.MONTH
        )

        next_period = LeaderboardSeasonPeriod.objects.create(
            name='February 2025',
            start_date=date.today() - timedelta(days=10),
            season=self.season,
            frequency=LeaderboardSeasonPeriod.FrequencyOptions.MONTH
        )

        self.assertTrue(old_period.should_be_locked())

    def test_should_be_locked_returns_false_for_recent_periods(self):
        recent_period = LeaderboardSeasonPeriod.objects.create(
            name='Recent Period',
            start_date=date.today() - timedelta(days=5),
            season=self.season,
            frequency=LeaderboardSeasonPeriod.FrequencyOptions.MONTH
        )

        self.assertFalse(recent_period.should_be_locked())

    def test_should_be_locked_returns_false_for_current_periods(self):
        current_period = LeaderboardSeasonPeriod.objects.create(
            name='Current Period',
            start_date=date.today(),
            season=self.season,
            frequency=LeaderboardSeasonPeriod.FrequencyOptions.MONTH
        )

        self.assertFalse(current_period.should_be_locked())

    def test_should_be_locked_returns_false_for_all_time_periods(self):
        all_time_period = LeaderboardSeasonPeriod.objects.create(
            name='All Time',
            start_date=date.today() - timedelta(days=365),
            season=self.season,
            frequency=LeaderboardSeasonPeriod.FrequencyOptions.ALL_TIME
        )

        self.assertFalse(all_time_period.should_be_locked())

    def test_update_lock_status_locks_old_period(self):
        old_period = LeaderboardSeasonPeriod.objects.create(
            name='January 2025',
            start_date=date.today() - timedelta(days=40),
            season=self.season,
            frequency=LeaderboardSeasonPeriod.FrequencyOptions.MONTH,
            is_locked=False
        )

        next_period = LeaderboardSeasonPeriod.objects.create(
            name='February 2025',
            start_date=date.today() - timedelta(days=10),
            season=self.season,
            frequency=LeaderboardSeasonPeriod.FrequencyOptions.MONTH
        )

        result = old_period.update_lock_status()

        self.assertTrue(result)
        old_period.refresh_from_db()
        self.assertTrue(old_period.is_locked)

    def test_update_lock_status_is_idempotent(self):
        old_period = LeaderboardSeasonPeriod.objects.create(
            name='January 2025',
            start_date=date.today() - timedelta(days=40),
            season=self.season,
            frequency=LeaderboardSeasonPeriod.FrequencyOptions.MONTH,
            is_locked=False
        )

        next_period = LeaderboardSeasonPeriod.objects.create(
            name='February 2025',
            start_date=date.today() - timedelta(days=10),
            season=self.season,
            frequency=LeaderboardSeasonPeriod.FrequencyOptions.MONTH
        )

        result1 = old_period.update_lock_status()
        self.assertTrue(result1)

        result2 = old_period.update_lock_status()
        self.assertFalse(result2)

        old_period.refresh_from_db()
        self.assertTrue(old_period.is_locked)

    def test_update_lock_status_does_not_lock_recent_period(self):
        recent_period = LeaderboardSeasonPeriod.objects.create(
            name='Recent Period',
            start_date=date.today() - timedelta(days=5),
            season=self.season,
            frequency=LeaderboardSeasonPeriod.FrequencyOptions.MONTH,
            is_locked=False
        )

        result = recent_period.update_lock_status()

        self.assertFalse(result)
        recent_period.refresh_from_db()
        self.assertFalse(recent_period.is_locked)

    def test_manager_update_all_lock_statuses(self):
        old_period1 = LeaderboardSeasonPeriod.objects.create(
            name='Old Period 1',
            start_date=date.today() - timedelta(days=60),
            season=self.season,
            frequency=LeaderboardSeasonPeriod.FrequencyOptions.MONTH,
            is_locked=False
        )

        old_period2 = LeaderboardSeasonPeriod.objects.create(
            name='Old Period 2',
            start_date=date.today() - timedelta(days=40),
            season=self.season,
            frequency=LeaderboardSeasonPeriod.FrequencyOptions.MONTH,
            is_locked=False
        )

        recent_period = LeaderboardSeasonPeriod.objects.create(
            name='Recent Period',
            start_date=date.today() - timedelta(days=10),
            season=self.season,
            frequency=LeaderboardSeasonPeriod.FrequencyOptions.MONTH,
            is_locked=False
        )

        current_period = LeaderboardSeasonPeriod.objects.create(
            name='Current Period',
            start_date=date.today(),
            season=self.season,
            frequency=LeaderboardSeasonPeriod.FrequencyOptions.MONTH,
            is_locked=False
        )

        count = LeaderboardSeasonPeriod.objects.update_all_lock_statuses()

        self.assertEqual(count, 2)

        old_period1.refresh_from_db()
        old_period2.refresh_from_db()
        recent_period.refresh_from_db()
        current_period.refresh_from_db()

        self.assertTrue(old_period1.is_locked)
        self.assertTrue(old_period2.is_locked)
        self.assertFalse(recent_period.is_locked)
        self.assertFalse(current_period.is_locked)

    def test_manager_excludes_all_time_periods_from_locking(self):
        all_time_period = LeaderboardSeasonPeriod.objects.create(
            name='All Time',
            start_date=date.today() - timedelta(days=365),
            season=self.season,
            frequency=LeaderboardSeasonPeriod.FrequencyOptions.ALL_TIME,
            is_locked=False
        )

        count = LeaderboardSeasonPeriod.objects.update_all_lock_statuses()

        self.assertEqual(count, 0)

        all_time_period.refresh_from_db()
        self.assertFalse(all_time_period.is_locked)

    def test_get_end_date_returns_next_period_start_date(self):
        period1 = LeaderboardSeasonPeriod.objects.create(
            name='Period 1',
            start_date=date(2025, 1, 1),
            season=self.season,
            frequency=LeaderboardSeasonPeriod.FrequencyOptions.MONTH
        )

        period2 = LeaderboardSeasonPeriod.objects.create(
            name='Period 2',
            start_date=date(2025, 2, 1),
            season=self.season,
            frequency=LeaderboardSeasonPeriod.FrequencyOptions.MONTH
        )

        end_date = period1.get_end_date()
        self.assertEqual(end_date, date(2025, 2, 1))

    def test_get_end_date_returns_tomorrow_for_latest_period(self):
        period = LeaderboardSeasonPeriod.objects.create(
            name='Latest Period',
            start_date=date.today(),
            season=self.season,
            frequency=LeaderboardSeasonPeriod.FrequencyOptions.MONTH
        )

        end_date = period.get_end_date()
        self.assertEqual(end_date, date.today() + timedelta(days=1))


class UpcomingEventsFilterTestBase(TestCase):
    def setUp(self):
        self.today = date.today()
        self.player = User.objects.create_user(username='finder-player')
        self.playgroup = self.create_playgroup('Finder Group')

    def create_playgroup(self, name, is_global=False):
        return Playgroup.objects.create(
            name=name, slug=name.lower().replace(' ', '-'), is_global=is_global)

    def create_event(self, start_date, playgroup=None, is_digital=False, format_name=None):
        event = Event.objects.create(
            name=f'Event on {start_date}',
            start_date=start_date,
            is_digital=is_digital,
        )
        if format_name:
            event.format, _ = EventFormat.objects.get_or_create(
                name=format_name)
            event.save()
        PlaygroupEvent.objects.create(
            playgroup=playgroup or self.playgroup, event=event)
        return event

    def register_player(self, event, finishing_position=None):
        return EventResult.objects.create(
            event=event, user=self.player, finishing_position=finishing_position)

    def add_mappable_venue(self, playgroup):
        venue = Venue.objects.create(
            name=f'{playgroup.name} Venue',
            slug=f'{playgroup.slug}-venue',
            address='1 Main St',
            latitude=43.68,
            longitude=-70.35,
            city='Westbrook',
            state_province='Maine',
            country='United States',
        )
        PlaygroupVenue.objects.create(playgroup=playgroup, venue=venue)
        return venue

    def add_second_mappable_venue(self, playgroup):
        venue = Venue.objects.create(
            name=f'{playgroup.name} Second Venue',
            slug=f'{playgroup.slug}-second-venue',
            address='2 Main St',
            latitude=43.66,
            longitude=-70.26,
            city='Portland',
            state_province='Maine',
            country='United States',
        )
        PlaygroupVenue.objects.create(playgroup=playgroup, venue=venue)
        return venue

    def hold_event_at(self, event, venue):
        event.venue = venue
        event.save()
        return event


class PlaygroupHostingUpcomingEventsTests(UpcomingEventsFilterTestBase):
    def playgroups_hosting_upcoming_events(self, **filters):
        return list(Playgroup.objects.hosting_events(upcoming_only=True, **filters))

    def test_includes_event_starting_today(self):
        self.create_event(self.today)
        self.assertEqual(self.playgroups_hosting_upcoming_events(), [
                         self.playgroup])

    def test_includes_event_from_yesterday_without_finished_results(self):
        self.create_event(self.today - timedelta(days=1))
        self.assertEqual(self.playgroups_hosting_upcoming_events(), [
                         self.playgroup])

    def test_excludes_event_older_than_yesterday(self):
        self.create_event(self.today - timedelta(days=2))
        self.assertEqual(self.playgroups_hosting_upcoming_events(), [])

    def test_includes_future_event_with_registrations_only(self):
        event = self.create_event(self.today + timedelta(days=7))
        self.register_player(event)
        self.assertEqual(self.playgroups_hosting_upcoming_events(), [
                         self.playgroup])

    def test_excludes_future_event_with_finished_results(self):
        event = self.create_event(self.today + timedelta(days=7))
        self.register_player(event, finishing_position=1)
        self.assertEqual(self.playgroups_hosting_upcoming_events(), [])

    def test_excludes_playgroup_without_events(self):
        self.assertEqual(self.playgroups_hosting_upcoming_events(), [])

    def test_does_not_count_events_from_other_playgroups(self):
        other_playgroup = self.create_playgroup('Other Group')
        self.create_event(self.today + timedelta(days=7),
                          playgroup=other_playgroup)
        self.assertEqual(self.playgroups_hosting_upcoming_events(), [
                         other_playgroup])

    def test_returns_playgroup_once_with_multiple_upcoming_events(self):
        self.create_event(self.today + timedelta(days=7))
        self.create_event(self.today + timedelta(days=14))
        self.assertEqual(self.playgroups_hosting_upcoming_events(), [
                         self.playgroup])

    def test_format_and_upcoming_must_match_the_same_event(self):
        self.create_event(self.today - timedelta(days=30), format_name='Archon')
        self.create_event(self.today + timedelta(days=7), format_name='Sealed')
        archon = EventFormat.objects.get(name='Archon')
        self.assertEqual(
            self.playgroups_hosting_upcoming_events(event_format=archon.id), [])

    def test_matches_upcoming_event_of_requested_format(self):
        self.create_event(self.today + timedelta(days=7), format_name='Archon')
        archon = EventFormat.objects.get(name='Archon')
        self.assertEqual(
            self.playgroups_hosting_upcoming_events(event_format=archon.id), [self.playgroup])

    def test_unformatted_filter_matches_only_upcoming_unformatted_events(self):
        self.create_event(self.today - timedelta(days=30))
        self.create_event(self.today + timedelta(days=7), format_name='Archon')
        self.assertEqual(
            self.playgroups_hosting_upcoming_events(
                event_format=PlaygroupQuerySet.UNFORMATTED_EVENT_FORMAT),
            [])

    def test_in_person_filter_ignores_upcoming_digital_events(self):
        self.create_event(self.today + timedelta(days=7), is_digital=True)
        self.assertEqual(
            self.playgroups_hosting_upcoming_events(is_digital=False), [])

    def test_unrestricted_mode_counts_upcoming_digital_events(self):
        self.create_event(self.today + timedelta(days=7), is_digital=True)
        self.assertEqual(self.playgroups_hosting_upcoming_events(), [
                         self.playgroup])


class FinderMapUpcomingEventsTests(UpcomingEventsFilterTestBase):
    def setUp(self):
        super().setUp()
        self.add_mappable_venue(self.playgroup)

    def fetch_playgroup_names(self, **params):
        response = self.client.get(reverse('pmc-finder-data'), params)
        self.assertEqual(response.status_code, 200)
        return [playgroup['name'] for playgroup in response.json()['playgroups']]

    def test_includes_playgroup_with_upcoming_in_person_event(self):
        self.create_event(self.today + timedelta(days=7))
        self.assertEqual(self.fetch_playgroup_names(
            upcoming_events='1'), ['Finder Group'])

    def test_excludes_playgroup_with_only_past_events(self):
        self.create_event(self.today - timedelta(days=30))
        self.assertEqual(self.fetch_playgroup_names(upcoming_events='1'), [])
        self.assertEqual(self.fetch_playgroup_names(), ['Finder Group'])

    def test_excludes_playgroup_with_only_upcoming_digital_events(self):
        self.create_event(self.today + timedelta(days=7), is_digital=True)
        self.assertEqual(self.fetch_playgroup_names(upcoming_events='1'), [])

    def test_excludes_global_playgroup_with_upcoming_event(self):
        global_playgroup = self.create_playgroup(
            'Global Group', is_global=True)
        self.add_mappable_venue(global_playgroup)
        self.create_event(self.today + timedelta(days=7),
                          playgroup=global_playgroup)
        self.assertEqual(self.fetch_playgroup_names(upcoming_events='1'), [])

    def test_ignores_unchecked_upcoming_value(self):
        self.assertEqual(self.fetch_playgroup_names(
            upcoming_events='0'), ['Finder Group'])


@override_settings(STORAGES={
    'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
    'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
})
class FinderTableUpcomingEventsTests(UpcomingEventsFilterTestBase):
    def fetch_playgroup_names(self, **params):
        response = self.client.get(reverse('pmc-finder-table'), params)
        self.assertEqual(response.status_code, 200)
        return [playgroup.name for playgroup in response.context['page_obj']]

    def test_includes_playgroup_without_venue_hosting_upcoming_event(self):
        self.create_event(self.today + timedelta(days=7), is_digital=True)
        self.assertEqual(self.fetch_playgroup_names(
            upcoming_events='1'), ['Finder Group'])

    def test_excludes_playgroup_with_only_finished_events(self):
        event = self.create_event(self.today)
        self.register_player(event, finishing_position=1)
        self.assertEqual(self.fetch_playgroup_names(upcoming_events='1'), [])

    def test_digital_mode_requires_upcoming_digital_event(self):
        for _ in range(2):
            self.create_event(self.today - timedelta(days=30), is_digital=True)
        self.create_event(self.today + timedelta(days=7))
        self.assertEqual(self.fetch_playgroup_names(
            mode='digital', upcoming_events='1'), [])
        self.assertEqual(self.fetch_playgroup_names(
            mode='digital'), ['Finder Group'])

    def test_in_person_mode_requires_upcoming_in_person_event(self):
        self.create_event(self.today - timedelta(days=30))
        self.create_event(self.today + timedelta(days=7), is_digital=True)
        self.assertEqual(self.fetch_playgroup_names(
            mode='in_person', upcoming_events='1'), [])


class PlaygroupNextUpcomingEventAnnotationTests(UpcomingEventsFilterTestBase):
    def annotated_playgroup(self, **filters):
        return Playgroup.objects.annotate_next_upcoming_event(**filters).get(pk=self.playgroup.pk)

    def test_is_empty_without_upcoming_events(self):
        self.create_event(self.today - timedelta(days=30))
        playgroup = self.annotated_playgroup()
        self.assertIsNone(playgroup.next_event_date)
        self.assertIsNone(playgroup.next_event_format_name)

    def test_picks_earliest_upcoming_event_and_its_format(self):
        self.create_event(self.today + timedelta(days=14), format_name='Sealed')
        self.create_event(self.today + timedelta(days=3), format_name='Archon')
        playgroup = self.annotated_playgroup()
        self.assertEqual(playgroup.next_event_date,
                         self.today + timedelta(days=3))
        self.assertEqual(playgroup.next_event_format_name, 'Archon')

    def test_skips_event_with_finished_results(self):
        finished_event = self.create_event(self.today)
        self.register_player(finished_event, finishing_position=1)
        self.create_event(self.today + timedelta(days=5))
        self.assertEqual(self.annotated_playgroup().next_event_date,
                         self.today + timedelta(days=5))

    def test_respects_requested_mode(self):
        self.create_event(self.today + timedelta(days=2), is_digital=True)
        self.create_event(self.today + timedelta(days=9))
        self.assertEqual(
            self.annotated_playgroup(is_digital=False).next_event_date,
            self.today + timedelta(days=9))
        self.assertEqual(
            self.annotated_playgroup(is_digital=True).next_event_date,
            self.today + timedelta(days=2))


class PlaygroupRecentActivityAnnotationTests(UpcomingEventsFilterTestBase):
    def events_last_90_days(self):
        return Playgroup.objects.annotate_recent_activity().get(pk=self.playgroup.pk).events_last_90_days

    def test_is_zero_without_events(self):
        self.assertEqual(self.events_last_90_days(), 0)

    def test_counts_events_within_window_inclusive(self):
        self.create_event(self.today)
        self.create_event(self.today - timedelta(days=90))
        self.assertEqual(self.events_last_90_days(), 2)

    def test_ignores_events_outside_window_and_future_events(self):
        self.create_event(self.today - timedelta(days=91))
        self.create_event(self.today + timedelta(days=1))
        self.assertEqual(self.events_last_90_days(), 0)

    def test_ignores_events_from_other_playgroups(self):
        self.create_event(self.today, playgroup=self.create_playgroup('Other Group'))
        self.assertEqual(self.events_last_90_days(), 0)

    def test_activity_levels_celebrate_recent_events(self):
        self.assertEqual(
            [get_activity_level(count).slug for count in (1, 3, 4, 8, 9)],
            ['active', 'active', 'busy', 'busy', 'blazing'])

    def test_no_activity_level_without_recent_events(self):
        self.assertIsNone(get_activity_level(0))

    def test_last_event_date_is_most_recent_held_event(self):
        self.create_event(self.today - timedelta(days=200))
        self.create_event(self.today - timedelta(days=120))
        self.create_event(self.today + timedelta(days=3))
        playgroup = Playgroup.objects.annotate_recent_activity().get(pk=self.playgroup.pk)
        self.assertEqual(playgroup.last_event_date, self.today - timedelta(days=120))

    def test_last_event_date_is_empty_without_held_events(self):
        self.create_event(self.today + timedelta(days=3))
        playgroup = Playgroup.objects.annotate_recent_activity().get(pk=self.playgroup.pk)
        self.assertIsNone(playgroup.last_event_date)


class MarkdownSanitizedFilterTests(SimpleTestCase):
    def test_renders_ordinary_markdown(self):
        rendered = markdown_sanitized(
            '# Heading\n\n**bold** and *emphasis*\n\n- item\n\n[link](https://example.com)\n\n```python\ncode\n```')
        self.assertIn('<h1 id="heading">Heading</h1>', rendered)
        self.assertIn('<strong>bold</strong>', rendered)
        self.assertIn('<em>emphasis</em>', rendered)
        self.assertIn('<li>item</li>', rendered)
        self.assertIn('href="https://example.com"', rendered)
        self.assertIn('<code class="language-python">', rendered)

    def test_removes_scripts_and_event_handlers(self):
        rendered = markdown_sanitized(
            '<script>alert(1)</script>\n\n<img src="x" onerror="alert(1)">\n\nClick me\n{: onclick="alert(1)" }')
        self.assertNotIn('<script', rendered)
        self.assertNotIn('alert(1)', rendered)
        self.assertNotIn('onerror', rendered)
        self.assertNotIn('onclick', rendered)

    def test_removes_unsafe_link_schemes(self):
        rendered = markdown_sanitized('[click](javascript:alert(1))')
        self.assertNotIn('javascript:', rendered)

    def test_keeps_google_maps_embeds(self):
        embed_source = 'https://www.google.com/maps/embed?pb=!1m18'
        rendered = markdown_sanitized(
            f'<iframe src="{embed_source}" width="600" height="450" loading="lazy" onload="alert(1)"></iframe>')
        self.assertIn(f'src="{embed_source}"', rendered)
        self.assertIn('width="600"', rendered)
        self.assertNotIn('onload', rendered)

    def test_removes_other_embeds_entirely(self):
        rendered = markdown_sanitized('Before <iframe src="https://evil.example/maps/embed?pb=1"></iframe> after')
        self.assertNotIn('evil.example', rendered)
        self.assertNotIn('<iframe', rendered)
        self.assertIn('Before', rendered)
        self.assertIn('after', rendered)

    def test_removes_embeds_without_a_source(self):
        self.assertNotIn('<iframe', markdown_sanitized('<iframe width="600"></iframe>'))

    def test_contents_links_reach_their_headings(self):
        rendered = markdown_sanitized('[TOC]\n\n## Getting There')
        self.assertIn('href="#getting-there"', rendered)
        self.assertIn('<h2 id="getting-there">', rendered)


class RelativeEventDayFilterTests(TestCase):
    def test_uses_natural_words_near_today(self):
        today = date.today()
        self.assertEqual(relative_event_day(today), 'today')
        self.assertEqual(relative_event_day(today + timedelta(days=1)), 'tomorrow')

    def test_counts_days_within_the_week(self):
        self.assertEqual(relative_event_day(date.today() + timedelta(days=3)), 'in 3 days')

    def test_falls_back_to_short_date(self):
        event_day = date.today() + timedelta(days=10)
        self.assertEqual(relative_event_day(event_day), event_day.strftime('%a, %b ') + str(event_day.day))

    def test_counts_up_to_six_days_then_uses_date(self):
        six_days_out = date.today() + timedelta(days=6)
        seven_days_out = date.today() + timedelta(days=7)
        self.assertEqual(relative_event_day(six_days_out), 'in 6 days')
        self.assertEqual(relative_event_day(seven_days_out),
                         seven_days_out.strftime('%a, %b ') + str(seven_days_out.day))

    def test_uses_date_for_unfinished_event_from_yesterday(self):
        yesterday = date.today() - timedelta(days=1)
        self.assertEqual(relative_event_day(yesterday),
                         yesterday.strftime('%a, %b ') + str(yesterday.day))


@override_settings(STORAGES={
    'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
    'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
})
class FinderGroupCardTests(UpcomingEventsFilterTestBase):
    def setUp(self):
        super().setUp()
        self.default_avatar = self.create_avatar('001')

    def create_avatar(self, pmc_id):
        return Avatar.objects.create(
            pmc_id=pmc_id,
            src=f'https://example.com/avatar-{pmc_id}.png',
            category_label='Test',
            name=f'Avatar {pmc_id}',
            banner_bg_color='000000',
            banner_stroke_color='000000',
        )

    def add_member(self, username, is_hidden=False, shows_playgroups=True, avatar=None):
        user = User.objects.create_user(username=username)
        user.pmc_profile.show_playgroups_on_profile = shows_playgroups
        user.pmc_profile.avatar = avatar
        user.pmc_profile.save()
        PlaygroupMember.objects.create(
            playgroup=self.playgroup, user=user, is_hidden=is_hidden)
        return user

    def fetch_card(self, slug=None):
        return self.client.get(reverse('pmc-finder-card', args=[slug or self.playgroup.slug]))

    def fetch_pin_card(self, venue):
        return self.client.get(reverse('pmc-finder-card', args=[self.playgroup.slug]), {'venue': venue.pk})

    def events_listed_at_pin(self, venue):
        return list(self.fetch_pin_card(venue).context['upcoming_events'])

    def make_primary(self, venue):
        self.playgroup.primary_venue = venue
        self.playgroup.save()

    def test_only_shows_avatars_of_visible_opted_in_members(self):
        self.add_member('visible', avatar=self.create_avatar('101'))
        self.add_member('hidden', is_hidden=True, avatar=self.create_avatar('102'))
        self.add_member('private', shows_playgroups=False, avatar=self.create_avatar('103'))
        response = self.fetch_card()
        self.assertEqual(response.context['member_avatar_srcs'], [
                         'https://example.com/avatar-101.png'])
        self.assertEqual(response.context['hidden_member_avatar_count'], 0)

    def test_uses_default_avatar_and_counts_overflow(self):
        for index in range(7):
            self.add_member(f'member-{index}')
        response = self.fetch_card()
        self.assertEqual(len(response.context['member_avatar_srcs']), 5)
        self.assertEqual(response.context['member_avatar_srcs'][0], self.default_avatar.src)
        self.assertEqual(response.context['hidden_member_avatar_count'], 2)

    def test_lists_upcoming_events_only(self):
        self.create_event(self.today - timedelta(days=10))
        upcoming = self.create_event(self.today + timedelta(days=3))
        response = self.fetch_card()
        self.assertEqual(list(response.context['upcoming_events']), [upcoming])

    def test_offers_join_to_anonymous_visitors(self):
        response = self.fetch_card()
        self.assertContains(response, reverse('pmc-pg-join', args=[self.playgroup.slug]))

    def test_shows_member_badge_to_members(self):
        member = self.add_member('member')
        self.client.force_login(member)
        response = self.fetch_card()
        self.assertTrue(response.context['is_member'])
        self.assertNotContains(response, reverse('pmc-pg-join', args=[self.playgroup.slug]))

    def test_global_playgroups_are_not_found(self):
        global_playgroup = self.create_playgroup('Global Group', is_global=True)
        self.assertEqual(self.fetch_card(global_playgroup.slug).status_code, 404)

    def test_links_to_the_groups_website_and_socials(self):
        Playgroup.objects.filter(pk=self.playgroup.pk).update(
            website_url='https://example.org', discord_url='https://discord.gg/example')
        response = self.fetch_card()
        self.assertContains(response, 'href="https://example.org"')
        self.assertContains(response, 'href="https://discord.gg/example"')
        self.assertContains(response, 'aria-label="Discord"')
        self.assertContains(response, '<ul class="cluster finder-links">')
        self.assertContains(response, 'finder-links', count=1)

    def test_has_no_link_list_without_links(self):
        self.assertNotContains(self.fetch_card(), 'finder-links')

    def test_upcoming_event_names_its_venue_when_the_group_has_several(self):
        self.add_mappable_venue(self.playgroup)
        second_venue = self.add_second_mappable_venue(self.playgroup)
        self.hold_event_at(self.create_event(self.today + timedelta(days=3)), second_venue)
        self.assertContains(
            self.fetch_card(), '<span class="finder-card__event-venue">Finder Group Second Venue</span>', html=True)

    def test_upcoming_event_does_not_repeat_the_groups_only_venue(self):
        venue = self.add_mappable_venue(self.playgroup)
        self.hold_event_at(self.create_event(self.today + timedelta(days=3)), venue)
        self.assertNotContains(self.fetch_card(), 'finder-card__event-venue')

    def test_lists_upcoming_events_with_and_without_a_venue(self):
        self.add_mappable_venue(self.playgroup)
        second_venue = self.add_second_mappable_venue(self.playgroup)
        without_venue = self.create_event(self.today + timedelta(days=2))
        with_venue = self.hold_event_at(self.create_event(self.today + timedelta(days=3)), second_venue)
        response = self.fetch_card()
        self.assertEqual(list(response.context['upcoming_events']), [without_venue, with_venue])
        self.assertContains(response, 'finder-card__event-venue', count=1)

    def test_pin_lists_the_events_held_at_its_venue(self):
        primary_venue = self.add_mappable_venue(self.playgroup)
        second_venue = self.add_second_mappable_venue(self.playgroup)
        self.make_primary(primary_venue)
        at_primary = self.hold_event_at(self.create_event(self.today + timedelta(days=2)), primary_venue)
        at_second = self.hold_event_at(self.create_event(self.today + timedelta(days=3)), second_venue)
        self.assertEqual(self.events_listed_at_pin(primary_venue), [at_primary])
        self.assertEqual(self.events_listed_at_pin(second_venue), [at_second])

    def test_events_without_a_venue_are_listed_at_the_primary_pin_only(self):
        primary_venue = self.add_mappable_venue(self.playgroup)
        second_venue = self.add_second_mappable_venue(self.playgroup)
        self.make_primary(primary_venue)
        without_venue = self.create_event(self.today + timedelta(days=2))
        self.assertEqual(self.events_listed_at_pin(primary_venue), [without_venue])
        self.assertEqual(self.events_listed_at_pin(second_venue), [])

    def test_events_without_a_venue_are_listed_at_every_pin_of_a_group_without_a_primary(self):
        first_venue = self.add_mappable_venue(self.playgroup)
        second_venue = self.add_second_mappable_venue(self.playgroup)
        without_venue = self.create_event(self.today + timedelta(days=2))
        self.assertEqual(self.events_listed_at_pin(first_venue), [without_venue])
        self.assertEqual(self.events_listed_at_pin(second_venue), [without_venue])

    def test_event_at_a_venue_off_the_map_is_listed_at_the_primary_pin(self):
        primary_venue = self.add_mappable_venue(self.playgroup)
        second_venue = self.add_second_mappable_venue(self.playgroup)
        self.make_primary(primary_venue)
        unmapped_venue = Venue.objects.create(name='Back Room', slug='back-room', address='3 Main St')
        PlaygroupVenue.objects.create(playgroup=self.playgroup, venue=unmapped_venue)
        off_the_map = self.hold_event_at(self.create_event(self.today + timedelta(days=2)), unmapped_venue)
        self.assertEqual(self.events_listed_at_pin(primary_venue), [off_the_map])
        self.assertEqual(self.events_listed_at_pin(second_venue), [])

    def test_pin_without_events_says_nothing_is_scheduled_there(self):
        primary_venue = self.add_mappable_venue(self.playgroup)
        second_venue = self.add_second_mappable_venue(self.playgroup)
        self.make_primary(primary_venue)
        self.create_event(self.today + timedelta(days=2))
        self.assertContains(self.fetch_pin_card(second_venue), 'Nothing scheduled here yet.')
        self.assertNotContains(self.fetch_pin_card(primary_venue), 'Nothing scheduled')

    def test_pin_of_a_venue_the_group_does_not_use_is_not_found(self):
        other_playgroup = self.create_playgroup('Other Group')
        foreign_venue = self.add_mappable_venue(other_playgroup)
        with self.assertLogs('django.request', level='WARNING'):
            self.assertEqual(self.fetch_pin_card(foreign_venue).status_code, 404)


class FinderMapGroupDetailsTests(UpcomingEventsFilterTestBase):
    def setUp(self):
        super().setUp()
        self.add_mappable_venue(self.playgroup)

    def fetch_only_playgroup(self, **params):
        response = self.client.get(reverse('pmc-finder-data'), params)
        self.assertEqual(response.status_code, 200)
        [playgroup] = response.json()['playgroups']
        return playgroup

    def fetch_next_event_dates_by_venue_id(self, **params):
        return {
            venue['id']: venue['next_event'] and venue['next_event']['date']
            for venue in self.fetch_only_playgroup(**params)['venues']
        }

    def fetch_only_pin(self, **params):
        [pin] = self.fetch_only_playgroup(**params)['venues']
        return pin

    def make_primary(self, venue):
        self.playgroup.primary_venue = venue
        self.playgroup.save()

    def test_includes_activity_level(self):
        self.create_event(self.today - timedelta(days=5))
        self.assertEqual(self.fetch_only_playgroup()['activity_level'], 'active')

    def test_each_venue_links_to_the_card_for_its_own_pin(self):
        second_venue = self.add_second_mappable_venue(self.playgroup)
        card_url = reverse('pmc-finder-card', args=[self.playgroup.slug])
        card_urls_by_venue_id = {
            venue['id']: venue['card_url'] for venue in self.fetch_only_playgroup()['venues']}
        self.assertEqual(len(card_urls_by_venue_id), 2)
        self.assertEqual(card_urls_by_venue_id[second_venue.pk], f'{card_url}?venue={second_venue.pk}')

    def test_next_event_is_earliest_in_person_upcoming_event(self):
        self.create_event(self.today + timedelta(days=1), is_digital=True)
        self.create_event(self.today + timedelta(days=4), format_name='Archon')
        self.assertEqual(self.fetch_only_pin()['next_event'], {
            'date': (self.today + timedelta(days=4)).isoformat(),
            'format': 'Archon',
        })

    def test_next_event_is_empty_without_upcoming_events(self):
        self.assertIsNone(self.fetch_only_pin()['next_event'])

    def test_each_pin_has_the_next_event_held_at_its_own_venue(self):
        primary_venue = self.playgroup.venues.get()
        second_venue = self.add_second_mappable_venue(self.playgroup)
        self.make_primary(primary_venue)
        self.hold_event_at(self.create_event(self.today + timedelta(days=2)), primary_venue)
        self.hold_event_at(self.create_event(self.today + timedelta(days=6)), second_venue)
        self.assertEqual(self.fetch_next_event_dates_by_venue_id(), {
            primary_venue.pk: (self.today + timedelta(days=2)).isoformat(),
            second_venue.pk: (self.today + timedelta(days=6)).isoformat(),
        })

    def test_events_without_a_venue_count_for_the_primary_pin_only(self):
        primary_venue = self.playgroup.venues.get()
        second_venue = self.add_second_mappable_venue(self.playgroup)
        self.make_primary(primary_venue)
        self.create_event(self.today + timedelta(days=2))
        self.assertEqual(self.fetch_next_event_dates_by_venue_id(upcoming_events='1'), {
            primary_venue.pk: (self.today + timedelta(days=2)).isoformat(),
            second_venue.pk: None,
        })

    def test_events_without_a_venue_count_for_every_pin_of_a_group_without_a_primary(self):
        first_venue = self.playgroup.venues.get()
        second_venue = self.add_second_mappable_venue(self.playgroup)
        self.create_event(self.today + timedelta(days=2))
        self.assertEqual(self.fetch_next_event_dates_by_venue_id(upcoming_events='1'), {
            first_venue.pk: (self.today + timedelta(days=2)).isoformat(),
            second_venue.pk: (self.today + timedelta(days=2)).isoformat(),
        })

    def test_event_at_a_venue_off_the_map_counts_for_the_primary_pin(self):
        primary_venue = self.playgroup.venues.get()
        second_venue = self.add_second_mappable_venue(self.playgroup)
        self.make_primary(primary_venue)
        unmapped_venue = Venue.objects.create(name='Back Room', slug='back-room', address='3 Main St')
        PlaygroupVenue.objects.create(playgroup=self.playgroup, venue=unmapped_venue)
        self.hold_event_at(self.create_event(self.today + timedelta(days=2)), unmapped_venue)
        self.assertEqual(self.fetch_next_event_dates_by_venue_id(), {
            primary_venue.pk: (self.today + timedelta(days=2)).isoformat(),
            second_venue.pk: None,
        })

    def test_activity_level_is_empty_without_recent_events(self):
        self.create_event(self.today - timedelta(days=120))
        self.assertIsNone(self.fetch_only_playgroup()['activity_level'])

    def test_next_event_respects_format_filter(self):
        self.create_event(self.today + timedelta(days=1), format_name='Archon')
        self.create_event(self.today + timedelta(days=5), format_name='Sealed')
        sealed = EventFormat.objects.get(name='Sealed')
        self.assertEqual(
            self.fetch_only_pin(event_format=sealed.id)['next_event']['date'],
            (self.today + timedelta(days=5)).isoformat())


@override_settings(STORAGES={
    'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
    'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
})
class FinderTableNextEventTests(UpcomingEventsFilterTestBase):
    def fetch_next_event_dates(self, **params):
        response = self.client.get(reverse('pmc-finder-table'), params)
        self.assertEqual(response.status_code, 200)
        return [playgroup.next_event_date for playgroup in response.context['page_obj']]

    def test_unrestricted_mode_uses_any_upcoming_event(self):
        self.create_event(self.today + timedelta(days=2), is_digital=True)
        self.create_event(self.today + timedelta(days=6))
        self.assertEqual(self.fetch_next_event_dates(), [
                         self.today + timedelta(days=2)])

    def test_counts_events_with_and_without_a_venue(self):
        self.add_mappable_venue(self.playgroup)
        second_venue = self.add_second_mappable_venue(self.playgroup)
        self.hold_event_at(self.create_event(self.today + timedelta(days=6)), second_venue)
        self.assertEqual(self.fetch_next_event_dates(upcoming_events='1'), [
                         self.today + timedelta(days=6)])
        self.create_event(self.today + timedelta(days=2))
        self.assertEqual(self.fetch_next_event_dates(upcoming_events='1'), [
                         self.today + timedelta(days=2)])

    def test_in_person_mode_ignores_digital_events(self):
        self.create_event(self.today - timedelta(days=20))
        self.create_event(self.today + timedelta(days=2), is_digital=True)
        self.create_event(self.today + timedelta(days=6))
        self.assertEqual(self.fetch_next_event_dates(mode='in_person'), [
                         self.today + timedelta(days=6)])

    def test_respects_format_filter(self):
        self.create_event(self.today + timedelta(days=1), format_name='Archon')
        self.create_event(self.today + timedelta(days=5), format_name='Sealed')
        sealed = EventFormat.objects.get(name='Sealed')
        self.assertEqual(self.fetch_next_event_dates(event_format=sealed.id), [
                         self.today + timedelta(days=5)])


@override_settings(STORAGES={
    'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
    'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
})
class CaseInsensitiveUsernameLookupTests(TestCase):
    def setUp(self):
        self.playgroup = Playgroup.objects.create(name='Lookup Group', slug='lookup-group')
        self.staff_user = User.objects.create_user(username='Organizer')
        PlaygroupMember.objects.create(
            playgroup=self.playgroup, user=self.staff_user, is_staff=True)
        self.player = User.objects.create_user(username='MixedCasePlayer')
        self.client.force_login(self.staff_user)

    def test_user_profile_resolves_username_in_any_case(self):
        response = self.client.get(
            reverse('pmc-user-profile', kwargs={'username': 'mixedcaseplayer'}))
        self.assertEqual(response.status_code, 200)

    def test_add_member_by_username_matches_any_case(self):
        self.client.post(
            reverse('pmc-pg-add-member-by-username', kwargs={'slug': self.playgroup.slug}),
            {'username': 'MIXEDCASEPLAYER'})
        self.assertTrue(PlaygroupMember.objects.filter(
            playgroup=self.playgroup, user=self.player).exists())


@override_settings(STORAGES={
    'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
    'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
})
class PlaygroupMembersPageTests(TestCase):
    def setUp(self):
        self.playgroup = Playgroup.objects.create(name='Members Group', slug='members-group')
        self.staff_user = User.objects.create_user(username='Organizer')
        PlaygroupMember.objects.create(
            playgroup=self.playgroup, user=self.staff_user, is_staff=True)
        self.player = User.objects.create_user(username='Player')
        PlaygroupMember.objects.create(
            playgroup=self.playgroup, user=self.player, nickname='<b>Sneaky</b>')
        self.members_url = reverse('pmc-pg-members', kwargs={'slug': self.playgroup.slug})

    def test_members_page_links_to_my_playgroup_profile(self):
        self.client.force_login(self.player)
        response = self.client.get(self.members_url)
        self.assertContains(response, reverse('pmc-my-pg-manage', kwargs={'slug': self.playgroup.slug}))

    def test_member_nickname_is_escaped_in_messages(self):
        self.client.force_login(self.staff_user)
        response = self.client.post(
            reverse('pmc-pg-add-member-by-username', kwargs={'slug': self.playgroup.slug}),
            {'username': 'Player'})
        message_text = ' '.join(str(message) for message in get_messages(response.wsgi_request))
        self.assertIn('&lt;b&gt;Sneaky&lt;/b&gt;', message_text)
        self.assertNotIn('<b>Sneaky</b>', message_text)
        self.assertIn('<a href=', message_text)

    def test_staff_area_is_sent_to_staff_only(self):
        self.client.force_login(self.staff_user)
        self.assertContains(self.client.get(self.members_url), 'Staff Area')
        self.client.force_login(self.player)
        self.assertNotContains(self.client.get(self.members_url), 'Staff Area')


class ManageProfileEmailChangeTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(username='Player', email='player@example.com')
        EmailAddress.objects.create(
            user=self.user, email='player@example.com', verified=True, primary=True)
        self.client.force_login(self.user)

    def build_post_data(self, **overrides):
        profile = self.user.pmc_profile
        data = {
            **PmcProfileForm(instance=profile).initial,
            **PmcProfilePrivacyForm(instance=profile).initial,
            'username': self.user.username,
            'email': self.user.email,
        }
        data.update(overrides)
        return {key: '' if value is None else value for key, value in data.items()}

    def test_changing_email_sends_verification_without_switching_email(self):
        response = self.client.post(
            reverse('pmc-my-keychain-manage'),
            self.build_post_data(email='new@example.com'))
        self.assertEqual(response.status_code, 302)
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, 'player@example.com')
        self.assertEqual(EmailAddress.objects.get_new(self.user).email, 'new@example.com')
        self.assertEqual(len(mail.outbox), 1)


class LadderTestBase(TestCase):
    def setUp(self):
        self.playgroup = Playgroup.objects.create(
            name='Ladder Group', slug='ladder-group')
        self.enable_ladders_for(self.playgroup)
        self.organizer = self.create_member('organizer', is_staff=True)
        self.players = [self.create_member(f'player{number}') for number in range(1, 7)]
        self.ladder = Ladder.objects.create(
            playgroup=self.playgroup, name='Main Ladder')
        for player in self.players:
            self.ladder.add_member(player)

    def enable_ladders_for(self, playgroup):
        PlaygroupFeature.objects.create(
            playgroup=playgroup, feature=Feature.objects.get(key=Feature.Keys.LADDERS))

    def create_member(self, username, playgroup=None, is_staff=False):
        user = User.objects.create_user(username=username)
        return PlaygroupMember.objects.create(
            playgroup=playgroup or self.playgroup, user=user, is_staff=is_staff)

    def player(self, number):
        return self.players[number - 1]

    def ranked_usernames(self):
        return [entry.member.user.username for entry in self.ladder.get_ordered_entries()]

    def usernames_for(self, *numbers):
        return [f'player{number}' for number in numbers]

    def assert_positions_contiguous(self):
        positions = list(self.ladder.entries.order_by(
            'position').values_list('position', flat=True))
        self.assertEqual(positions, list(range(1, len(positions) + 1)))

    def make_overdue(self, challenge, days_overdue=1):
        LadderChallenge.objects.filter(pk=challenge.pk).update(
            respond_by=timezone.now() - timedelta(days=days_overdue))

    def allow_open_challenges(self, limit):
        self.ladder.open_challenge_limit = limit
        self.ladder.save()

    def allow_ties(self):
        self.ladder.allow_ties = True
        self.ladder.save()

    def enable_next_available(self):
        self.ladder.next_available_enabled = True
        self.ladder.save()


class LadderMembershipTests(LadderTestBase):
    def test_joining_places_member_at_the_bottom(self):
        newcomer = self.create_member('newcomer')
        self.ladder.add_member(newcomer)
        self.assertEqual(self.ladder.get_rank_of(newcomer), 7)
        self.assert_positions_contiguous()

    def test_joining_twice_is_rejected(self):
        with self.assertRaisesMessage(LadderRuleViolation, 'already on this ladder'):
            self.ladder.add_member(self.player(1))

    def test_member_of_another_playgroup_is_rejected(self):
        other_playgroup = Playgroup.objects.create(name='Other', slug='other')
        outsider = self.create_member('outsider', playgroup=other_playgroup)
        with self.assertRaisesMessage(LadderRuleViolation, 'not a member of this playgroup'):
            self.ladder.add_member(outsider)

    def test_adding_at_a_rank_shifts_lower_players_down(self):
        newcomer = self.create_member('newcomer')
        self.ladder.add_member(newcomer, rank=2)
        self.assertEqual(self.ranked_usernames(), [
            'player1', 'newcomer', 'player2', 'player3', 'player4', 'player5', 'player6'])
        self.assert_positions_contiguous()

    def test_adding_beyond_the_bottom_places_member_last(self):
        newcomer = self.create_member('newcomer')
        self.ladder.add_member(newcomer, rank=50)
        self.assertEqual(self.ladder.get_rank_of(newcomer), 7)

    def test_moving_a_member_up(self):
        self.ladder.move_member(self.player(5), 2)
        self.assertEqual(self.ranked_usernames(), self.usernames_for(1, 5, 2, 3, 4, 6))
        self.assert_positions_contiguous()

    def test_moving_a_member_down(self):
        self.ladder.move_member(self.player(2), 5)
        self.assertEqual(self.ranked_usernames(), self.usernames_for(1, 3, 4, 5, 2, 6))
        self.assert_positions_contiguous()

    def test_removing_a_member_closes_the_gap(self):
        self.ladder.remove_member(self.player(3))
        self.assertEqual(self.ranked_usernames(), self.usernames_for(1, 2, 4, 5, 6))
        self.assert_positions_contiguous()

    def test_removing_a_member_not_on_the_ladder_is_rejected(self):
        with self.assertRaisesMessage(LadderRuleViolation, 'not on this ladder'):
            self.ladder.remove_member(self.organizer)

    def test_leaving_withdraws_issued_and_voids_received_challenges(self):
        self.allow_open_challenges(2)
        issued = self.ladder.issue_challenge(self.player(4), self.player(3))
        received = self.ladder.issue_challenge(self.player(5), self.player(4))

        self.ladder.remove_member(self.player(4))

        issued.refresh_from_db()
        received.refresh_from_db()
        self.assertEqual(issued.status, LadderChallenge.ChallengeStatuses.WITHDRAWN)
        self.assertEqual(received.status, LadderChallenge.ChallengeStatuses.VOIDED)

    def test_deleted_playgroup_member_drops_off_and_ranks_stay_sequential(self):
        self.player(2).delete()
        self.assertEqual(self.ladder.get_rank_of(self.player(3)), 2)
        self.ladder.move_member(self.player(6), 1)
        self.assert_positions_contiguous()


class LadderChallengeEligibilityTests(LadderTestBase):
    def assert_challenge_rejected(self, challenger, defender, message):
        self.assertIn(message, str(
            self.ladder.get_challenge_ineligibility_reason(challenger, defender)))
        with self.assertRaisesMessage(LadderRuleViolation, message):
            self.ladder.issue_challenge(challenger, defender)

    def test_challenges_disabled(self):
        self.ladder.challenges_enabled = False
        self.ladder.save()
        self.assert_challenge_rejected(
            self.player(2), self.player(1), 'Challenges are disabled')

    def test_challenger_must_be_on_the_ladder(self):
        self.assert_challenge_rejected(
            self.organizer, self.player(6), 'Join the ladder')

    def test_defender_must_be_on_the_ladder(self):
        self.assert_challenge_rejected(
            self.player(6), self.organizer, 'not on this ladder')

    def test_cannot_challenge_self(self):
        self.assert_challenge_rejected(
            self.player(3), self.player(3), 'cannot challenge yourself')

    def test_cannot_challenge_players_ranked_below(self):
        self.assert_challenge_rejected(
            self.player(2), self.player(3), 'ranked above you')

    def test_challenge_at_the_edge_of_range_is_allowed(self):
        challenge = self.ladder.issue_challenge(self.player(4), self.player(1))
        self.assertTrue(challenge.is_pending())

    def test_challenge_beyond_range_is_rejected(self):
        self.assert_challenge_rejected(
            self.player(5), self.player(1), 'up to 3 places above you')

    def test_challenger_at_open_challenge_limit_is_rejected(self):
        self.ladder.issue_challenge(self.player(4), self.player(3))
        self.assert_challenge_rejected(
            self.player(4), self.player(2), 'reached your limit')

    def test_defender_at_open_challenge_limit_is_rejected(self):
        self.ladder.issue_challenge(self.player(4), self.player(3))
        self.assert_challenge_rejected(
            self.player(5), self.player(3), 'player3 has reached their limit')

    def test_received_challenges_count_toward_the_limit(self):
        self.ladder.issue_challenge(self.player(4), self.player(3))
        self.assert_challenge_rejected(
            self.player(3), self.player(2), 'reached your limit')

    def test_duplicate_open_challenge_is_rejected(self):
        self.allow_open_challenges(2)
        self.ladder.issue_challenge(self.player(4), self.player(3))
        self.assert_challenge_rejected(
            self.player(4), self.player(3), 'already have an open challenge with player3')

    def test_withdrawn_challenge_frees_the_slot(self):
        challenge = self.ladder.issue_challenge(self.player(4), self.player(3))
        self.ladder.withdraw_challenge(challenge, self.player(4).user)
        self.assertIsNone(self.ladder.get_challenge_ineligibility_reason(
            self.player(4), self.player(2)))

    def test_deadline_is_fixed_when_the_challenge_is_issued(self):
        before_issue = timezone.now()
        challenge = self.ladder.issue_challenge(self.player(4), self.player(3))
        self.ladder.response_window_days = 30
        self.ladder.save()
        challenge.refresh_from_db()
        self.assertGreaterEqual(challenge.respond_by, before_issue + timedelta(days=7))
        self.assertLess(challenge.respond_by, before_issue + timedelta(days=8))

    def test_standings_only_offer_challenges_within_reach(self):
        standings = self.ladder.get_standings_for(self.player(5))
        challengeable_ranks = [s.rank for s in standings if s.can_be_challenged]
        self.assertEqual(challengeable_ranks, [2, 3, 4])
        self.assertTrue(standings[4].is_viewer)

    def test_standings_explain_why_a_reachable_player_cannot_be_challenged(self):
        self.ladder.issue_challenge(self.player(3), self.player(2))
        standings = self.ladder.get_standings_for(self.player(4))
        self.assertFalse(standings[1].can_be_challenged)
        self.assertIn('reached their limit', str(standings[1].challenge_block_reason))
        self.assertTrue(standings[1].has_open_challenge)

    def backdate_resolution(self, challenge, days_ago):
        LadderChallenge.objects.filter(pk=challenge.pk).update(
            resolved_on=timezone.now() - timedelta(days=days_ago))

    def test_rematch_after_a_result_is_rejected_during_cooldown(self):
        challenge = self.ladder.issue_challenge(self.player(4), self.player(3))
        self.ladder.record_result(challenge, self.player(3), self.player(3).user)
        self.assert_challenge_rejected(
            self.player(4), self.player(3), 'You can challenge player3 again in')

    def test_rematch_cooldown_applies_in_both_directions(self):
        challenge = self.ladder.issue_challenge(self.player(4), self.player(3))
        self.ladder.record_result(challenge, self.player(4), self.player(4).user)
        self.assert_challenge_rejected(
            self.player(3), self.player(4), 'You can challenge player4 again in')

    def test_withdrawing_a_challenge_starts_the_cooldown(self):
        challenge = self.ladder.issue_challenge(self.player(4), self.player(3))
        self.ladder.withdraw_challenge(challenge, self.player(4).user)
        self.assert_challenge_rejected(
            self.player(4), self.player(3), 'You can challenge player3 again in')

    def test_forfeited_challenge_starts_the_cooldown(self):
        self.ladder.rematch_cooldown_days = 3
        self.ladder.save()
        challenge = self.ladder.issue_challenge(self.player(4), self.player(3))
        self.make_overdue(challenge, days_overdue=1)
        self.ladder.bring_up_to_date()
        self.assert_challenge_rejected(
            self.player(3), self.player(4), 'You can challenge player4 again in')

    def test_played_result_starts_the_cooldown(self):
        self.ladder.record_played_result(
            self.player(4), self.player(3), self.player(3), self.player(4).user)
        self.assert_challenge_rejected(
            self.player(4), self.player(3), 'You can challenge player3 again in')

    def test_voided_challenge_does_not_start_the_cooldown(self):
        challenge = self.ladder.issue_challenge(self.player(4), self.player(3))
        self.ladder.void_challenge(challenge, self.organizer.user)
        self.assertIsNone(self.ladder.get_challenge_ineligibility_reason(
            self.player(4), self.player(3)))

    def test_rematch_is_allowed_once_the_cooldown_passes(self):
        self.ladder.rematch_cooldown_days = 3
        self.ladder.save()
        challenge = self.ladder.issue_challenge(self.player(4), self.player(3))
        self.ladder.withdraw_challenge(challenge, self.player(4).user)
        self.backdate_resolution(challenge, days_ago=1)
        self.assert_challenge_rejected(
            self.player(4), self.player(3), 'You can challenge player3 again in 2\xa0days')
        self.backdate_resolution(challenge, days_ago=3)
        self.assertIsNone(self.ladder.get_challenge_ineligibility_reason(
            self.player(4), self.player(3)))

    def test_zero_cooldown_allows_an_immediate_rematch(self):
        self.ladder.rematch_cooldown_days = 0
        self.ladder.save()
        challenge = self.ladder.issue_challenge(self.player(4), self.player(3))
        self.ladder.withdraw_challenge(challenge, self.player(4).user)
        self.assertIsNone(self.ladder.get_challenge_ineligibility_reason(
            self.player(4), self.player(3)))

    def test_cooldown_does_not_affect_other_opponents(self):
        challenge = self.ladder.issue_challenge(self.player(4), self.player(3))
        self.ladder.withdraw_challenge(challenge, self.player(4).user)
        self.assertIsNone(self.ladder.get_challenge_ineligibility_reason(
            self.player(4), self.player(2)))

    def test_standings_explain_an_active_rematch_cooldown(self):
        challenge = self.ladder.issue_challenge(self.player(4), self.player(3))
        self.ladder.withdraw_challenge(challenge, self.player(4).user)
        standings = self.ladder.get_standings_for(self.player(4))
        self.assertFalse(standings[2].can_be_challenged)
        self.assertIn('again in', str(standings[2].challenge_block_reason))
        self.assertTrue(standings[1].can_be_challenged)


class LadderNextAvailableTests(LadderTestBase):
    def setUp(self):
        super().setUp()
        self.enable_next_available()
        self.top_challenge = self.ladder.issue_challenge(self.player(2), self.player(1))
        self.middle_challenge = self.ladder.issue_challenge(self.player(4), self.player(3))
        cooled_down_challenge = self.ladder.issue_challenge(self.player(6), self.player(5))
        self.ladder.withdraw_challenge(cooled_down_challenge, self.player(6).user)
        self.cooled_down_challenge = cooled_down_challenge

    def queued_usernames(self):
        return [entry.member.user.username for entry in self.ladder.get_next_available_queue()]

    def open_challenge_pairs(self):
        return {
            (challenge.challenger.user.username, challenge.defender.user.username)
            for challenge in self.ladder.get_open_challenges()
        }

    def test_players_with_nobody_free_in_reach_can_join_the_queue(self):
        self.ladder.join_next_available_queue(self.player(6))
        self.ladder.join_next_available_queue(self.player(5))
        self.assertEqual(self.queued_usernames(), self.usernames_for(6, 5))

    def test_joining_while_a_challenge_is_available_issues_it_immediately(self):
        self.ladder.withdraw_challenge(self.middle_challenge, self.player(4).user)
        challenge = self.ladder.join_next_available_queue(self.player(6))
        self.assertEqual((challenge.challenger, challenge.defender), (self.player(6), self.player(3)))
        self.assertEqual(self.queued_usernames(), [])

    def test_joining_is_refused_for_the_top_player_queued_players_and_players_at_their_limit(self):
        with self.assertRaisesMessage(LadderRuleViolation, 'nobody above you'):
            self.ladder.join_next_available_queue(self.player(1))
        with self.assertRaisesMessage(LadderRuleViolation, 'limit of open challenges'):
            self.ladder.join_next_available_queue(self.player(4))
        self.ladder.join_next_available_queue(self.player(6))
        with self.assertRaisesMessage(LadderRuleViolation, 'already in line for the next available challenge'):
            self.ladder.join_next_available_queue(self.player(6))

    def test_the_first_player_in_line_challenges_the_farthest_player_that_opens_up(self):
        self.ladder.join_next_available_queue(self.player(5))
        self.ladder.join_next_available_queue(self.player(6))
        self.ladder.record_result(self.middle_challenge, self.player(3), self.player(3).user)
        self.assertEqual(
            self.open_challenge_pairs(),
            {('player2', 'player1'), ('player5', 'player3'), ('player6', 'player4')})
        self.assertEqual(self.queued_usernames(), [])

    def test_a_request_with_nobody_free_in_reach_keeps_its_place(self):
        self.ladder.join_next_available_queue(self.player(6))
        self.ladder.join_next_available_queue(self.player(5))
        self.ladder.record_result(self.top_challenge, self.player(1), self.player(1).user)
        self.assertIn(('player5', 'player2'), self.open_challenge_pairs())
        self.assertEqual(self.queued_usernames(), self.usernames_for(6))

    def test_being_challenged_removes_a_player_from_the_queue(self):
        LadderChallenge.objects.filter(pk=self.cooled_down_challenge.pk).update(
            resolved_on=timezone.now() - timedelta(days=2))
        self.ladder.join_next_available_queue(self.player(5))
        self.ladder.issue_challenge(self.player(6), self.player(5))
        self.assertEqual(self.queued_usernames(), [])

    def test_bringing_the_ladder_up_to_date_fulfills_requests_once_a_cooldown_ends(self):
        self.ladder.join_next_available_queue(self.player(6))
        LadderChallenge.objects.filter(pk=self.cooled_down_challenge.pk).update(
            resolved_on=timezone.now() - timedelta(days=2))
        self.ladder.bring_up_to_date()
        self.assertIn(('player6', 'player5'), self.open_challenge_pairs())
        self.assertEqual(self.queued_usernames(), [])

    def test_forfeits_fulfill_requests(self):
        self.ladder.join_next_available_queue(self.player(6))
        self.make_overdue(self.middle_challenge)
        self.ladder.bring_up_to_date()
        self.assertEqual(self.ranked_usernames(), self.usernames_for(1, 2, 4, 3, 5, 6))
        self.assertIn(('player6', 'player4'), self.open_challenge_pairs())

    def test_players_can_leave_the_queue(self):
        self.ladder.join_next_available_queue(self.player(6))
        self.ladder.leave_next_available_queue(self.player(6))
        self.assertEqual(self.queued_usernames(), [])
        with self.assertRaisesMessage(LadderRuleViolation, 'not in line for the next available challenge'):
            self.ladder.leave_next_available_queue(self.player(6))

    def test_joining_is_refused_and_requests_wait_while_the_setting_is_off(self):
        self.ladder.join_next_available_queue(self.player(6))
        self.ladder.next_available_enabled = False
        self.ladder.save()
        with self.assertRaisesMessage(LadderRuleViolation, 'turned off for this ladder'):
            self.ladder.join_next_available_queue(self.player(5))
        self.ladder.record_result(self.middle_challenge, self.player(3), self.player(3).user)
        self.assertNotIn(('player6', 'player4'), self.open_challenge_pairs())

    def test_leaving_the_ladder_or_clearing_the_queue_removes_requests(self):
        self.ladder.join_next_available_queue(self.player(6))
        self.ladder.join_next_available_queue(self.player(5))
        self.ladder.remove_member(self.player(6))
        self.assertEqual(self.queued_usernames(), self.usernames_for(5))
        self.ladder.clear_next_available_queue()
        self.assertEqual(self.queued_usernames(), [])


class LadderShuffleTests(LadderTestBase):
    def shuffle_into_reverse_order(self):
        with mock.patch('pmc.models.random.shuffle', side_effect=lambda entries: entries.reverse()):
            self.ladder.shuffle()

    def shuffle_keeping_the_same_order(self):
        with mock.patch('pmc.models.random.shuffle'):
            self.ladder.shuffle()

    def test_shuffle_reorders_every_player(self):
        self.shuffle_into_reverse_order()
        self.assertEqual(self.ranked_usernames(), self.usernames_for(6, 5, 4, 3, 2, 1))
        self.assert_positions_contiguous()

    def test_shuffle_voids_open_challenges(self):
        first_challenge = self.ladder.issue_challenge(self.player(2), self.player(1))
        second_challenge = self.ladder.issue_challenge(self.player(5), self.player(3))
        self.shuffle_into_reverse_order()
        self.assertFalse(self.ladder.get_open_challenges().exists())
        for challenge in (first_challenge, second_challenge):
            challenge.refresh_from_db()
            self.assertEqual(challenge.status, LadderChallenge.ChallengeStatuses.VOIDED)

    def test_players_with_voided_challenges_can_challenge_each_other_again(self):
        self.ladder.issue_challenge(self.player(5), self.player(3))
        self.shuffle_into_reverse_order()
        self.assertIsNone(self.ladder.get_challenge_ineligibility_reason(self.player(3), self.player(5)))

    def test_shuffle_clears_the_next_available_queue_without_issuing_challenges(self):
        self.enable_next_available()
        self.ladder.issue_challenge(self.player(2), self.player(1))
        self.ladder.issue_challenge(self.player(4), self.player(3))
        cooled_down_challenge = self.ladder.issue_challenge(self.player(6), self.player(5))
        self.ladder.withdraw_challenge(cooled_down_challenge, self.player(6).user)
        self.ladder.join_next_available_queue(self.player(6))
        self.shuffle_keeping_the_same_order()
        self.assertEqual(self.ladder.get_next_available_queue(), [])
        self.assertFalse(self.ladder.get_open_challenges().exists())

    def test_overdue_challenges_are_forfeited_before_the_shuffle(self):
        challenge = self.ladder.issue_challenge(self.player(5), self.player(3))
        self.make_overdue(challenge)
        self.shuffle_into_reverse_order()
        challenge.refresh_from_db()
        self.assertEqual(challenge.status, LadderChallenge.ChallengeStatuses.FORFEITED)
        self.assertEqual(self.ranked_usernames(), self.usernames_for(6, 4, 3, 5, 2, 1))


@override_settings(STORAGES={
    'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
    'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
})
class LadderDefenderShieldTests(LadderTestBase):
    def setUp(self):
        super().setUp()
        self.ladder.defender_shield_enabled = True
        self.ladder.save()

    def ladder_url(self, name):
        return reverse(name, args=[self.playgroup.slug, self.ladder.pk])

    def shielded_usernames(self):
        shields = self.ladder.get_defender_shields_by_member_id(self.ladder.get_ordered_entries())
        return sorted(player.user.username for player in self.players if player.pk in shields)

    def defend(self, challenger_number, defender_number, winner_number):
        challenge = self.ladder.issue_challenge(self.player(challenger_number), self.player(defender_number))
        self.ladder.record_result(challenge, self.player(winner_number), self.player(winner_number).user)
        return challenge

    def set_challenge_range(self, challenge_range):
        self.ladder.challenge_range = challenge_range
        self.ladder.save()

    def assert_shield_blocks(self, challenger_number, defender_number):
        self.assertIn('is shielded after defending recently', self.ladder.get_challenge_ineligibility_reason(
            self.player(challenger_number), self.player(defender_number)))

    def assert_can_challenge(self, challenger_number, defender_number):
        self.assertIsNone(self.ladder.get_challenge_ineligibility_reason(
            self.player(challenger_number), self.player(defender_number)))

    def test_defender_is_shielded_after_winning(self):
        self.defend(5, 4, winner_number=4)
        self.assertEqual(self.shielded_usernames(), self.usernames_for(4))
        self.assert_shield_blocks(6, 4)

    def test_defender_is_shielded_after_losing(self):
        self.defend(5, 4, winner_number=5)
        self.assertEqual(self.ranked_usernames(), self.usernames_for(1, 2, 3, 5, 4, 6))
        self.assert_shield_blocks(6, 4)
        with self.assertRaisesMessage(LadderRuleViolation, 'is shielded after defending recently'):
            self.ladder.issue_challenge(self.player(6), self.player(4))

    def test_recorded_played_game_shields_the_higher_ranked_player(self):
        self.ladder.record_played_result(self.player(6), self.player(4), self.player(4), self.player(6).user)
        self.assertEqual(self.shielded_usernames(), self.usernames_for(4))

    def test_forfeits_and_withdrawals_do_not_shield(self):
        withdrawn_challenge = self.ladder.issue_challenge(self.player(5), self.player(4))
        self.ladder.withdraw_challenge(withdrawn_challenge, self.player(5).user)
        forfeited_challenge = self.ladder.issue_challenge(self.player(6), self.player(3))
        self.make_overdue(forfeited_challenge)
        self.ladder.bring_up_to_date()
        self.assertEqual(self.shielded_usernames(), [])

    def test_shield_ends_with_the_cooldown(self):
        challenge = self.defend(5, 4, winner_number=4)
        LadderChallenge.objects.filter(pk=challenge.pk).update(resolved_on=timezone.now() - timedelta(days=2))
        self.assertEqual(self.shielded_usernames(), [])
        self.assert_can_challenge(6, 4)

    def test_no_shield_while_the_setting_is_off_or_there_is_no_cooldown(self):
        self.defend(5, 4, winner_number=4)
        self.ladder.rematch_cooldown_days = 0
        self.ladder.save()
        self.assertEqual(self.shielded_usernames(), [])
        self.ladder.rematch_cooldown_days = 1
        self.ladder.defender_shield_enabled = False
        self.ladder.save()
        self.assertEqual(self.shielded_usernames(), [])
        self.assert_can_challenge(6, 4)

    def test_issuing_a_challenge_ends_the_shield(self):
        self.defend(5, 4, winner_number=4)
        own_challenge = self.ladder.issue_challenge(self.player(4), self.player(3))
        self.ladder.withdraw_challenge(own_challenge, self.player(4).user)
        self.assertEqual(self.shielded_usernames(), [])
        self.assert_can_challenge(6, 4)

    def test_voided_own_challenge_keeps_the_shield(self):
        self.defend(5, 4, winner_number=4)
        own_challenge = self.ladder.issue_challenge(self.player(4), self.player(3))
        self.ladder.void_challenge(own_challenge, self.organizer.user)
        self.assertEqual(self.shielded_usernames(), self.usernames_for(4))

    def test_shield_lasts_while_waiting_for_next_available_and_ends_once_matched(self):
        self.enable_next_available()
        self.set_challenge_range(1)
        busy_challenge = self.ladder.issue_challenge(self.player(3), self.player(2))
        self.defend(5, 4, winner_number=4)
        self.assertIsNone(self.ladder.join_next_available_queue(self.player(4)))
        self.assertEqual(self.shielded_usernames(), self.usernames_for(4))
        self.ladder.record_result(busy_challenge, self.player(2), self.player(2).user)
        self.assertNotIn('player4', self.shielded_usernames())
        self.assertTrue(any(
            challenge.challenger == self.player(4) and challenge.defender == self.player(3)
            for challenge in self.ladder.get_open_challenges()))

    def test_next_available_skips_shielded_players(self):
        self.enable_next_available()
        self.ladder.issue_challenge(self.player(3), self.player(2))
        self.defend(5, 4, winner_number=4)
        issued_challenge = self.ladder.join_next_available_queue(self.player(6))
        self.assertEqual(issued_challenge.defender, self.player(5))

    def test_players_within_range_of_the_top_are_never_shielded(self):
        self.defend(3, 2, winner_number=2)
        self.assertEqual(self.shielded_usernames(), [])
        self.assert_can_challenge(4, 2)

    def test_top_player_is_never_shielded_even_with_a_range_of_one(self):
        self.set_challenge_range(1)
        self.defend(2, 1, winner_number=1)
        self.defend(4, 3, winner_number=3)
        self.assertEqual(self.shielded_usernames(), self.usernames_for(3))
        self.assertEqual(self.ladder.get_first_shieldable_rank(), 2)

    def test_played_games_can_still_be_recorded_against_a_shielded_player(self):
        self.defend(5, 4, winner_number=4)
        self.ladder.record_played_result(self.player(6), self.player(4), self.player(6), self.player(6).user)
        self.assertEqual(self.ranked_usernames(), self.usernames_for(1, 2, 3, 6, 4, 5))

    def test_standings_show_the_shield_to_everyone_in_place_of_the_rematch_wait(self):
        self.defend(5, 4, winner_number=4)
        self.client.force_login(self.player(5).user)
        response = self.client.get(self.ladder_url('pmc-pg-ladder-detail'))
        self.assertContains(response, 'Defended against player5 today')
        self.assertNotContains(response, 'You played player4 recently')
        self.client.force_login(self.player(6).user)
        response = self.client.get(self.ladder_url('pmc-pg-ladder-detail'))
        self.assertContains(response, 'Defended against player5 today')

    def test_standings_hide_the_shield_while_the_player_is_in_a_challenge(self):
        self.ladder.open_challenge_limit = 2
        self.ladder.save()
        self.ladder.issue_challenge(self.player(6), self.player(4))
        self.defend(5, 4, winner_number=4)
        self.assertEqual(self.shielded_usernames(), self.usernames_for(4))
        self.client.force_login(self.player(6).user)
        response = self.client.get(self.ladder_url('pmc-pg-ladder-detail'))
        self.assertNotContains(response, 'Defended against player5')

    def test_standings_show_the_rematch_wait_to_the_viewer_once_the_shield_ends(self):
        self.defend(5, 4, winner_number=4)
        self.ladder.issue_challenge(self.player(4), self.player(3))
        self.client.force_login(self.player(5).user)
        response = self.client.get(self.ladder_url('pmc-pg-ladder-detail'))
        self.assertNotContains(response, 'Defended against player5')
        self.assertContains(response, 'You played player4 recently')
        self.client.force_login(self.player(6).user)
        response = self.client.get(self.ladder_url('pmc-pg-ladder-detail'))
        self.assertNotContains(response, 'You played player4 recently')

    def test_time_left_is_rounded_to_the_nearest_unit(self):
        now = timezone.now()
        self.assertEqual(describe_rounded_time_until(now + timedelta(days=1, hours=13)), '2\xa0days')
        self.assertEqual(describe_rounded_time_until(now + timedelta(days=1, hours=11)), '1\xa0day')
        self.assertEqual(describe_rounded_time_until(now + timedelta(hours=5, minutes=40)), '6\xa0hours')
        self.assertEqual(describe_rounded_time_until(now + timedelta(minutes=20, seconds=10)), '20\xa0minutes')
        self.assertEqual(describe_rounded_time_until(now + timedelta(seconds=5)), '1\xa0minute')

    def test_rules_card_explains_the_settings(self):
        self.client.force_login(self.player(6).user)
        response = self.client.get(self.ladder_url('pmc-pg-ladder-detail'))
        self.assertContains(response, 'Ladder Rules')
        self.assertContains(response, 'Defender Shield')
        self.assertContains(response, 'Players ranked above #3 are never shielded.')
        self.ladder.defender_shield_enabled = False
        self.ladder.save()
        response = self.client.get(self.ladder_url('pmc-pg-ladder-detail'))
        self.assertContains(response, 'Ladder Rules')
        self.assertNotContains(response, 'Defender Shield')

    def test_settings_form_turns_the_shield_on_and_off(self):
        self.client.force_login(self.organizer.user)
        ladder_settings = {
            'name': 'Main Ladder',
            'challenges_enabled': 'on',
            'challenge_range': 3,
            'open_challenge_limit': 1,
            'response_window_days': 7,
            'rematch_cooldown_days': 1,
            'reach_past_busy': 0,
        }
        self.client.post(self.ladder_url('pmc-pg-ladder-edit'), ladder_settings)
        self.ladder.refresh_from_db()
        self.assertFalse(self.ladder.defender_shield_enabled)
        self.client.post(self.ladder_url('pmc-pg-ladder-edit'), {**ladder_settings, 'defender_shield_enabled': 'on'})
        self.ladder.refresh_from_db()
        self.assertTrue(self.ladder.defender_shield_enabled)


@override_settings(STORAGES={
    'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
    'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
})
class LadderReachPastBusyTests(LadderTestBase):
    def setUp(self):
        super().setUp()
        self.ladder.challenge_range = 1
        self.ladder.save()

    def ladder_url(self, name):
        return reverse(name, args=[self.playgroup.slug, self.ladder.pk])

    def set_reach_past_busy(self, extra_places):
        self.ladder.reach_past_busy = extra_places
        self.ladder.save()

    def challenge_reason(self, challenger_number, defender_number):
        return self.ladder.get_challenge_ineligibility_reason(
            self.player(challenger_number), self.player(defender_number))

    def make_player_five_and_four_busy(self):
        self.ladder.issue_challenge(self.player(5), self.player(4))

    def start_rematch_cooldown(self, challenger_number, defender_number):
        challenge = self.ladder.issue_challenge(self.player(challenger_number), self.player(defender_number))
        self.ladder.withdraw_challenge(challenge, self.player(challenger_number).user)

    def challengeable_usernames_for(self, viewer_number):
        return [
            standing.entry.member.user.username
            for standing in self.ladder.get_standings_for(self.player(viewer_number))
            if standing.can_be_challenged
        ]

    def test_off_by_default(self):
        self.assertEqual(self.ladder.reach_past_busy, 0)
        self.make_player_five_and_four_busy()
        self.assertIn('You can only challenge players up to 1 places', self.challenge_reason(6, 3))

    def test_nearest_available_player_past_reach_can_be_challenged_when_everyone_within_reach_is_busy(self):
        self.set_reach_past_busy(2)
        self.make_player_five_and_four_busy()
        self.assertIsNone(self.challenge_reason(6, 3))
        challenge = self.ladder.issue_challenge(self.player(6), self.player(3))
        self.assertEqual(challenge.defender, self.player(3))

    def test_players_past_the_nearest_available_one_cannot_be_challenged(self):
        self.set_reach_past_busy(3)
        self.make_player_five_and_four_busy()
        self.assertIn('nearest available player', self.challenge_reason(6, 2))

    def test_reach_is_limited_to_the_extra_places(self):
        self.set_reach_past_busy(2)
        self.make_player_five_and_four_busy()
        self.assertIn('You can only challenge players up to 1 places', self.challenge_reason(6, 2))

    def test_no_reach_past_reach_while_someone_within_reach_is_free(self):
        self.set_reach_past_busy(2)
        self.assertIn('nearest available player', self.challenge_reason(6, 4))
        self.assertEqual(self.challengeable_usernames_for(6), self.usernames_for(5))

    def test_rematch_cooldown_and_shield_count_as_busy(self):
        self.set_reach_past_busy(2)
        self.ladder.defender_shield_enabled = True
        self.ladder.save()
        self.start_rematch_cooldown(6, 5)
        challenge = self.ladder.issue_challenge(self.player(5), self.player(4))
        self.ladder.record_result(challenge, self.player(4), self.player(4).user)
        self.assertIsNone(self.challenge_reason(6, 3))

    def test_challenger_at_their_own_limit_gets_no_extra_reach(self):
        self.set_reach_past_busy(2)
        self.ladder.issue_challenge(self.player(6), self.player(5))
        self.assertIsNotNone(self.challenge_reason(6, 4))
        self.assertEqual(self.challengeable_usernames_for(6), [])

    def test_standings_offer_only_the_nearest_available_player_past_reach(self):
        self.set_reach_past_busy(3)
        self.make_player_five_and_four_busy()
        self.assertEqual(self.challengeable_usernames_for(6), self.usernames_for(3))

    def test_next_available_challenges_past_reach_right_away(self):
        self.enable_next_available()
        self.set_reach_past_busy(2)
        self.make_player_five_and_four_busy()
        issued_challenge = self.ladder.join_next_available_queue(self.player(6))
        self.assertEqual(issued_challenge.defender, self.player(3))

    def test_next_available_matches_a_queued_player_past_reach_once_they_are_free(self):
        self.enable_next_available()
        self.set_reach_past_busy(1)
        self.start_rematch_cooldown(6, 5)
        busy_challenge = self.ladder.issue_challenge(self.player(4), self.player(3))
        self.assertIsNone(self.ladder.join_next_available_queue(self.player(6)))
        self.ladder.record_result(busy_challenge, self.player(3), self.player(3).user)
        self.assertTrue(any(
            challenge.challenger == self.player(6) and challenge.defender == self.player(4)
            for challenge in self.ladder.get_open_challenges()))

    def test_played_games_keep_the_normal_reach(self):
        self.set_reach_past_busy(2)
        self.make_player_five_and_four_busy()
        with self.assertRaisesMessage(LadderRuleViolation, 'Games can only be recorded'):
            self.ladder.record_played_result(self.player(6), self.player(3), self.player(6), self.player(6).user)

    def test_rules_card_explains_the_setting(self):
        self.client.force_login(self.player(6).user)
        response = self.client.get(self.ladder_url('pmc-pg-ladder-detail'))
        self.assertNotContains(response, 'Reach past busy')
        self.set_reach_past_busy(2)
        response = self.client.get(self.ladder_url('pmc-pg-ladder-detail'))
        self.assertContains(response, 'Reach past busy: 2 more places')

    def test_settings_form_saves_the_setting(self):
        self.client.force_login(self.organizer.user)
        self.client.post(self.ladder_url('pmc-pg-ladder-edit'), {
            'name': 'Main Ladder',
            'challenges_enabled': 'on',
            'challenge_range': 3,
            'reach_past_busy': 2,
            'open_challenge_limit': 1,
            'response_window_days': 7,
            'rematch_cooldown_days': 1,
        })
        self.ladder.refresh_from_db()
        self.assertEqual(self.ladder.reach_past_busy, 2)


@override_settings(STORAGES={
    'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
    'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
})
class LadderResultsListTests(LadderTestBase):
    def test_results_name_the_challenger(self):
        challenge = self.ladder.issue_challenge(self.player(5), self.player(4))
        self.ladder.record_result(challenge, self.player(4), self.player(4).user)
        self.ladder.record_played_result(self.player(6), self.player(3), self.player(3), self.player(6).user)
        self.client.force_login(self.player(6).user)
        response = self.client.get(reverse('pmc-pg-ladder-detail', args=[self.playgroup.slug, self.ladder.pk]))
        self.assertContains(response, '<li>player5 challenged</li>', html=True)
        self.assertNotContains(response, 'player6 challenged')
        self.assertContains(response, 'Played without a challenge')


class LadderNewTopPlayerTests(LadderTestBase):
    def setUp(self):
        super().setUp()
        self.enable_next_available()
        self.ladder.rematch_cooldown_days = 0
        self.ladder.save()

    def queued_usernames(self):
        return [entry.member.user.username for entry in self.ladder.get_next_available_queue()]

    def challenge_status(self, challenge):
        challenge.refresh_from_db()
        return challenge.status

    def queue_second_player_behind_a_busy_top_player(self):
        challenge_against_top_player = self.ladder.issue_challenge(self.player(3), self.player(1))
        self.ladder.join_next_available_queue(self.player(2))
        self.assertEqual(self.queued_usernames(), self.usernames_for(2))
        return challenge_against_top_player

    def queue_second_player_while_challenging_the_top_player(self):
        self.allow_open_challenges(2)
        challenge_for_top_spot = self.ladder.issue_challenge(self.player(2), self.player(1))
        self.ladder.join_next_available_queue(self.player(2))
        self.assertEqual(self.queued_usernames(), self.usernames_for(2))
        return challenge_for_top_spot

    def test_going_mad_mab_voids_the_champions_challenges_and_clears_the_new_top_players_request(self):
        challenge_against_top_player = self.queue_second_player_behind_a_busy_top_player()
        for _ in range(3):
            self.ladder.record_played_result(self.player(2), self.player(1), self.player(1), self.player(1).user)
        self.ladder.ascend_as_madlad(self.player(1))
        self.assertEqual(self.ranked_usernames(), self.usernames_for(2, 3, 4, 5, 6, 1))
        self.assertEqual(self.queued_usernames(), [])
        self.assertEqual(self.challenge_status(challenge_against_top_player), LadderChallenge.ChallengeStatuses.VOIDED)

    def test_the_top_player_leaving_voids_their_challenges_and_clears_the_new_top_players_request(self):
        challenge_against_top_player = self.queue_second_player_behind_a_busy_top_player()
        self.ladder.remove_member(self.player(1))
        self.assertEqual(self.ranked_usernames()[0], 'player2')
        self.assertEqual(self.queued_usernames(), [])
        self.assertEqual(self.challenge_status(challenge_against_top_player), LadderChallenge.ChallengeStatuses.VOIDED)

    def test_an_organizer_moving_a_player_to_the_top_clears_their_request(self):
        challenge_against_former_top_player = self.queue_second_player_behind_a_busy_top_player()
        self.ladder.move_member(self.player(2), 1)
        self.assertEqual(self.ranked_usernames()[0], 'player2')
        self.assertEqual(self.queued_usernames(), [])
        self.assertEqual(
            self.challenge_status(challenge_against_former_top_player), LadderChallenge.ChallengeStatuses.PENDING)

    def test_winning_a_played_game_to_the_top_clears_the_winners_request(self):
        challenge_against_former_top_player = self.queue_second_player_behind_a_busy_top_player()
        self.ladder.record_played_result(self.player(2), self.player(1), self.player(2), self.player(2).user)
        self.assertEqual(self.ranked_usernames()[0], 'player2')
        self.assertEqual(self.queued_usernames(), [])
        self.assertEqual(
            self.challenge_status(challenge_against_former_top_player), LadderChallenge.ChallengeStatuses.PENDING)

    def test_winning_a_challenge_for_the_top_spot_clears_the_winners_request(self):
        challenge_for_top_spot = self.queue_second_player_while_challenging_the_top_player()
        self.ladder.record_result(challenge_for_top_spot, self.player(2), self.player(2).user)
        self.assertEqual(self.ranked_usernames()[0], 'player2')
        self.assertEqual(self.queued_usernames(), [])

    def test_winning_the_top_spot_by_forfeit_clears_the_winners_request(self):
        challenge_for_top_spot = self.queue_second_player_while_challenging_the_top_player()
        self.make_overdue(challenge_for_top_spot)
        self.ladder.bring_up_to_date()
        self.assertEqual(self.ranked_usernames()[0], 'player2')
        self.assertEqual(self.queued_usernames(), [])
        self.assertEqual(self.challenge_status(challenge_for_top_spot), LadderChallenge.ChallengeStatuses.FORFEITED)


@mock.patch.dict(os.environ, {'PMC_RATINGS_API_KEY': 'test-key'})
@override_settings(STORAGES={
    'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
    'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
})
class RefreshLaddersEndpointTests(LadderTestBase):
    def refresh(self, **headers):
        return self.client.post(reverse('pmc-refresh-ladders'), **headers)

    def test_requires_the_api_key(self):
        self.assertEqual(self.refresh().status_code, 403)
        self.assertEqual(self.refresh(HTTP_X_API_KEY='wrong').status_code, 403)

    def test_forfeits_overdue_challenges_then_fulfills_queued_requests(self):
        self.enable_next_available()
        self.ladder.issue_challenge(self.player(2), self.player(1))
        overdue_challenge = self.ladder.issue_challenge(self.player(4), self.player(3))
        cooled_down_challenge = self.ladder.issue_challenge(self.player(6), self.player(5))
        self.ladder.withdraw_challenge(cooled_down_challenge, self.player(6).user)
        self.ladder.join_next_available_queue(self.player(6))
        self.make_overdue(overdue_challenge)

        response = self.refresh(HTTP_X_API_KEY='test-key')

        self.assertEqual(response.status_code, 200)
        overdue_challenge.refresh_from_db()
        self.assertEqual(overdue_challenge.status, LadderChallenge.ChallengeStatuses.FORFEITED)
        self.assertEqual(self.ranked_usernames(), self.usernames_for(1, 2, 4, 3, 5, 6))
        self.assertTrue(self.ladder.get_open_challenges().filter(
            match__player_one=self.player(6), match__player_two=self.player(4)).exists())

    def test_skips_ladders_whose_playgroup_has_ladders_turned_off(self):
        challenge = self.ladder.issue_challenge(self.player(4), self.player(3))
        self.make_overdue(challenge)
        PlaygroupFeature.objects.filter(playgroup=self.playgroup).update(is_enabled=False)
        self.refresh(HTTP_X_API_KEY='test-key')
        challenge.refresh_from_db()
        self.assertEqual(challenge.status, LadderChallenge.ChallengeStatuses.PENDING)


class LadderResultTests(LadderTestBase):
    def test_ties_are_rejected_unless_the_ladder_allows_them(self):
        challenge = self.ladder.issue_challenge(self.player(5), self.player(3))
        with self.assertRaisesMessage(LadderRuleViolation, 'Ties are not allowed'):
            self.ladder.record_result(challenge, None, self.player(5).user)
        challenge.refresh_from_db()
        self.assertTrue(challenge.is_pending())

    def test_played_result_ties_are_rejected_unless_the_ladder_allows_them(self):
        with self.assertRaisesMessage(LadderRuleViolation, 'Ties are not allowed'):
            self.ladder.record_played_result(
                self.player(5), self.player(3), None, self.player(5).user)
        self.assertFalse(self.ladder.challenges.exists())

    def test_challenger_win_moves_challenger_directly_ahead_of_defender(self):
        challenge = self.ladder.issue_challenge(self.player(5), self.player(3))
        self.ladder.record_result(challenge, self.player(5), self.player(5).user)

        self.assertEqual(self.ranked_usernames(), self.usernames_for(1, 2, 5, 3, 4, 6))
        self.assert_positions_contiguous()
        challenge.refresh_from_db()
        self.assertEqual(challenge.status, LadderChallenge.ChallengeStatuses.COMPLETED)
        self.assertEqual(challenge.match.result.winner, self.player(5))
        self.assertFalse(challenge.match.result.is_forfeit)

    def test_defender_win_keeps_positions(self):
        challenge = self.ladder.issue_challenge(self.player(5), self.player(3))
        self.ladder.record_result(challenge, self.player(3), self.player(3).user)
        self.assertEqual(self.ranked_usernames(), self.usernames_for(1, 2, 3, 4, 5, 6))

    def test_tie_keeps_positions(self):
        self.allow_ties()
        challenge = self.ladder.issue_challenge(self.player(5), self.player(3))
        self.ladder.record_result(challenge, None, self.player(5).user)
        challenge.refresh_from_db()
        self.assertTrue(challenge.match.result.is_tie())
        self.assertEqual(self.ranked_usernames(), self.usernames_for(1, 2, 3, 4, 5, 6))

    def test_organizer_may_record_a_result(self):
        challenge = self.ladder.issue_challenge(self.player(5), self.player(3))
        self.ladder.record_result(challenge, self.player(3), self.organizer.user)
        challenge.refresh_from_db()
        self.assertEqual(challenge.match.result.recorded_by, self.organizer.user)

    def test_unrelated_player_cannot_record_a_result(self):
        challenge = self.ladder.issue_challenge(self.player(5), self.player(3))
        with self.assertRaises(PermissionDenied):
            self.ladder.record_result(challenge, self.player(3), self.player(1).user)

    def test_winner_must_be_in_the_match(self):
        challenge = self.ladder.issue_challenge(self.player(5), self.player(3))
        with self.assertRaisesMessage(LadderRuleViolation, 'must be one of the players'):
            self.ladder.record_result(challenge, self.player(1), self.organizer.user)

    def test_resolved_challenge_cannot_be_recorded_again(self):
        challenge = self.ladder.issue_challenge(self.player(5), self.player(3))
        self.ladder.record_result(challenge, self.player(3), self.player(3).user)
        with self.assertRaisesMessage(LadderRuleViolation, 'already been resolved'):
            self.ladder.record_result(challenge, self.player(5), self.player(5).user)

    def test_result_after_deadline_is_rejected_and_challenger_wins_by_forfeit(self):
        challenge = self.ladder.issue_challenge(self.player(5), self.player(3))
        self.make_overdue(challenge)

        with self.assertRaisesMessage(LadderRuleViolation, 'won by forfeit'):
            self.ladder.record_result(challenge, self.player(3), self.player(3).user)

        challenge.refresh_from_db()
        self.assertEqual(challenge.status, LadderChallenge.ChallengeStatuses.FORFEITED)
        self.assertTrue(challenge.match.result.is_forfeit)
        self.assertIsNone(challenge.match.result.recorded_by)
        self.assertEqual(self.ranked_usernames(), self.usernames_for(1, 2, 5, 3, 4, 6))

    def test_challenger_already_ahead_of_defender_does_not_move(self):
        challenge = self.ladder.issue_challenge(self.player(5), self.player(3))
        self.ladder.move_member(self.player(5), 1)
        self.ladder.record_result(challenge, self.player(5), self.player(5).user)
        self.assertEqual(self.ranked_usernames(), self.usernames_for(5, 1, 2, 3, 4, 6))


class LadderForfeitTests(LadderTestBase):
    def test_forfeit_is_dated_at_the_deadline_not_when_processed(self):
        challenge = self.ladder.issue_challenge(self.player(4), self.player(3))
        self.make_overdue(challenge, days_overdue=3)
        deadline = LadderChallenge.objects.get(pk=challenge.pk).respond_by

        self.ladder.bring_up_to_date()

        challenge.refresh_from_db()
        self.assertEqual(challenge.resolved_on, deadline)

    def test_only_overdue_challenges_are_forfeited(self):
        self.allow_open_challenges(2)
        overdue = self.ladder.issue_challenge(self.player(4), self.player(3))
        upcoming = self.ladder.issue_challenge(self.player(6), self.player(5))
        self.make_overdue(overdue)

        self.ladder.bring_up_to_date()

        overdue.refresh_from_db()
        upcoming.refresh_from_db()
        self.assertEqual(overdue.status, LadderChallenge.ChallengeStatuses.FORFEITED)
        self.assertTrue(upcoming.is_pending())
        self.assertEqual(self.ranked_usernames(), self.usernames_for(1, 2, 4, 3, 5, 6))

    def test_overdue_challenges_resolve_in_deadline_order(self):
        self.allow_open_challenges(2)
        earlier = self.ladder.issue_challenge(self.player(4), self.player(3))
        later = self.ladder.issue_challenge(self.player(6), self.player(4))
        self.make_overdue(earlier, days_overdue=2)
        self.make_overdue(later, days_overdue=1)

        self.ladder.bring_up_to_date()

        self.assertEqual(self.ranked_usernames(), self.usernames_for(1, 2, 6, 4, 3, 5))
        self.assert_positions_contiguous()

    def test_resolving_twice_changes_nothing(self):
        challenge = self.ladder.issue_challenge(self.player(4), self.player(3))
        self.make_overdue(challenge)
        self.ladder.bring_up_to_date()
        self.ladder.bring_up_to_date()
        self.assertEqual(LadderChallenge.objects.get(pk=challenge.pk).match.result.is_forfeit, True)
        self.assertEqual(self.ranked_usernames(), self.usernames_for(1, 2, 4, 3, 5, 6))

    def test_overdue_challenge_frees_slot_before_issuing(self):
        challenge = self.ladder.issue_challenge(self.player(4), self.player(3))
        self.make_overdue(challenge)
        next_challenge = self.ladder.issue_challenge(self.player(3), self.player(2))
        self.assertTrue(next_challenge.is_pending())


class LadderWithdrawAndVoidTests(LadderTestBase):
    def test_challenger_can_withdraw(self):
        challenge = self.ladder.issue_challenge(self.player(4), self.player(3))
        self.ladder.withdraw_challenge(challenge, self.player(4).user)
        challenge.refresh_from_db()
        self.assertEqual(challenge.status, LadderChallenge.ChallengeStatuses.WITHDRAWN)

    def test_defender_cannot_withdraw(self):
        challenge = self.ladder.issue_challenge(self.player(4), self.player(3))
        with self.assertRaises(PermissionDenied):
            self.ladder.withdraw_challenge(challenge, self.player(3).user)

    def test_organizer_can_withdraw(self):
        challenge = self.ladder.issue_challenge(self.player(4), self.player(3))
        self.ladder.withdraw_challenge(challenge, self.organizer.user)
        challenge.refresh_from_db()
        self.assertEqual(challenge.status, LadderChallenge.ChallengeStatuses.WITHDRAWN)

    def test_resolved_challenge_cannot_be_withdrawn(self):
        challenge = self.ladder.issue_challenge(self.player(4), self.player(3))
        self.ladder.record_result(challenge, self.player(3), self.player(4).user)
        with self.assertRaisesMessage(LadderRuleViolation, 'already been resolved'):
            self.ladder.withdraw_challenge(challenge, self.player(4).user)

    def test_organizer_void_marks_result_voided_without_moving_players(self):
        challenge = self.ladder.issue_challenge(self.player(4), self.player(3))
        self.ladder.record_result(challenge, self.player(4), self.player(4).user)

        self.ladder.void_challenge(challenge, self.organizer.user)

        challenge.refresh_from_db()
        self.assertEqual(challenge.status, LadderChallenge.ChallengeStatuses.VOIDED)
        self.assertTrue(challenge.match.result.is_voided())
        self.assertEqual(challenge.match.result.voided_by, self.organizer.user)
        self.assertEqual(self.ranked_usernames(), self.usernames_for(1, 2, 4, 3, 5, 6))

    def test_player_cannot_void(self):
        challenge = self.ladder.issue_challenge(self.player(4), self.player(3))
        with self.assertRaises(PermissionDenied):
            self.ladder.void_challenge(challenge, self.player(4).user)

    def test_withdrawn_challenge_cannot_be_voided(self):
        challenge = self.ladder.issue_challenge(self.player(4), self.player(3))
        self.ladder.withdraw_challenge(challenge, self.player(4).user)
        with self.assertRaisesMessage(LadderRuleViolation, 'already been withdrawn or voided'):
            self.ladder.void_challenge(challenge, self.organizer.user)


class LadderStandingHighlightTests(LadderTestBase):
    def hold_position_for(self, member, held_for):
        LadderEntry.objects.filter(ladder=self.ladder, member=member).update(
            position_since=timezone.now() - held_for)

    def top_spot_description(self):
        return self.ladder.get_standings_for(None)[0].top_spot_description

    def test_top_spot_is_described_after_one_full_day(self):
        self.hold_position_for(self.player(1), timedelta(hours=23))
        self.assertIsNone(self.top_spot_description())

        self.hold_position_for(self.player(1), timedelta(days=1, minutes=1))
        self.assertIn('1 day', self.top_spot_description())

    def test_only_the_top_spot_is_described(self):
        for player in self.players:
            self.hold_position_for(player, timedelta(days=3))
        descriptions = [standing.top_spot_description for standing in self.ladder.get_standings_for(None)]
        self.assertIsNotNone(descriptions[0])
        self.assertEqual(descriptions[1:], [None] * 5)

    def test_taking_the_top_spot_restarts_the_count(self):
        for player in self.players:
            self.hold_position_for(player, timedelta(days=3))
        challenge = self.ladder.issue_challenge(self.player(2), self.player(1))
        self.ladder.record_result(challenge, self.player(2), self.player(2).user)
        self.assertEqual(self.ranked_usernames()[0], 'player2')
        self.assertIsNone(self.top_spot_description())

    def test_top_spot_description_rotates_by_days_held(self):
        def phrase_without_duration(full_days_held):
            return describe_top_spot(self.playgroup, full_days_held).replace(f'{full_days_held} days', '')

        rotation_length = len(TOP_SPOT_DESCRIPTIONS)
        one_full_rotation = range(rotation_length, rotation_length * 2)
        self.assertEqual(
            len({phrase_without_duration(days) for days in one_full_rotation}), rotation_length)
        for days in one_full_rotation:
            self.assertEqual(phrase_without_duration(days),
                             phrase_without_duration(days + rotation_length))


@override_settings(STORAGES={
    'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
    'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
})
class LadderViewTests(LadderTestBase):
    def ladder_url(self, name, *args):
        return reverse(name, args=[self.playgroup.slug, self.ladder.pk, *args])

    def message_texts(self, response):
        return [str(message) for message in get_messages(response.wsgi_request)]

    def test_detail_requires_login(self):
        response = self.client.get(self.ladder_url('pmc-pg-ladder-detail'))
        self.assertEqual(response.status_code, 302)

    def test_non_members_are_redirected_to_the_playgroup(self):
        outsider = User.objects.create_user(username='outsider')
        self.client.force_login(outsider)
        playgroup_url = reverse('pmc-pg-detail', args=[self.playgroup.slug])
        for ladder_page_url in (
                self.ladder_url('pmc-pg-ladder-detail'),
                reverse('pmc-pg-ladders', args=[self.playgroup.slug])):
            response = self.client.get(ladder_page_url)
            self.assertRedirects(response, playgroup_url)
            self.assertIn('Ladders are only available to playgroup members.',
                          self.message_texts(response))

    def test_standings_offer_a_challenge_button_for_challengeable_players(self):
        self.client.force_login(self.player(5).user)
        response = self.client.get(self.ladder_url('pmc-pg-ladder-detail'))
        self.assertContains(response, 'hx-vals=\'{"defender_id"', count=3)

        self.client.force_login(self.player(1).user)
        response = self.client.get(self.ladder_url('pmc-pg-ladder-detail'))
        self.assertNotContains(response, 'hx-vals=\'{"defender_id"')

    def test_detail_renders_the_description_as_markdown(self):
        self.ladder.description = '**Play at the shop.**'
        self.ladder.save()
        self.client.force_login(self.player(5).user)
        response = self.client.get(self.ladder_url('pmc-pg-ladder-detail'))
        self.assertContains(response, '<strong>Play at the shop.</strong>')

    def test_detail_lists_the_rematch_cooldown_only_when_set(self):
        self.client.force_login(self.player(5).user)
        response = self.client.get(self.ladder_url('pmc-pg-ladder-detail'))
        self.assertContains(response, '1-day cooldown')

        self.ladder.rematch_cooldown_days = 0
        self.ladder.save()
        response = self.client.get(self.ladder_url('pmc-pg-ladder-detail'))
        self.assertNotContains(response, 'cooldown')

    def test_detail_lists_standings_and_challenge_options(self):
        self.client.force_login(self.player(5).user)
        response = self.client.get(self.ladder_url('pmc-pg-ladder-detail'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [standing.entry.member for standing in response.context['standings']], self.players)
        self.assertEqual(
            [standing.rank for standing in response.context['challengeable_standings']], [2, 3, 4])
        self.assertContains(response, 'name="defender_id"', count=3)
        self.assertContains(response, "You're #5")

    def test_next_step_offers_nearer_players_when_the_farthest_is_in_a_challenge(self):
        self.ladder.issue_challenge(self.player(3), self.player(1))
        self.client.force_login(self.player(6).user)
        response = self.client.get(self.ladder_url('pmc-pg-ladder-detail'))
        self.assertEqual(
            [standing.rank for standing in response.context['challengeable_standings']], [4, 5])
        self.assertContains(response, 'data-dialog-open="challenge-dialog"')
        self.assertNotContains(response, 'reached their limit')

    def test_next_step_asks_players_to_hang_tight_when_nobody_in_reach_can_be_challenged(self):
        self.ladder.issue_challenge(self.player(4), self.player(3))
        withdrawn_challenge = self.ladder.issue_challenge(self.player(6), self.player(5))
        self.ladder.withdraw_challenge(withdrawn_challenge, self.player(6).user)
        self.client.force_login(self.player(6).user)
        response = self.client.get(self.ladder_url('pmc-pg-ladder-detail'))
        self.assertEqual(response.context['challengeable_standings'], [])
        self.assertContains(response, 'Hang tight, a new challenge will open up soon!')
        self.assertNotContains(response, 'Challenge Next Available')
        self.assertNotContains(response, 'reached their limit')
        self.assertNotContains(response, 'You can challenge player5 again in')
        self.assertContains(response, 'You played player5 recently')

        self.enable_next_available()
        response = self.client.get(self.ladder_url('pmc-pg-ladder-detail'))
        self.assertContains(response, 'Challenge Next Available')

    def test_players_join_and_leave_the_next_available_queue_from_the_ladder_page(self):
        self.enable_next_available()
        self.ladder.issue_challenge(self.player(4), self.player(3))
        withdrawn_challenge = self.ladder.issue_challenge(self.player(6), self.player(5))
        self.ladder.withdraw_challenge(withdrawn_challenge, self.player(6).user)
        self.client.force_login(self.player(6).user)

        response = self.client.post(self.ladder_url('pmc-pg-ladder-next-available-join'), follow=True)
        self.assertIn("You're in line for the next available challenge.", self.message_texts(response))
        self.assertContains(response, "<strong>You're #6</strong> and will challenge the highest player")
        self.assertContains(response, '<h2>Next Available</h2>', html=True)
        self.assertContains(response, 'Cancel Next Available')
        self.assertContains(
            response, f'hx-post="{self.ladder_url("pmc-pg-ladder-next-available-leave")}"', count=2)
        self.assertNotContains(response, 'Challenge Next Available')

        response = self.client.post(self.ladder_url('pmc-pg-ladder-next-available-leave'), follow=True)
        self.assertIn("You're no longer waiting for the next available challenge.", self.message_texts(response))
        self.assertNotContains(response, '<h2>Next Available</h2>', html=True)
        self.assertContains(response, 'Challenge Next Available')

    def test_challenge_next_available_issues_an_available_challenge_immediately(self):
        self.enable_next_available()
        self.client.force_login(self.player(6).user)
        response = self.client.post(self.ladder_url('pmc-pg-ladder-next-available-join'), follow=True)
        self.assertIn('Challenge issued to player3.', self.message_texts(response))
        self.assertEqual(self.ladder.get_next_available_queue(), [])
        self.assertTrue(self.ladder.get_open_challenges().filter(
            match__player_one=self.player(6), match__player_two=self.player(3)).exists())

    def test_next_step_pulses_only_while_a_challenge_is_open(self):
        self.client.force_login(self.player(3).user)
        response = self.client.get(self.ladder_url('pmc-pg-ladder-detail'))
        self.assertContains(response, 'Up next')
        self.assertNotContains(response, 'pulse-dot')

        self.ladder.issue_challenge(self.player(4), self.player(3))
        response = self.client.get(self.ladder_url('pmc-pg-ladder-detail'))
        self.assertContains(response, 'Your move')
        self.assertContains(response, 'pulse-dot')

    def test_detail_labels_overdue_challenges_without_resolving_them(self):
        challenge = self.ladder.issue_challenge(self.player(4), self.player(3))
        self.make_overdue(challenge)
        self.client.force_login(self.player(3).user)
        response = self.client.get(self.ladder_url('pmc-pg-ladder-detail'))
        challenge.refresh_from_db()
        self.assertEqual(challenge.status, LadderChallenge.ChallengeStatuses.PENDING)
        self.assertContains(response, 'Overdue, player4 wins by forfeit')
        self.assertContains(response, 'The response window has passed, so player4 wins by forfeit.')
        self.assertNotContains(response, 'Record Result')
        self.assertNotContains(response, 'Your move')

    def test_detail_leaves_queued_requests_for_the_scheduled_refresh(self):
        self.enable_next_available()
        self.ladder.issue_challenge(self.player(4), self.player(3))
        cooled_down_challenge = self.ladder.issue_challenge(self.player(6), self.player(5))
        self.ladder.withdraw_challenge(cooled_down_challenge, self.player(6).user)
        self.ladder.join_next_available_queue(self.player(6))
        LadderChallenge.objects.filter(pk=cooled_down_challenge.pk).update(
            resolved_on=timezone.now() - timedelta(days=2))
        self.client.force_login(self.player(6).user)
        self.client.get(self.ladder_url('pmc-pg-ladder-detail'))
        self.assertEqual(len(self.ladder.get_next_available_queue()), 1)

    def test_overdue_result_page_explains_the_forfeit(self):
        challenge = self.ladder.issue_challenge(self.player(5), self.player(3))
        self.make_overdue(challenge)
        self.client.force_login(self.player(3).user)
        response = self.client.get(self.ladder_url('pmc-pg-ladder-challenge-result', challenge.pk))
        self.assertRedirects(response, self.ladder_url('pmc-pg-ladder-detail'))
        self.assertIn('The response window has passed, so the challenger won by forfeit.',
                      self.message_texts(response))

    def test_staff_pages_forbidden_for_players(self):
        self.client.force_login(self.player(1).user)
        self.assertEqual(self.client.get(self.ladder_url('pmc-pg-ladder-manage')).status_code, 403)
        self.assertEqual(self.client.get(self.ladder_url('pmc-pg-ladder-edit')).status_code, 403)
        self.assertEqual(self.client.get(
            reverse('pmc-pg-ladder-new', args=[self.playgroup.slug])).status_code, 403)

    def test_manage_page_renders_for_organizer(self):
        self.ladder.issue_challenge(self.player(4), self.player(3))
        self.client.force_login(self.organizer.user)
        response = self.client.get(self.ladder_url('pmc-pg-ladder-manage') + '?tab=challenges')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Void</button>')

    def test_organizer_shuffles_the_ladder(self):
        self.ladder.issue_challenge(self.player(4), self.player(3))
        self.client.force_login(self.organizer.user)
        with mock.patch('pmc.models.random.shuffle', side_effect=lambda entries: entries.reverse()):
            response = self.client.post(self.ladder_url('pmc-pg-ladder-shuffle'))
        self.assertRedirects(response, self.ladder_url('pmc-pg-ladder-manage'))
        self.assertIn(
            'Ladder shuffled. Open challenges were cancelled and the Next Available line was cleared.',
            self.message_texts(response))
        self.assertEqual(self.ranked_usernames(), self.usernames_for(6, 5, 4, 3, 2, 1))
        self.assertFalse(self.ladder.get_open_challenges().exists())

    def test_players_cannot_shuffle_the_ladder(self):
        self.client.force_login(self.player(1).user)
        response = self.client.post(self.ladder_url('pmc-pg-ladder-shuffle'))
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.ranked_usernames(), self.usernames_for(1, 2, 3, 4, 5, 6))

    def test_shuffle_requires_post(self):
        self.client.force_login(self.organizer.user)
        response = self.client.get(self.ladder_url('pmc-pg-ladder-shuffle'))
        self.assertEqual(response.status_code, 405)

    def test_manage_roster_offers_shuffle_only_with_two_or_more_players(self):
        self.client.force_login(self.organizer.user)
        response = self.client.get(self.ladder_url('pmc-pg-ladder-manage'))
        self.assertContains(response, 'Shuffle Ladder</button>')
        for player in self.players[1:]:
            self.ladder.remove_member(player)
        response = self.client.get(self.ladder_url('pmc-pg-ladder-manage'))
        self.assertNotContains(response, 'Shuffle Ladder</button>')

    def test_actions_require_post(self):
        self.client.force_login(self.player(1).user)
        response = self.client.get(self.ladder_url('pmc-pg-ladder-leave'))
        self.assertEqual(response.status_code, 405)

    def test_ladders_are_unavailable_for_global_playgroups(self):
        global_playgroup = Playgroup.objects.create(
            name='Global', slug='global', is_global=True)
        self.enable_ladders_for(global_playgroup)
        self.client.force_login(self.player(1).user)
        response = self.client.get(reverse('pmc-pg-ladders', args=[global_playgroup.slug]))
        self.assertEqual(response.status_code, 404)

    def test_ladder_from_another_playgroup_is_not_found(self):
        other_playgroup = Playgroup.objects.create(name='Other', slug='other')
        self.enable_ladders_for(other_playgroup)
        other_member = self.create_member('other-member', playgroup=other_playgroup)
        self.client.force_login(other_member.user)
        response = self.client.get(
            reverse('pmc-pg-ladder-detail', args=[other_playgroup.slug, self.ladder.pk]))
        self.assertEqual(response.status_code, 404)

    def test_join_adds_member_at_the_bottom(self):
        newcomer = self.create_member('newcomer')
        self.client.force_login(newcomer.user)
        response = self.client.post(self.ladder_url('pmc-pg-ladder-join'))
        self.assertRedirects(response, self.ladder_url('pmc-pg-ladder-detail'))
        self.assertEqual(self.ladder.get_rank_of(newcomer), 7)

    def test_htmx_leave_responds_with_htmx_redirect(self):
        self.client.force_login(self.player(2).user)
        response = self.client.post(
            self.ladder_url('pmc-pg-ladder-leave'), HTTP_HX_REQUEST='true')
        self.assertEqual(response['HX-Redirect'], self.ladder_url('pmc-pg-ladder-detail'))
        self.assertIsNone(self.ladder.get_rank_of(self.player(2)))

    def test_issue_challenge_view(self):
        self.client.force_login(self.player(4).user)
        response = self.client.post(
            self.ladder_url('pmc-pg-ladder-challenge-new'), {'defender_id': self.player(3).pk})
        self.assertIn('Challenge issued to player3.', self.message_texts(response))
        self.assertEqual(self.ladder.get_open_challenges().count(), 1)

    def test_rejected_challenge_shows_reason_and_creates_nothing(self):
        self.client.force_login(self.player(6).user)
        response = self.client.post(
            self.ladder_url('pmc-pg-ladder-challenge-new'), {'defender_id': self.player(1).pk})
        self.assertIn('You can only challenge players up to 3 places above you.',
                      self.message_texts(response))
        self.assertFalse(self.ladder.challenges.exists())

    def test_record_result_view_offers_a_tie_only_when_allowed(self):
        challenge = self.ladder.issue_challenge(self.player(5), self.player(3))
        self.client.force_login(self.player(3).user)
        result_url = self.ladder_url('pmc-pg-ladder-challenge-result', challenge.pk)

        def outcome_values():
            return [value for value, _ in self.client.get(result_url).context['form'].fields['outcome'].choices]

        self.assertNotIn('tie', outcome_values())
        self.allow_ties()
        self.assertIn('tie', outcome_values())

    def test_record_result_view(self):
        challenge = self.ladder.issue_challenge(self.player(5), self.player(3))
        self.client.force_login(self.player(3).user)
        result_url = self.ladder_url('pmc-pg-ladder-challenge-result', challenge.pk)

        self.assertEqual(self.client.get(result_url).status_code, 200)
        self.client.post(result_url, {'outcome': 'player_one'})

        self.assertEqual(self.ranked_usernames(), self.usernames_for(1, 2, 5, 3, 4, 6))

    def test_record_result_view_forbidden_for_unrelated_players(self):
        challenge = self.ladder.issue_challenge(self.player(5), self.player(3))
        self.client.force_login(self.player(1).user)
        response = self.client.get(
            self.ladder_url('pmc-pg-ladder-challenge-result', challenge.pk))
        self.assertEqual(response.status_code, 403)

    def test_create_ladder_with_defaults(self):
        self.client.force_login(self.organizer.user)
        response = self.client.post(reverse('pmc-pg-ladder-new', args=[self.playgroup.slug]), {
            'name': 'Second Ladder',
            'challenges_enabled': 'on',
            'challenge_range': 3,
            'open_challenge_limit': 1,
            'response_window_days': 7,
            'rematch_cooldown_days': 1,
            'reach_past_busy': 0,
        })
        ladder = Ladder.objects.get(name='Second Ladder')
        self.assertRedirects(response, reverse(
            'pmc-pg-ladder-manage', args=[self.playgroup.slug, ladder.pk]))
        self.assertEqual(ladder.playgroup, self.playgroup)
        self.assertEqual(ladder.created_by, self.organizer.user)

    def test_create_ladder_rejects_duplicate_name(self):
        self.client.force_login(self.organizer.user)
        response = self.client.post(reverse('pmc-pg-ladder-new', args=[self.playgroup.slug]), {
            'name': 'main ladder',
            'challenge_range': 3,
            'open_challenge_limit': 1,
            'response_window_days': 7,
            'rematch_cooldown_days': 1,
            'reach_past_busy': 0,
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'already has a ladder with that name')

    def test_organizer_adds_member_at_position(self):
        newcomer = self.create_member('newcomer')
        self.client.force_login(self.organizer.user)
        self.client.post(self.ladder_url('pmc-pg-ladder-member-add'),
                         {'member': newcomer.pk, 'position': 1})
        self.assertEqual(self.ladder.get_rank_of(newcomer), 1)

    def test_organizer_moves_member(self):
        self.client.force_login(self.organizer.user)
        self.client.post(
            self.ladder_url('pmc-pg-ladder-member-move', self.player(6).pk), {'position': 2})
        self.assertEqual(self.ranked_usernames(), self.usernames_for(1, 6, 2, 3, 4, 5))

    def test_organizer_removes_member(self):
        self.client.force_login(self.organizer.user)
        self.client.post(self.ladder_url('pmc-pg-ladder-member-remove', self.player(1).pk))
        self.assertEqual(self.ranked_usernames(), self.usernames_for(2, 3, 4, 5, 6))

    def test_player_cannot_move_members(self):
        self.client.force_login(self.player(6).user)
        response = self.client.post(
            self.ladder_url('pmc-pg-ladder-member-move', self.player(6).pk), {'position': 1})
        self.assertEqual(response.status_code, 403)

    def test_disabling_challenges_voids_open_challenges(self):
        challenge = self.ladder.issue_challenge(self.player(4), self.player(3))
        self.client.force_login(self.organizer.user)
        self.client.post(self.ladder_url('pmc-pg-ladder-edit'), {
            'name': 'Main Ladder',
            'challenge_range': 3,
            'open_challenge_limit': 1,
            'response_window_days': 7,
            'rematch_cooldown_days': 1,
            'reach_past_busy': 0,
        })
        challenge.refresh_from_db()
        self.assertEqual(challenge.status, LadderChallenge.ChallengeStatuses.VOIDED)
        self.make_overdue(challenge)
        self.ladder.bring_up_to_date()
        self.assertEqual(self.ranked_usernames(), self.usernames_for(1, 2, 3, 4, 5, 6))

    def test_turning_off_next_available_clears_the_queue(self):
        self.enable_next_available()
        self.ladder.issue_challenge(self.player(4), self.player(3))
        cooled_down_challenge = self.ladder.issue_challenge(self.player(6), self.player(5))
        self.ladder.withdraw_challenge(cooled_down_challenge, self.player(6).user)
        self.ladder.join_next_available_queue(self.player(6))
        self.client.force_login(self.organizer.user)
        self.client.post(self.ladder_url('pmc-pg-ladder-edit'), {
            'name': 'Main Ladder',
            'challenges_enabled': 'on',
            'challenge_range': 3,
            'open_challenge_limit': 1,
            'response_window_days': 7,
            'rematch_cooldown_days': 1,
            'reach_past_busy': 0,
        })
        self.ladder.refresh_from_db()
        self.assertFalse(self.ladder.next_available_enabled)
        self.assertEqual(self.ladder.get_next_available_queue(), [])

    def test_late_result_view_explains_the_forfeit(self):
        challenge = self.ladder.issue_challenge(self.player(5), self.player(3))
        self.make_overdue(challenge)
        self.client.force_login(self.player(3).user)
        response = self.client.post(
            self.ladder_url('pmc-pg-ladder-challenge-result', challenge.pk), {'outcome': 'player_two'})
        self.assertIn('The response window has passed, so the challenger won by forfeit.',
                      self.message_texts(response))
        self.assertEqual(self.ranked_usernames(), self.usernames_for(1, 2, 5, 3, 4, 6))

    def test_challenging_a_member_of_another_playgroup_is_not_found(self):
        other_playgroup = Playgroup.objects.create(name='Other', slug='other')
        outsider = self.create_member('outsider', playgroup=other_playgroup)
        self.client.force_login(self.player(4).user)
        response = self.client.post(
            self.ladder_url('pmc-pg-ladder-challenge-new'), {'defender_id': outsider.pk})
        self.assertEqual(response.status_code, 404)

    def test_malformed_defender_is_not_found(self):
        self.client.force_login(self.player(4).user)
        response = self.client.post(
            self.ladder_url('pmc-pg-ladder-challenge-new'), {'defender_id': 'abc'})
        self.assertEqual(response.status_code, 404)

    def test_htmx_withdraw_responds_with_htmx_redirect(self):
        challenge = self.ladder.issue_challenge(self.player(4), self.player(3))
        self.client.force_login(self.player(4).user)
        response = self.client.post(
            self.ladder_url('pmc-pg-ladder-challenge-withdraw', challenge.pk), HTTP_HX_REQUEST='true')
        self.assertEqual(response['HX-Redirect'], self.ladder_url('pmc-pg-ladder-detail'))
        challenge.refresh_from_db()
        self.assertEqual(challenge.status, LadderChallenge.ChallengeStatuses.WITHDRAWN)

    def test_player_cannot_void_via_view(self):
        challenge = self.ladder.issue_challenge(self.player(4), self.player(3))
        self.client.force_login(self.player(4).user)
        response = self.client.post(
            self.ladder_url('pmc-pg-ladder-challenge-void', challenge.pk))
        self.assertEqual(response.status_code, 403)

    def test_organizer_voids_via_view(self):
        challenge = self.ladder.issue_challenge(self.player(4), self.player(3))
        self.client.force_login(self.organizer.user)
        response = self.client.post(
            self.ladder_url('pmc-pg-ladder-challenge-void', challenge.pk))
        self.assertRedirects(response, self.ladder_url('pmc-pg-ladder-manage') + '?tab=challenges')
        challenge.refresh_from_db()
        self.assertEqual(challenge.status, LadderChallenge.ChallengeStatuses.VOIDED)


@override_settings(STORAGES={
    'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
    'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
})
class LadderNavigationTests(LadderTestBase):
    def nav_names(self, user, playgroup):
        self.client.force_login(user)
        response = self.client.get(reverse('pmc-pg-detail', args=[playgroup.slug]))
        return [str(link['name']) for link in response.context['nav_links']]

    def test_ladders_link_shown_when_ladders_exist(self):
        self.assertIn('Play', self.nav_names(self.player(1).user, self.playgroup))

    def test_ladders_link_shown_to_staff_before_any_ladder_exists(self):
        playgroup = Playgroup.objects.create(name='Fresh', slug='fresh')
        self.enable_ladders_for(playgroup)
        organizer = self.create_member('fresh-organizer', playgroup=playgroup, is_staff=True)
        self.assertIn('Play', self.nav_names(organizer.user, playgroup))

    def test_ladders_link_hidden_from_players_when_no_ladders_exist(self):
        playgroup = Playgroup.objects.create(name='Fresh', slug='fresh')
        self.enable_ladders_for(playgroup)
        member = self.create_member('fresh-member', playgroup=playgroup)
        self.assertNotIn('Play', self.nav_names(member.user, playgroup))

    def test_ladders_hidden_from_non_members(self):
        outsider = User.objects.create_user(username='outsider')
        self.assertNotIn('Play', self.nav_names(outsider, self.playgroup))
        response = self.client.get(reverse('pmc-pg-detail', args=[self.playgroup.slug]))
        self.assertNotIn('ladders', response.context)

    def test_playgroup_page_lists_ladders_for_members(self):
        self.client.force_login(self.player(1).user)
        response = self.client.get(reverse('pmc-pg-detail', args=[self.playgroup.slug]))
        self.assertContains(response, 'Main Ladder')


class FeatureResolutionTests(TestCase):
    def setUp(self):
        self.playgroup = Playgroup.objects.create(name='Feature Group', slug='feature-group')
        self.feature = Feature.objects.create(key='preview-thing', name='Preview Thing')

    def set_global(self, is_enabled):
        self.feature.is_enabled = is_enabled
        self.feature.save()

    def override(self, is_enabled):
        PlaygroupFeature.objects.create(
            playgroup=self.playgroup, feature=self.feature, is_enabled=is_enabled)

    def test_ladders_feature_is_seeded_globally_disabled(self):
        ladders = Feature.objects.get(key=Feature.Keys.LADDERS)
        self.assertFalse(ladders.is_enabled)
        self.assertFalse(self.playgroup.has_feature(Feature.Keys.LADDERS))

    def test_unknown_feature_is_disabled(self):
        self.assertFalse(self.playgroup.has_feature('does-not-exist'))

    def test_global_flag_applies_without_override(self):
        self.assertFalse(self.playgroup.has_feature('preview-thing'))
        self.set_global(True)
        self.assertTrue(self.playgroup.has_feature('preview-thing'))

    def test_override_enables_a_globally_disabled_feature(self):
        self.override(True)
        self.assertTrue(self.playgroup.has_feature('preview-thing'))

    def test_override_disables_a_globally_enabled_feature(self):
        self.set_global(True)
        self.override(False)
        self.assertFalse(self.playgroup.has_feature('preview-thing'))

    def test_override_only_affects_its_playgroup(self):
        self.override(True)
        other_playgroup = Playgroup.objects.create(name='Other', slug='other')
        self.assertFalse(other_playgroup.has_feature('preview-thing'))


@override_settings(STORAGES={
    'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
    'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
})
class LadderFeatureGuardTests(LadderTestBase):
    def setUp(self):
        super().setUp()
        PlaygroupFeature.objects.filter(playgroup=self.playgroup).update(is_enabled=False)
        self.playgroup_url = reverse('pmc-pg-detail', args=[self.playgroup.slug])

    def ladder_url(self, name):
        return reverse(name, args=[self.playgroup.slug, self.ladder.pk])

    def test_pages_redirect_to_the_playgroup_when_disabled(self):
        self.client.force_login(self.organizer.user)
        for url in [
            reverse('pmc-pg-ladders', args=[self.playgroup.slug]),
            reverse('pmc-pg-ladder-new', args=[self.playgroup.slug]),
            self.ladder_url('pmc-pg-ladder-detail'),
            self.ladder_url('pmc-pg-ladder-manage'),
        ]:
            self.assertRedirects(self.client.get(url), self.playgroup_url)

    def test_actions_redirect_without_changing_anything_when_disabled(self):
        newcomer = self.create_member('newcomer')
        self.client.force_login(newcomer.user)
        response = self.client.post(self.ladder_url('pmc-pg-ladder-join'))
        self.assertRedirects(response, self.playgroup_url)
        self.assertIsNone(self.ladder.get_rank_of(newcomer))

    def test_htmx_actions_redirect_when_disabled(self):
        self.client.force_login(self.player(2).user)
        response = self.client.post(
            self.ladder_url('pmc-pg-ladder-leave'), HTTP_HX_REQUEST='true')
        self.assertEqual(response['HX-Redirect'], self.playgroup_url)
        self.assertEqual(self.ladder.get_rank_of(self.player(2)), 2)

    def test_nav_and_playgroup_page_hide_ladders_when_disabled(self):
        self.client.force_login(self.organizer.user)
        response = self.client.get(self.playgroup_url)
        nav_names = [str(link['name']) for link in response.context['nav_links']]
        self.assertNotIn('Play', nav_names)
        self.assertNotIn('ladders', response.context)
        self.assertNotContains(response, 'Add Ladder')
        self.assertNotIn('ladders', response.context['pg_features'])

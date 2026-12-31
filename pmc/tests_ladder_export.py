import csv
import io
import json
from datetime import timedelta

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from pmc.models import LadderChallenge, MatchResult
from pmc.tests import LadderTestBase
from pmc.tests_box_leagues import SIMPLE_STORAGES


class ExportLadderCommandTests(LadderTestBase):
    def export(self):
        output = io.StringIO()
        call_command('export_ladder', str(self.ladder.pk), stdout=output)
        return json.loads(output.getvalue())

    def test_exports_current_standings_in_rank_order(self):
        export = self.export()

        self.assertEqual(export['ladder']['name'], 'Main Ladder')
        self.assertEqual(export['ladder']['settings']['challenge_range'], 3)
        self.assertEqual(
            [entry['member_id'] for entry in export['entries']],
            [player.pk for player in self.players])
        self.assertEqual(
            [entry['position'] for entry in export['entries']],
            [1, 2, 3, 4, 5, 6])

    def test_exports_a_won_challenge_with_the_recorded_climb(self):
        challenge = self.ladder.issue_challenge(self.player(3), self.player(1))
        self.ladder.record_result(challenge, self.player(3), self.player(3).user)

        exported_challenge = self.export()['challenges'][0]

        self.assertEqual(exported_challenge['status'], 'COMPLETED')
        self.assertTrue(exported_challenge['was_issued'])
        self.assertEqual(exported_challenge['challenger_id'], self.player(3).pk)
        self.assertEqual(exported_challenge['defender_id'], self.player(1).pk)
        self.assertEqual(exported_challenge['challenger_rank_before'], 3)
        self.assertEqual(exported_challenge['challenger_rank_after'], 1)
        self.assertEqual(exported_challenge['result']['winner_id'], self.player(3).pk)
        self.assertEqual(exported_challenge['result']['recorded_by_user_id'], self.player(3).user.pk)
        self.assertFalse(exported_challenge['result']['is_forfeit'])

    def test_exports_pending_and_unissued_challenges(self):
        self.ladder.issue_challenge(self.player(2), self.player(1))
        self.ladder.record_played_result(
            self.player(5), self.player(4), self.player(4), self.player(4).user)

        pending_challenge, played_result = self.export()['challenges']

        self.assertEqual(pending_challenge['status'], 'PENDING')
        self.assertIsNone(pending_challenge['result'])
        self.assertIsNone(pending_challenge['resolved_on'])
        self.assertFalse(played_result['was_issued'])
        self.assertIsNone(played_result['challenger_rank_before'])

    def test_keeps_members_who_left_the_ladder_but_appear_in_its_history(self):
        challenge = self.ladder.issue_challenge(self.player(2), self.player(1))
        self.ladder.record_result(challenge, self.player(1), self.player(1).user)
        self.ladder.remove_member(self.player(2))

        export = self.export()

        self.assertNotIn(self.player(2).pk, [entry['member_id'] for entry in export['entries']])
        self.assertIn(self.player(2).pk, [member['id'] for member in export['members']])
        self.assertNotIn(self.organizer.pk, [member['id'] for member in export['members']])

    def test_does_not_resolve_overdue_challenges(self):
        challenge = self.ladder.issue_challenge(self.player(2), self.player(1))
        self.make_overdue(challenge)

        exported_challenge = self.export()['challenges'][0]

        challenge.refresh_from_db()
        self.assertTrue(challenge.is_pending())
        self.assertEqual(exported_challenge['status'], 'PENDING')

    def test_rejects_an_unknown_ladder(self):
        with self.assertRaises(CommandError):
            call_command('export_ladder', '999999', stdout=io.StringIO())


@override_settings(STORAGES=SIMPLE_STORAGES)
class DownloadLadderResultsTests(LadderTestBase):
    def ladder_url(self, name):
        return reverse(name, args=[self.playgroup.slug, self.ladder.pk])

    def download(self, member=None):
        self.client.force_login((member or self.organizer).user)
        return self.client.get(self.ladder_url('pmc-pg-ladder-results-export'))

    def downloaded_rows(self):
        return list(csv.DictReader(io.StringIO(self.download().content.decode())))

    def play_challenge(self, challenger, defender, winner):
        challenge = self.ladder.issue_challenge(challenger, defender)
        self.ladder.record_result(challenge, winner, self.organizer.user)
        challenge.refresh_from_db()
        return challenge

    def allow_immediate_rematches(self):
        self.ladder.rematch_cooldown_days = 0
        self.ladder.save()

    def rank_cells(self, row):
        return [row[column] for column in (
            'winner_rank_before', 'winner_rank_after', 'loser_rank_before', 'loser_rank_after')]

    def as_cell(self, moment):
        return moment.strftime('%Y-%m-%d %H:%M:%S')

    def test_challenger_win_includes_both_players_ranks(self):
        challenge = self.play_challenge(self.player(4), self.player(2), self.player(4))

        row = self.downloaded_rows()[0]

        self.assertEqual((row['winner'], row['loser']), ('player4', 'player2'))
        self.assertEqual((row['challenger'], row['defender']), ('player4', 'player2'))
        self.assertEqual(row['date'], self.as_cell(challenge.resolved_on))
        self.assertEqual(row['challenge_issued'], self.as_cell(challenge.issued_on))
        self.assertEqual(self.rank_cells(row), ['4', '2', '2', '3'])
        self.assertEqual(self.ladder.get_rank_of(self.player(4)), 2)
        self.assertEqual(self.ladder.get_rank_of(self.player(2)), 3)
        self.assertEqual((row['is_forfeit'], row['is_voided']), ('FALSE', 'FALSE'))

    def test_defender_win_leaves_ranks_blank(self):
        self.play_challenge(self.player(2), self.player(1), self.player(1))

        row = self.downloaded_rows()[0]

        self.assertEqual((row['winner'], row['loser']), ('player1', 'player2'))
        self.assertEqual(self.rank_cells(row), ['', '', '', ''])

    def test_forfeit_is_dated_at_the_deadline(self):
        challenge = self.ladder.issue_challenge(self.player(2), self.player(1))
        self.make_overdue(challenge)
        self.ladder.bring_up_to_date()
        challenge.refresh_from_db()

        row = self.downloaded_rows()[0]

        self.assertEqual((row['winner'], row['is_forfeit']), ('player2', 'TRUE'))
        self.assertEqual(row['date'], self.as_cell(challenge.respond_by))

    def test_tie_names_both_players_without_a_winner(self):
        self.allow_ties()
        self.play_challenge(self.player(2), self.player(1), None)

        row = self.downloaded_rows()[0]

        self.assertEqual((row['winner'], row['loser']), ('', ''))
        self.assertEqual((row['challenger'], row['defender']), ('player2', 'player1'))

    def test_voided_result_is_marked_and_keeps_its_original_date(self):
        challenge = self.play_challenge(self.player(2), self.player(1), self.player(2))
        recorded_on = timezone.now() - timedelta(days=3)
        MatchResult.objects.filter(match=challenge.match).update(created_on=recorded_on)
        self.ladder.void_challenge(challenge, self.organizer.user)

        row = self.downloaded_rows()[0]

        self.assertEqual(row['is_voided'], 'TRUE')
        self.assertEqual(row['date'], self.as_cell(recorded_on))

    def test_game_played_without_a_challenge_has_no_issued_date(self):
        self.ladder.record_played_result(
            self.player(5), self.player(4), self.player(4), self.player(4).user)

        row = self.downloaded_rows()[0]

        self.assertEqual(row['winner'], 'player4')
        self.assertEqual(row['challenge_issued'], '')

    def test_includes_every_page_and_skips_unplayed_challenges(self):
        self.allow_immediate_rematches()
        for _ in range(15):
            self.play_challenge(self.player(2), self.player(1), self.player(2))
            self.play_challenge(self.player(1), self.player(2), self.player(1))
        self.ladder.issue_challenge(self.player(4), self.player(3))

        self.assertEqual(LadderChallenge.objects.count(), 31)
        self.assertEqual(len(self.downloaded_rows()), 30)

    def test_query_count_does_not_grow_with_results(self):
        self.allow_immediate_rematches()
        self.play_challenge(self.player(2), self.player(1), self.player(1))
        self.client.force_login(self.organizer.user)
        export_url = self.ladder_url('pmc-pg-ladder-results-export')
        with CaptureQueriesContext(connection) as single_result:
            self.client.get(export_url)
        for _ in range(4):
            self.play_challenge(self.player(2), self.player(1), self.player(1))
        with self.assertNumQueries(len(single_result)):
            self.client.get(export_url)

    def test_usernames_are_exported_unchanged(self):
        user = self.player(2).user
        user.username = '@sum'
        user.save()
        self.play_challenge(self.player(2), self.player(1), self.player(2))

        self.assertEqual(self.downloaded_rows()[0]['winner'], '@sum')

    def test_file_is_named_after_the_ladder(self):
        response = self.download()
        self.assertEqual(response['Content-Type'], 'text/csv')
        self.assertEqual(
            response['Content-Disposition'], 'attachment; filename="main-ladder-results.csv"')

    def test_only_staff_of_this_playgroup_can_download(self):
        self.play_challenge(self.player(2), self.player(1), self.player(2))
        other_playgroup = type(self.playgroup).objects.create(name='Elsewhere', slug='elsewhere')
        outside_organizer = self.create_member('outsider', playgroup=other_playgroup, is_staff=True)
        for member in (self.player(1), outside_organizer):
            self.assertEqual(self.download(member).status_code, 403)
        self.client.logout()
        response = self.client.get(self.ladder_url('pmc-pg-ladder-results-export'))
        self.assertEqual(response.status_code, 302)

    def test_only_staff_see_the_button_and_only_with_results(self):
        export_url = self.ladder_url('pmc-pg-ladder-results-export')
        results_url = self.ladder_url('pmc-pg-ladder-results')
        self.client.force_login(self.organizer.user)
        self.assertNotContains(self.client.get(results_url), export_url)
        self.play_challenge(self.player(2), self.player(1), self.player(2))
        self.assertContains(self.client.get(results_url), export_url)
        self.client.force_login(self.player(1).user)
        self.assertNotContains(self.client.get(results_url), export_url)

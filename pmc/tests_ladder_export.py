import io
import json

from django.core.management import call_command
from django.core.management.base import CommandError

from pmc.tests import LadderTestBase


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

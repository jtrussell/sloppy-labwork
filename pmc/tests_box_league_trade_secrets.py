import uuid
from datetime import date
from unittest import mock

from django.contrib.auth.models import User
from django.contrib.messages import get_messages
from django.core.exceptions import PermissionDenied
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from decks.models import Deck, House, Set
from lineups.models import Lineup, LineupVersion, LineupVersionDeck
from trade_secrets.engine import Seat
from trade_secrets.models import SessionTemplate

from .models import BoxLeagueRuleViolation, BoxLineup, BoxLineupMissing
from .tests_box_leagues import SIMPLE_STORAGES, BoxLeagueTestBase


TRIAD_DECK_COUNT = 3


class BoxLeagueTradeSecretsTestBase(BoxLeagueTestBase):
    def setUp(self):
        super().setUp()
        self.triad = SessionTemplate.objects.get(system_key='triad')

    def require_lineups(self):
        self.league.trade_secrets_template = self.triad
        self.league.is_lineup_required = True
        self.league.save()

    def make_lineup(self, prefix):
        return BoxLineup(
            deck_ids=tuple(
                Deck.objects.create(id=uuid.uuid4(), name=f'{prefix} Deck {number}').id
                for number in range(1, TRIAD_DECK_COUNT + 1)),
            source_version=None,
        )

    def start_session_with(self, trade_secrets_template=None, is_lineup_required=False):
        self.league.plan_next_session()
        return self.league.start_session(
            date(2026, 10, 1), date(2026, 11, 1), trade_secrets_template, is_lineup_required)

    def first_match_of(self, session, member):
        return next(
            box_match
            for summary in session.get_box_summaries()
            for box_match in summary.box_matches
            if box_match.match.involves(member)
        )

    def assignment_of(self, session, member):
        return session.assignments.get(member=member)

    def session_deck_ids(self, session, member):
        return tuple(self.assignment_of(session, member).lineup_decks.values_list('deck_id', flat=True))

    def next_deck_ids(self, member):
        return tuple(self.league.get_roster_entry(member).next_lineup_decks.values_list('deck_id', flat=True))


@override_settings(STORAGES=SIMPLE_STORAGES)
class BoxLeagueTemplateDeletionTests(BoxLeagueTradeSecretsTestBase):
    def setUp(self):
        super().setUp()
        self.owner = User.objects.create_user('template-owner')
        self.template = SessionTemplate.objects.create(
            owner=self.owner, name='League Format', archived_on=timezone.now())

    def test_unused_template_can_be_deleted(self):
        self.assertTrue(self.template.can_delete(self.owner))

    def test_template_chosen_by_a_league_cannot_be_deleted(self):
        self.league.trade_secrets_template = self.template
        self.league.save()
        self.assert_delete_is_refused()

    def test_template_used_by_a_past_league_session_cannot_be_deleted(self):
        self.start_session_with(self.template)
        self.assert_delete_is_refused()

    def assert_delete_is_refused(self):
        self.client.force_login(self.owner)
        response = self.client.post(reverse('trade_secrets:template-delete', args=[self.template.code]))
        self.assertEqual(response.status_code, 403)
        self.assertTrue(SessionTemplate.objects.filter(pk=self.template.pk).exists())
        response = self.client.get(reverse('trade_secrets:template-detail', args=[self.template.code]))
        self.assertContains(response, "can't be deleted because a KeyChain box league uses it")


class BoxLeagueSessionTemplateTests(BoxLeagueTradeSecretsTestBase):
    def test_session_keeps_the_template_it_started_with(self):
        session = self.start_session_with(self.triad)
        self.league.trade_secrets_template = None
        self.league.save()
        session.refresh_from_db()
        self.assertEqual(session.trade_secrets_template, self.triad)

    def test_session_can_start_without_the_league_template(self):
        self.league.trade_secrets_template = self.triad
        self.league.save()
        session = self.start_session_with(None)
        self.assertIsNone(session.trade_secrets_template)

    def test_requiring_decks_needs_a_template(self):
        self.league.plan_next_session()
        with self.assertRaises(BoxLeagueRuleViolation):
            self.league.start_session(date(2026, 10, 1), date(2026, 11, 1), None, True)

    def test_players_open_one_shared_trade_secrets_session(self):
        session = self.start_session_with(self.triad)
        box_match = self.first_match_of(session, self.player(1))
        match = box_match.match
        opened_by_player_one = self.league.open_match_session(box_match, match.player_one.user)
        opened_by_player_two = self.league.open_match_session(box_match, match.player_two.user)
        self.assertEqual(opened_by_player_one, opened_by_player_two)
        self.assertEqual(opened_by_player_one.template, self.triad)
        self.assertEqual(opened_by_player_one.host, match.player_one.user)
        self.assertEqual(opened_by_player_one.guest, match.player_two.user)

    def test_players_outside_the_match_cannot_open_its_session(self):
        session = self.start_session_with(self.triad)
        box_match = self.first_match_of(session, self.player(1))
        outsider = next(player for player in self.players if not box_match.match.involves(player))
        with self.assertRaises(PermissionDenied):
            self.league.open_match_session(box_match, outsider.user)

    def test_session_without_a_template_has_no_trade_secrets_matches(self):
        session = self.start_session_with(None)
        box_match = self.first_match_of(session, self.player(1))
        with self.assertRaises(BoxLeagueRuleViolation):
            self.league.open_match_session(box_match, self.player(1).user)

    def test_winner_comes_from_the_trade_secrets_games(self):
        session = self.start_session_with(self.triad)
        box_match = self.first_match_of(session, self.player(1))
        self.league.open_match_session(box_match, box_match.match.player_one.user)
        box_match.refresh_from_db()
        with mock.patch(
                'pmc.models.trade_secrets_engine.games_won', return_value={Seat.HOST: 1, Seat.GUEST: 2}):
            self.assertEqual(box_match.get_trade_secrets_winner(), box_match.match.player_two)
        self.assertIsNone(box_match.get_trade_secrets_winner())


class BoxLeagueLineupTests(BoxLeagueTradeSecretsTestBase):
    def setUp(self):
        super().setUp()
        self.require_lineups()

    def test_next_lineup_becomes_the_session_lineup_and_starts_empty_again(self):
        lineup = self.make_lineup('One')
        self.league.submit_next_lineup(self.player(1), lineup)
        session = self.start_session_with(self.triad, True)
        self.assertEqual(self.session_deck_ids(session, self.player(1)), lineup.deck_ids)
        self.assertEqual(self.next_deck_ids(self.player(1)), ())
        self.assertEqual(self.session_deck_ids(session, self.player(2)), ())

    def test_next_lineup_is_kept_when_the_session_collects_no_decks(self):
        lineup = self.make_lineup('One')
        self.league.submit_next_lineup(self.player(1), lineup)
        session = self.start_session_with(self.triad, False)
        self.assertEqual(self.session_deck_ids(session, self.player(1)), ())
        self.assertEqual(self.next_deck_ids(self.player(1)), lineup.deck_ids)

    def test_lineup_must_have_the_template_deck_count(self):
        short_lineup = BoxLineup(self.make_lineup('One').deck_ids[:2], None)
        with self.assertRaises(BoxLeagueRuleViolation):
            self.league.submit_next_lineup(self.player(1), short_lineup)

    def test_trade_secrets_match_waits_for_both_lineups(self):
        session = self.start_session_with(self.triad, True)
        box_match = self.first_match_of(session, self.player(1))
        match = box_match.match
        self.league.submit_session_lineup(match.player_one, self.make_lineup('One'))
        with self.assertRaises(BoxLineupMissing) as raised:
            self.league.open_match_session(box_match, match.player_one.user)
        self.assertEqual(raised.exception.members, [match.player_two])

    def test_trade_secrets_match_starts_with_both_lineups_loaded(self):
        session = self.start_session_with(self.triad, True)
        box_match = self.first_match_of(session, self.player(1))
        match = box_match.match
        lineups_by_seat = {Seat.HOST: self.make_lineup('One'), Seat.GUEST: self.make_lineup('Two')}
        self.league.submit_session_lineup(match.player_one, lineups_by_seat[Seat.HOST])
        self.league.submit_session_lineup(match.player_two, lineups_by_seat[Seat.GUEST])
        trade_secrets_session = self.league.open_match_session(box_match, match.player_one.user)
        for seat, lineup in lineups_by_seat.items():
            self.assertEqual(
                set(trade_secrets_session.decks.filter(seat=seat).values_list('deck_id', flat=True)),
                set(lineup.deck_ids))

    def test_session_lineup_locks_once_a_trade_secrets_match_starts(self):
        session = self.start_session_with(self.triad, True)
        box_match = self.first_match_of(session, self.player(1))
        match = box_match.match
        original_lineup = self.make_lineup('One')
        self.league.submit_session_lineup(match.player_one, original_lineup)
        self.league.submit_session_lineup(match.player_two, self.make_lineup('Two'))
        self.league.open_match_session(box_match, match.player_one.user)
        with self.assertRaises(BoxLeagueRuleViolation):
            self.league.submit_session_lineup(match.player_one, self.make_lineup('Changed'))
        self.assertEqual(self.session_deck_ids(session, match.player_one), original_lineup.deck_ids)

    def test_next_lineup_can_change_while_the_session_lineup_is_locked(self):
        session = self.start_session_with(self.triad, True)
        box_match = self.first_match_of(session, self.player(1))
        match = box_match.match
        self.league.submit_session_lineup(match.player_one, self.make_lineup('One'))
        self.league.submit_session_lineup(match.player_two, self.make_lineup('Two'))
        self.league.open_match_session(box_match, match.player_one.user)
        next_lineup = self.make_lineup('Next')
        self.league.submit_next_lineup(match.player_one, next_lineup)
        self.assertEqual(self.next_deck_ids(match.player_one), next_lineup.deck_ids)

    def test_player_placed_mid_session_brings_their_next_lineup(self):
        session = self.start_session_with(self.triad, True)
        newcomer = self.create_member('newcomer')
        lineup = self.make_lineup('Newcomer')
        self.league.join(newcomer, lineup)
        self.league.assign_to_box(newcomer, session.boxes.first())
        self.assertEqual(self.session_deck_ids(session, newcomer), lineup.deck_ids)
        self.assertEqual(self.next_deck_ids(newcomer), ())


@override_settings(STORAGES=SIMPLE_STORAGES)
class BoxLeagueTradeSecretsViewTests(BoxLeagueTradeSecretsTestBase):
    def league_url(self, name, *args):
        return reverse(name, args=[self.playgroup.slug, self.league.pk, *args])

    def message_texts(self, response):
        return [str(message) for message in get_messages(response.wsgi_request)]

    def links_for(self, lineup):
        return '\n'.join(str(deck_id) for deck_id in lineup.deck_ids)

    def submit_decks(self, panel, lineup):
        return self.client.post(
            self.league_url('pmc-pg-box-league-decks'),
            {'panel': panel, 'source': 'links', 'deck_links': self.links_for(lineup)})

    def test_settings_form_saves_the_template_and_deck_options(self):
        self.client.force_login(self.organizer.user)
        response = self.client.post(self.league_url('pmc-pg-box-league-edit'), {
            'name': self.league.name, 'layout': 'linear', 'target_box_size': 3, 'promotion_count': 1,
            'relegation_count': 1, 'session_length_months': 1, 'trade_secrets_template': self.triad.pk,
            'is_lineup_required': 'on', 'are_lineups_visible_to_opponents': 'on',
            'tiers-TOTAL_FORMS': 0, 'tiers-INITIAL_FORMS': 0,
        })
        self.assertEqual(response.status_code, 302)
        self.league.refresh_from_db()
        self.assertEqual(self.league.trade_secrets_template, self.triad)
        self.assertTrue(self.league.is_lineup_required)
        self.assertTrue(self.league.are_lineups_visible_to_opponents)

    def test_settings_form_rejects_required_decks_without_a_template(self):
        self.client.force_login(self.organizer.user)
        response = self.client.post(self.league_url('pmc-pg-box-league-edit'), {
            'name': self.league.name, 'layout': 'linear', 'target_box_size': 3, 'promotion_count': 1,
            'relegation_count': 1, 'session_length_months': 1, 'is_lineup_required': 'on',
            'tiers-TOTAL_FORMS': 0, 'tiers-INITIAL_FORMS': 0,
        })
        self.assertContains(response, 'Choose a Trade Secrets template to require decks.')

    def test_start_form_defaults_to_the_league_template_and_can_override_it(self):
        self.require_lineups()
        self.league.plan_next_session()
        self.client.force_login(self.organizer.user)
        start_page = self.client.get(self.league_url('pmc-pg-box-league-start'))
        self.assertEqual(start_page.context['form'].initial['trade_secrets_template'], self.triad.pk)
        self.assertTrue(start_page.context['form'].initial['is_lineup_required'])

        self.client.post(self.league_url('pmc-pg-box-league-start'), {
            'starts_on': '2026-10-01', 'ends_on': '2026-11-01', 'trade_secrets_template': ''})
        session = self.league.get_active_session()
        self.assertIsNone(session.trade_secrets_template)
        self.assertFalse(session.is_lineup_required)

    def test_player_starts_and_resumes_a_trade_secrets_match(self):
        session = self.start_session_with(self.triad)
        box_match = self.first_match_of(session, self.player(1))
        self.client.force_login(self.player(1).user)
        session_page = self.client.get(self.league_url('pmc-pg-box-league-session', session.number))
        self.assertContains(session_page, 'Start Trade Secrets')

        response = self.client.post(self.league_url('pmc-pg-box-league-match-session', box_match.pk))
        box_match.refresh_from_db()
        self.assertEqual(
            response['Location'],
            'http://testserver' + reverse(
                'trade_secrets:session-detail', args=[box_match.trade_secrets_session.code]))
        session_page = self.client.get(self.league_url('pmc-pg-box-league-session', session.number))
        self.assertContains(session_page, 'Resume Trade Secrets')

    def test_other_players_cannot_start_a_trade_secrets_match(self):
        session = self.start_session_with(self.triad)
        box_match = self.first_match_of(session, self.player(1))
        outsider = next(player for player in self.players if not box_match.match.involves(player))
        self.client.force_login(outsider.user)
        response = self.client.post(self.league_url('pmc-pg-box-league-match-session', box_match.pk))
        self.assertEqual(response.status_code, 403)

    def test_session_without_a_template_offers_no_trade_secrets(self):
        session = self.start_session_with(None)
        self.client.force_login(self.player(1).user)
        session_page = self.client.get(self.league_url('pmc-pg-box-league-session', session.number))
        self.assertNotContains(session_page, 'Trade Secrets')

    def test_result_page_is_filled_in_from_the_trade_secrets_session(self):
        session = self.start_session_with(self.triad)
        box_match = self.first_match_of(session, self.player(1))
        match = box_match.match
        self.league.open_match_session(box_match, match.player_one.user)
        self.client.force_login(match.player_one.user)
        with mock.patch(
                'pmc.models.trade_secrets_engine.games_won', return_value={Seat.HOST: 0, Seat.GUEST: 1}):
            result_page = self.client.get(self.league_url('pmc-pg-box-league-match-result', box_match.pk))
        self.assertEqual(result_page.context['form'].initial, {'outcome': 'player_two'})
        self.assertContains(result_page, 'Filled in from the Trade Secrets session')

    def test_trade_secrets_page_links_back_to_the_league(self):
        session = self.start_session_with(self.triad)
        box_match = self.first_match_of(session, self.player(1))
        match = box_match.match
        trade_secrets_session = self.league.open_match_session(box_match, match.player_one.user)
        self.client.force_login(match.player_one.user)
        trade_secrets_page = self.client.get(
            reverse('trade_secrets:session-detail', args=[trade_secrets_session.code]))
        self.assertContains(trade_secrets_page, self.league.name)
        self.assertContains(trade_secrets_page, self.league_url('pmc-pg-box-league-match-result', box_match.pk))

    def test_joining_a_league_that_requires_decks_goes_through_deck_submission(self):
        self.require_lineups()
        newcomer = self.create_member('newcomer')
        self.client.force_login(newcomer.user)
        league_page = self.client.get(self.league_url('pmc-pg-box-league-detail'))
        self.assertContains(league_page, self.league_url('pmc-pg-box-league-decks'))

        join_response = self.client.post(self.league_url('pmc-pg-box-league-join'))
        self.assertRedirects(join_response, self.league_url('pmc-pg-box-league-decks'))
        self.assertFalse(self.league.is_on_roster(newcomer))

        lineup = self.make_lineup('Newcomer')
        self.submit_decks('join', lineup)
        self.assertTrue(self.league.is_on_roster(newcomer))
        self.assertEqual(self.next_deck_ids(newcomer), lineup.deck_ids)

    def test_joining_with_the_wrong_number_of_decks_is_rejected(self):
        self.require_lineups()
        newcomer = self.create_member('newcomer')
        self.client.force_login(newcomer.user)
        short_lineup = BoxLineup(self.make_lineup('Newcomer').deck_ids[:2], None)
        response = self.submit_decks('join', short_lineup)
        self.assertContains(response, 'exactly 3 decks')
        self.assertFalse(self.league.is_on_roster(newcomer))

    def test_player_manages_current_and_next_decks(self):
        self.require_lineups()
        session = self.start_session_with(self.triad, True)
        self.client.force_login(self.player(1).user)
        decks_page = self.client.get(self.league_url('pmc-pg-box-league-decks'))
        self.assertContains(decks_page, f'Session {session.number}')
        self.assertContains(decks_page, 'Next Session')

        current_lineup = self.make_lineup('Current')
        next_lineup = self.make_lineup('Next')
        self.submit_decks('current', current_lineup)
        self.submit_decks('next', next_lineup)
        self.assertEqual(self.session_deck_ids(session, self.player(1)), current_lineup.deck_ids)
        self.assertEqual(self.next_deck_ids(self.player(1)), next_lineup.deck_ids)

        decks_page = self.client.get(self.league_url('pmc-pg-box-league-decks'))
        self.assertContains(decks_page, 'Current Deck 1')
        self.assertContains(decks_page, 'Next Deck 1')

    def make_saved_lineup_version(self, owner, lineup_name, version_name, deck_ids):
        lineup = Lineup.objects.filter(owner=owner, name=lineup_name).first() or Lineup.objects.create(
            owner=owner, name=lineup_name)
        version = LineupVersion.objects.create(
            lineup=lineup, name=version_name, sort_order=lineup.versions.count())
        LineupVersionDeck.objects.bulk_create([
            LineupVersionDeck(version=version, deck_id=deck_id, sort_order=position)
            for position, deck_id in enumerate(deck_ids)
        ])
        return version

    def submit_saved_version(self, panel, version):
        return self.client.post(self.league_url('pmc-pg-box-league-decks'), {
            'panel': panel, 'source': 'lineup', 'lineup': version.lineup_id, 'version': version.pk})

    def test_player_submits_an_older_version_of_a_saved_lineup(self):
        self.require_lineups()
        player = self.player(1)
        older_decks = self.make_lineup('Older')
        older_version = self.make_saved_lineup_version(player.user, 'Triad', 'First draft', older_decks.deck_ids)
        self.make_saved_lineup_version(player.user, 'Triad', 'Second draft', self.make_lineup('Newer').deck_ids)
        self.client.force_login(player.user)

        decks_page = self.client.get(self.league_url('pmc-pg-box-league-decks'))
        self.assertContains(decks_page, 'First draft')
        self.assertContains(decks_page, 'Second draft (latest)')

        with mock.patch('trade_secrets.forms.ensure_decks_hydrated', return_value=[]):
            self.submit_saved_version('next', older_version)
        self.assertEqual(self.next_deck_ids(player), older_decks.deck_ids)
        self.assertEqual(
            self.league.get_roster_entry(player).next_lineup_decks.first().source_version, older_version)

    def test_player_cannot_submit_another_players_saved_lineup(self):
        self.require_lineups()
        other_version = self.make_saved_lineup_version(
            self.player(2).user, 'Theirs', 'Only', self.make_lineup('Theirs').deck_ids)
        self.client.force_login(self.player(1).user)
        self.submit_saved_version('next', other_version)
        self.assertEqual(self.next_deck_ids(self.player(1)), ())

    def test_version_choices_flag_versions_with_the_wrong_deck_count(self):
        player = self.player(1)
        short_version = self.make_saved_lineup_version(
            player.user, 'Triad', 'Too short', self.make_lineup('Short').deck_ids[:2])
        self.client.force_login(player.user)
        response = self.client.get(
            reverse('pmc-saved-lineup-versions'), {'lineup': short_version.lineup_id, 'count': TRIAD_DECK_COUNT})
        self.assertContains(response, 'Too short (latest) · 2 decks (needs 3)')
        self.assertContains(response, 'disabled')

    def test_version_choices_and_preview_are_limited_to_the_owner(self):
        other_version = self.make_saved_lineup_version(
            self.player(2).user, 'Theirs', 'Only', self.make_lineup('Theirs').deck_ids)
        self.client.force_login(self.player(1).user)
        versions = self.client.get(
            reverse('pmc-saved-lineup-versions'), {'lineup': other_version.lineup_id, 'count': TRIAD_DECK_COUNT})
        self.assertContains(versions, 'No versions yet')
        preview = self.client.get(reverse('pmc-saved-lineup-preview'), {'version': other_version.pk})
        self.assertNotContains(preview, 'Theirs Deck 1')

        self.client.force_login(self.player(2).user)
        preview = self.client.get(reverse('pmc-saved-lineup-preview'), {'version': other_version.pk})
        self.assertContains(preview, 'Theirs Deck 1')

    def test_decks_page_shows_each_decks_set_and_houses(self):
        self.require_lineups()
        lineup = self.make_lineup('Detailed')
        houses = [
            House.objects.create(name=name, src=f'https://example.com/{name}.png')
            for name in ('Brobnar', 'Logos', 'Untamed')]
        deck_set = Set.objects.create(
            id=341, name='Call of the Archons', short_name='CotA', src='https://example.com/cota.png')
        Deck.objects.filter(id__in=lineup.deck_ids).update(
            set=deck_set, house_1=houses[0], house_2=houses[1], house_3=houses[2])
        self.league.submit_next_lineup(self.player(1), lineup)
        self.client.force_login(self.player(1).user)
        decks_page = self.client.get(self.league_url('pmc-pg-box-league-decks'))
        self.assertContains(decks_page, 'CotA', count=TRIAD_DECK_COUNT)
        self.assertContains(decks_page, 'alt="Brobnar"', count=TRIAD_DECK_COUNT)
        self.assertContains(decks_page, 'alt="Untamed"', count=TRIAD_DECK_COUNT)

    def test_starting_a_match_without_decks_sends_the_player_to_submit_them(self):
        self.require_lineups()
        session = self.start_session_with(self.triad, True)
        box_match = self.first_match_of(session, self.player(1))
        match = box_match.match
        self.client.force_login(match.player_one.user)
        response = self.client.post(self.league_url('pmc-pg-box-league-match-session', box_match.pk))
        self.assertRedirects(response, self.league_url('pmc-pg-box-league-decks'))

        self.league.submit_session_lineup(match.player_one, self.make_lineup('One'))
        response = self.client.post(self.league_url('pmc-pg-box-league-match-session', box_match.pk))
        self.assertIn(f'Waiting on decks from {match.player_two}.', self.message_texts(response))
        box_match.refresh_from_db()
        self.assertIsNone(box_match.trade_secrets_session)

    def test_locked_session_decks_cannot_be_changed_from_the_page(self):
        self.require_lineups()
        session = self.start_session_with(self.triad, True)
        box_match = self.first_match_of(session, self.player(1))
        match = box_match.match
        original_lineup = self.make_lineup('One')
        self.league.submit_session_lineup(match.player_one, original_lineup)
        self.league.submit_session_lineup(match.player_two, self.make_lineup('Two'))
        self.league.open_match_session(box_match, match.player_one.user)
        self.client.force_login(match.player_one.user)
        response = self.submit_decks('current', self.make_lineup('Changed'))
        self.assertIn('Those decks can no longer be changed.', self.message_texts(response))
        self.assertEqual(self.session_deck_ids(session, match.player_one), original_lineup.deck_ids)
        self.assertContains(self.client.get(self.league_url('pmc-pg-box-league-decks')), 'Locked')

    def test_opponents_see_decks_only_when_the_league_shows_them(self):
        self.require_lineups()
        session = self.start_session_with(self.triad, True)
        box_match = self.first_match_of(session, self.player(1))
        match = box_match.match
        self.league.submit_session_lineup(match.player_two, self.make_lineup('Rival'))
        self.client.force_login(match.player_one.user)
        result_url = self.league_url('pmc-pg-box-league-match-result', box_match.pk)
        self.assertNotContains(self.client.get(result_url), 'Rival Deck 1')

        self.league.are_lineups_visible_to_opponents = True
        self.league.save()
        self.assertContains(self.client.get(result_url), 'Rival Deck 1')

    def test_organizers_see_who_has_submitted_decks(self):
        self.require_lineups()
        self.league.submit_next_lineup(self.player(1), self.make_lineup('One'))
        self.league.plan_next_session()
        self.client.force_login(self.organizer.user)
        proposal_page = self.client.get(self.league_url('pmc-pg-box-league-proposal'), follow=True)
        self.assertContains(proposal_page, '1 of 9 have submitted decks for this session.')
        manage_page = self.client.get(self.league_url('pmc-pg-box-league-manage'))
        self.assertContains(manage_page, 'Next: submitted', count=1)
        self.assertContains(manage_page, 'Next: not yet', count=8)
        self.assertNotContains(manage_page, 'One Deck 1')

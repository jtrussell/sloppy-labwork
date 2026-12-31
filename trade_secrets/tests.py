import importlib
import re
import uuid
from unittest.mock import patch

from django.apps import apps as django_apps
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.db.models import RestrictedError
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse, reverse_lazy

from decks.models import Deck
from lineups.models import Lineup, LineupVersion, LineupVersionDeck

from . import engine
from .engine import GameType, Phase, Seat, StepSpec
from .exports import SessionExporter
from .models import (
    PlayResult, PreloadedLineup, Session, SessionTemplate, StepSubmission, TemplateFavorite,
)
from .session_view import build_session_view


FAST_PASSWORD_HASHERS = ['django.contrib.auth.hashers.MD5PasswordHasher']
SIMPLE_STORAGES = {
    'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
    'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
}

HOST = Seat.HOST
GUEST = Seat.GUEST


def make_template_specs(*descriptions):
    specs = []
    for order, description in enumerate(descriptions):
        action, _, setting = description.partition(':')
        if action == 'play':
            specs.append(StepSpec(order, action, 1, setting or 'ineligible'))
        else:
            specs.append(StepSpec(order, action, int(setting or 1)))
    return specs


class TradeSecretsTestMixin:
    def make_user(self, username):
        return User.objects.create_user(username=username, password='password')

    def make_decks(self, count, prefix):
        return [
            Deck.objects.create(id=uuid.uuid4(), name=f'{prefix} Deck {number}')
            for number in range(1, count + 1)
        ]

    def make_template(self, owner, *descriptions, name='Custom'):
        return SessionTemplate.create_with_steps(owner, name, '', make_template_specs(*descriptions))

    def make_unvalidated_template(self, owner, *descriptions):
        template = SessionTemplate.objects.create(owner=owner, name='Unvalidated')
        for spec in make_template_specs(*descriptions):
            template.steps.create(
                order=spec.order, action=spec.action, quantity=spec.quantity,
                played_deck_rule=spec.played_deck_rule)
        return template

    def system_template(self, key):
        return SessionTemplate.objects.get(system_key=key)

    def start_session(self, template, host, guest=None):
        session = Session.objects.create(template=template, host=host)
        if guest:
            session.join(guest)
        return session

    def submit_both(self, session, host_decks, guest_decks):
        session.submit_decks(HOST, session.host, [deck.id for deck in host_decks])
        session.submit_decks(GUEST, session.guest, [deck.id for deck in guest_decks])

    def session_deck_id(self, session, deck):
        return session.decks.get(deck=deck).id

    def pick(self, session, seat, *decks):
        session.submit_picks(
            seat, session.user_for(seat), session.revealed_step_count,
            [self.session_deck_id(session, deck) for deck in decks])


@override_settings(STORAGES=SIMPLE_STORAGES, PASSWORD_HASHERS=FAST_PASSWORD_HASHERS)
class SeededTemplateTests(TestCase):
    def test_exactly_the_three_system_templates_are_seeded(self):
        self.assertCountEqual(
            SessionTemplate.objects.filter(owner__isnull=True).values_list('system_key', flat=True),
            ['triad', 'triad-bo1', 'hexad', 'exchange'])

    def test_seeded_templates_are_valid(self):
        for template in SessionTemplate.objects.filter(owner__isnull=True):
            self.assertEqual(engine.validate_template_steps(template.step_specs), [], template.name)

    def test_seeded_step_definitions(self):
        def summary(key):
            return [(spec.action, spec.quantity, spec.played_deck_rule)
                    for spec in SessionTemplate.objects.get(system_key=key).step_specs]

        self.assertEqual(summary('triad'), [
            ('submit', 3, 'ineligible'), ('ban', 1, 'ineligible'),
            ('play', 1, 'losing_only'), ('play', 1, 'losing_only'), ('play', 1, 'losing_only')])
        self.assertEqual(summary('exchange'), [
            ('submit', 2, 'ineligible'), ('steal', 1, 'ineligible'), ('play', 1, 'losing_only'),
            ('play', 1, 'losing_only'), ('play', 1, 'ineligible')])
        self.assertEqual(summary('triad-bo1'), [
            ('submit', 3, 'ineligible'), ('ban', 1, 'ineligible'), ('play', 1, 'ineligible')])
        self.assertEqual(summary('hexad'), [
            ('submit', 6, 'ineligible'), ('ban', 1, 'ineligible'), ('safe', 1, 'ineligible'),
            ('ban', 1, 'ineligible'), ('play', 1, 'ineligible'), ('play', 1, 'ineligible'),
            ('play', 1, 'ineligible')])


@override_settings(STORAGES=SIMPLE_STORAGES, PASSWORD_HASHERS=FAST_PASSWORD_HASHERS)
class TemplateModelTests(TradeSecretsTestMixin, TestCase):
    def setUp(self):
        self.alice = self.make_user('alice')
        self.bob = self.make_user('bob')

    def test_codes_are_generated(self):
        template = self.make_template(self.alice, 'submit:3', 'play')
        session = Session.objects.create(template=template, host=self.alice)
        self.assertTrue(template.code.startswith('tst_'))
        self.assertRegex(session.code, r'^ts_[A-Z0-9]{6}$')

    def test_usable_by_returns_system_and_own_unarchived_templates(self):
        own = self.make_template(self.alice, 'submit:3', 'play', name='Mine')
        self.make_template(self.bob, 'submit:3', 'play', name='Theirs')
        archived = self.make_template(self.alice, 'submit:3', 'play', name='Old')
        archived.archive()
        usable = SessionTemplate.usable_by(self.alice)
        self.assertIn(own, usable)
        self.assertNotIn(archived, usable)
        self.assertEqual(usable.filter(owner=self.bob).count(), 0)
        self.assertEqual(usable.filter(owner__isnull=True).count(), 4)

    def test_template_requires_owner_or_system_key(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            SessionTemplate.objects.create(name='Orphan')

    def test_delete_requires_archived_and_unused(self):
        template = self.make_template(self.alice, 'submit:3', 'play')
        self.assertFalse(template.can_delete(self.alice))
        template.archive()
        self.assertTrue(template.can_delete(self.alice))
        self.assertFalse(template.can_delete(self.bob))
        template.unarchive()
        self.start_session(template, self.alice)
        template.archive()
        self.assertFalse(template.can_delete(self.alice))
        with self.assertRaises(RestrictedError):
            template.delete()

    def test_archived_template_cannot_start_sessions(self):
        template = self.make_template(self.alice, 'submit:3', 'play')
        self.assertTrue(template.can_start_session(self.alice))
        template.archive()
        self.assertFalse(template.can_start_session(self.alice))

    def test_system_templates_cannot_be_managed(self):
        triad = self.system_template('triad')
        self.assertFalse(triad.can_manage(self.alice))
        self.assertTrue(triad.can_start_session(self.alice))

    def test_guest_cannot_be_host(self):
        session = self.start_session(self.system_template('triad'), self.alice)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Session.objects.filter(pk=session.pk).update(guest=self.alice)


@override_settings(STORAGES=SIMPLE_STORAGES, PASSWORD_HASHERS=FAST_PASSWORD_HASHERS)
class SessionFlowTests(TradeSecretsTestMixin, TestCase):
    def setUp(self):
        self.alice = self.make_user('alice')
        self.bob = self.make_user('bob')
        self.carol = self.make_user('carol')
        self.alice_decks = self.make_decks(6, 'Alice')
        self.bob_decks = self.make_decks(6, 'Bob')

    def phase(self, session):
        return engine.phase(session.build_engine_state(), session.has_guest)

    def test_join_fills_seat_once(self):
        session = self.start_session(self.system_template('triad'), self.alice)
        with self.assertRaises(ValidationError):
            session.join(self.alice)
        session.join(self.bob)
        self.assertEqual(session.guest, self.bob)
        with self.assertRaises(ValidationError):
            session.join(self.carol)
        self.assertEqual(Session.objects.get(pk=session.pk).guest, self.bob)

    def test_every_write_bumps_version(self):
        session = self.start_session(self.system_template('triad'), self.alice)
        starting_version = session.version
        session.join(self.bob)
        self.assertEqual(session.version, starting_version + 1)

    def test_host_can_submit_before_guest_joins_and_reveal_waits_for_both(self):
        session = self.start_session(self.system_template('triad'), self.alice)
        session.submit_decks(HOST, self.alice, [deck.id for deck in self.alice_decks[:3]])
        self.assertEqual(session.revealed_step_count, 0)
        session.join(self.bob)
        self.assertEqual(session.revealed_step_count, 0)
        session.submit_decks(GUEST, self.bob, [deck.id for deck in self.bob_decks[:3]])
        self.assertEqual(session.revealed_step_count, 1)
        self.assertEqual(self.phase(session), Phase.SELECTING)

    def test_resubmitting_decks_replaces_pool_until_reveal(self):
        session = self.start_session(self.system_template('triad'), self.alice, self.bob)
        session.submit_decks(HOST, self.alice, [deck.id for deck in self.alice_decks[:3]])
        session.submit_decks(HOST, self.alice, [deck.id for deck in self.alice_decks[3:6]])
        self.assertCountEqual(
            session.decks.filter(seat=HOST).values_list('deck_id', flat=True),
            [deck.id for deck in self.alice_decks[3:6]])
        session.submit_decks(GUEST, self.bob, [deck.id for deck in self.bob_decks[:3]])
        with self.assertRaises(ValidationError):
            session.submit_decks(HOST, self.alice, [deck.id for deck in self.alice_decks[:3]])

    def test_wrong_deck_count_is_rejected(self):
        session = self.start_session(self.system_template('triad'), self.alice, self.bob)
        with self.assertRaises(ValidationError):
            session.submit_decks(HOST, self.alice, [deck.id for deck in self.alice_decks[:2]])
        self.assertFalse(session.decks.exists())

    def test_pick_can_change_until_both_submit(self):
        session = self.start_session(self.system_template('triad'), self.alice, self.bob)
        self.submit_both(session, self.alice_decks[:3], self.bob_decks[:3])
        self.pick(session, HOST, self.bob_decks[0])
        self.pick(session, HOST, self.bob_decks[1])
        self.assertEqual(session.revealed_step_count, 1)
        self.pick(session, GUEST, self.alice_decks[2])
        self.assertEqual(session.revealed_step_count, 2)
        state = session.build_engine_state()
        self.assertTrue(state.decks[self.session_deck_id(session, self.bob_decks[1])].is_banned)
        self.assertFalse(state.decks[self.session_deck_id(session, self.bob_decks[0])].is_banned)

    def test_stale_step_order_is_rejected(self):
        session = self.start_session(self.system_template('triad'), self.alice, self.bob)
        self.submit_both(session, self.alice_decks[:3], self.bob_decks[:3])
        self.pick(session, HOST, self.bob_decks[0])
        self.pick(session, GUEST, self.alice_decks[0])
        with self.assertRaises(ValidationError):
            session.submit_picks(HOST, self.alice, 1, [self.session_deck_id(session, self.bob_decks[1])])

    def test_illegal_pick_is_rejected_and_nothing_written(self):
        session = self.start_session(self.system_template('triad'), self.alice, self.bob)
        self.submit_both(session, self.alice_decks[:3], self.bob_decks[:3])
        with self.assertRaises(ValidationError):
            self.pick(session, HOST, self.alice_decks[0])
        self.assertFalse(StepSubmission.objects.filter(session=session, step__order=1).exists())

    def test_pending_picks_do_not_affect_state(self):
        session = self.start_session(self.system_template('triad'), self.alice, self.bob)
        self.submit_both(session, self.alice_decks[:3], self.bob_decks[:3])
        self.pick(session, HOST, self.bob_decks[0])
        state = session.build_engine_state()
        self.assertFalse(any(deck.is_banned for deck in state.decks.values()))

    def test_triad_two_nothing_concludes(self):
        session = self.start_session(self.system_template('triad'), self.alice, self.bob)
        self.submit_both(session, self.alice_decks[:3], self.bob_decks[:3])
        self.pick(session, HOST, self.bob_decks[2])
        self.pick(session, GUEST, self.alice_decks[2])
        self.pick(session, HOST, self.alice_decks[0])
        self.pick(session, GUEST, self.bob_decks[0])
        self.assertEqual(self.phase(session), Phase.AWAITING_RESULT)
        with self.assertRaises(ValidationError):
            self.pick(session, HOST, self.alice_decks[1])
        session.record_result(self.bob, 2, HOST, 3, 1)
        self.assertEqual(self.phase(session), Phase.SELECTING)
        self.pick(session, HOST, self.alice_decks[1])
        self.pick(session, GUEST, self.bob_decks[0])
        session.record_result(self.alice, 3, HOST, 3, 2)
        self.assertEqual(self.phase(session), Phase.CONCLUDED)

    def test_triad_bo1_completes_after_one_game(self):
        session = self.start_session(self.system_template('triad-bo1'), self.alice, self.bob)
        self.submit_both(session, self.alice_decks[:3], self.bob_decks[:3])
        self.pick(session, HOST, self.bob_decks[0])
        self.pick(session, GUEST, self.alice_decks[0])
        self.pick(session, HOST, self.alice_decks[1])
        self.pick(session, GUEST, self.bob_decks[1])
        self.assertEqual(self.phase(session), Phase.COMPLETE)

    def test_hexad_full_flow(self):
        session = self.start_session(self.system_template('hexad'), self.alice, self.bob)
        self.submit_both(session, self.alice_decks, self.bob_decks)
        self.pick(session, HOST, self.bob_decks[0])
        self.pick(session, GUEST, self.alice_decks[0])
        self.pick(session, HOST, self.alice_decks[1])
        self.pick(session, GUEST, self.bob_decks[1])
        with self.assertRaises(ValidationError):
            self.pick(session, GUEST, self.alice_decks[1])
        self.pick(session, HOST, self.bob_decks[2])
        self.pick(session, GUEST, self.alice_decks[2])
        for host_deck, guest_deck in zip(self.alice_decks[3:6], self.bob_decks[3:6]):
            self.pick(session, HOST, host_deck)
            self.pick(session, GUEST, guest_deck)
        self.assertEqual(self.phase(session), Phase.COMPLETE)
        self.assertEqual(session.revealed_step_count, 7)

    def test_custom_steal_template_full_flow(self):
        template = self.make_template(
            self.alice, 'submit:4', 'ban:1', 'safe:1', 'steal:1', 'play', 'play', 'play', name='Tetrad')
        session = self.start_session(template, self.alice, self.bob)
        self.submit_both(session, self.alice_decks[:4], self.bob_decks[:4])
        self.pick(session, HOST, self.bob_decks[0])
        self.pick(session, GUEST, self.alice_decks[0])
        self.pick(session, HOST, self.alice_decks[1])
        self.pick(session, GUEST, self.bob_decks[1])
        self.pick(session, HOST, self.bob_decks[2])
        self.pick(session, GUEST, self.alice_decks[2])
        state = session.build_engine_state()
        self.assertEqual(state.decks[self.session_deck_id(session, self.bob_decks[2])].holder_seat, HOST)
        self.assertEqual(state.decks[self.session_deck_id(session, self.alice_decks[2])].holder_seat, GUEST)
        self.pick(session, HOST, self.bob_decks[2])
        self.pick(session, GUEST, self.alice_decks[2])
        self.pick(session, HOST, self.alice_decks[1])
        self.pick(session, GUEST, self.bob_decks[1])
        self.assertEqual(self.phase(session), Phase.COMPLETE)

    def test_step_nobody_can_act_on_auto_reveals(self):
        template = self.make_unvalidated_template(
            self.alice, 'submit:2', 'play:losing_only', 'play:losing_only', 'safe:1', 'ban:1')
        session = self.start_session(template, self.alice, self.bob)
        self.submit_both(session, self.alice_decks[:2], self.bob_decks[:2])
        self.pick(session, HOST, self.alice_decks[0])
        self.pick(session, GUEST, self.bob_decks[0])
        session.record_result(self.alice, 1, HOST)
        self.pick(session, GUEST, self.bob_decks[0])
        session.record_result(self.alice, 2, GUEST)
        self.assertEqual(session.revealed_step_count, 5)
        self.assertEqual(self.phase(session), Phase.COMPLETE)

    def test_seat_with_nothing_to_pick_is_not_waited_for(self):
        template = self.make_unvalidated_template(
            self.alice, 'submit:2', 'play:losing_only', 'safe:1', 'ban:1', 'play:eligible')
        session = self.start_session(template, self.alice, self.bob)
        self.submit_both(session, self.alice_decks[:2], self.bob_decks[:2])
        self.pick(session, HOST, self.alice_decks[0])
        self.pick(session, GUEST, self.bob_decks[0])
        session.record_result(self.alice, 1, HOST)
        self.assertEqual(session.revealed_step_count, 2)
        self.pick(session, GUEST, self.bob_decks[0])
        self.assertEqual(session.revealed_step_count, 5)


@override_settings(STORAGES=SIMPLE_STORAGES, PASSWORD_HASHERS=FAST_PASSWORD_HASHERS)
class ResultTests(TradeSecretsTestMixin, TestCase):
    def setUp(self):
        self.alice = self.make_user('alice')
        self.bob = self.make_user('bob')
        self.alice_decks = self.make_decks(3, 'Alice')
        self.bob_decks = self.make_decks(3, 'Bob')
        self.session = self.start_session(self.system_template('triad'), self.alice, self.bob)
        self.submit_both(self.session, self.alice_decks, self.bob_decks)
        self.pick(self.session, HOST, self.bob_decks[2])
        self.pick(self.session, GUEST, self.alice_decks[2])

    def play_game(self, host_deck, guest_deck):
        self.pick(self.session, HOST, host_deck)
        self.pick(self.session, GUEST, guest_deck)

    def test_unrevealed_game_cannot_have_result(self):
        with self.assertRaises(ValidationError):
            self.session.record_result(self.alice, 2, HOST)

    def test_non_play_step_cannot_have_result(self):
        with self.assertRaises(ValidationError):
            self.session.record_result(self.alice, 1, HOST)

    def test_either_player_can_edit_result(self):
        self.play_game(self.alice_decks[0], self.bob_decks[0])
        self.session.record_result(self.alice, 2, HOST, 3, 1)
        self.session.record_result(self.bob, 2, GUEST, 3, 2)
        result = PlayResult.objects.get(session=self.session)
        self.assertEqual(
            (result.winner_seat, result.host_score, result.guest_score, result.updated_by), (GUEST, 3, 2, self.bob))

    def test_earlier_result_locks_once_later_result_recorded(self):
        self.play_game(self.alice_decks[0], self.bob_decks[0])
        self.session.record_result(self.alice, 2, HOST)
        self.play_game(self.alice_decks[1], self.bob_decks[0])
        self.session.record_result(self.alice, 3, GUEST)
        with self.assertRaises(ValidationError):
            self.session.record_result(self.alice, 2, GUEST)
        with self.assertRaises(ValidationError):
            self.session.reset_result(2)

    def test_reset_unwinds_results_one_at_a_time(self):
        self.play_game(self.alice_decks[0], self.bob_decks[0])
        self.session.record_result(self.alice, 2, HOST)
        self.play_game(self.alice_decks[1], self.bob_decks[0])
        self.session.record_result(self.alice, 3, GUEST)
        self.session.reset_result(3)
        self.assertTrue(self.session.can_reset_result(2))
        self.session.reset_result(2)
        self.assertFalse(self.session.results.exists())

    def test_reset_of_blocking_result_blocks_progress_again(self):
        self.play_game(self.alice_decks[0], self.bob_decks[0])
        self.session.record_result(self.alice, 2, HOST)
        self.session.reset_result(2)
        self.assertEqual(
            engine.phase(self.session.build_engine_state(), True), Phase.AWAITING_RESULT)

    def test_result_edit_keeps_locked_pick_that_is_still_legal(self):
        template = self.make_template(self.alice, 'submit:3', 'play:losing_only', 'play:losing_only')
        session = self.start_session(template, self.alice, self.bob)
        self.submit_both(session, self.alice_decks, self.bob_decks)
        self.pick(session, HOST, self.alice_decks[0])
        self.pick(session, GUEST, self.bob_decks[0])
        session.record_result(self.alice, 1, GUEST)
        self.pick(session, GUEST, self.bob_decks[1])
        session.record_result(self.alice, 1, HOST)
        self.assertIsNotNone(session.pending_submission_for(GUEST))
        self.pick(session, HOST, self.alice_decks[1])
        self.assertEqual(session.revealed_step_count, 3)

    def test_result_edit_clears_pick_of_deck_that_became_ineligible(self):
        template = self.make_template(self.alice, 'submit:3', 'play:losing_only', 'play:losing_only')
        session = self.start_session(template, self.alice, self.bob)
        self.submit_both(session, self.alice_decks, self.bob_decks)
        self.pick(session, HOST, self.alice_decks[0])
        self.pick(session, GUEST, self.bob_decks[0])
        session.record_result(self.alice, 1, GUEST)
        self.pick(session, HOST, self.alice_decks[0])
        session.record_result(self.bob, 1, HOST)
        self.assertIsNone(session.pending_submission_for(HOST))
        self.assertEqual(session.revealed_step_count, 2)


@override_settings(STORAGES=SIMPLE_STORAGES, PASSWORD_HASHERS=FAST_PASSWORD_HASHERS)
class HomeViewTests(TestCase):
    def test_home_lists_system_formats(self):
        response = self.client.get(reverse('trade_secrets:home'))
        self.assertContains(response, 'Triad Bo1')
        self.assertContains(response, 'Hexad')

    def test_gizmo_list_links_to_trade_secrets(self):
        response = self.client.get(reverse('redacted-list'))
        self.assertContains(response, reverse('trade_secrets:home'))


@override_settings(STORAGES=SIMPLE_STORAGES, PASSWORD_HASHERS=FAST_PASSWORD_HASHERS)
class ReviewRegressionModelTests(TradeSecretsTestMixin, TestCase):
    def setUp(self):
        self.alice = self.make_user('alice')
        self.bob = self.make_user('bob')
        self.alice_decks = self.make_decks(6, 'Alice')
        self.bob_decks = self.make_decks(6, 'Bob')

    def start_triad(self):
        session = self.start_session(self.system_template('triad'), self.alice, self.bob)
        self.submit_both(session, self.alice_decks[:3], self.bob_decks[:3])
        self.pick(session, HOST, self.bob_decks[2])
        self.pick(session, GUEST, self.alice_decks[2])
        return session

    def start_hexad_through_two_games(self):
        session = self.start_session(self.system_template('hexad'), self.alice, self.bob)
        self.submit_both(session, self.alice_decks, self.bob_decks)
        for host_deck, guest_deck in [
                (self.bob_decks[0], self.alice_decks[0]),
                (self.alice_decks[1], self.bob_decks[1]),
                (self.bob_decks[2], self.alice_decks[2]),
                (self.alice_decks[3], self.bob_decks[3]),
                (self.alice_decks[4], self.bob_decks[4])]:
            self.pick(session, HOST, host_deck)
            self.pick(session, GUEST, guest_deck)
        return session

    def phase(self, session):
        return engine.phase(session.build_engine_state(), session.has_guest)

    def test_missing_earlier_result_can_be_recorded_after_a_later_one(self):
        session = self.start_hexad_through_two_games()
        session.record_result(self.alice, 5, GUEST)
        session.record_result(self.alice, 4, HOST)
        self.assertEqual(session.results.count(), 2)
        with self.assertRaises(ValidationError):
            session.record_result(self.alice, 4, GUEST)
        with self.assertRaises(ValidationError):
            session.reset_result(4)

    def test_existing_result_stays_editable_while_later_game_has_no_result(self):
        session = self.start_hexad_through_two_games()
        session.record_result(self.alice, 4, HOST)
        session.record_result(self.bob, 4, GUEST, 1, 3)
        self.assertEqual(session.results.get().winner_seat, GUEST)

    def test_picks_are_rejected_once_session_concludes(self):
        session = self.start_triad()
        self.pick(session, HOST, self.alice_decks[0])
        self.pick(session, GUEST, self.bob_decks[0])
        session.record_result(self.alice, 2, HOST)
        self.pick(session, HOST, self.alice_decks[1])
        self.pick(session, GUEST, self.bob_decks[0])
        session.record_result(self.alice, 3, HOST)
        version = session.version
        with self.assertRaises(ValidationError):
            self.pick(session, GUEST, self.bob_decks[1])
        session.refresh_from_db()
        self.assertEqual(session.version, version)
        self.assertFalse(StepSubmission.objects.filter(session=session, step__order=4).exists())

    def test_result_edit_moves_between_concluded_and_selecting(self):
        session = self.start_triad()
        self.pick(session, HOST, self.alice_decks[0])
        self.pick(session, GUEST, self.bob_decks[0])
        session.record_result(self.alice, 2, HOST)
        self.pick(session, GUEST, self.bob_decks[0])
        session.record_result(self.alice, 3, HOST)
        self.assertEqual(self.phase(session), Phase.CONCLUDED)
        session.record_result(self.bob, 3, GUEST)
        self.assertEqual(session.revealed_step_count, 5)
        self.assertEqual(self.phase(session), Phase.COMPLETE)
        session.record_result(self.alice, 3, HOST)
        self.assertEqual(session.revealed_step_count, 4)
        self.assertEqual(self.phase(session), Phase.CONCLUDED)
        self.assertFalse(session.submissions.filter(step__order=4).exists())

    def test_reset_that_reblocks_keeps_legal_pending_pick(self):
        session = self.start_triad()
        self.pick(session, HOST, self.alice_decks[0])
        self.pick(session, GUEST, self.bob_decks[0])
        session.record_result(self.alice, 2, GUEST)
        self.pick(session, HOST, self.alice_decks[1])
        session.reset_result(2)
        self.assertEqual(self.phase(session), Phase.AWAITING_RESULT)
        self.assertEqual(session.revealed_step_count, 4)

    def test_duplicate_deck_ids_are_a_validation_error(self):
        session = self.start_session(self.system_template('triad'), self.alice, self.bob)
        deck_id = self.alice_decks[0].id
        with self.assertRaises(ValidationError):
            session.submit_decks(HOST, self.alice, [deck_id, deck_id, deck_id])
        self.assertFalse(session.decks.exists())

    def test_result_inputs_are_validated(self):
        session = self.start_triad()
        self.pick(session, HOST, self.alice_decks[0])
        self.pick(session, GUEST, self.bob_decks[0])
        version = session.version
        with self.assertRaises(ValidationError):
            session.record_result(self.alice, 2, 'nobody')
        with self.assertRaises(ValidationError):
            session.record_result(self.alice, 2, HOST, 3)
        with self.assertRaises(ValidationError):
            session.record_result(self.alice, 2, HOST, -1, 2)
        with self.assertRaises(ValidationError):
            session.record_result(self.alice, 99, HOST)
        with self.assertRaises(ValidationError):
            session.reset_result(2)
        with self.assertRaises(ValidationError):
            session.reset_result(1)
        session.refresh_from_db()
        self.assertEqual(session.version, version)

    def test_invalid_template_cannot_be_created(self):
        with self.assertRaises(ValidationError):
            self.make_template(self.alice, 'submit:3', 'ban:3', 'play')
        self.assertFalse(SessionTemplate.objects.filter(owner=self.alice).exists())

    def test_deleting_a_user_removes_their_templates_and_sessions(self):
        template = self.make_template(self.alice, 'submit:3', 'ban:1', 'play')
        session = self.start_session(template, self.alice, self.bob)
        self.submit_both(session, self.alice_decks[:3], self.bob_decks[:3])
        self.pick(session, HOST, self.bob_decks[0])
        self.alice.delete()
        self.assertFalse(Session.objects.filter(pk=session.pk).exists())
        self.assertFalse(SessionTemplate.objects.filter(pk=template.pk).exists())

    def test_deleting_a_guest_removes_sessions_they_joined(self):
        session = self.start_session(self.system_template('triad'), self.alice, self.bob)
        self.bob.delete()
        self.assertFalse(Session.objects.filter(pk=session.pk).exists())

    def test_seed_reverse_keeps_system_templates_in_use(self):
        seed_migration = importlib.import_module('trade_secrets.migrations.0002_seed_system_templates')
        self.start_session(self.system_template('triad'), self.alice)
        seed_migration.remove_unused_system_templates(django_apps, None)
        self.assertEqual(
            list(SessionTemplate.objects.filter(owner__isnull=True).values_list('system_key', flat=True)),
            ['exchange', 'triad'])
        seed_migration.seed_system_templates(django_apps, None)
        self.assertEqual(SessionTemplate.objects.filter(owner__isnull=True).count(), 4)
        self.assertEqual(self.system_template('triad').steps.count(), 5)


def fake_hydrate(deck, save=True):
    deck.name = f'Hydrated {str(deck.id)[:8]}'
    if save:
        deck.save()


def failing_hydrate(deck, save=True):
    raise ValueError('Failed to fetch deck data: 404 Not Found')


@override_settings(STORAGES=SIMPLE_STORAGES, PASSWORD_HASHERS=FAST_PASSWORD_HASHERS)
class SessionViewTestCase(TradeSecretsTestMixin, TestCase):
    def setUp(self):
        self.alice = self.make_user('alice')
        self.bob = self.make_user('bob')
        self.carol = self.make_user('carol')
        self.alice_decks = self.make_decks(6, 'Alice')
        self.bob_decks = self.make_decks(6, 'Bob')

    def detail_url(self, session):
        return reverse('trade_secrets:session-detail', args=[session.code])

    def htmx_post(self, url, data):
        return self.client.post(url, data, HTTP_HX_REQUEST='true')

    def started_triad(self):
        session = self.start_session(self.system_template('triad'), self.alice, self.bob)
        self.submit_both(session, self.alice_decks[:3], self.bob_decks[:3])
        return session


class SessionRoleViewTests(SessionViewTestCase):
    def test_anonymous_visitor_sees_invite_with_login(self):
        session = self.start_session(self.system_template('triad'), self.alice)
        response = self.client.get(self.detail_url(session))
        self.assertContains(response, 'invites you to play')
        self.assertContains(response, 'Log in to join')
        self.assertNotContains(response, reverse('trade_secrets:session-join', args=[session.code]))

    def test_logged_in_visitor_sees_join_button(self):
        session = self.start_session(self.system_template('triad'), self.alice)
        self.client.force_login(self.bob)
        response = self.client.get(self.detail_url(session))
        self.assertContains(response, 'alice')
        self.assertContains(response, 'Join game')

    def test_host_sees_share_link_and_deck_form(self):
        session = self.start_session(self.system_template('triad'), self.alice)
        self.client.force_login(self.alice)
        response = self.client.get(self.detail_url(session))
        self.assertContains(response, 'Invite your opponent')
        self.assertContains(response, 'Submit decks')
        self.assertNotContains(response, 'Join game')

    def test_join_fills_seat_and_redirects(self):
        session = self.start_session(self.system_template('triad'), self.alice)
        self.client.force_login(self.bob)
        response = self.client.post(reverse('trade_secrets:session-join', args=[session.code]))
        self.assertRedirects(response, self.detail_url(session))
        session.refresh_from_db()
        self.assertEqual(session.guest, self.bob)

    def test_second_joiner_sees_spectator_view_with_note(self):
        session = self.start_session(self.system_template('triad'), self.alice, self.bob)
        self.client.force_login(self.carol)
        response = self.client.post(reverse('trade_secrets:session-join', args=[session.code]))
        self.assertContains(response, 'This seat was just filled.')
        self.assertContains(response, 'Spectating')
        session.refresh_from_db()
        self.assertEqual(session.guest, self.bob)

    def test_join_requires_login(self):
        session = self.start_session(self.system_template('triad'), self.alice)
        response = self.client.post(reverse('trade_secrets:session-join', args=[session.code]))
        self.assertEqual(response.status_code, 302)
        self.assertIn('login', response.url)

    def test_returning_player_resumes_their_session(self):
        session = self.started_triad()
        self.client.force_login(self.bob)
        response = self.client.get(self.detail_url(session))
        self.assertContains(response, "Ban 1 of alice")

    def test_detail_is_never_cached(self):
        session = self.start_session(self.system_template('triad'), self.alice)
        response = self.client.get(self.detail_url(session))
        self.assertIn('no-cache', response['Cache-Control'])


class SessionSecrecyViewTests(SessionViewTestCase):
    def setUp(self):
        super().setUp()
        self.session = self.started_triad()
        self.pick(self.session, HOST, self.bob_decks[1])

    def poll(self, user=None):
        if user:
            self.client.force_login(user)
        return self.client.get(
            reverse('trade_secrets:session-poll', args=[self.session.code]),
            {'v': '-1', 'stage': 'stale'}, HTTP_HX_REQUEST='true')

    def assert_pending_pick_hidden(self, response):
        self.assertNotContains(response, 'data-locked')
        self.assertNotContains(response, 'banned')
        self.assertNotContains(response, 'Bans revealed')

    def test_owner_sees_their_locked_pick(self):
        self.client.force_login(self.alice)
        response = self.client.get(self.detail_url(self.session))
        self.assertContains(response, 'data-locked')
        self.assertContains(response, 'Update pick')

    def test_opponent_sees_only_that_a_pick_is_locked(self):
        self.client.force_login(self.bob)
        response = self.client.get(self.detail_url(self.session))
        self.assert_pending_pick_hidden(response)
        self.assertContains(response, 'locked in')
        self.assert_pending_pick_hidden(self.poll(self.bob))

    def test_spectator_and_anonymous_never_see_pending_pick(self):
        self.assert_pending_pick_hidden(self.client.get(self.detail_url(self.session)))
        self.assert_pending_pick_hidden(self.poll())
        self.client.force_login(self.carol)
        self.assert_pending_pick_hidden(self.client.get(self.detail_url(self.session)))
        self.assert_pending_pick_hidden(self.poll(self.carol))

    def test_opponent_decks_are_hidden_until_both_submit(self):
        session = self.start_session(self.system_template('triad'), self.alice, self.bob)
        session.submit_decks(HOST, self.alice, [deck.id for deck in self.alice_decks[:3]])
        self.client.force_login(self.bob)
        response = self.client.get(self.detail_url(session))
        self.assertNotContains(response, 'Alice Deck 1')
        self.assertContains(response, 'Hidden deck')

    def test_reveal_shows_both_picks(self):
        self.pick(self.session, GUEST, self.alice_decks[0])
        self.client.force_login(self.carol)
        response = self.client.get(self.detail_url(self.session))
        self.assertContains(response, 'Bans revealed')
        self.assertContains(response, 'Bob Deck 2')
        self.assertContains(response, 'Alice Deck 1')


class SessionPollViewTests(SessionViewTestCase):
    def poll(self, session, version, stage):
        return self.client.get(
            reverse('trade_secrets:session-poll', args=[session.code]),
            {'v': version, 'stage': stage}, HTTP_HX_REQUEST='true')

    def current_stage(self, session, user):
        return build_session_view(session, user).stage_key

    def test_unchanged_version_returns_no_content(self):
        session = self.started_triad()
        self.client.force_login(self.alice)
        response = self.poll(session, session.version, 'anything')
        self.assertEqual(response.status_code, 204)

    def test_same_stage_returns_overview_only(self):
        session = self.started_triad()
        self.client.force_login(self.alice)
        stage = self.current_stage(session, self.alice)
        version = session.version
        self.pick(session, GUEST, self.alice_decks[0])
        response = self.poll(session, version, stage)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('HX-Retarget', response)
        self.assertContains(response, 'id="ts-overview"')
        self.assertNotContains(response, 'id="ts-board"')

    def test_stage_change_returns_board(self):
        session = self.started_triad()
        self.client.force_login(self.alice)
        stage = self.current_stage(session, self.alice)
        version = session.version
        self.pick(session, HOST, self.bob_decks[0])
        self.pick(session, GUEST, self.alice_decks[0])
        response = self.poll(session, version, stage)
        self.assertEqual(response['HX-Retarget'], '#ts-board')
        self.assertContains(response, 'id="ts-board"')

    def test_guest_joining_does_not_reset_hosts_deck_form(self):
        session = self.start_session(self.system_template('triad'), self.alice)
        stage = self.current_stage(session, self.alice)
        version = session.version
        session.join(self.bob)
        self.client.force_login(self.alice)
        response = self.poll(session, version, stage)
        self.assertNotIn('HX-Retarget', response)

    def test_finished_session_polls_slowly(self):
        session = self.start_session(self.system_template('triad-bo1'), self.alice, self.bob)
        self.submit_both(session, self.alice_decks[:3], self.bob_decks[:3])
        self.pick(session, HOST, self.bob_decks[0])
        self.pick(session, GUEST, self.alice_decks[0])
        self.pick(session, HOST, self.alice_decks[1])
        self.pick(session, GUEST, self.bob_decks[1])
        self.client.force_login(self.alice)
        response = self.client.get(self.detail_url(session))
        self.assertContains(response, 'every 15000ms')
        self.assertContains(response, 'Copy results')

    def test_unknown_session_is_not_found(self):
        response = self.poll(Session(code='NOPE00'), 0, '')
        self.assertEqual(response.status_code, 404)


@patch.object(Deck, 'hydrate_from_master_vault', autospec=True, side_effect=fake_hydrate)
class DeckSubmissionViewTests(SessionViewTestCase):
    def setUp(self):
        super().setUp()
        self.session = self.start_session(self.system_template('triad'), self.alice, self.bob)
        self.decks_url = reverse('trade_secrets:session-decks', args=[self.session.code])
        self.client.force_login(self.alice)

    def submitted_deck_ids(self, seat=HOST):
        return list(self.session.decks.filter(seat=seat).order_by('sort_order').values_list('deck_id', flat=True))

    def test_mixed_link_formats_create_decks_in_order(self, hydrate):
        new_ids = [uuid.uuid4() for _ in range(3)]
        text = (
            f'https://www.keyforgegame.com/deck-details/{new_ids[0]}\n'
            f'https://decksofkeyforge.com/decks/{new_ids[1]}, {new_ids[2]}')
        response = self.htmx_post(self.decks_url, {'source': 'links', 'deck_links': text})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.submitted_deck_ids(), new_ids)
        self.assertEqual(hydrate.call_count, 3)

    def test_known_decks_are_not_refetched(self, hydrate):
        text = '\n'.join(str(deck.id) for deck in self.alice_decks[:3])
        self.htmx_post(self.decks_url, {'source': 'links', 'deck_links': text})
        hydrate.assert_not_called()
        self.assertEqual(len(self.submitted_deck_ids()), 3)

    def test_wrong_count_garbage_and_duplicates_write_nothing(self, hydrate):
        deck_id = self.alice_decks[0].id
        for text, message in [
                (f'{deck_id}', 'exactly 3 decks'),
                (f'{deck_id} not-a-deck {self.alice_decks[1].id}', 'No deck found in: not-a-deck'),
                (f'{deck_id} {deck_id} {deck_id}', 'only be submitted once')]:
            response = self.htmx_post(self.decks_url, {'source': 'links', 'deck_links': text})
            self.assertContains(response, message)
        self.assertEqual(self.submitted_deck_ids(), [])

    def test_master_vault_failure_writes_nothing(self, hydrate):
        hydrate.side_effect = failing_hydrate
        text = ' '.join(str(uuid.uuid4()) for _ in range(3))
        response = self.htmx_post(self.decks_url, {'source': 'links', 'deck_links': text})
        self.assertContains(response, 'Could not fetch these decks from Master Vault')
        self.assertEqual(self.submitted_deck_ids(), [])

    def test_lineup_defaults_to_latest_version(self, hydrate):
        lineup = Lineup.objects.create(owner=self.alice, name='Triad Stack')
        old_version = LineupVersion.objects.create(lineup=lineup, name='v1', sort_order=1)
        latest_version = LineupVersion.objects.create(lineup=lineup, name='v2', sort_order=2)
        for sort_order, deck in enumerate(self.alice_decks[:3]):
            LineupVersionDeck.objects.create(version=old_version, deck=deck, sort_order=sort_order)
        for sort_order, deck in enumerate(self.alice_decks[3:6]):
            LineupVersionDeck.objects.create(version=latest_version, deck=deck, sort_order=sort_order)
        self.htmx_post(self.decks_url, {'source': 'lineup', 'lineup': lineup.pk})
        self.assertEqual(self.submitted_deck_ids(), [deck.id for deck in self.alice_decks[3:6]])
        self.assertEqual(self.session.decks.first().source_version, latest_version)

    def test_lineup_with_wrong_deck_count_is_rejected(self, hydrate):
        lineup = Lineup.objects.create(owner=self.alice, name='Too Small')
        version = LineupVersion.objects.create(lineup=lineup, name='v1')
        LineupVersionDeck.objects.create(version=version, deck=self.alice_decks[0])
        response = self.htmx_post(self.decks_url, {'source': 'lineup', 'lineup': lineup.pk, 'version': version.pk})
        self.assertContains(response, 'exactly 3 decks')
        self.assertEqual(self.submitted_deck_ids(), [])

    def test_other_users_lineup_is_rejected(self, hydrate):
        lineup = Lineup.objects.create(owner=self.bob, name='Not Yours')
        version = LineupVersion.objects.create(lineup=lineup, name='v1')
        for deck in self.bob_decks[:3]:
            LineupVersionDeck.objects.create(version=version, deck=deck)
        self.htmx_post(self.decks_url, {'source': 'lineup', 'lineup': lineup.pk, 'version': version.pk})
        self.assertEqual(self.submitted_deck_ids(), [])

    def test_lineup_versions_lists_only_own_versions(self, hydrate):
        own = Lineup.objects.create(owner=self.alice, name='Mine')
        LineupVersion.objects.create(lineup=own, name='My Version')
        theirs = Lineup.objects.create(owner=self.bob, name='Theirs')
        LineupVersion.objects.create(lineup=theirs, name='Their Version')
        url = reverse('trade_secrets:lineup-versions')
        self.assertContains(self.client.get(url, {'lineup': own.pk, 'count': 3}), 'My Version')
        self.assertNotContains(self.client.get(url, {'lineup': theirs.pk, 'count': 3}), 'Their Version')

    def test_lineup_preview_shows_own_version_decks(self, hydrate):
        own = Lineup.objects.create(owner=self.alice, name='Mine')
        own_version = LineupVersion.objects.create(lineup=own, name='v1')
        for sort_order, deck in enumerate(self.alice_decks[:3]):
            LineupVersionDeck.objects.create(version=own_version, deck=deck, sort_order=sort_order)
        theirs = Lineup.objects.create(owner=self.bob, name='Theirs')
        their_version = LineupVersion.objects.create(lineup=theirs, name='v1')
        LineupVersionDeck.objects.create(version=their_version, deck=self.bob_decks[0])
        url = reverse('trade_secrets:lineup-preview')
        response = self.client.get(url, {'version': own_version.pk})
        for deck in self.alice_decks[:3]:
            self.assertContains(response, deck.name)
        self.assertNotContains(response, 'ts-deck__status')
        self.assertNotContains(self.client.get(url, {'version': their_version.pk}), 'Bob Deck 1')

    def test_lineup_endpoints_ignore_missing_or_invalid_ids(self, hydrate):
        for url, parameter in [
                (reverse('trade_secrets:lineup-preview'), 'version'),
                (reverse('trade_secrets:lineup-versions'), 'lineup')]:
            for value in ['', 'abc']:
                response = self.client.get(url, {parameter: value, 'count': 3})
                self.assertEqual(response.status_code, 200)

    def test_deck_form_loads_lineup_preview(self, hydrate):
        lineup = Lineup.objects.create(owner=self.alice, name='Mine')
        LineupVersion.objects.create(lineup=lineup, name='v1')
        response = self.client.get(self.detail_url(self.session))
        self.assertContains(response, reverse('trade_secrets:lineup-preview'))
        self.assertContains(response, 'id="ts-lineup-preview"')

    def test_spectator_cannot_submit_decks(self, hydrate):
        self.client.force_login(self.carol)
        text = ' '.join(str(deck.id) for deck in self.alice_decks[:3])
        response = self.client.post(self.decks_url, {'source': 'links', 'deck_links': text})
        self.assertEqual(response.status_code, 403)


class PickViewTests(SessionViewTestCase):
    def pick_url(self, session):
        return reverse('trade_secrets:session-pick', args=[session.code])

    def test_pick_locks_and_reveal_happens_on_second_pick(self):
        session = self.started_triad()
        self.client.force_login(self.alice)
        response = self.htmx_post(self.pick_url(session), {
            'step_order': 1, 'deck': [self.session_deck_id(session, self.bob_decks[0])]})
        self.assertContains(response, 'Update pick')
        self.client.force_login(self.bob)
        response = self.htmx_post(self.pick_url(session), {
            'step_order': 1, 'deck': [self.session_deck_id(session, self.alice_decks[0])]})
        self.assertContains(response, 'Bans revealed')
        session.refresh_from_db()
        self.assertEqual(session.revealed_step_count, 2)

    def test_stale_step_is_rejected_inline(self):
        session = self.started_triad()
        self.pick(session, HOST, self.bob_decks[0])
        self.pick(session, GUEST, self.alice_decks[0])
        self.client.force_login(self.alice)
        response = self.htmx_post(self.pick_url(session), {
            'step_order': 1, 'deck': [self.session_deck_id(session, self.bob_decks[1])]})
        self.assertContains(response, 'already revealed')

    def test_illegal_deck_is_rejected_inline(self):
        session = self.started_triad()
        self.client.force_login(self.alice)
        response = self.htmx_post(self.pick_url(session), {
            'step_order': 1, 'deck': [self.session_deck_id(session, self.alice_decks[0])]})
        self.assertContains(response, 'cannot be picked')
        self.assertIsNone(session.pending_submission_for(HOST))

    def test_non_player_cannot_pick(self):
        session = self.started_triad()
        self.client.force_login(self.carol)
        response = self.client.post(self.pick_url(session), {
            'step_order': 1, 'deck': [self.session_deck_id(session, self.alice_decks[0])]})
        self.assertEqual(response.status_code, 403)

    def test_non_htmx_pick_redirects(self):
        session = self.started_triad()
        self.client.force_login(self.alice)
        response = self.client.post(self.pick_url(session), {
            'step_order': 1, 'deck': [self.session_deck_id(session, self.bob_decks[0])]})
        self.assertRedirects(response, self.detail_url(session))


class ResultViewTests(SessionViewTestCase):
    def setUp(self):
        super().setUp()
        self.session = self.started_triad()
        self.pick(self.session, HOST, self.bob_decks[2])
        self.pick(self.session, GUEST, self.alice_decks[2])
        self.pick(self.session, HOST, self.alice_decks[0])
        self.pick(self.session, GUEST, self.bob_decks[0])
        self.result_url = reverse('trade_secrets:session-result', args=[self.session.code, 2])

    def test_blocking_result_prompts_players(self):
        self.client.force_login(self.bob)
        response = self.client.get(self.detail_url(self.session))
        self.assertContains(response, 'Record game 1 to continue')
        self.assertContains(response, 'Record result')

    def test_result_form_warns_about_eligibility(self):
        self.client.force_login(self.alice)
        response = self.client.get(self.result_url, HTTP_HX_REQUEST='true')
        self.assertContains(response, "can't be played again")
        self.assertNotContains(response, '<html')

    def test_recording_result_unblocks_and_returns_board(self):
        self.client.force_login(self.bob)
        response = self.htmx_post(self.result_url, {'winner_seat': HOST, 'host_score': 3, 'guest_score': 1})
        self.assertContains(response, 'id="ts-board"')
        self.assertContains(response, 'alice won')
        self.assertContains(response, 'Pick your deck for game 2')

    def test_invalid_result_retargets_dialog(self):
        self.client.force_login(self.bob)
        response = self.htmx_post(self.result_url, {'winner_seat': 'nobody'})
        self.assertEqual(response['HX-Retarget'], '#ts-dialog')
        self.assertContains(response, 'ts-result-form')

    def test_scores_must_be_entered_for_both_players_or_neither(self):
        self.client.force_login(self.bob)
        response = self.htmx_post(self.result_url, {'winner_seat': HOST, 'host_score': 3})
        self.assertEqual(response['HX-Retarget'], '#ts-dialog')
        self.assertContains(response, 'Enter a score for both players')
        self.assertFalse(self.session.results.exists())

    def test_result_without_scores_is_allowed(self):
        self.client.force_login(self.bob)
        self.htmx_post(self.result_url, {'winner_seat': GUEST})
        result = self.session.results.get()
        self.assertEqual((result.winner_seat, result.host_score, result.guest_score), (GUEST, None, None))

    def test_history_shows_score_line_in_seat_order(self):
        self.session.record_result(self.alice, 2, GUEST, 1, 3)
        self.client.force_login(self.alice)
        response = self.client.get(self.detail_url(self.session))
        self.assertContains(response, 'alice 1 – 3 bob')

    def test_result_dialog_uses_player_cards_and_prefills_scores(self):
        self.session.record_result(self.alice, 2, HOST, 3, 2)
        self.client.force_login(self.bob)
        response = self.client.get(self.result_url, HTTP_HX_REQUEST='true')
        self.assertContains(response, 'class="report-player"', count=2)
        self.assertContains(response, 'name="host_score" id="id_host_score" value="3"')
        self.assertContains(response, 'value="host" class="report-player__radio" required checked')

    def test_spectator_cannot_record_result(self):
        self.client.force_login(self.carol)
        response = self.client.post(self.result_url, {'winner_seat': HOST})
        self.assertEqual(response.status_code, 403)

    def test_reset_clears_latest_result(self):
        self.session.record_result(self.alice, 2, HOST)
        self.client.force_login(self.bob)
        response = self.htmx_post(
            reverse('trade_secrets:session-result-reset', args=[self.session.code, 2]), {})
        self.assertContains(response, 'Record game 1 to continue')
        self.assertFalse(self.session.results.exists())

    def test_unrevealed_game_result_is_not_found(self):
        self.client.force_login(self.alice)
        response = self.client.get(reverse('trade_secrets:session-result', args=[self.session.code, 3]))
        self.assertEqual(response.status_code, 404)


class TemplateViewTests(SessionViewTestCase):
    builder_url = reverse_lazy('trade_secrets:template-create')

    def builder_post(self, steps, builder_action='', name='My Format'):
        data = {'name': name, 'description': '', 'builder_action': builder_action}
        for index, (action, quantity, rule) in enumerate(steps):
            data[f'steps-{index}-action'] = action
            data[f'steps-{index}-quantity'] = quantity
            data[f'steps-{index}-rule'] = rule
        return self.htmx_post(self.builder_url, data)

    def test_builder_requires_login(self):
        response = self.client.get(self.builder_url)
        self.assertEqual(response.status_code, 302)

    def test_builder_starts_with_a_valid_template(self):
        self.client.force_login(self.alice)
        response = self.client.get(self.builder_url)
        self.assertContains(response, 'Decks per player')
        self.assertNotContains(response, 'is-invalid')

    def test_builder_actions_add_move_and_remove(self):
        self.client.force_login(self.alice)
        steps = [('submit', 4, ''), ('ban', 1, ''), ('play', 1, 'ineligible')]
        response = self.builder_post(steps, 'add:steal')
        self.assertContains(response, 'name="steps-3-action" value="steal"')
        response = self.builder_post(steps + [('steal', 1, '')], 'up:3')
        self.assertContains(response, 'name="steps-2-action" value="steal"')
        response = self.builder_post(steps, 'remove:1')
        self.assertNotContains(response, 'value="ban"')

    def test_invalid_template_shows_step_error_and_cannot_save(self):
        self.client.force_login(self.alice)
        response = self.builder_post([('submit', 3, ''), ('ban', 3, ''), ('play', 1, 'ineligible')], 'save')
        self.assertContains(response, 'Step 3 (Game 1)')
        self.assertContains(response, 'disabled>Save template')
        self.assertFalse(SessionTemplate.objects.filter(owner=self.alice).exists())

    def test_valid_template_saves_and_redirects(self):
        self.client.force_login(self.alice)
        response = self.builder_post(
            [('submit', 4, ''), ('ban', 1, ''), ('safe', 1, ''), ('steal', 1, ''), ('play', 1, 'eligible')],
            'save', name='Tetrad-ish')
        template = SessionTemplate.objects.get(owner=self.alice)
        self.assertEqual(response['HX-Redirect'], reverse('trade_secrets:template-detail', args=[template.code]))
        self.assertEqual([spec.action for spec in template.step_specs], ['submit', 'ban', 'safe', 'steal', 'play'])
        self.assertEqual(template.step_specs[-1].played_deck_rule, 'eligible')

    def test_save_requires_name(self):
        self.client.force_login(self.alice)
        self.builder_post([('submit', 3, ''), ('play', 1, 'ineligible')], 'save', name='')
        self.assertFalse(SessionTemplate.objects.filter(owner=self.alice).exists())

    def test_other_users_template_is_hidden(self):
        template = self.make_template(self.bob, 'submit:3', 'play')
        self.client.force_login(self.alice)
        response = self.client.get(reverse('trade_secrets:template-detail', args=[template.code]))
        self.assertEqual(response.status_code, 404)
        response = self.client.post(reverse('trade_secrets:session-create'), {'template_code': template.code})
        self.assertEqual(response.status_code, 403)

    def test_archive_unarchive_and_delete(self):
        template = self.make_template(self.alice, 'submit:3', 'play')
        self.client.force_login(self.alice)
        delete_url = reverse('trade_secrets:template-delete', args=[template.code])
        archive_url = reverse('trade_secrets:template-archive', args=[template.code])
        self.assertEqual(self.client.post(delete_url).status_code, 403)
        self.client.post(archive_url)
        template.refresh_from_db()
        self.assertTrue(template.is_archived)
        self.assertNotContains(self.client.get(reverse('trade_secrets:home')), f'value="{template.code}"')
        self.client.post(archive_url)
        template.refresh_from_db()
        self.assertFalse(template.is_archived)
        self.client.post(archive_url)
        self.client.post(delete_url)
        self.assertFalse(SessionTemplate.objects.filter(pk=template.pk).exists())

    def test_used_template_cannot_be_deleted(self):
        template = self.make_template(self.alice, 'submit:3', 'play')
        self.start_session(template, self.alice)
        template.archive()
        self.client.force_login(self.alice)
        response = self.client.post(reverse('trade_secrets:template-delete', args=[template.code]))
        self.assertEqual(response.status_code, 403)
        response = self.client.get(reverse('trade_secrets:template-detail', args=[template.code]))
        self.assertContains(response, "can't be deleted because 1 session uses it")

    def test_archived_template_cannot_start_session(self):
        template = self.make_template(self.alice, 'submit:3', 'play')
        template.archive()
        self.client.force_login(self.alice)
        response = self.client.post(reverse('trade_secrets:session-create'), {'template_code': template.code})
        self.assertEqual(response.status_code, 403)

    def test_system_template_cannot_be_archived(self):
        self.client.force_login(self.alice)
        response = self.client.post(
            reverse('trade_secrets:template-archive', args=[self.system_template('triad').code]))
        self.assertEqual(response.status_code, 403)

    def test_start_session_redirects_to_session(self):
        self.client.force_login(self.alice)
        response = self.client.post(
            reverse('trade_secrets:session-create'), {'template_code': self.system_template('hexad').code})
        session = Session.objects.get(host=self.alice)
        self.assertRedirects(response, self.detail_url(session))


class HexadBo1Mixin:
    def start_hexad_bo1(self, *closing_steps):
        template = self.make_template(
            self.alice, 'submit:6', 'ban:1', 'safe:1', 'ban:1', 'play', 'play', 'play', 'ban_matchup',
            *closing_steps, name='Hexad Bo1')
        session = self.start_session(template, self.alice, self.bob)
        self.submit_both(session, self.alice_decks, self.bob_decks)
        for host_deck, guest_deck in [
                (self.bob_decks[0], self.alice_decks[0]),
                (self.alice_decks[1], self.bob_decks[1]),
                (self.bob_decks[2], self.alice_decks[2]),
                (self.alice_decks[3], self.bob_decks[3]),
                (self.alice_decks[4], self.bob_decks[4]),
                (self.alice_decks[5], self.bob_decks[5])]:
            self.pick(session, HOST, host_deck)
            self.pick(session, GUEST, guest_deck)
        return session

    def ban_matchups(self, session, host_order, guest_order):
        session.submit_picks(HOST, self.alice, 7, [host_order])
        session.submit_picks(GUEST, self.bob, 7, [guest_order])


@override_settings(STORAGES=SIMPLE_STORAGES, PASSWORD_HASHERS=FAST_PASSWORD_HASHERS)
class MatchupBanSessionTests(HexadBo1Mixin, SessionViewTestCase):
    def test_matchup_ban_reveals_and_completes(self):
        session = self.start_hexad_bo1()
        self.ban_matchups(session, 4, 6)
        self.assertEqual(session.revealed_step_count, 8)
        self.assertEqual(session.banned_matchup_orders(), {4, 6})

    def test_banned_matchup_cannot_have_result(self):
        session = self.start_hexad_bo1()
        self.ban_matchups(session, 4, 6)
        with self.assertRaises(ValidationError):
            session.record_result(self.alice, 4, HOST)
        session.record_result(self.alice, 5, GUEST, 3, 2)
        self.assertEqual(session.results.get().step.order, 5)

    def test_same_ban_leaves_two_recordable_matchups(self):
        session = self.start_hexad_bo1()
        self.ban_matchups(session, 5, 5)
        self.assertTrue(session.can_record_result(4))
        self.assertTrue(session.can_record_result(6))
        self.assertFalse(session.can_record_result(5))

    def test_matchup_ban_rejects_deck_ids_and_unplayed_steps(self):
        session = self.start_hexad_bo1()
        with self.assertRaises(ValidationError):
            session.submit_picks(HOST, self.alice, 7, [1])
        with self.assertRaises(ValidationError):
            session.submit_picks(HOST, self.alice, 7, [4, 5])

    def test_ban_page_offers_matchups_and_labels_them(self):
        session = self.start_hexad_bo1()
        self.client.force_login(self.alice)
        response = self.client.get(self.detail_url(session))
        self.assertContains(response, 'Ban 1 matchup')
        self.assertContains(response, 'ts-matchup')
        self.assertContains(response, 'Matchup 3')
        self.assertNotContains(response, 'Game 1')

    def test_matchup_ban_pick_view_and_finished_prompt(self):
        session = self.start_hexad_bo1()
        self.client.force_login(self.alice)
        self.htmx_post(reverse('trade_secrets:session-pick', args=[session.code]), {'step_order': 7, 'deck': [4]})
        self.assertEqual(session.pending_submission_for(HOST).picked_ids(), (4,))
        self.client.force_login(self.bob)
        response = self.htmx_post(
            reverse('trade_secrets:session-pick', args=[session.code]), {'step_order': 7, 'deck': [6]})
        self.assertContains(response, 'Matchup bans revealed')
        self.assertContains(response, 'Play matchup 2 and record the result')
        self.assertContains(response, 'Banned')

    def test_pending_matchup_ban_stays_secret(self):
        session = self.start_hexad_bo1()
        session.submit_picks(HOST, self.alice, 7, [5])
        self.client.force_login(self.bob)
        response = self.client.get(self.detail_url(session))
        self.assertNotContains(response, 'data-locked')
        self.assertNotContains(response, 'Matchup bans revealed')

    def test_builder_offers_ban_matchup(self):
        self.client.force_login(self.alice)
        response = self.client.get(reverse('trade_secrets:template-create'))
        self.assertContains(response, 'value="add:ban_matchup"')


@override_settings(STORAGES=SIMPLE_STORAGES, PASSWORD_HASHERS=FAST_PASSWORD_HASHERS)
class MatchupReviewRegressionTests(HexadBo1Mixin, SessionViewTestCase):
    def start_matchups_then_games(self):
        template = self.make_template(
            self.alice, 'submit:6', 'play', 'play', 'play', 'ban_matchup', 'play:losing_only', 'play',
            name='Matchups then games')
        session = self.start_session(template, self.alice, self.bob)
        self.submit_both(session, self.alice_decks, self.bob_decks)
        for index in range(3):
            self.pick(session, HOST, self.alice_decks[index])
            self.pick(session, GUEST, self.bob_decks[index])
        session.submit_picks(HOST, self.alice, 4, [1])
        session.submit_picks(GUEST, self.bob, 4, [3])
        return session

    def test_matchup_results_wait_for_the_ban(self):
        template = self.make_template(
            self.alice, 'submit:6', 'ban:1', 'safe:1', 'ban:1', 'play', 'play', 'play', 'ban_matchup')
        session = self.start_session(template, self.alice, self.bob)
        self.submit_both(session, self.alice_decks, self.bob_decks)
        for host_deck, guest_deck in [
                (self.bob_decks[0], self.alice_decks[0]),
                (self.alice_decks[1], self.bob_decks[1]),
                (self.bob_decks[2], self.alice_decks[2]),
                (self.alice_decks[3], self.bob_decks[3])]:
            self.pick(session, HOST, host_deck)
            self.pick(session, GUEST, guest_deck)
        self.assertFalse(session.can_record_result(4))
        with self.assertRaises(ValidationError):
            session.record_result(self.alice, 4, HOST)
        self.client.force_login(self.alice)
        self.assertContains(self.client.get(self.detail_url(session)), 'Not played yet')

    def test_finished_prompt_clears_once_any_unbanned_matchup_has_a_result(self):
        session = self.start_hexad_bo1()
        self.ban_matchups(session, 5, 5)
        self.client.force_login(self.alice)
        self.assertContains(self.client.get(self.detail_url(session)), 'Play matchup 1 or matchup 3')
        session.record_result(self.alice, 4, HOST)
        response = self.client.get(self.detail_url(session))
        self.assertContains(response, 'All done')
        self.assertNotContains(response, 'Play matchup 3')

    def test_banned_matchup_cannot_be_reset(self):
        session = self.start_hexad_bo1()
        self.ban_matchups(session, 4, 6)
        self.assertFalse(session.can_reset_result(4))
        with self.assertRaises(ValidationError):
            session.reset_result(4)

    def test_game_results_do_not_lock_matchup_results(self):
        session = self.start_matchups_then_games()
        self.pick(session, HOST, self.alice_decks[3])
        self.pick(session, GUEST, self.bob_decks[3])
        session.record_result(self.alice, 5, HOST)
        session.record_result(self.alice, 2, GUEST, 1, 3)
        self.assertTrue(session.can_reset_result(2))
        self.assertTrue(session.can_record_result(5))
        session.record_result(self.bob, 2, HOST, 3, 1)
        self.assertEqual(session.results.get(step__order=2).winner_seat, HOST)

    def test_play_after_matchup_ban_is_a_game(self):
        session = self.start_matchups_then_games()
        self.client.force_login(self.alice)
        response = self.client.get(self.detail_url(session))
        self.assertContains(response, 'Pick your deck for game 4')
        self.assertContains(response, 'Matchup 2')

    def test_result_form_names_the_matchup(self):
        session = self.start_hexad_bo1()
        self.ban_matchups(session, 4, 6)
        self.client.force_login(self.alice)
        response = self.client.get(
            reverse('trade_secrets:session-result', args=[session.code, 5]), HTTP_HX_REQUEST='true')
        self.assertContains(response, 'Matchup 2')
        self.assertNotContains(response, 'Game 2')

    def test_finished_matchup_session_renders_for_every_viewer(self):
        session = self.start_hexad_bo1()
        self.ban_matchups(session, 4, 6)
        for user in (self.alice, self.bob, self.carol, None):
            self.client.logout()
            if user:
                self.client.force_login(user)
            response = self.client.get(self.detail_url(session))
            self.assertContains(response, 'Matchup bans revealed')

    def test_opponent_does_not_see_pending_matchup_ban_selected(self):
        session = self.start_hexad_bo1()
        session.submit_picks(HOST, self.alice, 7, [5])
        self.client.force_login(self.bob)
        response = self.client.get(self.detail_url(session))
        self.assertNotContains(response, 'is-selected')

    def test_builder_adds_and_saves_ban_matchup(self):
        self.client.force_login(self.alice)
        steps = [('submit', 6, ''), ('play', 1, 'ineligible'), ('play', 1, 'ineligible'), ('play', 1, 'ineligible')]
        data = {'name': 'Bo1', 'description': '', 'builder_action': 'add:ban_matchup'}
        for index, (action, quantity, rule) in enumerate(steps):
            data.update({f'steps-{index}-action': action, f'steps-{index}-quantity': quantity,
                         f'steps-{index}-rule': rule})
        response = self.htmx_post(reverse('trade_secrets:template-create'), data)
        self.assertContains(response, 'value="ban_matchup"')
        self.assertContains(response, 'Unbanned matchups: at least 1')
        data.update({'steps-4-action': 'ban_matchup', 'steps-4-quantity': 1, 'builder_action': 'save'})
        self.htmx_post(reverse('trade_secrets:template-create'), data)
        template = SessionTemplate.objects.get(owner=self.alice, name='Bo1')
        self.assertEqual(template.step_specs[-1].action, 'ban_matchup')


@override_settings(STORAGES=SIMPLE_STORAGES, PASSWORD_HASHERS=FAST_PASSWORD_HASHERS)
class ScoreMigrationTests(TradeSecretsTestMixin, TestCase):
    def test_text_scores_split_by_winner(self):
        migration = importlib.import_module('trade_secrets.migrations.0005_per_player_scores')
        match = migration.TEXT_SCORE_PATTERN.match(' 3 - 1 ')
        self.assertEqual(match.groups(), ('3', '1'))
        self.assertIsNone(migration.TEXT_SCORE_PATTERN.match('3 keys to 1'))


@override_settings(STORAGES=SIMPLE_STORAGES, PASSWORD_HASHERS=FAST_PASSWORD_HASHERS)
class TemplateVisibilityTests(SessionViewTestCase):
    def setUp(self):
        super().setUp()
        self.template = self.make_template(self.alice, 'submit:3', 'ban:1', 'play', name='Shared Format')
        self.detail_url_for_template = reverse('trade_secrets:template-detail', args=[self.template.code])
        self.visibility_url = reverse('trade_secrets:template-visibility', args=[self.template.code])

    def start_as(self, user):
        self.client.force_login(user)
        return self.client.post(reverse('trade_secrets:session-create'), {'template_code': self.template.code})

    def test_templates_start_private(self):
        self.assertEqual(self.template.visibility, SessionTemplate.Visibility.PRIVATE)
        self.assertEqual(self.start_as(self.bob).status_code, 403)

    def test_public_template_can_be_opened_and_started_by_link(self):
        self.template.set_visibility(SessionTemplate.Visibility.PUBLIC)
        self.client.force_login(self.bob)
        response = self.client.get(self.detail_url_for_template)
        self.assertContains(response, 'Shared by alice')
        self.assertNotContains(response, 'ts-sharing')
        response = self.start_as(self.bob)
        session = Session.objects.get(host=self.bob)
        self.assertRedirects(response, self.detail_url(session))

    def test_only_public_templates_are_listed_for_others(self):
        self.client.force_login(self.bob)
        for visibility in [SessionTemplate.Visibility.PRIVATE, SessionTemplate.Visibility.UNLISTED]:
            self.template.set_visibility(visibility)
            self.assertNotContains(self.client.get(reverse('trade_secrets:home')), 'Shared Format')
        self.template.set_visibility(SessionTemplate.Visibility.PUBLIC)
        self.assertContains(self.client.get(reverse('trade_secrets:home')), 'Shared Format')

    def test_unlisted_template_can_be_used_by_link(self):
        self.template.set_visibility(SessionTemplate.Visibility.UNLISTED)
        self.assertIn('login', self.client.get(self.detail_url_for_template).url)
        self.client.force_login(self.bob)
        self.assertContains(self.client.get(self.detail_url_for_template), 'Shared by alice')
        self.assertEqual(self.start_as(self.bob).status_code, 302)
        self.client.force_login(self.alice)
        self.assertContains(self.client.get(self.detail_url_for_template), "It isn't listed in Community templates.")

    def test_migration_unlists_public_templates(self):
        migration = importlib.import_module('trade_secrets.migrations.0013_unlist_public_templates')
        private_template = self.make_template(self.alice, 'submit:3', 'play')
        self.template.set_visibility(SessionTemplate.Visibility.PUBLIC)
        migration.unlist_public_templates(django_apps, None)
        self.template.refresh_from_db()
        private_template.refresh_from_db()
        self.assertEqual(self.template.visibility, SessionTemplate.Visibility.UNLISTED)
        self.assertEqual(private_template.visibility, SessionTemplate.Visibility.PRIVATE)

    def test_anonymous_visitor_is_sent_to_log_in_for_public_templates(self):
        self.template.set_visibility(SessionTemplate.Visibility.PUBLIC)
        response = self.client.get(self.detail_url_for_template)
        self.assertEqual(response.status_code, 302)
        self.assertIn('login', response.url)

    def test_private_template_is_hidden_from_others(self):
        self.assertEqual(self.client.get(self.detail_url_for_template).status_code, 404)
        self.client.force_login(self.bob)
        self.assertEqual(self.client.get(self.detail_url_for_template).status_code, 404)

    def test_owner_toggles_visibility_and_sees_share_link(self):
        self.client.force_login(self.alice)
        self.client.post(self.visibility_url, {'visibility': 'public'})
        self.template.refresh_from_db()
        self.assertTrue(self.template.is_public)
        response = self.client.get(self.detail_url_for_template)
        self.assertContains(response, 'Copy link')
        self.assertContains(response, 'class="segmented" data-preserve-scroll')
        self.assertContains(response, f'http://testserver{self.detail_url_for_template}')
        self.client.post(self.visibility_url, {'visibility': 'private'})
        self.template.refresh_from_db()
        self.assertFalse(self.template.is_public)

    def test_invalid_visibility_is_ignored(self):
        self.client.force_login(self.alice)
        self.client.post(self.visibility_url, {'visibility': 'secret'})
        self.template.refresh_from_db()
        self.assertEqual(self.template.visibility, SessionTemplate.Visibility.PRIVATE)

    def test_only_owner_can_change_visibility(self):
        self.template.set_visibility(SessionTemplate.Visibility.PUBLIC)
        self.client.force_login(self.bob)
        self.assertEqual(self.client.post(self.visibility_url, {'visibility': 'private'}).status_code, 403)
        system_url = reverse('trade_secrets:template-visibility', args=[self.system_template('triad').code])
        self.assertEqual(self.client.post(system_url, {'visibility': 'private'}).status_code, 403)

    def test_making_private_keeps_existing_sessions_working(self):
        self.template.set_visibility(SessionTemplate.Visibility.PUBLIC)
        self.start_as(self.bob)
        session = Session.objects.get(host=self.bob)
        session.join(self.carol)
        self.template.set_visibility(SessionTemplate.Visibility.PRIVATE)
        self.client.force_login(self.bob)
        self.assertEqual(self.client.get(self.detail_url(session)).status_code, 200)
        self.submit_both(session, self.bob_decks[:3], self.alice_decks[:3])
        self.assertEqual(session.revealed_step_count, 1)
        self.assertEqual(self.start_as(self.bob).status_code, 403)

    def test_archived_public_template_cannot_start_sessions(self):
        self.template.set_visibility(SessionTemplate.Visibility.PUBLIC)
        self.template.archive()
        self.assertEqual(self.start_as(self.bob).status_code, 403)


@override_settings(STORAGES=SIMPLE_STORAGES, PASSWORD_HASHERS=FAST_PASSWORD_HASHERS)
class WaveBadgeTests(SessionViewTestCase):
    def badges_by_deck_name(self, session, user):
        view = build_session_view(session, user)
        return {
            card.deck.name: [badge.label for badge in card.badges]
            for lineup in view.lineups for card in lineup.cards
        }

    def test_hexad_bans_show_their_wave(self):
        session = self.start_session(self.system_template('hexad'), self.alice, self.bob)
        self.submit_both(session, self.alice_decks, self.bob_decks)
        self.pick(session, HOST, self.bob_decks[0])
        self.pick(session, GUEST, self.alice_decks[0])
        self.pick(session, HOST, self.alice_decks[1])
        self.pick(session, GUEST, self.bob_decks[1])
        self.pick(session, HOST, self.bob_decks[2])
        self.pick(session, GUEST, self.alice_decks[2])
        badges = self.badges_by_deck_name(session, self.alice)
        self.assertEqual(badges['Bob Deck 1'], ['Banned · Ban 1'])
        self.assertEqual(badges['Bob Deck 3'], ['Banned · Ban 2'])
        self.assertEqual(badges['Alice Deck 2'], ['Safed'])

    def test_triad_ban_has_no_wave(self):
        session = self.start_session(self.system_template('triad'), self.alice, self.bob)
        self.submit_both(session, self.alice_decks[:3], self.bob_decks[:3])
        self.pick(session, HOST, self.bob_decks[0])
        self.pick(session, GUEST, self.alice_decks[0])
        self.assertEqual(self.badges_by_deck_name(session, self.alice)['Bob Deck 1'], ['Banned'])

    def test_safed_and_stolen_badges_stay_after_play(self):
        template = self.make_template(self.alice, 'submit:4', 'safe:1', 'steal:1', 'play:eligible', 'play')
        session = self.start_session(template, self.alice, self.bob)
        self.submit_both(session, self.alice_decks[:4], self.bob_decks[:4])
        self.pick(session, HOST, self.alice_decks[0])
        self.pick(session, GUEST, self.bob_decks[0])
        self.pick(session, HOST, self.bob_decks[1])
        self.pick(session, GUEST, self.alice_decks[1])
        self.pick(session, HOST, self.alice_decks[0])
        self.pick(session, GUEST, self.alice_decks[1])
        badges = self.badges_by_deck_name(session, self.alice)
        self.assertEqual(badges['Alice Deck 1'], ['Safed', 'G1'])
        self.assertEqual(badges['Alice Deck 2'], ['Stolen from alice', 'G1'])

    def test_mobile_badges_and_rail_detail_render(self):
        template = self.make_template(self.alice, 'submit:5', 'ban:2', 'ban:1', 'play')
        session = self.start_session(template, self.alice, self.bob)
        self.submit_both(session, self.alice_decks[:5], self.bob_decks[:5])
        self.pick(session, HOST, *self.bob_decks[:2])
        self.pick(session, GUEST, *self.alice_decks[:2])
        self.client.force_login(self.alice)
        response = self.client.get(self.detail_url(session))
        self.assertContains(response, '2 decks banned')
        self.assertContains(response, 'aria-label="Banned · Ban 1, show in history"')
        self.assertContains(response, 'ts-history__subtitle')

    def test_out_badge_shows_the_game_that_used_the_deck(self):
        triad = self.start_session(self.system_template('triad'), self.alice, self.bob)
        self.submit_both(triad, self.alice_decks[:3], self.bob_decks[:3])
        self.pick(triad, HOST, self.bob_decks[2])
        self.pick(triad, GUEST, self.alice_decks[2])
        self.pick(triad, HOST, self.alice_decks[0])
        self.pick(triad, GUEST, self.bob_decks[0])
        triad.record_result(self.alice, 2, HOST)
        view = build_session_view(triad, self.alice)
        cards = {card.deck.name: card for lineup in view.lineups for card in lineup.cards}
        out_badge = cards['Alice Deck 1'].badges[0]
        self.assertEqual(
            (out_badge.kind, out_badge.icon, out_badge.label, out_badge.short_label),
            ('ineligible', 'play', 'Won game 1', '1W'))
        self.assertEqual(out_badge.history_order, 2)
        self.assertEqual(cards['Alice Deck 1'].status_label, 'Out')
        self.assertIsNone(cards['Alice Deck 1'].status_badge)
        self.assertEqual(cards['Alice Deck 1'].event_badges, [out_badge])

    def test_status_badge_is_separate_from_other_events(self):
        template = self.make_template(self.alice, 'submit:4', 'safe:1', 'steal:1', 'play:eligible', 'play')
        session = self.start_session(template, self.alice, self.bob)
        self.submit_both(session, self.alice_decks[:4], self.bob_decks[:4])
        self.pick(session, HOST, self.alice_decks[0])
        self.pick(session, GUEST, self.bob_decks[0])
        self.pick(session, HOST, self.bob_decks[1])
        self.pick(session, GUEST, self.alice_decks[1])
        self.pick(session, HOST, self.alice_decks[0])
        self.pick(session, GUEST, self.bob_decks[2])
        view = build_session_view(session, self.alice)
        cards = {card.deck.name: card for lineup in view.lineups for card in lineup.cards}
        safed_card = cards['Alice Deck 1']
        self.assertEqual((safed_card.status_label, safed_card.status_badge.history_order), ('Safed', 1))
        self.assertEqual([badge.history_order for badge in safed_card.event_badges], [3])
        stolen_card = cards['Alice Deck 2']
        self.assertEqual((stolen_card.status_label, stolen_card.status_badge.history_order), ('Stolen', 2))
        self.assertEqual(cards['Bob Deck 3'].status_label, 'Open')
        self.assertEqual([badge.history_order for badge in cards['Bob Deck 3'].event_badges], [3])
        self.assertEqual((cards['Alice Deck 4'].status_label, cards['Alice Deck 4'].event_badges), ('Open', []))

    def test_every_history_link_points_at_a_history_entry(self):
        session = self.start_session(self.system_template('hexad'), self.alice, self.bob)
        self.submit_both(session, self.alice_decks, self.bob_decks)
        self.pick(session, HOST, self.bob_decks[0])
        self.pick(session, GUEST, self.alice_decks[0])
        self.pick(session, HOST, self.alice_decks[1])
        self.pick(session, GUEST, self.bob_decks[1])
        self.client.force_login(self.alice)
        content = self.client.get(self.detail_url(session)).content.decode()
        linked_ids = set(re.findall(r'href="#(ts-history-\d+)"', content))
        self.assertEqual(linked_ids, {'ts-history-1', 'ts-history-2'})
        for linked_id in linked_ids:
            self.assertIn(f'id="{linked_id}"', content)


@override_settings(STORAGES=SIMPLE_STORAGES, PASSWORD_HASHERS=FAST_PASSWORD_HASHERS)
class FinishedEmphasisTests(HexadBo1Mixin, SessionViewTestCase):
    def finished_triad_bo1(self):
        session = self.start_session(self.system_template('triad-bo1'), self.alice, self.bob)
        self.submit_both(session, self.alice_decks[:3], self.bob_decks[:3])
        self.pick(session, HOST, self.bob_decks[2])
        self.pick(session, GUEST, self.alice_decks[2])
        self.pick(session, HOST, self.alice_decks[0])
        self.pick(session, GUEST, self.bob_decks[0])
        return session

    def cards_by_deck_name(self, view):
        return {card.deck.name: card for lineup in view.lineups for card in lineup.cards}

    def featured_deck_names(self, game):
        return [[card.deck.name for card in seat.cards] for seat in game.seats]

    def test_finished_view_features_played_decks_and_sidelines_the_rest(self):
        view = build_session_view(self.finished_triad_bo1(), self.alice)
        cards = self.cards_by_deck_name(view)
        self.assertFalse(cards['Alice Deck 1'].is_sidelined)
        self.assertFalse(cards['Bob Deck 1'].is_sidelined)
        self.assertTrue(cards['Alice Deck 1'].badges[0].is_featured)
        self.assertTrue(cards['Alice Deck 2'].is_sidelined)
        self.assertTrue(cards['Alice Deck 3'].is_sidelined)
        self.assertEqual(view.featured_games_title, 'Games')
        self.assertEqual([game.label for game in view.featured_games], ['Game 1'])
        self.assertEqual(self.featured_deck_names(view.featured_games[0]), [['Alice Deck 1'], ['Bob Deck 1']])

    def test_finished_page_renders_featured_games(self):
        session = self.finished_triad_bo1()
        session.record_result(self.alice, 2, HOST, 3, 1)
        self.client.force_login(self.bob)
        response = self.client.get(self.detail_url(session))
        self.assertContains(response, 'ts-games__list')
        self.assertContains(response, 'ts-status--featured')
        self.assertContains(response, 'is-sidelined')
        self.assertContains(response, '<strong>alice won</strong>')

    def test_nothing_is_featured_or_sidelined_before_the_finish(self):
        session = self.started_triad()
        self.pick(session, HOST, self.bob_decks[2])
        self.pick(session, GUEST, self.alice_decks[2])
        self.pick(session, HOST, self.alice_decks[0])
        self.pick(session, GUEST, self.bob_decks[0])
        view = build_session_view(session, self.alice)
        self.assertEqual(view.phase, Phase.AWAITING_RESULT)
        self.assertEqual(view.featured_games, [])
        cards = self.cards_by_deck_name(view)
        self.assertFalse(any(card.is_sidelined for card in cards.values()))
        self.assertFalse(any(badge.is_featured for card in cards.values() for badge in card.badges))

    def test_banned_matchups_are_not_featured(self):
        session = self.start_hexad_bo1()
        self.ban_matchups(session, 4, 6)
        view = build_session_view(session, self.alice)
        cards = self.cards_by_deck_name(view)
        self.assertEqual(view.featured_games_title, 'Matchups')
        self.assertEqual([game.label for game in view.featured_games], ['Matchup 2'])
        self.assertEqual(self.featured_deck_names(view.featured_games[0]), [['Alice Deck 5'], ['Bob Deck 5']])
        self.assertTrue(cards['Alice Deck 4'].is_sidelined)
        self.assertFalse(cards['Alice Deck 4'].badges[0].is_featured)
        self.assertFalse(cards['Alice Deck 5'].is_sidelined)
        self.assertTrue(cards['Alice Deck 5'].badges[0].is_featured)

    def test_session_without_games_sidelines_nothing(self):
        template = self.make_template(self.alice, 'submit:3', 'ban:1')
        session = self.start_session(template, self.alice, self.bob)
        self.submit_both(session, self.alice_decks[:3], self.bob_decks[:3])
        self.pick(session, HOST, self.bob_decks[0])
        self.pick(session, GUEST, self.alice_decks[0])
        view = build_session_view(session, self.alice)
        self.assertTrue(view.is_finished)
        self.assertEqual(view.featured_games, [])
        self.assertFalse(any(card.is_sidelined for card in self.cards_by_deck_name(view).values()))


@override_settings(STORAGES=SIMPLE_STORAGES, PASSWORD_HASHERS=FAST_PASSWORD_HASHERS)
class ExchangeFlowTests(TradeSecretsTestMixin, TestCase):
    def setUp(self):
        self.alice = self.make_user('alice')
        self.bob = self.make_user('bob')
        self.alice_decks = self.make_decks(2, 'Alice')
        self.bob_decks = self.make_decks(2, 'Bob')
        self.session = self.start_session(self.system_template('exchange'), self.alice, self.bob)
        self.submit_both(self.session, self.alice_decks, self.bob_decks)
        self.pick(self.session, HOST, self.bob_decks[0])
        self.pick(self.session, GUEST, self.alice_decks[0])

    def phase(self):
        return engine.phase(self.session.build_engine_state(), True)

    def test_steal_swaps_one_deck_each(self):
        state = self.session.build_engine_state()
        self.assertEqual(
            sorted(state.decks_held_by(HOST), key=lambda deck: deck.id),
            sorted([state.decks[self.session_deck_id(self.session, deck)]
                    for deck in (self.alice_decks[1], self.bob_decks[0])], key=lambda deck: deck.id))

    def test_winning_with_both_decks_ends_two_nothing(self):
        self.pick(self.session, HOST, self.bob_decks[0])
        self.pick(self.session, GUEST, self.bob_decks[1])
        self.session.record_result(self.alice, 2, HOST)
        self.pick(self.session, HOST, self.alice_decks[1])
        self.pick(self.session, GUEST, self.bob_decks[1])
        self.session.record_result(self.alice, 3, HOST)
        self.assertEqual(self.phase(), engine.Phase.CONCLUDED)

    def test_split_games_go_to_a_third(self):
        self.pick(self.session, HOST, self.bob_decks[0])
        self.pick(self.session, GUEST, self.bob_decks[1])
        self.session.record_result(self.alice, 2, HOST)
        self.pick(self.session, GUEST, self.bob_decks[1])
        self.session.record_result(self.alice, 3, GUEST)
        self.assertEqual(self.session.revealed_step_count, 5)
        self.assertEqual(self.phase(), engine.Phase.COMPLETE)


@override_settings(STORAGES=SIMPLE_STORAGES, PASSWORD_HASHERS=FAST_PASSWORD_HASHERS)
class TemplateEditTests(SessionViewTestCase):
    def setUp(self):
        super().setUp()
        self.template = self.make_template(self.alice, 'submit:3', 'ban:1', 'play', name='Old Name')
        self.edit_url = reverse('trade_secrets:template-edit', args=[self.template.code])

    def test_owner_can_edit_name_and_description_but_not_steps(self):
        session = self.start_session(self.template, self.alice, self.bob)
        self.client.force_login(self.alice)
        self.assertContains(self.client.get(self.edit_url), 'value="Old Name"')
        response = self.client.post(self.edit_url, {
            'name': 'New Name', 'description': 'Fresh words',
            'steps-0-action': 'submit', 'steps-0-quantity': 6,
        })
        self.assertRedirects(response, reverse('trade_secrets:template-detail', args=[self.template.code]))
        self.template.refresh_from_db()
        self.assertEqual((self.template.name, self.template.description), ('New Name', 'Fresh words'))
        self.assertEqual([spec.quantity for spec in SessionTemplate.objects.get(
            pk=self.template.pk).step_specs], [3, 1, 1])
        self.assertContains(self.client.get(self.detail_url(session)), 'New Name')

    def test_name_is_required(self):
        self.client.force_login(self.alice)
        response = self.client.post(self.edit_url, {'name': '', 'description': ''})
        self.assertEqual(response.status_code, 200)
        self.template.refresh_from_db()
        self.assertEqual(self.template.name, 'Old Name')

    def test_only_owner_can_edit(self):
        self.template.set_visibility(SessionTemplate.Visibility.PUBLIC)
        self.client.force_login(self.bob)
        self.assertEqual(self.client.get(self.edit_url).status_code, 403)
        self.assertEqual(self.client.post(self.edit_url, {'name': 'Hijacked'}).status_code, 403)
        system_url = reverse('trade_secrets:template-edit', args=[self.system_template('triad').code])
        self.client.force_login(self.alice)
        self.assertEqual(self.client.get(system_url).status_code, 403)

    def test_detail_offers_edit_to_owner_only(self):
        self.template.set_visibility(SessionTemplate.Visibility.PUBLIC)
        self.client.force_login(self.alice)
        detail_url = reverse('trade_secrets:template-detail', args=[self.template.code])
        self.assertContains(self.client.get(detail_url), 'Edit details')
        self.client.force_login(self.bob)
        self.assertNotContains(self.client.get(detail_url), 'Edit details')


@override_settings(STORAGES=SIMPLE_STORAGES, PASSWORD_HASHERS=FAST_PASSWORD_HASHERS)
class PreloadedSessionTests(SessionViewTestCase):
    def preloaded(self, decks):
        return PreloadedLineup(tuple(deck.id for deck in decks))

    def create_triad(self, lineups_by_seat):
        return Session.create_for_players(
            self.system_template('triad'), self.alice, self.bob, lineups_by_seat)

    def test_both_lineups_complete_the_decks_step(self):
        session = self.create_triad({
            HOST: self.preloaded(self.alice_decks[:3]),
            GUEST: self.preloaded(self.bob_decks[:3]),
        })

        view = build_session_view(session, self.alice)
        self.assertEqual(session.guest, self.bob)
        self.assertEqual(session.revealed_step_count, 1)
        self.assertEqual(view.phase, Phase.SELECTING)
        self.assertFalse(view.shows_share_card)
        self.assertTrue(view.rail[0].is_done)

    def test_each_seat_is_recorded_as_submitting_its_own_decks(self):
        session = self.create_triad({
            HOST: self.preloaded(self.alice_decks[:3]),
            GUEST: self.preloaded(self.bob_decks[:3]),
        })

        self.assertEqual(session.submissions.get(seat=HOST).submitted_by, self.alice)
        self.assertEqual(session.submissions.get(seat=GUEST).submitted_by, self.bob)
        self.assertCountEqual(
            session.decks.filter(seat=GUEST).values_list('deck_id', flat=True),
            [deck.id for deck in self.bob_decks[:3]])

    def test_one_lineup_keeps_it_hidden_until_the_other_seat_submits(self):
        session = self.create_triad({HOST: self.preloaded(self.alice_decks[:3])})
        self.client.force_login(self.bob)

        response = self.client.get(self.detail_url(session))

        self.assertEqual(session.revealed_step_count, 0)
        self.assertEqual(build_session_view(session, self.alice).action_state, 'submit-decks-locked')
        self.assertEqual(build_session_view(session, self.bob).action_state, 'submit-decks')
        self.assertNotContains(response, 'Alice Deck 1')
        self.assertNotContains(response, 'Invite your opponent')

    def test_no_lineups_starts_at_deck_submission_without_an_invite(self):
        session = self.create_triad({})

        view = build_session_view(session, self.alice)
        self.assertEqual(view.phase, Phase.SUBMITTING_DECKS)
        self.assertEqual(view.action_state, 'submit-decks')
        self.assertFalse(view.shows_share_card)

    def test_wrong_deck_count_creates_no_session(self):
        with self.assertRaises(ValidationError):
            self.create_triad({HOST: self.preloaded(self.alice_decks[:2])})

        self.assertFalse(Session.objects.exists())

    def test_private_archived_template_of_someone_else_can_be_used(self):
        template = self.make_template(self.carol, 'submit:3', 'play')
        template.archive()

        session = Session.create_for_players(template, self.alice, self.bob, {})

        self.assertEqual(session.template, template)


@override_settings(STORAGES=SIMPLE_STORAGES, PASSWORD_HASHERS=FAST_PASSWORD_HASHERS)
class SessionExportTests(HexadBo1Mixin, SessionViewTestCase):
    PARTICIPANTS = ('Player one', 'Player two')

    def export_row(self, session, participant_seats=(HOST, GUEST)):
        exporter = SessionExporter([session.template_id], [session], ';')
        headers = exporter.headers_for(session.template_id, 'TS', self.PARTICIPANTS)
        cells = exporter.cells_for(
            session, participant_seats,
            dict(zip(participant_seats, self.PARTICIPANTS)))
        self.assertEqual(len(headers), len(cells))
        self.assertEqual(len(headers), len(exporter.blank_cells_for(session.template_id)))
        return dict(zip(headers, cells))

    def joined_ids(self, decks):
        return ';'.join(str(deck.id) for deck in decks)

    def test_every_step_reports_what_each_seat_chose(self):
        session = self.start_hexad_bo1()
        self.ban_matchups(session, 4, 6)
        session.record_result(self.alice, 5, GUEST, 3, 2)

        row = self.export_row(session)

        self.assertEqual(row['TS Submit 6 (Player one)'], self.joined_ids(self.alice_decks))
        self.assertEqual(row['TS Submit 6 (Player two)'], self.joined_ids(self.bob_decks))
        self.assertEqual(row['TS Ban 1 (Player one)'], str(self.bob_decks[0].id))
        self.assertEqual(row['TS Safe (Player two)'], str(self.bob_decks[1].id))
        self.assertEqual(row['TS Ban 2 (Player two)'], str(self.alice_decks[2].id))
        self.assertEqual(row['TS Matchup 1 deck (Player one)'], str(self.alice_decks[3].id))
        self.assertEqual(row['TS Matchup 1 winner'], 'Banned')
        self.assertEqual(row['TS Matchup 2 deck (Player two)'], str(self.bob_decks[4].id))
        self.assertEqual(row['TS Matchup 2 winner'], 'Player two')
        self.assertEqual(row['TS Matchup 2 score (Player one)'], 3)
        self.assertEqual(row['TS Matchup 2 score (Player two)'], 2)
        self.assertEqual(row['TS Matchup 3 winner'], 'Banned')
        self.assertEqual(row['TS Ban matchup (Player one)'], 'Matchup 1')
        self.assertEqual(row['TS Ban matchup (Player two)'], 'Matchup 3')

    def test_columns_follow_the_given_seat_order(self):
        session = self.start_hexad_bo1()
        self.ban_matchups(session, 4, 6)
        session.record_result(self.alice, 5, GUEST, 3, 2)

        row = self.export_row(session, participant_seats=(GUEST, HOST))

        self.assertEqual(row['TS Submit 6 (Player one)'], self.joined_ids(self.bob_decks))
        self.assertEqual(row['TS Ban matchup (Player one)'], 'Matchup 3')
        self.assertEqual(row['TS Matchup 2 winner'], 'Player one')
        self.assertEqual(row['TS Matchup 2 score (Player one)'], 2)

    def test_unrevealed_steps_are_blank(self):
        session = self.started_triad()
        self.pick(session, HOST, self.bob_decks[0])

        row = self.export_row(session)

        self.assertEqual(row['TS Submit 3 (Player one)'], self.joined_ids(self.alice_decks[:3]))
        self.assertEqual(row['TS Ban (Player one)'], '')
        self.assertEqual(row['TS Game 1 deck (Player one)'], '')
        self.assertEqual(row['TS Game 1 winner'], '')

    def test_decks_stay_blank_until_both_seats_have_submitted(self):
        session = self.start_session(self.system_template('triad'), self.alice, self.bob)
        session.submit_decks(HOST, self.alice, [deck.id for deck in self.alice_decks[:3]])

        row = self.export_row(session)

        self.assertEqual(row['TS Submit 3 (Player one)'], '')

    def test_query_count_does_not_grow_with_sessions(self):
        first_session = self.start_hexad_bo1()
        with self.assertNumQueries(7):
            SessionExporter([first_session.template_id], [first_session], ';')

        sessions = [first_session, self.started_triad(), self.started_triad()]
        with self.assertNumQueries(7):
            SessionExporter({session.template_id for session in sessions}, sessions, ';')


@override_settings(STORAGES=SIMPLE_STORAGES, PASSWORD_HASHERS=FAST_PASSWORD_HASHERS)
class GameTypeTests(SessionViewTestCase):
    def start_single_game(self, game_type, *later_steps):
        specs = [
            StepSpec(0, 'submit', 3),
            StepSpec(1, 'play', 1, 'ineligible', game_type),
            *later_steps,
        ]
        template = SessionTemplate.create_with_steps(self.alice, f'{game_type} game', '', specs)
        session = self.start_session(template, self.alice, self.bob)
        self.submit_both(session, self.alice_decks[:3], self.bob_decks[:3])
        self.pick(session, HOST, self.alice_decks[0])
        self.pick(session, GUEST, self.bob_decks[0])
        return session

    def game_url(self, name, session):
        return reverse(f'trade_secrets:{name}', args=[session.code, 1])

    def featured_deck_names(self, game):
        return [[card.deck.name for card in seat.cards] for seat in game.seats]

    def test_seeded_play_steps_are_archon(self):
        game_types = set(
            SessionTemplate.objects.filter(owner__isnull=True).values_list('steps__game_type', flat=True))
        self.assertEqual(game_types, {GameType.ARCHON})

    def test_builder_saves_the_game_type_and_defaults_to_archon(self):
        self.client.force_login(self.alice)
        self.client.post(reverse('trade_secrets:template-create'), {
            'name': 'Mixed', 'builder_action': 'save',
            'steps-0-action': 'submit', 'steps-0-quantity': 3,
            'steps-1-action': 'play', 'steps-1-rule': 'eligible', 'steps-1-type': 'adaptive',
            'steps-2-action': 'play', 'steps-2-rule': 'eligible',
        })
        template = SessionTemplate.objects.get(owner=self.alice, name='Mixed')
        self.assertEqual(
            [step.game_type for step in template.steps.all()],
            [GameType.ARCHON, GameType.ADAPTIVE, GameType.ARCHON])

    def test_builder_offers_game_types(self):
        self.client.force_login(self.alice)
        response = self.client.get(reverse('trade_secrets:template-create'))
        for game_type in GameType.values:
            self.assertContains(response, f'name="steps-2-type" value="{game_type}"')

    def test_reversal_game_shows_the_deck_each_player_brought_and_keeps_its_label(self):
        session = self.start_single_game(GameType.REVERSAL)
        session.record_result(self.alice, 1, HOST)
        view = build_session_view(session, self.alice)
        self.assertEqual(self.featured_deck_names(view.featured_games[0]), [['Alice Deck 1'], ['Bob Deck 1']])
        self.assertEqual(view.featured_games[0].type_label, 'Reversal')
        self.assertEqual([card.badges for seat in view.featured_games[0].seats for card in seat.cards], [[], []])
        self.assertIn('Game 1 (Reversal): Alice Deck 1 (alice) vs Bob Deck 1 (bob) - alice won', view.summary_text)

    def test_reversal_win_counts_for_the_deck_the_winner_brought(self):
        specs = [
            StepSpec(0, 'submit', 3), StepSpec(1, 'play', 1, 'losing_only', GameType.REVERSAL),
            StepSpec(2, 'play', 1, 'losing_only')]
        template = SessionTemplate.create_with_steps(self.alice, 'Reversal series', '', specs)
        session = self.start_session(template, self.alice, self.bob)
        self.submit_both(session, self.alice_decks[:3], self.bob_decks[:3])
        self.pick(session, HOST, self.alice_decks[0])
        self.pick(session, GUEST, self.bob_decks[0])
        session.record_result(self.alice, 1, HOST)
        state = session.build_engine_state()
        self.assertTrue(state.decks[self.session_deck_id(session, self.alice_decks[0])].is_spent)
        self.assertFalse(state.decks[self.session_deck_id(session, self.bob_decks[0])].is_spent)

    def test_adaptive_game_is_played_like_archon_and_keeps_its_label(self):
        session = self.start_single_game(GameType.ADAPTIVE)
        session.record_result(self.alice, 1, HOST)
        view = build_session_view(session, self.alice)
        self.assertEqual(view.phase, Phase.COMPLETE)
        self.assertEqual(self.featured_deck_names(view.featured_games[0]), [['Alice Deck 1'], ['Bob Deck 1']])
        self.assertEqual(view.featured_games[0].type_label, 'Adaptive')
        self.assertIn('Game 1 (Adaptive): Alice Deck 1 (alice) vs Bob Deck 1 (bob) - alice won', view.summary_text)

    def test_adaptive_result_form_only_asks_for_the_winner_and_score(self):
        session = self.start_single_game(GameType.ADAPTIVE)
        self.client.force_login(self.alice)
        response = self.client.get(self.game_url('session-result', session))
        self.assertNotContains(response, 'Adaptive details')
        self.htmx_post(self.game_url('session-result', session), {'winner_seat': GUEST})
        self.assertEqual(session.results.get().winner_seat, GUEST)

    def test_other_game_is_presented_without_a_type_label(self):
        session = self.start_single_game(GameType.OTHER)
        view = build_session_view(session, self.alice)
        self.assertEqual(view.featured_games[0].type_label, '')
        self.assertEqual(view.history[-1].subtitle, '')
        self.assertIn('Game 1: Alice Deck 1 (alice) vs Bob Deck 1 (bob)', view.summary_text)
        self.client.force_login(self.alice)
        self.assertNotContains(self.client.get(self.detail_url(session)), 'ts-game__type')

    def test_labelled_game_shows_its_type_on_the_game_card(self):
        session = self.start_single_game(GameType.ADAPTIVE)
        self.client.force_login(self.alice)
        self.assertContains(self.client.get(self.detail_url(session)), 'ts-game__type">Adaptive<')

    def test_template_detail_names_the_game_type_unless_it_is_other(self):
        self.client.force_login(self.alice)
        adaptive_session = self.start_single_game(GameType.ADAPTIVE)
        other_session = self.start_single_game(GameType.OTHER)
        template_url = 'trade_secrets:template-detail'
        self.assertContains(
            self.client.get(reverse(template_url, args=[adaptive_session.template.code])), 'Adaptive game · ')
        self.assertNotContains(self.client.get(reverse(template_url, args=[other_session.template.code])), 'Other game')

    def test_no_game_type_gets_a_card_before_the_finish(self):
        for game_type in GameType.values:
            with self.subTest(game_type=game_type):
                session = self.start_single_game(game_type, StepSpec(2, 'play', 1, 'ineligible'))
                self.assertEqual(build_session_view(session, self.alice).featured_games, [])

    def test_export_adds_only_the_game_type_to_a_play_step(self):
        session = self.start_single_game(GameType.ADAPTIVE)
        session.record_result(self.alice, 1, GUEST)
        exporter = SessionExporter([session.template_id], [session], ';')
        headers = exporter.headers_for(session.template_id, 'TS', ('One', 'Two'))
        row = dict(zip(headers, exporter.cells_for(session, (HOST, GUEST), {HOST: 'One', GUEST: 'Two'})))
        self.assertEqual(headers[2:], [
            'TS Game 1 type', 'TS Game 1 deck (One)', 'TS Game 1 deck (Two)', 'TS Game 1 winner',
            'TS Game 1 score (One)', 'TS Game 1 score (Two)'])
        self.assertEqual(row['TS Game 1 type'], 'Adaptive')
        self.assertEqual(row['TS Game 1 deck (One)'], str(self.alice_decks[0].id))
        self.assertEqual(row['TS Game 1 deck (Two)'], str(self.bob_decks[0].id))
        self.assertEqual(row['TS Game 1 winner'], 'Two')

    def test_export_labels_other_games(self):
        session = self.start_single_game(GameType.OTHER)
        exporter = SessionExporter([session.template_id], [session], ';')
        headers = exporter.headers_for(session.template_id, 'TS', ('One', 'Two'))
        row = dict(zip(headers, exporter.cells_for(session, (HOST, GUEST), {HOST: 'One', GUEST: 'Two'})))
        self.assertEqual(row['TS Game 1 type'], 'Other')


@override_settings(STORAGES=SIMPLE_STORAGES, PASSWORD_HASHERS=FAST_PASSWORD_HASHERS)
class AutomaticPickTests(SessionViewTestCase):
    def start_tesla(self):
        specs = [
            StepSpec(0, 'submit', 1),
            StepSpec(1, 'play', 1, 'eligible', GameType.ARCHON),
            StepSpec(2, 'play', 1, 'eligible', GameType.REVERSAL),
        ]
        template = SessionTemplate.create_with_steps(self.alice, 'Tesla', '', specs)
        session = self.start_session(template, self.alice, self.bob)
        self.submit_both(session, self.alice_decks[:1], self.bob_decks[:1])
        return session

    def automatic_seats(self, session, step_order):
        return set(session.submissions.filter(
            step__order=step_order, is_automatic=True).values_list('seat', flat=True))

    def test_tesla_completes_as_soon_as_decks_are_in(self):
        session = self.start_tesla()
        view = build_session_view(session, self.alice)
        self.assertEqual(session.revealed_step_count, 3)
        self.assertEqual(view.phase, Phase.COMPLETE)
        self.assertEqual([game.label for game in view.featured_games], ['Game 1', 'Game 2'])
        self.assertEqual(self.automatic_seats(session, 1), {HOST, GUEST})
        self.assertIn('Game 2 (Reversal): Alice Deck 1 (alice) vs Bob Deck 1 (bob)', view.summary_text)

    def test_history_says_which_picks_were_automatic(self):
        session = self.start_tesla()
        self.client.force_login(self.alice)
        response = self.client.get(self.detail_url(session))
        self.assertContains(response, 'Only one choice each, so these were locked in automatically.', count=2)

    def test_real_choices_are_never_made_automatically(self):
        session = self.started_triad()
        self.assertEqual(session.revealed_step_count, 1)
        self.assertFalse(session.submissions.filter(is_automatic=True).exists())

    def test_only_the_player_without_a_choice_is_locked_in(self):
        template = self.make_template(self.alice, 'submit:2', 'play:losing_only', 'play:losing_only')
        session = self.start_session(template, self.alice, self.bob)
        self.submit_both(session, self.alice_decks[:2], self.bob_decks[:2])
        self.pick(session, HOST, self.alice_decks[0])
        self.pick(session, GUEST, self.bob_decks[0])
        session.record_result(self.alice, 1, HOST)
        self.assertEqual(self.automatic_seats(session, 2), {HOST})
        self.assertEqual(session.revealed_step_count, 2)
        self.pick(session, GUEST, self.bob_decks[1])
        self.assertEqual(session.revealed_step_count, 3)
        view = build_session_view(session, self.bob)
        self.assertEqual(
            view.history[-1].automatic_note, 'Only one choice for alice, so it was locked in automatically.')

    def test_automatic_pick_is_withdrawn_when_a_reset_restores_the_choice(self):
        template = self.make_template(self.alice, 'submit:2', 'play:losing_only', 'play:losing_only')
        session = self.start_session(template, self.alice, self.bob)
        self.submit_both(session, self.alice_decks[:2], self.bob_decks[:2])
        self.pick(session, HOST, self.alice_decks[0])
        self.pick(session, GUEST, self.bob_decks[0])
        session.record_result(self.alice, 1, HOST)
        self.assertEqual(self.automatic_seats(session, 2), {HOST})
        session.reset_result(1)
        self.assertFalse(session.submissions.filter(step__order=2).exists())

    def test_forced_bans_are_automatic_too(self):
        template = self.make_template(self.alice, 'submit:3', 'ban:1', 'ban:2')
        session = self.start_session(template, self.alice, self.bob)
        self.submit_both(session, self.alice_decks[:3], self.bob_decks[:3])
        self.pick(session, HOST, self.bob_decks[0])
        self.pick(session, GUEST, self.alice_decks[0])
        self.assertEqual(self.automatic_seats(session, 2), {HOST, GUEST})
        self.assertEqual(session.revealed_step_count, 3)

    def test_recording_a_result_keeps_later_automatic_games_that_still_stand(self):
        session = self.start_tesla()
        submission_ids = set(session.submissions.values_list('id', flat=True))
        session.record_result(self.alice, 1, HOST)
        self.assertEqual(session.revealed_step_count, 3)
        self.assertEqual(set(session.submissions.values_list('id', flat=True)), submission_ids)

    def test_automatic_picks_wait_for_a_blocking_result(self):
        template = self.make_template(self.alice, 'submit:1', 'play:losing_only', 'play:eligible')
        session = self.start_session(template, self.alice, self.bob)
        self.submit_both(session, self.alice_decks[:1], self.bob_decks[:1])
        self.assertEqual(session.revealed_step_count, 2)
        self.assertEqual(build_session_view(session, self.alice).phase, Phase.AWAITING_RESULT)


def drawing_the_last_candidate():
    return patch('trade_secrets.models.secrets.choice', side_effect=lambda candidates: candidates[-1])


@override_settings(STORAGES=SIMPLE_STORAGES, PASSWORD_HASHERS=FAST_PASSWORD_HASHERS)
class SampleSessionTests(HexadBo1Mixin, SessionViewTestCase):
    def start_sampled_hexad_bo1(self, host_ban, guest_ban):
        session = self.start_hexad_bo1('sample')
        with drawing_the_last_candidate() as choice:
            self.ban_matchups(session, host_ban, guest_ban)
        self.candidates_offered = choice.call_args.args[0]
        return session

    def test_same_ban_draws_one_of_the_two_remaining_matchups(self):
        session = self.start_sampled_hexad_bo1(5, 5)
        self.assertEqual(self.candidates_offered, [4, 6])
        self.assertEqual(session.revealed_step_count, 9)
        self.assertEqual(session.matchup_samples.get().matchup.order, 6)
        self.assertTrue(session.can_record_result(6))
        self.assertFalse(session.can_record_result(4))
        self.assertFalse(session.can_record_result(5))
        with self.assertRaises(ValidationError):
            session.record_result(self.alice, 4, HOST)

    def test_separate_bans_draw_the_only_remaining_matchup(self):
        session = self.start_sampled_hexad_bo1(4, 6)
        self.assertEqual(self.candidates_offered, [5])
        self.assertEqual(session.revealed_step_count, 9)
        self.assertTrue(session.can_record_result(5))

    def test_matchup_results_wait_for_the_sample(self):
        template = self.make_template(self.alice, 'submit:3', 'play', 'play', 'sample')
        session = self.start_session(template, self.alice, self.bob)
        self.submit_both(session, self.alice_decks[:3], self.bob_decks[:3])
        self.pick(session, HOST, self.alice_decks[0])
        self.pick(session, GUEST, self.bob_decks[0])
        self.assertFalse(session.can_record_result(1))
        with drawing_the_last_candidate():
            self.pick(session, HOST, self.alice_decks[1])
            self.pick(session, GUEST, self.bob_decks[1])
        self.assertEqual(session.revealed_step_count, 4)
        self.assertFalse(session.can_record_result(1))
        self.assertTrue(session.can_record_result(2))

    def test_draw_survives_recording_and_resetting_a_result(self):
        session = self.start_sampled_hexad_bo1(5, 5)
        with patch('trade_secrets.models.secrets.choice') as choice:
            session.record_result(self.alice, 6, HOST, 3, 1)
            session.record_result(self.bob, 6, GUEST, 1, 3)
            session.reset_result(6)
        choice.assert_not_called()
        self.assertEqual(session.revealed_step_count, 9)
        self.assertEqual(session.matchup_samples.get().matchup.order, 6)

    def test_only_the_drawn_matchup_counts_and_is_featured(self):
        session = self.start_sampled_hexad_bo1(5, 5)
        session.record_result(self.alice, 6, GUEST)
        view = build_session_view(session, self.alice)
        self.assertEqual([game.order for game in view.featured_games], [6])
        self.assertEqual(engine.games_won(session.build_engine_state()), {HOST: 0, GUEST: 1})

    def test_finished_page_shows_the_draw_to_every_viewer(self):
        session = self.start_sampled_hexad_bo1(5, 5)
        for user in (self.alice, self.bob, self.carol, None):
            self.client.logout()
            if user:
                self.client.force_login(user)
            response = self.client.get(self.detail_url(session))
            self.assertContains(response, 'Matchup drawn')
            self.assertContains(response, 'Matchup 3 was drawn at random')
            self.assertContains(response, 'Not drawn')
            self.assertContains(response, 'Play matchup 3 and record the result')

    def test_only_remaining_matchup_is_described_as_such(self):
        session = self.start_sampled_hexad_bo1(4, 6)
        self.client.force_login(self.alice)
        response = self.client.get(self.detail_url(session))
        self.assertContains(response, 'Matchup 2 was the only matchup left')
        self.assertNotContains(response, 'Not drawn')

    def test_export_reports_the_draw(self):
        session = self.start_sampled_hexad_bo1(5, 5)
        session.record_result(self.alice, 6, GUEST, 1, 3)
        exporter = SessionExporter([session.template_id], [session], ';')
        participants = ('Player one', 'Player two')
        headers = exporter.headers_for(session.template_id, 'TS', participants)
        cells = exporter.cells_for(session, (HOST, GUEST), dict(zip((HOST, GUEST), participants)))
        self.assertEqual(len(headers), len(cells))
        self.assertEqual(len(headers), len(exporter.blank_cells_for(session.template_id)))
        row = dict(zip(headers, cells))
        self.assertEqual(row['TS Sample'], 'Matchup 3')
        self.assertEqual(row['TS Matchup 1 winner'], 'Not drawn')
        self.assertEqual(row['TS Matchup 2 winner'], 'Banned')
        self.assertEqual(row['TS Matchup 3 winner'], 'Player two')

    def test_template_page_describes_the_sample_step(self):
        session = self.start_hexad_bo1('sample')
        self.client.force_login(self.alice)
        response = self.client.get(reverse('trade_secrets:template-detail', args=[session.template.code]))
        self.assertContains(response, 'drawn at random')

    def test_builder_adds_and_saves_sample(self):
        self.client.force_login(self.alice)
        steps = [('submit', 6, ''), ('play', 1, 'ineligible'), ('play', 1, 'ineligible')]
        data = {'name': 'Coin flip', 'description': '', 'builder_action': 'add:sample'}
        for index, (action, quantity, rule) in enumerate(steps):
            data.update({f'steps-{index}-action': action, f'steps-{index}-quantity': quantity,
                         f'steps-{index}-rule': rule})
        response = self.htmx_post(reverse('trade_secrets:template-create'), data)
        self.assertContains(response, 'value="sample"')
        self.assertContains(response, 'Matchups left to play: 1')
        data.update({'steps-3-action': 'sample', 'steps-3-quantity': 5, 'builder_action': 'save'})
        self.htmx_post(reverse('trade_secrets:template-create'), data)
        template = SessionTemplate.objects.get(owner=self.alice, name='Coin flip')
        self.assertEqual(template.step_specs[-1].action, 'sample')
        self.assertEqual(template.step_specs[-1].quantity, 1)


@override_settings(STORAGES=SIMPLE_STORAGES, PASSWORD_HASHERS=FAST_PASSWORD_HASHERS)
class CommunityTemplateTests(SessionViewTestCase):
    def setUp(self):
        super().setUp()
        self.home_url = reverse('trade_secrets:home')
        self.client.force_login(self.carol)

    def make_public_template(self, name, owner=None, deck_count=3):
        template = self.make_template(owner or self.alice, f'submit:{deck_count}', 'play', name=name)
        template.set_visibility(SessionTemplate.Visibility.PUBLIC)
        return template

    def listed_names(self, **query):
        response = self.client.get(self.home_url, query)
        return [row['template'].name for row in response.context['community_rows']]

    def test_ranked_by_joined_sessions_then_favorites_then_name(self):
        quiet = self.make_public_template('Quiet')
        self.make_public_template('Another')
        popular = self.make_public_template('Popular')
        abandoned = self.make_public_template('Zealously Started')
        for guest in [self.bob, self.carol]:
            self.start_session(popular, self.alice, guest)
        for _attempt in range(5):
            self.start_session(abandoned, self.alice)
        quiet.set_favorite(self.bob, True)
        self.assertEqual(self.listed_names(), ['Popular', 'Quiet', 'Another', 'Zealously Started'])

    def test_counts_do_not_multiply_each_other(self):
        template = self.make_public_template('Busy')
        for guest in [self.bob, self.carol]:
            self.start_session(template, self.alice, guest)
            template.set_favorite(guest, True)
        row = self.client.get(self.home_url).context['community_rows'][0]
        self.assertEqual((row['session_count'], row['favorite_count'], row['is_favorite']), (2, 2, True))

    def test_archived_and_standard_templates_are_left_out(self):
        self.make_public_template('Old').archive()
        self.make_public_template('Current')
        self.assertEqual(self.listed_names(), ['Current'])

    def test_filters_by_name_owner_decks_and_favorites(self):
        self.make_public_template('Triad Remix', self.alice, 3)
        favorite = self.make_public_template('Duo', self.bob, 2)
        favorite.set_favorite(self.carol, True)
        self.assertEqual(self.listed_names(q='remix'), ['Triad Remix'])
        self.assertEqual(self.listed_names(q='BOB'), ['Duo'])
        self.assertEqual(self.listed_names(decks='3'), ['Triad Remix'])
        self.assertEqual(self.listed_names(decks='1'), [])
        self.assertEqual(self.listed_names(decks='many'), ['Duo', 'Triad Remix'])
        self.assertEqual(self.listed_names(favorites='1'), ['Duo'])
        self.assertEqual(self.listed_names(favorites='1', decks='3'), [])

    def test_deck_filter_offers_only_deck_counts_in_use(self):
        self.make_public_template('Three', deck_count=3)
        self.make_public_template('Also Three', deck_count=3)
        self.make_public_template('Five', deck_count=5)
        self.make_template(self.alice, 'submit:6', 'play')
        response = self.client.get(self.home_url)
        self.assertEqual(list(response.context['community_deck_counts']), [3, 5])

    def test_pages_keep_filters(self):
        for number in range(21):
            self.make_public_template(f'Format {number:02}')
        self.assertEqual(len(self.listed_names()), 20)
        self.assertEqual(self.listed_names(page='2'), ['Format 20'])
        self.assertContains(self.client.get(self.home_url, {'q': 'format'}), '?page=2&amp;q=format')

    def test_query_count_does_not_grow_with_rows(self):
        self.make_public_template('First')
        with CaptureQueriesContext(connection) as single_row:
            self.client.get(self.home_url)
        for number in range(5):
            self.make_public_template(f'Format {number}', self.bob)
        with self.assertNumQueries(len(single_row)):
            self.client.get(self.home_url)

    def test_htmx_request_returns_only_results(self):
        self.make_public_template('Duo')
        response = self.client.get(self.home_url, HTTP_HX_REQUEST='true')
        self.assertContains(response, 'Duo')
        self.assertNotContains(response, 'Start a session')
        self.assertIn('HX-Request', response['Vary'])
        response = self.client.get(
            self.home_url, HTTP_HX_REQUEST='true', HTTP_HX_HISTORY_RESTORE_REQUEST='true')
        self.assertContains(response, 'Start a session')

    def test_empty_and_unmatched_states(self):
        self.assertContains(self.client.get(self.home_url), 'No community templates yet.')
        self.make_public_template('Duo')
        self.assertContains(self.client.get(self.home_url, {'q': 'zzz'}), 'No templates match your filters.')

    def test_signed_out_visitors_do_not_see_community_templates(self):
        self.make_public_template('Duo')
        self.client.logout()
        for headers in [{}, {'HTTP_HX_REQUEST': 'true'}]:
            self.assertNotContains(self.client.get(self.home_url, **headers), 'Duo')

    def test_deck_count_leads_the_steps(self):
        self.make_public_template('Duo', deck_count=2)
        response = self.client.get(self.home_url)
        self.assertContains(response, 'step-rail__marker--count" aria-hidden="true">2</span>')
        self.assertContains(response, 'title="2 decks"')


@override_settings(STORAGES=SIMPLE_STORAGES, PASSWORD_HASHERS=FAST_PASSWORD_HASHERS)
class TemplateFavoriteTests(SessionViewTestCase):
    def setUp(self):
        super().setUp()
        self.template = self.make_template(self.alice, 'submit:3', 'play', name='Shared Format')
        self.template.set_visibility(SessionTemplate.Visibility.PUBLIC)
        self.favorite_url = reverse('trade_secrets:template-favorite', args=[self.template.code])
        self.client.force_login(self.bob)

    def test_favoriting_is_idempotent_and_reversible(self):
        for _attempt in range(2):
            response = self.htmx_post(self.favorite_url, {'is_favorite': 'true'})
            self.assertContains(response, 'aria-pressed="true"')
            self.assertEqual(TemplateFavorite.objects.count(), 1)
        response = self.htmx_post(self.favorite_url, {'is_favorite': 'false'})
        self.assertContains(response, 'aria-pressed="false"')
        self.assertEqual(TemplateFavorite.objects.count(), 0)

    def test_plain_post_returns_to_the_template(self):
        response = self.client.post(self.favorite_url, {'is_favorite': 'true'})
        self.assertRedirects(response, reverse('trade_secrets:template-detail', args=[self.template.code]))

    def test_only_listed_templates_can_be_favorited(self):
        self.template.set_visibility(SessionTemplate.Visibility.UNLISTED)
        self.assertEqual(self.htmx_post(self.favorite_url, {'is_favorite': 'true'}).status_code, 403)
        self.template.set_visibility(SessionTemplate.Visibility.PRIVATE)
        self.assertEqual(self.htmx_post(self.favorite_url, {'is_favorite': 'true'}).status_code, 404)
        self.assertFalse(TemplateFavorite.objects.exists())

    def test_favorite_can_be_removed_after_archiving(self):
        self.template.set_favorite(self.bob, True)
        self.template.archive()
        self.htmx_post(self.favorite_url, {'is_favorite': 'false'})
        self.assertFalse(TemplateFavorite.objects.exists())

    def test_signed_out_visitor_is_sent_to_log_in(self):
        self.client.logout()
        self.assertIn('login', self.client.post(self.favorite_url, {'is_favorite': 'true'}).url)


@override_settings(STORAGES=SIMPLE_STORAGES, PASSWORD_HASHERS=FAST_PASSWORD_HASHERS)
class TemplateSuccessorTests(SessionViewTestCase):
    def setUp(self):
        super().setUp()
        self.old = self.make_shared_template('Old Format')
        self.new = self.make_shared_template('New Format')
        self.old.archive()

    def make_shared_template(self, name, owner=None):
        template = self.make_template(owner or self.alice, 'submit:3', 'play', name=name)
        template.set_visibility(SessionTemplate.Visibility.UNLISTED)
        return template

    def template_url(self, template):
        return reverse('trade_secrets:template-detail', args=[template.code])

    def choose_successor(self, template, successor):
        return self.client.post(
            reverse('trade_secrets:template-successor', args=[template.code]),
            {'successor': successor.pk if successor else ''})

    def test_owner_sets_and_clears_successor(self):
        self.client.force_login(self.alice)
        self.assertRedirects(self.choose_successor(self.old, self.new), self.template_url(self.old))
        self.old.refresh_from_db()
        self.assertEqual(self.old.successor, self.new)
        self.choose_successor(self.old, None)
        self.old.refresh_from_db()
        self.assertIsNone(self.old.successor)

    def test_standard_template_can_be_successor(self):
        self.client.force_login(self.alice)
        self.choose_successor(self.old, self.system_template('triad'))
        self.old.refresh_from_db()
        self.assertEqual(self.old.successor.system_key, 'triad')

    def test_unusable_templates_are_rejected(self):
        archived = self.make_shared_template('Also Old')
        archived.archive()
        self.client.force_login(self.alice)
        for successor in [self.old, archived, self.make_shared_template('Theirs', self.bob)]:
            self.choose_successor(self.old, successor)
            self.old.refresh_from_db()
            self.assertIsNone(self.old.successor)
            with self.assertRaises(ValidationError):
                self.old.set_successor(successor)

    def test_only_owner_can_choose_and_only_for_archived_templates(self):
        self.client.force_login(self.bob)
        self.assertEqual(self.choose_successor(self.old, self.new).status_code, 403)
        self.client.force_login(self.alice)
        self.assertEqual(self.choose_successor(self.new, self.system_template('triad')).status_code, 403)
        with self.assertRaises(ValidationError):
            self.new.set_successor(self.system_template('triad'))

    def test_visitor_is_pointed_to_the_successor(self):
        self.old.set_successor(self.new)
        self.client.force_login(self.bob)
        response = self.client.get(self.template_url(self.old))
        self.assertContains(response, 'alice replaced this template with')
        self.assertContains(response, self.template_url(self.new))
        self.assertNotContains(response, 'ts-successor__form')

    def test_visitor_skips_to_the_end_of_a_chain(self):
        newest = self.make_shared_template('Newest Format')
        self.old.set_successor(self.new)
        self.new.archive()
        self.assertIsNone(self.old.latest_successor_for(self.bob))
        self.new.set_successor(newest)
        self.assertEqual(self.old.latest_successor_for(self.bob), newest)

    def test_private_successor_is_hidden_from_visitors_and_flagged_to_owner(self):
        self.old.set_successor(self.new)
        self.new.set_visibility(SessionTemplate.Visibility.PRIVATE)
        self.client.force_login(self.bob)
        response = self.client.get(self.template_url(self.old))
        self.assertNotContains(response, 'New Format')
        self.assertContains(response, "This template is archived and can't start new sessions.")
        self.client.force_login(self.alice)
        self.assertContains(self.client.get(self.template_url(self.old)), 'New Format is private')

    def test_unarchiving_clears_the_successor(self):
        self.old.set_successor(self.new)
        self.old.unarchive()
        self.old.refresh_from_db()
        self.assertIsNone(self.old.successor)

    def test_loops_made_outside_the_site_do_not_hang(self):
        self.new.archive()
        SessionTemplate.objects.filter(pk=self.old.pk).update(successor=self.new)
        SessionTemplate.objects.filter(pk=self.new.pk).update(successor=self.old)
        self.old.refresh_from_db()
        self.assertIsNone(self.old.latest_successor())

    def test_deleting_the_successor_leaves_the_template(self):
        self.old.set_successor(self.new)
        self.new.delete()
        self.old.refresh_from_db()
        self.assertIsNone(self.old.successor)

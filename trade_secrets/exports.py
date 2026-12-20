from . import engine
from .engine import SEATS, Seat
from .models import MatchupSample, PlayResult, SessionDeck, StepSubmission, TemplateStep

BANNED_MATCHUP_CELL = 'Banned'
UNDRAWN_MATCHUP_CELL = 'Not drawn'
SAMPLE_COLUMN_COUNT = 1
PARTICIPANT_COUNT = len(SEATS)
PLAY_STEP_COLUMN_COUNT = 2 * PARTICIPANT_COUNT + 2


def load_step_specs_by_template_id(template_ids):
    step_specs_by_template_id = {template_id: [] for template_id in template_ids}
    steps = TemplateStep.objects.filter(template_id__in=template_ids).order_by('template_id', 'order')
    for step in steps:
        step_specs_by_template_id[step.template_id].append(step.to_spec())
    return step_specs_by_template_id


def get_step_headers(step_specs, column_prefix, participant_labels):
    headers = []
    for spec in step_specs:
        label = f'{column_prefix} {engine.step_label(step_specs, spec)}'
        if spec.is_play:
            headers.append(f'{label} type')
            headers.extend(f'{label} deck ({participant})' for participant in participant_labels)
            headers.append(f'{label} winner')
            headers.extend(f'{label} score ({participant})' for participant in participant_labels)
        elif spec.is_sample:
            headers.append(label)
        else:
            headers.extend(f'{label} ({participant})' for participant in participant_labels)
    return headers


class SessionExporter:
    def __init__(self, template_ids, sessions, selection_delimiter):
        self.selection_delimiter = selection_delimiter
        self.step_specs_by_template_id = load_step_specs_by_template_id(template_ids)
        session_ids = [session.id for session in sessions]
        self.submitted_deck_ids = self.load_submitted_deck_ids(session_ids)
        self.picks = {}
        self.banned_matchup_orders = {}
        self.load_submissions(sessions)
        self.drawn_matchup_orders = self.load_drawn_matchup_orders(session_ids)
        self.results = {
            (result.session_id, result.step.order): result
            for result in PlayResult.objects.filter(session_id__in=session_ids).select_related('step')
        }

    @staticmethod
    def load_submitted_deck_ids(session_ids):
        submitted_deck_ids = {}
        session_decks = SessionDeck.objects.filter(session_id__in=session_ids).order_by(
            'session_id', 'seat', 'sort_order').values_list('session_id', 'seat', 'deck_id')
        for session_id, seat, deck_id in session_decks:
            submitted_deck_ids.setdefault((session_id, seat), []).append(str(deck_id))
        return submitted_deck_ids

    @staticmethod
    def load_drawn_matchup_orders(session_ids):
        drawn_matchup_orders = {}
        samples = MatchupSample.objects.filter(session_id__in=session_ids).values_list(
            'session_id', 'step__order', 'matchup__order')
        for session_id, sample_order, matchup_order in samples:
            drawn_matchup_orders.setdefault(session_id, {})[sample_order] = matchup_order
        return drawn_matchup_orders

    def is_undrawn(self, session, spec):
        return any(
            sample_order > spec.order and matchup_order != spec.order
            for sample_order, matchup_order in self.drawn_matchup_orders.get(session.id, {}).items())

    def drawn_matchup_cell(self, session, spec):
        step_specs = self.step_specs_by_template_id.get(session.template_id, [])
        matchup_order = self.drawn_matchup_orders.get(session.id, {}).get(spec.order)
        if matchup_order is None:
            return ''
        return engine.game_label(step_specs, step_specs[matchup_order])

    def load_submissions(self, sessions):
        revealed_step_counts = {session.id: session.revealed_step_count for session in sessions}
        submissions = StepSubmission.objects.filter(
            session_id__in=revealed_step_counts
        ).select_related('step').prefetch_related('decks', 'matchups')
        for submission in submissions:
            if submission.step.order >= revealed_step_counts[submission.session_id]:
                continue
            step_specs = self.step_specs_by_template_id.get(submission.step.template_id, [])
            if submission.step.action == engine.Action.BAN_MATCHUP:
                matchup_orders = [matchup.order for matchup in submission.matchups.all()]
                self.banned_matchup_orders.setdefault(submission.session_id, set()).update(matchup_orders)
                picked = [engine.game_label(step_specs, step_specs[order]) for order in matchup_orders]
            else:
                picked = [str(session_deck.deck_id) for session_deck in submission.decks.all()]
            self.picks[(submission.session_id, submission.step.order, submission.seat)] = picked

    def headers_for(self, template_id, column_prefix, participant_labels):
        return get_step_headers(
            self.step_specs_by_template_id.get(template_id, []), column_prefix, participant_labels)

    def blank_cells_for(self, template_id):
        return [
            cell
            for spec in self.step_specs_by_template_id.get(template_id, [])
            for cell in self.blank_step_cells(spec)
        ]

    def cells_for(self, session, participant_seats, participant_names_by_seat):
        cells = []
        for spec in self.step_specs_by_template_id.get(session.template_id, []):
            if spec.order >= session.revealed_step_count:
                cells.extend(self.blank_step_cells(spec))
            elif spec.is_submit:
                cells.extend(
                    self.join(self.submitted_deck_ids.get((session.id, seat), []))
                    for seat in participant_seats)
            elif spec.is_play:
                cells.extend(self.play_cells(session, spec, participant_seats, participant_names_by_seat))
            elif spec.is_sample:
                cells.append(self.drawn_matchup_cell(session, spec))
            else:
                cells.extend(self.picked_cell(session, spec, seat) for seat in participant_seats)
        return cells

    @staticmethod
    def blank_step_cells(spec):
        if spec.is_play:
            return [''] * PLAY_STEP_COLUMN_COUNT
        if spec.is_sample:
            return [''] * SAMPLE_COLUMN_COUNT
        return [''] * PARTICIPANT_COUNT

    def join(self, values):
        return self.selection_delimiter.join(values)

    def picked_cell(self, session, spec, seat):
        return self.join(self.picks.get((session.id, spec.order, seat), []))

    def play_cells(self, session, spec, participant_seats, participant_names_by_seat):
        result = self.results.get((session.id, spec.order))
        if spec.order in self.banned_matchup_orders.get(session.id, ()):
            winner = BANNED_MATCHUP_CELL
        elif self.is_undrawn(session, spec):
            winner = UNDRAWN_MATCHUP_CELL
        elif result is not None:
            winner = participant_names_by_seat[result.winner_seat]
        else:
            winner = ''
        scores_by_seat = {
            Seat.HOST: result.host_score if result else None,
            Seat.GUEST: result.guest_score if result else None,
        }
        return [
            str(engine.GameType(spec.game_type).label),
            *(self.picked_cell(session, spec, seat) for seat in participant_seats),
            winner,
            *('' if scores_by_seat[seat] is None else scores_by_seat[seat] for seat in participant_seats),
        ]

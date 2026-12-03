from dataclasses import dataclass

from django.core.exceptions import NON_FIELD_ERRORS, PermissionDenied
from django.db import transaction
from django.db.models import Q

from .forms import (
    TIES_NOT_ALLOWED_MESSAGE, MatchResultForm, describe_missing_winner, infer_winner_from_scores
)
from .models import Match, MatchResult, Player, StagePlayer, TournamentActionLog
from .result_forms import build_result_response_form, is_result_response_form_valid, record_result_response


TOURNAMENT_CLOSED_MESSAGE = 'This tournament is closed. Match results can no longer be submitted by players.'
MATCH_ALREADY_REPORTED_MESSAGE = 'This match already has a result.'
RESULT_LOCKED_MESSAGE = 'This result can only be changed during its round. Ask an organizer to update it.'
BYE_CANNOT_BE_REPORTED_MESSAGE = 'Bye results are recorded automatically and cannot be reported.'
NO_ACTIVE_STAGE_MESSAGE = 'No active stage found.'
NO_ACTIVE_ROUND_MESSAGE = 'No active round found. Please create a round first.'
NOT_A_STAGE_PARTICIPANT_MESSAGE = 'You are not a participant in this stage.'
OPPONENT_REQUIRED_MESSAGE = 'Please select an opponent.'
INVALID_OPPONENT_MESSAGE = 'Invalid opponent selected.'
OPPONENT_OUTSIDE_POD_MESSAGE = 'You can only report matches against players in your pod.'
DUPLICATE_MATCH_MESSAGE = 'You already have a match against this opponent in this round.'
INVALID_WINNER_MESSAGE = 'Invalid winner selection.'
INVALID_SCORE_MESSAGE = 'Invalid score entered.'
NO_MATCH_MESSAGE = 'You don\'t have a match in the current round.'
NO_PENDING_MATCHES_MESSAGE = 'You don\'t have any unreported matches in this stage.'
NO_OPPONENTS_MESSAGE = 'There\'s no one left in your pod to report a match against this round.'

SELF_REPORTED_WINNER_ME = 'me'
SELF_REPORTED_WINNER_THEM = 'them'
SELF_REPORTED_WINNER_TIE = 'tie'


class ReportError(Exception):
    def __init__(self, error_messages, response_form=None, is_final=False):
        super().__init__('; '.join(error_messages))
        self.error_messages = error_messages
        self.response_form = response_form
        self.is_final = is_final


@dataclass
class ReportOutcome:
    result: MatchResult
    was_update: bool


def get_form_error_messages(form):
    error_messages = []
    for field_name, field_errors in form.errors.items():
        field = form.fields.get(field_name)
        field_label = (field.label if field and field.label else field_name.replace('_', ' ').capitalize())
        for field_error in field_errors:
            error_messages.append(
                field_error if field_name == NON_FIELD_ERRORS else f'{field_label}: {field_error}')
    return error_messages


def is_user_in_match(user, match):
    return any(
        stage_player and stage_player.player.user == user
        for stage_player in (match.player_one, match.player_two)
    )


def can_user_add_match(tournament, user):
    if tournament.is_user_admin(user):
        return True
    current_stage = tournament.get_current_stage()
    return bool(
        current_stage and
        current_stage.get_pairing_strategy().is_self_scheduled() and
        tournament.players.filter(user=user).exists()
    )


def find_current_round_match(current_round, reporter):
    return current_round.matches.filter(Q(player_one=reporter) | Q(player_two=reporter)).first()


def find_pending_matches(stage, reporter):
    return list(Match.objects.filter(
        Q(player_one=reporter) | Q(player_two=reporter),
        round__stage=stage,
        player_two__isnull=False,
        result__isnull=True,
    ).select_related('round', 'player_one__player', 'player_two__player').order_by('round__order', 'id'))


def find_opponent_in(match, reporter):
    return match.player_two if match.player_one_id == reporter.id else match.player_one


def describe_pending_match(match, reporter):
    return f'{find_opponent_in(match, reporter).player.get_display_name()} · Round {match.round.order}'


def find_available_opponents(stage, current_round, reporter):
    already_played_ids = set()
    for played_match in current_round.matches.filter(Q(player_one=reporter) | Q(player_two=reporter)):
        already_played_ids.update([played_match.player_one_id, played_match.player_two_id])
    candidates = stage.stage_players.filter(
        player__status=Player.PlayerStatus.ACTIVE
    ).exclude(id=reporter.id).exclude(id__in=already_played_ids).select_related('player__user')
    return [candidate for candidate in candidates if reporter.is_in_same_pod_as(candidate)]


def describe_winner(result):
    return result.winner.player.get_display_name() if result.winner else 'Tie'


def is_result_locked_for(match, is_admin):
    return match.has_result() and not is_admin and not match.is_in_current_round()


def can_user_edit_match(match, user):
    tournament = match.round.stage.tournament
    if tournament.is_user_admin(user):
        return True
    return is_user_in_match(user, match) and not tournament.is_closed


def update_result_form_answers(match, user, result_data):
    tournament = match.round.stage.tournament
    response_form = build_result_response_form(tournament, user, False, result_data)
    if response_form is None:
        raise ReportError([RESULT_LOCKED_MESSAGE], is_final=True)
    if not response_form.is_valid():
        raise ReportError([], response_form)

    with transaction.atomic():
        record_result_response(response_form, user, match.result, False)
        TournamentActionLog.objects.create(
            tournament=tournament,
            user=user,
            action_type=TournamentActionLog.ActionType.UPDATE_RESULT,
            description=f'Match result form answers updated: {describe_match_players(match)}'
        )

    return ReportOutcome(result=match.result, was_update=True)


def describe_match_players(match):
    return f'{match.player_one.player.get_display_name()} vs {match.player_two.player.get_display_name()}'


def report_paired_match_result(match, user, result_data):
    tournament = match.round.stage.tournament
    is_admin = tournament.is_user_admin(user)

    if not (is_admin or is_user_in_match(user, match)):
        raise PermissionDenied
    if tournament.is_closed and not is_admin:
        raise ReportError([TOURNAMENT_CLOSED_MESSAGE], is_final=True)
    if match.is_bye():
        raise ReportError([BYE_CANNOT_BE_REPORTED_MESSAGE])
    if is_result_locked_for(match, is_admin):
        return update_result_form_answers(match, user, result_data)

    form = MatchResultForm(result_data, match=match)
    response_form = build_result_response_form(tournament, user, is_admin, result_data)
    is_result_valid = form.is_valid()
    is_response_valid = is_result_response_form_valid(response_form)
    if not (is_result_valid and is_response_valid):
        raise ReportError(get_form_error_messages(form), response_form)

    with transaction.atomic():
        existing_result = getattr(match, 'result', None)
        if existing_result:
            result = form.save(commit=False)
            existing_result.winner = result.winner
            existing_result.player_one_score = result.player_one_score
            existing_result.player_two_score = result.player_two_score
            existing_result.save()
            result = existing_result
        else:
            result = form.save(commit=False)
            result.match = match
            result.save()

        record_result_response(response_form, user, result, is_admin)

        action_type = (TournamentActionLog.ActionType.REPORT_RESULT if not existing_result
                       else TournamentActionLog.ActionType.UPDATE_RESULT)
        TournamentActionLog.objects.create(
            tournament=tournament,
            user=user,
            action_type=action_type,
            description=f'Match result {"updated" if existing_result else "reported"}: {describe_winner(result)}'
        )

    return ReportOutcome(result=result, was_update=bool(existing_result))


def parse_self_reported_score(raw_score):
    if not raw_score:
        return None
    try:
        score = int(raw_score)
    except (ValueError, TypeError):
        raise ReportError([INVALID_SCORE_MESSAGE])
    if score < 0:
        raise ReportError([INVALID_SCORE_MESSAGE])
    return score


def find_self_reported_winner(winner_choice, stage, reporter, opponent, reporter_score, opponent_score):
    if not winner_choice:
        inferred_winner = infer_winner_from_scores(reporter, reporter_score, opponent, opponent_score)
        if inferred_winner is None:
            raise ReportError([describe_missing_winner(stage, reporter_score, opponent_score)])
        return inferred_winner
    if winner_choice == SELF_REPORTED_WINNER_ME:
        return reporter
    if winner_choice == SELF_REPORTED_WINNER_THEM:
        return opponent
    if winner_choice == SELF_REPORTED_WINNER_TIE:
        if not stage.are_ties_allowed:
            raise ReportError([TIES_NOT_ALLOWED_MESSAGE])
        return None
    raise ReportError([INVALID_WINNER_MESSAGE])


def report_self_scheduled_match_result(tournament, user, result_data):
    if not can_user_add_match(tournament, user):
        raise PermissionDenied
    if tournament.is_closed:
        raise ReportError([TOURNAMENT_CLOSED_MESSAGE])

    current_stage = tournament.get_current_stage()
    if not current_stage:
        raise ReportError([NO_ACTIVE_STAGE_MESSAGE])

    current_round = current_stage.get_current_round()
    if not current_round:
        raise ReportError([NO_ACTIVE_ROUND_MESSAGE])

    reporter = current_stage.stage_players.filter(player__user=user).first()
    if not reporter:
        raise ReportError([NOT_A_STAGE_PARTICIPANT_MESSAGE])

    opponent_id = result_data.get('opponent')
    if not opponent_id:
        raise ReportError([OPPONENT_REQUIRED_MESSAGE])

    try:
        opponent = current_stage.stage_players.get(id=opponent_id)
    except StagePlayer.DoesNotExist:
        raise ReportError([INVALID_OPPONENT_MESSAGE])

    if not reporter.is_in_same_pod_as(opponent):
        raise ReportError([OPPONENT_OUTSIDE_POD_MESSAGE])

    has_existing_match = current_round.matches.filter(
        Q(player_one=reporter, player_two=opponent) |
        Q(player_one=opponent, player_two=reporter)
    ).exists()
    if has_existing_match:
        raise ReportError([DUPLICATE_MATCH_MESSAGE])

    player_one_score = None
    player_two_score = None
    if current_stage.report_full_scores > 0:
        player_one_score = parse_self_reported_score(result_data.get('my_score', '').strip())
        player_two_score = parse_self_reported_score(result_data.get('their_score', '').strip())

    winner = find_self_reported_winner(
        result_data.get('winner'), current_stage, reporter, opponent, player_one_score, player_two_score)

    is_reporter_admin = tournament.is_user_admin(user)
    response_form = build_result_response_form(tournament, user, is_reporter_admin, result_data)
    if not is_result_response_form_valid(response_form):
        raise ReportError([], response_form)

    with transaction.atomic():
        match = Match.objects.create(
            round=current_round,
            player_one=reporter,
            player_two=opponent
        )
        result = MatchResult.objects.create(
            match=match,
            winner=winner,
            player_one_score=player_one_score,
            player_two_score=player_two_score
        )
        record_result_response(response_form, user, result, is_reporter_admin)
        TournamentActionLog.objects.create(
            tournament=tournament,
            user=user,
            action_type=TournamentActionLog.ActionType.CREATE_ROUND,
            description=f'Player reported match result: {reporter.player.get_display_name()} vs {opponent.player.get_display_name()} in {current_round.stage.name} Round {current_round.order}'
        )

    return ReportOutcome(result=result, was_update=False)

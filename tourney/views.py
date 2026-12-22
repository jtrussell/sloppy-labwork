from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import transaction, IntegrityError
from django.db import models
from django.db.models import Q, F, Case, Count, When, Value, IntegerField, OuterRef, Subquery
from django.db.models.functions import Coalesce
from django.http import Http404, HttpResponse, HttpResponseNotAllowed, HttpResponseRedirect
from django.shortcuts import render, get_object_or_404
from django.urls import reverse
from django.views.decorators.http import require_POST, require_GET, require_http_methods
from django.utils.html import format_html
from django.utils.text import slugify
from django.utils.translation import gettext_lazy as _
from django_htmx.http import reswap, retarget
import json
import re
from urllib.parse import urlparse, parse_qs, urlencode

from .models import (
    Tournament, Player, TournamentAdmin, Stage, StagePlayer, Round,
    Match, MatchResult, TournamentActionLog, StandingCalculator,
    get_pairing_strategy, get_available_ranking_criteria,
    get_ordered_criteria_display, MAXIMUM_PODS_PER_STAGE, ALL_PODS_FILTER
)
from .forms import (
    COPY_SOURCE_RESULT_FORM, TournamentForm, PlayerForm, EditPlayerForm, StageForm,
    PlayerRegistrationForm, AddMatchForm, SelectPlaygroupForm, TournamentExportForm
)
from .result_forms import (
    build_report_dialog_context, build_result_form_picker_context, build_result_response_form,
    build_saved_result_response_form, copy_result_form_for_tournament, get_active_result_form,
    RESULT_FORM_INLINE_ERROR_MESSAGE, get_result_report_error_message
)
from .reporting import (
    BYE_CANNOT_BE_REPORTED_MESSAGE, NO_ACTIVE_ROUND_MESSAGE, NO_ACTIVE_STAGE_MESSAGE, NO_MATCH_MESSAGE,
    NO_OPPONENTS_MESSAGE, NO_PENDING_MATCHES_MESSAGE, NOT_A_STAGE_PARTICIPANT_MESSAGE, RESULT_LOCKED_MESSAGE,
    SELF_REPORTED_WINNER_TIE, TOURNAMENT_CLOSED_MESSAGE, ReportError, can_user_add_match, can_user_edit_match,
    describe_winner, find_available_opponents, find_current_round_match, find_opponent_in, find_pending_matches,
    is_result_locked_for, is_user_in_match, report_paired_match_result, report_self_scheduled_match_result
)
from .exports import write_matches_csv
from .lineups import build_registration_lineup_context
from .match_sessions import get_or_create_match_session
from .round_robin_completion import (
    MISSING_MATCH_FIELD_NAME, create_selected_missing_matches, find_planned_missing_matches,
    group_planned_matches_by_pod
)
from .session_reports import (
    TIE_WINNER_VALUE, ReportValues, build_player_slots, build_report_panel, build_self_scheduled_slots,
    can_user_report_from_session, choose_prefilled_values, describe_prefill_source, describe_result,
    does_stage_report_scores, get_reported_result, get_reported_values, parse_submitted_values,
    summarize_session_outcome
)
from pmc.models import Playgroup, Event, EventResult, PlaygroupEvent, RankingPointsService
from trade_secrets.deck_sources import build_deck_source_form, get_deck_source_errors


def is_tournament_admin(view_func):
    def wrapper(request, tournament_code, *args, **kwargs):
        tournament = get_object_or_404(Tournament, code=tournament_code)
        if not tournament.is_user_admin(request.user):
            raise PermissionDenied
        return view_func(request, tournament_code, *args, **kwargs)
    return wrapper


def is_tournament_admin_or_player(view_func):
    def wrapper(request, tournament_code, *args, **kwargs):
        tournament = get_object_or_404(Tournament, code=tournament_code)
        if not (tournament.is_user_admin(request.user) or
                tournament.players.filter(user=request.user).exists()):
            raise PermissionDenied
        return view_func(request, tournament_code, *args, **kwargs)
    return wrapper


def can_add_match(view_func):
    def wrapper(request, tournament_code, *args, **kwargs):
        tournament = get_object_or_404(Tournament, code=tournament_code)
        if can_user_add_match(tournament, request.user):
            return view_func(request, tournament_code, *args, **kwargs)
        raise PermissionDenied
    return wrapper


def redirect_to(request, url):
    """Redirect to a URL, using HTMX if available."""
    if request.htmx:
        resp = HttpResponse(url)
        resp['HX-Redirect'] = url
        return resp
    return HttpResponseRedirect(url)


POD_PARAMETER = 'pod'
MY_MATCHES_PARAMETER = 'mine'
MY_MATCHES_FILTER = '1'
MATCH_FILTER_PARAMETERS = (POD_PARAMETER, MY_MATCHES_PARAMETER)


def get_matches_url(request, tournament):
    matches_url = reverse('tourney:tourney-detail-matches',
                          kwargs={'tournament_code': tournament.code})
    current_url = request.htmx.current_url if request.htmx else None
    if not current_url:
        return matches_url

    current_query = parse_qs(urlparse(current_url).query)
    kept_filters = {
        parameter: current_query[parameter][0]
        for parameter in MATCH_FILTER_PARAMETERS if current_query.get(parameter)
    }
    if kept_filters:
        return f'{matches_url}?{urlencode(kept_filters)}'
    return matches_url


def is_showing_only_my_matches(request, player):
    return player is not None and request.GET.get(MY_MATCHES_PARAMETER) == MY_MATCHES_FILTER


def is_match_played_by(match, player):
    return (match.player_one.player_id == player.id or
            (match.player_two is not None and match.player_two.player_id == player.id))


def number_matches(matches):
    return [{'match': match, 'number': number} for number, match in enumerate(matches, start=1)]


def keep_numbered_matches_played_by(numbered_matches, player):
    return [
        numbered_match for numbered_match in numbered_matches
        if is_match_played_by(numbered_match['match'], player)]


def keep_pod_groups_played_by(pod_groups, player):
    pod_groups_of_player = []
    for pod_group in pod_groups:
        numbered_matches = keep_numbered_matches_played_by(pod_group['numbered_matches'], player)
        if numbered_matches:
            pod_groups_of_player.append({**pod_group, 'numbered_matches': numbered_matches})
    return pod_groups_of_player


def get_selected_pod(request, stage, default_pod=None):
    if not stage or not stage.has_pods():
        return None

    requested_pod_slug = request.GET.get('pod')
    if requested_pod_slug == ALL_PODS_FILTER:
        return None
    if not requested_pod_slug:
        return default_pod
    return stage.pods.filter(slug=requested_pod_slug).first() or default_pod


def has_response_form_errors(response_form):
    return response_form is not None and response_form.is_bound and bool(response_form.errors)


def render_report_error(request, tournament, error_messages, response_form=None, redirect_url=None):
    if request.htmx:
        if has_response_form_errors(response_form):
            error_messages = [*error_messages, RESULT_FORM_INLINE_ERROR_MESSAGE]
        response = render(request, 'tourney/partials/report-dialog-errors.html', {
            'error_messages': error_messages,
            'response_form': response_form,
        })
        response['HX-Retarget'] = '#reportFeedback'
        response['HX-Reswap'] = 'innerHTML'
        return response
    if has_response_form_errors(response_form):
        error_messages = [*error_messages, get_result_report_error_message(response_form)]
    for error_message in error_messages:
        messages.error(request, error_message)
    return redirect_to(request, redirect_url or get_matches_url(request, tournament))


def render_rejected_report(request, tournament, report_error):
    tournament_home_url = reverse('tourney:tourney-detail-home', kwargs={'tournament_code': tournament.code})
    return render_report_error(
        request, tournament, report_error.error_messages, report_error.response_form,
        redirect_url=tournament_home_url if report_error.is_final else None)


def get_viewer_pod(stage, player):
    if not stage or not player or not stage.has_pods():
        return None

    viewer_stage_player = stage.stage_players.filter(
        player=player).select_related('pod').first()
    return viewer_stage_player.pod if viewer_stage_player else None


def get_lineup_settings_context(form):
    return {'lineup_settings_json': json.dumps(form.get_lineup_settings())}


def get_stage_pod_entries(stage, include_ids=True):
    if not stage:
        return []
    return [
        {'id': pod.id if include_ids else None, 'name': pod.name}
        for pod in stage.get_pods()
    ]


def get_pod_form_context(form, initial_pod_entries):
    shows_submitted_pods = (
        form.is_bound and form.pod_entries is not None and not form.has_rejected_pod_changes)
    pod_entries = form.pod_entries if shows_submitted_pods else initial_pod_entries
    return {
        'pod_entries_json': json.dumps(pod_entries),
        'maximum_pods': MAXIMUM_PODS_PER_STAGE,
    }


def sync_submitted_pods(stage, form):
    if form.pod_entries is not None:
        stage.sync_pods(form.pod_entries)


def get_seeding_target_stage(tournament):
    current_stage = tournament.get_current_stage()
    if current_stage and not current_stage.rounds.exists():
        return current_stage

    next_stage = tournament.get_next_stage()
    if next_stage and tournament.can_modify_next_stage_seeding():
        return next_stage

    return None


def get_pod_assignment_context(stage):
    active_stage_players = list(stage.stage_players.filter(
        player__status=Player.PlayerStatus.ACTIVE
    ).select_related('player').order_by('seed'))
    pods = list(stage.get_pods())

    pod_columns = [
        {
            'pod': pod,
            'stage_players': [sp for sp in active_stage_players if sp.pod_id == pod.id],
        }
        for pod in pods
    ]
    unassigned_stage_players = [
        sp for sp in active_stage_players if sp.pod_id is None]

    return {
        'pods': pods,
        'pod_columns': pod_columns,
        'unassigned_stage_players': unassigned_stage_players,
    }


def render_seeding_list(request, tournament, target_stage):
    context = {
        'tournament': tournament,
        'next_stage': target_stage,
    }
    if target_stage.has_pods():
        context.update(get_pod_assignment_context(target_stage))
        return render(request, 'tourney/partials/pod-assignment-list.html', context)

    context['stage_players'] = target_stage.stage_players.order_by('seed')
    return render(request, 'tourney/partials/seeding-list.html', context)


def get_manage_players_pod_context(tournament):
    current_stage = tournament.get_current_stage()
    if not current_stage or not current_stage.has_pods():
        return [], {}

    pod_id_by_player_id = dict(
        current_stage.stage_players.values_list('player_id', 'pod_id'))
    return list(current_stage.get_pods()), pod_id_by_player_id


def render_player_item(request, tournament, player):
    pods, pod_id_by_player_id = get_manage_players_pod_context(tournament)
    player.current_pod_id = pod_id_by_player_id.get(player.id)
    context = {
        'tournament': tournament,
        'player': player,
        'pods': pods,
        'required_deck_count': tournament.get_required_deck_count(),
    }
    return render(request, 'tourney/manage-players.html#player-item', context)


def is_match_in_pod(match, pod):
    return (match.player_one.pod_id == pod.id or
            (match.player_two is not None and match.player_two.pod_id == pod.id))


def group_matches_by_pod(matches, pods):
    pod_positions = {pod.id: position for position, pod in enumerate(pods)}
    pods_by_id = {pod.id: pod for pod in pods}

    matches_by_pod_id = {}
    for match in matches:
        matches_by_pod_id.setdefault(match.player_one.pod_id, []).append(match)

    ordered_pod_ids = sorted(
        matches_by_pod_id, key=lambda pod_id: pod_positions.get(pod_id, len(pods)))

    pod_groups = []
    match_number = 0
    for pod_id in ordered_pod_ids:
        numbered_matches = []
        for match in matches_by_pod_id[pod_id]:
            match_number += 1
            numbered_matches.append({'match': match, 'number': match_number})
        pod_groups.append({
            'pod': pods_by_id.get(pod_id),
            'numbered_matches': numbered_matches,
        })
    return pod_groups


MY_TOURNAMENTS_PREVIEW_SIZE = 10
TOURNAMENT_LIST_PAGE_SIZE = 20
TOURNAMENT_STATUS_FILTERS = {
    'registration': ('Open Registration', Q(is_closed=False, is_accepting_registrations=True)),
    'in_progress': ('In Progress', Q(is_closed=False, is_accepting_registrations=False)),
    'closed': ('Closed', Q(is_closed=True)),
}


def order_tournaments_by_status(tournaments):
    status_order = Case(
        When(is_closed=True, then=Value(2)),
        When(is_accepting_registrations=True, then=Value(1)),
        default=Value(0),
        output_field=IntegerField()
    )
    return tournaments.annotate(status_order=status_order).order_by('status_order', '-created_on', '-id')


def count_pending_matches_of(user):
    is_active_player_one = Q(
        player_one__player__user=user, player_one__player__status=Player.PlayerStatus.ACTIVE)
    is_active_player_two = Q(
        player_two__player__user=user, player_two__player__status=Player.PlayerStatus.ACTIVE)
    pending_match_counts = Match.objects.filter(
        is_active_player_one | is_active_player_two,
        round__stage__tournament=OuterRef('pk'),
        round__stage__tournament__is_closed=False,
        player_two__isnull=False,
        result__isnull=True,
    ).order_by().values('round__stage__tournament').annotate(total=Count('pk')).values('total')
    return Coalesce(Subquery(pending_match_counts, output_field=IntegerField()), Value(0))


def find_tournaments_user_plays_in(user):
    return order_tournaments_by_status(
        Tournament.objects.filter(players__user=user).annotate(
            pending_match_count=count_pending_matches_of(user)))


def find_tournaments_user_admins(user):
    return order_tournaments_by_status(Tournament.objects.filter(
        Q(owner=user) | Q(tournament_admins__user=user)).distinct())


@login_required
def my_tournaments(request):
    return render(request, 'tourney/my-tournaments.html', {
        'player_tournaments': find_tournaments_user_plays_in(
            request.user).filter(is_closed=False)[:MY_TOURNAMENTS_PREVIEW_SIZE],
        'admin_tournaments': find_tournaments_user_admins(
            request.user).filter(is_closed=False)[:MY_TOURNAMENTS_PREVIEW_SIZE],
    })


def render_filtered_tournament_list(request, tournaments, title, table_template, empty_message):
    search_query = request.GET.get('q', '').strip()
    selected_status = request.GET.get('status', '')
    if search_query:
        tournaments = tournaments.filter(name__icontains=search_query)
    if selected_status in TOURNAMENT_STATUS_FILTERS:
        _label, status_condition = TOURNAMENT_STATUS_FILTERS[selected_status]
        tournaments = tournaments.filter(status_condition)
    else:
        selected_status = ''

    return render(request, 'tourney/tournament-list.html', {
        'title': title,
        'table_template': table_template,
        'tournaments': Paginator(tournaments, TOURNAMENT_LIST_PAGE_SIZE).get_page(request.GET.get('page', 1)),
        'search_query': search_query,
        'selected_status': selected_status,
        'status_choices': [(value, label) for value, (label, _condition) in TOURNAMENT_STATUS_FILTERS.items()],
        'is_filtered': bool(search_query or selected_status),
        'empty_message': empty_message,
    })


@login_required
def tournaments_playing_in(request):
    return render_filtered_tournament_list(
        request, find_tournaments_user_plays_in(request.user),
        title="Tournaments I'm Playing In",
        table_template='tourney/partials/player-tournament-table.html',
        empty_message="You're not registered for any tournaments.")


@login_required
def tournaments_administering(request):
    return render_filtered_tournament_list(
        request, find_tournaments_user_admins(request.user),
        title='Tournaments I Admin',
        table_template='tourney/partials/admin-tournament-table.html',
        empty_message="You don't admin any tournaments yet.")


MINIMUM_PLAYERS_FOR_A_ROUND = 2


@login_required
def create_tournament(request):
    if request.method == 'POST':
        form = TournamentForm(request.POST, user=request.user)
        if form.is_valid():
            with transaction.atomic():
                tournament = form.save(commit=False)
                tournament.owner = request.user
                tournament.save()

                main_stage = tournament.create_initial_stage(
                    main_pairing_strategy=form.cleaned_data['main_pairing_strategy'],
                    main_max_players=form.cleaned_data['main_max_players'],
                    main_allow_ties=form.cleaned_data['main_allow_ties'],
                    main_score_reporting=form.cleaned_data['main_score_reporting'],
                    main_round_length=form.cleaned_data['main_round_length'],
                    main_drop_after_losses=form.cleaned_data['main_drop_after_losses']
                )

                ranking_criteria = form.get_ranking_criteria_from_post(
                    request.POST)
                main_stage.set_ranking_criteria(ranking_criteria)
                sync_submitted_pods(main_stage, form)

                if form.cleaned_data['enable_playoffs']:
                    tournament.create_playoff_stage(
                        max_players=form.cleaned_data['playoff_max_players'],
                        playoff_score_reporting=form.cleaned_data['playoff_score_reporting'],
                        playoff_round_length=form.cleaned_data['playoff_round_length']
                    )

                TournamentActionLog.objects.create(
                    tournament=tournament,
                    user=request.user,
                    action_type=TournamentActionLog.ActionType.CREATE_TOURNAMENT,
                    description=f'Tournament "{tournament.name}" created'
                )

            messages.success(
                request, f'Tournament "{tournament.name}" created successfully!')
            return redirect_to(request, reverse('tourney:tourney-detail-home', kwargs={'tournament_code': tournament.code}))
    else:
        form = TournamentForm(is_edit_mode=False, user=request.user)

    ordered_criteria_display = get_ordered_criteria_display()
    return render(request, 'tourney/tournament-form.html', {
        'form': form,
        'ordered_criteria_display': ordered_criteria_display,
        'ordered_criteria_json': json.dumps([
            {'key': c['key'], 'enabled': c['enabled']} for c in ordered_criteria_display
        ]),
        **get_pod_form_context(form, []),
        **get_lineup_settings_context(form),
        'result_form_picker': build_result_form_picker_context(form, request.user),
    })


@login_required
@is_tournament_admin
def edit_tournament(request, tournament_code):
    tournament = get_object_or_404(Tournament, code=tournament_code)

    if request.method == 'POST':
        form = TournamentForm(
            request.POST, instance=tournament, is_edit_mode=True, user=request.user)
        if form.is_valid():
            with transaction.atomic():
                form.save()

                main_stage = tournament.stages.filter(order=1).first()
                if main_stage:
                    main_stage.pairing_strategy = form.cleaned_data['main_pairing_strategy']
                    main_stage.max_players = form.cleaned_data['main_max_players']
                    main_stage.are_ties_allowed = form.cleaned_data['main_allow_ties']
                    main_stage.report_full_scores = form.cleaned_data['main_score_reporting']
                    main_stage.round_length_in_minutes = form.cleaned_data['main_round_length']
                    main_stage.drop_after_losses = form.cleaned_data['main_drop_after_losses']

                    ranking_criteria = form.get_ranking_criteria_from_post(
                        request.POST)
                    main_stage.set_ranking_criteria(ranking_criteria)

                    main_stage.save()
                    sync_submitted_pods(main_stage, form)
                else:
                    main_stage = tournament.create_initial_stage(
                        main_pairing_strategy=form.cleaned_data['main_pairing_strategy'],
                        main_max_players=form.cleaned_data['main_max_players'],
                        main_allow_ties=form.cleaned_data['main_allow_ties'],
                        main_score_reporting=form.cleaned_data['main_score_reporting'],
                        main_drop_after_losses=form.cleaned_data['main_drop_after_losses']
                    )

                    ranking_criteria = form.get_ranking_criteria_from_post(
                        request.POST)

                    main_stage.set_ranking_criteria(ranking_criteria)
                    sync_submitted_pods(main_stage, form)

                playoff_stage = tournament.stages.filter(order=2).first()
                if form.cleaned_data['enable_playoffs']:
                    if playoff_stage:
                        playoff_stage.max_players = form.cleaned_data['playoff_max_players']
                        playoff_stage.report_full_scores = form.cleaned_data['playoff_score_reporting']
                        playoff_stage.round_length_in_minutes = form.cleaned_data[
                            'playoff_round_length']
                        playoff_stage.save()
                    else:
                        tournament.create_playoff_stage(
                            max_players=form.cleaned_data['playoff_max_players'],
                            playoff_score_reporting=form.cleaned_data['playoff_score_reporting']
                        )
                elif playoff_stage:
                    playoff_stage.delete()

            messages.success(request, 'Tournament updated successfully!')
            return redirect_to(request, reverse('tourney:tourney-edit-tournament', kwargs={'tournament_code': tournament.code}))
    else:
        form = TournamentForm(instance=tournament, is_edit_mode=True, user=request.user)

    main_stage = tournament.stages.filter(order=1).first()
    current_criteria = []
    if main_stage:
        current_criteria = main_stage.get_ranking_criteria()

    ordered_criteria_display = get_ordered_criteria_display(current_criteria)
    context = {
        'form': form,
        'tournament': tournament,
        'ordered_criteria_display': ordered_criteria_display,
        'ordered_criteria_json': json.dumps([
            {'key': c['key'], 'enabled': c['enabled']} for c in ordered_criteria_display
        ]),
        **get_pod_form_context(form, get_stage_pod_entries(main_stage)),
        **get_lineup_settings_context(form),
        'result_form_picker': build_result_form_picker_context(form, request.user),
    }
    return render(request, 'tourney/tournament-form.html', context)


def get_registration_status_context(request, tournament, player, registration_form=None, **lineup_state):
    return {
        'tournament': tournament,
        'player': player,
        'is_player': player is not None,
        'is_active_player': player is not None and player.status == Player.PlayerStatus.ACTIVE,
        'is_dropped_player': player is not None and player.status == Player.PlayerStatus.DROPPED,
        'registration_form': registration_form or PlayerRegistrationForm(),
        **build_registration_lineup_context(tournament, request.user, player, **lineup_state),
    }


def render_registration_status(request, tournament, player, **form_state):
    return render(
        request, 'tourney/partials/tournament-detail-registration-status.html',
        get_registration_status_context(request, tournament, player, **form_state))


def get_tournament_base_context(request, tournament):
    current_stage = tournament.get_current_stage()
    current_round = current_stage.get_current_round() if current_stage else None

    is_admin = False
    player = None
    is_player = False
    is_active_player = False

    if request.user.is_authenticated:
        is_admin = tournament.is_user_admin(request.user)
        try:
            player = tournament.players.get(user=request.user)
            is_player = True
            is_active_player = player.status == Player.PlayerStatus.ACTIVE
        except Player.DoesNotExist:
            pass

    can_create_round = False
    can_start_next_stage = False
    can_start_current_stage = False
    next_stage = None
    if is_admin:
        can_create_round = tournament.can_create_round_in_current_stage()
        can_start_next_stage = tournament.can_start_next_stage()
        next_stage = tournament.get_next_stage()

        if current_stage and not current_stage.rounds.exists():
            can_start_current_stage = True
            can_create_round = False

        if current_stage:
            latest_round = current_stage.rounds.order_by('-order').first()

    pending_matches = []
    if request.user.is_authenticated and is_active_player:
        user_stage_players = StagePlayer.objects.filter(
            player__tournament=tournament,
            player__user=request.user,
            player__status=Player.PlayerStatus.ACTIVE
        )

        if user_stage_players.exists():
            pending_matches = Match.objects.filter(
                models.Q(player_one__in=user_stage_players) |
                models.Q(player_two__in=user_stage_players),
                result__isnull=True,
                player_two__isnull=False
            ).select_related(
                'round__stage',
                'player_one__player',
                'player_one__pod',
                'player_two__player',
                'trade_secrets_session__template'
            ).order_by('round__stage__order', 'round__order')

    active_timer = tournament.get_active_timer()
    timer_context = None
    if active_timer:
        timer_context = {
            'code': active_timer.code,
            'name': active_timer.name,
            'state': active_timer.get_state().value,
            'end_time_ms': int(active_timer.end_time.timestamp() * 1000) if active_timer.end_time else None,
            'pause_time_remaining_seconds': active_timer.pause_time_remaining_seconds,
        }

    default_timer_name = f'{tournament.name} - Round {current_round.order}' if current_round else f'{tournament.name} - Timer'
    default_timer_minutes = current_stage.round_length_in_minutes if current_stage and current_stage.round_length_in_minutes else 50

    current_stage_has_pods = bool(current_stage and current_stage.has_pods())
    current_stage_pods = list(
        current_stage.get_pods()) if current_stage_has_pods else []
    viewer_pod = get_viewer_pod(current_stage, player)
    default_pod = None if is_admin else viewer_pod
    requested_pod = request.GET.get('pod')
    pod_query_string = f'?{urlencode({"pod": requested_pod})}' if requested_pod else ''

    return {
        **get_registration_status_context(request, tournament, player),
        'stages': tournament.stages.all(),
        'is_admin': is_admin,
        'can_create_round': can_create_round,
        'can_start_next_stage': can_start_next_stage,
        'can_start_current_stage': can_start_current_stage,
        'next_stage': next_stage,
        'current_stage': current_stage,
        'current_round': current_round,
        'pending_matches': pending_matches,
        'user': request.user,
        'active_timer': active_timer,
        'timer_context': timer_context,
        'default_timer_name': default_timer_name,
        'default_timer_minutes': default_timer_minutes,
        'current_stage_has_pods': current_stage_has_pods,
        'current_stage_pods': current_stage_pods,
        'viewer_pod': viewer_pod,
        'default_pod': default_pod,
        'pod_query_string': pod_query_string,
        'all_pods_filter': ALL_PODS_FILTER,
        **build_report_dialog_context(
            tournament, request.user, is_admin, can_report_results=is_admin or is_player),
    }


def tournament_detail_matches(request, tournament_code):
    tournament = get_object_or_404(Tournament, code=tournament_code)
    context = get_tournament_base_context(request, tournament)
    context['current_tab'] = 'matches'

    current_stage = context['current_stage']
    selected_pod = get_selected_pod(request, current_stage, context['default_pod'])
    player = context['player']
    only_my_matches = is_showing_only_my_matches(request, player)

    stages = tournament.stages.order_by('-created_on')

    grouped_matches = []
    latest_round = None
    unmatched_players = []
    missing_match_count = 0

    for stage in stages:
        stage_pods = list(stage.get_pods()) if stage.has_pods() else []
        is_filtered_stage = stage == current_stage and selected_pod is not None
        stage_rounds = []
        for round_obj in stage.rounds.order_by('-order'):
            round_matches = list(round_obj.matches.select_related(
                'result', 'player_one__player', 'player_two__player', 'trade_secrets_session'))
            if not round_matches:
                continue

            if not latest_round and stage == current_stage:
                latest_round = round_obj

            if is_filtered_stage:
                round_matches = [
                    match for match in round_matches
                    if is_match_in_pod(match, selected_pod)]
                if not round_matches:
                    continue

            numbered_matches = number_matches(round_matches)
            pod_groups = (
                group_matches_by_pod(round_matches, stage_pods)
                if stage_pods and not is_filtered_stage else [])

            if only_my_matches:
                numbered_matches = keep_numbered_matches_played_by(numbered_matches, player)
                pod_groups = keep_pod_groups_played_by(pod_groups, player)
                if not numbered_matches:
                    continue

            stage_rounds.append({
                'round': round_obj,
                'matches': [numbered_match['match'] for numbered_match in numbered_matches],
                'numbered_matches': numbered_matches,
                'pod_groups': pod_groups,
            })

        if stage_rounds:
            grouped_matches.append({
                'stage': stage,
                'rounds': stage_rounds
            })

    if current_stage:
        stage_players = current_stage.stage_players.filter(
            player__status=Player.PlayerStatus.ACTIVE).select_related('player__user', 'pod')

        pairing_strategy = current_stage.get_pairing_strategy()
        if pairing_strategy.is_self_scheduled():
            unmatched_players = stage_players
        elif latest_round:
            matched_player_ids = set()
            for match in latest_round.matches.all():
                if match.player_one:
                    matched_player_ids.add(match.player_one.id)
                if match.player_two:
                    matched_player_ids.add(match.player_two.id)
            unmatched_players = stage_players.exclude(
                id__in=matched_player_ids)
        else:
            unmatched_players = stage_players

        if selected_pod:
            unmatched_players = unmatched_players.filter(pod=selected_pod)

        if context['is_admin']:
            missing_match_count = len(find_planned_missing_matches(current_stage))

    can_add_match = False
    can_report_result = False
    show_unmatched_players = True
    player_report_opponents = []
    if current_stage:
        pairing_strategy = current_stage.get_pairing_strategy()
        is_self_scheduled = pairing_strategy.is_self_scheduled()
        is_elimination_style = pairing_strategy.is_elimination_style()

        if request.user.is_authenticated:
            user_is_admin = tournament.is_user_admin(request.user)
            user_is_player = tournament.players.filter(
                user=request.user).exists()
            can_report_result = is_self_scheduled and user_is_player
            can_add_match = user_is_admin or can_report_result

        if can_report_result:
            player_report_opponents = get_player_report_opponents(
                current_stage, request.user)

        show_unmatched_players = not (
            is_elimination_style or is_self_scheduled
            or pairing_strategy.supports_missing_match_completion())

    unmatched_players_json = json.dumps([{
        'id': sp.id,
        'name': sp.player.get_display_name(),
        'userId': sp.player.user.id if sp.player.user else None,
        'podId': sp.pod_id,
    } for sp in unmatched_players])

    player_report_opponents_json = json.dumps([{
        'id': sp.id,
        'name': sp.player.get_display_name(),
    } for sp in player_report_opponents])

    context.update({
        'grouped_matches': grouped_matches,
        'latest_round': latest_round,
        'unmatched_players': unmatched_players,
        'unmatched_players_json': unmatched_players_json,
        'missing_match_count': missing_match_count,
        'player_report_opponents_json': player_report_opponents_json,
        'can_add_match': can_add_match,
        'can_report_result': can_report_result,
        'show_unmatched_players': show_unmatched_players,
        'selected_stage': current_stage,
        'selected_pod': selected_pod,
        'pod_switcher_url': reverse('tourney:tourney-detail-matches', kwargs={'tournament_code': tournament.code}),
        'show_my_matches_toggle': player is not None,
        'only_my_matches': only_my_matches,
        'my_matches_parameter': MY_MATCHES_PARAMETER,
        'my_matches_filter': MY_MATCHES_FILTER,
    })

    if request.htmx:
        return render(request, 'tourney/partials/tournament-detail-matches-content.html', context)
    return render(request, 'tourney/tournament-detail-matches.html', context)


def get_player_report_opponents(stage, user):
    user_stage_player = stage.stage_players.filter(player__user=user).first()
    if not user_stage_player:
        return []

    opponents = stage.stage_players.filter(
        player__status=Player.PlayerStatus.ACTIVE
    ).exclude(id=user_stage_player.id).select_related('player__user')
    if stage.has_pods():
        opponents = opponents.filter(pod_id=user_stage_player.pod_id)
    return sorted(
        opponents, key=lambda stage_player: stage_player.player.get_display_name().casefold())


def tournament_detail_standings(request, tournament_code):
    tournament = get_object_or_404(Tournament, code=tournament_code)
    context = get_tournament_base_context(request, tournament)
    context['current_tab'] = 'standings'

    standings = []
    enabled_criteria = []
    selected_pod = get_selected_pod(
        request, context['current_stage'], context['default_pod'])
    if context['current_stage']:
        standings = StandingCalculator.get_tournament_standings(
            tournament, pod=selected_pod)
        enabled_criteria = context['current_stage'].get_enabled_ranking_criteria_objects(
        )

    context['standings'] = standings
    context['enabled_criteria'] = enabled_criteria
    context['selected_pod'] = selected_pod
    context['show_pod_column'] = context['current_stage_has_pods'] and not selected_pod
    context['pod_switcher_url'] = reverse(
        'tourney:tourney-detail-standings', kwargs={'tournament_code': tournament.code})

    if request.htmx:
        return render(request, 'tourney/partials/tournament-detail-standings-content.html', context)
    return render(request, 'tourney/tournament-detail-standings.html', context)


@login_required
@is_tournament_admin
def tournament_detail_admin(request, tournament_code):
    tournament = get_object_or_404(Tournament, code=tournament_code)
    context = get_tournament_base_context(request, tournament)
    context['current_tab'] = 'admin'

    logs = tournament.action_logs.select_related('user').order_by(
        '-created_on')[:100]
    context['tournament_logs'] = logs

    tournament_logs_json = json.dumps([{
        'date': log.created_on.strftime('%b %d, %Y %I:%M %p'),
        'user': log.user.username if log.user else 'System',
        'action': log.get_action_type_display(),
        'description': log.description or ''
    } for log in logs])
    context['tournament_logs_json'] = tournament_logs_json

    user_has_playgroup_staff_access = Playgroup.objects.filter(
        members__user=request.user,
        members__is_staff=True
    ).exists()
    context['user_has_playgroup_staff_access'] = user_has_playgroup_staff_access

    tournament_admins = tournament.tournament_admins.select_related(
        'user').order_by('created_on')
    context['tournament_admins'] = tournament_admins

    if request.htmx:
        return render(request, 'tourney/partials/tournament-detail-admin-content.html', context)
    return render(request, 'tourney/tournament-detail-admin.html', context)


@login_required
@require_POST
@is_tournament_admin
def add_tournament_admin(request, tournament_code):
    tournament = get_object_or_404(Tournament, code=tournament_code)

    username = request.POST.get('username', '').strip()
    if not username:
        messages.error(request, 'Username is required.')
        return redirect_to(request, reverse('tourney:tourney-tournament-detail-admin', kwargs={'tournament_code': tournament.code}))

    try:
        user = User.objects.get(username__iexact=username)
    except User.DoesNotExist:
        messages.error(request, f'User "{username}" not found.')
        return redirect_to(request, reverse('tourney:tourney-tournament-detail-admin', kwargs={'tournament_code': tournament.code}))

    if user == tournament.owner:
        messages.error(
            request, f'{user.username} is already the tournament owner.')
        return redirect_to(request, reverse('tourney:tourney-tournament-detail-admin', kwargs={'tournament_code': tournament.code}))

    if tournament.tournament_admins.filter(user=user).exists():
        messages.error(request, f'{user.username} is already an admin.')
        return redirect_to(request, reverse('tourney:tourney-tournament-detail-admin', kwargs={'tournament_code': tournament.code}))

    TournamentAdmin.objects.create(
        tournament=tournament,
        user=user
    )

    TournamentActionLog.objects.create(
        tournament=tournament,
        user=request.user,
        action_type=TournamentActionLog.ActionType.CREATE_TOURNAMENT,
        description=f'Added {user.username} as tournament admin'
    )

    messages.success(request, f'{user.username} added as tournament admin.')
    return redirect_to(request, reverse('tourney:tourney-tournament-detail-admin', kwargs={'tournament_code': tournament.code}))


@login_required
@require_POST
@is_tournament_admin
def remove_tournament_admin(request, tournament_code, admin_id):
    tournament = get_object_or_404(Tournament, code=tournament_code)
    tournament_admin = get_object_or_404(
        TournamentAdmin, id=admin_id, tournament=tournament)

    admin_username = tournament_admin.user.username if tournament_admin.user else 'Unknown'
    tournament_admin.delete()

    TournamentActionLog.objects.create(
        tournament=tournament,
        user=request.user,
        action_type=TournamentActionLog.ActionType.CREATE_TOURNAMENT,
        description=f'Removed {admin_username} as tournament admin'
    )

    messages.success(request, f'{admin_username} removed as tournament admin.')
    return redirect_to(request, reverse('tourney:tourney-tournament-detail-admin', kwargs={'tournament_code': tournament.code}))


@login_required
@is_tournament_admin
def manage_players(request, tournament_code):
    tournament = get_object_or_404(Tournament, code=tournament_code)

    if request.method == 'POST':
        action = request.POST.get('action')

        if action == 'add_player':
            form = PlayerForm(request.POST)
            if form.is_valid():
                try:
                    player = form.save(commit=False)
                    player.tournament = tournament
                    player.save()

                    current_stage = tournament.get_current_stage()
                    if current_stage:
                        current_stage.add_stage_player(player)

                    TournamentActionLog.objects.create(
                        tournament=tournament,
                        user=request.user,
                        action_type=TournamentActionLog.ActionType.ADD_PLAYER,
                        description=f'Added player {player.get_display_name()}'
                    )

                    messages.success(
                        request, f'Player {player.get_display_name()} added successfully!')
                except IntegrityError:
                    messages.error(
                        request, 'This player is already registered for this tournament.')

        elif action == 'drop_player':
            player_id = request.POST.get('player_id')
            player = get_object_or_404(
                Player, id=player_id, tournament=tournament)
            player.status = Player.PlayerStatus.DROPPED
            player.save()

            current_stage = tournament.get_current_stage()
            current_round = current_stage.get_current_round() if current_stage else None

            if current_round:
                stage_player = current_stage.stage_players.filter(
                    player=player).first()
                if stage_player:
                    incomplete_matches = current_round.matches.filter(
                        models.Q(player_one=stage_player) | models.Q(
                            player_two=stage_player),
                        result__isnull=True
                    )

                    for match in incomplete_matches:
                        opponent = match.player_two if match.player_one == stage_player else match.player_one
                        MatchResult.objects.create(
                            match=match,
                            winner=opponent
                        )

            TournamentActionLog.objects.create(
                tournament=tournament,
                user=request.user,
                action_type=TournamentActionLog.ActionType.DROP_PLAYER,
                description=f'Dropped player {player.get_display_name()}'
            )

            messages.success(
                request, f'Player {player.get_display_name()} dropped from tournament.')

            if request.htmx:
                return render_player_item(request, tournament, player)

        elif action == 'undrop_player':
            player_id = request.POST.get('player_id')
            player = get_object_or_404(
                Player, id=player_id, tournament=tournament)
            player.status = Player.PlayerStatus.ACTIVE
            player.save()

            TournamentActionLog.objects.create(
                tournament=tournament,
                user=request.user,
                action_type=TournamentActionLog.ActionType.UNDROP_PLAYER,
                description=f'Undropped player {player.get_display_name()}'
            )

            messages.success(
                request, f'Player {player.get_display_name()} re-added to tournament.')

            if request.htmx:
                return render_player_item(request, tournament, player)

        elif action == 'remove_player':
            player_id = request.POST.get('player_id')
            player = get_object_or_404(
                Player, id=player_id, tournament=tournament)

            stage_players = StagePlayer.objects.filter(player=player)
            has_match_results = Match.objects.filter(
                models.Q(player_one__in=stage_players) |
                models.Q(player_two__in=stage_players),
                result__isnull=False
            ).exists()

            if has_match_results:
                messages.error(
                    request, f'Cannot remove {player.get_display_name()} - player has recorded match results.')

                if request.htmx:
                    return render_player_item(request, tournament, player)
            else:
                player_name = player.get_display_name()
                player.delete()

                TournamentActionLog.objects.create(
                    tournament=tournament,
                    user=request.user,
                    action_type=TournamentActionLog.ActionType.ADD_PLAYER,
                    description=f'Removed player {player_name}'
                )

                messages.success(
                    request, f'Player {player_name} removed from tournament.')

                if request.htmx:
                    return HttpResponse('')

        elif action == 'move_player':
            player = get_object_or_404(
                Player, id=request.POST.get('player_id'), tournament=tournament)
            move_player_to_pod(request, tournament, player,
                               request.POST.get('pod_id', ''))

            if request.htmx:
                return render_player_item(request, tournament, player)

        return redirect_to(request, reverse('tourney:tourney-manage-players', kwargs={'tournament_code': tournament.code}))

    players = list(tournament.players.all().order_by('status', 'created_on').prefetch_related(
        'lineup_decks__deck__set'))
    pods, pod_id_by_player_id = get_manage_players_pod_context(tournament)
    for player in players:
        player.current_pod_id = pod_id_by_player_id.get(player.id)
    form = PlayerForm()

    staff_playgroups = Playgroup.objects.filter(
        members__user=request.user,
        members__is_staff=True
    )
    playgroup_usernames = User.objects.filter(
        playgroupmember__playgroup__in=staff_playgroups
    ).distinct().order_by('username').values_list('username', flat=True)

    context = {
        'tournament': tournament,
        'players': players,
        'pods': pods,
        'required_deck_count': tournament.get_required_deck_count(),
        'form': form,
        'playgroup_usernames': playgroup_usernames,
    }

    return render(request, 'tourney/manage-players.html', context)


def move_player_to_pod(request, tournament, player, pod_id):
    current_stage = tournament.get_current_stage()
    stage_player = None
    pod = None
    if current_stage and current_stage.has_pods() and pod_id.isdigit():
        stage_player = current_stage.stage_players.filter(player=player).first()
        pod = current_stage.pods.filter(id=pod_id).first()

    if not stage_player or not pod:
        messages.error(request, format_html(
            'Could not move {} to that pod.', player.get_display_name()))
        return

    stage_player.pod = pod
    stage_player.save(update_fields=['pod'])

    TournamentActionLog.objects.create(
        tournament=tournament,
        user=request.user,
        action_type=TournamentActionLog.ActionType.MOVE_PLAYER,
        description=f'Moved player {player.get_display_name()} to pod {pod.name}'
    )

    messages.success(request, format_html(
        '{} moved to {}.', player.get_display_name(), pod.name))


@login_required
@is_tournament_admin
def edit_player(request, tournament_code, player_id):
    tournament = get_object_or_404(Tournament, code=tournament_code)
    player = get_object_or_404(Player, id=player_id, tournament=tournament)

    if request.method == 'POST':
        form = EditPlayerForm(request.POST, instance=player)
        if form.is_valid():
            try:
                old_display_name = player.get_display_name()
                player = form.save()
                new_display_name = player.get_display_name()

                TournamentActionLog.objects.create(
                    tournament=tournament,
                    user=request.user,
                    action_type=TournamentActionLog.ActionType.ADD_PLAYER,
                    description=f'Edited player: {old_display_name} -> {new_display_name}'
                )

                messages.success(
                    request, f'Player {new_display_name} updated successfully!')
                return redirect_to(request, reverse('tourney:tourney-manage-players', kwargs={'tournament_code': tournament.code}))
            except IntegrityError:
                messages.error(
                    request, 'A player with this username or nickname already exists in this tournament.')
    else:
        form = EditPlayerForm(instance=player)

    staff_playgroups = Playgroup.objects.filter(
        members__user=request.user,
        members__is_staff=True
    )
    playgroup_usernames = User.objects.filter(
        playgroupmember__playgroup__in=staff_playgroups
    ).distinct().order_by('username').values_list('username', flat=True)

    context = {
        'tournament': tournament,
        'player': player,
        'form': form,
        'playgroup_usernames': playgroup_usernames,
    }
    return render(request, 'tourney/edit-player.html', context)


@login_required
@require_POST
def report_match_result(request, tournament_code, match_id):
    tournament = get_object_or_404(Tournament, code=tournament_code)
    match = get_object_or_404(
        Match, id=match_id, round__stage__tournament=tournament)

    try:
        outcome = report_paired_match_result(match, request.user, request.POST)
    except ReportError as report_error:
        return render_rejected_report(request, tournament, report_error)

    messages.success(
        request, f'Match result {"updated" if outcome.was_update else "reported"} successfully!')
    return redirect_to(request, get_matches_url(request, tournament))


@login_required
@require_POST
def open_match_session(request, tournament_code, match_id):
    tournament = get_object_or_404(Tournament, code=tournament_code)
    match = get_object_or_404(
        Match.objects.select_related('player_one__player__user', 'player_two__player__user'),
        id=match_id, round__stage__tournament=tournament)
    if not (tournament.is_user_admin(request.user) or is_user_in_match(request.user, match)):
        raise PermissionDenied

    session = get_or_create_match_session(tournament, match)
    if session is None:
        raise Http404
    return redirect_to(request, reverse('trade_secrets:session-detail', args=[session.code]))


def get_session_linked_match(tournament_code, match_id):
    return get_object_or_404(
        Match.objects.select_related(
            'round__stage__tournament', 'player_one__player__user', 'player_two__player__user',
            'trade_secrets_session__template', 'result__winner__player'),
        id=match_id, round__stage__tournament__code=tournament_code,
        trade_secrets_session__isnull=False, player_two__isnull=False)


def get_session_report_url(match):
    return reverse('tourney:tourney-session-report', args=[match.round.stage.tournament.code, match.id])


def render_session_report_panel(request, match):
    tournament = match.round.stage.tournament
    return render(request, 'tourney/partials/session-report-panel.html', {
        'tournament': tournament,
        'match': match,
        'panel': build_report_panel(match, request.user),
        'matches_url': reverse('tourney:tourney-detail-matches', kwargs={'tournament_code': tournament.code}),
        'report_url': get_session_report_url(match),
    })


def build_report_fields_context(request, stage, response_form, error_messages):
    tournament = stage.tournament
    return {
        'tournament': tournament,
        'shows_scores': does_stage_report_scores(stage),
        'allows_ties': stage.are_ties_allowed,
        'error_messages': error_messages,
        'is_admin': tournament.is_user_admin(request.user),
        'active_result_form': get_active_result_form(tournament),
        'response_form': response_form,
    }


def build_match_report_context(request, match, values, response_form, error_messages):
    reported_result = get_reported_result(match)
    return {
        **build_report_fields_context(request, match.round.stage, response_form, error_messages),
        'match': match,
        'player_slots': build_player_slots(match, values),
        'is_tie_selected': values.is_tie,
        'tie_winner_value': TIE_WINNER_VALUE,
        'reported_summary': describe_result(reported_result) if reported_result else '',
    }


def build_report_error_state(request, tournament, report_error):
    response_form = report_error.response_form or build_result_response_form(
        tournament, request.user, tournament.is_user_admin(request.user), request.POST)
    error_messages = report_error.error_messages
    if has_response_form_errors(response_form):
        error_messages = [*error_messages, RESULT_FORM_INLINE_ERROR_MESSAGE]
    return response_form, error_messages


def render_session_report_form(request, match, values, outcome, response_form, error_messages=()):
    template_name = 'tourney/session-report-form.html'
    if request.htmx:
        template_name += '#form'
    return render(request, template_name, {
        **build_match_report_context(request, match, values, response_form, error_messages),
        'session': match.trade_secrets_session,
        'report_url': get_session_report_url(match),
        'prefill_note': describe_prefill_source(match, outcome),
    })


@require_GET
def session_report_panel(request, tournament_code, match_id):
    return render_session_report_panel(request, get_session_linked_match(tournament_code, match_id))


@login_required
@require_http_methods(['GET', 'POST'])
def session_report(request, tournament_code, match_id):
    match = get_session_linked_match(tournament_code, match_id)
    tournament = match.round.stage.tournament
    if not can_user_report_from_session(match, request.user):
        raise PermissionDenied
    is_admin = tournament.is_user_admin(request.user)
    outcome = summarize_session_outcome(match)

    if request.method == 'GET':
        return render_session_report_form(
            request, match, choose_prefilled_values(match, outcome), outcome,
            build_saved_result_response_form(tournament, request.user, is_admin, match))

    try:
        report_paired_match_result(match, request.user, request.POST)
    except ReportError as report_error:
        response_form, error_messages = build_report_error_state(request, tournament, report_error)
        response = render_session_report_form(
            request, match, parse_submitted_values(match, request.POST), outcome,
            response_form, error_messages)
        if request.htmx:
            response['HX-Retarget'] = '#ts-dialog'
            response['HX-Reswap'] = 'innerHTML'
        return response

    messages.success(request, f'Result reported to {tournament.name}.')
    if request.htmx:
        return render_session_report_panel(request, get_session_linked_match(tournament_code, match_id))
    return HttpResponseRedirect(reverse('trade_secrets:session-detail', args=[match.trade_secrets_session.code]))


def get_reportable_match(tournament_code, match_id):
    return get_object_or_404(
        Match.objects.select_related(
            'round__stage__tournament', 'player_one__player__user', 'player_two__player__user',
            'result__winner__player'),
        id=match_id, round__stage__tournament__code=tournament_code)


def redirect_to_matches_with_error(request, tournament, error_messages):
    for error_message in error_messages:
        messages.error(request, error_message)
    return HttpResponseRedirect(get_matches_url(request, tournament))


def render_match_report_page(request, match, values, response_form, error_messages=()):
    tournament = match.round.stage.tournament
    return render(request, 'tourney/report-match.html', {
        **build_match_report_context(request, match, values, response_form, error_messages),
        'is_locked': is_result_locked_for(match, tournament.is_user_admin(request.user)),
        'locked_message': RESULT_LOCKED_MESSAGE,
        'matches_url': get_matches_url(request, tournament),
    })


@login_required
@require_http_methods(['GET', 'POST'])
def report_match_form(request, tournament_code, match_id):
    match = get_reportable_match(tournament_code, match_id)
    tournament = match.round.stage.tournament
    is_admin = tournament.is_user_admin(request.user)
    if not (is_admin or is_user_in_match(request.user, match)):
        raise PermissionDenied
    if match.is_bye():
        return redirect_to_matches_with_error(request, tournament, [BYE_CANNOT_BE_REPORTED_MESSAGE])
    if tournament.is_closed and not is_admin:
        return redirect_to_matches_with_error(request, tournament, [TOURNAMENT_CLOSED_MESSAGE])

    if request.method == 'GET':
        reported_result = get_reported_result(match)
        return render_match_report_page(
            request, match,
            get_reported_values(reported_result) if reported_result else ReportValues(),
            build_saved_result_response_form(tournament, request.user, is_admin, match))

    try:
        outcome = report_paired_match_result(match, request.user, request.POST)
    except ReportError as report_error:
        if report_error.is_final:
            return redirect_to_matches_with_error(request, tournament, report_error.error_messages)
        response_form, error_messages = build_report_error_state(request, tournament, report_error)
        return render_match_report_page(
            request, match, parse_submitted_values(match, request.POST), response_form, error_messages)

    messages.success(
        request, f'Match result {"updated" if outcome.was_update else "reported"} successfully!')
    return HttpResponseRedirect(get_matches_url(request, tournament))


def find_report_entry_problem(tournament, stage, current_round, reporter, is_admin):
    if not stage:
        return NO_ACTIVE_STAGE_MESSAGE
    if not current_round:
        return NO_ACTIVE_ROUND_MESSAGE
    if not reporter:
        return NOT_A_STAGE_PARTICIPANT_MESSAGE
    if tournament.is_closed and not is_admin:
        return TOURNAMENT_CLOSED_MESSAGE
    return None


def redirect_to_match_report_form(match):
    return HttpResponseRedirect(reverse(
        'tourney:tourney-report-match-form', args=[match.round.stage.tournament.code, match.id]))


def report_pending_match(request, tournament, stage, reporter):
    pending_matches = find_pending_matches(stage, reporter)
    if not pending_matches:
        return redirect_to_matches_with_error(request, tournament, [NO_PENDING_MATCHES_MESSAGE])
    if len(pending_matches) == 1:
        return redirect_to_match_report_form(pending_matches[0])
    return render(request, 'tourney/report-picker.html', {
        'tournament': tournament,
        'stage': stage,
        'pending_matches': [
            {'match': match, 'opponent': find_opponent_in(match, reporter)} for match in pending_matches
        ],
        'matches_url': get_matches_url(request, tournament),
    })


def render_self_scheduled_report_page(request, tournament, stage, current_round, reporter,
                                      response_form, error_messages=()):
    opponents = sorted(
        find_available_opponents(stage, current_round, reporter),
        key=lambda opponent: opponent.player.get_display_name().lower())
    return render(request, 'tourney/report-self-scheduled.html', {
        **build_report_fields_context(request, stage, response_form, error_messages),
        'stage': stage,
        'current_round': current_round,
        'opponents': opponents,
        'selected_opponent_id': request.POST.get('opponent', ''),
        'player_slots': build_self_scheduled_slots(request.POST),
        'is_tie_selected': request.POST.get('winner') == SELF_REPORTED_WINNER_TIE,
        'tie_winner_value': SELF_REPORTED_WINNER_TIE,
        'report_url': reverse('tourney:tourney-report', args=[tournament.code]),
        'matches_url': get_matches_url(request, tournament),
    })


def report_self_scheduled_match(request, tournament, stage, current_round, reporter):
    if request.method == 'GET':
        if not find_available_opponents(stage, current_round, reporter):
            return redirect_to_matches_with_error(request, tournament, [NO_OPPONENTS_MESSAGE])
        return render_self_scheduled_report_page(
            request, tournament, stage, current_round, reporter,
            build_result_response_form(tournament, request.user, tournament.is_user_admin(request.user)))

    try:
        outcome = report_self_scheduled_match_result(tournament, request.user, request.POST)
    except ReportError as report_error:
        response_form, error_messages = build_report_error_state(request, tournament, report_error)
        return render_self_scheduled_report_page(
            request, tournament, stage, current_round, reporter, response_form, error_messages)

    messages.success(
        request, f'Match result submitted successfully! Winner: {describe_winner(outcome.result)}')
    return HttpResponseRedirect(get_matches_url(request, tournament))


@login_required
@require_http_methods(['GET', 'POST'])
def report_entry(request, tournament_code):
    tournament = get_object_or_404(Tournament, code=tournament_code)
    stage = tournament.get_current_stage()
    current_round = stage.get_current_round() if stage else None
    reporter = stage.stage_players.filter(
        player__user=request.user).select_related('player').first() if stage else None
    entry_problem = find_report_entry_problem(
        tournament, stage, current_round, reporter, tournament.is_user_admin(request.user))
    if entry_problem:
        return redirect_to_matches_with_error(request, tournament, [entry_problem])

    pairing_strategy = stage.get_pairing_strategy()
    if pairing_strategy.is_self_scheduled():
        return report_self_scheduled_match(request, tournament, stage, current_round, reporter)
    if request.method != 'GET':
        return HttpResponseNotAllowed(['GET'])
    if pairing_strategy.lets_players_report_any_pending_match():
        return report_pending_match(request, tournament, stage, reporter)
    current_round_match = find_current_round_match(current_round, reporter)
    if current_round_match is None:
        return redirect_to_matches_with_error(request, tournament, [NO_MATCH_MESSAGE])
    return redirect_to_match_report_form(current_round_match)


@login_required
@require_GET
@is_tournament_admin
def export_matches_csv(request, tournament_code):
    tournament = get_object_or_404(Tournament, code=tournament_code)
    filename = slugify(tournament.name) or tournament.code
    response = HttpResponse(
        content_type='text/csv',
        headers={'Content-Disposition': f'attachment; filename="{filename}-matches.csv"'},
    )
    write_matches_csv(tournament, response)
    return response


@login_required
@require_GET
def saved_result_form_fields(request, tournament_code, match_id):
    tournament = get_object_or_404(Tournament, code=tournament_code)
    match = get_object_or_404(
        Match, id=match_id, round__stage__tournament=tournament)
    if not can_user_edit_match(match, request.user):
        raise PermissionDenied

    response_form = build_saved_result_response_form(
        tournament, request.user, tournament.is_user_admin(request.user), match)
    if response_form is None:
        raise Http404
    return render(request, 'ghostform/partials/response-fields.html', {'response_form': response_form})


@login_required
@require_POST
@is_tournament_admin
def create_round(request, tournament_code):
    tournament = get_object_or_404(Tournament, code=tournament_code)

    if not tournament.can_create_round_in_current_stage():
        messages.error(request, 'Cannot create new round at this time.')
        return redirect_to(request, get_matches_url(request, tournament))

    current_stage = tournament.get_current_stage()
    pairing_strategy = get_pairing_strategy(current_stage.pairing_strategy)

    with transaction.atomic():
        stage_players_at_loss_limit = current_stage.find_active_stage_players_at_loss_limit()
        remaining_player_count = (
            current_stage.get_active_stage_players().count() - len(stage_players_at_loss_limit))
        if stage_players_at_loss_limit and remaining_player_count < MINIMUM_PLAYERS_FOR_A_ROUND:
            messages.error(request, describe_loss_limit_refusal(current_stage))
            return redirect_to(request, get_matches_url(request, tournament))
        dropped_players = drop_players_at_loss_limit(
            current_stage, stage_players_at_loss_limit, request.user)

        next_order = (current_stage.rounds.aggregate(
            models.Max('order'))['order__max'] or 0) + 1
        new_round = Round.objects.create(
            stage=current_stage,
            order=next_order,
            round_length_in_minutes=current_stage.round_length_in_minutes
        )

        current_stage.cycle_random_tiebreakers()
        pairing_strategy.make_pairings_for_round(new_round)

        if new_round.round_length_in_minutes:
            tournament.create_round_timer(new_round, tournament.owner)

        TournamentActionLog.objects.create(
            tournament=tournament,
            user=request.user,
            action_type=TournamentActionLog.ActionType.CREATE_ROUND,
            description=f'Created round {next_order} in stage {current_stage.name}'
        )

    messages.success(
        request,
        f'Round {next_order} created successfully in {current_stage.name}!'
        + describe_loss_limit_drops(current_stage, dropped_players))

    return redirect_to(request, get_matches_url(request, tournament))


def describe_loss_count(loss_count):
    return f'{loss_count} loss{pluralize_es(loss_count)}'


def describe_loss_limit_refusal(stage):
    return (
        f'Dropping players with {describe_loss_count(stage.drop_after_losses)} or more would leave '
        'fewer than two players, so the round was not created and nobody was dropped.')


def describe_loss_limit_drops(stage, dropped_players):
    if not dropped_players:
        return ''
    dropped_names = ', '.join(player.get_display_name() for player in dropped_players)
    return f' Dropped with {describe_loss_count(stage.drop_after_losses)} or more: {dropped_names}.'


def drop_players_at_loss_limit(stage, stage_players_at_loss_limit, user):
    dropped_players = [stage_player.player for stage_player in stage_players_at_loss_limit]
    for player in dropped_players:
        player.status = Player.PlayerStatus.DROPPED
        player.save()
        TournamentActionLog.objects.create(
            tournament=stage.tournament,
            user=user,
            action_type=TournamentActionLog.ActionType.DROP_PLAYER,
            description=(
                f'Dropped player {player.get_display_name()} automatically with '
                f'{describe_loss_count(stage.drop_after_losses)} or more in {stage.name}')
        )
    return dropped_players


def render_missing_matches_dialog(request, tournament, current_stage, error_message=None):
    planned_matches = find_planned_missing_matches(current_stage)
    return render(request, 'tourney/partials/missing-matches-dialog.html', {
        'tournament': tournament,
        'pod_groups': group_planned_matches_by_pod(planned_matches),
        'has_pods': current_stage is not None and current_stage.has_pods(),
        'field_name': MISSING_MATCH_FIELD_NAME,
        'placement_description': (
            current_stage.get_pairing_strategy().missing_match_placement_description if planned_matches else ''),
        'error_message': error_message,
    })


def describe_missing_matches_outcome(created_count, skipped_count):
    outcome = f'Added {created_count} missing match{pluralize_es(created_count)}.'
    if skipped_count:
        outcome += f' Skipped {skipped_count} that changed since the list was opened.'
    return outcome


def pluralize_es(count):
    return '' if count == 1 else 'es'


@login_required
@require_http_methods(['GET', 'POST'])
@is_tournament_admin
def missing_matches(request, tournament_code):
    tournament = get_object_or_404(Tournament, code=tournament_code)
    current_stage = tournament.get_current_stage()

    if request.method == 'GET':
        return render_missing_matches_dialog(request, tournament, current_stage)

    selected_keys = request.POST.getlist(MISSING_MATCH_FIELD_NAME)
    if not selected_keys:
        response = render_missing_matches_dialog(
            request, tournament, current_stage, error_message='Select at least one match to add.')
        return reswap(retarget(response, '#dialog'), 'innerHTML')

    created_count, skipped_count = create_selected_missing_matches(
        current_stage, selected_keys, request.user)
    if created_count:
        messages.success(request, describe_missing_matches_outcome(created_count, skipped_count))
    else:
        messages.error(request, 'The selected matches changed since the list was opened. Nothing was added.')
    return redirect_to(request, get_matches_url(request, tournament))


@login_required
@require_POST
@is_tournament_admin
def prepare_stage_seeding(request, tournament_code):
    tournament = get_object_or_404(Tournament, code=tournament_code)

    if not tournament.can_start_next_stage():
        messages.error(request, 'Cannot start next stage at this time.')
        return redirect_to(request, reverse('tourney:tourney-detail-matches', kwargs={'tournament_code': tournament.code}))

    next_stage = tournament.get_next_stage()
    pairing_strategy = get_pairing_strategy(next_stage.pairing_strategy)

    if not pairing_strategy.is_seeding_required():
        try:
            with transaction.atomic():
                tournament.advance_to_next_stage()

                TournamentActionLog.objects.create(
                    tournament=tournament,
                    user=request.user,
                    action_type=TournamentActionLog.ActionType.ADVANCE_STAGE,
                    description=f'Started {next_stage.name} (no seeding required)'
                )

            messages.success(
                request, f'{next_stage.name} started successfully!')
            return redirect_to(request, reverse('tourney:tourney-detail-matches', kwargs={'tournament_code': tournament.code}))
        except ValueError as e:
            messages.error(request, str(e))
            return redirect_to(request, reverse('tourney:tourney-detail-matches', kwargs={'tournament_code': tournament.code}))

    try:
        with transaction.atomic():
            next_stage = tournament.prepare_next_stage_seeding()

            TournamentActionLog.objects.create(
                tournament=tournament,
                user=request.user,
                action_type=TournamentActionLog.ActionType.ADVANCE_STAGE,
                description=f'Prepared seeding for {next_stage.name}'
            )

        return redirect_to(request, reverse('tourney:tourney-confirm-seeding', kwargs={'tournament_code': tournament.code}))
    except ValueError as e:
        messages.error(request, str(e))
        return redirect_to(request, reverse('tourney:tourney-detail-matches', kwargs={'tournament_code': tournament.code}))


@login_required
@require_POST
@is_tournament_admin
def prepare_current_stage_seeding(request, tournament_code):
    tournament = get_object_or_404(Tournament, code=tournament_code)
    current_stage = tournament.get_current_stage()

    if not current_stage:
        messages.error(request, 'No current stage found.')
        return redirect_to(request, reverse('tourney:tourney-detail-matches', kwargs={'tournament_code': tournament.code}))

    if current_stage.rounds.exists():
        messages.error(request, 'Current stage already has rounds.')
        return redirect_to(request, reverse('tourney:tourney-detail-matches', kwargs={'tournament_code': tournament.code}))

    pairing_strategy = get_pairing_strategy(current_stage.pairing_strategy)

    if not current_stage.stage_players.exists():
        for i, player in enumerate(tournament.get_active_players()):
            StagePlayer.objects.create(
                player=player,
                stage=current_stage,
                seed=i + 1
            )

    if current_stage.has_pods():
        current_stage.assign_pods_before_start()

    if not pairing_strategy.is_seeding_required() and not current_stage.has_pods():
        try:
            closed_registrations = False
            with transaction.atomic():
                is_first_stage = not Round.objects.filter(
                    stage__tournament=tournament).exists()
                if (is_first_stage and
                    tournament.is_accepting_registrations and
                        pairing_strategy.closes_registration_on_start()):
                    tournament.is_accepting_registrations = False
                    tournament.save()
                    closed_registrations = True

                new_round = Round.objects.create(
                    stage=current_stage,
                    order=1,
                    round_length_in_minutes=current_stage.round_length_in_minutes
                )
                pairing_strategy.make_pairings_for_round(new_round)

                if new_round.round_length_in_minutes:
                    tournament.create_round_timer(new_round, tournament.owner)

                TournamentActionLog.objects.create(
                    tournament=tournament,
                    user=request.user,
                    action_type=TournamentActionLog.ActionType.ADVANCE_STAGE,
                    description=f'Started {current_stage.name} (no seeding required)'
                )

            success_message = f'{current_stage.name} started successfully!'
            if closed_registrations:
                success_message += ' Registrations are now closed.'
            messages.success(request, success_message)
            return redirect_to(request, reverse('tourney:tourney-detail-matches', kwargs={'tournament_code': tournament.code}))
        except ValueError as e:
            messages.error(request, str(e))
            return redirect_to(request, reverse('tourney:tourney-detail-matches', kwargs={'tournament_code': tournament.code}))

    try:
        with transaction.atomic():
            TournamentActionLog.objects.create(
                tournament=tournament,
                user=request.user,
                action_type=TournamentActionLog.ActionType.ADVANCE_STAGE,
                description=f'Prepared seeding for {current_stage.name}'
            )

        return redirect_to(request, reverse('tourney:tourney-confirm-seeding', kwargs={'tournament_code': tournament.code}))
    except ValueError as e:
        messages.error(request, str(e))
        return redirect_to(request, reverse('tourney:tourney-detail-matches', kwargs={'tournament_code': tournament.code}))


@login_required
@is_tournament_admin
def confirm_seeding(request, tournament_code):
    tournament = get_object_or_404(Tournament, code=tournament_code)
    current_stage = tournament.get_current_stage()
    next_stage = tournament.get_next_stage()

    if current_stage and not current_stage.rounds.exists():
        target_stage = current_stage
        stage_name = current_stage.name
    elif next_stage and tournament.can_modify_next_stage_seeding():
        target_stage = next_stage
        stage_name = next_stage.name
    else:
        messages.error(request, 'No stage available for seeding confirmation.')
        return redirect_to(request, reverse('tourney:tourney-detail-matches', kwargs={'tournament_code': tournament.code}))

    stage_players = target_stage.stage_players.order_by('seed')

    total_players = stage_players.count()
    max_players = target_stage.max_players
    players_advancing = min(
        max_players, total_players) if max_players else total_players
    all_players_advance = not max_players or max_players >= total_players

    has_pods = target_stage.has_pods()
    context = {
        'tournament': tournament,
        'next_stage': target_stage,
        'stage_players': stage_players,
        'is_current_stage': target_stage == current_stage,
        'total_players': total_players,
        'players_advancing': players_advancing,
        'all_players_advance': all_players_advance,
        'has_pods': has_pods,
    }
    if has_pods:
        context.update(get_pod_assignment_context(target_stage))

    return render(request, 'tourney/confirm-seeding.html', context)


@login_required
@require_POST
@is_tournament_admin
def update_seeding_order(request, tournament_code):
    tournament = get_object_or_404(Tournament, code=tournament_code)
    current_stage = tournament.get_current_stage()
    next_stage = tournament.get_next_stage()

    if current_stage and not current_stage.rounds.exists():
        target_stage = current_stage
    elif next_stage and tournament.can_modify_next_stage_seeding():
        target_stage = next_stage
    else:
        return HttpResponse(status=400)

    try:
        player_ids = request.POST.get('player_order', '').split(',')
        player_ids = [int(pid) for pid in player_ids if pid.strip()]

        with transaction.atomic():
            max_seed = target_stage.stage_players.aggregate(models.Max('seed'))[
                'seed__max'] or 0
            safe_increment = max(100, max_seed + 100)

            target_stage.stage_players.update(seed=F('seed') + safe_increment)

            for i, player_id in enumerate(player_ids):
                StagePlayer.objects.filter(
                    id=player_id,
                    stage=target_stage
                ).update(seed=i + 1)

        stage_players = target_stage.stage_players.order_by('seed')
        context = {
            'tournament': tournament,
            'next_stage': target_stage,
            'stage_players': stage_players,
        }

        return render(request, 'tourney/partials/seeding-list.html', context)
    except (ValueError, StagePlayer.DoesNotExist):
        return HttpResponse(status=400)


@login_required
@require_POST
@is_tournament_admin
def randomize_seeding(request, tournament_code):
    tournament = get_object_or_404(Tournament, code=tournament_code)
    target_stage = get_seeding_target_stage(tournament)
    if not target_stage:
        return HttpResponse(status=400)

    import random

    with transaction.atomic():
        stage_players = list(target_stage.stage_players.all())
        random.shuffle(stage_players)

        max_seed = target_stage.stage_players.aggregate(models.Max('seed'))[
            'seed__max'] or 0
        safe_increment = max(100, max_seed + 100)

        target_stage.stage_players.update(seed=F('seed') + safe_increment)

        for i, stage_player in enumerate(stage_players):
            stage_player.seed = i + 1
            stage_player.save()

        if target_stage.has_pods():
            target_stage.snake_stage_players_into_pods()

    return render_seeding_list(request, tournament, target_stage)


@login_required
@require_POST
@is_tournament_admin
def snake_pods_by_seed(request, tournament_code):
    tournament = get_object_or_404(Tournament, code=tournament_code)
    target_stage = get_seeding_target_stage(tournament)
    if not target_stage or not target_stage.has_pods():
        return HttpResponse(status=400)

    target_stage.snake_stage_players_into_pods()
    return render_seeding_list(request, tournament, target_stage)


@login_required
@require_POST
@is_tournament_admin
def update_pod_assignments(request, tournament_code):
    tournament = get_object_or_404(Tournament, code=tournament_code)
    target_stage = get_seeding_target_stage(tournament)
    if not target_stage or not target_stage.has_pods():
        return HttpResponse(status=400)

    try:
        stage_player_ids_by_pod_id = get_requested_pod_assignments(request.POST)
    except (ValueError, TypeError, KeyError, AttributeError):
        return HttpResponse(status=400)

    valid_pod_ids = set(target_stage.pods.values_list('id', flat=True))
    with transaction.atomic():
        for pod_id, stage_player_ids in stage_player_ids_by_pod_id.items():
            if pod_id not in valid_pod_ids:
                continue
            target_stage.stage_players.filter(
                id__in=stage_player_ids).update(pod_id=pod_id)

    return render_seeding_list(request, tournament, target_stage)


def get_requested_pod_assignments(post_data):
    if 'pod_assignments' in post_data:
        requested_assignments = json.loads(post_data['pod_assignments'])
        return {
            int(pod_id): [int(stage_player_id) for stage_player_id in stage_player_ids]
            for pod_id, stage_player_ids in requested_assignments.items()
        }

    return {int(post_data['pod_id']): [int(post_data['stage_player_id'])]}


@login_required
@require_POST
@is_tournament_admin
def start_next_stage(request, tournament_code):
    tournament = get_object_or_404(Tournament, code=tournament_code)
    current_stage = tournament.get_current_stage()
    next_stage = tournament.get_next_stage()

    if current_stage and not current_stage.rounds.exists():
        target_stage = current_stage
        stage_name = current_stage.name

        try:
            closed_registrations = False
            with transaction.atomic():
                pairing_strategy = get_pairing_strategy(
                    current_stage.pairing_strategy)

                is_first_stage = not Round.objects.filter(
                    stage__tournament=tournament).exists()
                if (is_first_stage and
                    tournament.is_accepting_registrations and
                        pairing_strategy.closes_registration_on_start()):
                    tournament.is_accepting_registrations = False
                    tournament.save()
                    closed_registrations = True

                new_round = Round.objects.create(
                    stage=current_stage,
                    order=1,
                    round_length_in_minutes=current_stage.round_length_in_minutes
                )
                pairing_strategy.make_pairings_for_round(new_round)

                if new_round.round_length_in_minutes:
                    tournament.create_round_timer(new_round, tournament.owner)

                TournamentActionLog.objects.create(
                    tournament=tournament,
                    user=request.user,
                    action_type=TournamentActionLog.ActionType.ADVANCE_STAGE,
                    description=f'Started {stage_name} with confirmed seeding'
                )

            success_message = f'{stage_name} started successfully!'
            if closed_registrations:
                success_message += ' Registrations are now closed.'
            messages.success(request, success_message)
        except ValueError as e:
            messages.error(request, str(e))

    elif next_stage and tournament.can_modify_next_stage_seeding():
        try:
            with transaction.atomic():
                next_stage_result = tournament.advance_to_next_stage()
                current_round = next_stage_result.get_current_round()
                if current_round and current_round.round_length_in_minutes:
                    tournament.create_round_timer(
                        current_round, tournament.owner)

                TournamentActionLog.objects.create(
                    tournament=tournament,
                    user=request.user,
                    action_type=TournamentActionLog.ActionType.ADVANCE_STAGE,
                    description=f'Started {next_stage.name} with confirmed seeding'
                )

            messages.success(
                request, f'{next_stage.name} started successfully!')
        except ValueError as e:
            messages.error(request, str(e))
    else:
        messages.error(request, 'Cannot start stage at this time.')

    return redirect_to(request, reverse('tourney:tourney-detail-matches', kwargs={'tournament_code': tournament.code}))


@login_required
@require_POST
def register_for_tournament(request, tournament_code):
    tournament = get_object_or_404(Tournament, code=tournament_code)

    if tournament.is_closed:
        messages.error(
            request, 'This tournament is closed. No further registrations are allowed.')
        return redirect_to(request, reverse('tourney:tourney-detail-home', kwargs={'tournament_code': tournament.code}))

    if not tournament.is_accepting_registrations:
        messages.error(
            request, 'This tournament is not accepting registrations.')
        return redirect_to(request, reverse('tourney:tourney-detail-home', kwargs={'tournament_code': tournament.code}))

    if tournament.players.filter(user=request.user).exists():
        messages.error(
            request, 'You are already registered for this tournament.')
        return redirect_to(request, reverse('tourney:tourney-detail-home', kwargs={'tournament_code': tournament.code}))

    required_deck_count = tournament.get_required_deck_count()
    form = PlayerRegistrationForm(request.POST)
    deck_form = None
    if required_deck_count is not None:
        deck_form = build_deck_source_form(request.POST, request.user, required_deck_count)

    is_registration_valid = form.is_valid()
    is_lineup_valid = deck_form is None or deck_form.is_valid()
    if not (is_registration_valid and is_lineup_valid):
        if deck_form is not None and request.htmx:
            return render_registration_status(
                request, tournament, None, registration_form=form, submitted_deck_form=deck_form)
        if not is_lineup_valid:
            for lineup_error in get_deck_source_errors(deck_form):
                messages.error(request, lineup_error)
        if not is_registration_valid:
            messages.error(request, 'Error registering for tournament.')
        return redirect_to(request, reverse('tourney:tourney-detail-home', kwargs={'tournament_code': tournament.code}))

    try:
        with transaction.atomic():
            player = Player.objects.create(
                user=request.user,
                tournament=tournament,
                nickname=form.cleaned_data['nickname']
            )

            current_stage = tournament.get_current_stage()
            if current_stage:
                current_stage.add_stage_player(player)

            if deck_form is not None:
                player.replace_lineup(deck_form.deck_ids, getattr(deck_form, 'source_version', None))

            TournamentActionLog.objects.create(
                tournament=tournament,
                user=request.user,
                action_type=TournamentActionLog.ActionType.REGISTER_PLAYER,
                description=f'Player {player.get_display_name()} registered'
            )

        messages.success(
            request, 'Successfully registered for tournament!')
    except IntegrityError:
        messages.error(
            request, 'You are already registered for this tournament.')

    return redirect_to(request, reverse('tourney:tourney-detail-home', kwargs={'tournament_code': tournament.code}))


LINEUP_LOCKED_MESSAGE = 'Lineups are locked once the first round is created. Ask an organizer for help.'


@login_required
@require_http_methods(['GET', 'POST'])
def player_lineup(request, tournament_code):
    tournament = get_object_or_404(Tournament, code=tournament_code)
    player = get_object_or_404(Player, tournament=tournament, user=request.user)
    required_deck_count = tournament.get_required_deck_count()
    if required_deck_count is None:
        raise Http404
    tournament_home_url = reverse('tourney:tourney-detail-home', kwargs={'tournament_code': tournament.code})

    if request.method == 'GET':
        if not request.htmx:
            return redirect_to(request, tournament_home_url)
        return render_registration_status(
            request, tournament, player, is_editing_lineup=request.GET.get('edit') == '1')

    if not player.can_change_lineup(required_deck_count):
        messages.error(request, LINEUP_LOCKED_MESSAGE)
        return redirect_to(request, tournament_home_url)

    deck_form = build_deck_source_form(request.POST, request.user, required_deck_count)
    if not deck_form.is_valid():
        if request.htmx:
            return render_registration_status(
                request, tournament, player, submitted_deck_form=deck_form, is_editing_lineup=True)
        for lineup_error in get_deck_source_errors(deck_form):
            messages.error(request, lineup_error)
        return redirect_to(request, tournament_home_url)

    player.replace_lineup(deck_form.deck_ids, getattr(deck_form, 'source_version', None))
    if request.htmx:
        return render_registration_status(request, tournament, player, was_lineup_saved=True)
    messages.success(request, 'Lineup saved.')
    return redirect_to(request, tournament_home_url)


@login_required
@require_POST
def unregister_from_tournament(request, tournament_code):
    tournament = get_object_or_404(Tournament, code=tournament_code)

    try:
        player = tournament.players.get(user=request.user)
        player.delete()

        TournamentActionLog.objects.create(
            tournament=tournament,
            user=request.user,
            action_type=TournamentActionLog.ActionType.UNREGISTER_PLAYER,
            description=f'Player {request.user.username} unregistered'
        )

        messages.success(request, 'Successfully unregistered from tournament.')
    except Player.DoesNotExist:
        messages.error(request, 'You are not registered for this tournament.')

    return redirect_to(request, reverse('tourney:tourney-detail-home', kwargs={'tournament_code': tournament.code}))


@login_required
@require_POST
def drop_from_tournament(request, tournament_code):
    tournament = get_object_or_404(Tournament, code=tournament_code)

    if tournament.is_closed:
        messages.error(
            request, 'This tournament is closed. Players can no longer drop or make changes.')
        return redirect_to(request, reverse('tourney:tourney-detail-home', kwargs={'tournament_code': tournament.code}))

    try:
        player = tournament.players.get(user=request.user)
        if player.status == Player.PlayerStatus.DROPPED:
            messages.error(
                request, 'You are already dropped from this tournament.')
            return redirect_to(request, reverse('tourney:tourney-detail-home', kwargs={'tournament_code': tournament.code}))

        player.status = Player.PlayerStatus.DROPPED
        player.save()

        current_stage = tournament.get_current_stage()
        current_round = current_stage.get_current_round() if current_stage else None

        if current_round:
            stage_player = current_stage.stage_players.filter(
                player=player).first()
            if stage_player:
                incomplete_matches = current_round.matches.filter(
                    models.Q(player_one=stage_player) | models.Q(
                        player_two=stage_player),
                    result__isnull=True
                )

                for match in incomplete_matches:
                    opponent = match.player_two if match.player_one == stage_player else match.player_one
                    MatchResult.objects.create(
                        match=match,
                        winner=opponent
                    )

        TournamentActionLog.objects.create(
            tournament=tournament,
            user=request.user,
            action_type=TournamentActionLog.ActionType.DROP_PLAYER,
            description=f'Player {player.get_display_name()} dropped themselves'
        )

    except Player.DoesNotExist:
        messages.error(request, 'You are not registered for this tournament.')

    if request.htmx:
        return render_registration_status(request, tournament, player)

    return redirect_to(request, reverse('tourney:tourney-detail-home', kwargs={'tournament_code': tournament.code}))


@login_required
@require_POST
def undrop_from_tournament(request, tournament_code):
    tournament = get_object_or_404(Tournament, code=tournament_code)

    if tournament.is_closed:
        messages.error(
            request, 'This tournament is closed. Players can no longer rejoin or make changes.')
        return redirect_to(request, reverse('tourney:tourney-detail-home', kwargs={'tournament_code': tournament.code}))

    if not tournament.is_accepting_registrations:
        messages.error(
            request, 'Cannot undrop when tournament is no longer accepting registrations.')
        return redirect_to(request, reverse('tourney:tourney-detail-home', kwargs={'tournament_code': tournament.code}))

    try:
        player = tournament.players.get(user=request.user)
        if player.status == Player.PlayerStatus.ACTIVE:
            messages.error(
                request, 'You are already active in this tournament.')
            return redirect_to(request, reverse('tourney:tourney-detail-home', kwargs={'tournament_code': tournament.code}))

        player.status = Player.PlayerStatus.ACTIVE
        player.save()

        TournamentActionLog.objects.create(
            tournament=tournament,
            user=request.user,
            action_type=TournamentActionLog.ActionType.UNDROP_PLAYER,
            description=f'Player {player.get_display_name()} undropped themselves'
        )

    except Player.DoesNotExist:
        messages.error(request, 'You are not registered for this tournament.')

    if request.htmx:
        return render_registration_status(request, tournament, player)

    return redirect_to(request, reverse('tourney:tourney-detail-home', kwargs={'tournament_code': tournament.code}))


@login_required
@require_POST
@is_tournament_admin
def delete_round(request, tournament_code, round_id):
    tournament = get_object_or_404(Tournament, code=tournament_code)
    round_to_delete = get_object_or_404(
        Round, id=round_id, stage__tournament=tournament)

    round_number = round_to_delete.order
    stage_name = round_to_delete.stage.name

    with transaction.atomic():
        Round.objects.filter(
            stage=round_to_delete.stage,
            order__gte=round_to_delete.order
        ).delete()

        Stage.objects.filter(
            tournament=tournament,
            order__gt=round_to_delete.stage.order
        ).delete()

        TournamentActionLog.objects.create(
            tournament=tournament,
            user=request.user,
            action_type=TournamentActionLog.ActionType.DELETE_ROUND,
            description=f'Deleted round {round_number} from {stage_name}'
        )

    messages.success(
        request, f'Round {round_number} deleted successfully from {stage_name}!')

    return redirect_to(request, get_matches_url(request, tournament))


@login_required
@require_POST
@is_tournament_admin
def delete_match(request, tournament_code, match_id):
    tournament = get_object_or_404(Tournament, code=tournament_code)
    match = get_object_or_404(
        Match, id=match_id, round__stage__tournament=tournament)

    player_one_name = match.player_one.player.get_display_name(
    ) if match.player_one else "Unknown"
    player_two_name = match.player_two.player.get_display_name(
    ) if match.player_two else "Unknown"
    round_info = f"Round {match.round.order} in {match.round.stage.name}"

    with transaction.atomic():
        match.delete()

        TournamentActionLog.objects.create(
            tournament=tournament,
            user=request.user,
            action_type=TournamentActionLog.ActionType.DELETE_ROUND,
            description=f'Deleted match: {player_one_name} vs {player_two_name} from {round_info}'
        )

    messages.success(
        request, f'Match between {player_one_name} and {player_two_name} deleted successfully!')

    return redirect_to(request, get_matches_url(request, tournament))


@login_required
@require_POST
@is_tournament_admin
def reset_match(request, tournament_code, match_id):
    tournament = get_object_or_404(Tournament, code=tournament_code)
    match = get_object_or_404(
        Match, id=match_id, round__stage__tournament=tournament)

    if not match.has_result():
        messages.error(request, 'This match has no result to reset.')
        return redirect_to(request, reverse('tourney:tourney-detail-standings', kwargs={'tournament_code': tournament.code}))

    player_one_name = match.player_one.player.get_display_name(
    ) if match.player_one else "Unknown"
    player_two_name = match.player_two.player.get_display_name(
    ) if match.player_two else "Unknown"
    round_info = f"Round {match.round.order} in {match.round.stage.name}"

    with transaction.atomic():
        match.result.delete()

        TournamentActionLog.objects.create(
            tournament=tournament,
            user=request.user,
            action_type=TournamentActionLog.ActionType.UPDATE_RESULT,
            description=f'Reset match result: {player_one_name} vs {player_two_name} from {round_info}'
        )

    messages.success(
        request, f'Match result between {player_one_name} and {player_two_name} has been reset successfully!')

    return redirect_to(request, get_matches_url(request, tournament))


@login_required
@require_POST
@can_add_match
def add_match(request, tournament_code):
    tournament = get_object_or_404(Tournament, code=tournament_code)
    current_stage = tournament.get_current_stage()

    if not current_stage:
        messages.error(request, 'No active stage found.')
        return redirect_to(request, get_matches_url(request, tournament))

    current_round = current_stage.get_current_round()
    if not current_round:
        messages.error(
            request, 'No active round found. Please create a round first.')
        return redirect_to(request, get_matches_url(request, tournament))

    stage_players = current_stage.stage_players.filter(
        player__status=Player.PlayerStatus.ACTIVE)

    pairing_strategy = current_stage.get_pairing_strategy()
    if pairing_strategy.is_self_scheduled():
        available_players = stage_players
    else:
        matched_player_ids = set()
        for match in current_round.matches.all():
            if match.player_one:
                matched_player_ids.add(match.player_one.id)
            if match.player_two:
                matched_player_ids.add(match.player_two.id)
        available_players = stage_players.exclude(id__in=matched_player_ids)

    is_admin = tournament.is_user_admin(request.user)
    if not is_admin:
        user_stage_player = available_players.filter(
            player__user=request.user).first()
        if not user_stage_player:
            messages.error(
                request, 'You are not available to create a match in this round.')
            return redirect_to(request, get_matches_url(request, tournament))

    if available_players.count() < 1:
        error_message = ('No active players available to create a match.' if pairing_strategy.is_self_scheduled()
                         else 'No unmatched players available to create a match.')
        messages.error(request, error_message)
        return redirect_to(request, get_matches_url(request, tournament))

    form = AddMatchForm(request.POST, available_players=available_players)
    if form.is_valid():
        player_one, player_two = form.get_selected_players()

        if not player_one.is_in_same_pod_as(player_two):
            messages.error(
                request, 'Players can only be matched against others in their pod.')
            return redirect_to(request, get_matches_url(request, tournament))

        if not is_admin:
            user_stage_player = current_stage.stage_players.filter(
                player__user=request.user).first()

            participants = [p for p in [
                player_one, player_two] if p is not None]
            if user_stage_player not in participants:
                messages.error(
                    request, 'You can only create matches where you are a participant.')
                return redirect_to(request, get_matches_url(request, tournament))

            if player_two is None and player_one == user_stage_player:
                messages.error(
                    request, 'You cannot award yourself a bye. Only admins can create bye matches.')
                return redirect_to(request, get_matches_url(request, tournament))

        with transaction.atomic():
            match = Match.objects.create(
                round=current_round,
                player_one=player_one,
                player_two=player_two
            )

            if player_two is None:
                MatchResult.objects.create(
                    match=match,
                    winner=player_one,
                    player_one_score=None,
                    player_two_score=None
                )

            if player_two:
                match_description = f'Added match: {player_one.player.get_display_name()} vs {player_two.player.get_display_name()} in {current_round.stage.name} Round {current_round.order}'
            else:
                match_description = f'Added bye match: {player_one.player.get_display_name()} received a bye in {current_round.stage.name} Round {current_round.order}'

            TournamentActionLog.objects.create(
                tournament=tournament,
                user=request.user,
                action_type=TournamentActionLog.ActionType.CREATE_ROUND,
                description=match_description
            )

        if player_two:
            messages.success(
                request, f'Match between {player_one.player.get_display_name()} and {player_two.player.get_display_name()} created successfully!')
        else:
            messages.success(
                request, f'Bye match for {player_one.player.get_display_name()} created successfully!')
    else:
        if form.errors:
            for field, errors in form.errors.items():
                for error in errors:
                    messages.error(request, error)
        else:
            messages.error(
                request, 'Error creating match. Please check your selections.')

    return redirect_to(request, get_matches_url(request, tournament))


@login_required
@require_POST
@can_add_match
def player_add_match_result(request, tournament_code):
    tournament = get_object_or_404(Tournament, code=tournament_code)

    try:
        outcome = report_self_scheduled_match_result(tournament, request.user, request.POST)
    except ReportError as report_error:
        return render_rejected_report(request, tournament, report_error)

    messages.success(
        request, f'Match result submitted successfully! Winner: {describe_winner(outcome.result)}')

    return redirect_to(request, get_matches_url(request, tournament))


@login_required
@is_tournament_admin
def copy_tournament(request, tournament_code):
    """Copy an existing tournament's settings to create a new tournament."""
    source_tournament = get_object_or_404(Tournament, code=tournament_code)

    if request.method == 'POST':
        form = TournamentForm(
            request.POST, user=request.user,
            copy_source_result_form=source_tournament.result_form,
            copy_source_trade_secrets_template=source_tournament.trade_secrets_template)
        if form.is_valid():
            with transaction.atomic():
                tournament = form.save(commit=False)
                tournament.owner = request.user
                tournament.save()
                if form.should_copy_result_form:
                    copy_result_form_for_tournament(
                        source_tournament, tournament, request.user)

                main_stage = tournament.create_initial_stage(
                    main_pairing_strategy=form.cleaned_data['main_pairing_strategy'],
                    main_max_players=form.cleaned_data['main_max_players'],
                    main_allow_ties=form.cleaned_data['main_allow_ties'],
                    main_score_reporting=form.cleaned_data['main_score_reporting'],
                    main_round_length=form.cleaned_data['main_round_length'],
                    main_drop_after_losses=form.cleaned_data['main_drop_after_losses']
                )

                source_main_stage = source_tournament.stages.filter(
                    order=1).first()
                if source_main_stage:
                    criteria_qs = source_main_stage.stage_ranking_criteria.all().order_by('order')
                    source_criteria = [
                        {'key': c.criterion_key, 'enabled': True, 'order': c.order}
                        for c in criteria_qs
                    ]
                    main_stage.set_ranking_criteria(source_criteria)

                if form.pod_entries is None:
                    main_stage.sync_pods(get_stage_pod_entries(
                        source_main_stage, include_ids=False))
                else:
                    main_stage.sync_pods(form.pod_entries)

                if form.cleaned_data['enable_playoffs']:
                    playoff_stage = tournament.create_playoff_stage(
                        max_players=form.cleaned_data['playoff_max_players'],
                        playoff_score_reporting=form.cleaned_data['playoff_score_reporting']
                    )

                    source_playoff_stage = source_tournament.stages.filter(
                        order=2).first()
                    if source_playoff_stage:
                        criteria_qs = source_playoff_stage.stage_ranking_criteria.all().order_by('order')
                        source_playoff_criteria = [
                            {'key': c.criterion_key,
                                'enabled': True, 'order': c.order}
                            for c in criteria_qs
                        ]
                        playoff_stage.set_ranking_criteria(
                            source_playoff_criteria)

                TournamentActionLog.objects.create(
                    tournament=tournament,
                    user=request.user,
                    action_type=TournamentActionLog.ActionType.CREATE_TOURNAMENT,
                    description=f'Tournament "{tournament.name}" created by copying from "{source_tournament.name}"'
                )

            messages.success(
                request, f'Tournament "{tournament.name}" created successfully from copy!')
            return redirect_to(request, reverse('tourney:tourney-detail-home', kwargs={'tournament_code': tournament.code}))
    else:
        source_name = source_tournament.name
        suffix_match = re.search(r' #(\d+)$', source_name)
        if suffix_match:
            current_num = int(suffix_match.group(1))
            copy_name = re.sub(r' #\d+$', f' #{current_num + 1}', source_name)
        else:
            copy_name = f'{source_name} #2'

        initial_data = {
            'name': copy_name,
            'description': source_tournament.description,
            'is_accepting_registrations': source_tournament.is_accepting_registrations,
            'is_public': source_tournament.is_public,
            'result_form': COPY_SOURCE_RESULT_FORM if source_tournament.result_form else '',
            'trade_secrets_template': source_tournament.trade_secrets_template_id,
            'is_lineup_required': source_tournament.is_lineup_required,
            'lineup_deck_count': source_tournament.lineup_deck_count,
        }

        source_main_stage = source_tournament.stages.filter(order=1).first()
        if source_main_stage:
            initial_data.update({
                'main_pairing_strategy': source_main_stage.pairing_strategy,
                'main_max_players': source_main_stage.max_players,
                'main_allow_ties': source_main_stage.are_ties_allowed,
                'main_score_reporting': source_main_stage.report_full_scores,
                'main_round_length': source_main_stage.round_length_in_minutes,
                'main_drop_after_losses': source_main_stage.drop_after_losses,
            })

        source_playoff_stage = source_tournament.stages.filter(order=2).first()
        if source_playoff_stage:
            initial_data.update({
                'enable_playoffs': True,
                'playoff_max_players': source_playoff_stage.max_players,
                'playoff_score_reporting': source_playoff_stage.report_full_scores,
                'playoff_round_length': source_playoff_stage.round_length_in_minutes,
            })
        else:
            initial_data['enable_playoffs'] = False

        form = TournamentForm(
            initial=initial_data, is_edit_mode=False, user=request.user,
            copy_source_result_form=source_tournament.result_form,
            copy_source_trade_secrets_template=source_tournament.trade_secrets_template)

    ranking_criteria_data = []
    source_main_stage = source_tournament.stages.filter(order=1).first()
    if source_main_stage:
        criteria_qs = source_main_stage.stage_ranking_criteria.all().order_by('order')
        available_keys = [c.get_key()
                          for c in get_available_ranking_criteria()]

        for criterion in criteria_qs:
            ranking_criteria_data.append({
                'key': criterion.criterion_key,
                'enabled': True,
                'order': criterion.order
            })

        enabled_keys = [c.criterion_key for c in criteria_qs]
        for key in available_keys:
            if key not in enabled_keys:
                ranking_criteria_data.append({
                    'key': key,
                    'enabled': False,
                    'order': 999
                })

    ordered_criteria_display = get_ordered_criteria_display(ranking_criteria_data)
    context = {
        'form': form,
        'source_tournament': source_tournament,
        'tournament': source_tournament,
        'ordered_criteria_display': ordered_criteria_display,
        'ordered_criteria_json': json.dumps([
            {'key': c['key'], 'enabled': c['enabled']} for c in ordered_criteria_display
        ]),
        **get_pod_form_context(form, get_stage_pod_entries(source_main_stage, include_ids=False)),
        **get_lineup_settings_context(form),
        'result_form_picker': build_result_form_picker_context(form, request.user),
    }

    return render(request, 'tourney/tournament-form.html', context)


@login_required
@require_POST
@is_tournament_admin
def delete_tournament(request, tournament_code):
    tournament = get_object_or_404(Tournament, code=tournament_code)
    tournament_name = tournament.name
    tournament.delete()
    messages.success(
        request, f'Tournament "{tournament_name}" has been successfully deleted.')
    return redirect_to(request, reverse('tourney:tourney-my-tournaments'))


@login_required
@is_tournament_admin
def export_to_keychain_select_playgroup(request, tournament_code):
    tournament = get_object_or_404(Tournament, code=tournament_code)

    user_playgroups = Playgroup.objects.filter(
        members__user=request.user,
        members__is_staff=True
    ).distinct()

    if not user_playgroups.exists():
        messages.error(
            request, 'You must be staff for at least one playgroup to export events.')
        return redirect_to(request, reverse('tourney:tourney-tournament-detail-admin', args=[tournament_code]))

    if request.method == 'POST':
        form = SelectPlaygroupForm(request.POST, user=request.user)
        if form.is_valid():
            playgroup = form.cleaned_data['playgroup']
            return redirect_to(request, reverse('tourney:tourney-export-to-keychain-form',
                                                args=[tournament_code, playgroup.slug]))
    else:
        form = SelectPlaygroupForm(user=request.user)

    context = get_tournament_base_context(request, tournament)
    context['form'] = form
    context['current_tab'] = 'admin'

    return render(request, 'tourney/export-select-playgroup.html', context)


@login_required
@is_tournament_admin
def export_to_keychain_form(request, tournament_code, playgroup_slug):
    tournament = get_object_or_404(Tournament, code=tournament_code)
    playgroup = get_object_or_404(Playgroup, slug=playgroup_slug)

    if not playgroup.members.filter(user=request.user, is_staff=True).exists():
        raise PermissionDenied

    if request.method == 'POST':
        form = TournamentExportForm(
            request.POST, tournament=tournament, playgroup=playgroup)
        if form.is_valid():
            with transaction.atomic():
                is_casual = form.cleaned_data['is_casual'] == 'True'
                is_digital = form.cleaned_data['is_digital'] == 'True'

                event = Event.objects.create(
                    name=form.cleaned_data['name'],
                    start_date=form.cleaned_data['start_date'],
                    is_casual=is_casual,
                    is_digital=is_digital,
                    venue=None if is_digital else playgroup.get_default_event_venue(),
                    format=form.cleaned_data.get('format')
                )

                PlaygroupEvent.objects.create(
                    playgroup=playgroup,
                    event=event
                )

                standings = StandingCalculator.get_tournament_standings(
                    tournament)

                for standing in standings:
                    player = standing['player']
                    if player.user:
                        event_result = EventResult.objects.create(
                            event=event,
                            user=player.user,
                            finishing_position=standing['tournament_rank'],
                            num_wins=standing.get('wins'),
                            num_losses=standing.get('losses')
                        )

                event.player_count = len(
                    [s for s in standings if (s.get('wins') or 0) > 0 or (s.get('losses') or 0) > 0])
                event.save()

                if not is_casual:
                    RankingPointsService.assign_points_for_event(event)

                tournament.pmc_event = event
                tournament.save()

                messages.success(
                    request, f'Event "{event.name}" has been successfully created in KeyChain!')
                return redirect_to(request, reverse('pmc-event-detail', args=[event.id]))
    else:
        form = TournamentExportForm(tournament=tournament, playgroup=playgroup)

    context = get_tournament_base_context(request, tournament)
    context['form'] = form
    context['playgroup'] = playgroup
    context['current_tab'] = 'admin'
    context['tournament_standings'] = StandingCalculator.get_tournament_standings(
        tournament)

    return render(request, 'tourney/export-form.html', context)


@login_required
def create_tournament_from_event(request, event_id):
    event = get_object_or_404(Event, pk=event_id)

    if not event.is_eligible_for_tourney_creation:
        messages.error(request, 'This event is not eligible for tournament creation.')
        return redirect_to(request, reverse('pmc-event-detail', args=[event.id]))

    playgroup_event = event.playgroup_events.first()
    if not playgroup_event:
        raise PermissionDenied

    playgroup = playgroup_event.playgroup
    if not playgroup.members.filter(user=request.user, is_staff=True).exists():
        raise PermissionDenied

    registered_players = event.results.select_related('user')

    if request.method == 'POST':
        form = TournamentForm(request.POST, user=request.user)
        if form.is_valid():
            with transaction.atomic():
                tournament = form.save(commit=False)
                tournament.owner = request.user
                tournament.pmc_event = event
                tournament.save()

                for event_result in registered_players:
                    Player.objects.create(
                        tournament=tournament,
                        user=event_result.user,
                        status=Player.PlayerStatus.ACTIVE,
                    )

                main_stage = tournament.create_initial_stage(
                    main_pairing_strategy=form.cleaned_data['main_pairing_strategy'],
                    main_max_players=form.cleaned_data['main_max_players'],
                    main_allow_ties=form.cleaned_data['main_allow_ties'],
                    main_score_reporting=form.cleaned_data['main_score_reporting'],
                    main_round_length=form.cleaned_data['main_round_length'],
                    main_drop_after_losses=form.cleaned_data['main_drop_after_losses']
                )

                ranking_criteria = form.get_ranking_criteria_from_post(
                    request.POST)
                main_stage.set_ranking_criteria(ranking_criteria)
                sync_submitted_pods(main_stage, form)

                if form.cleaned_data['enable_playoffs']:
                    tournament.create_playoff_stage(
                        max_players=form.cleaned_data['playoff_max_players'],
                        playoff_score_reporting=form.cleaned_data['playoff_score_reporting'],
                        playoff_round_length=form.cleaned_data['playoff_round_length']
                    )

                event.is_accepting_registrations = False
                event.save()

                TournamentActionLog.objects.create(
                    tournament=tournament,
                    user=request.user,
                    action_type=TournamentActionLog.ActionType.CREATE_TOURNAMENT,
                    description=f'Tournament created from KeyChain event "{event.name}"',
                )

            messages.success(request, f'Tournament "{tournament.name}" created successfully!')
            return redirect_to(request, reverse(
                'tourney:tourney-detail-home',
                kwargs={'tournament_code': tournament.code}))
    else:
        form = TournamentForm(initial={
            'name': event.name,
            'description': event.description,
            'is_accepting_registrations': False,
        }, is_edit_mode=False, user=request.user)

    ordered_criteria_display = get_ordered_criteria_display()
    return render(request, 'tourney/tournament-form.html', {
        'form': form,
        'source_event': event,
        'source_event_playgroup': playgroup,
        'registered_players': registered_players,
        'ordered_criteria_display': ordered_criteria_display,
        'ordered_criteria_json': json.dumps([
            {'key': c['key'], 'enabled': c['enabled']} for c in ordered_criteria_display
        ]),
        **get_pod_form_context(form, []),
        **get_lineup_settings_context(form),
        'result_form_picker': build_result_form_picker_context(form, request.user),
    })


@login_required
@is_tournament_admin
def sync_to_keychain(request, tournament_code):
    tournament = get_object_or_404(Tournament, code=tournament_code)

    if not tournament.pmc_event:
        messages.error(request, 'This tournament is not linked to a KeyChain event.')
        return redirect_to(request, reverse(
            'tourney:tourney-tournament-detail-admin',
            kwargs={'tournament_code': tournament.code}))

    event = tournament.pmc_event
    playgroup_event = event.playgroup_events.first()
    playgroup = playgroup_event.playgroup if playgroup_event else None

    standings = StandingCalculator.get_tournament_standings(tournament)

    if request.method == 'POST':
        with transaction.atomic():
            existing_results_by_user = {
                result.user_id: result
                for result in event.results.all()
            }

            for standing in standings:
                player = standing['player']
                if not player.user:
                    continue

                existing_result = existing_results_by_user.get(player.user_id)
                if existing_result:
                    existing_result.finishing_position = standing['tournament_rank']
                    existing_result.num_wins = standing.get('wins')
                    existing_result.num_losses = standing.get('losses')
                    existing_result.save()
                else:
                    EventResult.objects.create(
                        event=event,
                        user=player.user,
                        finishing_position=standing['tournament_rank'],
                        num_wins=standing.get('wins'),
                        num_losses=standing.get('losses'),
                    )

            event.player_count = len(
                [s for s in standings if (s.get('wins') or 0) > 0 or (s.get('losses') or 0) > 0])
            event.save()

            if not event.is_casual:
                RankingPointsService.assign_points_for_event(event)

        messages.success(request, f'Results synced to "{event.name}" in KeyChain!')
        return redirect_to(request, reverse('pmc-event-detail', args=[event.id]))

    context = get_tournament_base_context(request, tournament)
    context['event'] = event
    context['playgroup'] = playgroup
    context['current_tab'] = 'admin'
    context['tournament_standings'] = standings
    context['existing_result_count'] = event.results.filter(
        Q(finishing_position__isnull=False) |
        Q(num_wins__isnull=False) |
        Q(num_losses__isnull=False)
    ).count()

    return render(request, 'tourney/sync-to-keychain.html', context)


@login_required
@require_POST
@is_tournament_admin
def create_tournament_timer(request, tournament_code):
    tournament = get_object_or_404(Tournament, code=tournament_code)

    minutes = request.POST.get('minutes')
    name = request.POST.get('name', '').strip()

    if not minutes:
        messages.error(request, 'Timer length is required.')
        return redirect_to(request, reverse('tourney:tourney-detail-matches', kwargs={'tournament_code': tournament.code}))

    try:
        minutes = int(minutes)
        if minutes <= 0:
            raise ValueError()
    except (ValueError, TypeError):
        messages.error(request, 'Timer length must be a positive number.')
        return redirect_to(request, reverse('tourney:tourney-detail-matches', kwargs={'tournament_code': tournament.code}))

    current_round = None
    current_stage = tournament.get_current_stage()
    if current_stage:
        current_round = current_stage.get_current_round()

    if not name:
        if current_round:
            name = f'{tournament.name} - Round {current_round.order}'
        else:
            name = f'{tournament.name} - Timer'

    from timekeeper.models import CountdownTimer
    from .models import TournamentTimer

    with transaction.atomic():
        for tt in tournament.tournament_timers.all():
            tt.timer.delete()

        seconds = minutes * 60
        timer = CountdownTimer.objects.create(
            name=name,
            owner=tournament.owner,
            pause_time_remaining_seconds=seconds,
            original_duration_seconds=seconds
        )
        timer.start()

        TournamentTimer.objects.create(
            tournament=tournament,
            timer=timer,
            is_active=True
        )

        TournamentActionLog.objects.create(
            tournament=tournament,
            user=request.user,
            action_type=TournamentActionLog.ActionType.CREATE_ROUND,
            description=f'Started timer "{name}" for {minutes} minutes'
        )

    messages.success(request, f'Timer "{name}" started for {minutes} minutes.')
    return redirect_to(request, reverse('tourney:tourney-detail-matches', kwargs={'tournament_code': tournament.code}))


@require_GET
def tournament_timer_full_page(request, tournament_code):
    tournament = get_object_or_404(Tournament, code=tournament_code)
    timer = tournament.get_active_timer()

    context = {
        'tournament': tournament,
        'tournament_code': tournament_code,
    }

    if timer:
        context.update({
            'code': timer.code,
            'name': timer.name,
            'state': timer.get_state().value,
            'end_time_ms': int(timer.end_time.timestamp() * 1000) if timer.end_time else None,
            'pause_time_remaining_seconds': timer.pause_time_remaining_seconds,
        })
    else:
        context.update({
            'code': None,
            'name': tournament.name,
            'state': 'paused',
            'end_time_ms': None,
            'pause_time_remaining_seconds': 0,
        })

    if request.headers.get('HX-Request'):
        return render(request, 'tourney/tournament-timer-full-page-inner.html', context)

    return render(request, 'tourney/tournament-timer-full-page.html', context)

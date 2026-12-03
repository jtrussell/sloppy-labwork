from django.db import models, transaction

from ghostform.hooks import has_linked_responses, update_response_context
from .models import Match, MatchResult, Round, Stage, TournamentActionLog
from .result_forms import build_result_context, get_result_context_key


MISSING_MATCH_FIELD_NAME = 'missing_match'


def find_planned_missing_matches(stage):
    if stage is None:
        return []
    pairing_strategy = stage.get_pairing_strategy()
    if not pairing_strategy.supports_missing_match_completion():
        return []
    return pairing_strategy.plan_missing_matches(stage)


def group_planned_matches_by_pod(planned_matches):
    planned_matches_by_pod = {}
    for planned_match in planned_matches:
        planned_matches_by_pod.setdefault(planned_match.pod, []).append(planned_match)
    return [
        {'pod': pod, 'planned_matches': pod_planned_matches}
        for pod, pod_planned_matches in planned_matches_by_pod.items()
    ]


def create_new_rounds_for(stage, planned_matches):
    existing_last_order = stage.rounds.aggregate(models.Max('order'))['order__max'] or 0
    new_round_planned_orders = sorted({
        planned_match.round_order for planned_match in planned_matches if planned_match.is_new_round})
    return {
        planned_order: Round.objects.create(
            stage=stage,
            order=existing_last_order + index,
            round_length_in_minutes=stage.round_length_in_minutes,
        )
        for index, planned_order in enumerate(new_round_planned_orders, start=1)
    }


def replace_byes_with(planned_match):
    reused_bye_match, *extra_bye_matches = planned_match.bye_matches_to_replace
    MatchResult.objects.filter(match=reused_bye_match).delete()
    for extra_bye_match in extra_bye_matches:
        extra_bye_match.delete()
    opponent = (
        planned_match.player_two
        if reused_bye_match.player_one_id == planned_match.player_one.id
        else planned_match.player_one)
    reused_bye_match.player_two = opponent
    reused_bye_match.save(update_fields=['player_two'])


def place_planned_match(planned_match, target_round):
    if planned_match.replaces_bye:
        replace_byes_with(planned_match)
        return
    Match.objects.create(
        round=target_round,
        player_one=planned_match.player_one,
        player_two=planned_match.player_two,
    )


def create_selected_missing_matches(stage, selected_keys, user):
    selected_keys = set(selected_keys)
    with transaction.atomic():
        Stage.objects.select_for_update().get(pk=stage.pk)
        selected_matches = [
            planned_match for planned_match in find_planned_missing_matches(stage)
            if planned_match.key in selected_keys
        ]
        new_rounds_by_planned_order = create_new_rounds_for(stage, selected_matches)
        existing_rounds_by_order = {round_obj.order: round_obj for round_obj in stage.rounds.all()}
        for planned_match in selected_matches:
            target_round = (
                new_rounds_by_planned_order[planned_match.round_order]
                if planned_match.is_new_round
                else existing_rounds_by_order[planned_match.round_order])
            place_planned_match(planned_match, target_round)

        if selected_matches:
            TournamentActionLog.objects.create(
                tournament=stage.tournament,
                user=user,
                action_type=TournamentActionLog.ActionType.CREATE_ROUND,
                description=(
                    f'Added {len(selected_matches)} missing round robin '
                    f'match{"es" if len(selected_matches) != 1 else ""} in stage {stage.name}'),
            )

    return len(selected_matches), len(selected_keys) - len(selected_matches)


def apply_round_repack(stage, repack_plan):
    with transaction.atomic():
        Stage.objects.select_for_update().get(pk=stage.pk)
        for move in repack_plan.moves:
            Match.objects.filter(pk=move.match.pk).update(round=move.to_round)
        removed_round_ids = [round_obj.id for round_obj in repack_plan.removed_rounds]
        if Match.objects.filter(round_id__in=removed_round_ids).exists():
            raise RuntimeError(f'Rounds to remove from stage {stage.name} still have matches')
        Round.objects.filter(id__in=removed_round_ids).delete()
        refresh_result_form_contexts_for([move.match.pk for move in repack_plan.moves])


def refresh_result_form_contexts_for(match_ids):
    moved_results = MatchResult.objects.filter(match_id__in=match_ids).select_related(
        'match__round__stage__tournament',
        'match__player_one__player__user',
        'match__player_one__pod',
        'match__player_two__player__user',
        'winner__player__user',
    )
    for result in moved_results:
        context_key = get_result_context_key(result.match_id)
        if has_linked_responses(context_key):
            update_response_context(context_key, build_result_context(result))

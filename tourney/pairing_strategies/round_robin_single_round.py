from .base import PairingStrategy
from .round_robin_scheduled import PlannedMatch, RoundRobinScheduledPairingStrategy


class RoundRobinSingleRoundPairingStrategy(RoundRobinScheduledPairingStrategy):
    name = "round_robin_single_round"
    display_name = "Round Robin (No Byes)"
    description = "Every player plays every other player once per round, in any order, with no byes"
    missing_match_placement_description = (
        "Matches are added to the current round. They can be played in any order.")

    def make_pairings_for_players(self, round_obj, stage_players):
        from tourney.models import Match

        unplayed_pairs = self._find_unplayed_pairs_in_play_order(
            list(stage_players), self._find_pairings_in_round(round_obj))
        Match.objects.bulk_create([
            Match(round=round_obj, player_one=player_one, player_two=player_two)
            for player_one, player_two in unplayed_pairs
        ])

    def can_create_new_round(self, stage):
        return PairingStrategy.can_create_new_round(self, stage)

    def plan_missing_matches(self, stage):
        latest_round = stage.get_current_round()
        if latest_round is None:
            return []

        latest_round_pairings = self._find_pairings_in_round(latest_round)
        return [
            PlannedMatch(
                pod=pod,
                player_one=player_one,
                player_two=player_two,
                round_order=latest_round.order,
                is_new_round=False,
                bye_matches_to_replace=(),
            )
            for pod, stage_players in stage.get_player_partitions()
            for player_one, player_two in self._find_unplayed_pairs_in_play_order(
                stage_players, latest_round_pairings)
        ]

    def _find_pairings_in_round(self, round_obj):
        return {
            tuple(sorted(player_ids))
            for player_ids in round_obj.matches.filter(player_two__isnull=False).values_list(
                'player_one_id', 'player_two_id')
        }

    def _find_unplayed_pairs_in_play_order(self, stage_players, existing_pairings):
        return [
            (player_one, player_two)
            for circle_round_pairs in self._generate_round_robin_schedule(stage_players)
            for player_one, player_two in circle_round_pairs
            if player_two is not None
            and tuple(sorted([player_one.id, player_two.id])) not in existing_pairings
        ]

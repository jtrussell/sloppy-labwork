from .round_robin_scheduled import PlannedMatch, RoundRobinScheduledPairingStrategy


class RoundRobinSingleRoundPairingStrategy(RoundRobinScheduledPairingStrategy):
    name = "round_robin_single_round"
    display_name = "Round Robin (No Rounds)"
    description = "Every player plays every other player once, in any order, with no rounds and no byes"
    missing_match_placement_description = (
        "Matches are added to the existing list. There are no rounds, so they can be played in any order.")

    def make_pairings_for_players(self, round_obj, stage_players):
        from tourney.models import Match

        unplayed_pairs = self._find_unplayed_pairs_in_play_order(
            list(stage_players), self._get_existing_pairings(round_obj.stage))
        Match.objects.bulk_create([
            Match(round=round_obj, player_one=player_one, player_two=player_two)
            for player_one, player_two in unplayed_pairs
        ])

    def plan_missing_matches(self, stage):
        only_round = stage.rounds.order_by('order').last()
        if only_round is None:
            return []

        existing_pairings = self._get_existing_pairings(stage)
        return [
            PlannedMatch(
                pod=pod,
                player_one=player_one,
                player_two=player_two,
                round_order=only_round.order,
                is_new_round=False,
                bye_matches_to_replace=(),
            )
            for pod, stage_players in stage.get_player_partitions()
            for player_one, player_two in self._find_unplayed_pairs_in_play_order(stage_players, existing_pairings)
        ]

    def _find_unplayed_pairs_in_play_order(self, stage_players, existing_pairings):
        return [
            (player_one, player_two)
            for circle_round_pairs in self._generate_round_robin_schedule(stage_players)
            for player_one, player_two in circle_round_pairs
            if player_two is not None
            and tuple(sorted([player_one.id, player_two.id])) not in existing_pairings
        ]

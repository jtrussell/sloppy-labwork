"""
Round Robin Scheduled Pairing Strategy

A round robin tournament strategy where all rounds and matches are created
in advance, ensuring each player plays every other player exactly once.
"""

from dataclasses import dataclass

from .base import PairingStrategy


@dataclass(frozen=True)
class PlannedMatch:
    pod: object
    player_one: object
    player_two: object
    round_order: int
    is_new_round: bool
    bye_matches_to_replace: tuple

    @property
    def key(self):
        return f'{self.player_one.id}-{self.player_two.id}@{self.round_order}'

    @property
    def replaces_bye(self):
        return bool(self.bye_matches_to_replace)


@dataclass(frozen=True)
class MatchRoundMove:
    match: object
    from_round: object
    to_round: object


@dataclass(frozen=True)
class RoundRepackPlan:
    kept_rounds: tuple
    removed_rounds: tuple
    moves: tuple


class RoundRobinScheduledPairingStrategy(PairingStrategy):
    """
    Round robin scheduled pairing strategy implementation.

    In round robin scheduled:
    - All rounds are typically created when the first round is created
    - All matches are generated to ensure each player plays every other player once
    - Missing pairs (e.g. late entries) are planned with plan_missing_matches,
      slotted into existing rounds where possible and new rounds otherwise
    - Uses round-robin algorithm to distribute matches optimally across rounds
    """

    name = "round_robin_scheduled"
    display_name = "Round Robin"
    description = "Round robin tournament where each player plays every other player once"
    missing_match_placement_description = (
        "Matches go into the round they'd normally belong to, replacing a bye where there is one. "
        "Matches that don't fit an earlier round get a new round.")

    def make_pairings_for_players(self, round_obj, stage_players):
        """
        Generate matches for the round robin tournament within one pod.

        For the first round, all rounds and matches are created upfront.
        For subsequent rounds (when new rounds are added dynamically),
        generates the minimum number of rounds needed to complete the
        round robin with all remaining unmatched pairs.
        """
        from tourney.models import Match, MatchResult, Round

        stage = round_obj.stage
        stage_players = list(stage_players)

        if len(stage_players) < 2:
            return

        if round_obj.order == 1:
            schedule = self._generate_round_robin_schedule(stage_players)
        else:
            existing_pairings = self._get_existing_pairings(stage)
            schedule = self._generate_remaining_schedule(
                stage_players, existing_pairings)

        if not schedule:
            return

        matches_to_create = []

        for round_number, round_matches in enumerate(schedule, round_obj.order):
            if round_number == round_obj.order:
                target_round = round_obj
            else:
                target_round, _created = Round.objects.get_or_create(
                    stage=stage,
                    order=round_number
                )

            for player_one, player_two in round_matches:
                match = Match(
                    round=target_round,
                    player_one=player_one,
                    player_two=player_two
                )
                matches_to_create.append(match)

        if matches_to_create:
            Match.objects.bulk_create(matches_to_create)

        for match in matches_to_create:
            if match.is_bye():
                MatchResult.objects.create(
                    match=match,
                    winner=match.player_one
                )

    def _generate_round_robin_schedule(self, players):
        """
        Generate a round robin schedule where each player plays every other player exactly once.

        Uses the polygon method (circle rotation algorithm):
        - Fix one player at the top, rotate others clockwise
        - Each round, pair players across the circle

        Args:
            players: List of stage players

        Returns:
            List of rounds, where each round is a list of (player1, player2) tuples
        """
        if len(players) < 2:
            return []

        # Make a copy to avoid modifying the original list
        players_list = list(players)

        # Handle odd number of players by adding None (bye)
        original_count = len(players_list)
        if len(players_list) % 2 == 1:
            players_list.append(None)

        num_players = len(players_list)
        num_rounds = num_players - 1

        schedule = []

        # Use the standard round-robin algorithm
        # Fix the first player, rotate the rest
        for round_num in range(num_rounds):
            round_matches = []

            # Create a list representing current round arrangement
            # Player 0 is fixed, others rotate
            current_arrangement = [players_list[0]]  # Fixed player

            # Add rotating players
            for i in range(1, num_players):
                idx = ((i - 1 - round_num) % (num_players - 1)) + 1
                current_arrangement.append(players_list[idx])

            # Pair players: 0 with last, 1 with second-to-last, etc.
            for i in range(num_players // 2):
                player1 = current_arrangement[i]
                player2 = current_arrangement[num_players - 1 - i]

                # Only add valid matches (not both None)
                if player1 is not None and player2 is not None:
                    round_matches.append((player1, player2))
                elif player1 is not None:
                    round_matches.append((player1, None))
                elif player2 is not None:
                    round_matches.append((player2, None))

            if round_matches:
                schedule.append(round_matches)

        return schedule

    def _generate_remaining_schedule(self, players, existing_pairings):
        """
        Generate an optimal schedule for remaining unmatched player pairs.

        Uses a greedy algorithm to pack as many matches as possible into each round,
        ensuring no player plays more than once per round.

        Args:
            players: List of stage players
            existing_pairings: Set of existing pairing tuples (player_id1, player_id2)

        Returns:
            List of rounds, where each round is a list of (player1, player2) tuples
        """
        remaining_pairs = []
        for i, player1 in enumerate(players):
            for player2 in players[i+1:]:
                pairing_key = tuple(sorted([player1.id, player2.id]))
                if pairing_key not in existing_pairings:
                    remaining_pairs.append((player1, player2))

        return self._pack_pairs_into_rounds(remaining_pairs)

    def _pack_pairs_into_rounds(self, pairs):
        schedule = []
        remaining_pairs = list(pairs)

        while remaining_pairs:
            round_matches = []
            used_players = set()

            for pair in remaining_pairs[:]:
                player1, player2 = pair
                if player1.id not in used_players and player2.id not in used_players:
                    round_matches.append(pair)
                    used_players.add(player1.id)
                    used_players.add(player2.id)
                    remaining_pairs.remove(pair)

            if round_matches:
                schedule.append(round_matches)

        return schedule

    def _get_existing_pairings(self, stage):
        """
        Get all existing pairings in the stage.

        Args:
            stage: The tournament stage

        Returns:
            set: Set of tuples representing existing pairings (player_id1, player_id2)
                 where player_id1 < player_id2
        """
        from tourney.models import Match

        pairings = set()
        matches = Match.objects.filter(round__stage=stage).select_related(
            'player_one', 'player_two')

        for match in matches:
            if match.player_one and match.player_two:
                pairing_key = tuple(
                    sorted([match.player_one.id, match.player_two.id]))
                pairings.add(pairing_key)

        return pairings

    def can_create_new_round(self, stage):
        return False

    def plan_missing_matches(self, stage):
        from tourney.models import Match

        round_orders = sorted(stage.rounds.values_list('order', flat=True))
        if not round_orders:
            return []

        stage_matches = list(Match.objects.filter(round__stage=stage).select_related('round'))
        existing_pairings = set()
        busy_player_ids_by_round_order = {order: set() for order in round_orders}
        bye_matches_by_round_and_player = {}
        for match in stage_matches:
            if match.is_bye():
                bye_matches_by_round_and_player.setdefault(
                    (match.round.order, match.player_one_id), []).append(match)
                continue
            existing_pairings.add(tuple(sorted([match.player_one_id, match.player_two_id])))
            busy_player_ids_by_round_order[match.round.order].update(
                [match.player_one_id, match.player_two_id])

        def find_rounds_where_both_are_free(pair):
            player_one, player_two = pair
            return [
                order for order in round_orders
                if not busy_player_ids_by_round_order[order] & {player_one.id, player_two.id}
            ]

        last_round_order = round_orders[-1]
        planned_matches = []
        for pod, stage_players in stage.get_player_partitions():
            missing_pairs = [
                (player_one, player_two)
                for index, player_one in enumerate(stage_players)
                for player_two in stage_players[index + 1:]
                if tuple(sorted([player_one.id, player_two.id])) not in existing_pairings
            ]
            missing_pairs.sort(key=lambda pair: len(find_rounds_where_both_are_free(pair)))

            pod_planned_matches = []
            pairs_without_free_round = []
            for pair in missing_pairs:
                free_round_orders = find_rounds_where_both_are_free(pair)
                if not free_round_orders:
                    pairs_without_free_round.append(pair)
                    continue
                round_order = free_round_orders[0]
                player_one, player_two = pair
                busy_player_ids_by_round_order[round_order].update([player_one.id, player_two.id])
                pod_planned_matches.append(PlannedMatch(
                    pod=pod,
                    player_one=player_one,
                    player_two=player_two,
                    round_order=round_order,
                    is_new_round=False,
                    bye_matches_to_replace=tuple(
                        bye_matches_by_round_and_player.get((round_order, player_one.id), [])
                        + bye_matches_by_round_and_player.get((round_order, player_two.id), [])),
                ))

            new_rounds = self._pack_pairs_into_rounds(pairs_without_free_round)
            for round_order, round_pairs in enumerate(new_rounds, start=last_round_order + 1):
                for player_one, player_two in round_pairs:
                    pod_planned_matches.append(PlannedMatch(
                        pod=pod,
                        player_one=player_one,
                        player_two=player_two,
                        round_order=round_order,
                        is_new_round=True,
                        bye_matches_to_replace=(),
                    ))

            planned_matches.extend(sorted(
                pod_planned_matches, key=lambda planned_match: planned_match.round_order))

        return planned_matches

    def plan_round_repack(self, stage):
        from tourney.models import Match

        rounds = list(stage.rounds.order_by('order'))
        stage_matches = list(Match.objects.filter(round__stage=stage).select_related(
            'round', 'player_one__player', 'player_two__player').order_by('round__order', 'id'))
        if not stage_matches:
            return None

        slot_by_match_id = {}
        unscheduled_matches = []
        for pod_matches in self._group_matches_by_shared_pod(stage_matches, unscheduled_matches):
            circle_round_groups = self._group_matches_by_circle_round(pod_matches, unscheduled_matches)
            slots_by_group_index = self._align_groups_with_current_rounds(circle_round_groups, rounds)
            for group_index, group_matches in enumerate(circle_round_groups):
                for match in group_matches:
                    slot_by_match_id[match.id] = slots_by_group_index[group_index]

        busy_player_ids_by_slot = {}
        for match in stage_matches:
            if match.id in slot_by_match_id:
                busy_player_ids_by_slot.setdefault(
                    slot_by_match_id[match.id], set()).update(self._match_player_ids(match))
        for match in unscheduled_matches:
            match_player_ids = self._match_player_ids(match)
            slot = 0
            while busy_player_ids_by_slot.get(slot, set()) & match_player_ids:
                slot += 1
            busy_player_ids_by_slot.setdefault(slot, set()).update(match_player_ids)
            slot_by_match_id[match.id] = slot

        packed_round_count = max(slot_by_match_id.values()) + 1
        if packed_round_count >= len(rounds):
            return None

        kept_rounds = rounds[:packed_round_count]
        moves = tuple(
            MatchRoundMove(match=match, from_round=match.round, to_round=kept_rounds[slot_by_match_id[match.id]])
            for match in stage_matches
            if kept_rounds[slot_by_match_id[match.id]].id != match.round_id
        )
        return RoundRepackPlan(
            kept_rounds=tuple(kept_rounds),
            removed_rounds=tuple(rounds[packed_round_count:]),
            moves=moves,
        )

    def _match_player_ids(self, match):
        return {match.player_one_id, match.player_two_id} - {None}

    def _group_matches_by_shared_pod(self, matches, unscheduled_matches):
        matches_by_pod_id = {}
        for match in matches:
            if match.player_two and match.player_two.pod_id != match.player_one.pod_id:
                unscheduled_matches.append(match)
                continue
            matches_by_pod_id.setdefault(match.player_one.pod_id, []).append(match)
        return list(matches_by_pod_id.values())

    def _group_matches_by_circle_round(self, pod_matches, unscheduled_matches):
        pod_players = sorted(
            {player.id: player for match in pod_matches
             for player in (match.player_one, match.player_two) if player}.values(),
            key=lambda player: (player.seed, player.id))
        circle_round_by_seat = {}
        for circle_round, round_pairs in enumerate(self._generate_round_robin_schedule(pod_players)):
            for player_one, player_two in round_pairs:
                circle_round_by_seat[frozenset(
                    {player_one.id, player_two.id if player_two else None})] = circle_round

        matches_by_circle_round = {}
        claimed_seats = set()
        for match in pod_matches:
            seat = frozenset({match.player_one_id, match.player_two_id})
            if seat in claimed_seats or seat not in circle_round_by_seat:
                unscheduled_matches.append(match)
                continue
            claimed_seats.add(seat)
            matches_by_circle_round.setdefault(circle_round_by_seat[seat], []).append(match)
        return [matches_by_circle_round[circle_round] for circle_round in sorted(matches_by_circle_round)]

    def _align_groups_with_current_rounds(self, circle_round_groups, rounds):
        slot_count = len(circle_round_groups)
        candidate_placements = sorted(
            (
                (-sum(1 for match in group_matches if match.round_id == rounds[slot].id), group_index, slot)
                for group_index, group_matches in enumerate(circle_round_groups)
                for slot in range(min(slot_count, len(rounds)))
            ),
        )
        slots_by_group_index = {}
        taken_slots = set()
        for negative_overlap, group_index, slot in candidate_placements:
            if negative_overlap == 0:
                break
            if group_index in slots_by_group_index or slot in taken_slots:
                continue
            slots_by_group_index[group_index] = slot
            taken_slots.add(slot)
        open_slots = iter(slot for slot in range(slot_count) if slot not in taken_slots)
        for group_index in range(slot_count):
            if group_index not in slots_by_group_index:
                slots_by_group_index[group_index] = next(open_slots)
        return slots_by_group_index

    def is_self_scheduled(self):
        return False

    def supports_missing_match_completion(self):
        return True

    def lets_players_report_any_pending_match(self):
        return True

    def is_elimination_style(self):
        return False

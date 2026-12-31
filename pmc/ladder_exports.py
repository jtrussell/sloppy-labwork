import csv
from collections import namedtuple

from django.utils import timezone

RESULT_COLUMNS = (
    'winner',
    'loser',
    'date',
    'is_forfeit',
    'challenger',
    'defender',
    'challenge_issued',
    'winner_rank_before',
    'winner_rank_after',
    'loser_rank_before',
    'loser_rank_after',
    'is_voided',
)

RankChanges = namedtuple(
    'RankChanges', ['winner_before', 'winner_after', 'loser_before', 'loser_after'])


def write_ladder_results_csv(ladder, output):
    writer = csv.writer(output)
    writer.writerow(RESULT_COLUMNS)
    for challenge in ladder.get_results():
        writer.writerow(get_result_cells(challenge))


def get_result_cells(challenge):
    result = challenge.match.result
    return [
        format_username(result.winner),
        format_username(result.get_loser()),
        format_timestamp(get_result_date(challenge)),
        format_boolean(result.is_forfeit),
        format_username(challenge.challenger),
        format_username(challenge.defender),
        format_timestamp(challenge.issued_on) if challenge.was_issued else '',
        *get_rank_changes(challenge),
        format_boolean(result.is_voided()),
    ]


def get_result_date(challenge):
    result = challenge.match.result
    if not result.is_voided():
        return challenge.resolved_on
    return challenge.respond_by if result.is_forfeit else result.created_on


def get_rank_changes(challenge):
    challenger_rank_before = challenge.challenger_rank_before
    defender_rank_before = challenge.challenger_rank_after
    if challenger_rank_before is None or defender_rank_before is None:
        return RankChanges('', '', '', '')
    return RankChanges(
        winner_before=challenger_rank_before,
        winner_after=defender_rank_before,
        loser_before=defender_rank_before,
        loser_after=defender_rank_before + 1,
    )


def format_username(member):
    return member.user.username if member else ''


def format_timestamp(value):
    return timezone.localtime(value).strftime('%Y-%m-%d %H:%M:%S')


def format_boolean(value):
    return 'TRUE' if value else 'FALSE'

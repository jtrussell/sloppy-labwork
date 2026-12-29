from collections import namedtuple

from django.db.models import Count
from django.urls import reverse
from django.utils.formats import date_format
from django.utils.translation import gettext as _

from .models import BoxLeagueMember, Feature, LadderEntry, Playgroup

SESSION_END_DATE_FORMAT = 'M j'

PlayRow = namedtuple('PlayRow', ['name', 'url', 'facts'])
PlaygroupPlay = namedtuple('PlaygroupPlay', ['playgroup', 'rows'])


def build_playgroup_play_sections(user):
    member_playgroups = list(
        Playgroup.objects.filter(members__user=user, is_global=False).order_by('name', 'pk'))
    enabled_feature_keys_by_playgroup_id = {
        playgroup.pk: playgroup.get_enabled_feature_keys() for playgroup in member_playgroups}
    rows_by_playgroup_id = {}
    for playgroup_id, row in (
        _ladder_rows(user, _playgroup_ids_with(enabled_feature_keys_by_playgroup_id, Feature.Keys.LADDERS))
        + _box_league_rows(user, _playgroup_ids_with(enabled_feature_keys_by_playgroup_id, Feature.Keys.BOX_LEAGUES))
    ):
        rows_by_playgroup_id.setdefault(playgroup_id, []).append(row)
    return [
        PlaygroupPlay(playgroup, rows_by_playgroup_id[playgroup.pk])
        for playgroup in member_playgroups
        if playgroup.pk in rows_by_playgroup_id
    ]


def _playgroup_ids_with(enabled_feature_keys_by_playgroup_id, feature_key):
    return [
        playgroup_id
        for playgroup_id, enabled_feature_keys in enabled_feature_keys_by_playgroup_id.items()
        if feature_key in enabled_feature_keys
    ]


def _ladder_rows(user, playgroup_ids):
    entries = LadderEntry.objects.filter(
        member__user=user,
        ladder__playgroup_id__in=playgroup_ids,
    ).select_related('ladder__playgroup').annotate(
        num_players=Count('ladder__entries'),
    ).order_by('ladder__name', 'ladder_id')
    return [(entry.ladder.playgroup_id, _ladder_row(entry)) for entry in entries]


def _ladder_row(entry):
    ladder = entry.ladder
    return PlayRow(
        name=ladder.name,
        url=reverse('pmc-pg-ladder-detail', kwargs={'slug': ladder.playgroup.slug, 'ladder_id': ladder.pk}),
        facts=[
            _('Ladder'),
            _('#%(position)s of %(num_players)s') % {
                'position': entry.position, 'num_players': entry.num_players},
        ],
    )


def _box_league_rows(user, playgroup_ids):
    roster_entries = BoxLeagueMember.objects.filter(
        member__user=user,
        league__playgroup_id__in=playgroup_ids,
    ).select_related('league__playgroup').order_by('league__name', 'league_id')
    return [
        (roster_entry.league.playgroup_id, _box_league_row(roster_entry))
        for roster_entry in roster_entries
    ]


def _box_league_row(roster_entry):
    league = roster_entry.league
    return PlayRow(
        name=league.name,
        url=reverse('pmc-pg-box-league-detail', kwargs={'slug': league.playgroup.slug, 'league_id': league.pk}),
        facts=[_('Box League')] + _box_standing_facts(league, roster_entry.member_id),
    )


def _box_standing_facts(league, member_id):
    session = league.get_active_session()
    assignment = session.assignments.filter(member_id=member_id).first() if session else None
    if assignment is None or assignment.is_dropped():
        return []
    facts = [session.get_box_names_by_id()[assignment.box_id]]
    if session.ends_on:
        facts.append(_('Ends %(date)s') % {'date': date_format(session.ends_on, SESSION_END_DATE_FORMAT)})
    return facts

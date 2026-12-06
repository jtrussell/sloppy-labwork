import math

from django.db import migrations


def default_box_name(position):
    return chr(ord('A') + position - 1) if position <= 26 else str(position)


def give_sessions_their_own_shape(apps, schema_editor):
    BoxLeagueSession = apps.get_model('pmc', 'BoxLeagueSession')
    BoxLeagueTier = apps.get_model('pmc', 'BoxLeagueTier')
    BoxSessionTier = apps.get_model('pmc', 'BoxSessionTier')
    Box = apps.get_model('pmc', 'Box')

    for session in BoxLeagueSession.objects.select_related('league'):
        league = session.league
        league_tier_names_by_level = dict(
            BoxLeagueTier.objects.filter(league=league).values_list('level', 'name'))
        boxes_by_level = {}
        for box in Box.objects.filter(session=session).order_by('level', 'ordinal'):
            boxes_by_level.setdefault(box.level, []).append(box)
        occupied_levels = sorted(boxes_by_level)
        for level_index, level in enumerate(occupied_levels):
            boxes_on_level = boxes_by_level[level]
            tier = BoxSessionTier.objects.create(
                session=session,
                level=level,
                name=league_tier_names_by_level.get(level) or f'Tier {level}',
            )
            is_bottom_level = level_index == len(occupied_levels) - 1
            relegation_count = league.relegation_count
            if not is_bottom_level:
                boxes_on_level_below = boxes_by_level[occupied_levels[level_index + 1]]
                relegation_count = math.ceil(
                    league.relegation_count * len(boxes_on_level_below) / len(boxes_on_level))
            for position, box in enumerate(boxes_on_level, start=1):
                box.tier = tier
                box.name = default_box_name(position)
                box.promotion_count = league.promotion_count
                box.relegation_count = relegation_count
                box.save(update_fields=['tier', 'name', 'promotion_count', 'relegation_count'])


def restore_box_levels(apps, schema_editor):
    Box = apps.get_model('pmc', 'Box')
    for box in Box.objects.exclude(tier=None).select_related('tier'):
        box.level = box.tier.level
        box.save(update_fields=['level'])


class Migration(migrations.Migration):

    dependencies = [
        ('pmc', '0115_box_session_shape'),
    ]

    operations = [
        migrations.RunPython(give_sessions_their_own_shape, restore_box_levels),
    ]

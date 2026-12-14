from django.db.models import Count
from decks.models import Deck
from lineups.models import Lineup
from ..accounts import account_not_linked_message, get_site_user_for_discord_id
from ..links import absolute_url
from ..text import truncate
from ..registry import (
    Command,
    COMMAND_TYPE_CHAT_INPUT,
    OPTION_TYPE_SUB_COMMAND,
    OPTION_TYPE_STRING,
    choice,
)
from ..responses import (
    ephemeral_message,
    embed_message,
    autocomplete_choices,
)

COMMAND_NAME = 'lineup'
SUBCOMMAND_LIST = 'list'
SUBCOMMAND_SHOW = 'show'
OPTION_LINEUP = 'lineup'
OPTION_VERSION = 'version'

LIST_LIMIT = 10
MAX_CHOICES = 25
MAX_CHOICE_NAME_LENGTH = 100
MAX_EMBED_TITLE_LENGTH = 256
MAX_EMBED_DESCRIPTION_LENGTH = 4096

SHAREABLE_VISIBILITIES = (Lineup.Visibility.PUBLIC, Lineup.Visibility.UNLISTED)

LINEUP_NOT_FOUND_MESSAGE = 'I couldn\'t find that lineup, or you don\'t have access to it.'
VERSION_NOT_FOUND_MESSAGE = 'I couldn\'t find a version of that lineup to show you.'
PRIVATE_LINEUP_MESSAGE = 'That lineup is private, so I won\'t post it in the channel. Make it public or unlisted on Sloppy Labwork first.'
NO_DECKS_MESSAGE = 'No decks in this version yet.'
UNNAMED_DECK = 'Unnamed deck'

definition = {
    'name': COMMAND_NAME,
    'type': COMMAND_TYPE_CHAT_INPUT,
    'description': 'Browse your Sloppy Labwork lineups',
    'options': [
        {
            'name': SUBCOMMAND_LIST,
            'description': 'List your most recently updated lineups',
            'type': OPTION_TYPE_SUB_COMMAND,
        },
        {
            'name': SUBCOMMAND_SHOW,
            'description': 'Show the decks in a lineup',
            'type': OPTION_TYPE_SUB_COMMAND,
            'options': [
                {
                    'name': OPTION_LINEUP,
                    'description': 'Lineup name or code',
                    'type': OPTION_TYPE_STRING,
                    'required': True,
                    'autocomplete': True,
                },
                {
                    'name': OPTION_VERSION,
                    'description': 'Lineup version (defaults to the latest public or unlisted version)',
                    'type': OPTION_TYPE_STRING,
                    'required': False,
                    'autocomplete': True,
                },
            ],
        },
    ],
}


def no_lineups_message():
    create_url = absolute_url('lineups-create')
    return f'You don\'t have any lineups yet. Create one at {create_url}'


def find_viewable_lineup(lineup_value, user):
    lineup = Lineup.objects.select_related('format').filter(code=lineup_value).first()
    if lineup is None and user.is_authenticated:
        lineup = user.lineups.select_related('format').filter(name__iexact=lineup_value).first()
    if lineup is None or not lineup.can_view(user):
        return None
    return lineup


def get_visible_versions_newest_first(lineup, user):
    return lineup.get_visible_versions(user).order_by('-sort_order')


def find_viewable_version(lineup, version_value, user):
    if not version_value:
        return get_visible_versions_newest_first(lineup, user).first()
    version = lineup.versions.filter(code=version_value).first()
    if version is None:
        version = get_visible_versions_newest_first(lineup, user).filter(name__iexact=version_value).first()
    if version is None or not version.can_view(user):
        return None
    return version


def is_shareable(version):
    return version.get_effective_visibility() in SHAREABLE_VISIBILITIES


def find_latest_shareable_version(lineup, user):
    versions_newest_first = get_visible_versions_newest_first(lineup, user)
    return next((version for version in versions_newest_first if is_shareable(version)), None)


def describe_lineup_in_list(lineup):
    lineup_url = absolute_url('lineups-detail', lineup.code)
    details = [lineup.format.name] if lineup.format else []
    details.append(f'{lineup.version_count} version' + ('' if lineup.version_count == 1 else 's'))
    details.append(f'`{lineup.code}`')
    return f'**[{lineup.name}]({lineup_url})** · ' + ' · '.join(details)


def describe_deck_in_version(position, deck):
    houses = [house.name for house in (deck.house_1, deck.house_2, deck.house_3) if house]
    details = ([deck.set.short_name] if deck.set else []) + ([' / '.join(houses)] if houses else [])
    deck_links = [
        f'[DoK]({Deck.get_dok_url_from_id(deck.id)})',
        f'[MV]({Deck.get_master_vault_ui_url_from_id(deck.id)})',
    ]
    return f'{position}. **{deck.name or UNNAMED_DECK}** · ' + ' · '.join(details + deck_links)


def build_version_embed(version):
    lineup = version.lineup
    version_decks = version.version_decks.select_related(
        'deck__set', 'deck__house_1', 'deck__house_2', 'deck__house_3')
    deck_lines = [
        describe_deck_in_version(position, version_deck.deck)
        for position, version_deck in enumerate(version_decks, start=1)
    ]
    footer_parts = ([lineup.format.name] if lineup.format else []) + [version.code]
    return {
        'title': truncate(f'{lineup.name} — {version.name}', MAX_EMBED_TITLE_LENGTH),
        'url': absolute_url('lineups-version-detail', version.code),
        'description': truncate('\n'.join(deck_lines) or NO_DECKS_MESSAGE, MAX_EMBED_DESCRIPTION_LENGTH),
        'footer': {'text': ' · '.join(footer_parts)},
    }


def list_lineups(interaction, user):
    if not user.is_authenticated:
        return ephemeral_message(account_not_linked_message())
    lineups = list(
        user.lineups.select_related('format')
        .annotate(version_count=Count('versions'))[:LIST_LIMIT]
    )
    if not lineups:
        return ephemeral_message(no_lineups_message())
    embed = {
        'title': 'Your lineups',
        'url': absolute_url('lineups-list'),
        'description': truncate(
            '\n'.join(describe_lineup_in_list(lineup) for lineup in lineups),
            MAX_EMBED_DESCRIPTION_LENGTH),
    }
    return embed_message([embed], ephemeral=True)


def show_lineup(interaction, user):
    lineup = find_viewable_lineup(interaction.option(OPTION_LINEUP), user)
    if lineup is None:
        return ephemeral_message(LINEUP_NOT_FOUND_MESSAGE)
    requested_version = interaction.option(OPTION_VERSION)
    viewable_version = find_viewable_version(lineup, requested_version, user)
    if viewable_version is None:
        return ephemeral_message(VERSION_NOT_FOUND_MESSAGE)
    version = viewable_version if requested_version else find_latest_shareable_version(lineup, user)
    if version is None or not is_shareable(version):
        return ephemeral_message(PRIVATE_LINEUP_MESSAGE)
    return embed_message([build_version_embed(version)])


SUBCOMMAND_HANDLERS = {
    SUBCOMMAND_LIST: list_lineups,
    SUBCOMMAND_SHOW: show_lineup,
}


def handle(interaction):
    user = get_site_user_for_discord_id(interaction.user_id)
    return SUBCOMMAND_HANDLERS[interaction.subcommand_name](interaction, user)


def lineup_choices(user, query):
    if not user.is_authenticated:
        return []
    lineups = user.lineups.filter(name__icontains=query)[:MAX_CHOICES]
    return [choice(truncate(lineup.name, MAX_CHOICE_NAME_LENGTH), lineup.code) for lineup in lineups]


def version_choices(user, lineup_value, query):
    lineup = find_viewable_lineup(lineup_value, user) if lineup_value else None
    if lineup is None:
        return []
    versions = get_visible_versions_newest_first(lineup, user).filter(name__icontains=query)[:MAX_CHOICES]
    return [choice(truncate(version.name, MAX_CHOICE_NAME_LENGTH), version.code) for version in versions]


def autocomplete(interaction):
    user = get_site_user_for_discord_id(interaction.user_id)
    focused_option = interaction.focused_option or {}
    query = focused_option.get('value', '')
    if focused_option.get('name') == OPTION_LINEUP:
        return autocomplete_choices(lineup_choices(user, query))
    if focused_option.get('name') == OPTION_VERSION:
        return autocomplete_choices(version_choices(user, interaction.option(OPTION_LINEUP), query))
    return autocomplete_choices([])


HELP_TEXT = (
    'Your Discord account must be linked to your Sloppy Labwork account to see your own lineups. '
    'Paste a lineup code (e.g. `lnp_ABC123`) to view someone else\'s public or unlisted lineup. '
    'Lineups are posted in the channel for everyone, so only public or unlisted lineups can be shown.'
)

command = Command(
    definition,
    handle,
    autocomplete=autocomplete,
    help_text=HELP_TEXT,
)

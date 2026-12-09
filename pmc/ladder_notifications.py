import logging

from allauth.socialaccount.models import SocialAccount
from django.conf import settings
from django.core.mail import send_mail
from django.db import transaction
from django.template import loader
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _

from . import discord_webhooks

logger = logging.getLogger(__name__)

CHALLENGE_ISSUED_COLOR = 0xFFB400
RESULT_RECORDED_COLOR = 0x2BC98A
TEST_MESSAGE_COLOR = 0x8FD3FA
MADLAD_ASCENDED_COLOR = 0xE4572E


def run_safely(notification, *args):
    try:
        notification(*args)
    except Exception:
        logger.exception('Ladder notification %s failed', notification.__name__)


def notify_after_commit(notification, *args):
    transaction.on_commit(lambda: run_safely(notification, *args))


def keychain_url(view_name, **kwargs):
    base_url = getattr(settings, 'PMC_SITE_URL', '').rstrip('/')
    if not base_url:
        return None
    return base_url + reverse(view_name, urlconf='pmc.urls', kwargs=kwargs)


def ladder_url(ladder):
    return keychain_url('pmc-pg-ladder-detail', slug=ladder.playgroup.slug, ladder_id=ladder.pk)


def discord_id_for(member):
    return SocialAccount.objects.filter(
        user_id=member.user_id, provider='discord').values_list('uid', flat=True).first()


def notify_challenge_issued(challenge_id, challenger_rank, defender_rank, is_from_next_available_queue=False):
    challenge = load_challenge(challenge_id)
    email_challenged_player(challenge, challenger_rank, defender_rank)
    if is_from_next_available_queue:
        email_queued_challenger(challenge, challenger_rank, defender_rank)
    discord_webhooks.post_message_in_background(
        challenge.ladder.discord_webhook_url,
        challenge_issued_message(challenge, challenger_rank, defender_rank, is_from_next_available_queue),
    )


def notify_result_recorded(challenge_id, challenger_new_rank):
    challenge = load_challenge(challenge_id)
    discord_webhooks.post_message_in_background(
        challenge.ladder.discord_webhook_url,
        result_recorded_message(challenge, challenger_new_rank),
    )


def notify_madlad_ascended(entry_id):
    from .models import LadderEntry
    entry = LadderEntry.objects.select_related('ladder__playgroup', 'member__user').get(pk=entry_id)
    discord_webhooks.post_message_in_background(
        entry.ladder.discord_webhook_url, madlad_ascended_message(entry))


def send_test_message(ladder):
    embed = ladder_embed(
        ladder,
        title=_('KeyChain is connected to %(ladder)s') % {'ladder': ladder.name},
        description=_('Challenges and results for this ladder will be posted here.'),
        color=TEST_MESSAGE_COLOR,
    )
    return discord_webhooks.post_message(
        ladder.discord_webhook_url, discord_webhooks.build_message(embed))


def load_challenge(challenge_id):
    from .models import LadderChallenge
    return LadderChallenge.objects.select_related(
        'ladder__playgroup',
        'match__player_one__user',
        'match__player_two__user',
        'match__result__winner',
    ).get(pk=challenge_id)


def email_challenged_player(challenge, challenger_rank, defender_rank):
    send_challenge_email(
        challenge,
        challenger_rank,
        defender_rank,
        recipient=challenge.defender,
        subject=_('%(challenger)s challenged you on %(ladder)s') % {
            'challenger': challenge.challenger, 'ladder': challenge.ladder.name},
        message=_('%(challenger)s (#%(challenger_rank)s) challenged you (#%(defender_rank)s) on %(ladder)s. Record the result by %(respond_by)s.') % {
            'challenger': challenge.challenger,
            'challenger_rank': challenger_rank,
            'defender_rank': defender_rank,
            'ladder': challenge.ladder.name,
            'respond_by': respond_by_date(challenge),
        },
        html_template_name='pmc/email-ladder-challenge.html',
    )


def email_queued_challenger(challenge, challenger_rank, defender_rank):
    send_challenge_email(
        challenge,
        challenger_rank,
        defender_rank,
        recipient=challenge.challenger,
        subject=_('Your Next Available challenge on %(ladder)s is against %(defender)s') % {
            'ladder': challenge.ladder.name, 'defender': challenge.defender},
        message=_('You (#%(challenger_rank)s) were in line for the next available challenge on %(ladder)s and have been matched against %(defender)s (#%(defender_rank)s). Record the result by %(respond_by)s.') % {
            'challenger_rank': challenger_rank,
            'ladder': challenge.ladder.name,
            'defender': challenge.defender,
            'defender_rank': defender_rank,
            'respond_by': respond_by_date(challenge),
        },
        html_template_name='pmc/email-ladder-next-available.html',
    )


def respond_by_date(challenge):
    return timezone.localtime(challenge.respond_by).strftime('%b %d')


def wants_challenge_emails(ladder, member):
    from .models import LadderEntry
    return bool(member.user.email) and LadderEntry.objects.filter(
        ladder=ladder, member=member, email_on_challenge=True).exists()


def send_challenge_email(challenge, challenger_rank, defender_rank, recipient, subject, message, html_template_name):
    if not wants_challenge_emails(challenge.ladder, recipient):
        return
    try:
        send_mail(
            subject=subject,
            message=message,
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[recipient.user.email],
            fail_silently=True,
            html_message=loader.render_to_string(html_template_name, {
                'challenge': challenge,
                'challenger_rank': challenger_rank,
                'defender_rank': defender_rank,
                'ladder_url': ladder_url(challenge.ladder),
            }),
        )
    except Exception:
        logger.exception('Could not send the ladder challenge email for challenge %s', challenge.pk)


def ladder_embed(ladder, title, description, color, fields=()):
    embed = {
        'title': discord_webhooks.truncate(title, discord_webhooks.EMBED_TITLE_LIMIT),
        'description': discord_webhooks.truncate(description, discord_webhooks.EMBED_DESCRIPTION_LIMIT),
        'color': color,
        'fields': [
            {
                'name': name,
                'value': discord_webhooks.truncate(value, discord_webhooks.EMBED_FIELD_VALUE_LIMIT),
                'inline': True,
            }
            for name, value in fields
        ],
        'footer': {'text': discord_webhooks.truncate(ladder.playgroup.name, discord_webhooks.EMBED_FOOTER_LIMIT)},
        'timestamp': timezone.now().isoformat(),
    }
    url = ladder_url(ladder)
    if url:
        embed['url'] = url
    return embed


def with_ladder_link(description, ladder):
    url = ladder_url(ladder)
    if not url:
        return description
    return '%s\n\n[%s](%s)' % (description, _('View the ladder'), url)


def challenge_issued_message(challenge, challenger_rank, defender_rank, is_from_next_available_queue=False):
    escape = discord_webhooks.escape_markdown
    fields = [(_('Result due'), discord_webhooks.discord_timestamp(challenge.respond_by))]
    mentioned_members = [challenge.defender]
    if is_from_next_available_queue:
        fields.append((_('Issued by'), _('Next Available')))
        mentioned_members.insert(0, challenge.challenger)
    embed = ladder_embed(
        challenge.ladder,
        title=_('⚔️ New challenge on %(ladder)s') % {'ladder': challenge.ladder.name},
        description=with_ladder_link(_('**%(challenger)s** (#%(challenger_rank)s) challenged **%(defender)s** (#%(defender_rank)s)') % {
            'challenger': escape(challenge.challenger),
            'challenger_rank': challenger_rank,
            'defender': escape(challenge.defender),
            'defender_rank': defender_rank,
        }, challenge.ladder),
        color=CHALLENGE_ISSUED_COLOR,
        fields=fields,
    )
    return discord_webhooks.build_message(embed, [discord_id_for(member) for member in mentioned_members])


def result_description(challenge):
    escape = discord_webhooks.escape_markdown
    result = challenge.match.result
    if result.is_tie():
        return _('**%(first)s** and **%(second)s** tied') % {
            'first': escape(challenge.challenger), 'second': escape(challenge.defender)}
    names = {'winner': escape(result.winner), 'loser': escape(result.get_loser())}
    if result.is_forfeit:
        return _('**%(winner)s** won by forfeit over **%(loser)s**') % names
    return _('**%(winner)s** beat **%(loser)s**') % names


def madlad_ascended_message(entry):
    discord_id = discord_id_for(entry.member)
    champion = f'<@{discord_id}>' if discord_id else discord_webhooks.escape_markdown(entry.member)
    embed = ladder_embed(
        entry.ladder,
        title=_('🔥 Mad Mab x%(count)s on %(ladder)s') % {
            'count': entry.madlad_count, 'ladder': entry.ladder.name},
        description=with_ladder_link(_('**%(name)s** gave up the #1 spot to climb again from the bottom.') % {
            'name': discord_webhooks.escape_markdown(entry.member)}, entry.ladder),
        color=MADLAD_ASCENDED_COLOR,
    )
    message = discord_webhooks.build_message(embed, [discord_id])
    message['content'] = _('The Crucible trembles. A champion ascends. Rise again, %(champion)s.') % {
        'champion': champion}
    return message


def result_recorded_message(challenge, challenger_new_rank):
    fields = []
    if challenger_new_rank is not None:
        fields.append((_('Ladder'), _('%(name)s moves up to #%(rank)s') % {
            'name': discord_webhooks.escape_markdown(challenge.challenger), 'rank': challenger_new_rank}))
    if not challenge.was_issued:
        fields.append((_('Challenge'), _('Played without a challenge')))
    embed = ladder_embed(
        challenge.ladder,
        title=_('🏁 Result on %(ladder)s') % {'ladder': challenge.ladder.name},
        description=with_ladder_link(result_description(challenge), challenge.ladder),
        color=RESULT_RECORDED_COLOR,
        fields=fields,
    )
    return discord_webhooks.build_message(embed)

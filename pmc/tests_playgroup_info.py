from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse

from .forms import PlaygroupLinksForm
from .models import (
    Event, EventResult, Playgroup, PlaygroupEvent, PlaygroupJoinRequest, PlaygroupMember, PlaygroupVenue, Venue)

SIMPLE_STORAGES = {
    'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
    'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
}
LINK_FIELD_NAMES = ('website_url', 'facebook_url', 'instagram_url', 'x_url', 'bluesky_url', 'discord_url')


class PlaygroupInfoTestBase(TestCase):
    def setUp(self):
        self.playgroup = Playgroup.objects.create(name='Info Group', slug='info-group')
        self.organizer = self.create_member('Organizer', is_staff=True)
        self.player = self.create_member('Player')
        self.manage_url = reverse('pmc-pg-manage', kwargs={'slug': self.playgroup.slug})
        self.home_url = reverse('pmc-pg-detail', kwargs={'slug': self.playgroup.slug})

    def create_member(self, username, is_staff=False):
        user = User.objects.create_user(username=username)
        PlaygroupMember.objects.create(playgroup=self.playgroup, user=user, is_staff=is_staff)
        return user

    def post_links(self, **links):
        data = {f'links-{field_name}': '' for field_name in LINK_FIELD_NAMES}
        data.update({f'links-{field_name}': url for field_name, url in links.items()})
        data['submitted_form'] = 'links'
        return self.client.post(self.manage_url, data)

    def add_primary_venue(self, **venue_fields):
        venue = Venue.objects.create(
            name='The Gilded Gauntlet', slug='gilded-gauntlet', address='12 Archon Way\nHub City', **venue_fields)
        PlaygroupVenue.objects.create(playgroup=self.playgroup, venue=venue)
        self.playgroup.primary_venue = venue
        self.playgroup.save()
        return venue


class PlaygroupLinksFormTests(TestCase):
    def setUp(self):
        self.playgroup = Playgroup.objects.create(name='Form Group', slug='form-group')

    def links_form(self, **links):
        return PlaygroupLinksForm(links, instance=self.playgroup)

    def test_every_link_is_optional(self):
        self.assertTrue(self.links_form().is_valid())

    def test_accepts_a_link_on_each_platform(self):
        form = self.links_form(
            website_url='https://example.org/keyforge',
            facebook_url='https://www.facebook.com/groups/keyforge',
            instagram_url='https://instagram.com/keyforge',
            x_url='https://twitter.com/keyforge',
            bluesky_url='https://bsky.app/profile/keyforge.bsky.social',
            discord_url='https://discord.gg/keyforge',
        )
        self.assertTrue(form.is_valid(), form.errors)

    def test_rejects_a_link_that_is_not_https(self):
        form = self.links_form(website_url='http://example.org')
        self.assertIn('website_url', form.errors)

    def test_rejects_a_link_on_another_platform(self):
        form = self.links_form(bluesky_url='https://x.com/keyforge')
        self.assertIn('bluesky_url', form.errors)

    def test_rejects_a_lookalike_host(self):
        form = self.links_form(discord_url='https://notdiscord.gg/keyforge')
        self.assertIn('discord_url', form.errors)


@override_settings(STORAGES=SIMPLE_STORAGES)
class PlaygroupLinksManageTests(PlaygroupInfoTestBase):
    def test_manage_page_tells_staff_that_links_and_venues_are_public(self):
        self.client.force_login(self.organizer)
        response = self.client.get(self.manage_url)
        self.assertContains(response, "These links are shown publicly on your playgroup's home page.")
        self.assertContains(response, 'Venue names and addresses are shown publicly on KeyChain.')

    def test_add_venue_page_tells_staff_that_venues_are_public(self):
        self.client.force_login(self.organizer)
        response = self.client.get(reverse('pmc-pg-venue-add', kwargs={'slug': self.playgroup.slug}))
        self.assertContains(response, 'Venue names and addresses are shown publicly on KeyChain.')

    def test_staff_can_save_links(self):
        self.client.force_login(self.organizer)
        response = self.post_links(website_url='https://example.org', discord_url='https://discord.gg/keyforge')
        self.assertRedirects(response, self.home_url)
        self.playgroup.refresh_from_db()
        self.assertEqual(self.playgroup.website_url, 'https://example.org')
        self.assertEqual(self.playgroup.discord_url, 'https://discord.gg/keyforge')
        self.assertIsNone(self.playgroup.facebook_url)

    def test_staff_can_clear_a_link(self):
        Playgroup.objects.filter(pk=self.playgroup.pk).update(website_url='https://example.org')
        self.client.force_login(self.organizer)
        self.post_links()
        self.playgroup.refresh_from_db()
        self.assertIsNone(self.playgroup.website_url)

    def test_saving_links_leaves_playgroup_details_alone(self):
        self.client.force_login(self.organizer)
        self.post_links(website_url='https://example.org')
        self.playgroup.refresh_from_db()
        self.assertEqual(self.playgroup.name, 'Info Group')
        self.assertEqual(self.playgroup.slug, 'info-group')

    def test_invalid_link_is_shown_with_its_error_and_not_saved(self):
        self.client.force_login(self.organizer)
        response = self.post_links(facebook_url='https://example.org/not-facebook')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Enter a link on facebook.com, fb.com, fb.me.')
        self.playgroup.refresh_from_db()
        self.assertIsNone(self.playgroup.facebook_url)

    def test_saving_playgroup_details_leaves_links_alone(self):
        Playgroup.objects.filter(pk=self.playgroup.pk).update(website_url='https://example.org')
        self.client.force_login(self.organizer)
        self.client.post(self.manage_url, {
            'name': 'Renamed Group', 'slug': 'info-group', 'event_default_is_digital': 'False', 'description': ''})
        self.playgroup.refresh_from_db()
        self.assertEqual(self.playgroup.name, 'Renamed Group')
        self.assertEqual(self.playgroup.website_url, 'https://example.org')

    def test_non_staff_member_cannot_save_links(self):
        self.client.force_login(self.player)
        response = self.post_links(website_url='https://example.org')
        self.assertEqual(response.status_code, 403)
        self.playgroup.refresh_from_db()
        self.assertIsNone(self.playgroup.website_url)


@override_settings(STORAGES=SIMPLE_STORAGES)
class PlaygroupHomeInfoTests(PlaygroupInfoTestBase):
    def test_visitor_sees_the_links_that_were_provided(self):
        Playgroup.objects.filter(pk=self.playgroup.pk).update(
            website_url='https://example.org', bluesky_url='https://bsky.app/profile/keyforge.bsky.social')
        response = self.client.get(self.home_url)
        self.assertContains(response, 'href="https://example.org"')
        self.assertContains(response, 'href="https://bsky.app/profile/keyforge.bsky.social"')
        self.assertContains(response, 'aria-label="Bluesky"')
        self.assertNotContains(response, 'aria-label="Facebook"')

    def test_no_link_row_without_links(self):
        response = self.client.get(self.home_url)
        self.assertNotContains(response, 'rel="noopener noreferrer nofollow"')

    def test_visitor_sees_a_map_of_the_primary_venue(self):
        self.add_primary_venue(latitude=Decimal('44.977800'), longitude=Decimal('-93.265000'))
        response = self.client.get(self.home_url)
        self.assertContains(response, 'Where We Play')
        self.assertContains(response, 'The Gilded Gauntlet')
        self.assertContains(
            response, 'src="https://www.google.com/maps?q=44.977800%2C-93.265000&amp;output=embed"')

    def test_map_falls_back_to_the_address_without_coordinates(self):
        venue = self.add_primary_venue()
        self.assertEqual(
            venue.get_map_embed_url(), 'https://www.google.com/maps?q=12+Archon+Way+Hub+City&output=embed')

    def test_no_map_without_a_primary_venue(self):
        response = self.client.get(self.home_url)
        self.assertNotContains(response, 'Where We Play')
        self.assertNotContains(response, '<iframe')

    def test_visitor_gets_directions_to_the_primary_venue(self):
        venue = self.add_primary_venue()
        self.assertEqual(
            venue.get_directions_url(),
            'https://www.google.com/maps/dir/?api=1&destination=12+Archon+Way+Hub+City')
        response = self.client.get(self.home_url)
        self.assertContains(response, 'Get Directions')
        self.assertContains(
            response, 'href="https://www.google.com/maps/dir/?api=1&amp;destination=12+Archon+Way+Hub+City"')


@override_settings(STORAGES=SIMPLE_STORAGES)
class PlaygroupHomeSharingTests(PlaygroupInfoTestBase):
    def describe_playgroup(self, description):
        Playgroup.objects.filter(pk=self.playgroup.pk).update(description=description)

    def test_page_is_titled_with_the_playgroup_name(self):
        response = self.client.get(self.home_url)
        self.assertContains(response, '<title>Info Group · KeyChain</title>', html=True)
        self.assertContains(response, '<meta property="og:title" content="Info Group">', html=True)
        self.assertContains(
            response, f'<meta property="og:url" content="http://testserver{self.home_url}">', html=True)

    def test_summary_is_the_description_as_plain_text(self):
        self.describe_playgroup('# Welcome\n\nWe play **"Archon"** at [the shop](https://example.org) & online.')
        response = self.client.get(self.home_url)
        self.assertEqual(response.context['page_summary'], 'Welcome We play "Archon" at the shop & online.')
        self.assertContains(
            response,
            '<meta name="description" content="Welcome We play &quot;Archon&quot; at the shop &amp; online.">',
            html=True)
        self.assertContains(
            response,
            '<meta property="og:description" content="Welcome We play &quot;Archon&quot; at the shop &amp; online.">',
            html=True)

    def test_long_summary_is_shortened(self):
        self.describe_playgroup('KeyForge ' * 100)
        response = self.client.get(self.home_url)
        self.assertLessEqual(len(response.context['page_summary']), 200)

    def test_summary_without_a_description_names_the_playgroup(self):
        response = self.client.get(self.home_url)
        self.assertEqual(
            response.context['page_summary'],
            'Info Group is on KeyChain. See upcoming KeyForge events and join the group.')

    def test_logo_is_the_share_image_only_when_the_playgroup_has_one(self):
        self.assertNotContains(self.client.get(self.home_url), 'og:image')
        Playgroup.objects.filter(pk=self.playgroup.pk).update(logo_src='https://example.org/logo.png')
        self.assertContains(
            self.client.get(self.home_url),
            '<meta property="og:image" content="https://example.org/logo.png">', html=True)

    def test_playgroup_without_a_logo_shows_the_placeholder(self):
        response = self.client.get(self.home_url)
        self.assertContains(response, f'src="{self.playgroup.get_logo_src()}"')


@override_settings(STORAGES=SIMPLE_STORAGES)
class PlaygroupHomeJoinTests(PlaygroupInfoTestBase):
    def setUp(self):
        super().setUp()
        self.join_url = reverse('pmc-pg-join', kwargs={'slug': self.playgroup.slug})
        self.visitor = User.objects.create_user(username='Visitor')

    def test_signed_out_visitor_is_asked_to_sign_in(self):
        response = self.client.get(self.home_url)
        self.assertContains(
            response, f'<a href="{self.join_url}" class="btn btn--solid">Sign in to join</a>', html=True)

    def test_signed_out_visitor_gets_no_links_to_member_pages(self):
        response = self.client.get(self.home_url)
        self.assertContains(response, '2 Members')
        self.assertNotContains(
            response, f'<a href="{reverse("pmc-pg-members", kwargs={"slug": self.playgroup.slug})}">')
        self.assertNotContains(
            response, f'<a href="{reverse("pmc-pg-events", kwargs={"slug": self.playgroup.slug})}">')

    def test_signed_in_visitor_can_request_to_join(self):
        self.client.force_login(self.visitor)
        response = self.client.get(self.home_url)
        self.assertContains(
            response, f'<a href="{self.join_url}" class="btn btn--solid">Request to join</a>', html=True)

    def test_visitor_with_a_pending_request_sees_that_it_is_pending(self):
        PlaygroupJoinRequest.objects.create(playgroup=self.playgroup, user=self.visitor)
        self.client.force_login(self.visitor)
        response = self.client.get(self.home_url)
        self.assertContains(response, f'<a href="{self.join_url}" class="btn">Request pending</a>', html=True)
        self.assertNotContains(response, 'Request to join')

    def test_cancelled_request_can_be_made_again(self):
        PlaygroupJoinRequest.objects.create(
            playgroup=self.playgroup, user=self.visitor,
            status=PlaygroupJoinRequest.RequestStatuses.CANCELLED)
        self.client.force_login(self.visitor)
        self.assertContains(self.client.get(self.home_url), 'Request to join')

    def test_member_is_not_asked_to_join(self):
        self.client.force_login(self.player)
        self.assertNotContains(self.client.get(self.home_url), self.join_url)

    def test_global_playgroup_has_no_join_action(self):
        Playgroup.objects.filter(pk=self.playgroup.pk).update(is_global=True)
        self.assertNotContains(self.client.get(self.home_url), self.join_url)


@override_settings(STORAGES=SIMPLE_STORAGES)
class PlaygroupHomeStaffPromptTests(PlaygroupInfoTestBase):
    def test_staff_are_told_what_the_page_is_missing(self):
        self.client.force_login(self.organizer)
        response = self.client.get(self.home_url)
        self.assertEqual(
            [str(page_info) for page_info in response.context['missing_page_info']],
            ['a description', 'a primary venue', 'links to your website or socials'])
        self.assertContains(response, 'Help visitors get to know Info Group')

    def test_staff_are_only_told_about_what_is_still_missing(self):
        Playgroup.objects.filter(pk=self.playgroup.pk).update(
            description='We play on Thursdays.', website_url='https://example.org')
        self.client.force_login(self.organizer)
        response = self.client.get(self.home_url)
        self.assertEqual(
            [str(page_info) for page_info in response.context['missing_page_info']], ['a primary venue'])

    def test_no_prompt_when_the_page_is_complete(self):
        self.add_primary_venue()
        Playgroup.objects.filter(pk=self.playgroup.pk).update(
            description='We play on Thursdays.', website_url='https://example.org')
        self.client.force_login(self.organizer)
        self.assertNotContains(self.client.get(self.home_url), 'Help visitors get to know')

    def test_players_and_visitors_are_not_prompted(self):
        self.client.force_login(self.player)
        response = self.client.get(self.home_url)
        self.assertNotIn('missing_page_info', response.context)
        self.assertNotContains(response, 'Help visitors get to know')
        self.client.logout()
        self.assertNotContains(self.client.get(self.home_url), 'Help visitors get to know')


@override_settings(STORAGES=SIMPLE_STORAGES)
class PlaygroupHomeUpcomingEventTests(PlaygroupInfoTestBase):
    def add_upcoming_event(self, **event_fields):
        event = Event.objects.create(
            name='Store Championship', start_date=date.today() + timedelta(days=7), **event_fields)
        PlaygroupEvent.objects.create(playgroup=self.playgroup, event=event)
        return event

    def test_event_shows_its_weekday_and_kind(self):
        event = self.add_upcoming_event(is_casual=True, is_digital=True)
        response = self.client.get(self.home_url)
        self.assertContains(response, f'<span>{event.start_date:%a}</span>', html=True)
        self.assertContains(response, '<span>Open Play</span>', html=True)
        self.assertContains(response, '<span>Online</span>', html=True)

    def test_in_person_tournament_is_not_labelled_online(self):
        self.add_upcoming_event()
        response = self.client.get(self.home_url)
        self.assertContains(response, '<span>Tournament</span>', html=True)
        self.assertNotContains(response, '<span>Online</span>', html=True)

    def test_player_count_is_hidden_until_someone_registers(self):
        event = self.add_upcoming_event()
        self.assertNotContains(self.client.get(self.home_url), 'Players')
        EventResult.objects.create(event=event, user=self.player)
        self.assertContains(self.client.get(self.home_url), '<span>1 Player</span>', html=True)

    def test_event_open_for_registration_offers_to_register(self):
        self.add_upcoming_event(is_accepting_registrations=True)
        self.assertContains(
            self.client.get(self.home_url), '<span class="btn btn--sm wide-only">Register</span>', html=True)

    def test_event_closed_for_registration_does_not_offer_to_register(self):
        self.add_upcoming_event()
        response = self.client.get(self.home_url)
        self.assertNotContains(response, 'Register')
        self.assertNotContains(response, 'Open for registration')

    def test_registered_player_sees_that_they_are_registered(self):
        event = self.add_upcoming_event(is_accepting_registrations=True)
        EventResult.objects.create(event=event, user=self.player)
        self.client.force_login(self.player)
        response = self.client.get(self.home_url)
        self.assertContains(response, '<span class="chip chip--success wide-only">Registered</span>', html=True)
        self.assertNotContains(response, '<span class="btn btn--sm wide-only">Register</span>', html=True)

    def test_only_signed_in_visitors_are_linked_to_every_event(self):
        self.add_upcoming_event()
        events_url = reverse('pmc-pg-events', kwargs={'slug': self.playgroup.slug})
        see_all_link = f'<a href="{events_url}" class="section-heading__action">See all</a>'
        self.assertNotContains(self.client.get(self.home_url), see_all_link, html=True)
        self.client.force_login(self.player)
        self.assertContains(self.client.get(self.home_url), see_all_link, html=True)

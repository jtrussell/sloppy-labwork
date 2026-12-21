from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse

from .forms import PlaygroupLinksForm
from .models import Playgroup, PlaygroupMember, PlaygroupVenue, Venue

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

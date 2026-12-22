from datetime import date, timedelta

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils.text import slugify

from .models import Event, Playgroup, PlaygroupEvent, PlaygroupMember, PlaygroupVenue, Venue

SIMPLE_STORAGES = {
    'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
    'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
}


@override_settings(STORAGES=SIMPLE_STORAGES)
class EventVenueTestBase(TestCase):
    def setUp(self):
        self.playgroup = Playgroup.objects.create(name='Venue Group', slug='venue-group')
        self.organizer = User.objects.create_user(username='Organizer')
        PlaygroupMember.objects.create(playgroup=self.playgroup, user=self.organizer, is_staff=True)
        self.client.force_login(self.organizer)

    def create_venue(self, name):
        return Venue.objects.create(name=name, slug=slugify(name), address=f'1 {name} Street\nHub City')

    def add_venue(self, name, is_primary=False, playgroup=None):
        playgroup = playgroup or self.playgroup
        venue = self.create_venue(name)
        PlaygroupVenue.objects.create(playgroup=playgroup, venue=venue)
        if is_primary:
            playgroup.primary_venue = venue
            playgroup.save()
        return venue

    def add_upcoming_event(self, venue=None, **event_fields):
        event = Event.objects.create(
            name='Store Championship', start_date=date.today() + timedelta(days=7), venue=venue, **event_fields)
        PlaygroupEvent.objects.create(playgroup=self.playgroup, event=event)
        return event

    def event_form_data(self, **overrides):
        data = {
            'name': 'League Night',
            'start_date': date.today().isoformat(),
            'is_casual': 'False',
            'is_digital': 'False',
            'player_count': '0',
        }
        data.update(overrides)
        return data

    def selected_venue_option(self, venue):
        return f'<option value="{venue.pk}" selected>{venue.name}</option>'


class NewEventVenueTests(EventVenueTestBase):
    def setUp(self):
        super().setUp()
        self.new_event_url = reverse('pmc-pg-events-new', kwargs={'slug': self.playgroup.slug})

    def create_event(self, **form_overrides):
        response = self.client.post(self.new_event_url, self.event_form_data(**form_overrides))
        self.assertEqual(response.status_code, 302)
        return Event.objects.get()

    def test_group_with_one_venue_is_not_asked_and_the_event_is_held_there(self):
        venue = self.add_venue('The Gilded Gauntlet', is_primary=True)
        self.assertNotContains(self.client.get(self.new_event_url), 'name="venue"')
        self.assertEqual(self.create_event().venue, venue)

    def test_only_venue_is_used_even_when_it_is_not_marked_primary(self):
        venue = self.add_venue('The Gilded Gauntlet')
        self.assertEqual(self.create_event().venue, venue)

    def test_event_of_a_group_without_venues_has_no_venue(self):
        self.assertNotContains(self.client.get(self.new_event_url), 'name="venue"')
        self.assertIsNone(self.create_event().venue)

    def test_group_with_several_venues_chooses_with_the_primary_selected(self):
        primary_venue = self.add_venue('The Gilded Gauntlet', is_primary=True)
        other_venue = self.add_venue('Archon Arcade')
        response = self.client.get(self.new_event_url)
        self.assertContains(response, self.selected_venue_option(primary_venue), html=True)
        self.assertContains(response, f'<option value="{other_venue.pk}">Archon Arcade</option>', html=True)
        self.assertContains(response, '<option value="">Somewhere else</option>', html=True)

    def test_no_venue_is_selected_when_several_venues_have_no_primary(self):
        self.add_venue('The Gilded Gauntlet')
        self.add_venue('Archon Arcade')
        self.assertContains(
            self.client.get(self.new_event_url), '<option value="" selected>Somewhere else</option>', html=True)

    def test_chosen_venue_is_stored(self):
        self.add_venue('The Gilded Gauntlet', is_primary=True)
        other_venue = self.add_venue('Archon Arcade')
        self.assertEqual(self.create_event(venue=other_venue.pk).venue, other_venue)

    def test_event_can_be_held_somewhere_else(self):
        self.add_venue('The Gilded Gauntlet', is_primary=True)
        self.add_venue('Archon Arcade')
        self.assertIsNone(self.create_event(venue='').venue)

    def test_venue_of_another_group_is_refused(self):
        self.add_venue('The Gilded Gauntlet', is_primary=True)
        self.add_venue('Archon Arcade')
        other_playgroup = Playgroup.objects.create(name='Other Group', slug='other-group')
        foreign_venue = self.add_venue('Rival Hall', playgroup=other_playgroup)
        response = self.client.post(self.new_event_url, self.event_form_data(venue=foreign_venue.pk))
        self.assertEqual(response.status_code, 200)
        self.assertIn('venue', response.context['form'].errors)
        self.assertFalse(Event.objects.exists())

    def test_online_event_has_no_venue(self):
        self.add_venue('The Gilded Gauntlet', is_primary=True)
        self.assertIsNone(self.create_event(is_digital='True').venue)

    def test_online_event_ignores_a_chosen_venue(self):
        self.add_venue('The Gilded Gauntlet', is_primary=True)
        other_venue = self.add_venue('Archon Arcade')
        self.assertIsNone(self.create_event(is_digital='True', venue=other_venue.pk).venue)

    def test_event_stays_put_when_the_group_changes_its_primary_venue(self):
        original_venue = self.add_venue('The Gilded Gauntlet', is_primary=True)
        event = self.create_event()
        self.add_venue('Archon Arcade', is_primary=True)
        event.refresh_from_db()
        self.assertEqual(event.venue, original_venue)


class ManageEventVenueTests(EventVenueTestBase):
    def manage_url(self, event, playgroup=None):
        return reverse('pmc-pg-event-manage', kwargs={'slug': (playgroup or self.playgroup).slug, 'pk': event.pk})

    def update_event(self, event, **form_overrides):
        response = self.client.post(self.manage_url(event), self.event_form_data(**form_overrides))
        self.assertEqual(response.status_code, 302)
        event.refresh_from_db()
        return event

    def test_current_venue_is_selected(self):
        self.add_venue('The Gilded Gauntlet', is_primary=True)
        other_venue = self.add_venue('Archon Arcade')
        event = self.add_upcoming_event(venue=other_venue)
        self.assertContains(self.client.get(self.manage_url(event)), self.selected_venue_option(other_venue), html=True)

    def test_venue_can_be_changed(self):
        primary_venue = self.add_venue('The Gilded Gauntlet', is_primary=True)
        other_venue = self.add_venue('Archon Arcade')
        event = self.add_upcoming_event(venue=primary_venue)
        self.assertEqual(self.update_event(event, venue=other_venue.pk).venue, other_venue)

    def test_switching_to_online_clears_the_venue(self):
        primary_venue = self.add_venue('The Gilded Gauntlet', is_primary=True)
        self.add_venue('Archon Arcade')
        event = self.add_upcoming_event(venue=primary_venue)
        self.assertIsNone(self.update_event(event, is_digital='True', venue=primary_venue.pk).venue)

    def test_group_with_one_venue_is_not_asked_and_the_venue_is_kept(self):
        venue = self.add_venue('The Gilded Gauntlet', is_primary=True)
        event = self.add_upcoming_event(venue=venue)
        self.assertNotContains(self.client.get(self.manage_url(event)), 'name="venue"')
        self.assertEqual(self.update_event(event, name='Renamed').venue, venue)

    def test_event_recorded_without_a_venue_is_not_given_one(self):
        self.add_venue('The Gilded Gauntlet', is_primary=True)
        event = self.add_upcoming_event()
        self.assertIsNone(self.update_event(event, name='Renamed').venue)

    def test_venue_the_group_no_longer_uses_stays_on_the_event(self):
        self.add_venue('The Gilded Gauntlet', is_primary=True)
        former_venue = self.create_venue('Old Haunt')
        event = self.add_upcoming_event(venue=former_venue)
        self.assertContains(
            self.client.get(self.manage_url(event)), self.selected_venue_option(former_venue), html=True)
        self.assertEqual(self.update_event(event, name='Renamed', venue=former_venue.pk).venue, former_venue)

    def test_shared_event_offers_the_venues_of_every_host_group(self):
        home_venue = self.add_venue('The Gilded Gauntlet', is_primary=True)
        other_playgroup = Playgroup.objects.create(name='Other Group', slug='other-group')
        other_venue = self.add_venue('Rival Hall', playgroup=other_playgroup)
        event = self.add_upcoming_event(venue=home_venue)
        PlaygroupEvent.objects.create(playgroup=other_playgroup, event=event)
        response = self.client.get(self.manage_url(event))
        self.assertContains(response, self.selected_venue_option(home_venue), html=True)
        self.assertContains(response, f'<option value="{other_venue.pk}">Rival Hall</option>', html=True)


class EventPageVenueTests(EventVenueTestBase):
    def fetch_event_page(self, event):
        self.client.logout()
        return self.client.get(reverse('pmc-pg-event-detail', kwargs={'slug': self.playgroup.slug, 'pk': event.pk}))

    def test_visitor_sees_where_the_event_is_played(self):
        venue = self.add_venue('The Gilded Gauntlet', is_primary=True)
        response = self.fetch_event_page(self.add_upcoming_event(venue=venue))
        self.assertContains(response, "Where We're Playing")
        self.assertContains(response, '<strong>The Gilded Gauntlet</strong>', html=True)
        self.assertContains(response, '1 The Gilded Gauntlet Street<br>Hub City')
        self.assertContains(response, venue.get_directions_url().replace('&', '&amp;'))

    def test_event_without_a_venue_shows_no_location(self):
        self.add_venue('The Gilded Gauntlet', is_primary=True)
        response = self.fetch_event_page(self.add_upcoming_event())
        self.assertNotContains(response, "Where We're Playing")
        self.assertNotContains(response, 'The Gilded Gauntlet')


class PlaygroupHomeEventVenueTests(EventVenueTestBase):
    def fetch_home(self):
        return self.client.get(reverse('pmc-pg-detail', kwargs={'slug': self.playgroup.slug}))

    def test_upcoming_event_names_its_venue_when_the_group_has_several(self):
        self.add_venue('The Gilded Gauntlet', is_primary=True)
        other_venue = self.add_venue('Archon Arcade')
        self.add_upcoming_event(venue=other_venue)
        self.assertContains(self.fetch_home(), '<span>Archon Arcade</span>', html=True)

    def test_upcoming_event_does_not_repeat_the_groups_only_venue(self):
        venue = self.add_venue('The Gilded Gauntlet', is_primary=True)
        self.add_upcoming_event(venue=venue)
        self.assertNotContains(self.fetch_home(), '<span>The Gilded Gauntlet</span>', html=True)

    def test_upcoming_event_without_a_venue_is_still_listed(self):
        self.add_venue('The Gilded Gauntlet', is_primary=True)
        self.add_venue('Archon Arcade')
        event = self.add_upcoming_event()
        self.assertEqual(list(self.fetch_home().context['upcoming_events']), [event])

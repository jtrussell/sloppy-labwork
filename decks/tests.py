from django.test import TestCase, override_settings
from django.urls import reverse

from .models import ArchonTier, Set

SIMPLE_STORAGES = {
    'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
    'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
}


@override_settings(STORAGES=SIMPLE_STORAGES)
class ArchonTierTest(TestCase):
    def setUp(self):
        self.gold = ArchonTier.objects.get(name='Gold')
        self.bronze = ArchonTier.objects.get(name='Bronze')
        self.cota = Set.objects.create(
            id=341, name='Call of the Archons', src='https://example.com/cota.png',
            archon_tier=self.gold)
        self.aoa = Set.objects.create(
            id=435, name='Age of Ascension', src='https://example.com/aoa.png',
            archon_tier=self.bronze)
        self.unassigned = Set.objects.create(
            id=452, name='Worlds Collide', src='https://example.com/wc.png')

    def get_page_tiers(self):
        response = self.client.get(reverse('decks-archon-tiers'))
        self.assertEqual(response.status_code, 200)
        return response, list(response.context['tiers'])

    def test_initial_tiers_are_seeded_in_order(self):
        self.assertEqual(
            list(ArchonTier.objects.values_list('name', flat=True)),
            ['Ascension', 'Gold', 'Silver', 'Bronze'])

    def test_page_lists_only_tiers_with_sets(self):
        response, tiers = self.get_page_tiers()
        self.assertEqual(tiers, [self.gold, self.bronze])
        self.assertNotContains(response, 'Ascension</h2>')
        self.assertNotContains(response, 'Silver</h2>')

    def test_page_follows_tier_position(self):
        self.bronze.position = 1
        self.bronze.save()
        _, tiers = self.get_page_tiers()
        self.assertEqual(tiers, [self.bronze, self.gold])

    def test_page_shows_each_set_once_under_its_tier_with_its_logo(self):
        dt = Set.objects.create(
            id=496, name='Dark Tidings', src='https://example.com/dt.png',
            archon_tier=self.gold)
        response, tiers = self.get_page_tiers()
        self.assertEqual(tiers, [self.gold, self.bronze])
        self.assertEqual(list(tiers[0].sets.all()), [self.cota, dt])
        self.assertContains(response, 'https://example.com/cota.png', count=1)
        self.assertNotContains(response, 'Worlds Collide')

    def test_page_without_assigned_sets_shows_empty_state(self):
        Set.objects.update(archon_tier=None)
        response, tiers = self.get_page_tiers()
        self.assertEqual(tiers, [])
        self.assertContains(response, 'empty-state')

    def test_deleting_a_tier_unassigns_its_sets(self):
        self.gold.delete()
        self.cota.refresh_from_db()
        self.assertIsNone(self.cota.archon_tier)


class SetShortNameTest(TestCase):
    def test_blank_short_name_defaults_to_full_name(self):
        deck_set = Set.objects.create(id=907, name='Discovery', src='https://example.com/d.png')
        self.assertEqual(deck_set.short_name, 'Discovery')

    def test_given_short_name_is_kept(self):
        deck_set = Set.objects.create(
            id=341, name='Call of the Archons', short_name='CotA', src='https://example.com/c.png')
        self.assertEqual(deck_set.short_name, 'CotA')

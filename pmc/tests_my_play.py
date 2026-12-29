from datetime import date, timedelta

from django.contrib.auth.models import User
from django.test import override_settings
from django.urls import reverse
from django.utils.formats import date_format

from . import my_play
from .models import BoxLeague, Feature, Ladder, Playgroup
from .tests_my_keychain import SIMPLE_STORAGES, MyKeychainTestBase


class MyPlayTestBase(MyKeychainTestBase):
    def setUp(self):
        super().setUp()
        self.session_ends_on = date.today() + timedelta(days=20)

    def sections(self):
        return my_play.build_playgroup_play_sections(self.viewer.user)

    def rows(self):
        return [row for section in self.sections() for row in section.rows]

    def create_ladder(self, name, members, playgroup=None):
        ladder = Ladder.objects.create(playgroup=playgroup or self.playgroup, name=name)
        for member in members:
            ladder.add_member(member)
        return ladder

    def create_box_league(self, name, members, playgroup=None):
        league = BoxLeague.objects.create(playgroup=playgroup or self.playgroup, name=name, target_box_size=3)
        for member in members:
            league.join(member)
        return league


class LadderRowTests(MyPlayTestBase):
    def setUp(self):
        super().setUp()
        self.set_feature(Feature.Keys.LADDERS)

    def test_joined_ladder_shows_position_out_of_players(self):
        ladder = self.create_ladder('Summer Ladder', [self.opponent, self.viewer])
        row = self.rows()[0]
        self.assertEqual(row.name, 'Summer Ladder')
        self.assertEqual(row.facts, ['Ladder', '#2 of 2'])
        self.assertEqual(row.url, reverse('pmc-pg-ladder-detail', kwargs={
            'slug': 'the-lounge', 'ladder_id': ladder.pk}))

    def test_ladder_the_viewer_has_not_joined_is_hidden(self):
        self.create_ladder('Summer Ladder', [self.opponent])
        self.assertEqual(self.sections(), [])

    def test_ladder_is_hidden_when_ladders_are_disabled(self):
        self.create_ladder('Summer Ladder', [self.viewer])
        self.set_feature(Feature.Keys.LADDERS, is_enabled=False)
        self.assertEqual(self.sections(), [])

    def test_ladder_in_a_global_playgroup_is_hidden(self):
        global_playgroup = Playgroup.objects.create(name='Everyone', slug='everyone', is_global=True)
        self.set_feature(Feature.Keys.LADDERS, playgroup=global_playgroup)
        self.create_ladder(
            'Open Ladder', [self.create_member('viewer', playgroup=global_playgroup)], playgroup=global_playgroup)
        self.assertEqual(self.sections(), [])


class BoxLeagueRowTests(MyPlayTestBase):
    def setUp(self):
        super().setUp()
        self.set_feature(Feature.Keys.BOX_LEAGUES)

    def test_active_session_shows_box_and_end_date(self):
        league = self.create_active_box_league([self.viewer, self.opponent], self.session_ends_on)
        row = self.rows()[0]
        self.assertEqual(row.name, 'Winter League')
        self.assertEqual(row.facts, ['Box League', 'Tier 1', f'Ends {date_format(self.session_ends_on, "M j")}'])
        self.assertEqual(row.url, reverse('pmc-pg-box-league-detail', kwargs={
            'slug': 'the-lounge', 'league_id': league.pk}))

    def test_league_between_sessions_shows_no_box(self):
        self.create_box_league('Winter League', [self.viewer, self.opponent])
        self.assertEqual(self.rows()[0].facts, ['Box League'])

    def test_previewed_session_shows_no_box(self):
        league = self.create_box_league('Winter League', [self.viewer, self.opponent])
        league.plan_next_session()
        self.assertEqual(self.rows()[0].facts, ['Box League'])

    def test_dropped_player_still_sees_the_league_without_a_box(self):
        league = self.create_active_box_league([self.viewer, self.opponent], self.session_ends_on)
        league.drop_from_session(self.viewer, self.viewer.user)
        self.assertEqual(self.rows()[0].facts, ['Box League'])

    def test_league_the_viewer_has_not_joined_is_hidden(self):
        self.create_box_league('Winter League', [self.opponent])
        self.assertEqual(self.sections(), [])

    def test_league_is_hidden_when_box_leagues_are_disabled(self):
        self.create_box_league('Winter League', [self.viewer])
        self.set_feature(Feature.Keys.BOX_LEAGUES, is_enabled=False)
        self.assertEqual(self.sections(), [])


class SectionOrderTests(MyPlayTestBase):
    def test_sections_follow_playgroup_name_with_ladders_before_box_leagues(self):
        archive = Playgroup.objects.create(name='Archive', slug='archive')
        archive_viewer = self.create_member('viewer', playgroup=archive)
        for playgroup in (self.playgroup, archive):
            self.set_feature(Feature.Keys.LADDERS, playgroup=playgroup)
            self.set_feature(Feature.Keys.BOX_LEAGUES, playgroup=playgroup)
        self.create_box_league('Autumn League', [self.viewer])
        self.create_ladder('Winter Ladder', [self.viewer])
        self.create_ladder('Summer Ladder', [self.viewer])
        self.create_ladder('Archive Ladder', [archive_viewer], playgroup=archive)
        sections = self.sections()
        self.assertEqual([section.playgroup.name for section in sections], ['Archive', 'The Lounge'])
        self.assertEqual([row.name for row in sections[0].rows], ['Archive Ladder'])
        self.assertEqual(
            [row.name for row in sections[1].rows], ['Summer Ladder', 'Winter Ladder', 'Autumn League'])

    def test_playgroup_with_nothing_joined_has_no_section(self):
        quiet = Playgroup.objects.create(name='Quiet', slug='quiet')
        self.create_member('viewer', playgroup=quiet)
        self.set_feature(Feature.Keys.LADDERS)
        self.set_feature(Feature.Keys.LADDERS, playgroup=quiet)
        self.create_ladder('Summer Ladder', [self.viewer])
        self.assertEqual([section.playgroup.name for section in self.sections()], ['The Lounge'])


@override_settings(STORAGES=SIMPLE_STORAGES)
class MyPlayPageTests(MyPlayTestBase):
    def get_page(self):
        self.client.force_login(self.viewer.user)
        return self.client.get(reverse('pmc-my-play'))

    def test_page_requires_login(self):
        response = self.client.get(reverse('pmc-my-play'))
        self.assertEqual(response.status_code, 302)
        self.assertNotEqual(response.url, reverse('pmc-my-play'))

    def test_page_lists_joined_competitions_under_their_playgroup(self):
        self.set_feature(Feature.Keys.LADDERS)
        ladder = self.create_ladder('Summer Ladder', [self.opponent, self.viewer])
        response = self.get_page()
        self.assertContains(response, 'The Lounge')
        self.assertContains(response, 'Summer Ladder')
        self.assertContains(response, '#2 of 2')
        self.assertContains(response, reverse('pmc-pg-ladder-detail', kwargs={
            'slug': 'the-lounge', 'ladder_id': ladder.pk}))
        self.assertContains(response, reverse('pmc-pg-play', args=['the-lounge']))
        self.assertNotContains(response, 'Nothing joined yet.')

    def test_page_shows_empty_state_when_nothing_is_joined(self):
        response = self.get_page()
        self.assertContains(response, 'Nothing joined yet.')
        self.assertContains(response, reverse('pmc-finder'))

    def test_page_works_for_a_user_with_no_playgroups(self):
        self.client.force_login(User.objects.create_user(username='newcomer'))
        response = self.client.get(reverse('pmc-my-play'))
        self.assertContains(response, 'Nothing joined yet.')

    def test_play_is_the_second_global_nav_link(self):
        nav_names = [str(link['name']) for link in self.get_page().context['nav_links']]
        self.assertEqual(nav_names, ['My KeyChain', 'Play', 'Leaderboards', 'Results', 'Awards', 'News'])

    def test_play_is_the_active_nav_link_on_the_play_page(self):
        active_names = [str(link['name']) for link in self.get_page().context['nav_links'] if link['is_active']]
        self.assertEqual(active_names, ['Play'])

    def test_my_keychain_stays_the_active_nav_link_on_its_own_page(self):
        self.client.force_login(self.viewer.user)
        response = self.client.get(reverse('pmc-my-keychain'))
        active_names = [str(link['name']) for link in response.context['nav_links'] if link['is_active']]
        self.assertEqual(active_names, ['My KeyChain'])

    def test_global_play_link_is_left_out_inside_a_playgroup(self):
        self.client.force_login(self.viewer.user)
        response = self.client.get(reverse('pmc-pg-detail', args=['the-lounge']))
        nav_urls = [link['url'] for link in response.context['nav_links']]
        self.assertNotIn(reverse('pmc-my-play'), nav_urls)

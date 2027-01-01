from django.contrib.auth.models import Group, Permission, User
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import Post
from .templatetags.posts_extras import markdown


FAST_PASSWORD_HASHERS = ['django.contrib.auth.hashers.MD5PasswordHasher']
SIMPLE_STORAGES = {
    'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
    'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
}


def grant_post_permissions(user, *codenames):
    user.user_permissions.add(
        *Permission.objects.filter(content_type__app_label='posts', codename__in=codenames))


@override_settings(STORAGES=SIMPLE_STORAGES, PASSWORD_HASHERS=FAST_PASSWORD_HASHERS)
class PostTestCase(TestCase):
    def setUp(self):
        self.author = User.objects.create_user(username='author', password='pw')
        self.reader = User.objects.create_user(username='reader', password='pw')
        self.editor = User.objects.create_user(username='editor', password='pw', is_staff=True)
        grant_post_permissions(self.editor, 'add_post', 'change_post', 'delete_post')
        self.published = Post.objects.create(
            title='Published Post', slug='published-post', author=self.author,
            content='Published body', published_on=timezone.now(), status=1)
        self.draft = Post.objects.create(
            title='Draft Post', slug='draft-post', author=self.author,
            content='Draft body', published_on=timezone.now(), status=0)


class PostVisibilityTests(PostTestCase):
    def test_list_hides_drafts_from_readers(self):
        self.client.force_login(self.reader)
        response = self.client.get(reverse('posts-list'))
        self.assertContains(response, 'Published Post')
        self.assertNotContains(response, 'Draft Post')
        self.assertNotContains(response, 'Edit post')

    def test_list_shows_drafts_and_actions_to_editors(self):
        self.client.force_login(self.editor)
        response = self.client.get(reverse('posts-list'))
        self.assertContains(response, 'Draft Post')
        self.assertContains(response, 'badge--warning">Draft')
        self.assertContains(response, reverse('posts-edit', args=['draft-post']))
        self.assertContains(response, reverse('posts-delete', args=['draft-post']))
        self.assertContains(response, reverse('posts-create'))

    def test_draft_detail_is_not_found_for_readers(self):
        self.client.force_login(self.reader)
        response = self.client.get(reverse('posts-detail', args=['draft-post']))
        self.assertEqual(response.status_code, 404)

    def test_draft_detail_is_visible_to_editors(self):
        self.client.force_login(self.editor)
        response = self.client.get(reverse('posts-detail', args=['draft-post']))
        self.assertContains(response, 'Draft body')
        self.assertContains(response, 'Edit post')

    def test_list_uses_summary_markdown_when_present(self):
        self.published.summary = 'A **bold** blurb'
        self.published.save()
        response = self.client.get(reverse('posts-list'))
        self.assertContains(response, '<strong>bold</strong>')

    def test_list_falls_back_to_squeezed_content(self):
        response = self.client.get(reverse('posts-list'))
        self.assertContains(response, 'Published body...')

    def test_list_shows_featured_image(self):
        self.published.featured_image_url = 'https://example.com/image.png'
        self.published.featured_image_alt = 'A shiny deck'
        self.published.save()
        response = self.client.get(reverse('posts-list'))
        self.assertContains(response, 'src="https://example.com/image.png" alt="A shiny deck"')


class PostEditingTests(PostTestCase):
    def post_data(self, **overrides):
        return {
            'title': 'Fresh Post',
            'slug': '',
            'status': 1,
            'published_on': '2026-10-01T12:00',
            'featured_image_url': '',
            'featured_image_alt': '',
            'summary': '',
            'content': 'Fresh body',
            **overrides,
        }

    def test_readers_cannot_reach_editing_pages(self):
        self.client.force_login(self.reader)
        self.assertEqual(self.client.get(reverse('posts-create')).status_code, 403)
        self.assertEqual(self.client.get(reverse('posts-edit', args=['published-post'])).status_code, 403)
        self.assertEqual(self.client.post(reverse('posts-delete', args=['published-post'])).status_code, 403)
        self.assertEqual(self.client.post(reverse('posts-preview'), {'markdown': 'x'}).status_code, 403)
        self.assertTrue(Post.objects.filter(slug='published-post').exists())

    def test_create_sets_author_and_slug_from_title(self):
        self.client.force_login(self.editor)
        response = self.client.post(reverse('posts-create'), self.post_data())
        post = Post.objects.get(title='Fresh Post')
        self.assertRedirects(response, reverse('posts-detail', args=['fresh-post']))
        self.assertEqual(post.slug, 'fresh-post')
        self.assertEqual(post.author, self.editor)

    def test_update_saves_changes(self):
        self.client.force_login(self.editor)
        response = self.client.post(
            reverse('posts-edit', args=['published-post']),
            self.post_data(title='Renamed', slug='published-post', summary='New blurb',
                           featured_image_url='https://example.com/a.png'))
        self.assertRedirects(response, reverse('posts-detail', args=['published-post']))
        self.published.refresh_from_db()
        self.assertEqual(self.published.title, 'Renamed')
        self.assertEqual(self.published.summary, 'New blurb')
        self.assertEqual(self.published.author, self.author)

    def test_delete_with_htmx_redirects_to_list(self):
        self.client.force_login(self.editor)
        response = self.client.post(
            reverse('posts-delete', args=['published-post']), HTTP_HX_REQUEST='true')
        self.assertEqual(response['HX-Redirect'], reverse('posts-list'))
        self.assertFalse(Post.objects.filter(slug='published-post').exists())

    def test_delete_rejects_get(self):
        self.client.force_login(self.editor)
        response = self.client.get(reverse('posts-delete', args=['published-post']))
        self.assertEqual(response.status_code, 405)

    def test_preview_renders_markdown(self):
        self.client.force_login(self.editor)
        response = self.client.post(reverse('posts-preview'), {'markdown': '# Hello'})
        self.assertContains(response, '<h1 id="hello">Hello</h1>')

    def test_preview_of_blank_markdown_shows_placeholder(self):
        self.client.force_login(self.editor)
        response = self.client.post(reverse('posts-preview'), {'markdown': '  '})
        self.assertContains(response, 'Nothing to preview.')


class PostAuthorTests(PostTestCase):
    def setUp(self):
        super().setUp()
        self.author.groups.add(Group.objects.get(name='Post authors'))
        self.other_published = Post.objects.create(
            title='Other Published', slug='other-published', author=self.editor,
            content='Other body', published_on=timezone.now(), status=1)
        self.other_draft = Post.objects.create(
            title='Other Draft', slug='other-draft', author=self.editor,
            content='Other draft body', published_on=timezone.now(), status=0)
        self.client.force_login(self.author)

    def post_data(self, **overrides):
        return {
            'title': 'Authored Post',
            'slug': '',
            'status': 0,
            'published_on': '2026-10-01T12:00',
            'content': 'Authored body',
            **overrides,
        }

    def test_group_only_grants_adding_posts(self):
        permissions = Group.objects.get(name='Post authors').permissions.all()
        self.assertEqual(
            [(permission.content_type.app_label, permission.codename) for permission in permissions],
            [('posts', 'add_post')])

    def test_author_creates_and_sees_own_draft(self):
        response = self.client.post(reverse('posts-create'), self.post_data())
        self.assertRedirects(response, reverse('posts-detail', args=['authored-post']))
        self.assertEqual(Post.objects.get(slug='authored-post').author, self.author)

    def test_author_edits_own_posts(self):
        for slug in ('published-post', 'draft-post'):
            self.assertEqual(self.client.get(reverse('posts-edit', args=[slug])).status_code, 200)
        self.client.post(
            reverse('posts-edit', args=['draft-post']),
            self.post_data(title='Finished', slug='draft-post', status=1))
        self.draft.refresh_from_db()
        self.assertEqual((self.draft.title, self.draft.status), ('Finished', 1))

    def test_author_deletes_own_post(self):
        self.client.post(reverse('posts-delete', args=['published-post']))
        self.assertFalse(Post.objects.filter(slug='published-post').exists())

    def test_author_cannot_manage_posts_by_others(self):
        edit_url = reverse('posts-edit', args=['other-published'])
        self.assertEqual(self.client.get(edit_url).status_code, 403)
        self.assertEqual(self.client.post(edit_url, self.post_data()).status_code, 403)
        self.assertEqual(self.client.post(reverse('posts-delete', args=['other-published'])).status_code, 403)
        self.other_published.refresh_from_db()
        self.assertEqual(self.other_published.title, 'Other Published')

    def test_drafts_by_others_are_not_found(self):
        self.assertEqual(self.client.get(reverse('posts-detail', args=['other-draft'])).status_code, 404)
        self.assertEqual(self.client.get(reverse('posts-edit', args=['other-draft'])).status_code, 404)
        self.assertEqual(self.client.post(reverse('posts-delete', args=['other-draft'])).status_code, 404)
        self.assertTrue(Post.objects.filter(slug='other-draft').exists())

    def test_list_offers_actions_only_on_own_posts(self):
        response = self.client.get(reverse('posts-list'))
        self.assertContains(response, reverse('posts-create'))
        self.assertContains(response, 'Draft Post')
        self.assertNotContains(response, 'Other Draft')
        for slug in ('published-post', 'draft-post'):
            self.assertContains(response, reverse('posts-edit', args=[slug]))
            self.assertContains(response, reverse('posts-delete', args=[slug]))
        self.assertNotContains(response, reverse('posts-edit', args=['other-published']))
        self.assertNotContains(response, reverse('posts-delete', args=['other-published']))

    def test_removing_the_role_ends_management_but_keeps_posts(self):
        self.author.groups.clear()
        self.assertEqual(self.client.get(reverse('posts-create')).status_code, 403)
        self.assertEqual(self.client.get(reverse('posts-edit', args=['published-post'])).status_code, 403)
        self.assertEqual(self.client.post(reverse('posts-delete', args=['published-post'])).status_code, 403)
        self.assertEqual(self.client.get(reverse('posts-detail', args=['draft-post'])).status_code, 404)
        response = self.client.get(reverse('posts-detail', args=['published-post']))
        self.assertContains(response, 'Published body')
        self.assertNotContains(response, 'Edit post')

    def test_signed_out_authors_are_sent_to_log_in(self):
        self.client.logout()
        edit_url = reverse('posts-edit', args=['draft-post'])
        response = self.client.get(edit_url)
        self.assertEqual(response.status_code, 302)
        self.assertIn(f'next={edit_url}', response['Location'])


class PostMarkdownTests(PostTestCase):
    def test_unsafe_html_is_removed(self):
        rendered = markdown(
            '<script>alert(1)</script>\n\n<img src="x" onerror="alert(1)">\n\n'
            '[click](javascript:alert(1))\n\n<button hx-get="/@me/">Go</button>\n\n'
            'Text\n{: onclick="alert(1)" }')
        for unsafe in ('<script', 'alert(1)</', 'onerror', 'javascript:', 'hx-get', 'onclick'):
            self.assertNotIn(unsafe, rendered)

    def test_formatting_used_by_posts_is_kept(self):
        rendered = markdown(
            '[TOC]\n\n## Setup\n\nA tip\n{: .note }\n\n![Deck](https://example.com/a.png)\n\n'
            '```python\nx = 1\n```')
        for kept in ('class="toc"', 'href="#setup"', '<h2 id="setup">', '<p class="note">',
                     '<img alt="Deck" src="https://example.com/a.png">', 'class="language-python"'):
            self.assertIn(kept, rendered)

    def test_post_page_shows_sanitized_content(self):
        self.published.content = 'Hello <script>alert("gotcha")</script>'
        self.published.save()
        response = self.client.get(reverse('posts-detail', args=['published-post']))
        self.assertNotContains(response, 'gotcha')

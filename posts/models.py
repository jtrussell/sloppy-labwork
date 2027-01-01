from django.db import models
from django.contrib.auth.models import User
from django.urls import reverse


STATUS = (
    (0, "Draft"),
    (1, "Published")
)


class PostQuerySet(models.QuerySet):
    def visible_to(self, user):
        if user.has_perm('posts.change_post'):
            return self
        published = models.Q(status=1)
        if user.has_perm('posts.add_post'):
            return self.filter(published | models.Q(author=user))
        return self.filter(published)


class Post(models.Model):
    title = models.CharField(max_length=200, unique=True)
    slug = models.SlugField(max_length=200, unique=True)
    author = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name='posts')
    updated_on = models.DateTimeField(auto_now=True)
    summary = models.TextField(blank=True)
    featured_image_url = models.URLField(max_length=500, blank=True)
    featured_image_alt = models.CharField(max_length=200, blank=True)
    content = models.TextField()
    created_on = models.DateTimeField(auto_now_add=True)
    published_on = models.DateTimeField()
    status = models.IntegerField(choices=STATUS, default=0)

    objects = PostQuerySet.as_manager()

    class Meta:
        ordering = ['-published_on']

    def __str__(self):
        return self.title

    def get_absolute_url(self):
        return reverse('posts-detail', args=[self.slug])

    @property
    def is_draft(self):
        return self.status == 0

    def is_managed_by_its_author(self, user):
        return self.author_id == user.pk and user.has_perm('posts.add_post')

    def can_be_edited_by(self, user):
        return user.has_perm('posts.change_post') or self.is_managed_by_its_author(user)

    def can_be_deleted_by(self, user):
        return user.has_perm('posts.delete_post') or self.is_managed_by_its_author(user)

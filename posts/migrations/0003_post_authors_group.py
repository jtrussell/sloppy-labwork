from django.db import migrations

POST_AUTHORS_GROUP_NAME = 'Post authors'


def create_post_authors_group(apps, schema_editor):
    ContentType = apps.get_model('contenttypes', 'ContentType')
    Permission = apps.get_model('auth', 'Permission')
    Group = apps.get_model('auth', 'Group')
    post_content_type, _ = ContentType.objects.get_or_create(app_label='posts', model='post')
    add_post_permission, _ = Permission.objects.get_or_create(
        content_type=post_content_type, codename='add_post',
        defaults={'name': 'Can add post'})
    post_authors, _ = Group.objects.get_or_create(name=POST_AUTHORS_GROUP_NAME)
    post_authors.permissions.add(add_post_permission)


def delete_post_authors_group(apps, schema_editor):
    Group = apps.get_model('auth', 'Group')
    Group.objects.filter(name=POST_AUTHORS_GROUP_NAME).delete()


class Migration(migrations.Migration):

    dependencies = [
        ('auth', '0012_alter_user_first_name_max_length'),
        ('contenttypes', '0002_remove_content_type_name'),
        ('posts', '0002_summary_and_featured_image'),
    ]

    operations = [
        migrations.RunPython(create_post_authors_group, delete_post_authors_group),
    ]

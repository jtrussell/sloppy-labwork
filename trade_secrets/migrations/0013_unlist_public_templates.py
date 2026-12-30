from django.db import migrations


def unlist_public_templates(apps, schema_editor):
    SessionTemplate = apps.get_model('trade_secrets', 'SessionTemplate')
    SessionTemplate.objects.filter(visibility='public').update(visibility='unlisted')


def publish_unlisted_templates(apps, schema_editor):
    SessionTemplate = apps.get_model('trade_secrets', 'SessionTemplate')
    SessionTemplate.objects.filter(visibility='unlisted').update(visibility='public')


class Migration(migrations.Migration):

    dependencies = [
        ('trade_secrets', '0012_template_successors_and_favorites'),
    ]

    operations = [
        migrations.RunPython(unlist_public_templates, publish_unlisted_templates),
    ]

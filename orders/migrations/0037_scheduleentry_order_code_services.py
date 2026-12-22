import uuid

from django.db import migrations, models
import django.db.models.deletion


def populate_order_codes(apps, schema_editor):
    ScheduleEntry = apps.get_model('orders', 'ScheduleEntry')
    for entry in ScheduleEntry.objects.filter(order_code__isnull=True).iterator():
        title = (entry.title or '').casefold()
        if 'fumigat' in title or 'pest control' in title:
            type_code = 'FUM'
        elif 'laundry' in title or 'launder' in title or 'washing' in title:
            type_code = 'LAU'
        elif 'sofa' in title or 'upholstery' in title:
            type_code = 'SOF'
        else:
            type_code = 'CAR'
        entry.order_code = f'WW-{type_code}-{uuid.uuid4().hex[:6].upper()}'
        entry.save(update_fields=['order_code'])


class Migration(migrations.Migration):

    dependencies = [
        ('services', '0010_alter_service_image_link_help_text'),
        ('orders', '0036_scheduleentry_building_street'),
    ]

    operations = [
        migrations.AddField(
            model_name='scheduleentry',
            name='order_code',
            field=models.CharField(blank=True, max_length=32, null=True, unique=True),
        ),
        migrations.AddField(
            model_name='scheduleentry',
            name='services',
            field=models.ManyToManyField(blank=True, related_name='schedule_entries', to='services.service'),
        ),
        migrations.RunPython(populate_order_codes, migrations.RunPython.noop),
        migrations.AlterField(
            model_name='scheduleentry',
            name='order_code',
            field=models.CharField(blank=True, default='', max_length=32, unique=True),
        ),
    ]

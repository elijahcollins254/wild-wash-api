from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('orders', '0035_scheduleentry_source'),
    ]

    operations = [
        migrations.AddField(
            model_name='scheduleentry',
            name='building',
            field=models.CharField(blank=True, default='', max_length=100),
        ),
        migrations.AddField(
            model_name='scheduleentry',
            name='street',
            field=models.CharField(blank=True, default='', max_length=255),
        ),
    ]
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ('orders', '0031_scheduleentry_location_confirmed_at_and_more'),
    ]

    operations = [
        migrations.AddField(
            model_name='scheduleentry',
            name='rating_request_expires_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='scheduleentry',
            name='rating_request_last_error',
            field=models.TextField(blank=True, default=''),
        ),
        migrations.AddField(
            model_name='scheduleentry',
            name='rating_request_sent_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='scheduleentry',
            name='rating_request_token_hash',
            field=models.CharField(blank=True, db_index=True, default='', max_length=64),
        ),
        migrations.CreateModel(
            name='ScheduleEntryRating',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('rating', models.PositiveSmallIntegerField()),
                ('feedback', models.TextField(blank=True, default='')),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('schedule_entry', models.OneToOneField(
                    on_delete=django.db.models.deletion.CASCADE,
                    related_name='customer_rating',
                    to='orders.scheduleentry',
                )),
            ],
            options={
                'ordering': ['-created_at'],
            },
        ),
    ]

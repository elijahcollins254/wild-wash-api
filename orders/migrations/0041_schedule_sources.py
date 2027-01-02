from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('orders', '0040_scheduleentry_rider_amount_paid'),
    ]

    operations = [
        migrations.AlterField(
            model_name='scheduleentry',
            name='source',
            field=models.CharField(blank=True, default='', max_length=100),
        ),
        migrations.CreateModel(
            name='ScheduleSource',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('name', models.CharField(max_length=100, unique=True)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
            ],
            options={
                'ordering': ['name'],
            },
        ),
    ]

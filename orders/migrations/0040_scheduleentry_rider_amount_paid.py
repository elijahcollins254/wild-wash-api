from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('orders', '0039_active_call_context'),
    ]

    operations = [
        migrations.AddField(
            model_name='scheduleentry',
            name='rider_amount_paid',
            field=models.DecimalField(blank=True, decimal_places=2, max_digits=12, null=True),
        ),
    ]

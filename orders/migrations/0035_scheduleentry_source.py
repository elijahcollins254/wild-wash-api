from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('orders', '0034_schedulemessagetemplate_and_more'),
    ]

    operations = [
        migrations.AddField(
            model_name='scheduleentry',
            name='source',
            field=models.CharField(
                blank=True,
                choices=[
                    ('', 'Not specified'),
                    ('tiktok', 'TikTok'),
                    ('instagram', 'Instagram'),
                    ('poster', 'Poster'),
                    ('referral', 'Referral'),
                ],
                default='',
                max_length=20,
            ),
        ),
    ]
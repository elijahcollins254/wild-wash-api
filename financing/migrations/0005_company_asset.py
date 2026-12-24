import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('financing', '0004_expense_record'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='CompanyAsset',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('name', models.CharField(max_length=150)),
                ('category', models.CharField(max_length=100)),
                ('acquired_date', models.DateField(blank=True, null=True)),
                ('value', models.DecimalField(decimal_places=2, max_digits=14)),
                ('condition', models.CharField(
                    choices=[
                        ('excellent', 'Excellent'),
                        ('good', 'Good'),
                        ('fair', 'Fair'),
                        ('poor', 'Poor'),
                        ('needs_repair', 'Needs repair'),
                    ],
                    default='good',
                    max_length=20,
                )),
                ('notes', models.TextField(blank=True, default='')),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('created_by', models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=django.db.models.deletion.SET_NULL,
                    related_name='company_assets',
                    to=settings.AUTH_USER_MODEL,
                )),
            ],
            options={
                'ordering': ['name', 'id'],
            },
        ),
    ]

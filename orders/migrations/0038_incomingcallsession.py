import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('orders', '0037_scheduleentry_order_code_services'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='IncomingCallSession',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('sautikit_session_id', models.CharField(max_length=100, unique=True)),
                ('original_caller_number', models.CharField(blank=True, max_length=40)),
                ('caller_number_e164', models.CharField(blank=True, db_index=True, max_length=16)),
                ('caller_number_local', models.CharField(blank=True, max_length=16)),
                ('called_number', models.CharField(blank=True, max_length=40)),
                ('client_dialed_number', models.CharField(blank=True, max_length=40)),
                ('direction', models.CharField(default='inbound', max_length=12)),
                ('call_state', models.CharField(blank=True, max_length=40)),
                ('call_status', models.CharField(default='ringing', max_length=20)),
                ('is_active', models.BooleanField(blank=True, null=True)),
                ('call_started_at', models.DateTimeField(blank=True, null=True)),
                ('customer_lookup_status', models.CharField(
                    choices=[
                        ('pending', 'Pending verification'),
                        ('complete', 'Lookup complete'),
                        ('not_found', 'Customer not found'),
                        ('invalid', 'Invalid caller number'),
                        ('error', 'Lookup error'),
                    ],
                    default='pending',
                    max_length=16,
                )),
                ('vapi_call_id', models.CharField(blank=True, db_index=True, max_length=100, null=True)),
                ('correlation_id', models.UUIDField(blank=True, db_index=True, null=True)),
                ('provider_verified_at', models.DateTimeField(blank=True, null=True)),
                ('context_expires_at', models.DateTimeField(db_index=True)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('customer', models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=django.db.models.deletion.SET_NULL,
                    related_name='incoming_call_sessions',
                    to=settings.AUTH_USER_MODEL,
                )),
                ('orders', models.ManyToManyField(
                    blank=True,
                    related_name='incoming_call_sessions',
                    to='orders.order',
                )),
            ],
        ),
        migrations.AddIndex(
            model_name='incomingcallsession',
            index=models.Index(
                fields=['customer_lookup_status', 'context_expires_at'],
                name='orders_call_lookup_exp_idx',
            ),
        ),
        migrations.AddIndex(
            model_name='incomingcallsession',
            index=models.Index(
                fields=['direction', 'call_status'],
                name='orders_call_dir_status_idx',
            ),
        ),
    ]

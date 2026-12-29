from django.core.management.base import BaseCommand
from django.utils import timezone

from orders.models import IncomingCallSession


class Command(BaseCommand):
    help = 'Delete expired incoming-call contexts and their temporary order links.'

    def handle(self, *args, **options):
        expired_sessions = IncomingCallSession.objects.filter(
            context_expires_at__lte=timezone.now()
        )
        expired_count = expired_sessions.count()
        expired_sessions.delete()
        self.stdout.write(
            self.style.SUCCESS(f'Deleted {expired_count} expired call session(s).')
        )

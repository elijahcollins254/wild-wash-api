import logging
import time

from django.core.management.base import BaseCommand

from orders.schedule_reminders import process_due_schedule_reminders


logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = 'Continuously send due automatic schedule reminders.'

    def handle(self, *args, **options):
        self.stdout.write('Starting automatic schedule reminder worker.')
        while True:
            try:
                counts = process_due_schedule_reminders()
                if counts['sent'] or counts['failed']:
                    logger.info('Automatic schedule reminders processed: %s', counts)
            except Exception:
                logger.exception('Automatic schedule reminder worker iteration failed.')
            time.sleep(60)

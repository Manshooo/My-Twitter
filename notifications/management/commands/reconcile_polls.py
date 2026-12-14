import logging
import time

from django.core.management.base import BaseCommand, CommandError
from django.db import close_old_connections
from django.utils import timezone

from notifications.services import close_poll
from post.models import Poll

logger = logging.getLogger(__name__)


class Command(BaseCommand):
	help = 'Закрывает просроченные опросы, включая созданные до запуска очереди.'

	def add_arguments(self, parser):
		parser.add_argument('--watch', action='store_true', help='Повторять сверку каждую минуту.')

	def handle(self, *args, **options):
		while True:
			due = Poll.objects.filter(closed_at__isnull=True, ends_at__lte=timezone.now()).order_by('ends_at', 'pk')
			failed = 0
			for pk in due.values_list('pk', flat=True).iterator(chunk_size=200):
				try:
					close_poll(pk)
				except Exception:
					logger.exception('Не удалось закрыть опрос %s', pk)
					failed += 1
			if not options['watch']:
				if failed:
					raise CommandError(f'Не удалось закрыть опросов: {failed}')
				return
			time.sleep(60)
			close_old_connections()

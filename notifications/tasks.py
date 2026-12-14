from django.tasks import task

from .services import close_poll


@task
def notify_poll_ended(poll_id):
	close_poll(poll_id)

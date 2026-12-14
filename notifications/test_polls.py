from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import transaction
from django.test import TestCase
from django.utils import timezone
from django_tasks_db.models import DBTaskResult

from azzb.testing import ACTIVE
from post.models import Poll
from post.services import delete_post, publish_post, vote

from .models import Notification
from .services import unread_count
from .tasks import notify_poll_ended


class PollNotificationTests(TestCase):
	@classmethod
	def setUpTestData(cls):
		cls.author, cls.bob, cls.cat = (
			get_user_model().objects.create_user(name, f'{name}@example.com', **ACTIVE)
			for name in ('author', 'bob', 'cat')
		)

	def publish(self):
		return publish_post(self.author.profile, 'Чай?', poll_options=['Да', 'Нет'], poll_duration='1')

	def expire(self, post):
		Poll.objects.filter(post=post).update(ends_at=timezone.now() - timedelta(seconds=1))

	def recipients(self):
		return Notification.objects.filter(verb=Notification.Verb.POLL_ENDED).values_list('recipient_id', flat=True)

	def test_deferred_until_commit(self):
		with self.captureOnCommitCallbacks(execute=True):
			post = self.publish()
			self.assertFalse(DBTaskResult.objects.exists())
		job = DBTaskResult.objects.get()
		self.assertEqual(job.run_after, post.poll.ends_at)
		self.assertEqual(job.args_kwargs, {'args': [post.poll.pk], 'kwargs': {}})
		self.assertFalse(DBTaskResult.objects.ready().exists())

	def test_rollback_does_not_enqueue(self):
		with self.captureOnCommitCallbacks(execute=True), transaction.atomic():
			self.publish()
			transaction.set_rollback(True)
		self.assertFalse(DBTaskResult.objects.exists())

	def test_early_and_repeated_task(self):
		post = self.publish()
		poll = post.poll
		notify_poll_ended.call(poll.pk)
		poll.refresh_from_db()
		self.assertIsNone(poll.closed_at)
		self.assertFalse(self.recipients().exists())
		for voter in (self.bob, self.cat):
			vote(post, voter.profile, poll.options.first().pk)
		self.expire(post)
		self.assertEqual(unread_count(self.author), 0)
		notify_poll_ended.call(poll.pk)
		poll.refresh_from_db()
		self.assertIsNotNone(poll.closed_at)
		Notification.objects.filter(recipient=self.bob.profile).update(read_at=timezone.now())
		notify_poll_ended.call(poll.pk)
		call_command('reconcile_polls')
		self.assertEqual(Poll.objects.get(pk=poll.pk).closed_at, poll.closed_at)
		self.assertCountEqual(self.recipients(), [user.profile.pk for user in (self.author, self.bob, self.cat)])
		self.assertEqual(unread_count(self.bob), 0)

	def test_reconcile_after_queue_failure(self):
		with patch('post.services.notify_poll_ended') as task, self.assertLogs('django.test', 'ERROR'):
			task.using.side_effect = RuntimeError('queue unavailable')
			with self.captureOnCommitCallbacks(execute=True):
				post = self.publish()
		self.assertFalse(DBTaskResult.objects.exists())
		self.expire(post)
		call_command('reconcile_polls')
		self.assertCountEqual(self.recipients(), [self.author.profile.pk])

	def test_failed_delivery_rolls_back_then_reconciliation_recovers(self):
		post = self.publish()
		self.expire(post)
		with patch('notifications.services.push', side_effect=RuntimeError), self.assertRaises(RuntimeError):
			notify_poll_ended.call(post.poll.pk)
		self.assertIsNone(Poll.objects.get(post=post).closed_at)
		self.assertFalse(self.recipients().exists())
		call_command('reconcile_polls')
		self.assertCountEqual(self.recipients(), [self.author.profile.pk])

	def test_deleted_post(self):
		post = self.publish()
		pk = post.poll.pk
		delete_post(post)
		self.expire(post)
		notify_poll_ended.call(pk)
		self.assertIsNotNone(Poll.objects.get(pk=pk).closed_at)
		post.delete()
		notify_poll_ended.call(pk)
		self.assertFalse(self.recipients().exists())

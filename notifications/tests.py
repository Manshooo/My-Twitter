from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts import relations
from azzb.testing import ACTIVE
from post.services import delete_post, publish_post, toggle_like

from .models import Notification
from .services import PAGE_SIZE, unread_count

User = get_user_model()
Verb = Notification.Verb


class NotificationTests(TestCase):
	@classmethod
	def setUpTestData(cls):
		cls.ann, cls.bob, cls.cat = (User.objects.create_user(name, f'{name}@example.com', **ACTIVE) for name in ('ann', 'bob', 'cat'))
		cls.post = publish_post(cls.ann.profile, 'привет')

	def test_like_notifies_author_and_unlike_retracts(self):
		toggle_like(self.post, self.bob.profile)
		self.assertEqual(unread_count(self.ann), 1)
		toggle_like(self.post, self.bob.profile)
		self.assertEqual(unread_count(self.ann), 0)

	def test_hidden_when_blocked_muted_banned_or_post_deleted(self):
		toggle_like(self.post, self.bob.profile)
		relations.follow(self.cat.profile, self.ann.profile)
		self.assertEqual(unread_count(self.ann), 2)
		relations.mute(self.ann.profile, self.cat.profile)
		self.assertEqual(unread_count(self.ann), 1)
		self.bob.banned_until = timezone.now() + timedelta(days=1)
		self.bob.save()
		self.assertEqual(unread_count(self.ann), 0)
		self.bob.banned_until = None
		self.bob.save()
		relations.block(self.ann.profile, self.bob.profile)
		self.assertEqual(unread_count(self.ann), 0)
		relations.unblock(self.ann.profile, self.bob.profile)
		self.assertEqual(unread_count(self.ann), 1)
		delete_post(self.post)
		self.assertEqual(unread_count(self.ann), 0)


class NotificationPageTests(TestCase):
	@classmethod
	def setUpTestData(cls):
		cls.ann, cls.bob = (User.objects.create_user(name, f'{name}@example.com', **ACTIVE) for name in ('ann', 'bob'))
		cls.url = reverse('notifications')

	def setUp(self):
		self.client.force_login(self.ann)

	def test_empty_tabs(self):
		for tab, title in [('all', 'Пока ничего'), ('mentions', 'Упоминаний пока нет'), ('requests', 'Новых заявок нет')]:
			with self.subTest(tab=tab):
				self.assertContains(self.client.get(self.url, {'tab': tab}), title)
				fragment = self.client.get(self.url, {'tab': tab}, HTTP_HX_REQUEST='true')
				self.assertContains(fragment, title)
				self.assertNotContains(fragment, 'page-head')

	def test_requests_do_not_mark_notifications_read(self):
		self.ann.profile.is_private = True
		self.ann.profile.save(update_fields=['is_private'])
		relations.follow(self.bob.profile, self.ann.profile)
		count = unread_count(self.ann)
		self.assertGreater(count, 0)
		for headers in ({}, {'HTTP_HX_REQUEST': 'true'}):
			response = self.client.get(self.url, {'tab': 'requests'}, **headers)
			self.assertContains(response, '@bob')
			self.assertNotContains(response, 'notif-body')
			self.assertEqual(unread_count(self.ann), count)

	def test_page_links_and_fragment(self):
		for i in range(PAGE_SIZE * 2 + 1):
			post = publish_post(self.bob.profile, f'событие-{i:03}')
			Notification.objects.create(recipient=self.ann.profile, actor=self.bob.profile, verb=Verb.MENTION, post=post)
		relations.follow(self.bob.profile, self.ann.profile)
		for tab in ('all', 'mentions'):
			with self.subTest(tab=tab):
				first = self.client.get(self.url, {'tab': tab})
				self.assertContains(first, 'page-head')
				self.assertContains(first, 'Показать ещё')
				self.assertContains(first, 'notif-follow"', count=int(tab == 'all'))
				second = self.client.get(first.context['next_url'], HTTP_HX_REQUEST='true')
				self.assertContains(second, 'notif-body', count=PAGE_SIZE)
				self.assertNotContains(second, 'page-head')
				self.assertNotContains(second, '<html')
				self.assertNotContains(second, f'событие-{PAGE_SIZE * 2:03}')
				url = second.context['next_url']
				params = parse_qs(urlsplit(url).query)
				self.assertEqual(params['tab'], [tab])
				self.assertEqual(params['before'], [second.context['groups'][-1]['latest'].isoformat()])
				self.assertContains(second, f'hx-get="{url.replace("&", "&amp;")}"')
				last = self.client.get(url, HTTP_HX_REQUEST='true')
				self.assertContains(last, 'событие-000')
				self.assertNotContains(last, 'Показать ещё')

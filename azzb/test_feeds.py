from datetime import timedelta
from email.utils import parsedate_to_datetime
from xml.etree import ElementTree

from django.test import RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import CustomUser
from azzb.feeds import RSS_LIMIT, rss
from azzb.testing import ACTIVE
from post.models import Image, Post
from post.services import publish_post


class RssTests(TestCase):
	@classmethod
	def setUpTestData(cls):
		cls.alice = CustomUser.objects.create_user('alice', 'alice@example.org', **ACTIVE)
		cls.bob = CustomUser.objects.create_user('bob', 'bob@example.org', **ACTIVE)

	def channel(self, path='/rss.xml'):
		response = self.client.get(path, secure=True)
		self.assertEqual(response.status_code, 200)
		self.assertEqual(response['Content-Type'].split(';')[0], 'application/rss+xml')
		root = ElementTree.fromstring(response.content)
		self.assertEqual((root.tag, root.get('version')), ('rss', '2.0'))
		return root.find('channel')

	def test_site_profile_and_hashtag_include_replies_and_quotes_in_order(self):
		post = publish_post(self.alice.profile, 'Первый #Коты')
		reply = publish_post(self.bob.profile, 'Ответ #коты', reply_to=post)
		quote = publish_post(self.alice.profile, 'Цитата', quote_of=reply)
		Post.objects.create(author=self.bob.profile, is_repost=True, repost_of=post)
		context = (
			f'<p>В ответ на <a href="https://testserver/p/{post.pk}/">сообщение</a> '
			'<a href="https://testserver/users/alice/">@alice</a></p>'
		)
		tag_url = reverse('hashtag-rss', args=['коты'])
		self.assertRedirects(self.client.get(reverse('hashtag-rss', args=['Коты'])), tag_url, status_code=301)
		for path, page, posts in (
			('/rss.xml', '/', [quote, reply, post]),
			('/users/alice/rss.xml', '/users/alice/', [quote, post]),
			('/users/bob/rss.xml', '/users/bob/', [reply]),
			(tag_url, reverse('hashtag', args=['коты']), [reply, post]),
		):
			with self.subTest(path=path):
				channel = self.channel(path)
				self.assertEqual(channel.findtext('link'), f'https://testserver{page}')
				self.assertEqual(
					channel.find('{http://www.w3.org/2005/Atom}link').get('href'), f'https://testserver{path}'
				)
				items = channel.findall('item')
				self.assertEqual([i.findtext('link') for i in items], [f'https://testserver/p/{p.pk}/' for p in posts])
				for item, published in zip(items, posts, strict=True):
					self.assertEqual(item.findtext('guid'), item.findtext('link'))
					prefix = context if published == reply else ''
					self.assertEqual(item.findtext('description'), prefix + published.text)
					if published == reply:
						self.assertEqual(item.findtext('title'), '@bob (ответ @alice) — Ответ #коты')
					else:
						self.assertNotIn('(ответ', item.findtext('title'))
					self.assertEqual(
						item.findtext('{http://purl.org/dc/elements/1.1/}creator'), f'@{published.author.user.username}'
					)
					self.assertEqual(
						parsedate_to_datetime(item.findtext('pubDate')), published.created_at.replace(microsecond=0)
					)

	def test_nested_reply_links_to_direct_parent_without_extra_queries(self):
		root = publish_post(self.alice.profile, 'Начало')
		parent = publish_post(self.bob.profile, 'Продолжение', reply_to=root)
		publish_post(self.alice.profile, 'Согласна #тест', reply_to=parent)
		with self.assertNumQueries(2):
			rss(RequestFactory().get('/rss.xml'))
		item = self.channel(reverse('hashtag-rss', args=['тест'])).find('item')
		self.assertEqual(item.findtext('title'), '@alice (ответ @bob) — Согласна #тест')
		self.assertEqual(
			item.findtext('description'),
			f'<p>В ответ на <a href="https://testserver/p/{parent.pk}/">сообщение</a> '
			'<a href="https://testserver/users/bob/">@bob</a></p>Согласна #тест',
		)

	def test_unavailable_parent_never_reveals_identity_or_link(self):
		parent = publish_post(self.alice.profile, 'Не для RSS')
		reply = publish_post(self.bob.profile, 'Мой ответ', reply_to=parent)
		self.client.force_login(self.alice)
		for case in ('private', 'opted_out', 'hidden', 'deleted', 'missing'):
			with self.subTest(case=case):
				self.alice.profile.is_private = case == 'private'
				self.alice.profile.search_indexing = case != 'opted_out'
				self.alice.profile.save()
				Post.objects.filter(pk=parent.pk).update(
					hidden_at=timezone.now() if case == 'hidden' else None,
					deleted_at=timezone.now() if case == 'deleted' else None,
				)
				if case == 'missing':
					Post.objects.filter(pk=reply.pk).update(reply_to=None)
				item = self.channel('/users/bob/rss.xml').find('item')
				self.assertEqual(item.findtext('title'), '@bob (ответ) — Мой ответ')
				self.assertEqual(item.findtext('description'), '<p>Ответ на недоступное сообщение</p>Мой ответ')
				xml = ElementTree.tostring(item, encoding='unicode')
				for value in (str(parent.pk), 'alice', parent.text):
					self.assertNotIn(value, xml)

	def test_even_the_author_gets_only_public_content(self):
		secret = publish_post(self.alice.profile, 'Секрет #тест')
		self.alice.profile.is_private = True
		self.alice.profile.save()
		quote = publish_post(self.bob.profile, 'Публичная цитата #тест', quote_of=secret)
		hidden = publish_post(self.bob.profile, 'Скрыт #тест')
		deleted = publish_post(self.bob.profile, 'Удалён #тест')
		Post.objects.filter(pk=hidden.pk).update(hidden_at=timezone.now())
		Post.objects.filter(pk=deleted.pk).update(deleted_at=timezone.now())
		self.client.force_login(self.alice)
		for path in ('/rss.xml', '/users/bob/rss.xml', reverse('hashtag-rss', args=['тест'])):
			channel = self.channel(path)
			self.assertEqual([i.findtext('description') for i in channel.findall('item')], [quote.text])
			self.assertNotIn(str(secret.pk), ElementTree.tostring(channel, encoding='unicode'))
		self.assertEqual(self.client.get('/users/alice/rss.xml').status_code, 404)

	def test_unavailable_profiles_and_indexing_opt_out(self):
		publish_post(self.alice.profile, 'Не показывать')
		self.alice.profile.search_indexing = False
		self.alice.profile.save()
		publish_post(self.bob.profile, 'Заблокирован')
		self.bob.banned_until = timezone.now() + timedelta(days=1)
		self.bob.save()
		self.assertEqual(self.channel().findall('item'), [])
		for name in ('alice', 'bob'):
			self.assertEqual(self.client.get(f'/users/{name}/rss.xml').status_code, 404)
			page = self.client.get(f'/users/{name}/')
			self.assertNotContains(page, 'application/rss+xml')
			self.assertNotContains(page, 'RSS профиля')
		self.assertEqual(self.client.get('/users/missing/rss.xml').status_code, 404)

	def test_deactivated_author_disappears_from_every_feed(self):
		publish_post(self.alice.profile, 'Пост #test')
		self.alice.is_active = False
		self.alice.save()
		for path in ('/rss.xml', '/tags/test/rss.xml'):
			self.assertEqual(self.channel(path).findall('item'), [])
		self.assertEqual(self.client.get('/users/alice/rss.xml').status_code, 404)

	def test_html_escaping_attachments_and_poll_options(self):
		poll = publish_post(
			self.alice.profile,
			'Что <выбрать> & почему?\x0b\nhttps://example.org',
			poll_options=['<b>Да</b>', 'Нет & нет'],
			poll_duration=24,
		)
		media = Post.objects.create(author=self.bob.profile)
		Image.objects.create(post=media, file='video.mp4', kind=Image.Kind.VIDEO, position=1)
		Image.objects.create(post=media, file='cat.jpg', alt='Кот "><script>\x01')
		Image.objects.create(post=media, file='sound.mp3', kind=Image.Kind.AUDIO, position=2)
		request = RequestFactory().get('/rss.xml')
		with self.assertNumQueries(3):
			rss(request)
		channel = self.channel()
		attachments, question = channel.findall('item')
		self.assertEqual(question.findtext('title'), '@alice — Что <выбрать> & почему? https://example.org')
		self.assertIn('Пост с вложением', attachments.findtext('title'))
		html = attachments.findtext('description')
		self.assertIn('<img src="https://testserver/media/cat.jpg" alt="Кот &quot;&gt;&lt;script&gt;">', html)
		self.assertIn('<a href="https://testserver/media/video.mp4">Видео</a>', html)
		self.assertIn('<a href="https://testserver/media/sound.mp3">Аудио</a>', html)
		self.assertLess(html.index('cat.jpg'), html.index('video.mp4'))
		html = question.findtext('description')
		self.assertIn('Что &lt;выбрать&gt; &amp; почему?<br>', html)
		self.assertIn('href="https://example.org"', html)
		self.assertIn('<ul><li>&lt;b&gt;Да&lt;/b&gt;</li><li>Нет &amp; нет</li></ul>', html)
		self.assertNotIn(str(poll.author.user.email), ElementTree.tostring(channel, encoding='unicode'))

	def test_limit_and_stable_order_when_dates_match(self):
		posts = Post.objects.bulk_create([Post(author=self.alice.profile, text='Пост') for _ in range(RSS_LIMIT + 1)])
		Post.objects.update(created_at=timezone.now())
		expected = sorted((str(post.pk) for post in posts), reverse=True)[:RSS_LIMIT]
		self.assertEqual(
			[item.findtext('link') for item in self.channel().findall('item')],
			[f'https://testserver/p/{pk}/' for pk in expected],
		)

	def test_visible_links_and_autodiscovery_for_guests_and_members(self):
		for user in (None, self.alice):
			if user:
				self.client.force_login(user)
				self.assertNotContains(self.client.get('/following/'), 'application/rss+xml')
			for page, path in (
				('/', '/rss.xml'),
				('/users/bob/', '/users/bob/rss.xml'),
				('/tags/test/', '/tags/test/rss.xml'),
			):
				with self.subTest(page=page, user=user):
					response = self.client.get(page)
					self.assertContains(response, '<link rel="alternate" type="application/rss+xml"', count=1)
					self.assertContains(response, f'href="http://testserver{path}"')
					self.assertContains(response, f'href="{path}"')

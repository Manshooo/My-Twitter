from django.contrib.auth import get_user_model
from django.db.models import FETCH_RAISE
from django.template.loader import render_to_string
from django.test import RequestFactory, TestCase

from azzb.testing import ACTIVE

from .models import Post
from .pagination import PAGE_SIZE, PAGE_TEMPLATE, cursor_page
from .services import publish_post


class FeedQueryTests(TestCase):
	@classmethod
	def setUpTestData(cls):
		cls.user = get_user_model().objects.create_user('reader', 'reader@example.com', **ACTIVE)
		author = get_user_model().objects.create_user('author', 'author@example.com', **ACTIVE).profile
		for i in range(PAGE_SIZE + 1):
			publish_post(author, f'Тема {i} #новости', poll_options=['Да', 'Нет'], poll_duration='24')

	def test_feed_queries_including_render(self):
		request = RequestFactory().get('/')
		request.user = self.user
		query = Post.objects.for_feed(self.user).top_level().without_muted(self.user).without_not_interested(self.user)
		for size in (1, 5, PAGE_SIZE):
			# Карточки, изображения, теги, варианты опросов и свои голоса.
			with self.subTest(size=size), self.assertNumQueries(5):
				posts, _ = cursor_page(query.fetch_mode(FETCH_RAISE), None, size=size)
				html = render_to_string(PAGE_TEMPLATE, {'request': request, 'user': self.user, 'posts': posts})
				self.assertEqual(html.count('data-post-id='), size)

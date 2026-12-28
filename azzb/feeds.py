"""Публичные RSS-ленты сайта, профилей и хештегов."""

import re

from django.conf import settings
from django.db.models import F
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.template.defaultfilters import linebreaksbr
from django.urls import reverse
from django.utils.feedgenerator import Rss201rev2Feed
from django.utils.html import format_html, format_html_join
from django.utils.text import Truncator
from django.views.decorators.http import require_safe

from accounts.models import Profile
from post.models import Post
from post.text import linkify

RSS_LIMIT = 50
# Один недопустимый символ из вставленного текста ломает весь XML-документ.
INVALID_XML = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]')


def _description(request, post):
	# RSS-ридеры отображают description как HTML. Внутренние ссылки на теги и профили
	# из linkify относительные, поэтому здесь оставляем только внешние ссылки.
	parts = [linebreaksbr(linkify(post.text, entities=False))]
	for media in post.images.all():
		if not media.file:
			continue
		url = request.build_absolute_uri(media.file.url)
		if media.is_image:
			parts.append(format_html('<p><img src="{}" alt="{}"></p>', url, media.alt))
		else:
			parts.append(format_html('<p><a href="{}">{}</a></p>', url, media.get_kind_display()))
	if hasattr(post, 'poll'):
		options = format_html_join('', '<li>{}</li>', ((option.text,) for option in post.poll.options.all()))
		parts.append(format_html('<ul>{}</ul>', options))
	return INVALID_XML.sub('', ''.join(parts))


@require_safe
def rss(request, slug=None, name=None):
	posts = Post.objects.indexable()
	if slug is not None:
		profile = get_object_or_404(Profile.objects.public().select_related('user'), user__username=slug)
		if not profile.indexable:
			raise Http404
		posts = posts.filter(author=profile)
		title = f'Посты @{profile.user.username}'
		path = reverse('profile', args=[slug])
	elif name is not None:
		if name != name.lower():
			return redirect('hashtag-rss', name=name.lower(), permanent=True)
		posts = posts.filter(hashtags__name=name)
		title = f'Посты с тегом #{name}'
		path = reverse('hashtag', args=[name])
	else:
		title = 'Новые посты'
		path = reverse('index')

	feed = Rss201rev2Feed(
		title=INVALID_XML.sub('', f'{title} · AzzB'),
		description='Публичные посты и ответы в AzzB',
		link=request.build_absolute_uri(path),
		feed_url=request.build_absolute_uri(request.path),
		language=settings.LANGUAGE_CODE,
	)
	posts = (
		posts.annotate(author_login=F('author__user__username'))
		.select_related('poll')
		.prefetch_related('images', 'poll__options')
		.order_by('-created_at', '-id')[:RSS_LIMIT]
	)
	for post in posts:
		url = request.build_absolute_uri(reverse('post', args=[post.pk]))
		author = f'@{post.author_login}'
		summary = ' '.join(INVALID_XML.sub('', post.text).split()) or 'Пост с вложением'
		feed.add_item(
			title=f'{author} — {Truncator(summary).chars(100)}',
			link=url,
			unique_id=url,
			author_name=author,
			pubdate=post.created_at,
			updateddate=post.edited_at,
			description=_description(request, post),
		)
	response = HttpResponse(content_type=feed.content_type)
	feed.write(response, 'utf-8')
	return response

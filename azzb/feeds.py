"""Публичные RSS-ленты сайта, профилей и хештегов."""

import re

from django.conf import settings
from django.db.models import F, OuterRef, Subquery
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


def _reply_context(request, post):
	if not post.reply_author_login:
		return '<p>Ответ на недоступное сообщение</p>'
	message_url = request.build_absolute_uri(reverse('post', args=[post.reply_to_id]))
	profile_url = request.build_absolute_uri(reverse('profile', args=[post.reply_author_login]))
	return format_html(
		'<p>В ответ на <a href="{}">сообщение</a> <a href="{}">@{}</a></p>',
		message_url,
		profile_url,
		post.reply_author_login,
	)


def _description(request, post):
	# RSS-ридеры отображают description как HTML. Внутренние ссылки на теги и профили
	# из linkify относительные, поэтому здесь оставляем только внешние ссылки.
	parts = [_reply_context(request, post)] if post.is_reply else []
	parts.append(linebreaksbr(linkify(post.text, entities=False)))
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
	# Исходный пост может быть вне этой ленты. Упоминать его можно только при доступности в RSS.
	parent = Post.objects.indexable().filter(pk=OuterRef('reply_to_id')).order_by()
	posts = (
		posts.annotate(
			author_login=F('author__user__username'),
			reply_author_login=Subquery(parent.values('author__user__username')),
		)
		.select_related('poll')
		.prefetch_related('images', 'poll__options')
		.order_by('-created_at', '-id')[:RSS_LIMIT]
	)
	for post in posts:
		url = request.build_absolute_uri(reverse('post', args=[post.pk]))
		author = f'@{post.author_login}'
		byline = author
		if post.is_reply:
			byline += f' (ответ @{post.reply_author_login})' if post.reply_author_login else ' (ответ)'
		summary = ' '.join(INVALID_XML.sub('', post.text).split()) or 'Пост с вложением'
		feed.add_item(
			title=f'{byline} — {Truncator(summary).chars(100)}',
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

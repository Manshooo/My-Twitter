from datetime import timedelta
from typing import TYPE_CHECKING, cast
from uuid import UUID, uuid4

from django.contrib.postgres.indexes import GinIndex
from django.contrib.postgres.search import SearchVector, SearchVectorField
from django.db import connection, models
from django.db.models import (
	BooleanField, Case, Count, Exists, F, FloatField, IntegerField, OuterRef, Prefetch, Q, Subquery, Value, When,
)
from django.db.models.functions import Cast, Coalesce, Extract, Greatest, Least, Now, Power
from django.utils import timezone

from accounts.models import Block, FollowThrough, Mute, Profile

if TYPE_CHECKING:
	# Есть только в django-stubs (requirements-dev.txt), поэтому импорт — лишь для проверки типов.
	from django_stubs_ext.db.models.manager import RelatedManager


def poll_prefetches(user):
	"""Варианты опросов с числом голосов и голос пользователя — запросом на страницу, и только
	если на странице есть опросы (Django не делает prefetch для пустого набора)."""
	result = []
	for prefix in ('poll', 'repost_of__poll'):
		result.append(Prefetch(f'{prefix}__options', queryset=PollOption.objects.annotate(votes_n=Count('votes'))))
		if user is not None and user.is_authenticated:
			mine = PollVote.objects.filter(profile_id=user.profile.pk)
			result.append(Prefetch(f'{prefix}__votes', queryset=mine, to_attr='mine'))
	return result


class PostQuerySet(models.QuerySet['Post']):
	def visible_to(self, user):
		"""Единственное место, которое решает, какие посты может видеть пользователь.

		Все ленты, профиль, лайки, уведомления (а позже поиск) берут посты только отсюда.
		Скрываем удалённые, посты отключённых и забаненных аккаунтов (E4), скрытые модераторами
		(кроме собственных — автор видит их с пометкой) и тех, с кем у пользователя блокировка
		в любую сторону (E3). Посты закрытых аккаунтов видят только автор и его подписчики (E5).
		Репост виден, только если виден и сам исходный пост (D4).
		"""
		posts = self._visible(user)
		originals = Post.objects.all()._visible(user).values('pk')
		return posts.filter(Q(is_repost=False) | Q(repost_of__in=originals))

	def indexable(self):
		"""Посты для sitemap и RSS, независимо от того, кто открыл ссылку."""
		return self.visible_to(None).filter(is_repost=False, author__search_indexing=True)

	def _visible(self, user):
		posts = (
			self.filter(deleted_at__isnull=True, author__user__is_active=True)
			.exclude(author__user__banned_until__gt=timezone.now())
		)
		if user is None or not user.is_authenticated:
			return posts.filter(hidden_at__isnull=True, author__is_private=False)
		posts = posts.filter(Q(hidden_at__isnull=True) | Q(author_id=user.pk))
		followed = FollowThrough.objects.filter(follower__user_id=user.pk).values('followee__user_id')
		posts = posts.filter(Q(author__is_private=False) | Q(author_id=user.pk) | Q(author_id__in=followed))
		# author_id — это id пользователя (to_field='user'), поэтому сравниваем с user_id профилей.
		return posts.exclude(
			author_id__in=Block.objects.filter(blocker__user_id=user.pk).values('blocked__user_id'),
		).exclude(
			author_id__in=Block.objects.filter(blocked__user_id=user.pk).values('blocker__user_id'),
		)

	def without_muted(self, user):
		"""Для лент: без постов заглушённых (E3). Профиль и ветка обсуждения их по-прежнему показывают."""
		if user is None or not user.is_authenticated:
			return self
		muted = Mute.objects.filter(muter__user_id=user.pk).values('muted__user_id')
		return self.exclude(author_id__in=muted).exclude(repost_of__author_id__in=muted)

	def without_not_interested(self, user):
		"""Для «Свежего», «Горячего» и «Для вас»: без того, что человек отметил «Не интересно»
		(tracking.NegativeFeedback). Подписки, профиль, тег и ветка показывают всё."""
		if user is None or not user.is_authenticated:
			return self
		from tracking.models import NegativeFeedback

		marks = NegativeFeedback.objects.filter(user_id=user.pk)
		posts = marks.filter(kind=NegativeFeedback.Kind.POST).values('post_id')
		authors = marks.filter(kind=NegativeFeedback.Kind.AUTHOR).values('author_id')
		tags = marks.filter(kind=NegativeFeedback.Kind.TAG).values('tag_id')
		return (
			self.exclude(pk__in=posts).exclude(repost_of_id__in=posts)
			.exclude(author_id__in=authors).exclude(repost_of__author_id__in=authors)
			.exclude(hashtags__in=tags).exclude(repost_of__hashtags__in=tags)
		)

	def top_level(self):
		"""Без ответов: ленты показывают только начала обсуждений, ответы живут на странице поста."""
		return self.filter(is_reply=False)

	def _cards(self, user):
		"""Всё, что нужно карточке: автор, вложения, число лайков, «мой ли лайк», «мой ли репост»
		и цитируемый пост — запросами на страницу, а не на каждый пост. Счётчики ответов
		и репостов хранятся в самом посте.

		Карточка репоста показывает исходный пост, поэтому лайки и прочее считаются по shown_id."""
		if user is not None and user.is_authenticated:
			liked = Exists(Like.objects.filter(post_id=OuterRef('shown_id'), profile_id=user.profile.pk))
			reposted = Exists(Post.objects.filter(
				repost_of_id=OuterRef('shown_id'), author_id=user.pk, deleted_at__isnull=True,
			))
			bookmarked = Exists(Bookmark.objects.filter(post_id=OuterRef('shown_id'), profile_id=user.profile.pk))
		else:
			liked = reposted = bookmarked = Value(False, output_field=BooleanField())
		likes = (
			Like.objects.filter(post_id=OuterRef('shown_id')).order_by()
			.values('post_id').annotate(n=Count('*')).values('n')
		)
		return (
			self.select_related(
				'author__user', 'reply_to__author__user', 'quote_of__author__user',
				'repost_of__author__user', 'repost_of__reply_to__author__user', 'repost_of__quote_of__author__user',
			)
			.select_related('poll', 'repost_of__poll')
			.prefetch_related(
				'images', 'quote_of__images', 'repost_of__images', 'repost_of__quote_of__images',
				# Тег для «Не интересно: тема» в меню карточки.
				'hashtags', 'repost_of__hashtags',
				*poll_prefetches(user),
			)
			.annotate(shown_id=Coalesce('repost_of_id', 'id'), shown_quote_id=Coalesce('repost_of__quote_of_id', 'quote_of_id'))
			.annotate(
				likes_n=Coalesce(Subquery(likes, output_field=IntegerField()), 0),
				is_liked=liked,
				is_reposted=reposted,
				is_bookmarked=bookmarked,
				quote_available=Exists(Post.objects.visible_to(user).filter(pk=OuterRef('shown_quote_id'))),
			)
		)

	def for_feed(self, user):
		"""Посты, которые пользователь видит, готовые к выводу карточками."""
		return self.visible_to(user)._cards(user)

	def hot(self):
		"""«Горячее» (G1): вовлечённость × спорность / (часы + 2)^1.5 — свежее обсуждаемое выше
		старого популярного (формула — docs/feed.md). Считается в запросе: ответы и репосты хранятся в посте, лайки уже
		посчитаны для карточек (likes_n), поэтому вызывать после for_feed(). Окно HOT_WINDOW
		ограничивает работу базы: через месяц пост с любым числом лайков в топ уже не попадёт."""
		return self._ranked(HOT_WINDOW, _engagement() * _controversy() / _age_penalty())

	def for_you(self, user):
		"""«Для вас», сортировка «Популярное»: оценка «Горячего», умноженная на личные множители
		(docs/feed.md). Без подписок и лайков все множители — 1, и лента совпадает с «Горячим».
		К вовлечённости прибавлена единица: свежий пост без лайков от того, на кого подписан,
		тоже получает место, а не стоит последним с нулевой оценкой. Вызывать после for_feed()."""
		if user is None or not user.is_authenticated:
			return self.hot()
		me = user.profile.pk
		since = timezone.now() - AFFINITY_WINDOW
		follows = FollowThrough.objects.filter(follower_id=me)
		author = OuterRef('author_id')  # Post.author ссылается на Profile.user: это id пользователя
		followed = Exists(follows.filter(followee__user_id=author))
		liked_author = Exists(Like.objects.filter(profile_id=me, created_at__gte=since, post__author_id=author))
		replied_author = Exists(Post.objects.filter(
			author_id=user.pk, is_reply=True, created_at__gte=since, reply_to__author_id=author,
		))
		followee_ids = follows.values('followee_id')
		liked_by_follows = Exists(Like.objects.filter(post_id=OuterRef('pk'), profile_id__in=followee_ids))
		reposted_by_follows = Exists(Post.objects.filter(
			repost_of_id=OuterRef('pk'), is_repost=True, deleted_at__isnull=True, author__id__in=followee_ids,
		))
		quoted_by_follows = Exists(Post.objects.filter(
			quote_of_id=OuterRef('pk'), deleted_at__isnull=True, author__id__in=followee_ids,
		))
		liked_tags = PostHashtag.objects.filter(
			post__like__profile_id=me, post__like__created_at__gte=since,
		).values('hashtag_id')
		tagged = Exists(PostHashtag.objects.filter(post_id=OuterRef('pk'), hashtag_id__in=liked_tags))

		def boost(condition, factor):
			return Case(When(condition, then=Value(factor)), default=Value(1.0), output_field=FloatField())

		score = (
			(_engagement() + Value(1.0)) * _controversy() / _age_penalty()
			* boost(followed, 3.0)
			* boost(liked_author | replied_author, 2.0)
			* boost(liked_by_follows | reposted_by_follows | quoted_by_follows, 1.5)
			* boost(tagged, 1.5)
		)
		return self._ranked(FOR_YOU_WINDOW, score)

	def _ranked(self, window, score):
		# Без репостов: иначе пост стоял бы в ленте столько раз, сколько его репостили.
		# Цитаты входят в reposts_count; для оценки их нужно отдельно — считаем подзапросом.
		quotes = (
			Post.objects.filter(quote_of_id=OuterRef('pk'), deleted_at__isnull=True)
			.order_by().values('quote_of_id').annotate(n=Count('pk')).values('n')
		)
		return (
			self.filter(is_repost=False, created_at__gte=timezone.now() - window)
			.annotate(quotes_n=Coalesce(Subquery(quotes, output_field=IntegerField()), 0))
			.annotate(hot_score=score)
			.order_by('-hot_score', '-created_at', '-id')
		)

	def in_thread(self, user):
		"""Посты для ветки обсуждения: и те, что пользователь не видит, — они выводятся заглушкой
		(available=False), чтобы ветка не рвалась, а счётчик ответов сходился с тем, что в ней.
		Удалённый пост без ответов не нужен и заглушкой: он и в счётчиках не учитывается."""
		available = Exists(Post.objects.visible_to(user).filter(pk=OuterRef('pk')))
		return self.thread_members()._cards(user).annotate(available=available)

	def thread_members(self):
		"""Кто вообще есть в ветке, без аннотаций для карточек: всё, кроме удалённых постов без ответов."""
		return self.exclude(deleted_at__isnull=False, replies_count=0)


HOT_WINDOW = timedelta(days=30)
FOR_YOU_WINDOW = timedelta(days=7)
# За какой срок лайки и ответы говорят об интересах (авторы, теги).
AFFINITY_WINDOW = timedelta(days=30)
# Насколько спорность может опустить пост: не ниже половины оценки — обсуждение тоже интерес.
CONTROVERSY_FLOOR = 0.5


def _approval():
	# Репосты без цитат: reposts_count считает и то и другое.
	return Cast(F('likes_n') + F('reposts_count') - F('quotes_n'), FloatField())


def _discussion():
	return Cast(F('replies_count') + F('quotes_n'), FloatField())


def _engagement():
	"""Вовлечённость: лайк — 1, ответ и цитата — 2 (это высказывание), репост — 3 (поделиться с подписчиками)."""
	reposts = F('reposts_count') - F('quotes_n')
	return Cast(F('likes_n') + 2 * F('replies_count') + 2 * F('quotes_n') + 3 * reposts, FloatField())


def _controversy():
	"""Спорность: когда ответов и цитат заметно больше, чем лайков и репостов, пост скорее
	высмеивают или спорят с ним («ratio»), чем поддерживают. Множитель от 0,5 до 1:
	2·(одобрение + 1) / (обсуждение + 1), не больше 1 и не меньше 0,5."""
	ratio = Value(2.0) * (_approval() + Value(1.0)) / (_discussion() + Value(1.0))
	return Greatest(Value(CONTROVERSY_FLOOR), Least(Value(1.0), ratio))


def _age_penalty():
	hours = Extract(Now() - F('created_at'), 'epoch') / Value(3600.0)
	return Power(hours + Value(2.0), Value(1.5))


class Post(models.Model):
	
	id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
	text = models.TextField("Текст поста", blank=True, default="")
	author = models.ForeignKey(Profile, to_field='user', on_delete=models.CASCADE, related_name='posts')
	updated = models.DateTimeField("Дата обновления", auto_now=True)
	created_at = models.DateTimeField("Дата публикации", auto_now_add=True)
	likes = models.ManyToManyField(Profile, verbose_name="Классы", blank=True, related_name='profile_liked', through='Like')
	# Ответ — это обычный пост с родителем: лайки, вложения, а позже жалобы, поиск и уведомления
	# работают для ответов без отдельного кода. Посты удаляются мягко (deleted_at), так что ветка
	# не рвётся. Если строку всё же сотрут из базы (админка), ответ останется с reply_to = NULL,
	# а is_reply не даст ему всплыть в лентах как новому посту.
	reply_to = models.ForeignKey(
		'self', verbose_name="Ответ на", null=True, blank=True, on_delete=models.SET_NULL, related_name='replies',
	)
	is_reply = models.BooleanField("Это ответ", default=False)
	# Репост (D4) — пустой пост со ссылкой на исходный; в ленте выводится карточкой исходного.
	# is_repost, как is_reply, переживает стирание исходного из базы (repost_of = NULL).
	repost_of = models.ForeignKey(
		'self', verbose_name="Репост", null=True, blank=True, on_delete=models.SET_NULL, related_name='reposts',
	)
	is_repost = models.BooleanField("Это репост", default=False)
	# Цитата — обычный пост со своим текстом и карточкой цитируемого внутри.
	quote_of = models.ForeignKey(
		'self', verbose_name="Цитата", null=True, blank=True, on_delete=models.SET_NULL, related_name='quotes',
	)
	# Репосты и цитаты этого поста, кроме удалённых. Меняется только через shift_repost_counts.
	reposts_count = models.PositiveIntegerField("Репостов и цитат", default=0)
	# Сколько людей видели пост в ленте или открыли его (tracking.services.count_views): один раз
	# на человека за срок хранения показов. Гости и те, у кого сбор не идёт, не считаются.
	views_count = models.PositiveIntegerField("Просмотров", default=0)
	# Когда автор последний раз менял текст. updated не годится: он меняется при любом save().
	edited_at = models.DateTimeField("Изменён", null=True, blank=True)
	# Скрыт модератором (E4): пропадает у всех, кроме автора, — тот видит пометку с причиной.
	hidden_at = models.DateTimeField("Скрыт модератором", null=True, blank=True)
	hidden_reason = models.CharField("Причина скрытия", max_length=200, blank=True, default="")
	# Сколько ответов во всей ветке под постом, на любой глубине, кроме удалённых авторами.
	# Меняется только через shift_ancestor_counts: при ответе и удалении — у всей цепочки вверх.
	replies_count = models.PositiveIntegerField("Ответов в ветке", default=0)
	# Удалён автором. Содержимое хранится ещё RETENTION_CONTENT на случай законных запросов
	# (azzb/retention.py), затем стирается (purged_at); строка остаётся, чтобы ветка не рвалась.
	deleted_at = models.DateTimeField("Удалён автором", null=True, blank=True)
	purged_at = models.DateTimeField("Содержимое стёрто", null=True, blank=True)
	# Поиск (D3): вектор считает сама база при каждой записи текста, словарь — русский (морфология).
	search_vector = models.GeneratedField(
		expression=SearchVector('text', config='russian'), output_field=SearchVectorField(), db_persist=True,
	)

	# cast — только для подсказок типов: as_manager() теряет методы PostQuerySet (visible_to и т. п.).
	objects = cast(PostQuerySet, PostQuerySet.as_manager())
	# Поля и обратные связи, которые Django создаёт сам; аннотации — только для редактора.
	author_id: int
	reply_to_id: UUID | None
	images: 'RelatedManager[Image]'
	revisions: 'RelatedManager[PostRevision]'
	replies: 'RelatedManager[Post]'

	def get_likes(self):
		return self.likes.all()
	@property
	def likes_count(self):
		return self.likes.all().count()
	def __str__(self) -> str:
		return str(self.author.username)
	class Meta:
		verbose_name = 'Пост'
		verbose_name_plural = 'Посты'
		ordering = ["-created_at"]
		indexes = [
			# Ленты: только посты верхнего уровня, от новых к старым.
			models.Index(fields=['is_reply', '-created_at'], name='post_top_level_recent'),
			# Ветка: ответы на пост по времени.
			models.Index(fields=['reply_to', 'created_at'], name='post_replies_by_time'),
			GinIndex(fields=['search_vector'], name='post_search'),
		]
		constraints = [
			models.UniqueConstraint(
				fields=['author', 'repost_of'], condition=Q(repost_of__isnull=False, deleted_at__isnull=True),
				name='repost_once',
			),
		]

def shift_ancestor_counts(post_ids, delta):
	"""Прибавить delta к replies_count всех постов выше по ветке — для каждого из post_ids.
	Один запрос на любое число постов: у предка, над которым удаляют сразу несколько
	постов (удаление аккаунта), счётчик уменьшится на их число."""
	post_ids = list(post_ids)
	if not post_ids:
		return
	marks = ', '.join(['%s'] * len(post_ids))
	# GREATEST — страховка: счётчик не уйдёт в минус, даже если когда-то разошёлся с базой.
	sql = f'''
		WITH RECURSIVE up(id) AS (
			SELECT reply_to_id FROM post_post WHERE id IN ({marks}) AND reply_to_id IS NOT NULL
			UNION ALL
			SELECT p.reply_to_id FROM post_post p JOIN up ON p.id = up.id WHERE p.reply_to_id IS NOT NULL
		)
		UPDATE post_post SET replies_count = GREATEST(replies_count + %s * c.n, 0)
		FROM (SELECT id, COUNT(*) AS n FROM up GROUP BY id) c
		WHERE post_post.id = c.id
	'''
	with connection.cursor() as cursor:
		cursor.execute(sql, [*post_ids, delta])


def shift_repost_counts(post_ids, delta):
	"""Прибавить delta к reposts_count постов, которые репостят или цитируют посты из post_ids."""
	post_ids = list(post_ids)
	if not post_ids:
		return
	marks = ', '.join(['%s'] * len(post_ids))
	sql = f'''
		UPDATE post_post SET reposts_count = GREATEST(reposts_count + %s * c.n, 0)
		FROM (
			SELECT COALESCE(repost_of_id, quote_of_id) AS id, COUNT(*) AS n FROM post_post
			WHERE id IN ({marks}) AND COALESCE(repost_of_id, quote_of_id) IS NOT NULL GROUP BY 1
		) c
		WHERE post_post.id = c.id
	'''
	with connection.cursor() as cursor:
		cursor.execute(sql, [delta, *post_ids])


class PostRevision(models.Model):
	"""Прежняя версия текста поста. Пишется при каждом редактировании; видна в админке —
	модераторам важно, что было в посте до правки (например, после жалобы)."""
	post = models.ForeignKey(Post, on_delete=models.CASCADE, related_name='revisions', verbose_name='Пост')
	post_id: UUID
	text = models.TextField("Текст")
	# С какого момента этот текст был в посте и когда его заменили.
	valid_from = models.DateTimeField("Действовал с")
	replaced_at = models.DateTimeField("Заменён", auto_now_add=True)

	class Meta:
		ordering = ['-replaced_at']
		verbose_name = 'Прежняя версия'
		verbose_name_plural = 'Прежние версии'

	def __str__(self):
		return f'{self.post_id} до {self.replaced_at:%d.%m.%Y %H:%M}'


class Like(models.Model):
	"""Лайк с временем: нужен для «Горячего» с учётом свежести и для рекомендаций.

	Живёт в той же таблице, что и прежняя автоматическая связь Post.likes, поэтому
	post.likes.add()/remove() и все старые запросы работают как раньше.
	"""
	post = models.ForeignKey(Post, on_delete=models.CASCADE)
	profile = models.ForeignKey(Profile, on_delete=models.CASCADE)
	post_id: UUID
	profile_id: int
	created_at = models.DateTimeField("Когда поставлен", auto_now_add=True)

	class Meta:
		db_table = 'post_post_likes'
		# Совпадает с уникальным индексом, который Django создал для автоматической связи.
		unique_together = [('post', 'profile')]
		verbose_name = 'Лайк'
		verbose_name_plural = 'Лайки'

	def __str__(self):
		return f'{self.profile} → {self.post_id}'


class Hashtag(models.Model):
	"""Тег (D2). Имя хранится в нижнем регистре: #Москва и #москва — один тег."""
	name = models.CharField("Тег", max_length=64, unique=True)
	posts = models.ManyToManyField(Post, through='PostHashtag', related_name='hashtags')

	class Meta:
		verbose_name = 'Хэштег'
		verbose_name_plural = 'Хэштеги'

	def __str__(self):
		return f'#{self.name}'


class PostHashtag(models.Model):
	post = models.ForeignKey(Post, on_delete=models.CASCADE)
	hashtag = models.ForeignKey(Hashtag, on_delete=models.CASCADE)

	class Meta:
		constraints = [models.UniqueConstraint(fields=['hashtag', 'post'], name='post_hashtag_once')]


class Mention(models.Model):
	"""@упоминание (D2): кого из существующих людей упомянули в посте."""
	post = models.ForeignKey(Post, on_delete=models.CASCADE, related_name='mentions')
	profile = models.ForeignKey(Profile, on_delete=models.CASCADE, related_name='mentioned_in')

	class Meta:
		verbose_name = 'Упоминание'
		verbose_name_plural = 'Упоминания'
		constraints = [models.UniqueConstraint(fields=['post', 'profile'], name='mention_once')]


POLL_MIN_OPTIONS, POLL_MAX_OPTIONS = 2, 4
POLL_OPTION_MAX_LENGTH = 50
# Сколько длится опрос: часы → подпись в composer.
POLL_DURATIONS = {1: '1 час', 24: '1 день', 72: '3 дня', 168: '7 дней'}


class Poll(models.Model):
	"""Опрос (B7) — часть поста: варианты, срок, один голос на человека. Результаты видны
	автору, проголосовавшим и всем после окончания. Создаётся только через post.services.publish_post."""
	post = models.OneToOneField(Post, on_delete=models.CASCADE, related_name='poll', verbose_name='Пост')
	ends_at = models.DateTimeField('Заканчивается')
	# Когда разосланы уведомления «Опрос завершён» (notifications.services.close_poll).
	closed_at = models.DateTimeField('Итоги разосланы', null=True, blank=True)

	class Meta:
		verbose_name = 'Опрос'
		verbose_name_plural = 'Опросы'
		indexes = [
			models.Index(fields=['ends_at'], condition=models.Q(closed_at__isnull=True), name='poll_waiting_close'),
		]

	def __str__(self):
		return f'Опрос к {self.post_id}'

	@property
	def is_open(self):
		return self.ends_at > timezone.now()


class PollOption(models.Model):
	poll = models.ForeignKey(Poll, on_delete=models.CASCADE, related_name='options')
	text = models.CharField('Вариант', max_length=POLL_OPTION_MAX_LENGTH)
	position = models.PositiveSmallIntegerField(default=0)

	class Meta:
		ordering = ['position']

	def __str__(self):
		return self.text


class PollVote(models.Model):
	poll = models.ForeignKey(Poll, on_delete=models.CASCADE, related_name='votes')
	option = models.ForeignKey(PollOption, on_delete=models.CASCADE, related_name='votes')
	profile = models.ForeignKey(Profile, on_delete=models.CASCADE, related_name='poll_votes')
	created_at = models.DateTimeField(auto_now_add=True)

	class Meta:
		constraints = [models.UniqueConstraint(fields=['poll', 'profile'], name='poll_vote_once')]


class Bookmark(models.Model):
	"""Закладка (D5): видна только владельцу, автор поста о ней не узнаёт."""
	profile = models.ForeignKey(Profile, on_delete=models.CASCADE, related_name='bookmarks')
	post = models.ForeignKey(Post, on_delete=models.CASCADE, related_name='bookmarks')
	created_at = models.DateTimeField("Когда добавлена", auto_now_add=True)

	class Meta:
		verbose_name = 'Закладка'
		verbose_name_plural = 'Закладки'
		constraints = [models.UniqueConstraint(fields=['profile', 'post'], name='bookmark_once')]
		indexes = [models.Index(fields=['profile', '-created_at'], name='bookmark_recent')]

	def __str__(self):
		return f'{self.profile} 🔖 {self.post_id}'


def post_image_path(instance, filename):
	# Файлы раскладываются по месяцам, чтобы в одной папке не копились сотни тысяч.
	return f"posts/{timezone.now():%Y/%m}/{filename}"


MAX_MEDIA = 9
ALT_MAX_LENGTH = 1000


class Image(models.Model):
	"""Вложение поста. Сохраняем прежнюю таблицу и связь images для существующих постов."""

	class Kind(models.TextChoices):
		IMAGE = 'image', 'Изображение'
		VIDEO = 'video', 'Видео'
		GIF = 'gif', 'GIF'
		AUDIO = 'audio', 'Аудио'

	id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
	kind = models.CharField("Тип", max_length=5, choices=Kind, default=Kind.IMAGE)
	file = models.FileField("Файл", upload_to=post_image_path, default=None, null=True)
	post = models.ForeignKey(Post, on_delete=models.CASCADE, related_name='images', verbose_name="Пост")
	post_id: UUID
	alt = models.CharField("Описание для незрячих", max_length=ALT_MAX_LENGTH, blank=True, default="")
	position = models.PositiveSmallIntegerField("Порядок", default=0)
	width = models.PositiveIntegerField("Ширина", null=True, blank=True)
	height = models.PositiveIntegerField("Высота", null=True, blank=True)

	class Meta:
		ordering = ['position']
		verbose_name = 'Вложение'
		verbose_name_plural = 'Вложения'

	@property
	def is_image(self):
		return self.kind in (self.Kind.IMAGE, self.Kind.GIF)

	@property
	def ratio(self):
		"""Пропорции одиночного вложения в ленте: как есть, но не уже 4:5 и не шире 2:1."""
		if not self.width or not self.height:
			return '16 / 9'
		value = min(max(self.width / self.height, 0.8), 2.0)
		return f'{value:.4f}'

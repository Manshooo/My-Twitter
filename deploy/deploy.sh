#!/usr/bin/env bash
# Выкладка AzzB (A10): копия базы → образ → миграции → перезапуск → проверка.
# Запускает deploy-джоба CI (с SHA коммита) или вы вручную: /srv/azzb/deploy.sh [тег]
# Тег — SHA коммита из ghcr.io/manshooo/my-twitter; без тега — latest. Подробно — docs/deploy/docker.md.
set -euo pipefail

DIR=${AZZB_DIR:-/srv/azzb}
IMAGE=ghcr.io/manshooo/my-twitter
TAG=${1:-latest}
cd "$DIR"
# CI сериализует свои запуски, но откат могут запустить вручную в то же время.
exec 9>.deploy.lock
flock -n 9 || { echo "Уже идёт другая выкладка" >&2; exit 1; }
export AZZB_TAG=$TAG
# Правка .env (например, включение realtime) пересоздаёт контейнеры: compose видит новый отпечаток.
export AZZB_ENV_HASH=$(sha256sum .env | cut -c1-12)
compose() { docker compose -f docker-compose.prod.yml "$@"; }
PREVIOUS=
ROLLBACK=
if [[ -f .deployed-tag ]]; then PREVIOUS=$(cat .deployed-tag); fi
if [[ -f .previous-tag ]]; then ROLLBACK=$(cat .previous-tag); fi

save_tag() {
	printf '%s\n' "$2" > "$1.tmp"
	mv -f "$1.tmp" "$1"
}

# latest перемещается при pull. Фиксируем конкретный образ для manage.sh и отката.
pin_latest() {
	local id tag
	id=$(docker image inspect --format '{{.Id}}' "$IMAGE:latest") || return 1
	tag="local-${id#sha256:}"
	docker image tag "$id" "$IMAGE:$tag" || return 1
	echo "$tag"
}

cleanup_images() {
	local tags tag ref containers
	# При первом запуске без истории безопаснее дождаться второй успешной версии.
	[[ -n "$ROLLBACK" ]] || return 0
	docker image inspect "$IMAGE:$TAG" "$IMAGE:$ROLLBACK" >/dev/null || return 1
	tags=$(docker image ls "$IMAGE" --format '{{.Tag}}') || return 1
	while IFS= read -r tag; do
		[[ "$tag" != "$TAG" && "$tag" != "$ROLLBACK" ]] || continue
		# Не трогаем произвольные ручные теги, другие репозитории и контейнеры, даже остановленные.
		[[ "$tag" =~ ^([0-9a-f]{40}|local-[0-9a-f]{64}|latest)$ ]] || continue
		ref="$IMAGE:$tag"
		containers=$(docker ps -aq --filter "ancestor=$ref") || return 1
		[[ -z "$containers" ]] || continue
		docker image rm "$ref" || return 1
	done <<< "$tags"
}

on_error() {
	echo
	echo "!! Выкладка $TAG не удалась. Сайт работает на том, что успело запуститься."
	if [ -n "$PREVIOUS" ]; then
		echo "   Вернуть прошлую версию:  $DIR/deploy.sh $PREVIOUS"
	fi
	echo "   Если сломали миграции — база до выкладки: $DUMP"
	echo "   (pg_restore --clean --if-exists -h localhost -U azzb -d azzb $DUMP, сайт на это время остановить)"
	echo "   Журнал: journalctl -t azzb-web -t azzb-worker -t azzb-poll-reconcile -t azzb-ws -t azzb-redis -n 100 --no-pager"
}
DUMP="(не сделана)"
trap on_error ERR

echo "== 1/5 Копия базы"
mkdir -p backups
DUMP="$DIR/backups/predeploy-$(date +%F-%H%M)-${TAG:0:12}.dump"
# Пароль — из ~/.pgpass (docs/deploy/docker.md, шаг 3).
pg_dump --format=custom -h localhost -U "${PGUSER:-azzb}" "${PGDATABASE:-azzb}" > "$DUMP"
# Хранятся три последние: ночные копии — отдельно (backup.sh).
ls -1t backups/predeploy-*.dump | tail -n +4 | xargs -r rm --

echo "== 2/5 Образы $TAG"
if [[ "$PREVIOUS" == latest ]]; then
	# Переход со старого deploy.sh, где в .deployed-tag мог остаться latest.
	PREVIOUS=$(pin_latest)
	save_tag .deployed-tag "$PREVIOUS"
fi
if [[ "$TAG" =~ ^local-[0-9a-f]{64}$ ]]; then
	docker image inspect "$IMAGE:$TAG" >/dev/null
	compose pull --policy missing
else
	compose pull
	if [[ "$TAG" == latest ]]; then
		TAG=$(pin_latest)
		export AZZB_TAG=$TAG
	fi
fi

echo "== 3/5 Миграции"
compose run --rm --no-deps web python manage.py migrate --noinput

echo "== 4/5 Перезапуск"
# web, worker, poll-reconcile, а с COMPOSE_PROFILES=realtime в .env — ещё ws и redis (F1). Redis перезапускается, только если сменился образ.
compose up -d --remove-orphans --wait --wait-timeout 90

echo "== 5/5 Проверка"
curl -fsS --retry 10 --retry-delay 3 --retry-all-errors -H 'Host: azzb.ru' http://127.0.0.1:8001/healthz
echo
ws=$(compose ps -q ws)
if [[ -n "$ws" ]]; then
	curl -fsS --retry 10 --retry-delay 3 --retry-all-errors -H 'Host: azzb.ru' http://127.0.0.1:8002/healthz
	echo
fi
if [[ -n "$PREVIOUS" && "$TAG" != "$PREVIOUS" ]]; then
	ROLLBACK=$PREVIOUS
	save_tag .previous-tag "$ROLLBACK"
fi
save_tag .deployed-tag "$TAG"
if ! cleanup_images; then
	echo "::warning::Не удалось завершить очистку старых образов $IMAGE. Проверьте свободное место." >&2
fi
echo "Готово: $TAG (было: ${PREVIOUS:-—})"

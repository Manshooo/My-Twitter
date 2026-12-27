#!/usr/bin/env bash
# Прогоняем настоящий сценарий выкладки в пустом каталоге без Docker, сети и БД.
set -euo pipefail
script=$(cd "$(dirname "$0")" && pwd)/deploy.sh
export AZZB_DIR
AZZB_DIR=$(mktemp -d)
trap 'rm -rf -- "$AZZB_DIR"' EXIT
cd "$AZZB_DIR"
touch .env
export repo=ghcr.io/manshooo/my-twitter
export a b c busy old new
a=$(printf 'a%.0s' {1..40})
b=$(printf 'b%.0s' {1..40})
c=$(printf 'c%.0s' {1..40})
busy=$(printf 'd%.0s' {1..40})
old=$(printf '1%.0s' {1..64})
new=$(printf '2%.0s' {1..64})

pg_dump() { echo dump; }
curl() { [[ "${fail_health:-}" != "${*: -1}" ]]; }
flock() { [[ "$*" == "-n 9" ]]; }
docker() {
	case "$1 $2" in
		'compose -f')
			case "$4" in
				pull) echo "$new" > latest-id; echo "$*" >> pulls ;;
				ps) [[ "${fail_ps:-}" != yes ]] || return 1; echo ws ;;
				run|up) echo "$AZZB_TAG" > running ;;
				*) return 1 ;;
			esac ;;
		'image inspect')
			[[ "${missing:-}" != yes ]] || return 1
			if [[ "$3" == --format ]]; then echo "sha256:$(cat latest-id)"; fi ;;
		'image tag') echo "$4" >> pinned ;;
		'image ls')
			[[ "$3" == "$repo" && "$5" == '{{.Tag}}' ]] || return 1
			printf '%s\n' "$a" "$b" "$c" "$busy" manual "<none>" ;;
		'ps -aq')
			if [[ "$4" == "ancestor=$repo:$busy" ]]; then echo container; fi ;;
		'image rm')
			echo "$*" >> removals
			[[ "${fail_remove:-}" != yes ]] ;;
		*) echo "$*" >> unexpected; return 1 ;;
	esac
}
export -f pg_dump curl docker flock

deploy() {
	: > removals
	bash "$script" "$@" > log 2>&1
}

# Без известной пары версий ничего не удаляем. Повтор и откат сохраняют вторую версию.
deploy "$a"
[[ ! -s removals ]]
deploy "$b"
[[ $(cat removals) == "image rm $repo:$c" && $(cat .previous-tag) == "$a" ]]
deploy "$b"
[[ $(cat removals) == "image rm $repo:$c" && $(cat .previous-tag) == "$a" ]]
deploy "$a"
[[ $(cat removals) == "image rm $repo:$c" && $(cat .previous-tag) == "$b" ]]

for port in 8001 8002; do
	if fail_health="http://127.0.0.1:$port/healthz" deploy "$c"; then exit 1; fi
	[[ ! -s removals && $(cat .deployed-tag) == "$a" && $(cat .previous-tag) == "$b" ]]
done
if fail_ps=yes deploy "$c"; then exit 1; fi
[[ ! -s removals && $(cat .deployed-tag) == "$a" && $(cat .previous-tag) == "$b" ]]
missing=yes deploy "$c"
[[ ! -s removals && $(cat .deployed-tag) == "$c" ]]
grep -q '::warning::' log
fail_remove=yes deploy "$b"
grep -q '::warning::' log
[[ $(cat .deployed-tag) == "$b" && $(cat .previous-tag) == "$c" ]]

# Обновление с изменяемого latest и последующий откат на локальную копию.
echo latest > .deployed-tag
echo "$old" > latest-id
deploy latest
[[ $(cat running) == "local-$new" && $(cat .previous-tag) == "local-$old" ]]
[[ $(cat pinned) == "$repo:local-$old"$'\n'"$repo:local-$new" ]]
deploy "local-$old"
[[ $(cat running) == "local-$old" && $(cat .previous-tag) == "local-$new" ]]
grep -q 'pull --policy missing' pulls
[[ ! -e unexpected ]]
echo "deploy.sh OK"

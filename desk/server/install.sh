#!/bin/sh
# Hélène на сервере — поставить или обновить ОДНОЙ командой.
#
#   sh Helene/server/install.sh                      поставить Hélène или обновить ту, что стоит
#   sh Helene/server/install.sh агент-с-ПК.zip       …и перенести агента с ПК (архив «Экспорт агента»)
#
# Запускать из распакованной поставки (папка Helene), от root: Docker с compose,
# flock и Python 3 (проверка квитанций переноса и обновления).
# Повторный запуск ничего не ломает: поднимет, что лежит, и скажет, что стоит.
#
# Что делает сама:
#   * стоит Hélène — находит её по контейнеру агента, поднимает рядом исполнителя обновлений и
#     просит его обновить до этой версии. Исполнитель делает копию, переносит правки агента в
#     его собственном коде (и те, что жили внутри старого контейнера), запускает новую версию,
#     проверяет её, а не заработает — возвращает прежнюю сам. Память агента не трогается;
#   * не стоит — кладёт Hélène в /opt/helene (или в HELENE_DIR), разворачивает агента из архива,
#     если он дан, запускает и поднимает исполнителя;
#   * закрывает папку установки от других пользователей сервера (chmod 700).
#
# Имя сайта, по которому окно ходит к серверу (если оно есть), — один раз, переменной:
#   HELENE_HOSTS=helene.example.com sh Helene/server/install.sh
# Оно запоминается в server/.env установки.
set -eu
umask 077

say() { printf '%s\n' "$*"; }
die() { printf '\n✗ %s\n' "$*" >&2; exit 1; }

# Команда молча; упала — показать её вывод (сборка и compose сыплют прогрессом в stderr).
quiet() {
  log=$(mktemp)
  if "$@" >"$log" 2>&1; then rm -f "$log"; return 0; fi
  cp "$log" "$INSTALL/.install-last.log"
  tail -30 "$log" >&2; rm -f "$log"; return 1
}

# Версия a новее b? (1.10.0 > 1.9.9)
newer() {
  awk -v a="$1" -v b="$2" 'BEGIN { split(a, x, "."); split(b, y, ".");
    for (i = 1; i <= 3; i++) { if (x[i] + 0 > y[i] + 0) exit 0; if (x[i] + 0 < y[i] + 0) exit 1 }
    exit 1 }'
}

passport_version() {
  sed -n 's/^ *"version": *"\([0-9][0-9.]*\)".*/\1/p' "$1/helene-build.json" 2>/dev/null | head -1
}

REL=$(cd "$(dirname "$0")/.." && pwd)
[ -f "$REL/helene-build.json" ] || die "запускай из распакованной поставки: sh Helene/server/install.sh"
VERSION=$(passport_version "$REL")
[ -n "$VERSION" ] || die "не понял, какая это версия (в поставке нет helene-build.json)"

command -v docker >/dev/null 2>&1 || die "на сервере нет Docker. Поставь его (https://docs.docker.com/engine/install/) и запусти команду снова."
docker compose version >/dev/null 2>&1 || die "у Docker нет compose — он ставится вместе с Docker (пакет docker-compose-plugin)."
docker info >/dev/null 2>&1 || die "Docker не отвечает этому пользователю — запусти от root: sudo sh $0"

ARCHIVE=""
if [ $# -gt 0 ]; then
  [ -f "$1" ] || die "архива агента нет: $1"
  ARCHIVE=$(cd "$(dirname "$1")" && printf '%s/%s' "$(pwd)" "$(basename "$1")")
fi

if [ -n "${HELENE_DIR:-}" ] && [ -f "$HELENE_DIR/server/.env" ]; then
  saved="$HELENE_DIR/server/.env"
  HELENE_PROJECT=${HELENE_PROJECT:-$(sed -n 's/^HELENE_PROJECT=\([a-z0-9][a-z0-9_-]*\)$/\1/p' "$saved" | tail -1)}
  HELENE_CONTAINER=${HELENE_CONTAINER:-$(sed -n 's/^HELENE_CONTAINER=\([a-zA-Z0-9][a-zA-Z0-9_.-]*\)$/\1/p' "$saved" | tail -1)}
fi
CONTAINER=${HELENE_CONTAINER:-${HELENE_PROJECT:-helene}}
PROJECT=${HELENE_PROJECT:-${HELENE_CONTAINER:-helene}}
INSTALL=${HELENE_DIR:-}
if docker inspect "$CONTAINER" >/dev/null 2>&1; then
  WD=$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project.working_dir"}}' "$CONTAINER")
  [ -n "$WD" ] || die "контейнер $CONTAINER поднят не через docker compose — такой я не трогаю."
  [ -z "$INSTALL" ] || [ "$INSTALL" = "$(dirname "$WD")" ] || die "контейнер $CONTAINER — из $(dirname "$WD"), а HELENE_DIR=$INSTALL"
  INSTALL=$(dirname "$WD")
  actual=$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project"}}' "$CONTAINER")
  [ -z "${HELENE_PROJECT:-}" ] || [ "$actual" = "$PROJECT" ] || die "контейнер принадлежит другому проекту compose"
  PROJECT=$actual
fi
INSTALL=${INSTALL:-/opt/helene}
UPDATER_CONTAINER="$CONTAINER-updater"
export HELENE_DIR="$INSTALL" HELENE_CONTAINER="$CONTAINER" HELENE_PROJECT="$PROJECT"
# Serialize all installers for this exact directory, including recovery.
case "$INSTALL" in /*) ;; *) die "HELENE_DIR must be absolute";; esac
[ ! -L "$INSTALL" ] || die "linked installation refused"
mkdir -p "$INSTALL"
[ "$(cd "$INSTALL" && pwd -P)" = "$INSTALL" ] || die "installation path is not canonical"
command -v flock >/dev/null 2>&1 || die "flock (util-linux) is required"
[ ! -L "$INSTALL/.install.lock" ] || die "linked installation lock refused"
exec 9>>"$INSTALL/.install.lock"
flock -n 9 || die "another installer owns this installation"
[ ! -e "$INSTALL/.window-transfer-stopped" ] && [ ! -L "$INSTALL/.window-transfer-stopped" ] \
  || die "перенос остановлен владельцем для возврата; автоматический запуск запрещён"
if [ -e "$INSTALL/.updater/state.json" ] || [ -L "$INSTALL/.updater/state.json" ]; then
  python3 -I -c 'import json,sys
journal = json.load(open(sys.argv[1]))
state = journal.get("state")
# After rollback the stopped container may still use the NEW image with OLD mounted code.
if state == "failed" and (journal.get("stopped") or journal.get("phase") == "rollback" or "rollback" in journal):
    sys.exit("Откат не проверен. Не запускай контейнер вручную: нужна проверка на сервере (README-СЕРВЕР, §3.2).")
sys.exit(state not in ("awaiting", "refused", "declined", "expired", "superseded", "done", "rolled_back", "failed"))' "$INSTALL/.updater/state.json" \
    || die "не подтверждено завершение предыдущего обновления — дождись восстановления исполнителем"
fi

# Compose also selects existing containers by PROJECT, even when their names differ.
check_project() {
  members=$(docker container ls -a --filter "label=com.docker.compose.project=$1" --format '{{.Names}}')
  [ -z "$members" ] && return 0
  [ "$members" = "$2" ] && [ "$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project.working_dir"}}' "$2")" = "$3" ] \
    || die "проект compose $1 занят другой установкой"
}
check_project "$PROJECT" "$CONTAINER" "$INSTALL/server"
check_project "$PROJECT-updater" "$UPDATER_CONTAINER" "$INSTALL/server/updater"
worker=$(docker container ls -a --filter "name=^/$CONTAINER-transfer$" --format '{{.ID}}')
[ -z "$worker" ] || die "предыдущая подготовка ещё выполняется — повтори позже"

marker="$INSTALL/.transfer-import.sha256"
job="$INSTALL/.transfer-import"
intent="$job/intention.sha256"
prepared="$job/prepared.sha256"
claim="$INSTALL/.window-transfer.json"
[ ! -L "$job" ] && [ ! -L "$marker" ] && [ ! -L "$claim" ] || die "linked transfer receipt refused"
if [ -e "$prepared" ]; then
  [ -s "$marker" ] && cmp -s "$marker" "$prepared" || die "нет подтверждения импорта — запуск отменён"
fi
if [ -n "$ARCHIVE" ]; then
  sum=$(sha256sum < "$ARCHIVE")
  sum=${sum%% *}
  for receipt in "$marker" "$intent" "$prepared"; do
    [ ! -e "$receipt" ] || [ "$(cat "$receipt")" = "$sum" ] || die "эта установка уже перенесена из другого архива"
  done
  if [ -e "$claim" ] || [ -n "${HELENE_TRANSFER_ID:-}${HELENE_ARCHIVE_SHA:-}" ]; then
    python3 -I -c 'import json,os,sys
claim = json.load(open(sys.argv[1]))
sys.exit(not (claim["id"] == os.environ["HELENE_TRANSFER_ID"] and
              claim["archive_sha"] == os.environ["HELENE_ARCHIVE_SHA"] == sys.argv[2]))' "$claim" "$sum" \
      || die "архив или квитанция не совпадает с этим переносом"
  fi
elif [ -n "${HELENE_TRANSFER_ID:-}${HELENE_ARCHIVE_SHA:-}" ] ||
     { [ ! -f "$marker" ] && [ -e "$job" ]; } ||
     { [ -e "$intent" ] && [ ! -f "$prepared" ]; }; then
  die "перенос ещё не завершён — продолжи его с тем же архивом"
elif [ -e "$claim" ] && [ ! -f "$marker" ]; then
  # Older established transfers predate the journal. Allow an update only,
  # never infer a successful import from a fresh reservation of the directory.
  [ -s "$INSTALL/data/.serverboot/desk-token" ] && [ -s "$INSTALL/helene.json" ] &&
    python3 -I -c 'import json,sys
claim = json.load(open(sys.argv[1]))
sys.exit(not (claim["id"] and claim["archive_sha"] and "program_sha" not in claim))' "$claim" \
    || die "перенос ещё не завершён — продолжи его с тем же архивом"
fi
say "Hélène $VERSION → $INSTALL"

remember_host() {
  # Имя сайта для окна — в server/.env установки: compose читает его сам при каждом подъёме.
  [ -n "${HELENE_HOSTS:-}" ] || return 0
  env_file="$INSTALL/server/.env"
  touch "$env_file"
  grep -v '^HELENE_HOSTS=\|^HELENE_PUBLIC_URL=' "$env_file" > "$env_file.tmp" || true
  printf 'HELENE_HOSTS=%s\nHELENE_PUBLIC_URL=%s\n' "$HELENE_HOSTS" \
    "${HELENE_PUBLIC_URL:-https://${HELENE_HOSTS%%,*}}" >> "$env_file.tmp"
  mv "$env_file.tmp" "$env_file"
}

remember_install() {
  env_file="$INSTALL/server/.env"
  touch "$env_file"
  grep -v '^HELENE_PROJECT=\|^HELENE_CONTAINER=\|^HELENE_DIR=' "$env_file" > "$env_file.tmp" || true
  printf 'HELENE_PROJECT=%s\nHELENE_CONTAINER=%s\nHELENE_DIR=%s\n' "$PROJECT" "$CONTAINER" "$INSTALL" >> "$env_file.tmp"
  for key in HELENE_PORT HELENE_MODELS HELENE_XTTS_RUNTIME HELENE_STT_THREADS HELENE_STT_KEEP_LOADED; do
    value=$(printenv "$key" || true)
    [ -n "$value" ] || continue
    grep -v "^$key=" "$env_file.tmp" > "$env_file.next" || true
    mv "$env_file.next" "$env_file.tmp"
    printf '%s=%s\n' "$key" "$value" >> "$env_file.tmp"
  done
  mv "$env_file.tmp" "$env_file"
}

up_agent() {
  say "· запускаю агента (первый раз сборка — несколько минут)"
  (cd "$INSTALL" && quiet docker compose -p "$PROJECT" -f server/docker-compose.yml up -d --build) \
    || die "агент не запустился — вывод выше"
}

up_updater() {
  say "· поднимаю исполнитель обновлений"
  (cd "$INSTALL" && quiet docker compose -p "$PROJECT-updater" --env-file server/.env -f server/updater/docker-compose.yml up -d --build "$@") \
    || die "исполнитель обновлений не запустился — вывод выше"
  tries=0
  until docker exec "$UPDATER_CONTAINER" python3 "$INSTALL/server/updater/updater.py" status >/dev/null 2>&1; do
    tries=$((tries + 1))
    if [ "$tries" -ge 30 ]; then
      why=$(docker exec "$UPDATER_CONTAINER" python3 "$INSTALL/server/updater/updater.py" status 2>&1 || true)
      die "исполнитель обновлений не готов: $why"
    fi
    sleep 2
  done
}

lock_folder() {
  # Папки установки смонтированы в контейнер на запись (надзор там — root, агент с 1.2.5 —
  # свой пользователь): файл с битом setuid оттуда на хосте тоже setuid. Закрытая папка
  # установки не пускает к нему других пользователей хоста.
  chmod 700 "$INSTALL"
}

window_key() {
  tries=0
  while [ "$tries" -lt 30 ]; do
    if [ -s "$INSTALL/data/.serverboot/desk-token" ]; then
      say ""
      say "Канал готов. Ключ окна хранится приватно: $INSTALL/data/.serverboot/desk-token"
      return 0
    fi
    tries=$((tries + 1)); sleep 2
  done
}

publish_sum() {
  tmp=$(mktemp "$job/.receipt.XXXXXX")
  printf '%s\n' "$sum" > "$tmp"
  sync "$tmp"
  mv "$tmp" "$1"
  sync "$job" "$INSTALL"
}

# Only before the import journal exists. No pipe here: a failed read halfway
# through the kit must prevent publishing an incomplete installation.
copy_kit() {
  if [ "$REL" != "$INSTALL" ]; then
    case "$INSTALL/" in "$REL/"*) die "распакуй поставку отдельно от папки установки";; esac
    for entry in "$REL"/* "$REL"/.[!.]* "$REL"/..?*; do
      [ -e "$entry" ] || continue
      case ${entry##*/} in runtime|*.exe|data|helene.json|.updater|.install.lock|.transfer-*|.window-*) continue;; esac
      (umask 022; cp -R "$entry" "$INSTALL/")
    done
  fi
  if [ ! -f "$INSTALL/helene.json" ]; then
    cp "$INSTALL/server/helene.server.json" "$INSTALL/.config.tmp"
    mv "$INSTALL/.config.tmp" "$INSTALL/helene.json"
  fi
  mkdir -p "$INSTALL/data" "$INSTALL/server/models"
  remember_host
  remember_install
}

prepare_archive() {
  # A retry can find app/, tree/, data/ or helene.json temporarily absent.
  # Build and read the importer from the retained *source* kit, not the target.
  (cd "$REL" && quiet docker compose -p "$PROJECT" -f server/docker-compose.yml build) \
    || die "сборка не удалась — агент ещё не запущен"
  say "· проверяю или восстанавливаю импорт агента"
  quiet docker run --rm --name "$CONTAINER-transfer" --network none \
    -v "$INSTALL:/opt/helene" -v "$ARCHIVE:/carry.zip:ro" -v "$REL:/bootstrap:ro" -w /bootstrap \
    -e "HELENE_ARCHIVE_SHA=$sum" -e PYTHONPATH=/bootstrap/app/localharness:/bootstrap/app \
    --entrypoint python "$PROJECT-helene" server/import_agent.py --root /opt/helene --archive /carry.zip \
    || die "импорт не завершён — архив и прежние файлы сохранены; повтори перенос"
  [ -f "$marker" ] && [ "$(cat "$marker")" = "$sum" ] || die "импорт не оставил квитанцию этого архива"
  say "· готовлю подключения, слух и голос агента"
  connect_args=""
  [ "${HELENE_AUTOMATIC_CONNECTION:-}" != "1" ] || connect_args="--connect"
  quiet docker run --rm --name "$CONTAINER-transfer" --init -v "$INSTALL:/opt/helene" \
    -v "$INSTALL/component-store:/opt/helene/.local/share/helene/component-store-v1" \
    -e XDG_DATA_HOME=/opt/helene/.local/share -e HELENE_COMPONENT_PROGRAM=/opt/helene \
    -e HELENE_SUPERVISOR=serverboot -w /opt/helene \
    --entrypoint python "$PROJECT-helene" app/localharness/server_prepare.py --config /opt/helene/helene.json $connect_args \
    || die "подключения или компоненты не подготовлены — агент ещё не запущен; данные сохранены, повтори перенос"
  sync -f "$INSTALL"
  publish_sum "$prepared"
}

if docker inspect "$CONTAINER" >/dev/null 2>&1; then
  [ -z "$ARCHIVE" ] || [ -f "$marker" ] || die "существующий агент без квитанции импорта — повторный импорт запрещён"
  [ ! -f "$intent" ] || [ -f "$prepared" ] || die "подготовка переноса ещё не завершена"
  [ -d "$INSTALL/data" ] && [ -f "$INSTALL/helene.json" ] || die "не вижу данные существующей установки — запуск отменён"
  # A failed compose up may already have created a container without starting it.
  status=$(docker inspect -f '{{.State.Status}}' "$CONTAINER")
  case "$status" in created|exited) quiet docker start "$CONTAINER" || die "контейнер не запустился";; esac
else
  if [ -n "$ARCHIVE" ] && [ ! -f "$prepared" ] &&
     { [ ! -f "$marker" ] || [ -f "$intent" ] || [ ! -d "$INSTALL/data/.serverboot" ]; }; then
    if [ ! -f "$intent" ] && [ ! -f "$job/state.json" ] && [ ! -f "$marker" ]; then
      other=$(find "$INSTALL" -mindepth 1 -maxdepth 1 ! -name .install.lock ! -name .window-transfer.json ! -name .transfer-import -print -quit)
      [ -z "$other" ] || die "установка уже существует — переноси архив в отдельную пустую папку"
    fi
    lock_folder
    if [ ! -f "$intent" ]; then
      mkdir -p "$job"
      publish_sum "$intent"
    fi
    if [ ! -e "$job/state.json" ] && [ ! -e "$marker" ]; then
      copy_kit
      sync -f "$INSTALL"
    fi
    prepare_archive
  elif [ -f "$marker" ] || [ -d "$INSTALL/data" ]; then
    # No container does not imply a fresh installation. Never unpack over it.
    [ -f "$INSTALL/server/docker-compose.yml" ] && [ -d "$INSTALL/data" ] && [ -f "$INSTALL/helene.json" ] \
      || die "существующая установка неполна — данные оставлены на месте"
    remember_install
  else
    [ ! -e "$INSTALL/helene.json" ] || [ -f "$INSTALL/.window-install.json" ] || die "не вижу данные существующей установки — запуск отменён"
    say "· ставлю Hélène $VERSION в $INSTALL"
    lock_folder
    copy_kit
  fi
  up_agent
  window_key
fi
INSTALLED=$(passport_version "$INSTALL")
recreate=""
if [ "$REL" != "$INSTALL" ] && { [ ! -f "$INSTALL/server/updater/updater.py" ] \
    || { [ -n "$INSTALLED" ] && newer "$VERSION" "$INSTALLED"; }; }; then
  # Исполнителя нет (Hélène до 1.1.1) или он старше этой поставки — сначала он сам.
  mkdir -p "$INSTALL/server/updater"
  cp -R "$REL/server/updater/." "$INSTALL/server/updater/"
  recreate=--force-recreate
fi
remember_install
up_updater $recreate
lock_folder

if [ -n "$INSTALLED" ] && ! newer "$VERSION" "$INSTALLED"; then
  if [ "$VERSION" = "$INSTALLED" ]; then
    say ""
    say "Hélène $INSTALLED уже стоит и работает. Исполнитель обновлений поднят — дальше обновления"
    say "кнопкой «Обновить» в окне (Система → Обновление) или просто скажи агенту «обновись»."
  else
    say ""
    say "Стоит Hélène $INSTALLED — она новее этой поставки ($VERSION). Ставить старую не буду."
  fi
  exit 0
fi

say "· обновляю ${INSTALLED:-?} → $VERSION (агент пропадёт на несколько минут)"
ID=$(docker exec "$UPDATER_CONTAINER" python3 "$INSTALL/server/updater/updater.py" plan "$VERSION") \
  || die "исполнитель не взял обновление: $ID"
# The daemon owns the same installation lock while applying the plan.
flock -u 9
docker exec "$UPDATER_CONTAINER" python3 "$INSTALL/server/updater/updater.py" watch "$ID" || exit 1
say ""
say "Дальше обновления — кнопкой «Обновить» в окне (Система → Обновление) или просто скажи"
say "агенту «обновись». Эта команда больше не нужна."

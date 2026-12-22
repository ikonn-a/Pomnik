#!/bin/sh
set -eu
umask 077
cd "$(dirname "$0")/.."
state=${POMNIK_HOME:-"$HOME/.pomnik"}
user="$(id -u):$(id -g)"
usage() {
    echo 'Укажите prepare, init, check или start. Подробности в docs/run.md.' >&2
    exit 2
}
case "${1:-}" in
    prepare)
        mkdir -p "$state/keys" "$state/queue"
        case "$(cd "$state" && pwd -P)/" in
            "$(pwd -P)/"*) echo 'Выберите POMNIK_HOME вне репозитория.' >&2; exit 1 ;;
        esac
        if test -e "$state/keys/queue.key" || test -e "$state/queue/jobs.db"; then
            echo "Уже настроено. Используйте check, старые файлы оставлены без изменений." >&2
            exit 1
        fi
        docker build --target demo -t pomnik-setup:local .
        exec docker run --rm -it --read-only --log-driver=none --cap-drop=ALL --user "$user" \
            --mount "type=bind,src=$state/keys,dst=/setup" pomnik-setup:local --configure
        ;;
    init|check|start) ;;
    *) usage ;;
esac
owner=$(cat "$state/keys/owner.id")
docker build --target bot -t pomnik-bot:local .
run_bot() {
    docker run --read-only --cap-drop=ALL --user "$user" --security-opt=no-new-privileges \
        --mount "type=bind,src=$state/keys,dst=/run/keys,readonly" \
        --mount "type=bind,src=$state/queue,dst=/queue" \
        -e "POMNIK_OWNER_ID=$owner" -e POMNIK_QUEUE_FILE=/queue/jobs.db \
        -e POMNIK_QUEUE_KEY_FILE=/run/keys/queue.key -e POMNIK_BOT_TOKEN_FILE=/run/keys/bot.token \
        -e POMNIK_TLS_CERT_FILE=/run/keys/fullchain.pem -e POMNIK_TLS_KEY_FILE=/run/keys/privkey.pem \
        "$@"
}
case "$1" in
    init) run_bot --rm --network=none pomnik-bot:local --init-queue ;;
    check) run_bot --rm --network=none pomnik-bot:local --check-queue ;;
    start)
        : "${POMNIK_ORIGIN:?Укажите публичный HTTPS-адрес без завершающего слеша}"
        test -f "$state/keys/fullchain.pem" && test -f "$state/keys/privkey.pem" || {
            echo "Нужны fullchain.pem и privkey.pem в каталоге keys." >&2
            exit 1
        }
        run_bot -d --name pomnik --restart=on-failure:3 --stop-timeout=30 -p 443:8443 \
            -e "POMNIK_ORIGIN=$POMNIK_ORIGIN" -e "POMNIK_ANDROID_VERIFIED=${POMNIK_ANDROID_VERIFIED:-0}" \
            pomnik-bot:local
        ;;
esac

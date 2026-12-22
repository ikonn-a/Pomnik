#!/bin/sh
# Only run this script interactively for a dedicated test bot.
set -eu
cd "$(dirname "$0")/.."
if ! test -t 0; then
    echo "Запустите из интерактивного терминала. Токен через аргументы не принимается." >&2
    exit 1
fi
printf '%s\n' "Временная проба Помника. Нужен отдельный бот, созданный через @BotFather." \
  "HTTPS проходит через Cloudflare Quick Tunnel. Используйте только учебные данные." \
  "Токен вводится в этом терминале по приглашению после сборки и запуска туннеля." \
  "При остановке очередь исчезнет, а следующий запуск получит новый адрес."
docker build --target demo -t pomnik-demo:local .
echo "Подключаю временный туннель. Это может занять до минуты…"
tunnel=$(docker run --rm -d --cap-drop=ALL --read-only --tmpfs /tmp:rw,noexec,nosuid,size=32m cloudflare/cloudflared:latest \
  tunnel --no-autoupdate --url http://127.0.0.1:8080)
cleanup() {
    docker stop --time 2 "$tunnel" >/dev/null 2>&1 || true
}
trap cleanup EXIT
trap 'exit 130' INT TERM
i=0
origin=
while test "$i" -lt 60; do
    origin=$(docker logs "$tunnel" 2>&1 | grep -Eo 'https://[a-z0-9-]+\.trycloudflare\.com' | head -n 1)
    if test -n "$origin"; then break; fi
    if ! docker inspect "$tunnel" >/dev/null 2>&1; then break; fi
    i=$((i + 1))
    sleep 1
done
if test -z "$origin"; then
    echo "Cloudflare не предоставил адрес. Проверьте доступ к сети и запустите ещё раз." >&2
    exit 1
fi
docker run --rm -it --init --read-only --cap-drop=ALL --log-driver=none \
  --network="container:$tunnel" --tmpfs /tmp:rw,noexec,nosuid,size=64m \
  --env "POMNIK_ORIGIN=$origin" pomnik-demo:local

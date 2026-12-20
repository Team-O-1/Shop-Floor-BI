#!/bin/sh
set -eu

cd "$(dirname "$0")/.."

if ! docker info >/dev/null 2>&1; then
    docker desktop start
fi

docker compose up -d --build --wait --wait-timeout 60 app
printf 'Локальный сайт работает на http://localhost:%s\n' "${SHOPFLOOR_LOCAL_PORT:-8000}"

if docker compose up -d --no-deps --wait --wait-timeout 45 xtunnel; then
    docker compose logs --no-color --tail 40 xtunnel | awk '
        match($0, /https:\/\/[[:alnum:].-]+\.tunnel[[:digit:]]+\.com/) {
            address = substr($0, RSTART, RLENGTH)
        }
        END { if (address != "") print "Публичный адрес " address }
    '
else
    printf '%s\n' 'xTunnel пока не подключился. Локальный сайт доступен, агент продолжает подключение.' >&2
    printf '%s\n' 'Состояние туннеля можно проверить командой docker compose ps xtunnel.' >&2
fi

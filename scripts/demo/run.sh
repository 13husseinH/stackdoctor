#!/bin/sh
# Makes the failure in the README's picture and saves the real output of `stackdoctor why`
# in output.txt. Needs Docker, the internet and about two minutes. Removes its containers,
# network and volume at the end.
set -eu
cd "$(dirname "$0")"
trap 'docker compose down --volumes' EXIT
POSTGRES_VERSION=16 docker compose up -d --build --wait   # everything works
docker compose exec -T web wget -qO- http://127.0.0.1/
docker compose down                                       # the volume stays
docker compose up -d || true                              # PostgreSQL 17 on the volume of 16
sleep 30
docker compose ps --all
${STACKDOCTOR:-stackdoctor} why | tee output.txt

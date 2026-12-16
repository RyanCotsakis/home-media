#!/usr/bin/env bash
set -euo pipefail

cd -- "$(dirname -- "${BASH_SOURCE[0]}")"

if (( $# > 1 )) || [[ $# -eq 1 && $1 != --stop ]]; then
    printf 'Usage: %s [--stop]\n' "$0" >&2
    exit 2
fi

if [[ ! -f .env ]]; then
    printf 'Missing %s/.env. Configure it using the README.\n' "$PWD" >&2
    exit 1
fi

compose=(docker compose --env-file .env -f docker-compose.yml --profile media)
if [[ ${1:-} == --stop ]]; then
    "${compose[@]}" down
    nordvpn set meshnet off
    exit 0
fi

nordvpn set meshnet on
"${compose[@]}" up -d --build

address="$("${compose[@]}" port jellyfin 8096)"
case "$address" in
    0.0.0.0:*) address="127.0.0.1:${address##*:}" ;;
    '[::]:'*) address="[::1]:${address##*:}" ;;
esac
jellyfin_url="http://$address"
printf 'Waiting for Jellyfin at %s\n' "$jellyfin_url"

deadline=$((SECONDS + 120))
until curl --fail --silent --noproxy '*' --max-time 3 --output /dev/null "$jellyfin_url/health"; do
    if (( SECONDS >= deadline )); then
        printf 'Jellyfin did not respond at %s within 120 seconds. Check its Compose logs.\n' "$jellyfin_url" >&2
        exit 1
    fi
    sleep 2
done

printf 'Jellyfin is ready at %s\n' "$jellyfin_url"
if ! command -v xdg-open >/dev/null || ! xdg-open "$jellyfin_url"; then
    printf 'Open %s in your browser.\n' "$jellyfin_url"
fi

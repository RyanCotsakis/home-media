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

if ! timeout 5s docker info >/dev/null 2>&1; then
    context="$(docker context show)"
    if [[ "$context" == default && -z ${DOCKER_CONTEXT:-} && -z ${DOCKER_HOST:-} &&
        "$(systemctl show --property=LoadState --value docker.service)" == not-found &&
        "$(systemctl --user show --property=LoadState --value docker-desktop.service)" == loaded ]]; then
        # Docker Desktop can restore the default context when it quits.
        context=desktop-linux
        export DOCKER_CONTEXT="$context"
    fi

    case "$context:${DOCKER_HOST:-}" in
        desktop-linux:*)
            printf 'Starting Docker Desktop\n'
            systemctl --user start docker-desktop.service
            ;;
        default:|default:unix:///var/run/docker.sock|default:unix:///run/docker.sock)
            printf 'Starting Docker Engine\n'
            if (( EUID == 0 )); then
                systemctl start docker.service
            else
                sudo systemctl start docker.service
            fi
            ;;
        *)
            printf 'Docker Engine is unreachable in context %s.\n' "$context" >&2
            exit 1
            ;;
    esac

    deadline=$((SECONDS + 120))
    until timeout 5s docker info >/dev/null 2>&1; do
        if (( SECONDS >= deadline )); then
            printf 'Docker Engine did not become reachable in context %s within 120 seconds.\n' "$context" >&2
            exit 1
        fi
        sleep 2
    done
fi

if meshnet_output="$(nordvpn set meshnet on 2>&1)"; then
    printf '%s\n' "$meshnet_output"
else
    meshnet_status=$?
    printf '%s\n' "$meshnet_output" >&2
    if [[ "$meshnet_output" != *'Meshnet is already enabled.'* ]]; then
        exit "$meshnet_status"
    fi
fi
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

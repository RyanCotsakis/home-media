# Home Media Infrastructure

## Purpose and topology

The production target is Ubuntu Server with Docker Engine. The server joins
NordVPN Meshnet; household iPhones also join Meshnet and use the server's
Meshnet hostname in the Jellyfin iOS app. There is no router port-forward.

```text
Telegram (long polling) -> worker/API -> SQLite
                                  |
                                  v
                         Radarr / Sonarr <- Prowlarr
                                  |
                 qBittorrent (host VPN route by default)
                                  |
                       /data/library -> Jellyfin -> Meshnet iPhones
```

The API receives only authenticated internal automation events. The worker is
the boundary for Telegram polling, delivery, retries, and slow integrations.
The LLM is a replaceable conversational provider, not an infrastructure
administrator. It may use Gemini Google Search grounding for current media information and
may propose a title, but application code alone resolves that proposal and
creates a pending request. It has no credentials or direct path to automation,
download, or infrastructure services. A bounded Telegram transcript is stored
in SQLite per chat for follow-up questions.

## Service boundaries

| Service | Responsibility | Network exposure |
| --- | --- | --- |
| API and worker | authorization, request state, tool validation, notifications | internal Docker networks only |
| SQLite | request state, chat history, and pending notifications | shared local file |
| Prowlarr | indexer configuration for automation services | loopback-only management port |
| Radarr / Sonarr | movie/TV lookup, monitored request, import, webhook | loopback-only management port |
| qBittorrent | download client using the host VPN route by default | loopback-only management port |
| Gluetun (optional) | dedicated fail-closed downloader VPN | qBittorrent UI loopback-only through Gluetun |
| Jellyfin | library scan and iPhone playback | port 8096; firewall admits Meshnet only |

The `media` bridge allows container-to-container traffic and outbound access.
Management ports bind to `127.0.0.1` for local access and SSH tunnels.
The API and worker share one local SQLite file and the deployment runs one
Telegram worker per bot.

## Request lifecycle

1. An allowlisted Telegram user sends a conversational message or `/movie Title` / `/tv Title`.
2. The LLM may answer directly or propose one normalized title; the application validates the user and resolves it through the
   automation boundary, and stores `pending_confirmation` with an opaque token.
3. The Telegram adapter presents the title/type/year and confirmation button.
   Only its original requester can confirm the token.
4. Confirmation submits to the configured Radarr/Sonarr adapter and becomes
   `submitted`; Prowlarr and qBittorrent remain behind that adapter. An
   authenticated grab webhook advances it to `downloading` and queues a
   one-time Telegram notification.
5. An authenticated import webhook marks it `imported`, queues a notification,
   triggers/awaits the Jellyfin scan in the live adapter, and then marks it
   `notified`. Notification delivery must be idempotent.

Read-only status questions use application-owned, requester-scoped queries and
bounded qBittorrent fields (name, state, percent, speed, ETA, and remaining
bytes). A deletion request is a separate owner-bound record and callback; the
LLM can propose the title/type but cannot call an Arr delete endpoint. Only an
explicit **Delete files** callback invokes Radarr/Sonarr with file removal.

## Data, secrets, and backups

- Set absolute `CONFIG_ROOT`, `APP_STATE_ROOT`, and `MEDIA_ROOT` in `.env`.
  Create the host directories before starting Compose. Both media subfolders
  belong on the same filesystem for hard-link imports.
- Copy `infra/docker/.env.example` to `.env`, use a long random webhook token,
  and keep credentials out of Git.
- Stop the API and worker before copying `APP_STATE_ROOT` for a cold backup.
  Back up `CONFIG_ROOT` and media according to your retention needs.

## Ubuntu production runbook

1. Install Docker Engine and Compose plugin; create the configured storage
   directories owned by the selected `PUID:PGID` user.
2. Install and log into NordVPN on the host, enable Meshnet, authorize the two
   iPhones, and record the server Meshnet hostname. NordVPN on the host is for
   remote access; Gluetun is separately responsible for downloader egress.
3. Create `infra/docker/.env` from the example. Set the storage paths, Telegram
   token and allowlist, and webhook token.
4. Start the complete production stack with `docker compose --env-file .env
   --profile media up -d --build` from `infra/docker`. Use `docker compose ps`
   and API `/healthz`/`/readyz` through an internal diagnostic command to verify
   health. The development override publishes the API on loopback.
5. Use an SSH tunnel over Meshnet for each service's first-run setup, place the
   three Arr API keys and qBittorrent credentials in `.env`, then run
   `python3 configure_services.py --apply` from `infra/docker`. This configures
   the shared `/data` roots, qBittorrent save paths, Prowlarr applications,
   download clients, and native Arr webhooks with `X-Automation-Token`. It is idempotent and
   safe to re-run after a credential or connection change. Add only indexers
   and download sources you are authorized to use; the setup tool deliberately
   does not select them.

6. Create individual Jellyfin accounts and libraries rooted at `/media`. Add
   the Meshnet hostname and port 8096 to each iPhone's Jellyfin app. Set
   `JELLYFIN_API_KEY` for library counts and immediate refreshes after imports.

### Compact movie and TV downloads

New movie and TV requests use the `HD-720p` quality profile by default
(`RADARR_QUALITY_PROFILE` and `SONARR_QUALITY_PROFILE`). The configurator
ranks 720p above ordinary 1080p, then reputable SDTV/DVD/480p/576p fallbacks.
Raw-HD, remux, disc, and 4K qualities remain disabled. Do not rename it unless
the matching environment setting is updated too.

In Radarr, set the maximum sizes for the allowed 720p quality definitions to
about **10 MB/minute** (with a 2 MB/minute minimum). For a two-hour film this
tops out at roughly 1.2 GB, keeping the usual target around 1 GB while leaving
room for slightly longer films. In Sonarr, use a 2--8 MB/minute range for the
allowed 720p definitions; this keeps ordinary episodes compact.

`TORRENT_MINIMUM_SEEDERS=10` is applied to Prowlarr and every synced torrent
indexer in Radarr and Sonarr. This is a hard eligibility threshold: a 720p
release with fewer seeders is rejected, allowing a well-seeded 1080p or SD
fallback to be selected. Lower it temporarily only when an older or rare title
has no acceptable result, then re-run the configurator.

### Firewall and monitoring

Allow SSH and Jellyfin only on the NordVPN Meshnet interface; do not open port
8096 on the WAN interface. Docker's published-port rules can bypass ordinary
UFW rules, so enforce this in the `DOCKER-USER` chain or with a host firewall
rule evaluated before Docker forwarding. Test from a non-Meshnet network.

Monitor `docker compose ps`, container restart counts, disk capacity/inodes,
Gluetun health and logs if enabled, Radarr/Sonarr import failures,
worker delivery errors, and SQLite backups. Alert before library storage is full; a full filesystem can
corrupt imports and prevent notifications.

## Architecture decisions

- **Telegram long polling:** avoids a public inbound webhook endpoint and fits
  a small household bot.
- **Jellyfin:** self-hosted, Docker-friendly streaming with iPhone clients.
- **Gemini:** handles conversational requests while the app owns confirmations
  and automation credentials.
- **Meshnet, not public exposure:** encrypted peer connectivity replaces router
  port forwarding; device authorization remains explicit in NordVPN.
- **Host VPN by default:** qBittorrent uses the server's normal outbound route,
  intended for a host-level NordVPN connection. This keeps operation simple but
  does not provide Gluetun's independent kill switch. To opt into that stronger
  isolation, start with `-f docker-compose.yml -f docker-compose.vpn.yml` and
  the `vpn` profile; then qBittorrent shares Gluetun's network namespace and
  fails closed when its tunnel is unavailable.

### VPN modes

The normal deployment does not start Gluetun and needs no NordVPN WireGuard
key in `.env`:

```bash
docker compose --env-file .env --profile media up -d --build
```

It relies on NordVPN being connected on the host. Enable NordVPN's host kill
switch if you require traffic to stop when that host tunnel drops.

For the optional dedicated downloader tunnel, set `NORDVPN_PRIVATE_KEY` and
use:

```bash
docker compose --env-file .env -f docker-compose.yml -f docker-compose.vpn.yml \
  --profile media --profile vpn up -d --build
```

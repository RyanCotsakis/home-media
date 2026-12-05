## Home Media API

This service owns household authorization and the durable media-request workflow.
It is not a public internet API: Telegram is polled by the worker and media
automation webhooks travel only on the internal Docker network.

### Local development

From `apps/api`, with Python 3.14 and uv installed:

```bash
mkdir -p .pytest_cache/tmp
TMPDIR="$PWD/.pytest_cache/tmp" uv sync --locked --group dev --no-cache --no-python-downloads --no-install-project
.venv/bin/python -B -m pytest
```

Dependencies live in `.venv`. The suite creates a fresh SQLite database under
`.pytest_cache` for each run and cleans up the test database on exit. The
Docker build copies only the app and its package metadata.

For a local API run, create `.state` and start
`.venv/bin/python -m uvicorn app.main:app --reload`. The default database is
`.state/home_media.db`. Set `DATABASE_URL` to use a different SQLite file.

Set `GEMINI_API_KEY` for conversational requests. Enable
`GEMINI_GOOGLE_SEARCH_ENABLED` when the project has Google Search grounding
quota. Chat history is bounded and requests require Telegram confirmation.
`/movie Title` and `/tv Title` work without Gemini.

The request and webhook endpoints are:

- `POST /v1/telegram/updates` with `/movie Title` or `/tv Title`; only IDs in
  `TELEGRAM_ALLOWED_USER_IDS` can create a pending request.
- `POST /v1/requests/{id}/confirm` with the owner’s confirmation token; this
  is the only point at which the automation adapter may submit a request.
- `POST /v1/automation/events/arr` accepts native Radarr and Sonarr
  grab and completed-import webhooks authenticated with `X-Automation-Token`.
- `POST /v1/automation/events/imported` remains the small explicit event
  contract for custom integrations.

Run `infra/docker/configure_services.py --apply` after each media service's
first-run setup to configure download paths, connections, and webhooks.

Natural-language status requests can read owner-scoped request stages and
active qBittorrent progress, resolution, and size. `/status Title` and
`/downloads` provide the same core checks without an LLM. `/stop Title`
requires owner confirmation, unmonitors the item, removes the Arr queue entry,
stops/removes the qBittorrent item and partial data, and verifies both queues.
Natural-language requests to stop seeding use a distinct confirmation: they
remove only completed qBittorrent items and download-folder links, preserving
the imported Arr/Jellyfin library item. Outbound lifecycle notifications,
confirmation results, and failures are stored in the bounded transcript so
follow-ups can refer to the item the bot just mentioned.
Natural-language deletion (or `/delete movie|tv Title`) resolves an existing
Arr library item and always requires a separate owner-bound confirmation; the
same stop-and-verify boundary must succeed before library files are removed.

#!/usr/bin/env python3
"""Idempotently connect the media services after their first startup.

Run from ``infra/docker`` after copying and completing ``.env``. The script
never prints credentials. It configures the connections this repository owns;
it deliberately does not choose or create indexers for the operator.
"""

from __future__ import annotations

import argparse
from http.cookiejar import CookieJar
import json
from pathlib import Path, PurePosixPath
import sys
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPCookieProcessor, Request, build_opener, urlopen
import xml.etree.ElementTree as ET


def load_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw_line in path.read_text().splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip("'\"")
    return values


class Api:
    def __init__(self, base_url: str, api_key: str, version: str):
        self.base_url = f"{base_url.rstrip('/')}/api/{version}"
        self.api_key = api_key

    def request(self, method: str, path: str, body: dict | None = None) -> Any:
        data = json.dumps(body).encode() if body is not None else None
        request = Request(
            f"{self.base_url}/{path.lstrip('/')}",
            data=data,
            method=method,
            headers={"X-Api-Key": self.api_key, "Content-Type": "application/json"},
        )
        try:
            with urlopen(request, timeout=20) as response:
                content = response.read()
        except HTTPError as exc:
            # Arr validation responses can echo secret-valued fields. Report
            # only the endpoint and status.
            raise RuntimeError(f"{method} {path} failed with HTTP {exc.code}") from exc
        except URLError as exc:
            raise RuntimeError(f"Cannot reach {self.base_url}: {exc.reason}") from exc
        return json.loads(content) if content else {}

    def get(self, path: str) -> Any:
        return self.request("GET", path)

    def save(self, path: str, body: dict, existing_id: int | None = None) -> Any:
        if existing_id is None:
            return self.request("POST", path, body)
        return self.request("PUT", f"{path}/{existing_id}", body)


def require(env: dict[str, str], name: str) -> str:
    value = env.get(name, "")
    if not value or value.startswith("replace-"):
        raise RuntimeError(f"{name} must be set in .env")
    return value


def media_subdir(env: dict[str, str], name: str, default: str) -> PurePosixPath:
    value = env.get(name) or default
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts or str(path) != value or value == ".":
        raise RuntimeError(f"{name} must be a relative folder under MEDIA_ROOT")
    return path


def configure_download_path(env: dict[str, str], path: str, apply: bool) -> str:
    base = "http://127.0.0.1:8080"
    opener = build_opener(HTTPCookieProcessor(CookieJar()))

    def request(endpoint: str, fields: dict[str, str] | None = None) -> tuple[int, bytes]:
        data = urlencode(fields).encode() if fields is not None else None
        try:
            with opener.open(
                Request(f"{base}/api/v2/{endpoint}", data=data, headers={"Referer": base}),
                timeout=20,
            ) as response:
                return response.status, response.read()
        except HTTPError as exc:
            raise RuntimeError(f"qBittorrent {endpoint} failed with HTTP {exc.code}") from exc

    status, body = request("auth/login", {
        "username": require(env, "QBITTORRENT_USERNAME"),
        "password": require(env, "QBITTORRENT_PASSWORD"),
    })
    if status != 204 and body.strip() != b"Ok.":
        raise RuntimeError("qBittorrent rejected the Web UI credentials")

    _, body = request("torrents/categories")
    categories = json.loads(body)
    download_root = PurePosixPath(path)
    for category in ("movies", "tv"):
        save_path = categories.get(category, {}).get("savePath")
        if save_path:
            category_path = PurePosixPath(save_path)
            if ".." in category_path.parts or (
                category_path.is_absolute() and not category_path.is_relative_to(download_root)
            ):
                raise RuntimeError(f"Set the qBittorrent {category} category save path under {path}")

    _, body = request("app/preferences")
    preferences = json.loads(body)
    desired = {"save_path": path, "temp_path": f"{path}/incomplete"}
    updates = {
        name: value for name, value in desired.items()
        if str(preferences.get(name, "")).rstrip("/") != value
    }
    if updates and apply:
        request("app/setPreferences", {"json": json.dumps(updates)})
        _, body = request("app/preferences")
        configured = json.loads(body)
        if any(str(configured.get(name, "")).rstrip("/") != value for name, value in updates.items()):
            raise RuntimeError("qBittorrent did not save the configured download paths")
    elif updates:
        return f"configured download paths differ from {path}"
    return path


def set_field(resource: dict, name: str, value: Any) -> None:
    field = next((item for item in resource.get("fields", []) if item.get("name") == name), None)
    if field is None:
        raise RuntimeError(f"{resource.get('implementation')} has no {name!r} setting")
    field["value"] = value


def set_optional_field(resource: dict, name: str, value: Any) -> bool:
    field = next((item for item in resource.get("fields", []) if item.get("name") == name), None)
    if field is None:
        return False
    changed = field.get("value") != value
    field["value"] = value
    return changed


def configure_prowlarr_minimum_seeders(prowlarr: Api, minimum: int, apply: bool) -> str:
    changed = 0
    for resource in prowlarr.get("indexer"):
        if str(resource.get("protocol", "")).lower() != "torrent":
            continue
        if not set_optional_field(resource, "torrentBaseSettings.appMinimumSeeders", minimum):
            continue
        changed += 1
        if apply:
            prowlarr.save("indexer", resource, resource["id"])
    return f"{minimum} ({changed} updated)" if changed else str(minimum)


def configure_arr_minimum_seeders(api: Api, minimum: int, apply: bool) -> str:
    changed = 0
    for resource in api.get("indexer"):
        if str(resource.get("protocol", "")).lower() != "torrent":
            continue
        if not set_optional_field(resource, "minimumSeeders", minimum):
            continue
        changed += 1
        if apply:
            api.save("indexer", resource, resource["id"])
    return f"{minimum} ({changed} updated)" if changed else str(minimum)


def configure_prowlarr_application(
    service: str, env: dict[str, str], prowlarr: Api, apply: bool
) -> str:
    implementation = service.title()
    existing = next(
        (item for item in prowlarr.get("applications") if item.get("implementation") == implementation),
        None,
    )
    if existing and not apply:
        return "configured"
    schemas = prowlarr.get("applications/schema")
    resource = dict(existing or next(item for item in schemas if item.get("implementation") == implementation))
    resource["name"] = implementation
    resource["syncLevel"] = "fullSync"
    set_field(resource, "prowlarrUrl", "http://prowlarr:9696")
    ports = {"radarr": 7878, "sonarr": 8989}
    set_field(resource, "baseUrl", f"http://{service}:{ports[service]}")
    set_field(resource, "apiKey", require(env, f"{service.upper()}_API_KEY"))
    if apply:
        prowlarr.request("POST", "applications/test", resource)
        prowlarr.save("applications", resource, existing.get("id") if existing else None)
    return "updated" if existing else "created"


def configure_download_client(service: str, env: dict[str, str], api: Api, apply: bool) -> str:
    existing = next(
        (item for item in api.get("downloadclient") if item.get("implementation") == "QBittorrent"),
        None,
    )
    if existing and not apply:
        return "configured"
    schemas = api.get("downloadclient/schema")
    resource = dict(existing or next(item for item in schemas if item.get("implementation") == "QBittorrent"))
    resource.update({
        "name": "qBittorrent",
        "enable": True,
        "priority": 1,
        "removeCompletedDownloads": True,
        "removeFailedDownloads": True,
    })
    set_field(resource, "host", "qbittorrent")
    set_field(resource, "port", 8080)
    set_field(resource, "useSsl", False)
    set_field(resource, "username", require(env, "QBITTORRENT_USERNAME"))
    set_field(resource, "password", require(env, "QBITTORRENT_PASSWORD"))
    category_fields = {"radarr": "movieCategory", "sonarr": "tvCategory"}
    categories = {"radarr": "movies", "sonarr": "tv"}
    set_field(resource, category_fields[service], categories[service])
    if apply:
        api.request("POST", "downloadclient/test", resource)
        api.save("downloadclient", resource, existing.get("id") if existing else None)
    return "updated" if existing else "created"


def check_root_and_profile(
    service: str, env: dict[str, str], api: Api, apply: bool
) -> tuple[str, str]:
    library_subdir = media_subdir(env, "LIBRARY_SUBDIR", "library")
    media_type = "movies" if service == "radarr" else "tv"
    root = f"/data/{library_subdir}/{media_type}"
    roots = api.get("rootfolder")
    root_result = "configured" if any(item.get("path") == root for item in roots) else "missing"
    if root_result == "missing" and apply:
        api.request("POST", "rootfolder", {"path": root})
        root_result = "created"

    profile_name = require(env, f"{service.upper()}_QUALITY_PROFILE")
    profiles = api.get("qualityprofile")
    profile = next((item for item in profiles if item.get("name") == profile_name), None)
    if profile is None:
        raise RuntimeError(
            f"{service.title()} has no quality profile named {profile_name!r}; "
            "create it or change the matching .env value"
        )
    # Permit reputable SD and 1080p sources as fallbacks. The explicit item
    # order ranks 720p above 1080p, and 1080p above SD. Combined with the
    # minimum-seeder rule, an under-seeded 720p release is rejected while a
    # healthy 1080p/SD release can still be selected. Remux/raw/disc qualities
    # stay disabled to avoid unexpectedly huge downloads.
    fallback_names = {
        "SDTV", "DVD", "WEB 480p", "WEBDL-480p", "WEBRip-480p",
        "Bluray-480p", "Bluray-576p",
    }
    allowed_1080_names = {
        "HDTV-1080p", "WEB 1080p", "WEBDL-1080p", "WEBRip-1080p",
        "Bluray-1080p",
    }
    changed = False
    for item in profile.get("items", []):
        quality = item.get("quality") if isinstance(item.get("quality"), dict) else {}
        item_name = item.get("name") or quality.get("name")
        children = item.get("items") if isinstance(item.get("items"), list) else []
        child_qualities = [
            child.get("quality", {})
            for child in children
            if isinstance(child.get("quality"), dict)
        ]
        should_allow = item_name in fallback_names | allowed_1080_names or any(
            child.get("resolution") == 720
            or child.get("name") in fallback_names | allowed_1080_names
            for child in child_qualities
        )
        resolution = quality.get("resolution")
        if resolution == 720:
            should_allow = True
        if item.get("allowed") != should_allow:
            item["allowed"] = should_allow
            changed = True
        for child in children:
            child_quality = child.get("quality") if isinstance(child.get("quality"), dict) else {}
            child_allowed = (
                child_quality.get("resolution") == 720
                or child_quality.get("name") in fallback_names | allowed_1080_names
            )
            if child.get("allowed") != child_allowed:
                child["allowed"] = child_allowed
                changed = True
    items = profile.get("items", [])
    original_order = [item.get("id") or (item.get("quality") or {}).get("id") for item in items]

    def preference_rank(item: dict) -> int:
        if not item.get("allowed"):
            return 0
        quality = item.get("quality") if isinstance(item.get("quality"), dict) else {}
        children = item.get("items") if isinstance(item.get("items"), list) else []
        resolutions = [quality.get("resolution")] + [
            child.get("quality", {}).get("resolution")
            for child in children
            if isinstance(child.get("quality"), dict)
        ]
        if 720 in resolutions:
            return 3
        if 1080 in resolutions:
            return 2
        return 1

    items.sort(key=preference_rank)
    reordered = [item.get("id") or (item.get("quality") or {}).get("id") for item in items]
    if reordered != original_order:
        changed = True
    if changed and apply:
        api.save("qualityprofile", profile, profile["id"])
    profile_result = f"{profile_name} with 1080p/SD fallback" + (" (updated)" if changed else "")
    return root_result, profile_result


def configure_webhook(service: str, api: Api, token: str, apply: bool) -> str:
    name = "Home Media API"
    existing = next(
        (item for item in api.get("notification") if item.get("name") == name),
        None,
    )
    if existing and not apply:
        return "configured"
    schemas = api.get("notification/schema")
    resource = dict(existing or next(item for item in schemas if item.get("implementation") == "Webhook"))
    resource["name"] = name
    resource["onGrab"] = True
    resource["onDownload"] = True
    set_field(resource, "url", "http://api:8000/v1/automation/events/arr")
    set_field(resource, "method", 1)
    set_field(resource, "headers", [{"key": "X-Automation-Token", "value": token}])
    if apply:
        api.request("POST", "notification/test", resource)
        api.save("notification", resource, existing.get("id") if existing else None)
    return "updated" if existing else "created"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="create or update the connections")
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    args = parser.parse_args()
    env = load_env(args.env_file)

    download_subdir = media_subdir(env, "DOWNLOADS_SUBDIR", "downloads")
    library_subdir = media_subdir(env, "LIBRARY_SUBDIR", "library")
    if download_subdir.is_relative_to(library_subdir) or library_subdir.is_relative_to(download_subdir):
        raise RuntimeError("DOWNLOADS_SUBDIR and LIBRARY_SUBDIR must be separate directories")
    config_root = Path(require(env, "CONFIG_ROOT"))
    prowlarr_key = ET.parse(config_root / "prowlarr" / "config.xml").getroot().findtext("ApiKey")
    if not prowlarr_key:
        raise RuntimeError("Prowlarr API key is unavailable; complete its first-run setup")

    apis = {
        "radarr": Api("http://127.0.0.1:7878", require(env, "RADARR_API_KEY"), "v3"),
        "sonarr": Api("http://127.0.0.1:8989", require(env, "SONARR_API_KEY"), "v3"),
    }
    prowlarr = Api("http://127.0.0.1:9696", prowlarr_key, "v1")
    actions: dict[str, str] = {}
    try:
        minimum_seeders = int(env.get("TORRENT_MINIMUM_SEEDERS", "10"))
    except ValueError as exc:
        raise RuntimeError("TORRENT_MINIMUM_SEEDERS must be an integer") from exc
    if minimum_seeders < 1:
        raise RuntimeError("TORRENT_MINIMUM_SEEDERS must be at least 1")
    actions["qBittorrent download directory"] = configure_download_path(
        env, f"/data/{download_subdir}", args.apply
    )
    actions["Prowlarr torrent minimum seeders"] = configure_prowlarr_minimum_seeders(
        prowlarr, minimum_seeders, args.apply
    )
    for service, api in apis.items():
        actions[f"Prowlarr -> {service.title()}"] = configure_prowlarr_application(
            service, env, prowlarr, args.apply
        )
        actions[f"{service.title()} -> qBittorrent"] = configure_download_client(
            service, env, api, args.apply
        )
        root_result, profile = check_root_and_profile(service, env, api, args.apply)
        actions[f"{service.title()} root folder"] = root_result
        actions[f"{service.title()} quality profile"] = profile
        actions[f"{service.title()} torrent minimum seeders"] = configure_arr_minimum_seeders(
            api, minimum_seeders, args.apply
        )
    token = require(env, "AUTOMATION_WEBHOOK_TOKEN")
    for service, api in apis.items():
        actions[f"{service.title()} import webhook"] = configure_webhook(service, api, token, args.apply)
    mode = "Applied" if args.apply else "Checked"
    print(f"{mode} media-service connections:")
    for name, result in actions.items():
        print(f"- {name}: {result}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (RuntimeError, OSError, ET.ParseError) as exc:
        print(f"Configuration failed: {exc}", file=sys.stderr)
        sys.exit(1)

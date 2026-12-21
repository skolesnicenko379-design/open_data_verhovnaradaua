"""Client for the Verkhovna Rada open-data portal.

The portal documents the following pattern:
    https://data.rada.gov.ua/open/data/<dataset-id>.json
and publishes machine-readable files below /ogd/<dataset-path>/.
The Last-Modified header can be used with If-Modified-Since to avoid
downloading unchanged source files.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date
from typing import Any
from urllib.parse import urljoin

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

logger = logging.getLogger(__name__)

BASE_URL = "https://data.rada.gov.ua"
USER_AGENT = (
    "RADA-Intelligence/0.1 "
    "(official open-data monitor; https://github.com/"
    "skolesnicenko379-design/open_data_verhovnaradaua)"
)


@dataclass
class FetchResult:
    data: Any | None
    status_code: int
    url: str
    last_modified: str | None = None
    etag: str | None = None


class OpenDataClient:
    """Small HTTP client with conditional requests and bounded retries."""

    def __init__(self, timeout: int = 35) -> None:
        self.timeout = timeout
        self.session = requests.Session()
        retry = Retry(
            total=4,
            connect=4,
            read=3,
            status=4,
            backoff_factor=0.8,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=frozenset({"GET"}),
            respect_retry_after_header=True,
        )
        adapter = HTTPAdapter(max_retries=retry, pool_connections=8, pool_maxsize=8)
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)
        self.session.headers.update(
            {
                "User-Agent": USER_AGENT,
                "Accept": "application/json, text/plain;q=0.9, */*;q=0.8",
                "Accept-Language": "uk-UA,uk;q=0.9,en;q=0.7",
            }
        )

    def close(self) -> None:
        self.session.close()

    @staticmethod
    def absolute(path_or_url: str) -> str:
        if path_or_url.startswith(("http://", "https://")):
            return path_or_url
        return urljoin(BASE_URL + "/", path_or_url.lstrip("/"))

    def fetch_json(
        self,
        url: str,
        validators: dict[str, str] | None = None,
    ) -> FetchResult:
        """Fetch JSON; return status 304/404 without treating them as fatal."""
        headers: dict[str, str] = {}
        validators = validators or {}
        if validators.get("last_modified"):
            headers["If-Modified-Since"] = validators["last_modified"]
        if validators.get("etag"):
            headers["If-None-Match"] = validators["etag"]

        absolute_url = self.absolute(url)
        response = self.session.get(absolute_url, headers=headers, timeout=self.timeout)
        result_headers = {
            "last_modified": response.headers.get("Last-Modified"),
            "etag": response.headers.get("ETag"),
        }

        if response.status_code in (304, 404):
            return FetchResult(
                data=None,
                status_code=response.status_code,
                url=absolute_url,
                last_modified=result_headers["last_modified"],
                etag=result_headers["etag"],
            )

        response.raise_for_status()
        try:
            payload = response.json()
        except ValueError as exc:
            sample = response.text[:300].replace("\n", " ")
            raise ValueError(
                f"Source did not return valid JSON: {absolute_url}; body={sample!r}"
            ) from exc

        if not isinstance(payload, (dict, list)):
            raise ValueError(f"Unexpected JSON root type at {absolute_url}")

        return FetchResult(
            data=payload,
            status_code=response.status_code,
            url=absolute_url,
            last_modified=result_headers["last_modified"],
            etag=result_headers["etag"],
        )

    def get_dataset_meta(self, registry_id: str, child_id: str) -> dict[str, Any]:
        """Resolve a child dataset through the portal's public registry JSON."""
        registry_url = f"/ogd/{registry_id}/list.json"
        registry = self.fetch_json(registry_url)
        if not isinstance(registry.data, dict):
            raise RuntimeError(f"Could not read registry {registry_id}")

        children = registry.data.get("item", [])
        child = next(
            (item for item in children if str(item.get("id")) == child_id),
            None,
        )
        if not child or not child.get("path"):
            raise RuntimeError(
                f"Dataset {child_id!r} was not found in registry {registry_id!r}"
            )

        meta_url = self.absolute(child["path"] + "meta.json")
        metadata = self.fetch_json(meta_url)
        if not isinstance(metadata.data, dict):
            raise RuntimeError(f"Could not read metadata for {child_id}")

        metadata.data["_meta_url"] = meta_url
        return metadata.data

    @staticmethod
    def find_data_item(
        metadata: dict[str, Any],
        *,
        item_id: str | None = None,
        item_name: str | None = None,
    ) -> dict[str, Any]:
        for item in metadata.get("item", []):
            if item.get("type") != "data":
                continue
            if item_id and item.get("id") == item_id:
                return item
            if item_name and item.get("name") == item_name:
                return item
        raise RuntimeError(
            f"Data item not found: id={item_id!r}, name={item_name!r}"
        )

    def chronology_file_url(
        self,
        metadata: dict[str, Any],
        day: date,
    ) -> str:
        """Build the daily chronology URL from the official dataset parameters."""
        item = self.find_data_item(metadata, item_name="chron")
        template = item.get(
            "paramname",
            "json/[#DD#][#MM#][#YYYY#]",
        )
        relative = (
            template.replace("[#format#]", "json")
            .replace("[#DD#]", day.strftime("%d"))
            .replace("[#MM#]", day.strftime("%m"))
            .replace("[#YYYY#]", day.strftime("%Y"))
        )
        if not relative.lower().endswith(".json"):
            relative += ".json"
        return self.absolute(item["path"] + relative)

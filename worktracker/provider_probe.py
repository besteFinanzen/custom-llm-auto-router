"""Safe provider connectivity probes for the admin UI.

All URLs are admin supplied, so each hop is checked against
:mod:`worktracker.netguard` before a request is made. Redirects are followed
manually and revalidated so a public endpoint cannot redirect into the local
network or a cloud metadata service.
"""

from __future__ import annotations

import time
from typing import Any
from urllib.parse import urljoin

import httpx

from worktracker.netguard import OutboundURLError, validate_url

_MAX_REDIRECTS = 3


class ProbeError(ValueError):
    """A provider probe could not be completed safely."""


def _models_url(base_url: str, models_url: str | None) -> str:
    if models_url:
        return models_url
    return base_url.rstrip("/") + "/models"


def probe_models(
    base_url: str,
    *,
    models_url: str | None = None,
    headers: dict[str, str] | None = None,
    allow_private: bool = False,
    timeout: float = 20.0,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Fetch the provider's model list and return a small non-secret summary."""
    url = _models_url(base_url, models_url)
    own_client = client is None
    client = client or httpx.Client()
    started = time.time()
    try:
        for _ in range(_MAX_REDIRECTS + 1):
            try:
                validate_url(url, allow_private=allow_private)
            except OutboundURLError as exc:
                raise ProbeError(f"blocked outbound URL: {exc}") from exc
            response = client.get(url, headers=headers or {}, timeout=timeout,
                                  follow_redirects=False)
            if response.is_redirect:
                location = response.headers.get("location", "")
                if not location:
                    raise ProbeError("provider returned a redirect without a location")
                url = urljoin(url, location)
                continue
            try:
                response.raise_for_status()
            except httpx.HTTPStatusError as exc:
                raise ProbeError(
                    f"provider returned HTTP {response.status_code}"
                ) from exc
            try:
                payload = response.json()
            except ValueError as exc:
                raise ProbeError("provider /models response is not JSON") from exc
            items = payload.get("data") if isinstance(payload, dict) else payload
            if not isinstance(items, list):
                raise ProbeError("provider /models response has no model list")
            ids = []
            for item in items:
                ident = (item.get("id") or item.get("name")
                         if isinstance(item, dict) else item)
                if ident:
                    ids.append(str(ident))
            return {
                "ok": True,
                "url": url,
                "models": len(ids),
                "sample": sorted(ids)[:20],
                "latency_ms": int((time.time() - started) * 1000),
            }
        raise ProbeError("too many provider redirects")
    except httpx.TimeoutException as exc:
        raise ProbeError("provider probe timed out") from exc
    except httpx.TransportError as exc:
        raise ProbeError(f"provider transport error: {exc}") from exc
    finally:
        if own_client:
            client.close()

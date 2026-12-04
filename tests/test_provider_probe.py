import httpx
import pytest

from worktracker.provider_probe import ProbeError, probe_models


def _client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_probe_lists_models():
    client = _client(lambda request: httpx.Response(
        200, json={"data": [{"id": "a"}, {"id": "b"}]}))
    result = probe_models("https://example.com/v1", client=client)
    assert result["ok"] is True
    assert result["models"] == 2
    assert result["sample"] == ["a", "b"]


def test_probe_uses_custom_models_url_and_headers():
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json=[{"id": "x"}])

    client = _client(handler)
    probe_models("https://example.com/v1", models_url="https://example.com/models",
                 headers={"Authorization": "Bearer secret"}, client=client)
    assert seen["url"] == "https://example.com/models"
    assert seen["auth"] == "Bearer secret"


def test_probe_blocks_private_urls_unless_allowed():
    client = _client(lambda request: httpx.Response(200, json={"data": []}))
    with pytest.raises(ProbeError):
        probe_models("http://127.0.0.1:11434/v1", client=client)
    result = probe_models("http://127.0.0.1:11434/v1", allow_private=True, client=client)
    assert result["models"] == 0


def test_probe_revalidates_redirect_targets():
    def handler(request):
        if request.url.path == "/v1/models":
            return httpx.Response(302, headers={"location": "http://169.254.169.254/latest"})
        return httpx.Response(200, json={"data": []})

    with pytest.raises(ProbeError):
        probe_models("https://example.com/v1", client=_client(handler))


def test_probe_reports_bad_payload_and_status():
    with pytest.raises(ProbeError):
        probe_models("https://example.com/v1", client=_client(
            lambda request: httpx.Response(200, text="not json")))
    with pytest.raises(ProbeError):
        probe_models("https://example.com/v1", client=_client(
            lambda request: httpx.Response(500, text="no")))

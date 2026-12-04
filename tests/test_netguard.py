from __future__ import annotations

import pytest

from worktracker.netguard import OutboundURLError, validate_redirect, validate_url


def fake_dns(*addresses):
    def resolver(host, port, *args, **kwargs):
        return [(None, None, None, "", (address, port)) for address in addresses]

    return resolver


def test_public_url_is_allowed(monkeypatch):
    monkeypatch.setattr("worktracker.netguard.socket.getaddrinfo", fake_dns("93.184.216.34"))
    assert validate_url("https://api.example.com/v1") == "https://api.example.com/v1"


def test_loopback_private_and_metadata_are_blocked(monkeypatch):
    for address in ("127.0.0.1", "10.0.0.5", "169.254.169.254", "::1"):
        monkeypatch.setattr("worktracker.netguard.socket.getaddrinfo", fake_dns(address))
        with pytest.raises(OutboundURLError):
            validate_url("https://provider.example/v1")


def test_private_is_opt_in(monkeypatch):
    monkeypatch.setattr("worktracker.netguard.socket.getaddrinfo", fake_dns("127.0.0.1"))
    assert validate_url("http://127.0.0.1:11434/v1", allow_private=True) == (
        "http://127.0.0.1:11434/v1"
    )


def test_bad_scheme_credentials_and_metadata_hostname():
    with pytest.raises(OutboundURLError):
        validate_url("ftp://example.com")
    with pytest.raises(OutboundURLError):
        validate_url("https://user:pass@example.com", resolve=False)
    with pytest.raises(OutboundURLError):
        validate_url("http://metadata.google.internal/latest", resolve=False)
    with pytest.raises(OutboundURLError):
        validate_url("http://localhost:8080", resolve=False)


def test_redirect_is_revalidated(monkeypatch):
    monkeypatch.setattr("worktracker.netguard.socket.getaddrinfo", fake_dns("93.184.216.34"))
    assert validate_redirect("/v1/models", current="https://api.example.com/base") == (
        "https://api.example.com/v1/models"
    )
    monkeypatch.setattr("worktracker.netguard.socket.getaddrinfo", fake_dns("127.0.0.1"))
    with pytest.raises(OutboundURLError):
        validate_redirect("http://127.0.0.1/", current="https://api.example.com")

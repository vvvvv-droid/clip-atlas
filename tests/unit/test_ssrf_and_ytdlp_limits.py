from __future__ import annotations

import http.client
import io
import socket
import urllib.request
from pathlib import Path

import pytest

from clip_atlas import sources
from clip_atlas.errors import ExternalToolError, InputError
from clip_atlas.sources import WebSourceOptions, rss, ytdlp

AddrInfo = list[tuple[int, int, int, str, tuple[str, int]]]


def _addrinfo(*ips: str) -> AddrInfo:
    return [(0, 0, 0, "", (ip, 0)) for ip in ips]


def _mock_dns(monkeypatch: pytest.MonkeyPatch, *ips: str) -> list[str]:
    seen: list[str] = []

    def fake_getaddrinfo(host: str, *_a: object, **_k: object) -> AddrInfo:
        seen.append(host)
        return _addrinfo(*ips)

    monkeypatch.setattr("clip_atlas.sources.ytdlp.socket.getaddrinfo", fake_getaddrinfo)
    return seen


def test_dns_public_addresses_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _mock_dns(monkeypatch, "93.184.216.34", "2606:4700::1111")
    assert sources.validate_http_url("https://Example.COM./w") == "https://Example.COM./w"
    assert seen == ["example.com"]


@pytest.mark.parametrize(
    "ips",
    [
        ("169.254.169.254",),
        ("10.0.0.5",),
        ("127.0.0.1",),
        ("192.168.1.1",),
        ("100.64.0.1",),
        ("::1",),
        ("fe80::1%eth0",),
        ("93.184.216.34", "169.254.169.254"),
    ],
)
def test_dns_non_global_addresses_rejected(
    monkeypatch: pytest.MonkeyPatch, ips: tuple[str, ...]
) -> None:
    _mock_dns(monkeypatch, *ips)
    with pytest.raises(InputError, match="private"):
        sources.validate_http_url("https://feeds.example.com/show.xml")


@pytest.mark.parametrize("exc", [socket.gaierror("no such host"), UnicodeError("bad idna"), None])
def test_dns_failure_empty_or_malformed_rejected(
    monkeypatch: pytest.MonkeyPatch, exc: Exception | None
) -> None:
    def fake_getaddrinfo(*_a: object, **_k: object) -> AddrInfo:
        if exc is not None:
            raise exc
        return []

    monkeypatch.setattr("clip_atlas.sources.ytdlp.socket.getaddrinfo", fake_getaddrinfo)
    with pytest.raises(InputError, match="private"):
        sources.validate_http_url("https://feeds.example.com/show.xml")
    _mock_dns(monkeypatch, "not-an-ip")
    with pytest.raises(InputError, match="private"):
        sources.validate_http_url("https://feeds.example.com/show.xml")


def test_ip_literal_skips_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_a: object, **_k: object) -> AddrInfo:
        raise AssertionError("DNS must not be consulted for IP literals")

    monkeypatch.setattr("clip_atlas.sources.ytdlp.socket.getaddrinfo", boom)
    assert sources.validate_http_url("http://93.184.216.34/v") == "http://93.184.216.34/v"
    with pytest.raises(InputError, match="private"):
        sources.validate_http_url("http://169.254.169.254/latest/meta-data")


def test_optional_url_and_rss_paths_reject_dns_private(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _mock_dns(monkeypatch, "169.254.169.254")
    assert ytdlp.optional_http_url("https://cdn.example.com/thumb.jpg") is None
    with pytest.raises(InputError, match="private"):
        sources.fetch_remote_bytes("https://feeds.example.com/show.xml")
    handler = rss._SafeRedirectHandler()
    req = urllib.request.Request("https://feeds.example.com/a")
    with pytest.raises(InputError, match="private"):
        handler.redirect_request(
            req,
            io.BytesIO(b""),
            302,
            "Found",
            http.client.HTTPMessage(),
            "https://evil.example.com/latest/meta-data",
        )


def test_build_command_caps_media_filesize(tmp_path: Path) -> None:
    opts = WebSourceOptions("https://v.example.com/w", tmp_path)
    for auto in (None, ["en-orig"]):
        cmd = ytdlp._build_command("/bin/yt-dlp", opts, opts.url, auto_langs=auto)
        assert cmd[cmd.index("--max-filesize") + 1] == ytdlp.MAX_MEDIA_FILESIZE == "2G"


def test_oversized_subtitle_rejected_at_cap_boundary(tmp_path: Path) -> None:
    sub = tmp_path / "vid.en.vtt"
    with sub.open("wb") as fh:
        fh.truncate(ytdlp.MAX_SUBTITLE_BYTES)
    assert ytdlp._select_subtitles(tmp_path, "vid", ("en",)) == [sub.resolve()]
    with sub.open("wb") as fh:
        fh.truncate(ytdlp.MAX_SUBTITLE_BYTES + 1)
    with pytest.raises(ExternalToolError, match="byte cap"):
        ytdlp._select_subtitles(tmp_path, "vid", ("en",))

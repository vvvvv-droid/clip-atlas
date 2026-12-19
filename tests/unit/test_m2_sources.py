from __future__ import annotations

import http.client
import io
import json
import subprocess
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Protocol
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from clip_atlas import pipeline, sources
from clip_atlas.cli import app
from clip_atlas.errors import ExternalToolError, InputError
from clip_atlas.pipeline import BuildOptions, run_build_pipeline
from clip_atlas.schema import AtlasDocument, MediaBundle, SourceKind
from clip_atlas.sources import RssSourceOptions, WebSourceOptions, rss, ytdlp

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
VTT = "WEBVTT\n\n00:00:00.000 --> 00:00:01.500\nhello web\n"
NS = (
    "xmlns:itunes='http://www.itunes.com/dtds/podcast-1.0.dtd' "
    "xmlns:podcast='https://podcastindex.org/namespace/1.0'"
)
BAD_URL_GROUPS = (
    ("file:///etc/passwd", "javascript:alert(1)", r"C:\v\x.mp4", "ftp://ex.com/a"),
    ("http://", "https://ex.com/a b", "http://[::1", "http://localhost/x", "http://a.localhost/"),
    ("http://127.0.0.1/", "http://10.1.2.3/", "http://[::1]/", "http://[fe80::1%25eth0]/"),
    ("http://0177.0.0.1/", "http://2130706433/", "http://0x7f000001/"),
)
EPISODES = [
    "<title>Ep A</title><enclosure url='https://cdn.example.com/a.mp3' type='audio/mpeg'/>"
    "<itunes:duration>00:10:00</itunes:duration><itunes:image href='https://e.example.com/i.jpg'/>"
    "<podcast:chapters url='https://e.example.com/ch.json' type='application/json+chapters'/>"
    "<podcast:transcript url='https://e.example.com/t0' type='application/json'/>",
    "<link>https://e.example.com/ep1</link><podcast:transcript url='https://e.example.com/t1.srt'/>",
    "<title>C</title><podcast:transcript url='https://e.example.com/t2' type='text/vtt'/>",
    "<title>D</title><podcast:transcript url='https://e.example.com/t3' type='text/html'/>",
    "<title>E</title><podcast:chapters url='https://e.example.com/ch4.json'/>"
    "<podcast:transcript url='https://e.example.com/t4.json'/>",
    "<title>NoTx</title>",
    "<title>F</title><podcast:transcript url='file:///etc/passwd' type='text/vtt'/>",
    "<title>G</title><podcast:chapters url='javascript:alert(1)'/>",
]


@pytest.fixture(autouse=True)
def _public_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fake hostnames (v.ex, e.example.com, ...) resolve publicly; no real DNS."""
    public = [(0, 0, 0, "", ("93.184.216.34", 0))]
    monkeypatch.setattr("clip_atlas.sources.ytdlp.socket.getaddrinfo", lambda *_a, **_k: public)


class _RunFn(Protocol):
    def __call__(self, cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]: ...


def _fake_ytdlp(payload: object, files: dict[str, bytes], calls: list[list[str]]) -> _RunFn:
    def runner(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        got = (kwargs["timeout"], kwargs["encoding"], kwargs["errors"])
        assert got == (120, "utf-8", "replace")
        assert "shell" not in kwargs
        calls.append(cmd)
        out_dir = Path(cmd[cmd.index("--paths") + 1])
        for name, data in files.items():
            (out_dir / name).write_bytes(data)
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")

    return runner


def _run_web(
    opts: WebSourceOptions, payload: object, files: dict[str, bytes], calls: list[list[str]]
) -> MediaBundle:
    with (
        patch("clip_atlas.sources.ytdlp.shutil.which", return_value="/bin/yt-dlp"),
        patch("clip_atlas.sources.ytdlp.subprocess.run", _fake_ytdlp(payload, files, calls)),
    ):
        return sources.load_web_source(opts)


class _Resp(io.BytesIO):
    def __init__(self, url: str, data: bytes, headers: dict[str, str]) -> None:
        super().__init__(data)
        self._url, self.headers = url, headers

    def geturl(self) -> str:
        return self._url


class _Opener:
    def __init__(self, routes: dict[str, bytes | OSError | _Resp]) -> None:
        self.routes = routes

    def open(self, url: str, timeout: float) -> _Resp:
        assert timeout == 30
        route = self.routes[url]
        if isinstance(route, OSError):
            raise route
        return route if isinstance(route, _Resp) else _Resp(url, route, {})


def _feed(items: list[str]) -> bytes:
    body = "".join(f"<item>{it}</item>" for it in items)
    return f"<?xml version='1.0'?><rss version='2.0' {NS}><channel>{body}</channel></rss>".encode()


def test_url_validation_and_chapter_helpers() -> None:
    for bad in (u for group in BAD_URL_GROUPS for u in group):
        with pytest.raises(InputError):
            sources.validate_http_url(bad)
    assert sources.validate_http_url("  https://example.com/w?v=1 ") == "https://example.com/w?v=1"
    assert sources.validate_http_url("http://93.184.216.34/v") == "http://93.184.216.34/v"
    assert sources.validate_http_url("https://[2606:4700::1111]/x").startswith("https://[2606")
    assert (ytdlp.optional_http_url(5), ytdlp.optional_http_url("file:///x.jpg")) == (None, None)
    got = [ytdlp.seconds_to_ms(v) for v in (True, None, "abc", "nan", -1, "1.5", 2)]
    assert got == [None, None, None, None, None, 1500, 2000]
    chs = ytdlp.build_raw_chapters([("B", 5000, None), ("  ", 0, 2000), ("C", 9000, 100)], 12000)
    assert [(c.title, c.end_ms) for c in chs] == [("Chapter 1", 2000), ("B", 9000), ("C", 9000)]
    assert ytdlp.chapters_from_dicts(None, ("a", "b"), 0) == []
    raw = ["junk", {"toc": False, "a": 1}, {"a": "x"}, {"a": 3, "title": 7}]
    parsed = ytdlp.chapters_from_dicts(raw, ("a", "b"), 8000)
    assert [(c.title, c.start_ms, c.end_ms) for c in parsed] == [("Chapter 1", 3000, 8000)]
    assert ytdlp._expand_sub_langs(("zh", "ja")) == "zh,zh-Hans,zh-Hant,zh-CN,zh-TW,ja,ja-orig"
    assert ytdlp._pick_auto_sub_langs({}, ("zh",)) == []
    caps: dict[str, object] = {"automatic_captions": {"zh-Hans": [], "en-orig": [], "fr-orig": []}}
    assert ytdlp._pick_auto_sub_langs(caps, ("zh", "en", "zh", "de")) == ["zh-Hans", "en-orig"]


YTDLP_RUN = "clip_atlas.sources.ytdlp.subprocess.run"
YTDLP_WHICH = "clip_atlas.sources.ytdlp.shutil.which"


def test_resolve_ytdlp_and_run_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    which_vals = iter([None, "/venv/yt-dlp"])
    monkeypatch.setattr(YTDLP_WHICH, lambda *_a, **_kw: next(which_vals, None))
    assert ytdlp._resolve_ytdlp("yt-dlp") == "/venv/yt-dlp"
    with pytest.raises(ExternalToolError, match="not found"):
        ytdlp._resolve_ytdlp("yt-dlp")
    for exc in (OSError("boom"), subprocess.TimeoutExpired(["yt-dlp"], 120)):
        monkeypatch.setattr(YTDLP_RUN, lambda *_a, e=exc, **_k: (_ for _ in ()).throw(e))
        with pytest.raises(ExternalToolError, match="failed to execute"):
            ytdlp._run_ytdlp(["yt-dlp"])
    for code, out, msg in [(1, "{}", "exit 1"), (0, "bad", "invalid JSON"), (0, "[]", "object")]:
        done = subprocess.CompletedProcess(["yt-dlp"], code, stdout=out, stderr="err")
        monkeypatch.setattr(YTDLP_RUN, lambda *_a, r=done, **_k: r)
        with pytest.raises(ExternalToolError, match=msg):
            ytdlp._run_ytdlp(["yt-dlp"])


def test_web_auto_caption_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {"id": "cap", "title": "Cap", "automatic_captions": {"en-orig": [], "zh-Hans": []}}
    calls: list[list[str]] = []

    def runner(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if "--write-auto-subs" in cmd:
            if len(calls) > 2:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="HTTP Error 429")
            (Path(cmd[cmd.index("--paths") + 1]) / "cap.en-orig.vtt").write_text(VTT, "utf-8")
        data = {"id": "cap"} if cmd[-1].endswith("/none") else payload
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(data), stderr="")

    monkeypatch.setattr(YTDLP_WHICH, lambda *_a, **_kw: "/bin/yt-dlp")
    monkeypatch.setattr(YTDLP_RUN, runner)
    ok = sources.load_web_source(WebSourceOptions("https://v.ex/c", tmp_path / "ok"))
    degraded = sources.load_web_source(WebSourceOptions("https://v.ex/c", tmp_path / "err"))
    no_caps = sources.load_web_source(WebSourceOptions("https://v.ex/none", tmp_path / "none"))
    assert ("--write-subs" in calls[0], "--write-auto-subs" in calls[0]) == (True, False)
    assert ("--write-auto-subs" in calls[1], calls[1][-1]) == (True, "https://v.ex/c")
    assert calls[1][calls[1].index("--sub-langs") + 1] == "zh-Hans,en-orig"
    assert [Path(p).name for p in ok.subtitle_paths] == ["cap.en-orig.vtt"]
    assert (degraded.subtitle_paths, no_caps.subtitle_paths) == ([], [])


def test_load_web_source_metadata_and_download(tmp_path: Path) -> None:
    c1, c2 = {"start_time": 60, "end_time": None, "title": "Body"}, {"start_time": 0, "title": "In"}
    payload = {"id": "abc", "title": " Talk ", "duration": 125.5, "thumbnail": "https://i.ex/t.jpg"}
    payload["chapters"] = [c1, c2]
    vtt = VTT.encode()
    files = {n: vtt for n in ("abc.en.vtt", "abc.en-orig.vtt", "abc.ZH-Hans.vtt", "zz.en.vtt")}
    files["abc.info.json"] = b"{}"
    (tmp_path / "abc.dir.vtt").mkdir()
    calls: list[list[str]] = []
    b = _run_web(WebSourceOptions(" https://v.ex/w ", tmp_path), payload, files, calls)
    assert ("--skip-download" in calls[0], calls[0][-2:]) == (True, ["--", "https://v.ex/w"])
    assert (b.source_kind, b.media_path) == (SourceKind.WEB_VIDEO, None)
    assert (b.title, b.duration_ms, b.thumbnail_url) == ("Talk", 125_500, "https://i.ex/t.jpg")
    assert b.source_url == "https://v.ex/w"
    assert [Path(p).name for p in b.subtitle_paths] == ["abc.ZH-Hans.vtt", "abc.en.vtt"]
    assert [(c.title, c.end_ms) for c in b.embedded_chapters] == [("In", 60_000), ("Body", 125_500)]
    media = b"\x00\x00\x00\x18ftypmp42" + b"x" * 64
    dl_files = {"vid.mp4": media, "vid.en.srt": b"1\n00:00:00,000 --> 00:00:01,000\nhi\n"}
    dl_payload: dict[str, object] = {"id": "vid", "title": 123, "thumbnail": "file:///x.jpg"}
    dl_calls: list[list[str]] = []
    opts = WebSourceOptions("https://v.ex/a", tmp_path / "w", download=True, title=" M ")
    dl = _run_web(opts, dl_payload, dl_files, dl_calls)
    assert "--skip-download" not in dl_calls[0]
    assert (dl.source_kind, dl.title, dl.thumbnail_url) == (SourceKind.LOCAL_VIDEO, "M", None)
    assert (dl.duration_ms, dl.media_path) == (0, str((tmp_path / "w" / "vid.mp4").resolve()))
    assert (dl.fingerprint.file_size, len(dl.fingerprint.edge_fnv1a_hex)) == (len(media), 16)
    m_out = _run_web(WebSourceOptions(opts.url, tmp_path / "m"), dl_payload, dl_files, [])
    assert m_out.title == "vid"
    bad = [({"id": "vid"}, {"vid.en.vtt": vtt}, "no media"), ({"title": "x"}, {}, "'id'")]
    for bad_p, bad_f, msg in bad:
        with pytest.raises(ExternalToolError, match=msg):
            _run_web(WebSourceOptions(opts.url, tmp_path / "e", download=True), bad_p, bad_f, [])
    with pytest.raises(InputError):
        sources.load_web_source(WebSourceOptions("file:///etc/passwd", tmp_path))


def test_fetch_remote_bytes_and_redirect_handler(monkeypatch: pytest.MonkeyPatch) -> None:
    real = rss._build_opener()
    assert isinstance(real, urllib.request.OpenerDirector)
    assert ("User-Agent", rss.USER_AGENT) in real.addheaders
    handler, req = rss._SafeRedirectHandler(), urllib.request.Request("https://ex.com/a")
    hdrs = http.client.HTTPMessage()
    new = handler.redirect_request(req, io.BytesIO(b""), 302, "Found", hdrs, "https://ex.com/b")
    assert new is not None
    assert new.full_url == "https://ex.com/b"
    for target in ("file:///etc/passwd", "http://169.254.169.254/latest/meta-data"):
        with pytest.raises(InputError):
            handler.redirect_request(req, io.BytesIO(b""), 302, "Found", hdrs, target)
    url, big = "https://feeds.ex/f.xml", b"a" * (rss.READ_CHUNK_BYTES + 10)
    routes: dict[str, bytes | OSError | _Resp] = {url: big}
    monkeypatch.setattr(rss, "_build_opener", lambda: _Opener(routes))
    assert sources.fetch_remote_bytes(url) == big
    with pytest.raises(InputError, match="byte cap"):
        sources.fetch_remote_bytes(url, limit=100)
    routes[url] = _Resp(url, b"ok", {"Content-Length": "abc"})
    assert sources.fetch_remote_bytes(url) == b"ok"
    routes[url] = _Resp(url, b"", {"Content-Length": str(rss.MAX_REMOTE_BYTES + 1)})
    with pytest.raises(InputError, match="declares"):
        sources.fetch_remote_bytes(url)
    routes[url] = _Resp("file:///etc/passwd", b"x", {})
    with pytest.raises(InputError):
        sources.fetch_remote_bytes(url)
    routes[url] = urllib.error.URLError("dns down")
    with pytest.raises(ExternalToolError, match="HTTP fetch failed"):
        sources.fetch_remote_bytes(url)
    with pytest.raises(InputError):
        sources.fetch_remote_bytes("javascript:alert(1)")


def test_duration_and_json_transcript_conversion() -> None:
    durs = ["01:02:03", "02:03", "45", "1:2:3:4", "abc", None]
    assert [sources.parse_itunes_duration(d) for d in durs] == [3_723_000, 123_000, 45_000, 0, 0, 0]
    bad_segs: list[object] = ["junk", {"body": "x"}, {"startTime": 1, "body": 5}]
    good_segs: list[object] = [
        {"startTime": 1, "body": "   "},
        {"startTime": 1.25, "endTime": 3, "body": "Hi\n --> there"},
        {"startTime": 3700, "endTime": 3700, "body": "late"},
        {"startTime": 4, "body": "open"},
    ]
    vtt = sources.json_transcript_to_vtt(
        json.dumps({"segments": [*bad_segs, *good_segs]}).encode("utf-8-sig")
    )
    assert vtt == (
        "WEBVTT\n\n00:00:01.250 --> 00:00:03.000\nHi -> there\n\n"
        "01:01:40.000 --> 01:01:41.000\nlate\n\n00:00:04.000 --> 00:00:05.000\nopen\n"
    )
    pair = (sources.json_transcript_to_vtt(b"[]"), rss._tag_attr({"t": {"url": 5}}, "t", "url"))
    assert pair == (None, "")
    assert sources.json_transcript_to_vtt(b'{"segments": [{"body": "x"}]}') is None
    with pytest.raises(InputError, match="Invalid transcript JSON"):
        sources.json_transcript_to_vtt(b"{oops")


def test_load_rss_source_episodes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    feed_url = "https://feeds.example.com/show.xml"
    chs = {"chapters": [{"startTime": 0, "title": "Open"}, {"startTime": 120, "title": "Talk"}]}
    t0 = {"segments": [{"startTime": 0, "endTime": 2, "body": "hi there"}]}
    routes: dict[str, bytes | OSError | _Resp] = {
        feed_url: _feed(EPISODES),
        "https://e.example.com/ch.json": json.dumps(chs).encode(),
        "https://e.example.com/t0": json.dumps(t0).encode(),
        "https://e.example.com/t1.srt": b"1\n00:00:00,000 --> 00:00:01,000\nsrt\n",
        "https://e.example.com/t2": VTT.encode(),
        "https://e.example.com/ch4.json": b"[]",
        "https://e.example.com/t4.json": b'{"segments": []}',
    }
    monkeypatch.setattr(rss, "_build_opener", lambda: _Opener(routes))

    def load(idx: int, title: str | None = None) -> MediaBundle:
        return sources.load_rss_source(RssSourceOptions(feed_url, tmp_path / str(idx), idx, title))

    ep0 = load(0)
    assert (ep0.source_kind, ep0.media_path) == (SourceKind.PODCAST_RSS, None)
    assert (ep0.title, ep0.duration_ms) == ("Ep A", 600_000)
    assert ep0.source_url == "https://cdn.example.com/a.mp3"
    assert ep0.thumbnail_url == "https://e.example.com/i.jpg"
    ch0 = [(c.title, c.end_ms) for c in ep0.embedded_chapters]
    assert ch0 == [("Open", 120_000), ("Talk", 600_000)]
    assert Path(ep0.subtitle_paths[0]).read_text("utf-8").startswith("WEBVTT\n\n00:00")
    ep1 = load(1)
    assert (ep1.title, ep1.source_url) == ("Podcast episode", "https://e.example.com/ep1")
    assert Path(ep1.subtitle_paths[0]).name == "rss_transcript.srt"
    ep2 = load(2, title=" Custom ")
    assert (ep2.title, ep2.source_url, ep2.thumbnail_url) == ("Custom", feed_url, None)
    assert Path(ep2.subtitle_paths[0]).read_text("utf-8") == VTT
    assert (load(3).subtitle_paths, load(5).subtitle_paths) == ([], [])
    assert (load(4).subtitle_paths, load(4).embedded_chapters) == ([], [])
    for bad_idx in (6, 7):
        with pytest.raises(InputError):
            load(bad_idx)
    for bad_idx, msg in ((8, "out of range"), (-1, ">= 0")):
        with pytest.raises(InputError, match=msg):
            load(bad_idx)
    routes[feed_url] = _feed([])
    with pytest.raises(InputError, match="no episodes"):
        load(0)


def _loader(
    bundle: MediaBundle, seen: list[Path]
) -> Callable[[WebSourceOptions | RssSourceOptions], MediaBundle]:
    def fn(options: WebSourceOptions | RssSourceOptions) -> MediaBundle:
        assert options.work_dir.is_dir()
        seen.append(options.work_dir)
        return bundle

    return fn


def test_pipeline_remote_dispatch_and_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vtt = tmp_path / "r.vtt"
    vtt.write_text(VTT, encoding="utf-8")
    url = "https://v.ex/w"
    web = MediaBundle(
        source_kind=SourceKind.WEB_VIDEO, title="Web", source_url=url, subtitle_paths=[str(vtt)]
    )
    pod = web.model_copy(update={"source_kind": SourceKind.PODCAST_RSS, "title": "Pod"})
    seen: list[Path] = []
    monkeypatch.setattr(pipeline, "load_web_source", _loader(web, seen))
    monkeypatch.setattr(pipeline, "load_rss_source", _loader(pod, seen))
    out, work, sub = tmp_path / "s" / "index.html", tmp_path / "w", FIXTURES / "dirty_youtube.vtt"
    doc = run_build_pipeline(BuildOptions(source_url=url, output_path=out))
    assert (doc.source_kind, doc.source_url, doc.title) == (SourceKind.WEB_VIDEO, url, "Web")
    assert out.is_file()
    assert not seen[-1].exists()
    run_build_pipeline(BuildOptions(source_url=url, download=True, output_path=out))
    assert seen[-1] == out.parent / "index_media"
    f = "https://f.ex"
    opts = BuildOptions(rss_url=f, output_path=out, work_dir=work, subtitle_paths=[sub])
    assert run_build_pipeline(opts).source_kind == SourceKind.PODCAST_RSS
    assert seen[-1] == work
    src_data = json.loads((work / "source.json").read_text("utf-8"))
    assert src_data["subtitle_paths"] == [str(sub.resolve())]
    assert (work / "atlas.json").is_file()
    run_build_pipeline(BuildOptions(rss_url=f, source_url=url, download=True, output_path=out))
    assert seen[-1] != out.parent / "index_media"
    assert not seen[-1].exists()


def test_cli_routes_urls_rss_and_local_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: list[BuildOptions] = []
    doc = AtlasDocument(
        doc_id="0123456789abcdef", title="t", source_kind=SourceKind.WEB_VIDEO, duration_ms=0
    )

    def fake_run(opts: BuildOptions) -> AtlasDocument:
        captured.append(opts)
        return doc

    monkeypatch.setattr("clip_atlas.cli.run_build_pipeline", fake_run)
    runner, out = CliRunner(), str(tmp_path / "o.html")

    def invoke(*args: str) -> BuildOptions:
        res = runner.invoke(app, ["build", *args])
        assert res.exit_code == 0, res.output
        return captured[-1]

    w = invoke(" https://youtu.be/x ", "--download", "-o", out)
    assert (w.source_url, w.rss_url) == ("https://youtu.be/x", None)
    assert (w.download, w.output_path) == (True, Path(out))
    p = invoke("https://f.ex/x.xml", "--rss", "--episode", "2")
    assert (p.rss_url, p.source_url) == ("https://f.ex/x.xml", None)
    assert (p.episode_index, p.download) == (2, False)
    s = invoke("a.vtt", "-s", "b.srt", "--title", "T", "--work-dir", "w")
    assert (s.media_path, s.subtitle_paths) == (None, [Path("a.vtt"), Path("b.srt")])
    assert (s.title, s.work_dir) == ("T", Path("w"))
    m = invoke("movie.mp4")
    assert (m.media_path, m.source_url) == (Path("movie.mp4"), None)
    assert runner.invoke(app, ["build", "x.xml", "--episode", "-1"]).exit_code == 2
    monkeypatch.setattr(
        "clip_atlas.cli.run_build_pipeline", lambda _o: (_ for _ in ()).throw(InputError("bad"))
    )
    assert runner.invoke(app, ["build", "file:///etc/passwd", "--rss"]).exit_code == 2

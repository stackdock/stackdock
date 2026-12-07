"""Substack's /api/v1/archive moved (Nov 2026) from offset paging returning a bare
list to cursor paging returning {"posts": [...], "nextCursor": ...}, and now 400s
on any `offset` param. Before the fix every archive fetch silently returned 0
posts, so no new articles or podcast episodes were ingested."""
import io

from app.ingest import podcast_rss, substack


class _Resp:
    def __init__(self, data, status=200):
        self._data, self.status_code, self.text = data, status, str(data)

    def json(self):
        return self._data


def _fake_get(pages, calls):
    def polite_get(s, url, params=None, **kw):
        calls.append(dict(params or {}))
        if "offset" in (params or {}):
            return _Resp({"errors": [{"param": "offset", "msg": "Invalid value"}]}, 400)
        return pages[params.get("cursor")]
    return polite_get


def test_fetch_archive_follows_cursor(monkeypatch):
    pages = {
        None: _Resp({"posts": [{"id": 1}, {"id": 2}], "nextCursor": "c2"}),
        "c2": _Resp({"posts": [{"id": 3}], "nextCursor": None}),
    }
    calls = []
    monkeypatch.setattr(substack, "polite_get", _fake_get(pages, calls))
    posts = substack.fetch_archive(None, "https://x.substack.com", 50)
    assert [p["id"] for p in posts] == [1, 2, 3]
    assert all("offset" not in c for c in calls)
    assert calls[1]["cursor"] == "c2"


def test_fetch_archive_respects_max_posts(monkeypatch):
    pages = {
        None: _Resp({"posts": [{"id": 1}, {"id": 2}], "nextCursor": "c2"}),
        "c2": _Resp({"posts": [{"id": 3}, {"id": 4}], "nextCursor": "c3"}),
    }
    calls = []
    monkeypatch.setattr(substack, "polite_get", _fake_get(pages, calls))
    assert [p["id"] for p in substack.fetch_archive(None, "b", 2)] == [1, 2]
    assert len(calls) == 1


def test_fetch_archive_legacy_list_shape(monkeypatch):
    seen = []

    def polite_get(s, url, params=None, **kw):
        seen.append(dict(params))
        off = params.get("offset", 0)
        data = [{"id": i} for i in range(off, min(off + substack.PAGE_SIZE, 30))]
        return _Resp(data)
    monkeypatch.setattr(substack, "polite_get", polite_get)
    posts = substack.fetch_archive(None, "b", 100)
    assert len(posts) == 30 and len({p["id"] for p in posts}) == 30


def test_fetch_archive_http_error_returns_empty(monkeypatch):
    monkeypatch.setattr(substack, "polite_get",
                        lambda *a, **k: _Resp({"errors": []}, 400))
    assert substack.fetch_archive(None, "b", 10) == []


class _AudioResp:
    def __init__(self, ctype):
        self.headers = {"Content-Type": ctype, "Content-Length": "4"}
        self.raw = io.BytesIO(b"ID3\x04")

    def raise_for_status(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_download_fixes_octet_stream_mime(monkeypatch):
    uploaded = {}
    monkeypatch.setattr(podcast_rss.requests, "get", lambda *a, **k: _AudioResp("binary/octet-stream"))
    monkeypatch.setattr(podcast_rss.storage, "upload_stream",
                        lambda f, key, ct: uploaded.update(ct=ct))
    size, mime = podcast_rss._download_to_storage("https://cdn/x.mp3", "podcasts/a/1-x.mp3")
    assert mime == "audio/mpeg" and uploaded["ct"] == "audio/mpeg" and size == 4


def test_download_keeps_real_audio_mime(monkeypatch):
    monkeypatch.setattr(podcast_rss.requests, "get", lambda *a, **k: _AudioResp("audio/mp4; charset=x"))
    monkeypatch.setattr(podcast_rss.storage, "upload_stream", lambda *a: None)
    assert podcast_rss._download_to_storage("u", "podcasts/a/1-x.m4a")[1] == "audio/mp4"

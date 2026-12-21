"""Public-domain archive provider. No network requests."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests

from musicbot.providers import archive

CC0 = "https://creativecommons.org/publicdomain/zero/1.0/"
RECORD = {"identifier": "test", "creator": "Zell Denver", "title": "Fur Elise", "licenseurl": CC0, "mediatype": "audio"}
FILE = {"name": "My song.mp3", "title": "Fur Elise", "size": "2048"}
URL = "ia://test"
MIRROR = "https://dn721209.ca.archive.org/0/items/test/My%20song.mp3"


def response(body=b"", location=None):
    r = requests.Response()
    r.status_code = 302 if location else 200
    if location:
        r.headers["Location"] = location
    r._content = body
    r._content_consumed = True
    return r


@pytest.fixture
def stub(monkeypatch):
    metadata = Mock(return_value={"metadata": RECORD, "files": [FILE]})
    get = Mock()
    monkeypatch.setattr(archive, "_json", metadata)
    monkeypatch.setattr(archive.session, "get", get)
    return metadata, get


def test_search_rejects_restricted_unlicensed_and_unrelated(stub):
    metadata, _ = stub
    metadata.return_value = {
        "response": {
            "docs": [
                RECORD,
                dict(RECORD, licenseurl="https://creativecommons.org/licenses/by/4.0/"),
                dict(RECORD, private=True),
                dict(RECORD, creator="Different"),
                dict(RECORD, identifier="../private"),
                dict(RECORD, title="Fur Elise (Slowed)"),
            ]
        }
    }
    hits = archive.search("Zell Denver Für Elise")
    assert len(hits) == 1
    assert (hits[0].url, hits[0].source, hits[0].artist) == (URL, "ia", "Zell Denver")


@pytest.mark.parametrize(
    "url", ["ia://../x", "https://archive.org", "ia://remote/path", "ia://@localhost", "ia://example%2fx"]
)
def test_only_archive_ids(stub, tmp_path, url):
    with pytest.raises(ValueError):
        archive.download(url, "audio", tmp_path)
    stub[0].assert_not_called()


@pytest.mark.parametrize(
    "change",
    [{"licenseurl": ""}, {"identifier": "retitled"}, {"access-restricted-item": "true"}, {"mediatype": "movies"}],
)
def test_recheck_license_on_download(stub, tmp_path, change):
    metadata, get = stub
    metadata.return_value = {"metadata": {**RECORD, **change}, "files": [FILE]}
    with pytest.raises(RuntimeError):
        archive.download(URL, "audio", tmp_path)
    get.assert_not_called()


@pytest.mark.parametrize(
    "change",
    [
        {"private": True},
        {"title": "Unrelated recording"},
        {"name": "../s.mp3"},
        {"size": 1 << 30},
        {"licenseurl": "https://unrelated.example/publicdomain/"},
    ],
)
def test_reject_unsafe_file(stub, tmp_path, change):
    metadata, get = stub
    metadata.return_value = {"metadata": RECORD, "files": [{**FILE, **change}]}
    with pytest.raises(RuntimeError):
        archive.download(URL, "audio", tmp_path)
    get.assert_not_called()


@pytest.mark.parametrize(
    "location",
    [
        "https://example.com/song.mp3",
        MIRROR.replace("test/", "wrong/"),
        MIRROR.replace("https:", "http:"),
        MIRROR.replace(".org/", ".org.example.com/"),
    ],
)
def test_forbid_redirects_outside_known_mirror_path(stub, tmp_path, location):
    _, get = stub
    get.return_value = response(location=location)
    with pytest.raises(RuntimeError):
        archive.download(URL, "audio", tmp_path)
    assert get.call_count == 1


@pytest.mark.parametrize("size", [2047, 2049])
def test_size_mismatch_removes_partial_file(stub, tmp_path, size):
    _, get = stub
    get.return_value = response(b"x" * size)
    with pytest.raises(RuntimeError):
        archive.download(URL, "audio", tmp_path)
    assert not list(tmp_path.iterdir())


def test_valid_download_uses_a_checked_mirror(stub, tmp_path, monkeypatch):
    _, get = stub
    get.side_effect = [response(location=MIRROR), response(b"x" * 2048)]
    monkeypatch.setattr(archive, "MP3", lambda path: SimpleNamespace(info=SimpleNamespace(length=81.2)))
    path, info = archive.download(URL, "audio", tmp_path)
    assert info["duration"] == 81 and info["artist"] == "Zell Denver"
    assert path.read_bytes() == b"x" * 2048
    assert [c.args[0] for c in get.call_args_list] == ["https://archive.org/download/test/My%20song.mp3", MIRROR]
    assert all(c.kwargs["allow_redirects"] is False for c in get.call_args_list)

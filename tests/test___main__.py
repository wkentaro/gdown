import hashlib
import http.cookiejar
import http.server
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import time
import unittest.mock
from collections.abc import Callable
from typing import Final

import pytest
import requests
import urllib3

from gdown.__main__ import BROWSERS
from gdown.__main__ import _is_timeout
from gdown.__main__ import _parse_file_size
from gdown.__main__ import main
from gdown._vendor._ytdlp_cookies import SUPPORTED_BROWSERS
from gdown.cached_download import _assert_filehash
from gdown.cached_download import _compute_filehash
from gdown.download_folder import _GoogleDriveFile

from .conftest import GITHUB_RELEASE_URL
from .conftest import build_google_cookie
from .conftest import build_response

here = os.path.dirname(os.path.abspath(__file__))


def _test_cli_with_md5(*, url_or_id: str, md5: str, options: list[str] | None) -> None:
    # We can't use NamedTemporaryFile because Windows doesn't allow the subprocess
    # to write the file created by the parent process.
    with tempfile.TemporaryDirectory() as d:
        file_path = os.path.join(d, "file")
        cmd = ["gdown", "--no-cookies", url_or_id, "-O", file_path]
        if options is not None:
            cmd.extend(options)
        subprocess.call(cmd)
        assert os.path.exists(file_path)
        _assert_filehash(path=file_path, hash=f"md5:{md5}")


def _test_cli_with_content(*, url_or_id: str, content: str) -> None:
    # We can't use NamedTemporaryFile because Windows doesn't allow the subprocess
    # to write the file created by the parent process.
    with tempfile.TemporaryDirectory() as d:
        file_path = os.path.join(d, "file")
        cmd = ["gdown", "--no-cookies", url_or_id, "-O", file_path]
        subprocess.call(cmd)
        with open(file_path) as f:
            assert f.read() == content


@pytest.mark.network
def test_download_from_url_other_than_gdrive() -> None:
    url = "https://raw.githubusercontent.com/wkentaro/gdown/3.1.0/gdown/__init__.py"
    md5 = "2a51927dde6b146ce56b4d89ebbb5268"
    _test_cli_with_md5(url_or_id=url, md5=md5, options=None)


@pytest.mark.network
def test_download_small_file_from_gdrive() -> None:
    with open(os.path.join(here, "data/file_ids.csv")) as f:
        file_ids = [file_id.strip() for file_id in f]

    for file_id in file_ids:
        try:
            _test_cli_with_content(url_or_id=file_id, content="spam\n")
            break
        except AssertionError as e:
            print(e, file=sys.stderr)
            continue
    else:
        raise AssertionError(f"Failed to download any of the files: {file_ids}")


@pytest.mark.network
def test_download_large_file_from_gdrive() -> None:
    with open(os.path.join(here, "data/file_ids_large.csv")) as f:
        file_id_and_md5s = [[x.strip() for x in file_id.split(",")] for file_id in f]

    for file_id, md5 in file_id_and_md5s:
        try:
            _test_cli_with_md5(url_or_id=file_id, md5=md5, options=None)
            break
        except AssertionError as e:
            print(e, file=sys.stderr)
            continue
    else:
        file_ids, _ = zip(*file_id_and_md5s)
        raise AssertionError(f"Failed to download any of the files: {file_ids}")


@pytest.mark.network
def test_download_and_extract() -> None:
    cmd = f"gdown --no-cookies {GITHUB_RELEASE_URL} -O - | tar zxvf -"
    with tempfile.TemporaryDirectory() as d:
        subprocess.call(cmd, shell=True, cwd=d)
        assert os.path.exists(os.path.join(d, "gdown-4.0.0/gdown/__init__.py"))


@pytest.mark.network
def test_download_folder_from_gdrive() -> None:
    with open(os.path.join(here, "data/folder_ids.csv")) as f:
        folder_id_and_md5s = [
            [x.strip() for x in folder_id.split(",")] for folder_id in f
        ]

    for folder_id, md5 in folder_id_and_md5s:
        with tempfile.TemporaryDirectory() as d:
            cmd = ["gdown", "--no-cookies", folder_id, "-O", d, "--folder"]
            subprocess.call(cmd)

            md5s_actual = []
            for dirpath, dirnames, filenames in os.walk(d):
                for filename in filenames:
                    md5_actual = _compute_filehash(
                        path=os.path.join(dirpath, filename), algorithm="md5"
                    )[len("md5:") :]
                    md5s_actual.append(md5_actual)

            md5_actual = hashlib.md5(
                ("".join(x + "\n" for x in sorted(md5s_actual))).encode()
            ).hexdigest()
        try:
            assert md5_actual == md5
            break
        except AssertionError as e:
            print(e, file=sys.stderr)
    else:
        file_ids, md5s = zip(*folder_id_and_md5s)
        raise AssertionError(f"Failed to download any of the folders: {file_ids}")


@pytest.mark.network
def test_download_a_folder_with_more_than_50_files() -> None:
    url = "https://drive.google.com/drive/folders/1gd3xLkmjT8IckN6WtMbyFZvLR4exRIkn"

    with tempfile.TemporaryDirectory() as d:
        cmd = ["gdown", "--no-cookies", "--continue", url, "-O", d]
        # A transient failure on any of 100 files should not discard completed
        # downloads. Reuse the directory, but still fail after bounded retries.
        ATTEMPTS: Final = 3
        for attempt in range(ATTEMPTS):
            try:
                subprocess.run(cmd, check=True, timeout=300)
                break
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
                if attempt == ATTEMPTS - 1:
                    raise
                time.sleep(5 * (attempt + 1))

        filenames = sorted(os.listdir(d))
        assert filenames == [f"file_{i:02d}.txt" for i in range(100)]


# def test_download_docs_from_gdrive():
#     file_id = "1TFYNzuZJTgNGzGmjraZ58ZVOh9_YoKeBnU-opWgXQL4"
#     md5 = "6c17d87d3d01405ac5c9bb65ee2d2fc2"
#     _test_cli_with_md5(url_or_id=file_id, md5=md5, options="--format txt")
#
#
# def test_download_spreadsheets_from_gdrive():
#     file_id = "1h6wQX7ATSJDOSWFEjHPmv_nukJzZD_zZ30Jvy6XNiTE"
#     md5 = "5be20dd8a23afa06365714edc24856f3"
#     _test_cli_with_md5(url_or_id=file_id, md5=md5, options="--format pdf")


@pytest.mark.network
def test_download_slides_from_gdrive() -> None:
    file_id = "13AhW1Z1GYGaiTpJ0Pr2TTXoQivb6jx-a"
    md5 = "96704c6c40e308a68d3842e83a0136b9"
    _test_cli_with_md5(url_or_id=file_id, md5=md5, options=["--format", "pdf"])


@pytest.mark.parametrize(
    ("folder_args", "expected_warning"),
    [
        (
            [
                "https://drive.google.com/drive/folders/1uUbx_lRLLE9O4WnI8TS77dUOJw_DjljV"
            ],
            False,
        ),
        (
            [
                "https://drive.google.com/drive/folders/1uUbx_lRLLE9O4WnI8TS77dUOJw_DjljV",
                "--folder",
            ],
            True,
        ),
        (
            [
                "https://drive.google.com/drive/folders/1uUbx_lRLLE9O4WnI8TS77dUOJw_DjljV",
                "--folder",
                "--quiet",
            ],
            False,
        ),
        (["1uUbx_lRLLE9O4WnI8TS77dUOJw_DjljV", "--folder"], False),
    ],
)
def test_json_flag_outputs_json_array(
    *,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    folder_args: list[str],
    expected_warning: bool,
) -> None:
    root = _GoogleDriveFile(
        id="root_id",
        name="myfolder",
        type=_GoogleDriveFile.TYPE_FOLDER,
        children=[
            _GoogleDriveFile(
                id="native_id",
                name="report.v2",
                type=_GoogleDriveFile.TYPE_PRESENTATION,
            ),
            _GoogleDriveFile(
                id="child_id",
                name="track.mp3",
                type="application/octet-stream",
            ),
        ],
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["gdown", "--no-cookies", *folder_args, "--json"],
    )
    response = build_response(
        headers={"Content-Disposition": 'attachment; filename="report.v2.pptx"'},
        chunks=[],
    )
    with (
        unittest.mock.patch.object(
            sys.modules["gdown.download_folder"],
            "_download_and_parse_google_drive_link",
            return_value=root,
        ),
        unittest.mock.patch(
            "requests.sessions.Session.get", return_value=response
        ) as get,
    ):
        main()

    captured = capsys.readouterr()
    assert ("`--folder` is no longer required" in captured.err) is expected_warning
    entries = json.loads(captured.out)
    assert entries == [
        {
            "url": "https://drive.google.com/uc?id=native_id",
            "path": "report.v2.pptx",
        },
        {
            "url": "https://drive.google.com/uc?id=child_id",
            "path": "track.mp3",
        },
    ]
    get.assert_called_once()


def test_json_flag_native_probe_failure_prints_no_listing(
    *, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _GoogleDriveFile(
        id="root_id",
        name="myfolder",
        type=_GoogleDriveFile.TYPE_FOLDER,
        children=[
            _GoogleDriveFile(
                id="native_id",
                name="report.v2",
                type=_GoogleDriveFile.TYPE_PRESENTATION,
            )
        ],
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "gdown",
            "--no-cookies",
            "https://drive.google.com/drive/folders/dummy",
            "--json",
        ],
    )
    response = build_response(
        headers={"Content-Disposition": "attachment; filename="}, chunks=[]
    )

    with (
        unittest.mock.patch.object(
            sys.modules["gdown.download_folder"],
            "_download_and_parse_google_drive_link",
            return_value=root,
        ),
        unittest.mock.patch("requests.sessions.Session.get", return_value=response),
        pytest.raises(SystemExit),
    ):
        main()

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Could not determine the Google Drive filename" in captured.err


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (
            [
                "https://drive.google.com/drive/folders/1uUbx_lRLLE9O4WnI8TS77dUOJw_DjljV",
                "-O",
                "-",
            ],
            "--folder does not support stdout output",
        ),
        (["https://[broken"], "Invalid IPv6 URL"),
        (
            ["https://example.com/file", "--timeout", "0"],
            "--timeout needs a positive number of seconds",
        ),
        (
            ["https://example.com/file", "--speed", "100"],
            "argument --speed: invalid size '100'; give a number followed by",
        ),
    ],
)
def test_cli_reports_invalid_input(*, args: list[str], message: str) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "gdown", "--no-cookies", *args],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert message in result.stderr
    assert "Traceback" not in result.stderr


def test_cli_timeout_gives_up_on_a_stalled_server(*, tmp_path: pathlib.Path) -> None:
    released = threading.Event()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Length", "1024")
            self.end_headers()
            released.wait(timeout=30)

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.handle_request, daemon=True).start()

    try:
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "gdown",
                "--no-cookies",
                f"http://127.0.0.1:{server.server_port}/",
                "-O",
                str(tmp_path / "file"),
                "--timeout",
                "0.5",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
    finally:
        released.set()
        server.server_close()

    assert result.returncode != 0
    assert "Timed out: no response from the server for 0.5 seconds." in result.stderr
    assert "report issues" not in result.stderr


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (requests.exceptions.ReadTimeout(), True),
        (
            requests.exceptions.ConnectionError(
                urllib3.exceptions.ReadTimeoutError(
                    urllib3.HTTPConnectionPool("localhost"), "/", "Read timed out."
                )
            ),
            True,
        ),
        (requests.exceptions.ConnectionError("Connection refused"), False),
    ],
)
def test_is_timeout(*, error: Exception, expected: bool) -> None:
    assert _is_timeout(error) is expected


def test_json_flag_preserves_subfolder_path(
    *, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _GoogleDriveFile(
        id="root_id",
        name="myfolder",
        type=_GoogleDriveFile.TYPE_FOLDER,
        children=[
            _GoogleDriveFile(
                id="sub_id",
                name="album",
                type=_GoogleDriveFile.TYPE_FOLDER,
                children=[
                    _GoogleDriveFile(
                        id="nested_id",
                        name="track.mp3",
                        type="application/octet-stream",
                    ),
                ],
            ),
        ],
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "gdown",
            "https://drive.google.com/drive/folders/dummy",
            "--folder",
            "--json",
        ],
    )
    with unittest.mock.patch.object(
        sys.modules["gdown.download_folder"],
        "_download_and_parse_google_drive_link",
        return_value=root,
    ):
        main()

    captured = capsys.readouterr()
    entries = json.loads(captured.out)
    assert entries == [
        {
            "url": "https://drive.google.com/uc?id=nested_id",
            "path": "album/track.mp3",
        }
    ]


def test_json_flag_does_not_download(
    *,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _GoogleDriveFile(
        id="root_id",
        name="myfolder",
        type=_GoogleDriveFile.TYPE_FOLDER,
        children=[
            _GoogleDriveFile(
                id="child_id",
                name="track.mp3",
                type="application/octet-stream",
            ),
        ],
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "gdown",
            "https://drive.google.com/drive/folders/dummy",
            "--folder",
            "--json",
        ],
    )
    with (
        unittest.mock.patch.object(
            sys.modules["gdown.download_folder"],
            "_download_and_parse_google_drive_link",
            return_value=root,
        ),
        unittest.mock.patch.object(
            sys.modules["gdown.download_folder"], "download"
        ) as mock_download,
    ):
        main()

    mock_download.assert_not_called()


@pytest.mark.parametrize("output", ["out.bin", "-"])
def test_json_flag_rejects_output(*, output: str) -> None:
    cmd = [
        sys.executable,
        "-m",
        "gdown",
        "https://drive.google.com/file/d/dummy/view",
        "--json",
        "-O",
        output,
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert result.returncode != 0
    assert "--json cannot be combined with -O/--output" in result.stderr


def _fake_session_returning(*, headers: dict[str, str]) -> unittest.mock.Mock:
    response = unittest.mock.Mock()
    response.status_code = 200
    response.url = "https://drive.google.com/uc?id=child_id"
    response.headers = headers

    sess = unittest.mock.Mock()
    sess.get.return_value = response
    return sess


def test_json_flag_single_file_outputs_array(
    *, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "gdown",
            "--no-cookies",
            "https://drive.google.com/file/d/child_id/view",
            "--json",
        ],
    )
    sess = _fake_session_returning(
        headers={
            "Content-Type": "application/octet-stream",
            "Content-Disposition": 'attachment; filename="video.webm"',
        }
    )
    with unittest.mock.patch.object(
        sys.modules["gdown.download"], "_get_session", return_value=(sess, "")
    ):
        main()

    captured = capsys.readouterr()
    entries = json.loads(captured.out)
    assert entries == [
        {
            "url": "https://drive.google.com/uc?id=child_id",
            "path": "video.webm",
        }
    ]


def test_json_flag_single_file_without_drive_filename_raises(
    *,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "gdown",
            "--no-cookies",
            "https://example.com/file",
            "--json",
        ],
    )
    sess = _fake_session_returning(headers={"Content-Type": "application/octet-stream"})
    with (
        unittest.mock.patch.object(
            sys.modules["gdown.download"], "_get_session", return_value=(sess, "")
        ),
        pytest.raises(SystemExit),
    ):
        main()


@pytest.mark.parametrize(
    "argv, expected",
    [
        ("100B", 100.0),
        ("2KB", 2.0 * 1024),
        ("3MB", 3.0 * 1024**2),
        ("4GB", 4.0 * 1024**3),
    ],
)
def test_file_size_parses_units(*, argv: str, expected: float) -> None:
    assert _parse_file_size(argv) == expected


EXTRACTOR: Final = "gdown._vendor._ytdlp_cookies.extract_cookies_from_browser"


def _fake_extractor(*, names: list[str]) -> Callable[..., list[http.cookiejar.Cookie]]:
    def fake_extractor(
        browser_name: str, *_args: object, **_kwargs: object
    ) -> list[http.cookiejar.Cookie]:
        assert browser_name in BROWSERS
        # Non-Google cookies must be filtered out before saving.
        return [build_google_cookie(name=name) for name in names] + [
            build_google_cookie(name="OTHER", domain="example.com")
        ]

    return fake_extractor


def test_cookies_from_browser_imports_into_cookies_file(
    *,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cookies_file = tmp_path / "cookies.txt"
    monkeypatch.setattr(EXTRACTOR, _fake_extractor(names=["SID"]))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "gdown",
            "https://drive.google.com/uc?id=dummy",
            "--cookies-from-browser",
            "brave",
            "--cookies",
            str(cookies_file),
        ],
    )
    with unittest.mock.patch.object(
        sys.modules["gdown.__main__"], "download"
    ) as download:
        main()

    assert download.call_args.kwargs["cookies_file"] == str(cookies_file)
    assert "\tSID\tsecret" in cookies_file.read_text()
    assert "OTHER" not in cookies_file.read_text()
    assert (
        f"Saved 1 Google cookie from brave to {cookies_file}" in capsys.readouterr().err
    )


def test_cli_names_the_cookies_file_it_loads(
    *,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cookies_file = tmp_path / "cookies.txt"
    cookies_file.write_text("# Netscape HTTP Cookie File\n")
    monkeypatch.setattr(
        sys, "argv", ["gdown", "dummy", "--cookies", str(cookies_file), "--quiet"]
    )
    with unittest.mock.patch.object(sys.modules["gdown.__main__"], "download"):
        main()
    assert "Using cookies" not in capsys.readouterr().err

    monkeypatch.setattr(sys, "argv", ["gdown", "dummy", "--cookies", str(cookies_file)])
    with unittest.mock.patch.object(sys.modules["gdown.__main__"], "download"):
        main()
    assert f"Using cookies from {cookies_file}" in capsys.readouterr().err


def test_cookies_from_browser_fails_when_signed_out(
    *,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(EXTRACTOR, _fake_extractor(names=[]))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "gdown",
            "dummy",
            "--cookies-from-browser",
            "firefox",
            "--cookies",
            str(tmp_path / "cookies.txt"),
        ],
    )
    with pytest.raises(SystemExit) as excinfo:
        main()
    assert excinfo.value.code == 1
    assert "No Google cookies found in firefox" in capsys.readouterr().err
    assert not (tmp_path / "cookies.txt").exists()


def test_cookies_from_browser_reports_import_failure(
    *,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def broken_extractor(*_args: object, **_kwargs: object) -> None:
        raise OSError("keyring locked")

    monkeypatch.setattr(EXTRACTOR, broken_extractor)
    cookies_file = tmp_path / "cookies.txt"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "gdown",
            "dummy",
            "--cookies-from-browser",
            "chrome",
            "--cookies",
            str(cookies_file),
        ],
    )
    with pytest.raises(SystemExit) as excinfo:
        main()
    assert excinfo.value.code == 1
    err = capsys.readouterr().err
    assert f"Failed to import cookies from chrome into {cookies_file}" in err
    assert "keyring locked" in err


@pytest.mark.parametrize(
    "conflicting", [["--cookies", "cookies.txt"], ["--cookies-from-browser", "firefox"]]
)
def test_no_cookies_rejects_cookie_sources(
    *,
    conflicting: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(sys, "argv", ["gdown", "dummy", "--no-cookies", *conflicting])
    with pytest.raises(SystemExit):
        main()
    assert "--no-cookies cannot be combined" in capsys.readouterr().err


def test_empty_cookies_path_is_rejected(
    *, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["gdown", "dummy", "--cookies", ""])
    with pytest.raises(SystemExit):
        main()
    assert "--cookies needs a file path" in capsys.readouterr().err


def test_browser_choices_match_vendored_extractor() -> None:
    assert set(BROWSERS) == set(SUPPORTED_BROWSERS)


@pytest.mark.parametrize(
    ("flags", "expected"),
    [([], b"mine"), (["--clobber"], b"server")],
)
def test_cli_replaces_server_named_file_only_with_clobber(
    *,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    flags: list[str],
    expected: bytes,
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "model.pt").write_bytes(b"mine")
    monkeypatch.setattr(
        sys,
        "argv",
        ["gdown", "--no-cookies", "--quiet", "child_id", *flags],
    )
    sess = unittest.mock.Mock()
    sess.headers = {}
    sess.get.return_value = build_response(
        headers={"Content-Disposition": 'attachment; filename="model.pt"'},
        chunks=[b"server"],
    )
    with unittest.mock.patch.object(
        sys.modules["gdown.download"], "_get_session", return_value=(sess, "")
    ):
        main()

    assert (tmp_path / "model.pt").read_bytes() == expected


@pytest.mark.parametrize("flag", ["--continue", "--clobber"])
def test_cli_folder_downloads_into_existing_dir_only_with_flag(
    *,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flag: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "folder").mkdir()
    root = _GoogleDriveFile(
        id="root_id", name="folder", type=_GoogleDriveFile.TYPE_FOLDER
    )
    with unittest.mock.patch.object(
        sys.modules["gdown.download_folder"],
        "_download_and_parse_google_drive_link",
        return_value=root,
    ):
        monkeypatch.setattr(sys, "argv", ["gdown", "--quiet", "--folder", "root_id"])
        with pytest.raises(SystemExit):
            main()
        assert "folder already exists" in capsys.readouterr().err

        monkeypatch.setattr(
            sys, "argv", ["gdown", "--quiet", "--folder", "root_id", flag]
        )
        main()

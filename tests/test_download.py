import contextlib
import errno
import gzip
import hashlib
import http.cookiejar
import http.server
import io
import os
import sqlite3
import sys
import threading
import unittest.mock
from http import HTTPStatus
from pathlib import Path
from typing import BinaryIO
from typing import Final
from typing import Literal
from typing import NamedTuple

import pytest
import requests
from urllib3.response import HTTPResponse

from gdown._vendor import _ytdlp_cookies
from gdown._vendor._ytdlp_cookies import extract_cookies_from_browser
from gdown.download import _MISSING_DOWNLOAD_LINK_MESSAGE
from gdown.download import CHUNK_SIZE
from gdown.download import GoogleDriveFileToDownload
from gdown.download import _CookieExtractionLogger
from gdown.download import _get_session
from gdown.download import _import_cookies_from_browser
from gdown.download import _load_cookies
from gdown.download import _save_cookies
from gdown.download import download
from gdown.download import get_url_from_gdrive_confirmation
from gdown.exceptions import DownloadError
from gdown.exceptions import FileURLRetrievalError

from .conftest import build_google_cookie
from .conftest import build_response

DOWNLOAD_URL: Final[str] = (
    "https://raw.githubusercontent.com/wkentaro/gdown/3.1.0/gdown/__init__.py"
)


class DownloadEnv(NamedTuple):
    file_path: str
    url: str


@pytest.fixture()
def download_env(*, tmp_path: Path) -> DownloadEnv:
    return DownloadEnv(
        file_path=str(tmp_path / "file"),
        url=DOWNLOAD_URL,
    )


@pytest.fixture()
def download_session(
    *,
    monkeypatch: pytest.MonkeyPatch,
) -> unittest.mock.Mock:
    response = build_response(headers={"Content-Length": "4"}, chunks=[b"data"])

    session = unittest.mock.Mock()
    session.headers = {}
    session.get.return_value = response
    monkeypatch.setattr(
        sys.modules["gdown.download"],
        "_get_session",
        lambda **_kwargs: (session, "cookies.txt"),
    )
    return session


@pytest.fixture()
def opened_files(*, monkeypatch: pytest.MonkeyPatch) -> list[BinaryIO]:
    files: list[BinaryIO] = []

    def open_file(path: str, mode: Literal["ab"]) -> BinaryIO:
        file = open(path, mode)
        files.append(file)
        return file

    monkeypatch.setattr(
        sys.modules["gdown.download"],
        "open",
        open_file,
        raising=False,
    )
    return files


@pytest.mark.network
def test_download(*, download_env: DownloadEnv) -> None:
    # Usage before https://github.com/wkentaro/gdown/pull/32
    assert (
        download(url=download_env.url, output=download_env.file_path, quiet=False)
        == download_env.file_path
    )


@pytest.mark.network
def test_download_progress(*, download_env: DownloadEnv) -> None:
    reported: list[tuple[int, int | None]] = []
    download(
        url=download_env.url,
        output=download_env.file_path,
        quiet=True,
        progress=lambda current, total: reported.append((current, total)),
    )

    assert len(reported) >= 1

    currents = [c for c, _ in reported]
    assert currents == sorted(currents)

    final_current, final_total = reported[-1]
    assert final_total is None or final_total == final_current
    assert final_current == os.path.getsize(download_env.file_path)


@pytest.mark.parametrize(
    "error", [RuntimeError("stop"), requests.exceptions.ChunkedEncodingError("stop")]
)
def test_download_closes_resources_when_progress_raises(
    *,
    tmp_path: Path,
    download_session: unittest.mock.Mock,
    opened_files: list[BinaryIO],
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
) -> None:
    pbar = unittest.mock.Mock()
    monkeypatch.setattr(
        sys.modules["gdown.download"].tqdm, "tqdm", lambda **_kwargs: pbar
    )

    with pytest.raises(type(error)) as caught:
        download(
            url="https://example.com/file",
            output=str(tmp_path / "output"),
            quiet=False,
            use_cookies=False,
            progress=unittest.mock.Mock(side_effect=error),
        )

    assert caught.value is error
    pbar.close.assert_called_once_with()
    assert opened_files[0].closed
    download_session.close.assert_called_once_with()
    part_files = list(tmp_path.glob("output*.gdown.part"))
    assert len(part_files) == 1
    assert part_files[0].read_bytes() == b"data"


def test_download_closes_resources_when_resume_request_raises(
    *,
    tmp_path: Path,
    download_session: unittest.mock.Mock,
    opened_files: list[BinaryIO],
) -> None:
    download_session.get.side_effect = [
        download_session.get.return_value,
        requests.ConnectionError("range request failed"),
    ]
    part = tmp_path / "output.partial.gdown.part"
    part.write_bytes(b"partial")

    with pytest.raises(requests.ConnectionError, match="range request failed"):
        download(
            url="https://example.com/file",
            output=str(tmp_path / "output"),
            quiet=True,
            use_cookies=False,
            resume=True,
        )

    assert opened_files[0].closed
    download_session.close.assert_called_once_with()
    assert part.read_bytes() == b"partial"


def test_download_keeps_caller_output_open_when_progress_raises(
    *,
    download_session: unittest.mock.Mock,
) -> None:
    output = io.BytesIO()

    with pytest.raises(RuntimeError, match="stop"):
        download(
            url="https://example.com/file",
            output=output,
            quiet=True,
            use_cookies=False,
            progress=unittest.mock.Mock(side_effect=RuntimeError("stop")),
        )

    assert not output.closed
    assert output.getvalue() == b"data"
    download_session.close.assert_called_once_with()


def test_download_attempts_all_cleanup_when_closers_raise(
    *,
    tmp_path: Path,
    download_session: unittest.mock.Mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    file = unittest.mock.mock_open()
    file().tell.return_value = 0
    file().close.side_effect = OSError("file close failed")
    pbar = unittest.mock.Mock()
    pbar.close.side_effect = OSError("pbar close failed")
    monkeypatch.setattr(sys.modules["gdown.download"], "open", file, raising=False)
    monkeypatch.setattr(
        sys.modules["gdown.download"].tqdm, "tqdm", lambda **_kwargs: pbar
    )

    with pytest.raises(OSError, match="file close failed"):
        download(
            url="https://example.com/file",
            output=str(tmp_path / "output"),
            quiet=False,
            use_cookies=False,
            progress=unittest.mock.Mock(side_effect=RuntimeError("stop")),
        )

    pbar.close.assert_called_once_with()
    file().close.assert_called_once_with()
    download_session.close.assert_called_once_with()


def test_download_propagates_pbar_close_error_and_keeps_part(
    *,
    tmp_path: Path,
    download_session: unittest.mock.Mock,
    opened_files: list[BinaryIO],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output = tmp_path / "output"
    pbar = unittest.mock.Mock()
    pbar.close.side_effect = OSError("pbar close failed")
    monkeypatch.setattr(
        sys.modules["gdown.download"].tqdm, "tqdm", lambda **_kwargs: pbar
    )

    with pytest.raises(OSError, match="pbar close failed"):
        download(
            url="https://example.com/file",
            output=str(output),
            quiet=False,
            use_cookies=False,
        )

    assert opened_files[0].closed
    download_session.close.assert_called_once_with()
    assert not output.exists()
    part_files = list(tmp_path.glob("output*.gdown.part"))
    assert len(part_files) == 1
    assert part_files[0].read_bytes() == b"data"


@pytest.mark.network
def test_download_output_dir_with_trailing_slash(*, tmp_path: Path) -> None:
    output_dir = str(tmp_path / "subdir") + "/"
    result = download(url=DOWNLOAD_URL, output=output_dir, quiet=True)
    assert isinstance(result, str)
    assert Path(result).parent == tmp_path / "subdir"
    assert Path(result).is_file()


@pytest.mark.network
def test_download_output_dir_with_trailing_backslash(*, tmp_path: Path) -> None:
    output_dir = str(tmp_path / "subdir") + "\\"
    result = download(url=DOWNLOAD_URL, output=output_dir, quiet=True)
    assert isinstance(result, str)
    # On Unix, '\' is a valid filename char, so the dir name includes it.
    # On Windows, '\' is the path separator, so it behaves like '/'.
    assert Path(result).is_file()


@pytest.mark.network
def test_download_output_existing_dir(*, tmp_path: Path) -> None:
    output_dir = tmp_path / "existing"
    output_dir.mkdir()
    result = download(url=DOWNLOAD_URL, output=str(output_dir), quiet=True)
    assert isinstance(result, str)
    assert Path(result).parent == output_dir
    assert Path(result).is_file()


@pytest.mark.network
def test_download_resume_skips_existing_file(
    *, download_env: DownloadEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    download(url=download_env.url, output=download_env.file_path, quiet=True)
    mtime_before = os.path.getmtime(download_env.file_path)

    result = download(
        url=download_env.url,
        output=download_env.file_path,
        quiet=False,
        resume=True,
    )
    assert result == download_env.file_path
    assert os.path.getmtime(download_env.file_path) == mtime_before
    assert "Skipping already downloaded file" in capsys.readouterr().err


@pytest.mark.network
def test_download_resume_skips_existing_file_in_dir(*, tmp_path: Path) -> None:
    output_dir = tmp_path / "subdir"
    output_dir.mkdir()
    result = download(url=DOWNLOAD_URL, output=str(output_dir), quiet=True)
    assert isinstance(result, str)
    mtime_before = os.path.getmtime(result)

    resume_result = download(
        url=DOWNLOAD_URL, output=str(output_dir), quiet=True, resume=True
    )
    assert resume_result == result
    assert os.path.getmtime(result) == mtime_before


@pytest.mark.parametrize(
    "share_url",
    [
        "https://drive.google.com/file/d/0B9P1L--7Wd2vU3VUVlFnbTgtS2c/view?usp=sharing",
        "https://drive.google.com/open?id=0B9P1L--7Wd2vU3VUVlFnbTgtS2c",
        "https://drive.google.com/uc?id=0B9P1L--7Wd2vU3VUVlFnbTgtS2c",
    ],
)
def test_download_rewrites_google_drive_share_link(
    *, tmp_path: Path, share_url: str
) -> None:
    expected_url = "https://drive.google.com/uc?id=0B9P1L--7Wd2vU3VUVlFnbTgtS2c"

    mock_response = unittest.mock.Mock()
    mock_response.status_code = 200
    mock_response.headers = {
        "Content-Type": "application/octet-stream",
        "Content-Disposition": 'attachment; filename="test.bin"',
    }
    mock_response.iter_content = lambda **_kwargs: [b"data"]
    mock_response.url = expected_url

    mock_sess = unittest.mock.Mock()
    mock_sess.get.return_value = mock_response
    mock_sess.cookies = []

    with unittest.mock.patch.object(
        sys.modules["gdown.download"],
        "_get_session",
        return_value=(mock_sess, str(tmp_path / "cookies.txt")),
    ):
        download(url=share_url, output=str(tmp_path / "out"), quiet=True)

        actual_url = mock_sess.get.call_args_list[0].args[0]
        assert actual_url == expected_url


def test_download_skip_download_returns_file_object(*, tmp_path: Path) -> None:
    file_id = "0B9P1L--7Wd2vU3VUVlFnbTgtS2c"

    mock_response = unittest.mock.Mock()
    mock_response.status_code = 200
    mock_response.headers = {
        "Content-Type": "application/octet-stream",
        "Content-Disposition": 'attachment; filename="spam.txt"',
    }
    mock_response.url = f"https://drive.google.com/uc?id={file_id}"

    mock_sess = unittest.mock.Mock()
    mock_sess.get.return_value = mock_response
    mock_sess.cookies = []

    with unittest.mock.patch.object(
        sys.modules["gdown.download"],
        "_get_session",
        return_value=(mock_sess, str(tmp_path / "cookies.txt")),
    ):
        result = download(
            url=f"https://drive.google.com/uc?id={file_id}",
            quiet=True,
            skip_download=True,
        )

    assert result == GoogleDriveFileToDownload(
        id=file_id, path="spam.txt", local_path="spam.txt"
    )
    mock_response.iter_content.assert_not_called()


@pytest.mark.network
def test_download_google_slides_without_extension(*, tmp_path: Path) -> None:
    # The file "gdown" in Google Drive is a Google Slides file with no extension
    # in its filename. When downloading directly, download() resolves the correct
    # .pptx extension from the Content-Disposition header.
    output = download(
        url="https://docs.google.com/presentation/d/1DvsG277pWa4WMssXjD9qYYAdF51y7hVidZ6eklfq480/edit?usp=drive_link",
        output=str(tmp_path) + os.sep,
        quiet=True,
    )
    assert isinstance(output, str)
    assert output.endswith(".pptx")


def _mock_html_response(
    *,
    status: HTTPStatus,
    url: str,
    text: str = "",
    headers: dict[str, str] | None = None,
) -> unittest.mock.Mock:
    response = unittest.mock.Mock()
    response.status_code = status
    response.ok = status < HTTPStatus.BAD_REQUEST
    response.headers = (
        {"Content-Type": "text/html; charset=utf-8"} if headers is None else headers
    )
    response.url = url
    response.text = text
    return response


def _mock_drive_session(
    *, monkeypatch: pytest.MonkeyPatch, responses: dict[str, unittest.mock.Mock]
) -> unittest.mock.Mock:
    session = unittest.mock.Mock()
    session.headers = {}
    session.get.side_effect = lambda url, **_kwargs: responses[url]
    monkeypatch.setattr(
        sys.modules["gdown.download"],
        "_get_session",
        lambda **_kwargs: (session, "cookies.txt"),
    )
    return session


def _mock_session_requesting_each_url_once(
    *, monkeypatch: pytest.MonkeyPatch, responses: dict[str, unittest.mock.Mock]
) -> unittest.mock.Mock:
    session = _mock_drive_session(monkeypatch=monkeypatch, responses=responses)
    requested: set[str] = set()

    def get(url: str, **_kwargs: object) -> unittest.mock.Mock:
        if url in requested:
            pytest.fail(f"requested {url} again")
        requested.add(url)
        return responses[url]

    session.get.side_effect = get
    return session


@pytest.mark.parametrize(
    ("export_failure", "format"),
    [
        ("editor", "pdf"),
        ("not_found", "pdf"),
        ("css_marker", "pdf"),
        ("blank_caption", "pdf"),
        ("editor", None),
    ],
)
def test_download_names_export_when_export_fails(
    *,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    export_failure: str,
    format: str | None,
) -> None:
    file_id = "1lW4mf5YNtS4MAD7ZkAauDDWp2N3_Qzs7"
    uc_url = f"https://drive.google.com/uc?id={file_id}"
    export_url = (
        f"https://docs.google.com/presentation/d/{file_id}/export"
        f"?format={format or 'pptx'}"
    )
    editor = _mock_html_response(
        status=HTTPStatus.OK,
        url=f"https://docs.google.com/presentation/d/{file_id}/edit",
    )
    _mock_session_requesting_each_url_once(
        monkeypatch=monkeypatch,
        responses={
            uc_url: editor,
            export_url: {
                "editor": editor,
                "not_found": _mock_html_response(
                    status=HTTPStatus.NOT_FOUND, url=export_url
                ),
                "blank_caption": _mock_html_response(
                    status=HTTPStatus.NOT_FOUND,
                    url=export_url,
                    text='<p class="uc-error-subcaption">&nbsp;</p>',
                ),
                "css_marker": _mock_html_response(
                    status=HTTPStatus.NOT_FOUND,
                    url=export_url,
                    text="<style>.uc-error-subcaption { color: red }</style>",
                ),
            }[export_failure],
        },
    )

    with pytest.raises(FileURLRetrievalError) as exc_info:
        download(
            id=file_id,
            output=str(tmp_path) + os.sep,
            quiet=True,
            use_cookies=False,
            format=format,
        )

    message = str(exc_info.value)
    assert f"Failed to export the file:\n\n\t{export_url}" in message
    assert "Cannot retrieve the public link" not in message
    assert "may not support this format" in message


def test_download_keeps_google_reason_when_export_fails(
    *, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    file_id = "1lW4mf5YNtS4MAD7ZkAauDDWp2N3_Qzs7"
    editor = _mock_html_response(
        status=HTTPStatus.OK,
        url=f"https://docs.google.com/presentation/d/{file_id}/edit",
    )
    _mock_session_requesting_each_url_once(
        monkeypatch=monkeypatch,
        responses={
            f"https://drive.google.com/uc?id={file_id}": editor,
            f"https://docs.google.com/presentation/d/{file_id}/export?format=pdf": (
                _mock_html_response(
                    status=HTTPStatus.OK,
                    url=f"https://docs.google.com/presentation/d/{file_id}/export",
                    text='<p class="uc-error-subcaption">Too many users</p>',
                )
            ),
        },
    )

    with pytest.raises(FileURLRetrievalError) as exc_info:
        download(
            id=file_id,
            output=str(tmp_path) + os.sep,
            quiet=True,
            use_cookies=False,
            format="pdf",
        )

    assert str(exc_info.value) == (
        "Failed to export the file:\n\n\t"
        f"https://docs.google.com/presentation/d/{file_id}/export?format=pdf"
        "\n\nToo many users"
    )


def test_download_follows_confirmation_after_export(
    *, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    file_id = "1lW4mf5YNtS4MAD7ZkAauDDWp2N3_Qzs7"
    export_url = f"https://docs.google.com/presentation/d/{file_id}/export?format=pdf"
    confirmed_url = "https://drive.usercontent.google.com/download?id=x&confirm=t"
    _mock_session_requesting_each_url_once(
        monkeypatch=monkeypatch,
        responses={
            f"https://drive.google.com/uc?id={file_id}": _mock_html_response(
                status=HTTPStatus.OK,
                url=f"https://docs.google.com/presentation/d/{file_id}/edit",
            ),
            export_url: _mock_html_response(
                status=HTTPStatus.OK,
                url=export_url,
                text='<form id="download-form" action="'
                'https://drive.usercontent.google.com/download?id=x">'
                '<input type="hidden" name="confirm" value="t"></form>',
            ),
            confirmed_url: build_response(
                headers={"Content-Disposition": 'attachment; filename="deck.pdf"'},
                chunks=[b"pdf"],
            ),
        },
    )

    output = download(
        id=file_id,
        output=str(tmp_path) + os.sep,
        quiet=True,
        use_cookies=False,
        format="pdf",
    )

    assert (tmp_path / "deck.pdf").read_bytes() == b"pdf"
    assert output == str(tmp_path / "deck.pdf")


@pytest.mark.parametrize("content_type", [None, "text/html"])
def test_download_keeps_pptx_when_export_returns_pptx(
    *, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_type: str | None
) -> None:
    file_id = "1lW4mf5YNtS4MAD7ZkAauDDWp2N3_Qzs7"
    uc_url = f"https://drive.google.com/uc?id={file_id}"
    export_url = f"https://docs.google.com/presentation/d/{file_id}/export?format=pdf"
    headers = {
        "Content-Disposition": 'attachment; filename="deck.pptx"; '
        "filename*=UTF-8''deck.pptx"
    }
    export_headers = (
        headers if content_type is None else {**headers, "Content-Type": content_type}
    )
    _mock_session_requesting_each_url_once(
        monkeypatch=monkeypatch,
        responses={
            uc_url: build_response(headers=headers, chunks=[b"pptx"]),
            export_url: build_response(
                headers=export_headers, chunks=[b"exported pptx"]
            ),
        },
    )

    output = download(
        id=file_id,
        output=str(tmp_path) + os.sep,
        quiet=True,
        use_cookies=False,
        format="pdf",
    )

    assert output == str(tmp_path / "deck.pptx")
    assert (tmp_path / "deck.pptx").read_bytes() == b"exported pptx"


@pytest.mark.parametrize(
    "content_disposition",
    [
        'attachment; filename="slides.pptx"',
        "attachment; filename=\"slides.pptx\"; filename*=UTF-8''slides.pptx",
    ],
)
def test_download_exports_slides_in_requested_format(
    *, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_disposition: str
) -> None:
    file_id = "13AhW1Z1GYGaiTpJ0Pr2TTXoQivb6jx-a"
    export_url = f"https://docs.google.com/presentation/d/{file_id}/export?format=pdf"
    session = _mock_drive_session(
        monkeypatch=monkeypatch,
        responses={
            f"https://drive.google.com/uc?id={file_id}": build_response(
                headers={"Content-Disposition": content_disposition}, chunks=[b"pptx"]
            ),
            export_url: build_response(
                headers={"Content-Disposition": 'attachment; filename="slides.pdf"'},
                chunks=[b"pdf"],
            ),
        },
    )

    output = download(
        id=file_id,
        output=str(tmp_path) + os.sep,
        quiet=True,
        use_cookies=False,
        format="pdf",
    )

    assert output == str(tmp_path / "slides.pdf")
    assert (tmp_path / "slides.pdf").read_bytes() == b"pdf"
    assert session.get.call_args_list[-1].args[0] == export_url


@pytest.mark.parametrize(
    "retry_headers",
    [{"Content-Type": "text/html; charset=utf-8"}, {}],
    ids=["html-page", "no-disposition"],
)
def test_download_rejects_drive_retry_without_attachment(
    *,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    retry_headers: dict[str, str],
) -> None:
    monkeypatch.setattr(sys.modules["gdown.download"].time, "sleep", lambda _: None)
    file_id = "13AhW1Z1GYGaiTpJ0Pr2TTXoQivb6jx-a"
    dropped = build_response(
        headers={"Content-Disposition": 'attachment; filename="deck.pdf"'},
        chunks=[],
    )
    dropped.iter_content.side_effect = requests.exceptions.ConnectionError()
    page = build_response(headers=retry_headers, chunks=[b"<html>editor</html>"])
    responses = iter([dropped, page])
    session = _mock_drive_session(monkeypatch=monkeypatch, responses={})
    session.get.side_effect = lambda _url, **_kwargs: next(responses)
    output = tmp_path / "deck.pdf"
    output.write_bytes(b"old")

    with pytest.raises(DownloadError, match="retry"):
        download(
            id=file_id, output=str(output), quiet=True, use_cookies=False, retries=1
        )

    assert output.read_bytes() == b"old"


@pytest.mark.parametrize("uc_headers", [None, {}])
@pytest.mark.parametrize(
    "uc_status",
    [HTTPStatus.NOT_FOUND, HTTPStatus.FORBIDDEN, HTTPStatus.INTERNAL_SERVER_ERROR],
)
def test_download_exports_google_sheet_when_uc_fails(
    *,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    uc_status: HTTPStatus,
    uc_headers: dict[str, str] | None,
) -> None:
    file_id = "1h6wQX7ATSJDOSWFEjHPmv_nukJzZD_zZ30Jvy6XNiTE"
    export_url = f"https://docs.google.com/spreadsheets/d/{file_id}/export?format=xlsx"
    export_response = build_response(
        headers={"Content-Disposition": 'attachment; filename="sheet.xlsx"'},
        chunks=[b"data"],
    )
    session = _mock_drive_session(
        monkeypatch=monkeypatch,
        responses={
            f"https://drive.google.com/uc?id={file_id}": _mock_html_response(
                status=uc_status,
                url=f"https://drive.usercontent.google.com/download?id={file_id}",
                headers=uc_headers,
            ),
            f"https://drive.google.com/open?id={file_id}": _mock_html_response(
                status=HTTPStatus.OK,
                url=f"https://docs.google.com/spreadsheets/d/{file_id}/edit",
            ),
            export_url: export_response,
        },
    )

    output = download(
        id=file_id, output=str(tmp_path) + os.sep, quiet=True, use_cookies=False
    )

    assert output == str(tmp_path / "sheet.xlsx")
    assert (tmp_path / "sheet.xlsx").read_bytes() == b"data"
    assert session.get.call_args_list[-1].args[0] == export_url


@pytest.mark.parametrize(
    ("page_url", "status", "text", "expected_message"),
    [
        pytest.param(
            "https://docs.google.com/presentation/d/slides-id/edit",
            HTTPStatus.OK,
            "",
            "Failed to export the file:",
            id="editor",
        ),
        pytest.param(
            "https://accounts.google.com/v3/signin/identifier",
            HTTPStatus.OK,
            "",
            "Failed to export the file:",
            id="sign-in",
        ),
        pytest.param(
            "https://docs.google.com/presentation/d/slides-id/export?format=pdf",
            HTTPStatus.NOT_FOUND,
            "<html>not found</html>",
            "Google answered HTTP 404",
            id="not-found",
        ),
        pytest.param(
            "https://docs.google.com/presentation/d/slides-id/export?format=pdf",
            HTTPStatus.OK,
            '<p class="uc-error-subcaption">Too many users</p>',
            "Too many users",
            id="google-error",
        ),
    ],
)
def test_download_rejects_direct_export_without_disposition(
    *,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    page_url: str,
    status: HTTPStatus,
    text: str,
    expected_message: str,
) -> None:
    export_url = "https://docs.google.com/presentation/d/slides-id/export?format=pdf"
    page = build_response(
        headers={"Content-Type": "text/html; charset=utf-8"}, chunks=[b"<html>"]
    )
    page.status_code = status
    page.ok = status < HTTPStatus.BAD_REQUEST
    page.url = page_url
    page.text = text
    session = _mock_session_requesting_each_url_once(
        monkeypatch=monkeypatch, responses={export_url: page}
    )
    output = tmp_path / "deck.pdf"

    with pytest.raises(FileURLRetrievalError, match=expected_message):
        download(url=export_url, output=str(output), quiet=True, use_cookies=False)

    assert not output.exists()
    session.get.assert_called_once()


@pytest.mark.parametrize(
    ("export_url", "filename"),
    [
        (
            "https://docs.google.com/spreadsheets/d/sheet-id/export?format=csv&gid=0",
            "sheet.csv",
        ),
        (
            "https://docs.google.com/presentation/u/0/d/slides-id/export?format=pdf",
            "deck.pdf",
        ),
    ],
)
def test_download_direct_export_uses_disposition_and_preserves_query(
    *,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    export_url: str,
    filename: str,
) -> None:
    response = build_response(
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        chunks=[b"exported"],
    )
    response.url = export_url
    session = _mock_session_requesting_each_url_once(
        monkeypatch=monkeypatch, responses={export_url: response}
    )

    output = download(
        url=export_url,
        output=str(tmp_path) + os.sep,
        quiet=True,
        use_cookies=False,
    )

    assert output == str(tmp_path / filename)
    assert (tmp_path / filename).read_bytes() == b"exported"
    assert session.get.call_args_list[0].args[0] == export_url


def test_download_direct_export_rejects_retry_without_attachment(
    *, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys.modules["gdown.download"].time, "sleep", lambda _: None)
    export_url = "https://docs.google.com/presentation/d/slides-id/export?format=pdf"
    dropped = build_response(
        headers={"Content-Disposition": 'attachment; filename="deck.pdf"'},
        chunks=[],
    )
    dropped.iter_content.side_effect = requests.exceptions.ConnectionError()
    page = build_response(
        headers={"Content-Type": "text/html; charset=utf-8"}, chunks=[b"<html>"]
    )
    responses = iter([dropped, page])
    session = _mock_drive_session(monkeypatch=monkeypatch, responses={})
    session.get.side_effect = lambda _url, **_kwargs: next(responses)
    output = tmp_path / "deck.pdf"
    output.write_bytes(b"old")

    with pytest.raises(DownloadError, match="retry"):
        download(
            url=export_url, output=str(output), quiet=True, use_cookies=False, retries=1
        )

    assert output.read_bytes() == b"old"


@pytest.mark.parametrize(
    ("caption", "message"),
    [
        ("Too&amp;many <b>users</b>", "Too&many users"),
        ("Access denied.<br>Ask the owner.", "Access denied. Ask the owner."),
        ("https://drive.google.com/drive/u/0", "https://drive.google.com/drive/u/0"),
        (
            'See <a href="#">https://example.com</a>/help.',
            "See https://example.com/help.",
        ),
        ("&nbsp;", _MISSING_DOWNLOAD_LINK_MESSAGE),
        ("", _MISSING_DOWNLOAD_LINK_MESSAGE),
        ("&nbsp;</p><p>Learn more", _MISSING_DOWNLOAD_LINK_MESSAGE),
        ("&nbsp;<p>Learn more", _MISSING_DOWNLOAD_LINK_MESSAGE),
    ],
    ids=[
        "entities-and-tags",
        "line-break",
        "url",
        "inline-link",
        "entity-whitespace",
        "empty",
        "blank-before-sibling",
        "blank-before-unclosed-sibling",
    ],
)
def test_get_url_from_gdrive_confirmation_reads_caption_text(
    *, caption: str, message: str
) -> None:
    with pytest.raises(FileURLRetrievalError) as exc_info:
        get_url_from_gdrive_confirmation(
            f'<p class="uc-error-subcaption">{caption}</p>'
        )

    assert str(exc_info.value) == message


def test_get_url_from_gdrive_confirmation_reads_caption_inside_comment() -> None:
    with pytest.raises(FileURLRetrievalError) as exc_info:
        get_url_from_gdrive_confirmation(
            '<!-- <p class="uc-error-subcaption">Too many users</p> -->'
        )

    assert str(exc_info.value) == "Too many users"


def test_get_url_from_gdrive_confirmation_rejects_empty_form_action() -> None:
    with pytest.raises(FileURLRetrievalError, match="Cannot retrieve"):
        get_url_from_gdrive_confirmation('<form id="download-form" action=""></form>')


def test_get_url_from_gdrive_confirmation_skips_caption_split_across_lines() -> None:
    contents = (
        '<p class="uc-error-subcaption">\nToo many users</p>\n'
        '<form id="download-form" action="https://example.com/x"></form>'
    )

    assert get_url_from_gdrive_confirmation(contents) == "https://example.com/x"


def test_download_reports_google_error_when_uc_fails_with_one(
    *, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    file_id = "1lW4mf5YNtS4MAD7ZkAauDDWp2N3_Qzs7"
    session = _mock_drive_session(
        monkeypatch=monkeypatch,
        responses={
            f"https://drive.google.com/uc?id={file_id}": _mock_html_response(
                status=HTTPStatus.FORBIDDEN,
                url=f"https://drive.usercontent.google.com/download?id={file_id}",
                text='<p class="uc-error-subcaption">Too many users have viewed or'
                " downloaded this file recently.</p>",
            ),
        },
    )

    with pytest.raises(FileURLRetrievalError, match="Too many users"):
        download(
            id=file_id, output=str(tmp_path) + os.sep, quiet=True, use_cookies=False
        )

    assert session.get.call_count == 1


def test_download_keeps_part_then_resumes_when_body_ends_before_announced_size(
    *,
    tmp_path: Path,
    download_session: unittest.mock.Mock,
) -> None:
    output = tmp_path / "output"
    download_session.get.return_value = build_response(
        headers={"Content-Length": "10"}, chunks=[b"data"]
    )

    with pytest.raises(DownloadError, match="received 4 bytes.*announced 10 bytes"):
        download(url="https://example.com/file", output=str(output), quiet=True)

    assert not output.exists()
    (part,) = tmp_path.glob("output*.gdown.part")
    assert part.read_bytes() == b"data"

    download_session.get.side_effect = [
        download_session.get.return_value,
        build_response(
            headers={"Content-Length": "6", "Content-Range": "bytes 4-9/10"},
            chunks=[b"123456"],
        ),
    ]
    download(
        url="https://example.com/file", output=str(output), quiet=True, resume=True
    )

    assert output.read_bytes() == b"data123456"
    assert not part.exists()


def test_download_resumes_output_whose_name_fills_the_name_limit(
    *,
    tmp_path: Path,
    download_session: unittest.mock.Mock,
) -> None:
    output = tmp_path / ("a" * 235 + "あ" * 5)
    download_session.get.return_value = build_response(
        headers={"Content-Length": "10"}, chunks=[b"data"]
    )

    with pytest.raises(DownloadError, match="received 4 bytes.*announced 10 bytes"):
        download(url="https://example.com/file", output=str(output), quiet=True)

    (part,) = tmp_path.glob("*.gdown.part")
    assert part.read_bytes() == b"data"

    download_session.get.side_effect = [
        download_session.get.return_value,
        build_response(
            headers={"Content-Length": "6", "Content-Range": "bytes 4-9/10"},
            chunks=[b"123456"],
        ),
    ]
    download(
        url="https://example.com/file", output=str(output), quiet=True, resume=True
    )

    assert output.read_bytes() == b"data123456"
    assert not part.exists()


def test_download_resume_keeps_long_names_with_a_shared_prefix_apart(
    *,
    tmp_path: Path,
    download_session: unittest.mock.Mock,
) -> None:
    first = tmp_path / ("あ" * 80 + "-first")
    second = tmp_path / ("あ" * 80 + "-second")
    download_session.get.return_value = build_response(
        headers={"Content-Length": "10"}, chunks=[b"FIRST"]
    )
    with pytest.raises(DownloadError, match="received 5 bytes"):
        download(url="https://example.com/first", output=str(first), quiet=True)
    (first_part,) = tmp_path.glob("*.gdown.part")

    download_session.get.return_value = build_response(
        headers={"Content-Length": "6"}, chunks=[b"SECOND"]
    )
    download(
        url="https://example.com/second", output=str(second), quiet=True, resume=True
    )

    assert second.read_bytes() == b"SECOND"
    assert first_part.read_bytes() == b"FIRST"


def test_download_resume_ignores_partial_whose_owner_is_ambiguous(
    *,
    tmp_path: Path,
    download_session: unittest.mock.Mock,
) -> None:
    output = tmp_path / ("a" * 236)
    clipped_part = tmp_path / ("a" * 236 + "abcdefgh.gdown.part")
    clipped_part.write_bytes(b"LONGER NAME")
    download_session.get.return_value = build_response(
        headers={"Content-Length": "4"}, chunks=[b"data"]
    )

    download(
        url="https://example.com/file", output=str(output), quiet=True, resume=True
    )

    assert output.read_bytes() == b"data"
    assert clipped_part.read_bytes() == b"LONGER NAME"


@pytest.mark.usefixtures("download_session")
def test_download_finishes_when_the_name_limit_is_indeterminate(
    *, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os, "pathconf", lambda *_args: -1, raising=False)
    output = tmp_path / "report.bin"

    download(url="https://example.com/file", output=str(output), quiet=True)

    assert output.read_bytes() == b"data"


def test_download_counts_resumed_bytes_toward_announced_size(
    *,
    tmp_path: Path,
    download_session: unittest.mock.Mock,
) -> None:
    output = tmp_path / "output"
    part = tmp_path / "output.partial.gdown.part"
    part.write_bytes(b"partial")
    download_session.get.side_effect = [
        build_response(headers={"Content-Length": "11"}, chunks=[b"partial"]),
        build_response(
            headers={"Content-Length": "4", "Content-Range": "bytes 7-10/11"},
            chunks=[b"da"],
        ),
    ]

    with pytest.raises(DownloadError, match="received 9 bytes.*announced 11 bytes"):
        download(
            url="https://example.com/file", output=str(output), quiet=True, resume=True
        )

    assert part.read_bytes() == b"partialda"


def test_download_resumes_only_partial_file_of_its_output(
    *,
    tmp_path: Path,
    download_session: unittest.mock.Mock,
) -> None:
    other_part = tmp_path / "report2abcdefgh.gdown.part"
    other_part.write_bytes(b"BAD")
    output = tmp_path / "report"
    download_session.get.side_effect = [
        build_response(headers={"Content-Length": "6"}, chunks=[b"GOO"]),
        build_response(headers={"Content-Length": "6"}, chunks=[b"GOOD!!"]),
    ]

    with pytest.raises(DownloadError):
        download(
            url="https://example.com/file", output=str(output), quiet=True, resume=True
        )
    assert other_part.read_bytes() == b"BAD"
    (part,) = set(tmp_path.glob("*.gdown.part")) - {other_part}
    assert part.read_bytes() == b"GOO"

    download_session.get.side_effect = [
        build_response(headers={"Content-Length": "6"}, chunks=[b"GOO"]),
        build_response(
            headers={"Content-Length": "3", "Content-Range": "bytes 3-5/6"},
            chunks=[b"D!!"],
        ),
    ]
    download(
        url="https://example.com/file", output=str(output), quiet=True, resume=True
    )
    assert output.read_bytes() == b"GOOD!!"
    assert not part.exists()
    assert other_part.read_bytes() == b"BAD"


def test_download_resume_ignores_part_file_not_written_by_gdown(
    *,
    tmp_path: Path,
    download_session: unittest.mock.Mock,
) -> None:
    unrelated_part = tmp_path / "ubuntu-22.04.iso.part"
    unrelated_part.write_bytes(b"unrelated")
    download_session.get.return_value = build_response(
        headers={
            "Content-Length": "4",
            "Content-Disposition": 'attachment; filename="ubuntu-2"',
        },
        chunks=[b"data"],
    )

    download(
        id="0B9P1L--7Wd2vU3VUVlFnbTgtS2c",
        output=str(tmp_path) + os.sep,
        quiet=True,
        use_cookies=False,
        resume=True,
    )

    assert (tmp_path / "ubuntu-2").read_bytes() == b"data"
    assert unrelated_part.read_bytes() == b"unrelated"


def test_download_feeds_resumed_bytes_to_hasher(
    *,
    tmp_path: Path,
    download_session: unittest.mock.Mock,
) -> None:
    output = tmp_path / "output"
    (tmp_path / "output.partial.gdown.part").write_bytes(b"partial")
    download_session.get.side_effect = [
        build_response(headers={"Content-Length": "11"}, chunks=[b"partial"]),
        build_response(
            headers={"Content-Length": "4", "Content-Range": "bytes 7-10/11"},
            chunks=[b"data"],
        ),
    ]
    hasher = hashlib.sha256()

    download(
        url="https://example.com/file",
        output=str(output),
        quiet=True,
        resume=True,
        hasher=hasher,
    )

    assert hasher.hexdigest() == hashlib.sha256(b"partialdata").hexdigest()


def test_download_fails_when_body_ends_early_for_a_caller_stream(
    *,
    download_session: unittest.mock.Mock,
) -> None:
    output = io.BytesIO()
    download_session.get.return_value = build_response(
        headers={"Content-Length": "10"}, chunks=[b"data"]
    )

    with pytest.raises(DownloadError, match="received 4 bytes"):
        download(url="https://example.com/file", output=output, quiet=True)

    assert not output.closed
    assert output.getvalue() == b"data"


def test_download_fails_when_the_transport_reports_a_broken_body(
    *,
    tmp_path: Path,
    download_session: unittest.mock.Mock,
) -> None:
    output = tmp_path / "output"
    download_session.get.return_value.iter_content.side_effect = (
        requests.exceptions.ChunkedEncodingError("connection broken")
    )

    with pytest.raises(DownloadError, match="received 0 bytes"):
        download(url="https://example.com/file", output=str(output), quiet=True)

    assert not output.exists()


@pytest.mark.parametrize(
    ("headers", "total"),
    [
        ({}, None),
        ({"Content-Length": "not-a-number"}, None),
        ({"Content-Length": "-1"}, None),
        # Content-Length counts the compressed wire bytes, not the decoded ones.
        ({"Content-Length": "10", "Content-Encoding": "gzip"}, None),
        # A transfer encoding makes the client ignore Content-Length.
        ({"Content-Length": "100", "Transfer-Encoding": "chunked"}, None),
    ],
)
def test_download_accepts_body_when_announced_size_is_not_comparable(
    *,
    tmp_path: Path,
    download_session: unittest.mock.Mock,
    headers: dict[str, str],
    total: int | None,
) -> None:
    output = tmp_path / "output"
    download_session.get.return_value = build_response(
        headers=headers, chunks=[b"data"]
    )
    reported: list[tuple[int, int | None]] = []

    download(
        url="https://example.com/file",
        output=str(output),
        quiet=True,
        progress=lambda current, total: reported.append((current, total)),
    )

    assert output.read_bytes() == b"data"
    assert reported == [(4, total)]


@pytest.mark.parametrize("quiet", [False, True])
def test_download_reports_unknown_total_for_compressed_response(
    *, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, quiet: bool
) -> None:
    body = b"spam\n" * 100
    compressed = gzip.compress(body)

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(compressed)))
            self.end_headers()
            self.wfile.write(compressed)

    pbar = unittest.mock.Mock()
    make_pbar = unittest.mock.Mock(return_value=pbar)
    monkeypatch.setattr(sys.modules["gdown.download"].tqdm, "tqdm", make_pbar)
    reported: list[tuple[int, int | None]] = []
    output = tmp_path / "output"
    with http.server.HTTPServer(("127.0.0.1", 0), Handler) as server:
        threading.Thread(target=server.handle_request, daemon=True).start()
        download(
            url=f"http://127.0.0.1:{server.server_port}/",
            output=str(output),
            quiet=quiet,
            use_cookies=False,
            progress=lambda current, total: reported.append((current, total)),
        )

    assert output.read_bytes() == body
    assert reported == [(len(body), None)]
    if quiet:
        make_pbar.assert_not_called()
    else:
        make_pbar.assert_called_once_with(
            total=None, unit="B", initial=0, unit_scale=True
        )
        assert pbar.total is None
        pbar.update.assert_called_once_with(len(body))


def test_download_keeps_part_when_the_connection_closes_early(
    *, tmp_path: Path
) -> None:
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Length", str(2 * CHUNK_SIZE))
            self.end_headers()
            self.wfile.write(b"x" * (CHUNK_SIZE + 1000))

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.handle_request, daemon=True).start()
    output = tmp_path / "output"

    with pytest.raises(DownloadError, match=f"announced {2 * CHUNK_SIZE} bytes"):
        download(
            url=f"http://127.0.0.1:{server.server_port}/",
            output=str(output),
            quiet=True,
        )

    server.server_close()
    assert not output.exists()
    (part,) = tmp_path.glob("output*.gdown.part")
    # How much of the unfinished chunk survives depends on the HTTP client.
    assert len(part.read_bytes()) >= CHUNK_SIZE


def test_download_times_out_when_the_server_stalls(*, tmp_path: Path) -> None:
    released = threading.Event()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Length", str(CHUNK_SIZE))
            self.end_headers()
            released.wait(timeout=30)

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.handle_request, daemon=True).start()
    output = tmp_path / "output"

    try:
        with pytest.raises(requests.exceptions.RequestException, match="timed out"):
            download(
                url=f"http://127.0.0.1:{server.server_port}/",
                output=str(output),
                quiet=True,
                timeout=0.5,
            )
    finally:
        released.set()
        server.server_close()

    assert not output.exists()


def test_import_cookies_from_browser_merges_into_file(
    *, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    # A bare filename has no directory part, which the save path must tolerate.
    cookies_file = "cookies.txt"
    _save_cookies(
        cookies=[build_google_cookie(name="OTHER", value="kept")],
        cookies_file=cookies_file,
    )

    def fake_extractor(
        browser_name: str, *_args: object, **_kwargs: object
    ) -> list[http.cookiejar.Cookie]:
        assert browser_name == "firefox"
        return [
            build_google_cookie(name="SID", value="from-browser"),
            build_google_cookie(name="NID", value="persistent", expires=4102444800),
        ]

    monkeypatch.setattr(
        "gdown._vendor._ytdlp_cookies.extract_cookies_from_browser", fake_extractor
    )

    n_cookies = _import_cookies_from_browser(
        browser="firefox", cookies_file=cookies_file
    )
    assert n_cookies == 2  # noqa: PLR2004
    # A second import must replace, not duplicate, the existing entries.
    _import_cookies_from_browser(browser="firefox", cookies_file=cookies_file)

    assert {(c.name, c.value) for c in _load_cookies(cookies_file=cookies_file)} == {
        ("OTHER", "kept"),
        ("SID", "from-browser"),
        ("NID", "persistent"),
    }
    if os.name != "nt":
        assert oct(os.stat(cookies_file).st_mode & 0o777) == "0o600"


def test_cookie_extraction_logger_prints_once_flagged_warning_once(
    *, capsys: pytest.CaptureFixture[str]
) -> None:
    logger = _CookieExtractionLogger()
    # The vendored Chromium path spells the flag this way and repeats the
    # warning for every cookie it cannot decrypt.
    for _ in range(3):
        logger.warning("cannot decrypt v10 cookies", only_once=True)

    assert capsys.readouterr().err == "warning: cannot decrypt v10 cookies\n"


def test_import_cookies_preserves_saved_session_when_keyring_fails(
    *, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    browser_dir = tmp_path / "google-chrome"
    browser_dir.mkdir()
    with contextlib.closing(sqlite3.connect(browser_dir / "Cookies")) as connection:
        connection.executescript("""
            CREATE TABLE meta (key TEXT, value TEXT);
            INSERT INTO meta VALUES ('version', '24');
            CREATE TABLE cookies (
                host_key TEXT, name TEXT, value TEXT, encrypted_value BLOB,
                path TEXT, expires_utc INTEGER, is_secure INTEGER
            );
        """)
        # Chromium v11 AES-CBC, password "fake-test-password", with the
        # SHA-256 domain prefix and value "synthetic-session-0". With the
        # empty fallback key, upstream incorrectly decrypts this to "".
        encrypted = bytes.fromhex(
            "7631317d9727dcf42640993c7a4cb5470827b2505447ffb2a13eda65c440ce0b1e7ec"
            "6576f2642dc4b97fa9af8b8b08d029110b48cec0cd9cc55496bce5b94a62da87e"
        )
        connection.execute(
            "INSERT INTO cookies VALUES (?, ?, ?, ?, ?, ?, ?)",
            (".google.com", "SID", "", encrypted, "/", 15746918400000000, 1),
        )
        connection.commit()

    cookies_file = tmp_path / "cookies.txt"
    _save_cookies(
        cookies=[build_google_cookie(name="SID", value="existing-good-session")],
        cookies_file=str(cookies_file),
    )
    original = cookies_file.read_bytes()
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "GNOME")
    monkeypatch.setattr(_ytdlp_cookies, "secretstorage", None)

    with pytest.raises(DownloadError, match="secretstorage not available"):
        _import_cookies_from_browser(browser="chrome", cookies_file=str(cookies_file))

    assert cookies_file.read_bytes() == original

    with unittest.mock.patch.object(
        _ytdlp_cookies,
        "_get_gnome_keyring_password",
        return_value=b"fake-test-password",
    ):
        assert (
            _import_cookies_from_browser(
                browser="chrome", cookies_file=str(cookies_file)
            )
            == 1
        )
    assert [
        (c.name, c.value) for c in _load_cookies(cookies_file=str(cookies_file))
    ] == [("SID", "synthetic-session-0")]


def test_import_cookies_from_browser_converts_chromium_expiry(
    *, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cookies_file = str(tmp_path / "cookies.txt")
    # Chromium counts microseconds since 1601; these are 2100-01-01 and
    # 2000-01-01, so the second is expired.
    future = 15746918400000000
    past = 12591158400000000

    def fake_extractor(
        _browser_name: str, *_args: object, **_kwargs: object
    ) -> list[http.cookiejar.Cookie]:
        return [
            build_google_cookie(name="NID", expires=future),
            build_google_cookie(name="OLD", expires=past),
        ]

    monkeypatch.setattr(
        "gdown._vendor._ytdlp_cookies.extract_cookies_from_browser", fake_extractor
    )

    _import_cookies_from_browser(browser="chrome", cookies_file=cookies_file)

    saved = {c.name: c.expires for c in _load_cookies(cookies_file=cookies_file)}
    assert saved == {"NID": 4102444800}


def test_load_cookies_keeps_extension_exported_session_cookies(
    *, tmp_path: Path
) -> None:
    cookies_file = tmp_path / "cookies.txt"
    # Browser extensions write session cookies with an expiry of 0.
    cookies_file.write_text(
        "# Netscape HTTP Cookie File\n"
        ".google.com\tTRUE\t/\tTRUE\t0\tSID\tsession\n"
        ".google.com\tTRUE\t/\tTRUE\t1\tOLD\texpired\n"
    )

    jar = _load_cookies(cookies_file=str(cookies_file))

    assert {c.name for c in jar} == {"SID"}
    assert next(iter(jar)).expires is None


def test_load_cookies_replaces_unreadable_file(*, tmp_path: Path) -> None:
    cookies_file = tmp_path / "cookies.txt"
    cookies_file.write_bytes(b"\x80not a cookies file")

    with pytest.warns(UserWarning, match="Replacing unreadable cookies file"):
        jar = _load_cookies(cookies_file=str(cookies_file))

    assert len(jar) == 0


def test_download_warns_when_cookies_cannot_be_saved(*, tmp_path: Path) -> None:
    mock_response = unittest.mock.Mock()
    mock_response.status_code = 200
    mock_response.headers = {
        "Content-Type": "application/octet-stream",
        "Content-Disposition": 'attachment; filename="test.bin"',
    }
    mock_response.iter_content = lambda **_kwargs: [b"data"]
    mock_response.url = "https://drive.google.com/uc?id=dummy"
    mock_sess = unittest.mock.Mock()
    mock_sess.get.return_value = mock_response
    mock_sess.cookies = []
    unwritable = str(tmp_path / "missing" / "cookies.txt")

    with (
        unittest.mock.patch.object(
            sys.modules["gdown.download"],
            "_get_session",
            return_value=(mock_sess, unwritable),
        ),
        unittest.mock.patch.object(
            sys.modules["gdown.download"],
            "_save_cookies",
            side_effect=OSError("read-only"),
        ),
        pytest.warns(UserWarning, match="Failed to save cookies"),
    ):
        download(id="dummy", output=str(tmp_path / "out"), quiet=True)

    assert (tmp_path / "out").read_bytes() == b"data"


def test_vendored_extractor_reads_firefox_profile(*, tmp_path: Path) -> None:
    connection = sqlite3.connect(tmp_path / "cookies.sqlite")
    connection.executescript(
        """
        PRAGMA user_version = 13;
        CREATE TABLE moz_cookies (
            host TEXT, name TEXT, value TEXT, path TEXT, expiry INTEGER,
            isSecure INTEGER, originAttributes TEXT DEFAULT ''
        );
        INSERT INTO moz_cookies (host, name, value, path, expiry, isSecure)
        VALUES ('.google.com', 'SID', 'from-firefox', '/', 4102444800, 1);
        """
    )
    connection.close()

    jar = extract_cookies_from_browser("firefox", profile=str(tmp_path))

    assert [(c.domain, c.name, c.value) for c in jar] == [
        (".google.com", "SID", "from-firefox")
    ]


def test_get_session_loads_cookies_file(*, tmp_path: Path) -> None:
    cookies_file = tmp_path / "cache" / "cookies.txt"
    _save_cookies(
        cookies=[build_google_cookie(name="SID", value="saved")],
        cookies_file=str(cookies_file),
    )

    sess, used_file = _get_session(
        proxy=None,
        use_cookies=True,
        user_agent="test",
        cookies_file=str(cookies_file),
    )

    assert used_file == str(cookies_file)
    assert sess.cookies.get("SID", domain=".google.com") == "saved"


@pytest.mark.parametrize(
    "mode", ["listing", "existing", "confirmation", "request", "output"]
)
def test_download_closes_resources_before_transfer(
    *,
    tmp_path: Path,
    download_session: unittest.mock.Mock,
    mode: str,
) -> None:
    response = requests.Response()
    response.status_code = 200
    response.headers = {
        "Content-Type": "application/octet-stream",
        "Content-Disposition": 'attachment; filename="file.txt"',
    }
    body = io.BytesIO(b"data")
    response.raw = HTTPResponse(body=body, preload_content=False)
    download_session.get.return_value = response
    output = tmp_path / "output"
    if mode == "existing":
        output.write_bytes(b"existing")
    if mode == "confirmation":
        del response.headers["Content-Disposition"]
    if mode == "request":
        download_session.get.side_effect = requests.ConnectionError("offline")
    if mode == "output":
        output = tmp_path / "missing" / "output"

    expected_error = {
        "confirmation": DownloadError,
        "request": requests.ConnectionError,
        "output": FileNotFoundError,
    }.get(mode)
    with contextlib.ExitStack() as stack:
        if expected_error is not None:
            stack.enter_context(pytest.raises(expected_error))
        download(
            id="file-id",
            output=str(output),
            quiet=True,
            use_cookies=False,
            skip_download=mode == "listing",
            resume=mode == "existing",
        )

    download_session.close.assert_called_once_with()
    if mode != "request":
        assert body.closed
    if mode == "existing":
        assert output.read_bytes() == b"existing"


def test_download_closes_replaced_responses(
    *, tmp_path: Path, download_session: unittest.mock.Mock
) -> None:
    responses = []
    bodies = []
    for status in [500, 200, 206]:
        response = requests.Response()
        response.status_code = status
        response.headers = {
            "Content-Type": "application/octet-stream",
            "Content-Disposition": 'attachment; filename="file.txt"',
        }
        if status == HTTPStatus.PARTIAL_CONTENT:
            response.headers["Content-Range"] = "bytes 7-10/11"
        body = io.BytesIO(b"data")
        response.raw = HTTPResponse(body=body, preload_content=False)
        responses.append(response)
        bodies.append(body)
    responses[0].headers = {"Content-Type": "text/html"}
    responses[0].url = "https://drive.usercontent.google.com/download?id=file-id"

    def get_response(*_args: object, **_kwargs: object) -> requests.Response:
        index = download_session.get.call_count - 1
        if index:
            assert bodies[index - 1].closed
        return responses[index]

    download_session.get.side_effect = get_response
    output = tmp_path / "output"
    (tmp_path / "output.partial.gdown.part").write_bytes(b"partial")
    download(
        id="file-id", output=str(output), resume=True, quiet=True, use_cookies=False
    )
    assert output.read_bytes() == b"partialdata"
    assert all(body.closed for body in bodies)
    download_session.close.assert_called_once_with()


DRIVE_URL: Final[str] = "https://drive.google.com/uc?id=file_id"


def _serve_drive_file(
    *, session: unittest.mock.Mock, name: str, body: bytes = b"server"
) -> None:
    session.get.side_effect = lambda *_args, **_kwargs: build_response(
        headers={
            "Content-Disposition": f'attachment; filename="{name}"',
            "Content-Length": str(len(body)),
        },
        chunks=[body],
    )


@pytest.mark.parametrize("output_kind", ["none", "directory", "separator"])
def test_download_keeps_existing_file_when_server_picks_the_name(
    *,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    download_session: unittest.mock.Mock,
    output_kind: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".bashrc").write_bytes(b"mine")
    _serve_drive_file(session=download_session, name=".bashrc")
    output = {"none": None, "directory": str(tmp_path), "separator": "./"}[output_kind]

    written = download(url=DRIVE_URL, use_cookies=False, output=output, quiet=True)

    assert isinstance(written, str)
    assert Path(written).resolve() == tmp_path / ".bashrc.1"
    assert (tmp_path / ".bashrc").read_bytes() == b"mine"
    assert (tmp_path / ".bashrc.1").read_bytes() == b"server"


def test_download_numbers_each_new_copy(
    *, tmp_path: Path, download_session: unittest.mock.Mock
) -> None:
    _serve_drive_file(session=download_session, name="model.pt")

    written = [
        download(url=DRIVE_URL, use_cookies=False, output=str(tmp_path), quiet=True)
        for _ in range(3)
    ]

    assert written == [
        str(tmp_path / "model.pt"),
        str(tmp_path / "model.pt.1"),
        str(tmp_path / "model.pt.2"),
    ]


def test_download_replaces_server_named_file_with_clobber(
    *, tmp_path: Path, download_session: unittest.mock.Mock
) -> None:
    (tmp_path / "model.pt").write_bytes(b"old")
    _serve_drive_file(session=download_session, name="model.pt")

    written = download(
        url=DRIVE_URL, use_cookies=False, output=str(tmp_path), quiet=True, clobber=True
    )

    assert written == str(tmp_path / "model.pt")
    assert (tmp_path / "model.pt").read_bytes() == b"server"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["model.pt"]


def test_download_replaces_file_the_caller_named(
    *, tmp_path: Path, download_session: unittest.mock.Mock
) -> None:
    output = tmp_path / "model.pt"
    output.write_bytes(b"old")
    _serve_drive_file(session=download_session, name="model.pt")

    written = download(url=DRIVE_URL, use_cookies=False, output=str(output), quiet=True)

    assert written == str(output)
    assert output.read_bytes() == b"server"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["model.pt"]


def test_download_resume_skips_server_named_file_on_disk(
    *, tmp_path: Path, download_session: unittest.mock.Mock
) -> None:
    (tmp_path / "model.pt").write_bytes(b"done")
    _serve_drive_file(session=download_session, name="model.pt")

    written = download(
        url=DRIVE_URL, use_cookies=False, output=str(tmp_path), quiet=True, resume=True
    )

    assert written == str(tmp_path / "model.pt")
    assert (tmp_path / "model.pt").read_bytes() == b"done"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["model.pt"]


def test_download_takes_next_name_when_chosen_one_appears_during_transfer(
    *,
    tmp_path: Path,
    download_session: unittest.mock.Mock,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / "model.pt").write_bytes(b"first")
    _serve_drive_file(session=download_session, name="model.pt")

    def create_chosen_name(_bytes_so_far: int, _bytes_total: int | None) -> None:
        (tmp_path / "model.pt.1").write_bytes(b"racer")

    written = download(
        url=DRIVE_URL,
        use_cookies=False,
        output=str(tmp_path),
        progress=create_chosen_name,
    )

    assert written == str(tmp_path / "model.pt.2")
    assert (tmp_path / "model.pt").read_bytes() == b"first"
    assert (tmp_path / "model.pt.1").read_bytes() == b"racer"
    assert (tmp_path / "model.pt.2").read_bytes() == b"server"
    stderr = capsys.readouterr().err
    assert f"To: {tmp_path / 'model.pt.1'}" in stderr
    assert f"Saved as: {tmp_path / 'model.pt.2'}" in stderr


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges")
def test_download_keeps_dangling_symlink_at_server_name(
    *, tmp_path: Path, download_session: unittest.mock.Mock
) -> None:
    link = tmp_path / "model.pt"
    link.symlink_to(tmp_path / "missing")
    _serve_drive_file(session=download_session, name="model.pt")

    written = download(
        url=DRIVE_URL, use_cookies=False, output=str(tmp_path), quiet=True
    )

    assert written == str(tmp_path / "model.pt.1")
    assert link.is_symlink()
    assert not (tmp_path / "missing").exists()


def test_download_publishes_without_hard_links(
    *,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    download_session: unittest.mock.Mock,
) -> None:
    def link_unsupported(_src: str, _dst: str) -> None:
        raise OSError(errno.ENOTSUP, "Operation not supported")

    monkeypatch.setattr(os, "link", link_unsupported)
    (tmp_path / "model.pt").write_bytes(b"mine")
    _serve_drive_file(session=download_session, name="model.pt")

    written = download(
        url=DRIVE_URL, use_cookies=False, output=str(tmp_path), quiet=True
    )

    assert written == str(tmp_path / "model.pt.1")
    assert (tmp_path / "model.pt").read_bytes() == b"mine"
    assert (tmp_path / "model.pt.1").read_bytes() == b"server"
    assert sorted(path.name for path in tmp_path.iterdir()) == [
        "model.pt",
        "model.pt.1",
    ]


def test_download_keeps_partial_when_publishing_without_hard_links_fails(
    *,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    download_session: unittest.mock.Mock,
) -> None:
    def link_unsupported(_src: str, _dst: str) -> None:
        raise OSError(errno.ENOTSUP, "Operation not supported")

    def replace_fails(_src: str, _dst: str) -> None:
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(os, "link", link_unsupported)
    monkeypatch.setattr(os, "replace", replace_fails)
    _serve_drive_file(session=download_session, name="model.pt")

    with pytest.raises(OSError, match="Input/output error"):
        download(url=DRIVE_URL, use_cookies=False, output=str(tmp_path), quiet=True)

    assert not (tmp_path / "model.pt").exists()
    (partial,) = tmp_path.iterdir()
    assert partial.name.endswith(".part")
    assert partial.read_bytes() == b"server"


def test_download_numbers_server_name_taken_by_a_directory(
    *,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    download_session: unittest.mock.Mock,
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "report.txt").mkdir()
    _serve_drive_file(session=download_session, name="report.txt")

    written = download(url=DRIVE_URL, use_cookies=False, quiet=True)

    assert isinstance(written, str)
    assert Path(written).resolve() == tmp_path / "report.txt.1"
    assert (tmp_path / "report.txt.1").read_bytes() == b"server"
    assert list((tmp_path / "report.txt").iterdir()) == []


@pytest.mark.parametrize(
    "name, numbered",
    [("a" * 255, "a" * 253 + ".1"), ("あ" * 85, "あ" * 84 + ".1")],
    ids=["ascii", "multibyte"],
)
def test_download_numbers_server_name_that_fills_the_name_limit(
    *,
    tmp_path: Path,
    download_session: unittest.mock.Mock,
    name: str,
    numbered: str,
) -> None:
    (tmp_path / name).write_bytes(b"mine")
    _serve_drive_file(session=download_session, name=name)

    written = download(
        url=DRIVE_URL, use_cookies=False, output=str(tmp_path), quiet=True
    )

    assert written == str(tmp_path / numbered)
    assert (tmp_path / numbered).read_bytes() == b"server"
    assert (tmp_path / name).read_bytes() == b"mine"


def test_download_resume_keeps_long_server_names_numbered_alike_apart(
    *, tmp_path: Path, download_session: unittest.mock.Mock
) -> None:
    first = "あ" * 84 + "AB"
    second = "あ" * 84 + "AC"
    (tmp_path / first).mkdir()
    (tmp_path / second).mkdir()

    def serve(*, name: str, length: int, body: bytes) -> None:
        download_session.get.return_value = build_response(
            headers={
                "Content-Disposition": f'attachment; filename="{name}"',
                "Content-Length": str(length),
            },
            chunks=[body],
        )

    serve(name=first, length=10, body=b"FIRST")
    with pytest.raises(DownloadError, match="received 5 bytes"):
        download(url=DRIVE_URL, use_cookies=False, output=str(tmp_path), quiet=True)
    (first_part,) = tmp_path.glob("*.gdown.part")

    serve(name=second, length=6, body=b"SECOND")
    written = download(
        url=DRIVE_URL, use_cookies=False, output=str(tmp_path), quiet=True, resume=True
    )

    assert isinstance(written, str)
    assert Path(written).read_bytes() == b"SECOND"
    assert first_part.read_bytes() == b"FIRST"


def test_download_does_not_promise_resume_when_resume_would_skip(
    *, tmp_path: Path, download_session: unittest.mock.Mock
) -> None:
    (tmp_path / "model.pt").write_bytes(b"mine")
    download_session.get.return_value = build_response(
        headers={
            "Content-Disposition": 'attachment; filename="model.pt"',
            "Content-Length": "10",
        },
        chunks=[b"data"],
    )

    with pytest.raises(DownloadError) as excinfo:
        download(url=DRIVE_URL, use_cookies=False, output=str(tmp_path), quiet=True)

    assert "resume" not in str(excinfo.value)
    assert "--continue" not in str(excinfo.value)

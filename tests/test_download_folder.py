import os.path as osp
import re
import sys
import tempfile
import unittest.mock
from pathlib import Path
from typing import Final

import pytest
import requests

from gdown.download import DEFAULT_USER_AGENT
from gdown.download import GoogleDriveFileToDownload
from gdown.download_folder import _GoogleDriveFile
from gdown.download_folder import _parse_embedded_folder_view
from gdown.download_folder import download_folder
from gdown.exceptions import DownloadError

from .conftest import build_response

here = osp.dirname(osp.abspath(__file__))


@pytest.mark.network
def test_download_folder_google_slides_without_extension(*, tmp_path: Path) -> None:
    # The folder contains a Google Slides file named "gdown" with no extension in
    # Google Drive. Previously, download_folder() passed this extensionless name as
    # the output path to download(), which saved the file without .pptx extension.
    # The fix passes the directory instead, letting download() resolve the filename
    # (including extension) from the Content-Disposition header.
    url = "https://drive.google.com/drive/folders/12zxlvJtuHFV6awc3AINaNHnfvRttPv0i"
    files = download_folder(url=url, output=str(tmp_path), quiet=True)
    assert len(files) == 1
    assert isinstance(files[0], str)
    assert files[0].endswith(".pptx")


def _make_folder_root(*, name: str, child_names: list[str]) -> _GoogleDriveFile:
    return _GoogleDriveFile(
        id="root_id",
        name=name,
        type=_GoogleDriveFile.TYPE_FOLDER,
        children=[
            _GoogleDriveFile(
                id=f"child_{index}",
                name=child_name,
                type="text/plain",
            )
            for index, child_name in enumerate(child_names)
        ],
    )


def test_root_folder_name_path_traversal_is_sanitized(*, tmp_path: Path) -> None:
    root = _make_folder_root(name="../../evil", child_names=["safe_file.txt"])
    output_dir = str(tmp_path) + osp.sep

    with unittest.mock.patch.object(
        sys.modules["gdown.download_folder"],
        "_download_and_parse_google_drive_link",
        return_value=root,
    ):
        files = download_folder(
            url="https://drive.google.com/drive/folders/dummy",
            output=output_dir,
            skip_download=True,
            quiet=True,
        )

    for file in files:
        assert not isinstance(file, str)
        resolved = osp.realpath(file.local_path)
        assert resolved.startswith(osp.realpath(output_dir))


def test_download_folder_lists_every_failed_file(*, tmp_path: Path) -> None:
    root = _make_folder_root(name="folder", child_names=["first.txt", "second.txt"])
    first_path = tmp_path / "folder" / "first.txt"
    second_path = tmp_path / "folder" / "second.txt"

    with (
        unittest.mock.patch.object(
            sys.modules["gdown.download_folder"],
            "_download_and_parse_google_drive_link",
            return_value=root,
        ),
        unittest.mock.patch.object(
            sys.modules["gdown.download_folder"],
            "download",
            side_effect=[DownloadError("first error"), DownloadError("second error")],
        ),
        pytest.raises(DownloadError) as exc_info,
    ):
        download_folder(
            url="https://drive.google.com/drive/folders/dummy",
            output=str(tmp_path) + osp.sep,
            quiet=True,
        )

    assert str(first_path) in str(exc_info.value)
    assert str(second_path) in str(exc_info.value)


def test_download_folder_does_not_catch_other_errors(*, tmp_path: Path) -> None:
    root = _make_folder_root(name="folder", child_names=["first.txt", "second.txt"])

    with (
        unittest.mock.patch.object(
            sys.modules["gdown.download_folder"],
            "_download_and_parse_google_drive_link",
            return_value=root,
        ),
        unittest.mock.patch.object(
            sys.modules["gdown.download_folder"],
            "download",
            side_effect=OSError("disk full"),
        ) as mock_download,
        pytest.raises(OSError, match="disk full"),
    ):
        download_folder(
            url="https://drive.google.com/drive/folders/dummy",
            output=str(tmp_path) + osp.sep,
            quiet=True,
        )

    mock_download.assert_called_once()


def test_download_folder_returns_every_file_after_success(
    *, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _make_folder_root(name="folder", child_names=["first.txt", "second.txt"])
    downloaded_paths = [str(tmp_path / name) for name in ("first.txt", "second.txt")]

    with (
        unittest.mock.patch.object(
            sys.modules["gdown.download_folder"],
            "_download_and_parse_google_drive_link",
            return_value=root,
        ),
        unittest.mock.patch.object(
            sys.modules["gdown.download_folder"],
            "download",
            side_effect=downloaded_paths,
        ),
    ):
        files = download_folder(
            url="https://drive.google.com/drive/folders/dummy",
            output=str(tmp_path) + osp.sep,
            quiet=False,
        )

    assert files == downloaded_paths
    assert "Download completed\n" in capsys.readouterr().err


def test_download_folder_closes_session_when_parsing_raises() -> None:
    session = unittest.mock.Mock()

    with (
        unittest.mock.patch.object(
            sys.modules["gdown.download_folder"],
            "_get_session",
            return_value=(session, "cookies.txt"),
        ),
        unittest.mock.patch.object(
            sys.modules["gdown.download_folder"],
            "_download_and_parse_google_drive_link",
            side_effect=DownloadError("parse failed"),
        ),
        pytest.raises(DownloadError, match="parse failed"),
    ):
        download_folder(id="folder_id", quiet=True)

    session.close.assert_called_once_with()


def test_download_folder_parses_id_before_url_suffix(*, tmp_path: Path) -> None:
    folder_id = "1uUbx_lRLLE9O4WnI8TS77dUOJw_DjljV"

    with unittest.mock.patch.object(
        sys.modules["gdown.download_folder"],
        "_download_and_parse_google_drive_link",
        return_value=_make_folder_root(name="folder", child_names=["file.txt"]),
    ) as parse_folder:
        download_folder(
            url=f"https://drive.google.com/drive/folders/{folder_id}/view",
            output=str(tmp_path),
            quiet=True,
            skip_download=True,
        )

    assert parse_folder.call_args.kwargs["folder_id"] == folder_id


def test_parse_embedded_folder_view() -> None:
    html_file = osp.join(here, "data/embedded-folder-view-sample.html")
    with open(html_file) as f:
        content = f.read()

    mock_response = unittest.mock.Mock()
    mock_response.status_code = 200
    mock_response.text = content

    mock_sess = unittest.mock.Mock()
    mock_sess.get.return_value = mock_response

    TIMEOUT: Final = 1.5
    result = _parse_embedded_folder_view(
        sess=mock_sess, folder_id="test_folder_id", verify=True, timeout=TIMEOUT
    )

    assert mock_sess.get.call_args.kwargs["timeout"] == TIMEOUT
    assert result is not None
    folder_name, children = result
    assert folder_name == "files_100"
    ids = [r[0] for r in children]
    names = [r[1] for r in children]
    types = [r[2] for r in children]

    assert ids == [
        "108RHF3bQb6dgOByv_KMGzHuktJOwU_jL",
        "1Sul7bhaimPjncS2GE73nVloSPQbtyzu-",
        "1xYz2AbCdEfGhIjKlMnOpQrStUvWxYz3A",
        "1DocAbCdEfGhIjKlMnOpQrStUvWxYz3A",
        "1SheetCdEfGhIjKlMnOpQrStUvWxYz3A",
        "1SlidesdEfGhIjKlMnOpQrStUvWxYz3A",
        "1FormAbCdEfGhIjKlMnOpQrStUvWxYz3A",
        "1aMZqPaU03E7XOQNXtjSCdguRHBaIQ82m",
    ]
    assert names == [
        "file_00.txt",
        "file_01.txt",
        "photo.jpg",
        "report.v2",
        "budget",
        "slides",
        "survey",
        "subfolder",
    ]
    assert types == [
        "application/octet-stream",
        "application/octet-stream",
        "application/octet-stream",
        _GoogleDriveFile.TYPE_DOCUMENT,
        _GoogleDriveFile.TYPE_SPREADSHEET,
        _GoogleDriveFile.TYPE_PRESENTATION,
        "application/vnd.google-apps.form",
        _GoogleDriveFile.TYPE_FOLDER,
    ]


def test_parse_embedded_folder_view_http_error() -> None:
    mock_response = unittest.mock.Mock()
    mock_response.status_code = 404

    mock_sess = unittest.mock.Mock()
    mock_sess.get.return_value = mock_response

    with pytest.raises(DownloadError, match="status code 404"):
        _parse_embedded_folder_view(
            sess=mock_sess, folder_id="nonexistent", verify=True, timeout=None
        )


def test_parse_embedded_folder_view_malformed_html() -> None:
    mock_response = unittest.mock.Mock()
    mock_response.status_code = 200
    mock_response.text = "<html><body>no title</body></html>"

    mock_sess = unittest.mock.Mock()
    mock_sess.get.return_value = mock_response

    with pytest.raises(DownloadError, match="page structure may have changed"):
        _parse_embedded_folder_view(
            sess=mock_sess, folder_id="test", verify=True, timeout=None
        )


@pytest.mark.parametrize(
    ("drive_name", "export_name", "child_type"),
    [
        ("report.v2", "report.v2.pptx", _GoogleDriveFile.TYPE_PRESENTATION),
        ("notes", "notes.docx", _GoogleDriveFile.TYPE_DOCUMENT),
    ],
)
def test_download_folder_uses_google_native_export_filename(
    *, tmp_path: Path, drive_name: str, export_name: str, child_type: str
) -> None:
    root = _make_folder_root(name="folder", child_names=[drive_name])
    root.children[0].type = child_type
    response = build_response(
        headers={"Content-Disposition": f'attachment; filename="{export_name}"'},
        chunks=[b"export"],
    )

    with (
        unittest.mock.patch.object(
            sys.modules["gdown.download_folder"],
            "_download_and_parse_google_drive_link",
            return_value=root,
        ),
        unittest.mock.patch("requests.sessions.Session.get", return_value=response),
    ):
        files = download_folder(
            id="root_id", output=str(tmp_path), quiet=True, use_cookies=False
        )

    export_path = tmp_path / export_name
    assert files == [str(export_path)]
    assert export_path.read_bytes() == b"export"
    assert not (tmp_path / drive_name).exists()


def test_download_folder_keeps_ordinary_drive_filename(*, tmp_path: Path) -> None:
    root = _make_folder_root(name="folder", child_names=["photo.jpg"])
    response = build_response(
        headers={"Content-Disposition": 'attachment; filename="renamed.jpg"'},
        chunks=[b"photo"],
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
        files = download_folder(
            id="root_id", output=str(tmp_path), quiet=True, use_cookies=False
        )

    photo_path = tmp_path / "photo.jpg"
    assert files == [str(photo_path)]
    assert photo_path.read_bytes() == b"photo"
    assert get.call_count == 1


@pytest.mark.parametrize("windows_names", [False, True])
@pytest.mark.parametrize(
    "child_type", ["text/plain", _GoogleDriveFile.TYPE_PRESENTATION]
)
def test_download_folder_lists_and_writes_nested_file(
    *, tmp_path: Path, windows_names: bool, child_type: str
) -> None:
    root_name = ":ROOT" if windows_names else "folder"
    sub_name = ":RE PART 1" if windows_names else "sub"
    drive_name = "report:1" if windows_names else "report.v2"
    extension = ".pptx" if child_type == _GoogleDriveFile.TYPE_PRESENTATION else ".txt"
    response_name = drive_name + extension
    root = _GoogleDriveFile(
        id="root_id",
        name=root_name,
        type=_GoogleDriveFile.TYPE_FOLDER,
        children=[
            _GoogleDriveFile(
                id="sub_id",
                name=sub_name,
                type=_GoogleDriveFile.TYPE_FOLDER,
                children=[
                    _GoogleDriveFile(
                        id="native_id",
                        name=drive_name if extension == ".pptx" else response_name,
                        type=child_type,
                    )
                ],
            )
        ],
    )
    responses = [
        build_response(
            headers={"Content-Disposition": f'attachment; filename="{response_name}"'},
            chunks=[b"export"],
        )
        for _ in range(2)
    ]

    with (
        unittest.mock.patch("sys.platform", "win32" if windows_names else sys.platform),
        unittest.mock.patch.object(
            sys.modules["gdown.download_folder"],
            "_download_and_parse_google_drive_link",
            return_value=root,
        ),
        unittest.mock.patch("requests.sessions.Session.get", side_effect=responses),
    ):
        listing = download_folder(
            id="root_id",
            output=str(tmp_path) + osp.sep,
            quiet=True,
            use_cookies=False,
            skip_download=True,
        )
        files = download_folder(
            id="root_id", output=str(tmp_path) + osp.sep, quiet=True, use_cookies=False
        )

    local_root = "_ROOT" if windows_names else root_name
    local_sub = "_RE PART 1" if windows_names else sub_name
    local_name = response_name.replace(":", "_") if windows_names else response_name
    export_path = tmp_path / local_root / local_sub / local_name
    listing_file = listing[0]
    assert not isinstance(listing_file, str)
    assert listing_file.id == "native_id"
    assert listing_file.path == osp.join(local_sub, local_name)
    assert listing_file.local_path == str(export_path)
    assert files == [str(export_path)]
    assert export_path.read_bytes() == b"export"


def test_download_folder_keeps_both_when_google_native_export_name_is_taken(
    *, tmp_path: Path
) -> None:
    root = _make_folder_root(name="folder", child_names=["report.v2"])
    root.children[0].type = _GoogleDriveFile.TYPE_PRESENTATION
    response = build_response(
        headers={"Content-Disposition": 'attachment; filename="report.v2.pptx"'},
        chunks=[b"export"],
    )

    with (
        unittest.mock.patch.object(
            sys.modules["gdown.download_folder"],
            "_download_and_parse_google_drive_link",
            return_value=root,
        ),
        unittest.mock.patch("requests.sessions.Session.get", return_value=response),
    ):
        first_files = download_folder(
            id="root_id", output=str(tmp_path), quiet=True, use_cookies=False
        )
        repeated_files = download_folder(
            id="root_id", output=str(tmp_path), quiet=True, use_cookies=False
        )

    export_path = tmp_path / "report.v2.pptx"
    repeated_path = tmp_path / "report.v2.pptx.1"
    assert first_files == [str(export_path)]
    assert repeated_files == [str(repeated_path)]
    assert export_path.read_bytes() == b"export"
    assert repeated_path.read_bytes() == b"export"
    assert sorted(path.name for path in tmp_path.iterdir()) == [
        "report.v2.pptx",
        "report.v2.pptx.1",
    ]


def test_download_folder_resumes_google_native_export_filename(
    *, tmp_path: Path
) -> None:
    root = _make_folder_root(name="folder", child_names=["report.v2"])
    root.children[0].type = _GoogleDriveFile.TYPE_PRESENTATION
    truncated_response = build_response(
        headers={
            "Content-Disposition": 'attachment; filename="report.v2.pptx"',
            "Content-Length": "10",
        },
        chunks=[b"data"],
    )

    def get_response(
        _url: str, *, headers: dict[str, str] | None = None, **_kwargs: object
    ) -> unittest.mock.Mock:
        if headers is None:
            return truncated_response
        assert headers == {"Range": "bytes=4-"}
        return build_response(
            headers={"Content-Length": "6", "Content-Range": "bytes 4-9/10"},
            chunks=[b"123456"],
        )

    with (
        unittest.mock.patch.object(
            sys.modules["gdown.download_folder"],
            "_download_and_parse_google_drive_link",
            return_value=root,
        ),
        unittest.mock.patch("requests.sessions.Session.get", side_effect=get_response),
    ):
        with pytest.raises(DownloadError, match="Failed to download"):
            download_folder(
                id="root_id", output=str(tmp_path), quiet=True, use_cookies=False
            )

        (part,) = tmp_path.glob("report.v2.pptx*.gdown.part")
        files = download_folder(
            id="root_id",
            output=str(tmp_path),
            quiet=True,
            use_cookies=False,
            resume=True,
        )

    export_path = tmp_path / "report.v2.pptx"
    assert files == [str(export_path)]
    assert export_path.read_bytes() == b"data123456"
    assert not part.exists()
    assert not (tmp_path / "report.v2").exists()


def test_download_folder_passes_timeout_to_each_file(*, tmp_path: Path) -> None:
    TIMEOUT: Final = 1.5
    root = _make_folder_root(name="folder", child_names=["first.txt"])
    download_mock = unittest.mock.Mock(return_value=str(tmp_path / "first.txt"))

    with (
        unittest.mock.patch.object(
            sys.modules["gdown.download_folder"],
            "_download_and_parse_google_drive_link",
            return_value=root,
        ),
        unittest.mock.patch.object(
            sys.modules["gdown.download_folder"], "download", download_mock
        ),
    ):
        download_folder(
            id="root_id",
            output=str(tmp_path),
            quiet=True,
            use_cookies=False,
            timeout=TIMEOUT,
        )

    assert download_mock.call_args.kwargs["timeout"] == TIMEOUT


@pytest.mark.network
def test_download_folder_dry_run() -> None:
    EXPECTED_FILE_COUNT: Final = 6
    url = "https://drive.google.com/drive/folders/1KpLl_1tcK0eeehzN980zbG-3M2nhbVks"
    tmp_dir = tempfile.mkdtemp()
    files = download_folder(url=url, output=tmp_dir, skip_download=True)
    assert len(files) == EXPECTED_FILE_COUNT
    for file in files:
        assert hasattr(file, "id")
        assert hasattr(file, "path")
        assert hasattr(file, "local_path")


@pytest.mark.parametrize("quiet", [False, True])
def test_download_folder_continues_after_truncation_then_resumes(
    *, tmp_path: Path, capsys: pytest.CaptureFixture[str], quiet: bool
) -> None:
    root = _make_folder_root(name="folder", child_names=["first.txt", "second.txt"])
    first_path = tmp_path / "first.txt"
    second_path = tmp_path / "second.txt"
    responses = {
        "child_0": build_response(
            headers={
                "Content-Disposition": 'attachment; filename="first.txt"',
                "Content-Length": "10",
            },
            chunks=[b"data"],
        ),
        "child_1": build_response(
            headers={
                "Content-Disposition": 'attachment; filename="second.txt"',
                "Content-Length": "6",
            },
            chunks=[b"second"],
        ),
    }

    def get_response(
        url: str, *, headers: dict[str, str] | None = None, **_kwargs: object
    ) -> unittest.mock.Mock:
        if headers is not None:
            assert headers == {"Range": "bytes=4-"}
            return build_response(
                headers={"Content-Length": "6", "Content-Range": "bytes 4-9/10"},
                chunks=[b"123456"],
            )
        file_id = url.rsplit("=", 1)[1]
        if file_id == "child_1" and not second_path.exists():
            stderr = capsys.readouterr().err
            if quiet:
                assert stderr == ""
            else:
                assert (
                    f"Failed to download {first_path}: Download is incomplete" in stderr
                )
                assert "received 4 bytes" in stderr
                assert "Download completed" not in stderr
        return responses[file_id]

    with (
        unittest.mock.patch.object(
            sys.modules["gdown.download_folder"],
            "_download_and_parse_google_drive_link",
            return_value=root,
        ),
        unittest.mock.patch("requests.sessions.Session.get", side_effect=get_response),
    ):
        with pytest.raises(DownloadError, match=re.escape(str(first_path))):
            download_folder(
                id="root_id", output=str(tmp_path), quiet=quiet, use_cookies=False
            )

        stderr = capsys.readouterr().err
        assert "Download completed" not in stderr
        if quiet:
            assert stderr == ""
        assert not first_path.exists()
        (part,) = tmp_path.glob("first.txt*.gdown.part")
        assert part.read_bytes() == b"data"
        assert second_path.read_bytes() == b"second"

        responses["child_1"].iter_content.side_effect = AssertionError(
            "Completed files must not be downloaded again"
        )
        files = download_folder(
            id="root_id",
            output=str(tmp_path),
            quiet=quiet,
            use_cookies=False,
            resume=True,
        )

    assert files == [str(first_path), str(second_path)]
    assert first_path.read_bytes() == b"data123456"
    assert second_path.read_bytes() == b"second"
    assert not part.exists()
    stderr = capsys.readouterr().err
    if quiet:
        assert stderr == ""
    else:
        assert "Download completed\n" in stderr


@pytest.mark.parametrize("user_agent", [None, "custom-agent"])
def test_download_folder_preserves_user_agent(
    *, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, user_agent: str | None
) -> None:
    agents = []
    file_id = "x" * 25

    def get_response(
        session: requests.Session, url: str, **_kwargs: object
    ) -> unittest.mock.Mock:
        agents.append(session.headers["User-Agent"])
        if "embeddedfolderview" in url:
            response = unittest.mock.Mock()
            response.status_code = 200
            response.text = (
                "<title>folder</title>"
                f'<a href="https://drive.google.com/file/d/{file_id}/view">file.txt</a>'
            )
            return response
        return build_response(
            headers={"Content-Disposition": 'attachment; filename="file.txt"'},
            chunks=[b"data"],
        )

    monkeypatch.setattr(requests.Session, "get", get_response)
    files = download_folder(
        id="folder-id",
        output=str(tmp_path),
        quiet=True,
        use_cookies=False,
        user_agent=user_agent,
    )
    assert files == [str(tmp_path / "file.txt")]
    assert (tmp_path / "file.txt").read_bytes() == b"data"
    if user_agent is None:
        assert agents == [DEFAULT_USER_AGENT, DEFAULT_USER_AGENT]
    else:
        assert agents == [user_agent, user_agent]


def _download_over_existing_ssh_dir(
    *,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    output: str | None = None,
    resume: bool = False,
    clobber: bool = False,
    skip_download: bool = False,
) -> list[str] | list[GoogleDriveFileToDownload]:
    root = _make_folder_root(name=".ssh", child_names=["authorized_keys"])
    keys_path = tmp_path / ".ssh" / "authorized_keys"
    keys_path.parent.mkdir()
    keys_path.write_bytes(b"local")
    monkeypatch.chdir(tmp_path)

    with (
        unittest.mock.patch.object(
            sys.modules["gdown.download_folder"],
            "_download_and_parse_google_drive_link",
            return_value=root,
        ),
        unittest.mock.patch(
            "requests.sessions.Session.get",
            return_value=build_response(
                headers={
                    "Content-Disposition": 'attachment; filename="authorized_keys"'
                },
                chunks=[b"remote"],
            ),
        ),
    ):
        return download_folder(
            id="root_id",
            output=output,
            quiet=True,
            use_cookies=False,
            resume=resume,
            clobber=clobber,
            skip_download=skip_download,
        )


@pytest.mark.parametrize("separator", [None, *filter(None, (osp.sep, osp.altsep))])
def test_download_folder_refuses_existing_server_named_root(
    *, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, separator: str | None
) -> None:
    with pytest.raises(DownloadError, match="already exists"):
        _download_over_existing_ssh_dir(
            tmp_path=tmp_path,
            monkeypatch=monkeypatch,
            output=None if separator is None else str(tmp_path) + separator,
        )

    assert (tmp_path / ".ssh" / "authorized_keys").read_bytes() == b"local"


@pytest.mark.parametrize(
    ("output", "resume", "clobber", "content"),
    [
        (None, True, False, b"local"),
        (None, False, True, b"remote"),
        (".ssh", True, False, b"local"),
        (".ssh", False, True, b"remote"),
    ],
)
def test_download_folder_merges_into_existing_root_when_asked(
    *,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    output: str | None,
    resume: bool,
    clobber: bool,
    content: bytes,
) -> None:
    (file,) = _download_over_existing_ssh_dir(
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        output=output,
        resume=resume,
        clobber=clobber,
    )

    assert isinstance(file, str)
    assert Path(file).read_bytes() == content
    assert (tmp_path / ".ssh" / "authorized_keys").read_bytes() == content


def test_download_folder_numbers_a_taken_name_in_an_output_directory(
    *, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _make_folder_root(name=".ssh", child_names=["authorized_keys", "config"])
    keys_path = tmp_path / ".ssh" / "authorized_keys"
    keys_path.parent.mkdir()
    keys_path.write_bytes(b"local")
    (tmp_path / ".ssh" / "authorized_keys.1").write_bytes(b"older")
    monkeypatch.chdir(tmp_path)

    with (
        unittest.mock.patch.object(
            sys.modules["gdown.download_folder"],
            "_download_and_parse_google_drive_link",
            return_value=root,
        ),
        unittest.mock.patch(
            "requests.sessions.Session.get",
            return_value=build_response(
                headers={
                    "Content-Disposition": 'attachment; filename="authorized_keys"'
                },
                chunks=[b"remote"],
            ),
        ),
    ):
        files = download_folder(
            id="root_id",
            output=".ssh",
            quiet=True,
            use_cookies=False,
        )

    assert [Path(file) for file in files] == [
        Path(".ssh") / "authorized_keys.2",
        Path(".ssh") / "config",
    ]
    assert (tmp_path / ".ssh" / "authorized_keys.2").read_bytes() == b"remote"
    assert (tmp_path / ".ssh" / "config").read_bytes() == b"remote"
    assert keys_path.read_bytes() == b"local"
    assert (tmp_path / ".ssh" / "authorized_keys.1").read_bytes() == b"older"


def test_download_folder_lists_existing_server_named_root(
    *, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (listed,) = _download_over_existing_ssh_dir(
        tmp_path=tmp_path, monkeypatch=monkeypatch, skip_download=True
    )

    assert not isinstance(listed, str)
    assert listed.path == "authorized_keys"
    assert (tmp_path / ".ssh" / "authorized_keys").read_bytes() == b"local"

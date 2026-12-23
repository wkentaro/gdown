from gdown.parse_url import _parse_google_drive_folder_id
from gdown.parse_url import parse_url

from .conftest import GITHUB_RELEASE_URL


def test_parse_url_non_gdrive() -> None:
    assert parse_url(GITHUB_RELEASE_URL) == (None, False)


def test_parse_google_drive_folder_id() -> None:
    folder_id = "1uUbx_lRLLE9O4WnI8TS77dUOJw_DjljV"

    assert (
        _parse_google_drive_folder_id(
            url=f"https://drive.google.com/drive/folders/{folder_id}?usp=sharing"
        )
        == folder_id
    )
    assert (
        _parse_google_drive_folder_id(
            url=f"https://drive.google.com/drive/u/0/folders/{folder_id}"
        )
        == folder_id
    )
    assert (
        _parse_google_drive_folder_id(
            url=f"https://drive.google.com/drive/u/1/folders/{folder_id}?usp=sharing"
        )
        == folder_id
    )
    assert (
        _parse_google_drive_folder_id(
            url=f"https://drive.google.com/file/d/{folder_id}/view"
        )
        is None
    )


def test_parse_url() -> None:
    file_id = "0B_NiLAzvehC9R2stRmQyM3ZiVjQ"

    urls = [
        (
            f"https://drive.google.com/open?id={file_id}",
            (file_id, False),
        ),
        (
            f"https://drive.google.com/uc?id={file_id}",
            (file_id, True),
        ),
        (
            f"https://drive.google.com/file/d/{file_id}/view?usp=sharing",
            (file_id, False),
        ),
        (
            "https://drive.google.com/a/jsk.imi.i.u-tokyo.ac.jp/uc?id={}&export=download".format(  # NOQA
                file_id
            ),
            (file_id, True),
        ),
        (
            f"https://drive.google.com/file/u/0/d/{file_id}/view?usp=sharing",
            (file_id, False),
        ),
        (
            f"https://docs.google.com/document/d/{file_id}/edit",
            (file_id, False),
        ),
        (
            f"https://docs.google.com/document/u/0/d/{file_id}/edit",
            (file_id, False),
        ),
        (
            f"https://docs.google.com/spreadsheets/d/{file_id}/edit",
            (file_id, False),
        ),
        (
            f"https://docs.google.com/spreadsheets/u/0/d/{file_id}/edit",
            (file_id, False),
        ),
        (
            f"https://docs.google.com/presentation/d/{file_id}/edit",
            (file_id, False),
        ),
        (
            f"https://docs.google.com/presentation/u/0/d/{file_id}/htmlview",
            (file_id, False),
        ),
        (
            f"https://drive.google.com/file/d/{file_id}",
            (file_id, False),
        ),
        (
            f"https://drive.google.com/file/d/{file_id}/",
            (file_id, False),
        ),
        (
            f"https://drive.google.com/file/d/{file_id}/preview",
            (file_id, False),
        ),
        (
            f"https://drive.google.com/file/u/0/d/{file_id}",
            (file_id, False),
        ),
        (
            f"https://drive.google.com/file/u/0/d/{file_id}/preview?usp=sharing",
            (file_id, False),
        ),
        (
            "https://drive.google.com/file/d/",
            (None, False),
        ),
        (
            f"https://drive.google.com/file/d/{file_id}/unsupported",
            (None, False),
        ),
    ]

    for url, expected in urls:
        assert parse_url(url=url) == expected

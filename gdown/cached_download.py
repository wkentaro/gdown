from __future__ import annotations

import hashlib
import os
import os.path as osp
import sys
import tempfile
import threading
from collections.abc import Callable
from typing import Final
from typing import TypedDict

if sys.version_info >= (3, 12):
    from typing import Unpack
else:
    from typing_extensions import Unpack

import filelock

from ._cancellation import _check_cancelled
from .download import download


class _DownloadKwargs(TypedDict, total=False):
    proxy: str | None
    speed: float | None
    use_cookies: bool
    verify: bool | str
    id: str | None
    resume: bool
    retries: int
    format: str | None
    user_agent: str | None
    progress: Callable[[int, int | None], None] | None
    timeout: float | tuple[float, float] | None
    cancel: threading.Event | None


cache_root = osp.join(osp.expanduser("~"), ".cache/gdown")


# Parameters remain positional-or-keyword for backward compatibility.
def cached_download(
    url: str | None = None,
    path: str | None = None,
    quiet: bool = False,  # noqa: FBT001, FBT002
    postprocess: Callable[[str], object] | None = None,
    hash: str | None = None,
    **kwargs: Unpack[_DownloadKwargs],
) -> str:  # noqa: GR005 -- public API accepts both call styles
    """Cached download from URL.

    Parameters
    ----------
    url:
        URL. Google Drive URL is also supported.
    path:
        Output filename. Default is a file in `~/.cache/gdown` named
        after the URL.
    quiet:
        Suppress terminal output. Default is False.
    postprocess:
        Function called with filename as postprocess.
    hash:
        Hash value of file in the format of {algorithm}:{hash_value}
        such as sha256:abcdef.... Supported algorithms: md5, sha1, sha256, sha512.
    kwargs:
        Keyword arguments to be passed to `download`, including `cancel`.
        An already-set cancellation event takes precedence over a cache hit.
        Cancellation removes staging files and leaves the final path untouched.

    Returns
    -------
    path:
        Output filename.

    Raises
    ------
    ValueError
        If url is not specified when path is not specified.
    DownloadError
        If the download fails.
    DownloadCancelled
        If cancellation is requested before final-file publication. Not retried.
    """
    cancel = kwargs.get("cancel")
    _check_cancelled(cancel=cancel)
    if path is None:
        if url is None:
            raise ValueError("url must be specified when path is not specified")
        path = (
            url.replace("/", "-SLASH-")
            .replace(":", "-COLON-")
            .replace("=", "-EQUAL-")
            .replace("?", "-QUESTION-")
        )
        if osp.basename(path) != path or path in ("", ".", ".."):
            path = hashlib.sha256(url.encode()).hexdigest()
        path = osp.join(cache_root, path)

    # check existence
    if osp.exists(path) and not hash:
        if not quiet:
            print(f"File exists: {path}", file=sys.stderr)
        return path
    elif osp.exists(path) and hash:
        try:
            _assert_filehash(path=path, hash=hash)
            _check_cancelled(cancel=cancel)
            return path
        except AssertionError as e:
            print(e, file=sys.stderr)

    # download
    lock_path = osp.join(cache_root, "_dl_lock")
    try:
        os.makedirs(osp.dirname(path))
    except OSError:
        pass
    os.makedirs(cache_root, exist_ok=True)
    # Keep publication on one filesystem, even when the cache is on another.
    # Hide staging and name it after its file so a killed download's leftover
    # is recognizable. Cap the name to stay within NAME_MAX.
    with tempfile.TemporaryDirectory(
        prefix=f".{osp.basename(path)[:32]}.",
        suffix=".gdown",
        dir=osp.dirname(path) or ".",
    ) as temp_root:
        temp_path = osp.join(temp_root, "dl")

        log_message_hash = f"Hash: {hash}\n" if hash else ""
        hasher = _new_hasher(hash=hash) if hash else None
        download(
            url=url,
            output=temp_path,
            quiet=quiet,
            log_messages={
                "start": f"Cached downloading...\n{log_message_hash}",
                "output": f"To: {path}\n",
            },
            hasher=hasher,
            **kwargs,
        )
        if hasher is not None:
            assert hash is not None
            _assert_hash(hash_actual=_format_hash(hasher=hasher), hash=hash)
        with filelock.FileLock(lock_path):
            _check_cancelled(cancel=cancel)
            os.replace(temp_path, path)

    # postprocess
    if postprocess is not None:
        postprocess(path)

    return path


def _compute_filehash(*, path: str, algorithm: str) -> str:
    BLOCKSIZE: Final = 65536

    hasher = hashlib.new(algorithm)
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(BLOCKSIZE), b""):
            hasher.update(block)
    return _format_hash(hasher=hasher)


def _new_hasher(*, hash: str) -> hashlib._Hash:
    if ":" not in hash:
        raise ValueError(
            f"Invalid hash: {hash}. "
            "Hash must be in the format of {algorithm}:{hash_value}."
        )
    algorithm = hash.split(":")[0]
    if algorithm not in hashlib.algorithms_guaranteed:
        raise ValueError(
            f"Unsupported hash algorithm: {algorithm}. "
            f"Supported algorithms: {hashlib.algorithms_guaranteed}"
        )
    return hashlib.new(algorithm)


def _format_hash(*, hasher: hashlib._Hash) -> str:
    return f"{hasher.name}:{hasher.hexdigest()}"


def _assert_hash(*, hash_actual: str, hash: str) -> None:
    if hash_actual != hash.lower():
        raise AssertionError(
            f"File hash doesn't match:\nactual: {hash_actual}\nexpected: {hash}"
        )


def _assert_filehash(*, path: str, hash: str) -> None:
    hasher = _new_hasher(hash=hash)
    _assert_hash(
        hash_actual=_compute_filehash(path=path, algorithm=hasher.name), hash=hash
    )

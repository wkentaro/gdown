import os
import os.path as osp
import sys
import tarfile
import zipfile
from typing import Literal

_TarReadMode = Literal["r", "r:gz", "r:bz2"]


def _is_within_directory(*, directory: str, target: str) -> bool:
    abs_directory = osp.realpath(directory)
    abs_target = osp.realpath(target)
    return abs_target.startswith(abs_directory + os.sep) or abs_target == abs_directory


def _existing_targets(*, to: str, members: list[tuple[str, bool]]) -> list[str]:
    # A directory member may reuse an existing directory, but a file member
    # replaces whatever holds its path, so every existing path is a conflict.
    targets = []
    for name, is_directory in members:
        target = osp.join(to, name)
        if not osp.lexists(target):
            continue
        if is_directory and osp.isdir(target):
            continue
        targets.append(target)
    return targets


def _check_no_existing_targets(
    *, path: str, to: str, members: list[tuple[str, bool]], clobber: bool
) -> None:
    if clobber:
        return
    targets = _existing_targets(to=to, members=members)
    if not targets:
        return
    count = len(targets)
    lines = [
        f"Refusing to extract '{path}' over {count} existing "
        f"{'path' if count == 1 else 'paths'} in '{to}':",
        "",
        *(f"\t{target}" for target in targets),
        "",
        "Extract into a new directory, or pass clobber=True to replace them.",
    ]
    raise FileExistsError("\n".join(lines))


def extractall(
    path: str,
    to: str | None = None,
    clobber: bool = False,  # noqa: FBT001, FBT002
) -> list[str]:  # noqa: GR005 -- public API accepts both call styles
    """Extract archive file.

    Parameters
    ----------
    path:
        Path of archive file to be extracted.
    to:
        Directory to which the archive file will be extracted.
        If None, it will be set to the parent directory of the archive file.
    clobber:
        Replace files that already exist in the target directory. Default is
        False, which extracts nothing rather than replace anything.

    Raises
    ------
    ValueError
        If the archive format is unsupported, or if an archive member would
        extract outside the target directory.
    FileExistsError
        If clobber is False and an archive member would replace a path that
        already exists. Nothing is extracted in that case.
    """
    if to is None:
        to = osp.dirname(path)

    if path.endswith(".zip"):
        return _extractall_zip(path=path, to=to, clobber=clobber)

    if path.endswith(".tar"):
        tar_mode = "r"
    elif path.endswith(".tar.gz") or path.endswith(".tgz"):
        tar_mode = "r:gz"
    elif path.endswith(".tar.bz2") or path.endswith(".tbz"):
        tar_mode = "r:bz2"
    else:
        raise ValueError(
            f"Could not extract '{path}' as no appropriate extractor is found"
        )

    return _extractall_tar(path=path, to=to, tar_mode=tar_mode, clobber=clobber)


def _extractall_zip(*, path: str, to: str, clobber: bool) -> list[str]:
    with zipfile.ZipFile(path, "r") as f:
        members = [(osp.normpath(name), name.endswith("/")) for name in f.namelist()]
        names = [name for name, _ in members]
        for member in names:
            member_path = osp.join(to, member)
            if not _is_within_directory(directory=to, target=member_path):
                raise ValueError(
                    f"Archive member '{member}' would extract outside "
                    f"target directory: {to}"
                )
        _check_no_existing_targets(path=path, to=to, members=members, clobber=clobber)
        f.extractall(path=to)
    return [osp.join(to, name) for name in names]


def _extractall_tar(
    *, path: str, to: str, tar_mode: _TarReadMode, clobber: bool
) -> list[str]:
    with tarfile.open(name=path, mode=tar_mode) as f:
        members = f.getmembers()
        if sys.version_info < (3, 12):
            for member in members:
                if member.issym() or member.islnk():
                    raise ValueError(
                        f"Archive member '{member.name}' is a link, "
                        f"which is not allowed for security reasons"
                    )
                if member.ischr() or member.isblk() or member.isfifo():
                    raise ValueError(
                        f"Archive member '{member.name}' is a special file, "
                        f"which is not allowed for security reasons"
                    )
                member_path = osp.join(to, member.name)
                if not _is_within_directory(directory=to, target=member_path):
                    raise ValueError(
                        f"Archive member '{member.name}' would extract outside "
                        f"target directory: {to}"
                    )
        _check_no_existing_targets(
            path=path,
            to=to,
            members=[(osp.normpath(member.name), member.isdir()) for member in members],
            clobber=clobber,
        )
        if sys.version_info >= (3, 12):
            f.extractall(path=to, filter="data")
        else:
            f.extractall(path=to)
        names = [osp.normpath(member.path) for member in members]

    return [osp.join(to, name) for name in names]

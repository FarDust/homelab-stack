"""The owner's list of data that a file cleaner leaves in place. The list itself is configuration, not code.

Decision record: docs/adr/protected_data_list_adr.md.
"""

from __future__ import annotations

import posixpath
from collections.abc import Callable, Iterable
from fnmatch import fnmatchcase
from typing import Annotated, Literal

from pydantic import AfterValidator, AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from node_retention.domain.rules import overlaps


def _plain_pattern(text: str) -> str:
    """Lower case with at most one `*`: every reader of the list, in any language, then matches the same names."""
    if not text or text != text.lower() or text.count("*") > 1 or any(c in text for c in "?[]\\"):
        raise ValueError(f"pattern {text!r} must be lower case, with one `*` at most and no other wildcard")
    return text


def _name(text: str) -> str:
    if "/" in text:
        raise ValueError(f"pattern {text!r} is a file or folder name, so it has no `/`")
    return _plain_pattern(text)


def _root(text: str) -> str:
    # POSIX keeps a leading `//`, and `normpath` with it.
    if not text.startswith("/") or text.startswith("//") or text == "/" or posixpath.normpath(text) != text:
        raise ValueError(f"root {text!r} must be an absolute path other than /, without `//`, `.`, `..` or a `/` at the end")
    return text


def _folder(text: str) -> str:
    if any(part in ("", ".", "..") for part in text.split("/")):
        raise ValueError(f"folder {text!r} must be names joined by single `/`, without one at the start or end")
    return _plain_pattern(text)


Name = Annotated[str, AfterValidator(_name)]
Folder = Annotated[str, AfterValidator(_folder)]
Root = Annotated[str, AfterValidator(_root)]
Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
# The content hash of a file, or None when it cannot be read. Called only for a small file that an exact exception may cover.
Digest = Callable[[str], str | None]


class _Strict(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class ProtectedItem(_Strict):
    """What was found: the group of the list, and the file, folder or root that decides."""

    group: str
    label: str
    path: str

    def __str__(self) -> str:
        return f"{self.label} at {self.path!a}"


class NotWhen(_Strict):
    """A file name of the group that is not such data: below a size, inside one of these folders or with one of these names."""

    why: str = Field(min_length=1)
    below_bytes: int = Field(gt=0)
    inside: tuple[Name, ...] = ()
    file_names: tuple[Name, ...] = ()
    sha256: tuple[Sha256, ...] = ()

    @model_validator(mode="after")
    def _has_a_place_or_name(self) -> NotWhen:
        if not (self.inside or self.file_names):
            raise ValueError("an exception needs `inside` or `file_names`")
        return self

    def covers(self, path: str, size_bytes: int, digest: Digest | None) -> bool:
        """Every condition that is given must hold; the content is read last."""
        *folders, name = path.lower().split("/")
        return (
            size_bytes < self.below_bytes
            and (not self.inside or any(folder in self.inside for folder in folders))
            and (not self.file_names or any(fnmatchcase(name, glob) for glob in self.file_names))
            and (not self.sha256 or (digest is not None and digest(path) in self.sha256))
        )


class ProtectedGroup(_Strict):
    id: str = Field(pattern=r"^[a-z][a-z_]*$")
    label: str = Field(min_length=1)
    roots: tuple[Root, ...] = ()
    folders: tuple[Folder, ...] = ()
    file_names: tuple[Name, ...] = ()
    # A folder that holds a file with one of these names stays whole, whatever else is in it.
    whole_folder_with: tuple[Name, ...] = ()
    not_when: tuple[NotWhen, ...] = ()

    @model_validator(mode="after")
    def _names_something(self) -> ProtectedGroup:
        if not (self.roots or self.folders or self.file_names):
            raise ValueError(f"group {self.id!r} names no root, folder or file")
        return self


class KeptImage(_Strict):
    """A tagged image that node-retention never removes. `*` may stand at both ends, to mean "contains"."""

    name: str
    why: str = Field(min_length=1)

    @model_validator(mode="after")
    def _is_specific(self) -> KeptImage:
        inner = self.name.strip("*")
        if not inner or self.name.count("*") - inner.count("*") > 2 or inner.count("*") > 1:
            raise ValueError(f"image name {self.name!r} must name something, with `*` at the ends and one inside at most")
        if self.name != self.name.lower() or any(c in self.name for c in "?[]\\"):
            raise ValueError(f"image name {self.name!r} must be lower case, with no wildcard other than `*`")
        return self


class Approval(_Strict):
    at: AwareDatetime
    card: str = Field(min_length=1)


# The groups that the owner approved. A list without one of them is a broken copy, not a choice.
REQUIRED_GROUPS = ("models", "jellyfin", "game_saves", "minecraft_worlds")


class ProtectedData(_Strict):
    """The list. Upper and lower case count as the same in file and folder names."""

    schema_version: Literal[1]
    about: str
    approved: Approval
    groups: tuple[ProtectedGroup, ...] = Field(min_length=1)
    image_names: tuple[KeptImage, ...]

    @model_validator(mode="after")
    def _has_every_approved_group(self) -> ProtectedData:
        ids = [group.id for group in self.groups]
        if missing := [name for name in REQUIRED_GROUPS if name not in ids]:
            raise ValueError(f"the approved groups {missing} are missing")
        if len(set(ids)) != len(ids):
            raise ValueError(f"a group appears twice in {ids}")
        return self

    def whole_folder(self, path: str, names: Iterable[str]) -> ProtectedItem | None:
        """The rule that keeps the folder `path` with everything in it, given the names it holds."""
        lowered = [name.lower() for name in names]
        for group in self.groups:
            if any(fnmatchcase(name, glob) for glob in group.whole_folder_with for name in lowered):
                return ProtectedItem(group=group.id, label=group.label, path=path)
        return None

    def image(self, tags: list[str]) -> KeptImage | None:
        """The rule that keeps an image with one of these tags."""
        return next((k for k in self.image_names if any(fnmatchcase(t.lower(), k.name) for t in tags)), None)

    def root(self, path: str) -> ProtectedItem | None:
        """The listed root that `path` equals, lies in or contains."""
        for group in self.groups:
            for root in group.roots:
                if overlaps(path, root):
                    return ProtectedItem(group=group.id, label=group.label, path=root)
        return None

    def folder(self, path: str) -> ProtectedItem | None:
        """The listed folder that `path` is or lies in."""
        parts = path.split("/")
        lowered = [part.lower() for part in parts]
        for group in self.groups:
            for folder in group.folders:
                names = folder.split("/")
                for start in range(len(parts) - len(names) + 1):
                    end = start + len(names)
                    if all(fnmatchcase(a, b) for a, b in zip(lowered[start:end], names, strict=True)):
                        return ProtectedItem(group=group.id, label=group.label, path="/".join(parts[:end]))
        return None

    def file(self, path: str, size_bytes: int | None, digest: Digest | None = None) -> ProtectedItem | None:
        """Whether this regular file is such data by its name. An unknown size (None) counts as large."""
        name = path.lower().rpartition("/")[2]
        for group in self.groups:
            if any(fnmatchcase(name, glob) for glob in group.file_names) and not (
                size_bytes is not None and any(e.covers(path, size_bytes, digest) for e in group.not_when)
            ):
                return ProtectedItem(group=group.id, label=group.label, path=path)
        return None

    def entry(self, path: str, *, is_dir: bool, size_bytes: int, digest: Digest | None = None) -> ProtectedItem | None:
        """For a walk that visits every entry: a folder counts where it starts, a file by its name."""
        if is_dir:
            found = self.folder(path)
            return found if found is not None and found.path == path else None
        return self.file(path, size_bytes, digest)

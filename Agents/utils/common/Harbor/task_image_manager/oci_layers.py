"""Coalesce single-platform OCI archives to fit Runfield's 9-layer limit."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import shutil
import tarfile
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import BinaryIO

from .oci import (
    OCI_LAYER_GZIP,
    blob_member_name,
    digest_bytes,
    read_member_bytes,
    read_oci_metadata,
)

RUNFIELD_MAX_OCI_LAYERS = 9
_OPAQUE = ".wh..wh..opq"


def _path(name: str) -> PurePosixPath:
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts:
        raise ValueError(f"unsafe OCI layer path: {name!r}")
    return path


def _directory(name: str) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.type, info.mode = tarfile.DIRTYPE, 0o755
    return info


@dataclass(eq=False)
class _Entry:
    """Inode tree for tail layers; hardlinks keep their target inode alive."""

    info: tarfile.TarInfo
    offset: int = 0
    target: _Entry | None = None
    children: dict[str, _Entry] = field(default_factory=dict)

    def lookup(self, path: PurePosixPath) -> _Entry | None:
        node = self
        for part in path.parts:
            node = node.children.get(part)
            if node is None:
                return None
        return node

    def directory(self, path: PurePosixPath, prefix: bool) -> _Entry:
        if not path.parts:
            return self
        parent = self.directory(path.parent, prefix)
        node = parent.children.get(path.name)
        if node is None or not node.info.isdir():
            deleted = parent.children.pop(".wh." + path.name, None)
            directory = _Entry(_directory(str(path)))
            if prefix and (deleted or node):
                directory.children[_OPAQUE] = _Entry(tarfile.TarInfo(str(path / _OPAQUE)))
            parent.children[path.name] = directory
            return directory
        return node

    def apply(self, layer: tarfile.TarFile, payload: BinaryIO, prefix: bool) -> None:
        # Apply whiteouts before this layer's own additions.
        additions = []
        for info in layer:
            path = _path(info.name)
            info.name = str(path)
            info.pax_headers = {
                key: value
                for key, value in info.pax_headers.items()
                if key not in {"path", "linkpath"} and ".overlay." not in key
            }
            entry = _Entry(info, payload.tell())
            if info.isreg():
                with layer.extractfile(info) as data:
                    shutil.copyfileobj(data, payload, 1024 * 1024)
            if path.name.startswith(".wh."):
                parent = self.directory(path.parent, True) if prefix else self.lookup(path.parent)
                if parent is not None:
                    if path.name == _OPAQUE:
                        parent.children.clear()
                    else:
                        parent.children.pop(path.name[4:], None)
                    if prefix:
                        parent.children[path.name] = entry
            else:
                additions.append((path, entry))

        for path, entry in additions:
            if entry.info.isdir():
                self.directory(path, prefix).info = entry.info
                continue
            if entry.info.islnk():
                target = self.lookup(_path(entry.info.linkname))
                if target is None or not (target.info.isreg() or target.target):
                    raise ValueError(f"unresolved OCI hardlink: {path} -> {entry.info.linkname}")
                entry.target = target.target or target
            parent = self.directory(path.parent, prefix)
            parent.children.pop(".wh." + path.name, None)
            parent.children[path.name] = entry

    def walk(self) -> Iterator[_Entry]:
        if _OPAQUE in self.children:
            yield self.children[_OPAQUE]
        for name, child in self.children.items():
            if name != _OPAQUE:
                yield child
                yield from child.walk()

    def write(self, tar: tarfile.TarFile, payload: BinaryIO) -> None:
        if self.info.name:
            tar.addfile(self.info)
        links, targets = [], {}
        for entry in self.walk():
            info = entry.info
            if entry.target:
                links.append(entry)
            elif info.isreg():
                payload.seek(entry.offset)
                tar.addfile(info, payload)
                targets[entry] = info.name
            else:
                tar.addfile(info)
        for link in links:
            inode = link.target
            if inode in targets:
                tar.addfile(link.info.replace(linkname=targets[inode], deep=False))
            else:
                payload.seek(inode.offset)
                tar.addfile(inode.info.replace(name=link.info.name, deep=False), payload)
                targets[inode] = link.info.name


class _DiffWriter:
    def __init__(self, stream):
        self.stream = stream
        self.digest = hashlib.sha256()

    def write(self, data):
        self.digest.update(data)
        return self.stream.write(data)


@contextmanager
def _open_layer(archive: tarfile.TarFile, layer: dict) -> Iterator[tarfile.TarFile]:
    with (
        archive.extractfile(blob_member_name(layer["digest"])) as blob,
        tarfile.open(fileobj=blob, mode="r|*") as tar,
    ):
        yield tar


def _merge(archive: tarfile.TarFile, layers: list[dict], split: int, output: Path) -> tuple[dict, str]:
    root = _Entry(_directory(""))
    with tempfile.TemporaryFile(dir=output.parent) as payload:
        for descriptor in layers[split:]:
            with _open_layer(archive, descriptor) as layer:
                root.apply(layer, payload, split > 0)
        if not root.children and not root.info.name:
            root.info.name = "."
        with (
            output.open("wb") as raw,
            gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0, compresslevel=6) as gz,
        ):
            writer = _DiffWriter(gz)
            with tarfile.open(fileobj=writer, mode="w|") as tar:
                root.write(tar, payload)
    with output.open("rb") as data:
        digest = hashlib.file_digest(data, "sha256").hexdigest()
    return (
        {"mediaType": OCI_LAYER_GZIP, "digest": f"sha256:{digest}", "size": output.stat().st_size},
        f"sha256:{writer.digest.hexdigest()}",
    )


def _add_bytes(tar: tarfile.TarFile, name: str, data: bytes) -> None:
    info = tarfile.TarInfo(name)
    info.size = len(data)
    tar.addfile(info, io.BytesIO(data))


def _write_archive(archive, output, index, manifest, config, merged):
    with tarfile.open(output, "w") as tar:
        # Rootless Skopeo expects parent blob directories to exist in the tar.
        for name in ("blobs", "blobs/sha256"):
            tar.addfile(_directory(name))
        _add_bytes(tar, "oci-layout", read_member_bytes(archive, "oci-layout"))
        for i, layer in enumerate(manifest["layers"]):
            member = tarfile.TarInfo(blob_member_name(layer["digest"]))
            member.size = layer["size"]
            source = merged.open("rb") if i == len(manifest["layers"]) - 1 else archive.extractfile(member.name)
            with source:
                tar.addfile(member, source)
        for descriptor, document in ((manifest["config"], config), (index["manifests"][0], manifest)):
            data = json.dumps(document, separators=(",", ":")).encode()
            descriptor.update(digest=digest_bytes(data), size=len(data))
            _add_bytes(tar, blob_member_name(descriptor["digest"]), data)
        _add_bytes(tar, "index.json", json.dumps(index).encode())


def _prefix_length(digests: list[str], maximum: int) -> int:
    seen = set()
    for i, digest in enumerate(digests):
        if digest in seen or i == maximum:
            return min(i, maximum - 1)
        seen.add(digest)
    return len(digests)


def ensure_runfield_layer_limit(
    archive_path: Path,
    output_path: Path,
    *,
    max_layers: int = RUNFIELD_MAX_OCI_LAYERS,
    log: Callable[[str], None] | None = None,
) -> Path:
    """Keep reusable base layers and coalesce tail layers when over the limit."""
    with tarfile.open(archive_path) as archive:
        index, manifest, config = read_oci_metadata(archive)
        layers = manifest["layers"] or []
        diffs = config["rootfs"]["diff_ids"] or []
        split = _prefix_length([layer["digest"] for layer in layers], max_layers)
        if layers and split == len(layers):
            return archive_path

        with tempfile.TemporaryDirectory(dir=output_path.parent) as temp:
            blob = Path(temp) / "merged.gz"
            merged_desc, merged_diff = _merge(archive, layers, split, blob)
            manifest["layers"] = [*layers[:split], merged_desc]
            config["rootfs"]["diff_ids"] = [*diffs[:split], merged_diff]
            config.pop("history", None)
            result = Path(temp) / "image.tar"
            _write_archive(archive, result, index, manifest, config, blob)
            result.replace(output_path)
            if log:
                log(f"coalesced {len(layers)} -> {len(manifest['layers'])} OCI layers for Runfield limit")
            return output_path

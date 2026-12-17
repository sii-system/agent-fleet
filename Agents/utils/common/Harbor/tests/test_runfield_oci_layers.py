"""Tests for Runfield OCI layer-limit coalescing and publication."""

import gzip
import io
import json
import os
import shutil
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path, PurePosixPath
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from task_image_manager import oci, registry
from task_image_manager.oci_layers import ensure_runfield_layer_limit

CONFIG = {"Env": ["A=b"], "WorkingDir": "/app", "User": "123", "Entrypoint": ["sh"], "Cmd": ["run"]}
BASE = [{f"base{i}": b"data"} for i in range(8)]


def layer_tar(entries):
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tar:
        for name, value in entries.items():
            info = tarfile.TarInfo(name)
            if value is None:
                info.type, info.mode = tarfile.DIRTYPE, 0o750
            elif isinstance(value, str):
                info.type, info.linkname = tarfile.LNKTYPE, value
            else:
                info.size = len(value)
            if name == "target":
                info.uid, info.mtime = 42, 123
                info.pax_headers = {"SCHILY.xattr.trusted.overlay.opaque": "y", "SCHILY.xattr.user.keep": "yes"}
            tar.addfile(info, io.BytesIO(value) if info.isreg() else None)
    return raw.getvalue()


def image(path, layers):
    blobs = {}

    def store(data, media):
        digest = oci.digest_bytes(data)
        blobs[oci.blob_member_name(digest)] = data
        return {"digest": digest, "size": len(data), "mediaType": media}

    raw = [layer_tar(layer) for layer in layers]
    compressed = [gzip.compress(data, mtime=1) for data in raw]
    config = {
        "architecture": "amd64", "os": "linux", "config": CONFIG,
        "rootfs": {"type": "layers", "diff_ids": [oci.digest_bytes(data) for data in raw]},
    }
    manifest = {
        "schemaVersion": 2,
        "config": store(json.dumps(config).encode(), oci.OCI_CONFIG),
        "layers": [store(blob, oci.OCI_LAYER_GZIP) for blob in compressed],
    }
    descriptor = store(json.dumps(manifest).encode(), "application/vnd.oci.image.manifest.v1+json")
    blobs["index.json"] = json.dumps({"schemaVersion": 2, "manifests": [descriptor]}).encode()
    blobs["oci-layout"] = b'{"imageLayoutVersion":"1.0.0"}'
    with tarfile.open(path, "w") as archive:
        for name, data in blobs.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))


def read(path):
    with tarfile.open(path) as archive:
        _, manifest, config = oci.read_oci_metadata(archive)
        blobs = [oci.read_member_bytes(archive, oci.blob_member_name(d["digest"])) for d in manifest["layers"]]
        return config, blobs


class RunfieldLayerTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source, self.out = root / "input.tar", root / "result.tar"

    def transform(self, layers, **kwargs):
        image(self.source, layers)
        config, blobs = read(ensure_runfield_layer_limit(self.source, self.out, **kwargs))
        self.assertEqual(config["config"], CONFIG)
        self.assertEqual(config["rootfs"]["diff_ids"], [oci.digest_bytes(gzip.decompress(b)) for b in blobs])
        self.assertEqual(len(set(blobs)), len(blobs))
        return blobs

    def test_fast_path_and_tail_coalescing(self):
        image(self.source, [*BASE, {"top": b"1"}])
        self.assertEqual(ensure_runfield_layer_limit(self.source, self.out), self.source)
        self.assertFalse(self.out.exists())

        blobs = self.transform([*BASE, {
            "target": b"old", "a": "target", "b": "a", "dir": None, "dir/old": b"", "gone/sub": b"", "again": b"",
        }, {
            "dir/new": b"new", "dir/.wh..wh..opq": b"", ".wh.gone": b"", ".wh.again": b"",
        }, {"target": b"replacement", "again": b"back", "implicit/parent/file": b""}])
        self.assertEqual(len(blobs), 9)
        self.assertEqual(blobs[:8], read(self.source)[1][:8])
        with tarfile.open(fileobj=io.BytesIO(blobs[-1])) as tar:
            seen = {}
            for member in tar:
                path = PurePosixPath(member.name)
                self.assertNotIn(path, seen)
                for parent in path.parents:
                    if parent.parts:
                        self.assertEqual(seen[parent], tarfile.DIRTYPE)
                if member.islnk():
                    self.assertIn(seen[PurePosixPath(member.linkname)], (tarfile.REGTYPE, tarfile.LNKTYPE))
                self.assertFalse(any(".overlay." in key for key in member.pax_headers))
                seen[path] = member.type
            names = tar.getnames()
            self.assertLess(names.index("dir/.wh..wh..opq"), names.index("dir/new"))
            self.assertIn(".wh.gone", names)
            self.assertFalse({"gone", "gone/sub", "dir/old", ".wh.again"}.intersection(names))
            self.assertEqual(tar.extractfile("again").read(), b"back")
            self.assertEqual(tar.extractfile("target").read(), b"replacement")
            self.assertEqual(tar.extractfile("b").read(), b"old")
            self.assertEqual(tar.getmember("a").pax_headers, {"SCHILY.xattr.user.keep": "yes"})

    def test_duplicate_layer_digest_below_limit(self):
        blobs = self.transform([BASE[0], BASE[1], BASE[0], BASE[2]])
        self.assertEqual(len(blobs), 3)
        self.assertEqual(blobs[:2], read(self.source)[1][:2])

    def test_publication_paths_and_fail_fast(self):
        target = registry.RegistryTarget("registry.example", "project", "task")
        publisher = registry.SkopeoPublisher(target, "", "", tls_verify=False)
        self.addCleanup(publisher.close)
        image(self.source, [*BASE, {"x": b""}, {"y": b""}])
        uploads = []

        def skopeo(command):
            if command[1] == "inspect":
                return json.dumps({"Layers": [f"sha256:{i:064x}" for i in range(10)]})
            if command[-1].startswith("oci-archive:"):
                shutil.copyfile(self.source, command[-1].split(":", 1)[1])
                return ""
            archive = Path(command[-2].removeprefix("oci-archive:"))
            uploads.append(len(read(archive)[1]))
            raise RuntimeError("manifest invalid: unsupported task image")

        with (
            patch.dict(os.environ, HARBOR_TASK_IMAGE_REGISTRY_TYPE="runfield"),
            patch.object(publisher, "_run", side_effect=skopeo),
            patch.object(registry.RegistryClient, "runfield_bindings", return_value=[]),
            patch.object(registry.time, "sleep"),
        ):
            dest = "registry.example/project/task:main"
            with self.assertRaisesRegex(RuntimeError, "manifest invalid"):
                publisher.copy(str(self.source), dest, source_is_archive=True)
            with self.assertRaisesRegex(RuntimeError, "manifest invalid"):
                publisher.copy("upstream.example/image", dest)
            os.environ["HARBOR_TASK_IMAGE_REGISTRY_TYPE"] = "harbor"
            with self.assertRaisesRegex(RuntimeError, "manifest invalid"):
                publisher.copy(str(self.source), dest, source_is_archive=True)
        self.assertEqual(uploads, [9, 9, 10])

# Copyright (c) 2026 Ant Group Corporation.
# SPDX-License-Identifier: Apache-2.0
"""Local runtime storage and shared checkpoint mount preflight."""

import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

CHART = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "checkpoint_prepare", CHART / "scripts/prepare_checkpoint_storage.py"
)
assert SPEC and SPEC.loader
PREPARE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(PREPARE)

CONFIG = """rootDir="/local/root"
storeDir="/local/store"
[plugin.image]
root="/local/images"
[plugin.runtime]
filestore_dir="/local/filestore"
filestore_dir_size="200G"
filestore_xfs_enabled=true
[plugin.runtime.firecracker]
writable_io_engine="AsyncDirect"
writable_cache_type="Writeback"
"""


class PrepareCheckpointStorageTests(unittest.TestCase):
    def test_local_cache_cannot_overlap_private_runtime_state(self):
        for directory in ["/local", "/local/root", "/local/store/cache", "/local/filestore"]:
            with self.subTest(directory=directory), self.assertRaises(ValueError):
                PREPARE.validate_runtime_storage(CONFIG, Path(directory))

    def test_image_and_dind_cleanup_cannot_touch_checkpoints(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            rw, ro = base / "rw", base / "ro"
            link = base / "link"
            link.symlink_to(rw)
            for roots, path in [((rw,), rw.parent), ((rw,), rw / "image"),
                                ((rw, ro), ro), ((rw, ro), link / "images")]:
                with self.subTest(path=path), self.assertRaisesRegex(ValueError, "overlaps"):
                    PREPARE.validate_runtime_storage(
                        CONFIG.replace("/local/images", str(path)), *roots
                    )
                with self.subTest(dind=path), self.assertRaisesRegex(ValueError, "overlaps"):
                    PREPARE.validate_runtime_storage(CONFIG + f'[plugin.dind]\nroot="{path}"', *roots)
            PREPARE.validate_runtime_storage(CONFIG + '[plugin.dind]\nroot=""', rw)
            for override in ('[plugin.DinD]\nroot="/other"', '[plugin.dind]\nROOT="/other"'):
                with self.subTest(override=override), self.assertRaises(ValueError):
                    PREPARE.validate_runtime_storage(CONFIG + override, rw)
            for option in ("", 'root=""', 'ROOT="/shared"', 'root="/ok"\nROOT="/shared"'):
                with self.subTest(option=option), self.assertRaises((TypeError, ValueError)):
                    PREPARE.validate_runtime_storage(
                        CONFIG.replace('root="/local/images"', option), rw
                    )

    def test_dual_views_must_be_read_only_independent_and_match_the_coordinator(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(
            PREPARE, "HOME_DISK", Path(directory)
        ):
            rw, ro = (Path(directory).resolve() / name for name in ("rw", "ro"))
            info = (f"17 1 0:42 / {rw} rw - fuse.juicefs JuiceFS:test rw\n"
                    f"18 1 0:43 / {ro} ro - fuse.juicefs JuiceFS:test rw\n")
            for root in (rw, ro):
                (root / "prefix").mkdir(parents=True)
                (root / ".config").write_text(json.dumps({
                    "Meta": {"ReadOnly": root == ro}, "Chunk": {"Writeback": False}
                }))
                (root / "prefix/store-id").write_text("alias")
            scope = ro / "prefix/store-scope"
            with self.assertRaises(ValueError):
                PREPARE.validate_views(rw, ro, "prefix", "alias", info)
            self.assertFalse(scope.exists())
            valid = "66f2ebe8-c696-442f-866d-c799f6235b16"
            for marker in ("shared-id", "00000000-0000-0000-0000-000000000000",
                           valid.upper(), valid + "\n", "x" * 36):
                for view in (rw, ro):
                    (view / "prefix/store-scope").write_text(marker)
                with self.subTest(marker=marker), self.assertRaisesRegex(ValueError, "store-scope"):
                    PREPARE.validate_views(rw, ro, "prefix", "alias", info)
            for view in (rw, ro):
                (view / "prefix/store-scope").write_text(valid)
            PREPARE.validate_views(rw, ro, "prefix", "alias", info)
            writer = rw / ".config"
            original = writer.read_text()
            for chunk in ({}, {"Writeback": True}, {"Writeback": 0}, {"Writeback": "false"}):
                writer.write_text(json.dumps({"Meta": {"ReadOnly": False}, "Chunk": chunk,
                                              "private": "sensitive"}))
                with self.subTest(chunk=chunk):
                    with self.assertRaisesRegex(ValueError, "JuiceFS client") as error:
                        PREPARE.validate_views(rw, ro, "prefix", "alias", info)
                    self.assertNotIn("sensitive", str(error.exception))
            writer.write_text(original)
            device = Path(directory).stat().st_dev
            for shared in ("0:42", "0:43"):
                alias = info.replace(shared, f"{os.major(device)}:{os.minor(device)}")
                with self.subTest(shared=shared), self.assertRaisesRegex(ValueError, "home-disk"):
                    PREPARE.validate_views(rw, ro, "prefix", "alias", alias)

            # A read-only bind of an independent writable client still shows ro.
            for client in (rw, ro):
                config = client / ".config"
                original = config.read_text()
                config.unlink()
                with self.assertRaisesRegex(ValueError, "JuiceFS client"):
                    PREPARE.validate_views(rw, ro, "prefix", "alias", info)
                for malformed in ("sensitive", "null", "{}", '{"Meta":{"ReadOnly":1}}',
                                  json.dumps({"Meta": {"ReadOnly": client != ro}})):
                    config.write_text(malformed)
                    with self.subTest(client=client, value=malformed), self.assertRaisesRegex(
                        ValueError, "JuiceFS client"
                    ) as error:
                        PREPARE.validate_views(rw, ro, "prefix", "alias", info)
                    self.assertNotIn("sensitive", str(error.exception))
                config.write_text(original)
            for invalid in (info.replace("0:43", "0:42"), info.replace(" ro ", " rw "),
                            info.replace("JuiceFS:test", "JuiceFS:other", 1)):
                with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                    PREPARE.validate_views(rw, ro, "prefix", "alias", invalid)
            with self.assertRaises(ValueError):
                PREPARE.validate_views(rw, ro, "prefix", "other", info)
            scope.write_text(valid[:-1] + "7")
            with self.assertRaises(ValueError):
                PREPARE.validate_views(rw, ro, "prefix", "alias", info)

    def test_incremental_requires_the_effective_mode_local_storage_and_sync(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            config = root / "node.toml"
            source = CONFIG.replace('filestore_dir_size="200G"', 'filestore_dir_size=""') + """
[plugin.runtime.checkpoint_sync]
sync_output=true
[plugin.runtime.runsc]
checkpoint_mode="incremental"
background_restore=true
restore_map_unit=65536
"""
            argv = ["prepare", "--config", str(config), "--incremental",
                    "--local-cache-root", str(root / "checkpoints")]
            with patch("sys.argv", argv):
                config.write_text(source)
                PREPARE.main()
                self.assertFalse((root / "checkpoints").exists())
                config.write_text(source + 'platform=" SyStrap "')
                PREPARE.main()
                config.write_text(source + 'extra_args=["--checkpoint-pin-dir=/local/pins"]')
                PREPARE.main()
                for unit in (65536, 4096):
                    config.write_text(source + f'extra_args=["--restore-map-unit={unit}"]')
                    with self.subTest(unit=unit), self.assertRaisesRegex(ValueError, "--restore-map-unit"):
                        PREPARE.main()
                for bad in (source + 'platform="kvm"', source + 'platform="unknown"',
                            source.replace("incremental", "full"),
                            source.replace("sync_output=true", "sync_output=false"),
                            source.replace('filestore_dir_size=""', 'filestore_dir_size="1G"'),
                            source + 'checkpoint_ro_root="/shared"'):
                    config.write_text(bad)
                    with self.assertRaises(ValueError):
                        PREPARE.main()

    def test_dual_view_checks_runsc_binary_and_flags_before_mounts(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "node.toml"
            source = CONFIG.replace('filestore_dir_size="200G"', 'filestore_dir_size=""') + """
[plugin.runtime.checkpoint_sync]
sync_output=true
[plugin.runtime.runsc]
checkpoint_mode="incremental"
background_restore=true
restore_map_unit=65536
checkpoint_rw_root="/rw/data"
checkpoint_ro_root="/ro/data"
[plugin.runtime.runtime_binary]
"""
            argv = ["prepare", "--config", str(config), "--incremental", "--mount-root", "/rw",
                    "--read-mount-root", "/ro", "--prefix", "data", "--alias", "team"]
            mountinfo = Path(directory) / "mountinfo"
            mountinfo.write_text("")
            with (patch("sys.argv", argv), patch.object(PREPARE, "MOUNTINFO", mountinfo),
                  patch.object(PREPARE, "validate_views") as views):
                for override in ("", 'runsc="/custom/runsc"'):
                    config.write_text(source + override)
                    with self.assertRaisesRegex(ValueError, "runtime_binary.runsc"):
                        PREPARE.main()
                valid = source + 'runsc="/usr/local/bin/runsc"'
                for flag in ("--restore-map-unit=65536", "--restore-map-unit=4096",
                             "--checkpoint-pin-dir=/local/pins"):
                    config.write_text(valid.replace("[plugin.runtime.runsc]",
                                                   f'[plugin.runtime.runsc]\nextra_args=["{flag}"]'))
                    with self.subTest(flag=flag), self.assertRaisesRegex(ValueError, flag.split("=")[0]):
                        PREPARE.main()
                views.assert_not_called()
                config.write_text(valid)
                PREPARE.main()
                views.assert_called_once()

    def test_full_rejects_implicit_incremental_and_shared_roots(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "node.toml"
            for mode in ("--local-cache-root", "--mount-root"):
                argv = ["prepare", "--config", str(config), mode, str(config.parent / "data")]
                with (patch("sys.argv", argv), patch.object(PREPARE, "shared_mount"),
                      patch.object(PREPARE, "MOUNTINFO", config)):
                    config.write_text(CONFIG + '[plugin.runtime.runsc]\nplatform="kvm"\n'
                                      'extra_args=["--restore-map-unit=65536", "--checkpoint-pin-dir=/local/pins"]')
                    PREPARE.main()
                    for override in ('CHECKPOINT_MODE="incremental"', 'CHECKPOINT_RW_ROOT="/shared"',
                                     '[Plugin.Runtime.RUNSC]\ncheckpoint_mode="incremental"',
                                     'checkpoint_mode="full"\nCheckpoint_Mode="incremental"',
                                     'checkpoint_mode="incremental"', 'checkpoint_rw_root="/shared"',
                                     'checkpoint_ro_root="/shared-ro"'):
                        config.write_text(CONFIG + "[plugin.runtime.runsc]\n" + override)
                        with self.subTest(mode=mode, override=override), self.assertRaises(ValueError):
                            PREPARE.main()

    def test_preparation_preserves_local_runtime_and_does_not_create_shared_runtime(
        self,
    ):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            mount = root / "shared"
            mount.mkdir()
            source = root / "config.toml"
            source.write_text(CONFIG)
            mountinfo = root / "mountinfo"
            mountinfo.write_text(f"17 1 0:42 / {mount} rw - fuse.juicefs JuiceFS:akernel rw\n")

            argv = [
                "prepare_checkpoint_storage.py",
                "--config",
                str(source),
                "--mount-root",
                str(mount),
            ]
            with patch("sys.argv", argv), patch.object(PREPARE, "MOUNTINFO", mountinfo):
                PREPARE.main()
            self.assertEqual(list(mount.iterdir()), [])
            self.assertEqual(source.read_text(), CONFIG)
            self.assertEqual(
                {path.name for path in root.iterdir()}, {"shared", "config.toml", "mountinfo"}
            )

    def test_shared_mount_accepts_both_backends_and_rejects_fallback(self):
        root = Path("/mnt/shared")
        for filesystem in ("fuse afs-dfs", "fuse.juicefs JuiceFS:akernel"):
            with self.subTest(filesystem=filesystem):
                PREPARE.shared_mount(
                    root, f"17 1 0:42 / /mnt/shared rw - {filesystem} rw\n"
                )
        for mountinfo in (
            "1 0 8:1 / / rw - xfs /dev/disk rw\n",
            "17 1 8:1 / /mnt/shared rw - xfs /dev/disk rw\n",
            "17 1 0:42 / /mnt/shared ro - fuse afs-dfs rw\n",
            (
                "17 1 0:42 / /mnt/shared rw - fuse afs-dfs rw\n"
                "18 1 8:1 / /mnt/shared rw - xfs /dev/disk rw\n"
            ),
            (
                "17 1 0:42 / /mnt/shared rw - fuse afs-dfs rw\n"
                "18 1 0:42 / /mnt/shared rw - fuse afs-dfs rw\n"
            ),
            (
                "17 1 0:42 / /mnt/shared rw - fuse afs-dfs rw\n"
                "18 1 8:1 / /mnt/shared/runtime rw - xfs /dev/disk rw\n"
            ),
        ):
            with self.subTest(mountinfo=mountinfo), self.assertRaises(ValueError):
                PREPARE.shared_mount(root, mountinfo)

    def test_shared_mount_cannot_host_private_runtime_storage(self):
        for setting in ("rootDir", "storeDir", "filestore_dir"):
            source = CONFIG.replace(
                {
                    "rootDir": "/local/root",
                    "storeDir": "/local/store",
                    "filestore_dir": "/local/filestore",
                }[setting],
                "/shared/private",
            )
            with self.subTest(setting=setting), self.assertRaises(ValueError):
                PREPARE.validate_runtime_storage(source, Path("/shared"))
        with self.assertRaises(ValueError):
            PREPARE.validate_runtime_storage(
                CONFIG + 'storage_dir="/shared/private"\n', Path("/shared")
            )

    def test_local_runtime_policy_and_commented_toml_are_accepted(self):
        source = CONFIG.replace(
            'rootDir="/local/root"', 'rootDir="/local/root" # local runtime'
        )
        PREPARE.validate_runtime_storage(source, Path("/shared"))
        PREPARE.validate_runtime_storage(
            source.split("[plugin.runtime.firecracker]")[0], Path("/shared")
        )
        for storage in ("", "/local/firecracker"):
            PREPARE.validate_runtime_storage(
                source + f'storage_dir="{storage}"\n', Path("/shared")
            )

    def test_runtime_symlink_into_shared_storage_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            shared = root / "shared"
            shared.mkdir()
            link = root / "local"
            link.symlink_to(shared, target_is_directory=True)
            with self.assertRaises(ValueError):
                PREPARE.validate_runtime_storage(
                    CONFIG.replace("/local/", f"{link}/"), shared
                )
            with self.assertRaises(ValueError):
                PREPARE.validate_runtime_storage(
                    CONFIG + f'storage_dir="{link}/firecracker"\n', shared
                )

    def test_runtime_paths_must_be_explicit_absolute_and_without_traversal(self):
        for value in ("relative/root", "/local/../shared/root"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                PREPARE.validate_runtime_storage(
                    CONFIG.replace("/local/root", value), Path("/shared")
                )
            with self.subTest(storage_dir=value), self.assertRaises(ValueError):
                PREPARE.validate_runtime_storage(
                    CONFIG + f'storage_dir="{value}"\n', Path("/shared")
                )
        with self.assertRaises(TypeError):
            PREPARE.validate_runtime_storage(
                CONFIG.replace('rootDir="/local/root"\n', ""), Path("/shared")
            )


if __name__ == "__main__":
    unittest.main()

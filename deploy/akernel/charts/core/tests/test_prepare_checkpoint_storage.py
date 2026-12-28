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

    def test_dual_views_must_be_read_only_independent_and_match_the_coordinator(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(
            PREPARE, "HOME_DISK", Path(directory)
        ):
            rw, ro = (Path(directory).resolve() / name for name in ("rw", "ro"))
            info = (f"17 1 0:42 / {rw} rw - fuse.juicefs JuiceFS:test rw\n"
                    f"18 1 0:43 / {ro} ro - fuse.juicefs JuiceFS:test rw\n")
            for root in (rw, ro):
                (root / "prefix").mkdir(parents=True)
                (root / ".config").write_text(json.dumps({"Meta": {"ReadOnly": root == ro}}))
                (root / "prefix/store-id").write_text("alias")
            scope = ro / "prefix/store-scope"
            with self.assertRaises(ValueError):
                PREPARE.validate_views(rw, ro, "prefix", "alias", info)
            self.assertFalse(scope.exists())
            (rw / "prefix/store-scope").write_text("shared-id")
            scope.write_text("shared-id")
            PREPARE.validate_views(rw, ro, "prefix", "alias", info)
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
            scope.write_text("stale-id")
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
"""
            argv = ["prepare", "--config", str(config), "--incremental",
                    "--local-cache-root", str(root / "checkpoints")]
            with patch("sys.argv", argv):
                config.write_text(source)
                PREPARE.main()
                self.assertFalse((root / "checkpoints").exists())
                for bad in (source.replace("incremental", "full"),
                            source.replace("sync_output=true", "sync_output=false"),
                            source.replace('filestore_dir_size=""', 'filestore_dir_size="1G"'),
                            source + 'checkpoint_ro_root="/shared"'):
                    config.write_text(bad)
                    with self.assertRaises(ValueError):
                        PREPARE.main()

    def test_dual_view_checks_the_effective_runsc_binary_before_mounts(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "node.toml"
            source = CONFIG.replace('filestore_dir_size="200G"', 'filestore_dir_size=""') + """
[plugin.runtime.checkpoint_sync]
sync_output=true
[plugin.runtime.runsc]
checkpoint_mode="incremental"
background_restore=true
checkpoint_rw_root="/rw/data"
checkpoint_ro_root="/ro/data"
[plugin.runtime.runtime_binary]
"""
            argv = ["prepare", "--config", str(config), "--incremental", "--mount-root", "/rw",
                    "--read-mount-root", "/ro", "--prefix", "data", "--alias", "team"]
            with patch("sys.argv", argv), patch.object(PREPARE, "validate_views") as views:
                for override in ("", 'runsc="/custom/runsc"'):
                    config.write_text(source + override)
                    with self.assertRaisesRegex(ValueError, "runtime_binary.runsc"):
                        PREPARE.main()
                views.assert_not_called()
                config.write_text(source + 'runsc="/usr/local/bin/runsc"')
                PREPARE.main()
                views.assert_called_once()

    def test_full_rejects_implicit_incremental_and_shared_roots(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "node.toml"
            for mode in ("--local-cache-root", "--mount-root"):
                argv = ["prepare", "--config", str(config), mode, str(config.parent / "data")]
                with patch("sys.argv", argv), patch.object(PREPARE, "shared_mount"):
                    for override in ('checkpoint_mode="incremental"', 'checkpoint_rw_root="/shared"',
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
            read_text = Path.read_text

            def fixture_read(path, *args, **kwargs):
                if path == Path("/proc/self/mountinfo"):
                    return f"17 1 0:42 / {mount} rw - fuse.juicefs JuiceFS:akernel rw\n"
                return read_text(path, *args, **kwargs)

            argv = [
                "prepare_checkpoint_storage.py",
                "--config",
                str(source),
                "--mount-root",
                str(mount),
            ]
            with patch("sys.argv", argv), patch.object(Path, "read_text", fixture_read):
                PREPARE.main()
            self.assertEqual(list(mount.iterdir()), [])
            self.assertEqual(source.read_text(), CONFIG)
            self.assertEqual(
                {path.name for path in root.iterdir()}, {"shared", "config.toml"}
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

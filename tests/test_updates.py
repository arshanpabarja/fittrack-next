import tempfile
import unittest
import zipfile
import sqlite3
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import desktop_updater
from app.core import update_security
from app.core.update_security import encode_signature, file_sha256, release_manifest
from app.domain.errors import FitTrackError
from app.services.updater import UpdateService


class UpdateTests(unittest.TestCase):
    def test_release_signature_covers_version_hash_and_size(self):
        with tempfile.TemporaryDirectory() as directory:
            package = Path(directory) / "release.zip"
            package.write_bytes(b"signed release content")
            sha256, size = file_sha256(package)
            key = Ed25519PrivateKey.generate()
            public = key.public_key().public_bytes(
                serialization.Encoding.Raw,
                serialization.PublicFormat.Raw,
            ).hex()
            signature = encode_signature(
                key.sign(release_manifest("1.2.0", sha256, size))
            )
            with patch.object(update_security, "PUBLIC_KEY_HEX", public):
                self.assertTrue(
                    update_security.verify_release(
                        "1.2.0", sha256, size, signature
                    )
                )
                with self.assertRaisesRegex(ValueError, "امضای دیجیتال"):
                    update_security.verify_release(
                        "1.2.1", sha256, size, signature
                    )

    def test_client_refuses_downgrade_and_incomplete_metadata(self):
        release = {
            "id": 1,
            "version": "1.0.0",
            "notes": "old",
            "size": 10,
            "sha256": "a" * 64,
            "signature": "LBU1.test",
            "downloadUrl": "https://example.test/release",
        }
        with self.assertRaises(FitTrackError):
            UpdateService.validate_release(release)
        release.pop("notes")
        with self.assertRaises(FitTrackError):
            UpdateService.validate_release(release)

    def test_updater_rejects_zip_path_traversal(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            package = root / "bad.zip"
            target = root / "target"
            target.mkdir()
            with zipfile.ZipFile(package, "w") as archive:
                archive.writestr("../outside.txt", "unsafe")
            with self.assertRaisesRegex(RuntimeError, "ناامن"):
                desktop_updater._safe_extract(package, target)
            self.assertFalse((root / "outside.txt").exists())

    def test_updater_backs_up_runtime_databases_and_cloud_configuration(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = root / "runtime"
            database = runtime / "database"
            state = runtime / "state"
            database.mkdir(parents=True)
            state.mkdir()
            members = database / "gym_users.db"
            with closing(sqlite3.connect(members)) as connection:
                connection.execute("CREATE TABLE users(id INTEGER PRIMARY KEY, name TEXT)")
                connection.execute("INSERT INTO users(name) VALUES ('preserved')")
                connection.commit()
            config = state / "cloud-config.json"
            config.write_text('{"FITTRACK_CLOUD_SYNC":"1"}', encoding="utf-8")

            backup = root / "backup"
            desktop_updater._backup_data(runtime, backup)

            with closing(sqlite3.connect(backup / "database" / "gym_users.db")) as connection:
                self.assertEqual(
                    connection.execute("SELECT name FROM users").fetchone()[0],
                    "preserved",
                )
            self.assertEqual(
                (backup / "state" / "cloud-config.json").read_text(encoding="utf-8"),
                config.read_text(encoding="utf-8"),
            )

    def test_install_replaces_only_application_and_preserves_runtime_data(self):
        with tempfile.TemporaryDirectory() as directory:
            runtime = Path(directory) / "runtime"
            install_dir = runtime / "lifebox"
            database = runtime / "database"
            state = runtime / "state"
            install_dir.mkdir(parents=True)
            database.mkdir()
            state.mkdir()
            (install_dir / "LifeBox.exe").write_bytes(b"old executable")
            members = database / "gym_users.db"
            with closing(sqlite3.connect(members)) as connection:
                connection.execute("CREATE TABLE users(id INTEGER PRIMARY KEY)")
                connection.execute("INSERT INTO users DEFAULT VALUES")
                connection.commit()
            config = state / "cloud-config.json"
            config.write_text('{"FITTRACK_CLOUD_SYNC":"1"}', encoding="utf-8")
            original_database = members.read_bytes()
            original_config = config.read_bytes()
            package = runtime / "LifeBox-1.1.3.zip"
            with zipfile.ZipFile(package, "w") as archive:
                archive.writestr("LifeBox/LifeBox.exe", b"new executable")
                archive.writestr("LifeBox/version.txt", "1.1.3")

            def start_updated(command, **kwargs):
                marker = Path(command[command.index("--update-marker") + 1])
                marker.parent.mkdir(parents=True, exist_ok=True)
                marker.write_text("started", encoding="utf-8")
                return Mock(poll=Mock(return_value=None))

            with (
                patch.object(desktop_updater, "_wait_for_process"),
                patch.object(desktop_updater.subprocess, "run"),
                patch.object(desktop_updater.subprocess, "Popen", side_effect=start_updated),
            ):
                desktop_updater.install(package, install_dir, runtime, 1234, "1.1.3")

            self.assertEqual((install_dir / "LifeBox.exe").read_bytes(), b"new executable")
            self.assertEqual(members.read_bytes(), original_database)
            self.assertEqual(config.read_bytes(), original_config)
            self.assertTrue(list((runtime / "backups").glob("before-1.1.3-*/application/LifeBox.exe")))


if __name__ == "__main__":
    unittest.main()

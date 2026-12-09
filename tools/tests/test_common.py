import copy
import json
import tempfile
import unittest
from pathlib import Path

from tools.maven_publish import (
    BundleEntry,
    CentralDeploymentFailed,
    PublishConflict,
    ReleaseManifest,
    load_manifest,
    save_manifest,
    sha256_file,
    validate_relative_path,
)


class CommonTests(unittest.TestCase):
    def test_sha256_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.bin"
            path.write_bytes(b"abc")
            self.assertEqual(
                sha256_file(path),
                "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
            )

    def test_reject_unsafe_paths(self) -> None:
        for raw in (
            "",
            ".",
            "./a",
            "../a",
            "/a",
            "com/../../a",
            "com//a",
            "com/./a",
            "C:\\a",
            "com\\a",
            "com/\x00a",
        ):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                validate_relative_path(raw)

    def test_accept_safe_relative_path(self) -> None:
        self.assertEqual(
            validate_relative_path("com/wxcount/a/0.5.1/a-0.5.1.pom"),
            "com/wxcount/a/0.5.1/a-0.5.1.pom",
        )

    def test_manifest_round_trip(self) -> None:
        manifest = ReleaseManifest(
            schema_version=1,
            product="wxcount-java",
            source_repo="qiangyt/wxcount-java",
            release_tag="v0.5.1",
            release_sha="a" * 40,
            central_plugin_version="0.12.0",
            entries=(BundleEntry(path="com/wxcount/a/0.5.1/a-0.5.1.pom", sha256="b" * 64),),
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "manifest.json"
            save_manifest(path, manifest.to_dict())
            self.assertEqual(load_manifest(path), manifest.to_dict())
            self.assertEqual(json.loads(path.read_text())["schema_version"], 1)
            self.assertTrue(path.read_bytes().endswith(b"\n"))
            self.assertEqual(list(Path(tmp).iterdir()), [path])

    def test_manifest_json_format(self) -> None:
        manifest = ReleaseManifest(
            schema_version=1,
            product="kailash",
            source_repo="qiangyt/kailash",
            release_tag="v1.2.3",
            release_sha="f" * 40,
            central_plugin_version="1.2.3",
            entries=(BundleEntry(path="com/wxcount/说明/1.2.3/说明.pom", sha256="b" * 64),),
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "manifest.json"
            save_manifest(path, manifest.to_dict())
            content = path.read_text(encoding="utf-8")
            expected = json.dumps(manifest.to_dict(), ensure_ascii=False, indent=2) + "\n"
            self.assertEqual(content, expected)
            self.assertIn("com/wxcount/说明/1.2.3/说明.pom", content)
            self.assertNotIn(r"\u8bf4", content)

    def test_load_manifest_rejects_invalid_fields(self) -> None:
        valid = ReleaseManifest(
            schema_version=1,
            product="wxcount-iam",
            source_repo="qiangyt/wxcount-iam",
            release_tag="v0.5.1",
            release_sha="a" * 40,
            central_plugin_version="0.12.0",
            entries=(BundleEntry(path="com/wxcount/a/0.5.1/a-0.5.1.pom", sha256="b" * 64),),
        ).to_dict()
        invalid_values = (
            ("schema_version", 2),
            ("schema_version", True),
            ("product", "unknown"),
            ("source_repo", ""),
            ("release_tag", "0.5.1"),
            ("release_tag", "v0.5"),
            ("release_tag", "v01.2.3"),
            ("release_tag", "v1.02.3"),
            ("release_tag", "v1.2.03"),
            ("release_tag", "v1.2.3-rc.1"),
            ("release_tag", "v1.2.3+build.1"),
            ("release_sha", "A" * 40),
            ("release_sha", "a" * 39),
            ("central_plugin_version", "latest"),
            ("central_plugin_version", ""),
            ("entries", {}),
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "manifest.json"
            for field, value in invalid_values:
                invalid = copy.deepcopy(valid)
                invalid[field] = value
                path.write_text(json.dumps(invalid), encoding="utf-8")
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    load_manifest(path)

    def test_load_manifest_rejects_duplicate_and_invalid_entries(self) -> None:
        valid_entry = {"path": "com/wxcount/a/0.5.1/a-0.5.1.pom", "sha256": "b" * 64}
        invalid_entries = (
            (valid_entry, dict(valid_entry)),
            (dict(valid_entry, path="../a.pom"),),
            (dict(valid_entry, sha256="B" * 64),),
            (dict(valid_entry, sha256="b" * 63),),
            ({"path": "a.pom"},),
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "manifest.json"
            for entries in invalid_entries:
                invalid = ReleaseManifest(
                    schema_version=1,
                    product="wxcount-java",
                    source_repo="qiangyt/wxcount-java",
                    release_tag="v0.5.1",
                    release_sha="a" * 40,
                    central_plugin_version="0.12.0",
                    entries=(),
                ).to_dict()
                invalid["entries"] = list(entries)
                path.write_text(json.dumps(invalid), encoding="utf-8")
                with self.subTest(entries=entries), self.assertRaises(ValueError):
                    load_manifest(path)

    def test_load_manifest_rejects_non_object_and_invalid_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "manifest.json"
            for raw in ("[]", "not json"):
                path.write_text(raw, encoding="utf-8")
                with self.subTest(raw=raw), self.assertRaises(ValueError):
                    load_manifest(path)

    def test_save_manifest_rejects_invalid_manifest_before_writing(self) -> None:
        valid = ReleaseManifest(
            schema_version=1,
            product="wxcount-java",
            source_repo="qiangyt/wxcount-java",
            release_tag="v0.5.1",
            release_sha="a" * 40,
            central_plugin_version="0.12.0",
            entries=(),
        ).to_dict()
        invalid = dict(valid, release_tag="v0.5.1-rc.1")
        with tempfile.TemporaryDirectory() as tmp:
            new_path = Path(tmp) / "new.json"
            with self.assertRaises(ValueError):
                save_manifest(new_path, invalid)
            self.assertFalse(new_path.exists())
            self.assertEqual(list(Path(tmp).iterdir()), [])

            existing_path = Path(tmp) / "manifest.json"
            existing_path.write_bytes(b"original manifest\n")
            with self.assertRaises(ValueError):
                save_manifest(existing_path, invalid)
            self.assertEqual(existing_path.read_bytes(), b"original manifest\n")
            self.assertEqual(list(Path(tmp).iterdir()), [existing_path])

    def test_load_manifest_rejects_duplicate_json_keys(self) -> None:
        valid = ReleaseManifest(
            schema_version=1,
            product="wxcount-java",
            source_repo="qiangyt/wxcount-java",
            release_tag="v0.5.1",
            release_sha="a" * 40,
            central_plugin_version="0.12.0",
            entries=(BundleEntry(path="a.pom", sha256="b" * 64),),
        ).to_dict()
        raw = json.dumps(valid)
        duplicate_top_level = raw.replace(
            '"product": "wxcount-java"',
            '"product": "wxcount-java", "product": "wxcount-java"',
        )
        duplicate_nested = raw.replace(
            '"path": "a.pom"',
            '"path": "a.pom", "path": "a.pom"',
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "manifest.json"
            for content in (duplicate_top_level, duplicate_nested):
                path.write_text(content, encoding="utf-8")
                with self.subTest(content=content), self.assertRaises(ValueError):
                    load_manifest(path)

    def test_exception_types_preserve_errors(self) -> None:
        self.assertTrue(issubclass(PublishConflict, RuntimeError))
        errors = ["deployment failed"]
        error = CentralDeploymentFailed(errors)
        self.assertIsInstance(error, RuntimeError)
        self.assertIs(error.errors, errors)
        self.assertIn("deployment failed", str(error))


if __name__ == "__main__":
    unittest.main()

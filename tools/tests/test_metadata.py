"""rebuild_metadata / write_checksums 的测试，外加 Task 3 审查遗留三处修复的钉子。

Task 4 需求源：任务简报 ``.superpowers/sdd/task-4-brief.md``；构件仓布局与
metadata 纳入规则出自 workspace ``docs/superpowers/specs/2026-12-08-github-pages-
maven-registry-design.md`` §4.1/§4.3。

结构说明：

- WriteChecksumsTests / RebuildMetadataTests 是 Task 4 本体：按构件仓布局
  （``repo/`` 根下 ``com/`` GAV 树 + ``manifests/<product>/<release_tag>.json``
  清单）验证 metadata 版本纳入规则与 checksum 覆盖；
- EmptyExcludeArtifactsTests 钉 Task 3 审查 Important#1：空 ``<excludeArtifacts/>``
  视为未声明（继承上层），对齐 Maven Xpp3Dom 合并实测行为；
- BundleReadErrorsTests 钉 Task 3 审查 Minor#9：坏 ZIP、加密 entry、不支持的压缩
  算法统一转 ValueError；另钉整合审查 Minor#2：deflate 流损坏（zlib.error）与
  CRC-32 不符（解包期 BadZipFile）转「数据损坏」文案的 ValueError，与外层
  「not a valid ZIP file」区分开；
- RebuildMetadataTests 钉整合审查 Minor#1：manifest 的 product 字段与入参
  product 不一致即 fail-fast；
- PreparePagesScalarTests 钉 Task 3 审查 Minor#6：product 非 str 先 isinstance
  检查抛 ValueError。

按任务约束（只改 maven_publish.py 与 test_metadata.py），三处审查修复的钉子测试
统一放在本文件，不改动 test_prepare_pages.py。
"""

import hashlib
import json
import tempfile
import unittest
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from tools.maven_publish import (
    _parse_pom,
    _resolve_excluded_artifacts,
    load_manifest,
    prepare_pages,
    rebuild_metadata,
    save_manifest,
    sha256_file,
    write_checksums,
)

PRODUCT = "wxcount-java"
SOURCE_REPO = "qiangyt/wxcount-java"
CENTRAL_PLUGIN_VERSION = "0.12.0"
RELEASE_SHA = "a" * 40
VERSION_A = "0.9.11"
VERSION_B = "0.10.0"
TAG_A = f"v{VERSION_A}"
TAG_B = f"v{VERSION_B}"
CHECKSUM_ALGORITHMS = ("md5", "sha1", "sha256", "sha512")

# parent 是 pom packaging（只有 POM），sdk 是 jar packaging。
_ARTIFACT_CLASSIFIERS = {
    "parent": (),
    "sdk": ("", "-sources", "-javadoc"),
}


def _write_version_files(repo: Path, version: str) -> None:
    """在 repo/com/wxcount/<artifact>/<version>/ 下写一个版本的构件文件与伴生文件。"""
    for artifact_id, classifiers in _ARTIFACT_CLASSIFIERS.items():
        version_dir = repo / "com" / "wxcount" / artifact_id / version
        version_dir.mkdir(parents=True, exist_ok=True)
        file_names = [f"{artifact_id}-{version}.pom"]
        file_names += [
            f"{artifact_id}-{version}{classifier}.jar" for classifier in classifiers
        ]
        for name in file_names:
            data = f"content of {name}".encode()
            (version_dir / name).write_bytes(data)
            (version_dir / f"{name}.asc").write_bytes(f"signature of {name}\n".encode())
            for kind in ("md5", "sha1"):
                digest = hashlib.new(kind, data, usedforsecurity=False).hexdigest()
                (version_dir / f"{name}.{kind}").write_text(digest, encoding="ascii")


def _collect_entries(repo: Path, version: str) -> list[dict[str, str]]:
    """收集 repo/com 下该版本目录的全部文件为 manifest entries（路径 + 实算 SHA-256）。"""
    entries = []
    for path in sorted((repo / "com").rglob("*")):
        if path.is_file() and path.parent.name == version:
            entries.append(
                {
                    "path": path.relative_to(repo).as_posix(),
                    "sha256": sha256_file(path),
                }
            )
    return entries


def _write_manifest(repo: Path, version: str, entries: list[dict[str, str]]) -> Path:
    """按文件名契约 manifests/<product>/v<version>.json 保存一份合法 manifest。"""
    manifest = {
        "schema_version": 1,
        "product": PRODUCT,
        "source_repo": SOURCE_REPO,
        "release_tag": f"v{version}",
        "release_sha": RELEASE_SHA,
        "central_plugin_version": CENTRAL_PLUGIN_VERSION,
        "entries": entries,
    }
    manifest_dir = repo / "manifests" / PRODUCT
    manifest_dir.mkdir(parents=True, exist_ok=True)
    path = manifest_dir / f"v{version}.json"
    save_manifest(path, manifest)
    return path


def _seed_release(repo: Path, version: str) -> None:
    """写完整版本树 + 对应 manifest（全部 entry 与磁盘文件一致）。"""
    _write_version_files(repo, version)
    _write_manifest(repo, version, _collect_entries(repo, version))


def _metadata_path(repo: Path, artifact_id: str) -> Path:
    return repo / "com" / "wxcount" / artifact_id / "maven-metadata.xml"


class WriteChecksumsTests(unittest.TestCase):
    """write_checksums：伴生文件名、内容、覆盖与失败形态。"""

    def test_write_checksums_default_writes_four_sidecars(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "maven-metadata.xml"
            path.write_bytes(b"abc")
            sidecars = write_checksums(path)
            self.assertEqual(
                [sidecar.name for sidecar in sidecars],
                [f"maven-metadata.xml.{kind}" for kind in CHECKSUM_ALGORITHMS],
            )
            for sidecar, kind in zip(sidecars, CHECKSUM_ALGORITHMS):
                self.assertEqual(
                    sidecar.read_text(encoding="ascii"),
                    hashlib.new(kind, b"abc", usedforsecurity=False).hexdigest(),
                    sidecar,
                )

    def test_write_checksums_custom_algorithms(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "maven-metadata.xml"
            path.write_bytes(b"<metadata/>")
            sidecars = write_checksums(path, algorithms=("sha256",))
            self.assertEqual(sidecars, [path.parent / "maven-metadata.xml.sha256"])
            self.assertEqual(
                sidecars[0].read_text(encoding="ascii"),
                hashlib.sha256(b"<metadata/>").hexdigest(),
            )
            self.assertEqual(
                sorted(item.name for item in path.parent.iterdir()),
                ["maven-metadata.xml", "maven-metadata.xml.sha256"],
            )

    def test_write_checksums_overwrites_stale_sidecars(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "maven-metadata.xml"
            path.write_bytes(b"first")
            write_checksums(path)
            stale = path.parent / "maven-metadata.xml.sha1"
            stale.write_text("0" * 40, encoding="ascii")
            path.write_bytes(b"second")
            sidecars = write_checksums(path)
            self.assertEqual(
                sidecars[1].read_text(encoding="ascii"),
                hashlib.sha1(b"second").hexdigest(),
            )

    def test_write_checksums_missing_target_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(FileNotFoundError):
                write_checksums(Path(tmp) / "absent.xml")

    def test_write_checksums_rejects_unknown_algorithm_before_writing(self) -> None:
        """不支持 的算法名转 ValueError；逐算法落盘前先整体校验，不留部分产物。"""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "maven-metadata.xml"
            path.write_bytes(b"<metadata/>")
            with self.assertRaises(ValueError):
                write_checksums(path, algorithms=("sha256", "not-a-hash"))
            self.assertEqual(
                [item.name for item in path.parent.iterdir()], ["maven-metadata.xml"]
            )


class RebuildMetadataTests(unittest.TestCase):
    """rebuild_metadata：版本纳入规则、排序、lastUpdated、checksum 与 fail-fast。"""

    @staticmethod
    def _read_versions(metadata: Path) -> list[str]:
        root = ET.parse(metadata).getroot()
        return [node.text for node in root.findall("versioning/versions/version")]

    def test_rebuild_metadata_two_versions_sorted_with_checksums(self) -> None:
        """brief 主场景：v0.9.11 与 v0.10.0 两份 manifest，全 artifact 出 metadata。

        0.9.11 < 0.10.0 按 ComparableVersion 升序；字符串排序会得到反序
        （"0.10.0" < "0.9.11"），这条断言同时钉住排序规则。
        """
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _seed_release(repo, VERSION_A)
            _seed_release(repo, VERSION_B)

            modified = rebuild_metadata(repo, PRODUCT)

            self.assertEqual(len(modified), len(set(modified)))
            for path in modified:
                self.assertTrue(path.is_file(), path)
            expected_files = set()
            for artifact_id in _ARTIFACT_CLASSIFIERS:
                metadata = _metadata_path(repo, artifact_id)
                expected_files.add(metadata)
                expected_files.update(
                    metadata.parent / f"{metadata.name}.{kind}"
                    for kind in CHECKSUM_ALGORITHMS
                )
            self.assertEqual(set(modified), expected_files)

            for artifact_id in _ARTIFACT_CLASSIFIERS:
                metadata = _metadata_path(repo, artifact_id)
                root = ET.parse(metadata).getroot()
                self.assertEqual(root.findtext("groupId"), "com.wxcount")
                self.assertEqual(root.findtext("artifactId"), artifact_id)
                versioning = root.find("versioning")
                self.assertIsNotNone(versioning)
                self.assertEqual(
                    [node.text for node in versioning.findall("versions/version")],
                    [VERSION_A, VERSION_B],
                )
                self.assertEqual(versioning.findtext("latest"), VERSION_B)
                self.assertEqual(versioning.findtext("release"), VERSION_B)
                last_updated = versioning.findtext("lastUpdated")
                self.assertIsNotNone(last_updated)
                self.assertRegex(last_updated, r"\d{14}")
                parsed = datetime.strptime(last_updated, "%Y%m%d%H%M%S")
                now = datetime.now(timezone.utc).replace(tzinfo=None)
                # 时间窗口断言同时钉住「UTC 而非本地时区」：本地时区错位整小时即红。
                self.assertLess(abs((now - parsed).total_seconds()), 300)

                raw = metadata.read_bytes()
                for kind in CHECKSUM_ALGORITHMS:
                    sidecar = metadata.parent / f"{metadata.name}.{kind}"
                    self.assertEqual(
                        sidecar.read_text(encoding="ascii"),
                        hashlib.new(kind, raw, usedforsecurity=False).hexdigest(),
                        sidecar,
                    )

    def test_version_with_missing_pom_is_excluded_with_warning(self) -> None:
        """manifest 登记了 POM 但磁盘缺文件 → 该版本不计入，WARNING 列出版本与缺失文件。"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _seed_release(repo, VERSION_A)
            _write_version_files(repo, VERSION_B)
            entries = _collect_entries(repo, VERSION_B)
            missing_pom = (
                repo / "com" / "wxcount" / "sdk" / VERSION_B / f"sdk-{VERSION_B}.pom"
            )
            missing_pom.unlink()
            _write_manifest(repo, VERSION_B, entries)

            with self.assertLogs("tools.maven_publish", level="WARNING") as logs:
                rebuild_metadata(repo, PRODUCT)

            sdk_versions = self._read_versions(_metadata_path(repo, "sdk"))
            self.assertEqual(sdk_versions, [VERSION_A])
            # 粒度按 GAV 目录：sdk 缺 POM 只剔除 sdk 的该版本，parent 完整保留。
            parent_versions = self._read_versions(_metadata_path(repo, "parent"))
            self.assertEqual(parent_versions, [VERSION_A, VERSION_B])
            joined = "\n".join(logs.output)
            self.assertIn(VERSION_B, joined)
            self.assertIn(f"sdk-{VERSION_B}.pom", joined)

    def test_version_with_hash_mismatch_is_excluded_with_warning(self) -> None:
        """磁盘文件被篡改（SHA-256 不符）→ 该版本不计入，WARNING 指明 mismatch 文件。"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _seed_release(repo, VERSION_A)
            _write_version_files(repo, VERSION_B)
            entries = _collect_entries(repo, VERSION_B)
            tampered = (
                repo
                / "com"
                / "wxcount"
                / "sdk"
                / VERSION_B
                / f"sdk-{VERSION_B}-sources.jar"
            )
            tampered.write_bytes(b"tampered")
            _write_manifest(repo, VERSION_B, entries)

            with self.assertLogs("tools.maven_publish", level="WARNING") as logs:
                rebuild_metadata(repo, PRODUCT)

            self.assertEqual(
                self._read_versions(_metadata_path(repo, "sdk")), [VERSION_A]
            )
            joined = "\n".join(logs.output)
            self.assertIn("(sha256 mismatch)", joined)
            self.assertIn(f"sdk-{VERSION_B}-sources.jar", joined)

    def test_version_dir_without_manifest_is_not_counted(self) -> None:
        """只有磁盘目录、没有 manifest 的版本不计入——版本来源仅为清单。"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _seed_release(repo, VERSION_A)
            _write_version_files(repo, VERSION_B)

            modified = rebuild_metadata(repo, PRODUCT)

            for artifact_id in _ARTIFACT_CLASSIFIERS:
                self.assertEqual(
                    self._read_versions(_metadata_path(repo, artifact_id)), [VERSION_A]
                )
            self.assertEqual(len(modified), 10)

    def test_rebuild_overwrites_stale_metadata_and_checksums(self) -> None:
        """重写 metadata 后旧 checksum 被覆盖为与新区内容匹配的值。"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _seed_release(repo, VERSION_A)
            _seed_release(repo, VERSION_B)
            metadata = _metadata_path(repo, "sdk")
            metadata.parent.mkdir(parents=True, exist_ok=True)
            metadata.write_text("<stale/>", encoding="utf-8")
            for kind in CHECKSUM_ALGORITHMS:
                (metadata.parent / f"{metadata.name}.{kind}").write_text(
                    "0" * 128, encoding="ascii"
                )

            rebuild_metadata(repo, PRODUCT)

            root = ET.parse(metadata).getroot()
            self.assertEqual(root.findtext("artifactId"), "sdk")
            self.assertEqual(
                self._read_versions(metadata), [VERSION_A, VERSION_B]
            )
            raw = metadata.read_bytes()
            for kind in CHECKSUM_ALGORITHMS:
                sidecar = metadata.parent / f"{metadata.name}.{kind}"
                self.assertEqual(
                    sidecar.read_text(encoding="ascii"),
                    hashlib.new(kind, raw, usedforsecurity=False).hexdigest(),
                    sidecar,
                )

    def test_artifact_without_any_valid_version_writes_nothing(self) -> None:
        """某个 artifact 全部版本都不可验证 → 该 artifact 不写 metadata（WARNING），其他照常。"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _write_version_files(repo, VERSION_A)
            entries = _collect_entries(repo, VERSION_A)
            (repo / "com" / "wxcount" / "sdk" / VERSION_A / f"sdk-{VERSION_A}.pom").unlink()
            _write_manifest(repo, VERSION_A, entries)

            with self.assertLogs("tools.maven_publish", level="WARNING") as logs:
                modified = rebuild_metadata(repo, PRODUCT)

            self.assertFalse(_metadata_path(repo, "sdk").exists())
            self.assertTrue(_metadata_path(repo, "parent").is_file())
            self.assertTrue(
                all("parent" in str(path) for path in modified), modified
            )
            self.assertIn(
                "no version passed file verification", "\n".join(logs.output)
            )

    def test_version_without_registered_pom_or_asc_is_excluded_with_warning(self) -> None:
        """Finding 5 回归：manifest 只登记 .jar（未登记 .pom 或 .asc）或只登记 .pom 无 .asc，
        即使已登记文件存在且 hash 正确，也必须剔除出 metadata 并打 WARNING。"""
        with self.subTest(case="jar-only"), tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _seed_release(repo, VERSION_A)
            jar_path = repo / "com" / "wxcount" / "sdk" / VERSION_B / f"sdk-{VERSION_B}.jar"
            jar_path.parent.mkdir(parents=True)
            jar_path.write_bytes(b"jar-only-bytes")
            _write_manifest(
                repo,
                VERSION_B,
                [
                    {
                        "path": jar_path.relative_to(repo).as_posix(),
                        "sha256": sha256_file(jar_path),
                    }
                ],
            )
            with self.assertLogs("tools.maven_publish", level="WARNING") as logs:
                rebuild_metadata(repo, PRODUCT)
            self.assertEqual(self._read_versions(_metadata_path(repo, "sdk")), [VERSION_A])
            joined = "\n".join(logs.output)
            self.assertIn(VERSION_B, joined)
            self.assertIn(".pom", joined)
            self.assertIn(".asc", joined)

        with self.subTest(case="pom-without-asc"), tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _seed_release(repo, VERSION_A)
            pom_path = repo / "com" / "wxcount" / "sdk" / VERSION_B / f"sdk-{VERSION_B}.pom"
            pom_path.parent.mkdir(parents=True)
            pom_path.write_bytes(b"<project/>")
            _write_manifest(
                repo,
                VERSION_B,
                [
                    {
                        "path": pom_path.relative_to(repo).as_posix(),
                        "sha256": sha256_file(pom_path),
                    }
                ],
            )
            with self.assertLogs("tools.maven_publish", level="WARNING") as logs:
                rebuild_metadata(repo, PRODUCT)
            self.assertEqual(self._read_versions(_metadata_path(repo, "sdk")), [VERSION_A])
            joined = "\n".join(logs.output)
            self.assertIn(VERSION_B, joined)
            self.assertIn(".asc", joined)

    def test_rebuild_without_manifests_returns_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            self.assertEqual(rebuild_metadata(repo, PRODUCT), [])
            (repo / "manifests" / PRODUCT).mkdir(parents=True)
            self.assertEqual(rebuild_metadata(repo, PRODUCT), [])

    def test_rebuild_rejects_invalid_product_and_bad_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            repo.mkdir()
            for case, value in (
                ("unknown product", "unknown-product"),
                ("non-string product", 123),
                ("unhashable product", ["wxcount-java"]),
            ):
                with self.subTest(case=case), self.assertRaises(ValueError):
                    rebuild_metadata(repo, value)
            with self.subTest(case="missing repo"), self.assertRaises(
                FileNotFoundError
            ):
                rebuild_metadata(base / "absent", PRODUCT)
            (base / "afile").write_text("x", encoding="utf-8")
            with self.subTest(case="repo is a file"), self.assertRaises(
                NotADirectoryError
            ):
                rebuild_metadata(base / "afile", PRODUCT)

    def test_rebuild_fails_fast_on_manifest_that_fails_task1_validation(self) -> None:
        """任一 manifest 过不了 Task 1 校验即 fail-fast，不产出任何 metadata。"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _seed_release(repo, VERSION_A)
            broken = {
                "schema_version": 1,
                "product": PRODUCT,
                "source_repo": SOURCE_REPO,
                "release_tag": TAG_B,
                "release_sha": "z" * 40,
                "central_plugin_version": CENTRAL_PLUGIN_VERSION,
                "entries": [],
            }
            path = repo / "manifests" / PRODUCT / f"{TAG_B}.json"
            path.write_text(json.dumps(broken), encoding="utf-8")
            with self.assertRaises(ValueError):
                rebuild_metadata(repo, PRODUCT)
            self.assertFalse(_metadata_path(repo, "parent").exists())

    def test_rebuild_fails_on_manifest_file_name_mismatch(self) -> None:
        """文件名必须与 release_tag 一致（manifests/<product>/<release_tag>.json 契约）。"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _seed_release(repo, VERSION_A)
            source = repo / "manifests" / PRODUCT / f"{TAG_A}.json"
            renamed = repo / "manifests" / PRODUCT / "renamed.json"
            renamed.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "renamed.json"):
                rebuild_metadata(repo, PRODUCT)

    def test_rebuild_fails_on_entry_version_mismatch(self) -> None:
        """entry 路径的版本段必须与 manifest 的 release_tag 一致，否则 fail-fast。"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _seed_release(repo, VERSION_A)
            _write_version_files(repo, VERSION_B)
            entries = _collect_entries(repo, VERSION_B)
            bogus = {
                "path": "com/wxcount/sdk/9.9.9/sdk-9.9.9.pom",
                "sha256": "b" * 64,
            }
            _write_manifest(repo, VERSION_B, entries[:1] + [bogus])
            with self.assertRaisesRegex(ValueError, "9.9.9"):
                rebuild_metadata(repo, PRODUCT)

    def test_rebuild_fails_on_manifest_product_mismatch(self) -> None:
        """整合审查 Minor#1 钉子：manifest 的 product 字段必须与入参 product 一致。

        文件放在 manifests/<product>/ 目录下、内容却写了别的产品——这是手改或
        误放才会出现的状态，放行会把别产品的版本混进本产品的 <versions>。
        fixture 的其余字段全部合法（entries=[] 过 schema、文件名与 release_tag
        一致），保证失败确实来自 product 一致性校验本身。
        """
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            misplaced = {
                "schema_version": 1,
                "product": "kailash",
                "source_repo": "qiangyt/kailash",
                "release_tag": "v1.0.0",
                "release_sha": "c" * 40,
                "central_plugin_version": CENTRAL_PLUGIN_VERSION,
                "entries": [],
            }
            path = repo / "manifests" / PRODUCT / "v1.0.0.json"
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps(misplaced), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "kailash"):
                rebuild_metadata(repo, PRODUCT)
            self.assertFalse(_metadata_path(repo, "parent").exists())


class EmptyExcludeArtifactsTests(unittest.TestCase):
    """Task 3 审查 Important#1：空 <excludeArtifacts/> 视为未声明（继承上层）。

    Maven Xpp3Dom 合并语义：dominant（profile）元素没有子元素时，recessive
    （pluginManagement）的同名子元素按名合并保留——即空元素实测行为是继承，
    不是显式空清单。修复前空元素返回 []，会把上层排除清单抹掉。
    """

    @staticmethod
    def _resolve(tmp: Path, pom_text: str) -> frozenset[str]:
        pom = tmp / "pom.xml"
        pom.write_text(pom_text, encoding="utf-8")
        return _resolve_excluded_artifacts(_parse_pom(pom))

    def test_empty_exclude_artifacts_element_inherits_plugin_management(self) -> None:
        for empty_form in (
            "<excludeArtifacts/>",
            "<excludeArtifacts></excludeArtifacts>",
            "<excludeArtifacts>   </excludeArtifacts>",
        ):
            with self.subTest(empty_form=empty_form), tempfile.TemporaryDirectory() as tmp:
                pom_text = f"""<project xmlns="http://maven.apache.org/POM/4.0.0">
  <modelVersion>4.0.0</modelVersion>
  <groupId>com.wxcount</groupId>
  <artifactId>parent</artifactId>
  <version>1.0.0</version>
  <packaging>pom</packaging>
  <build>
    <pluginManagement>
      <plugins>
        <plugin>
          <groupId>org.sonatype.central</groupId>
          <artifactId>central-publishing-maven-plugin</artifactId>
          <version>{CENTRAL_PLUGIN_VERSION}</version>
          <configuration>
            <excludeArtifacts><excludeArtifact>app</excludeArtifact></excludeArtifacts>
          </configuration>
        </plugin>
      </plugins>
    </pluginManagement>
  </build>
  <profiles>
    <profile>
      <id>release</id>
      <build>
        <plugins>
          <plugin>
            <groupId>org.sonatype.central</groupId>
            <artifactId>central-publishing-maven-plugin</artifactId>
            <extensions>true</extensions>
            <configuration>
              {empty_form}
            </configuration>
          </plugin>
        </plugins>
      </build>
    </profile>
  </profiles>
</project>
"""
                self.assertEqual(self._resolve(Path(tmp), pom_text), frozenset({"app"}))


def _patch_zip_header(
    bundle: Path, *, method: int | None = None, flags: int | None = None
) -> None:
    """直接改写 ZIP 头部字段，构造 stdlib zipfile 拒绝写出的 entry 形态。

    局部文件头（PK\\x03\\x04）：general-purpose flag 在偏移 6、压缩方法在偏移 8；
    中央目录（PK\\x01\\x02）：flag 在偏移 8、压缩方法在偏移 10。写入路径会把
    ZipInfo 预设的 flag_bits 清零（``zinfo.flag_bits = 0x00``）并在
    ``_check_compression`` 拒绝未知压缩方法，所以这两类形态只能写字节补丁。
    """
    raw = bytearray(bundle.read_bytes())
    for signature, flag_offset, method_offset in (
        (b"PK\x03\x04", 6, 8),
        (b"PK\x01\x02", 8, 10),
    ):
        index = 0
        while True:
            index = raw.find(signature, index)
            if index < 0:
                break
            if flags is not None:
                raw[index + flag_offset:index + flag_offset + 2] = flags.to_bytes(
                    2, "little"
                )
            if method is not None:
                raw[index + method_offset:index + method_offset + 2] = (
                    method.to_bytes(2, "little")
                )
            index += 4
    bundle.write_bytes(bytes(raw))


def _patch_first_entry_payload(bundle: Path, offset: int, value: int) -> None:
    """改写第一个 entry 局部文件头 payload 区的一个字节，构造 entry 数据损坏。

    局部文件头（PK\\x03\\x04）定长 30 字节，紧跟文件名与 extra，payload 从
    ``30 + 文件名长 + extra 长`` 开始。写路径拒绝构造「解压中途损坏」的 entry，
    所以只能改已写好的字节。
    """
    raw = bytearray(bundle.read_bytes())
    header = raw.find(b"PK\x03\x04")
    name_len = int.from_bytes(raw[header + 26:header + 28], "little")
    extra_len = int.from_bytes(raw[header + 28:header + 30], "little")
    raw[header + 30 + name_len + extra_len + offset] = value
    bundle.write_bytes(bytes(raw))


class BundleReadErrorsTests(unittest.TestCase):
    """Task 3 审查 Minor#9：bundle 打不开的各类形态统一转 ValueError。

    prepare_pages 的异常契约：bundle 内容问题抛 ValueError。加密 entry 缺密码
    读取抛 RuntimeError、不支持的压缩算法抛 NotImplementedError，都必须转成
    ValueError；坏 ZIP 由外层 BadZipFile 分支转 ValueError。三个形态各一个钉子。
    prepare_pages 的标量与文件存在性检查在最前，bundle 读取之前需要合法的
    reactor POM 与占位公钥文件。
    """

    _MINIMAL_ROOT_POM = """<project xmlns="http://maven.apache.org/POM/4.0.0">
  <modelVersion>4.0.0</modelVersion>
  <groupId>com.wxcount</groupId>
  <artifactId>parent</artifactId>
  <version>1.0.0</version>
  <packaging>pom</packaging>
  <modules>
    <module>sdk</module>
  </modules>
  <build>
    <pluginManagement>
      <plugins>
        <plugin>
          <groupId>org.sonatype.central</groupId>
          <artifactId>central-publishing-maven-plugin</artifactId>
          <version>0.12.0</version>
          <configuration>
            <publishingServerId>central</publishingServerId>
          </configuration>
        </plugin>
      </plugins>
    </pluginManagement>
  </build>
</project>
"""

    _MINIMAL_MODULE_POM = """<project xmlns="http://maven.apache.org/POM/4.0.0">
  <modelVersion>4.0.0</modelVersion>
  <parent>
    <groupId>com.wxcount</groupId>
    <artifactId>parent</artifactId>
    <version>1.0.0</version>
  </parent>
  <artifactId>sdk</artifactId>
</project>
"""

    def _call(self, base: Path, bundle: Path) -> None:
        (base / "pom.xml").write_text(self._MINIMAL_ROOT_POM, encoding="utf-8")
        (base / "sdk").mkdir()
        (base / "sdk" / "pom.xml").write_text(self._MINIMAL_MODULE_POM, encoding="utf-8")
        # 公钥内容不会被解析（bundle 读取在 gpg 验签之前失败），只需文件存在。
        (base / "public-key.asc").write_bytes(b"placeholder public key\n")
        prepare_pages(
            bundle=bundle,
            root_pom=base / "pom.xml",
            product=PRODUCT,
            release_tag="v1.0.0",
            release_sha=RELEASE_SHA,
            source_repo=SOURCE_REPO,
            version="1.0.0",
            central_plugin_version=CENTRAL_PLUGIN_VERSION,
            public_key=base / "public-key.asc",
            output_dir=base / "staging",
        )

    def test_bad_zip_bundle_raises_value_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bundle = base / "central-bundle.zip"
            bundle.write_bytes(b"this is not a zip archive")
            with self.assertRaisesRegex(ValueError, "not a valid ZIP file"):
                self._call(base, bundle)

    @staticmethod
    def _single_entry_bundle(bundle: Path, name: str) -> None:
        """写一个只含普通文件 entry 的 ZIP。

        用 ZipInfo 显式给普通文件 mode 位：zipfile 写入时对 external_attr==0 的
        entry 缺省填 0o600<<16，会被 _read_bundle 的非普通文件检查拒掉。
        """
        info = zipfile.ZipInfo(name)
        info.external_attr = 0o100644 << 16
        with zipfile.ZipFile(bundle, "w") as archive:
            archive.writestr(info, b"pom content")

    def test_encrypted_entry_raises_value_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bundle = base / "central-bundle.zip"
            self._single_entry_bundle(bundle, "com/wxcount/sdk/1.0.0/sdk-1.0.0.pom")
            # ZIP 加密标志位（bit 0）：无密码读取抛 RuntimeError，写路径会清零
            # 预设 flag，只能字节补丁打上。
            _patch_zip_header(bundle, flags=0x1)
            with self.assertRaisesRegex(ValueError, "encrypted"):
                self._call(base, bundle)

    def test_unsupported_compression_entry_raises_value_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bundle = base / "central-bundle.zip"
            self._single_entry_bundle(bundle, "com/wxcount/sdk/1.0.0/sdk-1.0.0.pom")
            # 压缩方法 9（Deflate64）：stdlib zipfile 不支持，读取抛
            # NotImplementedError；写路径 _check_compression 直接拒绝，只能补丁。
            _patch_zip_header(bundle, method=9)
            with self.assertRaisesRegex(
                ValueError, "compression method is not supported"
            ):
                self._call(base, bundle)

    def test_deflate_data_corruption_raises_value_error(self) -> None:
        """整合审查 Minor#2 钉子：deflate 流损坏抛 zlib.error，必须转成
        「数据损坏」文案的 ValueError，不能让 zlib.error 裸逃出 _read_bundle。"""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bundle = base / "central-bundle.zip"
            info = zipfile.ZipInfo("com/wxcount/sdk/1.0.0/sdk-1.0.0.pom")
            info.external_attr = 0o100644 << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            with zipfile.ZipFile(bundle, "w") as archive:
                archive.writestr(info, b"pom content " * 16)
            # deflate 首字节的 bit1-2 是 BTYPE：写成保留值 0b11（0x06 = BFINAL 0
            # + BTYPE 11）会让 zlib 在第一个块头上立刻抛 zlib.error
            # （"invalid block type"），确定性不依赖 zlib 版本。
            _patch_first_entry_payload(bundle, offset=0, value=0x06)
            with self.assertRaisesRegex(ValueError, "data is corrupt"):
                self._call(base, bundle)

    def test_crc_mismatch_message_distinguishes_corruption(self) -> None:
        """整合审查 Minor#2 钉子：CRC-32 不符是「ZIP 结构合法、entry 数据损坏」，
        必须报数据损坏文案，不能沿用外层「not a valid ZIP file」的误导说法。"""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bundle = base / "central-bundle.zip"
            self._single_entry_bundle(bundle, "com/wxcount/sdk/1.0.0/sdk-1.0.0.pom")
            # 改 payload 一个字节：存储型 entry 解压照常成功、内容变化，
            # 读到结尾时 CRC-32 校验失败（BadZipFile "Bad CRC-32"）。
            _patch_first_entry_payload(bundle, offset=3, value=0xFF)
            with self.assertRaises(ValueError) as ctx:
                self._call(base, bundle)
            message = str(ctx.exception)
            self.assertIn("data is corrupt", message)
            self.assertIn("CRC-32", message)
            self.assertNotIn("not a valid ZIP file", message)


class PreparePagesScalarTests(unittest.TestCase):
    """Task 3 审查 Minor#6：product 非 str 先 isinstance 检查抛 ValueError。

    修复前非 hashable 的 product（如 list）在 frozenset 成员判断处抛 TypeError；
    修复后统一 ValueError。标量校验位于 prepare_pages 第一步，无需任何 fixture 文件。
    """

    def test_product_must_be_string(self) -> None:
        for product in (123, ["wxcount-java"], None):
            with self.subTest(product=product), self.assertRaises(ValueError):
                prepare_pages(
                    bundle=Path("absent-bundle.zip"),
                    root_pom=Path("absent-pom.xml"),
                    product=product,
                    release_tag="v1.0.0",
                    release_sha=RELEASE_SHA,
                    source_repo=SOURCE_REPO,
                    version="1.0.0",
                    central_plugin_version=CENTRAL_PLUGIN_VERSION,
                    public_key=Path("absent-key.asc"),
                    output_dir=Path("absent-output"),
                )


if __name__ == "__main__":
    unittest.main()

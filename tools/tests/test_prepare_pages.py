"""parse_reactor 与 prepare_pages 的测试。

fixture 形态说明（与真实仓根 POM 对齐，2026-12-08 实查三仓根 POM）：

- wxcount-java / kailash 形态：顶层 ``build/pluginManagement/plugins`` 里配置
  Central 插件（含 ``excludeArtifacts``），release profile 只补 ``extensions=true``；
- wxcount-iam 形态：顶层 pluginManagement 只钉版本，配置（含 ``excludeArtifacts``）
  写在 release profile 的插件声明里；
- 覆盖形态：pluginManagement 与 release profile 都声明 ``excludeArtifacts``——
  按 Maven Xpp3Dom 合并语义，profile 的整棵 ``excludeArtifacts`` 子树替换
  pluginManagement 的同名子树（「覆盖」），其余配置元素照常继承（「合并」）。

bundle 形态说明（实查 wxcount-framework-test/target/central-publishing/
central-bundle.zip，插件 0.11.0 产物）：每个构件文件 X 含 ``X``、``X.asc``、
``X.md5``、``X.sha1``、``X.sha256``、``X.sha512``；``.asc`` 自身没有 checksum
伴生文件。本套件主 fixture 只带 md5/sha1（期望集合的最小必需形态），另设一个
测试覆盖「真实 bundle 多带 sha256/sha512 也接受并校验」。
"""

import hashlib
import os
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from tools.maven_publish import (
    ModuleInfo,
    load_manifest,
    parse_reactor,
    prepare_pages,
    verify_signatures,
)

VERSION = "1.0.0"
RELEASE_TAG = "v1.0.0"
RELEASE_SHA = "a" * 40
SOURCE_REPO = "qiangyt/wxcount-java"
CENTRAL_PLUGIN_VERSION = "0.12.0"
PUBLISHER_USER = "Test Publisher <test-publisher@example.invalid>"
ROGUE_USER = "Rogue Signer <rogue@example.invalid>"

# 每个模块的构件文件 classifier 清单；parent 是 pom packaging，只有 POM。
_ARTIFACT_CLASSIFIERS = {
    "parent": (),
    "sdk": ("", "-sources", "-javadoc", "-tests"),
    "app": ("", "-sources", "-javadoc"),
}


def _gpg_run(gnupghome: Path, *args: str) -> subprocess.CompletedProcess:
    env = dict(os.environ, GNUPGHOME=str(gnupghome))
    return subprocess.run(
        ["gpg", "--batch", "--pinentry-mode", "loopback", *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def _generate_signing_key(gnupghome: Path, user_id: str) -> None:
    result = _gpg_run(
        gnupghome,
        "--passphrase",
        "",
        "--quick-generate-key",
        user_id,
        "rsa2048",
        "sign",
        "never",
    )
    if result.returncode != 0:
        raise RuntimeError(f"gpg key generation failed for {user_id!r}: {result.stderr}")


def _sign_file(gnupghome: Path, user_id: str, path: Path) -> None:
    result = _gpg_run(
        gnupghome,
        "--passphrase",
        "",
        "--local-user",
        user_id,
        "--armor",
        "--detach-sign",
        "--output",
        f"{path}.asc",
        str(path),
    )
    if result.returncode != 0:
        raise RuntimeError(f"gpg signing failed for {path}: {result.stderr}")


def _exclude_artifacts_xml(*artifact_ids: str) -> str:
    if not artifact_ids:
        return ""
    items = "".join(f"<excludeArtifact>{aid}</excludeArtifact>" for aid in artifact_ids)
    return f"<excludeArtifacts>{items}</excludeArtifacts>"


def root_pom_javalike(*excludes: str) -> str:
    """wxcount-java / kailash 形态：配置在顶层 pluginManagement，profile 仅补 extensions。"""
    return f"""<project xmlns="http://maven.apache.org/POM/4.0.0">
  <modelVersion>4.0.0</modelVersion>
  <groupId>com.wxcount</groupId>
  <artifactId>parent</artifactId>
  <version>1.0.0</version>
  <packaging>pom</packaging>
  <modules>
    <module>sdk</module>
    <module>app</module>
  </modules>
  <build>
    <pluginManagement>
      <plugins>
        <plugin>
          <groupId>org.sonatype.central</groupId>
          <artifactId>central-publishing-maven-plugin</artifactId>
          <version>{CENTRAL_PLUGIN_VERSION}</version>
          <configuration>
            <publishingServerId>central</publishingServerId>
            <autoPublish>false</autoPublish>
            {_exclude_artifacts_xml(*excludes)}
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
          </plugin>
        </plugins>
      </build>
    </profile>
  </profiles>
</project>
"""


def root_pom_iamlike(*excludes: str) -> str:
    """wxcount-iam 形态：pluginManagement 只钉版本，excludeArtifacts 在 release profile。"""
    return f"""<project xmlns="http://maven.apache.org/POM/4.0.0">
  <modelVersion>4.0.0</modelVersion>
  <groupId>com.wxcount</groupId>
  <artifactId>parent</artifactId>
  <version>1.0.0</version>
  <packaging>pom</packaging>
  <modules>
    <module>sdk</module>
    <module>app</module>
  </modules>
  <build>
    <pluginManagement>
      <plugins>
        <plugin>
          <groupId>org.sonatype.central</groupId>
          <artifactId>central-publishing-maven-plugin</artifactId>
          <version>{CENTRAL_PLUGIN_VERSION}</version>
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
              <publishingServerId>central</publishingServerId>
              {_exclude_artifacts_xml(*excludes)}
            </configuration>
          </plugin>
        </plugins>
      </build>
    </profile>
  </profiles>
</project>
"""


def root_pom_bare() -> str:
    """brief 给出的裸根 POM：不含任何 Central 插件配置。"""
    return """<project xmlns="http://maven.apache.org/POM/4.0.0">
  <modelVersion>4.0.0</modelVersion>
  <groupId>com.wxcount</groupId>
  <artifactId>parent</artifactId>
  <version>1.0.0</version>
  <packaging>pom</packaging>
  <modules>
    <module>sdk</module>
    <module>app</module>
  </modules>
</project>
"""


def module_pom_xml(
    artifact_id: str,
    packaging: str = "jar",
    test_jar: bool = False,
    modules: tuple[str, ...] = (),
) -> str:
    """真实形态模块 POM：parent 引用 + 自身 artifactId，groupId 从 parent 继承。"""
    build = ""
    if test_jar:
        build = """  <build>
    <plugins>
      <plugin>
        <groupId>org.apache.maven.plugins</groupId>
        <artifactId>maven-jar-plugin</artifactId>
        <executions>
          <execution>
            <id>attach-test-jar</id>
            <goals>
              <goal>test-jar</goal>
            </goals>
          </execution>
        </executions>
      </plugin>
    </plugins>
  </build>
"""
    modules_xml = ""
    if modules:
        items = "".join(f"    <module>{name}</module>\n" for name in modules)
        modules_xml = f"  <modules>\n{items}  </modules>\n"
    packaging_xml = ""
    if packaging != "jar":
        packaging_xml = f"\n  <packaging>{packaging}</packaging>"
    return f"""<project xmlns="http://maven.apache.org/POM/4.0.0">
  <modelVersion>4.0.0</modelVersion>
  <parent>
    <groupId>com.wxcount</groupId>
    <artifactId>parent</artifactId>
    <version>1.0.0</version>
  </parent>
  <artifactId>{artifact_id}</artifactId>{packaging_xml}
{modules_xml}{build}</project>
"""


def write_reactor(base: Path, root_pom_text: str) -> Path:
    (base / "pom.xml").write_text(root_pom_text, encoding="utf-8")
    for artifact_id, test_jar in (("sdk", True), ("app", False)):
        module_dir = base / artifact_id
        module_dir.mkdir()
        (module_dir / "pom.xml").write_text(
            module_pom_xml(artifact_id, test_jar=test_jar), encoding="utf-8"
        )
    return base / "pom.xml"


class ReactorParsingTests(unittest.TestCase):
    """parse_reactor：模块枚举、test-jar 检测、namespace 处理与 fail-fast。"""

    def test_parse_reactor_maps_modules_and_test_jar(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root_pom = write_reactor(Path(tmp), root_pom_javalike())
            modules = parse_reactor(root_pom)
            self.assertEqual(
                modules,
                {
                    "sdk": ModuleInfo(
                        artifact_id="sdk",
                        packaging="jar",
                        module_dir=Path("sdk"),
                        attach_test_jar=True,
                    ),
                    "app": ModuleInfo(
                        artifact_id="app",
                        packaging="jar",
                        module_dir=Path("app"),
                        attach_test_jar=False,
                    ),
                },
            )

    def test_parse_reactor_includes_aggregator_and_nested_modules(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root_pom_text = root_pom_javalike().replace(
                "  <modules>\n    <module>sdk</module>\n    <module>app</module>\n  </modules>",
                "  <modules>\n"
                "    <module>sdk</module>\n"
                "    <module>app</module>\n"
                "    <module>server</module>\n"
                "  </modules>",
            )
            write_reactor(base, root_pom_text)
            (base / "server").mkdir()
            (base / "server" / "pom.xml").write_text(
                module_pom_xml("server", packaging="pom", modules=("core",)),
                encoding="utf-8",
            )
            (base / "server" / "core").mkdir()
            (base / "server" / "core" / "pom.xml").write_text(
                module_pom_xml("core"), encoding="utf-8"
            )
            modules = parse_reactor(base / "pom.xml")
            self.assertEqual(
                sorted(modules),
                ["app", "core", "sdk", "server"],
            )
            self.assertEqual(modules["server"].packaging, "pom")
            self.assertEqual(modules["core"].module_dir, Path("server/core"))

    def test_parse_reactor_accepts_pom_without_namespace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            write_reactor(
                base,
                root_pom_javalike().replace(
                    '<project xmlns="http://maven.apache.org/POM/4.0.0">', "<project>"
                ),
            )
            for module_dir in ("sdk", "app"):
                pom = base / module_dir / "pom.xml"
                pom.write_text(
                    pom.read_text(encoding="utf-8").replace(
                        '<project xmlns="http://maven.apache.org/POM/4.0.0">',
                        "<project>",
                    ),
                    encoding="utf-8",
                )
            self.assertEqual(sorted(parse_reactor(base / "pom.xml")), ["app", "sdk"])

    def test_parse_reactor_fails_when_module_pom_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "pom.xml").write_text(root_pom_javalike(), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "sdk"):
                parse_reactor(base / "pom.xml")

    def test_parse_reactor_fails_on_duplicate_artifact_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "pom.xml").write_text(root_pom_javalike(), encoding="utf-8")
            for module_dir in ("sdk", "app"):
                (base / module_dir).mkdir()
                (base / module_dir / "pom.xml").write_text(
                    module_pom_xml("same-name"), encoding="utf-8"
                )
            with self.assertRaisesRegex(ValueError, "same-name"):
                parse_reactor(base / "pom.xml")


class PreparePagesTestBase(unittest.TestCase):
    """prepare_pages 测试公共设施：密钥对、reactor fixture、bundle fixture。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls._class_tmp = tempfile.TemporaryDirectory()
        cls.class_root = Path(cls._class_tmp.name)
        cls.gnupghome = cls.class_root / "gnupghome"
        cls.gnupghome.mkdir(mode=0o700)
        _generate_signing_key(cls.gnupghome, PUBLISHER_USER)
        _generate_signing_key(cls.gnupghome, ROGUE_USER)
        cls.public_key = cls.class_root / "publisher-public.asc"
        exported = _gpg_run(cls.gnupghome, "--armor", "--export", PUBLISHER_USER)
        if exported.returncode != 0:
            raise RuntimeError(f"gpg export failed: {exported.stderr}")
        cls.public_key.write_text(exported.stdout, encoding="utf-8")

    @classmethod
    def tearDownClass(cls) -> None:
        cls._class_tmp.cleanup()

    def build_bundle(
        self,
        base: Path,
        root_pom_text: str = root_pom_javalike(),
        included: set[str] = frozenset({"parent", "sdk", "app"}),
        omit: frozenset[str] = frozenset(),
        rogue_files: frozenset[str] = frozenset(),
        checksum_kinds: tuple[str, ...] = ("md5", "sha1"),
    ) -> tuple[Path, Path]:
        """生成 reactor（base/reactor）+ 仓库树（base/repo，含签名/checksum），打成
        central-bundle.zip，返回 (bundle, root_pom)。"""
        reactor = base / "reactor"
        repo = base / "repo"
        reactor.mkdir()
        repo.mkdir()
        root_pom = write_reactor(reactor, root_pom_text)
        for artifact_id, classifiers in _ARTIFACT_CLASSIFIERS.items():
            if artifact_id not in included:
                continue
            version_dir = repo / "com" / "wxcount" / artifact_id / VERSION
            artifact_paths = [version_dir / f"{artifact_id}-{VERSION}.pom"]
            if artifact_id != "parent":
                artifact_paths.extend(
                    version_dir / f"{artifact_id}-{VERSION}{classifier}.jar"
                    for classifier in classifiers
                )
            for artifact_path in artifact_paths:
                relative = artifact_path.relative_to(repo).as_posix()
                if relative in omit:
                    continue
                artifact_path.parent.mkdir(parents=True, exist_ok=True)
                data = f"content of {relative}".encode()
                artifact_path.write_bytes(data)
                signer = ROGUE_USER if relative in rogue_files else PUBLISHER_USER
                _sign_file(self.gnupghome, signer, artifact_path)
                for kind in checksum_kinds:
                    digest = hashlib.new(kind, data).hexdigest()
                    (version_dir / f"{artifact_path.name}.{kind}").write_text(digest)
        bundle = base / "central-bundle.zip"
        with zipfile.ZipFile(bundle, "w") as zf:
            for file in sorted(repo.rglob("*")):
                if file.is_file():
                    zf.write(file, file.relative_to(repo).as_posix())
        return bundle, root_pom

    def append_entries(self, bundle: Path, extras: list[tuple[object, bytes]]) -> None:
        """把 (name 或 ZipInfo, data) 追加进既有 ZIP；支持重复名与非法名。"""
        with zipfile.ZipFile(bundle) as src:
            names = src.namelist()
            contents = {name: src.read(name) for name in names}
        with zipfile.ZipFile(bundle, "w") as dst:
            for name in names:
                dst.writestr(name, contents[name])
            for extra in extras:
                dst.writestr(*extra)

    def rewrite_entry(self, bundle: Path, name: str, data: bytes) -> None:
        with zipfile.ZipFile(bundle) as src:
            names = src.namelist()
            contents = {entry: src.read(entry) for entry in names}
        contents[name] = data
        with zipfile.ZipFile(bundle, "w") as dst:
            for entry in names:
                dst.writestr(entry, contents[entry])

    def call_prepare(
        self,
        bundle: Path,
        root_pom: Path,
        output_dir: Path,
        *,
        product: str = "wxcount-java",
        release_tag: str = RELEASE_TAG,
        release_sha: str = RELEASE_SHA,
        source_repo: str = SOURCE_REPO,
        version: str = VERSION,
        central_plugin_version: str = CENTRAL_PLUGIN_VERSION,
        public_key: Path | None = None,
    ) -> Path:
        return prepare_pages(
            bundle=bundle,
            root_pom=root_pom,
            product=product,
            release_tag=release_tag,
            release_sha=release_sha,
            source_repo=source_repo,
            version=version,
            central_plugin_version=central_plugin_version,
            public_key=public_key if public_key is not None else self.public_key,
            output_dir=output_dir,
        )


class PreparePagesTests(PreparePagesTestBase):
    """主流程：staging 布局、manifest、bundle 安全面、验签与 fail-fast。"""

    def test_prepare_pages_stages_all_modules_and_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bundle, root_pom = self.build_bundle(base)
            output_dir = base / "staging"
            result = self.call_prepare(bundle, root_pom, output_dir)
            self.assertEqual(result, output_dir)

            manifest = load_manifest(output_dir / "release-manifest.json")
            with zipfile.ZipFile(bundle) as zf:
                bundle_count = len(
                    [name for name in zf.namelist() if not name.endswith("/")]
                )
            entries = manifest["entries"]
            self.assertEqual(len(entries), bundle_count)
            self.assertEqual(
                [entry["path"] for entry in entries],
                sorted(entry["path"] for entry in entries),
            )

            repo = output_dir / "repo"
            staged_files = {
                path.relative_to(repo).as_posix()
                for path in repo.rglob("*")
                if path.is_file()
            }
            self.assertEqual(staged_files, {entry["path"] for entry in entries})
            self.assertEqual(
                sorted(path.name for path in (repo / "com" / "wxcount").iterdir()),
                ["app", "parent", "sdk"],
            )
            sdk_dir = repo / "com" / "wxcount" / "sdk" / VERSION
            self.assertTrue((sdk_dir / f"sdk-{VERSION}-tests.jar").exists())
            parent_dir = repo / "com" / "wxcount" / "parent" / VERSION
            self.assertFalse((parent_dir / f"parent-{VERSION}.jar").exists())
            self.assertEqual(
                sorted(path.name for path in parent_dir.iterdir()),
                [
                    f"parent-{VERSION}.pom",
                    f"parent-{VERSION}.pom.asc",
                    f"parent-{VERSION}.pom.md5",
                    f"parent-{VERSION}.pom.sha1",
                ],
            )
            # manifest 记录的是原始 bundle entry 的 SHA-256，与解包内容一致。
            staged_pom = parent_dir / f"parent-{VERSION}.pom"
            entry = next(
                entry
                for entry in entries
                if entry["path"] == f"com/wxcount/parent/{VERSION}/parent-{VERSION}.pom"
            )
            self.assertEqual(
                entry["sha256"], hashlib.sha256(staged_pom.read_bytes()).hexdigest()
            )

    def test_prepare_pages_accepts_real_bundle_checksum_shape(self) -> None:
        """真实 central-bundle 多带 sha256/sha512 伴生文件时同样接受并校验。

        五类构件文件 ×（本体 + asc + 4 种 checksum）= 30 构件 × 2 + ...：parent 1 构件
        文件、sdk 5、app 4，共 10 个构件文件，每个 6 个 entry → 60。"""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bundle, root_pom = self.build_bundle(
                base, checksum_kinds=("md5", "sha1", "sha256", "sha512")
            )
            output_dir = base / "staging"
            result = self.call_prepare(bundle, root_pom, output_dir)
            manifest = load_manifest(result / "release-manifest.json")
            self.assertEqual(len(manifest["entries"]), 60)

    def test_prepare_pages_missing_artifact_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bundle, root_pom = self.build_bundle(
                base, omit=frozenset({f"com/wxcount/sdk/{VERSION}/sdk-{VERSION}.jar"})
            )
            output_dir = base / "staging"
            with self.assertRaisesRegex(ValueError, "sdk"):
                self.call_prepare(bundle, root_pom, output_dir)
            self.assertFalse(output_dir.exists())

    def test_prepare_pages_rejects_evil_entry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bundle, root_pom = self.build_bundle(base)
            self.append_entries(bundle, [("../evil", b"evil")])
            with self.assertRaises(ValueError):
                self.call_prepare(bundle, root_pom, base / "staging")

    def test_prepare_pages_rejects_duplicate_entry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bundle, root_pom = self.build_bundle(base)
            self.append_entries(
                bundle,
                [
                    (f"com/wxcount/app/{VERSION}/app-{VERSION}.pom", b"duplicate"),
                    (f"com/wxcount/app/{VERSION}/app-{VERSION}.pom", b"duplicate"),
                ],
            )
            with self.assertRaises(ValueError):
                self.call_prepare(bundle, root_pom, base / "staging")

    def test_prepare_pages_rejects_unsafe_entries(self) -> None:
        unsafe = [
            ("backslash", "com\\wxcount\\evil", b"x"),
            ("absolute", "/com/wxcount/evil", b"x"),
        ]
        for label, name, data in unsafe:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                bundle, root_pom = self.build_bundle(base)
                self.append_entries(bundle, [(name, data)])
                with self.assertRaises(ValueError):
                    self.call_prepare(bundle, root_pom, base / "staging")

    def test_prepare_pages_rejects_symlink_entry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bundle, root_pom = self.build_bundle(base)
            info = zipfile.ZipInfo("com/wxcount/evil-link")
            info.external_attr = (0o120777 << 16) | 0o777
            self.append_entries(bundle, [(info, b"target")])
            with self.assertRaises(ValueError):
                self.call_prepare(bundle, root_pom, base / "staging")

    def test_prepare_pages_rejects_checksum_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bundle, root_pom = self.build_bundle(base)
            self.rewrite_entry(
                bundle,
                f"com/wxcount/app/{VERSION}/app-{VERSION}.jar.md5",
                "0" * 32,
            )
            with self.assertRaises(ValueError):
                self.call_prepare(bundle, root_pom, base / "staging")

    def test_prepare_pages_rejects_bad_signature(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bundle, root_pom = self.build_bundle(
                base,
                # rogue_files 记录的是被签名的构件文件路径（签名产物是它的 .asc）。
                rogue_files=frozenset({f"com/wxcount/app/{VERSION}/app-{VERSION}.jar"}),
            )
            output_dir = base / "staging"
            with self.assertRaises(ValueError):
                self.call_prepare(bundle, root_pom, output_dir)
            self.assertFalse(output_dir.exists())

    def test_prepare_pages_rejects_extra_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bundle, root_pom = self.build_bundle(base)
            self.append_entries(bundle, [("com/wxcount/app/README.txt", b"extra")])
            with self.assertRaises(ValueError):
                self.call_prepare(bundle, root_pom, base / "staging")

    def test_prepare_pages_rejects_main_jar_for_pom_module(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bundle, root_pom = self.build_bundle(base)
            self.append_entries(
                bundle,
                [(f"com/wxcount/parent/{VERSION}/parent-{VERSION}.jar", b"jar")],
            )
            with self.assertRaises(ValueError):
                self.call_prepare(bundle, root_pom, base / "staging")

    def test_prepare_pages_fails_without_central_plugin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bundle, root_pom = self.build_bundle(base, root_pom_text=root_pom_bare())
            with self.assertRaisesRegex(ValueError, "central-publishing-maven-plugin"):
                self.call_prepare(bundle, root_pom, base / "staging")

    def test_prepare_pages_rejects_non_empty_output_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bundle, root_pom = self.build_bundle(base)
            output_dir = base / "staging"
            output_dir.mkdir()
            (output_dir / "leftover").write_bytes(b"x")
            with self.assertRaises(ValueError):
                self.call_prepare(bundle, root_pom, output_dir)

    def test_prepare_pages_rejects_invalid_scalars(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bundle, root_pom = self.build_bundle(base)
            invalid = (
                ("product", dict(product="unknown-product")),
                ("release_tag", dict(release_tag="1.0.0")),
                ("release_sha", dict(release_sha="a" * 39)),
                ("version", dict(version="1.0")),
                ("central_plugin_version", dict(central_plugin_version="latest")),
                ("source_repo", dict(source_repo="wxcount-java")),
            )
            for label, override in invalid:
                with self.subTest(label=label), self.assertRaises(ValueError):
                    self.call_prepare(
                        bundle, root_pom, base / f"staging-{label}", **override
                    )

    def test_prepare_pages_rejects_version_release_tag_mismatch(self) -> None:
        """Minor 1 回归：version 必须等于 release_tag 去掉前缀 v，不符即 ValueError。"""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bundle, root_pom = self.build_bundle(base)
            with self.assertRaisesRegex(ValueError, "release_tag"):
                self.call_prepare(
                    bundle,
                    root_pom,
                    base / "staging",
                    release_tag="v2.0.0",
                    version="1.0.0",
                )

    def test_prepare_pages_rejects_central_plugin_version_mismatch(self) -> None:
        """Minor 1 回归：central_plugin_version 必须与 root POM 实际声明版本一致（含属性展开）。"""
        with self.subTest(case="literal"), tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bundle, root_pom = self.build_bundle(base)
            with self.assertRaisesRegex(ValueError, "central_plugin_version"):
                self.call_prepare(
                    bundle,
                    root_pom,
                    base / "staging",
                    central_plugin_version="0.11.0",
                )
        with self.subTest(case="property-resolved"), tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            pom_text = (
                root_pom_javalike()
                .replace(
                    f"<version>{CENTRAL_PLUGIN_VERSION}</version>",
                    "<version>${central-publishing-maven-plugin.version}</version>",
                )
                .replace(
                    "<packaging>pom</packaging>",
                    "<packaging>pom</packaging>\n"
                    f"  <properties><central-publishing-maven-plugin.version>{CENTRAL_PLUGIN_VERSION}</central-publishing-maven-plugin.version></properties>",
                )
            )
            bundle, root_pom = self.build_bundle(base, root_pom_text=pom_text)
            # 传入与属性展开值一致时通过，不一致时失败。
            with self.assertRaisesRegex(ValueError, "central_plugin_version"):
                self.call_prepare(
                    bundle,
                    root_pom,
                    base / "staging-bad",
                    central_plugin_version="0.13.0",
                )
            self.call_prepare(bundle, root_pom, base / "staging-ok")

    def test_prepare_pages_logs_warning_when_workspace_cleanup_fails(self) -> None:
        """Minor 2 回归：临时目录清理失败不得静默吞错，必须打 WARNING 留痕。"""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bundle, root_pom = self.build_bundle(base)
            output_dir = base / "staging"
            with patch(
                "tools.maven_publish.shutil.rmtree",
                side_effect=OSError("simulated cleanup failure"),
            ), self.assertLogs("tools.maven_publish", level="WARNING") as logs:
                result = self.call_prepare(bundle, root_pom, output_dir)
            self.assertEqual(result, output_dir)
            self.assertIn("simulated cleanup failure", "\n".join(logs.output))


class ExclusionConfigTests(PreparePagesTestBase):
    """excludeArtifacts 有效配置解析：pluginManagement、release profile、覆盖与 fail-fast。"""

    def test_plugin_management_exclusion_removes_artifact(self) -> None:
        """wxcount-java/kailash 形态：pluginManagement 的 excludeArtifacts 生效，
        release profile 只补 extensions（未重新声明 excludeArtifacts → 继承）。"""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bundle, root_pom = self.build_bundle(
                base,
                root_pom_text=root_pom_javalike("app"),
                included={"parent", "sdk"},
            )
            output_dir = base / "staging"
            self.call_prepare(bundle, root_pom, output_dir)
            self.assertEqual(
                sorted(
                    path.name
                    for path in (output_dir / "repo" / "com" / "wxcount").iterdir()
                ),
                ["parent", "sdk"],
            )

    def test_plugin_management_exclusion_flags_unexpected_artifact(self) -> None:
        """同一配置下 bundle 仍带被排除模块的文件 → 额外文件 fail-fast。"""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bundle, root_pom = self.build_bundle(
                base,
                root_pom_text=root_pom_javalike("app"),
                included={"parent", "sdk", "app"},
            )
            with self.assertRaisesRegex(ValueError, "app"):
                self.call_prepare(bundle, root_pom, base / "staging")

    def test_release_profile_exclusion_removes_artifact(self) -> None:
        """wxcount-iam 形态：excludeArtifacts 写在 release profile 插件配置里。"""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bundle, root_pom = self.build_bundle(
                base,
                root_pom_text=root_pom_iamlike("app"),
                included={"parent", "sdk"},
            )
            output_dir = base / "staging"
            self.call_prepare(bundle, root_pom, output_dir)
            self.assertEqual(
                sorted(
                    path.name
                    for path in (output_dir / "repo" / "com" / "wxcount").iterdir()
                ),
                ["parent", "sdk"],
            )

    def test_release_profile_overrides_plugin_management(self) -> None:
        """覆盖形态：profile 的 excludeArtifacts 整体替换 pluginManagement 的同名子树。

        pluginManagement 排除 app，release profile 排除 sdk → 最终生效的是 sdk：
        bundle 缺 sdk 文件仍通过（app 文件在 bundle 里且被要求存在，
        证明 app 的排除已被 profile 覆盖掉）。
        """
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root_pom_text = root_pom_javalike("app").replace(
                "<extensions>true</extensions>\n          </plugin>",
                "<extensions>true</extensions>\n            <configuration>\n"
                "              "
                + _exclude_artifacts_xml("sdk")
                + "\n            </configuration>\n          </plugin>",
            )
            bundle, root_pom = self.build_bundle(
                base, root_pom_text=root_pom_text, included={"parent", "app"}
            )
            output_dir = base / "staging"
            self.call_prepare(bundle, root_pom, output_dir)
            self.assertEqual(
                sorted(
                    path.name
                    for path in (output_dir / "repo" / "com" / "wxcount").iterdir()
                ),
                ["app", "parent"],
            )

    def test_resolvable_property_in_exclusion_is_resolved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root_pom_text = (
                root_pom_javalike()
                .replace(
                    "<publishingServerId>central</publishingServerId>",
                    "<publishingServerId>central</publishingServerId>\n"
                    "            "
                    + _exclude_artifacts_xml("${excluded.module}"),
                )
                .replace(
                    "<packaging>pom</packaging>",
                    "<packaging>pom</packaging>\n"
                    "  <properties><excluded.module>app</excluded.module></properties>",
                )
            )
            bundle, root_pom = self.build_bundle(
                base, root_pom_text=root_pom_text, included={"parent", "sdk"}
            )
            output_dir = base / "staging"
            self.call_prepare(bundle, root_pom, output_dir)
            self.assertFalse(
                (output_dir / "repo" / "com" / "wxcount" / "app").exists()
            )

    def test_unresolvable_property_in_exclusion_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bundle, root_pom = self.build_bundle(
                base,
                root_pom_text=root_pom_javalike("${excluded.module}"),
                included={"parent", "sdk", "app"},
            )
            with self.assertRaisesRegex(ValueError, "excluded.module"):
                self.call_prepare(bundle, root_pom, base / "staging")

    def test_combine_children_append_merges_exclusions(self) -> None:
        """Finding 6 回归：combine.children="append" 把 release profile 的排除项追加到
        pluginManagement 的排除列表上（与 Maven 3.9.16 help:effective-pom -Prelease 实测一致）。"""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root_pom_text = root_pom_javalike("app").replace(
                "<extensions>true</extensions>\n          </plugin>",
                "<extensions>true</extensions>\n            <configuration>\n"
                '              <excludeArtifacts combine.children="append">'
                "<excludeArtifact>sdk</excludeArtifact>"
                "</excludeArtifacts>\n"
                "            </configuration>\n          </plugin>",
            )
            bundle, root_pom = self.build_bundle(
                base, root_pom_text=root_pom_text, included={"parent"}
            )
            output_dir = base / "staging"
            self.call_prepare(bundle, root_pom, output_dir)
            self.assertEqual(
                sorted(
                    path.name
                    for path in (output_dir / "repo" / "com" / "wxcount").iterdir()
                ),
                ["parent"],
            )

    def test_combine_self_override_empty_clears_inherited_exclusions(self) -> None:
        """Finding 6 回归：combine.self="override" 的空 <excludeArtifacts/> 清空上层排除清单。"""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root_pom_text = root_pom_javalike("app").replace(
                "<extensions>true</extensions>\n          </plugin>",
                "<extensions>true</extensions>\n            <configuration>\n"
                '              <excludeArtifacts combine.self="override"/>\n'
                "            </configuration>\n          </plugin>",
            )
            bundle, root_pom = self.build_bundle(
                base, root_pom_text=root_pom_text, included={"parent", "sdk", "app"}
            )
            output_dir = base / "staging"
            self.call_prepare(bundle, root_pom, output_dir)
            self.assertEqual(
                sorted(
                    path.name
                    for path in (output_dir / "repo" / "com" / "wxcount").iterdir()
                ),
                ["app", "parent", "sdk"],
            )

    def test_inactive_profile_exclusion_does_not_participate(self) -> None:
        """Finding 6 回归：未激活的 profile（release-alt / activeByDefault=true）声明不同
        excludeArtifacts 时不参与 -Prelease 合并，也不再报歧义错误。"""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)

            def profile(profile_id: str, exclude: str, active_by_default: bool = False) -> str:
                activation = (
                    "      <activation><activeByDefault>true</activeByDefault></activation>\n"
                    if active_by_default
                    else ""
                )
                return f"""    <profile>
      <id>{profile_id}</id>
{activation}      <build>
        <plugins>
          <plugin>
            <groupId>org.sonatype.central</groupId>
            <artifactId>central-publishing-maven-plugin</artifactId>
            <extensions>true</extensions>
            <configuration>
              {_exclude_artifacts_xml(exclude)}
            </configuration>
          </plugin>
        </plugins>
      </build>
    </profile>
"""

            root_pom_text = f"""<project xmlns="http://maven.apache.org/POM/4.0.0">
  <modelVersion>4.0.0</modelVersion>
  <groupId>com.wxcount</groupId>
  <artifactId>parent</artifactId>
  <version>1.0.0</version>
  <packaging>pom</packaging>
  <modules>
    <module>sdk</module>
    <module>app</module>
  </modules>
  <build>
    <pluginManagement>
      <plugins>
        <plugin>
          <groupId>org.sonatype.central</groupId>
          <artifactId>central-publishing-maven-plugin</artifactId>
          <version>{CENTRAL_PLUGIN_VERSION}</version>
        </plugin>
      </plugins>
    </pluginManagement>
  </build>
  <profiles>
{profile("release", "app")}{profile("release-alt", "sdk")}{profile("default-prof", "sdk", active_by_default=True)}  </profiles>
</project>
"""
            bundle, root_pom = self.build_bundle(
                base, root_pom_text=root_pom_text, included={"parent", "sdk"}
            )
            output_dir = base / "staging"
            self.call_prepare(bundle, root_pom, output_dir)
            self.assertEqual(
                sorted(
                    path.name
                    for path in (output_dir / "repo" / "com" / "wxcount").iterdir()
                ),
                ["parent", "sdk"],
            )

    def test_conflicting_profiles_fail(self) -> None:
        """同名 release profile 重复声明（Maven 自身同样报 duplicate profile id）→ fail-fast。"""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)

            def profile(profile_id: str, exclude: str) -> str:
                return f"""    <profile>
      <id>{profile_id}</id>
      <build>
        <plugins>
          <plugin>
            <groupId>org.sonatype.central</groupId>
            <artifactId>central-publishing-maven-plugin</artifactId>
            <extensions>true</extensions>
            <configuration>
              {_exclude_artifacts_xml(exclude)}
            </configuration>
          </plugin>
        </plugins>
      </build>
    </profile>
"""

            root_pom_text = f"""<project xmlns="http://maven.apache.org/POM/4.0.0">
  <modelVersion>4.0.0</modelVersion>
  <groupId>com.wxcount</groupId>
  <artifactId>parent</artifactId>
  <version>1.0.0</version>
  <packaging>pom</packaging>
  <modules>
    <module>sdk</module>
    <module>app</module>
  </modules>
  <build>
    <pluginManagement>
      <plugins>
        <plugin>
          <groupId>org.sonatype.central</groupId>
          <artifactId>central-publishing-maven-plugin</artifactId>
          <version>{CENTRAL_PLUGIN_VERSION}</version>
        </plugin>
      </plugins>
    </pluginManagement>
  </build>
  <profiles>
{profile("release", "app")}{profile("release", "sdk")}  </profiles>
</project>
"""
            bundle, root_pom = self.build_bundle(
                base, root_pom_text=root_pom_text, included={"parent", "sdk", "app"}
            )
            with self.assertRaisesRegex(ValueError, "profile"):
                self.call_prepare(bundle, root_pom, base / "staging")


class VerifySignaturesSubprocessErrorTests(unittest.TestCase):
    """整合审查 Minor-2 钉子：gpg 调用本身失败（超时/缺失）必须转 RuntimeError。

    verify_signatures 的 run() 在本地捕获 subprocess 失败面：FileNotFoundError
    （gpg 缺失）与 subprocess.SubprocessError（含挂起触发的 TimeoutExpired）都按
    gpg 环境问题转 RuntimeError，CLI 层的 except (ValueError, RuntimeError,
    OSError) 才能把它呈现成 error: 行；不转的话 gpg 挂起会以裸 traceback 逃出
    prepare_pages / rebuild_central_bundle。mock 打在 subprocess.run 上，不依赖
    本机 gpg 行为，两条路径都确定性触发。
    """

    def test_subprocess_failures_raise_runtime_error(self) -> None:
        for label, cause, message_fragment in (
            ("gpg missing", FileNotFoundError(2, "gpg"), "gpg executable is not available"),
            ("gpg timeout", subprocess.TimeoutExpired(cmd="gpg", timeout=120), "gpg invocation failed"),
        ):
            with self.subTest(label=label):
                with patch(
                    "tools.maven_publish.subprocess.run", side_effect=cause
                ), self.assertRaisesRegex(RuntimeError, message_fragment):
                    verify_signatures(
                        gpg_home=Path("gpg-home"),
                        public_key=Path("public.asc"),
                        repo_dir=Path("repo"),
                        signature_paths=["a.pom.asc"],
                    )

    def test_empty_signature_list_raises_value_error(self) -> None:
        """Finding 4 回归：空签名列表 = 无签名可验，必须 ValueError 而不是静默成功。"""
        with self.assertRaisesRegex(ValueError, "signature"):
            verify_signatures(
                gpg_home=Path("gpg-home"),
                public_key=Path("public.asc"),
                repo_dir=Path("repo"),
                signature_paths=[],
            )


if __name__ == "__main__":
    unittest.main()

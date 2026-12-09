"""verify_pages / verify-pages 子命令的测试。

测试形态（与 test_central.py 同一模式）：

- Pages 侧用本地 ``http.server`` 按真实目录树伺服 manifest + 构件 + 签名 +
  checksum；构件签名用临时 GNUPGHOME 里生成的真实密钥（与 test_prepare_pages /
  test_central 同一模式），公钥导出后交给 verify_pages 验签；
- 「URL 延迟上线」用带 ``delay_seconds`` 的伺服器：启动后一段时间内对全部 GET
  回 404（模拟 Pages 部署未完成），之后按目录树正常伺服——钉死「manifest 404
  轮询重试、上线后成功」的语义，同时用请求日志钉死「entry 404 不重试、立即失败」；
- 函数级行为全部打本地 http base_url（verify_pages 的库函数接受 http(s)，https
  强制只在 CLI 参数面）；CLI 分发器的接线/用法面/退出码也在这里覆盖（test_cli.py
  只做 _UNIMPLEMENTED_COMMANDS 清空的最小连带，不再重复 verify-pages 的三层）。

本套件不发起任何真实网络请求，不打真实 GitHub Pages，不申请任何写凭证。
"""

import contextlib
import functools
import hashlib
import http.server
import io
import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.parse
from pathlib import Path
from unittest.mock import patch

from tools.maven_publish import main, verify_pages

PUBLISHER_USER = "Test Publisher <verify-pages-test-publisher@example.invalid>"
PRODUCT = "wxcount-java"
SOURCE_REPO = "qiangyt/wxcount-java"
RELEASE_TAG = "v1.0.0"
RELEASE_SHA = "a" * 40
VERSION = "1.0.0"

# manifest 登记的构件文件；每个文件还带 .asc/.md5/.sha1 伴生（同样登记进 manifest）。
_ARTIFACT_FILES = (
    f"com/wxcount/parent/{VERSION}/parent-{VERSION}.pom",
    f"com/wxcount/sdk/{VERSION}/sdk-{VERSION}.pom",
    f"com/wxcount/sdk/{VERSION}/sdk-{VERSION}.jar",
)

_MANIFEST_RELPATH = f"manifests/{PRODUCT}/{RELEASE_TAG}.json"


def manifest_url(base_url: str) -> str:
    return f"{base_url}/manifests/{PRODUCT}/{RELEASE_TAG}.json"


# ---------------------------------------------------------------------------
# GPG fixture（与 test_prepare_pages / test_central 同一模式：真实密钥、临时 GNUPGHOME）。
# ---------------------------------------------------------------------------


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


# ---------------------------------------------------------------------------
# Pages fixture：目录树 + manifest + 可延迟上线/记录请求的本地伺服器。
# ---------------------------------------------------------------------------


def _build_pages_tree(root: Path, gnupghome: Path) -> None:
    """写构件文件、签名/checksum 伴生文件以及受影响 artifact 的 maven-metadata.xml。"""
    for relative in _ARTIFACT_FILES:
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(f"content of {relative}\n".encode())
        _sign_file(gnupghome, PUBLISHER_USER, target)
        (root / f"{relative}.md5").write_text(hashlib.md5(target.read_bytes()).hexdigest())
        (root / f"{relative}.sha1").write_text(hashlib.sha1(target.read_bytes()).hexdigest())
    _write_metadata(root)


def _write_metadata(root: Path) -> None:
    """为每个 artifact 写 maven-metadata.xml + 四类 checksum 伴生（Pages 发布后的真实形态）。

    <versions> 含本次 release 版本；不登记进 release manifest（Pages 侧的 metadata
    由 rebuild_metadata 重建，不属于单次 release 的 entries）。
    """
    artifact_dirs = sorted({Path(p).parent.parent.as_posix() for p in _ARTIFACT_FILES})
    for artifact_dir in artifact_dirs:
        parts = artifact_dir.split("/")
        group_id = ".".join(parts[:-1])
        artifact_id = parts[-1]
        metadata = (
            f'<?xml version="1.0" encoding="UTF-8"?>\n'
            f"<metadata>\n  <groupId>{group_id}</groupId>\n"
            f"  <artifactId>{artifact_id}</artifactId>\n  <versioning>\n"
            f"    <latest>{VERSION}</latest>\n    <release>{VERSION}</release>\n"
            f"    <versions>\n      <version>{VERSION}</version>\n    </versions>\n"
            f"    <lastUpdated>20260101000000</lastUpdated>\n  </versioning>\n"
            f"</metadata>\n"
        ).encode("utf-8")
        path = root / artifact_dir / "maven-metadata.xml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(metadata)
        for kind in ("md5", "sha1", "sha256", "sha512"):
            (path.parent / f"{path.name}.{kind}").write_text(
                hashlib.new(kind, metadata, usedforsecurity=False).hexdigest(),
                encoding="ascii",
            )


def _manifest_entries(root: Path) -> list[dict[str, str]]:
    """按磁盘现状收集 manifest entries：构件文件 + .asc + .md5 + .sha1，按路径排序。"""
    paths = []
    for relative in _ARTIFACT_FILES:
        paths.extend(
            (
                relative,
                f"{relative}.asc",
                f"{relative}.md5",
                f"{relative}.sha1",
            )
        )
    return [
        {
            "path": relative,
            "sha256": hashlib.sha256((root / relative).read_bytes()).hexdigest(),
        }
        for relative in sorted(paths)
    ]


def _write_manifest(
    root: Path,
    overrides: dict[str, object] | None = None,
    filename: str = f"{RELEASE_TAG}.json",
    product_dir: str = PRODUCT,
) -> dict:
    """按磁盘现状写一份 manifest 到 ``manifests/<product_dir>/<filename>``。

    ``overrides`` 用于制造「能下载到、但字段与请求不一致」的 manifest（字段等值
    比对的用例必须先能下载到 manifest，不能被 URL 404 或 schema 校验提前拦下）。
    """
    manifest = {
        "schema_version": 1,
        "product": PRODUCT,
        "source_repo": SOURCE_REPO,
        "release_tag": RELEASE_TAG,
        "release_sha": RELEASE_SHA,
        "central_plugin_version": "0.12.0",
        "entries": _manifest_entries(root),
    }
    manifest.update(overrides or {})
    manifest_path = root / "manifests" / product_dir / filename
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return manifest


class _QuietHandler(http.server.BaseHTTPRequestHandler):
    """静默访问日志，避免测试输出噪音。"""

    def log_message(self, format: str, *args) -> None:  # noqa: A002 - 基类签名
        pass


class _DelayedPagesHandler(http.server.SimpleHTTPRequestHandler, _QuietHandler):
    """按目录树伺服 Pages fixture；上线延迟期内对所有 GET 回 404 并计数。"""

    def do_GET(self) -> None:  # noqa: N802 - 基类命名
        server = self.server
        assert isinstance(server, _DelayedPages)
        server.request_log.append(self.path)
        if time.monotonic() - server.started_at < server.delay_seconds:
            server.manifest_404_count += 1
            self.send_response(404)
            self.end_headers()
            return
        super().do_GET()


class _DelayedPages(http.server.ThreadingHTTPServer):
    """可延迟上线的本地 Pages 伺服器，并记录全部 GET 路径供断言。"""

    daemon_threads = True

    def __init__(self, root: Path, delay_seconds: float = 0.0) -> None:
        handler = functools.partial(_DelayedPagesHandler, directory=str(root))
        super().__init__(("127.0.0.1", 0), handler)
        self.delay_seconds = delay_seconds
        self.started_at = time.monotonic()
        self.manifest_404_count = 0
        self.request_log: list[str] = []

    @property
    def base_url(self) -> str:
        host, port = self.server_address[:2]
        return f"http://{host}:{port}"

    def requests_for(self, path: str) -> int:
        return self.request_log.count(path)


class _RecordingOpener(urllib.request.OpenerDirector):
    """记录全部请求 URL 的透明 opener：真实转发给标准 opener，供断言注入点被使用。"""

    def __init__(self) -> None:
        self._director = urllib.request.build_opener()
        self.opened_urls: list[str] = []

    def open(self, fullurl, timeout: float | None = None):  # noqa: A002 - 基类签名
        url = fullurl if isinstance(fullurl, str) else fullurl.full_url
        self.opened_urls.append(url)
        return self._director.open(fullurl, timeout=timeout)


class _ServerHarness(unittest.TestCase):
    def start_pages(self, root: Path, delay_seconds: float = 0.0) -> _DelayedPages:
        server = _DelayedPages(root, delay_seconds=delay_seconds)
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        thread.start()

        def _stop() -> None:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

        self.addCleanup(_stop)
        return server


# ---------------------------------------------------------------------------
# verify_pages：函数级行为（http base_url 直打本地伺服器）。
# ---------------------------------------------------------------------------


class VerifyPagesTests(_ServerHarness):
    @classmethod
    def setUpClass(cls) -> None:
        cls._class_tmp = tempfile.TemporaryDirectory()
        cls.class_root = Path(cls._class_tmp.name)
        cls.gnupghome = cls.class_root / "gnupghome"
        cls.gnupghome.mkdir(mode=0o700)
        _generate_signing_key(cls.gnupghome, PUBLISHER_USER)
        exported = _gpg_run(cls.gnupghome, "--armor", "--export", PUBLISHER_USER)
        if exported.returncode != 0:
            raise RuntimeError(f"gpg export failed: {exported.stderr}")
        cls.public_key = cls.class_root / "publisher-public.asc"
        cls.public_key.write_text(exported.stdout, encoding="utf-8")

    @classmethod
    def tearDownClass(cls) -> None:
        cls._class_tmp.cleanup()

    def verify(self, base_url: str, **overrides) -> dict:
        params = {
            "base_url": base_url,
            "product": PRODUCT,
            "release_tag": RELEASE_TAG,
            "release_sha": RELEASE_SHA,
            "public_key": self.public_key,
        }
        params.update(overrides)
        return verify_pages(**params)

    def test_all_hashes_and_signatures_match_succeeds(self) -> None:
        """全部 SHA-256 匹配 + 全部 .asc 验签通过：返回的摘要把验证过的事实说全。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _build_pages_tree(root, self.gnupghome)
            manifest = _write_manifest(root)
            server = self.start_pages(root)
            result = self.verify(server.base_url)
            self.assertEqual(result["product"], PRODUCT)
            self.assertEqual(result["release_tag"], RELEASE_TAG)
            self.assertEqual(result["release_sha"], RELEASE_SHA)
            self.assertEqual(result["manifest_url"], manifest_url(server.base_url))
            self.assertEqual(
                result["entries"],
                [entry["path"] for entry in manifest["entries"]],
            )
            # manifest 精确下载一次：已上线时不做多余轮询。
            self.assertEqual(server.requests_for(f"/{_MANIFEST_RELPATH}"), 1)

    def test_opener_injection_point_is_used_for_every_fetch(self) -> None:
        """opener 注入点是公开契约（docstring 声明）：manifest 与全部 entries 的
        下载都必须走注入的 opener，而不是绕开它直连。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _build_pages_tree(root, self.gnupghome)
            _write_manifest(root)
            server = self.start_pages(root)
            recorder = _RecordingOpener()
            result = self.verify(server.base_url, opener=recorder)
            self.assertEqual(result["release_tag"], RELEASE_TAG)
            self.assertEqual(
                len(recorder.opened_urls),
                len(server.request_log),
                "every server-side request must have gone through the opener",
            )
            for path in server.request_log:
                self.assertIn(server.base_url + path, recorder.opened_urls)

    def test_missing_entry_file_fails_without_retry(self) -> None:
        """manifest 上线后任一登记文件缺失：立即失败（FileNotFoundError），
        且该 entry 的 URL 只请求一次——entry 缺失不是「还没上线」，不轮询。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _build_pages_tree(root, self.gnupghome)
            _write_manifest(root)
            victim = root / _ARTIFACT_FILES[1]
            victim.unlink()
            server = self.start_pages(root)
            with self.assertRaisesRegex(FileNotFoundError, "sdk-1.0.0.pom"):
                self.verify(server.base_url)
            entry_url = "/" + urllib.parse.quote(_ARTIFACT_FILES[1])
            self.assertEqual(server.requests_for(entry_url), 1)

    def test_corrupted_entry_fails_on_hash_mismatch(self) -> None:
        """任一文件内容与 manifest 登记的 SHA-256 不同：ValueError 点名该文件。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _build_pages_tree(root, self.gnupghome)
            _write_manifest(root)
            victim = root / _ARTIFACT_FILES[2]
            victim.write_bytes(b"tampered bytes\n")
            server = self.start_pages(root)
            with self.assertRaisesRegex(ValueError, "sha256"):
                self.verify(server.base_url)

    def test_manifest_field_mismatch_fails_on_equality_check(self) -> None:
        """manifest 能下载到、schema 也合法，但 product/tag/SHA 与请求参数不一致：
        必须走到字段等值比对失败，而不是被 404 或 schema 校验提前拦下。"""
        cases = (
            (
                "product",
                dict(product_dir="kailash"),
                dict(product="kailash"),
            ),
            (
                "release_tag",
                dict(overrides={"release_tag": "v0.8.0"}, filename="v0.9.9.json"),
                dict(release_tag="v0.9.9"),
            ),
            (
                "release_sha",
                dict(overrides={"release_sha": "b" * 40}),
                dict(),
            ),
        )
        for field, write_kwargs, request_overrides in cases:
            with self.subTest(field=field), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                _build_pages_tree(root, self.gnupghome)
                _write_manifest(root, **write_kwargs)
                server = self.start_pages(root)
                with self.assertRaisesRegex(ValueError, field):
                    self.verify(server.base_url, **request_overrides)

    def test_invalid_signature_fails_even_when_hashes_match(self) -> None:
        """签名被篡改但 manifest 按篡改后内容登记（hash 校验能过）：GPG 验签必须失败。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _build_pages_tree(root, self.gnupghome)
            forged = root / f"{_ARTIFACT_FILES[0]}.asc"
            forged.write_text(
                "-----BEGIN PGP SIGNATURE-----\nnot a real signature\n"
                "-----END PGP SIGNATURE-----\n",
                encoding="utf-8",
            )
            # 按篡改后的现状重写 manifest，让下载与 SHA-256 校验都能通过。
            _write_manifest(root)
            server = self.start_pages(root)
            with self.assertRaisesRegex(ValueError, "signature"):
                self.verify(server.base_url)

    def test_manifest_with_empty_entries_fails(self) -> None:
        """entries 为空的 manifest 过得了 schema 校验与字段比对，但什么都没登记
        ——「验证成功」没有任何意义，必须在下载 entries 之前拒绝。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _build_pages_tree(root, self.gnupghome)
            _write_manifest(root, overrides={"entries": []})
            server = self.start_pages(root)
            with self.assertRaisesRegex(ValueError, "entries"):
                self.verify(server.base_url)

    def test_manifest_without_asc_for_artifact_fails(self) -> None:
        """Finding 4 回归：只登记 POM/JAR 而无对应 .asc 的 manifest → 立即失败并列出缺失项。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _build_pages_tree(root, self.gnupghome)
            no_asc = [
                entry
                for entry in _manifest_entries(root)
                if not entry["path"].endswith(".asc")
            ]
            _write_manifest(root, overrides={"entries": no_asc})
            server = self.start_pages(root)
            with self.assertRaises(ValueError) as ctx:
                self.verify(server.base_url)
            message = str(ctx.exception)
            for artifact in _ARTIFACT_FILES:
                self.assertIn(f"{artifact}.asc", message)

    def test_metadata_missing_fails(self) -> None:
        """Finding 3 回归：受影响 artifact 的 maven-metadata.xml 在 Pages 上缺失 → 失败。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _build_pages_tree(root, self.gnupghome)
            _write_manifest(root)
            # 删掉 sdk 的 metadata 与伴生文件，模拟 Pages 合并丢失。
            sdk_dir = root / "com" / "wxcount" / "sdk"
            (sdk_dir / "maven-metadata.xml").unlink()
            for kind in ("md5", "sha1", "sha256", "sha512"):
                (sdk_dir / f"maven-metadata.xml.{kind}").unlink()
            server = self.start_pages(root)
            with self.assertRaisesRegex(FileNotFoundError, "sdk/maven-metadata.xml"):
                self.verify(server.base_url)

    def test_metadata_missing_release_version_fails(self) -> None:
        """Finding 3 回归：metadata 的 <versions> 不含本次 release 版本 → 失败。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _build_pages_tree(root, self.gnupghome)
            _write_manifest(root)
            victim = root / "com" / "wxcount" / "sdk" / "maven-metadata.xml"
            stale = victim.read_text(encoding="utf-8").replace(
                f"<version>{VERSION}</version>", "<version>0.9.9</version>"
            )
            stale_bytes = stale.encode("utf-8")
            victim.write_bytes(stale_bytes)
            for kind in ("md5", "sha1", "sha256", "sha512"):
                (victim.parent / f"{victim.name}.{kind}").write_text(
                    hashlib.new(kind, stale_bytes, usedforsecurity=False).hexdigest(),
                    encoding="ascii",
                )
            server = self.start_pages(root)
            with self.assertRaisesRegex(ValueError, VERSION):
                self.verify(server.base_url)

    def test_metadata_checksum_sidecar_corrupted_fails(self) -> None:
        """Finding 3 回归：metadata 的 checksum 伴生声明摘要与实际不符 → 失败。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _build_pages_tree(root, self.gnupghome)
            _write_manifest(root)
            (root / "com/wxcount/sdk/maven-metadata.xml.sha1").write_text("0" * 40)
            server = self.start_pages(root)
            with self.assertRaisesRegex(ValueError, "maven-metadata.xml.sha1"):
                self.verify(server.base_url)

    def test_artifact_checksum_sidecar_corrupted_fails(self) -> None:
        """Finding 3 回归：构件 checksum 伴生自身 SHA-256 虽与 manifest 一致，
        但声明摘要与目标构件内容不符 → 重算校验必须失败。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _build_pages_tree(root, self.gnupghome)
            victim = root / f"{_ARTIFACT_FILES[0]}.md5"
            victim.write_text("f" * 32, encoding="ascii")
            # 先写坏 checksum 再生成 manifest，保证 manifest SHA-256 校验通过、
            # 只有重算 checksum 声明摘要这一步能抓到它。
            _write_manifest(root)
            server = self.start_pages(root)
            with self.assertRaisesRegex(ValueError, "checksum mismatch"):
                self.verify(server.base_url)

    def test_verify_success_downloads_metadata_sidecars(self) -> None:
        """Finding 3 正向：metadata 及其 checksum 伴生齐全时验证成功，摘要返回 entries。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _build_pages_tree(root, self.gnupghome)
            manifest = _write_manifest(root)
            server = self.start_pages(root)
            result = self.verify(server.base_url)
            self.assertEqual(result["release_tag"], RELEASE_TAG)
            self.assertEqual(
                result["entries"],
                [entry["path"] for entry in manifest["entries"]],
            )

    def test_manifest_going_online_late_is_polled_to_success(self) -> None:
        """URL 延迟上线：启动后一段时间内 404，轮询重试，上线后在超时前成功。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _build_pages_tree(root, self.gnupghome)
            _write_manifest(root)
            server = self.start_pages(root, delay_seconds=1.0)
            result = self.verify(server.base_url, timeout_seconds=30, poll_seconds=0.1)
            self.assertEqual(result["release_tag"], RELEASE_TAG)
            # 至少经历过一次 404 重试才成功，证明轮询真实发生。
            self.assertGreaterEqual(server.manifest_404_count, 1)
            self.assertEqual(
                server.requests_for(f"/{_MANIFEST_RELPATH}"),
                server.manifest_404_count + 1,
            )

    def test_manifest_never_online_times_out_with_timeout_error(self) -> None:
        """manifest 一直不上线：TimeoutError，消息里带 manifest URL，且确实轮询了多次。

        delay_seconds 盖过整个测试窗口 = 窗口内永远 404（模拟「从未发布或部署
        极慢」）；404 计数由伺服器的延迟分支累计，≥2 证明是反复轮询耗尽超时。
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _build_pages_tree(root, self.gnupghome)
            server = self.start_pages(root, delay_seconds=30)
            expected_url = manifest_url(server.base_url)
            with self.assertRaises(TimeoutError) as ctx:
                self.verify(server.base_url, timeout_seconds=1, poll_seconds=0.2)
            self.assertIn(expected_url, str(ctx.exception))
            self.assertGreaterEqual(server.manifest_404_count, 2)


class VerifyPagesInputValidationTests(unittest.TestCase):
    """入参校验全部在任何网络动作之前本地失败；公钥缺失是文件级错误。"""

    VALID_URL = "https://qiangyt.github.io/maven"
    KEY = Path(__file__).resolve().parent / "keys-do-not-exist.asc"

    def call(self, **overrides) -> None:
        params = {
            "base_url": self.VALID_URL,
            "product": PRODUCT,
            "release_tag": RELEASE_TAG,
            "release_sha": RELEASE_SHA,
            "public_key": self.KEY,
        }
        params.update(overrides)
        verify_pages(**params)

    def test_base_url_must_be_http_s_with_host(self) -> None:
        for bad in ("qiangyt.github.io/maven", "ftp://qiangyt.github.io", ""):
            with self.subTest(base_url=bad), self.assertRaisesRegex(ValueError, "base_url"):
                self.call(base_url=bad)

    def test_base_url_must_not_carry_query_or_fragment(self) -> None:
        for bad in (f"{self.VALID_URL}?x=1", f"{self.VALID_URL}#frag"):
            with self.subTest(base_url=bad), self.assertRaisesRegex(ValueError, "query or fragment"):
                self.call(base_url=bad)

    def test_unsupported_product_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "unsupported product"):
            self.call(product="tangka-code")

    def test_malformed_release_tag_rejected(self) -> None:
        for bad in ("1.0.0", "v01.0.0", "v1.0.0-rc.1"):
            with self.subTest(release_tag=bad), self.assertRaisesRegex(ValueError, "release_tag"):
                self.call(release_tag=bad)

    def test_malformed_release_sha_rejected(self) -> None:
        for bad in ("A" * 40, "z" * 40, "a" * 39):
            with self.subTest(release_sha=bad), self.assertRaisesRegex(ValueError, "release_sha"):
                self.call(release_sha=bad)

    def test_missing_public_key_file_fails(self) -> None:
        with self.assertRaises(FileNotFoundError):
            self.call()

    def test_non_positive_timeout_or_poll_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            key = Path(tmp) / "public.asc"
            key.write_text("-----BEGIN PGP PUBLIC KEY BLOCK-----\n")
            for field, override in (
                ("timeout_seconds", {"timeout_seconds": 0}),
                ("timeout_seconds", {"timeout_seconds": -5}),
                ("poll_seconds", {"poll_seconds": 0}),
            ):
                with (
                    self.subTest(field=field, override=override),
                    self.assertRaisesRegex(ValueError, field),
                ):
                    self.call(public_key=key, **override)


# ---------------------------------------------------------------------------
# verify-pages 子命令：分发器接线、https 用法面、TimeoutError 退出码 1。
# ---------------------------------------------------------------------------


VERIFY_ARGS = [
    "verify-pages",
    "--base-url",
    "https://qiangyt.github.io/maven",
    "--product",
    PRODUCT,
    "--release-tag",
    RELEASE_TAG,
    "--release-sha",
    RELEASE_SHA,
    "--public-key",
    "tools/keys/wxcount-release.asc",
]


class VerifyPagesCliTests(_ServerHarness):
    def test_verify_pages_routes_to_verify_pages_function(self) -> None:
        summary = {"product": PRODUCT, "entries": ["a.pom", "a.pom.asc"]}
        with patch(
            "tools.maven_publish.verify_pages", return_value=summary
        ) as mock_verify, contextlib.redirect_stdout(io.StringIO()) as stdout:
            exit_code = main(VERIFY_ARGS)
        self.assertEqual(exit_code, 0)
        self.assertIn("2 entries and signatures OK", stdout.getvalue())
        mock_verify.assert_called_once_with(
            base_url="https://qiangyt.github.io/maven",
            product=PRODUCT,
            release_tag=RELEASE_TAG,
            release_sha=RELEASE_SHA,
            public_key=Path("tools/keys/wxcount-release.asc"),
            timeout_seconds=180,
        )

    def test_cli_rejects_non_https_base_url(self) -> None:
        """生产 CLI 只接受 https://：本地 http 形态的 base URL 在解析期被拒（退出码 2）。"""
        with contextlib.redirect_stderr(io.StringIO()) as stderr:
            with self.assertRaises(SystemExit) as ctx:
                main(VERIFY_ARGS[:2] + ["http://127.0.0.1:1"] + VERIFY_ARGS[3:])
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("https://", stderr.getvalue())

    def test_timeout_error_maps_to_exit_code_1(self) -> None:
        """轮询超时（TimeoutError）是运行失败不是用法错误：error 到 stderr、退出码 1。"""
        with patch(
            "tools.maven_publish.verify_pages",
            side_effect=TimeoutError("release manifest is still not online"),
        ), contextlib.redirect_stderr(io.StringIO()) as stderr:
            exit_code = main(VERIFY_ARGS)
        self.assertEqual(exit_code, 1)
        self.assertIn("error: release manifest is still not online", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()

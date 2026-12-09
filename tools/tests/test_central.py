"""rebuild_central_bundle / upload_central / wait_for_central 的测试。

测试形态：

- Pages 侧用本地 ``http.server`` 按真实目录树伺服 manifest + 构件 + 签名 +
  checksum；构件签名用临时 GNUPGHOME 里生成的真实密钥（与 test_prepare_pages
  同一模式），公钥导出后交给 rebuild_central_bundle 验签；
- Central Portal 侧用脚本化 mock 服务器：按预设剧本返回 201 与状态序列，并记录
  每个请求的 Authorization、query、multipart body 供逐项断言；
- 上传/轮询的行为语义全部在函数级用 http 形式的 base_url 打本地 mock 服务器
  覆盖；CLI 分发器测试（含 rebuild-central / upload-central 的参数面与凭证面）
  在 test_cli.py，入口统一是 ``tools.maven_publish.main``。
"""

import base64
import functools
import hashlib
import http.server
import json
import os
import subprocess
import tempfile
import threading
import unittest
import urllib.parse
import zipfile
from pathlib import Path
from unittest.mock import patch

from tools.central import (
    DEFAULT_CENTRAL_BASE_URL,
    rebuild_central_bundle,
    upload_central,
    wait_for_central,
)
from tools.maven_publish import CentralDeploymentFailed

PUBLISHER_USER = "Test Publisher <central-test-publisher@example.invalid>"
PRODUCT = "wxcount-java"
SOURCE_REPO = "qiangyt/wxcount-java"
RELEASE_TAG = "v1.0.0"
RELEASE_SHA = "a" * 40
VERSION = "1.0.0"
CENTRAL_PLUGIN_VERSION = "0.12.0"
DEPLOYMENT_ID = "11111111-2222-3333-4444-555555555555"

# manifest 登记的构件文件；每个文件还带 .asc/.md5/.sha1 伴生（同样登记进 manifest）。
_ARTIFACT_FILES = (
    f"com/wxcount/parent/{VERSION}/parent-{VERSION}.pom",
    f"com/wxcount/sdk/{VERSION}/sdk-{VERSION}.pom",
    f"com/wxcount/sdk/{VERSION}/sdk-{VERSION}.jar",
)


# ---------------------------------------------------------------------------
# GPG fixture（与 test_prepare_pages 同一模式：真实密钥、临时 GNUPGHOME）。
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
# Pages fixture：目录树 + manifest。
# ---------------------------------------------------------------------------


def _other_tag_manifest(root: Path) -> dict:
    """schema 完全合法、但 ``release_tag`` 字段与文件名（v0.9.9）不同的 manifest。

    用途：钉死「请求的 release_tag 与 manifest 字段不一致必须走到**等值比对**
    失败」，而不是被 schema 校验提前拦下（schema 拦下说明不了等值逻辑的存在）。
    entries 放一条真实登记项，保证它过得了 Task 1 的全部校验。
    """
    return {
        "schema_version": 1,
        "product": PRODUCT,
        "source_repo": SOURCE_REPO,
        "release_tag": "v0.8.0",
        "release_sha": RELEASE_SHA,
        "central_plugin_version": CENTRAL_PLUGIN_VERSION,
        "entries": [
            {
                "path": _ARTIFACT_FILES[0],
                "sha256": hashlib.sha256(
                    (root / _ARTIFACT_FILES[0]).read_bytes()
                ).hexdigest(),
            }
        ],
    }


def _build_pages_tree(root: Path, gnupghome: Path) -> None:
    """写构件文件与签名/checksum 伴生文件，再放 Pages 独有的额外文件。

    额外文件（maven-metadata、旧版本目录、另一份 tag 的 manifest）故意不登记进
    release manifest——rebuild 出的 ZIP 必须只含 manifest 登记的 entry。
    """
    for relative in _ARTIFACT_FILES:
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(f"content of {relative}\n".encode())
        _sign_file(gnupghome, PUBLISHER_USER, target)
        (root / f"{relative}.md5").write_text(hashlib.md5(target.read_bytes()).hexdigest())
        (root / f"{relative}.sha1").write_text(hashlib.sha1(target.read_bytes()).hexdigest())
    metadata = root / "com/wxcount/sdk/maven-metadata.xml"
    metadata.write_text("<metadata>pages only</metadata>", encoding="utf-8")
    (root / "com/wxcount/sdk/maven-metadata.xml.sha1").write_text("0" * 40)
    old_version = root / "com/wxcount/sdk/0.9.9/sdk-0.9.9.jar"
    old_version.parent.mkdir(parents=True, exist_ok=True)
    old_version.write_bytes(b"old version bytes")
    other_manifest_path = root / "manifests" / PRODUCT / "v0.9.9.json"
    other_manifest_path.parent.mkdir(parents=True, exist_ok=True)
    other_manifest_path.write_text(
        json.dumps(_other_tag_manifest(root), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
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


def _write_pages_manifest(root: Path) -> dict:
    manifest = {
        "schema_version": 1,
        "product": PRODUCT,
        "source_repo": SOURCE_REPO,
        "release_tag": RELEASE_TAG,
        "release_sha": RELEASE_SHA,
        "central_plugin_version": CENTRAL_PLUGIN_VERSION,
        "entries": _manifest_entries(root),
    }
    content = json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
    for product_dir in (PRODUCT, "kailash"):
        # kailash 路径放同一份 manifest：product 不匹配的用例要先能下载到
        # manifest，才能触发「manifest product 与参数不一致」的校验。
        manifest_path = root / "manifests" / product_dir / f"{RELEASE_TAG}.json"
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text(content, encoding="utf-8")
    return manifest


# ---------------------------------------------------------------------------
# Mock 服务器设施。
# ---------------------------------------------------------------------------


class _QuietHandler(http.server.BaseHTTPRequestHandler):
    """静默访问日志，避免测试输出噪音。"""

    def log_message(self, format: str, *args) -> None:  # noqa: A002 - 基类签名
        pass


class _QuietPagesHandler(http.server.SimpleHTTPRequestHandler, _QuietHandler):
    """按目录树伺服 Pages fixture 的匿名 GET。"""


class _FakeCentralHandler(_QuietHandler):
    """脚本化 Central Portal：/api/v1/publisher/upload 与 /status。"""

    def do_POST(self) -> None:  # noqa: N802 - 基类命名
        server = self.server
        assert isinstance(server, _FakeCentral)
        parsed = urllib.parse.urlsplit(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length)
        if parsed.path == "/api/v1/publisher/upload":
            server.upload_requests.append(
                {
                    "authorization": self.headers.get("Authorization"),
                    "content_type": self.headers.get("Content-Type"),
                    "query": dict(urllib.parse.parse_qsl(parsed.query)),
                    "body": body,
                }
            )
            if server.close_upload_without_response:
                # 模拟连接中断：读完请求体后一个字节都不回，直接断开。
                self.close_connection = True
                self.connection.close()
                return
            status, payload, content_type = server.next_upload_response()
            self._respond(status, payload, content_type)
            return
        if parsed.path == "/api/v1/publisher/status":
            server.status_requests.append(
                {
                    "authorization": self.headers.get("Authorization"),
                    "query": dict(urllib.parse.parse_qsl(parsed.query)),
                }
            )
            if server.close_status_without_response:
                self.close_connection = True
                self.connection.close()
                return
            if server.status_error_status is not None:
                self._respond(
                    server.status_error_status,
                    b"internal error",
                    "text/plain",
                )
                return
            state_payload = server.next_status_payload()
            self._respond(200, json.dumps(state_payload).encode(), "application/json")
            return
        self._respond(404, b"not found", "text/plain")

    def _respond(self, status: int, payload: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class _FakeCentral(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _FakeCentralHandler)
        self.upload_requests: list[dict] = []
        self.status_requests: list[dict] = []
        # 剧本：多于一条时逐条弹出，只剩一条时永远重复最后一条。
        self.upload_script: list[tuple[int, bytes, str]] = [
            (201, f"{DEPLOYMENT_ID}\n".encode(), "text/plain")
        ]
        self.status_script: list[dict] = [
            {"deploymentId": DEPLOYMENT_ID, "deploymentState": "VALIDATED"}
        ]
        self.close_upload_without_response = False
        self.close_status_without_response = False
        self.status_error_status: int | None = None

    @property
    def base_url(self) -> str:
        host, port = self.server_address[:2]
        return f"http://{host}:{port}"

    def next_upload_response(self) -> tuple[int, bytes, str]:
        if len(self.upload_script) > 1:
            return self.upload_script.pop(0)
        return self.upload_script[0]

    def next_status_payload(self) -> dict:
        if len(self.status_script) > 1:
            return self.status_script.pop(0)
        return self.status_script[0]


class _ServerHarness(unittest.TestCase):
    def start_server(self, server: http.server.ThreadingHTTPServer) -> http.server.ThreadingHTTPServer:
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

    def start_fake_central(self, **attributes) -> _FakeCentral:
        server = _FakeCentral()
        for name, value in attributes.items():
            setattr(server, name, value)
        self.start_server(server)
        return server

    def start_pages(self, root: Path) -> str:
        handler = functools.partial(_QuietPagesHandler, directory=str(root))
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.start_server(server)
        host, port = server.server_address[:2]
        return f"http://{host}:{port}"


# ---------------------------------------------------------------------------
# rebuild_central_bundle
# ---------------------------------------------------------------------------


class RebuildCentralBundleTests(_ServerHarness):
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

    def make_pages(self, base: Path) -> tuple[str, dict]:
        _build_pages_tree(base, self.gnupghome)
        manifest = _write_pages_manifest(base)
        base_url = self.start_pages(base)
        return base_url, manifest

    def call_rebuild(self, base_url: str, output_zip: Path, **overrides) -> dict:
        params = {
            "base_url": base_url,
            "product": PRODUCT,
            "expected_source_repo": SOURCE_REPO,
            "release_tag": RELEASE_TAG,
            "release_sha": RELEASE_SHA,
            "public_key": self.public_key,
            "output_zip": output_zip,
        }
        params.update(overrides)
        return rebuild_central_bundle(**params)

    def test_rebuild_zip_matches_manifest_exactly_and_excludes_pages_extras(self) -> None:
        """重建的 ZIP 与 manifest 逐 entry 一致：路径集合、SHA-256、字节内容；
        Pages 独有的 metadata、旧版本文件、其他 manifest 不进 ZIP。"""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            base_url, manifest = self.make_pages(base)
            output_zip = base / "out" / "central-bundle.zip"
            rebuilt = self.call_rebuild(base_url, output_zip)
            self.assertEqual(rebuilt, manifest)
            self.assertTrue(output_zip.is_file())

            entry_paths = {entry["path"] for entry in manifest["entries"]}
            with zipfile.ZipFile(output_zip) as archive:
                names = archive.namelist()
                self.assertEqual(len(names), len(entry_paths))
                self.assertEqual(set(names), entry_paths)
                for entry in manifest["entries"]:
                    data = archive.read(entry["path"])
                    self.assertEqual(
                        hashlib.sha256(data).hexdigest(), entry["sha256"]
                    )
                    # 字节与 Pages 上的文件完全一致（复用原文件，不重新构建）。
                    self.assertEqual(data, (base / entry["path"]).read_bytes())
                self.assertFalse(
                    any("maven-metadata" in name for name in names),
                    "Pages metadata must never enter the Central bundle",
                )
                self.assertFalse(any("0.9.9" in name for name in names))

    def test_rebuild_rejects_source_repo_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            base_url, _ = self.make_pages(base)
            output_zip = base / "central-bundle.zip"
            with self.assertRaisesRegex(ValueError, "source_repo"):
                self.call_rebuild(
                    base_url, output_zip, expected_source_repo="qiangyt/kailash"
                )
            self.assertFalse(output_zip.exists())

    def test_rebuild_rejects_product_tag_sha_mismatch(self) -> None:
        # 每个用例的 fixture 都能通过 schema 校验、能下载到 manifest，
        # assertRaisesRegex 钉死失败来自「manifest 字段与参数的等值比对」。
        invalid = (
            ("product", dict(product="kailash"), "product"),
            ("release_tag", dict(release_tag="v0.9.9"), "release_tag"),
            ("release_sha", dict(release_sha="b" * 40), "release_sha"),
        )
        for label, override, field in invalid:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                base_url, _ = self.make_pages(base)
                with self.assertRaisesRegex(ValueError, field):
                    self.call_rebuild(base_url, base / "central-bundle.zip", **override)

    def test_rebuild_missing_manifest_fails_with_hint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            _build_pages_tree(base, self.gnupghome)
            # 只伺服目录树，不写该 tag 的 manifest。
            base_url = self.start_pages(base)
            with self.assertRaisesRegex(FileNotFoundError, "manifest"):
                self.call_rebuild(base_url, base / "central-bundle.zip")

    def test_rebuild_rejects_manifest_with_empty_entries(self) -> None:
        """整合审查 M-2 钉子：entries 为空的 manifest 过得了 schema 校验与四字段
        等值比对，必须在重建前拒绝——否则会「成功」产出空 ZIP 当作发布完成。"""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            _build_pages_tree(base, self.gnupghome)
            empty = {
                "schema_version": 1,
                "product": PRODUCT,
                "source_repo": SOURCE_REPO,
                "release_tag": RELEASE_TAG,
                "release_sha": RELEASE_SHA,
                "central_plugin_version": CENTRAL_PLUGIN_VERSION,
                "entries": [],
            }
            manifest_path = base / "manifests" / PRODUCT / f"{RELEASE_TAG}.json"
            manifest_path.parent.mkdir(parents=True, exist_ok=True)
            manifest_path.write_text(
                json.dumps(empty, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            base_url = self.start_pages(base)
            output_zip = base / "central-bundle.zip"
            with self.assertRaisesRegex(ValueError, "entries"):
                self.call_rebuild(base_url, output_zip)
            self.assertFalse(output_zip.exists())

    def test_rebuild_rejects_corrupted_entry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            base_url, _ = self.make_pages(base)
            victim = base / _ARTIFACT_FILES[2]
            victim.write_bytes(b"tampered bytes\n")
            with self.assertRaisesRegex(ValueError, _ARTIFACT_FILES[2]):
                self.call_rebuild(base_url, base / "central-bundle.zip")

    def test_rebuild_missing_entry_file_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            base_url, _ = self.make_pages(base)
            (base / _ARTIFACT_FILES[1]).unlink()
            with self.assertRaisesRegex(FileNotFoundError, "sdk-1.0.0.pom"):
                self.call_rebuild(base_url, base / "central-bundle.zip")

    def test_rebuild_rejects_invalid_signature(self) -> None:
        """构件被篡改后 manifest 同步按篡改内容登记（hash 一致、下载可过），
        但签名对不上 → GPG 验签必须失败，ZIP 不落盘。"""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            _build_pages_tree(base, self.gnupghome)
            tampered = base / f"{_ARTIFACT_FILES[0]}.asc"
            tampered.write_text(
                "-----BEGIN PGP SIGNATURE-----\nnot a real signature\n"
                "-----END PGP SIGNATURE-----\n",
                encoding="utf-8",
            )
            # 按篡改后的现状写 manifest，让下载与 SHA-256 校验都能通过。
            _write_pages_manifest(base)
            base_url = self.start_pages(base)
            output_zip = base / "central-bundle.zip"
            with self.assertRaisesRegex(ValueError, "signature"):
                self.call_rebuild(base_url, output_zip)
            self.assertFalse(output_zip.exists())

    def test_rebuild_rejects_manifest_without_asc_for_artifacts(self) -> None:
        """Finding 4 回归：manifest 登记 POM/JAR 却缺对应 .asc entry → 重建失败并列出缺失项。"""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            _build_pages_tree(base, self.gnupghome)
            # 按磁盘现状收集全部 entry，然后剔除全部 .asc。
            full_entries = _manifest_entries(base)
            no_asc = [entry for entry in full_entries if not entry["path"].endswith(".asc")]
            manifest = {
                "schema_version": 1,
                "product": PRODUCT,
                "source_repo": SOURCE_REPO,
                "release_tag": RELEASE_TAG,
                "release_sha": RELEASE_SHA,
                "central_plugin_version": CENTRAL_PLUGIN_VERSION,
                "entries": no_asc,
            }
            manifest_path = base / "manifests" / PRODUCT / f"{RELEASE_TAG}.json"
            manifest_path.parent.mkdir(parents=True, exist_ok=True)
            manifest_path.write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            base_url = self.start_pages(base)
            output_zip = base / "central-bundle.zip"
            with self.assertRaises(ValueError) as ctx:
                self.call_rebuild(base_url, output_zip)
            message = str(ctx.exception)
            for artifact in _ARTIFACT_FILES:
                self.assertIn(f"{artifact}.asc", message)
            self.assertFalse(output_zip.exists())


# ---------------------------------------------------------------------------
# wait_for_central
# ---------------------------------------------------------------------------


class WaitForCentralTests(_ServerHarness):
    USER = "user"
    TOKEN = "secret"

    def expected_authorization(self) -> str:
        raw = base64.b64encode(f"{self.USER}:{self.TOKEN}".encode()).decode()
        return f"Bearer {raw}"

    def test_pending_validating_validated_eventually_succeeds(self) -> None:
        server = self.start_fake_central(
            status_script=[
                {"deploymentId": DEPLOYMENT_ID, "deploymentState": "PENDING"},
                {"deploymentId": DEPLOYMENT_ID, "deploymentState": "VALIDATING"},
                {"deploymentId": DEPLOYMENT_ID, "deploymentState": "VALIDATED"},
            ]
        )
        result = wait_for_central(
            DEPLOYMENT_ID,
            self.USER,
            self.TOKEN,
            timeout_seconds=30,
            poll_seconds=0.05,
            base_url=server.base_url,
        )
        self.assertEqual(result["deploymentState"], "VALIDATED")
        self.assertEqual(len(server.status_requests), 3)
        for request in server.status_requests:
            self.assertEqual(request["authorization"], self.expected_authorization())
            self.assertEqual(request["query"], {"id": DEPLOYMENT_ID})

    def test_publishing_published_is_accepted_as_success(self) -> None:
        server = self.start_fake_central(
            status_script=[
                {"deploymentId": DEPLOYMENT_ID, "deploymentState": "PUBLISHING"},
                {"deploymentId": DEPLOYMENT_ID, "deploymentState": "PUBLISHED"},
            ]
        )
        result = wait_for_central(
            DEPLOYMENT_ID,
            self.USER,
            self.TOKEN,
            timeout_seconds=30,
            poll_seconds=0.05,
            base_url=server.base_url,
        )
        self.assertEqual(result["deploymentState"], "PUBLISHED")

    def test_failed_raises_with_raw_errors(self) -> None:
        errors = [
            {"type": "VALIDATION", "message": "missing sources jar"},
            {"type": "VALIDATION", "message": "bad checksum"},
        ]
        server = self.start_fake_central(
            status_script=[
                {
                    "deploymentId": DEPLOYMENT_ID,
                    "deploymentState": "FAILED",
                    "errors": errors,
                }
            ]
        )
        with self.assertRaises(CentralDeploymentFailed) as ctx:
            wait_for_central(
                DEPLOYMENT_ID,
                self.USER,
                self.TOKEN,
                timeout_seconds=30,
                poll_seconds=0.05,
                base_url=server.base_url,
            )
        self.assertEqual(ctx.exception.errors, errors)
        self.assertEqual(ctx.exception.deployment_id, DEPLOYMENT_ID)
        self.assertIn(DEPLOYMENT_ID, str(ctx.exception))
        self.assertIn("missing sources jar", str(ctx.exception))

    def test_unknown_state_fails_fast(self) -> None:
        server = self.start_fake_central(
            status_script=[
                {"deploymentId": DEPLOYMENT_ID, "deploymentState": "MAGICAL"}
            ]
        )
        with self.assertRaisesRegex(RuntimeError, "MAGICAL") as ctx:
            wait_for_central(
                DEPLOYMENT_ID,
                self.USER,
                self.TOKEN,
                timeout_seconds=30,
                poll_seconds=0.05,
                base_url=server.base_url,
            )
        self.assertEqual(ctx.exception.deployment_id, DEPLOYMENT_ID)
        self.assertIn(DEPLOYMENT_ID, str(ctx.exception))

    def test_unknown_state_message_truncates_payload(self) -> None:
        """未知状态的错误消息嵌完整 payload，但长度必须截断，防巨型响应刷屏。"""
        junk = "x" * 5000
        server = self.start_fake_central(
            status_script=[
                {
                    "deploymentId": DEPLOYMENT_ID,
                    "deploymentState": "MAGICAL",
                    "errors": [junk],
                }
            ]
        )
        with self.assertRaises(RuntimeError) as ctx:
            wait_for_central(
                DEPLOYMENT_ID,
                self.USER,
                self.TOKEN,
                timeout_seconds=30,
                poll_seconds=0.05,
                base_url=server.base_url,
            )
        message = str(ctx.exception)
        self.assertIn("MAGICAL", message)
        self.assertLess(len(message), 2400)

    def test_wait_rejects_missing_credentials_locally(self) -> None:
        """None/空凭证必须在本地立即拒绝（ValueError），不发任何网络请求。"""
        cases = (
            (None, "secret"),
            ("user", None),
            ("", "secret"),
            ("user", ""),
        )
        for username, token in cases:
            with self.subTest(username=username, token=token):
                with self.assertRaises(ValueError):
                    wait_for_central(
                        DEPLOYMENT_ID,
                        username,
                        token,
                        timeout_seconds=30,
                        poll_seconds=0.05,
                        base_url="http://127.0.0.1:1",
                    )

    def test_missing_state_fails_fast(self) -> None:
        server = self.start_fake_central(status_script=[{"deploymentId": DEPLOYMENT_ID}])
        with self.assertRaisesRegex(RuntimeError, "deploymentState"):
            wait_for_central(
                DEPLOYMENT_ID,
                self.USER,
                self.TOKEN,
                timeout_seconds=30,
                poll_seconds=0.05,
                base_url=server.base_url,
            )

    def test_timeout_raises_and_preserves_deployment_id(self) -> None:
        server = self.start_fake_central(
            status_script=[
                {"deploymentId": DEPLOYMENT_ID, "deploymentState": "PENDING"}
            ]
        )
        with self.assertRaises(TimeoutError) as ctx:
            wait_for_central(
                DEPLOYMENT_ID,
                self.USER,
                self.TOKEN,
                timeout_seconds=1,
                poll_seconds=0.2,
                base_url=server.base_url,
            )
        self.assertEqual(ctx.exception.deployment_id, DEPLOYMENT_ID)
        self.assertIn(DEPLOYMENT_ID, str(ctx.exception))
        self.assertGreaterEqual(len(server.status_requests), 2)

    def test_status_http_error_fails_fast_with_deployment_id(self) -> None:
        server = self.start_fake_central(status_error_status=500)
        with self.assertRaisesRegex(RuntimeError, DEPLOYMENT_ID):
            wait_for_central(
                DEPLOYMENT_ID,
                self.USER,
                self.TOKEN,
                timeout_seconds=30,
                poll_seconds=0.05,
                base_url=server.base_url,
            )
        self.assertEqual(len(server.status_requests), 1)


# ---------------------------------------------------------------------------
# upload_central
# ---------------------------------------------------------------------------


class UploadCentralTests(_ServerHarness):
    USER = "user"
    TOKEN = "secret"

    @classmethod
    def setUpClass(cls) -> None:
        cls._class_tmp = tempfile.TemporaryDirectory()
        cls.bundle = Path(cls._class_tmp.name) / "central-bundle.zip"
        with zipfile.ZipFile(cls.bundle, "w") as archive:
            archive.writestr("com/wxcount/a/1.0.0/a-1.0.0.pom", b"pom bytes")

    @classmethod
    def tearDownClass(cls) -> None:
        cls._class_tmp.cleanup()

    def expected_authorization(self) -> str:
        raw = base64.b64encode(f"{self.USER}:{self.TOKEN}".encode()).decode()
        return f"Bearer {raw}"

    def assert_single_bundle_part(self, request: dict) -> None:
        content_type = request["content_type"]
        assert content_type is not None
        self.assertTrue(content_type.startswith("multipart/form-data; boundary="))
        boundary = content_type.split("boundary=", 1)[1]
        segments = request["body"].split(f"--{boundary}".encode())
        dispositions = [segment for segment in segments if b"Content-Disposition" in segment]
        self.assertEqual(
            len(dispositions), 1, "upload body must contain exactly one form field"
        )
        disposition, _, payload = dispositions[0].partition(b"\r\n\r\n")
        self.assertRegex(disposition.decode(), 'name="bundle"')
        # RFC 2046：数据之后的 CRLF 属于边界分隔行，不属于字段内容。
        self.assertTrue(payload.endswith(b"\r\n"))
        self.assertEqual(payload[:-2], self.bundle.read_bytes())

    def test_upload_returns_deployment_id_after_validated(self) -> None:
        server = self.start_fake_central(
            upload_script=[(201, f" {DEPLOYMENT_ID} \n".encode(), "text/plain")],
            status_script=[
                {"deploymentId": DEPLOYMENT_ID, "deploymentState": "VALIDATED"}
            ],
        )
        deployment_id = upload_central(
            self.bundle,
            username=self.USER,
            token=self.TOKEN,
            base_url=server.base_url,
        )
        self.assertEqual(deployment_id, DEPLOYMENT_ID)
        request = server.upload_requests[0]
        self.assertEqual(request["authorization"], self.expected_authorization())
        self.assertEqual(request["query"], {"publishingType": "USER_MANAGED"})
        self.assert_single_bundle_part(request)

    def test_upload_uses_env_credentials_when_not_passed(self) -> None:
        server = self.start_fake_central()
        env_patch = patch.dict(
            os.environ,
            {"CENTRAL_TOKEN_USER": "env-user", "CENTRAL_TOKEN_VALUE": "env-secret"},
        )
        with env_patch:
            deployment_id = upload_central(self.bundle, base_url=server.base_url)
        self.assertEqual(deployment_id, DEPLOYMENT_ID)
        expected = "Bearer " + base64.b64encode(b"env-user:env-secret").decode()
        self.assertEqual(server.upload_requests[0]["authorization"], expected)

    def test_upload_without_credentials_anywhere_fails(self) -> None:
        server = self.start_fake_central()
        env_patch = patch.dict(
            os.environ, {"CENTRAL_TOKEN_USER": "", "CENTRAL_TOKEN_VALUE": ""}
        )
        with env_patch, self.assertRaisesRegex(RuntimeError, "CENTRAL_TOKEN_USER"):
            upload_central(self.bundle, base_url=server.base_url)
        self.assertEqual(server.upload_requests, [])

    def test_upload_non_201_reports_server_error_and_skips_polling(self) -> None:
        server = self.start_fake_central(
            upload_script=[(401, b'{"error":"bad credentials"}', "application/json")],
        )
        with self.assertRaisesRegex(RuntimeError, "bad credentials"):
            upload_central(
                self.bundle,
                username=self.USER,
                token=self.TOKEN,
                base_url=server.base_url,
            )
        self.assertEqual(len(server.upload_requests), 1)
        self.assertEqual(server.status_requests, [])

    def test_upload_unexpected_success_status_fails(self) -> None:
        server = self.start_fake_central(
            upload_script=[(200, b"ok", "text/plain")],
        )
        with self.assertRaisesRegex(RuntimeError, "201"):
            upload_central(
                self.bundle,
                username=self.USER,
                token=self.TOKEN,
                base_url=server.base_url,
            )

    def test_upload_connection_interrupted_fails_without_retry(self) -> None:
        server = self.start_fake_central(close_upload_without_response=True)
        with self.assertRaises(RuntimeError) as ctx:
            upload_central(
                self.bundle,
                username=self.USER,
                token=self.TOKEN,
                base_url=server.base_url,
            )
        message = str(ctx.exception)
        self.assertIn("central.sonatype.com", message)
        # 只发起过一次上传：连接中断绝不自动重传。
        self.assertEqual(len(server.upload_requests), 1)
        self.assertEqual(server.status_requests, [])

    def test_upload_propagates_failed_status(self) -> None:
        server = self.start_fake_central(
            status_script=[
                {
                    "deploymentId": DEPLOYMENT_ID,
                    "deploymentState": "FAILED",
                    "errors": [{"message": "jar is not signed"}],
                }
            ]
        )
        with self.assertRaises(CentralDeploymentFailed) as ctx:
            upload_central(
                self.bundle,
                username=self.USER,
                token=self.TOKEN,
                base_url=server.base_url,
            )
        self.assertEqual(ctx.exception.errors, [{"message": "jar is not signed"}])
        self.assertEqual(ctx.exception.deployment_id, DEPLOYMENT_ID)
        self.assertIn(DEPLOYMENT_ID, str(ctx.exception))

    def test_upload_logs_id_after_201_and_attaches_id_on_status_connection_drop(self) -> None:
        """Finding 2 回归：上传收到 HTTP 201 后立即把 deployment ID 记入日志；
        随后状态查询连接中断时，抛出的 RuntimeError 消息和 deployment_id 属性都含该 ID。"""
        server = self.start_fake_central(close_status_without_response=True)
        with self.assertLogs("tools.central", level="INFO") as logs:
            with self.assertRaises(RuntimeError) as ctx:
                upload_central(
                    self.bundle,
                    username=self.USER,
                    token=self.TOKEN,
                    base_url=server.base_url,
                )
        self.assertIn(DEPLOYMENT_ID, "\n".join(logs.output))
        self.assertEqual(ctx.exception.deployment_id, DEPLOYMENT_ID)
        self.assertIn(DEPLOYMENT_ID, str(ctx.exception))
        self.assertIn("central.sonatype.com", str(ctx.exception))
        self.assertEqual(len(server.upload_requests), 1)
        self.assertEqual(len(server.status_requests), 1)

    def test_upload_sanitizes_filename_control_characters(self) -> None:
        """bundle 文件名里的 CR/LF/引号/反斜杠必须清洗掉，multipart 头不能被打断。"""
        with tempfile.TemporaryDirectory() as tmp:
            tricky = Path(tmp) / "central\r\nbundle\"x.zip"
            tricky.write_bytes(self.bundle.read_bytes())
            server = self.start_fake_central()
            upload_central(
                tricky,
                username=self.USER,
                token=self.TOKEN,
                base_url=server.base_url,
            )
            body = server.upload_requests[0]["body"]
            disposition_lines = [
                line for line in body.split(b"\r\n") if line.startswith(b"Content-Disposition:")
            ]
            self.assertEqual(len(disposition_lines), 1)
            header = disposition_lines[0].decode()
            filename = header.split('filename="', 1)[1].split('"', 1)[0]
            self.assertNotIn("\r", filename)
            self.assertNotIn("\n", filename)
            self.assertNotIn('"', filename)
            self.assertEqual(filename, "central__bundle_x.zip")

    def test_upload_rejects_unknown_publishing_type_before_any_request(self) -> None:
        server = self.start_fake_central()
        with self.assertRaisesRegex(ValueError, "publishing_type"):
            upload_central(
                self.bundle,
                username=self.USER,
                token=self.TOKEN,
                publishing_type="AUTO",
                base_url=server.base_url,
            )
        self.assertEqual(server.upload_requests, [])

    def test_upload_missing_bundle_fails(self) -> None:
        with self.assertRaises(FileNotFoundError):
            upload_central(
                Path("does-not-exist.zip"),
                username=self.USER,
                token=self.TOKEN,
            )


# ---------------------------------------------------------------------------
# 缺省值契约（CLI 分发器测试见 test_cli.py）
# ---------------------------------------------------------------------------


class DefaultBaseUrlTests(unittest.TestCase):
    def test_default_base_url_is_production_portal(self) -> None:
        self.assertEqual(DEFAULT_CENTRAL_BASE_URL, "https://central.sonatype.com")


if __name__ == "__main__":
    unittest.main()

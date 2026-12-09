"""CLI 分发器（``tools.maven_publish.main``）的测试。

覆盖三层：

- **接线**：prepare-pages / rebuild-central / upload-central 三个子命令分别路由到
  ``prepare_pages`` 与 ``tools.central`` 的既有函数（patch 被调函数后断言入参与
  退出码，不真跑网络/gpg）；
- **用法面**：退出码 2 契约——未知子命令、缺必填旗标、token 类旗标被拒、非
  https base URL 被拒；
- **入口**：``python3 -m tools.maven_publish --help`` 列出全部已实现子命令；
  ``python3 -m tools.central`` 无独立入口（M-1：分发器统一承载，subprocess 实跑）。

运行失败到退出码 1 的凭证面（缺 CENTRAL_TOKEN_*）也在这里钉住：失败必须发生
在任何网络动作之前。

（Task 3A 起 write-public-settings / check-upstreams / check-release-order 三个
子命令转正注册，其行为测试在 test_public_build.py；Task 5 起 publish-pages
转正注册，其行为测试在 test_publish_pages.py；Task 6 起 verify-pages 转正注册，
其行为测试在 test_verify_pages.py；本文件对这些命令不再重复覆盖接线/用法面/
入口三层。）
"""

import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from tools.maven_publish import main

PRODUCT = "wxcount-java"
SOURCE_REPO = "qiangyt/wxcount-java"
RELEASE_TAG = "v1.0.0"
RELEASE_SHA = "a" * 40
VERSION = "1.0.0"
CENTRAL_PLUGIN_VERSION = "0.12.0"

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _run_module(module_args: list[str]) -> subprocess.CompletedProcess[str]:
    """在仓根以 ``python3 -m <module>`` 实跑一个子进程（-m 形态依赖 cwd 解析包）。"""
    return subprocess.run(
        [sys.executable, "-m", *module_args],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def prepare_args() -> list[str]:
    return [
        "prepare-pages",
        "--bundle",
        "target/central-publishing/central-bundle.zip",
        "--pom",
        "pom.xml",
        "--product",
        PRODUCT,
        "--source-repo",
        SOURCE_REPO,
        "--release-tag",
        RELEASE_TAG,
        "--release-sha",
        RELEASE_SHA,
        "--version",
        VERSION,
        "--central-plugin-version",
        CENTRAL_PLUGIN_VERSION,
        "--public-key",
        "tools/keys/wxcount-release.asc",
        "--output",
        "staging",
    ]


def rebuild_args(base_url: str) -> list[str]:
    return [
        "rebuild-central",
        "--base-url",
        base_url,
        "--product",
        PRODUCT,
        "--source-repo",
        SOURCE_REPO,
        "--release-tag",
        RELEASE_TAG,
        "--release-sha",
        RELEASE_SHA,
        "--public-key",
        "public.asc",
        "--output",
        "central-bundle.zip",
    ]


class DispatcherRoutingTests(unittest.TestCase):
    """三个子命令各自路由到正确函数、成功打印与退出码 0。"""

    def test_prepare_pages_routes_to_prepare_pages_function(self) -> None:
        with patch(
            "tools.maven_publish.prepare_pages"
        ) as mock_prepare, contextlib.redirect_stdout(io.StringIO()) as stdout:
            exit_code = main(prepare_args())
        self.assertEqual(exit_code, 0)
        self.assertIn("prepared staging", stdout.getvalue())
        mock_prepare.assert_called_once_with(
            bundle=Path("target/central-publishing/central-bundle.zip"),
            root_pom=Path("pom.xml"),
            product=PRODUCT,
            release_tag=RELEASE_TAG,
            release_sha=RELEASE_SHA,
            source_repo=SOURCE_REPO,
            version=VERSION,
            central_plugin_version=CENTRAL_PLUGIN_VERSION,
            public_key=Path("tools/keys/wxcount-release.asc"),
            output_dir=Path("staging"),
        )

    def test_prepare_pages_runtime_failure_returns_exit_code_1(self) -> None:
        with patch(
            "tools.maven_publish.prepare_pages",
            side_effect=ValueError("bundle is not a valid ZIP file: boom"),
        ), contextlib.redirect_stderr(io.StringIO()) as stderr:
            exit_code = main(prepare_args())
        self.assertEqual(exit_code, 1)
        self.assertIn("bundle is not a valid ZIP file", stderr.getvalue())

    def test_rebuild_central_routes_to_central_module(self) -> None:
        manifest = {"entries": [{"path": "a", "sha256": "x"}]}
        with patch(
            "tools.central.rebuild_central_bundle", return_value=manifest
        ) as mock_rebuild, contextlib.redirect_stdout(io.StringIO()) as stdout:
            exit_code = main(rebuild_args("https://qiangyt.github.io/maven"))
        self.assertEqual(exit_code, 0)
        self.assertIn("rebuilt central-bundle.zip", stdout.getvalue())
        self.assertEqual(mock_rebuild.call_args.kwargs, {
            "base_url": "https://qiangyt.github.io/maven",
            "product": PRODUCT,
            "expected_source_repo": SOURCE_REPO,
            "release_tag": RELEASE_TAG,
            "release_sha": RELEASE_SHA,
            "public_key": Path("public.asc"),
            "output_zip": Path("central-bundle.zip"),
        })

    def test_upload_central_routes_to_central_module_and_prints_deployment_id(self) -> None:
        with patch(
            "tools.central.upload_central", return_value="dep-1234"
        ) as mock_upload, contextlib.redirect_stdout(io.StringIO()) as stdout:
            exit_code = main(["upload-central", "--bundle", "central-bundle.zip"])
        self.assertEqual(exit_code, 0)
        self.assertEqual(stdout.getvalue().strip(), "dep-1234")
        self.assertEqual(mock_upload.call_args.kwargs, {"bundle": Path("central-bundle.zip")})


class CliUsageErrorTests(unittest.TestCase):
    """退出码 2 契约：argparse 解析期拒绝的各类用法错误。"""

    def setUp(self) -> None:
        self._class_tmp = tempfile.TemporaryDirectory()
        self.bundle = Path(self._class_tmp.name) / "central-bundle.zip"
        with zipfile.ZipFile(self.bundle, "w") as archive:
            archive.writestr("a.pom", b"pom bytes")
        self.addCleanup(self._class_tmp.cleanup)

    def test_unknown_subcommand_is_usage_error(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                main(["deploy-central", "--product", PRODUCT])
        self.assertEqual(ctx.exception.code, 2)

    def test_rebuild_rejects_non_https_base_url(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()) as stderr:
            with self.assertRaises(SystemExit) as ctx:
                main(rebuild_args("http://127.0.0.1:1"))
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("https://", stderr.getvalue())

    def test_rebuild_public_key_flag_is_required(self) -> None:
        args = rebuild_args("https://qiangyt.github.io/maven")
        args.remove("--public-key")
        args.remove("public.asc")
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                main(args)
        self.assertEqual(ctx.exception.code, 2)

    def test_prepare_pages_missing_flag_is_usage_error(self) -> None:
        args = prepare_args()
        args.remove("--release-sha")
        args.remove(RELEASE_SHA)
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                main(args)
        self.assertEqual(ctx.exception.code, 2)

    def test_upload_never_accepts_credential_flags(self) -> None:
        for flag in ("--token", "--username", "--token-user", "--token-value", "-t"):
            with self.subTest(flag=flag), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as ctx:
                    main(["upload-central", "--bundle", str(self.bundle), flag, "x"])
                # 同上：块外断言，退出码 2 被钉住；subTest 块内保持逐旗标归因。
                self.assertEqual(ctx.exception.code, 2)

    def test_upload_never_accepts_publishing_type_flag(self) -> None:
        """publishingType 恒为 USER_MANAGED（README/计划里的 workflow 只传 --bundle），
        CLI 不暴露改写旗标。"""
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                main(
                    [
                        "upload-central",
                        "--bundle",
                        str(self.bundle),
                        "--publishing-type",
                        "AUTOMATIC",
                    ]
                )
        self.assertEqual(ctx.exception.code, 2)


class CliFailureExitTests(unittest.TestCase):
    """退出码 1 契约：运行失败打印 error 到 stderr。"""

    def setUp(self) -> None:
        self._class_tmp = tempfile.TemporaryDirectory()
        self.bundle = Path(self._class_tmp.name) / "central-bundle.zip"
        with zipfile.ZipFile(self.bundle, "w") as archive:
            archive.writestr("a.pom", b"pom bytes")
        self.addCleanup(self._class_tmp.cleanup)

    def test_upload_without_env_credentials_fails_before_network(self) -> None:
        with patch.dict(
            os.environ, {"CENTRAL_TOKEN_USER": "", "CENTRAL_TOKEN_VALUE": ""}
        ), contextlib.redirect_stderr(io.StringIO()) as stderr:
            exit_code = main(["upload-central", "--bundle", str(self.bundle)])
        self.assertEqual(exit_code, 1)
        self.assertIn("CENTRAL_TOKEN_USER", stderr.getvalue())


class ModuleEntryTests(unittest.TestCase):
    """subprocess 实跑：-m 入口形态的钉子（分发器唯一入口、central 无独立入口）。"""

    def test_maven_publish_module_help_lists_all_registered_subcommands(self) -> None:
        result = _run_module(["tools.maven_publish", "--help"])
        self.assertEqual(result.returncode, 0, result.stderr)
        for command in (
            "prepare-pages",
            "write-public-settings",
            "check-upstreams",
            "check-release-order",
            "publish-pages",
            "verify-pages",
            "rebuild-central",
            "upload-central",
        ):
            self.assertIn(command, result.stdout)

    def test_central_module_has_no_standalone_entry(self) -> None:
        """M-1：``python3 -m tools.central`` 只是导入并退出（0、无输出），
        不再有自己的 argparse / usage 输出。"""
        result = _run_module(["tools.central"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, "")


if __name__ == "__main__":
    unittest.main()

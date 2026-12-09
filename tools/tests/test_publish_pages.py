"""publish_pages 的测试：Pages 不可变合并、普通 push 与 non-fast-forward 重试。

fixture 形态（全程只打本地路径，不触碰任何真实远端）：

- ``git init --bare -b master`` 起本地远端 ``remote.git``；
- ``work`` 目录 init + push 出含 README 的 master，作为构件仓 worktree（干净、
  分支 master，满足 publish_pages 的入口校验）；
- ``rival-N`` clone 模拟竞争发布者：在 publish_pages 真实执行 push 之前抢推远端
  master，让 push 被 git 以 non-fast-forward 家族拒绝（真实拒绝而非 mock 假拒绝；
  git 2.39 对「远端领先」实际输出 ``(fetch first)``——竞争提交本地还没有——或
  ``(non-fast-forward)``（远端 tip 已知但不是祖先），两者都必须触发重试）；
- 需要让 push「假成功」或录制 push 参数的用例 patch ``tools.maven_publish._run_git``
  （包装真实实现），与 test_prepare_pages patch subprocess.run 同一手法。

staging fixture 与 prepare_pages 的产物同构：``staging-<tag>/repo/``（GAV 树）+
``staging-<tag>/release-manifest.json``。
"""

import contextlib
import hashlib
import io
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import maven_publish
from tools.maven_publish import (
    BundleEntry,
    PublishConflict,
    ReleaseManifest,
    main,
    publish_pages,
    save_manifest,
)

PRODUCT = "wxcount-java"
RELEASE_TAG = "v1.0.0"
RELEASE_SHA = "a" * 40
SOURCE_REPO = "qiangyt/wxcount-java"
CENTRAL_PLUGIN_VERSION = "0.12.0"

_GIT_ENV = ("-c", "user.email=tools-test@example.com", "-c", "user.name=tools-test")


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(args)} in {cwd} failed:\n"
            f"stdout: {result.stdout}\nstderr: {result.stderr}"
        )
    return result


def _commit_all(cwd: Path, message: str) -> str:
    _git(cwd, "add", "-A")
    _git(cwd, *_GIT_ENV, "commit", "-q", "-m", message)
    return _git(cwd, "rev-parse", "HEAD").stdout.strip()


class PublishPagesTestBase(unittest.TestCase):
    """公共设施：本地 bare 远端 + 干净 worktree + push 录制器与竞争者。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.remote = self.base / "remote.git"
        self.work = self.base / "work"
        self.rival_count = 0
        self.push_calls: list[tuple[str, ...]] = []
        _git(self.base, "init", "--bare", "-b", "master", str(self.remote))
        _git(self.base, "init", "-b", "master", str(self.work))
        (self.work / "README.md").write_text(
            "# qiangyt/maven artifact repository\n", encoding="utf-8"
        )
        _commit_all(self.work, "init")
        _git(self.work, "remote", "add", "origin", str(self.remote))
        _git(self.work, "push", "-q", "-u", "origin", "master")

    # -- fixture 构造 -------------------------------------------------------

    def build_staging(
        self, tag: str, content: bytes, checksums: dict[str, str] | None = None
    ) -> tuple[Path, Path]:
        """生成 prepare_pages 同构 staging：``staging-<tag>/repo`` + ``release-manifest.json``。

        GAV 固定为 com/wxcount/sdk/<version>，构件文件 sdk-<version>.pom + .asc；
        ``checksums`` 额外为 POM 写 ``<kind>=<声明摘要>`` 伴生文件（供 checksum
        校验失败用例构造坏伴生文件），全部文件都登记进 manifest entries。
        """
        version = tag[1:]
        staging = self.base / f"staging-{tag}"
        repo_dir = staging / "repo"
        version_dir = repo_dir / "com" / "wxcount" / "sdk" / version
        version_dir.mkdir(parents=True)
        pom_relative = f"com/wxcount/sdk/{version}/sdk-{version}.pom"
        (repo_dir / pom_relative).write_bytes(content)
        asc_relative = f"{pom_relative}.asc"
        asc_content = b"-----FAKE ARMOR SIGNATURE-----\n"
        (repo_dir / asc_relative).write_bytes(asc_content)
        entries = [
            BundleEntry(path=pom_relative, sha256=hashlib.sha256(content).hexdigest()),
            BundleEntry(
                path=asc_relative, sha256=hashlib.sha256(asc_content).hexdigest()
            ),
        ]
        for kind, declared in sorted((checksums or {}).items()):
            sidecar_relative = f"{pom_relative}.{kind}"
            (repo_dir / sidecar_relative).write_text(declared, encoding="ascii")
            entries.append(
                BundleEntry(
                    path=sidecar_relative,
                    sha256=hashlib.sha256(declared.encode()).hexdigest(),
                )
            )
        manifest = ReleaseManifest(
            schema_version=1,
            product=PRODUCT,
            source_repo=SOURCE_REPO,
            release_tag=tag,
            release_sha=RELEASE_SHA,
            central_plugin_version=CENTRAL_PLUGIN_VERSION,
            entries=tuple(entries),
        )
        manifest_path = staging / "release-manifest.json"
        save_manifest(manifest_path, manifest.to_dict())
        return repo_dir, manifest_path

    # -- 断言与驱动辅助 -----------------------------------------------------

    def publish(self, staging: Path, manifest_path: Path, **overrides: object) -> str:
        params: dict[str, object] = {
            "repo": self.work,
            "staging": staging,
            "manifest_path": manifest_path,
            "product": PRODUCT,
            "release_tag": RELEASE_TAG,
        }
        params.update(overrides)
        return publish_pages(**params)  # type: ignore[arg-type]

    def remote_master_sha(self) -> str:
        return _git(self.work, "ls-remote", "origin", "refs/heads/master").stdout.split()[0]

    def tracked_files(self) -> set[str]:
        output = _git(self.work, "ls-tree", "-r", "--name-only", "HEAD").stdout
        return {line for line in output.splitlines() if line}

    def rival_push(self, relative: str, content: str) -> None:
        """竞争发布者：clone 远端、追加文件、推进 master。"""
        rival = self.base / f"rival-{self.rival_count}"
        self.rival_count += 1
        _git(self.base, "clone", "-q", str(self.remote), str(rival))
        path = rival / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        _commit_all(rival, f"rival adds {relative}")
        _git(rival, "push", "-q", "origin", "master")

    def record_pushes(self, before_push: "callable | None" = None):  # type: ignore[valid-type]
        """patch ``_run_git``：录制全部 push 调用参数；``before_push`` 在真实 push
        执行前触发（模拟竞争者抢推造成的 non-fast-forward 竞态）。

        原函数必须在 patch 之前绑定进闭包——patch 后 ``maven_publish._run_git``
        属性已指向 mock，wrapper 里再按模块属性取用会无限递归。
        """
        real_run_git = maven_publish._run_git

        def recording(cwd: Path, *args: str, **kwargs: object):
            if args and args[0] == "push":
                self.push_calls.append(args)
                if before_push is not None:
                    before_push()
            return real_run_git(cwd, *args, **kwargs)  # type: ignore[arg-type]

        return patch("tools.maven_publish._run_git", side_effect=recording)

    def assert_never_force_pushed(self) -> None:
        """所有 push 调用的参数里不得出现任何 force 形态。"""
        for args in self.push_calls:
            self.assertNotIn("--force", args)
            self.assertNotIn("--force-with-lease", args)


class PublishPagesHappyPathTests(PublishPagesTestBase):
    """首次发布：返回 SHA、远端落盘、commit message、累积发布与监控日志。"""

    def test_first_publish_returns_commit_sha_and_updates_remote(self) -> None:
        staging, manifest = self.build_staging(RELEASE_TAG, b"<project/>\n")
        with self.record_pushes():
            result = self.publish(staging, manifest)
        head = _git(self.work, "rev-parse", "HEAD").stdout.strip()
        self.assertEqual(result, head)
        self.assertEqual(self.remote_master_sha(), head)
        self.assert_never_force_pushed()

        tracked = self.tracked_files()
        self.assertIn("README.md", tracked)
        self.assertIn("com/wxcount/sdk/1.0.0/sdk-1.0.0.pom", tracked)
        self.assertIn("com/wxcount/sdk/1.0.0/sdk-1.0.0.pom.asc", tracked)
        self.assertIn("manifests/wxcount-java/v1.0.0.json", tracked)
        self.assertIn("com/wxcount/sdk/maven-metadata.xml", tracked)
        for kind in ("md5", "sha1", "sha256", "sha512"):
            self.assertIn(f"com/wxcount/sdk/maven-metadata.xml.{kind}", tracked)
        metadata = (self.work / "com/wxcount/sdk/maven-metadata.xml").read_text(
            encoding="utf-8"
        )
        self.assertIn("<latest>1.0.0</latest>", metadata)
        self.assertIn("<release>1.0.0</release>", metadata)
        self.assertIn("<version>1.0.0</version>", metadata)
        self.assertEqual(
            (self.work / "manifests/wxcount-java/v1.0.0.json").read_bytes(),
            manifest.read_bytes(),
        )

    def test_commit_message_records_product_tag_sha_and_manifest_digest(self) -> None:
        staging, manifest = self.build_staging(RELEASE_TAG, b"<project/>\n")
        with self.record_pushes():
            self.publish(staging, manifest)
        message = _git(self.work, "log", "-1", "--format=%B").stdout
        self.assertIn(f"publish {PRODUCT} {RELEASE_TAG}", message)
        self.assertIn(f"product: {PRODUCT}", message)
        self.assertIn(f"source_repo: {SOURCE_REPO}", message)
        self.assertIn(f"release_tag: {RELEASE_TAG}", message)
        self.assertIn(f"release_sha: {RELEASE_SHA}", message)
        self.assertIn(f"manifest_sha256: {hashlib.sha256(manifest.read_bytes()).hexdigest()}", message)

    def test_second_version_accumulates_and_keeps_old_files(self) -> None:
        staging_v1, manifest_v1 = self.build_staging("v1.0.0", b"pom-one\n")
        with self.record_pushes():
            self.publish(staging_v1, manifest_v1)
        old_pom = self.work / "com/wxcount/sdk/1.0.0/sdk-1.0.0.pom"
        old_bytes = old_pom.read_bytes()

        staging_v2, manifest_v2 = self.build_staging("v1.1.0", b"pom-two\n")
        with self.record_pushes():
            self.publish(staging_v2, manifest_v2, release_tag="v1.1.0")

        self.assertEqual(old_pom.read_bytes(), old_bytes)
        tracked = self.tracked_files()
        self.assertIn("README.md", tracked)
        self.assertIn("manifests/wxcount-java/v1.0.0.json", tracked)
        self.assertIn("manifests/wxcount-java/v1.1.0.json", tracked)
        metadata = (self.work / "com/wxcount/sdk/maven-metadata.xml").read_text(
            encoding="utf-8"
        )
        self.assertLess(
            metadata.index("<version>1.0.0</version>"),
            metadata.index("<version>1.1.0</version>"),
            "versions must be listed in ascending order",
        )
        self.assertIn("<latest>1.1.0</latest>", metadata)
        self.assert_never_force_pushed()

    def test_logs_tree_size_and_object_counts(self) -> None:
        staging, manifest = self.build_staging(RELEASE_TAG, b"<project/>\n")
        with self.assertLogs("tools.maven_publish", level="INFO") as captured:
            self.publish(staging, manifest)
        joined = "\n".join(captured.output)
        # du -sh 对小目录输出 904K、对更大目录输出 2.1M（一位小数），两种形态都接受。
        self.assertRegex(joined, r"target tree size \(du -sh \.\): \d+(?:\.\d+)?[KMGT]?\t\.")
        self.assertIn("size-pack", joined)

    def test_commit_identity_pinned_without_global_git_config(self) -> None:
        """全局/系统 git 配置被清空（干净 CI runner）时 commit 仍成功，
        且 author/committer 是实现钉住的机器人身份。"""
        staging, manifest = self.build_staging(RELEASE_TAG, b"<project/>\n")
        with tempfile.NamedTemporaryFile() as empty_config:
            with patch.dict(
                os.environ,
                {
                    "GIT_CONFIG_GLOBAL": empty_config.name,
                    "GIT_CONFIG_SYSTEM": empty_config.name,
                },
            ):
                self.publish(staging, manifest)
        identity = _git(
            self.work, "log", "-1", "--format=%an <%ae>|%cn <%ce>"
        ).stdout.strip()
        pinned = "wxcount-ci <github-actions[bot]@users.noreply.github.com>"
        self.assertEqual(identity, f"{pinned}|{pinned}")

    def test_monitor_failure_does_not_mask_success(self) -> None:
        """du 失败时发布照常成功（返回并确认 SHA），监控降级为 WARNING 留痕，
        且确认日志先于监控输出。"""
        staging, manifest = self.build_staging(RELEASE_TAG, b"<project/>\n")
        real_run = subprocess.run

        def fail_du(args, **kwargs):
            if args[0] == "du":
                raise OSError("du executable is missing")
            return real_run(args, **kwargs)

        with patch(
            "tools.maven_publish.subprocess.run", side_effect=fail_du
        ), self.assertLogs("tools.maven_publish", level="INFO") as captured:
            result = self.publish(staging, manifest)
        self.assertEqual(result, self.remote_master_sha())
        joined = "\n".join(captured.output)
        self.assertIn("target tree size not reported", joined)
        self.assertLess(
            joined.index("published wxcount-java v1.0.0"),
            joined.index("target tree size not reported"),
            "the confirmation log must come before monitoring output",
        )


class PublishImmutableConflictTests(PublishPagesTestBase):
    """不可变冲突：同 GAV 重发、部分目录存在、竞争者抢先发布同 GAV。"""

    def test_republishing_same_release_raises_conflict(self) -> None:
        staging, manifest = self.build_staging(RELEASE_TAG, b"<project/>\n")
        with self.record_pushes():
            self.publish(staging, manifest)
        sha_after_first = self.remote_master_sha()

        with self.assertRaises(PublishConflict) as ctx:
            self.publish(staging, manifest)
        message = str(ctx.exception)
        self.assertIn("com/wxcount/sdk/1.0.0", message)
        self.assertIn("manifests/wxcount-java/v1.0.0.json", message)
        self.assertEqual(self.remote_master_sha(), sha_after_first)

    def test_partial_target_directory_raises_conflict(self) -> None:
        self.rival_push("com/wxcount/sdk/1.0.0/stray.txt", "leftover\n")
        staging, manifest = self.build_staging(RELEASE_TAG, b"<project/>\n")
        with self.assertRaises(PublishConflict) as ctx:
            self.publish(staging, manifest)
        self.assertIn("com/wxcount/sdk/1.0.0", str(ctx.exception))

    def test_competing_same_gav_push_conflicts_on_retry(self) -> None:
        """第一次 push 前竞争者推了同 GAV：重试在最新树上重查冲突，抛 PublishConflict
        而不是把竞争版本合并补写。"""
        staging, manifest = self.build_staging(RELEASE_TAG, b"<project/>\n")

        def competitor() -> None:
            self.rival_push("com/wxcount/sdk/1.0.0/competing.txt", "rival\n")

        with self.record_pushes(before_push=competitor), self.assertRaises(PublishConflict) as ctx:
            self.publish(staging, manifest)
        self.assertIn("com/wxcount/sdk/1.0.0", str(ctx.exception))


class PublishPushRetryTests(PublishPagesTestBase):
    """non-fast-forward 重试：最新树上重做全流程、耗尽抛错、永不 force。"""

    def test_push_retry_succeeds_on_fresh_remote_tree(self) -> None:
        staging, manifest = self.build_staging(RELEASE_TAG, b"<project/>\n")

        def competitor() -> None:
            if len(self.push_calls) == 1:
                self.rival_push("notes/rival.txt", "rival note\n")

        with self.record_pushes(before_push=competitor):
            result = self.publish(staging, manifest)

        self.assertEqual(len(self.push_calls), 2)
        self.assertEqual(result, self.remote_master_sha())
        tracked = self.tracked_files()
        self.assertIn("notes/rival.txt", tracked)
        self.assertIn("com/wxcount/sdk/1.0.0/sdk-1.0.0.pom", tracked)
        self.assertIn("manifests/wxcount-java/v1.0.0.json", tracked)
        self.assertIn("README.md", tracked)
        self.assert_never_force_pushed()

    def test_push_retry_gives_up_after_max_retries(self) -> None:
        staging, manifest = self.build_staging(RELEASE_TAG, b"<project/>\n")

        def competitor() -> None:
            self.rival_push(f"notes/rival-{len(self.push_calls)}.txt", "rival\n")

        with self.record_pushes(before_push=competitor), self.assertRaises(RuntimeError) as ctx:
            self.publish(staging, manifest)
        message = str(ctx.exception)
        self.assertIn("non-fast-forward", message)
        self.assertIn("gave up", message)
        # 首次 push + 最多 max_retries（缺省 3）次重试 = 4 次 push 尝试。
        self.assertEqual(len(self.push_calls), 4)
        self.assert_never_force_pushed()

    def test_max_retries_parameter_scales_attempts(self) -> None:
        staging, manifest = self.build_staging(RELEASE_TAG, b"<project/>\n")

        def competitor() -> None:
            self.rival_push(f"notes/rival-{len(self.push_calls)}.txt", "rival\n")

        with self.record_pushes(before_push=competitor), self.assertRaises(RuntimeError):
            self.publish(staging, manifest, max_retries=1)
        self.assertEqual(len(self.push_calls), 2)

    def test_zero_max_retries_means_single_push_attempt(self) -> None:
        staging, manifest = self.build_staging(RELEASE_TAG, b"<project/>\n")

        def competitor() -> None:
            if len(self.push_calls) == 1:
                self.rival_push("notes/rival.txt", "rival\n")

        with self.record_pushes(before_push=competitor), self.assertRaises(RuntimeError) as ctx:
            self.publish(staging, manifest, max_retries=0)
        self.assertEqual(len(self.push_calls), 1)
        self.assertIn("gave up after 0 retries", str(ctx.exception))

    def test_non_remote_ahead_push_failure_is_not_retried(self) -> None:
        """凭证类致命失败（输出无「远端领先」标记）不进重试循环：恰好 1 次 push，
        错误保留 git 的 stdout/stderr 原文。"""
        staging, manifest = self.build_staging(RELEASE_TAG, b"<project/>\n")
        real_run_git = maven_publish._run_git

        def fatal_push(cwd: Path, *args: str, **kwargs: object):
            if args and args[0] == "push":
                self.push_calls.append(args)
                return subprocess.CompletedProcess(
                    args,
                    returncode=128,
                    stdout="",
                    stderr="fatal: Authentication failed for 'https://example.invalid/maven.git'\n",
                )
            return real_run_git(cwd, *args, **kwargs)  # type: ignore[arg-type]

        with patch(
            "tools.maven_publish._run_git", side_effect=fatal_push
        ), self.assertRaisesRegex(RuntimeError, "Authentication failed") as ctx:
            self.publish(staging, manifest)
        self.assertEqual(len(self.push_calls), 1)
        message = str(ctx.exception)
        self.assertIn("stdout:", message)
        self.assertIn("stderr:", message)


class PublishStagingConsistencyTests(PublishPagesTestBase):
    """staging 文件集合与 manifest entries 的双向差集校验（复制进构件仓前核对）。"""

    def test_unregistered_staging_files_fail_with_all_paths_listed(self) -> None:
        staging, manifest = self.build_staging(RELEASE_TAG, b"<project/>\n")
        evil_dir = staging / "com/wxcount/evil/1.0.0"
        evil_dir.mkdir(parents=True)
        (evil_dir / "evil-1.0.0.pom").write_bytes(b"evil")
        (staging / "STRAY.txt").write_bytes(b"stray")
        sha_before = self.remote_master_sha()
        with self.assertRaises(ValueError) as ctx:
            self.publish(staging, manifest)
        message = str(ctx.exception)
        self.assertIn("staging files not registered in the manifest", message)
        # 多个多余文件一次列全。
        self.assertIn("com/wxcount/evil/1.0.0/evil-1.0.0.pom", message)
        self.assertIn("STRAY.txt", message)
        self.assertEqual(self.remote_master_sha(), sha_before)

    def test_unregistered_staging_files_do_not_dirty_worktree(self) -> None:
        """staging 含未登记文件时先校验后复制：报错后构件仓 worktree 必须保持干净。"""
        staging, manifest = self.build_staging(RELEASE_TAG, b"<project/>\n")
        evil_dir = staging / "com/wxcount/evil/1.0.0"
        evil_dir.mkdir(parents=True)
        (evil_dir / "evil-1.0.0.pom").write_bytes(b"evil")
        (staging / "STRAY.txt").write_bytes(b"stray")
        with self.assertRaises(ValueError):
            self.publish(staging, manifest)
        self.assertEqual(_git(self.work, "status", "--porcelain").stdout.strip(), "")
        self.assertFalse((self.work / "STRAY.txt").exists())
        self.assertFalse((self.work / "com/wxcount/evil").exists())

    def test_manifest_entry_missing_from_staging_fails(self) -> None:
        staging, manifest = self.build_staging(RELEASE_TAG, b"<project/>\n")
        (staging / "com/wxcount/sdk/1.0.0/sdk-1.0.0.pom.asc").unlink()
        with self.assertRaises(ValueError) as ctx:
            self.publish(staging, manifest)
        message = str(ctx.exception)
        self.assertIn("manifest entries missing from staging", message)
        self.assertIn("com/wxcount/sdk/1.0.0/sdk-1.0.0.pom.asc", message)


class PublishInputValidationTests(PublishPagesTestBase):
    """入口校验：worktree/分支/干净度、manifest 一致性、输入存在性、git 失败透出。"""

    def test_rejects_non_worktree_repositories(self) -> None:
        staging, manifest = self.build_staging(RELEASE_TAG, b"<project/>\n")
        plain = self.base / "plain"
        plain.mkdir()
        cases = (
            ("plain directory", plain, "not a git repository"),
            ("bare repository", self.remote, "work tree"),
        )
        for label, repo_path, expected in cases:
            with self.subTest(label=label):
                with self.assertRaisesRegex(RuntimeError, expected):
                    self.publish(staging, manifest, repo=repo_path)

    def test_rejects_wrong_branch(self) -> None:
        _git(self.work, "checkout", "-q", "-b", "other")
        staging, manifest = self.build_staging(RELEASE_TAG, b"<project/>\n")
        with self.assertRaisesRegex(RuntimeError, "current branch is 'other'"):
            self.publish(staging, manifest)

    def test_rejects_dirty_worktree(self) -> None:
        (self.work / "README.md").write_text("dirty\n", encoding="utf-8")
        staging, manifest = self.build_staging(RELEASE_TAG, b"<project/>\n")
        with self.assertRaisesRegex(RuntimeError, "not clean"):
            self.publish(staging, manifest)

    def test_manifest_argument_mismatch_fails_before_git_actions(self) -> None:
        staging, manifest = self.build_staging(RELEASE_TAG, b"<project/>\n")
        sha_before = self.remote_master_sha()
        with self.assertRaisesRegex(ValueError, "product"):
            self.publish(staging, manifest, product="kailash")
        with self.assertRaisesRegex(ValueError, "release_tag"):
            self.publish(staging, manifest, release_tag="v2.0.0")
        self.assertEqual(self.remote_master_sha(), sha_before)

    def test_option_like_remote_and_branch_are_rejected(self) -> None:
        """``-`` 开头的 remote/branch 在任何 git 动作之前拒绝（防拼接成 git 选项，
        钉死「实现永不主动发出 force 形态参数」的前提）。"""
        staging, manifest = self.build_staging(RELEASE_TAG, b"<project/>\n")
        sha_before = self.remote_master_sha()
        for label, override in (
            ("remote", {"remote": "--force"}),
            ("branch", {"branch": "-c"}),
        ):
            with self.subTest(label=label):
                with self.assertRaisesRegex(
                    ValueError, "must not look like command line options"
                ):
                    self.publish(staging, manifest, **override)
        self.assertEqual(self.remote_master_sha(), sha_before)

    def test_run_git_pins_lc_all_c(self) -> None:
        """git 子进程环境钉 LC_ALL=C：拒绝/错误输出强制英文，push 拒绝标记的
        字符串匹配不随 runner locale 漂移；其余环境变量原样继承。"""
        with patch(
            "tools.maven_publish.subprocess.run", wraps=subprocess.run
        ) as mock_run:
            result = maven_publish._run_git(self.work, "status", "--porcelain")
        self.assertEqual(result.returncode, 0)
        env = mock_run.call_args.kwargs["env"]
        self.assertEqual(env["LC_ALL"], "C")
        self.assertEqual(env["PATH"], os.environ.get("PATH"))

    def test_missing_inputs_fail(self) -> None:
        staging, manifest = self.build_staging(RELEASE_TAG, b"<project/>\n")
        with self.assertRaises(NotADirectoryError):
            self.publish(self.base / "missing-staging", manifest)
        with self.assertRaises(FileNotFoundError):
            self.publish(staging, self.base / "missing-manifest.json")

    def test_git_failure_preserves_output(self) -> None:
        staging, manifest = self.build_staging(RELEASE_TAG, b"<project/>\n")
        with self.assertRaisesRegex(RuntimeError, "does not appear to be a git repository"):
            self.publish(staging, manifest, remote="no-such-remote")


class PublishVerificationTests(PublishPagesTestBase):
    """push 前后校验：checksum 失败不推送、远端 SHA 失联报错。"""

    def test_corrupt_sidecar_fails_without_pushing(self) -> None:
        staging, manifest = self.build_staging(
            RELEASE_TAG, b"<project/>\n", checksums={"md5": "0" * 32}
        )
        sha_before = self.remote_master_sha()
        with self.assertRaises(ValueError) as ctx:
            self.publish(staging, manifest)
        message = str(ctx.exception)
        self.assertIn("checksum verification failed", message)
        self.assertIn("sdk-1.0.0.pom.md5", message)
        self.assertIn("declares", message)
        self.assertEqual(self.remote_master_sha(), sha_before)

    def test_checksum_sidecar_trailing_newline_fails_sha256_check(self) -> None:
        """Finding 1 回归：checksum 文件尾部多一个换行，声明摘要语义仍通过，
        但文件自身 SHA-256 与 manifest 不符，必须在 commit/push 前拦截。"""
        pom_bytes = b"<project/>\n"
        valid_md5 = hashlib.md5(pom_bytes).hexdigest()
        staging, manifest_path = self.build_staging(
            RELEASE_TAG, pom_bytes, checksums={"md5": valid_md5}
        )
        # 在 manifest 落盘后给 .md5 追加换行：声明 MD5 仍有效，但自身 SHA-256 已变。
        md5_file = staging / "com/wxcount/sdk/1.0.0/sdk-1.0.0.pom.md5"
        md5_file.write_text(valid_md5 + "\n", encoding="ascii")

        # 直接核对 _verify_release_checksums 本身也会拦截，而不只靠 rebuild_metadata 间接兜住。
        loaded_manifest = maven_publish.load_manifest(manifest_path)
        with self.assertRaises(ValueError) as direct_ctx:
            maven_publish._verify_release_checksums(staging, loaded_manifest, [])
        self.assertIn("sdk-1.0.0.pom.md5", str(direct_ctx.exception))
        self.assertIn("sha256 mismatch", str(direct_ctx.exception))

        sha_before = self.remote_master_sha()
        with self.assertRaises(ValueError) as ctx:
            self.publish(staging, manifest_path)
        self.assertIn("sdk-1.0.0.pom.md5", str(ctx.exception))
        self.assertIn("sha256 mismatch", str(ctx.exception))
        self.assertEqual(self.remote_master_sha(), sha_before)

    def test_publish_fails_when_current_release_excluded_from_metadata(self) -> None:
        """Finding 1 + Finding 5 回归：本次 manifest 仅登记 .jar 无 .pom/.asc，
        rebuild_metadata 剔除该版本后 publish_pages 必须 ValueError 终止而非继续推送。"""
        version = RELEASE_TAG[1:]
        staging_root = self.base / f"staging-jar-only-{RELEASE_TAG}"
        repo_dir = staging_root / "repo"
        jar_relative = f"com/wxcount/sdk/{version}/sdk-{version}.jar"
        jar_path = repo_dir / jar_relative
        jar_path.parent.mkdir(parents=True)
        jar_bytes = b"PK\x03\x04fake-jar"
        jar_path.write_bytes(jar_bytes)
        manifest = ReleaseManifest(
            schema_version=1,
            product=PRODUCT,
            source_repo=SOURCE_REPO,
            release_tag=RELEASE_TAG,
            release_sha=RELEASE_SHA,
            central_plugin_version=CENTRAL_PLUGIN_VERSION,
            entries=(
                BundleEntry(
                    path=jar_relative, sha256=hashlib.sha256(jar_bytes).hexdigest()
                ),
            ),
        )
        manifest_path = staging_root / "release-manifest.json"
        save_manifest(manifest_path, manifest.to_dict())

        sha_before = self.remote_master_sha()
        with self.assertRaises(ValueError) as ctx:
            self.publish(repo_dir, manifest_path)
        message = str(ctx.exception)
        self.assertIn("maven-metadata.xml", message)
        self.assertIn(version, message)
        self.assertEqual(self.remote_master_sha(), sha_before)

    def test_remote_sha_mismatch_after_push_raises(self) -> None:
        staging, manifest = self.build_staging(RELEASE_TAG, b"<project/>\n")
        real_run_git = maven_publish._run_git

        def fake_push(cwd: Path, *args: str, **kwargs: object):
            if args and args[0] == "push":
                # 假装推送成功（rc=0），远端实际没有收到提交。
                return subprocess.CompletedProcess(args, returncode=0, stdout="", stderr="")
            return real_run_git(cwd, *args, **kwargs)  # type: ignore[arg-type]

        with patch("tools.maven_publish._run_git", side_effect=fake_push), self.assertRaisesRegex(
            RuntimeError, "does not match the pushed commit"
        ):
            self.publish(staging, manifest)


class PublishPagesCliTests(unittest.TestCase):
    """publish-pages 子命令的接线与退出码（参数面以 tools/README.md 为契约）。"""

    def test_publish_pages_routes_to_publish_pages_function(self) -> None:
        with patch(
            "tools.maven_publish.publish_pages", return_value="f" * 40
        ) as mock_publish, contextlib.redirect_stdout(io.StringIO()) as stdout:
            exit_code = main(
                [
                    "publish-pages",
                    "--repo",
                    "repo",
                    "--staging",
                    "staging/repo",
                    "--manifest",
                    "staging/release-manifest.json",
                    "--product",
                    PRODUCT,
                    "--release-tag",
                    RELEASE_TAG,
                ]
            )
        self.assertEqual(exit_code, 0)
        self.assertIn(f"published {PRODUCT} {RELEASE_TAG} at {'f' * 40}", stdout.getvalue())
        self.assertEqual(
            mock_publish.call_args.kwargs,
            {
                "repo": Path("repo"),
                "staging": Path("staging/repo"),
                "manifest_path": Path("staging/release-manifest.json"),
                "product": PRODUCT,
                "release_tag": RELEASE_TAG,
                "remote": "origin",
                "branch": "master",
                "max_retries": 3,
            },
        )

    def test_publish_pages_accepts_optional_flags(self) -> None:
        with patch(
            "tools.maven_publish.publish_pages", return_value="0" * 40
        ) as mock_publish, contextlib.redirect_stdout(io.StringIO()):
            exit_code = main(
                [
                    "publish-pages",
                    "--repo",
                    "repo",
                    "--staging",
                    "staging/repo",
                    "--manifest",
                    "staging/release-manifest.json",
                    "--product",
                    PRODUCT,
                    "--release-tag",
                    RELEASE_TAG,
                    "--remote",
                    "pages",
                    "--branch",
                    "gh-pages",
                    "--max-retries",
                    "5",
                ]
            )
        self.assertEqual(exit_code, 0)
        self.assertEqual(mock_publish.call_args.kwargs["remote"], "pages")
        self.assertEqual(mock_publish.call_args.kwargs["branch"], "gh-pages")
        self.assertEqual(mock_publish.call_args.kwargs["max_retries"], 5)

    def test_publish_pages_conflict_is_exit_code_1(self) -> None:
        with patch(
            "tools.maven_publish.publish_pages",
            side_effect=PublishConflict("immutable publish conflict: com/wxcount/sdk/1.0.0"),
        ), contextlib.redirect_stderr(io.StringIO()) as stderr:
            exit_code = main(
                [
                    "publish-pages",
                    "--repo",
                    "repo",
                    "--staging",
                    "staging/repo",
                    "--manifest",
                    "staging/release-manifest.json",
                    "--product",
                    PRODUCT,
                    "--release-tag",
                    RELEASE_TAG,
                ]
            )
        self.assertEqual(exit_code, 1)
        self.assertIn("immutable publish conflict", stderr.getvalue())

    def test_publish_pages_usage_errors(self) -> None:
        missing_manifest = [
            "publish-pages",
            "--repo",
            "repo",
            "--staging",
            "staging/repo",
            "--product",
            PRODUCT,
            "--release-tag",
            RELEASE_TAG,
        ]
        unknown_product = [
            "publish-pages",
            "--repo",
            "repo",
            "--staging",
            "staging/repo",
            "--manifest",
            "staging/release-manifest.json",
            "--product",
            "unknown-product",
            "--release-tag",
            RELEASE_TAG,
        ]
        cases = (
            ("missing --manifest", missing_manifest),
            ("unknown product", unknown_product),
        )
        for label, args in cases:
            with self.subTest(label=label), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as ctx:
                    main(args)
                self.assertEqual(ctx.exception.code, 2)


if __name__ == "__main__":
    unittest.main()

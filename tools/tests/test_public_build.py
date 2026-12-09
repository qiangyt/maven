"""公开构建 settings、上游坐标预检与发布顺序图（Task 3A）的测试。

覆盖六层：

- **write_public_settings**：内容契约（只含 Pages/Central 两个仓库、无 ``<servers>``、
  无内网痕迹）与 XML 可解析；
- **assert_upstream_versions_available**：缺失坐标一次性全列、齐全通过；
- **assert_acyclic_release_graph**：自环/两元环/长环 fail-fast 且输出环路径，
  DAG 与图中未列出的汇点通过；
- **parse_internal_dependencies**：真实形态 POM——根/模块属性继承、
  dependencyManagement 补版、本仓 reactor 自有模块跳过（``${project.version}``）、
  scope 过滤（compile/runtime 纳入，test/provided/system 排除）、未知属性与同坐标
  双钉版冲突 fail-fast；
- **check_upstreams / check_release_order**：假 opener 注入的探测语义（Pages/Central
  双 404 一次列全缺失、单边可用通过、401/5xx/超时直接失败）；真实 git 仓 + tag
  fixture 验证 ``git show`` 读取 POM 建图——产品图边只在「钉版 == 本次 wave 的
  tag 版本」时建立，钉旧版本/外部坐标（Camellia 等）只做公开可用性探测；
- **CLI**：三个新子命令的路由、成功输出、运行失败退出码 1、用法错误退出码 2。

网络纪律：所有探测测试经 opener 注入假响应，本套件不发起任何真实网络请求；
git fixture 只在临时目录内 ``git init``/``commit``/``tag``，不触碰任何真实仓。
"""

import contextlib
import io
import subprocess
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path, PurePosixPath
from unittest.mock import patch

from tools.maven_publish import (
    assert_acyclic_release_graph,
    assert_upstream_versions_available,
    check_release_order,
    check_upstreams,
    main,
    parse_internal_dependencies,
    write_public_settings,
)

PAGES_BASE_URL = "https://pages.example/maven"
CENTRAL_BASE_URL = "https://central.example/maven2"

_ROOT_POM_TEMPLATE = """<project>
  <groupId>com.wxcount</groupId>
  <artifactId>{artifact_id}</artifactId>
  <version>{version}</version>
  <packaging>pom</packaging>
  <properties>{properties}</properties>
  <modules>{modules}</modules>
  <dependencyManagement><dependencies>{managed}</dependencies></dependencyManagement>
</project>
"""

_MODULE_POM_TEMPLATE = """<project>
  <parent>
    <groupId>com.wxcount</groupId>
    <artifactId>{parent_artifact_id}</artifactId>
    <version>{parent_version}</version>
  </parent>
  <artifactId>{artifact_id}</artifactId>
  <properties>{properties}</properties>
  <dependencies>{dependencies}</dependencies>
</project>
"""

_DEPENDENCY_TEMPLATE = (
    "<dependency><groupId>{group_id}</groupId><artifactId>{artifact_id}</artifactId>"
    "<version>{version}</version>{scope}</dependency>"
)


def _dependency(
    artifact_id: str,
    version: str = "1.0.0",
    group_id: str = "com.wxcount",
    scope: str = "",
) -> str:
    scope_element = f"<scope>{scope}</scope>" if scope else ""
    return _DEPENDENCY_TEMPLATE.format(
        group_id=group_id, artifact_id=artifact_id, version=version, scope=scope_element
    )


def _write_pom(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class _FakeResponse:
    """假 opener 返回的 200 响应（支持 with 协议，body 可忽略）。"""

    def read(self) -> bytes:
        return b"<project/>"

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *exc_info: object) -> bool:
        return False


class _FakeOpener:
    """按 base URL 前缀脚本化探测结果的假 opener，并记录全部被请求的 URL。

    routes：{base_url 前缀: 200 | 404 | 401 | 500 | "timeout"}；未命中任何前缀
    即测试写错预期，直接 AssertionError 炸出（不静默当 404）。
    """

    def __init__(self, routes: dict[str, object]) -> None:
        self._routes = routes
        self.requested: list[str] = []

    def open(self, request: urllib.request.Request, timeout: float | None = None) -> _FakeResponse:
        url = request.full_url
        self.requested.append(url)
        for prefix, action in self._routes.items():
            if url.startswith(prefix):
                if action == 200:
                    return _FakeResponse()
                if action == "timeout":
                    raise TimeoutError(f"timed out: {url}")
                raise urllib.error.HTTPError(
                    url, int(action), "scripted error", None, io.BytesIO(b"body")
                )
        raise AssertionError(f"unexpected probe URL: {url}")


def _always_404_opener() -> _FakeOpener:
    return _FakeOpener({PAGES_BASE_URL: 404, CENTRAL_BASE_URL: 404})


class WritePublicSettingsTests(unittest.TestCase):
    """write_public_settings 的内容契约：只含公开仓库、零内网痕迹。"""

    def test_settings_only_contains_public_repositories(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.xml"
            write_public_settings(path)
            text = path.read_text()
            self.assertIn("https://qiangyt.github.io/maven/", text)
            self.assertIn("https://repo.maven.apache.org/maven2", text)
            self.assertNotIn("gitea2", text)
            self.assertNotIn("<servers>", text)

    def test_settings_is_well_formed_xml_with_active_profile(self) -> None:
        import xml.etree.ElementTree as ET

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.xml"
            write_public_settings(path)
            root = ET.fromstring(path.read_text())
        # settings.xml 带 SETTINGS 1.0.0 namespace（default ns 会染到全部子元素），
        # 用 {*} 通配 namespace 按本地名取元素。
        self.assertEqual(root.tag.split("}", 1)[-1], "settings")
        profile_ids = [
            element.text
            for element in root.findall("{*}profiles/{*}profile/{*}id")
        ]
        self.assertEqual(profile_ids, ["public-repos"])
        repository_ids = [
            element.text
            for element in root.findall(
                "{*}profiles/{*}profile/{*}repositories/{*}repository/{*}id"
            )
        ]
        self.assertEqual(repository_ids, ["wxcount-maven", "central"])
        active = [
            element.text for element in root.findall("{*}activeProfiles/{*}activeProfile")
        ]
        self.assertEqual(active, ["public-repos"])

    def test_settings_overwrites_existing_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.xml"
            path.write_text("<stale/>", encoding="utf-8")
            write_public_settings(path)
            self.assertIn("public-repos", path.read_text())


class AssertUpstreamVersionsAvailableTests(unittest.TestCase):
    """缺失坐标一次性全列、齐全通过的契约。"""

    def test_missing_upstream_fails_with_coordinate(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "com.wxcount:kailash-sdk:0.11.0"):
            assert_upstream_versions_available(
                {"com.wxcount:kailash-sdk": "0.11.0"},
                {"com.wxcount:kailash-sdk:0.10.0"},
            )

    def test_all_missing_coordinates_listed_at_once(self) -> None:
        pins = {
            "com.wxcount:kailash-sdk": "0.11.0",
            "com.wxcount:kailash-client-java": "0.11.0",
        }
        with self.assertRaises(RuntimeError) as ctx:
            assert_upstream_versions_available(pins, set())
        message = str(ctx.exception)
        self.assertIn("com.wxcount:kailash-sdk:0.11.0", message)
        self.assertIn("com.wxcount:kailash-client-java:0.11.0", message)

    def test_all_pins_available_passes(self) -> None:
        assert_upstream_versions_available(
            {"com.wxcount:kailash-sdk": "0.10.0"},
            {"com.wxcount:kailash-sdk:0.10.0", "irrelevant"},
        )


class AssertAcyclicReleaseGraphTests(unittest.TestCase):
    """环检测：环路径进错误信息，DAG 与未列出的汇点通过。"""

    def test_cycle_fails(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "wxcount-java.*kailash"):
            assert_acyclic_release_graph(
                {"wxcount-java": {"kailash"}, "kailash": {"wxcount-java"}}
            )

    def test_self_cycle_fails(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "a -> a"):
            assert_acyclic_release_graph({"a": {"a"}})

    def test_long_cycle_reports_full_path(self) -> None:
        graph = {"a": {"b"}, "b": {"c"}, "c": {"a"}}
        with self.assertRaises(RuntimeError) as ctx:
            assert_acyclic_release_graph(graph)
        message = str(ctx.exception)
        for node in ("a", "b", "c"):
            self.assertIn(node, message)
        self.assertIn("->", message)

    def test_dag_passes(self) -> None:
        assert_acyclic_release_graph(
            {
                "wxcount-java": set(),
                "kailash": {"wxcount-java"},
                "wxcount-iam": {"kailash", "wxcount-java"},
            }
        )

    def test_sink_node_not_listed_as_key_passes(self) -> None:
        # 依赖指向的节点可以不在 graph 键里（无出边的汇点）。
        assert_acyclic_release_graph({"a": {"b"}})

    def test_empty_graph_passes(self) -> None:
        assert_acyclic_release_graph({})


class ParseInternalDependenciesTests(unittest.TestCase):
    """真实形态 POM 的内部依赖收集：属性继承、补版、scope 过滤、fail-fast。"""

    def test_check_upstreams_reads_real_pom_shape(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "pom.xml").write_text(
                '<project xmlns="http://maven.apache.org/POM/4.0.0">'
                '<properties><kailash.version>0.9.11</kailash.version></properties>'
                '<dependencies><dependency><groupId>com.wxcount</groupId>'
                '<artifactId>kailash-sdk</artifactId><version>${kailash.version}</version>'
                '</dependency></dependencies></project>'
            )
            # 真实形态 POM：属性版本必须解析为坐标。
            self.assertEqual(
                parse_internal_dependencies(root),
                {"com.wxcount:kailash-sdk": "0.9.11"},
            )

    def test_module_pom_resolves_root_property(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_pom(
                root / "pom.xml",
                _ROOT_POM_TEMPLATE.format(
                    artifact_id="wxcount-parent",
                    version="0.5.0",
                    properties="<kailash.version>0.9.11</kailash.version>",
                    modules="<module>lib</module>",
                    managed="",
                ),
            )
            _write_pom(
                root / "lib" / "pom.xml",
                _MODULE_POM_TEMPLATE.format(
                    parent_artifact_id="wxcount-parent",
                    parent_version="0.5.0",
                    artifact_id="wxcount-common",
                    properties="",
                    dependencies=_dependency("kailash-sdk", "${kailash.version}"),
                ),
            )
            self.assertEqual(
                parse_internal_dependencies(root),
                {"com.wxcount:kailash-sdk": "0.9.11"},
            )

    def test_versionless_dependency_uses_dependency_management(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 根 POM 自身声明无版本依赖：由 dependencyManagement 补版。
            _write_pom(
                root / "pom.xml",
                _ROOT_POM_TEMPLATE.format(
                    artifact_id="wxcount-parent",
                    version="0.5.0",
                    properties="<kailash.version>0.9.11</kailash.version>",
                    modules="",
                    managed=_DEPENDENCY_TEMPLATE.format(
                        group_id="com.wxcount",
                        artifact_id="kailash-client-java",
                        version="${kailash.version}",
                        scope="",
                    ),
                ),
            )
            _append_root_dependencies(
                root / "pom.xml", _dependency("kailash-client-java", "")
            )
            self.assertEqual(
                parse_internal_dependencies(root),
                {"com.wxcount:kailash-client-java": "0.9.11"},
            )

    def test_scopes_compile_runtime_collected_test_provided_system_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dependencies = (
                _dependency("dep-compile", "1.0.0")
                + _dependency("dep-runtime", "2.0.0", scope="runtime")
                + _dependency("dep-test", "3.0.0", scope="test")
                + _dependency("dep-provided", "4.0.0", scope="provided")
                + _dependency("dep-system", "5.0.0", scope="system")
            )
            _write_pom(
                root / "pom.xml",
                _ROOT_POM_TEMPLATE.format(
                    artifact_id="app-root",
                    version="1.0.0",
                    properties="",
                    modules="",
                    managed="",
                ),
            )
            _append_root_dependencies(root / "pom.xml", dependencies)
            self.assertEqual(
                parse_internal_dependencies(root),
                {
                    "com.wxcount:dep-compile": "1.0.0",
                    "com.wxcount:dep-runtime": "2.0.0",
                },
            )

    def test_non_internal_group_id_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_pom(
                root / "pom.xml",
                _ROOT_POM_TEMPLATE.format(
                    artifact_id="app-root",
                    version="1.0.0",
                    properties="",
                    modules="",
                    managed="",
                ),
            )
            _append_root_dependencies(
                root / "pom.xml",
                _dependency("other", "9.9.9", group_id="com.example"),
                _dependency("kailash-sdk", "0.9.11"),
            )
            self.assertEqual(
                parse_internal_dependencies(root),
                {"com.wxcount:kailash-sdk": "0.9.11"},
            )

    def test_reactor_own_modules_skipped(self) -> None:
        """本仓 reactor 自有模块不是上游：${project.version} 依赖跳过、不收集。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_pom(
                root / "pom.xml",
                _ROOT_POM_TEMPLATE.format(
                    artifact_id="app-root",
                    version="1.0.0",
                    properties="<kailash.version>0.9.11</kailash.version>",
                    modules="<module>lib</module><module>consumer</module>",
                    managed="",
                ),
            )
            _write_pom(
                root / "lib" / "pom.xml",
                _MODULE_POM_TEMPLATE.format(
                    parent_artifact_id="app-root",
                    parent_version="1.0.0",
                    artifact_id="lib",
                    properties="",
                    dependencies="",
                ),
            )
            _write_pom(
                root / "consumer" / "pom.xml",
                _MODULE_POM_TEMPLATE.format(
                    parent_artifact_id="app-root",
                    parent_version="1.0.0",
                    artifact_id="consumer",
                    properties="",
                    dependencies=(
                        # 同 reactor 模块（无版本可解析的 ${project.version}）：必须被跳过
                        # 而不是因 ${revision} 链无法解析而炸掉。
                        _dependency("lib", "${project.version}")
                        + _dependency("kailash-sdk", "${kailash.version}")
                    ),
                ),
            )
            self.assertEqual(
                parse_internal_dependencies(root),
                {"com.wxcount:kailash-sdk": "0.9.11"},
            )

    def test_unresolvable_property_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_pom(
                root / "pom.xml",
                _ROOT_POM_TEMPLATE.format(
                    artifact_id="app-root",
                    version="1.0.0",
                    properties="",
                    modules="",
                    managed="",
                ),
            )
            _append_root_dependencies(
                root / "pom.xml", _dependency("kailash-sdk", "${nope.version}")
            )
            with self.assertRaisesRegex(ValueError, "nope.version"):
                parse_internal_dependencies(root)

    def test_versionless_unmanaged_dependency_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_pom(
                root / "pom.xml",
                _ROOT_POM_TEMPLATE.format(
                    artifact_id="app-root",
                    version="1.0.0",
                    properties="",
                    modules="",
                    managed="",
                ),
            )
            _append_root_dependencies(root / "pom.xml", _dependency("kailash-sdk", ""))
            with self.assertRaisesRegex(ValueError, "kailash-sdk"):
                parse_internal_dependencies(root)

    def test_conflicting_pins_for_same_coordinate_fail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_pom(
                root / "pom.xml",
                _ROOT_POM_TEMPLATE.format(
                    artifact_id="app-root",
                    version="1.0.0",
                    properties="",
                    modules="<module>a</module><module>b</module>",
                    managed="",
                ),
            )
            for module, version in (("a", "0.9.11"), ("b", "0.9.12")):
                _write_pom(
                    root / module / "pom.xml",
                    _MODULE_POM_TEMPLATE.format(
                        parent_artifact_id="app-root",
                        parent_version="1.0.0",
                        artifact_id=module,
                        properties="",
                        dependencies=_dependency("kailash-sdk", version),
                    ),
                )
            with self.assertRaisesRegex(ValueError, "0.9.11.*0.9.12"):
                parse_internal_dependencies(root)

    def test_missing_root_pom_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(FileNotFoundError):
                parse_internal_dependencies(Path(tmp))

    def test_self_referential_module_path_fails(self) -> None:
        """``<module>.</module>`` 自指路径：PurePosixPath 归一化后与根目录重合，
        被已访问目录去重拦下（否则无限递归）。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_pom(
                root / "pom.xml",
                _ROOT_POM_TEMPLATE.format(
                    artifact_id="app-root",
                    version="1.0.0",
                    properties="",
                    modules="<module>.</module>",
                    managed="",
                ),
            )
            with self.assertRaisesRegex(ValueError, "duplicate module directory"):
                parse_internal_dependencies(root)


def _append_root_dependencies(pom_path: Path, *dependency_texts: str) -> None:
    """往已写好的根 POM 里补一个 <dependencies> 块（fixture 辅助，避免模板膨胀）。"""
    text = pom_path.read_text()
    block = "<dependencies>" + "".join(dependency_texts) + "</dependencies>"
    pom_path.write_text(text.replace("</project>", block + "</project>"))


class CheckUpstreamsTests(unittest.TestCase):
    """check_upstreams 的探测语义（假 opener，不联网）。"""

    def _repo_with_upstream_pin(self, root: Path) -> None:
        _write_pom(
            root / "pom.xml",
            _ROOT_POM_TEMPLATE.format(
                artifact_id="wxcount-parent",
                version="0.5.0",
                properties="<kailash.version>0.9.11</kailash.version>",
                modules="",
                managed="",
            ),
        )
        _append_root_dependencies(
            root / "pom.xml",
            _dependency("kailash-sdk", "${kailash.version}"),
            _dependency("kailash-client-java", "${kailash.version}"),
        )

    def test_missing_on_both_repos_lists_all_coordinates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._repo_with_upstream_pin(root)
            opener = _always_404_opener()
            with self.assertRaises(RuntimeError) as ctx:
                check_upstreams(
                    root,
                    PAGES_BASE_URL,
                    opener=opener,
                    central_base_url=CENTRAL_BASE_URL,
                )
            message = str(ctx.exception)
            self.assertIn("com.wxcount:kailash-sdk:0.9.11", message)
            self.assertIn("com.wxcount:kailash-client-java:0.9.11", message)
        # 每个 coordinate 探测 Pages 与 Central 两边：2 个坐标 = 4 次请求。
        self.assertEqual(len(opener.requested), 4)

    def test_available_on_pages_only_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._repo_with_upstream_pin(root)
            opener = _FakeOpener({PAGES_BASE_URL: 200, CENTRAL_BASE_URL: 404})
            check_upstreams(
                root,
                PAGES_BASE_URL,
                opener=opener,
                central_base_url=CENTRAL_BASE_URL,
            )
        self.assertEqual(len(opener.requested), 4)

    def test_available_on_central_only_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._repo_with_upstream_pin(root)
            opener = _FakeOpener({PAGES_BASE_URL: 404, CENTRAL_BASE_URL: 200})
            check_upstreams(
                root,
                PAGES_BASE_URL,
                opener=opener,
                central_base_url=CENTRAL_BASE_URL,
            )

    def test_probe_urls_follow_maven_repository_layout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._repo_with_upstream_pin(root)
            opener = _FakeOpener({PAGES_BASE_URL: 200, CENTRAL_BASE_URL: 404})
            check_upstreams(
                root,
                PAGES_BASE_URL,
                opener=opener,
                central_base_url=CENTRAL_BASE_URL,
            )
        self.assertIn(
            f"{PAGES_BASE_URL}/com/wxcount/kailash-sdk/0.9.11/kailash-sdk-0.9.11.pom",
            opener.requested,
        )
        self.assertIn(
            f"{CENTRAL_BASE_URL}/com/wxcount/kailash-sdk/0.9.11/kailash-sdk-0.9.11.pom",
            opener.requested,
        )

    def test_reactor_own_modules_are_not_probed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_pom(
                root / "pom.xml",
                _ROOT_POM_TEMPLATE.format(
                    artifact_id="app-root",
                    version="1.0.0",
                    properties="<kailash.version>0.9.11</kailash.version>",
                    modules="<module>lib</module><module>consumer</module>",
                    managed="",
                ),
            )
            _write_pom(
                root / "lib" / "pom.xml",
                _MODULE_POM_TEMPLATE.format(
                    parent_artifact_id="app-root",
                    parent_version="1.0.0",
                    artifact_id="lib",
                    properties="",
                    dependencies="",
                ),
            )
            _write_pom(
                root / "consumer" / "pom.xml",
                _MODULE_POM_TEMPLATE.format(
                    parent_artifact_id="app-root",
                    parent_version="1.0.0",
                    artifact_id="consumer",
                    properties="",
                    dependencies=(
                        _dependency("lib", "${project.version}")
                        + _dependency("kailash-sdk", "${kailash.version}")
                    ),
                ),
            )
            opener = _always_404_opener()
            with self.assertRaises(RuntimeError) as ctx:
                check_upstreams(
                    root,
                    PAGES_BASE_URL,
                    opener=opener,
                    central_base_url=CENTRAL_BASE_URL,
                )
        # 只有 kailash-sdk 一个上游坐标（lib 是本仓模块，不探测）。
        self.assertIn("com.wxcount:kailash-sdk:0.9.11", str(ctx.exception))
        self.assertNotIn("com.wxcount:lib", str(ctx.exception))
        self.assertTrue(all("/lib/" not in url for url in opener.requested))

    def test_http_401_fails_immediately(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._repo_with_upstream_pin(root)
            opener = _FakeOpener({PAGES_BASE_URL: 401, CENTRAL_BASE_URL: 200})
            with self.assertRaisesRegex(RuntimeError, "401"):
                check_upstreams(
                    root,
                    PAGES_BASE_URL,
                    opener=opener,
                    central_base_url=CENTRAL_BASE_URL,
                )

    def test_http_5xx_fails_immediately(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._repo_with_upstream_pin(root)
            opener = _FakeOpener({PAGES_BASE_URL: 404, CENTRAL_BASE_URL: 500})
            with self.assertRaisesRegex(RuntimeError, "500"):
                check_upstreams(
                    root,
                    PAGES_BASE_URL,
                    opener=opener,
                    central_base_url=CENTRAL_BASE_URL,
                )

    def test_timeout_fails_immediately(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._repo_with_upstream_pin(root)
            opener = _FakeOpener({PAGES_BASE_URL: "timeout", CENTRAL_BASE_URL: 200})
            with self.assertRaisesRegex(RuntimeError, "network error"):
                check_upstreams(
                    root,
                    PAGES_BASE_URL,
                    opener=opener,
                    central_base_url=CENTRAL_BASE_URL,
                )


class CheckReleaseOrderTests(unittest.TestCase):
    """check_release_order：真实 git tag fixture + 假 opener 的建图与探测语义。"""

    WXCOUNT_JAVA_TAG = "v0.5.0"
    KAILASH_TAG = "v0.10.0"

    def _init_release_repo(
        self, root: Path, root_pom: str, module_poms: dict[str, str], tag: str
    ) -> Path:
        _write_pom(root / "pom.xml", root_pom)
        for relative_dir, text in module_poms.items():
            _write_pom(root / relative_dir / "pom.xml", text)

        def git(*args: str) -> None:
            subprocess.run(
                ["git", "-C", str(root), *args],
                check=True,
                capture_output=True,
                timeout=60,
            )

        git("init", "-q")
        git("-c", "user.email=tools-test@example.com", "-c", "user.name=tools-test", "add", ".")
        git(
            "-c",
            "user.email=tools-test@example.com",
            "-c",
            "user.name=tools-test",
            "commit",
            "-q",
            "-m",
            "release",
        )
        git("tag", tag)
        return root

    def _wxcount_java_repo(self, root: Path, kailash_version: str) -> Path:
        """wxcount-java fixture：lib 模块钉 kailash-sdk:${kailash.version}。"""
        return self._init_release_repo(
            root,
            _ROOT_POM_TEMPLATE.format(
                artifact_id="wxcount-parent",
                version="0.5.0",
                properties=f"<kailash.version>{kailash_version}</kailash.version>",
                modules="<module>lib</module>",
                managed="",
            ),
            {
                "lib": _MODULE_POM_TEMPLATE.format(
                    parent_artifact_id="wxcount-parent",
                    parent_version="0.5.0",
                    artifact_id="wxcount-common",
                    properties="",
                    dependencies=_dependency("kailash-sdk", "${kailash.version}"),
                ),
            },
            self.WXCOUNT_JAVA_TAG,
        )

    def _kailash_repo(self, root: Path, extra_dependencies: str = "") -> Path:
        """kailash fixture：kailash-sdk 模块钉 wxcount-common:${wxcount.version}（0.5.0）。"""
        return self._init_release_repo(
            root,
            _ROOT_POM_TEMPLATE.format(
                artifact_id="kailash-parent",
                version="0.10.0",
                properties="<wxcount.version>0.5.0</wxcount.version>",
                modules="<module>kailash-sdk</module>",
                managed="",
            ),
            {
                "kailash-sdk": _MODULE_POM_TEMPLATE.format(
                    parent_artifact_id="kailash-parent",
                    parent_version="0.10.0",
                    artifact_id="kailash-sdk",
                    properties="",
                    dependencies=_dependency("wxcount-common", "${wxcount.version}")
                    + extra_dependencies,
                ),
            },
            self.KAILASH_TAG,
        )

    def test_reads_poms_from_tag_not_working_tree(self) -> None:
        """POM 必须从 tag 读：改掉工作区文件不影响结果（不 checkout、不改工作区）。"""
        with tempfile.TemporaryDirectory() as tmp:
            java_repo = self._wxcount_java_repo(Path(tmp) / "wxcount-java", "0.9.11")
            # 篡改工作区（tag 不变）：若实现误读工作区，钉版会变成 9.9.9。
            lib_pom = java_repo / "lib" / "pom.xml"
            lib_pom.write_text(lib_pom.read_text().replace("${kailash.version}", "9.9.9"))
            kailash_repo = self._kailash_repo(Path(tmp) / "kailash")
            opener = _FakeOpener({PAGES_BASE_URL: 200, CENTRAL_BASE_URL: 404})
            check_release_order(
                {
                    "wxcount-java": (java_repo, self.WXCOUNT_JAVA_TAG),
                    "kailash": (kailash_repo, self.KAILASH_TAG),
                },
                PAGES_BASE_URL,
                opener=opener,
                central_base_url=CENTRAL_BASE_URL,
            )
        # 旧钉版 0.9.11 不等于 kailash wave 版本 0.10.0 → 不建边、只探测可用性。
        self.assertIn(
            f"{PAGES_BASE_URL}/com/wxcount/kailash-sdk/0.9.11/kailash-sdk-0.9.11.pom",
            opener.requested,
        )

    def test_version_matched_pins_form_edges_and_cycle_fails(self) -> None:
        """wxcount-java 钉 kailash wave 版本 0.10.0 → 双向边 → 环 → fail-fast。"""
        with tempfile.TemporaryDirectory() as tmp:
            java_repo = self._wxcount_java_repo(Path(tmp) / "wxcount-java", "0.10.0")
            kailash_repo = self._kailash_repo(Path(tmp) / "kailash")
            opener = _always_404_opener()
            with self.assertRaises(RuntimeError) as ctx:
                check_release_order(
                    {
                        "wxcount-java": (java_repo, self.WXCOUNT_JAVA_TAG),
                        "kailash": (kailash_repo, self.KAILASH_TAG),
                    },
                    PAGES_BASE_URL,
                    opener=opener,
                    central_base_url=CENTRAL_BASE_URL,
                )
        message = str(ctx.exception)
        self.assertIn("wxcount-java", message)
        self.assertIn("kailash", message)
        # 环检测在可用性探测之前：一个探测请求都没有。
        self.assertEqual(opener.requested, [])

    def test_dag_order_passes(self) -> None:
        """旧钉版不建边：kailash → wxcount-java（0.5.0 == wave 版本）单向边，DAG 通过。"""
        with tempfile.TemporaryDirectory() as tmp:
            java_repo = self._wxcount_java_repo(Path(tmp) / "wxcount-java", "0.9.11")
            kailash_repo = self._kailash_repo(Path(tmp) / "kailash")
            opener = _FakeOpener({PAGES_BASE_URL: 200, CENTRAL_BASE_URL: 404})
            check_release_order(
                {
                    "wxcount-java": (java_repo, self.WXCOUNT_JAVA_TAG),
                    "kailash": (kailash_repo, self.KAILASH_TAG),
                },
                PAGES_BASE_URL,
                opener=opener,
                central_base_url=CENTRAL_BASE_URL,
            )

    def test_external_coordinates_probe_availability_only(self) -> None:
        """无主 com.wxcount 坐标（Camellia 等外部构件）只做公开可用性检查。"""
        with tempfile.TemporaryDirectory() as tmp:
            java_repo = self._wxcount_java_repo(Path(tmp) / "wxcount-java", "0.9.11")
            kailash_repo = self._kailash_repo(
                Path(tmp) / "kailash",
                extra_dependencies=_dependency("camellia-starter", "1.4.3-wx.2"),
            )
            opener = _FakeOpener({PAGES_BASE_URL: 404, CENTRAL_BASE_URL: 404})
            with self.assertRaises(RuntimeError) as ctx:
                check_release_order(
                    {
                        "wxcount-java": (java_repo, self.WXCOUNT_JAVA_TAG),
                        "kailash": (kailash_repo, self.KAILASH_TAG),
                    },
                    PAGES_BASE_URL,
                    opener=opener,
                    central_base_url=CENTRAL_BASE_URL,
                )
        self.assertIn("com.wxcount:camellia-starter:1.4.3-wx.2", str(ctx.exception))

    def test_stale_pin_missing_from_both_repos_fails(self) -> None:
        """钉旧版本（非 wave 版本）时该版本必须已公开：双 404 → 一次列全缺失。"""
        with tempfile.TemporaryDirectory() as tmp:
            java_repo = self._wxcount_java_repo(Path(tmp) / "wxcount-java", "0.9.11")
            kailash_repo = self._kailash_repo(Path(tmp) / "kailash")
            opener = _always_404_opener()
            with self.assertRaises(RuntimeError) as ctx:
                check_release_order(
                    {
                        "wxcount-java": (java_repo, self.WXCOUNT_JAVA_TAG),
                        "kailash": (kailash_repo, self.KAILASH_TAG),
                    },
                    PAGES_BASE_URL,
                    opener=opener,
                    central_base_url=CENTRAL_BASE_URL,
                )
        self.assertIn("com.wxcount:kailash-sdk:0.9.11", str(ctx.exception))
        # kailash 的 wxcount-common:0.5.0 由 wave 提供（建边），不探测。
        self.assertNotIn("wxcount-common", str(ctx.exception))

    def test_same_coordinate_pinned_differently_across_products_fails(self) -> None:
        """两个产品把同一外部坐标钉到不同版本：与单仓双钉版冲突同款 fail-fast，
        不做「后写覆盖」的静默裁决。"""
        with tempfile.TemporaryDirectory() as tmp:
            first = self._init_release_repo(
                Path(tmp) / "wxcount-java",
                _ROOT_POM_TEMPLATE.format(
                    artifact_id="wxcount-parent",
                    version="0.5.0",
                    properties="",
                    modules="<module>lib</module>",
                    managed="",
                ),
                {
                    "lib": _MODULE_POM_TEMPLATE.format(
                        parent_artifact_id="wxcount-parent",
                        parent_version="0.5.0",
                        artifact_id="wxcount-common",
                        properties="",
                        dependencies=_dependency("camellia-starter", "1.4.3-wx.2"),
                    ),
                },
                self.WXCOUNT_JAVA_TAG,
            )
            second = self._init_release_repo(
                Path(tmp) / "kailash",
                _ROOT_POM_TEMPLATE.format(
                    artifact_id="kailash-parent",
                    version="0.10.0",
                    properties="",
                    modules="<module>sdk</module>",
                    managed="",
                ),
                {
                    "sdk": _MODULE_POM_TEMPLATE.format(
                        parent_artifact_id="kailash-parent",
                        parent_version="0.10.0",
                        artifact_id="kailash-sdk",
                        properties="",
                        dependencies=_dependency("camellia-starter", "1.4.4-wx.1"),
                    ),
                },
                self.KAILASH_TAG,
            )
            with self.assertRaisesRegex(ValueError, "1.4.3-wx.2.*1.4.4-wx.1"):
                check_release_order(
                    {
                        "wxcount-java": (first, self.WXCOUNT_JAVA_TAG),
                        "kailash": (second, self.KAILASH_TAG),
                    },
                    PAGES_BASE_URL,
                    opener=_always_404_opener(),
                    central_base_url=CENTRAL_BASE_URL,
                )

    def test_missing_tag_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            java_repo = self._wxcount_java_repo(Path(tmp) / "wxcount-java", "0.9.11")
            opener = _always_404_opener()
            with self.assertRaisesRegex(RuntimeError, "v9.9.9"):
                check_release_order(
                    {"wxcount-java": (java_repo, "v9.9.9")},
                    PAGES_BASE_URL,
                    opener=opener,
                    central_base_url=CENTRAL_BASE_URL,
                )

    def test_bad_tag_format_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            java_repo = self._wxcount_java_repo(Path(tmp) / "wxcount-java", "0.9.11")
            with self.assertRaisesRegex(ValueError, "vX.Y.Z"):
                check_release_order(
                    {"wxcount-java": (java_repo, "0.5.0")},
                    PAGES_BASE_URL,
                    opener=_always_404_opener(),
                    central_base_url=CENTRAL_BASE_URL,
                )

    def test_unsupported_product_fails(self) -> None:
        with self.assertRaisesRegex(ValueError, "unsupported product"):
            check_release_order(
                {"tangka": (Path("/nonexistent"), "v1.0.0")},
                PAGES_BASE_URL,
                opener=_always_404_opener(),
                central_base_url=CENTRAL_BASE_URL,
            )

    def test_empty_releases_fail(self) -> None:
        with self.assertRaisesRegex(ValueError, "empty"):
            check_release_order(
                {},
                PAGES_BASE_URL,
                opener=_always_404_opener(),
                central_base_url=CENTRAL_BASE_URL,
            )


class WritePublicSettingsCliTests(unittest.TestCase):
    """write-public-settings 子命令：路由、成功输出与退出码 1。"""

    def test_routes_and_writes_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.xml"
            with contextlib.redirect_stdout(io.StringIO()) as stdout:
                exit_code = main(["write-public-settings", "--output", str(path)])
            self.assertEqual(exit_code, 0)
            self.assertIn("wrote", stdout.getvalue())
            self.assertIn("https://qiangyt.github.io/maven/", path.read_text())

    def test_io_failure_returns_exit_code_1(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing_dir = Path(tmp) / "no-such-dir" / "settings.xml"
            with contextlib.redirect_stderr(io.StringIO()) as stderr:
                exit_code = main(["write-public-settings", "--output", str(missing_dir)])
            self.assertEqual(exit_code, 1)
            self.assertIn("error:", stderr.getvalue())

    def test_missing_output_flag_is_usage_error(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                main(["write-public-settings"])
        self.assertEqual(ctx.exception.code, 2)


class CheckUpstreamsCliTests(unittest.TestCase):
    """check-upstreams 子命令：路由、失败退出码 1 与用法错误退出码 2。"""

    def test_routes_to_check_upstreams_function(self) -> None:
        with patch(
            "tools.maven_publish.check_upstreams"
        ) as mock_check, contextlib.redirect_stdout(io.StringIO()) as stdout:
            exit_code = main(
                [
                    "check-upstreams",
                    "--pom-root",
                    "some-repo",
                    "--pages-base-url",
                    "https://qiangyt.github.io/maven",
                ]
            )
        self.assertEqual(exit_code, 0)
        self.assertIn("checked", stdout.getvalue())
        self.assertEqual(
            mock_check.call_args.args, (Path("some-repo"), "https://qiangyt.github.io/maven")
        )

    def test_runtime_failure_returns_exit_code_1(self) -> None:
        with patch(
            "tools.maven_publish.check_upstreams",
            side_effect=RuntimeError("upstream coordinates missing: com.wxcount:x:1.0.0"),
        ), contextlib.redirect_stderr(io.StringIO()) as stderr:
            exit_code = main(
                [
                    "check-upstreams",
                    "--pom-root",
                    "some-repo",
                    "--pages-base-url",
                    "https://qiangyt.github.io/maven",
                ]
            )
        self.assertEqual(exit_code, 1)
        self.assertIn("com.wxcount:x:1.0.0", stderr.getvalue())

    def test_non_https_pages_base_url_is_usage_error(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()) as stderr:
            with self.assertRaises(SystemExit) as ctx:
                main(
                    [
                        "check-upstreams",
                        "--pom-root",
                        "some-repo",
                        "--pages-base-url",
                        "http://127.0.0.1:1",
                    ]
                )
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("https://", stderr.getvalue())

    def test_missing_required_flags_are_usage_error(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                main(["check-upstreams"])
        self.assertEqual(ctx.exception.code, 2)


class CheckReleaseOrderCliTests(unittest.TestCase):
    """check-release-order 子命令：--release 解析、路由、退出码契约。"""

    def test_routes_with_parsed_releases(self) -> None:
        with patch(
            "tools.maven_publish.check_release_order"
        ) as mock_check, contextlib.redirect_stdout(io.StringIO()):
            exit_code = main(
                [
                    "check-release-order",
                    "--release",
                    "wxcount-java=/tmp/wxcount-java=v0.5.0",
                    "--release",
                    "kailash=/tmp/kailash=v0.10.0",
                    "--pages-base-url",
                    "https://qiangyt.github.io/maven",
                ]
            )
        self.assertEqual(exit_code, 0)
        self.assertEqual(
            mock_check.call_args.args,
            (
                {
                    "wxcount-java": (Path("/tmp/wxcount-java"), "v0.5.0"),
                    "kailash": (Path("/tmp/kailash"), "v0.10.0"),
                },
                "https://qiangyt.github.io/maven",
            ),
        )

    def test_duplicate_product_returns_exit_code_1(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()) as stderr:
            exit_code = main(
                [
                    "check-release-order",
                    "--release",
                    "kailash=/tmp/a=v0.9.11",
                    "--release",
                    "kailash=/tmp/b=v0.10.0",
                    "--pages-base-url",
                    "https://qiangyt.github.io/maven",
                ]
            )
        self.assertEqual(exit_code, 1)
        self.assertIn("more than once", stderr.getvalue())

    def test_malformed_release_spec_is_usage_error(self) -> None:
        for spec in ("kailash=/tmp/no-tag", "no-path", "=path=v1.0.0", "kailash==v1.0.0"):
            with self.subTest(spec=spec), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as ctx:
                    main(
                        [
                            "check-release-order",
                            "--release",
                            spec,
                            "--pages-base-url",
                            "https://qiangyt.github.io/maven",
                        ]
                    )
                self.assertEqual(ctx.exception.code, 2)

    def test_unsupported_product_in_release_spec_is_usage_error(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                main(
                    [
                        "check-release-order",
                        "--release",
                        "tangka=/tmp/x=v1.0.0",
                        "--pages-base-url",
                        "https://qiangyt.github.io/maven",
                    ]
                )
        self.assertEqual(ctx.exception.code, 2)

    def test_non_semver_tag_in_release_spec_is_usage_error(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                main(
                    [
                        "check-release-order",
                        "--release",
                        "kailash=/tmp/x=1.0.0",
                        "--pages-base-url",
                        "https://qiangyt.github.io/maven",
                    ]
                )
        self.assertEqual(ctx.exception.code, 2)

    def test_non_https_pages_base_url_is_usage_error(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                main(
                    [
                        "check-release-order",
                        "--release",
                        "kailash=/tmp/x=v1.0.0",
                        "--pages-base-url",
                        "http://127.0.0.1:1",
                    ]
                )
        self.assertEqual(ctx.exception.code, 2)


if __name__ == "__main__":
    unittest.main()

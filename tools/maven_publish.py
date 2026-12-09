"""Maven 发布工具：数据模型与安全校验、Pages staging、maven-metadata 重建、Pages
不可变合并与推送、Pages 远端匿名验证、公开构建 settings 与发布顺序预检、CLI 分发入口。"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
import zlib
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import cmp_to_key
from pathlib import Path, PurePosixPath
from typing import Any

from tools.maven_version import compare_maven_versions


PRODUCTS = frozenset({"wxcount-java", "wxcount-iam", "kailash"})
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_RELEASE_SHA_RE = re.compile(r"[0-9a-f]{40}")
_VERSION_RE = re.compile(
    r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
    r"(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
)
_RELEASE_TAG_RE = re.compile(
    r"v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
)
_MANIFEST_FIELDS = frozenset(
    {
        "schema_version",
        "product",
        "source_repo",
        "release_tag",
        "release_sha",
        "central_plugin_version",
        "entries",
    }
)


@dataclass(frozen=True, slots=True)
class BundleEntry:
    """发布包内一个文件相对路径及其 SHA-256 摘要。"""

    path: str
    sha256: str

    def to_dict(self) -> dict[str, str]:
        return {"path": self.path, "sha256": self.sha256}


@dataclass(frozen=True, slots=True)
class ReleaseManifest:
    """一次产品发布的版本信息与完整文件清单。"""

    schema_version: int
    product: str
    source_repo: str
    release_tag: str
    release_sha: str
    central_plugin_version: str
    entries: tuple[BundleEntry, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "product": self.product,
            "source_repo": self.source_repo,
            "release_tag": self.release_tag,
            "release_sha": self.release_sha,
            "central_plugin_version": self.central_plugin_version,
            "entries": [entry.to_dict() for entry in self.entries],
        }


class PublishConflict(RuntimeError):
    """目标 GAV（Maven 坐标）或发布清单已经存在。"""


class CentralDeploymentFailed(RuntimeError):
    """Maven Central Portal 返回 FAILED，并保留其原始错误列表与 deployment ID。"""

    def __init__(self, errors: object, deployment_id: str = "") -> None:
        self.errors = errors
        self.deployment_id = deployment_id
        suffix = f"; deployment ID: {deployment_id}" if deployment_id else ""
        super().__init__(f"Central deployment failed: {errors}{suffix}")


def sha256_file(path: Path) -> str:
    """计算文件内容的小写 SHA-256 十六进制摘要。"""
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def validate_relative_path(raw: str) -> str:
    """校验发布包内的 POSIX 相对路径，拒绝可逃离目录或语义不明确的写法。"""
    if not isinstance(raw, str) or not raw:
        raise ValueError("path must be a non-empty string")
    if "\x00" in raw or "\\" in raw:
        raise ValueError(f"path contains a forbidden character: {raw!r}")

    path = PurePosixPath(raw)
    if path.is_absolute():
        raise ValueError(f"path must be relative: {raw!r}")
    if any(part in {"", ".", ".."} for part in raw.split("/")):
        raise ValueError(f"path contains an empty, current or parent segment: {raw!r}")
    if any(part in {"", ".", ".."} for part in path.parts):
        raise ValueError(f"path contains an unsafe segment: {raw!r}")
    return raw


def _required_string(data: dict[str, Any], field: str) -> str:
    value = data[field]
    if not isinstance(value, str) or not value:
        raise ValueError(f"{field} must be a non-empty string")
    return value


def _validate_manifest_dict(manifest: dict[str, Any]) -> None:
    if set(manifest) != _MANIFEST_FIELDS:
        raise ValueError("manifest fields do not match schema_version 1")
    schema_version = manifest["schema_version"]
    if type(schema_version) is not int or schema_version != 1:
        raise ValueError("schema_version must be 1")

    product = _required_string(manifest, "product")
    if product not in PRODUCTS:
        raise ValueError(f"unsupported product: {product!r}")

    source_repo = _required_string(manifest, "source_repo")
    if not re.fullmatch(r"[0-9A-Za-z_.-]+/[0-9A-Za-z_.-]+", source_repo):
        raise ValueError(f"source_repo must have owner/repository form: {source_repo!r}")

    release_tag = _required_string(manifest, "release_tag")
    if not _RELEASE_TAG_RE.fullmatch(release_tag):
        raise ValueError(f"release_tag must be vX.Y.Z without suffixes or leading zeros: {release_tag!r}")

    release_sha = _required_string(manifest, "release_sha")
    if not _RELEASE_SHA_RE.fullmatch(release_sha):
        raise ValueError("release_sha must be 40 lowercase hexadecimal characters")

    central_plugin_version = _required_string(manifest, "central_plugin_version")
    if not _VERSION_RE.fullmatch(central_plugin_version):
        raise ValueError(
            "central_plugin_version must be a semantic version: "
            f"{central_plugin_version!r}"
        )

    entries = manifest["entries"]
    if not isinstance(entries, list):
        raise ValueError("entries must be a list")
    seen_paths: set[str] = set()
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict) or set(entry) != {"path", "sha256"}:
            raise ValueError(f"entries[{index}] must contain exactly path and sha256")
        entry_path = validate_relative_path(_required_string(entry, "path"))
        if entry_path in seen_paths:
            raise ValueError(f"duplicate entry path: {entry_path!r}")
        seen_paths.add(entry_path)
        sha256 = _required_string(entry, "sha256")
        if not _SHA256_RE.fullmatch(sha256):
            raise ValueError(f"entries[{index}].sha256 must be 64 lowercase hexadecimal characters")


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key!r}")
        result[key] = value
    return result


def load_manifest(path: Path) -> dict[str, object]:
    """读取并校验 schema_version 1 的发布清单，任一字段不合法即报错。"""
    raw = json.loads(
        path.read_text(encoding="utf-8"),
        object_pairs_hook=_reject_duplicate_keys,
    )
    if not isinstance(raw, dict):
        raise ValueError("manifest must be a JSON object")
    _validate_manifest_dict(raw)
    return raw


def save_manifest(path: Path, manifest: dict[str, object]) -> None:
    """校验清单后以 UTF-8、两空格缩进和末尾换行保存，通过同目录临时文件原子替换。"""
    _validate_manifest_dict(manifest)
    content = json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as stream:
            temporary_path = Path(stream.name)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        temporary_path.replace(path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# 发布范围推导（POM reactor + excludeArtifacts）与 Pages staging 准备。
# ---------------------------------------------------------------------------

_CENTRAL_PLUGIN_GROUP_ID = "org.sonatype.central"
_CENTRAL_PLUGIN_ARTIFACT_ID = "central-publishing-maven-plugin"
_DEFAULT_PLUGIN_GROUP_ID = "org.apache.maven.plugins"
_ARTIFACT_ID_RE = re.compile(r"[A-Za-z0-9_.-]+")
# 真实 central-bundle.zip 实查（插件 0.11.0 产物）：每个构件文件 X 带
# X.asc 与 md5/sha1/sha256/sha512 四种 checksum 伴生文件，.asc 自身无 checksum。
# 期望集合的必需伴生文件是 .asc/.md5/.sha1；sha256/sha512 按「出现即校验」接受。
_CHECKSUM_KINDS = ("md5", "sha1", "sha256", "sha512")
_PACKAGING_WHITELIST = frozenset({"pom", "jar"})


@dataclass(frozen=True, slots=True)
class ModuleInfo:
    """reactor 中一个模块的发布相关信息；module_dir 相对 reactor 根目录（root_pom.parent）。"""

    artifact_id: str
    packaging: str
    module_dir: Path
    attach_test_jar: bool


def _parse_pom_bytes(data: bytes, source: str) -> ET.Element:
    """解析 POM XML 字节并剥离 Maven 默认 namespace（xmlns），标签按本地名统一访问。

    ``source`` 只用于错误信息定位（文件路径或 ``tag:path`` 形态的 git blob 标识）。
    """
    try:
        root = ET.fromstring(data)
    except ET.ParseError as error:
        raise ValueError(f"invalid POM XML: {source}: {error}") from error
    for element in root.iter():
        if isinstance(element.tag, str) and "}" in element.tag:
            element.tag = element.tag.split("}", 1)[1]
    return root


def _parse_pom(path: Path) -> ET.Element:
    """解析 POM XML 文件并剥离 Maven 默认 namespace（xmlns），标签按本地名统一访问。"""
    return _parse_pom_bytes(Path(path).read_bytes(), str(path))


def _child_text(element: ET.Element, tag: str) -> str | None:
    child = element.find(tag)
    if child is None or child.text is None:
        return None
    text = child.text.strip()
    return text or None


def _required_child_text(element: ET.Element, tag: str, source: Path) -> str:
    text = _child_text(element, tag)
    if text is None:
        raise ValueError(f"POM {source} is missing required <{tag}>")
    return text


def _plugin_matches(plugin: ET.Element, group_id: str, artifact_id: str) -> bool:
    # groupId 省略时 Maven 默认按 org.apache.maven.plugins 处理。
    declared_group = _child_text(plugin, "groupId") or _DEFAULT_PLUGIN_GROUP_ID
    return declared_group == group_id and _child_text(plugin, "artifactId") == artifact_id


def _plugin_declarations(
    plugins: ET.Element, group_id: str, artifact_id: str
) -> list[ET.Element]:
    """在单个 <plugins> 容器里找指定插件的 <plugin> 声明；重复声明即歧义，fail-fast。"""
    matched = [
        plugin
        for plugin in plugins.findall("plugin")
        if _plugin_matches(plugin, group_id, artifact_id)
    ]
    if len(matched) > 1:
        raise ValueError(
            f"{group_id}:{artifact_id} is declared {len(matched)} times "
            "in the same <plugins> block; the effective configuration is ambiguous"
        )
    return matched


def _collect_properties(properties: ET.Element | None) -> dict[str, str]:
    if properties is None:
        return {}
    return {child.tag: (child.text or "").strip() for child in properties}


def _resolve_properties(
    text: str,
    properties: dict[str, str],
    context: str = "excludeArtifacts",
    _depth: int = 0,
) -> str:
    if _depth > 8:
        raise ValueError(f"property references do not converge in {context}: {text!r}")

    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in properties:
            raise ValueError(f"cannot resolve property ${{{name}}} in {context}")
        return _resolve_properties(properties[name], properties, context, _depth + 1)

    return re.sub(r"\$\{([^{}]+)\}", replace, text)


def _parse_exclude_artifacts_element(
    element: ET.Element, properties: dict[str, str]
) -> list[str]:
    """解析单个 <excludeArtifacts> 元素的排除清单（空元素返回 []）。

    同时支持真实仓的列表形态（<excludeArtifact> 子元素）与字符串形态（逗号分隔文本）。
    """
    children = list(element)
    values: list[str] = []
    if children:
        for child in children:
            if child.tag != "excludeArtifact":
                raise ValueError(
                    "<excludeArtifacts> only accepts <excludeArtifact> children, "
                    f"found <{child.tag}>"
                )
            text = (child.text or "").strip()
            if not text:
                raise ValueError("<excludeArtifact> must declare a non-empty artifactId")
            values.append(_resolve_properties(text, properties))
    else:
        text = (element.text or "").strip()
        if not text:
            return []
        values = [
            _resolve_properties(part.strip(), properties)
            for part in text.split(",")
            if part.strip()
        ]
    for value in values:
        if not _ARTIFACT_ID_RE.fullmatch(value):
            raise ValueError(f"invalid artifactId in excludeArtifacts: {value!r}")
    return values


def _merge_exclude_artifacts(
    current: list[str] | None,
    configuration: ET.Element | None,
    properties: dict[str, str],
) -> list[str] | None:
    """按 Maven Xpp3Dom 语义把一层插件 <configuration> 合并进当前 excludeArtifacts。

    经 Maven 3.9.16 ``mvn help:effective-pom -Prelease`` 实测验证的合并规则：
    - ``<configuration combine.self="override">`` 清空上层继承的 excludeArtifacts；
    - ``<excludeArtifacts combine.self="override">`` 整体替换（即使为空元素也清空上层）；
    - ``<excludeArtifacts combine.children="append">`` 在上层列表后追加当前条目；
    - 默认（``combine.self="merge"`` + ``combine.children="merge"``）：非空时整体替换
      上层清单；空 ``<excludeArtifacts/>``（含纯空白/纯逗号）不清空上层，按继承处理。
    """
    if configuration is None:
        return current
    config_self = configuration.attrib.get("combine.self", "merge")
    if config_self not in ("merge", "override"):
        raise ValueError(
            f"unsupported combine.self={config_self!r} on <configuration>"
        )
    if config_self == "override":
        current = None
    element = configuration.find("excludeArtifacts")
    if element is None:
        return current
    elem_self = element.attrib.get("combine.self", "merge")
    if elem_self not in ("merge", "override"):
        raise ValueError(
            f"unsupported combine.self={elem_self!r} on <excludeArtifacts>"
        )
    elem_children = element.attrib.get("combine.children", "merge")
    if elem_children not in ("merge", "append"):
        raise ValueError(
            f"unsupported combine.children={elem_children!r} on <excludeArtifacts>"
        )
    values = _parse_exclude_artifacts_element(element, properties)
    if elem_self == "override":
        return list(values)
    if elem_children == "append":
        return [*(current or []), *values]
    if not values:
        return current
    return list(values)


def _resolve_central_plugin_effective(
    root_project: ET.Element,
    active_profiles: tuple[str, ...] = ("release",),
) -> tuple[frozenset[str], str | None]:
    """按 Maven 3.9.16 有效配置规则推导 central-publishing-maven-plugin 的有效
    (excludeArtifacts, version)。

    合并规则（均经 Maven 3.9.16 ``help:effective-pom -Prelease`` 实测核实）：
    1. 只让实际激活的 profile（默认 ``("release",)``）参与合并；未激活的 profile
       （含显式指定 ``-Prelease`` 时失效的 ``activeByDefault=true`` profile）不参与，
       不再因不同配置报歧义；
    2. ``<profiles>`` 中不允许出现重复 ``<id>``（对齐 Maven 模型校验器）；
    3. 有效属性 = 根 POM ``<properties>`` + 激活 profile 的 ``<properties>``；
    4. 插件四层合并顺序（后者覆盖或按 combine 属性合并前者）：
       顶层 ``build/pluginManagement`` → 激活 profile 的 ``build/pluginManagement`` →
       顶层 ``build/plugins`` → 激活 profile 的 ``build/plugins``。
    """
    profiles_by_id: dict[str, ET.Element] = {}
    profiles_container = root_project.find("profiles")
    if profiles_container is not None:
        for profile in profiles_container.findall("profile"):
            profile_id = _child_text(profile, "id")
            if profile_id is None:
                continue
            if profile_id in profiles_by_id:
                raise ValueError(
                    f"duplicate profile id {profile_id!r} in root POM"
                )
            profiles_by_id[profile_id] = profile

    selected_profiles = [
        profiles_by_id[profile_id]
        for profile_id in active_profiles
        if profile_id in profiles_by_id
    ]

    properties = _collect_properties(root_project.find("properties"))
    for profile in selected_profiles:
        properties = properties | _collect_properties(profile.find("properties"))

    containers: list[ET.Element | None] = [
        root_project.find("build/pluginManagement/plugins"),
        *(
            profile.find("build/pluginManagement/plugins")
            for profile in selected_profiles
        ),
        root_project.find("build/plugins"),
        *(profile.find("build/plugins") for profile in selected_profiles),
    ]

    declared = False
    effective_excludes: list[str] | None = None
    effective_version: str | None = None
    for container in containers:
        if container is None:
            continue
        for plugin in _plugin_declarations(
            container, _CENTRAL_PLUGIN_GROUP_ID, _CENTRAL_PLUGIN_ARTIFACT_ID
        ):
            declared = True
            raw_version = _child_text(plugin, "version")
            if raw_version is not None:
                effective_version = _resolve_properties(
                    raw_version, properties, context="central-publishing-maven-plugin version"
                )
            effective_excludes = _merge_exclude_artifacts(
                effective_excludes, plugin.find("configuration"), properties
            )

    if not declared:
        raise ValueError(
            f"root POM does not declare {_CENTRAL_PLUGIN_GROUP_ID}:"
            f"{_CENTRAL_PLUGIN_ARTIFACT_ID}; cannot derive the release scope "
            "from excludeArtifacts"
        )
    return frozenset(effective_excludes or ()), effective_version


def _resolve_excluded_artifacts(
    root_project: ET.Element,
    active_profiles: tuple[str, ...] = ("release",),
) -> frozenset[str]:
    """按 Maven 有效配置推导根 POM 在激活 profile（默认 release）下的 excludeArtifacts。"""
    excluded, _ = _resolve_central_plugin_effective(root_project, active_profiles)
    return excluded


def _has_test_jar_execution(project: ET.Element) -> bool:
    """模块 POM 的 build/plugins 与 pluginManagement/plugins 里是否有
    maven-jar-plugin 的 test-jar goal execution。"""
    for container in (
        project.find("build/plugins"),
        project.find("build/pluginManagement/plugins"),
    ):
        if container is None:
            continue
        for plugin in container.findall("plugin"):
            if not _plugin_matches(plugin, _DEFAULT_PLUGIN_GROUP_ID, "maven-jar-plugin"):
                continue
            for goal in plugin.findall("executions/execution/goals/goal"):
                if (goal.text or "").strip() == "test-jar":
                    return True
    return False


def _collect_modules(
    project: ET.Element,
    base_dir: Path,
    prefix: tuple[str, ...],
    modules: dict[str, ModuleInfo],
) -> None:
    modules_element = project.find("modules")
    if modules_element is None:
        return
    for module_element in modules_element.findall("module"):
        text = (module_element.text or "").strip()
        if not text:
            raise ValueError("<module> must declare a non-empty path")
        relative = PurePosixPath(text)
        if relative.is_absolute() or ".." in relative.parts or "." in relative.parts:
            raise ValueError(f"<module> path escapes the reactor root: {text!r}")
        parts = prefix + relative.parts
        pom_path = base_dir.joinpath(*parts) / "pom.xml"
        if not pom_path.is_file():
            raise ValueError(f"module POM not found: {pom_path}")
        module_project = _parse_pom(pom_path)
        artifact_id = _child_text(module_project, "artifactId")
        if artifact_id is None:
            raise ValueError(f"module POM {pom_path} is missing <artifactId>")
        packaging = _child_text(module_project, "packaging") or "jar"
        if packaging not in _PACKAGING_WHITELIST:
            raise ValueError(
                f"unsupported packaging {packaging!r} in module POM {pom_path}; "
                "this tool only derives release scope for pom and jar modules"
            )
        if artifact_id in modules:
            raise ValueError(
                f"duplicate artifactId {artifact_id!r} in reactor (module path {text!r})"
            )
        modules[artifact_id] = ModuleInfo(
            artifact_id=artifact_id,
            packaging=packaging,
            module_dir=Path(*parts),
            attach_test_jar=_has_test_jar_execution(module_project),
        )
        _collect_modules(module_project, base_dir, parts, modules)


def parse_reactor(root_pom: Path) -> dict[str, ModuleInfo]:
    """递归读取根 POM 的 <modules>，返回 artifactId → 模块信息。

    只返回子模块（根项目自身由 prepare_pages 单独纳入期望集合）；
    聚合模块（packaging=pom）既作为发布构件收录，也继续向下递归。
    """
    root_pom = Path(root_pom)
    if not root_pom.is_file():
        raise FileNotFoundError(f"root POM not found: {root_pom}")
    root_project = _parse_pom(root_pom)
    modules: dict[str, ModuleInfo] = {}
    _collect_modules(root_project, root_pom.parent, (), modules)
    return modules


def _artifact_file_paths(
    group_id: str, artifact_id: str, version: str, packaging: str, attach_test_jar: bool
) -> tuple[str, ...]:
    """一个模块部署到 Maven 仓库的构件文件（不含签名/checksum 伴生文件）。"""
    directory = f"{group_id.replace('.', '/')}/{artifact_id}/{version}"
    base_name = f"{artifact_id}-{version}"
    files = [f"{directory}/{base_name}.pom"]
    if packaging == "jar":
        files.append(f"{directory}/{base_name}.jar")
        files.append(f"{directory}/{base_name}-sources.jar")
        files.append(f"{directory}/{base_name}-javadoc.jar")
        if attach_test_jar:
            files.append(f"{directory}/{base_name}-tests.jar")
    return tuple(files)


def _read_bundle(bundle: Path) -> dict[str, bytes]:
    """读取 bundle ZIP 全部文件 entry，做路径安全校验；目录 entry 跳过。"""
    try:
        with zipfile.ZipFile(bundle) as archive:
            contents: dict[str, bytes] = {}
            for info in archive.infolist():
                name = info.filename
                if name.endswith("/"):
                    validate_relative_path(name[:-1])
                    continue
                path = validate_relative_path(name)
                mode = (info.external_attr >> 16) & 0xFFFF
                if mode and not stat.S_ISREG(mode):
                    raise ValueError(f"bundle entry is not a regular file: {path!r}")
                if path in contents:
                    raise ValueError(f"duplicate bundle entry: {path!r}")
                try:
                    contents[path] = archive.read(info)
                except (NotImplementedError, RuntimeError) as error:
                    # 加密 entry 缺密码抛 RuntimeError；不支持的压缩算法抛
                    # NotImplementedError（RuntimeError 子类）。两者都是 bundle
                    # 内容问题，统一转 ValueError。
                    raise ValueError(f"cannot read bundle entry {path!r}: {error}") from error
                except zlib.error as error:
                    # deflate 流损坏：zlib 解压中途抛 zlib.error。ZIP 结构本身合法，
                    # 是 entry 数据损坏——不能让它裸逃，也不能误报成「不是 ZIP」。
                    raise ValueError(
                        f"bundle entry {path!r} data is corrupt: deflate error: {error}"
                    ) from error
                except zipfile.BadZipFile as error:
                    # 解包阶段的 BadZipFile 是 entry 数据损坏（CRC-32 不符等）：
                    # 能走到逐 entry 读取说明 ZIP 结构解析已通过，文案必须与外层
                    # 「not a valid ZIP file」区分开。
                    raise ValueError(
                        f"bundle entry {path!r} data is corrupt: {error}"
                    ) from error
    except zipfile.BadZipFile as error:
        raise ValueError(f"bundle is not a valid ZIP file: {bundle}: {error}") from error
    if not contents:
        raise ValueError(f"bundle contains no file entries: {bundle}")
    return contents


def _verify_provided_checksums(contents: dict[str, bytes]) -> None:
    """校验 bundle 内全部已提供的 checksum 伴生文件（md5/sha1/sha256/sha512）。"""
    for path in sorted(contents):
        for kind in _CHECKSUM_KINDS:
            suffix = f".{kind}"
            if not path.endswith(suffix):
                continue
            target = path[: -len(suffix)]
            if target not in contents:
                raise ValueError(
                    f"checksum file {path!r} refers to missing bundle file {target!r}"
                )
            try:
                raw = contents[path].decode("utf-8")
            except UnicodeDecodeError as error:
                raise ValueError(f"checksum file {path!r} is not valid UTF-8") from error
            parts = raw.split()
            if not parts:
                raise ValueError(f"checksum file {path!r} is empty")
            provided = parts[0].lower()
            digest = hashlib.new(kind, contents[target], usedforsecurity=False).hexdigest()
            if provided != digest:
                raise ValueError(
                    f"checksum mismatch for {target!r}: {path!r} declares "
                    f"{provided!r}, actual {digest!r}"
                )


def assert_artifact_signatures_present(paths: Iterable[str]) -> list[str]:
    """断言集合中每个 .pom/.jar 构件都有对应 .asc 签名且至少存在一个签名。

    缺失任一 .asc 或集合中无任何 .asc 时抛 ValueError，一次列出全部缺失签名路径。
    返回按路径排序的全部 .asc 相对路径列表。
    """
    path_set = set(paths)
    missing = sorted(
        f"{path}.asc"
        for path in path_set
        if path.endswith((".pom", ".jar")) and f"{path}.asc" not in path_set
    )
    if missing:
        raise ValueError(
            "missing required .asc signature(s) for artifact(s): "
            + ", ".join(missing)
        )
    signature_paths = sorted(path for path in path_set if path.endswith(".asc"))
    if not signature_paths:
        raise ValueError("no .asc signature files to verify")
    return signature_paths


def verify_signatures(
    gpg_home: Path, public_key: Path, repo_dir: Path, signature_paths: list[str]
) -> None:
    """在临时 GPG home 里导入公钥并逐个验证 .asc；任一失败即抛 ValueError（不进 Pages）。

    空签名列表直接抛 ValueError（无签名可验不等价于验签通过）。
    gpg 缺失、gpg 调用本身失败（超时等 subprocess.SubprocessError）或公钥导入失败
    属于环境/凭证问题，抛 RuntimeError。prepare_pages 与
    central.rebuild_central_bundle 共用这一份实现，保证两处的验签行为逐字节一致。
    """
    if not signature_paths:
        raise ValueError("no .asc signature files to verify")
    env = dict(os.environ, GNUPGHOME=str(gpg_home))

    def run(*args: str) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                ["gpg", *args],
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
        except FileNotFoundError as error:
            raise RuntimeError(
                "gpg executable is not available; install GnuPG to verify signatures"
            ) from error
        except subprocess.SubprocessError as error:
            # subprocess.run 的失败面：gpg 挂起触发 timeout（TimeoutExpired）等。
            # 是 gpg 环境问题而非「签名不符」，本地转 RuntimeError，让 CLI 层的
            # except (ValueError, RuntimeError, OSError) 把它呈现成 error: 行。
            raise RuntimeError(f"gpg invocation failed: {error}") from error

    imported = run("--batch", "--import", str(public_key))
    if imported.returncode != 0:
        raise RuntimeError(
            "gpg import of public key failed: "
            f"{(imported.stderr or imported.stdout).strip()}"
        )
    failures: list[tuple[str, str]] = []
    for signature in signature_paths:
        # gpg 2.2 在 --batch 下不做「assume signed data」推断（实测 rc=2 no signed
        # data），必须显式给出被签名的目标文件。
        target = repo_dir / signature[: -len(".asc")]
        verified = run("--batch", "--verify", str(repo_dir / signature), str(target))
        if verified.returncode != 0:
            failures.append((signature, (verified.stderr or verified.stdout).strip()))
    if failures:
        details = "\n".join(f"  {path}: {message}" for path, message in failures)
        raise ValueError(
            f"signature verification failed for {len(failures)} file(s):\n{details}"
        )


def _validate_release_scalars(
    product: str,
    release_tag: str,
    release_sha: str,
    source_repo: str,
    version: str,
    central_plugin_version: str,
) -> None:
    if not isinstance(product, str) or product not in PRODUCTS:
        raise ValueError(f"unsupported product: {product!r}")
    if not isinstance(release_tag, str) or not _RELEASE_TAG_RE.fullmatch(release_tag):
        raise ValueError(
            f"release_tag must be vX.Y.Z without suffixes or leading zeros: {release_tag!r}"
        )
    if not isinstance(release_sha, str) or not _RELEASE_SHA_RE.fullmatch(release_sha):
        raise ValueError("release_sha must be 40 lowercase hexadecimal characters")
    if not isinstance(source_repo, str) or not re.fullmatch(
        r"[0-9A-Za-z_.-]+/[0-9A-Za-z_.-]+", source_repo
    ):
        raise ValueError(f"source_repo must have owner/repository form: {source_repo!r}")
    if not isinstance(version, str) or not _VERSION_RE.fullmatch(version):
        raise ValueError(f"version must be a semantic version: {version!r}")
    if version != release_tag[1:]:
        raise ValueError(
            f"version {version!r} does not match release_tag {release_tag!r} "
            f"(expected {release_tag[1:]!r})"
        )
    if not isinstance(central_plugin_version, str) or not _VERSION_RE.fullmatch(
        central_plugin_version
    ):
        raise ValueError(
            "central_plugin_version must be a semantic version: "
            f"{central_plugin_version!r}"
        )


def prepare_pages(
    bundle: Path,
    root_pom: Path,
    product: str,
    release_tag: str,
    release_sha: str,
    source_repo: str,
    version: str,
    central_plugin_version: str,
    public_key: Path,
    output_dir: Path,
) -> Path:
    """校验 Central bundle 并生成 Pages staging：``output_dir/repo`` + ``release-manifest.json``。

    流程：标量与跨字段校验（``version == release_tag[1:]``、文件存在性）→ 根 POM
    推导激活 profile（默认 ``release``）下的插件版本（核对与 ``central_plugin_version``
    一致）与发布范围（reactor 模块 − excludeArtifacts，支持 ``combine.children``/
    ``combine.self`` 合并语义）→ 读取 bundle（路径安全/重复/符号链接拒绝 + checksum
    校验）→ 期望集合差集（缺失与多余都 fail-fast）→ 临时 staging 解包 + GPG 验签 →
    写 manifest → 原子改名到 output_dir。任何校验失败都不会触碰 output_dir（签名失败
    不进 Pages）。临时目录清理失败打 WARNING，不静默吞错。

    异常约定：bundle 内容/期望集合/签名问题抛 ValueError；gpg 缺失或公钥导入失败
    抛 RuntimeError；入参文件缺失抛 FileNotFoundError。
    """
    bundle = Path(bundle)
    root_pom = Path(root_pom)
    public_key = Path(public_key)
    output_dir = Path(output_dir)
    _validate_release_scalars(
        product, release_tag, release_sha, source_repo, version, central_plugin_version
    )
    for label, path in (("bundle", bundle), ("root_pom", root_pom), ("public_key", public_key)):
        if not path.is_file():
            raise FileNotFoundError(f"{label} not found: {path}")
    if output_dir.exists():
        if not output_dir.is_dir():
            raise ValueError(f"output_dir exists and is not a directory: {output_dir}")
        if any(output_dir.iterdir()):
            raise ValueError(f"output_dir is not empty: {output_dir}")

    root_project = _parse_pom(root_pom)
    root_group_id = _required_child_text(root_project, "groupId", root_pom)
    root_artifact_id = _required_child_text(root_project, "artifactId", root_pom)
    root_packaging = _child_text(root_project, "packaging") or "jar"
    if root_packaging not in _PACKAGING_WHITELIST:
        raise ValueError(
            f"unsupported root packaging {root_packaging!r} in {root_pom}; "
            "this tool only derives release scope for pom and jar modules"
        )
    excluded, declared_plugin_version = _resolve_central_plugin_effective(root_project)
    if declared_plugin_version is None:
        raise ValueError(
            f"root POM {root_pom} declares {_CENTRAL_PLUGIN_GROUP_ID}:"
            f"{_CENTRAL_PLUGIN_ARTIFACT_ID} without a <version>"
        )
    if declared_plugin_version != central_plugin_version:
        raise ValueError(
            f"central_plugin_version {central_plugin_version!r} does not match "
            f"root POM declared version {declared_plugin_version!r}"
        )
    modules = parse_reactor(root_pom)

    candidates = [(root_group_id, root_artifact_id, root_packaging, False)]
    for artifact_id in sorted(modules):
        info = modules[artifact_id]
        module_pom_path = root_pom.parent / info.module_dir / "pom.xml"
        group_id = _child_text(_parse_pom(module_pom_path), "groupId") or root_group_id
        candidates.append((group_id, artifact_id, info.packaging, info.attach_test_jar))

    expected: set[str] = set()
    allowed: set[str] = set()
    for group_id, artifact_id, packaging, attach_test_jar in candidates:
        if artifact_id in excluded:
            continue
        for artifact_file in _artifact_file_paths(
            group_id, artifact_id, version, packaging, attach_test_jar
        ):
            validate_relative_path(artifact_file)
            companions = (
                artifact_file,
                f"{artifact_file}.asc",
                f"{artifact_file}.md5",
                f"{artifact_file}.sha1",
            )
            expected.update(companions)
            # sha256/sha512 是真实 bundle 会多带的伴生文件：允许出现，出现即校验。
            allowed.update(
                companions
                + (f"{artifact_file}.sha256", f"{artifact_file}.sha512")
            )

    contents = _read_bundle(bundle)
    _verify_provided_checksums(contents)

    problems: list[str] = []
    missing = sorted(expected - contents.keys())
    extra = sorted(contents.keys() - allowed)
    if missing:
        problems.append("missing expected files: " + ", ".join(missing))
    if extra:
        problems.append("unexpected files: " + ", ".join(extra))
    if problems:
        raise ValueError("; ".join(problems))

    signature_paths = sorted(path for path in contents if path.endswith(".asc"))
    output_dir.parent.mkdir(parents=True, exist_ok=True)
    workspace = Path(tempfile.mkdtemp(prefix=".prepare-pages-", dir=output_dir.parent))
    try:
        gpg_home = workspace / "gpg-home"
        gpg_home.mkdir(mode=0o700)
        staging = workspace / "staging"
        repo_dir = staging / "repo"
        for path, data in contents.items():
            target = repo_dir / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        verify_signatures(gpg_home, public_key, repo_dir, signature_paths)
        manifest = ReleaseManifest(
            schema_version=1,
            product=product,
            source_repo=source_repo,
            release_tag=release_tag,
            release_sha=release_sha,
            central_plugin_version=central_plugin_version,
            entries=tuple(
                BundleEntry(path=path, sha256=hashlib.sha256(data).hexdigest())
                for path, data in sorted(contents.items())
            ),
        )
        save_manifest(staging / "release-manifest.json", manifest.to_dict())
        os.rename(staging, output_dir)
        return output_dir
    finally:
        if workspace.exists():
            try:
                shutil.rmtree(workspace)
            except OSError as error:
                logger.warning(
                    "[prepare-pages] failed to clean up temporary workspace %s: %s",
                    workspace,
                    error,
                )


# ---------------------------------------------------------------------------
# maven-metadata.xml 重建与 checksum 写入（Pages 构件仓）。
# ---------------------------------------------------------------------------

logger = logging.getLogger(__name__)


def write_checksums(
    path: Path, algorithms: tuple[str, ...] = _CHECKSUM_KINDS
) -> list[Path]:
    """为文件写入 ``<path>.<algorithm>`` 校验和伴生文件（已存在则覆盖）。

    伴生文件内容为小写十六进制摘要（与 Central bundle 的伴生文件形态一致）。
    先对全部算法算好摘要再落盘，任何一个算法名不支持（hashlib 抛 ValueError）
    都不会写出部分伴生文件。
    """
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(f"checksum target not found: {path}")
    data = path.read_bytes()
    digests = [
        hashlib.new(algorithm, data, usedforsecurity=False).hexdigest()
        for algorithm in algorithms
    ]
    checksum_paths: list[Path] = []
    for algorithm, digest in zip(algorithms, digests):
        sidecar = path.parent / f"{path.name}.{algorithm}"
        sidecar.write_text(digest, encoding="ascii")
        checksum_paths.append(sidecar)
    return checksum_paths


def _render_maven_metadata(
    group_id: str, artifact_id: str, versions: list[str], last_updated: str
) -> bytes:
    """渲染 artifact 级 maven-metadata.xml（UTF-8、两空格缩进、带 XML 声明）。

    ``versions`` 必须已按升序排好，``<latest>``/``<release>`` 取最高版本。
    元素顺序（latest/release/versions/lastUpdated）与 Maven 中央仓的
    maven-metadata.xml 一致；Maven 的 metadata 解析按元素名分发，不依赖顺序。
    """
    root = ET.Element("metadata")
    ET.SubElement(root, "groupId").text = group_id
    ET.SubElement(root, "artifactId").text = artifact_id
    versioning = ET.SubElement(root, "versioning")
    ET.SubElement(versioning, "latest").text = versions[-1]
    ET.SubElement(versioning, "release").text = versions[-1]
    versions_element = ET.SubElement(versioning, "versions")
    for version in versions:
        ET.SubElement(versions_element, "version").text = version
    ET.SubElement(versioning, "lastUpdated").text = last_updated
    ET.indent(root, space="  ")
    body = ET.tostring(root, encoding="unicode")
    return f'<?xml version="1.0" encoding="UTF-8"?>\n{body}\n'.encode("utf-8")


def _rebuild_metadata_detailed(
    repo: Path, product: str
) -> tuple[list[Path], dict[tuple[str, str], list[str]]]:
    """rebuild_metadata 的内部实现：同时返回 (写入文件列表, 被剔除版本及原因映射)。"""
    repo = Path(repo)
    if not isinstance(product, str) or product not in PRODUCTS:
        raise ValueError(f"unsupported product: {product!r}")
    if not repo.exists():
        raise FileNotFoundError(f"repo not found: {repo}")
    if not repo.is_dir():
        raise NotADirectoryError(f"repo is not a directory: {repo}")

    manifests_dir = repo / "manifests" / product
    # (artifact 目录相对路径, version) -> [(entry 相对路径, 期望 sha256), ...]
    gav_entries: dict[tuple[str, str], list[tuple[str, str]]] = {}
    if manifests_dir.is_dir():
        for manifest_path in sorted(manifests_dir.glob("*.json")):
            manifest = load_manifest(manifest_path)
            manifest_product = str(manifest["product"])
            if manifest_product != product:
                # 目录与内容双保险：手改/误放会把别的产品的版本混进本产品的
                # <versions>，放行就是静默污染消费方解析结果。
                raise ValueError(
                    f"manifest {manifest_path} declares product {manifest_product!r}, "
                    f"but it was found under manifests/{product!r}"
                )
            release_tag = str(manifest["release_tag"])
            if manifest_path.name != f"{release_tag}.json":
                raise ValueError(
                    f"manifest file name {manifest_path.name!r} does not match "
                    f"release_tag {release_tag!r}; expected {release_tag}.json"
                )
            version = release_tag[1:]
            for entry in manifest["entries"]:
                entry_path = PurePosixPath(str(entry["path"]))
                if entry_path.parent.name != version:
                    raise ValueError(
                        f"manifest {manifest_path.name!r} entry {entry['path']!r} "
                        f"does not belong to release version {version!r}"
                    )
                artifact_dir = entry_path.parent.parent
                if len(artifact_dir.parts) < 2:
                    raise ValueError(
                        f"manifest entry {entry['path']!r} does not follow the "
                        "<groupId path>/<artifactId>/<version> repository layout"
                    )
                gav_entries.setdefault((artifact_dir.as_posix(), version), []).append(
                    (str(entry["path"]), str(entry["sha256"]))
                )
    if not gav_entries:
        logger.info(
            "[rebuild-metadata] product=%s: no version data derived from %s, "
            "nothing to rebuild",
            product,
            manifests_dir,
        )
        return [], {}

    versions_by_artifact: dict[str, dict[str, list[tuple[str, str]]]] = {}
    for (artifact_dir, version), entries in gav_entries.items():
        versions_by_artifact.setdefault(artifact_dir, {})[version] = entries

    modified: list[Path] = []
    excluded: dict[tuple[str, str], list[str]] = {}
    for artifact_dir in sorted(versions_by_artifact):
        artifact_id = artifact_dir.split("/")[-1]
        valid_versions: list[str] = []
        for version, entries in versions_by_artifact[artifact_dir].items():
            problems: list[str] = []
            registered_paths = {relative_path for relative_path, _ in entries}
            expected_pom = f"{artifact_dir}/{version}/{artifact_id}-{version}.pom"
            if expected_pom not in registered_paths:
                problems.append(f"{expected_pom} (missing required .pom in manifest)")
            if not any(path.endswith(".asc") for path in registered_paths):
                problems.append(
                    f"{artifact_dir}/{version} (missing required .asc in manifest)"
                )
            else:
                for path in sorted(registered_paths):
                    if (
                        path.endswith((".pom", ".jar"))
                        and f"{path}.asc" not in registered_paths
                    ):
                        problems.append(
                            f"{path}.asc (missing required .asc in manifest)"
                        )
            for relative_path, expected_sha256 in entries:
                file_path = repo / relative_path
                if not file_path.is_file():
                    problems.append(f"{relative_path} (missing)")
                elif sha256_file(file_path) != expected_sha256:
                    problems.append(f"{relative_path} (sha256 mismatch)")
            if problems:
                excluded[(artifact_dir, version)] = problems
                logger.warning(
                    "[rebuild-metadata] product=%s artifact=%s: version %s excluded "
                    "from maven-metadata.xml: %s",
                    product,
                    artifact_dir,
                    version,
                    "; ".join(problems),
                )
            else:
                valid_versions.append(version)
        if not valid_versions:
            logger.warning(
                "[rebuild-metadata] product=%s artifact=%s: no version passed file "
                "verification, maven-metadata.xml not written",
                product,
                artifact_dir,
            )
            continue
        ordered = sorted(valid_versions, key=cmp_to_key(compare_maven_versions))
        parts = artifact_dir.split("/")
        group_id = ".".join(parts[:-1])
        metadata_path = repo / artifact_dir / "maven-metadata.xml"
        metadata_path.write_bytes(
            _render_maven_metadata(
                group_id,
                artifact_id,
                ordered,
                datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S"),
            )
        )
        logger.info(
            "[rebuild-metadata] product=%s wrote %s (versions=%s)",
            product,
            metadata_path,
            ", ".join(ordered),
        )
        modified.append(metadata_path)
        modified.extend(write_checksums(metadata_path))
    return sorted(modified), excluded


def rebuild_metadata(repo: Path, product: str) -> list[Path]:
    """按 ``manifests/<product>/*.json`` 重建所有受影响 artifact 的 maven-metadata.xml。

    ``repo`` 是构件仓根（``com/`` GAV 树与 ``manifests/`` 清单目录的公共父目录）。
    版本来源仅为该产品的发布清单——磁盘上有目录但没有清单的版本不计入；每份
    manifest 必须能通过 Task 1 校验，manifest 的 product 字段必须与入参 product
    一致，文件名必须与 release_tag 一致（发布时以
    ``manifests/<product>/<release_tag>.json`` 落盘），entry 路径的版本段必须与
    release_tag 一致，任一不满足即 fail-fast。

    纳入规则：对每个 (artifact, version)，manifest 必须登记该版本的 ``.pom`` 与
    对应 ``.asc`` 签名（无 ``.pom`` 或缺 ``.asc`` 视为不完整），且对应 GAV 目录登记的
    全部 entry 必须在磁盘上存在且 SHA-256 匹配；任一不满足时，该版本不计入该
    artifact 的 metadata，并以 WARNING 列出版本与问题文件，不静默忽略。有效版本
    按 Maven ComparableVersion 规则升序排列，``<latest>`` 与 ``<release>`` 取最高
    版本，``<lastUpdated>`` 用 UTC ``yyyyMMddHHmmss``。metadata 写完后调用
    write_checksums 覆盖其全部 checksum。artifact 的有效版本为空时不写它的
    metadata（同样 WARNING 留痕）。本期不生成 group 级 plugin-prefix metadata。

    返回全部被写入的文件（metadata + checksum 伴生文件，按路径排序），供提交前
    再次校验；没有任何可写入内容时返回空列表。

    异常约定：product 不合法或清单不一致抛 ValueError；repo 不存在抛
    FileNotFoundError，不是目录抛 NotADirectoryError。
    """
    modified, _ = _rebuild_metadata_detailed(repo, product)
    return modified


# ---------------------------------------------------------------------------
# Pages 不可变合并、普通 push 与 non-fast-forward 重试（Task 5）。
# ---------------------------------------------------------------------------

# push 被 git 拒绝且原因属于「远端领先」家族的输出标记。git 对这类拒绝有两种措辞：
# 远端 tip 本地还没有时输出 ``(fetch first)``，远端 tip 已在本地但不是新提交的祖先
# 时输出 ``(non-fast-forward)``；``(stale info)`` 是本地远端跟踪信息陈旧时的第三种。
# 三者的修复动作都是 fetch 最新树后重试，与普通失败（凭证/网络/远端不存在）不同。
_PUSH_REJECTION_MARKERS = ("(non-fast-forward)", "(fetch first)", "(stale info)")
_GIT_TIMEOUT_SECONDS = 600
# 发布 commit 的固定身份：无 user.name/user.email 的环境（干净 CI runner）commit
# 也能成功，且发布历史在构件仓里可归因到同一个机器人身份。
_GIT_COMMIT_IDENTITY = (
    "-c",
    "user.name=wxcount-ci",
    "-c",
    "user.email=github-actions[bot]@users.noreply.github.com",
)


def _git_failure(command: str, cwd: Path, result: subprocess.CompletedProcess[str]) -> str:
    """把一次失败的 git 调用渲染成保留完整 stdout/stderr 的错误文本（不静默吞错）。"""
    return (
        f"git {command} in {cwd} failed with exit code {result.returncode}\n"
        f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )


def _run_git(
    cwd: Path, *args: str, check: bool = True, timeout: int = _GIT_TIMEOUT_SECONDS
) -> subprocess.CompletedProcess[str]:
    """运行 git 子进程（``git -C <cwd> <args>``）。

    全部参数以独立 argv 元素传递（无 shell、无拼接注入面）；``publish_pages`` 入口
    拒绝 ``-`` 开头的 remote/branch，拼接参数（``HEAD:<branch>`` 等）不会被解析成
    git 选项。``check=True`` 时失败抛 RuntimeError 并保留完整 stdout/stderr；
    ``check=False`` 由调用方自行检查 ``returncode``（push 需要区分拒绝原因）。
    环境钉 ``LC_ALL=C``：git 的拒绝/错误输出强制英文，push 拒绝标记的字符串匹配
    不随 runner 的 locale 漂移；其余环境变量原样继承。
    """
    try:
        result = subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=dict(os.environ, LC_ALL="C"),
        )
    except subprocess.SubprocessError as error:
        raise RuntimeError(f"git {' '.join(args)} in {cwd} failed: {error}") from error
    if check and result.returncode != 0:
        raise RuntimeError(_git_failure(" ".join(args), cwd, result))
    return result


def _is_remote_ahead_rejection(result: subprocess.CompletedProcess[str]) -> bool:
    """判断一次失败的 push 是否属于「远端领先」家族（可 fetch 后重试）。"""
    combined = f"{result.stdout}\n{result.stderr}"
    return any(marker in combined for marker in _PUSH_REJECTION_MARKERS)


def _assert_clean_worktree(repo: Path, branch: str) -> None:
    """发布只允许在干净的指定分支 worktree 上进行；任何不符都 fail-fast。

    bare 仓（``rev-parse --is-inside-work-tree`` 输出 false）、当前分支不符、
    工作区有任何未提交/未跟踪改动都拒绝发布。
    """
    repo = Path(repo)
    if not repo.is_dir():
        raise NotADirectoryError(f"repo not found: {repo}")
    inside = _run_git(repo, "rev-parse", "--is-inside-work-tree").stdout.strip()
    if inside != "true":
        raise RuntimeError(
            f"repo is not inside a git work tree (bare repository?): {repo}"
        )
    current_branch = _run_git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    if current_branch != branch:
        raise RuntimeError(
            f"repo must be on branch {branch!r}, current branch is {current_branch!r}"
        )
    status = _run_git(repo, "status", "--porcelain").stdout
    if status.strip():
        raise RuntimeError(
            f"repo working tree is not clean; commit or clean it before publishing:\n{status}"
        )


def _reject_existing_targets(
    repo: Path, manifest: dict[str, object], product: str, release_tag: str
) -> None:
    """不可变冲突检查：任一目标已存在（无论完整还是部分）都抛 PublishConflict。

    目标集合 = ``manifests/<product>/<release_tag>.json`` + manifest 登记的每个
    entry 所属的 GAV 版本目录。不得合并补写。
    """
    targets = {f"manifests/{product}/{release_tag}.json"}
    for entry in manifest["entries"]:
        targets.add(PurePosixPath(str(entry["path"])).parent.as_posix())
    conflicts = sorted(
        target
        for target in targets
        if (repo / target).exists() or (repo / target).is_symlink()
    )
    if conflicts:
        details = "\n".join(f"  {target}" for target in conflicts)
        raise PublishConflict(
            "immutable publish conflict: target(s) already exist in the "
            "repository, merging into existing releases is not allowed:\n"
            f"{details}"
        )


def _assert_staging_matches_manifest(staging: Path, manifest: dict[str, object]) -> None:
    """staging 文件集合与 manifest entries 双向差集校验，一次列全两侧问题。

    prepare_pages 的产物里两者严格一致；这里在复制前再核对一次，防止 staging 里
    混进 manifest 未登记的文件（会被静默带进 Pages 构件仓）或 manifest 登记了
    staging 里不存在的文件（复制后 checksum 校验虽会兜住缺文件，但报错滞后且
    看不到「多出来」的方向）。任一方向非空即 ValueError。
    """
    staging = Path(staging)
    staged = {
        path.relative_to(staging).as_posix()
        for path in staging.rglob("*")
        if path.is_file()
    }
    registered = {str(entry["path"]) for entry in manifest["entries"]}
    missing = sorted(registered - staged)
    extra = sorted(staged - registered)
    if missing or extra:
        problems: list[str] = []
        if missing:
            problems.append(
                "manifest entries missing from staging: " + ", ".join(missing)
            )
        if extra:
            problems.append(
                "staging files not registered in the manifest: " + ", ".join(extra)
            )
        raise ValueError("; ".join(problems))


def _checksum_kind(path_text: str) -> str | None:
    """文件名以哪个 checksum 算法伴生后缀结尾（``x.pom.sha256`` → ``sha256``）。"""
    for kind in _CHECKSUM_KINDS:
        suffix = f".{kind}"
        if path_text.endswith(suffix):
            return kind
    return None


def _sidecar_problem(sidecar: Path, kind: str, relative: str) -> str | None:
    """校验一个 checksum 伴生文件；返回问题描述（None = 通过）。"""
    if not sidecar.is_file():
        return f"{relative} (missing)"
    try:
        raw = sidecar.read_text(encoding="utf-8")
    except UnicodeDecodeError as error:
        return f"{relative} (not valid UTF-8: {error})"
    parts = raw.split()
    if not parts:
        return f"{relative} (empty)"
    target = sidecar.parent / sidecar.name[: -len(kind) - 1]
    if not target.is_file():
        return f"{relative} (checksum target {target.name} missing)"
    declared = parts[0].lower()
    actual = hashlib.new(kind, target.read_bytes(), usedforsecurity=False).hexdigest()
    if declared != actual:
        return f"{relative} (declares {declared}, actual {actual})"
    return None


def _verify_release_checksums(
    repo: Path, manifest: dict[str, object], rebuilt: list[Path]
) -> None:
    """提交前校验全部变更文件的 checksum（重写 metadata 之后、commit 之前），一次列全问题。

    - manifest 登记的每个 entry（含 checksum 伴生文件本身）：落盘文件的 SHA-256 与登记值一致；
    - 全部 checksum 伴生文件（staging 带来的构件伴生 + rebuild_metadata 重写的
      metadata 伴生）：声明摘要与目标文件实际摘要一致。
    """
    repo = Path(repo)
    problems: list[str] = []
    for entry in manifest["entries"]:
        relative = str(entry["path"])
        path = repo / relative
        if not path.is_file():
            problems.append(f"{relative} (missing)")
            continue
        if sha256_file(path) != str(entry["sha256"]):
            problems.append(f"{relative} (sha256 mismatch)")
        kind = _checksum_kind(relative)
        if kind is not None:
            problem = _sidecar_problem(path, kind, relative)
            if problem:
                problems.append(problem)
    for sidecar in rebuilt:
        kind = _checksum_kind(sidecar.name)
        if kind is None:
            continue
        problem = _sidecar_problem(
            sidecar, kind, sidecar.relative_to(repo).as_posix()
        )
        if problem:
            problems.append(problem)
    if problems:
        details = "\n".join(f"  {problem}" for problem in problems)
        raise ValueError(f"checksum verification failed before commit:\n{details}")


def publish_pages(
    repo: Path,
    staging: Path,
    manifest_path: Path,
    product: str,
    release_tag: str,
    remote: str = "origin",
    branch: str = "master",
    max_retries: int = 3,
) -> str:
    """把已验证的 staging 不可变合并进 Pages 构件仓并普通推送，返回推送的 commit SHA。

    流程（fetch 最新树 → 不可变冲突检查 → 无 --delete 合并 → 重建 metadata 与
    checksum 校验 → commit → 普通 push → 远端 SHA 确认 → 容量监控日志）：

    1. 校验 repo 是当前分支为 ``branch`` 的干净 Git worktree；
    2. ``git fetch <remote> <branch>`` + ``git checkout -B <branch> FETCH_HEAD``
       取最新远端树（checkout -B 同时丢弃上一轮尝试提交的本地文件——远端树上没有
       的已跟踪文件会被移除，工作区回到干净态）；
    3. 冲突检查：``manifests/<product>/<release_tag>.json`` 与 manifest 登记的每个
       GAV 版本目录任一已存在（无论完整还是部分）→ 抛 PublishConflict 列出全部
       路径，不得合并补写；每一轮重试都在最新树上重查；
    4. 先核对 staging 文件集合与 manifest entries 双向一致（多出或缺少任一方向都
       ValueError 一次列全，未登记文件不得混进构件仓、worktree 保持干净），通过后
       再复制 staging 全部文件与 manifest（等价 rsync 无 --delete，不删除目标树
       其他文件）；
    5. rebuild_metadata 重建受影响 artifact 的 maven-metadata.xml 与四类 checksum，
       校验全部变更文件（所有 entry 含 checksum 伴生自身的 SHA-256 + 全部 checksum
       伴生文件的声明摘要），并断言本次 manifest 的全部 artifact 版本均未被排除出
       metadata（被排除即 ValueError 终止）；
    6. ``git add -A`` + commit，message 记录 product、release_tag、release_sha、
       source_repo 与 staging manifest 的 SHA-256；commit 身份钉
       ``wxcount-ci <github-actions[bot]@users.noreply.github.com>``，无全局
       git 身份的环境也能提交；
    7. 普通 ``git push <remote> HEAD:<branch>``，永不使用任何 force 形态参数；被
       「远端领先」家族拒绝（``(non-fast-forward)``/``(fetch first)``/
       ``(stale info)``）时回到第 2 步，最多重试 ``max_retries`` 次（首次 push +
       最多 max_retries 次重试），耗尽抛 RuntimeError；
    8. push 成功后 ``git ls-remote`` 核对远端 SHA 等于本地 commit；确认日志之后
       把目标树大小（``du -sh .``）与对象库统计（``git count-objects -vH``）写入
       日志，供 Pages 1GB 配额与历史膨胀监控——两者都是诊断性质，失败降级为
       WARNING 留痕，不抛错、不掩盖发布成功。

    异常约定：入参/manifest 不合法抛 ValueError/FileNotFoundError/
    NotADirectoryError；repo 不是干净 worktree、git 失败、远端 SHA 不符抛
    RuntimeError（保留 git stdout/stderr，不静默吞错）；目标已存在抛
    PublishConflict。
    """
    repo = Path(repo)
    staging = Path(staging)
    manifest_path = Path(manifest_path)
    if remote.startswith("-") or branch.startswith("-"):
        raise ValueError("remote and branch must not look like command line options")
    if not isinstance(max_retries, int) or isinstance(max_retries, bool) or max_retries < 0:
        raise ValueError("max_retries must be a non-negative integer")
    manifest = load_manifest(manifest_path)
    if manifest["product"] != product:
        raise ValueError(
            f"manifest declares product {manifest['product']!r}, "
            f"but product={product!r} was requested"
        )
    if manifest["release_tag"] != release_tag:
        raise ValueError(
            f"manifest declares release_tag {manifest['release_tag']!r}, "
            f"but release_tag={release_tag!r} was requested"
        )
    if not manifest["entries"]:
        raise ValueError(
            f"release manifest {manifest_path} registers no entries; nothing to publish"
        )
    if not staging.is_dir():
        raise NotADirectoryError(f"staging not found: {staging}")
    _assert_clean_worktree(repo, branch)

    release_version = release_tag[1:]
    manifest_sha256 = sha256_file(manifest_path)
    commit_message = (
        f"publish {product} {release_tag}\n"
        "\n"
        f"product: {product}\n"
        f"source_repo: {manifest['source_repo']}\n"
        f"release_tag: {release_tag}\n"
        f"release_sha: {manifest['release_sha']}\n"
        f"manifest_sha256: {manifest_sha256}\n"
    )

    commit_sha = ""
    for attempt in range(1 + max_retries):
        _run_git(repo, "fetch", remote, branch)
        _run_git(repo, "checkout", "-B", branch, "FETCH_HEAD")
        _reject_existing_targets(repo, manifest, product, release_tag)
        _assert_staging_matches_manifest(staging, manifest)
        shutil.copytree(staging, repo, dirs_exist_ok=True)
        published_manifest = repo / "manifests" / product / f"{release_tag}.json"
        published_manifest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(manifest_path, published_manifest)
        rebuilt, excluded = _rebuild_metadata_detailed(repo, product)
        _verify_release_checksums(repo, manifest, rebuilt)
        current_artifacts = sorted(
            {
                PurePosixPath(str(entry["path"])).parent.parent.as_posix()
                for entry in manifest["entries"]
            }
        )
        excluded_current = [
            f"{artifact_dir} {release_version}: {'; '.join(excluded[(artifact_dir, release_version)])}"
            for artifact_dir in current_artifacts
            if (artifact_dir, release_version) in excluded
        ]
        if excluded_current:
            details = "\n".join(f"  {item}" for item in excluded_current)
            raise ValueError(
                "current release version was excluded from maven-metadata.xml:\n"
                f"{details}"
            )
        _run_git(repo, "add", "-A")
        _run_git(repo, *_GIT_COMMIT_IDENTITY, "commit", "-m", commit_message)
        commit_sha = _run_git(repo, "rev-parse", "HEAD").stdout.strip()
        push_result = _run_git(repo, "push", remote, f"HEAD:{branch}", check=False)
        if push_result.returncode == 0:
            break
        if not _is_remote_ahead_rejection(push_result):
            raise RuntimeError(
                _git_failure(f"push {remote} HEAD:{branch}", repo, push_result)
            )
        logger.warning(
            "[publish-pages] push of %s %s rejected as non-fast-forward "
            "(attempt %d/%d); retrying on the newest %s/%s tree",
            product,
            release_tag,
            attempt + 1,
            max_retries + 1,
            remote,
            branch,
        )
    else:
        raise RuntimeError(
            f"git push {remote} HEAD:{branch} was rejected as non-fast-forward "
            f"{max_retries + 1} time(s); gave up after {max_retries} retries"
        )

    ls_remote = _run_git(repo, "ls-remote", remote, f"refs/heads/{branch}").stdout.strip()
    if not ls_remote:
        raise RuntimeError(
            f"git ls-remote {remote} refs/heads/{branch} returned nothing; "
            "cannot confirm the pushed commit"
        )
    remote_sha = ls_remote.split()[0]
    if remote_sha != commit_sha:
        raise RuntimeError(
            f"remote {remote} refs/heads/{branch} is at {remote_sha}, which does "
            f"not match the pushed commit {commit_sha}"
        )

    # 发布到此已经成功并确认。之后的容量监控是诊断性质：失败降级为 WARNING
    # 留痕，不抛错——诊断失败不得掩盖发布成功。
    logger.info(
        "[publish-pages] published %s %s at %s (remote %s/%s confirmed)",
        product,
        release_tag,
        commit_sha,
        remote,
        branch,
    )
    try:
        du_result = subprocess.run(
            ["du", "-sh", "."],
            cwd=repo,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
            env=dict(os.environ, LC_ALL="C"),
        )
    except (OSError, subprocess.SubprocessError) as error:
        logger.warning(
            "[publish-pages] du -sh failed in %s, target tree size not reported: %s",
            repo,
            error,
        )
    else:
        if du_result.returncode != 0:
            logger.warning(
                "[publish-pages] du -sh in %s failed with exit code %d, target "
                "tree size not reported: %s",
                repo,
                du_result.returncode,
                du_result.stderr.strip(),
            )
        else:
            logger.info(
                "[publish-pages] target tree size (du -sh .): %s",
                du_result.stdout.strip(),
            )
    try:
        count_objects = _run_git(repo, "count-objects", "-vH").stdout.strip()
    except RuntimeError as error:
        logger.warning(
            "[publish-pages] git count-objects failed, object storage stats not "
            "reported: %s",
            error,
        )
    else:
        logger.info(
            "[publish-pages] object storage (git count-objects -vH):\n%s", count_objects
        )
    return commit_sha


# ---------------------------------------------------------------------------
# Pages 远端匿名验证（Task 6）：发布后的只读端到端校验（manifest/哈希/验签/上线轮询）。
# ---------------------------------------------------------------------------

# 单个文件的下载超时；整体上线等待由 verify_pages 的 timeout_seconds 约束。
_VERIFY_DOWNLOAD_TIMEOUT_SECONDS = 60


def _normalize_pages_base_url(base_url: str) -> str:
    """校验并归一化 Pages base URL：http/https、有主机名、无 query/fragment，去尾部斜杠。

    与 tools.central._normalize_base_url 同一契约；不能模块级 import central
    （central 顶层 import maven_publish，会循环），这里本地实现同一份校验。
    https 强制只发生在 CLI 参数面（_https_base_url），库函数接受 http(s) 供测试
    打本地伺服器。
    """
    if not isinstance(base_url, str) or not base_url:
        raise ValueError("base_url must be a non-empty string")
    parsed = urllib.parse.urlsplit(base_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"base_url must be an http(s) URL: {base_url!r}")
    if parsed.query or parsed.fragment:
        raise ValueError(f"base_url must not carry query or fragment: {base_url!r}")
    return base_url.rstrip("/")


def _fetch_pages_bytes(
    url: str,
    opener: urllib.request.OpenerDirector | None,
    timeout_seconds: int,
) -> bytes:
    """匿名 GET 下载一个 Pages 文件；404 转 FileNotFoundError，其余失败转 RuntimeError。

    ``opener`` 是测试注入点；生产用 ``urllib.request.build_opener()``（跟随重定向，
    与 central 的下载行为一致）。
    """
    director = opener if opener is not None else urllib.request.build_opener()
    request = urllib.request.Request(url, method="GET")
    try:
        with director.open(request, timeout=timeout_seconds) as response:
            return response.read()
    except urllib.error.HTTPError as error:
        if error.code == 404:
            raise FileNotFoundError(f"not found on Pages: {url}") from error
        raise RuntimeError(f"download failed: HTTP {error.code} for {url}") from error
    except (OSError, http.client.HTTPException) as error:
        # 超时（socket.timeout/TimeoutError）是 OSError 子类，一并转 RuntimeError。
        raise RuntimeError(
            f"download failed due to a network error for {url}: {error}"
        ) from error


def _verify_pages_metadata(
    base_url: str,
    contents: dict[str, bytes],
    release_version: str,
    opener: urllib.request.OpenerDirector | None,
) -> list[str]:
    """下载并校验每个受影响 artifact 的 maven-metadata.xml 及其四类 checksum 伴生。

    要求：maven-metadata.xml 存在、XML 合法且 groupId/artifactId 与路径匹配、
    ``<versioning><versions>`` 包含本次 ``release_version``、四类 checksum 伴生
    （md5/sha1/sha256/sha512）均存在且声明摘要与 metadata 字节一致。
    返回按路径排序的已校验 metadata 相对路径列表。
    """
    artifact_dirs: set[str] = set()
    for path in contents:
        entry_path = PurePosixPath(path)
        if entry_path.parent.name != release_version:
            raise ValueError(
                f"manifest entry {path!r} does not belong to release version "
                f"{release_version!r}"
            )
        artifact_dir = entry_path.parent.parent
        if len(artifact_dir.parts) < 2:
            raise ValueError(
                f"manifest entry {path!r} does not follow the "
                "<groupId path>/<artifactId>/<version> repository layout"
            )
        artifact_dirs.add(artifact_dir.as_posix())

    verified_metadata: list[str] = []
    for artifact_dir in sorted(artifact_dirs):
        metadata_rel = f"{artifact_dir}/maven-metadata.xml"
        metadata_bytes = _fetch_pages_bytes(
            f"{base_url}/{urllib.parse.quote(metadata_rel)}",
            opener,
            _VERIFY_DOWNLOAD_TIMEOUT_SECONDS,
        )
        try:
            root = ET.fromstring(metadata_bytes)
        except ET.ParseError as error:
            raise ValueError(f"invalid XML in {metadata_rel}: {error}") from error
        parts = artifact_dir.split("/")
        expected_group = ".".join(parts[:-1])
        expected_artifact = parts[-1]
        actual_group = _child_text(root, "groupId")
        actual_artifact = _child_text(root, "artifactId")
        if actual_group != expected_group or actual_artifact != expected_artifact:
            raise ValueError(
                f"{metadata_rel} coordinates {actual_group}:{actual_artifact} "
                f"do not match path {expected_group}:{expected_artifact}"
            )
        listed_versions = [
            node.text.strip()
            for node in root.findall("versioning/versions/version")
            if node.text and node.text.strip()
        ]
        if release_version not in listed_versions:
            raise ValueError(
                f"{metadata_rel} <versions> does not contain release version "
                f"{release_version!r} (found: {listed_versions!r})"
            )
        metadata_files: dict[str, bytes] = {metadata_rel: metadata_bytes}
        for kind in _CHECKSUM_KINDS:
            sidecar_rel = f"{metadata_rel}.{kind}"
            metadata_files[sidecar_rel] = _fetch_pages_bytes(
                f"{base_url}/{urllib.parse.quote(sidecar_rel)}",
                opener,
                _VERIFY_DOWNLOAD_TIMEOUT_SECONDS,
            )
        _verify_provided_checksums(metadata_files)
        verified_metadata.append(metadata_rel)
    return verified_metadata


def verify_pages(
    base_url: str,
    product: str,
    release_tag: str,
    release_sha: str,
    public_key: Path,
    timeout_seconds: int = 180,
    *,
    opener: urllib.request.OpenerDirector | None = None,
    poll_seconds: float = 5,
) -> dict[str, object]:
    """匿名只读验证某产品某版本在 Pages 上已发布且完好，返回验证摘要。

    流程：轮询 manifest URL（404 = Pages 部署尚未完成，重试；默认上限 180 秒、
    间隔 5 秒，耗尽抛 TimeoutError）→ schema 校验 + product/release_tag/
    release_sha 三字段与参数等值比对 → 逐 entry 下载并核对 SHA-256 → 重算全部
    checksum 伴生文件的声明摘要 → 断言每个 POM/JAR 都有对应 .asc 并将全部内容
    写入临时目录做 GPG 验签（verify_signatures，与 prepare_pages/rebuild-central
    共用同一实现）→ 下载并校验全部受影响 artifact 的 maven-metadata.xml 及其四类
    checksum 伴生、确认 ``<versions>`` 含本次发布版本。只读：不申请写凭证、
    不推送、不修改构件仓。匿名 Maven/Gradle 消费验证归属 workflow 层，不在本函数。
    ``opener``/``poll_seconds`` 是测试注入点，生产调用全部用默认值。

    轮询只针对「manifest 还没上线」：manifest 已上线之后 entry/metadata 404、或任一
    hash/checksum/签名不符都立即失败——manifest、entries 与 metadata 同一次 commit
    进入 Pages，manifest 在而其余文件缺是发布不完整，重试没有意义。entries 为空的
    manifest（schema 允许）同样拒绝：空清单没有任何已发布内容可验证。

    返回 dict：product/release_tag/release_sha（与参数一致）、manifest_url、
    entries（全部已验证 entry 的相对路径，升序）。

    异常约定：入参不合法抛 ValueError；manifest/entry/metadata 缺失抛
    FileNotFoundError；manifest 未在超时前上线抛 TimeoutError（消息含 manifest URL，
    异常对象带 ``manifest_url`` 属性）；hash/checksum/metadata/签名问题抛 ValueError；
    gpg 缺失或公钥导入失败抛 RuntimeError。
    """
    base_url = _normalize_pages_base_url(base_url)
    if not isinstance(product, str) or product not in PRODUCTS:
        raise ValueError(f"unsupported product: {product!r}")
    if not isinstance(release_tag, str) or not _RELEASE_TAG_RE.fullmatch(release_tag):
        raise ValueError(
            f"release_tag must be vX.Y.Z without suffixes or leading zeros: {release_tag!r}"
        )
    if not isinstance(release_sha, str) or not _RELEASE_SHA_RE.fullmatch(release_sha):
        raise ValueError("release_sha must be 40 lowercase hexadecimal characters")
    if (
        not isinstance(timeout_seconds, int)
        or isinstance(timeout_seconds, bool)
        or timeout_seconds <= 0
    ):
        raise ValueError("timeout_seconds must be a positive integer")
    if (
        not isinstance(poll_seconds, (int, float))
        or isinstance(poll_seconds, bool)
        or poll_seconds <= 0
    ):
        raise ValueError("poll_seconds must be a positive number")
    public_key = Path(public_key)
    if not public_key.is_file():
        raise FileNotFoundError(f"public_key not found: {public_key}")

    manifest_url = f"{base_url}/manifests/{product}/{release_tag}.json"
    deadline = time.monotonic() + timeout_seconds
    while True:
        try:
            raw = _fetch_pages_bytes(
                manifest_url, opener, _VERIFY_DOWNLOAD_TIMEOUT_SECONDS
            )
            break
        except FileNotFoundError:
            # 404 = 该版本还没出现在 Pages 上（部署进行中或未发布），按轮询处理；
            # 其余 HTTP/网络错误由 _fetch_pages_bytes 直接 RuntimeError，不重试。
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                error = TimeoutError(
                    f"release manifest is still not online after {timeout_seconds}s: "
                    f"{manifest_url}; the Pages deployment may still be in progress "
                    "or the release was never published"
                )
                error.manifest_url = manifest_url
                raise error
            logger.info(
                "[verify-pages] manifest not online yet, retrying in %.1fs "
                "(%.1fs left): %s",
                min(poll_seconds, remaining),
                remaining,
                manifest_url,
            )
            time.sleep(min(poll_seconds, remaining))

    with tempfile.TemporaryDirectory(prefix=".verify-pages-manifest-") as tmp:
        manifest_path = Path(tmp) / "release-manifest.json"
        manifest_path.write_bytes(raw)
        manifest = load_manifest(manifest_path)
    for field, expected in (
        ("product", product),
        ("release_tag", release_tag),
        ("release_sha", release_sha),
    ):
        actual = manifest[field]
        if actual != expected:
            raise ValueError(
                f"manifest {field} mismatch: manifest has {actual!r}, "
                f"request expects {expected!r}"
            )
    if not manifest["entries"]:
        raise ValueError(
            f"release manifest {manifest_url} registers no entries; nothing to verify"
        )

    contents: dict[str, bytes] = {}
    for entry in manifest["entries"]:
        path = validate_relative_path(str(entry["path"]))
        data = _fetch_pages_bytes(
            f"{base_url}/{urllib.parse.quote(path)}",
            opener,
            _VERIFY_DOWNLOAD_TIMEOUT_SECONDS,
        )
        digest = hashlib.sha256(data).hexdigest()
        if digest != entry["sha256"]:
            raise ValueError(
                f"downloaded {path} sha256 {digest} != manifest {entry['sha256']}"
            )
        contents[path] = data

    _verify_provided_checksums(contents)
    signature_paths = assert_artifact_signatures_present(contents)
    with tempfile.TemporaryDirectory(prefix=".verify-pages-") as tmp:
        workspace = Path(tmp)
        gpg_home = workspace / "gpg-home"
        gpg_home.mkdir(mode=0o700)
        repo_dir = workspace / "repo"
        for path, data in contents.items():
            target = repo_dir / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        verify_signatures(gpg_home, public_key, repo_dir, signature_paths)

    verified_metadata = _verify_pages_metadata(
        base_url, contents, release_tag[1:], opener
    )

    logger.info(
        "[verify-pages] verified %s %s on %s: %d entries, %d signatures, "
        "%d metadata files all valid",
        product,
        release_tag,
        base_url,
        len(contents),
        len(signature_paths),
        len(verified_metadata),
    )
    return {
        "product": product,
        "release_tag": release_tag,
        "release_sha": release_sha,
        "manifest_url": manifest_url,
        "entries": sorted(contents),
    }


# ---------------------------------------------------------------------------
# 公开构建 settings、上游坐标预检与发布顺序图（Task 3A）。
#
# 源仓 workflow 用 write-public-settings 生成的 settings（只含 Pages 与 Central）
# 做公开构建，构建前用 check-upstreams 预检上游内部构件已公开可用；多产品同批
# 发布前用 check-release-order 从真实 tag 读 POM 建产品依赖图，保证发布顺序无环。
# ---------------------------------------------------------------------------

_PUBLIC_SETTINGS_PAGES_REPOSITORY_ID = "wxcount-maven"
_PUBLIC_SETTINGS_PAGES_URL = "https://qiangyt.github.io/maven/"
_PUBLIC_SETTINGS_CENTRAL_URL = "https://repo.maven.apache.org/maven2"

# 内部构件坐标空间：本发布体系只把 groupId=com.wxcount 的构件当「内部上游」。
# wxcount-iam 自有坐标（com.wxcount.iam:*）是公开面自己的命名空间，不算上游。
_INTERNAL_GROUP_ID = "com.wxcount"
_MAVEN_CENTRAL_BASE_URL = "https://repo.maven.apache.org/maven2"
_PROBE_TIMEOUT_SECONDS = 30

# 依赖 scope 与运行时发布顺序的关系：compile/runtime（含缺省 compile）参与上游
# 可用性与发布顺序；test 只服务本仓测试编译（如 kailash 插件 driver 对
# wxcount-common-test 的 test 依赖），不构成发布顺序约束（wxcount-framework-test
# 对 kailash 是 compile，仍纳入）；provided/system 不随构件传递。未知 scope 直接
# fail-fast——Maven 自己也构建不了这种 POM。
_INCLUDED_DEPENDENCY_SCOPES = frozenset({"compile", "runtime"})
_EXCLUDED_DEPENDENCY_SCOPES = frozenset({"test", "provided", "system"})

_PUBLIC_SETTINGS_XML = f"""<settings xmlns="http://maven.apache.org/SETTINGS/1.0.0">
  <profiles>
    <profile>
      <id>public-repos</id>
      <repositories>
        <repository>
          <id>{_PUBLIC_SETTINGS_PAGES_REPOSITORY_ID}</id>
          <url>{_PUBLIC_SETTINGS_PAGES_URL}</url>
        </repository>
        <repository>
          <id>central</id>
          <url>{_PUBLIC_SETTINGS_CENTRAL_URL}</url>
        </repository>
      </repositories>
    </profile>
  </profiles>
  <activeProfiles>
    <activeProfile>public-repos</activeProfile>
  </activeProfiles>
</settings>
"""


def write_public_settings(path: Path) -> None:
    """写入只含公开仓库（Pages 构件仓 + Maven Central）的 Maven settings.xml。

    内容固定：一个 ``public-repos`` profile 收录两个仓库并激活；不含 ``<servers>``、
    不含任何内网仓库痕迹（内网坐标一律走上游预检拒绝）。输出路径不可写等 IO
    失败原样上抛（OSError），由 CLI 层转退出码 1。
    """
    Path(path).write_text(_PUBLIC_SETTINGS_XML, encoding="utf-8")


def assert_upstream_versions_available(pins: dict[str, str], available: set[str]) -> None:
    """断言每个内部坐标钉版都在可用集合里；缺失时一次列出全部坐标。

    ``pins`` 是 ``groupId:artifactId`` → 版本；``available`` 是
    ``groupId:artifactId:version`` 坐标集合。任何一个缺失都抛 RuntimeError，且
    错误信息一次性列全（修一轮跑一轮的逐个撞墙体验没有意义）。
    """
    missing = sorted(
        f"{coordinate}:{version}"
        for coordinate, version in pins.items()
        if f"{coordinate}:{version}" not in available
    )
    if missing:
        raise RuntimeError("upstream versions not available: " + ", ".join(missing))


def assert_acyclic_release_graph(graph: dict[str, set[str]]) -> None:
    """对产品依赖图做 DFS 环检测；发现环时把完整环路径写进错误信息。

    ``graph`` 是产品 → 它依赖的产品集合；依赖指向的节点可以不是 graph 的键
    （无出边的汇点）。节点与邻居都按名字排序遍历，保证环路径输出确定性。
    """
    WHITE, GRAY, BLACK = 0, 1, 2
    color: dict[str, int] = {}
    path: list[str] = []

    def visit(node: str) -> None:
        color[node] = GRAY
        path.append(node)
        for neighbor in sorted(graph.get(node, ())):
            state = color.get(neighbor, WHITE)
            if state == GRAY:
                cycle = path[path.index(neighbor):] + [neighbor]
                raise RuntimeError(
                    "release order graph contains a dependency cycle: " + " -> ".join(cycle)
                )
            if state == WHITE:
                visit(neighbor)
        path.pop()
        color[node] = BLACK

    for node in sorted(graph):
        if color.get(node, WHITE) == WHITE:
            visit(node)


def _project_version_text(project: ET.Element) -> str | None:
    """项目自身版本原文（可能仍是 ``${revision}`` 一类属性引用）：优先 ``<version>``，缺省继承 ``<parent>``。"""
    version = _child_text(project, "version")
    parent = project.find("parent")
    if version is None and parent is not None:
        version = _child_text(parent, "version")
    return version


def _managed_versions(project: ET.Element) -> dict[str, str]:
    """dependencyManagement 的 ``group:artifact`` → 版本原文（可能是属性引用）。

    缺 groupId/artifactId/version 任一元素的条目无法用于补版，跳过（如引入
    scope=import 的 BOM 条目语义不同，不会被本函数当补版来源）。
    """
    container = project.find("dependencyManagement/dependencies")
    if container is None:
        return {}
    managed: dict[str, str] = {}
    for dependency in container.findall("dependency"):
        group_id = _child_text(dependency, "groupId")
        artifact_id = _child_text(dependency, "artifactId")
        version = _child_text(dependency, "version")
        if group_id and artifact_id and version:
            managed[f"{group_id}:{artifact_id}"] = version
    return managed


def _resolve_version_text(
    text: str,
    properties: dict[str, str],
    project_version: str | None,
    source: str,
    _depth: int = 0,
) -> str:
    """把版本原文里的 ``${property}`` / ``${project.version}`` 解析成字面版本。

    属性值本身还可以引用其他属性（真实仓的 ``${project.version}`` 继承自
    ``${revision}``，而 revision 由 .mvn/maven.config 注入），递归展开；深度上限
    防御属性互指成环。解析不了就 fail-fast，绝不猜。
    """
    if _depth > 8:
        raise ValueError(f"property references do not converge in {source}: {text!r}")

    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if name == "project.version":
            if project_version is None:
                raise ValueError(
                    f"cannot resolve ${{project.version}} in {source}: "
                    "the project declares no version"
                )
            return _resolve_version_text(
                project_version, properties, project_version, source, _depth + 1
            )
        if name not in properties:
            raise ValueError(f"cannot resolve property ${{{name}}} in {source}")
        return _resolve_version_text(properties[name], properties, project_version, source, _depth + 1)

    return re.sub(r"\$\{([^{}]+)\}", replace, text)


def _iter_reactor_projects(
    project: ET.Element,
    source: str,
    pom_dir: PurePosixPath,
    load_module_pom: Callable[[PurePosixPath], tuple[ET.Element, str]],
    inherited_properties: dict[str, str],
    inherited_managed: dict[str, str],
    visited_dirs: set[PurePosixPath],
) -> Iterator[tuple[ET.Element, str, dict[str, str], dict[str, str]]]:
    """深度优先遍历 reactor，逐个产出 (project, source, 合并后 properties, 合并后 managed)。

    properties 与 dependencyManagement 沿模块声明链自根向下合并（子覆盖父），与
    Maven 继承方向一致。``<module>`` 路径拒绝绝对路径与 ``..``（parse_reactor 同
    规则）；``.`` 会被 PurePosixPath 归一化掉、不残留为路径段，所以形如
    ``<module>.</module>`` 的自指路径靠已访问目录去重拦截——同一 module_dir 第二次
    出现即 ValueError（对齐 parse_reactor 的 duplicate artifactId fail-fast 语义，
    否则自指模块会无限递归）。
    """
    properties = {**inherited_properties, **_collect_properties(project.find("properties"))}
    managed = {**inherited_managed, **_managed_versions(project)}
    yield project, source, properties, managed
    modules_element = project.find("modules")
    if modules_element is None:
        return
    for module_element in modules_element.findall("module"):
        text = (module_element.text or "").strip()
        if not text:
            raise ValueError("<module> must declare a non-empty path")
        relative = PurePosixPath(text)
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError(f"<module> path escapes the reactor root: {text!r}")
        module_dir = pom_dir.joinpath(*relative.parts)
        if module_dir in visited_dirs:
            raise ValueError(
                f"duplicate module directory {module_dir.as_posix()!r} in reactor: "
                f"module path {text!r} resolves to an already visited module POM"
            )
        visited_dirs.add(module_dir)
        module_project, module_source = load_module_pom(module_dir)
        yield from _iter_reactor_projects(
            module_project,
            module_source,
            module_dir,
            load_module_pom,
            properties,
            managed,
            visited_dirs,
        )


def _collect_project_dependencies(
    project: ET.Element,
    source: str,
    properties: dict[str, str],
    managed: dict[str, str],
    own_artifacts: frozenset[str],
    dependencies: dict[str, str],
) -> None:
    """收集一个 POM 的 groupId=com.wxcount compile/runtime 依赖坐标（坐标 → 解析后版本）。

    本仓 reactor 自有模块（own_artifacts）由本次构建自身提供、不是上游，跳过——
    它们的钉版常用 ``${project.version}``（真实仓里一路指向 ``${revision}``，而
    revision 只在 .mvn/maven.config 里、POM properties 没有），提前跳过才不会让
    自身模块的版本解析挡住真正的上游检查。无显式版本的依赖由 dependencyManagement
    补版（真实仓形态：wxcount-framework-test 对 kailash 的依赖全部靠根 POM
    depMgmt 的 ${kailash.version} 补版）。同一坐标被钉出两个不同版本即歧义，fail-fast。
    """
    project_version = _project_version_text(project)
    dependencies_element = project.find("dependencies")
    if dependencies_element is None:
        return
    for dependency in dependencies_element.findall("dependency"):
        group_id = _child_text(dependency, "groupId")
        artifact_id = _child_text(dependency, "artifactId")
        if not group_id or not artifact_id:
            raise ValueError(f"dependency in {source} is missing groupId or artifactId")
        if group_id != _INTERNAL_GROUP_ID:
            continue
        if artifact_id in own_artifacts:
            continue
        scope = _child_text(dependency, "scope")
        if scope in _EXCLUDED_DEPENDENCY_SCOPES:
            continue
        if scope is not None and scope not in _INCLUDED_DEPENDENCY_SCOPES:
            raise ValueError(f"unsupported dependency scope {scope!r} in {source}")
        coordinate = f"{group_id}:{artifact_id}"
        raw_version = _child_text(dependency, "version")
        if raw_version is None:
            raw_version = managed.get(coordinate)
            if raw_version is None:
                raise ValueError(
                    f"dependency {coordinate} in {source} has no version and "
                    "dependencyManagement does not manage it"
                )
        version = _resolve_version_text(raw_version, properties, project_version, source)
        pinned = dependencies.get(coordinate)
        if pinned is not None and pinned != version:
            raise ValueError(
                f"conflicting versions pinned for {coordinate}: "
                f"{pinned!r} vs {version!r} ({source})"
            )
        dependencies[coordinate] = version


def _file_pom_loader(
    repo_root: Path,
) -> Callable[[PurePosixPath], tuple[ET.Element, str]]:
    """按仓库根目录从工作区读取模块 POM 文件（module_dir 相对仓库根）。"""

    def load(module_dir: PurePosixPath) -> tuple[ET.Element, str]:
        pom_path = repo_root.joinpath(*module_dir.parts) / "pom.xml"
        if not pom_path.is_file():
            raise FileNotFoundError(f"module POM not found: {pom_path}")
        return _parse_pom(pom_path), str(pom_path)

    return load


def _git_show_pom_bytes(repo_root: Path, tag: str, relative_path: str) -> bytes:
    """``git show <tag>:<relative_path>`` 读取仓库内 blob；任何失败转 RuntimeError。

    tag 经 _RELEASE_TAG_RE 校验必以 ``v`` 开头、relative_path 来自防逃逸校验过的
    模块路径，拼接出的复合参数 ``<tag>:<relative_path>`` 因此不以 ``-`` 开头——
    不会被 git 解析成选项；作为单个 argv 元素传给 git（无 shell、无注入面）。
    """
    try:
        result = subprocess.run(
            ["git", "-C", str(repo_root), "show", f"{tag}:{relative_path}"],
            capture_output=True,
            timeout=60,
            check=False,
        )
    except subprocess.SubprocessError as error:
        raise RuntimeError(
            f"git show {tag}:{relative_path} in {repo_root} failed: {error}"
        ) from error
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git show {tag}:{relative_path} in {repo_root} failed: {detail}")
    return result.stdout


def _git_tag_pom_loader(
    repo_root: Path, tag: str
) -> Callable[[PurePosixPath], tuple[ET.Element, str]]:
    """用 ``git show <tag>:<path>`` 从 tag 读模块 POM（不 checkout、不改工作区）。"""

    def load(module_dir: PurePosixPath) -> tuple[ET.Element, str]:
        relative = (module_dir / "pom.xml").as_posix()
        data = _git_show_pom_bytes(repo_root, tag, relative)
        return _parse_pom_bytes(data, f"{tag}:{relative}"), f"{tag}:{relative}"

    return load


def _internal_dependencies_from_reactor(
    root_project: ET.Element,
    root_source: str,
    load_module_pom: Callable[[PurePosixPath], tuple[ET.Element, str]],
) -> tuple[dict[str, str], frozenset[str]]:
    """遍历 reactor（根 + 全部模块），返回（内部上游坐标 → 版本, reactor 自有 artifactId 集合）。

    先整树遍历拿到自有 artifactId 集合，再逐 POM 收集依赖——自有集合必须先行，
    否则根 POM 引用深层模块的依赖会被误当上游。已访问目录集合以根目录初始化，
    自指模块路径（如 ``<module>.</module>``）在同一处被去重拦截。
    """
    entries = list(
        _iter_reactor_projects(
            root_project,
            root_source,
            PurePosixPath("."),
            load_module_pom,
            {},
            {},
            {PurePosixPath(".")},
        )
    )
    own = frozenset(
        artifact_id
        for artifact_id in (
            _child_text(project, "artifactId") for project, _, _, _ in entries
        )
        if artifact_id
    )
    dependencies: dict[str, str] = {}
    for project, source, properties, managed in entries:
        _collect_project_dependencies(project, source, properties, managed, own, dependencies)
    return dependencies, own


def parse_internal_dependencies(repo_root: Path) -> dict[str, str]:
    """递归读取根 POM 与全部模块 POM，收集 groupId=com.wxcount 的 compile/runtime 内部依赖。

    版本解析：显式 ``<version>`` 与 dependencyManagement 补版都要过
    ``${property}``/``${project.version}`` 展开，解析不了 fail-fast。本仓 reactor
    自有模块的依赖被跳过——返回值只含真正的内部「上游」坐标（check_upstreams
    与 check_release_order 的图与探测都以此为准）。
    """
    repo_root = Path(repo_root)
    root_pom = repo_root / "pom.xml"
    if not root_pom.is_file():
        raise FileNotFoundError(f"root POM not found: {root_pom}")
    root_project = _parse_pom(root_pom)
    dependencies, _ = _internal_dependencies_from_reactor(
        root_project, str(root_pom), _file_pom_loader(repo_root)
    )
    return dependencies


def _probe_pom_url(
    url: str, opener: urllib.request.OpenerDirector | None, timeout_seconds: int
) -> bool:
    """匿名 GET 探测一个 POM URL：200 存在（True）、404 不存在（False）。

    401/5xx/网络错误/超时属于「探测不动的失败」，直接 RuntimeError——把服务器
    错误当「不存在」会静默放过真上游缺失。``opener`` 为测试注入点；生产用
    ``urllib.request.build_opener()``（跟随重定向，重定向后 404 仍按 404 处理）。
    """
    director = opener if opener is not None else urllib.request.build_opener()
    request = urllib.request.Request(url, method="GET")
    try:
        with director.open(request, timeout=timeout_seconds) as response:
            response.read()
            return True
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return False
        raise RuntimeError(f"upstream probe failed: HTTP {error.code} for {url}") from error
    except (OSError, http.client.HTTPException) as error:
        # 超时（socket.timeout/TimeoutError）是 OSError 子类，一并转 RuntimeError。
        raise RuntimeError(
            f"upstream probe failed due to a network error for {url}: {error}"
        ) from error


def _assert_coordinates_available(
    pins: dict[str, str],
    pages_base_url: str,
    opener: urllib.request.OpenerDirector | None,
    central_base_url: str,
    timeout_seconds: int,
) -> None:
    """对每个 ``groupId:artifactId`` → version 探测 Pages 与 Central 的 POM。

    两边都 404 的坐标攒起来一次列全并失败；单边可用即通过。401/5xx/超时由
    _probe_pom_url 直接 RuntimeError。探测按坐标名排序，URL 按标准 Maven 仓库
    布局 ``<group 路径>/<artifact>/<version>/<artifact>-<version>.pom`` 拼接。
    """
    missing: list[str] = []
    for coordinate in sorted(pins):
        version = pins[coordinate]
        group_id, artifact_id = coordinate.split(":", 1)
        repository_path = (
            f"{group_id.replace('.', '/')}/{artifact_id}/{version}/{artifact_id}-{version}.pom"
        )
        pages_ok = _probe_pom_url(
            f"{pages_base_url.rstrip('/')}/{repository_path}", opener, timeout_seconds
        )
        central_ok = _probe_pom_url(
            f"{central_base_url.rstrip('/')}/{repository_path}", opener, timeout_seconds
        )
        if not (pages_ok or central_ok):
            missing.append(f"{coordinate}:{version}")
    if missing:
        raise RuntimeError(
            "upstream coordinates missing from both Pages and Central: " + ", ".join(missing)
        )


def check_upstreams(
    repo_root: Path,
    pages_base_url: str,
    *,
    opener: urllib.request.OpenerDirector | None = None,
    central_base_url: str = _MAVEN_CENTRAL_BASE_URL,
    timeout_seconds: int = _PROBE_TIMEOUT_SECONDS,
) -> None:
    """发布前预检：源仓公开构建所需的上游内部构件是否已公开可用。

    收集内部上游坐标（parse_internal_dependencies，本仓 reactor 自有模块除外），
    逐个探测 Pages 与 Central 的 POM：两边都 404 → 一次列出全部缺失坐标并失败；
    401/5xx/超时直接失败。``opener``/``central_base_url``/``timeout_seconds`` 是
    测试注入点，生产调用全部用默认值。
    """
    dependencies = parse_internal_dependencies(Path(repo_root))
    _assert_coordinates_available(
        dependencies, pages_base_url, opener, central_base_url, timeout_seconds
    )


def check_release_order(
    releases: dict[str, tuple[Path, str]],
    pages_base_url: str,
    *,
    opener: urllib.request.OpenerDirector | None = None,
    central_base_url: str = _MAVEN_CENTRAL_BASE_URL,
    timeout_seconds: int = _PROBE_TIMEOUT_SECONDS,
) -> None:
    """多产品按 tag 发布顺序预检：从真实 tag 读 POM 建产品依赖图并查环与上游可用性。

    每个 ``(repo_root, tag)`` 用 ``git show <tag>:<path>`` 直接读 tag 里的根 POM 与
    全部模块 POM（不 checkout、不改工作区）。产品图的边只在「消费方钉版 ==
    提供方本次 wave 的 tag 版本（tag 去掉 v 前缀）」时建立——wxcount-java 钉上一个
    已发布的 kailash 版本、或钉 Camellia 这类不在本次 wave 的外部 com.wxcount
    构件时，不构成顺序约束，只做 Pages/Central 公开可用性检查（两边都 404 一次
    列全失败）。这个裁定是刻意的：wxcount-framework-test 对 kailash 与 kailash-sdk
    对 wxcount-common 都是 compile 依赖，artifact 级看是 wxcount-java ↔ kailash
    互相依赖，只有按「钉版是否落在本次 wave」建边才不会把真实首发 wave 误判成环。

    环检测先于可用性探测：发现环立即失败，不发起任何网络请求。
    """
    if not releases:
        raise ValueError("releases must not be empty")
    parsed: dict[str, tuple[Path, str, str]] = {}
    for product, (repo_root, tag) in releases.items():
        if product not in PRODUCTS:
            raise ValueError(f"unsupported product: {product!r}")
        if not isinstance(tag, str) or not _RELEASE_TAG_RE.fullmatch(tag):
            raise ValueError(f"release tag must be vX.Y.Z: {tag!r}")
        parsed[product] = (Path(repo_root), tag, tag[1:])

    ownership: dict[str, str] = {}
    dependencies_by_product: dict[str, dict[str, str]] = {}
    for product, (repo_root, tag, _version) in parsed.items():
        if not repo_root.is_dir():
            raise NotADirectoryError(f"release repository not found: {repo_root}")
        root_bytes = _git_show_pom_bytes(repo_root, tag, "pom.xml")
        root_project = _parse_pom_bytes(root_bytes, f"{tag}:pom.xml")
        dependencies, own = _internal_dependencies_from_reactor(
            root_project, f"{tag}:pom.xml", _git_tag_pom_loader(repo_root, tag)
        )
        dependencies_by_product[product] = dependencies
        for artifact_id in own:
            previous = ownership.get(artifact_id)
            if previous is not None and previous != product:
                raise ValueError(
                    f"artifactId {artifact_id!r} is owned by both {previous!r} and {product!r}"
                )
            ownership[artifact_id] = product

    graph: dict[str, set[str]] = {product: set() for product in parsed}
    # 不建边的坐标 → (钉版, 钉它的产品)：外部坐标（Camellia 等）与提供方旧版本钉版。
    external: dict[str, tuple[str, str]] = {}

    def record_external(coordinate: str, version: str, product: str) -> None:
        # 与单仓解析的同坐标双钉版冲突同款 fail-fast：两个产品对同一外部坐标钉
        # 不同版本时无法确定该按哪个版本探测可用性，绝不做「后写覆盖」的静默裁决。
        previous = external.get(coordinate)
        if previous is not None and previous[0] != version:
            raise ValueError(
                f"conflicting versions pinned for {coordinate}: "
                f"{previous[0]!r} (pinned by {previous[1]!r}) vs "
                f"{version!r} (pinned by {product!r})"
            )
        external[coordinate] = (version, product)

    for product, dependencies in dependencies_by_product.items():
        for coordinate, version in dependencies.items():
            owner = ownership.get(coordinate.split(":", 1)[1])
            if owner is None:
                # 外部 com.wxcount 坐标（Camellia 等）：不在本次 wave，只查可用性。
                record_external(coordinate, version, product)
                continue
            if owner == product:
                # parse 阶段已跳过本仓自有模块，理论上不可达；防御性跳过。
                continue
            if version == parsed[owner][2]:
                graph[product].add(owner)
            else:
                # 钉的是提供方的旧版本：本次 wave 不提供该版本，必须已公开可用。
                record_external(coordinate, version, product)

    assert_acyclic_release_graph(graph)
    _assert_coordinates_available(
        {coordinate: version for coordinate, (version, _product) in external.items()},
        pages_base_url,
        opener,
        central_base_url,
        timeout_seconds,
    )


# ---------------------------------------------------------------------------
# CLI 分发器（python3 -m tools.maven_publish <子命令> [参数]）。
# ---------------------------------------------------------------------------


def _https_base_url(value: str) -> str:
    """--pages-base-url 的解析期校验：生产面只接受 https://（与 rebuild-central 同契约）。"""
    if not value.startswith("https://"):
        raise argparse.ArgumentTypeError("must be an https:// URL")
    return value


def _release_spec(value: str) -> tuple[str, Path, str]:
    """--release 的解析期校验：``product=repo_path=tag``，tag 必须 vX.Y.Z。

    product 取第一个 ``=`` 之前、tag 取最后一个 ``=`` 之后，中间整体是仓库根路径
    （路径里含 ``=`` 也不误伤）。非法即 ArgumentTypeError → argparse 拒绝 → 退出码 2。
    """
    product, first_separator, rest = value.partition("=")
    repo_path, second_separator, tag = rest.rpartition("=")
    if not first_separator or not second_separator or not product or not repo_path or not tag:
        raise argparse.ArgumentTypeError(f"must have product=repo_path=tag form: {value!r}")
    if product not in PRODUCTS:
        raise argparse.ArgumentTypeError(f"unsupported product: {product!r}")
    if not _RELEASE_TAG_RE.fullmatch(tag):
        raise argparse.ArgumentTypeError(f"release tag must be vX.Y.Z: {tag!r}")
    return product, Path(repo_path), tag


def main(argv: list[str] | None = None) -> int:
    """统一命令行入口：把子命令分发给各模块的既有实现。

    已接入的分发（参数面以 tools/README.md 为契约真源）：

    - prepare-pages / write-public-settings / check-upstreams / check-release-order
      / publish-pages / verify-pages → 本模块的既有实现；
    - rebuild-central / upload-central → tools.central（Portal 侧契约——https
      生产面校验、环境变量凭证、退出码——都留在 central.py）。

    全部八个子命令都已注册，无占位实现。退出码：0 成功；1 运行失败（error
    输出到 stderr，verify-pages 的轮询超时 TimeoutError 是 OSError 子类，按
    运行失败映射为 1）；2 用法错误（argparse 解析期拒绝，未知子命令/缺参数/
    参数非法）。

    CLI 运行时把日志级别提到 INFO：publish-pages 的目标树大小与对象库统计监控
    输出（du -sh / git count-objects -vH）与 verify-pages 的上线轮询进度要进
    workflow 日志。

    central 的导入放在函数体内：central 顶层 import maven_publish，模块级互相
    import 会形成循环。
    """
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    parser = argparse.ArgumentParser(
        prog="maven_publish.py",
        description="Publish Maven artifacts through GitHub Pages and Maven Central",
    )
    subcommands = parser.add_subparsers(dest="command", required=True)

    prepare = subcommands.add_parser(
        "prepare-pages",
        help="verify a Central bundle and stage it for the Pages release",
    )
    prepare.add_argument(
        "--bundle", required=True, type=Path, help="central-bundle.zip produced by Maven deploy"
    )
    prepare.add_argument("--pom", required=True, type=Path, help="root POM of the reactor")
    prepare.add_argument("--product", required=True, choices=sorted(PRODUCTS))
    prepare.add_argument(
        "--source-repo", required=True, help="release manifest source_repo (owner/repo)"
    )
    prepare.add_argument("--release-tag", required=True, help="release tag (vX.Y.Z)")
    prepare.add_argument("--release-sha", required=True, help="release commit SHA (40 hex chars)")
    prepare.add_argument("--version", required=True, help="release version (semantic version)")
    prepare.add_argument(
        "--central-plugin-version",
        required=True,
        help="central-publishing-maven-plugin version",
    )
    prepare.add_argument(
        "--public-key", required=True, type=Path, help="GPG public key for signature verification"
    )
    prepare.add_argument(
        "--output", required=True, type=Path, help="staging directory to create (must be absent or empty)"
    )

    settings = subcommands.add_parser(
        "write-public-settings",
        help="write a Maven settings.xml with only the public repositories (Pages + Central)",
    )
    settings.add_argument(
        "--output", required=True, type=Path, help="path of the settings.xml to write"
    )

    upstreams = subcommands.add_parser(
        "check-upstreams",
        help="verify that the upstream com.wxcount coordinates are publicly available",
    )
    upstreams.add_argument(
        "--pom-root", required=True, type=Path, help="source repository root containing the root POM"
    )
    upstreams.add_argument(
        "--pages-base-url",
        required=True,
        type=_https_base_url,
        help="Pages base URL (https:// only)",
    )

    order = subcommands.add_parser(
        "check-release-order",
        help="check the multi-product release order graph and upstream availability from real tags",
    )
    order.add_argument(
        "--release",
        required=True,
        action="append",
        type=_release_spec,
        help="release as product=repo_path=tag (vX.Y.Z), repeatable",
    )
    order.add_argument(
        "--pages-base-url",
        required=True,
        type=_https_base_url,
        help="Pages base URL (https:// only)",
    )

    pages = subcommands.add_parser(
        "publish-pages",
        help="merge a verified staging into the Pages artifact repository and push it",
    )
    pages.add_argument(
        "--repo",
        required=True,
        type=Path,
        help="artifact repository git worktree (clean, on the target branch)",
    )
    pages.add_argument(
        "--staging", required=True, type=Path, help="staging repo directory (GAV tree)"
    )
    pages.add_argument(
        "--manifest",
        required=True,
        type=Path,
        help="release manifest produced by prepare-pages (release-manifest.json)",
    )
    pages.add_argument("--product", required=True, choices=sorted(PRODUCTS))
    pages.add_argument(
        "--release-tag", required=True, help="release tag (vX.Y.Z)"
    )
    pages.add_argument(
        "--remote", default="origin", help="git remote to fetch from and push to (default: origin)"
    )
    pages.add_argument(
        "--branch", default="master", help="artifact repository branch (default: master)"
    )
    pages.add_argument(
        "--max-retries",
        type=int,
        default=3,
        help="maximum number of non-fast-forward push retries (default: 3)",
    )

    verify = subcommands.add_parser(
        "verify-pages",
        help="verify a published release on Pages (manifest, hashes and signatures, read-only)",
    )
    verify.add_argument(
        "--base-url",
        required=True,
        type=_https_base_url,
        help="Pages base URL (https:// only)",
    )
    verify.add_argument("--product", required=True, choices=sorted(PRODUCTS))
    verify.add_argument(
        "--release-tag", required=True, help="release tag (vX.Y.Z)"
    )
    verify.add_argument(
        "--release-sha", required=True, help="release commit SHA (40 hex chars)"
    )
    verify.add_argument(
        "--public-key", required=True, type=Path, help="GPG public key for signature verification"
    )
    verify.add_argument(
        "--timeout-seconds",
        type=int,
        default=180,
        help="maximum seconds to wait for the manifest to come online (default: 180)",
    )

    from tools.central import register_subcommands, run_subcommand

    register_subcommands(subcommands)

    args = parser.parse_args(argv)
    try:
        if args.command == "prepare-pages":
            prepare_pages(
                bundle=args.bundle,
                root_pom=args.pom,
                product=args.product,
                release_tag=args.release_tag,
                release_sha=args.release_sha,
                source_repo=args.source_repo,
                version=args.version,
                central_plugin_version=args.central_plugin_version,
                public_key=args.public_key,
                output_dir=args.output,
            )
            print(f"prepared {args.output}")
            return 0
        if args.command == "write-public-settings":
            write_public_settings(args.output)
            print(f"wrote {args.output}")
            return 0
        if args.command == "check-upstreams":
            check_upstreams(args.pom_root, args.pages_base_url)
            print("checked upstream coordinates: all available on Pages or Central")
            return 0
        if args.command == "check-release-order":
            releases: dict[str, tuple[Path, str]] = {}
            for product, repo_path, tag in args.release:
                if product in releases:
                    raise ValueError(
                        f"product {product!r} appears more than once in --release"
                    )
                releases[product] = (repo_path, tag)
            check_release_order(releases, args.pages_base_url)
            print(
                f"checked release order for {len(releases)} product(s): "
                "no cycles, external coordinates available"
            )
            return 0
        if args.command == "publish-pages":
            commit_sha = publish_pages(
                repo=args.repo,
                staging=args.staging,
                manifest_path=args.manifest,
                product=args.product,
                release_tag=args.release_tag,
                remote=args.remote,
                branch=args.branch,
                max_retries=args.max_retries,
            )
            print(f"published {args.product} {args.release_tag} at {commit_sha}")
            return 0
        if args.command == "verify-pages":
            result = verify_pages(
                base_url=args.base_url,
                product=args.product,
                release_tag=args.release_tag,
                release_sha=args.release_sha,
                public_key=args.public_key,
                timeout_seconds=args.timeout_seconds,
            )
            print(
                f"verified {args.product} {args.release_tag} on {args.base_url}: "
                f"{len(result['entries'])} entries and signatures OK"
            )
            return 0
        return run_subcommand(args)
    except (ValueError, RuntimeError, OSError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

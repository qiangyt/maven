"""Central bundle 重建、上传与状态轮询。

职责边界（Pages → Central 定期发布）：Central 只复用 Pages 上已经发布的构件——
本模块按 Pages release manifest 逐个下载文件、核对 SHA-256、GPG 验签后重新打包
central-bundle.zip；
上传走 Maven Central Portal 官方 API，并且必须轮询到 VALIDATED/PUBLISHED 才算成功。
它从不 checkout 源码、不运行 Maven、不重新签名，保证 Central 与 Pages 上同一版本
的文件字节一致。

网络纪律：上传或状态查询一旦出现网络错误或非预期响应，直接失败并提示去 Portal
人工核查，绝不自动重试——HTTP 201 只代表 Portal 收下了部署，盲目重传可能造成
重复发布。

CLI 约定：rebuild-central / upload-central 两个子命令经 ``tools.maven_publish.main``
分发器统一入口执行（本模块只提供 argparse 注册与执行函数，没有独立 __main__ 入口）；
命令行绝不接受用户名/token 参数，凭证只从 CENTRAL_TOKEN_USER /
CENTRAL_TOKEN_VALUE 环境变量读取（upload_central 函数保留显式传参，供测试）。
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import http.client
import json
import os
import re
import sys
import tempfile
import time
import logging
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from pathlib import Path

from tools.maven_publish import (
    CentralDeploymentFailed,
    PRODUCTS,
    assert_artifact_signatures_present,
    load_manifest,
    validate_relative_path,
    verify_signatures,
)

logger = logging.getLogger(__name__)

DEFAULT_CENTRAL_BASE_URL = "https://central.sonatype.com"

# Portal 状态机：POST /api/v1/publisher/status 响应里的 deploymentState 字段。
_SUCCESS_STATES = frozenset({"VALIDATED", "PUBLISHED"})
_IN_PROGRESS_STATES = frozenset({"PENDING", "VALIDATING", "PUBLISHING"})

_PUBLISHING_TYPES = frozenset({"USER_MANAGED", "AUTOMATIC"})

# release_tag 会拼进 manifest 下载 URL，先做形状校验再拼 URL，防路径注入；
# 与 maven_publish 的 manifest 校验同一条规则（那里是私有正则，此处本地定义）。
_RELEASE_TAG_RE = re.compile(
    r"v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
)

_MULTIPART_FIELD_NAME = "bundle"
# multipart 头里不允许出现的文件名字符：反斜杠/引号破坏引号包裹，CR/LF 直接
# 打断 header 边界；统一清洗成下划线。
_UNSAFE_FILENAME_CHARS = str.maketrans({"\\": "_", '"': "_", "\r": "_", "\n": "_"})
_DOWNLOAD_TIMEOUT_SECONDS = 60
_UPLOAD_TIMEOUT_SECONDS = 120
_STATUS_TIMEOUT_SECONDS = 30
_ERROR_BODY_MAX_CHARS = 2000


# ---------------------------------------------------------------------------
# HTTP 基础设施。
# ---------------------------------------------------------------------------


def _normalize_base_url(base_url: str) -> str:
    """校验并归一化 base URL：http/https、有主机名、无 query/fragment，去尾部斜杠。"""
    if not isinstance(base_url, str) or not base_url:
        raise ValueError("base_url must be a non-empty string")
    parsed = urllib.parse.urlsplit(base_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"base_url must be an http(s) URL: {base_url!r}")
    if parsed.query or parsed.fragment:
        raise ValueError(f"base_url must not carry query or fragment: {base_url!r}")
    return base_url.rstrip("/")


def _error_body(error: urllib.error.HTTPError) -> str:
    """读取 HTTPError 响应体做摘要；读取失败不掩盖原始 HTTP 状态。"""
    try:
        raw = error.read()
    except OSError:
        raw = b""
    text = raw.decode("utf-8", errors="replace").strip()
    if len(text) > _ERROR_BODY_MAX_CHARS:
        text = text[:_ERROR_BODY_MAX_CHARS] + "…"
    return text


def _fetch_bytes(url: str, timeout_seconds: int) -> bytes:
    """匿名 GET 一个 Pages 文件；404 转 FileNotFoundError，其余失败转 RuntimeError。"""
    request = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
            return response.read()
    except urllib.error.HTTPError as error:
        if error.code == 404:
            raise FileNotFoundError(f"not found on Pages: {url}") from error
        raise RuntimeError(
            f"download failed: HTTP {error.code} for {url}: {_error_body(error)}"
        ) from error
    except (OSError, http.client.HTTPException) as error:
        raise RuntimeError(f"download failed due to a network error for {url}: {error}") from error


def _encode_bearer(username: str, token: str) -> str:
    """Portal 凭证按 ``base64(username:token)`` 编码，调用方加 ``Bearer `` 前缀。"""
    return base64.b64encode(f"{username}:{token}".encode("utf-8")).decode("ascii")


def _resolve_credentials(username: str | None, token: str | None) -> tuple[str, str]:
    """显式传参优先，否则读 CENTRAL_TOKEN_USER / CENTRAL_TOKEN_VALUE 环境变量。"""
    username = username if username is not None else os.environ.get("CENTRAL_TOKEN_USER")
    token = token if token is not None else os.environ.get("CENTRAL_TOKEN_VALUE")
    if not username or not token:
        raise RuntimeError(
            "Central credentials are required: set the CENTRAL_TOKEN_USER and "
            "CENTRAL_TOKEN_VALUE environment variables (the CLI never accepts "
            "them as command line arguments)"
        )
    return username, token


# ---------------------------------------------------------------------------
# rebuild_central_bundle：Pages manifest → 逐文件下载校验 → 重打 ZIP → 验签。
# ---------------------------------------------------------------------------


def _download_manifest(base_url: str, product: str, release_tag: str) -> dict:
    """下载 ``manifests/<product>/<release_tag>.json`` 并过 Task 1 的完整校验。"""
    manifest_url = f"{base_url}/manifests/{product}/{release_tag}.json"
    try:
        raw = _fetch_bytes(manifest_url, _DOWNLOAD_TIMEOUT_SECONDS)
    except FileNotFoundError as error:
        raise FileNotFoundError(
            f"release manifest not found on Pages: {manifest_url}; product "
            f"{product!r} release {release_tag} is probably not published yet"
        ) from error
    with tempfile.TemporaryDirectory(prefix=".central-manifest-") as tmp:
        manifest_path = Path(tmp) / "release-manifest.json"
        manifest_path.write_bytes(raw)
        manifest = load_manifest(manifest_path)
    return manifest


def _verify_rebuilt_zip(
    zip_path: Path, digests: dict[str, str], public_key: Path, workspace: Path
) -> None:
    """重新打开重建的 ZIP 做二次对账：entry 集合、逐 entry SHA-256、GPG 验签。"""
    repo_dir = workspace / "repo"
    with zipfile.ZipFile(zip_path) as archive:
        names = archive.namelist()
        if len(names) != len(set(names)):
            raise ValueError("rebuilt bundle contains duplicate entries")
        actual = set(names)
        missing = sorted(set(digests) - actual)
        extra = sorted(actual - set(digests))
        if missing or extra:
            details: list[str] = []
            if missing:
                details.append("missing entries: " + ", ".join(missing))
            if extra:
                details.append("unexpected entries: " + ", ".join(extra))
            raise ValueError(
                "rebuilt bundle does not match the release manifest: "
                + "; ".join(details)
            )
        for path in sorted(names):
            data = archive.read(path)
            digest = hashlib.sha256(data).hexdigest()
            if digest != digests[path]:
                raise ValueError(
                    f"rebuilt entry {path!r} sha256 {digest} != manifest "
                    f"{digests[path]}"
                )
            target = repo_dir / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
    signature_paths = assert_artifact_signatures_present(names)
    gpg_home = workspace / "gpg-home"
    gpg_home.mkdir(mode=0o700)
    verify_signatures(gpg_home, public_key, repo_dir, signature_paths)


def rebuild_central_bundle(
    base_url: str,
    product: str,
    expected_source_repo: str,
    release_tag: str,
    release_sha: str,
    public_key: Path,
    output_zip: Path,
) -> dict:
    """从 Pages 下载 release manifest 登记的全部文件，重建并校验 central-bundle.zip。

    流程：下载并校验 manifest（product、source_repo、release_tag、release_sha
    四个字段与调用参数逐字符一致，不一致立即失败）→ 按 entry 原路径逐个下载并
    核对 SHA-256 → 写 ZIP（只写 manifest 登记的 entry，Pages 后续生成的
    maven-metadata、其他版本文件、manifest 本身构造上进不了 ZIP）→ 重新打开
    ZIP 拒绝缺失/额外/重复 entry 并逐 entry 复核 SHA-256 → 对 ZIP 内全部 .asc
    执行 GPG 验签 → 原子改名到 output_zip。任何一步失败都不会留下输出文件。

    返回值是校验通过的 release manifest 字典。
    """
    base_url = _normalize_base_url(base_url)
    if product not in PRODUCTS:
        raise ValueError(f"unsupported product: {product!r}")
    if not isinstance(release_tag, str) or not _RELEASE_TAG_RE.fullmatch(release_tag):
        raise ValueError(
            f"release_tag must be vX.Y.Z without suffixes or leading zeros: {release_tag!r}"
        )
    public_key = Path(public_key)
    output_zip = Path(output_zip)
    if not public_key.is_file():
        raise FileNotFoundError(f"public_key not found: {public_key}")

    manifest = _download_manifest(base_url, product, release_tag)
    for field, expected in (
        ("product", product),
        ("source_repo", expected_source_repo),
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
        # 空清单过得了 schema 校验（entries 只要求是 list）：不在这里拒绝的话，
        # 下游会「成功」产出一个空 ZIP 并当作发布完成。
        raise ValueError(
            f"release manifest {base_url}/manifests/{product}/{release_tag}.json "
            "registers no entries; nothing to rebuild"
        )

    contents: dict[str, bytes] = {}
    for entry in manifest["entries"]:
        path = validate_relative_path(entry["path"])
        data = _fetch_bytes(f"{base_url}/{urllib.parse.quote(path)}", _DOWNLOAD_TIMEOUT_SECONDS)
        digest = hashlib.sha256(data).hexdigest()
        if digest != entry["sha256"]:
            raise ValueError(
                f"downloaded {path} sha256 {digest} != manifest {entry['sha256']}"
            )
        contents[path] = data

    output_zip.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix=".rebuild-central-", dir=output_zip.parent
    ) as tmp:
        temp_zip = Path(tmp) / "central-bundle.zip"
        with zipfile.ZipFile(temp_zip, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for path in sorted(contents):
                archive.writestr(path, contents[path])
        digests = {entry["path"]: entry["sha256"] for entry in manifest["entries"]}
        _verify_rebuilt_zip(temp_zip, digests, public_key, Path(tmp))
        os.replace(temp_zip, output_zip)
    return manifest


# ---------------------------------------------------------------------------
# upload_central / wait_for_central：Portal 上传与状态轮询。
# ---------------------------------------------------------------------------


def _build_multipart_body(bundle: Path, boundary: str) -> bytes:
    """构造单字段（``bundle``）的 multipart/form-data 请求体。"""
    filename = bundle.name.translate(_UNSAFE_FILENAME_CHARS)
    header = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{_MULTIPART_FIELD_NAME}"; '
        f'filename="{filename}"\r\n'
        "Content-Type: application/zip\r\n"
        "\r\n"
    ).encode("utf-8")
    footer = f"\r\n--{boundary}--\r\n".encode("utf-8")
    return header + bundle.read_bytes() + footer


def _upload_bundle(
    bundle: Path, credential: str, publishing_type: str, base_url: str
) -> str:
    """POST /api/v1/publisher/upload，返回纯文本 deployment ID；不自动重试。"""
    url = (
        f"{base_url}/api/v1/publisher/upload?"
        f"publishingType={urllib.parse.quote(publishing_type, safe='')}"
    )
    boundary = uuid.uuid4().hex
    request = urllib.request.Request(
        url,
        data=_build_multipart_body(bundle, boundary),
        method="POST",
        headers={
            "Authorization": f"Bearer {credential}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=_UPLOAD_TIMEOUT_SECONDS) as response:
            status = response.status
            body = response.read()
    except urllib.error.HTTPError as error:
        raise RuntimeError(
            f"Central upload failed: HTTP {error.code} for {url}: {_error_body(error)}"
        ) from error
    except (OSError, http.client.HTTPException) as error:
        raise RuntimeError(
            "Central upload failed due to a network error (no response or broken "
            "connection); do NOT re-upload blindly — first check "
            f"{DEFAULT_CENTRAL_BASE_URL} (Publishing) for an existing deployment "
            f"of this bundle: {error}"
        ) from error
    if status != 201:
        raise RuntimeError(
            f"Central upload failed: expected HTTP 201, got HTTP {status}: "
            f"{body.decode('utf-8', errors='replace').strip()[:_ERROR_BODY_MAX_CHARS]}"
        )
    deployment_id = body.decode("utf-8", errors="replace").strip()
    if not deployment_id or any(character.isspace() for character in deployment_id):
        raise RuntimeError(
            f"Central upload returned an invalid deployment ID: {deployment_id!r}"
        )
    return deployment_id


def upload_central(
    bundle: Path,
    username: str | None = None,
    token: str | None = None,
    publishing_type: str = "USER_MANAGED",
    *,
    base_url: str = DEFAULT_CENTRAL_BASE_URL,
) -> str:
    """上传 bundle 到 Central Portal 并轮询到 VALIDATED/PUBLISHED，返回 deployment ID。

    凭证：显式传参优先，否则读 CENTRAL_TOKEN_USER / CENTRAL_TOKEN_VALUE 环境变量；
    两者缺失或为空立即失败。上传拿到 HTTP 201 的纯文本 deployment ID 后立即把
    ID 写进日志（后续任何失败都不丢 ID），随即进入 wait_for_central——FAILED、
    未知状态或超时会原样抛出（异常对象带 ``deployment_id`` 属性），只有
    VALIDATED/PUBLISHED 才把 deployment ID 返回给调用方。网络错误直接失败并提示
    Portal 核查，绝不重传。
    """
    bundle = Path(bundle)
    if not bundle.is_file():
        raise FileNotFoundError(f"bundle not found: {bundle}")
    if publishing_type not in _PUBLISHING_TYPES:
        raise ValueError(
            f"unsupported publishing_type {publishing_type!r}; expected one of "
            f"{sorted(_PUBLISHING_TYPES)}"
        )
    base_url = _normalize_base_url(base_url)
    resolved_username, resolved_token = _resolve_credentials(username, token)
    credential = _encode_bearer(resolved_username, resolved_token)
    deployment_id = _upload_bundle(bundle, credential, publishing_type, base_url)
    # 201 一到手就记录 ID：之后的轮询/失败路径全部携带它，进程日志里可追溯。
    logger.info(
        "[upload-central] Central accepted the bundle (HTTP 201), deployment ID: %s",
        deployment_id,
    )
    # 只有 VALIDATED/PUBLISHED 才走到这里；轮询的终态 payload 仅作校验，
    # 函数契约返回的是 deployment ID 本身。
    wait_for_central(
        deployment_id,
        resolved_username,
        resolved_token,
        base_url=base_url,
    )
    return deployment_id


def _post_status(url: str, credential: str, deployment_id: str = "") -> dict:
    """POST /api/v1/publisher/status，解析 JSON 响应；任何非预期响应立即失败。

    ``deployment_id`` 只用于错误呈现：状态查询失败时把已知 ID 附在异常上
    （属性 + 消息），供人工去 Portal 定位这次部署。
    """
    request = urllib.request.Request(
        url,
        data=b"",
        method="POST",
        headers={"Authorization": f"Bearer {credential}"},
    )
    id_suffix = f" (deployment ID: {deployment_id})" if deployment_id else ""
    try:
        with urllib.request.urlopen(request, timeout=_STATUS_TIMEOUT_SECONDS) as response:
            status = response.status
            body = response.read()
    except urllib.error.HTTPError as error:
        failure = RuntimeError(
            f"Central status check failed{id_suffix}: HTTP {error.code} for {url}: "
            f"{_error_body(error)}"
        )
        failure.deployment_id = deployment_id
        raise failure from error
    except (OSError, http.client.HTTPException) as error:
        failure = RuntimeError(
            "Central status check failed due to a network error"
            f"{id_suffix}; check the deployment on {DEFAULT_CENTRAL_BASE_URL} "
            f"(Publishing) manually: {error}"
        )
        failure.deployment_id = deployment_id
        raise failure from error
    if status != 200:
        failure = RuntimeError(
            f"Central status check failed{id_suffix}: expected HTTP 200, got HTTP "
            f"{status}: {body.decode('utf-8', errors='replace').strip()[:_ERROR_BODY_MAX_CHARS]}"
        )
        failure.deployment_id = deployment_id
        raise failure
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        snippet = body.decode("utf-8", errors="replace").strip()[:_ERROR_BODY_MAX_CHARS]
        failure = RuntimeError(
            f"Central status response is not valid JSON{id_suffix}: {snippet}"
        )
        failure.deployment_id = deployment_id
        raise failure from error
    if not isinstance(payload, dict):
        failure = RuntimeError(
            f"Central status response must be a JSON object{id_suffix}: {payload!r}"
        )
        failure.deployment_id = deployment_id
        raise failure
    return payload


def wait_for_central(
    deployment_id: str,
    username: str,
    token: str,
    timeout_seconds: int = 180,
    poll_seconds: float = 5,
    *,
    base_url: str = DEFAULT_CENTRAL_BASE_URL,
) -> dict:
    """轮询 Portal 状态直到终态，返回终态响应字典。

    状态机：VALIDATED/PUBLISHED → 成功返回；PENDING/VALIDATING/PUBLISHING →
    继续轮询（默认 180 秒上限、5 秒间隔）；FAILED → 把响应里的 errors 与
    deployment ID 原样装进 CentralDeploymentFailed 抛出；其他值（含缺失
    deploymentState 字段）→ 立即 RuntimeError，不等待（消息里嵌完整 payload，
    超长截断）。超时抛 TimeoutError，异常对象带 ``deployment_id`` 属性、消息里含
    同一 ID，供人工去 Portal 查询。状态接口自身的网络错误或非 200 响应直接失败，
    不做自动重试（异常对象带 ``deployment_id`` 属性）。
    """
    if not deployment_id:
        raise ValueError("deployment_id must be a non-empty string")
    if timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be positive")
    if poll_seconds <= 0:
        raise ValueError("poll_seconds must be positive")
    if not isinstance(username, str) or not username:
        raise ValueError("username must be a non-empty string")
    if not isinstance(token, str) or not token:
        raise ValueError("token must be a non-empty string")
    base_url = _normalize_base_url(base_url)
    credential = _encode_bearer(username, token)
    url = (
        f"{base_url}/api/v1/publisher/status?"
        f"id={urllib.parse.quote(deployment_id, safe='')}"
    )
    deadline = time.monotonic() + timeout_seconds
    while True:
        payload = _post_status(url, credential, deployment_id)
        state = payload.get("deploymentState")
        if state in _SUCCESS_STATES:
            return payload
        if state == "FAILED":
            raise CentralDeploymentFailed(payload.get("errors"), deployment_id)
        if state not in _IN_PROGRESS_STATES:
            payload_text = json.dumps(payload, ensure_ascii=False)
            if len(payload_text) > _ERROR_BODY_MAX_CHARS:
                payload_text = payload_text[:_ERROR_BODY_MAX_CHARS] + "…"
            failure = RuntimeError(
                f"Central deployment {deployment_id} has an unknown deploymentState "
                f"{state!r}; failing fast instead of waiting. Full status payload: "
                f"{payload_text}"
            )
            failure.deployment_id = deployment_id
            raise failure
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            error = TimeoutError(
                f"Central deployment {deployment_id} is still {state} after "
                f"{timeout_seconds}s; check {DEFAULT_CENTRAL_BASE_URL} (Publishing) "
                f"manually. Deployment ID preserved: {deployment_id}"
            )
            error.deployment_id = deployment_id
            raise error
        time.sleep(min(poll_seconds, remaining))


# ---------------------------------------------------------------------------
# CLI（绝不接受 token 参数）：子命令挂到 maven_publish.main 分发器上。
# ---------------------------------------------------------------------------


def _https_base_url(value: str) -> str:
    """rebuild-central --base-url 的解析期校验：生产面只接受 https://。

    走 argparse type 转换器而非运行期 parser.error：非法值在解析阶段即被拒绝，
    退出码 2（用法错误）的统一契约不变。
    """
    if not value.startswith("https://"):
        raise argparse.ArgumentTypeError("must be an https:// URL")
    return value


def register_subcommands(subparsers: argparse._SubParsersAction) -> None:
    """把 rebuild-central / upload-central 两个子命令挂到分发器的 subparsers 上。

    参数面与 tools/README.md 的用法块逐项一致：rebuild-central 七个必填旗标；
    upload-central 只有 --bundle（publishingType 恒为函数缺省 USER_MANAGED，
    与 README/计划里的 workflow 调用一致，不另设旗标）。凭证只来自
    CENTRAL_TOKEN_USER / CENTRAL_TOKEN_VALUE 环境变量；任何 token 类命令行
    参数都会被 argparse 直接拒绝（exit 2）。
    """
    rebuild = subparsers.add_parser(
        "rebuild-central",
        help="download the Pages release manifest, rebuild and verify central-bundle.zip",
    )
    rebuild.add_argument("--base-url", required=True, type=_https_base_url, help="Pages base URL (https:// only)")
    rebuild.add_argument("--product", required=True, choices=sorted(PRODUCTS))
    rebuild.add_argument("--source-repo", required=True, help="expected manifest source_repo (owner/repo)")
    rebuild.add_argument("--release-tag", required=True, help="expected manifest release_tag (vX.Y.Z)")
    rebuild.add_argument("--release-sha", required=True, help="expected manifest release_sha (40 hex chars)")
    rebuild.add_argument(
        "--public-key", required=True, type=Path, help="GPG public key for signature verification"
    )
    rebuild.add_argument("--output", required=True, type=Path, help="path of the rebuilt central-bundle.zip")

    upload = subparsers.add_parser(
        "upload-central",
        help="upload central-bundle.zip and poll until VALIDATED/PUBLISHED",
    )
    upload.add_argument("--bundle", required=True, type=Path)


def run_subcommand(args: argparse.Namespace) -> int:
    """执行 register_subcommands 解析出的两个子命令之一，返回进程退出码。

    运行失败（bundle/manifest 校验、网络错误、Central FAILED、gpg 问题等）按
    README 退出码表打印 error 到 stderr 并返回 1；用法错误由 argparse 在解析
    阶段直接退出 2，不进本函数。
    """
    try:
        if args.command == "rebuild-central":
            manifest = rebuild_central_bundle(
                base_url=args.base_url,
                product=args.product,
                expected_source_repo=args.source_repo,
                release_tag=args.release_tag,
                release_sha=args.release_sha,
                public_key=args.public_key,
                output_zip=args.output,
            )
            print(
                f"rebuilt {args.output} from {args.base_url}: "
                f"{len(manifest['entries'])} entries verified"
            )
        elif args.command == "upload-central":
            deployment_id = upload_central(bundle=args.bundle)
            print(deployment_id)
        else:
            # register_subcommands 与本函数的命令清单漂移是集成错误：
            # AssertionError 不在下方 except 元组里，会带 traceback 直接炸出来，
            # 不转成「error:」一行的运行失败呈现（fail-fast，不兜底）。
            raise AssertionError(f"unhandled central subcommand: {args.command!r}")
    except (ValueError, RuntimeError, OSError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    return 0

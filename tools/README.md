# tools

`tools/` 是 wxcount-java、kailash、wxcount-iam 三个源仓共享的唯一发布实现。源仓的 GitHub Actions workflow 以完整 commit SHA（`MAVEN_TOOLS_SHA`）钉住本目录的版本后执行，禁止直接运行 master 上的最新脚本。

- 入口（只用 Python 3.11 标准库；工具按 `tools` 包形态相互 import，只能以 `-m` 执行，脚本直跑 `python3 tools/maven_publish.py` 会 `ModuleNotFoundError`）：
  - 仓根下：`python3 -m tools.maven_publish <子命令> [参数]`
  - 其他 cwd：`PYTHONPATH=<maven 仓根> python3 -m tools.maven_publish <子命令> [参数]`
- `tools/keys/` 分发发布签名公钥：`wxcount-release.asc`（armor 公钥块）与 `wxcount-release.fingerprint`（指纹一行）
- 测试：`cd 仓根 && python3 -I -m unittest discover -s tools/tests -t . -v`
- 本 README 不含凭证示例；Central 上传凭证只经环境变量进入工具，命令行参数不接收 token

## 退出码（八个子命令统一契约）

| 退出码 | 含义 |
|---|---|
| 0 | 成功 |
| 1 | 运行失败：输入校验失败、不可变冲突、push 重试耗尽、远端 SHA 不符、上游坐标缺失/依赖环、Central 发布 FAILED、远端验证超时、网络失败、gpg 缺失或公钥导入失败等；具体原因输出到 stderr |
| 2 | 命令行用法错误：未知子命令、必填参数缺失、参数格式非法 |

失败即失败：所有校验（路径安全、checksum、GPG 验签、manifest 字段、期望文件集合）任一不通过都非零退出，工具不兜底、不静默吞错（publish-pages 对远端领先的 push 拒绝按设计在最新树上重试，除此之外不重试）。

## 子命令

> 状态说明：`prepare-pages`、`write-public-settings`、`check-upstreams`、`check-release-order`、`publish-pages`、`verify-pages`、`rebuild-central`、`upload-central` 八个子命令已全部接入 `python3 -m tools.maven_publish` 分发器，参数见各节用法块（与 `--help` 实际输出一致）。

### prepare-pages

校验 Central 插件产出的 bundle 并生成 Pages staging。

```
prepare-pages --bundle <central-bundle.zip> --pom <根POM路径> --product <产品名>
  --source-repo <owner/repo> --release-tag vX.Y.Z --release-sha <40位SHA>
  --version <语义版本> --central-plugin-version <插件版本>
  --public-key <公钥.asc> --output <staging目录>
```

行为：校验跨字段一致性（`version` 必须等于 `release-tag` 去掉 `v` 前缀、`central-plugin-version` 必须与根 POM 激活 `release` profile 下的声明版本一致）；递归读取根 POM 的 reactor 与 `excludeArtifacts`（按激活的 `release` profile 合并，支持 `combine.children="append"` 与 `combine.self="override"`，未激活 profile 不参与）推导期望文件集合；对 bundle 做路径安全校验、checksum 全量校验、期望集合双向差集、GPG 验签；全部通过后原子写入 `<output>/repo/` 与 `<output>/release-manifest.json`。任一步失败时 `--output` 目录不被触碰。

非零退出：bundle 损坏/加密、路径不安全、checksum 或签名不符、文件缺失或多余、manifest 字段非法、gpg 不可用。

### publish-pages

把 staging 不可变合并进构件仓 master 并普通推送。

```
publish-pages --repo <构件仓git worktree路径> --staging <staging/repo目录>
  --manifest <release-manifest.json> --product <产品名> --release-tag vX.Y.Z
  [--remote origin] [--branch master] [--max-retries 3]
```

行为：校验 repo 是当前分支为 `--branch` 的干净 Git worktree（bare 仓、分支不符、工作区有未提交/未跟踪改动都拒绝）；fetch 后 checkout 到最新远端树，检查 `manifests/<product>/<release_tag>.json` 与 staging 中每个 GAV 版本目录，任一已存在（无论完整还是部分）即报不可变冲突（`PublishConflict`）退出并列出冲突路径；先核对 staging 文件集合与 manifest entries 双向一致（多出/缺少都报错一次列全，校验失败前不污染 worktree），通过后再复制 staging 文件与 manifest（等价 rsync 无 `--delete`，不删除目标树其他文件）；之后重建 `maven-metadata.xml` 与四类 checksum（manifest 未登记 `.pom` 或对应 `.asc` 的版本剔除并打 WARNING），校验全部变更文件（所有 entry 含 checksum 伴生自身的 SHA-256 + 全部 checksum 伴生声明摘要），并要求本次 manifest 的全部版本均进入 metadata（被排除即报错终止）；提交（commit message 记录 product、source_repo、release_tag、release_sha 与 staging manifest 的 SHA-256；commit 身份固定为 `wxcount-ci <github-actions[bot]@users.noreply.github.com>`，不依赖环境 git 身份）后普通 `git push`（永不使用 force 参数），被「远端领先」家族拒绝（git 的 `(non-fast-forward)`/`(fetch first)`/`(stale info)` 三种措辞）时丢弃上一轮提交、在最新树上重查冲突并重做全流程，最多 `--max-retries`（缺省 3）次重试；push 成功后 `git ls-remote` 核对远端 SHA 等于本地 commit；随后把目标树大小（`du -sh .`）与对象库统计（`git count-objects -vH`）写入日志，供 Pages 1GB 配额与历史膨胀监控（两者是诊断性质，失败降级为 WARNING 留痕，不影响发布成功）。

非零退出：不可变冲突、重试耗尽、git 失败（错误保留 git stdout/stderr）、checksum 校验失败、远端 SHA 不符、repo 不是干净 worktree。

### verify-pages

匿名只读验证某产品某版本在 Pages 上已发布且完好。

```
verify-pages --base-url https://qiangyt.github.io/maven --product <产品名>
  --release-tag vX.Y.Z --release-sha <40位SHA> --public-key <公钥.asc>
  [--timeout-seconds 180]
```

行为：轮询（默认 180 秒上限、5 秒间隔）下载 manifest——404 视为 Pages 部署尚未完成、继续重试，其余 HTTP/网络错误立即失败；下载到 manifest 后做 schema 校验并核对 product/release_tag/release_sha 与参数逐字符一致（不一致即失败，entries 为空的 manifest 同样拒绝）；随后逐个下载 entries 校验 SHA-256 并重算所有 checksum 伴生文件的声明摘要（manifest 已上线而 entry 缺失立即失败，不重试——manifest 与 entries 同一次 commit 进入 Pages，重试没有意义）；断言每个 POM/JAR 均有对应 `.asc` 并将全部内容写入临时目录做 GPG 验签（与 prepare-pages / rebuild-central 共用同一验签实现，空签名列表拒绝）；再下载每个受影响 artifact 的 `maven-metadata.xml` 及其四类 checksum 伴生，核对 `<versions>` 包含本次发布版本且伴生摘要匹配。匿名 Maven/Gradle 消费验证归属 workflow 层，不在本子命令。轮询耗尽抛 `TimeoutError`（按运行失败退出码 1，消息含 manifest URL）。生产环境 `--base-url` 只接受 `https://`。只读，不申请写凭证、不推送、不改构件仓。

非零退出：任一文件/metadata 缺失、hash 或 checksum 不符、metadata 缺本次版本、manifest 字段不匹配、缺 `.asc` 或验签失败、轮询超时（`TimeoutError`）。

### rebuild-central

从 Pages 已登记文件重建 Maven Central 上传用 bundle，不执行 Maven、不接触源码与私钥。

```
rebuild-central --base-url https://qiangyt.github.io/maven --product <产品名>
  --source-repo <owner/repo> --release-tag vX.Y.Z --release-sha <40位SHA>
  --public-key <公钥.asc> --output <central-bundle.zip>
```

行为：下载并校验 Pages manifest 与全部 entries（product、source_repo、release_tag、release_sha 必须与参数完全一致）；按 entry 原路径写 ZIP 后重新打开，拒绝缺失/多余/重复 entry；逐 entry 核对 SHA-256，断言每个 POM/JAR 都有对应 `.asc` 后执行 GPG 验签；Pages 的 metadata 等非发布文件不进 ZIP。

非零退出：manifest 不存在（提示该版本尚未发布到 Pages）、字段不一致、entry 集合不符、缺 `.asc`、hash 或签名不符。

### upload-central

上传 bundle 到 Maven Central Portal 并轮询到终态。

```
upload-central --bundle <central-bundle.zip>
```

凭证契约：命令行不接受任何 token 参数；未显式传参时读取环境变量 `CENTRAL_TOKEN_USER` 与 `CENTRAL_TOKEN_VALUE`（以 `Authorization: Bearer <base64(user:token)>` 头发送）。

行为：multipart 上传（`publishingType=USER_MANAGED`），HTTP 201 读取纯文本 deployment ID 后立即记入日志，随即轮询状态；只有 `VALIDATED`/`PUBLISHED` 视为成功（此时在 stdout 打印纯文本 deployment ID 并以 0 退出）；`PUBLISHING`/`PENDING`/`VALIDATING` 继续等待；网络中断不自动重传，提示到 Portal 核查。

非零退出：非 201 响应、Portal 返回 `FAILED`（原样输出 errors 与 deployment ID，`CentralDeploymentFailed` 带 `deployment_id` 属性）、状态查询网络/HTTP 错误、未知状态、轮询超时（上述 201 之后的异常均保留 `deployment_id` 属性并在消息中输出该 ID）。

### write-public-settings

生成只含公开仓库的 Maven settings.xml，供源仓 workflow 构建时使用。

```
write-public-settings --output <settings.xml路径>
```

行为：固定写入两个仓库 profile——本构件仓 Pages（`wxcount-maven`）与 Maven Central（`central`），并激活该 profile；文件中不含 `<servers>`、不含任何内网仓库痕迹。

非零退出：输出路径不可写等 IO 失败。

### check-upstreams

发布前预检：源仓公开构建所需的上游内部构件是否已公开可用。

```
check-upstreams --pom-root <源仓根目录> --pages-base-url https://qiangyt.github.io/maven
```

行为：递归读取根 POM 与模块 POM，只读项目级 `<dependencies>`（`<profiles>` 内的依赖不收集），解析 `${property}`/`${project.version}` 钉版（无显式版本的依赖由 dependencyManagement 补版），收集 `groupId=com.wxcount` 的 compile/runtime 内部依赖坐标——本仓 reactor 自有模块不属上游、不收集（其 `${project.version}` 一路指向 `.mvn/maven.config` 的 revision，且由本次构建自身提供）；test/provided/system scope 不纳入（如 kailash 插件 driver 对 `wxcount-common-test` 的 test 依赖），compile 纳入（如 `wxcount-framework-test` 对 kailash 的依赖）。对每个坐标探测 Pages 与 Central 的 POM（`<group 路径>/<artifact>/<version>/<artifact>-<version>.pom`）——两边都 404 时一次列出全部缺失坐标并以非零退出；401/5xx/超时直接失败，不猜测。

非零退出：内部坐标缺失、POM 解析失败（版本无法解析/同坐标双钉版冲突）、探测请求失败、超时。

### check-release-order

多产品按 tag 发布顺序预检：从真实 tag 读取 POM 建依赖图并检查环与上游可用性。

```
check-release-order --release <产品名>=<仓库根目录>=<tag> [--release ... 可重复]
  --pages-base-url https://qiangyt.github.io/maven
```

行为：对每个 `--release` 用 `git show <tag>:<path>` 直接读取 tag 中的 POM（不 checkout、不改工作区），按 check-upstreams 规则收集各产品的内部上游坐标；产品图只在「消费方钉版 == 提供方本次 wave 的 tag 版本（tag 去掉 `v` 前缀）」时建边——钉旧版本（如 wxcount-java 钉上一个已发布的 kailash 版）不建边，因为本次 wave 不提供该版本。环检测先于可用性探测（发现环时输出环路径、不发任何网络请求）；不建边的坐标——旧版本钉版与外部 `com.wxcount` 坐标（如 Camellia）——只做公开可用性检查（Pages/Central 双 404 一次列全失败）。

非零退出：依赖环、缺失上游坐标、同坐标被两个产品同时拥有、tag 或 POM 读取失败。

## keys/

- `wxcount-release.asc`：发布签名的 armor 公钥（只含公钥素材，可安全分发）
- `wxcount-release.fingerprint`：公钥指纹，一行

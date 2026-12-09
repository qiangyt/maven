# maven

wxcount-java、kailash、wxcount-iam 三个产品共享的公共 Maven 构件仓。构件以静态文件形式发布在本仓的 GitHub Pages 上：

- Pages 仓库地址：`https://qiangyt.github.io/maven/`
- 消费 URL 形态：`https://qiangyt.github.io/maven/<groupId 路径>/<artifactId>/<version>/...`（如 `com/wxcount/...`、`com/wxcount/iam/...`）
- 支持产品：`wxcount-java`、`kailash`（`groupId` 为 `com.wxcount`）、`wxcount-iam`（`groupId` 为 `com.wxcount.iam`）

## 用途与边界

- 三个源仓各只构建一次，经发布流水线校验后合并到本仓 Pages；Maven Central 上架通过 Central workflow 从 Pages 已登记的文件重建 bundle 上传，禁止从源码 HEAD 或 tag 重新构建。
- **构件不可变**：同一 `groupId/artifactId/version` 目录一旦存在即拒绝再次发布；发布走普通 git push，本仓分支与 tag 规则集禁止 force-push 和删除。
- 本仓不跑 CI、不做自动清理、不承载使用文档；`tools/` 是三个源仓共享的唯一发布实现，源仓 workflow 以完整 commit SHA 钉住工具版本。

## 消费文档

各产品如何引入依赖、配置仓库、验证签名，请阅读各产品自己的公开文档，本仓不复制消费示例：

- wxcount-java：见 `qiangyt/wxcount-java` 仓库 README 的 Public Maven Repositories 章节
- kailash：见 kailash 文档站 clients 章节（`maven-repository` 页与 Java client 页）
- wxcount-iam：见 `qiangyt/wxcount-iam` 仓库 README 的 Public Maven Repositories 章节

## 签名

所有构件经 GPG 签名，公钥随本仓分发于 `tools/keys/wxcount-release.asc`，指纹：

```
6C1F74FA8C7688861CFD653FF1D76E039925D973
```

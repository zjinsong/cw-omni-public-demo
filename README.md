# 中国区日志接入 Global CloudWatch Omni

面向客户的早期技术 Demo 演示稿，重点介绍跨区域数据接入、IAM 跨分区身份联合和资源识别。

## 打开演示

[在线演示](https://zjinsong.github.io/cw-omni-public-demo/) · [IAM Federation 专页](https://zjinsong.github.io/cw-omni-public-demo/#/4)

下载本仓库后，用 Chrome 或 Edge 打开 `index.html`。无需构建、登录 AWS 或连接外部 CDN。

- `←` / `→` / 空格：翻页；`Home` / `End`：首页 / 末页。
- `F`：全屏；`O`：页面概览；`S`：独立演讲者窗口；`N`：页内讲者备注。
- `#/4`：直接跳到第 4 页。鼠标移至页面底部可看到控制按钮。
- 演讲者窗口如被浏览器阻止，请允许当前页面打开弹窗。

## 内容

1. 中国区日志接入 Global Omni
2. 区域、分区与 Space 的边界
3. 端到端架构图
4. IAM Outbound Identity Federation 时序图
5. Lambda 转发实现
6. 资源身份与资源发现
7. 配置落点与权限边界
8. 当前 Demo 范围与后续方向

## 技术范围

源 EC2 的 JSON 行日志经 CloudWatch Agent、中国区 Logs 订阅和 Lambda 转发到 Global Logs。
Lambda 使用源 STS 签发的短期 JWT 换取目标角色临时凭证；目标侧 Dataset integration
将指定日志组接入 Omni Dataset。资源元数据保留中国区来源。

演示中的 checkout 请求为模拟数据；采集、联合、转发和查询链路已经实际验证。
本仓库提供公开说明和示意片段，不包含可直接部署的基础设施、业务日志或账号配置。
没有接入 Trace 的情况下，资源识别不等于服务拓扑已经建立。

## 公开信息约定

`aaa` 表示源账号或资源，`bbbb` 表示目标账号或资源。所有示例 ARN、实例 ID 和名称都是
占位符，不能直接部署。本仓库不包含真实账号 ID、OIDC issuer、实例 ID、内部路径、
登录域名、个人邮箱、临时令牌或访问凭证，也不包含内部项目的 Git 历史。

## 官方参考

- [AWS Security Blog：跨分区 IAM 出站身份联合](https://aws.amazon.com/cn/blogs/security/simplify-cross-partition-access-with-aws-iam-outbound-identity-federation/)
- [同篇博客的英文入口](https://aws.amazon.com/blogs/security/simplify-cross-partition-access-with-aws-iam-outbound-identity-federation/)
- [CloudWatch Omni 概览](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/cloudwatch-omni.html)
- [接入遥测与 Dataset integration](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/omni-send-telemetry.html)
- [Omni SQL 查询参考](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/omni-sql-query-reference.html)

说明依据 2026-11-28 的技术验证和官方文档。服务能力与可用区域请以官方最新说明为准。
架构图和时序图为本演示重绘，未复制博客原图。

界面基础使用 html-ppt 模板；第三方许可见 [THIRD-PARTY-NOTICES.txt](THIRD-PARTY-NOTICES.txt)。

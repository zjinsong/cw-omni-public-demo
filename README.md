# 中国区接入 Global CloudWatch Omni

本文按执行顺序配置：**中国区 EC2 → CloudWatch Logs → Lambda → Global CloudWatch Logs → Omni**。

- 源区域：`cn-northwest-1`，源账号以 `aaa` 表示。
- 目标区域：`us-east-1`，目标账号以 `bbbb` 表示。
- [单文件 HTML 演示稿](cloudwatch-omni-cn-global.html)：下载这一个文件，用浏览器直接打开。
- `aaa`、`bbbb`、`i-aaa` 均为占位符。真实参数只填写到本地 `config.local.json`。

## 架构与分工

```text
中国区 / aws-cn                              Global / aws

EC2 JSON 日志
  ↓ CloudWatch Agent
中国区日志组
  ↓ 订阅过滤器
Lambda ──过滤 / 打码 / 补资源信息────────────→ Global 日志组
  │                                            ↓ Dataset integration
  ├─ 中国区 STS：GetWebIdentityToken            CloudWatch Dataset
  └─ Global STS：AssumeRoleWithWebIdentity       ↓
     返回 Global 写入角色临时凭证              Omni Space
```

| 配置 | 执行人 | 作用 |
|---|---|---|
| 出站联合、Lambda、日志订阅 | 中国区管理员 | 获取源身份 JWT，处理与转发日志 |
| OIDC provider、Global 写入角色 | Global 管理员 | 信任源角色，授予目标日志组写权限 |
| Dataset integration、Domain、Space | Global 管理员 | 配置 Global 本地的 Omni 数据接入与访问 |
| EC2 文件采集 | 中国区 EC2 管理员 | 将 JSON 行日志写入中国区日志组 |

**Dataset integration 是 Global 本地配置，不参与跨分区身份联合。** 如果 Global 已有 Omni，复用现有 Domain、Space 和 integration，只检查目标日志组是否在接入范围内。

## 文件

```text
config.example.json             参数模板
scripts/configure.py            按步骤配置 IAM、Logs、Lambda、Dataset、Omni
scripts/build_lambda.py         打包 Lambda，包含支持新 STS API 的 SDK
scripts/configure-ec2.sh        在中国区 EC2 追加 Agent 文件采集配置
lambda/handler.py               订阅日志转发器
queries/verify.sql              检查日志与资源信息
queries/errors.sql              按接口统计请求、错误、延迟
tests/test_local.py             本地过滤、信任策略和配置请求检查
cloudwatch-omni-cn-global.html   单文件演示稿
```

## 步骤 0：准备参数与管理环境

执行位置：配置电脑。Python 3.10+；中国区和 Global 管理员分别具有相应资源创建权限。脚本在创建角色后会传递角色，部署人员需有 `iam:PassRole`。EC2 使用自身实例角色，Lambda 使用自身执行角色。

```bash
python -m venv .venv
# Linux / macOS
source .venv/bin/activate
# Windows PowerShell 使用 .venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt

cp config.example.json config.local.json
```

填写 `config.local.json`：

| 参数 | 填写内容 |
|---|---|
| `source_profile` / `target_profile` | 本机两个 AWS SDK / CLI profile |
| `source_account` / `target_account` | 实际账号 ID，替换 aaa / bbbb |
| `instance_id` | 中国区 EC2 实例 ID |
| `source_region` / `target_region` | 采集区域 / Omni 所在区域 |
| `source_log_group` / `target_log_group` | 两侧日志组名称 |
| `audience` | 源令牌和目标 OIDC provider 使用同一值 |
| `source_role` / `target_role` | 本方案专用 Lambda 执行角色 / Global 写入角色 |
| `domain_name` | 仅新建 Omni 时使用，需改为可用的唯一名称 |
| `issuer_url` | 同一电脑执行步骤 1 时自动保存；分工配置时由中国区管理员提供 |

使用现有的登录方式配置两个 profile。以下命令应分别返回源账号和目标账号：

```bash
aws sts get-caller-identity --profile source-cn --region cn-northwest-1
aws sts get-caller-identity --profile target-global --region us-east-1
python scripts/configure.py check
```

检查结果：profile 的账号和分区匹配，SDK 支持 `GetWebIdentityToken`。参数仍为 aaa / bbbb 时脚本会停止。

脚本只执行指定步骤；使用配置中的角色名创建或更新角色。请使用本方案专用名称。生成策略与资源状态保存在忽略提交的 `build/`。

## 步骤 1：中国区启用出站联合，配置源角色

执行人：中国区管理员。

```bash
python scripts/configure.py source
```

脚本依次执行：

1. `GetOutboundWebIdentityFederationInfo`：读取源账号的 issuer。
2. 如果出站联合尚未开启，执行 `EnableOutboundWebIdentityFederation`。
3. 创建 / 更新 Lambda 执行角色，信任 `lambda.amazonaws.com`。
4. 授予该角色自身 Lambda 日志权限与 `sts:GetWebIdentityToken`。
5. 将 issuer URL 写入 `build/state.json`，将策略导出到 `build/source-*.json`。

`GetWebIdentityToken` 权限限制：

```json
{
  "ForAllValues:StringEquals": {"sts:IdentityTokenAudience": "aaa-omni"},
  "Null": {"sts:IdentityTokenAudience": "false"},
  "NumericLessThanEquals": {"sts:DurationSeconds": 300},
  "StringEquals": {"sts:SigningAlgorithm": "ES384"}
}
```

检查：`build/state.json` 有 `issuer_url`；源角色有 `OmniLogAccess` 内联策略。出站联合是账号级配置，已开启时直接复用，不关闭或替换。

两位管理员分开执行时，中国区管理员提供 **issuer URL、源角色 ARN、audience、源区域**。Global 管理员将 issuer URL 填入自己的 `config.local.json`。无需传递任何密钥或 JWT。

## 步骤 2：Global 注册 OIDC provider，配置日志写入角色

执行人：Global 管理员。

```bash
python scripts/configure.py target
```

脚本依次执行：

1. 以源 issuer 注册 OIDC provider；如果已存在，仅在需要时追加 `audience`，保留原 client ID。
2. 创建 / 更新 Global 写入角色。
3. 在信任策略中同时校验以下值：

| Claim | 必须匹配 |
|---|---|
| `sub` | 中国区 Lambda 执行角色的完整 `arn:aws-cn:iam::aaa:role/...` |
| `aud` | 配置中的 `audience` |
| `source_region` | 中国区源区域，例如 `cn-northwest-1` |

4. 仅授予目标日志组的 `logs:CreateLogStream`、`logs:PutLogEvents`。
5. 创建目标日志组并设置保留天数。

检查：`build/target-trust.json` 中 issuer、源角色和区域正确；Global 日志组存在。

运行时调用顺序：

```text
中国区 Lambda → 中国区区域 STS → JWT
中国区 Lambda → Global 区域 STS + JWT → Global 写入角色临时凭证
中国区 Lambda → Global Logs PutLogEvents（用临时凭证签名）
```

脚本不在中国区保存 Global 长期访问密钥。转发器创建 Global STS 客户端时使用 `UNSIGNED`，由 `AssumeRoleWithWebIdentity` 验证 JWT。

## 步骤 3：打包与部署中国区 Lambda

执行人：中国区管理员。

```bash
python scripts/build_lambda.py
python scripts/configure.py deploy
```

打包脚本将 `handler.py` 与 `boto3==1.44.13` 放入 `build/forwarder.zip`，避免 Lambda 自带 SDK 缺少新 STS API。

部署参数：Python 3.12、256 MB、60 秒；处理函数 `handler.lambda_handler`。环境变量：

| 变量 | 来源 |
|---|---|
| `SOURCE_REGION` / `SOURCE_LOG_GROUP` | 中国区采集区域与日志组 |
| `DEST_REGION` / `DEST_LOG_GROUP` | Global 目标区域与日志组 |
| `DEST_ROLE_ARN` | 步骤 2 的 Global 写入角色 |
| `AUDIENCE` | 两侧共同使用的 audience |

检查：Lambda 为 Active，最近一次更新成功。角色刚创建时可能需要等待 IAM 传播。

## 步骤 4：中国区配置 Logs 订阅

执行人：中国区管理员。

```bash
python scripts/configure.py subscription
```

脚本创建源日志组，并执行：

1. 给 Lambda 增加 `logs.<源区域>.amazonaws.com.cn` 调用授权，限制源账号与源日志组 ARN。
2. 创建日志订阅 `aaa-to-global`。
3. 设置过滤模式 `{ $.level = * }`，将含 `level` 的 JSON 事件发送到 Lambda。

检查：源日志组的 Subscription filters 中有该订阅，目标是本方案 Lambda。

转发器会解压订阅批次、执行字段白名单与字符串打码、补充资源信息，然后写入 Global。新增业务字段时，同步修改 `lambda/handler.py` 的 `ALLOWED_FIELDS` 并重新打包、部署。

## 步骤 5：中国区 EC2 配置文件采集

执行位置：中国区 EC2。实例需附加 IAM 实例角色，并具备 `CloudWatchAgentServerPolicy`。此策略属于中国区分区，ARN 为 `arn:aws-cn:iam::aws:policy/CloudWatchAgentServerPolicy`。

实例角色的权限附加示例（将 `aaa-ec2-role` 替换为实例使用的角色名）：

```bash
aws iam attach-role-policy --profile source-cn \
  --role-name aaa-ec2-role \
  --policy-arn arn:aws-cn:iam::aws:policy/CloudWatchAgentServerPolicy
```

如实例尚未绑定角色，在 EC2 控制台通过 **操作 → 安全 → 修改 IAM 角色** 绑定具有 EC2 信任关系的实例角色。

如果未安装 Agent，以下是 **Ubuntu x86-64** 的下载与安装示例。其他系统使用官方[下载表](https://docs.amazonaws.cn/AmazonCloudWatch/latest/monitoring/download-CloudWatch-Agent-on-EC2-Instance-commandline-first.html)对应的软件包，并按该页说明验证签名。

```bash
curl -fLo /tmp/amazon-cloudwatch-agent.deb \
  https://s3.cn-north-1.amazonaws.com.cn/amazoncloudwatch-agent/ubuntu/amd64/latest/amazon-cloudwatch-agent.deb
sudo dpkg -i /tmp/amazon-cloudwatch-agent.deb
```

确认应用持续写入 JSON 行文件，每行一个对象，例如：

```json
{"level":"INFO","service":"checkout","route":"/api/pay","status":200,"latency_ms":120,"msg":"ok"}
```

把 `scripts/configure-ec2.sh` 复制到源 EC2，指定实际文件与源日志组：

```bash
bash configure-ec2.sh /absolute/path/app.jsonl /aaa/omni/ec2
```

脚本使用 `append-config` 追加配置；保留 Agent 已有采集项。关键配置为：

```json
{
  "file_path": "/absolute/path/app.jsonl",
  "log_group_name": "/aaa/omni/ec2",
  "log_stream_name": "{instance_id}"
}
```

检查：中国区日志组出现以 EC2 实例 ID 命名的日志流，且持续收到新记录。Agent 的运行用户需有源文件读取权限。

## 步骤 6：Global 管理员配置 Omni

### 已有 Omni

1. 打开 `us-east-1` 的 CloudWatch / Omni 配置，确认使用目标账号、目标区域的 Space。
2. 检查该区域已有 Dataset integration 的执行角色。
3. 确认该角色的 `logs:IntegrateWithDataset` 权限覆盖 `/bbbb/omni/ec2`。
4. 已覆盖时不需要新增 Dataset 角色；未覆盖时在现有策略中追加目标日志组 ARN，保留其他日志组授权。
5. 给演示用户授予该 Space 的访问权限。

```bash
python scripts/configure.py dataset
```

如果已有 integration，脚本只显示其角色并提示检查范围，不覆盖现有角色与权限。

### 新建 Omni

推荐 Global 管理员在控制台完成：

1. 在目标区域打开 **CloudWatch → Settings → Omni → Get started**。
2. 选择 Account domain，填写 Domain 名称。
3. 完成权限步骤，创建 Space，确认账号与区域。
4. 控制台会配置所需角色和 Dataset integration；再检查目标日志组是否纳入范围。
5. 从控制台打开 Space；需要团队 SSO 时配置同区域 IAM Identity Center。

如果需要通过脚本创建，先创建 integration，再创建仅启用 IAM 登录的 Domain / Space：

```bash
python scripts/configure.py dataset
python scripts/configure.py omni
```

脚本输出 Domain / Space ID，保存在 `build/state.json`。如果已经有 Domain，可以在 `config.local.json` 填写 `domain_id`。如已存在目标 Space，请直接使用控制台，不再执行 `omni` 创建步骤。

Dataset 角色信任 `logs.amazonaws.com`，权限为指定日志组的 `logs:IntegrateWithDataset` 及 `cloudwatch:PutRecords`。Space 角色信任 `cloudwatch.amazonaws.com`，附加 `CloudWatchOmniSpaceAccessPolicy`。二者均为 **Global 本地角色**。

检查：Domain 和 Space 均为 Active，用户可进入 Space。

## 步骤 7：检查端到端日志与资源发现

先等待源 EC2 产生几条新日志，再执行：

```bash
python scripts/configure.py verify
```

脚本读取中国区和 Global 的实例日志流，并通过 Omni SQL 查询最近 15 分钟的数据。也可以在 Omni Explore 的 SQL 编辑器运行 [queries/verify.sql](queries/verify.sql)。

检查三项：

1. **数据到达**：Global 日志中能看到与源日志一致的 `trace_id` / 业务字段。
2. **来源正确**：`resource.cloud.region` 是中国区；`cloud.resource_id` 保留 `arn:aws-cn:ec2:...`。
3. **资源可见**：Settings → Ingestion → AWS → Application 中出现源 EC2。

资源信息由 Lambda 从订阅事件 `owner`、实例日志流名与 `SOURCE_REGION` 生成：

```json
{
  "resource": {
    "cloud.provider": "aws",
    "cloud.platform": "aws_ec2",
    "cloud.account.id": "aaa",
    "cloud.region": "cn-northwest-1",
    "cloud.resource_id": "arn:aws-cn:ec2:cn-northwest-1:aaa:instance/i-aaa",
    "host.id": "i-aaa"
  }
}
```

正文自己提供的 `resource` 不透传，避免覆盖采集链路生成的来源。只对配置的源日志组、合法实例 ID 日志流补充资源信息。其他日志流仍可转发，但不按 EC2 识别。

## 操作注意与排查

| 现象 / 配置点 | 检查 |
|---|---|
| 无法换取 Global 临时凭证 | issuer、audience、源角色 ARN、`source_region` 是否与信任策略一致 |
| 调用 `GetWebIdentityToken` 失败 | SDK 版本；使用源区域 STS 端点；源角色权限与出站联合开关 |
| Lambda 跨区调用超时 | 中国区 Lambda 能否访问 Global STS 和 Logs；如放入 VPC，检查出站网络 |
| Agent 有数据，Lambda 不触发 | 日志是否为 JSON，是否带 `level`；订阅授权的区域服务主体和 SourceArn |
| Global 有日志，Omni 查不到 | 目标账号 / 区域；Dataset integration 角色是否覆盖目标日志组；等待接入生效 |
| SQL 返回空结果 | 使用 `logs.default`，设置 `@timestamp` 上下界，检查时间范围 |
| 资源列表为空 | 日志是否带 `resource`；Agent 日志流是否使用 `{instance_id}` |
| 资源出现但没有调用拓扑 | 当前接入的是日志；服务调用拓扑还需 Trace |
| 订阅重试出现重复记录 | Logs 订阅按至少一次投递；当前转发器未去重，统计时需考虑重复 |
| 大量日志写入失败 | 当前代码每个订阅批次调用一次 PutLogEvents；高吞吐时按 API 限额拆批 |
| 目标日志组已用自管 KMS 密钥 | 按官方文档补充 Dataset / KMS 权限 |

资源身份会包含源账号与实例标识；按需调整允许传输的字段。只在源侧处理过的业务正文会进入目标日志组。

## 本地检查与后续更新

```bash
python -m unittest discover -s tests -v
python -m compileall -q scripts lambda
```

更新过滤或资源映射后：

```bash
python scripts/build_lambda.py
python scripts/configure.py deploy
```

更换源日志组时，同步修改配置、订阅与 Agent 采集项。若已存在固定 Lambda 授权且来源不符，脚本会停止，由管理员检查后再修改。

## 官方参考

- [AWS Security Blog：Simplify cross-partition access with AWS IAM outbound identity federation](https://aws.amazon.com/cn/blogs/security/simplify-cross-partition-access-with-aws-iam-outbound-identity-federation/)
- [IAM 出站联合配置](https://docs.aws.amazon.com/IAM/latest/UserGuide/id_roles_providers_outbound_getting_started.html)
- [GetWebIdentityToken API](https://docs.aws.amazon.com/STS/latest/APIReference/API_GetWebIdentityToken.html)
- [CloudWatch Agent 中国区软件下载](https://docs.amazonaws.cn/AmazonCloudWatch/latest/monitoring/download-CloudWatch-Agent-on-EC2-Instance-commandline-first.html)
- [Omni 单账号配置与角色](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/omni-set-up-omni-for-a-single-account.html)
- [Dataset integration 配置](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/omni-send-telemetry.html)
- [Omni SQL 参考](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/omni-sql-query-reference.html)
- [CloudWatch Logs 订阅过滤器](https://docs.aws.amazon.com/AmazonCloudWatch/latest/logs/SubscriptionFilters.html)
- [PutLogEvents API 与批次限额](https://docs.aws.amazon.com/AmazonCloudWatchLogs/latest/APIReference/API_PutLogEvents.html)

HTML 的模板许可见 [THIRD-PARTY-NOTICES.txt](THIRD-PARTY-NOTICES.txt)。

# 中国区遥测接入 Global CloudWatch Omni

中国区 EC2 使用 ADOT 自动采集 HTTP Trace 和 Metrics，连同业务日志经 CloudWatch Agent、Logs 订阅和 Lambda 过滤后接入 Global CloudWatch Omni。完整链路见 [遥测接入配置](docs/telemetry.md)。Lambda 使用 IAM 出站身份联合获取目标角色临时凭证，无需配置 Global 长期访问密钥。

[故障排查演示](docs/incident-demo.md) · [HTML 演示稿](Cloudwatch-Omni-cn-global.html) · [参数模板](config.example.json) · [转发器源码](lambda/handler.py)

## 架构流程

![中国区日志接入 Global CloudWatch Omni 架构流程图](docs/images/architecture.svg)

### IAM / STS 跨分区身份认证

![IAM STS 跨分区身份认证流程图](docs/images/identity-federation.svg)

两个转发 Lambda 均使用中国区执行角色调用 `GetWebIdentityToken`，取得 JWT 后向 Global STS 调用 `AssumeRoleWithWebIdentity`。Global 校验来源 issuer 签名及 `sub`、`aud`、`source_region` 信任条件，返回目标角色临时凭证；Lambda 使用临时凭证签名写入 Logs / OTLP，无需保存 Global 长期密钥。


<details>
<summary>查看可编辑流程图</summary>

```mermaid
flowchart LR
    subgraph CN["AWS 中国 · cn-northwest-1"]
        EC2["EC2 应用 · Logs / Traces / Metrics"] --> AGENT["CloudWatch Agent"]
        AGENT --> CLOG["中国区日志组"]
        CLOG -->|"业务日志订阅"| FN["日志 Lambda：过滤 / 打码"]
        EC2 --> ADOT["ADOT 自动埋点 · OTLP/HTTP"]
        ADOT --> SPOOL["本机适配器 · JSONL"]
        SPOOL --> AGENT
        AGENT --> TLOG["Trace / Metric 日志组"]
        TLOG -->|"订阅触发"| TFN["遥测 Lambda：结构校验 / 白名单"]
        FN -.->|"GetWebIdentityToken"| CSTS["中国区 STS"]
        CSTS -.->|"短期 JWT"| FN
    end
    subgraph GLOBAL["AWS Global · us-east-1"]
        OIDC["来源 OIDC provider"] -.-> GSTS["Global STS"]
        ROLE["Global 日志写入角色"] -.->|"信任与权限策略"| GSTS
        GLOG["Global 日志组"] --> INTEGRATION["Dataset integration"]
        SPANS["Global aws/spans"] --> INTEGRATION
        SPANS --> RED["原生 span metrics"]
        METRICS["Global CloudWatch Metrics"] --> OMNI
        RED -->|"Services Health"| OMNI
        INTEGRATION --> DATASET["CloudWatch Dataset"]
        DATASET --> OMNI["Omni Space"]
    end
    FN -.->|"AssumeRoleWithWebIdentity"| GSTS
    GSTS -.->|"角色临时凭证"| FN
    FN -->|"过滤、打码、资源标识 · PutLogEvents"| GLOG
    TFN -.->|"同一身份联合流程"| GSTS
    GSTS -.->|"角色临时凭证"| TFN
    TFN -->|"SigV4 OTLP Traces"| SPANS
    TFN -->|"SigV4 OTLP Metrics"| METRICS
```

</details>

ADOT 自动生成 `http.server.request.duration` 直方图，每 10 秒经 OTLP 导出；不再使用 EventBridge 定时拉取中国区指标。Global 另外从 Trace 派生 Services 服务指标，两组指标按 scope 区分，不能混加。

两个 Lambda 分别负责业务日志过滤打码，以及 Trace / Metric 结构校验和跨分区转发。自动埋点入口为 [auto_app.py](examples/checkout/auto_app.py)，由 `opentelemetry-instrument` 启动。下文步骤 1–7 部署日志基础链路，自动埋点与遥测函数按 [telemetry.md](docs/telemetry.md) 配置。

实线为遥测路径，虚线为身份与授权路径。日志与 Trace 经 Dataset integration 接入；Metrics 由 Omni 直接查询。Dataset integration、Domain 和 Space 均在 Global 目标账号、目标区域配置；它们不参与跨分区身份联合。

## 部署范围

| 位置 | 资源 | 配置责任 |
|---|---|---|
| 中国区 | EC2、ADOT、本机 OTLP 适配器、Agent、源日志组、订阅、两个 Lambda、状态表及执行角色 | 中国区管理员 |
| Global | 来源 OIDC provider、日志写入角色、目标日志组 | Global 管理员 |
| Global | Dataset integration、Domain、Space、用户访问权限 | Global 管理员；已开通时复用 |

示例区域为宁夏 `cn-northwest-1` 与 Global `us-east-1`。实际账号、实例和角色参数在本地 `config.local.json` 中配置，不需要提交到仓库。

## 1. 准备环境与参数

**执行位置：** 管理工作站。需要 Python 3.10+、两个分区的管理身份，以及对应的 IAM、Lambda、Logs、Omni 配置权限；传递执行角色还需 `iam:PassRole`。

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
cp config.example.json config.local.json
```

Windows PowerShell 使用 `.venv\Scripts\Activate.ps1` 激活环境。

编辑 `config.local.json`：

| 参数 | 内容 |
|---|---|
| `source_profile`、`target_profile` | 中国区与 Global 的本地 AWS profile |
| `source_account`、`target_account` | 对应账号 ID |
| `source_region`、`target_region` | 日志采集区域与 Omni 所在区域 |
| `instance_id` | 源 EC2 实例 ID |
| `source_log_group`、`target_log_group` | 源日志组与目标日志组 |
| `source_role`、`target_role` | Lambda 执行角色与 Global 日志写入角色 |
| `audience` | 令牌受众；源权限、OIDC provider、目标信任策略必须一致 |
| `issuer_url` | 源账号出站联合 issuer；步骤 2 自动读取，分工配置时由源管理员提供 |
| `domain_name`、`space_name` | 仅新建 Omni 时使用；Domain 名称需唯一 |

```bash
aws sts get-caller-identity --profile source-cn --region cn-northwest-1
aws sts get-caller-identity --profile target-global --region us-east-1
python scripts/configure.py check
```

**完成条件：** 两个 profile 指向预期账号与分区，SDK 包含 `GetWebIdentityToken`。两侧分别管理时，由各自管理员确认本侧身份；后续步骤仅使用相应 profile。

## 2. 配置中国区出站联合与执行角色

**执行方：** 中国区管理员。

```bash
python scripts/configure.py source
```

该步骤读取或开启账号级出站联合，创建 Lambda 执行角色，并授予：

- 自身 `/aws/lambda/<function_name>` 日志组的运行日志权限。
- `sts:GetWebIdentityToken`，限定 audience、ES384 和不超过 300 秒的令牌时长。

**完成条件：** `build/state.json` 包含 issuer URL；`build/source-trust.json` 和 `build/source-permissions.json` 已生成；执行角色具有相应策略。

向 Global 管理员提供四项配置：**issuer URL、源角色 ARN、audience、源区域**。分工执行时，将 issuer URL 填入 Global 管理员本地配置文件的 `issuer_url`。

## 3. 配置 Global OIDC 信任与日志写入权限

**执行方：** Global 管理员。

```bash
python scripts/configure.py target
```

该步骤注册或复用来源 issuer 的 OIDC provider，配置 audience，创建写入角色和目标日志组。已有 provider 的其他 client ID 保留。

写入角色的信任条件：

| 条件 | 匹配对象 |
|---|---|
| `sub` | 中国区 Lambda 执行角色的完整 ARN |
| `aud` | 约定的 audience |
| `source_region` | 中国区源区域 |

生成的信任策略使用 issuer 主机名作为条件键前缀：

```json
{
  "StringEquals": {
    "<ISSUER_HOST>:sub": "arn:aws-cn:iam::<SOURCE_ACCOUNT_ID>:role/CloudWatchOmniForwarderRole",
    "<ISSUER_HOST>:aud": "cloudwatch-omni-ingest",
    "<ISSUER_HOST>:source_region": "cn-northwest-1"
  }
}
```

写入权限限定为目标日志组的 `logs:CreateLogStream` 与 `logs:PutLogEvents`。

```mermaid
sequenceDiagram
    participant L as 中国区 Lambda
    participant S as 中国区 STS
    participant T as Global STS
    participant C as Global CloudWatch Logs
    L->>S: GetWebIdentityToken
    S-->>L: 签名 JWT
    L->>T: AssumeRoleWithWebIdentity（JWT、目标角色 ARN）
    Note over T: 校验 issuer 签名、sub、aud、source_region
    T-->>L: 目标角色临时凭证
    L->>C: 使用临时凭证签名调用 PutLogEvents
```

**完成条件：** 目标日志组存在；`build/target-trust.json` 中来源角色、区域和 audience 正确。JWT 与 Global 会话凭证分别过期；转发器缓存会话凭证，并在到期前五分钟刷新。

## 4. 部署 Lambda 与源日志订阅

**执行方：** 中国区管理员。

```bash
python scripts/build_lambda.py
python scripts/configure.py deploy
python scripts/configure.py subscription
```

打包脚本包含 `boto3==1.44.13`，部署参数为 Python 3.12、256 MB、60 秒，入口为 `handler.lambda_handler`。

| Lambda 环境变量 | 配置来源 |
|---|---|
| `SOURCE_REGION`、`SOURCE_LOG_GROUP` | 中国区源区域与日志组 |
| `DEST_REGION`、`DEST_LOG_GROUP` | Global 目标区域与日志组 |
| `DEST_ROLE_ARN` | Global 日志写入角色 |
| `AUDIENCE` | 两侧约定的 audience |

订阅模式为 `{ $.level = * }`。Lambda 的调用授权使用 `logs.<源区域>.amazonaws.com.cn` 服务主体，并限定源账号、源日志组 ARN。

**完成条件：** Lambda 为 Active，最近更新成功；源日志组存在 `forward-to-global` 订阅。Lambda 可以访问 Global 区域的 STS 与 Logs 端点。

## 5. 配置中国区 EC2 文件采集

**执行位置：** 源 EC2。使用实例角色向中国区 CloudWatch Logs 写入日志。

1. 为实例绑定 EC2 实例角色，附加中国区 `CloudWatchAgentServerPolicy`。
2. 安装 CloudWatch Agent；已有 Agent 可直接复用。
3. 确认应用文件每行一个 JSON 对象，包含 `level`。
4. 追加文件采集配置，日志流名称使用 `{instance_id}`。

Ubuntu x86-64 安装示例；其他系统与架构使用官方[软件下载表](https://docs.amazonaws.cn/AmazonCloudWatch/latest/monitoring/download-CloudWatch-Agent-on-EC2-Instance-commandline-first.html)的安装包和签名验证说明：

```bash
curl -fLo /tmp/amazon-cloudwatch-agent.deb \
  https://s3.cn-north-1.amazonaws.com.cn/amazoncloudwatch-agent/ubuntu/amd64/latest/amazon-cloudwatch-agent.deb
sudo dpkg -i /tmp/amazon-cloudwatch-agent.deb
```

将 `scripts/configure-ec2.sh` 复制到 EC2，指定实际日志文件：

```bash
bash configure-ec2.sh /var/log/application/app.jsonl /omni/source/ec2
```

脚本使用 `append-config`，保留 Agent 已有采集配置。实例角色的托管策略 ARN 为 `arn:aws-cn:iam::aws:policy/CloudWatchAgentServerPolicy`。

**完成条件：** 源日志组出现以实例 ID 命名的日志流，并持续写入新记录。

## 6. 配置 Global Omni 数据接入

**执行方：** Global 管理员。此步骤属于 Global 本地服务配置。

### 已开通 Omni

1. 确认使用目标账号、目标区域的 Space。
2. 检查该区域 Dataset integration 的执行角色。
3. 确认 `logs:IntegrateWithDataset` 的资源范围覆盖目标日志组。
4. 未覆盖时，在现有策略中追加目标日志组，保留原授权。
5. 为使用者授予 Space 访问权限。

```bash
python scripts/configure.py dataset
```

已有 integration 时，该命令仅显示角色与待检查的日志组，不修改其角色或策略。已覆盖目标日志组时，无需新增 Dataset 角色。

### 尚未开通 Omni

在 Global 目标区域打开 **CloudWatch → Settings → Omni**，创建 Account domain 与 Space，完成权限配置。控制台会配置所需角色和 Dataset integration；然后检查日志组接入范围。

需要通过脚本创建时，执行：

```bash
python scripts/configure.py dataset
python scripts/configure.py omni
```

`omni` 步骤创建使用 IAM 登录的 Domain / Space；已有目标 Space 时跳过。若复用 Domain，在配置中填写 `domain_id`。

| Global 本地角色 | 信任主体 | 用途 |
|---|---|---|
| Dataset 执行角色 | `logs.amazonaws.com` | 指定日志组的 `logs:IntegrateWithDataset` 与 `cloudwatch:PutRecords` |
| Space 访问角色 | `cloudwatch.amazonaws.com` | 附加 `CloudWatchOmniSpaceAccessPolicy`，供 Space 操作与查询 |

**完成条件：** Domain 和 Space 为 Active；用户可登录；目标日志组在 Dataset 接入范围内。

## 7. 验证日志传输与资源识别

源应用产生新日志后执行：

```bash
python scripts/configure.py verify
```

分别检查以下结果，不能仅根据命令退出状态判断接入成功：

| 检查项 | 通过标准 |
|---|---|
| 中国区采集 | 源实例日志流持续有新记录 |
| Global 写入 | 目标流中能找到对应 `trace_id` 或业务字段 |
| Omni 查询 | [verify.sql](queries/verify.sql) 返回最近日志 |
| 来源身份 | `resource` 保留源账号、源区域、`arn:aws-cn:ec2:...` |
| 资源发现 | Settings → Ingestion → AWS → Application 可见源 EC2 |

资源发现只表示日志来源已识别，不会同步中国区 EC2 的控制面资源、指标或 Trace。

业务日志经白名单与打码后转发。Lambda 根据订阅事件的 `owner`、实例日志流名和源区域配置生成 `resource`；正文中的同名字段不覆盖这些来源信息。新增业务字段需同步调整 `ALLOWED_FIELDS`。

## 常见问题

| 现象 | 检查方向 |
|---|---|
| Global STS 拒绝联合 | issuer、源角色 ARN、audience、`source_region` 与信任策略是否一致 |
| 源 STS 无法签发 JWT | 出站联合开关、角色权限、SDK 版本、源区域端点 |
| Lambda 调用 Global 超时 | 出站网络；VPC 内的路由与 NAT 配置 |
| 源日志存在但订阅不触发 | JSON 格式、`level` 字段、区域服务主体、Lambda 资源授权 |
| Global 有日志但 Omni 返回空 | Space 的账号与区域、Dataset 角色授权、查询时间范围 |
| 资源列表为空 | `resource` 字段、源日志组映射、实例 ID 日志流名称 |
| 有 EC2 来源但没有调用拓扑 | 当前接入的是日志；调用拓扑需额外接入 Trace |

## 脚本与运行说明

- [configure.py](scripts/configure.py)：每次只执行指定步骤；使用配置中的资源名创建或更新角色。生成策略与资源状态在 `build/`，不提交仓库。
- [build_lambda.py](scripts/build_lambda.py)：生成 `build/forwarder.zip`；修改转发器后重新打包并执行 `deploy`。
- [configure-ec2.sh](scripts/configure-ec2.sh)：追加 Agent 文件采集项。
- [handler.py](lambda/handler.py)：JSON 过滤、打码、资源信息补充、临时凭证缓存与日志写入。
- [errors.sql](queries/errors.sql)：按接口统计请求、错误与延迟。

日志订阅按至少一次投递，当前转发器未做去重。当前每个订阅批次执行一次 `PutLogEvents`，扩展吞吐时需按 API 限额拆批。目标日志使用自管 KMS 密钥时，按官方文档补充相关权限。

本地检查：

```bash
python -m unittest discover -s tests -v
```

## 官方参考

- [IAM 跨分区出站身份联合](https://aws.amazon.com/cn/blogs/security/simplify-cross-partition-access-with-aws-iam-outbound-identity-federation/)
- [IAM 出站联合配置](https://docs.aws.amazon.com/IAM/latest/UserGuide/id_roles_providers_outbound_getting_started.html)
- [GetWebIdentityToken API](https://docs.aws.amazon.com/STS/latest/APIReference/API_GetWebIdentityToken.html)
- [Omni 单账号设置](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/omni-set-up-omni-for-a-single-account.html)
- [Dataset integration 配置](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/omni-send-telemetry.html)
- [Omni SQL](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/omni-sql-query-reference.html)
- [CloudWatch Logs 订阅](https://docs.aws.amazon.com/AmazonCloudWatch/latest/logs/SubscriptionFilters.html)
- [PutLogEvents API](https://docs.aws.amazon.com/AmazonCloudWatchLogs/latest/APIReference/API_PutLogEvents.html)

[第三方模板许可](THIRD-PARTY-NOTICES.txt)

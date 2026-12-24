# NeuroBuddie N1 视频制作工作台

开发版入口是 `/video-production`，也可从导航进入「视频制作」。从现有飞书人员目录选人进入对应工作区，可以随时切换。内网选人允许访问所选人员的工作区。选人会话可以操作脚本、项目和素材，可用平台账号为模拟账号。项目保存原稿、N1 模板规则、简述与每次脚本修订。每个平台任务固定使用提交时的脚本版本、镜头、已选素材、账号授权和预算。

## 4003 验收

开发版现有容器启动后，从服务器的开发 checkout 运行以下命令。它使用已有的 `output/creation-smoke-20260910/test.mp4`。测试用账号、项目、素材和任务会在结束后清理。

```sh
docker-compose -p short-video-analyzer-dev -f docker-compose.yml -f docker-compose.proxy-dev.yml exec -T web python scripts/test_production_workbench.py
```

模拟操作走固定测试视频。即梦和 Vidu 使用 `jimeng-preflight-4003` 的受保护宿主机套接字，更新其 Python 实现后需由宿主机用户运行 `systemctl --user restart jimeng-preflight-4003`。既有预检 HTTP 路由仍仅供本机运维。全量验收使用隔离测试会话和模拟任务，`accept_operator_jobs()` 和 `accept_local_contracts()` 使用内存桩验证真实调用协议。

需要截图时，在 `exec -T web` 后使用 `env WORKBENCH_EVIDENCE=1 python scripts/test_production_workbench.py`。截图保存到命令打印的 `/workspace/output/workbench-evidence-*`。

同时设置 `WORKBENCH_VISUAL_DIR` 可验收实际素材的桌面与手机布局。目录须位于 `/workspace/output`，存放已脱敏的产品图片和静音视频。验收账号与上传记录会在结束后清理。

## 受保护配置

在环境数据卷的 `production-workbench/runtime.json` 配置以下字段，文件权限为 `0600`。开发版使用 `data-dev`。账号白名单默认只有三个模拟账号。

| 字段 | 用途 |
| --- | --- |
| `oauth` | 供需要本人身份核验的管理及真实平台授权使用。配置飞书自建应用的 `client_id`、`client_secret`、团队 `tenant` 和 `redirect_uri`，登记 HTTPS 回调 `/api/video-production/oauth/callback`。 |
| `asset_managers` | 团队 `tenant_key` 到素材管理员 `open_id` 数组的映射。仅管理员可把素材标为 N1 基础素材。 |
| `accounts` | 私有平台账号白名单。每个条目包含 `id`、`label`、`tenant`、`owners`（有权使用的飞书 `open_id` 数组）、`platform`、`profile` 和 `binding`（32 位小写十六进制）。更换平台授权时换掉对应的 `binding`。 |
| `mock_fixture` | 容器内经管理员核实的非敏感 MP4 绝对路径。 |
| `platform_status_pending` | 按平台登记尚未授权的只读观察编号，例如 `{"jimeng": [3]}`。待授权条目不计入真实已配置账号数，也不调用上游。 |
| `text_live` | 管理员允许后，使用项目已有 DeepSeek 文本服务做局部重制。 |
| `text_owners` | 可选。团队 `tenant_key` 到飞书已核验文本操作员 `open_id` 数组的映射。内网选人会话使用独立操作授权。 |
| `live` | 管理员允许真实付费生成的总开关。即梦和 Vidu 还要求宿主机 `~/.local/state/production-workbench/live-enabled`。 |

## 操作员入口

在已建立开发版 SSH 转发的电脑打开 `http://127.0.0.1:44003/video-production`。其他已获开发服务器 SSH 权限的电脑可用自己的登录方式运行 `ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:44003:127.0.0.1:4003 openclaw@192.168.1.254`。选择当前工作区，在顶部点「启用真实制作」并确认。授权作用于当前浏览器工作区会话，有效期一小时。切人或退出会结束该会话。该授权只开放制作和制作账号授权控制，素材管理仍按现有飞书身份和管理员清单校验。

现有草稿在「分镜」中查看和编辑原稿，可选「从原稿拆分镜」免费预览，或直接手动编辑。确认「应用为新分镜版本」后可逐镜编辑，并在「版本记录」恢复旧版本。生成确认单显示实际提交的画面、对白和提示词。

4003 的内网 HTTP 入口复用邻聊和云盘的飞书目录。服务端按选中的飞书标识读写工作区。需要本人身份核验的操作依赖独立的飞书 OAuth 会话，按飞书核验的 `tenant_key` / `open_id` 处理。 [飞书网站身份验证](https://open.feishu.cn/document/ukTMukTMukTM/uETOwYjLxkDM24SM5AjN)

「平台与账号」在没有项目时也可进入。它读取 LibTV 只读账号池和受保护 CLI 的账号配置，只展示编号、授权状态、可查询余额和核验时间。连接数以全部真实账号位为分母，包含待授权和过期账号位，模拟账号独立统计。逐账号刷新只调用只读接口。相同账号 12 秒内共用结果，断连时保留上次可用余额并标明时间。该页面的状态列表独立于实际生成账号授权。

部署本人 OAuth 时使用 HTTPS 来保护 OAuth state 与会话 Cookie。飞书要求回调地址登记到应用白名单。 [飞书访问凭证文档](https://open.feishu.cn/document/server-docs/api-call-guide/calling-process/get-access-token)

素材库默认打开 NeuroBuddie N1。图片和视频归属于产品，项目可以按权限引用它们。产品上传默认完全共享，个人素材入口默认仅自己可见。上传前可以选择三档权限，所有者或素材管理员可以调整已有素材的产品归属，共享范围随素材保留。带 N1 基础素材标记的旧记录自动归入 N1。其他旧记录保留原权限和个人素材归属。

可以在同一批选择 JPG、PNG 和 MP4。队列使用开始时的工作区、归属和共享范围，成功项会独立保存。失败项可单独重试，文件名相同的素材分别保存。切换人员会清空本页旧队列和预览。

工作台分为素材库、分镜和生成与任务。素材库可以批量选取或拖放文件，展开所选素材库的批次后可重试单个失败文件。分镜区选中一个镜头后显示编辑面板，预览可以选择项目引用素材或该镜头已有的成片。

可查阅素材提供站内缩略图和降分辨率预览，生成和引用要求完全共享或本人所有。调整权限后，服务端会重新校验缩略图、预览、原件和提交前的引用。

「重制此镜头」可以把要求写入当前镜头提示词。操作员启用真实制作后可另选「使用 DeepSeek 真实改写」，核对一次计费请求和输出 token 上限，再确认改写。DeepSeek 更新选中镜头的时间、画面、对白和提示词，其他镜头保留。费用以实际用量为准，超时或结果不明时会保留本次请求记录，阻止同版本同镜头同要求重发。

## 平台边界

- **LibTV** 两个账号位继续单独执行只读刷新。操作员在「平台与账号 → LibTV → LibTV 制作授权」发起官方浏览器授权，申请账号读取、项目读取和任务写入权限。制作授权单独存储。若正式 MCP 提供免费报价，运维还需在 `libtv_production` 对应授权位配置获准的 `project_id`、模型 `model`、参数映射 `model_params` 以及成片 `media_domains`。当前只读授权所见 MCP 工具没有报价，费用未知时阻止真实提交。
- **即梦** 的 `profile` 为 `1` 或 `2`，分别使用已有的独立授权目录。报价缺失或高于确认价格时停止。正常提交保存 `thread_id` / `run_id`；续查调用 `query-result`。
- **Vidu** 的 `profile` 为 `1`，使用宿主机 `~/.local/bin/vidu-cli`。当前适配 v0.2.48 的 `task cost/submit/get`，每次一个片段，正常计费档。已拿到任务号时用 `task get` 回查。
- 即梦和 Vidu 如果在取得任务号前连接中断，需要运维根据原平台任务记录核对。工作台保留未知状态和原确认单，避免把恢复变成一次新的付费提交。

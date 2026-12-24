# 视频制作工作台

开发版入口是 `http://192.168.1.254:4003/video-production`，也可从导航进入「视频制作」。从现有飞书人员目录选人后即可使用团队真实账号和 DeepSeek，也可切换到模拟账号。项目、脚本、引用及任务按所选工作区保存。每个平台任务固定使用提交时的脚本版本、镜头、素材、账号授权和预算。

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
| `asset_managers` | 团队 `tenant_key` 到素材管理员 `open_id` 数组的映射。仅管理员可把素材标为 NeuroBuddie 基础素材。 |
| `accounts` | 私有平台账号白名单。每个条目包含 `id`、`label`、`tenant`、`owners`（有权使用的飞书 `open_id` 数组）、`platform`、`profile` 和 `binding`（32 位小写十六进制）。更换平台授权时换掉对应的 `binding`。 |
| `mock_fixture` | 容器内经管理员核实的非敏感 MP4 绝对路径。 |
| `platform_status_pending` | 按平台登记尚未授权的只读观察编号，例如 `{"jimeng": [3]}`。待授权条目不计入真实已配置账号数，也不调用上游。 |
| `text_live` | 管理员启用后，使用项目已有 DeepSeek 服务编写 HappyWan 提示词和局部修订。 |
| `text_owners` | 可选。团队 `tenant_key` 到飞书已核验文本操作员 `open_id` 数组的映射，用于未通过开发版内网入口的本人会话。 |
| `live` | 管理员允许真实付费生成的总开关。即梦和 Vidu 还要求宿主机 `~/.local/state/production-workbench/live-enabled`。 |

## 团队平台授权

即梦和 Vidu 复用服务器现有团队授权。LibTV 只使用官方 CLI，直接入口为 `/video-production#libtv-accounts`。每个账号行提供「登录授权」或「续授权」和 CLI 状态刷新。宿主机 1.2.1 分槽保存凭据，目录分别为 `~/.local/state/video-analyzer-libtv-4003/slot-1` 和 `slot-2`，通过 `LIBTV_CONFIG_DIR` 注入。旧账号数据留在原位置，不用于判断当前 CLI 是否登录。

官方短信子命令需要把手机号与验证码作为参数，团队授权使用官方 `login web`。负责人可以在自己电脑通过已授权的 SSH 建立 `ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:44003:127.0.0.1:4003 openclaw@192.168.1.254`，然后打开 `http://127.0.0.1:44003/video-production#libtv-accounts`。另一台电脑的回环需要在那台电脑单独建立转发。进入对应账号行，点「登录授权 → 打开独立登录窗口」，在 LibTV 官网页面输入手机号或团队邮箱。无需下载程序。窗口只对开始授权的工作区会话开放，超时、取消或切换人员会关闭。CLI 与隔离浏览器共享服务器回环，已有站点共享浏览器不参与授权。

官网登录成功后，CLI 登录成果保存在该槽位的私有目录。如果 LibTV 只返回个人空间，普通入口会显示「已登录 · 个人空间」，无需再确认团队。已有授权和待核验登录分别保留。内部账号池决定工作台用户可选择的接入，LibTV 空间决定平台侧的项目及费用归属。[LibTV 用户协议](https://www.libtv.com/statement/29a01291e3b54f5b999322cfe4fa8dee)第 3.1.2 条要求许可其他人使用账号前取得平台书面同意。

账号行的「可生成／不可生成」独立于登录状态。已授权本人使用同一安全工作台和授权时所选工作区，点击「本人制作」，选择项目、镜头或提示词、Seedance 2.5 或 2.5 Flash、时长、数量及一至三张有使用权限的 JPEG 或 PNG 参考图。CLI 没有可核验的单次报价，确认单会明确费用未知、可能扣费且无法保证积分上限。仅在本人逐单勾选并点击「确认未知费用并提交」后，工作台才会在该个人空间新建独立画布并生成。任务回查和结果在该安全工作区查看，CLI 中断不会自动重提。普通内网选人不提供本人身份验证，无法访问个人制作账号或其任务。

在项目的「脚本」选「选题或原稿」直接写作，或选「参考视频」使用素材库中可使用的视频。符合当前素材版本的已有分析会复用。首次理解使用现有 `VISION_API_KEY` 和视频理解配置，需单独确认视频调用。文本写作需确认一次文本调用与 token 上限。结果保存为当前项目的新版本，每段可复制或下载 Markdown。超出 45 秒的提示词分段从 0 秒开始。可单独修订某段，其他段保留。原稿仍可编辑和复用。已有镜头在「旧版分镜」折叠区，仍可编辑，并可从「版本记录」恢复。

HappyWan 每段的「用于生成」会在生成面板选中该段。确认单展示保存的原始提示词，并在制作时发送同一份文本。

如果 HappyWan 已收到响应但校验失败，保留原请求的项目、原稿版本、输入、素材、制作参数和输出 token 上限，点击「恢复并预览（不计费）」。恢复窗口显示原请求选题、复用原稿状态、所属项目与版本以及剧情概要。台词配对有冲突时，逐句核对发声者、听者、语种和内容，重新本地校验。校验通过后仍需确认另存，原始模型响应、原稿和历史版本保留。

## Vidu AI Studio 3.0

打开项目后进入「生成与任务 → Vidu AI Studio 3.0」。可引用当前原稿或选题，也可输入本组提示词。按使用顺序勾选有访问权限的图片，工作台会生成 `pn` 绑定、保留输入文案并输出本组作业单。离线预演和下载无需账号或模型调用。可用素材齐备后，选择团队 Vidu 账号获取 Q4 报价。默认普通闲时且关闭加速。明确选择正常积分档时会重新报价。确认后复用工作台原有的任务回查、站内预览和下载。

工作流参考本地审查的 Zeno-Zhu/VIDU-CLI-SKILL `v3.0.0`（`b44a277c`）。工作台自行实现内部单组制片、顺序绑定和作业单，复用宿主机兼容 CLI，未引入第三方脚本、模板、自动生图或剪辑模块。上游包及其许可文件保留在原仓库。

零消耗验收可在有 Playwright Chromium 和项目运行依赖的环境执行 `python scripts/test_production_happywan.py`。脚本在独立本机端口和临时数据目录运行，使用模拟文本和视频理解。设置 `HAPPYWAN_TEST_EVIDENCE` 可保存桌面和手机截图，也可用 `HAPPYWAN_TEST_BROWSER=msedge` 选择已安装的 Edge。

4003 的内网 HTTP 入口复用邻聊和云盘的飞书目录。服务端按选中的飞书标识读写工作区。需要本人身份核验的操作依赖独立的飞书 OAuth 会话，按飞书核验的 `tenant_key` / `open_id` 处理。 [飞书网站身份验证](https://open.feishu.cn/document/ukTMukTMukTM/uETOwYjLxkDM24SM5AjN)

「平台与账号」在没有项目时也可进入。它读取三平台受保护 CLI 的账号配置，只展示编号、授权状态、可查询余额和核验时间。连接数以全部真实账号位为分母，包含待授权和过期账号位，模拟账号独立统计。逐账号刷新只调用只读接口。相同账号 12 秒内共用结果，断连时保留上次可用余额并标明时间。

部署本人 OAuth 时使用 HTTPS 来保护 OAuth state 与会话 Cookie。飞书要求回调地址登记到应用白名单。 [飞书访问凭证文档](https://open.feishu.cn/document/server-docs/api-call-guide/calling-process/get-access-token)

素材库默认打开 NeuroBuddie。图片和视频归属于产品，项目可以按权限引用它们。产品上传默认完全共享，个人素材入口默认仅自己可见。上传前可以选择三档权限，所有者或素材管理员可以调整已有素材的产品归属，共享范围随素材保留。旧基础素材记录继续显示在 NeuroBuddie 产品库，沿用原有产品标识与素材关联。用户原稿、文件名和历史版本保留原文。

可以在同一批选择 JPG、PNG 和 MP4。队列使用开始时的工作区、归属和共享范围，成功项会独立保存。失败项可单独重试，文件名相同的素材分别保存。切换人员会清空本页旧队列和预览。

工作台分为素材库、脚本、生成与任务、平台与账号。素材库可以批量选取或拖放文件，展开所选素材库的批次后可重试单个失败文件。在旧版分镜区选中镜头后可以编辑镜头，在预览中选择项目引用素材或该镜头已有的成片。

可查阅素材提供站内缩略图和降分辨率预览，生成和引用要求完全共享或本人所有。调整权限后，服务端会重新校验缩略图、预览、原件和提交前的引用。

「重制此镜头」默认显示 DeepSeek，请核对一次计费请求和输出 token 上限，再确认改写。取消勾选 DeepSeek 可仅把要求写入当前镜头提示词。DeepSeek 更新选中镜头的时间、画面、对白和提示词，其他镜头保留。费用以实际用量为准，超时或结果不明时会保留本次请求记录，阻止同版本同镜头同要求重发。

## 平台边界

- **LibTV** 由官方 CLI 核验团队空间。当前 1.2.1 公布的命令没有按生成参数返回可核对积分报价的接口。确认单提供官方页面链接及本镜头提示词，费用待核验时不启动付费节点。回查与下载使用授权账号、原画布及原节点编号。
- **即梦** 的 `profile` 为 `1` 或 `2`，分别使用已有的独立授权目录。报价缺失或高于确认价格时停止。正常提交保存 `thread_id` / `run_id`；续查调用 `query-result`。
- **Vidu** 的 `profile` 为 `1`，使用宿主机 `~/.local/bin/vidu-cli`。当前适配 v0.2.48 的 `task cost/submit/get`，每次一个片段，正常计费档。已拿到任务号时用 `task get` 回查。
- 即梦和 Vidu 如果在取得任务号前连接中断，需要运维根据原平台任务记录核对。工作台保留未知状态和原确认单，避免把恢复变成一次新的付费提交。

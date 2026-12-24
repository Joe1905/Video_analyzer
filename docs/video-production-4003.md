# NeuroBuddie N1 视频制作工作台

开发版入口是 `/video-production`，也可从导航进入「视频制作」。项目保存原稿、N1 模板规则、简述与每次脚本修订。每个平台任务固定使用提交时的脚本版本、镜头、已选素材、账号授权和预算。

## 4003 验收

开发版现有容器启动后，从服务器的开发 checkout 运行以下命令。它使用已有的 `output/creation-smoke-20260910/test.mp4`。测试用账号、项目、素材和任务会在结束后清理。

```sh
docker-compose -p short-video-analyzer-dev -f docker-compose.yml -f docker-compose.proxy-dev.yml exec -T web python scripts/test_production_workbench.py
```

模拟操作走固定测试视频。即梦和 Vidu 使用已有 `jimeng-preflight-4003` 的受保护宿主机套接字，更新其 Python 实现后需由宿主机用户运行 `systemctl --user restart jimeng-preflight-4003`。既有预检 HTTP 路由仍仅供本机运维使用。真实生成开关默认关闭，文本功能默认只在选中镜头中写入重制要求。

## 受保护配置

在环境数据卷的 `production-workbench/runtime.json` 配置以下字段，文件权限为 `0600`。开发版使用 `data-dev`。账号白名单默认只有三个模拟账号。

| 字段 | 用途 |
| --- | --- |
| `oauth` | 飞书自建应用的 `client_id`、`client_secret`、团队 `tenant` 和 `redirect_uri`。登记 HTTPS 回调 `/api/video-production/oauth/callback`，飞书应用使用范围应覆盖被授权成员。 |
| `asset_managers` | 团队 `tenant_key` 到素材管理员 `open_id` 数组的映射。仅管理员可把素材标为 N1 基础素材。 |
| `accounts` | 私有平台账号白名单。每个条目包含 `id`、`label`、`tenant`、`owners`（有权使用的飞书 `open_id` 数组）、`platform`、`profile` 和 `binding`（32 位小写十六进制）。更换平台授权时换掉对应的 `binding`。 |
| `mock_fixture` | 容器内经管理员核实的非敏感 MP4 绝对路径。 |
| `text_live` | 管理员允许后，使用项目已有 DeepSeek 文本服务做局部重制。 |
| `live` | 管理员允许真实付费生成的总开关。即梦和 Vidu 还要求宿主机 `~/.local/state/production-workbench/live-enabled`，本轮不设置。 |

飞书回调按服务端核验的 `tenant_key` / `open_id` 命名空间存储。原邻聊与云盘仍各自处理已有账户，工作台登录使用飞书签发的授权码。 [飞书网站身份验证](https://open.feishu.cn/document/ukTMukTMukTM/uETOwYjLxkDM24SM5AjN)

素材在同一飞书团队内共享。个人上传默认私有，管理员标记 N1 基础素材时默认完全共享。可查阅素材提供降分辨率站内预览，生成及引用要求完全共享或本人所有。调整权限后，服务端对每次请求和提交前的快照重新校验。

## 平台边界

- **LibTV** 的配置 `profile` 为 `1` 或 `2` 时仅核查既有账号池和刷新授权。生成需单独提供 `profile: "generation"`、授权范围适当的 MCP 凭据 `grants/<binding>.json`、该授权下经模型目录核对的 `model` 和批准的 `media_domains`。提交需要持久幂等键，超时按同一键回查。如果实际 MCP 工具契约未提供可核对的报价，工作台不放行付费提交。
- **即梦** 的 `profile` 为 `1` 或 `2`，分别使用已有的独立授权目录。报价缺失或高于确认价格时停止。正常提交保存 `thread_id` / `run_id`；续查调用 `query-result`。
- **Vidu** 的 `profile` 为 `1`，使用宿主机 `~/.local/bin/vidu-cli`。当前适配 v0.2.48 的 `task cost/submit/get`，每次一个片段，正常计费档。已拿到任务号时用 `task get` 回查。
- 即梦和 Vidu 如果在取得任务号前连接中断，需要运维根据原平台任务记录核对。工作台保留未知状态和原确认单，避免把恢复变成一次新的付费提交。

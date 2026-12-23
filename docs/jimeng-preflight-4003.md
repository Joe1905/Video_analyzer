# 4003 即梦短剧 CLI 预检

从授权的 SSH 客户端打开转发，使用现有的开发版运维凭据。

```sh
ssh -N -L 4003:127.0.0.1:4003 openclaw@192.168.1.254
```

```sh
curl -i -H 'X-Jimeng-Preflight: 1' 'http://127.0.0.1:4003/api/jimeng/preflight?operation=status'
```

| `operation` | CLI 命令 | 可选参数 |
| --- | --- | --- |
| `status`（默认） | `status` | |
| `account` | `account get` | `team_id` |
| `models` | `model list` | `team_id`、`type`（`image`、`video`、`audio`、`text`） |
| `model` | `model describe` | 必传 `model_id`，可传 `team_id` |
| `credits` | `credit get --scope me` | `team_id` |
| `quote` | `credit estimate --model-id Seedance_2.5` | `team_id` |

空间默认 `team_id=0`（个人空间），传团队 ID 可单次查该团队的成员余额。响应成功时带空间标识。账号查询仅显示该空间是否可访问。`balance: 0` 为真实返回的余额。`not_logged_in`、`login_expired`、`space_mismatch`、`upstream_failure`、`timeout` 和 `unavailable` 分别表示待登录、凭据失效、空间不符、上游查询失败、调用超时和宿主服务不可用。

所有操作可加 `profile=2` 选择第二个独立账号，省略时使用账号 1。账号 2 的成功响应带 `profile: "2"`。

报价固定为 Seedance 2.5、9:16、5 秒、720p 的商品镜头规格。CLI 1.0.23 的 `credit estimate --help` 明确支持按模型无节点报价，同时说明报价不扣分。响应含同账号、同空间的前后余额及 `balanceUnchanged`；`priceStatus: "reference"` 表示官方参考价，`estimatedCredits: null` 表示上游无法定价。报价不带提示词、参考素材或画布参数。 [即梦短剧创作 CLI 官方指南](https://jimeng.jianying.com/tutorials/drama-cli)

## 部署和授权

从开发分支同步至 `/home/openclaw/Video_analyzer-dev`。以下命令由宿主机 `openclaw` 用户执行。CLI 固定到已安装的官方 1.0.23 发行版，升级前应复核输出和报价边界。

```sh
cd /home/openclaw/Video_analyzer-dev
install -d -m 700 "$HOME/.local/state/video-analyzer-jimeng-4003/home"
install -d -m 700 "$HOME/.local/state/video-analyzer-jimeng-4003/home-2"
sudo -n install -d -o openclaw -g openclaw -m 700 data-dev/jimeng-preflight
systemctl --user enable --now "$PWD/scripts/jimeng-preflight-4003.service"
docker-compose -p short-video-analyzer-dev -f docker-compose.yml -f docker-compose.proxy-dev.yml restart web
```

服务从现有开发数据卷读取 Unix 套接字。CLI 的授权状态使用宿主机 `openclaw` 身份下的独立 HOME，位于开发数据卷之外。操作员就绪后，在私有 SSH 终端运行以下命令，并在官方浏览器页面本人确认。命令会前台等待授权完成，链接有效期约 10 分钟。

```sh
jimeng_home="$HOME/.local/state/video-analyzer-jimeng-4003/home"
jimeng_cli="$HOME/.local/share/jimeng-novel/releases/jimeng-novel-1.0.23-linux-amd64-2a7534d6c75a/jimeng-novel"
cd "$jimeng_home"
umask 077
env -i HOME="$jimeng_home" XDG_CONFIG_HOME="$jimeng_home/.config" \
    XDG_DATA_HOME="$jimeng_home/.local/share" XDG_CACHE_HOME="$jimeng_home/.cache" \
    PATH=/usr/bin:/bin LANG=C.UTF-8 METRICS_LOG_LEVEL=none \
    "$jimeng_cli" login --no-browser --timeout 10m
```

为账号 2 授权时，将上述 `jimeng_home` 末段改为 `home-2`，并在官方浏览器页选择对应账号。

检查 `status` → `account` → `models&type=video` → `model&model_id=Seedance_2.5` → `credits` → `quote`。团队验收应对每次空间查询传同一 `team_id`，并核对响应的空间标识。

## 回退

`systemctl --user disable --now jimeng-preflight-4003.service` 立即停止预检 CLI 入口。需要移除 API 时，在 `developer` 回退对应提交、通过 GitHub 同步到 4003，再重启开发版 `web`。授权状态保留在独立的宿主机目录。

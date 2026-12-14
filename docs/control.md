# 秘书的本机设备控制

默认关闭。设备服务通过独立 Unix socket 接受 HTTP 请求，板子的 TCP 端口没有这个路由。桥和设备服务应运行在同一受信任的系统账号下。目录由该账号拥有，权限 0700，socket 权限 0600。服务不会覆盖已有 socket。

在已有 `[[boards]]` 表内为目标板增加 `control_owner = "demo:owner"`。值为桥认证后的 `平台名:主人ID`。角色、设备和项目沿用这条绑定。未写 `control_owner` 的板禁止控制。板子服务监听非回环地址时，受控板需已有独立板钥匙。再单独添加以下表，路径换成桥数据目录下 `run/iot.sock` 的绝对路径。

```toml
[control]
enabled = true
socket = "/path/to/private/iot.sock"
```

桥只允许已验证的主人私聊或其明确授权的动作调用。`source`、`owner_id`、`role`、有效期及去重 ID 均由受信任的调用程序生成或核定。禁止让弹幕、模型输出、语音文本、其他成员或任意工具直接构造并转发整个请求。同一系统账号下能访问 socket 的进程属于信任边界。设备服务不能自行验证聊天身份。

## 接口

`POST /v1/control`，`Content-Type: application/json`。示例中的时间戳为占位值，发送前替换为当前 Unix 毫秒加 20000。

```json
{"source":"owner","owner_id":"demo:owner","project":"sim","role":"demo","request_id":"unique-1","expires_at_ms":0,"action":"set_volume","volume":30}
```

每次动作使用独立 ID，最长 128 个字符。有效期大于 0 且不超过 30 秒。服务进程在 30 秒内拒绝重复 ID，包括已离线失败的请求。重启不保留记录。调用端不要自动重试、断线补发或延长原请求有效期。暂停用独立并发请求，避免排在桥的工作队列或同一条忙碌的 HTTP 连接之后。

| action | 额外字段 | 成功含义 |
| --- | --- | --- |
| `status` | 无 | `online=true`，`volume` 是板子本次返回的整数，`verified=true` |
| `set_volume` | `volume` 为 0 到 100 的整数 | 先读 `previous`，不同才写入，同一连接重新读取，只有一致才返回 `verified=true`。恢复时经授权发新请求，把目标设为 `previous` |
| `stop` | 无 | `code=stopped_local`，停止该角色当前播放，丢弃服务内已排队和合成中的语句。小智协议没有物理停声回执，故 `verified=false`。后续新收到的语音仍可播放 |

业务回执含 `ok`、`code`、`request_id`、`role`、`action`。输入或鉴权错误仅保证 `ok`、`code`。示例为已核实的音量变更。

```json
{"ok":true,"code":"ok","request_id":"unique-1","role":"demo","action":"set_volume","online":true,"previous":70,"volume":30,"verified":true}
```

400 `invalid` / `expired`，403 `forbidden`，409 `duplicate` / `mismatch`，503 `offline`，502 `unreadable` / `unknown`，504 `timeout`。读不到原值时不写。`mismatch` 返回实际音量。写后断线、超时或回包不明时，先报告结果未确认，需要时用新的 `status` 查询。不要把 HTTP 送达当成设备已执行。

## 隔离验证

在仓库根目录，用已安装 `server` 依赖和测试依赖的 Python 3.11+ 环境运行。模拟入口在内存中构造设备服务，仅监听回环随机端口，使用 `FakeXiaozhi` 走 OTA、WebSocket 和 MCP。它不会加载实际配置、连接线上桥或下载固件。

```sh
private_dir=$(mktemp -d /tmp/iot.XXXXXX)
python tools/control_sim.py --socket "$private_dir/iot.sock" --owner-id demo:owner --role demo
```

从启动输出取 `socket` 地址给调用端。默认模拟音量 70。可分别加 `--mode offline`、`--mode mismatch` 或 `--mode silent` 模拟掉线、设置回包成功但实际值未变、板子不回包。Ctrl-C 退出。自动化验证命令如下。

```sh
cd server
python -m pytest -q tests/test_control.py tests/test_app.py
```

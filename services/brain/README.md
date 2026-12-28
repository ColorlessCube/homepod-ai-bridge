# 问答助手的授权方式

原有配置默认继续使用 API Key。切换授权方式时，控制台保留原接口、模型和密钥。ChatGPT OAuth 只用于问答助手，识别、合成、搜索等服务继续使用各自配置。登录失败不会自动改用付费 API。

## 登录 ChatGPT

1. 在 ChatGPT 安全设置或工作区权限中确认允许设备码登录。打开受管理令牌保护的控制台，进入「服务 → 助手」。
2. 选择「ChatGPT OAuth」，点「登录 ChatGPT」。在自己的浏览器打开 [OpenAI 设备验证页](https://auth.openai.com/codex/device)，登录并输入当前控制台显示的一次性设备码。仅批准自己发起的登录，不要把设备码转发给他人。
3. 回到控制台，等到出现「已授权」。选择账号可用的 Codex 模型，点击「存下」使模式生效。默认使用 Pi 1.11.0 内置的 `gpt-6.2-sol`，实际可用模型和额度取决于账号与工作区。
4. 如需恢复原有方式，选「API Key」并点「存下」。切回 API Key 会保留本机授权。若要移除，请先在 ChatGPT OAuth 面板点「退出本机授权」并等待结束。退出只清除本服务保存的凭据，不会撤销其他设备的会话。

登录、取消、退出会立即操作本机授权，模式和模型修改则需要点「存下」。设备码过期后需要重新发起。使用浏览器访问控制台时应选择可信网络或 HTTPS。

## 配置与运行

| 配置 | 用途 |
| --- | --- |
| `ASSISTANT_AUTH_MODE` | `api_key`（默认）或 `chatgpt_oauth` |
| `ASSISTANT_BASE_URL`、`ASSISTANT_TOKEN`、`ASSISTANT_MODEL` | 仅 API Key 模式使用，沿用 OpenAI 兼容的 Chat Completions 接口 |
| `ASSISTANT_OAUTH_MODEL` | 仅 OAuth 模式使用，填写 Pi 内置的 Codex 模型 ID |
| `WEB_SEARCH_TOKEN`、`WEB_FETCH_TOKEN` | 外部工具需要鉴权时单独配置。OAuth 模式不会把 ChatGPT 令牌或旧模型 Key 转给这些接口 |

控制台保存的设置优先于环境变量。项目镜像已固定 Node.js 22 和 npm 版 `@earendil-works/pi-coding-agent@1.11.0`。源码运行时应让 `ASSISTANT_COMMAND` 指向该 npm 包的 pi 命令或指向它的符号链接，设备登录需要同一安装目录下的 SDK。

Pi 的 `openai-codex` 提供方负责登录、请求及刷新。问答请求前，剩余有效期不足或等于五分钟时，Pi 会加锁重读凭据，再按需刷新并保存轮换后的令牌。服务空闲时无需定时刷新。网络故障后可再次提问，若授权已撤销或持续失败，请重新登录。为避免重复执行工具，同一轮失败的问答不会由桥接服务自动重放。

凭据在语音服务数据目录的 `assistant/pi-chatgpt/auth.json`，文件权限为 `0600`。仅服务账户应能访问该目录，请妥善保护备份。令牌不进入网页表单、助手笔记、模型配置或通用密钥设置。登录切换会重建会话，已有家庭笔记仍共享。

## 验证

在本目录运行 `uv run --frozen pytest -q`。OAuth 测试使用真实 Pi SDK 与 CLI，设备授权站点和模型接口在测试进程内模拟，不需要真实账号或 API Key。

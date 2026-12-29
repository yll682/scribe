# Scribe

自用的音视频转写 + 总结平台。**网站和转写分开跑**，所以服务器可以很小，上传也不受网络环境影响。

```
浏览器 ──上传──▶ 网站（你的服务器）
                  │  任务队列（SQLite）
                  │  总结：OpenAI 兼容 / Anthropic 兼容接口
                  ▼
              worker（能正常访问 Gemini 的机器：你的电脑 / 另一台服务器）
                  │  领任务 → 下载文件 → Gemini Files API → 转写
                  └─▶ 文字稿写回网站 → 自动总结 → 删除服务器上的原始文件
```

为什么这么拆：

- **上传稳定**：浏览器只跟你的服务器说话，上传走普通 HTTPS，不受外部网络波动影响。
- **转写不占服务器**：Gemini 必须能连 Google，这件事交给 worker。worker 可以在任何能出网的机器上跑，包括你自己的电脑。
- **服务器只存文字**：原始音视频在转写完成后立刻删掉（可关），服务器上长期只有几 KB 的文字稿。
- **不想上传原文件也行**：`worker.py <本地文件>` 直接在本机转写，只把文字稿推给服务器。

## 文件

| 文件 | 作用 |
| --- | --- |
| `server.py` | 网站 + HTTP API + 任务队列（纯标准库，无第三方依赖） |
| `worker.py` | 转写 worker：领任务、调 Gemini、交文字稿；也支持本地文件模式 |
| `providers.py` | Gemini / OpenAI 兼容 / Anthropic 兼容 三个接口的实现 |
| `web/index.html` | 单页前端（Bootstrap 5.3 + Lucide 图标，原生 JS，无构建步骤） |
| `web/vendor/` | 本地化的 Bootstrap 5.3.3 与 Lucide 0.454.0（不走 CDN，离线可用） |
| `test_e2e.py` | 端到端冒烟测试（假 Gemini + 假总结接口，不花钱） |
| `test_resilience.py` | 链路抖动测试：重试、断点续传、租约回收、spool 补推 |
| `test_chunking.py` | 切分测试：静音检测、切点规划、跨段提示词、拼接 |
| `test_thirdparty.py` | 第三方 Gemini 兼容平台测试（OpenAI 兼容 / Gemini 内联） |
| `test_audio_upload.py` | 音频上传接口测试（multipart 到 `/audio/transcriptions`） |
| `test_claim_ack.py` | 领取确认测试（短确认租约 + 立刻心跳续满） |
| `test_empty_response.py` | 空响应测试（服务端 200 但 body 为空/不是 JSON 时 worker 报错而不是静默跳过） |

## 一键部署（推荐）

菜单式部署脚本，Debian / Ubuntu，root 运行：

国内线路（CNB）：

```bash
bash <(curl -fsSL https://cnb.cool/yll682/scribe/-/git/raw/master/deploy.cn.sh)
```

国际线路（GitHub）：

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/yll682/scribe/master/deploy.sh)
```

运行后出现菜单：

```
══════════════════════════════════════
      Scribe · 部署管理
══════════════════════════════════════

  网站：● 未安装
  Worker：● 未安装（可选，需要能访问 Google 的机器）

  1) 安装 / 更新网站
  2) 重启网站
  3) 安装 / 更新 worker（本机，需能访问 Google）
  4) 卸载
  5) 退出
```

- **安装网站**：首次问监听端口（默认 `38522`）和网页访问密码（留空随机生成），之后全自动：
  装 git/python3、建 `scribeapp` 系统用户、克隆到 `/opt/scribe`、写 `.env`、装 systemd 服务并开机自启。
- **更新**：再运行选 1，拉最新代码并重启，`.env` 和数据库都不动；**装了 worker 的话会一起重启**
  （否则 worker 会一直跑旧代码，新功能不生效）。
- **装 worker**：选 3，问网站地址 / Worker Token / Gemini Key / 代理（可留空），装成 `scribe-worker` 服务。
  可以在网站同一台机器上装（地址填 `127.0.0.1:端口`），也可以在另一台能访问 Google 的机器上装
  （地址填网站的公网地址，代理按需填）。
- **卸载**：选 4，输入 `yes` 确认，删掉两个 systemd 服务、`/opt/scribe`（含数据库）、worker 配置和系统用户。

装完用 Nginx / Caddy 反代到 `127.0.0.1:<端口>` 即可对外访问。

## 手动部署

### 1. 服务器

只需要 Python 3.9+，不用装任何包：

```sh
SCRIBE_PASSWORD='你的访问密码' \
SCRIBE_DATA=/var/lib/scribe \
python3 server.py --host 0.0.0.0 --port 8787
```

建议前面套一层 Caddy/Nginx 做 HTTPS。环境变量：

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `SCRIBE_PASSWORD` | 无（必填） | 登录密码 |
| `SCRIBE_DATA` | `./data` | 数据目录（SQLite + 上传临时文件） |
| `SCRIBE_HOST` / `SCRIBE_PORT` | `127.0.0.1` / `8787` | 监听地址 |
| `SCRIBE_MAX_UPLOAD_MB` | `4096` | 单文件上限 |

租约时长在网页「设置 → Worker 接入 → 任务租约（秒）」里改，默认 300。

首次打开网页 → 输入密码 → 进「设置」填：

- **Gemini**：API Key、模型（默认 `gemini-2.5-flash`）、Base URL（可填第三方平台）、接口方式、转写提示词、分段长度
- **总结模型**：接口格式（自动 / OpenAI Chat Completions / Anthropic Messages / Gemini generateContent）、Base URL、API Key、模型名、提示词、是否自动总结
- **Worker**：页面会显示 token 和一条可直接复制的启动命令

### 2. Worker（能访问 Google 的机器）

```sh
SCRIBE_SERVER=https://你的域名 \
SCRIBE_WORKER_TOKEN=设置页里的token \
GEMINI_API_KEY=你的key \
python3 worker.py
```

- 需要 `ffmpeg`/`ffprobe` 才支持长音频自动分段（没有也能跑，只是整段上传，受 Gemini 单文件时长限制）。
- 网络需要代理时设置 `HTTPS_PROXY=http://127.0.0.1:7890`（`urllib` 自动读取）。
- `--once` 只处理一个任务就退出，适合 cron / 手动跑。
- 本地文件模式（不上传原文件）：

```sh
SCRIBE_SERVER=... SCRIBE_WORKER_TOKEN=... GEMINI_API_KEY=... \
python3 worker.py /path/to/录音.m4a --title "周会"
```

### 2b. 如果服务器本身就能访问 Google

那就不用另找机器：在**同一台**服务器上再跑一个 worker 即可（`SCRIBE_SERVER=http://127.0.0.1:8787`），
它和网站共用一台机器，但仍然是两个进程，转写失败不会拖垮网站。

### 3. 测试

```sh
python3 test_e2e.py        # 全流程：上传→转写→总结→导出→删除→粘贴→本地模式
python3 test_resilience.py # 链路抖动：重试、断点续传、租约回收、spool 补推
```

两个测试都起假的 Gemini 和假的总结接口，不花钱。

## 链路不稳定时会发生什么

网络不稳定时，每一段都做了兜底：

| 环节 | 断了会怎样 | 兜底 |
| --- | --- | --- |
| worker 下载原文件 | 下到一半断 | 服务器支持 `Range`，worker 从断点续传（`206`），并校验总字节数 |
| worker 上传到 Gemini | 上传中断 | resumable 上传，重试时先 `query` 已提交的 offset，从断点续传 |
| Gemini 转写 / 查询状态 | 503、超时、连接重置 | 指数退避 + 抖动重试（5xx/429/408 重试，4xx 不重试），尊重 `Retry-After` |
| 总结接口 | 同上 | 同样带重试（4 次） |
| worker 自己掉线 | 任务卡在「转写中」 | 租约 + 心跳：超过 `lease_seconds`（默认 300s）没心跳，任务自动回到队列被别的 worker 领走；worker 推日志 / 查状态也会续租 |
| worker 推结果时服务器不可达 | 稿子推不上去 | 结果先写本地 spool 文件再推；推送失败退避重试（最长 20 次），进程重启时自动补推 |
| 服务器重启 | 内存状态丢失 | 所有状态在 SQLite 里，重启后队列照旧 |

注意：**转写是幂等的**——同一个任务被重排后重新转写，结果覆盖旧的，不会产生重复任务。

### 租约过期后会发生什么

租约过期后任务会被重新领取（`attempts` +1）。原来那个 worker 如果其实还活着，它的心跳 / 日志 / 状态请求
会拿到 `stale: true`，于是它立刻停手（不推结果、不报失败），避免同一段音频被 Gemini 转写两次、多花一次钱。
心跳本身也做了加固：POST 带 JSON body（空 body 的 POST 容易被反代/网关拒掉）、失败立刻重试一次、
连续 3 次失败改用 GET 心跳，失败信息会写进任务日志（网页可见）。

## 第三方 Gemini 兼容平台

除了官方 Gemini，也可以填第三方平台（Zenmux、OpenRouter、Kouri Ai 等）的地址、Key 和模型名
（例如 `gemini-3.8-flash`）。设置页「服务商」是下拉预设，选一个会自动填 Base URL：

| 预设 | Base URL |
| --- | --- |
| Google 官方 | 留空（默认官方地址） |
| Zenmux | `https://zenmux.ai/api/v1` |
| OpenRouter | `https://openrouter.ai/api/v1` |
| Kouri Ai | `https://api.kourichat.com/v1` |
| 自定义… | 自己填任意兼容地址 |

转写和总结两个卡片都有这个预设下拉。设置页「接口方式」有五种：

| 方式 | 说明 |
| --- | --- |
| 自动 | 官方地址走 Files API；第三方地址按 URL 猜一种格式（`/audio/transcriptions`→OpenAI 音频接口，`/v1`→OpenAI，`/anthropic` 或 `/messages`→Anthropic，其他→Gemini 内联），失败时自动换其他格式重试 |
| Gemini 原生 | 官方 Files API（上传 → 轮询 → generateContent） |
| Gemini 内联 | 把音频 base64 塞进 `generateContent` 的 `inline_data`，不依赖 Files API |
| OpenAI 兼容 | 把音频 base64 塞进 `chat/completions` 的 `input_audio`（先转成 mp3） |
| OpenAI 音频接口 | 把 mp3 以 multipart 上传到 `{base}/audio/transcriptions`（`file` + `model` + `prompt`），适合网关会丢 `input_audio` 的情况 |
| Anthropic 兼容 | 把音频 base64 塞进 `messages` 的 `audio` content block |

Zenmux、OpenRouter、Kouri Ai 这三家都同时支持 O/A/G 三种格式，所以「自动」模式下如果首选格式被拒
（400/404/405/415/422/501），会依次换其他格式重试，不需要手动选。
自动模式下 Kouri Ai 会先试「OpenAI 音频接口」（上传文件），OpenRouter 先试 OpenAI 兼容，Zenmux 先试 Gemini 内联。

**总结模型**同样支持这三种格式（OpenAI Chat Completions / Anthropic Messages / Gemini generateContent），
设置页「接口格式」是下拉选项框，选「自动」时按 Base URL 猜首选、被拒后自动换格式重试。

注意：

- 第三方端点不会收到 `thinkingConfig`（官方 2.5-flash 才发，避免第三方不认这个字段）。
- 请求体用 camelCase 字段（`inlineData` / `fileData`），并同时带 `x-goog-api-key` 和 `Authorization: Bearer`
  （不同网关认的鉴权头不一样）。
- **音频统一转成 mp3** 再发（各家网关对 m4a/aac/ogg 的 mime 支持不一致，mp3 最稳；转不了就按原格式发）。
- **网关的协议顺序**：Zenmux 的 Anthropic 协议音频只认 `gs://` 链接（base64 会被丢），本地文件官方建议走
  Vertex AI，所以 Zenmux 自动模式先试 `gemini-inline`；OpenRouter 先试 `openai`；Kouri Ai 先试 `openai`。
- 模型名在 Zenmux / OpenRouter 上通常要带厂商前缀（如 `google/gemini-2.5-flash`），
  不带前缀时日志里会提示一句。
- 网关对可选参数（`max_tokens` 超上限、`temperature`、`stream`）的容忍度不同：遇到 400 会自动降级/去掉
  这些参数重试，而不是直接失败。
- 换格式重试时会自动换成该网关对应的地址（Zenmux 的 Anthropic 在 `/api/anthropic`、Gemini 在 `/api/vertex-ai`；
  OpenRouter 的 Anthropic 在 `/api`、Gemini 在 `/api/v1beta`），用户只需要填一个 Base URL。
- 内联方式单段有大小上限（默认 15 MB，设置页可改）；超了会提示把「长音频分段长度」调小。
- 自动模式下如果第三方端点没有 Files API（返回 400/404/405/501），会自动退回内联方式。

## 行为细节

- **长文件**：worker 用 `ffprobe` 读时长，超过 `chunk_seconds`（默认 1800 秒）才切分。
  切分前先用 `ffmpeg silencedetect` 找静音，切点尽量落在静音中间（默认阈值 -35 dB、最短 0.35 秒），
  找不到静音才退回按时间等分——这样不会把一句话甚至一个字切在中间。
  每段单独上传 Gemini Files API，用完即删。
- **跨段连贯**：每段的提示词会带上「这是第 i/n 段」、上一段结尾的文字（默认 300 字）、
  以及前面已经出现过的说话人编号，并要求沿用编号、不要重复上一段内容、把没说完的句子补完整。
  拼接时如果上一段结尾没有句末标点，就直接接上而不是空行分隔。
- **浅色模式**：默认跟随系统 `prefers-color-scheme`，侧栏底部 `◐` 按钮可手动切换并记住选择。
- **首页**：打开就是上传区（点击或拖拽）、粘贴文字稿入口和最近任务列表，不用先点侧栏；
  点任务进详情，左上角 `←` 返回首页。
- **停止任务**：任务详情页的「停止」按钮会把任务标记为已取消；worker 每 `cancel_check_seconds`（默认 5 秒）
  问一次服务器，发现取消就 shutdown 在途连接、立刻中止，不重试、不写回结果。已取消的任务不会再被领取，
  原始文件还在的话可以重新排队。**「删除」只是删记录**，不会中止 worker 正在跑的调用——要停请先点「停止」。
- **实时日志**：任务详情页有「实时日志」面板（没有日志时会显示「已等待 X 分 Y 秒」和排查提示），
  worker 每 1.5 秒把过程日志推给服务器
  （下载进度、切分结果、第几段、每次重试、每段用时），网页每 3 秒增量拉取；
  30 秒没有新日志时 worker 会补一条「仍在处理中…（已用时 X 分 Y 秒）」，不会再出现「转写中但什么都不知道」。
- **文件清理**：转写成功后默认删除服务器上的原始文件（设置里可关）。任务超过 `keep_days` 天整体清理。
- **总结**：转写完成后自动触发（可关）；也可以随时点「总结」重跑，或在任务上临时换格式/模型。
- **粘贴文字稿**：没有音频也能用——直接贴文字稿，走同一套总结流程。
- **导出**：一键导出 Markdown（文字稿 + 总结）。
- **安全**：登录用 HttpOnly cookie；API Key 存在服务器 SQLite 里，接口只回显 `••••末四位`；worker 用独立 token（可重新生成）。

## HTTP API 速查

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/login` | `{password}` → 设 cookie |
| GET | `/api/jobs` | 任务列表 |
| POST | `/api/jobs` | multipart 上传（字段 `file`、`title`） |
| GET | `/api/jobs/<id>` | 任务详情（含文字稿、总结） |
| POST | `/api/jobs/<id>/summarize` | 重新总结，可带 `format`/`model`/`base_url` 覆盖 |
| POST | `/api/jobs/<id>/cancel` | 停止任务（worker 会中止在途请求） |
| POST | `/api/jobs/<id>/retry` | 重新排队转写（原文件还在时） |
| GET | `/api/jobs/<id>/export` | 导出 Markdown |
| DELETE | `/api/jobs/<id>` | 删除任务 |
| POST | `/api/jobs/text` | 粘贴文字稿 `{text, title}` |
| GET/POST | `/api/settings` | 读/写配置 |
| GET | `/api/worker/next` | worker 领任务（`X-Worker-Token`） |
| GET | `/api/worker/file/<id>` | worker 下载原文件 |
| GET | `/api/jobs/<id>/logs?after=<id>` | 任务实时日志（增量拉取） |
| POST | `/api/worker/<id>/log` | worker 推日志条目 |
| GET | `/api/worker/<id>/status` | worker 查任务是否被取消 |
| POST | `/api/worker/<id>/heartbeat` | worker 续租（转写期间定期调用） |
| POST | `/api/worker/<id>/result` | worker 交文字稿 |
| POST | `/api/worker/<id>/fail` | worker 报失败 |
| POST | `/api/worker/import` | 本地模式：直接推文字稿建任务 |

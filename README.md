# astrbot_plugin_opencode

让 AstrBot 的 QQ 机器人通过官方 `opencode acp` 使用明确指定的一个或多个模型。插件会在校验模型后注册原生 `opencode_cli` 来源，模型以 `opencode_cli:provider/model` 显示。在目标会话用 AstrBot 的 `/provider` 切换模型。

插件支持流式文本、兼容模型的图片输入、会话复用、system 增量、排队提示「呜呜等一下」、首段输出前特定上游错误的单次重试和本地用量管理页。AstrBot 继续管理人格、多轮历史和备用模型。模型用量由你在 OpenCode 配置的服务商结算。

## 从安装到第一次对话

1. 在 AstrBot WebUI 的**插件管理 → ＋**通过仓库 URL 安装，填写 `https://github.com/drshenmiao-hash/astrbot_plugin_opencode`。离线安装可上传 Release 的 **Source code (zip)**。[下载 v0.8.0](https://github.com/drshenmiao-hash/astrbot_plugin_opencode/archive/refs/tags/v0.8.0.zip)
2. 使用面板管理员账号打开插件详情中的**环境与配置**。如果详情显示英文目录名，在**插件行为 → 页面**找到 `environment`，点该行的**打开**。页面会自动检查，先按「下一步」处理当前缺项。Docker 或 1Panel 中，页面看到的是 **AstrBot 容器内部**。
3. 按下方对应部署方式准备 OpenCode 和默认启用的 bubblewrap。若发现 PATH 候选，在插件设置中填写可用的绝对路径。设置由你保存。
4. 在专用认证文件中准备各服务商的 API Key，把要使用的完整 `provider/model` 逐项填入**OpenCode 模型列表**（`model_ids`）。旧用户留空即可继续使用原有 `model_id`。**保存并重载本插件**，再打开环境页。仅补装文件或修正权限后，也可以点**重新检查环境**查看结果。
5. 模型项出现成功的 ACP 记录后，管理员在目标会话发送 `/provider`，找到 `opencode_cli:provider/model`，发送 `/provider 序号`。发一条消息验证服务商生成，再追问一次验证连续对话。**用量与运行状态**可查看成功次数和会话复用；详情页中对应 `usage` 行的**打开**。

### 在 Linux 或 Docker 中准备依赖

需要 Linux、Python 3.12+ 和 AstrBot 4.29.4 或兼容的 4.x。OpenCode ACP 对接以官方原生 CLI 1.19.6 为测试基准。其他版本在环境页显示「兼容性未验证」。

- 原生 Ubuntu 可通过 `apt install bubblewrap` 安装隔离工具，并从 [OpenCode 官方发布页](https://github.com/anomalyco/opencode/releases/tag/v1.19.6) 安装对应架构的二进制。将解压的 `opencode` 放在 `/usr/local/bin/opencode`，或在插件设置中指定其绝对路径。可先运行 `opencode --version` 核对版本。
- Ubuntu 上的 Docker 或 1Panel 部署可以在独立测试编排中使用下面的镜像配方。配方面向 Linux amd64，基础镜像须有 apt。用你的 AstrBot 镜像标签替换示例变量，保留原有数据卷与启动设置。如果基础镜像使用非 root 用户，用 `--build-arg ASTRBOT_USER=原用户` 保留该用户。

```bash
docker build -f Dockerfile.astrbot \
  --build-arg ASTRBOT_IMAGE=your-astrbot-image:tag \
  -t astrbot-with-opencode:0.8.0 .
```

仅构建镜像不会改变正在运行的容器。由部署管理员在原编排中选择新镜像，保留数据卷；如果 bubblewrap 无法创建所需命名空间，请管理员核对容器和内核限制。插件不会修改镜像或运行参数。

### 配置专用认证与模型

容器部署请将下面的专用认证目录放在持久卷中。使用 AstrBot 运行用户，在相同环境登录你打算用的服务商，并选择 API Key 登录方式。独立 XDG 目录可以避免复用个人开发环境的认证。

```bash
OPENCODE_AUTH_DATA="$HOME/.local/share/astrbot-opencode"
install -d -m 700 "$OPENCODE_AUTH_DATA"
XDG_DATA_HOME="$OPENCODE_AUTH_DATA" /usr/local/bin/opencode auth login
chmod 600 "$OPENCODE_AUTH_DATA/opencode/auth.json"
XDG_DATA_HOME="$OPENCODE_AUTH_DATA" /usr/local/bin/opencode models
```

示例使用默认 CLI 路径，安装在其他位置时用实际绝对路径。将最后一条命令列出的完整模型 ID 填入插件的模型列表。跨服务商时在同一专用目录分别完成各服务商的 API Key 登录。认证文件必须由 AstrBot 运行用户所有并可读，其他用户不得访问。环境页只校验文件权限、JSON 和所选服务商的 API Key 条目。实际密钥有效性、额度及上游响应由首次聊天验证。[OpenCode 认证与模型命令](https://opencode.ai/docs/cli/)

### 读懂环境检查

- **需要处理**给出可操作的原因，例如路径无效、容器不能创建隔离、认证条目缺失或模型不在上次 ACP 目录中。每项还列出其检测依据。
- **未验证**可能表示版本未知、探针超时或尚无本次加载的 ACP 记录。开启沙盒时，须先能创建隔离，才会在其中执行 CLI 版本检查。管理员显式关闭后，沙盒项显示**未启用**。
- **重新检查环境**只运行本地版本和隔离探针并读取配置文件，不登录服务商、不生成消息。自动检查在首次打开页面时运行；30 秒内复用结果，手动刷新最短间隔 2 秒。ACP 状态读取当前实例已有记录；修改设置后须保存并重载本插件，重载会结束本插件的在途请求。

### 会话与模型切换

在插件配置中每项填一个模型 ID。例如 `deepseek/deepseek-chat`、`openai/gpt-5`、`anthropic/claude-sonnet-4-5`。具体可选项以当前 CLI 的 ACP 目录和本机认证为准。重复项自动合并，`auto`、`default` 和格式错误项会跳过。单个模型缺失、服务商认证失败或原生 ID 冲突时，其他通过校验的模型仍可用。修正配置后重载插件，在**环境与配置**查看每个模型的结果。

用 `/provider` 选择模型后，后续请求直接使用对应的 ACP 模型。ACP 选择结果与请求不一致时返回错误。修改配置列表才需要重载插件。移出的模型会保留原生 ID 和配置并停用，重新加入时仅恢复由插件停用的项。默认模型、备用模型和会话选择仍由 AstrBot 管理。

同一 AstrBot 会话按消息来源、发送者和会话标识串行执行，即使请求选择了不同的模型。不同模型不会共享 ACP 会话。切换后使用 AstrBot 提供的历史，切回时通过历史匹配决定复用已有的 ACP 会话还是重建。群聊可用历史由 AstrBot 的群聊配置决定。没有稳定标识的调用每次新建 ACP 会话。

每个实际使用的服务商各有一个 OpenCode 进程、临时 HOME 和会话库。同一服务商的不同模型可复用进程，每个进程只复制该服务商的 API Key。外部 OAuth 登录、代理环境变量、自定义服务商配置、音频与 AstrBot 工具调用均未接入。

## 推理档位

选中 OpenCode 模型后，在当前聊天发送 `/opencode_effort`，查看 ACP 确认的当前档位和可用档位。再发送 `/opencode_effort high` 等命令，值须来自当前模型的列表。部分模型不提供档位，每个模型可用的值也可能不同。只有 ACP 提供 `default` 时，才可用该值让 OpenCode 使用模型的原生设置。

管理员可在插件配置的**各模型的默认推理档位**（`effort_defaults`）中按完整模型 ID 配置，例如：

```json
{"openrouter/openai/gpt-5": "medium", "deepseek/deepseek-flash": "low"}
```

管理员默认值对该模型的新请求生效，当前用户的会话设置优先。两个地方都留空时沿用 OpenCode 原生行为。配置中使用了本地 ACP 不支持的值时，请求会给出错误，列出已知可选档位。修改管理员默认值后需要保存并重载插件。

会话设置按消息来源、发送者、当前 AstrBot 对话和模型保存。它会随对话保留，重启后仍可恢复。换模型时使用该模型的设置，切回来即可恢复。在群里，同一对话下的不同发送者分别保存。当前没有对话时，命令会先创建空对话。查看和设置档位只使用 ACP 配置接口，不向模型服务发送生成请求。

档位调整会等待当前用户这条对话中的已有请求结束。成功后，下一次聊天会从 AstrBot 提供的历史重建 ACP 会话并重新确认模型和档位。如果回执或后续配置更新与指定档位冲突，插件会返回错误。官方 CLI 协议与实际请求参数已在 OpenCode 1.19.6 上验证。

## 图片输入

OpenCode 1.19.6 通过 ACP 接收图文和多图。插件在首次使用图片时用同一隔离环境下的官方 `opencode models --verbose` 仅读取已选模型的目录项，核对当前模型的图片能力，按完整模型 ID 分别缓存。该检查不会调用模型生成。模型不支持时返回 `image_unsupported`，可在设置中用 `image_unsupported_message` 自定义提示。能力无法确认时返回 `image_capability_unverified`。模型 ID 仍由 ACP 校验。

每轮最多 4 张静态 PNG、JPEG 或 WebP，单张最多 2 MiB，合计最多 4 MiB，每张最多 400 万像素。只接收 AstrBot 准备好的内联数据或其临时目录内的普通文件，不直接下载 URL。超限时日志会记录具体限制和已测得的值。发送给 ACP 的只有当前轮附件。会话重建时保留历史文字并标记旧图缺失，已复用会话中的历史仍由 OpenCode 管理。`wire_bytes` 只统计插件发送的 ACP 帧。

## 隔离与统计

运行时创建临时 HOME 和空工作目录，只复制选定服务商的认证条目。OpenCode 使用专用文本 agent、拒绝工具权限，ACP 也拒绝权限请求。应用按固定清单传递环境变量，默认以 bubblewrap 隔离文件和进程视图。插件管理 `opencode acp` 子进程，通过标准输入输出交换 JSON-RPC。CLI 内部 HTTP 服务绑定回环地址并使用每次启动生成的密码。用户无需启动 `opencode serve` 或填写远程 API 地址。CLI 需要网络访问所选服务商。启用隔离时，创建失败会返回错误。

**可选的直接运行模式。** 管理员可在插件配置中关闭「启用 bubblewrap 文件与进程隔离」（`sandbox_enabled`），保存并重载本插件。此时无需安装 bubblewrap。CLI、ACP 会话和图片能力查询使用真实的临时工作目录、独立 HOME 和 XDG 目录，只复制所选服务商密钥。**进程具有 AstrBot 运行用户的文件访问权限。纯聊天 Agent 和禁止工具调用不能替代操作系统隔离。** 环境页在检测到 root 或有效 Linux capabilities 时额外提示风险。建议以低权限用户或受限容器运行。重新开启后，再次保存并重载即可恢复 bubblewrap。

登录 AstrBot WebUI，在 OpenCode 插件详情打开 **用量与运行状态**。页面显示当前模型、CLI 状态、排队和执行中的请求数，也可以查看近 7、30 或 90 天的请求趋势、成功率、耗时、流量和进程／会话复用情况。在「每日趋势」切换请求次数、Token 用量或平均耗时，点选或拖动图表查看某天的数值，也可用方向键切换日期。Token 详情显示当天有计数的请求数。聊天中的管理员命令 `/opencode_usage` 仍可使用，附加 `session`、`day`、`model` 可查看分组。

在**用量排行 → Token 消耗**查看所选时段哪些模型用了最多 Token，也可切到匿名会话或请求结果。图表显示前 5 项，百分比按时段内所有已记录的总 Token 计算。展开前 20 项明细可查看输入、输出、缓存命中，以及每组有计数的请求数。仅有缺失计数的组不参与 Token 排名；记录为 0 的组可上榜，总量为 0 时占比显示为 `—`。切回**请求次数**可对照调用量。

日期按 UTC 划分。每次尝试单独记录，包含失败、取消和重试。Token 归入实际选中的模型；本地重复请求直接返回缓存回复时没有新的 Token 记录。**Token 用量**读取 OpenCode 1.19.6 写入临时会话库的计数，显示总量、输入、输出和缓存命中，支持按模型、匿名会话和日期查看。输入包含缓存读写，输出包含推理 Token。历史记录、回放和服务商未提供的计数显示为 `—`。插件只保存数字和请求元数据，统计库可沿用。费用和额度以模型服务商的账单为准。

CLI、认证或模型校验失败时，用量页仍会显示历史记录和启动失败原因。启动时的暂时性故障最多尝试 3 次，已有模型的后续请求可在冷却后共用一次校验。认证和模型配置错误需处理后重载。当前聊天失败时提示由 AstrBot 处理后续响应。

使用 `/opencode_source` 可查看许可证和此版本的源码地址。

## 验证与升级

在可以导入 AstrBot 4.29.4 的 Python 环境运行：

```bash
python -m unittest discover -s tests
```

测试推理档位的真实 HTTP 请求参数可运行 `OPENCODE_TEST_BIN=/usr/local/bin/opencode python -m unittest tests.test_effort_cli -v`。测试通过本地模型替身核对 GPT-5 的 `reasoning.effort`，覆盖 bubblewrap 与直接运行模式。

在测试环境安装 Python Playwright 后，设置 `OPENCODE_TEST_CHROMIUM` 为 Chromium 的可执行文件路径，可运行 `python -m unittest tests.test_usage_view -v` 检查图表交互，运行 `python -m unittest tests.test_environment_view -v` 检查首次配置页。

默认测试使用模拟 ACP 对端。下面的可选测试分别在默认沙盒和直接运行模式启动官方 CLI 1.19.6，把上游指向本地模拟模型。它验证两轮文本复用、Token 读取、认证报错，以及真实 CLI 向本地模型替身转发图片字节。还验证纯文本模型在发出上游请求前拒绝图片。

```bash
OPENCODE_TEST_BIN=/usr/local/bin/opencode python -m unittest tests.test_official_cli -v
```

宿主集成测试会在独立的数据目录中安装与升级 ZIP，通过 AstrBot 原生 `/provider` 选中三个模型，用本地模型替身核对收到的模型 ID、接收的认证和 Token 归属，并验证流式取消、重启、模型移除和回滚。可用 `OPENCODE_TEST_PREVIOUS_ZIP` 指向旧版 ZIP，`OPENCODE_TEST_ZIP` 指向待发布 ZIP。运行 `OPENCODE_TEST_BIN=/usr/local/bin/opencode python -m unittest tests.test_host_install -v`。这两组集成测试使用回环模型服务和测试密钥。实际服务商账号和 QQ 投递需在部署环境中验证。

| 状态或错误码 | 处理方法 |
| --- | --- |
| `cli_missing` / `sandbox_missing` | 在 AstrBot 所在的容器或主机核对 CLI、bubblewrap 的绝对路径和执行权限。 |
| `sandbox_unavailable` | 检查部署环境是否允许 bubblewrap 创建 Linux 用户和进程命名空间。 |
| `not_logged_in` / `auth_permissions` | 用 AstrBot 的系统用户在专用 XDG 目录重新登录对应服务商，核对文件路径和权限后重载。 |
| `model_unavailable` | 核对 `opencode models`、服务商前缀和 CLI 版本后重载。 |
| `session_missing` / `process_exited` | 当前请求已失败。再次发送会从宿主历史重建；流中断前可能已显示部分回复。 |
| `timeout` / `queue_timeout` | 前者已开始执行并进入取消流程，重发前可核对用量。后者在排队阶段到期。 |

要升级到指定版本，在本仓库的 GitHub Release 下载 **Source code (zip)**，在 WebUI 的**插件管理 → ＋ → 从文件安装**上传 ZIP。同名插件会覆盖安装。通过仓库 URL 安装的用户也可在插件卡片的**更多 → 重新安装**获取该仓库默认分支的当前版本。AstrBot 4.29.4 的市场更新提示取决于安装来源，选择来源时请核对仓库所有者 `drshenmiao-hash`。

配置字段、原生模型 ID 和统计库兼容旧版。回退 v0.7.0 可继续使用多模型列表，推理档位功能在重新升级到 v0.8.0 后恢复。回退 v0.6.0 时，先确认兼容字段 `model_id` 填写了要保留的模型，再上传旧版 Release ZIP。旧版使用该单一模型，历史用量仍可查询。

会话、图片和校验恢复逻辑改编自 [astrbot_plugin_cursor](https://github.com/drshenmiao-hash/astrbot_plugin_cursor)，原生 Provider 注册与重载流程借鉴 [astrbot_plugin_openai_oauth](https://github.com/wcqqq1214/astrbot_plugin_openai_oauth)。

[AGPL-3.0](LICENSE) · [来源及许可说明](NOTICE) · [OpenCode ACP 文档](https://opencode.ai/docs/acp/)

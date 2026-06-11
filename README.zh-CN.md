# spring-nacos-mcp

[English](README.md)

**面向 Spring Cloud 项目的"项目感知"只读 Nacos MCP server。**

把它指向你的 Spring Cloud 仓库，它会自动读取项目自己的 `application-*` /
`bootstrap-*` 配置文件，发现所有环境（dev / test / pre / prod / ...），让 AI
助手获得覆盖**全部环境**的只读 Nacos 工具——不需要手动配置任何
host、port、namespace、token。

```text
你：    "sso.server.productCode 在 dev 和 test 里一致吗？"

Claude: → nacos_search_config(env=dev, keyword=sso.server.productCode)
        → nacos_diff_config(env_a=dev, env_b=test, data_id=sso.properties)

        "一致——两个环境的值都是 PC-1001。
         不过有一个相关配置不同：sso.server.url 在 dev 指向
         dev-sso.corp.com，在 test 指向 test-sso.corp.com。"
```

## 和官方 nacos-mcp-server 的区别

官方的 [nacos-group/nacos-mcp-server](https://github.com/nacos-group/nacos-mcp-server)
连接**一个集群**，需要手动配置 `--host` / `--port` / `--access_token`，适合运维
一个 Nacos 集群。

本项目回答的是另一个问题：*"**我这个项目**在各环境的配置是什么、差在哪？"*

| | 官方 nacos-mcp-server | spring-nacos-mcp |
|---|---|---|
| 配置方式 | 每个集群手动配 host/port/token | **零配置**：直接从仓库解析 |
| 多环境 | 一个实例连一个集群 | 所有 profile，每个工具都带 `env` 参数 |
| 跨环境 diff | 做不到（单集群连接） | 内置 `nacos_diff_config` |
| Spring 感知 | 无 | shared-configs、file-extension、应用级配置 |
| 写操作 | 规划中 | **永远没有**（只读设计） |

## 快速开始

### 方式 A：uvx / pip（推荐）

```jsonc
// .cursor/mcp.json、.mcp.json（Claude Code）或 claude_desktop_config.json
{
  "mcpServers": {
    "nacos": {
      "command": "uvx",
      "args": ["spring-nacos-mcp"]
    }
  }
}
```

server 默认从工作目录（编辑器的 workspace）向上自动定位仓库根。也可以显式指定：
`"args": ["spring-nacos-mcp", "--repo", "/path/to/repo"]`。

### 方式 B：拷一个文件

整个 server 就是一个零依赖、纯标准库的 Python 单文件：
[`src/spring_nacos_mcp/server.py`](src/spring_nacos_mcp/server.py)。
拷到仓库里任意位置（比如 `tools/nacos_mcp.py`）即可：

```jsonc
{
  "mcpServers": {
    "nacos": { "command": "python", "args": ["./tools/nacos_mcp.py"] }
  }
}
```

内网机器连不上 PyPI 时尤其方便。

### 验证配置

```bash
spring-nacos-mcp --check        # 或：python tools/nacos_mcp.py --check
```

打印发现的全部环境、来源文件，并逐个测试 Nacos 连通性。

## 工具列表

| 工具 | 功能 |
|---|---|
| `nacos_list_envs` | 列出发现的环境及地址/命名空间/分组 |
| `nacos_get_config` | 按 dataId 读取配置原文 |
| `nacos_get_app_config` | 应用配置 + 项目声明的 shared/extension 公共配置 |
| `nacos_list_configs` | 列出命名空间下的 dataId（可模糊过滤） |
| `nacos_search_config` | 全文搜索所有配置内容 |
| `nacos_diff_config` | **跨环境对比同一配置，key 级结构化 diff** |
| `nacos_list_services` | 列出注册中心的服务 |
| `nacos_list_instances` | 列出服务的在线实例（IP/端口/健康状态） |

## 环境发现原理

1. 定位仓库根（`.git`、`pom.xml`、`build.gradle`、`mvnw`、`gradlew` 等标志）。
2. 扫描所有 `*/src/main/resources/` 下的
   `application[-<profile>].{yml,yaml,properties}` 和 `bootstrap[-<profile>].{yml,yaml,properties}`。
   支持多文档 YAML（`spring.config.activate.on-profile`，兼容旧式 `spring.profiles`）。
3. 每个 profile 按优先级合并：
   `bootstrap-<profile>` → `application-<profile>` → 基础 `bootstrap` → 基础 `application`。
4. 提取 `spring.cloud.nacos.*`：server-addr、namespace、用户名密码、配置分组
   （也支持从 `spring.config.import: nacos:...?group=X` 提取）、服务发现分组、
   `file-extension`、`shared-configs` / `extension-configs` / 旧式 `shared-dataids`。
   支持 Spring 宽松绑定（`server-addr` / `serverAddr` / `server_addr` 等价）。
5. `${...}` 占位符从环境变量解析（`${nacos.addr}` 也会尝试 `NACOS_ADDR`），
   `${name:default}` 走默认值；无法解析的环境会被跳过并打印清晰日志。

### 覆盖配置

环境变量（最高优先级），`<ENV>` 为 profile 大写：

```bash
NACOS_DEV_SERVER_ADDR / NACOS_DEV_NAMESPACE / NACOS_DEV_USERNAME /
NACOS_DEV_PASSWORD / NACOS_DEV_GROUP / NACOS_DEV_CONTEXT_PATH
NACOS_USERNAME / NACOS_PASSWORD          # 全局兜底账号
```

或在仓库根放 `.spring-nacos-mcp.yml`，修补已发现的环境或定义仓库里没有的环境：

```yaml
envs:
  staging:
    server-addr: nacos-staging.corp.com:8848
    namespace: ns-staging
    username: readonly
    password: ${STAGING_NACOS_PASSWORD}   # 从环境变量解析
```

## 安全说明

- **结构性只读**：代码只会调用配置/服务的 GET 查询和登录接口，不存在任何写
  Nacos 的代码路径。
- **配置内容会进入 LLM 上下文。** 如果配置里有敏感信息，可开启脱敏：
  `SPRING_NACOS_MCP_MASK=1` 会把 key 含 `password/secret/token/credential/...`
  的值替换为 `***`；也可自定义：`SPRING_NACOS_MCP_MASK=password,apikey`。
  默认不开启。
- 建议通过 `NACOS_USERNAME` / `NACOS_PASSWORD` 使用只读 Nacos 账号，而不是依赖
  配置文件里提交的账号。

## 兼容性

- Python ≥ 3.9，零运行时依赖。
- 通过 v1 OpenAPI 支持 Nacos 1.x / 2.x；登录优先 `/v1/auth/login`，自动回退
  `/v3/auth/user/login`（Nacos 3.x）。支持 `https://` 地址和逗号分隔的集群地址。
- Nacos 3.x 当前版本保留 v1 OpenAPI 兼容；如果你的部署禁用了 v1，请提 issue，
  v3 API 后端在路线图中。

## 已知限制

- 内置 YAML 解析器覆盖 Spring 配置文件常用子集（嵌套 map、列表、多文档），
  不支持锚点和 flow 语法。
- Maven profile filtering 注入的 `@...@` 占位符不解析，这类仓库请用覆盖文件。

## License

[Apache-2.0](LICENSE)

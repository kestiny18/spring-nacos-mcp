# AI agent installation guide for spring-nacos-mcp

This file is written for AI agents (Cline, Cursor, Claude Code, Codex, Trae, ...)
that were asked to install this MCP server. Follow the steps in order. Answer the
user in whatever language they are using.

## What you are installing

A read-only Nacos MCP server for Spring Cloud repositories. It must run with its
working directory inside (or be pointed at) the user's **Spring Cloud project repo** —
it discovers Nacos environments from the repo's `application-*` / `bootstrap-*` files.
It is a single Python file with zero dependencies. Requires Python >= 3.9.

## Step 1 — locate the target repo

The target is the user's Spring Cloud project (contains `pom.xml` or `build.gradle`
and `*/src/main/resources/application-*.yml|properties` files) — usually the current
workspace. If the workspace is not a Spring project, ask the user which repo to use.

## Step 2 — install (pick ONE method)

### Method A: download the single file (preferred; works on intranet via copy)

```bash
# from the repo root; adjust 'tools/' to taste
mkdir -p tools
curl -sfL -o tools/nacos_mcp.py https://raw.githubusercontent.com/kestiny18/spring-nacos-mcp/main/src/spring_nacos_mcp/server.py
```

On Windows PowerShell:

```powershell
mkdir tools -Force
irm https://raw.githubusercontent.com/kestiny18/spring-nacos-mcp/main/src/spring_nacos_mcp/server.py -OutFile tools/nacos_mcp.py
```

The server command is then: `python tools/nacos_mcp.py` (use `py` instead of
`python` on Windows if needed — verify with `python --version` first).

### Method B: uv / pip from git (no PyPI involved)

If `uv` is available, the server command is:

```
uvx --from git+https://github.com/kestiny18/spring-nacos-mcp spring-nacos-mcp
```

Or with pip: `pip install git+https://github.com/kestiny18/spring-nacos-mcp`,
then the command is `spring-nacos-mcp`.

## Step 3 — register in the MCP client config

**Register the server under the exact name `spring-nacos-mcp`** — do not shorten it
to `nacos`, which would collide with the official nacos-mcp-server if the user
installs both, and makes the server harder to recognize in client UIs.

Use the command from Step 2. Relative paths like `tools/nacos_mcp.py` only work if
the client launches MCP servers with the workspace as working directory (Cursor and
Claude Code do); otherwise use an absolute path and/or add
`--repo <absolute-repo-path>` to args.

**Cursor** — `.cursor/mcp.json` in the repo (project-level):

```json
{
  "mcpServers": {
    "spring-nacos-mcp": { "command": "python", "args": ["tools/nacos_mcp.py"] }
  }
}
```

**Claude Code** — run `claude mcp add spring-nacos-mcp -- python tools/nacos_mcp.py`,
or write the same JSON as Cursor into `.mcp.json` at the repo root.

**Claude Desktop** — `claude_desktop_config.json`, same `mcpServers` shape, but use
an absolute path and add `"args": [..., "--repo", "<absolute-repo-path>"]` because
Claude Desktop does not start servers inside the workspace.

**Codex** — `~/.codex/config.toml`:

```toml
[mcp_servers.spring-nacos-mcp]
command = "python"
args = ["<absolute-path>/tools/nacos_mcp.py", "--repo", "<absolute-repo-path>"]
```

**Trae / other clients** — any client that accepts `command` + `args` works the
same way; prefer absolute paths plus `--repo` when unsure about the working directory.

## Step 4 — verify

```bash
python tools/nacos_mcp.py --check          # or: spring-nacos-mcp --check
```

Interpret the exit code:

- **0** — environments discovered and all Nacos servers reachable. Done; tell the
  user which environments were found.
- **2** — installed correctly, environments discovered, but some Nacos servers are
  unreachable. This is usually network/VPN, not an install problem. Show the user
  the FAIL lines and finish.
- **1** — no environments discovered. See troubleshooting below before giving up.

## Step 5 — troubleshooting exit code 1

1. Confirm config files exist: `*/src/main/resources/application-*.yml` (or
   `bootstrap-*`, `.yaml`, `.properties`). If they live elsewhere, the layout is
   unsupported — create `.spring-nacos-mcp.yml` instead (next point).
2. If `spring.cloud.nacos.server-addr` uses `${...}` placeholders, the log names the
   unresolved variables: either export them, or define the environments explicitly
   in `.spring-nacos-mcp.yml` at the repo root:

```yaml
envs:
  dev:
    server-addr: nacos-dev.example.com:8848
    namespace: ns-dev
```

3. Credentials can be supplied via env vars in the MCP client config:
   `NACOS_USERNAME` / `NACOS_PASSWORD` (global) or `NACOS_DEV_PASSWORD` (per env).

## Security notes to relay to the user

- The server is read-only by construction (GET + login only).
- Config contents are sent to the LLM. Offer to set `SPRING_NACOS_MCP_MASK=1` in the
  server's env to mask values whose keys look like passwords/secrets/tokens.

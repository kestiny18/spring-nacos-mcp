#!/usr/bin/env python3
"""spring-nacos-mcp — project-aware, read-only Nacos MCP server for Spring Cloud repos.

Point it at a Spring Cloud repository and it discovers every environment
(dev/test/pre/prod/...) from the project's own application-*/bootstrap-* files,
then exposes read-only Nacos tools (get/list/search/diff configs, list
services/instances) over MCP stdio. No manual host/port/namespace setup.

Read-only by design: only GET requests and the login endpoint are ever called.

Zero runtime dependencies (pure standard library). This single file is also
directly runnable: copy it anywhere inside your repo and run `python server.py`.

Protocol: MCP over stdio (newline-delimited JSON-RPC 2.0). All logging goes to
stderr; stdout carries protocol messages only.
"""

import argparse
import difflib
import glob
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

PROTOCOL_VERSION = "2025-06-18"
SERVER_NAME = "spring-nacos-mcp"
SERVER_VERSION = "0.1.0"

NACOS_DEFAULT_GROUP = "DEFAULT_GROUP"
HTTP_TIMEOUT = 10
SEARCH_MAX_PAGES = 20
SEARCH_PAGE_SIZE = 50
DIFF_MAX_KEYS = 300

ROOT_MARKERS = (
    ".git",
    "pom.xml",
    "build.gradle",
    "build.gradle.kts",
    "settings.gradle",
    "settings.gradle.kts",
    "mvnw",
    "gradlew",
)

OVERRIDE_FILE_NAMES = (".spring-nacos-mcp.yml", ".spring-nacos-mcp.yaml")

_MASK_DEFAULT_PATTERNS = (
    "password",
    "passwd",
    "secret",
    "token",
    "credential",
    "private-key",
    "privatekey",
    "access-key",
    "accesskey",
)


def log(*args):
    print("[spring-nacos-mcp]", *args, file=sys.stderr, flush=True)


class NacosError(Exception):
    pass


# ---------------------------------------------------------------------------
# Minimal YAML parser (subset sufficient for Spring application/bootstrap files)
# ---------------------------------------------------------------------------

def _clean_scalar(val):
    """Strip quotes and trailing inline comments from a scalar value."""
    val = val.strip()
    if not val:
        return ""
    if val[0] in "\"'":
        quote = val[0]
        end = val.find(quote, 1)
        if end != -1:
            return val[1:end]
        return val[1:]
    # An inline comment starts with whitespace followed by '#'
    m = re.search(r"\s#", val)
    if m:
        val = val[: m.start()]
    return val.strip()


def _is_mapping_line(line):
    """True when the line is `key: value` or `key:` (not a plain scalar with a colon)."""
    idx = line.find(":")
    if idx <= 0:
        return False
    rest = line[idx + 1:]
    return rest == "" or rest.startswith(" ")


def split_yaml_documents(text):
    """Split a YAML stream into documents on `---` separators."""
    docs, cur = [], []
    for raw in text.splitlines():
        stripped = raw.strip()
        if stripped == "---" or stripped.startswith("--- "):
            docs.append(cur)
            cur = []
        elif stripped == "...":
            continue
        else:
            cur.append(raw)
    docs.append(cur)
    return ["\n".join(d) for d in docs if any(ln.strip() for ln in d)]


def parse_yaml_doc(text):
    """Parse one YAML document: nested maps, lists of scalars/maps, scalars.

    Anchors, multi-line scalars and flow collections are not supported; such
    lines degrade to plain strings or are skipped. Good enough for Spring
    Boot configuration files.
    """
    root = {}
    # frames: {"indent": key-line indent, "cont": dict|list, "parent": container, "key": key in parent}
    frames = [{"indent": -1, "cont": root, "parent": None, "key": None}]

    def handle_kv(indent, key, val):
        while len(frames) > 1 and frames[-1]["indent"] >= indent:
            frames.pop()
        parent = frames[-1]["cont"]
        if not isinstance(parent, dict):
            return
        if val.strip() == "":
            child = {}
            parent[key] = child
            frames.append({"indent": indent, "cont": child, "parent": parent, "key": key})
        else:
            parent[key] = _clean_scalar(val)

    for raw in text.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        expanded = raw.replace("\t", "  ")
        indent = len(expanded) - len(expanded.lstrip(" "))
        line = expanded.strip()

        if line == "-" or line.startswith("- "):
            # Find (or create by converting an empty dict) the owning list.
            while True:
                top = frames[-1]
                cont = top["cont"]
                if isinstance(cont, list) and top["indent"] <= indent:
                    break
                if (
                    isinstance(cont, dict)
                    and not cont
                    and top["indent"] <= indent
                    and top["parent"] is not None
                ):
                    new_list = []
                    top["parent"][top["key"]] = new_list
                    top["cont"] = new_list
                    cont = new_list
                    break
                if len(frames) == 1:
                    break
                frames.pop()
            owner = frames[-1]["cont"]
            if not isinstance(owner, list):
                continue  # list item without a list context; ignore
            item = line[1:].strip()
            if not item:
                d = {}
                owner.append(d)
                frames.append({"indent": indent, "cont": d, "parent": owner, "key": len(owner) - 1})
            elif _is_mapping_line(item):
                d = {}
                owner.append(d)
                frames.append({"indent": indent, "cont": d, "parent": owner, "key": len(owner) - 1})
                key, _, val = item.partition(":")
                handle_kv(indent + 2, key.strip(), val)
            else:
                owner.append(_clean_scalar(item))
            continue

        if _is_mapping_line(line):
            key, _, val = line.partition(":")
            handle_kv(indent, key.strip(), val)
    return root


# ---------------------------------------------------------------------------
# .properties parser
# ---------------------------------------------------------------------------

def parse_properties(text):
    """Parse Java .properties content into a flat {key: value} dict."""
    flat = {}
    pending = ""
    for raw in text.splitlines():
        line = pending + raw.strip()
        pending = ""
        if not line or line[0] in "#!":
            continue
        if line.endswith("\\") and not line.endswith("\\\\"):
            pending = line[:-1]
            continue
        sep_pos = len(line)
        for sep in ("=", ":"):
            p = line.find(sep)
            if p != -1:
                sep_pos = min(sep_pos, p)
        if sep_pos == len(line):
            continue
        key = line[:sep_pos].strip()
        val = line[sep_pos + 1:].strip()
        if key:
            flat[key] = val
    return flat


# ---------------------------------------------------------------------------
# Flattening + relaxed-binding lookup
# ---------------------------------------------------------------------------

def flatten_config(data, prefix=""):
    """Flatten nested dicts to dot-keys. Lists are kept whole under their key."""
    out = {}
    if isinstance(data, dict):
        for k, v in data.items():
            kk = "{}.{}".format(prefix, k) if prefix else str(k)
            if isinstance(v, dict):
                out.update(flatten_config(v, kk))
            else:
                out[kk] = v
    return out


def _norm_key(key):
    """Spring relaxed binding: `server-addr`, `serverAddr`, `server_addr` are one key."""
    return ".".join(seg.lower().replace("-", "").replace("_", "") for seg in key.split("."))


class ConfigSource:
    """One parsed configuration document with relaxed-binding lookups."""

    def __init__(self, flat, path, raw_text=""):
        self.path = path
        self.raw_text = raw_text
        self.flat = flat
        self.normed = {_norm_key(k): v for k, v in flat.items()}

    def get(self, *keys):
        for key in keys:
            v = self.normed.get(_norm_key(key))
            if v is not None and v != "":
                return v
        return None


# ---------------------------------------------------------------------------
# ${...} placeholder resolution
# ---------------------------------------------------------------------------

_PLACEHOLDER_RE = re.compile(r"\$\{([^}:]+)(?::([^}]*))?\}")


def resolve_placeholders(value, unresolved=None):
    """Resolve ${name} / ${name:default} from environment variables.

    Tries the literal name, then UPPER_SNAKE. Unresolved placeholders are left
    in place and recorded in `unresolved` (a set) when provided.
    """
    if not isinstance(value, str) or "${" not in value:
        return value

    def repl(m):
        name, default = m.group(1).strip(), m.group(2)
        for candidate in (name, name.upper().replace(".", "_").replace("-", "_")):
            if candidate in os.environ:
                return os.environ[candidate]
        if default is not None:
            return default
        if unresolved is not None:
            unresolved.add(name)
        return m.group(0)

    return _PLACEHOLDER_RE.sub(repl, value)


# ---------------------------------------------------------------------------
# Spring project discovery
# ---------------------------------------------------------------------------

def find_repo_root(start):
    """Walk upward from `start` until a repo marker is found."""
    cur = os.path.abspath(start)
    while True:
        for marker in ROOT_MARKERS:
            if os.path.exists(os.path.join(cur, marker)):
                return cur
        parent = os.path.dirname(cur)
        if parent == cur:
            return None
        cur = parent


_CONFIG_FILE_RE = re.compile(
    r"^(application|bootstrap)(?:-([\w.]+))?\.(yml|yaml|properties)$"
)


def scan_config_files(repo_root):
    """Find Spring config files under any */src/main/resources directory.

    Returns a list of dicts: {path, kind: application|bootstrap, profile: str|None, ext}.
    """
    patterns = [
        os.path.join(repo_root, "src", "main", "resources", "*"),
        os.path.join(repo_root, "**", "src", "main", "resources", "*"),
    ]
    seen, results = set(), []
    for pattern in patterns:
        for path in glob.glob(pattern, recursive=True):
            base = os.path.basename(path)
            m = _CONFIG_FILE_RE.match(base)
            if not m or not os.path.isfile(path):
                continue
            norm = os.path.normpath(path)
            if norm in seen:
                continue
            seen.add(norm)
            results.append(
                {
                    "path": norm,
                    "kind": m.group(1),
                    "profile": m.group(2),
                    "ext": m.group(3),
                }
            )
    return results


def load_sources(file_info):
    """Parse one config file into a list of (profile, ConfigSource).

    A YAML file may contain several documents; documents carrying
    `spring.config.activate.on-profile` (or legacy `spring.profiles`) are bound
    to those profiles, others inherit the file-level profile.
    """
    path = file_info["path"]
    try:
        with open(path, "r", encoding="utf-8") as f:
            text = f.read()
    except OSError as e:
        log("cannot read {}: {}".format(path, e))
        return []

    out = []
    if file_info["ext"] == "properties":
        flat = parse_properties(text)
        out.append((file_info["profile"], ConfigSource(flat, path, text)))
        return out

    for doc_text in split_yaml_documents(text):
        data = parse_yaml_doc(doc_text)
        flat = flatten_config(data)
        src = ConfigSource(flat, path, doc_text)
        on_profile = src.get(
            "spring.config.activate.on-profile", "spring.profiles"
        )
        if on_profile:
            for prof in re.split(r"[,\s]+", str(on_profile)):
                prof = prof.strip()
                if prof and not prof.startswith("!"):
                    out.append((prof, src))
        else:
            out.append((file_info["profile"], src))
    return out


def _parse_shared_entry(entry):
    if isinstance(entry, str):
        val = entry.strip()
        return {"dataId": val, "group": None} if val else None
    if isinstance(entry, dict):
        normed = {_norm_key(k): v for k, v in entry.items()}
        data_id = normed.get("dataid")
        if not data_id:
            return None
        return {"dataId": str(data_id), "group": normed.get("group")}
    return None


def _extract_import_group(sources):
    """Pull `?group=X` out of any spring.config.import nacos: entries."""
    for src in sources:
        for v in src.flat.values():
            values = v if isinstance(v, list) else [v]
            for item in values:
                if isinstance(item, str) and "nacos:" in item:
                    m = re.search(r"\?group=([^&\"'\s]+)", item)
                    if m:
                        return m.group(1)
        m = re.search(r"nacos:[^\n]*\?group=([^&\"'\s]+)", src.raw_text)
        if m:
            return m.group(1)
    return None


def build_connection(profile, sources, unresolved=None):
    """Merge an ordered list of ConfigSources into one connection dict.

    `sources` must already be in priority order (highest first).
    """

    def first(*keys):
        for src in sources:
            v = src.get(*keys)
            if v is not None:
                return resolve_placeholders(v, unresolved)
        return None

    server_addr = first(
        "spring.cloud.nacos.server-addr",
        "spring.cloud.nacos.config.server-addr",
        "spring.cloud.nacos.discovery.server-addr",
    )
    if not server_addr or "${" in str(server_addr):
        return None

    namespace = first(
        "spring.cloud.nacos.config.namespace",
        "spring.cloud.nacos.namespace",
        "spring.cloud.nacos.discovery.namespace",
    )
    if namespace is None or str(namespace).lower() == "public":
        namespace = ""  # Nacos "public" namespace uses an empty tenant id

    config_group = first("spring.cloud.nacos.config.group") or _extract_import_group(
        sources
    ) or NACOS_DEFAULT_GROUP
    discovery_group = first("spring.cloud.nacos.discovery.group") or NACOS_DEFAULT_GROUP

    shared = []
    for key in (
        "spring.cloud.nacos.config.shared-configs",
        "spring.cloud.nacos.config.extension-configs",
        "spring.cloud.nacos.config.ext-config",
    ):
        for src in sources:
            v = src.get(key)
            if isinstance(v, list):
                for entry in v:
                    parsed = _parse_shared_entry(entry)
                    if parsed and parsed["dataId"] not in [s["dataId"] for s in shared]:
                        shared.append(parsed)
                break
    legacy_ids = first("spring.cloud.nacos.config.shared-dataids")
    if legacy_ids:
        for data_id in str(legacy_ids).split(","):
            data_id = data_id.strip()
            if data_id and data_id not in [s["dataId"] for s in shared]:
                shared.append({"dataId": data_id, "group": None})

    return {
        "profile": profile,
        "serverAddr": str(server_addr),
        "namespace": str(namespace),
        "username": first("spring.cloud.nacos.username", "spring.cloud.nacos.config.username") or "nacos",
        "password": first("spring.cloud.nacos.password", "spring.cloud.nacos.config.password") or "",
        "configGroup": str(config_group),
        "discoveryGroup": str(discovery_group),
        "fileExtension": str(first("spring.cloud.nacos.config.file-extension") or "properties"),
        "appName": first("spring.application.name"),
        "sharedConfigs": shared,
        "contextPath": "nacos",
    }


def _env_var(profile, suffix):
    key = "NACOS_{}_{}".format(re.sub(r"\W", "_", profile).upper(), suffix)
    return os.environ.get(key)


def apply_env_overrides(conn):
    profile = conn["profile"]
    mapping = {
        "SERVER_ADDR": "serverAddr",
        "NAMESPACE": "namespace",
        "USERNAME": "username",
        "PASSWORD": "password",
        "GROUP": "configGroup",
        "CONTEXT_PATH": "contextPath",
    }
    for suffix, field in mapping.items():
        v = _env_var(profile, suffix)
        if v is not None:
            conn[field] = v
    for global_key, field in (("NACOS_USERNAME", "username"), ("NACOS_PASSWORD", "password")):
        if not _env_var(profile, field.upper()) and os.environ.get(global_key):
            if field == "username" and conn["username"] == "nacos":
                conn[field] = os.environ[global_key]
            elif field == "password" and conn["password"] == "":
                conn[field] = os.environ[global_key]
    return conn


def load_override_file(repo_root):
    """Optional .spring-nacos-mcp.yml at repo root: define or patch environments."""
    for name in OVERRIDE_FILE_NAMES:
        path = os.path.join(repo_root, name)
        if not os.path.exists(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as f:
                docs = split_yaml_documents(f.read())
        except OSError:
            return {}
        merged = {}
        for doc in docs:
            data = parse_yaml_doc(doc)
            envs = data.get("envs") or {}
            if isinstance(envs, dict):
                merged.update(envs)
        return merged
    return {}


def _apply_override_entry(conn, entry):
    if not isinstance(entry, dict):
        return conn
    normed = {_norm_key(k): v for k, v in entry.items()}
    field_map = {
        "serveraddr": "serverAddr",
        "namespace": "namespace",
        "username": "username",
        "password": "password",
        "group": "configGroup",
        "configgroup": "configGroup",
        "discoverygroup": "discoveryGroup",
        "contextpath": "contextPath",
        "fileextension": "fileExtension",
    }
    for nk, field in field_map.items():
        if nk in normed and normed[nk] is not None:
            conn[field] = str(normed[nk])
    return conn


def discover_environments(repo_root):
    """Build {profile: connection} for every environment found in the repo."""
    files = scan_config_files(repo_root)
    # module dir -> profile -> priority-ordered sources
    by_module = {}
    profiles = set()
    for info in files:
        module = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(info["path"]))))
        for profile, src in load_sources(info):
            if profile:
                profiles.add(profile)
            prio = (
                0 if (info["kind"] == "bootstrap" and profile) else
                1 if (info["kind"] == "application" and profile) else
                2 if info["kind"] == "bootstrap" else
                3
            )
            by_module.setdefault(module, []).append((prio, profile, src))

    overrides = load_override_file(repo_root)
    for prof in overrides:
        profiles.add(prof)

    envs = {}
    unresolved = {}
    modules = sorted(by_module, key=lambda m: (m.count(os.sep), m))
    for profile in sorted(profiles):
        for module in modules:
            entries = by_module.get(module, [])
            candidates = [
                (prio, src)
                for prio, prof, src in entries
                if prof == profile or prof is None
            ]
            candidates.sort(key=lambda t: t[0])
            missing = set()
            conn = build_connection(profile, [src for _, src in candidates], missing)
            if conn:
                conn["_source"] = os.path.relpath(module, repo_root).replace("\\", "/") or "."
                envs[profile] = conn
                break
            if missing:
                unresolved.setdefault(profile, set()).update(missing)
        if profile not in envs and profile in overrides:
            base = {
                "profile": profile,
                "serverAddr": "",
                "namespace": "",
                "username": "nacos",
                "password": "",
                "configGroup": NACOS_DEFAULT_GROUP,
                "discoveryGroup": NACOS_DEFAULT_GROUP,
                "fileExtension": "properties",
                "appName": None,
                "sharedConfigs": [],
                "contextPath": "nacos",
                "_source": "override-file",
            }
            envs[profile] = base

    for profile, conn in envs.items():
        if profile in overrides:
            _apply_override_entry(conn, overrides[profile])
        apply_env_overrides(conn)
    envs = {p: c for p, c in envs.items() if c.get("serverAddr")}

    for profile, names in unresolved.items():
        if profile not in envs:
            log(
                "env '{}' skipped: unresolved placeholders {} — set those variables, "
                "or define the env in .spring-nacos-mcp.yml".format(profile, sorted(names))
            )
    return envs


# ---------------------------------------------------------------------------
# Nacos OpenAPI client
# ---------------------------------------------------------------------------

class NacosClient:
    def __init__(self, envs):
        self.envs = envs
        self._tokens = {}  # profile -> (token, expire_ts)

    def conn(self, env):
        c = self.envs.get(env)
        if not c:
            raise NacosError(
                "unknown environment '{}', available: {}".format(
                    env, ", ".join(sorted(self.envs)) or "(none)"
                )
            )
        return c

    @staticmethod
    def _base_url(conn):
        addr = conn["serverAddr"].split(",")[0].strip()
        if addr.startswith("http://") or addr.startswith("https://"):
            scheme, rest = addr.split("://", 1)
        else:
            scheme, rest = "http", addr
        rest = rest.rstrip("/")
        ctx = (conn.get("contextPath") or "nacos").strip("/")
        return "{}://{}/{}".format(scheme, rest, ctx) if ctx else "{}://{}".format(scheme, rest)

    @staticmethod
    def _http(method, url, data=None):
        body = None
        headers = {"Accept": "application/json"}
        if data is not None:
            body = urllib.parse.urlencode(data).encode("utf-8")
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
                return resp.status, resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", errors="replace")
        except Exception as e:  # noqa: BLE001
            raise NacosError("request to {} failed: {}".format(url, e)) from e

    def _login(self, env):
        conn = self.conn(env)
        base = self._base_url(conn)
        creds = {"username": conn.get("username", "nacos"), "password": conn.get("password", "")}
        for path in ("/v1/auth/login", "/v3/auth/user/login"):
            try:
                status, text = self._http("POST", base + path, data=creds)
            except NacosError:
                raise
            if status == 200:
                try:
                    payload = json.loads(text)
                except json.JSONDecodeError:
                    return "", 0
                if isinstance(payload.get("data"), dict):
                    payload = payload["data"]
                token = payload.get("accessToken", "")
                ttl = int(payload.get("tokenTtl", 18000))
                return token, ttl
            if status in (404, 405, 501):
                continue  # endpoint absent on this Nacos version, try next
            log("login on '{}' via {} returned {}, continuing without token".format(env, path, status))
            return "", 0
        return "", 0

    def _token(self, env):
        now = time.time()
        cached = self._tokens.get(env)
        if cached and cached[1] > now + 60:
            return cached[0]
        token, ttl = self._login(env)
        if token:
            self._tokens[env] = (token, now + ttl)
        return token

    def _url(self, env, path, params):
        conn = self.conn(env)
        q = {k: v for k, v in params.items() if v is not None}
        token = self._token(env)
        if token:
            q["accessToken"] = token
        return "{}{}?{}".format(self._base_url(conn), path, urllib.parse.urlencode(q))

    # -- config --

    def get_config(self, env, data_id, group=None):
        conn = self.conn(env)
        group = group or conn["configGroup"]
        url = self._url(
            env,
            "/v1/cs/configs",
            {"dataId": data_id, "group": group, "tenant": conn["namespace"]},
        )
        status, text = self._http("GET", url)
        if status != 200 or text == "":
            raise NacosError(
                "get config failed env={} dataId={} group={} status={} body={}".format(
                    env, data_id, group, status, text[:200]
                )
            )
        return text

    def list_configs(self, env, group=None, data_id=None, page_no=1, page_size=50, include_content=False):
        conn = self.conn(env)
        params = {
            "search": "blur" if data_id else "accurate",
            "dataId": ("*{}*".format(data_id) if data_id else ""),
            "group": group or "",
            "tenant": conn["namespace"],
            "pageNo": page_no,
            "pageSize": page_size,
        }
        status, text = self._http("GET", self._url(env, "/v1/cs/configs", params))
        if status != 200:
            raise NacosError("list configs failed status={} body={}".format(status, text[:200]))
        payload = json.loads(text)
        items = []
        for it in payload.get("pageItems", []):
            row = {"dataId": it.get("dataId"), "group": it.get("group"), "type": it.get("type")}
            if include_content:
                row["content"] = it.get("content")
            items.append(row)
        return {
            "totalCount": payload.get("totalCount"),
            "pageNumber": payload.get("pageNumber"),
            "pagesAvailable": payload.get("pagesAvailable"),
            "items": items,
        }

    def search_config(self, env, keyword, group=None):
        conn = self.conn(env)
        matches = []
        kw = keyword.lower()
        for page in range(1, SEARCH_MAX_PAGES + 1):
            params = {
                "search": "accurate",
                "dataId": "",
                "group": group or "",
                "tenant": conn["namespace"],
                "pageNo": page,
                "pageSize": SEARCH_PAGE_SIZE,
            }
            status, text = self._http("GET", self._url(env, "/v1/cs/configs", params))
            if status != 200:
                raise NacosError("search failed status={} body={}".format(status, text[:200]))
            payload = json.loads(text)
            for it in payload.get("pageItems", []):
                content = it.get("content") or ""
                hits = [ln.strip() for ln in content.splitlines() if kw in ln.lower()]
                if hits:
                    matches.append(
                        {"dataId": it.get("dataId"), "group": it.get("group"), "hits": hits[:20]}
                    )
            if page >= payload.get("pagesAvailable", 1):
                break
        return {"keyword": keyword, "matchedConfigs": len(matches), "results": matches}

    # -- naming --

    def list_services(self, env, group=None, page_no=1, page_size=100):
        conn = self.conn(env)
        params = {
            "pageNo": page_no,
            "pageSize": page_size,
            "namespaceId": conn["namespace"],
            "groupName": group or conn["discoveryGroup"],
        }
        status, text = self._http("GET", self._url(env, "/v1/ns/service/list", params))
        if status != 200:
            raise NacosError("list services failed status={} body={}".format(status, text[:200]))
        return json.loads(text)

    def list_instances(self, env, service_name, group=None):
        conn = self.conn(env)
        params = {
            "serviceName": service_name,
            "namespaceId": conn["namespace"],
            "groupName": group or conn["discoveryGroup"],
        }
        status, text = self._http("GET", self._url(env, "/v1/ns/instance/list", params))
        if status != 200:
            raise NacosError("list instances failed status={} body={}".format(status, text[:200]))
        return json.loads(text)


# ---------------------------------------------------------------------------
# Masking of sensitive values (opt-in)
# ---------------------------------------------------------------------------

def mask_patterns():
    raw = os.environ.get("SPRING_NACOS_MCP_MASK", "")
    if not raw:
        return ()
    if raw.strip().lower() in ("1", "true", "yes", "on"):
        return _MASK_DEFAULT_PATTERNS
    return tuple(p.strip().lower() for p in raw.split(",") if p.strip())


_KV_LINE_RE = re.compile(r"^(\s*)([^\s=:#!][^=:]*?)(\s*[=:]\s*)(.+)$")


def mask_text(text, patterns=None):
    patterns = mask_patterns() if patterns is None else patterns
    if not patterns:
        return text
    out = []
    for line in text.splitlines():
        m = _KV_LINE_RE.match(line)
        if m and any(p in m.group(2).lower() for p in patterns):
            out.append(m.group(1) + m.group(2) + m.group(3) + "***")
        else:
            out.append(line)
    return "\n".join(out)


def mask_value(key, value, patterns=None):
    patterns = mask_patterns() if patterns is None else patterns
    if patterns and any(p in key.lower() for p in patterns):
        return "***"
    return value


# ---------------------------------------------------------------------------
# Config content parsing for diff
# ---------------------------------------------------------------------------

def _flatten_plain(data, prefix=""):
    out = {}
    if isinstance(data, dict):
        for k, v in data.items():
            kk = "{}.{}".format(prefix, k) if prefix else str(k)
            out.update(_flatten_plain(v, kk))
    elif isinstance(data, list):
        for i, v in enumerate(data):
            out.update(_flatten_plain(v, "{}[{}]".format(prefix, i)))
    else:
        out[prefix] = data
    return out


def parse_config_content(data_id, content):
    """Parse config content into a flat dict by extension; None when unsupported."""
    lower = data_id.lower()
    try:
        if lower.endswith(".properties"):
            return parse_properties(content)
        if lower.endswith((".yml", ".yaml")):
            merged = {}
            for doc in split_yaml_documents(content):
                merged.update(_flatten_plain(parse_yaml_doc(doc)))
            return merged
        if lower.endswith(".json"):
            return _flatten_plain(json.loads(content))
    except Exception:  # noqa: BLE001
        return None
    return None


def diff_configs(data_id, content_a, content_b, label_a, label_b):
    parsed_a = parse_config_content(data_id, content_a)
    parsed_b = parse_config_content(data_id, content_b)
    patterns = mask_patterns()

    if parsed_a is None or parsed_b is None:
        diff = "\n".join(
            difflib.unified_diff(
                mask_text(content_a, patterns).splitlines(),
                mask_text(content_b, patterns).splitlines(),
                fromfile=label_a,
                tofile=label_b,
                lineterm="",
            )
        )
        return {"format": "text", "identical": content_a == content_b, "unifiedDiff": diff}

    only_a, only_b, changed, same = {}, {}, {}, 0
    for k in sorted(set(parsed_a) | set(parsed_b)):
        in_a, in_b = k in parsed_a, k in parsed_b
        if in_a and not in_b:
            only_a[k] = mask_value(k, parsed_a[k], patterns)
        elif in_b and not in_a:
            only_b[k] = mask_value(k, parsed_b[k], patterns)
        elif parsed_a[k] != parsed_b[k]:
            changed[k] = {
                label_a: mask_value(k, parsed_a[k], patterns),
                label_b: mask_value(k, parsed_b[k], patterns),
            }
        else:
            same += 1

    truncated = False
    if len(only_a) + len(only_b) + len(changed) > DIFF_MAX_KEYS:
        truncated = True
        only_a = dict(list(only_a.items())[:DIFF_MAX_KEYS // 3])
        only_b = dict(list(only_b.items())[:DIFF_MAX_KEYS // 3])
        changed = dict(list(changed.items())[:DIFF_MAX_KEYS // 3])

    return {
        "format": "keys",
        "identical": not only_a and not only_b and not changed,
        "equalKeys": same,
        "onlyIn_{}".format(label_a): only_a,
        "onlyIn_{}".format(label_b): only_b,
        "changed": changed,
        "truncated": truncated,
    }


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------

def build_tools(env_names):
    env_schema = {"type": "string", "description": "Target environment (Spring profile)"}
    if env_names:
        env_schema = dict(env_schema, enum=sorted(env_names))

    return [
        {
            "name": "nacos_list_envs",
            "description": (
                "List the environments (Spring profiles) auto-discovered from this "
                "repository's application/bootstrap files, with each environment's "
                "Nacos server address, namespace and groups. Call this first if you "
                "are unsure which environments exist."
            ),
            "inputSchema": {"type": "object", "properties": {}},
        },
        {
            "name": "nacos_get_config",
            "description": (
                "Read the raw content of one Nacos config by its exact dataId "
                "(e.g. 'order-service.properties'). Use nacos_search_config first "
                "when you don't know which dataId contains a key."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "env": env_schema,
                    "data_id": {"type": "string", "description": "Exact dataId, e.g. order-service.properties"},
                    "group": {"type": "string", "description": "Config group; defaults to the group from project config"},
                },
                "required": ["env", "data_id"],
            },
        },
        {
            "name": "nacos_get_app_config",
            "description": (
                "Read the effective configuration of one application: its own config "
                "(<app>.<file-extension>) plus the shared/extension configs declared "
                "in the project (spring.cloud.nacos.config.shared-configs). "
                "Prefer this over nacos_get_config when asked about an app's settings."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "env": env_schema,
                    "app": {"type": "string", "description": "Application name (spring.application.name) or a full dataId"},
                    "group": {"type": "string"},
                },
                "required": ["env", "app"],
            },
        },
        {
            "name": "nacos_list_configs",
            "description": (
                "List config dataIds in an environment's namespace (no content by "
                "default). Optionally fuzzy-filter by dataId substring."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "env": env_schema,
                    "group": {"type": "string"},
                    "data_id": {"type": "string", "description": "Optional dataId fuzzy keyword"},
                    "page_no": {"type": "integer", "default": 1},
                    "page_size": {"type": "integer", "default": 50},
                    "include_content": {"type": "boolean", "default": False},
                },
                "required": ["env"],
            },
        },
        {
            "name": "nacos_search_config",
            "description": (
                "Full-text search across all config contents in one environment. "
                "Returns matching dataIds with the matching lines. Use this to find "
                "which config file defines a property key."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "env": env_schema,
                    "keyword": {"type": "string", "description": "Case-insensitive keyword"},
                    "group": {"type": "string"},
                },
                "required": ["env", "keyword"],
            },
        },
        {
            "name": "nacos_diff_config",
            "description": (
                "Compare one config (dataId) between two environments and return a "
                "structured key-level diff: keys only in A, only in B, and changed "
                "values. The best tool for questions like 'is X consistent between "
                "dev and test?'."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "env_a": dict(env_schema, description="First environment"),
                    "env_b": dict(env_schema, description="Second environment"),
                    "data_id": {"type": "string", "description": "Exact dataId to compare"},
                    "group": {"type": "string"},
                },
                "required": ["env_a", "env_b", "data_id"],
            },
        },
        {
            "name": "nacos_list_services",
            "description": "List service names registered in the Nacos naming/discovery registry of one environment.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "env": env_schema,
                    "group": {"type": "string", "description": "Service group, default DEFAULT_GROUP"},
                    "page_no": {"type": "integer", "default": 1},
                    "page_size": {"type": "integer", "default": 100},
                },
                "required": ["env"],
            },
        },
        {
            "name": "nacos_list_instances",
            "description": (
                "List the online instances (IP, port, health) of one service. Use for "
                "'is service X up / why is it offline' questions."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "env": env_schema,
                    "service_name": {"type": "string", "description": "Service name as registered in Nacos"},
                    "group": {"type": "string", "description": "Service group, default DEFAULT_GROUP"},
                },
                "required": ["env", "service_name"],
            },
        },
    ]


def _json(obj):
    return json.dumps(obj, ensure_ascii=False, indent=2)


class ToolDispatcher:
    def __init__(self, client):
        self.client = client

    def dispatch(self, name, args):
        handler = getattr(self, "_tool_" + name.replace("nacos_", ""), None)
        if handler is None:
            raise NacosError("unknown tool: {}".format(name))
        return handler(args)

    def _tool_list_envs(self, args):
        rows = []
        for profile, c in sorted(self.client.envs.items()):
            rows.append(
                {
                    "env": profile,
                    "serverAddr": c["serverAddr"],
                    "namespace": c["namespace"] or "(public)",
                    "configGroup": c["configGroup"],
                    "discoveryGroup": c["discoveryGroup"],
                    "sharedConfigs": [s["dataId"] for s in c["sharedConfigs"]],
                    "source": c.get("_source", ""),
                }
            )
        return _json({"environments": rows})

    def _tool_get_config(self, args):
        text = self.client.get_config(args["env"], args["data_id"], args.get("group"))
        return mask_text(text)

    def _tool_get_app_config(self, args):
        env = args["env"]
        conn = self.client.conn(env)
        group = args.get("group")
        name = args["app"].strip()
        if re.search(r"\.(properties|ya?ml|json|xml|txt|conf)$", name, re.I):
            data_id = name
        else:
            data_id = "{}.{}".format(name, conn["fileExtension"])

        result = {}
        result[data_id] = mask_text(self.client.get_config(env, data_id, group))
        for shared in conn["sharedConfigs"]:
            sid, sgroup = shared["dataId"], shared.get("group") or group
            try:
                result[sid] = mask_text(self.client.get_config(env, sid, sgroup))
            except NacosError as e:
                result[sid] = "<shared config unavailable: {}>".format(e)
        return "\n\n".join("===== {} =====\n{}".format(k, v) for k, v in result.items())

    def _tool_list_configs(self, args):
        res = self.client.list_configs(
            args["env"],
            args.get("group"),
            args.get("data_id"),
            int(args.get("page_no", 1)),
            int(args.get("page_size", 50)),
            bool(args.get("include_content", False)),
        )
        if args.get("include_content"):
            for item in res["items"]:
                if item.get("content"):
                    item["content"] = mask_text(item["content"])
        return _json(res)

    def _tool_search_config(self, args):
        res = self.client.search_config(args["env"], args["keyword"], args.get("group"))
        patterns = mask_patterns()
        if patterns:
            for match in res["results"]:
                match["hits"] = [mask_text(h, patterns) for h in match["hits"]]
        return _json(res)

    def _tool_diff_config(self, args):
        env_a, env_b = args["env_a"], args["env_b"]
        data_id, group = args["data_id"], args.get("group")
        content_a = self.client.get_config(env_a, data_id, group)
        content_b = self.client.get_config(env_b, data_id, group)
        res = diff_configs(data_id, content_a, content_b, env_a, env_b)
        res["dataId"] = data_id
        return _json(res)

    def _tool_list_services(self, args):
        res = self.client.list_services(
            args["env"], args.get("group"), int(args.get("page_no", 1)), int(args.get("page_size", 100))
        )
        return _json(res)

    def _tool_list_instances(self, args):
        res = self.client.list_instances(args["env"], args["service_name"], args.get("group"))
        return _json(res)


# ---------------------------------------------------------------------------
# JSON-RPC over stdio
# ---------------------------------------------------------------------------

def make_result(req_id, result):
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def make_error(req_id, code, message):
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


class McpServer:
    def __init__(self, envs):
        self.tools = build_tools(list(envs))
        self.dispatcher = ToolDispatcher(NacosClient(envs))

    def handle_message(self, msg):
        method = msg.get("method")
        req_id = msg.get("id")

        if method == "initialize":
            client_pv = (msg.get("params") or {}).get("protocolVersion") or PROTOCOL_VERSION
            return make_result(
                req_id,
                {
                    "protocolVersion": client_pv,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                },
            )
        if method in ("notifications/initialized", "initialized", "notifications/cancelled"):
            return None
        if method == "ping":
            return make_result(req_id, {})
        if method == "tools/list":
            return make_result(req_id, {"tools": self.tools})
        if method == "tools/call":
            params = msg.get("params") or {}
            name = params.get("name")
            args = params.get("arguments") or {}
            try:
                text = self.dispatcher.dispatch(name, args)
                return make_result(req_id, {"content": [{"type": "text", "text": text}]})
            except NacosError as e:
                return make_result(
                    req_id,
                    {"content": [{"type": "text", "text": "Error: {}".format(e)}], "isError": True},
                )
            except Exception as e:  # noqa: BLE001
                log("tool error:", repr(e))
                return make_result(
                    req_id,
                    {"content": [{"type": "text", "text": "Internal error: {}".format(e)}], "isError": True},
                )
        if req_id is not None:
            return make_error(req_id, -32601, "Method not found: {}".format(method))
        return None

    def serve_stdio(self):
        stdout = sys.stdout
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError as e:
                log("bad json:", e)
                continue
            try:
                resp = self.handle_message(msg)
            except Exception as e:  # noqa: BLE001
                log("handler crash:", repr(e))
                resp = make_error(msg.get("id"), -32603, str(e))
            if resp is not None:
                stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
                stdout.flush()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def resolve_repo_root(arg_repo):
    candidates = []
    if arg_repo:
        candidates.append(arg_repo)
    if os.environ.get("SPRING_NACOS_MCP_REPO"):
        candidates.append(os.environ["SPRING_NACOS_MCP_REPO"])
    candidates.append(os.getcwd())
    candidates.append(os.path.dirname(os.path.abspath(__file__)))
    for cand in candidates:
        root = find_repo_root(cand)
        if root:
            return root
    return os.getcwd()


def run_check(repo_root, envs):
    """Doctor mode. Exit codes: 0 = all environments reachable,
    1 = no environments discovered, 2 = discovered but some unreachable."""
    print("repo root : {}".format(repo_root))
    if not envs:
        print("no environments discovered.")
        print("looked for application-*/bootstrap-* files under */src/main/resources.")
        print("you can define environments manually in .spring-nacos-mcp.yml — see README.")
        print("check: 0 environments discovered, 0 reachable")
        return 1
    client = NacosClient(envs)
    reachable = 0
    for profile, conn in sorted(envs.items()):
        line = "env '{}': addr={} namespace={} group={} (from {})".format(
            profile,
            conn["serverAddr"],
            conn["namespace"] or "(public)",
            conn["configGroup"],
            conn.get("_source", "?"),
        )
        try:
            client.list_configs(profile, page_size=1)
            print("  OK   " + line)
            reachable += 1
        except NacosError as e:
            print("  FAIL " + line)
            print("       {}".format(e))
    print("check: {} environments discovered, {} reachable".format(len(envs), reachable))
    return 0 if reachable == len(envs) else 2


def main(argv=None):
    parser = argparse.ArgumentParser(prog=SERVER_NAME, description=__doc__)
    parser.add_argument("--repo", help="path to the Spring repo (default: auto-detect from cwd)")
    parser.add_argument("--check", action="store_true", help="print discovered environments, test connectivity, and exit")
    parser.add_argument("--version", action="version", version="{} {}".format(SERVER_NAME, SERVER_VERSION))
    args = parser.parse_args(argv)

    try:
        sys.stdin.reconfigure(encoding="utf-8")
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass

    repo_root = resolve_repo_root(args.repo)
    envs = discover_environments(repo_root)

    if args.check:
        sys.exit(run_check(repo_root, envs))

    log("repo root: {}".format(repo_root))
    log("environments: {}".format(", ".join(sorted(envs)) or "(none discovered)"))
    if not envs:
        log("WARNING: no environments found — tools will fail; run with --check to debug")
    McpServer(envs).serve_stdio()


if __name__ == "__main__":
    main()

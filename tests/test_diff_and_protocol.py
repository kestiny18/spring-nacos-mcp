import json

from spring_nacos_mcp.server import (
    McpServer,
    NacosClient,
    diff_configs,
    mask_text,
    mask_value,
)


def test_diff_properties_key_level():
    a = "db.host=h1\ndb.port=3306\nonly.a=1\n"
    b = "db.host=h2\ndb.port=3306\nonly.b=2\n"
    res = diff_configs("app.properties", a, b, "dev", "test")
    assert res["format"] == "keys"
    assert res["identical"] is False
    assert res["changed"]["db.host"] == {"dev": "h1", "test": "h2"}
    assert res["onlyIn_dev"] == {"only.a": "1"}
    assert res["onlyIn_test"] == {"only.b": "2"}
    assert res["equalKeys"] == 1


def test_diff_yaml_key_level():
    a = "server:\n  port: 8080\nredis:\n  host: r1\n"
    b = "server:\n  port: 8081\nredis:\n  host: r1\n"
    res = diff_configs("app.yml", a, b, "dev", "test")
    assert res["changed"] == {"server.port": {"dev": "8080", "test": "8081"}}
    assert res["identical"] is False


def test_diff_identical():
    a = "k=v\n"
    res = diff_configs("x.properties", a, a, "dev", "test")
    assert res["identical"] is True
    assert res["changed"] == {}


def test_diff_unknown_format_falls_back_to_text():
    res = diff_configs("data.xml", "<a>1</a>", "<a>2</a>", "dev", "test")
    assert res["format"] == "text"
    assert res["identical"] is False
    assert "<a>1</a>" in res["unifiedDiff"]


def test_mask_text(monkeypatch):
    monkeypatch.setenv("SPRING_NACOS_MCP_MASK", "1")
    text = "db.password=secret123\ndb.host=localhost\n"
    masked = mask_text(text)
    assert "secret123" not in masked
    assert "db.password=***" in masked.replace(" ", "")
    assert "localhost" in masked


def test_mask_disabled_by_default(monkeypatch):
    monkeypatch.delenv("SPRING_NACOS_MCP_MASK", raising=False)
    assert mask_text("db.password=secret123") == "db.password=secret123"


def test_mask_value(monkeypatch):
    monkeypatch.setenv("SPRING_NACOS_MCP_MASK", "true")
    assert mask_value("redis.password", "x") == "***"
    assert mask_value("redis.host", "x") == "x"


FAKE_ENVS = {
    "dev": {
        "profile": "dev",
        "serverAddr": "dev:8848",
        "namespace": "ns-dev",
        "username": "nacos",
        "password": "",
        "configGroup": "DEFAULT_GROUP",
        "discoveryGroup": "DEFAULT_GROUP",
        "fileExtension": "properties",
        "appName": "demo",
        "sharedConfigs": [],
        "contextPath": "nacos",
        "_source": "svc",
    }
}


def test_initialize_and_tools_list():
    server = McpServer(dict(FAKE_ENVS))
    resp = server.handle_message(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}
    )
    assert resp["result"]["serverInfo"]["name"] == "spring-nacos-mcp"
    assert resp["result"]["protocolVersion"] == "2025-06-18"

    resp = server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    tools = {t["name"] for t in resp["result"]["tools"]}
    assert tools == {
        "nacos_list_envs",
        "nacos_get_config",
        "nacos_get_app_config",
        "nacos_list_configs",
        "nacos_search_config",
        "nacos_diff_config",
        "nacos_list_services",
        "nacos_list_instances",
    }
    get_config = next(t for t in resp["result"]["tools"] if t["name"] == "nacos_get_config")
    assert get_config["inputSchema"]["properties"]["env"]["enum"] == ["dev"]


def test_list_envs_tool():
    server = McpServer(dict(FAKE_ENVS))
    resp = server.handle_message(
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
         "params": {"name": "nacos_list_envs", "arguments": {}}}
    )
    payload = json.loads(resp["result"]["content"][0]["text"])
    assert payload["environments"][0]["env"] == "dev"
    assert payload["environments"][0]["serverAddr"] == "dev:8848"
    assert "password" not in json.dumps(payload)


def test_unknown_method_and_unknown_tool():
    server = McpServer(dict(FAKE_ENVS))
    resp = server.handle_message({"jsonrpc": "2.0", "id": 4, "method": "nope"})
    assert resp["error"]["code"] == -32601

    resp = server.handle_message(
        {"jsonrpc": "2.0", "id": 5, "method": "tools/call",
         "params": {"name": "nacos_bogus", "arguments": {}}}
    )
    assert resp["result"]["isError"] is True


def test_diff_tool_end_to_end(monkeypatch):
    server = McpServer(dict(FAKE_ENVS))

    def fake_get_config(self, env, data_id, group=None):
        return {"dev": "k=1\nsame=x\n", "test": "k=2\nsame=x\n"}[env]

    monkeypatch.setattr(NacosClient, "get_config", fake_get_config)
    server.dispatcher.client.envs["test"] = dict(FAKE_ENVS["dev"], profile="test")

    resp = server.handle_message(
        {"jsonrpc": "2.0", "id": 6, "method": "tools/call",
         "params": {"name": "nacos_diff_config",
                    "arguments": {"env_a": "dev", "env_b": "test", "data_id": "app.properties"}}}
    )
    payload = json.loads(resp["result"]["content"][0]["text"])
    assert payload["changed"]["k"] == {"dev": "1", "test": "2"}
    assert payload["identical"] is False


def test_base_url_schemes():
    client = NacosClient({})
    assert NacosClient._base_url({"serverAddr": "host:8848", "contextPath": "nacos"}) == "http://host:8848/nacos"
    assert (
        NacosClient._base_url({"serverAddr": "https://nacos.corp.com", "contextPath": "nacos"})
        == "https://nacos.corp.com/nacos"
    )
    assert (
        NacosClient._base_url({"serverAddr": "h1:8848,h2:8848", "contextPath": "nacos"})
        == "http://h1:8848/nacos"
    )
    assert client is not None


def test_run_check_exit_codes(monkeypatch, capsys):
    from spring_nacos_mcp.server import run_check

    assert run_check("/repo", {}) == 1

    def ok(self, env, **kw):
        return {"items": []}

    def fail(self, env, **kw):
        from spring_nacos_mcp.server import NacosError
        raise NacosError("unreachable")

    monkeypatch.setattr(NacosClient, "list_configs", ok)
    assert run_check("/repo", dict(FAKE_ENVS)) == 0

    monkeypatch.setattr(NacosClient, "list_configs", fail)
    assert run_check("/repo", dict(FAKE_ENVS)) == 2
    out = capsys.readouterr().out
    assert "1 environments discovered, 0 reachable" in out

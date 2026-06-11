import os

from spring_nacos_mcp.server import discover_environments, find_repo_root


def make_repo(tmp_path):
    (tmp_path / "pom.xml").write_text("<project/>", encoding="utf-8")
    return tmp_path


def write_config(repo, module, filename, content):
    d = repo / module / "src" / "main" / "resources"
    d.mkdir(parents=True, exist_ok=True)
    (d / filename).write_text(content, encoding="utf-8")


def test_find_repo_root(tmp_path):
    repo = make_repo(tmp_path)
    nested = repo / "a" / "b"
    nested.mkdir(parents=True)
    assert find_repo_root(str(nested)) == str(repo)


def test_discover_profile_files_yml(tmp_path):
    repo = make_repo(tmp_path)
    write_config(
        repo,
        "order-service",
        "application-dev.yml",
        "spring:\n"
        "  cloud:\n"
        "    nacos:\n"
        "      server-addr: dev-nacos:8848\n"
        "      config:\n"
        "        namespace: ns-dev\n"
        "        group: MY_GROUP\n",
    )
    write_config(
        repo,
        "order-service",
        "application-test.properties",
        "spring.cloud.nacos.server-addr=test-nacos:8848\n"
        "spring.cloud.nacos.config.namespace=ns-test\n",
    )
    envs = discover_environments(str(repo))
    assert set(envs) == {"dev", "test"}
    assert envs["dev"]["serverAddr"] == "dev-nacos:8848"
    assert envs["dev"]["namespace"] == "ns-dev"
    assert envs["dev"]["configGroup"] == "MY_GROUP"
    assert envs["test"]["serverAddr"] == "test-nacos:8848"
    assert envs["test"]["configGroup"] == "DEFAULT_GROUP"


def test_bootstrap_priority_over_application(tmp_path):
    repo = make_repo(tmp_path)
    write_config(
        repo,
        "svc",
        "application-dev.yml",
        "spring:\n  cloud:\n    nacos:\n      server-addr: app-addr:8848\n",
    )
    write_config(
        repo,
        "svc",
        "bootstrap-dev.yml",
        "spring:\n  cloud:\n    nacos:\n      server-addr: bootstrap-addr:8848\n",
    )
    envs = discover_environments(str(repo))
    assert envs["dev"]["serverAddr"] == "bootstrap-addr:8848"


def test_base_bootstrap_fills_missing_fields(tmp_path):
    repo = make_repo(tmp_path)
    write_config(
        repo,
        "svc",
        "bootstrap.yml",
        "spring:\n"
        "  application:\n"
        "    name: order-service\n"
        "  cloud:\n"
        "    nacos:\n"
        "      server-addr: shared-addr:8848\n"
        "      username: admin\n",
    )
    write_config(
        repo,
        "svc",
        "application-dev.yml",
        "spring:\n  cloud:\n    nacos:\n      config:\n        namespace: ns-dev\n",
    )
    envs = discover_environments(str(repo))
    assert envs["dev"]["serverAddr"] == "shared-addr:8848"
    assert envs["dev"]["namespace"] == "ns-dev"
    assert envs["dev"]["username"] == "admin"
    assert envs["dev"]["appName"] == "order-service"


def test_multi_document_on_profile(tmp_path):
    repo = make_repo(tmp_path)
    write_config(
        repo,
        "svc",
        "application.yml",
        "spring:\n"
        "  cloud:\n"
        "    nacos:\n"
        "      server-addr: base:8848\n"
        "---\n"
        "spring:\n"
        "  config:\n"
        "    activate:\n"
        "      on-profile: prod\n"
        "  cloud:\n"
        "    nacos:\n"
        "      server-addr: prod:8848\n"
        "      config:\n"
        "        namespace: ns-prod\n",
    )
    envs = discover_environments(str(repo))
    assert "prod" in envs
    assert envs["prod"]["serverAddr"] == "prod:8848"
    assert envs["prod"]["namespace"] == "ns-prod"


def test_shared_configs_parsed(tmp_path):
    repo = make_repo(tmp_path)
    write_config(
        repo,
        "svc",
        "bootstrap-dev.yml",
        "spring:\n"
        "  cloud:\n"
        "    nacos:\n"
        "      server-addr: dev:8848\n"
        "      config:\n"
        "        file-extension: yml\n"
        "        shared-configs:\n"
        "          - data-id: common.properties\n"
        "            group: COMMON\n"
        "          - redis.yml\n",
    )
    envs = discover_environments(str(repo))
    conn = envs["dev"]
    assert conn["fileExtension"] == "yml"
    assert conn["sharedConfigs"][0] == {"dataId": "common.properties", "group": "COMMON"}
    assert conn["sharedConfigs"][1] == {"dataId": "redis.yml", "group": None}


def test_group_from_config_import(tmp_path):
    repo = make_repo(tmp_path)
    write_config(
        repo,
        "svc",
        "application-dev.yml",
        "spring:\n"
        "  config:\n"
        "    import:\n"
        "      - optional:nacos:svc.properties?group=BIZ_GROUP\n"
        "  cloud:\n"
        "    nacos:\n"
        "      server-addr: dev:8848\n",
    )
    envs = discover_environments(str(repo))
    assert envs["dev"]["configGroup"] == "BIZ_GROUP"


def test_unresolved_placeholder_env_skipped(tmp_path):
    repo = make_repo(tmp_path)
    write_config(
        repo,
        "svc",
        "application-stage.yml",
        "spring:\n  cloud:\n    nacos:\n      server-addr: ${STAGE_NACOS_ADDR}\n",
    )
    envs = discover_environments(str(repo))
    assert "stage" not in envs


def test_placeholder_resolved_from_env_var(tmp_path, monkeypatch):
    monkeypatch.setenv("STAGE_NACOS_ADDR", "stage:8848")
    repo = make_repo(tmp_path)
    write_config(
        repo,
        "svc",
        "application-stage.yml",
        "spring:\n  cloud:\n    nacos:\n      server-addr: ${STAGE_NACOS_ADDR}\n",
    )
    envs = discover_environments(str(repo))
    assert envs["stage"]["serverAddr"] == "stage:8848"


def test_env_var_overrides(tmp_path, monkeypatch):
    monkeypatch.setenv("NACOS_DEV_PASSWORD", "supersecret")
    repo = make_repo(tmp_path)
    write_config(
        repo,
        "svc",
        "application-dev.yml",
        "spring:\n  cloud:\n    nacos:\n      server-addr: dev:8848\n",
    )
    envs = discover_environments(str(repo))
    assert envs["dev"]["password"] == "supersecret"


def test_override_file_defines_env(tmp_path):
    repo = make_repo(tmp_path)
    (repo / ".spring-nacos-mcp.yml").write_text(
        "envs:\n"
        "  staging:\n"
        "    server-addr: staging:8848\n"
        "    namespace: ns-staging\n"
        "    username: ops\n",
        encoding="utf-8",
    )
    envs = discover_environments(str(repo))
    assert envs["staging"]["serverAddr"] == "staging:8848"
    assert envs["staging"]["namespace"] == "ns-staging"
    assert envs["staging"]["username"] == "ops"


def test_public_namespace_normalized(tmp_path):
    repo = make_repo(tmp_path)
    write_config(
        repo,
        "svc",
        "application-dev.yml",
        "spring:\n"
        "  cloud:\n"
        "    nacos:\n"
        "      server-addr: dev:8848\n"
        "      config:\n"
        "        namespace: public\n",
    )
    envs = discover_environments(str(repo))
    assert envs["dev"]["namespace"] == ""


def test_nested_multi_module_layout(tmp_path):
    repo = make_repo(tmp_path)
    write_config(
        repo,
        os.path.join("platform", "deep-service"),
        "application-dev.yml",
        "spring:\n  cloud:\n    nacos:\n      server-addr: deep:8848\n",
    )
    envs = discover_environments(str(repo))
    assert envs["dev"]["serverAddr"] == "deep:8848"

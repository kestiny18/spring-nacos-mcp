from spring_nacos_mcp.server import (
    parse_properties,
    parse_yaml_doc,
    resolve_placeholders,
    split_yaml_documents,
)


def test_yaml_nested_maps():
    data = parse_yaml_doc(
        "spring:\n"
        "  cloud:\n"
        "    nacos:\n"
        "      server-addr: 10.0.0.1:8848\n"
        "      config:\n"
        "        namespace: ns-dev\n"
    )
    assert data["spring"]["cloud"]["nacos"]["server-addr"] == "10.0.0.1:8848"
    assert data["spring"]["cloud"]["nacos"]["config"]["namespace"] == "ns-dev"


def test_yaml_quotes_and_inline_comments():
    data = parse_yaml_doc(
        'password: "p@ss#word"\n'
        "port: 8848  # the default port\n"
        "name: 'single'\n"
    )
    assert data["password"] == "p@ss#word"
    assert data["port"] == "8848"
    assert data["name"] == "single"


def test_yaml_list_of_scalars():
    data = parse_yaml_doc(
        "spring:\n"
        "  config:\n"
        "    import:\n"
        "      - optional:nacos:app.properties?group=MY_GROUP\n"
        "      - nacos:common.yml\n"
    )
    imports = data["spring"]["config"]["import"]
    assert imports == [
        "optional:nacos:app.properties?group=MY_GROUP",
        "nacos:common.yml",
    ]


def test_yaml_list_of_maps_indented():
    data = parse_yaml_doc(
        "spring:\n"
        "  cloud:\n"
        "    nacos:\n"
        "      config:\n"
        "        shared-configs:\n"
        "          - data-id: common.properties\n"
        "            group: COMMON_GROUP\n"
        "          - data-id: redis.yml\n"
    )
    shared = data["spring"]["cloud"]["nacos"]["config"]["shared-configs"]
    assert shared[0] == {"data-id": "common.properties", "group": "COMMON_GROUP"}
    assert shared[1] == {"data-id": "redis.yml"}


def test_yaml_list_flush_left_with_parent_key():
    data = parse_yaml_doc(
        "shared-configs:\n"
        "- data-id: a.properties\n"
        "  group: G1\n"
        "- b.yml\n"
        "other: x\n"
    )
    assert data["shared-configs"][0] == {"data-id": "a.properties", "group": "G1"}
    assert data["shared-configs"][1] == "b.yml"
    assert data["other"] == "x"


def test_yaml_multi_document_split():
    docs = split_yaml_documents(
        "spring:\n"
        "  profiles: base\n"
        "---\n"
        "spring:\n"
        "  config:\n"
        "    activate:\n"
        "      on-profile: dev\n"
    )
    assert len(docs) == 2
    d2 = parse_yaml_doc(docs[1])
    assert d2["spring"]["config"]["activate"]["on-profile"] == "dev"


def test_properties_basic():
    flat = parse_properties(
        "# comment\n"
        "spring.cloud.nacos.server-addr=10.0.0.2:8848\n"
        "spring.cloud.nacos.config.namespace: ns-test\n"
        "empty.skip\n"
    )
    assert flat["spring.cloud.nacos.server-addr"] == "10.0.0.2:8848"
    assert flat["spring.cloud.nacos.config.namespace"] == "ns-test"
    assert "empty.skip" not in flat


def test_properties_line_continuation():
    flat = parse_properties("key=part1,\\\npart2\n")
    assert flat["key"] == "part1,part2"


def test_placeholder_resolution(monkeypatch):
    monkeypatch.setenv("NACOS_ADDR", "1.2.3.4:8848")
    assert resolve_placeholders("${NACOS_ADDR}") == "1.2.3.4:8848"
    assert resolve_placeholders("${nacos.addr}") == "1.2.3.4:8848"  # upper-snake fallback
    assert resolve_placeholders("${missing:fallback}") == "fallback"
    unresolved = set()
    assert resolve_placeholders("${gone}", unresolved) == "${gone}"
    assert unresolved == {"gone"}

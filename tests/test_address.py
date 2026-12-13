import pytest

from tfstate_rescue.address import instance_address, parse, resource_type


@pytest.mark.parametrize(
    ("addr", "module", "rtype", "name", "key"),
    [
        ("aws_vpc.main", "", "aws_vpc", "main", None),
        ("module.vpc.aws_subnet.private[0]", "module.vpc", "aws_subnet", "private", 0),
        (
            'module.a["x.y"].module.b.azurerm_x.this["k.z"]',
            'module.a["x.y"].module.b',
            "azurerm_x",
            "this",
            "k.z",
        ),
        (
            'module.aks.azurerm_kubernetes_cluster_node_pool.this["user1"]',
            "module.aks",
            "azurerm_kubernetes_cluster_node_pool",
            "this",
            "user1",
        ),
        ('x_y.z["a]b"]', "", "x_y", "z", "a]b"),
    ],
)
def test_parse(addr, module, rtype, name, key):
    a = parse(addr)
    assert (a.module, a.type, a.name, a.index, a.mode) == (module, rtype, name, key, "managed")
    assert instance_address(a.module, a.mode, a.type, a.name, a.index) == addr


def test_data_source():
    a = parse("module.m.data.azurerm_client_config.current")
    assert a.is_data
    assert a.type == "azurerm_client_config"


@pytest.mark.parametrize("bad", ["", "module.x", "justone", "a.b.c"])
def test_rejects_non_resource(bad):
    with pytest.raises(ValueError, match="not a resource address"):
        parse(bad)


def test_resource_type_is_forgiving():
    assert resource_type("nonsense") == ""
    assert resource_type("module.m.aws_s3_bucket.logs") == "aws_s3_bucket"

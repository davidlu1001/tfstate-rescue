from tfstate_rescue.logparse import parse_log, read_baseline, read_tsv, write_baseline

from .conftest import FIXTURES

SUB = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-demo"


def test_azure_devops_log_with_ansi_crlf_timestamps():
    p = parse_log((FIXTURES / "azure-ado.log").read_text())
    assert p.resources["module.rg.azurerm_resource_group.this"] == SUB
    assert 'module.aks.azurerm_kubernetes_cluster_node_pool.this["user1"]' in p.resources
    assert not any(a.startswith("data.") for a in p.resources)
    assert p.data_sources == 1
    assert p.baseline == {
        ("update", "module.st.azurerm_storage_account.this"),
        ("create", "module.caf.azurecaf_name.st"),
    }


def test_github_actions_log():
    p = parse_log((FIXTURES / "aws-gha.log").read_text())
    assert p.resources["module.vpc.aws_route_table_association.private[0]"] == "rtbassoc-0abc"
    assert ("update", "aws_db_instance.main") in p.baseline


def test_plan_line_variants():
    text = "\n".join(
        [
            "  # aws_instance.web is tainted, so must be replaced",
            "  # aws_instance.old (deposed object 1a2b3c) will be destroyed",
            '  # module.m.aws_x.y["a b"] will be updated in-place',
            "  # aws_s3_bucket.gone will no longer be managed by Terraform",
        ]
    )
    assert parse_log(text).baseline == {
        ("replace", "aws_instance.web"),
        ("delete", "aws_instance.old"),
        ("update", 'module.m.aws_x.y["a b"]'),
        ("forget", "aws_s3_bucket.gone"),
    }


def test_conflicting_ids_are_reported():
    text = "a_b.c: Refreshing state... [id=1]\na_b.c: Refreshing state... [id=2]\n"
    assert parse_log(text).conflicts == {"a_b.c": {"1", "2"}}


def test_round_trips():
    base = {("update", "x_y.z"), ("create", 'm_n.o["k"]')}
    assert read_baseline(write_baseline(base)) == base
    assert read_tsv("# c\na.b\t1\n\nc.d\tTODO\t# hint\ne.f\n") == [
        ("a.b", "1"),
        ("c.d", "TODO"),
        ("e.f", ""),
    ]

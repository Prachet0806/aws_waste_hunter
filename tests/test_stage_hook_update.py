import io
import zipfile

from scripts.stage_hook_update import HOOK, ROLE, bundle, hook_only, packages, unexpected, updates_code


def change(name, action="Modify", replacement="False", target=None):
    return {"ResourceChange": {"LogicalResourceId": name, "Action": action, "Replacement": replacement,
                               "Details": [{"Target": {"Attribute": "Properties", "Name": target}}] if target else []}}


def test_only_the_hook_and_its_role_differ():
    deployed = {"Resources": {HOOK: {"Properties": {"CodeUri": "s3://b/old", "Timeout": 300}}, ROLE: {"old": 1},
                              "SummarizeFunction": {"Properties": {"CodeUri": "s3://b/old"}}}}
    new = {"Resources": {HOOK: {}, ROLE: {"new": 1}, "SummarizeFunction": {"changed": True}}}
    out = hook_only(deployed, new, "s3://b/new")["Resources"]
    assert out[HOOK]["Properties"] == {"CodeUri": "s3://b/new", "Timeout": 300}
    assert out[ROLE] == {"new": 1}
    assert out["SummarizeFunction"] == deployed["Resources"]["SummarizeFunction"]
    assert deployed["Resources"][ROLE] == {"old": 1}


def test_anything_beyond_an_in_place_hook_change_is_refused():
    assert unexpected([change(HOOK), change(ROLE)]) == []
    assert unexpected([change(HOOK), change("SummarizeFunctionAliaslive")]) == ["SummarizeFunctionAliaslive"]
    assert unexpected([change(HOOK, replacement="True")]) == [HOOK]
    assert unexpected([change(ROLE, action="Remove")]) == [ROLE]


def test_a_change_set_that_leaves_the_old_hook_code_is_not_enough():
    role = change(ROLE, target="Policies")
    assert updates_code([change(HOOK, target="Code")])
    assert updates_code([change(HOOK, target="Code"), role])
    assert not updates_code([role])
    # CloudFormation can also list the hook only because it refers to the changed role.
    assert not updates_code([change(HOOK, target="Role"), role])
    assert not updates_code([])


def test_rollback_packages_cover_functions_and_the_workflow():
    template = {"Resources": {
        "A": {"Properties": {"CodeUri": "s3://b/prefix/a"}},
        "W": {"Properties": {"DefinitionUri": {"Bucket": "b", "Key": "w", "Version": "1"}}},
        "T": {"Type": "AWS::SNS::Topic"}}}
    assert packages(template) == [("b", "prefix/a"), ("b", "w")]


def test_bundle_keeps_relative_paths_and_readable_files(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg/a.py").write_text("x = 1")
    with zipfile.ZipFile(io.BytesIO(bundle(tmp_path))) as archive:
        assert archive.namelist() == ["pkg/a.py"]
        assert archive.infolist()[0].external_attr >> 16 == 0o755

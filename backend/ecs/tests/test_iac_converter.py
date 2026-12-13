"""IaC format conversion (CloudFormation -> Terraform / CDK): scaffolding,
validation, fallback and the background job. The model is replaced by a fake."""
from __future__ import annotations

import json
import os
import re
import sys
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
for _path in (_HERE, os.path.abspath(os.path.join(_HERE, "..", "src"))):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from tools import iac_converter as ic  # noqa: E402

TEMPLATE = """\
AWSTemplateFormatVersion: '2010-09-09'
Parameters:
  ProjectName:
    Type: String
    Default: aicc-poc
    Description: Name prefix
  ApiStage:
    Type: String
    Default: prod
    AllowedValues: [dev, prod]
  Secret:
    Type: String
    NoEcho: true
Conditions:
  IsProd: !Equals [!Ref ApiStage, prod]
Resources:
  OrdersTable:
    Type: AWS::DynamoDB::Table
    Properties:
      TableName: !Sub '${ProjectName}-orders'
      BillingMode: PAY_PER_REQUEST
      AttributeDefinitions:
        - {AttributeName: id, AttributeType: S}
      KeySchema:
        - {AttributeName: id, KeyType: HASH}
  FnRole:
    Type: AWS::IAM::Role
    Properties:
      AssumeRolePolicyDocument: {Version: '2012-10-17', Statement: []}
  OrdersFn:
    Type: AWS::Lambda::Function
    DependsOn: FnRole
    Properties:
      Handler: index.handler
      Runtime: python3.12
      Role: !GetAtt FnRole.Arn
      Environment:
        Variables:
          TABLE: !Ref OrdersTable
      Code:
        ZipFile: |
          def handler(e, c): return {}
  Assistant:
    Type: AWS::Wisdom::Assistant
    Properties: {Name: x, Type: AGENT}
Outputs:
  TableName:
    Value: !Ref OrdersTable
"""


def _fake_llm(system: str, user: str, max_tokens: int = 0) -> str:
    """Emit a stub for every resource named in the request."""
    if system == ic._TF_SYSTEM:
        ids = list(json.loads(user.split("RESOURCES (JSON, intrinsic functions in long form):\n", 1)[1]))
        fname = re.search(r"Put the HCL in `([^`]+)`", user).group(1)
        body = []
        for lid in ids:
            m = re.search(rf"^{lid} \| \S+ \| (\S+)\.(\S+)$", user, re.MULTILINE)
            body.append(f'resource "{m.group(1)}" "{m.group(2)}" {{\n  name = "${{var.project_name}}-x"\n}}\n')
        return f"=== FILE: {fname} ===\n" + "\n".join(body)
    if system == ic._TF_COMMON_SYSTEM:
        return ("=== FILE: locals.tf ===\nlocals {\n  cond_is_prod = var.api_stage == \"prod\"\n}\n"
                "=== FILE: data.tf ===\ndata \"aws_region\" \"current\" {}\n"
                "data \"aws_caller_identity\" \"current\" {}\n"
                "=== FILE: outputs.tf ===\noutput \"table_name\" {\n  value = aws_dynamodb_table.orders_table.id\n}\n")
    if system == ic._CDK_SYSTEM:
        ids = list(json.loads(user.split("RESOURCES (JSON, intrinsic functions in long form):\n", 1)[1]))
        path = re.search(r"Write `([^`]+)` exporting `([^`]+)`", user)
        lines = [
            "import { Construct } from 'constructs';",
            "import { Registry, Params } from './registry';",
            f"export function {path.group(2)}(scope: Construct, reg: Registry, params: Params): void {{",
        ]
        lines += [f"  reg['{lid}'] = {{ id: `${{String(scope)}}-{lid}` }};" for lid in ids]
        lines.append("}")
        return f"=== FILE: {path.group(1)} ===\n" + "\n".join(lines)
    if system == ic._CDK_OUTPUTS_SYSTEM:
        return ("=== FILE: lib/outputs.ts ===\nimport { Construct } from 'constructs';\n"
                "import { Registry, Params } from './registry';\n"
                "export function addOutputs(scope: Construct, reg: Registry, params: Params): void {}\n")
    raise AssertionError("unexpected system prompt")


def test_normalize_format():
    assert ic.normalize_iac_format("TF") == "terraform"
    assert ic.normalize_iac_format("cdk") == "cdk"
    assert ic.normalize_iac_format(None) == "cloudformation"
    assert ic.normalize_iac_format("pulumi") == "cloudformation"


def test_parse_template_understands_short_tags():
    t = ic.parse_template(TEMPLATE)
    assert t["Resources"]["OrdersFn"]["Properties"]["Role"] == {"Fn::GetAtt": ["FnRole", "Arn"]}
    assert t["Resources"]["OrdersFn"]["Properties"]["Environment"]["Variables"]["TABLE"] == {"Ref": "OrdersTable"}


def test_type_mapping_prefers_aws_then_awscc():
    assert ic.tf_type_for("AWS::DynamoDB::Table") == "aws_dynamodb_table"
    assert ic.tf_type_for("AWS::Wisdom::Assistant") == "awscc_wisdom_assistant"
    assert ic.tf_type_for("AWS::BedrockAgentCore::Gateway") == "awscc_bedrockagentcore_gateway"
    assert ic.tf_type_for("AWS::IAM::OIDCProvider") == "awscc_iam_oidc_provider"
    assert ic.snake("OrdersTable") == "orders_table"
    assert ic.snake("MCPServerRole") == "mcp_server_role"


def test_group_order_puts_dependencies_first():
    t = ic.parse_template(TEMPLATE)
    order = ic.order_groups(t, ic._resource_index(t))
    flat = [g for comp in order for g in comp]
    # the Lambda needs the role and the table first
    assert flat.index("iam") < flat.index("lambda")
    assert flat.index("dynamodb") < flat.index("lambda")


def test_cycle_between_groups_is_merged():
    t = ic.parse_template(
        "Resources:\n"
        "  Role: {Type: AWS::IAM::Role, Properties: {X: !GetAtt Fn.Arn}}\n"
        "  Fn: {Type: AWS::Lambda::Function, Properties: {Role: !GetAtt Role.Arn}}\n")
    order = ic.order_groups(t, ic._resource_index(t))
    assert any(set(comp) == {"iam", "lambda"} for comp in order)


def test_parse_file_blocks_strips_fences_and_rejects_traversal():
    out = ic.parse_file_blocks("=== FILE: a.tf ===\n```hcl\nx = 1\n```\n=== FILE: ../evil ===\nno\n=== FILE: /abs ===\nno\n")
    assert out == {"a.tf": "x = 1\n"}


def test_balanced_handles_interpolation_and_ts_templates():
    assert ic._balanced('x = "${var.a == "q" ? "y" : "z"}"\n')
    assert not ic._balanced('x = {\n')
    assert ic._balanced("const a = `${b('}')} {`;\n", "ts")
    assert not ic._balanced("function f() {\n", "ts")


def test_terraform_conversion_generated():
    r = ic.convert_template(TEMPLATE, "terraform", "demo", llm=_fake_llm, workers=2)
    assert r["mode"] == "generated", r["warnings"]
    f = r["files"]
    assert {"versions.tf", "providers.tf", "variables.tf", "locals.tf", "data.tf", "outputs.tf",
            "README.md", "terraform.tfvars.example"} <= set(f)
    assert 'source  = "hashicorp/awscc"' in f["versions.tf"]
    assert 'provider "awscc"' in f["providers.tf"]
    assert 'variable "api_stage"' in f["variables.tf"] and "validation" in f["variables.tf"]
    assert 'sensitive   = true' in f["variables.tf"]
    assert 'variable "aws_region"' in f["variables.tf"]
    hcl = "\n".join(v for k, v in f.items() if k.endswith(".tf"))
    for rtype, label in [("aws_dynamodb_table", "orders_table"), ("aws_iam_role", "fn_role"),
                         ("aws_lambda_function", "orders_fn"), ("awscc_wisdom_assistant", "assistant")]:
        assert f'resource "{rtype}" "{label}"' in hcl
    assert not ic.validate_terraform(f, ic._resource_index(ic.parse_template(TEMPLATE)))


def test_terraform_falls_back_when_model_omits_resources():
    def lazy(system, user, max_tokens=0):
        out = _fake_llm(system, user, max_tokens)
        if system == ic._TF_SYSTEM:
            return re.sub(r'resource "awscc_wisdom_assistant".*?\n}\n', "", out, flags=re.DOTALL)
        return out

    r = ic.convert_template(TEMPLATE, "terraform", "demo", llm=lazy, workers=1)
    assert r["mode"] == "fallback"
    assert 'resource "aws_cloudformation_stack" "this"' in r["files"]["main.tf"]
    assert "path.module" in r["files"]["main.tf"]
    assert r["files"]["infrastructure.yaml"] == TEMPLATE
    assert any("Assistant" in w for w in r["warnings"])


def test_terraform_falls_back_when_model_errors():
    def boom(*_a, **_k):
        raise RuntimeError("throttled")

    r = ic.convert_template(TEMPLATE, "terraform", "demo", llm=boom)
    assert r["mode"] == "fallback"
    assert "main.tf" in r["files"]


def test_cdk_conversion_generated():
    r = ic.convert_template(TEMPLATE, "cdk", "demo", llm=_fake_llm, workers=2)
    assert r["mode"] == "generated", r["warnings"]
    f = r["files"]
    assert {"package.json", "tsconfig.json", "cdk.json", "bin/app.ts", "lib/stack.ts",
            "lib/registry.ts", "lib/outputs.ts"} <= set(f)
    stack = f["lib/stack.ts"]
    assert "new cdk.CfnParameter(this, \"ApiStage\"" in stack
    assert stack.index("addIam(") < stack.index("addLambda(")
    assert "class DemoStack extends cdk.Stack" in stack
    for lid in ("OrdersTable", "FnRole", "OrdersFn", "Assistant"):
        assert f"reg['{lid}']" in "".join(v for k, v in f.items() if k.startswith("lib/"))


def test_cdk_falls_back_to_cfn_include():
    r = ic.convert_template(TEMPLATE, "cdk", "demo", llm=lambda *a, **k: "no files here")
    assert r["mode"] == "fallback"
    assert "CfnInclude" in r["files"]["lib/stack.ts"]
    assert r["files"]["infrastructure.yaml"] == TEMPLATE
    assert "lib/registry.ts" not in r["files"]


def test_cloudformation_is_a_noop():
    r = ic.convert_template(TEMPLATE, "cloudformation")
    assert r["files"] == {}


def test_large_groups_are_split_into_batches():
    items = [(f"R{i}", {"Type": "AWS::SSM::Parameter", "Properties": {"Value": "x" * 50}}) for i in range(40)]
    parts = ic._batches(items)
    assert len(parts) >= 3 and sum(len(p) for p in parts) == 40


def test_background_job_reports_status(monkeypatch):
    monkeypatch.setattr(ic, "_cache_get", lambda *a, **k: None)
    monkeypatch.setattr(ic, "_cache_put", lambda *a, **k: None)
    sid = "sess-iac-1"
    assert ic.get_conversion(sid, "terraform", TEMPLATE)["status"] == "none"
    assert ic.start_conversion(sid, "terraform", "demo", llm=_fake_llm, template_text=TEMPLATE)["status"] == "running"
    for _ in range(100):
        st = ic.get_conversion(sid, "terraform", TEMPLATE)
        if st["status"] == "ready":
            break
        time.sleep(0.05)
    assert st["status"] == "ready" and st["mode"] == "generated"
    assert "versions.tf" in st["files"]
    monkeypatch.setattr(ic, "find_infrastructure_template", lambda s: TEMPLATE)
    result, err = ic.cached_files_for_download(sid, "terraform")
    assert err is None and result["files"]
    result, err = ic.cached_files_for_download(sid, "cdk")
    assert result is None and "not ready" in err


def _package_with_iac(monkeypatch, fmt, iac_result):
    import io
    import zipfile
    import tools.asset_packager as packager

    sid = "session-iac"
    contents = {
        f"assets/{sid}/infrastructure/infrastructure.yaml": TEMPLATE,
        f"assets/{sid}/lambda/get_order/index.py": "def handler(event, context): return {}\n",
    }
    captured = {}

    class _S3:
        def upload_fileobj(self, fileobj, *_a, **_k):
            captured["zip"] = fileobj.read()

        def generate_presigned_url(self, *_a, **_k):
            return "https://example.test/x.zip"

    monkeypatch.setattr(packager, "_is_acxd_target", lambda _s: False)
    monkeypatch.setattr(packager, "get_bucket_name", lambda: "b")
    monkeypatch.setattr(packager, "get_s3_client", lambda: _S3())
    monkeypatch.setattr(packager, "list_session_assets", lambda *_a, **_k: list(contents))
    monkeypatch.setattr(packager, "get_asset_from_s3", lambda key, **_k: contents.get(key))
    result = packager.package_assets_impl(sid, "demo", iac_format=fmt, iac_result=iac_result)
    names, readme = set(), ""
    if "zip" in captured:
        with zipfile.ZipFile(io.BytesIO(captured["zip"])) as zf:
            names = set(zf.namelist())
            readme = zf.read("demo/README.md").decode()
    return result, names, readme


def test_zip_contains_terraform_next_to_cloudformation(monkeypatch):
    conv = ic.convert_template(TEMPLATE, "terraform", "demo", llm=_fake_llm, workers=1)
    result, names, readme = _package_with_iac(monkeypatch, "terraform", conv)
    assert result["success"]
    assert "demo/cloudformation/infrastructure.yaml" in names
    assert "demo/terraform/versions.tf" in names and "demo/terraform/README.md" in names
    assert "demo/deploy.sh" in names
    assert "Infrastructure as code: Terraform" in readme


def test_zip_contains_cdk_and_default_has_neither(monkeypatch):
    conv = ic.convert_template(TEMPLATE, "cdk", "demo", llm=_fake_llm, workers=1)
    _, names, readme = _package_with_iac(monkeypatch, "cdk", conv)
    assert "demo/cdk/lib/stack.ts" in names and "demo/cdk/package.json" in names
    assert "AWS CDK" in readme
    _, names, readme = _package_with_iac(monkeypatch, "cloudformation", None)
    assert not any(n.startswith(("demo/terraform/", "demo/cdk/")) for n in names)
    assert "Infrastructure as code" not in readme

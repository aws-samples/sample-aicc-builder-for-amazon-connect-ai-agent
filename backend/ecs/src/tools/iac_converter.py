"""
Infrastructure-as-Code format conversion (CloudFormation -> Terraform / CDK).

The infrastructure generator produces ONE validated CloudFormation template
(cfn-lint, IAM cross-check, merge normalisation...). That template stays the
single source of truth. When the user picks Terraform or CDK, this module
derives the chosen project from it:

* Deterministic parts (no model involved): project scaffolding, providers,
  variables from ``Parameters``, the CDK stack wiring, resource-to-file
  grouping, resource ordering, validation.
* Model-assisted parts: translating each group of resources into HCL or CDK
  TypeScript. Terraform prefers the native ``aws`` provider and falls back to
  the ``awscc`` (Cloud Control) provider for any resource type that has no
  native resource. CDK prefers L2 constructs and falls back to L1 ``Cfn*``.
* Static validation of the result (every CloudFormation resource must be
  present, no leftover intrinsic functions, balanced braces). When the model
  output fails validation, a *deployable* fallback is emitted instead of
  incomplete code: Terraform wraps the template in ``aws_cloudformation_stack``,
  CDK uses ``CfnInclude``. The result says which mode was produced.

The conversion is slow (several model calls), so callers run it as a
background job (:func:`start_conversion`) and poll :func:`get_conversion`.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Optional

import yaml

logger = logging.getLogger(__name__)

IAC_CLOUDFORMATION = "cloudformation"
IAC_TERRAFORM = "terraform"
IAC_CDK = "cdk"
IAC_FORMATS = (IAC_CLOUDFORMATION, IAC_TERRAFORM, IAC_CDK)

# Bump when prompts / scaffolding change so cached conversions are not reused.
CONVERTER_VERSION = "1"

LlmFn = Callable[[str, str, int], str]


def normalize_iac_format(value: Any) -> str:
    """Return a supported format id; anything unknown means CloudFormation."""
    text = str(value or "").strip().lower()
    aliases = {
        "cfn": IAC_CLOUDFORMATION, "cloudformation": IAC_CLOUDFORMATION,
        "tf": IAC_TERRAFORM, "terraform": IAC_TERRAFORM, "hcl": IAC_TERRAFORM,
        "cdk": IAC_CDK, "aws-cdk": IAC_CDK, "cdk-ts": IAC_CDK, "cdk_typescript": IAC_CDK,
    }
    return aliases.get(text, IAC_CLOUDFORMATION)


# ---------------------------------------------------------------------------
# CloudFormation parsing
# ---------------------------------------------------------------------------

class _CfnLoader(yaml.SafeLoader):
    """SafeLoader that understands the short-form intrinsic tags (!Ref, !Sub...)."""


def _register_cfn_tags() -> None:
    def _scalar_or_seq(loader: yaml.SafeLoader, node: yaml.Node):
        if isinstance(node, yaml.ScalarNode):
            return loader.construct_scalar(node)
        if isinstance(node, yaml.SequenceNode):
            return loader.construct_sequence(node, deep=True)
        return loader.construct_mapping(node, deep=True)

    def make(name: str):
        def ctor(loader: yaml.SafeLoader, node: yaml.Node):
            value = _scalar_or_seq(loader, node)
            if name == "GetAtt" and isinstance(value, str):
                value = value.split(".", 1)
            key = name if name in ("Ref", "Condition") else f"Fn::{name}"
            return {key: value}
        return ctor

    for tag in ("Ref", "Condition", "Base64", "Cidr", "FindInMap", "GetAtt", "GetAZs",
                "ImportValue", "Join", "Select", "Split", "Sub", "Transform", "And",
                "Equals", "If", "Not", "Or", "ToJsonString", "Length"):
        _CfnLoader.add_constructor(f"!{tag}", make(tag))


_register_cfn_tags()


def parse_template(text: str) -> dict:
    """Parse a CloudFormation template (YAML with short tags, or JSON)."""
    data = yaml.load(text, Loader=_CfnLoader)  # noqa: S506 - SafeLoader subclass
    if not isinstance(data, dict) or not isinstance(data.get("Resources"), dict):
        raise ValueError("not a CloudFormation template: no Resources section")
    return data


def snake(name: str) -> str:
    """CamelCase / PascalCase -> snake_case, keeping acronyms together."""
    s = re.sub(r"[^0-9A-Za-z]+", "_", str(name))
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", s)
    s = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", s)
    s = re.sub(r"_+", "_", s).strip("_").lower()
    if not s or s[0].isdigit():
        s = f"r_{s}"
    return s


# ---------------------------------------------------------------------------
# Resource type mapping
# ---------------------------------------------------------------------------

#: CloudFormation type -> native ``aws`` provider resource. Everything not in
#: this table is addressed through the ``awscc`` provider (see tf_type_for).
NATIVE_TF_TYPES: dict[str, str] = {
    "AWS::DynamoDB::Table": "aws_dynamodb_table",
    "AWS::Lambda::Function": "aws_lambda_function",
    "AWS::Lambda::Permission": "aws_lambda_permission",
    "AWS::Lambda::LayerVersion": "aws_lambda_layer_version",
    "AWS::Lambda::EventSourceMapping": "aws_lambda_event_source_mapping",
    "AWS::IAM::Role": "aws_iam_role",
    "AWS::IAM::Policy": "aws_iam_role_policy",
    "AWS::IAM::ManagedPolicy": "aws_iam_policy",
    "AWS::IAM::InstanceProfile": "aws_iam_instance_profile",
    "AWS::ApiGateway::RestApi": "aws_api_gateway_rest_api",
    "AWS::ApiGateway::Resource": "aws_api_gateway_resource",
    "AWS::ApiGateway::Method": "aws_api_gateway_method",
    "AWS::ApiGateway::Deployment": "aws_api_gateway_deployment",
    "AWS::ApiGateway::Stage": "aws_api_gateway_stage",
    "AWS::ApiGateway::ApiKey": "aws_api_gateway_api_key",
    "AWS::ApiGateway::UsagePlan": "aws_api_gateway_usage_plan",
    "AWS::ApiGateway::UsagePlanKey": "aws_api_gateway_usage_plan_key",
    "AWS::ApiGateway::Account": "aws_api_gateway_account",
    "AWS::ApiGateway::Authorizer": "aws_api_gateway_authorizer",
    "AWS::S3::Bucket": "aws_s3_bucket",
    "AWS::S3::BucketPolicy": "aws_s3_bucket_policy",
    "AWS::Logs::LogGroup": "aws_cloudwatch_log_group",
    "AWS::SSM::Parameter": "aws_ssm_parameter",
    "AWS::SecretsManager::Secret": "aws_secretsmanager_secret",
    "AWS::KMS::Key": "aws_kms_key",
    "AWS::KMS::Alias": "aws_kms_alias",
    "AWS::SNS::Topic": "aws_sns_topic",
    "AWS::SQS::Queue": "aws_sqs_queue",
    "AWS::Cognito::UserPool": "aws_cognito_user_pool",
    "AWS::Cognito::UserPoolClient": "aws_cognito_user_pool_client",
    "AWS::Cognito::UserPoolDomain": "aws_cognito_user_pool_domain",
    "AWS::EC2::SecurityGroup": "aws_security_group",
    "AWS::EC2::VPCEndpoint": "aws_vpc_endpoint",
    "AWS::Events::Rule": "aws_cloudwatch_event_rule",
    "AWS::Connect::Instance": "aws_connect_instance",
    "AWS::Connect::ContactFlow": "aws_connect_contact_flow",
    "AWS::Connect::Queue": "aws_connect_queue",
    "AWS::Connect::HoursOfOperation": "aws_connect_hours_of_operation",
    "AWS::Connect::RoutingProfile": "aws_connect_routing_profile",
    "AWS::Connect::SecurityProfile": "aws_connect_security_profile",
    "AWS::Connect::PhoneNumber": "aws_connect_phone_number",
    "AWS::Connect::User": "aws_connect_user",
    "AWS::Connect::QuickConnect": "aws_connect_quick_connect",
    "AWS::Connect::IntegrationAssociation": "aws_connect_instance_storage_config",
}

#: Services whose resources are grouped into one Terraform file / CDK module.
_GROUP_BY_SERVICE: dict[str, str] = {
    "IAM": "iam", "KMS": "kms",
    "DynamoDB": "dynamodb", "RDS": "database",
    "Lambda": "lambda", "Logs": "logs",
    "ApiGateway": "apigateway", "ApiGatewayV2": "apigateway",
    "S3": "storage", "S3Vectors": "storage", "S3Files": "storage",
    "Cognito": "cognito",
    "Connect": "connect", "Wisdom": "connect", "Lex": "connect", "AppIntegrations": "connect",
    "Bedrock": "bedrock", "BedrockAgentCore": "bedrock",
    "SSM": "config", "SecretsManager": "config",
    "EC2": "network", "ECS": "compute", "ElasticLoadBalancingV2": "compute",
}


def tf_type_for(cfn_type: str) -> str:
    """Terraform resource type for a CloudFormation type (aws first, awscc otherwise)."""
    if cfn_type in NATIVE_TF_TYPES:
        return NATIVE_TF_TYPES[cfn_type]
    parts = cfn_type.split("::")
    if len(parts) != 3 or parts[0] != "AWS":
        return "awscc_custom_" + snake(cfn_type)
    return f"awscc_{parts[1].lower()}_{snake(parts[2])}"


def group_for(cfn_type: str) -> str:
    parts = cfn_type.split("::")
    service = parts[1] if len(parts) == 3 else "Custom"
    return _GROUP_BY_SERVICE.get(service, "misc")


def _resource_index(template: dict) -> dict[str, dict]:
    """logical id -> {type, tf_type, label, group}"""
    index: dict[str, dict] = {}
    for lid, res in template["Resources"].items():
        rtype = str((res or {}).get("Type", ""))
        index[lid] = {
            "type": rtype,
            "tf_type": tf_type_for(rtype),
            "label": snake(lid),
            "group": group_for(rtype),
        }
    return index


# ---------------------------------------------------------------------------
# Dependency analysis (CDK needs construct creation order)
# ---------------------------------------------------------------------------

_SUB_REF = re.compile(r"\$\{([A-Za-z0-9]+)(?:\.[A-Za-z0-9.]+)?\}")


def _refs_in(node: Any, known: set[str], out: set[str]) -> None:
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "Ref" and isinstance(value, str) and value in known:
                out.add(value)
            elif key == "Fn::GetAtt":
                first = value[0] if isinstance(value, list) and value else (
                    str(value).split(".", 1)[0] if isinstance(value, str) else None)
                if first in known:
                    out.add(first)
            elif key == "Fn::Sub":
                text = value if isinstance(value, str) else (value[0] if isinstance(value, list) and value else "")
                for name in _SUB_REF.findall(str(text)):
                    if name in known:
                        out.add(name)
                if isinstance(value, list):
                    for item in value[1:]:
                        _refs_in(item, known, out)
            else:
                _refs_in(value, known, out)
    elif isinstance(node, list):
        for item in node:
            _refs_in(item, known, out)


def resource_dependencies(template: dict) -> dict[str, set[str]]:
    known = set(template["Resources"])
    deps: dict[str, set[str]] = {}
    for lid, res in template["Resources"].items():
        found: set[str] = set()
        _refs_in({k: v for k, v in (res or {}).items() if k != "DependsOn"}, known, found)
        depends_on = (res or {}).get("DependsOn")
        for item in ([depends_on] if isinstance(depends_on, str) else (depends_on or [])):
            if item in known:
                found.add(item)
        found.discard(lid)
        deps[lid] = found
    return deps


def order_groups(template: dict, index: dict[str, dict]) -> list[list[str]]:
    """Group names in creation order. Groups that depend on each other in a
    cycle are merged into one entry (CDK needs the object before using it)."""
    deps = resource_dependencies(template)
    groups = sorted({v["group"] for v in index.values()})
    edges: dict[str, set[str]] = {g: set() for g in groups}
    for lid, targets in deps.items():
        for target in targets:
            a, b = index[lid]["group"], index[target]["group"]
            if a != b:
                edges[a].add(b)  # a needs b first

    # Tarjan SCC
    idx: dict[str, int] = {}
    low: dict[str, int] = {}
    stack: list[str] = []
    on: set[str] = set()
    sccs: list[list[str]] = []
    counter = [0]

    def strong(v: str) -> None:
        idx[v] = low[v] = counter[0]
        counter[0] += 1
        stack.append(v)
        on.add(v)
        for w in sorted(edges[v]):
            if w not in idx:
                strong(w)
                low[v] = min(low[v], low[w])
            elif w in on:
                low[v] = min(low[v], idx[w])
        if low[v] == idx[v]:
            comp = []
            while True:
                w = stack.pop()
                on.discard(w)
                comp.append(w)
                if w == v:
                    break
            sccs.append(sorted(comp))

    for g in groups:
        if g not in idx:
            strong(g)
    # Tarjan emits components in reverse topological order of the "needs"
    # edges, i.e. dependencies first - exactly the creation order we want.
    return sccs


# ---------------------------------------------------------------------------
# Model plumbing
# ---------------------------------------------------------------------------

def _resolve_model() -> str:
    try:
        from tools.model_selection import resolve_model_id
        return resolve_model_id(override_env="IAC_MODEL_ID")
    except Exception:  # pragma: no cover - local tooling without the app on path
        return os.environ.get("IAC_MODEL_ID") or os.environ.get("BEDROCK_MODEL_ID", "")


def default_llm(system: str, user: str, max_tokens: int = 32000,
                model_id: Optional[str] = None) -> str:
    """Call Bedrock Converse with the session's selected (or default) model.

    ``model_id`` is resolved by the caller on the request thread: the worker
    threads do not inherit the request's context variables."""
    import boto3
    from botocore.config import Config

    model_id = model_id or _resolve_model()
    client = boto3.client(
        "bedrock-runtime",
        region_name=os.environ.get("AWS_REGION", "us-east-1"),
        config=Config(read_timeout=900, retries={"max_attempts": 3, "mode": "adaptive"}),
    )
    resp = client.converse(
        modelId=model_id,
        system=[{"text": system}],
        messages=[{"role": "user", "content": [{"text": user}]}],
        inferenceConfig={"maxTokens": max_tokens},
    )
    parts = resp["output"]["message"]["content"]
    if resp.get("stopReason") == "max_tokens":
        raise RuntimeError("model output was cut off at the token limit")
    return "".join(p.get("text", "") for p in parts)


_FILE_MARK = re.compile(r"^=== FILE: (.+?) ===\s*$", re.MULTILINE)


def parse_file_blocks(text: str) -> dict[str, str]:
    """Parse ``=== FILE: path ===`` delimited output into {path: content}."""
    matches = list(_FILE_MARK.finditer(text or ""))
    files: dict[str, str] = {}
    for i, m in enumerate(matches):
        path = m.group(1).strip()
        if path.startswith("./"):
            path = path[2:]
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        body = text[m.end():end].strip("\n")
        fence = re.match(r"^```[A-Za-z0-9_+-]*\n(.*?)\n```\s*$", body, re.DOTALL)
        if fence:
            body = fence.group(1)
        if path and ".." not in path.split("/") and not path.startswith("/"):
            files[path] = body.rstrip() + "\n"
    return files


# ---------------------------------------------------------------------------
# Terraform
# ---------------------------------------------------------------------------

_TF_SYSTEM = """You convert AWS CloudFormation resources into Terraform (HCL) for a deployable Amazon Connect AI agent PoC.

Rules:
- Use the native `aws` provider. Use the `awscc` (AWS Cloud Control) provider ONLY for resource types whose address in the INDEX starts with `awscc_`. The INDEX is authoritative: use exactly the resource type and label it lists for each CloudFormation logical ID.
- awscc resources take the CloudFormation property names in snake_case; nested objects are attributes (`foo = { bar = ... }`), lists of objects are lists. Refer to awscc attributes by the snake_case CloudFormation attribute (e.g. `awscc_wisdom_assistant.x.assistant_arn`, `.id`).
- A CloudFormation `Ref`/`Fn::GetAtt` becomes a reference to the INDEX address (`aws_x.label.arn`). Check the real attribute name for the provider; `Ref` on a resource is usually `.id` (or `.arn` where CloudFormation returns the ARN).
- Parameters are `var.<snake_name>` (already declared elsewhere). Conditions are `local.cond_<snake_name>` (booleans, already declared). Mappings are `local.map_<snake_name>` (already declared). Use `count = local.cond_x ? 1 : 0` for conditional resources and index with `[0]` where referenced.
- `AWS::Region` -> `data.aws_region.current.name`; `AWS::AccountId` -> `data.aws_caller_identity.current.account_id`; `AWS::Partition` -> `data.aws_partition.current.partition`; `AWS::StackName` -> `var.project_name` when it exists, else a string literal. These data sources are already declared; do not redeclare them.
- Fn::Sub -> string interpolation. Fn::Join -> join() or interpolation. Fn::If -> ternary. Fn::ImportValue is not supported: use a variable.
- One CloudFormation resource may need several Terraform resources (for example an API Gateway Method plus its integration, an S3 bucket plus its public-access block). Give the extra resources the label `<primary_label>_<suffix>`. The primary label from the INDEX must exist.
- Lambda inline code (`Code.ZipFile`) must be written to `lambda_src/<primary_label>/<file>` and packaged with `data "archive_file"`; reference `source_code_hash`.
- IAM policy documents: use `jsonencode(...)`, not heredocs. Keep every statement and condition of the original.
- Preserve names, tags, timeouts, memory, environment variables, DeletionPolicy (use `lifecycle { prevent_destroy = ... }` only if Retain is set and note it in a comment).
- Do NOT emit `terraform {}`, `provider {}`, `variable`, `output`, `locals`, or `data` blocks that the instructions say already exist. Emit only the requested resources (plus the helper resources and `archive_file` data sources they need).
- Every CloudFormation resource you are given must appear. Never invent resources. Never leave TODOs.

Output format: one or more files, each introduced by a line `=== FILE: relative/path ===` followed by the file content. No prose, no markdown fences.
"""

_TF_COMMON_SYSTEM = """You write the shared Terraform files for a project converted from a CloudFormation template.

Produce exactly these files, nothing else:
- `locals.tf`: a `locals` block with `cond_<snake_name>` booleans for every CloudFormation Condition and `map_<snake_name>` maps for every Mapping (translate Fn::Equals / Fn::Not / Fn::And / Fn::Or / Fn::If expressions to HCL; parameters are `var.<snake_name>`; Fn::Equals against a Ref is `var.x == "value"`).
- `data.tf`: `data "aws_region" "current" {}`, `data "aws_caller_identity" "current" {}`, `data "aws_partition" "current" {}` (exactly these three, once).
- `outputs.tf`: one `output` per CloudFormation Output, snake_case name = Output key in snake_case, with `description`, translating the Value expression to HCL against the INDEX addresses (use `[0]` for conditional resources). Skip an Output whose condition is false by using `try(..., null)`.

The INDEX lists the Terraform address each CloudFormation logical ID was converted to. Output format: files introduced by `=== FILE: path ===`. No prose, no fences.
"""


def _tf_variables(template: dict) -> str:
    lines: list[str] = []
    names = {snake(n) for n in (template.get("Parameters") or {})}
    extras = []
    if "aws_region" not in names:
        extras.append('variable "aws_region" {\n  description = "AWS Region to deploy into"\n  type        = string\n  default     = "ap-southeast-2"\n}\n')
    if "project_name" not in names:
        extras.append('variable "project_name" {\n  description = "Name prefix for resources"\n  type        = string\n  default     = "aicc-poc"\n}\n')
    for name, spec in (template.get("Parameters") or {}).items():
        spec = spec or {}
        ptype = str(spec.get("Type", "String"))
        if ptype in ("Number",):
            hcl_type = "number"
        elif ptype.startswith("List<") or ptype == "CommaDelimitedList":
            hcl_type = "list(string)"
        else:
            hcl_type = "string"
        block = [f'variable "{snake(name)}" {{']
        desc = str(spec.get("Description", name)).replace('"', '\\"').replace("\n", " ")
        block.append(f'  description = "{desc}"')
        block.append(f"  type        = {hcl_type}")
        if "Default" in spec:
            default = spec["Default"]
            if hcl_type == "list(string)" and isinstance(default, str):
                default = [d.strip() for d in default.split(",") if d.strip()]
            if hcl_type == "number":
                try:
                    default = float(default) if "." in str(default) else int(default)
                except (TypeError, ValueError):
                    pass
            block.append(f"  default     = {json.dumps(default)}")
        if spec.get("NoEcho") in (True, "true", "True"):
            block.append("  sensitive   = true")
        allowed = spec.get("AllowedValues")
        if allowed and hcl_type != "list(string)":
            block.append("  validation {")
            block.append(f"    condition     = contains({json.dumps(allowed)}, var.{snake(name)})")
            block.append(f'    error_message = "{snake(name)} must be one of {", ".join(map(str, allowed))}."')
            block.append("  }")
        block.append("}\n")
        lines.append("\n".join(block))
    return "\n".join(extras + lines)


def _tf_versions(uses_awscc: bool) -> str:
    awscc = '    awscc = {\n      source  = "hashicorp/awscc"\n      version = ">= 1.20"\n    }\n' if uses_awscc else ""
    return (
        "terraform {\n"
        '  required_version = ">= 1.6"\n'
        "  required_providers {\n"
        '    aws = {\n      source  = "hashicorp/aws"\n      version = ">= 5.80, < 7.0"\n    }\n'
        f"{awscc}"
        '    archive = {\n      source  = "hashicorp/archive"\n      version = "~> 2.4"\n    }\n'
        "  }\n}\n"
    )


def _tf_providers(uses_awscc: bool) -> str:
    text = 'provider "aws" {\n  region = var.aws_region\n}\n'
    if uses_awscc:
        text += '\nprovider "awscc" {\n  region = var.aws_region\n}\n'
    return text


def _tf_readme(project: str, mode: str, uses_awscc: bool, warnings: list[str]) -> str:
    note = ""
    if mode == "fallback":
        note = (
            "> **Fallback mode.** The automatic conversion of this template to native Terraform "
            "resources could not be verified, so this project deploys the validated CloudFormation "
            "template through `aws_cloudformation_stack`. It is fully deployable.\n\n"
        )
    elif uses_awscc:
        note = ("Resource types that the `aws` provider does not cover are created with the "
                "`awscc` (AWS Cloud Control) provider.\n\n")
    warn = "".join(f"- {w}\n" for w in warnings)
    return (
        f"# {project} - Terraform\n\n{note}"
        "```bash\nterraform init\nterraform plan -var-file=terraform.tfvars\nterraform apply -var-file=terraform.tfvars\n```\n\n"
        "Copy `terraform.tfvars.example` to `terraform.tfvars` and fill in the values first.\n\n"
        "The Lambda handlers, OpenAPI spec, AI prompt, Contact Flow and FAQ assets are delivered "
        "next to this folder; upload / register them the same way the CloudFormation path does "
        "(see the bundle's top-level README and `deploy.sh`).\n\n"
        + (f"## Conversion notes\n{warn}" if warn else "")
    )


def _tfvars_example(template: dict) -> str:
    out = ['aws_region   = "ap-southeast-2"', 'project_name = "aicc-poc"']
    for name, spec in (template.get("Parameters") or {}).items():
        if name in ("AwsRegion", "ProjectName"):
            continue
        spec = spec or {}
        default = spec.get("Default", "")
        out.append(f"{snake(name)} = {json.dumps(default)}  # {str(spec.get('Description', ''))[:60]}")
    return "\n".join(out) + "\n"


def _tf_fallback(template_text: str, template: dict, project: str) -> dict[str, str]:
    params = list((template.get("Parameters") or {}).keys())
    width = max((len(n) for n in params), default=0)
    param_lines = "\n".join(f"    {name.ljust(width)} = var.{snake(name)}" for name in params) \
        or "    # (template has no parameters)"
    outputs = []
    for key in (template.get("Outputs") or {}):
        outputs.append(
            f'output "{snake(key)}" {{\n  value = try(aws_cloudformation_stack.this.outputs["{key}"], null)\n}}\n')
    main = (
        'resource "aws_cloudformation_stack" "this" {\n'
        f'  name          = "${{var.project_name}}-stack"\n'
        '  template_body = file("${path}/infrastructure.yaml")\n'
        '  capabilities  = ["CAPABILITY_IAM", "CAPABILITY_NAMED_IAM", "CAPABILITY_AUTO_EXPAND"]\n'
        f"  parameters = {{\n{param_lines}\n  }}\n}}\n"
    ).replace("${path}", "${path.module}")
    return {
        "versions.tf": _tf_versions(False),
        "providers.tf": _tf_providers(False),
        "variables.tf": _tf_variables(template),
        "main.tf": main,
        "outputs.tf": "\n".join(outputs) or "# (template has no outputs)\n",
        "infrastructure.yaml": template_text,
        "terraform.tfvars.example": _tfvars_example(template),
    }


_CFN_LEFTOVER = re.compile(r"(\!Ref\b|\!GetAtt\b|\!Sub\b|\bFn::[A-Za-z]+|\"Ref\"\s*:)")


def _balanced(text: str, lang: str = "hcl") -> bool:
    """Bracket / quote balance that understands string interpolation.

    ``hcl``: strings are ``"..."`` with ``${...}`` interpolation, ``#`` and ``//``
    comments and ``<<EOT`` heredocs. ``ts``: ``'..'``, ``".."`` and template
    literals with ``${...}``, ``//`` and ``/* */`` comments.
    """
    hcl = lang == "hcl"
    quotes = {'"'} if hcl else {"'", '"', "`"}
    stack: list[str] = []  # 'S"' string with its quote, 'I' interpolation, or an opener
    pairs = {"}": "{", "]": "[", ")": "("}
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        top = stack[-1] if stack else ""
        if top.startswith("S"):
            q = top[1]
            if ch == "\\":
                i += 2
                continue
            if (hcl or q == "`") and text.startswith("$${", i) and hcl:
                i += 3
                continue
            if (hcl or q == "`") and (text.startswith("${", i) or (hcl and text.startswith("%{", i))):
                stack.append("I")
                i += 2
                continue
            if ch == q:
                stack.pop()
            elif ch == "\n" and q in ("'", '"') and not hcl:
                return False
            i += 1
            continue
        if hcl and (ch == "#" or text.startswith("//", i)):
            nl = text.find("\n", i)
            i = n if nl == -1 else nl
            continue
        if not hcl and text.startswith("//", i):
            nl = text.find("\n", i)
            i = n if nl == -1 else nl
            continue
        if not hcl and text.startswith("/*", i):
            end = text.find("*/", i + 2)
            if end == -1:
                return False
            i = end + 2
            continue
        if hcl and text.startswith("<<", i):
            m = re.match(r"<<-?\s*([A-Za-z_]+)\n", text[i:])
            if m:
                end = text.find("\n" + m.group(1), i + m.end())
                if end == -1:
                    return False
                i = end + len(m.group(1)) + 1
                continue
        if ch in quotes:
            stack.append("S" + ch)
        elif ch in "{[(":
            stack.append(ch)
        elif ch in pairs:
            if ch == "}" and top == "I":
                stack.pop()
            elif top == pairs[ch]:
                stack.pop()
            else:
                return False
        i += 1
    return not stack


def validate_terraform(files: dict[str, str], index: dict[str, dict]) -> list[str]:
    """Problems that make the converted Terraform unusable ([] means ok)."""
    problems: list[str] = []
    hcl = "\n".join(v for k, v in files.items() if k.endswith(".tf"))
    for lid, info in index.items():
        pattern = rf'resource\s+"{re.escape(info["tf_type"])}"\s+"{re.escape(info["label"])}"'
        if not re.search(pattern, hcl):
            problems.append(f"{lid} ({info['type']}): resource \"{info['tf_type']}\" \"{info['label']}\" is missing")
    for path, content in files.items():
        if path.endswith(".tf"):
            if not _balanced(content):
                problems.append(f"{path}: unbalanced braces/brackets/quotes")
            if _CFN_LEFTOVER.search(content):
                problems.append(f"{path}: contains CloudFormation intrinsic syntax")
    for block in ("data \"aws_region\" \"current\"", "data \"aws_caller_identity\" \"current\""):
        if hcl.count(block) > 1:
            problems.append(f"duplicate declaration: {block}")
    seen: dict[str, str] = {}
    for m in re.finditer(r'^resource\s+"([^"]+)"\s+"([^"]+)"', hcl, re.MULTILINE):
        key = f"{m.group(1)}.{m.group(2)}"
        if key in seen:
            problems.append(f"duplicate resource {key}")
        seen[key] = key
    return problems


def _batches(items: list[tuple[str, dict]], cap_chars: int = 36000, cap_count: int = 14) -> list[list[tuple[str, dict]]]:
    out: list[list[tuple[str, dict]]] = []
    cur: list[tuple[str, dict]] = []
    size = 0
    for lid, res in items:
        s = len(json.dumps(res, default=str))
        if cur and (size + s > cap_chars or len(cur) >= cap_count):
            out.append(cur)
            cur, size = [], 0
        cur.append((lid, res))
        size += s
    if cur:
        out.append(cur)
    return out


def _index_table(index: dict[str, dict], fmt: str) -> str:
    rows = []
    for lid, info in index.items():
        if fmt == IAC_TERRAFORM:
            rows.append(f"{lid} | {info['type']} | {info['tf_type']}.{info['label']}")
        else:
            rows.append(f"{lid} | {info['type']} | reg['{lid}']")
    return "INDEX (logical id | CloudFormation type | address):\n" + "\n".join(rows)


def _template_context(template: dict) -> str:
    ctx = {
        "Parameters": {k: {kk: vv for kk, vv in (v or {}).items() if kk in ("Type", "Default")}
                       for k, v in (template.get("Parameters") or {}).items()},
        "Conditions": list((template.get("Conditions") or {}).keys()),
        "Mappings": list((template.get("Mappings") or {}).keys()),
    }
    return "TEMPLATE CONTEXT:\n" + json.dumps(ctx, default=str)


def _convert_batch(llm: LlmFn, system: str, index_text: str, ctx_text: str,
                   group: str, batch: list[tuple[str, dict]], hint: str) -> dict[str, str]:
    body = {lid: res for lid, res in batch}
    user = (
        f"{index_text}\n\n{ctx_text}\n\n{hint}\n\n"
        f"Convert these resources (group `{group}`). Return only the files.\n"
        f"RESOURCES (JSON, intrinsic functions in long form):\n{json.dumps(body, default=str, indent=1)}"
    )
    return parse_file_blocks(llm(system, user, 48000))


def _terraform_convert(template_text: str, template: dict, index: dict[str, dict],
                       llm: LlmFn, project: str, workers: int) -> tuple[dict[str, str], list[str]]:
    warnings: list[str] = []
    index_text = _index_table(index, IAC_TERRAFORM)
    ctx_text = _template_context(template)

    by_group: dict[str, list[tuple[str, dict]]] = {}
    for lid, res in template["Resources"].items():
        by_group.setdefault(index[lid]["group"], []).append((lid, res or {}))

    jobs: list[tuple[str, list[tuple[str, dict]], str]] = []
    for group, items in sorted(by_group.items()):
        parts = _batches(items)
        for n, batch in enumerate(parts, 1):
            fname = f"{group}.tf" if len(parts) == 1 else f"{group}_{n}.tf"
            jobs.append((group, batch, fname))

    files: dict[str, str] = {}

    def run(job):
        group, batch, fname = job
        hint = f"Put the HCL in `{fname}` (extra helper files are only allowed under `lambda_src/`)."
        out = _convert_batch(llm, _TF_SYSTEM, index_text, ctx_text, group, batch, hint)
        return fname, out

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = [pool.submit(run, j) for j in jobs]
        common = pool.submit(
            lambda: parse_file_blocks(llm(
                _TF_COMMON_SYSTEM,
                f"{index_text}\n\nCONDITIONS:\n{json.dumps(template.get('Conditions') or {}, default=str)}\n\n"
                f"MAPPINGS:\n{json.dumps(template.get('Mappings') or {}, default=str)}\n\n"
                f"OUTPUTS:\n{json.dumps(template.get('Outputs') or {}, default=str)}\n\n"
                f"PARAMETER NAMES: {', '.join(snake(p) for p in (template.get('Parameters') or {}))}",
                16000)))
        for fut in futures:
            fname, out = fut.result()
            for path, content in out.items():
                target = fname if path.endswith(".tf") else path
                if target in files and target.endswith(".tf"):
                    files[target] += "\n" + content
                else:
                    files[target] = content
        for path, content in common.result().items():
            if path in ("locals.tf", "data.tf", "outputs.tf"):
                files[path] = content

    # one targeted retry for resources the model left out
    missing = [lid for lid, info in index.items()
               if not re.search(rf'resource\s+"{re.escape(info["tf_type"])}"\s+"{re.escape(info["label"])}"',
                                "\n".join(v for k, v in files.items() if k.endswith(".tf")))]
    if missing:
        warnings.append(f"retried {len(missing)} resource(s) the first pass left out: {', '.join(missing)}")
        retry_items = [(lid, template["Resources"][lid] or {}) for lid in missing]
        for n, batch in enumerate(_batches(retry_items), 1):
            fname = f"additional_{n}.tf"
            out = _convert_batch(llm, _TF_SYSTEM, index_text, ctx_text, "additional", batch,
                                 f"Put the HCL in `{fname}`. These were missing from the first pass.")
            for path, content in out.items():
                files[fname if path.endswith(".tf") else path] = content

    uses_awscc = any(i["tf_type"].startswith("awscc_") for i in index.values())
    files["versions.tf"] = _tf_versions(uses_awscc)
    files["providers.tf"] = _tf_providers(uses_awscc)
    files["variables.tf"] = _tf_variables(template)
    files["terraform.tfvars.example"] = _tfvars_example(template)
    files.setdefault("locals.tf", "locals {}\n")
    files.setdefault("data.tf", 'data "aws_region" "current" {}\ndata "aws_caller_identity" "current" {}\ndata "aws_partition" "current" {}\n')
    files.setdefault("outputs.tf", "")
    return files, warnings


# ---------------------------------------------------------------------------
# CDK (TypeScript)
# ---------------------------------------------------------------------------

_CDK_SYSTEM = """You convert AWS CloudFormation resources into AWS CDK v2 TypeScript for a deployable Amazon Connect AI agent PoC.

Rules:
- Output ONE module that exports `export function add<Group>(scope: Construct, reg: Registry, params: Params): void` (the exact function name and file name are given in the request).
- `Registry` and `Params` come from `./registry` (`import { Registry, Params } from './registry';`); `Registry` is `Record<string, any>` and `Params` maps each CloudFormation parameter name to its `CfnParameter`. Use `params.<Name>.valueAsString` / `.valueAsNumber`.
- EVERY CloudFormation resource you are given must be stored in the registry under its logical id with a string literal key: `reg['MyTable'] = new dynamodb.Table(...)`. Resources already registered by earlier modules are available as `reg['OtherId']`; use them for references. The INDEX lists every id.
- Prefer L2 constructs (aws-cdk-lib/aws-dynamodb, aws-lambda, aws-iam, aws-apigateway, aws-s3, aws-logs, aws-cognito, aws-ssm, aws-secretsmanager...). When there is no L2, or the L2 cannot express the original properties faithfully, use the L1 `Cfn*` construct (for Amazon Connect, Wisdom/Q in Connect, Lex, Bedrock and AgentCore use `aws-cdk-lib/aws-connect`, `aws-wisdom`, `aws-lex`, `aws-bedrock`, `aws-bedrockagentcore`, or `new cdk.CfnResource(scope, id, { type, properties })` as the last resort). Keep every property, name, tag, policy statement, timeout, memory size and environment variable of the original.
- Preserve the logical id for each construct (`new X(scope, 'MyTable', ...)`) so the generated stack keeps the same logical ids where possible; for L1 constructs call `overrideLogicalId('<id>')` is NOT needed.
- Intrinsics: Ref/GetAtt -> the construct property (`reg['X'].tableArn`, `.attrArn` on L1); Fn::Sub -> template literal with `cdk.Aws.REGION` / `cdk.Aws.ACCOUNT_ID` / `cdk.Aws.PARTITION` / `cdk.Aws.STACK_NAME` and construct properties; Fn::Join -> `cdk.Fn.join`; Conditions -> `new cdk.CfnCondition(scope, 'CondX', { expression: ... })` and `cfnOptions.condition`; Mappings -> `new cdk.CfnMapping`.
- Inline Lambda code -> `lambda.Code.fromInline(`...`)` with the original code text (escape backticks and `${`).
- IAM policies: `iam.PolicyStatement` with the original actions/resources/conditions; do not widen permissions.
- Only import what you use. No `any` casts except the registry. No TODOs. Never invent resources.

Output format: the single file introduced by `=== FILE: <path> ===`. No prose, no fences.
"""

_CDK_OUTPUTS_SYSTEM = """You write `lib/outputs.ts` for a CDK v2 TypeScript project converted from a CloudFormation template:
`import * as cdk from 'aws-cdk-lib'; import { Construct } from 'constructs'; import { Registry, Params } from './registry'; export function addOutputs(scope: Construct, reg: Registry, params: Params): void { ... }`
Create one `new cdk.CfnOutput(scope, '<OutputKey>', { value, description, exportName? })` per CloudFormation Output, translating the Value to construct properties from `reg['<LogicalId>']` (L1 constructs expose attributes as `attrX`, L2 as the usual properties). Output format: the file introduced by `=== FILE: lib/outputs.ts ===`. No prose, no fences."""


def _cdk_group_fn(group: str) -> str:
    return "add" + "".join(p.capitalize() for p in re.split(r"[^A-Za-z0-9]+", group) if p)


def _cdk_registry_ts() -> str:
    return (
        "import * as cdk from 'aws-cdk-lib';\n\n"
        "/** Constructs created so far, keyed by their CloudFormation logical id. */\n"
        "export type Registry = Record<string, any>;\n"
        "/** The template's parameters as CfnParameter objects. */\n"
        "export type Params = Record<string, cdk.CfnParameter>;\n"
    )


def _cdk_stack_ts(template: dict, ordered_groups: list[list[str]], project_pascal: str) -> str:
    params = []
    for name, spec in (template.get("Parameters") or {}).items():
        spec = spec or {}
        props = {"type": str(spec.get("Type", "String"))}
        if "Default" in spec:
            props["default"] = spec["Default"]
        if spec.get("Description"):
            props["description"] = str(spec["Description"])
        if spec.get("NoEcho") in (True, "true", "True"):
            props["noEcho"] = True
        if spec.get("AllowedValues"):
            props["allowedValues"] = [str(v) for v in spec["AllowedValues"]]
        params.append(f"    params[{json.dumps(name)}] = new cdk.CfnParameter(this, {json.dumps(name)}, {json.dumps(props)});")
    imports, calls = [], []
    for comp in ordered_groups:
        for g in comp:
            fn = _cdk_group_fn(g)
            imports.append(f"import {{ {fn} }} from './{g}';")
            calls.append(f"    {fn}(this, reg, params);")
    return (
        "import * as cdk from 'aws-cdk-lib';\n"
        "import { Construct } from 'constructs';\n"
        "import { Registry, Params } from './registry';\n"
        + "\n".join(imports) + "\nimport { addOutputs } from './outputs';\n\n"
        f"export class {project_pascal}Stack extends cdk.Stack {{\n"
        "  constructor(scope: Construct, id: string, props?: cdk.StackProps) {\n"
        "    super(scope, id, props);\n"
        "    const reg: Registry = {};\n"
        "    const params: Params = {};\n"
        + "\n".join(params) + "\n\n"
        + "\n".join(calls) + "\n"
        "    addOutputs(this, reg, params);\n"
        "  }\n}\n"
    )


def _pascal(name: str) -> str:
    out = "".join(p.capitalize() for p in re.split(r"[^A-Za-z0-9]+", name) if p)
    return out if out and not out[0].isdigit() else f"P{out}"


def _cdk_scaffold(project: str, template: dict, ordered: list[list[str]]) -> dict[str, str]:
    pascal = _pascal(project)
    slug = re.sub(r"[^a-z0-9-]+", "-", project.lower()).strip("-") or "aicc-poc"
    pkg = {
        "name": slug, "version": "1.0.0", "private": True,
        "bin": {slug: "bin/app.js"},
        "scripts": {"build": "tsc", "watch": "tsc -w", "synth": "cdk synth", "deploy": "cdk deploy"},
        "devDependencies": {"@types/node": "^22.0.0", "aws-cdk": "^2.1000.0", "typescript": "~5.6.0"},
        "dependencies": {"aws-cdk-lib": "^2.170.0", "constructs": "^10.4.0"},
    }
    tsconfig = {
        "compilerOptions": {
            "target": "ES2022", "module": "commonjs", "lib": ["es2022"], "declaration": True,
            "strict": True, "noImplicitAny": True, "strictNullChecks": True, "noImplicitThis": True,
            "alwaysStrict": True, "esModuleInterop": True, "skipLibCheck": True,
            "outDir": "dist", "typeRoots": ["./node_modules/@types"],
        },
        "include": ["bin/**/*.ts", "lib/**/*.ts"], "exclude": ["node_modules", "cdk.out", "dist"],
    }
    cdk_json = {"app": "npx ts-node --prefer-ts-exts bin/app.ts", "context": {"@aws-cdk/core:newStyleStackSynthesis": True}}
    pkg["devDependencies"]["ts-node"] = "^10.9.0"
    app_ts = (
        "#!/usr/bin/env node\n"
        "import * as cdk from 'aws-cdk-lib';\n"
        f"import {{ {pascal}Stack }} from '../lib/stack';\n\n"
        "const app = new cdk.App();\n"
        f"new {pascal}Stack(app, {json.dumps(pascal + 'Stack')}, {{\n"
        "  env: {\n"
        "    account: process.env.CDK_DEFAULT_ACCOUNT,\n"
        "    region: process.env.CDK_DEFAULT_REGION ?? 'ap-southeast-2',\n"
        "  },\n"
        "});\n"
    )
    return {
        "package.json": json.dumps(pkg, indent=2) + "\n",
        "tsconfig.json": json.dumps(tsconfig, indent=2) + "\n",
        "cdk.json": json.dumps(cdk_json, indent=2) + "\n",
        "bin/app.ts": app_ts,
        "lib/registry.ts": _cdk_registry_ts(),
        "lib/stack.ts": _cdk_stack_ts(template, ordered, pascal),
        ".gitignore": "node_modules\ncdk.out\ndist\n*.js\n*.d.ts\n",
    }


def _cdk_readme(project: str, mode: str, warnings: list[str]) -> str:
    note = ""
    if mode == "fallback":
        note = ("> **Fallback mode.** The automatic conversion of this template to native CDK constructs "
                "could not be verified, so this project loads the validated CloudFormation template with "
                "`CfnInclude`. It is fully deployable.\n\n")
    warn = "".join(f"- {w}\n" for w in warnings)
    return (
        f"# {project} - AWS CDK (TypeScript)\n\n{note}"
        "```bash\nnpm install\nnpx cdk bootstrap\nnpx cdk deploy\n```\n\n"
        "Parameters are CloudFormation parameters of the stack: pass them with "
        "`npx cdk deploy --parameters Name=value`.\n\n"
        "The Lambda handlers, OpenAPI spec, AI prompt, Contact Flow and FAQ assets are delivered next to "
        "this folder; upload / register them the same way the CloudFormation path does (see the bundle's "
        "top-level README and `deploy.sh`).\n\n" + (f"## Conversion notes\n{warn}" if warn else "")
    )


def _cdk_fallback(project: str, template_text: str, template: dict) -> dict[str, str]:
    pascal = _pascal(project)
    files = _cdk_scaffold(project, template, [])
    files["lib/stack.ts"] = (
        "import * as cdk from 'aws-cdk-lib';\n"
        "import * as cfnInc from 'aws-cdk-lib/cloudformation-include';\n"
        "import { Construct } from 'constructs';\n"
        "import * as path from 'path';\n\n"
        f"export class {pascal}Stack extends cdk.Stack {{\n"
        "  constructor(scope: Construct, id: string, props?: cdk.StackProps) {\n"
        "    super(scope, id, props);\n"
        "    // Loads the validated CloudFormation template; parameters, outputs and\n"
        "    // conditions are carried over unchanged.\n"
        "    new cfnInc.CfnInclude(this, 'Template', {\n"
        "      templateFile: path.join(__dirname, '..', 'infrastructure.yaml'),\n"
        "    });\n  }\n}\n"
    )
    files.pop("lib/registry.ts", None)
    files["infrastructure.yaml"] = template_text
    return files


def validate_cdk(files: dict[str, str], index: dict[str, dict]) -> list[str]:
    problems: list[str] = []
    ts = "\n".join(v for k, v in files.items() if k.endswith(".ts"))
    for lid, info in index.items():
        if not re.search(rf"reg\[\s*['\"]{re.escape(lid)}['\"]\s*\]\s*=", ts):
            problems.append(f"{lid} ({info['type']}): not registered as reg['{lid}']")
    for path, content in files.items():
        if path.endswith(".ts"):
            if not _balanced(content, "ts"):
                problems.append(f"{path}: unbalanced braces/brackets/quotes")
            if re.search(r"(\!Ref\b|\!GetAtt\b|\"Fn::[A-Za-z]+\"|TODO)", content):
                problems.append(f"{path}: contains CloudFormation intrinsic syntax or a TODO")
    return problems


def _cdk_convert(template: dict, index: dict[str, dict], llm: LlmFn, project: str,
                 workers: int) -> tuple[dict[str, str], list[str]]:
    warnings: list[str] = []
    ordered = order_groups(template, index)
    index_text = _index_table(index, IAC_CDK)
    ctx_text = _template_context(template)

    by_group: dict[str, list[tuple[str, dict]]] = {}
    for lid, res in template["Resources"].items():
        by_group.setdefault(index[lid]["group"], []).append((lid, res or {}))

    files = _cdk_scaffold(project, template, ordered)

    # A group is converted as a unit (one module, one function) so that
    # resources inside it can reference each other as objects. Oversized groups
    # are split into numbered modules; their order inside the group follows the
    # resource dependency order.
    deps = resource_dependencies(template)

    def topo(items: list[tuple[str, dict]]) -> list[tuple[str, dict]]:
        ids = {lid for lid, _ in items}
        done: list[str] = []
        seen: set[str] = set()

        def visit(lid: str, trail: tuple = ()):
            if lid in seen or lid in trail:
                return
            for d in sorted(deps.get(lid, ())):
                if d in ids:
                    visit(d, trail + (lid,))
            seen.add(lid)
            done.append(lid)

        for lid, _ in items:
            visit(lid)
        lookup = dict(items)
        return [(lid, lookup[lid]) for lid in done]

    jobs: list[tuple[str, str, str, list[tuple[str, dict]]]] = []
    split_groups: dict[str, list[str]] = {}
    for group, items in sorted(by_group.items()):
        parts = _batches(topo(items), cap_chars=60000, cap_count=30)
        if len(parts) == 1:
            jobs.append((group, f"lib/{group}.ts", _cdk_group_fn(group), parts[0]))
        else:
            split_groups[group] = []
            for n, batch in enumerate(parts, 1):
                sub = f"{group}_{n}"
                jobs.append((group, f"lib/{sub}.ts", _cdk_group_fn(sub), batch))
                split_groups[group].append(sub)

    def run(job):
        group, path, fn, batch = job
        hint = (f"Write `{path}` exporting `{fn}`. Resources of the same module appear in dependency order; "
                f"resources from earlier modules are already in `reg`.")
        out = _convert_batch(llm, _CDK_SYSTEM, index_text, ctx_text, group, batch, hint)
        return path, out

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = [pool.submit(run, j) for j in jobs]
        outputs_fut = pool.submit(lambda: parse_file_blocks(llm(
            _CDK_OUTPUTS_SYSTEM,
            f"{index_text}\n\nOUTPUTS:\n{json.dumps(template.get('Outputs') or {}, default=str)}", 16000)))
        for fut in futures:
            path, out = fut.result()
            body = out.get(path) or (next(iter(out.values())) if len(out) == 1 else "")
            if body:
                files[path] = body
        out = outputs_fut.result()
        files["lib/outputs.ts"] = out.get("lib/outputs.ts") or next(iter(out.values()), "")

    # Split groups need a stack that calls each numbered module.
    if split_groups:
        pascal = _pascal(project)
        fixed = []
        for comp in ordered:
            fixed.append([s for g in comp for s in split_groups.get(g, [g])])
        files["lib/stack.ts"] = _cdk_stack_ts(template, fixed, pascal)
    if not files.get("lib/outputs.ts"):
        files["lib/outputs.ts"] = (
            "import { Construct } from 'constructs';\nimport { Registry, Params } from './registry';\n"
            "export function addOutputs(_scope: Construct, _reg: Registry, _params: Params): void {}\n")
    return files, warnings


# ---------------------------------------------------------------------------
# Public entry points
# ---------------------------------------------------------------------------

def template_hash(template_text: str) -> str:
    return hashlib.sha256((CONVERTER_VERSION + "\n" + template_text).encode("utf-8")).hexdigest()[:20]


def convert_template(template_text: str, fmt: str, project_name: str = "aicc-poc",
                     llm: Optional[LlmFn] = None, workers: int = 4) -> dict:
    """Convert a CloudFormation template into the chosen format.

    Returns ``{"format", "mode", "files", "warnings", "resource_count"}`` where
    ``mode`` is ``generated`` (native code, validated) or ``fallback``
    (deployable wrapper around the template, used when validation failed).
    Never raises for a model failure: the fallback is returned instead.
    """
    fmt = normalize_iac_format(fmt)
    if fmt == IAC_CLOUDFORMATION:
        return {"format": fmt, "mode": "generated", "files": {}, "warnings": [], "resource_count": 0}
    template = parse_template(template_text)
    index = _resource_index(template)
    llm = llm or default_llm
    project = re.sub(r"[^A-Za-z0-9._-]+", "-", project_name or "aicc-poc").strip("-") or "aicc-poc"

    warnings: list[str] = []
    files: dict[str, str] = {}
    mode = "generated"
    try:
        if fmt == IAC_TERRAFORM:
            files, warnings = _terraform_convert(template_text, template, index, llm, project, workers)
            problems = validate_terraform(files, index)
        else:
            files, warnings = _cdk_convert(template, index, llm, project, workers)
            problems = validate_cdk(files, index)
    except Exception as exc:  # model/network failure: ship the deployable wrapper
        logger.exception("[iac] conversion to %s failed", fmt)
        problems = [f"conversion error: {type(exc).__name__}: {exc}"]
    if problems:
        logger.warning("[iac] %s conversion failed validation (%d problems), using fallback: %s",
                       fmt, len(problems), problems[:5])
        mode = "fallback"
        warnings = ["Automatic conversion could not be verified, so a deployable wrapper around the "
                    "validated CloudFormation template was generated instead."] + problems[:20]
        files = _tf_fallback(template_text, template, project) if fmt == IAC_TERRAFORM \
            else _cdk_fallback(project, template_text, template)
    uses_awscc = any(i["tf_type"].startswith("awscc_") for i in index.values())
    files["README.md"] = _tf_readme(project, mode, uses_awscc and mode == "generated", warnings) \
        if fmt == IAC_TERRAFORM else _cdk_readme(project, mode, warnings)
    return {"format": fmt, "mode": mode, "files": files, "warnings": warnings,
            "resource_count": len(index)}


# ---------------------------------------------------------------------------
# Session helpers: load the template, cache, background jobs
# ---------------------------------------------------------------------------

_INFRA_TYPES = ("cloudformation", "infrastructure", "cdk")
_jobs: dict[str, dict] = {}
_jobs_lock = threading.Lock()


def find_infrastructure_template(session_id: str) -> Optional[str]:
    """The session's merged CloudFormation template text, or None."""
    from tools.s3_asset_storage import list_session_assets, get_asset_from_s3
    from tools.asset_packager import _parse_s3_keys

    parsed = _parse_s3_keys(list_session_assets(session_id, s3_only=True))
    best: Optional[str] = None
    for key, info in parsed.items():
        if info["asset_type"].lower() not in _INFRA_TYPES:
            continue
        if not info["file_name"].lower().endswith((".yaml", ".yml", ".json")):
            continue
        if best is None or info["file_name"].lower().startswith("infrastructure"):
            best = key
    if not best:
        return None
    content = get_asset_from_s3(best, s3_only=True)
    return content.decode("utf-8") if isinstance(content, bytes) else content


def _cache_key(session_id: str, fmt: str, digest: str) -> str:
    return f"iac-cache/{session_id}/{fmt}-{digest}.json"


def _cache_get(session_id: str, fmt: str, digest: str) -> Optional[dict]:
    try:
        from tools.s3_asset_storage import get_s3_client, get_bucket_name
        bucket = get_bucket_name()
        if not bucket:
            return None
        body = get_s3_client().get_object(Bucket=bucket, Key=_cache_key(session_id, fmt, digest))["Body"].read()
        return json.loads(body)
    except Exception:
        return None


def _cache_put(session_id: str, fmt: str, digest: str, result: dict) -> None:
    try:
        from tools.s3_asset_storage import get_s3_client, get_bucket_name
        bucket = get_bucket_name()
        if bucket:
            get_s3_client().put_object(Bucket=bucket, Key=_cache_key(session_id, fmt, digest),
                                       Body=json.dumps(result).encode("utf-8"),
                                       ContentType="application/json")
    except Exception as exc:  # pragma: no cover - the cache is an optimisation
        logger.warning("[iac] cache write skipped: %s", exc)


def get_conversion(session_id: str, fmt: str, template_text: Optional[str] = None) -> dict:
    """Status of the conversion for the session's CURRENT template.

    ``{"status": "none"|"running"|"ready"|"failed"|"no_template", ...}``; when ready the
    result carries ``files`` (path -> content), ``mode`` and ``warnings``.
    """
    fmt = normalize_iac_format(fmt)
    if fmt == IAC_CLOUDFORMATION:
        return {"status": "ready", "format": fmt, "mode": "generated", "files": {}, "warnings": []}
    text = template_text if template_text is not None else find_infrastructure_template(session_id)
    if not text:
        return {"status": "no_template", "format": fmt}
    digest = template_hash(text)
    cached = _cache_get(session_id, fmt, digest)
    if cached:
        return {"status": "ready", "format": fmt, **cached}
    with _jobs_lock:
        job = _jobs.get(f"{session_id}:{fmt}:{digest}")
    if job and job["status"] == "ready":
        return {"status": "ready", "format": fmt, **job["result"]}
    if job:
        return {"status": job["status"], "format": fmt, "error": job.get("error")}
    return {"status": "none", "format": fmt}


def start_conversion(session_id: str, fmt: str, project_name: str = "aicc-poc",
                     llm: Optional[LlmFn] = None, template_text: Optional[str] = None) -> dict:
    """Start (or join) the background conversion; returns :func:`get_conversion`."""
    fmt = normalize_iac_format(fmt)
    status = get_conversion(session_id, fmt, template_text)
    if status["status"] in ("ready", "running", "no_template"):
        return status
    text = template_text if template_text is not None else find_infrastructure_template(session_id)
    digest = template_hash(text)
    if llm is None:
        import functools
        llm = functools.partial(default_llm, model_id=_resolve_model())
    job_id = f"{session_id}:{fmt}:{digest}"
    with _jobs_lock:
        _jobs[job_id] = {"status": "running", "started": time.time()}

    def work() -> None:
        try:
            result = convert_template(text, fmt, project_name, llm=llm)
            payload = {k: result[k] for k in ("mode", "files", "warnings", "resource_count")}
            _cache_put(session_id, fmt, digest, payload)
            with _jobs_lock:
                _jobs[job_id] = {"status": "ready", "result": payload, "started": time.time()}
        except Exception as exc:
            logger.exception("[iac] background conversion failed")
            with _jobs_lock:
                _jobs[job_id] = {"status": "failed", "error": f"{type(exc).__name__}: {exc}"}

    threading.Thread(target=work, name=f"iac-{fmt}-{session_id[:8]}", daemon=True).start()
    return {"status": "running", "format": fmt}


def cached_files_for_download(session_id: str, fmt: str) -> tuple[Optional[dict], Optional[str]]:
    """(result, error) for the packager. The packager never calls the model."""
    fmt = normalize_iac_format(fmt)
    if fmt == IAC_CLOUDFORMATION:
        return None, None
    status = get_conversion(session_id, fmt)
    if status["status"] == "ready":
        return status, None
    label = "Terraform" if fmt == IAC_TERRAFORM else "CDK"
    return None, (f"The {label} conversion is not ready for the current infrastructure template "
                  f"(status: {status['status']}). Start it and wait for it to finish, then download again.")

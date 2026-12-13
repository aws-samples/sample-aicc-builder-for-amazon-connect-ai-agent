"""
AICC Builder Agent — ECS Fargate Entrypoint

FastAPI application replacing BedrockAgentCoreApp for ECS Fargate deployment.
Provides the same WebSocket + HTTP interface as the AgentCore agent.py.

Endpoints (port 8080):
- GET  /ping         — ALB health check
- POST /invocations  — HTTP invocations (sync)
- WS   /ws           — WebSocket bidirectional streaming

Key differences from AgentCore mode:
- No BedrockAgentCoreApp / RequestContext — session_id via query param
- No AgentCore Memory — conversation history persisted to S3 Files NFS
- No Redis — 3-tier session storage (memory → NFS → DynamoDB metadata)
- Cognito JWT validation for WebSocket auth
- SIGTERM handler for graceful shutdown with S3 Files flush
- Custom CloudWatch metric publishing (ActiveWebSocketConnections)
"""

import os
import re
import sys
import json
import signal
import threading
import asyncio
import logging
import time
import traceback
from typing import Optional, Dict, Any
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Query, HTTPException, Depends, Header
from fastapi.responses import JSONResponse
from pydantic import BaseModel

# Add src to path
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from strands import Agent
from strands.models import BedrockModel
from strands.types.exceptions import MaxTokensReachedException
from botocore.config import Config as BotocoreConfig

# Import shared modules from src/
from prompts.system_prompt import SYSTEM_PROMPT, get_document_analysis_prompt, get_phase_system_prompt
from context import format_history_for_injection
from context.modification_tracking import (
    format_modification_state_block,
    record_modification_outcome,
    record_modification_request,
    suggest_placeholder,
)

# Import utility tools
from tools import (
    introspect_database,
    save_operation_spec,
    get_operation_spec,
    list_operations,
    get_all_operation_ids,
    get_all_tool_ids,
    update_operation_spec,
    format_operation_summary,
    save_session_flow_config,
    update_session_flow_config,
    get_session_flow_config_tool,
    save_contact_flow_spec,
    get_contact_flow_spec_tool,
    save_infrastructure_spec,
    get_infrastructure_spec_tool,
    infer_missing_tools,
    stream_fallback_asset,
    merge_infrastructure_fragments,
    merge_openapi_fragments,
    lint_cloudformation,
    lint_openapi,
    lint_lambda,
    lint_contact_flow_asset,
    asset_lookup,
    validate_parameter_consistency,
    read_workspace_file,
    write_workspace_file,
    append_workspace_file,
    copy_workspace_file,
    list_workspace_dir,
    patch_workspace_file,
    find_workspace_files,
    grep_workspace,
    get_asset_workspace_path,
)
from tools.project_workspace import (
    save_requirement_document,
    load_requirement_document,
)
from tools.requirement_items import list_requirement_items, map_requirement_items
from tools.interview_completion import complete_interview, check_interview_handoff
from tools.acxd_flow_spec import (
    ACXD_INTERVIEW_TOOLS,
    RUNTIME_TARGET_CLASSIC,
    RUNTIME_TARGETS,
    get_runtime_target,
    get_runtime_target_if_set,
    set_runtime_target,
)
# Conversational asset-import tools (replace the old auto-firing importAsset path):
# the orchestrator calls these after acknowledging an upload (and, for images,
# asking the user) to lint + seed an external Contact Flow / AI Prompt into
# modification mode.
from tools.asset_import_tools import import_uploaded_asset_tool, draft_flow_from_image_tool
from tools.streaming_callback import set_session_id as set_streaming_session_id, set_message_index

# Import Sub-Agent tools
from agents import (
    research_agent,
    faq_generator_agent,
    lambda_generator_agent,
    openapi_generator_agent,
    prompt_generator_agent,
    contact_flow_generator_agent,
    infrastructure_generator_agent,
    reviewer_agent,
)

# Import Sub-Agent callback handler setters
from agents.research_agent.agent import set_callback_handler as set_research_callback, clear_session as clear_research_session
from agents.faq_generator.agent import set_callback_handler as set_faq_callback, clear_session as clear_faq_session
from agents.lambda_generator.agent import set_callback_handler as set_lambda_callback
from agents.openapi_generator.agent import set_callback_handler as set_openapi_callback
from agents.prompt_generator.agent import set_callback_handler as set_prompt_callback
from agents.contact_flow_generator.agent import set_callback_handler as set_contact_flow_callback
from agents.infrastructure_generator.agent import set_callback_handler as set_infrastructure_callback
from agents.reviewer_agent.agent import set_callback_handler as set_reviewer_callback

# Prompt hot-reload
try:
    from prompts.prompt_loader import get_system_prompt
except ImportError:
    get_system_prompt = None

# S3 Files context store
from context.s3files_store import S3FilesContextStore
from context.bedrock_messages import fix_messages_for_bedrock, normalize_content_blocks
from context.message_log import get_message_log
from context.generation_progress import update_from_new_messages as _update_generation_progress
from context import task_protection as _task_protection
from context.generation_progress import read_progress as _read_generation_progress
from context.generation_progress import record_tool_completion as _record_tool_completion
from context.generation_progress import detect_phase as _detect_phase
from context.generation_progress import read_phase as _read_phase
from context.generation_progress import interview_handoff_pending as _interview_handoff_pending

# Forward-only phase order used when a sub-agent completion re-detects the phase.
_PHASE_ORDER = {"interview": 0, "generation": 1, "review": 2, "post_generation": 3}
from context.generation_progress import mark_handoff_processed as _mark_handoff_processed
from context.generation_progress import update_phase as _update_phase
from context.generation_progress import get_frontend_progress_state as _get_frontend_progress
from context.generation_progress import (
    get_selected_model as _get_selected_model,
    set_selected_model as _set_selected_model,
    get_selected_effort as _get_selected_effort,
    set_selected_effort as _set_selected_effort,
    get_generation_scope as _get_generation_scope,
    set_generation_scope as _set_generation_scope,
    mark_imported_session as _mark_imported_session,
    get_full_asset_set as _get_full_asset_set,
    FULL_ASSET_SET as _FULL_ASSET_SET,
)
from tools.model_selection import (
    resolve_model_id, build_model_kwargs, validate_model_id, validate_effort, resolve_effort,
)
from tools.session_context import current_selected_model as _current_selected_model
from tools.session_context import current_selected_effort as _current_selected_effort

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("aicc-ecs")
# The dashboard's WebSocket URL carries the Cognito JWT (?token=…) and uvicorn
# logs every connection with the full path: redact it before any handler runs.
try:
    from tools.log_redaction import install_query_token_redaction
    install_query_token_redaction()
except Exception as _redact_err:  # pragma: no cover
    logger.warning(f"query-token log redaction not installed: {_redact_err}")

# ========================================
# Configuration
# ========================================
S3FILES_MOUNT = os.environ.get("S3FILES_MOUNT_PATH", "/mnt/s3")
AWS_REGION = os.environ.get("AWS_REGION", "ap-northeast-2")
ASSETS_BUCKET_NAME = os.environ.get("ASSETS_BUCKET_NAME", "")

# ========================================
# Auto Progress Update Mapping (same as AgentCore)
# ========================================
SUBAGENT_TO_PROGRESS_ID = {
    "infrastructure_generator_agent": "cdk",
    "merge_infrastructure_fragments": "cdk",
    "merge_openapi_fragments": "openapi",
    "lint_cloudformation": "cdk",
    "lint_openapi": "openapi",
    "lambda_generator_agent": "lambda",
    "openapi_generator_agent": "openapi",
    "prompt_generator_agent": "prompt",
    "generate_acxd_application": "acxd_application",
    "contact_flow_generator_agent": "contact_flow",
    "faq_generator_agent": "knowledge_base",
    "reviewer_agent": "review",
}

# ========================================
# Phase-Specific Tool Lists
# ========================================
INTERVIEW_TOOLS = [
    introspect_database,
    save_operation_spec,
    get_operation_spec,
    list_operations,
    update_operation_spec,
    format_operation_summary,
    save_session_flow_config,
    update_session_flow_config,
    get_session_flow_config_tool,
    save_contact_flow_spec,
    get_contact_flow_spec_tool,
    save_infrastructure_spec,
    get_infrastructure_spec_tool,
    infer_missing_tools,
    save_requirement_document,
    load_requirement_document,
    list_requirement_items,
    map_requirement_items,
    # NFS workspace file tools
    read_workspace_file,
    write_workspace_file,
    append_workspace_file,
    copy_workspace_file,
    list_workspace_dir,
    patch_workspace_file,
    find_workspace_files,
    grep_workspace,
    # Sub-agents available during interview
    research_agent,
    # Conversational asset import (uploaded flow JSON/YAML or flow-diagram image)
    import_uploaded_asset_tool,
    draft_flow_from_image_tool,
    # Interview completion signal
    complete_interview,
]

GENERATION_TOOLS = [
    get_operation_spec,
    list_operations,
    get_all_operation_ids,
    get_all_tool_ids,
    get_session_flow_config_tool,
    get_contact_flow_spec_tool,
    get_infrastructure_spec_tool,
    load_requirement_document,
    # NFS workspace file tools
    read_workspace_file,
    write_workspace_file,
    append_workspace_file,
    copy_workspace_file,
    list_workspace_dir,
    patch_workspace_file,
    find_workspace_files,
    grep_workspace,
    # Generation utilities
    stream_fallback_asset,
    merge_infrastructure_fragments,
    merge_openapi_fragments,
    lint_cloudformation,
    lint_openapi,
    lint_lambda,
    lint_contact_flow_asset,
    asset_lookup,
    validate_parameter_consistency,
    # Conversational asset import (uploaded flow JSON/YAML or flow-diagram image).
    # Non-generator tools → kept even for scoped runs.
    import_uploaded_asset_tool,
    draft_flow_from_image_tool,
    # Sub-agents for generation
    lambda_generator_agent,
    openapi_generator_agent,
    prompt_generator_agent,
    contact_flow_generator_agent,
    infrastructure_generator_agent,
    reviewer_agent,
    faq_generator_agent,
    research_agent,
]

# ACXD only (v3.1): the bundle is the ACXD application alone. Everything that
# designs, generates, lints or imports a Classic backend, AI Prompt or Contact
# Flow is withheld in every phase, so the model cannot drift into building one.
ACXD_ONLY_EXCLUDED_TOOLS = [
    introspect_database,
    save_contact_flow_spec,
    get_contact_flow_spec_tool,
    save_infrastructure_spec,
    get_infrastructure_spec_tool,
    stream_fallback_asset,
    merge_infrastructure_fragments,
    merge_openapi_fragments,
    lint_cloudformation,
    lint_openapi,
    lint_lambda,
    lint_contact_flow_asset,
    import_uploaded_asset_tool,
    draft_flow_from_image_tool,
    lambda_generator_agent,
    openapi_generator_agent,
    prompt_generator_agent,
    contact_flow_generator_agent,
    infrastructure_generator_agent,
]


def _without_acxd_only_excluded(tools: list) -> list:
    return [tool for tool in tools if not any(tool is excluded for excluded in ACXD_ONLY_EXCLUDED_TOOLS)]


# Generator sub-agent tool → the progress asset id it produces. Used to trim
# out-of-scope generators for single-segment runs.
_GENERATOR_TOOL_TO_ASSET = {
    infrastructure_generator_agent: "cdk",
    lambda_generator_agent: "lambda",
    openapi_generator_agent: "openapi",
    prompt_generator_agent: "prompt",
    contact_flow_generator_agent: "contact_flow",
    faq_generator_agent: "knowledge_base",
}


def _normalize_runtime_target(value: Any) -> str:
    """Return a supported target; missing or invalid client values stay Classic."""
    return value if value in RUNTIME_TARGETS else RUNTIME_TARGET_CLASSIC


def _full_asset_set_for_runtime(runtime_target: str) -> set[str]:
    """Keep tool trimming aligned with the target-specific progress asset id."""
    if runtime_target == "acxd_only":
        return {"acxd_application", "knowledge_base"}
    if runtime_target == "acxd":
        return (set(_FULL_ASSET_SET) - {"prompt"}) | {"acxd_application"}
    return set(_FULL_ASSET_SET)


def _load_acxd_application_tool():
    """Load Task B's generator lazily so Classic startup never depends on it."""
    try:
        from tools.acxd_application_generator import generate_acxd_application
        return generate_acxd_application
    except ImportError as exc:
        logger.warning("[acxd] application generator unavailable: %s", exc)
        return None


def _load_acxd_kb_refresh_tool():
    try:
        from tools.acxd_application_generator import refresh_acxd_knowledge_base_tool
        return refresh_acxd_knowledge_base_tool
    except ImportError as exc:
        logger.warning("[acxd] knowledge base refresh tool unavailable: %s", exc)
        return None


def _load_deterministic_repairs(is_acxd: bool, acxd_only: bool = False) -> list:
    """Deterministic repairs for review findings (no LLM patching): OpenAPI
    re-projection for both targets, slot type rebuild for ACXD. ACXD only has no
    OpenAPI to re-project (and must not grow one)."""
    tools_out: list = []
    try:
        from tools.deterministic_repairs import (
            enforce_openapi_contract_tool,
            rebuild_acxd_slot_types_tool,
            remove_duplicate_asset_copies_tool,
        )
        if not acxd_only:
            tools_out.append(enforce_openapi_contract_tool)
        if is_acxd:
            tools_out.append(rebuild_acxd_slot_types_tool)
            tools_out.append(remove_duplicate_asset_copies_tool)
    except ImportError as exc:
        logger.warning("[repairs] deterministic repair tools unavailable: %s", exc)
    return tools_out


def _load_acxd_asset_patcher():
    """Load the ACXD patch-only tool without making a missing optional module fatal."""
    try:
        from tools.acxd_asset_patcher import patch_acxd_asset
        return patch_acxd_asset
    except ImportError as exc:
        logger.warning("[acxd] asset patcher unavailable: %s", exc)
        return None


def get_tools_for_phase(
    phase: str,
    scope: Optional[list] = None,
    runtime_target: str = RUNTIME_TARGET_CLASSIC,
) -> list:
    """Return target-aware tools for a phase and optional generated-asset scope.

    ACXD retains the Classic interview and backend generators but augments the
    interview with ACXD flow-design tools. In generation it replaces the Classic
    prompt generator with Task B's ACXD application generator and exposes only the
    patch-only ACXD asset editor for modifications.

    ACXD only (v3.1) keeps the same ACXD tools and withholds every Classic
    backend / Contact Flow / AI Prompt tool (``ACXD_ONLY_EXCLUDED_TOOLS``).
    """
    runtime_target = _normalize_runtime_target(runtime_target)
    acxd_only = runtime_target == "acxd_only"
    is_acxd = runtime_target in ("acxd", "acxd_only")
    if phase == "interview":
        if acxd_only:
            return _without_acxd_only_excluded(INTERVIEW_TOOLS) + ACXD_INTERVIEW_TOOLS
        return INTERVIEW_TOOLS + ACXD_INTERVIEW_TOOLS if is_acxd else INTERVIEW_TOOLS

    scope_set = set(scope) if scope else set()
    if is_acxd and "prompt" in scope_set:
        scope_set.discard("prompt")
        scope_set.add("acxd_application")
    full_asset_set = _full_asset_set_for_runtime(runtime_target)
    is_full_build = not scope_set or scope_set >= full_asset_set

    # The Classic prompt generator is deliberately absent for ACXD. All other
    # Classic generators continue to produce the backend and Contact Flow assets
    # — except for ACXD only, which builds none of them.
    generation_tools = [
        tool for tool in GENERATION_TOOLS
        if not (is_acxd and tool is prompt_generator_agent)
    ]
    if acxd_only:
        generation_tools = _without_acxd_only_excluded(generation_tools)

    if not is_full_build:
        generation_tools = [
            tool for tool in generation_tools
            if (_GENERATOR_TOOL_TO_ASSET.get(tool) is None
                or _GENERATOR_TOOL_TO_ASSET[tool] in scope_set)
        ]

    generation_tools = generation_tools + _load_deterministic_repairs(is_acxd, acxd_only)
    # The gates validate assets AGAINST the OperationSpec (D1–D8, parity, D9-4),
    # so a wrong FieldSpec (live: a mangled regex) can only be corrected at the
    # source — editing the asset to match a wrong spec is exactly what the gates
    # forbid. And a NEW operation discovered after the interview (live: a
    # call-outcome logger the backend needed) must become a spec BEFORE any
    # asset exists for it, otherwise no gate ever checks it (the SPEC:* gate now
    # blocks such orphans). Both targets get the spec editor and the registrar.
    for spec_tool in (update_operation_spec, save_operation_spec):
        if spec_tool not in generation_tools:
            generation_tools.append(spec_tool)
    # The session flow config is a source too (session tools, persona, the
    # no-response messages). Live (2026-09-20): a session tool the customer
    # excluded from the PoC kept the count gate red, and corrupted Korean in the
    # retry message could not be fixed, because after the interview the only
    # session-config tool left was the read-only getter.
    if update_session_flow_config not in generation_tools:
        generation_tools.append(update_session_flow_config)
    # The requirement ledger stays readable (and mappable) after the interview:
    # a modification request is checked against the document, not memory.
    for ledger_tool in (list_requirement_items, map_requirement_items):
        if ledger_tool not in generation_tools:
            generation_tools.append(ledger_tool)
    if not is_acxd:
        return generation_tools

    application_tool = _load_acxd_application_tool()
    if application_tool and (is_full_build or "acxd_application" in scope_set):
        generation_tools.append(application_tool)

    patch_tool = _load_acxd_asset_patcher()
    if patch_tool:
        generation_tools.append(patch_tool)
    kb_tool = _load_acxd_kb_refresh_tool()
    if kb_tool:
        generation_tools.append(kb_tool)
    # Spec-level modification requests after the interview (a flow step
    # re-designed, a guardrail added) go through the same ACXD spec tools the
    # interview used, then generate_acxd_application re-runs — just as the
    # Classic OperationSpec tools stay available during generation.
    for tool in ACXD_INTERVIEW_TOOLS:
        if tool not in generation_tools:
            generation_tools.append(tool)
    return generation_tools


# ========================================
# FastAPI Application
# ========================================
app = FastAPI(title="AICC Builder ECS", version="2.0.0")

# ========================================
# Session & Connection Tracking
# ========================================
session_store: Dict[str, Dict[str, Any]] = {}
_active_ws_connections: set = set()
_context_store = S3FilesContextStore(S3FILES_MOUNT)

# ========================================
# Background Task Registry
# ========================================
# Tracks running agent tasks per session so they survive WebSocket disconnects.
# Key: session_id, Value: {"task": asyncio.Task, "ws_ref": WebSocket|None, "started_at": float}
_background_tasks: Dict[str, Dict[str, Any]] = {}
_background_tasks_lock: Optional[asyncio.Lock] = None  # created in startup()

# CloudWatch metric publishing
_cw_client = None

def _get_cw_client():
    global _cw_client
    if _cw_client is None:
        import boto3
        _cw_client = boto3.client("cloudwatch", region_name=AWS_REGION)
    return _cw_client

async def publish_ws_metric():
    """Publish ActiveWebSocketConnections metric for auto-scaling."""
    try:
        cw = _get_cw_client()
        cw.put_metric_data(
            Namespace="AiccBuilder/ECS",
            MetricData=[{
                "MetricName": "ActiveWebSocketConnections",
                "Value": len(_active_ws_connections),
                "Unit": "Count",
            }],
        )
    except Exception as e:
        logger.warning(f"CloudWatch metric publish failed: {e}")

# Background metric publisher
_metric_task: Optional[asyncio.Task] = None

async def _metric_publisher():
    while True:
        await publish_ws_metric()
        await asyncio.sleep(60)

def _resolve_contact_flow_kb_id() -> None:
    """Resolve CONTACT_FLOW_KB_ID for the Contact Flow RAG at startup.

    Precedence: an explicit CONTACT_FLOW_KB_ID env wins. Otherwise, if the infra
    published the id to SSM (CONTACT_FLOW_KB_ID_SSM_PARAM names the parameter),
    fetch it and set CONTACT_FLOW_KB_ID so the contact_flow_generator's RAG turns
    on. Absent/failed lookup leaves RAG off — the generator degrades gracefully.
    """
    if os.environ.get("CONTACT_FLOW_KB_ID"):
        return
    param_name = os.environ.get("CONTACT_FLOW_KB_ID_SSM_PARAM")
    if not param_name:
        logger.info("[startup] Contact Flow RAG: no KB id configured (CONTACT_FLOW_KB_ID / _SSM_PARAM unset) — RAG off")
        return
    try:
        import boto3
        ssm = boto3.client("ssm", region_name=AWS_REGION)
        val = ssm.get_parameter(Name=param_name).get("Parameter", {}).get("Value", "").strip()
        if val:
            os.environ["CONTACT_FLOW_KB_ID"] = val
            logger.info(f"[startup] Contact Flow RAG enabled — resolved KB id from SSM {param_name}")
        else:
            logger.warning(f"[startup] Contact Flow RAG: SSM {param_name} empty — RAG off")
    except Exception as e:
        logger.warning(f"[startup] Contact Flow RAG: could not resolve KB id from SSM {param_name}: {e} — RAG off")


@app.on_event("startup")
async def startup():
    global _metric_task, _background_tasks_lock
    _background_tasks_lock = asyncio.Lock()
    _metric_task = asyncio.create_task(_metric_publisher())
    _resolve_contact_flow_kb_id()
    storage_ok = _ensure_storage_root(S3FILES_MOUNT)
    logger.info(
        "AICC Builder ECS started. S3FILES_MOUNT=%s exists=%s is_mount=%s, REGION=%s",
        S3FILES_MOUNT, storage_ok, os.path.ismount(S3FILES_MOUNT), AWS_REGION,
    )
    if storage_ok and not os.path.ismount(S3FILES_MOUNT):
        logger.warning(
            "[storage] %s is a plain directory, not a mounted volume — files written here are "
            "local to this task; sessions rely on the S3 dual-write + hydration path.",
            S3FILES_MOUNT,
        )

@app.on_event("shutdown")
async def shutdown():
    if _metric_task:
        _metric_task.cancel()
    await _graceful_shutdown()

# ========================================
# SIGTERM Graceful Shutdown
# ========================================
async def _graceful_shutdown():
    """Flush active sessions to S3 Files and close WebSocket connections."""
    logger.info(f"Graceful shutdown: flushing {len(session_store)} sessions, closing {len(_active_ws_connections)} WS connections")

    for session_id, session in session_store.items():
        try:
            # Save conversation history to NFS
            history = session.get("conversation_history", [])
            if history:
                _context_store.save_conversation_history(session_id, history)
            # Save session context
            ctx = _context_store.get_session(session_id)
            if ctx:
                _context_store.save_session(ctx)
            logger.info(f"Flushed session {session_id}")
        except Exception as e:
            logger.error(f"Failed to flush session {session_id}: {e}")

# Set on SIGTERM so a turn cancelled by the stop is reported as a server
# restart rather than as the user's own cancel.
_shutting_down = threading.Event()


def _sigterm_handler(signum, frame):
    logger.info("SIGTERM received, initiating graceful shutdown")
    _shutting_down.set()
    loop = asyncio.get_event_loop()
    loop.create_task(_graceful_shutdown())

signal.signal(signal.SIGTERM, _sigterm_handler)

# ========================================
# Cognito JWT Validation
# ========================================
_jwks_cache = None

async def validate_cognito_token(token: str) -> Optional[Dict]:
    """Validate Cognito JWT token. Returns claims dict or None."""
    if not token:
        return None

    user_pool_id = os.environ.get("USER_POOL_ID", "")
    if not user_pool_id:
        # If no user pool configured, skip validation (local dev)
        logger.warning("USER_POOL_ID not set, skipping JWT validation")
        return {"sub": "local-dev"}

    try:
        from jose import jwt, JWTError
        import urllib.request

        # A Cognito user pool lives in the region encoded as its ID prefix
        # (e.g. "ap-northeast-1_xxxx"). Derive the JWKS/issuer region from the
        # pool ID itself — NOT from AWS_REGION — so a cross-region pool (or a
        # region migration) can't point the JWKS fetch at the wrong region and
        # 404. Fall back to AWS_REGION if the ID has no parseable prefix.
        pool_region = user_pool_id.split("_", 1)[0] if "_" in user_pool_id else AWS_REGION
        issuer = f"https://cognito-idp.{pool_region}.amazonaws.com/{user_pool_id}"

        global _jwks_cache
        if _jwks_cache is None:
            jwks_url = f"{issuer}/.well-known/jwks.json"
            with urllib.request.urlopen(jwks_url, timeout=5) as resp:
                _jwks_cache = json.loads(resp.read())

        # Decode without verification first to get kid
        unverified = jwt.get_unverified_header(token)
        kid = unverified.get("kid")

        # Find matching key
        key = None
        for k in _jwks_cache.get("keys", []):
            if k.get("kid") == kid:
                key = k
                break

        if not key:
            logger.warning("JWT kid not found in JWKS")
            return None

        claims = jwt.decode(
            token,
            key,
            algorithms=["RS256"],
            audience=os.environ.get("USER_POOL_CLIENT_ID", ""),
            issuer=issuer,
        )
        return claims
    except Exception as e:
        logger.warning(f"JWT validation failed: {e}")
        return None

# ========================================
# Model Configuration (same as AgentCore)
# ========================================
# Output token budget for the ORCHESTRATOR.
#
# ⚠️ This MUST be set explicitly. Strands omits `maxTokens` from
# `inferenceConfig` when `max_tokens` is None, and Bedrock's default in that
# case is only **4096** output tokens (verified live against
# global.anthropic.claude-opus-4-8 in ap-northeast-2: omitting maxTokens with a
# long-output prompt returns stopReason=max_tokens at outputTokens=4096).
#
# 4096 is far too small for the orchestrator: a single `save_operation_spec`
# toolUse payload can exceed it, and an interview turn that saves several specs
# is truncated mid-toolUse. Strands then replaces EVERY toolUse in that turn
# with "tool use was incomplete due to maximum token limits being reached",
# so the saves never register in history and the agent asks to save again —
# the repeated-spec-saving loop.
#
# 128000 is the hard model ceiling (Bedrock rejects 128001 with "exceeds the
# model limit of 128000") for Opus 4.6/4.7/4.8/5. Sub-agents in
# `agents/agent_pool.py` already use 128000; the orchestrator emits chat text
# plus tool inputs rather than whole files, so 64000 gives ~16x headroom over
# the old effective budget while keeping a sane cutoff.
ORCHESTRATOR_MAX_TOKENS = min(
    int(os.environ.get("ORCHESTRATOR_MAX_TOKENS", "64000")), 128000
)


def get_model_config(model_id: Optional[str] = None):
    # Orchestrator model follows the per-request/persisted selection.
    # No temperature is passed (orchestrator never set one), so the
    # 4.6-vs-4.7/4.8 branch in build_model_kwargs is a no-op here, but we
    # still route through the helper for consistency.
    model_id = model_id or resolve_model_id()
    kwargs = build_model_kwargs(
        model_id,
        region_name=AWS_REGION,
        max_tokens=ORCHESTRATOR_MAX_TOKENS,
        boto_client_config=BotocoreConfig(
            read_timeout=300,
            retries={"max_attempts": 3, "mode": "adaptive"},
        ),
    )
    return SafeBedrockModel(**kwargs)


class SafeBedrockModel(BedrockModel):
    """Layer 4 defense: sanitize messages right before Bedrock API call.

    Strands SDK manages agent.messages during active conversation and may
    inject toolResult blocks that mismatch with toolUse blocks.  This wrapper
    intercepts _format_request (the INTERNAL method called by _stream) to fix
    pairing issues just before the wire call.

    NOTE: The SDK calls self._format_request() (underscore prefix), NOT the
    public format_request().  We must override _format_request to ensure our
    sanitization actually runs.
    """

    def format_request(self, messages, *args, **kwargs):
        """strands >= 1.5x builds the request through the PUBLIC format_request
        (``_stream`` calls ``self.format_request(...)``), so the ``_format_request``
        override below never ran there — the sanitizer was dead code and a
        trailing assistant message reached Bedrock as prefill. Sanitize here and
        delegate with the caller's exact positional/keyword shape."""
        messages = self._fix_messages_for_bedrock(messages)
        return super().format_request(messages, *args, **kwargs)

    def _format_request(self, messages, tool_specs=None, system_prompt_content=None, tool_choice=None):
        """Override internal _format_request to sanitize messages before Bedrock API call."""
        messages = self._fix_messages_for_bedrock(messages)
        return super()._format_request(messages, tool_specs=tool_specs, system_prompt_content=system_prompt_content, tool_choice=tool_choice)

    @staticmethod
    def _fix_messages_for_bedrock(messages: list) -> list:
        """Sanitize messages for Bedrock (rules live in context.bedrock_messages)."""
        return fix_messages_for_bedrock(messages)

# ========================================
# Session Management
# ========================================
def get_or_create_session(session_id: str) -> Dict[str, Any]:
    """Get or create session, restoring from NFS if available."""
    if session_id in session_store:
        session_store[session_id]["last_active"] = datetime.utcnow().isoformat()
        return session_store[session_id]

    # On (re)create, rehydrate the persisted model selection so a restored
    # session uses its chosen model rather than the bare default. Set the
    # ContextVar BEFORE get_model_config() so resolve_model_id() picks it up.
    try:
        persisted_model = _get_selected_model(session_id)
        if persisted_model and validate_model_id(persisted_model):
            _current_selected_model.set(persisted_model)
        persisted_effort = validate_effort(_get_selected_effort(session_id))
        if persisted_effort:
            _current_selected_effort.set(persisted_effort)
    except Exception as _model_err:
        logger.warning(f"[session] model rehydrate failed for {session_id}: {_model_err}")

    model = get_model_config()

    # Use hot-reloaded prompt if available
    system_prompt = SYSTEM_PROMPT
    if get_system_prompt is not None:
        try:
            reloaded = get_system_prompt()
            if reloaded:
                system_prompt = reloaded
        except Exception:
            pass

    # Determine phase and fixed runtime target before selecting tools.
    initial_phase = _detect_phase(session_id)
    runtime_target = _normalize_runtime_target(get_runtime_target(session_id))
    tools = get_tools_for_phase(initial_phase, runtime_target=runtime_target)

    agent = Agent(
        model=model,
        system_prompt=system_prompt,
        tools=tools,
    )

    # Restore conversation history from NFS
    conversation_history = []
    try:
        restored = _context_store.load_conversation_history(session_id)
        if restored:
            conversation_history = _validate_tool_pairs(restored)
            logger.info(f"Restored {len(conversation_history)} messages for session {session_id}")
    except Exception as e:
        logger.warning(f"History restore failed for {session_id}: {e}")

    session_store[session_id] = {
        "agent": agent,
        "model": model,
        "selected_model_id": resolve_model_id(),
        "selected_effort": resolve_effort(),
        "tools": tools,
        "conversation_history": conversation_history,
        "session_data": {},
        "runtime_target": runtime_target,
        "_runtime_target_seeded": False,
        "document_mode": False,
        "uploaded_document": None,
        "created_at": datetime.utcnow().isoformat(),
        "last_active": datetime.utcnow().isoformat(),
    }

    logger.info(f"Session created: {session_id}")
    return session_store[session_id]

def summarize_response_for_history(response_text: str, max_length: int = 2000) -> str:
    """Summarize response for history storage."""
    if len(response_text) <= max_length:
        return response_text
    return response_text[:max_length] + f"\n... [truncated from {len(response_text)} chars]"


# ========================================
# Conversation History — Full Strands Format
# ========================================
MAX_HISTORY_MESSAGES = 60  # 30 turns (user + assistant)
MAX_TOOL_RESULT_LENGTH = 2500  # Truncate large tool results (kept readable: the model re-reads them every turn)
MAX_TOOL_INPUT_LENGTH = 2500   # Shrink large tool inputs, shape preserved (see _truncate_tool_payload)


def _extract_new_messages(all_messages: list, prev_count: int) -> list:
    """Extract new messages added by streaming_agent beyond what we loaded from history.

    Strands Agent stores messages as:
      [{"role": "user"/"assistant", "content": [ContentBlock, ...]}]

    ContentBlock can be: {"text": "..."}, {"toolUse": {...}}, {"toolResult": {...}},
    {"image": {...}}, {"reasoningContent": {...}}, etc.

    We keep toolUse/toolResult blocks but truncate large payloads to manage storage size.
    We strip binary content (images, documents) to avoid bloating history.
    """
    new_messages = all_messages[prev_count:]
    sanitized = []
    for msg in new_messages:
        role = msg.get("role")
        content = msg.get("content")
        if not role or not isinstance(content, list):
            continue
        clean_blocks = []
        for block in content:
            if not isinstance(block, dict):
                continue
            if "text" in block:
                # Keep text blocks, truncate if very long
                text = block["text"]
                if len(text) > 3000:
                    text = text[:3000] + f"\n... [truncated from {len(block['text'])} chars]"
                clean_blocks.append({"text": text})
            elif "toolUse" in block:
                # Keep toolUse but truncate large inputs
                tu = block["toolUse"]
                clean_tu = {
                    "name": tu.get("name", ""),
                    "toolUseId": tu.get("toolUseId", ""),
                    "input": _truncate_tool_payload(tu.get("input"), MAX_TOOL_INPUT_LENGTH),
                }
                clean_blocks.append({"toolUse": clean_tu})
            elif "toolResult" in block:
                # Keep toolResult but truncate large results
                tr = block["toolResult"]
                clean_content = []
                for rc in (tr.get("content") or []):
                    if isinstance(rc, dict):
                        if "text" in rc:
                            text = rc["text"]
                            if len(text) > MAX_TOOL_RESULT_LENGTH:
                                text = text[:MAX_TOOL_RESULT_LENGTH] + "... [truncated]"
                            clean_content.append({"text": text})
                        elif "json" in rc:
                            json_str = json.dumps(rc["json"], ensure_ascii=False, default=str)
                            if len(json_str) > MAX_TOOL_RESULT_LENGTH:
                                json_str = json_str[:MAX_TOOL_RESULT_LENGTH] + "... [truncated]"
                            clean_content.append({"text": json_str})
                        # Skip image/document blocks
                clean_tr = {
                    "toolUseId": tr.get("toolUseId", ""),
                    "status": tr.get("status", "success"),
                    "content": clean_content,
                }
                clean_blocks.append({"toolResult": clean_tr})
            # Skip image, document, video, reasoningContent — not needed for memory
        if clean_blocks:
            sanitized.append({"role": role, "content": clean_blocks})

    # Validate: ensure no trailing assistant message with toolUse that lacks
    # a following user message with matching toolResult (partial stream crash).
    if sanitized:
        last = sanitized[-1]
        if last.get("role") == "assistant":
            last_content = last.get("content", [])
            has_tool_use = any(
                isinstance(b, dict) and "toolUse" in b for b in last_content
            )
            if has_tool_use:
                # Trailing assistant with toolUse but no following toolResult.
                # Remove toolUse blocks to prevent mismatch on next turn.
                cleaned = [b for b in last_content if not (isinstance(b, dict) and "toolUse" in b)]
                if cleaned:
                    sanitized[-1] = {"role": "assistant", "content": cleaned}
                else:
                    sanitized.pop()  # remove entirely if only toolUse blocks
                logger.warning("[history] Stripped trailing toolUse from partial stream")

    return sanitized


def _truncate_tool_payload(payload, max_length: int):
    """Shrink a tool input for the stored history WITHOUT changing its shape.

    Live (2026-09-21): inputs over the limit were replaced by
    ``{"_truncated": "<json prefix>... [truncated]"}``. Every turn rebuilds the
    agent from this history, so the model saw all of its earlier plan saves in
    that shape, called `upsert_acxd_flow_plan` with the arguments wrapped in
    `_truncated` (pydantic: flow_id missing), and — unable to read what it had
    saved — saved Flow 2 and Flow 3 again and again. Keys stay; only long values
    are shortened, with the marker inside the value where a copy is harmless.
    """
    if payload is None:
        return payload
    try:
        s = json.dumps(payload, ensure_ascii=False, default=str)
    except Exception:
        return str(payload)[:max_length]
    if len(s) <= max_length:
        return payload
    return _shrink_value(payload, max_length)


def _shrink_value(value, budget: int):
    """Recursively shorten strings and lists so the JSON stays within ``budget``
    while every key of a dict survives."""
    if isinstance(value, str):
        if len(value) <= budget:
            return value
        keep = max(40, budget - 24)
        return value[:keep] + f"… [{len(value) - keep} more chars]"
    if isinstance(value, dict):
        if not value:
            return value
        per_key = max(80, budget // len(value))
        return {str(k): _shrink_value(v, per_key) for k, v in value.items()}
    if isinstance(value, list):
        kept, used = [], 2
        for item in value:
            piece = json.dumps(item, ensure_ascii=False, default=str)
            if used + len(piece) > budget and kept:
                kept.append(f"… {len(value) - len(kept)} more item(s)")
                break
            kept.append(_shrink_value(item, max(80, budget - used)) if len(piece) > budget - used else item)
            used += len(piece) + 2
        return kept
    return value


_TRUNCATED_FIELD = re.compile(
    r'"([A-Za-z_][A-Za-z0-9_]*)"\s*:\s*("(?:[^"\\]|\\.)*"|true|false|null|-?\d+(?:\.\d+)?)')


def _repair_truncated_tool_input(payload):
    """Turn a legacy ``{"_truncated": "<json prefix>..."}`` history placeholder back
    into a partial argument dict (the top-level scalar fields the prefix still
    holds), so the model never sees — or copies — the placeholder shape."""
    if not (isinstance(payload, dict) and set(payload.keys()) == {"_truncated"}
            and isinstance(payload.get("_truncated"), str)):
        return payload
    prefix = payload["_truncated"]
    if prefix.endswith("... [truncated]"):
        prefix = prefix[: -len("... [truncated]")]
    try:
        return json.loads(prefix)
    except Exception:
        pass
    repaired: dict = {}
    for m in _TRUNCATED_FIELD.finditer(prefix):
        key, raw = m.group(1), m.group(2)
        if key in repaired:
            continue
        try:
            repaired[key] = json.loads(raw)
        except Exception:
            repaired[key] = raw.strip('"')
    return _shrink_value(repaired, MAX_TOOL_INPUT_LENGTH) if repaired else {}


def _repair_history_tool_inputs(messages: list) -> list:
    """Apply `_repair_truncated_tool_input` to every toolUse in the history."""
    for msg in messages:
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if isinstance(block, dict) and isinstance(block.get("toolUse"), dict):
                tu = block["toolUse"]
                tu["input"] = _repair_truncated_tool_input(tu.get("input"))
    return messages


def _find_safe_cut_index(history: list, desired_start: int) -> int:
    """Find the earliest safe index to start slicing history without
    orphaning toolResult blocks.

    Bedrock Converse API requires every toolResult in a user message to
    have a matching toolUse in the immediately preceding assistant message.
    A naive slice can cut between an assistant (toolUse) and user (toolResult),
    leaving orphaned toolResults.

    Strategy:
    1. Forward scan from desired_start, skipping messages with toolResult.
    2. Ensure cut point starts with a user-role message (role alternation).
    3. Skip toolResult-only user messages (they need a preceding assistant).
    """
    if desired_start <= 0:
        return 0
    if desired_start >= len(history):
        return len(history)

    idx = desired_start

    # Forward scan: skip past any toolResult-bearing messages
    while idx < len(history):
        msg = history[idx]
        content = msg.get("content")
        if not isinstance(content, list):
            break  # safe — not a tool message

        has_tool_result = any(
            isinstance(b, dict) and "toolResult" in b for b in content
        )
        if not has_tool_result:
            break  # safe — no orphaned toolResults

        idx += 1

    # Ensure cut point starts with a user-role message
    while idx < len(history):
        msg = history[idx]
        role = msg.get("role")

        if role == "user":
            # Also skip user messages that contain ONLY toolResult blocks
            # (they need a preceding assistant with matching toolUse)
            content = msg.get("content", [])
            if isinstance(content, list):
                non_tool_result = [
                    b for b in content
                    if isinstance(b, dict) and "toolResult" not in b
                ]
                if non_tool_result:
                    break  # Good: user message with real content
                else:
                    idx += 1  # Skip toolResult-only user message
                    continue
            break
        else:
            # Skip assistant messages at cut boundary
            idx += 1

    return min(idx, len(history))


def _validate_tool_pairs(history: list) -> list:
    """Validate and repair toolUse/toolResult pairing in conversation history.

    Multi-pass approach: builds a new list incrementally so that preceding-message
    lookups always reference already-cleaned data.  Repeats until stable (max 10
    passes) to handle cascading orphans where removing one block invalidates another.
    """
    if not history:
        return history

    MAX_PASSES = 10
    current = [m for m in history if m is not None]

    for pass_num in range(MAX_PASSES):
        changed = False
        new_repaired = []

        for i, msg in enumerate(current):
            if msg is None:
                continue
            content = msg.get("content")
            role = msg.get("role")

            if not isinstance(content, list) or not role:
                new_repaired.append(msg)
                continue

            # --- User messages: validate toolResult against preceding assistant ---
            if role == "user":
                tool_result_ids = {
                    b["toolResult"]["toolUseId"]
                    for b in content
                    if isinstance(b, dict) and "toolResult" in b and b["toolResult"].get("toolUseId")
                }
                if tool_result_ids:
                    # Look at the last message in new_repaired (already cleaned)
                    preceding_tool_use_ids = set()
                    if new_repaired and new_repaired[-1].get("role") == "assistant":
                        prev_content = new_repaired[-1].get("content", [])
                        if isinstance(prev_content, list):
                            preceding_tool_use_ids = {
                                b["toolUse"]["toolUseId"]
                                for b in prev_content
                                if isinstance(b, dict) and "toolUse" in b and b["toolUse"].get("toolUseId")
                            }

                    orphaned = tool_result_ids - preceding_tool_use_ids
                    if orphaned:
                        logger.warning(
                            f"[history-repair] Pass {pass_num}: removing {len(orphaned)} "
                            f"orphaned toolResult blocks at index {i}"
                        )
                        cleaned_blocks = [
                            b for b in content
                            if not (isinstance(b, dict) and "toolResult" in b
                                    and b["toolResult"].get("toolUseId") in orphaned)
                        ]
                        changed = True
                        if cleaned_blocks:
                            new_repaired.append({"role": role, "content": cleaned_blocks})
                        # else: drop empty message entirely
                        continue

                new_repaired.append(msg)

            # --- Assistant messages: validate toolUse against following user ---
            elif role == "assistant":
                tool_use_ids = {
                    b["toolUse"]["toolUseId"]
                    for b in content
                    if isinstance(b, dict) and "toolUse" in b and b["toolUse"].get("toolUseId")
                }
                if tool_use_ids:
                    # Look ahead in *current* (not yet processed) for the next user
                    following_tool_result_ids = set()
                    if i + 1 < len(current) and current[i + 1] is not None:
                        next_msg = current[i + 1]
                        if next_msg.get("role") == "user":
                            next_content = next_msg.get("content", [])
                            if isinstance(next_content, list):
                                following_tool_result_ids = {
                                    b["toolResult"]["toolUseId"]
                                    for b in next_content
                                    if isinstance(b, dict) and "toolResult" in b
                                    and b["toolResult"].get("toolUseId")
                                }

                    orphaned = tool_use_ids - following_tool_result_ids
                    if orphaned:
                        logger.warning(
                            f"[history-repair] Pass {pass_num}: removing {len(orphaned)} "
                            f"orphaned toolUse blocks at index {i}"
                        )
                        cleaned_blocks = [
                            b for b in content
                            if not (isinstance(b, dict) and "toolUse" in b
                                    and b["toolUse"].get("toolUseId") in orphaned)
                        ]
                        changed = True
                        if cleaned_blocks:
                            new_repaired.append({"role": role, "content": cleaned_blocks})
                        # else: drop empty message entirely
                        continue

                new_repaired.append(msg)
            else:
                new_repaired.append(msg)

        current = new_repaired

        if not changed:
            break  # Stable — no more orphans to clean

    if pass_num > 0 and changed:
        logger.info(f"[history-repair] Completed {pass_num + 1} passes to stabilize tool pairs")

    return current


def _prune_conversation_history(history: list, max_messages: int = MAX_HISTORY_MESSAGES) -> list:
    """Prune conversation history to fit within size limits.

    For older messages (beyond the most recent 20), summarize tool blocks
    to reduce size while preserving the fact that tools were called.

    IMPORTANT: The cut boundary respects toolUse/toolResult pairing to
    prevent Bedrock ConverseStream validation errors.
    """
    if len(history) <= max_messages:
        return _validate_tool_pairs(history)

    # Find a safe cut boundary that doesn't orphan toolResult blocks
    desired_start = len(history) - max_messages
    safe_start = _find_safe_cut_index(history, desired_start)
    pruned = history[safe_start:]

    # For older half of messages, compress tool blocks
    compress_boundary = len(pruned) // 2
    for i in range(compress_boundary):
        msg = pruned[i]
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        compressed_blocks = []
        for block in content:
            if not isinstance(block, dict):
                continue
            if "text" in block:
                # Keep text but truncate aggressively for old messages
                text = block["text"]
                if len(text) > 500:
                    text = text[:500] + "... [truncated]"
                compressed_blocks.append({"text": text})
            elif "toolUse" in block:
                tu = block["toolUse"]
                # Keep only tool name and ID, drop input
                compressed_blocks.append({"toolUse": {
                    "name": tu.get("name", ""),
                    "toolUseId": tu.get("toolUseId", ""),
                    "input": {},
                }})
            elif "toolResult" in block:
                tr = block["toolResult"]
                # Keep only status and ID, drop content
                compressed_blocks.append({"toolResult": {
                    "toolUseId": tr.get("toolUseId", ""),
                    "status": tr.get("status", "success"),
                    "content": [{"text": "(previous result)"}],
                }})
        if compressed_blocks:
            pruned[i] = {"role": msg["role"], "content": compressed_blocks}

    # Final validation: ensure no orphaned pairs slipped through
    return _validate_tool_pairs(pruned)


def _sanitize_messages_for_agent(messages: list) -> list:
    """Layer 3 defense: final sanitization before passing messages to Strands Agent.

    Applied after building strands_messages from conversation history, right before
    creating the streaming Agent.  Fixes:
    0. Content blocks that are not dicts (a bare string where a content list belongs)
    1. First message must be user role
    2. Consecutive same-role messages merged (role alternation)
    3. toolUse/toolResult pair validation
    4. Trailing assistant orphaned toolUse removal
    5. toolResult count <= preceding toolUse count (the core Bedrock error condition)
    """
    if not messages:
        return messages

    sanitized = []

    # 0. Coerce malformed content blocks, then filter out system-role messages
    #    (Bedrock only accepts user/assistant)
    messages = normalize_content_blocks(messages)
    messages = [m for m in messages if m.get("role") in ("user", "assistant")]
    if not messages:
        return []

    # 1. Drop leading non-user messages
    start = 0
    while start < len(messages) and messages[start].get("role") != "user":
        logger.warning(f"[sanitize] Dropping leading {messages[start].get('role')} message")
        start += 1
    if start >= len(messages):
        return []

    # 2. Merge consecutive same-role messages (enforce alternation)
    sanitized = [messages[start]]
    for msg in messages[start + 1:]:
        role = msg.get("role")
        content = msg.get("content")
        if not role:
            continue

        if role == sanitized[-1].get("role"):
            # Merge content blocks
            prev_content = sanitized[-1].get("content", [])
            curr_content = content if isinstance(content, list) else [{"text": str(content)}]
            if isinstance(prev_content, list):
                sanitized[-1] = {"role": role, "content": prev_content + curr_content}
            else:
                # prev was string, curr may be list
                merged_content = [{"text": str(prev_content)}] + curr_content
                sanitized[-1] = {"role": role, "content": merged_content}
            logger.warning(f"[sanitize] Merged consecutive {role} messages")
        else:
            sanitized.append(msg)

    # 3. Validate tool pairs
    sanitized = _validate_tool_pairs(sanitized)

    # 4. Remove orphaned toolUse from last assistant (no following toolResult)
    if sanitized and sanitized[-1].get("role") == "assistant":
        last_content = sanitized[-1].get("content", [])
        if isinstance(last_content, list):
            has_tool_use = any(isinstance(b, dict) and "toolUse" in b for b in last_content)
            if has_tool_use:
                cleaned = [b for b in last_content if not (isinstance(b, dict) and "toolUse" in b)]
                if cleaned:
                    sanitized[-1] = {"role": "assistant", "content": cleaned}
                else:
                    sanitized.pop()
                logger.warning("[sanitize] Removed trailing orphaned toolUse blocks")

    # 5. Final check: toolResult count <= preceding toolUse count per message
    for i in range(len(sanitized)):
        msg = sanitized[i]
        if msg.get("role") != "user":
            continue
        content = msg.get("content", [])
        if not isinstance(content, list):
            continue

        tool_result_ids = [
            b["toolResult"]["toolUseId"]
            for b in content
            if isinstance(b, dict) and "toolResult" in b and b["toolResult"].get("toolUseId")
        ]
        if not tool_result_ids:
            continue

        # Get preceding assistant toolUse IDs
        preceding_tool_use_ids = set()
        if i > 0 and sanitized[i - 1].get("role") == "assistant":
            prev_content = sanitized[i - 1].get("content", [])
            if isinstance(prev_content, list):
                preceding_tool_use_ids = {
                    b["toolUse"]["toolUseId"]
                    for b in prev_content
                    if isinstance(b, dict) and "toolUse" in b and b["toolUse"].get("toolUseId")
                }

        excess_ids = set(tool_result_ids) - preceding_tool_use_ids
        if excess_ids:
            logger.warning(
                f"[sanitize] toolResult count ({len(tool_result_ids)}) > toolUse count "
                f"({len(preceding_tool_use_ids)}) at msg {i}; removing {len(excess_ids)} excess"
            )
            cleaned_blocks = [
                b for b in content
                if not (isinstance(b, dict) and "toolResult" in b
                        and b["toolResult"].get("toolUseId") in excess_ids)
            ]
            if cleaned_blocks:
                sanitized[i] = {"role": "user", "content": cleaned_blocks}
            else:
                sanitized[i] = {"role": "user", "content": [{"text": "(tool results removed)"}]}

    # Final: remove any empty messages that may have been created
    sanitized = [m for m in sanitized if m and m.get("content")]

    return sanitized


# ========================================
# Interview State — authoritative "what is already saved"
# ========================================
# Session ids are minted by the frontend as `session-<uuid4>` and are the only
# user-controlled value that reaches the filesystem here. Validate against an
# ALLOWLIST rather than stripping bad characters: a blocklist has to anticipate
# every encoding (".." , "%2e%2e", "....//", backslashes, NUL) whereas this
# rejects anything that isn't a plain id outright.
_SAFE_SESSION_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


def _is_safe_session_id(session_id: str) -> bool:
    """True only for ids that look like a real session id."""
    return bool(session_id) and bool(_SAFE_SESSION_ID.match(session_id))


def _session_base_dir(session_id: str) -> Optional[Path]:
    """The on-NFS directory for a session, or None if it isn't there (yet).

    The path is never built by concatenating the caller's string. The id is
    matched against the allowlist and then looked up among the directory entries
    that ACTUALLY exist under <mount>/sessions, and the returned Path comes from
    that listing. So the only reachable values are real children of the sessions
    root — traversal is impossible by construction rather than by
    after-the-fact validation, which also means no user-controlled string ever
    flows into a filesystem path (CodeQL py/path-injection).

    Returns None both for an unsafe id and for a session whose directory doesn't
    exist yet (the first interview turn) — callers treat both as "nothing saved".
    """
    if not _is_safe_session_id(session_id):
        logger.warning("[interview_state] rejected unsafe session id: %r", session_id)
        return None
    sessions_root = Path(S3FILES_MOUNT) / "sessions"
    try:
        for entry in sessions_root.iterdir():
            if entry.name == session_id and entry.is_dir():
                return entry
    except OSError as e:
        logger.warning("[interview_state] cannot list sessions root: %s", e)
    return None


def _read_interview_state(session_id: str) -> Optional[str]:
    """Summarize what the interview has ALREADY persisted, straight off NFS.

    Why this exists: conversation history is pruned (MAX_HISTORY_MESSAGES) and
    tool payloads are truncated (MAX_TOOL_INPUT_LENGTH / MAX_TOOL_RESULT_LENGTH),
    so in a long interview the evidence that a spec was saved falls out of
    context. A max_tokens truncation makes it worse: Strands rewrites the
    toolUse blocks as "incomplete" text, so the record of the save disappears
    entirely. The agent then re-asks "shall I save the specs?" and re-saves the
    same specs in a loop.

    The files on NFS are the ground truth, so read them directly and inject the
    result each turn. Mirrors the `<generation_state>` block that already does
    this for the generation phase.
    """
    # An unsafe id gets nothing at all. A safe id whose directory doesn't exist
    # yet (first turn) still gets the block: the ⏳ lines and the accompanying
    # rules are exactly what's needed while the first specs are being saved.
    if not _is_safe_session_id(session_id):
        logger.warning("[interview_state] rejected unsafe session id: %r", session_id)
        return None
    base = _session_base_dir(session_id)
    lines: list[str] = []

    # Operation specs → assets/specs/{op_id}.json
    try:
        specs_dir = (base / "assets" / "specs") if base is not None else None
        spec_ids = sorted(
            p.stem for p in specs_dir.iterdir()
            if p.is_file() and p.suffix == ".json" and p.stem != "infrastructure_spec"
        ) if specs_dir is not None and specs_dir.is_dir() else []
    except Exception:
        spec_ids = []
    if spec_ids:
        lines.append(f"✅ Operation specs SAVED ({len(spec_ids)}): {', '.join(spec_ids)}")
    else:
        lines.append("⏳ Operation specs: none saved yet")

    # Session-level artifacts → state/*.json
    state_dir = (base / "state") if base is not None else None
    try:
        acxd_only_session = get_runtime_target_if_set(session_id) == "acxd_only"
    except Exception:
        acxd_only_session = False
    for filename, label in (
        ("infrastructure_spec.json", "Infrastructure spec"),
        ("flow_config.json", "Session flow config"),
    ):
        if acxd_only_session and filename == "infrastructure_spec.json":
            # ACXD only: the customer's existing API is the backend, so there is
            # no infrastructure spec to save — a ⏳ line would invite one.
            lines.append("➖ Infrastructure spec: not used (ACXD only; the Data Requests call the "
                         "customer's existing API)")
            continue
        try:
            exists = state_dir is not None and (state_dir / filename).is_file()
        except Exception:
            exists = False
        lines.append(f"{'✅' if exists else '⏳'} {label}: {'SAVED' if exists else 'not saved yet'}")

    # Requirement documents → state/requirements/{doc_type}.txt
    try:
        req_dir = (state_dir / "requirements") if state_dir is not None else None
        docs = sorted(
            p.stem for p in req_dir.iterdir() if p.is_file()
        ) if req_dir is not None and req_dir.is_dir() else []
    except Exception:
        docs = []
    if docs:
        lines.append(f"✅ Requirement documents SAVED: {', '.join(docs)}")
    else:
        lines.append("⏳ Requirement documents: none saved yet")

    # Interview handoff marker (complete_interview already called?)
    try:
        handoff = check_interview_handoff(session_id) is not None
    except Exception:
        handoff = False
    if handoff:
        lines.append("✅ complete_interview: ALREADY CALLED (interview is finished)")

    return "\n".join(lines) if lines else None


# ========================================
# Health Check
# ========================================
@app.get("/live")
async def live():
    """Process liveness for the container health check — independent of the mount."""
    return {"status": "alive"}


def _ensure_storage_root(path: str) -> bool:
    """Make sure the session storage root exists; False when it cannot be created.

    With a real S3 Files volume the directory is mounted before the process
    starts. Without one (observed on dev: the task definition carries the volume
    but no mount point, so `/mnt/s3` is a plain directory) every path under it
    used to be created lazily by the first write — a fresh task had no root at
    all until a session touched it, which is also why a new task briefly
    answered with an empty workspace. Creating it up front makes the root's
    presence a real readiness signal instead of a race.
    """
    try:
        os.makedirs(path, exist_ok=True)
        return os.path.isdir(path)
    except OSError as exc:
        logger.error("[storage] cannot create storage root %s: %s", path, exc)
        return False


@app.get("/ping")
async def ping():
    # ALB target health. The storage root must be usable before traffic is
    # routed here; the diagnostics below are what /api/debug/nfs reports too.
    s3files_mount = os.environ.get("S3FILES_MOUNT_PATH", "/mnt/s3")
    mount_required = os.environ.get("SESSION_STORE_BACKEND", "").lower() == "s3files"
    mount_exists = _ensure_storage_root(s3files_mount) if mount_required else os.path.isdir(s3files_mount)
    ready = mount_exists or not mount_required
    sessions_dir = os.path.join(s3files_mount, "sessions")
    sessions_exists = os.path.isdir(sessions_dir)
    session_count = 0
    if sessions_exists:
        try:
            session_count = len(os.listdir(sessions_dir))
        except OSError:
            session_count = -1

    return JSONResponse(
        content={
            "status": "healthy" if ready else "waiting_for_mount",
            "mode": "ecs",
            "active_sessions": len(session_store),
            "active_ws": len(_active_ws_connections),
            "timestamp": datetime.utcnow().isoformat(),
            "nfs": {
                "mount_path": s3files_mount,
                "mount_exists": mount_exists,
                "sessions_dir_exists": sessions_exists,
                "session_dirs_count": session_count,
            },
        },
        status_code=200 if ready else 503,
    )

# ========================================
# Workspace REST API (for File Explorer)
# ========================================

# Language detection from file extension
_LANG_MAP = {
    ".py": "python", ".js": "javascript", ".ts": "typescript", ".tsx": "typescript",
    ".yaml": "yaml", ".yml": "yaml", ".json": "json", ".md": "markdown",
    ".html": "html", ".css": "css", ".sh": "bash", ".sql": "sql",
    ".xml": "xml", ".txt": "text", ".tf": "hcl", ".java": "java",
    ".csv": "csv", ".tsv": "csv",
    ".docx": "docx", ".pdf": "pdf", ".xlsx": "xlsx",
    ".rb": "ruby", ".go": "go", ".rs": "rust", ".c": "c", ".cpp": "cpp",
    ".h": "c", ".hpp": "cpp", ".r": "r", ".toml": "toml", ".ini": "ini",
    ".env": "text", ".cfg": "text", ".conf": "text", ".log": "text",
}

# Extensions that require binary parsing (not readable as UTF-8 text)
_BINARY_PARSERS = {".docx", ".pdf", ".xlsx"}


def _detect_language(path: str) -> str:
    ext = os.path.splitext(path)[1].lower()
    return _LANG_MAP.get(ext, "text")


def _read_binary_file(file_path: str, ext: str) -> dict:
    """Extract text content from binary document formats."""
    try:
        if ext == ".docx":
            from docx import Document
            doc = Document(file_path)
            paragraphs = [p.text for p in doc.paragraphs if p.text.strip()]
            # Also extract table contents
            for table in doc.tables:
                for row in table.rows:
                    cells = [cell.text.strip() for cell in row.cells]
                    paragraphs.append(" | ".join(cells))
            content = "\n".join(paragraphs)
            return {"success": True, "content": content, "size": len(content)}

        elif ext == ".pdf":
            from PyPDF2 import PdfReader
            reader = PdfReader(file_path)
            pages = []
            for i, page in enumerate(reader.pages):
                text = page.extract_text()
                if text and text.strip():
                    pages.append(f"--- Page {i + 1} ---\n{text.strip()}")
            content = "\n\n".join(pages) if pages else "(No extractable text in PDF)"
            return {"success": True, "content": content, "size": len(content)}

        elif ext == ".xlsx":
            from openpyxl import load_workbook
            wb = load_workbook(file_path, read_only=True, data_only=True)
            sheets_csv = []
            for sheet_name in wb.sheetnames:
                ws = wb[sheet_name]
                rows = []
                for row in ws.iter_rows(values_only=True):
                    cells = [str(c) if c is not None else "" for c in row]
                    rows.append(",".join(f'"{v}"' if "," in v or '"' in v else v for v in cells))
                if rows:
                    header = f"# Sheet: {sheet_name}" if len(wb.sheetnames) > 1 else ""
                    csv_text = "\n".join(rows)
                    sheets_csv.append(f"{header}\n{csv_text}" if header else csv_text)
            wb.close()
            content = "\n\n".join(sheets_csv) if sheets_csv else "(Empty spreadsheet)"
            return {"success": True, "content": content, "size": len(content)}

        return {"success": False, "error": f"Unsupported binary format: {ext}"}
    except ImportError as e:
        logger.warning(f"[workspace-api] Missing parser library for {ext}: {e}")
        return {"success": False, "error": f"Parser not available for {ext} files"}
    except Exception as e:
        logger.error(f"[workspace-api] Failed to parse {ext} file: {e}")
        return {"success": False, "error": f"Failed to parse {ext} file: {str(e)}"}


async def verify_token(authorization: str = Header(default="")):
    """Reusable dependency for JWT validation on REST endpoints."""
    if not os.environ.get("USER_POOL_ID"):
        return {"sub": "local-dev"}
    token = authorization.replace("Bearer ", "") if authorization.startswith("Bearer ") else authorization
    claims = await validate_cognito_token(token)
    if claims is None:
        raise HTTPException(status_code=401, detail="Unauthorized")
    return claims


def _looks_like_cold_workspace(tree: list) -> bool:
    """Detect a session whose NFS view was evicted/never-imported.

    True when the only top-level entry is `context/` (the session always
    rewrites conversation_history.json on every message, so it stays warm
    even when assets/, state/, and specs/ have been evicted).
    """
    if not tree:
        return True
    non_context = [n for n in tree if n.get("name") != "context"]
    if not non_context:
        return True
    # All non-context top-level dirs are empty → assets weren't materialized.
    return all(
        n.get("type") == "dir" and not n.get("children")
        for n in non_context
    )


def _build_tree(directory: str, current_depth: int = 0, max_depth: int = 3) -> list:
    """Recursively build file tree from directory."""
    entries = []
    try:
        with os.scandir(directory) as it:
            for entry in sorted(it, key=lambda e: (not e.is_dir(), e.name)):
                node: Dict[str, Any] = {"name": entry.name, "type": "dir" if entry.is_dir() else "file"}
                if entry.is_file():
                    try:
                        node["size"] = entry.stat().st_size
                    except OSError:
                        node["size"] = 0
                if entry.is_dir() and current_depth < max_depth:
                    node["children"] = _build_tree(entry.path, current_depth + 1, max_depth)
                elif entry.is_dir():
                    node["children"] = []
                entries.append(node)
    except (OSError, PermissionError) as e:
        logger.warning(f"[workspace-api] scandir failed: {e}")
    return entries


@app.get("/api/debug/nfs")
async def debug_nfs(session_id: str = ""):
    """NFS mount diagnostics — no auth required for quick debugging.

    When `session_id` is provided, also returns an AUTHORITATIVE existence
    check for that exact session dir (`session_exists`). Callers MUST prefer
    `session_exists` over membership in `recent_sessions`: the latter is a
    truncated top-10-by-mtime list, so an older-but-valid session is absent
    from it. Treating that absence as "session is dead" wrongly rotates the
    user onto a fresh session and discards completed work.
    """
    s3files_mount = os.environ.get("S3FILES_MOUNT_PATH", "/mnt/s3")
    mount_exists = os.path.isdir(s3files_mount)
    sessions_dir = os.path.join(s3files_mount, "sessions")
    sessions_exists = os.path.isdir(sessions_dir)
    session_count = 0
    session_ids: list = []
    all_dirs: list = []
    if sessions_exists:
        try:
            all_dirs = os.listdir(sessions_dir)
            session_count = len(all_dirs)
            # Show last 10 session dirs (sorted by modification time, newest first)
            full_paths = [(d, os.path.getmtime(os.path.join(sessions_dir, d))) for d in all_dirs]
            full_paths.sort(key=lambda x: x[1], reverse=True)
            session_ids = [d for d, _ in full_paths[:10]]
        except OSError as e:
            session_count = -1
            session_ids = [f"error: {e}"]

    # Authoritative per-session existence check (not bounded by the top-10 list).
    # Path-injection-safe (CodeQL py/path-injection): the user-provided session_id
    # is NEVER used to build a filesystem path. We only test membership against
    # the already-listed directory names (derived solely from the trusted mount).
    session_exists = None
    if session_id:
        session_exists = session_id in all_dirs

    # Check mount contents at root level
    mount_contents: list = []
    if mount_exists:
        try:
            mount_contents = os.listdir(s3files_mount)[:20]
        except OSError:
            mount_contents = ["error listing"]

    return JSONResponse(content={
        "mount_path": s3files_mount,
        "mount_exists": mount_exists,
        "mount_contents": mount_contents,
        "sessions_dir_exists": sessions_exists,
        "session_dirs_count": session_count,
        "recent_sessions": session_ids,
        "queried_session_id": session_id or None,
        "session_exists": session_exists,
    })


@app.get("/api/workspace/{session_id}/tree")
async def get_workspace_tree(
    session_id: str,
    path: str = "",
    depth: int = 6,
    _claims: dict = Depends(verify_token),
):
    """Return recursive file tree for the session workspace."""
    from tools.workspace_file_tools import _get_session_root, _resolve_safe_path, _S3FILES_MOUNT
    from pathlib import Path as _Path

    try:
        if path:
            target = _resolve_safe_path(session_id, path)
        else:
            target = _get_session_root(session_id)

        mount_path = _Path(_S3FILES_MOUNT)
        mount_exists = mount_path.exists()
        sessions_dir = mount_path / "sessions"
        sessions_exists = sessions_dir.exists()

        if not target.exists():
            # Session dir not on NFS — could be cold (lazy-import miss after a
            # task restart). Try hydrating once before giving up.
            if not path:
                try:
                    from tools.s3_asset_storage import hydrate_session_workspace
                    hydrate_session_workspace(session_id)
                except Exception as e:
                    logger.warning(f"[workspace-api] hydrate failed for {session_id}: {e}")

        if not target.exists():
            # Log diagnostic info for debugging NFS mount issues
            mount_contents = "N/A"
            if mount_exists:
                try:
                    mount_contents = str([e.name for e in mount_path.iterdir()])
                except Exception:
                    mount_contents = "error listing"
            logger.warning(
                f"[workspace-api] tree: session dir not found. "
                f"target={target}, mount_exists={mount_exists}, "
                f"sessions_exists={sessions_exists}, "
                f"mount_contents={mount_contents}"
            )
            return JSONResponse({"success": True, "tree": []})

        tree = _build_tree(str(target), max_depth=min(depth, 8))

        # Self-heal: if the FileExplorer is loading a session whose NFS view
        # has been evicted (cache eviction after 30 days, or never imported
        # for files >10MB), copy the durable S3 copies back into the NFS path
        # and rebuild the tree. Only runs at the workspace root, not for
        # sub-path queries.
        if not path and _looks_like_cold_workspace(tree):
            try:
                from tools.s3_asset_storage import hydrate_session_workspace
                hydrate_session_workspace(session_id)
                if target.exists():
                    tree = _build_tree(str(target), max_depth=min(depth, 8))
            except Exception as e:
                logger.warning(f"[workspace-api] hydrate failed for {session_id}: {e}")

        return JSONResponse({"success": True, "tree": tree})
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"[workspace-api] tree error: {e}")
        raise HTTPException(status_code=500, detail="Internal error")


@app.get("/api/workspace/{session_id}/file")
async def get_workspace_file(
    session_id: str,
    path: str = Query(...),
    _claims: dict = Depends(verify_token),
):
    """Return file content from the session workspace."""
    from tools.workspace_file_tools import read_workspace_file as _read_file, _resolve_safe_path

    try:
        ext = os.path.splitext(path)[1].lower()

        # For known binary formats, skip text read and go straight to parser
        if ext in _BINARY_PARSERS:
            resolved = str(_resolve_safe_path(session_id, path))
            result = _read_binary_file(resolved, ext)
            if not result.get("success"):
                raise HTTPException(status_code=422, detail=result.get("error", "Cannot parse file"))
            # xlsx → return as csv language for table rendering
            lang = "csv" if ext == ".xlsx" else _detect_language(path)
            return JSONResponse({
                "success": True,
                "content": result["content"],
                "size": result["size"],
                "language": lang,
            })

        # Standard text read
        result = _read_file(session_id=session_id, path=path)
        if not result.get("success"):
            raise HTTPException(status_code=404, detail=result.get("error", "File not found"))
        return JSONResponse({
            "success": True,
            "content": result["content"],
            "size": result["size"],
            "language": _detect_language(path),
        })
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"[workspace-api] file error: {e}")
        raise HTTPException(status_code=500, detail="Internal error")


# ========================================
# Asset Download REST API (always fresh from S3)
# ========================================
@app.get("/api/assets/{session_id}/download")
async def download_assets(
    session_id: str,
    asset_type: Optional[str] = Query(default=None, description="Filter by asset type; omit or 'all' for full package"),
    iac_format: Optional[str] = Query(default=None, description="cloudformation (default), terraform or cdk"),
    _claims: dict = Depends(verify_token),
):
    """Package session assets directly from S3 (bypasses NFS cache) and return a presigned URL.

    Called on every click so the download always reflects the latest S3 content,
    regardless of NFS cache or cached packageS3Key in the frontend.
    """
    from tools.asset_packager import package_assets_impl

    filter_value = None if not asset_type or asset_type.lower() == "all" else asset_type
    from tools.iac_converter import normalize_iac_format, cached_files_for_download
    fmt = normalize_iac_format(iac_format)
    iac_result = None
    if fmt != "cloudformation" and filter_value is None:
        # The packager never calls the model: the conversion runs as a background
        # job (POST /api/iac/{id}/convert) and the download uses its result.
        iac_result, iac_error = cached_files_for_download(session_id, fmt)
        if iac_error:
            return JSONResponse(status_code=409, content={
                "success": False, "error": iac_error, "problems": [], "iacNotReady": True})
    # Bind the session like the WebSocket loop does. The D9 gate reads the
    # OperationSpecs through the session ContextVar; unbound, it saw an empty
    # spec set and flagged every flow slot as "unknown OperationSpec field"
    # (13 false refusals on a live download).
    from tools.session_context import current_session_id as _dl_sid
    _dl_token = _dl_sid.set(session_id)
    try:
        try:
            from tools.project_workspace import set_workspace_session_id
            from tools.spec_manager import restore_specs_from_workspace
            set_workspace_session_id(session_id)
            restore_specs_from_workspace()
        except Exception as bind_err:
            logger.warning(f"[download] session bind failed for {session_id}: {bind_err}")
        result = package_assets_impl(
            session_id=session_id,
            asset_type_filter=filter_value,
            include_readme=filter_value is None,
            iac_format=fmt,
            iac_result=iac_result,
        )
    finally:
        _dl_sid.reset(_dl_token)
    if not result.get("success"):
        # 409, not 404: CloudFront rewrites 403/404 to the SPA's index.html, so a
        # 404 reached the browser as an HTML page it could not parse. 409 keeps
        # the JSON body (and the D9 problem list) intact for the download UI.
        return JSONResponse(
            status_code=409,
            content={
                "success": False,
                "error": result.get("error", "No assets found"),
                "problems": result.get("problems") or [],
            },
        )
    return JSONResponse({
        "success": True,
        "downloadUrl": result["download_url"],
        "expiresAt": result["expires_at"],
        "s3Key": result["s3_key"],
        "fileCount": result["file_count"],
    })


# ========================================
# Infrastructure-as-code format (Terraform / CDK) — background conversion
# ========================================
def _iac_response(session_id: str, status: dict) -> dict:
    files = status.get("files") or {}
    return {
        "success": status.get("status") != "failed",
        "status": status.get("status"),
        "format": status.get("format"),
        "mode": status.get("mode"),
        "warnings": status.get("warnings") or [],
        "error": status.get("error"),
        "files": [{"path": p, "content": c} for p, c in sorted(files.items())],
    }


@app.post("/api/iac/{session_id}/convert")
async def start_iac_conversion(
    session_id: str,
    format: str = Query(default="terraform", description="terraform or cdk"),
    _claims: dict = Depends(verify_token),
):
    """Start (or join) converting the session's CloudFormation template to the
    chosen format. Returns immediately; poll GET /api/iac/{id}/status."""
    from tools.iac_converter import normalize_iac_format, start_conversion
    from tools.session_context import current_session_id as _iac_sid, current_selected_model as _iac_model
    fmt = normalize_iac_format(format)
    if fmt == "cloudformation":
        return JSONResponse(_iac_response(session_id, {"status": "ready", "format": fmt}))
    # Use the session's own model choice for the conversion, like every agent.
    _tok = _iac_sid.set(session_id)
    _mtok = _iac_model.set(_get_selected_model(session_id) or None)
    try:
        status = await asyncio.to_thread(
            start_conversion, session_id, fmt, _session_project_name_for_iac(session_id))
    finally:
        _iac_model.reset(_mtok)
        _iac_sid.reset(_tok)
    if status.get("status") == "no_template":
        return JSONResponse(status_code=409, content={
            "success": False, "status": "no_template",
            "error": "No infrastructure template has been generated for this session yet."})
    return JSONResponse(_iac_response(session_id, status))


@app.get("/api/iac/{session_id}/status")
async def iac_conversion_status(
    session_id: str,
    format: str = Query(default="terraform", description="terraform or cdk"),
    _claims: dict = Depends(verify_token),
):
    from tools.iac_converter import normalize_iac_format, get_conversion
    status = await asyncio.to_thread(get_conversion, session_id, normalize_iac_format(format))
    return JSONResponse(_iac_response(session_id, status))


def _session_project_name_for_iac(session_id: str) -> str:
    try:
        from tools.asset_packager import _session_project_name
        return _session_project_name(session_id) or "aicc-poc"
    except Exception:
        return "aicc-poc"


# ========================================
# Message Log REST API (for catch-up after reconnect)
# ========================================
@app.get("/api/message-log/{session_id}")
async def get_message_log_endpoint(
    session_id: str,
    after_seq: int = Query(default=0),
    turn_id: Optional[str] = Query(default=None, description="Turn the caller saw after_seq in; a different current turn returns the whole log"),
    _claims: dict = Depends(verify_token),
):
    """Return message log entries after the given sequence number.

    Used by the frontend to catch up on events missed while disconnected.
    """
    try:
        msg_log = get_message_log(S3FILES_MOUNT, session_id)
        entries = msg_log.read_after(after_seq, turn_id=turn_id)

        # Check if a background task is still running for this session
        is_active = False
        async with _background_tasks_lock:
            bg = _background_tasks.get(session_id)
            if bg and not bg["task"].done():
                is_active = True

        return JSONResponse({
            "entries": entries,
            "isAgentActive": is_active,
            "turnId": msg_log.turn_id,
        })
    except Exception as e:
        logger.error(f"[message-log] Error reading log for {session_id}: {e}")
        raise HTTPException(status_code=500, detail="Failed to read message log")


# ========================================
# HTTP Invocations
# ========================================
class InvocationRequest(BaseModel):
    action: str = "chat"
    prompt: Optional[str] = None
    session_id: str = "default"
    document_content: Optional[str] = None

@app.post("/invocations")
async def invoke(request: InvocationRequest):
    session_id = request.session_id
    action = request.action

    try:
        if action == "chat":
            if not request.prompt:
                return JSONResponse({"success": False, "error": "No prompt provided"})
            session = get_or_create_session(session_id)
            agent = session["agent"]
            session["conversation_history"].append({"role": "user", "content": request.prompt})
            result = agent(request.prompt)
            response_text = str(result)
            summarized = summarize_response_for_history(response_text)
            session["conversation_history"].append({"role": "assistant", "content": summarized})
            return JSONResponse({"success": True, "response": response_text, "session_id": session_id})
        elif action == "get_progress":
            if session_id not in session_store:
                return JSONResponse({"success": True, "progress": {"message_count": 0}})
            session = session_store[session_id]
            return JSONResponse({
                "success": True,
                "progress": {
                    "message_count": len(session.get("conversation_history", [])),
                    "document_mode": session.get("document_mode", False),
                },
            })
        else:
            return JSONResponse({"success": False, "error": f"Unknown action: {action}"})
    except Exception as e:
        logger.error(f"Invocation error: {e}\n{traceback.format_exc()}")
        return JSONResponse({"success": False, "error": str(e)})

# ========================================
# WebSocket Safe Send
# ========================================
WS_PAYLOAD_WARN_BYTES = 15_000
WS_PAYLOAD_MAX_BYTES = 32_000

async def safe_send_json(websocket: WebSocket, data: dict) -> bool:
    """Send JSON over WebSocket with payload size defense."""
    try:
        payload = json.dumps(data, ensure_ascii=False)
        payload_len = len(payload.encode("utf-8"))

        if payload_len > WS_PAYLOAD_MAX_BYTES:
            # Truncate content fields
            if "content" in data and isinstance(data["content"], str):
                original_len = len(data["content"])
                excess_ratio = WS_PAYLOAD_MAX_BYTES / payload_len
                trim_target = int(original_len * excess_ratio * 0.9)
                data["content"] = data["content"][:trim_target] + "\n... [truncated]"
            elif "input" in data and isinstance(data["input"], dict):
                for key, val in data["input"].items():
                    if isinstance(val, str) and len(val) > 500:
                        data["input"][key] = val[:200] + f"\n... [{len(val)} chars, truncated]"
            payload = json.dumps(data, ensure_ascii=False)

        await websocket.send_json(data)
        return True
    except WebSocketDisconnect:
        return False
    except Exception:
        return False

# ========================================
# Tool Result Helpers
# ========================================

def _extract_tool_result_text(content_blocks: list) -> str:
    """Extract readable text from Strands ToolResultContent blocks."""
    if not isinstance(content_blocks, list):
        return str(content_blocks) if content_blocks else "(no result)"

    texts = []
    for block in content_blocks:
        if isinstance(block, dict):
            if "text" in block:
                texts.append(block["text"])
            elif "json" in block:
                texts.append(json.dumps(block["json"], ensure_ascii=False, default=str))

    result = "\n".join(texts) if texts else str(content_blocks)

    # Strands wraps dict returns as str(dict) — try to make it more readable
    if result and (result.startswith("{") or result.startswith("\\u007b") or result.startswith("{'") or result.startswith('{"')):
        try:
            import ast
            parsed = ast.literal_eval(result)
            if isinstance(parsed, dict):
                result = _format_tool_result_summary(parsed)
        except (ValueError, SyntaxError):
            pass

    # Truncate
    if len(result) > 1500:
        result = result[:1500] + "..."
    return result


def _format_tool_result_summary(result_dict: dict) -> str:
    """Format tool result dict into a concise, readable summary."""
    parts = []
    if "message" in result_dict:
        parts.append(str(result_dict["message"]))
    if "summary" in result_dict:
        s = result_dict["summary"]
        if isinstance(s, str):
            parts.append(s)
        elif isinstance(s, dict):
            for k, v in list(s.items())[:5]:
                parts.append(f"{k}: {v}")
    if "count" in result_dict:
        parts.append(f"count: {result_dict['count']}")
    if "operation_id" in result_dict:
        parts.append(f"operation: {result_dict['operation_id']}")
    if "text_summary" in result_dict:
        t = str(result_dict["text_summary"])
        parts.append(t[:200] if len(t) > 200 else t)

    if parts:
        return " | ".join(parts[:3])

    return json.dumps(result_dict, ensure_ascii=False, default=str)[:500]


# Folders under assets/{session}/ whose files the right-hand Asset Workspace
# renders as tabs, mapped to the canonical assetType the frontend keys on. Used
# to rehydrate a restored session: persisted assets only ever reached the pane
# via live asset_preview events during generation, so reopening a finished
# project showed an EMPTY Asset Workspace even though every asset is in S3/NFS.
_REHYDRATE_FOLDER_TO_TYPE = {
    "contact_flow": "contact_flow",
    "prompt": "prompt",
    "openapi": "openapi",
    "lambda": "lambda",
    "cloudformation": "cdk",
    "cdk": "cdk",
    "faq": "faq",
    "knowledge-base": "faq",
    "knowledge_base": "faq",
    # ACXD target: the application and its resources live in their own folders
    # (same name as the frontend assetType). Without these, reopening an ACXD
    # session showed every Classic asset but the ACXD Application entry vanished
    # from the right pane whenever the browser's own autosave had missed it.
    # acxd_secret holds placeholders the pane does not render — not replayed.
    "acxd_application": "acxd_application",
    "acxd_flow": "acxd_flow",
    "acxd_slot_type": "acxd_slot_type",
    "acxd_data_request": "acxd_data_request",
    "acxd_guardrail": "acxd_guardrail",
    "acxd_knowledge_base": "acxd_knowledge_base",
    "acxd_context_variable": "acxd_context_variable",
    # NOTE: 'mermaid' is intentionally absent — the Contact Flow diagram is now
    # rendered from the JSON (React Flow), so legacy mermaid assets are not
    # rehydrated.
}
_REHYDRATE_EXT_TO_LANG = {
    ".py": "python", ".js": "javascript", ".ts": "typescript",
    ".json": "json", ".yaml": "yaml", ".yml": "yaml", ".md": "markdown",
}


async def _rehydrate_assets_for_display(websocket: WebSocket, session_id: str) -> int:
    """On session restore, replay persisted assets into the right Asset Workspace.

    Lists the session's assets, and for each one whose folder maps to a
    renderable asset type emits an `asset_preview` (the same event generators
    stream on completion). The frontend's updateAssetPreview dedupes by
    type/op/file, so this is idempotent with any live events. Best-effort: never
    raises into the connect path.
    """
    try:
        from tools.s3_asset_storage import list_session_assets, get_asset_from_s3, get_asset_mtime_ms
        keys = list_session_assets(session_id) or []
        emitted = 0
        seen: set = set()
        for key in keys:
            # key: assets/{session}/{folder}/[op/]{file}
            parts = [p for p in str(key).split("/") if p]
            if len(parts) < 4 or parts[0] != "assets":
                continue
            folder = parts[2]
            c_type = _REHYDRATE_FOLDER_TO_TYPE.get(folder)
            if not c_type:
                continue  # skip specs/state/context/operation_spec/review/etc.
            file_name = parts[-1]
            op_id = parts[3] if len(parts) >= 5 else ""
            dedupe_key = (c_type, op_id, file_name)
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            try:
                content = get_asset_from_s3(key)
            except Exception:
                content = None
            if not content:
                continue
            ext = os.path.splitext(file_name)[1].lower()
            # A package or image is bytes, not a preview: replaying the KB zip
            # rendered "PK\u0003\u0004…" in the chat as a "regenerated" card
            # (dev, 2026-09-25). Its live card already carried the summary.
            if ext in (".zip", ".gz", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".pdf", ".docx", ".xlsx") or (
                    isinstance(content, str) and ("\x00" in content[:4096] or content.startswith("PK\x03\x04"))):
                continue
            language = _REHYDRATE_EXT_TO_LANG.get(ext, "text")
            # File mtime (NFS) / LastModified (S3) in epoch ms — lets the
            # frontend place the replayed preview at its true chronological
            # position instead of defaulting to "now" (= bottom of the chat).
            try:
                created_at = get_asset_mtime_ms(key)
            except Exception:
                created_at = None
            preview_payload = {
                "assetType": c_type,
                "fileName": file_name,
                "operationId": op_id,
                "content": content,
                "language": language,
                "isComplete": True,
                "rehydrated": True,
            }
            if created_at:
                preview_payload["createdAt"] = created_at
            await safe_send_json(websocket, {
                "type": "asset_preview",
                "sessionId": session_id,
                "assetPreview": preview_payload,
            })
            emitted += 1
        if emitted:
            logger.info(f"[WS] Rehydrated {emitted} asset(s) into the Asset Workspace for {session_id}")
        return emitted
    except Exception as e:
        logger.warning(f"[WS] asset rehydrate failed (non-critical) for {session_id}: {e}")
        return 0


# ========================================
# WebSocket Endpoint
# ========================================
@app.websocket("/ws")
async def websocket_handler(
    websocket: WebSocket,
    token: str = Query(default=""),
    sessionId: str = Query(default=""),
):
    """
    WebSocket endpoint for real-time bidirectional streaming.

    Connection: wss://{ALB_DNS}/ws?token={idToken}&sessionId={session_id}
    """
    # Validate Cognito token
    claims = await validate_cognito_token(token)
    if claims is None and os.environ.get("USER_POOL_ID"):
        await websocket.close(code=4001, reason="Unauthorized")
        return

    await websocket.accept()

    session_id = sessionId or f"ws-{id(websocket)}"
    _active_ws_connections.add(session_id)
    logger.info(f"[WS] Connected: {session_id} (active: {len(_active_ws_connections)})")

    # Send connected event (include current phase + NFS progress for frontend restoration)
    _conn_progress = _get_frontend_progress(session_id)
    _conn_payload = {
        "type": "connected",
        "sessionId": session_id,
        "phase": _detect_phase(session_id),
        "progressState": _conn_progress if _conn_progress else None,
    }
    # Echo the runtime target only when this session has one persisted. A fresh
    # session must not push the default at the client: that overwrote the
    # start-screen choice before the user had sent it (seen live on dev).
    _conn_rt = get_runtime_target_if_set(session_id)
    if _conn_rt:
        _conn_payload["runtime_target"] = _conn_rt
    await safe_send_json(websocket, _conn_payload)

    # Check for running background task and reattach WebSocket
    _bg_active = False
    async with _background_tasks_lock:
        bg = _background_tasks.get(session_id)
        if bg and not bg["task"].done():
            _bg_active = True
            logger.info(f"[WS] Reattaching WebSocket to running background task for {session_id}")
            bg["ws_holder"]["ws"] = websocket
            await safe_send_json(websocket, {
                "type": "background_task_active",
                "sessionId": session_id,
                "message": "Agent is still processing your request...",
            })

    # Rehydrate persisted assets into the right Asset Workspace on (re)open.
    # Skip when a generation is mid-flight — it will stream its own live events
    # (and rehydrating now would race the in-progress writes). The frontend
    # dedupes by asset key, so this is safe alongside any later live events.
    if not _bg_active:
        await _rehydrate_assets_for_display(websocket, session_id)

    client_connected = True

    try:
        while True:
            data = await websocket.receive_json()
            action = data.get("action", "sendMessage")

            # Bind the current ContextVar session_id for this WS iteration so
            # every downstream module (spec_manager, streaming_callback, agents,
            # etc.) reads the correct per-session state even before action
            # handlers run set_workspace_session_id().  This is the core of the
            # session-isolation fix for the ECS (single-process) runtime.
            try:
                _sess = session_store.get(session_id, {})
                _eff_sid = (
                    _sess.get("session_data", {}).get("original_session_id", session_id)
                    if isinstance(_sess, dict) else session_id
                )
                from tools.session_context import current_session_id as _current_sid
                _current_sid.set(_eff_sid)
            except Exception as _bind_err:
                logger.warning(f"[WS] session_id bind failed: {_bind_err}")

            # Bind the customer's own words for this message before any handler
            # decorates them (attachment markers): save_requirement_document
            # stores the requirement document from them, not from the model's
            # re-typed copy (e2e 2026-09-25: 13.9 KB document → 7.6 KB raw_input).
            try:
                from tools.session_context import current_user_message_text as _cur_msg
                if action in ("sendMessage", "sendMessageWithAttachments", "sendMessageWithS3Attachments"):
                    _raw_msg = data.get("message")
                    _cur_msg.set(_raw_msg if isinstance(_raw_msg, str) else None)
            except Exception as _msg_err:
                logger.debug(f"[WS] user message bind skipped: {_msg_err}")

            # Bind the selected Bedrock model for this WS iteration so the
            # create_task() context snapshot for background agent runs (and every
            # downstream BedrockModel construction) sees the user's chosen model.
            # Precedence: explicit `model` on this message (validated + persisted)
            # → the session's persisted selection.  Runs for EVERY action.
            try:
                _req_model = validate_model_id(data.get("model"))
                if _req_model:
                    _set_selected_model(_eff_sid, _req_model)
                _current_selected_model.set(_req_model or _get_selected_model(_eff_sid))
                # effort: explicit value persists; explicit "" / "default" clears
                if "effort" in data:
                    _req_effort = validate_effort(data.get("effort"))
                    _set_selected_effort(_eff_sid, _req_effort)
                _current_selected_effort.set(validate_effort(_get_selected_effort(_eff_sid)))
            except Exception as _model_bind_err:
                logger.warning(f"[WS] model bind failed: {_model_bind_err}")

            if action == "sendMessage":
                await handle_send_message_ws(websocket, session_id, data)
            elif action == "sendMessageWithAttachments":
                await handle_send_message_with_attachments_ws(websocket, session_id, data)
            elif action == "sendMessageWithS3Attachments":
                await handle_send_message_with_s3_attachments_ws(websocket, session_id, data)
            elif action == "uploadQuestionnaire":
                await handle_upload_questionnaire_ws(websocket, session_id, data)
            elif action in ("getAssets", "downloadAssets"):
                await handle_get_assets_ws(websocket, session_id)
            elif action == "getProgress":
                await handle_get_progress_ws(websocket, session_id)
            elif action == "injectHistory":
                await handle_inject_history_ws(websocket, session_id, data)
            elif action == "createNewSession":
                await handle_create_new_session_ws(websocket, session_id, data)
            elif action == "setRuntimeTarget":
                await handle_set_runtime_target_ws(websocket, session_id, data)
            elif action == "importAsset":
                await handle_import_asset_ws(websocket, session_id, data)
            elif action == "ping":
                await safe_send_json(websocket, {"type": "pong"})
            elif action in ("cancelGeneration", "stopGeneration", "interrupt"):
                await handle_cancel_generation_ws(websocket, session_id)
            else:
                await safe_send_json(websocket, {"type": "error", "content": f"Unknown action: {action}"})

    except WebSocketDisconnect as e:
        client_connected = False
        logger.info(f"[WS] Disconnected: {session_id} (code: {getattr(e, 'code', 'unknown')})")
    except Exception as e:
        logger.error(f"[WS] Error: {session_id}: {e}\n{traceback.format_exc()}")
        if client_connected:
            await safe_send_json(websocket, {
                "type": "error",
                "content": str(e),
                "debug": {"error_type": type(e).__name__, "session_id": session_id},
            })
        try:
            await websocket.close()
        except Exception:
            pass
    finally:
        _active_ws_connections.discard(session_id)

        # If a background task is still running, detach the WebSocket but let it continue
        async with _background_tasks_lock:
            bg = _background_tasks.get(session_id)
            if bg and not bg["task"].done():
                logger.info(f"[WS] Detaching WebSocket from running background task for {session_id}")
                bg["ws_holder"]["ws"] = None
                # History will be saved when the background task completes
            else:
                # No background task — persist conversation history to NFS on disconnect
                if session_id in session_store:
                    try:
                        history = session_store[session_id].get("conversation_history", [])
                        if history:
                            _context_store.save_conversation_history(session_id, history)
                    except Exception as e:
                        logger.warning(f"History flush failed on disconnect for {session_id}: {e}")
        logger.info(f"[WS] Cleanup: {session_id} (active: {len(_active_ws_connections)})")

# ========================================
# WebSocket Action Handlers
# ========================================

async def handle_send_message_ws(websocket: WebSocket, session_id: str, message: Dict[str, Any]):
    """Handle chat message with streaming response.

    The agent runs as a background asyncio.Task so it survives WebSocket
    disconnects.  All events are logged to NFS (MessageLog) and best-effort
    forwarded to the currently attached WebSocket.
    """
    # Guard: reject if an agent task is already running for this session
    async with _background_tasks_lock:
        bg = _background_tasks.get(session_id)
        if bg and not bg["task"].done():
            await safe_send_json(websocket, {
                "type": "error",
                "content": "Agent is still processing your previous request. Please wait.",
            })
            return

    user_message = message.get("message", "")
    content_blocks = message.get("content_blocks")  # Multimodal content from attachment handlers
    if not user_message and not content_blocks:
        await safe_send_json(websocket, {"type": "error", "content": "No message provided"})
        return

    session = get_or_create_session(session_id)

    # Mid-session model/effort switch: if the resolved model or effort differs
    # from what this session's orchestrator model was built against, rebuild it
    # so the per-turn streaming_agent (which reads session["model"]) uses the
    # newly selected configuration.
    try:
        _resolved_model = resolve_model_id()
        _resolved_effort = resolve_effort()
        if (_resolved_model != session.get("selected_model_id")
                or _resolved_effort != session.get("selected_effort")):
            session["model"] = get_model_config()
            session["selected_model_id"] = _resolved_model
            session["selected_effort"] = _resolved_effort
            logger.info(f"[model] rebuilt orchestrator model for {session_id} -> "
                        f"{_resolved_model} (effort={_resolved_effort or 'default'})")
    except Exception as _model_err:
        logger.warning(f"[model] orchestrator rebuild failed for {session_id}: {_model_err}")

    # Send typing indicator
    if not await safe_send_json(websocket, {"type": "typing", "status": "Agent is thinking..."}):
        return

    # Set session ID for S3 asset storage
    effective_session_id = session.get("session_data", {}).get("original_session_id", session_id)
    set_streaming_session_id(effective_session_id)

    # Stash the first uploaded image's raw bytes (keyed by session) so that, if
    # the user later asks to turn an attached flow diagram into a Contact Flow,
    # the orchestrator's draft_flow_from_image_tool can read it. Image bytes live
    # only in the content blocks, never on disk. The stash PERSISTS ACROSS TURNS
    # (the agent acknowledges + asks first, then converts on a later turn), so it
    # is NOT cleared at end of turn — only when consumed by the conversion tool or
    # replaced by a newer upload here.
    try:
        from tools.import_context import set_pending_import_image
        if content_blocks:
            for _blk in content_blocks:
                _img = _blk.get("image") if isinstance(_blk, dict) else None
                _src = (_img or {}).get("source") if isinstance(_img, dict) else None
                _bytes = (_src or {}).get("bytes") if isinstance(_src, dict) else None
                if _bytes:
                    set_pending_import_image(effective_session_id, _bytes, _img.get("format", "png"))
                    break
    except Exception as _img_err:
        logger.warning(f"[importImage] stash failed for {session_id}: {_img_err}")

    # Initialise S3 project workspace
    try:
        from tools.project_workspace import set_workspace_session_id
        set_workspace_session_id(effective_session_id)
    except Exception as e:
        logger.warning(f"workspace_init_failed: {e}")

    # The target is fixed on the first user message. A createNewSession request
    # seeds it earlier for the acknowledgement, while this path also covers
    # direct WebSocket clients that send their first message without that action.
    # A value already persisted for this session (by createNewSession, or by an
    # earlier process before a restart) always wins over the connect-time default
    # cached in `session` — re-deriving it here is what turned a start-screen
    # ACXD choice back into Classic on the first message.
    requested_target = message.get("runtime_target", message.get("runtimeTarget"))
    # "Started" must also hold after the interview→generation handoff, which
    # empties the in-memory history, so the phase is consulted as well.
    conversation_started = (
        bool(session.get("conversation_history"))
        or bool(session.get("_handoff_processed"))
        or _detect_phase(effective_session_id) != "interview"
    )
    if not session.get("_runtime_target_seeded"):
        persisted_target = get_runtime_target_if_set(effective_session_id)
        runtime_target = _normalize_runtime_target(
            persisted_target
            if persisted_target is not None
            else (requested_target if requested_target is not None else session.get("runtime_target"))
        )
        if not set_runtime_target(effective_session_id, runtime_target):
            logger.warning("[runtime_target] could not persist %s for %s", runtime_target, effective_session_id)
        session["runtime_target"] = runtime_target
        session["_runtime_target_seeded"] = True
    elif requested_target is not None and not conversation_started:
        # The session was created — and seeded with the default — the moment it
        # was opened, before the user reached the start-screen radio. Until the
        # conversation starts, the choice carried by the first message is the
        # user's explicit decision and replaces that default.
        runtime_target = _normalize_runtime_target(requested_target)
        if runtime_target != session.get("runtime_target"):
            if set_runtime_target(effective_session_id, runtime_target):
                logger.info("[runtime_target] first message switched %s to %s", effective_session_id, runtime_target)
                session["runtime_target"] = runtime_target
            else:
                logger.warning("[runtime_target] could not persist %s for %s", runtime_target, effective_session_id)

    set_message_index(len(session["conversation_history"]))

    # Set up Sub-Agent callback handler for streaming
    from agents.streaming_handler import StrandsCallbackHandler as SubAgentCallbackHandler
    try:
        callback_handler = SubAgentCallbackHandler(None, websocket)
        callback_handler.set_event_loop(asyncio.get_running_loop())
        callback_handler.setup_streaming_callback()
        # Main stream_async loop sends tool_start/tool_end/thinking directly.
        # Suppress these from callback handler to avoid duplication and latency.
        callback_handler.suppress_tool_ws_events = True
    except Exception:
        callback_handler = None

    if callback_handler:
        set_research_callback(callback_handler)
        set_faq_callback(callback_handler)
        set_lambda_callback(callback_handler)
        set_openapi_callback(callback_handler)
        set_prompt_callback(callback_handler)
        set_contact_flow_callback(callback_handler)
        set_infrastructure_callback(callback_handler)
        set_reviewer_callback(callback_handler)

    # Build Strands messages from history.
    # History can be in two formats:
    # 1. Legacy text-only: {"role": "user", "content": "text"}
    # 2. Full Strands format: {"role": "user", "content": [{"text": "..."}, {"toolUse": ...}]}
    strands_messages = []
    for msg in session["conversation_history"]:
        content = msg.get("content")
        if isinstance(content, str):
            # Legacy text-only format → convert to Strands content block
            strands_messages.append({
                "role": msg["role"],
                "content": [{"text": content}],
            })
        elif isinstance(content, list):
            # Already in Strands format (has tool_use/tool_result blocks)
            strands_messages.append(msg)
        else:
            # Skip malformed entries
            continue

    # Layer 3: sanitize messages before passing to agent
    strands_messages = _sanitize_messages_for_agent(strands_messages)
    # Sessions stored before 2026-09-21 hold {"_truncated": ...} tool inputs;
    # give the model real argument shapes, never a placeholder to imitate.
    strands_messages = _repair_history_tool_inputs(strands_messages)

    # Capture message count before stream_async appends new messages
    pre_stream_message_count = len(strands_messages)

    # Dynamic phase-based system prompt selection
    current_phase = _detect_phase(effective_session_id)

    # Context boundary: interview → generation handoff. Runs exactly once, at
    # the boundary: the in-memory flag alone was lost on every task replacement,
    # so after a deploy the next turn of a review-phase session re-ran this —
    # wiping its context and forcing the phase back to 'generation'.
    if not session.get("_handoff_processed") and _interview_handoff_pending(effective_session_id, current_phase):
        handoff = check_interview_handoff(effective_session_id)
        if handoff:
            logger.info(f"[handoff] Interview→Generation context boundary for {effective_session_id}")
            # Archive interview history to NFS before clearing
            try:
                import json as _json
                from pathlib import Path as _Path
                archive_path = _Path(S3FILES_MOUNT) / "sessions" / effective_session_id.replace("..", "_").replace("/", "_") / "context" / "interview_history.json"
                archive_path.parent.mkdir(parents=True, exist_ok=True)
                with open(archive_path, "w", encoding="utf-8") as _f:
                    _json.dump(session["conversation_history"], _f, ensure_ascii=False, default=str)
            except Exception as arch_err:
                logger.warning(f"[handoff] history archive failed (non-critical): {arch_err}")
            # Clear context for fresh generation start
            session["conversation_history"] = []
            strands_messages = []
            session["_handoff_processed"] = True
            _mark_handoff_processed(effective_session_id)
            # Persist phase transition to NFS (prevents duplicate phase_changed on first sub-agent completion)
            _update_phase(effective_session_id, "generation", "interview_complete_handoff")
            # Notify frontend
            await safe_send_json(websocket, {"type": "phase_changed", "phase": "generation", "previousPhase": "interview", "context_cleared": True})
            # Inject bootstrap message so generation agent knows where specs are
            bootstrap_msg = (
                "[System] Interview phase complete. All specifications have been saved to the workspace.\n"
                "Load specifications using:\n"
                "- get_all_tool_ids() to enumerate all operations and tools\n"
                "- get_operation_spec(operation_id) for individual operation details\n"
                "- get_session_flow_config_tool() for session-level config\n"
                "- load_requirement_document(doc_type=\"analysis\") for the requirements analysis document\n"
                "Begin generation following the runtime-target-specific workflow."
            )
            strands_messages = [{"role": "user", "content": [{"text": bootstrap_msg}]}]

    # Single-segment scope: trim generators + use the scoped generation prompt.
    generation_scope = _get_generation_scope(effective_session_id)
    runtime_target = _normalize_runtime_target(get_runtime_target(effective_session_id))
    session["runtime_target"] = runtime_target
    phase_prompt = get_phase_system_prompt(
        current_phase,
        scope=generation_scope,
        runtime_target=runtime_target,
    )
    phase_tools = get_tools_for_phase(
        current_phase,
        scope=generation_scope,
        runtime_target=runtime_target,
    )
    logger.info(
        f"[phase] Using phase '{current_phase}' system prompt for {effective_session_id} "
        f"(scope={generation_scope}, runtime_target={runtime_target})"
    )

    # Create streaming agent
    streaming_agent = Agent(
        model=session["model"],
        system_prompt=phase_prompt,
        tools=phase_tools,
        callback_handler=callback_handler,
        messages=strands_messages,
    )

    # Session context prefix
    ui_language = message.get("language", "ko-KR")
    context_prefix = f'[Session: session_id="{effective_session_id}" language="{ui_language}"]'

    # Interview phase: inject the authoritative list of already-saved specs.
    # Read from NFS, not from conversation memory — history gets pruned and tool
    # payloads truncated, and a max_tokens truncation erases toolUse records
    # entirely, which is what made the agent re-ask "shall I save the specs?"
    # and save the same specs over and over.
    interview_state_block = ""
    if current_phase == "interview":
        try:
            interview_state = _read_interview_state(effective_session_id)
            if interview_state:
                interview_state_block = (
                    "\n<interview_state>\n"
                    "Authoritative record of what is ALREADY PERSISTED on disk for this\n"
                    "session. Trust this over conversation memory — the chat log is pruned,\n"
                    "so an earlier save may no longer appear above.\n"
                    "⛔ Items marked ✅ are SAVED. Do NOT re-save them and do NOT ask the\n"
                    "   user whether to save them again.\n"
                    "⛔ Only call save_operation_spec for operations NOT in the saved list,\n"
                    "   or when the user explicitly asks to change an existing one\n"
                    "   (then prefer update_operation_spec).\n"
                    "⛔ If everything needed is ✅ and the user says they are done, move on to\n"
                    "   the analysis document / complete_interview — do not loop back to saving.\n"
                    "⚠️ Emit ONE save_operation_spec call per turn. Batching several large spec\n"
                    "   payloads into a single turn can hit the output token limit, which\n"
                    "   silently discards ALL of them.\n\n"
                    f"{interview_state}\n"
                    "</interview_state>\n\n"
                )
        except Exception as iv_err:
            logger.warning(f"[interview_state] read failed (non-critical): {iv_err}")

    # Structured Note-Taking: inject generation progress into context
    # This survives conversation history pruning and gives the orchestrator
    # full awareness of what has been generated/reviewed/fixed.
    generation_state_block = ""
    try:
        progress = _read_generation_progress(effective_session_id)
        if progress:
            generation_state_block = (
                "\n<generation_state>\n"
                "Below is the authoritative log of all generation, review, and fix events.\n"
                "Trust this over conversation memory. Do NOT regenerate assets marked ✅.\n"
                "Assets marked 🔧→✅ are already fixed — do not re-fix.\n"
                "⛔ RULE: Only fix assets that the reviewer flagged AND the user EXPLICITLY confirmed.\n"
                "⛔ RULE: Complete ONE phase per turn, then STOP and wait for user.\n\n"
                f"{progress}\n"
                "</generation_state>\n\n"
            )
    except Exception as prog_err:
        logger.warning(f"[generation_progress] read failed (non-critical): {prog_err}")

    # Modification tracking: record this turn's keywords & bump counters,
    # then inject a <modification_state> block so the orchestrator can route
    # edits to the right asset and detect repeated corrections.
    modification_state_block = ""
    modification_request_recorded = False
    try:
        raw_user_text = user_message if isinstance(user_message, str) else ""
        if raw_user_text:
            record_modification_request(effective_session_id, raw_user_text)
            modification_request_recorded = True
        mod_state = format_modification_state_block(effective_session_id, raw_user_text)
        if mod_state:
            modification_state_block = (
                "\n<modification_state>\n"
                f"{mod_state}\n"
                "</modification_state>\n\n"
            )
    except Exception as mod_err:
        logger.warning(f"[modification_tracking] inject failed (non-critical): {mod_err}")

    # Single-segment scope directive: name the in-scope asset ids and forbid
    # out-of-scope generators. Only injected for a proper subset (full builds
    # don't need it). Flows into both multimodal and text paths via combined_state.
    generation_scope_block = ""
    try:
        _scope_set = set(generation_scope)
        if _scope_set and _scope_set < set(_FULL_ASSET_SET):
            _in_scope = ", ".join(sorted(_scope_set))
            generation_scope_block = (
                "\n<generation_scope>\n"
                "SCOPED MODE — single-segment generation.\n"
                f"In-scope assets (generate ONLY these): {_in_scope}\n"
                "⛔ Do NOT generate infrastructure (cdk), lambda, or openapi unless\n"
                "   that asset id appears in the in-scope list above.\n"
                "⛔ Only call the generator sub-agents for the in-scope assets; the\n"
                "   others are intentionally unavailable this run.\n"
                "If gathering requirements first, gather ONLY what the in-scope\n"
                "assets need and skip everything else.\n"
                "</generation_scope>\n\n"
            )
    except Exception as scope_err:
        logger.warning(f"[generation_scope] inject failed (non-critical): {scope_err}")

    # The previous turn reported results it never produced (no tool ran, or not
    # the tool the result belongs to; see the claim audit and
    # context.turn_honesty below). Live (Hanbit, 2026-09-27): asked to
    # regenerate, the orchestrator answered "✅ ACXD 애플리케이션 생성 완료! …
    # 플로우 7개" in ten seconds with no tool call; live (2026-09-28) it wrote
    # "재생성 성공 (status: success, … flows=9)" and ran only the reviewer. The
    # chat already shows a notice; this makes the NEXT turn require the real
    # invocation instead of accepting the narration a second time.
    last_turn_audit_block = ""
    if session.pop("_unbacked_claim", False):
        last_turn_audit_block = (
            "\n<last_turn_audit>\n"
            "Your previous reply reported results (a generation, a fix, a check or a package) that "
            "no tool in that turn produced, so they did not happen. Now call the tool the user's "
            "request needs and report only what its result says. If the previous reply merely "
            "summarized work that an earlier turn had finished, say so plainly instead of repeating it.\n"
            "</last_turn_audit>\n\n"
        )

    combined_state = (
        f"{interview_state_block}{generation_state_block}"
        f"{modification_state_block}{generation_scope_block}{last_turn_audit_block}"
    )

    if content_blocks:
        # Multimodal: prepend session context to the text block in content_blocks
        text_found = False
        for i, block in enumerate(content_blocks):
            if "text" in block:
                content_blocks[i] = {"text": f"{context_prefix}{combined_state}\n\n{block['text']}"}
                text_found = True
                break
        if not text_found:
            content_blocks.append({"text": f"{context_prefix}{combined_state}\n\nPlease analyze the attached files."})
        message_for_agent = content_blocks
    else:
        message_for_agent = f'{context_prefix}{combined_state}\n\n{user_message}'

    # ── NFS Message Log + Background Task ──
    msg_log = get_message_log(S3FILES_MOUNT, session_id)
    msg_log.clear()  # fresh log per agent invocation

    # Mutable WebSocket reference — set to None on disconnect, replaced on reconnect
    ws_holder: Dict[str, Any] = {"ws": websocket}

    async def safe_send_or_log(data: dict) -> bool:
        """Always log to NFS, best-effort send to WebSocket.

        The live copy carries its log position (logTurn/logSeq) so the client
        can resume the log from exactly where its socket dropped.
        """
        seq = msg_log.append(data)
        ws = ws_holder.get("ws")
        if ws is not None:
            try:
                return await safe_send_json(ws, {**data, "logSeq": seq, "logTurn": msg_log.turn_id})
            except Exception:
                return False
        return False  # no WebSocket attached

    # ── Background agent task ──
    async def run_agent_background():
        """Run the agent streaming loop. Survives WebSocket disconnects."""
        full_response = ""
        tool_invocations_started: set = set()
        tool_inputs: dict = {}      # toolUseId → latest input dict
        tool_names_map: dict = {}   # toolUseId → tool name

        # Heartbeat loop
        flush_stop = asyncio.Event()

        async def heartbeat_loop():
            seq = 0
            while not flush_stop.is_set():
                try:
                    await asyncio.wait_for(flush_stop.wait(), timeout=2.0)
                    break
                except asyncio.TimeoutError:
                    seq += 1
                    if callback_handler:
                        ws_events = callback_handler.get_pending_ws_events()
                        for evt in ws_events:
                            await safe_send_or_log(evt)
                    else:
                        await safe_send_or_log({"type": "heartbeat", "seq": seq})

        heartbeat_task = asyncio.create_task(heartbeat_loop())
        # Keep scale-in / rolling deploys from stopping this task mid-turn.
        await asyncio.to_thread(_task_protection.turn_started)

        try:
            async for event in streaming_agent.stream_async(message_for_agent):
                # Thinking / reasoning blocks (Claude extended thinking)
                if "reasoningText" in event:
                    thinking_chunk = event["reasoningText"]
                    if thinking_chunk:
                        await safe_send_or_log({"type": "thinking", "content": thinking_chunk})

                # Text streaming
                elif "data" in event:
                    chunk = event["data"]
                    full_response += chunk
                    await safe_send_or_log({"type": "stream", "content": chunk})

                # Tool use start
                elif "current_tool_use" in event:
                    tool_use = event["current_tool_use"]
                    tool_name = tool_use.get("name", "")
                    tool_use_id = tool_use.get("toolUseId", "")

                    # Strands streams the tool arguments as a PARTIAL JSON STRING and
                    # only json.loads() it at content_block_stop (see
                    # strands/event_loop/streaming.py: current_tool_use["input"] starts
                    # as "" and is +='d per delta). So during streaming this is a str,
                    # not a dict — an isinstance(..., dict) guard here silently drops
                    # every input, leaving tool_inputs empty and the UI with no
                    # operation name on its tool cards. Accept both shapes: keep the
                    # dict when it finally arrives, and parse the string opportunistically
                    # (a fragment simply fails to parse and is skipped, so the last
                    # successful parse wins — which is the complete object).
                    tool_input = tool_use.get("input", {})
                    if tool_use_id and tool_input:
                        if isinstance(tool_input, dict):
                            tool_inputs[tool_use_id] = tool_input
                        elif isinstance(tool_input, str):
                            try:
                                parsed = json.loads(tool_input)
                                if isinstance(parsed, dict) and parsed:
                                    tool_inputs[tool_use_id] = parsed
                            except (ValueError, TypeError):
                                pass  # still a partial fragment — wait for more deltas

                    if tool_use_id and tool_use_id not in tool_invocations_started:
                        tool_invocations_started.add(tool_use_id)
                        tool_names_map[tool_use_id] = tool_name

                        progress_id = SUBAGENT_TO_PROGRESS_ID.get(tool_name)
                        if progress_id:
                            await safe_send_or_log({
                                "type": "progress_update",
                                "itemId": progress_id,
                                "status": "generating",
                            })

                        await safe_send_or_log({
                            "type": "tool_start",
                            "tool": tool_name,
                            "toolUseId": tool_use_id,
                            # Always a dict (possibly empty), never the raw partial
                            # JSON string: the client does Object.keys(input), which on
                            # a string yields char indices — that renders a tool card
                            # with a garbled char-by-char "input". tool_start fires on
                            # the first delta, so this is usually {} and gets filled in
                            # by the throttled tool_status/tool_end updates.
                            "input": tool_inputs.get(tool_use_id, {}),
                        })

                # ToolResultMessageEvent
                elif "message" in event:
                    msg = event["message"]
                    if isinstance(msg, dict) and msg.get("role") == "user":
                        for block in (msg.get("content") or []):
                            if isinstance(block, dict) and "toolResult" in block:
                                tr = block["toolResult"]
                                tr_tool_use_id = tr.get("toolUseId", "")
                                tr_tool_name = tool_names_map.get(tr_tool_use_id, "unknown")

                                result_text = _extract_tool_result_text(tr.get("content", []))
                                status = tr.get("status", "success")
                                if status == "success":
                                    status = "completed"

                                progress_id = SUBAGENT_TO_PROGRESS_ID.get(tr_tool_name)
                                if progress_id:
                                    await safe_send_or_log({
                                        "type": "progress_update",
                                        "itemId": progress_id,
                                        "status": "completed",
                                    })

                                # Record tool completion to NFS (real-time, inline).
                                # tool_use_id lets the end-of-turn fallback scan
                                # (update_from_new_messages) skip this completion
                                # instead of double-recording it.
                                try:
                                    _record_tool_completion(
                                        effective_session_id, tr_tool_name, status,
                                        tool_use_id=tr_tool_use_id,
                                    )
                                except Exception:
                                    pass  # non-critical

                                # Phase transition detection
                                try:
                                    if progress_id:  # sub-agent completion
                                        # Phases only move forward, to whatever the asset
                                        # state says. Comparing against the detected phase
                                        # (not a fixed old→new pair) also heals a stored
                                        # phase that was pushed backwards.
                                        old_phase = _read_phase(effective_session_id)
                                        detected = _detect_phase(effective_session_id)
                                        if detected != old_phase and _PHASE_ORDER.get(detected, 0) > _PHASE_ORDER.get(old_phase, 0):
                                            _update_phase(effective_session_id, detected, f"{detected}_detected:{tr_tool_name}")
                                            await safe_send_or_log({"type": "phase_changed", "phase": detected, "previousPhase": old_phase})
                                    elif tr_tool_name == "save_operation_spec":
                                        new_phase = _read_phase(effective_session_id)
                                        if new_phase != current_phase:
                                            await safe_send_or_log({"type": "phase_changed", "phase": new_phase, "previousPhase": current_phase})
                                except Exception:
                                    pass  # phase tracking is non-critical

                                await safe_send_or_log({
                                    "type": "tool_end",
                                    "tool": tr_tool_name,
                                    "toolUseId": tr_tool_use_id,
                                    "input": tool_inputs.get(tr_tool_use_id, {}),
                                    "result": result_text,
                                    "status": status,
                                })

                                tool_invocations_started.discard(tr_tool_use_id)

            # Send tool_end for any tools that started but never got tool_result
            for remaining_id in list(tool_invocations_started):
                await safe_send_or_log({
                    "type": "tool_end",
                    "tool": tool_names_map.get(remaining_id, "unknown"),
                    "toolUseId": remaining_id,
                    "input": tool_inputs.get(remaining_id, {}),
                    "result": "(completed)",
                    "status": "completed",
                })

            # Flush remaining callback handler events
            if callback_handler:
                remaining_events = callback_handler.get_pending_ws_events()
                for evt in remaining_events:
                    await safe_send_or_log(evt)

            # Claim audit: the model can narrate a tool result it never received
            # (live: "reviewer_agent returned blocking: []" with no reviewer call
            # in the turn). Only the runtime knows which tools ran; tell the user
            # where the claim was made.
            claim_audit_fired = False
            try:
                from tools.tool_claim_audit import audit_notice
                _notice = audit_notice(full_response, tool_names_map.values(),
                                       language=str(session.get("language") or "ko"))
                if _notice:
                    claim_audit_fired = True
                    logger.warning(f"[ClaimAudit] {session_id}: unbacked tool claims — {_notice.strip()[:200]}")
                    full_response += _notice
                    await safe_send_or_log({"type": "stream", "content": _notice})
            except Exception as audit_err:  # never let the audit break the turn
                logger.debug(f"[ClaimAudit] skipped: {audit_err}")

            # Stream end
            await safe_send_or_log({"type": "stream_end"})

            # Chat-input placeholder hint — compute once per turn so the
            # frontend textarea can nudge the user with a concrete example
            # appropriate to the current phase / modification state.
            try:
                phase_for_hint = _detect_phase(effective_session_id)
                hint_text = suggest_placeholder(
                    effective_session_id,
                    raw_user_text if isinstance(raw_user_text, str) else "",
                    phase=phase_for_hint,
                    language=ui_language,
                )
                await safe_send_or_log({
                    "type": "input_hint",
                    "placeholder": hint_text,
                    "phase": phase_for_hint,
                })
            except Exception as hint_err:
                logger.warning(f"[input_hint] send failed (non-critical): {hint_err}")

            # Save full Strands messages
            new_messages = _extract_new_messages(streaming_agent.messages, pre_stream_message_count)
            logger.info(
                f"[generation_progress] raw agent messages: {len(streaming_agent.messages)}, "
                f"pre_count: {pre_stream_message_count}, "
                f"new_messages: {len(new_messages)}"
            )

            # Structured Note-Taking: scan sub-agent completions and log progress
            try:
                _update_generation_progress(effective_session_id, new_messages)
            except Exception as prog_err:
                logger.warning(f"[generation_progress] update failed (non-critical): {prog_err}")

            # Honesty backstop: a work-phase reply that claims fixes or checks
            # in a turn that ran no tool gets a plain notice in the chat.
            unbacked_claim = False
            try:
                from context.turn_honesty import unbacked_claim_notice
                _notice = unbacked_claim_notice(
                    new_messages, phase=_detect_phase(effective_session_id), language=ui_language,
                    # tool_names_map keeps every tool the stream started;
                    # tool_invocations_started is emptied as results arrive.
                    tools_started=len(tool_names_map))
                if _notice:
                    unbacked_claim = True
                    logger.warning(
                        f"[honesty] {session_id}: the reply claims results but the turn ran no tool")
                    # One warning per turn: the claim audit above already
                    # appended its own when the reply named a tool.
                    if not claim_audit_fired:
                        await safe_send_or_log({"type": "no_tool_notice", "content": _notice})
                if unbacked_claim or claim_audit_fired:
                    session["_unbacked_claim"] = True
            except Exception as hon_err:
                logger.warning(f"[honesty] check failed (non-critical): {hon_err}")

            session["conversation_history"].extend(new_messages)
            session["conversation_history"] = _prune_conversation_history(
                session["conversation_history"], max_messages=MAX_HISTORY_MESSAGES
            )
            _context_store.save_conversation_history(session_id, session["conversation_history"])

            # Modification tracking: the turn finished without an error, so the
            # agent's edit (if this was one) stands as claimed. Without this the
            # outcome stayed null forever and the "same keyword ≥2× after a
            # claimed success → ask, don't re-patch" rule could never fire.
            if modification_request_recorded:
                try:
                    record_modification_outcome(
                        effective_session_id, "no_tool_call" if unbacked_claim else "claimed_success")
                except Exception:
                    pass  # non-critical

        except asyncio.CancelledError:
            # Either the user cancelled generation (cancelGeneration action) or
            # the task is being stopped (SIGTERM from a scale-in / deployment).
            # Preserve any partial work, notify the client, then re-raise so the
            # task is correctly marked cancelled. The finally block persists history.
            interrupted_by_shutdown = _shutting_down.is_set()
            if interrupted_by_shutdown:
                logger.warning(f"[BG] Turn interrupted by task shutdown for {session_id}")
            else:
                logger.info(f"[BG] Generation cancelled by user for {session_id}")
            try:
                partial = _extract_new_messages(streaming_agent.messages, pre_stream_message_count)
                if interrupted_by_shutdown:
                    # Leave the same kind of breadcrumb the max_tokens path does,
                    # so the next turn (on another task) knows the work after the
                    # cut never ran instead of assuming it did.
                    partial = list(partial or []) + [{
                        "role": "user",
                        "content": [{"text": (
                            "[System] The previous assistant turn was interrupted by a server "
                            "restart (deployment or scale-in). Tool calls that had not returned "
                            "a result did NOT execute. Verify the current state with the "
                            "workspace tools before continuing, and do NOT ask the user to "
                            "re-confirm work that earlier turns already saved."
                        )}],
                    }]
                if partial:
                    try:
                        _update_generation_progress(effective_session_id, partial)
                    except Exception:
                        pass
                    session["conversation_history"].extend(partial)
                    session["conversation_history"] = _prune_conversation_history(
                        session["conversation_history"], max_messages=MAX_HISTORY_MESSAGES
                    )
                    _context_store.save_conversation_history(session_id, session["conversation_history"])
            except Exception as save_err:
                logger.warning(f"[BG] partial save on cancel failed for {session_id}: {save_err}")
            # Modification tracking: a cancelled turn made no verified change —
            # mark it 'skipped' so the repeat-detection rule treats the next
            # identical request as a fresh attempt, not a failed re-patch.
            if modification_request_recorded:
                try:
                    record_modification_outcome(effective_session_id, "skipped")
                except Exception:
                    pass  # non-critical
            await safe_send_or_log({
                "type": "generation_cancelled",
                "sessionId": session_id,
                "message": (
                    "서버가 교체되어 응답이 중단됐어요. 잠시 후 다시 연결되면 '계속'이라고 입력해 주세요."
                    if interrupted_by_shutdown else "생성이 취소됐어요."
                ),
            })
            raise
        except MaxTokensReachedException as e:
            # The turn was cut off mid-toolUse because the model hit its output
            # cap. Strands has already replaced every toolUse block in that
            # assistant message with "tool use was incomplete…" text, so those
            # tool calls did NOT execute — nothing was saved.
            #
            # Surface this as an actionable notice instead of a raw stack-trace
            # error, and tell the agent (via the persisted history) exactly what
            # happened so the next turn splits the work instead of retrying the
            # same oversized batch. Without this the agent re-asks "should I save
            # the specs?" and re-saves in a loop.
            logger.warning(
                f"[BG] max_tokens reached for {session_id} "
                f"(cap={ORCHESTRATOR_MAX_TOKENS}): {e}"
            )
            await safe_send_or_log({
                "type": "max_tokens_truncated",
                "content": (
                    "응답이 출력 토큰 한도에 도달해서 중간에 끊겼어요. "
                    "직전 도구 호출은 실행되지 않았습니다 — 저장된 내용은 없어요. "
                    "이어서 진행하려면 '계속'이라고 말씀해 주세요 (한 번에 하나씩 나눠서 처리합니다)."
                ),
            })
            try:
                partial = _extract_new_messages(streaming_agent.messages, pre_stream_message_count)
                if partial:
                    try:
                        _update_generation_progress(effective_session_id, partial)
                    except Exception:
                        pass
                    # Leave an explicit breadcrumb so the next turn's context
                    # states that the truncated tool calls never ran.
                    partial.append({
                        "role": "user",
                        "content": [{"text": (
                            "[System] The previous assistant turn was truncated at the output "
                            "token limit. Any tool calls in that turn did NOT execute — nothing "
                            "was saved by them. Do NOT assume they succeeded, and do NOT ask the "
                            "user to re-confirm work that was already saved in EARLIER turns. "
                            "Verify current state with list_operations() / get_all_tool_ids() "
                            "first, then emit ONE tool call per turn to finish the remaining work."
                        )}],
                    })
                    session["conversation_history"].extend(partial)
                    session["conversation_history"] = _prune_conversation_history(
                        session["conversation_history"], max_messages=MAX_HISTORY_MESSAGES
                    )
                    _context_store.save_conversation_history(session_id, session["conversation_history"])
            except Exception as save_err:
                logger.error(f"[BG] Failed to save history after max_tokens for {session_id}: {save_err}")
            # Modification tracking: the truncated tool calls never ran, so no
            # edit was applied this turn.
            if modification_request_recorded:
                try:
                    record_modification_outcome(effective_session_id, "error")
                except Exception:
                    pass  # non-critical
            await safe_send_or_log({"type": "stream_end"})
        except Exception as e:
            logger.error(f"[BG] Streaming error for {session_id}: {e}\n{traceback.format_exc()}")
            await safe_send_or_log({"type": "error", "content": str(e)})
            # Modification tracking: the turn errored — the requested edit is not
            # a claimed success.
            if modification_request_recorded:
                try:
                    record_modification_outcome(effective_session_id, "error")
                except Exception:
                    pass  # non-critical
            # Save partial history on error
            try:
                partial = _extract_new_messages(streaming_agent.messages, pre_stream_message_count)
                if partial:
                    # Log progress even on error (captures completions before failure)
                    try:
                        _update_generation_progress(effective_session_id, partial)
                    except Exception:
                        pass
                    session["conversation_history"].extend(partial)
                    session["conversation_history"] = _prune_conversation_history(
                        session["conversation_history"], max_messages=MAX_HISTORY_MESSAGES
                    )
                    _context_store.save_conversation_history(session_id, session["conversation_history"])
            except Exception as save_err:
                logger.error(f"[BG] Failed to save partial history for {session_id}: {save_err}")
        finally:
            flush_stop.set()
            await heartbeat_task
            # NOTE: the uploaded-image stash (import_context) is intentionally NOT
            # cleared here — it must survive across turns so the user can confirm
            # "yes, convert it" on a later turn. It's cleared when the conversion
            # tool consumes it or a newer image is uploaded.
            # Last-resort: ensure conversation history is persisted to NFS
            try:
                history = session.get("conversation_history", [])
                if history:
                    _context_store.save_conversation_history(session_id, history)
            except Exception as final_save_err:
                logger.error(f"[BG] Final history save failed for {session_id}: {final_save_err}")
            # Remove from background tasks registry
            async with _background_tasks_lock:
                _background_tasks.pop(session_id, None)
            try:
                await asyncio.to_thread(_task_protection.turn_finished)
            except Exception as protect_err:  # never let this mask the turn's outcome
                logger.warning(f"[BG] task protection release failed: {protect_err}")
            logger.info(f"[BG] Agent task finished for {session_id}")

    # Register and launch background task (fire-and-forget).
    # We do NOT await the task here — returning immediately lets the main
    # WebSocket loop continue to read client pings and other actions.
    # Without this, client pings sit unread while the agent executes and the
    # client closes with 1011 "keepalive ping timeout".
    task = asyncio.create_task(run_agent_background())
    async with _background_tasks_lock:
        _background_tasks[session_id] = {
            "task": task,
            "ws_holder": ws_holder,
            "started_at": time.time(),
        }


def _safe_upload_path(session_id: str, name: str) -> str:
    """Resolve an attachment's on-disk path inside the session's uploads/ dir.

    Both ``session_id`` (raw WS query param) and ``name`` (client-supplied
    attachment name) are untrusted. We reduce ``name`` to its basename to strip
    any ``../`` or absolute-path components, then run the result through
    ``_resolve_safe_path`` which sanitizes ``session_id`` and containment-checks
    the resolved path — so a crafted name can never escape uploads/ (e.g. to
    overwrite the hot-reloaded prompts/ or another session's files).
    """
    from tools.workspace_file_tools import _resolve_safe_path
    base = os.path.basename(name or "")
    if not base or base in (".", ".."):
        raise ValueError(f"Invalid attachment name: {name!r}")
    target = _resolve_safe_path(session_id, os.path.join("uploads", base))
    os.makedirs(os.path.dirname(target), exist_ok=True)
    return str(target)


def _save_attachments_to_workspace(session_id: str, attachments: list):
    """Save inline (base64) attachments to NFS workspace for FileExplorer visibility."""
    try:
        import base64 as b64
        for att in attachments:
            name = att.get("name", "unknown")
            data_b64 = att.get("data", "")
            if not data_b64:
                continue
            # Strip data URL prefix if present
            if "," in data_b64:
                data_b64 = data_b64.split(",", 1)[1]
            try:
                file_bytes = b64.b64decode(data_b64)
                filepath = _safe_upload_path(session_id, name)
                with open(filepath, "wb") as f:
                    f.write(file_bytes)
                logger.info(f"[WORKSPACE] Saved upload: {filepath} ({len(file_bytes)} bytes)")
            except Exception as e:
                logger.warning(f"[WORKSPACE] Failed to save {name}: {e}")
    except Exception as e:
        logger.warning(f"[WORKSPACE] Failed to save attachments: {e}")


def _save_s3_attachments_to_workspace(session_id: str, s3_attachments: list):
    """Save S3 attachments to NFS workspace for FileExplorer visibility."""
    try:
        from tools.attachment_handler import read_file_from_s3
        for att in s3_attachments:
            s3_key = att.get("s3Key", "")
            filename = att.get("filename") or s3_key.split("/")[-1]
            if not s3_key:
                continue
            try:
                file_bytes = read_file_from_s3(s3_key)
                if file_bytes:
                    filepath = _safe_upload_path(session_id, filename)
                    with open(filepath, "wb") as f:
                        f.write(file_bytes)
                    logger.info(f"[WORKSPACE] Saved S3 upload: {filepath} ({len(file_bytes)} bytes)")
            except Exception as e:
                logger.warning(f"[WORKSPACE] Failed to save {filename} from S3: {e}")
    except Exception as e:
        logger.warning(f"[WORKSPACE] Failed to save S3 attachments: {e}")


async def handle_send_message_with_attachments_ws(websocket: WebSocket, session_id: str, data: Dict[str, Any]):
    """Handle message with inline attachments (base64) — images and documents."""
    try:
        from tools.attachment_handler import (
            convert_attachments_to_content_blocks,
            validate_attachments,
            format_attachments_for_history,
        )
        attachments = data.get("attachments", [])

        # validate_attachments returns Tuple[bool, str]
        is_valid, error_msg = validate_attachments(attachments)
        if not is_valid:
            await safe_send_json(websocket, {"type": "error", "content": error_msg})
            return

        message_text = data.get("message", "")

        # Convert to Strands multimodal content blocks (images + documents)
        content_blocks = convert_attachments_to_content_blocks(attachments, message_text)
        if content_blocks:
            data["content_blocks"] = content_blocks

        # Save uploads to NFS workspace for FileExplorer visibility
        _save_attachments_to_workspace(session_id, attachments)

        # Store text with attachment markers for conversation history
        markers = format_attachments_for_history(attachments)
        data["message"] = f"{message_text}\n\n{markers}" if message_text else markers

        await handle_send_message_ws(websocket, session_id, data)
    except Exception as e:
        logger.error(f"Attachment handling error: {e}\n{traceback.format_exc()}")
        await handle_send_message_ws(websocket, session_id, data)


async def handle_send_message_with_s3_attachments_ws(websocket: WebSocket, session_id: str, data: Dict[str, Any]):
    """Handle message with S3-based attachments (large files uploaded via presigned URL)."""
    try:
        from tools.attachment_handler import convert_s3_attachments_to_content_blocks
        message_text = data.get("message", "")
        s3_attachments = data.get("s3Attachments", [])

        if s3_attachments:
            # Convert S3 references to Strands multimodal content blocks
            content_blocks = convert_s3_attachments_to_content_blocks(s3_attachments, message_text)
            if content_blocks:
                data["content_blocks"] = content_blocks

            # Save uploads to NFS workspace for FileExplorer visibility
            _save_s3_attachments_to_workspace(session_id, s3_attachments)

            # Store text with attachment markers for conversation history
            markers = " ".join(
                f"[Attached: {att.get('filename', att.get('s3Key', '').split('/')[-1])}]"
                for att in s3_attachments
            )
            data["message"] = f"{message_text}\n\n{markers}" if message_text else markers

        await handle_send_message_ws(websocket, session_id, data)
    except Exception as e:
        logger.error(f"S3 attachment handling error: {e}\n{traceback.format_exc()}")
        await handle_send_message_ws(websocket, session_id, data)


async def handle_upload_questionnaire_ws(websocket: WebSocket, session_id: str, data: Dict[str, Any]):
    """Handle document upload."""
    content = data.get("content", "")
    if not content or not content.strip():
        await safe_send_json(websocket, {"type": "error", "content": "Empty document"})
        return

    session = get_or_create_session(session_id)
    session["uploaded_document"] = content
    session["document_mode"] = True

    document_prompt = get_document_analysis_prompt(content)
    data["message"] = document_prompt + "\n\n문서를 분석하고 고객에게 응답해주세요."
    await handle_send_message_ws(websocket, session_id, data)


async def handle_get_assets_ws(websocket: WebSocket, session_id: str):
    """Package and return generated assets as a downloadable ZIP."""
    try:
        from tools.asset_packager import package_and_upload_assets

        # Derive project name from session context
        session = session_store.get(session_id, {})
        company = session.get("session_data", {}).get("companyName", "")
        project_name = re.sub(r'[^a-zA-Z0-9_-]', '-', company).strip('-').lower() if company else "aicc-poc"
        project_name = project_name or "aicc-poc"

        result = package_and_upload_assets(
            session_id=session_id,
            project_name=project_name,
            include_readme=True,
        )

        if result.get("success"):
            await safe_send_json(websocket, {
                "type": "download_ready",
                "downloadUrl": result.get("download_url", ""),
                "expiresAt": result.get("expires_at", ""),
                "s3Key": result.get("s3_key", ""),
                "fileCount": result.get("file_count", 0),
                "totalSizeMb": result.get("total_size_mb", 0),
            })
        else:
            await safe_send_json(websocket, {
                "type": "error",
                "content": result.get("error", "Asset packaging failed"),
            })
    except Exception as e:
        logger.error(f"Asset packaging error: {e}")
        await safe_send_json(websocket, {"type": "error", "content": f"Asset packaging failed: {e}"})


async def handle_cancel_generation_ws(websocket: WebSocket, session_id: str):
    """Cancel the in-flight agent generation for this session.

    The agent runs as a registered asyncio.Task in `_background_tasks`. Cancelling
    it raises CancelledError inside the stream_async loop; the task's `finally`
    block still runs (flushes partial history to NFS, deregisters the task), so
    cancellation is clean and the session can immediately accept a new message.
    """
    cancelled = False
    async with _background_tasks_lock:
        bg = _background_tasks.get(session_id)
        if bg and not bg["task"].done():
            bg["task"].cancel()
            cancelled = True
            logger.info(f"[WS] Cancel requested — cancelled running agent task for {session_id}")

    await safe_send_json(websocket, {
        "type": "generation_cancelled" if cancelled else "generation_cancel_noop",
        "sessionId": session_id,
        "cancelled": cancelled,
        "message": (
            "생성을 취소했어요. 이어서 다른 요청을 하셔도 됩니다."
            if cancelled else
            "취소할 진행 중인 작업이 없어요."
        ),
    })


async def handle_get_progress_ws(websocket: WebSocket, session_id: str):
    """Return session progress from NFS (persistent) + in-memory state."""
    progress_state = _get_frontend_progress(session_id)
    phase = _detect_phase(session_id)

    # In-memory data (may be empty after container restart)
    message_count = 0
    document_mode = False
    if session_id in session_store:
        session = session_store[session_id]
        message_count = len(session.get("conversation_history", []))
        document_mode = session.get("document_mode", False)

    await safe_send_json(websocket, {
        "type": "progress",
        "data": {
            "message_count": message_count,
            "document_mode": document_mode,
            "progressState": progress_state,
            "phase": phase,
        },
    })


async def handle_inject_history_ws(websocket: WebSocket, session_id: str, data: Dict[str, Any]):
    """Restore session from conversation history.

    Converts the DynamoDB-sourced history into Strands format and stores it
    in session["conversation_history"] so the next agent invocation has full
    context.  Previously this function formatted history but never stored it,
    causing the agent to "forget" everything after a reconnect.
    """
    history = data.get("history", [])
    original_session_id = data.get("originalSessionId", session_id)
    session_context = data.get("sessionContext", {})

    session = get_or_create_session(session_id)
    session["session_data"]["original_session_id"] = original_session_id

    # Merge session context fields (companyName, industry, etc.)
    if session_context:
        for key in ("companyName", "industry", "operations", "dbConnected"):
            if key in session_context:
                session["session_data"][key] = session_context[key]

    # Warm the NFS view from S3 before anything reads /mnt/s3 for this session.
    # After an ECS restart, mountpoint-s3 imports directories lazily on first
    # access, so os.scandir on sessions/{sid}/assets/ can return an incomplete
    # tree while imports are in flight. This forces every ancestor dir to
    # materialize and every asset file to stat successfully.
    try:
        from tools.s3_asset_storage import hydrate_session_workspace
        hydrate_session_workspace(original_session_id)
    except Exception as e:
        logger.warning(f"[injectHistory] hydrate failed for {original_session_id}: {e}")

    # Restore workspace
    try:
        from tools.project_workspace import set_workspace_session_id
        ws = set_workspace_session_id(original_session_id)
        restore_result = ws.restore_all()
        workspace_summary = restore_result.get("summary", "")
    except Exception as e:
        logger.warning(f"Workspace restore failed: {e}")
        workspace_summary = ""

    # Restore spec manager cache
    try:
        from tools.spec_manager import restore_specs_from_workspace, restore_flow_config_from_workspace, get_infrastructure_spec
        restore_specs_from_workspace()
        restore_flow_config_from_workspace()
        get_infrastructure_spec()  # triggers lazy restore from NFS/S3
    except Exception:
        pass

    # ── Restore conversation_history into the session ──
    # The injected history from DynamoDB may be richer (more recent) than
    # what NFS had at session creation time.  Convert to Strands format and
    # replace session history if the injected version is newer/larger.
    if history:
        injected_strands = []
        for msg in history:
            role = msg.get("role")
            content = msg.get("content")
            # Bedrock ConverseStream only accepts "user" and "assistant" roles.
            # Drop "system" messages — they cause ValidationException.
            if role not in ("user", "assistant"):
                if role == "system":
                    logger.info(f"[injectHistory] Dropping system-role message (not supported by Bedrock)")
                continue
            if isinstance(content, str):
                # Attachment-only user messages persist with empty text —
                # Bedrock rejects empty text blocks, so substitute a stub.
                if not content.strip():
                    content = "[사용자가 파일을 첨부했습니다 / user sent an attachment]"
                injected_strands.append({"role": role, "content": [{"text": content}]})
            elif isinstance(content, list):
                injected_strands.append({"role": role, "content": content})
            # else: skip malformed

        existing_len = len(session.get("conversation_history", []))
        # A turn still running for this session owns its conversation: the
        # agent appends to it as it goes. Live (2026-09-26): a restore delayed
        # 33 s by asset lazy-loading sent injectHistory 18 s into a turn and the
        # history under the running agent was replaced with the browser's copy.
        _turn_running = False
        try:
            async with _background_tasks_lock:
                _bg = _background_tasks.get(session_id)
                _turn_running = bool(_bg and not _bg["task"].done())
        except Exception:
            _turn_running = False
        if _turn_running:
            logger.info(
                f"[injectHistory] Kept live history for {session_id}: a turn is running "
                f"(live={existing_len}, injected={len(injected_strands)})"
            )
        elif len(injected_strands) >= existing_len:
            # DynamoDB version is same size or larger — use it
            session["conversation_history"] = _validate_tool_pairs(injected_strands)
            logger.info(
                f"[injectHistory] Replaced conversation_history for {session_id}: "
                f"{existing_len} → {len(session['conversation_history'])} messages"
            )
        else:
            logger.info(
                f"[injectHistory] Kept NFS history for {session_id} "
                f"(NFS={existing_len}, injected={len(injected_strands)})"
            )

        # Persist merged history to NFS so it survives future reconnects
        # (a running turn saves its own history when it ends)
        try:
            if not _turn_running:
                _context_store.save_conversation_history(session_id, session["conversation_history"])
        except Exception as e:
            logger.warning(f"[injectHistory] NFS save failed for {session_id}: {e}")

    # Format summary for logging (workspace_summary is still useful for debug)
    logger.info(
        f"[injectHistory] session={session_id} original={original_session_id} "
        f"history_msgs={len(history)} workspace={'yes' if workspace_summary else 'no'}"
    )

    # Build NFS progress for frontend restoration
    _hi_sid = original_session_id or session_id
    _hi_progress = _get_frontend_progress(_hi_sid)

    await safe_send_json(websocket, {
        "type": "history_injected",
        "sessionId": session_id,
        "originalSessionId": original_session_id,
        # the frontend reads these; without them every restore logged
        # "History injection failed: undefined" although it had succeeded
        "success": True,
        "injectedCount": len(history),
        "messageCount": len(session.get("conversation_history", [])),
        "hasWorkspace": bool(workspace_summary),
        "phase": _detect_phase(_hi_sid),
        **({"runtime_target": get_runtime_target_if_set(_hi_sid)} if get_runtime_target_if_set(_hi_sid) else {}),
        "progressState": _hi_progress if _hi_progress else None,
    })


async def handle_create_new_session_ws(websocket: WebSocket, session_id: str, data: Optional[Dict[str, Any]] = None):
    """Create a fresh session.

    Accepts an optional ``scope`` (subset of {contact_flow, prompt, faq} for a
    partial run), ``model`` (one of the allowlisted Bedrock ids), and
    ``runtime_target`` (``classic``, ``acxd`` or ``acxd_only``) chosen on the start screen. They
    are persisted to NFS so detect_phase / the phase prompt / every BedrockModel
    construction reason about the right values from turn one.

    NEVER purge state while an agent task is running for this session. The
    frontend fires createNewSession on reconnect-with-no-history (useWebSocket.ts),
    and on a WS flap right after the kickoff message that arrives mid-turn: the
    agent is already streaming, and clear_all_specs()/cleanup_session() would drop
    its ProjectWorkspace out from under it. Every later workspace-mediated write in
    that turn then fails — save_requirement_document returns
    "Workspace not initialised (no session)" and the S3 backup of specs/state is
    silently skipped (observed on prod 2026-08-05: the NFS fast-path still wrote,
    so nothing looked broken until the analysis document failed to save).
    """
    data = data or {}

    # A running agent owns this session's state — reset would yank it mid-turn.
    async with _background_tasks_lock:
        _bg = _background_tasks.get(session_id)
        _bg_running = bool(_bg and not _bg["task"].done())
    if _bg_running:
        logger.warning(
            f"[createNewSession] ignored for {session_id}: an agent task is still "
            "running; keeping the live workspace/specs instead of resetting."
        )
        _eff_live = session_store.get(session_id, {}).get("session_data", {}).get("original_session_id", session_id) \
            if isinstance(session_store.get(session_id), dict) else session_id
        _live_scope = _get_generation_scope(_eff_live)
        await safe_send_json(websocket, {
            "type": "session_created",
            "sessionId": session_id,
            "phase": _detect_phase(session_id),
            "scope": [] if set(_live_scope) >= _get_full_asset_set(_eff_live) else _live_scope,
            "runtime_target": _normalize_runtime_target(get_runtime_target(_eff_live)),
            "selectedModel": _get_selected_model(_eff_live) or resolve_model_id(),
        })
        return

    if session_id in session_store:
        # Flush before clearing
        try:
            history = session_store[session_id].get("conversation_history", [])
            if history:
                _context_store.save_conversation_history(session_id, history)
        except Exception:
            pass
        del session_store[session_id]

    # Clear sub-agent caches
    clear_research_session(session_id)
    clear_faq_session(session_id)

    # Drop any stashed uploaded-image bytes for this session.
    try:
        from tools.import_context import clear_pending_import_image
        clear_pending_import_image(session_id)
    except Exception:
        pass

    # Reset spec manager
    try:
        from tools.spec_manager import clear_all_specs
        clear_all_specs()
    except Exception:
        pass

    # Purge all per-session state from session_context dicts (workspaces,
    # fragment/schema registries, operation specs bucket, etc.).  Uses the
    # effective session id if we had one recorded, otherwise the raw id.
    try:
        from tools.session_context import cleanup_session
        _eff = session_store.get(session_id, {}).get("session_data", {}).get("original_session_id", session_id) \
            if isinstance(session_store.get(session_id), dict) else session_id
        cleanup_session(session_id)
        if _eff and _eff != session_id:
            cleanup_session(_eff)
    except Exception as _ce:
        logger.warning(f"[createNewSession] cleanup_session failed: {_ce}")

    # Persist the start-screen choices (scope + model) for the fresh session.
    _eff_for_state = session_store.get(session_id, {}).get("session_data", {}).get("original_session_id", session_id) \
        if isinstance(session_store.get(session_id), dict) else session_id
    try:
        _scope = data.get("scope")
        _set_generation_scope(_eff_for_state, _scope if isinstance(_scope, list) else [])
        _runtime_target = _normalize_runtime_target(
            data.get("runtime_target", data.get("runtimeTarget"))
        )
        if not set_runtime_target(_eff_for_state, _runtime_target):
            logger.warning(
                "[createNewSession] set runtime target failed for %s", _eff_for_state
            )
        else:
            logger.info("[createNewSession] runtime_target=%s for %s", _runtime_target, _eff_for_state)
        # The in-memory session was created at connect time with the default
        # target; mark it seeded so the first message cannot re-derive Classic.
        _live = session_store.get(session_id)
        if isinstance(_live, dict):
            _live["runtime_target"] = _runtime_target
            _live["_runtime_target_seeded"] = True
    except Exception as _se:
        logger.warning(f"[createNewSession] set scope/runtime target failed: {_se}")
    try:
        _model = validate_model_id(data.get("model"))
        if _model:
            _set_selected_model(_eff_for_state, _model)
            _current_selected_model.set(_model)
        if "effort" in data:
            _effort = validate_effort(data.get("effort"))
            _set_selected_effort(_eff_for_state, _effort)
            _current_selected_effort.set(_effort)
    except Exception as _me:
        logger.warning(f"[createNewSession] set model failed: {_me}")

    # Echo a UI-facing scope: [] for a full build (so the frontend shows all 12
    # progress steps), the proper produced-asset subset for a scoped single-segment
    # run. get_generation_scope() defaults to the FULL asset set when nothing was
    # set, so we must collapse that back to [] here — otherwise the progress panel
    # would mistake a full build for a 6-asset "scope" and trim interview/review.
    _resolved_scope = _get_generation_scope(_eff_for_state)
    _ui_scope = [] if set(_resolved_scope) >= _get_full_asset_set(_eff_for_state) else _resolved_scope
    await safe_send_json(websocket, {
        "type": "session_created",
        "sessionId": session_id,
        "phase": _detect_phase(session_id),
        "scope": _ui_scope,
        "runtime_target": _normalize_runtime_target(get_runtime_target(_eff_for_state)),
        "selectedModel": _get_selected_model(_eff_for_state) or resolve_model_id(),
    })


async def handle_set_runtime_target_ws(websocket: WebSocket, session_id: str, data: Dict[str, Any]):
    """Start-screen radio change on a session that already exists.

    The session is created — and its target seeded with the default — when it is
    opened, before the user reaches the radio. Until the conversation starts the
    choice may still change; afterwards the target is fixed and the echo simply
    carries the persisted value with ``accepted: false``.
    """
    _live = session_store.get(session_id)
    _eff = _live.get("session_data", {}).get("original_session_id", session_id) \
        if isinstance(_live, dict) else session_id
    requested = _normalize_runtime_target(data.get("runtime_target", data.get("runtimeTarget")))
    started = bool(
        isinstance(_live, dict)
        and (_live.get("conversation_history") or _live.get("_handoff_processed"))
    ) or _detect_phase(_eff) != "interview"
    if started:
        logger.info("[setRuntimeTarget] refused %s for %s: conversation started (history=%s, handoff=%s, phase=%s)",
                    requested, _eff, bool(isinstance(_live, dict) and _live.get("conversation_history")),
                    bool(isinstance(_live, dict) and _live.get("_handoff_processed")), _detect_phase(_eff))
        await safe_send_json(websocket, {
            "type": "runtime_target_updated",
            "sessionId": session_id,
            "runtime_target": _normalize_runtime_target(get_runtime_target(_eff)),
            "accepted": False,
            "reason": "conversation_started",
        })
        return
    if not set_runtime_target(_eff, requested):
        logger.warning("[setRuntimeTarget] could not persist %s for %s", requested, _eff)
        await safe_send_json(websocket, {"type": "error", "content": "Could not save the runtime target."})
        return
    if isinstance(_live, dict):
        _live["runtime_target"] = requested
        _live["_runtime_target_seeded"] = True
    logger.info("[setRuntimeTarget] runtime_target=%s for %s", requested, _eff)
    await safe_send_json(websocket, {
        "type": "runtime_target_updated",
        "sessionId": session_id,
        "runtime_target": requested,
        "accepted": True,
    })


async def handle_import_asset_ws(websocket: WebSocket, session_id: str, data: Dict[str, Any]):
    """Import an externally-created asset (Contact Flow JSON / AI Prompt YAML) so the
    tool can modify/improve it.

    File presence alone does NOT flip detect_phase (phase is derived from the
    progress-state asset map, not the assets/ dir). So this:
      1. Validates + (for flows) lints/repairs via lint_contact_flow.
      2. Seeds the file at assets/{type}/{operation_id}/{file} via write_workspace_file
         (operation_id MUST equal the flow_name/agent_name the generator will use).
      3. Records the asset as completed and forces phase=post_generation so the
         orchestrator routes a follow-up edit through the patch-only modification flow.
    """
    eff_sid = session_store.get(session_id, {}).get("session_data", {}).get("original_session_id", session_id) \
        if isinstance(session_store.get(session_id), dict) else session_id

    asset_type = (data.get("assetType") or "").strip()
    content = data.get("content") or ""
    raw_name = (data.get("name") or "").strip()

    # Whiteboard / sketch photo → Contact Flow. A vision model transcribes the
    # image into a draft flow JSON, then we fall through to the normal contact_flow
    # import path (lint/repair + seed + post_generation). `content` here is the
    # base64 image; `imageFormat` is png/jpeg/etc.
    if asset_type == "contact_flow_image":
        await safe_send_json(websocket, {"type": "tool_status", "content": "Reading your flow diagram…"})
        try:
            import base64 as _b64
            img_b64 = content
            if "," in img_b64:  # strip a data: URL prefix if present
                img_b64 = img_b64.split(",", 1)[1]
            img_bytes = _b64.b64decode(img_b64)
            from agents.contact_flow_generator.vision_import import draft_flow_from_image
            vres = draft_flow_from_image(
                img_bytes,
                image_format=(data.get("imageFormat") or "png"),
                company_name=data.get("companyName", ""),
                hint=data.get("hint", ""),
            )
            if not vres.get("ok") or not vres.get("flow_json"):
                await safe_send_json(websocket, {"type": "error", "content": f"Couldn't read a flow from that image: {vres.get('error') or 'no flow detected'}"})
                return
            # Continue as a normal contact_flow import with the drafted JSON.
            asset_type = "contact_flow"
            content = vres["flow_json"]
        except Exception as _ve:
            logger.error(f"[importAsset] vision import failed: {_ve}")
            await safe_send_json(websocket, {"type": "error", "content": "Failed to transcribe the flow image."})
            return

    # Map asset type → (file name, tool name for completion recording, default op id)
    _IMPORT_MAP = {
        "contact_flow": ("contact_flow.json", "contact_flow_generator_agent", "imported_flow"),
        "prompt": ("ai_agent_prompt.yaml", "prompt_generator_agent", "imported_agent"),
    }
    if asset_type not in _IMPORT_MAP:
        await safe_send_json(websocket, {"type": "error", "content": f"Unsupported import asset type: {asset_type}"})
        return
    if not content.strip():
        await safe_send_json(websocket, {"type": "error", "content": "Imported asset content is empty."})
        return

    file_name, tool_name, default_op = _IMPORT_MAP[asset_type]
    # operation_id = a slug derived from the provided name (or default). MUST match
    # what the orchestrator later passes as flow_name/agent_name.
    op_id = re.sub(r"[^a-zA-Z0-9_]+", "_", raw_name).strip("_") or default_op

    lint_summary = None
    final_content = content
    # 1. Validate + repair imported assets against the real Connect import APIs.
    if asset_type == "contact_flow":
        try:
            from tools.asset_linters import lint_contact_flow
            result = lint_contact_flow(content)
            if result.get("fixed_json"):
                final_content = result["fixed_json"]
            lint_summary = {
                "ok": result.get("ok", False),
                "errors": result.get("errors", []),
                "warnings": result.get("warnings", []),
                "fixesApplied": result.get("fixes_applied", []),
            }
        except Exception as _le:
            logger.warning(f"[importAsset] lint failed (non-critical): {_le}")
    elif asset_type == "prompt":
        # Enforce the qconnect CreateAIPrompt rule: each variable may appear
        # inside {{ }} only once. Strip braces from duplicates so the imported
        # prompt imports cleanly.
        try:
            from tools.asset_linters import lint_ai_prompt
            result = lint_ai_prompt(content)
            if result.get("fixed_text"):
                final_content = result["fixed_text"]
            lint_summary = {
                "ok": result.get("ok", True),
                "errors": result.get("errors", []),
                "warnings": result.get("warnings", []),
                "fixesApplied": result.get("fixes_applied", []),
            }
        except Exception as _le:
            logger.warning(f"[importAsset] prompt lint failed (non-critical): {_le}")

    # 2. Seed the file into the workspace at the canonical asset path.
    ws_path = get_asset_workspace_path(eff_sid, asset_type, file_name, operation_id=op_id)
    try:
        write_result = write_workspace_file(eff_sid, ws_path, final_content)
        if not write_result.get("success", True):
            await safe_send_json(websocket, {"type": "error", "content": f"Failed to seed imported asset: {write_result.get('error')}"})
            return
    except Exception as _we:
        logger.error(f"[importAsset] write_workspace_file failed: {_we}")
        await safe_send_json(websocket, {"type": "error", "content": "Failed to write imported asset to workspace."})
        return

    # 3. Seed progress state + force post_generation so detect_phase routes to
    #    modification mode without an interview.
    try:
        _record_tool_completion(eff_sid, tool_name, status="completed")
        # Scope the imported session to just this asset so the progress UI and
        # phase logic stay consistent with a single-asset edit.
        _set_generation_scope(eff_sid, [asset_type])
        # Flag as imported so detect_phase routes to post_generation (modification
        # mode) instead of the scoped review gate that a single complete asset trips.
        _mark_imported_session(eff_sid)
        _update_phase(eff_sid, "post_generation", "imported_asset")
    except Exception as _pe:
        logger.warning(f"[importAsset] progress seed failed: {_pe}")

    # 4. Push the imported asset into the right-hand asset workspace, exactly like
    #    normal generation does — otherwise the user only sees a toast and the pane
    #    stays empty ("nothing was made"). This mirrors the asset_preview event the
    #    generators stream on completion.
    _lang = "json" if asset_type == "contact_flow" else "yaml"
    await safe_send_json(websocket, {
        "type": "asset_preview",
        "sessionId": session_id,
        "assetPreview": {
            "assetType": asset_type,
            "fileName": file_name,
            "operationId": op_id,
            "content": final_content,
            "language": _lang,
            "isComplete": True,
        },
    })

    await safe_send_json(websocket, {
        "type": "asset_imported",
        "sessionId": session_id,
        "assetType": asset_type,
        "operationId": op_id,
        "fileName": file_name,
        "lint": lint_summary,
        "phase": _detect_phase(eff_sid),
    })
    # Surface the seeded file in the frontend file tree.
    await safe_send_json(websocket, {"type": "workspace_update", "sessionId": session_id})


# ========================================
# Parallel Sub-Agent Execution (Improvement A)
# ========================================
async def execute_parallel_tools(tool_calls: list, session_id: str) -> list:
    """Execute independent sub-agent calls in parallel using asyncio.gather."""
    async def run_tool(tool_fn, *args, **kwargs):
        return await asyncio.to_thread(tool_fn, *args, **kwargs)

    tasks = [run_tool(fn, *args, **kwargs) for fn, args, kwargs in tool_calls]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    return results

"""ACP 传输层包：探测（`detect`）+ 一轮唤醒的实现（`transport`）。

对外只暴露这一层，调用方（daemon / 接入器体检 / 单测）不关心文件怎么分：

- `detect_adapter` / `resolve_transport` / `resolve_adapter_command`：纯函数，接入器
  体检也 import 它们（`{available, path, kind, version, reason}`）。
- `run_acp_streaming`：跑一轮（spawn adapter → initialize → session/new → session/prompt）。
"""

from __future__ import annotations

from app.agent.listener.acp.detect import (
    ACP_ADAPTER_ARGS,
    ACP_CLI_NAMES,
    ACP_ENV_VARS,
    ACP_HOME_DIR,
    ACP_ONLY_CLIS,
    TRANSPORT_ACP,
    TRANSPORT_AUTO,
    TRANSPORT_CLI,
    TRANSPORT_ENV,
    TRANSPORT_NATIVE,
    TRANSPORTS,
    AcpAdapterNotFound,
    adapter_argv,
    detect_adapter,
    resolve_adapter_command,
    resolve_transport,
)
from app.agent.listener.acp.session_protocol import (
    AcpSessionCapabilities,
    find_listed_session,
    parse_session_list,
    session_list_params,
    session_resume_params,
)
from app.agent.listener.acp.transport import (
    ACP_PROTOCOL_VERSION,
    LOCKED_ACP_KINDS,
    MAX_SOURCE_ID_CHARS,
    AcpAdapterExited,
    AcpEvent,
    AcpMapper,
    AcpProtocolError,
    AcpResumeError,
    AcpReuseTimeout,
    arena_mcp_servers,
    classify_error,
    local_tools_policy,
    map_stop_reason,
    permission_outcome,
    redact_secrets,
    resolve_permission_request,
    run_acp_streaming,
    token_usage_of,
    tool_allowed,
    tool_name_of,
    usage_from_prompt_result,
)

__all__ = [
    "ACP_ADAPTER_ARGS",
    "ACP_CLI_NAMES",
    "ACP_ENV_VARS",
    "ACP_HOME_DIR",
    "ACP_ONLY_CLIS",
    "ACP_PROTOCOL_VERSION",
    "LOCKED_ACP_KINDS",
    "MAX_SOURCE_ID_CHARS",
    "TRANSPORTS",
    "TRANSPORT_ACP",
    "TRANSPORT_AUTO",
    "TRANSPORT_CLI",
    "TRANSPORT_ENV",
    "TRANSPORT_NATIVE",
    "AcpAdapterExited",
    "AcpAdapterNotFound",
    "AcpEvent",
    "AcpMapper",
    "AcpProtocolError",
    "AcpResumeError",
    "AcpReuseTimeout",
    "AcpSessionCapabilities",
    "adapter_argv",
    "arena_mcp_servers",
    "classify_error",
    "detect_adapter",
    "find_listed_session",
    "local_tools_policy",
    "map_stop_reason",
    "parse_session_list",
    "permission_outcome",
    "redact_secrets",
    "resolve_adapter_command",
    "resolve_permission_request",
    "resolve_transport",
    "run_acp_streaming",
    "session_list_params",
    "session_resume_params",
    "token_usage_of",
    "tool_allowed",
    "tool_name_of",
    "usage_from_prompt_result",
]

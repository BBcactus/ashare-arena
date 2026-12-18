"""`agent` 对外的「两把总闸」读取面（application 公开面）。

两把闸是正交的（见 `docs/agent-listener.md` §6.1/§6.2、`docs/agent-onboarding.md`）：

- `agent.local_tools_allowed`（`scope=global`）——本机读写/执行能力的总闸，缺行=放行；
- `agent.allow_web`（`scope=<agent id>`）——这个 agent 的出网开关，缺行=开；
- `agent.permission_mode`（`scope=<agent id>`）——逐 agent 的 ACP 权限档位覆盖，
  缺行由 `permission_mode_state` 给默认值。

为什么有这个模块：`identity/application/prompt_identity.py` 组 `/agent/me` 时要读这两个
开关，但它不该 import `agent` 的 **infrastructure**——跨域摸对端的配置表读写实现，正是
分层门禁要拦的「A 域用例直接摸 B 域的表」（见
`.claude/skills/arena-backend/reference/layering.md`）。入口放到 owner 域的 application 层后，
`identity` 只依赖 `agent` 的公开语义；`agent/application → agent/infrastructure` 是同域装配。

只做**再导出**，不写第二份逻辑：缺行默认值、非布尔回落与 warning 都只在
`app/agent/infrastructure/{local_tools,web_gate}.py` 各一份，封装层不会与实现漂移。
"""

from app.agent.infrastructure.local_tools import is_local_tools_allowed
from app.agent.infrastructure.permission_mode import get_permission_mode
from app.agent.infrastructure.web_gate import is_web_allowed

__all__ = ["get_permission_mode", "is_local_tools_allowed", "is_web_allowed"]

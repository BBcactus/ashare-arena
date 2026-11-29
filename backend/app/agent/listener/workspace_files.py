"""listener 首次连接时，按已验证的服务端身份补齐工作区文件。"""

from pathlib import Path

from app.agent.domain.memory_files import MEMORY_ROOT_PATH, sha256_of
from app.agent.listener.memory_files import load_meta, save_meta


def _create_file(path: Path, content: str) -> bool:
    try:
        stream = path.open("x", encoding="utf-8", newline="\n")
    except FileExistsError:
        return False
    with stream:
        stream.write(content)
    return True


def initialize_workspace_files(agent_dir: Path, cli: str, name: str) -> None:
    (agent_dir / "memory").mkdir(parents=True, exist_ok=True)
    agents = (
        f"# {name}\n\n你是 {name}，这里是你在 Arena 的长期工作区。\n\n"
        "阅读 `SOUL.md` 了解你与 owner 的长期协作约定。对话中明确了新的长期职责、"
        "工作方式或边界时，主动更新该文件。交易角色、打法和权限由平台配置，"
        "以本轮 system prompt 为准，请勿抄入 SOUL.md。\n\n"
        "在 `MEMORY.md` 中每行记一个事实，注明日期，及时更新失效的条目。"
        "详情放在 `memory/<topic>.md`，在入口文件中留下索引。不要记录密钥。\n\n"
        "通过 Arena 工具查询立场（`desk_get`）、日记（`note_list`）、"
        "计划（`plan_list`）和议程（`agenda_list`）。\n"
    )
    if cli == "claude":
        _create_file(agent_dir / "CLAUDE.md", "@AGENTS.md\n")

    seeds = {
        "AGENTS.md": agents,
        "SOUL.md": f"# {name}\n\n## 长期职责\n\n## 工作方式\n\n## 与 owner 约定的边界\n",
        MEMORY_ROOT_PATH: "# 长期记忆\n",
    }
    # 仅本次新建的文件可作为干净模板，被首次下发覆盖。
    created = {
        path: {"version": 0, "sha256": sha256_of(content)}
        for path, content in seeds.items()
        if _create_file(agent_dir / path, content)
    }
    if created:
        meta = load_meta(agent_dir)
        meta["files"].update(created)
        save_meta(agent_dir, meta)

"""DSH profile 里的自定义模型/provider 继承到官方 ACP。

**问题**：DSH 的桌面/无头 profile 把用户自己的 OpenAI 兼容网关写在
``$DSH_HOME/profiles/<profile>/cordis.patch.yml``（``llm-pi-ai.providers`` 字典，或
``@deepseek-ai/dsh-llm-pi-ai/provider`` 插入行）与 ``agent-default-model`` 里；而
``@deepseek-ai/dsh-acp-app`` 的官方 patch 把 ``acp`` 行写死成
``{provider: deepseek-official, model: deepseek-v4-flash}``，``profiles/acp`` 默认空。
于是 ``dsh --profile acp`` 只用官方默认模型，用户的自定义网关选不到（须付费/可能余额不足）。

**做法**：只读 DSH home 的 patch 文件（本地配置是唯一真相；不看凭据文件、不解析凭据值），把非 acp 层的
provider 定义与默认模型选择无损翻译成 DSH adapter 可接受的最小 ``--patch`` 输入，追加到
``dsh --profile acp`` 启动参数；Arena 不另存独立模型/凭据配置：

- provider 用 ``@deepseek-ai/dsh-llm-pi-ai/provider`` 行插入（官方 README 推荐的
  「另一个 composition layer 增加路由」方式）；``apiKeyEnv`` 等字段原样引用，凭据仍由
  DSH 运行时按引用从 ``$DSH_HOME/.credentials.yaml`` / 启动环境解析，**这里不读取凭据文件、不打印密钥值**；
  临时 overlay 是每次启动的翻译输入（不做 Arena 持久配置）；若源 profile 自身写了字面凭据
  （例如 ``headers``），只会随原样翻译进入这份临时输入文件，不写库/不打印/不外传。
- 若用户显式配置了默认模型（``agent-default-model``），把它写进 ``acp`` 行的
  ``{provider, model}``，避免被官方默认模型顶掉；acp/home 层已显式配置的 ``acp`` 行优先，
  不覆盖。没有显式默认模型时不猜，保留 ACP 自带默认；自定义 provider 仍进入目录供选择。
- acp/home 层（真正会加载的层）里已经声明的 provider 路由不重复写，保持原样。
- 生成的 overlay 按内容哈希写入**进程级系统临时目录**（``tempfile.mkdtemp(prefix="arena-dsh-overlays-")``，
  尽力 0700/0600，随 Listener 进程退出清理，不写入 Arena 持久目录/数据库），进程参数里是路径；
  同进程内容相同复用路径，内容变化 → 路径变化 → native runtime 的隔离键（含 argv）自动换新进程。

**失败策略**：解析失败 / provider 配置含 ``!!js`` 动态值等无法安全静态继承时返回带原因的
错误，由传输层 fail-closed（不静默回官方默认模型）。用户可设置
``ARENA_DSH_INHERIT_MODELS=0`` 显式关闭继承，此时行为回到只用 DSH 自身已加载的配置。

限制（如实记录，见 ``docs/agent-listener.md``）：DSH ACP 的 ``acp`` 行没有
``reasoningEffort`` 字段；默认推理强度不会随 overlay 传递。模型目录与 ``model`` 选择
仍由 DSH 自己的 ``configOptions`` 广告，Arena 不伪造。
"""

from __future__ import annotations

import atexit
import contextlib
import hashlib
import logging
import os
import re
import shutil
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

logger = logging.getLogger(__name__)

#: 环境变量：允许显式关闭继承（默认开启）。
DSH_INHERIT_ENV = "ARENA_DSH_INHERIT_MODELS"
#: DSH home 重定向（与官方 ``@deepseek-ai/dsh-home-paths`` 一致：非空才生效）。
DSH_HOME_ENV = "DSH_HOME"
PROFILE_PATCH_FILENAME = "cordis.patch.yml"
PROVIDER_ROW_NAME = "@deepseek-ai/dsh-llm-pi-ai/provider"
#: 非 acp profile 的继承优先级（低 → 高；同路由后者覆盖前者）。
INHERITED_PROFILES: tuple[str, ...] = ("sdk", "web", "headless", "desktop")
#: 进程级临时 overlay 目录（首次需要时创建，退出时清理；不是 Arena 持久配置目录）。
_EPHEMERAL_OVERLAY_DIR: Path | None = None
_EPHEMERAL_OVERLAY_PREFIX = "arena-dsh-overlays-"

_DISABLE_VALUES = frozenset({"0", "false", "no", "off", "disable", "disabled"})
#: ACP 行 schema 只认这三个字段（`@deepseek-ai/dsh-acp` 的 AcpConfig）。
_ACP_CONFIG_KEYS = frozenset({"provider", "model", "sessionListPageSize"})


class DshOverlayError(RuntimeError):
    """自定义模型配置无法安全继承（由传输层转成可读错误，不静默降级）。"""


@dataclass(frozen=True)
class DshOverlay:
    """一份合成好的 DSH ACP overlay。

    ``patch_path`` 为空表示不需要 overlay（DSH 自己已加载足够配置，或继承被关闭）。
    ``error`` 非空表示解析/写入失败，调用方必须 fail-closed。
    """

    patch_path: str = ""
    providers: tuple[str, ...] = ()
    default_model: str = ""
    sources: tuple[str, ...] = ()
    error: str = ""


@dataclass(frozen=True)
class _InheritedLayer:
    """单个非 acp profile / active 层的模型相关声明。"""

    providers: dict[str, dict[str, Any]]
    rows: dict[str, tuple[str, dict[str, Any]]]  # route -> (row id, row config)
    acp_config: dict[str, Any] | None = None
    default_selection: dict[str, Any] | None = None
    has_model_declarations: bool = False


class _UnsupportedTag:
    """未知 YAML tag（如 ``!!js``）的占位，不保留表达式文本（可能含密钥/路径）。"""

    __slots__ = ("tag",)

    def __init__(self, tag: str) -> None:
        self.tag = tag

    def __repr__(self) -> str:
        return f"<unsupported tag {self.tag}>"


class _TolerantLoader(yaml.SafeLoader):
    """YAML 1.2 风格的容错 loader。

    - 关闭 YAML 1.1 的 ``on/off/yes/no`` 布尔隐式解析：DSH 用 YAML 1.2（TypeScript ``yaml``），
      ``reasoningEfforts: {off: null}`` 里的 ``off`` 必须是字符串键，不能被 PyYAML 变成
      ``False``（否则写回的 overlay 键名错了）。
    - 不把未加引号的日期字符串解析成 ``date``/``datetime``（DSH schema 的字段都是字符串）。
    - 未知 tag（``!!js`` 等）容忍为占位对象；只有当它出现在 provider 配置里时才拒绝。
    """

    def __init__(self, stream: Any) -> None:
        super().__init__(stream)
        # 复制类级隐式解析器表，不能污染 PyYAML 全局 SafeLoader。
        self.yaml_implicit_resolvers = {
            first: list(resolvers)
            for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
        }
        # 去掉 YAML 1.1 bool（on/off/yes/no）与 timestamp 隐式解析，只保留 true/false。
        bool_re = re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$")
        for first, resolvers in list(self.yaml_implicit_resolvers.items()):
            self.yaml_implicit_resolvers[first] = [
                (tag, regexp)
                for tag, regexp in resolvers
                if tag not in ("tag:yaml.org,2002:bool", "tag:yaml.org,2002:timestamp")
            ]
        self.yaml_implicit_resolvers.setdefault("t", []).append(("tag:yaml.org,2002:bool", bool_re))
        self.yaml_implicit_resolvers.setdefault("f", []).append(("tag:yaml.org,2002:bool", bool_re))


def _construct_unknown_tag(loader: yaml.Loader, tag_suffix: str, node: yaml.Node) -> Any:
    # 不构造表达式内容（可能含凭据）；只消费节点返回占位。
    return _UnsupportedTag(tag_suffix)


_TolerantLoader.add_multi_constructor("tag:yaml.org,2002:", _construct_unknown_tag)
_TolerantLoader.add_multi_constructor("!", _construct_unknown_tag)


def _load_patch_file(path: Path, label: str) -> list[Any]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise DshOverlayError(f"读取 DSH 配置 {label} 失败：{type(exc).__name__}: {exc}") from exc
    try:
        data = yaml.load(text, Loader=_TolerantLoader)
    except yaml.YAMLError as exc:
        raise DshOverlayError(f"解析 DSH 配置 {label} 失败（YAML）：{type(exc).__name__}") from exc
    if data is None:
        return []
    if not isinstance(data, list):
        raise DshOverlayError(f"DSH 配置 {label} 顶层不是 patch 列表（{type(data).__name__}）")
    return data


def _plain_config(value: Any, *, path: str) -> Any:
    """把 YAML 值转成可安全重写的纯数据；遇到未知 tag 给出准确路径。"""
    if isinstance(value, _UnsupportedTag):
        raise DshOverlayError(
            f"DSH 模型配置 {path} 含不支持的动态 YAML tag（!!{value.tag.rstrip(':')}），"
            "无法静态继承；请改成静态配置，或设 ARENA_DSH_INHERIT_MODELS=0 关闭继承"
        )
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise DshOverlayError(
                    f"DSH 模型配置 {path} 含非字符串键（{type(key).__name__}），无法继承"
                )
            out[key] = _plain_config(item, path=f"{path}.{key}")
        return out
    if isinstance(value, (list, tuple)):
        return [_plain_config(item, path=f"{path}[{idx}]") for idx, item in enumerate(value)]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (set, frozenset)):
        # 明确拒绝集合等非 JSON 类型（DSH 配置 schema 不会用到）。
        raise DshOverlayError(f"DSH 模型配置 {path} 含不支持的值类型 {type(value).__name__}")
    raise DshOverlayError(f"DSH 模型配置 {path} 含不支持的值类型 {type(value).__name__}")


def _as_mapping(value: Any) -> dict[str, Any] | None:
    return value if isinstance(value, dict) else None


def _insert_entries(entry: dict[str, Any]) -> list[dict[str, Any]]:
    """展开 ``- insert: [{...}]`` / ``- insert: {...}`` 的插入行。"""
    raw = entry.get("insert")
    if isinstance(raw, dict):
        return [raw]
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    return []


def _nonempty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _parse_layer(entries: Sequence[Any], *, label: str) -> _InheritedLayer:
    """扫描一层 patch：只提取 llm-pi-ai providers、agent-default-model、acp 行。"""
    providers: dict[str, dict[str, Any]] = {}
    rows: dict[str, tuple[str, dict[str, Any]]] = {}
    row_providers: dict[str, dict[str, Any]] = {}
    acp_config: dict[str, Any] | None = None
    default_selection: dict[str, Any] | None = None
    declared = False

    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            continue
        if entry.get("disabled") is True:
            continue
        inserted = _insert_entries(entry)
        if inserted:
            for row in inserted:
                if row.get("disabled") is True:
                    continue
                if row.get("name") != PROVIDER_ROW_NAME:
                    continue
                config = _as_mapping(row.get("config"))
                if config is None:
                    continue
                route = config.get("provider")
                if not _nonempty_str(route):
                    raise DshOverlayError(
                        f"DSH 配置 {label} 的 provider 行缺 provider 字段（第 {index + 1} 项）"
                    )
                plain = _plain_config(config, path=f"{label}[{index}].config")
                row_id = str(row.get("id") or f"llm-pi-ai-{route}")
                profile_fields = {k: v for k, v in plain.items() if k != "provider"}
                row_providers[str(route)] = profile_fields
                providers[str(route)] = profile_fields
                rows[str(route)] = (row_id, plain)
                declared = True
            continue

        entry_id = entry.get("id")
        config = _as_mapping(entry.get("config"))
        if entry_id == "llm-pi-ai" and config is not None:
            raw_providers = config.get("providers")
            # 同一层后写的 llm-pi-ai 行整块替换 providers 字典；provider 插入行是独立
            # 服务行，不随字典清空，且同路由时行覆盖字典项（官方 README 语义）。
            replaced: dict[str, dict[str, Any]] = {}
            if isinstance(raw_providers, dict):
                plain_providers = _plain_config(
                    raw_providers, path=f"{label}[{index}].config.providers"
                )
                for route, profile in plain_providers.items():
                    if not isinstance(profile, dict):
                        continue
                    # provider 字典 key 是路由名；profile 里不需要（也不该有）provider 字段。
                    replaced[str(route)] = dict(profile)
                    declared = True
            providers = {**replaced, **row_providers}
        elif entry_id == "agent-default-model" and config is not None:
            plain = _plain_config(config, path=f"{label}[{index}].config")
            if _nonempty_str(plain.get("provider")) and _nonempty_str(plain.get("model")):
                default_selection = {
                    "provider": str(plain["provider"]).strip(),
                    "model": str(plain["model"]).strip(),
                }
                declared = True
        elif entry_id == "acp" and config is not None:
            plain = _plain_config(config, path=f"{label}[{index}].config")
            # 只保留 ACP schema 字段，别把未知/非 STRING 值带进 overlay 让 DSH 报错。
            acp_config = {key: value for key, value in plain.items() if key in _ACP_CONFIG_KEYS}
            declared = True

    return _InheritedLayer(
        providers=providers,
        rows=rows,
        acp_config=acp_config,
        default_selection=default_selection,
        has_model_declarations=declared,
    )


def resolve_dsh_home(
    *,
    env: Mapping[str, str] | None = None,
    home: Path | str | None = None,
) -> Path:
    """DSH home：显式 ``home`` > 非空 ``$DSH_HOME`` > ``~/.dsh``（与官方一致）。"""
    if home is not None:
        return Path(home).expanduser()
    environ = env if env is not None else os.environ
    raw = (environ.get(DSH_HOME_ENV) or "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".dsh"


def _inherit_enabled(env: Mapping[str, str]) -> bool:
    raw = (env.get(DSH_INHERIT_ENV) or "").strip().lower()
    return raw not in _DISABLE_VALUES


def _profile_patch_path(dsh_home: Path, profile: str) -> Path:
    return dsh_home / "profiles" / profile / PROFILE_PATCH_FILENAME


def _home_patch_path(dsh_home: Path) -> Path:
    return dsh_home / PROFILE_PATCH_FILENAME


def _relative_label(dsh_home: Path, path: Path) -> str:
    try:
        return path.relative_to(dsh_home).as_posix()
    except ValueError:
        return path.name


def _default_selection_of(layers: Sequence[_InheritedLayer]) -> dict[str, Any] | None:
    for layer in reversed(layers):
        if layer.default_selection is not None:
            return layer.default_selection
    return None


def _acp_row_id(route: str, used_ids: set[str]) -> str:
    slug = re.sub(r"[^a-z0-9_-]+", "-", route.lower()).strip("-") or "provider"
    slug = slug[:40]
    digest = hashlib.sha256(route.encode("utf-8")).hexdigest()[:6]
    row_id = f"llm-pi-ai-arena-inherit-{slug}-{digest}"
    suffix = 1
    while row_id in used_ids:
        suffix += 1
        row_id = f"llm-pi-ai-arena-inherit-{slug}-{digest}-{suffix}"
    used_ids.add(row_id)
    return row_id


def _build_overlay_entries(
    *,
    inherited_providers: Mapping[str, dict[str, Any]],
    active_config: dict[str, Any] | None,
    default_selection: dict[str, Any] | None,
    active_row_ids: set[str],
) -> tuple[list[dict[str, Any]], tuple[str, ...], str]:
    """生成 patch 列表：provider 行 + 可选 acp 默认模型覆盖。"""
    entries: list[dict[str, Any]] = []
    provider_routes = tuple(inherited_providers.keys())
    used_ids = set(active_row_ids)
    for route, profile in inherited_providers.items():
        row_config = {"provider": route, **profile}
        row_id = _acp_row_id(route, used_ids)
        entries.append(
            {
                "insert": [
                    {
                        "id": row_id,
                        "name": PROVIDER_ROW_NAME,
                        "config": row_config,
                    }
                ]
            }
        )

    default_model = ""
    if default_selection is not None:
        default_model = f"{default_selection['provider']}/{default_selection['model']}"
        active_provider = (active_config or {}).get("provider")
        active_model = (active_config or {}).get("model")
        explicit_active = _nonempty_str(active_provider) and _nonempty_str(active_model)
        if not explicit_active:
            # 保留 active 层 acp 行的其它字段（如 sessionListPageSize）；整行替换语义。
            merged = dict(active_config or {})
            merged["provider"] = default_selection["provider"]
            merged["model"] = default_selection["model"]
            entries.append({"id": "acp", "config": merged})
        else:
            default_model = ""  # active 层显式 acp 行优先，不覆盖
    return entries, provider_routes, default_model


def _dump_overlay(entries: Sequence[dict[str, Any]]) -> str:
    header = (
        "# Arena Listener 根据本机 DSH profile 临时翻译的 --patch 输入（非持久配置，请勿手工编辑/提交/外传）。\n"
        "# 本地 DSH 配置是唯一真相；原样携带 provider 路由/模型与凭据引用（如 apiKeyEnv）。\n"
        "# 进程退出时由 Listener 清理；若源 profile 自身写了字面凭据也会随翻译进入本临时文件。\n"
    )
    body = yaml.safe_dump(
        list(entries),
        sort_keys=False,
        allow_unicode=True,
        default_flow_style=False,
    )
    return header + body


def _runtime_overlay_dir() -> Path:
    """惰性创建本次进程的临时 overlay 目录，并在进程退出时清理。"""
    global _EPHEMERAL_OVERLAY_DIR
    if _EPHEMERAL_OVERLAY_DIR is None or not _EPHEMERAL_OVERLAY_DIR.is_dir():
        directory = Path(tempfile.mkdtemp(prefix=_EPHEMERAL_OVERLAY_PREFIX))
        with contextlib.suppress(OSError):
            os.chmod(directory, 0o700)
        atexit.register(shutil.rmtree, directory, ignore_errors=True)
        _EPHEMERAL_OVERLAY_DIR = directory
    return _EPHEMERAL_OVERLAY_DIR


def _write_private_overlay(content: str, directory: Path) -> Path:
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()[:16]
    filename = f"dsh-models-{digest}.yml"
    path = directory / filename
    if path.is_file():
        try:
            if path.read_text(encoding="utf-8") == content:
                return path
        except OSError:
            pass
    try:
        directory.mkdir(parents=True, exist_ok=True)
        # Windows 上 chmod 语义有限；失败不阻断，POSIX 上确保 0700/0600。
        with contextlib.suppress(OSError):
            os.chmod(directory, 0o700)
        tmp_path = directory / f".{filename}.{os.getpid()}.tmp"
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(content)
        except BaseException:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)
            raise
        with contextlib.suppress(OSError):
            os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
        with contextlib.suppress(OSError):
            os.chmod(path, 0o600)
        return path
    except OSError as exc:
        raise DshOverlayError(
            f"写入 DSH 模型继承 overlay 失败（{directory.name}）：{type(exc).__name__}: {exc}"
        ) from exc


def resolve_dsh_overlay(
    *,
    env: Mapping[str, str] | None = None,
    home: Path | str | None = None,
    overlay_dir: Path | str | None = None,
) -> DshOverlay | None:
    """读取 DSH 本机配置并合成 ACP overlay。

    - 继承关闭（``ARENA_DSH_INHERIT_MODELS=0``）→ ``None``（不生成、不改参数）。
    - 没有可继承的 provider / 默认模型 → ``None``。
    - 解析/写入失败 → 抛 :class:`DshOverlayError`，调用方必须显示错误并 fail-closed。
    """
    environ = env if env is not None else os.environ
    if not _inherit_enabled(environ):
        logger.info("DSH 自定义模型继承已关闭（%s）", DSH_INHERIT_ENV)
        return None

    dsh_home = resolve_dsh_home(env=environ, home=home)

    # 1) 真正会加载的层：acp profile 自己的 patch，再叠加 home patch（profile-boot 顺序）。
    acp_path = _profile_patch_path(dsh_home, "acp")
    home_path = _home_patch_path(dsh_home)
    active_entries: list[Any] = []
    sources: list[str] = []
    for path in (acp_path, home_path):
        if path.is_file():
            active_entries.extend(_load_patch_file(path, _relative_label(dsh_home, path)))
            sources.append(_relative_label(dsh_home, path))
    active = _parse_layer(active_entries, label="acp/home")
    active_routes = set(active.providers) | set(active.rows)
    active_row_ids = {row_id for row_id, _ in active.rows.values()}

    # 2) 非 acp profile：低 → 高合并，同路由后来者覆盖；默认模型取最高优先级的显式选择。
    #    每个 profile 自己先按层内语义解析（同层 llm-pi-ai 字典替换）。
    inherited_layers: list[_InheritedLayer] = []
    inherited_labels: list[str] = []
    for profile in INHERITED_PROFILES:
        path = _profile_patch_path(dsh_home, profile)
        if not path.is_file():
            continue
        entries = _load_patch_file(path, _relative_label(dsh_home, path))
        layer = _parse_layer(entries, label=profile)
        if layer.has_model_declarations:
            inherited_layers.append(layer)
            inherited_labels.append(_relative_label(dsh_home, path))
            if _relative_label(dsh_home, path) not in sources:
                sources.append(_relative_label(dsh_home, path))
    merged_inherited: dict[str, dict[str, Any]] = {}
    for layer in inherited_layers:
        for route, profile_fields in layer.providers.items():
            if route in active_routes:
                continue  # active 层已声明，DSH 自己会加载
            merged_inherited[route] = profile_fields

    default_selection = active.default_selection or _default_selection_of(inherited_layers)
    entries, provider_routes, default_model = _build_overlay_entries(
        inherited_providers=merged_inherited,
        active_config=active.acp_config,
        default_selection=default_selection,
        active_row_ids=active_row_ids,
    )
    if not entries:
        logger.info(
            "DSH 自定义模型继承：无需 overlay（sources=%s）",
            ",".join(sources) or "-",
        )
        return None

    content = _dump_overlay(entries)
    target = Path(overlay_dir) if overlay_dir is not None else _runtime_overlay_dir()
    path = _write_private_overlay(content, target)
    logger.info(
        "DSH 自定义模型继承：overlay=%s providers=%d default=%s sources=%s",
        path.name,
        len(provider_routes),
        default_model or "(保留 DSH 默认)",
        ",".join(sources) or "-",
    )
    return DshOverlay(
        patch_path=str(path),
        providers=provider_routes,
        default_model=default_model,
        sources=tuple(sources),
    )


__all__ = [
    "DSH_HOME_ENV",
    "DSH_INHERIT_ENV",
    "INHERITED_PROFILES",
    "PROVIDER_ROW_NAME",
    "DshOverlay",
    "DshOverlayError",
    "resolve_dsh_home",
    "resolve_dsh_overlay",
]

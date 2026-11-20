"""中文名称的拼音索引：全拼 + 首字母。

只给「搜索」用：个股 `securities.name_pinyin/name_initials`、板块 `sector_meta.*` 都靠它生成。
数字与英文原样保留（ST、TCL、360 这类名称不会被吃掉），其余字符丢弃。
"""
from __future__ import annotations

import re

from pypinyin import Style, lazy_pinyin

_KEEP = re.compile(r"[^a-z0-9]")


def pinyin_of(text: str | None) -> tuple[str, str]:
    """`银河电子` → `("yinhedianzi", "yhdz")`；空值返回 `("", "")`。"""
    if not text:
        return "", ""
    full = "".join(lazy_pinyin(text, style=Style.NORMAL, errors="default")).lower()
    initials = "".join(lazy_pinyin(text, style=Style.FIRST_LETTER, errors="default")).lower()
    return _KEEP.sub("", full), _KEEP.sub("", initials)

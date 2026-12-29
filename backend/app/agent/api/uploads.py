"""附件上传的 multipart 读取（api 层）。

**必须在鉴权之后调用**：FastAPI 默认把 body 解析放在鉴权依赖之前（见
`docs/security.md` §六），所以两个上传端点都不再声明 `UploadFile` 入参，改为先让
`UserDep` / `AgentIdentityDep` 跑完（端点内鉴权/归属校验已完成），再在这里手动读 form。

只接受「恰好一个名为 `file` 的 part」：

- `max_files=1`：第二个文件 part 的头部一到就抛错，**正文不再 spool**；
- `max_fields=0`：任何文本字段都拒（本接口只收文件）；
- 解析错误 / 缺 file / 多余 part 统一转成 400 `attachment.malformed` 或
  `attachment.multiple_files`（稳定 `data.code`），不透传框架的 `{"detail": ...}`。

读完立即 `form.close()` 释放 SpooledTemporaryFile，成功失败都不留临时文件。
"""
from __future__ import annotations

from dataclasses import dataclass

from fastapi import Request
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.agent.application.attachments import (
    AttachmentMalformed,
    AttachmentMultipleFiles,
    read_upload_capped,
)

#: 上传契约里的 part 名（`docs/api-reference.md`：multipart `file`）。
UPLOAD_FIELD = "file"


@dataclass(frozen=True, slots=True)
class UploadedPart:
    """一次合法上传的结果（已按单文件上限有界读取）。"""

    data: bytes
    filename: str
    content_type: str


async def read_single_upload(
    request: Request, *, field: str = UPLOAD_FIELD
) -> UploadedPart:
    """鉴权之后读 multipart body：只允许一个 `file` part，超限 413、多 part 400。"""
    try:
        form = await request.form(max_files=1, max_fields=0)
    except StarletteHTTPException as exc:
        detail = str(exc.detail or "")
        if "Too many files" in detail:
            raise AttachmentMultipleFiles() from exc
        raise AttachmentMalformed(detail or "multipart 解析失败") from exc
    try:
        files = [
            (name, value)
            for name, value in form.multi_items()
            # 文本字段已被 `max_fields=0` 挡在解析阶段；这里再兜一层：
            # 非 str 即文件 part（production 是 UploadFile，单测可用最小假件）。
            if not isinstance(value, str)
        ]
        if len(files) != 1 or files[0][0] != field:
            raise AttachmentMalformed(f"必须且只能上传一个名为 {field} 的文件 part")
        file = files[0][1]
        data = await read_upload_capped(file)
        return UploadedPart(
            data=data,
            filename=file.filename or "附件",
            content_type=file.content_type or "application/octet-stream",
        )
    finally:
        await form.close()
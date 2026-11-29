from typing import Annotated

from app.core.auth import require_roles
from app.core.errors import AppError
from fastapi import Depends, Header, Request

Reader = Annotated[
    dict, Depends(require_roles("MFG_ADMIN", "MFG_OPERATOR", "MFG_PLANNER", "MFG_QA", "MFG_VIEWER"))
]
Operator = Annotated[dict, Depends(require_roles("MFG_ADMIN", "MFG_OPERATOR"))]
Planner = Annotated[dict, Depends(require_roles("MFG_ADMIN", "MFG_PLANNER"))]
Quality = Annotated[dict, Depends(require_roles("MFG_ADMIN", "MFG_QA"))]
Admin = Annotated[dict, Depends(require_roles("MFG_ADMIN"))]
Key = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=200)]


async def bounded_body(request: Request, maximum):
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > maximum:
            raise AppError("payload_too_large", "上传内容超过限制", 413)
        body.extend(chunk)
    return bytes(body)

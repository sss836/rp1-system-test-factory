import logging
from uuid import uuid4

from fastapi.responses import JSONResponse


class AppError(Exception):
    def __init__(self, code, message, status):
        self.code, self.message, self.status = code, message, status


def ok(data):
    return {"data": data}


def error_response(request, code, message, status):
    incident = uuid4().hex[:8]
    logging.getLogger("mfg.api").warning(
        code, extra={"incident": incident, "request_id": request.state.request_id}
    )
    return JSONResponse(
        {"error": {"code": code, "message": message, "incident": incident}},
        status_code=status,
        headers={"X-Request-ID": request.state.request_id},
    )

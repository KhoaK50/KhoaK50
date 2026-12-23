import logging
import uuid
from flask import g, has_request_context, jsonify

logger = logging.getLogger("vectoria_api")


def get_request_id():
    if has_request_context():
        req_id = getattr(g, "request_id", None)
        if req_id:
            return req_id
    return uuid.uuid4().hex[:12]


def internal_error_response(
    exc,
    *,
    envelope="error",
    default_message="Lỗi hệ thống nội bộ, vui lòng thử lại sau.",
    status_code=500,
    context=None,
):
    """
    Log full exception details server-side and return a sanitized JSON error
    that preserves the exact response envelope expected by existing callers.
    """
    req_id = get_request_id()
    label = f" [{context}]" if context else ""
    logger.error("[req=%s]%s Unhandled internal error: %s", req_id, label, exc, exc_info=True)

    if envelope == "success_error":
        payload = {"success": False, "error": default_message, "request_id": req_id}
    elif envelope == "success_message":
        payload = {"success": False, "message": default_message, "request_id": req_id}
    elif envelope == "status_message":
        payload = {"status": "error", "message": default_message, "request_id": req_id}
    else:
        payload = {"error": default_message, "request_id": req_id}

    return jsonify(payload), status_code

import json
import logging
import os
from pathlib import Path
from time import monotonic
from urllib.parse import quote

from app.config import settings
from app.core.errors import AppError
from app.services.feishu.client import FeishuClient


class ApprovalService:
    def __init__(self, cfg=None, client=None):
        self.cfg = cfg or settings()
        self.api = client or FeishuClient(self.cfg)
        path = (
            os.getenv("MFG_APPROVAL_FORMS_FILE")
            or Path(__file__).resolve().parents[4] / "deploy/approval-forms.json"
        )
        self.forms = json.loads(Path(path).read_text())
        self.expires = {}

    def call(self, method, path, **kwargs):
        return self.api.request(
            method,
            "/open-apis/approval/v4/" + path,
            headers={"Authorization": "Bearer " + self.api.tenant_token()},
            retry_attempts=1,
            **kwargs,
        ).get("data", {})

    def code(self, kind):
        code = os.getenv(self.forms[kind]["approval_code_env"])
        if not code:
            raise AppError("approval_definition_unconfigured", "审批定义未配置", 503)
        return code

    def fetch_definition(self, kind):
        code = self.code(kind)
        if self.expires.get(code, 0) > monotonic():
            return
        endpoint = "approvals/" + quote(code, safe="")
        detail = self.call("GET", endpoint)
        form = detail.get("form", [])
        if isinstance(form, str):
            try:
                form = json.loads(form)
            except ValueError:
                form = []
        actual = {x.get("id"): x.get("type") for x in form if isinstance(x, dict)}
        if any(
            actual.get(f["widget_id"]) != f["type"] for f in self.forms[kind]["fields"].values()
        ):
            logging.getLogger("mfg.approval").error("approval.definition_mismatch")
            raise AppError("approval_definition_mismatch", "审批控件与映射不符", 503)
        self.call("POST", endpoint + "/subscribe")
        self.expires[code] = monotonic() + 600

    def create_instance(self, kind, initiator, values, task_id):
        self.fetch_definition(kind)
        form = []
        for field, widget in self.forms[kind]["fields"].items():
            s = str(values.get(field) or "—")
            limit = 2000 if widget["type"] == "textarea" else 200
            if len(s) > limit:
                s = s[: limit - 12] + "…完整内容见详情页"
            form.append({"id": widget["widget_id"], "type": widget["type"], "value": s})
        response = self.call(
            "POST",
            "instances",
            json={
                "approval_code": self.code(kind),
                "user_id": initiator,
                "uuid": str(task_id),
                "form": json.dumps(form, ensure_ascii=False),
            },
        )
        if not response.get("instance_code"):
            raise AppError("approval_missing_instance", "飞书没有返回实例编号", 502)
        return response["instance_code"]

    def get_instance(self, instance):
        return self.call("GET", "instances/" + quote(instance, safe=""))

    def cancel_instance(self, task, initiator):
        return self.call(
            "POST",
            "instances/cancel",
            json={
                "approval_code": task["approval_code"],
                "instance_code": task["instance_code"],
                "user_id": initiator,
            },
        )

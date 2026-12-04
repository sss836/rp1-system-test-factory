import json
import logging
import os
from pathlib import Path
from time import monotonic
from urllib.parse import quote

from app.config import settings
from app.core.errors import AppError
from app.services.business_db import one, query
from app.services.feishu.client import FeishuClient, FeishuError

# Feishu answers a repeated subscribe with HTTP 400 and this code ("subscription existed").
SUBSCRIPTION_EXISTED = 1390007


class ApprovalService:
    def __init__(self, cfg=None, client=None):
        self.cfg = cfg or settings()
        self.api = client or FeishuClient(self.cfg)
        self._forms = None
        self.expires = {}

    @property
    def forms(self):
        # Read on first native-approval use only; message delivery needs no forms file.
        if self._forms is None:
            path = (
                os.getenv("MFG_APPROVAL_FORMS_FILE")
                or Path(__file__).resolve().parents[4] / "deploy/approval-forms.json"
            )
            self._forms = json.loads(Path(path).read_text())
        return self._forms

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

    def fetch_definition(self, kind, conn=None):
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
        self.subscribe(kind, code, conn)
        self.expires[code] = monotonic() + 600

    def subscribe(self, kind, code, conn=None):
        """Subscribe once per approval code; the result survives restarts in mfg_integration_state."""
        name = "subscribed." + kind
        if conn is not None and one(
            conn,
            "SELECT 1 AS done FROM mfg_integration_state WHERE name=:name AND detail=:code",
            name=name,
            code=code,
        ):
            return
        try:
            self.call("POST", "approvals/" + quote(code, safe="") + "/subscribe")
        except FeishuError as exc:
            # 1390007 also covers a definition whose subscription was cancelled; polling still
            # recovers decisions in that case.
            if exc.feishu_code != SUBSCRIPTION_EXISTED:
                raise
        if conn is not None:
            query(
                conn,
                """INSERT INTO mfg_integration_state(name,detail) VALUES(:name,:code) ON CONFLICT(name)
                DO UPDATE SET at=now(),detail=excluded.detail""",
                name=name,
                code=code,
            )

    def create_instance(self, kind, initiator, values, task_id, conn=None):
        self.fetch_definition(kind, conn)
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
        # The cancel API reads body.user_id as open_id unless told otherwise; initiators are user_id.
        return self.call(
            "POST",
            "instances/cancel",
            params={"user_id_type": "user_id"},
            json={
                "approval_code": task["approval_code"],
                "instance_code": task["instance_code"],
                "user_id": initiator,
            },
        )

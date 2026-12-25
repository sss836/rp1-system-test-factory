"""Non-blocking workstation diagnostics for manufacturing uploads only."""

from uuid import UUID

from app.core.audit import audit
from app.services.business_db import one

MESSAGE = "工位编号不一致，已保留登录来源和原始编号，不影响本次上传。"


class UploadOrigin:
    def __init__(self, request, claimed):
        self.session = getattr(request.state, "workstation", None) or None
        self.claimed = claimed or None
        self.station = self.session or self.claimed
        self.request_id = getattr(request.state, "request_id", None)
        self.version = request.headers.get("X-RP1-Client-Version", "")[:100]
        try:
            self.installation = str(
                UUID(request.headers.get("X-RP1-Installation-ID", ""))
            )
        except ValueError:
            self.installation = None

    def record(
        self, conn, user, kind, target, data, *, csv_stations=(), references=None
    ):
        """Record attribution beside the accepted data, never rebind the online installation."""
        linked = (
            one(
                conn,
                "SELECT installation_id FROM mfg_stations WHERE source_id=:ws",
                ws=self.session,
            )
            if self.session
            else None
        )
        stations = set(csv_stations)
        stations.update(s for s in (self.session, self.claimed) if s)
        mismatch = len(stations) > 1
        detail = {
            "login_station": self.session,
            "client_station": self.claimed,
            "client_installation_id": self.installation,
            "registered_installation_id": linked["installation_id"] if linked else None,
            "client_version": self.version,
            "csv_stations": sorted(set(csv_stations)),
            "station_mismatch": mismatch,
            **(references or {}),
        }
        audit(
            conn,
            "upload.source." + kind,
            str(target),
            actor=user,
            detail=detail,
            request_id=self.request_id,
        )
        if mismatch:
            prior = data.get("notice")
            return {
                **data,
                "station_warning": MESSAGE,
                "notice": f"{prior} {MESSAGE}" if prior else MESSAGE,
            }
        return data

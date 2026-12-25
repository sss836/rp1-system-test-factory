"""Synthetic RP1 receipts. No hardware or station records needed."""

from uuid import uuid4


def motor_body(sn, dof):
    request_id = str(uuid4())
    identity = dict(dof=dof, robot_id="RP-1", request_id=request_id)
    from rp1_monitor.motor_parameters_remote import default_profile

    profile = default_profile()
    keys = [
        "Kt",
        "CUR",
        "CAN_TIMEOUT",
        "Pn401",
        "Pn402",
        "Pn403",
        "PnE79",
        "PnE7A",
        "PnE71",
        "Pn407",
        "PnE05",
        "PnEB2",
        "PnF09",
        "PnF0A",
    ]
    motors = []
    for i in range(dof):
        motors.append(
            dict(
                address=f"can{i // (dof // 4)}/{i % (dof // 4) + 1}",
                model=1,
                firmware="1.2.3",
                hardware="2.1",
                protocol="1.0",
                parameters={
                    k: dict(actual=[-i - 1, i + 1], expected=[-i - 1, i + 1], matches=True)
                    for k in ("KP", "KD", "POS", "SPD", "TOR")
                },
                errors=[],
                status="match",
                can_timeout_ms=0,
                extended_parameters={
                    k: dict(actual=0 if k == "CAN_TIMEOUT" else 1000 * i + n, matches=True)
                    for n, k in enumerate(keys)
                },
            )
        )
    return dict(
        sn=sn,
        request=dict(
            **identity, operation="check", selected=[], expected_digest="", profile=profile
        ),
        result=dict(
            **identity,
            rows=motors,
            state="checked",
            observed_at="2026-01-02T00:00:00+00:00",
            profile_version=profile["version"],
        ),
    )

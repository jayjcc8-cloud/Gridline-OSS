"""Effective membership and metering scope of a frozen roster relation."""

from typing import Annotated

from pydantic import StringConstraints

Portfolio = Annotated[
    str,
    StringConstraints(min_length=1, max_length=256, pattern=r"^[^\s\x00](?:[^\x00\r\n]*[^\s\x00])?$"),
]


def relation_active(row, day):
    return (not row.get("cancelled") and row["valid_from"] <= day
            and (not row.get("valid_to") or day < row["valid_to"]))


def member_scope_issue(roster, code, meter_scope, *, mismatch="代理计量范围与历史结算用户口径待对齐"):
    if code in roster["conflicts"]:
        return roster["conflicts"][code]
    if roster["scopes"].get(code) != meter_scope:
        return mismatch
    return None


def sample_scope_issues(roster, meter_scope):
    mismatch = "代理计量范围与结算用户口径待对齐"
    return {code: reason for code in roster["members"]
            if (reason := member_scope_issue(roster, code, meter_scope, mismatch=mismatch))}

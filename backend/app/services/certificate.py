"""证书管理领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。"""
from __future__ import annotations

from app.services.base import BaseModuleService
from app.services.receipts import (
    CONFIRM_ACTION,
    READMIT_ACTION,
    SUBMIT_ACTION,
    WITHDRAW_ACTION,
)


class CertificateService(BaseModuleService):
    def after_action(self, entry, action):
        if action == "吊销确认":
            from app.store import store
            cid = entry.get("证书编号", "")
            for row in store.rows("result"):
                if cid in row.get("签名值", ""):
                    row["验签状态"] = "已失效"; row["abnormal"] = True
    MODULE = "certificate"
    ENTITY = "证书"
    OPERATION_TERM = "证书确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["证书编号", "证书类型", "颁发机构", "有效期至", "负责人", "附注"]
    REQUIRED_FIELDS = ["证书编号", "证书类型", "颁发机构"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"证书确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]
    # 动作兼容对照：证书管理据此区分原确认、撤回和再次受理资格。
    ACTION_COMPAT = {
        "证书确认": {"kind": CONFIRM_ACTION, "negative": False, "readmit_eligible": False},
        "提交确认": {"kind": SUBMIT_ACTION, "negative": False, "readmit_eligible": False},
        "撤回记录": {"kind": WITHDRAW_ACTION, "negative": True, "readmit_eligible": False},
        "再次受理": {"kind": READMIT_ACTION, "negative": False, "readmit_eligible": True},
    }

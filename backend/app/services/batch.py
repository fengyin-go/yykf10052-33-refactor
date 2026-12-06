"""批量签章领域服务：办理方从共用动作回执职责取得原回执，并据此提交后继存证。"""
from __future__ import annotations

import hashlib
from typing import Any

from app.services.base import BaseModuleService
from app.services.receipts import (
    CONFIRM_ACTION,
    READMIT_ACTION,
    SUBMIT_ACTION,
    WITHDRAW_ACTION,
    action_receipts,
    now_text,
)
from app.store import store


class BatchService(BaseModuleService):
    MODULE = "batch"
    ENTITY = "批量签章"
    OPERATION_TERM = "批次确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["批次编号", "任务数量", "完成条数", "开始时间", "负责人", "附注"]
    REQUIRED_FIELDS = ["批次编号", "任务数量", "完成条数"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {
        "批次确认": "已确认",
        "提交确认": "待确认",
        "撤回记录": "已撤回",
        "再次受理": "已确认",
    }
    NEGATIVE_ACTIONS = ["撤回记录"]
    # 动作兼容对照：区分批次原确认、撤回和撤回后的再次受理资格。
    ACTION_COMPAT = {
        "批次确认": {"kind": CONFIRM_ACTION, "negative": False, "readmit_eligible": False},
        "提交确认": {"kind": SUBMIT_ACTION, "negative": False, "readmit_eligible": False},
        "撤回记录": {"kind": WITHDRAW_ACTION, "negative": True, "readmit_eligible": False},
        "再次受理": {"kind": READMIT_ACTION, "negative": False, "readmit_eligible": True},
    }
    # 本批次后继存证的原合法授权范围：只受理证书管理动作凭据。
    AUTHORIZED_SCOPE = ("certificate",)

    def action_blocked(self, entry: dict[str, Any], action: str) -> str | None:
        """再次受理仅在撤回之后、且条目已有实际动作回执时开放。"""
        if action != "再次受理":
            return None
        if entry.get("status") != "已撤回":
            return "仅撤回后的批次可再次受理"
        if not action_receipts.can_readmit(self, entry, action):
            return "缺少已提交的历史动作，不具备再次受理资格"
        return None

    # ---------------- 后继存证提交 ----------------

    def submit_notarization(
        self,
        batch_id: int,
        receipt_nos: list[str],
        *,
        operator: str = "办理人",
    ) -> tuple[dict[str, Any] | None, str]:
        """凭动作原回执提交后继存证。

        核查此前领到的凭据、操作者可接续的授权范围和来源未办动作；
        存证只受理实际有效的一份，其余凭据退回并保留退回原因。
        整个核查与登记在同一事务内，中断或失败回滚，不留成功证明。
        """
        from app.services.notarize import REVIEW_ACCEPTED, REVIEW_REJECTED, NotarizeService

        with store.edit("notarize"):
            notarize = NotarizeService()
            batch = store.find(self.MODULE, batch_id)
            if batch is None:
                return None, f"{self.ENTITY} {batch_id} 不存在或已归档"
            if batch.get("status") != "已确认":
                return None, "批次未处于已确认状态，不能提交后继存证"

            notarize.sync_review_queue()
            if notarize.accepted_for_batch(batch_id):
                return None, "本批次已存在有效后继存证，同一批次只认一份"

            seen: set[str] = set()
            accepted_row: dict[str, Any] | None = None
            rejected = 0
            first_reason = ""
            for raw_no in receipt_nos:
                receipt_no = (raw_no or "").strip()
                reason = self._review_reason(batch_id, receipt_no, seen, notarize)
                seen.add(receipt_no)
                if reason is None and accepted_row is None:
                    tx_hash = "0x" + hashlib.sha256(
                        f"{batch_id}:{receipt_no}:{now_text()}".encode("utf-8")
                    ).hexdigest()[:40]
                    accepted_row = notarize.build_review_row(
                        batch_id=batch_id,
                        receipt_no=receipt_no,
                        review_status=REVIEW_ACCEPTED,
                        reason="凭据实际有效，予以受理",
                        scope="certificate",
                        operator=operator,
                        tx_hash=tx_hash,
                    )
                    continue
                if reason is None:
                    reason = "同一批次只认一份后继存证，原批准外的记录不予采纳"
                if not first_reason:
                    first_reason = reason
                notarize.build_review_row(
                    batch_id=batch_id,
                    receipt_no=receipt_no,
                    review_status=REVIEW_REJECTED,
                    reason=reason,
                    scope=self._scope_of(receipt_no),
                    operator=operator,
                    tx_hash="",
                )
                rejected += 1

            if accepted_row is None:
                return None, (
                    f"本次提交的{len(receipt_nos)}份凭据均未通过核查，已退回并记录原因；"
                    f"首份退回原因：{first_reason or '凭据无效'}"
                )
            message = f"已受理凭据{accepted_row['凭据编号']}的后继存证"
            if rejected:
                message += f"；另有{rejected}份凭据退回，原因见存证待审清单"
            return accepted_row, message

    def _review_reason(
        self,
        batch_id: int,
        receipt_no: str,
        seen: set[str],
        notarize: Any,
    ) -> str | None:
        if not receipt_no:
            return "凭据编号为空"
        if receipt_no in seen:
            return "同一凭据在本次提交中重复出现，只受理一份"
        receipt, reason = action_receipts.evaluate_credential(receipt_no)
        if reason:
            return reason
        if receipt["module"] not in self.AUTHORIZED_SCOPE:
            return "凭据超出本批次原合法授权范围，仅受理证书管理动作凭据"
        source = store.find(receipt["module"], receipt["entry_id"])
        if source is None:
            return "凭据来源条目不存在或已归档"
        if source.get("pending"):
            return "来源条目仍存在未办动作，暂不受理存证"
        if notarize.accepted_for_batch(batch_id):
            return "本批次已存在有效后继存证，同一批次只认一份"
        return None

    @staticmethod
    def _scope_of(receipt_no: str) -> str:
        receipt = store.find_receipt(receipt_no)
        return receipt["module"] if receipt else "unknown"

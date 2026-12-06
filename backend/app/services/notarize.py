"""链上存证领域服务：字段、状态和动作来自业务配置，并承接批次提交的存证待审清单。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.receipts import now_text
from app.store import store

# 存证待审状态：动作状态同步到待审清单。
REVIEW_PENDING = "待审"
REVIEW_ACCEPTED = "已受理"
REVIEW_REJECTED = "已退回"


class NotarizeService(BaseModuleService):
    MODULE = "notarize"
    ENTITY = "存证"
    OPERATION_TERM = "存证确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["存证编号", "交易哈希", "存证时间", "区块高度", "负责人", "附注"]
    REQUIRED_FIELDS = ["存证编号", "交易哈希", "存证时间"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"存证确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    # ---------------- 存证待审清单 ----------------

    def review_queue(self) -> list[dict[str, Any]]:
        """待审清单：仍待审核的存证申请。"""
        return [row for row in store.rows(self.MODULE) if row.get("审核状态") == REVIEW_PENDING]

    def accepted_for_batch(self, batch_id: int) -> list[dict[str, Any]]:
        """同一批次已实际受理的后继存证，用于保证每批次只认一份。"""
        return [
            row
            for row in store.rows(self.MODULE)
            if row.get("来源批次") == batch_id and row.get("审核状态") == REVIEW_ACCEPTED
        ]

    def build_review_row(
        self,
        *,
        batch_id: int,
        receipt_no: str,
        review_status: str,
        reason: str,
        scope: str,
        operator: str,
        tx_hash: str,
    ) -> dict[str, Any]:
        """把一次凭据核查结果转换为存证待审清单记录（受理或退回均留痕）。"""
        rows = store.rows(self.MODULE)
        entry_id = max((int(row.get("id", 0)) for row in rows), default=0) + 1
        accepted = review_status == REVIEW_ACCEPTED
        entry: dict[str, Any] = {
            "id": entry_id,
            "status": "待确认" if accepted else "草稿",
            "pending": not accepted,
            "abnormal": not accepted,
            "存证编号": f"NOTA-{entry_id:04d}",
            "交易哈希": tx_hash if accepted else "",
            "存证时间": now_text(),
            "区块高度": "",
            "负责人": operator,
            "附注": f"批次{batch_id}凭据{receipt_no}核查" if accepted else reason,
            # 待审清单字段
            "来源批次": batch_id,
            "凭据编号": receipt_no,
            "授权范围": scope,
            "审核状态": review_status,
            "退回原因": "" if accepted else reason,
            "受理说明": reason if accepted else "",
        }
        rows.append(entry)
        return entry

    def sync_review_queue(self) -> None:
        """动作状态同步到待审清单：已失去有效凭据的待审记录退回并保留原因。"""
        from app.services.receipts import action_receipts

        for row in store.rows(self.MODULE):
            if row.get("审核状态") != REVIEW_PENDING:
                continue
            receipt_no = row.get("凭据编号")
            _, reason = action_receipts.evaluate_credential(receipt_no)
            if reason:
                row["审核状态"] = REVIEW_REJECTED
                row["退回原因"] = reason
                row["abnormal"] = True

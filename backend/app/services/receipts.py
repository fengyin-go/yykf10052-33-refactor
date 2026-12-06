"""动作回执职责：收拢可共用的动作校验、结果转换与原回执登记。

各业务服务的动作流程统一走这里，证书确认等既有动作保持原写法、原行为不变；
新批次办理方也从同一职责取得动作原回执，作为后续提交存证的凭据。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from app.store import store

# 动作兼容对照的标准分类：原确认、撤回、再次受理。
CONFIRM_ACTION = "confirm"
WITHDRAW_ACTION = "withdraw"
READMIT_ACTION = "readmit"
SUBMIT_ACTION = "submit"
OTHER_ACTION = "other"


def now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class ActionReceiptService:
    """动作校验、结果转换与回执登记的共用职责，无模块状态，可被各领域服务复用。"""

    # ---------------- 动作兼容对照 ----------------

    @staticmethod
    def classify_action(service: Any, action: str) -> str:
        """按模块的动作兼容对照区分原确认、撤回、再次受理资格。

        未配置兼容对照的模块沿用通用规则：以动作名称结尾区分确认/撤回。
        """
        table = getattr(service, "ACTION_COMPAT", None)
        if table is not None and action in table:
            return table[action]["kind"]
        if action in service.NEGATIVE_ACTIONS:
            return WITHDRAW_ACTION
        if action.endswith("确认"):
            return CONFIRM_ACTION
        return OTHER_ACTION

    @staticmethod
    def is_negative(service: Any, action: str) -> bool:
        table = getattr(service, "ACTION_COMPAT", None)
        if table is not None and action in table:
            return bool(table[action].get("negative"))
        return action in service.NEGATIVE_ACTIONS

    @staticmethod
    def can_readmit(service: Any, entry: dict[str, Any], action: str) -> bool:
        """再次受理资格：兼容对照标记允许，且该条目此前确有动作记录。"""
        table = getattr(service, "ACTION_COMPAT", None)
        if table is None or action not in table:
            return False
        if table[action]["kind"] != READMIT_ACTION:
            return False
        if not table[action].get("readmit_eligible"):
            return False
        return bool(store.receipts_for(service.MODULE, entry["id"]))

    # ---------------- 共用动作校验 ----------------

    @staticmethod
    def normalize_action(action: str | None) -> str:
        return (action or "").strip()

    def validate_action(
        self, service: Any, entry_id: int, action: str
    ) -> tuple[dict[str, Any] | None, str]:
        """统一动作校验：存在性、动作归属、受理前置与模块自定义拦截。"""
        entry = store.find(service.MODULE, entry_id)
        if entry is None:
            return None, f"{service.ENTITY} {entry_id} 不存在或已归档"
        target = service.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不属于{service.MODULE}可执行范围"
        hold = service.ACTION_HOLD
        if hold and action == hold["action"]:
            field = hold["match_field"]
            if not entry.get(field):
                return None, f"缺少{field}，无法核验"
            if any(
                row.get(field) == entry[field] and row["status"] == hold["source_status"]
                for row in store.rows(hold["source"])
            ):
                return None, hold["message"]
        blocked = service.action_blocked(entry, action)
        if blocked:
            return None, blocked
        return entry, target

    # ---------------- 共用结果转换 ----------------

    @staticmethod
    def apply_action(service: Any, entry: dict[str, Any], action: str, target: str) -> None:
        """把动作转换为条目状态，沿用既有状态/待办/异常标记约定。"""
        entry["status"] = target
        entry["pending"] = target not in ("已确认", service.STATUS_ORDER[-1])
        entry["abnormal"] = ActionReceiptService.is_negative(service, action)

    @staticmethod
    def success_message(service: Any, action: str) -> str:
        return f"{service.ENTITY}已{action}"

    # ---------------- 动作原回执登记 ----------------

    def issue_receipt(
        self,
        service: Any,
        entry: dict[str, Any],
        action: str,
        *,
        remark: str | None = None,
    ) -> dict[str, Any]:
        """动作成功提交后签发原回执；回执一经登记只追加、不改写。"""
        seq = store.next_receipt_seq()
        receipt_no = f"RCV-{seq:06d}"
        receipt = {
            "receipt_no": receipt_no,
            "module": service.MODULE,
            "entity": service.ENTITY,
            "entry_id": entry["id"],
            "action": action,
            "action_kind": self.classify_action(service, action),
            "target_status": entry["status"],
            "issued_at": now_text(),
            "remark": (remark or "").strip() or None,
        }
        store.save_receipt(receipt)
        # 条目只持有最新动作回执号；历史原回执在登记表中保持原值不变。
        entry["receipt_no"] = receipt_no
        return receipt

    # ---------------- 凭据效力评估（供后继存证使用） ----------------

    @staticmethod
    def evaluate_credential(receipt_no: str) -> tuple[dict[str, Any] | None, str | None]:
        """核查此前领到的凭据是否实际有效。

        - 凭据必须真实存在；
        - 必须是原确认或再次受理类回执；
        - 同一业务条目之后若发生撤回或重新受理，旧确认回执即被取代、失效。
        """
        receipt = store.find_receipt(receipt_no)
        if receipt is None:
            return None, "凭据不存在，未找到对应动作原回执"
        kind = receipt["action_kind"]
        if kind not in (CONFIRM_ACTION, READMIT_ACTION):
            return receipt, f"凭据对应动作「{receipt['action']}」不具备存证受理资格"
        current_seq = ActionReceiptService._sequence(receipt["receipt_no"])
        later = [
            item
            for item in store.receipts_for(receipt["module"], receipt["entry_id"])
            if ActionReceiptService._sequence(item["receipt_no"]) > current_seq
            and item["action_kind"] in (WITHDRAW_ACTION, READMIT_ACTION, CONFIRM_ACTION)
        ]
        if later:
            newest = max(later, key=lambda item: ActionReceiptService._sequence(item["receipt_no"]))
            if newest["action_kind"] == WITHDRAW_ACTION:
                return receipt, "凭据对应确认已被撤回，原确认不再有效"
            return receipt, "凭据已被后继确认取代，只认当前有效的确认回执"
        return receipt, None

    @staticmethod
    def _sequence(receipt_no: str) -> int:
        try:
            return int(receipt_no.split("-", 1)[1])
        except (IndexError, ValueError):
            return 0


action_receipts = ActionReceiptService()

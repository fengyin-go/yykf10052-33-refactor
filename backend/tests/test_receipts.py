# 动作回执与批次存证场景测试：统一回执职责、兼容对照、凭据核查与待审清单。
import pytest

from app.routers.resource import (
    notarization_review_queue,
    run_action as action_endpoint,
    submit_batch_notarization,
)
from app.schemas import ActionPayload, NotarizationPayload
from app.services.batch import BatchService
from app.services.certificate import CertificateService
from app.services.notarize import (
    REVIEW_ACCEPTED,
    REVIEW_PENDING,
    REVIEW_REJECTED,
    NotarizeService,
)
from app.services.receipts import action_receipts
from app.store import store


def make_certificate(prefix: str) -> dict:
    service = CertificateService()
    entry, missing = service.create_entry(
        {
            "证书编号": f"CERT-E2E-{prefix}",
            "证书类型": "测试证书",
            "颁发机构": "测试机构",
        }
    )
    assert not missing
    return entry


def make_batch(prefix: str) -> dict:
    service = BatchService()
    entry, missing = service.create_entry(
        {"批次编号": f"BATC-E2E-{prefix}", "任务数量": 3, "完成条数": 3}
    )
    assert not missing
    return entry


def confirm_certificate(entry_id: int) -> str:
    service = CertificateService()
    entry, message = service.run_action(entry_id, "证书确认")
    assert entry is not None, message
    assert entry["status"] == "已确认"
    return entry["receipt_no"]


class TestReceiptBasics:
    def test_whitespace_action_keeps_original_receipt_fields(self):
        """提交含空格的证书确认，原回执字段保持既有内容且回执真实登记。"""
        cert = make_certificate("WS")
        service = CertificateService()
        # 前后空格由统一动作校验归一化，既有成功行为不变。
        entry, message = service.run_action(cert["id"], "  证书确认  ")
        assert entry is not None
        assert message == "证书已证书确认"
        receipt_no = entry["receipt_no"]
        receipt = store.find_receipt(receipt_no)
        # 原回执字段固定，不随重复调用或后续动作改写。
        assert receipt == {
            "receipt_no": receipt_no,
            "module": "certificate",
            "entity": "证书",
            "entry_id": cert["id"],
            "action": "证书确认",
            "action_kind": "confirm",
            "target_status": "已确认",
            "issued_at": receipt["issued_at"],
            "remark": None,
        }
        assert receipt["action"] == "证书确认"
        assert receipt["target_status"] == "已确认"

    def test_unknown_action_failure_unchanged(self):
        """不属于证书的动作，原错误及详情保持，且不产生任何回执。"""
        cert = make_certificate("UA")
        before = len(store.all_receipts())
        entry, message = CertificateService().run_action(cert["id"], "越权动作")
        assert entry is None
        assert message == "动作「越权动作」不属于certificate可执行范围"
        assert len(store.all_receipts()) == before

    def test_unknown_action_http_contract_unchanged(self):
        """旧动作接口保持原返回约定。"""
        cert = make_certificate("HTTP")
        result = action_endpoint(
            "certificate", cert["id"], ActionPayload(action="越权动作")
        )
        assert result.ok is False
        assert result.entry is None
        assert result.message == "动作「越权动作」不属于certificate可执行范围"

    def test_withdraw_sets_status_and_abnormal(self):
        """撤回动作仍按原逻辑设状态及异常标记，并留下可追查的撤回回执。"""
        cert = make_certificate("WD")
        service = CertificateService()
        service.run_action(cert["id"], "证书确认")
        entry, _ = service.run_action(cert["id"], "撤回记录", remark="成功响应迟到，办理人撤回")
        assert entry["status"] == "已撤回"
        assert entry["abnormal"] is True
        withdraw_receipt = store.find_receipt(entry["receipt_no"])
        assert withdraw_receipt["action_kind"] == "withdraw"
        assert withdraw_receipt["remark"] == "成功响应迟到，办理人撤回"

    def test_failed_transaction_leaves_no_success_proof(self, monkeypatch):
        """事务中断或失败回滚，不能留下成功证明（回执随事务回滚）。"""
        cert = make_certificate("RB")
        before = len(store.all_receipts())

        def boom(self, entry, action):
            raise RuntimeError("模拟事务中断")

        monkeypatch.setattr(CertificateService, "after_action", boom)
        with pytest.raises(RuntimeError):
            CertificateService().run_action(cert["id"], "证书确认")
        monkeypatch.undo()

        # 动作与回执均未落库，无成功证明。
        assert store.find("certificate", cert["id"])["status"] == "草稿"
        assert len(store.all_receipts()) == before
        assert "receipt_no" not in store.find("certificate", cert["id"])


class TestBatchNotarizationFlow:
    def _ready_batch(self, prefix: str) -> tuple[dict, dict]:
        cert = make_certificate(prefix)
        batch = make_batch(prefix)
        batch_service = BatchService()
        entry, msg = batch_service.run_action(batch["id"], "批次确认")
        assert entry is not None, msg
        assert entry["status"] == "已确认"
        return cert, batch

    def test_confirm_then_withdraw_old_receipt_stays_immutable(self):
        """确认已提交、响应迟到后撤回：旧确认回执保持原值，且不再有效。"""
        cert = make_certificate("CW")
        service = CertificateService()
        confirm_entry, _ = service.run_action(cert["id"], "证书确认")
        original_no = confirm_entry["receipt_no"]
        original = store.find_receipt(original_no)

        withdraw_entry, _ = service.run_action(cert["id"], "撤回记录", remark="迟到后撤回")
        assert withdraw_entry["receipt_no"] != original_no
        # 旧确认回执字段原值保留，撤回理由在撤回回执上分别可追查。
        assert store.find_receipt(original_no) == original
        assert store.find_receipt(withdraw_entry["receipt_no"])["remark"] == "迟到后撤回"

        receipt, reason = action_receipts.evaluate_credential(original_no)
        assert receipt is not None and reason is not None
        assert "撤回" in reason

    def test_readmit_requires_prior_withdraw_and_keeps_old_receipt(self):
        """再次受理资格：仅撤回后的批次可重新受理，旧回执保持原值。"""
        batch = make_batch("RA")
        service = BatchService()
        # 未撤回时再次受理被拦截。
        entry, msg = service.run_action(batch["id"], "再次受理")
        assert entry is None
        assert msg == "仅撤回后的批次可再次受理"

        service.run_action(batch["id"], "批次确认")
        before_no = store.find("batch", batch["id"])["receipt_no"]
        service.run_action(batch["id"], "撤回记录")
        readmit, msg = service.run_action(batch["id"], "再次受理", remark="撤回后重新受理")
        assert readmit is not None, msg
        assert readmit["status"] == "已确认"
        assert readmit["abnormal"] is False
        new_receipt = store.find_receipt(readmit["receipt_no"])
        assert new_receipt["action_kind"] == "readmit"
        # 旧确认回执仍保持原值不变。
        assert store.find_receipt(before_no)["action"] == "批次确认"

    def test_end_to_end_accept_only_valid_credential_within_scope(self):
        """确认提交后截住批次回包、再撤回，用原凭据办存证：只办原授权范围，原因分别可查。"""
        cert, batch = self._ready_batch("E2E")
        confirm_no = confirm_certificate(cert["id"])

        # 成功响应迟到，办理人后来撤回。
        CertificateService().run_action(cert["id"], "撤回记录", remark="响应迟到撤回")
        # 旧确认回执仍是原值。
        assert store.find_receipt(confirm_no)["action"] == "证书确认"

        # 批次端持此前已取得的确认受理标识提交后继存证。
        accepted, message = BatchService().submit_notarization(batch["id"], [confirm_no])
        assert accepted is None
        assert "撤回" in message

        notarize = NotarizeService()
        rejected_rows = [
            row for row in store.rows("notarize")
            if row.get("来源批次") == batch["id"] and row.get("审核状态") == REVIEW_REJECTED
        ]
        assert rejected_rows and "撤回" in rejected_rows[-1]["退回原因"]
        # 撤回理由与原确认结果分别可追查。
        assert store.find_receipt(confirm_no)["action"] == "证书确认"
        withdraw = [
            r for r in store.receipts_for("certificate", cert["id"])
            if r["action_kind"] == "withdraw"
        ]
        assert withdraw and withdraw[0]["remark"] == "响应迟到撤回"
        # 未产生有效受理。
        assert not notarize.accepted_for_batch(batch["id"])

        # 重新确认取得新依据后继续，同一批次只认一份后继存证。
        re_entry, _ = CertificateService().run_action(cert["id"], "证书确认")
        new_no = re_entry["receipt_no"]
        accepted, message = BatchService().submit_notarization(batch["id"], [new_no])
        assert accepted is not None, message
        assert accepted["审核状态"] == REVIEW_ACCEPTED
        assert accepted["授权范围"] == "certificate"
        assert len(notarize.accepted_for_batch(batch["id"])) == 1

    def test_returned_credential_replay_still_rejected(self):
        """以退回的凭据重复提交存证，仍不出有效结论。"""
        cert, batch = self._ready_batch("RP")
        confirm_no = confirm_certificate(cert["id"])
        CertificateService().run_action(cert["id"], "撤回记录")

        for _ in range(2):
            accepted, message = BatchService().submit_notarization(batch["id"], [confirm_no])
            assert accepted is None
        assert NotarizeService().accepted_for_batch(batch["id"]) == []

    def test_one_notarization_per_batch_and_out_of_scope_rejected(self):
        """同一批次只认一份后继存证，原批准外的记录一并退回。"""
        cert_a, batch = self._ready_batch("ONE")
        cert_b = make_certificate("ONE-B")
        no_a = confirm_certificate(cert_a["id"])
        no_b = confirm_certificate(cert_b["id"])

        # 非证书模块凭据超出原合法授权范围。
        other = make_batch("ONE-O")
        BatchService().run_action(other["id"], "批次确认")
        other_no = store.find("batch", other["id"])["receipt_no"]

        accepted, message = BatchService().submit_notarization(
            batch["id"], [no_a, no_b, other_no, no_a]
        )
        assert accepted is not None
        assert accepted["凭据编号"] == no_a
        assert "退回" in message

        rows = [
            row for row in store.rows("notarize") if row.get("来源批次") == batch["id"]
        ]
        accepted_rows = [r for r in rows if r["审核状态"] == REVIEW_ACCEPTED]
        rejected_rows = [r for r in rows if r["审核状态"] == REVIEW_REJECTED]
        assert len(accepted_rows) == 1
        # 第二份有效证书凭据受“一批一份”限制、越权凭据受授权范围限制、重复凭据被拒。
        reasons = " ".join(r["退回原因"] for r in rejected_rows)
        assert "只认一份" in reasons
        assert "授权范围" in reasons
        assert "重复" in reasons

        # 已受理后再提交，直接拒绝且不新增受理。
        again, message = BatchService().submit_notarization(batch["id"], [no_b])
        assert again is None
        assert "只认一份" in message
        assert len(NotarizeService().accepted_for_batch(batch["id"])) == 1

    def test_review_queue_synced_and_http_endpoints(self):
        """动作状态同步到存证待审清单，新接口可经路由函数访问。"""
        cert, batch = self._ready_batch("Q")
        no = confirm_certificate(cert["id"])

        result = submit_batch_notarization(
            batch["id"], NotarizationPayload(receipt_nos=[no], operator="经办人甲")
        )
        assert result.ok is True
        assert result.entry["审核状态"] == REVIEW_ACCEPTED

        queue = notarization_review_queue()
        # 已受理记录不在待审；待审清单只保留 REVIEW_PENDING 项。
        assert all(item["审核状态"] == REVIEW_PENDING for item in queue)

        # 撤回后同步：关联待审记录会被退回（在事务内构造一条待审再同步验证）。
        notarize = NotarizeService()
        with store.edit("notarize"):
            pending_row = notarize.build_review_row(
                batch_id=batch["id"],
                receipt_no=no,
                review_status=REVIEW_PENDING,
                reason="",
                scope="certificate",
                operator="经办人甲",
                tx_hash="",
            )
            # build_review_row 默认按受理/退回落状态，这里手工置为待审再同步。
            pending_row["审核状态"] = REVIEW_PENDING
            pending_id = pending_row["id"]
        CertificateService().run_action(cert["id"], "撤回记录")
        with store.edit("notarize"):
            notarize.sync_review_queue()
        synced = store.find("notarize", pending_id)
        assert synced["审核状态"] == REVIEW_REJECTED
        assert "撤回" in synced["退回原因"]

    def test_batch_must_be_confirmed_and_credential_pending_rejected(self):
        """未确认批次不可提交；来源存在未办动作的凭据被退回。"""
        batch = make_batch("NB")
        cert = make_certificate("NB")
        # 证书只提交确认、未做证书确认，来源仍有待办。
        CertificateService().run_action(cert["id"], "提交确认")
        pending_no = store.find("certificate", cert["id"])["receipt_no"]

        accepted, message = BatchService().submit_notarization(batch["id"], [pending_no])
        assert accepted is None
        assert "已确认" in message

        BatchService().run_action(batch["id"], "批次确认")
        accepted, message = BatchService().submit_notarization(batch["id"], [pending_no])
        assert accepted is None
        rows = [
            r for r in store.rows("notarize")
            if r.get("来源批次") == batch["id"] and r["审核状态"] == REVIEW_REJECTED
        ]
        assert rows and ("未办动作" in rows[-1]["退回原因"] or "资格" in rows[-1]["退回原因"])

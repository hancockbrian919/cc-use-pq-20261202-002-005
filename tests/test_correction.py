"""受理更正（第 005 题）契约。

覆盖：两次相依确认后的正式更正与代次重办、仅一段办件、申请期间换版、
申请期间出现新确认、并发决定与确认的串行化、决定重试幂等、失效分支的
再次申请不倒退、拒绝路径、机构/岗位授权边界，以及旧回执与旧导出包共存。
"""

import http.client
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Thread

from patent_gate import desk_client, evidence
from patent_gate.contracts import Problem
from patent_gate.http import Server
from support import DOC, NEXT_DOC, Scenario


class CorrectionContract(Scenario):
    """直接走 Service 事务入口的业务契约。"""

    COURT_AUDIT_PASSWORD = "court-audit-passphrase-005"

    def court_auditor(self):
        """原名册没有审务站审计员，测试内按登记员入口追加一名。"""
        self.service.roster({
            "version": 1,
            "organisations": [],
            "people": [{
                "id": "court-audit", "organisation": "sample-court",
                "role": "auditor", "label": "审务站审计员（更正测试追加）",
                "password": self.COURT_AUDIT_PASSWORD,
            }],
            "desks": [],
        })
        token = self.service.signin({
            "person": "court-audit", "password": self.COURT_AUDIT_PASSWORD,
        })["session_token"]
        self.service.recheck(token, {"password": self.COURT_AUDIT_PASSWORD})
        return token

    def chain_two(self, owner, agent, clerk, *, scopes=("precheck", "mediation"),
                  case="case-alpha", grant="grant-primary",
                  first_request="request-primary", second_request="request-second",
                  first_confirmation="confirm-primary", second_confirmation="confirm-second"):
        self.case(owner, case)
        grant_row = self.grant(owner, agent, case=case, grant=grant, scopes=tuple(scopes))
        first_ticket = self.issue(
            agent, request=first_request, case=case, desk="file-window",
            revision=1, grant=grant_row["id"],
        )
        first_receipt = self.confirm(
            clerk, first_ticket, desk="file-window", confirmation=first_confirmation,
        )
        second_ticket = self.issue(
            agent, request=second_request, case=case, desk="mediation-window",
            revision=2, grant=grant_row["id"],
        )
        second_receipt = self.confirm(
            clerk, second_ticket, desk="mediation-window", confirmation=second_confirmation,
        )
        return {
            "grant": grant_row,
            "tickets": [first_ticket, second_ticket],
            "receipts": [first_receipt, second_receipt],
        }

    def approve(self, auditor, correction_id, **extra):
        payload = {"decision": "approve"}
        payload.update(extra)
        return self.service.decide_correction(auditor, correction_id, payload)

    def test_two_dependent_confirmations_correction_then_new_generation_redo(self):
        owner = self.owner()
        agent = self.agent()
        clerk = self.clerk()
        auditor = self.signin("center-audit")
        court_audit = self.court_auditor()
        chain = self.chain_two(owner, agent, clerk)
        r1, r2 = chain["receipts"]
        t1, t2 = chain["tickets"]
        self.assertEqual((r1["sequence"], r2["sequence"]), (1, 2))
        self.assertEqual(self.service.look_up_case(owner, "case-alpha", {})["phase"], "mediated")

        applied = self.service.apply_correction(owner, "case-alpha", {
            "id": "corr-first", "receipt": r1["sequence"],
            "reason": "复核认定该次预审受理的身份依据不成立",
        })
        self.assertEqual(applied["state"], "pending")
        self.assertEqual(applied["target_receipt"], 1)
        self.assertEqual(applied["filed_generation"], 1)

        # 岗位隔离与机构边界：原经办人、企业负责人、企业审计员、外服务机构审计员均不能决定。
        self.error("forbidden", self.service.decide_correction, clerk, "corr-first",
                   {"decision": "approve"})
        self.error("forbidden", self.service.decide_correction, owner, "corr-first",
                   {"decision": "approve"})
        self.error("forbidden", self.service.decide_correction,
                   self.signin("factory-audit"), "corr-first", {"decision": "approve"})
        self.error("forbidden", self.service.decide_correction, court_audit,
                   "corr-first", {"decision": "approve"})
        proofless_audit = self.signin("center-audit", proof=False)
        self.error("forbidden", self.service.decide_correction, proofless_audit, "corr-first",
                   {"decision": "approve"})
        # 申请本身也只有案件所属企业负责人可以提出。
        self.error("forbidden", self.service.apply_correction, agent, "case-alpha",
                   {"id": "corr-x", "receipt": 1, "reason": "x"})
        self.error("forbidden", self.service.apply_correction,
                   self.signin("another-owner"), "case-alpha",
                   {"id": "corr-x", "receipt": 1, "reason": "x"})

        decision = self.approve(auditor, "corr-first", note="身份依据不成立，准予更正")
        self.assertEqual(decision["state"], "approved")
        self.assertTrue(decision["effective"])
        self.assertEqual(decision["generation_after"], 2)
        self.assertEqual(decision["decider"], "center-audit")
        self.assertEqual([item["sequence"] for item in decision["affected"]], [1, 2])
        self.assertEqual([item["role"] for item in decision["affected"]],
                         ["target", "dependent"])
        self.assertEqual([item["order"] for item in decision["affected"]], [1, 2])
        self.assertEqual([item["sequence"] for item in decision["affected_receipts"]], [1, 2])
        self.assertEqual(decision["case"]["phase"], "draft")
        self.assertEqual(decision["case"]["generation"], 2)

        case = self.service.look_up_case(owner, "case-alpha", {})
        self.assertEqual((case["phase"], case["generation"], case["revision"]), ("draft", 2, 3))

        # 重办阶段正确回到预审：企业工作清单只呈现本地区预审窗口。
        draft_work = self.service.enterprise_cases(owner, {"phase": "draft"})["items"]
        self.assertEqual([item["id"] for item in draft_work], ["case-alpha"])
        self.assertEqual({desk["id"] for desk in draft_work[0]["available_desks"]},
                         {"file-window", "alternate-window"})

        # 决定重试保持同一结果，且不重复落审计；不同决定被拒绝。
        retry = self.approve(auditor, "corr-first", note="身份依据不成立，准予更正")
        self.assertEqual(retry, decision)
        self.error("correction_decided", self.approve, auditor, "corr-first",
                   **{"decision": "reject"})
        audit_names = self.audit_event_names(auditor)
        self.assertEqual(audit_names.count("correction_applied"), 1)
        self.assertEqual(audit_names.count("correction_approved"), 1)

        # 原回执事实仍按原编号取回；原确认号重试仍返回同一张冻结回执。
        self.assertEqual(self.service.receipt(owner, 1, {}), r1)
        self.assertEqual(self.service.receipt(auditor, 2, {}), r2)
        self.assertEqual(self.service.receipt(agent, 1, {}), r1)
        self.assertEqual(self.confirm(clerk, t1), r1)
        self.assertEqual(self.confirm(clerk, t2, desk="mediation-window",
                                      confirmation="confirm-second"), r2)

        # 更正前/后的旧导出包都能用同一密钥按原方式离线核对，且冻结字段不变。
        selection = {"start": self.clock() - 10_000, "end": self.clock() + 10_000,
                     "case": "case-alpha"}
        old_bundle = self.service.export_receipts(owner, selection)
        self.assertEqual(old_bundle["bundle"]["receipts"], [r1, r2])
        self.assertEqual(evidence.verify(self.key, old_bundle),
                         {"valid": True, "organisation": "sample-factory", "receipt_count": 2})

        # 重办使用新的案件代次，并通过仍然有效的现时代理权签发。
        redo_pre = self.issue(agent, request="request-redo-pre", revision=3,
                              grant=chain["grant"]["id"])
        redo_r1 = self.confirm(clerk, redo_pre, confirmation="confirm-redo-1")
        self.assertEqual((redo_r1["accepted_revision"], redo_r1["resulting_revision"]), (3, 4))
        self.assertEqual(redo_r1["resulting_phase"], "accepted")
        redo_med = self.issue(agent, request="request-redo-med", desk="mediation-window",
                               revision=4, grant=chain["grant"]["id"])
        redo_r2 = self.confirm(clerk, redo_med, desk="mediation-window",
                               confirmation="confirm-redo-2")
        self.assertEqual((redo_r2["accepted_revision"], redo_r2["resulting_revision"]), (4, 5))
        self.assertEqual(redo_r2["resulting_phase"], "mediated")
        self.assertEqual(
            self.service.look_up_case(owner, "case-alpha", {})["generation"], 2)

        # 当前查询能区分原回执事实、被撤销的旧受理链接与重办新回执，并给出效力先后。
        timeline = self.service.correction_timeline(owner, "case-alpha", {})
        self.assertEqual(timeline["case"]["generation"], 2)
        by_sequence = {item["sequence"]: item for item in timeline["receipts"]}
        self.assertEqual([item["sequence"] for item in timeline["receipts"]], [1, 2, 3, 4])
        self.assertEqual(by_sequence[1]["generation"], 1)
        self.assertEqual(by_sequence[2]["generation"], 1)
        self.assertEqual(by_sequence[1]["correction_links"][0]["correction_id"], "corr-first")
        self.assertEqual(by_sequence[2]["correction_links"][0]["role"], "dependent")
        self.assertEqual(by_sequence[3]["generation"], 2)
        self.assertEqual(by_sequence[4]["generation"], 2)
        self.assertEqual(by_sequence[3]["correction_links"], [])
        self.assertEqual([item["id"] for item in timeline["corrections"]], ["corr-first"])

        listed = self.service.correction_index(owner, {"case": "case-alpha"})
        self.assertEqual([item["id"] for item in listed["items"]], ["corr-first"])
        self.assertEqual(listed["items"][0]["affected_count"], 2)
        case_listing = self.service.case_corrections(owner, "case-alpha", {"limit": 10})
        self.assertEqual([item["id"] for item in case_listing["items"]], ["corr-first"])

        # 可见性：参与的代理员/原经办人/企业审计员可见；无关机构与人员不可见。
        self.assertEqual(self.service.correction_detail(agent, "corr-first", {})["id"],
                         "corr-first")
        clerk_view = self.service.correction_detail(clerk, "corr-first", {})
        self.assertEqual([item["sequence"] for item in clerk_view["affected_receipts"]], [1, 2])
        self.assertEqual(self.service.correction_detail(self.signin("factory-audit"),
                                                        "corr-first", {})["id"], "corr-first")
        stranger_agent = self.signin("another-agent")
        self.assertEqual(self.service.correction_index(stranger_agent, {})["items"], [])
        self.error("not_found", self.service.correction_detail, stranger_agent,
                   "corr-first", {})
        outsider = self.signin("another-owner")
        self.assertEqual(self.service.correction_index(outsider, {})["items"], [])
        self.error("not_found", self.service.correction_detail, outsider, "corr-first", {})
        self.error("not_found", self.service.correction_detail, court_audit,
                   "corr-first", {})

        # 旧包在更正与重办之后仍可离线核对；新包同时包含四个回执且签名有效。
        self.assertEqual(evidence.verify(self.key, old_bundle)["valid"], True)
        fresh = self.service.export_receipts(owner, selection)
        self.assertEqual(evidence.verify(self.key, fresh)["receipt_count"], 4)
        self.assertTrue(self.service.inspect()["audit"]["valid"])

    def test_rejection_leaves_original_process_and_later_stage_goes_through(self):
        owner = self.owner()
        agent = self.agent()
        clerk = self.clerk()
        court = self.signin("court-clerk")
        auditor = self.signin("center-audit")
        chain = self.chain_two(owner, agent, clerk,
                               scopes=("precheck", "mediation", "court_referral"))
        r1, _r2 = chain["receipts"]
        self.service.apply_correction(owner, "case-alpha", {
            "id": "corr-reject", "receipt": r1["sequence"], "reason": "申请复核"})
        rejected = self.service.decide_correction(auditor, "corr-reject",
                                                  {"decision": "reject", "note": "依据充分"})
        self.assertEqual(rejected["state"], "rejected")
        self.assertFalse(rejected["effective"])
        self.assertEqual(rejected["affected"], [])
        # 决定重试立即返回同一结果。
        self.assertEqual(
            self.service.decide_correction(auditor, "corr-reject",
                                           {"decision": "reject", "note": "依据充分"}),
            rejected,
        )
        case = self.service.look_up_case(owner, "case-alpha", {})
        self.assertEqual((case["phase"], case["generation"], case["revision"]),
                         ("mediated", 1, 3))

        # 拒绝后以原案件进程继续：审务转交确认照常发生。
        court_ticket = self.issue(agent, request="request-court", desk="court-window",
                                  revision=3, grant=chain["grant"]["id"])
        court_receipt = self.confirm(court, court_ticket, desk="court-window",
                                     confirmation="confirm-court")
        self.assertEqual(court_receipt["resulting_phase"], "referred")
        self.assertEqual(court_receipt["sequence"], 3)
        self.assertEqual(
            self.service.look_up_case(owner, "case-alpha", {})["phase"], "referred")

        # 进程推进后再次重试决定，仍返回同一更正结论且不改变案件。
        late_retry = self.service.decide_correction(auditor, "corr-reject",
                                                     {"decision": "reject"})
        self.assertEqual(late_retry["state"], "rejected")
        self.assertEqual(late_retry["decided_at"], rejected["decided_at"])
        self.error("correction_decided", self.service.decide_correction, auditor,
                   "corr-reject", {"decision": "approve"})
        self.assertTrue(self.service.inspect()["audit"]["valid"])

    def test_redo_uses_current_authority_after_old_grant_revoked(self):
        owner = self.owner()
        agent = self.agent()
        clerk = self.clerk()
        auditor = self.signin("center-audit")
        chain = self.chain_two(owner, agent, clerk)
        r1 = chain["receipts"][0]
        self.approve(auditor, self.service.apply_correction(owner, "case-alpha", {
            "id": "corr-reauth", "receipt": r1["sequence"], "reason": "旧代理权基础复核不成立"})["id"])

        # 旧授权被企业撤销后，不能再用它在新代次签发。
        self.service.revoke_delegation(owner, chain["grant"]["id"], {"reason": "更正后撤回旧授权"})
        self.error("forbidden", self.issue, agent, request="request-redo-stale",
                   revision=3, grant=chain["grant"]["id"])

        # 重新授予现时代理权并由代理员确认后，才能按新代次重办。
        fresh = self.grant(owner, agent, grant="grant-redo-current",
                           scopes=("precheck", "mediation"))
        redo_pre = self.issue(agent, request="request-redo-current-1", revision=3,
                              grant=fresh["id"])
        rr1 = self.confirm(clerk, redo_pre, confirmation="confirm-reauth-1")
        self.assertEqual(rr1["delegation"], fresh["id"])
        redo_med = self.issue(agent, request="request-redo-current-2", desk="mediation-window",
                              revision=4, grant=fresh["id"])
        rr2 = self.confirm(clerk, redo_med, desk="mediation-window",
                            confirmation="confirm-reauth-2")
        self.assertEqual(rr2["delegation"], fresh["id"])
        self.assertEqual((rr1["resulting_phase"], rr2["resulting_phase"]),
                         ("accepted", "mediated"))
        self.assertTrue(self.service.inspect()["audit"]["valid"])

    def test_single_segment_case_rolls_back_and_redoes(self):
        owner = self.owner()
        clerk = self.clerk()
        auditor = self.signin("center-audit")
        self.case(owner)
        ticket = self.issue(owner)
        receipt = self.confirm(clerk, ticket)
        self.assertEqual(receipt["resulting_phase"], "accepted")
        applied = self.service.apply_correction(owner, "case-alpha", {
            "id": "corr-one", "receipt": receipt["sequence"], "reason": "唯一受理依据有误"})
        decision = self.approve(auditor, "corr-one")
        self.assertEqual([item["sequence"] for item in decision["affected"]], [1])
        self.assertEqual(decision["case"]["phase"], "draft")
        self.assertEqual(decision["case"]["generation"], 2)
        self.assertEqual(
            self.service.look_up_case(owner, "case-alpha", {})["revision"], 2)

        redone = self.issue(owner, request="request-redo-only", revision=2)
        new_receipt = self.confirm(clerk, redone, confirmation="confirm-redo-only")
        self.assertEqual(new_receipt["sequence"], 2)
        self.assertEqual(new_receipt["resulting_phase"], "accepted")
        timeline = self.service.correction_timeline(owner, "case-alpha", {})
        self.assertEqual([r["sequence"] for r in timeline["receipts"]], [1, 2])
        self.assertEqual(timeline["receipts"][1]["generation"], 2)
        self.assertTrue(self.service.inspect()["audit"]["valid"])

    def test_material_revision_during_pending_application_coexists_with_correction(self):
        owner = self.owner()
        agent = self.agent()
        clerk = self.clerk()
        auditor = self.signin("center-audit")
        chain = self.chain_two(owner, agent, clerk)
        r1, r2 = chain["receipts"]
        self.service.apply_correction(owner, "case-alpha", {
            "id": "corr-version", "receipt": r1["sequence"], "reason": "期间换版"})

        revised = self.service.revise_case(owner, "case-alpha",
                                          {"revision": 3, "document_digest": NEXT_DOC})
        self.assertEqual(revised["revision"], 4)
        self.assertEqual(revised["document_digest"], NEXT_DOC)

        decision = self.approve(auditor, "corr-version")
        self.assertEqual(decision["case"]["phase"], "draft")
        self.assertEqual(decision["case"]["revision"], 4)
        self.assertEqual([item["sequence"] for item in decision["affected"]], [1, 2])

        redo_pre = self.issue(agent, request="request-version-redo-1", revision=4,
                              grant=chain["grant"]["id"])
        redo_r1 = self.confirm(clerk, redo_pre, confirmation="confirm-version-1")
        self.assertEqual(redo_r1["document_digest"], NEXT_DOC)
        self.assertEqual((redo_r1["accepted_revision"], redo_r1["resulting_revision"]), (4, 5))
        redo_med = self.issue(agent, request="request-version-redo-2",
                              desk="mediation-window", revision=5, grant=chain["grant"]["id"])
        redo_r2 = self.confirm(clerk, redo_med, desk="mediation-window",
                               confirmation="confirm-version-2")
        self.assertEqual(redo_r2["document_digest"], NEXT_DOC)
        # 旧回执冻结在旧材料摘要上。
        self.assertEqual(self.service.receipt(owner, r1["sequence"], {})["document_digest"], DOC)
        self.assertEqual(self.service.receipt(owner, r2["sequence"], {})["document_digest"], DOC)
        self.assertTrue(self.service.inspect()["audit"]["valid"])

    def test_new_confirmation_during_pending_application_is_captured_as_affected(self):
        owner = self.owner()
        agent = self.agent()
        clerk = self.clerk()
        auditor = self.signin("center-audit")
        self.case(owner)
        grant = self.grant(owner, agent, scopes=("precheck", "mediation"))
        t1 = self.issue(agent, grant=grant["id"])
        r1 = self.confirm(clerk, t1)
        self.service.apply_correction(owner, "case-alpha", {
            "id": "corr-new-confirm", "receipt": r1["sequence"], "reason": "申请后出现新确认"})

        # 决定作出前案件照常推进：第二段相依确认在申请待决期间完成。
        t2 = self.issue(agent, request="request-second", desk="mediation-window",
                        revision=2, grant=grant["id"])
        r2 = self.confirm(clerk, t2, desk="mediation-window", confirmation="confirm-second")
        self.assertEqual(r2["resulting_phase"], "mediated")
        self.assertEqual(
            self.service.look_up_case(owner, "case-alpha", {})["phase"], "mediated")

        decision = self.approve(auditor, "corr-new-confirm")
        self.assertEqual([item["sequence"] for item in decision["affected"]], [1, 2])
        self.assertEqual(decision["affected"][1]["role"], "dependent")
        self.assertEqual(decision["case"]["phase"], "draft")
        # 新形成的回执是一张可查的受影响回执。
        detail = self.service.correction_detail(auditor, "corr-new-confirm", {})
        self.assertEqual({r["sequence"] for r in detail["affected_receipts"]}, {1, 2})
        self.assertTrue(self.service.inspect()["audit"]["valid"])

    def test_concurrent_decision_and_confirmation_cannot_push_old_branch_afterward(self):
        owner = self.owner()
        clerk = self.clerk()
        auditor = self.signin("center-audit")
        self.case(owner)
        first_ticket = self.issue(owner, request="request-first")
        first_receipt = self.confirm(clerk, first_ticket, confirmation="confirm-first")
        # 一张旧分支的调解凭证已签发但尚未兑现。
        pending_ticket = self.issue(owner, request="request-mediation",
                                    desk="mediation-window", revision=2)
        self.service.apply_correction(owner, "case-alpha", {
            "id": "corr-race", "receipt": first_receipt["sequence"], "reason": "并发竞态"})

        ready = Barrier(2)

        def decide():
            ready.wait(timeout=4)
            try:
                return ("decision", self.approve(auditor, "corr-race"))
            except Problem as exc:
                return ("decision_error", exc.code)

        def confirm_pending():
            ready.wait(timeout=4)
            try:
                receipt = self.confirm(clerk, pending_ticket, desk="mediation-window",
                                       confirmation="confirm-race-mediation")
                return ("receipt", receipt)
            except Problem as exc:
                return ("blocked", exc.code)

        with ThreadPoolExecutor(max_workers=2) as workers:
            decision_outcome, confirm_outcome = list(
                workers.map(lambda fn: fn(), (decide, confirm_pending)))
        self.assertEqual(decision_outcome[0], "decision")
        decision = decision_outcome[1]
        self.assertIsInstance(decision, dict)
        self.assertEqual(decision["state"], "approved")

        case = self.service.look_up_case(owner, "case-alpha", {})
        self.assertEqual((case["phase"], case["generation"]), ("draft", 2))
        detail = self.service.correction_detail(auditor, "corr-race", {})
        affected = [item["sequence"] for item in detail["affected"]]
        if confirm_outcome[0] == "receipt":
            # 确认先提交：它先形成一张可查的受影响回执，决定将其纳入后缀。
            self.assertEqual(confirm_outcome[1]["resulting_phase"], "mediated")
            self.assertEqual(affected, [1, 2])
        else:
            # 决定先生效：并发确认被明确挡住。
            self.assertEqual(confirm_outcome[0], "blocked")
            self.assertIn(confirm_outcome[1], {
                "handoff_unavailable", "branch_corrected", "stale_revision",
                "case_phase_mismatch", "database_busy",
            })
            self.assertEqual(affected, [1])

        # 无论竞态结果如何，事后再用旧凭证、新确认号都不能把案件推回旧分支。
        error = None
        try:
            self.confirm(clerk, pending_ticket, desk="mediation-window",
                         confirmation="confirm-after-race")
        except Problem as exc:
            error = exc.code
        self.assertIn(error, {"handoff_unavailable", "branch_corrected", "stale_revision",
                              "case_phase_mismatch"})
        self.assertEqual(
            self.service.look_up_case(owner, "case-alpha", {})["phase"], "draft")
        self.assertTrue(self.service.inspect()["audit"]["valid"])

    def test_dead_branch_application_cannot_rewind_current_flow(self):
        owner = self.owner()
        agent = self.agent()
        clerk = self.clerk()
        auditor = self.signin("center-audit")
        chain = self.chain_two(owner, agent, clerk)
        r1, r2 = chain["receipts"]
        c1 = self.approve(auditor, self.service.apply_correction(owner, "case-alpha", {
            "id": "corr-first", "receipt": r1["sequence"], "reason": "首次更正"})["id"])
        self.assertEqual(c1["generation_after"], 2)

        # 按新代次重办两段。
        redo1 = self.confirm(clerk, self.issue(
            agent, request="request-redo-pre", revision=3, grant=chain["grant"]["id"]),
            confirmation="confirm-redo-1")
        redo2_ticket = self.issue(agent, request="request-redo-med", desk="mediation-window",
                                  revision=4, grant=chain["grant"]["id"])
        redo2 = self.confirm(clerk, redo2_ticket, desk="mediation-window",
                             confirmation="confirm-redo-2")
        self.assertEqual([redo1["sequence"], redo2["sequence"]], [3, 4])
        self.assertEqual(self.service.look_up_case(owner, "case-alpha", {})["phase"], "mediated")

        # 针对已失效旧分支（旧第二段回执 seq2）的另一项申请。
        second = self.service.apply_correction(owner, "case-alpha", {
            "id": "corr-dead", "receipt": r2["sequence"], "reason": "重复追究旧分支"})
        dead_decision = self.approve(auditor, second["id"])
        self.assertEqual(dead_decision["state"], "approved")
        self.assertFalse(dead_decision["effective"])
        self.assertEqual(dead_decision["superseded_by"], "corr-first")
        self.assertEqual(dead_decision["affected"], [])
        # 当前流程没有被再次倒退。
        case = self.service.look_up_case(owner, "case-alpha", {})
        self.assertEqual((case["phase"], case["generation"], case["revision"]),
                         ("mediated", 2, 5))
        current = self.service.receipt_index(owner, {"case": "case-alpha"})["items"]
        self.assertEqual([item["sequence"] for item in current], [1, 2, 3, 4])
        # 重试该决定结果不变。
        self.assertEqual(self.approve(auditor, "corr-dead"), dead_decision)

        # 针对当代次新回执的申请仍是有效更正，可以再次回退到重办阶段。
        third_apply = self.service.apply_correction(owner, "case-alpha", {
            "id": "corr-live", "receipt": redo1["sequence"], "reason": "新代次受理仍有问题"})
        third = self.approve(auditor, third_apply["id"])
        self.assertTrue(third["effective"])
        self.assertEqual(third["generation_after"], 3)
        self.assertEqual([item["sequence"] for item in third["affected"]], [3, 4])
        self.assertEqual(third["case"]["phase"], "draft")
        self.assertTrue(self.service.inspect()["audit"]["valid"])

    def test_correction_input_validation(self):
        owner = self.owner()
        clerk = self.clerk()
        auditor = self.signin("center-audit")
        self.case(owner)
        self.error("invalid_fields", self.service.apply_correction, owner, "case-alpha",
                   {"id": "corr-bad", "receipt": 1})
        self.error("invalid_fields", self.service.apply_correction, owner, "case-alpha",
                   {"id": "corr-bad", "receipt": 1, "reason": "x", "extra": 1})
        self.error("invalid_number", self.service.apply_correction, owner, "case-alpha",
                   {"id": "corr-bad", "receipt": 0, "reason": "理由"})
        self.error("invalid_identifier", self.service.apply_correction, owner, "case-alpha",
                   {"id": "Bad-Corr", "receipt": 1, "reason": "理由"})
        self.error("not_found", self.service.apply_correction, owner, "case-alpha",
                   {"id": "corr-missing-receipt", "receipt": 999, "reason": "理由"})
        # 另一案件的回执不能作为本案件更正依据。
        self.case(owner, "case-bravo")
        other_ticket = self.issue(owner, case="case-bravo", request="request-bravo")
        other_receipt = self.confirm(clerk, other_ticket, confirmation="confirm-bravo")
        self.error("receipt_case_mismatch", self.service.apply_correction, owner, "case-alpha",
                   {"id": "corr-cross", "receipt": other_receipt["sequence"], "reason": "串案"})
        self.error("invalid_choice", self.service.decide_correction, auditor,
                   "corr-does-not-exist", {"decision": "maybe"})
        self.error("not_found", self.service.decide_correction, auditor,
                   "corr-does-not-exist", {"decision": "approve"})


class CorrectionWire(Scenario):
    """通过回环 HTTP 应用入口完成的端到端复核决定与查询。"""

    def setUp(self):
        super().setUp()
        self.server = Server(0, self.service)
        self.worker = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        self.worker.start()
        self.addCleanup(self.finish_server)
        self.client = desk_client.Client(self.server.server_port)

    def finish_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.worker.join(timeout=2)

    def wire(self, method, url, *, token=None, body=None):
        headers = {"Content-Type": "application/json"} if body is not None else {}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        try:
            connection.request(method, url, body=body, headers=headers)
            response = connection.getresponse()
            raw = response.read()
            return response.status, json.loads(raw) if raw else {}
        finally:
            connection.close()

    def connect_as(self, principal):
        signed = self.client.call("POST", "/v1/session",
                                  data={"person": principal, "password": self.passwords[principal]})
        session = desk_client.SessionFile(signed["session_token"], principal,
                                          signed["expires_at"], self.server.server_port)
        self.client.call("POST", "/v1/session/recheck", session=session,
                         data={"password": self.passwords[principal]})
        return session

    def test_http_entry_decision_queries_and_redo_with_frozen_snapshot_coexistence(self):
        owner = self.connect_as("factory-owner")
        agent = self.connect_as("agency-agent")
        clerk = self.connect_as("center-clerk")
        auditor = self.connect_as("center-audit")

        created = self.client.call("POST", "/v1/cases", session=owner, data={
            "id": "case-wire-corr", "title": "线上更正合成案", "region": "sample-county",
            "document_digest": DOC,
        })
        self.assertEqual(created["phase"], "draft")
        grant = self.client.call("POST", "/v1/cases/case-wire-corr/delegations", session=owner, data={
            "id": "grant-wire-corr", "agent": "agency-agent",
            "scopes": ["precheck", "mediation"], "expires_at": self.clock() + 1800,
        })
        self.assertEqual(grant["state"], "offered")
        self.client.call("POST", "/v1/delegations/grant-wire-corr/accept", session=agent, data={})

        ticket1 = self.client.call("POST", "/v1/handoffs", session=agent, data={
            "request_id": "wire-req-1", "case_id": "case-wire-corr", "revision": 1,
            "desk": "file-window", "delegation": "grant-wire-corr",
        })
        receipt1 = self.client.call(
            "POST", "/v1/desks/file-window/receive", session=clerk,
            data={"confirmation_id": "wire-confirm-1", "handoff_token": ticket1["handoff_token"]})
        ticket2 = self.client.call("POST", "/v1/handoffs", session=agent, data={
            "request_id": "wire-req-2", "case_id": "case-wire-corr", "revision": 2,
            "desk": "mediation-window", "delegation": "grant-wire-corr",
        })
        receipt2 = self.client.call(
            "POST", "/v1/desks/mediation-window/receive", session=clerk,
            data={"confirmation_id": "wire-confirm-2", "handoff_token": ticket2["handoff_token"]})
        self.assertEqual((receipt1["resulting_phase"], receipt2["resulting_phase"]),
                         ("accepted", "mediated"))

        applied = self.client.call(
            "POST", "/v1/cases/case-wire-corr/corrections", session=owner, data={
                "id": "wire-corr-1", "receipt": receipt1["sequence"],
                "reason": "审务复核发现身份依据不成立",
            })
        self.assertEqual(applied["state"], "pending")
        self.assertEqual(applied["target_receipt"], receipt1["sequence"])

        # 未携带凭据的决定请求被协议层拒绝。
        status, response = self.wire(
            "POST", "/v1/corrections/wire-corr-1/decision",
            body=json.dumps({"decision": "approve"}))
        self.assertEqual((status, response["error"]["code"]), (401, "authentication_required"))
        # 原经办人通过应用入口作出决定被授权检查拒绝。
        self.error("forbidden", self.client.call, "POST",
                   "/v1/corrections/wire-corr-1/decision", session=clerk,
                   data={"decision": "approve"})

        decision = self.client.call(
            "POST", "/v1/corrections/wire-corr-1/decision", session=auditor,
            data={"decision": "approve", "note": "复核决定生效"})
        self.assertEqual(decision["state"], "approved")
        self.assertEqual([item["sequence"] for item in decision["affected"]],
                         [receipt1["sequence"], receipt2["sequence"]])
        # 重试同一决定得到同一结果。
        retried = self.client.call(
            "POST", "/v1/corrections/wire-corr-1/decision", session=auditor,
            data={"decision": "approve", "note": "复核决定生效"})
        self.assertEqual(retried, decision)

        detail = self.client.call("GET", "/v1/corrections/wire-corr-1", session=auditor)
        self.assertEqual(detail["case"]["phase"], "draft")
        listing = self.client.call("GET", "/v1/corrections?case=case-wire-corr&limit=10",
                                   session=owner)
        self.assertEqual([item["id"] for item in listing["items"]], ["wire-corr-1"])
        timeline = self.client.call(
            "GET", "/v1/cases/case-wire-corr/correction-timeline", session=owner)
        self.assertEqual([item["id"] for item in timeline["corrections"]], ["wire-corr-1"])
        fetched = self.client.call(
            "GET", f"/v1/receipts/{receipt1['sequence']}", session=owner)
        self.assertEqual(fetched, receipt1)

        current = self.client.call("GET", "/v1/cases/case-wire-corr", session=owner)
        self.assertEqual((current["phase"], current["generation"], current["revision"]),
                         ("draft", 2, 3))

        redo1 = self.client.call("POST", "/v1/handoffs", session=agent, data={
            "request_id": "wire-redo-1", "case_id": "case-wire-corr", "revision": 3,
            "desk": "file-window", "delegation": "grant-wire-corr",
        })
        new1 = self.client.call(
            "POST", "/v1/desks/file-window/receive", session=clerk,
            data={"confirmation_id": "wire-redo-confirm-1",
                  "handoff_token": redo1["handoff_token"]})
        redo2 = self.client.call("POST", "/v1/handoffs", session=agent, data={
            "request_id": "wire-redo-2", "case_id": "case-wire-corr", "revision": 4,
            "desk": "mediation-window", "delegation": "grant-wire-corr",
        })
        new2 = self.client.call(
            "POST", "/v1/desks/mediation-window/receive", session=clerk,
            data={"confirmation_id": "wire-redo-confirm-2",
                  "handoff_token": redo2["handoff_token"]})
        self.assertEqual(new1["resulting_phase"], "accepted")
        self.assertEqual(new2["resulting_phase"], "mediated")
        self.assertEqual(new1["sequence"], receipt2["sequence"] + 1)
        self.assertEqual(new2["sequence"], receipt2["sequence"] + 2)

        audit_view = self.client.call("GET", "/v1/audit?limit=100", session=auditor)
        names = [row["event"] for row in audit_view["items"]]
        self.assertIn("correction_applied", names)
        self.assertIn("correction_approved", names)
        self.assertTrue(self.service.inspect()["audit"]["valid"])

        # 终端客户端的更正查询命令可用独立会话文件工作。
        owner_path = self.root / "wire-owner.session"
        auditor_path = self.root / "wire-audit.session"
        desk_client.save_session(owner_path, owner)
        desk_client.save_session(auditor_path, auditor)
        parse = desk_client.parser().parse_args

        def command(session_path, *operation):
            return parse(["--port", str(self.server.server_port),
                          "--session", str(session_path), *operation])

        listing_cli = desk_client.run(command(owner_path, "corrections", "--case",
                                              "case-wire-corr"))
        self.assertEqual([item["id"] for item in listing_cli["items"]], ["wire-corr-1"])
        detail_cli = desk_client.run(command(auditor_path, "correction", "wire-corr-1"))
        self.assertEqual(detail_cli["state"], "approved")

    def test_cli_apply_and_decision_commands_drive_the_workflow(self):
        owner_session = self.connect_as("factory-owner")
        agent_session = self.connect_as("agency-agent")
        clerk_session = self.connect_as("center-clerk")
        audit_session = self.connect_as("center-audit")
        owner_path = self.root / "cli-owner.session"
        audit_path = self.root / "cli-audit.session"
        desk_client.save_session(owner_path, owner_session)
        desk_client.save_session(audit_path, audit_session)

        self.case(owner_session.token, "case-cli-corr")
        grant = self.grant(owner_session.token, agent_session.token,
                           case="case-cli-corr", grant="grant-cli",
                           scopes=("precheck",))
        ticket = self.issue(agent_session.token, case="case-cli-corr", grant=grant["id"],
                             request="cli-request-1")
        receipt = self.confirm(clerk_session.token, ticket, confirmation="cli-confirm-1")

        apply_payload = self.root / "apply.json"
        apply_payload.write_text(json.dumps({
            "id": "cli-corr-1", "receipt": receipt["sequence"], "reason": "终端提交的更正申请",
        }, ensure_ascii=False), encoding="utf-8")
        decide_payload = self.root / "decide.json"
        decide_payload.write_text(json.dumps({
            "decision": "approve", "note": "终端审计决定",
        }, ensure_ascii=False), encoding="utf-8")
        parse = desk_client.parser().parse_args

        def command(session_path, *operation):
            return parse(["--port", str(self.server.server_port),
                          "--session", str(session_path), *operation])

        applied = desk_client.run(command(owner_path, "correction-apply",
                                          "case-cli-corr", str(apply_payload)))
        self.assertEqual(applied["state"], "pending")
        decided = desk_client.run(command(audit_path, "correction-decide",
                                          "cli-corr-1", str(decide_payload)))
        self.assertEqual(decided["state"], "approved")
        self.assertEqual(decided["decider"], "center-audit")
        self.assertEqual(decided["case"]["phase"], "draft")
        listing = desk_client.run(command(owner_path, "corrections", "--state", "approved"))
        self.assertIn("cli-corr-1", [item["id"] for item in listing["items"]])
        self.assertTrue(self.service.inspect()["audit"]["valid"])

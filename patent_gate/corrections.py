"""正式受理更正：企业负责人申请、原回执所属服务机构审计员决定、分支回退与代次切换。

更正只追加业务记录与审计事件，不修改任何冻结回执：

* ``corrections`` 记录申请与复核决定的生命周期；
* ``correction_receipts`` 记录决定生效时被撤销效力的回执后缀（原回执及其相依阶段），
  按生效顺序给出 ``link_order``，供参与机构追溯撤销效力先后；
* 生效时案件阶段回到所指原回执的 ``prior_phase``，案件代次 +1，
  旧代次在途凭证一律取消；重办必须按当代次重新签发并通过现时代理权检查。
"""

from dataclasses import dataclass

from . import audit, cases, handoffs, identity, receipts
from .contracts import (
    choice, conflict, denied, exact_object, identifier, integer, label, missing,
)

STATES = ("pending", "approved", "rejected")
DECISIONS = ("approve", "reject")
ROLE_TARGET = "target"
ROLE_DEPENDENT = "dependent"
MAX_REASON = 240
TIMELINE_LIMIT = 1000


@dataclass(frozen=True)
class CorrectionFilters:
    """更正清单可组合的查询条件。"""

    case: str | None = None
    state: str | None = None
    after: int = 0
    limit: int = 40

    @classmethod
    def from_mapping(cls, data):
        exact_object(data, optional=("case", "state", "after", "limit"))
        case_id = identifier(data["case"], "案件") if "case" in data else None
        state = choice(data["state"], STATES, "更正状态") if "state" in data else None
        after = integer(data.get("after", 0), "游标", high=2**63 - 1)
        limit = integer(data.get("limit", 40), "页大小", low=1, high=100)
        return cls(case_id, state, after, limit)


def load(cx, correction_id):
    row = cx.execute(
        """SELECT c.*, cs.enterprise AS enterprise_id
           FROM corrections c JOIN cases cs ON cs.id = c.case_id
           WHERE c.id = ?""",
        (correction_id,),
    ).fetchone()
    if row is None:
        missing("更正申请")
    return row


def present(row):
    return {
        "sequence": row["sequence"],
        "id": row["id"],
        "case_id": row["case_id"],
        "target_receipt": row["target_receipt"],
        "applicant": row["applicant"],
        "reason": row["reason"],
        "state": row["state"],
        "decision": row["decision"],
        "decision_note": row["decision_note"],
        "created_at": row["created_at"],
        "decided_at": row["decided_at"],
        "decider": row["decider"],
        "effect_at": row["effect_at"],
        "effective": bool(row["effective"]),
        "filed_generation": row["filed_generation"],
        "generation_after": row["generation_after"],
        "superseded_by": row["superseded_by"],
    }


def visibility_predicate(actor):
    """更正记录的机构/个人边界，与回执可见范围保持同一套参与关系。"""
    if actor.role in {"controller", "auditor"}:
        return (
            """(cs.enterprise = ?
                OR EXISTS (SELECT 1 FROM receipts t
                           WHERE t.sequence = c.target_receipt AND t.desk_organisation = ?)
                OR EXISTS (SELECT 1 FROM correction_receipts cr
                           JOIN receipts r ON r.sequence = cr.receipt_sequence
                           WHERE cr.correction_sequence = c.sequence
                             AND r.desk_organisation = ?))""",
            (actor.organisation, actor.organisation, actor.organisation),
        )
    if actor.role == "agent":
        column = "actor"
    else:
        column = "clerk"
    return (
        f"""EXISTS (SELECT 1 FROM receipts r WHERE r.{column} = ? AND (
                r.sequence = c.target_receipt
                OR r.sequence IN (SELECT cr.receipt_sequence FROM correction_receipts cr
                                  WHERE cr.correction_sequence = c.sequence)))""",
        (actor.person,),
    )


def visible_receipt_map(cx, actor, sequences):
    sequences = list(sequences)
    if not sequences:
        return {}
    condition, parameters = receipts.visibility(actor)
    marks = ",".join("?" for _ in sequences)
    rows = cx.execute(
        f"SELECT * FROM receipts WHERE sequence IN ({marks}) AND {condition}",
        (*sequences, *parameters),
    ).fetchall()
    return {row["sequence"]: row for row in rows}


def build_view(cx, actor, row):
    """组装更正详情：更正效力图始终按更正边界给出，回执事实另按回执权限投影。"""
    view = present(row)
    target_map = visible_receipt_map(cx, actor, [row["target_receipt"]])
    view["target"] = receipts.display(target_map[row["target_receipt"]]) \
        if row["target_receipt"] in target_map else None

    links = cx.execute(
        """SELECT cr.receipt_sequence, cr.role, cr.link_order, cr.affected_at,
                  r.generation AS receipt_generation
           FROM correction_receipts cr JOIN receipts r ON r.sequence = cr.receipt_sequence
           WHERE cr.correction_sequence = ? ORDER BY cr.link_order""",
        (row["sequence"],),
    ).fetchall()
    sequences = [link["receipt_sequence"] for link in links]
    visible = visible_receipt_map(cx, actor, sequences)
    view["affected"] = [
        {
            "sequence": link["receipt_sequence"],
            "role": link["role"],
            "order": link["link_order"],
            "affected_at": link["affected_at"],
            "generation": link["receipt_generation"],
        }
        for link in links
    ]
    view["affected_receipts"] = [
        receipts.display(visible[link["receipt_sequence"]]) | {
            "generation": visible[link["receipt_sequence"]]["generation"],
            "role": link["role"],
        }
        for link in links if link["receipt_sequence"] in visible
    ]
    view["case"] = cases.describe(cases.get_case(cx, row["case_id"]))
    return view


def detail(cx, actor, correction_id):
    correction_id = identifier(correction_id, "更正申请")
    condition, parameters = visibility_predicate(actor)
    row = cx.execute(
        f"""SELECT c.*, cs.enterprise AS enterprise_id
            FROM corrections c JOIN cases cs ON cs.id = c.case_id
            WHERE c.id = ? AND {condition}""",
        (correction_id, *parameters),
    ).fetchone()
    if row is None:
        missing("更正申请")
    return build_view(cx, actor, row)


def search(cx, actor, data, *, fixed_case=None):
    filters = CorrectionFilters.from_mapping(data)
    case_id = fixed_case or filters.case
    condition, parameters = visibility_predicate(actor)
    where = ["c.sequence > ?", condition]
    args = [filters.after, *parameters]
    if case_id is not None:
        where.append("cs.id = ?")
        args.append(case_id)
    if filters.state is not None:
        where.append("c.state = ?")
        args.append(filters.state)
    rows = cx.execute(
        f"""SELECT c.* FROM corrections c JOIN cases cs ON cs.id = c.case_id
            WHERE {' AND '.join(where)} ORDER BY c.sequence LIMIT ?""",
        (*args, filters.limit + 1),
    ).fetchall()
    page = rows[:filters.limit]
    counts = {}
    if page:
        marks = ",".join("?" for _ in page)
        counts = {
            item["correction_sequence"]: item["count"]
            for item in cx.execute(
                f"""SELECT correction_sequence, COUNT(*) AS count
                    FROM correction_receipts WHERE correction_sequence IN ({marks})
                    GROUP BY correction_sequence""",
                [row["sequence"] for row in page],
            ).fetchall()
        }
    items = [present(row) | {"affected_count": counts.get(row["sequence"], 0)} for row in page]
    return {
        "items": items,
        "next_after": page[-1]["sequence"] if len(rows) > filters.limit else None,
    }


def apply(cx, now, actor, case_id, data):
    exact_object(data, required=("id", "receipt", "reason"))
    application_id = identifier(data["id"], "更正申请编号")
    case = cases.get_case(cx, identifier(case_id, "案件"))
    cases.owner(cx, actor, case)
    identity.require_recent_proof(cx, actor, now)
    target_sequence = integer(data["receipt"], "原回执编号", low=1, high=2**63 - 1)
    reason = label(data["reason"], "更正理由", limit=MAX_REASON)
    target = cx.execute("SELECT * FROM receipts WHERE sequence = ?", (target_sequence,)).fetchone()
    if target is None:
        missing("原回执")
    if target["case_id"] != case["id"]:
        conflict("receipt_case_mismatch", "更正所依据的原回执不属于该案件")
    if cx.execute("SELECT 1 FROM corrections WHERE id = ?", (application_id,)).fetchone():
        conflict("correction_exists", "更正申请编号已登记")
    cx.execute(
        """INSERT INTO corrections (
               id, case_id, target_receipt, applicant, reason, state, created_at, filed_generation
           ) VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)""",
        (application_id, case["id"], target_sequence, actor.person, reason, now, case["generation"]),
    )
    audit.append(
        cx, now, actor.person, "correction_applied", application_id, case=case["id"],
        audience=(case["enterprise"], target["desk_organisation"]),
        payload={
            "target_receipt": target_sequence,
            "confirmation_id": target["confirmation_id"],
            "filed_generation": case["generation"],
            "reason": reason,
        },
    )
    row = load(cx, application_id)
    return build_view(cx, actor, row)


def _authorize_decider(cx, actor, target):
    if actor.role != "auditor":
        denied("只有原回执所属服务机构的审计人员可以作出复核决定")
    if actor.organisation != target["desk_organisation"]:
        denied("只有原回执所属服务机构的审计人员可以作出该决定")
    if actor.person == target["clerk"]:
        denied("复核决定须由与原接收经办人不同的审计人员作出岗位隔离")


def _branch(cx, case_id, target_sequence):
    """目标回执及其后全部回执构成相依后缀；顺序即受理推进顺序。"""
    return cx.execute(
        """SELECT * FROM receipts WHERE case_id = ? AND sequence >= ? ORDER BY sequence""",
        (case_id, target_sequence),
    ).fetchall()


def _cancel_issued(cx, now, actor_id, case_id, enterprise_id):
    tickets = cx.execute(
        "SELECT * FROM handoffs WHERE case_id = ? AND state = 'issued' ORDER BY id",
        (case_id,),
    ).fetchall()
    canceled = 0
    for ticket in tickets:
        issuer = identity.get_person(cx, ticket["actor"])
        handoffs.cancel(
            cx, now, ticket, actor_id, "acceptance_corrected",
            (enterprise_id, issuer["organisation"]),
        )
        canceled += 1
    return canceled


def _apply_effect(cx, now, actor, row, target, note):
    case = cases.get_case(cx, row["case_id"])
    current_generation = case["generation"]
    branch = _branch(cx, row["case_id"], target["sequence"])
    affected_sequences = [receipt["sequence"] for receipt in branch]
    audience = {case["enterprise"]}
    for receipt_row in branch:
        audience.add(receipt_row["desk_organisation"])
        audience.add(receipt_row["actor_organisation"])

    canceled = _cancel_issued(cx, now, actor.person, case["id"], case["enterprise"])

    updated = cx.execute(
        """UPDATE cases
           SET phase = ?, generation = generation + 1, changed_at = ?, closed_at = NULL
           WHERE id = ? AND generation = ?""",
        (target["prior_phase"], now, case["id"], current_generation),
    )
    if updated.rowcount != 1:
        conflict("correction_concurrent", "案件代次已变更，请刷新后重试")
    new_generation = current_generation + 1

    for order, receipt_row in enumerate(branch, 1):
        role = ROLE_TARGET if receipt_row["sequence"] == target["sequence"] else ROLE_DEPENDENT
        cx.execute(
            """INSERT INTO correction_receipts
                   (correction_sequence, receipt_sequence, role, link_order, affected_at)
               VALUES (?, ?, ?, ?, ?)""",
            (row["sequence"], receipt_row["sequence"], role, order, now),
        )

    cx.execute(
        """UPDATE corrections
           SET state = 'approved', decision = 'approve', decision_note = ?, decided_at = ?,
               decider = ?, effect_at = ?, effective = 1, generation_after = ?
           WHERE sequence = ?""",
        (note, now, actor.person, now, new_generation, row["sequence"]),
    )
    audit.append(
        cx, now, actor.person, "correction_approved", row["id"], case=case["id"],
        audience=tuple(audience),
        payload={
            "target_receipt": target["sequence"],
            "affected": affected_sequences,
            "roles": {str(item["sequence"]): (ROLE_TARGET if item["sequence"] == target["sequence"]
                                              else ROLE_DEPENDENT) for item in branch},
            "return_phase": target["prior_phase"],
            "generation": new_generation,
            "canceled_handoffs": canceled,
            "note": note,
        },
    )


def decide(cx, now, actor, correction_id, data):
    exact_object(data, required=("decision",), optional=("note",))
    application_id = identifier(correction_id, "更正申请")
    verdict = choice(data["decision"], DECISIONS, "复核决定")
    note = label(data["note"], "决定说明", limit=MAX_REASON) if "note" in data else None
    row = load(cx, application_id)
    target = cx.execute("SELECT * FROM receipts WHERE sequence = ?",
                        (row["target_receipt"],)).fetchone()
    if target is None:  # 理论上受外键保护，保留防御
        missing("原回执")
    _authorize_decider(cx, actor, target)
    identity.require_recent_proof(cx, actor, now)

    if row["state"] != "pending":
        # 决定重试：同一申请的同一决定返回同一结果，不重复落审计与效力。
        if row["decision"] != verdict:
            conflict("correction_decided", "该更正申请已作出不同决定，不能变更")
        return build_view(cx, actor, load(cx, application_id))

    if verdict == "reject":
        cx.execute(
            """UPDATE corrections SET state = 'rejected', decision = 'reject', decision_note = ?,
                   decided_at = ?, decider = ? WHERE sequence = ?""",
            (note, now, actor.person, row["sequence"]),
        )
        audit.append(
            cx, now, actor.person, "correction_rejected", application_id, case=row["case_id"],
            audience=(row["enterprise_id"], target["desk_organisation"]),
            payload={"target_receipt": target["sequence"], "note": note},
        )
        return build_view(cx, actor, load(cx, application_id))

    already = cx.execute(
        """SELECT c.id FROM correction_receipts cr
           JOIN corrections c ON c.sequence = cr.correction_sequence
           WHERE cr.receipt_sequence = ? AND c.state = 'approved'
           ORDER BY c.sequence DESC LIMIT 1""",
        (target["sequence"],),
    ).fetchone()
    if already is not None:
        # 目标回执所属分支已被先前生效更正撤销：本次批准只登记复核结论，
        # 不再倒退当前流程，也不重复建立效力链接。
        cx.execute(
            """UPDATE corrections
               SET state = 'approved', decision = 'approve', decision_note = ?, decided_at = ?,
                   decider = ?, effect_at = ?, effective = 0, superseded_by = ?
               WHERE sequence = ?""",
            (note, now, actor.person, now, already["id"], row["sequence"]),
        )
        audit.append(
            cx, now, actor.person, "correction_approved", application_id, case=row["case_id"],
            audience=(row["enterprise_id"], target["desk_organisation"]),
            payload={
                "target_receipt": target["sequence"], "effective": False,
                "superseded_by": already["id"], "note": note,
            },
        )
        return build_view(cx, actor, load(cx, application_id))

    _apply_effect(cx, now, actor, row, target, note)
    return build_view(cx, actor, load(cx, application_id))


def timeline(cx, now, actor, case_id):
    case = cases.get_case(cx, identifier(case_id, "案件"))
    condition, parameters = visibility_predicate(actor)
    visible_correction = cx.execute(
        f"""SELECT 1 FROM corrections c JOIN cases cs ON cs.id = c.case_id
            WHERE cs.id = ? AND {condition} LIMIT 1""",
        (case["id"], *parameters),
    ).fetchone()
    if not visible_correction and not delegations_case_visible(cx, now, actor, case):
        missing("案件")

    correction_rows = cx.execute(
        f"""SELECT c.* FROM corrections c JOIN cases cs ON cs.id = c.case_id
            WHERE cs.id = ? AND {condition} ORDER BY c.sequence LIMIT ?""",
        (case["id"], *parameters, TIMELINE_LIMIT),
    ).fetchall()
    corrections = [build_view(cx, actor, row) for row in correction_rows]
    visible_sequences = {row["sequence"] for row in correction_rows}

    link_rows = []
    if visible_sequences:
        marks = ",".join("?" for _ in visible_sequences)
        link_rows = cx.execute(
            f"""SELECT cr.receipt_sequence, cr.correction_sequence, cr.role, cr.link_order,
                       cr.affected_at, c.id AS correction_id, c.state AS correction_state
                FROM correction_receipts cr JOIN corrections c ON c.sequence = cr.correction_sequence
                WHERE c.sequence IN ({marks}) ORDER BY cr.link_order""",
            tuple(visible_sequences),
        ).fetchall()
    annotations = {}
    for link in link_rows:
        if link["correction_sequence"] not in visible_sequences:
            continue
        annotations.setdefault(link["receipt_sequence"], []).append({
            "correction_id": link["correction_id"],
            "state": link["correction_state"],
            "role": link["role"],
            "order": link["link_order"],
            "affected_at": link["affected_at"],
        })

    receipt_rows = cx.execute(
        "SELECT * FROM receipts WHERE case_id = ? ORDER BY sequence", (case["id"],),
    ).fetchall()
    visible_receipts = visible_receipt_map(cx, actor, [row["sequence"] for row in receipt_rows])
    receipt_items = []
    for row in receipt_rows:
        if row["sequence"] not in visible_receipts:
            continue
        item = receipts.display(row)
        item["generation"] = row["generation"]
        item["correction_links"] = annotations.get(row["sequence"], [])
        receipt_items.append(item)

    return {
        "case": cases.describe(case),
        "corrections": corrections,
        "receipts": receipt_items,
    }


def delegations_case_visible(cx, now, actor, case):
    # 延迟导入避免模块环。
    from . import delegations
    return delegations.case_visible(cx, now, actor, case)

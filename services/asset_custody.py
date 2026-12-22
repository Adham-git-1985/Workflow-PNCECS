"""Employee review and traceable fixed-asset custody transactions.

Callers own commit/rollback; notifications and changes share one transaction.
"""
from datetime import datetime

from sqlalchemy.orm import joinedload, selectinload

from extensions import db
from utils.permission_assignments import permission_user_ids
from models import (
    InvAssetDocument,
    InvAssetDocumentEvent,
    InvAssetDocumentLine,
    InvAssetDocumentReservation,
    InvFixedAsset,
    InvFixedAssetEntry,
    InvFixedAssetCommitteeReport,
    InvFixedAssetPreviousLine,
    NotificationEmailDelivery,
    Notification,
    User,
)
from services.fixed_asset_inventory import close_inventory_cycle, open_followup_inventory_cycle
from services.notification_email import PORTAL_APPROVAL_EMAIL_MODE, enqueue_notification_email

KINDS = {"INVENTORY": "تقرير جرد", "ASSIGN": "إسناد عهدة", "TRANSFER": "نقل عهدة",
         "RETURN": "إرجاع عهدة", "DISPOSE": "إسقاط عهدة"}
STATUSES = {
    "PENDING": "بانتظار الموظف",
    "APPROVED": "وافق الموظف",
    "CHANGE_REQUESTED": "طلب الموظف مراجعة وتعديل",
    "REJECTED": "رفض الموظف",
    "REJECTED_ESCALATED": "رفض مرفوع للأمين العام",
    "ISSUED": "عهدة صادرة",
    "COMPLETED": "منفذ",
    "CANCELLED": "ملغى",
}
COMMITTEE_REPORT_STATUSES = {
    "DRAFT": "مسودة لدى اللجنة",
    "SUBMITTED": "مرفوع للأمين العام",
    "RETURNED": "معاد للجنة للتعديل",
    "READY_TO_CLOSE": "معتمد ومعاد للجنة للإغلاق",
    "APPROVED": "معتمد من الأمين العام",
    "CLOSED": "مغلق نهائياً",
}
EMPLOYEE_RESPONSE_LABELS = {
    "ACCEPT": "وافق الموظف",
    "REJECT": "رفض الموظف",
    "CHANGE": "طلب الموظف مراجعة وتعديل",
}
DOCUMENT_EVENT_LABELS = {
    "CREATED": "أُنشئت العهدة وأُرسلت للموظف",
    "EMPLOYEE_ACCEPTED": "اعتمد الموظف العهدة",
    "EMPLOYEE_CHANGE_REQUEST": "طلب الموظف تعديل العهدة",
    "EMPLOYEE_REJECTED": "رفض الموظف العهدة",
    "COMMITTEE_REVISED": "عدّلت اللجنة العهدة وأعادتها للموظف",
    "REJECTION_ESCALATED": "رفعت اللجنة الرفض للأمين العام",
    "ISSUED": "تم إسناد العهدة فعلياً",
    "COMPLETED": "اكتملت حركة العهدة",
    "CANCELLED": "أُلغي مستند العهدة",
}
STATE_FIELDS = ("custodian_user_id", "warehouse_id", "room_id", "asset_condition", "lifecycle_status", "is_active", "asset_tag", "name", "serial_number")


def asset_state(asset):
    return {key: getattr(asset, key) for key in STATE_FIELDS}


def notify_document(doc, user_id, message, *, link_url=None):
    notification = Notification(
        user_id=user_id,
        message=f"{message} — رقم {doc.id}",
        source="portal",
        link_url=link_url or f"/portal/inventory/fixed-assets/documents/{doc.id}",
        event_key=f"asset-doc-{doc.id}-{doc.status}",
        actor_id=doc.created_by_id,
        target_type="INV_ASSET_DOCUMENT",
        target_id=doc.id,
        email_delivery_mode=PORTAL_APPROVAL_EMAIL_MODE,
    )
    db.session.add(notification)
    enqueue_notification_email(notification)


def record_document_event(doc, action, actor_id=None, note=None, metadata=None):
    db.session.add(InvAssetDocumentEvent(
        document_id=doc.id,
        action=(action or "UPDATE").strip().upper()[:40],
        actor_id=actor_id,
        note=(note or "").strip() or None,
        metadata_json=metadata or None,
        created_at=datetime.utcnow(),
    ))


def document_workflow_state(doc):
    """Return the plain-language next step for a custody document."""
    report = doc.cycle.committee_report if doc.cycle else None
    report_status = report.status if report else None

    if doc.kind != "INVENTORY":
        if doc.status == "PENDING":
            return {
                "stage": "EMPLOYEE_REVIEW",
                "stage_label": "مراجعة الموظف",
                "title": "بانتظار مراجعة الموظف",
                "next_role": "الموظف",
                "next_action": "راجع بيانات الحركة ثم وافق عليها أو سجّل اعتراضاً واضحاً.",
                "badge_class": "warning",
            }
        if doc.status in {"ISSUED", "COMPLETED"}:
            return {
                "stage": "DONE",
                "stage_label": "مكتملة",
                "title": "اكتملت حركة العهدة",
                "next_role": "لا يوجد",
                "next_action": "الحركة محفوظة في سجل العهدة.",
                "badge_class": "success",
            }
        return {
            "stage": "STATUS",
            "stage_label": STATUSES.get(doc.status, doc.status),
            "title": STATUSES.get(doc.status, doc.status),
            "next_role": "المسؤول المختص",
            "next_action": "راجع تفاصيل المستند وسجل الإجراء التالي من نفس الصفحة.",
            "badge_class": "secondary",
        }

    if doc.status == "PENDING":
        revised = bool(doc.revision_number)
        return {
            "stage": "EMPLOYEE_REVIEW",
            "stage_label": "مراجعة الموظف بعد التعديل" if revised else "مراجعة الموظف",
            "title": "بانتظار موافقة الموظف على البيانات",
            "next_role": "الموظف",
            "next_action": (
                "راجع التعديل الذي أجرته اللجنة ثم وافق عليه أو اطلب تعديلاً جديداً. "
                "لا يتم إنشاء عهدة جديدة عند التعديل."
            ),
            "badge_class": "warning",
        }
    if doc.status == "CHANGE_REQUESTED":
        return {
            "stage": "COMMITTEE_EDIT",
            "stage_label": "معالجة طلب التعديل",
            "title": "بانتظار لجنة الجرد معالجة طلب الموظف",
            "next_role": "لجنة الجرد",
            "next_action": "افتح العهدة نفسها، عدّل البيانات المطلوبة، ثم أعد إرسالها للموظف.",
            "badge_class": "warning",
        }
    if doc.status == "REJECTED":
        return {
            "stage": "COMMITTEE_DECISION",
            "stage_label": "قرار لجنة الجرد",
            "title": "رفض الموظف العهدة",
            "next_role": "لجنة الجرد",
            "next_action": "عالج سبب الرفض داخل العهدة نفسها أو ارفع الرفض للأمين العام.",
            "badge_class": "danger",
        }
    if doc.status == "REJECTED_ESCALATED":
        return {
            "stage": "SECRETARY_REVIEW",
            "stage_label": "رفض مرفوع للأمين العام",
            "title": "تم تصعيد رفض الموظف",
            "next_role": "الأمين العام / لجنة الجرد",
            "next_action": "راجع سبب التصعيد ضمن تقرير الدورة وتابع القرار من نفس السجل.",
            "badge_class": "danger",
        }
    if doc.status == "APPROVED":
        if report_status == "SUBMITTED":
            return {
                "stage": "SECRETARY_REVIEW",
                "stage_label": "تقرير لدى الأمين العام",
                "title": "اعتمد الموظف العهدة وهي ضمن تقرير مرفوع للأمين العام",
                "next_role": "الأمين العام",
                "next_action": "راجع تقرير اللجنة ثم اعتمده أو أعده للجنة مع ملاحظة.",
                "badge_class": "primary",
            }
        if report_status == "RETURNED":
            return {
                "stage": "COMMITTEE_EDIT",
                "stage_label": "التقرير معاد للجنة",
                "title": "اعتمد الموظف، لكن تقرير الدورة يحتاج تعديلاً",
                "next_role": "لجنة الجرد",
                "next_action": "راجع ملاحظة الأمين العام وعدّل التقرير أو العهدة نفسها عند الحاجة.",
                "badge_class": "warning",
            }
        if report_status in {"READY_TO_CLOSE", "APPROVED"}:
            return {
                "stage": "FINAL_ASSIGNMENT",
                "stage_label": "جاهزة للإسناد النهائي",
                "title": "اعتمد الأمين العام التقرير",
                "next_role": "لجنة الجرد",
                "next_action": "أغلق الدورة نهائياً؛ عند الإغلاق يتم إسناد العهدة تلقائياً.",
                "badge_class": "info",
            }
        if report_status == "CLOSED":
            return {
                "stage": "ASSIGNED",
                "stage_label": "مُسندة نهائياً",
                "title": "تم إسناد العهدة نهائياً",
                "next_role": "لا يوجد",
                "next_action": "العهدة الحالية محفوظة، وتبقى النسخ السابقة والتعديلات في سجلها.",
                "badge_class": "success",
            }
        return {
            "stage": "COMMITTEE_REPORT",
            "stage_label": "تجميع تقرير اللجنة",
            "title": "اعتمد الموظف العهدة وهي جاهزة لتقرير اللجنة",
            "next_role": "لجنة الجرد",
            "next_action": "أدرجها في تقرير الدورة ثم ارفع التقرير للأمين العام.",
            "badge_class": "success",
        }
    if doc.status == "ISSUED":
        return {
            "stage": "ASSIGNED",
            "stage_label": "مُسندة نهائياً",
            "title": "تم إسناد العهدة فعلياً",
            "next_role": "لا يوجد",
            "next_action": "العهدة الحالية محفوظة، وتبقى النسخ السابقة والتعديلات في سجلها.",
            "badge_class": "success",
        }
    if doc.status == "COMPLETED":
        return {
            "stage": "DONE",
            "stage_label": "مكتملة",
            "title": "اكتمل سجل الجرد لهذا الأصل",
            "next_role": "لا يوجد",
            "next_action": "هذا الأصل كان للمراجعة فقط ولم يدخل في الإسناد النهائي.",
            "badge_class": "success",
        }
    if doc.status == "CANCELLED":
        return {
            "stage": "CANCELLED",
            "stage_label": "ملغاة",
            "title": "أُلغي مستند العهدة",
            "next_role": "لا يوجد",
            "next_action": "المستند محفوظ كسجل تاريخي ولا يمثل عهدة فعالة.",
            "badge_class": "secondary",
        }
    return {
        "stage": "STATUS",
        "stage_label": STATUSES.get(doc.status, doc.status),
        "title": STATUSES.get(doc.status, doc.status),
        "next_role": "المسؤول المختص",
        "next_action": "راجع تفاصيل المستند وسجل الإجراء التالي من نفس الصفحة.",
        "badge_class": "secondary",
    }


def _document_line_history(line):
    return {
        "asset_id": line.asset_id,
        "snapshot": dict(line.snapshot or {}),
        "decision": line.decision,
        "employee_note": line.employee_note,
    }


def document_revision_history(doc):
    """Return prior custody versions kept in committee revision events."""
    history = []
    for event in doc.events:
        if event.action != "COMMITTEE_REVISED":
            continue
        metadata = event.metadata_json or {}
        previous_lines = metadata.get("previous_lines") or []
        if not previous_lines:
            continue
        revision = int(metadata.get("revision") or 1)
        history.append({
            "version": max(revision - 1, 0),
            "label": f"النسخة السابقة قبل المراجعة رقم {revision}",
            "created_at": event.created_at,
            "actor": event.actor,
            "note": event.note,
            "lines": previous_lines,
        })
    return list(reversed(history))


def _transition(doc, before, after):
    # Compare-and-swap prevents double issue/review from two browser tabs.
    changed = db.session.query(InvAssetDocument).filter_by(id=doc.id, status=before).update(
        {"status": after}, synchronize_session=False)
    if changed != 1:
        raise ValueError("تغيرت حالة المستند؛ حدّث الصفحة وحاول مجدداً.")
    db.session.expire(doc, ["status"])


def pending_for_asset(asset_id):
    """Return an active custody document for an included asset, if any.

    A committee removal is deliberately represented by keeping the old line
    with ``included=False``.  Such a line is history, not an active
    reservation, so the asset may be assigned to a new employee afterwards.
    """
    rows = (InvAssetDocumentLine.query.join(InvAssetDocument)
            .filter(InvAssetDocumentLine.asset_id == asset_id,
                    InvAssetDocument.status.in_(["PENDING", "APPROVED", "CHANGE_REQUESTED"])).all())
    for line in rows:
        if (line.snapshot or {}).get("included", True) is not False:
            return line.document
    return None


def _inventory_entry_for_asset(cycle_id, asset_id):
    if not cycle_id:
        return None
    return InvFixedAssetEntry.query.filter_by(cycle_id=cycle_id, asset_id=asset_id).first()


def fixed_asset_report_details(asset, entry=None):
    """Return the descriptive fields that should travel with an asset report.

    Older custody documents do not have these keys in their JSON snapshot, so
    report/detail views also fall back to the related asset.  New documents
    store the values here to keep the report useful even after an asset is
    edited later.
    """
    scanned = bool(entry and entry.scanned_at)
    warehouse = getattr(entry, "observed_warehouse", None) if scanned else getattr(entry, "expected_warehouse", None)
    room = getattr(entry, "observed_room", None) if scanned else getattr(entry, "expected_room", None)
    warehouse = warehouse or getattr(entry, "expected_warehouse", None) or getattr(asset, "warehouse", None)
    room = room or getattr(entry, "expected_room", None) or getattr(asset, "room", None)
    return {
        "item": asset.item.label if asset and asset.item else "",
        "category": asset.category.name if asset and asset.category else "",
        "warehouse": warehouse.label if warehouse else "",
        "room": room.label if room else "",
        "description": (asset.description or "") if asset else "",
        "image_filename": (asset.image_filename or "") if asset else "",
    }


def _inventory_snapshot(asset, employee, entry=None):
    scanned = bool(entry and entry.scanned_at)
    eligible = bool(
        asset.is_active
        and asset.lifecycle_status != "DISPOSED"
        and (not entry or (scanned and entry.observed_lifecycle_status not in ("DISPOSED", "LOST")))
    )
    return {
        "tag": asset.asset_tag,
        "name": asset.name,
        "serial": asset.serial_number or "",
        "state": asset_state(asset),
        "location": (entry.observed_location_label if scanned else entry.expected_location_label)
        if entry else asset.location_label,
        "custodian": employee.full_name if employee else "",
        "condition": entry.observed_condition if scanned else (entry.expected_condition if entry else asset.asset_condition),
        "result": entry.result_status if entry else None,
        "inventory_note": entry.note if entry else None,
        "eligible": eligible,
        "target_lifecycle": entry.observed_lifecycle_status if scanned else (entry.expected_lifecycle_status if entry else asset.lifecycle_status),
        # An asset that was not physically read (or is otherwise not eligible)
        # may remain in the audit document, but it is never part of the active
        # custody.  Keeping this flag false also keeps it out of the committee
        # custody report and releases it from assignment when the document is
        # issued.
        "included": eligible,
        **fixed_asset_report_details(asset, entry),
    }


def _new_document(kind, employee_id, actor_id, assets, *, cycle=None, reason=None, entries=None):
    if kind not in KINDS or not db.session.get(User, employee_id) or not assets:
        raise ValueError("حدد موظفاً وأصولاً صحيحة.")
    for asset in assets:
        if pending_for_asset(asset.id):
            raise ValueError(f"الأصل {asset.asset_tag} مرتبط بمستند لم ينتهِ بعد.")
    doc = InvAssetDocument(kind=kind, employee_id=employee_id, created_by_id=actor_id,
                           cycle_id=cycle.id if cycle else None, reason=reason, status="PENDING")
    db.session.add(doc)
    db.session.flush()
    employee = db.session.get(User, employee_id)
    for asset in assets:
        entry = entries.get(asset.id) if entries else None
        snapshot = _inventory_snapshot(asset, employee, entry)
        if snapshot.get("included", True):
            db.session.add(InvAssetDocumentReservation(asset_id=asset.id, document_id=doc.id))
        doc.lines.append(InvAssetDocumentLine(asset_id=asset.id, snapshot=snapshot))
    db.session.flush()
    record_document_event(
        doc,
        "CREATED",
        actor_id,
        reason,
        {"revision": 0, "lines": [_document_line_history(line) for line in doc.lines]},
    )
    if kind not in {"RETURN", "DISPOSE"}:
        notify_document(doc, employee_id, "يرجى مراجعة بنود " + KINDS[kind])
    return doc


def cycle_assignment_groups(cycle):
    """Return the not-yet-assigned inventory entries grouped by employee.

    A cycle may be sent more than once after the committee adds assets.  The
    old implementation skipped an entire employee when that employee had any
    previous document, which meant newly added assets were never sent.  Work
    at asset level instead, while preserving the existing document history and
    ignoring lines explicitly removed by the committee.
    """
    documents = (
        InvAssetDocument.query
        .options(selectinload(InvAssetDocument.lines))
        .filter(
            InvAssetDocument.cycle_id == cycle.id,
            InvAssetDocument.kind == "INVENTORY",
            InvAssetDocument.status != "CANCELLED",
        )
        .all()
    )
    already_documented_asset_ids = {
        line.asset_id
        for document in documents
        for line in document.lines
        if (
            (line.snapshot or {}).get("eligible", True) is False
            or (line.snapshot or {}).get("included", True) is not False
        )
    }
    entry_asset_ids = {entry.asset_id for entry in cycle.entries}
    reserved_asset_ids = set()
    if entry_asset_ids:
        reserved_lines = (
            InvAssetDocumentLine.query
            .join(InvAssetDocument)
            .filter(
                InvAssetDocumentLine.asset_id.in_(entry_asset_ids),
                InvAssetDocument.status.in_(["PENDING", "APPROVED", "CHANGE_REQUESTED"]),
            )
            .all()
        )
        reserved_asset_ids = {
            line.asset_id
            for line in reserved_lines
            if (line.snapshot or {}).get("included", True) is not False
        }

    groups = {}
    for entry in cycle.entries:
        employee_id = (
            entry.observed_custodian_user_id
            if entry.scanned_at
            else entry.expected_custodian_user_id
        )
        if (
            employee_id
            and entry.asset_id not in already_documented_asset_ids
            and entry.asset_id not in reserved_asset_ids
        ):
            groups.setdefault(employee_id, []).append(entry)
    return groups


def send_cycle_reports(cycle, actor_id, employee_id=None):
    if cycle.status not in {"ACTIVE", "CLOSED"}:
        raise ValueError("دورة الجرد غير متاحة لإسناد العهد.")
    if cycle.finalized_at is not None:
        raise ValueError("اعتمد الأمين العام تقرير هذه الدورة؛ استخدم دورة الجرد الجديدة.")
    groups = cycle_assignment_groups(cycle)
    if employee_id is not None:
        try:
            employee_id = int(employee_id)
        except (TypeError, ValueError):
            raise ValueError("اختر موظفاً صحيحاً لإرسال العهدة.")
        if employee_id not in groups:
            raise ValueError("لا توجد أصول جديدة جاهزة للإرسال لهذا الموظف في هذه الدورة.")
        groups = {employee_id: groups[employee_id]}
    if not groups:
        raise ValueError("لا توجد تقارير جديدة للإرسال؛ راجع التقارير القائمة أو ربط البنود بالموظفين.")
    return [_new_document("INVENTORY", employee_id, actor_id, [e.asset for e in entries],
                          cycle=cycle, entries={e.asset_id: e for e in entries})
            for employee_id, entries in groups.items()]


def create_movement(asset, kind, employee_id, actor_id, reason):
    reason = (reason or "").strip()
    if kind not in {"ASSIGN", "TRANSFER", "RETURN", "DISPOSE"} or not reason:
        raise ValueError("حدد نوع الحركة وأدخل سببها أو مرجعها.")
    if not asset.is_active or asset.lifecycle_status == "DISPOSED":
        raise ValueError("لا يمكن تحريك أصل مؤرشف أو مسقط.")
    if kind == "ASSIGN" and asset.custodian_user_id:
        raise ValueError("الأصل على عهدة موظف بالفعل؛ استخدم نقل العهدة.")
    if kind in {"TRANSFER", "RETURN"} and not asset.custodian_user_id:
        raise ValueError("الأصل ليس على عهدة موظف.")
    if kind == "TRANSFER" and employee_id == asset.custodian_user_id:
        raise ValueError("اختر موظفاً مختلفاً للنقل.")
    if kind in {"RETURN", "DISPOSE"}:
        employee_id = asset.custodian_user_id or actor_id
    doc = _new_document(kind, employee_id, actor_id, [asset], reason=reason)
    if kind in {"RETURN", "DISPOSE"}:
        # These are administrative actions, not an employee signature.
        _transition(doc, "PENDING", "APPROVED")
        issue_document(doc, actor_id)
    return doc


def review_document(doc, employee_id, responses):
    if doc.employee_id != employee_id or doc.status != "PENDING":
        raise ValueError("هذا المستند غير متاح لاعتمادك.")
    rejected = False
    for line in doc.lines:
        decision, note = responses.get(line.id, (None, None))
        note = (note or "").strip()
        if decision not in {"ACCEPT", "OBJECT"}:
            raise ValueError("راجع كل بند وحدد موافق أو اعتراض.")
        if decision == "OBJECT" and not note:
            raise ValueError("أدخل ملاحظة توضح الاعتراض على البند.")
        if len(note) > 4000:
            raise ValueError("ملاحظة البند يجب ألا تتجاوز 4000 حرف.")
        line.decision, line.employee_note = decision, note or None
        rejected = rejected or decision == "OBJECT"
    _transition(doc, "PENDING", "REJECTED" if rejected else "APPROVED")
    doc.reviewed_at = datetime.utcnow()
    if rejected:
        InvAssetDocumentReservation.query.filter_by(document_id=doc.id).delete(synchronize_session=False)
    doc.employee_response = "REJECT" if rejected else "ACCEPT"
    doc.employee_response_note = next(
        (line.employee_note for line in doc.lines if line.employee_note),
        None,
    )
    doc.response_at = datetime.utcnow()
    doc.response_by_id = employee_id
    record_document_event(
        doc,
        "EMPLOYEE_REJECTED" if rejected else "EMPLOYEE_ACCEPTED",
        employee_id,
        doc.employee_response_note,
    )
    notify_document(doc, doc.created_by_id, "أعاد الموظف التقرير مع ملاحظات" if rejected else "اعتمد الموظف جميع البنود؛ المستند جاهز للإصدار")


def review_inventory_document(doc, employee_id, action, note=None):
    """Apply the fixed-inventory custody decision made by the employee.

    Inventory custody uses three intentionally separate paths.  The older
    ``review_document`` function remains available for ordinary movements and
    for backward compatibility with existing documents.
    """
    if doc.kind != "INVENTORY" or doc.employee_id != employee_id or doc.status != "PENDING":
        raise ValueError("هذه العهدة غير متاحة لاتخاذ قرار الموظف.")

    action = (action or "").strip().upper()
    note = (note or "").strip()
    if action not in {"ACCEPT", "REJECT", "CHANGE"}:
        raise ValueError("اختر الموافقة أو الرفض أو طلب المراجعة والتعديل.")
    if action in {"REJECT", "CHANGE"} and len(note) < 3:
        raise ValueError("يجب توضيح السبب أو التعديل المطلوب بشكل واضح.")
    if len(note) > 4000:
        raise ValueError("الملاحظة يجب ألا تتجاوز 4000 حرف.")

    for line in doc.lines:
        line.decision = "ACCEPT" if action == "ACCEPT" else "OBJECT"
        line.employee_note = note or None

    now = datetime.utcnow()
    doc.employee_response = action
    doc.employee_response_note = note or None
    doc.response_at = now
    doc.response_by_id = employee_id
    _transition(doc, "PENDING", {
        "ACCEPT": "APPROVED",
        "REJECT": "REJECTED",
        "CHANGE": "CHANGE_REQUESTED",
    }[action])
    doc.reviewed_at = now
    if action == "REJECT":
        InvAssetDocumentReservation.query.filter_by(document_id=doc.id).delete(synchronize_session=False)

    record_document_event(
        doc,
        {"ACCEPT": "EMPLOYEE_ACCEPTED", "REJECT": "EMPLOYEE_REJECTED", "CHANGE": "EMPLOYEE_CHANGE_REQUEST"}[action],
        employee_id,
        note,
    )
    notify_document(
        doc,
        doc.created_by_id,
        {
            "ACCEPT": "وافق الموظف على العهدة؛ أصبحت جاهزة للجنة",
            "REJECT": "رفض الموظف العهدة؛ يمكن للجنة تصعيد الرفض",
            "CHANGE": "طلب الموظف مراجعة وتعديل العهدة",
        }[action],
    )


def revise_inventory_document(doc, actor_id, line_updates, note=None):
    """Let the committee revise a requested custody and send it again."""
    if doc.kind != "INVENTORY" or doc.status not in {
        "PENDING", "CHANGE_REQUESTED", "REJECTED", "REJECTED_ESCALATED", "APPROVED"
    }:
        raise ValueError("لا يمكن تعديل هذه العهدة في حالتها الحالية.")
    if doc.cycle and doc.cycle.finalized_at is not None:
        raise ValueError("أُغلقت دورة الجرد نهائياً؛ لا يمكن تعديل العهدة.")
    note = (note or "").strip()
    if len(note) > 4000:
        raise ValueError("ملاحظة اللجنة يجب ألا تتجاوز 4000 حرف.")
    updates = line_updates or {}
    new_asset_ids = [int(value) for value in (updates.pop("__new_asset_ids", []) or []) if str(value).isdigit()]
    if not doc.lines:
        raise ValueError("لا توجد بنود لتعديلها.")

    previous_lines = [_document_line_history(line) for line in doc.lines]

    report = doc.cycle.committee_report if doc.cycle else None
    if report is not None and report.status == "READY_TO_CLOSE":
        _mark_committee_report_dirty(report, actor_id)

    changed_lines = []
    removed_lines = []
    for line in doc.lines:
        values = updates.get(line.id, {}) or {}
        snapshot = dict(line.snapshot or {})
        before_snapshot = dict(snapshot)
        for key, max_length in (
            ("tag", 255), ("name", 255), ("serial", 200), ("location", 500),
            ("condition", 40), ("target_lifecycle", 40), ("inventory_note", 4000),
        ):
            if key in values:
                value = str(values.get(key) or "").strip()
                snapshot[key] = value[:max_length] or None
        if "included" in values:
            snapshot["included"] = bool(values["included"])
        if not snapshot.get("eligible", True):
            snapshot["included"] = False
        snapshot["committee_revision_note"] = note or None
        line.snapshot = snapshot
        line.decision = "PENDING"
        line.employee_note = None
        if snapshot.get("included", True):
            if not InvAssetDocumentReservation.query.filter_by(
                asset_id=line.asset_id,
                document_id=doc.id,
            ).first():
                db.session.add(InvAssetDocumentReservation(asset_id=line.asset_id, document_id=doc.id))
        else:
            InvAssetDocumentReservation.query.filter_by(
                asset_id=line.asset_id,
                document_id=doc.id,
            ).delete(synchronize_session=False)
        if before_snapshot != snapshot:
            changed_lines.append(snapshot.get("tag") or line.asset_id)
        if before_snapshot.get("included", True) and snapshot.get("included", True) is False:
            removed_lines.append(snapshot.get("tag") or line.asset_id)

    existing_asset_ids = {line.asset_id for line in doc.lines}
    added_lines = []
    if new_asset_ids:
        employee = db.session.get(User, doc.employee_id)
        for asset_id in dict.fromkeys(new_asset_ids):
            if asset_id in existing_asset_ids:
                continue
            asset = db.session.get(InvFixedAsset, asset_id)
            if asset is None:
                raise ValueError("لا يمكن إضافة أصل غير موجود.")
            entry = _inventory_entry_for_asset(doc.cycle_id, asset.id)
            if entry is None or not entry.scanned_at:
                raise ValueError(f"الأصل {asset.asset_tag} لم تتم قراءته في دورة الجرد؛ لا يمكن إدراجه في العهدة.")
            holder_id = (
                entry.observed_custodian_user_id
                if entry and entry.scanned_at
                else (entry.expected_custodian_user_id if entry else asset.custodian_user_id)
            )
            if holder_id != doc.employee_id:
                raise ValueError(f"الأصل {asset.asset_tag} غير مربوط بالموظف المختار في هذه الدورة.")
            reserved = pending_for_asset(asset.id)
            if reserved is not None and reserved.id != doc.id:
                raise ValueError(f"الأصل {asset.asset_tag} مرتبط بعهدة أخرى لم تنتهِ بعد.")
            db.session.add(InvAssetDocumentReservation(asset_id=asset.id, document_id=doc.id))
            doc.lines.append(InvAssetDocumentLine(
                asset_id=asset.id,
                snapshot=_inventory_snapshot(asset, employee, entry),
                decision="PENDING",
            ))
            existing_asset_ids.add(asset.id)
            added_lines.append(asset.asset_tag)

    now = datetime.utcnow()
    doc.status = "PENDING"
    doc.employee_response = None
    doc.employee_response_note = None
    doc.response_at = None
    doc.response_by_id = None
    doc.reviewed_at = None
    doc.revision_number = int(doc.revision_number or 0) + 1
    doc.committee_revision_note = note or None
    doc.committee_revised_at = now
    doc.committee_revised_by_id = actor_id
    record_document_event(
        doc,
        "COMMITTEE_REVISED",
        actor_id,
        note,
        {
            "revision": doc.revision_number,
            "changed": changed_lines,
            "added": added_lines,
            "removed": removed_lines,
            "previous_lines": previous_lines,
            "current_lines": [_document_line_history(line) for line in doc.lines],
        },
    )
    notify_document(doc, doc.employee_id, "أعادت اللجنة إرسال العهدة بعد التعديل")
    if report is not None and report.status == "SUBMITTED":
        _notify_secretary_general(report)


def escalate_inventory_rejection(doc, actor_id, note=None):
    """Escalate a clear employee rejection to the Secretary General."""
    if doc.kind != "INVENTORY" or doc.status != "REJECTED":
        raise ValueError("لا يمكن تصعيد هذه العهدة إلا بعد رفض الموظف.")
    note = (note or doc.employee_response_note or "").strip()
    if len(note) < 3:
        raise ValueError("يجب إدخال سبب واضح للتصعيد.")
    if len(note) > 4000:
        raise ValueError("سبب التصعيد يجب ألا يتجاوز 4000 حرف.")
    doc.status = "REJECTED_ESCALATED"
    doc.rejection_escalated_at = datetime.utcnow()
    doc.rejection_escalated_by_id = actor_id
    doc.rejection_escalation_note = note
    record_document_event(doc, "REJECTION_ESCALATED", actor_id, note)
    notify_document(doc, doc.created_by_id, "تم تصعيد رفض الموظف إلى الأمين العام")


def get_or_create_committee_report(cycle, actor_id=None):
    report = InvFixedAssetCommitteeReport.query.filter_by(cycle_id=cycle.id).first()
    if report is None:
        report = InvFixedAssetCommitteeReport(
            cycle_id=cycle.id,
            status="DRAFT",
            created_by_id=actor_id,
            created_at=datetime.utcnow(),
            updated_at=datetime.utcnow(),
        )
        db.session.add(report)
        db.session.flush()
    return report


def _mark_committee_report_dirty(report, actor_id=None):
    """Require a fresh Secretary General decision after a pre-close edit."""
    if not report or report.status != "READY_TO_CLOSE":
        return False
    now = datetime.utcnow()
    report.status = "SUBMITTED"
    report.decided_by_id = None
    report.decided_at = None
    report.secretary_note = None
    report.updated_at = now
    if actor_id:
        report.submitted_by_id = actor_id
        report.submitted_at = now
    _notify_secretary_general(report)
    return True


def inventory_documents_for_cycle(cycle_id, employee_id=None):
    query = (
        InvAssetDocument.query
        .options(
            joinedload(InvAssetDocument.employee),
            joinedload(InvAssetDocument.cycle),
            selectinload(InvAssetDocument.lines).joinedload(InvAssetDocumentLine.asset),
        )
        .filter(
            InvAssetDocument.cycle_id == cycle_id,
            InvAssetDocument.kind == "INVENTORY",
            InvAssetDocument.status != "CANCELLED",
        )
    )
    if employee_id is not None:
        query = query.filter(InvAssetDocument.employee_id == employee_id)
    return query.order_by(InvAssetDocument.employee_id.asc(), InvAssetDocument.id.asc()).all()


def submit_committee_report(report, actor_id):
    if report.status not in {"DRAFT", "RETURNED"}:
        raise ValueError("هذا التقرير لا يمكن رفعه من حالته الحالية.")
    if not report.cycle or report.cycle.status not in {"ACTIVE", "CLOSED"}:
        raise ValueError("دورة الجرد غير متاحة لرفع التقرير.")
    if report.cycle.finalized_at is not None:
        raise ValueError("اعتمد الأمين العام تقرير هذه الدورة؛ لا يمكن رفعه مرة أخرى.")
    documents = inventory_documents_for_cycle(report.cycle_id)
    if not documents:
        raise ValueError("لا توجد عهد موظفين لإدراجها في التقرير.")
    pending = [doc for doc in documents if doc.status in {"PENDING", "CHANGE_REQUESTED"}]
    if pending:
        raise ValueError("لا يمكن رفع التقرير قبل استكمال قرارات الموظفين على جميع العهد.")
    now = datetime.utcnow()
    report.status = "SUBMITTED"
    report.submitted_by_id = actor_id
    report.submitted_at = now
    report.updated_at = now
    report.secretary_note = None
    _notify_secretary_general(report)
    return report


def _notify_secretary_general(report):
    """Notify only accounts granted the report-approval permission."""
    for user_id in permission_user_ids("INVENTORY_FIXED_ASSET_REPORT_APPROVE"):
        notification = Notification(
            user_id=user_id,
            message=f"تقرير جرد الأصول الثابتة للدورة {report.cycle.code} بانتظار مراجعة الأمين العام",
            source="portal",
            link_url=f"/portal/inventory/fixed-assets/cycles/{report.cycle_id}/committee-report",
            event_key=f"fixed-asset-report-{report.id}-submitted",
            actor_id=report.submitted_by_id,
            target_type="INV_FIXED_ASSET_COMMITTEE_REPORT",
            target_id=report.id,
            email_delivery_mode=PORTAL_APPROVAL_EMAIL_MODE,
        )
        db.session.add(notification)
        enqueue_notification_email(notification)


def clear_stale_committee_report_notifications() -> int:
    """Hide report review notices after an approver loses the permission."""
    approved_user_ids = set(permission_user_ids("INVENTORY_FIXED_ASSET_REPORT_APPROVE"))
    pending_report_ids = {
        report_id
        for (report_id,) in db.session.query(InvFixedAssetCommitteeReport.id)
        .filter(InvFixedAssetCommitteeReport.status == "SUBMITTED")
        .all()
    }
    notices = Notification.query.filter(
        Notification.target_type == "INV_FIXED_ASSET_COMMITTEE_REPORT",
        Notification.message.like("%بانتظار مراجعة الأمين العام%"),
        Notification.is_visible.is_(True),
    ).all()
    hidden = 0
    hidden_notification_ids = []
    for notification in notices:
        if (
            notification.target_id not in pending_report_ids
            or notification.user_id not in approved_user_ids
        ):
            notification.is_visible = False
            hidden += 1
            hidden_notification_ids.append(notification.id)
    if hidden_notification_ids:
        NotificationEmailDelivery.query.filter(
            NotificationEmailDelivery.notification_id.in_(hidden_notification_ids),
            NotificationEmailDelivery.status == "PENDING",
        ).update(
            {
                NotificationEmailDelivery.status: "CANCELLED",
                NotificationEmailDelivery.next_attempt_at: None,
                NotificationEmailDelivery.last_error: "Approval permission was removed.",
            },
            synchronize_session=False,
        )
    return hidden


def decide_committee_report(report, actor_id, decision, note=None):
    if report.status != "SUBMITTED":
        raise ValueError("هذا التقرير ليس بانتظار قرار الأمين العام.")
    decision = (decision or "").strip().upper()
    note = (note or "").strip()
    if decision not in {"APPROVE", "RETURN"}:
        raise ValueError("قرار التقرير غير صالح.")
    if decision == "RETURN" and len(note) < 3:
        raise ValueError("يجب توضيح سبب إعادة التقرير للجنة.")
    report.status = "READY_TO_CLOSE" if decision == "APPROVE" else "RETURNED"
    report.decided_by_id = actor_id
    report.decided_at = datetime.utcnow()
    report.secretary_note = note or None
    report.updated_at = datetime.utcnow()
    if decision == "APPROVE":
        documents = inventory_documents_for_cycle(report.cycle_id)
        pending = [doc for doc in documents if doc.status not in {"APPROVED", "ISSUED", "COMPLETED"}]
        if pending:
            raise ValueError("لا يمكن اعتماد التقرير قبل اعتماد جميع العهد من الموظفين.")
    # The Secretary General approves the consolidated committee report.  The
    # committee's final close below performs the operational issue of approved
    # custody documents in the same transaction.
    for doc in inventory_documents_for_cycle(report.cycle_id):
        notify_document(
            doc,
            doc.employee_id,
            "اعتمد الأمين العام تقرير لجنة الجرد وأعاده للجنة للإغلاق" if decision == "APPROVE" else "أعاد الأمين العام تقرير لجنة الجرد للجنة للتعديل",
            link_url=f"/portal/inventory/fixed-assets/documents/{doc.id}",
        )
    for member in report.cycle.members or []:
        notification = Notification(
            user_id=member.user_id,
            message=(
                f"اعتمد الأمين العام تقرير جرد الدورة {report.cycle.code}؛ يمكن للجنة إغلاق الدورة الآن"
                if decision == "APPROVE"
                else f"أعاد الأمين العام تقرير جرد الدورة {report.cycle.code} للجنة للتعديل"
            ),
            source="portal",
            link_url=f"/portal/inventory/fixed-assets/cycles/{report.cycle_id}/committee-report",
            event_key=f"fixed-asset-report-{report.id}-{'ready-to-close' if decision == 'APPROVE' else 'returned'}",
            actor_id=actor_id,
            target_type="INV_FIXED_ASSET_COMMITTEE_REPORT",
            target_id=report.id,
            email_delivery_mode=PORTAL_APPROVAL_EMAIL_MODE,
        )
        db.session.add(notification)
        enqueue_notification_email(notification)
    return report


def close_committee_cycle(report, actor_id):
    """Close the inventory cycle only after the Secretary General handoff."""
    if not report or report.status != "READY_TO_CLOSE":
        raise ValueError("يجب أن يعيد الأمين العام التقرير للجنة للإغلاق أولاً.")
    cycle = report.cycle
    if not cycle or cycle.status not in {"ACTIVE", "CLOSED"} or (
        cycle.status == "CLOSED" and cycle.finalized_at is not None
    ):
        raise ValueError("دورة الجرد ليست مفتوحة للإغلاق.")
    documents = inventory_documents_for_cycle(report.cycle_id)
    if not documents:
        raise ValueError("لا توجد عهد موظفين لإغلاق دورة الجرد.")
    pending = [
        doc for doc in documents
        if doc.status not in {"APPROVED", "ISSUED", "COMPLETED"}
    ]
    if pending:
        raise ValueError("لا يمكن إغلاق الدورة قبل اكتمال قرارات الموظفين على جميع العهد.")

    # The committee's final close is the operational hand-off.  Approved
    # custody documents (including documents revised after an employee's
    # change request) are issued here so the committee does not have to leave
    # the report workflow and create/issue the custody again manually.
    for doc in documents:
        if doc.status == "APPROVED":
            issue_document(doc, actor_id)

    result = (
        close_inventory_cycle(
            cycle,
            closed_by_id=actor_id,
            apply_observed_values=True,
            apply_custodian_values=False,
        )
        if cycle.status == "ACTIVE"
        else {"missing": 0, "reconciled": 0}
    )
    now = datetime.utcnow()
    report.status = "CLOSED"
    report.updated_at = now
    cycle.finalized_at = now
    cycle.finalized_by_id = actor_id
    next_cycle = open_followup_inventory_cycle(cycle, created_by_id=actor_id)
    cycle.successor_cycle_id = next_cycle.id
    cycle.successor_cycle = next_cycle
    return result, next_cycle


def save_manual_previous_lines(cycle, employee_id, raw_text, actor_id):
    """Replace one employee's manual previous-year rows from a simple pipe list.

    Format per line: asset tag | name | serial | location | condition | note
    """
    employee = db.session.get(User, employee_id)
    if employee is None:
        raise ValueError("الموظف غير موجود.")
    rows = []
    for line_number, raw_line in enumerate((raw_text or "").splitlines(), start=1):
        value = raw_line.strip()
        if not value or value.startswith("#"):
            continue
        parts = [part.strip() for part in value.split("|")]
        if len(parts) < 2:
            raise ValueError(f"السطر {line_number}: استخدم الفاصل | بين بيانات الأصل.")
        tag = parts[0][:255]
        if not tag:
            raise ValueError(f"السطر {line_number}: رقم الأصل مطلوب.")
        asset = InvFixedAsset.query.filter(InvFixedAsset.asset_tag.ilike(tag)).first()
        rows.append(InvFixedAssetPreviousLine(
            cycle_id=cycle.id,
            employee_id=employee_id,
            asset_id=asset.id if asset else None,
            asset_tag=tag,
            snapshot={
                "tag": tag,
                "name": (parts[1] if len(parts) > 1 else "")[:255] or None,
                "serial": (parts[2] if len(parts) > 2 else "")[:200] or None,
                "location": (parts[3] if len(parts) > 3 else "")[:500] or None,
                "custodian": employee.full_name,
                "condition": (parts[4] if len(parts) > 4 else "")[:40] or None,
                "note": (parts[5] if len(parts) > 5 else "")[:4000] or None,
            },
            source="MANUAL",
            created_by_id=actor_id,
            created_at=datetime.utcnow(),
            updated_at=datetime.utcnow(),
        ))
    InvFixedAssetPreviousLine.query.filter_by(cycle_id=cycle.id, employee_id=employee_id).delete(synchronize_session=False)
    db.session.add_all(rows)
    return len(rows)


def issue_document(doc, actor_id):
    if doc.status != "APPROVED":
        raise ValueError("يلزم اعتماد الموظف قبل إصدار العهدة.")
    assignable_lines = [
        line
        for line in doc.lines
        if line.snapshot.get("eligible", True) and line.snapshot.get("included", True)
    ]
    report_only = doc.kind == "INVENTORY" and not assignable_lines
    _transition(doc, "APPROVED", "COMPLETED" if doc.kind in {"RETURN", "DISPOSE"} or report_only else "ISSUED")
    for line in doc.lines:
        if doc.kind == "INVENTORY" and (
            not line.snapshot.get("eligible", True)
            or not line.snapshot.get("included", True)
        ):
            continue
        old_state = line.snapshot["state"]
        values = {"updated_by_id": actor_id, "updated_at": datetime.utcnow()}
        if doc.kind in {"INVENTORY", "ASSIGN", "TRANSFER"}:
            values.update(custodian_user_id=doc.employee_id, lifecycle_status=(line.snapshot["target_lifecycle"] or "ACTIVE") if doc.kind == "INVENTORY" else "ACTIVE")
        else:
            values.update(custodian_user_id=None, lifecycle_status="DISPOSED" if doc.kind == "DISPOSE" else "IN_STORE")
            if doc.kind == "DISPOSE":
                values["is_active"] = False
        changed = InvFixedAsset.query.filter_by(id=line.asset_id, **old_state).update(values, synchronize_session=False)
        if changed != 1:
            raise ValueError(f"تغيرت بيانات الأصل {line.snapshot['tag']} بعد إرسال التقرير. ألغ المستند وأصدر تقريراً محدثاً.")
        db.session.expire(line.asset)
        old_owner = old_state["custodian_user_id"]
        if old_owner and old_owner != doc.employee_id:
            notify_document(doc, old_owner, f"تم نقل الأصل {line.snapshot['tag']} من عهدتك",
                            link_url="/portal/inventory/fixed-assets/documents" if len(doc.lines) > 1 else None)
    doc.issued_at, doc.issued_by_id = datetime.utcnow(), actor_id
    record_document_event(doc, "ISSUED", actor_id)
    InvAssetDocumentReservation.query.filter_by(document_id=doc.id).delete(synchronize_session=False)
    notify_document(doc, doc.employee_id, "تم إصدار العهدة" if doc.status == "ISSUED" else ("تم اعتماد تقرير الجرد النهائي" if report_only else "تم تنفيذ " + KINDS[doc.kind]))


def cancel_document(doc, actor_id=None):
    if actor_id is not None and actor_id == doc.employee_id and doc.employee_response == "ACCEPT":
        raise ValueError("لا يمكن للموظف إلغاء المستند بعد الموافقة على العهدة.")
    if doc.status not in {"PENDING", "APPROVED", "CHANGE_REQUESTED", "REJECTED", "REJECTED_ESCALATED"}:
        raise ValueError("لا يمكن إلغاء حركة منفذة. استخدم حركة إرجاع أو نقل موثقة.")
    _transition(doc, doc.status, "CANCELLED")
    InvAssetDocumentReservation.query.filter_by(document_id=doc.id).delete(synchronize_session=False)
    record_document_event(doc, "CANCELLED", doc.created_by_id)
    notify_document(doc, doc.employee_id, "تم إلغاء المستند للمراجعة")

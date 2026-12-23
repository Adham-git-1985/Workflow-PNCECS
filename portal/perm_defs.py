# portal/perm_defs.py
# تعريف صلاحيات البوابة الإدارية (Portal) بصيغة واضحة ومقسّمة لتجربة مستخدم أفضل.
# الهدف: نفس منطق صلاحيات "المسار" (RolePermission/UserPermission) لكن بخصوص البوابة الإدارية.

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List


@dataclass(frozen=True)
class PermDef:
    key: str
    label: str
    desc: str = ""
    module: str = ""  # used by UI helpers (select-all etc.)
    user_only: bool = False


# Canonical (CRUD-like) keys for better UX.
# Notes:
# - *_MANAGE implies CRUD (handled by User.has_perm()).
# - *_EXPORT is separate because export is sensitive in many orgs.
PERMS: Dict[str, List[PermDef]] = {
    "المحادثات الفورية": [
        PermDef("CHAT_ACCESS", "فتح المحادثات الفورية", "صلاحية فردية تجريبية لفتح المحادثات الفورية مع المستخدمين المخوّلين فقط.", module="CHAT", user_only=True),
    ],
    "الوصول والتنقل": [
        PermDef("PORTAL_READ", "الدخول للبوابة", "السماح بالدخول للبوابة الإدارية (Portal).", module="PORTAL"),
        PermDef("PORTAL_ADMIN_READ", "الدخول لقسم إدارة البوابة", "إظهار/الدخول إلى قسم إدارة البوابة.", module="PORTAL_ADMIN"),
    ],
    "إدارة الصلاحيات": [
        PermDef("PORTAL_ADMIN_PERMISSIONS_MANAGE", "إدارة صلاحيات البوابة", "تعديل صلاحيات الأدوار الخاصة بالبوابة (RolePermission).", module="PORTAL_ADMIN_PERMISSIONS"),
    ],
    "مسار العمل ولوحات المتابعة": [
        PermDef("WORKFLOW_DASHBOARD_READ", "عرض لوحة عمل مسار", "الوصول إلى لوحة عمل مسار لمتابعة المهام والطلبات والمسارات.", module="WORKFLOW"),
        PermDef("WORKFLOW_REPORTS_READ", "تقارير مسار", "عرض تقرير تكليفات الموظفين بالمسارات وحالاتها وأوقات فتحها.", module="WORKFLOW_REPORTS"),
        PermDef(
            "WORKFLOW_REPORTS_EMAIL_MANAGE",
            "إدارة إرسال تقارير مسار",
            "إدارة جدولة ومستلمي وإرسال تقارير مسار وعرض سجل الإرسال.",
            module="WORKFLOW_REPORTS",
        ),
        PermDef(
            "WORKFLOW_REOPEN_TO_STEP",
            "إعادة فتح المسار",
            "السماح بإعادة فتح مسار الطلب وإرجاعه إلى خطوة حالية أو سابقة لاستكمال المعالجة.",
            module="WORKFLOW",
        ),
        PermDef(
            "WORKFLOW_SECRETARY_ENDORSEMENTS",
            "تأشيرات الأمين العام السريعة",
            "إظهار واستخدام التأشيرات الجاهزة في مسار، مثل: «لاتخاذ اللازم»، من دون كتابة تعليق يدوي. إنشاء التأشيرات وإدارتها محصوران بالمدير والسوبر أدمن.",
            module="WORKFLOW",
        ),
        PermDef(
            "WORKFLOW_EMPLOYEE_ENDORSEMENTS",
            "تأشيرات الموظفين",
            "تُمنح لموظف محدد ليستخدم قائمة تأشيرات الموظفين المستقلة ويضيفها كتَعليق في مسار. يدير المدير والسوبر أدمن هذه القائمة من أي مسار، وتظهر لجميع الموظفين المخوّلين فقط؛ ولا تشمل تأشيرات الأمين العام.",
            module="WORKFLOW",
            user_only=True,
        ),
        PermDef("WORKFLOW_NOTIFICATIONS_DASHBOARD_READ", "عرض لوحة إشعارات مسار", "عرض إحصاءات وإجماليات إشعارات نظام مسار.", module="WORKFLOW_NOTIFICATIONS"),
        PermDef(
            "NOTIFICATIONS_GLOBAL_OBSERVER",
            "مراقب عام للإشعارات",
            "يتلقى نسخة من كل إشعار داخل مركز إشعارات مسار أو البوابة بحسب مصدره، دون منحه صلاحية فتح السجل المرتبط تلقائيًا.",
            module="WORKFLOW_NOTIFICATIONS",
        ),
        PermDef(
            "WORKFLOW_TEMPORARY_DELETE",
            "حذف المسارات والطلبات لمدة ساعة",
            "يسمح لمنشئ المسار أو الطلب بحذفه خلال أول ساعة فقط. يمنح لمستخدم محدد ولا ينتقل عبر الدور أو التفويض.",
            module="WORKFLOW",
            user_only=True,
        ),
        PermDef(
            "WORKFLOW_PERMANENT_DELETE",
            "حذف المسارات بشكل دائم",
            "يسمح للمستخدم المحدد بحذف المسار أو الطلب نهائيًا. تُمنح هذه الصلاحية لمستخدم بعينه ولا تنتقل عبر الدور.",
            module="WORKFLOW",
            user_only=True,
        ),
    ],
    "التعميمات": [
        PermDef("PORTAL_CIRCULARS_MANAGE", "إدارة التعميمات", "إصدار تعميمات وإرسال تنبيهات مستعجلة للمستخدمين.", module="PORTAL_CIRCULARS"),
    ],
    "الاجتماعات والمتابعة": [
        PermDef("PORTAL_MEETINGS_MANAGE", "إدارة الاجتماعات", "ترتيب الاجتماعات، الأجندة، التذكيرات، المحاضر، ومهام ما بعد الاجتماع.", module="PORTAL_MEETINGS"),
        PermDef(
            "PORTAL_MEETING_EDIT",
            "تعديل الاجتماع",
            "صلاحية مستخدم محدد لتعديل الاجتماعات التي يصل إليها، بما في ذلك الاجتماعات المنتهية ومحاضرها.",
            module="PORTAL_MEETINGS",
            user_only=True,
        ),
    ],
    "تقارير الإنجاز": [
        PermDef("FOLLOWUPS_READ", "عرض تقارير الإنجاز", "عرض تقارير الإنجاز الخاصة بالمستخدم، والتقارير المعتمدة للأمين العام حسب الدور.", module="FOLLOWUPS"),
        PermDef("FOLLOWUPS_CREATE", "إنشاء تقارير الإنجاز", "إنشاء وتحرير وإرسال تقرير الإنجاز، واستخدام اقتراحات الصياغة وملف Word.", module="FOLLOWUPS"),
        PermDef("FOLLOWUPS_REVIEW", "مراجعة تقارير الموظفين", "مراجعة تقارير الموظفين التابعين مباشرة، وإعادتها للتعديل أو اعتمادها إلكترونياً.", module="FOLLOWUPS"),
        PermDef("FOLLOWUPS_MANAGE", "إدارة تقارير الإنجاز", "عرض وإدارة جميع تقارير الإنجاز عند الحاجة الإدارية.", module="FOLLOWUPS"),
    ],
    "المراسلات (الوارد/الصادر)": [
        PermDef("CORR_READ", "عرض المراسلات", "عرض صفحات الوارد/الصادر وقوائمها.", module="CORR"),
        PermDef("CORR_CREATE", "تسجيل مراسلة", "إنشاء وارد/صادر جديد.", module="CORR"),
        PermDef("CORR_UPDATE", "تعديل مراسلة", "تعديل بيانات وارد/صادر.", module="CORR"),
        PermDef("CORR_DELETE", "حذف/أرشفة مراسلة", "حذف/أرشفة مراسلات حسب السياسة.", module="CORR"),
        PermDef("CORR_EXPORT", "تصدير المراسلات", "تصدير PDF/Excel لقوائم المراسلات.", module="CORR"),
        PermDef("CORR_CONFIDENTIAL_READ", "عرض جميع المراسلات السرية", "عرض المراسلات السرية دون الحاجة إلى تفويض فردي من منشئها.", module="CORR_CONFIDENTIAL"),
        PermDef("CORR_CONFIDENTIAL_MANAGE", "إدارة سرية المراسلات", "تغيير درجة السرية وإدارة الأشخاص المخولين للمعاملات السرية.", module="CORR_CONFIDENTIAL"),
        PermDef("CORR_LOOKUPS_MANAGE", "إعدادات المراسلات", "إدارة التصنيفات والجهات (مرسل/مستلم) من لوحة الإدارة.", module="CORR_LOOKUPS"),
    ],
    "الموارد البشرية": [
        PermDef("HR_READ", "عرض الموارد البشرية", "الدخول لصفحات HR الأساسية.", module="HR"),

        PermDef("HR_REQUESTS_READ", "عرض طلباتي", "عرض طلبات الإجازات/المغادرات الخاصة بالموظف.", module="HR_REQUESTS"),
        PermDef("HR_REQUESTS_CREATE", "تقديم طلبات", "تقديم طلب إجازة/مغادرة من صفحة الموظف.", module="HR_REQUESTS"),
        PermDef(
            "HR_APPROVALS_VIEW",
            "عرض صفحة الموافقات",
            "فتح صندوق موحّد لمراجعة طلبات الإجازات والمغادرات وتغييرات جدول الدوام وتعديلات الدوام اليومية.",
            module="HR_REQUESTS",
        ),
        PermDef("HR_REQUESTS_APPROVE", "اعتماد الطلبات", "اعتماد/رفض طلبات الموظفين (مدير مباشر/HR).", module="HR_REQUESTS"),
        PermDef("HR_REQUESTS_VIEW_ALL", "عرض جميع الطلبات", "عرض كل طلبات الموظفين (HR Admin).", module="HR_REQUESTS"),
        PermDef(
            "HR_LEAVE_ADMIN_ENTRY",
            "إدخال إجازة نيابة عن موظف",
            "فتح شاشة إدخال إجازة/مرضية/طارئة لموظف وإرسالها إلى مسار الاعتماد.",
            module="HR_REQUESTS",
        ),
        PermDef(
            "HR_NOTIFICATIONS_EXEMPT",
            "استثناء من إشعارات الموارد البشرية",
            "يُمنح لمستخدم محدد فقط لاستبعاده من التلقي العام لإشعارات الموارد البشرية، مع بقاء إشعارات طلبه أو مهمته أو صلاحياته الأخرى المباشرة.",
            module="HR_NOTIFICATIONS",
            user_only=True,
        ),
        PermDef(
            "HR_LEAVE_APPROVED_DELETE",
            "حذف الإجازة المعتمدة نهائياً",
            "حذف طلب الإجازة بعد اعتماده نهائياً، بما يشمل المرفقات وسجل مسار الاعتماد المرتبط به.",
            module="HR_REQUESTS",
        ),
        PermDef("HR_ABSENCE_BOARD_VIEW", "عرض الموظفين المجازين والمغادرين", "عرض صفحات الاطلاع للإجازات والمغادرات المعتمدة دون منح صلاحية اعتماد.", module="HR_REQUESTS"),
        PermDef("HR_SS_READ", "الطلبات الداخلية (Self-Service)", "الدخول لوحدة الطلبات الداخلية (شهادة/تحديث بيانات/رفع مستندات).", module="HR_SS"),
        PermDef("HR_SS_CREATE", "تقديم طلبات داخلية", "إنشاء وتقديم طلبات داخلية للموظف.", module="HR_SS"),
        PermDef("HR_SS_APPROVE", "اعتماد الطلبات الداخلية", "اعتماد/رفض/إرجاع الطلبات الداخلية حسب الخطوات.", module="HR_SS"),
        PermDef("HR_SS_WORKFLOWS_MANAGE", "إعداد سير الطلبات الداخلية", "إدارة تعريف الخطوات والاعتمادات داخل HR.", module="HR_SS_ADMIN"),
        PermDef("HR_DISCIPLINE_READ", "عرض الانضباط والشؤون القانونية", "عرض قضايا الانضباط/التحقيقات.", module="HR_DISCIPLINE"),
        PermDef("HR_DISCIPLINE_MANAGE", "إدارة الانضباط والشؤون القانونية", "إنشاء/تحديث القضايا والإجراءات والمرفقات.", module="HR_DISCIPLINE"),
        PermDef("HR_DOCS_READ", "عرض وثائق HR", "عرض السياسات والنماذج المعتمدة.", module="HR_DOCS"),
        PermDef("HR_DOCS_MANAGE", "إدارة وثائق HR", "رفع نسخ جديدة وإدارة الإصدار المعتمد.", module="HR_DOCS"),
        PermDef("HR_PAYSLIP_VIEW", "عرض قسيمة الراتب", "إتاحة تحميل/عرض قسيمة الراتب (PDF)", module="HR_PAYSLIP"),
        PermDef("HR_PERFORMANCE_READ", "عرض الأداء والتقييم", "الدخول لوحدة الأداء والتقييم (360).", module="HR_PERF"),
        PermDef("HR_PERFORMANCE_SUBMIT", "تقديم تقييمات 360", "تعبئة تقييمات (ذاتي/زملاء/مدير) حسب التكليف.", module="HR_PERF"),
        PermDef("HR_PERFORMANCE_MANAGE", "إدارة الأداء والتقييم", "إنشاء نماذج التقييم ودورات الأداء وتوليد التكليفات.", module="HR_PERF_ADMIN"),
        PermDef("HR_PERFORMANCE_EXPORT", "تصدير تقييمات الأداء", "تصدير ملخصات ونتائج الأداء PDF/Excel.", module="HR_PERF"),
        PermDef("HR_EVALUATIONS_MANAGE", "إدارة تقييم الموظفين", "الدخول إلى صفحة تقييم الموظفين وتشغيل/استيراد/تصدير التقييمات النظامية.", module="HR_EVALUATIONS"),
        PermDef(
            "HR_SYSTEM_EVALUATION_VIEW",
            "عرض التقييم النظامي",
            "عرض التقييم النظامي الشهري/السنوي للموظف (من 5.0). يظهر للموظف ضمن صفحة \"تقييمي النظامي\".",
            module="HR_SYS_EVAL",
        ),
        PermDef(
            "HR_ACHIEVEMENTS_REVIEW",
            "اعتماد إنجازات الموظفين",
            "مراجعة إنجازات الموظفين المباشرين واعتمادها أو رفضها مع تحديد مستوى الإنجاز ونقاطه.",
            module="HR_ACHIEVEMENTS",
        ),
        PermDef("HR_ATTENDANCE_READ", "عرض الدوام", "عرض دفعات/أحداث الدوام وتقاريرها.", module="HR_ATTENDANCE"),
        PermDef(
            "HR_ATTENDANCE_DELAY_JUSTIFICATION_DELETE",
            "حذف تبريرات التأخير",
            "حذف معاملة تبرير التأخير ومرفقاتها المرتبطة.",
            module="HR_ATTENDANCE",
        ),
        PermDef(
            "HR_ATTENDANCE_DELAY_ADMIN_ACTION",
            "اتخاذ إجراء إشعارات تأخير الدوام",
            "صلاحية فردية لمشاهدة إشعارات تأخير الدوام المحالة واتخاذ الإجراء الإداري عليها، بما في ذلك التوجيهات الصادرة سابقًا.",
            module="HR_ATTENDANCE",
            user_only=True,
        ),
        PermDef("HR_ATTENDANCE_CREATE", "استيراد الدوام", "استيراد بيانات ساعة الدوام (يدوي/تلقائي لاحقًا).", module="HR_ATTENDANCE"),
        PermDef("HR_ATTENDANCE_EDIT", "تعديل الدوام", "تقديم تعديل يدوي للحضور أو الانصراف. لا يصبح نافذاً قبل اعتماده.", module="HR_ATTENDANCE"),
        PermDef(
            "HR_ATTENDANCE_SCHEDULE_CHANGE",
            "طلب تغيير جدول الدوام",
            "السماح للموظف بتعديل نمط جدول دوامه وإرسال طلب التغيير للاعتماد.",
            module="HR_ATTENDANCE",
            user_only=True,
        ),
        PermDef("HR_ATTENDANCE_EDIT_APPROVE", "اعتماد تعديل الدوام", "اعتماد أو رفض تعديلات الدوام اليدوية المقدمة؛ التعديل المعتمد فقط يؤثر في الملخص اليومي.", module="HR_ATTENDANCE"),
        PermDef("HR_ATTENDANCE_EXPORT", "تصدير الدوام", "تصدير الدوام PDF/Excel.", module="HR_ATTENDANCE"),
        PermDef("HR_ATTENDANCE_DEDUCTIONS_MANAGE", "إدارة خصم المغادرات من الإجازات", "إنشاء ومعاينة واعتماد وتصحيح خصومات الإجازات الشهرية.", module="HR_ATTENDANCE_DEDUCTIONS"),
        PermDef(
            "HR_ATTENDANCE_REPORTS_MANAGE",
            "إدارة رسائل تقارير الدوام",
            "تحديد مستلمي وجدولة رسائل تقارير الدوام اليومية عبر البريد الإلكتروني.",
            module="HR_ATTENDANCE_EMAIL",
        ),
        PermDef("HR_REPORTS_VIEW", "عرض تقارير الموارد البشرية", "عرض تقارير الموارد البشرية (الإجازات/الدوام).", module="HR_REPORTS"),
        PermDef(
            "HR_ADMIN_REPORT_SHORTCUTS_READ",
            "التقارير المفضلة للشؤون الإدارية",
            "إظهار أيقونة في لوحة إدارة البوابة لفتح التقارير المفضلة للشؤون الإدارية.",
            module="HR_REPORTS",
        ),
        PermDef("HR_REPORTS_EXPORT", "تصدير تقارير الموارد البشرية", "تصدير تقارير الموارد البشرية PDF/Excel.", module="HR_REPORTS"),
        PermDef("HR_LEAVE_BALANCES_MANAGE", "إدارة أرصدة الإجازات", "تعبئة وتعديل الرصيد الافتتاحي السنوي للموظفين وإضافة تصحيحات موثقة بعد الاعتماد.", module="HR_LEAVE_BALANCES"),
        PermDef("HR_MASTERDATA_MANAGE", "إعدادات HR", "إدارة أنواع المغادرات/الإجازات/الجداول... من لوحة الإدارة.", module="HR_MASTERDATA"),
        PermDef("HR_EMPLOYEE_READ", "عرض ملفات الموظفين", "عرض ملف الموظف وبياناته الأساسية.", module="HR_EMPLOYEE"),
        PermDef("HR_EMPLOYEE_MANAGE", "تعديل ملفات الموظفين", "تعديل بيانات ملف الموظف وربط كود الساعة.", module="HR_EMPLOYEE"),
        PermDef("HR_EMPLOYEE_ATTACHMENTS_MANAGE", "مرفقات الموظفين", "رفع/حذف مرفقات ملف الموظف (هوية/عقد/شهادات...).", module="HR_EMPLOYEE_ATTACH"),
        PermDef("HR_ORGSTRUCTURE_READ", "عرض الهيكل التنظيمي", "عرض الهيكل التنظيمي والمدير المباشر/البديل.", module="HR_ORG"),
        PermDef("HR_ORGSTRUCTURE_MANAGE", "إدارة الهيكل التنظيمي", "تعديل المدير المباشر/البديل وإدارة الفرق (Teams).", module="HR_ORG"),
        PermDef("HR_ORG_DYNAMIC_GUIDE_VIEW", "دليل الهيكلية الموحدة", "إظهار دليل شرح الهيكلية الموحدة (Dynamic) وخياراتها وربطها بالمسارات والموافقات.", module="HR_ORG"),
        PermDef("HR_EMPLOYEE_FILES_MANAGE", "ملفات الموظفين (قديم)", "مفتاح قديم للتوافق الخلفي.", module="HR_EMPLOYEE_FILES"),
    ],
    "المستودع": [
        PermDef("STORE_READ", "عرض المستودع", "عرض ملفات المستودع.", module="STORE"),
        PermDef("STORE_MANAGE", "إدارة المستودع", "رفع/حذف/تنظيم ملفات المستودع.", module="STORE"),
        PermDef("INVENTORY_REQUEST_APPROVE", "مدير المستودع – اعتماد طلبات المواد", "اعتماد طلبات مواد الموظفين في مرحلة المستودع. صلاحية فردية لحساب واحد؛ نقلها إلى حساب يسحبها من الحساب السابق.", module="INVENTORY_REQUESTS", user_only=True),
        PermDef("INVENTORY_TECH_WAREHOUSE_APPROVE", "مدير المستودع التكنولوجي", "مراجعة وتجهيز طلبات الحاسوب والبرامج والأجهزة الإلكترونية قبل إحالتها للاعتمادات التالية.", module="INVENTORY_REQUESTS"),
        PermDef("INVENTORY_ADMIN_MAINTENANCE_APPROVE", "مسؤول المستودع الإداري للصيانة والأثاث", "مراجعة وتجهيز طلبات الأثاث والصيانة قبل إحالتها للاعتماد النهائي.", module="INVENTORY_REQUESTS"),
        PermDef("INVENTORY_TECH_DIRECTOR_APPROVE", "مدير عام الإدارة العامة للتكنولوجيا والمطبوعات", "اعتماد طلبات التكنولوجيا والإلكترونيات بعد مراجعة المستودع التكنولوجي.", module="INVENTORY_REQUESTS"),
        PermDef("INVENTORY_ADMIN_FINANCE_DIRECTOR_APPROVE", "مدير عام الشؤون الإدارية والمالية", "الاعتماد النهائي أو إحالة طلبات الأثاث والصيانة والتكنولوجيا إلى الأمين العام.", module="INVENTORY_REQUESTS"),
        PermDef("INVENTORY_SECRETARY_GENERAL_APPROVE", "الأمين العام – اعتماد طلبات المواد", "اعتماد أو رفض طلبات المواد المُحالة إليه من مدير عام الشؤون الإدارية والمالية.", module="INVENTORY_REQUESTS"),
        PermDef("INVENTORY_FIXED_ASSET_REPORT_APPROVE", "الأمين العام – اعتماد تقرير الجرد الثابت", "مراجعة واعتماد تقرير لجنة الجرد الثابت أو إعادته للجنة للتعديل.", module="INVENTORY_FIXED_ASSET"),
        PermDef("INVENTORY_FIXED_ASSET_DELETE", "حذف الأصول الثابتة", "الحذف النهائي للأصل الثابت. لا يمكن حذف أصل مرتبط بسجل جرد أو عهدة أو تاريخ تشغيلي.", module="INVENTORY_FIXED_ASSET"),
        PermDef("STORE_EXPORT", "تصدير المستودع", "تصدير/تحميل جماعي حسب السياسة.", module="STORE"),
    ],
    "الحركة والنقل": [
        PermDef("TRANSPORT_READ", "عرض وحدة الحركة", "الدخول لوحدة الحركة والنقل.", module="TRANSPORT"),
        PermDef("TRANSPORT_CREATE", "إنشاء سجلات الحركة", "إنشاء أذون حركة/رحلات/مهام.", module="TRANSPORT"),
        PermDef("TRANSPORT_UPDATE", "تعديل سجلات الحركة", "تعديل بيانات السيارات/السائقين/الأذون/الرحلات.", module="TRANSPORT"),
        PermDef("TRANSPORT_DELETE", "حذف سجلات الحركة", "حذف سجلات وحدة الحركة حسب السياسة.", module="TRANSPORT"),
        PermDef("TRANSPORT_APPROVE", "اعتماد أذون الحركة", "اعتماد/رفض أذون الحركة.", module="TRANSPORT_APPROVE"),
        PermDef("TRANSPORT_REQUEST", "طلب حركة", "إنشاء طلب حركة شخصي من منطقة إلى منطقة.", module="TRANSPORT_REQUEST"),
        PermDef("TRANSPORT_MANAGER_APPROVE", "مسؤول الحركة والنقل", "اعتماد طلبات الحركة نهائيًا وتعيين السيارة والسائق.", module="TRANSPORT_APPROVE"),
        PermDef("TRANSPORT_DIRECTOR_APPROVE", "مدير النقل البديل", "اعتماد طلبات الحركة وتعيين السيارة والسائق.", module="TRANSPORT_APPROVE"),
        PermDef("TRANSPORT_ADMIN_APPROVE", "مدير الشؤون الإدارية", "الاطلاع على طلبات الحركة المعتمدة بعد اعتماد مسؤول الحركة والنقل.", module="TRANSPORT_APPROVE"),
        PermDef("TRANSPORT_TRACKING_READ", "عرض التتبع", "عرض مسارات/نقاط التتبع (عند تفعيلها).", module="TRANSPORT_TRACK"),
        PermDef("TRANSPORT_TRACKING_MANAGE", "إعدادات التتبع", "إعداد التكامل مع أجهزة تتبع المركبات (الخيار C).", module="TRANSPORT_TRACK"),
    ],

    "التقارير والتدقيق": [
        PermDef("PORTAL_REPORTS_READ", "عرض التقارير", "عرض لوحات وتقارير البوابة.", module="PORTAL_REPORTS"),
        PermDef("PORTAL_REPORTS_EXPORT", "تصدير التقارير", "تصدير تقارير البوابة PDF/Excel.", module="PORTAL_REPORTS"),
        PermDef("PORTAL_AUDIT_READ", "عرض التدقيق", "عرض سجلات التدقيق الخاصة بالبوابة.", module="PORTAL_AUDIT"),
        PermDef("AUDIT_DASHBOARD_READ", "عرض لوحة سجل التدقيق", "عرض لوحة سجل التدقيق في نظام مسار.", module="AUDIT"),
        PermDef("AUDIT_TIMELINE_READ", "عرض الخط الزمني", "عرض الخط الزمني وسجل النشاط التفصيلي في نظام مسار.", module="AUDIT"),
    ],
    "الإعدادات والتكامل": [
        PermDef("PORTAL_SETTINGS_MANAGE", "إعدادات البوابة", "إدارة إعدادات البوابة.", module="PORTAL_SETTINGS"),
        PermDef("PORTAL_INTEGRATIONS_MANAGE", "تكاملات البوابة", "إعداد مزامنات/تكاملات (مثل ملف ساعة الدوام على السيرفر).", module="PORTAL_INTEGRATIONS"),
    ],
}

ALL_KEYS = [p.key for group in PERMS.values() for p in group]

# Legacy aliases used previously in project (kept for backward compatibility in User.has_perm)
ALIASES = {
    "PORTAL_VIEW": "PORTAL_READ",
    "CORR_VIEW": "CORR_READ",
    "CORR_IN_CREATE": "CORR_CREATE",
    "CORR_OUT_CREATE": "CORR_CREATE",
    "HR_ATTENDANCE_IMPORT": "HR_ATTENDANCE_CREATE",
    "HR_EMPLOYEE_FILES_MANAGE": "HR_EMPLOYEE_MANAGE",
}

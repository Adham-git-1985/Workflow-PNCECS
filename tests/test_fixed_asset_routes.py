import io
import tempfile
import unittest
from pathlib import Path

from flask import Flask, g
from flask_login import LoginManager
from jinja2 import ChoiceLoader, DictLoader
from openpyxl import Workbook
from PIL import Image

from extensions import db
from models import (
    InvFixedAsset,
    InvFixedAssetCycle,
    InvFixedAssetEntry,
    InvInboundVoucher,
    InvInboundVoucherLine,
    InvItem,
    InvItemAttribute,
    InvItemCategory,
    InvRoom,
    InvWarehouse,
    User,
    UserPermission,
)
from portal import portal_bp


class FixedAssetRouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp_dir = tempfile.TemporaryDirectory()
        project_root = Path(__file__).resolve().parents[1]
        cls.app = Flask(
            __name__,
            instance_path=cls.temp_dir.name,
            template_folder=str(project_root / "templates"),
            static_folder=str(project_root / "static"),
        )
        cls.app.config.update(
            TESTING=True,
            WTF_CSRF_ENABLED=False,
            SECRET_KEY="fixed-asset-routes-test",
            SQLALCHEMY_DATABASE_URI="sqlite:///:memory:",
            SQLALCHEMY_TRACK_MODIFICATIONS=False,
        )
        db.init_app(cls.app)
        login_manager = LoginManager()
        login_manager.init_app(cls.app)

        @login_manager.user_loader
        def load_user(user_id):
            return db.session.get(User, int(user_id))

        cls.app.register_blueprint(portal_bp)
        cls.app.jinja_loader = ChoiceLoader([
            DictLoader({
                "portal/inventory/base.html": (
                    "{% block inv_content %}{% endblock %}"
                    "{% block scripts %}{% endblock %}"
                ),
            }),
            cls.app.jinja_loader,
        ])
        cls.app.jinja_env.globals["csrf_token"] = lambda: "test-token"
        cls.context = cls.app.app_context()
        cls.context.push()
        db.create_all()

    @classmethod
    def tearDownClass(cls):
        db.session.remove()
        cls.context.pop()
        cls.temp_dir.cleanup()

    def setUp(self):
        db.session.remove()
        db.drop_all()
        db.create_all()
        self.admin = User(
            email="fixed-assets-admin@example.test",
            name="مسؤول الأصول",
            password_hash="not-used",
            role="SUPER_ADMIN",
        )
        self.warehouse = InvWarehouse(name="المستودع الرئيسي", code="MAIN")
        db.session.add_all([self.admin, self.warehouse])
        db.session.commit()
        self.client = self.app.test_client()
        with self.client.session_transaction() as session:
            session["_user_id"] = str(self.admin.id)
            session["_fresh"] = True
        g.__dict__.pop("_login_user", None)

    def _create_asset(self, tag="FA-ROUTE-001"):
        asset = InvFixedAsset(
            asset_tag=tag,
            name="كرسي مكتب",
            warehouse_id=self.warehouse.id,
            asset_condition="GOOD",
            lifecycle_status="ACTIVE",
            is_active=True,
            created_by_id=self.admin.id,
        )
        db.session.add(asset)
        db.session.commit()
        return asset

    def _login_as(self, user):
        with self.client.session_transaction() as session:
            session["_user_id"] = str(user.id)
            session["_fresh"] = True
        # The test class keeps one app context for the whole suite, so clear
        # Flask-Login's cached user before switching identities.
        g.__dict__.pop("_login_user", None)

    def test_fixed_asset_delete_permission_is_listed_and_enforced(self):
        from portal.perm_defs import ALL_KEYS, PERMS
        from admin.masterdata import PERM_EXTRA_KEYS

        permission_key = "INVENTORY_FIXED_ASSET_DELETE"
        self.assertIn(permission_key, ALL_KEYS)
        self.assertIn(permission_key, dict(PERM_EXTRA_KEYS))
        definitions = [permission for group in PERMS.values() for permission in group]
        definition = next(permission for permission in definitions if permission.key == permission_key)
        self.assertEqual(definition.label, "حذف الأصول الثابتة")

        asset = self._create_asset("FA-DELETE-001")
        viewer = User(
            email="fixed-assets-viewer@example.test",
            name="عارض الأصول",
            password_hash="not-used",
            role="USER",
        )
        db.session.add(viewer)
        db.session.flush()
        db.session.add(UserPermission(user_id=viewer.id, key="STORE_READ", is_allowed=True))
        db.session.commit()
        self._login_as(viewer)

        denied = self.client.post(f"/portal/inventory/fixed-assets/assets/{asset.id}/delete")
        self.assertEqual(denied.status_code, 403)
        self.assertIsNotNone(InvFixedAsset.query.get(asset.id))

        db.session.add(UserPermission(user_id=viewer.id, key=permission_key, is_allowed=True))
        db.session.commit()
        allowed = self.client.post(f"/portal/inventory/fixed-assets/assets/{asset.id}/delete")
        self.assertEqual(allowed.status_code, 302)
        self.assertIsNone(InvFixedAsset.query.get(asset.id))

    def test_asset_crud_qr_labels_and_export(self):
        response = self.client.post(
            "/portal/inventory/fixed-assets/assets/new",
            data={
                "asset_tag": "FA-WEB-001",
                "name": "طاولة اجتماعات",
                "warehouse_id": str(self.warehouse.id),
                "asset_condition": "GOOD",
                "lifecycle_status": "ACTIVE",
                "is_active": "1",
            },
        )
        self.assertEqual(response.status_code, 302)
        asset = InvFixedAsset.query.filter_by(asset_tag="FA-WEB-001").one()

        self.assertEqual(self.client.get("/portal/inventory/fixed-assets").status_code, 200)
        self.assertEqual(self.client.get("/portal/inventory/fixed-assets/assets").status_code, 200)
        self.assertEqual(
            self.client.get(f"/portal/inventory/fixed-assets/assets/{asset.id}").status_code,
            200,
        )
        qr_response = self.client.get(
            f"/portal/inventory/fixed-assets/assets/{asset.id}/qr.png"
        )
        self.assertEqual(qr_response.status_code, 200)
        self.assertEqual(qr_response.mimetype, "image/png")
        self.assertEqual(
            self.client.get(f"/portal/inventory/fixed-assets/labels?ids={asset.id}").status_code,
            200,
        )
        export_response = self.client.get(
            "/portal/inventory/fixed-assets/assets/export.xlsx?active=all"
        )
        self.assertEqual(export_response.status_code, 200)
        self.assertIn("spreadsheetml", export_response.mimetype)

    def test_fixed_asset_list_can_filter_by_custodian(self):
        first_employee = User(
            email="fixed-assets-employee-one@example.test",
            name="موظف الأصول الأول",
            password_hash="not-used",
            role="USER",
        )
        second_employee = User(
            email="fixed-assets-employee-two@example.test",
            name="موظف الأصول الثاني",
            password_hash="not-used",
            role="USER",
        )
        db.session.add_all([first_employee, second_employee])
        db.session.flush()
        first_asset = self._create_asset("FA-FILTER-001")
        second_asset = self._create_asset("FA-FILTER-002")
        first_asset.custodian_user_id = first_employee.id
        second_asset.custodian_user_id = second_employee.id
        db.session.commit()

        response = self.client.get(
            f"/portal/inventory/fixed-assets/assets?custodian_user_id={first_employee.id}"
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"FA-FILTER-001", response.data)
        self.assertNotIn(b"FA-FILTER-002", response.data)
        self.assertIn(b'name="custodian_user_id"', response.data)
        self.assertIn("موظف الأصول الأول".encode("utf-8"), response.data)

    def test_unified_inventory_search_shows_consumable_balance_and_fixed_location(self):
        category = InvItemCategory(name="Office equipment")
        item = InvItem(
            name="Printer paper",
            code="CONS-001",
            unit="ream",
            variant="A4",
            note="White paper",
            category=category,
            is_active=True,
        )
        room = InvRoom(name="Room 101", code="R-101", is_active=True)
        db.session.add_all([category, item, room])
        db.session.flush()

        inbound = InvInboundVoucher(
            voucher_no="IN-SEARCH-001",
            voucher_date="2026-12-01",
            to_warehouse_id=self.warehouse.id,
            created_by_id=self.admin.id,
        )
        asset = InvFixedAsset(
            asset_tag="FA-SEARCH-001",
            name="Laser printer",
            item_id=item.id,
            category_id=category.id,
            serial_number="SER-SEARCH-001",
            description="Printer in the meeting room",
            warehouse_id=self.warehouse.id,
            room_id=room.id,
            asset_condition="GOOD",
            lifecycle_status="ACTIVE",
            is_active=True,
            created_by_id=self.admin.id,
        )
        db.session.add(inbound)
        db.session.flush()
        db.session.add(InvInboundVoucherLine(
            voucher_id=inbound.id,
            item_id=item.id,
            qty=12,
            details="Opening balance",
        ))
        db.session.add(asset)
        db.session.commit()

        consumable_response = self.client.get("/portal/inventory/search?q=Printer%20paper")
        self.assertEqual(consumable_response.status_code, 200)
        consumable_body = consumable_response.get_data(as_text=True)
        self.assertIn("Printer paper", consumable_body)
        self.assertIn("12", consumable_body)
        self.assertIn("Office equipment", consumable_body)
        self.assertIn("المستهلك", consumable_body)

        fixed_response = self.client.get("/portal/inventory/search?q=FA-SEARCH-001")
        self.assertEqual(fixed_response.status_code, 200)
        fixed_body = fixed_response.get_data(as_text=True)
        self.assertIn("FA-SEARCH-001", fixed_body)
        self.assertIn("Room 101", fixed_body)
        self.assertIn("Printer in the meeting room", fixed_body)
        self.assertIn("أصل ثابت", fixed_body)

    def test_optional_asset_image_is_served_and_returned_with_qr_lookup(self):
        image_data = io.BytesIO()
        Image.new("RGB", (4, 4), (32, 112, 160)).save(image_data, format="PNG")
        image_data.seek(0)
        response = self.client.post(
            "/portal/inventory/fixed-assets/assets/new",
            data={
                "asset_tag": "FA-IMAGE-001",
                "name": "حاسوب بصورة",
                "warehouse_id": str(self.warehouse.id),
                "asset_condition": "GOOD",
                "lifecycle_status": "ACTIVE",
                "is_active": "1",
                "asset_image": (image_data, "asset-photo.png"),
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(response.status_code, 302)
        asset = InvFixedAsset.query.filter_by(asset_tag="FA-IMAGE-001").one()
        self.assertTrue(asset.image_filename)

        image_response = self.client.get(
            f"/portal/inventory/fixed-assets/assets/{asset.id}/image"
        )
        self.assertEqual(image_response.status_code, 200)
        self.assertEqual(image_response.mimetype, "image/png")
        self.assertTrue(image_response.data.startswith(b"\x89PNG"))

        cycle_response = self.client.post(
            "/portal/inventory/fixed-assets/cycles/new",
            data={
                "code": "FA-INV-IMAGE",
                "name": "جرد الصور",
                "inventory_date": "2026-10-15",
                "scope_warehouse_id": str(self.warehouse.id),
                "chair_user_id": str(self.admin.id),
            },
        )
        self.assertEqual(cycle_response.status_code, 302)
        cycle = InvFixedAssetCycle.query.filter_by(code="FA-INV-IMAGE").one()
        lookup = self.client.get(
            f"/portal/inventory/fixed-assets/cycles/{cycle.id}/scan/lookup?code={asset.qr_token}"
        )
        self.assertEqual(lookup.status_code, 200)
        self.assertTrue(lookup.get_json()["asset"]["image_url"].endswith(f"/assets/{asset.id}/image"))

    def test_cycle_lookup_scan_and_close(self):
        asset = self._create_asset()
        response = self.client.post(
            "/portal/inventory/fixed-assets/cycles/new",
            data={
                "code": "FA-INV-WEB",
                "name": "جرد الويب",
                "inventory_date": "2026-09-10",
                "committee_name": "لجنة الاختبار",
                "scope_warehouse_id": str(self.warehouse.id),
                "chair_user_id": str(self.admin.id),
            },
        )
        self.assertEqual(response.status_code, 302)
        cycle = InvFixedAssetCycle.query.filter_by(code="FA-INV-WEB").one()
        entry = InvFixedAssetEntry.query.filter_by(cycle_id=cycle.id, asset_id=asset.id).one()
        self.assertEqual(entry.result_status, "PENDING")

        edit_response = self.client.post(
            f"/portal/inventory/fixed-assets/cycles/{cycle.id}/edit",
            data={
                "code": cycle.code,
                "name": "جرد الويب المعدل",
                "inventory_date": cycle.inventory_date,
                "committee_name": "لجنة الاختبار المعدلة",
                "chair_user_id": str(self.admin.id),
            },
        )
        self.assertEqual(edit_response.status_code, 302)
        self.assertEqual(cycle.committee_name, "لجنة الاختبار المعدلة")
        self.assertEqual(len(cycle.members), 1)

        lookup_response = self.client.get(
            f"/portal/inventory/fixed-assets/cycles/{cycle.id}/scan/lookup?code={asset.asset_tag}"
        )
        self.assertEqual(lookup_response.status_code, 200)
        self.assertEqual(lookup_response.get_json()["asset"]["id"], asset.id)

        scan_response = self.client.post(
            f"/portal/inventory/fixed-assets/cycles/{cycle.id}/scan",
            data={
                "asset_code": asset.qr_token,
                "observed_warehouse_id": str(self.warehouse.id),
                "observed_condition": "GOOD",
                "observed_lifecycle_status": "ACTIVE",
                "scan_source": "CAMERA",
            },
        )
        self.assertEqual(scan_response.status_code, 302)
        self.assertEqual(entry.result_status, "MATCHED")

        close_response = self.client.post(
            f"/portal/inventory/fixed-assets/cycles/{cycle.id}/close",
            data={"apply_observed_values": "1"},
        )
        self.assertEqual(close_response.status_code, 302)
        self.assertEqual(cycle.status, "ACTIVE")
        self.assertEqual(
            self.client.get(f"/portal/inventory/fixed-assets/cycles/{cycle.id}").status_code,
            200,
        )
        self.assertEqual(
            self.client.get(f"/portal/inventory/fixed-assets/cycles/{cycle.id}/export.xlsx").status_code,
            200,
        )

    def test_xlsx_import_creates_asset(self):
        workbook = Workbook()
        sheet = workbook.active
        sheet.append(["رقم الأصل", "اسم الأصل", "المستودع", "حالة الأصل", "وضع الأصل"])
        sheet.append(["FA-IMPORT-001", "حاسوب محمول", "MAIN", "جيد", "قيد الاستخدام"])
        payload = io.BytesIO()
        workbook.save(payload)
        payload.seek(0)

        response = self.client.post(
            "/portal/inventory/fixed-assets/assets/import",
            data={"file": (payload, "assets.xlsx")},
            content_type="multipart/form-data",
        )
        self.assertEqual(response.status_code, 200)
        asset = InvFixedAsset.query.filter_by(asset_tag="FA-IMPORT-001").one()
        self.assertEqual(asset.name, "حاسوب محمول")
        self.assertEqual(asset.warehouse_id, self.warehouse.id)

    def test_ministry_catalog_import_creates_items_and_is_idempotent(self):
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "Items"
        sheet.append(["Code", "Name", "Category", "Subcategory", "Consumable", "Unit"])
        sheet.append(["010010001", "Vertical blinds", "Furniture", "Blinds", "YES", "m2"])
        sheet.append(["010010002", "Roller blinds", "Furniture", "Blinds", "NO", "PCS"])
        payload = io.BytesIO()
        workbook.save(payload)
        payload_bytes = payload.getvalue()

        response = self.client.post(
            "/portal/inventory/admin/items/import-catalog",
            data={"file": (io.BytesIO(payload_bytes), "jard.xlsx")},
            content_type="multipart/form-data",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(InvItemCategory.query.count(), 1)
        self.assertEqual(InvItem.query.count(), 2)
        first_item = InvItem.query.filter_by(code="010010001").one()
        self.assertEqual(first_item.category.name, "Furniture")
        self.assertEqual(first_item.unit, "m2")
        self.assertEqual(
            {(row.name, row.value) for row in InvItemAttribute.query.filter_by(item_id=first_item.id)},
            {("التصنيف الفرعي", "Blinds"), ("مستهلك", "YES")},
        )
        self.assertEqual(self.client.get("/portal/inventory/admin/items").status_code, 200)
        categories_page = self.client.get("/portal/inventory/admin/categories")
        self.assertEqual(categories_page.status_code, 200)
        self.assertIn(b'name="csrf_token"', categories_page.data)
        self.assertNotIn(b">test-token<", categories_page.data)
        lookup = self.client.get("/portal/inventory/items/search.json?q=roller")
        self.assertEqual(lookup.status_code, 200)
        self.assertEqual(lookup.get_json()["items"][0]["id"], InvItem.query.filter_by(code="010010002").one().id)
        for path in (
            "/portal/inventory/vouchers/issue/new",
            "/portal/inventory/vouchers/inbound/new",
            "/portal/inventory/vouchers/scrap/new",
            "/portal/inventory/vouchers/return/new",
            "/portal/inventory/vouchers/stocktake/new",
            "/portal/inventory/custody/vouchers/new",
        ):
            self.assertEqual(self.client.get(path).status_code, 200, path)

        response = self.client.post(
            "/portal/inventory/admin/items/import-catalog",
            data={"file": (io.BytesIO(payload_bytes), "jard.xlsx")},
            content_type="multipart/form-data",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(InvItem.query.count(), 2)


if __name__ == "__main__":
    unittest.main()

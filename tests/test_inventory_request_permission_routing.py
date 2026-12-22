import tempfile
import unittest

from flask import Flask
from flask_login import LoginManager, login_user, logout_user

from extensions import db
from models import (
    InvEmployeeRequest,
    Role,
    RolePermission,
    SystemSetting,
    User,
    UserPermission,
)
from portal.supply_requests import (
    STAGE_ADMIN_FINANCE,
    STAGE_ADMIN_MAINTENANCE,
    STAGE_SECRETARY_GENERAL,
    STAGE_TECH_DIRECTOR,
    STAGE_TECH_WAREHOUSE,
    _can_process,
    _recipient_ids,
    _special_stage_approver_ids,
    _warehouse_stage_approver_ids,
)


class InventoryRequestPermissionRoutingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp_dir = tempfile.TemporaryDirectory()
        cls.app = Flask(__name__, instance_path=cls.temp_dir.name)
        cls.app.config.update(
            TESTING=True,
            SECRET_KEY="inventory-permission-routing-test",
            SQLALCHEMY_DATABASE_URI="sqlite:///:memory:",
            SQLALCHEMY_TRACK_MODIFICATIONS=False,
        )
        db.init_app(cls.app)

        login_manager = LoginManager()
        login_manager.init_app(cls.app)

        @login_manager.user_loader
        def load_user(user_id):
            try:
                return db.session.get(User, int(user_id))
            except (TypeError, ValueError):
                return None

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

        self.requester = self._user("requester@example.test")
        self.warehouse_keeper = self._user("warehouse@example.test")
        self.tech_holder = self._user("tech@example.test")
        self.maintenance_holder = self._user("maintenance@example.test")
        self.maintenance_holder_2 = self._user("maintenance-two@example.test")
        self.tech_director = self._user("tech-director@example.test", role="TECH_DIRECTOR")
        self.finance_director = self._user("finance-director@example.test")
        self.secretary = self._user("secretary@example.test")
        self.stale_setting_user = self._user("stale-setting@example.test")
        self.global_admin = self._user("admin@example.test", role="ADMIN")
        db.session.add_all([
            self.requester,
            self.warehouse_keeper,
            self.tech_holder,
            self.maintenance_holder,
            self.maintenance_holder_2,
            self.tech_director,
            self.finance_director,
            self.secretary,
            self.stale_setting_user,
            self.global_admin,
            Role(code="TECH_DIRECTOR", name_ar="مدير التكنولوجيا", name_en="Tech Director"),
        ])
        db.session.flush()
        db.session.add_all([
            UserPermission(user_id=self.warehouse_keeper.id, key="INVENTORY_REQUEST_APPROVE", is_allowed=True),
            UserPermission(user_id=self.tech_holder.id, key="INVENTORY_TECH_WAREHOUSE_APPROVE", is_allowed=True),
            UserPermission(user_id=self.maintenance_holder.id, key="INVENTORY_ADMIN_MAINTENANCE_APPROVE", is_allowed=True),
            UserPermission(user_id=self.maintenance_holder_2.id, key="INVENTORY_ADMIN_MAINTENANCE_APPROVE", is_allowed=True),
            RolePermission(role="TECH_DIRECTOR", permission="INVENTORY_TECH_DIRECTOR_APPROVE"),
            UserPermission(user_id=self.finance_director.id, key="INVENTORY_ADMIN_FINANCE_DIRECTOR_APPROVE", is_allowed=True),
            UserPermission(user_id=self.secretary.id, key="INVENTORY_SECRETARY_GENERAL_APPROVE", is_allowed=True),
            SystemSetting(key="INVENTORY_TECH_WAREHOUSE_MANAGER_USER_ID", value=str(self.stale_setting_user.id)),
            SystemSetting(key="INVENTORY_ADMIN_MAINTENANCE_USER_ID", value=str(self.stale_setting_user.id)),
        ])
        db.session.commit()

    @staticmethod
    def _user(email, role="EMPLOYEE"):
        return User(
            email=email,
            name=email,
            password_hash="not-used-in-test",
            role=role,
        )

    def test_all_inventory_stages_follow_direct_and_role_permissions(self):
        self.assertEqual(_warehouse_stage_approver_ids("WAREHOUSE"), [self.warehouse_keeper.id])
        self.assertEqual(_warehouse_stage_approver_ids(STAGE_TECH_WAREHOUSE), [self.tech_holder.id])
        self.assertEqual(
            _warehouse_stage_approver_ids(STAGE_ADMIN_MAINTENANCE),
            sorted([self.maintenance_holder.id, self.maintenance_holder_2.id]),
        )
        self.assertEqual(_special_stage_approver_ids(STAGE_TECH_DIRECTOR), [self.tech_director.id])
        self.assertEqual(_special_stage_approver_ids(STAGE_ADMIN_FINANCE), [self.finance_director.id])
        self.assertEqual(_special_stage_approver_ids(STAGE_SECRETARY_GENERAL), [self.secretary.id])

    def test_old_user_id_settings_do_not_assign_work(self):
        self.assertNotIn(self.stale_setting_user.id, _warehouse_stage_approver_ids(STAGE_TECH_WAREHOUSE))
        self.assertNotIn(self.stale_setting_user.id, _warehouse_stage_approver_ids(STAGE_ADMIN_MAINTENANCE))

    def test_only_current_stage_permission_holder_can_process(self):
        row = InvEmployeeRequest(
            requester_user_id=self.requester.id,
            items_text="Computer equipment",
            purpose="Computer equipment",
            route_type="TECH",
            status="SUBMITTED",
            approval_stage=STAGE_TECH_WAREHOUSE,
        )
        db.session.add(row)
        db.session.commit()
        self.assertEqual(_recipient_ids(row), [self.tech_holder.id])

        with self.app.test_request_context():
            login_user(self.tech_holder)
            self.assertTrue(_can_process(row))
            logout_user()

            login_user(self.stale_setting_user)
            self.assertFalse(_can_process(row))
            logout_user()

            login_user(self.global_admin)
            self.assertFalse(_can_process(row))
            logout_user()


if __name__ == "__main__":
    unittest.main()

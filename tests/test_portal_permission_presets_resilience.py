import unittest
from unittest.mock import patch

from flask import Flask
from sqlalchemy import inspect, text

from extensions import db
from models import PortalPermissionPreset
from portal import routes


class PortalPermissionPresetResilienceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = Flask(__name__)
        cls.app.config.update(
            TESTING=True,
            SECRET_KEY="portal-permission-presets-test",
            SQLALCHEMY_DATABASE_URI="sqlite:///:memory:",
            SQLALCHEMY_TRACK_MODIFICATIONS=False,
        )
        db.init_app(cls.app)
        cls.context = cls.app.app_context()
        cls.context.push()

    @classmethod
    def tearDownClass(cls):
        db.session.remove()
        cls.context.pop()

    def setUp(self):
        db.session.remove()
        PortalPermissionPreset.__table__.drop(bind=db.engine, checkfirst=True)

    def test_loader_creates_missing_table_and_returns_defaults(self):
        presets_main, presets_extra = routes._portal_perm_presets_load()

        self.assertTrue(inspect(db.engine).has_table("portal_permission_preset"))
        self.assertIn("EMPLOYEE", presets_main)
        self.assertTrue(presets_extra)

    def test_loader_rolls_back_after_query_schema_error(self):
        with patch.object(routes, "_portal_perm_presets_ensure_table", return_value=None):
            presets_main, _ = routes._portal_perm_presets_load()

        self.assertIn("EMPLOYEE", presets_main)
        self.assertEqual(db.session.execute(text("SELECT 1")).scalar_one(), 1)


if __name__ == "__main__":
    unittest.main()

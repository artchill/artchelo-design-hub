"""Phase P-2a migration: create the ot_request table. Idempotent.  Run:  python migrate_ot_requests.py"""
from app import app, db
from models import OTRequest  # noqa: F401  (registers the table for create_all)
from sqlalchemy import inspect

with app.app_context():
    print('========== OT REQUEST MIGRATION ==========')
    existed = 'ot_request' in inspect(db.engine).get_table_names()
    print('Creating ot_request table if not exists...')
    db.create_all()
    print('  ot_request already existed.' if existed else '  ot_request created.')
    print('Migration complete.')

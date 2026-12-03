"""Hybrid payroll migration: payroll_entry.employee_type / pay_model / hours_worked. Idempotent.

Existing entries are NOT recalculated (snapshots preserved):
  - employee_type is backfilled from the linked user's current type (display only)
  - pay_model is backfilled as 'fixed' — the model every pre-hybrid entry was computed with —
    so saving a row in an old draft keeps the fixed-salary math instead of switching to
    hours x rate with 0 recorded hours.

Run:  python migrate_payroll_hybrid.py
"""
from app import app, db
from models import PayrollEntry, PayrollRun
from sqlalchemy import text, inspect

with app.app_context():
    print('========== PAYROLL HYBRID MODEL MIGRATION ==========')
    entry_cols = [c['name'] for c in inspect(db.engine).get_columns('payroll_entry')]
    new_cols = (('employee_type', "VARCHAR(20) DEFAULT 'full-time'"),
                ('pay_model', "VARCHAR(10) DEFAULT 'fixed'"),
                ('hours_worked', 'FLOAT DEFAULT 0'))
    with db.engine.begin() as conn:
        for name, ddl in new_cols:
            if name not in entry_cols:
                print(f'Adding {name} to payroll_entry...')
                conn.execute(text(f'ALTER TABLE payroll_entry ADD COLUMN {name} {ddl}'))
            else:
                print(f'{name} already exists.')
        if 'employee_type' not in entry_cols:
            n = conn.execute(text('''
                UPDATE payroll_entry SET employee_type =
                    COALESCE((SELECT u.employee_type FROM users u WHERE u.id = payroll_entry.user_id), 'full-time')''')).rowcount
            print(f'Backfilled employee_type for {n} existing entr{"y" if n == 1 else "ies"} (from the user\'s current type).')
        if 'pay_model' not in entry_cols:
            n = conn.execute(text("UPDATE payroll_entry SET pay_model = 'fixed'")).rowcount
            print(f'Marked {n} existing entr{"y" if n == 1 else "ies"} as pay_model=fixed (how they were computed).')

    print()
    print('Existing runs (values untouched):')
    for run in PayrollRun.query.order_by(PayrollRun.id).all():
        print(f'  #{run.id} {run.title} [{run.status}] gross ₱{run.total_gross:,.2f} net ₱{run.total_net:,.2f}')
    print('========== MIGRATION COMPLETE ==========')

"""Add users.expected_time_in / expected_time_out (scheduled shift; NULL = flexible). Idempotent.
Run:  python migrate_employee_schedule.py
"""
from app import app, db
from models import User
from sqlalchemy import text, inspect

with app.app_context():
    print('========== EMPLOYEE SCHEDULE MIGRATION ==========')
    user_cols = [c['name'] for c in inspect(db.engine).get_columns('users')]
    with db.engine.begin() as conn:
        for col in ('expected_time_in', 'expected_time_out'):
            if col not in user_cols:
                print(f'Adding {col} to users...')
                conn.execute(text(f'ALTER TABLE users ADD COLUMN {col} TIME'))
            else:
                print(f'{col} already exists.')

    print()
    print('========== VERIFICATION ==========')
    for u in User.query.filter(User.employment_status == 'active').order_by(User.id).all():
        ti = u.expected_time_in.strftime('%H:%M') if u.expected_time_in else '—'
        to = u.expected_time_out.strftime('%H:%M') if u.expected_time_out else '—'
        print(f'  {u.username} ({u.employee_type}): schedule {ti} to {to} [{u.schedule_display}], '
              f'daily_hours={u.daily_hours:g}')
    print()
    print('Set schedules via Admin > Team > Edit for each employee.')
    print('========== MIGRATION COMPLETE ==========')

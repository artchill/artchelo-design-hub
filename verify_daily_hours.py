"""Read-only check: every active user has a valid daily_hours, with their derived payroll rates.
Run:  python verify_daily_hours.py
"""
from app import app
from models import User

with app.app_context():
    print('========== DAILY HOURS VERIFICATION ==========')
    print()

    users = User.query.filter(User.employment_status == 'active').order_by(User.id).all()
    issues = 0
    for u in users:
        dh = u.daily_hours
        monthly = u.monthly_salary or 0
        daily = round(monthly / 22, 2)
        hourly = round(daily / dh, 2) if dh and monthly else 0   # same rounding as payroll generation

        status = '✓'
        if not dh or dh <= 0:
            status = '⚠️ MISSING'
            issues += 1
        elif dh > 24:
            status = '⚠️ INVALID'
            issues += 1
        note = '  (super-admin: not in payroll)' if u.is_super_admin else ''
        print(f'  {status} {u.username} ({u.employee_type}): daily_hours={dh:g}, salary=₱{monthly:,.2f}, '
              f'hourly=₱{hourly:.2f}{note}' if dh else
              f'  {status} {u.username} ({u.employee_type}): daily_hours={dh}, salary=₱{monthly:,.2f}{note}')

    print()
    if issues:
        print(f'⚠️ {issues} user(s) need daily_hours updated via Team > Edit')
    else:
        print('✅ All active users have valid daily_hours.')

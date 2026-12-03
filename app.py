from flask import (
    Flask, render_template, request, redirect, url_for, flash, abort, send_file
)
from flask_login import (
    LoginManager, login_user, logout_user, login_required, current_user
)
from werkzeug.security import check_password_hash, generate_password_hash
from datetime import datetime, date, timedelta
from calendar import monthrange, month_name
from functools import wraps
from pathlib import Path
from urllib.parse import urlparse
import csv
import io
import re
import time
from PIL import Image, ImageOps
from openpyxl import Workbook
from openpyxl.styles import Border, Font, PatternFill, Side
from sqlalchemy import extract, func
from models import (
    db, User, Attendance, LeaveDay, LeaveRequest, AttendanceTicket,
    Client, SalesLead, SalesInvoice,
    Project, DomainRenewal, ProjectStatusHistory, AddOn,
    PayrollRun, PayrollEntry, PAYROLL_WORKDAYS_PER_MONTH, OTRequest,
)

app = Flask(__name__)
app.config['SECRET_KEY'] = 'change-this-secret-key-in-production'
app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///attendance.db'
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

# "Remember me" cookie (Flask-Login). Only extends the session; no password stored.
app.config['REMEMBER_COOKIE_DURATION'] = timedelta(days=30)
app.config['REMEMBER_COOKIE_HTTPONLY'] = True
app.config['REMEMBER_COOKIE_SAMESITE'] = 'Lax'
# REMEMBER_COOKIE_SECURE should be True in production (HTTPS only).
# Left unset so dev works on localhost over http.

db.init_app(app)

login_manager = LoginManager()
login_manager.init_app(app)
login_manager.login_view = 'login'


# ---------- Helpers ----------

TIER_RANK = {
    'Bronze': 1, 'Essential': 1,
    'Silver': 2, 'Advanced': 2,
    'Gold': 3, 'Elite': 3,
}


GENDERS = ('male', 'female', 'prefer_not_to_say')
EMAIL_RE = re.compile(r'^[^@\s]+@[^@\s]+\.[^@\s]+$')

AVATAR_DIR = Path(app.root_path) / 'static' / 'uploads' / 'avatars'
AVATAR_MAX_BYTES = 2 * 1024 * 1024
AVATAR_MIME_TYPES = ('image/jpeg', 'image/png', 'image/webp')
AVATAR_EXTENSIONS = {'JPEG': 'jpg', 'PNG': 'png', 'WEBP': 'webp'}


def validate_profile_fields(codename, email, gender, exclude_user_id=None):
    """Validates codename/email/gender. Returns a list of error messages."""
    errors = []
    if codename and len(codename) > 30:
        errors.append('Codename must be 30 characters or fewer.')
    if email and not EMAIL_RE.match(email):
        errors.append('Invalid email address.')
    elif email:
        query = User.query.filter(User.email == email)
        if exclude_user_id is not None:
            query = query.filter(User.id != exclude_user_id)
        if query.first():
            errors.append(f'Email "{email}" is already in use.')
    if gender and gender not in GENDERS:
        errors.append('Invalid gender selected.')
    return errors


def read_avatar_upload(file):
    """Returns (image_bytes, error). image_bytes is None when nothing was uploaded."""
    if not file or not file.filename:
        return None, None
    if file.mimetype not in AVATAR_MIME_TYPES:
        return None, 'Profile picture must be a JPG, PNG, or WEBP image.'
    data = file.read(AVATAR_MAX_BYTES + 1)
    if len(data) > AVATAR_MAX_BYTES:
        return None, 'Profile picture must be 2MB or smaller.'
    try:
        with Image.open(io.BytesIO(data)) as img:
            if img.format not in AVATAR_EXTENSIONS:
                return None, 'Profile picture must be a JPG, PNG, or WEBP image.'
            img.verify()
    except Exception:
        return None, 'Profile picture is not a valid image.'
    return data, None


def delete_avatar_file(filename):
    if filename:
        (AVATAR_DIR / Path(filename).name).unlink(missing_ok=True)


def save_avatar(user, data):
    """Resizes to max 400x400, saves to disk, and replaces the user's old avatar file."""
    AVATAR_DIR.mkdir(parents=True, exist_ok=True)
    img = Image.open(io.BytesIO(data))
    ext = AVATAR_EXTENSIONS[img.format]
    img = ImageOps.exif_transpose(img)
    img.thumbnail((400, 400))
    filename = f'avatar_{user.id}_{int(time.time())}.{ext}'
    img.save(AVATAR_DIR / filename)
    if user.profile_pic != filename:
        delete_avatar_file(user.profile_pic)
    user.profile_pic = filename


@login_manager.user_loader
def load_user(user_id):
    return User.query.get(int(user_id))


def has_role(user, role):
    """Super-admin passes 'admin' checks; every other role must match exactly."""
    if role == 'admin':
        return user.is_admin_or_above
    return user.role == role


def assignable_roles(user):
    """Roles `user` may give to others when creating or editing an account."""
    if user.is_super_admin:
        return ('employee', 'admin', 'super-admin')
    return ('employee', 'admin')


def visible_users_query():
    """Query for User, filtering out super-admins when current_user is not super-admin."""
    query = User.query
    if not current_user.is_authenticated or not current_user.is_super_admin:
        query = query.filter(User.role != 'super-admin')
    return query


def can_view_user(user):
    """Super-admins are hidden from everyone except other super-admins."""
    return not user.is_super_admin or current_user.is_super_admin


def get_visible_user_or_404(user_id):
    """Like get_or_404, but 404s on super-admins the current user can't see."""
    user = User.query.get_or_404(user_id)
    if not can_view_user(user):
        abort(404)
    return user


def home_url():
    """Landing page for the current user (admins can't open the employee dashboard)."""
    return url_for('dashboard' if current_user.is_admin_or_above else 'employee_dashboard')


def safe_referrer(fallback):
    """request.referrer if it's on this host and not the current page, else fallback."""
    ref = request.referrer
    if ref and urlparse(ref).netloc == request.host and ref != request.url:
        return ref
    return fallback


def role_required(role):
    def decorator(f):
        @wraps(f)
        def wrapped(*args, **kwargs):
            if not current_user.is_authenticated:
                return redirect(url_for('login'))
            if not has_role(current_user, role):
                if role == 'super-admin' and current_user.is_admin_or_above:
                    flash('Access denied: this action requires super-admin privileges.', 'error')
                    return redirect(safe_referrer(url_for('dashboard')))
                flash('Access denied.', 'error')
                return redirect(url_for('login'))
            return f(*args, **kwargs)
        return wrapped
    return decorator


def generate_invoice_number():
    year = datetime.now().year
    prefix = f'INV-{year}-'
    last = (SalesInvoice.query
            .filter(SalesInvoice.invoice_number.like(f'{prefix}%'))
            .order_by(SalesInvoice.id.desc())
            .first())
    if last:
        try:
            last_num = int(last.invoice_number.split('-')[-1])
            return f'{prefix}{last_num + 1:03d}'
        except (ValueError, IndexError):
            pass
    return f'{prefix}001'


LEAVE_CAP_PER_YEAR = 12


def get_leave_balance(user_id, year=None):
    """Combined VL+SL usage vs. the yearly cap for one user (calendar year, no carryover)."""
    if year is None:
        year = date.today().year
    leaves = LeaveDay.query.filter(
        LeaveDay.user_id == user_id,
        LeaveDay.date >= date(year, 1, 1),
        LeaveDay.date <= date(year, 12, 31),
    ).all()
    # leave_type is stored uppercase ('VL'/'SL') by mark_leave; compare case-insensitively
    vl_used = sum(1 for l in leaves if l.leave_type.lower() == 'vl')
    sl_used = sum(1 for l in leaves if l.leave_type.lower() == 'sl')
    total_used = vl_used + sl_used
    return {
        'vl_used': vl_used,
        'sl_used': sl_used,
        'total_used': total_used,
        'remaining': max(0, LEAVE_CAP_PER_YEAR - total_used),
        'cap': LEAVE_CAP_PER_YEAR,
        'is_at_cap': total_used >= LEAVE_CAP_PER_YEAR,
        'year': year,
    }


app.jinja_env.globals['get_balance'] = get_leave_balance


def leave_request_new_dates(req):
    """Dates in the request's range that approval would actually turn into LeaveDays:
    skips days that already have a LeaveDay or recorded attendance."""
    dates = []
    for i in range(req.day_count):
        d = req.start_date + timedelta(days=i)
        if LeaveDay.query.filter_by(user_id=req.user_id, date=d).first():
            continue
        if Attendance.query.filter(
            Attendance.user_id == req.user_id,
            Attendance.datetime_in >= datetime.combine(d, datetime.min.time()),
            Attendance.datetime_in <= datetime.combine(d, datetime.max.time()),
        ).first():
            continue
        dates.append(d)
    return dates


def leave_request_cap_check(req, new_dates=None):
    """Per-year cap projection for approving `req`. Returns a list of
    {'year', 'used', 'adding', 'after', 'cap', 'exceeds'} (one per calendar year touched)."""
    if new_dates is None:
        new_dates = leave_request_new_dates(req)
    adding_by_year = {}
    for d in new_dates:
        adding_by_year[d.year] = adding_by_year.get(d.year, 0) + 1
    if not adding_by_year:
        adding_by_year[req.start_date.year] = 0
    out = []
    for year, adding in sorted(adding_by_year.items()):
        bal = get_leave_balance(req.user_id, year)
        after = bal['total_used'] + adding
        out.append({'year': year, 'used': bal['total_used'], 'adding': adding,
                    'after': after, 'cap': bal['cap'], 'exceeds': after > bal['cap']})
    return out


def prepend_admin_note(req, text):
    """Add `text` to the top of req.admin_note, keeping earlier notes (edit/void/decision trail)."""
    text = (text or '').strip()
    if text:
        req.admin_note = f'{text}\n\n{req.admin_note}' if req.admin_note else text


def visible_leave_requests_query():
    """LeaveRequest query with super-admins' requests hidden from non-super-admin viewers."""
    query = LeaveRequest.query
    if not current_user.is_super_admin:
        query = query.join(User, LeaveRequest.user_id == User.id).filter(User.role != 'super-admin')
    return query


def visible_tickets_query():
    """AttendanceTicket query with super-admins' tickets hidden from non-super-admin viewers."""
    query = AttendanceTicket.query
    if not current_user.is_super_admin:
        query = query.join(User, AttendanceTicket.user_id == User.id).filter(User.role != 'super-admin')
    return query


@app.context_processor
def inject_pending_counts():
    """Sidebar badges: pending leave requests/tickets (admins) and recent decisions (employees)."""
    counts = {'pending_leave_count': 0, 'pending_ticket_count': 0, 'pending_ot_count': 0,
              'employee_unseen_decisions': 0, 'employee_unseen_tickets': 0, 'employee_unseen_ot': 0}
    if current_user.is_authenticated:
        if current_user.is_admin_or_above:
            counts['pending_leave_count'] = (visible_leave_requests_query()
                                             .filter(LeaveRequest.status == 'pending').count())
            counts['pending_ticket_count'] = (visible_tickets_query()
                                              .filter(AttendanceTicket.status == 'pending').count())
            counts['pending_ot_count'] = (visible_ot_requests_query()
                                          .filter(OTRequest.status == 'pending').count())
        # Everyone can request OT (admins too), so the "My OT" badge applies to all roles
        counts['employee_unseen_ot'] = OTRequest.query.filter(
            OTRequest.user_id == current_user.id,
            OTRequest.status.in_(('approved', 'rejected', 'voided')),
            OTRequest.reviewed_at >= datetime.now() - timedelta(days=7),
        ).count()
        if current_user.role == 'employee':
            # No "seen" tracking in the schema: counts decisions from the last 7 days
            week_ago = datetime.now() - timedelta(days=7)
            decided = ('approved', 'rejected', 'voided')
            counts['employee_unseen_decisions'] = LeaveRequest.query.filter(
                LeaveRequest.user_id == current_user.id,
                LeaveRequest.status.in_(decided),
                LeaveRequest.approved_at >= week_ago,
            ).count()
            counts['employee_unseen_tickets'] = AttendanceTicket.query.filter(
                AttendanceTicket.user_id == current_user.id,
                AttendanceTicket.status.in_(decided),
                AttendanceTicket.reviewed_at >= week_ago,
            ).count()
    return counts


def build_month_calendar(user_id, year, month):
    days_in_month = monthrange(year, month)[1]
    today = date.today()
    start = date(year, month, 1)
    end = date(year, month, days_in_month)

    attendances = Attendance.query.filter(
        Attendance.user_id == user_id,
        Attendance.datetime_in >= datetime.combine(start, datetime.min.time()),
        Attendance.datetime_in <= datetime.combine(end, datetime.max.time()),
    ).all()
    att_by_date = {}
    for a in attendances:
        att_by_date.setdefault(a.datetime_in.date(), []).append(a)

    leaves = LeaveDay.query.filter(
        LeaveDay.user_id == user_id,
        LeaveDay.date >= start,
        LeaveDay.date <= end,
    ).all()
    leave_by_date = {l.date: l for l in leaves}

    calendar = []
    for day_num in range(1, days_in_month + 1):
        d = date(year, month, day_num)
        is_weekend = d.weekday() >= 5
        is_future = d > today
        day_attendances = att_by_date.get(d, [])
        leave = leave_by_date.get(d)

        if day_attendances:
            status = 'present'
        elif leave:
            status = leave.leave_type.lower()
        elif is_future:
            status = 'future'
        elif is_weekend:
            status = 'no_work'
        else:
            status = 'absent'

        calendar.append({
            'date': d, 'day_name': d.strftime('%A'), 'status': status,
            'attendances': day_attendances, 'leave': leave,
            'is_future': is_future, 'is_weekend': is_weekend,
        })

    return calendar


def parse_daily_hours(raw):
    """(value, error) for the employee Daily Working Hours field (derives the hourly rate)."""
    try:
        val = float((raw or '').strip())
    except ValueError:
        return None, 'Daily working hours must be a number.'
    if not 0 < val <= 24:
        return None, 'Daily working hours must be between 0 and 24.'
    return val, None


def parse_schedule(form):
    """(time_in, time_out, errors) for the optional Expected Time In/Out fields.
    Both blank = flexible schedule; one without the other, or out <= in, is an error."""
    errors, times = [], []
    for name, label in (('expected_time_in', 'Time In'), ('expected_time_out', 'Time Out')):
        raw = form.get(name, '').strip()
        t = None
        if raw:
            try:
                t = datetime.strptime(raw, '%H:%M').time()
            except ValueError:
                errors.append(f'Invalid {label} format.')
        times.append(t)
    time_in, time_out = times
    if not errors:
        if bool(time_in) != bool(time_out):
            errors.append('Please provide both Time In AND Time Out, or leave both blank for flexible schedule.')
        elif time_in and time_out <= time_in:
            errors.append('Time Out must be after Time In (overnight shifts aren\'t supported — leave the schedule blank '
                          'and set Working Hours per Day manually).')
    return time_in, time_out, errors


def parse_actual_hours(form):
    """Optional payroll hours override for an attendance day. Blank/invalid -> None (auto-calc)."""
    try:
        val = float(form.get('actual_hours', '').strip())
    except ValueError:
        return None
    return val if 0 <= val <= 24 else None



# ---------- Auth ----------

@app.route('/')
def index():
    if current_user.is_authenticated:
        return redirect(url_for(
            'dashboard' if current_user.is_admin_or_above
            else 'employee_dashboard'
        ))
    return redirect(url_for('login'))


@app.route('/login', methods=['GET', 'POST'])
def login():
    if current_user.is_authenticated:
        return redirect(url_for('index'))
    if request.method == 'POST':
        username = request.form.get('username', '').strip()
        password = request.form.get('password', '')
        user = User.query.filter_by(username=username).first()
        if user and check_password_hash(user.password_hash, password):
            if user.employment_status and user.employment_status != 'active':
                status_label = user.employment_status.replace('_', ' ').title()
                flash(f'Account not active (status: {status_label}). Please contact admin.', 'error')
                return render_template('login.html')
            remember = request.form.get('remember') == 'on'
            login_user(user, remember=remember)
            return redirect(url_for(
                'dashboard' if user.is_admin_or_above
                else 'employee_dashboard'
            ))
        flash('Invalid username or password.', 'error')
    return render_template('login.html')


@app.route('/logout')
@login_required
def logout():
    logout_user()
    return redirect(url_for('login'))


@app.route('/account/change-password', methods=['GET', 'POST'])
@login_required
def change_password():
    if request.method == 'POST':
        current_password = request.form.get('current_password', '')
        new_password = request.form.get('new_password', '')
        confirm_password = request.form.get('confirm_password', '')

        errors = []
        if not current_password or not new_password or not confirm_password:
            errors.append('All fields are required.')
        if not check_password_hash(current_user.password_hash, current_password):
            errors.append('Current password is incorrect.')
        if len(new_password) < 6:
            errors.append('New password must be at least 6 characters.')
        if new_password == current_password:
            errors.append('New password must be different from current password.')
        if new_password != confirm_password:
            errors.append('New password and confirmation do not match.')

        if errors:
            for e in errors:
                flash(e, 'error')
            return render_template('change_password.html')

        current_user.password_hash = generate_password_hash(new_password, method='pbkdf2:sha256')
        db.session.commit()
        flash('Password changed successfully.', 'success')
        return redirect(url_for(
            'dashboard' if current_user.is_admin_or_above else 'employee_dashboard'
        ))

    return render_template('change_password.html')


# ---------- Employee ----------

@app.route('/employee/dashboard')
@role_required('employee')
def employee_dashboard():
    today = date.today()
    year = int(request.args.get('year', today.year))
    month = int(request.args.get('month', today.month))

    open_session = Attendance.query.filter_by(
        user_id=current_user.id, datetime_out=None
    ).first()
    calendar = build_month_calendar(current_user.id, year, month)

    return render_template(
        'employee_dashboard.html',
        open_session=open_session, calendar=calendar, today=today,
        leave_balance=get_leave_balance(current_user.id, year),
        recent_leave_requests=(LeaveRequest.query.filter_by(user_id=current_user.id)
                               .order_by(LeaveRequest.created_at.desc()).limit(3).all()),
        year=year, month=month, month_name=month_name[month],
        available_years=range(today.year - 2, today.year + 2),
    )


@app.route('/employee/time-in', methods=['POST'])
@role_required('employee')
def time_in():
    existing = Attendance.query.filter_by(
        user_id=current_user.id, datetime_out=None
    ).first()
    if existing:
        flash('You already have an active session.', 'error')
        return redirect(url_for('employee_dashboard'))
    now = datetime.now()
    record = Attendance(
        user_id=current_user.id, datetime_in=now, day=now.strftime('%A'),
    )
    db.session.add(record)
    db.session.commit()
    flash(f'Timed in at {now.strftime("%I:%M %p")}.', 'success')
    return redirect(url_for('employee_dashboard'))


@app.route('/employee/time-out', methods=['POST'])
@role_required('employee')
def time_out():
    task_report = request.form.get('task_report', '').strip()
    if not task_report:
        flash('A task report is required to time out.', 'error')
        return redirect(url_for('employee_dashboard'))
    session_ = Attendance.query.filter_by(
        user_id=current_user.id, datetime_out=None
    ).first()
    if not session_:
        flash('No active session found.', 'error')
        return redirect(url_for('employee_dashboard'))
    now = datetime.now()
    session_.datetime_out = now
    session_.total_hours = round(
        (now - session_.datetime_in).total_seconds() / 3600, 2
    )
    session_.task_report = task_report
    db.session.commit()
    flash(f'Timed out. Total hours: {session_.total_hours}', 'success')
    return redirect(url_for('employee_dashboard'))


# ---------- Leave marking ----------

@app.route('/leave/mark', methods=['POST'])
@login_required
def mark_leave():
    # Direct marking is the admin/emergency path only; employees use the request workflow
    if not current_user.is_admin_or_above:
        flash('Employees cannot mark leave directly. Please submit a leave request instead.', 'error')
        return redirect(url_for('leave_request'))
    target_user_id = int(request.form.get('user_id', current_user.id))
    date_str = request.form.get('date', '').strip()
    leave_type = request.form.get('leave_type', '').strip().upper()
    note = request.form.get('note', '').strip()
    redirect_to = request.form.get('redirect_to', 'employee_dashboard')
    redirect_kwargs = {}
    if redirect_to == 'admin_employee_tracker':
        redirect_kwargs['employee_id'] = target_user_id
        redirect_kwargs['year'] = request.form.get('year')
        redirect_kwargs['month'] = request.form.get('month')

    if not current_user.is_admin_or_above and target_user_id != current_user.id:
        flash('You can only mark leave for yourself.', 'error')
        return redirect(url_for(redirect_to, **redirect_kwargs))
    target_user = get_visible_user_or_404(target_user_id)
    if not target_user.is_leave_eligible:
        flash(f'Cannot mark leave: {target_user.full_name} is not eligible for leaves '
              f'(employment type: {target_user.employee_type or "not set"}).', 'error')
        return redirect(url_for(redirect_to, **redirect_kwargs))
    if leave_type not in ('VL', 'SL'):
        flash('Leave type must be VL or SL.', 'error')
        return redirect(url_for(redirect_to, **redirect_kwargs))
    try:
        leave_date = datetime.strptime(date_str, '%Y-%m-%d').date()
    except ValueError:
        flash('Invalid date.', 'error')
        return redirect(url_for(redirect_to, **redirect_kwargs))

    has_att = Attendance.query.filter(
        Attendance.user_id == target_user_id,
        Attendance.datetime_in >= datetime.combine(leave_date, datetime.min.time()),
        Attendance.datetime_in <= datetime.combine(leave_date, datetime.max.time()),
    ).first()
    if has_att:
        flash('Cannot mark leave — attendance already recorded.', 'error')
        return redirect(url_for(redirect_to, **redirect_kwargs))

    existing = LeaveDay.query.filter_by(
        user_id=target_user_id, date=leave_date
    ).first()
    if existing:
        existing.leave_type = leave_type
        existing.note = note or None
        existing.marked_by_id = current_user.id
        existing.marked_at = datetime.now()
        flash(f'Updated {leave_date} to {leave_type}.', 'success')
    else:
        # Yearly cap only applies when adding a new leave day (switching VL<->SL doesn't use a slot)
        balance = get_leave_balance(target_user_id, leave_date.year)
        if balance['is_at_cap']:
            if not current_user.is_super_admin:
                flash(f'Leave cap reached: {balance["total_used"]}/{balance["cap"]} days used '
                      f'in {leave_date.year}. Super-admin override required.', 'error')
                return redirect(url_for(redirect_to, **redirect_kwargs))
            flash(f'Super-admin override: marked leave despite '
                  f'{balance["total_used"]}/{balance["cap"]} cap.', 'info')
        new_leave = LeaveDay(
            user_id=target_user_id, date=leave_date,
            leave_type=leave_type, note=note or None,
            marked_by_id=current_user.id,
        )
        db.session.add(new_leave)
        flash(f'Marked {leave_date} as {leave_type}.', 'success')
    db.session.commit()
    return redirect(url_for(redirect_to, **redirect_kwargs))


@app.route('/leave/<int:leave_id>/delete', methods=['POST'])
@login_required
def delete_leave(leave_id):
    if not current_user.is_admin_or_above:
        flash('Employees cannot remove leave records. Please contact your admin.', 'error')
        return redirect(url_for('my_leave_requests'))
    leave = LeaveDay.query.get_or_404(leave_id)
    get_visible_user_or_404(leave.user_id)
    redirect_to = request.form.get('redirect_to', 'employee_dashboard')
    redirect_kwargs = {}
    if redirect_to == 'admin_employee_tracker':
        redirect_kwargs['employee_id'] = leave.user_id
        redirect_kwargs['year'] = request.form.get('year')
        redirect_kwargs['month'] = request.form.get('month')
    db.session.delete(leave)
    db.session.commit()
    flash('Leave entry removed.', 'success')
    return redirect(url_for(redirect_to, **redirect_kwargs))


# ---------- Leave requests (Phase L-3) ----------

@app.route('/leaves/request', methods=['GET', 'POST'])
@login_required
def leave_request():
    """Full-time users can request leave for themselves; admins approve."""
    if not current_user.is_leave_eligible:
        flash('Leaves are only available for full-time employees. '
              'Please contact your administrator for questions.', 'error')
        return redirect(home_url())
    if request.method == 'GET':
        # Optional ?date=YYYY-MM-DD pre-fill (from the tracker's "Request Leave" links)
        prefill = {}
        try:
            d = datetime.strptime(request.args.get('date', '').strip(), '%Y-%m-%d').date()
            if d >= date.today():
                prefill = {'start_date': d.isoformat(), 'end_date': d.isoformat()}
        except ValueError:
            pass
        return render_template('leave_request_form.html',
                               balance=get_leave_balance(current_user.id), form=prefill,
                               today=date.today())

    form = request.form
    leave_type = form.get('leave_type', '').strip().lower()
    start_str = form.get('start_date', '').strip()
    end_str = form.get('end_date', '').strip() or start_str
    reason = form.get('reason', '').strip()

    errors = []
    if leave_type not in ('vl', 'sl'):
        errors.append('Leave type must be VL or SL.')
    if not reason:
        errors.append('Reason is required.')
    try:
        start_date = datetime.strptime(start_str, '%Y-%m-%d').date()
        end_date = datetime.strptime(end_str, '%Y-%m-%d').date()
    except ValueError:
        start_date = end_date = None
        errors.append('Please enter a valid start date.')

    balance = get_leave_balance(current_user.id, start_date.year if start_date else None)
    if start_date:
        if end_date < start_date:
            errors.append('End date must be on or after start date.')
        elif (end_date - start_date).days + 1 > 31:
            errors.append('A single request can cover at most 31 days.')
        if start_date < date.today():
            errors.append('Cannot request leave for past dates.')

    if not errors:
        conflicts = []
        for i in range((end_date - start_date).days + 1):
            d = start_date + timedelta(days=i)
            has_leave = LeaveDay.query.filter_by(user_id=current_user.id, date=d).first()
            has_pending = LeaveRequest.query.filter(
                LeaveRequest.user_id == current_user.id,
                LeaveRequest.status == 'pending',
                LeaveRequest.start_date <= d,
                LeaveRequest.end_date >= d,
            ).first()
            if has_leave or has_pending:
                conflicts.append(d.strftime('%b %d'))
        if conflicts:
            errors.append(f'Leave already exists or is pending for: {", ".join(conflicts)}')

    if errors:
        for e in errors:
            flash(e, 'error')
        return render_template('leave_request_form.html', balance=balance, form=form,
                               today=date.today())

    new_request = LeaveRequest(
        user_id=current_user.id, leave_type=leave_type,
        start_date=start_date, end_date=end_date,
        reason=reason, status='pending',
    )
    db.session.add(new_request)
    db.session.commit()

    # Cap is only a warning at request time; it's enforced at approval
    projected = balance['total_used'] + new_request.day_count
    if projected > balance['cap']:
        flash(f'Leave request submitted. Note: this would exceed your yearly cap '
              f'({projected}/{balance["cap"]}), so it needs super-admin approval.', 'warning')
    else:
        flash('Leave request submitted. Awaiting admin approval.', 'success')
    return redirect(url_for('my_leave_requests'))


@app.route('/leaves/my-requests')
@login_required
def my_leave_requests():
    if not current_user.is_leave_eligible:
        flash('Leaves are only available for full-time employees.', 'error')
        return redirect(home_url())
    reqs =(LeaveRequest.query.filter_by(user_id=current_user.id)
            .order_by(LeaveRequest.created_at.desc()).all())
    return render_template('my_leave_requests.html', requests=reqs,
                           balance=get_leave_balance(current_user.id))


@app.route('/leaves/<int:request_id>/cancel', methods=['POST'])
@login_required
def cancel_leave_request(request_id):
    req = LeaveRequest.query.get_or_404(request_id)
    if req.user_id != current_user.id:
        abort(403)
    back = safe_referrer(url_for('my_leave_requests'))
    if req.status != 'pending':
        flash('Only pending requests can be cancelled.', 'error')
        return redirect(back)
    req.status = 'cancelled'
    db.session.commit()
    flash('Leave request cancelled.', 'success')
    return redirect(back)


@app.route('/leaves/pending')
@role_required('admin')
def pending_leave_requests():
    pending = (visible_leave_requests_query()
               .filter(LeaveRequest.status == 'pending')
               .order_by(LeaveRequest.created_at.asc()).all())
    previews = {r.id: leave_request_cap_check(r) for r in pending}
    recent = (visible_leave_requests_query()
              .filter(LeaveRequest.status.in_(('approved', 'rejected', 'voided')))
              .order_by(LeaveRequest.approved_at.desc()).limit(20).all())
    return render_template('pending_leave_requests.html',
                           pending=pending, previews=previews, recent=recent)


def _load_decidable_request(request_id, verb):
    """Shared guards for approve/reject. Returns (req, None) or (None, redirect_response)."""
    req = LeaveRequest.query.get_or_404(request_id)
    get_visible_user_or_404(req.user_id)   # admins can't act on super-admin requests
    back = redirect(url_for('pending_leave_requests'))
    if req.status != 'pending':
        flash(f'Only pending requests can be {verb}.', 'error')
        return None, back
    if req.user_id == current_user.id and not current_user.is_super_admin:
        flash(f'You can’t decide your own leave request — another admin must review it.', 'error')
        return None, back
    return req, None


@app.route('/leaves/<int:request_id>/approve', methods=['POST'])
@role_required('admin')
def approve_leave_request(request_id):
    req, resp = _load_decidable_request(request_id, 'approved')
    if resp:
        return resp
    if not req.user.is_leave_eligible:
        flash(f'Cannot approve: {req.user.full_name} is no longer eligible for leaves.', 'error')
        return redirect(url_for('pending_leave_requests'))

    new_dates = leave_request_new_dates(req)
    over = [c for c in leave_request_cap_check(req, new_dates) if c['exceeds']]
    if over and not current_user.is_super_admin:
        c = over[0]
        flash(f'Approval blocked: would exceed {req.user.full_name}’s {c["year"]} cap '
              f'({c["after"]}/{c["cap"]}). Super-admin override required.', 'error')
        return redirect(url_for('pending_leave_requests'))

    for d in new_dates:
        db.session.add(LeaveDay(
            user_id=req.user_id, date=d,
            leave_type=req.leave_type.upper(),   # LeaveDay stores 'VL'/'SL' (matches mark_leave)
            note=req.reason, marked_by_id=current_user.id, request_id=req.id,
        ))
    req.status = 'approved'
    req.approved_by_id = current_user.id
    req.approved_at = datetime.now()
    prepend_admin_note(req, request.form.get('admin_note', ''))   # keeps any [EDITED ...] trail
    db.session.commit()

    skipped = req.day_count - len(new_dates)
    msg = f'Approved leave for {req.user.full_name} ({len(new_dates)} day(s) added'
    msg += f', {skipped} skipped — already leave/attendance).' if skipped else ').'
    flash(msg, 'success')
    if over:
        c = over[0]
        flash(f'Super-admin override: {req.user.full_name} is now at {c["after"]}/{c["cap"]} for {c["year"]}.', 'warning')
    return redirect(url_for('pending_leave_requests'))


@app.route('/leaves/<int:request_id>/reject', methods=['POST'])
@role_required('admin')
def reject_leave_request(request_id):
    req, resp = _load_decidable_request(request_id, 'rejected')
    if resp:
        return resp
    admin_note = request.form.get('admin_note', '').strip()
    if not admin_note:
        flash('Please provide a reason for rejecting this request.', 'error')
        return redirect(url_for('pending_leave_requests'))
    req.status = 'rejected'
    req.approved_by_id = current_user.id
    req.approved_at = datetime.now()
    prepend_admin_note(req, admin_note)
    db.session.commit()
    flash(f'Rejected leave request from {req.user.full_name}.', 'success')
    return redirect(url_for('pending_leave_requests'))


@app.route('/leaves/<int:request_id>/void', methods=['POST'])
@role_required('admin')
def void_leave_request(request_id):
    """Admin/super-admin: invalidate a request (keeps the record). Approved → its leave days are removed."""
    req = LeaveRequest.query.get_or_404(request_id)
    get_visible_user_or_404(req.user_id)   # admins can't touch super-admin requests
    if req.status in ('voided', 'cancelled'):
        flash(f'Request is already {req.status}.', 'error')
        return redirect(url_for('pending_leave_requests'))
    reason = request.form.get('admin_note', '').strip()
    if not reason:
        flash('Please provide a reason for voiding this request.', 'error')
        return redirect(url_for('pending_leave_requests'))

    removed = 0
    if req.status == 'approved':
        removed = LeaveDay.query.filter_by(request_id=req.id).delete()
    prior = f' (was {req.status}' + (f' by {req.approver.full_name}' if req.approver else '') + ')'
    prepend_admin_note(req, f'[VOIDED by {current_user.full_name}{prior}]: {reason}')
    req.status = 'voided'
    req.approved_by_id = current_user.id
    req.approved_at = datetime.now()
    db.session.commit()

    msg = f'Voided leave request from {req.user.full_name}.'
    if removed:
        msg += f' {removed} leave day(s) removed from attendance.'
    flash(msg, 'success')
    return redirect(url_for('pending_leave_requests'))


@app.route('/leaves/<int:request_id>/delete', methods=['POST'])
@role_required('super-admin')
def delete_leave_request(request_id):
    """Super-admin only: permanently delete a request and any leave days it created."""
    req = LeaveRequest.query.get_or_404(request_id)
    # Always clear linked days so no LeaveDay is left pointing at a deleted request
    LeaveDay.query.filter_by(request_id=req.id).delete()
    name = req.user.full_name
    db.session.delete(req)
    db.session.commit()
    flash(f'Permanently deleted leave request from {name}.', 'success')
    return redirect(url_for('pending_leave_requests'))


@app.route('/leaves/<int:request_id>/edit', methods=['GET', 'POST'])
@role_required('super-admin')
def edit_leave_request(request_id):
    """Super-admin only: change type/dates/reason. Approved requests get their leave days rebuilt."""
    req = LeaveRequest.query.get_or_404(request_id)
    if req.status in ('voided', 'cancelled'):
        flash(f'{req.status.capitalize()} requests can’t be edited.', 'error')
        return redirect(url_for('pending_leave_requests'))

    if request.method == 'GET':
        form = {'leave_type': req.leave_type, 'start_date': req.start_date.isoformat(),
                'end_date': req.end_date.isoformat(), 'reason': req.reason}
        return render_template('edit_leave_request.html', req=req, form=form)

    form = request.form
    leave_type = form.get('leave_type', '').strip().lower()
    start_str = form.get('start_date', '').strip()
    end_str = form.get('end_date', '').strip() or start_str
    reason = form.get('reason', '').strip()

    errors = []
    if leave_type not in ('vl', 'sl'):
        errors.append('Leave type must be VL or SL.')
    if not reason:
        errors.append('Reason is required.')
    try:
        start_date = datetime.strptime(start_str, '%Y-%m-%d').date()
        end_date = datetime.strptime(end_str, '%Y-%m-%d').date()
        if end_date < start_date:
            errors.append('End date must be on or after start date.')
        elif (end_date - start_date).days + 1 > 31:
            errors.append('A single request can cover at most 31 days.')
    except ValueError:
        errors.append('Please enter a valid start date.')
    if errors:
        for e in errors:
            flash(e, 'error')
        return render_template('edit_leave_request.html', req=req, form=form)

    changed = (leave_type != req.leave_type or start_date != req.start_date
               or end_date != req.end_date or reason != req.reason)
    if not changed:
        flash('No changes to save.', 'info')
        return redirect(url_for('pending_leave_requests'))
    needs_rebuild = req.status == 'approved' and (
        leave_type != req.leave_type or start_date != req.start_date or end_date != req.end_date)
    if needs_rebuild and not req.user.is_leave_eligible:
        # Rebuilding would create new LeaveDays; history stays intact, reason-only edits still OK
        flash(f'Cannot change dates/type: {req.user.full_name} is no longer eligible for leaves.', 'error')
        return render_template('edit_leave_request.html', req=req, form=form)

    req.leave_type, req.start_date, req.end_date, req.reason = leave_type, start_date, end_date, reason
    prepend_admin_note(req, f'[EDITED by {current_user.full_name} on {datetime.now().strftime("%b %d, %Y %I:%M %p")}]')

    added = skipped = 0
    if needs_rebuild:
        LeaveDay.query.filter_by(request_id=req.id).delete()
        new_dates = leave_request_new_dates(req)   # skips days with other leave or attendance
        for d in new_dates:
            db.session.add(LeaveDay(
                user_id=req.user_id, date=d, leave_type=leave_type.upper(),
                note=reason, marked_by_id=current_user.id, request_id=req.id,
            ))
        added, skipped = len(new_dates), req.day_count - len(new_dates)
    elif req.status == 'approved':
        # Reason-only edit: keep the linked days' note in sync
        for ld in LeaveDay.query.filter_by(request_id=req.id).all():
            ld.note = reason
    db.session.commit()

    if needs_rebuild:
        msg = f'Leave request updated. Leave days rebuilt: {added} day(s)'
        msg += f', {skipped} skipped (already leave/attendance).' if skipped else '.'
        flash(msg, 'success')
        for year in sorted({start_date.year, end_date.year}):
            bal = get_leave_balance(req.user_id, year)
            if bal['total_used'] > bal['cap']:
                flash(f'{req.user.full_name} is now at {bal["total_used"]}/{bal["cap"]} for {year} (over cap).', 'warning')
    else:
        flash('Leave request updated.', 'success')
    return redirect(url_for('pending_leave_requests'))


# ---------- Attendance tickets (corrections) ----------

TICKET_TYPES = tuple(AttendanceTicket.TYPE_LABELS)
TICKET_MAX_AGE_DAYS = 30
TICKETS_NEEDING_TIME_IN = ('forgot_time_in', 'wrong_times')
TICKETS_NEEDING_TIME_OUT = ('forgot_time_out', 'wrong_times')


def attendance_on(user_id, d):
    """The user's (earliest) attendance record whose Time In falls on date `d`, or None."""
    return (Attendance.query.filter(
        Attendance.user_id == user_id,
        Attendance.datetime_in >= datetime.combine(d, datetime.min.time()),
        Attendance.datetime_in <= datetime.combine(d, datetime.max.time()),
    ).order_by(Attendance.datetime_in.asc()).first())


def _hours_between(start, end):
    return round((end - start).total_seconds() / 3600, 2)


def _fmt_time(dt):
    return dt.strftime('%I:%M %p')


@app.route('/tickets/submit', methods=['GET', 'POST'])
@login_required
def submit_ticket():
    today = date.today()
    min_date = today - timedelta(days=TICKET_MAX_AGE_DAYS)
    render = lambda form: render_template('submit_ticket.html', form=form,
                                          today=today, min_date=min_date)
    if request.method == 'GET':
        return render({})

    form = request.form
    ticket_type = form.get('ticket_type', '').strip()
    target_date_str = form.get('target_date', '').strip()
    time_in_str = form.get('proposed_time_in', '').strip()
    time_out_str = form.get('proposed_time_out', '').strip()
    proposed_task_report = form.get('proposed_task_report', '').strip()
    reason = form.get('reason', '').strip()

    errors = []
    if ticket_type not in TICKET_TYPES:
        errors.append('Invalid ticket type.')
    if not reason:
        errors.append('Reason is required.')

    target_date = None
    try:
        target_date = datetime.strptime(target_date_str, '%Y-%m-%d').date()
    except ValueError:
        errors.append('Please enter a valid date.')
    if target_date:
        if target_date > today:
            errors.append('Cannot submit tickets for future dates.')
        elif target_date < min_date:
            errors.append(f'Cannot submit tickets older than {TICKET_MAX_AGE_DAYS} days.')

    proposed_time_in = proposed_time_out = None
    if ticket_type in TICKETS_NEEDING_TIME_IN:
        if not time_in_str:
            errors.append('Proposed Time In is required for this ticket type.')
        else:
            try:
                proposed_time_in = datetime.strptime(time_in_str, '%H:%M').time()
            except ValueError:
                errors.append('Invalid Time In format.')
    if ticket_type in TICKETS_NEEDING_TIME_OUT:
        if not time_out_str:
            errors.append('Proposed Time Out is required for this ticket type.')
        else:
            try:
                proposed_time_out = datetime.strptime(time_out_str, '%H:%M').time()
            except ValueError:
                errors.append('Invalid Time Out format.')
    if ticket_type == 'wrong_times' and proposed_time_in and proposed_time_out \
            and proposed_time_out <= proposed_time_in:
        errors.append('Time Out must be after Time In.')
    if target_date == today:
        now_t = datetime.now().time()
        if any(t and t > now_t for t in (proposed_time_in, proposed_time_out)):
            errors.append('Proposed times for today cannot be later than the current time.')
    if ticket_type == 'missing_task' and not proposed_task_report:
        errors.append('Task Report text is required for this ticket type.')

    if not errors and AttendanceTicket.query.filter_by(
            user_id=current_user.id, ticket_type=ticket_type,
            target_date=target_date, status='pending').first():
        errors.append(f'You already have a pending "{AttendanceTicket.TYPE_LABELS[ticket_type]}" '
                      f'ticket for {target_date.strftime("%b %d, %Y")}.')

    if errors:
        for e in errors:
            flash(e, 'error')
        return render(form)

    db.session.add(AttendanceTicket(
        user_id=current_user.id,
        ticket_type=ticket_type,
        target_date=target_date,
        proposed_time_in=proposed_time_in,
        proposed_time_out=proposed_time_out,
        # Only keep the task text for the type that uses it (the field is hidden otherwise)
        proposed_task_report=(proposed_task_report or None) if ticket_type == 'missing_task' else None,
        reason=reason,
        status='pending',
    ))
    db.session.commit()
    flash('Ticket submitted. Awaiting admin review.', 'success')
    return redirect(url_for('my_tickets'))


@app.route('/tickets/my')
@login_required
def my_tickets():
    tickets = (AttendanceTicket.query.filter_by(user_id=current_user.id)
               .order_by(AttendanceTicket.created_at.desc()).all())
    return render_template('my_tickets.html', tickets=tickets)


@app.route('/tickets/<int:ticket_id>/cancel', methods=['POST'])
@login_required
def cancel_ticket(ticket_id):
    ticket = AttendanceTicket.query.get_or_404(ticket_id)
    if ticket.user_id != current_user.id:
        abort(403)
    if ticket.status != 'pending':
        flash('Only pending tickets can be cancelled.', 'error')
        return redirect(url_for('my_tickets'))
    ticket.status = 'cancelled'
    db.session.commit()
    flash('Ticket cancelled.', 'success')
    return redirect(url_for('my_tickets'))


@app.route('/tickets/pending')
@role_required('admin')
def pending_tickets():
    pending = (visible_tickets_query()
               .filter(AttendanceTicket.status == 'pending')
               .order_by(AttendanceTicket.created_at.asc()).all())
    # Current attendance for each ticket's day, so the reviewer sees what approval will change
    current_records = {t.id: attendance_on(t.user_id, t.target_date) for t in pending}
    recent = (visible_tickets_query()
              .filter(AttendanceTicket.status.in_(('approved', 'rejected', 'voided')))
              .order_by(AttendanceTicket.reviewed_at.desc()).limit(20).all())
    return render_template('pending_tickets.html', pending=pending,
                           current_records=current_records, recent=recent)


def _load_decidable_ticket(ticket_id, verb):
    """Shared guards for approve/reject. Returns (ticket, None) or (None, redirect_response)."""
    ticket = AttendanceTicket.query.get_or_404(ticket_id)
    get_visible_user_or_404(ticket.user_id)   # admins can't act on super-admin tickets
    back = redirect(url_for('pending_tickets'))
    if ticket.status != 'pending':
        flash(f'Only pending tickets can be {verb}.', 'error')
        return None, back
    if ticket.user_id == current_user.id and not current_user.is_super_admin:
        flash('You can’t decide your own ticket — another admin must review it.', 'error')
        return None, back
    return ticket, None


def apply_ticket_fix(ticket):
    """Apply an approved ticket's correction to Attendance (not committed).
    Returns (summary, None) on success or (None, error_message) if it can't be applied."""
    d = ticket.target_date
    existing = attendance_on(ticket.user_id, d)
    now = datetime.now()

    def touch(rec):
        rec.edited_at = now
        rec.edited_by_id = current_user.id

    def creation_blocker():
        if LeaveDay.query.filter_by(user_id=ticket.user_id, date=d).first():
            return f'{d.strftime("%b %d, %Y")} is marked as leave. Remove the leave first, then approve.'
        return None

    if ticket.ticket_type == 'forgot_time_in':
        time_in = datetime.combine(d, ticket.proposed_time_in)
        if existing:
            if existing.datetime_out and time_in >= existing.datetime_out:
                return None, (f'Proposed Time In ({_fmt_time(time_in)}) is not before the recorded '
                              f'Time Out ({_fmt_time(existing.datetime_out)}).')
            old = existing.datetime_in
            existing.datetime_in = time_in
            if existing.datetime_out:
                existing.total_hours = _hours_between(time_in, existing.datetime_out)
            touch(existing)
            return f'Time In changed from {_fmt_time(old)} to {_fmt_time(time_in)}', None
        # No record: this creates an open session the employee closes with their normal Time Out.
        # That only makes sense for today — a past day would stay open and hijack the next Time Out.
        if d < date.today():
            return None, (f'No attendance record exists for {d.strftime("%b %d, %Y")}, and a past day '
                          f'needs both times. Ask the employee to submit a "Wrong Time In/Out" ticket instead.')
        blocker = creation_blocker()
        if blocker:
            return None, blocker
        if Attendance.query.filter_by(user_id=ticket.user_id, datetime_out=None).first():
            return None, 'The employee already has an open session (timed in, not out). Resolve that first.'
        db.session.add(Attendance(
            user_id=ticket.user_id, datetime_in=time_in, day=time_in.strftime('%A'),
            task_report=ticket.reason, edited_at=now, edited_by_id=current_user.id,
        ))
        return f'Created attendance with Time In {_fmt_time(time_in)}', None

    if ticket.ticket_type == 'forgot_time_out':
        if not existing:
            return None, ('Cannot set Time Out: no attendance record exists for that day. '
                          'The employee should submit a "Wrong Time In/Out" ticket with both times.')
        time_out = datetime.combine(d, ticket.proposed_time_out)
        if time_out <= existing.datetime_in:
            return None, (f'Proposed Time Out ({_fmt_time(time_out)}) is not after the recorded '
                          f'Time In ({_fmt_time(existing.datetime_in)}).')
        old = existing.datetime_out
        existing.datetime_out = time_out
        existing.total_hours = _hours_between(existing.datetime_in, time_out)
        touch(existing)
        if old:
            return f'Time Out changed from {_fmt_time(old)} to {_fmt_time(time_out)}', None
        return f'Set Time Out to {_fmt_time(time_out)}', None

    if ticket.ticket_type == 'wrong_times':
        time_in = datetime.combine(d, ticket.proposed_time_in)
        time_out = datetime.combine(d, ticket.proposed_time_out)
        if existing:
            old_in, old_out = existing.datetime_in, existing.datetime_out
            existing.datetime_in, existing.datetime_out = time_in, time_out
            existing.total_hours = _hours_between(time_in, time_out)
            touch(existing)
            was = f'{_fmt_time(old_in)} – {_fmt_time(old_out) if old_out else "(no Time Out)"}'
            return f'Times changed from {was} to {_fmt_time(time_in)} – {_fmt_time(time_out)}', None
        blocker = creation_blocker()
        if blocker:
            return None, blocker
        db.session.add(Attendance(
            user_id=ticket.user_id, datetime_in=time_in, datetime_out=time_out,
            day=time_in.strftime('%A'), task_report=ticket.reason,
            total_hours=_hours_between(time_in, time_out),
            edited_at=now, edited_by_id=current_user.id,
        ))
        return f'Created attendance {_fmt_time(time_in)} – {_fmt_time(time_out)}', None

    if ticket.ticket_type == 'missing_task':
        if not existing:
            return None, 'Cannot set Task Report: no attendance record exists for that day.'
        existing.task_report = ticket.proposed_task_report
        touch(existing)
        return 'Updated Task Report', None

    # 'other': no automatic fix — the admin applies any change manually
    return 'Ticket acknowledged — admin should apply manual fix if needed', None


@app.route('/tickets/<int:ticket_id>/approve', methods=['POST'])
@role_required('admin')
def approve_ticket(ticket_id):
    ticket, resp = _load_decidable_ticket(ticket_id, 'approved')
    if resp:
        return resp
    summary, error = apply_ticket_fix(ticket)
    if error:
        db.session.rollback()
        flash(f'Not approved — {error}', 'error')
        return redirect(url_for('pending_tickets'))
    ticket.status = 'approved'
    ticket.reviewed_by_id = current_user.id
    ticket.reviewed_at = datetime.now()
    ticket.admin_note = request.form.get('admin_note', '').strip() or None
    ticket.applied_change_summary = summary
    db.session.commit()
    flash(f'Approved ticket from {ticket.user.full_name}. {summary}.', 'success')
    return redirect(url_for('pending_tickets'))


@app.route('/tickets/<int:ticket_id>/reject', methods=['POST'])
@role_required('admin')
def reject_ticket(ticket_id):
    ticket, resp = _load_decidable_ticket(ticket_id, 'rejected')
    if resp:
        return resp
    admin_note = request.form.get('admin_note', '').strip()
    if not admin_note:
        flash('Please provide a reason for rejecting this ticket.', 'error')
        return redirect(url_for('pending_tickets'))
    ticket.status = 'rejected'
    ticket.reviewed_by_id = current_user.id
    ticket.reviewed_at = datetime.now()
    ticket.admin_note = admin_note
    db.session.commit()
    flash(f'Rejected ticket from {ticket.user.full_name}.', 'success')
    return redirect(url_for('pending_tickets'))


@app.route('/tickets/<int:ticket_id>/void', methods=['POST'])
@role_required('admin')
def void_ticket(ticket_id):
    """Invalidate a ticket (keeps the record). Attendance changes from an approval are NOT reverted."""
    ticket = AttendanceTicket.query.get_or_404(ticket_id)
    get_visible_user_or_404(ticket.user_id)   # admins can't touch super-admin tickets
    if ticket.status in ('voided', 'cancelled'):
        flash(f'Ticket is already {ticket.status}.', 'error')
        return redirect(url_for('pending_tickets'))
    reason = request.form.get('admin_note', '').strip()
    if not reason:
        flash('Please provide a reason for voiding this ticket.', 'error')
        return redirect(url_for('pending_tickets'))
    was_approved = ticket.status == 'approved'
    prior = f' (was {ticket.status}' + (f' by {ticket.reviewer.full_name}' if ticket.reviewer else '') + ')'
    prepend_admin_note(ticket, f'[VOIDED by {current_user.full_name}{prior}]: {reason}')
    ticket.status = 'voided'
    ticket.reviewed_by_id = current_user.id
    ticket.reviewed_at = datetime.now()
    db.session.commit()
    flash(f'Voided ticket from {ticket.user.full_name}.', 'success')
    if was_approved:
        flash('The attendance change it applied was not reverted — edit the record manually if needed.', 'warning')
    return redirect(url_for('pending_tickets'))


@app.route('/tickets/<int:ticket_id>/delete', methods=['POST'])
@role_required('super-admin')
def delete_ticket(ticket_id):
    """Super-admin only: permanently delete a ticket. Applied attendance changes stay."""
    ticket = AttendanceTicket.query.get_or_404(ticket_id)
    name = ticket.user.full_name
    db.session.delete(ticket)
    db.session.commit()
    flash(f'Permanently deleted ticket from {name}.', 'success')
    return redirect(url_for('pending_tickets'))


# ---------- Admin: Attendance ----------

@app.route('/admin/dashboard')
@role_required('admin')
def admin_dashboard():
    first_employee = User.query.filter(User.role != 'super-admin').order_by(User.fname).first()
    if first_employee:
        return redirect(url_for('admin_employee_tracker',
                                employee_id=first_employee.id))
    return render_template('admin_dashboard_empty.html')


@app.route('/admin/employees/<int:employee_id>/tracker')
@role_required('admin')
def admin_employee_tracker(employee_id):
    employee = User.query.get_or_404(employee_id)
    # Super-admins don't track attendance, so they're hidden here for every viewer
    if employee.is_super_admin:
        abort(404)
    today = date.today()
    year = int(request.args.get('year', today.year))
    month = int(request.args.get('month', today.month))
    calendar = build_month_calendar(employee_id, year, month)
    all_employees = User.query.filter(User.role != 'super-admin').order_by(User.fname).all()
    return render_template(
        'admin_employee_tracker.html',
        employee=employee, all_employees=all_employees, calendar=calendar, today=today,
        leave_balance=get_leave_balance(employee.id, year),
        year=year, month=month, month_name=month_name[month],
        available_years=range(today.year - 2, today.year + 2),
    )


# ---------- Attendance Export ----------

EXPORT_STATUS_LABELS = {
    'present': 'Present', 'vl': 'VL', 'sl': 'SL',
    'absent': 'Absent', 'no_work': 'Weekend', 'future': 'Future',
}
EXPORT_COLUMNS = ['Date', 'Day', 'Status', 'Time In', 'Time Out', 'Hours', 'Task / Note']


def _export_year_month():
    try:
        year = int(request.args['year'])
        month = int(request.args['month'])
    except (KeyError, ValueError):
        abort(400, 'year and month query parameters are required integers.')
    if not 1 <= month <= 12:
        abort(400, 'month must be between 1 and 12.')
    return year, month


def build_attendance_export(employee, year, month):
    """Returns (header_rows, table_rows, summary_rows, sheet_title, filename_stem).
    Table rows hold raw values: hours is a float or None."""
    calendar = build_month_calendar(employee.id, year, month)

    header = [
        ('Employee', employee.full_name),
        ('Codename', f'@{employee.codename}' if employee.codename else '—'),
        ('Position', employee.job_position or '—'),
        ('Email', employee.email),
        ('Month', f'{month_name[month]} {year}'),
        ('Generated', datetime.now().strftime('%Y-%m-%d %H:%M:%S')),
    ]

    rows = []
    counts = {label: 0 for label in EXPORT_STATUS_LABELS.values()}
    total_hours = 0.0
    for day in calendar:
        status = EXPORT_STATUS_LABELS.get(day['status'], day['status'].upper())
        counts[status] = counts.get(status, 0) + 1
        time_in = time_out = ''
        hours = None
        note = ''

        sessions = day['attendances']
        if sessions:
            time_in = min(a.datetime_in for a in sessions).strftime('%I:%M %p')
            outs = [a.datetime_out for a in sessions if a.datetime_out]
            if outs:
                time_out = max(outs).strftime('%I:%M %p')
            logged = [a.total_hours for a in sessions if a.total_hours is not None]
            if logged:
                hours = sum(logged)
                total_hours += hours
            note = ' | '.join(a.task_report for a in sessions if a.task_report)
        elif day['leave'] and day['leave'].note:
            note = day['leave'].note

        rows.append([
            day['date'].strftime('%Y-%m-%d'), day['day_name'], status,
            time_in, time_out, hours, note,
        ])

    summary = [
        ('Total Present days', counts['Present']),
        ('Total Absent days', counts['Absent']),
        ('Total VL days', counts['VL']),
        ('Total SL days', counts['SL']),
        ('Total Weekend days', counts['Weekend']),
        ('Total Hours Worked', round(total_hours, 2)),
    ]

    sheet_title = f'{month_name[month]} {year}'
    stem = f'attendance_{employee.fname}_{employee.lname}_{year}_{month:02d}'
    stem = stem.lower().replace(' ', '_')
    return header, rows, summary, sheet_title, stem


@app.route('/admin/employees/<int:employee_id>/export/xlsx')
@role_required('admin')
def export_attendance_xlsx(employee_id):
    employee = get_visible_user_or_404(employee_id)
    year, month = _export_year_month()
    header, rows, summary, sheet_title, stem = build_attendance_export(employee, year, month)

    wb = Workbook()
    ws = wb.active
    ws.title = sheet_title
    bold = Font(bold=True)

    for label, value in header:
        ws.append([label, value])
        ws.cell(row=ws.max_row, column=1).font = bold
    ws.append([])

    ws.append(EXPORT_COLUMNS)
    table_header_row = ws.max_row
    header_fill = PatternFill('solid', fgColor='F1F5F9')
    header_border = Border(bottom=Side(style='thin', color='94A3B8'))
    for cell in ws[table_header_row]:
        cell.font = bold
        cell.fill = header_fill
        cell.border = header_border

    status_fills = {
        'Present': 'DCFCE7', 'VL': 'F3E8FF', 'SL': 'FEF3C7',
        'Absent': 'FEE2E2', 'Weekend': 'F1F5F9',
    }
    for row in rows:
        ws.append(row)
        r = ws.max_row
        color = status_fills.get(row[2])
        if color:
            ws.cell(row=r, column=3).fill = PatternFill('solid', fgColor=color)
        ws.cell(row=r, column=6).number_format = '0.00'

    ws.append([])
    for label, value in summary:
        ws.append([label, value])
        ws.cell(row=ws.max_row, column=1).font = bold
    ws.cell(row=ws.max_row, column=2).number_format = '0.00'

    # Column A also holds the header/summary labels, so it's wider than a date needs.
    widths = {'A': 20, 'B': 12, 'C': 10, 'D': 10, 'E': 10, 'F': 8, 'G': 50}
    for col, width in widths.items():
        ws.column_dimensions[col].width = width
    ws.freeze_panes = ws.cell(row=table_header_row + 1, column=1)

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return send_file(
        buf, as_attachment=True, download_name=f'{stem}.xlsx',
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )


@app.route('/admin/employees/<int:employee_id>/export/csv')
@role_required('admin')
def export_attendance_csv(employee_id):
    employee = get_visible_user_or_404(employee_id)
    year, month = _export_year_month()
    header, rows, summary, _, stem = build_attendance_export(employee, year, month)

    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerows(header)
    writer.writerow([])
    writer.writerow(EXPORT_COLUMNS)
    for row in rows:
        hours = row[5]
        writer.writerow(row[:5] + ['' if hours is None else f'{hours:.2f}'] + row[6:])
    writer.writerow([])
    writer.writerows(summary[:-1])
    label, total = summary[-1]
    writer.writerow([label, f'{total:.2f}'])

    buf = io.BytesIO(out.getvalue().encode('utf-8-sig'))
    return send_file(
        buf, as_attachment=True, download_name=f'{stem}.csv',
        mimetype='text/csv',
    )


@app.route('/admin/employees')
@role_required('admin')
def admin_employees():
    show_all = request.args.get('show_all', '') == '1'
    search = request.args.get('q', '').strip()
    query = visible_users_query()
    if not show_all:
        query = query.filter(User.employment_status == 'active')
    if search:
        like = f'%{search}%'
        query = query.filter(db.or_(
            User.fname.ilike(like),
            User.lname.ilike(like),
        ))
    employees = query.order_by(User.fname).all()
    return render_template('admin_employees.html',
                           employees=employees, show_all=show_all, search=search)


@app.route('/admin/leaves')
@role_required('admin')
def admin_leaves():
    """Yearly VL/SL usage vs. the cap for every tracked employee (super-admins don't track attendance)."""
    today = date.today()
    year = request.args.get('year', today.year, type=int)
    show_all = request.args.get('show_all', '') == '1'
    query = User.query.filter(User.role != 'super-admin')
    if not show_all:
        query = query.filter(User.employment_status == 'active')
    employees = query.order_by(User.fname).all()
    rows = [{'employee': e, 'balance': get_leave_balance(e.id, year)} for e in employees]
    return render_template(
        'admin_leaves.html', rows=rows, year=year, show_all=show_all,
        current_year=today.year, current_month=today.month,
        available_years=range(today.year - 2, today.year + 2),
        totals={
            'at_cap': sum(1 for r in rows if r['balance']['is_at_cap']),
            'vl': sum(r['balance']['vl_used'] for r in rows),
            'sl': sum(r['balance']['sl_used'] for r in rows),
        },
    )


@app.route('/admin/employees/new', methods=['GET', 'POST'])
@role_required('admin')
def admin_new_employee():
    if request.method == 'POST':
        username = request.form.get('username', '').strip()
        password = request.form.get('password', '')
        confirm_password = request.form.get('confirm_password', '')
        fname = request.form.get('fname', '').strip()
        mname = request.form.get('mname', '').strip().rstrip('.').upper()[:1] or None
        lname = request.form.get('lname', '').strip()
        role = request.form.get('role', '').strip()
        job_position = request.form.get('job_position', '').strip()
        birthdate_str = request.form.get('birthdate', '').strip()
        date_hired_str = request.form.get('date_hired', '').strip()
        monthly_salary_str = request.form.get('monthly_salary', '').strip()
        employee_type = request.form.get('employee_type', '').strip()
        codename = request.form.get('codename', '').strip() or None
        email = request.form.get('email', '').strip().lower()
        gender = request.form.get('gender', '').strip()
        daily_hours_str = request.form.get('daily_hours', '').strip()

        errors = []
        daily_hours, daily_hours_error = parse_daily_hours(daily_hours_str or '8')
        if daily_hours_error:
            errors.append(daily_hours_error)
        expected_time_in, expected_time_out, schedule_errors = parse_schedule(request.form)
        errors.extend(schedule_errors)
        if not all([username, password, fname, lname, role, job_position,
                    birthdate_str, date_hired_str, monthly_salary_str, employee_type,
                    email, gender]):
            errors.append('All fields are required.')
        errors.extend(validate_profile_fields(codename, email, gender))
        avatar_data, avatar_error = read_avatar_upload(request.files.get('profile_pic'))
        if avatar_error:
            errors.append(avatar_error)
        if role == 'super-admin' and not current_user.is_super_admin:
            errors.append('Access denied: only super-admin can assign super-admin role.')
        elif role not in assignable_roles(current_user):
            errors.append('Invalid role selected.')
        if employee_type and employee_type not in ('full-time', 'part-time', 'outsourced'):
            errors.append('Invalid employee type.')
        if len(password) < 6:
            errors.append('Password must be at least 6 characters.')
        if password != confirm_password:
            errors.append('Passwords do not match.')
        if User.query.filter_by(username=username).first():
            errors.append(f'Username "{username}" is already taken.')

        birthdate = None
        date_hired = None
        monthly_salary = None
        try:
            birthdate = datetime.strptime(birthdate_str, '%Y-%m-%d').date()
        except (ValueError, TypeError):
            if birthdate_str:
                errors.append('Invalid birthdate.')
        try:
            date_hired = datetime.strptime(date_hired_str, '%Y-%m-%d').date()
        except (ValueError, TypeError):
            if date_hired_str:
                errors.append('Invalid date hired.')
        try:
            monthly_salary = float(monthly_salary_str) if monthly_salary_str else None
            if monthly_salary is not None and monthly_salary < 0:
                errors.append('Salary must be a positive number.')
        except ValueError:
            errors.append('Invalid salary.')

        if errors:
            for e in errors:
                flash(e, 'error')
            return render_template('admin_new_employee.html',
                form_data={'username': username, 'fname': fname, 'mname': mname or '',
                           'lname': lname, 'role': role, 'job_position': job_position,
                           'birthdate': birthdate_str, 'date_hired': date_hired_str,
                           'monthly_salary': monthly_salary_str,
                           'employee_type': employee_type,
                           'daily_hours': daily_hours_str,
                           'expected_time_in': request.form.get('expected_time_in', '').strip(),
                           'expected_time_out': request.form.get('expected_time_out', '').strip(),
                           'codename': codename or '', 'email': email, 'gender': gender})

        new_user = User(
            username=username,
            password_hash=generate_password_hash(password, method='pbkdf2:sha256'),
            fname=fname, mname=mname, lname=lname, role=role,
            job_position=job_position,
            birthdate=birthdate, date_hired=date_hired,
            monthly_salary=monthly_salary,
            employee_type=employee_type,
            daily_hours=daily_hours,
            expected_time_in=expected_time_in,
            expected_time_out=expected_time_out,
            employment_status='active',
            codename=codename, email=email, gender=gender,
        )
        db.session.add(new_user)
        db.session.commit()
        if avatar_data:
            # Needs new_user.id for the filename, so save after the first commit
            save_avatar(new_user, avatar_data)
            db.session.commit()
        flash(f'User "{username}" created successfully.', 'success')
        return redirect(url_for('admin_employees'))
    return render_template('admin_new_employee.html', form_data={})


def tenure_label(start, today):
    """'2y 3m' / '4 years' / '5 months' / '12 days' by calendar months (not 365/30 approximations)."""
    if not start or start > today:
        return '—'
    months = (today.year - start.year) * 12 + (today.month - start.month) - (today.day < start.day)
    years, months = divmod(months, 12)
    if years and months:
        return f'{years}y {months}m'
    if years:
        return f'{years} year{"s" if years != 1 else ""}'
    if months:
        return f'{months} month{"s" if months != 1 else ""}'
    days = (today - start).days
    return f'{days} day{"s" if days != 1 else ""}'


@app.route('/admin/employees/<int:user_id>/view')
@role_required('admin')
def admin_employee_view(user_id):
    """Read-only HR profile. Admins get a 404 for super-admins (same rule as the rest of Team)."""
    user = get_visible_user_or_404(user_id)
    today = date.today()
    day_end = datetime.combine(today + timedelta(days=1), datetime.min.time())

    # Compensation — same rounding as payroll generation
    monthly = user.monthly_salary or 0
    daily_hours = user.daily_hours or 8
    daily_rate = round(monthly / PAYROLL_WORKDAYS_PER_MONTH, 2) if monthly else 0
    hourly_rate = round(daily_rate / daily_hours, 2) if daily_hours else 0

    # Attendance this month. Absent = past weekdays (since hire) with neither attendance nor VL/SL;
    # today is never counted absent, so the number doesn't jump before they clock in.
    month_start = today.replace(day=1)
    records = Attendance.query.filter(
        Attendance.user_id == user.id,
        Attendance.datetime_in >= datetime.combine(month_start, datetime.min.time()),
        Attendance.datetime_in < day_end).all()
    worked_dates = {a.datetime_in.date() for a in records}
    leave_dates = {row[0] for row in db.session.query(LeaveDay.date).filter(
        LeaveDay.user_id == user.id, LeaveDay.date >= month_start, LeaveDay.date <= today,
        func.upper(LeaveDay.leave_type).in_(PAID_LEAVE_TYPES))}
    first_day = max(month_start, user.date_hired) if user.date_hired else month_start
    weekdays = [first_day + timedelta(days=i) for i in range((today - first_day).days + 1)] if first_day <= today else []
    weekdays = [d for d in weekdays if d.weekday() < 5]
    attendance_summary = {
        'days_worked': len(worked_dates),
        'leave_days': len(leave_dates),
        'absent_days': len({d for d in weekdays if d < today} - worked_dates - leave_dates),
        'expected': len(weekdays),
        'total_hours': round(sum(a.total_hours or 0 for a in records if a.datetime_out), 2),
        'open_session': any(a.datetime_out is None for a in records),
    }

    leave_summary = get_leave_balance(user.id, today.year) if user.is_leave_eligible else None
    recent_leaves = (LeaveRequest.query.filter_by(user_id=user.id)
                     .order_by(LeaveRequest.created_at.desc()).limit(5).all())

    # OT — approved requests in the current cutoff (what payroll pays)
    cutoff_start, cutoff_end = current_cutoff(today)
    ot_reg, ot_rest = approved_ot_hours(user.id, cutoff_start, cutoff_end)
    ot_summary = {
        'cutoff_start': cutoff_start, 'cutoff_end': cutoff_end,
        'ot_reg': ot_reg, 'ot_rest': ot_rest, 'total_hours': ot_reg + ot_rest,
        'pending_count': OTRequest.query.filter_by(user_id=user.id, status='pending').count(),
        'estimated_pay': round(ot_reg * hourly_rate * 1.25 + ot_rest * hourly_rate * 1.69, 2),
    }
    recent_ot = OTRequest.query.filter_by(user_id=user.id).order_by(OTRequest.created_at.desc()).limit(5).all()

    since = datetime.combine(today - timedelta(days=30), datetime.min.time())
    ticket_summary = {
        'pending': AttendanceTicket.query.filter_by(user_id=user.id, status='pending').count(),
        'approved_30d': AttendanceTicket.query.filter(
            AttendanceTicket.user_id == user.id, AttendanceTicket.status == 'approved',
            AttendanceTicket.created_at >= since).count(),
        'recent': (AttendanceTicket.query.filter(AttendanceTicket.user_id == user.id,
                                                 AttendanceTicket.created_at >= since)
                   .order_by(AttendanceTicket.created_at.desc()).limit(5).all()),
    }

    recent_payroll = (PayrollEntry.query.join(PayrollRun, PayrollEntry.payroll_run_id == PayrollRun.id)
                      .filter(PayrollEntry.user_id == user.id)
                      .order_by(PayrollRun.cutoff_start.desc(), PayrollRun.id.desc()).limit(3).all())

    return render_template('admin_employee_view.html',
                           user=user, today=today, fmt_day=fmt_day,
                           tenure_text=tenure_label(user.date_hired, today),
                           monthly=monthly, daily_hours=daily_hours, daily_rate=daily_rate,
                           hourly_rate=hourly_rate, semi_monthly=round(monthly / 2, 2),
                           pay_model=PayrollEntry.pay_model_for(user.employee_type or 'full-time'),
                           attendance_summary=attendance_summary,
                           leave_summary=leave_summary, recent_leaves=recent_leaves,
                           ot_summary=ot_summary, recent_ot=recent_ot,
                           ticket_summary=ticket_summary, recent_payroll=recent_payroll)


@app.route('/admin/employees/<int:user_id>/edit', methods=['GET', 'POST'])
@role_required('admin')
def admin_edit_employee(user_id):
    emp = get_visible_user_or_404(user_id)
    # An admin editing a super-admin can't touch role, password or status:
    # a password reset would let them log in as the super-admin.
    protected = emp.is_super_admin and not current_user.is_super_admin

    if request.method == 'POST':
        codename = request.form.get('codename', '').strip() or None
        email = request.form.get('email', '').strip().lower()
        gender = request.form.get('gender', '').strip()
        new_role = request.form.get('role', emp.role)

        errors = []
        if new_role != emp.role:
            if protected:
                errors.append('Access denied: only super-admin can change a super-admin\'s role.')
            elif new_role == 'super-admin' and not current_user.is_super_admin:
                errors.append('Access denied: only super-admin can assign super-admin role')
            elif new_role not in assignable_roles(current_user):
                errors.append('Invalid role selected.')
            elif emp.is_super_admin and User.query.filter_by(role='super-admin').count() <= 1:
                errors.append('Cannot change the role of the last super-admin.')
        if protected and (request.form.get('new_password', '').strip()
                          or request.form.get('employment_status', emp.employment_status) != emp.employment_status):
            errors.append('Access denied: only super-admin can reset a super-admin\'s password or status.')
        if not email or not gender:
            errors.append('Email and gender are required.')
        daily_hours, daily_hours_error = parse_daily_hours(request.form.get('daily_hours') or str(emp.daily_hours or 8))
        if daily_hours_error:
            errors.append(daily_hours_error)
        expected_time_in, expected_time_out, schedule_errors = parse_schedule(request.form)
        errors.extend(schedule_errors)
        errors.extend(validate_profile_fields(codename, email, gender, exclude_user_id=emp.id))
        avatar_data, avatar_error = read_avatar_upload(request.files.get('profile_pic'))
        if avatar_error:
            errors.append(avatar_error)
        if errors:
            for e in errors:
                flash(e, 'error')
            return render_template('admin_edit_employee.html', emp=emp)

        emp.codename = codename
        emp.email = email
        emp.gender = gender

        emp.fname = request.form.get('fname', '').strip() or emp.fname
        emp.mname = (request.form.get('mname', '').strip().rstrip('.').upper()[:1] or None)
        emp.lname = request.form.get('lname', '').strip() or emp.lname
        emp.username = request.form.get('username', '').strip() or emp.username
        emp.role = new_role
        emp.job_position = request.form.get('job_position', '').strip() or emp.job_position
        emp.employee_type = request.form.get('employee_type', emp.employee_type)
        emp.daily_hours = daily_hours
        emp.expected_time_in, emp.expected_time_out = expected_time_in, expected_time_out

        birthdate_str = request.form.get('birthdate', '').strip()
        if birthdate_str:
            try:
                emp.birthdate = datetime.strptime(birthdate_str, '%Y-%m-%d').date()
            except ValueError:
                pass

        date_hired_str = request.form.get('date_hired', '').strip()
        if date_hired_str:
            try:
                emp.date_hired = datetime.strptime(date_hired_str, '%Y-%m-%d').date()
            except ValueError:
                pass

        salary_str = request.form.get('monthly_salary', '').strip()
        if salary_str:
            try:
                emp.monthly_salary = float(salary_str)
            except ValueError:
                pass

        new_status = request.form.get('employment_status', emp.employment_status)
        if new_status != emp.employment_status:
            if new_status in ('resigned', 'terminated'):
                resign_str = request.form.get('resignation_date', '').strip()
                if not resign_str:
                    flash('Resignation date is required for Resigned or Terminated status.', 'error')
                    return render_template('admin_edit_employee.html', emp=emp)
                try:
                    emp.resignation_date = datetime.strptime(resign_str, '%Y-%m-%d').date()
                except ValueError:
                    flash('Invalid resignation date.', 'error')
                    return render_template('admin_edit_employee.html', emp=emp)
            elif new_status == 'active':
                emp.resignation_date = None
            emp.employment_status = new_status

        new_password = request.form.get('new_password', '').strip()
        if new_password:
            if len(new_password) < 6:
                flash('Password must be at least 6 characters.', 'error')
                return render_template('admin_edit_employee.html', emp=emp)
            emp.password_hash = generate_password_hash(new_password, method='pbkdf2:sha256')
            flash('Password updated.', 'success')

        # Touch the disk last so an early return above can't orphan or delete files
        if avatar_data:
            save_avatar(emp, avatar_data)
        elif request.form.get('remove_avatar'):
            delete_avatar_file(emp.profile_pic)
            emp.profile_pic = None

        db.session.commit()
        flash(f'Profile for {emp.full_name} updated.', 'success')
        return redirect(url_for('admin_employees'))

    return render_template('admin_edit_employee.html', emp=emp)


@app.route('/admin/attendance/<int:record_id>/edit', methods=['GET', 'POST'])
@role_required('admin')
def admin_edit_attendance(record_id):
    record = Attendance.query.get_or_404(record_id)
    if record.user.is_super_admin:
        abort(404)
    # Cancel/Back return to the month the user came from (falls back to the record's month)
    back_url = url_for('admin_employee_tracker', employee_id=record.user_id,
                       year=request.args.get('year', type=int) or record.datetime_in.year,
                       month=request.args.get('month', type=int) or record.datetime_in.month)
    if request.method == 'POST':
        date_str = request.form.get('date', '').strip()
        time_in_str = request.form.get('time_in', '').strip()
        time_out_str = request.form.get('time_out', '').strip()
        task_report = request.form.get('task_report', '').strip()
        errors = []
        if not date_str or not time_in_str:
            errors.append('Date and Time In are required.')
        new_datetime_in = None
        new_datetime_out = None
        if not errors:
            try:
                new_datetime_in = datetime.strptime(
                    f'{date_str} {time_in_str}', '%Y-%m-%d %H:%M')
            except ValueError:
                errors.append('Invalid Date or Time In format.')
        if time_out_str and not errors:
            try:
                new_datetime_out = datetime.strptime(
                    f'{date_str} {time_out_str}', '%Y-%m-%d %H:%M')
                if new_datetime_out <= new_datetime_in:
                    errors.append('Time Out must be after Time In.')
            except ValueError:
                errors.append('Invalid Time Out format.')
        if errors:
            for e in errors:
                flash(e, 'error')
            return render_template('admin_edit_attendance.html', record=record, back_url=back_url)
        record.datetime_in = new_datetime_in
        record.day = new_datetime_in.strftime('%A')
        if new_datetime_out:
            record.datetime_out = new_datetime_out
            record.total_hours = round(
                (new_datetime_out - new_datetime_in).total_seconds() / 3600, 2)
        else:
            record.datetime_out = None
            record.total_hours = None
        record.task_report = task_report or None
        # OT hours are not editable here: they mirror approved OT requests (see sync_attendance_ot)
        record.actual_hours = parse_actual_hours(request.form)
        record.edited_at = datetime.now()
        record.edited_by_id = current_user.id
        db.session.commit()
        flash('Attendance record updated successfully.', 'success')
        return redirect(url_for('admin_employee_tracker', employee_id=record.user_id,
                                year=record.datetime_in.year, month=record.datetime_in.month))
    return render_template('admin_edit_attendance.html', record=record, back_url=back_url)


@app.route('/admin/employees/<int:employee_id>/attendance/add', methods=['GET', 'POST'])
@role_required('super-admin')
def admin_add_attendance(employee_id):
    employee = User.query.get_or_404(employee_id)
    if employee.is_super_admin:
        abort(404)

    date_str = request.args.get('date') if request.method == 'GET' else request.form.get('date')
    if not date_str:
        flash('Date is required.', 'error')
        return redirect(url_for('admin_employee_tracker', employee_id=employee_id))
    try:
        target_date = datetime.strptime(date_str, '%Y-%m-%d').date()
    except ValueError:
        flash('Invalid date.', 'error')
        return redirect(url_for('admin_employee_tracker', employee_id=employee_id))

    back = url_for('admin_employee_tracker', employee_id=employee_id,
                   year=target_date.year, month=target_date.month)
    if target_date > date.today():
        flash('Cannot add attendance for future dates.', 'error')
        return redirect(back)

    existing_attendance = Attendance.query.filter(
        Attendance.user_id == employee_id,
        Attendance.datetime_in >= datetime.combine(target_date, datetime.min.time()),
        Attendance.datetime_in <= datetime.combine(target_date, datetime.max.time()),
    ).first()
    if existing_attendance:
        flash(f'Attendance already exists for {target_date}. Use Edit instead.', 'error')
        return redirect(back)

    existing_leave = LeaveDay.query.filter_by(user_id=employee_id, date=target_date).first()
    if existing_leave:
        flash(f'Leave is marked for {target_date}. Remove the leave first, then add attendance.', 'error')
        return redirect(back)

    if request.method == 'POST':
        time_in_str = request.form.get('time_in', '').strip()
        time_out_str = request.form.get('time_out', '').strip()
        task_report = request.form.get('task_report', '').strip()
        errors = []
        if not time_in_str:
            errors.append('Time In is required.')
        new_datetime_in = None
        new_datetime_out = None
        if not errors:
            try:
                new_datetime_in = datetime.strptime(
                    f'{date_str} {time_in_str}', '%Y-%m-%d %H:%M')
            except ValueError:
                errors.append('Invalid Time In format.')
        if time_out_str and not errors:
            try:
                new_datetime_out = datetime.strptime(
                    f'{date_str} {time_out_str}', '%Y-%m-%d %H:%M')
                if new_datetime_out <= new_datetime_in:
                    errors.append('Time Out must be after Time In.')
            except ValueError:
                errors.append('Invalid Time Out format.')
        if errors:
            for e in errors:
                flash(e, 'error')
            return render_template('admin_add_attendance.html', employee=employee,
                                   target_date=target_date, date_str=date_str)

        new_record = Attendance(
            user_id=employee_id,
            datetime_in=new_datetime_in,
            datetime_out=new_datetime_out,
            day=new_datetime_in.strftime('%A'),
            task_report=task_report or None,
            actual_hours=parse_actual_hours(request.form),
            # Backfilled records carry the same audit trail as edits
            edited_at=datetime.now(),
            edited_by_id=current_user.id,
        )
        if new_datetime_out:
            new_record.total_hours = round(
                (new_datetime_out - new_datetime_in).total_seconds() / 3600, 2)
        db.session.add(new_record)
        db.session.flush()
        # Mirror any OT already approved for that date (e.g. rest-day OT approved before backfill)
        sync_attendance_ot(employee_id, target_date)
        db.session.commit()
        flash(f'Attendance added for {employee.full_name} on '
              f'{target_date.strftime("%B %d, %Y").replace(" 0", " ")}.', 'success')
        return redirect(back)

    return render_template('admin_add_attendance.html', employee=employee,
                           target_date=target_date, date_str=date_str)


@app.route('/admin/employees/<int:employee_id>/attendance/remove', methods=['POST'])
@role_required('super-admin')
def admin_remove_attendance(employee_id):
    employee = User.query.get_or_404(employee_id)
    if employee.is_super_admin:
        abort(404)

    date_str = request.form.get('date', '').strip()
    if not date_str:
        flash('Date is required.', 'error')
        return redirect(url_for('admin_employee_tracker', employee_id=employee_id))
    try:
        target_date = datetime.strptime(date_str, '%Y-%m-%d').date()
    except ValueError:
        flash('Invalid date.', 'error')
        return redirect(url_for('admin_employee_tracker', employee_id=employee_id))

    pretty_date = target_date.strftime('%B %d, %Y').replace(' 0', ' ')
    records = Attendance.query.filter(
        Attendance.user_id == employee_id,
        Attendance.datetime_in >= datetime.combine(target_date, datetime.min.time()),
        Attendance.datetime_in <= datetime.combine(target_date, datetime.max.time()),
    ).all()
    if not records:
        flash(f'No attendance record found for {pretty_date}.', 'error')
    else:
        for rec in records:
            db.session.delete(rec)
        db.session.commit()
        flash(f'Removed {len(records)} attendance record(s) for {employee.full_name} '
              f'on {pretty_date}.', 'success')
    return redirect(url_for('admin_employee_tracker', employee_id=employee_id,
                            year=target_date.year, month=target_date.month))


# ========== SALES MODULE ==========

@app.route('/sales')
@role_required('admin')
def sales_overview():
    today = date.today()
    month_start = date(today.year, today.month, 1)

    pipeline_value = db.session.query(func.sum(SalesLead.estimated_value)).filter(
        SalesLead.status.in_(('new', 'contacted', 'quoted'))
    ).scalar() or 0

    revenue_this_month = db.session.query(func.sum(SalesInvoice.amount)).filter(
        SalesInvoice.status == 'paid',
        SalesInvoice.paid_date >= month_start,
    ).scalar() or 0

    outstanding = db.session.query(func.sum(SalesInvoice.amount)).filter(
        SalesInvoice.status.in_(('sent', 'overdue'))
    ).scalar() or 0

    leads_won_month = SalesLead.query.filter(
        SalesLead.status == 'won',
        SalesLead.closed_at >= datetime.combine(month_start, datetime.min.time())
    ).count()

    recent_leads = SalesLead.query.order_by(SalesLead.created_at.desc()).limit(5).all()
    recent_invoices = SalesInvoice.query.order_by(SalesInvoice.issue_date.desc()).limit(5).all()

    return render_template(
        'sales_overview.html',
        pipeline_value=pipeline_value,
        revenue_this_month=revenue_this_month,
        outstanding=outstanding,
        leads_won_month=leads_won_month,
        recent_leads=recent_leads,
        recent_invoices=recent_invoices,
    )


# ----- Leads CRUD -----

@app.route('/sales/leads')
@role_required('admin')
def sales_leads():
    status_filter = request.args.get('status', '')
    query = SalesLead.query
    if status_filter:
        query = query.filter_by(status=status_filter)
    leads = query.order_by(SalesLead.created_at.desc()).all()
    return render_template('sales_leads.html', leads=leads, status_filter=status_filter)


@app.route('/sales/leads/new', methods=['GET', 'POST'])
@role_required('admin')
def sales_lead_new():
    if request.method == 'POST':
        lead = SalesLead(
            prospect_name=request.form.get('prospect_name', '').strip(),
            prospect_email=request.form.get('prospect_email', '').strip() or None,
            prospect_phone=request.form.get('prospect_phone', '').strip() or None,
            source=request.form.get('source', '').strip() or None,
            service_interest=request.form.get('service_interest', '').strip() or None,
            estimated_value=float(request.form.get('estimated_value') or 0) or None,
            status=request.form.get('status', 'new'),
            notes=request.form.get('notes', '').strip() or None,
        )
        followup = request.form.get('next_followup_date', '').strip()
        if followup:
            try:
                lead.next_followup_date = datetime.strptime(followup, '%Y-%m-%d').date()
            except ValueError:
                pass
        if not lead.prospect_name:
            flash('Prospect name is required.', 'error')
            return render_template('sales_lead_form.html', lead=lead, is_new=True)
        db.session.add(lead)
        db.session.commit()
        flash('Lead created.', 'success')
        return redirect(url_for('sales_leads'))
    return render_template('sales_lead_form.html', lead=None, is_new=True)


@app.route('/sales/leads/<int:lead_id>/edit', methods=['GET', 'POST'])
@role_required('admin')
def sales_lead_edit(lead_id):
    lead = SalesLead.query.get_or_404(lead_id)
    if request.method == 'POST':
        lead.prospect_name = request.form.get('prospect_name', '').strip()
        lead.prospect_email = request.form.get('prospect_email', '').strip() or None
        lead.prospect_phone = request.form.get('prospect_phone', '').strip() or None
        lead.source = request.form.get('source', '').strip() or None
        lead.service_interest = request.form.get('service_interest', '').strip() or None
        lead.estimated_value = float(request.form.get('estimated_value') or 0) or None
        new_status = request.form.get('status', 'new')
        if new_status in ('won', 'lost') and lead.status not in ('won', 'lost'):
            lead.closed_at = datetime.now()
        lead.status = new_status
        lead.notes = request.form.get('notes', '').strip() or None
        followup = request.form.get('next_followup_date', '').strip()
        if followup:
            try:
                lead.next_followup_date = datetime.strptime(followup, '%Y-%m-%d').date()
            except ValueError:
                lead.next_followup_date = None
        else:
            lead.next_followup_date = None
        db.session.commit()
        flash('Lead updated.', 'success')
        return redirect(url_for('sales_leads'))
    return render_template('sales_lead_form.html', lead=lead, is_new=False)


@app.route('/sales/leads/<int:lead_id>/delete', methods=['POST'])
@role_required('admin')
def sales_lead_delete(lead_id):
    lead = SalesLead.query.get_or_404(lead_id)
    db.session.delete(lead)
    db.session.commit()
    flash('Lead deleted.', 'success')
    return redirect(url_for('sales_leads'))


# ----- Invoices CRUD -----

@app.route('/sales/invoices')
@role_required('admin')
def sales_invoices():
    status_filter = request.args.get('status', '')
    query = SalesInvoice.query
    if status_filter:
        query = query.filter_by(status=status_filter)
    invoices = query.order_by(SalesInvoice.issue_date.desc()).all()
    return render_template('sales_invoices.html', invoices=invoices, status_filter=status_filter)


@app.route('/sales/invoices/new', methods=['GET', 'POST'])
@role_required('admin')
def sales_invoice_new():
    clients = Client.query.order_by(Client.name).all()
    if request.method == 'POST':
        client_id = int(request.form.get('client_id', 0) or 0)
        amount = float(request.form.get('amount') or 0)
        issue_date_str = request.form.get('issue_date', '').strip()
        if not client_id or amount <= 0 or not issue_date_str:
            flash('Client, amount, and issue date are required.', 'error')
            return render_template('sales_invoice_form.html',
                                   invoice=None, clients=clients, is_new=True)
        try:
            issue_dt = datetime.strptime(issue_date_str, '%Y-%m-%d').date()
        except ValueError:
            flash('Invalid issue date.', 'error')
            return render_template('sales_invoice_form.html',
                                   invoice=None, clients=clients, is_new=True)

        due_date_str = request.form.get('due_date', '').strip()
        due_dt = None
        if due_date_str:
            try:
                due_dt = datetime.strptime(due_date_str, '%Y-%m-%d').date()
            except ValueError:
                pass

        invoice = SalesInvoice(
            invoice_number=generate_invoice_number(),
            client_id=client_id,
            amount=amount,
            issue_date=issue_dt,
            due_date=due_dt,
            payment_method=request.form.get('payment_method', '').strip() or None,
            status=request.form.get('status', 'draft'),
            description=request.form.get('description', '').strip() or None,
            notes=request.form.get('notes', '').strip() or None,
        )
        db.session.add(invoice)
        db.session.commit()
        flash(f'Invoice {invoice.invoice_number} created.', 'success')
        return redirect(url_for('sales_invoices'))
    return render_template('sales_invoice_form.html',
                           invoice=None, clients=clients, is_new=True)


@app.route('/sales/invoices/<int:invoice_id>/edit', methods=['GET', 'POST'])
@role_required('admin')
def sales_invoice_edit(invoice_id):
    invoice = SalesInvoice.query.get_or_404(invoice_id)
    clients = Client.query.order_by(Client.name).all()
    if request.method == 'POST':
        invoice.client_id = int(request.form.get('client_id', invoice.client_id))
        invoice.amount = float(request.form.get('amount') or invoice.amount)
        issue_date_str = request.form.get('issue_date', '').strip()
        if issue_date_str:
            try:
                invoice.issue_date = datetime.strptime(issue_date_str, '%Y-%m-%d').date()
            except ValueError:
                pass
        due_date_str = request.form.get('due_date', '').strip()
        if due_date_str:
            try:
                invoice.due_date = datetime.strptime(due_date_str, '%Y-%m-%d').date()
            except ValueError:
                invoice.due_date = None
        else:
            invoice.due_date = None

        new_status = request.form.get('status', invoice.status)
        if new_status == 'paid' and invoice.status != 'paid':
            paid_date_str = request.form.get('paid_date', '').strip()
            if paid_date_str:
                try:
                    invoice.paid_date = datetime.strptime(paid_date_str, '%Y-%m-%d').date()
                except ValueError:
                    invoice.paid_date = date.today()
            else:
                invoice.paid_date = date.today()
        elif new_status != 'paid':
            invoice.paid_date = None
        invoice.status = new_status

        invoice.payment_method = request.form.get('payment_method', '').strip() or None
        invoice.description = request.form.get('description', '').strip() or None
        invoice.notes = request.form.get('notes', '').strip() or None

        db.session.commit()
        flash(f'Invoice {invoice.invoice_number} updated.', 'success')
        return redirect(url_for('sales_invoices'))
    return render_template('sales_invoice_form.html',
                           invoice=invoice, clients=clients, is_new=False)


@app.route('/sales/invoices/<int:invoice_id>/delete', methods=['POST'])
@role_required('admin')
def sales_invoice_delete(invoice_id):
    invoice = SalesInvoice.query.get_or_404(invoice_id)
    db.session.delete(invoice)
    db.session.commit()
    flash('Invoice deleted.', 'success')
    return redirect(url_for('sales_invoices'))


# ----- Clients CRUD -----

@app.route('/sales/clients')
@role_required('admin')
def sales_clients():
    clients = Client.query.order_by(Client.name).all()
    return render_template('sales_clients.html', clients=clients)


@app.route('/sales/clients/new', methods=['GET', 'POST'])
@role_required('admin')
def sales_client_new():
    if request.method == 'POST':
        name = request.form.get('name', '').strip()
        if not name:
            flash('Client name is required.', 'error')
            return render_template('sales_client_form.html', client=None, is_new=True)
        client = Client(
            name=name,
            client_type=request.form.get('client_type', 'author'),
            email=request.form.get('email', '').strip() or None,
            phone=request.form.get('phone', '').strip() or None,
            notes=request.form.get('notes', '').strip() or None,
        )
        db.session.add(client)
        db.session.commit()
        flash(f'Client "{client.name}" added.', 'success')
        return redirect(url_for('sales_clients'))
    return render_template('sales_client_form.html', client=None, is_new=True)


@app.route('/sales/clients/<int:client_id>/edit', methods=['GET', 'POST'])
@role_required('admin')
def sales_client_edit(client_id):
    client = Client.query.get_or_404(client_id)
    if request.method == 'POST':
        client.name = request.form.get('name', '').strip() or client.name
        client.client_type = request.form.get('client_type', client.client_type)
        client.email = request.form.get('email', '').strip() or None
        client.phone = request.form.get('phone', '').strip() or None
        client.notes = request.form.get('notes', '').strip() or None
        db.session.commit()
        flash('Client updated.', 'success')
        return redirect(url_for('sales_clients'))
    return render_template('sales_client_form.html', client=client, is_new=False)


@app.route('/sales/clients/<int:client_id>/delete', methods=['POST'])
@role_required('admin')
def sales_client_delete(client_id):
    client = Client.query.get_or_404(client_id)
    if client.invoices:
        flash(f'Cannot delete {client.name} — client has invoices.', 'error')
        return redirect(url_for('sales_clients'))
    db.session.delete(client)
    db.session.commit()
    flash('Client deleted.', 'success')
    return redirect(url_for('sales_clients'))


# ========== MAIN DASHBOARD ==========

@app.route('/dashboard')
@login_required
def dashboard():
    """Role-based home: HR/operations command center for admins, personal view for employees."""
    if current_user.is_admin_or_above:
        return _admin_dashboard()
    return _employee_dashboard()


def current_cutoff(d):
    """Semi-monthly cutoff containing `d`: 1-15 or 16-end of month."""
    if d.day <= 15:
        return d.replace(day=1), d.replace(day=15)
    return d.replace(day=16), d.replace(day=monthrange(d.year, d.month)[1])


def fmt_time(dt_or_t):
    return dt_or_t.strftime('%I:%M %p').lstrip('0')


def day_status(user, records, leave, d, now):
    """(status, detail) for one person's day: leave / working / done / upcoming / weekend / absent."""
    if leave:
        return 'leave', f'On {leave.leave_type.upper()}'
    if records:
        first_in = min(r.datetime_in for r in records)
        if any(r.datetime_out is None for r in records):
            return 'working', f'In at {fmt_time(first_in)}'
        return 'done', f'{fmt_time(first_in)} - {fmt_time(max(r.datetime_out for r in records))}'
    if d.weekday() >= 5:
        return 'weekend', 'Weekend'
    if user.expected_time_in and now.time() < user.expected_time_in:
        return 'upcoming', f'Starts {fmt_time(user.expected_time_in)}'
    return 'absent', 'Not clocked in'


def _admin_dashboard():
    today = date.today()
    now = datetime.now()
    day_start = datetime.combine(today, datetime.min.time())
    day_end = day_start + timedelta(days=1)

    # Team = active admins + employees. Super-admins are never part of the HR team view
    # (admins can't see them anywhere; super-admins aren't payroll subjects).
    team = (User.query.filter(User.role.in_(['admin', 'employee']), User.employment_status == 'active')
            .order_by(User.fname, User.lname).all())
    team_ids = [u.id for u in team]

    # --- Snapshot ---
    today_records = (Attendance.query.filter(Attendance.user_id.in_(team_ids),
                                             Attendance.datetime_in >= day_start,
                                             Attendance.datetime_in < day_end).all()) if team_ids else []
    records_by_user = {}
    for a in today_records:
        records_by_user.setdefault(a.user_id, []).append(a)
    leaves_today = {l.user_id: l for l in LeaveDay.query.filter(LeaveDay.date == today,
                                                                 LeaveDay.user_id.in_(team_ids)).all()} if team_ids else {}

    leave_pending = visible_leave_requests_query().filter(LeaveRequest.status == 'pending')
    ticket_pending = visible_tickets_query().filter(AttendanceTicket.status == 'pending')
    ot_pending = visible_ot_requests_query().filter(OTRequest.status == 'pending')
    leave_pending_count, ticket_pending_count, ot_pending_count = (
        leave_pending.count(), ticket_pending.count(), ot_pending.count())

    # Pending preview: newest 5 across all three queues
    pending_preview = []
    for lr in leave_pending.order_by(LeaveRequest.created_at.desc()).limit(5):
        pending_preview.append({'type': 'Leave', 'icon': 'fa-calendar-days', 'color': 'blue', 'created': lr.created_at,
                                'employee': lr.user.full_name,
                                'detail': f'{lr.leave_type.upper()} · {lr.date_range_label}',
                                'url': url_for('pending_leave_requests')})
    for tk in ticket_pending.order_by(AttendanceTicket.created_at.desc()).limit(5):
        pending_preview.append({'type': 'Ticket', 'icon': 'fa-ticket', 'color': 'amber', 'created': tk.created_at,
                                'employee': tk.user.full_name,
                                'detail': f'{tk.type_label} on {fmt_day(tk.target_date, with_year=False)}',
                                'url': url_for('pending_tickets')})
    for ot in ot_pending.order_by(OTRequest.created_at.desc()).limit(5):
        pending_preview.append({'type': 'OT', 'icon': 'fa-business-time', 'color': 'purple', 'created': ot.created_at,
                                'employee': ot.user.full_name,
                                'detail': f'{ot.hours_requested:g} hrs {ot.ot_type_short} on {fmt_day(ot.ot_date, with_year=False)}',
                                'url': url_for('pending_ot_requests')})
    pending_preview.sort(key=lambda p: p['created'] or datetime.min, reverse=True)
    pending_preview = pending_preview[:5]

    # --- Today's attendance ---
    employees_today = []
    for emp in team:
        status, detail = day_status(emp, records_by_user.get(emp.id, []), leaves_today.get(emp.id), today, now)
        employees_today.append({'name': emp.full_name, 'schedule': emp.schedule_display,
                                'status': status, 'detail': detail})

    # --- Current cutoff payroll ---
    cutoff_start, cutoff_end = current_cutoff(today)
    run = (PayrollRun.query.filter_by(cutoff_start=cutoff_start, cutoff_end=cutoff_end)
           .order_by(PayrollRun.id.desc()).first())
    payroll_preview = {'cutoff_start': cutoff_start, 'cutoff_end': cutoff_end, 'exists': run is not None,
                       'run_id': run.id if run else None, 'run_status': run.status if run else None}
    if run:
        payroll_preview.update(est_gross=run.total_gross or 0, est_deductions=run.total_deductions or 0,
                               est_net=run.total_net or 0, employee_count=run.employee_count or 0)
    else:
        # base pay only: fixed salary / 2, pay-per-hour = hours so far x rate
        base = round(sum(estimated_base_pay(e, cutoff_start, cutoff_end)[0] for e in team), 2)
        payroll_preview.update(est_gross=base, est_deductions=0, est_net=base, employee_count=len(team))

    # --- Chart: people present per weekday this month ---
    month_start = today.replace(day=1)
    weekdays = [month_start + timedelta(days=i) for i in range((today - month_start).days + 1)]
    weekdays = [d for d in weekdays if d.weekday() < 5]
    present_by_day = {d: set() for d in weekdays}
    if team_ids:
        for uid, dt_in in db.session.query(Attendance.user_id, Attendance.datetime_in).filter(
                Attendance.user_id.in_(team_ids), Attendance.datetime_in >= datetime.combine(month_start, datetime.min.time()),
                Attendance.datetime_in < day_end):
            if dt_in.date() in present_by_day:
                present_by_day[dt_in.date()].add(uid)
    attendance_chart = {'labels': [fmt_day(d, with_year=False) for d in weekdays],
                        'data': [len(present_by_day[d]) for d in weekdays], 'team_size': len(team)}

    # --- Chart: leave usage this year (leave-eligible only) ---
    eligible = [e for e in team if e.is_leave_eligible]
    balances = [get_leave_balance(e.id, today.year) for e in eligible]
    leave_chart = {'labels': [e.fname for e in eligible],
                   'used': [b['total_used'] for b in balances],
                   'cap': LEAVE_CAP_PER_YEAR}

    # --- Team schedules ---
    team_schedules = [{'name': e.full_name, 'employee_type': e.employee_type or '—',
                       'daily_hours': e.daily_hours, 'schedule': e.schedule_display} for e in team]

    # --- Recent activity (decisions + payroll), privacy-filtered by the visible_* queries ---
    activity = []
    for pr in PayrollRun.query.order_by(PayrollRun.id.desc()).limit(5):
        verb, ts = {'paid': ('marked PAID', pr.paid_at), 'finalized': ('FINALIZED', pr.finalized_at)}.get(
            pr.status, ('created (draft)', pr.created_at))
        activity.append({'timestamp': ts or pr.created_at, 'icon': 'fa-money-check-dollar',
                         'color': {'paid': 'green', 'finalized': 'blue'}.get(pr.status, 'slate'),
                         'text': f'Payroll {pr.title.replace("Payroll: ", "")} {verb}'})
    decision_colors = {'approved': 'green', 'rejected': 'red', 'voided': 'orange'}
    decided = ('approved', 'rejected', 'voided')
    for lr in (visible_leave_requests_query().filter(LeaveRequest.status.in_(decided), LeaveRequest.approved_at.isnot(None))
               .order_by(LeaveRequest.approved_at.desc()).limit(5)):
        activity.append({'timestamp': lr.approved_at, 'icon': 'fa-calendar-check', 'color': decision_colors[lr.status],
                         'text': f"{lr.user.full_name}'s leave ({lr.leave_type.upper()} {lr.date_range_label}) {lr.status.upper()}"})
    for ot in (visible_ot_requests_query().filter(OTRequest.status.in_(decided), OTRequest.reviewed_at.isnot(None))
               .order_by(OTRequest.reviewed_at.desc()).limit(5)):
        activity.append({'timestamp': ot.reviewed_at, 'icon': 'fa-business-time', 'color': decision_colors[ot.status],
                         'text': f"{ot.user.full_name}'s OT ({ot.hours_requested:g} hrs, {fmt_day(ot.ot_date, with_year=False)}) {ot.status.upper()}"})
    for tk in (visible_tickets_query().filter(AttendanceTicket.status.in_(decided), AttendanceTicket.reviewed_at.isnot(None))
               .order_by(AttendanceTicket.reviewed_at.desc()).limit(5)):
        activity.append({'timestamp': tk.reviewed_at, 'icon': 'fa-ticket', 'color': decision_colors[tk.status],
                         'text': f"{tk.user.full_name}'s attendance ticket ({tk.type_label}) {tk.status.upper()}"})
    activity.sort(key=lambda a: a['timestamp'] or datetime.min, reverse=True)
    activity = activity[:10]

    # --- Business quick links ---
    business_quick = {
        'revenue_mtd': db.session.query(func.coalesce(func.sum(SalesInvoice.amount), 0)).filter(
            SalesInvoice.status == 'paid', SalesInvoice.paid_date >= month_start,
            SalesInvoice.paid_date <= today).scalar(),
        'active_projects': Project.query.filter_by(status='ongoing').count(),
        'open_invoices': SalesInvoice.query.filter(SalesInvoice.status.in_(('sent', 'overdue'))).count(),
    }

    return render_template('dashboard_admin.html',
                           today=today, fmt_day=fmt_day,
                           active_team_count=len(team),
                           present_count=len(records_by_user),
                           on_leave_today=len(leaves_today),
                           total_pending=leave_pending_count + ticket_pending_count + ot_pending_count,
                           leave_pending_count=leave_pending_count,
                           ticket_pending_count=ticket_pending_count,
                           ot_pending_count=ot_pending_count,
                           pending_preview=pending_preview,
                           employees_today=employees_today,
                           payroll_preview=payroll_preview,
                           attendance_chart=attendance_chart,
                           leave_chart=leave_chart,
                           team_schedules=team_schedules,
                           activity=activity,
                           business_quick=business_quick)


def _employee_dashboard():
    today = date.today()
    now = datetime.now()
    me = current_user
    day_start = datetime.combine(today, datetime.min.time())

    records_today = Attendance.query.filter(Attendance.user_id == me.id, Attendance.datetime_in >= day_start,
                                            Attendance.datetime_in < day_start + timedelta(days=1)).all()
    leave_today = LeaveDay.query.filter_by(user_id=me.id, date=today).first()
    status, detail = day_status(me, records_today, leave_today, today, now)
    today_status = {'working': f'Clocked in at {detail[6:]}', 'done': f'Worked {detail}'}.get(status, detail)

    month_start = today.replace(day=1)
    worked_dates = {dt_in.date() for (dt_in,) in db.session.query(Attendance.datetime_in).filter(
        Attendance.user_id == me.id, Attendance.datetime_in >= datetime.combine(month_start, datetime.min.time()),
        Attendance.datetime_in < day_start + timedelta(days=1))}

    my_leave_data = get_leave_balance(me.id, today.year) if me.is_leave_eligible else None

    # OT = approved OT requests in the current cutoff (what payroll pays)
    cutoff_start, cutoff_end = current_cutoff(today)
    ot_reg, ot_rest = approved_ot_hours(me.id, cutoff_start, cutoff_end)
    ot_pending_hours = (db.session.query(func.coalesce(func.sum(OTRequest.hours_requested), 0))
                        .filter(OTRequest.user_id == me.id, OTRequest.status == 'pending',
                                OTRequest.ot_date >= cutoff_start, OTRequest.ot_date <= cutoff_end).scalar())
    rate = me.hourly_rate
    my_ot_pay = round(ot_reg * rate * 1.25 + ot_rest * rate * 1.69, 2)
    my_base, my_hourly, my_hours = estimated_base_pay(me, cutoff_start, cutoff_end)

    my_recent = []
    for lr in LeaveRequest.query.filter_by(user_id=me.id).order_by(LeaveRequest.created_at.desc()).limit(5):
        my_recent.append({'icon': 'fa-calendar-days', 'color': 'blue', 'timestamp': lr.created_at,
                          'status': lr.status, 'badge': lr.status_badge_class,
                          'text': f'Leave · {lr.leave_type.upper()} {lr.date_range_label}'})
    for ot in OTRequest.query.filter_by(user_id=me.id).order_by(OTRequest.created_at.desc()).limit(5):
        my_recent.append({'icon': 'fa-business-time', 'color': 'purple', 'timestamp': ot.created_at,
                          'status': ot.status, 'badge': ot.status_badge_class,
                          'text': f'OT · {ot.hours_requested:g} hrs {ot.ot_type_short} on {fmt_day(ot.ot_date, with_year=False)}'})
    for tk in AttendanceTicket.query.filter_by(user_id=me.id).order_by(AttendanceTicket.created_at.desc()).limit(5):
        my_recent.append({'icon': 'fa-ticket', 'color': 'amber', 'timestamp': tk.created_at,
                          'status': tk.status, 'badge': tk.status_badge_class,
                          'text': f'Ticket · {tk.type_label} on {fmt_day(tk.target_date, with_year=False)}'})
    my_recent.sort(key=lambda a: a['timestamp'] or datetime.min, reverse=True)

    return render_template('dashboard_employee.html',
                           today=today, fmt_day=fmt_day, today_status=today_status, today_state=status,
                           my_attendance_count=len(worked_dates),
                           my_leave_data=my_leave_data,
                           my_ot_hours=ot_reg + ot_rest, my_ot_pending=float(ot_pending_hours),
                           my_ot_pay=my_ot_pay, my_base=my_base, my_estimate=round(my_base + my_ot_pay, 2),
                           my_hourly=my_hourly, my_hours=my_hours, my_rate=me.hourly_rate,
                           cutoff_start=cutoff_start, cutoff_end=cutoff_end,
                           my_recent=my_recent[:5])


@app.route('/dashboard/business')
@role_required('admin')
def business_dashboard():
    """The previous sales/projects analytics dashboard (unchanged), linked from the Business row."""
    today = date.today()
    month_start = date(today.year, today.month, 1)
    last_month_start = (month_start - timedelta(days=1)).replace(day=1)

    revenue_this_month = db.session.query(func.sum(SalesInvoice.amount)).filter(
        SalesInvoice.status == 'paid',
        SalesInvoice.paid_date >= month_start,
    ).scalar() or 0

    revenue_last_month = db.session.query(func.sum(SalesInvoice.amount)).filter(
        SalesInvoice.status == 'paid',
        SalesInvoice.paid_date >= last_month_start,
        SalesInvoice.paid_date < month_start,
    ).scalar() or 0

    pipeline_value = db.session.query(func.sum(SalesLead.estimated_value)).filter(
        SalesLead.status.in_(('new', 'contacted', 'quoted'))
    ).scalar() or 0

    outstanding = db.session.query(func.sum(SalesInvoice.amount)).filter(
        SalesInvoice.status.in_(('sent', 'overdue'))
    ).scalar() or 0

    active_clients = Client.query.count()

    leads_won_month = SalesLead.query.filter(
        SalesLead.status == 'won',
        SalesLead.closed_at >= datetime.combine(month_start, datetime.min.time())
    ).count()

    open_leads = SalesLead.query.filter(
        SalesLead.status.in_(('new', 'contacted', 'quoted'))
    ).count()

    projects_total = Project.query.count()
    projects_ongoing = Project.query.filter_by(status='ongoing').count()
    projects_completed = Project.query.filter_by(status='completed').count()
    projects_delivered_month = Project.query.filter(
        Project.delivered_date >= month_start
    ).count()

    recent_delivered = Project.query.filter(
        Project.delivered_date >= today - timedelta(days=90),
        Project.tat_days != None,
    ).all()
    avg_tat = (sum(p.tat_days for p in recent_delivered) / len(recent_delivered)
               if recent_delivered else 0)

    revenue_trend_labels = []
    revenue_trend_data = []
    for i in range(5, -1, -1):
        m = (month_start - timedelta(days=i * 30)).replace(day=1)
        next_m = (m + timedelta(days=32)).replace(day=1)
        rev = db.session.query(func.sum(SalesInvoice.amount)).filter(
            SalesInvoice.status == 'paid',
            SalesInvoice.paid_date >= m,
            SalesInvoice.paid_date < next_m,
        ).scalar() or 0
        revenue_trend_labels.append(m.strftime('%b %Y'))
        revenue_trend_data.append(float(rev))

    funnel_data = {
        'new': SalesLead.query.filter_by(status='new').count(),
        'contacted': SalesLead.query.filter_by(status='contacted').count(),
        'quoted': SalesLead.query.filter_by(status='quoted').count(),
        'won': SalesLead.query.filter_by(status='won').count(),
        'lost': SalesLead.query.filter_by(status='lost').count(),
    }

    invoice_status = {
        'draft': SalesInvoice.query.filter_by(status='draft').count(),
        'sent': SalesInvoice.query.filter_by(status='sent').count(),
        'paid': SalesInvoice.query.filter_by(status='paid').count(),
        'overdue': SalesInvoice.query.filter_by(status='overdue').count(),
        'void': SalesInvoice.query.filter_by(status='void').count(),
    }

    sources_query = db.session.query(
        SalesLead.source, func.count(SalesLead.id)
    ).group_by(SalesLead.source).all()
    sources_data = {s or 'Unknown': c for s, c in sources_query}

    top_clients_query = db.session.query(
        Client.name, func.sum(SalesInvoice.amount)
    ).join(SalesInvoice, SalesInvoice.client_id == Client.id).filter(
        SalesInvoice.status == 'paid'
    ).group_by(Client.name).order_by(func.sum(SalesInvoice.amount).desc()).limit(5).all()
    top_clients_labels = [name for name, _ in top_clients_query]
    top_clients_data = [float(amt) for _, amt in top_clients_query]

    # Group by rank so legacy Bronze/Silver/Gold merge with Essential/Advanced/Elite
    tier_query = db.session.query(
        Project.tier_rank, func.count(Project.id)
    ).group_by(Project.tier_rank).order_by(Project.tier_rank.asc().nulls_last()).all()
    tier_labels = {1: '🥉 Essential', 2: '🥈 Advanced', 3: '🥇 Elite'}
    # Lists, not a dict: tojson sorts dict keys, which would scramble the rank order
    tier_data = {'labels': [tier_labels.get(r, 'No tier') for r, _ in tier_query],
                 'counts': [c for _, c in tier_query]}

    workload_query = db.session.query(
        User.fname, func.count(Project.id)
    ).join(Project, Project.assigned_developer_id == User.id).filter(
        Project.status == 'ongoing'
    )
    if not current_user.is_super_admin:
        workload_query = workload_query.filter(User.role != 'super-admin')
    workload_query = workload_query.group_by(User.fname).all()
    workload_labels = [name for name, _ in workload_query]
    workload_data = [count for _, count in workload_query]

    recent_leads = SalesLead.query.order_by(SalesLead.created_at.desc()).limit(5).all()
    recent_invoices = SalesInvoice.query.order_by(SalesInvoice.issue_date.desc()).limit(5).all()
    recent_projects = Project.query.order_by(Project.created_at.desc()).limit(5).all()

    upcoming_followups = SalesLead.query.filter(
        SalesLead.next_followup_date != None,
        SalesLead.next_followup_date >= today,
        SalesLead.next_followup_date <= today + timedelta(days=7),
        SalesLead.status.in_(('new', 'contacted', 'quoted')),
    ).order_by(SalesLead.next_followup_date).all()

    return render_template(
        'dashboard.html',
        revenue_this_month=revenue_this_month,
        revenue_last_month=revenue_last_month,
        pipeline_value=pipeline_value,
        outstanding=outstanding,
        active_clients=active_clients,
        leads_won_month=leads_won_month,
        open_leads=open_leads,
        projects_total=projects_total,
        projects_ongoing=projects_ongoing,
        projects_completed=projects_completed,
        projects_delivered_month=projects_delivered_month,
        avg_tat=avg_tat,
        revenue_trend_labels=revenue_trend_labels,
        revenue_trend_data=revenue_trend_data,
        funnel_data=funnel_data,
        invoice_status=invoice_status,
        sources_data=sources_data,
        top_clients_labels=top_clients_labels,
        top_clients_data=top_clients_data,
        tier_data=tier_data,
        workload_labels=workload_labels,
        workload_data=workload_data,
        recent_leads=recent_leads,
        recent_invoices=recent_invoices,
        recent_projects=recent_projects,
        upcoming_followups=upcoming_followups,
        current_month_name=today.strftime('%B %Y'),
    )


# ========== WEBSITE PROJECTS MODULE ==========

@app.route('/projects')
@role_required('admin')
def projects_list():
    status_filter = request.args.get('status', '')
    tier_filter = request.args.get('tier', '')
    dev_filter = request.args.get('dev', '')
    search = request.args.get('q', '').strip()

    query = Project.query.join(Client, Project.client_id == Client.id)

    if status_filter:
        query = query.filter(Project.status == status_filter)
    if tier_filter:
        # Filter by rank so 'Essential' also matches legacy 'Bronze' rows (and vice versa)
        query = query.filter(Project.tier_rank == TIER_RANK.get(tier_filter))
    if dev_filter:
        query = query.filter(
            Project.assigned_developer_id == get_visible_user_or_404(int(dev_filter)).id)
    if search:
        like = f'%{search}%'
        query = query.filter(db.or_(
            Client.name.ilike(like),
            Project.domain.ilike(like),
        ))

    projects = query.order_by(Project.created_at.desc()).all()
    all_devs = visible_users_query().order_by(User.fname).all()

    return render_template(
        'projects_list.html',
        projects=projects, all_devs=all_devs,
        status_filter=status_filter, tier_filter=tier_filter,
        dev_filter=dev_filter, search=search,
    )


def parse_project_urls(form):
    """Drive/Form URLs are optional: blank -> None; if given, must be http(s)."""
    urls, errors = {}, []
    for key, label in (('drive_url', 'Drive URL'), ('form_url', 'Form URL')):
        value = form.get(key, '').strip() or None
        if value and not value.lower().startswith(('http://', 'https://')):
            errors.append(f'{label} must start with http:// or https://')
        urls[key] = value
    return urls, errors


@app.route('/projects/new', methods=['GET', 'POST'])
@role_required('admin')
def project_new():
    clients = Client.query.order_by(Client.name).all()
    devs = visible_users_query().order_by(User.fname).all()
    if request.method == 'POST':
        client_id = int(request.form.get('client_id', 0) or 0)
        if not client_id:
            flash('Client is required.', 'error')
            return render_template('project_form.html',
                                   project=None, clients=clients, devs=devs, is_new=True)

        tier = request.form.get('package_tier', '').strip() or None
        urls, url_errors = parse_project_urls(request.form)
        project = Project(
            client_id=client_id,
            domain=request.form.get('domain', '').strip().lower() or None,
            service_type=request.form.get('service_type', 'website'),
            package_tier=tier,
            tier_rank=TIER_RANK.get(tier),
            status=request.form.get('status', 'lead'),
            notes=request.form.get('notes', '').strip() or None,
            **urls,
        )
        dev_id = request.form.get('assigned_developer_id', '').strip()
        if dev_id:
            project.assigned_developer_id = get_visible_user_or_404(int(dev_id)).id

        start_str = request.form.get('start_date', '').strip()
        if start_str:
            try:
                project.start_date = datetime.strptime(start_str, '%Y-%m-%d').date()
                project.created_month = project.start_date.month
                project.created_year = project.start_date.year
            except ValueError:
                pass

        delivered_str = request.form.get('delivered_date', '').strip()
        if delivered_str:
            try:
                project.delivered_date = datetime.strptime(delivered_str, '%Y-%m-%d').date()
                if project.start_date:
                    project.tat_days = (project.delivered_date - project.start_date).days
            except ValueError:
                pass

        if url_errors:
            # Re-render with the unsaved project so the user's input is kept
            for e in url_errors:
                flash(e, 'error')
            return render_template('project_form.html',
                                   project=project, clients=clients, devs=devs, is_new=True)

        db.session.add(project)
        db.session.commit()

        db.session.add(ProjectStatusHistory(
            project_id=project.id, from_status=None,
            to_status=project.status, changed_by_id=current_user.id,
            note='Project created',
        ))
        db.session.commit()

        flash('Project created.', 'success')
        return redirect(url_for('projects_list'))
    return render_template('project_form.html',
                           project=None, clients=clients, devs=devs, is_new=True)


@app.route('/projects/<int:project_id>/edit', methods=['GET', 'POST'])
@role_required('admin')
def project_edit(project_id):
    project = Project.query.get_or_404(project_id)
    clients = Client.query.order_by(Client.name).all()
    devs = visible_users_query().order_by(User.fname).all()

    if request.method == 'POST':
        old_status = project.status

        project.client_id = int(request.form.get('client_id', project.client_id))
        project.domain = request.form.get('domain', '').strip().lower() or None
        project.service_type = request.form.get('service_type', project.service_type)

        tier = request.form.get('package_tier', '').strip() or None
        project.package_tier = tier
        project.tier_rank = TIER_RANK.get(tier)

        project.status = request.form.get('status', project.status)

        dev_id = request.form.get('assigned_developer_id', '').strip()
        if dev_id:
            project.assigned_developer_id = get_visible_user_or_404(int(dev_id)).id
        elif not (project.assigned_developer and not can_view_user(project.assigned_developer)):
            # A hidden super-admin assignee isn't in the admin's dropdown, so a blank
            # submission means "unchanged", not "unassign".
            project.assigned_developer_id = None

        urls, url_errors = parse_project_urls(request.form)
        project.drive_url, project.form_url = urls['drive_url'], urls['form_url']
        project.notes = request.form.get('notes', '').strip() or None

        start_str = request.form.get('start_date', '').strip()
        if start_str:
            try:
                project.start_date = datetime.strptime(start_str, '%Y-%m-%d').date()
                project.created_month = project.start_date.month
                project.created_year = project.start_date.year
            except ValueError:
                pass
        else:
            project.start_date = None

        delivered_str = request.form.get('delivered_date', '').strip()
        if delivered_str:
            try:
                project.delivered_date = datetime.strptime(delivered_str, '%Y-%m-%d').date()
                if project.start_date:
                    project.tat_days = (project.delivered_date - project.start_date).days
            except ValueError:
                pass
        else:
            project.delivered_date = None
            project.tat_days = None

        if url_errors:
            # Show the form with the submitted values, then discard the unsaved changes
            for e in url_errors:
                flash(e, 'error')
            html = render_template('project_form.html',
                                   project=project, clients=clients, devs=devs, is_new=False)
            db.session.rollback()
            return html

        if old_status != project.status:
            db.session.add(ProjectStatusHistory(
                project_id=project.id, from_status=old_status,
                to_status=project.status, changed_by_id=current_user.id,
            ))

        db.session.commit()
        flash('Project updated.', 'success')
        return redirect(url_for('projects_list'))

    return render_template('project_form.html',
                           project=project, clients=clients, devs=devs, is_new=False)


@app.route('/projects/<int:project_id>/delete', methods=['POST'])
@role_required('admin')
def project_delete(project_id):
    project = Project.query.get_or_404(project_id)
    db.session.delete(project)
    db.session.commit()
    flash('Project deleted.', 'success')
    return redirect(url_for('projects_list'))


# ---------- Project add-ons ----------

ADDON_STATUSES = tuple(AddOn.STATUS_BADGES)
ADDON_EXPIRING_WINDOWS = ('30', '60', '90')


def parse_addon_form(form):
    """Validate the add-on form. Returns (fields, errors); used by both create and edit."""
    errors = []
    name = form.get('name', '').strip()
    category = form.get('category', '').strip()
    status = form.get('status', 'active').strip()
    if not name:
        errors.append('Name is required.')
    if category not in AddOn.CATEGORY_LABELS:
        errors.append('Please choose a category.')
    if status not in ADDON_STATUSES:
        errors.append('Invalid status.')
    try:
        price_usd = round(float(form.get('price_usd', '').strip() or 0), 2)
        if price_usd < 0:
            errors.append('Price cannot be negative.')
    except ValueError:
        price_usd = 0.0
        errors.append('Price must be a number.')

    dates = {}
    for key, label in (('start_date', 'start'), ('end_date', 'end')):
        raw = form.get(key, '').strip()
        dates[key] = None
        if raw:
            try:
                dates[key] = datetime.strptime(raw, '%Y-%m-%d').date()
            except ValueError:
                errors.append(f'Invalid {label} date.')
    if dates['start_date'] and dates['end_date'] and dates['end_date'] < dates['start_date']:
        errors.append('End date cannot be before start date.')

    fields = dict(
        name=name, category=category, status=status, price_usd=price_usd,
        duration_label=form.get('duration_label', '').strip() or None,
        notes=form.get('notes', '').strip() or None,
        **dates,
    )
    return fields, errors


@app.route('/addons')
@role_required('admin')
def addons_list():
    category = request.args.get('category', '').strip()
    status = request.args.get('status', '').strip()
    expiring = request.args.get('expiring', '').strip()
    today = date.today()

    def expiring_within(days):
        return (AddOn.status == 'active', AddOn.end_date >= today,
                AddOn.end_date <= today + timedelta(days=days))

    query = AddOn.query.join(Project)
    if category:
        query = query.filter(AddOn.category == category)
    if status:
        query = query.filter(AddOn.status == status)
    if expiring in ADDON_EXPIRING_WINDOWS:
        query = query.filter(*expiring_within(int(expiring)))
    addons = query.order_by(AddOn.end_date.asc().nulls_last(), AddOn.name).all()

    stats = {
        'total_active': AddOn.query.filter_by(status='active').count(),
        'expiring_30': AddOn.query.filter(*expiring_within(30)).count(),
        'expired': AddOn.query.filter_by(status='expired').count(),
        'total_mrr': db.session.query(func.coalesce(func.sum(AddOn.price_usd), 0))
                     .filter(AddOn.status == 'active').scalar(),
    }
    return render_template('addons_list.html', addons=addons, stats=stats,
                           categories=AddOn.CATEGORY_LABELS, statuses=ADDON_STATUSES,
                           filter_category=category, filter_status=status,
                           filter_expiring=expiring)


@app.route('/projects/<int:project_id>/addons/new', methods=['GET', 'POST'])
@role_required('admin')
def addon_new(project_id):
    project = Project.query.get_or_404(project_id)
    if request.method == 'POST':
        fields, errors = parse_addon_form(request.form)
        if errors:
            for e in errors:
                flash(e, 'error')
            return render_template('addon_form.html', project=project, addon=None,
                                   form=request.form, categories=AddOn.CATEGORY_LABELS,
                                   statuses=ADDON_STATUSES)
        db.session.add(AddOn(project_id=project.id, **fields))
        db.session.commit()
        flash(f'Add-on "{fields["name"]}" added to {project.display_name}.', 'success')
        return redirect(url_for('project_edit', project_id=project.id))
    return render_template('addon_form.html', project=project, addon=None, form={},
                           categories=AddOn.CATEGORY_LABELS, statuses=ADDON_STATUSES)


@app.route('/addons/new', methods=['GET', 'POST'])
@role_required('admin')
def addon_new_global():
    """Create an add-on from the global list; the project is picked in the form."""
    projects = (Project.query.join(Client, Project.client_id == Client.id)
                .order_by(Client.name, Project.domain).all())
    ctx = dict(projects=projects, categories=AddOn.CATEGORY_LABELS, statuses=ADDON_STATUSES)

    if request.method == 'POST':
        fields, errors = parse_addon_form(request.form)
        project = None
        try:
            project = db.session.get(Project, int(request.form.get('project_id', '')))
            if not project:
                errors.insert(0, 'Selected project not found.')
        except ValueError:
            errors.insert(0, 'Please select a project.')
        if errors:
            for e in errors:
                flash(e, 'error')
            return render_template('addon_new_global.html', form=request.form, **ctx)
        db.session.add(AddOn(project_id=project.id, **fields))
        db.session.commit()
        flash(f'Add-on "{fields["name"]}" added to {project.display_name}.', 'success')
        return redirect(url_for('addons_list'))

    return render_template('addon_new_global.html', form={}, **ctx)


@app.route('/addons/<int:addon_id>/renew', methods=['POST'])
@role_required('admin')
def addon_renew(addon_id):
    """Close out the current period (status 'renewed') and start an identical next one."""
    original = AddOn.query.get_or_404(addon_id)
    back = redirect(safe_referrer(url_for('addons_list')))
    # Server-side too, so a double-click or stale page can't renew the same period twice
    if original.status not in ('active', 'expired'):
        flash(f'Only active or expired add-ons can be renewed ("{original.name}" is {original.status}).', 'error')
        return back

    # Next period starts the day after the old one ends (or today if it had no end date)
    new_start = original.end_date + timedelta(days=1) if original.end_date else date.today()
    new_end = None
    if original.start_date and original.end_date:
        new_end = new_start + (original.end_date - original.start_date)   # same length

    ended = original.end_date.strftime('%b %d, %Y') if original.end_date else 'unknown'
    renewal_note = f'Renewed from previous period ending {ended}.'
    original.status = 'renewed'
    db.session.add(AddOn(
        project_id=original.project_id,
        name=original.name,
        category=original.category,
        duration_label=original.duration_label,
        price_usd=original.price_usd,
        start_date=new_start,
        end_date=new_end,
        status='active',
        notes=f'{renewal_note}\n{original.notes}' if original.notes else renewal_note,
    ))
    db.session.commit()

    msg = f'Renewed "{original.name}" — new period starts {new_start.strftime("%b %d, %Y")}'
    msg += f' and ends {new_end.strftime("%b %d, %Y")}.' if new_end else ' (no end date — set one via Edit).'
    flash(msg, 'success')
    return back


@app.route('/addons/<int:addon_id>/edit', methods=['GET', 'POST'])
@role_required('admin')
def addon_edit(addon_id):
    addon = AddOn.query.get_or_404(addon_id)
    project = addon.project
    if request.method == 'POST':
        fields, errors = parse_addon_form(request.form)
        if errors:
            for e in errors:
                flash(e, 'error')
            return render_template('addon_form.html', project=project, addon=addon,
                                   form=request.form, categories=AddOn.CATEGORY_LABELS,
                                   statuses=ADDON_STATUSES)
        for key, value in fields.items():
            setattr(addon, key, value)
        db.session.commit()
        flash(f'Add-on "{addon.name}" updated.', 'success')
        return redirect(url_for('project_edit', project_id=project.id))

    form = {
        'name': addon.name,
        'category': addon.category,
        'duration_label': addon.duration_label or '',
        'price_usd': '%.2f' % addon.price_usd,
        'start_date': addon.start_date.isoformat() if addon.start_date else '',
        'end_date': addon.end_date.isoformat() if addon.end_date else '',
        'status': addon.status,
        'notes': addon.notes or '',
    }
    return render_template('addon_form.html', project=project, addon=addon, form=form,
                           categories=AddOn.CATEGORY_LABELS, statuses=ADDON_STATUSES)


@app.route('/addons/<int:addon_id>/delete', methods=['POST'])
@role_required('admin')
def addon_delete(addon_id):
    addon = AddOn.query.get_or_404(addon_id)
    project_id, name = addon.project_id, addon.name
    db.session.delete(addon)
    db.session.commit()
    flash(f'Add-on "{name}" deleted.', 'success')
    # Return to wherever the delete was clicked (project page or global list)
    return redirect(safe_referrer(url_for('project_edit', project_id=project_id)))


# ---------- OT requests (Phase P-2a) ----------
# Mirrors the LeaveRequest flow. Approved requests are the source of truth for payroll OT;
# their hours are also mirrored onto that day's attendance record (if one exists).


def visible_ot_requests_query():
    """OTRequest query with super-admins' requests hidden from non-super-admin viewers."""
    query = OTRequest.query
    if not current_user.is_super_admin:
        query = query.join(User, OTRequest.user_id == User.id).filter(User.role != 'super-admin')
    return query


def hours_in_period(user_id, start, end):
    """(paid_hours, open_days) from attendance with time-in dated in [start, end].

    Per closed day: Attendance.compute_hours_worked() (Actual Hours override, else time in/out
    minus 1 h lunch when over 6 h, capped at 8 h — longer days are paid via approved OT).
    A record with no time-out and no Actual Hours pays 0 and is counted in open_days, so a
    forgotten time-out isn't silently paid as a full 8 h.
    """
    records = Attendance.query.filter(
        Attendance.user_id == user_id,
        Attendance.datetime_in >= datetime.combine(start, datetime.min.time()),
        Attendance.datetime_in < datetime.combine(end + timedelta(days=1), datetime.min.time())).all()
    hours, open_days = 0.0, 0
    for a in records:
        if a.datetime_out is None and a.actual_hours is None:
            open_days += 1
        else:
            hours += a.compute_hours_worked()
    return round(hours, 2), open_days


def estimated_base_pay(user, cutoff_start, cutoff_end):
    """(base, is_hourly, hours) estimate for a cutoff: fixed salary -> monthly / 2;
    pay-per-hour -> hours worked so far x hourly rate (same rounding as payroll)."""
    if PayrollEntry.pay_model_for(user.employee_type or 'full-time') == 'hourly':
        hours, _ = hours_in_period(user.id, cutoff_start, cutoff_end)
        return round(hours * user.hourly_rate, 2), True, hours
    return round((user.monthly_salary or 0) / 2, 2), False, None


def approved_ot_hours(user_id, start, end):
    """(regular, rest_day) approved OT hours for a user with ot_date in [start, end]."""
    rows = (db.session.query(OTRequest.ot_type, func.sum(OTRequest.hours_requested))
            .filter(OTRequest.user_id == user_id, OTRequest.status == 'approved',
                    OTRequest.ot_date >= start, OTRequest.ot_date <= end)
            .group_by(OTRequest.ot_type).all())
    totals = dict(rows)
    return float(totals.get('regular') or 0), float(totals.get('rest_day') or 0)


def sync_attendance_ot(user_id, d):
    """Re-mirror approved OT for (user, date) onto that day's attendance record. Recomputed from
    the approved requests, so repeated approve/void/delete can't drift. Returns the record or None."""
    record = attendance_on(user_id, d)
    if record:
        record.ot_hours_regular, record.ot_hours_restday = approved_ot_hours(user_id, d, d)
    return record


@app.route('/ot/request', methods=['GET', 'POST'])
@login_required
def ot_request_submit():
    pre_date = request.args.get('date', '').strip()
    if request.method == 'POST':
        ot_date_str = request.form.get('ot_date', '').strip()
        ot_type = request.form.get('ot_type', '').strip()
        hours_str = request.form.get('hours_requested', '').strip()
        reason = request.form.get('reason', '').strip()
        today = date.today()

        errors = []
        if ot_type not in OTRequest.TYPES:
            errors.append('Please select an OT type.')
        if not reason:
            errors.append('Reason is required.')
        try:
            ot_date = datetime.strptime(ot_date_str, '%Y-%m-%d').date()
        except ValueError:
            errors.append('Invalid date.')
            ot_date = None
        try:
            hours_requested = float(hours_str)
            if hours_requested <= 0:
                errors.append('Hours must be greater than 0.')
            elif hours_requested > OTRequest.MAX_HOURS_PER_DAY:
                errors.append(f'Maximum {OTRequest.MAX_HOURS_PER_DAY} hours per OT request.')
        except ValueError:
            errors.append('Invalid hours.')
            hours_requested = 0

        if ot_date:
            if ot_date > today:
                errors.append('OT can only be requested for today or past dates (after the hours are worked).')
            elif ot_date < today - timedelta(days=OTRequest.MAX_DAYS_BACK):
                errors.append(f'Cannot submit OT for dates more than {OTRequest.MAX_DAYS_BACK} days in the past.')

        if ot_date and not errors:
            if ot_type == 'regular':
                if ot_date.weekday() >= 5:
                    errors.append('That date is a weekend — submit it as Rest Day / Holiday OT.')
                elif not attendance_on(current_user.id, ot_date):
                    errors.append('Regular weekday OT requires attendance that day. '
                                  'Submit as rest day OT if this was a holiday or weekend.')
            # Combined cap per day across pending + approved requests
            already = (db.session.query(func.coalesce(func.sum(OTRequest.hours_requested), 0))
                       .filter(OTRequest.user_id == current_user.id, OTRequest.ot_date == ot_date,
                               OTRequest.status.in_(('pending', 'approved'))).scalar())
            if already + hours_requested > OTRequest.MAX_HOURS_PER_DAY:
                errors.append(f'You already have {already:g} hr(s) of pending/approved OT on that date — '
                              f'the total per day can\'t exceed {OTRequest.MAX_HOURS_PER_DAY} hours.')

        if errors:
            for e in errors:
                flash(e, 'error')
            return render_template('ot_request_form.html', form=request.form, pre_date=pre_date,
                                   today=today, min_date=today - timedelta(days=OTRequest.MAX_DAYS_BACK))

        db.session.add(OTRequest(user_id=current_user.id, ot_date=ot_date, ot_type=ot_type,
                                 hours_requested=hours_requested, reason=reason))
        db.session.commit()
        flash(f'OT request submitted for {fmt_day(ot_date)} ({hours_requested:g} hrs).', 'success')
        return redirect(url_for('my_ot_requests'))

    today = date.today()
    return render_template('ot_request_form.html', form={}, pre_date=pre_date,
                           today=today, min_date=today - timedelta(days=OTRequest.MAX_DAYS_BACK))


@app.route('/ot/my')
@login_required
def my_ot_requests():
    reqs = (OTRequest.query.filter_by(user_id=current_user.id)
            .order_by(OTRequest.created_at.desc()).all())
    return render_template('my_ot_requests.html', requests=reqs, fmt_day=fmt_day)


@app.route('/ot/<int:request_id>/cancel', methods=['POST'])
@login_required
def ot_request_cancel(request_id):
    req = OTRequest.query.get_or_404(request_id)
    if req.user_id != current_user.id:
        abort(403)
    if req.status != 'pending':
        flash('Only pending requests can be cancelled.', 'error')
        return redirect(url_for('my_ot_requests'))
    req.status = 'cancelled'
    db.session.commit()
    flash('OT request cancelled.', 'success')
    return redirect(url_for('my_ot_requests'))


@app.route('/ot/pending')
@role_required('admin')
def pending_ot_requests():
    pending = (visible_ot_requests_query().filter(OTRequest.status == 'pending')
               .order_by(OTRequest.ot_date.asc(), OTRequest.created_at.asc()).all())
    recent = (visible_ot_requests_query()
              .filter(OTRequest.status.in_(('approved', 'rejected', 'voided')))
              .order_by(OTRequest.reviewed_at.desc()).limit(30).all())
    return render_template('pending_ot_requests.html', pending=pending, recent=recent, fmt_day=fmt_day)


def _load_decidable_ot(request_id, verb):
    """Shared guards for approve/reject. Returns (req, None) or (None, redirect_response)."""
    req = OTRequest.query.get_or_404(request_id)
    get_visible_user_or_404(req.user_id)   # admins can't act on super-admin requests
    back = redirect(url_for('pending_ot_requests'))
    if req.status != 'pending':
        flash(f'Only pending requests can be {verb}.', 'error')
        return None, back
    if req.user_id == current_user.id and not current_user.is_super_admin:
        flash('You can’t decide your own OT request — another admin must review it.', 'error')
        return None, back
    return req, None


@app.route('/ot/<int:request_id>/approve', methods=['POST'])
@role_required('admin')
def ot_request_approve(request_id):
    req, resp = _load_decidable_ot(request_id, 'approved')
    if resp:
        return resp
    req.status = 'approved'
    req.reviewed_by_id = current_user.id
    req.reviewed_at = datetime.now()
    db.session.flush()
    record = sync_attendance_ot(req.user_id, req.ot_date)
    db.session.commit()
    msg = (f'OT approved for {req.user.full_name} on {fmt_day(req.ot_date, with_year=False)} '
           f'({req.hours_requested:g} hrs {req.ot_type_label}).')
    if not record:
        msg += ' No attendance record that day — payroll still picks it up from the approved request.'
    flash(msg, 'success')
    return redirect(url_for('pending_ot_requests'))


@app.route('/ot/<int:request_id>/reject', methods=['POST'])
@role_required('admin')
def ot_request_reject(request_id):
    req, resp = _load_decidable_ot(request_id, 'rejected')
    if resp:
        return resp
    admin_note = request.form.get('admin_note', '').strip()
    if not admin_note:
        flash('Rejection reason is required.', 'error')
        return redirect(url_for('pending_ot_requests'))
    req.status = 'rejected'
    req.reviewed_by_id = current_user.id
    req.reviewed_at = datetime.now()
    prepend_admin_note(req, admin_note)
    db.session.commit()
    flash(f'OT request rejected for {req.user.full_name}.', 'success')
    return redirect(url_for('pending_ot_requests'))


@app.route('/ot/<int:request_id>/void', methods=['POST'])
@role_required('admin')
def ot_request_void(request_id):
    """Reverse an approval (keeps the record). The OT comes off attendance and future payroll runs."""
    req = OTRequest.query.get_or_404(request_id)
    get_visible_user_or_404(req.user_id)
    if req.status != 'approved':
        flash('Only approved requests can be voided.', 'error')
        return redirect(url_for('pending_ot_requests'))
    admin_note = request.form.get('admin_note', '').strip()
    if not admin_note:
        flash('Void reason is required.', 'error')
        return redirect(url_for('pending_ot_requests'))
    prior = f' (was approved' + (f' by {req.reviewed_by.full_name}' if req.reviewed_by else '') + ')'
    prepend_admin_note(req, f'[VOIDED by {current_user.full_name}{prior}]: {admin_note}')
    req.status = 'voided'
    req.reviewed_by_id = current_user.id
    req.reviewed_at = datetime.now()
    db.session.flush()
    sync_attendance_ot(req.user_id, req.ot_date)
    db.session.commit()
    flash(f'OT voided for {req.user.full_name}.', 'success')
    return redirect(url_for('pending_ot_requests'))


@app.route('/ot/<int:request_id>/delete', methods=['POST'])
@role_required('super-admin')
def ot_request_delete(request_id):
    """Super-admin only: hard delete. An approved request's OT is removed from attendance too."""
    req = OTRequest.query.get_or_404(request_id)
    user_id, ot_date, name = req.user_id, req.ot_date, req.user.full_name
    db.session.delete(req)
    db.session.flush()
    sync_attendance_ot(user_id, ot_date)
    db.session.commit()
    flash(f'OT request from {name} permanently deleted.', 'success')
    return redirect(url_for('pending_ot_requests'))


# ---------- Payroll (Phase P-1) ----------
# Admin + super-admin can manage payroll. Super-admins are never payroll subjects,
# so their salaries are never visible to admins here.

PAID_LEAVE_TYPES = ('VL', 'SL')


def fmt_day(d, with_year=True):
    """'Nov 1, 2026' / 'Nov 1' (no zero padding)."""
    return d.strftime('%b %d, %Y' if with_year else '%b %d').replace(' 0', ' ')


def payroll_entries_for(run):
    """Run entries minus any super-admin rows (safety net for old data), sorted by last name."""
    entries = [e for e in run.entries if e.user and not e.user.is_super_admin]
    entries.sort(key=lambda e: (e.user.lname.lower(), e.user.fname.lower()))
    return entries


def refresh_payroll_totals(run):
    entries = payroll_entries_for(run)
    run.total_gross = round(sum(e.gross_pay for e in entries), 2)
    run.total_deductions = round(sum(e.total_deductions for e in entries), 2)
    run.total_net = round(sum(e.net_pay for e in entries), 2)
    run.employee_count = len(entries)


@app.route('/payroll')
@role_required('admin')
def payroll_list():
    runs = PayrollRun.query.order_by(PayrollRun.cutoff_start.desc(), PayrollRun.id.desc()).all()
    return render_template('payroll_list.html', runs=runs)


@app.route('/payroll/new', methods=['GET', 'POST'])
@role_required('admin')
def payroll_new():
    if request.method == 'POST':
        notes = request.form.get('notes', '').strip() or None
        errors = []
        try:
            cutoff_start = datetime.strptime(request.form.get('cutoff_start', '').strip(), '%Y-%m-%d').date()
            cutoff_end = datetime.strptime(request.form.get('cutoff_end', '').strip(), '%Y-%m-%d').date()
        except ValueError:
            errors.append('Invalid date format.')
            cutoff_start = cutoff_end = None
        if cutoff_start and cutoff_end and cutoff_end < cutoff_start:
            errors.append('End date cannot be before start date.')
        if errors:
            for e in errors:
                flash(e, 'error')
            return render_template('payroll_new.html', form=request.form,
                                   default_start=request.form.get('cutoff_start', ''),
                                   default_end=request.form.get('cutoff_end', ''))

        overlap = PayrollRun.query.filter(PayrollRun.cutoff_start <= cutoff_end,
                                          PayrollRun.cutoff_end >= cutoff_start).first()

        run = PayrollRun(
            title=f'Payroll: {fmt_day(cutoff_start, with_year=False)} - {fmt_day(cutoff_end)}',
            cutoff_start=cutoff_start,
            cutoff_end=cutoff_end,
            notes=notes,
            created_by_id=current_user.id,
        )
        db.session.add(run)
        db.session.flush()

        # CRITICAL: super-admins are excluded — only admin + employee roles get payroll entries,
        # so admins can never see a super-admin's salary.
        employees = User.query.filter(
            User.role.in_(['admin', 'employee']),
            User.employment_status == 'active',
        ).all()

        # Expected workdays = Mon-Fri in the cutoff. Absences are only counted for weekdays
        # that have already happened (a cutoff generated early doesn't mark the future absent).
        today = date.today()
        weekdays = [cutoff_start + timedelta(days=i) for i in range((cutoff_end - cutoff_start).days + 1)]
        weekdays = [d for d in weekdays if d.weekday() < 5]
        expected_workdays = len(weekdays)
        elapsed_weekdays = {d for d in weekdays if d <= today}

        # Semi-monthly cutoff (10-18 days) -> fixed half salary; any other length is prorated
        # by expected workdays over the standard 22.
        cutoff_days = (cutoff_end - cutoff_start).days + 1
        if 10 <= cutoff_days <= 18:
            salary_divisor = 2
        else:
            salary_divisor = PAYROLL_WORKDAYS_PER_MONTH / max(expected_workdays, 1)

        range_start = datetime.combine(cutoff_start, datetime.min.time())
        range_end = datetime.combine(cutoff_end + timedelta(days=1), datetime.min.time())
        open_days_hourly = 0   # hourly employees' days with no time-out (paid 0 h until fixed)
        for emp in employees:
            employee_type = emp.employee_type or 'full-time'
            pay_model = PayrollEntry.pay_model_for(employee_type)
            monthly_salary = emp.monthly_salary or 0  # actual monthly pay
            daily_hours = emp.daily_hours or 8.0
            daily_rate = round(monthly_salary / PAYROLL_WORKDAYS_PER_MONTH, 2) if monthly_salary else 0
            hourly_rate = round(daily_rate / daily_hours, 2) if daily_hours else 0

            records = Attendance.query.filter(
                Attendance.user_id == emp.id,
                Attendance.datetime_in >= range_start,
                Attendance.datetime_in < range_end,
            ).all()
            # Distinct dates with a time-in (guards against split records); weekend work still
            # shows in days_worked but can't cancel a weekday absence.
            worked_dates = {a.datetime_in.date() for a in records}
            leave_dates = {row[0] for row in db.session.query(LeaveDay.date).filter(
                LeaveDay.user_id == emp.id,
                LeaveDay.date >= cutoff_start,
                LeaveDay.date <= cutoff_end,
                func.upper(LeaveDay.leave_type).in_(PAID_LEAVE_TYPES),
            )}
            # Absent = elapsed weekdays with neither attendance nor approved leave. Weekdays before
            # date_hired count as absent too, which prorates a mid-cutoff hire.
            absent_days = len(elapsed_weekdays - worked_dates - leave_dates)
            # OT = approved OT requests dated in the cutoff (admin can still override on the row)
            ot_regular, ot_restday = approved_ot_hours(emp.id, cutoff_start, cutoff_end)
            hours_worked, open_days = hours_in_period(emp.id, cutoff_start, cutoff_end)

            if pay_model == 'hourly':
                # Pay per hour: base = hours x rate (set by recalculate); no absences, no paid leave
                open_days_hourly += open_days
                model_fields = dict(expected_workdays=0, leave_days=0, absent_days=0, base_pay=0)
            else:
                model_fields = dict(expected_workdays=expected_workdays, leave_days=len(leave_dates),
                                    absent_days=absent_days,
                                    base_pay=round(monthly_salary / salary_divisor, 2) if monthly_salary else 0)

            entry = PayrollEntry(
                payroll_run_id=run.id,
                user_id=emp.id,
                employee_type=employee_type,
                pay_model=pay_model,
                monthly_salary=monthly_salary,
                daily_hours=daily_hours,
                daily_rate=daily_rate,
                hourly_rate=hourly_rate,
                days_worked=len(worked_dates),
                hours_worked=hours_worked,
                ot_hours_regular=ot_regular,
                ot_hours_restday=ot_restday,
                **model_fields,
                # Late / undertime start at 0 and are entered by the admin (fixed-salary only)
            )
            entry.recalculate()
            run.entries.append(entry)

        db.session.flush()  # load entry.user so the totals helper can see every entry
        refresh_payroll_totals(run)
        db.session.commit()

        flash(f'Payroll generated for {run.employee_count} employees. Base pay and approved OT set; '
              f'review late/absent before finalizing.', 'success')
        if open_days_hourly:
            flash(f'{open_days_hourly} attendance day(s) for pay-per-hour employees have no time-out and were '
                  f'paid 0 hours. Fix them (ticket or Actual Hours), then regenerate or edit Hours on the row.',
                  'warning')
        pending_ot = (OTRequest.query.join(User, OTRequest.user_id == User.id)
                      .filter(OTRequest.status == 'pending', User.role.in_(['admin', 'employee']),
                              OTRequest.ot_date >= cutoff_start, OTRequest.ot_date <= cutoff_end).count())
        if pending_ot:
            flash(f'{pending_ot} OT request(s) in this cutoff are still pending and were not included. '
                  f'Review them under OT Requests, then regenerate or enter the hours on the row.', 'warning')
        if cutoff_end > today:
            flash(f'This cutoff ends after today, so absences are only counted through '
                  f'{fmt_day(today)}. Regenerate after the cutoff ends.', 'warning')
        if overlap:
            flash(f'Heads up: this period overlaps "{overlap.title}" ({overlap.status}).', 'warning')
        return redirect(url_for('payroll_edit', run_id=run.id))

    # Default to the current semi-monthly cutoff: 1-15 or 16-end of month
    today = date.today()
    if today.day <= 15:
        default_start, default_end = today.replace(day=1), today.replace(day=15)
    else:
        default_start = today.replace(day=16)
        default_end = today.replace(day=monthrange(today.year, today.month)[1])
    return render_template('payroll_new.html', form={},
                           default_start=default_start.strftime('%Y-%m-%d'),
                           default_end=default_end.strftime('%Y-%m-%d'))


@app.route('/payroll/<int:run_id>')
@role_required('admin')
def payroll_edit(run_id):
    run = PayrollRun.query.get_or_404(run_id)
    return render_template('payroll_edit.html', run=run, entries=payroll_entries_for(run),
                           fmt_day=fmt_day)


@app.route('/payroll/<int:run_id>/entry/<int:entry_id>/update', methods=['POST'])
@role_required('admin')
def payroll_entry_update(run_id, entry_id):
    run = PayrollRun.query.get_or_404(run_id)
    if not run.is_editable:
        flash('Cannot edit a finalized payroll.', 'error')
        return redirect(url_for('payroll_edit', run_id=run_id))

    entry = PayrollEntry.query.get_or_404(entry_id)
    if entry.payroll_run_id != run_id or not entry.user or entry.user.is_super_admin:
        abort(404)

    values, bad = {}, []
    for field in PayrollEntry.INPUT_FIELDS:
        raw = request.form.get(field, '').strip()
        try:
            val = float(raw) if raw else 0.0
        except ValueError:
            bad.append(field)
            continue
        if val < 0:
            bad.append(field)
            continue
        values[field] = val
    if bad:
        flash(f'Not saved — invalid or negative value for {entry.user.full_name}: '
              f'{", ".join(f.replace("_", " ") for f in bad)}.', 'error')
        return redirect(url_for('payroll_edit', run_id=run_id) + f'#entry-{entry.id}')

    for field, val in values.items():
        setattr(entry, field, val)
    entry.notes = request.form.get('notes', '').strip() or None
    entry.recalculate()
    refresh_payroll_totals(run)
    db.session.commit()

    flash(f'Updated {entry.user.full_name}.', 'success')
    return redirect(url_for('payroll_edit', run_id=run_id) + f'#entry-{entry.id}')


@app.route('/payroll/<int:run_id>/finalize', methods=['POST'])
@role_required('admin')
def payroll_finalize(run_id):
    run = PayrollRun.query.get_or_404(run_id)
    if run.status != 'draft':
        flash('Only draft payrolls can be finalized.', 'error')
        return redirect(url_for('payroll_edit', run_id=run_id))
    run.status = 'finalized'
    run.finalized_at = datetime.now()
    run.finalized_by_id = current_user.id
    db.session.commit()
    flash(f'{run.title} finalized.', 'success')
    return redirect(url_for('payroll_edit', run_id=run_id))


@app.route('/payroll/<int:run_id>/mark-paid', methods=['POST'])
@role_required('admin')
def payroll_mark_paid(run_id):
    run = PayrollRun.query.get_or_404(run_id)
    if run.status != 'finalized':
        flash('Only finalized payrolls can be marked as paid.', 'error')
        return redirect(url_for('payroll_edit', run_id=run_id))
    run.status = 'paid'
    run.paid_at = datetime.now()
    db.session.commit()
    flash(f'{run.title} marked as paid.', 'success')
    return redirect(url_for('payroll_list'))


@app.route('/payroll/<int:run_id>/delete', methods=['POST'])
@role_required('admin')
def payroll_delete(run_id):
    """Hard delete. Admins: drafts only. Super-admins: any status, but a finalized/paid run
    requires the exact run title typed as confirmation."""
    run = PayrollRun.query.get_or_404(run_id)
    title = run.title

    if run.status != 'draft':
        if not current_user.is_super_admin:
            flash('Only super-admin can delete finalized or paid payrolls.', 'error')
            return redirect(url_for('payroll_edit', run_id=run_id))
        if request.form.get('confirmation', '').strip() != title:
            flash(f'Confirmation did not match. Type "{title}" exactly to confirm deletion.', 'error')
            return redirect(url_for('payroll_edit', run_id=run_id))

    db.session.delete(run)  # entries cascade
    db.session.commit()
    flash(f'Payroll "{title}" deleted permanently.', 'success')
    return redirect(url_for('payroll_list'))


@app.route('/payroll/<int:run_id>/export/xlsx')
@role_required('admin')
def payroll_export_xlsx(run_id):
    from openpyxl.styles import Alignment
    run = PayrollRun.query.get_or_404(run_id)
    entries = payroll_entries_for(run)

    wb = Workbook()
    ws = wb.active
    ws.title = 'Payroll'
    ws['A1'] = run.title
    ws['A1'].font = Font(size=14, bold=True)
    ws['A2'] = f'Period: {fmt_day(run.cutoff_start)} - {fmt_day(run.cutoff_end)}'
    ws['A3'] = f'Status: {run.status.upper()}'

    columns = [
        ('Employee', None), ('Type', 'employee_type'), ('Pay Model', 'payment_model_label'),
        ('Monthly Salary', 'monthly_salary'), ('Daily Rate', 'daily_rate'), ('Hourly Rate', 'hourly_rate'),
        ('Expected Days', 'expected_workdays'), ('Days Worked', 'days_worked'), ('Hours Worked', 'hours_worked'),
        ('Leave Days', 'leave_days'),
        ('Absent Days', 'absent_days'),
        ('Base Pay', 'base_pay'), ('Absent Deduction', 'absent_deduction'),
        ('Late (min)', 'late_minutes'), ('Late Deduction', 'late_deduction'),
        ('UT (hrs)', 'undertime_hours'), ('UT Deduction', 'undertime_deduction'),
        ('OT Reg (hrs)', 'ot_hours_regular'), ('OT Rest (hrs)', 'ot_hours_restday'), ('OT Pay', 'ot_pay'),
        ('Leave Pay', 'leave_pay'), ('Allowance', 'allowance'), ('Other Earnings', 'other_earnings'),
        ('Gross Pay', 'gross_pay'),
        ('SSS', 'sss'), ('PhilHealth', 'philhealth'), ('Pag-IBIG', 'pagibig'),
        ('SSS Loan', 'sss_loan'), ('Pag-IBIG Loan', 'pagibig_loan'), ('Cash Advance', 'cash_advance'),
        ('Other', 'other_deduction'), ('Total Deductions', 'total_deductions'), ('Net Pay', 'net_pay'),
    ]
    money = {'monthly_salary', 'daily_rate', 'hourly_rate', 'base_pay', 'absent_deduction', 'late_deduction',
             'undertime_deduction', 'ot_pay', 'leave_pay', 'allowance', 'other_earnings', 'gross_pay',
             'sss', 'philhealth', 'pagibig', 'sss_loan', 'pagibig_loan', 'cash_advance',
             'other_deduction', 'total_deductions', 'net_pay'}

    header_row = 5
    for col, (label, _) in enumerate(columns, 1):
        c = ws.cell(row=header_row, column=col, value=label)
        c.font = Font(bold=True, color='FFFFFF')
        c.fill = PatternFill(start_color='1E3A8A', end_color='1E3A8A', fill_type='solid')
        c.alignment = Alignment(horizontal='center')

    for row, e in enumerate(entries, start=header_row + 1):
        ws.cell(row=row, column=1, value=e.user.full_name)
        for col, (_, attr) in enumerate(columns[1:], 2):
            value = getattr(e, attr)
            if attr == 'employee_type':
                value = (value or 'full-time').title()
            c = ws.cell(row=row, column=col, value=value if isinstance(value, str) else (value or 0))
            if attr in money:
                c.number_format = '#,##0.00'

    total_row = header_row + 1 + len(entries)
    ws.cell(row=total_row, column=1, value='TOTAL').font = Font(bold=True)
    attrs = [a for _, a in columns]
    for attr, value in (('gross_pay', run.total_gross), ('total_deductions', run.total_deductions),
                        ('net_pay', run.total_net)):
        c = ws.cell(row=total_row, column=attrs.index(attr) + 1, value=value)
        c.font = Font(bold=True)
        c.number_format = '#,##0.00'

    for col_cells in ws.iter_cols(min_row=header_row):
        length = max(len(str(c.value or '')) for c in col_cells)
        ws.column_dimensions[col_cells[0].column_letter].width = min(max(length + 2, 10), 28)
    ws.freeze_panes = f'B{header_row + 1}'

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    filename = f'Payroll_{run.cutoff_start:%Y-%m-%d}_to_{run.cutoff_end:%Y-%m-%d}.xlsx'
    return send_file(buf, as_attachment=True, download_name=filename,
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


# ---------- Error pages ----------

@app.errorhandler(404)
def page_not_found(e):
    return render_template('404.html', code=404), 404


@app.errorhandler(403)
def forbidden(e):
    return render_template('404.html', code=403), 403


if __name__ == '__main__':
    with app.app_context():
        db.create_all()
    app.run(debug=True, port=5001)
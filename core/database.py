import sqlite3
import os
import re
from datetime import datetime
import calendar
import pytz
import contextlib
from dataclasses import dataclass
import time

makassar_tz = pytz.timezone("Asia/Makassar")


def today_wita():
    """Tanggal hari ini menurut zona Asia/Makassar (zona yang dipakai scheduler)."""
    return datetime.now(makassar_tz).date()

from config import DB_NAME

LOCK_RETRY_MESSAGE = 'Jadwal belum tersimpan karena sistem sedang dipakai. Silakan coba lagi.'
MUTATION_MAX_ATTEMPTS = 3
MUTATION_RETRY_DELAYS = (0.05, 0.10)
MUTATION_BUSY_TIMEOUT_MS = 1000

@dataclass(frozen=True)
class MutationResult:
    ok: bool
    error_code: str | None = None
    message: str | None = None
    rows_affected: int = 0

def _run_mutation_with_retry(operation) -> MutationResult:
    for attempt in range(MUTATION_MAX_ATTEMPTS):
        with connect_db() as conn:
            conn.execute(f'PRAGMA busy_timeout = {MUTATION_BUSY_TIMEOUT_MS}')
            try:
                conn.execute('BEGIN IMMEDIATE')
                result = operation(conn)
                if result.ok:
                    conn.commit()
                else:
                    conn.rollback()
                return result
            except sqlite3.OperationalError as exc:
                conn.rollback()
                if 'database is locked' not in str(exc).lower():
                    return MutationResult(False, 'database_error', str(exc))
                if attempt == MUTATION_MAX_ATTEMPTS - 1:
                    return MutationResult(False, 'database_locked', LOCK_RETRY_MESSAGE)
        time.sleep(MUTATION_RETRY_DELAYS[attempt])
    return MutationResult(False, 'database_locked', LOCK_RETRY_MESSAGE)

GROUP_NAMES = (
    'INFRA_DELIVERY',
    'INFRA_OPERATION',
    'APPS',
    'MONITORING',
)
GROUP_LABELS = {
    'INFRA_DELIVERY': 'Infra Delivery',
    'INFRA_OPERATION': 'Infra Operation',
    'APPS': 'APPS',
    'MONITORING': 'MONITORING',
}
# APPS remains in GROUP_NAMES only for compatibility with legacy data.
ACTIVE_GROUP_NAMES = (
    'INFRA_DELIVERY',
    'INFRA_OPERATION',
    'MONITORING',
)
LEGACY_GROUP_ALIASES = {
    'CE': 'INFRA_OPERATION',
    'INFRA': 'INFRA_OPERATION',
}
GROUP_QUOTA_SETTING_KEYS = {
    'INFRA_DELIVERY': 'kuota_infra',
    'INFRA_OPERATION': 'kuota_infra',
    'APPS': 'kuota_apps',
    'MONITORING': 'kuota_monitoring',
}
GROUP_DEFAULT_QUOTAS = {
    'INFRA_DELIVERY': 1,
    'INFRA_OPERATION': 1,
    'APPS': 1,
    'MONITORING': 1,
}
MONTHLY_LIMIT_SETTING_KEYS = {
    'INFRA_OPERATION': 'max_hari_infra_operation',
    'APPS': 'max_hari_apps',
    'MONITORING': 'max_hari_monitoring',
}
MONTHLY_DEFAULT_LIMITS = {
    'INFRA_DELIVERY': 1,
    'INFRA_OPERATION': 5,
    'APPS': 31,
    'MONITORING': 31,
}
DEFAULT_SETTINGS = (
    ('kuota_infra', '1', 'Jumlah orang Infra per hari untuk setiap divisi Infra'),
    ('max_hari_infra_operation', '5', 'Maksimal hari standby per bulan untuk Infra Operation'),
    ('kuota_apps', '1', 'Jumlah orang APPS per hari'),
    ('max_hari_apps', '31', 'Maksimal hari standby per bulan untuk APPS'),
    ('kuota_monitoring', '1', 'Jumlah orang Monitoring per hari'),
    ('max_hari_monitoring', '31', 'Maksimal hari standby per bulan untuk Monitoring'),
)
ADMIN_ROLES = ('super_admin', 'admin', 'user')

def normalize_admin_role(role):
    role = (role or 'user').strip().lower().replace(' ', '_').replace('-', '_')
    return role if role in ADMIN_ROLES else 'user'

def normalize_group_name(group_name):
    group_name = (group_name or '').strip().upper()
    return LEGACY_GROUP_ALIASES.get(group_name, group_name)

def get_all_months_status():
    """Mengambil semua bulan yang pernah dibuka/ditutup dari status_bulanan."""
    with connect_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT tahun, bulan, status FROM status_bulanan ORDER BY tahun DESC, bulan DESC")
        return [dict(row) for row in cur.fetchall()]

def row_to_dict(row):
    """Convert sqlite3.Row to dictionary."""
    if row is None:
        return None
    return {key: row[key] for key in row.keys()}

@contextlib.contextmanager
def connect_db():
    conn = None
    try:
        os.makedirs(os.path.dirname(DB_NAME), exist_ok=True)
        conn = sqlite3.connect(DB_NAME)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        yield conn
    finally:
        if conn:
            conn.close()

def create_tables():
    """Membuat semua tabel yang diperlukan, termasuk 'user_groups'."""
    with connect_db() as conn:
        cur = conn.cursor()
        cur.execute('''
        CREATE TABLE IF NOT EXISTS status_bulanan (
            id INTEGER PRIMARY KEY, tahun INTEGER NOT NULL, bulan INTEGER NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('DIBUKA', 'DITUTUP')), UNIQUE(tahun, bulan)
        )''')
        cur.execute('''
        CREATE TABLE IF NOT EXISTS jadwal (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
            username TEXT NOT NULL, telegram_username TEXT, tanggal TEXT NOT NULL,
            UNIQUE(user_id, tanggal)
        )''')
        cur.execute('''
        CREATE TABLE IF NOT EXISTS absensi (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
            tanggal_absen TEXT NOT NULL, UNIQUE(user_id, tanggal_absen)
        )''')
        cur.execute('''CREATE TABLE IF NOT EXISTS konfigurasi (
            kunci TEXT PRIMARY KEY, nilai TEXT NOT NULL
        )''')
        cur.execute('''CREATE TABLE IF NOT EXISTS tukar_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_a_id INTEGER NOT NULL, user_a_username TEXT NOT NULL,
            user_b_id INTEGER NOT NULL, tanggal_a TEXT NOT NULL, tanggal_b TEXT NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('PENDING', 'APPROVED', 'REJECTED')),
            waktu_request TEXT NOT NULL
        )''')
        cur.execute('''CREATE TABLE IF NOT EXISTS user_groups (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            telegram_username TEXT,
            group_name TEXT NOT NULL CHECK(group_name IN ('INFRA_DELIVERY', 'INFRA_OPERATION', 'APPS', 'MONITORING'))
        )''')
        _ensure_user_groups_schema(cur)
        cur.execute('''CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY, value TEXT NOT NULL, description TEXT
        )''')
        _init_default_settings(cur)
        cur.execute('''CREATE TABLE IF NOT EXISTS admin_users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL, password_hash TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'admin' CHECK(role IN ('super_admin', 'admin', 'user')),
            created_at TEXT NOT NULL
        )''')
        _ensure_admin_users_role_column(cur)
        cur.execute('''CREATE TABLE IF NOT EXISTS daily_limits (
            id INTEGER PRIMARY KEY AUTOINCREMENT, tanggal TEXT NOT NULL UNIQUE,
            max_assignments INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        )''')
        cur.execute('''CREATE TABLE IF NOT EXISTS audit_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT NOT NULL, action TEXT NOT NULL,
            description TEXT, timestamp TEXT NOT NULL
        )''')
        cur.execute('''CREATE TABLE IF NOT EXISTS tanya_memory (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
            role TEXT NOT NULL, content TEXT NOT NULL, created_at TEXT NOT NULL
        )''')
        conn.commit()
    print("Semua tabel (termasuk user_groups, settings, admin_users) berhasil diperiksa/dibuat.")

def _ensure_admin_users_role_column(cur):
    """Migrasi ringan untuk database lama yang belum punya kolom role."""
    cur.execute("PRAGMA table_info(admin_users)")
    columns = {row['name'] for row in cur.fetchall()}
    if 'role' not in columns:
        cur.execute("ALTER TABLE admin_users ADD COLUMN role TEXT NOT NULL DEFAULT 'admin'")

def _ensure_user_groups_schema(cur):
    """Rebuild user_groups unless its ordered group constraint is canonical."""
    cur.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'user_groups'")
    table = cur.fetchone()
    table_sql = (table['sql'] if table else '') or ''
    match = re.search(r'group_name\s+IN\s*\((.*?)\)', table_sql, re.IGNORECASE | re.DOTALL)
    values = tuple(re.findall(r"['\"]([^'\"]*)['\"]", match.group(1))) if match else ()
    if values == GROUP_NAMES:
        return
    cur.execute("DROP TABLE IF EXISTS user_groups_new")
    cur.execute('''CREATE TABLE user_groups_new (
        user_id INTEGER PRIMARY KEY, username TEXT, telegram_username TEXT,
        group_name TEXT NOT NULL CHECK(group_name IN ('INFRA_DELIVERY', 'INFRA_OPERATION', 'APPS', 'MONITORING'))
    )''')
    cur.execute("SELECT user_id, username, telegram_username, group_name FROM user_groups")
    normalized_rows = []
    for row in cur.fetchall():
        canonical = normalize_group_name(row['group_name'])
        if canonical not in GROUP_NAMES:
            raise ValueError(f"Grup legacy tidak valid: {row['group_name']}")
        normalized_rows.append((row['user_id'], row['username'], row['telegram_username'], canonical))
    cur.executemany("INSERT INTO user_groups_new (user_id, username, telegram_username, group_name) VALUES (?, ?, ?, ?)", normalized_rows)
    cur.execute("DROP TABLE user_groups")
    cur.execute("ALTER TABLE user_groups_new RENAME TO user_groups")

def _init_default_settings(cur):
    """Insert missing canonical settings and remove obsolete legacy keys."""
    for key, value, description in DEFAULT_SETTINGS:
        cur.execute("INSERT OR IGNORE INTO settings (key, value, description) VALUES (?, ?, ?)", (key, value, description))
    cur.execute("DELETE FROM settings WHERE key IN ('max_hari_infra', 'kuota_ce', 'max_hari_ce')")
def set_user_group(user_id, username, telegram_username, group_name):
    """Menetapkan atau memperbarui grup untuk seorang pengguna."""
    group_name = normalize_group_name(group_name)
    if group_name not in GROUP_NAMES:
        raise ValueError(f"Grup tidak valid: {group_name}")
    with connect_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "INSERT OR REPLACE INTO user_groups (user_id, username, telegram_username, group_name) VALUES (?, ?, ?, ?)",
            (user_id, username, telegram_username, group_name)
        )
        conn.commit()

def delete_user_from_group(user_id):
    """Menghapus pengguna dari tabel user_groups."""
    with connect_db() as conn:
        cur = conn.cursor()
        cur.execute("DELETE FROM user_groups WHERE user_id = ?", (user_id,))
        conn.commit()
        return cur.rowcount > 0

def _get_user_group_with_conn(conn, user_id):
    """Mengambil grup ternormalisasi dari seorang pengguna berdasarkan ID menggunakan connection aktif."""
    cur = conn.cursor()
    cur.execute("SELECT group_name FROM user_groups WHERE user_id = ?", (user_id,))
    result = cur.fetchone()
    if not result or not result['group_name']:
        return None
    return normalize_group_name(result['group_name'])

def get_user_group(user_id):
    """Mengambil grup dari seorang pengguna berdasarkan ID."""
    with connect_db() as conn:
        return _get_user_group_with_conn(conn, user_id)

def get_jadwal_by_group(tahun, bulan, group_name):
    """Mengambil semua jadwal untuk grup tertentu dalam sebulan.
    Username diambil dari user_groups sebagai sumber tunggal."""
    start_date = f"{tahun}-{bulan:02d}-01"
    end_date = f"{tahun}-{bulan:02d}-{calendar.monthrange(tahun, bulan)[1]}"
    group_name = normalize_group_name(group_name)
    with connect_db() as conn:
        cur = conn.cursor()
        query = """
            SELECT j.id, j.user_id, j.tanggal, 
                   ug.username, ug.telegram_username
            FROM jadwal j
            JOIN user_groups ug ON j.user_id = ug.user_id
            WHERE j.tanggal BETWEEN ? AND ? AND ug.group_name = ?
        """
        cur.execute(query, (start_date, end_date, group_name.upper()))
        return cur.fetchall()

def get_all_users_in_group(group_name):
    """Mengambil semua data pengguna dalam grup tertentu."""
    group_name = normalize_group_name(group_name)
    with connect_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT user_id, username, telegram_username, group_name FROM user_groups WHERE group_name = ?", (group_name,))
        return cur.fetchall()

def populate_default_config():
    with connect_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM konfigurasi")
        if cur.fetchone()[0] == 0:
            default_configs = [('kuota_per_hari', '2'), ('kuota_weekend', '1')]
            cur.executemany("INSERT INTO konfigurasi (kunci, nilai) VALUES (?, ?)", default_configs)
            conn.commit()
            print("🔧 Konfigurasi default berhasil dimasukkan.")

def format_tanggal_indonesia(tanggal_obj):
    nama_bulan = {1: 'Januari', 2: 'Februari', 3: 'Maret', 4: 'April', 5: 'Mei', 6: 'Juni', 7: 'Juli', 8: 'Agustus', 9: 'September', 10: 'Oktober', 11: 'November', 12: 'Desember'}
    return f"{tanggal_obj.day} {nama_bulan[tanggal_obj.month]} {tanggal_obj.year}"

def get_konfigurasi():
    with connect_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT kunci, nilai FROM konfigurasi")
        return {row['kunci']: row['nilai'] for row in cur.fetchall()}

def update_user_jadwal_for_month(user_id, first_name, telegram_username, list_of_tanggal, tahun, bulan):
    """Atomically replace one user's schedule for a target month."""
    start_of_month = f"{tahun}-{bulan:02d}-01"
    end_of_month = f"{tahun}-{bulan:02d}-{calendar.monthrange(tahun, bulan)[1]}"

    def operation(conn):

        group_name = _get_user_group_with_conn(conn, user_id)
        if not group_name:
            return MutationResult(False, 'invalid_group', 'Anda belum terdaftar di grup mana pun.')
        monthly_limit = _get_monthly_limit_with_conn(conn, group_name)
        try:
            normalized_dates = _normalize_month_dates(list_of_tanggal, tahun, bulan)
        except ValueError as exc:
            return MutationResult(False, 'invalid_dates', str(exc))

        existing_rows = _get_user_jadwal_for_month_with_conn(conn, user_id, tahun, bulan)
        excluded_rows = tuple((user_id, row['tanggal']) for row in existing_rows)
        validation = _validate_month_candidate(
            conn, user_id, group_name, normalized_dates, tahun, bulan,
            excluded_rows=excluded_rows,
        )
        if not validation.ok:
            return validation
        if group_name != 'INFRA_DELIVERY' and len(normalized_dates) > monthly_limit:
            return MutationResult(
                False,
                'monthly_limit',
                f'Jumlah jadwal ({len(normalized_dates)}) melebihi batas bulanan divisi Anda ({monthly_limit}).',
            )

        if _find_date_capacity_conflicts_with_conn(conn, user_id, normalized_dates):
            return MutationResult(False, 'date_conflict')

        cur = conn.cursor()
        cur.execute(
            "DELETE FROM jadwal WHERE user_id = ? AND tanggal BETWEEN ? AND ?",
            (user_id, start_of_month, end_of_month),
        )
        cur.executemany(
            "INSERT INTO jadwal (user_id, username, telegram_username, tanggal) VALUES (?, ?, ?, ?)",
            [(user_id, first_name, telegram_username, tanggal) for tanggal in normalized_dates],
        )
        return MutationResult(True, rows_affected=len(normalized_dates))

    return _run_mutation_with_retry(operation)

def get_bulan_dibuka():
    with connect_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT * FROM status_bulanan WHERE status = 'DIBUKA' ORDER BY tahun ASC, bulan ASC LIMIT 1")
        return cur.fetchone()

def get_bulan_dibuka_list():
    with connect_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT * FROM status_bulanan WHERE status = 'DIBUKA' ORDER BY tahun ASC, bulan ASC")
        return [row_to_dict(row) for row in cur.fetchall()]

def buka_bulan_baru(tahun, bulan, max_open_months=2):
    try:
        with connect_db() as conn:
            cur = conn.cursor()
            cur.execute("SELECT status FROM status_bulanan WHERE tahun = ? AND bulan = ?", (tahun, bulan))
            existing = cur.fetchone()
            if existing and existing['status'] == 'DIBUKA':
                return None

            cur.execute("SELECT COUNT(*) as total FROM status_bulanan WHERE status = 'DIBUKA'")
            if cur.fetchone()['total'] >= max_open_months:
                return 'MAX_OPEN'

            if existing and existing['status'] == 'DITUTUP':
                cur.execute("UPDATE status_bulanan SET status = 'DIBUKA' WHERE tahun = ? AND bulan = ?", (tahun, bulan))
                conn.commit()
                return cur.rowcount

            cur.execute("INSERT INTO status_bulanan (tahun, bulan, status) VALUES (?, ?, 'DIBUKA')", (tahun, bulan))
            conn.commit()
            return cur.lastrowid
    except sqlite3.IntegrityError:
        return None

def get_jadwal_for_month(tahun, bulan):
    """Mengambil jadwal bulanan dengan username dari user_groups."""
    start_date = f"{tahun}-{bulan:02d}-01"
    end_date = f"{tahun}-{bulan:02d}-{calendar.monthrange(tahun, bulan)[1]}"
    with connect_db() as conn:
        cur = conn.cursor()
        query = """
            SELECT j.id, j.user_id, j.tanggal,
                   COALESCE(ug.username, j.username) as username,
                   COALESCE(ug.telegram_username, j.telegram_username) as telegram_username,
                   ug.group_name
            FROM jadwal j
            LEFT JOIN user_groups ug ON j.user_id = ug.user_id
            WHERE j.tanggal BETWEEN ? AND ?
        """
        cur.execute(query, (start_date, end_date))
        return [row_to_dict(row) for row in cur.fetchall()]

def get_user_absensi_in_range(user_id, start_date, end_date):
    with connect_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT tanggal_absen FROM absensi WHERE user_id = ? AND tanggal_absen BETWEEN ? AND ?", (user_id, start_date, end_date))
        return {row['tanggal_absen'] for row in cur.fetchall()}

def set_user_absensi(user_id, list_of_tanggal, tahun, bulan):
    start_of_month = f"{tahun}-{bulan:02d}-01"; end_of_month = f"{tahun}-{bulan:02d}-{calendar.monthrange(tahun, bulan)[1]}"
    with connect_db() as conn:
        try:
            cur = conn.cursor()
            cur.execute("BEGIN TRANSACTION;")
            # Selalu hapus data lama di bulan tersebut terlebih dahulu
            cur.execute("DELETE FROM absensi WHERE user_id = ? AND tanggal_absen BETWEEN ? AND ?", (user_id, start_of_month, end_of_month))
            # Jika ada tanggal baru, masukkan
            if list_of_tanggal:
                data_to_insert = [(user_id, tgl) for tgl in list_of_tanggal]
                cur.executemany("INSERT INTO absensi (user_id, tanggal_absen) VALUES (?, ?)", data_to_insert)
            conn.commit()
        except Exception as e:
            conn.rollback(); print(f"ERROR saat set_user_absensi: {e}")

def _get_user_jadwal_for_month_with_conn(conn, user_id, tahun, bulan):
    start_date = f"{tahun}-{bulan:02d}-01"; end_date = f"{tahun}-{bulan:02d}-{calendar.monthrange(tahun, bulan)[1]}"
    cur = conn.cursor()
    cur.execute("SELECT tanggal FROM jadwal WHERE user_id = ? AND tanggal BETWEEN ? AND ? ORDER BY tanggal ASC", (user_id, start_date, end_date))
    return cur.fetchall()

def get_user_jadwal_for_month(user_id, tahun, bulan):
    with connect_db() as conn:
        return _get_user_jadwal_for_month_with_conn(conn, user_id, tahun, bulan)

def get_jadwal_for_specific_date(tanggal_str):
    """Mengambil jadwal untuk tanggal tertentu dengan username dari user_groups."""
    with connect_db() as conn:
        cur = conn.cursor()
        query = """
            SELECT j.id, j.user_id, j.tanggal,
                   COALESCE(ug.username, j.username) as username,
                   COALESCE(ug.telegram_username, j.telegram_username) as telegram_username,
                   ug.group_name
            FROM jadwal j
            LEFT JOIN user_groups ug ON j.user_id = ug.user_id
            WHERE j.tanggal = ?
        """
        cur.execute(query, (tanggal_str,))
        return [row_to_dict(row) for row in cur.fetchall()]

def get_user_by_telegram_username(username):
    """Mengambil user berdasarkan telegram username dari user_groups."""
    clean_username = username.lstrip('@')
    with connect_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT user_id, username, telegram_username FROM user_groups WHERE telegram_username = ? COLLATE NOCASE LIMIT 1",
            (clean_username,)
        )
        return row_to_dict(cur.fetchone())

def create_tukar_request(user_a_id, user_a_username, user_b_id, tanggal_a, tanggal_b):
    waktu = datetime.now(pytz.timezone("Asia/Makassar")).strftime('%Y-%m-%d %H:%M:%S')
    with connect_db() as conn:
        cur = conn.cursor()
        cur.execute("""INSERT INTO tukar_requests (user_a_id, user_a_username, user_b_id, tanggal_a, tanggal_b, status, waktu_request) VALUES (?, ?, ?, ?, ?, 'PENDING', ?)""", (user_a_id, user_a_username, user_b_id, tanggal_a, tanggal_b, waktu))
        conn.commit()
        return cur.lastrowid

def _get_tukar_request_by_id_with_conn(conn, request_id):
    cur = conn.cursor()
    cur.execute("SELECT * FROM tukar_requests WHERE id = ?", (request_id,))
    return row_to_dict(cur.fetchone())

def get_tukar_request_by_id(request_id):
    with connect_db() as conn:
        return _get_tukar_request_by_id_with_conn(conn, request_id)

def validate_swap_date_type(tanggal_a, tanggal_b):
    """Pastikan tukar jadwal tidak mengubah tipe hari weekend/weekday."""
    a_is_weekend = get_weekend_monthly_limit_key(tanggal_a) is not None
    b_is_weekend = get_weekend_monthly_limit_key(tanggal_b) is not None
    if a_is_weekend != b_is_weekend:
        return False, "Tukar jadwal beda tipe hari tidak diperbolehkan. Weekend hanya bisa ditukar dengan weekend, dan weekday hanya dengan weekday."
    return True, None

def execute_swap(request_id):
    """Menukar jadwal antara dua user secara atomik."""
    def operation(conn):
        req = _get_tukar_request_by_id_with_conn(conn, request_id)
        if not req or req['status'] != 'PENDING':
            return MutationResult(False, 'stale_request', 'Permintaan tukar jadwal tidak ditemukan atau sudah tidak pending.')

        tanggal_a = req['tanggal_a']
        tanggal_b = req['tanggal_b']

        try:
            dt_a = datetime.strptime(tanggal_a, '%Y-%m-%d').date()
            dt_b = datetime.strptime(tanggal_b, '%Y-%m-%d').date()
        except (ValueError, TypeError):
            return MutationResult(False, 'invalid_dates', 'Format tanggal tidak valid.')

        if tanggal_a == tanggal_b:
            return MutationResult(False, 'same_date', 'Tanggal yang ditukar tidak boleh sama.')

        date_type_valid, date_type_error = validate_swap_date_type(tanggal_a, tanggal_b)
        if not date_type_valid:
            return MutationResult(False, 'invalid_date_type', date_type_error)

        cur = conn.cursor()
        cur.execute("SELECT * FROM jadwal WHERE user_id = ? AND tanggal = ?", (req['user_a_id'], tanggal_a))
        source_row_a = cur.fetchone()
        cur.execute("SELECT * FROM jadwal WHERE user_id = ? AND tanggal = ?", (req['user_b_id'], tanggal_b))
        source_row_b = cur.fetchone()

        if not source_row_a or not source_row_b:
            return MutationResult(False, 'stale_request', 'Jadwal asal untuk pertukaran sudah tidak tersedia.')

        cur.execute("SELECT user_id, tanggal FROM jadwal WHERE tanggal = ?", (tanggal_a,))
        rows_on_date_a = cur.fetchall()
        remaining_a = [r for r in rows_on_date_a if not (r['user_id'] == req['user_a_id'] and r['tanggal'] == tanggal_a)]
        if remaining_a:
            return MutationResult(False, 'swap_conflict', f'Terdapat jadwal lain pada tanggal {tanggal_a}.')

        cur.execute("SELECT user_id, tanggal FROM jadwal WHERE tanggal = ?", (tanggal_b,))
        rows_on_date_b = cur.fetchall()
        remaining_b = [r for r in rows_on_date_b if not (r['user_id'] == req['user_b_id'] and r['tanggal'] == tanggal_b)]
        if remaining_b:
            return MutationResult(False, 'swap_conflict', f'Terdapat jadwal lain pada tanggal {tanggal_b}.')

        cur.execute("SELECT user_id, username, telegram_username, group_name FROM user_groups WHERE user_id = ?", (req['user_a_id'],))
        user_a_info = cur.fetchone()
        cur.execute("SELECT user_id, username, telegram_username, group_name FROM user_groups WHERE user_id = ?", (req['user_b_id'],))
        user_b_info = cur.fetchone()

        if not user_a_info or not user_b_info:
            return MutationResult(False, 'user_not_found', 'Data user tidak ditemukan di user_groups.')

        group_a = normalize_group_name(user_a_info['group_name'])
        group_b = normalize_group_name(user_b_info['group_name'])

        affected_months = {
            (dt_a.year, dt_a.month),
            (dt_b.year, dt_b.month),
        }

        excluded_source_rows = (
            (req['user_a_id'], tanggal_a),
            (req['user_b_id'], tanggal_b),
        )

        for yr, mo in affected_months:
            start_date = f"{yr}-{mo:02d}-01"
            end_date = f"{yr}-{mo:02d}-{calendar.monthrange(yr, mo)[1]}"

            cur.execute("SELECT tanggal FROM jadwal WHERE user_id = ? AND tanggal BETWEEN ? AND ?", (req['user_a_id'], start_date, end_date))
            user_a_existing = [r['tanggal'] for r in cur.fetchall()]

            cur.execute("SELECT tanggal FROM jadwal WHERE user_id = ? AND tanggal BETWEEN ? AND ?", (req['user_b_id'], start_date, end_date))
            user_b_existing = [r['tanggal'] for r in cur.fetchall()]

            user_a_post = [t for t in user_a_existing if t != tanggal_a]
            if dt_b.year == yr and dt_b.month == mo:
                if tanggal_b in user_a_post:
                    return MutationResult(False, 'duplicate_date', f'User A sudah memiliki jadwal pada tanggal {tanggal_b}.')
                user_a_post.append(tanggal_b)

            user_b_post = [t for t in user_b_existing if t != tanggal_b]
            if dt_a.year == yr and dt_a.month == mo:
                if tanggal_a in user_b_post:
                    return MutationResult(False, 'duplicate_date', f'User B sudah memiliki jadwal pada tanggal {tanggal_a}.')
                user_b_post.append(tanggal_a)

            user_a_post = sorted(user_a_post)
            user_b_post = sorted(user_b_post)

            val_a = _validate_month_candidate(conn, req['user_a_id'], group_a, user_a_post, yr, mo, excluded_rows=excluded_source_rows)
            if not val_a.ok:
                return val_a

            val_b = _validate_month_candidate(conn, req['user_b_id'], group_b, user_b_post, yr, mo, excluded_rows=excluded_source_rows)
            if not val_b.ok:
                return val_b

        cur.execute(
            "UPDATE jadwal SET user_id = ?, username = ?, telegram_username = ? WHERE user_id = ? AND tanggal = ?",
            (req['user_b_id'], user_b_info['username'], user_b_info['telegram_username'], req['user_a_id'], tanggal_a)
        )
        if cur.rowcount != 1:
            return MutationResult(False, 'stale_request', 'Gagal memperbarui jadwal User A.')

        cur.execute(
            "UPDATE jadwal SET user_id = ?, username = ?, telegram_username = ? WHERE user_id = ? AND tanggal = ?",
            (req['user_a_id'], user_a_info['username'], user_a_info['telegram_username'], req['user_b_id'], tanggal_b)
        )
        if cur.rowcount != 1:
            return MutationResult(False, 'stale_request', 'Gagal memperbarui jadwal User B.')

        cur.execute("UPDATE tukar_requests SET status = 'APPROVED' WHERE id = ?", (request_id,))
        if cur.rowcount != 1:
            return MutationResult(False, 'stale_request', 'Gagal memperbarui status permintaan tukar jadwal.')

        return MutationResult(True, rows_affected=2)

    return _run_mutation_with_retry(operation)

def update_tukar_request_status(request_id, status):
    with connect_db() as conn:
        cur = conn.cursor()
        cur.execute("UPDATE tukar_requests SET status = ? WHERE id = ?", (status, request_id))
        conn.commit()
    
# --- PERUBAHAN DI SINI: Memperbaiki fungsi yang error di scheduler ---
def get_all_absensi_in_range(start_date, end_date):
    """
    Mengambil semua data absensi (cuti) dari semua pengguna
    dalam rentang tanggal yang diberikan. Username dari user_groups.
    """
    query = """
        SELECT
            a.tanggal_absen AS tanggal,
            a.user_id AS user_id,
            ug.username
        FROM absensi a
        LEFT JOIN user_groups ug ON a.user_id = ug.user_id
        WHERE a.tanggal_absen BETWEEN ? AND ?
        ORDER BY a.tanggal_absen;
    """
    with connect_db() as conn:
        cursor = conn.cursor()
        cursor.execute(query, (start_date, end_date))
        # Filter out results where username is None (user not in user_groups)
        return [dict(row) for row in cursor.fetchall() if row['username'] is not None]
        
def tutup_bulan_aktif(tahun, bulan):
    """Mengubah status bulan yang 'DIBUKA' menjadi 'DITUTUP'."""
    with connect_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "UPDATE status_bulanan SET status = 'DITUTUP' WHERE tahun = ? AND bulan = ? AND status = 'DIBUKA'",
            (tahun, bulan)
        )
        conn.commit()
        # Mengembalikan jumlah baris yang diubah. Jika 1, berarti berhasil.
        return cur.rowcount

# NOTE: get_user_group dan get_jadwal_by_group sudah didefinisikan di atas (line ~104 dan ~112)


def get_all_registered_users():
    """Mengambil semua pengguna yang terdaftar di tabel user_groups."""
    with connect_db() as conn:
        cur = conn.cursor()
        # Mengembalikan mapping biasa agar pemanggil dapat memakai akses indeks dan .get().
        cur.execute("SELECT user_id, telegram_username FROM user_groups")
        return [row_to_dict(row) for row in cur.fetchall()]

def get_users_with_schedule_in_range(start_date, end_date):
    """Mengambil daftar unik user_id yang memiliki jadwal dalam rentang tanggal."""
    with connect_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT DISTINCT user_id FROM jadwal WHERE tanggal BETWEEN ? AND ?", (start_date, end_date))
        # Mengembalikan sebuah set untuk perbandingan yang efisien
        return {row['user_id'] for row in cur.fetchall()}
        
def delete_user_jadwal_on_dates(user_id, list_of_tanggal_to_delete):
    """Menghapus jadwal pengguna pada tanggal-tanggal yang ditentukan secara atomik."""
    if not list_of_tanggal_to_delete:
        return MutationResult(True, rows_affected=0)

    def operation(conn):
        seen = set()
        parsed_dates = []
        for tgl in list_of_tanggal_to_delete:
            try:
                dt = datetime.strptime(tgl, '%Y-%m-%d').date()
            except (ValueError, TypeError):
                return MutationResult(False, 'invalid_dates', f'Format tanggal tidak valid: {tgl}')
            tgl_str = dt.strftime('%Y-%m-%d')
            if tgl_str in seen:
                return MutationResult(False, 'invalid_dates', f'Duplikat tanggal terdeteksi: {tgl_str}')
            seen.add(tgl_str)
            parsed_dates.append(tgl_str)

        cur = conn.cursor()
        placeholders = ', '.join('?' for _ in parsed_dates)
        query = f"SELECT tanggal FROM jadwal WHERE user_id = ? AND tanggal IN ({placeholders})"
        cur.execute(query, [user_id] + parsed_dates)
        existing_dates = {row['tanggal'] for row in cur.fetchall()}

        if len(existing_dates) != len(parsed_dates):
            return MutationResult(False, 'stale_schedule', 'Satu atau lebih jadwal yang akan dibatalkan sudah tidak tersedia.')

        delete_query = f"DELETE FROM jadwal WHERE user_id = ? AND tanggal IN ({placeholders})"
        cur.execute(delete_query, [user_id] + parsed_dates)
        if cur.rowcount != len(parsed_dates):
            return MutationResult(False, 'stale_schedule', 'Gagal menghapus jadwal yang diminta.')

        return MutationResult(True, rows_affected=cur.rowcount)

    return _run_mutation_with_retry(operation)


# =============================================================================
# SETTINGS FUNCTIONS (untuk kuota dinamis)
# =============================================================================

def _get_setting_with_conn(conn, key, default=None):
    """Mengambil nilai setting dari database menggunakan connection aktif."""
    cur = conn.cursor()
    cur.execute("SELECT value FROM settings WHERE key = ?", (key,))
    result = cur.fetchone()
    return result['value'] if result else default

def get_setting(key, default=None):
    """Mengambil nilai setting dari database."""
    with connect_db() as conn:
        return _get_setting_with_conn(conn, key, default)

def set_setting(key, value, description=None):
    """Menyimpan atau memperbarui setting."""
    with connect_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "INSERT OR REPLACE INTO settings (key, value, description) VALUES (?, ?, ?)",
            (key, str(value), description)
        )
        conn.commit()

def get_all_settings():
    """Mengambil semua settings sebagai dictionary."""
    with connect_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT key, value, description FROM settings")
        return {row['key']: {'value': row['value'], 'description': row['description']} for row in cur.fetchall()}

def _get_group_quota_with_conn(conn, group_name):
    """Mengambil kuota harian untuk divisi tertentu menggunakan connection aktif."""
    canonical = normalize_group_name(group_name)
    setting_key = GROUP_QUOTA_SETTING_KEYS.get(canonical)
    default_quota = GROUP_DEFAULT_QUOTAS.get(canonical, 1)
    if not setting_key:
        return default_quota
    try:
        return max(0, int(_get_setting_with_conn(conn, setting_key, default_quota)))
    except (TypeError, ValueError):
        return default_quota

def get_group_quota(group_name):
    """Mengambil kuota harian untuk divisi tertentu."""
    with connect_db() as conn:
        return _get_group_quota_with_conn(conn, group_name)

def _get_monthly_limit_with_conn(conn, group_name):
    """Mengambil batas bulanan untuk divisi tertentu menggunakan connection aktif."""
    canonical = normalize_group_name(group_name)
    if canonical == 'INFRA_DELIVERY':
        return 1
    key = MONTHLY_LIMIT_SETTING_KEYS.get(canonical)
    default = MONTHLY_DEFAULT_LIMITS.get(canonical, 31)
    try:
        return max(0, int(_get_setting_with_conn(conn, key, default))) if key else default
    except (TypeError, ValueError):
        return default

def get_monthly_limit_for_group(group_name):
    with connect_db() as conn:
        return _get_monthly_limit_with_conn(conn, group_name)


def get_monthly_cap_for_group(group_name):
    """Batas jumlah tanggal per bulan untuk satu divisi (sama dengan gate simpan)."""
    with connect_db() as conn:
        canonical = normalize_group_name(group_name)
        return 1 if canonical == 'INFRA_DELIVERY' else _get_monthly_limit_with_conn(conn, canonical)

WEEKEND_MONTHLY_SLOTS = 2  # 1 Sabtu + 1 Minggu per bulan (validate_weekend_monthly_limits)

def _get_weekday_allowance_with_conn(conn, group_name):
    """Jatah weekday per bulan (turunan Maksimal Hari/Bulan) menggunakan connection aktif."""
    canonical = normalize_group_name(group_name)
    if canonical not in GROUP_NAMES:
        return 2
    monthly_limit = _get_monthly_limit_with_conn(conn, canonical)
    return max(2, monthly_limit - WEEKEND_MONTHLY_SLOTS)

def get_weekday_allowance_for_group(group_name):
    """Jatah weekday per bulan mengikuti Maksimal Hari/Bulan grup.

    max_hari N dengan 2 slot weekend => jatah weekday = max(2, N - 2), sehingga
    Maksimal Hari/Bulan yang dikonfigurasi di webapps selalu bisa dicapai.
    Grup tidak dikenal (belum terdaftar) memakai jatah lama yaitu 2.
    """
    with connect_db() as conn:
        return _get_weekday_allowance_with_conn(conn, group_name)

def date_is_taken(tanggal, user_id):
    """True bila slot tanggal ini sudah penuh untuk user (kapasitas = Batasan Harian)."""
    with connect_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT COUNT(*) AS n FROM jadwal WHERE tanggal = ? AND user_id != ?",
            (tanggal, user_id),
        )
        others = cur.fetchone()['n']
        return others >= _get_daily_limit_with_conn(conn, tanggal)


def get_date_capacity(tanggal):
    """Kapasitas tanggal untuk tampilan web/kalender: kapasitas = Batasan Harian (default 1)."""
    limit = get_daily_limit(tanggal)
    current = get_assignment_count_for_date(tanggal)
    return {'limit': limit, 'current': current, 'is_full': current >= limit}

def _get_group_assignment_count_for_date_with_conn(conn, tanggal, group_name, exclude_user_id=None):
    """Menghitung jumlah jadwal divisi pada tanggal tertentu menggunakan connection aktif."""
    group_name = normalize_group_name(group_name)
    cur = conn.cursor()
    params = [tanggal, group_name]
    exclude_clause = ''
    if exclude_user_id is not None:
        exclude_clause = 'AND j.user_id != ?'
        params.append(exclude_user_id)
    cur.execute(f"""
        SELECT COUNT(*) as count
        FROM jadwal j
        JOIN user_groups ug ON j.user_id = ug.user_id
        WHERE j.tanggal = ? AND ug.group_name = ?
        {exclude_clause}
    """, params)
    result = cur.fetchone()
    return result['count'] if result else 0

def get_group_assignment_count_for_date(tanggal, group_name, exclude_user_id=None):
    """Menghitung jumlah jadwal divisi pada tanggal tertentu."""
    with connect_db() as conn:
        return _get_group_assignment_count_for_date_with_conn(conn, tanggal, group_name, exclude_user_id)

def get_group_quota_status_for_date(tanggal):
    """Mengambil status kuota semua divisi untuk satu tanggal."""
    status = {}
    for group_name in ACTIVE_GROUP_NAMES:
        canonical = normalize_group_name(group_name)
        limit = get_group_quota(canonical)
        current = get_group_assignment_count_for_date(tanggal, canonical)
        status[canonical] = {
            'limit': limit,
            'current': current,
            'remaining': max(0, limit - current),
            'is_full': current >= limit,
        }
    return status

def can_add_user_to_group_quota(user_id, tanggal):
    """Cek apakah user masih boleh ditambahkan sesuai kuota divisinya."""
    group_name = get_user_group(user_id)
    if not group_name:
        return False, 'UNKNOWN', 0, 0

    limit = get_group_quota(group_name)
    current_without_user = get_group_assignment_count_for_date(
        tanggal,
        group_name,
        exclude_user_id=user_id
    )
    return current_without_user < limit, group_name, current_without_user, limit

# =============================================================================
# ADMIN USER FUNCTIONS (untuk web dashboard login)
# =============================================================================

BCRYPT_MAX_BYTES = 72
_DUMMY_PASSWORD_HASH = None


def _password_bytes(password):
    """bcrypt hanya memakai 72 byte pertama dan menolak input yang lebih panjang."""
    return str(password or '').encode('utf-8')[:BCRYPT_MAX_BYTES]


def _dummy_bcrypt_check(password):
    """Samakan waktu respons saat username tidak ada, supaya username tak bisa dienumerasi."""
    global _DUMMY_PASSWORD_HASH
    import bcrypt
    if _DUMMY_PASSWORD_HASH is None:
        _DUMMY_PASSWORD_HASH = bcrypt.hashpw(b'placeholder', bcrypt.gensalt())
    bcrypt.checkpw(_password_bytes(password), _DUMMY_PASSWORD_HASH)


def add_admin_user(username, password, role='admin'):
    """Menambahkan user dashboard baru dengan password ter-hash dan role."""
    import bcrypt
    role = normalize_admin_role(role)
    password_hash = bcrypt.hashpw(_password_bytes(password), bcrypt.gensalt()).decode('utf-8')
    created_at = datetime.now(pytz.timezone("Asia/Makassar")).strftime('%Y-%m-%d %H:%M:%S')
    try:
        with connect_db() as conn:
            cur = conn.cursor()
            cur.execute(
                "INSERT INTO admin_users (username, password_hash, role, created_at) VALUES (?, ?, ?, ?)",
                (username, password_hash, role, created_at)
            )
            conn.commit()
            return True
    except sqlite3.IntegrityError:
        return False

def verify_admin(username, password):
    """Verifikasi kredensial admin. Return admin data jika valid, None jika tidak."""
    import bcrypt
    with connect_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT * FROM admin_users WHERE username = ?", (username,))
        admin = cur.fetchone()
        if admin:
            if bcrypt.checkpw(_password_bytes(password), admin['password_hash'].encode('utf-8')):
                return row_to_dict(admin)
            return None

    _dummy_bcrypt_check(password)
    return None

def get_admin_by_username(username):
    """Mengambil data admin berdasarkan username."""
    with connect_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT id, username, role, created_at FROM admin_users WHERE username = ?", (username,))
        result = cur.fetchone()
        return row_to_dict(result) if result else None

def update_admin_password(username, new_password):
    """Memperbarui password admin."""
    import bcrypt
    password_hash = bcrypt.hashpw(_password_bytes(new_password), bcrypt.gensalt()).decode('utf-8')
    with connect_db() as conn:
        cur = conn.cursor()
        cur.execute("UPDATE admin_users SET password_hash = ? WHERE username = ?", (password_hash, username))
        conn.commit()
        return cur.rowcount > 0

def get_all_admin_users():
    """Mengambil semua admin users (tanpa password)."""
    with connect_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT id, username, role, created_at FROM admin_users ORDER BY id ASC")
        return [row_to_dict(row) for row in cur.fetchall()]

def delete_admin_user(admin_id):
    """Menghapus admin user berdasarkan ID."""
    with connect_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT role FROM admin_users WHERE id = ?", (admin_id,))
        target = cur.fetchone()
        if target and target['role'] == 'super_admin':
            cur.execute("SELECT COUNT(*) FROM admin_users WHERE role = 'super_admin'")
            if cur.fetchone()[0] <= 1:
                return False
        cur.execute("DELETE FROM admin_users WHERE id = ?", (admin_id,))
        conn.commit()
        return cur.rowcount > 0

def update_admin_role(admin_id, role):
    """Memperbarui role user dashboard."""
    role = normalize_admin_role(role)
    with connect_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT role FROM admin_users WHERE id = ?", (admin_id,))
        target = cur.fetchone()
        if not target:
            return False

        if target['role'] == 'super_admin' and role != 'super_admin':
            cur.execute("SELECT COUNT(*) FROM admin_users WHERE role = 'super_admin'")
            if cur.fetchone()[0] <= 1:
                return False

        cur.execute("UPDATE admin_users SET role = ? WHERE id = ?", (role, admin_id))
        conn.commit()
        return cur.rowcount > 0

def init_default_admin():
    """Pastikan ada super admin; buat akun 'admin' hanya bila DEFAULT_ADMIN_PASSWORD di-set."""
    with connect_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM admin_users")
        has_admin = cur.fetchone()[0] > 0

    if not has_admin:
        password = os.environ.get('DEFAULT_ADMIN_PASSWORD')
        if not password:
            print("⚠️  Belum ada admin dashboard. Set DEFAULT_ADMIN_PASSWORD lalu jalankan ulang untuk membuat akun 'admin'.")
            return
        add_admin_user('admin', password, 'super_admin')
        print("🔐 Admin default dibuat dari DEFAULT_ADMIN_PASSWORD.")
        return

    with connect_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM admin_users WHERE role = 'super_admin'")
        if cur.fetchone()[0] == 0:
            cur.execute("UPDATE admin_users SET role = 'super_admin' WHERE username = 'admin'")
            if cur.rowcount == 0:
                cur.execute("UPDATE admin_users SET role = 'super_admin' WHERE id = (SELECT MIN(id) FROM admin_users)")
            conn.commit()
            print("🔐 Super admin default berhasil dipastikan.")

# =============================================================================
# JADWAL MANUAL FUNCTIONS (untuk input jadwal via web)
# =============================================================================

def add_jadwal_manual(user_id, username, telegram_username, tanggal):
    """Menambahkan jadwal secara manual oleh admin.

    Weekend (Sabtu/Minggu): admin web diizinkan mengisi user secara bebas,
    melewati kuota divisi, batas 1x Sabtu/Minggu per bulan, dan validasi balance.
    Weekday: mengikuti aturan kuota divisi seperti biasa.
    Semua cek dan insert berjalan dalam satu transaksi (BEGIN IMMEDIATE) agar
    dua admin yang menyimpan bersamaan tidak bisa melewati kuota.
    """
    is_weekend = datetime.strptime(tanggal, '%Y-%m-%d').date().weekday() in (5, 6)

    def operation(conn):
        cur = conn.cursor()
        cur.execute(
            "SELECT 1 FROM jadwal WHERE user_id = ? AND tanggal = ?",
            (user_id, tanggal),
        )
        if cur.fetchone():
            return MutationResult(False, 'duplicate')

        if not is_weekend:
            group_name = _get_user_group_with_conn(conn, user_id)
            if not group_name:
                return MutationResult(False, 'invalid_group')
            limit = _get_group_quota_with_conn(conn, group_name)
            current = _get_group_assignment_count_for_date_with_conn(
                conn, tanggal, group_name, exclude_user_id=user_id
            )
            if current >= limit:
                return MutationResult(False, 'quota_full')

            target_date = datetime.strptime(tanggal, '%Y-%m-%d').date()
            existing = [
                row['tanggal']
                for row in _get_user_jadwal_for_month_with_conn(conn, user_id, target_date.year, target_date.month)
            ]
            if tanggal not in existing:
                existing.append(tanggal)
            weekend_full = _is_weekend_fallback_active_for_user_with_conn(
                conn, user_id, target_date.year, target_date.month
            )
            balance_valid, _ = validate_weekday_weekend_balance(
                existing,
                weekday_limit=_get_weekday_allowance_with_conn(conn, group_name),
                weekend_full=weekend_full,
            )
            if not balance_valid:
                return MutationResult(False, 'weekday_balance')

        cur.execute(
            "INSERT INTO jadwal (user_id, username, telegram_username, tanggal) VALUES (?, ?, ?, ?)",
            (user_id, username, telegram_username, tanggal),
        )
        return MutationResult(True, rows_affected=1)

    return _run_mutation_with_retry(operation).ok

def delete_jadwal_by_id(jadwal_id):
    """Menghapus jadwal berdasarkan ID."""
    with connect_db() as conn:
        cur = conn.cursor()
        cur.execute("DELETE FROM jadwal WHERE id = ?", (jadwal_id,))
        conn.commit()
        return cur.rowcount > 0

# =============================================================================
# DAILY LIMITS FUNCTIONS
# =============================================================================

def set_daily_limit(tanggal, max_assignments):
    """Menetapkan batasan jumlah assignment untuk tanggal tertentu."""
    waktu = datetime.now(pytz.timezone("Asia/Makassar")).strftime('%Y-%m-%d %H:%M:%S')
    with connect_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "INSERT OR REPLACE INTO daily_limits (tanggal, max_assignments, created_at, updated_at) VALUES (?, ?, ?, ?)",
            (tanggal, max_assignments, waktu, waktu)
        )
        conn.commit()
        return cur.rowcount > 0

def _get_daily_limit_with_conn(conn, tanggal, default_limit=1):
    """Mengambil batasan untuk tanggal tertentu menggunakan connection aktif."""
    cur = conn.cursor()
    cur.execute("SELECT max_assignments FROM daily_limits WHERE tanggal = ?", (tanggal,))
    result = cur.fetchone()
    if result is not None:
        try:
            val = result['max_assignments'] if hasattr(result, '__getitem__') else result[0]
            return int(val)
        except (ValueError, TypeError, IndexError, KeyError):
            return default_limit
    return default_limit
def get_daily_limit(tanggal, default_limit=1):
    """Mengambil batasan untuk tanggal tertentu. Jika tidak ada, kembalikan default."""
    with connect_db() as conn:
        return _get_daily_limit_with_conn(conn, tanggal, default_limit)
def get_all_daily_limits():
    """Mengambil semua batasan harian."""
    with connect_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT tanggal, max_assignments, created_at, updated_at FROM daily_limits ORDER BY tanggal")
        return [dict(row) for row in cur.fetchall()]

def delete_daily_limit(tanggal):
    """Menghapus batasan untuk tanggal tertentu."""
    with connect_db() as conn:
        cur = conn.cursor()
        cur.execute("DELETE FROM daily_limits WHERE tanggal = ?", (tanggal,))
        conn.commit()
        return cur.rowcount > 0

def _get_assignment_count_for_date_with_conn(conn, tanggal, excluded_rows=()):
    """Menghitung jumlah assignment yang sudah ada untuk tanggal tertentu menggunakan connection aktif,
    mengecualikan pasangan (user_id, tanggal) tertentu."""
    cur = conn.cursor()
    cur.execute("SELECT user_id, tanggal FROM jadwal WHERE tanggal = ?", (tanggal,))
    rows = cur.fetchall()
    if not rows:
        return 0
    if not excluded_rows:
        return len(rows)
    excluded_set = set(excluded_rows)
    count = sum(1 for row in rows if (row['user_id'], row['tanggal']) not in excluded_set)
    return count

def get_assignment_count_for_date(tanggal):
    """Menghitung jumlah assignment yang sudah ada untuk tanggal tertentu."""
    with connect_db() as conn:
        return _get_assignment_count_for_date_with_conn(conn, tanggal)
def is_date_full(tanggal, default_limit=1):
    """Mengecek apakah tanggal sudah penuh berdasarkan batasan."""
    limit = get_daily_limit(tanggal, default_limit)
    current_count = get_assignment_count_for_date(tanggal)
    return current_count >= limit

def get_weekend_monthly_limit_key(tanggal):
    """Return (year, month, weekday) untuk Sabtu/Minggu, atau None untuk weekday."""
    tanggal_obj = datetime.strptime(tanggal, '%Y-%m-%d').date()
    if tanggal_obj.weekday() not in (5, 6):
        return None
    return tanggal_obj.year, tanggal_obj.month, tanggal_obj.weekday()

def validate_weekend_monthly_limits(list_of_tanggal, limit=1):
    """Pastikan tiap user hanya punya 1 Sabtu dan 1 Minggu per bulan."""
    counts = {}
    for tanggal in list_of_tanggal:
        key = get_weekend_monthly_limit_key(tanggal)
        if not key:
            continue
        counts[key] = counts.get(key, 0) + 1
        if counts[key] > limit:
            nama_hari = 'Sabtu' if key[2] == 5 else 'Minggu'
            return False, f"Maksimal {limit} {nama_hari} per bulan."
    return True, None

def validate_weekday_weekend_balance(list_of_tanggal, weekday_limit=2, weekend_full=False):
    """Pastikan tiap user maksimal mengambil weekday sesuai kondisi bulan.

    Weekend divalidasi terpisah oleh validate_weekend_monthly_limits().
    weekday_limit berasal dari get_weekday_allowance_for_group() (turunan
    Maksimal Hari/Bulan, default 2). Fallback: jika slot weekend tersisa sudah
    penuh, user boleh mengambil 1 weekday ekstra agar tetap bisa memenuhi jadwal.
    """
    effective_weekday_limit = weekday_limit + (1 if weekend_full else 0)
    monthly_counts = {}
    for tanggal in list_of_tanggal:
        tanggal_obj = datetime.strptime(tanggal, '%Y-%m-%d').date()
        month_key = (tanggal_obj.year, tanggal_obj.month)
        counts = monthly_counts.setdefault(month_key, {'weekday': 0})
        if not get_weekend_monthly_limit_key(tanggal):
            counts['weekday'] += 1

    for counts in monthly_counts.values():
        if counts['weekday'] > effective_weekday_limit:
            return False, f"Anda sudah memilih maksimal {effective_weekday_limit} jadwal weekday bulan ini."
    return True, None

def _is_weekend_fallback_active_for_user_with_conn(conn, user_id, tahun, bulan, candidate_dates=None, excluded_rows=()):
    """Cek apakah user boleh fallback 3 weekday karena tipe weekend jatahnya habis menggunakan connection aktif.

    1. If candidate_dates is supplied, derive the user's already-selected weekend types from that final list;
       otherwise read the user's rows through conn.
    2. Determine remaining weekend types (5 and 6 minus selected types); if none remain, return False.
    3. For every Saturday/Sunday in the month, apply the one-per-date fill gate through conn: the date is
       available when no OTHER user's row remains there, excluding the excluded_rows (user_id, tanggal)
       pairs that will disappear during the mutation.
    4. Return True only when every date for each remaining type is taken.
    """
    user_weekend_types = set()
    if candidate_dates is not None:
        for tgl in candidate_dates:
            key = get_weekend_monthly_limit_key(tgl)
            if key is not None and key[0] == tahun and key[1] == bulan:
                user_weekend_types.add(key[2])
    else:
        rows = _get_user_jadwal_for_month_with_conn(conn, user_id, tahun, bulan)
        for row in rows:
            key = get_weekend_monthly_limit_key(row['tanggal'])
            if key is not None:
                user_weekend_types.add(key[2])

    remaining_weekend_types = {5, 6} - user_weekend_types
    if not remaining_weekend_types:
        return False

    weekend_availability = {weekday: False for weekday in remaining_weekend_types}
    for day in range(1, calendar.monthrange(tahun, bulan)[1] + 1):
        tanggal_obj = datetime(tahun, bulan, day).date()
        weekday = tanggal_obj.weekday()
        if weekday not in weekend_availability:
            continue

        tanggal = tanggal_obj.strftime('%Y-%m-%d')
        # Ketersediaan memakai gerbang yang sama dengan isi jadwal: satu-per-
        # tanggal. Tanggal masih terbuka untuk user ini jika belum ada baris
        # user LAIN (baris yang di-exclude karena akan hilang dihitung terhapus).
        cur = conn.cursor()
        cur.execute(
            "SELECT user_id, tanggal FROM jadwal WHERE tanggal = ? AND user_id != ?",
            (tanggal, user_id)
        )
        excluded_set = set(excluded_rows)
        other_rows = [
            row for row in cur.fetchall()
            if (row['user_id'], row['tanggal']) not in excluded_set
        ]
        if not other_rows:
            weekend_availability[weekday] = True

    return not any(weekend_availability.values())

def is_weekend_fallback_active_for_user(user_id, tahun, bulan):
    """Cek apakah user boleh fallback 3 weekday karena tipe weekend jatahnya habis.

    Jika user sudah punya Sabtu, maka hanya Minggu yang relevan. Jika user sudah punya
    Minggu, maka hanya Sabtu yang relevan. Fallback aktif saat semua tipe weekend yang
    masih boleh diambil user sudah tidak punya slot kosong menurut gerbang isi yang
    sama (satu-per-tanggal: belum ada baris user lain pada tanggal tersebut).
    """
    with connect_db() as conn:
        return _is_weekend_fallback_active_for_user_with_conn(conn, user_id, tahun, bulan)

def _normalize_month_dates(list_of_tanggal, tahun, bulan):
    """Parses %Y-%m-%d, rejects duplicates, rejects dates outside the target month,
    and returns sorted unique strings, or raises ValueError."""
    if not list_of_tanggal:
        return []
    seen = set()
    normalized = []
    for tgl in list_of_tanggal:
        try:
            dt = datetime.strptime(tgl, '%Y-%m-%d').date()
        except (ValueError, TypeError):
            raise ValueError(f"Format tanggal tidak valid: {tgl}")
        if dt.year != tahun or dt.month != bulan:
            raise ValueError(f"Tanggal {tgl} di luar bulan target ({tahun}-{bulan:02d})")
        tgl_str = dt.strftime('%Y-%m-%d')
        if tgl_str in seen:
            raise ValueError(f"Duplikat tanggal terdeteksi: {tgl_str}")
        seen.add(tgl_str)
        normalized.append(tgl_str)
    normalized.sort()
    return normalized

def _find_date_capacity_conflicts_with_conn(conn, user_id, dates):
    """Daftar tanggal yang slotnya sudah penuh oleh anggota lain (kapasitas Batasan Harian)."""
    if not dates:
        return []
    placeholders = ', '.join('?' for _ in dates)
    cur = conn.cursor()
    cur.execute(
        f"SELECT tanggal, COUNT(*) AS n FROM jadwal WHERE tanggal IN ({placeholders}) AND user_id != ? GROUP BY tanggal",
        list(dates) + [user_id],
    )
    others = {row['tanggal']: row['n'] for row in cur.fetchall()}
    return [tanggal for tanggal in dates if others.get(tanggal, 0) >= _get_daily_limit_with_conn(conn, tanggal)]

def _validate_month_candidate(conn, user_id, group_name, normalized_dates, tahun, bulan, excluded_rows=()):
    """Checks Delivery exact-one, other monthly limits, weekend monthly limits,
    weekday/weekend balance using the connection-aware fallback, and returns the first specific MutationResult failure."""
    canonical = normalize_group_name(group_name)
    if canonical == 'INFRA_DELIVERY':
        if len(normalized_dates) != 1:
            return MutationResult(False, 'delivery_exact_one', 'Infra Delivery harus memiliki tepat 1 jadwal pada bulan ini.')
    else:
        monthly_limit = _get_monthly_limit_with_conn(conn, canonical)
        if len(normalized_dates) > monthly_limit:
            return MutationResult(False, 'monthly_limit', f'Jumlah jadwal ({len(normalized_dates)}) melebihi batas bulanan divisi Anda ({monthly_limit}).')

    weekend_valid, error_msg = validate_weekend_monthly_limits(normalized_dates)
    if not weekend_valid:
        return MutationResult(False, 'weekend_limit', error_msg)

    weekend_full = _is_weekend_fallback_active_for_user_with_conn(
        conn, user_id, tahun, bulan, candidate_dates=normalized_dates, excluded_rows=excluded_rows
    )
    weekday_allowance = _get_weekday_allowance_with_conn(conn, canonical)
    balance_valid, balance_msg = validate_weekday_weekend_balance(
        normalized_dates, weekday_limit=weekday_allowance, weekend_full=weekend_full
    )
    if not balance_valid:
        return MutationResult(False, 'weekday_balance', balance_msg)

    return MutationResult(True)

def can_user_take_weekend_date(user_id, tanggal, exclude_tanggal=None, limit=1):
    """Cek apakah user masih boleh mengambil tanggal weekend ini pada bulan terkait."""
    key = get_weekend_monthly_limit_key(tanggal)
    if not key:
        return True

    tahun, bulan, weekday = key
    start_date = f"{tahun}-{bulan:02d}-01"
    end_date = f"{tahun}-{bulan:02d}-{calendar.monthrange(tahun, bulan)[1]}"
    with connect_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT tanggal FROM jadwal WHERE user_id = ? AND tanggal BETWEEN ? AND ?",
            (user_id, start_date, end_date)
        )
        weekend_count = 0
        for row in cur.fetchall():
            existing_tanggal = row['tanggal']
            if exclude_tanggal and existing_tanggal == exclude_tanggal:
                continue
            existing_key = get_weekend_monthly_limit_key(existing_tanggal)
            if existing_key == key:
                weekend_count += 1
        return weekend_count < limit

def add_audit_log(username, action, description):
    """Menambahkan catatan aktivitas ke tabel audit_logs."""
    timestamp = datetime.now(makassar_tz).strftime('%Y-%m-%d %H:%M:%S')
    with connect_db() as conn:
        cur = conn.cursor()
        cur.execute('''
        INSERT INTO audit_logs (username, action, description, timestamp)
        VALUES (?, ?, ?, ?)
        ''', (username, action, description, timestamp))
        conn.commit()

def get_audit_logs(limit=100):
    """Mengambil daftar log aktivitas terbaru."""
    with connect_db() as conn:
        cur = conn.cursor()
        cur.execute('SELECT * FROM audit_logs ORDER BY timestamp DESC LIMIT ?', (limit,))
        return cur.fetchall()


def get_tanya_memory(user_id: int, limit: int = 8) -> list[dict]:
    with connect_db() as conn:
        rows = conn.execute(
            "SELECT role, content FROM tanya_memory WHERE user_id = ? ORDER BY id DESC LIMIT ?",
            (user_id, limit),
        ).fetchall()
    return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]


def add_tanya_memory(user_id: int, role: str, content: str) -> None:
    with connect_db() as conn:
        conn.execute(
            "INSERT INTO tanya_memory (user_id, role, content, created_at) VALUES (?, ?, ?, ?)",
            (user_id, role, content, datetime.now(makassar_tz).isoformat()),
        )
        conn.commit()


def clear_tanya_memory(user_id: int) -> None:
    with connect_db() as conn:
        conn.execute("DELETE FROM tanya_memory WHERE user_id = ?", (user_id,))
        conn.commit()

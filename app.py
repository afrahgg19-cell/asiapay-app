from contextlib import contextmanager
from copy import copy
from io import BytesIO
import base64
import hashlib
import hmac
import os
import struct
import time
import openpyxl
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
import pandas as pd
import psycopg2
from psycopg2.extras import RealDictCursor, execute_values
import streamlit as st

# إعدادات الصفحة
st.set_page_config(
    page_title="نظام إدارة المحفظة المالية الكبرى - ASIA PAY", layout="wide"
)

# ====================================================
# حماية الدخول: اسم مستخدم + كلمة سر + رمز تطبيق المصادقة (TOTP)
# بيانات المستخدمين تنقرأ من Streamlit Secrets (أقسام [users] و [totp])
# ====================================================


def verify_totp(secret_b32, code, past_steps=3, future_steps=1):
  """
  يتحقق من رمز TOTP (RFC 6238: SHA1، 6 أرقام، 30 ثانية).
  يرجع رقم الفترة الزمنية إذا الرمز صحيح، وإلا None.
  past_steps=3: الرمز يبقى مقبول 90 ثانية على الأقل بعد ما يطلع بالتطبيق
  (حتى لو تغيّر الرمز بالتطبيق وانت توّك تكتبه).
  future_steps=1: يسمح بفرق بسيط إذا ساعة التلفون متقدمة.
  """
  try:
    s = str(secret_b32).replace(" ", "").upper()
    s += "=" * (-len(s) % 8)
    key = base64.b32decode(s)
  except Exception:
    return None

  code = str(code).strip().replace(" ", "")
  if not (code.isdigit() and len(code) == 6):
    return None

  counter_now = int(time.time() // 30)
  for offset in range(-past_steps, future_steps + 1):
    counter = counter_now + offset
    if counter < 0:
      continue
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    pos = digest[-1] & 0x0F
    value = (struct.unpack(">I", digest[pos:pos + 4])[0] & 0x7FFFFFFF) % 1000000
    if hmac.compare_digest(f"{value:06d}", code):
      return counter
  return None


@st.cache_resource
def get_used_totp_store():
  """يحفظ آخر رمز انستخدم لكل مستخدم حتى ما ينستخدم نفس الرمز مرتين"""
  return {}


def require_login():
  """يوقف البرنامج ويعرض شاشة الدخول إلا إذا المستخدم مسجّل دخوله"""
  if st.session_state.get("auth_user"):
    st.sidebar.write(f"👤 {st.session_state['auth_user']}")
    if st.sidebar.button("🚪 تسجيل الخروج", key="logout_btn"):
      st.session_state.pop("auth_user", None)
      st.rerun()
    return

  st.markdown(
      "<h2 style='text-align: center; color: #1E3A8A;'>🔐 تسجيل الدخول -"
      " ASIA PAY</h2>",
      unsafe_allow_html=True,
  )

  try:
    users_cfg = dict(st.secrets["users"])
    totp_cfg = dict(st.secrets["totp"])
  except Exception:
    st.error(
        "⚠️ إعدادات الدخول غير موجودة. أضف الأقسام [users] و [totp] بـ"
        " Secrets حتى يشتغل البرنامج."
    )
    st.stop()

  now_ts = time.time()
  locked_until = st.session_state.get("login_locked_until", 0.0)
  if now_ts < locked_until:
    mins_left = int((locked_until - now_ts) // 60) + 1
    st.error(f"⛔ محاولات كثيرة غلط. جرّب بعد {mins_left} دقيقة.")
    st.stop()

  with st.form("login_form"):
    try:
      # autocomplete يخلي المتصفح يعرض حفظ اسم المستخدم وكلمة السر
      username = st.text_input("اسم المستخدم", autocomplete="username")
      password = st.text_input(
          "كلمة السر", type="password", autocomplete="current-password"
      )
    except TypeError:
      username = st.text_input("اسم المستخدم")
      password = st.text_input("كلمة السر", type="password")
    otp_code = st.text_input("رمز المصادقة (6 أرقام من التطبيق)", max_chars=6)
    submitted = st.form_submit_button("🔐 دخول")

  if submitted:
    username = username.strip()
    ok = False
    expected_pw = users_cfg.get(username)
    secret = totp_cfg.get(username)
    if expected_pw is not None and secret is not None:
      pw_ok = hmac.compare_digest(
          str(password).encode("utf-8"), str(expected_pw).encode("utf-8")
      )
      matched_counter = verify_totp(secret, otp_code)
      used_store = get_used_totp_store()
      if (
          pw_ok
          and matched_counter is not None
          and matched_counter > used_store.get(username, -1)
      ):
        used_store[username] = matched_counter
        ok = True

    if ok:
      st.session_state["auth_user"] = username
      st.session_state["login_fails"] = 0
      st.rerun()
    else:
      fails = st.session_state.get("login_fails", 0) + 1
      st.session_state["login_fails"] = fails
      if fails >= 5:
        st.session_state["login_locked_until"] = time.time() + 300
        st.session_state["login_fails"] = 0
        st.error("⛔ محاولات كثيرة غلط. انقفل الدخول 5 دقائق.")
      else:
        st.error("بيانات الدخول غير صحيحة.")

  st.stop()


require_login()

# --- دالة تطبيق تنسيق KPL (رمادي/رصاصي، حدود، خط 14) ---


def apply_kpl_styling_to_sheet(ws):
  """تطبيق تنسيق KPL رمادي/رصاصي مع حدود وخط 14 على الشيت"""
  header_fill = PatternFill(
      start_color='4A4A4A', end_color='4A4A4A', fill_type='solid'
  )
  header_font = Font(name='Calibri', size=14, bold=True, color='FFFFFF')

  row_fill_white = PatternFill(
      start_color='FFFFFF', end_color='FFFFFF', fill_type='solid'
  )
  row_fill_gray = PatternFill(
      start_color='F5F5F5', end_color='F5F5F5', fill_type='solid'
  )
  cell_font = Font(name='Calibri', size=14, color='000000')

  thin_side = Side(border_style='thin', color='D9D9D9')
  dark_side = Side(border_style='medium', color='595959')
  border_cell = Border(
      left=thin_side, right=thin_side, top=thin_side, bottom=thin_side
  )
  border_header = Border(
      left=thin_side, right=thin_side, top=dark_side, bottom=dark_side
  )

  max_row = ws.max_row
  max_col = ws.max_column

  for row_idx in range(1, max_row + 1):
    is_header = row_idx == 1
    current_row_fill = header_fill if is_header else (
        row_fill_gray if row_idx % 2 == 0 else row_fill_white
    )

    for col_idx in range(1, max_col + 1):
      cell = ws.cell(row=row_idx, column=col_idx)
      cell.fill = current_row_fill
      cell.border = border_header if is_header else border_cell

      if is_header:
        cell.font = header_font
        cell.alignment = Alignment(
            horizontal='center', vertical='center', wrap_text=True
        )
      else:
        cell.font = cell_font
        if isinstance(cell.value, (int, float)):
          cell.alignment = Alignment(horizontal='right', vertical='center')
          # تنسيق الأرقام تلقائياً بفواصل الآلاف (رقم حقيقي قابل للحساب)
          cell.number_format = '#,##0'
        else:
          cell.alignment = Alignment(horizontal='left', vertical='center')

  for col in ws.columns:
    max_len = max(len(str(cell.value or '')) for cell in col)
    col_letter = get_column_letter(col[0].column)
    ws.column_dimensions[col_letter].width = max(max_len + 5, 14)

  ws.freeze_panes = 'A2'


# --- دالة توحيد الشورت كود (تحل مشكلة تكرار نفس الكود بصيغ مختلفة) ---


def normalize_short_code(val):
  """
  توحيد شكل الشورت كود عشان نفس الكود ما يطلع مرتين بصيغ مختلفة
  (مثال: 1900 و 1900.0 و "1900 " تصير كلها "1900")
  """
  if val is None:
    return ""
  s = str(val).strip()
  if not s or s.lower() == "nan":
    return ""
  # شيل أي فواصل عشرية زايدة ناتجة عن قراءة الرقم كـ float (1900.0 -> 1900)
  if s.endswith(".0"):
    s = s[:-2]
  # شيل أي مسافات داخلية زايدة
  s = " ".join(s.split())
  return s.upper()


# --- دالة بحث مرنة عن عمود معين بغض النظر عن المسافات/حالة الأحرف ---


def find_col_flexible(df_columns, keywords):
  """
  تدور على أول عمود يحتوي أي كلمة من keywords، بعد تجاهل المسافات
  والشرطات السفلية وحالة الأحرف (كبيرة/صغيرة).
  مثال: "OrganizationArabicName" تُطابق الكلمة المفتاحية "arabicname"
  """
  for c in df_columns:
    c_norm = str(c).lower().replace(" ", "").replace("_", "").replace("-", "")
    for kw in keywords:
      if kw in c_norm:
        return c
  return None


# --- دالة عرض الأرقام بفواصل الآلاف على الشاشة (مثال 10,000,000) ---


def style_with_commas(df_in):
  """تنسيق الأعمدة الرقمية بفواصل الآلاف، والنسب (%) بخانة عشرية وحدة"""
  num_cols = [
      c for c in df_in.columns if pd.api.types.is_numeric_dtype(df_in[c])
  ]
  pct_cols = [c for c in num_cols if "%" in str(c)]
  int_cols = [c for c in num_cols if c not in pct_cols]
  fmt = {c: "{:,.0f}" for c in int_cols}
  fmt.update({c: "{:,.1f}" for c in pct_cols})
  return df_in.style.format(fmt, na_rep="")


@st.cache_data(show_spinner=False)
def find_raw_status_map(file_bytes):
  """نفس البحث عن عمود الحالة، بس يرجع النص الأصلي للحالة لكل شورت كود."""
  raw = {}
  try:
    xl = pd.ExcelFile(BytesIO(file_bytes))
  except Exception:
    return raw
  pat = (
      "inactive|غير نشط|غير فعال|frozen|مجمد|suspend|closed|مغلق|block|محظور"
      "|active|نشط|فعال"
  )
  for sheet in xl.sheet_names:
    try:
      sdf = pd.read_excel(xl, sheet_name=sheet)
    except Exception:
      continue
    code_col = find_col_flexible(sdf.columns, ["shortcode", "كود"])
    if code_col is None and len(sdf.columns) > 6:
      code_col = sdf.columns[6]
    if code_col is None:
      continue
    codes = sdf[code_col].apply(normalize_short_code)
    for col in sdf.columns:
      col_norm = str(col).lower().replace(" ", "").replace("_", "").replace("-", "")
      if not any(k in col_norm for k in ("status", "state", "حالة")):
        continue
      vals = sdf[col].astype(str).str.strip()
      if not vals.str.lower().str.contains(pat, regex=True).any():
        continue
      for c_val, v in zip(codes, vals):
        if c_val and v and v.lower() != "nan" and c_val not in raw:
          raw[c_val] = v
  return raw


# --- دوال تبويب العشوائيات ---


@st.cache_data(show_spinner=False)
def find_active_status_map(file_bytes):
  """
  يدور بكل أوراق الملف على عمود حالة المكتب (اسمه فيه status أو state أو
  حالة، وقيمه مثل Active / Frozen / نشط / مجمد).
  يرجع: ({الشورت كود: True إذا نشط، False إذا مجمد}, [أسماء الأعمدة المستعملة])
  """
  flags = {}
  used_cols = []
  try:
    xl = pd.ExcelFile(BytesIO(file_bytes))
  except Exception:
    return {}, []

  inactive_pat = (
      "inactive|غير نشط|غير فعال|frozen|مجمد|suspend|closed|مغلق|block|محظور"
  )
  active_pat = "active|نشط|فعال"
  for sheet in xl.sheet_names:
    try:
      sdf = pd.read_excel(xl, sheet_name=sheet)
    except Exception:
      continue
    code_col = find_col_flexible(sdf.columns, ["shortcode", "كود"])
    if code_col is None and len(sdf.columns) > 6:
      code_col = sdf.columns[6]
    if code_col is None:
      continue
    codes = sdf[code_col].apply(normalize_short_code)
    for col in sdf.columns:
      col_norm = str(col).lower().replace(" ", "").replace("_", "").replace("-", "")
      if not any(k in col_norm for k in ("status", "state", "حالة")):
        continue
      vals = sdf[col].astype(str).str.strip().str.lower()
      is_inactive = vals.str.contains(inactive_pat, regex=True)
      is_active = vals.str.contains(active_pat, regex=True) & ~is_inactive
      if not (is_inactive.any() or is_active.any()):
        continue
      used_cols.append(f"{sheet}: {col}")
      for c_val, a_val, i_val in zip(codes, is_active, is_inactive):
        if not c_val:
          continue
        rec = flags.setdefault(c_val, {"t": False, "f": False})
        if a_val:
          rec["t"] = True
        if i_val:
          rec["f"] = True

  status_map = {c: (r["t"] and not r["f"]) for c, r in flags.items()}
  return status_map, used_cols


def parse_dates_flexible(series):
  """يحوّل عمود لتواريخ: ISO (YYYY-MM-DD) سنة أولاً، والباقي يوم أولاً."""
  s_str = series.astype(str).str.strip()
  iso = s_str.str.match(r"^\d{4}-\d{1,2}-\d{1,2}")
  out = pd.to_datetime(s_str.where(iso), errors="coerce")
  out = out.fillna(pd.to_datetime(s_str.where(~iso), errors="coerce", dayfirst=True))
  return out


def detect_wallet_report_date(w_df):
  """يدور على عمود تاريخ بورقة Wallet report ويرجع (آخر تاريخ، اسم العمود)."""
  good = ["date", "time", "تاريخ", "timestamp", "updated", "as of", "asof"]
  bad = ["create", "open", "regist", "expir", "birth", "activation", "dob"]
  cands = []
  for c in w_df.columns:
    name = str(c).lower()
    if any(g in name for g in good):
      cands.append((any(b in name for b in bad), c))
  cands.sort(key=lambda x: x[0])
  for _, c in cands:
    try:
      ser = w_df[c].dropna()
      if ser.empty:
        continue
      parsed = parse_dates_flexible(ser)
      if parsed.notna().mean() >= 0.5:
        return parsed.dropna().max().date(), str(c)
    except Exception:
      continue
  return None, None


def is_valid_employee_name(name):
  """يستبعد الأسماء الفاضية وأي اسم فروزن (Frozen)"""
  s = "" if name is None else str(name).strip()
  if not s or s.lower() == "nan":
    return False
  if "frozen" in s.lower() or "فروزن" in s:
    return False
  return True


def compute_b2b_by_office(file_obj):
  """يقرأ تقرير KPI ويرجع: الشورت كود، اسم المكتب، مجموع Top to Child"""
  df_in = pd.read_excel(file_obj, sheet_name=0)

  # لو الملف هو تقرير الكيبي الجاهز (اللي نزّله البرنامج)، نقرأ منه جاهز
  b2b_kpi_col = find_col_flexible(df_in.columns, ["businestobusinesstransfer"])
  if b2b_kpi_col is not None:
    code_c = find_col_flexible(df_in.columns, ["shortcode"])
    name_c = find_col_flexible(df_in.columns, ["arabicname", "اسم"])
    d100_c = find_col_flexible(df_in.columns, ["حركه100"])
    d3m_c = find_col_flexible(df_in.columns, ["حركه3مليون"])
    if code_c is None:
      return pd.DataFrame(columns=["code", "name", "b2b", "d100", "d3m"])
    k = pd.DataFrame()
    k["code"] = df_in[code_c].apply(normalize_short_code)
    if name_c is not None:
      k["name"] = df_in[name_c].astype(str).str.strip()
    else:
      k["name"] = ""
    k["name"] = k["name"].where(k["name"].str.lower() != "nan", "")
    k["b2b"] = pd.to_numeric(
        df_in[b2b_kpi_col]
        .astype(str)
        .str.replace(",", "", regex=False)
        .str.replace(" ", "", regex=False),
        errors="coerce",
    ).fillna(0.0)
    if d100_c is not None:
      k["d100"] = df_in[d100_c].astype(str).str.strip().str.lower() == "done"
    else:
      k["d100"] = k["b2b"] > 99000
    if d3m_c is not None:
      k["d3m"] = df_in[d3m_c].astype(str).str.strip().str.lower() == "done"
    else:
      k["d3m"] = k["b2b"] > 2999000
    k = k[k["code"] != ""]
    return k.groupby("code", as_index=False).agg(
        name=("name", "first"),
        b2b=("b2b", "sum"),
        d100=("d100", "max"),
        d3m=("d3m", "max"),
    )

  def pick(preferred, idx):
    if preferred in df_in.columns:
      return preferred
    return df_in.columns[idx] if len(df_in.columns) > idx else None

  g_col = pick("Short Code", 6)
  f_col = pick("Arabic Name", 5)
  c_col = pick("Reason Type", 2)
  t_col = pick("T", 19)
  if g_col is None or c_col is None or t_col is None:
    return pd.DataFrame(columns=["code", "name", "b2b", "d100", "d3m"])

  w = pd.DataFrame()
  w["code"] = df_in[g_col].apply(normalize_short_code)
  if f_col is not None:
    w["name"] = df_in[f_col].astype(str).str.strip()
  else:
    w["name"] = ""
  w["reason"] = df_in[c_col].astype(str).str.strip().str.lower()
  w["t"] = pd.to_numeric(
      df_in[t_col]
      .astype(str)
      .str.replace(",", "", regex=False)
      .str.replace(" ", "", regex=False)
      .str.replace("$", "", regex=False),
      errors="coerce",
  ).fillna(0.0)
  w = w[w["code"] != ""]

  names = (
      w[(w["name"] != "") & (w["name"].str.lower() != "nan")]
      .groupby("code")["name"]
      .first()
  )
  b2b = (
      w[w["reason"] == "organization intra account transfer-top to child"]
      .groupby("code")["t"]
      .sum()
  )
  out = pd.DataFrame({"code": sorted(w["code"].unique())})
  out["name"] = out["code"].map(names).fillna("")
  out["b2b"] = out["code"].map(b2b).fillna(0.0)
  # نفس حدود التقرير: حركه 100 الف > 99,000 وحركه 3 مليون > 2,999,000
  out["d100"] = out["b2b"] > 99000
  out["d3m"] = out["b2b"] > 2999000
  return out


@st.cache_data(show_spinner=False)
def compute_b2b_cached(file_bytes, cache_version=2):
  # رقم النسخة يتغيّر كلما تغيّرت أعمدة النتيجة حتى ما تنقرأ نتيجة قديمة
  return compute_b2b_by_office(BytesIO(file_bytes))


OFFICE_LEVEL_LABELS = {2: "ممتاز (3 مليون)", 1: "جيد (100 ألف)", 0: "ضعيف"}

# أعمدة جدول المقارنة المعروضة (سبب الوضع بثلاث أجزاء)
CMP_SHOW_COLS = [
    "اسم المكتب",
    "المندوب",
    "وضع المكتب",
    "انتقال المستوى",
    "حركة B2B",
    "الشهر السابق (حركه 100 / 3 مليون)",
]

# أسماء العرض لأعمدة حركه 100 الف بجدول تاركت الموظفين (الحساب ما يتغيّر)
FOUR_MOVES_RENAME = {
    "تاركت حركه 100 الف": "تاركت الأربع حركات",
    "المحقق حركه 100 الف": "المحقق من الأربع حركات",
    "نسبة حركه 100 الف (%)": "نسبة الأربع حركات (%)",
}


def office_level(b2b_value):
  """مستوى المكتب حسب مجموع B2B (نفس حدود حركه 3 مليون وحركه 100 الف)"""
  if b2b_value > 2999000:
    return 2
  if b2b_value > 99000:
    return 1
  return 0


def compare_two_months(prev_df, cur_df, code_to_emp):
  """مقارنة بسيطة: صعد / نزل / ثابت مع السبب، لكل مكتب"""
  prev_df = prev_df.copy()
  cur_df = cur_df.copy()
  for side_df in (prev_df, cur_df):
    if "d100" not in side_df.columns:
      side_df["d100"] = side_df["b2b"] > 99000
    if "d3m" not in side_df.columns:
      side_df["d3m"] = side_df["b2b"] > 2999000

  m = prev_df.merge(
      cur_df,
      on="code",
      how="outer",
      suffixes=("_prev", "_cur"),
      indicator=True,
  )
  rows = []
  for _, r in m.iterrows():
    prev_b = float(r["b2b_prev"]) if pd.notna(r["b2b_prev"]) else 0.0
    cur_b = float(r["b2b_cur"]) if pd.notna(r["b2b_cur"]) else 0.0
    prev_lv = office_level(prev_b)
    cur_lv = office_level(cur_b)
    prev_lbl = OFFICE_LEVEL_LABELS[prev_lv]
    cur_lbl = OFFICE_LEVEL_LABELS[cur_lv]

    name_cur = "" if pd.isna(r["name_cur"]) else str(r["name_cur"]).strip()
    name_prev = "" if pd.isna(r["name_prev"]) else str(r["name_prev"]).strip()
    office_name = name_cur if name_cur else name_prev

    if cur_lv > prev_lv:
      move = "صعد"
    elif cur_lv < prev_lv:
      move = "نزل"
    else:
      move = "ثابت"

    # الجزء 1: انتقال المستوى
    if r["_merge"] == "left_only":
      part_level = f"ما ظهر بالشهر الحالي (كان {prev_lbl})"
    elif r["_merge"] == "right_only":
      part_level = f"مكتب جديد: {cur_lbl}"
    elif move == "ثابت":
      part_level = f"بقي {cur_lbl}"
    else:
      part_level = f"انتقل من {prev_lbl} إلى {cur_lbl}"

    # الجزء 2: B2B
    part_b2b = f"B2B انتقل من {prev_b:,.0f} إلى {cur_b:,.0f}"

    # الجزء 3: الشهر السابق، حركه 100 و 3 مليون Done أو لا
    if r["_merge"] == "right_only":
      part_prev = "لا يوجد بالشهر السابق"
    else:
      prev_d100 = bool(r["d100_prev"]) if pd.notna(r["d100_prev"]) else False
      prev_d3m = bool(r["d3m_prev"]) if pd.notna(r["d3m_prev"]) else False
      part_prev = (
          f"حركه 100 الف: {'Done' if prev_d100 else 'لا'} | حركه 3 مليون:"
          f" {'Done' if prev_d3m else 'لا'}"
      )

    rows.append({
        "الشورت كود": r["code"],
        "اسم المكتب": office_name,
        "المندوب": code_to_emp.get(str(r["code"]), "غير محدد"),
        "وضع المكتب": move,
        "انتقال المستوى": part_level,
        "حركة B2B": part_b2b,
        "الشهر السابق (حركه 100 / 3 مليون)": part_prev,
    })

  out = pd.DataFrame(
      rows,
      columns=[
          "الشورت كود",
          "اسم المكتب",
          "المندوب",
          "وضع المكتب",
          "انتقال المستوى",
          "حركة B2B",
          "الشهر السابق (حركه 100 / 3 مليون)",
      ],
  )
  order = {"نزل": 0, "صعد": 1, "ثابت": 2}
  out["_o"] = out["وضع المكتب"].map(order)
  out = out.sort_values(["_o", "المندوب", "اسم المكتب"]).drop(columns=["_o"])
  return out.reset_index(drop=True)


# --- لوحة التحكم في الأعلى ---
st.markdown(
    "<h2 style='text-align: center; color: #1E3A8A;'>💰 نظام إدارة المحفظة"
    " المالية - ASIA PAY</h2>",
    unsafe_allow_html=True,
)

# استخدام الـ Tabs الأربعة العلوية
tab1, tab2, tab3, tab_kpi, tab_rand, tab_manager = st.tabs([
    "💳 محفظة ASIA PAY",
    "📊 المقارنة بين شهرين",
    "⭐ نسبة الإنجاز",
    "📈 KPI",
    "🎲 عشوائيات",
    "🧭 MANAGER",
])

# ====================================================
# طبقة قاعدة البيانات الاحترافية (خاصة بتبويب المحفظة فقط)
# قاعدة بيانات دائمة على Supabase (PostgreSQL) - لا تنمسح أبداً
# مهما صار ريستارت أو إعادة نشر أو نوم التطبيق على Streamlit Cloud
# ====================================================


@contextmanager
def get_db_connection():
  """
  Context manager احترافي للاتصال بقاعدة بيانات Supabase:
  - يقرأ بيانات الاتصال من Streamlit Secrets (آمن، غير مخزّن بالكود)
  - اتصال عادي (بدون RealDictCursor) حتى يتوافق مع pd.read_sql بشكل صحيح؛
    أي دالة تحتاج قراءة الصف كـ dict تُمرر RealDictCursor بنفسها عند
    إنشاء الـ cursor الخاص فيها (مثال: get_latest_balance)
  - يسوي commit تلقائي عند النجاح، و rollback تلقائي عند حدوث خطأ
  - يضمن إغلاق الاتصال دائماً حتى لو صار استثناء
  """
  try:
    db_secrets = st.secrets["connections"]["supabase"]
    conn = psycopg2.connect(
        host=db_secrets["host"],
        port=db_secrets["port"],
        dbname=db_secrets["database"],
        user=db_secrets["user"],
        password=db_secrets["password"],
        connect_timeout=10,
    )
  except Exception as e:
    st.error(
        "⚠️ تعذر الاتصال بقاعدة بيانات Supabase. تأكد من إعداد Secrets"
        f" بشكل صحيح. تفاصيل الخطأ: {e}"
    )
    raise

  try:
    yield conn
    conn.commit()
  except Exception:
    conn.rollback()
    raise
  finally:
    conn.close()


def init_db():
  """إنشاء الجدول والفهارس (Indexes) لتسريع الاستعلامات المتكررة"""
  try:
    with get_db_connection() as conn:
      cur = conn.cursor()
      cur.execute("""
          CREATE TABLE IF NOT EXISTS wallet_operations (
              id SERIAL PRIMARY KEY,
              timestamp TEXT NOT NULL,
              op_type TEXT NOT NULL,
              amount REAL NOT NULL CHECK (amount >= 0),
              details TEXT,
              payment_method TEXT,
              debt_status TEXT,
              remaining_balance REAL NOT NULL,
              created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
          )
      """)
      cur.execute("""
          CREATE INDEX IF NOT EXISTS idx_wallet_timestamp
          ON wallet_operations (timestamp)
      """)
      cur.execute("""
          CREATE INDEX IF NOT EXISTS idx_wallet_op_type
          ON wallet_operations (op_type)
      """)
      cur.execute("""
          CREATE INDEX IF NOT EXISTS idx_wallet_debt_status
          ON wallet_operations (debt_status)
      """)
      cur.close()
  except Exception as e:
    st.error(f"⚠️ خطأ أثناء تهيئة قاعدة البيانات: {e}")


init_db()


def load_wallet_from_db():
  try:
    with get_db_connection() as conn:
      df = pd.read_sql(
          "SELECT * FROM wallet_operations ORDER BY id ASC", conn
      )
  except Exception as e:
    st.error(f"⚠️ خطأ أثناء تحميل بيانات المحفظة: {e}")
    df = pd.DataFrame()

  if not df.empty:
    df = df.rename(
        columns={
            "timestamp": "التاريخ",
            "op_type": "نوع العملية",
            "amount": "المبلغ",
            "details": "التفاصيل / الجهة / السبب",
            "payment_method": "طريقة الدفع",
            "debt_status": "حالة الديون",
            "remaining_balance": "الباقي في المحفظة",
        }
    )
  else:
    df = pd.DataFrame(
        columns=[
            "id",
            "التاريخ",
            "نوع العملية",
            "المبلغ",
            "التفاصيل / الجهة / السبب",
            "طريقة الدفع",
            "حالة الديون",
            "الباقي في المحفظة",
        ]
    )
  return df


def get_latest_balance():
  try:
    with get_db_connection() as conn:
      cur = conn.cursor(cursor_factory=RealDictCursor)
      cur.execute(
          "SELECT remaining_balance FROM wallet_operations"
          " ORDER BY id DESC LIMIT 1"
      )
      row = cur.fetchone()
      cur.close()
    return row["remaining_balance"] if row else 0.0
  except Exception as e:
    st.error(f"⚠️ خطأ أثناء قراءة الرصيد: {e}")
    return 0.0


def insert_operation(
    op_type, amount, details, payment_method, debt_status, new_balance
):
  """إدراج عملية جديدة بأمان (مع commit/rollback تلقائي عبر الـ context manager)"""
  try:
    with get_db_connection() as conn:
      cur = conn.cursor()
      cur.execute(
          """
              INSERT INTO wallet_operations
              (timestamp, op_type, amount, details, payment_method,
               debt_status, remaining_balance)
              VALUES (%s, %s, %s, %s, %s, %s, %s)
          """,
          (
              str(pd.Timestamp.now()),
              op_type,
              amount,
              details,
              payment_method,
              debt_status,
              new_balance,
          ),
      )
      cur.close()
    return True
  except Exception as e:
    st.error(f"⚠️ خطأ أثناء حفظ العملية: {e}")
    return False


def update_operation(record_id, new_amount, new_details):
  try:
    with get_db_connection() as conn:
      cur = conn.cursor()
      cur.execute(
          "UPDATE wallet_operations SET amount = %s, details = %s"
          " WHERE id = %s",
          (new_amount, new_details, int(record_id)),
      )
      cur.close()
    return True
  except Exception as e:
    st.error(f"⚠️ خطأ أثناء تعديل السجل: {e}")
    return False


def delete_operation(record_id):
  try:
    with get_db_connection() as conn:
      cur = conn.cursor()
      cur.execute(
          "DELETE FROM wallet_operations WHERE id = %s", (int(record_id),)
      )
      cur.close()
    return True
  except Exception as e:
    st.error(f"⚠️ خطأ أثناء حذف السجل: {e}")
    return False


def mark_debt_paid(record_id):
  try:
    with get_db_connection() as conn:
      cur = conn.cursor()
      cur.execute(
          "UPDATE wallet_operations SET debt_status = 'تم التسديد'"
          " WHERE id = %s",
          (int(record_id),),
      )
      cur.close()
    return True
  except Exception as e:
    st.error(f"⚠️ خطأ أثناء تحديث حالة التسديد: {e}")
    return False


# --- تاركت الموظفين الشهري (ينحفظ بقاعدة البيانات ويتصفر أول كل شهر) ---


def get_current_month_key():
  """مفتاح الشهر الحالي (مثال 2026-11)، تغيّره يعني تصفير التاركت تلقائياً"""
  try:
    return pd.Timestamp.now(tz="Asia/Baghdad").strftime("%Y-%m")
  except Exception:
    return pd.Timestamp.now().strftime("%Y-%m")


def ensure_targets_table(cur):
  cur.execute("""
      CREATE TABLE IF NOT EXISTS employee_targets (
          month_key TEXT NOT NULL,
          employee_name TEXT NOT NULL,
          target_100k REAL NOT NULL DEFAULT 0,
          target_3m REAL NOT NULL DEFAULT 0,
          PRIMARY KEY (month_key, employee_name)
      )
  """)


def load_employee_targets(month_key):
  """يرجع قاموس: اسم الموظف -> (تاركت 100 الف، تاركت 3 مليون)"""
  try:
    with get_db_connection() as conn:
      cur = conn.cursor()
      ensure_targets_table(cur)
      cur.execute(
          "SELECT employee_name, target_100k, target_3m"
          " FROM employee_targets WHERE month_key = %s",
          (month_key,),
      )
      rows = cur.fetchall()
      cur.close()
    return {r[0]: (float(r[1]), float(r[2])) for r in rows}
  except Exception as e:
    st.error(f"⚠️ خطأ أثناء تحميل تاركت الموظفين: {e}")
    return {}


def save_employee_targets(month_key, rows):
  """rows: قائمة من (اسم الموظف، تاركت 100 الف، تاركت 3 مليون)"""
  try:
    with get_db_connection() as conn:
      cur = conn.cursor()
      ensure_targets_table(cur)
      for name, t100, t3m in rows:
        cur.execute(
            """
                INSERT INTO employee_targets
                (month_key, employee_name, target_100k, target_3m)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (month_key, employee_name)
                DO UPDATE SET target_100k = EXCLUDED.target_100k,
                              target_3m = EXCLUDED.target_3m
            """,
            (month_key, name, t100, t3m),
        )
      cur.close()
    return True
  except Exception as e:
    st.error(f"⚠️ خطأ أثناء حفظ تاركت الموظفين: {e}")
    return False


# --- لقطات رصيد المحفظة اليومية (تنحفظ تلقائياً بقاعدة البيانات) ---


def get_now_baghdad():
  try:
    return pd.Timestamp.now(tz="Asia/Baghdad")
  except Exception:
    return pd.Timestamp.now()


def ensure_snapshots_table(cur):
  cur.execute("""
      CREATE TABLE IF NOT EXISTS wallet_snapshots (
          short_code TEXT NOT NULL,
          snap_date DATE NOT NULL,
          balance DOUBLE PRECISION NOT NULL,
          PRIMARY KEY (short_code, snap_date)
      )
  """)


def save_wallet_snapshot(snap_date, balance_map):
  """يحفظ رصيد كل مكتب بتاريخ معين (نفس التاريخ مرتين ينكتب فوقه)"""
  rows = [
      (str(k), snap_date, float(v)) for k, v in balance_map.items() if str(k)
  ]
  if not rows:
    return 0
  try:
    with get_db_connection() as conn:
      cur = conn.cursor()
      ensure_snapshots_table(cur)
      execute_values(
          cur,
          """
              INSERT INTO wallet_snapshots (short_code, snap_date, balance)
              VALUES %s
              ON CONFLICT (short_code, snap_date)
              DO UPDATE SET balance = EXCLUDED.balance
          """,
          rows,
      )
      cur.close()
    return len(rows)
  except Exception as e:
    st.error(f"⚠️ خطأ أثناء حفظ لقطة رصيد المحفظة: {e}")
    return -1


def load_wallet_snapshots(date_from, date_to):
  """يرجع DataFrame: short_code, snap_date, balance ضمن فترة معينة"""
  try:
    with get_db_connection() as conn:
      cur = conn.cursor()
      ensure_snapshots_table(cur)
      cur.execute(
          "SELECT short_code, snap_date, balance FROM wallet_snapshots"
          " WHERE snap_date BETWEEN %s AND %s",
          (date_from, date_to),
      )
      rows = cur.fetchall()
      cur.close()
    out = pd.DataFrame(rows, columns=["short_code", "snap_date", "balance"])
    out["balance"] = out["balance"].astype(float)
    return out
  except Exception as e:
    st.error(f"⚠️ خطأ أثناء تحميل لقطات رصيد المحفظة: {e}")
    return pd.DataFrame(columns=["short_code", "snap_date", "balance"])


def list_wallet_snapshot_dates():
  """ملخص اللقطات المحفوظة: التاريخ، عدد المكاتب، مجموع الأرصدة"""
  try:
    with get_db_connection() as conn:
      cur = conn.cursor()
      ensure_snapshots_table(cur)
      cur.execute(
          "SELECT snap_date, COUNT(*), SUM(balance) FROM wallet_snapshots"
          " GROUP BY snap_date ORDER BY snap_date DESC"
      )
      rows = cur.fetchall()
      cur.close()
    out = pd.DataFrame(
        rows, columns=["التاريخ", "عدد المكاتب", "مجموع الأرصدة"]
    )
    out["مجموع الأرصدة"] = out["مجموع الأرصدة"].astype(float)
    return out
  except Exception as e:
    st.error(f"⚠️ خطأ أثناء قراءة اللقطات المحفوظة: {e}")
    return pd.DataFrame(columns=["التاريخ", "عدد المكاتب", "مجموع الأرصدة"])


def delete_wallet_snapshot(snap_date):
  try:
    with get_db_connection() as conn:
      cur = conn.cursor()
      ensure_snapshots_table(cur)
      cur.execute(
          "DELETE FROM wallet_snapshots WHERE snap_date = %s", (snap_date,)
      )
      cur.close()
    return True
  except Exception as e:
    st.error(f"⚠️ خطأ أثناء حذف اللقطة: {e}")
    return False


# --- سجل متابعة المكاتب + أرشيف نسب الموظفين الشهري (تبويب MANAGER) ---


def ensure_followups_table(cur):
  cur.execute("""
      CREATE TABLE IF NOT EXISTS office_followups (
          id SERIAL PRIMARY KEY,
          short_code TEXT NOT NULL,
          office_name TEXT,
          employee_name TEXT,
          status TEXT NOT NULL,
          note TEXT,
          followup_date DATE NOT NULL,
          created_by TEXT,
          created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
      )
  """)


def insert_followup(
    short_code, office_name, employee_name, status, note, followup_date,
    created_by,
):
  try:
    with get_db_connection() as conn:
      cur = conn.cursor()
      ensure_followups_table(cur)
      cur.execute(
          """
              INSERT INTO office_followups
              (short_code, office_name, employee_name, status, note,
               followup_date, created_by)
              VALUES (%s, %s, %s, %s, %s, %s, %s)
          """,
          (
              str(short_code), office_name, employee_name, status, note,
              followup_date, created_by,
          ),
      )
      cur.close()
    return True
  except Exception as e:
    st.error(f"⚠️ خطأ أثناء حفظ المتابعة: {e}")
    return False


FOLLOWUP_COLS = [
    "id", "short_code", "office_name", "employee_name", "status", "note",
    "followup_date", "created_by",
]


def load_followups(limit=1000):
  try:
    with get_db_connection() as conn:
      cur = conn.cursor()
      ensure_followups_table(cur)
      cur.execute(
          "SELECT id, short_code, office_name, employee_name, status, note,"
          " followup_date, created_by FROM office_followups"
          " ORDER BY followup_date DESC, id DESC LIMIT %s",
          (int(limit),),
      )
      rows = cur.fetchall()
      cur.close()
    out = pd.DataFrame(rows, columns=FOLLOWUP_COLS)
    out["followup_date"] = pd.to_datetime(out["followup_date"])
    return out
  except Exception as e:
    st.error(f"⚠️ خطأ أثناء تحميل سجل المتابعة: {e}")
    return pd.DataFrame(columns=FOLLOWUP_COLS)


def delete_followup(followup_id):
  try:
    with get_db_connection() as conn:
      cur = conn.cursor()
      ensure_followups_table(cur)
      cur.execute(
          "DELETE FROM office_followups WHERE id = %s", (int(followup_id),)
      )
      cur.close()
    return True
  except Exception as e:
    st.error(f"⚠️ خطأ أثناء حذف المتابعة: {e}")
    return False


def ensure_archive_table(cur):
  cur.execute("""
      CREATE TABLE IF NOT EXISTS employee_archive (
          month_key TEXT NOT NULL,
          employee_name TEXT NOT NULL,
          offices INTEGER NOT NULL DEFAULT 0,
          target_4 DOUBLE PRECISION NOT NULL DEFAULT 0,
          done_4 DOUBLE PRECISION NOT NULL DEFAULT 0,
          target_3m DOUBLE PRECISION NOT NULL DEFAULT 0,
          done_3m DOUBLE PRECISION NOT NULL DEFAULT 0,
          PRIMARY KEY (month_key, employee_name)
      )
  """)


def save_employee_archive(month_key, rows):
  """rows: (اسم الموظف، عدد المكاتب، تاركت 4، محقق 4، تاركت 3 مليون، محقق 3 مليون)"""
  try:
    with get_db_connection() as conn:
      cur = conn.cursor()
      ensure_archive_table(cur)
      for name, offices, t4, d4, t3, d3 in rows:
        cur.execute(
            """
                INSERT INTO employee_archive
                (month_key, employee_name, offices, target_4, done_4,
                 target_3m, done_3m)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (month_key, employee_name)
                DO UPDATE SET offices = EXCLUDED.offices,
                              target_4 = EXCLUDED.target_4,
                              done_4 = EXCLUDED.done_4,
                              target_3m = EXCLUDED.target_3m,
                              done_3m = EXCLUDED.done_3m
            """,
            (month_key, name, int(offices), t4, d4, t3, d3),
        )
      cur.close()
    return True
  except Exception as e:
    st.error(f"⚠️ خطأ أثناء حفظ الأرشيف الشهري: {e}")
    return False


ARCHIVE_COLS = [
    "month_key", "employee_name", "offices", "target_4", "done_4",
    "target_3m", "done_3m",
]


def load_employee_archive():
  try:
    with get_db_connection() as conn:
      cur = conn.cursor()
      ensure_archive_table(cur)
      cur.execute(
          "SELECT month_key, employee_name, offices, target_4, done_4,"
          " target_3m, done_3m FROM employee_archive"
          " ORDER BY month_key, employee_name"
      )
      rows = cur.fetchall()
      cur.close()
    out = pd.DataFrame(rows, columns=ARCHIVE_COLS)
    for c in ("target_4", "done_4", "target_3m", "done_3m"):
      out[c] = out[c].astype(float)
    return out
  except Exception as e:
    st.error(f"⚠️ خطأ أثناء تحميل الأرشيف الشهري: {e}")
    return pd.DataFrame(columns=ARCHIVE_COLS)


def build_status_map(files):
  """يرجع ({الشورت كود: نشط؟}، أسماء الأعمدة المستعملة) من الملفات المرفوعة"""
  status_out = {}
  cols_used = []
  for up_file in files:
    if up_file is not None:
      s_map, s_cols = find_active_status_map(up_file.getvalue())
      cols_used += s_cols
      for c_k, a_v in s_map.items():
        status_out[c_k] = status_out.get(c_k, True) and a_v
  return status_out, cols_used


def build_styled_workbook_bytes(frames):
  """frames: قائمة (اسم الشيت، DataFrame). يرجع ملف إكسل منسّق بتنسيق KPL"""
  buf = BytesIO()
  used_names = set()
  with pd.ExcelWriter(buf, engine="openpyxl") as writer:
    for title, frame in frames:
      safe = "".join(ch for ch in str(title) if ch not in "[]:*?/\\")[:31]
      safe = safe.strip() or "Sheet"
      base, n = safe, 2
      while safe in used_names:
        suffix = f" {n}"
        safe = base[: 31 - len(suffix)] + suffix
        n += 1
      used_names.add(safe)
      frame.to_excel(writer, index=False, sheet_name=safe)
  buf.seek(0)
  wb_x = openpyxl.load_workbook(buf)
  for ws_x in wb_x.worksheets:
    apply_kpl_styling_to_sheet(ws_x)
  out = BytesIO()
  wb_x.save(out)
  out.seek(0)
  return out


def build_followup_message(emp_name, rows_df, limit=15):
  """رسالة جاهزة للنسخ والإرسال للموظف بمكاتبه اللي تحتاج متابعة"""
  lines = [
      f"السلام عليكم {emp_name}،",
      "هذي المكاتب اللي تحتاج متابعة اليوم (المبلغ المطلوب للوصول لـ 3"
      " مليون):",
      "",
  ]
  for i, (_, r) in enumerate(rows_df.head(limit).iterrows(), 1):
    phone = str(r.get("الهاتف", "") or "").strip()
    phone_txt = f" - هاتف {phone}" if phone and phone.lower() != "nan" else ""
    lines.append(
        f"{i}) {r['اسم المكتب']} ({r['الشورت كود']}) - ناقص"
        f" {float(r['المبلغ المطلوب']):,.0f}{phone_txt}"
    )
  if len(rows_df) > limit:
    lines.append(f"... و {len(rows_df) - limit} مكتب ثاني بملف الإكسل.")
  lines += ["", "يرجى المتابعة وإبلاغي بالنتيجة."]
  return "\n".join(lines)


# --- الحفاظ على حالة الجرد الكلي ومقارنة الشهور في الذاكرة ---
if "pivot_result" not in st.session_state:
  st.session_state["pivot_result"] = None
if "combined_df" not in st.session_state:
  st.session_state["combined_df"] = None
if "perf_summary" not in st.session_state:
  st.session_state["perf_summary"] = None


# ====================================================
# القسم الأول: محفظة ASIA PAY
# ====================================================
with tab1:
  st.markdown("### 💼 محفظة ASIA PAY (قاعدة بيانات دائمة على Supabase)")
  st.markdown("---")

  df = load_wallet_from_db()
  last_balance = get_latest_balance()

  total_deposit = (
      df[df["نوع العملية"] == "إيداع للمحفظة"]["المبلغ"].sum()
      if not df.empty and "نوع العملية" in df.columns
      else 0.0
  )

  col1, col2, col3, col_target = st.columns(4)
  with col1:
    st.metric(
        label="الرصيد (الفعلي) الحالي في المحفظة", value=f"{last_balance:,.2f} د.ع"
    )
  with col2:
    st.metric(
        label="إجمالي مبالغ الإيداعات فقط", value=f"{total_deposit:,.2f} د.ع"
    )
  with col3:
    st.metric(
        label="إجمالي عدد الحركات المسجلة",
        value=str(len(df)) if not df.empty else "0",
    )
  with col_target:
    deposit_target_val = st.number_input(
        "🎯 تاركت الإيداع (Target)",
        value=st.session_state.get("deposit_target_val", 10000000.0),
        step=500000.0,
        format="%.2f",
        key="deposit_target_input",
    )
    st.session_state["deposit_target_val"] = deposit_target_val
    dep_progress = (
        (total_deposit / deposit_target_val) * 100.0
        if deposit_target_val > 0
        else 0.0
    )
    st.metric(
        label="نسبة إنجاز الإيداعات من التاركت", value=f"{dep_progress:,.2f}%"
    )

  st.markdown("---")

  c1, c2, c3 = st.columns(3)
  with c1:
    st.subheader("📥 إيداع للمحفظة")
    with st.form("deposit_form", clear_on_submit=True):
      deposit_amount = st.number_input(
          "المبلغ",
          value=None,
          min_value=0.0,
          step=1000.0,
          format="%.2f",
          key="dep_amt",
          placeholder="اكتب المبلغ هنا...",
      )
      deposit_reason = st.text_input("سبب الإيداع / اسم المودع", key="dep_res")
      submit_deposit = st.form_submit_button("حفظ الإيداع")
      if submit_deposit:
        amt_val = 0.0 if deposit_amount is None else float(deposit_amount)
        if amt_val > 0:
          current_bal = get_latest_balance()
          new_bal = current_bal + amt_val
          if insert_operation(
              "إيداع للمحفظة", amt_val, deposit_reason, "إيداع",
              "لا توجد", new_bal,
          ):
            st.success("تم حفظ الإيداع وتحديث الرصيد في قاعدة البيانات بنجاح!")
            st.rerun()
        else:
          st.warning("يرجى إدخال مبلغ صحيح أكبر من صفر.")

  with c2:
    st.subheader("📤 سحب كاش / مديونية")
    with st.form("withdraw_form", clear_on_submit=True):
      withdraw_amount = st.number_input(
          "المبلغ",
          value=None,
          min_value=0.0,
          step=1000.0,
          format="%.2f",
          key="wit_amt",
          placeholder="اكتب المبلغ هنا...",
      )
      withdraw_reason = st.text_input(
          "اسم المكاتب / السحب منه / المسؤول", key="wit_res"
      )
      payment_method = st.selectbox(
          "طريقة الدفع / الحالة", ["كاش", "ماستر كارد", "مديونية (دين)"]
      )
      submit_withdraw = st.form_submit_button("حفظ السحب")
      if submit_withdraw:
        amt_val = 0.0 if withdraw_amount is None else float(withdraw_amount)
        if amt_val > 0:
          current_bal = get_latest_balance()
          new_bal = current_bal - amt_val
          debt_status = (
              "غير مسدد (مديونية)"
              if payment_method == "مديونية (دين)"
              else "مكتمل"
          )
          if insert_operation(
              "سحب كاش", amt_val, withdraw_reason, payment_method,
              debt_status, new_bal,
          ):
            st.success("تم حفظ السحب وتحديث الرصيد في قاعدة البيانات بنجاح!")
            st.rerun()
        else:
          st.warning("يرجى إدخال مبلغ صحيح أكبر من صفر.")

  with c3:
    st.subheader("🔄 استرجاع مبالغ للمحفظة")
    with st.form("return_form", clear_on_submit=True):
      return_amount = st.number_input(
          "المبلغ الراجع",
          value=None,
          min_value=0.0,
          step=1000.0,
          format="%.2f",
          key="ret_amt",
          placeholder="اكتب المبلغ هنا...",
      )
      return_reason = st.text_input("سبب الاسترجاع / من الجهة", key="ret_res")
      submit_return = st.form_submit_button("إلغاء واسترجاع للمحفظة")
      if submit_return:
        amt_val = 0.0 if return_amount is None else float(return_amount)
        if amt_val > 0:
          current_bal = get_latest_balance()
          new_bal = current_bal + amt_val
          if insert_operation(
              "استرجاع للمحفظة", amt_val, return_reason, "استرجاع",
              "لا توجد", new_bal,
          ):
            st.success("تم استرجاع المبلغ وإضافته للمحفظة بنجاح!")
            st.rerun()
        else:
          st.warning("يرجى إدخال مبلغ صحيح أكبر من صفر.")

  st.markdown("---")
  st.subheader("📋 السجل التفصيلي للعمليات")
  if not df.empty:
    display_df = df.drop(columns=["id"], errors="ignore")
    st.dataframe(display_df, use_container_width=True)

    with st.expander("✏️ تعديل أو حذف عملية سابقة من السجل"):
      if "id" in df.columns:
        row_ids = df["id"].tolist()
        selected_id = st.selectbox(
            "اختر رقم السجل (ID) للتعديل أو الحذف:", row_ids
        )
        if selected_id:
          row_data = df[df["id"] == selected_id].iloc[0]
          with st.form("edit_row_form"):
            st.write(
                f"تعديل السجل ID: {selected_id} | التاريخ:"
                f" {row_data['التاريخ']}"
            )
            new_edit_amount = st.number_input(
                "تعديل المبلغ",
                value=float(row_data["المبلغ"]),
                step=1000.0,
                format="%.2f",
            )
            new_edit_reason = st.text_input(
                "تعديل التفاصيل / الجهة / السبب",
                value=str(row_data["التفاصيل / الجهة / السبب"]),
            )

            col_e1, col_e2 = st.columns(2)
            submit_edit = col_e1.form_submit_button("💾 حفظ التعديلات")
            submit_delete = col_e2.form_submit_button(
                "🗑️ حذف هذا السجل نهائياً"
            )

            if submit_edit:
              if update_operation(
                  selected_id, new_edit_amount, new_edit_reason
              ):
                st.success("تم تحديث السجل بنجاح!")
                st.rerun()

            if submit_delete:
              if delete_operation(selected_id):
                st.success("تم حذف السجل بنجاح!")
                st.rerun()
  else:
    st.info("لا توجد عمليات مسجلة حتى الآن.")

  st.markdown("---")
  st.subheader("📊 جرد الحسابات والإحصائيات الشاملة")
  if not df.empty:
    total_withdrawn = (
        df[df["نوع العملية"] == "سحب كاش"]["المبلغ"].sum()
        if "نوع العملية" in df.columns
        else 0.0
    )
    total_returned = (
        df[df["نوع العملية"] == "استرجاع للمحفظة"]["المبلغ"].sum()
        if "نوع العملية" in df.columns
        else 0.0
    )
    current_remaining = get_latest_balance()

    col_s1, col_s2, col_s3, col_s4 = st.columns(4)
    with col_s1:
      st.metric("إجمالي السحوبات", f"{total_withdrawn:,.2f} د.ع")
    with col_s2:
      st.metric("إجمالي الإيداعات", f"{total_deposit:,.2f} د.ع")
    with col_s3:
      st.metric("إجمالي المبالغ المسترجعة", f"{total_returned:,.2f} د.ع")
    with col_s4:
      st.metric("صافي رصيد المحفظة النهائي", f"{current_remaining:,.2f} د.ع")

  st.markdown("---")
  st.subheader("📋 قائمة الأشخاص والجهات المديونة (غير المسددة)")
  if "حالة الديون" in df.columns:
    debts_df = df[df["حالة الديون"] == "غير مسدد (مديونية)"]
    if not debts_df.empty:
      st.warning(f"تنبيه: لديك {len(debts_df)} مديونيات غير مسددة حالياً.")
      debt_list = []
      debt_map = {}
      for idx, row in debts_df.iterrows():
        label_text = f"ID ({row['id']}) - الجهة/الشخص: {row['التفاصيل / الجهة / السبب']} - المبلغ: {row['المبلغ']} د.ع"
        debt_list.append(label_text)
        debt_map[label_text] = row["id"]

      selected_debt_label = st.selectbox(
          "اختر المديونية لتسديدها:", debt_list
      )
      if st.button("✅ تم التسديد (تحديث وإزالة من المديونية)"):
        real_id = debt_map[selected_debt_label]
        if mark_debt_paid(real_id):
          st.success("تم تسديد المديونية وتحديث حالتها بنجاح!")
          st.rerun()
    else:
      st.info("ممتاز! لا توجد أي مديونيات معلقة حالياً، جميع الحسابات خالصة 🎉.")

# ====================================================
# القسم الثاني: المقارنة بين شهرين
# ====================================================
with tab2:
  st.markdown("### 📊 المقارنة بين أداء المكاتب بين شهرين")
  st.write("قم برفع ملف الشهر الأول والملف الثاني المقارن أدناه.")

  col_u1, col_u2 = st.columns(2)
  with col_u1:
    uploaded_file_8 = st.file_uploader(
        "اختر ملف الشهر الأول (Excel)", type=["xlsx", "xls"], key="file8"
    )
  with col_u2:
    uploaded_file_9 = st.file_uploader(
        "اختر ملف الشهر الثاني (Excel)", type=["xlsx", "xls"], key="file9"
    )

  if uploaded_file_8 is not None and uploaded_file_9 is not None:
    try:
      df8 = pd.read_excel(uploaded_file_8)
      df9 = pd.read_excel(uploaded_file_9)

      df8["Month"] = "الشهر الأول"
      df9["Month"] = "الشهر الثاني"

      combined_df = pd.concat([df8, df9], ignore_index=True)

      amt_candidates = [
          c
          for c in combined_df.columns
          if "amount" in str(c).lower() or "مبلغ" in str(c)
      ]
      amt_col = (
          amt_candidates[0] if amt_candidates else combined_df.columns[0]
      )

      def clean_amount(val):
        if pd.isna(val):
          return 0.0
        val_str = str(val).replace(",", "").strip()
        try:
          return float(val_str)
        except:
          return 0.0

      combined_df["Cleaned_Amount"] = combined_df[amt_col].apply(clean_amount)

      translation_dict = {
          (
              "Agency Commission Roll Up from Independent Store to Head Office"
          ): "ترحيل عمولات الوكالة من المتاجر المستقلة إلى الإدارة الرئيسية",
          "Auto Claw Back": "استرجاع تلقائي للأموال",
          "Commission Payment for Head Office": "دفع العمولات للإدارة الرئيسية",
          "Commission Payment for Independent Stores": (
              "دفع العمولات للمتاجر المستقلة"
          ),
          "Commission Roll Down for Independent Store": (
              "تنزيل العمولات للمتاجر المستقلة"
          ),
          "Customer Buy Goods Fee from Merchant": "أجور شراء بضائع من التاجر",
          "Customer Deposit at Agent": "إيداع نقدي للزبون لدى الوكيل",
          "Customer Withdraw at Agent": "سحب نقدي للزبون لدى الوكيل",
          "Organization Buy Airtime": "شراء رصيد / تعبئة من المؤسسة",
          "Organization Buy Electronic Vouchers": "شراء قسائم إلكترونية من المؤسسة",
          "Organization Deposit of Funds": "إيداع أموال للمؤسسة",
          (
              "Organization Inter Account Transfer - ORG to Agent"
          ): "تحويل بين حساب المؤسسة وحساب الوكيل",
          (
              "Organization Intra Account Transfer - Child to Child"
          ): "تحويل داخلي بين الفروع",
      }

      reason_col = (
          "Reason Type"
          if "Reason Type" in combined_df.columns
          else combined_df.columns[0]
      )
      combined_df["Arabic Translation"] = combined_df[reason_col].apply(
          lambda x: translation_dict.get(str(x), str(x))
      )

      code_col = (
          "Short Code"
          if "Short Code" in combined_df.columns
          else ("G" if "G" in combined_df.columns else combined_df.columns[0])
      )
      name_col = (
          "Arabic Name"
          if "Arabic Name" in combined_df.columns
          else (
              "F"
              if "F" in combined_df.columns
              else (
                  combined_df.columns
                  if len(combined_df.columns) > 1
                  else combined_df.columns[0]
              )
          )
      )

      combined_df["عدد حركات"] = 1

      pivot_result = combined_df.pivot_table(
          index=[code_col, name_col, reason_col, "Arabic Translation"],
          columns="Month",
          values=["Cleaned_Amount", "عدد حركات"],
          aggfunc={"Cleaned_Amount": "sum", "عدد حركات": "sum"},
          fill_value=0,
      ).reset_index()

      st.session_state["pivot_result"] = pivot_result
      st.session_state["combined_df"] = combined_df

      st.success("✅ تمت معالجة وحفظ المقارنة بين الشهرين بنجاح!")

    except Exception as e:
      st.error(f"⚠️ حدث خطأ أثناء المعالجة: {e}")

  if st.session_state["pivot_result"] is not None:
    st.subheader("📋 جدول مقارنة الجرد المحفوظ")
    st.dataframe(st.session_state["pivot_result"], use_container_width=True)

    output_filename = "Final_Inventory_Comparison_Report.xlsx"
    buffer_pivot = BytesIO()

    df_to_save_pivot = st.session_state["pivot_result"].copy()
    if isinstance(df_to_save_pivot.columns, pd.MultiIndex):
      df_to_save_pivot.columns = [
          "_".join([str(c) for c in col if col != ""])
          for col in df_to_save_pivot.columns
      ]

    with pd.ExcelWriter(buffer_pivot, engine="openpyxl") as writer:
      df_to_save_pivot.to_excel(writer, index=False, sheet_name="Comparison")

    # تطبيق تنسيق KPL على ملف البايفوت
    buffer_pivot.seek(0)
    wb_p = openpyxl.load_workbook(buffer_pivot)
    apply_kpl_styling_to_sheet(wb_p.active)
    buffer_pivot = BytesIO()
    wb_p.save(buffer_pivot)
    buffer_pivot.seek(0)

    st.download_button(
        label="📥 تحميل تقرير المقارنة (Excel)",
        data=buffer_pivot,
        file_name=output_filename,
        mime=(
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        ),
    )
  else:
    st.info("💡 يرجى رفع ملفات الشهرين في الأعلى لعرض وجرد البيانات.")

# ====================================================
# القسم الثالث: نسبة الإنجاز للمقارنة بين شهرين
# ====================================================
with tab3:
  st.markdown("### ⭐ نسبة الإنجاز والتقييم للمقارنة بين شهرين")
  st.write(
      "هذا القسم يعتمد على بيانات المقارنة بين الشهور لتقييم إنجاز المكاتب."
  )

  if (
      st.session_state["combined_df"] is not None
      and not st.session_state["combined_df"].empty
  ):
    df_combined = st.session_state["combined_df"]

    code_col = (
        "Short Code"
        if "Short Code" in df_combined.columns
        else ("G" if "G" in df_combined.columns else df_combined.columns[0])
    )
    name_col = (
        "Arabic Name"
        if "Arabic Name" in df_combined.columns
        else (
            "F"
            if "F" in df_combined.columns
            else (
                df_combined.columns
                if len(df_combined.columns) > 1
                else df_combined.columns[0]
            )
        )
    )

    if code_col in df_combined.columns and name_col in df_combined.columns:
      perf_summary = (
          df_combined.groupby([code_col, name_col])
          .agg(
              إجمالي_العمليات=("Cleaned_Amount", "count"),
              مجموع_المبالغ=("Cleaned_Amount", "sum"),
          )
          .reset_index()
      )

      target_benchmark = 10000000.0

      def calc_performance_and_progress(row):
        amt = row["مجموع_المبالغ"]
        progress_pct = min(100.0, (amt / target_benchmark) * 100.0)

        if amt > 5000000:
          perf_desc = "ممتاز (95%)"
          points = int(amt / 10000)
        elif amt > 2000000:
          perf_desc = "جيد جداً (85%)"
          points = int(amt / 10000)
        elif amt > 500050:
          perf_desc = "جيد (75%)"
          points = int(amt / 10000)
        else:
          perf_desc = "مقبول (60%)"
          points = int(amt / 10000)
        return pd.Series([perf_desc, progress_pct, points])

      perf_summary[[
          "نسبة الأداء",
          "نسبة الإنجاز (%)",
          "النقاط المكتسبة",
      ]] = perf_summary.apply(calc_performance_and_progress, axis=1)

      st.session_state["perf_summary"] = perf_summary
      st.success("✅ تم احتساب نسبة الإنجاز والتقييم للمكاتب!")
      st.dataframe(perf_summary, use_container_width=True)

      st.markdown("### 📈 مقارنة نسب الإنجاز للمكاتب")
      chart_df = perf_summary.set_index(name_col)["نسبة الإنجاز (%)"]
      st.bar_chart(chart_df)
    else:
      st.warning("⚠️ الأعمدة المطلوبة غير مطابقة.")
  else:
    st.info(
        "📌 يرجى رفع ملفات الشهرين في تبويب **(📊 المقارنة بين شهرين)** أولاً."
    )

# ====================================================
# التبويب الرابع: KPI (دمج الحركات + الإكسل الاختياري + ورقة Wallet report)
# ====================================================
with tab_kpi:
  st.markdown("### 📈 لوحة مؤشرات الأداء (KPI)")
  st.write(
      "1. رفـع ملف الإكسل الخاص بالحركات و Wallet report (إجباري).\n2. رفـع ملف المندوبين/الإكسل الاختياري لدمجه كلياً حسب الشورت كود."
  )

  col_k1, col_k2 = st.columns(2)
  with col_k1:
    kpi_uploaded_file = st.file_uploader(
        "اختر ملف الإكسل الخاص بالحركات و Wallet report (KPI)",
        type=["xlsx", "xls"],
        key="kpi_main_file_final_v7",
    )
  with col_k2:
    rep_uploaded_file = st.file_uploader(
        "اختر الإكسل الاختياري للمطوفة/المندوبين",
        type=["xlsx", "xls"],
        key="kpi_rep_file_final_v7",
    )

  cum_uploaded_file = st.file_uploader(
      "اختر ملف الرصيد التراكمي السابق (شورت كود + الرصيد التراكمي) - اختياري",
      type=["xlsx", "xls"],
      key="kpi_cum_file_v1",
  )

  cum_day_num = st.number_input(
      "اليوم الحالي من الشهر (عدد الأيام المحسوبة بالتراكمي)",
      min_value=1,
      max_value=31,
      value=int(pd.Timestamp.now().day),
      step=1,
      key="kpi_cum_day_v1",
  )

  snap_date_input = st.date_input(
      "تاريخ رصيد المحفظة (يُستعمل فقط إذا ما انقرأ تاريخ التقرير تلقائياً)",
      value=(get_now_baghdad() - pd.Timedelta(days=1)).date(),
      key="kpi_snap_date_v1",
  )

  if kpi_uploaded_file is not None:
    try:
      excel_obj = pd.ExcelFile(kpi_uploaded_file)
      sheet_names = excel_obj.sheet_names
      kpi_df = pd.read_excel(excel_obj, sheet_name=0)

      # --- استخراج رصيد المحفظة من Wallet report إن وجد ---
      wallet_balance_map = {}
      wallet_report_date = None
      wallet_date_col = None
      wallet_sheet_name = next(
          (s for s in sheet_names if "wallet" in s.lower()), None
      )
      if wallet_sheet_name:
        try:
          w_df = pd.read_excel(excel_obj, sheet_name=wallet_sheet_name)
          wallet_report_date, wallet_date_col = detect_wallet_report_date(w_df)
          h_col_w = next(
              (c for c in w_df.columns if "accounttype" in str(c).lower()), None
          )
          r_col_w = next(
              (c for c in w_df.columns if "balance" in str(c).lower()), None
          )
          e_col_w = next(
              (
                  c
                  for c in w_df.columns
                  if str(c).strip().lower()
                  in ["shortcode", "short code", "short_code", "g", "e"]
              ),
              None,
          )
          if not e_col_w and len(w_df.columns) > 6:
            e_col_w = w_df.columns[6]
          if not h_col_w and len(w_df.columns) > 7:
            h_col_w = w_df.columns[7]
          if not r_col_w and len(w_df.columns) > 17:
            r_col_w = w_df.columns[17]

          if h_col_w and r_col_w and e_col_w:
            mask_h = (
                w_df[h_col_w].astype(str).str.strip()
                == "Organization E-Money Account"
            )
            filtered_w = w_df[mask_h].copy()

            def clean_balance_val(val):
              if pd.isna(val):
                return 0.0
              s = str(val).strip()
              if not s:
                return 0.0
              neg = False
              if s.startswith("(") and s.endswith(")"):
                neg = True
                s = s[1:-1].strip()
              s = s.replace(",", "")
              try:
                num = float(s)
                return -num if neg else num
              except ValueError:
                return 0.0

            filtered_w["cleaned_R"] = filtered_w[r_col_w].apply(
                clean_balance_val
            )
            filtered_w["key_clean"] = filtered_w[e_col_w].apply(
                normalize_short_code
            )
            wallet_balance_map = (
                filtered_w.groupby("key_clean")["cleaned_R"].sum().to_dict()
            )
        except Exception:
          pass

      def get_col_safe(preferred_name, fallback_idx, df_target):
        if preferred_name in df_target.columns:
          return preferred_name
        cols_local = [str(c).strip() for c in df_target.columns.tolist()]
        if len(cols_local) > fallback_idx:
          return df_target.columns[fallback_idx]
        return df_target.columns[0] if len(cols_local) > 0 else None

      g_col_name = get_col_safe("Short Code", 6, kpi_df)
      f_col_name = get_col_safe("Arabic Name", 5, kpi_df)
      b_col_name = get_col_safe("B", 1, kpi_df)
      c_col_name = get_col_safe("Reason Type", 2, kpi_df)
      t_col_name = get_col_safe("T", 19, kpi_df)

      work_kpi = pd.DataFrame()
      work_kpi["G_clean"] = (
          kpi_df[g_col_name].apply(normalize_short_code)
          if g_col_name in kpi_df.columns
          else pd.Series([""] * len(kpi_df))
      )
      # G_upper_key هو نفسه الكود الموحّد (نفس دالة التوحيد لكل المصادر)
      work_kpi["G_upper_key"] = work_kpi["G_clean"]
      work_kpi["F_clean"] = (
          kpi_df[f_col_name].astype(str).str.strip()
          if f_col_name in kpi_df.columns
          else pd.Series([""] * len(kpi_df))
      )
      work_kpi["B_clean"] = (
          kpi_df[b_col_name].astype(str).str.strip()
          if b_col_name in kpi_df.columns
          else pd.Series([""] * len(kpi_df))
      )
      # عمود Reason Type (C) - يُستخدم لتصنيف عمليات
      # "Organization Intra Account Transfer-Top to Child"
      work_kpi["C_clean"] = (
          kpi_df[c_col_name].astype(str).str.strip()
          if c_col_name in kpi_df.columns
          else pd.Series([""] * len(kpi_df))
      )

      raw_t_series = (
          kpi_df[t_col_name].astype(str)
          if t_col_name in kpi_df.columns
          else pd.Series(["0"] * len(kpi_df))
      )
      cleaned_t_numeric = (
          raw_t_series.str.replace(",", "", regex=False)
          .str.replace(" ", "", regex=False)
          .str.replace("$", "", regex=False)
      )
      work_kpi["T_num"] = pd.to_numeric(
          cleaned_t_numeric, errors="coerce"
      ).fillna(0.0)

      # عمود R (التاريخ): يُستخدم لفرز الإيداع إلى 1-15 و 16-31
      if "R" in kpi_df.columns:
        r_col_name = "R"
      elif len(kpi_df.columns) > 17:
        r_col_name = kpi_df.columns[17]
      else:
        r_col_name = None

      if r_col_name is None:
        r_dates = pd.to_datetime(pd.Series(pd.NaT, index=kpi_df.index))
      else:
        r_raw = kpi_df[r_col_name]
        if pd.api.types.is_datetime64_any_dtype(r_raw):
          r_dates = r_raw
        else:
          r_str = r_raw.astype(str).str.strip()
          r_iso_mask = r_str.str.match(r"^\d{4}-\d{2}-\d{2}")
          # صيغة 2026-11-05 تتقرأ سنة-شهر-يوم، وغيرها تتقرأ يوم أولاً
          r_dates = pd.to_datetime(r_str.where(r_iso_mask), errors="coerce")
          r_dates = r_dates.fillna(
              pd.to_datetime(
                  r_str.where(~r_iso_mask), errors="coerce", dayfirst=True
              )
          )
      work_kpi["R_date"] = r_dates

      # --- فحص تاريخ التقرير: لازم يكون تقرير أمس (آخر تاريخ بعمود R) ---
      report_expected_date = (get_now_baghdad() - pd.Timedelta(days=1)).date()
      report_valid_dates = r_dates.dropna()
      report_last_date = (
          report_valid_dates.max().date() if not report_valid_dates.empty else None
      )
      report_src = "آخر معاملة (عمود R بالعمليات)"
      if report_last_date is None:
        report_date_ok = False
        st.warning(
            "⚠️ ما كدرت أقرأ التاريخ من عمود R بالتقرير، فما أكدر أتأكد إنه"
            f" تقرير أمس ({report_expected_date:%d/%m/%Y}). افتح التقرير وتأكد"
            " من التاريخ بنفسك."
        )
      elif report_last_date == report_expected_date:
        report_date_ok = True
        st.success(
            f"✅ تاريخ التقرير صحيح: آخر تاريخ بيه {report_last_date:%d/%m/%Y}"
            f" (تقرير أمس) — المصدر: {report_src}."
        )
      else:
        report_date_ok = False
        day_diff = (report_expected_date - report_last_date).days
        if day_diff > 0:
          st.error(
              f"⛔ انتبه! هذا مو تقرير أمس ({report_src}). آخر تاريخ بالتقرير"
              f" {report_last_date:%d/%m/%Y} والمفروض {report_expected_date:%d/%m/%Y}"
              f" (أمس). التقرير قديم بـ {day_diff} يوم. نزّل التقرير الصحيح"
              " قبل ما تشتغل عليه."
          )
        else:
          st.error(
              f"⛔ انتبه! آخر تاريخ بالتقرير {report_last_date:%d/%m/%Y} أحدث"
              f" من أمس ({report_expected_date:%d/%m/%Y}). تأكد إنك رفعت"
              " الملف الصحيح."
          )

      # شيل الصفوف اللي طلع كودها فاضي بعد التوحيد (صفوف فارغة/تالفة)
      work_kpi = work_kpi[work_kpi["G_upper_key"] != ""]

      target_ops = [
          "Merchant Payment",
          "Airtime Top-up",
          "Cash In",
          "Cash Out",
          "Bulk B2B Transfer",
          "Super Transaction",
          "E-money Deposit",
          "Electronic Vouchers",
      ]

      # --- تجميع مبالغ "Organization Intra Account Transfer-Top to Child"
      # مصنفة حسب الشورت كود الموحّد ---
      b2b_summary = (
          work_kpi[
              work_kpi["C_clean"].str.lower()
              == "organization intra account transfer-top to child"
          ]
          .groupby("G_upper_key")["T_num"]
          .sum()
          .to_dict()
      )

      kpi_grouped = {}
      for (g_v, f_v), grp in work_kpi.groupby(
          ["G_upper_key", "F_clean"], dropna=False
      ):
        g_str = str(g_v).strip()
        # لو نفس الكود عنده أكثر من اسم بالملف الأصلي، ندمج كل حركاته سوا
        if g_str in kpi_grouped:
          prev_f, prev_grp = kpi_grouped[g_str]
          kpi_grouped[g_str] = (
              prev_f or f_v,
              pd.concat([prev_grp, grp], ignore_index=True),
          )
        else:
          kpi_grouped[g_str] = (f_v, grp)

      all_short_codes = set(kpi_grouped.keys())

      # --- قراءة الدمج من الإكسل الاختياري ---
      opt_df = None
      opt_join_col = None
      opt_name_col = None
      opt_address_col = None
      opt_phone_col = None
      if rep_uploaded_file is not None:
        try:
          opt_df = pd.read_excel(rep_uploaded_file)

          # عمود الشورت كود بالملف الاختياري
          opt_join_col = find_col_flexible(
              opt_df.columns, ["shortcode", "كود"]
          )
          if opt_join_col is None and len(opt_df.columns) > 0:
            opt_join_col = opt_df.columns[0]

          # عمود الاسم بالملف الاختياري (يُستخدم كمصدر رئيسي للاسم) -
          # بحث مرن يطابق "OrganizationArabicName" أو "Arabic Name" أو غيرها
          opt_name_col = find_col_flexible(
              opt_df.columns,
              ["organizationarabicname", "arabicname", "الاسم", "name"],
          )
          # عمود العنوان بالملف الاختياري
          opt_address_col = find_col_flexible(
              opt_df.columns, ["address", "العنوان"]
          )
          # عمود رقم الهاتف بالملف الاختياري
          opt_phone_col = find_col_flexible(
              opt_df.columns, ["msisdn", "phone", "mobile", "هاتف"]
          )

          opt_df["_opt_key"] = opt_df[opt_join_col].apply(normalize_short_code)
          all_short_codes = all_short_codes | set(
              opt_df["_opt_key"].dropna().astype(str).tolist()
          )
        except Exception as e_opt:
          st.warning(f"⚠️ ملاحظة قراءة الإكسل الاختياري: {e_opt}")
          opt_df = None

      # --- قراءة ملف الرصيد التراكمي السابق (اختياري) ---
      cum_prev_map = {}
      if cum_uploaded_file is not None:
        try:
          cum_df = pd.read_excel(cum_uploaded_file)
          cum_code_col = find_col_flexible(
              cum_df.columns, ["shortcode", "كود"]
          )
          if cum_code_col is None:
            cum_code_col = cum_df.columns[0]
          cum_val_col = find_col_flexible(
              cum_df.columns, ["الرصيدالتراكمي", "تراكمي", "cumulative"]
          )
          if cum_val_col is None:
            cum_val_col = find_col_flexible(cum_df.columns, ["رصيد", "balance"])
          if cum_val_col is None or cum_val_col == cum_code_col:
            cum_val_col = cum_df.columns[1] if len(cum_df.columns) > 1 else None

          if cum_val_col is not None:
            cum_df["_cum_key"] = cum_df[cum_code_col].apply(
                normalize_short_code
            )
            cum_df["_cum_val"] = pd.to_numeric(
                cum_df[cum_val_col]
                .astype(str)
                .str.replace(",", "", regex=False)
                .str.replace(" ", "", regex=False),
                errors="coerce",
            ).fillna(0.0)
            cum_prev_map = (
                cum_df[cum_df["_cum_key"] != ""]
                .groupby("_cum_key")["_cum_val"]
                .sum()
                .to_dict()
            )
            all_short_codes = all_short_codes | set(cum_prev_map.keys())
        except Exception as e_cum:
          st.warning(f"⚠️ ملاحظة قراءة ملف الرصيد التراكمي: {e_cum}")
          cum_prev_map = {}

      # --- تاركت 3 مليون بناءً على الرصيد التراكمي ---
      # 3 مليون خلال 30 يوم = 100 الف يومياً (المسار المثالي)
      cum_target_val = 3000000.0
      cum_daily_pace = cum_target_val / 30.0
      cum_expected_now = cum_daily_pace * float(cum_day_num)

      # كل المكاتب الموجودة بورقة Wallet report (حتى الفروزن اللي ما عندها حركات)
      all_short_codes = all_short_codes | {
          str(k) for k in wallet_balance_map.keys() if str(k).strip()
      }
      all_short_codes.discard("")

      opt_data_map = {}
      if opt_df is not None and "_opt_key" in opt_df.columns:
        other_cols = [c for c in opt_df.columns if c != "_opt_key"]
        for _, orow in opt_df.iterrows():
          o_k = str(orow["_opt_key"]).strip()
          if o_k and o_k != "NAN":
            opt_data_map[o_k] = {c: orow[c] for c in other_cols}

      kpi_rows_list = []
      for g_v in sorted(list(all_short_codes)):
        f_v = ""
        if g_v in kpi_grouped:
          f_val_found, grp = kpi_grouped[g_v]
          f_v = f_val_found
        else:
          grp = pd.DataFrame(
              columns=["G_clean", "F_clean", "B_clean", "C_clean", "T_num"]
          )

        # اسم المكتب: يُؤخذ أولاً من عمود الاسم بالإكسل الاختياري
        # (اللي تم لقطته بالبحث المرن)، ولو فاضي يرجع للاسم من الملف
        # الأصلي كحل احتياطي
        name_from_opt = ""
        if opt_name_col is not None:
          raw_name_val = opt_data_map.get(g_v, {}).get(opt_name_col, "")
          name_from_opt = (
              "" if pd.isna(raw_name_val) else str(raw_name_val).strip()
          )
        office_name = name_from_opt if name_from_opt else f_v

        # العنوان ورقم الهاتف: من الإكسل الاختياري عبر البحث المرن
        address_val = ""
        if opt_address_col is not None:
          raw_addr = opt_data_map.get(g_v, {}).get(opt_address_col, "")
          address_val = "" if pd.isna(raw_addr) else str(raw_addr).strip()

        phone_val = ""
        if opt_phone_col is not None:
          raw_phone = opt_data_map.get(g_v, {}).get(opt_phone_col, "")
          phone_val = "" if pd.isna(raw_phone) else str(raw_phone).strip()

        # مجموع "Organization Intra Account Transfer-Top to Child" لهذا
        # الشورت كود، مأخوذ من b2b_summary المُجهّز مسبقاً
        total_b2b_sum = b2b_summary.get(g_v, 0.0)

        if not grp.empty:
          high_t_count = int((grp["T_num"] > 4999).sum())
        else:
          high_t_count = 0

        # رقم حقيقي (float) بدل نص، حتى يبقى قابل للحساب والفلترة بالإكسل
        # مباشرة، وتنسيق الفواصل يصير من خصائص الإكسل (number_format)
        formatted_b2b = float(total_b2b_sum)

        w_bal = wallet_balance_map.get(g_v, 0.0)

        row_item = {
            "Short Code": g_v,
            "Organiztione Arabic name": office_name,
            "address": address_val,
            "msisdn": phone_val,
            "Busines to Business transfer": formatted_b2b,
            "حركه 100 الف": "Done" if total_b2b_sum > 99000 else "",
            "حركه 3 مليون": "Done" if total_b2b_sum > 2999000 else "",
            "اربع حركات": "Done" if high_t_count >= 4 else "",
            # رقم حقيقي هنا أيضاً لنفس السبب
            "رصيد المحفظة": (
                float(w_bal) if isinstance(w_bal, (int, float)) else w_bal
            ),
        }

        # الرصيد التراكمي = التراكمي السابق + رصيد المحفظة لليوم
        if cum_uploaded_file is not None:
          w_today = float(w_bal) if isinstance(w_bal, (int, float)) else 0.0
          cum_total = float(cum_prev_map.get(g_v, 0.0)) + w_today
          row_item["الرصيد التراكمي"] = cum_total

          # حركه 3 مليون تعتمد هنا على الرصيد التراكمي
          if cum_total >= cum_target_val:
            row_item["حركه 3 مليون"] = "Done"
            row_item["وضع المحفظة"] = "Done"
          elif cum_total >= cum_expected_now:
            row_item["حركه 3 مليون"] = ""
            row_item["وضع المحفظة"] = "مثالي"
          else:
            row_item["حركه 3 مليون"] = ""
            row_item["وضع المحفظة"] = "لازم تعوض"
          row_item["المبلغ المطلوب تعويضه"] = max(
              0.0, cum_expected_now - cum_total
          )

        # دمج أي أعمدة إضافية أخرى من الإكسل الاختياري إن وجدت
        for c_k, c_v in opt_data_map.get(g_v, {}).items():
          if c_k not in row_item:
            row_item[c_k] = c_v

        for op in target_ops:
          if not grp.empty:
            count_val = grp["B_clean"].str.lower() == op.lower()
            if op == "E-money Deposit":
              # مجموع المبالغ من عمود T بدل العدد
              row_item[f"عدد ({op})"] = float(
                  grp.loc[count_val, "T_num"].sum()
              )
            else:
              row_item[f"عدد ({op})"] = int(count_val.sum())
          else:
            row_item[f"عدد ({op})"] = 0

        kpi_rows_list.append(row_item)

      final_kpi_table = pd.DataFrame(kpi_rows_list)

      # الترتيب النهائي المطلوب: كود المكتب - الاسم - العنوان - الهاتف -
      # مجموع المبالغ - الحركات - رصيد المحفظة - ثم بقية الأعمدة
      explicit_order = [
          "Short Code",
          "Organiztione Arabic name",
          "address",
          "msisdn",
          "Busines to Business transfer",
          "حركه 100 الف",
          "حركه 3 مليون",
          "اربع حركات",
          "رصيد المحفظة",
      ]
      # أعمدة الرصيد التراكمي تكون آخر شي بالجدول
      last_cols_order = [
          "الرصيد التراكمي",
          "وضع المحفظة",
          "المبلغ المطلوب تعويضه",
      ]
      existing_cols = [
          c for c in explicit_order if c in final_kpi_table.columns
      ]
      last_cols = [c for c in last_cols_order if c in final_kpi_table.columns]
      remaining_cols = [
          c
          for c in final_kpi_table.columns
          if c not in existing_cols and c not in last_cols
      ]
      final_kpi_table = final_kpi_table[
          existing_cols + remaining_cols + last_cols
      ]

      # --- ملخص تاركت الموظفين (حسب حركه 100 الف وحركه 3 مليون) ---
      # يُحسب قبل حذف الأعمدة J و K و L حتى لا يضيع عمود اسم الموظف
      emp_summary_df = None
      emp_col_name = find_col_flexible(
          final_kpi_table.columns,
          ["اسمالموظف", "الموظف", "employee", "staff", "مندوب"],
      )
      if emp_col_name is not None:
        emp_work = final_kpi_table.copy()
        emp_work["_emp"] = (
            emp_work[emp_col_name].fillna("").astype(str).str.strip()
        )
        # استبعاد المكاتب بدون موظف، وأي اسم فروزن (Frozen)
        emp_work = emp_work[
            (emp_work["_emp"] != "")
            & ~emp_work["_emp"].str.lower().str.contains("frozen", regex=False)
            & ~emp_work["_emp"].str.contains("فروزن", regex=False)
        ]
        emp_work["_d100"] = (emp_work["حركه 100 الف"] == "Done").astype(int)
        # حركه 3 مليون للموظف: تشمل المثالي و Done (حسب وضع المحفظة)
        # وإذا ما انرفع ملف الرصيد التراكمي، يرجع على Done فقط
        if "وضع المحفظة" in emp_work.columns:
          emp_work["_d3m"] = (
              emp_work["وضع المحفظة"].isin(["Done", "مثالي"]).astype(int)
          )
        else:
          emp_work["_d3m"] = (emp_work["حركه 3 مليون"] == "Done").astype(int)
        emp_summary_df = (
            emp_work.groupby("_emp")
            .agg(
                offices=("_emp", "count"),
                d100=("_d100", "sum"),
                d3m=("_d3m", "sum"),
            )
            .reset_index()
        )
        # التاركتات المحفوظة للشهر الحالي (تتصفر تلقائياً أول كل شهر)
        emp_month_key = get_current_month_key()
        saved_targets = load_employee_targets(emp_month_key)
        emp_summary_df["t100"] = emp_summary_df["_emp"].apply(
            lambda n: saved_targets.get(n, (0.0, 0.0))[0]
        )
        emp_summary_df["t3m"] = emp_summary_df["_emp"].apply(
            lambda n: saved_targets.get(n, (0.0, 0.0))[1]
        )
        emp_summary_df["p100"] = [
            round(d / t * 100.0, 1) if t > 0 else 0.0
            for d, t in zip(emp_summary_df["d100"], emp_summary_df["t100"])
        ]
        emp_summary_df["p3m"] = [
            round(d / t * 100.0, 1) if t > 0 else 0.0
            for d, t in zip(emp_summary_df["d3m"], emp_summary_df["t3m"])
        ]
        emp_summary_df = emp_summary_df[
            ["_emp", "offices", "t100", "d100", "p100", "t3m", "d3m", "p3m"]
        ]
        emp_summary_df.columns = [
            "اسم الموظف",
            "عدد المكاتب",
            "تاركت حركه 100 الف",
            "المحقق حركه 100 الف",
            "نسبة حركه 100 الف (%)",
            "تاركت حركه 3 مليون",
            "المحقق حركه 3 مليون",
            "نسبة حركه 3 مليون (%)",
        ]

      # --- تاركت إيداعات الشركات من عدد (E-money Deposit) ---
      # يُحسب قبل حذف الأعمدة J و K و L
      dep_target_total = 1000000000.0
      dep_expected_now = (dep_target_total / 30.0) * float(cum_day_num)
      dep_companies = [
          ("MA0012", "علاء سيل"),
          ("MA0026", "الغد الموعود"),
      ]
      dep_rows = []
      for dep_target_code, dep_default_name in dep_companies:
        # تقرير كربلاء يطلع MA0012 فقط، وتقرير بابل يطلع MA0026 فقط:
        # الشركة تظهر فقط إذا موجودة بحركات التقرير الإجباري المرفوع
        if dep_target_code not in kpi_grouped:
          continue
        dep_amount = 0.0
        dep_name = dep_default_name
        dep_match = final_kpi_table[
            final_kpi_table["Short Code"] == dep_target_code
        ]
        if not dep_match.empty:
          if "عدد (E-money Deposit)" in dep_match.columns:
            dep_amount = float(dep_match["عدد (E-money Deposit)"].iloc[0])
          found_name = str(
              dep_match["Organiztione Arabic name"].iloc[0]
          ).strip()
          if found_name and found_name.lower() != "nan":
            dep_name = found_name

        if dep_amount >= dep_target_total:
          dep_status = "Done"
        elif dep_amount >= dep_expected_now:
          dep_status = "مثالي"
        else:
          dep_status = "لازم تعوض"

        # فرز الإيداع حسب تاريخ عمود R: من 1 إلى 15 ومن 16 إلى 31 (شامل)
        _, dep_grp = kpi_grouped[dep_target_code]
        dep_is_deposit = dep_grp["B_clean"].str.lower() == "e-money deposit"
        dep_day = dep_grp["R_date"].dt.day
        dep_first_half = float(
            dep_grp.loc[dep_is_deposit & (dep_day <= 15), "T_num"].sum()
        )
        dep_second_half = float(
            dep_grp.loc[dep_is_deposit & (dep_day >= 16), "T_num"].sum()
        )

        dep_rows.append({
            "الشورت كود": dep_target_code,
            "اسم الشركة": dep_name,
            "تاركت الإيداعات": dep_target_total,
            "المطلوب لحد اليوم": dep_expected_now,
            "الإيداع الحالي": dep_amount,
            "الحالة": dep_status,
            "المبلغ المطلوب تعويضه": max(0.0, dep_expected_now - dep_amount),
            "نسبة الإنجاز (%)": round(
                dep_amount / dep_target_total * 100.0, 1
            ),
            "إيداع من 1 إلى 15": dep_first_half,
            "إيداع من 16 إلى 31": dep_second_half,
        })

      dep_summary_df = pd.DataFrame(
          dep_rows,
          columns=[
              "الشورت كود",
              "اسم الشركة",
              "تاركت الإيداعات",
              "المطلوب لحد اليوم",
              "الإيداع الحالي",
              "الحالة",
              "المبلغ المطلوب تعويضه",
              "نسبة الإنجاز (%)",
              "إيداع من 1 إلى 15",
              "إيداع من 16 إلى 31",
          ],
      )

      # --- حفظ نسخة كاملة من النتائج لتبويب العشوائيات (قبل حذف J و K و L) ---
      st.session_state["kpi_full_table"] = final_kpi_table.copy()
      st.session_state["kpi_emp_summary"] = emp_summary_df
      st.session_state["kpi_emp_col"] = emp_col_name
      st.session_state["kpi_work_df"] = work_kpi.copy()
      st.session_state["kpi_dep_summary"] = dep_summary_df.copy()

      # --- حفظ لقطة رصيد المحفظة بقاعدة البيانات (تلقائي) ---
      # يحفظ مرة وحدة لكل ملف وتاريخ، مو مع كل تحديث للصفحة
      if wallet_balance_map:
        # تاريخ اللقطة = آخر تاريخ بالتقرير إذا انقرأ، وإلا الخانة اللي فوق
        snap_date_val = (
            report_last_date
            if report_last_date is not None
            else pd.Timestamp(snap_date_input).date()
        )
        snap_sig = (
            f"{kpi_uploaded_file.name}|{getattr(kpi_uploaded_file, 'size', 0)}"
            f"|{snap_date_val}"
        )
        snap_allowed = True
        if not report_date_ok:
          snap_allowed = st.checkbox(
              "💾 احفظ رصيد المحفظة رغم إن تاريخ التقرير مو تقرير أمس"
              f" (ينحفظ بتاريخ {snap_date_val:%d/%m/%Y})",
              value=False,
              key="snap_force_save_v1",
          )
          if not snap_allowed:
            st.warning(
                "⏸️ ما انحفظ رصيد المحفظة تلقائياً لأن تاريخ التقرير مو"
                " تقرير أمس."
            )
        if snap_allowed and st.session_state.get("snap_saved_sig") != snap_sig:
          saved_n = save_wallet_snapshot(snap_date_val, wallet_balance_map)
          if saved_n > 0:
            st.session_state["snap_saved_sig"] = snap_sig
            st.session_state["snap_last_msg"] = (
                f"💾 تم حفظ رصيد المحفظة بتاريخ {snap_date_val:%d/%m/%Y}"
                f" لـ {saved_n} مكتب."
            )
        if st.session_state.get("snap_last_msg"):
          st.success(st.session_state["snap_last_msg"])
      else:
        st.caption(
            "ما انلقت أرصدة بورقة Wallet report، فما انحفظت لقطة رصيد."
        )

      # حذف الأعمدة J و K و L (الأعمدة رقم 10 و 11 و 12) من التقرير
      cols_to_drop_jkl = [
          c for i, c in enumerate(final_kpi_table.columns) if i in (9, 10, 11)
      ]
      final_kpi_table = final_kpi_table.drop(columns=cols_to_drop_jkl)

      # --- تشخيص حالة المكاتب (Active / غير نشط) ---
      _dg_map, _dg_cols = build_status_map((kpi_uploaded_file, rep_uploaded_file))
      if _dg_map and "Short Code" in final_kpi_table.columns:
        _dg_codes = final_kpi_table["Short Code"].apply(normalize_short_code)
        _dg_state = _dg_codes.map(_dg_map)
        st.info(
            f"🔎 حالة المكاتب بالتقرير: نشط {int((_dg_state == True).sum()):,}"
            f" | غير نشط {int((_dg_state == False).sum()):,}"
            f" | بدون حالة {int(_dg_state.isna().sum()):,}"
            f" — الأعمدة المستعملة: {', '.join(_dg_cols)}"
        )
      else:
        st.warning(
            "🔎 ما لقيت عمود حالة المكتب بأي ورقة. أعمدة Wallet report:"
            f" {list(w_df.columns) if 'w_df' in dir() else 'ما لقيت ورقة Wallet'}"
        )

      st.subheader(
          "📋 نتيجة تقرير الـ KPI (دمج شامل للحركات + الإكسل الاختياري +"
          " المحفظة بالترتيب المطلوب)"
      )
      st.dataframe(
          style_with_commas(final_kpi_table), use_container_width=True
      )

      st.subheader("🎯 تاركت الموظفين (حسب حركه 100 الف وحركه 3 مليون)")
      if emp_summary_df is not None:
        st.dataframe(
            style_with_commas(emp_summary_df.rename(columns=FOUR_MOVES_RENAME)),
            use_container_width=True,
        )

        with st.expander(
            "✏️ إدخال / تعديل تاركت الموظفين (ينحفظ لحد يوم 1 من الشهر الجاي)"
        ):
          st.caption(
              f"تاركت شهر {emp_month_key}: تدخله مرة وحدة بالشهر وينحفظ،"
              " وأول يوم من الشهر الجاي يتصفر تلقائياً. الرقم هو عدد المكاتب"
              " المطلوبة."
          )
          editor_src = emp_summary_df[
              emp_summary_df["اسم الموظف"] != "بدون موظف"
          ][["اسم الموظف", "تاركت حركه 100 الف", "تاركت حركه 3 مليون"]]
          editor_src = editor_src.reset_index(drop=True).rename(
              columns={"تاركت حركه 100 الف": "تاركت الأربع حركات"}
          )
          if editor_src.empty:
            st.info("لا يوجد موظفين لإدخال تاركت لهم.")
          else:
            with st.form("emp_targets_form"):
              edited_targets = st.data_editor(
                  editor_src,
                  hide_index=True,
                  use_container_width=True,
                  disabled=["اسم الموظف"],
                  num_rows="fixed",
                  column_config={
                      "تاركت الأربع حركات": st.column_config.NumberColumn(
                          min_value=0, step=1, format="%d"
                      ),
                      "تاركت حركه 3 مليون": st.column_config.NumberColumn(
                          min_value=0, step=1, format="%d"
                      ),
                  },
                  key="emp_targets_editor",
              )
              submit_targets = st.form_submit_button("💾 حفظ التاركت")
            if submit_targets:

              def _num(v):
                return 0.0 if pd.isna(v) else float(v)

              rows_to_save = [
                  (
                      str(r["اسم الموظف"]),
                      _num(r["تاركت الأربع حركات"]),
                      _num(r["تاركت حركه 3 مليون"]),
                  )
                  for _, r in edited_targets.iterrows()
              ]
              if save_employee_targets(emp_month_key, rows_to_save):
                st.success("تم حفظ التاركت بنجاح!")
                st.rerun()
      else:
        st.info(
            "لم يتم العثور على عمود اسم الموظف، تأكد إنه موجود بالإكسل"
            " الاختياري."
        )

      st.subheader("💰 تاركت الإيداعات")
      if not dep_summary_df.empty:
        st.dataframe(
            style_with_commas(dep_summary_df), use_container_width=True
        )
      else:
        st.info(
            "لم يتم العثور على MA0012 (علاء سيل) أو MA0026 (الغد الموعود)"
            " بالتقرير المرفوع."
        )

      # --- تجهيز اسم ملف التحميل: اسم الملف الأصلي + تاريخ أمس (يوم-شهر) ---
      original_name_no_ext = os.path.splitext(kpi_uploaded_file.name)[0]
      if report_last_date is not None:
        date_suffix = f"{report_last_date.day}-{report_last_date.month}"
      else:
        yesterday_date = pd.Timestamp.now() - pd.Timedelta(days=1)
        date_suffix = f"{yesterday_date.day}-{yesterday_date.month}"
      out_kpi_name = f"{original_name_no_ext} {date_suffix}.xlsx"

      buffer_kpi = BytesIO()

      df_to_save_kpi = final_kpi_table.copy()
      if isinstance(df_to_save_kpi.columns, pd.MultiIndex):
        df_to_save_kpi.columns = [
            "_".join([str(c) for c in col if col != ""])
            for col in df_to_save_kpi.columns
        ]

      # عمود حالة المكتب بالإكسل (للتصفية) بمكان العمود J: القيمة الأصلية للحالة
      xl_status_col_idx = None
      xl_active_vals = []
      if "Short Code" in df_to_save_kpi.columns:
        xl_raw_map = {}
        for _f in (kpi_uploaded_file, rep_uploaded_file):
          if _f is not None:
            for _k, _v in find_raw_status_map(_f.getvalue()).items():
              xl_raw_map.setdefault(_k, _v)
        xl_bool_map, _xl_cols = build_status_map(
            (kpi_uploaded_file, rep_uploaded_file)
        )
        if xl_raw_map or xl_bool_map:
          _codes = df_to_save_kpi["Short Code"].apply(normalize_short_code)
          _status_txt = _codes.map(xl_raw_map)
          _is_act = _codes.map(xl_bool_map)
          _status_txt = _status_txt.where(
              _status_txt.notna(),
              _is_act.map({True: "Active", False: "غير نشط"}),
          ).fillna("بدون حالة")
          _act_flag = _codes.map(xl_bool_map).fillna(False).astype(bool)
          xl_active_vals = sorted(set(_status_txt[_act_flag].tolist()))
          _ins_pos = min(9, len(df_to_save_kpi.columns))
          df_to_save_kpi.insert(_ins_pos, "حالة المكتب", _status_txt.values)
          xl_status_col_idx = _ins_pos + 1

      with pd.ExcelWriter(buffer_kpi, engine="openpyxl") as writer:
        df_to_save_kpi.to_excel(writer, index=False, sheet_name="KPI_Report")
        if emp_summary_df is not None:
          # بالشيت الثاني بالإكسل بس: حركه 100 الف تنكتب تاركت الأربع حركات
          emp_summary_df.rename(
              columns={
                  "تاركت حركه 100 الف": "تاركت الأربع حركات",
                  "المحقق حركه 100 الف": "المحقق من الأربع حركات",
                  "نسبة حركه 100 الف (%)": "نسبة الأربع حركات (%)",
              }
          ).to_excel(writer, index=False, sheet_name="Employees_Target")
        # جدول إيداعات علاء سيل بنفس الشيت، تحت جدول الموظفين بسطر فاضي
        dep_start_row = (
            len(emp_summary_df) + 2 if emp_summary_df is not None else 0
        )
        if not dep_summary_df.empty:
          dep_summary_df.to_excel(
              writer,
              index=False,
              sheet_name="Employees_Target",
              startrow=dep_start_row,
          )

      # تطبيق تنسيق KPL على تقرير الـ KPI النهائي
      buffer_kpi.seek(0)
      wb_k = openpyxl.load_workbook(buffer_kpi)
      apply_kpl_styling_to_sheet(wb_k["KPI_Report"])
      # علامات الفرز والتصفية بالترويسة؛ ومفعّل عليها Active فقط (تكدر تفتح التصفية)
      ws_kpi_main = wb_k["KPI_Report"]
      ws_kpi_main.auto_filter.ref = ws_kpi_main.dimensions
      if xl_status_col_idx is not None and xl_active_vals:
        ws_kpi_main.auto_filter.add_filter_column(
            xl_status_col_idx - 1, xl_active_vals
        )
        for r_idx in range(2, ws_kpi_main.max_row + 1):
          if (
              ws_kpi_main.cell(row=r_idx, column=xl_status_col_idx).value
              not in xl_active_vals
          ):
            ws_kpi_main.row_dimensions[r_idx].hidden = True
      if "Employees_Target" in wb_k.sheetnames:
        ws_emp = wb_k["Employees_Target"]
        apply_kpl_styling_to_sheet(ws_emp)
        emp_rows_count = (
            len(emp_summary_df) if emp_summary_df is not None else 0
        )
        # أعمدة النسب (5 و 8) تبقى بخانة عشرية وحدة (جدول الموظفين فقط)
        for r_idx in range(2, emp_rows_count + 2):
          for c_idx in (5, 8):
            ws_emp.cell(row=r_idx, column=c_idx).number_format = "0.0"

        # جدول إيداعات علاء سيل: ترويسة بنفس تنسيق الترويسة ونسبته بخانة عشرية
        dep_header_row = emp_rows_count + 3 if emp_summary_df is not None else 1
        if emp_summary_df is not None and not dep_summary_df.empty:
          for c_idx in range(1, len(dep_summary_df.columns) + 1):
            ws_emp.cell(row=dep_header_row, column=c_idx)._style = copy(
                ws_emp.cell(row=1, column=c_idx)._style
            )
        for r_idx in range(
            dep_header_row + 1, dep_header_row + 1 + len(dep_summary_df)
        ):
          ws_emp.cell(row=r_idx, column=8).number_format = "0.0"
      buffer_kpi = BytesIO()
      wb_k.save(buffer_kpi)
      buffer_kpi.seek(0)

      st.download_button(
          label="📥 تحميل تقرير KPI نهائي مدمج وشامل (Excel)",
          data=buffer_kpi,
          file_name=out_kpi_name,
          mime=(
              "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
          ),
          key="download_kpi_excel_full_merged",
      )

    except Exception as err:
      st.error(f"⚠️ خطأ أثناء معالجة ملف الـ KPI: {err}")
  else:
    st.info("📌 يرجى رفع ملف الإكسل الرئيسي للـ KPI على الأقل لعرض النتائج.")


# ====================================================
# التبويب الخامس: عشوائيات
# ====================================================
with tab_rand:
  st.markdown("### 🎲 عشوائيات")

  kpi_full = st.session_state.get("kpi_full_table")
  emp_sum = st.session_state.get("kpi_emp_summary")
  emp_col_saved = st.session_state.get("kpi_emp_col")
  work_saved = st.session_state.get("kpi_work_df")

  data_ready = (
      kpi_uploaded_file is not None
      and kpi_full is not None
      and emp_col_saved is not None
      and emp_col_saved in kpi_full.columns
  )

  # ربط كل شورت كود بموظفه (من عمود اسم الموظف بالإكسل الاختياري)
  code_to_emp = {}
  if data_ready:
    for c_v, e_v in zip(kpi_full["Short Code"], kpi_full[emp_col_saved]):
      e_s = "" if pd.isna(e_v) else str(e_v).strip()
      if is_valid_employee_name(e_s):
        code_to_emp[str(c_v)] = e_s

  emp_names_all = sorted(set(code_to_emp.values()))
  chosen_emp = st.selectbox(
      "🔎 فلتر الموظف", ["الكل"] + emp_names_all, key="rand_emp_filter"
  )
  if not data_ready:
    st.info(
        "📌 ارفع ملف الـ KPI وملف الإكسل الاختياري (فيه اسم الموظف) بتبويب"
        " **📈 KPI** أولاً حتى تظهر الأقسام الأولى هنا."
    )

  with st.expander("🗂️ لقطات رصيد المحفظة المحفوظة"):
    snaps_summary = list_wallet_snapshot_dates()
    if snaps_summary.empty:
      st.info(
          "لا توجد لقطات محفوظة بعد. تنحفظ تلقائياً كل ما ترفع تقرير الكيبي"
          " بتبويب KPI."
      )
    else:
      st.dataframe(
          style_with_commas(snaps_summary), use_container_width=True
      )
      del_snap_date = st.selectbox(
          "اختر تاريخ لحذف لقطته (إذا انحفظ بتاريخ غلط)",
          snaps_summary["التاريخ"].tolist(),
          key="snap_del_date",
      )
      if st.button("🗑️ حذف لقطة هذا التاريخ", key="snap_del_btn"):
        if delete_wallet_snapshot(del_snap_date):
          st.session_state.pop("snap_last_msg", None)
          st.success("تم حذف اللقطة.")
          st.rerun()

  # حالة المكتب (Active / Frozen) من الملفات المرفوعة، تُستعمل بالقائمتين
  status_map = {}
  status_cols_used = []
  if data_ready:
    for up_file in (kpi_uploaded_file, rep_uploaded_file):
      if up_file is not None:
        s_map, s_cols = find_active_status_map(up_file.getvalue())
        status_cols_used += s_cols
        for c_k, a_v in s_map.items():
          status_map[c_k] = status_map.get(c_k, True) and a_v

  # ------------------------------------------------
  # 1) عشوائيات: 10 مكاتب تحتاج تعويض لكل موظف
  # ------------------------------------------------
  st.markdown("---")
  st.subheader("🎲 10 مكاتب تحتاج أقل مبلغ تعويض لكل موظف (نشطة فقط)")
  rand_all_df = pd.DataFrame()
  if data_ready:
    has_cum = (
        "الرصيد التراكمي" in kpi_full.columns
        and "وضع المحفظة" in kpi_full.columns
    )
    if not has_cum:
      st.info(
          "ارفع ملف الرصيد التراكمي بتبويب **📈 KPI** حتى تنحسب المكاتب اللي"
          " تحتاج تعويض."
      )
    else:
      pool = kpi_full[kpi_full["وضع المحفظة"] == "لازم تعوض"].copy()
      pool["_emp"] = pool["Short Code"].map(code_to_emp)
      pool = pool[pool["_emp"].notna()]

      # النشطة فقط (مو مجمدة)
      if status_map:
        pool_active = (
            pool["Short Code"].map(status_map).fillna(False).astype(bool)
        )
        pool_excluded = int((~pool_active).sum())
        pool = pool[pool_active]
        st.caption(
            "حالة المكتب مأخوذة من: " + "، ".join(status_cols_used)
            + f" | تم استبعاد {pool_excluded} مكتب (مجمد أو حالته غير معروفة)."
        )
      else:
        st.warning(
            "ما لكيت عمود حالة المكتب (Active / Frozen) بالملفات المرفوعة،"
            " فالقائمة بدون فلتر نشط. قلّي اسم العمود وبأي ملف أو ورقة موجود."
        )
      # المبلغ المطلوب تعويضه (نفس عمود التقرير)، والأقل مبلغاً هو الأول
      pool["_amount"] = pool["المبلغ المطلوب تعويضه"].astype(float)

      # الموظف اللي خلّص تاركت 3 مليون ما ينحط
      finished_emps = set()
      if emp_sum is not None and not emp_sum.empty:
        done_mask = (emp_sum["تاركت حركه 3 مليون"] > 0) & (
            emp_sum["نسبة حركه 3 مليون (%)"] >= 100.0
        )
        finished_emps = set(emp_sum.loc[done_mask, "اسم الموظف"])

      emp_list = emp_names_all if chosen_emp == "الكل" else [chosen_emp]
      blocks = []
      skipped_emps = []
      for emp_name in emp_list:
        if emp_name in finished_emps:
          skipped_emps.append(emp_name)
          continue
        grp = pool[pool["_emp"] == emp_name]
        if grp.empty:
          continue
        # أقل 10 مكاتب مبلغاً مطلوباً للتعويض (الأقرب لـ 3 مليون)
        picked = grp.sort_values("_amount", ascending=True).head(10)
        show_df = pd.DataFrame({
            "الشورت كود": picked["Short Code"].values,
            "اسم المكتب": picked["Organiztione Arabic name"].values,
            "العنوان": picked["address"].values,
            "الهاتف": picked["msisdn"].values,
            "الرصيد التراكمي": picked["الرصيد التراكمي"].values,
            "المبلغ المطلوب تعويضه": picked["_amount"].values,
        })
        st.markdown(f"#### 👤 {emp_name}")
        st.dataframe(style_with_commas(show_df), use_container_width=True)
        export_df = show_df.copy()
        export_df.insert(0, "اسم الموظف", emp_name)
        blocks.append(export_df)

      if skipped_emps:
        st.caption(
            "تم استبعاد الموظفين اللي خلّصوا تاركت 3 مليون: "
            + "، ".join(skipped_emps)
        )
      if blocks:
        rand_all_df = pd.concat(blocks, ignore_index=True)
      else:
        st.info("لا توجد مكاتب تحتاج تعويض ضمن الفلتر الحالي.")

  # ------------------------------------------------
  # 2) رسم بياني مرتب: الموظفين حسب نسبة التحقيق الكلية
  # ------------------------------------------------
  st.markdown("---")
  st.subheader("📊 ترتيب الموظفين حسب نسبة التحقيق الكلية")
  chart_emp_df = pd.DataFrame()
  if data_ready and emp_sum is not None and not emp_sum.empty:
    ce = emp_sum.copy()
    ce["tot_t"] = ce["تاركت حركه 100 الف"] + ce["تاركت حركه 3 مليون"]
    ce["tot_d"] = ce["المحقق حركه 100 الف"] + ce["المحقق حركه 3 مليون"]
    ce = ce[ce["tot_t"] > 0].copy()
    if ce.empty:
      st.info(
          "أدخل تاركت الموظفين بتبويب **📈 KPI** (قسم إدخال التاركت) حتى يظهر"
          " الرسم."
      )
    else:
      ce["overall"] = (ce["tot_d"] / ce["tot_t"] * 100.0).round(1)
      ce = ce.sort_values("overall", ascending=False)
      ce["label"] = (
          ce["اسم الموظف"].astype(str)
          + " (تاركت "
          + ce["تاركت حركه 100 الف"].astype(int).astype(str)
          + " / "
          + ce["تاركت حركه 3 مليون"].astype(int).astype(str)
          + ")"
      )
      try:
        import altair as alt

        chart_src = ce[["label", "overall"]].copy()
        chart_src.columns = ["emp", "pct"]
        max_pct = max(100.0, float(chart_src["pct"].max()))
        bars = (
            alt.Chart(chart_src)
            .mark_bar()
            .encode(
                x=alt.X(
                    "pct:Q",
                    title="نسبة التحقيق الكلية (%)",
                    scale=alt.Scale(domain=[0, max_pct]),
                ),
                y=alt.Y("emp:N", sort="-x", title=None),
                tooltip=[
                    alt.Tooltip("emp:N", title="الموظف"),
                    alt.Tooltip("pct:Q", title="النسبة %", format=".1f"),
                ],
            )
            .properties(height=max(200, 32 * len(chart_src)))
        )
        bar_labels = bars.mark_text(align="left", dx=3).encode(
            text=alt.Text("pct:Q", format=".1f")
        )
        st.altair_chart(bars + bar_labels, use_container_width=True)
      except Exception:
        st.bar_chart(ce.set_index("label")["overall"])

      chart_emp_df = pd.DataFrame({
          "الموظف": ce["label"].values,
          "تاركت حركه 100 الف": ce["تاركت حركه 100 الف"].values,
          "تاركت حركه 3 مليون": ce["تاركت حركه 3 مليون"].values,
          "المحقق الكلي": ce["tot_d"].values,
          "التاركت الكلي": ce["tot_t"].values,
          "النسبة الكلية (%)": ce["overall"].values,
      })
      st.dataframe(
          style_with_commas(chart_emp_df), use_container_width=True
      )
      st.caption(
          "النسبة الكلية = (المحقق حركه 100 الف + المحقق حركه 3 مليون) ÷"
          " (تاركت حركه 100 الف + تاركت حركه 3 مليون). الموظف بدون تاركت مدخل"
          " ما يظهر بالرسم."
      )

  # ------------------------------------------------
  # 3) فرز 1-15 و 16-31 لكل موظف (الإيداع و B2B)
  # ------------------------------------------------
  st.markdown("---")
  st.subheader("📅 فرز الإيداع و B2B لكل موظف: من 1 إلى 15 ومن 16 إلى 31")
  halves_df = pd.DataFrame()
  if data_ready and work_saved is not None and not work_saved.empty:
    hw = work_saved.copy()
    hw["_emp"] = hw["G_upper_key"].map(code_to_emp)
    hw = hw[hw["_emp"].notna()]
    hday = hw["R_date"].dt.day
    dep_m = hw["B_clean"].str.lower() == "e-money deposit"
    b2b_m = (
        hw["C_clean"].str.lower()
        == "organization intra account transfer-top to child"
    )
    hw["dep_1"] = hw["T_num"].where(dep_m & (hday <= 15), 0.0)
    hw["dep_2"] = hw["T_num"].where(dep_m & (hday >= 16), 0.0)
    hw["b2b_1"] = hw["T_num"].where(b2b_m & (hday <= 15), 0.0)
    hw["b2b_2"] = hw["T_num"].where(b2b_m & (hday >= 16), 0.0)
    halves_df = (
        hw.groupby("_emp")[["dep_1", "dep_2", "b2b_1", "b2b_2"]]
        .sum()
        .reset_index()
    )
    halves_df.columns = [
        "اسم الموظف",
        "إيداع من 1 إلى 15",
        "إيداع من 16 إلى 31",
        "B2B من 1 إلى 15",
        "B2B من 16 إلى 31",
    ]
    if chosen_emp != "الكل":
      halves_df = halves_df[halves_df["اسم الموظف"] == chosen_emp]
    halves_df = halves_df.reset_index(drop=True)
    st.dataframe(style_with_commas(halves_df), use_container_width=True)
    st.caption(
        "الفرز حسب تاريخ عمود R. الرصيد التراكمي ما ينفرز حسب التاريخ لأنه"
        " رصيد يومي مجمّع مو حركات بتواريخ."
    )
  elif data_ready:
    st.info("لا توجد حركات لعرض الفرز.")

  # ------------------------------------------------
  # 4) سجل المقارنة: شهر سابق مقابل شهر حالي
  # ------------------------------------------------
  st.markdown("---")
  st.subheader("📈 سجل المقارنة: شهر سابق مقابل شهر حالي")
  st.write(
      "ارفع تقرير الشهر السابق وتقرير الشهر الحالي (تكدر ترفع تقرير الكيبي"
      " اللي نزّلته من البرنامج، أو التقرير الإجباري الأصلي، أي واحد عادي)،"
      " ويبين منو صعد ومنو نزل ومنو ثابت، مع السبب."
  )
  col_cp, col_cc = st.columns(2)
  with col_cp:
    cmp_prev_file = st.file_uploader(
        "تقرير الشهر السابق (تقرير الكيبي الجاهز أو الإجباري)",
        type=["xlsx", "xls"],
        key="cmp_prev_file_v1",
    )
  with col_cc:
    cmp_cur_file = st.file_uploader(
        "تقرير الشهر الحالي (تقرير الكيبي الجاهز أو الإجباري)",
        type=["xlsx", "xls"],
        key="cmp_cur_file_v1",
    )

  cmp_df = pd.DataFrame()
  if cmp_prev_file is not None and cmp_cur_file is not None:
    try:
      prev_m = compute_b2b_cached(cmp_prev_file.getvalue())
      cur_m = compute_b2b_cached(cmp_cur_file.getvalue())
      cmp_full = compare_two_months(prev_m, cur_m, code_to_emp)

      n_up = int((cmp_full["وضع المكتب"] == "صعد").sum())
      n_down = int((cmp_full["وضع المكتب"] == "نزل").sum())
      n_same = int((cmp_full["وضع المكتب"] == "ثابت").sum())
      st.write(f"⬆️ صعد: **{n_up}**  |  ⬇️ نزل: **{n_down}**  |  ➖ ثابت: **{n_same}**")

      col_f1, col_f2 = st.columns(2)
      with col_f1:
        move_filter = st.multiselect(
            "فلتر وضع المكتب",
            ["صعد", "نزل", "ثابت"],
            default=["صعد", "نزل", "ثابت"],
            key="cmp_move_filter",
        )
      with col_f2:
        name_search = st.text_input(
            "🔍 بحث باسم المكتب", key="cmp_name_search"
        )

      cmp_df = cmp_full[cmp_full["وضع المكتب"].isin(move_filter)]
      if chosen_emp != "الكل":
        cmp_df = cmp_df[cmp_df["المندوب"] == chosen_emp]
      if name_search.strip():
        cmp_df = cmp_df[
            cmp_df["اسم المكتب"].str.contains(
                name_search.strip(), case=False, na=False, regex=False
            )
        ]
      cmp_df = cmp_df.reset_index(drop=True)
      st.dataframe(cmp_df[CMP_SHOW_COLS], use_container_width=True)
    except Exception as e_cmp:
      st.error(f"⚠️ خطأ أثناء مقارنة الشهرين: {e_cmp}")
  else:
    st.info("💡 ارفع تقرير الشهر السابق وتقرير الشهر الحالي لعرض المقارنة.")

  # ------------------------------------------------
  # 5) تحميل كل العشوائيات كإكسل
  # ------------------------------------------------
  st.markdown("---")
  export_frames = []
  if not rand_all_df.empty:
    export_frames.append(("العشوائيات", rand_all_df))
  if not chart_emp_df.empty:
    export_frames.append(("ترتيب الموظفين", chart_emp_df))
  if not halves_df.empty:
    export_frames.append(("فرز 1-15 و 16-31", halves_df))
  if not cmp_df.empty:
    export_frames.append((
        "سجل المقارنة",
        cmp_df[CMP_SHOW_COLS],
    ))

  if export_frames:
    buffer_rand = BytesIO()
    with pd.ExcelWriter(buffer_rand, engine="openpyxl") as writer:
      for sheet_title, sheet_df in export_frames:
        sheet_df.to_excel(writer, index=False, sheet_name=sheet_title)

    buffer_rand.seek(0)
    wb_r = openpyxl.load_workbook(buffer_rand)
    for ws_x in wb_r.worksheets:
      apply_kpl_styling_to_sheet(ws_x)
      # أعمدة النسب (%) بخانة عشرية وحدة
      for c_idx in range(1, ws_x.max_column + 1):
        if "%" in str(ws_x.cell(row=1, column=c_idx).value or ""):
          for r_idx in range(2, ws_x.max_row + 1):
            ws_x.cell(row=r_idx, column=c_idx).number_format = "0.0"

    # رسم بياني أعمدة مرتب بشيت ترتيب الموظفين
    if "ترتيب الموظفين" in wb_r.sheetnames:
      from openpyxl.chart import BarChart, Reference

      ws_c = wb_r["ترتيب الموظفين"]
      n_rows = ws_c.max_row - 1
      pct_col_idx = None
      for c_idx in range(1, ws_c.max_column + 1):
        if "النسبة الكلية" in str(ws_c.cell(row=1, column=c_idx).value or ""):
          pct_col_idx = c_idx
      if pct_col_idx is not None and n_rows > 0:
        bar_chart = BarChart()
        bar_chart.type = "bar"
        bar_chart.title = "نسبة التحقيق الكلية لكل موظف (%)"
        bar_chart.legend = None
        bar_chart.add_data(
            Reference(
                ws_c, min_col=pct_col_idx, min_row=1, max_row=n_rows + 1
            ),
            titles_from_data=True,
        )
        bar_chart.set_categories(
            Reference(ws_c, min_col=1, min_row=2, max_row=n_rows + 1)
        )
        bar_chart.x_axis.scaling.orientation = "maxMin"
        bar_chart.x_axis.delete = False
        bar_chart.y_axis.delete = False
        bar_chart.height = max(8, 1.2 * n_rows + 4)
        bar_chart.width = 20
        ws_c.add_chart(bar_chart, f"{get_column_letter(ws_c.max_column + 2)}2")

    buffer_rand = BytesIO()
    wb_r.save(buffer_rand)
    buffer_rand.seek(0)

    st.download_button(
        label="📥 تحميل كل العشوائيات (Excel)",
        data=buffer_rand,
        file_name="Random_Offices_Report.xlsx",
        mime=(
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        ),
        key="download_rand_excel_all",
    )
  else:
    st.info("لا توجد بيانات للتحميل حالياً.")


# ====================================================
# التبويب السادس: MANAGER (لوحة مدير المبيعات)
# ====================================================
with tab_manager:
  st.markdown("### 🧭 MANAGER - لوحة مدير المبيعات")

  mg_full = st.session_state.get("kpi_full_table")
  mg_emp_sum = st.session_state.get("kpi_emp_summary")
  mg_emp_col = st.session_state.get("kpi_emp_col")
  mg_dep = st.session_state.get("kpi_dep_summary")

  mg_ready = (
      kpi_uploaded_file is not None
      and mg_full is not None
      and mg_emp_col is not None
      and mg_emp_col in mg_full.columns
  )

  # ربط كل شورت كود بموظفه واسمه وهاتفه
  mg_code_to_emp = {}
  mg_code_to_name = {}
  mg_code_to_phone = {}
  if mg_ready:
    for c_v, n_v, p_v, e_v in zip(
        mg_full["Short Code"],
        mg_full["Organiztione Arabic name"],
        mg_full["msisdn"],
        mg_full[mg_emp_col],
    ):
      e_s = "" if pd.isna(e_v) else str(e_v).strip()
      if is_valid_employee_name(e_s):
        mg_code_to_emp[str(c_v)] = e_s
      mg_code_to_name[str(c_v)] = "" if pd.isna(n_v) else str(n_v)
      mg_code_to_phone[str(c_v)] = "" if pd.isna(p_v) else str(p_v)

  mg_emp_names = sorted(set(mg_code_to_emp.values()))
  mg_status_map, mg_status_cols = (
      build_status_map((kpi_uploaded_file, rep_uploaded_file))
      if mg_ready
      else ({}, [])
  )
  mg_today = get_now_baghdad().date()
  mg_has_cum = mg_ready and (
      "الرصيد التراكمي" in mg_full.columns
      and "وضع المحفظة" in mg_full.columns
  )

  if not mg_ready:
    st.info(
        "📌 ارفع ملف الـ KPI وملف الإكسل الاختياري (فيه اسم الموظف) بتبويب"
        " **📈 KPI** أولاً حتى تظهر لوحة المدير. أقسام سجل المتابعة والأرشيف"
        " تظهر بدون ما ترفع."
    )

  mg_filter_emp = st.selectbox(
      "🔎 فلتر الموظف (للوحة، والقوائم، وسجل المتابعة)",
      ["الكل"] + mg_emp_names,
      key="mg_emp_filter",
  )

  # المكاتب اللي لها موظف (حسب الفلتر)، مع حالة النشاط
  mg_scope = pd.DataFrame()
  if mg_ready:
    mg_scope = mg_full[mg_full["Short Code"].astype(str).isin(mg_code_to_emp)]
    mg_scope = mg_scope.copy()
    mg_scope["_emp"] = mg_scope["Short Code"].astype(str).map(mg_code_to_emp)
    if mg_status_map:
      mg_scope["_active"] = (
          mg_scope["Short Code"]
          .astype(str)
          .map(mg_status_map)
          .fillna(False)
          .astype(bool)
      )
    else:
      mg_scope["_active"] = True
    if mg_filter_emp != "الكل":
      mg_scope = mg_scope[mg_scope["_emp"] == mg_filter_emp]

  # المكاتب الضعيفة: نشطة + لازم تعوض، مع المبلغ للوصول لـ 3 مليون
  mg_weak = pd.DataFrame()
  if mg_has_cum and not mg_scope.empty:
    mg_weak = mg_scope[
        (mg_scope["وضع المحفظة"] == "لازم تعوض") & (mg_scope["_active"])
    ].copy()
    mg_weak["_amount"] = (
        3000000.0 - mg_weak["الرصيد التراكمي"].astype(float)
    ).clip(lower=0.0)

  # ------------------------------------------------
  # 1) الملخص
  # ------------------------------------------------
  st.markdown("---")
  st.subheader("📌 الملخص")
  if mg_ready and not mg_scope.empty:
    n_all = len(mg_scope)
    n_active = int(mg_scope["_active"].sum()) if mg_status_map else n_all
    n_100 = int((mg_scope["حركه 100 الف"] == "Done").sum())
    n_3m = int((mg_scope["حركه 3 مليون"] == "Done").sum())
    n_ideal = (
        int((mg_scope["وضع المحفظة"] == "مثالي").sum()) if mg_has_cum else 0
    )

    m1, m2, m3, m4, m5 = st.columns(5)
    m1.metric(
        "المكاتب النشطة" if mg_status_map else "عدد المكاتب",
        f"{n_active:,}",
        help=f"من أصل {n_all:,} مكتب" if mg_status_map else None,
    )
    m2.metric("حققت حركه 100 الف", f"{n_100:,}")
    m3.metric("حققت حركه 3 مليون", f"{n_3m:,}")
    if mg_has_cum:
      m4.metric("وضعها مثالي", f"{n_ideal:,}")
      m5.metric("تحتاج تعويض (نشطة)", f"{len(mg_weak):,}")
    else:
      m4.metric("وضعها مثالي", "-")
      m5.metric("تحتاج تعويض (نشطة)", "-")
      st.caption(
          "ارفع ملف الرصيد التراكمي بتبويب KPI حتى تظهر مؤشرات المثالي"
          " والتعويض."
      )

    if mg_emp_sum is not None and not mg_emp_sum.empty:
      mg_emp_view = mg_emp_sum.copy()
      if mg_filter_emp != "الكل":
        mg_emp_view = mg_emp_view[mg_emp_view["اسم الموظف"] == mg_filter_emp]
      tot_t = float(
          mg_emp_view["تاركت حركه 100 الف"].sum()
          + mg_emp_view["تاركت حركه 3 مليون"].sum()
      )
      tot_d = float(
          mg_emp_view["المحقق حركه 100 الف"].sum()
          + mg_emp_view["المحقق حركه 3 مليون"].sum()
      )
      if tot_t > 0:
        st.metric(
            "نسبة التحقيق الكلية (الأربع حركات + 3 مليون)",
            f"{tot_d / tot_t * 100.0:,.1f}%",
            help=f"المحقق {tot_d:,.0f} من تاركت {tot_t:,.0f}",
        )
      st.dataframe(
          style_with_commas(mg_emp_view.rename(columns=FOUR_MOVES_RENAME)),
          use_container_width=True,
      )

    if mg_dep is not None and not mg_dep.empty:
      st.markdown("**💰 إيداعات الشركات مقابل التاركت**")
      dep_cols = st.columns(len(mg_dep))
      for col_x, (_, d_row) in zip(dep_cols, mg_dep.iterrows()):
        col_x.metric(
            str(d_row["اسم الشركة"]),
            f"{float(d_row['الإيداع الحالي']):,.0f}",
            delta=f"{float(d_row['نسبة الإنجاز (%)']):.1f}% - {d_row['الحالة']}",
            delta_color="off",
        )
  elif mg_ready:
    st.info("لا توجد مكاتب مربوطة بموظف ضمن الفلتر الحالي.")

  # ------------------------------------------------
  # 2) توقع نهاية الشهر
  # ------------------------------------------------
  st.markdown("---")
  st.subheader("🔮 توقع نهاية الشهر لكل موظف")
  mg_day = int(cum_day_num)
  mg_days_total = 30
  if mg_ready and mg_emp_sum is not None and not mg_emp_sum.empty:
    fc_rows = []
    for _, r in mg_emp_sum.iterrows():
      if mg_filter_emp != "الكل" and r["اسم الموظف"] != mg_filter_emp:
        continue
      for label, t_col, d_col in (
          ("الأربع حركات", "تاركت حركه 100 الف", "المحقق حركه 100 الف"),
          ("حركه 3 مليون", "تاركت حركه 3 مليون", "المحقق حركه 3 مليون"),
      ):
        t_val = float(r[t_col])
        d_val = float(r[d_col])
        if t_val <= 0:
          continue
        projected = d_val / max(mg_day, 1) * mg_days_total
        remain_days = max(mg_days_total - mg_day, 0)
        need_total = max(0.0, t_val - d_val)
        per_day = need_total / remain_days if remain_days > 0 else need_total
        if d_val >= t_val:
          fc_status = "حقق التاركت"
        elif projected >= t_val:
          fc_status = "على المسار"
        else:
          fc_status = "متأخر"
        fc_rows.append({
            "الموظف": r["اسم الموظف"],
            "الحركة": label,
            "التاركت": t_val,
            "المحقق": d_val,
            "النسبة (%)": round(d_val / t_val * 100.0, 1),
            "المتوقع نهاية الشهر": round(projected, 1),
            "المتبقي": need_total,
            "المطلوب باليوم": round(per_day, 2),
            "الحالة": fc_status,
        })
    if fc_rows:
      fc_df = pd.DataFrame(fc_rows)
      fc_df["_o"] = fc_df["الحالة"].map(
          {"متأخر": 0, "على المسار": 1, "حقق التاركت": 2}
      )
      fc_df = fc_df.sort_values(["_o", "الموظف"]).drop(columns=["_o"])
      st.dataframe(
          fc_df.reset_index(drop=True)
          .style.format({
              "التاركت": "{:,.0f}",
              "المحقق": "{:,.0f}",
              "النسبة (%)": "{:,.1f}",
              "المتوقع نهاية الشهر": "{:,.1f}",
              "المتبقي": "{:,.0f}",
              "المطلوب باليوم": "{:,.2f}",
          }),
          use_container_width=True,
      )
      st.caption(
          f"الحساب على اليوم {mg_day} من {mg_days_total} (من خانة اليوم الحالي"
          " بتبويب KPI): المتوقع = المحقق ÷ اليوم × 30. حركه 3 مليون تشمل"
          " المثالي و Done. الموظف بدون تاركت مدخل ما يظهر."
      )
    else:
      st.info("أدخل تاركت الموظفين بتبويب **📈 KPI** حتى يظهر التوقع.")
  else:
    st.info("ارفع ملفات تبويب **📈 KPI** حتى يظهر التوقع.")

  # ------------------------------------------------
  # 3) المكاتب الساكنة والنازلة (من لقطات الرصيد اليومية)
  # ------------------------------------------------
  st.markdown("---")
  st.subheader("⚠️ مكاتب انتبه عليها: ساكنة أو رصيدها نازل")
  mg_k = int(
      st.number_input(
          "عدد اللقطات (الأيام) المتتالية للفحص",
          min_value=2,
          max_value=10,
          value=3,
          step=1,
          key="mg_k_days",
      )
  )
  mg_quiet_df = pd.DataFrame()
  mg_down_df = pd.DataFrame()
  if mg_ready:
    snaps_recent = load_wallet_snapshots(
        mg_today - pd.Timedelta(days=45), mg_today
    )
    if snaps_recent.empty:
      st.info(
          "لا توجد لقطات رصيد محفوظة بعد. تنحفظ تلقائياً كل ما ترفع تقرير"
          " الكيبي، وبعد ما تتراكم عدة أيام تظهر هذي القائمة."
      )
    else:
      snaps_recent["snap_date"] = pd.to_datetime(snaps_recent["snap_date"])
      snaps_recent = snaps_recent.sort_values(["short_code", "snap_date"])
      newest_ok = pd.Timestamp(mg_today) - pd.Timedelta(days=3)
      quiet_rows = []
      down_rows = []
      for code_x, g_x in snaps_recent.groupby("short_code"):
        code_x = str(code_x)
        emp_x = mg_code_to_emp.get(code_x)
        if emp_x is None:
          continue
        if mg_filter_emp != "الكل" and emp_x != mg_filter_emp:
          continue
        if mg_status_map and not mg_status_map.get(code_x, False):
          continue
        tail_x = g_x.tail(mg_k)
        if len(tail_x) < mg_k or tail_x["snap_date"].iloc[-1] < newest_ok:
          continue
        vals_x = tail_x["balance"].tolist()
        base_row = {
            "الموظف": emp_x,
            "الشورت كود": code_x,
            "اسم المكتب": mg_code_to_name.get(code_x, ""),
            "الهاتف": mg_code_to_phone.get(code_x, ""),
        }
        if max(vals_x) - min(vals_x) == 0:
          quiet_rows.append({**base_row, "الرصيد": vals_x[-1]})
        elif all(b < a for a, b in zip(vals_x, vals_x[1:])):
          down_rows.append({
              **base_row,
              f"الرصيد قبل {mg_k - 1} يوم": vals_x[0],
              "الرصيد الحالي": vals_x[-1],
              "النزول": vals_x[0] - vals_x[-1],
          })
      mg_quiet_df = pd.DataFrame(quiet_rows)
      mg_down_df = pd.DataFrame(down_rows)

      q_col, d_col_ui = st.columns(2)
      with q_col:
        st.markdown(f"**😴 ساكنة: رصيدها ما تغيّر آخر {mg_k} لقطات**")
        if mg_quiet_df.empty:
          st.info("ما انلقت مكاتب ساكنة.")
        else:
          st.caption(f"العدد: {len(mg_quiet_df):,}")
          st.dataframe(
              style_with_commas(mg_quiet_df), use_container_width=True
          )
      with d_col_ui:
        st.markdown(f"**📉 نازلة: رصيدها نازل {mg_k} لقطات متتالية**")
        if mg_down_df.empty:
          st.info("ما انلقت مكاتب نازلة.")
        else:
          st.caption(f"العدد: {len(mg_down_df):,}")
          st.dataframe(
              style_with_commas(mg_down_df), use_container_width=True
          )
      st.caption(
          "الفحص على لقطات الرصيد المحفوظة، والمكتب لازم يكون عنده لقطة"
          " خلال آخر 3 أيام. المجمد ينستبعد إذا انلقطت حالة المكتب."
      )

  # ------------------------------------------------
  # 4) الرصيد التراكمي من اللقطات
  # ------------------------------------------------
  st.markdown("---")
  st.subheader("🧮 الرصيد التراكمي من اللقطات المحفوظة")
  mg_snap_dates = list_wallet_snapshot_dates()
  mg_cum_df = pd.DataFrame()
  if mg_snap_dates.empty:
    st.info("لا توجد لقطات رصيد محفوظة بعد.")
  elif not mg_ready:
    st.info("ارفع ملفات تبويب **📈 KPI** حتى تنربط المكاتب بموظفيها.")
  else:
    cum_months = sorted(
        {pd.Timestamp(d).strftime("%Y-%m") for d in mg_snap_dates["التاريخ"]},
        reverse=True,
    )
    cum_month = st.selectbox("📅 الشهر", cum_months, key="mg_cum_month")
    cm_first = pd.Timestamp(
        year=int(cum_month[:4]), month=int(cum_month[5:7]), day=1
    )
    cm_last = (cm_first + pd.offsets.MonthEnd(0)).date()
    cm_snaps = load_wallet_snapshots(cm_first.date(), cm_last)
    if cm_snaps.empty:
      st.info("لا توجد لقطات بهذا الشهر.")
    else:
      cm_snaps["snap_date"] = pd.to_datetime(cm_snaps["snap_date"])
      cm_grp = cm_snaps.groupby("short_code").agg(
          days=("snap_date", "nunique"),
          cum=("balance", "sum"),
          last_bal=("balance", "last"),
      )
      cm_rows = []
      for code_x, rec in cm_grp.iterrows():
        code_x = str(code_x)
        emp_x = mg_code_to_emp.get(code_x)
        if emp_x is None:
          continue
        if mg_filter_emp != "الكل" and emp_x != mg_filter_emp:
          continue
        cm_rows.append({
            "الموظف": emp_x,
            "الشورت كود": code_x,
            "اسم المكتب": mg_code_to_name.get(code_x, ""),
            "أيام محفوظة": int(rec["days"]),
            "الرصيد التراكمي من اللقطات": float(rec["cum"]),
            "الناقص لـ 3 مليون": max(0.0, 3000000.0 - float(rec["cum"])),
            "آخر رصيد": float(rec["last_bal"]),
        })
      mg_cum_df = pd.DataFrame(cm_rows)
      if mg_cum_df.empty:
        st.info("لا توجد مكاتب مربوطة بموظف ضمن الفلتر الحالي.")
      else:
        mg_cum_df = mg_cum_df.sort_values(
            "الرصيد التراكمي من اللقطات", ascending=False
        ).reset_index(drop=True)
        st.dataframe(style_with_commas(mg_cum_df), use_container_width=True)
        st.caption(
            "= مجموع الأرصدة المحفوظة بالشهر لكل مكتب. يعتمد على الأيام اللي"
            " انحفظت فعلاً (عمود «أيام محفوظة»)، فالأيام اللي قبل بدء الحفظ"
            " ما تنحسب."
        )

  # ------------------------------------------------
  # 5) ملف ورسالة جاهزة لكل موظف
  # ------------------------------------------------
  st.markdown("---")
  st.subheader("📤 ملف ورسالة جاهزة لكل موظف (مكاتبه اللي تحتاج تعويض)")
  if not mg_has_cum:
    st.info("ارفع ملف الرصيد التراكمي بتبويب **📈 KPI** حتى تظهر هذي القائمة.")
  else:
    send_pool = mg_full[mg_full["Short Code"].astype(str).isin(mg_code_to_emp)]
    send_pool = send_pool.copy()
    send_pool["_emp"] = send_pool["Short Code"].astype(str).map(mg_code_to_emp)
    if mg_status_map:
      send_pool = send_pool[
          send_pool["Short Code"]
          .astype(str)
          .map(mg_status_map)
          .fillna(False)
          .astype(bool)
      ]
    send_pool = send_pool[send_pool["وضع المحفظة"] == "لازم تعوض"]
    send_pool["_amount"] = (
        3000000.0 - send_pool["الرصيد التراكمي"].astype(float)
    ).clip(lower=0.0)

    def _emp_send_df(emp_name_x):
      part = send_pool[send_pool["_emp"] == emp_name_x].sort_values("_amount")
      return pd.DataFrame({
          "الشورت كود": part["Short Code"].values,
          "اسم المكتب": part["Organiztione Arabic name"].values,
          "العنوان": part["address"].values,
          "الهاتف": part["msisdn"].values,
          "الرصيد التراكمي": part["الرصيد التراكمي"].values,
          "المبلغ المطلوب": part["_amount"].values,
      })

    send_emps = sorted(send_pool["_emp"].unique())
    if not send_emps:
      st.info("لا توجد مكاتب نشطة تحتاج تعويض.")
    else:
      send_idx = (
          send_emps.index(mg_filter_emp) if mg_filter_emp in send_emps else 0
      )
      send_emp = st.selectbox(
          "الموظف", send_emps, index=send_idx, key="mg_send_emp"
      )
      send_df = _emp_send_df(send_emp)
      st.caption(f"{len(send_df):,} مكتب نشط يحتاج تعويض.")
      st.dataframe(style_with_commas(send_df), use_container_width=True)
      st.markdown("**✉️ رسالة جاهزة (اضغط أيقونة النسخ)**")
      st.code(build_followup_message(send_emp, send_df), language=None)

      dl_a, dl_b = st.columns(2)
      with dl_a:
        st.download_button(
            label=f"📥 ملف {send_emp} (Excel)",
            data=build_styled_workbook_bytes([(send_emp, send_df)]),
            file_name=f"Follow_Up_{send_emp}.xlsx",
            mime=(
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            ),
            key="mg_dl_one_emp",
        )
      with dl_b:
        st.download_button(
            label="📥 ملف كل الموظفين (شيت لكل موظف)",
            data=build_styled_workbook_bytes(
                [(e_x, _emp_send_df(e_x)) for e_x in send_emps]
            ),
            file_name="Follow_Up_All_Employees.xlsx",
            mime=(
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            ),
            key="mg_dl_all_emp",
        )

  # ------------------------------------------------
  # 5-ب) المكاتب الأبعد عن 3 مليون (النشطة فقط)
  # ------------------------------------------------
  st.markdown("---")
  st.subheader("🧗 مكاتب نشطة تحتاج أقل مبلغ تعويض")
  mg_far_all = pd.DataFrame()
  if not mg_has_cum:
    st.info("ارفع ملف الرصيد التراكمي بتبويب **📈 KPI** حتى تظهر هذي القائمة.")
  elif mg_scope.empty:
    st.info("لا توجد مكاتب مربوطة بموظف ضمن الفلتر الحالي.")
  else:
    # المكاتب النشطة اللي وضعها «لازم تعوض»، والمبلغ للوصول لـ 3 مليون
    far_pool = mg_weak.copy()
    if not far_pool.empty:
      far_pool["_short"] = far_pool["المبلغ المطلوب تعويضه"].astype(float)
    if mg_status_map:
      st.caption(
          "حالة المكتب مأخوذة من: " + "، ".join(mg_status_cols)
          + f" | المجمد وغير معروف الحالة مستبعد ({int((~mg_scope['_active']).sum()):,}"
          " مكتب ضمن الفلتر)."
      )
    else:
      st.warning(
          "ما لكيت عمود حالة المكتب (Active / Frozen) بالملفات المرفوعة،"
          " فالقائمة بدون فلتر نشط. قلّي اسم العمود وبأي ملف أو ورقة موجود."
      )
    far_n = int(
        st.number_input(
            "عدد المكاتب لكل موظف",
            min_value=1,
            max_value=100,
            value=10,
            step=1,
            key="mg_far_n",
        )
    )
    far_blocks = []
    for far_emp in sorted(far_pool["_emp"].unique()):
      far_grp = (
          far_pool[far_pool["_emp"] == far_emp]
          .sort_values("_short", ascending=True)
          .head(far_n)
      )
      if far_grp.empty:
        continue
      far_df = pd.DataFrame({
          "الشورت كود": far_grp["Short Code"].values,
          "اسم المكتب": far_grp["Organiztione Arabic name"].values,
          "العنوان": far_grp["address"].values,
          "تل المكتب": far_grp["msisdn"].values,
          "المبلغ المطلوب تعويضه": far_grp["_short"].values,
      })
      st.markdown(f"#### 👤 {far_emp}")
      st.dataframe(style_with_commas(far_df), use_container_width=True)
      far_blocks.append((far_emp, far_df))
    if far_blocks:
      mg_far_all = far_blocks
      st.download_button(
          label="📥 تحميل المكاتب الأبعد (شيت لكل موظف)",
          data=build_styled_workbook_bytes(far_blocks),
          file_name="Farthest_Offices_From_3M.xlsx",
          mime=(
              "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
          ),
          key="mg_dl_far",
      )
    else:
      st.info("لا توجد مكاتب نشطة بعيدة عن 3 مليون ضمن الفلتر الحالي.")

  # ------------------------------------------------
  # 6) سجل متابعة المكاتب
  # ------------------------------------------------
  st.markdown("---")
  st.subheader("📝 سجل متابعة المكاتب")
  if mg_ready and mg_code_to_emp:
    fu_codes = [
        c_x
        for c_x, e_x in mg_code_to_emp.items()
        if mg_filter_emp == "الكل" or e_x == mg_filter_emp
    ]
    fu_labels = {
        f"{mg_code_to_name.get(c_x, '')} ({c_x}) - {mg_code_to_emp[c_x]}": c_x
        for c_x in sorted(fu_codes)
    }
    with st.form("mg_followup_form", clear_on_submit=True):
      fu_label = st.selectbox(
          "المكتب (اكتب للبحث)", list(fu_labels.keys()), key="mg_fu_office"
      )
      fu_c1, fu_c2 = st.columns(2)
      with fu_c1:
        fu_status = st.selectbox(
            "النتيجة",
            ["اتصلت", "وعد بإيداع", "لا يرد", "تم الإيداع", "أخرى"],
            key="mg_fu_status",
        )
      with fu_c2:
        fu_date = st.date_input("تاريخ المتابعة", value=mg_today, key="mg_fu_date")
      fu_note = st.text_input(
          "ملاحظة (مثلاً: وعد بإيداع يوم الخميس)", key="mg_fu_note"
      )
      fu_submit = st.form_submit_button("💾 حفظ المتابعة")
      if fu_submit and fu_label:
        fu_code = fu_labels[fu_label]
        if insert_followup(
            fu_code,
            mg_code_to_name.get(fu_code, ""),
            mg_code_to_emp.get(fu_code, ""),
            fu_status,
            fu_note.strip(),
            fu_date,
            st.session_state.get("auth_user", ""),
        ):
          st.success("تم حفظ المتابعة.")
  elif not mg_ready:
    st.caption("ارفع ملفات تبويب KPI حتى تقدر تختار المكتب وتضيف متابعة.")

  fu_all = load_followups(1000)
  if mg_filter_emp != "الكل" and not fu_all.empty:
    fu_all = fu_all[fu_all["employee_name"] == mg_filter_emp]

  if fu_all.empty:
    st.info("لا توجد متابعات مسجلة حتى الآن.")
  else:
    fu_show = fu_all.rename(
        columns={
            "id": "رقم",
            "short_code": "الشورت كود",
            "office_name": "اسم المكتب",
            "employee_name": "الموظف",
            "status": "النتيجة",
            "note": "ملاحظة",
            "followup_date": "التاريخ",
            "created_by": "سجّلها",
        }
    ).copy()
    fu_show["التاريخ"] = fu_show["التاريخ"].dt.strftime("%Y-%m-%d")
    st.dataframe(fu_show.head(200), use_container_width=True)

    with st.expander("🗑️ حذف متابعة (إذا انكتبت غلط)"):
      del_fu_id = st.selectbox(
          "رقم المتابعة", fu_show["رقم"].tolist(), key="mg_fu_del_id"
      )
      if st.button("حذف المتابعة المختارة", key="mg_fu_del_btn"):
        if delete_followup(del_fu_id):
          st.success("تم الحذف.")
          st.rerun()

  # المكاتب الضعيفة اللي ما انتابعت خلال X يوم
  if mg_has_cum and not mg_weak.empty:
    fu_days = int(
        st.number_input(
            "مكاتب تحتاج تعويض وما انتابعت خلال (أيام)",
            min_value=1,
            max_value=60,
            value=7,
            step=1,
            key="mg_fu_days",
        )
    )
    fu_recent = load_followups(3000)
    cutoff_x = pd.Timestamp(mg_today) - pd.Timedelta(days=fu_days)
    followed_codes = (
        set(
            fu_recent.loc[fu_recent["followup_date"] >= cutoff_x, "short_code"]
            .astype(str)
            .tolist()
        )
        if not fu_recent.empty
        else set()
    )
    not_followed = mg_weak[~mg_weak["Short Code"].astype(str).isin(followed_codes)]
    st.markdown(
        f"**🚩 غير متابَعة خلال {fu_days} يوم: {len(not_followed):,} من"
        f" {len(mg_weak):,} مكتب يحتاج تعويض**"
    )
    if not not_followed.empty:
      per_emp = (
          not_followed.groupby("_emp").size().reset_index(name="عدد المكاتب")
      )
      per_emp.columns = ["الموظف", "عدد المكاتب غير المتابَعة"]
      st.dataframe(
          per_emp.sort_values("عدد المكاتب غير المتابَعة", ascending=False),
          use_container_width=True,
      )
      with st.expander("عرض المكاتب غير المتابَعة"):
        nf_df = pd.DataFrame({
            "الموظف": not_followed["_emp"].values,
            "الشورت كود": not_followed["Short Code"].values,
            "اسم المكتب": not_followed["Organiztione Arabic name"].values,
            "الهاتف": not_followed["msisdn"].values,
            "المبلغ المطلوب": not_followed["_amount"].values,
        }).sort_values(["الموظف", "المبلغ المطلوب"])
        st.dataframe(style_with_commas(nf_df), use_container_width=True)

  # ------------------------------------------------
  # 7) الأرشيف الشهري لنسب الموظفين
  # ------------------------------------------------
  st.markdown("---")
  st.subheader("🗃️ الأرشيف الشهري لنسب الموظفين")
  mg_month_key = get_current_month_key()
  if mg_emp_sum is not None and not mg_emp_sum.empty:
    if st.button(
        f"💾 حفظ نسب شهر {mg_month_key} بالأرشيف", key="mg_save_archive"
    ):
      arch_rows = [
          (
              str(r["اسم الموظف"]),
              int(r["عدد المكاتب"]),
              float(r["تاركت حركه 100 الف"]),
              float(r["المحقق حركه 100 الف"]),
              float(r["تاركت حركه 3 مليون"]),
              float(r["المحقق حركه 3 مليون"]),
          )
          for _, r in mg_emp_sum.iterrows()
      ]
      if save_employee_archive(mg_month_key, arch_rows):
        st.success(
            f"تم حفظ نسب شهر {mg_month_key}. تكدر تحفظ أكثر من مرة، آخر حفظ"
            " ينكتب فوق القديم."
        )
    st.caption(
        "اضغط الزر آخر الشهر (أو كل ما تحب) حتى تنحفظ النسب، وبعدها تقارن"
        " الشهور ببعض."
    )
  else:
    st.caption("ارفع ملفات تبويب KPI وأدخل التاركت حتى تقدر تحفظ الشهر.")

  arch_df = load_employee_archive()
  if arch_df.empty:
    st.info("لا يوجد أرشيف محفوظ حتى الآن.")
  else:
    arch_df["tot_t"] = arch_df["target_4"] + arch_df["target_3m"]
    arch_df["tot_d"] = arch_df["done_4"] + arch_df["done_3m"]
    arch_df["overall"] = [
        round(d_x / t_x * 100.0, 1) if t_x > 0 else None
        for d_x, t_x in zip(arch_df["tot_d"], arch_df["tot_t"])
    ]
    arch_pivot = arch_df.pivot_table(
        index="employee_name", columns="month_key", values="overall"
    )
    arch_pivot = arch_pivot.reindex(sorted(arch_pivot.columns), axis=1)
    if arch_pivot.shape[1] >= 2:
      last_m, prev_m_key = arch_pivot.columns[-1], arch_pivot.columns[-2]
      change = arch_pivot[last_m] - arch_pivot[prev_m_key]
      arch_pivot["التغيير عن الشهر السابق"] = [
          "-" if pd.isna(c_x) else (
              f"⬆️ +{c_x:.1f}" if c_x > 0 else (
                  f"⬇️ {c_x:.1f}" if c_x < 0 else "➖ 0.0"
              )
          )
          for c_x in change
      ]
    arch_pivot = arch_pivot.reset_index().rename(
        columns={"employee_name": "الموظف"}
    )
    st.markdown("**نسبة التحقيق الكلية (%) لكل موظف، شهر بشهر**")
    st.dataframe(arch_pivot, use_container_width=True)
    with st.expander("تفاصيل الأرشيف (التاركت والمحقق لكل شهر)"):
      arch_detail = arch_df[ARCHIVE_COLS].rename(
          columns={
              "month_key": "الشهر",
              "employee_name": "الموظف",
              "offices": "عدد المكاتب",
              "target_4": "تاركت الأربع حركات",
              "done_4": "المحقق من الأربع حركات",
              "target_3m": "تاركت حركه 3 مليون",
              "done_3m": "المحقق حركه 3 مليون",
          }
      )
      st.dataframe(style_with_commas(arch_detail), use_container_width=True)

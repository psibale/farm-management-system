from flask import Flask, render_template, request, redirect, url_for, session, flash
import os
import sys
import bcrypt
import pandas as pd
from modules.agriculture import agriculture_bp
from modules.farm_activities import farm_activities_bp
from modules.activities import (
    activity_bp,
    get_fertilizer_schedule_summary
)
from modules.water_resources import water_resources_bp
from modules.hr import hr_bp
from modules.user_mgmt import user_bp
from modules.expense_budget import expense_bp
from modules.alerts import alerts_bp
from modules.season import season_bp
from modules.weather import weather_bp
from modules.gis import gis_bp
from modules.recalculate import recalc_bp
from modules.inventory import inventory_bp
from modules.backup import backup_bp
from modules.dsc import dsc_bp
from modules.mill_return import mill_bp
from modules.reporting_months import reporting_bp
from modules.mill_return import get_reporting_range, MILL_DATA_FILE
import warnings
import time
warnings.filterwarnings("ignore", category=FutureWarning)
from modules.crop_inspection_followups import followups_bp
from modules.agriculture_requests import (
    agriculture_requests_bp,
    get_pending_agriculture_approval_count,
)
from modules.excel_cache import read_excel_cached as read_shared_excel_cached

def resource_path(relative_path):
    try:
        base_path = sys._MEIPASS
    except Exception:
        base_path = os.path.abspath(".")

    return os.path.join(base_path, relative_path)

# --- App Setup ---
app = Flask(
    __name__,
    template_folder=resource_path("templates"),
    static_folder=resource_path("static")
)
app.secret_key = 'your_secret_key_here'

# --- Config ---
USER_FILE = "users.json"
LOG_FILE = "user_log.txt"
YIELD_FILE = "data/yield_data.xlsx"
FIELD_FILE = "data/registered_fields.xlsx"
MAX_ATTEMPTS = 3
failed_attempts = {}
CROP_EST_FILE = os.path.join("data", "crop_estimates.xlsx")

def read_excel_cached(path):
    return read_shared_excel_cached(path)

season_df = pd.DataFrame(
    columns=["Field", "Yield (Tons)", "Season"]
)

# --- Helper Functions ---
def load_users():
    if os.path.exists("users.xlsx"):
        df = read_excel_cached("users.xlsx")
        users = {}
        for _, row in df.iterrows():
            users[row["Username"]] = {
                "password": row["Password"],
                "role": row["Role"]
            }
        return users
    return {}

def log_activity(username, action):
    with open(LOG_FILE, "a") as file:
        file.write(f"{datetime.now()} - {username} {action}\n")

def get_active_season():
    try:
        with open("data/active_season.txt", "r") as file:
            return file.read().strip()
    except FileNotFoundError:
        return "2024/25"

def get_available_seasons(yield_df=None):
    try:
        if yield_df is None:
            yield_df = read_excel_cached(YIELD_FILE)
        return sorted(yield_df['Season'].dropna().unique(), reverse=True)
    except Exception:
        return ["2024/25"]


def get_field_yield_data(df):
    grouped = df.groupby('Field')['Yield (Tons)'].sum().reset_index()
    grouped = grouped.sort_values(by="Yield (Tons)", ascending=False)
    return grouped.to_dict(orient="records")

def get_prefix_grouped_yield_data(df):
    df = df.copy()
    df['Prefix'] = df['Field'].str[:2]
    grouped = df.groupby('Prefix')['Yield (Tons)'].sum().reset_index()
    return grouped.to_dict(orient="records")

# --- Auth Routes ---
@app.route('/')
def home():
    return render_template('login.html')

@app.route('/login', methods=['POST'])
def login():
    username = request.form['username']
    password = request.form['password']
    users = load_users()

    if username in failed_attempts and failed_attempts[username] >= MAX_ATTEMPTS:
        flash("Too many failed attempts! Please reset your password.", "danger")
        return redirect(url_for('home'))

    if username in users:
        stored_hashed_password = users[username]["password"]
        if bcrypt.checkpw(password.encode(), stored_hashed_password.encode()):
            session['username'] = username
            session['role'] = users[username]["role"]
            failed_attempts[username] = 0
            log_activity(username, "logged in")
            return redirect(url_for('dashboard'))
        else:
            failed_attempts[username] = failed_attempts.get(username, 0) + 1
            log_activity(username, "failed login")

    flash("Invalid username or password!", "danger")
    return redirect(url_for('home'))

@app.route('/logout')
def logout():
    username = session.get('username', '')
    session.clear()
    log_activity(username, "logged out")
    flash("Logged out successfully.", "info")
    return redirect(url_for('home'))

# --- Dashboard ---
# Import your get_all_alerts function from alerts.py
from modules.alerts import get_all_alerts_combined

# -----------------------------
# ESTATE MAPPING FUNCTION
# -----------------------------
def classify_estate(field_code):
    """Returns estate name based on field prefix."""
    if not isinstance(field_code, str):
        return "Other"

    code = field_code.strip().upper()

    if code.startswith("DG"):
        return "Main Estate"
    elif code.startswith("L"):
        return "Liwaladzi Estate"
    elif code.startswith("M"):
        return "Kasitu Estate"

    return "Other"


# -----------------------------
# DASHBOARD ROUTE
# -----------------------------
@app.route("/dashboard", methods=["GET"])
def dashboard():
    if 'username' not in session:
        return redirect(url_for('home'))

    # Request-local timing avoids cross-request interference.
    request_started = time.perf_counter()
    timings = {}

    # --- Load yield data once and reuse it for season selection ---
    yield_read_started = time.perf_counter()
    try:
        yield_df = read_excel_cached(YIELD_FILE)
    except Exception as e:
        print(f"Error reading yield file: {e}")
        yield_df = pd.DataFrame(columns=["Field", "Yield (Tons)", "Season"])
    timings["Yield Excel read"] = time.perf_counter() - yield_read_started

    season_lookup_started = time.perf_counter()
    selected_season = request.args.get("season")
    all_seasons = get_available_seasons(yield_df)
    season = selected_season if selected_season else get_active_season()
    timings["Season lookup"] = time.perf_counter() - season_lookup_started

    season_df = yield_df[yield_df['Season'] == season].copy()

    # --- Compute field-level yields ---
    season_df = season_df.copy()  # 🔥 prevents SettingWithCopyWarning

    season_df["Field"] = (
        season_df["Field"]
        .astype(str)
        .str.strip()
        .str.upper()
    )

    field_yields = (
        season_df
        .groupby("Field", as_index=False)["Yield (Tons)"]
        .sum()
        .sort_values(by="Yield (Tons)", ascending=False)
        .round(2)
        .to_dict(orient="records")
    )

    # -----------------------------
    #  1) Compute Estate for Each Field
    # -----------------------------
    def classify_estate(field):
        try:
            f = str(field).strip().upper()
            if f.startswith("DG"):
                return "Main Estate"
            elif f.startswith("L"):
                return "Liwaladzi Estate"
            elif f.startswith("M"):
                return "Kasitu Estate"
            else:
                return "Other"
        except:
            return "Other"

    season_df = season_df.assign(
        Estate=season_df["Field"].apply(classify_estate)
    )

    # -----------------------------
    #  2) Compute Yield per Estate
    # -----------------------------
    estate_yield = (
        season_df.groupby("Estate")["Yield (Tons)"]
        .sum()
        .round(2)
        .to_dict()
    )

    # -----------------------------
    #  3) Compute TRUE TCH per Estate (Multi-Day Safe)
    # -----------------------------

    # 🔹 1️⃣ Aggregate total YIELD per field (season only)
    yield_per_field = (
        season_df
        .groupby("Field")["Yield (Tons)"]
        .sum()
        .reset_index()
    )

    # 🔹 2️⃣ Load & filter harvest records to same season
    harvest_read_started = time.perf_counter()
    try:
        harvest_df = read_excel_cached("data/harvesting_records.xlsx")
        harvest_df.columns = harvest_df.columns.str.strip()
    except Exception as e:
        print(f"Error reading harvesting records: {e}")
        harvest_df = pd.DataFrame(columns=["Field", "Season", "Harvested Area (ha)"])
    timings["Harvesting Excel read"] = time.perf_counter() - harvest_read_started

    if "Harvested Area (ha)" in harvest_df.columns:
        area_col = "Harvested Area (ha)"
    elif "Area" in harvest_df.columns:
        area_col = "Area"
    else:
        raise Exception("harvesting_records.xlsx must contain area column")

    season_harvest_df = harvest_df[harvest_df["Season"] == season]

    # 🔹 3️⃣ Aggregate total harvested area per field
    area_per_field = (
        season_harvest_df
        .groupby("Field")[area_col]
        .sum()
        .reset_index()
        .rename(columns={area_col: "Total_Area"})
    )

    # Seedcane fields can also be present in the mill harvest register.
    # Reuse the app's signature-based workbook cache, then subtract the
    # measured seedcane hectares once per field before mill TCH aggregation.
    seedcane_area_cut = 0.0
    seedcane_actual_tons = 0.0
    seedcane_area_by_field = pd.Series(dtype="float64")
    seedcane_area_by_main_field = pd.Series(dtype="float64")
    try:
        cutting_path = os.path.join(app.root_path, "data", "seedcane_cutting.xlsx")
        cutting_df = read_excel_cached(cutting_path) if os.path.exists(cutting_path) else pd.DataFrame()
        if {"Season", "Source Field", "Area Cut (ha)"}.issubset(cutting_df.columns):
            cutting_df = cutting_df[cutting_df["Season"].astype(str).str.strip() == str(season).strip()].copy()
            if "Status" in cutting_df.columns:
                cutting_df = cutting_df[~cutting_df["Status"].astype(str).str.strip().str.lower().isin({"cancelled", "canceled", "void"})]
            cutting_df["Source Field"] = cutting_df["Source Field"].astype(str).str.strip().str.upper()
            cutting_df["Area Cut (ha)"] = pd.to_numeric(cutting_df["Area Cut (ha)"], errors="coerce").fillna(0).clip(lower=0)
            seedcane_area_cut = float(cutting_df["Area Cut (ha)"].sum())
            seedcane_area_by_field = cutting_df.groupby("Source Field")["Area Cut (ha)"].sum()
            cutting_df["Main_Field_Key"] = cutting_df["Source Field"].str.slice(0, 5) + "00"
            seedcane_area_by_main_field = cutting_df.groupby("Main_Field_Key")["Area Cut (ha)"].sum()

            area_per_field["Field_Key"] = area_per_field["Field"].astype(str).str.strip().str.upper()
            area_per_field["Seedcane_Area"] = area_per_field["Field_Key"].map(seedcane_area_by_field).fillna(0)
            area_per_field["Total_Area"] = (area_per_field["Total_Area"] - area_per_field["Seedcane_Area"]).clip(lower=0)
            area_per_field = area_per_field.drop(columns=["Field_Key", "Seedcane_Area"])
    except Exception as e:
        print(f"Seedcane cutting data unavailable for dashboard: {e}")

    try:
        haulage_path = os.path.join(app.root_path, "data", "seedcane_haulage.xlsx")
        haulage_df = read_excel_cached(haulage_path) if os.path.exists(haulage_path) else pd.DataFrame()
        if {"Season", "Actual Tons"}.issubset(haulage_df.columns):
            haulage_df = haulage_df[haulage_df["Season"].astype(str).str.strip() == str(season).strip()]
            if "Status" in haulage_df.columns:
                haulage_df = haulage_df[~haulage_df["Status"].astype(str).str.strip().str.lower().isin({"cancelled", "canceled", "void"})]
            actual_tons = pd.to_numeric(haulage_df["Actual Tons"].astype(str).str.replace(",", "", regex=False), errors="coerce").fillna(0).clip(lower=0)
            seedcane_actual_tons = float(actual_tons.sum())
    except Exception as e:
        print(f"Seedcane haulage data unavailable for dashboard: {e}")

    # 🔹 4️⃣ Merge FIELD totals (not raw records!)
    field_totals = yield_per_field.merge(
        area_per_field,
        on="Field",
        how="inner"
    )

    # Remove zero areas
    field_totals = field_totals[field_totals["Total_Area"] > 0]

    # 🔹 5️⃣ Attach Estate classification
    field_totals["Estate"] = field_totals["Field"].apply(classify_estate)

    # 🔹 6️⃣ Estate-level weighted TCH
    estate_agg = (
        field_totals
        .groupby("Estate", as_index=False)
        .agg(
            total_yield=("Yield (Tons)", "sum"),
            total_area=("Total_Area", "sum")
        )
    )

    estate_agg["TCH"] = (
            estate_agg["total_yield"] / estate_agg["total_area"]
    ).round(2)

    estate_tch = estate_agg.set_index("Estate")["TCH"].to_dict()
    # -----------------------------
    #  4) Build Estate Summary Object
    # -----------------------------
    estate_summary = {}
    for estate in estate_yield.keys():
        estate_summary[estate] = {
            "total_yield": round(estate_yield.get(estate, 0), 2),
            "avg_tch": round(estate_tch.get(estate, 0), 2),
        }

    # -----------------------------
    #  5) General Dashboard Cards (Season-specific)
    # -----------------------------
    total_fields = season_df["Field"].nunique()

    # Total seasonal cane yield (tons)
    total_yield = round(
        season_df["Yield (Tons)"].sum(),
        2
    )

    avg_yield_per_field = (
        round(total_yield / total_fields, 2)
        if total_fields > 0 else 0
    )

    # -----------------------------
    # TRUE SEASONAL TCH
    # Total seasonal yield / Total harvested area
    # -----------------------------

    # area_per_field already comes from harvesting_records.xlsx
    # filtered for the selected season
    total_area = round(
        area_per_field["Total_Area"].sum(),
        2
    )

    yield_per_ha = (
        round(total_yield / total_area, 2)
        if total_area > 0 else 0
    )

    # -----------------------------
    #  Harvest Progress (PHYSICAL AREA BASED)
    # -----------------------------

    def extract_main_field(field_code):
        field_code = str(field_code).strip().upper()
        return field_code[:5] + "00"  # DG01001 → DG01000

    # -----------------------------
    # 1️⃣ Load crop estimates (PLANNED AREA)
    # -----------------------------
    crop_read_started = time.perf_counter()
    crop_df = read_excel_cached(CROP_EST_FILE)
    crop_df.columns = crop_df.columns.str.strip()
    timings["Crop estimates Excel read"] = time.perf_counter() - crop_read_started

    crop_df["Main_Field"] = crop_df["Field"].apply(extract_main_field)

    season_crop_df = crop_df[crop_df["Season"] == season]

    # Planned area per main field
    planned_area_map = (
        season_crop_df
        .groupby("Main_Field")["Area (ha)"]
        .sum()
    )

    if not seedcane_area_by_main_field.empty:
        planned_area_map.index = planned_area_map.index.astype(str).str.strip().str.upper()
        planned_area_map = (planned_area_map - seedcane_area_by_main_field.reindex(planned_area_map.index).fillna(0)).clip(lower=0)

    total_area_planned = planned_area_map.sum()

    # -----------------------------
    # 2️⃣ Prepare harvest records
    # -----------------------------
    harvest_df["Main_Field"] = harvest_df["Field"].apply(extract_main_field)

    season_harvest_df = harvest_df[harvest_df["Season"] == season].copy()

    # -----------------------------
    # 3️⃣ Sum harvested SUB-FIELD area
    # -----------------------------
    harvested_by_subfield = (
        season_harvest_df
        .groupby(["Field", "Main_Field"], as_index=False)[area_col]
        .sum()
    )
    if not harvested_by_subfield.empty and not seedcane_area_by_field.empty:
        harvested_by_subfield["Field_Key"] = harvested_by_subfield["Field"].astype(str).str.strip().str.upper()
        harvested_by_subfield["Seedcane_Area"] = harvested_by_subfield["Field_Key"].map(seedcane_area_by_field).fillna(0)
        harvested_by_subfield[area_col] = (pd.to_numeric(harvested_by_subfield[area_col], errors="coerce").fillna(0) - harvested_by_subfield["Seedcane_Area"]).clip(lower=0)
    harvested_subfield_area = harvested_by_subfield.groupby("Main_Field")[area_col].sum()

    # -----------------------------
    # 4️⃣ Cap harvested area per main field
    # -----------------------------
    effective_harvested_area = 0
    actual_harvested_area = 0.0

    for main_field, harvested_area in harvested_subfield_area.items():
        planned_area = planned_area_map.get(main_field, 0)

        # Do not allow harvested area to exceed planned area
        effective_harvested_area += min(harvested_area, planned_area)

    # Actual harvested area for display, including the no-records case.
    actual_harvested_area = round(effective_harvested_area, 3)

    # -----------------------------
    # 5️⃣ Final harvest progress (%)
    # -----------------------------
    harvest_progress = (
        round((effective_harvested_area / total_area_planned) * 100, 1)
        if total_area_planned > 0 else 0
    )

    from datetime import date

    # ----------------------------------
    # Mill Return KPI – Seasonal Total

    # Extract cutting year from season
    # Example: "2025/26" → 2025
    # ----------------------------------
    if "/" in season:
        cutting_year = int(season.split("/")[0])
    else:
        cutting_year = int(season)

    total_mill_tons = 0.0

    # Extract cutting year safely
    if "/" in season:
        cutting_year = int(season.split("/")[0])
    else:
        cutting_year = int(season)

    season_start = date(cutting_year, 4, 1)
    season_end = date(cutting_year, 12, 31)

    mill_read_started = time.perf_counter()
    mill_file = os.path.join(app.root_path, "data", "mill_return.xlsx")
    if os.path.exists(mill_file):
        df_mill = read_excel_cached(mill_file)

        if {"Date", "Tons Delivered"}.issubset(df_mill.columns):
            df_mill["Date"] = pd.to_datetime(df_mill["Date"], errors="coerce")

            df_mill["Tons Delivered"] = (
                pd.to_numeric(
                    df_mill["Tons Delivered"]
                    .astype(str)
                    .str.replace(",", ""),
                    errors="coerce"
                )
                .fillna(0)
            )

            season_df = df_mill[
                (df_mill["Date"].dt.date >= season_start) &
                (df_mill["Date"].dt.date <= season_end)
                ]

            total_mill_tons = season_df["Tons Delivered"].sum()

    total_mill_tons = round(total_mill_tons, 2)
    timings["Mill returns read and processing"] = time.perf_counter() - mill_read_started

    # -----------------------------
    #  6) Render template
    # -----------------------------
    # -----------------------------
    #  Fertilizer Programme Summary
    # -----------------------------

    fertilizer_started = time.perf_counter()
    fertilizer_summary = get_fertilizer_schedule_summary(season)
    timings["Fertilizer summary"] = time.perf_counter() - fertilizer_started

    pending_approval_count = 0
    urgent_alert_count = 0
    is_manager_dashboard = session.get("role") in {"Manager", "Agriculture Manager", "Admin"}
    if is_manager_dashboard:
        pending_approval_count = get_pending_agriculture_approval_count()
        urgent_alert_count = sum(
            1
            for alert in get_all_alerts_combined()
            if alert.get("severity") == "High"
        )

    render_started = time.perf_counter()
    response = render_template(
        "dashboard.html",
        season=season,
        all_seasons=all_seasons,         # season dropdown
        total_fields=total_fields,
        total_yield=total_yield,
        avg_yield_per_field=avg_yield_per_field,
        yield_per_ha=yield_per_ha,
        harvest_progress=harvest_progress,
        actual_harvested_area=actual_harvested_area,
        total_mill_tons=total_mill_tons,
        seedcane_actual_tons=round(seedcane_actual_tons, 2),
        seedcane_area_cut=round(seedcane_area_cut, 3),
        estate_summary=estate_summary,
        estate_yield=estate_yield,       # pie chart
        field_yields=field_yields,        # field-level bar chart
        fertilizer_summary=fertilizer_summary,
        is_manager_dashboard=is_manager_dashboard,
        pending_approval_count=pending_approval_count,
        urgent_alert_count=urgent_alert_count
    )
    timings["Template rendering"] = time.perf_counter() - render_started
    timings["Total dashboard request"] = time.perf_counter() - request_started
    for label, elapsed in timings.items():
        print(f"[DASHBOARD PERFORMANCE] {label}: {elapsed:.3f} seconds")
    return response


# --- Dummy Routes ---
@app.route('/inventory')
def inventory():
    return '<h2>Inventory Section</h2>'

@app.route('/gis')
def gis_home():
    return render_template('gis_home.html')

@app.route('/budget')
def budget_tracking():
    return "Expense & Budget Tracking Page - Under Construction"

@app.route('/weather')
def weather_entry():
    return "Weather Data Entry Page - Under Construction"

@app.route('/dash')
def dash():
    return "Dashboard Analytics Page - Under Construction"

@app.route('/backup', methods=['POST'])
def backup_to_drive():
    flash("Backup to Google Drive started (mock)", "info")
    return redirect(url_for('dashboard'))

@app.route('/dsc')
def dsc_dashboard():
    return render_template("dsc_dashboard.html", summaries=[])

@app.route('/dsc/submission-log')
def dsc_submission_log():
    return "<h3>DSC Submission Log Page (Coming Soon)</h3>"

# --- Register Blueprints ---
app.register_blueprint(agriculture_bp, url_prefix="/agriculture")
app.register_blueprint(followups_bp)
app.register_blueprint(farm_activities_bp)
app.register_blueprint(activity_bp)
app.register_blueprint(water_resources_bp)
app.register_blueprint(hr_bp)
app.register_blueprint(user_bp)
app.register_blueprint(expense_bp)
app.register_blueprint(alerts_bp)
app.register_blueprint(season_bp)
app.register_blueprint(weather_bp)
app.register_blueprint(gis_bp)
app.register_blueprint(recalc_bp)
app.register_blueprint(inventory_bp)
app.register_blueprint(backup_bp)
app.register_blueprint(dsc_bp, url_prefix='/dsc')
app.register_blueprint(mill_bp)
app.register_blueprint(reporting_bp, url_prefix='/reporting')

# --- Background Scheduler for Backup ---
from apscheduler.schedulers.background import BackgroundScheduler
from drive_backup import backup_files_to_drive

def start_scheduler():
    scheduler = BackgroundScheduler()
    scheduler.add_job(backup_files_to_drive, 'cron', hour=19, minute=0)  # Daily at 7 PM
    scheduler.start()

start_scheduler()

from routes.programme import programme
app.register_blueprint(programme)

# app.py (or __init__.py)

from datetime import datetime, timedelta

# ✅ Register a robust Jinja filter for strftime
@app.template_filter("strftime")
def _jinja2_filter_datetime(value, fmt="%Y-%m-%d"):
    if value is None or value == "":
        return ""

    # Case 1: Already a datetime
    if isinstance(value, datetime):
        return value.strftime(fmt)

    # Case 2: Excel serial number (int/float)
    if isinstance(value, (int, float)):
        # Excel's "day 1" = 1899-12-30
        excel_epoch = datetime(1899, 12, 30)
        try:
            date = excel_epoch + timedelta(days=int(value))
            return date.strftime(fmt)
        except Exception:
            return str(value)

    # Case 3: String (try parsing ISO first)
    if isinstance(value, str):
        try:
            date = datetime.fromisoformat(value)
            return date.strftime(fmt)
        except Exception:
            return value  # fallback: return as-is

    # Fallback
    return str(value)

from routes.harvest_routes import harvest_bp
app.register_blueprint(harvest_bp)

from modules.ai_routes import ai_bp
app.register_blueprint(ai_bp)

from modules.mill_reporting_months import mill_months_bp
app.register_blueprint(mill_months_bp)

from modules.mill_reports_dashboard import mill_reports_bp
app.register_blueprint(mill_reports_bp)

from modules.mill_monthly_summary import mill_bp
app.register_blueprint(mill_bp)

from routes.safety import safety_bp
app.register_blueprint(safety_bp)

from routes.incident_report import incident_report_bp
app.register_blueprint(incident_report_bp, url_prefix="/incident-report")

from routes.monthly_safety_report import monthly_safety_bp
app.register_blueprint(monthly_safety_bp)

from routes.reports import reports_bp
app.register_blueprint(reports_bp)

from routes.management import management_bp
app.register_blueprint(management_bp)

from routes.comparison_hub import comparison_bp
app.register_blueprint(comparison_bp)

from modules.replant import replant_bp
app.register_blueprint(replant_bp)

from modules.seedcane import seedcane_bp
app.register_blueprint(seedcane_bp)

from modules.mobile.routes import mobile_bp

app.register_blueprint(
    mobile_bp,
    url_prefix="/mobile"
)

app.register_blueprint(agriculture_requests_bp)

# --- Run ---

if __name__ == "__main__":
    import os

    # Render provides the PORT environment variable.
    # Local/LAN FieldMate uses port 5000 with HTTPS.
    if os.environ.get("RENDER"):
        port = int(os.environ.get("PORT", 10000))

        app.run(
            host="0.0.0.0",
            port=port,
            debug=False
        )

    else:
        # Local FieldMate / LAN
        app.run(
            host="0.0.0.0",
            port=5000,
            debug=True,
            ssl_context=("cert.pem", "key.pem")
        )

"""Excel-backed main canal and dam gauge monitoring."""

from datetime import date, datetime, time
from io import BytesIO
import math
import os

import pandas as pd
from flask import (
    Blueprint, flash, redirect, render_template, request, send_file, session,
    url_for,
)


water_resources_bp = Blueprint("water_resources", __name__)
WATER_RESOURCES_FILE = os.path.join("data", "water_resources.xlsx")
INTAKE_TIME = "06:00"
GAUGE_TIMES = ("05:30", "12:00", "14:00")
INTAKE_COLUMNS = ["Date", "Time", "Reading (cusecs)", "Recorded By", "Recorded At"]
GAUGE_COLUMNS = ["Date", "Time", "Dam", "Reading (%)", "Recorded By", "Recorded At"]


def _empty_book():
    return {
        "Intake Readings": pd.DataFrame(columns=INTAKE_COLUMNS),
        "Gauge Readings": pd.DataFrame(columns=GAUGE_COLUMNS),
    }


def _load_book():
    if not os.path.exists(WATER_RESOURCES_FILE):
        return _empty_book()
    sheets = pd.read_excel(WATER_RESOURCES_FILE, sheet_name=None)
    result = _empty_book()
    for name, columns in (("Intake Readings", INTAKE_COLUMNS), ("Gauge Readings", GAUGE_COLUMNS)):
        frame = sheets.get(name, pd.DataFrame()).copy()
        for column in columns:
            if column not in frame.columns:
                frame[column] = ""
        result[name] = frame[columns]
    return result


def _save_book(book):
    folder = os.path.dirname(WATER_RESOURCES_FILE) or "."
    os.makedirs(folder, exist_ok=True)
    temp_path = WATER_RESOURCES_FILE + ".tmp.xlsx"
    with pd.ExcelWriter(temp_path, engine="openpyxl") as writer:
        for name, columns in (("Intake Readings", INTAKE_COLUMNS), ("Gauge Readings", GAUGE_COLUMNS)):
            frame = book.get(name, pd.DataFrame(columns=columns)).copy()
            for column in columns:
                if column not in frame.columns:
                    frame[column] = ""
            frame[columns].to_excel(writer, sheet_name=name, index=False)
    os.replace(temp_path, WATER_RESOURCES_FILE)


def _clean_frame(frame):
    clean = frame.copy()
    if not clean.empty:
        parsed_dates = pd.to_datetime(clean["Date"], errors="coerce")
        clean = clean.loc[parsed_dates.notna()].copy()
        clean["Date"] = parsed_dates.loc[parsed_dates.notna()].dt.strftime("%Y-%m-%d")
        clean["Time"] = clean["Time"].astype(str).str.slice(0, 5)
        clean = clean.where(pd.notna(clean), "")
    return clean


def _parse_date(value):
    try:
        parsed = date.fromisoformat(str(value or ""))
    except ValueError:
        raise ValueError("Enter a valid reading date.")
    if parsed > date.today():
        raise ValueError("Readings cannot be dated in the future.")
    return parsed.isoformat()


def _filtered(book, start, end):
    intake = _clean_frame(book["Intake Readings"])
    gauges = _clean_frame(book["Gauge Readings"])
    if start:
        intake = intake[intake["Date"] >= start]
        gauges = gauges[gauges["Date"] >= start]
    if end:
        intake = intake[intake["Date"] <= end]
        gauges = gauges[gauges["Date"] <= end]
    intake = intake.sort_values(["Date", "Time"], ascending=False)
    gauges = gauges.sort_values(["Date", "Time", "Dam"], ascending=False)
    return intake, gauges


def _today_alerts(book, now=None):
    now = now or datetime.now()
    today = now.date().isoformat()
    intake = _clean_frame(book["Intake Readings"])
    gauges = _clean_frame(book["Gauge Readings"])
    alerts = []
    if now.time() >= time(6, 0) and not ((intake["Date"] == today) & (intake["Time"] == INTAKE_TIME)).any():
        alerts.append({"label": "Main canal intake", "time": INTAKE_TIME})
    for scheduled in GAUGE_TIMES:
        if now.strftime("%H:%M") >= scheduled:
            for dam in ("DAM14", "DAM30"):
                found = ((gauges["Date"] == today) & (gauges["Time"] == scheduled) & (gauges["Dam"] == dam)).any()
                if not found:
                    alerts.append({"label": f"{dam} gauge", "time": scheduled})
    return alerts


def _chart_rows(intake, gauges):
    intake_points = [
        {"date": row["Date"], "value": float(row["Reading (cusecs)"])}
        for _, row in intake.iterrows()
        if pd.notna(pd.to_numeric(row["Reading (cusecs)"], errors="coerce"))
    ]
    gauge_points = [
        {"date": row["Date"], "time": row["Time"], "dam": row["Dam"], "value": float(row["Reading (%)"])}
        for _, row in gauges.iterrows()
        if pd.notna(pd.to_numeric(row["Reading (%)"], errors="coerce"))
    ]
    return intake_points, gauge_points


@water_resources_bp.route("/water-resources", methods=["GET", "POST"])
def dashboard():
    if "username" not in session:
        return redirect(url_for("login"))
    try:
        book = _load_book()
        if request.method == "POST":
            action = request.form.get("action", "").strip()
            reading_date = _parse_date(request.form.get("date"))
            recorded_by = str(session.get("username", ""))
            recorded_at = datetime.now().isoformat(timespec="seconds")
            if action == "intake":
                raw = request.form.get("reading", "").strip()
                reading = float(raw)
                if not math.isfinite(reading) or reading < 0:
                    raise ValueError("Main canal intake must be a non-negative cusecs reading.")
                frame = book["Intake Readings"]
                exists = (pd.to_datetime(frame["Date"], errors="coerce").dt.strftime("%Y-%m-%d") == reading_date) if not frame.empty else pd.Series(dtype=bool)
                if not frame.empty and (exists & (frame["Time"].astype(str).str.slice(0, 5) == INTAKE_TIME)).any():
                    raise ValueError("A 06:00 main canal intake reading already exists for that date.")
                row = {"Date": reading_date, "Time": INTAKE_TIME, "Reading (cusecs)": reading, "Recorded By": recorded_by, "Recorded At": recorded_at}
                book["Intake Readings"] = pd.concat([frame, pd.DataFrame([row])], ignore_index=True)
                message = "06:00 main canal intake reading saved."
            elif action == "gauge":
                dam = request.form.get("dam", "").strip().upper()
                scheduled = request.form.get("time", "").strip()
                if dam not in {"DAM14", "DAM30"} or scheduled not in GAUGE_TIMES:
                    raise ValueError("Select DAM14 or DAM30 and one of the scheduled gauge times.")
                reading = float(request.form.get("reading", "").strip())
                if not math.isfinite(reading) or not 0 <= reading <= 100:
                    raise ValueError("Gauge readings must be between 0 and 100 percent.")
                frame = book["Gauge Readings"]
                if not frame.empty:
                    dates = pd.to_datetime(frame["Date"], errors="coerce").dt.strftime("%Y-%m-%d")
                    duplicate = (dates == reading_date) & (frame["Time"].astype(str).str.slice(0, 5) == scheduled) & (frame["Dam"].astype(str).str.upper() == dam)
                    if duplicate.any():
                        raise ValueError(f"A {scheduled} {dam} reading already exists for that date.")
                row = {"Date": reading_date, "Time": scheduled, "Dam": dam, "Reading (%)": reading, "Recorded By": recorded_by, "Recorded At": recorded_at}
                book["Gauge Readings"] = pd.concat([frame, pd.DataFrame([row])], ignore_index=True)
                message = f"{scheduled} {dam} gauge reading saved."
            else:
                raise ValueError("Choose a valid reading type.")
            _save_book(book)
            flash(message, "success")
            return redirect(url_for("water_resources.dashboard", start=request.args.get("start", ""), end=request.args.get("end", "")))
        start = request.args.get("start", "").strip()
        end = request.args.get("end", "").strip()
        intake, gauges = _filtered(book, start, end)
        intake_points, gauge_points = _chart_rows(intake, gauges)
        return render_template(
            "water_resources/dashboard.html", intake=intake.to_dict("records"), gauges=gauges.to_dict("records"),
            alerts=_today_alerts(book), intake_points=intake_points, gauge_points=gauge_points,
            start=start, end=end, today=date.today().isoformat(), intake_time=INTAKE_TIME,
            gauge_times=GAUGE_TIMES, intake_count=len(intake), gauge_count=len(gauges),
        )
    except (ValueError, TypeError, OSError, ImportError) as exc:
        if request.method == "POST":
            flash(str(exc), "danger")
            return redirect(url_for("water_resources.dashboard"))
        flash(f"Could not load water monitoring records: {exc}", "danger")
        return render_template(
            "water_resources/dashboard.html", intake=[], gauges=[], alerts=[], intake_points=[], gauge_points=[],
            start="", end="", today=date.today().isoformat(), intake_time=INTAKE_TIME,
            gauge_times=GAUGE_TIMES, intake_count=0, gauge_count=0,
        )


@water_resources_bp.route("/water-resources/report.xlsx")
def export_report():
    if "username" not in session:
        return redirect(url_for("login"))
    book = _load_book()
    start = request.args.get("start", "").strip()
    end = request.args.get("end", "").strip()
    intake, gauges = _filtered(book, start, end)
    stream = BytesIO()
    with pd.ExcelWriter(stream, engine="openpyxl") as writer:
        pd.DataFrame([{
            "From": start or "All dates", "To": end or "All dates",
            "Main canal intake readings": len(intake), "Dam gauge readings": len(gauges),
            "Dam volume calculations": "Not calculated; capacity measurements are not available",
        }]).to_excel(writer, sheet_name="Summary", index=False)
        intake.to_excel(writer, sheet_name="Intake Readings", index=False)
        gauges.to_excel(writer, sheet_name="Gauge Readings", index=False)
    stream.seek(0)
    return send_file(stream, as_attachment=True, download_name="water_resources_report.xlsx", mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

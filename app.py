import math
import os
import sqlite3
from datetime import date, datetime
from typing import Any, Dict, List, Optional, Tuple

import altair as alt
import pandas as pd
import streamlit as st

# ==============================================================================
# Configuration & Constants
# ==============================================================================
APP_TITLE = "Study Planner"
APP_SUBTITLE = "대학생 맞춤형 시험 일정 및 학습 계획 관리 프로그램"
DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "study_planner.db")

UNITS = ["페이지", "강의", "단원"]
# Realistic daily capacity per unit used for burden normalization & shortage warning
UNIT_DAILY_CAPACITY = {
    "페이지": 50.0,
    "강의": 5.0,
    "단원": 3.0,
}

PAGES = [
    ("메인 대시보드", "🏠"),
    ("과목 및 시험 일정 입력", "📝"),
    ("학습 우선순위 분석", "📊"),
    ("하루 학습 계획", "📅"),
    ("학습 진행 상황", "📈"),
]


# ==============================================================================
# Formatting & Helper Functions
# ==============================================================================
def fmt_num(value: float) -> str:
    """Format numeric study amounts cleanly (integer if whole, 1 decimal otherwise)."""
    if abs(value - round(value)) < 1e-6:
        return str(int(round(value)))
    return f"{value:.1f}"


def today_local() -> date:
    """Return current local date."""
    return date.today()


def set_page(page_name: str) -> None:
    """Navigate to a target screen."""
    st.session_state["current_page"] = page_name


def set_flash(kind: str, message: str) -> None:
    """Persist a status message across st.rerun()."""
    st.session_state["flash_message"] = (kind, message)


def render_flash() -> None:
    """Render and clear any pending flash message."""
    flash = st.session_state.pop("flash_message", None)
    if not flash:
        return
    kind, message = flash
    if kind == "success":
        st.success(message)
    elif kind == "warning":
        st.warning(message)
    elif kind == "error":
        st.error(message)
    else:
        st.info(message)


def clamp_number_state(key: str, min_val: float, max_val: float) -> None:
    """Ensure cached numeric widget state stays within [min_val, max_val]."""
    if key in st.session_state:
        try:
            val = float(st.session_state[key])
            st.session_state[key] = min(max_val, max(min_val, val))
        except (TypeError, ValueError):
            del st.session_state[key]


def clear_subject_widget_keys(subject_id: int) -> None:
    """Reset cached daily/progress input keys for a subject after external edits."""
    for prefix in ("act_", "chk_", "p_comp_"):
        st.session_state.pop(f"{prefix}{subject_id}", None)


def build_chart_labels(items: List[Dict[str, Any]]) -> Dict[int, str]:
    """Return unique chart labels per subject id even when duplicate names exist."""
    counts: Dict[str, int] = {}
    for item in items:
        counts[item["name"]] = counts.get(item["name"], 0) + 1
    return {
        item["id"]: (
            f"{item['name']} ({item['exam_date_str']})"
            if counts[item["name"]] > 1
            else item["name"]
        )
        for item in items
    }


# ==============================================================================
# SQLite Database Layer
# ==============================================================================
def get_connection() -> sqlite3.Connection:
    """Create a SQLite connection with foreign keys enabled."""
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def init_db() -> Tuple[bool, Optional[str]]:
    """Initialize SQLite tables if they do not exist."""
    try:
        with get_connection() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS subjects (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    exam_date TEXT NOT NULL,
                    total_amount REAL NOT NULL,
                    unit TEXT NOT NULL,
                    completed_amount REAL NOT NULL DEFAULT 0.0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS study_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    subject_id INTEGER NOT NULL,
                    study_date TEXT NOT NULL,
                    planned_amount REAL NOT NULL DEFAULT 0.0,
                    actual_amount REAL NOT NULL DEFAULT 0.0,
                    is_completed INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL,
                    UNIQUE(subject_id, study_date),
                    FOREIGN KEY (subject_id) REFERENCES subjects(id) ON DELETE CASCADE
                );
                """
            )
        return True, None
    except sqlite3.Error as exc:
        return False, f"데이터베이스 초기화 중 오류가 발생했습니다: {exc}"


def fetch_subjects() -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """Fetch all registered subjects."""
    try:
        with get_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM subjects ORDER BY exam_date ASC, id ASC;"
            ).fetchall()
        return [dict(r) for r in rows], None
    except sqlite3.Error as exc:
        return [], f"과목 데이터를 불러오는 중 오류가 발생했습니다: {exc}"


def fetch_logs_for_date(study_date_str: str) -> Tuple[Dict[int, Dict[str, Any]], Optional[str]]:
    """Fetch study logs keyed by subject_id for a given date."""
    try:
        with get_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM study_logs WHERE study_date = ?;",
                (study_date_str,),
            ).fetchall()
        return {int(r["subject_id"]): dict(r) for r in rows}, None
    except sqlite3.Error as exc:
        return {}, f"학습 기록을 불러오는 중 오류가 발생했습니다: {exc}"


def check_duplicate_subject(name: str, exclude_id: Optional[int] = None) -> bool:
    """Check whether a subject with the same trimmed name (case-insensitive) exists."""
    normalized = name.strip().lower()
    try:
        with get_connection() as conn:
            if exclude_id is None:
                row = conn.execute(
                    "SELECT id FROM subjects WHERE LOWER(TRIM(name)) = ? LIMIT 1;",
                    (normalized,),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT id FROM subjects WHERE LOWER(TRIM(name)) = ? AND id != ? LIMIT 1;",
                    (normalized, exclude_id),
                ).fetchone()
        return row is not None
    except sqlite3.Error:
        return False


def insert_subject(
    name: str, exam_date_val: date, total_amount: float, unit: str
) -> Tuple[bool, str]:
    """Insert a new subject into SQLite."""
    now_str = datetime.now().isoformat(timespec="seconds")
    try:
        with get_connection() as conn:
            conn.execute(
                """
                INSERT INTO subjects (name, exam_date, total_amount, unit, completed_amount, created_at, updated_at)
                VALUES (?, ?, ?, ?, 0.0, ?, ?);
                """,
                (name.strip(), exam_date_val.isoformat(), total_amount, unit, now_str, now_str),
            )
        return True, f"'{name.strip()}' 과목이 성공적으로 등록되었습니다."
    except sqlite3.Error as exc:
        return False, f"데이터 저장에 실패했습니다. 다시 저장해 주세요. ({exc})"


def update_subject(
    subject_id: int,
    name: str,
    exam_date_val: date,
    total_amount: float,
    unit: str,
) -> Tuple[bool, str]:
    """Update an existing subject's details."""
    now_str = datetime.now().isoformat(timespec="seconds")
    try:
        with get_connection() as conn:
            row = conn.execute(
                "SELECT completed_amount FROM subjects WHERE id = ?;", (subject_id,)
            ).fetchone()
            if row is None:
                return False, "수정할 과목을 찾을 수 없습니다."
            clamped_completed = min(float(row["completed_amount"]), total_amount)
            conn.execute(
                """
                UPDATE subjects
                SET name = ?, exam_date = ?, total_amount = ?, unit = ?, completed_amount = ?, updated_at = ?
                WHERE id = ?;
                """,
                (
                    name.strip(),
                    exam_date_val.isoformat(),
                    total_amount,
                    unit,
                    clamped_completed,
                    now_str,
                    subject_id,
                ),
            )
        return True, f"'{name.strip()}' 과목 정보가 수정되었습니다."
    except sqlite3.Error as exc:
        return False, f"데이터 저장에 실패했습니다. 다시 저장해 주세요. ({exc})"


def delete_subject(subject_id: int, subject_name: str) -> Tuple[bool, str]:
    """Delete a subject and its study logs."""
    try:
        with get_connection() as conn:
            conn.execute("DELETE FROM subjects WHERE id = ?;", (subject_id,))
        return True, f"'{subject_name}' 과목이 삭제되었습니다."
    except sqlite3.Error as exc:
        return False, f"과목 삭제 중 오류가 발생했습니다. 다시 시도해 주세요. ({exc})"


def save_daily_study(
    subject_id: int,
    study_date_str: str,
    planned_amount: float,
    new_today_actual: float,
    is_completed: bool,
) -> Tuple[bool, str]:
    """Save today's study log and synchronize subjects.completed_amount atomically."""
    now_str = datetime.now().isoformat(timespec="seconds")
    try:
        with get_connection() as conn:
            subj = conn.execute(
                "SELECT total_amount, completed_amount FROM subjects WHERE id = ?;",
                (subject_id,),
            ).fetchone()
            if subj is None:
                return False, "대상 과목을 찾을 수 없습니다."

            existing_log = conn.execute(
                "SELECT actual_amount FROM study_logs WHERE subject_id = ? AND study_date = ?;",
                (subject_id, study_date_str),
            ).fetchone()
            prev_today_actual = float(existing_log["actual_amount"]) if existing_log else 0.0

            total_amount = float(subj["total_amount"])
            completed_before_today = max(0.0, float(subj["completed_amount"]) - prev_today_actual)
            max_today_allowed = max(0.0, total_amount - completed_before_today)
            clamped_today_actual = min(max(0.0, new_today_actual), max_today_allowed)
            new_total_completed = min(total_amount, completed_before_today + clamped_today_actual)

            conn.execute(
                """
                INSERT INTO study_logs (subject_id, study_date, planned_amount, actual_amount, is_completed, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(subject_id, study_date) DO UPDATE SET
                    planned_amount = excluded.planned_amount,
                    actual_amount = excluded.actual_amount,
                    is_completed = excluded.is_completed,
                    updated_at = excluded.updated_at;
                """,
                (
                    subject_id,
                    study_date_str,
                    planned_amount,
                    clamped_today_actual,
                    1 if is_completed else 0,
                    now_str,
                ),
            )
            conn.execute(
                "UPDATE subjects SET completed_amount = ?, updated_at = ? WHERE id = ?;",
                (new_total_completed, now_str, subject_id),
            )
        return True, "오늘의 학습 진행 상황이 저장되었습니다."
    except sqlite3.Error as exc:
        return False, f"데이터 저장에 실패했습니다. 다시 저장해 주세요. ({exc})"


def update_total_completed(
    subject_id: int, new_completed: float, today_str: str
) -> Tuple[bool, str]:
    """Directly update total completed amount and keep today's log consistent."""
    now_str = datetime.now().isoformat(timespec="seconds")
    try:
        with get_connection() as conn:
            subj = conn.execute(
                "SELECT total_amount, completed_amount FROM subjects WHERE id = ?;",
                (subject_id,),
            ).fetchone()
            if subj is None:
                return False, "대상 과목을 찾을 수 없습니다."
            total_amount = float(subj["total_amount"])
            old_completed = float(subj["completed_amount"])
            clamped_completed = min(max(0.0, new_completed), total_amount)
            delta = clamped_completed - old_completed

            conn.execute(
                "UPDATE subjects SET completed_amount = ?, updated_at = ? WHERE id = ?;",
                (clamped_completed, now_str, subject_id),
            )

            existing_log = conn.execute(
                "SELECT actual_amount, planned_amount FROM study_logs WHERE subject_id = ? AND study_date = ?;",
                (subject_id, today_str),
            ).fetchone()
            if existing_log is not None:
                updated_today = max(0.0, float(existing_log["actual_amount"]) + delta)
                planned = float(existing_log["planned_amount"])
                done_flag = 1 if (clamped_completed >= total_amount or (planned > 0 and updated_today >= planned)) else 0
                conn.execute(
                    """
                    UPDATE study_logs
                    SET actual_amount = ?, is_completed = ?, updated_at = ?
                    WHERE subject_id = ? AND study_date = ?;
                    """,
                    (updated_today, done_flag, now_str, subject_id, today_str),
                )
        return True, "학습 진행 상황이 저장되었습니다."
    except sqlite3.Error as exc:
        return False, f"데이터 저장에 실패했습니다. 다시 저장해 주세요. ({exc})"


# ==============================================================================
# Validation & Study Plan / Priority Analysis Engine
# ==============================================================================
def validate_subject_inputs(
    name: str,
    exam_date_val: Optional[date],
    amount_raw: str,
    today_date: date,
) -> Tuple[bool, Optional[str], Optional[float]]:
    """Validate subject form inputs according to PRD Section 4.1 & 4.2."""
    if not name or not name.strip():
        return False, "과목명을 입력해 주세요.", None

    if exam_date_val is None:
        return False, "시험 날짜를 선택해야 등록할 수 있습니다.", None

    if exam_date_val < today_date:
        return False, "과거 날짜는 등록할 수 없습니다. 오늘 이후의 날짜를 선택해 주세요.", None

    amount_clean = (amount_raw or "").strip()
    if not amount_clean:
        return False, "학습 분량을 입력해 주세요.", None

    try:
        parsed_amount = float(amount_clean)
    except ValueError:
        return False, "학습 분량 입력란에는 숫자만 입력할 수 있습니다.", None

    if not math.isfinite(parsed_amount):
        return False, "학습 분량 입력란에는 숫자만 입력할 수 있습니다.", None

    if parsed_amount < 1:
        return False, "학습 분량은 1 이상의 숫자만 입력할 수 있습니다.", None

    return True, None, parsed_amount


def analyze_subject(
    subject: Dict[str, Any],
    today_log: Optional[Dict[str, Any]],
    today_date: date,
) -> Dict[str, Any]:
    """Compute remaining days, priority, daily recommended amount, and status."""
    total_amount = float(subject["total_amount"])
    completed_amount = min(total_amount, max(0.0, float(subject["completed_amount"])))
    remaining_amount = max(0.0, total_amount - completed_amount)
    unit = subject["unit"]

    has_today_log = today_log is not None
    today_actual = float(today_log["actual_amount"]) if today_log else 0.0
    today_checked = bool(today_log["is_completed"]) if today_log else False
    completed_before_today = max(0.0, completed_amount - today_actual)
    remaining_start_of_today = max(0.0, total_amount - completed_before_today)

    exam_date_val = date.fromisoformat(subject["exam_date"])
    days_left = (exam_date_val - today_date).days
    progress_pct = (completed_amount / total_amount * 100.0) if total_amount > 0 else 0.0
    unit_cap = UNIT_DAILY_CAPACITY.get(unit, 50.0)

    if remaining_amount <= 1e-6:
        status = "completed"
        priority = "완료"
        priority_rank = 4
        today_target = (
            float(today_log["planned_amount"])
            if today_log and float(today_log["planned_amount"]) > 0
            else (remaining_start_of_today / max(1, days_left) if days_left >= 0 else 0.0)
        )
        future_daily_target = 0.0
        daily_needed_display = 0.0
        burden_score = 0.0
        is_time_insufficient = False
    elif days_left < 0:
        status = "past"
        priority = "종료"
        priority_rank = 5
        today_target = 0.0
        future_daily_target = 0.0
        daily_needed_display = 0.0
        burden_score = 0.0
        is_time_insufficient = False
    elif days_left == 0:
        status = "exam_today"
        priority = "높음"
        priority_rank = 0
        today_target = remaining_start_of_today
        future_daily_target = remaining_amount
        daily_needed_display = remaining_amount
        is_time_insufficient = remaining_amount > unit_cap
        burden_score = round(100.0 + (remaining_amount / unit_cap) * 100.0, 1)
    else:
        status = "active"
        today_target = remaining_start_of_today / days_left
        if days_left > 1:
            future_daily_target = remaining_amount / (days_left - 1)
        else:
            future_daily_target = remaining_amount

        daily_needed_display = future_daily_target if has_today_log else today_target
        load_ratio = daily_needed_display / unit_cap
        burden_score = round(load_ratio * 100.0 + (20.0 / days_left), 1)
        is_time_insufficient = daily_needed_display > unit_cap

        if burden_score >= 50.0 or days_left <= 1:
            priority = "높음"
            priority_rank = 1
        elif burden_score >= 25.0 or days_left <= 3:
            priority = "보통"
            priority_rank = 2
        else:
            priority = "낮음"
            priority_rank = 3

    unfinished_today = max(0.0, today_target - today_actual)

    return {
        "id": int(subject["id"]),
        "name": subject["name"],
        "exam_date": exam_date_val,
        "exam_date_str": subject["exam_date"],
        "days_left": days_left,
        "total_amount": total_amount,
        "completed_amount": completed_amount,
        "remaining_amount": remaining_amount,
        "unit": unit,
        "progress_pct": progress_pct,
        "today_target": today_target,
        "today_actual": today_actual,
        "today_checked": today_checked,
        "has_today_log": has_today_log,
        "unfinished_today": unfinished_today,
        "future_daily_target": future_daily_target,
        "daily_needed_display": daily_needed_display,
        "burden_score": burden_score,
        "priority": priority,
        "priority_rank": priority_rank,
        "status": status,
        "is_time_insufficient": is_time_insufficient,
        "remaining_start_of_today": remaining_start_of_today,
    }


def load_analyzed_subjects() -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """Load all subjects and today's logs, returning sorted priority analysis items."""
    today_date = today_local()
    subjects, err1 = fetch_subjects()
    if err1:
        return [], err1
    logs, err2 = fetch_logs_for_date(today_date.isoformat())
    if err2:
        return [], err2

    analyzed = [
        analyze_subject(subj, logs.get(int(subj["id"])), today_date)
        for subj in subjects
    ]
    # Sort: highest priority / highest burden / fewest days left first
    analyzed.sort(
        key=lambda x: (
            x["priority_rank"],
            -x["burden_score"],
            x["days_left"],
            x["name"],
        )
    )
    return analyzed, None


def format_d_day(days_left: int) -> str:
    """Human-readable D-Day label."""
    if days_left == 0:
        return "D-Day (0일)"
    if days_left > 0:
        return f"D-{days_left} ({days_left}일 남음)"
    return f"시험 종료 ({abs(days_left)}일 경과)"


def priority_badge_html(priority: str, status: str) -> str:
    """Return colored HTML pill badge for priority/status."""
    if status == "exam_today":
        return '<span class="sp-badge sp-badge-today">🔥 당일 시험 · 높음</span>'
    if status == "completed":
        return '<span class="sp-badge sp-badge-done">✅ 학습 완료</span>'
    if status == "past":
        return '<span class="sp-badge sp-badge-past">종료</span>'
    if priority == "높음":
        return '<span class="sp-badge sp-badge-high">🔴 높음</span>'
    if priority == "보통":
        return '<span class="sp-badge sp-badge-mid">🟡 보통</span>'
    return '<span class="sp-badge sp-badge-low">🟢 낮음</span>'


# ==============================================================================
# UI Styling
# ==============================================================================
def inject_custom_css() -> None:
    """Inject clean styling for cards, badges, and layout."""
    st.markdown(
        """
        <style>
        .sp-hero {
            background: linear-gradient(135deg, #1E3A8A 0%, #2563EB 60%, #3B82F6 100%);
            color: #FFFFFF;
            padding: 1.4rem 1.8rem;
            border-radius: 14px;
            margin-bottom: 1.2rem;
            box-shadow: 0 4px 14px rgba(37, 99, 235, 0.18);
        }
        .sp-hero h1 {
            margin: 0;
            font-size: 1.9rem;
            font-weight: 800;
            letter-spacing: -0.02em;
            color: #FFFFFF;
        }
        .sp-hero p {
            margin: 0.35rem 0 0 0;
            font-size: 0.96rem;
            opacity: 0.92;
            color: #EFF6FF;
        }
        .sp-top-pick {
            background: linear-gradient(135deg, #FEF2F2 0%, #FFF7ED 100%);
            border-left: 6px solid #DC2626;
            padding: 1.1rem 1.3rem;
            border-radius: 10px;
            margin-bottom: 1rem;
        }
        .sp-exam-today-box {
            background: #FFF1F2;
            border: 1px solid #FECDD3;
            border-left: 6px solid #E11D48;
            padding: 1rem 1.2rem;
            border-radius: 10px;
            margin-bottom: 0.9rem;
        }
        .sp-badge {
            display: inline-block;
            padding: 0.2rem 0.65rem;
            border-radius: 999px;
            font-size: 0.8rem;
            font-weight: 700;
        }
        .sp-badge-high { background: #FEE2E2; color: #B91C1C; }
        .sp-badge-mid  { background: #FEF3C7; color: #B45309; }
        .sp-badge-low  { background: #D1FAE5; color: #047857; }
        .sp-badge-today { background: #FFE4E6; color: #BE123C; border: 1px solid #FDA4AF; }
        .sp-badge-done { background: #DBEAFE; color: #1D4ED8; }
        .sp-badge-past { background: #E5E7EB; color: #4B5563; }
        .sp-card {
            background: #FFFFFF;
            border: 1px solid #E5E7EB;
            border-radius: 12px;
            padding: 1rem 1.2rem;
            margin-bottom: 0.8rem;
        }
        </style>
        """,
        unsafe_allow_html=True,
    )


# ==============================================================================
# Screen 1: 메인 대시보드 화면
# ==============================================================================
def render_dashboard(items: List[Dict[str, Any]]) -> None:
    st.markdown(
        f"""
        <div class="sp-hero">
            <h1>📚 {APP_TITLE}</h1>
            <p>{APP_SUBTITLE} · 오늘 날짜: {today_local().strftime("%Y년 %m월 %d일")}</p>
        </div>
        """,
        unsafe_allow_html=True,
    )

    # Action bar with button to navigate to Subject & Exam Registration screen
    col_act1, col_act2, col_act3 = st.columns([1.2, 1.2, 1.2])
    with col_act1:
        if st.button("📝 시험 일정 등록하러 가기", type="primary", use_container_width=True):
            set_page("과목 및 시험 일정 입력")
            st.rerun()
    with col_act2:
        if st.button("📅 오늘의 학습 계획 보기", use_container_width=True):
            set_page("하루 학습 계획")
            st.rerun()
    with col_act3:
        if st.button("📊 학습 우선순위 분석 보기", use_container_width=True):
            set_page("학습 우선순위 분석")
            st.rerun()

    st.divider()

    if not items:
        st.info("등록된 시험 과목이 없습니다. 먼저 과목명, 시험 날짜, 학습 분량을 등록해 주세요.")
        return

    # KPI Summary
    total_subjects = len(items)
    upcoming = [x for x in items if x["days_left"] >= 0]
    closest = min(upcoming, key=lambda x: (x["days_left"], x["priority_rank"])) if upcoming else None

    overall_pct = sum(x["progress_pct"] for x in items) / total_subjects
    today_study_items = [x for x in items if x["status"] in ("exam_today", "active")]

    m1, m2, m3, m4 = st.columns(4)
    m1.metric("등록된 전체 시험 과목", f"{total_subjects}과목")
    if closest:
        m2.metric(
            "가장 가까운 시험",
            f"{closest['name']}",
            delta=f"{closest['exam_date'].strftime('%m/%d')} · {format_d_day(closest['days_left'])}",
            delta_color="off",
        )
    else:
        m2.metric("가장 가까운 시험", "예정된 시험 없음")
    m3.metric("전체 평균 학습 진행률", f"{overall_pct:.1f}%")
    m4.metric("오늘 공부할 과목", f"{len(today_study_items)}과목")

    st.subheader("📌 전체 학습 진행률")
    st.progress(min(1.0, max(0.0, overall_pct / 100.0)), text=f"전체 과목 평균 진행률: {overall_pct:.1f}%")

    # Subject progress overview bar chart
    chart_labels = build_chart_labels(items)
    chart_df = pd.DataFrame(
        [
            {
                "과목명": chart_labels[x["id"]],
                "진행률(%)": round(x["progress_pct"], 1),
                "상태": x["priority"],
            }
            for x in items
        ]
    )
    bar_chart = (
        alt.Chart(chart_df)
        .mark_bar(cornerRadiusTopRight=6, cornerRadiusBottomRight=6)
        .encode(
            x=alt.X("진행률(%):Q", scale=alt.Scale(domain=[0, 100]), title="학습 진행률 (%)"),
            y=alt.Y("과목명:N", sort="-x", title=""),
            color=alt.Color("진행률(%):Q", scale=alt.Scale(scheme="blues"), legend=None),
            tooltip=["과목명", "진행률(%)", "상태"],
        )
        .properties(height=max(140, 42 * len(items)))
    )
    st.altair_chart(bar_chart, use_container_width=True)

    # Today's Study Summary
    st.subheader("🗓️ 오늘 공부해야 할 과목과 권장 학습량 요약")
    if not today_study_items:
        st.success("🎉 현재 등록된 과목의 남은 학습을 모두 완료했습니다! 추가 학습이 필요하지 않습니다.")
    else:
        top_subject = today_study_items[0]
        st.markdown(
            f"""
            <div class="sp-top-pick">
                <strong>🥇 가장 먼저 공부해야 할 과목: {top_subject['name']}</strong>
                &nbsp;{priority_badge_html(top_subject['priority'], top_subject['status'])}<br/>
                <span style="color:#374151;font-size:0.93rem;">
                    시험일까지 <strong>{top_subject['days_left']}일</strong> 남음 ·
                    남은 분량 <strong>{fmt_num(top_subject['remaining_amount'])}{top_subject['unit']}</strong> ·
                    오늘 권장 학습량 <strong>{fmt_num(top_subject['today_target'])}{top_subject['unit']}</strong>
                </span>
            </div>
            """,
            unsafe_allow_html=True,
        )

        summary_rows = []
        for idx, x in enumerate(today_study_items, start=1):
            note = "당일 시험 집중 복습" if x["status"] == "exam_today" else (
                "완료 체크됨" if x["today_checked"] else "학습 예정"
            )
            summary_rows.append(
                {
                    "추천 순서": f"{idx}순위",
                    "과목명": x["name"],
                    "우선순위": x["priority"],
                    "남은 기간": f"{x['days_left']}일",
                    "오늘 권장 학습량": f"{fmt_num(x['today_target'])} {x['unit']}",
                    "오늘 실제 학습": f"{fmt_num(x['today_actual'])} {x['unit']}",
                    "진행률": f"{x['progress_pct']:.1f}%",
                    "상태": note,
                }
            )
        st.dataframe(pd.DataFrame(summary_rows), use_container_width=True, hide_index=True)


# ==============================================================================
# Screen 2: 과목 및 시험 일정 입력 화면
# ==============================================================================
def render_subject_management(items: List[Dict[str, Any]]) -> None:
    st.header("📝 과목 및 시험 일정 입력")
    st.caption("시험 과목, 시험 날짜, 전체 학습 분량과 단위를 등록하고 수정·삭제할 수 있습니다.")

    today_date = today_local()

    # Handle pending duplicate confirmation state
    if "pending_duplicate" not in st.session_state:
        st.session_state["pending_duplicate"] = None
    if "editing_subject_id" not in st.session_state:
        st.session_state["editing_subject_id"] = None
    if "confirm_delete_id" not in st.session_state:
        st.session_state["confirm_delete_id"] = None
    if "add_form_ver" not in st.session_state:
        st.session_state["add_form_ver"] = 0

    fver = st.session_state["add_form_ver"]

    with st.container(border=True):
        st.subheader("➕ 새 과목 등록")
        with st.form(f"add_subject_form_{fver}", clear_on_submit=False):
            c1, c2 = st.columns([1.4, 1.0])
            with c1:
                subject_name = st.text_input(
                    "과목명",
                    placeholder="예: 영어, 경영학, 자료구조",
                    key=f"new_subject_name_{fver}",
                )
                amount_raw = st.text_input(
                    "전체 공부 분량",
                    placeholder="1 이상의 숫자 입력 (예: 90)",
                    key=f"new_subject_amount_{fver}",
                )
            with c2:
                exam_date_val = st.date_input(
                    "시험 날짜",
                    value=None,
                    format="YYYY-MM-DD",
                    key=f"new_subject_exam_date_{fver}",
                )
                unit_val = st.selectbox(
                    "학습 분량 단위",
                    options=UNITS,
                    index=0,
                    key=f"new_subject_unit_{fver}",
                )

            b1, b2 = st.columns(2)
            with b1:
                add_clicked = st.form_submit_button("과목 추가", type="primary", use_container_width=True)
            with b2:
                save_clicked = st.form_submit_button("입력 정보 저장", use_container_width=True)

        if add_clicked or save_clicked:
            ok, err_msg, parsed_amount = validate_subject_inputs(
                subject_name, exam_date_val, amount_raw, today_date
            )
            if not ok:
                st.session_state["pending_duplicate"] = None
                st.error(err_msg)
            elif check_duplicate_subject(subject_name):
                st.session_state["pending_duplicate"] = {
                    "name": subject_name.strip(),
                    "exam_date": exam_date_val,
                    "total_amount": parsed_amount,
                    "unit": unit_val,
                }
            else:
                st.session_state["pending_duplicate"] = None
                saved, msg = insert_subject(subject_name, exam_date_val, parsed_amount, unit_val)
                if saved:
                    st.session_state["add_form_ver"] += 1
                    set_flash("success", msg)
                    st.rerun()
                else:
                    st.error(msg)

        # Duplicate confirmation prompt (PRD Section 4.2)
        pending = st.session_state.get("pending_duplicate")
        if pending is not None:
            st.warning(
                f"이미 '{pending['name']}' 과목이 등록되어 있습니다. 동일한 이름의 과목을 중복으로 등록하시겠습니까?"
            )
            d1, d2 = st.columns(2)
            with d1:
                if st.button("네, 중복 등록합니다", type="primary", use_container_width=True):
                    saved, msg = insert_subject(
                        pending["name"],
                        pending["exam_date"],
                        pending["total_amount"],
                        pending["unit"],
                    )
                    st.session_state["pending_duplicate"] = None
                    if saved:
                        st.session_state["add_form_ver"] += 1
                        set_flash("success", msg)
                        st.rerun()
                    else:
                        st.error(msg)
            with d2:
                if st.button("취소", use_container_width=True):
                    st.session_state["pending_duplicate"] = None
                    set_flash("info", "중복 과목 등록을 취소했습니다.")
                    st.rerun()

    st.divider()
    st.subheader("📋 등록된 과목 목록")

    if not items:
        st.info("기존에 저장된 학습 정보가 없습니다. 위 양식에서 새로운 과목을 등록해 주세요.")
        return

    for item in items:
        sid = item["id"]
        with st.container(border=True):
            col_info, col_edit, col_del = st.columns([3.5, 0.7, 0.7])
            with col_info:
                d_label = format_d_day(item["days_left"])
                st.markdown(
                    f"**{item['name']}** &nbsp; {priority_badge_html(item['priority'], item['status'])}",
                    unsafe_allow_html=True,
                )
                st.write(
                    f"📅 시험 날짜: **{item['exam_date_str']}** ({d_label}) · "
                    f"📖 전체 분량: **{fmt_num(item['total_amount'])} {item['unit']}** · "
                    f"✅ 완료: **{fmt_num(item['completed_amount'])} {item['unit']}** ({item['progress_pct']:.1f}%)"
                )
            with col_edit:
                if st.button("수정", key=f"btn_edit_{sid}", use_container_width=True):
                    st.session_state["editing_subject_id"] = (
                        None if st.session_state["editing_subject_id"] == sid else sid
                    )
                    st.session_state["confirm_delete_id"] = None
                    st.rerun()
            with col_del:
                if st.button("삭제", key=f"btn_del_{sid}", use_container_width=True):
                    st.session_state["confirm_delete_id"] = sid
                    st.session_state["editing_subject_id"] = None
                    st.rerun()

            # Delete confirmation dialog (PRD Section 4.4)
            if st.session_state.get("confirm_delete_id") == sid:
                st.warning(
                    f"⚠️ 정말로 '{item['name']}' 과목을 삭제하시겠습니까? 삭제하면 해당 과목의 학습 기록도 함께 삭제됩니다."
                )
                cd1, cd2 = st.columns(2)
                with cd1:
                    if st.button("삭제 확인", key=f"confirm_del_yes_{sid}", type="primary", use_container_width=True):
                        ok, msg = delete_subject(sid, item["name"])
                        st.session_state["confirm_delete_id"] = None
                        clear_subject_widget_keys(sid)
                        if ok:
                            set_flash("success", msg)
                            st.rerun()
                        else:
                            st.error(msg)
                with cd2:
                    if st.button("취소", key=f"confirm_del_no_{sid}", use_container_width=True):
                        st.session_state["confirm_delete_id"] = None
                        st.rerun()

            # Edit form (PRD Section 2.1 & 3.2)
            if st.session_state.get("editing_subject_id") == sid:
                st.markdown("---")
                with st.form(f"edit_form_{sid}"):
                    ec1, ec2 = st.columns(2)
                    with ec1:
                        edit_name = st.text_input("과목명", value=item["name"], key=f"ename_{sid}")
                        edit_amount_raw = st.text_input(
                            "전체 공부 분량",
                            value=fmt_num(item["total_amount"]),
                            key=f"eamt_{sid}",
                        )
                    with ec2:
                        edit_date = st.date_input(
                            "시험 날짜",
                            value=item["exam_date"],
                            format="YYYY-MM-DD",
                            key=f"edate_{sid}",
                        )
                        unit_idx = UNITS.index(item["unit"]) if item["unit"] in UNITS else 0
                        edit_unit = st.selectbox(
                            "학습 분량 단위",
                            options=UNITS,
                            index=unit_idx,
                            key=f"eunit_{sid}",
                        )
                    es1, es2 = st.columns(2)
                    with es1:
                        save_edit = st.form_submit_button("수정 내용 저장", type="primary", use_container_width=True)
                    with es2:
                        cancel_edit = st.form_submit_button("취소", use_container_width=True)

                if cancel_edit:
                    st.session_state["editing_subject_id"] = None
                    st.rerun()
                if save_edit:
                    ok, err_msg, parsed_amt = validate_subject_inputs(
                        edit_name, edit_date, edit_amount_raw, today_date
                    )
                    if not ok:
                        st.error(err_msg)
                    else:
                        is_dup = check_duplicate_subject(edit_name, exclude_id=sid)
                        updated, msg = update_subject(sid, edit_name, edit_date, parsed_amt, edit_unit)
                        if updated:
                            st.session_state["editing_subject_id"] = None
                            clear_subject_widget_keys(sid)
                            if is_dup:
                                set_flash(
                                    "warning",
                                    f"{msg} (안내: 동일한 이름 '{edit_name.strip()}'의 다른 과목이 이미 존재합니다.)",
                                )
                            else:
                                set_flash("success", msg)
                            st.rerun()
                        else:
                            st.error(msg)


# ==============================================================================
# Screen 3: 학습 우선순위 분석 화면
# ==============================================================================
def render_priority_analysis(items: List[Dict[str, Any]]) -> None:
    st.header("📊 학습 우선순위 분석")
    st.caption("시험일까지 남은 기간과 남은 학습 분량을 함께 분석해 과목별 우선순위(높음/보통/낮음)를 자동으로 결정합니다.")

    if not items:
        st.warning("등록된 과목이 없어 학습 우선순위를 분석할 수 없습니다. 먼저 과목과 시험 일정을 등록해 주세요.")
        if st.button("📝 과목 및 시험 일정 등록하러 가기", type="primary"):
            set_page("과목 및 시험 일정 입력")
            st.rerun()
        return

    active_items = [x for x in items if x["status"] in ("exam_today", "active")]
    exam_today_items = [x for x in items if x["status"] == "exam_today"]
    insufficient_items = [x for x in active_items if x["is_time_insufficient"]]

    # Special notice for Exam Today subjects (PRD Section 4.3)
    for ex in exam_today_items:
        st.markdown(
            f"""
            <div class="sp-exam-today-box">
                <strong>🔥 당일 시험 과목 안내: {ex['name']} (남은 기간: 0일)</strong><br/>
                오늘이 시험일입니다! 남은 학습량 <strong>{fmt_num(ex['remaining_amount'])} {ex['unit']}</strong>을(를)
                시험 직전 핵심 개념·기출 위주로 최우선 마무리하세요.
            </div>
            """,
            unsafe_allow_html=True,
        )

    # Warning for time-insufficient subjects (PRD Section 4.3)
    if insufficient_items:
        names = ", ".join(
            f"{x['name']}(하루 {fmt_num(x['daily_needed_display'])}{x['unit']})"
            for x in insufficient_items
        )
        st.warning(
            f"⏰ **기간 부족 경고**: 다음 과목은 남은 학습량에 비해 시험일까지 기간이 부족하여 "
            f"현실적으로 모든 분량을 완료하기 어렵습니다. 하루 권장 학습량을 참고해 핵심 범위 위주로 집중하세요.\n\n"
            f"- 대상 과목: {names}"
        )

    # Top priority subject callout (PRD Section 2.2 & 3.3)
    if active_items:
        top = active_items[0]
        st.markdown(
            f"""
            <div class="sp-top-pick">
                <strong>🥇 가장 먼저 공부해야 할 과목: {top['name']}</strong>
                &nbsp;{priority_badge_html(top['priority'], top['status'])}<br/>
                <span style="color:#374151;">
                    남은 날짜 <strong>{top['days_left']}일</strong> ·
                    전체 <strong>{fmt_num(top['total_amount'])}{top['unit']}</strong> 중
                    남은 분량 <strong>{fmt_num(top['remaining_amount'])}{top['unit']}</strong> ·
                    하루 권장 학습량 <strong>{fmt_num(top['today_target'])}{top['unit']}/일</strong>
                </span>
            </div>
            """,
            unsafe_allow_html=True,
        )
    else:
        st.success("🎉 모든 과목의 학습량이 100% 완료되어 추가 학습이 필요하지 않습니다!")

    # Priority Table (sorted with highest priority at the top)
    st.subheader("📋 과목별 우선순위 및 학습 부담 분석")
    table_rows = []
    for idx, x in enumerate(items, start=1):
        if x["status"] == "completed":
            daily_str = "0 (추가 학습 불필요)"
        elif x["status"] == "past":
            daily_str = "-"
        else:
            daily_str = f"{fmt_num(x['daily_needed_display'])} {x['unit']}/일"

        table_rows.append(
            {
                "우선 순위 순서": idx,
                "과목명": x["name"],
                "우선순위": x["priority"],
                "시험일": x["exam_date_str"],
                "남은 날짜": f"{x['days_left']}일" if x["days_left"] >= 0 else "시험 종료",
                "전체 학습 분량": f"{fmt_num(x['total_amount'])} {x['unit']}",
                "남은 학습 분량": f"{fmt_num(x['remaining_amount'])} {x['unit']}",
                "하루 권장 학습량": daily_str,
                "학습 부담 지수": x["burden_score"],
            }
        )
    st.dataframe(pd.DataFrame(table_rows), use_container_width=True, hide_index=True)

    # Study Burden Comparison Chart (PRD Section 3.3)
    st.subheader("📈 과목별 학습 부담 비교 그래프")
    chart_source = [x for x in items if x["status"] in ("exam_today", "active")]
    if chart_source:
        chart_labels = build_chart_labels(chart_source)
        burden_df = pd.DataFrame(
            [
                {
                    "과목명": chart_labels[x["id"]],
                    "학습 부담 지수": x["burden_score"],
                    "우선순위": x["priority"],
                    "하루 권장량": f"{fmt_num(x['daily_needed_display'])} {x['unit']}",
                    "남은 날짜": f"{x['days_left']}일",
                }
                for x in chart_source
            ]
        )
        color_scale = alt.Scale(
            domain=["높음", "보통", "낮음"],
            range=["#EF4444", "#F59E0B", "#10B981"],
        )
        burden_chart = (
            alt.Chart(burden_df)
            .mark_bar(cornerRadiusTopRight=6, cornerRadiusBottomRight=6)
            .encode(
                x=alt.X("학습 부담 지수:Q", title="학습 부담 지수 (남은 기간·분량 종합)"),
                y=alt.Y("과목명:N", sort="-x", title=""),
                color=alt.Color("우선순위:N", scale=color_scale, title="우선순위"),
                tooltip=["과목명", "우선순위", "남은 날짜", "하루 권장량", "학습 부담 지수"],
            )
            .properties(height=max(160, 48 * len(chart_source)))
        )
        st.altair_chart(burden_chart, use_container_width=True)
    else:
        st.info("진행 중인 과목이 없어 학습 부담 그래프를 표시할 항목이 없습니다.")


# ==============================================================================
# Screen 4: 하루 학습 계획 화면
# ==============================================================================
def render_daily_plan(items: List[Dict[str, Any]]) -> None:
    today_date = today_local()
    today_str = today_date.isoformat()

    st.header("📅 하루 학습 계획")
    st.subheader(f"오늘 날짜: {today_date.strftime('%Y년 %m월 %d일 (%a)')}")
    st.caption("우선순위가 높은 과목 순서대로 오늘의 학습 계획을 생성합니다. 실제 공부한 분량을 저장하면 진행률과 이후 계획이 자동 재계산됩니다.")

    if not items:
        st.warning("등록된 과목이 없어 하루 학습 계획을 생성할 수 없습니다. 먼저 과목과 시험 일정을 등록해 주세요.")
        if st.button("📝 과목 및 시험 일정 등록하러 가기", type="primary"):
            set_page("과목 및 시험 일정 입력")
            st.rerun()
        return

    active_or_today = [x for x in items if x["status"] in ("exam_today", "active")]
    completed_items = [x for x in items if x["status"] == "completed"]
    past_items = [x for x in items if x["status"] == "past"]

    # Today's overview metrics
    done_today_cnt = sum(
        1 for x in items if x["status"] == "completed" or x["today_checked"]
    )
    st.info(
        f"📌 오늘 학습 대상 과목: **{len(active_or_today)}과목** · "
        f"완료 체크/학습 완료: **{done_today_cnt}과목** (우선순위 높은 순 정렬)"
    )

    if active_or_today:
        for idx, x in enumerate(active_or_today, start=1):
            sid = x["id"]
            with st.container(border=True):
                h_col1, h_col2 = st.columns([3, 1])
                with h_col1:
                    st.markdown(
                        f"### {idx}. {x['name']} &nbsp; {priority_badge_html(x['priority'], x['status'])}",
                        unsafe_allow_html=True,
                    )
                with h_col2:
                    st.markdown(
                        f"<div style='text-align:right;padding-top:0.5rem;font-weight:700;'>{format_d_day(x['days_left'])}</div>",
                        unsafe_allow_html=True,
                    )

                if x["status"] == "exam_today":
                    st.error(
                        f"🔥 **당일 시험 과목 (남은 기간: 0일)**: 오늘 시험이 예정되어 있습니다. "
                        f"남은 {fmt_num(x['remaining_amount'])}{x['unit']} 중 핵심 부분 위주로 최종 점검하세요!"
                    )
                elif x["is_time_insufficient"]:
                    st.warning(
                        f"⏰ 남은 분량({fmt_num(x['remaining_amount'])}{x['unit']})에 비해 시험일까지 기간({x['days_left']}일)이 부족해 "
                        f"현실적으로 전체 완료가 어려울 수 있습니다. 오늘 권장 학습량(**{fmt_num(x['today_target'])}{x['unit']}**)을 기준으로 핵심부터 학습하세요."
                    )

                c1, c2, c3 = st.columns(3)
                c1.metric("오늘 권장 학습량", f"{fmt_num(x['today_target'])} {x['unit']}")
                c2.metric("오늘 실제 공부한 분량", f"{fmt_num(x['today_actual'])} {x['unit']}")
                c3.metric("누적 진행률", f"{x['progress_pct']:.1f}%")

                # Recalculation notice if user logged less than today's target
                if x["has_today_log"] and x["unfinished_today"] > 1e-6 and x["remaining_amount"] > 1e-6:
                    if x["days_left"] > 1:
                        st.info(
                            f"🔄 **미완료 학습량 반영 재계산**: 오늘 계획 중 **{fmt_num(x['unfinished_today'])}{x['unit']}**이(가) 남았습니다. "
                            f"남은 {x['days_left'] - 1}일 동안 하루 권장 학습량이 **{fmt_num(x['future_daily_target'])}{x['unit']}/일**로 자동 조정되었습니다."
                        )
                    elif x["days_left"] == 1:
                        st.info(
                            f"🔄 **미완료 학습량 알림**: 내일이 시험일입니다. 남은 **{fmt_num(x['remaining_amount'])}{x['unit']}**을(를) 오늘 안에 마무리하는 것을 권장합니다."
                        )

                # Interactive completion checkbox & actual studied amount form
                clamp_number_state(f"act_{sid}", 0.0, float(x["remaining_start_of_today"]))
                with st.form(f"daily_plan_form_{sid}"):
                    fc1, fc2, fc3 = st.columns([1.1, 1.5, 1.0])
                    with fc1:
                        checked = st.checkbox(
                            "오늘 학습 완료",
                            value=x["today_checked"],
                            key=f"chk_{sid}",
                        )
                    with fc2:
                        default_actual = (
                            x["today_actual"]
                            if x["has_today_log"]
                            else round(x["today_target"], 1)
                        )
                        actual_input = st.number_input(
                            f"실제 공부한 분량 ({x['unit']})",
                            min_value=0.0,
                            max_value=float(x["remaining_start_of_today"]),
                            value=float(min(default_actual, x["remaining_start_of_today"])),
                            step=1.0,
                            key=f"act_{sid}",
                        )
                    with fc3:
                        st.markdown("<div style='height: 1.65rem;'></div>", unsafe_allow_html=True)
                        saved_btn = st.form_submit_button("저장 및 반영", type="primary", use_container_width=True)

                if saved_btn:
                    final_actual = float(actual_input)
                    # If checkbox is checked and user entered 0, apply today's recommended target
                    if checked and final_actual <= 0:
                        final_actual = min(x["remaining_start_of_today"], x["today_target"])
                    ok, msg = save_daily_study(
                        subject_id=sid,
                        study_date_str=today_str,
                        planned_amount=x["today_target"],
                        new_today_actual=final_actual,
                        is_completed=checked,
                    )
                    if ok:
                        clear_subject_widget_keys(sid)
                        set_flash("success", msg)
                        st.rerun()
                    else:
                        st.error(msg)

    if completed_items:
        st.subheader("✅ 학습 완료 과목")
        for x in completed_items:
            with st.container(border=True):
                st.markdown(
                    f"**{x['name']}** &nbsp; {priority_badge_html(x['priority'], x['status'])} · "
                    f"전체 {fmt_num(x['total_amount'])}{x['unit']} 중 **{fmt_num(x['completed_amount'])}{x['unit']} 완료 (100%)**",
                    unsafe_allow_html=True,
                )
                st.caption("모든 학습량을 완료했습니다. 추가 학습이 필요하지 않습니다.")

    if past_items:
        st.subheader("📁 시험 종료 과목")
        for x in past_items:
            st.caption(f"- {x['name']} ({x['exam_date_str']} 시험 종료 · 진행률 {x['progress_pct']:.1f}%)")


# ==============================================================================
# Screen 5: 학습 진행 상황 화면
# ==============================================================================
def render_progress_tracking(items: List[Dict[str, Any]]) -> None:
    st.header("📈 학습 진행 상황")
    st.caption("과목별 전체 학습량, 완료한 학습량, 남은 학습량, 진행률 및 목표 대비 실제 학습량을 확인합니다.")

    if not items:
        st.warning("기존에 저장된 학습 정보가 없습니다. 먼저 새로운 과목을 등록해 주세요.")
        if st.button("📝 과목 및 시험 일정 등록하러 가기", type="primary"):
            set_page("과목 및 시험 일정 입력")
            st.rerun()
        return

    today_str = today_local().isoformat()
    total_subjects = len(items)
    completed_subjects = sum(1 for x in items if x["status"] == "completed")
    avg_progress = sum(x["progress_pct"] for x in items) / total_subjects

    k1, k2, k3 = st.columns(3)
    k1.metric("전체 등록 과목", f"{total_subjects}과목")
    k2.metric("학습 완료 과목", f"{completed_subjects}과목")
    k3.metric("평균 학습 진행률", f"{avg_progress:.1f}%")

    st.divider()
    st.subheader("📚 과목별 학습 현황 및 진행률")

    for x in items:
        sid = x["id"]
        with st.container(border=True):
            c1, c2 = st.columns([3, 1])
            with c1:
                st.markdown(
                    f"**{x['name']}** &nbsp; {priority_badge_html(x['priority'], x['status'])} · {format_d_day(x['days_left'])}",
                    unsafe_allow_html=True,
                )
            with c2:
                st.markdown(
                    f"<div style='text-align:right;font-weight:700;font-size:1.05rem;'>{x['progress_pct']:.1f}%</div>",
                    unsafe_allow_html=True,
                )

            st.progress(min(1.0, max(0.0, x["progress_pct"] / 100.0)))

            m1, m2, m3, m4 = st.columns(4)
            m1.metric("전체 학습량", f"{fmt_num(x['total_amount'])} {x['unit']}")
            m2.metric("완료한 학습량", f"{fmt_num(x['completed_amount'])} {x['unit']}")
            m3.metric("남은 학습량", f"{fmt_num(x['remaining_amount'])} {x['unit']}")
            m4.metric("오늘 목표 대비 실제", f"{fmt_num(x['today_actual'])} / {fmt_num(x['today_target'])} {x['unit']}")

            if x["status"] == "completed":
                st.success("모든 학습량을 완료하여 추가 학습이 필요하지 않습니다.")

            with st.expander("✏️ 누적 완료 학습량 직접 수정"):
                clamp_number_state(f"p_comp_{sid}", 0.0, float(x["total_amount"]))
                with st.form(f"progress_edit_{sid}"):
                    pcol1, pcol2 = st.columns([2, 1])
                    with pcol1:
                        new_comp = st.number_input(
                            f"누적 완료한 학습량 ({x['unit']})",
                            min_value=0.0,
                            max_value=float(x["total_amount"]),
                            value=float(x["completed_amount"]),
                            step=1.0,
                            key=f"p_comp_{sid}",
                        )
                    with pcol2:
                        st.markdown("<div style='height: 1.65rem;'></div>", unsafe_allow_html=True)
                        p_save = st.form_submit_button("진행률 업데이트", use_container_width=True)
                if p_save:
                    ok, msg = update_total_completed(sid, float(new_comp), today_str)
                    if ok:
                        clear_subject_widget_keys(sid)
                        set_flash("success", msg)
                        st.rerun()
                    else:
                        st.error(msg)

    st.divider()
    st.subheader("📊 전체 과목 학습 진행률 그래프")
    chart_labels = build_chart_labels(items)
    prog_df = pd.DataFrame(
        [
            {
                "과목명": chart_labels[x["id"]],
                "진행률(%)": round(x["progress_pct"], 1),
            }
            for x in items
        ]
    )
    prog_chart = (
        alt.Chart(prog_df)
        .mark_bar(cornerRadiusTopLeft=6, cornerRadiusTopRight=6, color="#2563EB")
        .encode(
            x=alt.X("과목명:N", sort=None, title="과목명"),
            y=alt.Y("진행률(%):Q", scale=alt.Scale(domain=[0, 100]), title="진행률 (%)"),
            tooltip=["과목명", "진행률(%)"],
        )
        .properties(height=280)
    )
    st.altair_chart(prog_chart, use_container_width=True)

    st.subheader("🎯 목표 학습량과 실제 학습량 비교")
    compare_mode = st.radio(
        "비교 기준 선택",
        options=["전체 목표 학습량 vs 누적 실제 학습량", "오늘 목표 권장량 vs 오늘 실제 학습량"],
        horizontal=True,
    )

    compare_records = []
    for x in items:
        if compare_mode == "전체 목표 학습량 vs 누적 실제 학습량":
            target_v = x["total_amount"]
            actual_v = x["completed_amount"]
            labels = ("목표 학습량", "실제 학습량")
        else:
            target_v = round(x["today_target"], 1)
            actual_v = round(x["today_actual"], 1)
            labels = ("오늘 목표 학습량", "오늘 실제 학습량")

        compare_records.append(
            {"과목명": chart_labels[x["id"]], "구분": labels[0], "분량": target_v, "단위": x["unit"]}
        )
        compare_records.append(
            {"과목명": chart_labels[x["id"]], "구분": labels[1], "분량": actual_v, "단위": x["unit"]}
        )

    cmp_df = pd.DataFrame(compare_records)
    cmp_chart = (
        alt.Chart(cmp_df)
        .mark_bar(cornerRadiusTopLeft=4, cornerRadiusTopRight=4)
        .encode(
            x=alt.X("과목명:N", title="과목명"),
            xOffset="구분:N",
            y=alt.Y("분량:Q", title="학습 분량"),
            color=alt.Color(
                "구분:N",
                scale=alt.Scale(range=["#94A3B8", "#10B981"]),
                title="구분",
            ),
            tooltip=["과목명", "구분", "분량", "단위"],
        )
        .properties(height=300)
    )
    st.altair_chart(cmp_chart, use_container_width=True)

    summary_cmp_rows = [
        {
            "과목명": x["name"],
            "전체 목표 학습량": f"{fmt_num(x['total_amount'])} {x['unit']}",
            "누적 실제 학습량": f"{fmt_num(x['completed_amount'])} {x['unit']}",
            "남은 학습량": f"{fmt_num(x['remaining_amount'])} {x['unit']}",
            "오늘 목표": f"{fmt_num(x['today_target'])} {x['unit']}",
            "오늘 실제": f"{fmt_num(x['today_actual'])} {x['unit']}",
            "달성률": f"{x['progress_pct']:.1f}%",
        }
        for x in items
    ]
    st.dataframe(pd.DataFrame(summary_cmp_rows), use_container_width=True, hide_index=True)


# ==============================================================================
# Application Entry Point
# ==============================================================================
def main() -> None:
    st.set_page_config(
        page_title=f"{APP_TITLE} | 스터디 플래너",
        page_icon="📚",
        layout="wide",
        initial_sidebar_state="expanded",
    )
    inject_custom_css()

    ok, db_err = init_db()
    if not ok:
        st.error(db_err)
        st.stop()

    if "current_page" not in st.session_state:
        st.session_state["current_page"] = PAGES[0][0]

    items, load_err = load_analyzed_subjects()
    if load_err:
        st.error(load_err)

    # Sidebar Navigation
    with st.sidebar:
        st.title(f"📚 {APP_TITLE}")
        st.caption(f"오늘: {today_local().strftime('%Y-%m-%d')}")
        st.divider()

        for page_name, icon in PAGES:
            is_active = st.session_state["current_page"] == page_name
            if st.button(
                f"{icon} {page_name}",
                key=f"nav_{page_name}",
                type="primary" if is_active else "secondary",
                use_container_width=True,
            ):
                set_page(page_name)
                st.rerun()

        st.divider()
        if items:
            avg_p = sum(x["progress_pct"] for x in items) / len(items)
            st.metric("등록 과목 수", f"{len(items)}과목")
            st.progress(min(1.0, max(0.0, avg_p / 100.0)), text=f"전체 진행률 {avg_p:.1f}%")
        else:
            st.caption("등록된 과목이 없습니다.")

    # Route to selected screen
    render_flash()
    current = st.session_state["current_page"]
    if current == "메인 대시보드":
        render_dashboard(items)
    elif current == "과목 및 시험 일정 입력":
        render_subject_management(items)
    elif current == "학습 우선순위 분석":
        render_priority_analysis(items)
    elif current == "하루 학습 계획":
        render_daily_plan(items)
    elif current == "학습 진행 상황":
        render_progress_tracking(items)
    else:
        render_dashboard(items)


if __name__ == "__main__":
    main()

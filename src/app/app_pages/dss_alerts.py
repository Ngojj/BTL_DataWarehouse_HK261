"""DSS Alerts dashboard page.

Reuses src/dss/engine.py for the actual alert logic instead of duplicating SQL
here, and adds a what-if panel: the manager can change the rule thresholds and
see how many wards / ward-days each choice would flag.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pandas as pd
import plotly.express as px
import streamlit as st

APP_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = APP_DIR.parents[1]
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

st.title("DSS alerts", icon=":material/warning:")

try:
    from src.dss import engine
except ImportError:
    st.warning("Không tìm thấy module `src/dss`.", icon=":material/hourglass_empty:")
    st.stop()

import psycopg  # noqa: E402

dsn = os.getenv("DW_DSN")
if not dsn:
    try:
        dsn = st.secrets.get("DW_DSN")
    except FileNotFoundError:
        dsn = None
if not dsn:
    st.error(
        "Chưa đặt biến môi trường DW_DSN. Ví dụ: "
        "export DW_DSN='postgresql://postgres:MAT_KHAU@localhost:5432/healthcare_dw'",
        icon=":material/error:",
    )
    st.stop()
if dsn.startswith("postgresql+psycopg://"):
    dsn = dsn.replace("postgresql+psycopg://", "postgresql://", 1)

# ------------------------------------------------------------------ tham số
st.sidebar.header("Tham số luật", icon=":material/tune:")
lookback_days = st.sidebar.slider("Cửa sổ xét nhập viện/LOS gần nhất (ngày)", 7, 90, 30)
with st.sidebar.expander("Phân tích what-if (đổi ngưỡng)", icon=":material/science:"):
    watch_pct = st.slider("Luật 1 – ngưỡng Cần theo dõi (%)", 10, 90, int(engine.DEFAULT_WATCH * 100), 5)
    high_pct = st.slider("Luật 1 – ngưỡng Áp lực cao (%)", watch_pct + 5, 100,
                         max(int(engine.DEFAULT_HIGH * 100), watch_pct + 5), 5)
    min_score = st.slider("Luật 3 – số cờ tối thiểu để gắn cờ khu", 1, 4, engine.DEFAULT_MIN_SCORE)
    st.caption("Cờ công suất của Luật 3 dùng cùng ngưỡng *Cần theo dõi* của Luật 1.")
watch, high = watch_pct / 100, high_pct / 100
is_default = (watch, high, min_score) == (engine.DEFAULT_WATCH, engine.DEFAULT_HIGH, engine.DEFAULT_MIN_SCORE)


@st.cache_data(ttl=600, show_spinner=False)
def load_report(dsn: str, lookback_days: int, watch: float, high: float, min_score: int) -> dict:
    with psycopg.connect(dsn) as connection:
        return engine.build_dss_report(connection, lookback_days=lookback_days,
                                       watch=watch, high=high, min_score=min_score)


@st.cache_data(ttl=600, show_spinner=False)
def load_history(dsn: str) -> list[dict]:
    with psycopg.connect(dsn) as connection:
        return engine.get_occupancy_history(connection)


report = load_report(dsn, lookback_days, watch, high, min_score)

if not is_default:
    st.info(
        f"Đang xem kịch bản what-if: Cần theo dõi ≥ {watch:.0%}, Áp lực cao ≥ {high:.0%}, "
        f"Luật 3 gắn cờ khi ≥ {min_score}/4 cờ. Ngưỡng mặc định (Milestone 1): 70% / 85% / 2.",
        icon=":material/science:",
    )

# ------------------------------------------------------------------ Luật 1
with st.container(border=True):
    st.subheader("Luật 1 – Công suất giường theo khu", icon=":material/bed:")
    bed_df = pd.DataFrame(report["bed_occupancy_alerts"])
    if bed_df.empty:
        st.caption("Không có dữ liệu công suất giường.")
    else:
        for col in ("occupancy_rate", "avg_rate_365d", "p90_rate_365d"):
            bed_df[col] = pd.to_numeric(bed_df[col], errors="coerce")
        counts = bed_df["alert_level"].value_counts()
        with st.container(horizontal=True):
            st.metric("Áp lực cao", int(counts.get("HIGH_PRESSURE", 0)), border=True)
            st.metric("Cần theo dõi", int(counts.get("WATCH", 0)), border=True)
            st.metric("Bình thường", int(counts.get("NORMAL", 0)), border=True)
            st.metric("Cao bất thường so với chính khu (≥ P90 365 ngày)",
                      int(bed_df["reaches_own_p90"].sum()), border=True)
        level_order = {"HIGH_PRESSURE": 0, "WATCH": 1, "NORMAL": 2, "NO_CAPACITY_DATA": 3}
        bed_df["_order"] = bed_df["alert_level"].map(level_order)
        bed_df = bed_df.sort_values(["_order", "occupancy_rate"], ascending=[True, False]).drop(columns="_order")

        def _highlight(row):
            color = {"HIGH_PRESSURE": "#f8d7da", "WATCH": "#fff3cd"}.get(row["alert_level"], "")
            return [f"background-color: {color}"] * len(row)

        show = bed_df[["ward_name", "occupied_beds", "capacity_beds", "occupancy_rate",
                       "avg_rate_365d", "p90_rate_365d", "alert_level", "reaches_own_p90"]]
        st.dataframe(
            show.style.apply(_highlight, axis=1).format(
                {"occupancy_rate": "{:.0%}", "avg_rate_365d": "{:.1%}", "p90_rate_365d": "{:.0%}"}),
            width="stretch", hide_index=True, alt="Cảnh báo công suất giường theo khu",
            column_config={
                "ward_name": "Khu", "occupied_beds": "Giường có BN", "capacity_beds": "Số giường",
                "occupancy_rate": "Công suất", "avg_rate_365d": "TB 365 ngày",
                "p90_rate_365d": "P90 365 ngày", "alert_level": "Mức",
                "reaches_own_p90": st.column_config.CheckboxColumn("≥ P90 của khu"),
            },
        )
        st.caption(f"Snapshot ngày {bed_df['full_date'].iloc[0]}. Cột *≥ P90 của khu* đánh dấu khu đang đầy "
                   "ngang mức chỉ khoảng 10% số ngày trong năm qua đạt tới — tín hiệu tương đối, "
                   "có ý nghĩa cả khi công suất chung thấp hơn ngưỡng tuyệt đối.")

# ------------------------------------------------------------------ Luật 2
with st.container(border=True):
    st.subheader("Luật 2 – Tồn kho thuốc thấp", icon=":material/inventory_2:")
    stock_df = pd.DataFrame(report["low_stock_alerts"])
    if stock_df.empty:
        st.success("Không có thuốc nào dưới ngưỡng tồn kho tối thiểu.", icon=":material/check_circle:")
    else:
        st.dataframe(stock_df.sort_values("shortfall", ascending=False), width="stretch",
                     hide_index=True, alt="Cảnh báo tồn kho thuốc thấp")

# ------------------------------------------------------------------ Luật 3
with st.container(border=True):
    st.subheader("Luật 3 – Khu vực cần chú ý", icon=":material/visibility:")
    st.caption(report["notes"]["area_attention_rule"])
    area_df = pd.DataFrame(report["area_attention"])
    if area_df.empty:
        st.caption("Không có dữ liệu.")
    else:
        flagged = area_df[area_df["attention_flag"]]
        for col in ("occupancy_rate", "avg_length_of_stay_days"):
            area_df[col] = pd.to_numeric(area_df[col], errors="coerce")
        st.dataframe(
            area_df[["ward_name", "occupancy_rate", "admissions_in_window", "avg_length_of_stay_days",
                     "staff_assignments", "attention_score", "attention_flag", "reasons"]]
            .style.format({"occupancy_rate": "{:.0%}", "avg_length_of_stay_days": "{:.2f}"}),
            width="stretch", hide_index=True, alt="Khu vực cần chú ý",
            column_config={
                "ward_name": "Khu", "occupancy_rate": "Công suất",
                "admissions_in_window": f"Nhập viện ({lookback_days} ngày)",
                "avg_length_of_stay_days": "LOS TB", "staff_assignments": "Lượt phân công",
                "attention_score": "Điểm", "reasons": "Lý do",
                "attention_flag": st.column_config.CheckboxColumn("Gắn cờ"),
            },
        )
        if len(flagged):
            st.warning(f"{len(flagged)}/{len(area_df)} khu được gắn cờ: " + ", ".join(flagged["ward_name"]),
                       icon=":material/flag:")

# ------------------------------------------------------------------ Độ nhạy
with st.container(border=True):
    st.subheader("Phân tích độ nhạy của ngưỡng", icon=":material/query_stats:")
    history = load_history(dsn)
    hist_df = pd.DataFrame(history)
    hist_df["occupancy_rate"] = pd.to_numeric(hist_df["occupancy_rate"], errors="coerce")
    peak = hist_df["occupancy_rate"].max()
    thresholds = [round(x / 100, 2) for x in range(10, 100, 5)]
    sens = pd.DataFrame(engine.threshold_sensitivity(history, thresholds))
    sens["threshold_pct"] = (sens["threshold"] * 100).round().astype(int)

    col_a, col_b = st.columns(2)
    with col_a:
        fig = px.bar(sens, x="threshold_pct", y="ward_days",
                     labels={"threshold_pct": "Ngưỡng (%)", "ward_days": "Số khu-ngày", "wards": "Số khu"},
                     hover_data={"wards": True})
        fig.add_vline(x=watch_pct, line_dash="dash", annotation_text="Cần theo dõi")
        if high_pct <= 95:
            fig.add_vline(x=high_pct, line_dash="dot", annotation_text="Áp lực cao",
                          annotation_position="bottom right")
        fig.update_layout(xaxis_title="Ngưỡng công suất", yaxis_title="Số khu-ngày (toàn bộ lịch sử)",
                          xaxis=dict(ticksuffix="%", dtick=10))
        st.plotly_chart(fig, width="stretch", alt="Số khu-ngày vượt từng ngưỡng công suất")
        st.caption(f"Toàn bộ lịch sử: {len(hist_df):,} khu-ngày. Công suất cao nhất từng ghi nhận "
                   f"của một khu: **{peak:.0%}**. Ngưỡng cao hơn mức này sẽ không bao giờ phát cảnh báo "
                   "trên dữ liệu hiện có.")
    with col_b:
        asens = pd.DataFrame(engine.attention_sensitivity(report["area_attention"]))
        asens["Đang chọn"] = asens["min_score"] == min_score
        fig2 = px.bar(asens, x="min_score", y="flagged_wards", color="Đang chọn",
                      color_discrete_map={True: "#1D4ED8", False: "#94A3B8"},
                      labels={"min_score": "Số cờ tối thiểu (Luật 3)", "flagged_wards": "Số khu bị gắn cờ"})
        fig2.update_layout(showlegend=False, xaxis=dict(tickmode="linear", dtick=1))
        st.plotly_chart(fig2, width="stretch", alt="Số khu bị Luật 3 gắn cờ theo số cờ tối thiểu")
        st.caption("Số khu bị gắn cờ theo từng mức *số cờ tối thiểu*, với cửa sổ và ngưỡng công suất "
                   "đang chọn — giúp chọn mức đủ chặt để danh sách ưu tiên không quá dài.")

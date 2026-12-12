"""
modules/module3_neglect.py
──────────────────────────
Module 3 — الإهمال (Neglect Analysis) using Polars.
"""
from __future__ import annotations

import logging
from datetime import date
from typing import Dict, Optional

import polars as pl

from core.utils import parse_date, get_today, normalize_date_to_iso, normalize_date_series_to_iso

_log = logging.getLogger("Module3_Neglect")


def _calc_days_between(fu_d: Optional[date], today_d: date, exclude_weekend: bool) -> int:
    """حساب عدد الأيام بين تاريخ المتابعة وتاريخ اليوم مع خيار استبعاد عطلة نهاية الأسبوع (الجمعة والسبت)."""
    if fu_d is None:
        return 999
    diff = (today_d - fu_d).days
    if not exclude_weekend or diff <= 0:
        return diff
    full_weeks, rem = divmod(diff, 7)
    work_days = full_weeks * 5
    w = fu_d.weekday()  # 0=Mon .. 4=Fri, 5=Sat, 6=Sun
    for i in range(1, rem + 1):
        if (w + i) % 7 not in (4, 5):
            work_days += 1
    return work_days


class NeglectModule:
    DAYS_COL   = "عدد أيام الإهمال"
    STATUS_COL = "حالة الإهمال"

    def run(
        self,
        portfolio: pl.DataFrame,
        exclude_weekend: bool = True,
        today_override: Optional[date] = None,
    ) -> Dict:
        _log.info("▶ بدء تحليل الإهمال (Polars) (%d صف) | exclude_weekend=%s", len(portfolio), exclude_weekend)
        df = portfolio.clone()

        # 1. تحديد أعمدة الإدخال
        _fu_candidates = [
            "تاريخ المتابعة", "تاريخ المتابعه",
            "آخر متابعة للعميل", "أخر متابعة للعميل", "اخر متابعة للعميل",
            "آخر متابعه للعميل", "أخر متابعه للعميل", "اخر متابعه للعميل",
            "آخر متابعة", "أخر متابعة", "اخر متابعة",
            "تاريخ آخر متابعة", "تاريخ أخر متابعة", "تاريخ اخر متابعة",
            "تاريخ التواصل", "تاريخ التغطية", "followup_date", "date"
        ]
        followup_col = next((c for c in _fu_candidates if c in df.columns), None)
        dist_col = next((c for c in ["تاريخ التوزيع", "تاريخ الإسناد", "تاريخ اسناد المحفظة", "تاريخ الاسناد"] if c in df.columns), "تاريخ التوزيع")
        status_main_col = next((c for c in ["الحالة الرئيسية", "الحالة الرئيسيه"] if c in df.columns), "الحالة الرئيسية")
        status_sub_col = next((c for c in ["الحالة الفرعية", "الحالة الفرعيه"] if c in df.columns), "الحالة الفرعية")
        collector_col = next((c for c in ["اسم المحصل", "المحصل", "الموظف"] if c in df.columns), "المحصل")
        supervisor_col = next((c for c in ["المشرف", "اسم المشرف"] if c in df.columns), "المشرف")
        note_col = next((c for c in ["الملاحظة", "الملاحظات", "ملاحظة", "الملاحظه"] if c in df.columns), "الملاحظة")

        # التأكد من وجود جميع الأعمدة
        for col_name in [followup_col, dist_col, status_main_col, status_sub_col, collector_col, supervisor_col, note_col]:
            if col_name not in df.columns:
                df = df.with_columns(pl.lit("").alias(col_name))
        # ─── استبعاد الحالات الرئيسية والفرعية والملاحظات المحددة قبل البدء ───────────
        # (عدم توصل - مسجون - اعتراض - متوفي - خروج نهائي - تسوية - مقطوع - الرقم غير صحيح - لا يخص - مغلق)
        if status_main_col in df.columns:
            exclude_list = [
                "عدم توصل", "عدم التوصل", "مسجون", "متوفي", "متوفى",
                "خروج نهائي", "تسوية", "تسويه", "مقطوع",
                "الرقم غير صحيح", "لا يخص", "لايخص", "مغلق", "مقفول",
            ]
            main_clean = pl.col(status_main_col).cast(pl.String).str.strip_chars()
            df = df.filter(
                ~main_clean.is_in(exclude_list) &
                ~main_clean.str.contains("اعتراض", literal=True) &
                ~main_clean.str.contains("مغلق", literal=True) &
                ~main_clean.str.contains("مقفول", literal=True)
            )

        # استبعاد "مغلق" إذا وردت في الحالة الفرعية
        if status_sub_col in df.columns:
            sub_clean = pl.col(status_sub_col).cast(pl.String).str.strip_chars().fill_null("")
            df = df.filter(
                ~sub_clean.str.contains("مغلق", literal=True) &
                ~sub_clean.str.contains("مقفول", literal=True)
            )

        # استبعاد من عمود الملاحظة/المتابعة إذا احتوى على: (مقطوع - الرقم غير صحيح - لا يخص)
        if note_col in df.columns:
            note_str = pl.col(note_col).cast(pl.String).str.strip_chars().str.to_lowercase()
            df = df.filter(
                ~note_str.str.contains("مقطوع", literal=True) &
                ~note_str.str.contains("الرقم غير صحيح", literal=True) &
                ~note_str.str.contains("رقم غير صحيح", literal=True) &
                ~note_str.str.contains("لا يخص", literal=True) &
                ~note_str.str.contains("لايخص", literal=True)
            )
        _log.info("🚫 تم استبعاد الحالات والملاحظات المستثناة من الإهمال - المتبقي: %d صف", len(df))

        # ─── استبعاد العملاء الذين متبقي سداد موثق أقل من 50 ─────────────────
        # هؤلاء سددوا ما عليهم فعلاً ولا يُعتبرون مهملين
        _BAL_COL = next((c for c in ["متبقي سداد موثق", "متبقى سداد موثق", "الرصيد المتبقي", "متبقي السداد"] if c in df.columns), None)
        if _BAL_COL:
            try:
                bal_expr = pl.col(_BAL_COL).cast(pl.Float64, strict=False).fill_null(9999.0)
                before = len(df)
                df = df.filter(bal_expr >= 50.0)
                _log.info("💰 تم استبعاد %d صف بـ %s < 50 من الإهمال", before - len(df), _BAL_COL)
            except Exception as e:
                _log.warning("⚠ لم يُطبَّق فلتر متبقي سداد موثق: %s", e)




        # ─── خطوة 0: حساب عدد العملاء = 1/COUNTIF(رقم الهوية) ──────────────
        # مثل إكسيل: =1/COUNTIF($A:$A,A2) → يُستخدم لحساب العملاء الفريدين عند الجمع
        id_col = next((c for c in ["رقم الهوية", "الهوية"] if c in df.columns), None)
        if id_col:
            df = df.with_columns(
                (pl.lit(1.0) / pl.col(id_col).count().over(id_col).cast(pl.Float64))
                .alias("عدد العملاء")
            )
        else:
            df = df.with_columns(pl.lit(1.0).alias("عدد العملاء"))

        # ─── خطوة 1: تحديد وتوحيد كولومات تاريخ المتابعة وتاريخ الإسناد ──────
        _fu_candidates2 = [
            "تاريخ المتابعة", "تاريخ المتابعه",
            "آخر متابعة للعميل", "أخر متابعة للعميل", "اخر متابعة للعميل",
            "آخر متابعه للعميل", "أخر متابعه للعميل", "اخر متابعه للعميل",
            "آخر متابعة", "أخر متابعة", "اخر متابعة",
            "تاريخ آخر متابعة", "تاريخ أخر متابعة", "تاريخ اخر متابعة",
            "تاريخ التواصل", "تاريخ التغطية",
        ]
        followup_col = next((c for c in _fu_candidates2 if c in df.columns), None)
        last_fu_col  = None  # لا نستخدم آخر متابعة على العميل — نعتمد فقط على تاريخ المتابعة
        dist_col     = next((c for c in ["تاريخ الاسناد", "تاريخ التوزيع", "تاريخ الإسناد"] if c in df.columns), None)

        def get_parsed_date_expr(col_name):
            """تحويل عمود التاريخ إلى pl.Date باستخدام normalize_date_series_to_iso"""
            if not col_name or col_name not in df.columns:
                return pl.lit(None).cast(pl.Date)
            # نحوّل القيم الخام عبر normalize_date_series_to_iso → سلسلة ISO → pl.Date
            raw_vals = df[col_name].to_list()
            iso_strs = normalize_date_series_to_iso(raw_vals)
            # قيم فارغة "" → None قبل تحويل pl.Date
            iso_with_none = [s if s else None for s in iso_strs]
            return pl.Series(iso_with_none, dtype=pl.String).str.to_date("%Y-%m-%d", strict=False)

        fu_date      = get_parsed_date_expr(followup_col)
        dist_date    = get_parsed_date_expr(dist_col)

        # نأخذ فقط تاريخ المتابعة — لا نعتمد على آخر متابعة على العميل
        best_date = fu_date
        df = df.with_columns(best_date.alias("تاريخ المتابعة (Date)"))

        # ─── كولوم 2: تاريخ اليوم — TODAY() ─────────────────────────────────
        today = today_override if today_override is not None else get_today()
        today_lit = pl.lit(today)
        df = df.with_columns(today_lit.alias("تاريخ اليوم"))

        # ─── كولوم 3: عدد أيام الإهمال (مع خيار استبعاد الجمعة والسبت) ──────
        fu_dates_list = df["تاريخ المتابعة (Date)"].to_list()
        days_list = [_calc_days_between(d, today, exclude_weekend) for d in fu_dates_list]
        df = df.with_columns(pl.Series(self.DAYS_COL, days_list, dtype=pl.Int64))

        # ─── تحديد حالة الإهمال — قواعد الأولوية ────────────────────────────
        # الأولوية 1: معاودة الاتصال في وقت لاحق / معاودة اتصال (فرعية أو رئيسية أو ملاحظة) → 1 يوم
        # الأولوية 2: سداد جزئي → 10 أيام
        # الأولوية 3: واعد + فرعية "طلب مهلة" → 7 أيام
        # الأولوية 4: واعد + أي فرعية أخرى → 3 أيام
        # الأولوية 5: حالة غير محددة أو فارغة → مهمل فوراً
        # الأولوية 6: المتابعة والحالات الإيجابية الأخرى → 5 أيام

        days  = pl.col(self.DAYS_COL)
        smain = pl.col(status_main_col).cast(pl.String, strict=False).str.strip_chars()
        ssub  = pl.col(status_sub_col).cast(pl.String, strict=False).str.strip_chars().fill_null("")
        snote = pl.col(note_col).cast(pl.String, strict=False).str.strip_chars().fill_null("")

        # تصنيفات الحالة الرئيسية
        is_partial   = smain.str.contains("جزئي", literal=True) | smain.str.contains("جزئى", literal=True)
        is_promise   = smain.str.contains("واعد", literal=True) | smain.str.contains("وعد", literal=True)
        is_empty_status = smain.is_null() | (smain == "") | smain.is_in(["---", "-", "غير محدد"])

        # الأولوية 3: واعد + فرعية "طلب مهلة"
        is_promise_extension = is_promise & (
            ssub.str.contains("مهلة", literal=True) | ssub.str.contains("مهله", literal=True)
        )
        # الأولوية 4: واعد + أي فرعية أخرى (مش طلب مهلة)
        is_promise_other = is_promise & ~(
            ssub.str.contains("مهلة", literal=True) | ssub.str.contains("مهله", literal=True)
        )

        # الأولوية 1: معاودة الاتصال في وقت لاحق / معاودة اتصال (في الفرعية أو الرئيسية أو الملاحظة)
        def _has_cb(expr: pl.Expr) -> pl.Expr:
            return (
                expr.str.contains("معاودة اتصال", literal=True)
                | expr.str.contains("معاوده اتصال", literal=True)
                | expr.str.contains("معاودة الاتصال", literal=True)
                | expr.str.contains("معاوده الاتصال", literal=True)
            )

        has_callback = _has_cb(smain) | _has_cb(ssub) | _has_cb(snote)

        grace_expr = (
            pl.when(has_callback).then(pl.lit(1))
            .when(is_partial).then(pl.lit(10))
            .when(is_promise_extension).then(pl.lit(7))
            .when(is_promise_other).then(pl.lit(3))
            .when(is_empty_status).then(pl.lit(0))
            .otherwise(pl.lit(5))
            .cast(pl.Int64)
        )

        status_expr = (
            # أولوية 1: معاودة الاتصال في وقت لاحق → مهلة يوم واحد
            pl.when(has_callback & (days > 1)).then(pl.lit("مهمل"))
            .when(has_callback).then(pl.lit("غير مهمل"))

            # أولوية 2: سداد جزئي → 10 أيام
            .when(is_partial & (days > 10)).then(pl.lit("مهمل"))
            .when(is_partial).then(pl.lit("غير مهمل"))

            # أولوية 3: واعد + طلب مهلة → 7 أيام
            .when(is_promise_extension & (days > 7)).then(pl.lit("مهمل"))
            .when(is_promise_extension).then(pl.lit("غير مهمل"))

            # أولوية 4: واعد + فرعية أخرى → 3 أيام
            .when(is_promise_other & (days > 3)).then(pl.lit("مهمل"))
            .when(is_promise_other).then(pl.lit("غير مهمل"))

            # أولوية 5: حالة فارغة أو غير محددة → مهمل فوراً
            .when(is_empty_status).then(pl.lit("مهمل"))

            # أولوية 6: المتابعة والحالات الإيجابية الأخرى → 5 أيام
            .when(days > 5).then(pl.lit("مهمل"))
            .otherwise(pl.lit("غير مهمل"))
        )
        df = df.with_columns([
            grace_expr.alias("مدة السماح"),
            status_expr.alias(self.STATUS_COL),
        ])

        # ─── سادساً: فصل البيانات إلى شيتين ─────────────────────────────────
        # الشيت الأول: يحتوي على جميع العملاء (مهمل وغير مهمل)
        full_analysis = df.clone()

        # الشيت الثاني: يحتوي فقط على العملاء المهملين
        neglect_only = df.filter(pl.col(self.STATUS_COL) == "مهمل")


        # ─── المحاور الإحصائية (Pivots) على كامل بيانات الفلترة ──────────────
        piv_sup = self._build_pivot(full_analysis, supervisor_col)
        piv_col = self._build_pivot(full_analysis, collector_col)
        piv_status = self._build_pivot(full_analysis, status_main_col)
        
        # الفرع والمحفظة (إذا وجدا)
        branch_col = next((c for c in ["الفرع", "المنطقة", "Branch"] if c in df.columns), None)
        piv_branch = self._build_pivot(full_analysis, branch_col) if branch_col else pl.DataFrame()
        
        portfolio_col = next((c for c in ["المحفظة", "Portfolio"] if c in df.columns), None)
        piv_portfolio = self._build_pivot(full_analysis, portfolio_col) if portfolio_col else pl.DataFrame()

        # ملخص الإهمال الإجمالي
        piv_summary = (
            full_analysis.group_by(self.STATUS_COL)
            .len()
            .rename({"len": "عدد العملاء"})
        )
        total_len = len(full_analysis)
        if total_len > 0:
            piv_summary = piv_summary.with_columns(
                (pl.col("عدد العملاء") / total_len * 100).round(1).alias("النسبة %")
            )
        else:
            piv_summary = piv_summary.with_columns(pl.lit(0.0).alias("النسبة %"))

        # توزيع الأيام
        piv_days = (
            full_analysis.filter(pl.col(self.DAYS_COL).is_not_null())
            .group_by(self.DAYS_COL)
            .len()
            .rename({"len": "عدد العملاء"})
            .sort(self.DAYS_COL)
        )

        # الإحصائيات العامة
        neglected     = full_analysis.filter(pl.col(self.STATUS_COL) == "مهمل").height
        not_neglected = full_analysis.filter(pl.col(self.STATUS_COL) == "غير مهمل").height

        stats = {
            "إجمالي العملاء":               total_len,
            "مهمل":                          neglected,
            "غير مهمل":                     not_neglected,
            "نسبة الإهمال %":                round(neglected / total_len * 100, 1) if total_len else 0.0,
            "عتبة الإهمال (أيام)":          5,
            "استبعاد الويك أند (جمعة وسبت)": "نعم" if exclude_weekend else "لا",
        }

        return {
            "data":             neglect_only,    # الشيت الثاني (مهمل فقط)
            "full_analysis":    full_analysis,   # الشيت الأول (مهمل وغير مهمل)
            "pivot_summary":    piv_summary,
            "pivot_supervisor": piv_sup,
            "pivot_collector":  piv_col,
            "pivot_status":     piv_status,
            "pivot_branch":     piv_branch,
            "pivot_portfolio":  piv_portfolio,
            "pivot_days":       piv_days,
            "stats":            stats,
        }

    # ── Pivot Builder ─────────────────────────────────────────────────────────

    def _build_pivot(self, df: pl.DataFrame, group_col: str) -> pl.DataFrame:
        if not group_col or group_col not in df.columns or len(df) == 0:
            return pl.DataFrame()

        try:
            pivot = (
                df.group_by([group_col, self.STATUS_COL])
                .len()
                .pivot(on=self.STATUS_COL, index=group_col, values="len")
                .fill_null(0)
            )

            for c in ["مهمل", "غير مهمل"]:
                if c not in pivot.columns:
                    pivot = pivot.with_columns(pl.lit(0).alias(c))

            pivot = pivot.with_columns(
                (pl.col("مهمل") + pl.col("غير مهمل")).alias("الإجمالي")
            )
            pivot = pivot.with_columns(
                (pl.col("مهمل") / pl.col("الإجمالي") * 100).round(1).alias("نسبة الإهمال %")
            )

            avg_days = (
                df.group_by(group_col)
                .agg(pl.col(self.DAYS_COL).mean().round(1).alias("متوسط أيام الإهمال"))
            )
            
            pivot = pivot.join(avg_days, on=group_col, how="left")
            return pivot
        except Exception as e:
            _log.warning("فشل إنشاء محور الإهمال لـ %s: %s", group_col, e)
            return pl.DataFrame()

#!/usr/bin/env python3
"""
发电侧日报txt生成脚本 v2
- 读取售电侧daily_latest.txt提取全部数据
- 调API补齐24h电价（带合理性校验）
- 按完整模板输出发电侧txt

Usage:
    python gen_txt.py

输出: /var/www/reports/gen_side_latest.txt
"""

import os, sys, re, logging
from pathlib import Path
from datetime import datetime, timedelta

NGINX_DIR = "/var/www/reports"
SELL_TXT = Path(NGINX_DIR) / "daily_latest.txt"
GEN_TXT = Path(NGINX_DIR) / "gen_side_latest.txt"
RAYDON_PATH = Path(os.path.expanduser("~/sichuan_hydro_price"))
LOG_FILE = os.path.expanduser("~/.hermes/logs/gen_side_txt.log")
PID_FILE = Path("/tmp/gen_side_txt.pid")

logging.basicConfig(level=logging.INFO, format="[%(asctime)s] %(message)s",
                    datefmt="%H:%M:%S",
                    handlers=[logging.FileHandler(LOG_FILE), logging.StreamHandler()])
log = logging.getLogger("gen_txt")


def check_pid():
    """并发锁"""
    if PID_FILE.exists():
        pid = PID_FILE.read_text().strip()
        if os.path.exists(f"/proc/{pid}"):
            log.warning(f"  上次进程({pid})仍在运行，退出")
            sys.exit(0)
    PID_FILE.write_text(str(os.getpid()))
    atexit.register(lambda: PID_FILE.exists() and PID_FILE.unlink())


def read_file(path):
    if not path.exists():
        raise FileNotFoundError(f"文件不存在: {path}")
    return path.read_text(encoding="utf-8")


def write_file(path, content):
    path.write_text(content, encoding="utf-8")
    log.info(f"  写入: {path.name} ({len(content)}字符)")


def ext(raw, pattern, default="", flags=0):
    """正则提取，支持有/无捕获组，支持flags"""
    m = re.search(pattern, raw, flags)
    if not m: return default
    return m.group(1).strip() if m.lastindex and m.lastindex >= 1 else m.group(0).strip()


def _disp(val, unit=" 元/MWh"):
    """数值显示：数据未取得（空/非数字）时显式显示'未取得'，严禁用0冒充真实数据。
    支持整数和小数（如'46.5'），防止真实小数值被误判为未取得。"""
    _s = str(val).strip()
    return f"{val}{unit}" if (_s.replace('.', '', 1).isdigit()) else "未取得"


def ext_all(raw, pattern, default=None):
    """提取多个捕获组，返回元组"""
    m = re.search(pattern, raw)
    if not m: return default
    return m.groups()


def _dev_judge(dev_pct):
    """偏差判断词：|dev|<=5% 接近预测，否则按符号偏高/偏低"""
    if dev_pct is None:
        return "—"
    if abs(dev_pct) <= 5:
        return "接近预测"
    return "高于预测" if dev_pct > 0 else "低于预测"


def _spread_str(v):
    """价差表述：正=升水，负=贴水，零=持平"""
    if v > 0:
        return f"升水+{v}元"
    if v < 0:
        return f"贴水{v}元"
    return "持平"


# 水期 →（月份区间, 调度原则）映射（2026-09-30 修复跨月硬编码）
_SEASON_PRINCIPLE = {
    "丰水期": ("6-9月", "优先不弃水"),
    "蓄水期": ("10-11月", "全力蓄水"),
    "平水期": ("5月", "缓消快蓄"),
    "枯水期": ("1-4月/12月", "平稳消落"),
}


def _season_by_date(ds):
    """按日期兜底判断水期（四期制：枯1-4/12 平5 丰6-9 蓄10-11；2026-09-30 修复跨月硬编码）"""
    try:
        m = int(str(ds)[5:7])
    except (ValueError, IndexError):
        m = datetime.now().month
    if m in (6, 7, 8, 9):
        return "丰水期"
    if m in (10, 11):
        return "蓄水期"
    if m == 5:
        return "平水期"
    return "枯水期"


def block(raw, start, end=None, offset=0):
    """提取文本块"""
    si = raw.find(start)
    if si < 0: return ""
    si += len(start) + offset
    if end:
        ei = raw.find(end, si)
    else:
        ei = raw.find("━━━", si)
    if ei < 0: ei = len(raw)
    return raw[si:ei].strip()


_LAST_PRICE_POINTS = []  # 最近一次get_hourly的原始96点（供极值口径展示）


def get_hourly(date_str):
    """取24h电价并校验合理性"""
    try:
        sys.path.insert(0, str(RAYDON_PATH))
        import raydon_api as ra
        p = ra.get_clearing_price(date_str)
        if not p or "points" not in p: return []
        pts = p["points"]
        global _LAST_PRICE_POINTS
        _LAST_PRICE_POINTS = pts  # 留存原始96点供极值口径展示（2026-09-23审计新增）
        hourly = []
        for h in range(24):
            hp = [x for x in pts[h*4:(h+1)*4] if x is not None and -50 <= x <= 800]
            hourly.append(round(sum(hp)/len(hp), 1) if hp else None)
        # 如果超过一半时段为None，认为数据不可用
        valid_count = sum(1 for x in hourly if x is not None)
        if valid_count < 12:
            log.warning(f"  24h电价有效数据仅{valid_count}个，认为数据不可用")
            return []
        return hourly
    except Exception as e:
        log.warning(f"  24h电价获取失败: {e}")
        return []


def get_competition_data(date_str):
    """从API获取水电实际出力(type14)、负荷(type15)、新能源(type27)、非市场化(type26)的96点数据，返回24h逐时竞争空间数据
    净缺口=负荷-水电-新能源-非市场化（与日报口径对齐）"""
    try:
        sys.path.insert(0, str(RAYDON_PATH))
        import raydon_api as ra
        hydro = ra.get_hydro_actual(date_str)
        load = ra.get_actual_load(date_str)
        if not load:
            d2 = (datetime.strptime(date_str, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")
            load = ra.get_actual_load(d2)
            if load:
                log.info(f"  竞争空间负荷使用D-2({d2})，接口暂不可用")
        re = ra.get_renewable_forecast(date_str)
        nim = ra.get_nim_forecast(date_str)
        if not hydro or not load:
            return []
        hydro_pts = hydro.get("points", [])
        load_pts = load.get("points", [])
        re_pts = re.get("points", []) if re and isinstance(re, dict) else []
        nim_pts = nim.get("points", []) if nim and isinstance(nim, dict) else []
        if len(hydro_pts) < 96 or len(load_pts) < 96:
            return []
        # 新能源和非市场化可能没有96点数据，降级为日均值
        _re_v = [v for v in re_pts if v is not None]
        _nim_v = [v for v in nim_pts if v is not None]
        re_avg = sum(_re_v) / len(_re_v) if _re_v else 0
        nim_avg = sum(_nim_v) / len(_nim_v) if _nim_v else 0
        hourly = []
        for h in range(24):
            _l4 = [v for v in load_pts[h*4:(h+1)*4] if v is not None]
            _h4 = [v for v in hydro_pts[h*4:(h+1)*4] if v is not None]
            if len(_l4) < 4 or len(_h4) < 4:
                continue  # 2026-10-16: 该小时数据不完整则跳过，防None整段崩
            h_load = sum(_l4) / 4
            h_hydro = sum(_h4) / 4
            # 新能源和非市场化用日均值近似（逐时数据不可靠）
            gap = h_load - h_hydro - re_avg - nim_avg
            pct = round(h_hydro / h_load * 100) if h_load > 0 else 0
            if gap < -500: judge = "供给过剩"
            elif gap < 500: judge = "紧平衡"
            else: judge = "有空间⚡"
            hourly.append({"hour": h, "load": round(h_load), "hydro": round(h_hydro),
                          "pct": pct, "gap": round(gap), "judge": judge})
        return hourly
    except Exception as e:
        log.warning(f"  竞争空间数据获取失败: {e}")
        return []


def gen_txt():
    log.info("读取售电侧txt...")
    if not SELL_TXT.exists():
        log.error(f"售电侧txt不存在: {SELL_TXT}")
        print("✗ 失败: 售电侧txt不存在，请先运行售电侧日报")
        return False
    raw = read_file(SELL_TXT)

    date_str = ext(raw, r"📅\s*([\d-]+)") or datetime.now().strftime("%Y-%m-%d")
    # 昨日日期（用于API查询昨日数据）
    try:
        _yesterday_dt = datetime.strptime(date_str, "%Y-%m-%d") - timedelta(days=1)
        yesterday_str = _yesterday_dt.strftime("%Y-%m-%d")
    except (ValueError, TypeError):
        yesterday_str = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
    # 取星期（直接从中文字段）
    wd_cn = ext(raw, r"(周一|周二|周三|周四|周五|周六|周日)", "周一")

    # ── 提取所有字段 ──
    avg_price = ext(raw, r"均价(\d+)元", "")
    today_morning = ext(raw, r"今日凌晨(\d+)元", "")
    _ng = re.search(r"净缺口([+\-\d,]+)", raw)
    net_gap = _ng.group(1).replace(",", "").replace("净缺口", "") if _ng else ""
    hydro_pct = ext(raw, r"水电(\d+)%", "")
    thermal_load = ext(raw, r"火电负载率([\d.]+)%", "")
    
    # ── 月内交易数据（从归档读取，替代正则提取） ──
    rolling_avg = ""
    monthly_price = ""
    _d2_avg = _d3_avg = _d4_avg = ""
    _cont_avg = ""
    _roll_base = ""            # 归档场次日（标的日 = 场次日+2/3/4）
    _rng_map = {}              # 每个标的日各自的价格范围（2026-09-23审计修复：旧版三行共用）
    try:
        import json as _json2, os as _os2
        _archive_path = "/home/ubuntu/sichuan_hydro_price/.monthly_trade_archive.json"
        if _os2.path.exists(_archive_path):
            with open(_archive_path) as _f:
                _archive = _json2.load(_f)
            # 归档最新键 = 最近场次日（通常为报告日-1）；标的日从场次日推算
            # （2026-09-23审计修复：旧版从"今天+2/3/4"算→日期整体错位1天、漏掉量最大的首个标的日）
            _ck_keys = sorted([k for k in _archive.keys() if len(k) == 10 and k[4] == "-"])
            _yesterday = _ck_keys[-1] if _ck_keys else ""
            _roll_base = _yesterday
            _entry = _archive.get(_yesterday, {})
            _roll = _entry.get("滚动", {})
            if _roll:
                _y_dt = datetime.strptime(_yesterday, "%Y-%m-%d")
                _d2_key = (_y_dt + timedelta(days=2)).strftime("%Y-%m-%d")
                _d3_key = (_y_dt + timedelta(days=3)).strftime("%Y-%m-%d")
                _d4_key = (_y_dt + timedelta(days=4)).strftime("%Y-%m-%d")
                _all_pv = []
                for _dk, _acc in [(_d2_key, "_d2_avg"), (_d3_key, "_d3_avg"), (_d4_key, "_d4_avg")]:
                    _dv = _roll.get(_dk, [])
                    _pairs = [(float(x.get("均价", 0)), float(x.get("成交量", 0))) for x in _dv
                              if x.get("均价") and float(x.get("均价", 0)) > 0
                              and x.get("成交量") and float(x.get("成交量", 0)) > 0]
                    _prices = [float(x.get("均价", 0)) for x in _dv if x.get("均价") and float(x.get("均价", 0)) > 0]
                    _w = round(sum(p * v for p, v in _pairs) / sum(v for _, v in _pairs)) if _pairs else 0
                    if _pairs:
                        _all_pv.extend(_pairs)
                    if _acc == "_d2_avg":
                        _d2_avg = str(_w) if _w else ""
                    elif _acc == "_d3_avg":
                        _d3_avg = str(_w) if _w else ""
                    elif _acc == "_d4_avg":
                        _d4_avg = str(_w) if _w else ""
                    if _prices:
                        _rng_map[_acc] = f"{min(_prices):.0f}-{max(_prices):.0f}"
                if _all_pv:
                    rolling_avg = f"{sum(p * v for p, v in _all_pv) / sum(v for _, v in _all_pv):.0f}"
            # 连续交易均价（成交量加权，与售电侧⑧口径一致；2026-09-23审计修复旧版简单均值）
            _cont = _entry.get("连续", {})
            _cont_list = _cont.get("时段", []) if isinstance(_cont, dict) else []
            _cont_pairs = [(float(x.get("均价", 0)), float(x.get("成交量", 0))) for x in _cont_list
                           if x.get("均价") and float(x.get("均价", 0)) > 0
                           and x.get("成交量") and float(x.get("成交量", 0)) > 0]
            if _cont_pairs:
                _cont_avg = f"{sum(p * v for p, v in _cont_pairs) / sum(v for _, v in _cont_pairs):.0f}"
            else:
                _cont_avgs = [float(x.get("均价", 0)) for x in _cont_list if x.get("均价") and float(x.get("均价", 0)) > 0]
                _cont_avg = f"{sum(_cont_avgs) / len(_cont_avgs):.0f}" if _cont_avgs else ""
        # 月度交易价格：优先人工Excel统计（monthly_trade_stats，与日报/周报同源同口径）
        # 2026-12-13：12月Excel已录入stats（月度成交374.1），旧JSON只到11月
        _this_month = datetime.now().strftime("%Y-%m")
        try:
            sys.path.insert(0, str(RAYDON_PATH))
            import monthly_trade_stats as _mts
            _ms_m = (_mts.get_month(_this_month) or {}).get("月度") or {}
            if _ms_m.get("avg_simple"):
                monthly_price = f"{_ms_m['avg_simple']:.0f}"
        except Exception:
            pass

        # 兜底：旧月度平台价文件（谷平峰三等分加权）
        _mp_path = "/home/ubuntu/sichuan_hydro_price/.monthly_platform_prices.json"
        if not monthly_price and _os2.path.exists(_mp_path):
            with open(_mp_path) as _f:
                _mp_data = _json2.load(_f)
            _mp_prices = _mp_data.get(_this_month, {}).get("prices", {})
            if not _mp_prices:
                # 2026-11-01: 11月起人工只录入成交均价(无24时段明细) → 单值兜底
                _mp_fb = _mp_data.get(_this_month, {}).get("average")
                if _mp_fb:
                    monthly_price = f"{float(_mp_fb):.0f}"
            if _mp_prices:
                _seg = {"谷段": [], "平段": [], "高峰段": []}
                for _v in _mp_prices.values():
                    _per = _v.get("period")
                    if _per in _seg and _v.get("platform_price"):
                        _seg[_per].append(_v["platform_price"])
                if all(_seg[k] for k in _seg):
                    # 2026-10-25（批次D）：原为三段均值再平均(未加权)，三段小时数不等 → 改按小时数加权
                    _n_all = sum(len(_seg[k]) for k in _seg)
                    _mp_avg = sum(sum(_seg[k]) for k in _seg) / _n_all
                else:
                    _vals = [v["platform_price"] for v in _mp_prices.values() if v.get("platform_price")]
                    _mp_avg = sum(_vals) / len(_vals) if _vals else None
                if _mp_avg is not None:
                    monthly_price = f"{_mp_avg:.0f}"
    except Exception:
        pass  # 归档读取失败：字段保持空（显示"未取得"）

    thermal_cap = ext(raw, r"开机\d+台/(\d+)MW", "")
    thermal_stop = ext(raw, r"停机\d+台/(\d+)MW", "")
    thermal_util = ext(raw, r"利用率([\d.]+)%", "")
    season = ext(raw, r"(丰水期|平水期|枯水期|蓄水期)", "")
    if season not in _SEASON_PRINCIPLE:  # 提取失败/异常 → 按日期兜底（2026-09-30 修复）
        season = _season_by_date(date_str)
    load_avg = ext(raw, r"日均(\d+)MW", "")
    hydro_avail = ext(raw, r"水电(\d+)MW\s*\([\d.]+%\)", "")
    re_avg = ext(raw, r"新能源(\d+)MW", "")
    # 🔴 修复2: 非市场化取值（完整数字）
    non_mkt = ext(raw, r"非市场化\s*([\d,]+)", "").replace(",", "")
    total_avail_raw = ext(raw, r"总可用:\s*([\d,]+)", "")
    total_avail = total_avail_raw.replace(",", "")
    # 系统备用（多行，取到下一个━━━或行尾）
    sys_reserve = ext(raw, r"系统备用:([\s\S]*?)(?=\n\s*周预测|\n\s*🔥|\n\s*📚|\n\s*━━━|$)", "")
    # 周预测
    week_fc = ext(raw, r"周预测\s*（D.*?）[：:](.*?)(?=\n\s*⚠️|\n\s*🔥|\n\s*📚|$)", "")
    fire_avg = ext(raw, r"🔥\s*火电:\s*实际(\d+)MW", "")
    hydro_actual = ext(raw, r"💧\s*水电:\s*日均(\d+)MW", "")
    thermal_units = ext(raw, r"开机(\d+)台", "")
    thermal_stopped_units = ext(raw, r"停机(\d+)台", "")
    # 德宝：方向+数值（2026-09-23审计：方向不再硬编码"陕→川"）
    _debao_m = re.search(r"德宝直流[:：]\s*(?:(陕→川|川→陕)\s*)?([\d.]+)MW", raw)
    debao = _debao_m.group(2) if _debao_m else ""
    _debao_dir = (_debao_m.group(1) or "") if _debao_m else ""
    
    # 偏差数据（re.search 取多组）
    load_act_match = re.search(r"⚡\s*负荷:\s*实际(\d+)MW\s*预测(\d+)\s*偏差([+\-.\d]+)%", raw)
    hydro_act_match = re.search(r"💧\s*水电:\s*实际(\d+)MW\s*预测(\d+)\s*偏差([+\-.\d]+)%", raw)
    solar_act_match = re.search(r"☀️\s*光伏:\s*实际(\d+)MW\s*预测(\d+)\s*偏差([+\-.\d]+)%", raw)
    wind_act_match = re.search(r"💨\s*风电:\s*实际(\d+)MW\s*预测(\d+)\s*偏差([+\-.\d]+)%", raw)
    # 非市场化行：ext()只返回第一个捕获组，必须用re.search().groups()拿全组
    _nonmkt_m = re.search(r"🏭\s*非市场化:\s*实际(\d+)MW\s*预测(\d+)", raw)
    nonmkt_act = _nonmkt_m.groups() if _nonmkt_m else None

    # 来水偏差（从售电侧提取，兼容⚠️或✅emoji）
    hydro_dev_line_src = ext(raw, r"来水偏差:\s*([^\n]*)", "")
    hydro_dev_line = ext(raw, r"⚠️[ ]*来水偏差:\s*([^\n]*)", "") or (("✅ " + hydro_dev_line_src) if hydro_dev_line_src else "")
    
    # 电源出力数据
    hydro_day_match = re.search(r"💧\s*水电:\s*日均(\d+)MW.*?峰(\d+).*?谷(\d+)", raw)
    fire_day_match = re.search(r"🔥\s*火电:\s*日均(\d+)MW.*?峰(\d+).*?谷(\d+)", raw)
    solar_day_match = re.search(r"☀️\s*光伏:\s*日均(\d+)MW.*?峰(\d+)", raw)
    wind_day_match = re.search(r"💨\s*风电:\s*日均(\d+)MW.*?峰(\d+).*?谷(\d+)", raw)
    load_day_match = re.search(r"⚡\s*负荷:\s*日均(\d+)MW.*?峰(\d+)(?:\((\d+:\d+)\))?.*?谷(\d+)", raw)
    
    clear_dev = ext_all(raw, r"出清偏差:\s*日前(\d+)MW\s*vs\s*日内(\d+)MW", None)
    
    thermal_maint = ext(raw, r"【火电】([^\n]*)", "无")
    hydro_maint = ext(raw, r"【水电】([^\n]*)", "无")
    solar_maint = ext(raw, r"【光伏】([^\n]*)", "无")
    line_maint = ext(raw, r"【线路】([^\n]*)", "无")
    trans_maint = ext(raw, r"【主变】([^\n]*)", "无")
    
    # 来水指数
    wi_val = ext(raw, r"综合来水指数:\s*([\d.]+)", "")
    # 来水指数描述（从行中"—"之后取，去掉emoji）
    wi_desc_full = ext(raw, r"综合来水指数:\s*[\d.]+\s*.*?—\s*(.*)", "")
    if wi_desc_full:
        wi_desc = re.sub(r"[\U0001F300-\U0010FFFF]", "", wi_desc_full).strip()
    else:
        wi_desc = ""
    
    # 趋势数据
    trend_days = ext(raw, r"📈\s*趋势\(.*?\):\s*([\d→%↑↓↑]+)", "")

    # 近7日日期标签（2026-09-27统一）：5.3火电开机趋势与六板块仪表盘均为"截至昨日"终点
    # （售电③ 📈 趋势行已同步改截至昨日；防同日重跑漂移 + 与数值审计G11口径一致）
    try:
        _dt = datetime.strptime(date_str, "%Y-%m-%d") if '-' in date_str else datetime.now()
    except (ValueError, TypeError):
        _dt = datetime.now()
    # （2026-09-27）原"含今日"日期标签 _trend_dates/_trend_date_str 已废弃，统一用 _six_dates
    _dt6 = _dt - timedelta(days=1)
    _six_dates = [(_dt6 - timedelta(days=i)).strftime("%m-%d") for i in range(6, -1, -1)]
    # 2026-10-29：售电⑤面板已改为"表头=数据实际窗口"（昨日实际未回填时整体退至D-2），
    # 发电侧跟随售电表头，避免复制了数据却标错日期（原按日历固定生成）
    _m6d = re.search(r'趋势仪表盘（(\d{2}-\d{2})~(\d{2}-\d{2})', raw or "")
    if _m6d:
        try:
            _y6 = _dt.year
            _a6 = datetime.strptime(f"{_y6}-{_m6d.group(1)}", "%Y-%m-%d")
            _b6 = datetime.strptime(f"{_y6}-{_m6d.group(2)}", "%Y-%m-%d")
            if _b6 < _a6:
                _b6 = _b6.replace(year=_y6 + 1)
            _n6 = (_b6 - _a6).days + 1
            if 2 <= _n6 <= 14:
                _six_dates = [(_a6 + timedelta(days=i)).strftime("%m-%d") for i in range(_n6)]
        except Exception:
            pass
    _six_date_str = "  ".join(_six_dates)
    _six_range = f"{_six_dates[0]}~{_six_dates[-1]}"
    
    # 计算相关值
    price_ok = avg_price.isdigit()
    fire_avg_int = int(fire_avg) if fire_avg.isdigit() else 0
    hydro_actual_ok = hydro_actual.isdigit()
    hydro_actual_int = int(hydro_actual) if hydro_actual_ok else 0
    ratio_str = f"{hydro_actual_int // fire_avg_int}" if (hydro_actual_ok and fire_avg_int > 0) else "—"
    spot_int = int(avg_price) if price_ok else None
    rolling_int = int(rolling_avg) if rolling_avg.isdigit() else None
    spread = rolling_int - spot_int if (price_ok and rolling_int is not None) else None
    monthly_int = int(monthly_price) if monthly_price.isdigit() else None

    lines = []

    # ── 标题 ──
    lines.append(f"# 四川燃煤电厂发电侧交易日报")
    lines.append(f"# {date_str}（{wd_cn}）")
    _sr, _sp = _SEASON_PRINCIPLE.get(season, ("6-9月", "优先不弃水"))
    lines.append(f"# 水期：{season}（{_sr}）调度原则：{_sp}")
    lines.append("")

    # ── 一、核心指标摘要 ──
    lines.append("一、核心指标摘要")
    lines.append("")
    if net_gap:
        _ng_int = int(net_gap)
        _gap_judge = "供给过剩" if _ng_int < 0 else ("供给偏紧" if _ng_int > 0 else "供需平衡")
    else:
        _ng_int = 0
        _gap_judge = "—"
    lines.append(f"昨日均价：{_disp(avg_price)} | 今日凌晨：{_disp(today_morning)} | 净缺口：{net_gap if net_gap else '未取得'}MW（{_gap_judge}）")
    lines.append(f"水电占负荷：{_disp(hydro_pct, '%')} | 火电日均出力：{_disp(fire_avg, ' MW')} | 月内滚动均价：{_disp(rolling_avg)}")
    lines.append("")
    lines.append(f"指标                数值")
    lines.append(f"昨日均价            {_disp(avg_price)}")
    lines.append(f"火电日均出力          {_disp(fire_avg, ' MW')}")
    lines.append(f"净缺口              {net_gap if net_gap else '未取得'}MW（{_gap_judge}）")
    lines.append(f"水电占负荷          {_disp(hydro_pct, '%')}")
    lines.append(f"负荷               {_disp(load_avg, ' MW')}")
    lines.append(f"月内滚动均价         {_disp(rolling_avg)}")
    lines.append("")
    # 2026-11-08：按水期取"重要变化(4)"——丰水期保留超汛限清单；非汛期用2.2蓄水进度。
    _ws_blk = block(raw, "蓄放水状态", "━━━", offset=7)
    if season == "丰水期":
        _exc = re.findall(r"·([\u4e00-\u9fff]+)\([^)]*\)\s*水位[^\s]+\s*超汛限([+\-]?\d+)m", raw)
        exceed_str = " / ".join(f"{_n}{_d}m" for _n, _d in _exc[:3]) if _exc else ""
    else:
        _prog = []
        for _ln in (_ws_blk or "").split("\n"):
            _m = re.match(r"^(\S+)\s+→\s+([蓄放]水)(?:\([^)]*\))?\s+([+-][\d.]+)万m³", _ln.strip())
            if _m and _m.group(2) == "蓄水":
                _prog.append(f"{_m.group(1)}{_m.group(3)}万m³")
        exceed_str = " / ".join(_prog[:2]) if _prog else ""
    # 火电开机趋势是否连续持平（从源txt趋势数据动态判断）
    _fire_vals = [x.strip() for x in trend_days.split("→")] if trend_days else []
    _fire_flat = "连续7日持平" if _fire_vals and len(set(_fire_vals)) == 1 else ""
    lines.append(f"重要变化：（1）火电开机{_disp(thermal_cap, 'MW')}（{_disp(thermal_units, '台')}）{_fire_flat}；"
                 f"（2）净缺口{net_gap if net_gap else '未取得'}MW，{_gap_judge}；"
                 f"（3）水电占负荷{_disp(hydro_pct, '%')}；"
                 f"{'（4）' + exceed_str + '。' if exceed_str else ''}")
    lines.append("")

    # ── 二、水情监测 ──
    lines.append("二、水情监测")
    lines.append("")
    _sr, _sp = _SEASON_PRINCIPLE.get(season, ("6-9月", "优先不弃水"))
    lines.append(f"当前处于{season}（{_sr}），调度原则为\"{_sp}\"。")
    lines.append("")
    lines.append("2.1 重点水库水位")
    wp = block(raw, "【水位压力】", "【水情研判】")
    if wp:
        for wl in wp.split("\n"):
            lines.append(wl.strip())
    lines.append("")
    lines.append("2.2 综合来水与蓄放水")
    lines.append(f"综合来水指数：{_disp(wi_val, '')} — {wi_desc if wi_desc else '未取得'}")
    basin_line = ext(raw, r"流域:.*$", "", flags=re.MULTILINE)
    if basin_line: lines.append(basin_line)
    ws = _ws_blk  # 2026-11-08: 与重要变化(4)共用同一块
    if ws:
        lines.append("")
        for sl in ws.split("\n")[:8]:
            sl = sl.strip()
            if sl and "来水趋势" not in sl:
                lines.append(sl)
    trend_line = ext(raw, r"📊\s*来水趋势:.*$", "", flags=re.MULTILINE)
    if trend_line: lines.append(""); lines.append(trend_line)
    lines.append("")
    lines.append("2.3 天气前瞻（未来72小时）")
    weather_block = block(raw, "━━━ ② 天气", "━━━ ③")
    if weather_block:
        for wl in weather_block.split("\n"):
            wl = wl.strip()
            if wl and "━━━" not in wl: lines.append(wl)
    lines.append("")
    lines.append("【数据表:天气前瞻】未来72小时流域降雨数据")
    lines.append("水情研判：")
    lines.append(f"综合来水指数{_disp(wi_val, '')}{wi_desc or '未取得'}，大渡河、雅砻江为双主驱动力。")
    # 2026-11-08：丰水期保留"超汛限→已开始放水"；非汛期改用 2.2 蓄放水状态（蓄水期水位高于汛限是常态）。
    if season == "丰水期":
        near_limit = re.findall(r"[🌊]?(大渡河|雅砻江|嘉陵江|岷江|涪江|金沙江)[·.]([\u4e00-\u9fff]+)\(.*?\).*?(距汛限[-\d]+m|超汛限[+\d]+m)", raw)
        for river, name, status in near_limit[:5]:
            if "超汛限" in status:
                lines.append(f"{river}·{name}{status}已开始放水，关注后续影响。")
            elif int(ext(status, r"(\d+)", "99")) <= 3 and "距" in status:
                if name in ["瀑布沟","猴子岩","大岗山"]:
                    lines.append(f"{river}·{name}蓄容已接近100%，若持续来水可能被迫加大放水。")
    else:
        for _ln in (_ws_blk or "").split("\n"):
            _m = re.match(r"^(\S+)\s+→\s+([蓄放]水)(?:\([^)]*\))?\s+([+-][\d.]+)万m³", _ln.strip())
            if _m:
                lines.append(f"{_m.group(1)}{_m.group(2)}{_m.group(3)}万m³，关注后续影响。")
    try:
        _wi = float(wi_val)
    except (TypeError, ValueError):
        _wi = None
    if _wi is not None and _wi < 0.30:
        lines.append("整体来看，来水偏枯，水电出力受限，火电竞争空间扩大。")
    elif _wi is not None and _wi > 0.60:
        lines.append("整体来看，来水充沛，水电满发，火电竞争空间被压缩。")
    else:
        lines.append("整体来看，来水中性，水电与火电竞争并存。")
    if weather_block:
        rain_items = re.findall(r"(\S+)\s+([\d.]+)mm\s+", weather_block)
        for rn, rm in rain_items:
            if float(rm) >= 10:
                lines.append(f"降雨方面：{rn}{rm}mm需关注来水改善后的影响。")
    lines.append("")

    # ── 三、供给预测 ──
    lines.append("三、供给预测（今日）")
    lines.append("")
    lines.append(f"项目               数值                  占可用%")
    # 占比动态计算（旧版硬编码97.5%/6.6%/13.5%）
    _ta_int = int(total_avail) if total_avail.isdigit() else 0
    _hydro_share = round(int(hydro_avail) / _ta_int * 100, 1) if _ta_int and hydro_avail.isdigit() else None
    _re_share = round(int(re_avg) / _ta_int * 100, 1) if _ta_int and re_avg.isdigit() else None
    _nm_share = round(int(non_mkt) / _ta_int * 100, 1) if _ta_int and non_mkt.isdigit() else None
    lines.append(f"日均负荷           {_disp(load_avg, ' MW')}              —")
    lines.append(f"水电可用           {_disp(hydro_avail, ' MW')}              {_hydro_share:.1f}%" if _hydro_share is not None else f"水电可用           {_disp(hydro_avail, ' MW')}              —")
    lines.append(f"新能源             {_disp(re_avg, ' MW')}               {_re_share:.1f}%" if _re_share is not None else f"新能源             {_disp(re_avg, ' MW')}               —")
    lines.append(f"非市场化           {_disp(non_mkt, ' MW')}               {_nm_share:.1f}%" if _nm_share is not None else f"非市场化           {_disp(non_mkt, ' MW')}               —")
    lines.append(f"总可用             {_disp(total_avail, ' MW')}              —")
    lines.append("")
    if net_gap:
        _pct = abs(float(net_gap)) / max(1, int(load_avg) if load_avg.isdigit() else 1) * 100
        lines.append(f"供需平衡：负荷{_disp(load_avg, ' MW')} | 总可用{_disp(total_avail, ' MW')} | 净缺口{net_gap} MW（占负荷{_pct:.1f}%）")
    else:
        lines.append(f"供需平衡：负荷{_disp(load_avg, ' MW')} | 总可用{_disp(total_avail, ' MW')} | 净缺口未取得")
    lines.append(f"→ {_gap_judge}")
    lines.append("")
    lines.append("火电竞争空间：")
    if _ng_int < 0:
        lines.append(f"净缺口 {net_gap if net_gap else '未取得'}MW → {_gap_judge}，火电可竞争空间为0")
    else:
        lines.append(f"净缺口 {net_gap if net_gap else '未取得'}MW → {_gap_judge}，火电存在竞争空间")
    lines.append(f"火电开机参考 {_disp(thermal_cap, ' MW')}（{_disp(thermal_units, '台')}）| 停机 {_disp(thermal_stopped_units, '台')}/{_disp(thermal_stop, ' MW')}")
    lines.append(f"火电利用率{_disp(thermal_util, '%')}")
    lines.append("")
    if sys_reserve:
        lines.append("【数据表:系统备用】")
        lines.append(f"系统备用：{sys_reserve}")
        lines.append("")
    else:
        lines.append("系统备用：未取得（上游数据缺失）")
        lines.append("")
    if week_fc:
        lines.append(f"周预测：{week_fc}")
        lines.append("")

    # ── 四、昨日出清回顾 ──
    lines.append("四、昨日出清回顾")
    lines.append("")
    hourly = get_hourly(yesterday_str)
    # 原始96点极值（"最高/最低"统一为96点极值口径——2026-09-23审计；无原始点时退回小时均值并标注）
    _raw_hp = _raw_lp = None
    _raw_ht = _raw_lt = ""
    _rp = [v for v in _LAST_PRICE_POINTS if v is not None]
    if len(_rp) >= 12:
        _raw_hp, _raw_lp = max(_rp), min(_rp)
        _hi = next(i for i, v in enumerate(_LAST_PRICE_POINTS) if v == _raw_hp)
        _li = next(i for i, v in enumerate(_LAST_PRICE_POINTS) if v == _raw_lp)
        _raw_ht = f"{_hi // 4:02d}:{(_hi % 4) * 15:02d}"
        _raw_lt = f"{_li // 4:02d}:{(_li % 4) * 15:02d}"
    # 从API数据计算均价（不与售电侧txt的avg_price混用），供后续板块使用
    if hourly:
        valid_p = [p for p in hourly if p is not None]
        calc_avg = round(sum(valid_p) / len(valid_p), 1) if valid_p else None
    else:
        calc_avg = None
    if hourly:
        lines.append("4.1 价格出清（24小时）")
        valid_p = [p for p in hourly if p is not None]
        if valid_p:
            hp = max(valid_p); lp = min(valid_p)
            # 从原始hourly列表中找真实小时索引（不是过滤后的索引）
            hh = next(i for i, v in enumerate(hourly) if v is not None and v == hp)
            lh = next(i for i, v in enumerate(hourly) if v is not None and v == lp)
            if _raw_hp is not None:
                lines.append(f"全天均价{calc_avg}元/MWh，最高{_raw_hp:.0f}元@{_raw_ht}，最低{_raw_lp:.0f}元@{_raw_lt}（96点极值）")
            else:
                lines.append(f"全天均价{calc_avg}元/MWh，最高{int(hp)}元@{hh:02d}时，最低{int(lp)}元@{lh:02d}时（小时均值）")
            lines.append(f"【图:price_24h】24h电价走势详见右侧折线图")
        # 逐小时电价表（用于PDF图表和下游解析）
        lines.append("时段        电价")
        for h in range(24):
            v = hourly[h]
            v_str = f"{v}" if v is not None else "—"
            lines.append(f"{h:02d}:00    {v_str}元")
        lines.append("")
    else:
        lines.append("4.1 价格出清（24小时）")
        lines.append("⚠️ 昨日价格数据未取得（上游数据缺失），本小节暂不提供")
        lines.append("")
    lines.append("4.2 各电源出力")
    lines.append("电源       日均出力        峰值            谷值       特征")
    if not (hydro_day_match or fire_day_match or solar_day_match or wind_day_match or load_day_match):
        lines.append("⚠️ 昨日各电源出力数据未取得（上游数据缺失）")
    # 电源特征动态计算（旧版写死"满发运行/全天平稳极低水平/午间5,000MW+/正常"）
    _waved = ""
    _fp = _fv = 0
    if fire_day_match:
        _fg4 = fire_day_match.groups()
        _fp, _fv = int(_fg4[1]), int(_fg4[2])
        _waved = "日内有峰谷波动" if _fp - _fv > 300 else "日内出力平稳"
    _wind_feat = _dev_judge(float(wind_act_match.group(3))) if wind_act_match else "—"
    _pv_seg = re.search(r"光伏时段\((\d+-\d+)\)均(\d+)MW", raw)
    _pv_feat = f"午间{_pv_seg.group(1)}均{_pv_seg.group(2)}MW" if _pv_seg else "—"
    _hydro_feat = "—"
    if hydro_day_match and hydro_avail.isdigit() and int(hydro_avail) > 0:
        _hu = int(hydro_day_match.group(1)) / int(hydro_avail)
        _hydro_feat = "满发" if _hu >= 0.9 else f"出力{_hu*100:.0f}%"
    if hydro_day_match:
        hg = hydro_day_match.groups()
        lines.append(f"水电       {hg[0]} MW      {hg[1]}          {hg[2]}     {_hydro_feat}")
    if fire_day_match:
        fg = fire_day_match.groups()
        lines.append(f"火电       {fg[0]} MW      {fg[1]}          {fg[2]}     {_waved}")
    if solar_day_match:
        sg = solar_day_match.groups()
        lines.append(f"光伏       {sg[0]} MW      {sg[1]}          0(夜间)    {_pv_feat}")
    if wind_day_match:
        wg = wind_day_match.groups()
        lines.append(f"风电       {wg[0]} MW      {wg[1]}            {wg[2]}     {_wind_feat}")
    if load_day_match:
        lg = load_day_match.groups()
        _pt = f"({lg[2]})" if len(lg) > 2 and lg[2] else ""
        lines.append(f"负荷      {lg[0]} MW     {lg[1]}{_pt}     {lg[3] if len(lg) > 3 else '—'}     —")
    lines.append("")
    lines.append("【数据表:昨日偏差】")
    lines.append("项目          实际值        预测值        偏差        判断")
    if load_act_match:
        lg = load_act_match.groups()
        lines.append(f"负荷          {lg[0]} MW     {lg[1]} MW    {lg[2]}%     {_dev_judge(float(lg[2]))}")
    if hydro_act_match:
        hg = hydro_act_match.groups()
        lines.append(f"水电          {hg[0]} MW     {hg[1]} MW   {hg[2]}%     {_dev_judge(float(hg[2]))}")
    if solar_act_match:
        sg = solar_act_match.groups()
        lines.append(f"光伏          {sg[0]} MW     {sg[1]} MW   {sg[2]}%     {_dev_judge(float(sg[2]))}")
    if wind_act_match:
        wg = wind_act_match.groups()
        lines.append(f"风电          {wg[0]} MW      {wg[1]} MW   {wg[2]}%     {_dev_judge(float(wg[2]))}")
    if nonmkt_act:
        _nm_a, _nm_f = int(nonmkt_act[0]), int(nonmkt_act[1])
        _nm_dev = (_nm_a - _nm_f) / _nm_f * 100 if _nm_f else None
        if _nm_dev is not None:
            lines.append(f"非市场化       {_nm_a} MW     {_nm_f} MW   {_nm_dev:+.1f}%     {_dev_judge(_nm_dev)}")
        else:
            lines.append(f"非市场化       {_nm_a} MW     {_nm_f} MW   —     —")
    lines.append("")
    # 亮点=最接近预测的电源，警示=偏差最大的电源，方向按符号动态生成
    _dev_items = []
    if load_act_match: _dev_items.append(("负荷", float(load_act_match.group(3))))
    if hydro_act_match: _dev_items.append(("水电", float(hydro_act_match.group(3))))
    if solar_act_match: _dev_items.append(("光伏", float(solar_act_match.group(3))))
    if wind_act_match: _dev_items.append(("风电", float(wind_act_match.group(3))))
    if _dev_items:
        _best = min(_dev_items, key=lambda x: abs(x[1]))
        _worst = max(_dev_items, key=lambda x: abs(x[1]))
        lines.append(f"偏差亮点：{_best[0]}偏差{_best[1]:+.1f}%，与预测最接近。")
        _w_dir = "高于" if _worst[1] > 0 else "低于"
        lines.append(f"偏差警示：{_worst[0]}实际{_w_dir}预测{abs(_worst[1]):.1f}%。")
    lines.append("")
    if isinstance(clear_dev, tuple) and len(clear_dev) >= 2 and clear_dev[0].isdigit():
        lines.append("4.4 出清偏差")
        cd0, cd1 = int(clear_dev[0]), int(clear_dev[1])
        _cd_diff = cd1 - cd0   # 统一口径：日内较日前（2026-09-23与售电侧对齐）
        _cd_dir = "↑" if _cd_diff > 0 else ("↓" if _cd_diff < 0 else "→")
        _cd_pct = (_cd_diff / cd0 * 100) if cd0 else 0
        lines.append(f"日前出清{cd0} MW vs 日内出清{cd1} MW，日内较日前{_cd_dir}{abs(_cd_diff)}MW({_cd_pct:+.1f}%)")
        lines.append("")
    else:
        lines.append("4.4 出清偏差")
        lines.append("⚠️ 出清数据未取得（上游数据缺失），偏差暂不计算")
        lines.append("")

    # ── 五、火电出力复盘 ──
    lines.append("五、火电出力复盘（昨日）")
    lines.append("")
    lines.append("5.1 火电24小时出力")
    if fire_day_match:
        lines.append(f"火电出力{_waved}（峰{_fp}MW 谷{_fv}MW），整体处于低出力区间")
        lines.append(f"日均{fire_day_match.group(1)} MW | 峰值{_fp} MW | 谷值{_fv} MW")
    else:
        lines.append(f"日均{_disp(fire_avg, ' MW')} | 峰谷数据不足")
    # 火电出力定性（2026-09-23审计：旧版为无条件固定句，改为按负载率动态判断）
    _tl_val = None
    try:
        _tl_val = float(thermal_load) if thermal_load else None
    except (ValueError, TypeError):
        _tl_val = None
    if _tl_val is not None and _tl_val < 40:
        lines.append(f"→ 火电负载率{_tl_val:.0f}%低位——水电挤压下保持最小开机")
    elif _tl_val is not None:
        lines.append(f"→ 火电负载率{_tl_val:.0f}%，日内出力水平见上表")
    else:
        lines.append("→ 火电负载率未取得")
    lines.append("")
    lines.append("5.2 火电 vs 水电出力")
    if hydro_actual_ok:
        lines.append(f"火电{fire_avg} MW | 水电{hydro_actual} MW | 水火比 1:{ratio_str}")
        lines.append(f"→ 水电是火电的{ratio_str}倍，火电在系统中几乎无存在感")
    else:
        lines.append(f"火电{fire_avg} MW | 水电未取得 | 水火比暂不计算")
        lines.append("→ 水电实际出力数据未取得（上游数据缺失），水火比待数据恢复后补充")
    lines.append("")
    lines.append("【数据表:火电开机趋势】")
    lines.append("5.3 火电开机趋势（近7日）")
    lines.append(_six_date_str)  # 2026-09-27统一：窗口截至昨日
    if trend_days:
        parts_t = trend_days.split("→")
        # 2026-09-27：序列改截至昨日，去掉原"（今日N台）"后缀避免与序列末日混淆
        lines.append("  ".join(p.strip() for p in parts_t[:7]))
    else:
        # 数据缺失：显式未取得（禁止硬编码兜底值）
        lines.append(f"⚠️ 火电开机趋势数据未取得（上游数据缺失），本表暂不提供")
    # 趋势结论动态生成（旧版写死"连续7日持平，历史最低水平"，与逐日数据矛盾）
    if _fire_vals and len(set(_fire_vals)) == 1:
        lines.append("趋势：连续7日持平")
    elif _fire_vals:
        lines.append(f"趋势：近7日{_fire_vals[0]}→{_fire_vals[-1]}MW")
    else:
        lines.append("趋势：数据不足")
    lines.append("")

    # ── 六、趋势仪表盘 ──
    lines.append(f"六、趋势仪表盘（近7日 {_six_range}）")
    lines.append("")
    lines.append(f"指标               {_six_date_str}   变化")
    # 🔴 修复6: 趋势仪表盘数据提取
    trend_lines_map = {
        "电价": r"电价:\s*([\d→↑↓%元/MWh\s]+)",
        "水电占比": r"水电占比:\s*([\d→↑↓%\s]+)",
        "来水指数": r"(?<!综合)来水指数:\s*([\d.→↑↓\s%持平]+)",  # (?<!综合)防先命中"综合来水指数"表头（2026-09-23修复）
        "负荷": r"负荷(?:（预测）)?:\s*([\d→↑↓%\s]+) MW",
        "新能源": r"新能源(?:（预测）)?:\s*([\d→↑↓%\s]+) MW",
        "滚动均价": r"滚动均价:\s*([\d→↑↓%\s]+) 元/MWh",
        "火电开机": r"火电开机:\s*([\d→↑↓%→\s持平]+)",
    }
    for tl, pat in trend_lines_map.items():
        rl = ext(raw, pat, "")
        if rl: lines.append(f"  {tl}: {rl.strip()}")
    lines.append("")
    # 来水偏差
    if hydro_dev_line:
        lines.append("【数据表:来水偏差】")
        lines.append(f"  来水偏差：{hydro_dev_line}")
        lines.append("")
    else:
        lines.append("来水偏差：未取得（上游数据缺失）")
        lines.append("")

    # ── 七、月内交易参考 ──
    lines.append("七、月内交易参考")
    lines.append("")
    lines.append("7.1 滚动交易行情（D+2~D+4）")
    lines.append("合约日        均价        价格范围")
    # 标的日 = 归档场次日 + 2/3/4（2026-09-23审计修复：旧版用"报告日+2/3/4"→错位1天）
    try:
        _dt_base = datetime.strptime(_roll_base, "%Y-%m-%d") if _roll_base else datetime.strptime(date_str, "%Y-%m-%d")
    except (ValueError, TypeError):
        _dt_base = datetime.now()
    _d2 = _dt_base + timedelta(days=2)
    _d3 = _dt_base + timedelta(days=3)
    _d4 = _dt_base + timedelta(days=4)
    import calendar
    _last_day = calendar.monthrange(_dt_base.year, _dt_base.month)[1]
    for label, dt, pavg, _rk in [("D+2", _d2, _d2_avg, "_d2_avg"), ("D+3", _d3, _d3_avg, "_d3_avg"), ("D+4", _d4, _d4_avg, "_d4_avg")]:
        d_str = f"{dt.month}/{dt.day}"
        _rg = _rng_map.get(_rk, "-") if pavg else "-"
        lines.append(f"{label}({d_str})    {'—' if not pavg else pavg}         {_rg}")
    lines.append(f"滚动加权均价：{_disp(rolling_avg)}")
    lines.append("")
    lines.append("7.2 连续交易（D+5~月底）")
    lines.append(f"标的日       均价        价格范围")
    lines.append(f"{_dt_base.month}/{_last_day}        {'—' if not _cont_avg else _cont_avg}         -")
    lines.append("")
    lines.append("7.3 价格对比")
    lines.append("市场类型        价格        与现货价差")
    lines.append(f"现货（昨日）     {_disp(avg_price)}         —")
    lines.append(f"滚动D+2~D+4     {_disp(rolling_avg)}        {_spread_str(spread) if spread is not None else '—'}")
    lines.append(f"月度交易价格     {_disp(monthly_price)}        {_spread_str(monthly_int - spot_int) if (monthly_int is not None and spot_int is not None) else '—'}")
    lines.append("")

    # ── 八、水电占比与竞争空间 ──
    lines.append("八、水电占负荷与竞争空间（昨日逐时）")
    lines.append("")
    comp_data = get_competition_data(yesterday_str)
    if comp_data:
        lines.append("时段       负荷(MW)   水电(MW)   占负荷%   净缺口(MW)   竞争判断")
        for cd in comp_data:
            gap_str = f"+{cd['gap']}" if cd['gap'] >= 0 else str(cd['gap'])
            lines.append(f"{cd['hour']:02d}:00    {cd['load']:,}    {cd['hydro']:,}     {cd['pct']}%   {gap_str:>8}   {cd['judge']}")
    else:
        lines.append("⚠️ 逐时竞争空间数据未取得（上游API不可用），本板块暂不提供逐时表")
        log.warning("  竞争空间API不可用，输出'未取得'占位（禁止模拟数据）")
    lines.append("")
    lines.append("省间受入参考：")
    if debao and debao.isdigit() and int(debao) == 0:
        lines.append("德宝直流：0MW（无潮流·疑停报待核）")
    else:
        lines.append(f"德宝直流：{_debao_dir or '—'} {_disp(debao, 'MW')}")
    _net_m = re.search(r"省间受入\(不含送出\)[:：].*?合计([\d,]+)MW", raw)
    lines.append("省间受入(不含送出)合计：" + (f"{_net_m.group(1)}MW" if _net_m else "未取得（销售侧合计缺失）"))
    lines.append("")
    lines.append("关键时段：")
    # 从comp_data动态生成关键时段结论
    if comp_data:
        # 找有竞争空间的时段
        space_hours = [cd for cd in comp_data if cd['judge'] == "有空间⚡"]
        if space_hours:
            gaps = [cd['gap'] for cd in space_hours]
            pcts = [cd['pct'] for cd in space_hours]
            h_start = space_hours[0]['hour']
            h_end = space_hours[-1]['hour']
            lines.append(f"  有竞争空间：{h_start:02d}-{h_end:02d}时，净缺口+{min(gaps)}~+{max(gaps)} MW，水电占负荷{min(pcts)}-{max(pcts)}%")
        # 找供给最过剩的时段
        worst = min(comp_data, key=lambda cd: cd['gap'])
        lines.append(f"  供给最过剩：{worst['hour']:02d}时净缺口{worst['gap']} MW")
        # 电价最高/最低从API取（hourly可能含None，先过滤）
        if hourly:
            valid_p = [p for p in hourly if p is not None]
            if valid_p:
                hp = max(valid_p)
                lp = min(valid_p)
                hh = next(i for i, v in enumerate(hourly) if v is not None and v == hp)
                lh = next(i for i, v in enumerate(hourly) if v is not None and v == lp)
                lines.append(f"  电价最高：{hh:02d}时{hp}元（小时均值）")
                lines.append(f"  电价最低：{lh:02d}时{lp}元（小时均值）")
    else:
        # API不可用：不编造逐时数字
        lines.append("  ⚠️ 竞争空间API不可用，逐时数据无法提供")
        if hourly:
            valid_p = [p for p in hourly if p is not None]
            if valid_p:
                hp = max(valid_p)
                lp = min(valid_p)
                hh = next(i for i, v in enumerate(hourly) if v is not None and v == hp)
                lh = next(i for i, v in enumerate(hourly) if v is not None and v == lp)
                lines.append(f"  电价最高：{hh:02d}时{hp}元（小时均值）")
                lines.append(f"  电价最低：{lh:02d}时{lp}元（小时均值）")
            else:
                lines.append("  ⚠️ 电价数据不可用")
        else:
            lines.append("  ⚠️ 电价数据不可用")
    lines.append("")

    # ── 九、检修与断面信息 ──
    lines.append("九、检修与断面信息")
    lines.append("")
    lines.append("9.1 机组检修")
    lines.append(f"火电：{thermal_maint}")
    lines.append(f"水电：{hydro_maint}")
    lines.append(f"光伏：{solar_maint}")
    lines.append("")
    lines.append("9.2 线路与主变检修")
    lines.append(f"线路：{line_maint}")
    lines.append(f"主变：{trans_maint}")
    lines.append("")
    lines.append("9.3 断面信息（昨日峰值）")
    sec_block = block(raw, "【断面·昨日】", "【断面·容量】")
    if sec_block:
        for sl in sec_block.split("\n"):
            lines.append(sl.strip())
    cap_block = ext(raw, r"【断面·容量】([\s\S]*?)(?=━━━|$)", "")
    if cap_block:
        for cl in cap_block.strip().split("\n"):
            cl = cl.strip()
            if cl: lines.append(cl)
    lines.append("")

    # ── 十、昨日市场参考 ──
    lines.append("十、昨日市场参考")
    lines.append("")
    lines.append("10.1 价格参考")
    if calc_avg is not None:
        lines.append(f"全天均价：{calc_avg}元/MWh")
    else:
        lines.append("全天均价：未取得（上游价格数据缺失）")
    if hourly:
        valid_p = [p for p in hourly if p is not None]
        if valid_p:
            hp = max(valid_p); lp = min(valid_p)
            hh = next(i for i, v in enumerate(hourly) if v is not None and v == hp)
            lh = next(i for i, v in enumerate(hourly) if v is not None and v == lp)
            if _raw_hp is not None:
                lines.append(f"最高价：{_raw_hp:.0f}元 @ {_raw_ht}（96点）")
                lines.append(f"最低价：{_raw_lp:.0f}元 @ {_raw_lt}（96点）")
            else:
                lines.append(f"最高价：{int(hp)}元 @ {hh:02d}时（小时均值）")
                lines.append(f"最低价：{int(lp)}元 @ {lh:02d}时（小时均值）")
    lines.append("")
    lines.append("10.2 月内合约参考")
    lines.append(f"滚动加权均价（D+2~D+4）：{_disp(rolling_avg)}")
    lines.append(f"月度交易价格：{_disp(monthly_price)}")
    if spread is not None:
        lines.append(f"现货与滚动价差：{spread}元（{'滚动升水现货' if spread > 0 else ('滚动贴水现货' if spread < 0 else '价差持平')}）")
    else:
        lines.append("现货与滚动价差：未取得（现货或滚动价格缺失）")
    lines.append("")
    lines.append("10.3 竞争格局参考")
    lines.append("时段        电价(MWh)   净缺口(MW)    水电占负荷")
    if comp_data:
        # 按时段聚合
        periods = [("00-08时", 0, 8), ("08-10时", 8, 10), ("10-15时", 10, 15),
                   ("15-18时", 15, 18), ("18-22时", 18, 22), ("22-24时", 22, 24)]
        for pname, pstart, pend in periods:
            pdata = [cd for cd in comp_data if pstart <= cd['hour'] < pend]
            if not pdata:
                continue
            # 电价范围从hourly取（如果是昨天的）
            if hourly:
                ph = [hourly[cd['hour']] for cd in pdata if cd['hour'] < len(hourly) and hourly[cd['hour']] is not None]
                prange = f"{int(min(ph))}-{int(max(ph))}" if ph else "-"
            else:
                prange = "-"
            gaps = [cd['gap'] for cd in pdata]
            pcts = [cd['pct'] for cd in pdata]
            lines.append(f"{pname}    {prange:>8}   {min(gaps):,}~{max(gaps):,}   {min(pcts)}-{max(pcts)}%")
    else:
        lines.append("⚠️ 逐时数据未取得（上游API不可用），竞争格局参考暂不提供")
    lines.append("")
    lines.append("───")
    lines.append("四川省数据开放平台 + 国网元数据")
    lines.append("编制单位：发电侧交易分析组")

    result = "\n".join(lines)
    write_file(GEN_TXT, result)
    log.info(f"发电侧txt生成完成: {len(result)}字符, {len(lines)}行")
    return result

if __name__ == "__main__":
    gen_txt()
    print(f"\n✓ 发电侧txt: {GEN_TXT}")

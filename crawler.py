import datetime
import os
from concurrent.futures import ThreadPoolExecutor, as_completed
import shutil
import subprocess
import tempfile
from decimal import Decimal, ROUND_HALF_UP
import json
import re
import requests
from bs4 import BeautifulSoup

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    )
}

# 原站仅发布区域参考价。区间取中点，保留原文、单位和可核实的报价日期。
SCRAP_TARGETS = {
    "型材铝": (r"废型材铝", 2, 18),
    "304 不锈钢": (r"304不锈钢废料", 1, 14),
    "光亮紫铜线": (r"光亮紫?铜线?", 20, 80),
    "黄铜统货": (r"黄杂铜|黄铜统货|统黄铜", 10, 50),
    "重废/钢筋头": (r"重废|钢筋切头|钢筋头", 0.5, 5),
    "黄板纸箱(A级)": (r"干净无杂质的瓦楞黄板纸|干净无湿[^。；]{0,20}黄板纸箱|A级黄板纸箱?", 0.2, 2.5),
}

# 生意社现期表（https://www.100ppi.com/sf/）目标金属现货品种
PPI_SPOT_TARGETS = {
    "铜": ("铜现货", "生意社现期表 · 铜"),
    "铝": ("铝现货", "生意社现期表 · 铝"),
    "锌": ("锌现货", "生意社现期表 · 锌"),
    "铅": ("铅现货", "生意社现期表 · 铅"),
    "镍": ("镍现货", "生意社现期表 · 镍"),
    "锡": ("锡现货", "生意社现期表 · 锡"),
    "不锈钢": ("不锈钢现货", "生意社现期表 · 不锈钢"),
    "螺纹钢": ("螺纹钢现货", "生意社现期表 · 螺纹钢"),
    "热轧卷板": ("热轧卷板现货", "生意社现期表 · 热轧卷板"),
}

# 长江有色金属网手机版现货目标品种（备用/补充）
CCMN_SPOT_TARGETS = [
    ("1#铜", "长江现货 1#铜", "铜"),
    ("A00铝", "长江现货 A00铝", "铝"),
    ("0#锌", "长江现货 0#锌", "锌"),
    ("1#铅", "长江现货 1#铅", "铅"),
    ("1#镍", "长江现货 1#镍", "镍"),
    ("1#锡", "长江现货 1#锡", "锡"),
    ("铝合金ADC12", "长江现货 铝合金ADC12", "铝合金"),
    ("压铸锌合金锭", "长江现货 压铸锌合金锭", "锌合金"),
]

# 新浪财经国内期货主力连续合约（上期所 SHFE）
SINA_FUTURES_SYMBOLS = [
    ("nf_CU0", "沪铜主力", "上期所主力"),
    ("nf_AL0", "沪铝主力", "上期所主力"),
    ("nf_ZN0", "沪锌主力", "上期所主力"),
    ("nf_PB0", "沪铅主力", "上期所主力"),
    ("nf_NI0", "沪镍主力", "上期所主力"),
    ("nf_SN0", "沪锡主力", "上期所主力"),
    ("nf_SS0", "不锈钢主力", "上期所主力"),
    ("nf_RB0", "螺纹钢主力", "上期所主力"),
]


def parse_scrap_article(html, url, today):
    soup = BeautifulSoup(html, "html.parser")
    body = soup.select_one(".News_s_l_33")
    stamp = re.search(r"更新(?:日期|时间)[：:]\s*(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)", soup.get_text())
    if not body or not stamp or stamp[1][:10] != today:
        return {}
    text = re.sub(r"[\s\u200b-\u200d,]", "", body.get_text())
    # 部分旧文章会重新发布，不用更新时间覆盖正文的旧行情。
    confirmed = False
    for year, month, day in re.findall(r"(?:(20\d\d)年)?(\d{1,2})月(?:(\d{1,2})日)?", text):
        confirmed |= bool(year and day)
        if (year and year != today[:4]) or int(month) != int(today[5:7]) or (day and int(day) != int(today[8:])):
            return {}
    for date in re.findall(r"20\d\d[-/]\d{1,2}[-/]\d{1,2}", text):
        if date.replace("/", "-") != today:
            return {}
        confirmed = True
    found = {}
    for name, (pattern, lower, upper) in SCRAP_TARGETS.items():
        match = re.search(
            rf"({pattern})[^。；！?？元]{{0,55}}?(?<![\d.])(\d+(?:\.\d+)?)"
            r"(?:[-~～–至](\d+(?:\.\d+)?))?元(?:/|一|每)(斤|公斤|千克|吨)", text)
        if not match:
            continue
        grade, low, high, unit = match.groups()
        scale = {"斤": 1, "公斤": 2, "千克": 2, "吨": 2000}[unit]
        lo, hi = Decimal(low) / scale, Decimal(high or low) / scale
        if not Decimal(str(lower)) <= lo <= hi <= Decimal(str(upper)):
            continue
        found[name] = dict(low=float(lo), high=float(hi), unit="元/斤",
                           avg=float(((lo + hi) / 2).quantize(Decimal("0.01"), ROUND_HALF_UP)),
                           source=url, title=soup.title.get_text(strip=True) if soup.title else "",
                           date=today if confirmed else None, quote=match[0], grade=grade)
    return found


ZZ91_URL = "https://jiage.zz91.com/"
ZZ91_NAMES = {
    "光亮铜": "光亮紫铜线", "光亮紫铜线": "光亮紫铜线", "黄杂铜": "黄铜统货",
    "黄铜统货": "黄铜统货", "重废": "重废/钢筋头", "A级黄板纸": "黄板纸箱(A级)",
    "型材铝": "型材铝", "304不锈钢废料": "304 不锈钢",
}


def parse_zz91(html, today):
    """91 再生首页按元/吨列价。同日同品种取样本均价，不混入不同等级。"""
    groups = {}
    seen = set()
    for a in BeautifulSoup(html, "html.parser").select("li .li1 a.label[href]"):
        name = a.get_text(strip=True)
        key = ZZ91_NAMES.get(name)
        row = a.find_parent("li")
        date = row.select_one(".li2 .time")
        price = row.select_one(".li1 p")
        if not key or not date or not price or date.get_text(strip=True) != today:
            continue
        m = re.fullmatch(r"价格[：:]\s*(\d+(?:\.\d+)?)", price.get_text(strip=True).replace(",", ""))
        if not m or a["href"] in seen:
            continue
        value = Decimal(m[1])
        _, lower, upper = SCRAP_TARGETS[key]
        if Decimal(str(lower)) <= value / 2000 <= Decimal(str(upper)):
            seen.add(a["href"])
            groups.setdefault(key, []).append((name, value))
    result = {}
    for key, rows in groups.items():
        values = [v for _, v in rows]
        avg = sum(values) / len(values)
        result[key] = dict(source=ZZ91_URL, title="91再生 · 行情报价中心", date=today,
                           grade=rows[0][0], unit="元/斤", low=float(min(values)/2000),
                           high=float(max(values)/2000), avg=float(avg/2000),
                           samples_per_ton=[float(v) for v in values],
                           quote=f"{len(rows)} 条，均价 {avg:.2f} 元/吨")
    return result


def fetch_scrap(today):
    base = "https://www.zgfeipin.cn"
    found = {}
    with requests.Session() as session:
        session.headers.update(HEADERS)

        def read(path):
            try:
                response = session.get(base + path, timeout=10)
                response.raise_for_status()
                return response.content.decode("gb18030", errors="replace")
            except requests.RequestException as exc:
                print(f"废品站 {path} 请求失败: {exc}")
                return ""

        paths = {}
        for index in ["/expo/", "/"]:
            soup = BeautifulSoup(read(index), "html.parser")
            for a in soup.select("a[href]"):
                m = re.fullmatch(r"/(?:expo|feipinhuishou)_(\d+)_1/", a["href"])
                if m and re.search("废铜|废铁|废钢|钢筋|废纸箱|黄板纸", a.get_text()):
                    paths[a["href"]] = int(m[1])
        for path in sorted(paths, key=paths.get, reverse=True)[:12]:
            for key, item in parse_scrap_article(read(path), base + path, today).items():
                if key not in found or (item["date"] and not found[key]["date"]):
                    found[key] = item
    print(f"中国废品回收网：候选 {len(paths)} 篇，提取 {len(found)} 项")
    try:
        for attempt in range(2):
            try:
                response = requests.get(ZZ91_URL, headers=HEADERS, timeout=(6, 12))
                response.raise_for_status()
                response.encoding = response.apparent_encoding or "utf-8"
                dated = parse_zz91(response.text, today)
                print(f"91再生：{today} 报价 {len(dated)} 项")
                found.update(dated)
                break
            except requests.Timeout:
                if attempt:
                    raise
    except requests.RequestException as exc:
        print(f"91再生请求失败: {exc}")
    for key, item in found.items():
        print(f"废品 {key} {item['avg']} 元/斤 {item['date'] or '日期待核实'} {item['source']} {item['quote']}")
    return found


def parse_100ppi_spot_from_html(html, today_iso, prev_spot_map=None):
    prev_spot_map = prev_spot_map or {}
    soup = BeautifulSoup(html, "html.parser")
    full_text = re.sub(r"\s+", " ", soup.get_text(" "))
    m_date = re.search(r"(20\d{2})年(\d{1,2})月(\d{1,2})日", full_text)
    if not m_date:
        return []
    qdate = datetime.date(*map(int, m_date.groups())).isoformat()

    results = []
    seen = set()
    for tr in soup.find_all("tr"):
        cells = [re.sub(r"\s+", "", td.get_text()) for td in tr.find_all(["td", "th"])]
        if len(cells) < 2:
            continue
        commodity = cells[0]
        if commodity not in PPI_SPOT_TARGETS or commodity in seen:
            continue
        spot_str = cells[1].replace(",", "")
        m_num = re.match(r"^(\d+(?:\.\d+)?)$", spot_str)
        if not m_num:
            continue
        spot_val = round(float(m_num.group(1)), 2)
        if spot_val <= 0:
            continue

        display_name, spec = PPI_SPOT_TARGETS[commodity]
        prev_entry = prev_spot_map.get(display_name)
        if prev_entry and isinstance(prev_entry, dict):
            if prev_entry.get("date") != qdate and isinstance(prev_entry.get("avg"), (int, float)):
                prev_val = round(float(prev_entry["avg"]), 2)
            elif isinstance(prev_entry.get("prev"), (int, float)):
                prev_val = round(float(prev_entry["prev"]), 2)
            else:
                prev_val = spot_val
        else:
            prev_val = spot_val
        chg = round(spot_val - prev_val, 2)

        results.append({
            "cat": "有色现货",
            "name": display_name,
            "spec": spec,
            "low": spot_val,
            "high": spot_val,
            "avg": spot_val,
            "prev": prev_val,
            "chg": chg,
            "unit": "元/吨",
            "date": qdate,
        })
        seen.add(commodity)
    return results


def fetch_100ppi_spot(today_iso, prev_spot_map=None):
    url = "https://www.100ppi.com/sf/"
    try:
        resp = requests.get(url, headers=HEADERS, timeout=20)
        resp.encoding = resp.apparent_encoding or "utf-8"
        title_m = re.search(r"<title[^>]*>(.*?)</title>", resp.text, re.I | re.S)
        title = re.sub(r"\s+", " ", title_m.group(1)).strip() if title_m else ""
        print(f"生意社状态: HTTP {resp.status_code}, 长度 {len(resp.text)}, 标题: {title[:40]}")
        items = parse_100ppi_spot_from_html(resp.text, today_iso, prev_spot_map)
        if not items:
            chrome = shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("msedge")
            if not chrome:
                print("生意社现期表需要浏览器加载，未找到 Chrome")
                return []
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as profile:
                result = subprocess.run(
                    [chrome, "--headless", "--disable-gpu", "--no-first-run",
                     "--user-data-dir=" + profile, "--virtual-time-budget=6000", "--dump-dom", url],
                    capture_output=True, timeout=55, check=True)
            items = parse_100ppi_spot_from_html(result.stdout.decode("utf-8", "replace"), today_iso, prev_spot_map)
        print(f"生意社现货抓取到 {len(items)} 项，报价日期 {items[0]['date'] if items else '无'}")
        return items
    except Exception as e:
        print(f"生意社现货抓取失败 {url}: {e}")
        return []


def parse_ccmn_spot_from_html(html, today_iso):
    results = []
    seen = set()
    year = today_iso[:4]
    target_map = {kw: (display_name, spec) for kw, display_name, spec in CCMN_SPOT_TARGETS}
    soup = BeautifulSoup(html, "html.parser")
    links = soup.select("div#table1 a")
    if not links:
        links = soup.find_all("a")

    for a in links:
        ps = a.find_all("p", recursive=False)
        if len(ps) < 2:
            continue
        labels = ps[0].find_all("label")
        spans = ps[1].find_all("span")
        if len(labels) < 2 or len(spans) < 3:
            continue

        title_text = re.sub(r"\s+", "", labels[0].get_text().replace("\xa0", " "))
        if not title_text.startswith("长江现货"):
            continue
        keyword = title_text[len("长江现货"):].strip()
        if keyword not in target_map or keyword in seen:
            continue

        date_text = re.sub(r"\s+", "", labels[1].get_text().replace("\xa0", " "))
        m_date = re.search(r"(\d{2}-\d{2})", date_text)
        qdate = f"{year}-{m_date.group(1)}" if m_date else today_iso

        range_text = re.sub(r"\s+", "", spans[0].get_text().replace("\xa0", " ")).replace(",", "")
        m_range = re.search(r"(\d+(?:\.\d+)?)\s*-\s*(\d+(?:\.\d+)?)", range_text)
        if not m_range:
            continue
        low = float(m_range.group(1))
        high = float(m_range.group(2))

        avg_text = re.sub(r"\s+", "", spans[1].get_text().replace("\xa0", " ")).replace(",", "")
        m_avg = re.search(r"(\d+(?:\.\d+)?)", avg_text)
        if not m_avg:
            continue
        avg = float(m_avg.group(1))

        chg_text = re.sub(r"\s+", "", spans[2].get_text().replace("\xa0", " ")).replace(",", "")
        m_chg = re.search(r"([+-]?\d+(?:\.\d+)?)", chg_text)
        chg = float(m_chg.group(1)) if m_chg else 0.0

        display_name, spec = target_map[keyword]
        prev = round(avg - chg, 2)
        results.append({
            "cat": "有色现货",
            "name": display_name,
            "spec": f"长江有色现货 · {spec}",
            "low": round(low, 2),
            "high": round(high, 2),
            "avg": round(avg, 2),
            "prev": prev,
            "chg": round(chg, 2),
            "unit": "元/吨",
            "date": qdate,
        })
        seen.add(keyword)
    return results


def parse_ccmn_price_list(price_list, today_iso):
    """将长江现货 JSON 行转换为账本使用的现货字段。"""
    def _num(v, d=None):
        if v is None:
            return d
        m = re.search(r"[+-]?\d+(?:\.\d+)?", str(v).replace(",", ""))
        return float(m.group(0)) if m else d
    results, seen = [], set()
    for row in price_list:
        if not isinstance(row, dict):
            continue
        pname = str(row.get("productSortName") or row.get("productName") or row.get("prodName") or row.get("name") or row.get("varietyName") or row.get("title") or "").strip()
        norm = re.sub(r"\s+", "", pname)
        for kw, disp_name, spec in CCMN_SPOT_TARGETS:
            if kw in seen or kw != norm:
                continue
            low = _num(row.get("lowPrice") or row.get("minPrice") or row.get("low"))
            high = _num(row.get("highPrice") or row.get("maxPrice") or row.get("high"))
            avg = _num(row.get("avgPrice") or row.get("averagePrice") or row.get("avg") or row.get("price"))
            pr = row.get("priceRange")
            if (low is None or high is None) and pr:
                mr = re.search(r"(\d+(?:\.\d+)?)\s*[-~～]\s*(\d+(?:\.\d+)?)", str(pr).replace(",", ""))
                if mr:
                    low, high = float(mr.group(1)), float(mr.group(2))
            if avg is None and low is not None and high is not None:
                avg = round((low + high) / 2, 2)
            if avg is None or avg <= 0:
                continue
            low = avg if low is None else low
            high = avg if high is None else high
            chg = _num(row.get("highsLowsAmount"))
            if chg is None:
                chg = _num(row.get("riseAndFall") or row.get("change") or row.get("chg") or row.get("upDown"), 0.0)
            prev = round(avg - chg, 2)
            qraw = str(row.get("publishDate") or row.get("priceDate") or row.get("date") or row.get("createTime") or today_iso)
            md = re.search(r"(20\d{2})[-/](\d{1,2})[-/](\d{1,2})", qraw)
            qdate = f"{int(md.group(1)):04d}-{int(md.group(2)):02d}-{int(md.group(3)):02d}" if md else None
            results.append({"cat": "有色现货", "name": disp_name, "spec": f"长江有色现货 · {spec}", "low": round(low, 2), "high": round(high, 2), "avg": round(avg, 2), "prev": prev, "chg": round(chg, 2), "unit": "元/吨", "date": qdate})
            seen.add(kw)
            break
    print(f"长江现货抓取到 {len(results)} 项")
    return results


def fetch_ccmn_spot(today_iso):
    base = "https://m.ccmn.cn/mhangqing/"
    url = base + "mcjxh/"
    with requests.Session() as session:
        session.headers.update(HEADERS)
        try:
            page = session.get(url, timeout=15)
            page.raise_for_status()
            field = BeautifulSoup(page.content, "html.parser").select_one("input#marketVmid")
            vmid = (field.get("value") or "").strip() if field else ""
            if not vmid:
                print("长江现货页面缺少 marketVmid")
                return []
        except requests.RequestException as exc:
            print(f"长江现货页面请求失败: {exc}")
            return []

        session.headers.update({"Referer": url, "X-Requested-With": "XMLHttpRequest",
                                "Accept": "application/json, text/javascript, */*; q=0.01"})
        # 官网将页面 startTime 作为 POST 表单中的 publishDate 提交。
        for endpoint, method, options in [
            ("getCorpStmarketPriceList", "GET", {"params": {"marketVmid": vmid}}),
            ("getPriceListAndDateTime", "POST",
             {"data": {"marketVmid": vmid, "publishDate": today_iso}}),
        ]:
            try:
                response = session.request(method, base + endpoint, timeout=15, **options)
                response.raise_for_status()
                payload = response.json()
            except (requests.RequestException, ValueError) as exc:
                print(f"长江现货 {endpoint} 请求或解析失败: {exc}")
                continue
            if not isinstance(payload, dict):
                continue
            if payload.get("success") is False:
                print(f"长江现货 {endpoint}: {payload.get('msg')}")
                continue
            body = payload.get("body")
            rows = body.get("priceList") if isinstance(body, dict) else None
            if not isinstance(rows, list) or not rows:
                print(f"长江现货 {endpoint} 未返回有效 priceList")
                continue
            print(f"长江现货 {endpoint} priceList 共 {len(rows)} 条")
            print("长江现货样本 JSON (前2条):", json.dumps(rows[:2], ensure_ascii=False))
            items = parse_ccmn_price_list(rows, today_iso)
            if items:
                return items
    return []


def fetch_sina_futures(today_iso):
    codes = ",".join(sym for sym, _, _ in SINA_FUTURES_SYMBOLS)
    url = f"https://hq.sinajs.cn/list={codes}"
    headers = dict(HEADERS)
    headers["Referer"] = "https://finance.sina.com.cn"
    symbol_map = {sym: (name, market) for sym, name, market in SINA_FUTURES_SYMBOLS}
    results = []
    try:
        resp = requests.get(url, headers=headers, timeout=15)
        resp.encoding = "gbk"
        for line in resp.text.splitlines():
            m = re.match(r'var\s+hq_str_(\w+)="([^"]*)";', line.strip())
            if not m:
                continue
            sym, payload = m.group(1), m.group(2)
            if sym not in symbol_map or not payload:
                continue
            parts = payload.split(",")
            if len(parts) < 18:
                continue
            name, market = symbol_map[sym]
            try:
                open_p = float(parts[2]) if parts[2] else 0.0
                high_p = float(parts[3]) if parts[3] else 0.0
                low_p = float(parts[4]) if parts[4] else 0.0
                last_p = float(parts[8]) if parts[8] else 0.0
                prev_settle = float(parts[10]) if parts[10] else 0.0
                qdate = parts[17].strip() or None
            except ValueError:
                continue
            if last_p <= 0:
                continue
            if prev_settle <= 0:
                prev_settle = open_p if open_p > 0 else last_p
            chg = round(last_p - prev_settle, 2)
            if low_p <= 0:
                low_p = last_p
            if high_p <= 0:
                high_p = last_p
            results.append({
                "cat": "金属期货",
                "name": name,
                "spec": f"{market}（新浪财经）",
                "low": round(low_p, 2),
                "high": round(high_p, 2),
                "avg": round(last_p, 2),
                "prev": round(prev_settle, 2),
                "chg": chg,
                "unit": "元/吨",
                "date": qdate,
            })
        print(f"国内金属期货抓取到 {len(results)} 项")
    except Exception as e:
        print(f"新浪期货抓取失败 {url}: {e}")
    return results


from urllib.parse import urljoin

JGDDEX_LIST_URL = "http://www.jgddex.com/web/news/news_list.jsp?parentid=45&classid=66&fg=111"
JGDDEX_FALLBACK_URL = "http://www.jgddex.com/web/news/news_detail.jsp?parentid=45&classid=66&fg=111&infoid=59549"


def _parse_jgddex_date(text, today_iso):
    if not text:
        return today_iso
    m = re.search(r"(\d{4})\s*[-/年]\s*(\d{1,2})\s*[-/月]\s*(\d{1,2})\s*日?", text)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if 1 <= mo <= 12 and 1 <= d <= 31:
            return f"{y:04d}-{mo:02d}-{d:02d}"
    m = re.search(r"(\d{1,2})\s*月\s*(\d{1,2})\s*日", text)
    if m:
        mo, d = int(m.group(1)), int(m.group(2))
        if 1 <= mo <= 12 and 1 <= d <= 31:
            return f"{today_iso[:4]}-{mo:02d}-{d:02d}"
    return today_iso


def fetch_jgddex_paper(today_iso):
    targets = [
        ("纯白双胶/打印纸", "白废纸参考价", ("混合白废纸", "页子纸A级", "页子纸"), 1000.0, 3500.0),
        ("混合杂纸", "混合废纸参考价", ("混合废纸(统货)", "混合废纸（统货）", "混合废纸", "废杂纸", "大统货", "统货"), 800.0, 2500.0),
    ]
    candidate_urls = []
    try:
        resp = requests.get(JGDDEX_LIST_URL, headers=HEADERS, timeout=15)
        resp.encoding = resp.apparent_encoding or "utf-8"
        soup = BeautifulSoup(resp.text, "html.parser")
        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            if "news_detail.jsp" in href and "infoid=" in href:
                full = urljoin(JGDDEX_LIST_URL, href)
                if full not in candidate_urls:
                    candidate_urls.append(full)
    except Exception as e:
        print(f"金光大道纸业列表页抓取失败: {e}")
    if JGDDEX_FALLBACK_URL not in candidate_urls:
        candidate_urls.append(JGDDEX_FALLBACK_URL)
    found = {}
    for detail_url in candidate_urls[:5]:
        try:
            resp = requests.get(detail_url, headers=HEADERS, timeout=15)
            resp.encoding = resp.apparent_encoding or "utf-8"
            soup = BeautifulSoup(resp.text, "html.parser")
            text = soup.get_text(" ", strip=True)
            qdate = _parse_jgddex_date(text, today_iso)
            for disp_name, spec, keywords, lo_b, hi_b in targets:
                if disp_name in found:
                    continue
                for kw in keywords:
                    pat = re.escape(kw) + r"[^\d]{0,30}(\d{3,4}(?:\.\d+)?)(?:\s*[-~至–—]\s*(\d{3,4}(?:\.\d+)?))?"
                    m = re.search(pat, text)
                    if not m:
                        continue
                    p1 = round(float(m.group(1)), 2)
                    p2 = round(float(m.group(2)), 2) if m.group(2) else p1
                    low_p, high_p = min(p1, p2), max(p1, p2)
                    avg_p = round((low_p + high_p) / 2.0, 2)
                    if lo_b <= avg_p <= hi_b:
                        found[disp_name] = {"cat": "废旧纸类", "name": disp_name, "spec": spec, "low": low_p, "high": high_p, "avg": avg_p, "prev": avg_p, "chg": 0.0, "unit": "元/吨", "date": qdate, "source": "金光大道纸业", "source_url": detail_url}
                        print(f"金光大道纸业抓取成功: {disp_name} ({kw}) {avg_p} 元/吨 ({qdate})")
                        break
            if len(found) == len(targets):
                break
        except Exception as e:
            print(f"金光大道纸业详情页抓取失败 {detail_url}: {e}")
    return list(found.values())


def main():
    today = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).date().isoformat()
    try:
        with open("data.json", "r", encoding="utf-8") as f:
            store = json.load(f)
    except FileNotFoundError:
        store = {"updated": today, "prices": {}, "history": {}, "futures": [], "spot": []}

    store.setdefault("prices", {})
    store.setdefault("history", {})
    store.setdefault("futures", [])
    store.setdefault("spot", [])

    prev_spot_map = {
        it["name"]: it for it in store["spot"] if isinstance(it, dict) and "name" in it
    }

    # 1. 废品回收参考价（元/斤）
    quotes = fetch_scrap(today)
    # 同一报价日内允许复用已核实的数据。次日绝不顺延。
    for name, previous in store.get("scrap_quotes", {}).items():
        if (name in SCRAP_TARGETS and previous.get("date") == today
                and quotes.get(name, {}).get("date") != today
                and store["prices"].get(name) == previous.get("avg")
                and previous.get("unit") == "元/斤"):
            quotes[name] = previous
            print(f"保留同日报价 {name} {today} {previous.get('source')}")
    store["scrap_quotes"] = quotes
    latest_scrap = {name: item["avg"] for name, item in quotes.items() if item["date"] == today}
    store["prices"] = {name: latest_scrap.get(name) for name in SCRAP_TARGETS}

    # 2. 国内金属现货（每天更新2次：开盘 & 收盘；午盘保留现货不覆盖）
    slot, should_update_spot = get_run_slot(today)
    spot_hist_data = load_spot_history(today)
    copper_hist = spot_hist_data.get("items", {}).get("铜现货", [])
    need_backfill = not isinstance(copper_hist, list) or len(copper_hist) < 100
    if should_update_spot or need_backfill:
        spot_items = fetch_100ppi_spot(today, prev_spot_map)
        ccmn_items = fetch_ccmn_spot(today)
        if ccmn_items:
            seen_names = {it["name"] for it in spot_items}
            for it in ccmn_items:
                if it["name"] not in seen_names:
                    spot_items.append(it)
        if spot_items:
            for it in spot_items:
                old_it = prev_spot_map.get(it["name"], {})
                same_day = old_it.get("date") == it.get("date")
                if slot == "open":
                    it["open"] = it["avg"]
                    if same_day and isinstance(old_it.get("close"), (int, float)):
                        it["close"] = old_it["close"]
                elif slot == "close":
                    it["close"] = it["avg"]
                    if same_day and isinstance(old_it.get("open"), (int, float)):
                        it["open"] = old_it["open"]
                    else:
                        it["open"] = it["avg"]
                it["slot"] = slot
            store["spot"] = spot_items
        else:
            print(f"[{today}] 现货本次未抓到新数据，保留上一批")
    else:
        print(f"[{today}] 当前为午盘时段({slot})，现货保持开盘/上次报价不变")

    # 3. 国内金属期货主力（上期所，元/吨）
    futures_items = fetch_sina_futures(today)
    store["futures"] = futures_items

    store["updated"] = today
    hist_entry = dict(latest_scrap)
    for it in store["spot"] + store["futures"]:
        if it.get("date") == today:
            hist_entry[it["name"]] = it["avg"]
    store["history"][today] = hist_entry
    keep_dates = sorted(store["history"].keys())[-30:]
    store["history"] = {d: store["history"][d] for d in keep_dates}
    # 4. 新增：佛山金属废料（长江有色，元/吨）
    ccmn_scrap = fetch_ccmn_scrap(today)
    ccmn_scrap = merge_keep_last_real(ccmn_scrap, store.get("ccmn_scrap", [])); store["ccmn_scrap"] = ccmn_scrap
    for it in ccmn_scrap:
        if it.get("date") == today:
            store["history"][today][it["name"]] = it["avg"]

    # 5. 新增：国际 LME 期货（新浪财经，美元/吨），追加至 futures 并单独保留 lme
    lme_items = fetch_sina_lme_futures(today)
    store["lme"] = lme_items
    if lme_items:
        store["futures"] = store["futures"] + lme_items
        for it in lme_items:
            if it.get("date") == today:
                store["history"][today][it["name"]] = it["avg"]

    # 6. 新增：百川盈孚废旧黄板纸（元/吨）
    paper_items = merge_keep_last_real(fetch_baiinfo_paper(today) + fetch_jgddex_paper(today), store.get("waste_paper", [])); store["waste_paper"] = paper_items; plastic_items = merge_keep_last_real(fetch_plastics(today), store.get("plastics", [])); store["plastics"] = plastic_items; [store["history"][today].__setitem__(it["name"], it["avg"]) for it in paper_items + plastic_items if it.get("date") == today]; print(f"[{today}] 废纸汇总: {len(paper_items)} 项, 样本: {json.dumps(paper_items[:2], ensure_ascii=False)}"); print(f"[{today}] 塑料汇总: {len(plastic_items)} 项, 样本: {json.dumps(plastic_items[:2], ensure_ascii=False)}"); paper_item = None
    if paper_item:
        store["waste_paper"] = paper_item
        if paper_item.get("date") == today:
            store["history"][today][paper_item["name"]] = paper_item["avg"]
    print(f"[{today}] 新增源汇总：佛山废料 {len(ccmn_scrap)} 项，LME国际期货 {len(lme_items)} 项，废旧黄板纸 {'1' if paper_item else '0'} 项")

    
    # 7. 国内金属期货主力近 1 年历史日 K（新浪财经）
    futures_history_items = fetch_domestic_futures_history_1y(today)
    futures_history = {
        "updated": today,
        "items": futures_history_items,
    }
    with open("futures_history.json", "w", encoding="utf-8") as f_hist:
        json.dump(futures_history, f_hist, ensure_ascii=False, separators=(",", ":"))
    print(f"[{today}] 已写入 futures_history.json，共 {len(futures_history_items)} 个品种")

    # 8. 国内金属现货近 1 年历史（spot_history.json）
    spot_hist_items = update_spot_history(today, store["spot"], spot_hist_data, slot, need_backfill)
    with open("spot_history.json", "w", encoding="utf-8") as f_sh:
        json.dump({"updated": today, "items": spot_hist_items}, f_sh, ensure_ascii=False, separators=(",", ":"))
    print(f"[{today}] 已写入 spot_history.json，共 {len(spot_hist_items)} 个品种")

    # 9. 废品回收价近 1 年历史（scrap_history.json）+ 尝试回填生意社废钢/废纸与金光大道废纸历史
    scrap_hist_data = load_scrap_history(today)
    scrap_hist_items = update_scrap_history(
        today,
        store.get("ccmn_scrap", []),
        store.get("waste_paper", []),
        store.get("plastics", []),
        scrap_hist_data,
    )
    with open("scrap_history.json", "w", encoding="utf-8") as f_sc:
        json.dump({"updated": today, "items": scrap_hist_items}, f_sc, ensure_ascii=False, separators=(",", ":"))
    print(f"[{today}] 已写入 scrap_history.json，共 {len(scrap_hist_items)} 个品种")

    with open("data.json", "w", encoding="utf-8") as f:
        json.dump(store, f, ensure_ascii=False, indent=2)

    print(
        f"[{today}] 完成：废品更新 {len(latest_scrap)} 项，"
        f"现货 {len(store['spot'])} 项，期货 {len(store['futures'])} 项"
    )

SINA_LME_SYMBOLS = [("hf_CAD", "伦铜", "LME国际"), ("hf_AHD", "伦铝", "LME国际"), ("hf_ZSD", "伦锌", "LME国际"), ("hf_PBD", "伦铅", "LME国际"), ("hf_NID", "伦镍", "LME国际"), ("hf_SND", "伦锡", "LME国际")]
CCMN_SCRAP_TARGETS = [("1#\u5149\u4eae\u94dc\u7ebf", "\u5149\u4eae\u7d2b\u94dc\u7ebf", "1#\u5149\u4eae\u94dc\u7ebf"),("\u9ec4\u6742\u94dc", "\u9ec4\u6742\u94dc", "\u9ec4\u6742\u94dc"),("\u56fd\u4ea7\u6d01\u51c06063\u65e7\u6599", "\u5272\u80f6\u94dd\u7ebf/\u94dd\u578b\u6750", "\u56fd\u4ea7\u6d01\u51c06063\u65e7\u6599"),("304\u56de\u7089\u8fb9\u6599", "304\u56de\u7089\u8fb9\u6599", "304\u56de\u7089\u8fb9\u6599"),("\u91cd\u5e9f(\u4f5b\u5c71)", "\u91cd\u5e9f/\u94a2\u7b4b\u5934", "\u91cd\u5e9f(\u4f5b\u5c71)"),("\u91cd\u5e9f(\u4e0a\u6d77)", "\u91cd\u5e9f/\u94a2\u7b4b\u5934", "\u91cd\u5e9f(\u4e0a\u6d77)"),("\u7834\u788e\u751f\u94dd", "\u5408\u91d1\u94dd/\u7834\u788e\u751f\u94dd", "\u7834\u788e\u751f\u94dd")]
def _to_num(v, default=None):
    if v is None: return default
    m = re.search(r"[+-]?\d+(?:\.\d+)?", str(v).replace(",", ""))
    return float(m.group(0)) if m else default
from urllib.parse import urljoin
def _baiinfo_get_item(url, disp_name, spec, today_iso, lo_b=300, hi_b=25000):
    try:
        resp = requests.get(url, headers=HEADERS, timeout=15)
        resp.encoding = resp.apparent_encoding or 'utf-8'
        soup = BeautifulSoup(resp.text, 'html.parser')
        text = soup.get_text(' ', strip=True)
        m_price = re.search(r'平均参考价格?为\s*(\d+(?:\.\d+)?)\s*元/吨', text)
        if not m_price:
            m_price = re.search(r'参考价(?:格)?(?:为|是|：|:)?\s*(\d{3,5}(?:\.\d+)?)\s*元/吨', text)
        if not m_price:
            m_price = re.search(r'(\d{3,5}(?:\.\d+)?)\s*元/吨', text)
        if not m_price:
            print(f'百川盈孚 {disp_name} 未匹配到价格 (HTTP {resp.status_code}, len={len(text)}, url={url})')
            return None, soup
        price = round(float(m_price.group(1)), 2)
        if not (lo_b <= price <= hi_b):
            print(f'百川盈孚 {disp_name} 价格超范围 {price} (url={url})')
            return None, soup
        m_date = re.search(r'(\d{1,2})月(\d{1,2})日', text)
        qdate = f'{today_iso[:4]}-{int(m_date.group(1)):02d}-{int(m_date.group(2)):02d}' if m_date else today_iso
        item = {'cat': '废旧纸类' if ('纸' in disp_name or '书' in disp_name) else '废塑料', 'name': disp_name, 'spec': spec, 'low': price, 'high': price, 'avg': price, 'prev': price, 'chg': 0.0, 'unit': '元/吨', 'date': qdate, 'source': url, 'source_url': url}
        print(f'百川盈孚抓取成功: {disp_name} {price} 元/吨 ({qdate})')
        return item, soup
    except Exception as e:
        print(f'百川盈孚 {disp_name} 抓取失败 {url}: {e}')
        return None, None
def fetch_baiinfo_paper(today_iso):
    items = []
    book_url = None
    for url, disp_name, spec in [('https://www.baiinfo.com/feizhi/feijiuhuangbanzhi', '黄板纸箱(A级)', '百川盈孚 · 全国废旧黄板纸平均参考价'), ('https://www.baiinfo.com/feizhi/feijiubaokanzhi', '旧报纸', '百川盈孚 · 全国废旧报刊纸参考价')]:
        it, soup = _baiinfo_get_item(url, disp_name, spec, today_iso, 300, 10000)
        if it:
            items.append(it)
        if soup and not book_url:
            for a in soup.find_all('a', href=True):
                t = a.get_text(strip=True)
                if '废旧书页纸' in t or '书页纸' in t:
                    book_url = urljoin(url, a['href'])
                    print(f'发现废旧书页纸链接: {t} -> {book_url}')
                    break
    if book_url:
        it, _ = _baiinfo_get_item(book_url, '书本/课本', '百川盈孚 · 废旧书页纸参考价', today_iso, 300, 10000)
        if it:
            items.append(it)
    else:
        print('未在百川盈孚废纸页面导航中找到废旧书页纸链接')
    print(f'百川盈孚废纸抓取完成: {len(items)} 项')
    return items
def fetch_plastics(today_iso):
    items = []
    pet_it, _ = _baiinfo_get_item('https://www.baiinfo.com/huaxian/zaishengjuzhi', 'PET透明瓶', '百川盈孚 · 再生PET参考价', today_iso, 1000, 20000)
    if pet_it:
        pet_it['cat'] = '废塑料'
        items.append(pet_it)
    bai_url = 'https://www.baiinfo.com/zaishengsuliao/ppzsl'
    targets = [
        (r'PE再生料市场均价\s*(\d+(?:\.\d+)?)\s*元/吨', 'HDPE白桶/洗护瓶', '百川盈孚·PE再生料参考价', 'PE再生料市场均价'),
        (r'再生ABS市场均价\s*(\d+(?:\.\d+)?)\s*元/吨', 'ABS/硬塑胶', '百川盈孚·再生ABS参考价', '再生ABS市场均价'),
        (r'PP再生市场均价\s*(\d+(?:\.\d+)?)\s*元/吨', 'PP塑料筐/周转箱', '百川盈孚·PP再生料参考价', 'PP再生市场均价'),
        (r'再生PS市场均价\s*(\d+(?:\.\d+)?)\s*元/吨', '泡沫包装', '百川盈孚·再生PS参考价', '再生PS市场均价'),
    ]
    try:
        resp = requests.get(bai_url, headers=HEADERS, timeout=15)
        resp.encoding = resp.apparent_encoding or 'utf-8'
        soup = BeautifulSoup(resp.text, 'html.parser')
        text = soup.get_text(' ', strip=True)
        print(f'百川盈孚再生料 HTTP {resp.status_code}, 长度 {len(text)}')
        m_date = re.search(r'(20\d{2})年(\d{1,2})月(\d{1,2})日', text)
        if m_date:
            qdate = f'{int(m_date.group(1)):04d}-{int(m_date.group(2)):02d}-{int(m_date.group(3)):02d}'
        else:
            m_date2 = re.search(r'(\d{1,2})月(\d{1,2})日', text)
            qdate = f'{today_iso[:4]}-{int(m_date2.group(1)):02d}-{int(m_date2.group(2)):02d}' if m_date2 else today_iso
        for pat, disp_name, spec, raw_name in targets:
            m = re.search(pat, text)
            if not m:
                print(f'百川盈孚再生料未匹配: {disp_name} ({raw_name})')
                continue
            price = round(float(m.group(1)), 2)
            if not (1000 <= price <= 30000):
                print(f'百川盈孚再生料价格超范围: {disp_name} {price}')
                continue
            items.append({'cat': '废塑料', 'name': disp_name, 'raw_name': raw_name, 'spec': spec, 'low': price, 'high': price, 'avg': price, 'prev': price, 'chg': 0.0, 'unit': '元/吨', 'date': qdate, 'source': '百川盈孚', 'source_url': bai_url})
            print(f'百川盈孚再生料抓取成功: {disp_name} {price} 元/吨 ({qdate})')
    except Exception as e:
        print(f'百川盈孚再生料抓取失败 {bai_url}: {e}')
    print(f'塑料参考价抓取完成: {len(items)} 项')
    return items
CCMN_SCRAP_MARKETS = [("mfsfl", "\u957f\u6c5f\u6709\u8272\u00b7\u4f5b\u5c71"), ("mshfl", "\u957f\u6c5f\u6709\u8272\u00b7\u4e0a\u6d77")]
def merge_keep_last_real(new_items, old_items): m = {}; _ol = old_items if isinstance(old_items, list) else ([old_items] if old_items else []); _nl = new_items if isinstance(new_items, list) else ([new_items] if new_items else []); [m.update({(x.get("source",""), x.get("raw_name") or x.get("name","")): x}) for x in _ol + _nl if isinstance(x, dict) and (x.get("avg") or 0) > 0]; return list(m.values())
def _fetch_ccmn_one(today_iso, mcode, src_name):
    base = "https://m.ccmn.cn/mhangqing/"; url = base + mcode + "/"
    with requests.Session() as session:
        session.headers.update(HEADERS)
        try:
            page = session.get(url, timeout=15)
            page.raise_for_status()
            field = BeautifulSoup(page.content, "html.parser").select_one("input#marketVmid")
            vmid = (field.get("value") or "").strip() if field else ""
            if not vmid:
                print("佛山废料页面缺少 marketVmid")
                return []
        except requests.RequestException as exc:
            print(f"佛山废料页面请求失败: {exc}")
            return []
        session.headers.update({"Referer": url, "X-Requested-With": "XMLHttpRequest", "Accept": "application/json, text/javascript, */*; q=0.01"})
        for endpoint, method, options in [("getCorpStmarketPriceList", "GET", {"params": {"marketVmid": vmid}}), ("getPriceListAndDateTime", "POST", {"data": {"marketVmid": vmid, "publishDate": today_iso}})]:
            try:
                response = session.request(method, base + endpoint, timeout=15, **options)
                response.raise_for_status()
                payload = response.json()
            except (requests.RequestException, ValueError) as exc:
                print(f"佛山废料 {endpoint} 请求或解析失败: {exc}")
                continue
            if not isinstance(payload, dict) or payload.get("success") is False:
                continue
            body = payload.get("body")
            rows = body.get("priceList") if isinstance(body, dict) else None
            if not isinstance(rows, list) or not rows:
                continue
            print(f"佛山废料 {endpoint} priceList 共 {len(rows)} 条")
            print("佛山废料样本 JSON (前2条):", json.dumps(rows[:2], ensure_ascii=False))
            results, seen_disp = [], set()
            for row in rows:
                if not isinstance(row, dict): continue
                pname = str(row.get("productSortName") or row.get("productName") or row.get("name") or "").strip()
                norm = re.sub(r"\s+", "", pname)
                for _alias in [{kw: (disp, spec) for kw, disp, spec in CCMN_SCRAP_TARGETS}]:
                    if not norm or norm in seen_disp: continue
                    disp_name, spec = _alias.get(norm, (pname, pname)); cat = "不锈钢" if ("不锈钢" in pname or any(k in pname for k in ("304", "316", "201", "202", "430"))) else "废铜" if "铜" in pname else "废铝" if ("铝" in pname or "6063" in pname or "易拉罐" in pname) else "废锌" if "锌" in pname else "废铁" if "铁" in pname else "废钢" if any(k in pname for k in ("钢", "重废", "中废", "统废", "冲花", "边角料", "刨丝")) else "废铅" if "铅" in pname else "废旧金属" 
                    low = _to_num(row.get("lowPrice") or row.get("minPrice") or row.get("low"))
                    high = _to_num(row.get("highPrice") or row.get("maxPrice") or row.get("high"))
                    avg = _to_num(row.get("avgPrice") or row.get("averagePrice") or row.get("avg") or row.get("price"))
                    if (low is None or high is None) and row.get("priceRange"):
                        mr = re.search(r"(\d+(?:\.\d+)?)\s*[-~～]\s*(\d+(?:\.\d+)?)", str(row.get("priceRange")).replace(",", ""))
                        if mr: low, high = float(mr.group(1)), float(mr.group(2))
                    if avg is None and low is not None and high is not None: avg = round((low + high) / 2, 2)
                    if avg is None or avg <= 0: continue
                    low = avg if low is None else low
                    high = avg if high is None else high
                    chg = _to_num(row.get("highsLowsAmount"))
                    if chg is None: chg = _to_num(row.get("riseAndFall") or row.get("change") or row.get("chg") or row.get("upDown"), 0.0)
                    qraw = str(row.get("publishDate") or row.get("priceDate") or row.get("date") or today_iso)
                    md = re.search(r"(20\d{2})[-/](\d{1,2})[-/](\d{1,2})", qraw)
                    qdate = f"{int(md.group(1)):04d}-{int(md.group(2)):02d}-{int(md.group(3)):02d}" if md else today_iso
                    results.append({"cat": cat, "raw_name": pname, "name": disp_name, "spec": f"长江有色 · {spec}", "low": round(low, 2), "high": round(high, 2), "avg": round(avg, 2), "prev": round(avg - chg, 2), "chg": round(chg, 2), "unit": "元/吨", "date": qdate, "source": "长江有色·佛山", "source_url": url})
                    seen_disp.add(disp_name); results[-1]["source"] = src_name
                    break
            print(f"佛山废料抓取到 {len(results)} 项")
            if results: return results
    return []
def fetch_ccmn_scrap(today_iso): out = []; [out.extend(_fetch_ccmn_one(today_iso, mc, sn)) for mc, sn in CCMN_SCRAP_MARKETS]; print(f"CCMN scrap total: {len(out)}"); return out
    
def fetch_sina_lme_futures(today_iso):
    codes = ",".join(sym for sym, _, _ in SINA_LME_SYMBOLS)
    url = f"https://hq.sinajs.cn/list={codes}"
    headers = dict(HEADERS)
    headers["Referer"] = "https://finance.sina.com.cn"
    symbol_map = {sym: (name, market) for sym, name, market in SINA_LME_SYMBOLS}
    results = []
    try:
        resp = requests.get(url, headers=headers, timeout=15)
        resp.encoding = "gbk"
        lines = [ln.strip() for ln in resp.text.splitlines() if ln.strip()]
        for raw_ln in lines[:2]:
            print(f"LME raw: {raw_ln}")
        for line in lines:
            m = re.match(r'var\s+hq_str_(\w+)="([^"]*)";', line)
            if not m:
                continue
            sym, payload = m.group(1), m.group(2)
            if sym not in symbol_map or not payload:
                continue
            parts = payload.split(",")
            if len(parts) < 13:
                continue
            name, market = symbol_map[sym]
            try:
                last_p = float(parts[0]) if parts[0] else 0.0
                high_p = float(parts[4]) if parts[4] else 0.0
                low_p = float(parts[5]) if parts[5] else 0.0
                prev_settle = float(parts[7]) if parts[7] else 0.0
                open_p = float(parts[8]) if parts[8] else 0.0
                qdate = parts[12].strip() or today_iso
            except ValueError:
                continue
            if last_p <= 0:
                continue
            if prev_settle <= 0:
                prev_settle = open_p if open_p > 0 else last_p
            if low_p <= 0:
                low_p = last_p
            if high_p <= 0:
                high_p = last_p
            chg = round(last_p - prev_settle, 2)
            results.append({
                "cat": "LME国际",
                "name": name,
                "spec": f"{market}（新浪财经）",
                "low": round(low_p, 2),
                "high": round(high_p, 2),
                "avg": round(last_p, 2),
                "prev": round(prev_settle, 2),
                "chg": chg,
                "unit": "美元/吨",
                "date": qdate,
            })
        print(f"LME国际期货抓取到 {len(results)} 项")
    except Exception as e:
        print(f"LME国际期货抓取失败 {url}: {e}")
    return results


def _old_fetch_baiinfo_paper(today_iso):
    url = "https://www.baiinfo.com/feizhi/feijiuhuangbanzhi"
    try:
        resp = requests.get(url, headers=HEADERS, timeout=15)
        resp.encoding = resp.apparent_encoding or "utf-8"
        text = BeautifulSoup(resp.text, "html.parser").get_text(" ", strip=True)
        m_price = re.search(r"全国废旧黄板纸平均参考价格为(\d+(?:\.\d+)?)元/吨", text)
        if not m_price:
            print(f"百川盈孚废纸未匹配到价格 (HTTP {resp.status_code}, 文本长度 {len(text)})")
            return None
        price = round(float(m_price.group(1)), 2)
        m_date = re.search(r"(\d{1,2})月(\d{1,2})日", text)
        qdate = f"{today_iso[:4]}-{int(m_date.group(1)):02d}-{int(m_date.group(2)):02d}" if m_date else today_iso
        item = {
            "cat": "废旧纸类",
            "name": "黄板纸(A级)",
            "spec": "百川盈孚 · 全国废旧黄板纸平均参考价",
            "low": price,
            "high": price,
            "avg": price,
            "prev": price,
            "chg": 0.0,
            "unit": "元/吨",
            "date": qdate,
            "source": url,
        }
        print(f"百川盈孚废纸抓取成功: 黄板纸(A级) {price} 元/吨 ({qdate})")
        return item
    except Exception as e:
        print(f"百川盈孚废纸抓取失败 {url}: {e}")
        return None


def fetch_domestic_futures_history_1y(today_iso):
    cutoff = (datetime.date.fromisoformat(today_iso) - datetime.timedelta(days=365)).isoformat()
    result = {}
    headers = {**HEADERS, "Referer": "https://finance.sina.com.cn/"}
    for nf_sym, name, _ in SINA_FUTURES_SYMBOLS:
        sym = nf_sym.replace("nf_", "")
        url = (
            f"https://stock2.finance.sina.com.cn/futures/api/jsonp.php/"
            f"var%20_{sym}=/InnerFuturesNewService.getDailyKLine?symbol={sym}"
        )
        try:
            resp = requests.get(url, headers=headers, timeout=15)
            resp.raise_for_status()
            text = resp.text.strip()
            start = text.find("[")
            end = text.rfind("]")
            if start == -1 or end == -1 or end <= start:
                print(f"[{today_iso}] 期货历史 {name}({sym}) 未匹配到 JSON 数组")
                result[name] = []
                continue
            rows = json.loads(text[start : end + 1])
            items = []
            for row in rows:
                d = str(row.get("d", "")).strip()
                if not d or d < cutoff:
                    continue
                items.append({
                    "d": d,
                    "o": _to_num(row.get("o")),
                    "h": _to_num(row.get("h")),
                    "l": _to_num(row.get("l")),
                    "c": _to_num(row.get("c")),
                    "v": int(_to_num(row.get("v"), 0) or 0),
                })
            items = items[-260:]
            result[name] = items
            print(f"[{today_iso}] 期货历史 {name}({sym}): {len(items)} 天")
        except Exception as e:
            print(f"[{today_iso}] 期货历史 {name}({sym}) 抓取失败: {e}")
            result[name] = []
    return result

def get_run_slot(today_iso):
    run_event = os.environ.get("RUN_EVENT", "").strip()
    run_schedule = os.environ.get("RUN_SCHEDULE", "").strip()
    if run_schedule == "5 1 * * 1-5":
        return "open", True
    if run_schedule == "30 3 * * 1-5":
        return "midday", False
    if run_schedule == "5 7 * * 1-5":
        return "close", True
    bjt_now = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8)))
    hour_min = bjt_now.hour * 60 + bjt_now.minute
    if run_event == "workflow_dispatch":
        return ("open" if hour_min < 12 * 60 else "close"), True
    if hour_min < 10 * 60 + 30:
        return "open", True
    if hour_min < 13 * 60 + 30:
        return "midday", False
    return "close", True


def load_spot_history(today_iso):
    try:
        with open("spot_history.json", "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get("items"), dict):
                return data
    except (FileNotFoundError, ValueError):
        pass
    return {"updated": today_iso, "items": {}}


def _fetch_ccmn_history_date(vmid, date_str):
    base = "https://m.ccmn.cn/mhangqing/"
    url = base + "getPriceListAndDateTime"
    headers = {
        **HEADERS,
        "Referer": base + "mcjxh/",
        "X-Requested-With": "XMLHttpRequest",
        "Accept": "application/json, text/javascript, */*; q=0.01",
    }
    try:
        r = requests.post(url, headers=headers, data={"marketVmid": vmid, "publishDate": date_str}, timeout=10)
        if r.status_code != 200:
            return date_str, []
        payload = r.json()
        if not isinstance(payload, dict) or payload.get("success") is False:
            return date_str, []
        body = payload.get("body")
        rows = body.get("priceList") if isinstance(body, dict) else None
        if not isinstance(rows, list) or not rows:
            return date_str, []
        return date_str, parse_ccmn_price_list(rows, date_str)
    except Exception:
        return date_str, []


def backfill_ccmn_spot_history_1y(today_iso, items_map):
    base = "https://m.ccmn.cn/mhangqing/"
    try:
        page = requests.get(base + "mcjxh/", headers=HEADERS, timeout=15)
        page.raise_for_status()
        field = BeautifulSoup(page.content, "html.parser").select_one("input#marketVmid")
        vmid = (field.get("value") or "").strip() if field else ""
        if not vmid:
            print("现货历史回填失败：缺少 marketVmid")
            return items_map
    except Exception as e:
        print(f"现货历史回填页面请求失败: {e}")
        return items_map

    existing_dates = set()
    for k, arr in items_map.items():
        if k.startswith("长江现货") and isinstance(arr, list):
            for rec in arr:
                if isinstance(rec, dict) and rec.get("d"):
                    existing_dates.add(rec["d"])

    today_dt = datetime.date.fromisoformat(today_iso)
    weekdays = []
    for i in range(1, 366):
        d = today_dt - datetime.timedelta(days=i)
        if d.weekday() < 5:
            ds = d.isoformat()
            if ds not in existing_dates:
                weekdays.append(ds)

    print(f"[{today_iso}] 开始回填长江现货近1年历史，待查工作日 {len(weekdays)} 天")
    added = 0
    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = [ex.submit(_fetch_ccmn_history_date, vmid, ds) for ds in weekdays]
        for fut in as_completed(futs):
            ds, rows = fut.result()
            for row in rows:
                qdate = row.get("date") or ds
                if not qdate:
                    continue
                name = row["name"]
                arr = items_map.setdefault(name, [])
                if any(x.get("d") == qdate for x in arr):
                    continue
                arr.append({
                    "d": qdate,
                    "o": row["avg"],
                    "c": row["avg"],
                    "l": row["low"],
                    "h": row["high"],
                    "avg": row["avg"],
                })
                added += 1
    print(f"[{today_iso}] 长江现货历史回填完成，新增记录 {added} 条")
    return items_map


def update_spot_history(today_iso, spot_items, spot_hist_data, slot, need_backfill):
    items_map = spot_hist_data.get("items", {})
    if need_backfill:
        items_map = backfill_100ppi_spot_history_1y(today_iso, items_map)

    for it in spot_items:
        if not isinstance(it, dict) or not it.get("name") or not isinstance(it.get("avg"), (int, float)):
            continue
        name = it["name"]
        qdate = it.get("date") or today_iso
        arr = items_map.setdefault(name, [])
        existing = next((x for x in arr if x.get("d") == qdate), None)
        if existing:
            if slot == "open":
                existing["o"] = it["avg"]
            elif slot == "close":
                existing["c"] = it["avg"]
            existing["l"] = min(existing.get("l", it["low"]), it["low"])
            existing["h"] = max(existing.get("h", it["high"]), it["high"])
            existing["avg"] = it["avg"]
        else:
            arr.append({
                "d": qdate,
                "o": it.get("open", it["avg"]),
                "c": it.get("close", it["avg"]),
                "l": it["low"],
                "h": it["high"],
                "avg": it["avg"],
            })

    cutoff = (datetime.date.fromisoformat(today_iso) - datetime.timedelta(days=365)).isoformat()
    cleaned = {}
    for name, arr in items_map.items():
        dedup = {}
        for x in arr:
            if isinstance(x, dict) and x.get("d") and x["d"] >= cutoff:
                dedup[x["d"]] = x
        cleaned[name] = [dedup[d] for d in sorted(dedup.keys())][-260:]
    return cleaned

def backfill_100ppi_spot_history_1y(today_iso, items_map):
    try:
        from selenium import webdriver
        from selenium.webdriver.chrome.options import Options
    except ImportError:
        print("未安装 selenium，跳过生意社近1年历史回填")
        return items_map

    existing_dates = {
        x.get("d")
        for x in items_map.get("铜现货", [])
        if isinstance(x, dict) and x.get("d")
    }
    today_dt = datetime.date.fromisoformat(today_iso)
    weekdays = []
    for i in range(1, 366):
        d = today_dt - datetime.timedelta(days=i)
        if d.weekday() < 5:
            ds = d.isoformat()
            if ds not in existing_dates:
                weekdays.append(ds)

    if not weekdays:
        return items_map

    print(f"[{today_iso}] 开始通过生意社回填近1年现货历史，待查工作日 {len(weekdays)} 天")
    opts = Options()
    opts.add_argument("--headless=new")
    opts.add_argument("--no-sandbox")
    opts.add_argument("--disable-dev-shm-usage")
    opts.add_argument("--disable-gpu")

    added_days = 0
    added_rows = 0
    driver = None
    try:
        driver = webdriver.Chrome(options=opts)
        driver.set_page_load_timeout(30)
        driver.get("https://www.100ppi.com/sf/")
        import time
        time.sleep(3)

        # 分批在同源浏览器上下文里并发 fetch，绕过 JS 挑战且速度极快
        batch_size = 15
        for start in range(0, len(weekdays), batch_size):
            batch = weekdays[start : start + batch_size]
            js = """
            const dates = arguments[0];
            const done = arguments[arguments.length - 1];
            Promise.all(dates.map(async d => {
              try {
                const r = await fetch('/sf/day-' + d + '.html', { credentials: 'include' });
                if (!r.ok) return { d, html: '' };
                const html = await r.text();
                return { d, html };
              } catch (e) {
                return { d, html: '' };
              }
            })).then(done);
            """
            res = driver.execute_async_script(js, batch)
            if not isinstance(res, list):
                continue
            for entry in res:
                ds = entry.get("d")
                html = entry.get("html") or ""
                if len(html) < 2000:
                    continue
                parsed = parse_100ppi_spot_from_html(html, ds)
                if not parsed:
                    continue
                added_days += 1
                for row in parsed:
                    qdate = row.get("date") or ds
                    name = row["name"]
                    arr = items_map.setdefault(name, [])
                    if any(x.get("d") == qdate for x in arr):
                        continue
                    arr.append({
                        "d": qdate,
                        "o": row["avg"],
                        "c": row["avg"],
                        "l": row["low"],
                        "h": row["high"],
                        "avg": row["avg"],
                    })
                    added_rows += 1
        print(f"[{today_iso}] 生意社近1年历史回填完成：有效天数 {added_days} 天，新增记录 {added_rows} 条")
    except Exception as e:
        print(f"[{today_iso}] 生意社近1年历史回填失败: {e}")
    finally:
        if driver:
            try:
                driver.quit()
            except Exception:
                pass
    return items_map

def load_scrap_history(today_iso):
    try:
        with open("scrap_history.json", "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get("items"), dict):
                return data
    except (FileNotFoundError, ValueError):
        pass
    return {"updated": today_iso, "items": {}}


def _upsert_scrap_hist(items_map, name, qdate, avg_val, low_val=None, high_val=None, unit="元/吨"):
    if not name or not qdate or not isinstance(avg_val, (int, float)) or avg_val <= 0:
        return False
    arr = items_map.setdefault(name, [])
    lo = round(float(low_val), 2) if isinstance(low_val, (int, float)) else round(float(avg_val), 2)
    hi = round(float(high_val), 2) if isinstance(high_val, (int, float)) else round(float(avg_val), 2)
    av = round(float(avg_val), 2)
    for x in arr:
        if isinstance(x, dict) and x.get("d") == qdate:
            x["avg"] = av
            x["l"] = lo
            x["h"] = hi
            x["u"] = unit
            return False
    arr.append({"d": qdate, "avg": av, "l": lo, "h": hi, "u": unit})
    return True

def _backfill_100ppi_scrap(today_iso, items_map):
    # 仅在废钢基准价不足 30 天时尝试回填
    steel_hist = items_map.get("废钢基准价（生意社）", [])
    paper_hist = items_map.get("废纸基准价（生意社）", [])
    need_steel = not isinstance(steel_hist, list) or len(steel_hist) < 30
    need_paper = not isinstance(paper_hist, list) or len(paper_hist) < 30
    if not (need_steel or need_paper):
        return items_map

    try:
        from selenium import webdriver
        from selenium.webdriver.chrome.options import Options
    except ImportError:
        print("未安装 selenium，跳过生意社废钢/废纸回填")
        return items_map

    import time
    today_dt = datetime.date.fromisoformat(today_iso)
    # 1) 从废纸频道 fz.100ppi.com 提取近期基准价
    # 2) 从 top.100ppi.com 尝试按日回填近 1 年工作日废钢大宗榜
    opts = Options()
    opts.add_argument("--headless=new")
    opts.add_argument("--no-sandbox")
    opts.add_argument("--disable-dev-shm-usage")
    opts.add_argument("--disable-gpu")

    driver = None
    added_steel = 0
    added_paper = 0
    try:
        driver = webdriver.Chrome(options=opts)
        driver.set_page_load_timeout(25)

        if need_paper:
            try:
                driver.get("https://fz.100ppi.com/")
                time.sleep(2.5)
                html = driver.page_source
                text = re.sub(r"\s+", " ", BeautifulSoup(html, "html.parser").get_text(" "))
                print(f"生意社废纸频道长度: {len(html)}")
                for m in re.finditer(r"(\d{1,2})月(\d{1,2})日\s*生意社废纸基准价为\s*(\d+(?:\.\d+)?)\s*元/吨", text):
                    mo, d = int(m.group(1)), int(m.group(2))
                    val = float(m.group(3))
                    yr = today_dt.year if mo <= today_dt.month else today_dt.year - 1
                    ds = f"{yr:04d}-{mo:02d}-{d:02d}"
                    if _upsert_scrap_hist(items_map, "废纸基准价（生意社）", ds, val, unit="元/吨"):
                        added_paper += 1
            except Exception as e:
                print(f"生意社废纸频道回填失败: {e}")

        if need_steel:
            try:
                driver.get("https://top.100ppi.com/zdb/detail-day---13.html")
                time.sleep(2.5)
                html0 = driver.page_source
                text0 = re.sub(r"\s+", " ", BeautifulSoup(html0, "html.parser").get_text(" "))
                print(f"生意社钢铁大宗榜长度: {len(html0)}")
                m_s = re.search(r"废钢\s+钢铁\s+(\d+(?:\.\d+)?)", text0)
                m_d = re.search(r"(20\d{2})年(\d{1,2})月(\d{1,2})日", text0)
                if m_s and m_d:
                    ds0 = f"{int(m_d.group(1)):04d}-{int(m_d.group(2)):02d}-{int(m_d.group(3)):02d}"
                    if _upsert_scrap_hist(items_map, "废钢基准价（生意社）", ds0, float(m_s.group(1)), unit="元/吨"):
                        added_steel += 1

                # 按工作日分批回填 top.100ppi.com 钢铁大宗榜历史页
                existing_steel = {x.get("d") for x in items_map.get("废钢基准价（生意社）", []) if isinstance(x, dict)}
                weekdays = [
                    (today_dt - datetime.timedelta(days=i)).isoformat()
                    for i in range(1, 366)
                    if (today_dt - datetime.timedelta(days=i)).weekday() < 5
                    and (today_dt - datetime.timedelta(days=i)).isoformat() not in existing_steel
                ]
                # 取最近 60 个工作日先做快速验证，避免单次超时
                batch_size = 12
                for start in range(0, len(weekdays), batch_size):
                    batch = weekdays[start : start + batch_size]
                    js = """
                    const dates = arguments[0];
                    const done = arguments[arguments.length - 1];
                    Promise.all(dates.map(async d => {
                      const compact = d.replace(/-/g, '');
                      try {
                        const r = await fetch('/zdb/detail-day-' + compact + '-13.html', { credentials: 'include' });
                        if (!r.ok) return { d, html: '' };
                        return { d, html: await r.text() };
                      } catch (e) {
                        return { d, html: '' };
                      }
                    })).then(done);
                    """
                    res = driver.execute_async_script(js, batch)
                    if not isinstance(res, list):
                        continue
                    for entry in res:
                        ds = entry.get("d")
                        html_day = entry.get("html") or ""
                        if len(html_day) < 1000:
                            continue
                        t = re.sub(r"\s+", " ", BeautifulSoup(html_day, "html.parser").get_text(" "))
                        m_val = re.search(r"废钢\s+钢铁\s+(\d+(?:\.\d+)?)", t)
                        if m_val:
                            val = float(m_val.group(1))
                            if 800 <= val <= 6000:
                                if _upsert_scrap_hist(items_map, "废钢基准价（生意社）", ds, val, unit="元/吨"):
                                    added_steel += 1
            except Exception as e:
                print(f"生意社废钢回填失败: {e}")

        print(f"[{today_iso}] 生意社废品回填完成：废钢新增 {added_steel} 条，废纸新增 {added_paper} 条")
    except Exception as e:
        print(f"[{today_iso}] 生意社废品回填启动失败: {e}")
    finally:
        if driver:
            try:
                driver.quit()
            except Exception:
                pass
    return items_map


def update_scrap_history(today_iso, ccmn_scrap, waste_paper, plastics, scrap_hist_data):
    items_map = scrap_hist_data.get("items", {})
    items_map = _backfill_100ppi_scrap(today_iso, items_map)

    for group in (ccmn_scrap, waste_paper, plastics):
        if not isinstance(group, list):
            continue
        for it in group:
            if not isinstance(it, dict):
                continue
            name = it.get("name")
            avg = it.get("avg")
            qdate = it.get("date") or today_iso
            unit = it.get("unit") or "元/吨"
            if name and isinstance(avg, (int, float)) and avg > 0:
                _upsert_scrap_hist(items_map, name, qdate, avg, it.get("low"), it.get("high"), unit)

    cutoff = (datetime.date.fromisoformat(today_iso) - datetime.timedelta(days=365)).isoformat()
    cleaned = {}
    for name, arr in items_map.items():
        if not isinstance(arr, list):
            continue
        dedup = {}
        for x in arr:
            if isinstance(x, dict) and x.get("d") and x["d"] >= cutoff:
                dedup[x["d"]] = x
        cleaned[name] = [dedup[d] for d in sorted(dedup.keys())][-260:]
    return cleaned



    
if __name__ == "__main__":
    main()

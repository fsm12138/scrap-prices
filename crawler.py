import datetime
import json
import re
import requests
from bs4 import BeautifulSoup

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
}

def extract_by_rules(url, rules):
    found = {}
    try:
        resp = requests.get(url, headers=HEADERS, timeout=15)
        resp.encoding = resp.apparent_encoding
        soup = BeautifulSoup(resp.text, "html.parser")
        text = re.sub(r"\s+", " ", soup.get_text(" "))
        for item_name, pattern, divisor in rules:
            m = re.search(pattern, text)
            if m:
                val = round(float(m.group(1)) / divisor, 2)
                if 0 < val < 500:
                    found[item_name] = val
    except Exception as e:
        print(f"抓取失败 {url}: {e}")
    return found

def main():
    today = datetime.date.today().isoformat()
    # 读取已有历史数据
    try:
        with open("data.json", "r", encoding="utf-8") as f:
            store = json.load(f)
    except FileNotFoundError:
        store = {"updated": today, "prices": {}, "history": {}}

    latest = {}
    # 1. 中国废品回收网（单位：元/斤，divisor=1）
    latest.update(extract_by_rules("https://www.zgfeipin.cn/", [
        ("光亮紫铜线", r"光亮铜[^\d]{0,15}(\d{2}(?:\.\d{1,2})?)", 1),
        ("黄铜统货", r"黄铜[^\d]{0,15}(\d{2}(?:\.\d{1,2})?)", 1),
        ("重废/钢筋头", r"重废[^\d]{0,15}(\d(?:\.\d{1,2})?)", 1),
        ("黄板纸箱(A级)", r"黄板纸[^\d]{0,15}(\d(?:\.\d{1,2})?)", 1),
    ]))
    # 2. 长江有色（单位通常是 元/吨，divisor=2000 换算为 元/斤）
    latest.update(extract_by_rules("https://www.ccmn.cn/", [
        ("304回炉边料", r"304[^\d]{0,20}(\d{4,5}(?:\.\d{1,2})?)", 2000),
        ("锌合金3#料", r"锌合金3#[^\d]{0,20}(\d{4,5}(?:\.\d{1,2})?)", 2000),
    ]))

    # 更新最新价与 30 天历史
    store["prices"].update(latest)
    store["updated"] = today
    store["history"][today] = dict(store["prices"])
    keep_dates = sorted(store["history"].keys())[-30:]
    store["history"] = {d: store["history"][d] for d in keep_dates}

    with open("data.json", "w", encoding="utf-8") as f:
        json.dump(store, f, ensure_ascii=False, indent=2)
    print(f"[{today}] 本次更新 {len(latest)} 项")

if __name__ == "__main__":
    main()

# -*- coding: utf-8 -*-
"""
장중 스파이크 감시 (spike_watch)
- 유니버스: 워치리스트(watchlist.csv+holdings.csv) + 코스피·코스닥 등락률 상위/하위
  각 20종목 + 거래대금 상위 각 20종목
- 트리거:
  T1 등락률 단계 돌파(2026-11-06 개편): 전일 종가(거래소 기준가) 대비 등락률이 단계를 처음 넘을 때 1회
     내 종목 ±5·10·15·20·25%·상/하한가, 시장 종목 ±10·15·20·25%·상/하한가 (예전 5분 ±3%·상위진입 ±7%·재알림 상한 폐지)
  T2 거래량: 당일 누적 거래량이 20일 평균의 300% 돌파 (워치리스트만)
  T2b 거래량 폭발: 거래대금 상위(시장별 주식 20종목) 종목이 당일 누적 20일 평균 3배 돌파 (시장 전체 입구)
     — 네이버 모바일 순위 priceTop. 9/11~11/16은 옛 PC 화면 주소가 막혀 멈춰 있었다(11/16 복구)
     — 그날 등락률 단계 알림(T1)이 이미 나간 종목은 생략: '주가는 조용한데 거래만 터진' 경우만 알린다(11/16)
  T3 52주 신고가/신저가 터치 (워치리스트만)
- 노이즈 억제: 종목·트리거당 1일 1회, T1 재알림은 직전 알림가 대비 추가 ±3%시.
  장 시작 직후(09:00~09:05) 제외, 폴링 매분 09:05~15:30.
- 실전성 개편(2026-09-18): ①시장 스캔분은 시총 1,000억↑·거래대금(경과시간 비례 20억) 통과만
  (⭐💼 면제) ②내 종목은 즉시, 시장분은 5분 묶음 ③T1 재알림 하루 상한(시장 2·내 종목 4 → 11/6 시장 4·내 종목 무제한),
  급변+상위진입 한 줄 통합 ④당일 종목뉴스 '왜' 한 줄 ⑤같은 업종 동반 신호는 🧩 테마 줄.

사용 (오라클 서버 cron):
  (2027-01-02: 휴장일·개장 전에는 쉬고, 같은 내 종목의 재알림은 먼저 나간 글에 덧붙인다)
  python spike_watch.py --prep   # 평일 08:40 — pykrx로 20일 평균 거래량·52주 고저 캐시
  python spike_watch.py --tick   # 평일 9~15시 매분 — 감시 1회
환경: TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID (미설정 시 발송 없이 로그만 — 관찰 모드)
"""
import argparse
import datetime
import json
import re
import subprocess
import os
import sys
from pathlib import Path

import requests

for _s in (sys.stdout, sys.stderr):
    if hasattr(_s, "reconfigure"):
        _s.reconfigure(encoding="utf-8", errors="replace")

BASE_DIR = Path(__file__).resolve().parent
STATE_DIR = Path(os.environ.get("SPIKE_STATE_DIR",
                                str(Path.home() / ".spike_watch")))
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}

LEVELS_MINE = (5, 10, 15, 20, 25)     # T1 등락률 단계(%) — 내 종목(⭐💼🌅)
LEVELS_MARKET = (10, 15, 20, 25)      # 시장 종목
LIMIT_RATE = 29.5                     # 이 이상이면 상한가/하한가 단계(가격제한폭 ±30%)
# 상장 첫날은 공모가 기준 -40% ~ +300%(공모가의 60~400%)가 가격제한폭이다(11/12 넥스아이 -29.5%를 하한가로 잘못 표기)
LISTING_UP_LEVELS = (30, 50, 100, 150, 200, 250)
LISTING_DOWN_LEVELS = (30, 35)
LISTING_UP_LIMIT = 299.5
LISTING_DOWN_LIMIT = 39.5
VOL_MULT = 3.0        # T2: 20일 평균 거래량 대비 배수
RANK_N = 20           # 등락 상위/하위 각 종목 수
AMOUNT_N = 20         # 거래대금 상위 스캔 종목 수 (시장별) — 2026-09-01 추가
AMOUNT_FETCH = 60     # 거래대금 순위는 ETF가 섞여 오므로 넉넉히 받아 주식만 AMOUNT_N개 고른다
AVG_LOOKUPS = 15      # 20일 평균 거래량 조회는 한 회차에 이만큼만(나머지는 다음 분에)

# 실전성 개편 (2026-09-18): 시장 스캔분은 매매 가능한 종목만, 5분 묶음으로
MIN_MKTCAP = 1e11         # 시장 스캔분 시총 하한 1,000억 (⭐관심·💼보유는 면제) — 사용자 지정 9/19
MIN_VALUE_FULLDAY = 2e9   # 거래대금 하한 — 종일 기준 20억, 장중엔 경과시간 비례(최소 20%)
# 시장 신호 묶음 발송 주기(분) — 내 종목 신호는 즉시.
# 11/16 운용 개편 나-3: 5분 → 60분(정시마다 + 장 마감 직전). 5분 묶음이 주 375통쯤으로 방을 덮었고, 성과표에서
# 시장 급등락 신호는 5거래일 뒤 평균 -3.9%(오른 경우 36%)였다. 예전처럼 하려면 환경변수 SPIKE_DIGEST_MIN=5.
try:
    DIGEST_MIN = max(1, int(os.environ.get("SPIKE_DIGEST_MIN") or 60))
except ValueError:
    DIGEST_MIN = 60


# ------------------------------------------------------------------ 환경/상태

def load_env():
    """스크립트 옆 .env와 ~/bots/krwatch.env를 환경변수로 (기존 값 유지)."""
    for p in (BASE_DIR / ".env", Path.home() / "bots" / "krwatch.env"):
        if not p.exists():
            continue
        for line in p.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, _, v = line.partition("=")
                os.environ.setdefault(k.strip(), v.strip())


def today_str():
    return datetime.date.today().strftime("%Y%m%d")


def load_json(path, default):
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return default


def save_json(path, obj):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")


# 국내 종목코드 = 6자리. 숫자만이 아니라 영문이 섞인 코드도 있다 — 2024년 이후 신규 상장주(0013Y0)·일부 우선주(00104K).
# 예전에는 숫자만 종목으로 읽어서, 이런 종목은 보유·관심 목록에 있어도 감시에서 빠졌다(11/16 수정, watch_bot과 같은 규칙).
CODE_RE = re.compile(r"[0-9][0-9A-Z]{5}")


def norm_code(text):
    """종목코드면 대문자 6자리로, 아니면 ''."""
    code = str(text or "").strip().upper()
    return code if CODE_RE.fullmatch(code) else ""


def read_watchlist():
    out = {}
    path = BASE_DIR / "watchlist.csv"
    if path.exists():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split(",")
            if len(parts) >= 2 and norm_code(parts[0]):
                out[norm_code(parts[0])] = parts[1].strip()
    # 비공개 관심종목: env WATCHLIST="005930:삼성전자,000660:SK하이닉스" (daily_scan과 동일 형식)
    for item in os.environ.get("WATCHLIST", "").split(","):
        if ":" in item:
            code, _, name = item.strip().partition(":")
            if norm_code(code):
                out[norm_code(code)] = name.strip()
    # 대화형 봇(watch_bot)이 관리하는 동적 관심종목 파일 ("코드,이름" 줄 단위)
    wf = Path(os.environ.get("WATCHLIST_FILE",
                             str(Path.home() / "bots" / "watchlist.csv")))
    if wf.exists():
        for line in wf.read_text(encoding="utf-8-sig").splitlines():
            if "," in line:
                code, _, name = line.partition(",")
                if norm_code(code):
                    out[norm_code(code)] = name.strip()
    return out


def read_morning_candidates():
    """아침 메인 브리핑(Daily-Briefing-Bot)이 넘긴 오늘의 주도주 후보 — handoff/leaders_today.json.
    날짜가 오늘이 아니면(휴장·미발송) 빈 dict. 내 종목과 같은 트리거 + 🌅 태그 (2026-10-02)."""
    out = {}
    path = BASE_DIR / "handoff" / "leaders_today.json"
    try:
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            if str(data.get("date", "")).replace("-", "") == today_str():
                for c in data.get("candidates", []):
                    code, name = str(c.get("code", "")).strip(), str(c.get("name", "")).strip()
                    if code and name:
                        out[code] = name
    except Exception as e:
        print(f"[warn] 아침 후보 읽기 실패: {e}")
    return out


def read_handoff():
    """아침 브리핑 핸드오프 원본(dict) — 날짜가 오늘이 아니면 {}."""
    path = BASE_DIR / "handoff" / "leaders_today.json"
    try:
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            if str(data.get("date", "")).replace("-", "") == today_str():
                return data
    except Exception as e:
        print(f"[warn] 핸드오프 읽기 실패: {e}")
    return {}


def kospi_now():
    """코스피 현재가(장중) / 종가(마감 후) — 네이버 폴링 지수 API."""
    try:
        r = requests.get("https://polling.finance.naver.com/api/realtime/domestic/index/KOSPI",
                         headers=UA, timeout=10)
        d = r.json().get("datas", [])[0]
        return float(str(d.get("closePrice", "0")).replace(",", "") or 0)
    except Exception:
        return 0.0


def usdkrw_now():
    """원/달러 현재가 — 네이버 front-api 환율."""
    try:
        r = requests.get("https://m.stock.naver.com/front-api/marketIndex/prices",
                         params={"category": "exchange", "reutersCode": "FX_USDKRW", "page": 1},
                         headers={**UA, "Referer": "https://m.stock.naver.com/"}, timeout=10)
        d = r.json().get("result", [])[0]
        return float(str(d.get("closePrice", "0")).replace(",", "") or 0)
    except Exception:
        return 0.0


def industry_changes():
    """네이버 업종별 등락률 {업종명: %} — 마감 복기에서 오늘볼섹터 🟢/🔴 채점용."""
    try:
        r = requests.get("https://m.stock.naver.com/api/stocks/industry",
                         params={"page": 1, "pageSize": 100},
                         headers={**UA, "Referer": "https://m.stock.naver.com/"}, timeout=10)
        return {g.get("name", ""): float(str(g.get("changeRate", "0")).replace(",", "") or 0)
                for g in r.json().get("groups", [])}
    except Exception:
        return {}


def level_alerts(handoff, sent, now):
    """아침 플레이북 레벨(코스피 저항/지지, 환율 경계) 돌파·이탈 — 레벨당 하루 1회 (2026-10-02)."""
    lv = (handoff.get("levels") or {})
    kospi = (lv.get("kospi") or {})
    fx_high = lv.get("fx_high")
    if not kospi and not fx_high:
        return
    lines = []
    k = kospi_now() if kospi else 0.0
    if k and kospi.get("high") and k > float(kospi["high"]) and not sent.get("_lv_res"):
        sent["_lv_res"] = True
        lines.append(f"📈 코스피 저항 {round(float(kospi['high'])):,}(전일 고가) 돌파 — 현재 {k:,.0f}")
    low_lv = min(float(kospi.get("low") or 1e9), float(kospi.get("ma5") or 1e9)) if kospi else 0
    if k and low_lv < 1e8 and k < low_lv and not sent.get("_lv_sup"):
        sent["_lv_sup"] = True
        lines.append(f"📉 코스피 지지 {round(low_lv):,}(전일 저가·5일선 중 낮은 값) 이탈 — 현재 {k:,.0f}")
    if fx_high and not sent.get("_lv_fx"):
        fx = usdkrw_now()
        if fx and fx > float(fx_high):
            sent["_lv_fx"] = True
            lines.append(f"💱 원/달러 경계 {float(fx_high):,.0f}(전일 고가) 상향 돌파 — 현재 {fx:,.1f}")
    if lines:
        send([f"🎯 아침 레벨 알림 {now.strftime('%H:%M')}"] + lines +
             ["", "아침 브리핑 플레이북 레벨 기준. 추격보다 돌파 후 안착(10분) 확인."])


def closing_review(handoff, now):
    """15:40 마감 복기 — 아침 후보 성과·레벨 결과·섹터 적중을 숫자로. review_YYYYMMDD.json 저장 (2026-10-02)."""
    day = today_str()
    path = STATE_DIR / f"review_{day}.json"
    if path.exists():
        return
    review = {"date": day}
    lines = [f"🧾 마감 복기 {now.strftime('%m/%d')}"]
    cands = [c for c in handoff.get("candidates", []) if str(c.get("code", "")).strip()]
    core = set(handoff.get("core") or [])
    if cands:
        quotes = fetch_quotes([c["code"] for c in cands])
        perf = []
        for c in cands:
            q = quotes.get(c["code"])
            if q and q.get("rate") is not None:
                perf.append((c.get("name", c["code"]), float(q["rate"]), c["code"] in core, c.get("bucket")))
        if perf:
            avg = sum(p[1] for p in perf) / len(perf)
            ups = sum(1 for p in perf if p[1] > 0)
            best, worst = max(perf, key=lambda x: x[1]), min(perf, key=lambda x: x[1])
            review["cands"] = {"n": len(perf), "avg": round(avg, 2), "ups": ups,
                               "core_avg": round(sum(p[1] for p in perf if p[2]) / max(1, sum(1 for p in perf if p[2])), 2) if any(p[2] for p in perf) else None,
                               "sector_avg": round(sum(p[1] for p in perf if p[3] == "sector") / max(1, sum(1 for p in perf if p[3] == "sector")), 2) if any(p[3] == "sector" for p in perf) else None}
            lines.append(f"• 아침 후보 {len(perf)}종 평균 {avg:+.1f}% (상승 {ups}/하락 {len(perf) - ups}) · 최고 {best[0]} {best[1]:+.1f}% · 최저 {worst[0]} {worst[1]:+.1f}%")
            if review["cands"]["core_avg"] is not None:
                lines.append(f"• 🔥 핵심 후보 평균 {review['cands']['core_avg']:+.1f}%")
            if review["cands"]["sector_avg"] is not None:
                lines.append(f"• 섹터 연결 종목 평균 {review['cands']['sector_avg']:+.1f}%")
    kospi = (handoff.get("levels") or {}).get("kospi") or {}
    k = kospi_now() if kospi else 0.0
    if k and kospi.get("close"):
        pct = (k / float(kospi["close"]) - 1) * 100
        if k > float(kospi.get("high") or 1e9):
            verdict, hit = f"저항 {round(float(kospi['high'])):,} 돌파 ✅", "break_up"
        elif k < float(kospi.get("low") or 0):
            verdict, hit = f"지지 {round(float(kospi['low'])):,} 이탈 ❌", "break_down"
        else:
            verdict, hit = f"박스({round(float(kospi['low'])):,}~{round(float(kospi['high'])):,}) 유지", "box"
        review["level"] = {"result": hit, "close": k, "pct": round(pct, 2)}
        lines.append(f"• 코스피 {verdict} — 마감 {k:,.0f} ({pct:+.2f}%)")
    sectors = handoff.get("sectors") or []
    if sectors:
        chg = industry_changes()
        hits, parts = [], []
        for sec in sectors:
            vals = [chg[n] for n in sec.get("industries", []) if n in chg]
            if not vals:
                continue
            avg = sum(vals) / len(vals)
            stance = sec.get("stance", "")
            hit = (avg > 0) if stance == "🟢" else (avg < 0) if stance == "🔴" else None
            hits.append({"name": sec.get("name"), "stance": stance, "avg": round(avg, 2), "hit": hit})
            parts.append(f"{sec.get('name')}{stance} {avg:+.1f}%{' ✅' if hit else (' ❌' if hit is False else '')}")
        if parts:
            review["sectors"] = hits
            lines.append("• 오늘볼섹터 → 국내 업종: " + " · ".join(parts))
    if len(lines) == 1:
        lines.append("• 아침 핸드오프 없음 — 채점할 후보가 없습니다")
    save_json(path, review)
    send(lines)
    if now.weekday() == 4:
        weekly_scorecard(now)


def weekly_scorecard(now):
    """금요일 마감 후 주간 성적표 — 이번 주 review_*.json 집계 (2026-10-02).
    스파이크 신호 자체의 T+1/5/20 채점은 CODEX signal_scorecard(일요일)가 담당하므로 중복하지 않는다."""
    monday = now.date() - datetime.timedelta(days=now.weekday())
    days = [(monday + datetime.timedelta(days=i)).strftime("%Y%m%d") for i in range(5)]
    reviews = [load_json(STATE_DIR / f"review_{d}.json", None) for d in days]
    reviews = [r for r in reviews if r]
    if not reviews:
        return
    lines = [f"📊 주간 성적표 {monday.strftime('%m/%d')}~{now.strftime('%m/%d')} (아침 브리핑 후보·레벨·섹터)"]
    cd = [r["cands"] for r in reviews if r.get("cands")]
    if cd:
        n = sum(c["n"] for c in cd)
        ups = sum(c["ups"] for c in cd)
        avg = sum(c["avg"] * c["n"] for c in cd) / max(1, n)
        lines.append(f"• 주도주 후보 {n}종 평균 {avg:+.2f}% · 승률 {ups / max(1, n) * 100:.0f}%")
        core = [c["core_avg"] for c in cd if c.get("core_avg") is not None]
        if core:
            lines.append(f"• 🔥 핵심 후보 일평균 {sum(core) / len(core):+.2f}% ({len(core)}일)")
        sec = [c["sector_avg"] for c in cd if c.get("sector_avg") is not None]
        if sec:
            lines.append(f"• 섹터 연결 종목 일평균 {sum(sec) / len(sec):+.2f}% ({len(sec)}일)")
    lv = [r["level"] for r in reviews if r.get("level")]
    if lv:
        cnt = {k: sum(1 for x in lv if x["result"] == k) for k in ("break_up", "break_down", "box")}
        lines.append(f"• 코스피 레벨: 저항 돌파 {cnt['break_up']} · 지지 이탈 {cnt['break_down']} · 박스 {cnt['box']} (총 {len(lv)}일)")
    sh = [h for r in reviews for h in (r.get("sectors") or []) if h.get("hit") is not None]
    if sh:
        ok = sum(1 for h in sh if h["hit"])
        g = [h for h in sh if h["stance"] == "🟢"]
        rd = [h for h in sh if h["stance"] == "🔴"]
        lines.append(f"• 오늘볼섹터 적중 {ok}/{len(sh)} ({ok / len(sh) * 100:.0f}%) — 🟢 {sum(1 for h in g if h['hit'])}/{len(g)} · 🔴 {sum(1 for h in rd if h['hit'])}/{len(rd)}")
    lines.append("")
    lines.append("스파이크 신호 자체 성과는 일요일 신호 성적표(CODEX) 참고.")
    send(lines)


def read_holdings():
    """보유 종목 (watch_bot /보유추가 관리, 전 봇 공용 — 2026-08-29).
    스파이크 감시에선 워치리스트와 동일 대우 + 💼 태그."""
    out = {}
    hf = Path(os.environ.get("HOLDINGS_FILE",
                             str(Path.home() / "bots" / "holdings.csv")))
    if hf.exists():
        for line in hf.read_text(encoding="utf-8-sig").splitlines():
            if "," in line:
                code, _, name = line.partition(",")
                if norm_code(code):
                    out[norm_code(code)] = name.strip()
    return out


# ------------------------------------------------------------------ 수집

def fetch_rank(sort, market, n=RANK_N, page=1):
    """네이버 모바일 순위. sort: up(상승률)|down(하락률)|priceTop(거래대금), market: KOSPI|KOSDAQ"""
    url = f"https://m.stock.naver.com/api/stocks/{sort}/{market}"
    try:
        r = requests.get(url, params={"page": page, "pageSize": n},
                         headers=UA, timeout=10)
        r.raise_for_status()
        return r.json().get("stocks", [])
    except Exception as e:
        print(f"[warn] rank {sort}/{market}: {e}")
        return []


def fetch_amount_rank():
    """거래대금 상위(코스피·코스닥 각 AMOUNT_N종목) → 종목코드 집합. ETF·ETN은 빼고 주식만.

    네이버 모바일 순위의 거래대금 순(priceTop) — 등락률 순위(fetch_rank)와 같은 주소 계열이다(이름·시세는 quotes로).
    11/16 이전에는 PC 화면(finance.naver.com/sise/sise_quant_high.naver)에서 종목 링크를 긁었는데, 네이버가 그 주소를
    새 사이트(stock.naver.com)로 돌려보내면서 9/11부터 빈 목록만 받았다 — '거래량 폭발' 알림이 두 달 동안 조용히 멈춤.
    게다가 그 화면은 '거래대금 상위'가 아니라 '거래량 급증' 목록이었다. 이제 이름 그대로 거래대금 상위를 받는다.

    실측(11/16): 코스피 상위 60줄 중 ETF·ETN이 26줄(주식 34줄), 코스닥은 전부 주식. 순서는 네이버가 수십 초 간격으로
    다시 매겨 값과 조금 어긋날 수 있고, 개장 직후 1~2분은 명단이 덜 찬다(알림은 어차피 09:05부터)."""
    codes = set()
    for market in ("KOSPI", "KOSDAQ"):
        picked = 0
        for page in (1, 2):      # ETF가 첫 쪽을 많이 차지한 날은 둘째 쪽까지 본다
            rows = fetch_rank("priceTop", market, AMOUNT_FETCH, page)
            for s in rows:
                code = norm_code(s.get("itemCode", ""))
                name = str(s.get("stockName", ""))
                if not code or s.get("stockEndType", "stock") != "stock" or any(k in name for k in ETF_KEYWORDS):
                    continue
                if code not in codes:
                    codes.add(code)
                    picked += 1
                if picked >= AMOUNT_N:
                    break
            if picked >= AMOUNT_N or len(rows) < AMOUNT_FETCH:
                break
    return codes


def refresh_market_avg(amount_set, mvol, day, lookup=None):
    """거래대금 상위 종목의 20일 평균 거래량 캐시를 오늘 것으로 채운다. 바뀐 게 있으면 True.

    - 다른 날짜 것은 버린다(예전에는 버리지 않아 두 달 전 종목 1,000여 개가 그대로 쌓여 있었다).
    - 한 번에 AVG_LOOKUPS종목까지만 조회한다 — 하루 첫 회차에 40종목을 한꺼번에 물으면 느린 날 1분 주기를 넘긴다.
    - 조회가 안 된 종목(평균 0)은 다음 회차에 다시 묻되 하루 3번까지만(상장 첫날은 지난 일봉이 없어 계속 0)."""
    lookup = lookup or naver_avg20
    changed = False
    for code in [c for c, v in mvol.items() if v.get("asof") != day]:
        del mvol[code]
        changed = True
    todo = [c for c in sorted(amount_set)
            if c not in mvol or (mvol[c].get("avg", 0) <= 0 and mvol[c].get("tries", 1) < 3)]
    for code in todo[:AVG_LOOKUPS]:
        tries = mvol.get(code, {}).get("tries", 0) + 1
        mvol[code] = {"avg": lookup(code), "asof": day, "tries": tries}
        changed = True
    return changed


def _num(value):
    """'1,234' → 1234.0. 아직 거래가 없거나 거래가 정지된 종목은 값이 '-'로 온다 → 0."""
    try:
        return float(str(value).replace(",", "") or 0)
    except (TypeError, ValueError):
        return 0.0


def fetch_quotes(codes):
    """네이버 폴링 API 배치 시세. 반환 {code: {name, price, rate, volume}}"""
    out = {}
    codes = list(codes)
    for i in range(0, len(codes), 30):
        chunk = ",".join(codes[i:i + 30])
        url = f"https://polling.finance.naver.com/api/realtime/domestic/stock/{chunk}"
        try:
            r = requests.get(url, headers=UA, timeout=10)
            r.raise_for_status()
            for d in r.json().get("datas", []):
                code = d.get("itemCode", "")
                # 숫자는 종목별로 안전하게 읽는다 — 한 종목의 거래량이 '-'(개장 직후 무거래·거래정지)면
                # 예전에는 변환 오류로 같은 묶음 30종목이 통째로 빠졌다(11/16)
                price = _num(d.get("closePrice", "0"))
                rate = _num(d.get("fluctuationsRatio", "0"))
                vol = _num(d.get("accumulatedTradingVolume", "0"))
                try:
                    value = float(d.get("accumulatedTradingValueRaw") or 0)   # 당일 누적 거래대금(원)
                    mcap = float(d.get("marketValueFullRaw") or 0)            # 시가총액(원)
                except (TypeError, ValueError):
                    value, mcap = 0.0, 0.0
                if code and price > 0:
                    out[code] = {"name": d.get("stockName", code),
                                 "price": price, "rate": rate, "volume": vol,
                                 "value": value, "mcap": mcap}
        except Exception as e:
            print(f"[warn] quotes: {e}")
    return out


# ------------------------------------------------------------------ prep

def prep():
    """아침: 워치리스트의 20일 평균 거래량·52주 고저를 pykrx로 캐시."""
    from pykrx import stock
    # 아침 브리핑 핸드오프(handoff/)는 GitHub Actions가 이 repo에 커밋한다 → prep 때 받아온다
    try:
        subprocess.run(["git", "-C", str(BASE_DIR), "pull", "-q", "--ff-only"], timeout=60,
                       check=False, capture_output=True)
    except Exception as e:
        print(f"[warn] git pull 실패: {e}")
    wl = {**read_watchlist(), **read_holdings(), **read_morning_candidates()}  # 보유·아침 후보도 트리거 캐시 대상
    end = datetime.date.today().strftime("%Y%m%d")
    start_1y = (datetime.date.today() - datetime.timedelta(days=370)).strftime("%Y%m%d")
    cache = {}
    for code, name in wl.items():
        try:
            df = stock.get_market_ohlcv(start_1y, end, code)
            if df is None or df.empty:
                continue
            cache[code] = {
                "name": name,
                "avg20_vol": float(df["거래량"].tail(20).mean()),
                "high52": float(df["고가"].max()),
                "low52": float(df["저가"].min()),
            }
        except Exception as e:
            print(f"[warn] prep {code}: {e}")
    save_json(STATE_DIR / f"prep_{today_str()}.json", cache)
    print(f"prep 완료: {len(cache)}/{len(wl)}종목")


# T2b 기준선 — KRX 전종목 API는 서버(해외 IP)에서 차단이라 네이버 일봉으로 종목별 계산
def naver_avg20(code):
    """네이버 일봉 20일 평균 거래량 (당일 미완결 봉 제외, 실패 시 0)."""
    try:
        end = datetime.date.today()
        start = end - datetime.timedelta(days=45)
        r = requests.get("https://api.finance.naver.com/siseJson.naver",
                         params={"symbol": code, "requestType": 1,
                                 "startTime": start.strftime("%Y%m%d"),
                                 "endTime": end.strftime("%Y%m%d"),
                                 "timeframe": "day"},
                         headers=UA, timeout=10)
        rows = json.loads(r.text.replace("'", '"').replace("\n", ""))
        today = end.strftime("%Y%m%d")
        vols = [row[5] for row in rows[1:]
                if str(row[0]) != today and isinstance(row[5], (int, float))]
        vols = vols[-20:]
        return sum(vols) / len(vols) if vols else 0
    except Exception:
        return 0


# 거래대금 상위엔 ETF·ETN·선물형이 섞인다 — 개별 종목 신호가 아니므로 제외
ETF_KEYWORDS = ("KODEX", "TIGER", "RISE", "ACE ", "SOL ", "PLUS ", "HANARO",
                "KIWOOM ", "KoAct", "ARIRANG", "ETN", "레버리지", "인버스", "선물")


# ------------------------------------------------------------------ 실전성 필터·맥락 (2026-09-18)

def liquid_ok(q, now):
    """시장 스캔 종목의 유동성 관문 — 시총 1,000억↑ + 거래대금(경과시간 비례) 통과만.
    등락률 랭킹은 동전주·소형 테마주가 점령하므로 매매 가능한 종목만 남긴다."""
    if q.get("mcap", 0) < MIN_MKTCAP:
        return False
    elapsed = (now.hour * 60 + now.minute) - 9 * 60
    frac = max(0.2, min(1.0, elapsed / 390.0))   # 09:00~15:30 = 390분
    return q.get("value", 0) >= MIN_VALUE_FULLDAY * frac


WHY_SHOWN = {}   # 이번 실행에서 알림에 붙여 보낸 기사 제목 {종목코드: 제목} — 사유 분석 중복 방지용


def why_line(code, name=""):
    """신호 종목의 '왜' — 오늘자 종목뉴스 중 종목명이 들어간 기사를 우선, 없으면
    시황성 기사(코스피·증시·마감 등 종목 무관)를 뺀 첫 기사. 마땅치 않으면 ''."""
    import html as _html
    import re as _re
    try:
        r = requests.get(f"https://m.stock.naver.com/api/news/stock/{code}",
                         params={"pageSize": 5, "page": 1}, headers=UA, timeout=6)
        titles = []
        for group in r.json() or []:
            for item in group.get("items", []):
                if str(item.get("datetime", ""))[:8] == today_str():
                    titles.append(_html.unescape(str(item.get("title", ""))).strip())
        if not titles:
            return ""
        macro = _re.compile(r"코스피|코스닥|증시|마감|시황|인사이트|특징주 모음|오늘의")
        pick = next((t for t in titles if name and name in t), None)
        if pick is None:
            pick = next((t for t in titles if not macro.search(t)), None)
        if not pick:
            return ""
        WHY_SHOWN[code] = pick
        if len(pick) > 46:
            pick = pick[:46] + "…"
        return f"   └ 📰 {pick}"
    except Exception:
        return ""


def industry_of(code, cache):
    """종목의 네이버 업종 번호 (integration API, 파일 캐시 — 업종은 거의 안 바뀐다)."""
    if code in cache:
        return cache[code]
    no = None
    try:
        r = requests.get(f"https://m.stock.naver.com/api/stock/{code}/integration",
                         headers=UA, timeout=6)
        no = r.json().get("industryCode")
    except Exception:
        pass
    cache[code] = no
    return no


def industry_names():
    """업종 번호→이름 (하루 1회 캐시)."""
    path = STATE_DIR / f"industry_names_{today_str()}.json"
    names = load_json(path, {})
    if names:
        return names
    try:
        for page in (1, 2):   # 업종은 80여 개 — 페이지 크기 상한(100) 안에서 두 번이면 충분
            r = requests.get("https://m.stock.naver.com/api/stocks/industry",
                             params={"page": page, "pageSize": 100}, headers=UA, timeout=10)
            groups = r.json().get("groups", [])
            for g in groups:
                names[str(g.get("no"))] = g.get("name", "")
            if len(groups) < 100:
                break
        if names:
            save_json(path, names)
    except Exception:
        pass
    return names


def theme_lines(signals):
    """같은 묶음 안에서 같은 업종·같은 방향 신호가 2건 이상이면 테마 동반 줄을 만든다."""
    cache_path = STATE_DIR / "industry_cache.json"
    cache = load_json(cache_path, {})
    before = len(cache)
    groups = {}
    for s in signals:
        if s["dir"] not in ("up", "down"):
            continue
        no = industry_of(s["code"], cache)
        if no:
            groups.setdefault((str(no), s["dir"]), []).append(s["name"])
    if len(cache) != before:
        save_json(cache_path, cache)
    names = industry_names() if groups else {}
    out = []
    for (no, direction), members in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        uniq = list(dict.fromkeys(members))
        if len(uniq) < 2:
            continue
        label = names.get(no) or f"업종{no}"
        word = "동반 급등" if direction == "up" else "동반 급락"
        out.append(f"🧩 {label} {len(uniq)}종 {word}: " + "·".join(uniq[:5]))
    return out


# ------------------------------------------------------------------ tick

def in_session(now):
    """이력 적재 창 — 09:00부터 가격을 쌓아야 5분 트리거가 09:05에 바로 발동한다
    (2026-08-31: 기존 09:05 시작이라 첫 5분 급변 알림이 09:10에야 열리던 지연 해소)."""
    if now.weekday() >= 5:
        return False
    t = now.time()
    return datetime.time(9, 0) <= t <= datetime.time(15, 30)


def alerts_allowed(now, opened=""):
    """알림 발송 창 — 개장 직후 동시호가 왜곡(09:00~09:04)은 적재만 하고 침묵.
    opened = 오늘 장이 열린 것을 처음 확인한 시각("HH:MM"). 10시에 여는 날(새해 첫 거래일·수능일)은 그로부터 5분 뒤부터."""
    start = datetime.time(9, 5)
    if opened >= "09:10":
        t0 = datetime.datetime.combine(now.date(), datetime.datetime.strptime(opened, "%H:%M").time())
        start = (t0 + datetime.timedelta(minutes=5)).time()
    return now.time() >= start


def market_opened(day, now):
    """오늘 장이 열렸나 — (열렸나, 처음 확인한 시각 "HH:MM"). 코스피 지수의 마지막 체결 날짜가 오늘이면 열린 것이다.

    2027-01-02: 예약은 평일마다 돌고 네이버 시세는 휴장일에도 지난 거래일 등락률을 그대로 주므로, 12/25·12/31·1/1
    아침 9시 5분에 지난 거래일 급등 종목 27~35건이 '오늘' 알림으로 나갔다. 달력이 아니라 체결 날짜로 판단한다.
    한 번 열린 것을 확인하면 그날은 파일에 적어 두고 다시 묻지 않는다. 확인 자체가 실패하면 예전처럼 진행한다
    (이 확인이 고장 나서 알림이 통째로 끊기는 일을 막는다)."""
    path = STATE_DIR / f"session_{day}.json"
    opened = load_json(path, {}).get("opened", "")
    if opened:
        return True, opened
    try:
        r = requests.get("https://polling.finance.naver.com/api/realtime/domestic/index/KOSPI", headers=UA, timeout=10)
        last = str(r.json()["datas"][0]["localTradedAt"])[:10].replace("-", "")
        if len(last) != 8 or not last.isdigit():
            raise ValueError("날짜 형식")
    except Exception as e:
        print(f"[warn] 장 열림 확인 못 함({type(e).__name__}) — 평소처럼 진행")
        return True, ""
    if last != day:
        return False, ""
    opened = now.strftime("%H:%M")
    save_json(path, {"opened": opened})
    return True, opened


def log_signal(code, name, direction, note):
    """알림 성과 자동 평가용 신호 기록 (CODEX signal_scorecard가 주간 채점).
    실패해도 알림에 영향 없도록 전부 삼킨다."""
    try:
        path = Path(os.environ.get("SIGNAL_LOG_FILE",
                                   str(Path.home() / "bots" / "signals.jsonl")))
        path.parent.mkdir(parents=True, exist_ok=True)
        entry = {"ts": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
                 "bot": "spike", "code": code, "name": name[:40],
                 "dir": direction, "note": note[:120]}
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        pass


# 11/6 사용자: 채널에서 '어디서 편집하나' 헷갈림 → 💼/⭐ 종목이 들어간 메시지 끝에 한 줄 안내(CODEX positions.EDIT_HINT와 같은 문구)
EDIT_HINT = "✏️ 💼보유·⭐관심 종목 편집: @companymonitor_0796_bot 1:1 대화에서 /hold · /spike (공시 종목은 @filingsmonitor_0796_bot)"


def send(lines, reply_to=None):
    """발송. 성공하면 message_id(답글 달 때 씀), 아니면 None."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat = os.environ.get("TELEGRAM_CHAT_ID")
    text = "\n".join(lines)
    if ("💼" in text or "⭐" in text) and EDIT_HINT not in text:
        text = text.rstrip() + "\n\n" + EDIT_HINT
    text = _readable(text)
    if not token or not chat:
        print("[관찰모드] 발송 생략:\n" + text)
        return None
    payload = {"chat_id": chat, "text": text, "disable_web_page_preview": True}
    if reply_to:
        payload["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
    # 실패가 조용히 사라지면 "보냈는데 안 온" 사고를 진단할 수 없다 — 결과를 로그에 남긴다
    try:
        r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage", json=payload, timeout=20)
        if r.status_code != 200:
            print(f"send 실패 HTTP {r.status_code}: {r.text[:150]}")
            return None
        message_id = (r.json().get("result") or {}).get("message_id")
        _ops_record(chat, message_id, text, token)
        return message_id
    except Exception as e:
        print(f"send 예외: {e}")
        return None


# 같은 종목이 그날 다시 걸리면 새 글 대신 먼저 나간 글 아래에 한 줄 덧붙인다(2027-01-02, 고쳐 쓰기는 알림이 안 울린다)
EDIT_WINDOW_MIN = 120   # 먼저 나간 글이 이 시간(분)보다 오래됐으면 위로 밀려 안 보이므로 새 글로 보낸다


def edit_text(message_id, text):
    """먼저 나간 글 고쳐 쓰기. 성공 True, 실패 False(부르는 쪽이 새 글로 보낸다)."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat or not message_id:
        print("[관찰모드] 고쳐 쓰기 생략:\n" + text)
        return False
    try:
        r = requests.post(f"https://api.telegram.org/bot{token}/editMessageText",
                          json={"chat_id": chat, "message_id": message_id, "text": text,
                                "disable_web_page_preview": True}, timeout=20)
        if r.status_code != 200:
            print(f"edit 실패 HTTP {r.status_code}: {r.text[:150]}")
            return False
    except Exception as e:
        print(f"edit 예외: {type(e).__name__}")
        return False
    try:   # 투자 대시보드·오늘의 한 장이 읽는 기록부도 새 내용으로
        codex = os.environ.get("CODEX_DIR", str(Path.home() / "codex"))
        if codex not in sys.path:
            sys.path.insert(0, codex)
        from tools.monitor_store import update_message
        update_message(chat, message_id, text)
    except Exception:
        pass
    return True


def append_to_first(sigs, firsts, ts, now):
    """먼저 나간 글에 덧붙일 수 있는 신호는 덧붙이고, 새 글로 보내야 하는 신호만 돌려준다.

    firsts = {"codes": {종목코드: 글 번호}, "msgs": {글 번호: {"ts", "text"}}} — 그날만 쓰는 기록.
    새 글로 남기는 것: 그날 처음 걸린 종목, 상한가·하한가, 2시간 지난 글, 고쳐 쓰기 실패·4,000자 초과."""
    groups, fresh = {}, []
    limit_codes = {x["code"] for x in sigs if x["note"] in ("상한가", "하한가")}
    for x in sigs:
        mid = firsts["codes"].get(x["code"])
        rec = firsts["msgs"].get(str(mid)) if mid else None
        if not rec or x["code"] in limit_codes:
            fresh.append(x)
            continue
        t0 = datetime.datetime.combine(now.date(), datetime.datetime.strptime(rec["ts"], "%H:%M").time())
        if (now - t0).total_seconds() > EDIT_WINDOW_MIN * 60:
            fresh.append(x)
        else:
            groups.setdefault(str(mid), []).append(x)
    for mid, items in groups.items():
        rec = firsts["msgs"][mid]
        text = rec["text"].replace(EDIT_HINT, "").rstrip()      # 안내 문구는 늘 맨 끝에
        text += "\n" + "\n".join(f"↳ {ts} {x['line']}" for x in items)
        new_text = _readable(text + ("\n\n" + EDIT_HINT if EDIT_HINT in rec["text"] else ""))
        if len(new_text) <= 4000 and edit_text(int(mid), new_text):
            rec["text"] = new_text
            for x in items:
                x["msg"] = int(mid)          # '왜 움직였나' 답글은 먼저 나간 글에 단다
            print(f"{ts} 먼저 나간 글에 덧붙임: {', '.join(x['name'] for x in items)}")
        else:
            fresh += items
    return fresh


def _readable(text):
    """한자를 한글로(11/17) — 뉴스 제목에 섞여 오는 '남북경협株'·'리딩證'·'美 증시' 같은 한자(사용자는 한자를 읽지 않는다).
    CODEX의 공용 장치(stock_alert_bot.hanja)를 서버에서 빌려 쓴다. CODEX가 없는 곳(깃허브 실행)이거나 실패하면 글 그대로."""
    try:
        import sys
        codex = os.environ.get("CODEX_DIR", str(Path.home() / "codex"))
        if codex not in sys.path:
            sys.path.append(codex)             # 맨 뒤에 — 이 저장소의 같은 이름 모듈이 먼저 잡히게
        from stock_alert_bot import hanja
        out = hanja.clean(text)
        return out if len(out) <= 4096 else text
    except Exception:
        return text


def _ops_record(chat, message_id, text, token):
    """봇운영실의 '오늘의 한 장'·산출물 점검(CODEX tools.monitor_store)에 발송 기록을 남긴다(11/16). 실패는 무해.
    예전에는 이 봇의 글이 기록부 밖이라, 거래량 알림이 두 달 사라져도 점검에 걸리지 않았다."""
    try:
        if not message_id:
            return
        import sys
        codex = os.environ.get("CODEX_DIR", str(Path.home() / "codex"))
        if codex not in sys.path:
            sys.path.insert(0, codex)
        from tools.monitor_store import record_message
        record_message(chat, message_id, text, bot=str(token).split(":")[0], job=os.environ.get("HAJAE_JOB") or "spike_tick")
    except Exception:
        pass


def reason_followups(mine_sigs, msg_id, day, ts, now):
    """내 종목 ±10% 이상 단계 돌파 → 그 알림의 답글로 '왜' AI 요약(11/11). 종목·방향당 하루 1회 + 재료 없으면 10분 뒤 1회 재확인."""
    import spike_reason
    if not spike_reason.enabled():
        return
    path = STATE_DIR / f"reason_{day}.json"
    st = load_json(path, {"done": {}, "pending": []})
    # ① 재확인 대기분
    keep = []
    for p in st.get("pending", []):
        t0 = datetime.datetime.strptime(f"{day} {p['ts']}", "%Y%m%d %H:%M")
        if (now - t0).total_seconds() < spike_reason.RECHECK_MIN * 60:
            keep.append(p)
            continue
        try:
            res = spike_reason.analyze(p["code"], p["name"], p["dir"], p["move"], shown=p.get("shown", ""))
            print(f"{ts} 사유 재확인 {p['name']} found={res['found']} model={res['model']} dup={res.get('dup', False)}")
            if res["found"]:
                send([res["text"]], reply_to=p.get("msg"))
        except Exception as e:
            print(f"[warn] 사유 재확인 실패 {p.get('name')}: {type(e).__name__}")
    st["pending"] = keep
    # ② 이번 회차 신호
    for sig in mine_sigs:
        if sig["sec"] not in ("up", "down") or spike_reason.level_of(sig["note"]) < spike_reason.MIN_LEVEL:
            continue
        key = f"{sig['code']}:{sig['dir']}"
        if key in st["done"]:
            continue
        st["done"][key] = ts
        try:
            if spike_reason.recently_listed(sig["code"]):   # 신규상장주는 사유 분석 생략(11/12)
                print(f"{ts} 사유 분석 생략(신규상장) {sig['name']}")
                continue
            shown = WHY_SHOWN.get(sig["code"], "")   # 알림에 이미 붙은 기사 제목
            res = spike_reason.analyze(sig["code"], sig["name"], sig["dir"], sig["note"], shown=shown)
            print(f"{ts} 사유 분석 {sig['name']} found={res['found']} model={res['model']} dup={res.get('dup', False)}")
            if res["found"]:
                send([res["text"]], reply_to=sig.get("msg") or msg_id)
            else:
                if not shown:   # 기사 제목이 이미 붙어 나갔으면 '미확인' 답글도 생략(11/12)
                    send([spike_reason.not_found_text(sig["name"], sig["dir"])], reply_to=sig.get("msg") or msg_id)
                st["pending"].append({"code": sig["code"], "name": sig["name"], "dir": sig["dir"],
                                      "move": sig["note"], "ts": ts, "msg": sig.get("msg") or msg_id, "shown": shown})
        except Exception as e:
            print(f"[warn] 사유 분석 실패 {sig['name']}: {type(e).__name__}")
    save_json(path, st)


def level_steps(rate, mine, listing=False):
    """등락률 rate(%)가 이미 넘은 단계 라벨 목록(낮은 단계부터). 예: +16.2%, 시장 → ["+10%", "+15%"].
    listing=True(상장 첫날)이면 ±30%에서 끝나지 않고 +300%/-40%까지 단계를 잇는다."""
    levels = LEVELS_MINE if mine else LEVELS_MARKET
    sign = "+" if rate > 0 else "-"
    out = [f"{sign}{lv}%" for lv in levels if abs(rate) >= lv]
    if listing:
        extra = LISTING_UP_LEVELS if rate > 0 else LISTING_DOWN_LEVELS
        out += [f"{sign}{lv}%" for lv in extra if abs(rate) >= lv]
        if abs(rate) >= (LISTING_UP_LIMIT if rate > 0 else LISTING_DOWN_LIMIT):
            out.append("상한가" if rate > 0 else "하한가")
        return out
    if abs(rate) >= LIMIT_RATE:
        out.append("상한가" if rate > 0 else "하한가")
    return out


_LISTING_CACHE = {}


def listing_day(code, day):
    """오늘이 이 종목의 상장 첫날인지(하루 1회만 조회해 파일에 기억). 조회 실패는 False."""
    if not _LISTING_CACHE:
        _LISTING_CACHE.update(load_json(STATE_DIR / f"listing_{day}.json", {}))
    if code not in _LISTING_CACHE:
        try:
            import spike_reason
            _LISTING_CACHE[code] = bool(spike_reason.is_listing_day(code))
        except Exception:
            _LISTING_CACHE[code] = False
        save_json(STATE_DIR / f"listing_{day}.json", _LISTING_CACHE)
    return _LISTING_CACHE[code]


def tick():
    now = datetime.datetime.now()
    if not in_session(now):
        # 15:40~15:59 — 마감 복기(하루 1회, 파일 존재로 중복 방지)
        if now.weekday() < 5 and datetime.time(15, 40) <= now.time() <= datetime.time(15, 59):
            try:
                if market_opened(today_str(), now)[0]:      # 휴장일에는 복기할 것이 없다
                    closing_review(read_handoff(), now)
            except Exception as e:
                print(f"[warn] 마감 복기 실패: {e}")
        return
    day = today_str()
    is_open, opened = market_opened(day, now)
    if not is_open:
        if now.minute == 0:
            print(f"{now.strftime('%H:%M')} 휴장 또는 아직 개장 전 — 감시 쉼")
        return
    prep_cache = load_json(STATE_DIR / f"prep_{day}.json", {})
    hist = load_json(STATE_DIR / f"intraday_{day}.json", {})
    sent = load_json(STATE_DIR / f"sent_{day}.json", {})
    ts = now.strftime("%H:%M")

    hd = read_holdings()
    handoff = read_handoff()
    if alerts_allowed(now, opened):
        try:
            level_alerts(handoff, sent, now)
        except Exception as e:
            print(f"[warn] 레벨 알림 실패: {e}")
    mc = read_morning_candidates()
    wl = {**read_watchlist(), **mc, **hd}  # 보유는 워치와 동일 트리거 + 💼 태그, 아침 후보는 🌅
    ranked = {}   # code -> rate (등락 상위 리스트 출신)
    for market in ("KOSPI", "KOSDAQ"):
        for sort in ("up", "down"):
            for s in fetch_rank(sort, market):
                code = s.get("itemCode", "")
                if code:
                    ranked[code] = s
    # 거래대금 상위 — "주가는 조용한데 거래량 폭발" 입구 (2026-09-01, 11/16 수집 경로 복구)
    amount_set = fetch_amount_rank()
    if ranked and not amount_set and alerts_allowed(now, opened) and now.minute % 10 == 0:
        # 등락률 순위는 왔는데 거래대금 순위만 비었다 = 자료 주소가 바뀌었거나 막혔다. 9/11~11/16 두 달 동안
        # 이 목록이 조용히 비어 있었던 일의 재발 방지 — 운영 점검(ops_watch)이 읽는 문구('수집 0건')로 남긴다.
        print("[warn] 거래대금 상위 수집 0건 — 등락률 순위는 왔는데 거래대금 순위만 비어 있음(네이버 순위 자료 확인 필요)")
    mvol = load_json(STATE_DIR / "marketvol_cache.json", {})
    if refresh_market_avg(amount_set, mvol, day):
        save_json(STATE_DIR / "marketvol_cache.json", mvol)
    universe = set(wl) | set(ranked) | amount_set
    quotes = fetch_quotes(universe)

    # 신호: {code, name, sec(up|down|other 섹션), dir(성과 채점용), key(정렬), line, mine, note}
    signals = []
    # 09:00~09:04 침묵 창 — 트리거 평가 없이 이력만 적재해야 sent 오염(미발송 신호가
    # 중복방지에 기록돼 09:05 이후 영영 침묵)이 없다
    silent = not alerts_allowed(now, opened)

    def mark(code, kind, extra=None):
        sent.setdefault(code, {})[kind] = extra if extra is not None else True

    for code, q in quotes.items():
        name, price, rate = q["name"], q["price"], q["rate"]
        mine = code in wl
        tag = "💼" if code in hd else ("🌅" if code in mc and code not in read_watchlist() else ("⭐" if mine else "·"))

        # 이력 적재 (최근 10분)
        h = hist.setdefault(code, [])
        h.append([ts, price])
        del h[:-11]

        if silent:
            continue

        # 시장 스캔분은 유동성 관문(시총·거래대금) 통과 + 개별 종목만 — 내 종목은 면제
        if not mine and (not liquid_ok(q, now) or any(k in name for k in ETF_KEYWORDS)):
            continue

        s = sent.get(code, {})

        # T1 등락률 단계 돌파 — 전일 종가 대비 등락률이 새 단계를 넘을 때만(단계당 하루 1회)
        # 상장 첫날 여부는 ±25%를 넘은 종목만 확인(조회 최소화) — 첫날이면 가격제한폭이 -40%~+300%
        first_day = abs(rate) >= 25 and listing_day(code, day)
        steps = level_steps(rate, mine, listing=first_day)
        done = dict(s.get("lv") or {})
        if first_day and "하한가" in done and rate > -LISTING_DOWN_LIMIT:
            done.pop("하한가")      # 예전 기준(±30%)으로 잘못 찍힌 표시는 지운다
        if first_day and "상한가" in done and rate < LISTING_UP_LIMIT:
            done.pop("상한가")
        new = [x for x in steps if x not in done]
        if new:
            for x in new:
                done[x] = ts
            top = new[-1]
            # 같은 시각에 한꺼번에 넘은 단계는 마지막 것만 표시
            shown = [x for k, x in enumerate(steps) if k == len(steps) - 1 or done[x] != done[steps[k + 1]]]
            path = " → ".join(f"{x} {done[x]}" for x in shown)
            direction = "up" if rate > 0 else "down"
            head = top if top in ("상한가", "하한가") else f"{top} 돌파"
            signals.append({
                "code": code, "name": name, "sec": direction, "dir": direction,
                "key": abs(rate), "mine": mine,
                "line": f"{tag} {name} {head} · 현재 {rate:+.1f}% · {price:,.0f}원"
                        + (" · 상장 첫날(공모가 대비, 제한폭 -40%~+300%)" if first_day else "")
                        + (f" ({path})" if len(shown) > 1 else ""),
                "note": head,
            })
            mark(code, "lv", done)

        # T2b: 거래대금 상위 종목의 거래량 폭발 — 당일 누적이 20일 평균의 3배 이상
        # · 오늘 등락률 단계 알림이 이미 나간(또는 이번 회차에 나가는) 종목은 생략한다(done이 비어 있을 때만).
        #   이 알림의 취지가 '주가는 조용한데 거래만 터진 종목'이라서다 — 복구 첫날(11/16) 4건 중 3건이 몇 분 전에
        #   '+10% 돌파'가 나간 종목이었다(사용자 승인). 거래량이 먼저 터지고 주가가 뒤따르면 두 알림이 차례로 나간다.
        # · 내 종목은 아래 T2와 같은 사건이라, 어느 한쪽이 먼저 나갔으면 다른 쪽은 보내지 않는다
        #   (내 종목은 단계 알림이 있어도 T2가 거래량 3배를 따로 알린다 — 그쪽은 그대로).
        mv = mvol.get(code, {}).get("avg", 0)
        if (code in amount_set and mv > 0 and q["volume"] >= VOL_MULT * mv
                and not done
                and not any(k in name for k in ETF_KEYWORDS)
                and not s.get("t2m") and not (mine and s.get("t2"))):
            mult = q["volume"] / mv
            dot = "🔴" if rate > 0 else ("🔵" if rate < 0 else "⚪")
            signals.append({
                "code": code, "name": name, "sec": "other",
                "dir": "up" if rate >= 0 else "down", "key": mult, "mine": mine,
                "line": f"{tag} {name} 거래대금상위 · 거래량 x{mult:.1f} {dot}{rate:+.1f}% · {price:,.0f}원",
                "note": f"거래량 x{mult:.1f}",
            })
            mark(code, "t2m")

        # 워치리스트 전용 트리거
        p = prep_cache.get(code)
        if p and mine:
            # T2: 거래량 폭증 (당일 등락을 색으로 병기)
            if (p["avg20_vol"] > 0 and q["volume"] >= VOL_MULT * p["avg20_vol"]
                    and not s.get("t2") and not sent.get(code, {}).get("t2m")):
                mult = q["volume"] / p["avg20_vol"]
                dot = "🔴" if rate > 0 else ("🔵" if rate < 0 else "⚪")
                signals.append({
                    "code": code, "name": name, "sec": "other",
                    "dir": "up" if rate >= 0 else "down", "key": mult, "mine": True,
                    # 표시는 종목의 실제 구분으로(💼 보유·🌅 아침 후보·⭐ 관심) — 예전에는 ⭐로 고정이라
                    # 같은 메시지 안에서 한 종목이 단계 줄은 🌅, 거래량 줄은 ⭐로 다르게 찍혔다(11/16)
                    "line": f"{tag} {name} 거래량 x{mult:.1f} {dot}{rate:+.1f}%",
                    "note": f"거래량 x{mult:.1f}",
                })
                mark(code, "t2")
            # T3: 52주 신고/신저
            if price >= p["high52"] and not s.get("t3h"):
                signals.append({"code": code, "name": name, "sec": "other", "dir": "up",
                                "key": 999, "mine": True,
                                "line": f"🚀 {name} 52주 신고가 {price:,.0f}원", "note": "52주 신고가"})
                mark(code, "t3h")
            if price <= p["low52"] and not s.get("t3l"):
                signals.append({"code": code, "name": name, "sec": "other", "dir": "down",
                                "key": 999, "mine": True,
                                "line": f"🧊 {name} 52주 신저가 {price:,.0f}원", "note": "52주 신저가"})
                mark(code, "t3l")

    save_json(STATE_DIR / f"intraday_{day}.json", hist)
    save_json(STATE_DIR / f"sent_{day}.json", sent)

    if silent:
        print(f"{ts} 개장 직후 침묵 창 — 이력만 적재")
        return

    def compose(title, sigs, with_theme):
        lines = [title]
        if with_theme:
            themes = theme_lines(sigs)
            if themes:
                lines += [""] + themes

        def section(header, items, n):
            if not items:
                return []
            items = sorted(items, key=lambda x: -x["key"])
            out = ["", header]
            for it in items[:n]:
                out.append(it["line"])
                why = why_line(it["code"], it["name"])   # 당일 종목뉴스가 있으면 '왜' 한 줄
                if why:
                    out.append(why)
            if len(items) > n:
                out.append(f"… 외 {len(items) - n}건")
            return out

        wide = with_theme and DIGEST_MIN >= 30      # 한 시간치 시장 묶음은 줄을 조금 더 싣는다(내 종목 글은 그대로)
        lines += section("🔴 상승 단계 돌파 (전일 종가 대비)", [x for x in sigs if x["sec"] == "up"], 10 if wide else 8)
        lines += section("🔵 하락 단계 돌파 (전일 종가 대비)", [x for x in sigs if x["sec"] == "down"], 10 if wide else 8)
        lines += section("📢 거래량·52주", [x for x in sigs if x["sec"] == "other"], 6)
        return lines

    for sig in signals:   # 성과 채점 로그는 감지 시점에 기록
        log_signal(sig["code"], sig["name"], sig["dir"], sig["note"])

    # 내 종목(⭐관심·💼보유)은 즉시 단독 발송
    mine_sigs = [x for x in signals if x["mine"]]
    mine_msg = None
    if mine_sigs:
        firsts_path = STATE_DIR / f"firstmsg_{day}.json"
        firsts = load_json(firsts_path, {"codes": {}, "msgs": {}})
        fresh = append_to_first(mine_sigs, firsts, ts, now)
        if fresh:
            head = "📡 내 종목·아침 후보 스파이크" if any("🌅" in x["line"] for x in fresh) else "📡 내 종목 스파이크"
            body = compose(f"{head} {ts}", fresh, with_theme=False)
            mine_msg = send(body)
            if mine_msg:
                text = "\n".join(body)
                if ("💼" in text or "⭐" in text) and EDIT_HINT not in text:
                    text = text.rstrip() + "\n\n" + EDIT_HINT
                firsts["msgs"][str(mine_msg)] = {"ts": ts, "text": _readable(text)}
                for x in fresh:
                    firsts["codes"][x["code"]] = mine_msg
        save_json(firsts_path, firsts)
    try:   # 사유 분석(답글) — 실패해도 스파이크 알림에는 영향 없음. 신호가 없는 회차에도 재확인 대기분을 처리한다
        reason_followups(mine_sigs, mine_msg, day, ts, now)
    except Exception as e:
        print(f"[warn] 사유 분석 단계 실패: {type(e).__name__}: {e}")

    # 시장 스캔분은 큐에 모았다가 DIGEST_MIN분 주기로 묶음 발송 (같은 종목·같은 구역은 최신 줄로 통합)
    # 구역(상승·하락·거래량)이 다르면 따로 둔다 — 예전에는 종목만 보고 덮어써서, 같은 5분 안에 단계 돌파와
    # 거래량 폭발이 함께 나오면 한쪽 줄이 사라졌다(거래량 줄은 하루 1회라 한 번 덮이면 그날 다시 안 나옴).
    pending_path = STATE_DIR / f"pending_{day}.json"
    pending = load_json(pending_path, [])
    for sig in (x for x in signals if not x["mine"]):
        sig["ts"] = ts
        pending = [p for p in pending if (p["code"], p.get("sec")) != (sig["code"], sig["sec"])] + [sig]
    closing = now.time() >= datetime.time(15, 29)
    if pending and ((now.hour * 60 + now.minute) % DIGEST_MIN == 0 or closing):
        first = min(p.get("ts", ts) for p in pending)
        span = ts if first == ts else f"{first}~{ts}"
        lines = compose(f"📡 시장 스파이크 {span} · 시총 1천억↑·거래대금 필터", pending, with_theme=True)
        while len("\n".join(lines)) > 3900 and len(lines) > 6:     # 한 시간치가 길어도 텔레그램 한 통 한도 안으로
            lines.pop()
        send(lines)
        print(f"{ts} 시장 묶음 발송 {len(pending)}건")
        pending = []
    save_json(pending_path, pending)
    if signals:
        print(f"{ts} 신호 {len(signals)}건 (내 종목 {len(mine_sigs)})")


def main():
    load_env()
    ap = argparse.ArgumentParser()
    ap.add_argument("--prep", action="store_true")
    ap.add_argument("--tick", action="store_true")
    args = ap.parse_args()
    if args.prep:
        prep()
    elif args.tick:
        tick()
    else:
        ap.print_help()


if __name__ == "__main__":
    main()

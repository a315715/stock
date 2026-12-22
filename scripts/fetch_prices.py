#!/usr/bin/env python3
"""
台股股價抓取腳本
- 在 GitHub Actions 伺服器端執行，不受瀏覽器 CORS 限制
- 資料來源：Yahoo Finance API
- 輸出：data/prices.json

2026/07/16 修改：抓取完成後，若所有股票的 price/prevClose/change/changePct
四個欄位都跟現有 data/prices.json 完全相同，就跳過寫入，避免沒有股價變化時
也產生新的 Git Commit（例如假日、收盤後重複執行、Yahoo 回傳同一組昨收資料
的情況）。比較時刻意排除 updated/_updated/_ok/_fail 這些每次執行必然不同的
欄位，JSON 結構、既有欄位名稱完全不變。

2026/12/22 修改：
1. 股票清單改由 data/tickers.json 動態讀取，取代原本寫死在程式碼內的
   TICKERS 與 BOND_ETF_TICKERS，日後新增或出清標的（如新增 00927、移除已
   出清之 00937B 與 5880）只需編輯 tickers.json，免修改腳本程式碼。
2. fetch_price() 新增 .TW / .TWO 自動 fallback 機制：先依 tickers.json
   設定的市場別查詢，若失敗則自動改試另一後綴，避免手動分類遺漏導致抓不到價。
3. 完整保留既有 JSON 結構（含 _liveCount/_fallbackCount 診斷欄位）與 log 格式。
"""
import json
import os
import urllib.request
import urllib.error
from datetime import datetime, timezone, timedelta

# 寫入 data/prices.json 時，比較新舊資料是否有變化，只看這幾個欄位
COMPARE_FIELDS = ('price', 'prevClose', 'change', 'changePct')

TICKERS_PATH = 'data/tickers.json'
PRICES_PATH = 'data/prices.json'


def load_tickers():
    """從 data/tickers.json 讀取股票清單，回傳 (tickers_list, two_set)。

    2026/12/22 新增：取代原本寫死的清單（2026/07/13 曾修正 00724B->00937B
    並移除 00881、2882）。改讀外部 JSON 後，只需維護 data/tickers.json。
    """
    if not os.path.exists(TICKERS_PATH):
        raise FileNotFoundError(f'找不到 {TICKERS_PATH}，請先建立股票清單檔案。')

    with open(TICKERS_PATH, 'r', encoding='utf-8') as f:
        cfg = json.load(f)

    tw_list = [str(t).strip() for t in cfg.get('TW', []) if str(t).strip()]
    two_list = [str(t).strip() for t in cfg.get('TWO', []) if str(t).strip()]

    # 保持順序且去除重複
    all_tickers = list(dict.fromkeys(tw_list + two_list))
    return all_tickers, set(two_list)


def _request_yahoo(symbol):
    """對單一 Yahoo symbol 發送請求，支援 query1 / query2 fallback。"""
    url = f'https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?interval=1d&range=1d'
    headers = {
        'User-Agent': 'Mozilla/5.0',
        'Accept': 'application/json',
    }
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode())
            return data['chart']['result'][0]['meta']
    except Exception as e:
        print(f' {symbol} 失敗: {e}')
        # fallback: query2
        try:
            url2 = url.replace('query1', 'query2')
            req2 = urllib.request.Request(url2, headers=headers)
            with urllib.request.urlopen(req2, timeout=10) as resp2:
                data2 = json.loads(resp2.read().decode())
                return data2['chart']['result'][0]['meta']
        except Exception as e2:
            print(f' {symbol} fallback 也失敗: {e2}')
            return None


def fetch_price(ticker, two_set):
    """抓取單一股票現價，回傳 (price, prev_close, source, prev_source) 或 (None, None, None, None)。

    source 是診斷用欄位：'live'＝Yahoo 有回傳 regularMarketPrice（真的即時價）、
    'prevClose_fallback'＝Yahoo 沒回傳 regularMarketPrice，退回用昨收價頂替
    （這種情況下 price==prevClose，change/changePct 一定是 0，不代表今天真的平盤）。

    2026/07/13 新增：之前發現 changePct 全部顯示 0，追查後才知道是這個 fallback
    情況一直發生、但沒有任何紀錄可以確認，這次先加診斷欄位，下次排程跑完看
    log／prices.json 裡的 source 欄位，才能確認是 Yahoo 真的沒有即時資料
    （例如非交易時段），還是查詢方式本身有問題。

    2026/12/22 修改：優先使用 tickers.json 指定的 .TW / .TWO，若失敗則自動改試
    另一後綴，降低人工維護分類錯誤的風險。
    """
    primary_suffix = '.TWO' if ticker in two_set else '.TW'
    fallback_suffix = '.TW' if primary_suffix == '.TWO' else '.TWO'

    for suffix in (primary_suffix, fallback_suffix):
        symbol = ticker + suffix
        meta = _request_yahoo(symbol)
        if meta is not None:
            try:
                price, prev_close, source, prev_source = _extract_price(meta)
                if suffix != primary_suffix:
                    print(f' ({ticker} 使用 fallback 後綴 {suffix} 成功)', end=' ')
                return price, prev_close, source, prev_source
            except Exception as e:
                print(f' {symbol} 解析失敗: {e}')

    return None, None, None, None


def _extract_price(meta):
    """2026/07/13 修正：追到「今日漲跌幅排行沒有數值」的根因——Yahoo 對這批
    台股 symbol 的 meta 裡常常整個沒有 previousClose 這個 key（不是 0 或
    null，是 key 不存在）。原本的寫法 meta.get('previousClose') 拿到 None
    後，下面 `prev_final = prev if prev is not None else price` 會直接拿
    「今天的價格」頂替昨收價，等於每一支都會算出 change=0、changePct=0，
    但 source 卻還是標成 'live'，看起來像今天真的平盤，其實只是昨收價
    抓不到。改成 previousClose 拿不到時，再退一步用 chartPreviousClose——
    這個欄位是 chart API 畫圖用的「基準昨收」，幾乎每個 symbol 都有，
    語意上等同昨收價。額外回傳 prev_source 診斷欄位，之後如果又發生類似
    情況，能直接從 prices.json 看出昨收價是哪個欄位來的。
    """
    live_price = meta.get('regularMarketPrice')
    prev = meta.get('previousClose')
    prev_source = 'previousClose'
    if prev is None:
        prev = meta.get('chartPreviousClose')
        prev_source = 'chartPreviousClose'

    if live_price:
        source = 'live'
        price = live_price
    else:
        # Yahoo 沒給即時價，退回用昨收價頂替——這樣至少畫面上還有數字可顯示，
        # 但這個數字不是今天的即時價，change/changePct 會是 0，用 source 欄位
        # 標記起來，不要讓它看起來像「今天真的平盤」。
        source = 'prevClose_fallback'
        price = prev

    if price is None:
        raise ValueError('meta 裡連 regularMarketPrice、previousClose、chartPreviousClose 都沒有')

    prev_final = prev if prev is not None else price
    return round(float(price), 2), round(float(prev_final), 2), source, prev_source


def load_existing_prices():
    """讀取現有的 data/prices.json，檔案不存在（第一次執行）則回傳 None。"""
    if not os.path.exists(PRICES_PATH):
        return None
    try:
        with open(PRICES_PATH, 'r', encoding='utf-8') as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        # 現有檔案讀不出來（例如損毀），視同沒有舊資料，照常抓新的並寫入
        print(f'讀取現有 {PRICES_PATH} 失敗，視為第一次執行: {e}')
        return None


def has_price_changes(old_prices, new_results):
    """比較新舊資料的 price/prevClose/change/changePct 是否完全相同。

    只要有任一檔股票、任一比較欄位不同，或股票清單本身不同（新增/移除
    追蹤標的），就視為有變化。updated/_updated/_ok/_fail 這些每次執行
    必然不同的欄位，刻意不列入比較。
    """
    if old_prices is None:
        return True

    old_data = old_prices.get('prices', {})

    if set(old_data.keys()) != set(new_results.keys()):
        return True

    for ticker, new_info in new_results.items():
        old_info = old_data.get(ticker, {})
        for field in COMPARE_FIELDS:
            if old_info.get(field) != new_info.get(field):
                return True

    return False


def main():
    # 台灣時間 UTC+8
    tz_tw = timezone(timedelta(hours=8))
    now_tw = datetime.now(tz_tw)
    updated = now_tw.strftime('%Y-%m-%dT%H:%M:%S+08:00')

    tickers, two_set = load_tickers()
    print(f'開始抓取股價，時間：{updated}（共 {len(tickers)} 檔）')

    results = {}
    ok, fail = 0, 0
    live_count, fallback_count = 0, 0

    for ticker in tickers:
        print(f' 抓取 {ticker}...', end=' ')
        price, prev, source, prev_source = fetch_price(ticker, two_set)

        if price is not None:
            change = round(price - prev, 2) if prev else 0
            change_pct = round(change / prev * 100, 2) if prev else 0
            results[ticker] = {
                'price': price,
                'prevClose': prev,
                'change': change,
                'changePct': change_pct,
                'updated': updated,
                'source': source,  # 診斷欄位：'live' 或 'prevClose_fallback'，見 fetch_price() 說明
                'prevSource': prev_source,  # 診斷欄位：昨收價是從 'previousClose' 還是 'chartPreviousClose' 拿到的
            }
            if source == 'live':
                live_count += 1
                print(f'OK（即時） → {price}')
            else:
                fallback_count += 1
                print(f'OK（無即時價，退回用昨收價） → {price}')
            ok += 1
        else:
            results[ticker] = {'price': None, 'updated': updated}
            print('FAIL')
            fail += 1

    existing = load_existing_prices()

    if not has_price_changes(existing, results):
        print('\nNo price changes detected.')
        print('Skip updating prices.json.')
        return

    # 加上整體更新時間；_liveCount/_fallbackCount 是診斷統計，
    # 用來確認「regularMarketPrice 缺失」是不是每次都發生
    output = {
        '_updated': updated,
        '_ok': ok,
        '_fail': fail,
        '_liveCount': live_count,
        '_fallbackCount': fallback_count,
        'prices': results,
    }

    os.makedirs(os.path.dirname(PRICES_PATH), exist_ok=True)
    with open(PRICES_PATH, 'w', encoding='utf-8') as f:
        json.dump(output, f, ensure_ascii=False, indent=2)

    print(f'\n完成：{ok} 支成功（{live_count} 即時／{fallback_count} 退回昨收價），{fail} 支失敗')
    if fallback_count > 0:
        print(f'⚠️ 有 {fallback_count} 支股票 Yahoo 沒回傳即時價（regularMarketPrice 缺失），'
              f'這幾支的 changePct 會是 0，不代表今天真的平盤')
    print(f'已寫入 {PRICES_PATH}')


if __name__ == '__main__':
    main()

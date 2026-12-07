#!/usr/bin/env python3
"""sale_fetch.py — 591 中古屋(買屋)抓取,由 fetch.yml 在租屋抓取之後呼叫。

部署位置:bot repo 的 scripts/sale_fetch.py(本專案原始檔為 actions/sale_fetch.py)。

紅線(ARCHITECTURE「合法性判定」):HTTP 一律交給 curl 以預設 UA 發出,
不帶任何自訂標頭、Cookie、代理,不關 TLS 驗證;失敗只重試、不升級手段。

2026-12-07 實測、設計必須遵守的事實(詳見 ARCHITECTURE 第 1b 項):
- 必帶 type=2 & category=1 & shType=list,否則自訂區間(price=1500_2500、
  houseage=5_20)會被「靜默忽略」—— 回傳看似正常,其實是未篩選的結果。
- 查無物件時不是回空清單:本機回 30 筆「推薦物件」且 is_recommend=1;
  GitHub Actions 上則回 status=0 且沒有 data。兩者都必須當成「0 筆」。
- 列表混入廣告列(delivery 不為空)與 type=8 新建案推薦列,只保留
  type=="2" 且 delivery 為空者。
- toilet 是「剛好 N 衛」且支援逗號多值(2,3 = 2 衛 + 3 衛);pattern=5 是
  5 房以上;kind 不支援多值,固定 9(住宅)。
- 依 posttime 新到舊排序,只抓最新 MAX_PAGES 頁:新物件必在最前面,
  舊物件滑進視窗的誤判由 GAS 端以 meta.floor(視窗最舊刊登時間)擋下。

失敗處理比照租屋:每頁重試 3 次,仍失敗就沿用前次快照並標記 stale,
絕不以空資料覆寫。任何例外都不得讓整個 job 失敗(否則租屋資料也不會提交)。

查詢來源是 filters.json 的 extra_queries(租屋在 queries)。舊版抓取端只讀 queries,
結構上看不到買屋查詢,部署順序反了也不會把買屋條件當租屋去抓。

data/listings.json 與租屋共用:一律原子寫入(同目錄暫存檔 → os.replace),
寫到一半出錯或被中止時,租屋步驟的成果保持原樣;超過大小上限就不寫入買屋資料。

用法:python3 sale_fetch.py --filters config/filters.json --out data/listings.json --prev /tmp/prev.json
"""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import traceback

API = 'https://bff-house.591.com.tw/v1/web/sale/list'
DETAIL_URL = 'https://sale.591.com.tw/home/house/detail/2/{}.html'
PAGE_SIZE = 30          # 實測每頁 30 筆真實物件(另夾 1 筆廣告列)
MAX_PAGES = 2           # 只看最新 60 筆;新物件必在最前面
RETRIES = 3
SAFE_PARAM = re.compile(r'^[0-9,_]*$')   # 查詢參數只允許數字、逗號、底線
SIZE_LIMIT = 950000     # GitHub Contents API 上限 1048576;超過時 GAS 整份讀不到,租屋也會停


def log(msg):
    print(msg, flush=True)


try:                                          # 本機(Windows cp950 主控台)測試時避免亂碼
    sys.stdout.reconfigure(encoding='utf-8')
except (AttributeError, ValueError):
    pass


def to_int(v, default=0):
    try:
        return int(str(v).replace(',', '').strip())
    except (TypeError, ValueError):
        return default


def to_float(v):
    try:
        return float(str(v).replace(',', '').strip())
    except (TypeError, ValueError):
        return None


def first_int(pattern, text):
    m = re.search(pattern, '' if text is None else str(text))
    return int(m.group(1)) if m else None


def norm(v):
    """查詢參數正規化:None / "0" / 空白 → "";其餘轉字串。"""
    s = '' if v is None else str(v).strip()
    return '' if s == '0' else s


def load_json(path):
    try:
        with open(path, encoding='utf-8') as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


# ---------------------------------------------------------------------------
# 查詢網址
# ---------------------------------------------------------------------------
def build_url(q, first_row):
    params = [('type', '2'), ('category', '1'), ('shType', 'list'), ('kind', '9'),
              ('order', 'posttime_desc'), ('regionid', str(to_int(q.get('region_id'))))]
    for key, name in (('section_id', 'section'), ('price', 'price'), ('pattern', 'pattern'),
                      ('toilet', 'toilet'), ('houseage', 'houseage')):
        v = norm(q.get(key))
        if v:
            params.append((name, v))
    if first_row:
        params.append(('firstRow', str(first_row)))
    return API + '?' + '&'.join(k + '=' + v for k, v in params)


def unsafe_params(q):
    """回傳不合法的參數名(防止 filters.json 內容被拼進網址造成注入)。"""
    bad = [k for k in ('section_id', 'price', 'pattern', 'toilet', 'houseage')
           if not SAFE_PARAM.match(norm(q.get(k)))]
    if to_int(q.get('region_id'), None) is None:
        bad.append('region_id')
    return bad


def curl(url, path):
    """以 curl 預設 UA 發出請求,回傳 HTTP 狀態碼字串。-g 關閉網址萬用字元展開([] {})。"""
    try:
        r = subprocess.run(['curl', '-s', '-g', '-o', path, '-w', '%{http_code}', '--max-time', '30', url],
                           capture_output=True, text=True, timeout=60)
        return (r.stdout or '').strip() or '000'
    except (OSError, subprocess.SubprocessError):
        return '000'


# ---------------------------------------------------------------------------
# 回應分類
# ---------------------------------------------------------------------------
def real_rows(rows):
    return [x for x in rows
            if isinstance(x, dict) and str(x.get('type')) == '2'
            and not x.get('delivery') and x.get('houseid')]


def classify(d):
    """回傳 ('rows', 真實物件列, total) / ('empty',) / ('bad', 原因)。"""
    if not isinstance(d, dict):
        return ('bad', '非 JSON')
    status = to_int(d.get('status'), -1)
    data = d.get('data')
    if status == 0 and not data:
        return ('empty',)                     # Actions 上「查無物件」的長相
    if status != 1 or not isinstance(data, dict):
        return ('bad', 'status=%s' % d.get('status'))
    rows = data.get('house_list') or []
    rec = to_int(data.get('is_recommend'), -1)
    if rec == 1:
        return ('empty',)                     # 推薦清單,一筆都不能用
    if rec != 0:
        # 沒有 is_recommend:無資料列就是查無;有資料列卻無法確認不是推薦 → 不採信
        return ('empty',) if not rows else ('bad', 'is_recommend 缺失')
    return ('rows', real_rows(rows), to_int(data.get('total'), 0))


# ---------------------------------------------------------------------------
# 抓單一查詢(最多 MAX_PAGES 頁);失敗回 None
# ---------------------------------------------------------------------------
def fetch_query(q, tmp_path, fetch=curl, sleep=time.sleep):
    sig = q['sig']
    acc, seen = [], set()
    total, complete = 0, False
    for page in range(MAX_PAGES):
        url = build_url(q, page * PAGE_SIZE)
        result = None
        for attempt in range(1, RETRIES + 1):
            code = fetch(url, tmp_path)
            result = classify(load_json(tmp_path)) if code == '200' else ('bad', 'HTTP ' + code)
            log('sale %s 第 %d 頁 第 %d 次 -> HTTP %s %s' % (sig, page + 1, attempt, code,
                                                       result[0] if result[0] != 'bad' else result[1]))
            if result[0] != 'bad':
                break
            if attempt < RETRIES:
                sleep(attempt * 20)
        if result[0] == 'bad':
            return None
        if result[0] == 'empty':
            # 第 1 頁回查無 = 確實 0 筆。之後的頁只有「已翻過總數」才代表取完;
            # 總數內卻回查無屬異常(暫時錯誤或限流),保守視為不完整,讓 GAS 保留 floor ——
            # 誤判為完整會讓 floor 歸零,下一輪從下方滑進視窗的舊物件就會被當新物件推出。
            complete = page == 0 or (total > 0 and page * PAGE_SIZE >= total)
            if not complete:
                log('::warning::sale %s 第 %d 頁在總數 %d 筆內卻回查無,視為視窗不完整'
                    % (sig, page + 1, total))
            break
        rows, t = result[1], result[2]
        if page == 0:
            total = t
        for r in rows:
            if r['houseid'] not in seen:
                seen.add(r['houseid'])
                acc.append(r)
        if total and len(acc) >= total:
            complete = True
            break
        if not rows:
            complete = (total == 0)           # 有效回應且確實 0 筆;否則視窗不完整
            break
        if page + 1 < MAX_PAGES:
            sleep(3)
    return acc, total, complete


# ---------------------------------------------------------------------------
# 客戶端防護:591 曾「靜默忽略」參數,這裡再核對一次。只在欄位可解析時剔除,
# 邊界一律含等號,寧可多收也不誤刪伺服器已判定符合的物件。
# ---------------------------------------------------------------------------
def parse_range(v):
    v = norm(v)
    if '_' not in v:
        return None, None
    lo, hi = v.split('_', 1)
    return (to_int(lo, None) if lo else None), (to_int(hi, None) if hi else None)


def guard_ok(r, q):
    lo, hi = parse_range(q.get('price'))
    p = to_float(r.get('price'))
    if p is not None and ((lo is not None and p < lo) or (hi is not None and p > hi)):
        return False
    lo, hi = parse_range(q.get('houseage'))
    a = to_int(r.get('houseage'), None)
    if a is not None and a > 0 and ((lo is not None and a < lo) or (hi is not None and a > hi)):
        return False                          # houseage=0 有多義(未滿一年/未提供),不據以剔除
    rooms = {x for x in norm(q.get('pattern')).split(',') if x}
    n = first_int(r'(\d+)房', r.get('room'))
    if rooms and n is not None and str(min(n, 5)) not in rooms:
        return False                          # pattern=5 代表 5 房以上
    tmin = to_int(q.get('toilet_min'), 0)
    m = first_int(r'(\d+)衛', r.get('room'))
    if tmin and m is not None and m < tmin:
        return False
    return True


def dedup_key(r):
    """同一間房的判定鍵(使用者決定採嚴格鍵,2026-12-07;見 tools/dedup_lab.py)。"""
    key = [r.get('section_id'), r.get('address'), r.get('price'),
           r.get('area'), r.get('room'), r.get('floor')]
    return hashlib.sha1(json.dumps(key, ensure_ascii=False).encode('utf-8')).hexdigest()[:12]


def to_item(r):
    hid = str(r['houseid'])
    photo = r.get('photo_url') or ''
    if 'noImg' in photo:                      # 591 的「無照片」佔位圖
        photo = ''
    down = None                               # 降價資訊:{from: 原價(萬), diff: 降幅(萬)}
    if to_int(r.get('is_down_price')) == 1 and to_int(r.get('diff_price')) > 0:
        down = {'from': to_int(r.get('original_price')), 'diff': to_int(r.get('diff_price'))}
    return {
        'id': hid, 'cat': 'sale',
        'title': r.get('title') or '',
        'price': r.get('price'),
        'unit_price': r.get('unit_price') or '',
        'area': r.get('area'), 'mainarea': r.get('mainarea'),
        'room': r.get('room') or '', 'floor': r.get('floor') or '',
        'age': r.get('showhouseage') or '',
        'shape': r.get('shape_name') or '',
        'section': r.get('section_name') or '',
        'address': r.get('address') or '',
        'community': r.get('community_name') or '',
        'photo': photo,
        'posttime': to_int(r.get('posttime')),
        'carport': to_int(r.get('price_has_carport')) == 1,
        'down': down,
        'url': DETAIL_URL.format(hid),
        'dk': dedup_key(r),
    }


def make_entry(q, acc, total, complete):
    posts = [p for p in (to_int(r.get('posttime')) for r in acc) if p > 0]
    items, dropped = [], 0
    for r in acc:
        try:
            it = to_item(r) if guard_ok(r, q) else None
        except Exception:                     # 單筆格式異常:只略過該筆,不讓整個查詢卡在舊資料
            traceback.print_exc()
            it = None
        if it is None:
            dropped += 1
        else:
            items.append(it)
    meta = {
        'total': total,
        'complete': complete,
        # 視窗內最舊的刊登時間(含被防護剔除者):GAS 用它擋下「舊物件滑進視窗」的誤判
        'floor': min(posts) if posts else 0,
        'fetched': len(acc),
        'dropped': dropped,
    }
    return items, meta


# ---------------------------------------------------------------------------
def main(argv=None, fetch=curl, sleep=time.sleep):
    ap = argparse.ArgumentParser()
    ap.add_argument('--filters', required=True)
    ap.add_argument('--out', required=True)
    ap.add_argument('--prev', required=True)
    args = ap.parse_args(argv)

    cfg = load_json(args.filters) or {}
    # 只讀 extra_queries:租屋在 queries(見檔頭說明與 ARCHITECTURE 第 8 項)
    queries = [q for q in (cfg.get('extra_queries') or [])
               if isinstance(q, dict) and q.get('category') == 'sale' and q.get('sig')]
    if not queries:
        log('無買屋查詢,略過')
        return 0

    out = load_json(args.out)
    if not isinstance(out, dict):
        log('::warning::讀不到租屋步驟產生的 %s,買屋略過本輪' % args.out)
        return 0
    prev = load_json(args.prev) or {}
    for k in ('results', 'ids', 'stale', 'meta'):
        if not isinstance(out.get(k), dict):
            out[k] = {}

    fd, tmp_path = tempfile.mkstemp(suffix='.json')
    os.close(fd)
    try:
        for i, q in enumerate(queries):
            sig = q['sig']
            if i:
                sleep(3)
            bad = unsafe_params(q)
            res = None
            if bad:
                log('::warning::sale %s 參數不合法 %s,略過' % (sig, bad))
            else:
                try:
                    got = fetch_query(q, tmp_path, fetch=fetch, sleep=sleep)
                    if got is not None:
                        res = make_entry(q, *got)
                except Exception:              # 單一查詢出錯(含資料格式異常)不影響其他查詢
                    traceback.print_exc()
            if res is not None:
                items, meta = res
                out['results'][sig] = items
                out['ids'][sig] = [it['id'] for it in items]
                out['meta'][sig] = meta
                log('sale %s 共 %s 筆,取得 %d 筆(防護剔除 %d)%s' % (
                    sig, meta['total'], len(items), meta['dropped'],
                    '' if meta['complete'] else ',視窗未涵蓋全部'))
            else:
                # 失敗:沿用上一份好資料並標記 stale,絕不用空資料覆寫
                pr, pm = prev.get('results') or {}, prev.get('meta') or {}
                if sig in pr and sig in pm:
                    out['results'][sig] = pr[sig]
                    out['ids'][sig] = (prev.get('ids') or {}).get(sig) or [x.get('id') for x in pr[sig]]
                    out['meta'][sig] = pm[sig]
                out['stale'][sig] = True
                log('sale %s 抓取中斷,沿用前次資料' % sig)
    finally:
        try:
            os.remove(tmp_path)
        except OSError:
            pass

    write_snapshot(args.out, out)
    return 0


def write_snapshot(path, out):
    """原子寫入共用快照(租屋資料也在裡面)。回傳是否寫入。

    - 先在記憶體序列化:591 字串偶有不成對的 UTF-16 代理字元(如 \\ud83d),json.load 照收,
      寫成 UTF-8 時卻會丟例外;以 replace 換成 '?',JSON 結構不受影響。
    - 超過 SIZE_LIMIT 就不寫:原檔(租屋步驟的成果)保持原樣,租屋照常。
    - 暫存檔放在同一目錄再 os.replace:跨檔案系統的 replace 會失敗;
      寫到一半出錯或被中止時,原檔不會變成截斷的 JSON。
    """
    data = (json.dumps(out, ensure_ascii=False, indent=2) + '\n').encode('utf-8', 'replace')
    log('檔案大小: %d bytes(GitHub Contents API 上限 1048576)' % len(data))
    if len(data) > SIZE_LIMIT:
        log('::warning::加入買屋資料後超過 %d bytes,本輪不寫入買屋資料(租屋照常),請減少查詢組數'
            % SIZE_LIMIT)
        return False
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(path)),
                               prefix='.listings-', suffix='.tmp')
    try:
        with os.fdopen(fd, 'wb') as fh:
            fh.write(data)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    return True


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception:
        # 絕不讓買屋的錯誤擋下租屋資料提交
        traceback.print_exc()
        log('::warning::買屋抓取發生未預期錯誤,本輪買屋資料未更新')
        sys.exit(0)

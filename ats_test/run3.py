"""Workday 摸底：每家只发 2-3 个请求，不重试，被拒（429）就不再请求这家。"""
import json, re, time
from collections import Counter
from pathlib import Path
from lib import role_of, SENIOR, session

SITES = json.loads((Path(__file__).parent / 'workday.json').read_text())
t0 = time.time()

def ask(method, url, **kw):
    time.sleep(1)
    try:
        return session.request(method, url, timeout=25, **kw)
    except Exception as e:
        return type(e).__name__

rows, robots = [], {}
for c in SITES:
    base = f"https://{c['host']}"
    row = dict(name=c['name'], host=c['host'], site=c['site'], src=c['src'], at=round(time.time() - t0))
    rows.append(row)
    if c['host'] not in robots:
        robots[c['host']] = ask('GET', base + '/robots.txt')
    r = robots[c['host']]
    row['robots'] = r if isinstance(r, str) else r.status_code
    txt = '' if isinstance(r, str) or r.status_code != 200 else r.text
    maps = re.findall(r'(?im)^sitemap:\s*(\S+)', txt)
    mine = [m for m in maps if f"/{c['site'].lower()}/" in m.lower()]
    row['maps'] = len(maps)
    row['dis'] = re.findall(r'(?im)^disallow:\s*(\S+)', txt)[:6]
    if row['robots'] != 429:
        r = ask('GET', mine[0] if mine else f"{base}/{c['site']}/siteMap.xml")
        row['map'] = r if isinstance(r, str) else r.status_code
        if row['map'] == 200:
            locs = re.findall(r'<loc>\s*([^<\s]+)', r.text)
            jobs = [u for u in locs if '/job/' in u]
            slugs = [re.sub(r'[-_]+', ' ', u.rstrip('/').split('/')[-1].rsplit('_', 1)[0]) for u in jobs]
            hit = [s for s in slugs if role_of(s) and not SENIOR.search(s)]
            row.update(locs=len(locs), jobs=len(jobs), hit=len(hit), ex=hit[:3], lastmod='<lastmod>' in r.text)
    if 429 not in (row['robots'], row.get('map')):
        r = ask('POST', f"{base}/wday/cxs/{c['tenant']}/{c['site']}/jobs",
                json={'appliedFacets': {}, 'limit': 20, 'offset': 0, 'searchText': 'data scientist'})
        row['api'] = r if isinstance(r, str) else r.status_code
        if row['api'] == 200:
            row['total'] = r.json().get('total')
        elif row['api'] == 429:
            row['hdr'] = {k: v for k, v in r.headers.items() if k.lower() in ('retry-after', 'server', 'cf-mitigated', 'x-cache')}
            row['body'] = r.text[:150]
    print('ROW ' + json.dumps(row, ensure_ascii=False), flush=True)
    if time.time() - t0 > 2000:
        break
for k in ('robots', 'map', 'api'):
    print(k, Counter(r.get(k) for r in rows))

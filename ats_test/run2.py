"""第 2 轮：非 Workday 公司全抓一遍，看能有多少美国 intern/NG 岗位。"""
import json, re, time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import pandas as pd
from lib import *
import lib

COMPANIES = json.loads((Path(__file__).parent / 'companies2.json').read_text())
NEWGRAD = re.compile(r'\b(new grad(uate)?s?|graduate|early career|entry[- ]level|university|campus|junior|jr|associate|20(26|27) (start|grad))\b', re.I)
TOO_SENIOR = re.compile(r'\b(iii|iv|v|[3-9]|l[4-9]|distinguished|fellow|expert|president|mgr)\b', re.I)
NUM = dict(one=1, two=2, three=3, four=4, five=5, six=6, seven=7, eight=8, ten=10)
YEARS = re.compile(r'\b(\d{1,2}|one|two|three|four|five|six|seven|eight|ten)\s*(?:\(\d+\)\s*)?\+?\s*(?:(?:-|–|—|to)\s*\d{1,2}\s*\+?\s*)?(?:years?|yrs?)\b(?=(.{0,100}))', re.I | re.S)

def min_years(jd):
    """粗略估计：JD 里所有"N 年经验"里最小的数（本科 5 年或硕士 2 年，算 2）"""
    found = []
    for m in YEARS.finditer(jd or ''):
        if re.search(r'experience|working|building|industry|hands-on|professional', m.group(2), re.I):
            n = m.group(1).lower()
            n = NUM.get(n) or int(n)
            if n <= 15:
                found.append(n)
    return min(found) if found else None

def grade(title, jd):
    if INTERN.search(title):
        return '实习'
    if TOO_SENIOR.search(title):
        return '超过2年'
    y = min_years(jd)
    if y is not None:
        return '2年以内' if y <= 2 else '超过2年'
    return '2年以内' if NEWGRAD.search(title) else '没写年限'

def one(c):
    row = dict(公司=c['name'], 系统=c['provider'], token=c['token'], 来源=c['src'], 结果='成功', 岗位总数=0, 报错='')
    got = []
    try:
        jobs = LIST[c['provider']](c)
        row['岗位总数'] = len(jobs)
        if not jobs:
            row['结果'] = '空'
        for j in jobs:
            if not role_of(j['title']) or SENIOR.search(j['title']):
                continue
            us = job_in_us(j)
            if us is not False and c['provider'] in JD:
                try:
                    JD[c['provider']](c, j)
                except RuntimeError:
                    row['结果'] = '部分成功'
            got.append(dict(公司=c['name'], 系统=c['provider'], 来源=c['src'], 标题=j['title'], 方向=role_of(j['title']),
                            年限=grade(j['title'], j['jd']), 地点=' | '.join(j['locations']),
                            在美国={True: '是', False: '否', None: '不明'}[us],
                            发布日期=j['posted'], 链接=j['url'], id=j['id'], jd=j['jd'] if us is not False else None))
    except Exception as e:
        row['结果'], row['报错'] = '失败', f'{type(e).__name__}: {e}'[:100]
    return row, got

if __name__ == '__main__':
    t0 = time.time()
    print(len(COMPANIES), '家')
    with ThreadPoolExecutor(6) as pool:
        res = list(pool.map(one, COMPANIES))
    companies = pd.DataFrame([r for r, _ in res])
    jobs = pd.DataFrame([g for _, got in res for g in got])
    companies.to_csv(OUT / 'companies.csv', index=False)
    jobs.to_json(OUT / 'jobs.json', orient='records', force_ascii=False)
    print(f'{time.time() - t0:.0f} 秒')
    print(pd.crosstab([companies['系统'], companies['来源']], companies['结果']).to_string())
    print(companies[companies['结果'] == '失败']['报错'].value_counts().head(10).to_string())
    print(Counter(r['status'] for r in lib.request_log))
    us = jobs[jobs['在美国'] == '是']
    print(jobs['在美国'].value_counts().to_string())
    print(pd.crosstab(us['年限'], us['方向'], margins=True).to_string())
    print(pd.crosstab(us['年限'], us['来源']).to_string())

    # 不含 JD 的岗位清单，方便核对
    import hashlib
    SNIP = re.compile(r'[^.\n]{0,70}\b\d{1,2}\s*\+?\s*(?:(?:-|–|—|to)\s*\d{1,2}\s*\+?\s*)?(?:years?|yrs?)\b[^.\n]{0,60}', re.I)
    for _, got in res:
        for j in got:
            if j['在美国'] != '否' and j['年限'] != '超过2年':
                jd = j.pop('jd') or ''
                j['snip'] = [x.strip() for x in SNIP.findall(jd)][:4]
                j['h'] = hashlib.sha1(re.sub(r'\s+', ' ', jd).encode()).hexdigest()[:10]
                j['len'] = len(jd)
                print('ROW ' + json.dumps(j, ensure_ascii=False))

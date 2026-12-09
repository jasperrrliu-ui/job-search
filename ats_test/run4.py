"""Side task: Seattle-area or US-remote Data Scientist jobs, not senior, <= 5 years required."""
import json, re, time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import lib
from lib import LIST, JD, INTERN, place_in_us

lib.WORKDAY_TERMS = ['data scientist', 'data science']
lib.WORKDAY_MAX_PAGES = 3
COMPANIES = json.loads((Path(__file__).parent / 'companies_final.json').read_text())
DS = re.compile(r'\b(data scien(tist|ce)|decision scientist|product scientist)\b', re.I)
SENIOR = re.compile(r'\b(senior|sr|staff|principal|lead|manager|director|head|vp|vice president|architect|distinguished|fellow|chief)\b', re.I)
SEA = re.compile(r'\b(seattle|bellevue|redmond|kirkland|bothell|issaquah|tacoma|everett|renton|sammamish|woodinville|washington state)\b', re.I)
REMOTE = re.compile(r'\b(remote|anywhere|distributed|work from home|wfh)\b', re.I)
NUM = dict(one=1, two=2, three=3, four=4, five=5, six=6, seven=7, eight=8, nine=9, ten=10)
YEARS = re.compile(r'\b(\d{1,2}|one|two|three|four|five|six|seven|eight|nine|ten)\s*(?:\(\d+\)\s*)?\+?\s*(?:(?:-|–|—|to)\s*\d{1,2}\s*\+?\s*)?(?:years?|yrs?)\b(?=(.{0,90}))', re.I | re.S)

def years(jd):
    found = []
    for m in YEARS.finditer(jd or ''):
        if re.search(r'experience|industry|professional|working|building|hands-on', m.group(2), re.I):
            n = NUM.get(m.group(1).lower()) or int(m.group(1))
            if n <= 15:
                found.append((n, (jd[max(0, m.start() - 60):m.end() + 60]).replace('\n', ' ').strip()))
    return found

def where(j):
    locs = ' | '.join(j['locations'])
    if SEA.search(locs) and not re.search(r'washington,? d\.?c|\bdc\b', locs, re.I):
        return 'Seattle area'
    if REMOTE.search(locs):
        parts = [p for p in re.split(r'[|;]', locs) if REMOTE.search(p)]
        if any(place_in_us(re.sub(REMOTE, '', p)) is not False for p in parts):
            return 'Remote'
    return None

from collections import Counter
FUNNEL = Counter()
DROP = []
def one(c):
    out = []
    try:
        for j in LIST[c['provider']](c):
            t = j['title']
            if not DS.search(t):
                continue
            FUNNEL['1 DS title'] += 1
            if SENIOR.search(t) or INTERN.search(t):
                FUNNEL['x senior/intern'] += 1
                continue
            w = where(j)
            if not w:
                FUNNEL['x location'] += 1
                DROP.append(' | '.join(j['locations'])[:60])
                continue
            FUNNEL['2 seattle/remote'] += 1
            if c['provider'] in JD:
                try:
                    JD[c['provider']](c, j)
                except Exception:
                    pass
                w = where(j) or w
            y = years(j['jd'])
            need = min((n for n, _ in y), default=None)
            if need is not None and need > 5:
                FUNNEL['x >5 years'] += 1
                continue
            FUNNEL['3 kept'] += 1
            out.append(dict(company=c['name'], title=t, where=w, location=' | '.join(j['locations'])[:120],
                            years=need, evidence=min(y)[1][:220] if y else '', posted=j['posted'], url=j['url']))
    except Exception as e:
        return c, out, f'{type(e).__name__}: {e}'[:80]
    return c, out, ''

t0 = time.time()
with ThreadPoolExecutor(6) as pool:
    res = list(pool.map(one, COMPANIES))
print(f'{time.time() - t0:.0f}s companies {len(res)} failed {sum(bool(e) for _, _, e in res)}',
      'workday failed', sum(bool(e) for c, _, e in res if c['provider'] == 'workday'))
for _, rows, _ in res:
    for r in rows:
        print('ROW ' + json.dumps(r, ensure_ascii=False))

print('FUNNEL', dict(sorted(FUNNEL.items())))
print('TOPLOC', Counter(DROP).most_common(40))

"""第 1 轮抓取测试，内容和 Colab 里的 Tracker_Test_1 一样。"""
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo

OUT = Path('ats_out')
OUT.mkdir(exist_ok=True)

# 2. 测试的 20 家公司。以后扩公司，就是往这里加行
COMPANIES = [
    {"name": "Pinterest", "provider": "greenhouse", "token": "pinterest"},
    {"name": "Anthropic", "provider": "greenhouse", "token": "anthropic"},
    {"name": "Stripe", "provider": "greenhouse", "token": "stripe"},
    {"name": "Waymo", "provider": "greenhouse", "token": "waymo"},
    {"name": "Lyft", "provider": "greenhouse", "token": "lyft"},
    {"name": "Jane Street", "provider": "greenhouse", "token": "janestreet"},
    {"name": "OpenAI", "provider": "ashby", "token": "openai"},
    {"name": "Socure", "provider": "ashby", "token": "socure"},
    {"name": "Clay", "provider": "ashby", "token": "claylabs"},
    {"name": "ElevenLabs", "provider": "ashby", "token": "elevenlabs"},
    {"name": "Zoox", "provider": "lever", "token": "zoox"},
    {"name": "MoonPay", "provider": "lever", "token": "moonpay"},
    {"name": "Spotify", "provider": "lever", "token": "spotify"},
    {"name": "Public Storage", "provider": "smartrecruiters", "token": "publicstorage"},
    {"name": "ServiceNow", "provider": "smartrecruiters", "token": "servicenow"},
    {"name": "Comcast", "provider": "workday", "token": "Comcast_Careers", "host": "comcast.wd115.myworkdayjobs.com", "tenant": "comcast", "site": "Comcast_Careers"},
    {"name": "CVS Health", "provider": "workday", "token": "CVS_Health_Careers", "host": "cvshealth.wd1.myworkdayjobs.com", "tenant": "cvshealth", "site": "CVS_Health_Careers"},
    {"name": "Jabil", "provider": "workday", "token": "Jabil_Careers", "host": "jabil.wd5.myworkdayjobs.com", "tenant": "jabil", "site": "Jabil_Careers"},
    {"name": "Hewlett Packard Enterprise", "provider": "workday", "token": "Jobsathpe", "host": "hpe.wd5.myworkdayjobs.com", "tenant": "hpe", "site": "Jobsathpe"},
    {"name": "PNC Financial Services", "provider": "workday", "token": "External", "host": "pnc.wd5.myworkdayjobs.com", "tenant": "pnc", "site": "External"},
]
print(len(COMPANIES), '家')

# 3. 发请求。429 = 请求太多，被限流
import time
import requests

session = requests.Session()
session.headers['User-Agent'] = 'careergraph-course-project/0.1'
request_log = []      # 每次请求都记一笔，最后用来看有没有 429

def fetch(method, url, **kw):
    """失败先等再试，最多 3 次。404、403 这类再试也没用，直接报错。"""
    for attempt in range(3):
        status = None
        try:
            r = session.request(method, url, timeout=30, **kw)
            status = r.status_code
        except requests.RequestException as e:
            error = type(e).__name__
        request_log.append({'host': url.split('/')[2], 'status': status})
        if status == 200:
            return r.json()
        if status is not None:
            error = f'HTTP {status}'
            if status != 429 and status < 500:
                break
        if attempt < 2:
            wait = 5 * 2 ** attempt                      # 等 5 秒，再等 10 秒
            if status == 429:
                after = r.headers.get('Retry-After', '')
                wait = min(60, max(wait, int(after) if after.isdigit() else 0))
            time.sleep(wait)
    raise RuntimeError(error)

# 4. 五种招聘系统。list_xxx 拿岗位列表，jd_xxx 给单个岗位补 JD
import re, html

def to_text(s):
    """HTML 变文字，保留换行"""
    s = html.unescape(s or '')
    s = re.sub(r'(?i)<li[^>]*>', '\n- ', s)
    s = re.sub(r'(?i)<br\s*/?>|</(p|div|li|ul|ol|h\d)>', '\n', s)
    s = html.unescape(re.sub(r'<[^>]+>', '', s))
    return re.sub(r'\n\s*\n+', '\n', re.sub(r'[ \t\xa0]+', ' ', s)).strip()

def job(id, title, locations, url, posted=None, country=None, jd=None, path=None):
    return dict(id=str(id), title=title.strip(), locations=[x for x in locations if x], url=url,
                posted=str(posted)[:10] if posted else None, country=country, jd=jd, path=path)

# ---- 一次拿全：1 个请求，岗位和 JD 一起回来 ----
def list_greenhouse(c):
    d = fetch('GET', f"https://boards-api.greenhouse.io/v1/boards/{c['token']}/jobs?content=true")
    return [job(j['id'], j['title'], [(j.get('location') or {}).get('name')], j['absolute_url'],
                j.get('first_published'), jd=to_text(j.get('content'))) for j in d['jobs']]

def list_ashby(c):
    d = fetch('GET', f"https://api.ashbyhq.com/posting-api/job-board/{c['token']}")
    return [job(j['id'], j['title'],
                [j.get('location')] + [x.get('location') for x in j.get('secondaryLocations') or []],
                j['jobUrl'], j.get('publishedAt'), jd=to_text(j.get('descriptionHtml'))) for j in d['jobs']]

def list_lever(c):
    d = fetch('GET', f"https://api.lever.co/v0/postings/{c['token']}?mode=json")
    out = []
    for j in d:
        cat = j.get('categories') or {}
        posted = datetime.fromtimestamp(j['createdAt'] / 1000).date() if j.get('createdAt') else None
        # 旧 Tracker 漏了 lists，里面正是要求列表
        parts = [j.get('descriptionPlain') or '']
        parts += [x.get('text', '') + '\n' + to_text(x.get('content')) for x in j.get('lists') or []]
        parts.append(j.get('additionalPlain') or '')
        out.append(job(j['id'], j['text'], cat.get('allLocations') or [cat.get('location')],
                       j['hostedUrl'], posted, jd='\n'.join(parts).strip()))
    return out

# ---- 先列表，通过快筛的再取 JD ----
def list_smartrecruiters(c):
    out, offset = [], 0
    while True:
        d = fetch('GET', f"https://api.smartrecruiters.com/v1/companies/{c['token']}/postings",
                  params={'limit': 100, 'offset': offset})
        for j in d['content']:
            loc = j.get('location') or {}
            place = ', '.join(x for x in (loc.get('city'), loc.get('region'), loc.get('country')) if x)
            out.append(job(j['id'], j['name'], [place],
                           f"https://jobs.smartrecruiters.com/{c['token']}/{j['id']}",
                           j.get('releasedDate'), country=loc.get('country')))
        offset += len(d['content'])
        if not d['content'] or offset >= d['totalFound']:
            return out

def jd_smartrecruiters(c, j):
    d = fetch('GET', f"https://api.smartrecruiters.com/v1/companies/{c['token']}/postings/{j['id']}")
    sections = ((d.get('jobAd') or {}).get('sections') or {}).values()
    j['jd'] = '\n'.join(x.get('title', '') + '\n' + to_text(x.get('text')) for x in sections)

# ---- 只能搜：旧代码搜 15 个词，这里搜 4 个 ----
WORKDAY_TERMS = ['data scientist', 'data engineer', 'data analyst', 'machine learning']
WORKDAY_MAX_PAGES = 10     # 每个词最多看 200 条，按相关度排，后面的基本不相关
WORKDAY_PAUSE = 1.0        # 每次请求后歇 1 秒

def list_workday(c):
    api = f"https://{c['host']}/wday/cxs/{c['tenant']}/{c['site']}"
    found, errors = {}, []
    for term in WORKDAY_TERMS:
        try:
            total = None
            for page in range(WORKDAY_MAX_PAGES):
                d = fetch('POST', api + '/jobs', json={'appliedFacets': {}, 'limit': 20,
                                                       'offset': page * 20, 'searchText': term})
                time.sleep(WORKDAY_PAUSE)
                rows = d.get('jobPostings') or []
                total = d.get('total') if total is None else total     # 总数只有第一页可信
                for r in rows:
                    if r.get('title') and r.get('externalPath'):
                        p = r['externalPath']
                        found[p] = job(p, r['title'], [r.get('locationsText')],
                                       f"https://{c['host']}/{c['site']}{p}", path=p)
                if len(rows) < 20 or (page + 1) * 20 >= (total or 0):
                    break
        except RuntimeError as e:
            errors.append(f'{term}: {e}')       # 一个词失败，别的词照样搜
            if '429' in str(e):
                break                           # 被限流就别再敲这家的门
    if errors and not found:
        raise RuntimeError(errors[0])
    c['partial'] = errors
    return list(found.values())

def jd_workday(c, j):
    d = fetch('GET', f"https://{c['host']}/wday/cxs/{c['tenant']}/{c['site']}{j['path']}")['jobPostingInfo']
    time.sleep(WORKDAY_PAUSE)
    j['jd'] = to_text(d.get('jobDescription'))
    j['posted'] = d.get('startDate')
    j['locations'] = [x for x in [d.get('location')] + (d.get('additionalLocations') or []) if x] or j['locations']
    j['country'] = (d.get('country') or {}).get('descriptor')

LIST = dict(greenhouse=list_greenhouse, ashby=list_ashby, lever=list_lever,
            smartrecruiters=list_smartrecruiters, workday=list_workday)
JD = dict(smartrecruiters=jd_smartrecruiters, workday=jd_workday)

# 5. 快筛。想放宽或收紧，改这里
SENIOR = re.compile(r'\b(senior|sr|staff|principal|lead|manager|director|head|vp|vice president|architect|supervisor)\b', re.I)
INTERN = re.compile(r'\b(intern|interns|internship|co-?op)\b', re.I)
ROLE = [
    ('MLE', re.compile(r'\b(machine learning|ml)\s+engineer', re.I)),
    ('DE',  re.compile(r'\bdata\s+engineer', re.I)),
    ('DS',  re.compile(r'\bdata\s+scien(tist|ce)', re.I)),
    ('DA',  re.compile(r'\bdata\s+(analyst|analytics)', re.I)),
]
# 旧规则会漏的实习标题，比如 "Machine Learning Intern"、"Data & Analytics Intern"
ROLE_INTERN = [
    ('MLE', re.compile(r'\b(machine learning|ml)\b', re.I)),
    ('DA',  re.compile(r'\bdata\s*(&|and)\s*analytics\b', re.I)),
]
NOT_OURS = re.compile(r'\b(research|researcher|scientist|software|hardware|compilers?|firmware)\b', re.I)

def role_of(title):
    for name, p in ROLE:
        if p.search(title):
            return name
    if INTERN.search(title) and not NOT_OURS.search(title):
        for name, p in ROLE_INTERN:
            if p.search(title):
                return name

STATES = 'AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC'.split()
US_WORD = re.compile(r'\b(united states( of america)?|usa|u\.s\.a?|us|puerto rico)\b', re.I)
US_STATE = re.compile(r'(^|[,\s\-(/])(' + '|'.join(STATES) + r')\b(?!\w)')
US_NAME = re.compile(r'\b(alabama|alaska|arizona|arkansas|california|colorado|connecticut|delaware|florida|hawaii|idaho|illinois|indiana|iowa|kansas|kentucky|louisiana|maine|maryland|massachusetts|michigan|minnesota|mississippi|missouri|montana|nebraska|nevada|new (hampshire|jersey|mexico|york)|nyc|north carolina|ohio|oklahoma|oregon|pennsylvania|rhode island|tennessee|texas|utah|vermont|virginia|washington|wisconsin|wyoming|san francisco|sf|bay area|seattle|boston|chicago|austin|dallas|houston|denver|atlanta|los angeles|palo alto|mountain view|menlo park|sunnyvale|san mateo|foster city|redwood city|san diego|philadelphia|pittsburgh|miami|phoenix|detroit|nashville|charlotte|brooklyn|cambridge, ma|cupertino|bellevue|santa clara|lehi)\b', re.I)
NON_US = re.compile(r'\b(canada|toronto|vancouver|montreal|ottawa|uk|united kingdom|england|london|ireland|dublin|germany|berlin|munich|france|paris|spain|madrid|barcelona|italy|milan|netherlands|amsterdam|sweden|stockholm|poland|warsaw|krakow|portugal|lisbon|switzerland|zurich|czech|prague|serbia|belgrade|hungary|budapest|romania|bucharest|greece|athens|austria|vienna|norway|denmark|finland|israel|tel aviv|turkey|uae|dubai|qatar|india|bengaluru|bangalore|hyderabad|chennai|pune|mumbai|gurgaon|gurugram|noida|delhi|china|beijing|shanghai|shenzhen|hong kong|taiwan|taipei|japan|tokyo|korea|seoul|singapore|malaysia|penang|vietnam|indonesia|jakarta|philippines|manila|thailand|australia|sydney|melbourne|new zealand|brazil|sao paulo|são paulo|mexico city|guadalajara|monterrey|mexico|argentina|buenos aires|colombia|bogota|chile|santiago|costa rica|emea|apac|latam|europe)\b', re.I)

def place_in_us(s):
    """True 在美国，False 不在，None 看不出来"""
    if US_WORD.search(s):
        return True
    if NON_US.search(re.sub(r'new mexico|dublin, (ca|oh)', '', s, flags=re.I)):
        return False
    if US_STATE.search(s) or US_NAME.search(s):
        return True
    return None

def job_in_us(j):
    if j['country']:
        one = j['country'].strip().lower()
        if one in ('us', 'usa', 'united states', 'united states of america'):
            return True
        if not j['locations'] or len(j['locations']) == 1:
            return False
    parts = [p for loc in j['locations'] for p in re.split(r'[;|]', loc)]
    seen = [place_in_us(p) for p in parts if p.strip()]
    if True in seen:
        return True
    return False if seen and None not in seen else None

# 6. 开始抓
import pandas as pd

pd.set_option('display.width', 250, 'display.max_columns', 30, 'display.max_rows', 500, 'display.max_colwidth', 70)

def display(x):
    print(x.to_string())

company_rows, kept = [], []
for c in COMPANIES:
    t0 = time.time()
    before = len(request_log)
    row = dict(公司=c['name'], 系统=c['provider'], 结果='成功', 岗位总数=0, 方向符合=0, 在美国=0, 地点不明=0, 报错='')
    try:
        jobs = LIST[c['provider']](c)
        row['岗位总数'] = len(jobs)
        if c.get('partial'):
            row['结果'], row['报错'] = '部分成功', '; '.join(c['partial'])
        match = [j for j in jobs if role_of(j['title']) and not SENIOR.search(j['title'])]
        row['方向符合'] = len(match)
        jd_fail = 0
        for j in match:
            us = job_in_us(j)
            # 地点明确不在美国就不取 JD；看不出来的（比如 "2 Locations"）取了 JD 再判断
            if c['provider'] in JD and us is not False:
                try:
                    JD[c['provider']](c, j)
                    us = job_in_us(j)
                except RuntimeError as e:
                    jd_fail += 1
            row['在美国'] += us is True
            row['地点不明'] += us is None
            if us is not False:
                kept.append(dict(公司=c['name'], 系统=c['provider'], 标题=j['title'], 方向=role_of(j['title']),
                                 类型='实习' if INTERN.search(j['title']) else '正式岗',
                                 地点=' | '.join(j['locations']), 在美国='是' if us else '不明',
                                 发布日期=j['posted'], JD字数=len(j['jd'] or ''), 链接=j['url'], id=j['id'], jd=j['jd']))
        if jd_fail:
            row['结果'], row['报错'] = '部分成功', f"{row['报错']} {jd_fail} 个 JD 没取到".strip()
    except Exception as e:
        row['结果'], row['报错'] = '失败', f'{type(e).__name__}: {e}'[:120]
    row['请求数'], row['秒'] = len(request_log) - before, round(time.time() - t0, 1)
    company_rows.append(row)
    print(f"{row['结果']:<5} {c['name']:<28} {c['provider']:<16} 共 {row['岗位总数']:>4} 个，美国 {row['在美国']:>3} 个，{row['秒']} 秒 {row['报错']}")

companies = pd.DataFrame(company_rows)
jobs = pd.DataFrame(kept)
companies.to_csv(OUT / 'companies.csv', index=False)
jobs.to_json(OUT / 'jobs.json', orient='records', force_ascii=False, indent=1)

# 7. 结论
ok = int((companies['结果'] != '失败').sum())
limited = sum(r['status'] == 429 for r in request_log)
wd_429 = sum(r['status'] == 429 and 'myworkdayjobs' in r['host'] for r in request_log)
wd_all = sum('myworkdayjobs' in r['host'] for r in request_log)
short = int((jobs['JD字数'] < 300).sum()) if len(jobs) else 0

print('公司成功     ', f'{ok}/{len(companies)}', '过' if ok >= 18 else '没过，目标 18')
print('Workday 429  ', f'{wd_429}/{wd_all} 次请求', '过' if wd_429 == 0 else '没过，被限流了')
print('其他 429     ', limited - wd_429, '次')
print('JD 缺失或太短', f'{short}/{len(jobs)}')
print()
print('注意：这里还没按"2 年以内"筛，那是后面解析做的')
display(companies)
if len(jobs):
    us = jobs[jobs['在美国'] == '是']
    display(pd.crosstab(us['方向'], us['类型'], margins=True, margins_name='合计'))

if len(jobs):
    display(jobs.sample(min(20, len(jobs)), random_state=1)[['公司', '标题', '方向', '类型', '地点', '在美国', '发布日期', '链接']])

from collections import Counter
print(Counter((r['host'], r['status']) for r in request_log if r['status'] != 200))

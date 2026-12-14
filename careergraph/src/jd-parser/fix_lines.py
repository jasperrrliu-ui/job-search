"""Tidy split JD lines: join "Key:" + single short value, treat "Key:" before a list as the list's heading,
and cut long multi-sentence lines into sentences. Works on already-split lines (same function for training
data and the live pipeline)."""
import re

ABBR = re.compile(r"(\b(e\.g|i\.e|etc|vs|Inc|Co|Ltd|Corp|Jr|Sr|Dr|Mr|Ms|Mrs|St|No|approx|incl|U\.S|U\.K|a\.m|p\.m)|\b[A-Z])\.$")
SENT = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9(\"“])")
NOSPACE = re.compile(r"(?<=[a-z]{2}[.!?])(?=[A-Z][a-z]+\s)")  # "projects.These opportunities"
INLINE_KEY = re.compile(r"^[^:]{1,40}:\s+\S")


def words(t):
    return len(t.split())


def is_key(t):
    t = t.strip()
    return t.endswith(':') and words(t) <= 6


def short(t, n=8):
    return words(t) <= n and not t.strip().endswith(':')


def sentences(t):
    out, buf = [], ''
    for part in SENT.split(t):
        buf = f'{buf} {part}'.strip() if buf else part
        if not ABBR.search(buf):
            out.append(buf)
            buf = ''
    if buf:
        out.append(buf)
    return out


def tidy(lines):
    """lines: dicts with text, section_heading, is_heading, had_bullet (in order). Returns new dicts with 'src' = list
    of original indexes."""
    n, out, i = len(lines), [], 0
    heading_until = None  # (key text, stop) for lists under a "Key:" line
    while i < n:
        a = dict(lines[i], src=[i])
        t = a['text'].strip()
        if is_key(t) and i + 1 < n and short(lines[i + 1]['text']):
            c = lines[i + 2] if i + 2 < n else None
            single = (c is None or is_key(c['text']) or c.get('is_heading') or INLINE_KEY.match(c['text'].strip())
                      or not short(c['text'], 12))
            if single:
                b = lines[i + 1]
                out.append(dict(b, text=f"{t} {b['text'].strip()}", src=[i, i + 1], had_bullet=a['had_bullet'] or b['had_bullet']))
                i += 2
                continue
            a['is_heading'] = 1
            out.append(a)
            heading_until = t
            i += 1
            continue
        if heading_until:
            if a.get('is_heading') or is_key(t) or (not a.get("had_bullet") and words(t) > 15):
                heading_until = None
            else:
                if heading_until.rstrip(':').strip().lower() != (a.get('section_heading') or '').rstrip(':').strip().lower():
                    a['sub_heading'] = heading_until
        glued = bool(NOSPACE.search(t))
        t = NOSPACE.sub(' ', t)
        a['text'] = t
        parts = sentences(t) if words(t) >= 20 or glued else [t]
        if len(parts) > 1:
            out.extend(dict(a, text=p) for p in parts)
        else:
            out.append(a)
        i += 1
    for r in out:
        r.setdefault('sub_heading', '')
        r['ends_with_colon'] = int(r['text'].rstrip().endswith(':'))
        r['has_digit'] = int(any(ch.isdigit() for ch in r['text']))
        r['n_words'] = words(r['text'])
    return out

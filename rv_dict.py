"""Readiverse：字典、單字收藏、句子收藏（做法跟雅思練習室一樣，資料各自分開，可以從雅思練習室匯入）

書庫/
  _單字收藏.json   {"vocab": [{w, k, ctx, title, book, page, t, src, forgot, forgotT, note}]}   新的在前面
  _句子收藏.json   [{id, text, ctx, title, book, page, t, status, error, key, zh, pattern, note, examples, more}]
  _字典快取.json   {單字: {t, src: cambridge|local|none, ex: [[英文, 中文]], hw, tried, exBy}}
"""
import json, os, re, threading, time, queue, glob, shutil, subprocess, urllib.parse
from html.parser import HTMLParser

LOCK = threading.RLock()
_get_lib = None
_ai_json = None


def init(get_lib, ai_json):
    global _get_lib, _ai_json
    _get_lib, _ai_json = get_lib, ai_json
    threading.Thread(target=_phrase_worker, daemon=True).start()
    with LOCK:                                     # 上次沒做完的句子分析：接著做
        for x in phrases():
            if x.get('status') in ('pending', 'running'): PHQ.put(x['id'])


def _read(p, d):
    try:
        with open(p, encoding='utf-8') as f: return json.load(f)
    except Exception: return d


def _write(p, data):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + '.%d.tmp' % threading.get_ident()
    with open(tmp, 'w', encoding='utf-8') as f: json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, p)


def VOCF(): return os.path.join(_get_lib(), '_單字收藏.json')
def PHRF(): return os.path.join(_get_lib(), '_句子收藏.json')
def CACHEF(): return os.path.join(_get_lib(), '_字典快取.json')


def wkey(w): return re.sub(r"[^a-z0-9' -]", '', str(w).lower().replace('’', "'")).strip()


# ---------- 本機字典（ECDICT，跟雅思練習室同一份 字典.json；沒有也可以，只是少了離線查詢）----------
HERE = os.path.dirname(os.path.abspath(__file__))
DICT_CANDS = [os.path.join(HERE, '字典.json'), os.path.expanduser('~/.readiverse/字典.json'),
              os.path.expanduser('~/Downloads/ielts-practice-room/字典.json'), os.path.expanduser('~/Downloads/雅思聽寫練習室/字典.json')]
_dict = None


BUNDLED_DICT = os.path.join(HERE, 'assets', 'dict.json.gz')     # App 裡附的字典（ECDICT，MIT 授權）：Windows、新電腦裝好就能查


def local_dict():
    global _dict
    if _dict is None:
        p = next((c for c in DICT_CANDS if os.path.exists(c)), None)
        if p: _dict = _read(p, None)
        if not _dict and os.path.exists(BUNDLED_DICT):
            try:
                import gzip
                with gzip.open(BUNDLED_DICT, 'rt', encoding='utf-8') as f: _dict = json.load(f)
            except Exception: _dict = None
        if not _dict: _dict = {'d': {}, 'inf': {}}
    return _dict


# 不規則變化：變化形 → 原形（字典裡很多變化形沒有自己的解釋，或是只有不常用的意思，例如 felt 毛氈、saw 鋸子）
IRREG = dict(x.split(':') for x in (
    'was:be were:be been:be am:be is:be are:be had:have has:have did:do done:do does:do made:make said:say went:go gone:go came:come '
    'took:take taken:take gave:give given:give knew:know known:know found:find told:tell became:become began:begin begun:begin '
    'brought:bring bought:buy caught:catch taught:teach held:hold kept:keep meant:mean met:meet paid:pay ran:run sat:sit sent:send '
    'spent:spend stood:stand understood:understand wrote:write written:write spoke:speak spoken:speak broke:break broken:break '
    'chose:choose chosen:choose drove:drive driven:drive ate:eat eaten:eat fell:fall fallen:fall forgot:forget forgotten:forget '
    'got:get gotten:get grew:grow grown:grow hid:hide hidden:hide lain:lie led:lead lost:lose rose:rise risen:rise sang:sing sung:sing '
    'shook:shake shaken:shake slept:sleep stole:steal stolen:steal struck:strike swam:swim threw:throw thrown:throw wore:wear worn:wear '
    'won:win built:build heard:hear sold:sell fought:fight sought:seek dealt:deal drew:draw drawn:draw flew:fly flown:fly froze:freeze '
    'frozen:freeze hung:hang laid:lay lent:lend rode:ride ridden:ride rang:ring rung:ring sank:sink shot:shoot shone:shine slid:slide '
    'spun:spin stuck:stick stung:sting swore:swear sworn:swear swept:sweep tore:tear torn:tear woke:wake woken:wake wept:weep '
    'felt:feel left:leave saw:see seen:see thought:think lay:lie fed:feed bled:bleed fled:flee bent:bend lit:light bit:bite bitten:bite '
    'forgave:forgive forgiven:forgive arose:arise arisen:arise beaten:beat bore:bear borne:bear dug:dig hit:hit hurt:hurt let:let '
    'quit:quit shut:shut spread:spread upset:upset withdrew:withdraw withdrawn:withdraw overcame:overcome undertook:undertake '
    'better:good best:good worse:bad worst:bad more:many most:many less:little least:little further:far farther:far '
    'children:child men:man women:woman feet:foot teeth:tooth geese:goose mice:mouse people:person lives:life wives:wife knives:knife '
    'leaves:leaf halves:half selves:self shelves:shelf wolves:wolf criteria:criterion phenomena:phenomenon analyses:analysis '
    'crises:crisis theses:thesis hypotheses:hypothesis data:datum media:medium').split())
REF_RE = re.compile(r'([a-z]+)\s*的\s*(?:過去式|過去分詞|現在分詞|複數|比較級|最高階|第三人稱單數|-?ing\s*形式)')


def _rule_bases(k, strong_only=False):
    """規則變化的可能原形。回傳 [(原形, 是否很確定)]：重複子音（getting）、-ying（lying）、-ied（tried）很確定"""
    c = []
    if k.endswith('ying') and len(k) == 5: c.append((k[:-4] + 'ie', True))         # lying、dying、tying（只有這種短字）
    if k.endswith('ing') and len(k) > 5:
        b = k[:-3]
        if len(b) > 2 and b[-1] == b[-2] and b[-1] not in 'lsz': c.append((b[:-1], True))
        c += [(b + 'e', False), (b, False)]
    if k.endswith('ied') and len(k) > 4: c.append((k[:-3] + 'y', True))
    if k.endswith('ed') and len(k) > 3:
        b = k[:-2]
        if len(b) > 2 and b[-1] == b[-2] and b[-1] not in 'lsz': c.append((b[:-1], True))
        c += [(k[:-1], False), (b, False)]
    if k.endswith('ies') and len(k) > 4: c.append((k[:-3] + 'y', False))
    if k.endswith('es') and len(k) > 3: c.append((k[:-2], False))
    if k.endswith('s') and not k.endswith('ss') and len(k) > 3: c.append((k[:-1], False))
    if k.endswith('iest') and len(k) > 5: c.append((k[:-4] + 'y', False))
    if k.endswith('ier') and len(k) > 4: c.append((k[:-3] + 'y', False))
    for suf in ('est', 'er'):
        if k.endswith(suf) and len(k) > len(suf) + 2:
            b = k[:-len(suf)]
            if len(b) > 2 and b[-1] == b[-2]: c.append((b[:-1], False))
            c += [(b + 'e', False), (b, False)]
    if k.endswith("'s"): c.append((k[:-2], True))
    return [x for x in c if not strong_only or x[1]]


def candidates(k):
    INF = local_dict().get('inf', {})
    c = [k, IRREG.get(k, ''), INF.get(k, '')] + [b for b, _ in _rule_bases(k)]
    c += [x.replace('ise', 'ize') for x in list(c) if 'ise' in x]
    out = []
    for x in c:
        if x and x not in out: out.append(x)
    return out


def _senses(e):
    """解釋第一個詞性有幾個意思（看這個字自己的解釋夠不夠完整）"""
    first = re.split(r'[；;]', e or '')[0]
    return len([x for x in re.split(r'[,，]', first) if x.strip()])


LOCAL_V = 3                      # 本機字典查法的版本：改了查法就加一，舊的快取會重查


_POS = {}
def _verb_mostly(k):
    """這個字在真實文章裡大多當動詞用嗎（Google Books Ngram 的詞性統計）？
    bored、tired 多半是形容詞；getting、asked 幾乎都是動詞。連不上回 None（照原本的規則）"""
    if k in _POS: return _POS[k]
    r = _ng_query(','.join(k + '_' + t for t in ('VERB', 'ADJ', 'NOUN')))
    if r is None: return None
    f = {g.split('_')[-1]: v for g, v in r}
    if not f: _POS[k] = None; return None
    _POS[k] = f.get('VERB', 0) >= max(f.get('ADJ', 0), f.get('NOUN', 0)); return _POS[k]


def local_lookup(k):
    """本機字典。變化形（getting、went、felt）也給原形的意思：
    - 這個字自己沒有解釋、或只寫「go的過去式」：直接給原形
    - 動詞變化（-ing／-ed、不規則）：自己的解釋很少（getting 只有「採煤」）就原形放前面；自己的解釋很完整（meaning、feeling）就自己放前面
    - 名詞複數、比較級（studies、happier）：自己有解釋就只用自己的"""
    D = local_dict().get('d', {})
    own = D.get(k, '')
    m = REF_RE.search(own or '')
    base = IRREG.get(k) or (m.group(1) if m and m.group(1) != k else '')
    verbish = bool(base) or k.endswith(('ing', 'ed')); guessed = False
    selfverb = bool(own) and bool(re.search(r'\bv[ti]?\.', own)) and not m                            # need、feed、proceed：自己就是動詞原形，不要再猜原形
    if not base and not selfverb:
        for b, strong in _rule_bases(k):
            if b == k or b not in D or len(b) < 3 or D[b].lstrip().startswith('['): continue                # 只有專業術語的（[醫]翻放機）不算
            if k.endswith(('ing', 'ed')) and not strong and not re.search(r'\bv[ti]?\.', D[b]) and not _verb_mostly(k): continue   # -ing／-ed 的原形要是動詞（字典沒寫，但實際上多半當動詞用也算）
            guessed = not strong
            if own and not k.endswith(('ing', 'ed')): break                                              # 複數、比較級：自己的解釋就夠了
            base = b; break
    if base and base in D and base != k:
        bm = D[base]
        if not own or re.match(r'^\s*[a-z]+\s*的', own): return '（%s）%s' % (base, bm)                    # went → （go）…
        if not verbish: return own
        vm = _verb_mostly(k) if k.endswith(('ing', 'ed')) or k in IRREG else None
        if vm is False: return own if guessed else '%s ／ （%s）%s' % (own, base, bm)                    # bored、building：多半當形容詞／名詞（照拼字猜的原形就不附了：seed≠see、evening≠even）
        if vm is None and _senses(own) >= 3 and k not in IRREG: return '%s ／ （%s）%s' % (own, base, bm)   # 連不上：自己的意思很完整就放前面
        return '（%s）%s ／ %s：%s' % (base, bm, k, own)                                                    # getting → （get）…
    if own: return own
    for c in candidates(k)[1:]:
        if c in D: return '（%s）%s' % (c, D[c])
    return ''


# ---------- Cambridge 英漢（繁體）----------
UA = 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36'
POS = {'noun': 'n.', 'verb': 'v.', 'adjective': 'adj.', 'adverb': 'adv.', 'preposition': 'prep.', 'conjunction': 'conj.',
       'pronoun': 'pron.', 'determiner': 'det.', 'exclamation': 'excl.', 'phrasal verb': 'phr v.', 'idiom': 'idiom',
       'modal verb': 'modal v.', 'auxiliary verb': 'aux v.', 'number': 'num.', 'predeterminer': 'predet.', 'suffix': 'suffix', 'prefix': 'prefix'}


def fetch(url):
    import urllib.request
    try:
        req = urllib.request.Request(url, headers={'User-Agent': UA, 'Accept-Language': 'en-GB,en;q=0.9'})
        with urllib.request.urlopen(req, timeout=8) as r:
            return r.geturl(), r.read().decode('utf-8', 'ignore')
    except Exception:
        try:
            out = subprocess.run(['curl', '-sL', '--max-time', '8', '-A', UA, '-w', '\n__URL__%{url_effective}', url],
                                 capture_output=True, timeout=12).stdout.decode('utf-8', 'ignore')
            body, _, final = out.rpartition('\n__URL__')
            return final.strip(), body
        except Exception:
            return '', ''


class CamParser(HTMLParser):
    """抓 Cambridge 英漢（繁體）頁面：詞性、每個義項的中文、例句（英文＋中文）"""
    def __init__(self):
        super().__init__(); self.stack = []; self.pos = ''; self.cap = None; self.buf = ''; self.items = []
        self.headword = ''; self.hw_cap = False; self.examples = []; self.reg = ''
    def _in(self, cls): return any(cls in c for t, c in self.stack)
    def handle_starttag(self, tag, attrs):
        a = dict(attrs); cls = a.get('class', '') or ''; cs = cls.split()
        if tag not in ('br', 'img', 'input', 'meta', 'link', 'source', 'hr'): self.stack.append((tag, cls))
        if tag == 'div' and 'dsense' in cs: self.reg = ''
        if tag == 'span' and ('dregion' in cs or 'dusage' in cs) and not self._in('examp'): self.cap = 'reg'; self.buf = ''
        elif tag == 'span' and 'deg' in cs and self._in('examp'): self.cap = 'eg'; self.buf = ''
        elif tag == 'span' and 'dtrans' in cs and a.get('lang') == 'zh-Hant' and self._in('examp'): self.cap = 'egtr'; self.buf = ''
        elif tag == 'span' and 'dpos' in cs: self.cap = 'pos'; self.buf = ''
        elif 'dtrans' in cs and a.get('lang') == 'zh-Hant' and not self._in('examp') and not self._in('dexamp'): self.cap = 'tr'; self.buf = ''
        elif 'hw' in cs and 'dhw' in cs and not self.headword: self.hw_cap = True; self.buf_hw = ''
    def handle_endtag(self, tag):
        if self.cap and self.stack and self.stack[-1][0] == tag:
            cls = self.stack[-1][1].split()
            if self.cap == 'pos' and 'dpos' in cls: self.pos = self.buf.strip(); self.cap = None
            elif self.cap == 'eg' and 'deg' in cls:
                t = re.sub(r'\s+', ' ', self.buf).strip(); self.cap = None
                if t and len(self.examples) < 6: self.examples.append([t, ''])
            elif self.cap == 'egtr' and 'dtrans' in cls:
                t = re.sub(r'\s+', '', self.buf).strip(); self.cap = None
                if t and self.examples and not self.examples[-1][1]: self.examples[-1][1] = t
            elif self.cap == 'reg' and ('dregion' in cls or 'dusage' in cls):
                r = self.buf.strip(); self.cap = None
                lab = '英式' if r in ('UK', 'mainly UK') else '美式' if r in ('US', 'mainly US') else ''
                if lab: self.reg = lab
            elif self.cap == 'tr' and 'dtrans' in cls:
                t = re.sub(r'\s+', '', self.buf.strip())
                if t and self.reg: t = '（%s）%s' % (self.reg, t)
                if t: self.items.append((self.pos, t))
                self.cap = None
        if self.hw_cap and self.stack and self.stack[-1][0] == tag:
            self.headword = self.buf_hw.strip(); self.hw_cap = False
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag: del self.stack[i:]; break
    def handle_data(self, d):
        if self.cap: self.buf += d
        if self.hw_cap: self.buf_hw += d


CAM_BLOCKED = [0]      # Cambridge 擋自動連線（Cloudflare）時：一天內不再試


def cambridge(word):
    if time.time() < CAM_BLOCKED[0]: return None
    final, html = fetch('https://dictionary.cambridge.org/dictionary/english-chinese-traditional/' + urllib.parse.quote(word))
    f = final or ''
    if not html: return None                       # 連不上
    if '<title>Just a moment' in html[:600] or 'challenge-platform' in html[:3000]:
        CAM_BLOCKED[0] = time.time() + 86400; return None
    ok_url = 'english-chinese-traditional' in f or '英語-漢語-繁體' in urllib.parse.unquote(f)
    last = urllib.parse.unquote(f.split('?')[0].rstrip('/').split('/')[-1])
    if not ok_url or 'spellcheck' in f or 'search' in f.lower() or last in ('english-chinese-traditional', '英語-漢語-繁體'):
        return ('', '', [])
    p = CamParser()
    try: p.feed(html)
    except Exception: pass
    groups = {}
    for pos, t in p.items:
        ab = POS.get(pos.lower(), pos.lower() + '.' if pos else '')
        lst = groups.setdefault(ab, [])
        for piece in re.split(r'[；;]', t):
            piece = piece.strip(' ，,')
            if piece and piece not in lst and len(lst) < 4: lst.append(piece)
        if len(groups) > 3: break
    text = '　'.join(('%s %s' % (k, '；'.join(v))).strip() for k, v in groups.items() if v)
    return (text, p.headword, p.examples[:3])


def freedict(w):
    """Free Dictionary API（dictionaryapi.dev，免費、不用金鑰）：音標、發音音檔、英英解釋、例句"""
    import urllib.request
    try:
        req = urllib.request.Request('https://api.dictionaryapi.dev/api/v2/entries/en/' + urllib.parse.quote(w), headers={'User-Agent': 'Readiverse'})
        with urllib.request.urlopen(req, timeout=8) as r: j = json.loads(r.read().decode('utf-8'))
    except urllib.error.HTTPError as e:
        return {} if e.code == 404 else None
    except Exception:
        return None
    if not isinstance(j, list) or not j: return {}
    ph = next((x.get('phonetic') for x in j if x.get('phonetic')), '') or next((p.get('text') for x in j for p in x.get('phonetics', []) if p.get('text')), '')
    audio = ''
    for x in j:
        for p in x.get('phonetics', []):
            a = p.get('audio') or ''
            if a and (not audio or '-uk' in a): audio = a
    defs = []
    for x in j:
        for m in x.get('meanings', []):
            for d in m.get('definitions', [])[:2]:
                if len(defs) < 5: defs.append({'pos': m.get('partOfSpeech', ''), 'def': d.get('definition', ''), 'ex': d.get('example', '')})
    return {'phonetic': ph, 'audio': audio, 'defs': defs}


def lookup(w):
    """查一個字（或片語）：快取 → Cambridge → 本機字典"""
    k = wkey(w)
    if not k: return {'t': '', 'src': 'none'}
    with LOCK:
        cache = _read(CACHEF(), {})
        c = cache.get(k)
    if c and 'en' not in c and len(k.split()) <= 3:          # 還沒查過英英：補上
        en = freedict(k)
        if en is not None:
            with LOCK:
                cache = _read(CACHEF(), {}); c = cache.get(k) or c; c['en'] = en; cache[k] = c; _write(CACHEF(), cache)
    if c and (c.get('src') in ('cambridge', 'ai') or (c.get('t') and c.get('lv') == LOCAL_V and time.time() - c.get('tried', 0) < 7 * 86400)): return c   # 沒查到的不記；舊版本機字典的結果重查
    res, offline = None, False
    for cand in candidates(k)[:3]:
        r = cambridge(cand)
        if r is None: offline = True; break
        if r[0]:
            res = {'t': r[0] if cand == k else '（%s）%s' % (cand, r[0]), 'src': 'cambridge', 'ex': r[2], 'hw': r[1]}; break
    if not res:
        t = local_lookup(k)
        res = {'t': t, 'src': 'local' if t else 'none', 'tried': time.time(), 'lv': LOCAL_V}
        if offline: res['offline'] = True
    if not res.get('t') and len(k.split()) <= 5:                 # 字典都查不到：請 AI 解釋（記下來，下次直接用）
        try:
            j = explain(k)
            if j.get('zh'):
                res.update(t=('%s %s' % (j.get('pos') or '', j['zh'])).strip(), src='ai')
                if j.get('note'): res['note'] = j['note']
                if j.get('ex') and not res.get('ex'): res['ex'] = [[str(a), str(b)] for a, b in j['ex'] if a][:2]; res['exBy'] = 'ai'
        except Exception: pass
    if len(k.split()) <= 3:
        en = freedict(k)
        if en is not None: res['en'] = en
    with LOCK:
        cache = _read(CACHEF(), {}); old = cache.get(k) or {}
        if old.get('ex') and not res.get('ex'): res['ex'] = old['ex']; res['exBy'] = old.get('exBy')
        if 'en' not in res and 'en' in old: res['en'] = old['en']
        cache[k] = res; _write(CACHEF(), cache)
    return res


def explain(w, ctx=''):
    """AI：這個字（片語）在這個句子裡是什麼意思"""
    j = _ai_json('An English learner is reading a book and does not understand "%s"%s. Explain it for them. Reply with ONLY JSON: '
                 '{"pos": "part of speech (n./v./adj./adv./phr v./idiom...)", "zh": "its meaning IN THIS SENTENCE in natural Traditional Chinese (台灣用語), short", '
                 '"base": "dictionary form if different, else empty", "note": "1 short sentence in Traditional Chinese if there is something worth knowing (nuance, register, common collocation), else empty", '
                 '"ex": [["another natural example sentence using it in the same meaning", "中文翻譯"]]}'
                 % (w, (' in this sentence: "%s"' % str(ctx)[:500]) if ctx else ''), dict, 120)
    return {k: j.get(k) for k in ('pos', 'zh', 'base', 'note', 'ex')}


def ai_examples(w):
    """Cambridge 沒有例句時：請 AI 寫 2 句（附中文）"""
    k = wkey(w)
    with LOCK:
        c = _read(CACHEF(), {}).get(k) or {}
    if c.get('ex'): return c['ex']
    j = _ai_json('Write 2 natural example sentences in British English using the word or phrase "%s" in its most common meaning, '
                 'each with a natural Traditional Chinese (台灣用語) translation. Reply with ONLY JSON: {"ex": [["English sentence", "中文翻譯"], ["...", "..."]]}' % w, dict, 120)
    ex = [[str(a), str(b)] for a, b in (x for x in (j.get('ex') or []) if isinstance(x, (list, tuple)) and len(x) == 2)][:3]
    if ex:
        with LOCK:
            cache = _read(CACHEF(), {}); e = cache.get(k) or {}; e['ex'] = ex; e['exBy'] = 'ai'; cache[k] = e; _write(CACHEF(), cache)
    return ex


# ---------- 單字收藏 ----------
def vocab():
    with LOCK:
        j = _read(VOCF(), {})
        return j.get('vocab') or [] if isinstance(j, dict) else []


def _save_vocab(L):
    _write(VOCF(), {'vocab': L})


def vocab_marks():
    """文章裡畫底線用：每個收藏的字＋快取裡的中文（不連網路）"""
    with LOCK:
        cache = _read(CACHEF(), {})
    return [dict(v, m=(cache.get(v['k']) or {}).get('t', '')) for v in vocab()]



# ---------- 搭配詞（跟雅思練習室一樣）：先查真實語料（Google Books Ngram、Datamuse），再請 AI 整理 ----------
# AI 只能從語料裡查到的候選挑選、分組、翻中文、造例句；語料裡沒有的搭配不會出現
def COLF(): return os.path.join(_get_lib(), '_搭配詞.json')
COL_BUSY = set()
COL_STOP = set(('the a an and or but of to in on at for with by from as is was are were be been being it its this that these those his her their our my your '
                'he she they we you i me him them us which who whom whose what when where why how not no so if than then there here also very more most '
                'such some any all each other into about over after before between through during s t , . ; : " \' ( ) - -- ! ?').split())


def _getj(url, t=12):
    import urllib.request
    try:
        req = urllib.request.Request(url, headers={'User-Agent': UA, 'Accept': 'application/json'})
        with urllib.request.urlopen(req, timeout=t) as r: return json.loads(r.read().decode('utf-8', 'ignore'))
    except Exception:
        try:
            out = subprocess.run(['curl', '-sL', '--max-time', str(t), '-A', UA, url], capture_output=True, timeout=t + 4).stdout
            return json.loads(out.decode('utf-8', 'ignore')) if out.strip() else None
        except Exception: return None


NG_LOCK = threading.Lock(); NG_LAST = [0.0]


def _ng_query(content):
    """Google Books Ngram：[(片語, 每十億字出現幾次)]；連不上回 None。
    Google 短時間查太多次會回 429（暫時擋掉）：全部請求排隊、每次間隔 1.5 秒，被擋就等一下再試"""
    url = ('https://books.google.com/ngrams/json?content=' + urllib.parse.quote(content, safe='*,')
           + '&year_start=2000&year_end=2019&corpus=en&smoothing=0')
    for wait in (0, 5, 12, 25, 40):
        if wait: time.sleep(wait)
        with NG_LOCK:
            gap = 1.5 - (time.time() - NG_LAST[0])
            if gap > 0: time.sleep(gap)
            d = _getj(url, 15); NG_LAST[0] = time.time()
        if isinstance(d, list):
            out = []
            for e in d:
                if not isinstance(e, dict) or not e.get('ngram') or '(All)' in e['ngram'] or '*' in e['ngram']: continue
                ts = [x for x in (e.get('timeseries') or []) if isinstance(x, (int, float))]
                out.append((str(e['ngram']), round(sum(ts) / len(ts) * 1e9, 2) if ts else 0))
            return out
    return None


def _ng_freq(phrases):
    """每個片語的頻率；查不到的（被擋）不會出現在結果裡"""
    out = {}
    ps = list(dict.fromkeys(re.sub(r'\s+', ' ', str(p or '').strip().lower()) for p in phrases if p))
    for i in range(0, len(ps), 12):
        r = _ng_query(','.join(ps[i:i + 12]))
        if r is None: continue
        got = {g.lower(): f for g, f in r}
        for p in ps[i:i + 12]: out[p] = got.get(p, 0)
    return out


def _col_candidates(w):
    """語料裡這個字的常見搭配；Ngram 查不到（連不上、被擋）回 None，不要拿不完整的結果去存"""
    w = w.lower(); one = len(w.split()) == 1; cands = {}
    def add(g, f, src):
        g = re.sub(r'\s+', ' ', g.strip().lower())
        if w not in g or g == w: return
        other = [t for t in g.split() if t not in w.split()]
        if not other or all(t in COL_STOP for t in other): return
        if g not in cands or cands[g]['f'] < f: cands[g] = {'g': g, 'f': f, 'src': src}
    pts = (['* ' + w, '* a ' + w, '* the ' + w, w + ' *', w + ' of *', w + ' for *', w + ' to *', w + ' in *', w + ' with *', 'be ' + w + ' *']
           if one else ['* ' + w, w + ' *'])
    r = _ng_query(','.join(pts))                         # 一次查完全部句型
    if r is None: return None
    for g, f in r: add(g, f, 'ngram')
    if one:
        dm = []
        for rel, fmt in (('rel_jjb', '{x} ' + w), ('rel_jja', w + ' {x}')):
            d = _getj('https://api.datamuse.com/words?' + rel + '=' + urllib.parse.quote(w) + '&max=12')
            if isinstance(d, list): dm += [fmt.format(x=str(e.get('word') or '')) for e in d if isinstance(e, dict) and e.get('word')]
        if dm:
            fr = _ng_freq(dm)
            for g in dm:
                if fr.get(g.lower(), 0) > 0: add(g, fr[g.lower()], 'datamuse')
    return sorted(cands.values(), key=lambda x: -x['f'])[:45]


def colloc(w, ctx='', force=False):
    """這個字的常見搭配（有快取）"""
    w = str(w or '').strip()[:60]; k = wkey(w)
    if not k: raise ValueError('沒有字')
    with LOCK: old = (_read(COLF(), {}) or {}).get(k)
    if not force and old: return old
    if k in COL_BUSY:                                  # 收藏時的背景整理還在跑：等它好
        for _ in range(180):
            time.sleep(1)
            if k not in COL_BUSY: break
        with LOCK: got = (_read(COLF(), {}) or {}).get(k)
        if got: return got
        raise RuntimeError('整理搭配詞失敗，等一下再試')
    COL_BUSY.add(k)
    try:
        cands = _col_candidates(k)
        if cands is None: raise RuntimeError('Google Books 語料庫暫時連不上（可能查太多次被暫時擋住），過一兩分鐘再試')
        if not cands:
            rec = {'w': w, 't': int(time.time() * 1000), 'items': [], 'avoid': [], 'none': True}
        else:
            lst = '\n'.join('%d. %s  (%s per billion words)' % (i, c['g'], c['f']) for i, c in enumerate(cands))
            j = _ai_json('These are REAL corpus collocations of the English word "' + w + '" found in Google Books Ngram / Datamuse, with their frequency:\n' + lst + '\n'
                         + (' The word was seen in this sentence: "' + str(ctx)[:400] + '" (prefer the meaning used there).\n' if ctx else '')
                         + 'Pick the ones useful for a reader learning English and group them by pattern (e.g. "verb + a reputation", "adjective + reputation", "reputation for + noun"). '
                         'You may ONLY use numbers from the list above; never add collocations that are not listed. Skip noise (names, fragments, odd meanings). '
                         'For each picked number give the display form in base form (e.g. "earned a reputation" -> "earn"). 2-4 groups, 2-6 items each, '
                         'each group with one short natural example sentence using one of its items, and a short Traditional Chinese (台灣用語) meaning.\n'
                         'Also give 0-2 typical Taiwanese-learner mistakes as {"wrong", "right"} where "right" is a listed collocation.\n'
                         'Reply with ONLY one JSON object: {"items": [{"type": "verb + a reputation", "pick": [3, 7], "words": ["build", "earn"], "ex": "...", "zh": "..."}], "avoid": [{"wrong": "...", "right": "..."}]}',
                         dict, 150)
            items = []
            for it in (j.get('items') or []):
                if not isinstance(it, dict): continue
                pk = it.get('pick') or []; ws = it.get('words') or []; words, freq, grams = [], [], []
                for n, i in enumerate(pk):
                    try: c = cands[int(i)]
                    except Exception: continue
                    if c['g'] in grams: continue
                    words.append(str(ws[n] if n < len(ws) and ws[n] else c['g'])[:40]); freq.append(c['f']); grams.append(c['g'])
                if words: items.append({'type': str(it.get('type') or '')[:60], 'words': words, 'freq': freq, 'grams': grams,
                                        'ex': str(it.get('ex') or '')[:300], 'zh': str(it.get('zh') or '')[:80]})
            avoid = []
            av = [a for a in (j.get('avoid') or []) if isinstance(a, dict) and a.get('wrong') and a.get('right')][:3]
            if av:
                fr = _ng_freq([a['wrong'] for a in av] + [a['right'] for a in av])
                for a in av:
                    fw, fg = fr.get(str(a['wrong']).lower().strip()), fr.get(str(a['right']).lower().strip())
                    if fw is None or not fg or fw > fg * 0.2: continue            # 其實也常見的就不列
                    avoid.append({'wrong': str(a['wrong'])[:60], 'right': str(a['right'])[:60]})
            rec = {'w': w, 't': int(time.time() * 1000), 'items': items[:5], 'avoid': avoid}
        with LOCK:
            c = _read(COLF(), {}) or {}; c[k] = rec; _write(COLF(), c)
        return rec
    finally:
        COL_BUSY.discard(k)


def colloc_warm(w, ctx=''):
    """收藏單字時：在背景先把搭配詞整理好"""
    def go():
        try: colloc(w, ctx)
        except Exception: pass
    threading.Thread(target=go, daemon=True).start()


SYN_BUSY = set()


def synonyms(w, ctx=''):
    """同義詞／替換說法：AI 挑 3-5 個常用的（照收藏時那句的意思），再用 Google Books 語料排「哪個最常用」。
    回傳 [{"w", "zh", "note", "f"}]（f：每十億字出現幾次，查不到語料就沒有 f，照 AI 的順序）"""
    w = str(w or '').strip()[:80]
    if not wkey(w): return []
    j = _ai_json('An English learner saved the English word or phrase "%s"%s. '
                 'Give 3-5 COMMON synonyms or alternative expressions with the same meaning as used there (for a phrase, other common ways to say it). '
                 'Only words or phrases a learner will really meet and use — no rare, archaic or overly literary ones. Use the same part of speech / form so they can replace it. '
                 'For each: "w" the synonym (base form), "zh" its meaning in short natural Traditional Chinese (台灣用語), '
                 '"note" a very short Traditional Chinese note on how it differs from "%s" (語氣更強、比較口語、比較正式、只用在…), or "" if it is basically the same. '
                 'Reply with ONLY JSON: {"syn": [{"w": "...", "zh": "...", "note": "..."}]}'
                 % (w, (' while reading this sentence: "%s"' % str(ctx)[:400]) if ctx else '', w), dict, 120)
    out, seen = [], {wkey(w)}
    for x in j.get('syn') or []:
        if not isinstance(x, dict) or not x.get('w'): continue
        k = wkey(x['w'])
        if not k or k in seen: continue
        seen.add(k); out.append({'w': str(x['w'])[:60], 'zh': str(x.get('zh') or '')[:60], 'note': str(x.get('note') or '')[:60]})
    out = out[:5]
    try:                                            # 哪個最常用：真實語料的頻率（連不上就照 AI 的順序）
        fr = _ng_freq([x['w'] for x in out])
        if fr:
            for x in out:
                f = fr.get(re.sub(r'\s+', ' ', x['w'].strip().lower()))
                if f is not None: x['f'] = f
            if any(x.get('f') for x in out): out.sort(key=lambda x: -(x.get('f') or 0))
    except Exception: pass
    return out


FORM_BUSY = set()
POS_ZH = {'noun': 'n.', 'verb': 'v.', 'adjective': 'adj.', 'adverb': 'adv.', 'n': 'n.', 'v': 'v.', 'adj': 'adj.', 'adv': 'adv.'}


def word_forms(w):
    """詞性變化（同一個字家族）：同一個字的其他詞性（debate n. → debate v.）、衍生字（debatable adj.）、不規則變化。
    回傳 [{"w", "pos", "zh", "note"}]；第一筆以後照常用程度排。片語（有空格）沒有詞性變化 → []"""
    w = str(w or '').strip()[:40]
    if not wkey(w) or ' ' in w.strip(): return []
    j = _ai_json('Word family of the English word "%s" for a learner. List: (1) the word itself once for EACH part of speech it is commonly used as '
                 '(e.g. "debate" as noun AND as verb), (2) its common derived words in other parts of speech (noun / verb / adjective / adverb, '
                 'including common un-/in-/dis- forms), (3) irregular past / past participle forms only if irregular. '
                 'Only forms a learner will really meet — no rare ones; at most 8 items, most common first. '
                 'For each: "w" the word, "pos" one of noun / verb / adjective / adverb / past / past participle, '
                 '"zh" its meaning in short natural Traditional Chinese (台灣用語), '
                 '"note" a very short Traditional Chinese usage note (常用搭配或句型，例如 debate about／over sth、及物動詞) or "". '
                 'Reply with ONLY JSON: {"forms": [{"w": "...", "pos": "...", "zh": "...", "note": "..."}]}' % w, dict, 120)
    out, seen = [], set()
    for x in j.get('forms') or []:
        if not isinstance(x, dict) or not x.get('w'): continue
        pos = str(x.get('pos') or '').strip().lower()
        key = (wkey(x['w']), pos)
        if not key[0] or key in seen: continue
        seen.add(key); out.append({'w': str(x['w'])[:40], 'pos': pos[:20], 'zh': str(x.get('zh') or '')[:60], 'note': str(x.get('note') or '')[:70]})
    return out[:8]


# 還沒收藏的字先查過的同義詞、詞性變化（三讀的答案框）：存起來，之後加入字典直接帶進去，不用再問一次 AI
def PREF(): return os.path.join(_get_lib(), '_單字預查.json')


def _pre_get(k):
    with LOCK: return (_read(PREF(), {}) or {}).get(k) or {}


def _vocab_extra(kind, busy, k, make, force=False, w=''):
    """收藏的字存在收藏裡；還沒收藏的（有給 w）存在預查裡。同一個字同時只問一次 AI"""
    k = wkey(k)
    saved = lambda: next((x for x in vocab() if x['k'] == k), None)
    def have():
        v = saved()
        if v and v.get(kind) is not None: return v[kind]
        x = _pre_get(k).get(kind)
        if x is not None and v: vocab_update(k, **{kind: x})
        return x
    if not k or not (saved() or wkey(w)): raise ValueError('沒有這個字')
    if not force:
        x = have()
        if x is not None: return x
    if k in busy:
        for _ in range(90):
            time.sleep(1)
            if k not in busy: break
        x = have()
        if x is not None: return x
    busy.add(k)
    try:
        v = saved(); x = make(v)
        if saved(): vocab_update(k, **{kind: x})
        else:
            with LOCK:
                c = _read(PREF(), {}) or {}; c.setdefault(k, {})[kind] = x; _write(PREF(), c)
        return x
    finally:
        busy.discard(k)


def vocab_forms(k, force=False, w=''):
    """詞性變化（舊的字第一次打開單字頁才補）"""
    return _vocab_extra('forms', FORM_BUSY, k, lambda v: word_forms(v['w'] if v else w), force, w)


def vocab_syn(k, force=False, w='', ctx=''):
    """同義詞（舊的字第一次打開才補）"""
    return _vocab_extra('syn', SYN_BUSY, k, lambda v: synonyms(v['w'], v.get('ctx') or '') if v else synonyms(w, ctx), force, w)


def vocab_add(w, ctx='', title='', book='', page=None, src='reading'):
    w = re.sub(r'\s+', ' ', str(w)).strip(" .,;:!?\"“”‘’()")[:80]; k = wkey(w)
    if not k: raise ValueError('不是英文單字')
    with LOCK:
        L = vocab(); old = next((v for v in L if v['k'] == k), None)
        if old: dup = True
        else:
            dup = False
            L.insert(0, {'w': w, 'k': k, 'ctx': str(ctx)[:600], 'title': str(title)[:200], 'book': book, 'page': page, 't': int(time.time() * 1000), 'src': src})
            _save_vocab(L)
    syn = {}
    def go():                                       # 查字典的同時請 AI 找同義詞（一起收藏進去）
        try: syn['v'] = vocab_syn(k)
        except Exception: pass
    th = threading.Thread(target=go, daemon=True); th.start()
    if not dup: threading.Thread(target=lambda: _quiet(vocab_forms, k), daemon=True).start()   # 詞性變化：背景存起來，不用等
    m = lookup(w)
    if not dup and len(k.split()) <= 3: colloc_warm(w, ctx)
    th.join(45)
    return {'dup': dup, 'k': k, 'meaning': m, 'syn': syn.get('v')}


def _quiet(f, *a):
    try: f(*a)
    except Exception: pass


# 三讀第一遍送出時：在背景先把每個字的小視窗內容查好（字典、同義詞、詞性變化、搭配詞），點開就看得到。
# 一次最多 3 個字同時問；搭配詞一個一個查（Google Books 查太快會被擋）。查過的都有存，不會重問
WARMQ = {}


def _warm_put(name, n, job):
    with LOCK:
        q = WARMQ.get(name)
        if q is None:
            q = WARMQ[name] = queue.Queue()
            def run():
                while True: _quiet(*q.get())
            for _ in range(n): threading.Thread(target=run, daemon=True).start()
    q.put(job)


def warm_cards(items):
    seen = set()
    for x in (items or [])[:80]:
        if not isinstance(x, dict): continue
        w = re.sub(r'\s+', ' ', str(x.get('w') or '')).strip()[:80]; k = wkey(w); ctx = str(x.get('ctx') or '')[:600]
        if not k or k in seen: continue
        seen.add(k); n = len(k.split())
        _warm_put('ai', 3, (vocab_syn, k, False, w, ctx))
        if n > 4: continue                              # 長片語：小視窗只有同義說法
        _warm_put('ai', 3, (lookup, w))
        if n == 1: _warm_put('ai', 3, (vocab_forms, k, False, w))
        if n <= 3: _warm_put('col', 1, (colloc, w, ctx[:300]))
    return len(seen)


def vocab_update(k, **kw):
    with LOCK:
        L = vocab(); v = next((x for x in L if x['k'] == k), None)
        if not v: return None
        v.update(kw); _save_vocab(L); return v


def vocab_del(k):
    with LOCK:
        L = [v for v in vocab() if v['k'] != k]; _save_vocab(L)


# ---------- 句子收藏：AI 在背景抽出值得學的片語、句型 ----------
PHQ = queue.Queue()


def phrases():
    with LOCK:
        j = _read(PHRF(), [])
        return j if isinstance(j, list) else []


def _phr_update(pid, **kw):
    with LOCK:
        L = phrases(); x = next((p for p in L if p.get('id') == pid), None)
        if x: x.update(kw); _write(PHRF(), L)
        return x


def phrase_add(text, ctx='', title='', book='', page=None, src='reading'):
    text = re.sub(r'\s+', ' ', str(text)).strip()[:300]
    if len(text.split()) < 2: raise ValueError('句子至少要兩個字')
    with LOCK:
        L = phrases(); low = text.lower()
        d = next((p for p in L if (p.get('text') or '').lower() == low), None)
        if d: return {'dup': True, 'id': d['id']}
        pid = 'p%d' % int(time.time() * 1000)
        L.insert(0, {'id': pid, 'text': text, 'ctx': str(ctx)[:600], 'title': str(title)[:200], 'book': book, 'page': page,
                     'src': src, 't': int(time.time() * 1000), 'status': 'pending'})
        _write(PHRF(), L)
    PHQ.put(pid)
    return {'dup': False, 'id': pid}


def phrase_del(pid):
    with LOCK:
        L = [p for p in phrases() if p.get('id') != pid]; _write(PHRF(), L)


def phrase_retry(pid):
    if _phr_update(pid, status='pending', error=''): PHQ.put(pid)


def _phrase_worker():
    while True:
        pid = PHQ.get()
        try: phrase_classify(pid)
        except Exception as e: _phr_update(pid, status='error', error=str(e)[:300])


def phrase_classify(pid):
    x = next((p for p in phrases() if p.get('id') == pid), None)
    if not x: return
    _phr_update(pid, status='running', error='')
    others = [p for p in phrases() if p.get('id') != pid and p.get('status') == 'done'][:150]
    known = '\n'.join('%s | %s | %s' % (p['id'], p.get('key') or p.get('text', ''), p.get('pattern', '')) for p in others)
    prompt = ('An English learner reading a book selected this text and saved it, because it might be useful in their own English writing and speaking:\n"'
              + x['text'] + '"\n' + ('It appeared in this sentence: "' + x['ctx'][:600] + '"\n' if x.get('ctx') else '') +
              'Learners often select MORE than the useful part. Find the expressions worth learning in it: each one a SHORT reusable collocation, '
              'idiom, phrasal verb, grammar structure or linking phrase (usually 2-6 words, e.g. "take something for granted", "largely because of", '
              '"it never occurred to me that"), copied EXACTLY from the selection as a continuous substring. Leave out topic words, names, numbers and dates '
              'that are not part of the expression. Usually there is ONE; give a separate item only if the selection really contains more than one useful one (max 3).\n'
              + ('The learner has already saved these expressions (id | key | pattern):\n' + known + '\n'
                 'For each item, if it is the SAME expression in another form or tense, or the same structure with different words filled in, set "same_as" '
                 'to that id. A different meaning is NOT the same. Otherwise null.\n' if known else '') +
              'Reply with ONLY one JSON object:\n'
              '{"items": [{"key": "the expression, copied exactly from the selection",\n'
              '  "same_as": null,\n'
              '  "zh": "its meaning in natural Traditional Chinese (台灣用語)",\n'
              '  "pattern": "the reusable pattern, e.g. \'take + sth + for granted\' or \'It never occurred to sb that + clause\'",\n'
              '  "note": "1-2 sentences in Traditional Chinese: when and how to use it, register (formal/informal), common mistakes",\n'
              + PT_FIELDS +
              '  "alts": [{"en": "another COMMON way to say the same thing (a phrase a learner will really meet; most common first)", "zh": "short Traditional Chinese meaning", "note": "very short Traditional Chinese note on the difference (更口語、更正式、語氣較弱…), or empty"}] (4-6 items: include synonyms of the key verb/phrase AND other common structures that say the same thing),\n'
              '  "examples": [{"en": "a natural sentence using it, with the expression wrapped in **double asterisks**", "zh": "中文翻譯（中文裡對應的說法也用 **  ** 標出來）"}]}]}\n'
              'Give 2 examples per item. For an item with "same_as", you may leave zh, pattern, note and examples empty.')
    j = _ai_json(prompt, dict, 240)
    items = [it for it in (j.get('items') or ([j] if j.get('key') else [])) if isinstance(it, dict)][:3]
    if not items: raise RuntimeError('AI 沒有回傳結果，可以再試一次')
    ids = {p['id'] for p in others}
    with LOCK:
        L = phrases(); me = next((p for p in L if p.get('id') == pid), None)
        if not me: return
        extra = []
        for n, it in enumerate(items):
            key = str(it.get('key') or '').strip()
            if key and key.lower() not in me['text'].lower(): key = ''
            fields = {'key': key, 'zh': str(it.get('zh') or ''), 'pattern': str(it.get('pattern') or ''), 'note': str(it.get('note') or ''),
                      'examples': [e for e in (it.get('examples') or []) if isinstance(e, dict)][:4], 'status': 'done', 'error': '',
                      'alts': [{'en': str(a.get('en'))[:80], 'zh': str(a.get('zh') or '')[:60], 'note': str(a.get('note') or '')[:60]}
                               for a in (it.get('alts') or []) if isinstance(a, dict) and a.get('en')][:6]}
            fields.update(pt_fields(it))
            same = it.get('same_as')
            if same in ids:                         # 已經收藏過同一個說法：記在那一筆底下
                tgt = next(p for p in L if p.get('id') == same)
                tgt.setdefault('more', []).append({'text': me['text'], 'ctx': me.get('ctx', ''), 'title': me.get('title', ''), 't': me['t']})
                if n == 0: me['_merged'] = same
                continue
            if n == 0 or me.get('_merged'): me.update(fields); me.pop('_merged', None)
            else: extra.append(dict(me, id='%s-%d' % (pid, n), **fields))
        if me.get('_merged'): L = [p for p in L if p.get('id') != pid]
        else:
            i = L.index(me); L[i + 1:i + 1] = extra
        _write(PHRF(), L)


# ---------- 句子的種類：片語動詞、慣用語、搭配、句型、連接語（閱讀時底線顏色不同） ----------
PTYPES = ('phrasal', 'idiom', 'colloc', 'pattern', 'link')
PT_FIELDS = ('  "type": "one of: phrasal (phrasal verb, e.g. grow on, take over), idiom (fixed expression whose meaning is not literal, e.g. I kid you not, '
             'side by side), colloc (words that typically go together, e.g. a sense of, make an effort), pattern (grammar / sentence structure, '
             'e.g. It never occurred to sb that..., would make it impossible for sb to), link (linking / discourse phrase, e.g. at the same time, '
             'largely because of, on the other hand)",\n'
             '  "literal": "idiom only: the word-for-word literal meaning in Traditional Chinese (台灣用語); otherwise empty",\n'
             '  "register": ["0-3 short Traditional Chinese tags about register / tone, e.g. 口語, 正式, 書面, 幽默, 過時"],\n'
             '  "objects": "phrasal verbs that take an object only, else []: 3-4 items showing where the object goes, '
             'e.g. [{\\"en\\": \\"take the company over\\", \\"ok\\": true}, {\\"en\\": \\"take over it\\", \\"ok\\": false, \\"why\\": \\"代名詞要放中間\\"}]",\n')


def pt_fields(it):
    t = str(it.get('type') or '').strip().lower()
    if t not in PTYPES: return {}
    out = {'ptype': t}
    lit = str(it.get('literal') or '').strip()
    if t == 'idiom' and lit: out['literal'] = lit[:120]
    reg = [str(r).strip()[:12] for r in (it.get('register') or []) if str(r).strip() and str(r).strip() not in ('中性', '一般', 'neutral')][:3] if isinstance(it.get('register'), list) else []
    if reg: out['register'] = reg
    ob = it.get('objects')
    if t == 'phrasal' and isinstance(ob, list):
        ob = [{'en': str(o.get('en') or '')[:80], 'ok': bool(o.get('ok')), 'why': str(o.get('why') or '')[:60]}
              for o in ob if isinstance(o, dict) and o.get('en')][:5]
        if ob: out['objects'] = ob
    return out


def phrase_types_batch(n=25):
    """舊的句子收藏補上種類（背景一批一批做，Haiku）。回傳這次處理了幾句；沒有要做的回傳 0"""
    todo = [p for p in phrases() if p.get('status') == 'done' and not p.get('ptype') and (p.get('ptTry') or 0) < 2][:n]
    if not todo: return 0
    lst = '\n'.join('%d | %s | %s | %s' % (i, p.get('key') or p.get('text', ''), p.get('pattern', ''), p.get('zh', '')) for i, p in enumerate(todo))
    j = _ai_json('An English learner saved these expressions (number | expression | pattern | Chinese meaning):\n' + lst + '\n'
                 'For EACH number give:\n' + PT_FIELDS +
                 'Reply with ONLY one JSON object: {"items": [{"i": 0, "type": "...", "literal": "", "register": [], "objects": []}]}', dict, 240)
    got = {}
    for it in (j.get('items') or []):
        if not isinstance(it, dict): continue
        try: got[int(it.get('i'))] = pt_fields(it)
        except Exception: pass
    with LOCK:
        L = phrases(); by = {p.get('id'): p for p in L}
        for i, p in enumerate(todo):
            x = by.get(p['id'])
            if not x: continue
            if got.get(i): x.update(got[i])
            else: x['ptTry'] = (x.get('ptTry') or 0) + 1
        _write(PHRF(), L)
    return len(todo)


# ---------- 從雅思練習室匯入 ----------
def ielts_lib():
    home = os.path.expanduser('~')
    cands = [os.path.join(home, 'Downloads', '雅思聽寫練習室', '題庫'), os.path.join(home, 'Downloads', 'ielts-practice-room', '題庫'),
             os.path.join(home, '雅思練習室', '題庫'), os.path.join(home, 'Documents', '雅思練習室', '題庫')]
    cands += glob.glob(os.path.join(home, 'Library', 'CloudStorage', '*', '*', '雅思練習室備份'))
    for c in cands:
        if os.path.exists(os.path.join(c, '_練習紀錄.json')) or os.path.exists(os.path.join(c, '_句子收藏.json')): return c
    return None


def ielts_info():
    L = ielts_lib()
    if not L: return {'found': False}
    v = (_read(os.path.join(L, '_練習紀錄.json'), {}) or {}).get('vocab') or []
    p = _read(os.path.join(L, '_句子收藏.json'), []) or []
    return {'found': True, 'path': L, 'vocab': len(v), 'phrases': len(p)}


def ielts_import():
    L = ielts_lib()
    if not L: raise ValueError('找不到可以匯入的收藏')
    src_v = (_read(os.path.join(L, '_練習紀錄.json'), {}) or {}).get('vocab') or []
    src_p = _read(os.path.join(L, '_句子收藏.json'), []) or []
    src_c = _read(os.path.join(L, '_字典快取.json'), {}) or {}
    nv = np_ = 0
    with LOCK:
        V = vocab(); have = {v['k'] for v in V}
        for v in src_v:
            k = v.get('k') or wkey(v.get('w', ''))
            if not k or k in have: continue
            have.add(k); nv += 1
            V.append({'w': v.get('w') or k, 'k': k, 'ctx': v.get('ctx', ''), 'title': v.get('title', ''), 'book': '', 'page': None,
                      't': v.get('t') or 0, 'src': 'ielts', 'forgot': v.get('forgot', 0), 'forgotT': v.get('forgotT'), 'note': v.get('note', '')})
        V.sort(key=lambda v: v.get('t') or 0, reverse=True); _save_vocab(V)
        P = phrases(); seen = {(p.get('text') or '').lower() for p in P}
        for p in src_p:
            t = (p.get('text') or '').strip()
            if not t or t.lower() in seen: continue
            seen.add(t.lower()); np_ += 1
            q = {k: p[k] for k in ('id', 'text', 'ctx', 'title', 't', 'status', 'error', 'key', 'task', 'zh', 'pattern', 'note', 'examples', 'more', 'ptype', 'literal', 'register', 'objects') if k in p}
            q['src'] = 'ielts'; q['book'] = ''
            if q.get('status') in ('pending', 'running'): q['status'] = 'error'; q['error'] = '匯入時還沒分析完，可以按重新分析'
            P.append(q)
        P.sort(key=lambda p: p.get('t') or 0, reverse=True); _write(PHRF(), P)
        cache = _read(CACHEF(), {}); nc = 0
        for k, c in src_c.items():
            if k not in cache and isinstance(c, dict) and c.get('t'): cache[k] = c; nc += 1
        _write(CACHEF(), cache)
    dst = os.path.expanduser('~/.readiverse/字典.json')            # 本機字典也複製一份（離線也能查）
    if not os.path.exists(dst):
        for c in DICT_CANDS[2:]:
            if os.path.exists(c):
                try: os.makedirs(os.path.dirname(dst), exist_ok=True); shutil.copy2(c, dst)
                except OSError: pass
                break
    return {'vocab': nv, 'phrases': np_, 'meanings': nc}

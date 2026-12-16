#!/usr/bin/env python3
"""Readiverse 伺服器：只用 Python 內建套件。

書庫可以放在這台電腦，或放進 Google 雲端硬碟 / OneDrive 的同步資料夾（換電腦打開就是同一份）。
書庫位置記在 ~/.readiverse.json。

書庫/
  _index.json            所有書的清單（書名、作者、分類、標籤、進度、AI 整理進度…）、分類、使用者名字
  <書的 id>/book.pdf     原始 PDF
  <書的 id>/cover.jpg    封面（第一頁縮圖）
  <書的 id>/pages_raw.json  pdf.js 直接抽出來的段落（AI 整理前）
  <書的 id>/pages.json   每一頁的英文段落 [[段落, 段落…], …]（AI 整理過的會換掉）
  <書的 id>/state.json   螢光筆、筆記、中文翻譯
"""
import json, os, re, shutil, subprocess, sys, threading, time, uuid, webbrowser, queue, glob, urllib.request, hashlib
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs, unquote
import rv_dict

ROOT = os.path.dirname(os.path.abspath(__file__))


WIN = sys.platform.startswith('win')
if WIN:                                   # Windows：背景跑的程式（claude、Docling）不要跳出黑色命令視窗
    class _NoWindowPopen(subprocess.Popen):
        def __init__(self, *a, **k):
            k.setdefault('creationflags', 0x08000000)      # CREATE_NO_WINDOW
            super().__init__(*a, **k)
    subprocess.Popen = _NoWindowPopen


def _fix_path():
    """雙擊 App 打開時，macOS 只給很短的 PATH（找不到 claude、node、uv）：補上使用者登入時的 PATH"""
    if sys.platform.startswith('win'): return
    extra = []
    try:
        sh = os.environ.get('SHELL') or '/bin/zsh'
        r = subprocess.run([sh, '-lic', 'printf "__P__%s__P__" "$PATH"'], capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=8, stdin=subprocess.DEVNULL)
        m = re.search(r'__P__(.*?)__P__', r.stdout or '')
        if m: extra += m.group(1).split(':')
    except Exception: pass
    home = os.path.expanduser('~')
    extra += [home + '/.local/bin', home + '/.npm-global/bin', home + '/.cargo/bin', '/opt/homebrew/bin', '/usr/local/bin']
    cur = os.environ.get('PATH', '').split(':')
    os.environ['PATH'] = ':'.join(dict.fromkeys([p for p in cur + extra if p]))


_fix_path()
STATIC = os.path.join(ROOT, 'static')
CONFIG = os.path.expanduser('~/.readiverse.json')
LOCAL_LIB = os.path.expanduser('~/Readiverse書庫')       # 放在使用者資料夾：App 版不能讀「桌面」「文件」「下載」裡的檔案（macOS 的保護）
OLD_LIB = os.path.join(ROOT, '書庫')                       # 以前的位置（程式資料夾裡）：還在的話第一次打開時搬過去
CLOUD_DIRNAME = 'Readiverse書庫'
PORT = int(os.environ.get('READIVERSE_PORT') or 8780)
LOCK = threading.RLock()
ID_RE = re.compile(r'^[a-z0-9]{8,32}$')
DEFAULT_CATS = ['小說', '報導', '研究', '傳記', '語言學習']


def read_json(p, default=None):
    try:
        with open(p, encoding='utf-8') as f: return json.load(f)
    except Exception: return default


def write_json(p, data):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + '.%d.tmp' % threading.get_ident()
    with open(tmp, 'w', encoding='utf-8') as f: json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, p)        # 先寫暫存檔再換掉：當機也不會寫壞


# ---------- 書庫位置（本機 / Google 雲端硬碟 / OneDrive）----------
LIB = os.environ.get('READIVERSE_LIB') or (read_json(CONFIG, {}) or {}).get('lib') or LOCAL_LIB
if not os.path.isdir(os.path.dirname(LIB)): LIB = LOCAL_LIB      # 雲端硬碟沒掛上：先用本機的


def index_path(): return os.path.join(LIB, '_index.json')


def storage_options():
    """這台電腦能放書庫的地方：本機、每個 Google 雲端硬碟帳號、OneDrive"""
    home = os.path.expanduser('~'); opts = [{'kind': 'local', 'label': '這台電腦', 'path': LOCAL_LIB}]
    seen = set()
    def add(kind, label, root):
        p = os.path.join(root, CLOUD_DIRNAME)
        if os.path.isdir(root) and p not in seen:
            seen.add(p); opts.append({'kind': kind, 'label': label, 'path': p})
    for d in sorted(glob.glob(os.path.join(home, 'Library', 'CloudStorage', 'GoogleDrive-*'))):       # Mac：Google Drive 電腦版
        acct = os.path.basename(d)[len('GoogleDrive-'):]
        for n in ('My Drive', '我的雲端硬碟', '我的云端硬盘'):
            add('gdrive', 'Google 雲端硬碟（%s）' % acct, os.path.join(d, n))
    for d in sorted(glob.glob(os.path.join(home, 'Library', 'CloudStorage', 'OneDrive*'))):            # Mac：OneDrive
        add('onedrive', 'OneDrive（%s）' % (os.path.basename(d)[9:] or '個人'), d)
    if sys.platform.startswith('win'):                                                                 # Windows
        for L in 'GHIJKLMNOPQRSTUVWXYZ':
            for n in ('My Drive', '我的雲端硬碟'): add('gdrive', 'Google 雲端硬碟（%s:）' % L, '%s:\\%s' % (L, n))
        for k in ('OneDrive', 'OneDriveConsumer', 'OneDriveCommercial'):
            if os.environ.get(k): add('onedrive', 'OneDrive', os.environ[k])
    for o in opts:
        o['current'] = os.path.abspath(o['path']) == os.path.abspath(LIB)
        o['hasLibrary'] = os.path.isfile(os.path.join(o['path'], '_index.json'))
    return opts


def move_library(target):
    """把書庫搬到 target。那邊已經有書庫（別台電腦放的）就合併：兩邊的書都留著。原本的資料夾不刪（當備份）"""
    global LIB
    with LOCK:
        if os.path.abspath(target) == os.path.abspath(LIB): return
        os.makedirs(target, exist_ok=True)
        src_ix = load_index(); tgt_ix = read_json(os.path.join(target, '_index.json'), None)
        if not isinstance(tgt_ix, dict): tgt_ix = {'books': [], 'categories': [], 'profile': {}}
        have = {b['id']: b for b in tgt_ix.get('books') or []}
        for b in src_ix['books']:
            sd, td = os.path.join(LIB, b['id']), os.path.join(target, b['id'])
            if b['id'] in have:                    # 兩邊都有：留比較新的那份
                if (b.get('opened') or b.get('added') or 0) <= (have[b['id']].get('opened') or have[b['id']].get('added') or 0): continue
                shutil.rmtree(td, ignore_errors=True)
            if os.path.isdir(sd): shutil.copytree(sd, td, dirs_exist_ok=True)
            have[b['id']] = b
        books = sorted(have.values(), key=lambda b: b.get('added') or 0, reverse=True)
        cats = list(dict.fromkeys((tgt_ix.get('categories') or []) + src_ix['categories']))
        prof = tgt_ix.get('profile') if (tgt_ix.get('profile') or {}).get('name') else src_ix.get('profile')
        LIB = target
        write_json(index_path(), {'books': books, 'categories': cats, 'profile': prof or {'name': ''}})
        cfg = read_json(CONFIG, {}) or {}; cfg['lib'] = target; write_json(CONFIG, cfg)


def load_index():
    j = read_json(index_path(), None)
    if not isinstance(j, dict): j = {}
    j.setdefault('books', []); j.setdefault('categories', list(DEFAULT_CATS))
    j.setdefault('profile', {'name': ''})
    j.pop('libPath', None)
    return j


def save_index(ix):
    ix = dict(ix); ix.pop('libPath', None); write_json(index_path(), ix)


def lib_view(ix):
    o = dict(ix); o['libPath'] = LIB
    o['storage'] = next((x for x in storage_options() if x['current']), {'kind': 'local', 'label': '這台電腦'})
    return o


def book_dir(bid):
    if not ID_RE.match(bid or ''): raise ValueError('bad id')
    return os.path.join(LIB, bid)



# ---------- 去重：同一個檔案（內容雜湊）或同名的書 ----------
def file_sha(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for ch in iter(lambda: f.read(1 << 20), b''): h.update(ch)
    return h.hexdigest()


def title_key(t):
    t = re.sub(r'\.pdf$', '', str(t or ''), flags=re.I).lower()
    t = re.sub(r'[\(\[（【].*?[\)\]）】]', ' ', t)               # (z-lib.org)、[epub]、（第二版）這類括號
    return re.sub(r'[^0-9a-z\u3400-\u9fff]+', '', t)


def find_dup(ix, sha, size, names):
    """回傳 (種類, 書)：'same' 完全一樣的檔案；'name' 書名或檔名一樣（可能是同一本的另一個版本）。"""
    for b in ix['books']:
        if b.get('importing') and not b.get('pages'): continue
        bs = b.get('sha')
        if not bs and b.get('size') == size:                     # 舊的書還沒算過：大小一樣才算（省時間）
            try: bs = b['sha'] = file_sha(os.path.join(book_dir(b['id']), 'book.pdf'))
            except Exception: bs = None
        if bs and bs == sha: return 'same', b
    keys = {k for k in (title_key(n) for n in names) if len(k) >= 4}
    for b in ix['books']:
        if b.get('importing') and not b.get('pages'): continue
        if keys & {title_key(b.get(k)) for k in ('title', 'autoTitle', 'file')}: return 'name', b
    return None, None


def sha_backfill():
    """舊的書補上內容雜湊（背景慢慢算），首頁才標得出重複的書。"""
    time.sleep(20)
    for b in list(load_index()['books']):
        if b.get('sha') or b.get('importing'): continue
        try: h = file_sha(os.path.join(book_dir(b['id']), 'book.pdf'))
        except Exception: continue
        with LOCK:
            ix = load_index(); x = find_book(ix, b['id'])
            if x and not x.get('sha'): x['sha'] = h; save_index(ix)
        time.sleep(0.2)

def find_book(ix, bid):
    for b in ix['books']:
        if b['id'] == bid: return b
    return None


def update_book(bid, **kw):
    with LOCK:
        ix = load_index(); b = find_book(ix, bid)
        if not b: return None
        b.update(kw); save_index(ix); return b


META_KEYS = ('title', 'author', 'category', 'tags', 'status', 'lastPage', 'lastPara', 'pages', 'favorite', 'hasText')


def clean_meta(d):
    out = {}
    for k in META_KEYS:
        if k not in d: continue
        v = d[k]
        if k in ('title', 'author', 'category', 'status'): v = str(v or '').strip()[:300]
        elif k == 'tags': v = [str(t).strip()[:40] for t in (v or []) if str(t).strip()][:20]
        elif k in ('lastPage', 'lastPara', 'pages'): v = max(0, int(v or 0))
        else: v = bool(v)
        out[k] = v
    return out


# ---------- AI：只用電腦上已登入的 Claude Code ----------
AI_BAD = {}       # 剛剛失敗的工具：10 分鐘內先跳過，省時間


AI_MODELS = [('claude-opus-5-5', 'Opus 5.5', '最強、最準，比較慢、比較花額度'), ('claude-sonnet-5-5', 'Sonnet 5.5', '準、比較快'), ('claude-haiku-5-5', 'Haiku 5.5', '最快、最省額度')]
AI_DEFAULT = {'best': 'claude-sonnet-5-5', 'fast': 'claude-haiku-5-5', 'top': 'claude-opus-5-5'}   # top：Sonnet 也解決不了的頁       # best：校對、整理頁面；fast：翻譯、書名、解釋


def ai_model(kind='fast'):
    m = ((read_json(CONFIG, {}) or {}).get('aiModels') or {}).get(kind)
    return m if m in [x[0] for x in AI_MODELS] else AI_DEFAULT[kind]


def claude_path():
    if WIN:
        home = os.path.expanduser('~'); appdata = os.environ.get('APPDATA') or os.path.join(home, 'AppData', 'Roaming')
        for c in (os.path.join(home, '.local', 'bin', 'claude.exe'), shutil.which('claude.exe'),
                  shutil.which('claude'), os.path.join(appdata, 'npm', 'claude.cmd')):
            if c and os.path.exists(c): return c
        return None
    c = shutil.which('claude') or os.path.expanduser('~/.local/bin/claude')
    return c if os.path.exists(c) else None


def claude_argv(c):
    """執行 claude 用的開頭。Windows 上 npm 裝的是 claude.cmd：改成 node cli.js，參數才不會被 cmd.exe 改掉"""
    if WIN and c and c.lower().endswith('.cmd'):
        js = os.path.join(os.path.dirname(c), 'node_modules', '@anthropic-ai', 'claude-code', 'cli.js')
        node = shutil.which('node') or os.path.join(os.path.dirname(c), 'node.exe')
        if os.path.exists(js) and node and os.path.exists(node): return [node, js]
    return [c]


def ai_cmds(prompt, model=None):
    """只用 Claude（電腦上登入的 Claude Code）。問題本身不放在命令列，由 run_claude 從標準輸入送"""
    claude = claude_path()
    if not claude: return []
    return [('Claude Code', [*claude_argv(claude), '-p', '--model', model or ai_model('fast')])]


_MODEL_BAD = re.compile(r'model.{0,40}(not found|not exist|invalid|unknown|not available|not supported)|(invalid|unknown) model', re.I)
def run_claude(prompt, model=None, timeout=300, extra=()):
    """叫 Claude Code 回答一個問題，回傳 subprocess 結果。
    - 問題從「標準輸入」送進去，不放在命令列：Windows 的命令列有長度上限、中文也可能被弄壞（翻譯一整頁會失敗）
    - 這台的 Claude Code 太舊、不認得完整的模型名稱（claude-haiku-5-5）：改用簡稱 haiku／sonnet／opus 再試一次"""
    c = claude_path()
    if not c: raise RuntimeError('找不到 Claude Code：請先安裝並登入（終端機輸入 claude）')
    m = model or ai_model('fast')
    def go(mm):
        return subprocess.run([*claude_argv(c), '-p', '--model', mm, *extra], input=prompt, capture_output=True, text=True,
                              encoding='utf-8', errors='replace', timeout=timeout, cwd=os.path.expanduser('~'))
    r = go(m)
    alias = re.search(r'claude-(opus|sonnet|haiku)-', m)
    if alias and r.returncode != 0 and _MODEL_BAD.search((r.stdout or '') + (r.stderr or '')): r = go(alias.group(1))
    return r


def ai_auth():
    """Claude 登入狀態（claude auth status）"""
    c = claude_path()
    if not c: return {'installed': False, 'loggedIn': False}
    try:
        r = subprocess.run([*claude_argv(c), 'auth', 'status', '--json'], capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=20, stdin=subprocess.DEVNULL)
        j = json.loads(r.stdout or '{}')
    except Exception: j = {}
    return {'installed': True, 'loggedIn': bool(j.get('loggedIn')), 'expires': j.get('loginExpiresAt') or '', 'method': j.get('authMethod') or ''}


LOGIN = {'state': '', 'url': '', 'error': '', 'out': '', 'fd': None, 'proc': None}


class _Term:
    """看不見的終端機（claude auth login 要在終端機裡跑）：Mac/Linux 用 pty，Windows 用 pywinpty"""
    def __init__(self, argv):
        if WIN:
            from winpty import PtyProcess
            self.w = PtyProcess.spawn(argv, dimensions=(40, 200)); self.fd = None
        else:
            import pty
            m, s_ = pty.openpty()
            self.p = subprocess.Popen(argv, stdin=s_, stdout=s_, stderr=s_, close_fds=True, start_new_session=True)
            os.close(s_); self.fd = m
    def read(self):
        if WIN:
            try: return self.w.read(4096).encode('utf-8', 'ignore')
            except EOFError: raise OSError('closed')
        import select
        r, _, _ = select.select([self.fd], [], [], 0.5)
        return os.read(self.fd, 4096) if r else b''
    def write(self, txt):
        if WIN: self.w.write(txt)
        else: os.write(self.fd, txt.encode())
    def alive(self):
        return self.w.isalive() if WIN else self.p.poll() is None
    def kill(self):
        try:
            if WIN: self.w.terminate(force=True)
            else: os.killpg(self.p.pid, 15)
        except Exception: pass
        try:
            if self.fd is not None: os.close(self.fd)
        except OSError: pass


def login_start():
    """在背景跑 claude auth login（看不見的終端機）：它會自己打開瀏覽器的授權頁；網址也抓下來，App 裡可以再按一次打開"""
    c = claude_path()
    if not c: return {'state': 'error', 'error': '這台電腦沒有 Claude Code'}
    login_stop()
    try: t = _Term(claude_argv(c) + ['auth', 'login'])
    except Exception as e: return {'state': 'error', 'error': '沒辦法開始登入：%s' % e, 'url': ''}
    LOGIN.update(state='waiting', url='', error='', out='', term=t)
    def pump():
        buf = b''
        while LOGIN.get('term') is t:
            try: buf += t.read()
            except OSError: break
            txt = re.sub(r'\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-9;?]*[A-Za-z]|\x1b8;;[^\x1b]*\x1b', '', buf.decode('utf-8', 'ignore'))
            LOGIN['out'] = txt[-2000:]
            u = re.findall(r'https://[^\s\x1b\x07\]]+', buf.decode('utf-8', 'ignore'))
            if u and not LOGIN['url']: LOGIN['url'] = u[0]
            if 'Login successful' in txt or 'successfully' in txt.lower(): LOGIN['state'] = 'done'; break
            if not t.alive():
                if LOGIN['state'] == 'waiting': LOGIN.update(state='error', error=(txt.strip().splitlines() or ['登入失敗'])[-1][:200])
                break
            if WIN: time.sleep(0.2)
    threading.Thread(target=pump, daemon=True).start()
    return login_state()


def login_code(code):
    """授權頁給了一串代碼：貼回登入程式"""
    t = LOGIN.get('term')
    if not t or LOGIN['state'] != 'waiting': return login_state()
    try: t.write(str(code).strip() + '\r')
    except Exception as e: LOGIN.update(state='error', error=str(e))
    return login_state()


def login_stop():
    t = LOGIN.get('term')
    if t: t.kill()
    LOGIN.update(term=None)


def login_state():
    return {k: LOGIN[k] for k in ('state', 'url', 'error')}


def ai_test():
    """設定頁的「測試」：叫 Claude 回一個字，看登入、連線、模型能不能用"""
    c = claude_path()
    if not c: return {'ok': False, 'error': '這台電腦沒有 Claude Code', 'hint': '先安裝 Claude Code：https://claude.com/claude-code'}
    out = {}
    for kind in ('fast', 'best'):
        m = ai_model(kind); t = time.time()
        try:
            r = run_claude('Reply with exactly: OK', m, 90)
            msg = ((r.stdout or '') + (r.stderr or '')).strip()
            ok = r.returncode == 0 and 'OK' in (r.stdout or '')
        except subprocess.TimeoutExpired:
            ok, msg = False, '超過 90 秒沒有回應'
        out[kind] = {'ok': ok, 'model': m, 'secs': round(time.time() - t, 1), 'error': '' if ok else msg[-300:]}
    err = ' '.join(v['error'] for v in out.values())
    hint = '在終端機輸入 claude，再輸入 /login 重新登入' if re.search(r'auth|login|OAuth|expired|401', err, re.I) else ''
    return {'ok': all(v['ok'] for v in out.values()), 'path': c, 'tests': out, 'hint': hint}


def ai_json(prompt, want=list, timeout=300, kind='fast'):
    """問 AI，回傳 JSON（list 或 dict）。全部工具都失敗就丟 RuntimeError"""
    cmds = ai_cmds(prompt, ai_model(kind))
    if not cmds: raise RuntimeError('找不到 Claude Code：請先安裝並登入（終端機輸入 claude）')
    errs = []
    for name, cmd in cmds:
        try:
            r = run_claude(prompt, ai_model(kind), timeout)
        except subprocess.TimeoutExpired:
            errs.append('%s 超過 %d 秒沒回應' % (name, timeout)); continue
        out = (r.stdout or '').strip()
        m = re.search(r'\[[\s\S]*\]' if want is list else r'\{[\s\S]*\}', out)
        try: val = json.loads(m.group(0)) if (r.returncode == 0 and m) else None
        except ValueError: val = None
        if isinstance(val, want):
            AI_BAD.pop(name, None); return val
        AI_BAD[name] = time.time()
        msg = (r.stderr or out or '沒有回應').strip().splitlines()
        errs.append('%s：%s' % (name, (msg[-1] if msg else '')[:200]))
    hint = '（Claude 登入過期的話，在終端機輸入 claude 重新登入）' if any('auth' in e.lower() for e in errs) else ''
    raise RuntimeError('AI 失敗：' + '；'.join(errs) + hint)




def all_notes():
    """首頁「我的筆記」：每一本書的筆記（螢光筆筆記、問 AI 的問答、段落筆記、頁筆記）集中在一起"""
    out = []
    for b in load_index()['books']:
        d = os.path.join(LIB, b['id']); st = read_json(os.path.join(d, 'state.json'), {}) or {}
        notes, paraN, pageN = st.get('notes') or {}, st.get('paraNotes') or {}, st.get('pageNotes') or {}
        if not (notes or paraN or pageN): continue
        pages = None
        def para_text(p, i):
            nonlocal pages
            if pages is None: pages = read_json(os.path.join(d, 'pages.json'), []) or []
            try: t = pages[p][i]; return t if isinstance(t, str) else ''
            except (IndexError, TypeError): return ''
        color = {}
        for k, L in (st.get('marks') or {}).items():
            for r in L or []:
                if len(r) > 3 and r[3]: color[r[3]] = r[2]
        base = {'bid': b['id'], 'title': b.get('title') or '', 'author': b.get('author') or ''}
        for nid, n in notes.items():
            if not str((n or {}).get('text') or '').strip(): continue
            out.append(dict(base, kind='note', id=nid, page=n.get('page') or 0, i=n.get('i') or 0, text=n['text'], quote=n.get('quote') or '',
                            t=n.get('t') or 0, c=color.get(nid, 0), qa=str(n['text']).lstrip().startswith('Q：')))
        for k, v in paraN.items():
            if not str(v or '').strip() or ':' not in k: continue
            p, i = (int(x) for x in k.split(':')[:2])
            out.append(dict(base, kind='para', id=k, page=p, i=i, text=v, quote=para_text(p, i)[:300], t=0, c=0, qa=str(v).lstrip().startswith('Q：')))
        for p, v in pageN.items():
            if not str(v or '').strip(): continue
            out.append(dict(base, kind='page', id='p' + str(p), page=int(p), i=0, text=v, quote='', t=0, c=0, qa=False))
    return out


def ai_text(prompt, timeout=240, kind='best'):
    """問 AI，回傳一般文字（問 AI 的回答）"""
    cmds = ai_cmds(prompt, ai_model(kind))
    if not cmds: raise RuntimeError('找不到 Claude Code：請先到設定登入 Claude')
    name, cmd = cmds[0]
    try:
        r = run_claude(prompt, ai_model(kind), timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError('AI 超過 %d 秒沒回應，請再試一次' % timeout)
    out = (r.stdout or '').strip()
    if r.returncode != 0 or not out:
        msg = ((r.stderr or out or '沒有回應').strip().splitlines() or [''])[-1][:200]
        raise RuntimeError(('Claude 登入過期，請到設定重新登入：' if re.search(r'auth|login|expired', msg, re.I) else 'AI 失敗：') + msg)
    return out


def ask_ai(j):
    """選取一段文字問 AI：帶這本書的書名、選到的字、那一段和前後各一段，還有前面的問答（可以一直追問）"""
    sel = str(j.get('sel') or '').strip()[:1500]; q = str(j.get('q') or '').strip()[:1000]
    if not q: raise ValueError('問題是空的')
    ctx = str(j.get('ctx') or '').strip()[:8000]; title = str(j.get('title') or '').strip()[:200]
    hist = [h for h in (j.get('history') or []) if isinstance(h, dict) and h.get('q') and h.get('a')][-8:]
    conv = ''.join('\n\nStudent asked: %s\nYou answered: %s' % (str(h['q'])[:1000], str(h['a'])[:3000]) for h in hist)
    prompt = ('You are a friendly English reading tutor helping a Taiwanese student who is reading an English book%s.\n'
              'Answer in Traditional Chinese (台灣用語). Quote English words or phrases when you explain them. '
              'Be clear and concise (usually under 200 字), use short paragraphs or a short list, no headings. '
              'You may use **bold** for key words. If the question is about grammar, vocabulary, meaning or nuance, explain with the context below.\n\n'
              'CONTEXT (the paragraph and its neighbours):\n%s\n\nSELECTED TEXT:\n%s%s\n\nStudent asks now: %s'
              % ((' titled "%s"' % title) if title else '', ctx or '(none)', sel or '(none)', conv, q))
    return {'a': ai_text(prompt, kind='best')}


# 只有簡體字才有的字：出現就代表 AI 翻成簡體了
SIMP_RE = re.compile('[这们没说时会对过还发现问题实进动长开关门车东头给让认识师术学书报听个样经为脑话边]')


def translate(paras, before='', after=''):
    """每段翻成中文。用編號對應（不會因為 AI 少回一段就整頁錯位）；缺段就補問那幾段。
    before／after：上一頁最後一段、下一頁第一段——跨頁被切斷的段落，翻出來才接得起來"""
    # 人名、地名：保留英文（整本書一致，也對得上英文原文）。大寫開頭、又不是一般英文單字的，就是名字
    D = (rv_dict.local_dict() or {}).get('d') or {}
    names = []
    for para in paras:
        for n in re.findall(r"\b[A-Z][a-z]+(?:\s+[A-Z][a-z]+)*", para):
            if all(w.lower() in D for w in n.split()) or n in names: continue
            names.append(n)
    keep = ('These names must stay EXACTLY in English letters, never transliterated into Chinese characters: %s. ' % ', '.join(names[:40])) if names else ''
    def ask(idx):
        numbered = '\n\n'.join('[%d] %s' % (i + 1, paras[i]) for i in idx)
        ctx = ''
        if before and 0 in idx: ctx += 'Context only (end of the previous page, do NOT translate): "%s"\n' % before[-400:]
        if after and len(paras) - 1 in idx: ctx += 'Context only (start of the next page, do NOT translate): "%s"\n' % after[:400]
        prompt = ('Translate each numbered English paragraph from a book into natural, fluent Traditional Chinese as used in Taiwan '
                  '(繁體中文、台灣用語 — traditional characters only, NEVER simplified characters), '
                  'faithful to the meaning and tone. Keep ALL personal names and place names in English letters (e.g. Morrie, not 莫瑞). ' + keep + 'A paragraph may begin or end in the middle of a sentence '
                  '(the sentence continues on the previous/next page): translate just that fragment so it joins naturally, do not complete it. '
                  'Translate headings as headings.\n' + ctx +
                  'Reply with ONLY a JSON object mapping each number to its translation, e.g. {"1": "...", "2": "..."}. '
                  'Include every number below.\n\n' + numbered)
        j = ai_json(prompt, dict)
        out = {}
        for k, v in j.items():
            m = re.match(r'\s*\[?(\d+)', str(k))
            if m and isinstance(v, str) and v.strip(): out[int(m.group(1)) - 1] = re.sub(r'^\s*\[\d+\]\s*', '', v).strip()
        return out
    got = {}
    for i0 in range(0, len(paras), 14):                                  # 段落很多的頁：分批
        got.update(ask(list(range(i0, min(len(paras), i0 + 14)))))
    miss = [i for i in range(len(paras)) if paras[i].strip() and (i not in got or SIMP_RE.search(got[i]))]
    if miss: got.update(ask(miss))                                        # 漏掉的、翻成簡體字的段落再問一次
    miss = [i for i in range(len(paras)) if i not in got and paras[i].strip()]
    if miss and len(miss) * 3 > len(paras): raise RuntimeError('AI 翻譯不完整（%d 段沒翻到），再試一次' % len(miss))
    return [got.get(i, '') for i in range(len(paras))]


def zh_align(items):
    """每一項：英文段落 en、裡面畫螢光筆的部分 q、這段的中文翻譯 zh → 回傳中文裡對應 q 的那一小段（一定是 zh 裡原封不動的字；找不到就是空字串）。
    一頁的螢光筆一次問完（Haiku，便宜）；Haiku 圈太多的（中文比英文長很多）再請 Sonnet 看一次"""
    def ask(idx, kind):
        L = ['[%d]\nEnglish paragraph: %s\nHIGHLIGHTED: %s\nChinese translation: %s'
             % (k + 1, str(items[k].get('en') or '')[:2500], str(items[k].get('q') or '')[:800], str(items[k].get('zh') or '')[:2500]) for k in idx]
        prompt = ('A reader highlighted part of an English paragraph. For each numbered item, find the SHORTEST part of the Chinese translation '
                  'that translates exactly the HIGHLIGHTED English words — nothing from the words around it. '
                  'Example: paragraph "Two approaches are structured telephone follow-up and telemonitoring." with HIGHLIGHTED "structured telephone follow-up" '
                  'and translation "兩種方式是結構化電話追蹤和遠端監測。" → "結構化電話追蹤". '
                  'If the highlight is a whole sentence, return the whole Chinese sentence. '
                  'Copy it CHARACTER FOR CHARACTER from the Chinese translation (an exact contiguous substring). '
                  'If nothing in the Chinese corresponds, use "". Reply with ONLY JSON: {"1": "...", "2": "..."}\n\n' + '\n\n'.join(L))
        j = ai_json(prompt, dict, 180, kind=kind); out = {}
        for n, k in enumerate(idx):
            zh = str(items[k].get('zh') or ''); v = j.get(str(n + 1)) or j.get('[%d]' % (n + 1)) or ''
            v = str(v).strip().strip('「」"“”')
            if v and v not in zh:
                v2 = re.sub(r'^[，。、；：！？\s]+|[，。、；：！？\s]+$', '', v)
                v = v2 if v2 and v2 in zh else ''
            out[k] = v
        return out
    def too_long(k, v):           # 中文字數大約是英文字母數的 1/3：多出很多就是圈到旁邊的字了
        q = str(items[k].get('q') or ''); return len(v) > max(8, len(q) * 0.75)
    got = ask(list(range(len(items))), 'fast')
    redo = [k for k, v in got.items() if v and too_long(k, v) or not v]
    if redo:
        try:
            for k, v in ask(redo, 'best').items():
                if v and (not got.get(k) or len(v) < len(got[k])): got[k] = v
        except RuntimeError: pass
    return [got.get(k, '') for k in range(len(items))]


# ---------- 文法模式：每一段標出 S／V／O、子句、詞性、代名詞指誰，附中文解釋（一頁分析一次，存在 grammar.json）----------
GRAMMAR_V = 4          # 4 多了 mod（修飾誰）；3 的舊分析照用（只是少了「修飾誰」題），不重花 AI
GR_LOCKS = {}
GR_KINDS = {'S', 'V', 'BEV', 'AUX', 'PP', 'ING', 'O', 'C', 'ADV', 'ADJ', 'PREP', 'POBJ', 'CONJ', 'TURN', 'CAUSE', 'PRON', 'RELP', 'CL', 'PH', 'TONE'}
GRAMMAR_PROMPT = '''You are an English grammar teacher for a Taiwanese student. Analyse EVERY sentence of each numbered paragraph completely, including everything inside clauses and phrases (nested clauses too).

Return marks for each paragraph. Each mark:
  "q": the exact text, copied character for character from the paragraph (keep punctuation and curly quotes as they are)
  "k": one of
     S    subject (the whole subject noun phrase, e.g. "These tendencies", "All of these links")
     V    main/lexical verb
     BEV  be verb (is/are/was/were/be/been/being)
     AUX  helping verb (may, can, will, would, should, must, do/does/did, have/has/had when helping)
     PP   past participle used as a verb (passive or reduced clause, e.g. "described", "known")
     ING  -ing participle used as a verb
     O    object (the whole noun phrase)
     C    complement (after be or linking verbs)
     ADV  adverb          ADJ  adjective (predicative or important ones only)
     PREP preposition     POBJ object of a preposition (the noun phrase after it)
     CONJ conjunction (and, but, or, because, while, that introducing a noun clause, how/what/whether introducing a noun clause)
     TURN a signal of contrast/concession (however, but, while = although, even so, yet, though, despite, nevertheless)
     CAUSE a signal of cause/result (because, so, therefore, as a result, thus, due to)
     PRON a pronoun that refers back to something (it, they, them, this, these, those, its, their)
     RELP a relative pronoun/adverb (who, whom, whose, which, that, where, when) introducing an adjective clause
     CL   a clause; "c": "adv" for adverbial clauses, "rel" for adjective/relative clauses, "noun" for noun clauses
     TONE a word whose STRENGTH or ATTITUDE matters for reading: strongly charged words (devastating, crucial, alarming, dramatically, profound, overwhelming) or hedging/softening words (may, might, somewhat, suggest, arguably, relatively). Only words that really carry tone — usually 0–3 per paragraph. The same word may also have its grammar mark.
     PH   a phrase worth bracketing (participle phrase, reduced relative clause, appositive, infinitive phrase); "c": "ph"
  "t": CL and PH only: a short Chinese name, e.g. 讓步子句, 原因子句, 時間子句, 條件子句, 形容詞子句, 名詞子句（受詞）, 分詞構句, p.p. 修飾 traits, 同位語, 不定詞片語
  "t" for TONE: exactly one of 強烈, 保留, 負面, 正面 (強烈 = much stronger than a neutral word; 保留 = the writer is hedging)
  for TONE, "b" = how strong it is compared with a neutral word (e.g. "devastating＝毀滅性的，比 bad、harmful 強很多"), "w" = what the writer signals with it (e.g. "作者用很重的字，預告接下來要講的後果很嚴重")
  "mod": CL with c "rel", and PH that modifies a noun (participle phrase after a noun, appositive, infinitive after a noun): the exact words of the noun phrase it modifies; otherwise omit
  "to": PRON and RELP only: the exact earlier words it refers to (copied exactly; may be in an earlier paragraph)
  "a": 通常 — the general rule of this grammar point, Traditional Chinese (台灣用語), under 40 字. e.g. "may + 原形動詞", "be known as + 名稱：被稱為…"
  "b": 這裡 — how it is used in THIS sentence, under 45 字. If words were OMITTED (reduced relative clause, elliptical clause, omitted relative pronoun, omitted subject + be), ALWAYS restore them here, e.g. "＝which are known as the Big Five（which are 省略了）", "＝When they were asked（they were 省略了）", "＝the book that I read（that 省略了）"
  "w": 為什麼 — why the writer uses it this way (agreement, tense, why passive, why this word order, its role in the argument), under 50 字; "" if nothing worth saying

Rules:
- List marks in reading order by where they START; when a clause/phrase and a word start at the same place, list the clause/phrase first.
- Do not give S/O/C to a whole clause: mark the clause with CL ("t" says its role, e.g. 名詞子句（受詞）) and mark S/V/O inside it.
- A word may have two marks when needed (e.g. "it" as O and as PRON; "that" as RELP and as S of its clause).
- Split verb groups: "may understand" = AUX "may" + V "understand"; "have been shown" = AUX "have" + AUX "been" + PP "shown".
- Skip articles and ordinary nouns that are not S/O/C/POBJ.
- S, O, C and POBJ cover only the core noun phrase (with its articles and adjectives): stop BEFORE a following relative clause, participle phrase or prepositional phrase, which get their own marks. e.g. POBJ "five broad traits", not "five broad traits supported by decades of research".
- For simple marks (PREP, POBJ, ADJ, ADV, S, O) keep "a"/"b" very short and "w" "".
- Chinese must be Traditional characters, Taiwan usage. Never Simplified.

Reply with ONLY JSON: {"1": [marks...], "2": [marks...]}

'''


def GQF(): return os.path.join(LIB, '_文法測驗.json')


def gquiz_log(items, book='', page=None):
    """文法測驗每一題的對錯（統計弱點用）：[{c: 類別, ok, mine: 你標的, ans: 答案}]，最多留 5000 筆"""
    t = int(time.time() * 1000)
    rows = [{'t': t, 'book': str(book)[:20], 'page': page, 'c': str(x.get('c') or '')[:20], 'ok': bool(x.get('ok')),
             'mine': str(x.get('mine') or '')[:30], 'ans': str(x.get('ans') or '')[:30], 'q': str(x.get('q') or '')[:80]}
            for x in items if isinstance(x, dict) and x.get('c')][:200]
    with LOCK:
        j = read_json(GQF(), {}) or {}; L = (j.get('log') or []) + rows; j['log'] = L[-5000:]; write_json(GQF(), j)
    return {'n': len(rows)}


def PARAF(): return os.path.join(LIB, '_換句話說.json')
PARA_LOCKS = {}


def paraphrase(text, focus='', kind=''):
    """換句話說：focus（片語、句型、文法結構、語氣強的字）常用的其他說法，再把整句改寫 1-2 種。
    AI 只問一次（Haiku），存在書庫的 _換句話說.json"""
    text = re.sub(r'\s+', ' ', str(text or '')).strip()[:700]; focus = re.sub(r'\s+', ' ', str(focus or '')).strip()[:200]
    if len(re.findall(r'[A-Za-z]{2,}', text + ' ' + focus)) < 2: raise ValueError('句子太短')
    key = hashlib.sha1((text + '\n' + focus).encode()).hexdigest()[:16]
    lk = PARA_LOCKS.setdefault(key, threading.Lock())
    with lk:
        C = read_json(PARAF(), {}) or {}
        if key in C and 'full' in C[key]: return C[key]
        j = ai_json('An English learner is reading this sentence: "%s".\n%s'
                    'Give COMMON paraphrases a learner will really meet and can reuse in writing (no rare or overly literary wording):\n'
                    '"alts": 4-6 other common ways to express %s with the same meaning in this context (synonyms AND different structures), most common first; each {"en", "zh" (short Traditional Chinese, 台灣用語), "note" (very short Traditional Chinese: 比較正式／口語／語氣更強… or "")}\n'
                    '"sent": 1-2 natural rewrites of the WHOLE sentence using a different structure (e.g. clause → phrase, passive → active), each {"en", "zh" (what changed, very short Traditional Chinese)}\n'
                    '"full": if the focus part is a reduced / elliptical structure (participle phrase = reduced relative or adverbial clause, appositive, infinitive phrase, omitted that / which / who + be, omitted subject, etc.), '
                    'the COMPLETE original sentence (the whole sentence, nothing cut, no "…") with every omitted word restored and the verb form changed back '
                    '(e.g. "a series exploring X" → "a series **which explores** X"); wrap the restored or changed words in **double asterisks**. Otherwise "" — if NOTHING is omitted or changed (a full clause like "who have made it clear that…", a normal subject + verb), "full" MUST be "" ; never just repeat the sentence\n'
                    '"fullzh": if "full" is given, one short Traditional Chinese line saying what was omitted / changed (例：省略了 which，explores 改成 exploring), else ""\n'
                    'Reply with ONLY JSON: {"alts": [...], "sent": [...], "full": "", "fullzh": ""}'
                    % (text, ('Focus on: "%s"%s.\n' % (focus, (' (%s)' % kind) if kind else '')) if focus else '',
                       'the focus part' if focus else 'the key phrase of the sentence'), dict, 120)
        cl = lambda L, ks: [{k: str(x.get(k) or '')[:160] for k in ks} for x in (L or []) if isinstance(x, dict) and x.get('en')]
        out = {'alts': cl(j.get('alts'), ('en', 'zh', 'note'))[:6], 'sent': cl(j.get('sent'), ('en', 'zh'))[:2],
               'full': str(j.get('full') or '').strip()[:1200], 'fullzh': str(j.get('fullzh') or '').strip()[:160]}
        with LOCK:
            C = read_json(PARAF(), {}) or {}; C[key] = out
            if len(C) > 4000: C = dict(list(C.items())[-3000:])
            write_json(PARAF(), C)
        return out


def TRIF(): return os.path.join(LIB, '_三讀.json')


def _tri_cached(key, make):
    """三讀的 AI 結果存在書庫的 _三讀.json：同樣的內容不再問第二次"""
    lk = PARA_LOCKS.setdefault('tri' + key, threading.Lock())
    with lk:
        C = read_json(TRIF(), {}) or {}
        if key in C: return C[key]
        out = make()
        with LOCK:
            C = read_json(TRIF(), {}) or {}; C[key] = out
            if len(C) > 6000: C = dict(list(C.items())[-4500:])
            write_json(TRIF(), C)
        return out


def tri_guess(items):
    """三讀第一遍：每個不確定的字（或片語）在這句裡的意思，和你猜的中文對不對（一頁問一次 Haiku）"""
    L = []
    for x in (items or [])[:40]:
        if not isinstance(x, dict): continue
        w = re.sub(r'\s+', ' ', str(x.get('w') or '')).strip()[:80]
        if not re.search(r'[A-Za-z]', w): continue
        L.append({'w': w, 'sent': re.sub(r'\s+', ' ', str(x.get('sent') or '')).strip()[:400], 'g': re.sub(r'\s+', ' ', str(x.get('g') or '')).strip()[:60]})
    if not L: raise ValueError('沒有要對答案的字')
    key = 'g' + hashlib.sha1(json.dumps(L, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:16]
    def make():
        j = ai_json('An English learner marked words they were unsure about while reading, and guessed their meaning in Chinese.\n'
                    'For EACH item give the meaning of the word AS USED IN THAT SENTENCE and judge the guess.\n'
                    'Items (JSON): %s\n'
                    'For each item reply {"zh": the meaning in this sentence (short Traditional Chinese, 台灣用語, at most 12 characters, may give 2 meanings separated by 、), '
                    '"ok": true if the guess "g" has essentially the same meaning in this context (synonyms and looser wording are fine), false if it is wrong or misleading, null if "g" is empty, '
                    '"note": if ok is false, one very short Traditional Chinese line on why (例：這裡不是「大膽」，是「投機」), else ""}.\n'
                    'Reply with ONLY a JSON list in the same order, same length.' % json.dumps(L, ensure_ascii=False), list, 120)
        R = []
        for k, x in enumerate(L):
            y = j[k] if k < len(j) and isinstance(j[k], dict) else {}
            ok = y.get('ok'); ok = None if not x['g'] else bool(ok)
            R.append({'w': x['w'], 'zh': str(y.get('zh') or '')[:40], 'ok': ok, 'note': str(y.get('note') or '')[:120] if ok is False else ''})
        return {'items': R}
    return _tri_cached(key, make)


def tri_compare(items):
    """三讀第二遍：你自己寫的中文理解，跟原文比對（一樣／大致／誤會），指出誤會的地方和造成誤會的片語。一次比對好幾格。
    回傳 {"items": [...]}，順序一樣；AI 漏掉的那一格是 null（畫面上可以再送一次）"""
    cl = lambda x, n: re.sub(r'\s+', ' ', str(x or '')).strip()[:n]
    L = []
    for n, x in enumerate((items or [])[:10]):
        if not isinstance(x, dict) or not cl(x.get('en'), 9) or not cl(x.get('mine'), 9): raise ValueError('先寫下你的理解')
        y = {'n': n, 'text': cl(x['en'], 2500), 'mine': cl(x['mine'], 1200)}
        if cl(x.get('before'), 9): y['before'] = cl(x['before'], 300)
        if cl(x.get('zh'), 9): y['reference'] = cl(x['zh'], 2000)
        L.append(y)
    if not L: raise ValueError('先寫下你的理解')
    # 寫「看不懂」「?」這類：直接算看不懂（AI 不能說成大致），但一樣要分析為什麼難、列出單字片語
    NOPE = re.compile(r'^(我|真的|完全|根本|還是|都|有點|有些|整句|整段|這|那|一|兩|幾|個|裡|句|段|格|全部|實在|就是)*'
                      r'(看不太?懂|看沒有?懂|沒看懂|沒有看懂|讀不太?懂|不太?懂|不太?知道|不太?清楚|不太?會|不太?確定|不明白|沒有?頭緒|無法理解|idk|dontknow|noidea)'
                      r'(這|那|一|兩|幾|句|段|格|個|裡|在|說|講|寫|什麼|甚麼|意思|是|的|了|耶|啦|啊|欸|呢|全部|整句|整段|怎麼|翻譯|翻)*$', re.I)
    bare = lambda t: re.sub(r"[\s，,。.!！?？~～…、;；:：'’]+", '', t)
    for y in L: y['dunno'] = not bare(y['mine']) or bool(NOPE.match(bare(y['mine'])))
    key = 'c2' + hashlib.sha1(json.dumps(L, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:16]
    TYPES = ('word', 'phrase', 'structure', 'reference', 'logic')
    def make():
        j = ai_json('An English learner (Taiwanese, about IELTS band 6) read an article WITHOUT a translation and wrote, in Chinese, what they think each passage says.\n'
                    'Items (JSON; "text" = the passage, "mine" = their understanding, "before" = the text just before it, only for context, "reference" = a reference translation if given, '
                    '"dunno" = true when they wrote that they did not understand it at all): %s\n'
                    'They were asked to write only the GIST (大意), not a translation. For EACH item decide whether they UNDERSTOOD "text". '
                    'Leaving out details, examples, names or numbers is NOT a mistake, and neither is a term that already implies the detail (e.g. 同卵 already means "from one egg"). '
                    'Never blame them for leaving out things that are only in "before". '
                    'If "dunno" is true, or what they wrote is only a word or two / clearly a guess that does not express the passage, the level MUST be "none" - never "close".\n'
                    'Reply with ONLY a JSON list, one object per item in the same order: {"n": the item number, '
                    '"zh": a natural Traditional Chinese translation of "text" only (台灣用語), or "" if the item has a "reference", '
                    '"level": "same" (the gist is right and nothing is misread) | "close" (the gist is right but something they wrote is off, or the main point of one of the sentences is missing) | '
                    '"wrong" (they misread the main point or say the opposite) | "none" (they did not understand it / wrote nothing meaningful), '
                    '"why": if not "same", 1-2 short Traditional Chinese sentences: what they misread or missed and what it really means (quote their words in 「」); if "same", "", '
                    '"issues": if not "same", the REASONS this passage was misread or not understood, most important first (at most 3, only what really blocks the meaning), each {"type": "word" (a word they probably do not know) | '
                    '"phrase" (an idiom, collocation or fixed expression) | "structure" (sentence structure: fronted phrase, inversion, reduced clause, long subject, what goes with what) | '
                    '"reference" (what it/they/this/their refers to) | "logic" (contrast, cause, concession, negation, comparison), "en": the exact words from "text", '
                    '"why": 1-2 short Traditional Chinese sentences: what it means here and why it makes the passage hard (for "dunno" items: what most likely blocked them)}; [] if "same", '
                    '"words": up to 3 single words FROM "text" worth learning for this passage (the ones a band-6 learner may not know), each {"en" (dictionary form), "zh" (short Traditional Chinese meaning in this context)}, '
                    '"phrases": up to 3 phrases / collocations FROM "text" worth learning (exact wording, base form if it is a verb phrase), each {"en", "zh"}} '
                    '- give "words" and "phrases" for every item that is not "same".'
                    % json.dumps(L, ensure_ascii=False), list, 240)
        by = {}
        for k, y in enumerate(j):
            if isinstance(y, dict): by.setdefault(y['n'] if isinstance(y.get('n'), int) else k, y)
        R = []
        for x in L:
            y = by.get(x['n'])
            if not y: R.append(None); continue
            lv = str(y.get('level') or '').strip().lower(); lv = lv if lv in ('same', 'close', 'wrong', 'none') else 'close'
            if x['dunno']: lv = 'none'
            V = lambda k, n: [{'en': str(z.get('en') or '')[:80], 'zh': str(z.get('zh') or '')[:40]} for z in (y.get(k) or []) if isinstance(z, dict) and z.get('en')][:n]
            I = [{'type': z.get('type') if z.get('type') in TYPES else 'word', 'en': str(z.get('en') or '')[:160], 'why': str(z.get('why') or '')[:300]}
                 for z in (y.get('issues') or []) if isinstance(z, dict) and (z.get('en') or z.get('why'))][:3]
            bad = lv != 'same'
            R.append({'zh': '' if x.get('reference') else str(y.get('zh') or '')[:2400], 'level': lv, 'why': str(y.get('why') or '')[:400] if bad and not x['dunno'] else '',
                      'issues': I if bad else [], 'words': V('words', 3) if bad else [], 'phrases': V('phrases', 3) if bad else []})
        if not any(R): raise RuntimeError('AI 沒有回答，再試一次')
        return {'items': R}
    return _tri_cached(key, make)


def QLF(): return os.path.join(LIB, '_測驗紀錄.json')


def quiz_log(kind, w, ok, cat=''):
    """單字、片語測驗每一題的對錯（儀表板用；最多留 8000 筆）"""
    row = {'t': int(time.time() * 1000), 'kind': kind, 'w': str(w or '')[:80], 'ok': bool(ok), 'c': cat}
    with LOCK:
        j = read_json(QLF(), {}) or {}; L = (j.get('log') or []) + [row]; j['log'] = L[-8000:]; write_json(QLF(), j)


def gquiz_pool(cats, n=40):
    """「專門練弱點」的題目：書庫裡已經做過文法分析的段落（不用再問 AI），含有弱點類別的優先"""
    import random
    want = set(cats or []); out = []
    for b in load_index()['books']:
        d = os.path.join(LIB, b['id']); G = read_json(os.path.join(d, 'grammar.json'), {}) or {}
        if not G: continue
        pages = read_json(os.path.join(d, 'pages.json'), []) or []
        for pno, g in G.items():
            try: P = pages[int(pno)]
            except Exception: continue
            for i, ms in (g.get('paras') or {}).items():
                try: t = P[int(i)]
                except Exception: continue
                if not isinstance(t, str) or not ms: continue
                kinds = {m.get('k') for m in ms}
                score = len(kinds & want) + random.random()
                out.append((score, {'book': b['id'], 'title': b.get('title', ''), 'page': int(pno), 'i': int(i), 'text': t, 'marks': ms}))
    out.sort(key=lambda x: -x[0])
    return [x[1] for x in out[:n]]


def grammar_paras(pars):
    """幾段一起問（Sonnet：文法要準）；回傳 {段落序號: [marks]}，q 在原文裡找不到的標記丟掉"""
    L = ['[%d]\n%s' % (n + 1, t[:3000]) for n, t in enumerate(pars)]
    j = ai_json(GRAMMAR_PROMPT + '\n\n'.join(L), dict, 420, kind='best')
    out = {}
    for n, t in enumerate(pars):
        ms = j.get(str(n + 1)) or j.get('[%d]' % (n + 1)) or []
        keep = []
        for x in ms if isinstance(ms, list) else []:
            if not isinstance(x, dict): continue
            q, k = str(x.get('q') or ''), str(x.get('k') or '').upper()
            if not q or q not in t or k not in GR_KINDS: continue
            m = {f: str(x.get(f))[:200] for f in ('q', 't', 'to', 'a', 'b', 'w', 'c', 'mod') if x.get(f)}
            m['k'] = k; keep.append(m)
        out[n] = keep
    return out


def grammar_page(bid, pno):
    """一頁的文法分析：存過、文字也沒變就直接用；不然請 AI 分析（長頁分幾批同時跑）"""
    d = book_dir(bid); pages = read_json(os.path.join(d, 'pages.json'), []) or []
    if not (0 <= pno < len(pages)): raise ValueError('沒有這一頁')
    P = pages[pno] if isinstance(pages[pno], list) else []
    idx = [i for i, t in enumerate(P) if isinstance(t, str) and len(re.findall(r'[A-Za-z]{2,}', t)) >= 3]
    h = hashlib.sha1(json.dumps([P[i] for i in idx], ensure_ascii=False).encode()).hexdigest()[:16]
    f = os.path.join(d, 'grammar.json')
    with LOCK: lk = GR_LOCKS.setdefault('%s:%d' % (bid, pno), threading.Lock())
    with lk:                                      # 雙頁、重畫同時要同一頁：只問一次
        g = (read_json(f, {}) or {}).get(str(pno))
        if g and g.get('h') == h and (g.get('v') or 0) >= 3: return g['paras']
        if not idx: return {}
        batches, cur, n = [], [], 0               # 一批大約 1500 字（每個標記都有解釋，回應很長）
        for i in idx:
            if cur and n + len(P[i]) > 1500: batches.append(cur); cur, n = [], 0
            cur.append(i); n += len(P[i])
        if cur: batches.append(cur)
        from concurrent.futures import ThreadPoolExecutor
        def run(b):
            r = grammar_paras([P[i] for i in b]); return {str(b[k]): v for k, v in r.items()}
        res = {}
        with ThreadPoolExecutor(max_workers=3) as ex:
            for r in ex.map(run, batches): res.update(r)
        with LOCK:
            G = read_json(f, {}) or {}; G[str(pno)] = {'h': h, 'v': GRAMMAR_V, 'paras': res, 't': int(time.time())}
            write_json(f, G)
        return res


# ---------- 文字清理（程式碼，不用 AI）：頁首頁尾、OCR 雜訊、跨頁斷字、圖表旁的碎字 ----------
def is_text(x): return isinstance(x, str)


def page_text(pg): return ''.join(x for x in pg if is_text(x))


_RAWN = {}
def _raw_norm(d):
    """這本書 PDF 原本抽出來的文字（正規化、整本接起來）；拿來確認「重複的一段」原書是不是本來就重複"""
    f = os.path.join(d, 'pages_raw.json')
    try: mt = os.path.getmtime(f)
    except OSError: return None
    if _RAWN.get(d, (None,))[0] != mt:
        R = read_json(f, []) or []
        _RAWN[d] = (mt, re.sub(r'\s+', ' ', ' '.join(' '.join(x for x in pg if isinstance(x, str)) for pg in R if isinstance(pg, list))))
    return _RAWN[d][1]


_DUP_RE = re.compile(r'(.{25,600}?)\1', re.S)
_DUPW_RE = re.compile(r'\b([a-z]{4,})(\1[a-z]+)\b')
def drop_dups(pages, d):
    """拿掉解析、校對時不小心重複的一段（「…very blesse」＋「should … very blessed」、symbios|symbiosis）。
    原書本來就重複的（表格、喊兩次）不動；畫過螢光筆、寫過筆記的頁不動"""
    raw = _raw_norm(d)
    if not raw: return pages
    frozen = used_pages(read_json(os.path.join(d, 'state.json'), {}))
    for i, pg in enumerate(pages):
        if i in frozen or not isinstance(pg, list): continue
        for j, t in enumerate(pg):
            if not isinstance(t, str) or len(t) < 30: continue
            out, pos = [], 0
            for m in list(_DUP_RE.finditer(t)) + list(_DUPW_RE.finditer(t)):
                u = m.group(1)
                if m.re is _DUP_RE and len(u.split()) < 4: continue
                if m.start() < pos or re.sub(r'\s+', ' ', t[m.start():m.start() + 2 * len(u)]).strip() in raw: continue
                out.append((m.start(), len(u))); pos = m.start() + 2 * len(u)
            for s0, L in sorted(out, reverse=True): t = t[:s0] + t[s0 + L:]
            pg[j] = t
    return pages


def save_pages(d, pages):
    """存這本書的文字（每次存都順便拿掉不小心重複的段落）"""
    try: drop_dups(pages, d)
    except Exception as e: print('drop_dups', e)
    write_json(os.path.join(d, 'pages.json'), pages)


def used_pages(state):
    """畫過螢光筆、寫過段落筆記、翻譯過的頁：段落不能再動，不然標記的位置會跑掉"""
    state = state or {}
    tri = state.get('tri') if isinstance(state.get('tri'), dict) else {}
    u = {int(k) for k, v in (state.get('zh') or {}).items() if v}
    # 一般、文法模式（g…）、三讀（t…、tri）各自的標記都算
    for M in [state.get(k) for k in ('marks', 'gmarks', 'tmarks', 'paraNotes', 'tparaNotes')] + [tri.get(k) for k in ('u', 'c', 't')]:
        u |= {int(k.split(':')[0]) for k, v in (M or {}).items() if v}
    for N in (state.get(k) for k in ('notes', 'gnotes', 'tnotes')):
        u |= {int(n.get('page')) for n in (N or {}).values() if isinstance(n, dict) and n.get('page') is not None}
    return u


def split_glued_title(b, d):
    """舊的文章：很長的標題被黏在第一段前面。打開時分開；中文翻譯、畫線、筆記、三讀的標記一起搬到對的段落。搬不準的就整篇不動"""
    T = re.sub(r'\s+', ' ', str(b.get('title') or '')).strip(); n = len(T)
    if n <= 40: return
    with LOCK:
        pages = read_json(os.path.join(d, 'pages.json')) or []
        k = next((i for i, x in enumerate(pages[0]) if is_text(x)), None) if pages else None
        x = pages[0][k] if k is not None else ''; rest = x[n:]
        if not x.startswith(T) or len(rest) < 40 or not re.match(r'\s+[A-Z“‘"\']', rest): return
        cut = n + len(rest) - len(rest.lstrip()); sp = os.path.join(d, 'state.json')
        st = read_json(sp, {}) or {}; old = json.dumps(st, sort_keys=True); tri = st.get('tri') if isinstance(st.get('tri'), dict) else {}
        def move(M, spans):
            """「0:段」的資料：後面的段落往後移一段；黏住的那一段照位置分到標題或內文。分不了就丟 ValueError"""
            out = {}
            for q, v in (M or {}).items():
                P = q.split(':')
                if P[0] != '0' or not v: out[q] = v; continue
                i = int(P[1])
                if i < k: out[q] = v
                elif i > k: out[':'.join(['0', str(i + 1)] + P[2:])] = v
                elif not spans: raise ValueError('整段的筆記')
                else:
                    for m in v:
                        if m[1] <= n: out.setdefault(q, []).append(m)
                        elif m[0] >= cut: out.setdefault('0:%d' % (i + 1), []).append([m[0] - cut, m[1] - cut] + list(m[2:]))
                        else: raise ValueError('跨過標題的標記')
            return out
        try:
            for f in ('marks', 'gmarks', 'tmarks'):
                if st.get(f): st[f] = move(st[f], True)
            for f in ('paraNotes', 'tparaNotes'):
                if st.get(f): st[f] = move(st[f], False)
            for f in ('u', 't'):
                if tri.get(f): tri[f] = move(tri[f], True)
            if tri.get('c'): tri['c'] = move(tri['c'], False)
            for f, mk in (('notes', 'marks'), ('gnotes', 'gmarks'), ('tnotes', 'tmarks')):      # 筆記記著自己在第幾段：照它的畫線搬
                at = {str(m[3]): int(q.split(':')[1]) for q, v in (st.get(mk) or {}).items() if q.startswith('0:') for m in v if len(m) > 3 and m[3]}
                for nid, N in (st.get(f) or {}).items():
                    if isinstance(N, dict) and N.get('page') == 0 and isinstance(N.get('i'), int) and N['i'] >= k:
                        if nid in at: N['i'] = at[nid]
                        elif N['i'] > k: N['i'] += 1
                        else: raise ValueError('找不到筆記的畫線')
        except (ValueError, TypeError, IndexError): return
        zh = st.get('zh') or {}; Z = zh.get('0')
        if Z:
            m = re.match(r'\s*(?:\[\d+\]\s*)?([^。！？]{4,90})[。！？]\s*(\S[\s\S]{8,})$', str(Z[k] or '')) if isinstance(Z, list) and len(Z) == len(pages[0]) else None
            if m: zh['0'] = Z[:k] + [m.group(1), m.group(2)] + Z[k + 1:]
            else: zh.pop('0')                                  # 分不開：這一頁下次再翻
        if isinstance(st.get('zhm'), dict): st['zhm'] = {q: v for q, v in st['zhm'].items() if not q.startswith('0:')}   # 中文上的畫線：下次打開會重新對
        if json.dumps(st, sort_keys=True) != old: write_json(sp, st)
        pages[0][k:k + 1] = [T, rest.strip()]; save_pages(d, pages)


def _hkey(s):
    """頁首的比對用：去掉前後的頁碼（「78 EMOTIONALLY CHARGED」），中間的數字保留（Questions 1-7 和 8-13 不一樣）"""
    s = re.sub(r'^\s*\d{1,4}\s+|\s+\d{1,4}\s*$', '', s.lower())
    return re.sub(r'[\W_]+', '', s)


def _headish(x):
    """像頁首頁尾的短句：短、不是句子（不以句點結尾）"""
    return len(x) <= 70 and not re.search(r'[.!?]["”’)]?$', x)


def _noise_tok(t):
    if re.fullmatch(r'[(\[]?[$€£¥]?\d[\d,.]*%?[)\]]?[.,:;]?', t): return False                   # $100,000、(2019)、45%：是數字，不是雜訊
    al = sum(c.isalnum() for c in t)
    return len(t) - al >= 2 and sum(c.isalpha() for c in t) <= 1


SUPS = str.maketrans('0123456789,', '⁰¹²³⁴⁵⁶⁷⁸⁹˒')
NOT_FN = re.compile(r'\b(?:no|nos|vol|vols|p|pp|fig|figs|ch|chap|chapter|part|table|sec|section|ed|op|art|para|v|vs|ver|step|unit|test|question|page|level|grade|room|act|scene)\.?\s?$', re.I)   # 這些字後面的數字不是註腳


def _is_word(w):
    """一般英文字（字典裡有、而且不是只有縮寫、專有名詞）"""
    v = (rv_dict.local_dict().get('d') or {}).get(w.lower())
    return bool(v) and not re.match(r'^\s*(abbr\.|\[|\()', str(v))


def fix_spaced_caps(x):
    """標題字母之間加寬了字距，抽出來變成「DO ING HARD TH INGS」「PART I I I」：合回「DOING HARD THINGS」「PART III」"""
    if len(x) > 90: return x
    L = [c for c in x if c.isalpha()]
    if not L or sum(c.isupper() for c in L) < 0.7 * len(L): return x
    x = re.sub(r'\b([IVX])((?: [IVX])+)\b', lambda m: m.group(1) + m.group(2).replace(' ', ''), x)    # 羅馬數字 I I I → III
    toks = x.split(' '); changed = True
    while changed:
        changed = False
        for k in range(len(toks) - 1):
            a, b = toks[k], toks[k + 1]
            if not (a.isalpha() and b.isalpha()): continue
            if (not _is_word(a) or not _is_word(b)) and _is_word(a + b):
                toks[k:k + 2] = [a + b]; changed = True; break
    return ' '.join(toks)


FUNC_END = re.compile(r'\b(the|of|and|a|an|to|in|on|for|with|about|at|by|from|or)$', re.I)


def tidy_page(pg):
    """一頁裡的小問題：
    - 電子書的導覽文字（Contents - Prev / Next）拿掉
    - 「PART」「One」拆成兩行 → 「PART One」
    - 注釋的編號「1.」和內容分開 → 「1. 內容」
    - 章名斷在「…About the」「Day」 → 接回一行"""
    out = []
    for x in pg:
        if is_text(x) and re.fullmatch(r'\s*(Contents|Table of Contents)?\s*[-–|]?\s*Prev(ious)?\s*[/|]\s*Next\s*', x, re.I): continue
        if out and is_text(x) and is_text(out[-1]):
            a, b = out[-1].strip(), x.strip()
            if re.fullmatch(r'(PART|Part|BOOK|Book|CHAPTER|Chapter|VOLUME|Volume)', a) and re.fullmatch(r'([IVXLC]+|\d{1,3}|[A-Z][a-z]{2,8}|[A-Z]{3,9})\.?', b):
                out[-1] = a + ' ' + b; continue
            if re.fullmatch(r'\d{1,3}\.', a) and len(b) > 3:
                out[-1] = a + ' ' + b; continue
            ws = a.split(); caps = sum(1 for w in ws if w[:1].isupper())
            if (len([y for y in out if is_text(y)]) <= 2 and len(ws) <= 9 and caps >= 0.6 * len(ws) and not re.search(r'[.!?:;,"”’)]$', a)
                    and FUNC_END.search(a) and len(b.split()) <= 3 and re.match(r'[A-Z]', b) and not re.search(r'[.!?,;]$', b)):     # 只用在頁面開頭的章名（索引頁不要）
                out[-1] = a + ' ' + b; continue
        out.append(x)
    return out


# 用瀏覽器「列印成 PDF」存下來的網頁（新聞、研究文章）：每頁上下都有瀏覽器加的頁首頁尾
#   2026/10/28 下午4:04 文章標題 - The New York Times   ／   https://www.nytimes.com/…   ／   3/6
# 先拿掉，不然「文章標題」每頁都出現，會被當成書的頁首，連第一頁真正的標題都一起刪掉
_TOD = r'(?:上午|下午|凌晨|清晨|早上|中午|晚上|傍晚|午夜)?'
_PRINT_HDR = [
    re.compile(r'^\s*\d{4}/\d{1,2}/\d{1,2}\s*' + _TOD + r'\s*\d{1,2}:\d{2}(?:\s*[AP]M)?\b.*$', re.I),        # 2026/10/28 下午4:04 標題
    re.compile(r'^\s*\d{1,2}/\d{1,2}/\d{2,4},?\s+\d{1,2}:\d{2}(?:\s*[AP]M)?\b.*$', re.I),                  # 10/28/26, 4:04 PM 標題
    re.compile(r'^\s*(?:上午|下午|凌晨|清晨|早上|中午|晚上|傍晚|午夜)\d{1,2}:\d{2}\s.*$'),                     # 凌晨2:06 標題（日期被切到上一行）
    re.compile(r'^\s*https?://\S+\s*$'),                                                                   # 只有網址的一行
    re.compile(r'^\s*[\w%.-]+/?[\w%./-]*\.(?:html?|php|aspx?)(?:\?\S*)?(?:\s+\d{1,3}\s*/\s*\d{1,3})?\s*$', re.I),   # 網址太長換行，剩下的後半截（visa-fee.html 1/3）
    re.compile(r'^.{3,220}?\s[-–|]\s(?:The New York Times|The Washington Post|The Guardian|BBC News|CNN|Reuters|The Atlantic|The Economist|Bloomberg|The Wall Street Journal|WSJ|NPR|Financial Times|Nature|Science|The New Yorker|Wired|TIME|Vox)\s*$'),   # 瀏覽器頁首的網頁標題「… - The New York Times」
    re.compile(r'^\s*\d{1,3}\s*/\s*\d{1,3}\s*$'),                                                            # 3/6 頁數
    re.compile(r'^\s*Listen\s*·\s*\d{1,2}:\d{2}\s*min\s*$', re.I),                                              # 新聞網站的「Listen · 6:35 min」語音按鈕
]
# 廣告、網站的按鈕和推廣（新聞、雜誌、期刊）：整段拿掉
_ADS = re.compile(r'^\s*(?:'
    r'(?:skip\s+)?advertisements?|ad|sponsored(?:\s+content)?|paid\s+post|promoted|supported\s+by|'
    r'share(?:\s+full\s+article)?|gift\s+this\s+article|give\s+this\s+article|save\s+(?:this\s+)?(?:story|article)|'
    r'read\s+\d+\s+comments?|\d+\s+comments?|see\s+more\s+on:.*|related\s+(?:content|articles?|coverage)|more\s+on\s+.{2,60}|'
    r'most\s+popular|trending|recommended(?:\s+for\s+you)?|continue\s+reading\s+the\s+main\s+story|'
    r'sign\s+up\s+for\s+.{2,80}?(?:newsletter|times|briefing|digest|daily|weekly)\b.*|'
    r'get\s+(?:our|the)\s+.{2,40}newsletter.*|subscribe(?:\s+(?:now|today|to\s+.{2,60}))?.*|'
    r'downloaded\s+from\s+\S+.*|this\s+article\s+is\s+protected\s+by\s+copyright.*|terms\s+(?:of|and)\s+(?:use|conditions)'
    r')\s*$', re.I)
# 黏在段落最後面的頁尾：「…圖表說明 下午4:04 標題 - The New York Times https://… 2/6」
_PRINT_TAIL = re.compile(r'\s*(?:\d{4}/\d{1,2}/\d{1,2}\s*)?(?:上午|下午|凌晨|清晨|早上|中午|晚上|傍晚|午夜)\d{1,2}:\d{2}\s.{0,200}?https?://\S+(?:\s+\d{1,3}/\d{1,3})?\s*$')
_PRINT_URLTAIL = re.compile(r'\s+https?://\S+\s+\d{1,3}/\d{1,3}\s*$')
_PRINT_NOTE = re.compile(r'\s*(?:A version of )?this article appear(?:s|ed) in print on\b.*$', re.I)       # 「This article appears in print on , Section A, Page 18 of the New York edition…」
def strip_print_artifacts(pages):
    """拿掉瀏覽器列印的頁首頁尾（只在真的像網頁列印的 PDF 才動：至少一半的頁有這種頁首或網址）"""
    def hit(x): return is_text(x) and any(r.match(x) for r in _PRINT_HDR)
    def url_lead(x): return is_text(x) and re.match(r'^\s*https?://\S+\s+\S', x)
    n = sum(1 for pg in pages if any(hit(x) or url_lead(x) or (is_text(x) and _PRINT_TAIL.search(x)) for x in pg))
    if not pages or n < max(1, len(pages) * 0.5): return pages
    out = []
    for pg in pages:
        q = []
        for x in pg:
            if hit(x): continue
            if is_text(x) and len(x) < 220 and _ADS.match(x):                                       # 廣告、推廣、網站按鈕
                q.append({'t': 'drop-ad'}); continue
            if is_text(x) and q and q[-1] == {'t': 'drop-ad'} and len(x) < 220 and (x[:1].islower() or re.search(r'\b(inbox|subscribe|sign up|newsletter|unsubscribe)\b', x, re.I)):
                continue                                                                              # 推廣文字換行的後半段（「nature, the cosmos … Get it sent to your inbox.」）
            if isinstance(x, dict) and q and q[-1] == {'t': 'drop-ad'}: continue                    # 「Advertisement」底下那張圖就是廣告
            if is_text(x):
                if url_lead(x): x = re.sub(r'^\s*https?://\S+\s+', '', x)                                 # 「網址 文章標題…」：只拿掉網址
                x = _PRINT_URLTAIL.sub('', _PRINT_TAIL.sub('', x)).strip()
                x = _PRINT_NOTE.sub('', x).strip()
                m = re.search(r'\s+(\d{1,3})\s*/\s*(\d{1,3})\s*$', x)                              # 段落最後黏著頁數「… 3/5」（分母＝總頁數才算）
                if m and int(m.group(2)) == len(pages) and 1 <= int(m.group(1)) <= len(pages): x = x[:m.start()].rstrip()
                if not x or hit(x): continue                                                    # 拿掉網址之後只剩「1/3」這種：也不要
                # 圖表來源黏到下一段：「Source: … • By The New York Times The New York Times analyzed…」→ 切成兩段
                m = re.match(r'((?:Sources?|Notes?)\s*:.*?•\s*By\s+(?:The\s+)?(?:[A-Z][\w.&’\']*\s+){0,4}?(?:Times|Post|Journal|News|Reuters|Bloomberg|Guardian|Economist|Press|Staff))\s+(?=[A-Z“"])', x)
                if m and len(x) - m.end() > 40: q.append(m.group(1)); x = x[m.end():]
            q.append(x)
        out.append([x for x in q if x != {'t': 'drop-ad'}])
    return out


_SRC_SPLIT = re.compile(r'((?:Sources?|Notes?|Credits?)\s*:.*?•\s*By\s+(?:The\s+)?(?:[A-Z][\w.&’\']*\s+){0,4}?(?:Times|Post|Journal|News|Reuters|Bloomberg|Guardian|Economist|Press|Staff))\s+(?=[A-Z“"])')


def is_icon(x):
    """網頁抽出來的小圖：播放按鈕、作者大頭貼、分享按鈕、logo（兩邊都不到 120 像素＝不到 60 點）"""
    return isinstance(x, dict) and x.get('t') != 'table' and 0 < (x.get('w') or 999) < 120 and 0 < (x.get('h') or 999) < 120


def long_title(x, first=False):
    """很長的標題（沒有句號，但不是沒寫完的句子，不能跟下一段接起來）：大部分的字都大寫開頭；first＝整篇的第一段，短短一句就算"""
    x = x.strip()
    if len(x) > 220 or re.search(r'(,|\b(with|of|the|an?|and|or|for|to|in|on|at|by|from|as|is|are|that))$', x, re.I) or re.match(r'\[?\d{1,3}[.\]]\s', x): return False   # 停在 with、of：標題還沒完；「7. Chaudhry…」：參考文獻
    W = [w for w in re.findall(r"[A-Za-z][\w’'-]*", x) if len(w) >= 4]
    return len(W) >= 3 and sum(w[0].isupper() for w in W) >= 0.75 * len(W) or (first and len(x) <= 160 and not re.search(r'[.!?]\s', x))


def clean_pages(pages, frozen=()):
    """回傳清理過的 pages；frozen 裡的頁不動"""
    pages = strip_print_artifacts([list(pg) for pg in pages]); n = len(pages); frozen = set(frozen)
    for p in range(n):                                                     # 小圖示（播放鍵、作者頭像）不是內容
        if p not in frozen: pages[p] = [x for x in pages[p] if not is_icon(x)]
    # 1) 段落內：軟連字號、段首的 OCR 雜訊（----=---~->）、多餘空白
    for p, pg in enumerate(pages):
        if p in frozen: continue
        out = []
        for x in pg:
            if is_text(x):
                x = re.sub(r'­\s*', '', x)
                x = re.sub(r'\b([A-Z]{1,4})- (\d)', r'\1-\2', x)                            # 「H- 1B」（換行切開的代號）→ H-1B
                toks = x.split()
                while toks and _noise_tok(toks[0]): toks.pop(0)
                x = ' '.join(toks)
                x = fix_spaced_caps(x)
                x = re.sub(r'^[•·*«»~&§¶|]+\s*(?=[a-z,.;:]|$)', '', x)        # 花紋被辨識成「•」「*」「«」（後面接小寫才是雜訊；「• System 1…」是真的條列）
                x = re.sub(r'^[·*«»~&§¶|]+\s*', '', x)
                x = re.sub(r'^[,.;:]+\s+', '', x)                            # 段落開頭多出來的標點
                x = re.sub(r'^(?:[-–]|[a-z])\s+(?=[A-Z"“‘])', '', x)         # 章節開頭的裝飾字被辨識成「-」或一個小寫字母
                x = re.sub(r'^[-–]\s+(?=[a-z])', '', x)                       # 「- twins, and they…」：換行的連字號跑到段落開頭
                x = re.sub(r'(\d)- (?=[A-Z])', r'\1. ', x)                       # 「summer of 1994- Looking」：句號被認成「-」
                x = re.sub(r'(?<![0-9]\.)(?<=[.!?"”’)])\s?(\d{1,3}(?:,\s?\d{1,3})*)(?=\s+[A-Z"“‘]|\s*$)', lambda m: m.group(0) if NOT_FN.search(m.string[:m.start()]) else m.group(1).replace(' ', '').translate(SUPS), x)   # 註腳編號：書上的上標 ¹⁹ 被讀成一般數字「baseline. 19」→ 改回上標「baseline.¹⁹」
                if not x or re.fullmatch(r'(page\s*)?[\divxlc]{1,5}', x, re.I): continue      # 只有頁碼
                if re.search(r'©', x) and re.search(r'\bDOI\b|Press\b', x) and len(x) < 400: continue   # 出版社的版權聲明（每章開頭都有）
                if re.fullmatch(r'[A-HJ-Za-z]{1,2}|[^\w\s]{1,3}', x): continue           # 裝飾字、單獨一兩個字母（「N」）
            out.append(x)
        pages[p] = out
    for p, pg in enumerate(pages):
        if p not in frozen: pages[p] = tidy_page(pg)
    # 2) 頁首頁尾：很多頁的開頭／結尾都出現的短句（書名、章名、「78 EMOTIONALLY CHARGED」）
    cnt = {}
    for p, pg in enumerate(pages):
        T = [x for x in pg if is_text(x)]
        for k in {_hkey(x) for x in T[:2] + T[-2:] if _headish(x)}:
            cnt.setdefault(k, []).append(p)
    # 頁首：在很多頁出現，而且是一頁接一頁（或隔一頁）重複；散落在書裡不同地方的（目錄、章名、注釋標題）不算
    heads = {k for k, ps in cnt.items() if len(ps) >= 3 and len(k) >= 6 and sum(1 for a, b in zip(ps, ps[1:]) if b - a <= 2) >= 2}
    if heads:
        seen = set()                                   # 第一次出現的留著（通常是真正的章名），之後重複的才是頁首
        for p, pg in enumerate(pages):
            T = [i for i, x in enumerate(pg) if is_text(x)]
            edge = set(T[:2] + T[-2:]); keep = []
            for i, x in enumerate(pg):
                k = _hkey(x) if is_text(x) and i in edge and _headish(x) else None
                if k in heads:
                    if k not in seen and not re.search(r'^\s*\d{1,4}\s+\S|\S\s+\d{1,4}\s*$', x): seen.add(k); keep.append(x); continue   # 帶頁碼的一定是頁首
                    if p not in frozen: continue
                keep.append(x)
            pages[p] = keep
    # 3) 圖表旁邊的碎字（座標軸標籤之類）：只有幾個字、沒有句點，又緊貼著圖或表
    for p, pg in enumerate(pages):
        if p in frozen or all(is_text(x) for x in pg): continue
        keep = []
        for i, x in enumerate(pg):
            near = (i > 0 and not is_text(pg[i - 1])) or (i + 1 < len(pg) and not is_text(pg[i + 1]))
            if is_text(x) and near and len(x.split()) <= 4 and not re.search(r'[.!?:;]', x): continue
            # 圖表上面那段沒寫完、下面那段開頭黏了圖上的標籤（「Passive Active to avoid…」）→ 拿掉那幾個標籤字
            if is_text(x) and i > 0 and not is_text(pg[i - 1]):
                prev = next((y for y in reversed(pg[:i - 1]) if is_text(y)), '')
                m = re.match(r'((?:[A-Z][\w’\'-]*\s+){1,4})([a-z].*)$', x, re.S)
                if prev and not re.search(r'[.!?:;"”’)]$', prev.strip()) and m: x = m.group(2)
            keep.append(x)
        pages[p] = keep
    # 3.4) 小節開頭的花紋被認成小寫字（「me Now, five minutes later」）：上一段已經用句號結束，這段卻是小寫字＋大寫開頭 → 拿掉那個字
    last_t = ''
    for p, pg in enumerate(pages):
        for k, x in enumerate(pg):
            if not is_text(x): continue
            if p not in frozen and re.match(r'^[a-z]{1,4}\s+[A-Z][a-z]', x) and (not last_t or re.search(r'[.!?"”’)]$', last_t.strip()) or _headish(last_t)):
                x = re.sub(r'^[a-z]{1,4}\s+', '', x); pg[k] = x
            last_t = x
    # 3.45) 被圖表切斷的句子：圖上面那段沒寫完、圖下面那段小寫開頭 → 接回圖上面那段（圖放在段落後面）
    for p, pg in enumerate(pages):
        if p in frozen or all(is_text(x) for x in pg): continue
        k = 1
        while k + 1 < len(pg):
            if not is_text(pg[k]) and is_text(pg[k - 1]) and is_text(pg[k + 1]) and not re.search(r'[.!?:;"”’)\]—–]$', pg[k - 1].strip()) and re.match(r'[a-z]', pg[k + 1]):
                pg[k - 1] = pg[k - 1].rstrip() + ' ' + pg.pop(k + 1)
            k += 1
    # 3.5) 被切成兩段的句子：上一段沒有句尾標點、下一段小寫開頭 → 接起來（掃描書常見：「That was / the end of…」）
    for p, pg in enumerate(pages):
        if p in frozen: continue
        out = []
        for x in pg:
            prev = out[-1].strip() if out and is_text(out[-1]) else ''
            cont = is_text(x) and prev and not re.search(r'[.!?:;"”’)\]—–]$', prev) and (re.match(r'[a-z]', x) or (len(prev) > 60 and re.search(r'[a-z,]$', prev) and not long_title(prev, p == 0 and len(out) == 1)))
            if cont:
                out[-1] = (out[-1][:-1] if re.search(r'[A-Za-z]-$', out[-1]) else out[-1] + ' ') + x
            else: out.append(x)
        pages[p] = out
    # 4) 跨頁的段落：這頁最後一段沒寫完、下一頁第一段是它的後半 → 整段接回這一頁（段落不要斷在兩頁）
    for p in range(n - 1):
        if p in frozen or (p + 1) in frozen: continue
        a = [i for i, x in enumerate(pages[p]) if is_text(x)]; b = [i for i, x in enumerate(pages[p + 1]) if is_text(x)]
        if not a or not b or a[-1] != len(pages[p]) - 1 or b[0] != 0: continue     # 中間隔著圖表：不接
        last, first = pages[p][a[-1]].strip(), pages[p + 1][b[0]].strip()
        if re.search(r'[.!?:;"”’)\]—–]$', last): continue
        if re.match(r'(?:Source|Sources|Note|Notes|Credit|Photo|Photograph|Illustration|Chart|Graphic|Image)s?\b\s*[:：]', last, re.I) or ' • ' in last: continue   # 圖表的來源、說明：不會接到下一頁
        if len(last.split()) < 8 and not re.match(r'[a-z(]', first): continue      # 上一頁最後是目錄、標題這種短行：不接
        if re.search(r'[A-Za-z]-$', last) and re.match(r'[a-z]', first):          # ex- / pected（twenty- / four 這種複合字留著連字號）
            x, y = re.search(r'([A-Za-z]+)-$', last).group(1), re.match(r'([A-Za-z]+)', first).group(1)
            keep = not _known(x + y) and _known(x) and _known(y)
            pages[p][a[-1]] = (last if keep else last[:-1]) + first
        elif re.match(r'[a-z(]', first) or (len(last) > 60 and re.search(r'[a-z,]$', last)):
            pages[p][a[-1]] = last + ' ' + first
        else: continue
        pages[p + 1].pop(b[0])
    # 文章開頭的大標題太長、被切成兩行兩段：「$100,000 Per Employee: How the H-1B Visa Fee Could」＋「Reshape Work Forces」→ 接回一段
    for p in range(min(2, n)):
        if p in frozen: continue
        T = [i for i, x in enumerate(pages[p]) if is_text(x)][:3]
        if len(T) >= 2 and T[1] == T[0] + 1:
            a_, b_ = pages[p][T[0]].strip(), pages[p][T[1]].strip()
            cap = lambda t: (lambda w: len(w) >= 2 and sum(1 for x in w if x[:1].isupper() or not x[:1].isalpha()) >= 0.7 * len(w))(t.split())
            if (not re.search(r'[.!?:;,"”’)]$', a_) and len(a_) <= 100 and len(b_) <= 60 and not re.search(r'[.!?]$', b_)
                    and cap(a_) and cap(b_) and b_[:1].isupper()):
                pages[p][T[0]] = a_ + ' ' + b_; pages[p].pop(T[1])
            break
    # 最後：圖表來源黏到後面的內文 →「Source: … • By The New York Times」｜「The New York Times analyzed…」切開
    for p, pg in enumerate(pages):
        if p in frozen: continue
        out = []
        for x in pg:
            m = is_text(x) and _SRC_SPLIT.match(x)
            if m and len(x) - m.end() > 40: out += [m.group(1), x[m.end():]]
            else: out.append(x)
        pages[p] = out
    return pages


# ---------- 辨識品質：每一頁有多少「字典裡查不到的字」或怪符號（norm.alcy、W3S、himsel£）----------
QUALITY_THR = 0.04          # 超過 4% 的字有問題：算有亂碼
AUTO_FIX_MAX = 20           # 每本書最多自動請 AI 修幾頁（省額度）；剩下的頁碼旁邊顯示 ⚠，自己按 ✦ 修


def _known(w):
    D = rv_dict.local_dict().get('d', {})
    if not D: return True                                     # 沒有本機字典：不判斷
    w = w.lower().strip("'’")
    if w in D: return True
    for suf, r in (('ies', 'y'), ('es', ''), ('s', ''), ('ied', 'y'), ('ed', ''), ('ed', 'e'), ('ing', ''), ('ing', 'e'), ("'s", ''), ('’s', ''), ('ly', ''), ("n't", ''), ('n’t', '')):
        if w.endswith(suf) and (w[:-len(suf)] + r) in D: return True
    return False


def garble(pg):
    toks = re.findall(r'\S+', ' '.join(x for x in pg if is_text(x))); bad = n = 0
    for t in toks:
        core = t.strip('.,;:!?"“”‘’()[]—–-*')
        if not core: continue
        n += 1
        if re.search(r'[£<>~|\\{}^]|\d[A-Za-z]|[A-Za-z]\d|[a-z][.;:][a-z]', core): bad += 1; continue
        if re.fullmatch(r"[A-Za-z'’-]+", core) and core[0].islower() and '-' not in core and not _known(core): bad += 1
    return (bad / n if n else 0.0), bad


def bad_pages(pages):
    out = []
    for i, pg in enumerate(pages):
        sc, nb = garble(pg)
        if sc > QUALITY_THR and nb >= 3: out.append((sc, i))
    return [i for sc, i in sorted(out, reverse=True)]


QQ = queue.Queue()


def quality_worker():
    while True:
        bid = QQ.get()
        wait_session()
        try: quality_job(bid)
        except Exception as e: update_book(bid, fix={'status': 'error', 'error': str(e)[:300]})


def quality_job(bid):
    d = os.path.join(LIB, bid)
    with LOCK:
        pages = read_json(os.path.join(d, 'pages.json')) or []
        frozen = used_pages(read_json(os.path.join(d, 'state.json'), {}))
    bad = [i for i in bad_pages(pages) if i not in frozen]
    todo = bad[:AUTO_FIX_MAX]
    update_book(bid, fix={'status': 'running', 'done': 0, 'total': len(todo)})
    for k, i in enumerate(todo):
        try: new = ai_clean_page(pages[i])
        except RuntimeError as e:
            update_book(bid, fix={'status': 'error', 'error': str(e)[:300], 'done': k, 'total': len(todo)}); break
        with LOCK:
            cur = read_json(os.path.join(d, 'pages.json')) or []
            if i < len(cur) and i not in used_pages(read_json(os.path.join(d, 'state.json'), {})):
                cur[i] = new; save_pages(d, cur); pages = cur
        update_book(bid, fix={'status': 'running', 'done': k + 1, 'total': len(todo), 'rev': int(time.time() * 1000)})
    else:
        update_book(bid, fix={'status': 'done', 'done': len(todo), 'total': len(todo)})
    with LOCK:
        pages = read_json(os.path.join(d, 'pages.json')) or []
        update_book(bid, ocrBad=bad_pages(pages))


# ---------- AI 校對：Claude 看原書每一頁的圖，逐字對照解析出來的文字，只回報差異；程式照著改（AI 不會整段重寫）----------
PROOFQ = queue.Queue()
READ_PROMPT = ("Read %s. It is one page of a printed book. Our text extraction got NOTHING from this page "
    "(it may be a scanned image or a PDF we could not parse).\n"
    "Transcribe the body text of this page exactly as printed, word for word, in reading order. Rules:\n"
    "- One string per paragraph. Join lines inside a paragraph with spaces; join words hyphenated at a line end.\n"
    "- Headings (chapter titles, section titles, 'Part 1', 'Chapter IV') are their own strings.\n"
    "- Leave out the running header, the page number, and text that is part of a picture, chart or table.\n"
    "- Keep the original punctuation (em dashes, curly quotes). Footnote reference numbers as superscript digits (like ¹⁹).\n"
    "- Never add, summarize or correct anything. If the page has no body text (blank, picture only), return an empty list.\n"
    "Reply with ONLY JSON: {\"paras\": [\"...\", \"...\"]}")


def page_ref(bid, pno, imgdir):
    """給 AI 看的那一頁：有頁面圖就給圖；畫不出圖（例如 Windows 上 Docling 環境壞掉）就直接給 PDF，請它只看那一頁。
    回傳 (說明文字, --add-dir 的資料夾) 或 None"""
    img = os.path.join(imgdir, 'p%d.jpg' % (pno + 1))
    if os.path.exists(img): return 'the image file %s' % img, imgdir, img
    pdf = os.path.join(LIB, bid, 'book.pdf'); b = find_book(load_index(), bid) or {}
    if os.path.exists(pdf) and 0 < (b.get('pages') or 999) <= 30:            # 短的文章、論文：整份 PDF 給 AI（讀單頁要另外裝 pdftoppm，整份不用）
        return ('page %d of the PDF file %s (read the whole file with the Read tool, without a pages parameter, then look ONLY at page %d)' % (pno + 1, pdf, pno + 1)), os.path.dirname(pdf), None
    return None


def read_page_ai(bid, pno, imgdir, kind='fast'):
    """解析不出文字的頁：讓 AI 直接看頁面圖，把內文一段一段讀出來（掃描書、壞掉的 PDF 都可以）"""
    d = os.path.join(LIB, bid)
    ref = page_ref(bid, pno, imgdir)
    if not ref: return {'ok': False, 'error': '沒有頁面圖' + ('：' + RENDER_ERR[bid] if RENDER_ERR.get(bid) else ''), 'noimg': True}
    c = claude_path()
    if not c: raise RuntimeError('找不到 Claude Code')
    r = run_claude(READ_PROMPT % ref[0], ai_model(kind), 300, ('--allowedTools', 'Read', '--add-dir', ref[1]))
    m = re.search(r'\{[\s\S]*\}', r.stdout or '')
    if r.returncode != 0 or not m:
        err = ((r.stderr or r.stdout or '').strip().splitlines() or ['沒有回應'])[-1][:200]
        if re.search(r'auth|login|expired', err, re.I): raise RuntimeError('Claude 沒有登入：' + err)
        if re.search(r'content filtering|blocked', err, re.I):              # AI 不肯照抄這一頁（有版權的內容會被擋）：記下來，不要每次都重試
            return {'ok': False, 'blocked': True, 'error': err, 't': int(time.time())}
        return {'ok': False, 'error': err}
    try: paras = [str(x).strip() for x in (json.loads(m.group(0)).get('paras') or []) if str(x).strip()]
    except (ValueError, AttributeError): return {'ok': False, 'error': 'AI 回傳的格式不對'}
    with LOCK:
        pages = read_json(os.path.join(d, 'pages.json')) or []
        frozen = used_pages(read_json(os.path.join(d, 'state.json'), {}))
        if pno < len(pages) and pno not in frozen and not any(is_text(x) for x in pages[pno]) and paras:
            pages[pno] = paras + [x for x in pages[pno] if not is_text(x)]      # 圖表留著，放在文字後面
            save_pages(d, pages)
    return {'ok': True, 'read': len(paras), 't': int(time.time())}


PROOF_PROMPT = ("Read %s. It is one page of a printed book.\n"
    "Below is the text we extracted. \"prev_tail\" is the end of the previous page's last paragraph (this page may start in the middle of it). "
    "IMPORTANT: when a paragraph runs from the previous page onto this one, we have ALREADY joined this page's first lines onto prev_tail — "
    "so text at the top of the image may appear at the END of prev_tail instead of in paragraph 0. That is correct: it is NOT missing, never add it again. "
    "\"paras\" are the text paragraphs on this page, keyed by paragraph index (figures and tables are handled separately; ignore their contents).\n"
    "Proofread word by word against the image, IN READING ORDER. Report ONLY real differences in the body text: missing words or sentences, misread words, "
    "words or sentences in the wrong place or order (for example a word that belongs at the end of prev_tail but was put at the start of paragraph 0 — "
    "fix it by inserting it in the right place and replacing the misplaced copy with an empty string), "
    "wrong punctuation (em dashes, quotes, apostrophes). Footnote reference numbers should be superscript digits (like ¹⁹) right after the word or punctuation.\n"
    "RESEARCH PAPERS: every citation number that the image prints as a SUPERSCRIPT but our text has as ordinary digits is an error — fix each one: "
    "use Unicode superscript digits ⁰¹²³⁴⁵⁶⁷⁸⁹, a superscript hyphen ⁻ for ranges and a plain comma between numbers, attached with no space "
    "(e.g. find \"as early as 1905 7 and\" → replace \"as early as 1905⁷ and\"; \"readmissions 2,3 and\" → \"readmissions²,³ and\"; "
    "\"effective. 4-6\" → \"effective.⁴⁻⁶\"). Include a few surrounding words in \"find\" so it is unique. Never change numbers that are printed "
    "normal size (years, statistics, doses, table values, ranges like 0.59-0.88), and leave bracketed citations like [12] as they are.\n"
    "Ignore the running header and page number, line-end hyphenation, indentation and paragraph spacing. The LAST paragraph may continue past the bottom of this page (we join paragraphs that run onto the next page): text after the last line shown is NOT an error, never delete it.\n"
    "If this page comes from a website, newspaper or journal, also find things that are NOT part of the article itself: advertisements and sponsored content "
    "(text or images), newsletter / subscribe / sign-up prompts, share / save / gift / comment buttons, 'related articles', 'most popular' or 'more on' lists, "
    "author headshots / byline avatars, audio or video play buttons, icons and logos, "
    "cookie notices and other website menus. List them in \"remove\" (paragraph indexes) and \"removeFigs\" (indexes into \"figs\", the images we extracted "
    "from this page, in order). Never list the article's own text, charts, photos or their captions.\n"
    "Reply with ONLY JSON:\n"
    "{\"fixes\":[{\"where\":\"prev_tail\" or a paragraph index,\"find\":\"exact short substring as given\",\"replace\":\"what the page says\"}],\n"
    " \"inserts\":[{\"where\":\"prev_tail\" or a paragraph index,\"after\":\"exact short substring as given\",\"insert\":\"missing text exactly as printed\"}],\n"
    " \"remove\":[paragraph index, ...], \"removeFigs\":[figure index, ...],\n"
    " \"ok\":true or false}\n\n%s")


# ---------- 沒有 Docling（Python 環境壞掉）的備案：請 App 畫面用內建的 PDF 元件（pdf.js）畫頁面圖、裁圖表 ----------
CLIENT_JOBS = {}            # 書 id → {'pages': {頁}, 'crops': {檔名: {'page': 頁, 'bbox': [...]}}}
CJ_LOCK = threading.Lock()


def _png_size(f):
    try:
        with open(f, 'rb') as fh: h = fh.read(24)
        import struct
        if h[:8] == b'\x89PNG\r\n\x1a\n': return struct.unpack('>II', h[16:24])
    except OSError: pass
    return None


def client_job(bid, pages=(), crops=None, timeout=180):
    """等 App 畫面幫忙畫好頁面圖／裁好圖。App 沒開（沒人來拿工作）就等到逾時，回傳 False"""
    d = os.path.join(LIB, bid); out = os.path.join(HOME_DIR, 'proof', bid); os.makedirs(out, exist_ok=True)
    os.makedirs(os.path.join(d, 'figs'), exist_ok=True)
    need = lambda: ([n for n in pages if not os.path.exists(os.path.join(out, 'p%d.jpg' % n))],
                    {k: v for k, v in (crops or {}).items() if not os.path.exists(os.path.join(d, 'figs', k))})
    with CJ_LOCK:
        j = CLIENT_JOBS.setdefault(bid, {'pages': set(), 'crops': {}})
        j['pages'] |= set(pages); j['crops'].update(crops or {})
    t0 = time.time()
    while time.time() - t0 < timeout:
        np_, nc = need()
        if not np_ and not nc: break
        time.sleep(1)
    with CJ_LOCK:
        j = CLIENT_JOBS.get(bid)
        if j:
            j['pages'] -= set(pages)
            for k in (crops or {}): j['crops'].pop(k, None)
            if not j['pages'] and not j['crops']: CLIENT_JOBS.pop(bid, None)
    np_, nc = need()
    return not np_ and not nc


def render_pages(bid, nums):
    """把 PDF 的頁畫成圖（給 AI 看），存在 ~/.readiverse/proof/<書>/"""
    out = os.path.join(HOME_DIR, 'proof', bid); os.makedirs(out, exist_ok=True)
    todo = [n for n in nums if not os.path.exists(os.path.join(out, 'p%d.jpg' % n))]
    if todo and os.path.exists(VPY):
        code = ('import sys,pypdfium2 as P;d=P.PdfDocument(sys.argv[1]);o=sys.argv[2]\n'
                'for n in map(int,sys.argv[3:]): d[n-1].render(scale=2).to_pil().convert("RGB").save("%s/p%d.jpg"%(o,n),quality=85)')
        for k in range(0, len(todo), 50):
            r = child_run([VPY, '-c', code, os.path.join(LIB, bid, 'book.pdf'), out] + [str(n) for n in todo[k:k + 50]],
                               capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=600)
            if r.returncode != 0: RENDER_ERR[bid] = ((r.stderr or r.stdout or '').strip().splitlines() or ['畫頁面圖失敗'])[-1][:200]; blog(bid, '畫頁面圖失敗：' + ' | '.join((r.stderr or r.stdout or '').strip().splitlines()[-6:]))
    elif todo: RENDER_ERR[bid] = '找不到 Docling 的 Python 環境（%s）' % VPY; blog(bid, RENDER_ERR[bid])
    miss = [n for n in nums if not os.path.exists(os.path.join(out, 'p%d.jpg' % n))]
    if miss:                                                              # Python 畫不出來：請 App 畫面用 pdf.js 畫
        blog(bid, '改用 App 內建的 PDF 元件畫 %d 頁頁面圖' % len(miss))
        if client_job(bid, pages=miss): RENDER_ERR.pop(bid, None); blog(bid, 'App 畫好頁面圖了')
        else: blog(bid, 'App 沒有畫好頁面圖（App 畫面要開著）')
    return out


def _adds_dup(old, new, raw):
    """這個修正會不會讓文字「重複一段」（AI 把已經在的文字又補一次）。原書本來就重複的不算"""
    def reps(t):
        out = set()
        for m in _DUP_RE.finditer(t):
            if len(m.group(1).split()) >= 4: out.add(re.sub(r'\s+', ' ', m.group(0)).strip())
        for m in _DUPW_RE.finditer(t): out.add(m.group(0))
        return out
    newr = reps(new) - reps(old)
    return any(not raw or x not in raw for x in newr)


def apply_proof(pages, pno, j, frozen, raw=None):
    """把 AI 的修正套進 pages（原地改）。AI 給的段落編號不一定準：
    先找它說的那段，找不到就在這頁（和上一頁最後一段）找唯一出現的地方。回傳 (applied, failed)"""
    applied, failed = [], []
    def spots():
        out = []
        if pno > 0 and (pno - 1) not in frozen:
            idx = max([i for i, x in enumerate(pages[pno - 1]) if is_text(x)] or [-1])
            if idx >= 0: out.append((pno - 1, idx))
        if pno not in frozen: out += [(pno, i) for i, x in enumerate(pages[pno]) if is_text(x)]
        return out
    def target(where, needle):
        S = spots(); first = None
        if where == 'prev_tail': first = S[0] if S and S[0][0] == pno - 1 else None
        else:
            try:
                k = int(where); T = [x for x in S if x[0] == pno]
                first = T[k] if 0 <= k < len(T) else None
            except (TypeError, ValueError): pass
        if first and pages[first[0]][first[1]].count(needle) == 1: return first
        hit = [x for x in S if needle in pages[x[0]][x[1]]]                 # 編號不對：整頁找
        return hit[0] if len(hit) == 1 and pages[hit[0][0]][hit[0][1]].count(needle) == 1 else None
    for f in j.get('fixes') or []:
        find, rep_ = str(f.get('find') or ''), str(f.get('replace') or '')
        if not find or len(rep_) > len(find) + 300: failed.append(f); continue
        t = target(f.get('where'), find)
        if not t:
            if rep_ and len(rep_) > 2 and any(rep_ in pages[x[0]][x[1]] for x in spots()): applied.append(dict(f, already=True))   # 已經改好了
            else: failed.append(f)
            continue
        W = lambda x: set(re.findall(r'[a-z]{2,}', x.lower()))
        if rep_ and rep_ in find: core = find.replace(rep_, ' ', 1).strip()
        elif not rep_: core = find.strip()
        else: core = '' if len(W(find) - W(rep_)) < 4 else find.strip()
        if len(core) >= 12 and len(W(core)) >= 2:                          # 會拿掉好幾個字：只准刪「別處也有一模一樣」的重複
            core = ' '.join(core.split()); nb = [x for x in spots() if x != t] + [(pno + 1, i) for i, x in enumerate(pages[pno + 1] if pno + 1 < len(pages) else []) if is_text(x)]
            if not any(core in pages[x[0]][x[1]] for x in nb): failed.append(f); continue
        nt = pages[t[0]][t[1]].replace(find, rep_)
        if _adds_dup(pages[t[0]][t[1]], nt, raw): failed.append(dict(f, why='would duplicate text')); continue   # 把已經在的字又補一次：不准
        pages[t[0]][t[1]] = nt; applied.append(f)
    for f in j.get('inserts') or []:
        after, ins = str(f.get('after') or ''), str(f.get('insert') or '').strip()
        if not after or not ins or len(ins) > 1500: failed.append(f); continue
        t = target(f.get('where'), after)
        if not t or ins in pages[t[0]][t[1]]:
            if t or any(ins in pages[x[0]][x[1]] for x in spots()): applied.append(dict(f, already=True))
            else: failed.append(f)
            continue
        txt = pages[t[0]][t[1]]; k = txt.index(after) + len(after)
        left, right = txt[:k].rstrip(' '), txt[k:].lstrip(' ')
        pre = '' if ins[:1] in '.,;:!?)]”’' else ' '                          # 插入的字前後補空格（標點不補）
        post = '' if not right or right[:1] in '.,;:!?)]”’' else ' '
        nt = left + pre + ins + post + right
        if _adds_dup(txt, nt, raw): failed.append(dict(f, why='would duplicate text')); continue
        pages[t[0]][t[1]] = nt
        applied.append(f)
    if applied:
        for q in {pno - 1, pno}:                                           # 被清空的段落拿掉
            if 0 <= q < len(pages): pages[q] = [x for x in pages[q] if not is_text(x) or x.strip()]
    return applied, failed


def proof_page(bid, pno, imgdir, kind='best'):
    """校對一頁（pno 從 0 開始）。回傳這頁的紀錄"""
    d = os.path.join(LIB, bid)
    with LOCK:
        pages = read_json(os.path.join(d, 'pages.json')) or []
    if pno >= len(pages): return None
    paras = [x for x in pages[pno] if is_text(x)]
    if not paras: return {'ok': True, 'skip': 'no text', 't': int(time.time())}     # 要有 t：不然每一輪都當成沒做過，一直重來
    prev = next((x for x in reversed(pages[pno - 1]) if is_text(x)), '') if pno > 0 else ''
    ref = page_ref(bid, pno, imgdir)
    if not ref: return {'ok': False, 'error': '沒有頁面圖' + ('：' + RENDER_ERR[bid] if RENDER_ERR.get(bid) else ''), 'noimg': True}
    figs = [x for x in pages[pno] if isinstance(x, dict)]
    payload = json.dumps({'prev_tail': prev[-200:], 'paras': {str(i): t for i, t in enumerate(paras)},
                          'figs': {str(k): (x.get('cap') or '(no caption)')[:120] for k, x in enumerate(figs)}}, ensure_ascii=False)
    c = claude_path()
    if not c: raise RuntimeError('找不到 Claude Code')
    r = run_claude(PROOF_PROMPT % (ref[0], payload), ai_model(kind), 300, ('--allowedTools', 'Read', '--add-dir', ref[1]))
    m = re.search(r'\{[\s\S]*\}', r.stdout or '')
    if r.returncode != 0 or not m:
        err = ((r.stderr or r.stdout or '').strip().splitlines() or ['沒有回應'])[-1][:200]
        if re.search(r'auth|login|expired', err, re.I): raise RuntimeError('Claude 沒有登入：' + err)
        if re.search(r'content filtering|blocked', err, re.I):              # AI 不肯照抄這一頁（有版權的內容會被擋）：記下來，不要每次都重試
            return {'ok': False, 'blocked': True, 'error': err, 't': int(time.time())}
        return {'ok': False, 'error': err}
    try: j = json.loads(m.group(0))
    except ValueError: return {'ok': False, 'error': 'AI 回傳的格式不對'}
    with LOCK:
        pages = read_json(os.path.join(d, 'pages.json')) or []
        frozen = used_pages(read_json(os.path.join(d, 'state.json'), {}))
        applied, failed = apply_proof(pages, pno, j, frozen, _raw_norm(d))
        removed = drop_ads(pages, pno, j, frozen)
        if applied or removed: save_pages(d, pages)
    return {'ok': bool(j.get('ok')) and not failed, 'applied': applied, 'failed': failed, 'removed': removed, 't': int(time.time())}


def drop_ads(pages, pno, j, frozen):
    """AI 看頁面圖判斷是廣告、網站按鈕、推廣的段落和圖片：拿掉。保守：長段落（像內文）不刪；畫過螢光筆、寫過筆記的頁不動"""
    if pno in frozen or pno >= len(pages): return []
    def idxs(key):
        out = set()
        for v in j.get(key) or []:
            try: out.add(int(v))
            except (TypeError, ValueError): pass
        return out
    rp, rf = idxs('remove'), idxs('removeFigs')
    if not rp and not rf: return []
    ti = fi = 0; keep, removed = [], []
    for x in pages[pno]:
        if is_text(x):
            if ti in rp and len(x) <= 400: removed.append(x[:80]); ti += 1; continue     # 超過 400 字的不太會是廣告：留著
            ti += 1
        elif isinstance(x, dict):
            if fi in rf: removed.append('[圖] ' + (x.get('cap') or x.get('src') or '')[:60]); fi += 1; continue
            fi += 1
        keep.append(x)
    pages[pno] = keep
    return removed


# ---------- 圖表救援：圖表、表格的數字被抽成一行一行的文字（「$0 4,979」「$25,000 48,829」）→ AI 看頁面圖，換回圖表截圖／真正的表格 ----------
_NUMTOK = re.compile(r'^[(\[]?[$€£¥]?[-+]?\d[\d,.]*[%kKmMbB]?[)\]]?[.,;:]?$')
def data_runs(pg):
    """這一頁裡「像圖表數字」的段落：連續 3 段以上、每段很短、大部分是數字。回傳 [(第一段, 最後一段)]（文字段落的序號）"""
    T = [x for x in pg if is_text(x)]
    def numish(t):
        w = t.split()
        if not w or len(t) > 90: return False
        if re.match(r'^\d{1,3}\.\s+[A-Za-z]', t): return False                              # 註解「10. Ibid.」：不是圖表
        k = sum(1 for x in w if _NUMTOK.match(x))
        return k >= 1 and k / len(w) >= 0.45
    runs, st = [], None
    for i, t in enumerate(T + ['.' * 200]):
        if i < len(T) and numish(t):
            if st is None: st = i
        else:
            if st is not None and i - st >= 3: runs.append((st, i - 1))
            st = None
    return runs


RESCUE_PROMPT = ("Read %s. It is one page of a document (a book, news article or research paper).\n"
    "Below are the text paragraphs we extracted from this page (keyed by index). Some of them are NOT prose: they are the data of a chart "
    "or table that got flattened into lines of numbers (axis labels, bar values, table cells), so they are unreadable and may be misaligned.\n"
    "Find every chart / graph / table on the page that this flattened data comes from. For each one reply with:\n"
    " kind: \"chart\" or \"table\"; paras: the paragraph indexes that are its flattened data, title, labels or legend (never body prose); "
    "title: its title if printed; bbox: [x0, y0, x1, y1] as fractions (0-1) of the page width/height covering the whole chart or table "
    "including its title, axes and source line; rows (tables only): the table exactly as printed, first row = header, every value copied exactly.\n"
    "%s"
    "Reply with ONLY JSON: {\"blocks\":[{\"kind\":\"chart\",\"paras\":[3,4,5],\"after\":2,\"title\":\"...\",\"bbox\":[0.1,0.2,0.9,0.6]}]}\n\n%s")
RESCUE_FULL = ("ALSO (our layout extractor failed on this document, so NO images were extracted): list every photo, illustration, map, chart, diagram "
    "or table that is part of the article itself — kind \"photo\" / \"chart\" / \"table\", its caption as title, bbox, and \"after\": the index of "
    "the paragraph it appears after on the page (-1 = before paragraph 0); paras may be empty. Do NOT list advertisements, logos, author headshots, "
    "play buttons, icons or website menus.\n")


def _crop(img, bbox, out, bid=None, pno=None):
    """從頁面圖裁出圖表（bbox 是 0-1 的比例），存成 PNG；回傳 (寬, 高)。Python 不能用就請 App 畫面裁"""
    if img and os.path.exists(VPY):
        r = _crop_py(img, bbox, out)
        if r: return r
    if bid is not None and pno is not None:                                # 請 App 裁（不用等）：圖的大小用頁面圖算，App 裁好圖就會出現
        crop = {os.path.basename(out): {'page': pno + 1, 'bbox': [float(v) for v in bbox]}}
        with CJ_LOCK:
            j = CLIENT_JOBS.setdefault(bid, {'pages': set(), 'crops': {}}); j['crops'].update(crop)
        threading.Thread(target=client_job, args=(bid,), kwargs={'crops': crop, 'timeout': 900}, daemon=True).start()
        W, H = _jpg_size(img) if img else (0, 0)
        W, H = W or 1224, H or 1584                                       # 沒有頁面圖：用 A4／Letter 兩倍大小估
        x0, y0, x1, y1 = [max(0.0, min(1.0, float(v))) for v in bbox]
        return (max(8, int((x1 - x0 + 0.008) * W)), max(8, int((y1 - y0 + 0.008) * H)))
    return None


def _jpg_size(f):
    """JPEG 的寬高（不用 PIL）"""
    try:
        import struct
        with open(f, 'rb') as fh:
            data = fh.read(200000)
        i = 2
        while i < len(data) - 9:
            if data[i] != 0xFF: i += 1; continue
            mk = data[i + 1]
            if mk in (0xC0, 0xC1, 0xC2):
                h, w = struct.unpack('>HH', data[i + 5:i + 9]); return w, h
            i += 2 + struct.unpack('>H', data[i + 2:i + 4])[0]
    except Exception: pass
    return 0, 0


def _crop_py(img, bbox, out):
    code = ('import sys,json\nfrom PIL import Image\nim=Image.open(sys.argv[1]);W,H=im.size;b=json.loads(sys.argv[2])\n'
            'x0,y0,x1,y1=[max(0,min(1,float(v))) for v in b];pad=0.004\n'
            'box=(int(max(0,x0-pad)*W),int(max(0,y0-pad)*H),int(min(1,x1+pad)*W),int(min(1,y1+pad)*H))\n'
            'c=im.crop(box);c.save(sys.argv[3]);print(json.dumps(c.size))')
    r = child_run([VPY, '-c', code, img, json.dumps(bbox), out], capture_output=True, text=True, timeout=60)
    try: return tuple(json.loads(r.stdout.strip().splitlines()[-1]))
    except Exception: return None


def rescue_page(bid, pno, imgdir, full=False):
    """一頁的圖表救援。回傳紀錄 {'blocks': n}"""
    d = os.path.join(LIB, bid)
    with LOCK: pages = read_json(os.path.join(d, 'pages.json')) or []
    if pno >= len(pages): return None
    T = [x for x in pages[pno] if is_text(x)]
    ref = page_ref(bid, pno, imgdir)
    if not ref: return {'ok': False, 'error': '沒有頁面圖', 'noimg': True}
    img = ref[2]                                                          # 沒有頁面圖（直接讀 PDF）：表格照樣做，圖表沒辦法裁圖就先不動
    r = run_claude(RESCUE_PROMPT % (ref[0], RESCUE_FULL if full else '', json.dumps({str(i): t for i, t in enumerate(T)}, ensure_ascii=False)), ai_model('best'), 300,
                   ('--allowedTools', 'Read', '--add-dir', ref[1]))
    m = re.search(r'\{[\s\S]*\}', r.stdout or '')
    if r.returncode != 0 or not m: return {'ok': False, 'error': ((r.stderr or r.stdout or '').strip().splitlines() or ['沒有回應'])[-1][:200]}
    try: blocks = [b_ for b_ in (json.loads(m.group(0)).get('blocks') or []) if isinstance(b_, dict)]
    except ValueError: return {'ok': False, 'error': 'AI 回傳的格式不對'}
    os.makedirs(os.path.join(d, 'figs'), exist_ok=True)
    with LOCK:
        pages = read_json(os.path.join(d, 'pages.json')) or []
        if pno in used_pages(read_json(os.path.join(d, 'state.json'), {})): return {'ok': True, 'skip': 'used'}
        T = [x for x in pages[pno] if is_text(x)]
        repl, drop = {}, set()
        for k, b_ in enumerate(blocks):
            ps = sorted({int(x) for x in (b_.get('paras') or []) if str(x).lstrip('-').isdigit() and 0 <= int(x) < len(T)})
            ps = [i for i in ps if len(T[i]) <= 300]                          # 長段落是內文，不准換掉
            bb = b_.get('bbox')
            if not (isinstance(bb, list) and len(bb) == 4): continue
            try: aft = int(b_.get('after', -2))
            except (TypeError, ValueError): aft = -2
            if not ps and not (full and -1 <= aft < len(T)): continue           # 照片（沒有被抽成文字）：要知道放在哪一段後面
            name = 'ai_p%d_%d.png' % (pno + 1, k); size = _crop(img, bb, os.path.join(d, 'figs', name), bid, pno)
            if not size and not (b_.get('kind') == 'table' and b_.get('rows')): continue       # 圖表一定要裁得出圖；表格沒圖也可以（顯示文字版）
            if not size: name, size = '', (0, 0)
            item = {'t': 'table' if b_.get('kind') == 'table' and b_.get('rows') else 'fig', 'src': name, 'w': size[0], 'h': size[1],
                    'cap': str(b_.get('title') or '')[:200], 'ai': True}
            if item['t'] == 'table': item['rows'] = [[str(c) for c in row] for row in b_['rows'] if isinstance(row, list)][:200]
            if ps: repl.setdefault(ps[0], []).append(item); drop |= set(ps)
            else: repl.setdefault(('after', aft), []).append(item)
        if not repl: return {'ok': True, 'blocks': 0, 't': int(time.time())}
        out, ti = list(repl.get(('after', -1), [])), 0
        for x in pages[pno]:
            if is_text(x):
                out += repl.get(ti, [])
                if ti not in drop: out.append(x)
                out += repl.get(('after', ti), [])
                ti += 1
            else: out.append(x)
        pages[pno] = out; save_pages(d, pages)
    blog(bid, '圖表救援：第 %d 頁換回 %d 個圖表／表格' % (pno + 1, len(repl)))
    return {'ok': True, 'blocks': len(repl), 't': int(time.time())}


PROOF_ACTIVE = set()          # 正在校對的書（同一本不會同時跑兩份）


def proof_worker():
    while True:
        bid = PROOFQ.get()
        wait_session()
        with LOCK:
            if bid in PROOF_ACTIVE: continue
            PROOF_ACTIVE.add(bid)
        try: proof_job(bid)
        except Exception as e:
            import traceback; traceback.print_exc()
            update_book(bid, proof={'status': 'error', 'error': str(e)[:300]}); blog(bid, 'AI 校對當掉：' + traceback.format_exc()[-500:])
        finally:
            with LOCK: PROOF_ACTIVE.discard(bid)


PROOF_EVERY = 3      # Sonnet 抽查：每 3 頁 1 頁；有問題的頁再往前後各 2 頁檢查
PROOF_NEAR = 2
PROOF_FILES = {'fast': 'proof_fast.json', 'best': 'proof.json', 'top': 'proof_top.json'}
PROOF_TOP_NEAR = 5   # Sonnet 也修不好的頁：Opus 看這一頁和前後各 5 頁


def proof_job(bid):
    """AI 校對兩輪（跟原書的頁面圖逐字對照）：
    1. Haiku（快、便宜）：每一頁都校對一次
    2. Sonnet（最仔細）：每 3 頁抽 1 頁，加上可疑的頁（漏字、亂碼、Haiku 有修不了的地方）；
       抽到的頁 Sonnet 還找得到問題，就把前後各 2 頁也用 Sonnet 校對
    校對過的頁不會重做（關掉 App 再開會接著做）"""
    from concurrent.futures import ThreadPoolExecutor
    d = os.path.join(LIB, bid)
    with LOCK:
        pages = read_json(os.path.join(d, 'pages.json')) or []
    stop = [None]
    # 第 0 輪：解析不出文字的頁（沒有任何文字、也不是只有圖表的頁）→ AI 直接看頁面圖讀出來
    rd = read_json(os.path.join(d, 'read_ai.json'), {}) or {}
    empty = [i for i, pg in enumerate(pages) if not any(is_text(x) for x in pg) and not any(isinstance(x, dict) for x in pg) and not (rd.get(str(i + 1)) or {}).get('t')]
    if empty:
        update_book(bid, proof={'status': 'running', 'phase': 'read', 'done': 0, 'total': len(empty)})
        imgdir = render_pages(bid, [i + 1 for i in empty])
        def rone(i):
            if stop[0]: return
            try: r = read_page_ai(bid, i, imgdir)
            except RuntimeError as e: stop[0] = str(e); return
            with LOCK:
                fn = os.path.join(d, 'read_ai.json'); rr = read_json(fn, {}) or {}; rr[str(i + 1)] = r; write_json(fn, rr)
                b = find_book(load_index(), bid); pr = dict((b or {}).get('proof') or {}); pr['done'] = pr.get('done', 0) + 1
                pr['rev'] = int(time.time() * 1000); update_book(bid, proof=pr)
        with ThreadPoolExecutor(max_workers=3) as ex: list(ex.map(rone, empty))
        if stop[0]: update_book(bid, proof={'status': 'error', 'error': stop[0][:300]}); blog(bid, 'AI 校對停止：' + stop[0]); return
        with LOCK:
            pages = read_json(os.path.join(d, 'pages.json')) or []
            ix = load_index(); bb = find_book(ix, bid)
        if bb and not bb.get('hasText') and any(any(is_text(x) for x in pg) for pg in pages): update_book(bid, hasText=True)
    textp = [i for i, pg in enumerate(pages) if any(is_text(x) for x in pg)]
    if not textp: update_book(bid, proof={'status': 'done', 'done': 0, 'total': 0, 'fixed': 0}); return
    TP = set(textp)
    recs = lambda kind: read_json(os.path.join(d, PROOF_FILES[kind]), {}) or {}
    checked = lambda kind: {int(k) - 1 for k, v in recs(kind).items() if str(k).isdigit() and ((v or {}).get('t') or (v or {}).get('skip'))}
    def issues(v): return bool([a for a in (v or {}).get('applied') or [] if not a.get('already')] or (v or {}).get('failed'))
    def run_round(todo, kind, workers):
        imgdir = render_pages(bid, [i + 1 for i in todo])
        def one(i):
            if stop[0] or SESS['state'] != 'ok': return
            try: r = proof_page(bid, i, imgdir, kind)
            except RuntimeError as e: stop[0] = str(e); return
            if r is None: return
            with LOCK:
                fn = os.path.join(d, PROOF_FILES[kind]); rr = read_json(fn, {}) or {}; rr[str(i + 1)] = r; write_json(fn, rr)
                b = find_book(load_index(), bid); pr = dict((b or {}).get('proof') or {})
                pr['done'] = pr.get('done', 0) + 1; pr['rev'] = int(time.time() * 1000)
                update_book(bid, proof=pr)
        with ThreadPoolExecutor(max_workers=workers) as ex:
            list(ex.map(one, sorted(todo)))
        rr = recs(kind)
        if todo and all((rr.get(str(i + 1)) or {}).get('noimg') for i in todo) and not stop[0]:   # 一頁圖都畫不出來：不要假裝在跑，直接告訴使用者原因
            stop[0] = '沒辦法把 PDF 頁面畫成圖給 AI 看' + ('：' + RENDER_ERR[bid] if RENDER_ERR.get(bid) else '（Docling 環境有問題，重開 App 會重新檢查）')
    # 第 0.5 輪：圖表、表格被抽成一行行數字的頁 → Sonnet 看頁面圖，換回圖表截圖／表格（做過的頁不再做）
    rs = read_json(os.path.join(d, 'rescue.json'), {}) or {}
    with LOCK: pages = read_json(os.path.join(d, 'pages.json')) or []
    fz = used_pages(read_json(os.path.join(d, 'state.json'), {}))
    bb_ = find_book(load_index(), bid) or {}
    full = (bb_.get('parse') or {}).get('status') in ('error', 'skipped') and len(pages) <= 60   # Docling 失敗：每一頁都請 AI 找照片、圖表、表格
    dpages = [i for i, pg in enumerate(pages) if i not in fz and (full and any(is_text(x) for x in pg) or data_runs(pg)) and not (rs.get(str(i + 1)) or {}).get('t')]
    if dpages:
        update_book(bid, proof={'status': 'running', 'phase': 'rescue', 'done': 0, 'total': len(dpages)})
        blog(bid, ('Docling 沒有成功：請 AI 找 %d 頁的照片、圖表、表格' if full else '圖表救援開始：%d 頁有被抽成文字的圖表數字') % len(dpages))
        imgdir = render_pages(bid, [i + 1 for i in dpages])
        for k, i in enumerate(dpages):
            try: r = rescue_page(bid, i, imgdir, full)
            except RuntimeError as e: blog(bid, '圖表救援失敗：' + str(e)); break
            if r is None: continue
            with LOCK:
                fn = os.path.join(d, 'rescue.json'); rr = read_json(fn, {}) or {}; rr[str(i + 1)] = r; write_json(fn, rr)
            update_book(bid, proof={'status': 'running', 'phase': 'rescue', 'done': k + 1, 'total': len(dpages)})
        with LOCK: pages = read_json(os.path.join(d, 'pages.json')) or []
        textp = [i for i, pg in enumerate(pages) if any(is_text(x) for x in pg)]; TP = set(textp)
    # 第 0.7 輪：論文的第一頁（標題、作者、Abstract）：AI 看頁面圖排回正確順序，Abstract、Background、Methods… 每個標題獨立一段（只做一次）
    if paper_front(bid):
        with LOCK: pages = read_json(os.path.join(d, 'pages.json')) or []
    # 第 1 輪：Haiku 每一頁（Sonnet 已經看過的頁就不用）
    best_done = checked('best')
    want = [i for i in textp if i not in best_done]
    todo = sorted(set(want) - checked('fast'))
    if todo:
        update_book(bid, proof={'status': 'running', 'phase': 'fast', 'done': len(want) - len(todo), 'total': len(want)})
        blog(bid, 'AI 校對（Haiku 每一頁）開始：%d 頁' % len(todo))
        run_round(todo, 'fast', 3)
    if stop[0]: update_book(bid, proof={'status': 'error', 'error': stop[0][:300]}); blog(bid, 'AI 校對停止：' + stop[0]); return
    # 第 2 輪：Sonnet 抽查（這本書設定成只做第 1 輪就跳過；之後可以再單獨補做）
    tops = [int(x) for x in ((find_book(load_index(), bid) or {}).get('proofTopPages') or []) if str(x).isdigit()]
    if tops:                                    # 指定交給 Opus 的頁（Sonnet 修不了的）：這一頁和前後各 5 頁
        near = int((find_book(load_index(), bid) or {}).get('proofTopNear', PROOF_TOP_NEAR))     # 0 = 只看指定的那幾頁
        tplan = {j for n in tops for j in range(n - 1 - near, n + near) if j in TP}
        todo = sorted(tplan - checked('top'))
        update_book(bid, proof={'status': 'running', 'phase': 'top', 'done': len(tplan) - len(todo), 'total': len(tplan)})
        if todo: run_round(todo, 'top', 1)
        if stop[0]: update_book(bid, proof={'status': 'error', 'error': stop[0][:300]}); blog(bid, 'AI 校對停止：' + stop[0]); return
        update_book(bid, proofTopPages=[], proofTopNear=PROOF_TOP_NEAR)
    if (find_book(load_index(), bid) or {}).get('proofFastOnly'):
        if (find_book(load_index(), bid) or {}).get('proofFigs'):     # 補做：只用 Sonnet 看有圖片、表格的頁和前後各一頁
            with LOCK: pages = read_json(os.path.join(d, 'pages.json')) or []
            figp = {i for i, pg in enumerate(pages) if any(isinstance(x, dict) for x in pg)}
            fplan = {j for i in figp for j in (i - 1, i, i + 1) if j in TP}
            todo = sorted(fplan - checked('best'))
            update_book(bid, proof={'status': 'running', 'phase': 'best', 'done': len(fplan) - len(todo), 'total': len(fplan)})
            if todo: run_round(todo, 'best', 2)
            if stop[0]: update_book(bid, proof={'status': 'error', 'error': stop[0][:300]}); blog(bid, 'AI 校對停止：' + stop[0]); return
            update_book(bid, proofFigs=False)
        update_book(bid, proof={'status': 'done', 'done': len(textp), 'total': len(textp), 'rev': int(time.time() * 1000), 'bestPending': True}); return
    lost = read_json(os.path.join(d, 'lost.json'), {}) or {}
    with LOCK: pages = read_json(os.path.join(d, 'pages.json')) or []
    flagged = {int(k) - 1 for k in lost if str(k).isdigit()} | set(bad_pages(pages))
    flagged |= {int(k) - 1 for k, v in recs('fast').items() if str(k).isdigit() and (v or {}).get('failed')}
    flagged |= {int(k) - 1 for k, v in (read_json(os.path.join(d, 'read_ai.json'), {}) or {}).items() if str(k).isdigit() and (v or {}).get('read')}
    # 有圖片、表格的頁：這一頁和前後各一頁一定要 Sonnet 看（圖表旁邊最容易漏字、段落接錯）
    figp = {i for i, pg in enumerate(pages) if any(isinstance(x, dict) for x in pg)}
    flagged |= {j for i in figp for j in (i - 1, i, i + 1)}
    seeds = set(textp[::PROOF_EVERY]) | (flagged & TP); plan = set(seeds); tries = {}
    while True:
        done_set = checked('best') | {i for i, n in tries.items() if n >= 2}     # 同一頁試兩次還是失敗：這次先跳過（不要無限重來、浪費額度）
        for k, v in recs('best').items():                               # Sonnet 在抽查的頁還找到問題：前後各 2 頁也要看
            if str(k).isdigit() and int(k) - 1 in seeds and issues(v):
                i = int(k) - 1
                if len(plan) < max(12, len(textp) * 0.5): plan |= {j for j in range(i - PROOF_NEAR, i + PROOF_NEAR + 1) if j in TP}   # 省額度：Sonnet 最多看一半的頁
        todo = sorted(plan - done_set)
        update_book(bid, proof={'status': 'running', 'phase': 'best', 'done': len(plan & done_set), 'total': len(plan)})
        if not todo or stop[0]: break
        for i in todo: tries[i] = tries.get(i, 0) + 1
        run_round(todo, 'best', 2)
    total = len(plan)
    if stop[0]: update_book(bid, proof={'status': 'error', 'error': stop[0][:300]}); blog(bid, 'AI 校對停止：' + stop[0]); return
    # 第 3 輪：Sonnet 也解決不了的頁（修正套不上去、或者看完還是像亂碼）→ Opus 看這一頁和前後各 5 頁
    with LOCK:
        pages = read_json(os.path.join(d, 'pages.json')) or []
        frozen = used_pages(read_json(os.path.join(d, 'state.json'), {}))
    hard = set()
    for k, v in recs('best').items():
        F = (v or {}).get('failed') or []
        if not F or not str(k).isdigit() or int(k) - 1 >= len(pages): continue
        test = json.loads(json.dumps(pages))                            # 先試套一次（不存）：現在套得上去就不算
        _, fl = apply_proof(test, int(k) - 1, {'fixes': [f for f in F if 'find' in f], 'inserts': [f for f in F if 'after' in f]}, frozen, _raw_norm(d))
        if fl: hard.add(int(k) - 1)
    hard |= set(bad_pages(pages)) & checked('best')
    # 省額度：Opus 只看修不好的那幾頁和前後各 1 頁，一本最多 6 頁（原本前後各 5 頁，短的論文會整篇都用 Opus 看）
    top_plan = set()
    for i in sorted(hard):
        nxt = top_plan | {j for j in (i - 1, i, i + 1) if j in TP}
        if len(nxt) > 6: break
        top_plan = nxt
    todo = sorted(top_plan - checked('top'))
    if todo:
        update_book(bid, proof={'status': 'running', 'phase': 'top', 'done': len(top_plan) - len(todo), 'total': len(top_plan)})
        run_round(todo, 'top', 1)
        if stop[0]: update_book(bid, proof={'status': 'error', 'error': stop[0][:300]}); blog(bid, 'AI 校對停止：' + stop[0]); return
    fixed = 0
    with LOCK:                                                              # 之前沒套上的修正再套一次（不用再問 AI）
        pages = read_json(os.path.join(d, 'pages.json')) or []
        frozen = used_pages(read_json(os.path.join(d, 'state.json'), {})); chp = False
        for kind in ('fast', 'best', 'top'):
            fn = os.path.join(d, PROOF_FILES[kind]); rr = read_json(fn, {}) or {}; ch = False
            for k, v in rr.items():
                F = (v or {}).get('failed') or []
                if not F or not k.isdigit() or int(k) - 1 >= len(pages): continue
                ap, fl = apply_proof(pages, int(k) - 1, {'fixes': [f for f in F if 'find' in f], 'inserts': [f for f in F if 'after' in f]}, frozen, _raw_norm(d))
                if ap: v['applied'] = (v.get('applied') or []) + ap; v['failed'] = fl; ch = chp = True
            if ch: write_json(fn, rr)
            fixed += sum(len([a for a in v.get('applied') or [] if not a.get('already')]) for v in rr.values() if isinstance(v, dict))
        if chp: save_pages(d, pages)
    with LOCK:
        pages = read_json(os.path.join(d, 'pages.json')) or []
    update_book(bid, proof={'status': 'done', 'done': total, 'total': total, 'fixed': fixed, 'rev': int(time.time() * 1000)}, ocrBad=bad_pages(pages))
    blog(bid, 'AI 校對完成：修正 %d 處' % fixed)


# ---------- Docling：版面解析（圖片、表格、段落）。裝在 Readiverse 自己的 Python 3.12 環境 ----------
HOME_DIR = os.path.expanduser('~/.readiverse')
VENV = os.path.join(HOME_DIR, 'docling-venv')
VPY = os.path.join(VENV, 'Scripts', 'python.exe') if sys.platform.startswith('win') else os.path.join(VENV, 'bin', 'python')
DOCLING = {'status': 'checking', 'error': ''}      # checking / installing / ready / unavailable / error
# 叫 Docling 環境的 Python 時一律用 UTF-8：Windows 預設用系統編碼（cp950），遇到 ʻ、—、下午 這種字一印出來就當掉（Docling 解析失敗 代碼 1、沒有頁面圖）
CHILD_ENV = dict(os.environ, PYTHONIOENCODING='utf-8', PYTHONUTF8='1')
for _k in ('PYTHONHOME', 'PYTHONPATH', 'PYTHONSTARTUP', 'PYTHONEXECUTABLE', '_MEIPASS2', '_PYI_APPLICATION_HOME_DIR', '_PYI_ARCHIVE_FILE', '_PYI_PARENT_PROCESS_LEVEL'):
    CHILD_ENV.pop(_k, None)
if getattr(sys, 'frozen', False):
    # 打包版（PyInstaller）會把自己帶的 Python DLL 資料夾加進 DLL 搜尋路徑，Windows 上子程式會跟著載到錯的版本：
    # Docling 環境的 Python 一 import ctypes 就當掉（AttributeError: class must define a '_type_' attribute）
    _mei = getattr(sys, '_MEIPASS', '') or os.path.dirname(sys.executable)
    CHILD_ENV['PATH'] = os.pathsep.join(x for x in CHILD_ENV.get('PATH', '').split(os.pathsep) if x and not os.path.normcase(x).startswith(os.path.normcase(_mei)))
_SPAWN = threading.Lock()


def child_popen(args, **kw):
    """開 Docling 環境的 Python（子程式）。Windows 打包版：開的那一瞬間把 DLL 搜尋路徑還原成系統預設，開好馬上改回來
    （子程式的 DLL 路徑在建立的時候就決定了；App 自己還需要原本的路徑）"""
    kw.setdefault('env', CHILD_ENV)
    if not (WIN and getattr(sys, 'frozen', False)): return subprocess.Popen(args, **kw)
    import ctypes
    k32 = ctypes.windll.kernel32; buf = ctypes.create_unicode_buffer(4096); n = k32.GetDllDirectoryW(4096, buf)
    with _SPAWN:
        k32.SetDllDirectoryW(None)
        try: return subprocess.Popen(args, **kw)
        finally: k32.SetDllDirectoryW(buf.value if n else None)


def child_run(args, timeout=None, text=False, encoding=None, errors=None, capture_output=False, **kw):
    """subprocess.run 的版本（用 child_popen 開）"""
    if capture_output: kw['stdout'] = kw['stderr'] = subprocess.PIPE
    if text or encoding: kw.update(text=True, encoding=encoding or 'utf-8', errors=errors or 'replace')
    p = child_popen(args, **kw)
    try: out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        p.kill(); p.communicate(); raise
    return subprocess.CompletedProcess(args, p.returncode, out, err)
RENDER_ERR = {}
DOCLING_READY = threading.Event()


def _find_uv(install=False):
    ext = '.exe' if WIN else ''
    for c in (shutil.which('uv'), os.path.expanduser('~/.local/bin/uv' + ext), os.path.expanduser('~/.cargo/bin/uv' + ext), '/opt/homebrew/bin/uv'):
        if c and os.path.exists(c): return c
    if not install: return None
    try:                                  # 沒有 uv：用官方的安裝程式裝（裝在使用者自己的資料夾，不用管理員權限）
        if WIN: subprocess.run(['powershell', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-Command', 'irm https://astral.sh/uv/install.ps1 | iex'], capture_output=True, timeout=600)
        else: subprocess.run(['sh', '-c', 'curl -LsSf https://astral.sh/uv/install.sh | sh'], capture_output=True, timeout=600)
    except Exception: pass
    return _find_uv(False)


def _find_py310():
    cands = [shutil.which(x) for x in ('python3.13', 'python3.12', 'python3.11', 'python3.10', 'python3', 'python')]
    cands += [os.path.expanduser('~/.local/bin/python3.12'), '/opt/homebrew/bin/python3', '/usr/local/bin/python3']
    for c in cands:
        if not c or not os.path.exists(c): continue
        try:
            v = subprocess.run([c, '-c', 'import sys;print(sys.version_info[:2]>=(3,10))'], capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=20).stdout.strip()
            if v == 'True': return c
        except Exception: pass
    return None


def docling_give_up():
    """Docling 裝不起來／不能用：排隊等它的書不要一直等，改走 AI（AI 看每一頁找照片、圖表、表格）"""
    with LOCK: books = list(load_index()['books'])
    for b in books:
        if (b.get('parse') or {}).get('status') in ('queued', 'running'):
            update_book(b['id'], parse={'status': 'error', 'error': 'Docling 在這台電腦不能用：' + (DOCLING.get('error') or '')})
            blog(b['id'], 'Docling 不能用，改用 AI 解析：' + (DOCLING.get('error') or '')); queue_proof(b['id'])


def docling_setup(force=False):
    """檢查 Docling 能不能用，不能用就在背景安裝（約 2 GB，第一次要幾分鐘）"""
    PKGS = ['docling'] + (['ocrmac'] if sys.platform == 'darwin' else [])     # ocrmac：用 Mac 內建的 Apple Vision 辨識掃描書
    def ok(mod='ctypes, pypdfium2, docling'):
        # 真的用到的都要試：只 import docling 會過，但 pypdfium2（PDF 元件）用到 ctypes 才會當掉（Windows 上 Anaconda 升級過的環境）
        try: return os.path.exists(VPY) and child_run([VPY, '-c', 'import ' + mod], capture_output=True, timeout=180).returncode == 0
        except Exception: return False
    broken = os.path.exists(VPY) and not ok()
    if broken and not os.environ.get('READIVERSE_NO_DOCLING'):            # 環境壞掉（常見：用 Anaconda 的 Python 建的，Anaconda 後來升級）：整個刪掉重建
        try:
            with open(os.path.join(HOME_DIR, 'docling-install.log'), 'a', encoding='utf-8') as lg:
                r = child_run([VPY, '-c', 'import ctypes, pypdfium2, docling'], capture_output=True, text=True, timeout=180)
                lg.write('\n=== %s 環境壞掉，刪掉重建：%s\n' % (time.strftime('%Y-%m-%d %H:%M'), ((r.stderr or '').strip().splitlines() or [''])[-1]))
        except Exception: pass
        shutil.rmtree(VENV, ignore_errors=True)
    if not broken and ok():
        if sys.platform == 'darwin' and not ok('ocrmac'):           # 以前裝的環境沒有 ocrmac：補裝（很快）
            uv = _find_uv()
            try: child_run([uv, 'pip', 'install', '-q', '-p', VPY, 'ocrmac'] if uv else [VPY, '-m', 'pip', 'install', '-q', 'ocrmac'], capture_output=True, timeout=600)
            except Exception: pass
        DOCLING.update(status='ready', error=''); DOCLING_READY.set(); return
    if os.environ.get('READIVERSE_NO_DOCLING'):
        DOCLING.update(status='unavailable', error='已關閉'); docling_give_up(); return
    os.makedirs(HOME_DIR, exist_ok=True)
    log = open(os.path.join(HOME_DIR, 'docling-install.log'), 'a', encoding='utf-8')
    DOCLING.update(status='installing', error='')
    try:
        uv = _find_uv(install=True)
        if uv:
            # 只用 uv 自己下載的 Python（不用電腦上的 Anaconda 之類：它們升級就會把環境弄壞）
            cmds = [[uv, 'venv', '-q', '--allow-existing', '--python-preference', 'only-managed', '-p', '3.12', VENV],
                    [uv, 'pip', 'install', '-q', '-p', VPY] + PKGS]
        else:
            py = _find_py310()
            if not py:
                DOCLING.update(status='unavailable', error='需要 Python 3.10 以上（或 uv）才能裝 Docling'); docling_give_up(); return
            cmds = [[py, '-m', 'venv', VENV], [VPY, '-m', 'pip', 'install', '-q'] + PKGS]
        for c in cmds:
            log.write('$ %s\n' % ' '.join(c)); log.flush()
            r = child_run(c, stdout=log, stderr=log, timeout=3600)
            if r.returncode != 0: raise RuntimeError('安裝失敗（看 ~/.readiverse/docling-install.log）')
        if not ok(): raise RuntimeError('裝好了但載入失敗（看 ~/.readiverse/docling-install.log）')
        DOCLING.update(status='ready', error=''); DOCLING_READY.set()
    except Exception as e:
        DOCLING.update(status='error', error=str(e)[:300]); docling_give_up()
    finally:
        log.close()



def _wds(t): return re.findall(r"[a-z0-9]+", str(t).lower().replace('’', "'"))


def _bigrams(ws): return set(zip(ws, ws[1:]))


def raw_repeats(raw_pages, n=3):
    """PDF 文字裡在 3 頁以上重複出現的段落（頁首、版權聲明）：不能拿來補"""
    from collections import Counter
    key = lambda t: re.sub(r'[^a-z]', '', str(t).lower())
    c = Counter(k for pg in raw_pages for k in {key(x) for x in (pg if isinstance(pg, list) else []) if is_text(x)} if k)
    return {k for k, v in c.items() if v >= n}


def restore_missing(items, raw_paras, near_items, repeats=frozenset()):
    """數位書：Docling 有時候會整段漏掉（版面模型沒框到）。拿 PDF 本身的文字（匯入時 pdf.js 抽的，順序和內容都完整）對照：
    這一頁（含前後頁，跨頁接起來的段落）找不到的段落，放回它在原書的位置。回傳 (新的 items, 補回幾段)"""
    have = set()
    for x in list(items) + list(near_items):
        if is_text(x): have |= _bigrams(_wds(x))
        elif isinstance(x, dict): have |= _bigrams(_wds(' '.join([x.get('cap') or ''] + [' '.join(map(str, r)) for r in (x.get('rows') or [])])))
    has_fig = any(isinstance(x, dict) for x in items)
    out = list(items); added = 0
    def cover(t):
        bg = _bigrams(_wds(t)); return (len(bg & have) / len(bg)) if bg else 1.0
    def find_pos(t):                        # 這一段在 Docling 那一頁的哪一個 item 裡（找最像的）
        bg = _bigrams(_wds(t)); best, bi = 0, -1
        for k, x in enumerate(out):
            if is_text(x):
                o = len(bg & _bigrams(_wds(x)))
                if o > best: best, bi = o, k
        return bi if best >= 2 else -1
    for ri, r in enumerate(raw_paras):
        if not is_text(r): continue
        ws = _wds(r); rq = _sq(r)
        short_talk = len(ws) < 8 and re.match(r'^["“‘].*["”’]$', rq) and len(ws) >= 1      # 很短的對話（「"Indeed!"」）
        if short_talk:
            alltxt = ' '.join(_sq(x) for x in list(out) + list(near_items) if is_text(x))
            if rq in alltxt: continue
        elif len(ws) < 8 or sum(c.isalpha() for c in r) < 0.6 * len(r.replace(' ', '')): continue      # 太短、不像句子（頁碼、圖裡的字）
        if re.sub(r'[^a-z]', '', r.lower()) in repeats: continue                                     # 每頁都有的頁首、版權聲明
        L = [c for c in r if c.isalpha()]
        if L and sum(c.isupper() for c in L) > 0.6 * len(L): continue                                 # 全大寫：頁首、章名頁的裝飾字
        if has_fig and (len(ws) < 15 or not re.search(r'[.!?]["”’)]?$', r.strip())): continue      # 有圖的頁：只補像正文的長段落
        if not short_talk and cover(r) >= 0.4: continue
        pos = len(out)                      # 放在：後面第一個 Docling 有的段落前面；找不到就放在前一段後面
        for r2 in raw_paras[ri + 1:]:
            if is_text(r2) and cover(r2) >= 0.6:
                k = find_pos(r2)
                if k >= 0: pos = k; break
        else:
            for r0 in reversed(raw_paras[:ri]):
                if is_text(r0) and cover(r0) >= 0.6:
                    k = find_pos(r0)
                    if k >= 0: pos = k + 1; break
        t = re.sub(r'\s+', ' ', r).strip()
        out.insert(pos, t); have |= _bigrams(_wds(t)); added += 1
    return out, added



def _sq(t): return re.sub(r'\s+', ' ', str(t)).strip()


def split_by_raw(pages, raw, i, frozen=()):
    """數位書：Docling 常把「首行縮排、中間沒空行」的好幾段黏成一段。用 PDF 本身的分段（pdf.js）在原書分段的地方切開；
    切出來的段落如果原本在下一頁（跨頁接過來的），搬回下一頁開頭。回傳切了幾刀"""
    if i in frozen or i >= len(pages) or i >= len(raw): return 0
    starts = []                                         # (開頭的字, 原本在第幾頁)
    for q in (i, i + 1):
        if q < len(raw) and q not in frozen:
            for r in raw[q] or []:
                if is_text(r) and (len(_wds(r)) >= 4 or (re.match(r'^["“‘]', _sq(r)) and len(_sq(r)) >= 4)):     # 對話：短到「"No."」也是一段
                    starts.append((_sq(r)[:32], q))
    if not starts: return 0
    cuts = 0; out = []
    dn = lambda z: re.sub(r'[—–]', '-', z)            # 比對時破折號、連字號當成一樣（長度不變，位置對得上）
    for x in pages[i]:
        if not is_text(x): out.append((x, i)); continue
        t = _sq(x); tn = dn(t); pos = []
        for key, q in starts:
            key = dn(key); k = tn.find(key, 1)
            while k > 0:
                if re.search(r'[.!?:;"”’)\]]\s$', t[max(0, k - 3):k]) or t[k - 1:k] == ' ' and re.search(r'[.!?"”’)]$', t[:k].rstrip()):
                    pos.append((k, q)); break
                k = tn.find(key, k + 1)
        if not pos: out.append((x, i)); continue
        pos = sorted(set(pos)); prev = 0; src = i
        for k, q in pos:
            out.append((t[prev:k].strip(), src)); prev, src = k, q; cuts += 1
        out.append((t[prev:].strip(), src))
    stay = [x for x, q in out if q == i and (not is_text(x) or x)]
    move = [x for x, q in out if q == i + 1 and x]
    if i + 1 < len(pages):                              # 下一頁本來就有的（重複了）：不搬，直接拿掉
        nxt = {_sq(y)[:40] for y in pages[i + 1] if is_text(y)}
        move = [x for x in move if not (is_text(x) and _sq(x)[:40] in nxt)]
    if move and i + 1 < len(pages) and (i + 1) not in frozen and all(is_text(m) for m in move):
        pages[i + 1] = move + pages[i + 1]
    else: stay += move
    pages[i] = stay
    return cuts




def is_heading(t):
    """像章名、小標題：很短、不是句子（沒有句尾標點）、大寫開頭"""
    t = _sq(t)
    if not t or len(t) > 70 or len(_wds(t)) > 10: return False
    if re.search(r'[.!?,;:]["”’\')]*$', t) or not re.match(r'[A-Z0-9(]', t): return False      # 句子、對話（引號開頭）都不是標題
    return sum(c.isalpha() for c in t) >= 0.6 * len(t.replace(' ', ''))


def move_trailing_headings(pages, frozen=()):
    """標題剛好在一頁的最後（內文在下一頁）：標題搬到下一頁開頭，跟它的內文在一起。回傳搬了幾個"""
    n = 0
    for i in range(len(pages) - 1):
        if i in frozen or (i + 1) in frozen: continue
        pg = pages[i]
        k = len(pg)
        while k > 0 and is_text(pg[k - 1]) and is_heading(pg[k - 1]): k -= 1
        tail = pg[k:]
        if not tail or k == 0: continue                     # 整頁都是標題（章節頁）：不動
        nxt = pages[i + 1]
        first = next((x for x in nxt if is_text(x)), '')
        if not first or is_heading(first) or len(_wds(first)) < 8: continue          # 下一頁開頭不是內文（目錄、版權頁、章節頁）：不搬
        if not any(is_text(x) and not is_heading(x) and len(_wds(x)) >= 8 for x in pg[:k]): continue   # 這一頁沒有內文（目錄頁）：不搬
        pages[i] = pg[:k]; pages[i + 1] = tail + nxt; n += len(tail)
    return n


def dedupe_page(items):
    """同一頁裡一模一樣的段落只留最後一份（前面那份通常是從上一頁搬過來、位置不對的）"""
    seen, out = set(), []
    for x in reversed(items):
        if is_text(x):
            k = ' '.join(_wds(x))                       # 只比字（破折號、引號寫法不同也算同一段）
            if (len(k) > 30 or re.match(r'^["“‘]', _sq(x))) and k in seen: continue
            seen.add(k)
        out.append(x)
    return out[::-1]


def restore_headings(items, raw_paras, near_items, repeats=frozenset()):
    """原書有、Docling 漏掉的小標題（很短、不是句子）：放回它前後段落中間"""
    repeats_h = repeats                                  # 呼叫的人給「出現 6 頁以上」的頁首（標題本身會在目錄、章節頁重複幾次）
    qn = lambda t: re.sub(r'[^a-z0-9]', '', str(t).lower())
    have = {qn(x) for x in list(items) + list(near_items) if is_text(x)}
    out = list(items); n = 0
    for ri, r in enumerate(raw_paras or []):
        if not is_text(r): continue
        t = _sq(r); ws = _wds(t)
        if not (1 <= len(ws) <= 10) or len(t) > 70 or re.search(r'[.!?,;:]["”’)]?$', t) or not re.match(r'[A-Z0-9"“‘]', t): continue
        if sum(c.isalpha() for c in t) < 0.6 * len(t.replace(' ', '')): continue
        if re.sub(r'[^a-z]', '', t.lower()) in repeats_h or qn(t) in have or re.fullmatch(r'[\d\s.]+', t): continue
        nxt = next((_sq(r2)[:32] for r2 in raw_paras[ri + 1:] if is_text(r2) and len(_wds(r2)) >= 6), '')
        k = next((j for j, x in enumerate(out) if is_text(x) and nxt and _sq(x).startswith(nxt)), -1)
        if k < 0: continue                              # 找不到它後面那一段：不確定放哪，不補
        out.insert(k, t); have.add(qn(t)); n += 1
    return out, n


def fix_dashes(items, raw_text):
    """Docling 會把「—」變成「-」：pdf.js 抽的原始文字裡同一個地方是「—」就換回來"""
    if '—' not in raw_text and '–' not in raw_text: return items
    flat = re.sub(r'\s+', ' ', raw_text)
    def fix(t):
        def rp(m):
            a, b = t[max(0, m.start() - 12):m.start()], t[m.end():m.end() + 12]
            for d in ('—', '–'):
                if a + d + b in flat or (a[-6:] + d + b[:6]) in flat: return d
            return m.group(0)
        return re.sub(r'(?<=\w)-(?=\w)', rp, t)
    return [fix(x) if is_text(x) else x for x in items]


PARSEQ = queue.Queue()
PARSE_PROC = {}


PARSE_PENDING = set()       # 已經在排隊的書（同一本不要排兩次：跑兩次會把「這次不要校對」用掉）


def parse_put(bid):
    with LOCK:
        if bid in PARSE_PENDING: return False
        PARSE_PENDING.add(bid)
    PARSEQ.put(bid); return True


def parse_worker():
    while True:
        bid = PARSEQ.get()
        with LOCK: PARSE_PENDING.discard(bid)
        wait_session()
        while not DOCLING_READY.wait(5):                                   # 等 Docling 裝好；確定不能用就改走 AI，不要一直排隊
            if DOCLING['status'] in ('unavailable', 'error'): break
        if not DOCLING_READY.is_set():
            update_book(bid, parse={'status': 'error', 'error': 'Docling 在這台電腦不能用：' + (DOCLING.get('error') or '')})
            blog(bid, 'Docling 不能用，改用 AI 解析：' + (DOCLING.get('error') or '')); queue_proof(bid); continue
        try: parse_job(bid)
        except Exception as e:
            import traceback; traceback.print_exc()
            update_book(bid, parse={'status': 'error', 'error': str(e)[:300]}); blog(bid, '版面解析當掉：' + traceback.format_exc()[-500:])


def parse_job(bid):
    with LOCK:
        b = find_book(load_index(), bid)
    if not b: return
    d = os.path.join(LIB, bid); pdf = os.path.join(d, 'book.pdf'); figdir = os.path.join(d, 'figs')
    st = dict(b.get('parse') or {}); start = int(st.get('next') or 0) + 1
    update_book(bid, parse={'status': 'running', 'next': start - 1, 'total': b.get('pages') or 0})
    blog(bid, '版面解析開始（Docling，從第 %d 頁）' % start)
    errf = os.path.join(HOME_DIR, 'docling-parse.log'); os.makedirs(HOME_DIR, exist_ok=True)
    elog = open(errf, 'w', encoding='utf-8', errors='replace')            # Docling 的錯誤訊息（失敗時顯示原因）
    p = child_popen([VPY, os.path.join(ROOT, 'docling_worker.py'), pdf, figdir, '20', str(start)],
                    stdout=subprocess.PIPE, stderr=elog, text=True, encoding='utf-8', errors='replace')
    PARSE_PROC[bid] = p; total = b.get('pages') or 0; got = False; lost = {}; scanned = bool(b.get('scanned')); raw_rep = None; raw_rep6 = None
    try:
        for line in p.stdout:
            try: j = json.loads(line)
            except ValueError: continue
            if 'total' in j:
                total = j['total']; scanned = bool(j.get('scanned')); update_book(bid, scanned=scanned, ocr=j.get('ocr') or ''); continue
            if 'lost' in j:                                   # 漏字檢查：記下來（AI 校對會特別注意）
                lost[str(j['lost'])] = j.get('words') or []; continue
            if 'to' not in j: continue                        # 其他訊息（警告）
            with LOCK:
                if not find_book(load_index(), bid): p.kill(); return      # 書被刪掉了
                if 'pages' in j:
                    got = True
                    pf = os.path.join(d, 'pages.json'); pages = read_json(pf) or []
                    while len(pages) < total: pages.append([])
                    frozen = used_pages(read_json(os.path.join(d, 'state.json'), {}))
                    raw = read_json(os.path.join(d, 'pages_raw.json')) or []
                    for k, items in j['pages'].items():
                        i = int(k) - 1
                        if i in frozen or not (0 <= i < len(pages)): continue
                        new = [re.sub(r'\s+', ' ', x).strip() if is_text(x) else x for x in items]
                        # 有些電子書的 PDF 夾帶網頁碼殘渣（height="0%">、<p 、fileposid=…）：拿掉
                        new = [re.sub(r'\s{2,}', ' ', re.sub(r'\s*(?:<\s*[A-Za-z][^<>]{0,40}>|[\w%]*="[^"<>]{0,15}">)\s*', ' ', x)).strip() if is_text(x) else x for x in new]
                        new = [re.sub(r'%">\S*', '', x) if is_text(x) else x for x in new]          # 「It%">5¢. is」→「It is」
                        new = [x for x in new if not is_text(x) or x]
                        if i < len(raw): new = fix_dashes(new, ' '.join(x for x in raw[i] if is_text(x)))
                        if i < len(raw) and not scanned and not j.get('lineMode'):   # Docling 漏掉的段落：用 PDF 本身的文字補回來（照行的位置排的不需要）
                            nb = [x for q in (i - 1, i + 1) if 0 <= q < len(pages) for x in (j['pages'].get(str(q + 1)) or pages[q])]
                            if raw_rep is None: raw_rep = raw_repeats(raw)
                            new, nadd = restore_missing(new, raw[i], nb, raw_rep)
                            if nadd: lost[str(i + 1)] = (lost.get(str(i + 1)) or []) + ['（Docling 漏掉 %d 段，已用 PDF 文字補回）' % nadd]
                        if page_text(new).strip() or any(not is_text(x) for x in new) or not page_text(pages[i]).strip():
                            pages[i] = new
                    pages = clean_pages(pages, frozen)
                    if not scanned and raw and not j.get('lineMode'):   # 數位書（舊做法）：照原書的分段切開黏在一起的段落、補回漏掉的小標題
                        if raw_rep6 is None: raw_rep6 = raw_repeats(raw, 6)
                        for k in sorted(int(x) - 1 for x in j['pages']):
                            if k in frozen or not (0 <= k < len(pages)): continue
                            split_by_raw(pages, raw, k, frozen)
                            nb = [x for q in (k - 1, k + 1) if 0 <= q < len(pages) for x in pages[q]]
                            if k < len(raw): pages[k], _ = restore_headings(pages[k], raw[k], nb, raw_rep6)
                            pages[k] = dedupe_page(pages[k])
                    move_trailing_headings(pages, frozen)              # 頁尾的標題：跟下一頁的內文放在一起
                    write_json(pf, pages)
                update_book(bid, parse={'status': 'running', 'next': j['to'], 'total': total, 'rev': int(time.time() * 1000)},
                            hasText=True if got else b.get('hasText'))
        p.wait()
    finally:
        PARSE_PROC.pop(bid, None); elog.close()
    if p.returncode not in (0, None) and not got:
        try: why = [x for x in open(errf, encoding='utf-8', errors='replace').read().strip().splitlines() if x.strip() and 'Warning' not in x][-1][:200]
        except Exception: why = ''
        update_book(bid, parse={'status': 'error', 'error': 'Docling 解析失敗（代碼 %s）%s' % (p.returncode, '：' + why if why else '')})
        try: blog(bid, '版面解析失敗（代碼 %s）：%s' % (p.returncode, ' | '.join([x for x in open(errf, encoding='utf-8', errors='replace').read().strip().splitlines() if x.strip()][-6:])))
        except Exception: blog(bid, '版面解析失敗（代碼 %s）' % p.returncode)
        queue_proof(bid); return                                                       # 解析失敗：AI 直接看頁面圖讀
    with LOCK:
        pages = read_json(os.path.join(d, 'pages.json')) or []
        write_json(os.path.join(d, 'lost.json'), lost)
        blog(bid, '版面解析完成：%d 頁、%d 張圖表' % (total, sum(1 for pg in pages for x in pg if isinstance(x, dict))))
        threading.Thread(target=lambda: (time.sleep(2), (find_book(load_index(), bid) or {}).get('ai', {}).get('status') == 'done' and auto_cover(bid)), daemon=True).start()   # 圖都有了：AI 判斷完書名的話就找封面
        b = update_book(bid, parse={'status': 'done', 'next': total, 'total': total, 'rev': int(time.time() * 1000)},
                        hasText=sum(len(page_text(pg)) for pg in pages) > 40)
    if b and b.get('noProofOnce'):                                     # 這次重新解析只改排版：不重新校對（不花額度）
        update_book(bid, noProofOnce=False)
    elif b and claude_path() and (read_json(CONFIG, {}) or {}).get('proof', True):
        with LOCK:                                                      # 重新解析過：整本重新校對（兩輪都重來）
            for fn in list(PROOF_FILES.values()) + ['read_ai.json']: write_json(os.path.join(d, fn), {})
        update_book(bid, proof={'status': 'queued', 'done': 0, 'total': total})  # 記下來：App 關掉再開也會接著校對
        PROOFQ.put(bid)                                                 # AI 逐頁對照原書校對
    elif b and b.get('scanned'): QQ.put(bid)                            # 沒有 Claude：至少檢查亂碼頁


def queue_proof(bid):
    """排進 AI 校對（沒文字的頁 AI 直接讀 → Haiku 逐頁 → Sonnet 抽查）。有 Claude 而且設定沒關掉才排"""
    if not claude_path() or not (read_json(CONFIG, {}) or {}).get('proof', True): return False
    b = find_book(load_index(), bid)
    if not b or (b.get('proof') or {}).get('status') in ('running', 'queued'): return False
    update_book(bid, proof={'status': 'queued', 'done': 0, 'total': b.get('pages') or 0}); PROOFQ.put(bid); return True


def start_parse(bid, restart=False):
    b = find_book(load_index(), bid)
    if not b: return None
    if DOCLING['status'] in ('unavailable', 'error'):
        b = update_book(bid, parse={'status': 'skipped', 'error': DOCLING.get('error') or 'Docling 不能用'})
        queue_proof(bid); return find_book(load_index(), bid) or b                  # 解析不了：AI 直接看頁面圖
    nxt = 0 if restart else int((b.get('parse') or {}).get('next') or 0)
    b = update_book(bid, parse={'status': 'queued', 'next': nxt, 'total': b.get('pages') or 0})
    parse_put(bid); return b


# ---------- AI：只在匯入時判斷一次書名、作者、分類、標籤、哪一頁是封面（使用者改過的欄位不蓋掉）----------
AIQ = queue.Queue()


def ai_meta(b, pages, cats):
    sample = ''.join('\n\n[PAGE %d]\n' % (i + 1) + '\n'.join(x for x in pg if is_text(x)) for i, pg in enumerate(pages[:5]))[:6000]
    prompt = ('Below is the beginning of a PDF the user imported (file name: %r), page by page. Identify the book/document. '
              'Reply with ONLY a JSON object: {"title": "...", "author": "... or empty", "category": "...", "tags": ["..", ".."], "coverPage": 0}. '
              'category must be exactly one of %s, or "" if none fits. Meanings: 小說 = fiction / novels; 報導 = news articles, magazine '
              'features, op-eds and other journalism (including science news); 研究 = research papers, academic or scientific studies, reports, '
              'and research-based non-fiction books (psychology, economics, business, science); 傳記 = memoirs, biographies and personal stories; '
              '語言學習 = language-learning, exam or textbook material. tags: up to 3 short topic tags in Traditional Chinese. '
              'coverPage: the page number (1-5) that is the book\'s front cover (little text, mostly title/author), or 0 if none of them is.\n\n%s'
              % (b.get('file') or b['title'], json.dumps(cats, ensure_ascii=False), sample))
    return ai_json(prompt, dict, 180)


def render_cover(bid, page_no):
    """用 Docling 環境裡的 pypdfium2 把某一頁畫成封面圖（Docling 還沒裝好就跳過）"""
    if not os.path.exists(VPY): return False
    d = os.path.join(LIB, bid)
    code = ('import sys,pypdfium2 as P;d=P.PdfDocument(sys.argv[1]);p=d[int(sys.argv[2])-1];'
            's=480/p.get_width();p.render(scale=s).to_pil().convert("RGB").save(sys.argv[3],"JPEG",quality=84)')
    r = child_run([VPY, '-c', code, os.path.join(d, 'book.pdf'), str(page_no), os.path.join(d, 'cover.jpg')], capture_output=True, timeout=120)
    return r.returncode == 0


# ---------- 自動找封面：PDF 第一頁像封面 → PDF 裡的照片 → 網路上的書封（Open Library）→ AI 依主題畫插畫 ----------
COVER_BUSY = set()


def blog(bid, msg):
    """這本書的處理紀錄（解析、AI、校對、封面…）：存在書的資料夾裡（跟著雲端同步，別台電腦卡住也看得到原因）"""
    try:
        f = os.path.join(LIB, bid, 'process.log')
        line = '%s [%s] %s\n' % (time.strftime('%Y-%m-%d %H:%M:%S'), globals().get('DEVICE', '?'), str(msg).replace('\n', ' ')[:600])
        if os.path.exists(f) and os.path.getsize(f) > 200000:                      # 太大：只留後半
            with open(f, encoding='utf-8', errors='replace') as fh: old = fh.read()[-100000:]
            with open(f, 'w', encoding='utf-8') as fh: fh.write(old)
        with open(f, 'a', encoding='utf-8') as fh: fh.write(line)
    except Exception: pass


def _cover_from_figs(bid):
    """書裡（前 3 頁）最像「主圖」的照片當封面：夠大、不是長條圖這種大部分白底的圖表"""
    d = os.path.join(LIB, bid); pages = read_json(os.path.join(d, 'pages.json')) or []
    cands = []
    for pg in pages[:3]:
        for x in pg:
            if isinstance(x, dict) and x.get('src') and x.get('t') != 'table' and not str(x.get('cap') or '').lower().startswith('source'):
                f = os.path.join(d, 'figs', x['src'])
                if os.path.exists(f): cands.append(f)
    if not cands or not os.path.exists(VPY): return False
    code = ('import sys,json\nfrom PIL import Image\nout=[]\n'
            'for f in sys.argv[2:]:\n'
            '  im=Image.open(f).convert("RGB"); w,h=im.size; s=im.resize((48,48))\n'
            '  px=list(s.getdata()); white=sum(1 for r,g,b in px if r>235 and g>235 and b>235)/len(px)\n'
            '  uniq=len(set((r//24,g//24,b//24) for r,g,b in px))\n'
            '  out.append({"f":f,"w":w,"h":h,"white":white,"uniq":uniq})\n'
            'best=max([o for o in out if o["w"]*o["h"]>=300*200 and 0.45<=o["w"]/o["h"]<=2.4 and o["white"]<0.45 and o["uniq"]>=40] or [None], key=lambda o:(o or {}).get("w",0)*(o or {}).get("h",0))\n'
            'if best:\n'
            '  im=Image.open(best["f"]).convert("RGB"); W,H=im.size; t=3/4\n'
            '  if W/H>t: nw=int(H*t); im=im.crop(((W-nw)//2,0,(W-nw)//2+nw,H))\n'
            '  else: nh=int(W/t); im=im.crop((0,max(0,(H-nh)//4),W,max(0,(H-nh)//4)+nh))\n'
            '  im.resize((480,640)).save(sys.argv[1],"JPEG",quality=86)\n'
            'print(json.dumps(bool(best)))')
    r = child_run([VPY, '-c', code, os.path.join(d, 'cover.jpg')] + cands, capture_output=True, text=True, timeout=120)
    return r.returncode == 0 and r.stdout.strip().endswith('true')


def _cover_from_openlibrary(b):
    """真正的書：用書名、作者到 Open Library 找出版的書封（找不到就算了）"""
    q = urllib.parse.urlencode({'title': b.get('title') or '', 'author': b.get('author') or '', 'limit': 3, 'fields': 'cover_i,title'})
    try:
        with urllib.request.urlopen(urllib.request.Request('https://openlibrary.org/search.json?' + q, headers={'User-Agent': 'Readiverse'}), timeout=15) as r:
            docs = json.loads(r.read().decode('utf-8')).get('docs') or []
        cid = next((x['cover_i'] for x in docs if x.get('cover_i')), None)
        if not cid: return False
        with urllib.request.urlopen('https://covers.openlibrary.org/b/id/%s-L.jpg?default=false' % cid, timeout=20) as r:
            data = r.read()
        if len(data) < 5000 or data[:2] != b'\xff\xd8': return False
        with open(os.path.join(LIB, b['id'], 'cover.jpg'), 'wb') as f: f.write(data)
        return True
    except Exception: return False


def _safe_svg(t):
    """AI 畫的 SVG：只留圖形（拿掉 script、事件、外部連結、文字）"""
    m = re.search(r'<svg[\s\S]*?</svg>', t or '')
    if not m: return None
    s_ = m.group(0)
    s_ = re.sub(r'<(script|foreignObject|image|text|a|style)[\s\S]*?</\1>|<(script|image|text|a)\b[^>]*/>', '', s_, flags=re.I)
    s_ = re.sub(r'\son\w+\s*=\s*("[^"]*"|\'[^\']*\')', '', s_, flags=re.I)
    s_ = re.sub(r'(?:xlink:)?href\s*=\s*("(?!#)[^"]*"|\'(?!#)[^\']*\')', '', s_, flags=re.I)
    if 'xmlns=' not in s_[:200]: s_ = s_.replace('<svg', '<svg xmlns="http://www.w3.org/2000/svg"', 1)
    return s_ if len(s_) < 200000 and len(s_) > 200 else None


def _cover_ai_svg(b):
    """AI 依主題畫一張插畫（向量圖，不放文字；書名作者由 App 疊在上面）"""
    prompt = ('Design original cover ARTWORK for this %s as a single SVG image (viewBox="0 0 600 800").\n'
              'Title: %s\nAuthor: %s\nTopics: %s\n'
              'Make a tasteful flat / editorial illustration that evokes the subject (symbolic objects, scenes, landscapes or abstract shapes), '
              'with a harmonious palette of 4-6 colors and a calm area in the top 45%% where the app will print the title. '
              'Rules: NO text, letters or numbers; no logos or brand marks; no real people\'s likenesses; no external images, fonts, scripts or links; '
              'only shapes, paths and gradients. Reply with ONLY the <svg>…</svg> code.'
              % ('news article' if (b.get('pages') or 0) < 30 else 'book', b.get('title') or '', b.get('author') or '', ', '.join(b.get('tags') or []) or b.get('category') or ''))
    r = run_claude(prompt, ai_model('best'), 240)
    svg = _safe_svg(r.stdout or '')
    if not svg: return False
    with open(os.path.join(LIB, b['id'], 'cover.svg'), 'w', encoding='utf-8') as f: f.write(svg)
    return True


def auto_cover(bid, force=False, only=None):
    """沒有封面的書自動找一張。force：使用者在「詳細資料」按的（不管現在有沒有封面）；only='ai' 只畫插畫"""
    with LOCK:
        b = find_book(load_index(), bid)
    if not b or bid in COVER_BUSY: return b
    if not force and (b.get('coverUser') or (b.get('cover') and b.get('coverFmt') != 'svg')): return b
    COVER_BUSY.add(bid)
    try:
        steps = [('ai', lambda: _cover_ai_svg(b))] if only == 'ai' else [
            ('fig', lambda: _cover_from_figs(bid)),
            ('ol', lambda: (b.get('pages') or 0) >= 60 and _cover_from_openlibrary(b)),
            ('ai', lambda: _cover_ai_svg(b))]
        for name, fn in steps:
            try: ok = fn()
            except Exception as e: print('cover', name, e); ok = False; blog(bid, '封面（%s）出錯：%s' % (name, e))
            blog(bid, '封面：%s %s' % ({'fig': 'PDF 裡的照片', 'ol': 'Open Library 書封', 'ai': 'AI 插畫'}[name], '成功' if ok else '沒有'))
            if ok:
                return update_book(bid, cover=True, coverFmt='svg' if name == 'ai' else 'jpg', coverSrc=name, coverV=int(time.time() * 1000),
                                   coverUser=bool(force))
        return b
    finally:
        COVER_BUSY.discard(bid)


def ai_worker():
    while True:
        bid = AIQ.get()
        wait_session()
        try: ai_job(bid)
        except Exception as e:
            update_book(bid, ai={'status': 'error', 'error': str(e)[:300]})


def ai_job(bid):
    with LOCK:
        ix = load_index(); b = find_book(ix, bid)
    if not b: return
    d = os.path.join(LIB, bid)
    pages = read_json(os.path.join(d, 'pages.json')) or []
    update_book(bid, ai={'status': 'running'})
    try: m = ai_meta(b, pages, ix['categories'])
    except RuntimeError as e:
        update_book(bid, ai={'status': 'error', 'error': str(e)[:300]}); blog(bid, 'AI 判斷書名失敗：' + str(e)); return
    blog(bid, 'AI 判斷書名：%s／%s／%s' % (m.get('title'), m.get('author'), m.get('category')))
    with LOCK:
        ix = load_index(); b = find_book(ix, bid)
        if not b: return
        ed = set(b.get('edited') or [])                     # 使用者自己改過的欄位：不蓋掉
        if 'title' not in ed and str(m.get('title') or '').strip(): b['title'] = str(m['title']).strip()[:300]
        if 'author' not in ed and str(m.get('author') or '').strip(): b['author'] = str(m['author']).strip()[:200]
        if 'category' not in ed and m.get('category') in ix['categories']: b['category'] = m['category']
        if 'tags' not in ed and isinstance(m.get('tags'), list): b['tags'] = [str(t).strip()[:40] for t in m['tags'][:3] if str(t).strip()]
        cp = m.get('coverPage'); cover_job = isinstance(cp, int) and 1 <= cp <= min(5, len(pages)) and not b.get('coverUser')
        if cover_job and len(page_text(pages[cp - 1])) >= 300: cover_job = False         # 整頁都是字（目錄、版權頁）不是封面：用設計好的封面
        b['ai'] = {'status': 'done'}; save_index(ix)
    if cover_job:
        DOCLING_READY.wait(900)
        if render_cover(bid, cp): update_book(bid, cover=True, coverFmt='jpg', coverV=int(time.time() * 1000))
    b2 = find_book(load_index(), bid) or {}
    if not b2.get('cover') and (b2.get('parse') or {}).get('status') in ('done', 'error'):   # 解析好了（圖都在了）還沒有封面：自動找
        threading.Thread(target=auto_cover, args=(bid,), daemon=True).start()


def paper_front(bid):
    """論文的第一頁（標題、作者、Abstract）：AI 看頁面圖排回正確順序，Abstract、Background、Methods… 每個標題獨立一段。
    每本只做一次；第一頁畫過螢光筆、寫過筆記、翻譯過就不動。有改就回傳 True"""
    d = os.path.join(LIB, bid); b = find_book(load_index(), bid) or {}
    if b.get('paperFront'): return False
    with LOCK: pages = read_json(os.path.join(d, 'pages.json')) or []
    if not pages or not looks_paper(pages) or 0 in used_pages(read_json(os.path.join(d, 'state.json'), {})):
        if pages: update_book(bid, paperFront=True)
        return False
    ok = False
    try:
        ref = page_ref(bid, 0, render_pages(bid, [1]))
        new = ai_clean_page(pages[0], ref)
        with LOCK:
            pages = read_json(os.path.join(d, 'pages.json')) or []
            if pages and new and 0 not in used_pages(read_json(os.path.join(d, 'state.json'), {})): pages[0] = new; save_pages(d, pages); ok = True
        blog(bid, '論文第一頁整理好了（Abstract 等標題分開）')
    except RuntimeError as e:
        blog(bid, '論文第一頁整理失敗：' + str(e)[:200])
        if re.search(r'登入|login|找不到 Claude', str(e)): return False       # 沒登入：下次再試
    except Exception as e: blog(bid, '論文第一頁整理失敗：' + str(e)[:200])
    update_book(bid, paperFront=True)
    return ok


def paper_front_worker():
    """書庫裡已經有的論文：背景慢慢把第一頁整理好（每本一次）"""
    time.sleep(90)
    while True:
        wait_session()
        try:
            todo = [b['id'] for b in load_index().get('books', []) if not b.get('paperFront') and not b.get('importing') and (b.get('proof') or {}).get('status') in ('done', None)
                    and (b.get('parse') or {}).get('status') not in ('running', 'queued')]
            for bid in todo:
                wait_session(); paper_front(bid); time.sleep(5)
        except Exception as e: print('paper_front_worker', e)
        time.sleep(600)


def looks_paper(pages):
    """像不像研究論文：前兩頁有 Abstract（或 IMPORTANCE、OBJECTIVE 這種結構化摘要的標題）、doi、Keywords…"""
    T = [x.strip() for pg in pages[:2] for x in pg if is_text(x)]
    sc = 0
    if any(re.match(r'(?i)^(abstract|a\s?bs\s?tr\s?ac\s?t|summary)\b', t) for t in T): sc += 2
    if sum(1 for t in T if re.match(r'^(IMPORTANCE|OBJECTIVES?|BACKGROUND|METHODS|RESULTS|CONCLUSIONS?|OBSERVATIONS|DESIGN|FINDINGS|AIMS?)\b', t)) >= 2: sc += 2
    if any(re.search(r'(?i)\bdoi[:.\s]*10\.\d|doi\.org/10\.', t) for t in T): sc += 1
    if any(re.match(r'(?i)^(keywords?|key words)\b', t) for t in T): sc += 1
    sc += min(2, sum(1 for t in T if re.match(r'^(Aims?|Background|Objectives?|Purpose|Methods|Results|Conclusions?|Findings)[:.]?\s+[A-Z]', t) and len(t) > 60))
    if any(re.match(r'(?i)^(introduction|methods|results|discussion|summary)$', t) for t in T): sc += 1
    if any(re.search(r'(?i)\breceived\b.{0,40}\b(accepted|revised)\b', t) for t in T): sc += 1
    return sc >= 3 and len(pages) <= 250


def ai_clean_page(pg, ref=None):
    """用 AI 整理一頁：圖表之間的每一段文字各自整理，圖表留在原位。
    ref：這一頁的頁面圖（page_ref 的結果）。有圖就請 AI 看圖排回正確的閱讀順序（論文的雙欄、側欄），
    論文的 Abstract、Background、Methods… 每個標題都要獨立一段、放在它自己的內文前面"""
    segs, cur = [], []
    for x in pg:
        if is_text(x): cur.append(x)
        else: segs.append(cur); segs.append(x); cur = []
    segs.append(cur)
    chunk = {str(i): s for i, s in enumerate(segs) if isinstance(s, list) and s}
    if not chunk: return pg
    prompt = ('These are paragraphs extracted from one page of a PDF book (JSON: key -> list of paragraphs; keys are separate text '
              'blocks around figures). The extraction may have broken paragraphs in the wrong places, hyphenated line-break words, '
              'running headers/footers, page numbers, OCR noise and stray figure labels. Return the cleaned list of paragraphs for each key: '
              'merge pieces that belong to one paragraph, split ones that were wrongly joined, rejoin hyphenated words, keep headings as '
              'their own paragraphs, remove headers/footers/page numbers/noise. Fix obvious OCR errors (e.g. "Ta king" -> "Taking"), but do '
              'NOT translate, summarize or reword anything else. '
              'If this is a research paper: every section label (Abstract, Background, Aims, Methods, Results, Conclusions, Keywords, '
              'IMPORTANCE, OBSERVATIONS, CONCLUSIONS AND RELEVANCE, etc.) must be its own paragraph placed directly before the text it labels — '
              'never glued to the start of a paragraph, and never several labels stacked together before their texts. '
              'Text from side columns or margins (affiliations, reprint addresses, copyright, download notices) that got mixed into body '
              'paragraphs must be pulled out into its own paragraphs at the end of that key, so the body reads continuously. '
              '%sReply with ONLY a JSON object with the same keys.\n\n%s'
              % (('Look at the page image %s first and use it to put everything in the correct reading order (columns, boxes). ' % ref[0]) if ref else '',
                 json.dumps(chunk, ensure_ascii=False)))
    if ref:
        r = run_claude(prompt, ai_model('best'), 420, ('--allowedTools', 'Read', '--add-dir', ref[1]))
        m = re.search(r'\{[\s\S]*\}', r.stdout or '')
        try: res = json.loads(m.group(0)) if r.returncode == 0 and m else None
        except ValueError: res = None
        if not isinstance(res, dict): res = ai_json(prompt.replace('Look at the page image %s first and use it to put everything in the correct reading order (columns, boxes). ' % ref[0], ''), dict, 420, kind='best')
    else: res = ai_json(prompt, dict, 420, kind='best')
    out = []
    for i, s in enumerate(segs):
        if not isinstance(s, list): out.append(s); continue
        v = res.get(str(i))
        if isinstance(v, list):
            v = [re.sub(r'\s+', ' ', str(x)).strip() for x in v if str(x).strip()]
            if len(re.sub(r'\s', '', ''.join(v))) >= len(re.sub(r'\s', '', ''.join(s))) * 0.6: s = v      # 少太多字：不信任
        out.extend(s)
    return out


class H(BaseHTTPRequestHandler):
    server_version = 'Readiverse/1.0'

    def log_message(self, fmt, *a): pass

    # --- 回應 ---
    def send(self, code, body=b'', ctype='application/json; charset=utf-8'):
        if isinstance(body, (dict, list)): body = json.dumps(body, ensure_ascii=False).encode()
        elif isinstance(body, str): body = body.encode()
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        if self.command != 'HEAD': self.wfile.write(body)

    def err(self, code, msg): self.send(code, {'error': msg})

    def body_bytes(self):
        n = int(self.headers.get('Content-Length') or 0)
        return self.rfile.read(n) if n else b''

    def body_json(self):
        try: return json.loads(self.body_bytes() or b'{}')
        except Exception: return {}

    def send_file(self, p, ctype):
        if not os.path.isfile(p): return self.err(404, 'not found')
        with open(p, 'rb') as f: data = f.read()
        self.send(200, data, ctype)

    # --- 路由 ---
    def route(self):
        u = urlparse(self.path); path = unquote(u.path); qs = parse_qs(u.query)
        parts = [x for x in path.split('/') if x]
        m = self.command
        try:
            if m == 'GET' and path in ('/', '/index.html'):
                return self.send_file(os.path.join(STATIC, 'index.html'), 'text/html; charset=utf-8')
            if m == 'GET' and parts[:1] == ['static'] and len(parts) == 2 and re.match(r'^[\w.\-]+$', parts[1]):
                ext = parts[1].rsplit('.', 1)[-1]
                ct = {'js': 'text/javascript', 'css': 'text/css', 'pdf': 'application/pdf', 'svg': 'image/svg+xml', 'png': 'image/png'}.get(ext, 'application/octet-stream')
                return self.send_file(os.path.join(STATIC, parts[1]), ct)
            if parts[:1] == ['books'] and len(parts) == 4 and parts[2] == 'figs' and m == 'GET' and re.match(r'^[\w.\-]+\.png$', parts[3]):
                return self.send_file(os.path.join(book_dir(parts[1]), 'figs', parts[3]), 'image/png')
            if parts[:1] == ['books'] and len(parts) == 3 and m == 'GET':
                fn = parts[2]
                if fn not in ('book.pdf', 'cover.jpg', 'cover.svg'): return self.err(404, 'not found')
                return self.send_file(os.path.join(book_dir(parts[1]), fn), 'application/pdf' if fn.endswith('pdf') else 'image/svg+xml' if fn.endswith('svg') else 'image/jpeg')
            if parts[:1] != ['api']: return self.err(404, 'not found')
            return self.api(m, parts[1:], qs)
        except ValueError as e: return self.err(400, str(e))
        except Exception as e:
            import traceback; traceback.print_exc()
            return self.err(500, str(e))

    def api(self, m, p, qs):
        if p == ['render-jobs'] and m == 'GET':        # App 畫面每幾秒來拿：要幫忙畫的頁面圖、要裁的圖
            with CJ_LOCK:
                return self.send(200, {k: {'pages': sorted(v['pages']), 'crops': [dict(c, name=n) for n, c in v['crops'].items()]} for k, v in CLIENT_JOBS.items()})
        if p == ['rev'] and m == 'GET':                 # 書庫有沒有變（書、單字、句子、筆記）：首頁每幾秒問一次，有變才重畫
            r = 0
            for fn in ('_index.json', '_單字收藏.json', '_句子收藏.json'):
                try: r = max(r, os.path.getmtime(os.path.join(LIB, fn)))
                except OSError: pass
            return self.send(200, {'rev': r})
        if p == ['library'] and m == 'GET':
            with LOCK: return self.send(200, lib_view(load_index()))
        # ---------- 字典、單字收藏、句子收藏 ----------
        if p == ['meaning'] and m == 'GET':
            return self.send(200, rv_dict.lookup((qs.get('w') or [''])[0]))
        if p == ['colloc'] and m == 'GET':             # 搭配詞
            try: return self.send(200, rv_dict.colloc((qs.get('w') or [''])[0], (qs.get('ctx') or [''])[0], force=(qs.get('force') or [''])[0] == '1'))
            except Exception as e: return self.err(502, str(e) or '整理搭配詞失敗')
        if p == ['explain'] and m == 'POST':
            j = self.body_json()
            try: return self.send(200, rv_dict.explain(str(j.get('w') or '')[:80], str(j.get('ctx') or '')))
            except RuntimeError as e: return self.err(502, str(e))
        if p == ['examples'] and m == 'GET':
            try: return self.send(200, {'ex': rv_dict.ai_examples((qs.get('w') or [''])[0][:80])})
            except RuntimeError as e: return self.err(502, str(e))
        if p == ['vocab'] and m == 'GET':
            return self.send(200, rv_dict.vocab_marks())
        if p[:1] == ['vocab'] and len(p) == 2 and m == 'POST':
            j = self.body_json(); act = p[1]
            if act == 'add':
                try: return self.send(200, rv_dict.vocab_add(j.get('w', ''), j.get('ctx', ''), j.get('title', ''), j.get('book', ''), j.get('page')))
                except ValueError as e: return self.err(400, str(e))
            k = rv_dict.wkey(j.get('k', ''))
            if act == 'del': rv_dict.vocab_del(k); return self.send(200, {'ok': True})
            if act == 'review':
                v = next((x for x in rv_dict.vocab() if x['k'] == k), None)
                if not v: return self.err(404, '沒有這個字')
                return self.send(200, rv_dict.vocab_update(k, forgot=(v.get('forgot') or 0) + 1, forgotT=int(time.time() * 1000)))
            if act == 'note': return self.send(200, rv_dict.vocab_update(k, note=str(j.get('note') or '')[:2000]) or {})
            if act == 'forms':                                 # 詞性變化（舊的字第一次打開單字頁才補）
                try: return self.send(200, {'forms': rv_dict.vocab_forms(k, force=bool(j.get('force')), w=str(j.get('w') or '')[:80])})
                except ValueError as e: return self.err(404, str(e))
                except RuntimeError as e: return self.err(502, str(e))
            if act == 'syn':                                   # 同義詞（舊的字第一次打開單字卡才補）
                try: return self.send(200, {'syn': rv_dict.vocab_syn(k, force=bool(j.get('force')), w=str(j.get('w') or '')[:80], ctx=str(j.get('ctx') or '')[:600])})
                except ValueError as e: return self.err(404, str(e))
                except RuntimeError as e: return self.err(502, str(e))
            if act == 'quiz':                                  # 測驗：記下考過幾次；不知道的「忘記」+1（跟加入複習一樣）
                v = next((x for x in rv_dict.vocab() if x['k'] == k), None)
                if not v: return self.err(404, '沒有這個字')
                kw = {'quizT': int(time.time() * 1000), 'quizN': (v.get('quizN') or 0) + 1}
                if not j.get('ok'): kw.update(forgot=(v.get('forgot') or 0) + 1, forgotT=kw['quizT'])
                quiz_log('v', v.get('w'), j.get('ok'), '片語' if ' ' in (v.get('w') or '') else '單字')
                return self.send(200, rv_dict.vocab_update(k, **kw))
        if p == ['phrases'] and m == 'GET':
            return self.send(200, rv_dict.phrases())
        if p[:1] == ['phrase'] and len(p) == 2 and m == 'POST':
            j = self.body_json(); act = p[1]
            if act == 'add':
                try: return self.send(200, rv_dict.phrase_add(j.get('text', ''), j.get('ctx', ''), j.get('title', ''), j.get('book', ''), j.get('page')))
                except ValueError as e: return self.err(400, str(e))
            if act == 'del': rv_dict.phrase_del(j.get('id')); return self.send(200, {'ok': True})
            if act == 'retry': rv_dict.phrase_retry(j.get('id')); return self.send(200, {'ok': True})
            if act == 'alts':                                  # 舊的句子收藏沒有「也可以說」：第一次打開才補
                x = next((y for y in rv_dict.phrases() if y.get('id') == j.get('id')), None)
                if not x: return self.err(404, '沒有這句')
                if len(x.get('alts') or []) >= 4 and x.get('para') is not None and not j.get('force'): return self.send(200, x)
                try: r = paraphrase(x.get('ctx') or x.get('text') or '', x.get('key') or x.get('text') or '', 'saved phrase')
                except ValueError as e: return self.err(400, str(e))
                except RuntimeError as e: return self.err(502, str(e))
                A, seen = [], set()                            # 原本的「也可以說」＋新找到的，合起來最多 6 個
                for a in (x.get('alts') or []) + r['alts']:
                    k = re.sub(r'[^a-z ]', '', a.get('en', '').lower()).strip()
                    if k and k not in seen and k != re.sub(r'[^a-z ]', '', (x.get('key') or '').lower()).strip(): seen.add(k); A.append(a)
                return self.send(200, rv_dict._phr_update(x['id'], alts=A[:6], para=r['sent']) or {})
            if act == 'quiz':
                x = next((y for y in rv_dict.phrases() if y.get('id') == j.get('id')), None)
                if not x: return self.err(404, '沒有這句')
                kw = {'quizT': int(time.time() * 1000), 'quizN': (x.get('quizN') or 0) + 1}
                if not j.get('ok'): kw.update(forgot=(x.get('forgot') or 0) + 1, forgotT=kw['quizT'])
                quiz_log('p', x.get('key') or x.get('text'), j.get('ok'), {'phrasal': '片語動詞', 'idiom': '慣用語'}.get(x.get('ptype'), '句型'))
                return self.send(200, rv_dict._phr_update(x['id'], **kw) or {})
        if p == ['ielts-import'] and m == 'GET':
            return self.send(200, rv_dict.ielts_info())
        if p == ['ielts-import'] and m == 'POST':
            try: return self.send(200, rv_dict.ielts_import())
            except ValueError as e: return self.err(404, str(e))
        if p == ['update'] and m == 'GET':
            if upd_can() and not UPD['stage']: upd_check(force=(qs.get('force') or [''])[0] == '1')
            return self.send(200, upd_info())
        if p == ['update'] and m == 'POST':
            with UPD_LOCK:
                if not upd_can(): return self.err(400, '只有下載安裝的 Readiverse 可以自動更新')
                if UPD['stage'] and time.time() - UPD.get('ts', 0) > 90: UPD['stage'] = ''      # 上一次卡住了：重來
                if not UPD['stage']:
                    upd_check(force=True)
                    if not upd_info()['available']: return self.send(200, upd_info())
                    UPD.update(stage='download', ts=time.time())
                    threading.Thread(target=upd_run, daemon=True).start()
            return self.send(200, upd_info())
        if p == ['caps'] and m == 'GET':
            return self.send(200, {'docling': DOCLING, 'claude': bool(claude_path()), 'proof': (read_json(CONFIG, {}) or {}).get('proof', True), 'models': AI_MODELS, 'aiModels': {k: ai_model(k) for k in AI_DEFAULT}})
        if p == ['ai', 'auth'] and m == 'GET':
            return self.send(200, ai_auth())
        if p == ['ai', 'login'] and m == 'POST':
            return self.send(200, login_start())
        if p == ['ai', 'login'] and m == 'GET':
            return self.send(200, login_state())
        if p == ['ai', 'login', 'code'] and m == 'POST':
            return self.send(200, login_code(self.body_json().get('code', '')))
        if p == ['ai', 'login', 'cancel'] and m == 'POST':
            login_stop(); LOGIN['state'] = ''; return self.send(200, login_state())
        if p == ['ai', 'test'] and m == 'POST':
            return self.send(200, ai_test())
        if p == ['ai', 'proof'] and m == 'PUT':      # 匯入後要不要 AI 校對
            cfg = read_json(CONFIG, {}) or {}; cfg['proof'] = bool(self.body_json().get('on')); write_json(CONFIG, cfg)
            return self.send(200, {'proof': cfg['proof']})
        if p == ['ai', 'models'] and m == 'PUT':
            j = self.body_json(); cfg = read_json(CONFIG, {}) or {}
            cfg['aiModels'] = {k: j[k] for k in AI_DEFAULT if j.get(k) in [x[0] for x in AI_MODELS]}
            write_json(CONFIG, cfg)
            return self.send(200, {k: ai_model(k) for k in AI_DEFAULT})
        if p == ['docling'] and m == 'POST':          # 重新試著安裝 Docling
            if DOCLING['status'] not in ('installing', 'ready'): threading.Thread(target=docling_setup, daemon=True).start()
            return self.send(200, {'docling': DOCLING})
        if p == ['storage'] and m == 'GET':
            return self.send(200, storage_options())
        if p == ['storage'] and m == 'POST':
            target = str(self.body_json().get('path') or '')
            if target not in [o['path'] for o in storage_options()]: return self.err(400, '不能放在這裡')
            try: move_library(target)
            except OSError as e: return self.err(500, '搬移失敗：%s' % e)
            return self.send(200, lib_view(load_index()))
        if p == ['categories'] and m == 'PUT':
            j = self.body_json()
            cats = list(dict.fromkeys(str(c).strip()[:40] for c in (j.get('categories') or []) if str(c).strip()))
            ren = j.get('rename') or {}
            with LOCK:
                ix = load_index(); old = set(ix['categories']); ix['categories'] = cats
                for b in ix['books']:
                    c = b.get('category')
                    if c in ren and ren[c] in cats: b['category'] = ren[c]          # 分類改名：書跟著走
                    elif c and c in old and c not in cats: b['category'] = ''       # 刪掉的分類：書改成未分類
                save_index(ix)
                return self.send(200, lib_view(ix))
        if p == ['profile'] and m == 'PUT':
            j = self.body_json()
            with LOCK:
                ix = load_index(); ix['profile'] = {'name': str(j.get('name') or '').strip()[:40]}
                save_index(ix)
            return self.send(200, ix['profile'])
        if p == ['session'] and m == 'GET':             # 開機檢查：這台能不能用這個書庫
            return self.send(200, session_info())
        if p == ['session'] and m == 'POST':            # 重新檢查／強制在這台用
            j = self.body_json()
            if j.get('quit'): session_release(); threading.Timer(0.5, lambda: os._exit(0)).start(); return self.send(200, {'ok': True})
            return self.send(200, session_check(force=bool(j.get('force'))))
        if p == ['gquiz', 'log'] and m == 'POST':      # 文法測驗：記下每一題的對錯
            j = self.body_json(); return self.send(200, gquiz_log(j.get('items') or [], j.get('book', ''), j.get('page')))
        if p == ['gquiz', 'stats'] and m == 'GET':
            return self.send(200, {'log': (read_json(GQF(), {}) or {}).get('log') or [], 'qlog': (read_json(QLF(), {}) or {}).get('log') or []})
        if p == ['gquiz', 'pool'] and m == 'GET':
            return self.send(200, {'paras': gquiz_pool((qs.get('cats') or [''])[0].split(','))})
        if p == ['notes'] and m == 'GET':               # 首頁「我的筆記」
            return self.send(200, all_notes())
        if p == ['paraphrase'] and m == 'POST':        # 換句話說（文法卡、句子卡）
            j = self.body_json()
            try: return self.send(200, paraphrase(j.get('text', ''), j.get('focus', ''), j.get('kind', '')))
            except ValueError as e: return self.err(400, str(e))
            except RuntimeError as e: return self.err(502, str(e))
        if p == ['tri', 'guess'] and m == 'POST':      # 三讀第一遍：對答案
            try: return self.send(200, tri_guess(self.body_json().get('items')))
            except ValueError as e: return self.err(400, str(e))
            except RuntimeError as e: return self.err(502, str(e))
        if p == ['tri', 'warm'] and m == 'POST':       # 三讀第一遍送出：背景先查好每個字的小視窗（不等它）
            return self.send(200, {'n': rv_dict.warm_cards(self.body_json().get('items'))})
        if p == ['tri', 'compare'] and m == 'POST':    # 三讀第二遍：比對你寫的中文
            j = self.body_json()
            try: return self.send(200, tri_compare(j.get('items')))
            except ValueError as e: return self.err(400, str(e))
            except RuntimeError as e: return self.err(502, str(e))
        if p == ['ask'] and m == 'POST':                # 選取文字問 AI
            try: return self.send(200, ask_ai(self.body_json()))
            except ValueError as e: return self.err(400, str(e))
            except RuntimeError as e: return self.err(500, str(e))
        if p == ['upload'] and m == 'POST':
            data = self.body_bytes()
            if not data.startswith(b'%PDF'): return self.err(400, '這不是 PDF 檔')
            name = os.path.basename((qs.get('name') or ['未命名'])[0])
            title = re.sub(r'\.pdf$', '', name, flags=re.I).strip() or '未命名'
            sha = hashlib.sha256(data).hexdigest()
            if (qs.get('force') or [''])[0] != '1':
                with LOCK:
                    ix = load_index(); kind, dup = find_dup(ix, sha, len(data), [name, title])
                    if dup and kind == 'same' and any(not x.get('sha') for x in ix['books']): save_index(ix)   # 順手存下剛算的雜湊
                if dup:
                    return self.send(409, {'error': '書庫裡已經有《%s》' % dup.get('title'), 'dup': {'kind': kind, 'id': dup['id'], 'title': dup.get('title'), 'author': dup.get('author') or ''}})
            bid = uuid.uuid4().hex[:12]
            d = book_dir(bid); os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, 'book.pdf'), 'wb') as f: f.write(data)
            meta = {'id': bid, 'title': title, 'autoTitle': title, 'file': name, 'author': '', 'category': (qs.get('category') or [''])[0][:40], 'tags': [],
                    'status': 'unread', 'added': int(time.time() * 1000), 'opened': 0, 'pages': 0, 'lastPage': 0,
                    'favorite': False, 'hasText': True, 'size': len(data), 'sha': sha, 'notes': 0, 'marks': 0, 'cover': False,
                    'importing': int(time.time() * 1000)}          # 還在抽每一頁的文字；文字上傳好就拿掉
            with LOCK:
                ix = load_index(); ix['books'].insert(0, meta); save_index(ix)
            return self.send(200, meta)
        if len(p) >= 2 and p[0] == 'books':
            bid = p[1]; d = book_dir(bid); sub = p[2] if len(p) > 2 else ''
            with LOCK:
                ix = load_index(); b = find_book(ix, bid)
            if not b: return self.err(404, '找不到這本書')
            if sub == '' and m == 'GET':
                try: split_glued_title(b, d)
                except Exception as e: print('split_glued_title', e)
                return self.send(200, {'meta': b, 'pages': read_json(os.path.join(d, 'pages.json'), None),
                                       'state': read_json(os.path.join(d, 'state.json'), {}) or {}})
            if sub == 'pages' and m == 'GET':
                return self.send(200, {'meta': b, 'pages': read_json(os.path.join(d, 'pages.json'), None)})
            if sub == '' and m == 'PATCH':
                body = self.body_json(); upd = clean_meta(body)
                with LOCK:
                    ix = load_index(); b = find_book(ix, bid)
                    if body.get('byUser'):                  # 使用者在「詳細資料」改過的欄位：AI 之後不再蓋掉
                        ed = set(b.get('edited') or [])
                        for k in ('title', 'author', 'category', 'tags'):
                            if k in upd and upd[k] != b.get(k): ed.add(k)
                        b['edited'] = sorted(ed)
                    if 'lastPage' in upd: b['opened'] = int(time.time() * 1000)
                    if upd.get('lastPage') and b.get('status') == 'unread' and 'status' not in upd: upd['status'] = 'reading'
                    b.update(upd); save_index(ix)
                return self.send(200, b)
            if sub == '' and m == 'DELETE':
                pr = PARSE_PROC.get(bid)
                if pr:
                    try: pr.kill()
                    except Exception: pass
                with LOCK:
                    ix = load_index(); ix['books'] = [x for x in ix['books'] if x['id'] != bid]; save_index(ix)
                    shutil.rmtree(d, ignore_errors=True)
                return self.send(200, {'ok': True})
            if sub == 'pages' and m == 'PUT':
                pages = self.body_json().get('pages')
                if not isinstance(pages, list): return self.err(400, 'pages 格式不對')
                pages = [[str(x) for x in pg] if isinstance(pg, list) else [] for pg in pages]
                write_json(os.path.join(d, 'pages_raw.json'), pages)
                pages = clean_pages(pages)
                save_pages(d, pages)
                b = update_book(bid, pages=len(pages), hasText=sum(len(page_text(pg)) for pg in pages) > 40, importing=0)
                return self.send(200, b)
            if sub == 'parse' and m == 'POST':       # 用 Docling 解析（匯入後自動叫；「詳細資料」可以重新解析）
                if (b.get('parse') or {}).get('status') in ('running', 'queued') and not self.body_json().get('restart'): return self.send(200, b)
                return self.send(200, start_parse(bid, restart=True))
            if sub == 'ai' and m == 'POST':          # AI 判斷書名、作者、分類、標籤、封面
                if (b.get('ai') or {}).get('status') in ('running', 'queued'): return self.send(200, b)
                if not b.get('hasText'): return self.err(400, '這本 PDF 抽不出文字，AI 沒辦法判斷')
                b = update_book(bid, ai={'status': 'queued'}); AIQ.put(bid)
                return self.send(200, b)
            if sub == 'proof' and m == 'POST':       # 重新校對整本
                if self.body_json().get('restart'):
                    for fn in list(PROOF_FILES.values()) + ['read_ai.json']: write_json(os.path.join(d, fn), {})
                b = update_book(bid, proof={'status': 'queued', 'done': 0, 'total': b.get('pages') or 0}); PROOFQ.put(bid)
                return self.send(200, b)
            if sub == 'ai-page' and m == 'POST':     # 用 AI 整理某一頁
                pno = int(self.body_json().get('page') or 0)
                with LOCK:
                    pages = read_json(os.path.join(d, 'pages.json')) or []
                    if not (0 <= pno < len(pages)): return self.err(400, '沒有這一頁')
                    if pno in used_pages(read_json(os.path.join(d, 'state.json'), {})): return self.err(409, '這一頁已經有螢光筆、筆記或翻譯，整理後位置會跑掉')
                    pg = pages[pno]
                ref = None
                try: ref = page_ref(bid, pno, render_pages(bid, [pno + 1]))
                except Exception: ref = None
                try: new = ai_clean_page(pg, ref)
                except RuntimeError as e: return self.err(502, str(e))
                with LOCK:
                    pages = read_json(os.path.join(d, 'pages.json')) or []
                    if pno in used_pages(read_json(os.path.join(d, 'state.json'), {})): return self.err(409, '這一頁剛剛加了標記，沒有套用')
                    pages[pno] = new; save_pages(d, pages)
                    bb = [i for i in (b.get('ocrBad') or []) if i != pno or garble(new)[0] > QUALITY_THR]
                    update_book(bid, ocrBad=bb)
                return self.send(200, {'page': new, 'ocrBad': bb})
            if sub == 'cover' and m == 'PUT':
                data = self.body_bytes()
                if data[:2] != b'\xff\xd8': return self.err(400, '封面要是 JPEG')
                with open(os.path.join(d, 'cover.jpg'), 'wb') as f: f.write(data)
                return self.send(200, update_book(bid, cover=True, coverFmt='jpg', coverSrc='user' if qs.get('user') else 'page', coverV=int(time.time() * 1000), coverUser=bool(qs.get('user'))))
            if sub == 'pageimg' and m == 'PUT':            # App 用 pdf.js 畫好的頁面圖（給 AI 看）
                data = self.body_bytes(); n = int((qs.get('n') or ['0'])[0])
                if data[:2] != b'\xff\xd8' or n < 1: return self.err(400, '要是 JPEG')
                out = os.path.join(HOME_DIR, 'proof', bid); os.makedirs(out, exist_ok=True)
                with open(os.path.join(out, 'p%d.jpg' % n), 'wb') as f: f.write(data)
                return self.send(200, {'ok': True})
            if sub == 'figcrop' and m == 'PUT':            # App 裁好的圖表
                data = self.body_bytes(); name = os.path.basename((qs.get('name') or [''])[0])
                if data[:8] != b'\x89PNG\r\n\x1a\n' or not re.match(r'^[\w.\-]+\.png$', name): return self.err(400, '要是 PNG')
                os.makedirs(os.path.join(d, 'figs'), exist_ok=True)
                with open(os.path.join(d, 'figs', name), 'wb') as f: f.write(data)
                return self.send(200, {'ok': True})
            if sub == 'log' and m == 'GET':                # 這本書的處理紀錄（最後 200 行）
                try:
                    with open(os.path.join(d, 'process.log'), encoding='utf-8', errors='replace') as fh: lines = fh.read().splitlines()[-200:]
                except OSError: lines = []
                return self.send(200, {'lines': lines})
            if sub == 'cover-auto' and m == 'POST':        # 「詳細資料」：自動找封面（PDF 的照片 → 網路書封 → AI 插畫）／只要 AI 插畫
                body = self.body_json(); only = 'ai' if body.get('ai') else None
                blog(bid, '手動要求重新找封面' + ('（AI 插畫）' if only else ''))
                b2 = auto_cover(bid, force=True, only=only)
                if not b2 or b2.get('coverV') == b.get('coverV'): return self.err(502, '找不到合適的封面' + ('：AI 插畫失敗，再試一次' if only else ''))
                return self.send(200, b2)
            if sub == 'cover' and m == 'DELETE':           # 不用圖片，改用設計好的封面（書名＋作者）
                for fn in ('cover.jpg', 'cover.svg'):
                    try: os.remove(os.path.join(d, fn))
                    except OSError: pass
                return self.send(200, update_book(bid, cover=False, coverFmt=None, coverSrc=None, coverV=int(time.time() * 1000), coverUser=True))
            if sub == 'state' and m == 'PUT':
                st = self.body_json()
                if not isinstance(st, dict): return self.err(400, 'state 格式不對')
                notes = sum(1 for n in (st.get('notes') or {}).values() if str((n or {}).get('text') or '').strip()) \
                    + sum(1 for t in (st.get('pageNotes') or {}).values() if str(t or '').strip())\
                    + sum(1 for t in (st.get('paraNotes') or {}).values() if str(t or '').strip())
                marks = sum(len(v) for v in (st.get('marks') or {}).values() if isinstance(v, list))
                with LOCK:
                    write_json(os.path.join(d, 'state.json'), st)
                    update_book(bid, notes=notes, marks=marks)
                return self.send(200, {'ok': True, 'notes': notes, 'marks': marks})
            if sub == 'grammar-cached' and m == 'GET':    # 只拿存好的（不會叫 AI）
                g = (read_json(os.path.join(d, 'grammar.json'), {}) or {}).get((qs.get('page') or ['-1'])[0]) or {}
                return self.send(200, {'paras': g.get('paras') if (g.get('v') or 0) >= 3 else None})
            if sub == 'grammar' and m == 'POST':       # 文法模式：這一頁每句的 S／V／O、子句、詞性和解釋
                try: return self.send(200, {'paras': grammar_page(bid, int(self.body_json().get('page', -1)))})
                except ValueError as e: return self.err(400, str(e))
                except RuntimeError as e: return self.err(502, str(e))
            if sub == 'zh-align' and m == 'POST':      # 英文畫的螢光筆 → 中文翻譯裡對應的那幾個字
                items = [x for x in (self.body_json().get('items') or []) if isinstance(x, dict)][:40]
                if not items: return self.send(200, {'zh': []})
                try: return self.send(200, {'zh': zh_align(items)})
                except RuntimeError as e: return self.err(502, str(e))
            if sub == 'translate' and m == 'POST':
                j = self.body_json(); paras = [str(x) for x in (j.get('paras') or []) if isinstance(x, str)]
                if not paras: return self.err(400, '這一頁沒有文字')
                try: zh = translate(paras, str(j.get('before') or '')[:600], str(j.get('after') or '')[:600])
                except RuntimeError as e: return self.err(502, str(e).replace('AI 失敗', '翻譯失敗'))
                return self.send(200, {'zh': zh})
        return self.err(404, 'not found')

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = route

# ---------- 版本與自動更新（跟雅思練習室一樣；只有下載的 exe / app 版會自動更新）----------
UPD_REPO = 'sleepersusu/readiverse'
EXE = os.environ.get('READIVERSE_EXE', '')          # 打包版由 app.py 設定：執行檔路徑


def _read_ver():
    for d in (ROOT, os.path.dirname(EXE) if EXE else ''):
        try:
            with open(os.path.join(d, 'VERSION'), encoding='utf-8-sig') as f: return f.read().strip()
        except Exception: pass
    return ''


VERSION = _read_ver()                                # 例如 v0.2.0；自己電腦打包的是 v0.2.0-dev（不自動更新）
UPD = {'stage': '', 'got': 0, 'total': 0, 'error': '', 'checked': 0, 'latest': '', 'asset': '', 'size': 0, 'notes': [], 'ts': 0}
UPD_LOCK = threading.Lock()


def _vt(v):
    try: return tuple(int(x) for x in str(v).lstrip('vV').split('.'))
    except Exception: return None


def _upd_asset():
    if WIN: return 'Readiverse-Setup.exe'            # Windows：下載安裝程式，安靜模式安裝
    if sys.platform == 'darwin': return 'Readiverse-mac.zip'
    return ''


def _mac_app():
    p = os.path.abspath(EXE)
    for _ in range(3): p = os.path.dirname(p)
    return p if p.endswith('.app') else ''


def upd_can():
    if not EXE or not _upd_asset() or _vt(VERSION) is None: return False     # 原始碼版、自己打包的開發版：不自動更新
    if sys.platform == 'darwin':
        a = _mac_app()
        return bool(a) and '/AppTranslocation/' not in a   # 沒拖到「應用程式」、直接從下載執行：macOS 放在唯讀的暫存位置，換不了
    return True


def _ssl_ctx():
    """HTTPS 憑證：打包版的 Python 不一定找得到系統的憑證，有 certifi 就用它"""
    import ssl
    try:
        import certifi; return ssl.create_default_context(cafile=certifi.where())
    except Exception: return ssl.create_default_context()


def _open(url, timeout=30, accept=None):
    tok = os.environ.get('READIVERSE_GH_TOKEN', '')                 # 只有 GitHub 打包時的自動測試會設（避開查詢次數限制）
    req = urllib.request.Request(url, headers={'User-Agent': 'readiverse', **({'Accept': accept} if accept else {}), **({'Authorization': 'Bearer ' + tok} if tok and 'api.github.com' in url else {})})
    return urllib.request.urlopen(req, timeout=timeout, context=_ssl_ctx())


def _gh(url):
    try:
        with _open(url, 10, 'application/vnd.github+json') as r: return json.loads(r.read())
    except Exception as e:
        try:                                          # Python 連不上（例如憑證）：改用系統內建的 curl
            out = subprocess.run(['curl', '-sfL', '--max-time', '15', '-H', 'User-Agent: readiverse', url], capture_output=True, timeout=20).stdout
            if out: return json.loads(out.decode('utf-8'))
        except Exception: pass
        raise e


def upd_check(force=False):
    s = UPD
    if not upd_can(): return
    if not force and time.time() - s['checked'] < 600: return
    s['checked'] = time.time()
    try:
        rels = [r for r in _gh('https://api.github.com/repos/%s/releases?per_page=30' % UPD_REPO) if not r.get('draft') and not r.get('prerelease')]
        name = _upd_asset(); best = None
        for r in rels:                                # 最新的、而且有這個平台安裝檔的版本
            a = next((x for x in r.get('assets', []) if x.get('name') == name), None)
            if a and _vt(r.get('tag_name')) and (not best or _vt(r['tag_name']) > _vt(best[0]['tag_name'])): best = (r, a)
        if not best: s.update(latest='', asset='', size=0, notes=[]); return
        r, a = best; cur = _vt(VERSION)
        s.update(latest=r['tag_name'], asset=a['browser_download_url'], size=a.get('size', 0))
        notes = []                                    # 跳過好幾版才更新：中間每一版的更新內容都列出來
        for rr in sorted(rels, key=lambda x: _vt(x.get('tag_name')) or (), reverse=True):
            tv = _vt(rr.get('tag_name'))
            if tv and (cur is None or tv > cur):
                notes += [l[2:].strip() for l in str(rr.get('body') or '').splitlines() if l.startswith('- ')]
        s['notes'] = list(dict.fromkeys(n for n in notes if n))[:60]
        s['checkError'] = ''
    except Exception as e:
        print('檢查更新失敗：', e)
        try:                                          # GitHub 的查詢介面有次數限制（同一個網路每小時 60 次，兩台電腦共用）：改看一般網頁的「最新版本」
            if _upd_web(): s['checkError'] = ''; return
        except Exception as e2: print('檢查更新（網頁）也失敗：', e2)
        s['checkError'] = '連不上 GitHub：%s' % str(e)[:160]


def _upd_web():
    """不用 GitHub API（有次數限制，同一個網路每小時 60 次）：讀 github.com 的版本清單網頁，
    從新到舊找第一個「這個平台的安裝檔已經傳好」的版本（剛發的版本可能還在打包）。成功就回傳 True"""
    s = UPD; name = _upd_asset()
    if not name: return False
    with _open('https://github.com/%s/releases' % UPD_REPO, 20) as r: html = r.read().decode('utf-8', 'replace')
    tags = sorted({t for t in re.findall(r'/releases/tag/(v?\d+(?:\.\d+)+)"', html) if _vt(t)}, key=_vt, reverse=True)
    for tag in tags[:6]:
        url = 'https://github.com/%s/releases/download/%s/%s' % (UPD_REPO, tag, name)
        try:
            req = urllib.request.Request(url, method='HEAD', headers={'User-Agent': 'readiverse'})
            with urllib.request.urlopen(req, timeout=15, context=_ssl_ctx()) as r: size = int(r.headers.get('Content-Length') or 0)
        except Exception: continue                    # 這一版的安裝檔還沒傳好：看上一版
        s.update(latest=tag, asset=url, size=size)
        if not (_vt(VERSION) and _vt(tag) > _vt(VERSION)): s['notes'] = []
        return True
    return False


def upd_info():
    s = UPD; cur, lat = _vt(VERSION), _vt(s['latest'])
    avail = bool(s['asset'] and lat and cur and lat > cur)
    return {'can': upd_can(), 'current': VERSION, 'latest': s['latest'], 'available': avail, 'stage': s['stage'],
            'pct': int(s['got'] * 100 / s['total']) if s['total'] else 0, 'error': s['error'], 'notes': s['notes'],
            'checkError': s.get('checkError', ''),
            'repo': UPD_REPO}


def upd_loop():
    """App 開著的時候：每 30 分鐘看一次有沒有新版"""
    time.sleep(15)
    while True:
        try:
            if upd_can() and not UPD['stage']: upd_check(force=True)
        except Exception as e: print('檢查更新失敗：', e)
        time.sleep(1800)


def upd_log(m):
    try:
        with open(os.path.join(HOME_DIR, 'update.log'), 'a', encoding='utf-8') as f: f.write(time.strftime('%Y-%m-%d %H:%M:%S') + '  ' + m + '\n')
    except Exception: pass


def upd_run():
    """下載新版 → 交給安裝程式／小程式：等 Readiverse 關掉、換成新版、再打開 → 關掉 Readiverse
    書庫和設定都不在程式資料夾裡，更新不會動到；做到一半的解析、校對，新版打開會接著做"""
    import tempfile, zipfile
    s = UPD
    try:
        upd_log('從 %s 更新到 %s：開始下載' % (VERSION or '?', s.get('latest') or '?'))
        os.makedirs(HOME_DIR, exist_ok=True)
        tmp = tempfile.mkdtemp(prefix='readiverse-update-'); z = os.path.join(tmp, 'new.bin')
        for attempt in range(3):                       # 網路斷掉就重新下載（最多 3 次），沒下載完整絕不安裝
            s.update(stage='download', got=0, total=s['size'] or 0, error='', ts=time.time())
            try:
                with _open(s['asset'], 30) as r, open(z, 'wb') as f:
                    s['total'] = int(r.headers.get('Content-Length') or s['total'] or 0)
                    while True:
                        b = r.read(1 << 16)
                        if not b: break
                        f.write(b); s['got'] += len(b); s['ts'] = time.time()
                if s['total'] and s['got'] != s['total']: raise RuntimeError('只下載到 %d / %d bytes' % (s['got'], s['total']))
                if not WIN: zipfile.ZipFile(z).testzip()
                break
            except Exception as e:
                upd_log('下載失敗（第 %d 次）：%s' % (attempt + 1, e))
                if attempt == 2: raise RuntimeError('網路不穩，新版沒下載完整，請稍後再按一次更新')
                time.sleep(3)
        upd_log('下載完成（%d bytes）' % s['got'])
        s['stage'] = 'install'; pid = os.getpid()
        if WIN:
            setup = os.path.join(tmp, 'Readiverse-Setup.exe'); os.replace(z, setup)
            subprocess.Popen([setup, '/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', '/CURRENTUSER', '/WAITPID=%d' % pid,
                              '/LOG=' + os.path.join(HOME_DIR, 'install.log')], cwd=tmp,
                             creationflags=0x00000008 | 0x00000200, close_fds=True)     # 跟 Readiverse 分開跑（DETACHED）
        else:
            app = _mac_app(); sh = os.path.join(tmp, 'update.sh'); os.replace(z, os.path.join(tmp, 'new.zip'))
            qq = lambda x: "'" + x.replace("'", "'\\''") + "'"
            with open(sh, 'w', encoding='utf-8') as f:
                f.write("""#!/bin/bash
exec >> %s 2>&1
echo "$(date '+%%F %%T')  開始更新到 %s"
while kill -0 %d 2>/dev/null; do sleep 1; done
sleep 1
APP=%s; TMP=%s
ditto -x -k "$TMP/new.zip" "$TMP/new" || { open "$APP"; exit 1; }
NEW=$(ls -d "$TMP"/new/*.app | head -1); [ -d "$NEW" ] || { open "$APP"; exit 1; }
rm -rf "$APP.old"; mv "$APP" "$APP.old" || { open "$APP"; exit 1; }
if ditto "$NEW" "$APP"; then rm -rf "$APP.old"; else rm -rf "$APP"; mv "$APP.old" "$APP"; fi
xattr -cr "$APP" 2>/dev/null
open "$APP" && echo "$(date '+%%F %%T')  已重新打開"
rm -rf "$TMP"
""" % (qq(os.path.join(HOME_DIR, 'update.log')), s.get('latest'), pid, qq(app), qq(tmp)))
            os.chmod(sh, 0o755)
            subprocess.Popen(['/bin/bash', sh], start_new_session=True, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        s['stage'] = 'restart'; s['ts'] = time.time()
        upd_log('新版準備好了，Readiverse 關掉後會換成新版並重新打開')
        def bye():
            time.sleep(1.5)
            session_release()
            with LOCK: os._exit(0)                     # 等正在寫的檔案寫完再關
        threading.Thread(target=bye, daemon=True).start()
    except Exception as e:
        upd_log('更新失敗：%s' % e)
        s.update(stage='', error='更新失敗：%s' % e)



# ---------- 一次只能一台電腦用同一個書庫（跟雅思練習室一樣）：書庫放在雲端時，避免兩台同時改、互相蓋掉 ----------
import socket
DEVICE = (socket.gethostname() or '這台電腦').split('.')[0]


def _device_id():
    """每台電腦自己的編號（放在使用者資料夾，不會跟著書庫同步），用來分辨是不是同一台"""
    p = os.path.join(os.path.expanduser('~'), '.readiverse', 'device-id')
    try:
        with open(p, encoding='utf-8') as f:
            v = f.read().strip()
            if v: return v
    except OSError: pass
    v = uuid.uuid4().hex
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, 'w', encoding='utf-8') as f: f.write(v)
    except OSError: pass
    return v


DEVICE_ID = _device_id()
LOCK_FRESH = 6 * 60 * 1000          # 別台電腦 6 分鐘內有更新「使用中」記號 = 還開著（開著的每 2 分鐘更新一次）
SESS = {'state': 'checking', 'other': None}   # checking / ok / blocked（別台正在用）/ taken（別台強制接手）


def _lock_path(): return os.path.join(LIB, '_使用中.json')


def _lock_write():
    write_json(_lock_path(), {'device': DEVICE, 'id': DEVICE_ID, 't': int(time.time() * 1000)})


def session_check(force=False):
    """打開時：看有沒有別台電腦正在用這個書庫。沒有（或強制）就掛上「使用中」"""
    lk = read_json(_lock_path(), {}) or {}
    busy = lk if lk.get('id') and lk.get('id') != DEVICE_ID and time.time() * 1000 - (lk.get('t') or 0) < LOCK_FRESH else None
    if busy and not force:
        SESS.update(state='blocked', other={'device': busy.get('device') or '另一台電腦', 't': busy.get('t') or 0})
    else:
        try: _lock_write()
        except OSError: pass
        SESS.update(state='ok', other=None)
    return session_info()


def session_info():
    return {'state': SESS['state'], 'other': SESS['other'], 'device': DEVICE, 'lib': LIB,
            'cloud': next((x['kind'] for x in storage_options() if x['current']), 'local') != 'local'}


def session_loop():
    """開著的時候每 2 分鐘更新「使用中」；發現別台強制接手了，就停下來（不再寫書庫）"""
    while True:
        time.sleep(120)
        if SESS['state'] != 'ok': continue
        lk = read_json(_lock_path(), {}) or {}
        if lk.get('id') and lk.get('id') != DEVICE_ID:
            SESS.update(state='taken', other={'device': lk.get('device') or '另一台電腦', 't': lk.get('t') or 0}); continue
        try: _lock_write()
        except OSError: pass


def session_release():
    """關掉 Readiverse：拿掉「使用中」記號，別台電腦就可以直接打開"""
    try:
        lk = read_json(_lock_path(), {}) or {}
        if lk.get('id') == DEVICE_ID: write_json(_lock_path(), {'device': '', 't': 0, 'closed': DEVICE, 'closedT': int(time.time() * 1000)})
    except Exception: pass


def colloc_worker():
    """收藏的單字：在背景一個一個先整理好常見搭配（點開單字卡就不用等）。
    最常忘記、最新收藏的先做；每個字間隔一下（Google Books 語料庫查太快會被擋），失敗的過一陣子再試。"""
    time.sleep(60)
    failed = {}
    while True:
        wait_session()
        try:
            with rv_dict.LOCK:
                have = rv_dict._read(rv_dict.COLF(), {}) or {}
                L = rv_dict.vocab()
            now = time.time()
            todo = [v for v in L if v.get('k') and len(v['k'].split()) <= 3 and v['k'] not in have
                    and v['k'] not in rv_dict.COL_BUSY and failed.get(v['k'], 0) < now]
            todo.sort(key=lambda v: (-(v.get('forgot') or 0), -(v.get('t') or 0)))
        except Exception:
            todo = []
        if not todo:
            time.sleep(300); continue
        v = todo[0]
        try:
            rv_dict.colloc(v['w'], v.get('ctx') or '')
            time.sleep(8)
        except Exception as e:
            failed[v['k']] = time.time() + 1800                    # 這個字半小時後再試
            time.sleep(120 if '語料庫' in str(e) else 20)            # 被語料庫擋：多休息一下


def phrase_type_worker():
    """舊的句子收藏：背景補上種類（一次 25 句，Haiku）"""
    time.sleep(45)
    while True:
        wait_session()
        try: n = rv_dict.phrase_types_batch()
        except Exception: n = -1
        time.sleep(300 if n == 0 else 120 if n < 0 else 5)


def wait_session():
    """背景工作（解析、校對、AI）：這台拿到書庫才做；別台在用時就等"""
    while SESS['state'] != 'ok': time.sleep(2)


def main():
    if LIB == LOCAL_LIB and not os.path.exists(LOCAL_LIB) and os.path.isfile(os.path.join(OLD_LIB, '_index.json')):
        try: shutil.move(OLD_LIB, LOCAL_LIB); print('書庫搬到 %s' % LOCAL_LIB)
        except OSError as e: print('書庫搬家失敗：%s' % e)
    os.makedirs(LIB, exist_ok=True)
    session_check()                                   # 別台電腦正在用：先擋住（背景工作也先等）
    threading.Thread(target=session_loop, daemon=True).start()
    threading.Thread(target=ai_worker, daemon=True).start()
    rv_dict.init(lambda: LIB, ai_json)
    threading.Thread(target=parse_worker, daemon=True).start()
    threading.Thread(target=quality_worker, daemon=True).start()
    for _ in range(2): threading.Thread(target=proof_worker, daemon=True).start()   # 兩本書同時校對（每本同時 2 頁）
    threading.Thread(target=docling_setup, daemon=True).start()
    threading.Thread(target=upd_loop, daemon=True).start()
    threading.Thread(target=sha_backfill, daemon=True).start()
    threading.Thread(target=colloc_worker, daemon=True).start()
    threading.Thread(target=phrase_type_worker, daemon=True).start()
    threading.Thread(target=paper_front_worker, daemon=True).start()
    with LOCK:                                   # 上次沒做完的：接著做
        for b in load_index()['books']:
            if (b.get('ai') or {}).get('status') in ('running', 'queued'): AIQ.put(b['id'])
            pe = b.get('parse') or {}
            if pe.get('status') == 'error' and 'Docling' in str(pe.get('error')) and not b.get("parseRetried") == VERSION:   # 上一版 Docling 當掉的書：更新後自動重做一次
                update_book(b["id"], parseRetried=VERSION, parse={'status': 'queued', 'next': 0, 'total': b.get('pages') or 0}); parse_put(b['id'])
            elif pe.get('status') in ('running', 'queued'): parse_put(b['id'])
            elif (b.get('proof') or {}).get('status') in ('running', 'queued'): PROOFQ.put(b['id'])
    srv = ThreadingHTTPServer(('127.0.0.1', PORT), H)
    url = 'http://localhost:%d' % PORT
    print('Readiverse 已啟動：%s\n書庫：%s\n要關掉請按 Ctrl+C' % (url, LIB))
    if '--no-browser' not in sys.argv: threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try: srv.serve_forever()
    except KeyboardInterrupt: print('\n已關閉')
    finally: session_release()


if __name__ == '__main__':
    main()

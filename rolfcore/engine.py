"""apply / revert / preview / status for a filter.toml against the RO client."""
import os, sys, json, time, shutil, struct, tomllib, hashlib, subprocess
from . import grf as grfmod, sprite, iteminfo, __version__
from .rules import Rule, evaluate

FROZEN = bool(getattr(sys, 'frozen', False))
HERE = os.path.dirname(sys.executable) if FROZEN else os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(os.environ.get('LOCALAPPDATA', HERE), 'RoLootFilter') if FROZEN else HERE
CACHE = os.path.join(DATA_DIR, 'cache'); PREVIEW = os.path.join(DATA_DIR, 'preview')
STATE = os.path.join(CACHE, 'state.json')
LOG = print          # replaced by the GUI with a queue writer


def _p(*a):
    s = ' '.join(str(x) for x in a); LOG(s); _journal(s)


def _journal(s):
    """Everything apply / revert report also goes to rolf.log, so a problem can be traced after the fact."""
    try:
        os.makedirs(DATA_DIR, exist_ok=True); p = os.path.join(DATA_DIR, 'rolf.log')
        if os.path.exists(p) and os.path.getsize(p) > 512 * 1024:
            tail = open(p, 'rb').read()[-128 * 1024:]; open(p, 'wb').write(tail[tail.find(b'\n') + 1:])
        with open(p, 'a', encoding='utf-8') as f: f.write('%s  %s\n' % (time.strftime('%Y-%m-%d %H:%M:%S'), s))
    except Exception:
        pass


DAMAGED = ('data.grf is damaged: %d Lua files cannot be read through its file table (e.g. %s). The game will not start '
           'with it and the filter cannot repair it. Reinstall or repair the client, or copy data.grf from a healthy '
           'install on the same patch, then apply again.')


def _unreadable_lua(g):
    """Lua files that do not decompress through the table in use: the mark of a table that does not belong to the
    file (an old snapshot put back over a patched GRF). Returns (checked, [(entry, error name)])."""
    n = 0; bad = []
    for e in g.entries:
        if e[4] & 1 and e[0].lower().endswith((b'.lub', b'.lua')):
            n += 1
            try: g.read(e[0].lower())
            except Exception as ex: bad.append((e, type(ex).__name__))
    return n, bad


def _describe(g):
    return '%d bytes, %d files, table at %d' % (os.path.getsize(g.path), len(g.entries), g.tbl_off)


def load_filter(path):
    cfg = tomllib.load(open(path, 'rb'))
    s = cfg.get('settings', {})
    s.setdefault('client', r'C:\Gravity\Ragnarok'); s.setdefault('glow_alpha', 200); s.setdefault('glow_scale', 1.9)
    s.setdefault('patch_iteminfo', False)
    rules = [Rule(r, i + 1) for i, r in enumerate(cfg.get('rule', []))]
    return s, rules


def _client_running():
    try:
        out = subprocess.run(['tasklist', '/FI', 'IMAGENAME eq Ragexe.exe'], capture_output=True, text=True).stdout
        return 'Ragexe.exe' in out
    except Exception:
        return False


def _state():
    return json.load(open(STATE)) if os.path.exists(STATE) else {}


def _save_state(st):
    os.makedirs(CACHE, exist_ok=True); json.dump(st, open(STATE, 'w'), indent=1)


def _lub_paths(settings):
    live = os.path.join(settings['client'], 'System', 'iteminfo_new.lub')
    return live, os.path.join(CACHE, 'iteminfo_new.lub.pristine')


def _snap(g, size):
    return {'size': size, 'header': g.header.hex(), 'tbl_off': g.tbl_off, 'tbl_csz': g.tbl_csz,
            'tbl_sha1': g.table_sha1_at(g.tbl_off)}


def _grf_is(g, snap, size):
    """True only if the GRF on disk is exactly what `snap` recorded: same size, same header, same file table."""
    if not snap or size != snap['size'] or g.header.hex() != snap['header']: return False
    if snap.get('tbl_sha1'): return g.table_sha1_at(g.tbl_off) == snap['tbl_sha1']
    if 'tbl_csz' in snap: return g.tbl_csz == snap['tbl_csz']                       # snapshot taken by <= 0.2.0
    return g.tbl_off + grfmod.HEADER_LEN + 12 + g.tbl_csz == size                  # apply by <= 0.2.0: our table ends the file


def _grf_state(g, st):
    """'new' (no snapshot yet), 'pristine', 'applied' or 'changed'.

    'applied' means the file is byte-for-byte what our last apply left, which is the only situation where
    restoring the snapshot header and truncating is safe. The patcher rewrites files in place and moves the
    table, so putting an old header back over a patched GRF makes every file patched since unreadable.
    """
    size = os.path.getsize(g.path); pr = st.get('pristine')
    if not pr: return 'new'
    if _grf_is(g, pr, size): return 'pristine'
    if _grf_is(g, st.get('applied'), size) and size >= pr['size']:
        ok = g.table_sha1_at(pr['tbl_off']) == pr['tbl_sha1'] if pr.get('tbl_sha1') else g.table_intact_at(pr['tbl_off'], pr['tbl_csz'])
        if ok: return 'applied'
    return 'changed'


def _carried_over(g, st):
    """Sort the cached originals against a GRF we did not produce -> ({key: original bytes}, [stale cache files]).

    A patch can carry the sprites we appended over into its new table. Each cached original is compared with
    what the GRF serves now: same bytes -> the cache stays valid; our own blob -> the cache stays valid and the
    original has to be written back; anything else -> the patch shipped a new file and the cache is stale.
    """
    orig = os.path.join(CACHE, 'orig'); pr = st.get('pristine'); ap = st.get('applied') or {}
    sprites = ap.get('sprites'); cached = {}
    for fn in (sorted(os.listdir(orig)) if os.path.isdir(orig) else []):
        try: rn, ext = os.path.splitext(fn); cached[g.item_path(rn, ext)] = fn
        except Exception: cached[fn] = fn                     # a name the GRF cannot hold: never matches, goes stale
    legacy = set()
    if sprites is None and pr and ap.get('header'):
        # applied by <= 0.2.0, which kept no per-file record. Its blobs were packed from the end of the snapshot
        # up to the table it wrote; the patcher reuses that table's spot but keeps the entries. Accept that range
        # as ours only if a cached file starts exactly at the old end of file and nothing else lives in it.
        H = grfmod.HEADER_LEN; lo = pr['size']; hi = struct.unpack_from('<Q', bytes.fromhex(ap['header']), 30)[0] + H
        inside = sorted((e[5] + H, e[0].lower()) for e in g.entries if e[4] & 1 and lo <= e[5] + H and e[5] + H + e[2] <= hi)
        if inside and inside[0][0] == lo and all(k in cached for _, k in inside): legacy = {k for _, k in inside}
    back = {}; stale = []
    for key, fn in cached.items():
        p = os.path.join(orig, fn); keep = False
        try:
            data = open(p, 'rb').read(); cur = g.read(key) if g.has(key) else None
            if cur == data: keep = True
            elif cur is not None:
                mine = sprites.get(fn) == hashlib.sha1(cur).hexdigest() if sprites is not None else key in legacy
                if mine: keep = True; back[key] = data
        except Exception:
            pass
        if not keep: stale.append(p)
    return back, stale


def _rebaseline(g, st):
    """Make the GRF as it is now (first run, or after a game patch) the baseline every later revert returns to."""
    back, stale = _carried_over(g, st)
    for p in stale: os.remove(p)
    if back:
        g.append_files(back)
        _p('the patched GRF still carried %d of our files; originals written back' % len(back))
    new = {'pristine': _snap(g, os.path.getsize(g.path))}
    if st.get('lub_applied_sha1'): new['lub_applied_sha1'] = st['lub_applied_sha1']
    _save_state(new); return new


def ensure_pristine(settings, g, dry=False):
    """Bring the GRF to a baseline we can always return to, and describe it in cache/state.json.

    Our own previous apply is reverted. A GRF in any other state (game patch) is never rolled back: it becomes
    the new baseline. A dry run changes neither the GRF nor the state.
    """
    st = _state(); state = _grf_state(g, st)
    _p('GRF is %s (%s)' % (state, _describe(g)))
    if state == 'applied' and not dry:
        pr = st['pristine']; g.restore(bytes.fromhex(pr['header']), pr['size'])
        g.close(); g.__init__(g.path)
        _p('reverted previous apply -> pristine GRF (%d bytes)' % pr['size'])
    if state == 'changed': _p('GRF was changed since the last apply (game patch?); %s' % ('apply will take a fresh snapshot' if dry else 'taking a fresh snapshot'))
    if state in ('new', 'changed') and not dry: st = _rebaseline(g, st)
    return st


def _lub_is_ours(settings, st):
    live, _ = _lub_paths(settings); mark = st.get('lub_applied_sha1')
    return bool(mark) and os.path.exists(live) and hashlib.sha1(open(live, 'rb').read()).hexdigest() == mark


def ensure_pristine_lub(settings, dry=False):
    """Path of the client's own iteminfo table: our cached copy while the live file is one we installed,
    otherwise the live file itself, snapshotted into the cache (a dry run reads it in place)."""
    live, pristine = _lub_paths(settings); st = _state()
    if _lub_is_ours(settings, st):
        if not os.path.exists(pristine):    # never mistake our own rebuilt table for the original
            raise SystemExit('iteminfo_new.lub was installed by the filter but its original is missing from the cache; '
                             'repair the client (or put the original System\\iteminfo_new.lub back), then apply again')
        return pristine
    if dry: return live
    shutil.copyfile(live, pristine)        # live file is Gravity's (fresh or patched) -> snapshot it
    st.pop('lub_applied_sha1', None); _save_state(st)
    return pristine


def restore_lub(settings):
    """Put the original table back, but only over a file we installed; a table a game patch delivered stays."""
    st = _state(); live, pristine = _lub_paths(settings)
    if not (_lub_is_ours(settings, st) and os.path.exists(pristine)): return False
    tmp = live + '.tmp'; shutil.copyfile(pristine, tmp); os.replace(tmp, live)
    st.pop('lub_applied_sha1', None); _save_state(st)
    return True


def plan(settings, rules, tbl):
    return evaluate(rules, tbl)


def apply(filter_path, dry=False, preview=True):
    settings, rules = load_filter(filter_path)
    _journal('==== %s, v%s, client %s' % ('dry run' if dry else 'apply', __version__, settings['client']))
    if _client_running(): raise SystemExit('Ragexe.exe is running; close the client first')
    os.makedirs(CACHE, exist_ok=True)
    pristine_lub = ensure_pristine_lub(settings, dry)
    tbl = iteminfo.load_cached(pristine_lub, os.path.join(CACHE, 'iteminfo.json'))
    actions = plan(settings, rules, tbl)
    g = grfmod.Grf(os.path.join(settings['client'], 'data.grf'))
    try:
        _, bad = _unreadable_lua(g)
        if bad:
            msg = DAMAGED % (len(bad), bad[0][0][0].decode('cp949', 'replace')); _journal(msg); raise SystemExit(msg)
        ensure_pristine(settings, g, dry)
        files = {}; fnames = {}; built = []; missing = []; effect_edits = {}; preid = []
        orig_dir = os.path.join(CACHE, 'orig'); os.makedirs(orig_dir, exist_ok=True)
        if preview: os.makedirs(PREVIEW, exist_ok=True)
        for iid, act in sorted(actions.items()):
            e = tbl[iid]; names = [e['identifiedResourceName']]
            if act['unidentified'] and e.get('unidentifiedResourceName') not in names: names.append(e['unidentifiedResourceName'])
            if act['effect_id'] is not None: effect_edits[iid] = act['effect_id']
            if act['preidentify'] and e.get('unidentifiedResourceName') != e['identifiedResourceName']: preid.append(iid)
            for rn in names:
                ks = g.item_path(rn, '.spr'); ka = g.item_path(rn, '.act')
                if not (g.has(ks) and g.has(ka)): missing.append((iid, rn)); continue
                if ks in files: continue
                try:
                    spr = _cached(g, orig_dir, rn + '.spr', ks, not dry); actb = _cached(g, orig_dir, rn + '.act', ka, not dry)
                    nspr, nact, info = sprite.transform(spr, actb, size=act['size'], glow=act['glow'],
                                                         glow_alpha=settings['glow_alpha'], glow_scale=settings['glow_scale'], hide=act['hide'])
                except ValueError as ex:
                    missing.append((iid, rn + ' (%s)' % ex)); continue
                files[ks] = nspr; files[ka] = nact; fnames[ks] = rn + '.spr'; fnames[ka] = rn + '.act'
                built.append((iid, e['identifiedDisplayName'], rn, act['rule'].name, act['size'], act['glow'], act['hide'], info.get('frames')))
                if preview:
                    W, H, img = sprite.render(nspr, nact); sprite.png_write(os.path.join(PREVIEW, rn + '.png'), W, H, img)
        for b in built: _p('  %-8d %-36s %-26s %-24s x%d glow=%s%s' % (b[0], b[1][:36], b[2][:26], b[3][:24], b[4], b[5], ' HIDE' if b[6] else ''))
        for m in missing: _p('  skipped %s: %s' % m)
        _p('%d items -> %d files; %d effect edits; %d pre-identified; %d skipped' % (len(built), len(files), len(effect_edits), len(preid), len(missing)))
        if dry: _p('dry run, nothing written'); return
        new_size = g.append_files(files) if files else os.path.getsize(g.path)
        st = _state(); st['applied'] = dict(_snap(g, new_size), files=len(files),
                                            sprites={fnames[k]: hashlib.sha1(raw).hexdigest() for k, raw in files.items()})
        _save_state(st)
        _p('GRF: wrote %d files, now %s' % (len(files), _describe(g)))
    finally:
        g.close()
    _verify(settings, files)
    if not (settings['patch_iteminfo'] and (effect_edits or preid)):
        # nothing to write into the table this time: a table an earlier apply installed must not stay behind
        if effect_edits or preid:
            _p('NOTE: %d effect_id / %d preidentify edits ignored (set patch_iteminfo = true in [settings])' % (len(effect_edits), len(preid)))
        if restore_lub(settings): _p('iteminfo_new.lub: original restored (this apply does not edit it)')
    else:
        for iid, eff in effect_edits.items(): tbl[iid]['EffectID'] = eff
        for iid in preid:
            e = tbl[iid]
            for k in ('ResourceName', 'DisplayName', 'DescriptionName'):
                if 'identified' + k in e: e['unidentified' + k] = e['identified' + k]
        lub = iteminfo.compile_lub(tbl); live, _ = _lub_paths(settings)
        tmp = live + '.tmp'; open(tmp, 'wb').write(lub)
        back = iteminfo.load_tbl(tmp)
        if back != tbl: os.remove(tmp); raise SystemExit('iteminfo round-trip mismatch; not installing')
        os.replace(tmp, live)
        st = _state(); st['lub_applied_sha1'] = hashlib.sha1(lub).hexdigest(); _save_state(st)
        _p('iteminfo_new.lub: installed with %d EffectID edits, %d items pre-identified (%d bytes)' % (len(effect_edits), len(preid), len(lub)))


def _cached(g, orig_dir, fname, key, save=True):
    p = os.path.join(orig_dir, fname)
    if os.path.exists(p): return open(p, 'rb').read()
    raw = g.read(key)
    if save: open(p, 'wb').write(raw)
    return raw


def _verify(settings, files):
    g = grfmod.Grf(os.path.join(settings['client'], 'data.grf'))
    try:
        bad = [k for k, raw in files.items() if g.read(k) != raw]
    finally:
        g.close()
    if bad: raise SystemExit('VERIFY FAILED for %d files' % len(bad))
    _p('verify: %d/%d files read back identical' % (len(files), len(files)))


def revert(filter_path):
    settings, _ = load_filter(filter_path)
    _journal('==== revert, v%s, client %s' % (__version__, settings['client']))
    if _client_running(): raise SystemExit('Ragexe.exe is running; close the client first')
    st = _state()
    g = grfmod.Grf(os.path.join(settings['client'], 'data.grf'))
    try:
        state = _grf_state(g, st); _p('GRF is %s (%s)' % (state, _describe(g)))
        if state == 'applied':
            pr = st['pristine']; g.restore(bytes.fromhex(pr['header']), pr['size']); _p('GRF restored to %d bytes' % pr['size'])
            g.close(); g.__init__(g.path)
        elif state == 'pristine': _p('GRF is already the original')
        elif state == 'changed':
            _p('GRF was changed since the last apply (game patch?); the old snapshot no longer fits it and is not restored')
            st = _rebaseline(g, st)
        else: _p('no GRF snapshot; nothing to revert')
        _, bad = _unreadable_lua(g)
        if bad: _p('WARNING: ' + DAMAGED % (len(bad), bad[0][0][0].decode('cp949', 'replace')))
    finally:
        g.close()
    live, pristine = _lub_paths(settings); sha = st.get('lub_applied_sha1')
    if sha and os.path.exists(pristine) and os.path.exists(live):
        if hashlib.sha1(open(live, 'rb').read()).hexdigest() == sha: shutil.copyfile(pristine, live); _p('iteminfo_new.lub restored')
        else: _p('iteminfo_new.lub was replaced since the last apply (game patch?); left as it is')
    st.pop('applied', None); st.pop('lub_applied_sha1', None); _save_state(st)


def status_info(filter_path):
    settings, rules = load_filter(filter_path); st = _state()
    grf_path = os.path.join(settings['client'], 'data.grf')
    if not os.path.exists(grf_path):
        return {'client': settings['client'], 'rules': len(rules), 'grf': 'data.grf not found', 'size': 0, 'iteminfo': '-', 'running': _client_running()}
    size = os.path.getsize(grf_path); pr = st.get('pristine'); ap = st.get('applied')
    hdr = open(grf_path, 'rb').read(grfmod.HEADER_LEN).hex(); same = lambda sn: bool(sn) and size == sn['size'] and hdr == sn['header']
    grf = 'APPLIED' if same(ap) else 'pristine' if same(pr) else 'unpatched' if not pr else 'changed (game patch?)'
    return {'client': settings['client'], 'rules': len(rules), 'grf': grf, 'size': size, 'pristine': pr['size'] if pr else None,
            'applied': ap['size'] if ap else None, 'iteminfo': 'patched' if st.get('lub_applied_sha1') else 'original', 'running': _client_running()}


def status(filter_path):
    i = status_info(filter_path)
    _p('client     :', i['client']); _p('rules      :', i['rules'])
    _p('GRF size   :', i['size'], '(pristine %s, applied %s)' % (i.get('pristine') or '-', i.get('applied') or '-'))
    _p('GRF state  :', i['grf']); _p('iteminfo   :', i['iteminfo']); _p('client run :', i['running'])


def search(filter_path, pattern):
    import re
    settings, _ = load_filter(filter_path)
    live, pristine = _lub_paths(settings); src = pristine if os.path.exists(pristine) else live
    tbl = iteminfo.load_cached(src, os.path.join(CACHE, 'iteminfo.json')); rx = re.compile(pattern, re.I)
    for iid in sorted(tbl):
        e = tbl[iid]
        if rx.search(e.get('identifiedDisplayName', '')) or rx.search(e.get('identifiedResourceName', '')):
            _p('%-8d %-40s %-30s effect=%s' % (iid, e.get('identifiedDisplayName', '')[:40], e.get('identifiedResourceName', '')[:30], e.get('EffectID')))


def diagnose(filter_path):
    """Read-only health report on the client files and our snapshot; safe while the game is running.

    Logs the report, saves it as diagnose.txt next to the cache and returns (text, path).
    """
    out = []; health = []
    def w(*a): out.append(' '.join(str(x) for x in a))
    def check(label, fn):
        try: fn()
        except Exception as ex: w('%s: FAILED %r' % (label, ex))
    settings, rules = load_filter(filter_path); st = _state(); client = settings['client']
    w('RO Loot Filter v%s diagnose, %s' % (__version__, time.strftime('%Y-%m-%d %H:%M:%S')))
    w('client       :', client, '| game running:', _client_running())
    w('filter       : %s (%d rules, patch_iteminfo=%s)' % (filter_path, len(rules), settings['patch_iteminfo']))
    w('data dir     :', DATA_DIR)
    shown = {k: ({a: b for a, b in v.items() if a != 'sprites'} if isinstance(v, dict) else v) for k, v in st.items()}
    w('state.json   :', json.dumps(shown) if st else 'none (never applied from this data dir)')
    pr = st.get('pristine'); ap = st.get('applied') or {}
    if 'sprites' in ap: w('               applied records %d files' % len(ap['sprites']))

    grf_path = os.path.join(client, 'data.grf'); g = None
    def grf_basic():
        nonlocal g
        s = os.stat(grf_path); head = open(grf_path, 'rb').read(grfmod.HEADER_LEN)
        w('data.grf     : %d bytes, modified %s' % (s.st_size, time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(s.st_mtime))))
        w('header       :', head.hex())
        for name, sn in (('pristine', pr), ('applied', ap)):
            if sn: w('  vs %-8s : size %s, header %s' % (name, 'same' if s.st_size == sn['size'] else '%+d bytes' % (s.st_size - sn['size']),
                                                          'same' if head.hex() == sn['header'] else 'DIFFERENT'))
        g = grfmod.Grf(grf_path, write=False)
        w('table        : at %d, %d files, sha1 %s' % (g.tbl_off, len(g.entries), g.table_sha1_at(g.tbl_off)))
        w('verdict      :', {'new': 'no snapshot yet', 'pristine': 'pristine: exactly the snapshot',
                             'applied': 'applied: exactly what our last apply wrote',
                             'changed': 'CHANGED since our last apply/snapshot (game patch, repair or another tool)'}[_grf_state(g, st)])
        if pr: w('  snapshot table at %d: %s' % (pr['tbl_off'], 'still there' if g.table_intact_at(pr['tbl_off'], pr.get('tbl_csz')) else 'gone/overwritten'))
    check('data.grf', grf_basic)

    def grf_files():
        size = os.path.getsize(grf_path); files = [e for e in g.entries if e[4] & 1]
        past = [e for e in files if e[5] + grfmod.HEADER_LEN + e[2] > size]
        w('entries      : %d files, %d pointing past the end of the file%s' % (len(files), len(past), '  <-- table does not fit this file' if past else ''))
        for e in past[:5]: w('    ', e[0].decode('cp949', 'replace'))
        # every Lua file must decompress through the current table to the size the table states
        t0 = time.time(); n, bad = _unreadable_lua(g); health.append(len(bad))
        w('lua files    : %d checked in %.1fs, %d unreadable%s' % (n, time.time() - t0, len(bad), '  <-- the client will error/crash on these' if bad else ''))
        for e, why in bad[:15]: w('     %s (%s, %d bytes at %d)' % (e[0].decode('cp949', 'replace'), why, e[2], e[5]))
        if len(bad) > 15: w('     ... and %d more' % (len(bad) - 15))
        for name in ('datainfo\\npcidentity.lub', 'datainfo\\jobname.lub', 'datainfo\\accessoryid.lub'):
            key = ('data\\luafiles514\\lua files\\' + name).encode()
            if not g.has(key): w('     %s: NOT IN TABLE' % name); continue
            e = g.index[key]
            try: raw = g.read(key); w('     %s: ok, %d bytes at %d, starts %r' % (name, e[3], e[5], raw[:5]))
            except Exception as ex: w('     %s: UNREADABLE %r' % (name, ex))
    if g: check('GRF contents', grf_files)

    def sprites():
        orig = os.path.join(CACHE, 'orig'); n = len(os.listdir(orig)) if os.path.isdir(orig) else 0
        back, stale = _carried_over(g, st)
        w('originals    : %d cached; %d differ from the GRF and are ours (carried over or applied), %d differ and are not ours' % (n, len(back), len(stale)))
        mine = ap.get('sprites')
        if mine is not None:
            hit = 0
            for fn, sha in mine.items():
                rn, ext = os.path.splitext(fn); key = g.item_path(rn, ext)
                try: hit += g.has(key) and hashlib.sha1(g.read(key)).hexdigest() == sha
                except Exception: pass
            w('               %d of the %d files we wrote are what the GRF serves now' % (hit, len(mine)))
    if g: check('sprites', sprites)
    if g: g.close()

    def lub():
        live, pristine = _lub_paths(settings); s = os.stat(live); raw = open(live, 'rb').read(); sha = hashlib.sha1(raw).hexdigest()
        mark = st.get('lub_applied_sha1')
        w('iteminfo     : %d bytes, modified %s, starts %r' % (s.st_size, time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(s.st_mtime)), raw[:5]))
        w('               %s; pristine copy %s' % ('ours (patched by the last apply)' if mark == sha else 'not ours' + (' (state expects a patched one: replaced by a game patch?)' if mark else ''),
                                                  'present' if os.path.exists(pristine) else 'absent'))
    check('iteminfo_new.lub', lub)

    def journal():
        p = os.path.join(DATA_DIR, 'rolf.log')
        if not os.path.exists(p): w('rolf.log     : none yet'); return
        lines = [l for l in open(p, encoding='utf-8', errors='replace').read().splitlines()
                 if l[21:23] != '  ']                             # drop the per-item lines
        w('rolf.log     : last %d lines' % min(60, len(lines)))
        for l in lines[-60:]: w('  ' + l)
    check('rolf.log', journal)

    out.insert(1, 'RESULT       : ' + ('could not check data.grf, see below' if not health else
                                       'data.grf looks healthy' if not health[0] else
                                       'DATA.GRF IS DAMAGED (%d Lua files unreadable). The filter cannot fix this, and neither can deleting '
                                       'its AppData folder: repair/reinstall the client or copy data.grf from a healthy install.' % health[0]))
    text = '\n'.join(out); path = os.path.join(DATA_DIR, 'diagnose.txt')
    try:
        os.makedirs(DATA_DIR, exist_ok=True); open(path, 'w', encoding='utf-8').write(text + '\n')
    except Exception:
        path = None
    for l in out: LOG(l)
    return text, path

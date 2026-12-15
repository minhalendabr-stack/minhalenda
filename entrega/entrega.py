"""Executor de entregas Minha Lenda (09/10/2026).
Pega os pedidos pagos no Worker, escreve a história com o motor do Worker (plano -> texto -> crítica),
ilustra com a foto (ficha, capa e até 5 ilustrações), monta o PDF A5 (Chromium), narra com Gemini TTS
(voz por coleção), monta o audiolivro com vinhetas e trilha, sobe tudo no R2 e marca como entregue.

Uso: python3 entrega.py                # todos os pedidos pagos
     python3 entrega.py ML-ABC123      # um pedido (qualquer status)
Precisa: ffmpeg com rubberband, playwright (chromium), as chaves em Adm\\ (Tokens_APIs_IA.txt e Token Admin Minha Lenda.txt).
Variáveis opcionais: ML_ADM_DIR (pasta Adm), ML_SITE (padrão https://minhalenda.com.br).
"""
import threading, unicodedata
import base64, concurrent.futures as cf, hashlib, html, io, json, os, pathlib, re, subprocess, sys, tempfile, time, urllib.request, wave
from PIL import Image
sys.path.insert(0, str(pathlib.Path(__file__).parent))
import livro as livro_mod
import marcador as marcador_mod

HERE = pathlib.Path(__file__).parent
ADM = pathlib.Path(os.environ.get('ML_ADM_DIR', '/mnt/user-data/uploads/Minha Lenda/Adm'))
SITE = os.environ.get('ML_SITE', 'https://minhalenda.com.br')
CACHE = pathlib.Path(os.environ.get('ML_CACHE', '/home/claude/ml/cache_entrega')); CACHE.mkdir(parents=True, exist_ok=True)
FONTS = pathlib.Path(os.environ.get('ML_FONTS', str(HERE / 'fonts') if (HERE / 'fonts').exists() else '/root/.fonts'))
OUT = pathlib.Path(os.environ.get('ML_OUT', '/home/claude/ml/entregas'))
PUBLICO = bool(os.environ.get('CI'))  # no GitHub Actions o log é público: nada de nome de criança, título ou link
MUSICA = HERE / 'trilha_fecho.wav'
VOZ = {'0': ('Sulafat', 1.0), '1': ('Puck', 0.93), '2': ('Charon', 0.95)}  # voz Gemini e andamento por coleção (decisões 39 e 41)
ESTILO_TTS = "Read aloud in Brazilian Portuguese as a warm, expressive children's storyteller, at a calm, unhurried pace:"

def gemini_key():
    if os.environ.get('GEMINI_KEY'): return os.environ['GEMINI_KEY']
    t = (ADM / 'Tokens_APIs_IA.txt').read_text(encoding='utf-8', errors='ignore').splitlines()
    for i, l in enumerate(t):
        if l.lower().startswith('gemini'):
            rest = l.split(':', 1)[1].strip() if ':' in l else ''
            if rest: return rest
            return next(x.strip() for x in t[i + 1:] if x.strip())
    raise SystemExit('chave Gemini não encontrada')

_OIDC = {'t': 0, 'v': None}
def oidc():
    """No GitHub Actions: token OIDC do workflow (vale minutos), renovado a cada 4 min. Nenhum segredo fica no repositório."""
    if time.time() - _OIDC['t'] > 240:
        u = os.environ['ACTIONS_ID_TOKEN_REQUEST_URL'] + '&audience=minhalenda'
        r = json.load(urllib.request.urlopen(urllib.request.Request(u, headers={'authorization': 'bearer ' + os.environ['ACTIONS_ID_TOKEN_REQUEST_TOKEN']}), timeout=30))
        print('::add-mask::' + r['value'], flush=True)
        _OIDC.update(t=time.time(), v='Bearer ' + r['value'])
    return _OIDC['v']
CI_OIDC = bool(os.environ.get('ACTIONS_ID_TOKEN_REQUEST_URL'))

def admin_auth():
    if CI_OIDC: return 'oidc'
    if os.environ.get('ML_ADMIN'): return os.environ['ML_ADMIN']
    t = (ADM / 'Token Admin Minha Lenda.txt').read_text(encoding='utf-8', errors='ignore')
    for cand in sorted(set(re.findall(r'[^\s:;,"\']{10,}', t)), key=len, reverse=True):
        h = 'Basic ' + base64.b64encode(f'admin:{cand}'.encode()).decode()
        try:
            urllib.request.urlopen(urllib.request.Request(SITE + '/admin/api/pedidos?status=pago', headers={'authorization': h, 'user-agent': 'MinhaLenda-Executor/1.0'}), timeout=30)
            return h
        except urllib.error.HTTPError as e:
            if e.code != 401: return h
    raise SystemExit('senha do admin não encontrada')

AUTH = None
# custo por livro (14/10): tokens por modelo, imagens e áudio; o admin converte em R$ com a tabela de preços
USO = {}
# 25/11 (Rodrigo: "não podemos gerar 30 para aproveitar 5"): teto de imagens por pedido, somando produção e ajustes.
# Livro = ficha + capa + 5 páginas (7). Teto de vida do pedido: 14 (o livro + 1 refação completa). Passou disso, o ajuste
# falha com aviso e o Rodrigo decide (refazer só a imagem ruim com il_N/capa, que custa 1).
IMG_TETO = int(os.environ.get('ML_IMG_TETO', '14'))
# 29/11 (Rodrigo): corte da semelhança da FICHA baixado de 7 para 6,5 (o juiz deu 7 a duas fotos reais do mesmo Luigi).
FICHA_CORTE = float(os.environ.get('ML_FICHA_CORTE', '6'))  # 02/12 (Rodrigo): 6
IMG_BASE = 0          # imagens já gastas no pedido antes deste run
REFACOES_CONF = [0]   # refações pedidas pela conferência visual neste run
CONF_RES = {}         # 11/12: resultado da conferência de cena por imagem (nota, problemas) para a trava de ilustrações
def mundo_de(h):
    # 11/12 (Rodrigo, ML-SZNGBK): o trenó mudou de formato entre páginas; objeto recorrente tem descrição fixa e vai em toda imagem
    o = str(h.get('objetos_visuais_en') or '').strip()
    return (h.get('mundo_visual_en') or '') + (f' RECURRING OBJECTS, always drawn exactly like this on every page (same shape, color and details): {o}' if o else '')
REFACOES_MAX = 0      # 13/12 (Rodrigo): sem refação automática; a conferência só aponta e ele decide no painel (era 6)
def imgs_gastas(): return IMG_BASE + sum(int(x.get('img') or 0) for x in USO.values())
def uso(model, tin=0, tout=0, n=1, img=0):
    u = USO.setdefault(model, {'in': 0, 'out': 0, 'n': 0, 'img': 0})
    u['in'] += int(tin or 0); u['out'] += int(tout or 0); u['n'] += n; u['img'] += img
def uso_resp(r):
    for x in (r or {}).get('usage') or []: uso(x.get('model', '?'), x.get('in'), x.get('out'), img=int(x.get('img') or 0))
    return r
def api(path, body=None, method=None, raw=None, ctype=None, tries=3, timeout=300):
    if path == '/admin/api/imagem' and imgs_gastas() >= IMG_TETO:
        raise RuntimeError(f'teto de {IMG_TETO} imagens do pedido atingido ({imgs_gastas()} gastas): refaça só a imagem ruim (capa/il_N) ou suba ML_IMG_TETO')
    for k in range(tries):
        try:
            data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
            h = {'authorization': oidc() if AUTH == 'oidc' else AUTH, 'user-agent': 'MinhaLenda-Executor/1.0'}
            if data is not None: h['content-type'] = ctype or 'application/json'
            r = urllib.request.urlopen(urllib.request.Request(SITE + path, data=data, headers=h, method=method or ('POST' if data is not None else 'GET')), timeout=timeout)
            return json.loads(r.read() or b'{}')
        except urllib.error.HTTPError as e:
            msg = e.read()[:400].decode(errors='ignore')
            if k == tries - 1 or e.code in (400, 401, 403, 404): raise RuntimeError(f'{path} {e.code} {msg}')
        except Exception as e:
            if k == tries - 1: raise
        time.sleep(4 * (k + 1))

def log(*a, privado=False):
    if PUBLICO and privado: a = a[:1] + ('[detalhes omitidos no log público]',)
    print(time.strftime('%H:%M:%S'), *a, flush=True)

# ---------------- história ----------------
# ML-QUAL-01 Lote A (20/11): guarda todas as versões com a crítica e entrega a melhor (A3); falha de estrutura ou de papel
# refaz o PLANO, não só o texto (A5); se a melhor ainda tiver gate falso ou média < 7,5, o livro não sai (A4: status revisar).
GATES_ESTRUTURA = ('gate_papel_ok', 'gate_protagonismo_ok', 'gate_final_ok', 'gate_estrutura_ok')  # Lote C: derivados do checklist
NOTA_MIN = 7.5
def _gates_falsos(c): return [k for k, v in (c or {}).items() if k.startswith('gate_') and v is False]
def _media(c): return float((c or {}).get('media') or 0)
def _melhor(versoes):
    sem_gate = [v for v in versoes if not _gates_falsos(v['crit'])]
    if sem_gate: return max(sem_gate, key=lambda v: (v['aprovada'], _media(v['crit'])))
    return min(versoes, key=lambda v: (len(_gates_falsos(v['crit'])), -_media(v['crit'])))
def _estrutural(c):
    return any((c or {}).get(g) is False for g in GATES_ESTRUTURA) or float(((c or {}).get('notas') or {}).get('estrutura', 10) or 10) < 7
def _nota_min(c):
    # Lote C (22/11): com checklist, as 4 notas têm âncora; trava se a MENOR ficar abaixo de 6,5. Crítica antiga: média < 7,5.
    if (c or {}).get('checklist'):
        ns = [float(x) for x in ((c or {}).get('notas') or {}).values() if str(x).replace('.', '', 1).isdigit()]
        return min(ns) if ns else 0
    return _media(c) - 1  # média 7,5 → 6,5
def _travado(v): return not v['aprovada'] and (bool(_gates_falsos(v['crit'])) or _nota_min(v['crit']) < 6.5)

def _rodada(dna, versoes, max_rev):
    pl = uso_resp(api('/admin/api/plano', dna))
    if 'plan' not in pl: raise RuntimeError('motor/plano: ' + str(pl.get('erro') or pl)[:300])
    plan = pl['plan']
    tx = uso_resp(api('/admin/api/texto', {'dna': dna, 'plan': plan}))
    if 'txt' not in tx: raise RuntimeError('motor/texto: ' + str(tx.get('erro') or tx)[:300])
    montar = lambda: {**plan, 'paginas': tx['txt'].get('paginas') or [], 'gancho_proximo': tx['txt'].get('gancho_proximo') or ''}
    cr = uso_resp(api('/admin/api/critica', {'dna': dna, 'h': montar()})); rev = 0
    versoes.append({'h': montar(), 'crit': cr.get('crit') or {}, 'aprovada': bool(cr.get('aprovada')), 'probs': cr.get('probs') or [], 'plano': len([v for v in versoes if v.get('rev') == 0]) + 1, 'rev': 0})
    longo = lambda: any('Texto longo' in str(x) for x in (cr.get('probs') or []))
    # tamanho travado por faixa (09/10): texto longo ganha uma revisão a mais só para cortar
    while not cr.get('aprovada') and rev < (max_rev + 1 if longo() else max_rev):
        tx = uso_resp(api('/admin/api/texto', {'dna': dna, 'plan': plan, 'rev': {'probs': cr.get('probs'), 'anterior': tx['txt'].get('paginas')}}))
        cr = uso_resp(api('/admin/api/critica', {'dna': dna, 'h': montar()})); rev += 1
        versoes.append({'h': montar(), 'crit': cr.get('crit') or {}, 'aprovada': bool(cr.get('aprovada')), 'probs': cr.get('probs') or [], 'plano': versoes[-1]['plano'], 'rev': rev})
    return versoes[-1]

def escrever(dna):
    versoes = []
    ult = _rodada(dna, versoes, 2 if dna.get('enredo_livre') else 1)
    best = _melhor(versoes)
    # A5/A4: falha de estrutura ou trava → 1 tentativa com PLANO novo, passando os problemas como pedido do editor
    if not best['aprovada'] and (_estrutural(best['crit']) or _travado(best)):
        probs = '; '.join(str(x) for x in (best['probs'] or [])[:8])[:1100]
        dna2 = {**dna, 'ajuste_editor': ((dna.get('ajuste_editor') + ' | ') if dna.get('ajuste_editor') else '') + 'O roteiro anterior foi reprovado por estrutura. Refaça o plano corrigindo: ' + probs}
        log('replanejando:', 'gates', _gates_falsos(best['crit']), '| média', _media(best['crit']), privado=True)
        _rodada(dna2, versoes, 1)
        best = _melhor(versoes)
    h = best['h']
    reais = [e['nome'].lower() for e in dna.get('elenco') or []]
    for e in h.get('elenco_visual') or []:
        if any(n.split(' ')[-1] in str(e.get('nome', '')).lower() for n in reais): e['real'] = True
    if dna.get('dedicatoria'): h['dedicatoria'] = dna['dedicatoria']
    notas = [f"p{v['plano']}r{v['rev']}={_media(v['crit'])}{'*' if v['aprovada'] else ''}{'!' + ','.join(_gates_falsos(v['crit'])) if _gates_falsos(v['crit']) else ''}" for v in versoes]
    escolhida = f"p{best['plano']}r{best['rev']}"
    log('texto ok:', h.get('titulo'), '| páginas', len(h['paginas']), '| versões', ' '.join(notas), '| saiu', escolhida, privado=True)
    crit = {**(best['crit'] or {}), 'versoes': notas, 'escolhida': escolhida}
    trava = None
    if _travado(best):
        trava = {'media': _media(best['crit']), 'gates': {k: v for k, v in (best['crit'] or {}).items() if k.startswith('gate_')},
                 'problemas': [str(x)[:240] for x in (best['probs'] or [])[:10]], 'versoes': len(versoes), 'notas': notas, 'escolhida': escolhida}
    return h, crit, trava

# ---------------- imagens ----------------
def jpeg_b64(b64, maxw=768, q=86):
    im = Image.open(io.BytesIO(base64.b64decode(b64))).convert('RGB'); im.thumbnail((maxw, maxw))
    o = io.BytesIO(); im.save(o, 'JPEG', quality=q); return base64.b64encode(o.getvalue()).decode()

# 10/12: fotos extras do Sob Medida (pai, mãe…): [{"nomes": ["Raíssa", "Mamãe"], "papel": "mãe", "foto": b64}]. Quem tem foto aparece de rosto.
ROSTOS = []
def rostos_de(elenco):
    out = []
    for e in elenco or []:
        n = str(e.get('nome') or '').lower()
        for r in ROSTOS:
            if n and any(a and (a.lower() in n or n in a.lower()) for a in r.get('nomes') or []):
                out.append({'nome': e.get('nome'), 'papel': r.get('papel') or '', 'foto': r['foto']}); break
    return out[:2]

def ilustrar(h, dna, foto, estilo, od, ficha=None, coprot=None):
    # ficha do herói: gerada da foto no livro 1; no Clube, os livros seguintes reaproveitam a do livro 1 (a foto já foi apagada)
    if not ficha:
        # 25/11 (Rodrigo): a ficha é a base de todas as páginas. Confere a semelhança DELA antes de desenhar o resto:
        # nota < 7 refaz só a ficha (1 vez, com a diferença apontada) e segue com a melhor. Evita refazer o livro inteiro no fim.
        melhor, nota_m, nota_ficha = None, -1, None
        dica = ''
        for tent in range(2):
            fig = (h.get('figurino_heroi_en') or '') + (f'. FIX the likeness, must follow: {dica}' if dica else '')
            f = uso_resp(api('/admin/api/imagem', {'tipo': 'ficha', 'foto': foto, 'estilo': estilo, 'figurino': fig, 'nome': dna['nome']}))
            cand = jpeg_b64(f['img'])
            try:
                sm = uso_resp(api('/admin/api/semelhanca_img', {'foto': jpeg_b64(foto.split(',')[-1], 1024, 85), 'imgs': [{'nome': 'ficha.jpg', 'data': cand}], 'nome': dna.get('nome'), 'idade': dna.get('idade')}, tries=1, timeout=120))
                nota = float(sm.get('nota') or 0)
            except Exception as e:
                log('semelhança da ficha indisponível', type(e).__name__); melhor = cand; nota_ficha = None; break
            log('ficha', tent, 'semelhança', nota, privado=True)
            if nota > nota_m: melhor, nota_m = cand, nota
            if nota >= FICHA_CORTE: break
            dica = str(sm.get('diferencas') or 'face, hair and skin must match the photo')[:300]
        ficha = melhor; nota_ficha = nota_m if nota_m >= 0 else None
        h['_nota_ficha'] = nota_ficha
    (od / 'ficha.jpg').write_bytes(base64.b64decode(ficha))
    # co-protagonistas (01/11): cada irmão ganha a própria ficha (da foto dele) e aparece de rosto em todas as cenas
    herois = []
    for k, c in enumerate(coprot or []):
        fc = c.get('ficha')
        if not fc:
            r = uso_resp(api('/admin/api/imagem', {'tipo': 'ficha', 'foto': c['foto'], 'estilo': estilo, 'figurino': c.get('figurino') or h.get('figurino_heroi_en'), 'nome': c['nome']}))
            fc = jpeg_b64(r['img'])
        (od / f'ficha_{k + 2}.jpg').write_bytes(base64.b64decode(fc))
        herois.append({'nome': c['nome'], 'ficha': fc})
    nomes_her = [x['nome'].lower() for x in herois]
    ev = [e for e in (h.get('elenco_visual') or []) if str(e.get('nome', '')).lower() not in nomes_her]
    def quem_de(nomes): return [e for e in ev if any(n and e.get('nome') and (e['nome'] in n or n in e['nome']) for n in (nomes or []))][:2]
    jobs = [('capa', {'tipo': 'capa', 'cena': h.get('capa_cena_en'), 'elenco': [e for e in ev if not e.get('real')][:1]})]
    for i, il in enumerate((h.get('ilustracoes') or [])[:5]):
        jobs.append((f'il_{i + 1}', {'tipo': 'pagina', 'cena': il.get('cena_en'), 'elenco': quem_de(il.get('quem')), 'pagina': il.get('pagina')}))
    def run(j):
        nome, extra = j; pagina = extra.pop('pagina', None); conserto = ''
        for tent in range(3):
            try:
                body = {**extra, 'foto': foto, 'ficha': ficha, 'estilo': estilo, 'figurino': h.get('figurino_heroi_en'), 'mundo': mundo_de(h), 'nome': dna['nome'], 'objeto': dna.get('objeto') or '', 'herois': herois}
                if ROSTOS and extra.get('tipo') == 'pagina': body['rostos'] = rostos_de(extra.get('elenco'))
                if conserto: body['cena'] = f"{body.get('cena') or ''}. FIX these defects of the previous attempt: {conserto}"
                r = uso_resp(api('/admin/api/imagem', body, tries=1))
                im = Image.open(io.BytesIO(base64.b64decode(r['img']))).convert('RGB'); im.thumbnail((1600, 1600))
                im.save(od / f'{nome}.jpg', 'JPEG', quality=87, optimize=True, progressive=True)
                # conferência visual (22/10): objeto duplicado, criança repetida, gente a mais, mãos, texto. Uma nova tentativa no máximo.
                if tent <= 2:
                    try:
                        # 29/11: manda o texto da página para a conferência pegar cena que contradiz a história (ML-58N3EP, il_4)
                        pg_ = (h.get('paginas') or []); pn_ = int(pagina) if str(pagina or '').isdigit() else 0; tp_ = pg_[pn_ - 1] if 0 < pn_ <= len(pg_) else ''
                        tp_ = tp_.get('texto', '') if isinstance(tp_, dict) else str(tp_ or '')
                        cf_ = uso_resp(api('/admin/api/conferir_imagem', {'img': jpeg_b64(base64.b64encode((od / f'{nome}.jpg').read_bytes()).decode(), 1024, 82), 'cena': (extra.get('cena') or '') + (f" Recurring objects must match: {h.get('objetos_visuais_en')}" if h.get('objetos_visuais_en') else ''), 'texto': tp_, 'nome': ', '.join([dna['nome']] + [x['nome'] for x in herois]), 'herois_n': len(herois), 'objeto': dna.get('objeto') or '', 'extras': len(extra.get('elenco') or []), 'com_rosto': [x['nome'] for x in (body.get('rostos') or [])]}, tries=1, timeout=120))
                        ruim = not cf_.get('ok') and bool(cf_.get('problemas'))
                        CONF_RES[nome] = {'pagina': pagina, 'nota': cf_.get('nota'), 'ok': not ruim, 'problemas': cf_.get('problemas') or [], 'problemas_pt': cf_.get('problemas_pt') or [], 'tentativas': tent + 1}
                        if ruim and tent < 2 and REFACOES_CONF[0] < REFACOES_MAX:
                            REFACOES_CONF[0] += 1
                            conserto = '; '.join(dict.fromkeys((conserto.split('; ') if conserto else []) + cf_['problemas'])); log('conferência pediu nova versão de', nome, cf_.get('problemas'), privado=True); continue
                    except Exception as e: log('conferência indisponível', type(e).__name__)
                return nome, pagina
            except Exception as e:
                log('imagem falhou', nome, tent, str(e)[:160]); time.sleep(5)
        return None, pagina
    with cf.ThreadPoolExecutor(3) as ex: res = list(ex.map(run, jobs))
    if not (od / 'capa.jpg').exists(): raise RuntimeError('capa não foi gerada')
    ilus = [{'pagina': int(p), 'arquivo': f'{n}.jpg'} for n, p in res if n and n != 'capa' and p]
    log('imagens ok:', 1 + len(ilus))
    return ilus

def marcador(h, dna, dados, foto, estilo, od):
    """Marcador de página do Clube (22/10): tirinha de 3 quadros (1 imagem) + moldura e citação fixas. Nunca derruba o livro."""
    try:
        ro = uso_resp(api('/admin/api/tirinha', {'h': {'titulo': h.get('titulo'), 'paginas': h.get('paginas')}, 'nome': dna['nome'], 'idade': dna.get('idade')}))
        ficha = base64.b64encode((od / 'ficha.jpg').read_bytes()).decode()
        im = None
        for tent in range(2):
            try:
                r = uso_resp(api('/admin/api/imagem', {'tipo': 'tirinha', 'quadros': ro['quadros'], 'foto': foto, 'ficha': ficha, 'estilo': estilo, 'figurino': h.get('figurino_heroi_en'), 'nome': dna['nome']}, tries=1))
                im = base64.b64decode(r['img']); break
            except Exception as e: log('tirinha falhou', tent, str(e)[:160]); time.sleep(5)
        if not im: return []
        (od / 'tirinha.png').write_bytes(im)
        n = int(((dados.get('clube') or {}).get('livro')) or 1)
        return marcador_mod.montar(od, dna['nome'], n, od / 'tirinha.png', [q['fala'] for q in ro['quadros']], titulo=ro.get('titulo') or '', log=log)
    except Exception as e:
        log('marcador falhou', type(e).__name__, str(e)[:200]); return []

# PDF, páginas, impressão e gráfica: ver livro.py (diagramação única, 14/10/2026)

# ---------------- áudio ----------------
KEY = None
TTS_PID = None
# 14/12 (CMO-ML-027, Rodrigo 10/12): os livros seguem no Gemini TTS pago, sem desperdício.
# Modelo por variável para a troca só acontecer depois que o Rodrigo ouvir a comparação (o 2.5 Flash TTS custa metade).
# O hash do 3.1 continua o mesmo de antes, para o cache por trecho que já está no R2 seguir valendo.
TTS_MODELO = os.environ.get('ML_TTS_MODELO', 'gemini-2.5-flash-preview-tts')
TTS_MODELOS_OK = ('gemini-3.1-flash-tts-preview', 'gemini-2.5-flash-preview-tts')
if TTS_MODELO not in TTS_MODELOS_OK: raise SystemExit(f'modelo de voz fora da lista: {TTS_MODELO}')
TTS_TENTATIVAS = 4          # por trecho: 2 com o estilo, 1 sem, e a última em duas metades (era 6 até 14/12)
TTS_CHAMADAS = [0]          # chamadas pagas ao TTS neste pedido (com ou sem áudio de volta)
TTS_TETO = [0]              # definido em narrar(): trechos + folga; acima disso o pedido para e só o que faltou é refeito depois
TTS_LOCK = threading.Lock()
TTS_EM_CURSO = {}           # mesmo trecho pedido duas vezes no mesmo processo espera o primeiro, não chama de novo
LEXICO = json.loads((HERE / 'pronuncia.json').read_text(encoding='utf-8')) if (HERE / 'pronuncia.json').exists() else {}
def pronuncia_lexico(t):
    # CMO-ML-029: nome/termo estrangeiro vai para a voz como se lê; o texto do livro não muda. Base: CMO\fabrica\lexico.json (seção minhalenda)
    for x in LEXICO.get('minhalenda', []):
        try: t = re.sub(x['re'], x['gemini'], t)
        except (re.error, KeyError): pass
    return t
def _tts_chamada():
    with TTS_LOCK:
        if TTS_TETO[0] and TTS_CHAMADAS[0] >= TTS_TETO[0]:
            raise RuntimeError(f'teto de narração do pedido atingido ({TTS_CHAMADAS[0]} chamadas): os trechos prontos ficaram guardados; rode de novo para narrar só o que faltou')
        TTS_CHAMADAS[0] += 1
def tts(text, voice):
    with TTS_LOCK:
        ev = TTS_EM_CURSO.get((text, voice))
        dono = ev is None
        if dono: ev = TTS_EM_CURSO[(text, voice)] = threading.Event()
    if not dono:
        ev.wait()
        return tts(text, voice)
    try: return _tts(text, voice)
    finally:
        with TTS_LOCK: TTS_EM_CURSO.pop((text, voice), None)
        ev.set()
def _tts(text, voice):
    chave = 'gemini-3.1-flash-tts-preview' if TTS_MODELO == 'gemini-3.1-flash-tts-preview' else TTS_MODELO
    h = hashlib.sha1(f'{chave}|{voice}|{ESTILO_TTS}|{text}'.encode()).hexdigest()[:16]; c = CACHE / f'{h}.wav'
    # 25/11: o cache local some a cada run do Actions; cada ajuste re-narrava o livro inteiro (Ayla: 6x).
    # Agora cada trecho fica guardado no R2 do pedido (tts-<hash>.wav) e só o trecho que mudou vai à IA.
    if not c.exists() and TTS_PID:
        try: baixar(TTS_PID, f'tts-{h}.wav', c, tentativas=1)
        except Exception: c.unlink(missing_ok=True)
    novo = not c.exists()
    if not c.exists():
        body = {"contents": [{"parts": [{"text": f"{ESTILO_TTS} {text}"}]}], "generationConfig": {"responseModalities": ["AUDIO"], "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice}}}}}
        # 06/12 (ML-AN8FR8): o TTS às vezes devolve candidato sem áudio várias vezes seguidas e o pedido inteiro falhava.
        # 14/12: TTS_TENTATIVAS por trecho (da 3ª em diante sem o prefixo de estilo; na última, duas metades) e teto por pedido.
        U = TTS_TENTATIVAS - 1
        for k in range(TTS_TENTATIVAS):
            try:
                if k == U and len(text) > 120:
                    fr = re.split(r'(?<=[.!?…])\s+', text.strip()); m = max(1, len(fr) // 2)
                    a, b = tts(' '.join(fr[:m]), voice), tts(' '.join(fr[m:]), voice)
                    with wave.open(str(a), 'rb') as wa, wave.open(str(b), 'rb') as wb:
                        prm = wa.getparams(); da = wa.readframes(wa.getnframes()); db = wb.readframes(wb.getnframes())
                    with wave.open(str(c), 'wb') as w:
                        w.setparams(prm); w.writeframes(da + bytes(2 * int(prm.framerate * 0.35)) + db)
                    log('tts em duas metades'); break
                bd = body if k < 2 else {**body, "contents": [{"parts": [{"text": text}]}]}
                _tts_chamada()
                if KEY:
                    r = json.load(urllib.request.urlopen(urllib.request.Request(f'https://generativelanguage.googleapis.com/v1beta/models/{TTS_MODELO}:generateContent', data=json.dumps(bd).encode(), headers={'content-type': 'application/json', 'x-goog-api-key': KEY}), timeout=240))
                else:
                    r = api('/admin/api/tts', {'model': TTS_MODELO, 'body': bd}, tries=1, timeout=240)
                um = r.get('usageMetadata') or {}; uso(TTS_MODELO, um.get('promptTokenCount'), um.get('candidatesTokenCount'))
                cand = (r.get('candidates') or [{}])[0]
                if not (cand.get('content') or {}).get('parts'):
                    raise RuntimeError(f"sem áudio: {cand.get('finishReason')} {str(r.get('promptFeedback') or '')[:60]}")
                p = cand['content']['parts'][0]['inlineData']; pcm = base64.b64decode(p['data'])
                if len(pcm) < 24000: raise RuntimeError('áudio vazio')
                rate = int(p.get('mimeType', '').split('rate=')[1].split(';')[0]) if 'rate=' in p.get('mimeType', '') else 24000
                with wave.open(str(c), 'wb') as w: w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate); w.writeframes(pcm)
                break
            except Exception as e:
                if k == U or 'teto de narração' in str(e): raise
                log('tts tenta de novo', str(e)[:120]); time.sleep(5 * (k + 1))
    if novo and TTS_PID:
        try: api(f'/admin/api/pedido/{TTS_PID}/arquivo/tts-{h}.wav', raw=c.read_bytes(), method='PUT', ctype='audio/wav', timeout=300)
        except Exception as e: log('tts cache R2 falhou', str(e)[:80])
    return c

def dur(f): return float(subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0', str(f)], capture_output=True, text=True).stdout)

def narrar(h, dna, od):
    global TTS_PID; TTS_PID = od.name if str(od.name).startswith('ML-') else None
    voice, tempo = VOZ[str(dna.get('fase', '1'))]
    nome = livro_mod.nomes_todos(dna)
    abre = f"Minha Lenda apresenta: {h.get('titulo','')}. Uma história criada especialmente para {nome}."
    fecha = (f"Esta lenda foi criada especialmente para {nome}. E a aventura continua: a próxima história já está esperando. "
             "Para criar outra, é só visitar minha lenda ponto com ponto bê érre. Até a próxima lenda!")
    partes = []
    for i, p in enumerate(h['paginas']):
        t = (f"{p['capitulo']}. " if p.get('capitulo') else '') + str(p.get('texto', ''))
        if i == 0 and not p.get('capitulo'): t = f"{h.get('titulo','')}. {t}"
        partes.append(t)
    g = str(h.get('gancho_proximo') or '').strip()
    if g and '?' not in g[-3:]: g += ' O que será que vem por aí?'
    teaser = f"Ei… ainda está aí? Então escute só, bem baixinho: {g}" if g else ''
    # pronúncia (01/11): grafia só para a voz, ex. {"Matteo": "Matéo"}; o texto do livro não muda
    pron = dna.get('pronuncia') or {}
    def fala(t):
        for a, b in pron.items(): t = re.sub(r'\b' + re.escape(a) + r'\b', b, t)
        return pronuncia_lexico(t)
    trechos = [abre] + partes + [fecha] + ([teaser] if teaser else [])
    # teto por pedido (CMO-ML-027): todos os trechos + 30% de folga (mín. 6). Variável ML_TTS_TETO sobe o teto num caso específico.
    TTS_CHAMADAS[0] = 0; TTS_TETO[0] = int(os.environ.get('ML_TTS_TETO') or (len(trechos) + max(6, len(trechos) * 3 // 10)))
    try:
        with cf.ThreadPoolExecutor(4) as ex:
            wavs = list(ex.map(lambda t: tts(fala(t), voice), trechos))
    finally:
        log('narração:', TTS_CHAMADAS[0], 'chamadas pagas para', len(trechos), 'trechos | teto', TTS_TETO[0], '| modelo', TTS_MODELO)
    wt = wavs.pop() if teaser else None
    tmp = pathlib.Path(tempfile.mkdtemp(dir=od))
    std = ['-ar', '44100', '-ac', '2']
    af = (f'rubberband=tempo={tempo}:pitchq=quality,' if tempo != 1 else '') + 'aresample=44100'
    segs = []
    for i, w in enumerate(wavs[1:-1]):
        o = tmp / f'p{i:03d}.wav'
        subprocess.run(['ffmpeg', '-v', 'error', '-y', '-i', str(w), '-af', af + ',apad=pad_dur=0.9', *std, str(o)], check=True); segs.append(o)
    ab = tmp / 'abre.wav'; fe = tmp / 'fecha.wav'
    subprocess.run(['ffmpeg', '-v', 'error', '-y', '-i', str(wavs[0]), '-af', 'aresample=44100', *std, str(ab)], check=True)
    subprocess.run(['ffmpeg', '-v', 'error', '-y', '-i', str(wavs[-1]), '-af', 'aresample=44100', *std, str(fe)], check=True)
    li = dur(ab) + 2.4
    subprocess.run(['ffmpeg', '-v', 'error', '-y', '-stream_loop', '4', '-i', str(MUSICA), '-t', str(li + 2.2), '-af', f"volume=0.14,afade=t=in:d=0.8,afade=t=out:st={li}:d=2", *std, str(tmp / 'bed.wav')], check=True)
    subprocess.run(['ffmpeg', '-v', 'error', '-y', '-i', str(tmp / 'bed.wav'), '-i', str(ab), '-filter_complex', '[1]adelay=700|700[v];[0][v]amix=inputs=2:duration=first:normalize=0[o]', '-map', '[o]', *std, str(tmp / 'intro.wav')], check=True)
    lo = dur(fe)
    subprocess.run(['ffmpeg', '-v', 'error', '-y', '-stream_loop', '2', '-i', str(MUSICA), '-t', str(lo + 10), '-af', f"volume='if(lt(t,{lo + 0.8}),0.12,1)':eval=frame,afade=t=in:d=0.6,afade=t=out:st={lo + 6.5}:d=3.5", *std, str(tmp / 'bed2.wav')], check=True)
    subprocess.run(['ffmpeg', '-v', 'error', '-y', '-i', str(tmp / 'bed2.wav'), '-i', str(fe), '-filter_complex', '[1]adelay=400|400[v];[0][v]amix=inputs=2:duration=first:normalize=0[o]', '-map', '[o]', *std, str(tmp / 'outro.wav')], check=True)
    ordem = [tmp / 'intro.wav'] + segs + [tmp / 'outro.wav']
    if wt:  # depois da propaganda, a narração volta para o teaser da próxima aventura, com a trilha baixinha
        tv = tmp / 'teaser_v.wav'
        subprocess.run(['ffmpeg', '-v', 'error', '-y', '-i', str(wt), '-af', (f'rubberband=tempo={tempo}:pitchq=quality,' if tempo != 1 else '') + 'aresample=44100', *std, str(tv)], check=True)
        lt = dur(tv)
        subprocess.run(['ffmpeg', '-v', 'error', '-y', '-stream_loop', '3', '-i', str(MUSICA), '-t', str(lt + 4.5), '-af', f"volume=0.09,afade=t=in:d=1.2,afade=t=out:st={lt + 1.6}:d=2.8", *std, str(tmp / 'bed3.wav')], check=True)
        subprocess.run(['ffmpeg', '-v', 'error', '-y', '-i', str(tmp / 'bed3.wav'), '-i', str(tv), '-filter_complex', '[1]adelay=900|900[v];[0][v]amix=inputs=2:duration=first:normalize=0[o]', '-map', '[o]', *std, str(tmp / 'teaser.wav')], check=True)
        ordem.append(tmp / 'teaser.wav')
    marcas, t = [], dur(tmp / 'intro.wav')
    for s in segs: marcas.append(round(t, 2)); t += dur(s)
    extra = {'fim': round(t, 2)}
    if wt: extra['teaser'] = round(t + dur(tmp / 'outro.wav'), 2)
    lst = tmp / 'lista.txt'; lst.write_text(''.join(f"file '{p}'\n" for p in ordem))
    subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'concat', '-safe', '0', '-i', str(lst), '-af', 'loudnorm=I=-16:TP=-1.5:LRA=9', '-ar', '44100', '-b:a', '128k', str(od / 'audiolivro.mp3')], check=True)
    # loudnorm de duas passadas não muda o tempo: as marcas continuam válidas
    log('áudio ok:', round(dur(od / 'audiolivro.mp3') / 60, 1), 'min')
    return marcas, extra

def subir(pid, od, nomes):
    for n in nomes:
        ct = 'application/pdf' if n.endswith('.pdf') else 'audio/mpeg' if n.endswith('.mp3') else 'text/plain; charset=utf-8' if n.endswith('.txt') else 'application/json' if n.endswith('.json') else 'image/jpeg'
        # 11/12: um 500 (1101) do Worker no meio do upload derrubava o ajuste inteiro; agora tenta 4 vezes
        for k in range(4):
            try: api(f'/admin/api/pedido/{pid}/arquivo/{n}', raw=(od / n).read_bytes(), method='PUT', ctype=ct, timeout=600); break
            except Exception as e:
                if k == 3: raise
                log('upload falhou, tentando de novo:', n, str(e)[:80]); time.sleep(5 * (k + 1))

def baixar(pid, nome, dst, tentativas=3):
    for k in range(tentativas):
        try:
            h = {'authorization': oidc() if AUTH == 'oidc' else AUTH, 'user-agent': 'MinhaLenda-Executor/1.0'}
            dst.write_bytes(urllib.request.urlopen(urllib.request.Request(f'{SITE}/admin/api/pedido/{pid}/arquivo/{nome}', headers=h), timeout=120).read()); return
        except Exception:
            if k == tentativas - 1: raise
            time.sleep(4)

def sem_assinatura_dupla(s):
    # 13/12 (ML-D4DY6F): "Um beijão de tia Karol" + parágrafo "tia Karol" saía com a assinatura duas vezes
    if not s: return s
    partes = re.split(r'\n\s*\n', str(s))
    if len(partes) < 2: return s
    norm = lambda x: unicodedata.normalize('NFD', x.lower()).encode('ascii', 'ignore').decode()
    antes = norm(' '.join(partes[:-1]))[-90:]
    fracas = {'com', 'amor', 'beijos', 'beijo', 'carinho', 'abraco', 'dos', 'das', 'seus', 'suas', 'sua', 'seu', 'para', 'voce'}
    fortes = [w for w in re.findall(r'[a-z]{3,}', norm(partes[-1])) if w not in fracas]
    return '\n\n'.join(partes[:-1]) if fortes and all(w in antes for w in fortes) else s

def rediagramar(pid):
    """Refaz só a diagramação (livro, PDFs, páginas e kit da gráfica) de um pedido entregue, com o texto e as ilustrações que já existem."""
    p = api(f'/admin/api/pedido/{pid}')
    r = json.loads(p.get('resultado_json') or '{}'); lv = r.get('livro') or {}
    if not lv.get('paginas'): raise RuntimeError('pedido sem livro para rediagramar')
    dados = json.loads(p['dados_json']); dna = dados['dna']
    if dados.get('dedicatoria'): dna['dedicatoria'] = sem_assinatura_dupla(dados['dedicatoria'])
    od = OUT / pid; od.mkdir(parents=True, exist_ok=True)
    ilus = lv.get('ilustracoes') or []
    for n in ['capa.jpg'] + [x['arquivo'] for x in ilus]: baixar(pid, n, od / n)
    h = {'titulo': lv.get('titulo'), 'dedicatoria': sem_assinatura_dupla(lv.get('dedicatoria')), 'gancho_proximo': lv.get('gancho_proximo'), 'paginas': lv['paginas']}
    d = livro_mod.montar(h, ilus, dna, od, pid=pid, pedido=p, log=log)
    subir(pid, od, ['livro.pdf', 'imprimir-livreto-a4.pdf', 'imprimir-a4.pdf'] + d['folhas'] + d['kit'])
    api(f'/admin/api/pedido/{pid}', {'resultado_merge': {'folhas': len(d['folhas']), 'folha_de': d['folha_de'], 'grafica': d['kit'], 'diagramacao': 2}})
    log(pid, 'REDIAGRAMADO', len(d['folhas']), 'páginas')

RE_ROUPA_CENA = r"\s+in (?:her|his) (?:[\w-]+ ){0,6}?(?:dress|outfit|clothes|shirt|t-shirt|pants|skirt|overalls|costume|pajamas)(?: and (?:[\w-]+ ){0,4}?(?:sneakers|shoes|boots|sandals))?\b"

def ajustar(pid):
    """Ajuste por reclamação (22/10): o editor escreve o que mudar no admin. 'texto' reescreve a história com a instrução
    (mantém as ilustrações) e refaz diagramação e narração; 'capa'/'il_N' regera só aquela imagem a partir da ficha do herói."""
    p = api(f'/admin/api/pedido/{pid}')
    r = json.loads(p.get('resultado_json') or '{}'); aj = r.get('ajuste') or {}; lv = r.get('livro') or {}
    alvo, instr = aj.get('alvo'), str(aj.get('instrucao') or '').strip()
    if not alvo or not instr: raise RuntimeError('pedido sem ajuste pendente')
    dados = json.loads(p['dados_json']); dna = dados['dna']; estilo = dados.get('estilo') or 'pintura'
    if dados.get('competencia'): dna['competencia'] = dados['competencia']
    if dados.get('dedicatoria'): dna['dedicatoria'] = sem_assinatura_dupla(dados['dedicatoria'])
    od = OUT / pid; od.mkdir(parents=True, exist_ok=True)
    baixar(pid, 'historia.json', od / 'historia.json')
    h = json.loads((od / 'historia.json').read_text(encoding='utf-8'))
    ilus = lv.get('ilustracoes') or []
    for n in ['capa.jpg'] + [x['arquivo'] for x in ilus]: baixar(pid, n, od / n)
    USO.clear(); extra = {}; REFACOES_CONF[0] = 0; CONF_RES.clear()
    global IMG_BASE; IMG_BASE = sum(int(x.get('img') or 0) for x in (r.get('uso') or {}).values())
    refaz_tudo = alvo == 'ilustracoes' or (alvo == 'multi' and json.loads(instr or '{}').get('ilustracoes'))
    global IMG_TETO
    if aj.get('forcar'):
        # 29/11 (ML-58N3EP): o teto vale para refações automáticas; refazer as 7 a pedido do editor, confirmado no painel, ganha
        # orçamento próprio desta rodada (7 + até 2 da conferência). O custo continua somando no pedido.
        IMG_TETO = max(IMG_TETO, IMG_BASE + 9)
    if refaz_tudo and IMG_BASE + 7 > IMG_TETO:
        raise RuntimeError(f'refazer as 7 imagens passaria do teto ({IMG_BASE} já gastas, teto {IMG_TETO}): use capa/il_N só nas imagens com defeito')
    texto_mudou = alvo == 'texto'
    if alvo == 'multi':
        # 22/11: correção do editor num passo só, sem IA no texto: {"trocas": [["de", "para"]], "imagens": {"il_1": "correção"}, "capa": "correção"}
        cfg = json.loads(instr)
        for de, para in cfg.get('trocas') or []:
            # vale para o livro inteiro (páginas, gancho, roteiro, elenco visual), não só para o texto lido
            s = json.dumps(h, ensure_ascii=False)
            if de not in s: raise RuntimeError(f'troca não encontrada no livro: {de[:60]}')
            if any(de in str(pg.get('texto', '')) for pg in h['paginas']) or de in str(h.get('gancho_proximo', '')): texto_mudou = True
            h = json.loads(s.replace(json.dumps(de, ensure_ascii=False)[1:-1], json.dumps(para, ensure_ascii=False)[1:-1]))
        if dna.get('dedicatoria'): h['dedicatoria'] = dna['dedicatoria']
        if cfg.get('figurino'):
            # a roupa nova vale também nas cenas: tira "in her <roupa antiga>" que o roteiro escreveu (pedido ML-58N3EP)
            for il in (h.get('ilustracoes') or []): il['cena_en'] = re.sub(RE_ROUPA_CENA, "", il.get('cena_en') or '')
            h['capa_cena_en'] = re.sub(RE_ROUPA_CENA, "", h.get('capa_cena_en') or '')
        if cfg.get('figurino'): h['figurino_heroi_en'] = str(cfg['figurino'])  # 29/11: troca o figurino inteiro (ex.: roupa da foto)
        h['figurino_heroi_en'] = re.sub(r'\s*with [^,;.]*\bhair\b[^,;.]*', '', h.get('figurino_heroi_en') or '').strip()
        (od / 'historia.json').write_text(json.dumps(h, ensure_ascii=False, indent=1), encoding='utf-8')
        for k, corr in (cfg.get('cenas') or {}).items():
            il = (h.get('ilustracoes') or [])[int(k) - 1]; il['cena_en'] = f"{il.get('cena_en')}. EDITOR CORRECTION, must follow: {corr}"
        if cfg.get('ilustracoes'):
            # refaz ficha, capa e todas as ilustrações a partir da foto (mantém texto); a nota do editor vale para o visual do herói
            foto0 = p.get('foto_b64')
            if not foto0: raise RuntimeError('a foto já foi apagada: peça uma foto nova ao cliente')
            if cfg.get('visual_heroi'): h['figurino_heroi_en'] = (h.get('figurino_heroi_en') or '') + f". EDITOR NOTE on the hero look, must follow: {cfg['visual_heroi']}"
            ilus = ilustrar(h, dna, foto0, estilo, od, None, dados.get('coprotagonistas') or [])
            (od / 'historia.json').write_text(json.dumps(h, ensure_ascii=False, indent=1), encoding='utf-8')
            extra['ilus_refeitas'] = True
        imgs = dict(cfg.get('imagens') or {})
        if cfg.get('capa'): imgs['capa'] = cfg['capa']
        if imgs:
            baixar(pid, 'ficha.jpg', od / 'ficha.jpg')
            ficha = jpeg_b64(base64.b64encode((od / 'ficha.jpg').read_bytes()).decode())
            foto = p.get('foto_b64')
            foto = jpeg_b64(foto.split(',')[-1]) if foto else ficha
            ev = h.get('elenco_visual') or []
            for alvo_i, corr in imgs.items():
                if alvo_i == 'capa':
                    body = {'tipo': 'capa', 'cena': f"{h.get('capa_cena_en')}. EDITOR CORRECTION, must follow: {corr}", 'elenco': [e for e in ev if not e.get('real')][:1]}; arq = 'capa.jpg'
                else:
                    k = int(alvo_i.split('_')[1]); il = (h.get('ilustracoes') or [])[k - 1]
                    quem = [e for e in ev if any(n and e.get('nome') and (e['nome'] in n or n in e['nome']) for n in (il.get('quem') or []))][:2]
                    ROSTOS[:] = [r for r in (dados.get('rostos') or []) if r.get('foto')]
                    body = {'tipo': 'pagina', 'cena': f"{il.get('cena_en')}. EDITOR CORRECTION, must follow: {corr}", 'elenco': quem, 'rostos': rostos_de(quem)}; arq = f'il_{k}.jpg'
                r2 = uso_resp(api('/admin/api/imagem', {**body, 'foto': foto, 'ficha': ficha, 'estilo': estilo, 'figurino': h.get('figurino_heroi_en'), 'mundo': mundo_de(h), 'nome': dna.get('nome'), 'objeto': dna.get('objeto')}))
                if 'img' not in r2: raise RuntimeError('motor/imagem: ' + str(r2.get('erro') or r2)[:200])
                im = Image.open(io.BytesIO(base64.b64decode(r2['img']))).convert('RGB'); im.thumbnail((1600, 1600))
                im.save(od / arq, 'JPEG', quality=87, optimize=True, progressive=True)
                log(pid, 'imagem refeita', arq)
    elif alvo == 'texto':
        plan = {k: v for k, v in h.items() if k not in ('paginas', 'gancho_proximo')}
        tx = uso_resp(api('/admin/api/texto', {'dna': dna, 'plan': plan, 'rev': {'probs': [f'PEDIDO DO EDITOR, obrigatório (reclamação da família): {instr}. Mude só o necessário para atender o pedido; mantenha o resto da história, o tamanho e a divisão em páginas.'], 'anterior': h['paginas']}}))
        if 'txt' not in tx: raise RuntimeError('motor/texto: ' + str(tx.get('erro') or tx)[:300])
        h['paginas'] = tx['txt'].get('paginas') or h['paginas']
        h['gancho_proximo'] = tx['txt'].get('gancho_proximo') or h.get('gancho_proximo')
        if dna.get('dedicatoria'): h['dedicatoria'] = dna['dedicatoria']
        (od / 'historia.json').write_text(json.dumps(h, ensure_ascii=False, indent=1), encoding='utf-8')
    elif alvo == 'ilustracoes':
        # 08/11: refaz ficha, capa e todas as ilustrações a partir da FOTO (semelhança baixa), mantendo texto e narração
        foto = p.get('foto_b64')
        if not foto: raise RuntimeError('a foto já foi apagada: peça uma foto nova ao cliente')
        if instr and instr != '-': h['figurino_heroi_en'] = (h.get('figurino_heroi_en') or '') + f'. EDITOR NOTE on the hero look, must follow: {instr}'
        ilus = ilustrar(h, dna, foto, estilo, od, None, dados.get('coprotagonistas') or [])
    elif alvo.startswith('ed_'):
        # 13/12 (Rodrigo, ML-D4DY6F): editar só um detalhe da imagem que já existe, sem gerar outra
        arq = 'capa.jpg' if alvo == 'ed_capa' else f"il_{int(alvo.split('_')[1])}.jpg"
        r2 = uso_resp(api('/admin/api/editar-imagem', {'img': base64.b64encode((od / arq).read_bytes()).decode(), 'instrucao': instr}))
        if 'img' not in r2: raise RuntimeError('motor/editar: ' + str(r2.get('erro') or r2)[:200])
        im = Image.open(io.BytesIO(base64.b64decode(r2['img']))).convert('RGB'); im.thumbnail((1600, 1600))
        im.save(od / arq, 'JPEG', quality=87, optimize=True, progressive=True)
        log(pid, 'detalhe editado', arq)
    else:
        baixar(pid, 'ficha.jpg', od / 'ficha.jpg')
        ficha = jpeg_b64(base64.b64encode((od / 'ficha.jpg').read_bytes()).decode())
        ev = h.get('elenco_visual') or []
        if alvo == 'capa':
            body = {'tipo': 'capa', 'cena': f"{h.get('capa_cena_en')}. EDITOR CORRECTION, must follow: {instr}", 'elenco': [e for e in ev if not e.get('real')][:1]}
            arq = 'capa.jpg'
        else:
            k = int(alvo.split('_')[1]); il = (h.get('ilustracoes') or [])[k - 1]
            quem = [e for e in ev if any(n and e.get('nome') and (e['nome'] in n or n in e['nome']) for n in (il.get('quem') or []))][:2]
            body = {'tipo': 'pagina', 'cena': f"{il.get('cena_en')}. EDITOR CORRECTION, must follow: {instr}", 'elenco': quem}
            arq = f'il_{k}.jpg'
        r2 = uso_resp(api('/admin/api/imagem', {**body, 'foto': ficha, 'ficha': ficha, 'estilo': estilo, 'figurino': h.get('figurino_heroi_en'), 'mundo': mundo_de(h), 'nome': dna['nome'], 'objeto': dna.get('objeto') or ''}))
        im = Image.open(io.BytesIO(base64.b64decode(r2['img']))).convert('RGB'); im.thumbnail((1600, 1600))
        im.save(od / arq, 'JPEG', quality=87, optimize=True, progressive=True)
    d = livro_mod.montar(h, ilus, dna, od, pid=pid, pedido=p, log=log)
    nomes = ['capa.jpg', 'livro.pdf', 'imprimir-livreto-a4.pdf', 'imprimir-a4.pdf', 'historia.json'] + [x['arquivo'] for x in ilus] + d['folhas'] + d['kit']
    if alvo == 'ilustracoes' or extra.pop('ilus_refeitas', False): nomes.append('ficha.jpg')
    if texto_mudou:
        marcas, marcas_extra = narrar(h, dna, od); nomes.append('audiolivro.mp3')
        extra = {'marcas': marcas, 'marcas_extra': marcas_extra,
                 'livro': {**lv, 'gancho_proximo': h.get('gancho_proximo'), 'paginas': [{'n': x.get('n'), 'capitulo': x.get('capitulo'), 'texto': x.get('texto')} for x in h['paginas']]}}
    subir(pid, od, nomes)
    aj['feito_em'] = time.strftime('%Y-%m-%dT%H:%M:%S'); hist = (r.get('ajustes') or []) + [aj]
    # 22/11: o custo de IA dos ajustes soma no uso do pedido (o painel/DRE calcula o custo a partir de 'uso')
    tot = json.loads(json.dumps(r.get('uso') or {}))
    for m, x in USO.items():
        y = tot.setdefault(m, {'in': 0, 'out': 0, 'n': 0, 'img': 0})
        for k in ('in', 'out', 'n', 'img'): y[k] = int(y.get(k) or 0) + int(x.get(k) or 0)
    aj['uso'] = dict(USO)
    api(f'/admin/api/pedido/{pid}', {'resultado_merge': {**extra, 'uso': tot, 'folhas': len(d['folhas']), 'folha_de': d['folha_de'], 'grafica': d['kit'] or r.get('grafica') or [], 'ajuste': None, 'ajustes': hist, 'v': int(time.time())}})
    log(pid, 'AJUSTADO', alvo)

def produzir(pid, refazer=False):
    p = api(f'/admin/api/pedido/{pid}')
    if p['status'] in ('entregue',) and not refazer: log(pid, 'já entregue'); return
    api(f'/admin/api/pedido/{pid}', {'status': 'produzindo'})
    try:
        dados = json.loads(p['dados_json']); dna = dados['dna']; estilo = dados.get('estilo') or 'pintura'
        if dados.get('competencia'): dna['competencia'] = dados['competencia']
        if dados.get('dedicatoria'): dna['dedicatoria'] = sem_assinatura_dupla(dados['dedicatoria'])
        if dados.get('pronuncia'): dna['pronuncia'] = dados['pronuncia']
        od = OUT / pid; od.mkdir(parents=True, exist_ok=True)
        foto, ficha = p.get('foto_b64'), None
        if not foto and dados.get('ficha_de'):
            baixar(dados['ficha_de'], 'ficha.jpg', od / 'ficha_ref.jpg')
            ficha = jpeg_b64(base64.b64encode((od / 'ficha_ref.jpg').read_bytes()).decode()); foto = ficha
        if not foto: raise RuntimeError('pedido sem foto')
        log(pid, dna['nome'], 'idade', dna.get('idade'), 'história', dna.get('familia'), dna.get('historia'), privado=True)
        global IMG_BASE; IMG_BASE = 0; REFACOES_CONF[0] = 0; CONF_RES.clear(); USO.clear()
        coprot = dados.get('coprotagonistas') or []
        ROSTOS[:] = [r for r in (dados.get('rostos') or []) if r.get('foto')]
        if coprot: dna['protagonistas'] = dados.get('ordem_nomes') or ([dna['nome']] + [c['nome'] for c in coprot])
        if dados.get('liberar_texto'):
            # "Liberar assim" no painel (A4): usa o texto que a trava segurou, sem escrever de novo
            baixar(pid, 'historia.json', od / 'historia.json')
            h = json.loads((od / 'historia.json').read_text(encoding='utf-8'))
            rv = (json.loads(p.get('resultado_json') or '{}').get('revisar') or {})
            crit = {'media': rv.get('media'), 'liberado': True}
            log(pid, 'texto liberado pelo painel, nota', rv.get('media'))
        else:
            h, crit, trava = escrever(dna)
            if trava:
                (od / 'historia.json').write_text(json.dumps(h, ensure_ascii=False, indent=1), encoding='utf-8')
                subir(pid, od, ['historia.json'])
                api(f'/admin/api/pedido/{pid}', {'status': 'revisar', 'revisar': trava})
                log(pid, 'REVISAR: trava de qualidade, nota', trava['media'], '| gates', [k for k, v in trava['gates'].items() if v is False])
                return
        (od / 'historia.json').write_text(json.dumps(h, ensure_ascii=False, indent=1), encoding='utf-8')
        ilus = ilustrar(h, dna, foto, estilo, od, ficha, coprot)
        d = livro_mod.montar(h, ilus, dna, od, pid=pid, pedido=p, log=log)
        folhas, mapa, kit = d['folhas'], d['folha_de'], d['kit']
        marcas, marcas_extra = narrar(h, dna, od)
        marc = marcador(h, dna, dados, foto, estilo, od) if (p.get('assinatura_id') or dados.get('clube')) else []
        if marc and p.get('produto') == 'impresso': kit = kit + ['marcador.pdf']
        nomes = [f'ficha_{k + 2}.jpg' for k in range(len(coprot))] + ['capa.jpg', 'ficha.jpg', 'livro.pdf', 'audiolivro.mp3', 'imprimir-livreto-a4.pdf', 'imprimir-a4.pdf', 'historia.json'] + [x['arquivo'] for x in ilus] + folhas + kit + [m for m in marc if m not in kit]
        subir(pid, od, nomes)
        livro = {'titulo': h.get('titulo'), 'dedicatoria': h.get('dedicatoria'), 'gancho_proximo': h.get('gancho_proximo'),
                 'paginas': [{'n': x.get('n'), 'capitulo': x.get('capitulo'), 'texto': x.get('texto')} for x in h['paginas']], 'ilustracoes': ilus}
        # 11/12 (Rodrigo): ilustração que segue reprovada depois das refações segura as ilustrações (texto, áudio e capa saem); libera no painel ou sozinha em 8 h
        rev = [{'arquivo': f'{n}.jpg', **v} for n, v in CONF_RES.items() if n != 'capa' and not v.get('ok')]
        img_rev = {'img_revisao': {'desde': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), 'ate': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(time.time() + 8 * 3600)), 'itens': rev}} if rev else {}
        if rev: log(pid, 'ILUSTRAÇÕES EM REVISÃO:', [(x['arquivo'], x.get('nota'), x['problemas']) for x in rev])
        api(f'/admin/api/pedido/{pid}', {'status': 'entregue', 'resultado': {**img_rev, 'capa': 'capa.jpg', 'livro': livro, 'marcas': marcas, 'nota': crit.get('media'), 'versoes': crit.get('versoes'), 'escolhida': crit.get('escolhida'), 'folhas': len(folhas), 'folha_de': mapa, 'imprimir': True, 'grafica': kit, 'diagramacao': 2, 'marcas_extra': marcas_extra, 'uso': USO, **({'marcador': 'marcador.pdf', 'marcador_img': 'marcador.jpg'} if marc else {})}})
        log(pid, 'ENTREGUE', f'{SITE}/l/{p["token"]}', privado=True)
    except Exception as e:
        api(f'/admin/api/pedido/{pid}', {'status': 'falhou', 'erro': str(e)[:700]}); raise

if __name__ == '__main__':
    AUTH = admin_auth(); KEY = None if CI_OIDC else gemini_key()
    args = [a for a in sys.argv[1:] if a]
    modo = 'produzir'
    if args and args[0].startswith('--'): modo = args.pop(0)[2:]
    modo = os.environ.get('MODO') or modo
    ids = args or [x['id'] for x in api('/admin/api/pedidos?status=fila')['pedidos']]
    log('pedidos:', ids or 'nenhum', '| modo:', modo)
    for pid in ids:
        try:
            if modo == 'rediagramar': rediagramar(pid)
            elif modo == 'ajustar':
                try: ajustar(pid)
                except Exception as e:
                    # 29/11 (ML-58N3EP): antes o erro do ajuste só ia para o log; o painel seguia "na fila" e ninguém sabia
                    try:
                        r0 = json.loads(api(f'/admin/api/pedido/{pid}').get('resultado_json') or '{}'); aj0 = r0.get('ajuste') or {}
                        api(f'/admin/api/pedido/{pid}', {'resultado_merge': {'ajuste': {**aj0, 'erro': str(e)[:500], 'falhou_em': time.strftime('%Y-%m-%dT%H:%M:%S')}}})
                    except Exception as e2: log(pid, 'aviso do ajuste falhou', type(e2).__name__)
                    raise
            else: produzir(pid, refazer=(modo == 'refazer'))
        except Exception as e:
            # tipo do erro no log público; a mensagem completa vai para o painel e para o e-mail de aviso
            log(pid, 'FALHOU', type(e).__name__, str(e)[:160] if str(e).startswith('motor/') else '')
            log(pid, str(e)[:400], privado=True)

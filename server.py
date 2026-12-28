"""Escala Livre: servidor. Flask + SQLite. Rode com: python server.py"""
import base64, csv, io, json, os, re, secrets, smtplib, sqlite3, threading, time, unicodedata, urllib.error, urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from zoneinfo import ZoneInfo

from flask import Flask, Response, g, jsonify, request, send_from_directory, session
from werkzeug.security import check_password_hash, generate_password_hash

BASE = Path(__file__).parent
DADOS = Path(os.environ.get("DADOS_DIR", BASE / "dados"))
DADOS.mkdir(parents=True, exist_ok=True)
BANCO = DADOS / "turno.db"
TZ = ZoneInfo("America/Sao_Paulo")
PRODUCAO = os.environ.get("PRODUCAO") == "1"
CONTATO = os.environ.get("CONTATO_EMAIL", "")
RESPONSAVEL = os.environ.get("RESPONSAVEL", "")
EQUIPE = os.environ.get("EQUIPE") == "1"  # equipe registrada: desligada até a revisão jurídica


def segredo():
    if os.environ.get("SECRET_KEY"):
        return os.environ["SECRET_KEY"]
    arq = DADOS / "segredo.txt"
    if not arq.exists():
        arq.write_text(secrets.token_hex(32))
        arq.chmod(0o600)
    return arq.read_text().strip()


app = Flask(__name__, static_folder=None)
app.config.update(SECRET_KEY=segredo(), SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                  SESSION_COOKIE_SECURE=PRODUCAO, PERMANENT_SESSION_LIFETIME=timedelta(days=60),
                  MAX_CONTENT_LENGTH=128 * 1024)
if os.environ.get("ATRAS_DE_PROXY") == "1":
    from werkzeug.middleware.proxy_fix import ProxyFix
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)

# ---------------------------------------------------------------- banco
COLS = ("perfis", "vagas", "candidaturas")


@contextmanager
def banco(escrita=False):
    c = sqlite3.connect(BANCO, timeout=15, isolation_level=None)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA secure_delete=ON")  # documento apagado não fica recuperável no arquivo
    try:
        # BEGIN IMMEDIATE: uma escrita por vez, então duas aprovações não ocupam a mesma posição
        c.execute("BEGIN IMMEDIATE" if escrita else "BEGIN")
        yield c
        c.execute("COMMIT")
    except BaseException:
        if c.in_transaction:
            c.execute("ROLLBACK")
        raise
    finally:
        c.close()


def cria_banco():
    c = sqlite3.connect(BANCO)
    c.execute("PRAGMA journal_mode=WAL")
    c.executescript("""
    CREATE TABLE IF NOT EXISTS usuarios(id TEXT PRIMARY KEY, email TEXT UNIQUE NOT NULL, senha TEXT NOT NULL,
      criado TEXT NOT NULL, versao INTEGER NOT NULL DEFAULT 1, admin INTEGER NOT NULL DEFAULT 0, suspenso INTEGER NOT NULL DEFAULT 0,
      codigo TEXT, codigo_ate REAL, codigo_erros INTEGER NOT NULL DEFAULT 0);
    CREATE TABLE IF NOT EXISTS docs(col TEXT, uid TEXT, corpo TEXT NOT NULL, PRIMARY KEY(col, uid));
    CREATE TABLE IF NOT EXISTS bloqueios(de TEXT, para TEXT, PRIMARY KEY(de, para));
    CREATE TABLE IF NOT EXISTS denuncias(id INTEGER PRIMARY KEY, de TEXT, alvo TEXT, vaga TEXT, motivo TEXT, em TEXT, resolvida INTEGER DEFAULT 0);
    """)
    c.executescript("""
    CREATE TABLE IF NOT EXISTS identidade(uid TEXT PRIMARY KEY, cpf TEXT UNIQUE, nasc TEXT, cnpj TEXT, resp TEXT, razao TEXT, cnpj_ok INTEGER NOT NULL DEFAULT 0,
      verif TEXT NOT NULL DEFAULT 'nao', motivo TEXT NOT NULL DEFAULT '', verif_em TEXT);
    CREATE TABLE IF NOT EXISTS documentos(uid TEXT PRIMARY KEY, img BLOB NOT NULL, em REAL NOT NULL);
    CREATE TABLE IF NOT EXISTS push(endpoint TEXT PRIMARY KEY, uid TEXT NOT NULL, versao INTEGER NOT NULL, p256dh TEXT NOT NULL, auth TEXT NOT NULL, vagas INTEGER NOT NULL DEFAULT 1, em REAL NOT NULL);
    CREATE INDEX IF NOT EXISTS push_uid ON push(uid);
    CREATE TABLE IF NOT EXISTS mensagens(id INTEGER PRIMARY KEY AUTOINCREMENT, dono TEXT NOT NULL, vaga TEXT NOT NULL, trab TEXT NOT NULL, de TEXT NOT NULL, texto TEXT NOT NULL, em INTEGER NOT NULL);
    CREATE INDEX IF NOT EXISTS mens_dono ON mensagens(dono, vaga, trab);
    CREATE INDEX IF NOT EXISTS mens_trab ON mensagens(trab);
    CREATE TABLE IF NOT EXISTS equipe(dono TEXT, trab TEXT, st TEXT NOT NULL, funcao TEXT NOT NULL, valor REAL NOT NULL, reg_emp TEXT NOT NULL DEFAULT '', reg_trab TEXT NOT NULL DEFAULT '', PRIMARY KEY(dono, trab));
    CREATE INDEX IF NOT EXISTS equipe_trab ON equipe(trab);
    CREATE TABLE IF NOT EXISTS chamadas(dono TEXT, vaga TEXT, trab TEXT, st TEXT NOT NULL, em INTEGER NOT NULL, ate INTEGER NOT NULL, PRIMARY KEY(dono, vaga, trab));
    CREATE INDEX IF NOT EXISTS chamadas_trab ON chamadas(trab);
    CREATE TABLE IF NOT EXISTS lidas(uid TEXT, dono TEXT, vaga TEXT, trab TEXT, ate INTEGER NOT NULL, PRIMARY KEY(uid, dono, vaga, trab));
    CREATE TABLE IF NOT EXISTS suporte(id INTEGER PRIMARY KEY AUTOINCREMENT, uid TEXT NOT NULL, adm INTEGER NOT NULL, texto TEXT NOT NULL, em INTEGER NOT NULL, lida INTEGER NOT NULL DEFAULT 0);
    CREATE INDEX IF NOT EXISTS suporte_uid ON suporte(uid);
    """)
    if "confirmado" not in [x[1] for x in c.execute("PRAGMA table_info(usuarios)")]:
        c.execute("ALTER TABLE usuarios ADD COLUMN confirmado INTEGER NOT NULL DEFAULT 0")
    c.commit()
    c.close()
    with banco(True) as b:
        limpa_docs(b)
    em, se = os.environ.get("ADMIN_EMAIL", "").strip().lower(), os.environ.get("ADMIN_SENHA", "")
    if em and len(se) >= 8:
        with banco(True) as b:
            u = b.execute("SELECT id, admin FROM usuarios WHERE email=?", (em,)).fetchone()
            if not u:
                b.execute("INSERT INTO usuarios(id,email,senha,criado,admin) VALUES(?,?,?,?,1)", (secrets.token_hex(8), em, generate_password_hash(se), agora().isoformat()))
            elif not u["admin"]:
                # alguém pode ter se cadastrado antes com este e-mail: a senha do ambiente passa a valer
                b.execute("UPDATE usuarios SET admin=1, senha=?, versao=versao+1 WHERE id=?", (generate_password_hash(se), u["id"]))


def limpa_docs(b):
    """Documento sem análise em 30 dias é apagado."""
    for x in b.execute("SELECT uid FROM documentos WHERE em<?", (time.time() - 30 * 86400,)).fetchall():
        b.execute("DELETE FROM documentos WHERE uid=?", (x[0],))
        b.execute("UPDATE identidade SET verif='nao', motivo='O prazo de análise passou. Envie de novo.' WHERE uid=? AND verif='analise'", (x[0],))


def ident(b, uid):
    x = b.execute("SELECT * FROM identidade WHERE uid=?", (uid,)).fetchone()
    return dict(x) if x else {}


def grava_ident(b, uid, **k):
    b.execute("INSERT OR IGNORE INTO identidade(uid) VALUES(?)", (uid,))
    b.execute(f"UPDATE identidade SET {','.join(c + '=?' for c in k)} WHERE uid=?", (*k.values(), uid))


def desfaz_verif(b, uid):
    b.execute("DELETE FROM documentos WHERE uid=?", (uid,))
    b.execute("UPDATE identidade SET verif='nao', motivo='' WHERE uid=?", (uid,))


def email_ligado():
    return bool(os.environ.get("SMTP_HOST"))


def exige_email(b, uid):
    if email_ligado() and not b.execute("SELECT confirmado FROM usuarios WHERE id=?", (uid,)).fetchone()[0]:
        raise Erro("Confirme seu e-mail em Conta antes de continuar.")


def agora():
    return datetime.now(TZ)


def hoje():
    return agora().date().isoformat()


def le(b, col, uid):
    r = b.execute("SELECT corpo FROM docs WHERE col=? AND uid=?", (col, uid)).fetchone()
    return json.loads(r[0]) if r else {}


def grava(b, col, uid, d):
    b.execute("INSERT INTO docs VALUES(?,?,?) ON CONFLICT(col,uid) DO UPDATE SET corpo=excluded.corpo", (col, uid, json.dumps(d, ensure_ascii=False)))


def tudo(b):
    s = {c: {} for c in COLS}
    for r in b.execute("SELECT * FROM docs"):
        s[r["col"]][r["uid"]] = json.loads(r["corpo"])
    return s


# ---------------------------------------------------------------- erros e limites
class Erro(Exception):
    def __init__(self, msg, cod=400):
        self.msg, self.cod = msg, cod


@app.errorhandler(Erro)
def _erro(e):
    return jsonify(erro=e.msg), e.cod


@app.errorhandler(413)
def _grande(_):
    return jsonify(erro="Texto grande demais."), 413


_tent, _tl = {}, threading.Lock()


def limite(chave, n, seg):
    t = time.time()
    with _tl:
        if len(_tent) > 20000:
            _tent.clear()
        l = [x for x in _tent.get(chave, []) if t - x < seg]
        if len(l) >= n:
            raise Erro("Muitas tentativas. Espere alguns minutos.", 429)
        _tent[chave] = l + [t]


def corpo():
    # exigir JSON impede formulários de outros sites (CSRF)
    if not request.is_json:
        raise Erro("Pedido inválido.", 415)
    d = request.get_json(silent=True)
    if not isinstance(d, dict):
        raise Erro("Pedido inválido.")
    return d


def usuario(b, obrig=True):
    u = b.execute("SELECT * FROM usuarios WHERE id=?", (session.get("uid"),)).fetchone() if session.get("uid") else None
    if u and (u["versao"] != session.get("v") or u["suspenso"]):
        u = None
    if not u and obrig:
        raise Erro("Entre na sua conta para continuar.", 401)
    return u


def entra(u):
    session.clear()
    session.permanent = True
    session["uid"], session["v"] = u["id"], u["versao"]


# ---------------------------------------------------------------- validação
def txt(v, n, obrig=None):
    if not isinstance(v, str):
        raise Erro("Dados inválidos.")
    v = v.strip()[:n]
    if obrig and not v:
        raise Erro(f"Preencha: {obrig}.")
    return v


def numero(v, nome, mx):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 < v <= mx:
        raise Erro(f"Confira o campo {nome}.")
    return round(float(v), 2)


def lista_habs(v):
    if not isinstance(v, list) or len(v) > 20:
        raise Erro("Habilidades inválidas.")
    return [txt(x, 40) for x in v if txt(x, 40)]


def data(v):
    try:
        return datetime.strptime(v, "%Y-%m-%d").date().isoformat()
    except (ValueError, TypeError):
        raise Erro("Data inválida.")


def cpf_ok(v):
    n = re.sub(r"\D", "", v if isinstance(v, str) else "")
    if len(n) != 11 or len(set(n)) == 1:
        raise Erro("Confira o CPF.")
    for k in (9, 10):
        if sum(int(n[i]) * (k + 1 - i) for i in range(k)) * 10 % 11 % 10 != int(n[k]):
            raise Erro("Confira o CPF.")
    return n


def cnpj_ok(v):
    """Aceita o CNPJ numérico e o alfanumérico (válido desde julho de 2026)."""
    n = re.sub(r"[^0-9A-Z]", "", v.upper() if isinstance(v, str) else "")
    if not re.match(r"^[0-9A-Z]{12}\d{2}$", n) or len(set(n)) == 1:
        raise Erro("Confira o CNPJ.")
    for k in (12, 13):
        pesos = ([5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2] if k == 12 else [6, 5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2])
        x = sum((ord(c) - 48) * w for c, w in zip(n, pesos)) % 11
        if (0 if x < 2 else 11 - x) != int(n[k]):
            raise Erro("Confira o CNPJ.")
    return n


def receita(cnpj):
    """Situação do CNPJ pela BrasilAPI (dados públicos da Receita). Devolve (ok, razão social); ok None = não deu para conferir."""
    try:
        q = urllib.request.Request(f"https://brasilapi.com.br/api/cnpj/v1/{cnpj}", headers={"User-Agent": "EscalaLivre/1.0"})
        with urllib.request.urlopen(q, timeout=8) as x:
            d = json.loads(x.read(500_000))
        return str(d.get("descricao_situacao_cadastral", "")).upper() == "ATIVA", str(d.get("razao_social") or "")[:120]
    except Exception:
        return None, ""  # fora do ar, ou empresa nova que ainda não entrou na base


def nascimento(v):
    d = date.fromisoformat(data(v))
    h = agora().date()
    if h.year - d.year - ((h.month, h.day) < (d.month, d.day)) < 18:
        raise Erro("O app é só para maiores de 18 anos.")
    if d.year < 1920:
        raise Erro("Confira a data de nascimento.")
    return d.isoformat()


# ---------------------------------------------------------------- avisos no celular (Web Push)
# O endereço vem do aparelho; só aceitamos os serviços oficiais, para ninguém usar o servidor como ponte para outros endereços.
PUSH_HOSTS = re.compile(r"^https://(fcm\.googleapis\.com|updates\.push\.services\.mozilla\.com|([a-z0-9-]+\.)+push\.apple\.com|([a-z0-9-]+\.)+notify\.windows\.com)/[^\s]+$")
POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="aviso")


def chave_push():
    from py_vapid import Vapid02
    arq = DADOS / "push.pem"
    if not arq.exists():
        v = Vapid02()
        v.generate_keys()
        v.save_key(str(arq))
        arq.chmod(0o600)
    return Vapid02.from_file(str(arq))


def publica(v):
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    return base64.urlsafe_b64encode(v.public_key.public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)).decode().rstrip("=")


VAPID = chave_push()
VAPID_PUB = publica(VAPID)


def avisa(uid, titulo, corpo, url, tag, vagas=False):
    """Guarda o aviso; ele só sai depois que a gravação no banco dá certo."""
    g.setdefault("avisos", []).append((uid, {"titulo": titulo, "corpo": corpo, "url": url, "tag": tag}, vagas))


@app.after_request
def _solta_avisos(r):
    l = g.pop("avisos", [])
    if r.status_code < 400:
        for x in l:
            POOL.submit(entrega, *x)
    return r


def entrega(uid, dados, vagas):
    try:
        with banco() as b:
            # trocar a senha ou ser suspenso muda a versão da conta e desliga os aparelhos antigos
            l = b.execute("SELECT p.* FROM push p JOIN usuarios u ON u.id=p.uid AND u.versao=p.versao AND u.suspenso=0 WHERE p.uid=?" + (" AND p.vagas=1" if vagas else ""), (uid,)).fetchall()
        for x in l:
            if envia_push(x, dados) in (404, 410):  # aparelho desligou os avisos
                with banco(True) as b:
                    b.execute("DELETE FROM push WHERE endpoint=?", (x["endpoint"],))
    except Exception as e:
        app.logger.error("falha no aviso: %s", type(e).__name__)


def envia_push(x, dados):
    from pywebpush import WebPushException, webpush
    try:
        webpush({"endpoint": x["endpoint"], "keys": {"p256dh": x["p256dh"], "auth": x["auth"]}}, json.dumps(dados, ensure_ascii=False), vapid_private_key=VAPID,
                vapid_claims={"sub": "mailto:" + (CONTATO or "contato@example.com")}, ttl=6 * 3600, headers={"Urgency": "high"}, timeout=10)
        return 201
    except WebPushException as e:
        cod = getattr(e.response, "status_code", 0)
        if cod not in (404, 410):
            app.logger.error("aviso recusado: %s", cod)
        return cod


def nrm(v):
    return "".join(c for c in unicodedata.normalize("NFD", v or "") if not unicodedata.combining(c)).strip().lower()


def cidade(v):
    """'São Paulo - SP' e 'sao paulo' contam como a mesma cidade."""
    return re.split(r"\s*[,/(]|\s+-\s+", nrm(v))[0].strip()


def nome_emp(s, d):
    p = s["perfis"].get(d, {})
    return p.get("emp", {}).get("nome") or p.get("nome") or "Empresa"


def nome_trab(s, w):
    return s["perfis"].get(w, {}).get("nome") or "Candidato"


def quando(v):
    n = dias_ate(v["data"])
    return ("hoje" if n == 0 else "amanhã" if n == 1 else "dia " + "/".join(reversed(v["data"].split("-")[1:]))) + " às " + v["inicio"]


def avisa_vaga_nova(b, s, uid, j, v):
    """Só para quem ligou os avisos, mora na cidade da vaga e tem uma das habilidades pedidas."""
    try:
        limite("n" + uid, 10, 86400)  # publicar em série não vira spam
    except Erro:
        return
    pede = {nrm(h) for h in v["habs"]}
    for (w,) in b.execute("SELECT DISTINCT uid FROM push WHERE vagas=1 AND uid<>?", (uid,)).fetchall():
        p = s["perfis"].get(w, {})
        if not p.get("nome") or cidade(p.get("cidade")) != cidade(v["cidade"]) or bloq(b, uid, w):
            continue
        if not pede or pede & {nrm(h) for h in p.get("habs", [])}:
            avisa(w, "Turno novo na sua cidade", f"{v['titulo']}, {quando(v)}, R$ " + f"{v['valor']:.2f}".replace(".", ","), f"/#v-{uid}-{j}", "v" + j, True)


ID = re.compile(r"^[a-z0-9]{6,24}$")


def dic(v):
    if not isinstance(v, dict):
        raise Erro("Dados inválidos.")
    return v


def itens(p):
    it = dic(dic(p).get("itens"))
    if set(p) != {"itens"} or len(it) != 1:
        raise Erro("Dados inválidos.")
    k, v = next(iter(it.items()))
    if not ID.match(k):
        raise Erro("Dados inválidos.")
    return k, dic(v)


def ativo(s, dono, j, w):
    c = s["candidaturas"].get(w, {}).get("itens", {}).get(j)
    return c if c and c["dono"] == dono else None


def situ(s, dono, j, v, w):
    c = ativo(s, dono, j, w)
    t = v.get("trab", {}).get(w, {}).get("st")
    if not c:
        return ""
    if t == "concluido":
        return t
    return "desistiu" if c["st"] == "desistiu" else t or "aguardando"


def ocupadas(s, dono, j, v):
    return sum(situ(s, dono, j, v, w) in ("aprovado", "concluido") for w in v.get("trab", {}))


def horario(v):
    ini = datetime.fromisoformat(f"{v['data']}T{v['inicio']}")
    return ini, ini + timedelta(hours=v["horas"])


def ocupado(s, w, j, v):
    """A pessoa já tem outro turno confirmado que cruza com este? Vale também para turno que passa da meia-noite."""
    a, z = horario(v)
    for k, c in s["candidaturas"].get(w, {}).get("itens", {}).items():
        o = s["vagas"].get(c["dono"], {}).get("itens", {}).get(k)
        if k != j and o and o["st"] != "cancelada" and situ(s, c["dono"], k, o, w) == "aprovado":
            x, y = horario(o)
            if x < z and a < y:
                return True
    return False


def aberta(s, dono, j, v):
    return v["st"] == "aberta" and v["data"] >= hoje() and ocupadas(s, dono, j, v) < v["vagas"]


def bloq(b, x, y):
    return b.execute("SELECT 1 FROM bloqueios WHERE (de=? AND para=?) OR (de=? AND para=?)", (x, y, y, x)).fetchone()


def salva_perfil(b, uid, p):
    d = le(b, "perfis", uid)
    i = ident(b, uid)
    p = dict(dic(p))
    cpf, nasc = p.pop("cpf", None), p.pop("nasc", None)
    if "nome" in p:
        if not i.get("cpf"):
            c, n = cpf_ok(cpf), nascimento(nasc)
            if b.execute("SELECT 1 FROM identidade WHERE cpf=? AND uid<>?", (c, uid)).fetchone():
                raise Erro("Este CPF já está em outra conta." + (f" Fale com {CONTATO}." if CONTATO else ""))
            grava_ident(b, uid, cpf=c, nasc=n)
        n = nascimento(nasc) if i.get("cpf") and nasc is not None else i.get("nasc")
        if i.get("cpf") and n != i.get("nasc"):
            grava_ident(b, uid, nasc=n)
        # o selo vale para o nome e o nascimento conferidos no documento
        if i.get("verif", "nao") != "nao" and (txt(p["nome"], 80), n) != (d.get("nome"), i.get("nasc")):
            desfaz_verif(b, uid)
    if "emp" in p:
        c, rs = cnpj_ok(dic(p["emp"]).get("cnpj")), txt(p["emp"].get("resp", ""), 80, "nome do responsável")
        ok, razao = p["emp"].get("_receita") or (None, "")
        if ok is False:
            raise Erro("Este CNPJ não está ativo na Receita.")
        if c != i.get("cnpj") or ok:
            grava_ident(b, uid, razao=razao, cnpj_ok=int(bool(ok)))
        if i.get("verif", "nao") != "nao" and (c, rs, txt(p["emp"].get("nome", ""), 80)) != (i.get("cnpj"), i.get("resp"), d.get("emp", {}).get("nome")):
            desfaz_verif(b, uid)
        grava_ident(b, uid, cnpj=c, resp=rs)
    for k, v in p.items():
        if k in ("nome", "cidade", "tel", "bio"):
            d[k] = txt(v, {"nome": 80, "cidade": 60, "tel": 20, "bio": 600}[k], "nome" if k == "nome" else None)
        elif k == "habs":
            d[k] = lista_habs(v)
        elif k in ("exp", "cursos"):
            if not isinstance(v, list) or len(v) > 30:
                raise Erro("O currículo aceita até 30 itens por seção.")
            d[k] = [{c: txt(dic(x).get(c, ""), 80) for c in "abc"} for x in v]
        elif k == "emp":
            d[k] = {c: txt(dic(v).get(c, ""), n) for c, n in (("nome", 80), ("ramo", 60), ("cidade", 60), ("end", 120), ("tel", 20), ("sobre", 600))}
            if not d[k]["nome"]:
                raise Erro("Preencha: nome da empresa.")
        else:
            raise Erro("Dados inválidos.")
    grava(b, "perfis", uid, d)


TIPOS = ("temporario", "intermitente", "autonomo")
MOTIVOS = ("Cobrir ausência de funcionário", "Aumento temporário de demanda")


def dias_ate(d):
    return (date.fromisoformat(d) - agora().date()).days


def combinado(b, s, uid, v):
    """Retrato do que foi aprovado. Fica congelado: mudar o perfil depois não muda o combinado."""
    i, e = ident(b, uid), s["perfis"].get(uid, {}).get("emp", {})
    return {k: v.get(k, "") for k in ("tipo", "titulo", "desc", "valor", "horas", "data", "inicio", "agencia", "motivo")} | {
        "local": ", ".join(x for x in (v["end"], v["cidade"]) if x), "emp": e.get("nome", ""), "razao": i.get("razao") or "", "cnpj": i.get("cnpj") or "", "resp": i.get("resp") or "", "em": int(time.time() * 1000)}


def salva_vaga(b, uid, p):
    s = tudo(b)
    j, n = itens(p)
    d = s["vagas"].get(uid, {"itens": {}})
    v = d["itens"].get(j)
    nova = v is None
    if nova:
        if any(j in x["itens"] for x in s["vagas"].values()):
            raise Erro("Tente publicar de novo.")
        if not s["perfis"].get(uid, {}).get("emp", {}).get("nome"):
            raise Erro("Preencha os dados da empresa antes de publicar.")
        if not ident(b, uid).get("cnpj"):
            raise Erro("Informe o CNPJ da empresa antes de publicar.")
        exige_email(b, uid)
        if sum(x["data"] >= hoje() and x["st"] == "aberta" for x in d["itens"].values()) >= 100:
            raise Erro("Você chegou ao limite de 100 vagas abertas.")
        v = {"em": int(time.time() * 1000), "st": "aberta"}
    if "trab" in n:
        if set(n) != {"trab"} or len(dic(n["trab"])) != 1:
            raise Erro("Dados inválidos.")
        w, t = next(iter(n["trab"].items()))
        dic(t)
        z = situ(s, uid, j, v, w)
        st = t.get("st")
        if not z or v.get("st") == "cancelada":
            raise Erro("Esta candidatura não está mais ativa.")
        novo = v.setdefault("trab", {}).setdefault(w, {})
        if st == "aprovado" and z in ("aguardando", "recusado"):
            if ocupadas(s, uid, j, v) + pendentes(b, uid, j) >= v["vagas"]:
                raise Erro("Todas as posições já foram preenchidas ou aguardam resposta da equipe.")
            if v.get("tipo") == "intermitente" and dias_ate(v["data"]) < 3:
                raise Erro("No contrato intermitente, a chamada precisa de 3 dias de antecedência.")
            if ocupado(s, w, j, v):
                raise Erro("Esta pessoa já tem outro turno confirmado nesse horário.")
            novo.update(st=st, comb=combinado(b, s, uid, v))
            avisa(w, "Você foi aprovado", f"{v['titulo']}, {quando(v)}. Leia e aceite o combinado.", "/#t", "s" + j)
        elif st == "recusado" and z == "aguardando":
            novo.update(st=st)
            avisa(w, "Resposta da sua candidatura", f"{v['titulo']}: desta vez a empresa escolheu outra pessoa.", "/#t", "s" + j)
        elif st == "concluido" and z == "aprovado":
            if v["data"] > hoje():
                raise Erro("O turno só pode ser concluído a partir do dia marcado.")
            nota = t.get("nota")
            if nota not in (1, 2, 3, 4, 5):
                raise Erro("Escolha uma nota.")
            novo.update(st=st, horas=numero(t.get("horas"), "horas", 24), valor=numero(t.get("valor"), "valor", 100000), nota=nota,
                        coment=txt(t.get("coment", ""), 200), habs=[h for h in lista_habs(t.get("habs", [])) if h in v["habs"]], pagoEm=hoje() if t.get("pagoEm") else "")
            avisa(w, "Turno concluído", f"{nome_emp(s, uid)} concluiu e avaliou seu turno.", "/#t", "s" + j)
        elif set(t) == {"contR"} and z == "concluido" and not novo.get("contR") and s["candidaturas"][w]["itens"][j].get("contesta"):
            r, c = dic(t["contR"]), s["candidaturas"][w]["itens"][j]
            if type(r.get("aceita")) is not bool:
                raise Erro("Dados inválidos.")
            antes = {k: novo.get(k, "") for k in ("horas", "valor", "pagoEm")}
            novo["contR"] = {"aceita": r["aceita"], "resp": txt(r.get("resp", ""), 300, None if r["aceita"] else "explicação"), "em": int(time.time() * 1000), "antes": antes}
            if r["aceita"]:
                novo.update(horas=c["contesta"]["horas"], valor=c["contesta"]["valor"])
                if novo["valor"] > antes["valor"] and antes["pagoEm"]:
                    # falta pagar a diferença: o pagamento e o recebimento precisam ser confirmados de novo
                    novo["pagoEm"] = ""
                    c.pop("recebido", None)
                    grava(b, "candidaturas", w, s["candidaturas"][w])
            avisa(w, "Contestação aceita" if r["aceita"] else "Resposta da contestação", f"{nome_emp(s, uid)} " + ("corrigiu as horas e o valor do turno." if r["aceita"] else "manteve o que informou. Veja a explicação."), "/#t", "s" + j)
        elif set(t) == {"pagoEm"} and z == "concluido" and not novo.get("pagoEm"):
            novo["pagoEm"] = hoje()
            avisa(w, "Pagamento registrado", f"{nome_emp(s, uid)} marcou seu turno como pago. Confirme se recebeu.", "/#t", "s" + j)
        else:
            raise Erro("Esta ação não vale mais para este turno. Atualize a tela.")
    elif n == {"st": "cancelada"} and j in d["itens"]:
        if any(situ(s, uid, j, v, w) == "concluido" for w in v.get("trab", {})):
            raise Erro("Já há turno concluído nesta vaga.")
        for w in s["candidaturas"]:
            if situ(s, uid, j, v, w) in ("aguardando", "aprovado"):
                avisa(w, "Turno cancelado", f"{nome_emp(s, uid)} cancelou {v['titulo']}, {quando(v)}.", "/#t", "s" + j)
        for (w,) in b.execute("SELECT trab FROM chamadas WHERE dono=? AND vaga=? AND st='chamado'", (uid, j)).fetchall():
            avisa(w, "Chamada cancelada", f"{nome_emp(s, uid)} cancelou {v['titulo']}, {quando(v)}.", "/#t", "s" + j)
        b.execute("UPDATE chamadas SET st='encerrada' WHERE dono=? AND vaga=? AND st='chamado'", (uid, j))
        v["st"] = "cancelada"
    else:
        if pendentes(b, uid, j):
            raise Erro("Há uma chamada da equipe esperando resposta. Espere ou cancele a vaga.")
        if ocupadas(s, uid, j, v) or v["st"] == "cancelada":
            raise Erro("Esta vaga não pode mais mudar.")
        q = n.get("vagas")
        if type(q) is not int or not 1 <= q <= 50:
            raise Erro("Confira o número de pessoas (1 a 50).")
        ini = txt(n.get("inicio", ""), 5)
        if not re.match(r"^([01]\d|2[0-3]):[0-5]\d$", ini):
            raise Erro("Confira o horário.")
        v.update(titulo=txt(n.get("titulo", ""), 60, "título"), desc=txt(n.get("desc", ""), 1200, "descrição"), valor=numero(n.get("valor"), "valor", 100000),
                 horas=numero(n.get("horas"), "horas", 24), data=data(n.get("data")), inicio=ini, cidade=txt(n.get("cidade", ""), 60, "cidade"),
                 end=txt(n.get("end", ""), 120), area=txt(n.get("area", ""), 30), vagas=q, habs=lista_habs(n.get("habs", [])))
        if v["data"] < hoje():
            raise Erro("Escolha uma data de hoje em diante.")
        v["tipo"] = n.get("tipo")
        if v["tipo"] not in TIPOS:
            raise Erro("Escolha o tipo de contratação.")
        v["agencia"], v["motivo"] = "", ""
        if v["tipo"] == "temporario":
            v["agencia"] = txt(n.get("agencia", ""), 100, "nome da agência de trabalho temporário")
            v["motivo"] = n.get("motivo")
            if v["motivo"] not in MOTIVOS:
                raise Erro("Escolha o motivo do trabalho temporário.")
        if v["tipo"] == "intermitente" and dias_ate(v["data"]) < 3:
            raise Erro("No contrato intermitente, a chamada precisa de 3 dias de antecedência.")
        if nova:
            avisa_vaga_nova(b, s, uid, j, v)
    d["itens"][j] = v
    grava(b, "vagas", uid, d)


def salva_cand(b, uid, p):
    s = tudo(b)
    j, n = itens(p)
    d = s["candidaturas"].get(uid, {"itens": {}})
    c = d["itens"].get(j)
    dono = c["dono"] if c else n.get("dono")
    v = s["vagas"].get(dono, {}).get("itens", {}).get(j) if isinstance(dono, str) else None
    if not v:
        raise Erro("Esta vaga não existe mais.")
    z = situ(s, dono, j, v, uid) if c else ""
    ms = int(time.time() * 1000)
    if "dono" in n:
        if dono == uid:
            raise Erro("Esta vaga é sua.")
        if not s["perfis"].get(uid, {}).get("nome"):
            raise Erro("Preencha seu currículo antes de se candidatar.")
        if not ident(b, uid).get("cpf"):
            raise Erro("Informe seu CPF e nascimento no currículo antes de se candidatar.")
        exige_email(b, uid)
        if z not in ("", "desistiu") or not aberta(s, dono, j, v) or bloq(b, uid, dono):
            raise Erro("Esta vaga não está mais aberta para você.")
        if ocupado(s, uid, j, v):
            raise Erro("Você já tem um turno confirmado nesse horário.")
        if v.get("trab", {}).pop(uid, None) is not None:
            grava(b, "vagas", dono, s["vagas"][dono])
        c = {"dono": dono, "em": ms, "msg": txt(n.get("msg", ""), 300), "st": "ativa"}
        avisa(dono, "Novo candidato", f"{nome_trab(s, uid)} quer o turno {v['titulo']}, {quando(v)}.", f"/#m-{j}", f"c{j}{uid}")
    elif n == {"st": "desistiu"} and z in ("aguardando", "aprovado") and not c.get("entrada"):
        c["st"] = "desistiu"
        if z == "aprovado":
            avisa(dono, "Desistência no turno", f"{nome_trab(s, uid)} desistiu de {v['titulo']}, {quando(v)}. A posição está livre.", f"/#m-{j}", f"c{j}{uid}")
    elif set(n) == {"aceite"} and z == "aprovado" and not c.get("aceite") and v["st"] == "aberta":
        c["aceite"] = ms
        avisa(dono, "Combinado aceito", f"{nome_trab(s, uid)} aceitou o combinado de {v['titulo']}, {quando(v)}.", f"/#m-{j}", f"c{j}{uid}")
        v["trab"][uid]["acW"] = {"nome": s["perfis"][uid].get("nome", ""), "cpf": ident(b, uid).get("cpf") or ""}
        grava(b, "vagas", dono, s["vagas"][dono])
    elif set(n) == {"recebido"} and z == "concluido" and not c.get("recebido") and v["trab"][uid].get("pagoEm"):
        c["recebido"] = ms
    elif set(n) == {"entrada"} and z == "aprovado" and not c.get("entrada") and v["st"] == "aberta":
        if v["data"] != hoje():
            raise Erro("A chegada só pode ser marcada no dia do turno.")
        if not c.get("aceite"):
            raise Erro("Leia e aceite o combinado antes de marcar a chegada.")
        c["entrada"] = ms
    elif set(n) == {"saida"} and z == "aprovado" and c.get("entrada") and not c.get("saida"):
        c["saida"] = ms
    elif set(n) == {"contesta"} and z == "concluido" and not c.get("contesta"):
        x, t = dic(n["contesta"]), v["trab"][uid]
        x = {"horas": numero(x.get("horas"), "horas", 24), "valor": numero(x.get("valor"), "valor", 100000), "motivo": txt(x.get("motivo", ""), 300, "motivo"), "em": ms}
        if (x["horas"], x["valor"]) == (t["horas"], t["valor"]):
            raise Erro("Informe as horas ou o valor que você considera certos.")
        c["contesta"] = x
        avisa(dono, "Turno contestado", f"{nome_trab(s, uid)} discorda das horas ou do valor de {v['titulo']}. Veja e responda.", f"/#m-{j}", f"c{j}{uid}")
    elif set(n) == {"nota"} and z == "concluido" and not c.get("nota") and n["nota"] in (1, 2, 3, 4, 5):
        c["nota"] = n["nota"]
    else:
        raise Erro("Esta ação não vale mais para este turno. Atualize a tela.")
    d["itens"][j] = c
    grava(b, "candidaturas", uid, d)


# ---------------------------------------------------------------- conversa entre a empresa e o candidato
CONVERSA = ("aguardando", "aprovado", "concluido")
_vendo = {}  # quem está com a conversa aberta agora não precisa de aviso


def abre_conversa(b, eu, x):
    """Só existe conversa entre o dono da vaga e quem se candidatou a ela. Devolve (dono, vaga, trabalhador, outro, dados da vaga, pode escrever)."""
    d, j, w = (txt(x.get(k, ""), 40) for k in ("d", "j", "w"))
    v = le(b, "vagas", d).get("itens", {}).get(j)
    s = {"candidaturas": {w: le(b, "candidaturas", w)}}
    if d == w or eu not in (d, w) or not v or not ativo(s, d, j, w):
        raise Erro("Esta conversa não existe.", 404)
    outro = w if eu == d else d
    o = b.execute("SELECT suspenso FROM usuarios WHERE id=?", (outro,)).fetchone()
    pode = bool(o and not o[0]) and v["st"] != "cancelada" and situ(s, d, j, v, w) in CONVERSA and not bloq(b, d, w)
    return d, j, w, outro, v, pode


def mostra_conversa(b, eu, d, j, w, pode):
    l = b.execute("SELECT id, de, texto, em FROM mensagens WHERE dono=? AND vaga=? AND trab=? ORDER BY id DESC LIMIT 200", (d, j, w)).fetchall()[::-1]
    return {"pode": pode, "msgs": [{"id": m["id"], "eu": m["de"] == eu, "texto": m["texto"], "em": m["em"]} for m in l]}


def nao_lidas(b, s, eu, fora):
    """Conversas desta pessoa com a quantidade de mensagens novas."""
    r = []
    for x in b.execute("""SELECT m.dono d, m.vaga j, m.trab w, SUM(m.de<>? AND m.id>COALESCE(l.ate,0)) n FROM mensagens m
        LEFT JOIN lidas l ON l.uid=? AND l.dono=m.dono AND l.vaga=m.vaga AND l.trab=m.trab
        WHERE m.dono=? OR m.trab=? GROUP BY m.dono, m.vaga, m.trab""", (eu, eu, eu, eu)):
        v = s["vagas"].get(x["d"], {}).get("itens", {}).get(x["j"])
        some = (x["w"] if x["d"] == eu else x["d"]) in fora or not v or situ(s, x["d"], x["j"], v, x["w"]) in ("", "desistiu")
        r.append(dict(x) | ({"n": 0} if some else {}))
    return r


# ---------------------------------------------------------------- equipe registrada (contrato intermitente feito fora do app)
def pendentes(b, d, j):
    return b.execute("SELECT count(*) FROM chamadas WHERE dono=? AND vaga=? AND st='chamado' AND ate>?", (d, j, int(time.time() * 1000))).fetchone()[0]


def prazo_resposta(v):
    """Fim do próximo dia útil (segunda a sexta; feriados não são considerados), sem passar do começo do turno."""
    n = agora() + timedelta(days=1)
    while n.weekday() > 4:
        n += timedelta(days=1)
    ini = datetime.fromisoformat(f"{v['data']}T{v['inicio']}").replace(tzinfo=TZ)
    return int(min(n.replace(hour=23, minute=59, second=59, microsecond=0), ini).timestamp() * 1000)


def membro(b, d, w):
    x = b.execute("SELECT * FROM equipe WHERE dono=? AND trab=?", (d, w)).fetchone()
    return dict(x) if x else None


def eq_convidar(b, s, eu, d):
    w, funcao, valor = txt(d.get("w", ""), 40), txt(d.get("funcao", ""), 60, "função"), numero(d.get("valor"), "valor da hora", 1000)
    m, corrige = membro(b, eu, w), d.get("corrigir") is True
    ativa = bool(m and m["st"] in ("convidado", "aceito"))
    if corrige:
        if not ativa:
            raise Erro("Esta pessoa não está na equipe.")
        if (m["funcao"], m["valor"]) == (funcao, valor):
            raise Erro("Mude a função ou o valor da hora.")
    elif ativa:
        raise Erro("Esta pessoa já foi convidada.")
    elif not any(situ(s, eu, j, v, w) in ("aprovado", "concluido") for j, v in s["vagas"].get(eu, {}).get("itens", {}).items()):
        raise Erro("Convide quem já foi aprovado em um turno seu.")
    limite("g" + eu, 30, 86400)
    # corrigir volta ao começo: a pessoa aceita o novo valor e os dois confirmam de novo; a chamada apagada pode ser refeita
    b.execute("DELETE FROM chamadas WHERE dono=? AND trab=? AND st='chamado'", (eu, w))
    b.execute("INSERT OR REPLACE INTO equipe(dono,trab,st,funcao,valor) VALUES(?,?,'convidado',?,?)", (eu, w, funcao, valor))
    if corrige:
        avisa(w, "Convite corrigido", f"{nome_emp(s, eu)} mudou a função ou o valor da hora. Confira e responda de novo.", "/#t", "e" + eu)
    else:
        avisa(w, "Convite para a equipe", f"{nome_emp(s, eu)} quer você na equipe registrada, como {funcao}.", "/#t", "e" + eu)


def eq_responder(b, s, eu, d):
    dono = txt(d.get("d", ""), 40)
    m = membro(b, dono, eu)
    if not m or m["st"] != "convidado":
        raise Erro("Este convite não vale mais.")
    sim = d.get("sim") is True
    b.execute("UPDATE equipe SET st=? WHERE dono=? AND trab=?", ("aceito" if sim else "recusado", dono, eu))
    avisa(dono, "Resposta do convite", f"{nome_trab(s, eu)} " + ("aceitou entrar na equipe. Falta o contrato e o registro." if sim else "não quis entrar na equipe."), "/#e", "e" + eu)


def eq_registro(b, s, eu, d):
    """Cada lado confirma por si; as chamadas só abrem com as duas confirmações."""
    dono, w = txt(d.get("d", ""), 40), txt(d.get("w", ""), 40)
    m = membro(b, dono, w)
    if eu not in (dono, w) or not m or m["st"] != "aceito":
        raise Erro("Esta pessoa não está na equipe.")
    c = "reg_emp" if eu == dono else "reg_trab"
    if not m[c]:
        b.execute(f"UPDATE equipe SET {c}=? WHERE dono=? AND trab=?", (hoje(), dono, w))
        if eu == dono:
            avisa(w, "Confirme seu registro", f"{nome_emp(s, eu)} informou que seu contrato e registro estão prontos. Confira e confirme.", "/#t", "e" + dono)
        else:
            avisa(dono, "Registro confirmado", f"{nome_trab(s, eu)} confirmou o contrato e o registro.", "/#e", "e" + w)


def eq_sair(b, s, eu, d):
    dono, w = txt(d.get("d", ""), 40), txt(d.get("w", ""), 40)
    m = membro(b, dono, w)
    if eu not in (dono, w) or not m or m["st"] not in ("convidado", "aceito"):
        raise Erro("Esta pessoa não está na equipe.")
    b.execute("DELETE FROM equipe WHERE dono=? AND trab=?", (dono, w))
    b.execute("UPDATE chamadas SET st='encerrada' WHERE dono=? AND trab=? AND st='chamado'", (dono, w))
    if eu == dono:
        avisa(w, "Equipe encerrada", f"{nome_emp(s, eu)} tirou você da equipe no app.", "/#t", "e" + dono)
    else:
        avisa(dono, "Saída da equipe", f"{nome_trab(s, eu)} saiu da equipe no app.", "/#e", "e" + w)


def eq_chamar(b, s, eu, d):
    j, w = txt(d.get("j", ""), 40), txt(d.get("w", ""), 40)
    v, m = s["vagas"].get(eu, {}).get("itens", {}).get(j), membro(b, eu, w)
    if not v or v["st"] != "aberta" or v.get("tipo") != "intermitente":
        raise Erro("A chamada só vale para turno intermitente aberto.")
    if not m or m["st"] != "aceito" or not m["reg_emp"] or not m["reg_trab"]:
        raise Erro("Falta confirmar o contrato e o registro desta pessoa.")
    if dias_ate(v["data"]) < 3:
        raise Erro("No contrato intermitente, a chamada precisa de 3 dias de antecedência.")
    if v["valor"] / v["horas"] + 0.005 < m["valor"]:
        rs = lambda x: f"R$ {x:.2f}".replace(".", ",")
        raise Erro(f"Este turno paga {rs(v['valor'] / v['horas'])} por hora, e o combinado com esta pessoa é {rs(m['valor'])}. O valor total precisa ser de {rs(m['valor'] * v['horas'])} ou mais.")
    if situ(s, eu, j, v, w) in ("aguardando", "aprovado", "concluido"):
        raise Erro("Esta pessoa já está neste turno ou se candidatou a ele.")
    if ocupado(s, w, j, v):
        raise Erro("Esta pessoa já tem outro turno confirmado nesse horário.")
    if b.execute("SELECT 1 FROM chamadas WHERE dono=? AND vaga=? AND trab=?", (eu, j, w)).fetchone():
        raise Erro("Esta pessoa já foi chamada para este turno.")
    if ocupadas(s, eu, j, v) + pendentes(b, eu, j) >= v["vagas"]:
        raise Erro("Todas as posições já foram preenchidas ou aguardam resposta.")
    b.execute("INSERT INTO chamadas VALUES(?,?,?,'chamado',?,?)", (eu, j, w, int(time.time() * 1000), prazo_resposta(v)))
    avisa(w, "Chamada de " + nome_emp(s, eu), f"{v['titulo']}, {quando(v)}. Você pode aceitar ou recusar.", "/#t", "s" + j)


def eq_atender(b, s, eu, d):
    dono, j = txt(d.get("d", ""), 40), txt(d.get("j", ""), 40)
    x = b.execute("SELECT * FROM chamadas WHERE dono=? AND vaga=? AND trab=? AND st='chamado'", (dono, j, eu)).fetchone()
    v = s["vagas"].get(dono, {}).get("itens", {}).get(j)
    ms = int(time.time() * 1000)
    if not x or not v or v["st"] != "aberta" or x["ate"] <= ms:
        raise Erro("Esta chamada não vale mais.")
    sim = d.get("sim") is True
    if sim:
        if ocupadas(s, dono, j, v) >= v["vagas"]:
            raise Erro("Todas as posições já foram preenchidas.")
        if ocupado(s, eu, j, v):
            raise Erro("Você já tem um turno confirmado nesse horário.")
        c = s["candidaturas"].setdefault(eu, {"itens": {}})
        c["itens"][j] = {"dono": dono, "em": ms, "msg": "", "st": "ativa", "aceite": ms}
        v.setdefault("trab", {})[eu] = {"st": "aprovado", "comb": combinado(b, s, dono, v), "acW": {"nome": s["perfis"].get(eu, {}).get("nome", ""), "cpf": ident(b, eu).get("cpf") or ""}}
        grava(b, "candidaturas", eu, c)
        grava(b, "vagas", dono, s["vagas"][dono])
    b.execute("UPDATE chamadas SET st=? WHERE dono=? AND vaga=? AND trab=?", ("aceita" if sim else "recusada", dono, j, eu))
    # recusar é direito de quem trabalha: não muda nota nem histórico
    avisa(dono, "Chamada aceita" if sim else "Chamada recusada", f"{nome_trab(s, eu)}: {v['titulo']}, {quando(v)}." + ("" if sim else " Você pode chamar outra pessoa."), f"/#m-{j}", f"c{j}{eu}")


EQ = {"convidar": eq_convidar, "responder": eq_responder, "registro": eq_registro, "sair": eq_sair, "chamar": eq_chamar, "atender": eq_atender}


def ve_equipe(b, s, eu, fora):
    if not EQUIPE or not eu:
        return {"on": EQUIPE, "gente": [], "chamadas": []}
    ms, outro = int(time.time() * 1000), lambda x: x["trab"] if x["dono"] == eu else x["dono"]
    gente = [{"d": x["dono"], "w": x["trab"], "st": x["st"], "funcao": x["funcao"], "valor": x["valor"], "regE": x["reg_emp"], "regT": x["reg_trab"],
              "nome": nome_trab(s, x["trab"]) if x["dono"] == eu else nome_emp(s, x["dono"])}
             for x in b.execute("SELECT * FROM equipe WHERE dono=? OR trab=?", (eu, eu)) if outro(x) not in fora]
    ch = [{"d": x["dono"], "j": x["vaga"], "w": x["trab"], "ate": x["ate"], "st": "vencida" if x["st"] == "chamado" and x["ate"] <= ms else x["st"]}
          for x in b.execute("SELECT * FROM chamadas WHERE dono=? OR trab=?", (eu, eu)) if outro(x) not in fora]
    return {"on": True, "gente": gente, "chamadas": ch}


@app.post("/api/equipe")
def api_equipe():
    d = corpo()
    f = EQ.get(d.get("acao")) if isinstance(d.get("acao"), str) else None
    if not EQUIPE or not f:
        raise Erro("Esta função ainda não está ligada.", 404)
    with banco(True) as b:
        u = usuario(b)
        eu = u["id"]
        limite("w" + eu, 120, 60)
        outro = next((x for x in (d.get("w"), d.get("d")) if isinstance(x, str) and x and x != eu), "")
        o = b.execute("SELECT suspenso FROM usuarios WHERE id=?", (outro,)).fetchone()
        if d["acao"] != "sair" and (not o or o[0] or bloq(b, eu, outro)):
            raise Erro("Não é possível fazer isso com esta conta.")
        f(b, tudo(b), eu, d)
        return jsonify(estado(b, u))


# ---------------------------------------------------------------- o que cada pessoa pode ver
def estado(b, u):
    s = tudo(b)
    eu = u["id"] if u else None
    r = {c: {} for c in COLS}
    blk = {x[0] for x in b.execute("SELECT para FROM bloqueios WHERE de=? UNION SELECT de FROM bloqueios WHERE para=?", (eu, eu))} if eu else set()
    susp = {x[0] for x in b.execute("SELECT id FROM usuarios WHERE suspenso=1")}
    ids = {x["uid"]: x for x in b.execute("SELECT uid, cnpj_ok, verif FROM identidade")}
    selo = lambda i: i in ids and ids[i]["verif"] == "ok"
    notas, porw = {}, {}
    for w, x in s["candidaturas"].items():
        for j, c in x["itens"].items():
            porw.setdefault((c["dono"], j), []).append(w)
            if c.get("nota"):
                notas.setdefault(c["dono"], []).append(c["nota"])

    def poe_emp(d):
        e = s["perfis"].get(d, {}).get("emp")
        if e:
            l = notas.get(d, [])
            r["perfis"].setdefault(d, {})["emp"] = {k: v for k, v in e.items() if k != "tel"} | {"nt": [len(l), round(sum(l) / len(l), 1) if l else 0], "cnpjOk": bool(d in ids and ids[d]["cnpj_ok"]), "ver": selo(d)}

    def poe_vaga(d, j, v, trab):
        poe_emp(d)
        a = r["vagas"].setdefault(d, {"itens": {}})["itens"]
        if j in a:
            a[j]["trab"].update(trab)
        else:
            a[j] = {k: v[k] for k in v if k != "trab"} | {"trab": dict(trab), "ocup": ocupadas(s, d, j, v)}

    vistos = set()
    for d, x in s["vagas"].items():
        for j, v in x["itens"].items():
            tr = v.get("trab", {})
            if d == eu:
                ws = [w for w in porw.get((d, j), []) if (w not in blk and w not in susp) or tr.get(w, {}).get("st") in ("aprovado", "concluido")]
                poe_vaga(d, j, v, {w: tr[w] for w in ws if w in tr})
                for w in ws:
                    vistos.add(w)
                    r["candidaturas"].setdefault(w, {"itens": {}})["itens"][j] = ativo(s, d, j, w)
                    pw = s["perfis"].get(w, {})
                    pub = r["perfis"].setdefault(w, {})
                    pub.update({k: pw[k] for k in ("nome", "cidade", "bio", "habs", "exp", "cursos") if k in pw} | {"ver": selo(w)})
                    if situ(s, d, j, v, w) in ("aprovado", "concluido") and pw.get("tel"):
                        pub["tel"] = pw["tel"]  # contato só depois de aprovar
            elif eu and ativo(s, d, j, eu):
                poe_vaga(d, j, v, {eu: tr[eu]} if eu in tr else {})
                t = s["perfis"].get(d, {}).get("emp", {}).get("tel")
                if t and situ(s, d, j, v, eu) in ("aprovado", "concluido"):
                    r["perfis"][d].setdefault("emp", {})["tel"] = t
            elif d not in blk and d not in susp and aberta(s, d, j, v):
                poe_vaga(d, j, v, {})
    # histórico dos candidatos, sem valores pagos
    for d, x in s["vagas"].items():
        for j, v in x["itens"].items():
            for w, t in v.get("trab", {}).items():
                if d != eu and w in vistos and w != eu and t["st"] == "concluido" and ativo(s, d, j, w):
                    poe_vaga(d, j, v, {w: {k: t[k] for k in ("st", "horas", "nota", "coment", "habs")}})
                    r["candidaturas"][w]["itens"][j] = {"dono": d, "st": "ativa"}
    if eu:
        r["perfis"][eu] = r["perfis"].get(eu, {}) | s["perfis"].get(eu, {})
        if "emp" in r["perfis"][eu]:
            l = notas.get(eu, [])
            r["perfis"][eu]["emp"] = r["perfis"][eu]["emp"] | {"nt": [len(l), round(sum(l) / len(l), 1) if l else 0]}
        r["candidaturas"][eu] = s["candidaturas"].get(eu, {"itens": {}})
    meus = [{"id": x[0], "nome": (lambda p: p.get("emp", {}).get("nome") or p.get("nome") or "Conta")(s["perfis"].get(x[0], {}))} for x in b.execute("SELECT para FROM bloqueios WHERE de=?", (eu,))] if eu else []
    i = ident(b, eu) if eu else {}
    sup = b.execute("SELECT count(*), COALESCE(SUM(adm=1 AND lida=0),0) FROM suporte WHERE uid=?", (eu,)).fetchone() if eu else (0, 0)
    meu = {"nasc": i.get("nasc") or "", "cpf": f"***.{i['cpf'][3:6]}.{i['cpf'][6:9]}-**" if i.get("cpf") else "", "cnpj": i.get("cnpj") or "", "resp": i.get("resp") or "", "razao": i.get("razao") or "", "cnpjOk": bool(i.get("cnpj_ok")),
           "verif": i.get("verif", "nao"), "motivo": i.get("motivo", ""), "falta": bool(u and email_ligado() and not u["confirmado"])}
    return {"S": r, "id": meu, "eu": eu, "email": u["email"] if u else None, "admin": bool(u and u["admin"]), "bloqueados": meus, "recupera": email_ligado(),
            "push": VAPID_PUB, "equipe": ve_equipe(b, s, eu, blk | susp), "conv": nao_lidas(b, s, eu, blk | susp) if eu else [],
            "sup": {"tem": bool(sup[0]), "n": sup[1]}, "admN": b.execute("SELECT count(*) FROM suporte WHERE adm=0 AND lida=0").fetchone()[0] if u and u["admin"] else 0}


# ---------------------------------------------------------------- API
@app.get("/api/estado")
def api_estado():
    with banco() as b:
        return jsonify(estado(b, usuario(b, False)))


@app.post("/api/criar")
def api_criar():
    d = corpo()
    limite("c" + request.remote_addr, 10, 3600)
    em, se = txt(d.get("email", ""), 120).lower(), d.get("senha")
    if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", em):
        raise Erro("Confira o e-mail.")
    if not isinstance(se, str) or not 8 <= len(se) <= 200:
        raise Erro("A senha precisa de pelo menos 8 caracteres.")
    if d.get("aceite") is not True:
        raise Erro("Aceite os termos e confirme que tem 18 anos ou mais.")
    h = generate_password_hash(se)
    with banco(True) as b:
        if b.execute("SELECT 1 FROM usuarios WHERE email=?", (em,)).fetchone():
            raise Erro("Já existe uma conta com este e-mail.")
        uid = secrets.token_hex(8)
        b.execute("INSERT INTO usuarios(id,email,senha,criado) VALUES(?,?,?,?)", (uid, em, h, agora().isoformat()))
        u = b.execute("SELECT * FROM usuarios WHERE id=?", (uid,)).fetchone()
        entra(u)
        return jsonify(estado(b, u))


FALSA = generate_password_hash(secrets.token_hex(8))


@app.post("/api/entrar")
def api_entrar():
    d = corpo()
    em, se = txt(d.get("email", ""), 120).lower(), d.get("senha")
    limite("e" + request.remote_addr, 30, 900)
    limite("m" + em, 10, 900)
    with banco() as b:
        u = b.execute("SELECT * FROM usuarios WHERE email=?", (em,)).fetchone()
        ok = check_password_hash(u["senha"] if u else FALSA, se if isinstance(se, str) else "")
        if not u or not ok:
            raise Erro("E-mail ou senha incorretos.", 401)
        if u["suspenso"]:
            raise Erro("Esta conta está suspensa.", 403)
        entra(u)
        return jsonify(estado(b, u))


@app.post("/api/sair")
def api_sair():
    ep = corpo().get("endpoint")
    if isinstance(ep, str) and session.get("uid"):  # quem sai para de receber avisos neste aparelho
        with banco(True) as b:
            b.execute("DELETE FROM push WHERE endpoint=? AND uid=?", (ep, session["uid"]))
    session.clear()
    return api_estado()


@app.post("/api/codigo")
def api_codigo():
    em = txt(corpo().get("email", ""), 120).lower()
    limite("k" + request.remote_addr, 5, 3600)
    limite("k" + em, 3, 3600)
    if not os.environ.get("SMTP_HOST"):
        raise Erro("A recuperação por e-mail ainda não foi ligada neste servidor.")
    cod = f"{secrets.randbelow(10**6):06d}"
    with banco(True) as b:
        n = b.execute("UPDATE usuarios SET codigo=?, codigo_ate=?, codigo_erros=0 WHERE email=?", (generate_password_hash(cod), time.time() + 1200, em)).rowcount
    if n:
        threading.Thread(target=manda, args=(em, "Seu código do Escala Livre", f"Seu código do Escala Livre é {cod}. Ele vale por 20 minutos.\n\nSe não foi você, ignore este e-mail."), daemon=True).start()
    return jsonify(ok=True)


@app.post("/api/confirmar")
def api_confirmar():
    d = corpo()
    with banco(True) as b:
        u = usuario(b)
        limite("f" + u["id"], 20, 900)
        val = u["codigo"] and u["codigo_ate"] > time.time() and u["codigo_erros"] < 5
        ok = val and check_password_hash(u["codigo"], str(d.get("codigo", "")))
        if ok:
            b.execute("UPDATE usuarios SET confirmado=1, codigo=NULL WHERE id=?", (u["id"],))
        elif val:
            b.execute("UPDATE usuarios SET codigo_erros=codigo_erros+1 WHERE id=?", (u["id"],))
        r = estado(b, usuario(b)) if ok else None
    if not ok:
        raise Erro("Código errado ou vencido.")
    return jsonify(r)


@app.before_request
def _tamanho():
    if request.path == "/api/documento":
        request.max_content_length = 3 * 1024 * 1024


@app.post("/api/documento")
def api_documento():
    d = corpo()
    with banco(True) as b:
        u = usuario(b)
        limite("i" + u["id"], 5, 3600)
        i = ident(b, u["id"])
        if not (i.get("cpf") or i.get("cnpj")):
            raise Erro("Preencha seu currículo ou sua empresa antes.")
        if i["verif"] == "ok":
            raise Erro("Seu perfil já está verificado.")
        try:
            img = base64.b64decode(str(d.get("imagem", "")).removeprefix("data:image/jpeg;base64,"), validate=True)
        except ValueError:
            raise Erro("Envie uma foto do documento.")
        if not img.startswith(b"\xff\xd8\xff") or len(img) > 2 * 1024 * 1024:
            raise Erro("Envie uma foto do documento com até 2 MB.")
        b.execute("INSERT INTO documentos VALUES(?,?,?) ON CONFLICT(uid) DO UPDATE SET img=excluded.img, em=excluded.em", (u["id"], img, time.time()))
        grava_ident(b, u["id"], verif="analise", motivo="")
        return jsonify(estado(b, u))


@app.get("/api/admin/documento/<uid>")
def api_ver_doc(uid):
    with banco() as b:
        if not usuario(b)["admin"]:
            raise Erro("Só para administradores.", 403)
        x = b.execute("SELECT img FROM documentos WHERE uid=?", (uid,)).fetchone()
    return Response(x["img"], mimetype="image/jpeg") if x else Response("", 404)


def manda(para, assunto, texto):
    try:
        m = EmailMessage()
        m["From"], m["To"], m["Subject"] = os.environ.get("SMTP_DE") or os.environ["SMTP_USER"], para, assunto
        m.set_content(texto)
        with smtplib.SMTP(os.environ["SMTP_HOST"], int(os.environ.get("SMTP_PORT", 587)), timeout=20) as x:
            x.starttls()
            x.login(os.environ["SMTP_USER"], os.environ["SMTP_SENHA"])
            x.send_message(m)
    except Exception as e:
        app.logger.error("falha no e-mail: %s", type(e).__name__)


@app.post("/api/senha")
def api_senha():
    d = corpo()
    em, nova = txt(d.get("email", ""), 120).lower(), d.get("senha")
    limite("s" + request.remote_addr, 20, 900)
    if not isinstance(nova, str) or not 8 <= len(nova) <= 200:
        raise Erro("A senha precisa de pelo menos 8 caracteres.")
    with banco(True) as b:
        u = b.execute("SELECT * FROM usuarios WHERE email=?", (em,)).fetchone()
        val = u and u["codigo"] and u["codigo_ate"] > time.time() and u["codigo_erros"] < 5
        ok = val and check_password_hash(u["codigo"], str(d.get("codigo", "")))
        if ok:
            b.execute("UPDATE usuarios SET senha=?, versao=versao+1, confirmado=1, codigo=NULL WHERE id=?", (generate_password_hash(nova), u["id"]))
        elif val:
            b.execute("UPDATE usuarios SET codigo_erros=codigo_erros+1 WHERE id=?", (u["id"],))
    if not ok:
        raise Erro("Código errado ou vencido.")
    return jsonify(ok=True)


@app.post("/api/salvar")
def api_salvar():
    d = corpo()
    if d.get("col") == "perfis" and isinstance(d.get("p"), dict) and isinstance(d["p"].get("emp"), dict):
        # consulta externa fora da transação, para não travar o banco
        with banco() as b:
            uid = usuario(b)["id"]
        limite("r" + uid, 10, 600)
        d["p"]["emp"] = dict(d["p"]["emp"], _receita=receita(cnpj_ok(d["p"]["emp"].get("cnpj"))))
    f = {"perfis": salva_perfil, "vagas": salva_vaga, "candidaturas": salva_cand}.get(d.get("col"))
    if not f:
        raise Erro("Dados inválidos.")
    with banco(True) as b:
        u = usuario(b)
        limite("w" + u["id"], 120, 60)
        f(b, u["id"], d.get("p"))
        return jsonify(estado(b, u))


@app.post("/api/conversa")
def api_conversa():
    d = corpo()
    with banco() as b:
        eu = usuario(b)["id"]
        limite("q" + eu, 120, 60)
        a, j, w, _, _, pode = abre_conversa(b, eu, d)
        r = mostra_conversa(b, eu, a, j, w, pode)
        x = b.execute("SELECT ate FROM lidas WHERE uid=? AND dono=? AND vaga=? AND trab=?", (eu, a, j, w)).fetchone()
        ate = x[0] if x else 0
    if len(_vendo) > 20000:
        _vendo.clear()
    _vendo[(eu, a, j, w)] = time.time()
    r["novas"] = any(not m["eu"] and m["id"] > ate for m in r["msgs"])
    if r["novas"]:
        with banco(True) as b:
            usuario(b)  # a conta pode ter sido excluída entre a leitura e a gravação
            b.execute("INSERT INTO lidas VALUES(?,?,?,?,?) ON CONFLICT(uid,dono,vaga,trab) DO UPDATE SET ate=max(ate, excluded.ate)", (eu, a, j, w, r["msgs"][-1]["id"]))
    return jsonify(r)


@app.post("/api/mensagem")
def api_mensagem():
    d = corpo()
    with banco(True) as b:
        eu = usuario(b)["id"]
        a, j, w, outro, v, pode = abre_conversa(b, eu, d)
        if not pode:
            raise Erro("Esta conversa está encerrada.")
        t = txt(d.get("texto", ""), 1000, "mensagem")
        limite("t" + eu, 30, 60)
        b.execute("INSERT INTO mensagens(dono,vaga,trab,de,texto,em) VALUES(?,?,?,?,?,?)", (a, j, w, eu, t, int(time.time() * 1000)))
        if time.time() - _vendo.get((outro, a, j, w), 0) > 12:
            s = {"perfis": {eu: le(b, "perfis", eu)}}
            # o texto fica fora do aviso, porque ele aparece na tela bloqueada
            avisa(outro, "Mensagem de " + (nome_emp(s, eu) if eu == a else nome_trab(s, eu)), f"Sobre o turno {v['titulo']}. Toque para ler.", f"/#c-{a}-{j}-{w}", f"m{j}{w}")
        return jsonify(mostra_conversa(b, eu, a, j, w, pode))


@app.post("/api/suporte")
def api_suporte():
    """Conversa da administração com uma pessoa. Só a administração começa, e só com quem está numa denúncia. Ninguém vê a conversa do outro."""
    d = corpo()
    with banco(True) as b:
        u = usuario(b)
        eu, uid = u["id"], txt(d.get("uid", ""), 40)
        limite("q" + eu, 120, 60)
        adm = bool(u["admin"] and uid and uid != eu)
        if uid and uid != eu and not adm:
            raise Erro("Só para administradores.", 403)
        uid = uid or eu
        o = b.execute("SELECT suspenso FROM usuarios WHERE id=?", (uid,)).fetchone()
        tem = b.execute("SELECT 1 FROM suporte WHERE uid=?", (uid,)).fetchone()
        if not o or not (tem or adm and b.execute("SELECT 1 FROM denuncias WHERE resolvida=0 AND (de=? OR alvo=?)", (uid, uid)).fetchone()):
            raise Erro("Esta conversa não existe.", 404)
        if d.get("texto") is not None:
            t = txt(d["texto"], 1000, "mensagem")
            if o[0]:
                raise Erro("Esta conta está suspensa. Reative para conversar.")
            limite("t" + eu, 30, 60)
            b.execute("INSERT INTO suporte(uid,adm,texto,em) VALUES(?,?,?,?)", (uid, int(adm), t, int(time.time() * 1000)))
            if adm and time.time() - _vendo.get((uid, "s", uid, ""), 0) > 12:
                avisa(uid, "Mensagem da administração", "A administração do Escala Livre escreveu para você. Toque para ler.", "/#s", "sup")
            elif not adm:
                for (x,) in b.execute("SELECT id FROM usuarios WHERE admin=1 AND suspenso=0").fetchall():
                    if x != eu and time.time() - _vendo.get((x, "s", uid, ""), 0) > 12:
                        avisa(x, "Resposta para a administração", "Uma pessoa respondeu. Toque para ler.", "/#a", "a" + uid)
        novas = b.execute("UPDATE suporte SET lida=1 WHERE uid=? AND adm=? AND lida=0", (uid, int(not adm))).rowcount
        l = b.execute("SELECT * FROM suporte WHERE uid=? ORDER BY id DESC LIMIT 200", (uid,)).fetchall()[::-1]
        _vendo[(eu, "s", uid, "")] = time.time()
        return jsonify(pode=not o[0], novas=bool(novas), msgs=[{"id": m["id"], "eu": bool(m["adm"]) == adm, "texto": m["texto"], "em": m["em"]} for m in l])


@app.post("/api/push")
def api_push():
    d = corpo()
    with banco(True) as b:
        u = usuario(b)
        limite("p" + u["id"], 30, 600)
        s = dic(d.get("sub"))
        ep = s.get("endpoint")
        if d.get("remover"):
            b.execute("DELETE FROM push WHERE endpoint=? AND uid=?", (str(ep), u["id"]))
            return jsonify(ok=True)
        k = dic(s.get("keys"))
        if not isinstance(ep, str) or len(ep) > 1000 or not PUSH_HOSTS.match(ep):
            raise Erro("Este navegador não permite avisos.")
        try:
            p, a = (base64.urlsafe_b64decode(k.get(n, "") + "==") for n in ("p256dh", "auth"))
        except (ValueError, TypeError):
            raise Erro("Dados inválidos.")
        if len(p) != 65 or p[0] != 4 or len(a) != 16:
            raise Erro("Dados inválidos.")
        ja = b.execute("SELECT vagas FROM push WHERE endpoint=? AND uid=?", (ep, u["id"])).fetchone()
        vagas = int(d["vagas"]) if isinstance(d.get("vagas"), bool) else ja[0] if ja else 1
        b.execute("INSERT OR REPLACE INTO push VALUES(?,?,?,?,?,?,?)", (ep, u["id"], u["versao"], k["p256dh"], k["auth"], vagas, time.time()))
        b.execute("DELETE FROM push WHERE uid=? AND endpoint NOT IN (SELECT endpoint FROM push WHERE uid=? ORDER BY em DESC LIMIT 10)", (u["id"], u["id"]))
        return jsonify(ok=True, vagas=bool(vagas))


def celula(v):
    """Texto que começa com = + - @ viraria fórmula ao abrir a planilha."""
    v = " ".join(str(v or "").split())
    return "'" + v if v[:1] in ("=", "+", "-", "@") else v


@app.get("/api/horas")
def api_horas():
    """Planilha do mês para o contador: só turnos concluídos da própria empresa."""
    mes = request.args.get("mes", "")
    if not re.fullmatch(r"20\d\d-(0[1-9]|1[0-2])", mes):
        raise Erro("Escolha o mês.")
    with banco() as b:
        eu = usuario(b)["id"]
        limite("h" + eu, 30, 3600)
        s = tudo(b)
    dec = lambda n: f"{n:.2f}".replace(".", ",")
    dia = lambda d: "/".join(reversed(d.split("-"))) if d else ""
    hora = lambda ms: datetime.fromtimestamp(ms / 1000, TZ).strftime("%d/%m/%Y %H:%M") if ms else ""
    nomes = {"temporario": "Temporário por agência", "intermitente": "Intermitente", "autonomo": "Autônomo"}
    l = []
    for j, v in s["vagas"].get(eu, {}).get("itens", {}).items():
        for w, t in v.get("trab", {}).items():
            if t.get("st") != "concluido" or not v["data"].startswith(mes):
                continue
            k, a, c = t.get("comb") or v, t.get("acW") or {}, s["candidaturas"].get(w, {}).get("itens", {}).get(j, {})
            q, r = c.get("contesta") or {}, t.get("contR") or {}
            cont = "" if not q else "em aberto" if not r else "aceita pela empresa" if r["aceita"] else "sem acordo"
            cpf = a.get("cpf", "")  # só existe depois que a pessoa aceitou o combinado
            l.append((v["data"], v["inicio"], [celula(a.get("nome") or nome_trab(s, w)), f"{cpf[:3]}.{cpf[3:6]}.{cpf[6:9]}-{cpf[9:]}" if cpf else "", nomes.get(k.get("tipo"), ""), celula(k.get("agencia")), celula(k["titulo"]),
                      dia(v["data"]), v["inicio"], hora(c.get("entrada")), hora(c.get("saida")), dec(k["horas"]), dec(t["horas"]), dec(k["valor"]), dec(t["valor"]), dia(t.get("pagoEm")), hora(c.get("recebido")), cont, dec(q["horas"]) if q else "", dec(q["valor"]) if q else "", j]))
    if not l:
        raise Erro("Nenhum turno concluído neste mês.", 404)
    f = io.StringIO()
    x = csv.writer(f, delimiter=";", lineterminator="\r\n")
    x.writerow(["Nome", "CPF", "Contratação", "Agência", "Serviço", "Data", "Início previsto", "Chegada", "Saída", "Horas previstas", "Horas informadas pela empresa", "Valor combinado (R$)", "Valor registrado (R$)", "Pago em", "Recebimento confirmado em", "Contestação", "Horas segundo o trabalhador", "Valor segundo o trabalhador (R$)", "Código do turno"])
    x.writerows(r for _, _, r in sorted(l, key=lambda i: i[:2]))
    return Response("\ufeff" + f.getvalue(), mimetype="text/csv", headers={"Content-Disposition": f'attachment; filename="escala-livre-horas-{mes}.csv"'})


@app.post("/api/bloquear")
def api_bloquear():
    d = corpo()
    with banco(True) as b:
        u = usuario(b)
        alvo = txt(d.get("id", ""), 40)
        if d.get("desfazer"):
            b.execute("DELETE FROM bloqueios WHERE de=? AND para=?", (u["id"], alvo))
        elif alvo != u["id"] and b.execute("SELECT 1 FROM usuarios WHERE id=?", (alvo,)).fetchone():
            b.execute("INSERT OR IGNORE INTO bloqueios VALUES(?,?)", (u["id"], alvo))
        return jsonify(estado(b, u))


@app.post("/api/denunciar")
def api_denunciar():
    d = corpo()
    with banco(True) as b:
        u = usuario(b)
        limite("d" + u["id"], 10, 3600)
        b.execute("INSERT INTO denuncias(de,alvo,vaga,motivo,em) VALUES(?,?,?,?,?)", (u["id"], txt(d.get("alvo", ""), 40, "alvo"), txt(d.get("vaga", ""), 40), txt(d.get("motivo", ""), 600, "motivo"), agora().strftime("%d/%m/%Y %H:%M")))
    if CONTATO and os.environ.get("SMTP_HOST"):
        threading.Thread(target=manda, args=(CONTATO, "Nova denúncia no Escala Livre", "Abra o app com a conta de administrador para analisar."), daemon=True).start()
    return jsonify(ok=True)


@app.route("/api/admin", methods=["GET", "POST"])
def api_admin():
    with banco(True) as b:
        u = usuario(b)
        if not u["admin"]:
            raise Erro("Só para administradores.", 403)
        if request.method == "POST":
            d = corpo()
            a, alvo = d.get("acao"), txt(d.get("alvo", ""), 40)
            if a in ("suspender", "reativar") and alvo != u["id"]:
                b.execute("UPDATE usuarios SET suspenso=?, versao=versao+1 WHERE id=?", (int(a == "suspender"), alvo))
            elif a == "tirar":
                x = le(b, "vagas", alvo)
                if d.get("vaga") in x.get("itens", {}):
                    x["itens"][d["vaga"]]["st"] = "cancelada"
                    grava(b, "vagas", alvo, x)
            elif a == "resolver":
                b.execute("UPDATE denuncias SET resolvida=1 WHERE id=?", (d.get("id"),))
            elif a in ("aprovar", "reprovar") and b.execute("SELECT 1 FROM documentos WHERE uid=?", (alvo,)).fetchone():
                b.execute("DELETE FROM documentos WHERE uid=?", (alvo,))
                grava_ident(b, alvo, verif="ok" if a == "aprovar" else "recusado", motivo="" if a == "aprovar" else "A foto não permitiu confirmar seus dados. Envie outra, nítida e com o documento inteiro.", verif_em=hoje())
        limpa_docs(b)
        s = tudo(b)
        # só a conversa entre quem denunciou e o denunciado, naquela vaga, e só enquanto a denúncia está aberta
        conversa = lambda x: [{"quem": nome(m["de"]), "texto": m["texto"], "em": m["em"]} for m in b.execute("SELECT * FROM mensagens WHERE vaga=? AND ((dono=? AND trab=?) OR (dono=? AND trab=?)) ORDER BY id DESC LIMIT 50", (x["vaga"], x["de"], x["alvo"], x["alvo"], x["de"])).fetchall()[::-1]]
        nome = lambda i: (lambda p: p.get("emp", {}).get("nome") or p.get("nome") or "Conta sem nome")(s["perfis"].get(i, {}))
        sus = {x[0] for x in b.execute("SELECT id FROM usuarios WHERE suspenso=1")}
        fila = [{"uid": x["uid"], "nome": s["perfis"].get(x["uid"], {}).get("nome", ""), "emp": s["perfis"].get(x["uid"], {}).get("emp", {}).get("nome", "")} | {k: x[k] or "" for k in ("cpf", "nasc", "cnpj", "resp", "razao")} for x in b.execute("SELECT i.* FROM identidade i JOIN documentos d ON d.uid=i.uid ORDER BY d.em")]
        sup = [{"uid": x["uid"], "nome": nome(x["uid"]), "n": x["n"], "em": x["em"]} for x in b.execute("SELECT uid, SUM(adm=0 AND lida=0) n, MAX(em) em FROM suporte GROUP BY uid ORDER BY n>0 DESC, em DESC LIMIT 200")]
        return jsonify(fila=fila, sup=sup, contas=b.execute("SELECT count(*) FROM usuarios").fetchone()[0], vagas=sum(len(x["itens"]) for x in s["vagas"].values()),
                       denuncias=[dict(x) | {"nome": nome(x["alvo"]), "quem": nome(x["de"]), "titulo": s["vagas"].get(x["alvo"], {}).get("itens", {}).get(x["vaga"], {}).get("titulo", ""), "suspenso": x["alvo"] in sus, "conversa": conversa(x)} for x in b.execute("SELECT * FROM denuncias WHERE resolvida=0 ORDER BY id DESC LIMIT 200").fetchall()])


@app.post("/api/excluir")
def api_excluir():
    d = corpo()
    with banco(True) as b:
        u = usuario(b)
        limite("x" + u["id"], 5, 900)
        if not check_password_hash(u["senha"], str(d.get("senha", ""))):
            raise Erro("Senha incorreta.", 401)
        uid, s = u["id"], tudo(b)
        # turnos já concluídos ficam com a outra parte; combinado e recibo mantêm nome e CPF/CNPJ, porque são comprovante
        c = {j: {k: x[k] for k in ("dono", "st", "aceite", "recebido", "contesta") if k in x} for j, x in s["candidaturas"].get(uid, {}).get("itens", {}).items()
             if s["vagas"].get(x["dono"], {}).get("itens", {}).get(j, {}).get("trab", {}).get(uid, {}).get("st") == "concluido"}
        v = {j: x | {"st": "cancelada", "desc": "", "end": ""} for j, x in s["vagas"].get(uid, {}).get("itens", {}).items() if any(t["st"] == "concluido" for t in x.get("trab", {}).values())}
        b.execute("DELETE FROM docs WHERE uid=?", (uid,))
        if c:
            grava(b, "candidaturas", uid, {"itens": c})
        if v:
            grava(b, "vagas", uid, {"itens": v})
        if c or v:
            grava(b, "perfis", uid, {"nome": "Conta excluída"} | ({"emp": {"nome": s["perfis"].get(uid, {}).get("emp", {}).get("nome", "Empresa")}} if v else {}))
        b.execute("DELETE FROM bloqueios WHERE de=? OR para=?", (uid, uid))
        b.execute("DELETE FROM denuncias WHERE de=?", (uid,))
        b.execute("DELETE FROM push WHERE uid=?", (uid,))
        b.execute("DELETE FROM equipe WHERE dono=? OR trab=?", (uid, uid))
        b.execute("DELETE FROM chamadas WHERE dono=? OR trab=?", (uid, uid))
        b.execute("DELETE FROM mensagens WHERE dono=? OR trab=?", (uid, uid))
        b.execute("DELETE FROM suporte WHERE uid=?", (uid,))
        b.execute("DELETE FROM lidas WHERE uid=? OR dono=? OR trab=?", (uid, uid, uid))
        b.execute("DELETE FROM identidade WHERE uid=?", (uid,))
        b.execute("DELETE FROM documentos WHERE uid=?", (uid,))
        b.execute("DELETE FROM usuarios WHERE id=?", (uid,))
        session.clear()
        return jsonify(estado(b, None))


# ---------------------------------------------------------------- páginas
@app.after_request
def cab(r):
    r.headers["X-Content-Type-Options"] = "nosniff"
    r.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    r.headers["Content-Security-Policy"] = "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; font-src https://fonts.gstatic.com; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
    if request.path.startswith("/api/"):
        r.headers["Cache-Control"] = "no-store"
    if PRODUCAO:
        r.headers["Strict-Transport-Security"] = "max-age=31536000"
    return r


@app.get("/")
def inicio():
    h = (BASE / "static/index.html").read_text("utf-8").replace('<html lang="pt-BR">', '<html lang="pt-BR" data-api>', 1)
    h = h.replace("<title>", '<link rel="manifest" href="/manifest.json"><link rel="icon" href="/icone-192.png"><link rel="apple-touch-icon" href="/icone-192.png"><meta name="theme-color" content="#0c2340"><meta name="description" content="Trabalho por turno: a empresa publica as horas e o valor, você se candidata."><title>', 1)
    return Response(h, mimetype="text/html", headers={"Cache-Control": "no-cache"})


@app.get("/<path:p>")
def arquivo(p):
    if p == ".well-known/assetlinks.json":
        dig = [x.strip() for x in os.environ.get("ANDROID_SHA256", "").split(",") if x.strip()]
        return jsonify([{"relation": ["delegate_permission/common.handle_all_urls"], "target": {"namespace": "android_app", "package_name": os.environ.get("ANDROID_PACOTE", ""), "sha256_cert_fingerprints": dig}}] if dig else [])
    if p in ("privacidade", "termos", "excluir-conta"):
        h = (BASE / f"static/{p}.html").read_text("utf-8")
        from html import escape
        h = h.replace("{{CONTATO}}", escape(CONTATO or "contato ainda não informado")).replace("{{RESPONSAVEL}}", escape(RESPONSAVEL or "responsável ainda não informado"))
        return Response(h, mimetype="text/html")
    if p in ("manifest.json", "sw.js", "icone-192.png", "icone-512.png", "icone-mascara-512.png", "offline.html"):
        return send_from_directory(BASE / "static", p)
    return Response("Página não encontrada.", 404)


@app.get("/saude")
def saude():
    return "ok"


cria_banco()

if __name__ == "__main__":
    from waitress import serve
    porta = int(os.environ.get("PORT", 8000))
    print(f"Escala Livre em http://localhost:{porta}")
    serve(app, host="0.0.0.0", port=porta, threads=8)

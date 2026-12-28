"""Testes de conversa e avisos, com empresa e trabalhador. Rodam num banco temporário: python testes.py"""
import base64, json, os, tempfile, unittest

from unittest import mock

os.environ["EQUIPE"] = "1"
os.environ["DADOS_DIR"] = tempfile.mkdtemp(prefix="escala-teste-")
for k in ("SMTP_HOST", "PRODUCAO", "ADMIN_EMAIL"):
    os.environ.pop(k, None)
import http_ece
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

import server

b64 = lambda x: base64.urlsafe_b64encode(x).decode().rstrip("=")
_n = [0]


def cpf():
    _n[0] += 1
    n = f"{123456000 + _n[0]}"
    for k in (9, 10):
        n += str(sum(int(n[i]) * (k + 1 - i) for i in range(k)) * 10 % 11 % 10)
    return n


class Pessoa:
    def __init__(self, nome, empresa=False, cidade="Mogi Guaçu", habs=("Limpeza",)):
        _n[0] += 1
        self.c, self.nome = server.app.test_client(), nome
        self.id = self.ok("/api/criar", email=f"p{_n[0]}@exemplo.com", senha="senha-teste", aceite=True)["eu"]
        p = {"emp": {"nome": nome, "ramo": "", "cidade": cidade, "end": "", "tel": "", "sobre": "", "cnpj": "11222333000181", "resp": "Resp"}} if empresa else \
            {"nome": nome, "cidade": cidade, "tel": "", "bio": "", "habs": list(habs), "cpf": cpf(), "nasc": "1990-01-01"}
        self.ok("/api/salvar", col="perfis", p=p)

    def post(self, u, **d):
        return self.c.post(u, json=d, environ_base={"REMOTE_ADDR": f"10.0.{_n[0] // 250}.{_n[0] % 250}"})

    def ok(self, u, **d):
        r = self.post(u, **d)
        assert r.status_code == 200, r.get_data(as_text=True)
        return r.get_json()

    def salva(self, col, j, d):
        return self.ok("/api/salvar", col=col, p={"itens": {j: d}})

    def liga(self, host="fcm.googleapis.com", **d):
        self.k, self.a = ec.generate_private_key(ec.SECP256R1()), os.urandom(16)
        pub = self.k.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
        self.sub = {"endpoint": f"https://{host}/x/{self.id}", "keys": {"p256dh": b64(pub), "auth": b64(self.a)}}
        return self.post("/api/push", sub=self.sub, **d)

    def conv(self):
        return self.c.get("/api/estado").get_json()["conv"]


class Base(unittest.TestCase):
    def setUp(self):
        server._tent.clear(), server._vendo.clear()
        self.saiu = []
        for alvo, novo in (("receita", lambda c: (True, "RAZAO")), ("envia_push", lambda x, d: self.saiu.append((x["uid"], d)) or 201)):
            p = mock.patch.object(server, alvo, novo)
            p.start(), self.addCleanup(p.stop)
        self.emp, self.ana, self.bia = Pessoa("Mercado", True), Pessoa("Ana"), Pessoa("Bia")
        self.j = self.publica()

    def publica(self, **m):
        _n[0] += 1
        j = f"vaga{_n[0]:04d}"
        self.emp.salva("vagas", j, {"titulo": "Caixa", "desc": "x", "valor": 100, "horas": 5, "data": server.hoje(), "inicio": "14:00", "cidade": "mogi guacu - SP", "end": "", "area": "Loja",
                                    "vagas": 1, "habs": ["limpeza"], "tipo": "autonomo"} | m)
        return j

    def avisos(self, p):
        server.POOL.shutdown(wait=True)
        server.POOL = server.ThreadPoolExecutor(max_workers=4)
        l = [d for u, d in self.saiu if u == p.id]
        self.saiu = [x for x in self.saiu if x[0] != p.id]
        return l

    def cand(self, p):
        p.salva("candidaturas", self.j, {"dono": self.emp.id, "msg": ""})

    def ch(self, p, w=None, **d):
        return p.post("/api/mensagem" if d else "/api/conversa", d=self.emp.id, j=self.j, w=(w or self.ana).id, **d)


class Conversa(Base):
    def test_ida_volta_e_nao_lidas(self):
        self.cand(self.ana)
        self.assertEqual(self.ch(self.ana, texto="Oi <b>").status_code, 200)
        self.assertEqual(self.emp.conv()[0]["n"], 1)
        self.assertEqual(self.ana.conv()[0]["n"], 0)
        r = self.ch(self.emp).get_json()
        self.assertEqual((r["msgs"][0]["texto"], r["msgs"][0]["eu"], r["novas"]), ("Oi <b>", False, True))
        self.assertEqual(self.emp.conv()[0]["n"], 0)
        self.ch(self.emp, texto="Olá")
        self.assertEqual(self.ana.conv()[0]["n"], 1)

    def test_terceiros_nao_leem_nem_escrevem(self):
        self.cand(self.ana), self.cand(self.bia)
        self.ch(self.ana, texto="segredo")
        outra = Pessoa("Outra", True)
        for p in (self.bia, outra):
            self.assertEqual(self.ch(p).status_code, 404)
            self.assertEqual(self.ch(p, texto="x").status_code, 404)
            self.assertNotIn("segredo", p.c.get("/api/estado").get_data(as_text=True))
            self.assertEqual(p.conv(), [])
        self.assertEqual(server.app.test_client().post("/api/conversa", json={"d": self.emp.id, "j": self.j, "w": self.ana.id}).status_code, 401)

    def test_sem_candidatura_nao_ha_conversa(self):
        self.assertEqual(self.ch(self.ana, texto="x").status_code, 404)
        self.assertEqual(self.ch(self.emp, texto="x").status_code, 404)

    def test_fecha_ao_recusar_bloquear_desistir_e_cancelar(self):
        self.cand(self.ana)
        self.ch(self.ana, texto="oi")
        fechada = lambda: self.assertEqual((self.ch(self.ana, texto="x").status_code, self.ch(self.emp, texto="x").status_code, self.ch(self.ana).get_json()["pode"]), (400, 400, False))
        self.emp.ok("/api/bloquear", id=self.ana.id)
        fechada()
        self.assertEqual(self.emp.conv()[0]["n"], 0)
        self.emp.ok("/api/bloquear", id=self.ana.id, desfazer=True)
        self.assertTrue(self.ch(self.ana).get_json()["pode"])
        self.emp.salva("vagas", self.j, {"trab": {self.ana.id: {"st": "recusado"}}})
        fechada()
        self.emp.salva("vagas", self.j, {"trab": {self.ana.id: {"st": "aprovado"}}})
        self.assertTrue(self.ch(self.ana).get_json()["pode"])
        self.ana.salva("candidaturas", self.j, {"st": "desistiu"})
        fechada()
        self.cand(self.ana)
        self.emp.salva("vagas", self.j, {"st": "cancelada"})
        fechada()

    def test_mensagem_invalida_e_limite(self):
        self.cand(self.ana)
        for t in ("  ", 5, None):
            self.assertEqual(self.ch(self.ana, texto=t).status_code, 400)
        self.assertEqual([self.ch(self.ana, texto="a").status_code for _ in range(31)][-1], 429)

    def test_admin_so_ve_conversa_denunciada(self):
        self.cand(self.ana), self.cand(self.bia)
        self.ch(self.ana, texto="ofensa"), self.ch(self.bia, w=self.bia, texto="particular")
        adm = Pessoa("Adm")
        with server.banco(True) as b:
            b.execute("UPDATE usuarios SET admin=1 WHERE id=?", (adm.id,))
        self.assertEqual(self.ch(adm).status_code, 404)
        self.assertNotIn("ofensa", adm.c.get("/api/admin").get_data(as_text=True))
        self.emp.ok("/api/denunciar", alvo=self.ana.id, vaga=self.j, motivo="m")
        t = adm.c.get("/api/admin").get_data(as_text=True)
        self.assertIn("ofensa", t)
        self.assertNotIn("particular", t)
        self.assertEqual(self.emp.c.get("/api/admin").status_code, 403)

    def test_administracao_conversa_com_os_dois_lados(self):
        self.cand(self.ana)
        adm = Pessoa("Adm")
        with server.banco(True) as b:
            b.execute("UPDATE usuarios SET admin=1 WHERE id=?", (adm.id,))
        sup = lambda p, **d: p.post("/api/suporte", **d)
        cod = lambda p, **d: sup(p, **d).status_code
        st = lambda p: p.c.get("/api/estado").get_json()
        self.assertEqual([cod(adm, uid=self.ana.id, texto="oi"), cod(self.ana, texto="oi"), cod(self.ana)], [404] * 3)  # sem denúncia não há conversa
        self.emp.ok("/api/denunciar", alvo=self.ana.id, vaga=self.j, motivo="m")
        self.ana.liga(), adm.liga()
        self.assertEqual(cod(self.ana, texto="oi"), 404)  # só a administração começa
        self.assertEqual(cod(adm, uid=self.bia.id, texto="oi"), 404)
        self.assertEqual(cod(adm, uid=self.ana.id, texto="segredo da ana"), 200)
        self.assertEqual(cod(adm, uid=self.emp.id, texto="segredo da empresa"), 200)
        a = self.avisos(self.ana)[0]
        self.assertEqual((a["titulo"], a["url"]), ("Mensagem da administração", "/#s"))
        self.assertNotIn("segredo", str(a))
        self.assertEqual([st(self.ana)["sup"], st(self.bia)["sup"]], [{"tem": True, "n": 1}, {"tem": False, "n": 0}])
        self.assertEqual([cod(self.emp, uid=self.ana.id), cod(self.ana, uid=self.emp.id, texto="x"), cod(self.bia, uid=self.ana.id)], [403] * 3)
        server._vendo.clear()  # quem está com a conversa aberta não recebe aviso
        r = sup(self.ana, texto="minha versão").get_json()
        self.assertEqual([(m["eu"], m["texto"]) for m in r["msgs"]], [(False, "segredo da ana"), (True, "minha versão")])
        self.assertEqual((st(self.ana)["sup"]["n"], st(adm)["admN"], st(self.emp)["admN"]), (0, 1, 0))
        self.assertEqual(self.avisos(adm)[0]["url"], "/#a")
        self.assertNotIn("ana", sup(self.emp).get_data(as_text=True))
        self.assertEqual([(x["nome"], x["n"]) for x in adm.c.get("/api/admin").get_json()["sup"]], [("Ana", 1), ("Mercado", 0)])
        sup(adm, uid=self.ana.id)
        self.assertEqual(st(adm)["admN"], 0)
        with server.banco() as b:
            n = b.execute("SELECT id FROM denuncias WHERE resolvida=0 AND alvo=?", (self.ana.id,)).fetchone()[0]
        adm.ok("/api/admin", acao="resolver", id=n)
        self.assertEqual(cod(self.ana, texto="obrigada"), 200)
        adm.ok("/api/admin", acao="suspender", alvo=self.ana.id)
        self.assertEqual((cod(adm, uid=self.ana.id, texto="x"), sup(adm, uid=self.ana.id).get_json()["pode"]), (400, False))
        self.emp.ok("/api/excluir", senha="senha-teste")
        self.assertEqual(cod(adm, uid=self.emp.id), 404)
        with server.banco() as b:
            self.assertEqual(b.execute("SELECT count(*) FROM suporte WHERE uid=?", (self.emp.id,)).fetchone()[0], 0)

    def test_corrige_nascimento(self):
        nasc = lambda v: self.ana.post("/api/salvar", col="perfis", p={"nome": "Ana", "nasc": v}).status_code
        eu = lambda: self.ana.c.get("/api/estado").get_json()["id"]
        with server.banco(True) as b:
            server.grava_ident(b, self.ana.id, verif="ok")
        self.assertEqual([nasc("2015-01-01"), nasc("x"), nasc("1990-01-01")], [400, 400, 200])
        self.assertEqual((eu()["nasc"], eu()["verif"]), ("1990-01-01", "ok"))
        self.assertEqual(nasc("1991-02-03"), 200)
        self.assertEqual((eu()["nasc"], eu()["verif"]), ("1991-02-03", "nao"))
        self.cand(self.ana)
        self.assertNotIn("1991-02-03", self.emp.c.get("/api/estado").get_data(as_text=True))

    def test_excluir_conta_apaga_tudo(self):
        self.cand(self.ana)
        self.ch(self.ana, texto="oi"), self.ch(self.emp)
        self.assertEqual(self.ana.liga().status_code, 200)
        self.ana.ok("/api/excluir", senha="senha-teste")
        with server.banco() as b:
            for q in ("SELECT count(*) FROM mensagens WHERE trab=?", "SELECT count(*) FROM lidas WHERE trab=?", "SELECT count(*) FROM push WHERE uid=?"):
                self.assertEqual(b.execute(q, (self.ana.id,)).fetchone()[0], 0)


class Horario(Base):
    def aprova(self, j, p):
        return self.emp.post("/api/salvar", col="vagas", p={"itens": {j: {"trab": {p.id: {"st": "aprovado"}}}}})

    def pede(self, j, p):
        return p.post("/api/salvar", col="candidaturas", p={"itens": {j: {"dono": self.emp.id, "msg": ""}}}).status_code

    def test_dois_turnos_no_mesmo_horario(self):
        # o turno base é hoje, das 14h às 19h
        cruza, antes, depois = self.publica(inicio="18:59"), self.publica(inicio="09:00"), self.publica(inicio="19:00")
        for j in (self.j, cruza, antes, depois):
            self.assertEqual(self.pede(j, self.ana), 200)  # pode disputar várias vagas
        self.assertEqual(self.aprova(self.j, self.ana).status_code, 200)
        r = self.aprova(cruza, self.ana)
        self.assertEqual((r.status_code, r.get_json()["erro"]), (400, "Esta pessoa já tem outro turno confirmado nesse horário."))
        self.assertEqual([self.aprova(j, self.ana).status_code for j in (antes, depois)], [200, 200])
        outro = self.publica(inicio="15:00", horas=2)
        self.assertEqual(self.pede(outro, self.ana), 400)
        self.assertEqual(self.pede(outro, self.bia), 200)
        self.ana.salva("candidaturas", self.j, {"st": "desistiu"})
        self.assertEqual(self.pede(outro, self.ana), 200)

    def test_cancelada_libera_e_madrugada_conta(self):
        from datetime import timedelta
        amanha = (server.agora() + timedelta(days=1)).date().isoformat()
        noite, cedo = self.publica(inicio="22:00", horas=8), self.publica(inicio="05:00", data=amanha)
        self.pede(noite, self.ana), self.pede(cedo, self.ana)
        self.assertEqual(self.aprova(noite, self.ana).status_code, 200)
        self.assertEqual(self.aprova(cedo, self.ana).status_code, 400)
        self.emp.salva("vagas", noite, {"st": "cancelada"})
        self.assertEqual(self.aprova(cedo, self.ana).status_code, 200)


class Horas(Base):
    def conclui(self, j, p, **m):
        self.emp.salva("vagas", j, {"trab": {p.id: {"st": "aprovado"}}})
        p.salva("candidaturas", j, {"aceite": 1})
        for k in ("entrada", "saida"):
            p.salva("candidaturas", j, {k: 1})
        self.emp.salva("vagas", j, {"trab": {p.id: {"st": "concluido", "horas": 5.5, "valor": 110, "nota": 5, "habs": []} | m}})

    def baixa(self, p, mes=None):
        return p.c.get("/api/horas?mes=" + (mes or server.hoje()[:7]))

    def test_planilha_da_empresa(self):
        import csv, io
        self.cand(self.ana)
        self.conclui(self.j, self.ana)
        r = self.baixa(self.emp)
        self.assertEqual((r.status_code, r.mimetype), (200, "text/csv"))
        self.assertIn("attachment", r.headers["Content-Disposition"])
        self.assertTrue(r.data.startswith(b"\xef\xbb\xbf"))
        l = list(csv.DictReader(io.StringIO(r.data.decode("utf-8-sig")), delimiter=";"))
        self.assertEqual(len(l), 1)
        x = l[0]
        self.assertEqual((x["Nome"], x["Horas previstas"], x["Horas informadas pela empresa"], x["Valor combinado (R$)"], x["Valor registrado (R$)"], x["Pago em"]), ("Ana", "5,00", "5,50", "100,00", "110,00", ""))
        self.assertRegex(x["CPF"], r"^\d{3}\.\d{3}\.\d{3}-\d\d$")
        self.assertTrue(x["Chegada"] and x["Saída"])

    def test_so_a_propria_empresa_e_so_concluidos(self):
        self.cand(self.ana)
        self.assertEqual(self.baixa(self.emp).status_code, 404)  # nada concluído
        self.conclui(self.j, self.ana)
        for p in (self.ana, self.bia, Pessoa("Outra", True)):
            self.assertEqual(self.baixa(p).status_code, 404)
        self.assertEqual(server.app.test_client().get("/api/horas?mes=2026-12").status_code, 401)
        self.assertEqual(self.baixa(self.emp, "2020-01").status_code, 404)
        for m in ("x", "2026-13", "2026-1", "2026-12%0A"):
            self.assertEqual(self.baixa(self.emp, m).status_code, 400, m)

    def contesta(self, p, h=6, v=120, m="fiquei até mais tarde"):
        return p.post("/api/salvar", col="candidaturas", p={"itens": {self.j: {"contesta": {"horas": h, "valor": v, "motivo": m}}}}).status_code

    def responde(self, p, **r):
        return p.post("/api/salvar", col="vagas", p={"itens": {self.j: {"trab": {self.ana.id: {"contR": r}}}}}).status_code

    def turno(self):
        S = self.emp.c.get("/api/estado").get_json()["S"]
        return S["vagas"][self.emp.id]["itens"][self.j]["trab"][self.ana.id], S["candidaturas"][self.ana.id]["itens"][self.j]

    def test_contestacao_aceita_corrige_e_reabre_pagamento(self):
        self.cand(self.ana)
        self.assertEqual(self.contesta(self.ana), 400)  # turno ainda não concluído
        self.conclui(self.j, self.ana, pagoEm="x")
        self.ana.salva("candidaturas", self.j, {"recebido": 1})
        self.assertEqual(self.responde(self.emp, aceita=True), 400)  # não há contestação
        self.assertEqual(self.contesta(self.bia), 400)
        self.assertEqual(self.contesta(self.ana, 5.5, 110), 400)  # números iguais
        self.assertEqual(self.contesta(self.ana, m=" "), 400)
        self.emp.liga(), self.ana.liga()
        self.assertEqual(self.contesta(self.ana), 200)
        self.assertEqual(self.contesta(self.ana, 7), 400)  # uma vez por turno
        self.assertEqual([x["titulo"] for x in self.avisos(self.emp)][-1], "Turno contestado")
        self.assertIn("em aberto;6,00;120,00", self.baixa(self.emp).data.decode())
        self.assertNotEqual(self.responde(self.ana, aceita=True), 200)
        self.assertEqual(self.responde(self.emp, aceita=True), 200)
        self.assertEqual([x["titulo"] for x in self.avisos(self.ana)][-1], "Contestação aceita")
        t, c = self.turno()
        self.assertEqual((t["horas"], t["valor"], t["pagoEm"], t["contR"]["antes"]["valor"], "recebido" in c), (6, 120, "", 110, False))
        self.assertEqual(self.responde(self.emp, aceita=False, resp="x"), 400)  # resposta é definitiva

    def test_contestacao_mantida_guarda_os_dois_lados(self):
        self.cand(self.ana)
        self.conclui(self.j, self.ana, pagoEm="x")
        self.contesta(self.ana)
        for r in ({"aceita": False, "resp": ""}, {"aceita": "sim"}, {}):
            self.assertEqual(self.responde(self.emp, **r), 400)
        self.assertEqual(self.responde(self.emp, aceita=False, resp="saiu às 19h30"), 200)
        t, c = self.turno()
        self.assertEqual((t["horas"], t["valor"], bool(t["pagoEm"]), c["contesta"]["horas"]), (5.5, 110, True, 6))
        self.assertIn("sem acordo;6,00;120,00", self.baixa(self.emp).data.decode())
        # outra empresa vê o histórico, mas não a contestação nem os valores
        outra = Pessoa("Outra", True)
        outra.salva("vagas", "vagaoutra1", {"titulo": "B", "desc": "x", "valor": 1, "horas": 1, "data": server.hoje(), "inicio": "23:00", "cidade": "c", "end": "", "area": "", "vagas": 1, "habs": [], "tipo": "autonomo"})
        self.ana.salva("candidaturas", "vagaoutra1", {"dono": outra.id, "msg": ""})
        txt = outra.c.get("/api/estado").get_data(as_text=True)
        self.assertIn(self.j, txt)
        for x in ("contesta", "contR", "mais tarde", "19h30"):
            self.assertNotIn(x, txt)

    def test_nome_nao_vira_formula(self):
        for v, r in (("=1+1", "'=1+1"), ("@x", "'@x"), (" -2", "'-2"), ("a\nb", "a b"), (None, "")):
            self.assertEqual(server.celula(v), r)


class Avisos(Base):
    def test_ciclo_do_turno(self):
        self.ana.liga(), self.emp.liga()
        self.cand(self.ana)
        self.assertEqual([x["titulo"] for x in self.avisos(self.emp)], ["Novo candidato"])
        self.emp.salva("vagas", self.j, {"trab": {self.ana.id: {"st": "aprovado"}}})
        self.assertEqual([x["titulo"] for x in self.avisos(self.ana)], ["Você foi aprovado"])
        self.ana.salva("candidaturas", self.j, {"aceite": 1})
        self.ana.salva("candidaturas", self.j, {"st": "desistiu"})
        self.assertEqual({x["titulo"] for x in self.avisos(self.emp)}, {"Combinado aceito", "Desistência no turno"})
        self.cand(self.ana)
        self.emp.salva("vagas", self.j, {"st": "cancelada"})
        self.assertEqual([x["titulo"] for x in self.avisos(self.ana)], ["Turno cancelado"])

    def test_acao_recusada_nao_avisa(self):
        self.emp.liga()
        self.cand(self.ana)
        self.avisos(self.emp)
        self.assertEqual(self.ana.post("/api/salvar", col="candidaturas", p={"itens": {self.j: {"dono": self.emp.id}}}).status_code, 400)
        self.assertEqual(self.avisos(self.emp), [])

    def test_mensagem_sem_texto_no_aviso(self):
        self.emp.liga()
        self.cand(self.ana)
        self.avisos(self.emp)
        self.ch(self.ana, texto="meu segredo")
        a = self.avisos(self.emp)
        self.assertEqual(a[0]["titulo"], "Mensagem de Ana")
        self.assertNotIn("segredo", json.dumps(a))
        self.ch(self.emp)  # com a conversa aberta não avisa
        self.ch(self.ana, texto="outra")
        self.assertEqual(self.avisos(self.emp), [])

    def test_turno_novo_so_para_quem_combina(self):
        longe, cozinha, sem = Pessoa("Longe", cidade="Campinas"), Pessoa("Coz", habs=["Cozinha"]), Pessoa("Sem")
        for p in (self.ana, self.bia, longe, cozinha):
            p.liga()
        sem.liga(vagas=False)
        self.bia.ok("/api/bloquear", id=self.emp.id)
        j = self.publica()
        self.assertEqual([x["url"] for x in self.avisos(self.ana)], [f"/#v-{self.emp.id}-{j}"])
        for p in (self.bia, longe, cozinha, sem):
            self.assertEqual(self.avisos(p), [], p.nome)
        for _ in range(12):
            self.publica()
        self.assertLessEqual(len(self.avisos(self.ana)), 9)

    def test_endereco_so_de_servico_oficial(self):
        for h in ("localhost", "169.254.169.254", "fcm.googleapis.com.mau.com", "fcm.googleapis.com@mau.com", "mau.com/fcm.googleapis.com", "fcm.googleapis.com:8000", "notify.windows.com.mau.com"):
            self.assertEqual(self.ana.liga(h).status_code, 400, h)
        for h in ("web.push.apple.com", "updates.push.services.mozilla.com", "wns2-bn3p.notify.windows.com"):
            self.assertEqual(self.ana.liga(h).status_code, 200, h)

    def test_sair_suspender_e_trocar_senha_desligam(self):
        def chega():
            server.entrega(self.ana.id, {"titulo": "t"}, False)
            return len(self.avisos(self.ana))
        self.ana.liga()
        self.assertEqual(chega(), 1)
        with server.banco(True) as b:
            b.execute("UPDATE usuarios SET versao=versao+1 WHERE id=?", (self.ana.id,))
        self.assertEqual(chega(), 0)
        self.bia.liga()
        self.emp.ok("/api/sair", endpoint=self.bia.sub["endpoint"])  # ninguém desliga o aparelho dos outros
        server.entrega(self.bia.id, {"titulo": "t"}, False)
        self.assertEqual(len(self.avisos(self.bia)), 1)
        self.bia.ok("/api/sair", endpoint=self.bia.sub["endpoint"])
        server.entrega(self.bia.id, {"titulo": "t"}, False)
        self.assertEqual(self.avisos(self.bia), [])


class Equipe(Base):
    def setUp(self):
        super().setUp()
        self.cand(self.ana)
        self.emp.salva("vagas", self.j, {"trab": {self.ana.id: {"st": "aprovado"}}})
        self.t = self.inter()

    def inter(self, dias=5, **m):
        from datetime import timedelta
        return self.publica(tipo="intermitente", data=(server.agora() + timedelta(days=dias)).date().isoformat(), **m)

    def eq(self, p, acao, **d):
        return p.post("/api/equipe", acao=acao, **d).status_code

    def monta(self, valor=15):
        self.assertEqual(self.eq(self.emp, "convidar", w=self.ana.id, funcao="Caixa", valor=valor), 200)
        self.assertEqual(self.eq(self.ana, "responder", d=self.emp.id, sim=True), 200)
        for p in (self.emp, self.ana):
            self.assertEqual(self.eq(p, "registro", d=self.emp.id, w=self.ana.id), 200)

    def chamar(self, j=None, p=None):
        return self.eq(self.emp, "chamar", j=j or self.t, w=(p or self.ana).id)

    def test_so_convida_quem_foi_aprovado(self):
        self.assertEqual(self.eq(self.emp, "convidar", w=self.bia.id, funcao="x", valor=10), 400)
        self.assertEqual(self.eq(self.ana, "convidar", w=self.bia.id, funcao="x", valor=10), 400)

    def test_chamada_exige_as_duas_confirmacoes(self):
        self.assertEqual(self.chamar(), 400)
        self.eq(self.emp, "convidar", w=self.ana.id, funcao="Caixa", valor=15)
        self.assertEqual(self.eq(self.emp, "registro", d=self.emp.id, w=self.ana.id), 400)
        self.assertEqual(self.eq(self.bia, "responder", d=self.emp.id, sim=True), 400)
        self.eq(self.ana, "responder", d=self.emp.id, sim=True)
        self.eq(self.emp, "registro", d=self.emp.id, w=self.ana.id)
        self.eq(self.emp, "registro", d=self.emp.id, w=self.ana.id)  # a empresa não confirma pela pessoa
        self.assertEqual(self.eq(self.bia, "registro", d=self.emp.id, w=self.ana.id), 400)
        self.assertEqual(self.chamar(), 400)
        self.eq(self.ana, "registro", d=self.emp.id, w=self.ana.id)
        self.assertEqual(self.chamar(), 200)

    def test_aceitar_gera_combinado(self):
        self.monta()
        self.avisos(self.ana)  # esvazia a fila antes de ligar os aparelhos
        self.ana.liga(), self.emp.liga()
        self.assertEqual(self.chamar(), 200)
        self.assertEqual(self.avisos(self.ana)[0]["titulo"], "Chamada de Mercado")
        self.assertEqual(self.eq(self.bia, "atender", d=self.emp.id, j=self.t, sim=True), 400)
        self.assertEqual(self.eq(self.ana, "atender", d=self.emp.id, j=self.t, sim=True), 200)
        self.assertEqual(self.avisos(self.emp)[0]["titulo"], "Chamada aceita")
        S = self.emp.c.get("/api/estado").get_json()["S"]
        x = S["vagas"][self.emp.id]["itens"][self.t]["trab"][self.ana.id]
        self.assertEqual((x["st"], x["comb"]["tipo"], len(x["acW"]["cpf"])), ("aprovado", "intermitente", 11))
        self.assertTrue(S["candidaturas"][self.ana.id]["itens"][self.t]["aceite"])
        self.assertEqual(self.eq(self.ana, "atender", d=self.emp.id, j=self.t, sim=True), 400)

    def test_recusar_libera_a_posicao(self):
        self.monta()
        self.cand2 = self.bia.salva("candidaturas", self.t, {"dono": self.emp.id, "msg": ""})
        self.chamar()
        aprova = lambda: self.emp.post("/api/salvar", col="vagas", p={"itens": {self.t: {"trab": {self.bia.id: {"st": "aprovado"}}}}}).status_code
        self.assertEqual(aprova(), 400)  # posição reservada para quem foi chamado
        self.assertEqual(self.eq(self.ana, "atender", d=self.emp.id, j=self.t, sim=False), 200)
        self.assertEqual(aprova(), 200)

    def test_travas_da_chamada(self):
        self.monta(valor=21)
        self.assertEqual(self.chamar(), 400)  # turno paga 20 por hora
        self.assertEqual(self.chamar(self.inter(valor=105)), 200)
        self.assertEqual(self.chamar(self.publica(valor=200)), 400)  # não é intermitente
        t = self.inter(valor=200)
        with mock.patch.object(server, "dias_ate", lambda d: 2):
            self.assertEqual(self.chamar(t), 400)

    def test_corrigir_valor_recomeca_o_aceite(self):
        self.assertEqual(self.eq(self.emp, "convidar", w=self.ana.id, funcao="Caixa", valor=120, corrigir=True), 400)  # ainda não convidada
        self.monta(valor=120)
        r = self.emp.post("/api/equipe", acao="chamar", j=self.t, w=self.ana.id)
        self.assertIn("paga R$ 20,00 por hora", r.get_json()["erro"])
        self.assertIn("R$ 600,00 ou mais", r.get_json()["erro"])
        corrige = lambda v, p=self.emp: self.eq(p, "convidar", w=self.ana.id, funcao="Caixa", valor=v, corrigir=True)
        self.assertEqual([corrige(120), corrige(15, self.bia), corrige(15)], [400, 400, 200])
        m = self.ana.c.get("/api/estado").get_json()["equipe"]["gente"][0]
        self.assertEqual((m["st"], m["valor"], m["regE"], m["regT"]), ("convidado", 15, "", ""))
        self.assertEqual(self.chamar(), 400)
        self.eq(self.ana, "responder", d=self.emp.id, sim=True)
        self.assertEqual(self.chamar(), 400)
        for p in (self.emp, self.ana):
            self.eq(p, "registro", d=self.emp.id, w=self.ana.id)
        self.assertEqual(self.chamar(), 200)
        self.assertEqual(corrige(16), 200)  # cancela a chamada sem resposta
        self.assertEqual(self.eq(self.ana, "atender", d=self.emp.id, j=self.t, sim=True), 400)

    def test_convida_por_vaga_cancelada(self):
        j = self.publica()
        self.bia.salva("candidaturas", j, {"dono": self.emp.id, "msg": ""})
        self.emp.salva("vagas", j, {"trab": {self.bia.id: {"st": "aprovado"}}})
        self.emp.salva("vagas", j, {"st": "cancelada"})
        self.assertEqual(self.eq(self.emp, "convidar", w=self.bia.id, funcao="Caixa", valor=15), 200)

    def test_vencida_cancelada_bloqueada_e_saida(self):
        self.monta()
        self.chamar()
        with server.banco(True) as b:
            b.execute("UPDATE chamadas SET ate=1")
        self.assertEqual(self.eq(self.ana, "atender", d=self.emp.id, j=self.t, sim=True), 400)
        t = self.inter()
        self.chamar(t)
        self.emp.salva("vagas", t, {"st": "cancelada"})
        self.assertEqual(self.eq(self.ana, "atender", d=self.emp.id, j=t, sim=True), 400)
        t = self.inter()
        self.chamar(t)
        self.ana.ok("/api/bloquear", id=self.emp.id)
        self.assertEqual(self.eq(self.ana, "atender", d=self.emp.id, j=t, sim=True), 400)
        self.assertEqual(self.eq(self.ana, "sair", d=self.emp.id, w=self.ana.id), 200)
        self.ana.ok("/api/bloquear", id=self.emp.id, desfazer=True)
        self.assertEqual(self.chamar(self.inter()), 400)

    def test_terceiro_nao_ve_e_desligada_nao_funciona(self):
        self.monta()
        self.assertEqual(self.bia.c.get("/api/estado").get_json()["equipe"]["gente"], [])
        with mock.patch.object(server, "EQUIPE", False):
            self.assertEqual(self.chamar(), 404)
            self.assertEqual(self.emp.c.get("/api/estado").get_json()["equipe"], {"on": False, "gente": [], "chamadas": []})

    def test_chamada_respeita_horario_ocupado(self):
        self.monta()
        a, c = self.inter(), self.inter(inicio="15:00")
        self.assertEqual([self.chamar(a), self.chamar(c)], [200, 200])
        self.assertEqual(self.eq(self.ana, "atender", d=self.emp.id, j=a, sim=True), 200)
        self.assertEqual(self.eq(self.ana, "atender", d=self.emp.id, j=c, sim=True), 400)
        self.assertEqual(self.eq(self.ana, "atender", d=self.emp.id, j=c, sim=False), 200)
        self.assertEqual(self.chamar(self.inter(inicio="16:00")), 400)

    def test_prazo_e_o_proximo_dia_util(self):
        from datetime import datetime
        for hoje, fim in (("2026-12-28", "2026-12-29"), ("2027-01-01", "2027-01-04"), ("2027-01-02", "2027-01-04")):
            with mock.patch.object(server, "agora", lambda h=hoje: datetime.fromisoformat(h + "T10:00").replace(tzinfo=server.TZ)):
                p = server.prazo_resposta({"data": "2027-02-01", "inicio": "08:00"})
            self.assertEqual(datetime.fromtimestamp(p / 1000, server.TZ).isoformat()[:16], fim + "T23:59")


class Cifra(unittest.TestCase):
    def test_aparelho_decifra_e_410_remove(self):
        server._tent.clear()
        p = Pessoa("Ana")
        p.liga()
        with mock.patch("requests.post") as post:
            post.return_value = mock.Mock(status_code=201)
            server.entrega(p.id, {"titulo": "Olá, ção"}, False)
            corpo, cab = post.call_args.kwargs["data"], post.call_args.kwargs["headers"]
            self.assertEqual(json.loads(http_ece.decrypt(corpo, private_key=p.k, auth_secret=p.a, version="aes128gcm")), {"titulo": "Olá, ção"})
            self.assertIn(server.VAPID_PUB, str(cab))
            post.return_value = mock.Mock(status_code=410, reason="Gone", text="")
            server.entrega(p.id, {"titulo": "x"}, False)
        with server.banco() as b:
            self.assertEqual(b.execute("SELECT count(*) FROM push WHERE uid=?", (p.id,)).fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()

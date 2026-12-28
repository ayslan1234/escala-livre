"""Testes de conversa e avisos, com empresa e trabalhador. Rodam num banco temporário: python testes.py"""
import base64, json, os, tempfile, unittest

from unittest import mock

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

    def test_excluir_conta_apaga_tudo(self):
        self.cand(self.ana)
        self.ch(self.ana, texto="oi"), self.ch(self.emp)
        self.assertEqual(self.ana.liga().status_code, 200)
        self.ana.ok("/api/excluir", senha="senha-teste")
        with server.banco() as b:
            for q in ("SELECT count(*) FROM mensagens WHERE trab=?", "SELECT count(*) FROM lidas WHERE trab=?", "SELECT count(*) FROM push WHERE uid=?"):
                self.assertEqual(b.execute(q, (self.ana.id,)).fetchone()[0], 0)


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

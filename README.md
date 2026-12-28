# Escala Livre

App completo: site, servidor, contas, banco de dados e base para a Play Store.

## 1. Testar no seu computador

Precisa de Python 3.10 ou mais novo.

```
pip install -r requirements.txt
python server.py
```

Abra http://localhost:8000. Para simular os dois lados, crie a empresa em uma janela normal e o trabalhador em uma janela anônima.

## 2. Colocar no ar

Você precisa de uma hospedagem que rode Python (ou Docker), tenha **disco que não se apaga** e HTTPS.
O banco é um arquivo (`turno.db`). Em hospedagem sem disco permanente, os dados somem a cada reinício.

**Com Docker** (VPS, Railway, Render, Fly.io): use o `Dockerfile` e monte um disco em `/dados`. Rode **uma** instância só.

**PythonAnywhere:** envie a pasta, instale o `requirements.txt` e, no arquivo WSGI da conta, coloque:

```python
import os, sys
os.environ["PRODUCAO"] = "1"
os.environ["DADOS_DIR"] = "/home/SEU_USUARIO/dados-turno"
# ... as outras variáveis da tabela
sys.path.insert(0, "/home/SEU_USUARIO/app")
from wsgi import application
```

### Variáveis

| Nome | Para quê |
|---|---|
| `PRODUCAO=1` | Exige HTTPS no cookie de login. Obrigatória no ar |
| `ATRAS_DE_PROXY=1` | Use quando a hospedagem põe um proxy na frente (o Dockerfile já liga) |
| `DADOS_DIR` | Pasta do banco, no disco permanente |
| `RESPONSAVEL`, `CONTATO_EMAIL` | Aparecem na política de privacidade e nos termos. Preencha antes de abrir |
| `ADMIN_EMAIL`, `ADMIN_SENHA` | Cria a conta que analisa denúncias (senha de 8 letras ou mais) |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_SENHA`, `SMTP_DE` | Liga a confirmação de e-mail e o "Esqueci a senha". Sem isso, qualquer e-mail é aceito |
| `EQUIPE=1` | Liga a equipe registrada (passo 8). Deixe desligada no ar até a revisão jurídica |
| `ANDROID_PACOTE`, `ANDROID_SHA256` | Ligam o site ao app Android (passo 3) |

Nunca coloque senhas dentro do código. Faça cópia de segurança todo dia:
`python -c "import sqlite3;sqlite3.connect('dados/turno.db').backup(sqlite3.connect('copia.db'))"`

## 3. Gerar o app Android

O app Android abre o seu site em tela cheia (Trusted Web Activity). Só funciona depois que o site estiver no ar com HTTPS.

1. No computador, com Node instalado:
   ```
   npm install -g @bubblewrap/cli
   bubblewrap init --manifest=https://SEU-DOMINIO/manifest.json
   bubblewrap build
   ```
   Escolha um nome de pacote definitivo, como `br.com.seudominio.escalalivre`. Ele não muda depois.
2. Confira que o projeto usa `targetSdkVersion` 36 ou maior, exigência atual do Google.
3. Guarde o arquivo da chave e as senhas em lugar seguro.
4. Envie o `app-release-bundle.aab` ao Play Console.
5. No Play Console, abra a seção de assinatura do app e copie a impressão SHA-256 da **chave de assinatura do app**. Coloque-a em `ANDROID_SHA256` junto com a da sua chave de envio, separadas por vírgula, e o pacote em `ANDROID_PACOTE`. Reinicie o servidor.
6. Abra `https://SEU-DOMINIO/.well-known/assetlinks.json` e confira. Sem isso, o app mostra a barra do navegador.

## 4. Publicar na Play Store

1. Crie a conta em play.google.com/console, pague a taxa única e verifique a identidade.
2. Crie o app e preencha a ficha com `loja/textos.md`, o ícone, a imagem de destaque e as telas da pasta `loja`.
3. Preencha Segurança dos dados, classificação de conteúdo, público-alvo, política de privacidade e acesso ao app.
4. Conta pessoal nova: faça um **teste fechado com pelo menos 12 pessoas por 14 dias seguidos** e depois peça acesso à produção.
5. Envie para análise.

## 5. Rotina do administrador

Entre com a conta do `ADMIN_EMAIL` e abra **Admin**.

- **Documentos:** compare a foto com o nome e o CPF mostrados. Para empresa, confira também se a pessoa é o responsável informado. A foto é apagada quando você decide, ou em 30 dias sem análise. As cópias de segurança feitas antes disso ainda contêm a foto: guarde-as protegidas e apague as antigas.
- **Denúncias:** converse com quem denunciou e com quem foi denunciado, em conversas separadas, tire a vaga do ar ou suspenda a conta. Não conte a um o que veio do outro. Só a administração começa a conversa, e ela continua disponível depois que a denúncia é resolvida.

## 6. Tipos de contratação

- **Temporário por agência:** a empresa digita o nome da agência. O app **não** confere o registro no Ministério do Trabalho.
- **Intermitente:** o app exige 3 dias de antecedência ao publicar e ao aprovar.
- **Freela autônomo:** mostra o alerta de risco e avisa quando a mesma pessoa tem outro turno na empresa em 14 dias.

O combinado e o recibo são modelos iniciais, sem revisão jurídica. Peça a revisão antes de abrir ao público.

## 7. Conversa e avisos no celular

- **Conversa:** só entre a empresa e quem se candidatou à vaga. Fecha se alguém bloquear, desistir ou for recusado, ou se a vaga for cancelada. Numa denúncia, a administração vê as mensagens daquela vaga entre os dois.
- **Avisos:** cada pessoa liga em **Conta**. Precisa de HTTPS (ou `localhost`). No iPhone, só funciona com o app adicionado à Tela de Início.
- **Turno novo:** avisa quem ligou os avisos, mora na cidade da vaga e tem uma das habilidades pedidas. Cada empresa dispara no máximo 10 por dia.
- **Chave:** o servidor cria `push.pem` em `DADOS_DIR`. Guarde junto com o banco: sem ela, todos precisam ligar os avisos de novo. Preencha `CONTATO_EMAIL`, que é enviado aos serviços de notificação.
- **App Android:** antes do `bubblewrap build`, confira `"enableNotifications": true` no `twa-manifest.json`.
- **Hospedagem:** o envio usa tarefas em segundo plano e acesso a `fcm.googleapis.com`, `*.push.apple.com`, `updates.push.services.mozilla.com` e `*.notify.windows.com`. Confirme se a sua permite. Prefira Docker.

## 8. Equipe registrada (em teste, desligada)

Para testar no computador, ligue com `EQUIPE=1` (PowerShell: `$env:EQUIPE="1"; python server.py`).

A empresa convida quem já foi aprovado, os dois confirmam que o contrato intermitente e o registro foram feitos **fora do app**, e as chamadas abrem. A chamada exige 3 dias, vale até o fim do próximo dia útil (o app não conhece feriados) e pode ser recusada sem mudar a nota. O app não gera o contrato, não confere o registro e não compara o valor com o piso.

## O que o app não faz

- Não processa pagamento. Ele registra o que foi pago por fora.
- Não garante que não haverá ação trabalhista.
- O CNPJ é conferido na BrasilAPI. Se ela estiver fora do ar, ou a empresa for muito nova, a vaga pode ser publicada e o CNPJ aparece como não conferido.
- O CPF tem os dígitos conferidos, mas o app não consulta a Receita. Quem prova a identidade é o selo Verificado.
- Não manda aviso por SMS, WhatsApp ou e-mail. O aviso no celular depende de a pessoa ligar.
- O banco em arquivo serve bem para uma cidade em fase de teste. Se crescer para milhares de vagas, migre para PostgreSQL.

Os textos de privacidade e termos são um ponto de partida. Peça a revisão de um advogado, principalmente da parte trabalhista.

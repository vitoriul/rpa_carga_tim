import os
import re
import gzip
import time
import email
import imaplib
import smtplib
from email.header import decode_header, make_header
from email.message import EmailMessage
from email.utils import parsedate_to_datetime
from datetime import datetime, timedelta

# ---------------------------------------------------------------- caminhos (mesma pasta do outro script)
PASTA_BASE = os.path.dirname(os.path.abspath(__file__))
ARQUIVO_CONFIG = os.path.join(PASTA_BASE, 'config.txt')
ARQUIVO_BAIXADOS = os.path.join(PASTA_BASE, 'teste.txt')                 # historico (nomes)
ARQUIVO_LOG_BAIXADOS = os.path.join(PASTA_BASE, 'baixados_log.csv')      # nome;data hora do download
ARQUIVO_EMAILS_PROCESSADOS = os.path.join(PASTA_BASE, 'emails_processados.txt')
ARQUIVO_ULTIMO_RELATORIO = os.path.join(PASTA_BASE, 'ultimo_relatorio.txt')
ARQUIVO_AUSENTE_AVISADO = os.path.join(PASTA_BASE, 'relatorio_ausente_avisado.txt')
PASTA_RELATORIOS = os.path.join(PASTA_BASE, 'teste', 'relatorios_email')

MESES_IMAP = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']
RE_NOME = re.compile(r'[\w\-]+(?:\.(?:gz|txt|zip|csv))+', re.I)


# ---------------------------------------------------------------- config
def ler_config(caminho):
    config = {}
    with open(caminho, 'r', encoding='utf-8') as file:
        for line in file:
            line = line.strip()
            if not line or line.startswith('#') or '=' not in line:
                continue
            key, value = line.split('=', 1)
            config[key.strip()] = value.strip()
    return config


config = ler_config(ARQUIVO_CONFIG)
IMAP_HOST = config['imap_host']
IMAP_PORT = int(config.get('imap_port', '993') or 993)
IMAP_USER = config.get('imap_user') or config['email_user']
IMAP_SENHA = config.get('imap_senha') or config['email_senha']
IMAP_PASTAS = [p.strip() for p in config.get('imap_pasta', 'INBOX').split(',') if p.strip()]
CHAVE_ASSUNTO = config.get('assunto_chave', 'ALT-7117').upper()
DIAS_BUSCA = int(config.get('dias_busca', '3') or 3)
ESPERA_MAX_MIN = int(config.get('espera_max_minutos', '120') or 120)
INTERVALO_MIN = int(config.get('intervalo_minutos', '5') or 5)
JANELA_HORAS = int(config.get('janela_horas', '30') or 30)       # so na 1a execucao (sem relatorio anterior)
IGNORAR_PREFIXOS = tuple(p.strip().upper() for p in config.get('ignorar_prefixos', '').split(',') if p.strip())
EMAIL_OK = config.get('email_ok', 'false').lower() == 'true'     # e-mail tambem quando esta tudo certo
# o relatorio traz TODAS as divisoes; so estes codigos finais sao baixados pelo robo
CODIGOS_CONFERIDOS = tuple(c.strip().upper() for c in
                           config.get('codigos_conferidos', '2301,8901').split(',') if c.strip())
CONFERIR_A_PARTIR_DE = None                                      # ex.: 2026-12-04 (data DENTRO do nome do arquivo)
if config.get('conferir_a_partir_de'):
    CONFERIR_A_PARTIR_DE = datetime.strptime(config['conferir_a_partir_de'], '%Y-%m-%d')


# ---------------------------------------------------------------- utilidades
def carregar_lista(caminho):
    if os.path.exists(caminho):
        with open(caminho, 'r', encoding='utf-8') as f:
            return set(l.strip() for l in f if l.strip())
    return set()


def gravar_linha(caminho, texto):
    with open(caminho, 'a', encoding='utf-8') as f:
        f.write(texto + '\n')


def enviar_email(assunto, corpo):
    necessarios = ('smtp_host', 'smtp_port', 'email_user', 'email_senha', 'email_destino')
    if not all(config.get(k) for k in necessarios):
        print('   (e-mail nao enviado: faltam campos smtp_*/email_* no config.txt)')
        return False
    try:
        msg = EmailMessage()
        msg['Subject'] = assunto
        msg['From'] = config['email_user']
        msg['To'] = config['email_destino']
        msg.set_content(corpo)
        with smtplib.SMTP(config['smtp_host'], int(config['smtp_port']), timeout=30) as s:
            s.starttls()
            s.login(config['email_user'], config['email_senha'])
            s.send_message(msg)
        print('   e-mail enviado:', assunto)
        return True
    except Exception as e:
        print('   ERRO ao enviar e-mail:', e)
        return False


def decodificar(valor):
    try:
        return str(make_header(decode_header(valor or '')))
    except Exception:
        return valor or ''


def normalizar(nome):
    """EXC_RED_..._8901.txt.gz / .TXT / _L01.txt -> mesma chave (maiusculas, sem extensoes)."""
    n = nome.strip().upper()
    n = re.sub(r'\.GZ$', '', n)
    n = re.sub(r'\.(TXT|CSV)$', '', n)
    n = re.sub(r'_L01$', '', n)
    return n


def depois_do_inicio(nome):
    """True se o arquivo deve ser conferido. A data vem do nome: ..._01122026235221_... (ddmmaaaaHHMMSS).
    Arquivos anteriores a CONFERIR_A_PARTIR_DE foram tratados na epoca manual e nao geram alerta."""
    if CONFERIR_A_PARTIR_DE is None:
        return True
    m = re.search(r'_(\d{2})(\d{2})(\d{4})\d{6}_', nome)
    if not m:
        return True          # sem data no nome: confere por seguranca
    try:
        return datetime(int(m.group(3)), int(m.group(2)), int(m.group(1))) >= CONFERIR_A_PARTIR_DE
    except ValueError:
        return True


def ignorado(chave):
    return bool(IGNORAR_PREFIXOS) and chave.startswith(IGNORAR_PREFIXOS)


# ---------------------------------------------------------------- caixa de e-mail
def conectar():
    imap = imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT)
    imap.login(IMAP_USER, IMAP_SENHA)
    return imap


def buscar_gatilhos(imap, processados):
    """Retorna [(num, message_id, assunto, data_email)] dos e-mails gatilho ainda nao processados."""
    desde = datetime.now() - timedelta(days=DIAS_BUSCA)
    desde_txt = f'{desde.day:02d}-{MESES_IMAP[desde.month - 1]}-{desde.year}'
    criterio = f'(SINCE {desde_txt} SUBJECT "{CHAVE_ASSUNTO}")'   # filtro feito pelo servidor
    _, dados = imap.search(None, criterio)
    nums = dados[0].split()
    print(f'   {len(nums)} e-mail(s) com "{CHAVE_ASSUNTO}" no assunto desde {desde_txt}')
    achados = []
    casados = ja_processados = 0
    assuntos_vistos = []
    for num in nums:
        _, d = imap.fetch(num, '(BODY.PEEK[HEADER.FIELDS (SUBJECT DATE MESSAGE-ID)])')
        hdr = email.message_from_bytes(d[0][1])
        assunto = decodificar(hdr.get('Subject'))
        assuntos_vistos.append(assunto)
        if CHAVE_ASSUNTO not in assunto.upper():
            continue
        casados += 1
        mid = (hdr.get('Message-ID') or '').strip() or f'{num.decode()}|{assunto}'
        if mid in processados:
            ja_processados += 1
            continue
        try:
            data_email = parsedate_to_datetime(hdr.get('Date')).astimezone().replace(tzinfo=None)
        except Exception:
            data_email = datetime.now()
        achados.append((num, mid, assunto, data_email))
    print(f'   com "{CHAVE_ASSUNTO}" no assunto: {casados} | ja processados: {ja_processados} '
          f'| novos: {len(achados)}')
    if casados == 0 and assuntos_vistos:
        print('   nenhum assunto bateu. Ultimos assuntos da pasta:')
        for a in assuntos_vistos[-8:]:
            print('     -', a)
    achados.sort(key=lambda x: x[3])
    return achados


def baixar_anexo(imap, num):
    """Retorna (nome_original, bytes) do primeiro anexo, ou (None, None)."""
    _, d = imap.fetch(num, '(BODY.PEEK[])')
    msg = email.message_from_bytes(d[0][1])
    for parte in msg.walk():
        if parte.is_multipart():
            continue
        nome = decodificar(parte.get_filename())
        disp = str(parte.get('Content-Disposition', '')).lower()
        if nome or 'attachment' in disp:
            return (nome or 'relatorio'), parte.get_payload(decode=True)
    return None, None


def salvar_como_txt(nome_original, conteudo, data_email):
    """O anexo vem sem extensao: salva com .txt (rename) e devolve (caminho, texto)."""
    os.makedirs(PASTA_RELATORIOS, exist_ok=True)
    if conteudo[:2] == b'\x1f\x8b':               # veio compactado em gzip, sem extensao
        conteudo = gzip.decompress(conteudo)
    seguro = re.sub(r'[^\w\-.]', '_', nome_original)
    caminho = os.path.join(PASTA_RELATORIOS, f'{data_email:%Y%m%d_%H%M%S}_{seguro}.txt')
    with open(caminho, 'wb') as f:
        f.write(conteudo)
    try:
        texto = conteudo.decode('utf-8-sig')
    except UnicodeDecodeError:
        texto = conteudo.decode('cp1252', errors='ignore')
    return caminho, texto


# ---------------------------------------------------------------- comparacao
def carregar_log_baixados():
    """{nome: datetime do download} a partir do baixados_log.csv."""
    log = {}
    if os.path.exists(ARQUIVO_LOG_BAIXADOS):
        with open(ARQUIVO_LOG_BAIXADOS, 'r', encoding='utf-8') as f:
            for linha in f:
                if ';' not in linha:
                    continue
                nome, dt = linha.strip().rsplit(';', 1)
                try:
                    log[nome] = datetime.strptime(dt, '%Y-%m-%d %H:%M:%S')
                except ValueError:
                    pass
    return log


def ler_ultimo_relatorio():
    if os.path.exists(ARQUIVO_ULTIMO_RELATORIO):
        try:
            with open(ARQUIVO_ULTIMO_RELATORIO, 'r', encoding='utf-8') as f:
                return datetime.strptime(f.read().strip(), '%Y-%m-%d %H:%M:%S')
        except ValueError:
            pass
    return None


def comparar(texto, data_email):
    """Retorna (baixados_fora_da_lista, lista_fora_dos_baixados, qtd_na_lista, (ini, fim))."""
    na_lista = {}
    outros_codigos = 0
    for n in RE_NOME.findall(texto):
        k = normalizar(n)
        if ignorado(k):
            continue
        if k.split('_')[-1] not in CODIGOS_CONFERIDOS:
            outros_codigos += 1          # outra divisao: nao e responsabilidade do robo
            continue
        na_lista[k] = n
    print(f'   no relatorio: {len(na_lista)} arquivo(s) {"/".join(CODIGOS_CONFERIDOS)} conferidos | '
          f'{outros_codigos} de outras divisoes ignorados')

    # janela: do relatorio anterior ate este e-mail
    ini = ler_ultimo_relatorio() or (data_email - timedelta(hours=JANELA_HORAS))
    fim = data_email
    janela = {}
    for nome, dt in carregar_log_baixados().items():
        k = normalizar(nome)
        if ini < dt <= fim and not ignorado(k):
            janela[k] = nome

    todos_baixados = {normalizar(n) for n in carregar_lista(ARQUIVO_BAIXADOS)}

    faltam_na_lista = sorted(janela[k] for k in janela if k not in na_lista)
    sobram_na_lista = sorted(na_lista[k] for k in na_lista
                             if k not in todos_baixados and depois_do_inicio(na_lista[k]))
    return faltam_na_lista, sobram_na_lista, len(na_lista), (ini, fim)


def processar_gatilho(imap, num, mid, assunto, data_email):
    print(f'processando: "{assunto}" ({data_email})')
    nome, conteudo = baixar_anexo(imap, num)
    if conteudo is None:
        enviar_email('[Carga TIM] Relatorio Cyber Diario sem anexo',
                     f'O e-mail "{assunto}" ({data_email}) chegou sem anexo.')
        gravar_linha(ARQUIVO_EMAILS_PROCESSADOS, mid)
        return

    caminho, texto = salvar_como_txt(nome, conteudo, data_email)
    print('   anexo salvo como:', caminho)

    faltam, sobram, qtd, (ini, fim) = comparar(texto, data_email)
    print(f'   arquivos na lista: {qtd} | janela de downloads: {ini} -> {fim}')

    if qtd == 0:
        enviar_email('[Carga TIM] Relatorio Cyber Diario ilegivel',
                     f'Nenhum arquivo com codigo {"/".join(CODIGOS_CONFERIDOS)} foi encontrado '
                     f'no anexo ({caminho}). Verifique o relatorio.')
        gravar_linha(ARQUIVO_EMAILS_PROCESSADOS, mid)
        return

    if not faltam and not sobram:
        print('   TUDO CERTO: lista e baixados batem')
        if EMAIL_OK:
            enviar_email('[Carga TIM] Conferencia diaria OK',
                         f'{qtd} arquivos na lista, todos batem com os baixados.\n'
                         f'Janela: {ini} a {fim}')
        concluido = True
    else:
        corpo = [f'Conferencia do relatorio "{assunto}" ({data_email})',
                 f'Janela de downloads considerada: {ini} a {fim}', '']
        if faltam:
            corpo += [f'BAIXADOS mas NAO estao na lista do relatorio ({len(faltam)}):'] + \
                     [f'- {n}' for n in faltam] + ['']
        if sobram:
            corpo += [f'Estao na lista mas NUNCA foram baixados ({len(sobram)}):'] + \
                     [f'- {n}' for n in sobram]
        corpo = '\n'.join(corpo)
        print('   [DIVERGENCIA]\n   ' + corpo.replace('\n', '\n   '))
        concluido = enviar_email('[Carga TIM] DIVERGENCIA na conferencia diaria', corpo)

    if concluido:      # se o e-mail de alerta falhar, tenta de novo na proxima execucao
        gravar_linha(ARQUIVO_EMAILS_PROCESSADOS, mid)
        with open(ARQUIVO_ULTIMO_RELATORIO, 'w', encoding='utf-8') as f:
            f.write(data_email.strftime('%Y-%m-%d %H:%M:%S'))


def verificar_caixa():
    """Retorna True se encontrou (e processou) pelo menos um e-mail gatilho."""
    imap = conectar()
    print(f'   conectado em {IMAP_HOST} como {IMAP_USER}')
    try:
        achou = False
        for pasta in IMAP_PASTAS:
            tipo, _ = imap.select(f'"{pasta}"', readonly=True)   # readonly: nao marca como lido
            if tipo != 'OK':
                print(f'   pasta "{pasta}" nao encontrada. Pastas disponiveis:')
                for linha in imap.list()[1]:
                    print('     ', linha.decode(errors='ignore'))
                continue
            print(f'   pasta: {pasta}')
            # recarrega a cada pasta: o mesmo e-mail pode estar em duas pastas
            processados = carregar_lista(ARQUIVO_EMAILS_PROCESSADOS)
            gatilhos = buscar_gatilhos(imap, processados)
            for g in gatilhos:
                processar_gatilho(imap, *g)
            achou = achou or bool(gatilhos)
        return achou
    finally:
        try:
            imap.logout()
        except Exception:
            pass


# ---------------------------------------------------------------- principal
def main():
    print(f'inicio {datetime.now():%Y-%m-%d %H:%M:%S} | assunto contem "{CHAVE_ASSUNTO}" | '
          f'espera ate {ESPERA_MAX_MIN} min, checando a cada {INTERVALO_MIN} min')
    prazo = time.time() + ESPERA_MAX_MIN * 60
    ultimo_erro = None

    while True:
        try:
            if verificar_caixa():
                print('fim: relatorio processado')
                return
            ultimo_erro = None
        except Exception as e:
            ultimo_erro = str(e)
            print('ERRO ao acessar a caixa:', e)

        if time.time() + INTERVALO_MIN * 60 > prazo:
            break
        print(f'relatorio ainda nao chegou; nova checagem em {INTERVALO_MIN} min')
        time.sleep(INTERVALO_MIN * 60)

    # prazo estourado: avisa uma vez por dia
    hoje = datetime.now().strftime('%Y-%m-%d')
    if hoje in carregar_lista(ARQUIVO_AUSENTE_AVISADO):
        print('relatorio nao chegou, mas o aviso de hoje ja foi enviado '
              '(apague a data em relatorio_ausente_avisado.txt para testar de novo)')
        return
    if ultimo_erro:
        motivo = f'Nao consegui acessar a caixa de e-mail: {ultimo_erro}'
    else:
        motivo = f'Nenhum e-mail com "{CHAVE_ASSUNTO}" no assunto chegou em {ESPERA_MAX_MIN} minutos.'
    print('ALERTA:', motivo)
    if enviar_email('[Carga TIM] Relatorio Cyber Diario NAO chegou', motivo):
        gravar_linha(ARQUIVO_AUSENTE_AVISADO, hoje)


if __name__ == '__main__':
    main()
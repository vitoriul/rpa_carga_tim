import io
import os
import re
import gzip
import time
import shutil
import zipfile
import smtplib
import unicodedata
from email.message import EmailMessage
from datetime import datetime
from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC

# ---------------------------------------------------------------- caminhos
PASTA_BASE = os.path.dirname(os.path.abspath(__file__))
ARQUIVO_CONFIG = os.path.join(PASTA_BASE, 'config.txt')
ARQUIVO_BAIXADOS = os.path.join(PASTA_BASE, 'teste.txt')
ARQUIVO_ALERTADOS = os.path.join(PASTA_BASE, 'codigos_errados.txt')
ARQUIVO_CAMPANHAS_AVISADAS = os.path.join(PASTA_BASE, 'campanhas_avisadas.txt')
ARQUIVO_TRATADOS = os.path.join(PASTA_BASE, 'tratados.txt')
ARQUIVO_TRAT_ALERTADOS = os.path.join(PASTA_BASE, 'tratamento_alertados.txt')
PASTA_DOWNLOAD = os.path.join(PASTA_BASE, 'teste', 'download')
PASTA_ZIPS = os.path.join(PASTA_BASE, 'teste', 'zips')
PASTA_EXTRAIDOS = os.path.join(PASTA_BASE, 'teste', 'extraidos')
PASTA_UNIFICADOS = os.path.join(PASTA_BASE, 'teste', 'unificados')
PASTA_REMESSA = os.path.join(PASTA_UNIFICADOS, 'remessa')
PASTA_TRATADOS = os.path.join(PASTA_REMESSA, 'tratados')
ARQUIVO_LOG_BAIXADOS = os.path.join(PASTA_BASE, 'baixados_log.csv')

# prefixo do arquivo -> pasta dentro de unificados
TIPOS = {
    'MOV_FIN': 'movfin',
    'EXC_BAI': 'excbai',
    'EXC_RED': 'excred',
    'REMESSA': 'remessa',
    'REMFULL': 'remessa',
    'REMCAMP': 'campanha',
}
PASTA_CAMPANHA = TIPOS['REMCAMP']
PASTA_REMESSA = os.path.join(PASTA_UNIFICADOS, TIPOS['REMESSA'])
CODIGOS_VALIDOS = ('2301', '8901')

# tratamento remessa Cyber Tim
TAMANHOS_LINHA = (742, 1293)   # tamanhos validos do header (contando o \n, como no script original)
POS_AJUSTE = 122               # posicao onde se insere/remove espacos nas linhas fora do tamanho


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
url = config['url']
usuario = config['usuario']
senha = config['senha']
chromedriver_path = config['chromedriver_path']
headless = config.get('headless', 'true').lower() == 'true'
modo = config.get('modo', 'simular').lower()          # simular | registrar | baixar | tratar
limite = int(config.get('limite', '0') or 0)           # 0 = sem limite
data_corte = None
if config.get('data_corte'):
    data_corte = datetime.strptime(config['data_corte'], '%Y-%m-%d')

if modo not in ('simular', 'registrar', 'baixar', 'tratar'):
    raise SystemExit(f"modo invalido: {modo} (use simular, registrar, baixar ou tratar)")


def preparar_pastas():
    for p in (PASTA_DOWNLOAD, PASTA_ZIPS, PASTA_EXTRAIDOS, PASTA_UNIFICADOS, PASTA_TRATADOS):
        os.makedirs(p, exist_ok=True)
    for pasta in set(TIPOS.values()):
        os.makedirs(os.path.join(PASTA_UNIFICADOS, pasta), exist_ok=True)


# ---------------------------------------------------------------- helpers gerais
def esperar(driver, xpath, timeout=20, clicavel=False):
    cond = EC.element_to_be_clickable if clicavel else EC.presence_of_element_located
    return WebDriverWait(driver, timeout).until(cond((By.XPATH, xpath)))


def salvar_debug(driver, nome='debug'):
    try:
        driver.save_screenshot(os.path.join(PASTA_BASE, f'{nome}.png'))
        with open(os.path.join(PASTA_BASE, f'{nome}.html'), 'w', encoding='utf-8') as f:
            f.write(driver.page_source)
        print(f'debug salvo em {PASTA_BASE} ({nome}.png e {nome}.html)')
    except Exception as e:
        print('nao foi possivel salvar debug:', e)


def clicar_seguro(driver, el):
    try:
        el.click()
    except Exception:
        driver.execute_script("arguments[0].click();", el)


def montar_xpath(texto, exato):
    if exato:
        cond = f"normalize-space(text())='{texto}' or @title='{texto}'"
    else:
        cond = (
            "contains(translate(normalize-space(text()), "
            "'abcdefghijklmnopqrstuvwxyz', 'ABCDEFGHIJKLMNOPQRSTUVWXYZ'), "
            f"'{texto.upper()}')"
        )
    return f"//*[self::span or self::a or self::button or self::li][{cond}]"


def achar_visivel(driver, texto, exato=False):
    for el in driver.find_elements(By.XPATH, montar_xpath(texto, exato)):
        try:
            if el.is_displayed():
                return el
        except Exception:
            pass
    return None


def existe_visivel(driver, texto, exato=False, timeout=5):
    try:
        WebDriverWait(driver, timeout).until(
            lambda d: achar_visivel(d, texto, exato) is not None)
        return True
    except Exception:
        return False


def clicar_item(driver, texto, exato=False, timeout=30):
    elemento = WebDriverWait(driver, timeout).until(
        lambda d: achar_visivel(d, texto, exato) or False)
    clicar_seguro(driver, elemento)
    print(f'clicou em: {texto}')
    return elemento


# ---------------------------------------------------------------- controle de baixados / alertados
def carregar_lista(caminho):
    if os.path.exists(caminho):
        with open(caminho, 'r', encoding='utf-8') as f:
            return set(l.strip() for l in f if l.strip())
    return set()


def gravar_linha(caminho, nome):
    with open(caminho, 'a', encoding='utf-8') as f:
        f.write(nome + '\n')


def registrar_baixado(nome, baixados):
    baixados.add(nome)
    gravar_linha(ARQUIVO_BAIXADOS, nome)
    if modo == 'baixar':   # o baseline (modo registrar) nao e download de verdade
        gravar_linha(ARQUIVO_LOG_BAIXADOS, f'{nome};{datetime.now():%Y-%m-%d %H:%M:%S}')


# ---------------------------------------------------------------- e-mail
def enviar_email(assunto, corpo):
    """Envia e-mail pelo SMTP do config.txt. Retorna True se enviou."""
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


def email_codigo_errado(problemas):
    """problemas = [(nome_arquivo, motivo), ...]. Retorna True se enviou o e-mail."""
    linhas = [f'- {n}: {m}' for n, m in problemas]
    corpo = ('Arquivos com problema no nome (codigo diferente de 2301/8901 '
             'ou tipo desconhecido). Nao foram baixados:\n\n' + '\n'.join(linhas))
    print('   [ALERTA CODIGO ERRADO]\n   ' + corpo.replace('\n', '\n   '))
    return enviar_email(f'[Carga TIM] {len(problemas)} arquivo(s) com codigo errado', corpo)


def email_erro_tratamento(problemas):
    """problemas = [(nome_arquivo, motivo), ...]. Retorna True se enviou o e-mail."""
    linhas = [f'- {n}: {m}' for n, m in problemas]
    corpo = ('Arquivos de remessa que NAO puderam ser tratados '
             '(serao tentados de novo na proxima execucao):\n\n' + '\n'.join(linhas))
    print('   [ALERTA TRATAMENTO]\n   ' + corpo.replace('\n', '\n   '))
    return enviar_email(f'[Carga TIM] {len(problemas)} remessa(s) com erro no tratamento', corpo)


def avisar_campanhas():
    """Avisa por e-mail sobre arquivos da pasta campanha que ainda nao foram avisados.
    Olhar a pasta (e nao so a execucao atual) garante que um e-mail que falhou
    seja reenviado na proxima execucao."""
    pasta = os.path.join(PASTA_UNIFICADOS, PASTA_CAMPANHA)
    avisadas = carregar_lista(ARQUIVO_CAMPANHAS_AVISADAS)
    pendentes = sorted(n for n in os.listdir(pasta)
                       if os.path.isfile(os.path.join(pasta, n)) and n not in avisadas)
    if not pendentes:
        print('nenhuma campanha nova para avisar')
        return

    corpo = ('Chegaram arquivos de CAMPANHA:\n\n' +
             '\n'.join(f'- {n}' for n in pendentes) +
             f'\n\nPasta: {pasta}')
    print('   [ALERTA CAMPANHA]\n   ' + corpo.replace('\n', '\n   '))
    if enviar_email(f'[Carga TIM] {len(pendentes)} arquivo(s) de CAMPANHA', corpo):
        for n in pendentes:
            gravar_linha(ARQUIVO_CAMPANHAS_AVISADAS, n)


# ---------------------------------------------------------------- tratamento remessa Cyber Tim
def replace_chars(line):
    return (line.replace("\t", " ").replace("\\", " ").replace("¿", " ")
                .replace("£", " ").replace("\0", " "))


def remove_acentos(texto):
    if not isinstance(texto, str):
        return texto
    nfkd = unicodedata.normalize('NFD', texto)
    return ''.join([c for c in nfkd if not unicodedata.combining(c)])


def limpar_linha(linha):
    return remove_acentos(replace_chars(linha).encode('utf-8', 'ignore').decode('utf-8'))


def tratar_remessa_cyber(nome):
    """Trata UM arquivo de unificados/remessa e grava em tratados:
         <nome>_L01.txt        linhas com o tamanho certo (+ header)
         <nome>_rejeitado.txt  linhas fora do tamanho, ja corrigidas (so se houver)
    Retorna (linhas_ok, linhas_rejeitadas). Levanta excecao se nao conseguir tratar."""
    origem = os.path.join(PASTA_REMESSA, nome)
    base, _ = os.path.splitext(nome)
    saida = os.path.join(PASTA_TRATADOS, f'{base}_L01.txt')
    rejeitado = os.path.join(PASTA_TRATADOS, f'{base}_rejeitado.txt')
    saida_tmp = saida + '.tmp'
    rej_tmp = rejeitado + '.tmp'

    # reprocessamento: limpa resultados antigos deste arquivo
    for p in (saida, rejeitado, saida_tmp, rej_tmp):
        if os.path.exists(p):
            os.remove(p)

    boas = rejeitadas = 0
    f_rej = None
    try:
        with io.open(origem, 'r', encoding='cp1252', errors='ignore') as f_in, \
             io.open(saida_tmp, 'w', encoding='cp1252', errors='ignore') as f_out:

            header = limpar_linha(f_in.readline())
            if len(header) not in TAMANHOS_LINHA:
                raise ValueError(f'header com tamanho {len(header)} '
                                 f'(esperado {TAMANHOS_LINHA[0]} ou {TAMANHOS_LINHA[1]})')
            tam_linha = len(header)
            f_out.write(header)
            boas += 1

            for linha in f_in:
                tratada = limpar_linha(linha)

                if len(tratada) != tam_linha:
                    diferenca = tam_linha - len(tratada)
                    if diferenca > 0:
                        tratada = tratada[:POS_AJUSTE] + ' ' * diferenca + tratada[POS_AJUSTE:]
                    else:
                        tratada = tratada[:POS_AJUSTE] + tratada[POS_AJUSTE - diferenca:]
                    if f_rej is None:
                        f_rej = io.open(rej_tmp, 'w', encoding='cp1252', errors='ignore')
                    f_rej.write(tratada)
                    rejeitadas += 1
                else:
                    f_out.write(tratada)
                    boas += 1
    except Exception:
        if f_rej:
            f_rej.close()
        for p in (saida_tmp, rej_tmp):
            if os.path.exists(p):
                os.remove(p)
        raise

    if f_rej:
        f_rej.close()
    os.replace(saida_tmp, saida)
    if rejeitadas:
        os.replace(rej_tmp, rejeitado)
    return boas, rejeitadas


def tratar_remessas():
    """Trata, um a um, os arquivos de unificados/remessa que ainda nao estao em tratados.txt.
    Um arquivo so entra em tratados.txt se o tratamento terminou sem erro."""
    tratados = carregar_lista(ARQUIVO_TRATADOS)
    alertados = carregar_lista(ARQUIVO_TRAT_ALERTADOS)

    pendentes = sorted(n for n in os.listdir(PASTA_REMESSA)
                       if os.path.isfile(os.path.join(PASTA_REMESSA, n)) and n not in tratados)
    if not pendentes:
        print('nenhuma remessa nova para tratar')
        return

    print(f'tratando {len(pendentes)} remessa(s)...')
    erros = []
    for n in pendentes:
        try:
            boas, rej = tratar_remessa_cyber(n)
            gravar_linha(ARQUIVO_TRATADOS, n)
            tratados.add(n)
            print(f'   tratado: {n} | linhas ok: {boas} | rejeitadas: {rej}')
        except Exception as e:
            print(f'   ERRO ao tratar {n}: {e}')
            erros.append((n, str(e)))

    novos_erros = [(n, m) for n, m in erros if n not in alertados]
    if novos_erros and email_erro_tratamento(novos_erros):
        for n, _ in novos_erros:
            gravar_linha(ARQUIVO_TRAT_ALERTADOS, n)


# ---------------------------------------------------------------- conferencia do nome
def tipo_do_arquivo(nome):
    """Retorna a pasta do tipo (movfin, excbai, excred, remessa, campanha) ou None."""
    for prefixo, pasta in TIPOS.items():
        if nome.upper().startswith(prefixo + '_'):
            return pasta
    return None


def codigo_do_arquivo(nome):
    """Pega o codigo do final: ..._012_8901.TXT.gz -> '8901'."""
    base = re.sub(r'\.gz$', '', nome, flags=re.I)
    base = re.sub(r'\.(txt|csv)$', '', base, flags=re.I)
    return base.split('_')[-1]


def validar_nome(nome):
    """Retorna None se o nome esta ok, ou o motivo do problema."""
    if tipo_do_arquivo(nome) is None:
        return 'tipo (prefixo) desconhecido'
    codigo = codigo_do_arquivo(nome)
    if codigo not in CODIGOS_VALIDOS:
        return f'codigo final "{codigo}" (esperado 2301 ou 8901)'
    return None


# ---------------------------------------------------------------- leitura da lista de arquivos
MESES = {m: i for i, m in enumerate(
    ['january', 'february', 'march', 'april', 'may', 'june', 'july',
     'august', 'september', 'october', 'november', 'december'], start=1)}
RE_DATA = re.compile(r'([A-Za-z]+) (\d{1,2}), (\d{4}) (\d{2}):(\d{2}):(\d{2})')
RE_ARQ = re.compile(r'^\S+\.(gz|txt|zip|csv)$', re.I)
XP_LINHA = "./ancestor::*[.//input[@type='checkbox']][1]"


def ler_pagina(driver):
    """Lê a página atual: retorna [{'nome':..., 'data': datetime|None}, ...]"""
    itens, vistos = [], set()
    for el in driver.find_elements(By.XPATH, "//*[not(*)][contains(text(),'.')]"):
        try:
            nome = el.text.strip()
            if not RE_ARQ.match(nome) or nome in vistos:
                continue
            linha = el.find_element(By.XPATH, XP_LINHA)
            data = None
            m = RE_DATA.search(linha.text)
            if m and MESES.get(m.group(1).lower()):
                data = datetime(int(m.group(3)), MESES[m.group(1).lower()], int(m.group(2)),
                                int(m.group(4)), int(m.group(5)), int(m.group(6)))
            vistos.add(nome)
            itens.append({'nome': nome, 'data': data})
        except Exception:
            continue
    return itens


def checkbox_do_arquivo(driver, nome):
    xp = (f"//*[not(*)][normalize-space(text())='{nome}']"
          f"/ancestor::*[.//input[@type='checkbox']][1]//input[@type='checkbox']")
    return driver.find_element(By.XPATH, xp)


def definir_marcacao(driver, nome, marcado=True):
    cb = checkbox_do_arquivo(driver, nome)
    if cb.is_selected() != marcado:
        clicar_seguro(driver, cb)


# ---------------------------------------------------------------- download por ZIP
def achar_botao_zip(driver):
    """Botão 'Fazer download dos arquivos como .zip' (só retorna se estiver habilitado)."""
    for el in driver.find_elements(By.XPATH, "//*[contains(normalize-space(text()),'como .zip')]"):
        try:
            if not el.is_displayed():
                continue
            bts = el.find_elements(By.XPATH, "./ancestor-or-self::button[1]")
            alvo = bts[0] if bts else el
            if alvo.is_enabled() and alvo.get_attribute('disabled') in (None, 'false') \
                    and 'disabled' not in (alvo.get_attribute('class') or ''):
                return alvo
        except Exception:
            pass
    return False


def listar_download():
    return set(os.listdir(PASTA_DOWNLOAD))


def esperar_novos_zips(antes, timeout=180):
    fim = time.time() + timeout
    while time.time() < fim:
        atual = listar_download()
        pendente = any(a.endswith(('.crdownload', '.tmp')) for a in atual)
        zips = [n for n in (atual - antes) if n.lower().endswith('.zip')]
        if zips and not pendente:
            time.sleep(1)
            return zips
        time.sleep(1)
    return []


def extrair_zip(nome_zip):
    """Extrai o zip para PASTA_EXTRAIDOS e move o zip para PASTA_ZIPS."""
    caminho = os.path.join(PASTA_DOWNLOAD, nome_zip)
    with zipfile.ZipFile(caminho) as z:
        dentro = [os.path.basename(n) for n in z.namelist() if not n.endswith('/')]
        z.extractall(PASTA_EXTRAIDOS)
    destino = os.path.join(PASTA_ZIPS, nome_zip)
    if os.path.exists(destino):
        destino = os.path.join(PASTA_ZIPS, datetime.now().strftime('%Y%m%d_%H%M%S_') + nome_zip)
    shutil.move(caminho, destino)
    print(f'   extraido: {nome_zip} ({len(dentro)} arquivos)')
    return dentro


def descompactar_gz(nome_gz, pasta_destino):
    """PASTA_EXTRAIDOS/<nome>.gz -> pasta_destino/<nome sem .gz>. Retorna o nome gerado ou None."""
    origem = os.path.join(PASTA_EXTRAIDOS, nome_gz)
    nome_saida = nome_gz[:-3]
    destino = os.path.join(pasta_destino, nome_saida)
    try:
        with gzip.open(origem, 'rb') as f_in, open(destino, 'wb') as f_out:
            shutil.copyfileobj(f_in, f_out)
        print(f'   descompactado: {nome_gz} -> {os.path.basename(pasta_destino)}/{nome_saida}')
        return nome_saida
    except Exception as e:
        print(f'   ERRO ao descompactar {nome_gz}: {e}')
        if os.path.exists(destino):
            os.remove(destino)
        return None


# ---------------------------------------------------------------- paginação
def ir_proxima_pagina(driver, pagina_atual, nomes_antes):
    alvo = str(pagina_atual + 1)
    botao = None
    for el in driver.find_elements(By.XPATH, f"//*[not(*)][normalize-space(text())='{alvo}']"):
        if el.is_displayed():
            botao = el
            break
    if botao is None:
        xp = ("//*[contains(translate(concat(@aria-label,' ',@title,' ',@class),"
              "'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'),'next') "
              "or contains(translate(concat(@aria-label,' ',@title,' ',@class),"
              "'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'),'prox')]")
        for el in driver.find_elements(By.XPATH, xp):
            txt = (el.get_attribute('aria-label') or '') + (el.get_attribute('title') or '') + \
                  (el.get_attribute('class') or '')
            if el.is_displayed() and not re.search(r'last|ultim|últim|first|prim|prev|anter', txt, re.I):
                botao = el
                break
    if botao is None:
        return False
    clicar_seguro(driver, botao)
    try:
        WebDriverWait(driver, 10).until(
            lambda d: [i['nome'] for i in ler_pagina(d)] not in ([], nomes_antes))
        return True
    except Exception:
        return False


# ---------------------------------------------------------------- principal
def busca_e_download():
    print(f'comecando | modo={modo} | data_corte={data_corte} | limite={limite}')

    preparar_pastas()

    baixados = carregar_lista(ARQUIVO_BAIXADOS)
    alertados = carregar_lista(ARQUIVO_ALERTADOS)

    options = webdriver.ChromeOptions()
    if headless:
        options.add_argument('--headless=new')
    options.add_argument('--window-size=1920,1080')
    options.add_experimental_option('prefs', {
        'download.default_directory': PASTA_DOWNLOAD,
        'download.prompt_for_download': False,
        'download.directory_upgrade': True,
        'profile.default_content_setting_values.automatic_downloads': 1,
    })

    driver = webdriver.Chrome(service=Service(chromedriver_path), options=options)

    try:
        driver.get(url)
        print('no site')

        # --- login
        campo_usuario = esperar(driver, "//form//input[@type='text' or not(@type)]")
        campo_usuario.send_keys(usuario)
        campo_senha = esperar(driver, "//form//input[@type='password']")
        campo_senha.send_keys(senha)
        campo_senha.send_keys(Keys.ENTER)
        print('login enviado')
        time.sleep(5)

        # --- tela de downloads direto pela URL
        driver.get(url)
        time.sleep(4)

        # --- raiz "/" -> EASYCOB -> input
        if not existe_visivel(driver, 'EASYCOB', timeout=5):
            clicar_item(driver, '/', exato=True)
            time.sleep(3)
        clicar_item(driver, 'EASYCOB')
        time.sleep(3)
        clicar_item(driver, 'input')
        time.sleep(3)

        WebDriverWait(driver, 30).until(lambda d: len(ler_pagina(d)) > 0)

        # --- percorre as paginas
        pagina = 1
        total = 0
        while True:
            itens = ler_pagina(driver)
            nomes_pagina = [i['nome'] for i in itens]

            novos = [i for i in itens if i['nome'] not in baixados]
            if modo != 'registrar' and data_corte:
                novos = [i for i in novos if i['data'] is None or i['data'] >= data_corte]

            # --- conferencia do codigo/tipo (nao vale para o baseline 'registrar')
            if modo != 'registrar':
                validos, problemas = [], []
                for i in novos:
                    motivo = validar_nome(i['nome'])
                    if motivo:
                        problemas.append((i['nome'], motivo))
                    else:
                        validos.append(i)
                novos = validos

                if problemas:
                    if modo == 'simular':
                        for n, m in problemas:
                            print(f'   [simulacao] CODIGO ERRADO: {n} -> {m}')
                    else:
                        a_alertar = [(n, m) for n, m in problemas if n not in alertados]
                        if a_alertar and email_codigo_errado(a_alertar):
                            for n, _ in a_alertar:
                                alertados.add(n)
                                gravar_linha(ARQUIVO_ALERTADOS, n)

            if limite:
                novos = novos[:max(limite - total, 0)]

            print(f'pagina {pagina}: {len(itens)} arquivos, {len(novos)} para processar')

            if novos:
                nomes = [i['nome'] for i in novos]

                if modo == 'simular':
                    for i in novos:
                        tipo = tipo_do_arquivo(i['nome'])
                        aviso = '  <- AVISARIA CAMPANHA POR E-MAIL' if tipo == PASTA_CAMPANHA else ''
                        print('   [simulacao]', i['nome'], i['data'], '->', tipo, aviso)

                elif modo == 'registrar':
                    for n in nomes:
                        registrar_baixado(n, baixados)
                    print(f'   {len(nomes)} registrados como vistos (sem baixar)')

                else:  # baixar (zip -> gz -> txt na pasta do tipo)
                    antes = listar_download()

                    for n in nomes:
                        definir_marcacao(driver, n, True)
                    time.sleep(1)

                    botao = WebDriverWait(driver, 15).until(lambda d: achar_botao_zip(d) or False)
                    clicar_seguro(driver, botao)
                    print('   clicou em: Fazer download dos arquivos como .zip')

                    zips = esperar_novos_zips(antes)
                    if not zips:
                        print('   NENHUM ZIP CHEGOU na pasta. Conteudo:', os.listdir(PASTA_DOWNLOAD))
                        salvar_debug(driver, 'sem_zip')
                        raise RuntimeError('download do zip nao chegou (veja sem_zip.png/html)')

                    extraidos = []
                    for z in zips:
                        extraidos += extrair_zip(z)

                    prontos = []
                    for n in nomes:
                        if n not in extraidos:
                            continue
                        pasta_tipo = os.path.join(PASTA_UNIFICADOS, tipo_do_arquivo(n))
                        if n.lower().endswith('.gz'):
                            if descompactar_gz(n, pasta_tipo):
                                prontos.append(n)
                        else:
                            shutil.copy2(os.path.join(PASTA_EXTRAIDOS, n),
                                         os.path.join(pasta_tipo, n))
                            prontos.append(n)

                    for n in prontos:
                        registrar_baixado(n, baixados)
                    faltaram = [n for n in nomes if n not in prontos]
                    print(f'   concluidos: {len(prontos)} | com problema: {len(faltaram)}')
                    if faltaram:
                        print('   ATENCAO, nao concluidos:', faltaram)
                        print('   o zip continha:', extraidos)

                    for n in nomes:
                        try:
                            definir_marcacao(driver, n, False)
                        except Exception:
                            pass

                total += len(novos)

            if limite and total >= limite:
                print('limite atingido')
                break

            if not ir_proxima_pagina(driver, pagina, nomes_pagina):
                print('fim da lista (ou nao consegui avancar de pagina)')
                break
            pagina += 1
            time.sleep(2)

        # --- tratamento das remessas e aviso de campanha
        if modo == 'baixar':
            tratar_remessas()
            avisar_campanhas()

        print(f'FIM | modo={modo} | total processado={total}')
        salvar_debug(driver, 'fim')

    except Exception:
        salvar_debug(driver)
        raise
    finally:
        driver.quit()


if __name__ == '__main__':
    if modo == 'tratar':
        # so trata o que ja esta em unificados/remessa, sem abrir o Chrome
        print('modo=tratar (sem navegador)')
        preparar_pastas()
        tratar_remessas()
    else:
        busca_e_download()
import os
import re
import time
import shutil
import zipfile
from datetime import datetime
from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
import gzip

# ---------------------------------------------------------------- caminhos
PASTA_BASE = os.path.dirname(os.path.abspath(__file__))
ARQUIVO_CONFIG = os.path.join(PASTA_BASE, 'config.txt')
ARQUIVO_BAIXADOS = os.path.join(PASTA_BASE, 'teste.txt')
PASTA_DOWNLOAD = os.path.join(PASTA_BASE, 'teste', 'download')
PASTA_ZIPS = os.path.join(PASTA_BASE, 'teste', 'zips')
PASTA_EXTRAIDOS = os.path.join(PASTA_BASE, 'teste', 'extraidos')
PASTA_UNIFICADOS = os.path.join(PASTA_BASE, 'teste', 'unificados')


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
modo = config.get('modo', 'simular').lower()          # simular | registrar | baixar
limite = int(config.get('limite', '0') or 0)           # 0 = sem limite
data_corte = None
if config.get('data_corte'):
    data_corte = datetime.strptime(config['data_corte'], '%Y-%m-%d')

if modo not in ('simular', 'registrar', 'baixar'):
    raise SystemExit(f"modo invalido: {modo} (use simular, registrar ou baixar)")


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


# ---------------------------------------------------------------- controle de baixados
def carregar_baixados():
    if os.path.exists(ARQUIVO_BAIXADOS):
        with open(ARQUIVO_BAIXADOS, 'r', encoding='utf-8') as f:
            return set(l.strip() for l in f if l.strip())
    return set()


def registrar_baixado(nome, baixados):
    baixados.add(nome)
    with open(ARQUIVO_BAIXADOS, 'a', encoding='utf-8') as f:
        f.write(nome + '\n')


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
    """Espera aparecer um .zip novo na pasta e terminar o download (.crdownload some)."""
    fim = time.time() + timeout
    while time.time() < fim:
        atual = listar_download()
        pendente = any(a.endswith(('.crdownload', '.tmp')) for a in atual)
        zips = [n for n in (atual - antes) if n.lower().endswith('.zip')]
        if zips and not pendente:
            time.sleep(1)   # garante que o arquivo foi liberado pelo Chrome
            return zips
        time.sleep(1)
    return []


def extrair_zip(nome_zip):
    """Extrai o zip para PASTA_EXTRAIDOS, move o zip para PASTA_ZIPS.
    Retorna a lista de nomes de arquivos que estavam dentro."""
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

def descompactar_gz(nome_gz):
    """Descompacta PASTA_EXTRAIDOS/<nome>.gz para PASTA_UNIFICADOS/<nome sem .gz>.
    Retorna o nome do arquivo gerado, ou None se falhar."""
    origem = os.path.join(PASTA_EXTRAIDOS, nome_gz)
    nome_saida = nome_gz[:-3]                      # tira o ".gz"
    destino = os.path.join(PASTA_UNIFICADOS, nome_saida)
    try:
        with gzip.open(origem, 'rb') as f_in, open(destino, 'wb') as f_out:
            shutil.copyfileobj(f_in, f_out)
        print(f'   descompactado: {nome_gz} -> {nome_saida}')
        return nome_saida
    except Exception as e:
        print(f'   ERRO ao descompactar {nome_gz}: {e}')
        if os.path.exists(destino):
            os.remove(destino)                     # nao deixa arquivo pela metade
        return None

# ---------------------------------------------------------------- paginação
def ir_proxima_pagina(driver, pagina_atual, nomes_antes):
    """Tenta ir para a próxima página. Retorna False se não conseguiu (fim da lista)."""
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

    for p in (PASTA_DOWNLOAD, PASTA_ZIPS, PASTA_EXTRAIDOS, PASTA_UNIFICADOS):
        os.makedirs(p, exist_ok=True)
    baixados = carregar_baixados()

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
            if limite:
                novos = novos[:max(limite - total, 0)]

            print(f'pagina {pagina}: {len(itens)} arquivos, {len(novos)} para processar')

            if novos:
                nomes = [i['nome'] for i in novos]

                if modo == 'simular':
                    for i in novos:
                        print('   [simulacao]', i['nome'], i['data'])

                elif modo == 'registrar':
                    for n in nomes:
                        registrar_baixado(n, baixados)
                    print(f'   {len(nomes)} registrados como vistos (sem baixar)')

                else:  # baixar (como .zip + extrair)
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

                    # segunda camada: .gz -> .txt em unificados
                    prontos = []                   # nomes (da lista do site) 100% processados
                    for n in nomes:
                        if n not in extraidos:
                            continue
                        if n.lower().endswith('.gz'):
                            if descompactar_gz(n):
                                prontos.append(n)
                        else:
                            # nao e .gz (ex.: .TXT puro): so copia para unificados
                            shutil.copy2(os.path.join(PASTA_EXTRAIDOS, n),
                                         os.path.join(PASTA_UNIFICADOS, n))
                            prontos.append(n)

                    for n in prontos:
                        registrar_baixado(n, baixados)
                    faltaram = [n for n in nomes if n not in prontos]
                    print(f'   concluidos: {len(prontos)} | com problema: {len(faltaram)}')
                    if faltaram:
                        print('   ATENCAO, nao concluidos:', faltaram)
                        print('   o zip continha:', extraidos)

                    # desmarca para a selecao nao "vazar" para a proxima pagina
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

        print(f'FIM | modo={modo} | total processado={total}')
        salvar_debug(driver, 'fim')

    except Exception:
        salvar_debug(driver)
        raise
    finally:
        driver.quit()


if __name__ == '__main__':
    busca_e_download()
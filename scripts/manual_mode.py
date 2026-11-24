import os
import re
import shutil
import time

from selenium.common.exceptions import (
    TimeoutException,
    ElementClickInterceptedException,
    WebDriverException,
)

from selenium_navigation import searching_monitored

URL_PESSOA = "https://se.synergye.com.br/index.php?r=pessoa"

_MAX_TENTATIVAS = 3
_ESPERA_RETRY = 5

# Separador entre as partes do nome do arquivo: " - " (também aceita – e —)
_RE_SEPARADOR = re.compile(r"\s+[-–—]\s+")

# Data no formato 16.11.2026 / 16-11-2026 / 16/11/26
_RE_DATA = re.compile(r"^\d{1,2}[./\-]\d{1,2}[./\-]\d{2,4}$")


# ─────────────────────────────────────────────────────────────
# Extração do nome pelo nome do arquivo
# Padrão: TIPO DO DOCUMENTO - NOME DO MONITORADO - DATA.pdf
# ─────────────────────────────────────────────────────────────

def extract_name_from_filename(filename: str) -> str | None:
    base = os.path.splitext(os.path.basename(filename))[0]
    base = re.sub(r"\s+", " ", base).strip()

    partes = [p.strip() for p in _RE_SEPARADOR.split(base) if p.strip()]

    if len(partes) >= 3:
        nome = partes[1]
    elif len(partes) == 2:
        # "TIPO - NOME"  (se a 2ª parte for data, o nome é a 1ª)
        nome = partes[0] if _RE_DATA.match(partes[1]) else partes[1]
    else:
        return None

    nome = re.sub(r"\s+", " ", nome).strip().upper()
    return nome or None


# ─────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────

def _say(msg_queue, text):
    # Na GUI o stdout já é redirecionado, então só enfileira; no CMD só imprime
    if msg_queue is not None:
        msg_queue.put(("log", text))
    else:
        print(text)


def _find_folder(cleaned_name, base_dir, normalize_fn, match_name_fn):
    """Percorre o BD do ano mais recente para o mais antigo (2026 -> 2019)."""
    for root, dirs, _ in os.walk(base_dir):
        dirs.sort(reverse=True)
        for folder in dirs:
            if match_name_fn(cleaned_name, folder):
                return os.path.join(root, folder)
    return None


def _safe_move(src, dest_dir):
    filename = os.path.basename(src)
    dest_path = os.path.join(dest_dir, filename)
    if os.path.exists(dest_path):
        base, ext = os.path.splitext(filename)
        c = 1
        while os.path.exists(dest_path):
            dest_path = os.path.join(dest_dir, f"{base}_{c}{ext}")
            c += 1
    shutil.move(src, dest_path)
    return dest_path


# ─────────────────────────────────────────────────────────────
# Retry do Chronos
# ─────────────────────────────────────────────────────────────

def chronos_with_retry(driver, wait, cleaned_name, final_name,
                       destination_path, logger, msg_queue=None):
    retentaveis = (
        TimeoutException,
        ElementClickInterceptedException,
        WebDriverException,
    )

    for tentativa in range(1, _MAX_TENTATIVAS + 1):
        try:
            logger.debug(f"Chronos tentativa {tentativa}/{_MAX_TENTATIVAS}: {final_name}")
            searching_monitored(driver, wait, cleaned_name, final_name,
                                destination_path, msg_queue=msg_queue)
            logger.info(f"Chronos OK: {final_name}")
            return True

        except retentaveis as e:
            logger.warning(f"Chronos falha temporária (tentativa {tentativa}): {e}")
            if tentativa < _MAX_TENTATIVAS:
                _say(msg_queue, f"  ↻  Tentativa {tentativa} falhou, aguardando {_ESPERA_RETRY}s...")
                time.sleep(_ESPERA_RETRY)
                try:
                    driver.get(URL_PESSOA)
                    time.sleep(2)
                except Exception:
                    pass
            else:
                logger.error(f"Chronos esgotado: {final_name} | {e}")
                _say(msg_queue, f"  ✗  Chronos falhou após {_MAX_TENTATIVAS} tentativas.")
                return False

        except Exception as e:
            logger.error(f"Chronos erro inesperado: {e}")
            _say(msg_queue, f"  ✗  Erro inesperado no Chronos: {e}")
            return False

    return False


# ─────────────────────────────────────────────────────────────
# Processamento de um arquivo
# ─────────────────────────────────────────────────────────────

def process_manual_file(pdf_path, driver, wait, base_bd_dir,
                        normalize_fn, match_name_fn, fila, logger, msg_queue=None):
    filename = os.path.basename(pdf_path)

    _say(msg_queue, "─" * 44)
    _say(msg_queue, f"  Arquivo : {filename}")

    if filename in fila["pendentes"]:
        fila["pendentes"].remove(filename)
    fila["processando"].append(filename)

    try:
        name = extract_name_from_filename(filename)
        if not name:
            raise ValueError("Nome fora do padrão 'TIPO - NOME - DATA.pdf'.")

        logger.info(f"Arquivo: {filename} | Nome: {name}")
        _say(msg_queue, f"  Nome    : {name}")

        cleaned_name = re.sub(r'[\\/*?:"<>|]', "", name)

        folder = _find_folder(cleaned_name, base_bd_dir, normalize_fn, match_name_fn)
        if not folder:
            raise FileNotFoundError(f"Pasta de '{cleaned_name}' não encontrada no BD.")

        logger.info(f"Pasta encontrada: {folder}")
        _say(msg_queue, f"  Pasta   : {folder}")

        dest = _safe_move(pdf_path, folder)
        final_name = os.path.basename(dest)
        logger.info(f"Movido: {dest}")
        _say(msg_queue, f"  Movido  : {dest}")

        logger.info(f"Enviando para Chronos: {final_name}")
        ok = chronos_with_retry(driver, wait, cleaned_name, final_name, dest,
                                logger, msg_queue=msg_queue)

        if not ok:
            raise RuntimeError("Chronos falhou após todas as tentativas.")

        logger.info(f"Concluído: {filename}")
        fila["processando"].remove(filename)
        fila["concluidos"].append(filename)

    except Exception as e:
        logger.error(f"Erro em '{filename}': {e}")
        _say(msg_queue, f"  ERRO    : {e}")
        if filename in fila["processando"]:
            fila["processando"].remove(filename)
        fila["erros"].append(filename)
        try:
            driver.get(URL_PESSOA)
        except Exception:
            pass


# ─────────────────────────────────────────────────────────────
# Loop principal do MODO MANUAL
# ─────────────────────────────────────────────────────────────

def run_manual_mode(driver, wait, manual_dir, base_bd_dir,
                    normalize_fn, match_name_fn, logger, msg_queue=None):
    pdf_files = sorted(f for f in os.listdir(manual_dir) if f.lower().endswith(".pdf"))

    if not pdf_files:
        _say(msg_queue, "  Nenhum arquivo PDF encontrado na pasta MANUAL.")
        logger.info("MANUAL: pasta vazia.")
        return {"pendentes": [], "processando": [], "concluidos": [], "erros": []}

    fila = {"pendentes": list(pdf_files), "processando": [], "concluidos": [], "erros": []}
    _say(msg_queue, f"  {len(pdf_files)} arquivo(s) na fila.")
    logger.info(f"MANUAL: {len(pdf_files)} arquivo(s) na fila.")

    for filename in pdf_files:
        process_manual_file(
            pdf_path=os.path.join(manual_dir, filename),
            driver=driver, wait=wait,
            base_bd_dir=base_bd_dir,
            normalize_fn=normalize_fn, match_name_fn=match_name_fn,
            fila=fila, logger=logger, msg_queue=msg_queue,
        )

    return fila
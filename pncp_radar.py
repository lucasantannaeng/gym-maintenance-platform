#!/usr/bin/env python3
"""
PNCP & Compras Públicas Radar - Engenharia Mecânica, Laudos e Climatização v2.0
Author: Luca Rodrigues / Antigravity
Queries the official PNCP (Portal Nacional de Contratações Públicas) API deterministically,
filtering by UF (default: RJ), paginating up to 3 pages per modality, and reporting API errors explicitly.
"""

import argparse
import datetime
import json
import ssl
import sys
import time
import unicodedata
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    import certifi
except ImportError:
    certifi = None

if sys.platform == "win32":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

KEYWORDS = [
    "laudo", "nr-12", "nr12", "pmoc", "climatizacao",
    "ar condicionado", "carga termica", "inspecao mecanica",
    "pericia", "manutencao mecanica", "engenharia mecanica",
    "spda", "fotovoltaica", "energia solar", "chiller", "elevador",
]

EXCLUDE_KEYWORDS = [
    "junta medica", "pericia medica", "laudo medico", "exame medico",
    "odontolog", "veterinar", "psicolog", "fisioterap", "enfermag",
    "laboratorial", "medicamento", "pcmso", "exame admissional",
    "saude ocupacional", "medico do trabalho", "clinica medica",
    "radiolog", "tomograf", "ultrasson", "anatomopatolog", "biopsia",
]


AMBIGUOUS_KEYWORDS = {"laudo", "pericia"}


def is_engineering_opportunity(objeto_norm: str) -> List[str]:
    """Retorna keywords casadas, preservando engenharia/HVAC nuclear mesmo em clinicas/hospitais."""
    matched = [kw for kw in KEYWORDS if kw in objeto_norm]
    if not matched:
        return []
    if any(ex in objeto_norm for ex in EXCLUDE_KEYWORDS):
        if not any(kw not in AMBIGUOUS_KEYWORDS for kw in matched):
            return []
    return matched


def is_deadline_expired(data_encerramento: str, today: Optional[datetime.date] = None) -> bool:
    """Retorna True se dataEncerramentoProposta (YYYY-MM-DD...) for anterior a hoje."""
    if not data_encerramento:
        return False
    ref = today or datetime.date.today()
    try:
        dt = datetime.date.fromisoformat(data_encerramento[:10])
        return dt < ref
    except ValueError:
        return False


def normalize_text(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text or "")
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch)).lower()


def _fetch_page_json(
    url: str,
    timeout: float,
    ctx: ssl.SSLContext,
    retries: int = 2,
    opener: Callable[..., Any] = urllib.request.urlopen,
    sleep_fn: Callable[[float], None] = time.sleep,
    deadline: Optional[float] = None,
    monotonic_fn: Callable[[], float] = time.monotonic,
) -> Optional[Dict[str, Any]]:
    """Fetch and parse a PNCP JSON page with bounded retry and global deadline."""
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AntigravityRadar/2.0",
            "Accept": "application/json",
        },
    )
    last_exc: Optional[Exception] = None
    for attempt in range(1, max(1, retries) + 1):
        if deadline is not None:
            remaining = deadline - monotonic_fn()
            if remaining <= 1.0:
                if last_exc:
                    raise last_exc
                raise TimeoutError("Global time budget exceeded")
            attempt_timeout = min(float(timeout), remaining)
        else:
            attempt_timeout = float(timeout)
        try:
            with opener(req, timeout=attempt_timeout, context=ctx) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                if not raw.strip():
                    return None
                return json.loads(raw)
        except urllib.error.HTTPError as exc:
            last_exc = exc
            if exc.code not in (429, 500, 502, 503, 504) or attempt >= retries:
                raise
        except (TimeoutError, urllib.error.URLError, OSError) as exc:
            last_exc = exc
            if attempt >= retries:
                raise
        backoff = 1.5 * attempt
        if deadline is not None and (deadline - monotonic_fn()) <= backoff + 1.0:
            raise last_exc
        sleep_fn(backoff)
    if last_exc:
        raise last_exc
    return None


def fetch_pncp_opportunities(
    days: int = 7,
    uf: str = "RJ",
    max_pages: int = 3,
    timeout: int = 60,
    retries: int = 2,
    opener: Callable[..., Any] = urllib.request.urlopen,
    sleep_fn: Callable[[float], None] = time.sleep,
    max_total_seconds: Optional[float] = 200.0,
    monotonic_fn: Callable[[], float] = time.monotonic,
    workers: int = 1,
    today: Optional[datetime.date] = None,
) -> Tuple[List[Dict[str, Any]], List[str], int]:
    ref_today = today or datetime.date.today()
    start_date = (ref_today - datetime.timedelta(days=days)).strftime("%Y%m%d")
    end_date = ref_today.strftime("%Y%m%d")

    results: List[Dict[str, Any]] = []
    errors: List[str] = []
    seen_ids = set()
    scanned_total = 0
    cafile = certifi.where() if certifi is not None else None
    ctx = ssl.create_default_context(cafile=cafile)
    deadline = (monotonic_fn() + max_total_seconds) if max_total_seconds is not None else None
    uf_param = f"&uf={uf}" if uf else ""

    def _fetch_modality_page(
        modality: int, page: int
    ) -> Tuple[int, Optional[Dict[str, Any]], Optional[str]]:
        url = (
            f"https://pncp.gov.br/api/consulta/v1/contratacoes/publicacao?"
            f"dataInicial={start_date}&dataFinal={end_date}&codigoModalidadeContratacao={modality}"
            f"{uf_param}&pagina={page}&tamanhoPagina=50"
        )
        try:
            data = _fetch_page_json(
                url,
                timeout=timeout,
                ctx=ctx,
                retries=retries,
                opener=opener,
                sleep_fn=sleep_fn,
                deadline=deadline,
                monotonic_fn=monotonic_fn,
            )
            return modality, data, None
        except Exception as exc:
            return modality, None, f"mod={modality} p={page}: {exc}"

    active_modalities = [8, 6]
    budget_exhausted = False
    for page in range(1, max_pages + 1):
        if not active_modalities or budget_exhausted:
            break

        if workers > 1 and len(active_modalities) > 1:
            if deadline is not None and (deadline - monotonic_fn()) <= 1.0:
                errors.append(
                    f"mod={active_modalities[0]} p={page}: limite global de {int(max_total_seconds)}s atingido"
                )
                break
            with ThreadPoolExecutor(max_workers=min(workers, len(active_modalities))) as pool:
                page_outcomes = list(
                    pool.map(lambda mod: _fetch_modality_page(mod, page), list(active_modalities))
                )
        else:
            page_outcomes = []
            for modality in list(active_modalities):
                if deadline is not None and (deadline - monotonic_fn()) <= 1.0:
                    errors.append(
                        f"mod={modality} p={page}: limite global de {int(max_total_seconds)}s atingido"
                    )
                    budget_exhausted = True
                    break
                page_outcomes.append(_fetch_modality_page(modality, page))

        for modality, data, err_msg in page_outcomes:
            if err_msg is not None:
                errors.append(err_msg)
                if modality in active_modalities:
                    active_modalities.remove(modality)
                if deadline is not None and (deadline - monotonic_fn()) <= 1.0:
                    budget_exhausted = True
                continue
            if data is None:
                if modality in active_modalities:
                    active_modalities.remove(modality)
                continue
            items = data.get("data") or []
            scanned_total += len(items)
            if not items:
                if modality in active_modalities:
                    active_modalities.remove(modality)
                continue
            for item in items:
                numero_controle = item.get("numeroControlePNCP")
                if not numero_controle or numero_controle in seen_ids:
                    continue
                objeto_norm = normalize_text(item.get("objetoCompra") or "")
                matched_kw = is_engineering_opportunity(objeto_norm)
                if not matched_kw:
                    continue
                raw_encerramento = item.get("dataEncerramentoProposta") or ""
                if is_deadline_expired(raw_encerramento, ref_today):
                    continue

                orgao = (item.get("orgaoEntidade") or {}).get("razaoSocial") or "Órgão Público"
                item_uf = (item.get("unidadeOrgao") or {}).get("ufSigla") or uf or "BR"
                municipio = (item.get("unidadeOrgao") or {}).get("municipioNome") or ""
                valor_estimado = item.get("valorTotalEstimado")
                valor_str = f"R$ {valor_estimado:,.2f}" if valor_estimado else "Sob consulta / Dispensa"
                data_fim = item.get("dataEncerramentoProposta") or item.get("dataPublicacaoPncp") or ""
                link_pncp = f"https://pncp.gov.br/app/editais/{numero_controle.replace('/', '%2F')}"

                seen_ids.add(numero_controle)
                results.append({
                    "id": numero_controle,
                    "orgao": orgao,
                    "objeto": (item.get("objetoCompra") or "").strip(),
                    "localidade": f"{municipio}/{item_uf}" if municipio else item_uf,
                    "valor": valor_str,
                    "prazo": data_fim[:10] if data_fim else "Aberto",
                    "link": link_pncp,
                    "keywords": matched_kw,
                })
            total_pages = int(data.get("totalPaginas") or 1)
            if page >= total_pages and modality in active_modalities:
                active_modalities.remove(modality)

    return results, errors, scanned_total


def main() -> int:
    parser = argparse.ArgumentParser(description="Radar PNCP de Editais de Engenharia Mecânica")
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--uf", type=str, default="RJ")
    parser.add_argument("--max-pages", type=int, default=3)
    parser.add_argument("--timeout", type=int, default=60)
    parser.add_argument("--retries", type=int, default=2)
    parser.add_argument("--budget", type=float, default=200.0)
    parser.add_argument("--workers", type=int, default=2)
    args = parser.parse_args()

    opportunities, errors, scanned_total = fetch_pncp_opportunities(
        days=args.days,
        uf=args.uf,
        max_pages=args.max_pages,
        timeout=args.timeout,
        retries=args.retries,
        max_total_seconds=args.budget,
        workers=args.workers,
    )

    if scanned_total == 0 and errors:
        err_summary = " | ".join(errors)[:220]
        print(
            f"⚠️ *Radar de Licitações PNCP ({args.uf}) — API Indisponível/Timeout*\n\n"
            f"• *Erro:* `{err_summary}`\n"
            "• *Ação:* Nenhuma varredura pôde ser concluída neste ciclo (sem falsos positivos)."
        )
        return 1

    if not opportunities:
        warn = f" | ⚠️ {len(errors)} falha(s) parcial(is)" if errors else ""
        print(
            f"💼 *Radar de Licitações PNCP ({args.uf} · últimos {args.days}d)* ✅\n\n"
            f"• *Editais analisados:* `{scanned_total}`{warn}\n"
            "• *Resultado:* Nenhum novo edital aderente a laudo/PMOC/NR-12/SPDA/solar encontrado."
        )
        return 0

    print(f"💼 *Radar de Licitações & Oportunidades PNCP — {args.uf} ({len(opportunities)} de {scanned_total} editais)*\n")
    for idx, op in enumerate(opportunities[:8], 1):
        obj_short = (op["objeto"][:100] + "...") if len(op["objeto"]) > 100 else op["objeto"]
        obj_clean = obj_short.replace("\n", " ").strip()
        orgao_clean = op["orgao"][:48].strip()
        kws = ", ".join(op["keywords"][:3])
        print(f"{idx}. 🏛️ *{orgao_clean}* ({op['localidade']})")
        print(f"   • *Objeto:* {obj_clean}")
        print(f"   • *Valor:* {op['valor']} | *Prazo:* {op['prazo']} | *Tags:* `{kws}`")
        print(f"   • 🔗 [Acessar Edital no PNCP]({op['link']})\n")
    if errors:
        print(f"⚠️ *Avisos parciais:* `{errors[0][:160]}`")
    return 0


if __name__ == "__main__":
    sys.exit(main())

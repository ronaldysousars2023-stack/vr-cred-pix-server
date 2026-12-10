"""Cliente da API Direct Data (apiv3.directd.com.br) + mapeamento para o
relatorio VR CRED.

Contrato verificado no painel da Direct Data em 2026-12-09:
- Base: https://apiv3.directd.com.br. Tudo GET, sem corpo; parametros
  na query string.
- Autenticacao: token da conta como query param TOKEN. NAO ha header
  Authorization.
- Resposta: objeto metaDados + objeto retorno especifico por produto.
- Status: 200 ok, 201/202 assincrono, 400 invalida, 401 nao autenticado,
  403 saldo insuficiente, 404 nao encontrado, 408 timeout, 500 falha,
  503 manutencao. A cobranca ocorre por consulta com resultado Sucesso,
  Sucesso com Ressalvas ou Documento nao encontrado.

SEGURANCA: o token NUNCA fica neste arquivo. Ele vem de
os.environ["DIRECTD_TOKEN"] e nunca e registrado em log, nem
payloads completos. So sao registrados: nomes dos produtos, status
HTTP e custo total.

Flag: DIRECTD_ENABLED (env, padrao desligado). Com ela desligada, o
servidor NAO chama a Direct Data e o site continua servindo dados
simulados COM os rotulos "simulado/educacional".
"""
import json
import os
import urllib.error
import urllib.parse
import urllib.request

BASE_URL = "https://apiv3.directd.com.br"

# Produto: (chave, endpoint, preco_R$, param_doc, obrigatorio, endpoint_verificado)
# param_doc: "CPF" | "CNPJ" | "DOC" (CPF p/ 11 digitos, CNPJ p/ 14 digitos)
PF_PRODUCTS = [
    ("cadastro_pf", "/api/CadastroPessoaFisica", 0.16, "CPF", True, True),
    ("score", "/api/Score", 1.98, "DOC", True, True),
    ("scr", "/api/SCRBacenDetalhada", 4.90, "DOC", True, True),
    ("protestos", "/api/ProtestosBasica", 2.95, "DOC", True, True),
    ("processos", "/api/ProcessosJudiciaisSimplificada", 1.50, "DOC", True, True),
    ("pep", "/api/PessoaExpostaPoliticamente", 0.36, "CPF", True, True),
    ("dossie_quod", "/api/DossieCreditoCompleto", 6.99, "DOC", True, True),
]

PJ_PRODUCTS = [
    ("cadastro_pj", "/api/CadastroPessoaJuridicaPlus", 0.36, "CNPJ", True, True),
    ("qsa", "/api/ReceitaPJParticipacaoSocietaria", 2.80, "CNPJ", True, True),
    ("beneficiario", "/api/BeneficiarioFinal", 1.44, "DOC", True, True),
    ("score", "/api/Score", 1.98, "DOC", True, True),
    ("scr", "/api/SCRBacenDetalhada", 4.90, "DOC", True, True),
    ("protestos", "/api/ProtestosBasica", 2.95, "DOC", True, True),
    ("processos", "/api/ProcessosJudiciaisSimplificada", 1.50, "DOC", True, True),
    # Endpoint NAO verificado em docs publicas nem no painel (o painel
    # mostra o preco R$ 1,30 mas bloqueia o teste sem saldo). Melhor
    # esforco: se falhar (ex.: 404), a consulta continua sem ele.
    ("transparencia_pj", "/api/PortalTransparenciaIndicadoresPessoaJuridica",
     1.30, "CNPJ", False, False),
    ("dossie_quod", "/api/DossieCreditoCompleto", 6.99, "DOC", True, True),
]

# Protestos: a Basica (R$ 2,95) e o padrao nas duas listas desde
# 2026-12-09, por decisao do Ronaldy: ela retorna quantidade + valor
# total + lista de titulos, enquanto a Resumida (R$ 1,51) nao retorna
# valores e deixava protestoValor em 0 no relatorio.

PRODUCTS_BY_TYPE = {"PF": PF_PRODUCTS, "PJ": PJ_PRODUCTS}

# Faixas de score -> rating, IGUAIS as do site (SCORE_RANGES em
# vr-cred-rating-bancario-pj.html). O rating sai do score + classe de
# risco do SCR; nao existe produto de rating separado na Direct Data.
SCORE_RANGES = [
    ("AAA", 952, 998),
    ("AA", 882, 951),
    ("A", 802, 881),
    ("BBB", 702, 801),
    ("BB", 602, 701),
    ("B", 502, 601),
    ("C", 352, 501),
    ("C-", 0, 351),
]

# Tabela de rating, IGUAL a RATINGS do site (mesmos textos do PDF).
RATINGS = {
    "AAA": {"g": "AAA", "comp": [2, 5], "risco": "risco mínimo",
            "endiv": "Muito Baixo", "classe": "Excelente",
            "dec": "Aprovação recomendada", "pill": "Operável"},
    "AA": {"g": "AA", "comp": [4, 8], "risco": "risco muito baixo",
           "endiv": "Muito Baixo", "classe": "Muito Boa",
           "dec": "Aprovação recomendada", "pill": "Operável"},
    "A": {"g": "A", "comp": [6, 12], "risco": "risco baixo",
          "endiv": "Baixo", "classe": "Boa",
          "dec": "Aprovação recomendada", "pill": "Operável"},
    "BBB": {"g": "BBB", "comp": [7, 16], "risco": "risco moderado",
            "endiv": "Baixo", "classe": "Boa",
            "dec": "Aprovação recomendada", "pill": "Operável"},
    "BB": {"g": "BB", "comp": [15, 24], "risco": "risco elevado",
           "endiv": "Moderado", "classe": "Regular",
           "dec": "Aprovação com cautela", "pill": "Operável com ressalvas"},
    "B": {"g": "B", "comp": [22, 32], "risco": "risco alto",
          "endiv": "Alto", "classe": "Fraca",
          "dec": "Análise manual recomendada", "pill": "Ressalvas"},
    "C": {"g": "C", "comp": [30, 42], "risco": "risco muito alto",
          "endiv": "Muito Alto", "classe": "Crítica",
          "dec": "Não recomendado no automático", "pill": "Não operável"},
    "C-": {"g": "C-", "comp": [38, 55], "risco": "risco crítico",
           "endiv": "Muito Alto", "classe": "Crítica",
           "dec": "Não recomendado no automático", "pill": "Não operável"},
}


class DirectDError(Exception):
    """Erro ao chamar a Direct Data. `status` e o HTTP, `detail` e curto
    e nunca contem token nem payload."""


def is_enabled():
    return os.environ.get("DIRECTD_ENABLED", "").strip().lower() in (
        "1", "true", "yes", "on")


def get_token():
    token = os.environ.get("DIRECTD_TOKEN", "").strip()
    if not token:
        raise DirectDError("DIRECTD_TOKEN nao configurado")
    return token


def doc_type(documento):
    """11 digitos -> PF (CPF); 14 digitos -> PJ (CNPJ)."""
    digits = "".join(ch for ch in str(documento) if ch.isdigit())
    if len(digits) == 11:
        return "PF"
    if len(digits) == 14:
        return "PJ"
    raise DirectDError("documento invalido: informe CPF (11) ou CNPJ (14)")


def products_for(documento):
    return PRODUCTS_BY_TYPE[doc_type(documento)]


def total_cost(documento):
    return round(sum(p[2] for p in products_for(documento)), 2)


def _param_name(kind, documento):
    if kind == "DOC":
        return "CPF" if len(documento) == 11 else "CNPJ"
    return kind


def directd_get(endpoint, documento, token, timeout=30):
    """Uma chamada GET a apiv3.directd.com.br. Retorna o JSON decodificado
    (metaDados + retorno). Nunca registra token ou payload."""
    # O parametro de documento e CPF ou CNPJ conforme o tamanho; o
    # parametro de autenticacao e sempre TOKEN.
    params = {_param_name("DOC", documento): documento, "TOKEN": token}
    url = BASE_URL + endpoint + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, method="GET",
                                 headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        hints = {400: "requisicao invalida", 401: "token invalido",
                 403: "saldo insuficiente", 404: "nao encontrado",
                 408: "timeout", 500: "falha no provedor",
                 503: "produto em manutencao"}
        raise DirectDError("Direct Data %s: %s"
                           % (endpoint, hints.get(exc.code, "HTTP %d" % exc.code)))
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        raise DirectDError("Direct Data %s: %s"
                           % (endpoint, str(exc)[:120]))


def _num(value, default=0.0):
    """Converte numero ou string monetaria p/ float; devolve default se
    nao der para converter."""
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        cleaned = (value.replace("R$", "").replace(".", "")
                   .replace(",", ".").strip())
        try:
            return float(cleaned)
        except ValueError:
            return default
    return default


def _int(value, default=0):
    return int(_num(value, default))


def _str(value, default=""):
    if value is None:
        return default
    return str(value).strip()


def _fmt_cpf(digits):
    d = "".join(ch for ch in str(digits or "") if ch.isdigit())
    if len(d) == 11:
        return "%s.%s.%s-%s" % (d[0:3], d[3:6], d[6:9], d[9:11])
    return d


def _fmt_cnpj(digits):
    d = "".join(ch for ch in str(digits or "") if ch.isdigit())
    if len(d) == 14:
        return "%s.%s.%s/%s-%s" % (d[0:2], d[2:5], d[5:8], d[8:12], d[12:14])
    return d


def _fmt_doc(digits):
    d = "".join(ch for ch in str(digits or "") if ch.isdigit())
    return _fmt_cpf(d) if len(d) == 11 else _fmt_cnpj(d)


def _fmt_address(addr):
    if not isinstance(addr, dict):
        return _str(addr)
    parts = []
    logr = _str(addr.get("logradouro"))
    if logr:
        num = _str(addr.get("numero"))
        parts.append(logr + (", " + num if num else ""))
    for key in ("complemento", "bairro"):
        if _str(addr.get(key)):
            parts.append(_str(addr.get(key)))
    city = _str(addr.get("cidade"))
    uf = _str(addr.get("uf"))
    if city:
        parts.append(city + ("/" + uf if uf else ""))
    cep = _str(addr.get("cep"))
    if cep:
        parts.append("CEP " + cep)
    return " • ".join(parts)


def _parse_negativacoes(raw):
    """Extrai (quantidade, valor_total) de pendenciaFinanceira.negativacoes
    do Dossie QUOD. A estrutura exata so sera confirmada na primeira
    resposta real; o parser aceita lista, dicionario ou numero."""
    if raw is None:
        return 0, 0.0
    if isinstance(raw, (int, float)):
        return int(raw), 0.0
    if isinstance(raw, list):
        total = 0.0
        for item in raw:
            if isinstance(item, dict):
                for key in ("valor", "valorTotal", "valorPendencia",
                            "valorDivida", "valorNegativacao"):
                    if key in item:
                        total += _num(item.get(key))
                        break
        return len(raw), round(total, 2)
    if isinstance(raw, dict):
        qty = 0
        for key in ("quantidade", "qtd", "total", "count", "numeroRegistros"):
            if key in raw:
                qty = _int(raw.get(key))
                break
        val = 0.0
        for key in ("valor", "valorTotal", "valorPendencia", "valorDivida"):
            if key in raw:
                val = _num(raw.get(key))
                break
        if qty == 0 and isinstance(raw.get("registros"), list):
            qty = len(raw["registros"])
        return qty, round(val, 2)
    return 0, 0.0


def _grade_from_score(score):
    for grade, low, high in SCORE_RANGES:
        if low <= score <= high:
            return grade
    return "AAA" if score > 998 else "C-"


def _downgrade(grade):
    order = ["AAA", "AA", "A", "BBB", "BB", "B", "C", "C-"]
    idx = order.index(grade)
    return order[min(idx + 1, len(order) - 1)]


def _scr_high_risk(faixa_risco):
    """Heuristica v1: a faixa de risco do SCR vem como texto; valores com
    'alto' ou 'critico' derrubam um nivel no rating. Refinar quando os
    valores reais forem observados na primeira consulta real."""
    text = _str(faixa_risco).lower()
    return ("alto" in text) or ("crític" in text) or ("critic" in text)


def _money_brl(value):
    return "R$ %s" % ("{:,.2f}".format(float(value))
                      .replace(",", "X").replace(".", ",").replace("X", "."))


def _extract_year(raw):
    """Extrai o ano (4 digitos) de uma data em qualquer formato
    (DD/MM/AAAA, AAAA-MM-DD, '12/09/2025 00:00'...). Devolve '' se nao
    houver ano. Evita o bug de abertura[-4:]: quando a data vinha com
    hora ('12/09/2025 00:00'), os ultimos 4 caracteres viravam '0:00'
    e a capa mostrava 'Abertura: 0:00' (caso real 2026-12-09)."""
    import re
    match = re.search(r"(19|20)\d{2}", _str(raw))
    return match.group(0) if match else ""


def _fmt_date_br(raw):
    """Normaliza uma data da API para DD/MM/AAAA (ou MM/AAAA quando so
    vier mes/ano, ex. '03/2019'). Devolve '' se nao der para
    interpretar. Usado para o inicio de relacionamento do SCR."""
    import re
    text = _str(raw)
    if not text:
        return ""
    match = re.search(r"(\d{2})/(\d{2})/(\d{4})", text)
    if match:
        return "%s/%s/%s" % (match.group(1), match.group(2), match.group(3))
    match = re.search(r"(\d{4})-(\d{2})-(\d{2})", text)
    if match:
        return "%s/%s/%s" % (match.group(3), match.group(2), match.group(1))
    match = re.search(r"(\d{2})/(\d{4})", text)
    if match:
        return "%s/%s" % (match.group(1), match.group(2))
    return ""


def _today_str():
    from datetime import datetime
    now = datetime.now()
    return "%02d/%02d/%04d, %02d:%02d" % (now.day, now.month, now.year,
                                         now.hour, now.minute)


def run_consultation(documento, token, fetcher=None, previous=None):
    """Executa a lista de produtos do tipo do documento.

    `previous`: dict {chave: retorno} de uma tentativa anterior — os
    produtos ja consultados com sucesso NAO sao chamados de novo (evita
    cobrar duas vezes pelo mesmo produto num retry).

    Retorna dict com products {chave: {status, price, error?}},
    total_cost (soma dos produtos com sucesso), results {chave: retorno}
    e errors [chaves com falha]. Produto obrigatorio com falha derruba a
    consulta (ok=False); produto opcional com falha vira aviso e a
    consulta continua.
    """
    fetch = fetcher or directd_get
    tipo = doc_type(documento)
    produtos = products_for(documento)
    previous = previous or {}
    products_out = {}
    results = {}
    errors = []
    total = 0.0
    for key, endpoint, price, _param, required, _verified in produtos:
        if key in previous:
            products_out[key] = {"status": "ok (cache)",
                                 "price": price}
            results[key] = previous[key]
            total += price
            continue
        try:
            payload = fetch(endpoint, documento, token)
        except DirectDError as exc:
            products_out[key] = {"status": "error", "price": price,
                                 "error": str(exc)[:160]}
            errors.append(key)
            if required:
                return {"ok": False, "tipo": tipo, "products": products_out,
                        "results": results, "errors": errors,
                        "total_cost": round(total, 2)}
            continue
        retorno = payload.get("retorno") if isinstance(payload, dict) else None
        if not isinstance(retorno, dict):
            # "Documento Entidade Não Encontrada" num produto de
            # registros (SCR, protestos, processos, dossiê, PEP) não é
            # erro: significa que não há registros — o relatório sai
            # com zeros nesse bloco. A Direct Data cobra a consulta
            # mesmo assim, então o preço entra no total. (Verificado
            # 2026-12-09: o CNPJ 69.834.198/0001-05 não tem registro no
            # SCR — MEI sem operações de crédito no Bacen — e a
            # consulta inteira caía por causa disso.)
            meta = payload.get("metaDados") if isinstance(payload, dict) else None
            resultado = _str((meta or {}).get("resultado")).lower()
            resultado = resultado.replace("ã", "a").replace("õ", "o")
            if key in ("scr", "protestos", "processos", "dossie", "pep") \
                    and "nao encontrada" in resultado:
                products_out[key] = {"status": "ok (sem registros)",
                                     "price": price}
                results[key] = {}
                total += price
                continue
            products_out[key] = {"status": "error", "price": price,
                                 "error": "resposta sem objeto retorno"}
            errors.append(key)
            if required:
                return {"ok": False, "tipo": tipo, "products": products_out,
                        "results": results, "errors": errors,
                        "total_cost": round(total, 2)}
            continue
        products_out[key] = {"status": "ok", "price": price}
        results[key] = retorno
        total += price
    return {"ok": True, "tipo": tipo, "products": products_out,
            "results": results, "errors": errors,
            "total_cost": round(total, 2)}


def build_report(documento, results):
    """Monta o objeto `d` no MESMO formato que o site usa em render(d)
    (gerar() no HTML), mas com valores reais da Direct Data.

    Campos que a API nao fornece e o template nao tem como exibir ficam
    com valores honestos (0 / vazio) e sao listados em `warnings`:
    - historico de consultas ao documento (a API nao devolve quem
      consultou o CPF/CNPJ antes): zeros + so a consulta atual.
    - valor dos protestos: a Protestos Basica retorna quantidade e
      valor total; se vier sem valor, o aviso fica em `warnings`.
    - cheques sem fundo e recuperacao/falencia: o template fixa 0.
    """
    from datetime import datetime
    digits = "".join(ch for ch in str(documento) if ch.isdigit())
    tipo = doc_type(digits)
    is_cnpj = tipo == "PJ"
    warnings = []

    score_r = results.get("score") or {}
    scr_r = results.get("scr") or {}
    score = 0
    if is_cnpj:
        score = _int((score_r.get("pessoaJuridica") or {}).get("score"))
    else:
        score = _int((score_r.get("pessoaFisica") or {}).get("score"))
    if score <= 0:
        score = _int(scr_r.get("score"))
    score = max(0, min(1000, score))

    grade = _grade_from_score(score)
    faixa_risco = _str(scr_r.get("faixaRisco"))
    scr_prejuizo = _num((scr_r.get("carteiraCredito") or {}).get("prejuizo"))
    if _scr_high_risk(faixa_risco) or scr_prejuizo > 0:
        grade = _downgrade(grade)
    rating = dict(RATINGS[grade])

    carteira = scr_r.get("carteiraCredito") or {}
    scr_vencer = _num(carteira.get("vencer"))
    scr_vencido = _num(carteira.get("vencido"))
    scr_limite = _num(carteira.get("limite"))
    if scr_vencer == 0 and scr_vencido == 0 and scr_prejuizo == 0:
        # Fallback: alguns retornos trazem o total em responsabilidadeTotal.
        scr_total = _num(scr_r.get("responsabilidadeTotal"))
        if scr_total > 0:
            scr_vencer = scr_total
    inst = _int(scr_r.get("quantidadeInstituicoes"))
    ops = _int(scr_r.get("quantidadeOperacoes"))

    # --- Cadastro: razao, renda, contatos, socios ---
    if is_cnpj:
        cad = results.get("cadastro_pj") or {}
        qsa = results.get("qsa") or {}
        razao = _str(cad.get("razaoSocial")) or _str(qsa.get("nomeEmpresarial"))
        renda = _num(cad.get("faturamentoPresumido"))
        setor = _str(cad.get("cnaeDescricao")) or "—"
        abertura = (_extract_year(cad.get("dataFundacao"))
                    or _extract_year(qsa.get("dataAbertura")) or "—")
        telefones = [t.get("telefoneComDDD") for t in (cad.get("telefones") or [])
                     if isinstance(t, dict) and t.get("telefoneComDDD")]
        emails = [e.get("enderecoEmail") for e in (cad.get("emails") or [])
                  if isinstance(e, dict) and e.get("enderecoEmail")]
        enderecos = [_fmt_address(a) for a in (cad.get("enderecos") or [])]
        enderecos = [e for e in enderecos if e]
        socios_raw = qsa.get("socios") or cad.get("socios") or []
        socios = []
        for s in socios_raw:
            if not isinstance(s, dict):
                continue
            socios.append({
                "nome": _str(s.get("nomeEntidade") or s.get("nome")),
                "cpf": _fmt_doc(s.get("documento")),
                "cargo": _str(s.get("qualificacao") or s.get("cargo") or "Sócio"),
                "part": _num(s.get("percentualParticipacao"), 0),
            })
        if not socios:
            socios = [{"nome": razao or "—", "cpf": "—",
                       "cargo": "Sócio-Administrador", "part": 100}]
        cidade = ""
        uf = ""
        first_addr = (cad.get("enderecos") or [{}])[0]
        if isinstance(first_addr, dict):
            cidade = _str(first_addr.get("cidade"))
            uf = _str(first_addr.get("uf"))
    else:
        cad = results.get("cadastro_pf") or {}
        razao = _str(cad.get("nome")).upper()
        renda = _num(cad.get("rendaEstimada"))
        setor = "Pessoa Física"
        abertura = _extract_year(scr_r.get("dataInicioRelacionamento")) or "—"
        telefones = [t.get("telefoneComDDD") for t in (cad.get("telefones") or [])
                     if isinstance(t, dict) and t.get("telefoneComDDD")]
        emails = [e.get("enderecoEmail") for e in (cad.get("emails") or [])
                  if isinstance(e, dict) and e.get("enderecoEmail")]
        enderecos = [_fmt_address(a) for a in (cad.get("enderecos") or [])]
        enderecos = [e for e in enderecos if e]
        socios = [{"nome": _str(cad.get("nome")), "cpf": _fmt_cpf(digits),
                   "cargo": "Titular", "part": 100}]
        cidade = ""
        uf = ""
        first_addr = (cad.get("enderecos") or [{}])[0]
        if isinstance(first_addr, dict):
            cidade = _str(first_addr.get("cidade"))
            uf = _str(first_addr.get("uf"))

    if renda <= 0:
        warnings.append("renda/faturamento estimado nao retornado; "
                        "capacidade e limite saem R$ 0,00")
    capacidade = round(renda * 0.40)
    limite = round(renda * 0.30 / 100) * 100

    # Comprometimento: v1 usa o meio da faixa do rating (mesma logica do
    # site simulado). O SCR nao devolve parcelas mensais para calcular o
    # comprometimento real; refinar com modalidades[] no teste real.
    comp_lo, comp_hi = rating["comp"]
    comp = (comp_lo + comp_hi) // 2

    # --- Bureau (Dossie QUOD) ---
    dossie = results.get("dossie_quod") or {}
    pend_fin = dossie.get("pendenciaFinanceira") or {}
    pend_qtd, pend_valor = _parse_negativacoes(pend_fin.get("negativacoes"))
    cheques = pend_fin.get("chequesSemFundo")
    recup = pend_fin.get("recuperacoesJudiciaisFalencia")
    if cheques or recup:
        warnings.append("Dossie QUOD retornou cheques/recuperacao, mas o "
                        "template atual fixa 0 nesses campos")

    # --- Protestos (Basica: quantidade + valor total + titulos) ---
    # Nomes exatos dos campos da Basica nao documentados: tenta os
    # provaveis e soma os valores dos titulos se nao houver total.
    prot = results.get("protestos") or {}
    lista_prot = None
    for chave_lista in ("titulos", "documentos", "protestos"):
        if isinstance(prot.get(chave_lista), list):
            lista_prot = prot.get(chave_lista)
            break
    protesto_qtd = _int(
        prot.get("quantidade"),
        _int(prot.get("quantidadeProtestos"),
             _int(prot.get("totalProtestos"),
                  len(lista_prot) if lista_prot is not None else 0)))
    if protesto_qtd == 0 and prot.get("constamProtestos"):
        protesto_qtd = 1
    protesto_valor = _num(
        prot.get("valorTotal"),
        _num(prot.get("valorTotalProtestos"),
             _num(prot.get("valor"),
                  _num(prot.get("valorTitulos"), 0.0))))
    if protesto_valor == 0.0 and lista_prot:
        protesto_valor = sum(
            _num(item.get("valor"), _num(item.get("valorTitulo"), 0.0))
            for item in lista_prot if isinstance(item, dict))
    if protesto_qtd > 0 and protesto_valor == 0.0:
        warnings.append("Protestos Basica nao retornou valor; confira os "
                        "campos no primeiro teste real.")

    # --- Processos judiciais (Simplificada) ---
    proc = results.get("processos") or {}
    processos_list = proc.get("processos") or []
    processos_total = _int(proc.get("totalProcessos"), len(processos_list))
    processos_valor = 0.0
    processos_reu = 0
    for p in processos_list:
        if not isinstance(p, dict):
            continue
        processos_valor += _num(p.get("valorAcao"))
        for parte in (p.get("partes") or []):
            if not isinstance(parte, dict):
                continue
            doc_parte = "".join(ch for ch in str(parte.get("documento") or "")
                                if ch.isdigit())
            polo = _str(parte.get("polo")).lower()
            if doc_parte == digits and polo in (
                    "passivo", "réu", "reu", "defendant", "requerido"):
                processos_reu += 1
                break
    processos_valor = round(processos_valor, 2)

    # --- PEP / Beneficiario / Transparencia (metadados) ---
    pep_r = results.get("pep") or {}
    is_pep = bool(pep_r.get("pep"))
    bene_r = results.get("beneficiario") or {}
    bene_nome = _str(bene_r.get("nomeRazaoSocial"))
    transp = results.get("transparencia_pj") or {}
    sancionado = any(bool(transp.get(k)) for k in transp) if transp else False

    restrito = bool(pend_qtd > 0 or protesto_qtd > 0 or scr_vencido > 0
                    or scr_prejuizo > 0 or processos_total > 0
                    or grade in ("B", "C", "C-"))

    # --- Endividamento: calculado dos valores reais, nao do rotulo
    # tipico da faixa de rating. Um documento sem nenhuma divida
    # (bureau, protesto, SCR vencido e prejuizo zerados) nao pode sair
    # "Alto" so porque o score e B (caso real 2026-12-09: tudo zerado
    # e o PDF dizia "Endividamento: Alto").
    divida_ruim = pend_valor + protesto_valor + scr_vencido + scr_prejuizo
    if scr_prejuizo > 0:
        endiv = "Muito Alto"
    elif divida_ruim > 0:
        if renda > 0:
            _razao_divida = divida_ruim / renda
            endiv = ("Moderado" if _razao_divida < 0.5 else
                     "Alto" if _razao_divida < 1.5 else "Muito Alto")
        else:
            endiv = "Alto"
    elif scr_vencer > 0:
        endiv = ("Moderado" if renda > 0 and scr_vencer / renda > 2
                 else "Baixo")
    else:
        endiv = "Baixo"
    rating["endiv"] = endiv

    # --- Leitura tecnica: texto 100% condicional aos dados reais. Cada
    # frase so afirma o que os numeros mostram: sem apontamentos, diz
    # que nao ha apontamentos; com renda 0, nao apresenta o
    # comprometimento como fracao da renda; capacidade so e afirmada
    # quando e maior que zero.
    apontamentos = []
    if pend_qtd > 0:
        apontamentos.append("%d pendência(s) em bureau (%s)"
                            % (pend_qtd, _money_brl(pend_valor)))
    if protesto_qtd > 0:
        apontamentos.append("%d protesto(s) em cartório (%s)"
                            % (protesto_qtd, _money_brl(protesto_valor)))
    if processos_total > 0:
        apontamentos.append("%d processo(s) judicial(is) (%s)"
                            % (processos_total, _money_brl(processos_valor)))
    if scr_vencido > 0:
        apontamentos.append("%s vencido no SCR" % _money_brl(scr_vencido))
    if scr_prejuizo > 0:
        apontamentos.append("%s de prejuízo no SCR" % _money_brl(scr_prejuizo))
    tem_apontamentos = len(apontamentos) > 0
    sem_historico_scr = (inst == 0 and ops == 0
                         and scr_vencer == 0 and scr_limite == 0)
    if tem_apontamentos:
        ia_texto = ("Foram identificados apontamentos que elevam o risco "
                    "da operação: " + "; ".join(apontamentos) + ".")
    else:
        ia_texto = ("Não há apontamentos: nenhuma pendência em bureau, "
                    "nenhum protesto em cartório, nenhum processo "
                    "judicial e nenhum valor vencido ou prejuízo no SCR.")
    if sem_historico_scr:
        ia_texto += (" O que mais pesa na nota é a ausência de histórico: "
                     "o documento não tem operações registradas no SCR, "
                     "então o banco não tem comportamento de crédito para "
                     "avaliar.")
    elif grade in ("C", "C-"):
        ia_texto += (" O comprometimento de renda está alto e o histórico "
                     "de crédito pesa contra novas aprovações.")
    if renda > 0:
        ia_texto += (" A renda estimada é de %s, com comprometimento de "
                     "%d%% e capacidade mensal de %s."
                     % (_money_brl(renda), comp, _money_brl(capacidade)))
    else:
        ia_texto += (" A renda estimada não foi retornada nesta consulta, "
                     "por isso a capacidade mensal e o limite sugerido "
                     "aparecem zerados. O comprometimento de %d%% é a "
                     "faixa de referência do score, não uma fração medida "
                     "da renda." % comp)
    if tem_apontamentos:
        ia_texto += (" Recomenda-se regularizar as pendências antes de "
                     "pedir novo crédito; a nota tende a subir após as "
                     "baixas.")
    elif sem_historico_scr:
        ia_texto += (" Recomenda-se construir histórico bancário — conta "
                     "movimentada, cartão e pagamentos em dia — antes de "
                     "buscar limites maiores.")
    elif grade in ("B", "BB"):
        ia_texto += (" Recomenda-se cautela, garantias adicionais ou "
                     "limite reduzido até a melhora do perfil.")
    else:
        ia_texto += (" Perfil sem restrições relevantes; manter os "
                     "pagamentos em dia.")
    if is_pep:
        ia_texto += (" O titular consta como pessoa politicamente exposta "
                     "(PEP); isso não é uma restrição, mas bancos podem "
                     "pedir documentação adicional.")

    # --- Historico de consultas: a API nao devolve quem consultou o
    # documento antes. Zeros + so a consulta atual (honesto). ---
    now = datetime.now()
    hist = [{"ano": now.year, "cells": [0] * 12, "total": 0},
            {"ano": now.year - 1, "cells": [0] * 12, "total": 0}]
    data_hoje = "%02d/%02d/%04d" % (now.day, now.month, now.year)
    consultas_detalhe = [{"data": data_hoje, "doc": "—",
                          "razao": "VR CRED"}]

    email = emails[0] if emails else ""

    data = {
        "digits": digits,
        "isCnpj": is_cnpj,
        "razao": razao or "—",
        "rating": rating,
        "score": score,
        "comp": comp,
        "renda": renda,
        "capacidade": capacidade,
        "limite": limite,
        "scrVencer": scr_vencer,
        "scrVencido": scr_vencido,
        "scrPrejuizo": scr_prejuizo,
        "scrLimite": scr_limite,
        "pendQtd": pend_qtd,
        "pendValor": pend_valor,
        "protestoQtd": protesto_qtd,
        "protestoValor": protesto_valor,
        "socios": socios,
        "telefones": telefones,
        "email": email,
        "enderecos": enderecos,
        "cidade": [cidade, uf],
        "setor": setor,
        "abertura": abertura,
        "consultasTotal": 0,
        "hist": hist,
        "consultasDetalhe": consultas_detalhe,
        "dataStr": _today_str(),
        "iaTexto": ia_texto,
        "inst": inst,
        "ops": ops,
        "restrito": restrito,
        # Campos extras (nao renderizados pelo template atual; usados
        # para auditoria e para uma futura versao do template).
        "real": True,
        "processosTotal": processos_total,
        "processosValor": processos_valor,
        "processosComoReu": processos_reu,
        "isPep": is_pep,
        "beneficiarioFinal": bene_nome,
        "sancionadoTransparencia": sancionado,
        "scrFaixaRisco": faixa_risco,
        "scrMesReferencia": _str(scr_r.get("mesReferencia")),
        "scrDesde": _fmt_date_br(scr_r.get("dataInicioRelacionamento")),
        "warnings": warnings,
    }
    return data

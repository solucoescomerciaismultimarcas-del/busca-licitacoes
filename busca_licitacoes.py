#!/usr/bin/env python3
"""
Busca Licitações (Soluções Comerciais)
--------------------------------------
Licitações abertas do PNCP com filtro por PORTAL (Compras.gov.br, ComprasMG, SISLOG, Licitar Digital...).

Etapa 1 (agora): diagnóstico para descobrir como o PNCP informa o portal de origem de cada licitação.

Como rodar:  python3 busca_licitacoes.py   (no Render: Start Command = python busca_licitacoes.py)
Não precisa instalar nada além do Python 3.8+.
"""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# O servidor do Render usa o horário de Londres; as datas do PNCP são de Brasília.
os.environ["TZ"] = "America/Sao_Paulo"
try:
    time.tzset()
except AttributeError:  # Windows não tem tzset
    pass

PORT = int(os.environ.get("PORT", "8000"))
PNCP = "https://pncp.gov.br/api/consulta/v1"
UA = "busca-licitacoes/1.0"


def erro_txt(e):
    if isinstance(e, urllib.error.HTTPError):
        corpo = ""
        try:
            corpo = e.read()[:300].decode("utf-8", "replace")
        except Exception:
            pass
        return f"HTTP {e.code} {corpo}"
    if isinstance(e, urllib.error.URLError):
        return f"sem conexão ({e.reason})"
    return str(e)[:200]


def http_get(url, timeout=60):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read()
    if not data.strip():
        return None
    return json.loads(data.decode("utf-8"))


# Conexões reaproveitadas com o PNCP: abrir conexão segura (https) a cada página gasta muito
# processamento, e o servidor gratuito do Render é bem fraco. Assim abre uma vez e reaproveita.
import http.client
import ssl
import threading
_conexoes, _conexoes_lock = {}, threading.Lock()
_SSL = ssl.create_default_context()


_estat = {"inicio": time.strftime("%d/%m %H:%M"), "pedidos": 0, "ok": 0, "segundos_ok": 0.0, "codigos": Counter(),
          "falhas": Counter(), "ultimos_erros": []}


def _anota(t0, codigo=None, erro=None):
    with _conexoes_lock:
        _estat["pedidos"] += 1
        if codigo == 200:
            _estat["ok"] += 1
            _estat["segundos_ok"] += time.time() - t0
        elif codigo is not None:
            _estat["codigos"][codigo] += 1
        if erro:
            _estat["falhas"][erro[:60]] += 1
            _estat["ultimos_erros"] = (_estat["ultimos_erros"] + [time.strftime("%H:%M:%S ") + erro[:120]])[-8:]


def diagnostico_velocidade():
    e = _estat
    media = e["segundos_ok"] / e["ok"] if e["ok"] else 0
    linhas = [f"DIAGNOSTICO VELOCIDADE (desde {e['inicio']})",
              f"pedidos ao PNCP: {e['pedidos']} | deram certo: {e['ok']} | tempo medio: {media:.1f}s",
              f"recusas do PNCP (codigo: vezes): {dict(e['codigos']) or 'nenhuma'}",
              f"falhas de conexao: {dict(e['falhas']) or 'nenhuma'}",
              f"estados guardados: {sorted({k.split('|')[0] for k in _cache if '|' in k and not k.startswith('lic')})}",
              "ultimos erros:"] + (e["ultimos_erros"] or ["nenhum"])
    return "\n".join(linhas)


def http_get_rapido(url, timeout=45):
    """Igual ao http_get, mas reaproveita a conexão. Erros viram urllib.error.HTTPError como antes."""
    u = urllib.parse.urlparse(url)
    host, caminho = u.netloc, u.path + ("?" + u.query if u.query else "")
    for tentativa in (1, 2):
        with _conexoes_lock:
            livres = _conexoes.setdefault(host, [])
            c = livres.pop() if livres else None
        nova = c is None
        if nova:
            proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
            if proxy:  # (só no ambiente de teste)
                pr = urllib.parse.urlparse(proxy)
                c = http.client.HTTPSConnection(pr.hostname, pr.port, timeout=timeout, context=_SSL)
                c.set_tunnel(host, 443)
            else:
                c = http.client.HTTPSConnection(host, timeout=timeout, context=_SSL)
        t0 = time.time()
        try:
            c.timeout = timeout
            if c.sock is not None:
                c.sock.settimeout(timeout)
            c.request("GET", caminho, headers={"User-Agent": UA, "Accept": "application/json", "Connection": "keep-alive"})
            r = c.getresponse()
            corpo = r.read()
        except Exception as e:
            c.close()
            if nova or tentativa == 2:
                _anota(t0, erro=type(e).__name__ + ": " + str(e))
                raise
            continue  # conexão velha que o PNCP fechou: tenta com uma nova
        _anota(t0, codigo=r.status)
        if r.getheader("Connection", "").lower() == "close":
            c.close()
        else:
            with _conexoes_lock:
                if len(_conexoes[host]) < 8:
                    _conexoes[host].append(c)
                else:
                    c.close()
        if r.status != 200:
            import io
            raise urllib.error.HTTPError(url, r.status, r.reason, r.headers, io.BytesIO(corpo))
        if not corpo.strip():
            return None
        return json.loads(corpo.decode("utf-8"))


def dominio(url):
    try:
        return urllib.parse.urlparse(str(url or "")).netloc.lower().replace("www.", "")
    except Exception:
        return ""


def diagnostico():
    """Lê algumas páginas de licitações abertas e conta os portais de origem."""
    linhas = ["DIAGNOSTICO BUSCA LICITACOES", ""]
    fim = (date.today() + timedelta(days=60)).strftime("%Y%m%d")
    usuarios, dominios, exemplos = Counter(), Counter(), {}
    primeiro = None
    for modalidade in (6, 8, 4, 5):  # 6 pregão eletrônico, 8 dispensa, 4 concorrência eletrônica, 5 concorrência presencial
        for pagina in range(1, 6):
            url = f"{PNCP}/contratacoes/proposta?dataFinal={fim}&codigoModalidadeContratacao={modalidade}&pagina={pagina}&tamanhoPagina=50"
            t0 = time.time()
            try:
                d = http_get(url)
            except Exception as e:
                linhas.append(f"modalidade {modalidade} pagina {pagina}: ERRO {erro_txt(e)} ({time.time() - t0:.1f}s)")
                break
            lst = (d or {}).get("data") or []
            if pagina == 1:
                linhas.append(f"modalidade {modalidade}: total={(d or {}).get('totalRegistros')} paginas={(d or {}).get('totalPaginas')} ({time.time() - t0:.1f}s)")
            for c in lst:
                if primeiro is None:
                    primeiro = c
                u = str(c.get("usuarioNome") or "?")
                dm = dominio(c.get("linkSistemaOrigem"))
                usuarios[u] += 1
                dominios[dm] += 1
                exemplos.setdefault(u, c.get("linkSistemaOrigem"))
            if not lst or (d or {}).get("paginasRestantes", 0) <= 0:
                break
            time.sleep(0.3)
    linhas.append("")
    linhas.append("== portais (usuarioNome): quantidade | exemplo de link")
    for u, n in usuarios.most_common(80):
        linhas.append(f"  {n:4d} | {u} | {exemplos.get(u)}")
    linhas.append("")
    linhas.append("== dominios do linkSistemaOrigem")
    for dm, n in dominios.most_common(60):
        linhas.append(f"  {n:4d} | {dm}")
    linhas.append("")
    linhas.append("== campos de um registro (exemplo)")
    if primeiro:
        linhas.append(json.dumps(primeiro, ensure_ascii=False, indent=1)[:4000])
    linhas.append("")
    linhas.append("== busca rapida do site do PNCP (teste)")
    for url in ("https://pncp.gov.br/api/search/?tipos_documento=edital&ordenacao=-data&pagina=1&tam_pagina=5&status=recebendo_proposta",):
        t0 = time.time()
        try:
            d = http_get(url, timeout=40)
            itens = (d or {}).get("items") or (d or {}).get("data") or []
            linhas.append(f"  OK ({time.time() - t0:.1f}s) total={(d or {}).get('total')} chaves={list((d or {}).keys())}")
            if itens:
                linhas.append("  item: " + json.dumps(itens[0], ensure_ascii=False)[:2500])
        except Exception as e:
            linhas.append(f"  ERRO {erro_txt(e)} ({time.time() - t0:.1f}s)")
    return "\n".join(linhas)


SEARCH = "https://pncp.gov.br/api/search/"


def diagnostico_busca():
    """Testa os filtros da busca rápida do PNCP e conta os portais escritos entre [colchetes]."""
    linhas = ["DIAGNOSTICO BUSCA RAPIDA", ""]
    base = {"tipos_documento": "edital", "status": "recebendo_proposta", "pagina": 1}
    testes = [
        ("tam 100", {"tam_pagina": 100, "ordenacao": "-data"}),
        ("tam 500", {"tam_pagina": 500, "ordenacao": "-data"}),
        ("uf DF", {"tam_pagina": 5, "ufs": "DF"}),
        ("uf MG (campo uf)", {"tam_pagina": 5, "uf": "MG"}),
        ("modalidade 6", {"tam_pagina": 5, "modalidades": "6"}),
        ("q=cadeira", {"tam_pagina": 5, "q": "cadeira"}),
        ("q=\"Compras.gov.br\"", {"tam_pagina": 5, "q": "\"Compras.gov.br\""}),
        ("ordem data_fim", {"tam_pagina": 5, "ordenacao": "data_fim_vigencia"}),
        ("ordem -valor", {"tam_pagina": 5, "ordenacao": "-valor_global"}),
        ("ordem relevancia", {"tam_pagina": 5, "ordenacao": "-relevancia"}),
    ]
    prefixos = Counter()
    for nome, extra in testes:
        q = dict(base, **extra)
        url = SEARCH + "?" + urllib.parse.urlencode(q)
        t0 = time.time()
        try:
            d = http_get(url, timeout=40) or {}
            itens = d.get("items") or []
            amostra = "; ".join(f"{i.get('uf')} {i.get('modalidade_licitacao_id')} fim={str(i.get('data_fim_vigencia'))[:10]} {str(i.get('orgao_nome'))[:25]}" for i in itens[:3])
            linhas.append(f"{nome}: {time.time() - t0:.1f}s total={d.get('total')} veio={len(itens)} | {amostra}")
            for i in itens:
                m = re.match(r"\s*\[([^\]]{2,120})\]", str(i.get("description") or ""))
                prefixos[m.group(1) if m else "(sem colchetes)"] += 1
        except Exception as e:
            linhas.append(f"{nome}: ERRO {erro_txt(e)} ({time.time() - t0:.1f}s)")
        time.sleep(0.3)
    linhas.append("")
    linhas.append("== portais escritos entre [colchetes] na descricao (amostra)")
    for p_, n in prefixos.most_common(60):
        linhas.append(f"  {n:4d} | {p_}")
    for termo in ("sislog", "licitar", "minas gerais", "compras.gov"):
        try:
            d = http_get(SEARCH + "?" + urllib.parse.urlencode(dict(base, tam_pagina=3, q=termo)), timeout=40) or {}
            linhas.append(f"q={termo}: total={d.get('total')} | " + " || ".join(str(i.get("description"))[:90] for i in (d.get("items") or [])))
        except Exception as e:
            linhas.append(f"q={termo}: ERRO {erro_txt(e)}")
    return "\n".join(linhas)


# ================================================================ busca
import threading
import unicodedata
from concurrent.futures import ThreadPoolExecutor

MODALIDADES = {
    6: "Pregão Eletrônico", 8: "Dispensa", 4: "Concorrência Eletrônica", 7: "Pregão Presencial",
    5: "Concorrência Presencial", 12: "Credenciamento", 9: "Inexigibilidade", 1: "Leilão Eletrônico",
    13: "Leilão Presencial", 3: "Concurso", 2: "Diálogo Competitivo", 11: "Pré-qualificação",
    10: "Manifestação de Interesse",
}
MODALIDADES_PADRAO = (6, 8, 4, 7, 5, 12)

# Portais que a usuária mais usa: nome que aparece no PNCP ou endereço do link -> nome curto
PORTAIS_CONHECIDOS = [
    ("Compras.gov.br", ("compras.gov.br",), ("cnetmobile.estaleiro.serpro.gov.br", "comprasnet.gov.br", "compras.gov.br/")),
    ("ComprasMG", ("compras do estado de minas gerais", "comprasmg"), ("compras.mg.gov.br",)),
    ("Licitar Digital", ("licitar digital", "libre solucoes em tecnologia"), ("licitardigital.com.br",)),
    ("SISLOG", ("sislog", "estado de goias", "administracao de goias", "governo de goias"), ("sislog", "comprasnet.go.gov.br", ".go.gov.br")),
    ("Licitações-e", ("licitacoes-e", "licitacoes e", "banco do brasil"), ("licitacoes-e", "bb.com.br")),
    ("BLL Compras", ("bll compras",), ("bllcompras.com",)),
    ("Licitanet", ("licitanet",), ("licitanet.com.br",)),
    ("Portal de Compras Públicas", ("ecustomize", "portal de compras publicas"), ("portaldecompraspublicas.com.br",)),
    ("BNC Compras", ("bolsa nacional de compras",), ("bnccompras.com",)),
    ("Compras RJ", ("compras publicas do estado do rio de janeiro",), ("compras.rj.gov.br",)),
    ("Banrisul (RS)", ("procergs",), ("pregaobanrisul.com.br", "compras.rs.gov.br")),
]


def sem_acento(s):
    return unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode().lower()


# Categoria -> palavras (sem acento) que aparecem no objeto da licitação
CATEGORIAS = [
    ("Eletrodomésticos", ["eletrodomestic", "eletroportat", "liquidificador", "geladeira", "refrigerador", "freezer", "frigobar",
                          "micro-ondas", "microondas", "micro ondas", "fogao", "forno eletrico", "ventilador", "climatizador",
                          "ar condicionado", "ar-condicionado", "condicionador de ar", "bebedouro", "purificador de agua",
                          "cafeteira", "sanduicheira", "fritadeira", "air fryer", "airfryer", "batedeira", "espremedor",
                          "chaleira eletrica", "ferro de passar", "aspirador", "lavadora", "maquina de lavar", "secadora",
                          "televisor", "televisao", "smart tv", "umidificador", "exaustor", "coifa", "cooktop", "processador de alimentos"]),
    ("Material de escritório", ["material de escritorio", "material de expediente", "papel a4", "papel sulfite", "papel oficio",
                                "caneta", "lapis", "grampeador", "grampo", "clips", "envelope", "marca texto", "marca-texto",
                                "papelaria", "arquivo morto", "corretivo", "perfurador", "post-it", "bloco de notas", "pasta suspensa"]),
    ("Informática", ["informatica", "computador", "notebook", "desktop", "monitor", "impressora", "multifuncional", "toner",
                     "cartucho", "teclado", "mouse", "nobreak", "no-break", "servidor de rede", "switch", "roteador",
                     "tablet", "ssd", "pen drive", "pendrive", "projetor", "webcam", "licenca de software", "tecnologia da informacao"]),
    ("Limpeza e higiene", ["limpeza", "higiene", "detergente", "desinfetante", "sabao", "agua sanitaria", "papel higienico",
                           "papel toalha", "saco de lixo", "sacos de lixo", "vassoura", "rodo", "alcool", "sabonete", "limpador",
                           "conservacao e limpeza", "fralda", "absorvente", "lenco umedecido", "lencos umedecidos",
                           "creme dental", "escova dental", "escovas dentais", "shampoo", "xampu", "desodorante"]),
    ("Alimentos", ["genero alimenticio", "generos alimenticios", "alimento", "merenda", "alimentacao", "cafe ", "acucar",
                   "leite", "carne", "hortifruti", "frutas", "verduras", "cesta basica", "refeic", "lanche", "agua mineral", "pao "]),
    ("Copa e cozinha", ["copo descartavel", "copos descartaveis", "copa e cozinha", "utensilio", "panela", "talher", "prato",
                        "garrafa termica", "guardanapo", "filtro de papel", "pratos descartave", "prato descartave",
                        "talher descartave", "talheres descartave", "garfo descartave", "garfos descartave", "faca descartave",
                        "facas descartave", "colher descartave", "colheres descartave", "marmitex", "embalagem para alimento",
                        "embalagens para alimento", "material de copa"]),
    ("Móveis", ["mobiliario", "moveis", "cadeira", "mesa ", "mesas", "armario", "estante", "arquivo de aco", "sofa", "poltrona",
                "balcao", "gaveteiro", "longarina"]),
    ("Material de construção", ["material de construcao", "materiais de construcao", "material eletrico", "materiais eletricos",
                               "material hidraulico", "materiais hidraulicos", "tinta", "cimento", "ferramenta", "lampada",
                               "fio eletrico", "cabo eletrico", "tubo pvc", "tubos", "conexoes", "torneira", "fechadura",
                               "parafuso", "areia", "brita", "tijolo", "madeira", "telha"]),
    ("Veículos, peças e combustível", ["veiculo", "pneu", "pecas automotiv", "peca automotiv", "combustivel", "gasolina", "diesel",
                                      "oleo lubrificante", "motocicleta", "moto", "onibus", "ambulancia", "caminhao", "automotiv", "frota"]),
    ("Saúde e medicamentos", ["medicamento", "hospitalar", "odontolog", "laboratori", "luva", "mascara", "seringa", "curativo",
                             "equipamento medico", "material medico", "saude", "farmac", "insumos medic"]),
    ("Uniformes, calçados e EPI", ["uniforme", "fardamento", "camiseta", "camisa", "calcado", "bota", "epi ", "equipamento de protecao",
                                  "colete", "jaleco", "bone"]),
    ("Eventos, gráfica e brindes", ["grafica", "impressao de", "banner", "brinde", "evento", "buffet", "coffee break", "decoracao"]),
]
ASSISTENCIA = ["assistencia tecnica", "garantia on site", "garantia on-site", "garantia onsite", "rede autorizada", "instalacao"]


def _padrao(palavra):
    """A palavra tem que começar no início de uma palavra do texto (a checagem fica em _CAT_RE). Palavras curtas
    também têm que terminar ali (aceitando plural), para "rodo" não pegar "rodovia"."""
    p = re.escape(palavra.strip())
    if len(palavra.strip()) <= 6:
        return p + r"(?:s|es)?(?![a-z])"
    return p


_CAT_RE = [(nome, re.compile(r"(?<![a-z])(?:" + "|".join(_padrao(x) for x in palavras) + ")")) for nome, palavras in CATEGORIAS]


SERVICO = ["prestacao de servico", "prestacao de servicos", "servicos de", "servico de", "servico para", "servicos para", "contratacao de servico", "contratacao de servicos", "contratacao de empresa", "contratacao de empresas", "servicos continuos", "mao de obra",
           "obra", "obras", "reforma", "pavimentacao", "pavimento", "recapeamento", "engenharia", "execucao de", "terceirizacao",
           "terceirizado", "vigilancia", "consultoria", "assessoria", "locacao", "manutencao preventiva", "manutencao corretiva",
           "manutencao predial", "limpeza e conservacao", "transporte de", "custodia", "auditoria", "treinamento", "capacitacao",
           "credenciamento de", "selecao de pessoas", "agenciamento", "seguro", "publicidade", "buffet", "coffee break"]
PRODUTO = ["aquisicao", "fornecimento de material", "fornecimento de materiais", "fornecimento de produto", "compra de",
           "material", "materiais", "equipamento", "produto", "genero", "insumo", "medicamento"]
_SERV_RE = re.compile(r"(?<![a-z])(?:" + "|".join(re.escape(x) for x in SERVICO) + r")(?![a-z])")
_PROD_RE = re.compile(r"(?<![a-z])(?:" + "|".join(re.escape(x) for x in PRODUTO) + ")")


def tipo_de(texto):
    """'Produto' ou 'Serviço', pelas palavras do objeto. Na dúvida, fica como produto (para não esconder oportunidade)."""
    t = sem_acento(texto)
    if _SERV_RE.search(t):
        # "aquisição de peças... incluindo instalação" continua produto; "prestação de serviços... e fornecimento de peças" é serviço
        if _PROD_RE.search(t) and not re.search(r"(?<![a-z])(prestacao de servic|contratacao de (?:servic|empresa)|servicos? (?:de|para)|mao de obra|obras?|reforma|pavimenta|engenharia|locacao|terceiriza|vigilancia|consultoria|assessoria)", t):
            return "Produto"
        return "Serviço"
    return "Produto"


def categorias_de(texto):
    t = sem_acento(texto).replace("mao de obra", "mao-de-servico")
    cats = [nome for nome, rx in _CAT_RE if rx.search(t)]
    return cats or ["Outros"]


def portal_de(c):
    usuario = sem_acento(c.get("usuarioNome"))
    links = " ".join(str(c.get(k) or "").lower() for k in ("linkSistemaOrigem", "linkProcessoEletronico"))
    for nome, nomes, dominios in PORTAIS_CONHECIDOS:
        if any(n in usuario for n in nomes) or any(d in links for d in dominios):
            return nome
    return str(c.get("usuarioNome") or "Não informado").strip()[:60]


def link_comprasgov(c):
    """Link da página pública de acompanhamento no Compras.gov.br (pregão e dispensa)."""
    uasg = re.sub(r"\D", "", str((c.get("unidadeOrgao") or {}).get("codigoUnidade") or ""))
    num = re.sub(r"\D", "", str(c.get("numeroCompra") or ""))
    mod = {6: "05", 8: "06"}.get(c.get("modalidadeId"))
    if len(uasg) != 6 or not num or not mod or not c.get("anoCompra"):
        return ""
    return ("https://cnetmobile.estaleiro.serpro.gov.br/comprasnet-web/public/compras/acompanhamento-compra?compra="
            f"{uasg}{mod}{int(num):05d}{c['anoCompra']}")


def resumir(c, portal):
    org, und = c.get("orgaoEntidade") or {}, c.get("unidadeOrgao") or {}
    cnpj = re.sub(r"\D", "", str(org.get("cnpj") or ""))
    controle = str(c.get("numeroControlePNCP") or "")
    pncp = ""
    m = re.match(r"^(\d{14})-\d+-(\d+)/(\d{4})$", controle)
    if m:
        pncp = f"https://pncp.gov.br/app/editais/{m.group(1)}/{m.group(3)}/{int(m.group(2))}"
    origem = c.get("linkSistemaOrigem") or ""
    if origem and not str(origem).startswith("http"):
        origem = "https://" + str(origem)
    return {
        "id": controle,
        "numero": f"{c.get('numeroCompra') or ''}/{c.get('anoCompra') or ''}".strip("/"),
        "modalidade": c.get("modalidadeId"),
        "modalidadeNome": c.get("modalidadeNome") or MODALIDADES.get(c.get("modalidadeId"), ""),
        "disputa": c.get("modoDisputaNome") or "",
        "srp": bool(c.get("srp")),
        "orgao": org.get("razaoSocial") or "",
        "cnpj": cnpj,
        "unidade": und.get("nomeUnidade") or "",
        "uasg": str(und.get("codigoUnidade") or ""),
        "municipio": und.get("municipioNome") or "",
        "uf": und.get("ufSigla") or "",
        "objeto": re.sub(r"\s+", " ", str(c.get("objetoCompra") or "")).strip(),
        "valor": c.get("valorTotalEstimado"),
        "abertura": str(c.get("dataAberturaProposta") or "")[:16],
        "encerramento": str(c.get("dataEncerramentoProposta") or "")[:16],
        "publicacao": str(c.get("dataPublicacaoPncp") or "")[:16],
        "portal": portal,
        "categorias": categorias_de(str(c.get("objetoCompra") or "")),
        "tipo": tipo_de(str(c.get("objetoCompra") or "")),
        "assistencia": ("Eletrodomésticos" in categorias_de(str(c.get("objetoCompra") or "")))
                       or any(p in sem_acento(str(c.get("objetoCompra") or "") + " " + str(c.get("informacaoComplementar") or "")) for p in ASSISTENCIA),
        "complemento": re.sub(r"\s+", " ", str(c.get("informacaoComplementar") or "")).strip()[:1500],
        "processo": str(c.get("processo") or ""),
        "amparo": (c.get("amparoLegal") or {}).get("nome") or "",
        "esfera": {"F": "Federal", "E": "Estadual", "M": "Municipal", "D": "Distrital"}.get(org.get("esferaId"), ""),
        "poder": {"E": "Executivo", "L": "Legislativo", "J": "Judiciário", "N": "Não se aplica"}.get(org.get("poderId"), ""),
        "situacao": c.get("situacaoCompraNome") or "",
        "linkPncp": pncp,
        "linkPortal": origem or (link_comprasgov(c) if portal == "Compras.gov.br" else ""),
    }


_PNCP_VAGAS = threading.BoundedSemaphore(4)  # no máximo 4 pedidos ao PNCP ao mesmo tempo (ele bloqueia quem pede demais)


def _pagina_proposta(uf, modalidade, pagina, tentativas=4):
    fim = (date.today() + timedelta(days=120)).strftime("%Y%m%d")
    url = (f"{PNCP}/contratacoes/proposta?dataFinal={fim}&codigoModalidadeContratacao={modalidade}"
           f"&uf={uf}&pagina={pagina}&tamanhoPagina=50")
    for t in range(1, tentativas + 1):
        try:
            with _PNCP_VAGAS:
                return http_get_rapido(url, timeout=45) or {}
        except urllib.error.HTTPError as e:
            if e.code == 204:
                return {}
            if (e.code < 500 and e.code != 429) or t == tentativas:
                raise  # antes, "muitos pedidos" (429) virava lista vazia sem aviso
            time.sleep((5 if e.code == 429 else 2) * t)
            continue
        except Exception:
            if t == tentativas:
                raise
        time.sleep(2 * t)
    return {}


MAX_PAGINAS = 100  # até 5.000 licitações por modalidade em cada estado
_cache, _lock = {}, threading.Lock()


def buscar_modalidade(uf, modalidade):
    chave = f"{uf}|{modalidade}"
    with _lock:
        if chave in _cache and time.time() - _cache[chave][0] < 7200:  # guarda 2 horas
            return _cache[chave][1]
    primeira = _pagina_proposta(uf, modalidade, 1)
    itens = list(primeira.get("data") or [])
    total = primeira.get("totalRegistros") or len(itens)
    paginas = min(MAX_PAGINAS, primeira.get("totalPaginas") or 1)
    cortado = (primeira.get("totalPaginas") or 1) > MAX_PAGINAS
    if paginas > 1:
        with ThreadPoolExecutor(max_workers=3) as ex:  # poucos ao mesmo tempo, para o PNCP não cortar
            for r in ex.map(lambda pg: _pagina_proposta(uf, modalidade, pg), range(2, paginas + 1)):
                itens += r.get("data") or []
    agora = time.strftime("%Y-%m-%dT%H:%M")
    lista, completos = [], []
    for c in itens:
        r = resumir(c, portal_de(c))
        if r["encerramento"] and r["encerramento"] < agora:
            continue  # prazo de proposta já acabou
        if r.get("id"):  # guarda a licitação completa: ao abrir a página dela não precisa esperar o PNCP (que ficou lento)
            completos.append((r["id"], dict(r)))
        r.pop("complemento", None)  # a página da licitação busca o texto completo; a lista fica mais leve
        lista.append(r)
    res = {"itens": lista, "total": total, "cortado": cortado}
    with _lock:
        _cache[chave] = (time.time(), res)
        agora_ts = time.time()
        for k, v in completos:
            _cache[f"lic|{k}"] = (agora_ts, v)
    return res


PNCP_API = "https://pncp.gov.br/api/pncp/v1"


def _get_tentando(url, tentativas=3):
    for t in range(1, tentativas + 1):
        try:
            return http_get(url, timeout=40)
        except urllib.error.HTTPError as e:
            if e.code in (204, 404):
                return None
            if e.code in (301, 302, 307, 308):
                raise
            if e.code < 500 and e.code != 429:
                raise
        except Exception:
            if t == tentativas:
                raise
        time.sleep(1.5 * t)
    return None


def _get_bases(caminho):
    """O PNCP mudou alguns endereços de /api/pncp/v1 para /api/consulta/v1: tenta os dois."""
    ultimo = None
    # documentos e itens hoje respondem em /api/pncp/v1 (em /api/consulta/v1 dão 403): tenta esse primeiro
    for base in (PNCP_API, PNCP):
        try:
            r = _get_tentando(base + caminho)
            if r is not None:
                return r
        except urllib.error.HTTPError as e:
            ultimo = e
            if e.code not in (301, 302, 307, 308, 400, 403, 404, 405):
                raise
    if ultimo is not None and ultimo.code not in (301, 302, 307, 308, 403, 404):
        raise ultimo
    return None


def detalhes(id_pncp):
    """Documentos (edital, TR, anexos) e itens de uma licitação, direto do PNCP."""
    m = re.match(r"^(\d{14})-\d+-(\d+)/(\d{4})$", id_pncp or "")
    if not m:
        raise ValueError("Licitação inválida.")
    cnpj, seq, ano = m.group(1), int(m.group(2)), m.group(3)
    chave = f"det|{id_pncp}"
    with _lock:
        if chave in _cache and time.time() - _cache[chave][0] < 3600:
            return _cache[chave][1]
    caminho = f"/orgaos/{cnpj}/compras/{ano}/{seq}"
    base = f"{PNCP_API}{caminho}"
    with ThreadPoolExecutor(max_workers=2) as ex:
        f_arq = ex.submit(_get_bases, f"{caminho}/arquivos")
        f_itens = ex.submit(_get_bases, f"{caminho}/itens?pagina=1&tamanhoPagina=500")
        arquivos, itens, erros = [], [], []
        try:
            for a in (f_arq.result() or []):
                if a.get("statusAtivo") is False:
                    continue
                url = a.get("url") or a.get("uri") or ""
                if not url and a.get("sequencialDocumento") is not None:
                    url = f"{base}/arquivos/{a['sequencialDocumento']}"
                arquivos.append({"titulo": a.get("titulo") or a.get("nomeArquivo") or "Documento",
                                 "tipo": a.get("tipoDocumentoNome") or a.get("tipoDocumentoDescricao") or "",
                                 "data": str(a.get("dataPublicacaoPncp") or "")[:10], "url": url})
        except Exception as e:
            erros.append("documentos: " + erro_txt(e))
        try:
            r = f_itens.result() or []
            r = r.get("data", []) if isinstance(r, dict) else r
            for i in r:
                itens.append({"n": i.get("numeroItem"), "descricao": re.sub(r"\s+", " ", str(i.get("descricao") or "")).strip(),
                              "qtd": i.get("quantidade"), "un": i.get("unidadeMedida") or "",
                              "vu": i.get("valorUnitarioEstimado"), "vt": i.get("valorTotal"),
                              "tipo": i.get("materialOuServicoNome") or "",
                              "me": i.get("tipoBeneficioNome") or "", "situacao": i.get("situacaoCompraItemNome") or ""})
        except Exception as e:
            erros.append("itens: " + erro_txt(e))
    res = {"arquivos": arquivos, "itens": sorted(itens, key=lambda x: x["n"] or 0), "erros": erros}
    if not erros:
        with _lock:
            _cache[chave] = (time.time(), res)
    return res


def licitacao(id_pncp):
    """Dados completos de uma licitação (para a página de detalhes)."""
    m = re.match(r"^(\d{14})-\d+-(\d+)/(\d{4})$", id_pncp or "")
    if not m:
        raise ValueError("Licitação inválida.")
    cnpj, seq, ano = m.group(1), int(m.group(2)), m.group(3)
    chave = f"lic|{id_pncp}"
    with _lock:
        if chave in _cache and time.time() - _cache[chave][0] < 7200:  # guarda 2 horas
            return _cache[chave][1]
    c = _get_bases(f"/orgaos/{cnpj}/compras/{ano}/{seq}")
    if not c:
        raise ValueError("Não encontrei essa licitação no PNCP.")
    res = resumir(c, portal_de(c))
    res["id"] = res["id"] or id_pncp
    with _lock:
        _cache[chave] = (time.time(), res)
    return res


CONSULTA_API = os.environ.get("CONSULTA_PAGADOR", "https://consulta-orgaos.onrender.com") + "/api/consulta?cnpj="
_vaga_score = threading.Semaphore(2)  # no máximo 2 consultas ao mesmo tempo no Consulta Pagador


def nota_orgao(cnpj):
    """Pergunta ao Consulta Pagador a nota do órgão e guarda por 24 horas."""
    cnpj = re.sub(r"\D", "", cnpj or "")
    if len(cnpj) != 14:
        raise ValueError("CNPJ inválido.")
    chave = f"nota|{cnpj}"
    with _lock:
        if chave in _cache and time.time() - _cache[chave][0] < 86400:
            return _cache[chave][1]
    with _vaga_score:
        with _lock:  # outra pessoa pode ter buscado enquanto esperava a vaga
            if chave in _cache and time.time() - _cache[chave][0] < 86400:
                return _cache[chave][1]
        d = http_get(CONSULTA_API + cnpj, timeout=150) or {}
    a = d.get("avaliacao") or {}
    res = {"nivel": a.get("nivel") or ("privado" if d.get("esfera") == "privado" else "sem_dados"),
           "titulo": a.get("titulo") or "", "score": a.get("score"),
           "prazo": (a.get("prazo") or {}).get("dias")}
    with _lock:
        _cache[chave] = (time.time(), res)
    return res


def buscar(uf, modalidades):
    uf = re.sub(r"[^A-Z]", "", uf.upper())[:2]
    if len(uf) != 2:
        raise ValueError("Escolha um estado.")
    mods = [m for m in modalidades if m in MODALIDADES] or list(MODALIDADES_PADRAO)
    itens, erros, cortadas, vistos = [], [], [], set()
    with ThreadPoolExecutor(max_workers=2) as ex:
        futuros = {m: ex.submit(buscar_modalidade, uf, m) for m in mods}
        for m, f in futuros.items():
            try:
                r = f.result()
                for i in r["itens"]:
                    if i["id"] not in vistos:
                        vistos.add(i["id"])
                        itens.append(i)
                if r["cortado"]:
                    cortadas.append(MODALIDADES[m])
            except Exception as e:
                erros.append(f"{MODALIDADES[m]}: {erro_txt(e)}")
    return {"uf": uf, "itens": itens, "erros": erros, "cortadas": cortadas,
            "atualizado": time.strftime("%d/%m/%Y %H:%M")}


# ================================================================ e-mail diário
# Configuração (no Render, em Environment):
#   RESEND_API_KEY  chave do serviço de e-mail Resend (grátis)
#   ALERTA_EMAIL    e-mail que recebe o resumo (o mesmo da conta do Resend)
#   ALERTA_CHAVE    uma senha qualquer, que o despertador (cron-job.org) usa para chamar o envio
#   ALERTA_UF       estado(s), separados por vírgula. Padrão: DF
#   ALERTA_PORTAIS  portal(is), separados por vírgula. Padrão: Compras.gov.br
#   ALERTA_PALAVRAS palavras-chave separadas por vírgula (vazio = todos os assuntos)
SITE = os.environ.get("SITE_URL", "https://busca-licitacoes-j9vl.onrender.com")
_envio = {"rodando": False, "ultimo": "", "dia": ""}  # "dia": data do último envio que deu certo


def _lista_env(nome, padrao=""):
    return [x.strip() for x in os.environ.get(nome, padrao).split(",") if x.strip()]


# ===== Gastos do governo por produto (Dados Abertos do Compras.gov.br, pesquisa de preços) =====
COMPRAS_DADOS = "https://dadosabertos.compras.gov.br"
_PDM = None


def lista_pdm():
    """Nomes do catálogo de materiais (PDM). Lista baixada do Compras.gov.br e guardada no arquivo pdm_lista.json."""
    global _PDM
    if _PDM is None:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "pdm_lista.json"), encoding="utf-8") as f:
            _PDM = [(c, n, sem_acento(n)) for c, n, _cl in json.load(f)]
    return _PDM


# palavras do dia a dia que o catálogo do governo escreve de outro jeito
SINONIMOS = {"geriatrica": "adulto", "geriatrico": "adulto", "infantil": "infantil", "pc": "computador",
             "celular": "smartphone", "a4": "a4"}


# na descrição das compras, algumas palavras aparecem como medida ou outro nome
ALTERNATIVAS = {"casal": ["casal", "1,38", "138 x", "1.38"], "queen": ["queen", "1,58"], "king": ["king", "1,93"],
                "solteiro": ["solteiro", "0,88", "0,78"]}


PALAVRAS_VAZIAS = {"de", "da", "do", "das", "dos", "para", "pra", "com", "sem", "e", "em", "a", "o", "as", "os", "um", "uma", "tipo"}


def _palavras(texto):
    return [SINONIMOS.get(_raiz(p), _raiz(p)) for p in sem_acento(texto).split() if p not in PALAVRAS_VAZIAS]


def _raiz(p):
    """Tira o plural simples, para "fraldas geriátricas" achar "fralda geriátrica"."""
    if len(p) > 4 and p.endswith("oes"):
        return p[:-3]
    if len(p) > 4 and p.endswith("es") and p[-3] in "rzl":
        return p[:-2]
    if len(p) > 3 and p.endswith("s"):
        return p[:-1]
    return p


def procurar_pdm(texto):
    """Produtos do catálogo cujo nome tem as palavras digitadas. Se nenhum nome tiver todas,
    tenta com menos palavras (as que sobram filtram a descrição de cada compra)."""
    palavras = _palavras(texto)
    iguais = [cod for cod, _, sa in lista_pdm() if sa == " ".join(palavras)]
    if iguais:  # o nome digitado é exatamente um produto do catálogo: usa só ele
        return iguais
    for k in range(len(palavras), 0, -1):
        achados = [(0 if sa.startswith(" ".join(palavras[:k])) else 1, cod) for cod, nome, sa in lista_pdm()
                   if all(p in sa.split() or (len(p) >= 6 and p in sa) or (len(p) >= 5 and any(w.startswith(p) for w in sa.split())) for p in palavras[:k])]
        if achados:
            achados.sort()
            if achados[0][0] == 0:  # há produtos cujo nome começa com a palavra: usa só eles (cama, não "lençol cama")
                achados = [a for a in achados if a[0] == 0]
            return [c for _, c in achados[:25]]
    return []


def gasto_pdm(texto):
    """Compras registradas para os produtos com as palavras digitadas, já somadas para os gráficos."""
    palavras = _palavras(texto)
    if not palavras or len(" ".join(palavras)) < 3:
        raise ValueError("Digite o nome do produto.")
    codigos = [str(c) for c in procurar_pdm(texto)]
    codigo = " ".join(palavras)
    chave = "gasto|" + codigo
    with _lock:
        if chave in _cache and time.time() - _cache[chave][0] < 12 * 3600:
            return _cache[chave][1]
    inicio = time.strftime("%Y-%m-%d", time.gmtime(time.time() - 365 * 86400))

    def pagina(cod_n):
        cod, n = cod_n
        url = (f"{COMPRAS_DADOS}/modulo-pesquisa-preco/1_consultarMaterial?pagina={n}&tamanhoPagina=500"
               f"&tipo=codigoPdm&codigo={cod}")
        for tentativa in (1, 2, 3):
            try:
                return http_get(url, timeout=90) or {}
            except Exception:
                if tentativa == 3:
                    raise
                time.sleep(2)

    from concurrent.futures import ThreadPoolExecutor
    linhas, pedidos, cortado = [], [], False
    with ThreadPoolExecutor(6) as ex:
        for cod, primeira in zip(codigos, ex.map(pagina, [(c, 1) for c in codigos])):
            linhas += primeira.get("resultado") or []
            tp = int(primeira.get("totalPaginas") or 1)
            cortado = cortado or tp > 30
            pedidos += [(cod, n) for n in range(2, min(tp, 30) + 1)]
        if len(pedidos) > 40:
            pedidos, cortado = pedidos[:40], True
        for d in ex.map(pagina, pedidos):
            linhas += d.get("resultado") or []

    # se nenhuma compra tiver todas as palavras na descrição, tenta sem as palavras que não aparecem
    nomes_pdm = " ".join(sa for c, _, sa in lista_pdm() if str(c) in codigos)
    tentativas = [palavras]
    sobra = [p for p in palavras if p in nomes_pdm]
    if sobra and sobra != palavras:
        tentativas.append(sobra)
    aviso = ""
    for palavras_desc in tentativas:
        # a API devolve todos os anos: o gráfico mostra ano a ano; os rankings e preços usam só os últimos 12 meses
        por_ano, por_uf, por_orgao, por_item, compras = {}, {}, {}, {}, set()
        total = qtd_total = total_geral = 0.0
        for r in linhas:
            desc = sem_acento(r.get("descricaoItem") or "")
            if not all(any(alt in desc for alt in ALTERNATIVAS.get(p, [p])) for p in palavras_desc):
                continue
            q, pu = float(r.get("quantidade") or 0), float(r.get("precoUnitario") or 0)
            v = q * pu
            data = str(r.get("dataCompra") or "")
            if v <= 0 or not data:
                continue
            total_geral += v
            por_ano[data[:4]] = por_ano.get(data[:4], 0) + v
            if data < inicio:
                continue
            total += v
            qtd_total += q
            compras.add(r.get("idCompra"))
            uf = r.get("estado") or "—"
            por_uf[uf] = por_uf.get(uf, 0) + v
            org = (r.get("nomeOrgao") or r.get("nomeUasg") or "—").strip()
            o = por_orgao.setdefault(org, {"nome": org, "uf": uf, "valor": 0.0, "compras": set()})
            o["valor"] += v
            o["compras"].add(r.get("idCompra"))
            if o["uf"] != uf:
                o["uf"] = "vários estados"
            cod = r.get("codigoItemCatalogo")
            it = por_item.setdefault(cod, {"codigo": cod, "descricao": (r.get("descricaoItem") or "").strip(),
                                            "unidade": r.get("siglaUnidadeFornecimento") or "", "valor": 0.0, "qtd": 0.0, "precos": []})
            it["valor"] += v
            it["qtd"] += q
            it["precos"].append(pu)

        if compras:
            if palavras_desc is not palavras:
                fora = [p for p in palavras if p not in palavras_desc]
                aviso = ("As compras do governo não usam a palavra " + ", ".join(f'"{p}"' for p in fora) +
                         ": mostrando tudo de " + " ".join(palavras_desc) + ".")
            break

    def resumo_precos(ps):
        ps = sorted(ps)
        pos = lambda f: ps[min(len(ps) - 1, int(f * (len(ps) - 1) + 0.5))]
        return {"compras": len(ps), "mediana": pos(0.5), "min": pos(0.1), "max": pos(0.9)}  # 10% e 90%: tira erros de digitação

    itens = sorted(por_item.values(), key=lambda i: -i["valor"])[:15]
    for i in itens:
        i.update(resumo_precos(i.pop("precos")))
    orgaos = sorted(por_orgao.values(), key=lambda o: -o["valor"])[:10]
    for o in orgaos:
        o["compras"] = len(o["compras"])
    nome = texto.strip()
    res = {"codigo": codigo, "nome": nome, "aviso": aviso, "desde": inicio, "total": total, "qtd": qtd_total, "total_geral": total_geral,
           "registros": len(linhas), "compras": len(compras), "cortado": cortado,
           "anos": sorted(por_ano.items()), "ufs": sorted(por_uf.items(), key=lambda x: -x[1]),
           "orgaos": orgaos, "itens": itens}
    with _lock:
        _cache[chave] = (time.time(), res)
    return res


def _html_email(novas, urgentes, ufs, portais, palavras, filtro_txt=None):
    from html import escape as e

    def linha(x):
        if x.get("valor") is None:
            valor = "valor não informado"
        elif not x["valor"]:
            valor = "valor sigiloso"
        else:
            valor = "R$ " + f"{x['valor']:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
        prazo = x.get("encerramento") or ""
        prazo = f"{prazo[8:10]}/{prazo[5:7]}/{prazo[0:4]} às {prazo[11:16]}" if len(prazo) >= 16 else "não informado"
        link = SITE + "/licitacao?id=" + urllib.parse.quote(x["id"], safe="")
        return (f'<tr><td style="padding:12px 14px;border-bottom:1px solid #e3e8f0">'
                f'<div style="font-size:12px;color:#5a6b80">{e(x["modalidadeNome"])} {e(x["numero"])} · UASG {e(x["uasg"])} · {e(x["portal"])} · {e(", ".join(x.get("categorias", [])))}'
                + '</div>'
                f'<div style="font-weight:700;color:#0c326f;margin:2px 0">{e(x["orgao"])}</div>'
                f'<div style="color:#14202e">{e(x["objeto"][:280])}</div>'
                f'<div style="font-size:13px;margin-top:4px"><b>{valor}</b> · propostas até <b style="color:#b3261e">{prazo}</b> · '
                f'<a href="{link}" style="color:#1351b4">Abrir</a></div></td></tr>')

    def bloco(titulo, lista, vazio):
        corpo = "".join(linha(x) for x in lista[:60]) or f'<tr><td style="padding:12px 14px;color:#5a6b80">{vazio}</td></tr>'
        extra = f'<tr><td style="padding:10px 14px;color:#5a6b80">… e mais {len(lista) - 60}. Veja todas no site.</td></tr>' if len(lista) > 60 else ""
        return (f'<h2 style="font-size:16px;margin:22px 0 8px;color:#0c326f">{titulo} ({len(lista)})</h2>'
                f'<table style="width:100%;border-collapse:collapse;background:#fff;border:1px solid #e3e8f0;border-radius:8px">{corpo}{extra}</table>')

    filtro = f'{", ".join(portais) or "todos os portais"} · {", ".join(ufs)}' + (f' · palavras: {", ".join(palavras)}' if palavras else "")
    if filtro_txt:
        filtro = filtro_txt
    if filtro_txt and not novas and not urgentes:
        return (f'<div style="font-family:Arial,sans-serif;background:#f3f5f9;padding:20px;color:#14202e"><div style="max-width:720px;margin:auto">'
                f'<img src="{SITE}/logo-email.png?v=2" alt="SigaLicita" width="193" height="60" style="display:block;border:0;height:60px;width:auto;margin:0 0 10px -6px;font:700 22px Arial,sans-serif;color:#3b7bea">'
                f'<div style="background:#fff;border:1px solid #e3e8f0;border-radius:8px;padding:18px 20px">'
                f'<div style="font-size:17px;font-weight:700;color:#0c326f;margin-bottom:6px">Nenhuma licitação nova nos seus alertas hoje</div>'
                f'<div style="color:#5a6b80;font-size:14px">{e(filtro)}</div>'
                f'<div style="color:#14202e;font-size:14px;margin-top:12px">Dica: se isso acontecer sempre, acrescente estados vizinhos ou mais palavras nos seus alertas.</div>'
                f'<a href="{SITE}/alertas" style="display:inline-block;margin-top:14px;background:#1351b4;color:#fff;text-decoration:none;font-weight:700;padding:10px 18px;border-radius:8px">Ajustar meus alertas</a></div>'
                f'<p style="font-size:12px;color:#5a6b80;margin-top:14px">Dados do PNCP. Você recebe este e-mail porque tem alertas ligados no SigaLicita.</p></div></div>')
    return (f'<div style="font-family:Arial,sans-serif;background:#f3f5f9;padding:20px;color:#14202e">'
            f'<div style="max-width:720px;margin:auto">'
            f'<img src="{SITE}/logo-email.png?v=2" alt="SigaLicita" width="193" height="60" style="display:block;border:0;height:60px;width:auto;margin:0 0 6px -6px;font:700 22px Arial,sans-serif;color:#3b7bea">'
            f'<div style="font-size:17px;font-weight:700;color:#0c326f;margin:0 0 2px">Resumo do dia</div>'
            f'<div style="color:#5a6b80;font-size:13px">{e(filtro)}</div>'
            + bloco("🆕 Novas nas últimas 24 horas", novas, "Nenhuma licitação nova hoje.")
            + bloco("⚠ Encerram nos próximos 2 dias", urgentes, "Nenhuma encerrando nos próximos 2 dias.")
            + f'<p style="font-size:12px;color:#5a6b80;margin-top:18px">Abra o site para ver todas: <a href="{SITE}" style="color:#1351b4">{SITE}</a>. '
              f'Dados do PNCP. Confira sempre o edital no portal antes de participar.</p></div></div>')


def montar_resumo():
    ufs = _lista_env("ALERTA_UF", "DF")
    if "BR" in [u.upper() for u in ufs]:
        ufs = ["AC", "AL", "AP", "AM", "BA", "CE", "DF", "ES", "GO", "MA", "MT", "MS", "MG", "PA", "PB", "PR",
               "PE", "PI", "RJ", "RN", "RS", "RO", "RR", "SC", "SP", "SE", "TO"]
    portais = _lista_env("ALERTA_PORTAIS", "Compras.gov.br")
    palavras = [sem_acento(p) for p in _lista_env("ALERTA_PALAVRAS")]
    itens = []
    vistos = set()
    for uf in ufs:
        for x in buscar(uf, list(MODALIDADES_PADRAO))["itens"]:
            if x["id"] not in vistos:
                vistos.add(x["id"])
                itens.append(x)
    agora = time.time()
    ontem = time.strftime("%Y-%m-%dT%H:%M", time.localtime(agora - 86400))
    daqui2 = time.strftime("%Y-%m-%dT%H:%M", time.localtime(agora + 2 * 86400))
    agora_s = time.strftime("%Y-%m-%dT%H:%M", time.localtime(agora))
    hoje_br = time.strftime("%Y-%m-%d", time.gmtime(agora - 3 * 3600))  # data de hoje em Brasília

    cats = _lista_env("ALERTA_CATEGORIAS")
    so_produto = os.environ.get("ALERTA_TIPO", "produto").lower().startswith("prod")

    def passa(x):
        if (x.get("encerramento") or "9")[:10] <= hoje_br:
            return False  # encerra hoje: não dá mais tempo de participar
        if so_produto and x.get("tipo") == "Serviço":
            return False
        if portais and x["portal"] not in portais:
            return False
        if cats and not any(c in cats for c in x.get("categorias", [])):
            return False
        texto = sem_acento(x["objeto"] + " " + x["orgao"] + " " + x["unidade"])
        return not palavras or any(p in texto for p in palavras)

    sel = [x for x in itens if passa(x)]
    novas = sorted([x for x in sel if (x.get("publicacao") or "") >= ontem], key=lambda x: x.get("encerramento") or "9")
    urgentes = sorted([x for x in sel if agora_s <= (x.get("encerramento") or "") <= daqui2], key=lambda x: x.get("encerramento") or "9")
    return novas, urgentes, ufs, portais, _lista_env("ALERTA_PALAVRAS")


def enviar_email(assunto, html, para=None):
    chave = os.environ.get("RESEND_API_KEY", "")
    para = para or os.environ.get("ALERTA_EMAIL", "")
    if not chave or not para:
        raise RuntimeError("Faltam RESEND_API_KEY ou ALERTA_EMAIL nas configurações do Render.")
    remetente = os.environ.get("EMAIL_REMETENTE", "SigaLicita <onboarding@resend.dev>")  # para assinantes: domínio verificado no Resend
    corpo = json.dumps({"from": remetente, "to": [x.strip() for x in str(para).split(",") if x.strip()],
                        "subject": assunto, "html": html}).encode("utf-8")
    req = urllib.request.Request("https://api.resend.com/emails", data=corpo, method="POST",
                                 headers={"Authorization": "Bearer " + chave, "Content-Type": "application/json",
                                          "User-Agent": UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.status


# ===== Banco de dados (Supabase). No Render: SUPABASE_URL e SUPABASE_KEY (chave secreta, só no servidor).
def _sb_ligado():
    return bool(os.environ.get("SUPABASE_URL", "").strip() and os.environ.get("SUPABASE_KEY", "").strip())


def _sb(metodo, caminho, corpo=None, prefer=None):
    """Chama a API do Supabase (PostgREST). caminho ex.: 'alertas?usuario=eq.x@y.com'."""
    base = os.environ.get("SUPABASE_URL", "").strip().rstrip("/")
    chave = os.environ.get("SUPABASE_KEY", "").strip()
    cab = {"apikey": chave, "Content-Type": "application/json", "Accept": "application/json"}
    if chave.startswith("eyJ"):  # chave antiga (JWT) também precisa ir no Authorization
        cab["Authorization"] = "Bearer " + chave
    if prefer:
        cab["Prefer"] = prefer
    dados = json.dumps(corpo).encode() if corpo is not None else None
    req = urllib.request.Request(f"{base}/rest/v1/{caminho}", data=dados, headers=cab, method=metodo)
    with urllib.request.urlopen(req, timeout=20) as r:
        txt = r.read().decode() or "null"
    return json.loads(txt)


def _email_dono():
    """Por enquanto o site tem uma dona só; quando tiver assinantes, cada login terá o seu e-mail."""
    return (os.environ.get("ALERTA_EMAIL", "") or _usuario_site() or "dona").split(",")[0].strip().lower()


CAMPOS_ALERTA = ("nome", "palavras", "categoria", "ufs", "tipo", "portais", "modalidades", "valor", "ligado")


def _limpar_alerta(a):
    lista = lambda v: [str(x).strip()[:60] for x in (v or []) if str(x).strip()][:30]
    return {"nome": str(a.get("nome") or "Alerta").strip()[:80], "palavras": lista(a.get("palavras")),
            "categoria": "|".join(c.strip() for c in str(a.get("categoria") or "").split("|") if c.strip())[:500], "ufs": [u for u in lista(a.get("ufs")) if len(u) == 2],
            "tipo": a.get("tipo") if a.get("tipo") in ("Produto", "Serviço") else "", "portais": lista(a.get("portais")),
            "modalidades": sorted({int(m) for m in (a.get("modalidades") or []) if str(m).isdigit()})[:12],
            "valor": max(0.0, float(a.get("valor") or 0)), "ligado": bool(a.get("ligado", True))}


def alertas_listar(email):
    return _sb("GET", "alertas?usuario=eq." + urllib.parse.quote(email) + "&order=id.asc&select=id," + ",".join(CAMPOS_ALERTA))


def alertas_acao(email, pedido):
    acao = pedido.get("acao")
    if acao == "salvar":
        a = _limpar_alerta(pedido.get("alerta") or {})
        if not a["palavras"] and not a["categoria"]:
            raise ValueError("Coloque pelo menos uma palavra ou escolha uma categoria.")
        _sb("POST", "usuarios?on_conflict=email", {"email": email}, "resolution=ignore-duplicates,return=minimal")
        aid = (pedido.get("alerta") or {}).get("id")
        if aid:
            a["atualizado"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            _sb("PATCH", f"alertas?id=eq.{int(aid)}&usuario=eq.{urllib.parse.quote(email)}", a, "return=minimal")
        else:
            _sb("POST", "alertas", dict(a, usuario=email), "return=minimal")
    elif acao == "ligar":
        _sb("PATCH", f"alertas?id=eq.{int(pedido['id'])}&usuario=eq.{urllib.parse.quote(email)}", {"ligado": bool(pedido.get("ligado"))}, "return=minimal")
    elif acao == "apagar":
        _sb("DELETE", f"alertas?id=eq.{int(pedido['id'])}&usuario=eq.{urllib.parse.quote(email)}", None, "return=minimal")
    else:
        raise ValueError("ação desconhecida")
    return alertas_listar(email)


def _bate_alerta(x, a):
    if a.get("ufs") and x.get("uf") not in a["ufs"]:
        return False
    if a.get("tipo") and (x.get("tipo") or "Produto") != a["tipo"]:
        return False
    if a.get("portais") and x.get("portal") not in a["portais"]:
        return False
    if a.get("modalidades") and x.get("modalidade") not in a["modalidades"]:
        return False
    if float(a.get("valor") or 0) and not (x.get("valor") or 0) >= float(a["valor"]):
        return False
    texto = sem_acento(x.get("objeto", "") + " " + x.get("orgao", "") + " " + x.get("unidade", ""))
    pal = [sem_acento(p).strip() for p in a.get("palavras") or [] if p.strip()]
    if pal and any(re.search(r"(?<![a-z])" + re.escape(p), texto) for p in pal):
        return True
    cats = [c for c in str(a.get("categoria") or "").split("|") if c]
    return any(c in (x.get("categorias") or []) for c in cats)


def montar_resumo_alertas(alertas):
    """Como montar_resumo, mas só com o que bate com os alertas ligados da pessoa."""
    todas = ["AC", "AL", "AP", "AM", "BA", "CE", "DF", "ES", "GO", "MA", "MT", "MS", "MG", "PA", "PB", "PR",
             "PE", "PI", "RJ", "RN", "RS", "RO", "RR", "SC", "SP", "SE", "TO"]
    ufs = sorted({u for a in alertas for u in a.get("ufs") or []}) if all(a.get("ufs") for a in alertas) else todas
    itens, vistos = [], set()
    for uf in ufs:
        for x in buscar(uf, list(MODALIDADES_PADRAO))["itens"]:
            if x["id"] not in vistos:
                vistos.add(x["id"])
                itens.append(x)
    agora = time.time()
    ontem = time.strftime("%Y-%m-%dT%H:%M", time.localtime(agora - 86400))
    daqui2 = time.strftime("%Y-%m-%dT%H:%M", time.localtime(agora + 2 * 86400))
    agora_s = time.strftime("%Y-%m-%dT%H:%M", time.localtime(agora))
    hoje_br = time.strftime("%Y-%m-%d", time.gmtime(agora - 3 * 3600))
    sel = []
    for x in itens:
        if (x.get("encerramento") or "9")[:10] <= hoje_br:
            continue
        nomes = [a["nome"] for a in alertas if _bate_alerta(x, a)]
        if nomes:
            sel.append(dict(x, categorias=list(x.get("categorias", [])) + ["🔔 " + n for n in nomes]))
    novas = sorted([x for x in sel if (x.get("publicacao") or "") >= ontem], key=lambda x: x.get("encerramento") or "9")
    urgentes = sorted([x for x in sel if agora_s <= (x.get("encerramento") or "") <= daqui2], key=lambda x: x.get("encerramento") or "9")
    filtro = "Seus alertas: " + ", ".join(a["nome"] for a in alertas)
    return novas, urgentes, ufs if ufs != todas else ["Brasil"], filtro


def _hoje_br():
    return time.strftime("%Y-%m-%d", time.gmtime(time.time() - 3 * 3600))


def _ja_enviado_hoje(email):
    """Guardado no banco: mesmo se o site reiniciar, não manda duas vezes no mesmo dia."""
    try:
        r = _sb("GET", "usuarios?email=eq." + urllib.parse.quote(email) + "&select=ultimo_resumo")
        return bool(r) and str(r[0].get("ultimo_resumo") or "")[:10] == _hoje_br()
    except Exception:
        return False


def _marcar_enviado(email):
    try:
        _sb("POST", "usuarios?on_conflict=email", {"email": email}, "resolution=ignore-duplicates,return=minimal")
        _sb("PATCH", "usuarios?email=eq." + urllib.parse.quote(email), {"ultimo_resumo": _hoje_br()}, "return=minimal")
    except Exception:
        pass


def _resumo_alertas(email, alertas, para=None):
    novas, urgentes, ufs, filtro = montar_resumo_alertas(alertas)
    if not novas and not urgentes:
        assunto = "SigaLicita: nenhuma licitação nova nos seus alertas hoje"
    else:
        assunto = f"SigaLicita: {len(novas)} nova{'s' if len(novas) != 1 else ''} nos seus alertas · {len(urgentes)} encerrando em 2 dias"
    enviar_email(assunto, _html_email(novas, urgentes, ufs, [], [], filtro), para or email)
    return len(novas), len(urgentes)


def tarefa_email(forcar=False):
    _envio["rodando"] = True
    try:
        dona, enviados, erros, nn, nu = _email_dono(), 0, [], 0, 0
        # 1) a dona
        if not (_sb_ligado() and not forcar and _ja_enviado_hoje(dona)):
            alertas = []
            if _sb_ligado():
                try:
                    alertas = [x for x in alertas_listar(dona) if x.get("ligado")]
                except Exception as e:
                    # banco fora do ar: NÃO manda o resumo aleatório; a próxima chamada do agendador tenta de novo
                    raise RuntimeError("o banco de dados não respondeu; tento de novo na próxima chamada (" + erro_txt(e)[:80] + ")")
            if alertas:
                nn, nu = _resumo_alertas(dona, alertas, os.environ.get("ALERTA_EMAIL", ""))
            else:
                novas, urgentes, ufs, portais, palavras = montar_resumo()
                nn, nu = len(novas), len(urgentes)
                assunto = f"SigaLicita: {nn} nova{'s' if nn != 1 else ''} · {nu} encerrando em 2 dias ({', '.join(ufs)})"
                enviar_email(assunto, _html_email(novas, urgentes, ufs, portais, palavras))
            if _sb_ligado():
                _marcar_enviado(dona)
            enviados += 1
        # 2) cada assinante em dia, com alertas ligados
        if _sb_ligado():
            try:
                for u in contas_listar():
                    if u["email"] == dona or _situacao(u)["bloqueado"] or (not forcar and str(u.get("ultimo_resumo") or "")[:10] == _hoje_br()):
                        continue
                    try:
                        al = [x for x in alertas_listar(u["email"]) if x.get("ligado")]
                        if al:
                            _resumo_alertas(u["email"], al)
                            _marcar_enviado(u["email"])
                            enviados += 1
                    except Exception as e:
                        erros.append(u["email"] + ": " + erro_txt(e)[:80])
            except Exception as e:
                erros.append("lista de assinantes: " + erro_txt(e)[:80])
        _envio["ultimo"] = time.strftime("%d/%m/%Y %H:%M") + f" · enviado para {enviados} pessoa(s) (o seu: {nn} novas, {nu} urgentes)" + (" · falhas: " + "; ".join(erros[:5]) if erros else "")
        _envio["dia"] = time.strftime("%Y-%m-%d")
    except Exception as e:
        _envio["ultimo"] = time.strftime("%d/%m/%Y %H:%M") + " · ERRO: " + erro_txt(e)
    finally:
        _envio["rodando"] = False


PAGINA = r"""<!doctype html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<script>try{if(localStorage.getItem("siga_tema")==="claro")document.documentElement.setAttribute("data-theme","light")}catch(e){}</script>
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Busca Licitações</title>
<link rel="icon" type="image/png" sizes="64x64" href="data:image/png;base64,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">
<link rel="apple-touch-icon" href="data:image/png;base64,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">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@400;500;600;700;800&family=JetBrains+Mono:wght@500;600&display=swap">
<style>
/* Layout: cabeçalho com logo, barra de busca, filtros à esquerda e cartões de licitação à direita */
:root{
  --bg:#0d1422; --surf:#151f32; --surf2:#1b2740; --line:#26344f; --line2:#31415f;
  --ink:#e8eef8; --muted:#94a3bb; --dim:#6b7a93;
  --accent:#38bdf8; --accent-ink:#06243a; --accent-soft:#12324a;
  --gold:#e6b032; --gold-soft:#3a2c0c;
  --good:#3ecf8e; --good-bg:#0f2e24; --warn:#f5b94a; --warn-bg:#33270f; --bad:#f6766f; --bad-bg:#371a1c;
  --font:"Plus Jakarta Sans",system-ui,-apple-system,"Segoe UI",sans-serif; --mono:"JetBrains Mono",ui-monospace,Consolas,monospace;
  color-scheme:dark;
}
/* versão clara (botão da lua no canto) */
:root[data-theme="light"]{
  --bg:#f3f6fb; --surf:#ffffff; --surf2:#eef2f8; --line:#d8e0eb; --line2:#c5d0df;
  --ink:#132033; --muted:#526179; --dim:#7a889e;
  --accent:#0a7fc0; --accent-ink:#ffffff; --accent-soft:#e2f1fb;
  --gold:#7a5300; --gold-soft:#f8ecd0;
  --good:#16803c; --good-bg:#e4f5ea; --warn:#8a4b00; --warn-bg:#fdf1dc; --bad:#c2302f; --bad-bg:#fde8e7;
  color-scheme:light;
}
:root[data-theme="light"] .busca{box-shadow:0 6px 20px rgba(20,40,80,.10)}
:root[data-theme="light"] .modo button[aria-pressed="true"],:root[data-theme="light"] .acoes button.salvar.on,:root[data-theme="light"] .salvar-todas:hover{color:#fff}
:root[data-theme="light"] .aba-op,:root[data-theme="light"] .salvar-todas,:root[data-theme="light"] .acoes a.pag{border-color:#b8913f}
:root[data-theme="light"] .tag.mod{color:#1d5fa8;border-color:#b5cbe6}
:root[data-theme="light"] .tag.srp{color:#6b3fb8;border-color:#d4c3ef}
:root[data-theme="light"] .tag.nos-itens{color:#0a6e9c;border-color:#a9d4ea;background:#e6f4fb}
:root[data-theme="light"] .card,:root[data-theme="light"] article{box-shadow:0 2px 10px rgba(20,40,80,.06)}
.tema{flex:none;width:40px;height:40px;border-radius:50%;border:1px solid var(--line2);background:transparent;color:var(--muted);display:inline-grid;place-items:center;cursor:pointer;padding:0}
.tema:hover{color:var(--ink);border-color:var(--accent)}
.tema svg{width:20px;height:20px}
.marca-clara{display:none!important}
:root[data-theme="light"] .marca:not(.marca-clara){display:none!important}
:root[data-theme="light"] .marca-clara{display:block!important}
*{box-sizing:border-box}
[hidden]{display:none!important}
html{background:var(--bg)}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 var(--font);-webkit-font-smoothing:antialiased}
.wrap{max-width:1240px;margin:0 auto;padding-block:22px 60px;padding-left:max(16px,env(safe-area-inset-left,0px));padding-right:max(16px,env(safe-area-inset-right,0px));display:grid;gap:18px}
a{color:var(--accent)}
:focus-visible{outline:2px solid var(--gold);outline-offset:2px}
button{font-family:inherit}

.top{display:flex;align-items:center;gap:18px;flex-wrap:wrap}
.marca{height:64px;width:auto;max-width:100%;display:block}
.top-t{border-left:1px solid var(--line2);padding-left:18px;min-width:0}
.aba-op,.aba-gasto{white-space:nowrap;flex:none}
@media (min-width:1180px){.top{flex-wrap:nowrap}.top-t{flex:1 1 auto}.top-t p{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}}
.top h1{margin:0;font-size:18px;font-weight:800}
.top p{margin:0;color:var(--muted);font-size:12.5px}

.busca{display:flex;gap:0;background:var(--surf);border:1px solid var(--line2);border-radius:999px;overflow:hidden;box-shadow:0 6px 24px rgba(0,0,0,.25)}
.busca .q{flex:1 1 auto;min-width:0;display:flex;align-items:center;gap:10px;padding:0 18px}
.busca .q svg{color:var(--dim);flex:none}
.busca input{flex:1;min-width:0;border:0;background:transparent;color:var(--ink);font:500 16px var(--font);padding:11px 0}
.busca .q #limpa{flex:none;align-self:center;width:30px;height:30px;padding:0;border-radius:50%;background:transparent;color:var(--dim);cursor:pointer;display:flex;align-items:center;justify-content:center}
.busca .q #limpa svg{display:block}
.busca .q #limpa:hover{background:var(--surf2);color:var(--ink)}
.busca .q #limpa[hidden]{display:none}
.busca input::placeholder{color:var(--dim)}
.busca input:focus{outline:none}
.busca select{border:0;border-left:1px solid var(--line2);background:var(--surf2);color:var(--ink);font:600 14px var(--font);padding:0 14px;max-width:200px}
.busca button{border:0;background:var(--accent);color:var(--accent-ink);font:800 15px var(--font);padding:0 28px;cursor:pointer}
.busca button:disabled{opacity:.6;cursor:wait}

.grade{display:grid;grid-template-columns:270px minmax(0,1fr);gap:20px;align-items:start}
aside{background:var(--surf);border:1px solid var(--line);border-radius:14px;padding:6px 0;position:sticky;top:12px;max-height:calc(100vh - 24px);overflow:auto}
aside details{border-bottom:1px solid var(--line);padding:10px 16px}
aside details:last-child{border-bottom:0}
aside summary{cursor:pointer;font:700 11.5px var(--font);letter-spacing:.08em;text-transform:uppercase;color:var(--muted);list-style:none;display:flex;justify-content:space-between;align-items:center;padding:4px 0}
aside summary::after{content:"▾";font-size:12px}
aside details:not([open]) summary::after{content:"▸"}
aside summary::-webkit-details-marker{display:none}
.opc{display:flex;align-items:center;gap:8px;padding:5px 0;font-size:14px;cursor:pointer}
.opc input{accent-color:var(--gold);width:16px;height:16px;flex:none}
.opc .n{margin-left:auto;font:600 12px var(--mono);color:var(--dim)}
.opc.meu span:first-of-type{font-weight:700}
.sub{font-size:11.5px;color:var(--dim);margin:8px 0 2px;text-transform:uppercase;letter-spacing:.06em}
.mini-bt{background:none;border:0;color:var(--accent);font:600 12.5px var(--font);padding:2px 0;cursor:pointer}
.ordem{display:grid;gap:4px;margin-top:4px}
.ordem button{text-align:left;border:0;background:transparent;color:var(--ink);font:500 14px var(--font);padding:7px 10px;border-radius:8px;cursor:pointer}
.ordem button[aria-pressed="true"]{background:var(--accent);color:var(--accent-ink);font-weight:700}
.data-box{display:grid;gap:8px;margin-top:6px}
.data-box input[type=date]{width:100%;min-width:0;background:var(--bg);border:1px solid var(--line2);border-radius:8px;color:var(--ink);font:600 14px var(--font);padding:8px 10px;color-scheme:dark}
.data-box .modo{display:flex;gap:6px}
.data-box .modo button,.atalhos button{flex:1;font:600 12.5px var(--font);padding:6px 8px;border-radius:8px;border:1px solid var(--line2);background:transparent;color:var(--muted);cursor:pointer}
.ufs{display:flex;flex-wrap:wrap;gap:6px;padding:2px 0 4px}
.ufc{min-width:42px;padding:6px 8px;border-radius:8px;border:1px solid var(--line2);background:transparent;color:var(--ink);font:600 13px var(--font);cursor:pointer;position:relative}
.ufc:hover{border-color:var(--accent)}
.ufc[aria-pressed="true"],.ufc.uf-ok{background:var(--accent);border-color:var(--accent);color:var(--accent-ink)}
.ufc.br{padding:6px 12px}
.ufc.uf-carr[aria-pressed="true"]{opacity:.55}
.ufc.uf-erro{border-color:var(--bad);color:var(--bad)}
.ufc.uf-erro[aria-pressed="true"]{background:var(--bad);border-color:var(--bad);color:#2a0d0c}
.uf-info{font-size:11.5px;color:var(--muted);margin-top:6px;line-height:1.4}
.data-box .modo button[aria-pressed="true"]{background:var(--gold);border-color:var(--gold);color:#241a00}
.atalhos{display:flex;gap:6px;flex-wrap:wrap}
.atalhos button{flex:0 0 auto}
.atalhos button:hover,.data-box .modo button:hover{border-color:var(--accent);color:var(--ink)}
.vals{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-top:6px}
.vals input{width:100%;min-width:0;background:var(--bg);border:1px solid var(--line2);border-radius:8px;color:var(--ink);font:500 13.5px var(--font);padding:8px}

.res{display:grid;gap:12px;min-width:0}
.cab{display:flex;gap:10px;align-items:baseline;flex-wrap:wrap;color:var(--muted)}
.cab b{color:var(--ink);font-size:17px}
.cab .at{margin-left:auto;font-size:12.5px;color:var(--dim)}
.cab .salvar-todas+.at{margin-left:4px}
.lat-logo{display:none}.lat-pe{display:none}@media (max-width:899px){.salva-cab{display:none}}
.aviso{background:var(--warn-bg);border:1px solid #6e5317;border-radius:10px;padding:10px 14px;font-size:13.5px}
.erro{background:var(--bad-bg);border:1px solid #7a2f2f;border-radius:10px;padding:12px 16px}

.card{background:var(--surf);border:1px solid var(--line);border-radius:14px;padding:16px 18px;display:grid;grid-template-columns:minmax(0,1fr) 220px;gap:10px 22px}
.card:hover{border-color:var(--line2)}
.card.meu{border-left:4px solid var(--gold)}
.tags{display:flex;gap:6px;flex-wrap:wrap;grid-column:1}
.tag{font:600 12px var(--font);padding:3px 9px;border-radius:7px;border:1px solid var(--line2);color:var(--muted);background:var(--surf2);white-space:nowrap}
.tag.num{font-family:var(--mono);color:var(--ink)}
.tag.mod{color:#9cc8ff;border-color:#2b4a74;background:transparent}
.tag.srp{color:#c9a7ff;border-color:#4b3a74;background:transparent}
.tag.prazo{color:var(--warn);border-color:#6e5317;background:transparent}
.tag.prazo.urg{color:var(--bad);border-color:#7a2f2f;background:transparent}
.tag.portal{color:var(--muted)}
.tag.portal.meu{color:var(--gold);border-color:#7a5a12;background:var(--gold-soft)}
.tag.cat{color:var(--muted);border-color:var(--line2);background:transparent}
.tag.assist{color:#ffb4a8;border-color:#7a2f2f;background:transparent;font-weight:700}
.selo-cg{display:inline-flex;align-items:center;gap:6px;font:800 12px var(--font);padding:3px 10px 3px 4px;border-radius:7px;background:#1351b4;color:#fff;border:1px solid #2a6bd1;white-space:nowrap;letter-spacing:.01em}
.selo-cg i{display:inline-grid;place-items:center;width:18px;height:18px;border-radius:5px;background:#ffcd07;color:#0c326f;font-style:normal}
.selo-cg i svg{display:block}
.selo-cg em{font-style:normal;color:#ffcd07}
.selo-p{display:inline-flex;align-items:center;font:800 12px var(--font);padding:3px 10px;border-radius:7px;color:#fff;white-space:nowrap;letter-spacing:.01em}
.selo-mg{background:#c8102e;border:1px solid #e23a52}
.selo-cld{background:#0e8ec9;border-color:#38b1e6}.selo-cld i{background:#fff;color:#0e8ec9}
.custo{display:inline-block;font:700 10.5px var(--font);padding:1px 7px;border-radius:999px;vertical-align:1px;white-space:nowrap}
.custo.gratis{color:#4ade80;background:rgba(74,222,128,.12);border:1px solid rgba(74,222,128,.35)}
.custo.pago{color:#fb923c;background:rgba(251,146,60,.12);border:1px solid rgba(251,146,60,.4)}
.selo-cbb{background:#fcfc30;border-color:#e6e600;color:#003da5}.selo-cbb i{background:#003da5;color:#fcfc30}
.selo-cpp{background:#e56a17;border-color:#f08a3c}.selo-cpp i{background:#fff;color:#e56a17}
.selo-csl{background:#1a8a43;border-color:#2fa85c}.selo-csl i{background:#fff;color:#1a8a43}
.selo-cmg{background:#c8102e;border-color:#e23a52}.selo-cmg i{background:#fff;color:#c8102e}.selo-cmg em{color:#fff}
.selo-go{background:#13873f;border:1px solid #2aa95a}
.selo-ld{background:#0e8ec9;border:1px solid #38b1e6}
.corpo{grid-column:1;min-width:0}
.corpo h3{margin:4px 0 2px;font-size:16px;font-weight:800;text-transform:uppercase;letter-spacing:.01em;overflow-wrap:anywhere}
.obj{color:var(--muted);font-size:14px;margin:0;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;cursor:pointer;overflow-wrap:anywhere}
.obj.aberto{-webkit-line-clamp:unset;display:block}
.loc{font-size:12.5px;color:var(--dim);margin-top:6px}
.lado{grid-column:2;grid-row:1 / span 2;display:grid;grid-template-columns:1fr;gap:10px;align-content:start;border-left:1px solid var(--line);padding-left:18px}
.lado span{display:block;font:700 10.5px var(--font);letter-spacing:.08em;text-transform:uppercase;color:var(--dim)}
.lado b{font:600 15px var(--mono);font-variant-numeric:tabular-nums}
.lado .ate b{color:var(--bad)}
.lado .ate b.ok{color:var(--ink)}
.acoes{grid-column:1 / -1;display:flex;gap:8px;flex-wrap:wrap;border-top:1px solid var(--line);padding-top:10px}
.acoes a,.acoes button{font:600 13px var(--font);padding:6px 12px;border-radius:8px;border:1px solid var(--line2);color:var(--ink);background:transparent;text-decoration:none;cursor:pointer}
.acoes a.pri{background:transparent;border-color:var(--accent);color:var(--accent)}
.acoes a.pag{color:var(--gold);border-color:#7a5a12}
.acoes a.pag{display:inline-flex;align-items:center;gap:6px}.ic-score{width:17px;height:17px;flex:none}
.conta .quem{display:inline-flex;align-items:center;gap:10px;color:inherit;text-decoration:none;border:0;padding:0}.conta .quem:hover b{color:var(--accent)}
.conta .av{display:inline-grid;place-items:center;width:32px;height:32px;border-radius:50%;background:var(--accent-soft);color:var(--accent);font:800 12px var(--font);letter-spacing:.02em;flex:none}
.acoes button.salvar{color:var(--ink)}
.acoes button.salvar.on{background:var(--gold);border-color:var(--gold);color:#241a00}
.acoes button.remover{color:var(--bad);border-color:#7a2f2f}
.remover-todas{margin-left:auto;font:700 13px var(--font);padding:6px 14px;border-radius:999px;border:1px solid #7a2f2f;background:transparent;color:var(--bad);cursor:pointer;white-space:nowrap}
.remover-todas:hover{background:rgba(229,72,77,.12)}
.salvar-todas{margin-left:auto;font:700 13px var(--font);padding:6px 14px;border-radius:999px;border:1px solid #7a5a12;background:transparent;color:var(--gold);cursor:pointer;white-space:nowrap}
.salvar-todas:hover{background:var(--gold);color:#241a00}
.salvar-todas.feito{cursor:default;opacity:.8}
.salvar-todas.feito:hover{background:transparent;color:var(--gold)}
.salvar-todas.ic{display:inline-flex;align-items:center;gap:6px;padding:6px 12px}
.salvar-todas.ic.feito{padding:6px 9px}
.salvar-todas.ic svg{width:18px;height:18px}
.salvar-todas.ic b{font-size:13px}
.ja-salva{display:inline-flex;align-items:center;font:700 13px var(--font);padding:6px 12px;border-radius:8px;color:var(--gold);background:var(--gold-soft);border:1px solid #7a5a12;cursor:default}
.conta{margin-left:auto;align-self:center;display:inline-flex;align-items:center;gap:10px;font-size:14px;color:var(--muted);white-space:nowrap}
.conta b{color:var(--ink);font-weight:700}
.conta a{color:var(--muted);text-decoration:none;border:1px solid var(--line2);border-radius:999px;padding:7px 14px;font-weight:600}
.conta a:hover{color:var(--bad);border-color:#7a2f2f}
.conta+.aba-op{margin-left:12px}
@media (max-width:560px){.conta{margin-left:0;width:100%;justify-content:flex-end}.conta+.aba-op{margin-left:auto}}
.aba-op{margin-left:auto;align-self:center;display:inline-flex;align-items:center;gap:8px;font:700 14px var(--font);padding:9px 16px;border-radius:999px;border:1px solid #7a5a12;background:transparent;color:var(--gold);cursor:pointer}
.aba-op b{display:inline-grid;place-items:center;min-width:22px;height:22px;padding:0 6px;border-radius:999px;border:1px solid #7a5a12;color:var(--gold);font-size:12px}
.aba-op[aria-pressed="true"]{background:transparent;border-color:var(--gold);color:var(--gold)}
.aba-op[aria-pressed="true"] b{background:transparent;border-color:var(--gold);color:var(--gold)}
.tag.nos-itens{color:#7dd3fc;border-color:#1e5a7a;background:#0c2a3d}
.tag.encerrada{color:var(--bad);border-color:#7a2f2f;background:var(--bad-bg)}
.nota{display:inline-flex;align-items:center;gap:7px;font:700 13px var(--font);padding:6px 12px;border-radius:8px;border:1px solid var(--line2);color:var(--muted);text-decoration:none;white-space:nowrap}
.nota b{font:800 13px var(--mono)}
.nota .pt{width:9px;height:9px;border-radius:50%;background:var(--dim);flex:none}
.nota.bom{color:var(--good);border-color:#1f6b4c;background:var(--good-bg)}.nota.bom .pt{background:var(--good)}
.nota.regular{color:var(--warn);border-color:#6e5317;background:var(--warn-bg)}.nota.regular .pt{background:var(--warn)}
.nota.ruim{color:var(--bad);border-color:#7a2f2f;background:var(--bad-bg)}.nota.ruim .pt{background:var(--bad)}
.nota.esp .pt{animation:pisca 1s ease-in-out infinite}
@keyframes pisca{50%{opacity:.25}}
@media (prefers-reduced-motion:reduce){.nota.esp .pt{animation:none}}
.acoes a:hover,.acoes button:hover{border-color:var(--accent)}
.det{grid-column:1 / -1;border-top:1px dashed var(--line2);padding-top:12px;display:grid;gap:12px;min-width:0}
.det h4{margin:0 0 6px;font-size:13px;text-transform:uppercase;letter-spacing:.06em;color:var(--muted)}
.docs{display:grid;gap:6px}
.doc{display:flex;gap:10px;align-items:center;background:var(--surf2);border:1px solid var(--line);border-radius:10px;padding:8px 12px;text-decoration:none;color:var(--ink);min-width:0}
.doc:hover{border-color:var(--accent)}
.doc svg{flex:none;color:var(--gold)}
.doc span{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.doc small{margin-left:auto;color:var(--dim);font-size:12px;white-space:nowrap}
.dados{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:10px 18px;background:var(--surf2);border:1px solid var(--line);border-radius:10px;padding:12px 14px}
.dados div{min-width:0}
.dados span{display:block;font:700 10.5px var(--font);letter-spacing:.07em;text-transform:uppercase;color:var(--dim)}
.dados b{font-weight:600;font-size:13.5px;overflow-wrap:anywhere}
.dados b.m{font-family:var(--mono);font-size:12.5px}
.txt{margin:0;color:var(--ink);font-size:14px;white-space:pre-wrap;overflow-wrap:anywhere}
.marcar-item{display:block;margin:6px auto 0;width:17px;height:17px;accent-color:var(--gold);cursor:pointer}
tr.escolhido td{background:var(--gold-soft)}
.copiar{font:600 11px var(--font);padding:2px 8px;border-radius:6px;background:transparent;border:1px solid var(--line2);color:var(--accent);margin-left:6px;cursor:pointer;white-space:nowrap}
.copiar:hover{border-color:var(--accent)}
.copiar.ok{color:#4ade80;border-color:currentColor}
.tipo{font:600 11px var(--font);padding:1px 7px;border-radius:6px;background:var(--surf2);border:1px solid var(--line2);color:var(--muted);margin-left:6px;white-space:nowrap}
.bts{display:flex;gap:8px;flex-wrap:wrap}
.bts button{font:600 13px var(--font);padding:6px 12px;border-radius:8px;border:1px solid var(--line2);color:var(--ink);background:transparent;cursor:pointer}
.bts button:hover{border-color:var(--accent)}
.tw{overflow-x:auto;border:1px solid var(--line);border-radius:10px}
.tw table{border-collapse:collapse;width:100%;font-size:13.5px;font-variant-numeric:tabular-nums}
.tw th,.tw td{padding:8px 10px;border-bottom:1px solid var(--line);text-align:right;vertical-align:top}
.tw th{font-size:11px;text-transform:uppercase;letter-spacing:.05em;color:var(--dim);background:var(--surf2);white-space:nowrap}
.tw td.d{text-align:left;min-width:260px;color:var(--ink)}
.tw td.d small{display:block;color:var(--dim)}
.tw tr:last-child td{border-bottom:0}
.tw tfoot td{font-weight:700;background:var(--surf2)}
.corpo h3 a,.obj a{color:inherit;text-decoration:none}
.corpo h3 a:hover,.obj a:hover{color:var(--accent);text-decoration:underline}
.pg{display:grid;gap:18px;min-width:0}
.aba-gasto{margin-left:auto;align-self:center;display:inline-flex;align-items:center;gap:6px;font:700 14px var(--font);padding:9px 16px;border-radius:999px;border:1px solid var(--line2);color:var(--accent);text-decoration:none;white-space:nowrap}
.aba-gasto:hover{border-color:var(--accent)}
.aba-gasto .so-pc{margin-left:-2px}
.top .ic{position:relative;flex:none;width:40px;height:40px;padding:0;border-radius:50%;justify-content:center;gap:0}
.top .ic svg{width:20px;height:20px}
.top .aba-op.ic b{position:absolute;top:-7px;right:-9px;min-width:20px;height:20px;padding:0 5px;font-size:11px;background:var(--bg)}
.top .aba-op.ic[aria-pressed="true"] svg{fill:currentColor}
.top .aba-gasto.ic+.aba-op{margin-left:10px}

.aba-gasto+.aba-op{margin-left:10px}
.top .aba-op+.conta{margin-left:14px}
.conta+.aba-gasto{margin-left:12px}
.g-tit{margin:0;display:flex;align-items:center;gap:12px}
.g-ico{flex:none;width:38px;height:38px;border-radius:11px;background:var(--accent-soft);color:var(--accent);display:grid;place-items:center}.g-ico svg{width:24px!important;height:24px!important}
.g-busca{display:flex;gap:10px;flex-wrap:wrap}.g-busca input{flex:1;min-width:220px;padding:12px 14px;border-radius:10px;border:1px solid var(--line2);background:var(--surf);color:var(--ink);font:500 15px var(--font)}
.g-busca button{border:0;border-radius:10px;background:var(--accent);color:var(--accent-ink);font:800 15px var(--font);padding:12px 24px;cursor:pointer}
.g-chips{display:flex;flex-wrap:wrap;gap:8px}
.g-chip{font:600 13px var(--font);padding:6px 12px;border-radius:999px;border:1px solid var(--line2);background:transparent;color:var(--ink);cursor:pointer}
.g-chip:hover,.g-chip.on{border-color:var(--accent);color:var(--accent)}
.g-kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px}
.g-kpi{background:var(--surf);border:1px solid var(--line);border-radius:12px;padding:14px 16px}
.g-kpi span{display:block;font:700 10.5px var(--font);letter-spacing:.08em;text-transform:uppercase;color:var(--dim)}
.g-kpi b{display:block;font:700 22px var(--font);margin-top:4px;font-variant-numeric:tabular-nums}.g-kpi b.ouro{color:var(--gold)}
.g-kpi small{color:var(--muted);font-size:12.5px}
.g-barras{display:grid;gap:8px}
.g-lin{display:grid;grid-template-columns:minmax(90px,220px) 1fr auto;gap:10px;align-items:center;font-size:13.5px}
.g-lin .n{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.g-lin .b{height:12px;border-radius:6px;background:var(--surf2);overflow:hidden}.g-lin .b i{display:block;height:100%;background:var(--accent);border-radius:6px}
.g-lin .v{font:600 13px var(--mono);font-variant-numeric:tabular-nums;white-space:nowrap}
.g-anos{display:flex;align-items:flex-end;gap:10px;height:190px;padding-top:24px}
.g-ano{flex:1;display:flex;flex-direction:column;align-items:center;gap:6px;height:100%;justify-content:flex-end;min-width:0}
.g-ano i{display:block;width:100%;max-width:64px;background:var(--gold);border-radius:6px 6px 2px 2px;min-height:2px}
.g-ano small{font:600 11px var(--mono);color:var(--muted);white-space:nowrap}.g-ano span{font:700 12px var(--font)}
.g-dois{display:grid;grid-template-columns:minmax(260px,1fr) 2.2fr;gap:16px}
.g-uf .g-lin{grid-template-columns:34px 1fr auto}
.g-org .g-lin{grid-template-columns:minmax(200px,62%) 1fr auto}
@media (max-width:800px){.g-org .g-lin{grid-template-columns:minmax(0,58%) 1fr auto}}@media(max-width:800px){.g-dois{grid-template-columns:1fr}}
.g-nota{font-size:12.5px;color:var(--muted)}
#g-res td:last-child,#g-res td:nth-last-child(2){white-space:nowrap}
@media (max-width:560px){.top .aba-op+.conta{margin-left:auto;width:auto}}
@media (max-width:560px){.aba-gasto{margin-left:0;padding:8px 12px;font-size:13px}.conta+.aba-gasto{margin-left:0}.aba-gasto+.aba-op{margin-left:auto}.g-chip{font-size:12px;padding:5px 10px}.so-pc{display:none}
.g-kpis{grid-template-columns:1fr 1fr;gap:8px}.g-kpi{padding:10px 12px}.g-kpi b{font-size:18px}
.g-anos{gap:4px}.g-ano small{font-size:9px}.g-ano span{font-size:11px}
.g-lin{grid-template-columns:minmax(40px,42%) 1fr auto;gap:6px;font-size:12.5px}.g-lin .v{font-size:11.5px}}
.abas{display:flex;gap:6px;border-bottom:1px solid var(--line);margin:-2px 0 2px;overflow-x:auto;overflow-y:hidden;scrollbar-width:none}
.abas::-webkit-scrollbar{display:none}
.aba{display:inline-flex;align-items:center;gap:8px;padding:10px 14px;border:0;border-bottom:2px solid transparent;background:none;color:var(--muted);font:700 14px var(--font);text-decoration:none;cursor:pointer;white-space:nowrap;margin-bottom:-1px}
.aba svg{width:18px;height:18px;flex:none}
.aba:hover{color:var(--ink)}
.aba svg{color:var(--accent)}#aba-op svg{color:var(--gold)}
.aba .so-pc{margin-left:-4px}
.aba[aria-current="page"],.aba[aria-pressed="true"]{color:var(--ink);border-bottom-color:var(--accent)}
#aba-op[aria-pressed="true"]{border-bottom-color:var(--gold)}#aba-op[aria-pressed="true"] svg{fill:currentColor}
#aba-op b{display:inline-grid;place-items:center;min-width:20px;height:20px;padding:0 6px;border-radius:999px;border:1px solid #7a5a12;color:var(--gold);font-size:11px}
.salvar-todas.ic svg{width:18px!important;height:18px!important}
#salva-slot{display:flex;align-items:center;padding:0 4px}#salva-slot:empty{display:none}
#salva-slot .salvar-todas{margin-left:0;border:0!important;background:transparent!important;padding:8px 8px;border-radius:8px}
#salva-slot .salvar-todas:hover{background:var(--gold-soft)!important;color:var(--gold)}
@media (max-width:560px){#salva-slot{padding:0}#salva-slot .salvar-todas{padding:8px 2px;gap:3px}#salva-slot .salvar-todas b{font-size:12px}}
/* atendimento (chat) */
#sup-bt{position:fixed;right:22px;bottom:22px;z-index:70;width:58px;height:58px;border-radius:50%;border:0;background:var(--accent);color:var(--accent-ink);display:grid;place-items:center;cursor:pointer;box-shadow:0 8px 24px rgba(0,0,0,.35)}
#sup-bt svg{width:27px;height:27px}#sup-bt b{position:absolute;top:-3px;right:-3px;min-width:21px;height:21px;padding:0 5px;border-radius:999px;background:var(--bad);color:#fff;font-size:11.5px;display:grid;place-items:center;border:2px solid var(--bg)}
#sup-cx{position:fixed;right:22px;bottom:92px;z-index:71;width:370px;max-width:calc(100vw - 32px);height:520px;max-height:calc(100vh - 120px);background:var(--surf);border:1px solid var(--line2);border-radius:18px;box-shadow:0 18px 50px rgba(0,0,0,.45);display:flex;flex-direction:column;overflow:hidden}
#sup-cx[hidden]{display:none}
.sup-top{display:flex;align-items:center;gap:12px;padding:14px 16px;background:var(--surf2);border-bottom:1px solid var(--line)}
.sup-top .av{width:38px;height:38px;border-radius:50%;background:var(--accent-soft);color:var(--accent);display:grid;place-items:center;font-weight:800;flex:none}
.sup-top b{display:block;font-size:15px}.sup-top small{color:var(--muted);font-size:12px}
.sup-top button{margin-left:auto;background:none;border:0;color:var(--muted);cursor:pointer;padding:6px;border-radius:8px}.sup-top button:hover{background:var(--surf);color:var(--ink)}
.sup-msgs{flex:1;overflow-y:auto;padding:14px;display:flex;flex-direction:column;gap:8px}
.sup-m{max-width:82%;padding:9px 12px;border-radius:14px;font-size:14px;line-height:1.45;white-space:pre-wrap;word-wrap:break-word}
.sup-m small{display:block;font-size:10.5px;opacity:.7;margin-top:3px;text-align:right}
.sup-m.eu{align-self:flex-end;background:var(--accent);color:var(--accent-ink);border-bottom-right-radius:4px}
.sup-m.ela{align-self:flex-start;background:var(--surf2);border:1px solid var(--line);border-bottom-left-radius:4px}
.sup-vazio{margin:auto;text-align:center;color:var(--muted);font-size:14px;line-height:1.5;padding:10px 18px}
.sup-env{display:flex;gap:8px;padding:10px;border-top:1px solid var(--line);background:var(--surf)}
.sup-env textarea{flex:1;resize:none;height:44px;max-height:120px;border:1px solid var(--line2);border-radius:12px;background:var(--bg);color:var(--ink);font:14px var(--font);padding:11px 12px}
.sup-env button{flex:none;width:44px;height:44px;border-radius:12px;border:0;background:var(--accent);color:var(--accent-ink);display:grid;place-items:center;cursor:pointer}
.sup-env button:disabled{opacity:.5}
.sup-erro{color:var(--bad);font-size:12.5px;padding:0 12px 8px}
@media (max-width:560px){#sup-bt{right:16px;bottom:16px}#sup-cx{right:16px;left:16px;width:auto;bottom:86px;height:calc(100vh - 110px)}}
/* página de atendimento (dona) */
.at-grade{display:grid;grid-template-columns:320px 1fr;gap:16px;min-height:560px}
.at-lista{background:var(--surf);border:1px solid var(--line);border-radius:16px;overflow-y:auto;max-height:70vh}
.at-c{display:block;width:100%;text-align:left;background:none;border:0;border-bottom:1px solid var(--line);padding:12px 14px;color:var(--ink);cursor:pointer;font:inherit}
.at-c:hover{background:var(--surf2)}.at-c.on{background:var(--accent-soft)}
.at-c .l1{display:flex;align-items:center;gap:8px}.at-c .l1 b{font-size:14px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.at-c .l1 .nmsg{margin-left:auto}
.at-c small{display:block;color:var(--muted);font-size:12px;margin-top:3px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.at-conv{background:var(--surf);border:1px solid var(--line);border-radius:16px;display:flex;flex-direction:column;overflow:hidden;max-height:70vh;min-height:520px}
.at-conv .sup-msgs{min-height:300px}
@media (max-width:800px){.at-grade{grid-template-columns:1fr}.at-lista{max-height:none}}
/* Chat Pregoeiro em janela separada */
html.janela .abas,html.janela .top,html.janela #f,html.janela .voltar,html.janela #sup-bt,html.janela #sup-cx{display:none!important}
html.janela body{padding-left:0!important}html.janela .wrap{padding-top:12px;max-width:none}
/* barra lateral: só ícones; abre com o nome quando passa o mouse (só em tela grande) */
@media (min-width:900px){
  body{padding-left:68px}
  .abas{position:fixed;left:0;top:0;bottom:0;width:68px;z-index:60;flex-direction:column;align-items:stretch;gap:4px;margin:0;padding:16px 10px;border-bottom:0;border-right:1px solid var(--line);background:var(--surf);overflow:hidden;transition:width .18s ease,box-shadow .18s ease}
  .abas:hover{width:250px;box-shadow:8px 0 28px rgba(0,0,0,.35)}
  .aba{position:relative;justify-content:flex-start;gap:14px;margin:0;padding:11px 13px;border:0;border-radius:12px;font-size:0;white-space:nowrap}
  .abas:hover .aba{font-size:14px}
  .aba svg{width:22px;height:22px}
  .aba .so-pc{margin-left:-10px}
  .aba:hover{background:var(--surf2)}
  .aba[aria-current="page"],.aba[aria-pressed="true"]{background:var(--accent-soft);color:var(--ink)}
  #aba-op[aria-pressed="true"]{background:var(--gold-soft)}
  .aba::before{content:"";position:absolute;left:-10px;top:10px;bottom:10px;width:3px;border-radius:0 3px 3px 0;background:transparent}
  .aba[aria-current="page"]::before{background:var(--accent)}#aba-op[aria-pressed="true"]::before{background:var(--gold)}
  #aba-op b,#aba-msg b{position:absolute;top:3px;left:28px;min-width:18px;height:18px;padding:0 4px;font-size:10.5px}#aba-op b{background:var(--surf)}
  .abas:hover #aba-op b,.abas:hover #aba-msg b{position:static;margin-left:auto}
  #salva-slot{display:none!important}
  .lat-pe{margin-top:auto;display:flex;flex-direction:column;gap:4px;padding-top:10px;border-top:1px solid var(--line)}
  .top .conta{display:none!important}
  .lat-conta{display:flex;flex-direction:column;align-items:stretch;gap:4px}
  .lat-conta .quem{display:flex;align-items:center;gap:12px;padding:6px 6px 2px 7px;white-space:nowrap;text-decoration:none;border-radius:12px}.lat-conta .quem:hover{background:var(--surf2)}
  .lat-conta .av{display:inline-grid;place-items:center;width:34px;height:34px;border-radius:50%;background:var(--accent-soft);color:var(--accent);font:800 12px var(--font);flex:none}
  .lat-conta b{font-size:0;color:var(--ink);font-weight:700;overflow:hidden;text-overflow:ellipsis}
  .lat-conta .sair{color:var(--muted)}.lat-conta .sair svg{color:var(--muted)}
  .lat-conta .sair:hover{color:var(--bad);background:var(--bad-bg)}.lat-conta .sair:hover svg{color:var(--bad)}
  .abas:hover .lat-conta b{font-size:14px}
  .lat-logo{display:flex;align-items:center;gap:10px;padding:0 0 14px 3px;margin-bottom:6px;border-bottom:1px solid var(--line);text-decoration:none;white-space:nowrap}
  .lat-logo img{width:40px;height:auto;flex:none}
  .lat-logo .lg-cla{display:none}:root[data-theme="light"] .lat-logo .lg-cla{display:block}:root[data-theme="light"] .lat-logo .lg-esc{display:none}
  .lat-logo .lg-nome{display:none}.lat-logo .lg-nome img{width:auto;height:27px}
  .abas:hover .lat-logo .lg-nome{display:block}
  .top .marca,:root[data-theme] .top .marca{display:none!important}
  .top-t{border-left:0;padding-left:0}
  .cab .salva-cab{display:inline-flex;margin-left:auto}.cab .salva-cab+.at{margin-left:6px}
  .cab .salva-cab .salvar-todas{margin-left:0;border:0!important;background:transparent!important;padding:4px 8px;border-radius:8px}
  .cab .salva-cab .salvar-todas:hover{background:var(--gold-soft)!important;color:var(--gold)}
}
@media (max-width:560px){.abas{gap:0}.aba{flex:1 1 auto;justify-content:center;padding:10px 4px;font-size:13px;gap:5px}.aba svg{width:16px;height:16px}#aba-op b{min-width:18px;height:18px;padding:0 4px}}
.ok-bv{background:var(--good-bg);border:1px solid var(--good);color:var(--good);border-radius:12px;padding:12px 16px;font-weight:600;margin-top:10px}
.al-lista{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:12px}
.al{background:var(--surf);border:1px solid var(--line);border-left:4px solid var(--accent);border-radius:12px;padding:14px 16px;display:grid;gap:8px}
.al.off{border-left-color:var(--line2);opacity:.65}
.al-top{display:flex;align-items:center;gap:10px}.al-top b{font-size:15.5px}
.al-top .sw{margin-left:auto}
.al-chips{display:flex;flex-wrap:wrap;gap:6px}
.al-chips span{font:600 12px var(--font);padding:3px 9px;border-radius:999px;background:var(--surf2);border:1px solid var(--line2);color:var(--ink)}
.al-chips span.k{color:var(--accent);border-color:var(--accent-soft)}
.al-info{font-size:12.5px;color:var(--muted)}
.al-ac{display:flex;gap:8px}.al-ac button{font:600 12.5px var(--font);padding:5px 12px;border-radius:999px;border:1px solid var(--line2);background:transparent;color:var(--muted);cursor:pointer}
.al-ac button:hover{color:var(--ink);border-color:var(--muted)}.al-ac button.del:hover{color:var(--bad);border-color:var(--bad)}
.sw{position:relative;width:38px;height:22px;flex:none}.sw input{opacity:0;width:0;height:0}.sw i{position:absolute;inset:0;border-radius:999px;background:var(--line2);cursor:pointer;transition:.15s}
.sw i:before{content:"";position:absolute;left:3px;top:3px;width:16px;height:16px;border-radius:50%;background:#fff;transition:.15s}.sw input:checked+i{background:var(--good)}.sw input:checked+i:before{transform:translateX(16px)}
.al-form{display:grid;gap:12px}
.al-form label{display:grid;gap:5px;font:700 11px var(--font);letter-spacing:.06em;text-transform:uppercase;color:var(--dim)}
.al-form input[type=text],.al-form select{padding:10px 12px;border-radius:10px;border:1px solid var(--line2);background:var(--bg);color:var(--ink);font:500 14px var(--font);text-transform:none;letter-spacing:0}
.al-form .dica{font:500 12px var(--font);text-transform:none;letter-spacing:0;color:var(--muted)}
.al-ufs{display:flex;flex-wrap:wrap;gap:6px}.al-ufs button{font:700 12px var(--font);min-width:40px;padding:6px 8px;border-radius:8px;border:1px solid var(--line2);background:transparent;color:var(--muted);cursor:pointer}
.al-ufs button[aria-pressed=true]{background:var(--accent);border-color:var(--accent);color:var(--accent-ink)}
.al-cats button{padding:7px 12px;font-size:12.5px}
.al-dois{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:12px}
.al-ac .al-bt,.al-bt{justify-self:start;border:0;border-radius:10px;background:var(--accent);color:var(--accent-ink);font:800 14px var(--font);padding:11px 22px;cursor:pointer}
.al-ac .al-bt:hover{color:var(--accent-ink);filter:brightness(1.08)}
.al-novo{justify-self:start;font:700 14px var(--font);padding:9px 16px;border-radius:999px;border:1px dashed var(--accent);background:transparent;color:var(--accent);cursor:pointer}
.nmsg[hidden]{display:none!important}
.nmsg{display:inline-grid;place-items:center;min-width:20px;height:20px;padding:0 6px;border-radius:999px;background:var(--bad);color:#fff;font-size:11px}
.mg-agora{display:flex;align-items:center;gap:12px;background:var(--bad-bg);border:1px solid var(--bad);border-radius:12px;padding:12px 16px;color:var(--ink)}
.mg-agora b.t{font:700 22px var(--mono);color:var(--bad)}
.mg{display:grid;grid-template-columns:340px 1fr;gap:16px;align-items:start}
.mg-lista{display:grid;gap:10px}
.mg-c{background:var(--surf);border:1px solid var(--line);border-left:4px solid var(--line2);border-radius:12px;padding:12px 14px;cursor:pointer;display:grid;gap:4px;text-align:left;color:inherit;font:inherit}
.mg-c:hover{border-color:var(--accent)}.mg-c.on{border-color:var(--accent);border-left-color:var(--accent);background:var(--surf2)}
.mg-c.novo{border-left-color:var(--bad)}
.mg-c .l1{display:flex;align-items:center;gap:8px}.mg-c .l1 b{font-size:14px}.mg-c .l1 .nmsg{margin-left:auto}
.mg-c .org{font-size:12px;color:var(--muted)}.mg-c .ult{font-size:12.5px;color:var(--ink);opacity:.85;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.mg-c .qd{font:600 11px var(--mono);color:var(--dim)}
.mg-chat{background:var(--surf);border:1px solid var(--line);border-radius:14px;display:flex;flex-direction:column;min-height:520px}
.mg-cab{padding:14px 18px;border-bottom:1px solid var(--line);display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.mg-cab h3{margin:0;font-size:16px}.mg-rel{font:800 13.5px var(--mono);color:var(--gold);background:var(--gold-soft);border-radius:999px;padding:4px 11px;white-space:nowrap}.mg-rel.urg{color:#fff;background:var(--bad);animation:pisca 1s infinite}.mg-rel.fim{color:var(--muted);background:var(--surf2)}@keyframes pisca{50%{opacity:.6}}.mg-cab span{color:var(--muted);font-size:12.5px}
.mg-cab a{margin-left:auto;font:600 12.5px var(--font);color:var(--accent);text-decoration:none;border:1px solid var(--line2);border-radius:999px;padding:5px 12px}
.mg-corpo{padding:16px 18px;display:flex;flex-direction:column;gap:12px;overflow:auto;max-height:620px}
.bal{max-width:78%;background:var(--surf2);border:1px solid var(--line2);border-radius:4px 14px 14px 14px;padding:10px 14px;display:grid;gap:6px}
.bal.pre{border-color:var(--accent-soft);background:var(--accent-soft)}
.bal.voce{align-self:flex-end;border-radius:14px 4px 14px 14px;background:var(--gold-soft);border-color:#7a5a12}
.bal .de{display:flex;gap:8px;align-items:center;font:700 11.5px var(--font);color:var(--accent)}.bal.voce .de{color:var(--gold)}
.bal .de i{font-style:normal;margin-left:auto;font:600 11px var(--font);color:var(--muted);border:1px solid var(--line2);border-radius:999px;padding:1px 8px}
.bal p{margin:0;font-size:14px;line-height:1.45}.bal small{justify-self:end;font:600 11px var(--mono);color:var(--dim)}
.mg-itens{border-bottom:1px solid var(--line);padding:10px 18px;display:grid;gap:6px}
.mg-it{display:grid;grid-template-columns:auto 1fr auto;gap:12px;align-items:center;padding:8px 10px;border-radius:10px;background:var(--bg);border:1px solid var(--line)}
.mg-it .pos{font:800 13px var(--font);min-width:64px;text-align:center;padding:4px 8px;border-radius:999px;border:1px solid var(--line2);color:var(--muted)}
.mg-it .pos.p1{background:var(--gold);border-color:var(--gold);color:#241a00}.mg-it .pos.p2,.mg-it .pos.p3{color:var(--gold);border-color:#7a5a12}
.mg-it .nm{font-size:13.5px}.mg-it .nm small{display:block;color:var(--muted);font-size:12px}
.fim-cx{position:fixed;inset:0;z-index:90;background:rgba(5,10,20,.55);display:grid;place-items:center;padding:16px}
.fim-card{max-width:420px;width:100%;background:var(--surf);border:1px solid var(--line2);border-radius:20px;padding:26px 24px;text-align:center;box-shadow:0 24px 60px rgba(0,0,0,.5);animation:fimEntra .35s ease}
.fim-card.ok{border-color:var(--good)}.fim-card h3{margin:6px 0 8px;font-size:22px}.fim-card.ok h3{color:var(--good)}
.fim-card p{margin:0 0 8px;color:var(--muted);font-size:14.5px}.fim-card p b{color:var(--ink)}.fim-card .fim-q{color:var(--ink);font-weight:600}.fim-card .fim-d{font-size:13px}
.fim-em{font-size:54px;line-height:1}.fim-ok{margin-top:10px;border:0;border-radius:12px;padding:11px 26px;font:800 15px var(--font);background:var(--accent);color:var(--accent-ink);cursor:pointer}
@keyframes fimEntra{from{transform:scale(.85);opacity:0}to{transform:none;opacity:1}}
.confete{position:fixed;inset:0;z-index:95;pointer-events:none}
.mg-it .it-t{font-weight:700}.mg-it .ln{display:block;font-size:13px;color:var(--muted);margin-top:2px}.mg-it .ln b{font-weight:800;color:var(--ink)}.mg-it .ln b.bom{color:var(--good)}.mg-it .ln b.st-l{margin-left:10px}.mg-it .ln b.mau,.mg-it .ln.mau{color:var(--bad)}
.mg-it .cr{font:700 14px var(--mono);color:var(--bad)}
.mg-it.conv{border-color:var(--good);background:var(--good-bg)}
.mg-aviso{margin:10px 18px 0;padding:9px 12px;border-radius:10px;background:var(--good-bg);color:var(--good);font:600 13px var(--font)}
.mg-c .pos-m{font:700 11px var(--font);color:var(--gold)}
.mg-filtro{display:flex;gap:6px;padding:10px 18px 0}.mg-filtro button{font:700 12.5px var(--font);padding:6px 12px;border-radius:999px;border:1px solid var(--line2);background:transparent;color:var(--muted);cursor:pointer}
.mg-filtro button[aria-pressed=true]{color:var(--gold);border-color:var(--gold)}
.bal.mim{border:2px solid var(--gold);box-shadow:0 0 0 3px var(--gold-soft)}
.bal .pm{font:800 11px var(--font);color:#241a00;background:var(--gold);border-radius:999px;padding:1px 8px}
.mg-disp{font:700 12px var(--font);padding:6px 12px;border-radius:999px;border:1px solid var(--line2);background:transparent;color:var(--muted);cursor:pointer;white-space:nowrap}
.mg-disp:hover{color:var(--ink);border-color:var(--muted)}.mg-disp.on{color:var(--gold);border-color:var(--gold)}
.mg-it.meu{border-color:#7a5a12}
.mg-it .pos.p4{color:var(--muted)}
.mg-vt{justify-self:start;font:600 12.5px var(--font);border:0;background:none;color:var(--accent);cursor:pointer;padding:2px 0}
.mg-dia{align-self:center;font:700 11px var(--font);color:var(--dim);background:var(--bg);border:1px solid var(--line);border-radius:999px;padding:3px 12px}
@media(max-width:860px){.mg{grid-template-columns:1fr}.bal{max-width:92%}}
.voltar{color:var(--accent);text-decoration:none;font-weight:600;font-size:14px}
.pg h2{margin:6px 0 4px;font-size:clamp(19px,2.6vw,26px);font-weight:800;line-height:1.3;text-transform:uppercase;overflow-wrap:anywhere}
.pg .org{color:var(--accent);font-weight:700}
.pg .org small{color:var(--muted);font-weight:500}
.quad{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));border:1px solid var(--line);border-radius:12px;overflow:hidden;background:var(--surf)}
.quad div{padding:14px 16px;border-right:1px solid var(--line);min-width:0}
.quad div:first-child{background:var(--surf2)}
.quad span{display:block;font:700 10.5px var(--font);letter-spacing:.08em;text-transform:uppercase;color:var(--dim)}
.quad b{font:600 16px var(--mono);font-variant-numeric:tabular-nums}
.quad .urg{color:var(--bad)}
.quad small{display:block;color:var(--muted);font-size:12.5px;margin-top:2px}
.pg .acoes{border-top:0;padding-top:0}
.secao{background:var(--surf);border:1px solid var(--line);border-radius:14px;padding:16px 18px;display:grid;gap:12px;min-width:0}
.secao>h3{margin:0;font-size:17px;font-weight:800;border-bottom:1px solid var(--line);padding-bottom:8px}
.mais{justify-self:center;font:700 14px var(--font);padding:10px 22px;border-radius:999px;border:1px solid var(--line2);background:var(--surf);color:var(--ink);cursor:pointer}
.vazio{background:var(--surf);border:1px dashed var(--line2);border-radius:14px;padding:30px;text-align:center;color:var(--muted)}
.vazio b{display:block;color:var(--ink);font-size:17px;margin-bottom:6px}
.carregando{display:flex;gap:12px;align-items:center;background:var(--surf);border:1px solid var(--line);border-radius:14px;padding:22px;color:var(--muted)}
.spin{width:20px;height:20px;border:2px solid var(--line2);border-top-color:var(--accent);border-radius:50%;animation:g .8s linear infinite;flex:none}
@keyframes g{to{transform:rotate(360deg)}}
@media (prefers-reduced-motion:reduce){.spin{animation:none}}
footer{font-size:12px;color:var(--dim)}

@media (max-width:900px){
  .grade{grid-template-columns:1fr}
  aside{position:static;max-height:none}
  .card{grid-template-columns:1fr}
  .lado{grid-column:1;grid-row:auto;grid-template-columns:1fr 1fr;border-left:0;padding-left:0;border-top:1px solid var(--line);padding-top:10px}
}
@media (max-width:560px){
  .top-t{border-left:0;padding-left:0}.marca{height:52px}
  .busca{border-radius:14px;flex-wrap:wrap}
  .busca .q{flex:1 1 100%}
  .busca select{flex:1 1 auto;border-left:0;border-top:1px solid var(--line2);padding:12px;max-width:none}
  .busca button{padding:12px 20px;flex:1 1 auto}
}
</style>
</head>
<body>
<!--CHAT-->
<div class="wrap">
  <div class="top">
    <img class="marca" src="data:image/png;base64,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" alt="SigaLicita" width="221" height="64">
    <img class="marca marca-clara" src="data:image/png;base64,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" alt="SigaLicita">
    <div class="top-t"><h1>Busca Licitações</h1><p>Licitações com proposta em aberto no PNCP, com filtro por portal</p></div>
    <!--CONTA-->
    <button type="button" class="tema" id="tema" title="Versão clara / escura" aria-label="Trocar entre versão clara e escura"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"/></svg></button>
  </div>

  <form class="busca" id="f" autocomplete="off">
    <label class="q"><svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/></svg>
      <input id="q" placeholder="O que sua empresa vende? Ex.: material de escritório" aria-label="Palavra-chave">
      <button type="button" id="limpa" title="Apagar o texto" aria-label="Apagar o texto" hidden><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"><path d="M6 6l12 12M18 6L6 18"/></svg></button></label>
    <select id="uf" aria-label="Estado"></select>
    <button id="bt" type="submit">Buscar</button>
  </form>
  <nav class="abas" aria-label="Partes do site">
    <a class="lat-logo" href="/" title="SigaLicita" aria-label="SigaLicita"><img src="data:image/png;base64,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" alt="" class="lg-esc"><img src="data:image/png;base64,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" alt="" class="lg-cla"><span class="lg-nome"><img src="data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAXEAAAA4CAYAAAALp8i0AABnqElEQVR42u29d5xcZ3U+/pzz3jszO9urenGTbckUWwYDNl7J4ALGpu6SAMEBgqkOPQl8w292SELvEIpJAiSUZCc04960a2yDi9wlN1my1bdo++6Ue99zfn/cMndWK1k4wJfw1f0gZEk7M3fufe95z3nO8zyHcPT4Ez6UANKv6GPp//j47ndOzLh/4ZX5BCgcx5Wn2hr8H/3Zu477wodWriwil2Pk83L0mh09/iSfBM0xKK8EaM3fA4T+HkZPQYhq/+1/y0FHb++f7KolEOnFX7t16dbHSv816i0/a04bYIVBUDgE1DsldDi77lx5fPnPbvjr83ccDeRHjz/FI5cD5/MQAJh5qGfxTLnURWw525je23j8z4ajn+vv7zE9PYXk+qeh7Rd1snE4q44CgM9z5ZZVV43/cQVxVTqCnwJA+oyDye/rvf9QwfCIt8Pfy/cg6BG+LcWfT4Di23dvdj73b8ODe/1TXjjnpTwYNQQwQCBSVRjbkLLOUjxwb/f57WddfvH6Yvhy/VN+qFVB6AOh76DH/WlemQf6APQFGdv/1szt/61cBkQEHbv7grPKYzMf1NLUC0j8NiIi5fQoUg13cVPmP7pe8MJfEOV9AOjv6TG9hYLdeW33F+pk+g1+paSkRGBohVoq5VT6LSdccPMm1RwT/d9PepzEg/972ib+lweE//vnr6DfrmDqzm0yg3ny/+2nN1w8rse8cM5PecaoG+xHBCECVIhgnZkSe+OZ406987ZtlwD0ze7uTc7gIPw/5Qc7DL6K/AJB+kiO8Mc0l2Os20rYUlAKM72jxx9RAM+BiSB7bnvJX9uhvZ/upN11qjNQERARmN2lpE2vnBxvf+Xw9Tf+avQ3532v/YyOnxH9aFz3vPq00ft2vK3DPtpsxQtyKc9CG47FVP2xxwDYhMLWPwokw8ndvSc7YSqpjBUFgNL0VHBiLS3ABMBpwy984YrJXiL7W5cxqjx2zR0N2S6HMk1NijEAbcG/laYMUXGWn9jXUir0riz+sS6Ej9w60jij+5xUQ6MCE/HfZ5qatDTFBABcNHzxC5+Y2kgbf+fBT1X5ow9ONk9OTqI5/LvJeT+TMUQlq9p11srJPJEMDgwAAKZK6Yvm0K5EYZ3Awc+zclg6CJjBU7ZRWufSFxHwzcENA4LBP+2He/zeV7ZkMmjxMjaTqjgET4jSLlXYZ3gOkSeEFFCpAERlQsoht2xE62BdKlXS6fQBLHvOZJS5RSV7X18OfwyZ2dEj2GApn5eRX5/7JjO+7yv1lUdhrecDbEBBga1eGfBHpE4OcFO66cWlsbYXD10z8pHRwbMeGLl/5/MbvF3NFSmJChEISiqYLgJeg7Pjj+m7Oj/91zsenjLLMwpSUoS4vwI0Aggps5ob/vPB2/pVX9vbB0WennaRdnfnnMHBvH/te/rfO5E67qMVYQudYBIAHKa2CmFWtwX33UlEr1D9I0rYQ2z4rA/+eM0v/+OOTUXudJVLGnUQSBWqo6oAgUQMG+fGH8/emVN9ZR6wv5PsPZdj+kReTnnflf86J4su9Ky1BDVBrzLO0UEKKInUcZEbfnDbOwD8DCdeRBjMo2JNpxiHwEHPRqEhMiPBi0EQVSjAFZ8WEQH6J4qJ9/f3mN7egt1x3bnPndox8nOfpxqU4XgIdjSFkAbbXAiSaHyJCYAPVhBskbgMcibkwaF9+67v3mLqUnemulKbWk68ans+nw+y8768HoVa/m8+vmDK52V254XLJu8b/nSrboeoZ8GOAxUoBTgLgv8ZqMIrTYjBAXQ4dScZpE/yvTLElpWYmRhQVRgngzLqR5uXpx8BgL4thT+Ke+wcsB0r93nHAKAY1tUwT1MooBZddS2v/Pw/3HoJ8i/+t56eflMo9B4+K9+wARjMo+x0Ld0vxy2envNimDX8FKgq2BBMuriaGbD2j2kZ9AHIo9zYlh2ebF86QasBkuqzLeG9I8Tfa3Fd3ctv+uyvzsTfnj2I/n6D3t5n/o16+g3yvbLh0zet2/JE9pJhWUnQKLYSoASKY7lAVNCUKmKlqbQCwPE7h3kbAJf8CaMSxO54X6muOyaCAHBYNc3+SBDgcwz86QXynvD3xno6rsE/sMopbgNxUI1EKz54rqvXh4LecLDxMYFAIKZ6YqeNNHOsavbM0lTDpdMT9aN7rzv7l87ipq/Tc/L3IF/bTDt6/IGf3nU9lEcB09vKr+tIjS6TuTkLGEPQMICLRPmMCnHI4mKQge+XxPpFZSIiYo7XAlQ43WIETTc0rP7Zvlwux/k/koSHxVpRrSjgKeCrwCrUqkKUIAomO1ZpltFRzl929W+aCoUt+nTNvsGtIwoA1uE6rzyrYn1Pracqvor1VcRTJWtVfVVQGX+kSQsZRy0gAl9FRaCiClGQKLEqCAoiVcPelN+io3tKbwcAFH43FeG+/XrJjFlBIPKINMjuKPh8wCpIFawKN+WzcVRTaQ8AcELwBunUzEBKxkmtryIWKlrde8KArqpSzzPUmC5drQC6uzfwn/IDTkzGE19ExVoR9RVqhdQq1AIqIJXwd0tQH1BLCP5dRD3fqueVpVyeFK+413LxCWn1HulY5G97C5566pZ9mzb+k+oF6Xweojnw0ZD6B4ZRFITeghADUpx5uStjQU+JCEqAqgGnuhjZFcatazOOMcRkLcGX4HFmBrFRRAGcoCICcnnEW1xKd2W/AAB9fX8835k1KieJSSn4tkrhLzCRqvFE9YCuXD5448SngLz0FApHtDgV7Ag0TGFACqLoiqqEXbY//mSFAaYAVyYCESkzKSG8RiCIdYqeQ9Oluote/cVrlqDQa5HL8TNchYRCr7302zc0T826f1HSFIjUgJhATEQukTEEdkjZEMgQQCQgUt83ANBc3iWA0prTU/0NdvsTDvmuKnsg1bjKJ1VfxEs5vtusO3aecFrzfwBKg4Mb7J/0U+4QA8qqSvHBRED0qIc3eYH/RvAHCooY4hBfZZGK2uI+2+w9XN9Weupj+26Y/W+dekUH5SGqR2m8f+AimgjQqb1/tojszFrrzQSlFlnLUL/ortTJlrU/KC8/8V1jjSf/y1j65CFqWGlSmQYmgjJZy6w22MvFqvUtscOVuuPItrZ/rOv06+7J5cB/TL0PDkITI0DuOYhZIZgSVO4MEMx0JWNHi4veeVb+5u5Cb6/t6ek3Tx/EQwwgeEaC3zjMBel/ydoOtxpFotQmQIMrFn4vIrDjl9Krm57YTZcAQPfAM8xoNwwYALjj8cqbZs3SxSJqQcrKBGUOb0/43/EJKgQCmOCWbF6yRnM5UKH33MkVq/nPl2S2Dde7FVeVyCrBElQU1JCx7lKzfWRlW+V1P3rji8dzOdCfOr0QqhIB3ULRPdV56zbETOM/UQ0UGD8fIYBOpKTERtUqzW33uuTJV+y5beLfVS9Ioy9HRwP5HzKIBzTR6acmVzjsLjepRuOmGxzX1BvTuMwpppfc2n7Wmrc2PfvGb3WcfdvbG154whlj9Sd8bMRdt6VcdwI59YuMk24ybrqO3XS9MfVLzGT65ImZhiUfWHr2TV9SzXFf3x8XdOAwM6qxSaGJ4KoqIDAYBBGLEeng9L4D3/zAzp3rv/ShD1UiQcmhgzgJxUEcCGgSDJBUAzn98UZzMq4mcej4oQ7qsuArhMkzVHnKq0ODl/6ry67+ype+9vKNlUgx+VvtGIMbrKqaY955/dtmJauAhHEk+EyN44fWxJ6g2Ak3zQEgP0iCXI5//bFz7zr3c9e9YNfORz4+TdmLi5JtVxDV8cx4szN39YpF0nf9x16+Dbkc54+gaf2//bAIi8F4E0YNDV8RRtxgWSbjL8UJSXQ/BNXbqwARkRK7MrvHX9RY97KdN6Y/tiqfz2nQZzja6PyDHMF1Hpub211PzT8g9+QOsZYCJlbW44x+jehyT+9e7+KXmy21/fQpAJ9SvfjrQ3e0nDMzXb4AUj4ZUsmyayZtqu7OdFfmR53rrtsScM7/+PpFjoZByFDQryOSKCiBQhZDyGgwnhh/jFeffOOXt/wdCoUcCgUDwB46CAYQE4Sg4Ko6QhmkYYajz+SaKCEH6sYAYwAxI657A9C1dUQLhR45OHjqofkChxDqqPWCbhdFbA5G9SfDYI4AmlYCez7sjLPkuNtvKV0MoIAeGBRw5PBEz38ZFMie+YlrXjSDxaf6PoSMGAUHKC0ItSweRgRKEREgXPsd8nlBT7+54SPn7wDw1p7+TYv33VNepeJT1+Lpp372wdfuexgAcsoLsI4OLzI65OaduDfhMZjfaHEkjQ9V6ukt8PDaThocmHdP+3tkgc9c+Byjje4Q56hxQ5pxyO+oEl/WWEEV5DgSwGjEwXtQDLpRWG0qyFBpl9Rxw4eG7rnwp3Ra/n7VuI+MhTLzvj5QXwAHHJLZojkw1vUQAAxsGaYN2CB0hM214DNzFHObt6zVPuSxbl0PRU3f3wffPfm5BQA9WwoK5IB14XksIHePxVgLoiVA32GuUfT3p2wc3A/gL6rVNMWMlP6eHtP3y4IFAN3U7WwZ6WKiwjSAXwD4RYROqEp887W/xwCFg+CxZ8pCOuh+hPeksG5r9X70rFXg6ZlODlXftHpiKkHWhyqdjZQBEjPlZ+3IbOvfnf2JG35+S++59y7IVlnbGYRFX6aCBq8JM9ZE9hrCNb9dpqrU3d1nBgfJRx46OA9QH0zwmw8+L3pmRS1peHE0PlUNmgiogiwa1OYQTNtmjE2a9xKjoIW+Z3SDh0fNe6alA2AWqOXoa2oIdVEC3qEk3zACuDagurMlrkGhd+N+APsPTl4WzMB/S5GREnoKjALZhe7NYY+cMrYWCES2MC8piO8pIWDt1AbzQ5/jIf6aFQrRsJDSBQAThWgantsBITfcNAlEFikWypiK0coUfK8kYA6aJRpVsFHCQyReUdrq9tYPjdV/iBhvDlZ/sCcc4qHUPLCg3ihUBoYBNtk1HzySYMGI+esLVQMHdeGpv7+He34HXiJVReP8z83P25xqaZmxGOtQuXb+yIJkXx+oLw8tvK6HewuFeF0l/zufH4zXqW7qdgYGgI35QV/nJZfUW/gf94qCJZejvr48gg39yKqz4PrgkBoEJ8i6gywvIMGHSDbVQH8hPZlIiTGOFam9Q1u/qqpnU2+hFiRMHoJZomqwi58tDVqckN/CvKWn36BAdnAQvnEYZ39m8Dlj++ZOtdasLFUozYakwXj76puc+y7rO3B3L/VW4uybSL+t6mLvXndmqY3Psw0rdAy7aOpJq32rV5dpXuam1iedx8sOgkYUVCmxwSkANZ6wzPntZ5318Wuf/6v8BXcG530EdMNcjpHvtS//+k2r7n2w7pUVMUqwRsMNsAp4JS50RIlThcjC6+Hbqi6w122F1XGsoL1bhrmhXbRJRFuXWt2HkryP1pQXet3U/v0pXrxYVmAXdgFog1VgNYAn8VY+phRv/LlckMkXYFXVdH/xxrWz+/UkETqRy5N+S8Psd2769CUHDoKXVAl9fRRtIj39mxbvvEdOK5e9k4t+qpkBZF1vIpPWB9etfurOy9/ROwmqVg6XqrpLtgynG9qDLx99p13h238QK0rz7ymJMolAbQLRS0Ipquq5nYQV6z6XanGuKs9ZY1it+OrOVryG6aJ9rs5M97aY4ZOpPKSAkCogqjU4ugiYS6NKfteFc0+8cjURPanhnqt7XpGds9qaBTCbSYl4Ga9RxjNgh4d3T1e6nj84TBQ2Ran68E48+ppjSwfmnuPNVFZZcZomi/6m57z65l9F0vKFstkwWED1lS0H7vdO9CZLp/hFWWXYX0oQ16ozBcfspJSzraEt9VDzuqse7w0D1jOVlSfPWxU0+uCFp3kTpTO0ZI+Hte0gEhizR1Pugy2r6m+h1fl9yAfZLvUWrD60NjWZWrkinc4E227KxucwN1O0bY/zML382vJhcy8Kd808FIWCVX1R4/TW1ufOjc8+T8reydbzmgwZn5zUfpNxtjQem91ES365I8q6o/MYrzurzjY1SweVaHL2gPHmlvnoOAAaL9MY7iivWbOt/FttaJQPWy5vbBp9cGyNTNq1XslbpKqdhrXZKk1BedRJ0Yhbn3mo/fRFDxPlp5EPN4EcaH615EQlhsRZZgRzR9ti9LcGoRrIVKyxk84xZ53+t9dfikLvt3v6+01hAV60qlKVjBjCDhpCEhKlRUqH2gNqA3iv/e6OTZkvf73y5uly/V899Fj6tDIWG+U6WARYkGstMiMT+Nj76rY8/6M3fu3uT9O3hYCX/N332//5sl9cP2uWdKj1NKiWWIHdUILNGjFXlW//JIDLu7tzTjWLTMXPJcVRU+clfFQt1wCAWGacpc7wxNh7Abz5SBd+9wB4EJBd2/y3zvLyjML4RHCq+WIQ/uIrFQVtjSoagYRk++4wRyMC/vm9P+0vOqtO83zPKu00BIIhCsoHJq0zFTrjr/s/esdXe/8zuI89QiD9+rt/+oPZ1PIXqn3CEoSZHJCBqO5Xxzj8vHf96La7vvGGN2r3Jgf5jb6q8ql/P/COY9/7q3fMlBtOqVCzsZRBCw8jjeFBAL8OMvUw087lGBTgVGd9+BdnDpfr3/ObgYbz57ShzecGWA2a7EYF6dIk9tzfuPu5H7ru+885Ze7z338LTeRU+aeX/fzf55xlZ3m+taRiCFATUDGtY5h/6N95DYB3BUyhrWEqbk3E+WetzdgpXPCW0vB8XNV17JULpbo/V33DV8Zvb/kMH3DfnirtVApbP0HwCLIfZiJYXxvTc21Te+dOB/AkEfTR688++cm7Jv6rzsy1z5BGD50UlQwIEKrXx6845++Am3/Q15ejPPIyfu9LNpSG5i4rPvxod4aK7c1cQaahGU+U2l8I4GV9fbUPUCL46vTjF60r7pl+4/B1+y5GeerEFrfopKgM8r0wKWH41kVxLovSWMP4/mvPup0bG37Q+aJFPyfKlzQH/m0glmTgH7n7vFcN3ThzGYrbX9RuZjIulUOIlgBJYXa2EbNbGnfv3fSSHy1Z736emgojqko7rtz47SYefVXFlm0sKxGCkihzGtvKjb9S1dcRkWq1S7Hgeaiud8c2t/7l8A2T76DiY89tdWeNqyUQfEANrO+gVMxi5t7WoeHBDT9tOCH7GVpaeEp1vfvELxt+0GjufiFEvCEwK4gYj1h5HOoY1zHeinsfewyvX7NmW3mhjXT+ubABDtx/7jmlkWLv/mu2dptK6ZgGp5xOO2UYWKivADOsMiqzacxOpL3h4aEn9t109kC6PfVDeu6NtyIPnb+5OkmiiCaaPQghAyWpBrBoe2PwmN8k2bmGT/V8fdMvCr0bhhYiv6uqqrVBQhxgjDGerGHD7lAZ5PwAvv7/XHFe7p/Kn5/k1c+a02Z4AoDYxrtPeExq2owpr5uZnfnWug8OvOJ5L170hp2PPF4/dKD1tCG7HAHZJli8QXEraEwDi2l6ZVCgbki8W6W2UgiXjIYkDoqhdg0atipQ9cxchXTSz7z6lf82uOIXb+3e9fTugEqDg2S/sPP2uq98yr9k1ksBKlyFnukghCdx0+KKAOagbAQTXuOx+71VKz0rcXVFEaClgqaMh+WmcjwADG8JYTAAE7btmP3lY1ZY6wdvxA7IC6oQhw1W0Lh8WR9Lv4/WlF+Su/LYE/564N/H7Mozp7368N6IhbA47JBw1h4En+RJ3vCNK1s3PyhfeuxA+yVTqdUo+wwFCTgJ7zCgHcymc/mkrfyfykM7X7Xx73/+2jzRo6veNXDyPjl+ued5iBSpDAXEwjWEpanKqWwAyecV/T3xRdLExqvJUjPoBpEIwXpkVHOMzfsM1i+xhUKAVQ5sGSaiH42rdv/10KZly+p04uXqjVsQm4itVMXkIRmeNbN+5XQA/w0ArY31q+v9x5+VKT8FYhP2WAN83vcBp3EVCCuPU4DQl8c7z9n4j97u/X/TIXtd609BxCoDnrVjpi6VdcKsV/MJ3JwoLzr96q6Re8c/Unz0ybe3ORPN7I3D2jnAF7FhJ4G0CiVllDnLbiv7jRfOjLVdOHTt1F0H7nppHz3vxqs1Bz4cVh8d/f09hihvdeqCzv13FT9H+3Zd0kn7If4U4FnrJ3rxCsAFUaupW67c9Tf7b+26eOKu8/4aeM7tWeOe2e4/2uJXioiuasjXhpPKoGJOPAN4VTOACRz8eMTnMbntwhP23zT9tYbKzvOb/b2w/gzYD3WFiW0vJaCU2buIqetdB+5bdv7Y3ef8JTC3vYGnNnbZRzpELAgmeBY5NAjlDHxzAmU619UBC2fjEaRDlJeZR8997uzO2ZzdvvPCDjPmkjcD9ctQX0QDPULNtXEU1MLkGps5CZXWk8Z2dbx1eNPZhaaV9Z8gyj+W3FwdDbFvTkInicwzIHgTlONME4CSVZJxHNv68OMPfBagN2/d2n8wpU58kPUDvJg0fK3EzArVw4CXiQD+rP9zzXt2Dzd+7YBdTr7v+kTKxERKYdiiCKMWEAG+Z2W/l5XZ1HGvmLt525VrX3XyF+1TEz585iCz5eBGqEDJ9T2/5FizMDODk50yDhthpAlQQENVn0WE6CmxLTrLGrY//MjrAHwpfBs5TBpuMAj/h5cXL5qWpaus2IAWBK6pBOav1xpwQgkketA9UHbK4lvRgErOBIYggJWVjC9acpTJqwGTCVByPLUqqo5VUsMakjGIxSpY3bR+wKwpn/6Jn5/66M7sVQf4xCVFn30wONwfjTKMwwx2TfDd1/ZoBL2c/eVfnnDb/emfjMoxz5qVtMCDgiwTiCNea4xkMUNVdHwu5ZdSx6+bmS3f8Op/v+mizXelK9ZTCdM7DkK4AoatsBiAp1QA5HIUZeLWiqZiM5n5O2PQZ2coHIRwQH8P0emX1yYnm7odosHSzKPnf2P28c4LGuwEK6BEHIXHINkUwNEiUKqsjl6bSlWavEpRHOspWcvEMR0moINJhRVSIkB337zxq+3+vvca7wmo+hYgJjZkVYzDZFTZElVrsf4QBpjaekH38O27v9Fs96w13gi04lsvuPsEdjj+ohQlasE6traiUhqVtI5SNj3yvMnh1T8buuW8D9PZ139N+3Ksmsehs00wUcHOPHrec/bfPvXvHbrz2X5ln1oWAYjBHDyrQnFFqwCsX1Saecq2pcZPGt276ieZXav+0Zgdvi2XVUhFRDm6PkQqvu8zO+JNT1vnMFmvHbv/3LPnHhv+9w48ucovjlgLIhCTgkzyiQpMJwAVX2Vmj21LTR07svuYn5U7Vn+ZdJtX8SoCEiX1g0Vjg+3E8YRBlXILWg6Dyecon8/L2F3nvXl228iX2/SpVqmMw0Jt8OgyITipeC1qIgEThYpXVHhFbaSRlFPseuPoo4tfMnL7Sz9EL7rxR4FfD5Qp0aFP5CUBiy7MOmMndQ0gESjAKmam4tgD/pK/OOOjvzi3UEhwxwei9zA2oMhFQTvZjiMQGbAhXRBKCQP4cz9y9buHxpd9fdg/Rq1JWzLsgAOPi4CAa4NvG9Ijw7qBidSZLjt279yysx+6duJbJWlUkGEoc9Ah1EDopMIgZlXlQzMZEi3Mmj3H1DaFiYJAz0Rz2ojZUv2lX9Gr08j3WeAwKtfBAWECxsfpnTPSCiLWaLOpZs3VZ702+CS67zI/ZQcUahSWSYWhwgqfWZWhCJjnxEzKukBXE6rKqsIkymp9hvgs1jJUGQz/rVvvO2Z4T9vPRmjtkpLPPhl1AOVAOMZQMlAyMF5aQpiHkc/LS//l1qU7tzdds19OetasX++RywyCITBpJH+XEDLSoGKAKLH6brFo7V7vuBX33Nd4Q4nqTxSvzFAYaKCGQqCIYmNcdhRecG/6ErsyKREHSQst0HiisEp0/foqQ2DesWHQqoKovek+H5kRh52gRtVE34cA5qDSE2vro5f6Fj4RsYZdahWwCLFYsIiy9Upc12jbRu8552Pt/r73usXtNlAIszFMZBhwDcBOCgxTSWafvb0Fe2DzeRcUn9z3s+biI2vt1F7r+75aCXhiYTob02PipzGshtkwgY1hNgx/0jaWH3Wzxf1f3TNw3t8S5aVQ6OFDNd6IILO7Xr18dsd0YZF99Nl2ZrcPVVIho6qkEvTaYtSRGMQMw0zM7Ig/JS3e9sbpLU/l0v7cSvEtkcJENROCvIkME5HCNja+dmYh9g5RXiqPvfQF/p6xQrv38CopjvhMxgQRPERe4gVWhUM5WDWO501Li7+tfXbLkx/L6EyrijCUjAZUMAaCe6dKzICZpDlesIEZBvChW8/9CIb3fb+1/HCrlMesEimBA95eKK+sgfRqmuygMPEyBKu2uNdvrTy6WMeGfrD/9pd8IJ+HoNDDDNbQL0WDbDsS5FD18mlC6ReZKIkGjb+RcrvuG8t+8939mxoKhS2aDFaikeFIYo+JYqVhJcMgIi+59gO4VBmFXvv8/3PVOUNTi7466i+1cBwCswFzyAQIWAEQgERAIkHqE68UAoFN0TbKzgPLFs95jS7BxkwTihMgBpMBqzlMqSgBzBTuZkEPM9zcwmsWCPiiUlrYs2on7JKTfvjx1MsAQk//ISTYPf0GyOuZn7rx+VNe89mesFAQ0ILyjSLPjoj5Vt3zqtsfx4zDgxeUVFeWRn2J8AZKvFMdrHbRZIYowfcVAOqTX67Ao7r07f9V/MGQt2pVWdgSs6Mw1cZvuHGTEuI0f2AAm1Sdpx4s/2DYP/G4MqU9cskFOUA1JY0ZjME1j+5tcM6k1lhh3T25rPPATEtT1CCtQeU0kFYuROUzwWKO+fbzM3Ki6Kv77tM1zsQv+VBUDmJ3hfeMiQFOQcVJsGNMmQL4OzAfU0UQ4Agi4LnZWcCXV3k7n8xh+nH1fI+jZyrWOzMBxgUZtwQAA7lu09tbsBMPv+x0b//wD5uLj7ba0rQlNiYCQUIvgfAeqgRuAhLovggayTUoFvmRgZbgzjws9XN7P71/4CWX9vYWbG6eElk1oEaq9qTGHhr5tw5sP8EvHvCJTZDyJ9arRplvWPlT0DsAE2CI2aGiNsw9mk2V99QrRbEmwQ6LnC70EM3UPqjqq9pHt898p81u64I34wfS5tAfJ4EfVcNbBC8GrC+HDBuUNFt8pC5V3p+J4FdSrZ5PsNdDIXQIOglRPi/7b33JB+um9n22sfyoqJYFYMPRi3FkZiNJHhaIHbGz0lR5DOmJoS8O3/rSt1NvwXLVp61aCVYF8gIHHhlYovihjLJfAaDsW8gYjjlu4PbiPwF5QU9Ckh8lJ8EGBgJDOVjkSgRiDnT3tX11yqMPuU3fzQwdqPvmqCw3Id2HNMajI7O5WERkVeFDYKHkq6glUSUNvBBEjYabaJCIUxVnixq3h0I7tOp2Fv6MBK/nsH9gbaIWkjDQBP89p606MWHeRYAWeg9LN9T9+/S9M9JhQCISi02qpa5KQLUmpppqCZEjWxXsnhdsjEadjupsKq3WXYLDDL6oVkzxZhVIWjA63bbqqV2LXlQWUsAzGjqPRHt4tU0uoEwwFWVwcKP/vg9f9e5Re8zGOY98IriqJiRZc1DFROtEIarsK4xVZasgX0OvBhDIKlRgNK7wKOoNhN/1UF/JCUEajjrFcZkZLwUmQGEOYyscqDBpThar9do9348JV9F1pfj+OGCiUpyJV9RquMkQUbzxK0cbdgnOyNY1DaVdKbFBeBWrsKJBL1ur91tF/IBROiiqL22eeXLim53Y1cYoWeOwIZbEpkwQqypWhMiw49YbJ9VsnFQdB2ZPSU6dRqIRIvioKz2hmJ34/NgDFzw7n8+LJgN5mHGO3Dby4XbZda4/M+SD2CEExHhmBociv1DnoETWQq0l9a3C2qitwwwy5CmTF5qTJWGGKIDaSB0xj2efIyLo3psnP9qu+0+xlUkLYifScwTFe5SBUVC8k1iQtQRrQdbGy4ZAzL4a9hI5TbJxHUKqxGhuXriJOX7/BS9xJ0c+lSk9qqpenIZpldNWzRoAJVUhjepPqua1ikS2oWAihla0vvyE2omRL4xtvaCbayyRKNHkCavYjqa58WVNI+Nqy0EaqBEnOnbT49lK2o4VW9/zoi9uOh2FXnv8s4sBzuCwzyY0CEOQFEQBGDFXPMK8In53UHL/8peL3zblHLfGg/FBYpRC76eILc0AgoAmKUdNU7rktJox08xzTprVqEjkPxfZ0SWk6uGnk0abEYQOXhhqONn4pvihj3f1Cjobpyv1Zib8LmE2zgRiwxULTEnjho3/dPVaIC/IzYNscjlGodde/KPNS6fnUq+sCAPim6CisCGEQkg7c1jUUhIiC2UTYMRRUI1TQKm14EsyhBI5R+3GdRjxU81DxKHSlqHkQNlgTuoxZ9NKxqEqc8eC1IJElEDV9Dm6t9+5tm1stvFjk+VsgGELEpYMHAY2hRLEMYYbM3Ba3WnTmpozDWly2LgkYKEITYvavoq4CgsedIHqoXQ8nNhlkqQOqu7VxBBxgsC7gPH/wMAAE0HtlPecelPKig2iajWzjrJegsKAHDMd348UiwTwLMgEgZwjIIkBlz2wP6LG2HC5MiRE/awl+KqwFqrWr5oA5CH7BvSyRTx8upTHLBMbw4DDBMMRvioKkyLJLufx9El7htNrbxlKrblm2Fn30JQ5EeAGVpHqphhJK5iZqCTt7nBjcaj8keBD81UcPJ+X4pMXHWPHxj9Es7u1th7UmFJFIabNxOSmm4xTv8iY7BLjpptN4NYtEiTc4XYSI/3JZn4A8Vo6OHDm83mZefDC5zhzY++k4h6puucH4bPqzUoArDAbcuraDbLLDeqWGzfdZijQYwkREgqZZBCNUfQQ0xcATfMEPHlVvbB1bs+BLzf721OiniiI59s7hG49yhDLROS6dexmsuw6KQ7q2SiXi2KtxrsJE7H1S2j2dzZWdk9e7tRepSpkEOyOROKN7V91Wurfpm8Z+dy4LAkZoBxuICEYS4xxWWqGtj36RVXdQL2Bz26KXd9xUoA1APlVlWGAY5OSQhTVKKBKBSK59Iorstdemf7ItKYU8DlZtVCo71AQmEXb0rPcSvt+VWcqP9N6ZyeDuuYqesFkJXvxuC4nzwYCOo2ybapSBUmp6omyQOrmsB/DxZSkiatCFWKYuL199jfZKX9VeapplQWpqlBo4UsK9iexNLV3dOK9AN7ds7VANdKKgQ0M5GXHPeNvKjrHNinSPqk6kT0qhdBVc2ZsbHEX7zgwnVkvQbTm6GS0ulZDLH1hmQFF/6+1DVIhQGmBslBDZxFKtLrjEpQjXx2KNhBVUYCsijKYmCAUMUEMAqbN44/gLdO8apH4aonURP1eiphQITLSmPK5Q5/a25yu/IAc9x5mNRUPZ0yVUq8fd1csmi6zsAm+rIYdRIIEUFNYrYn1IC7XMQOSpyo7hXwilTBGUCIZqsqMBQZiyVcFY/N2DnpwuSiCM20c9FXfVL/vum3vbPdHA/BIQVRNG4LvIgJrCUjzk/Ga8oPdK0i6OMw4KaywgnXJbChq/AV/JxLtxqSBdSqJrzDWVYDGt7xmZWn7jsvI7o71xVGyowaBD7HbSOPOquFUx+JPdJ7R8Augcwi4XIA3ZaYfnDj3wJ76z7XisePhTWqcBmuEtDHT3JC6pvW14w++/At0ytX3qYILhR4CCph8cvrN7TzSZmEtiIxEkAchno8m4qtJNfA4rahIuvV6kLlHAY9hn0MycWGL3V0nlamgORxnI1FZRAkIhDC/iRY5Cs4cmP2rdmd/vVQ8S8Rcs9bDZraoCrntPM5LJ6iuqWBSdQ8QxPFLpTPgT1zULHvqxZ8UJuaDqF41wHVwJlNTFUpWaER5Gb69fEmbDp/iV2Zs3NClRGYdBREwIdNlxm1rSUzmCSFMsKMdDs0e30IHjC1NaDLFpYTjh2Ei8ae0Ye6JNU6cvGukMY73muA5LJa6LrzkjO/svfemFxRn219bshlLBBNrBSlQcpaRtpN87Iuf/7fXvQ2F3u8Emaxa8ZPa1KTMWQKIIFHEdfcNmEHAv2uQLp7WzlW+51kybIJMHgHNByaS8OgiZ4SXZvZ95N4vnvd5KzXX+Jtnf+qGlz61q/T9fXrs0oq4EipyYmYMRQ0OMtEOdzAUUXISRHeq2rwEFYWmUmn40xPb2+p5cLwkH5+qOBZQp+o3bk2xbHTMpt/Qc+Udnyi84oz9Md0wqKntB3burPvJJx9/26yfAqnloLqgMOs1ts5RbmkqXlmc05Ixy9b7fkTU4ppoHBRR9pBiymr2qQlaC0WqjAWCeDL90ETWH+mnOAgSgW2MMIjrXc/J6DjInykToaJquFHHHZ3REhFhYsZ525x1NcAoKQbECBE8ptKUtrwytW1g3aq9f/af73/DUOKMfnTJ1zd9avO2h7+3i447f6pSJxRSvbWmOxQCX6oQJjfcJ6rlFJPRyJqNk9keRf6aABPEiBcIZTbLPJWhqF7YOnTL3i/Xl/e+sFKeUcdQgkFBMW4qlnjOS8FpdR+MX8w2DbXVKlkppjpSRF2lamtJVcS4aUaqCWXJouw58FUok6qnsu94BOi+4QOXdvD+Llsqh0FDa3paDmdwwF09kT1x5Wubjrvy1tob/YNZAD+v7H3Z7vF7vSta7NYlEE8QbStKUFJSqdj29GjdyHDb6wHcN9DXzb35gq96aXbPLzf3GJ1QCSMsJYeWEENElFKNNFZ34g535ZK/aj35lzcnw/DU9peffeDx+m+30aMn2fKUcqjQija4OPbFZAIjwJRGgTOfz4vqn3fsv/rhi8kb15DzEId7rVJqhVIdPJE+8b7mtUvfkl5euK+Gnrz94jPGH2/+Tktl27O0PCIU4r00nzaiIcMuTmIipCUvqj0Ne6/e/lduZVh9CvNo1QTMRoCKKqdo2lkt0rDk8uzKhu/Ur1r5GPDPc8BfNk0/NvqsA3smP5LVXRelvN0SNRK1tjYAk5Jjx9WpGvlQlWkR7lpKBDImdf/AZnfls1o/NHvnvvOH7MpsEAEMaYzrMQhE4wF3/NPn/fPgtdcP37wHczZcSFxtaKoG1D7VUOyTIGlsHVECMFFM9cxKswaCHNQ0uwK4jqQ9UzSLnV2fvfvzL/88evpN99pOGtw6ot3DnTQIYPCjG288N3flhXZ4z617ZGVddVNO+hEGHR+BgPhgdooXP9wcZSQ1JZEoARVtXf/Slk/s++nuj07ZZaaKoIWYBLFfNMubH791+5sAfD7KvnsK4AJgb/veE+fPaNca37cCVoaYakxVUDMP0/Htxc89vN29lJ0U4PtKIVxQ29wEVOcF42g5R4GFEoiCJGWfctDrQFTtiRJVhaqhgQjF1EqVjCPcgd0zLanx7zXX6VWtTeltHteV0g7R7MRMZnz4+idf+E9Xv/DRbQ0n++IpmAzgIDb3Cij2knKEOrHt8Q2r5175tfe9YWr9pXe7x45vF6AH21sv5++/d+P+3N1XvOY/v7fj1opz0qlFnyVkXcQJQnDSIdUQEq3k6lQIk+AwHdReCqKpS0Im65xVfuqisdmiZ1zHCHzL6rmNc9PF5w3dMHZJo7f/ucbuFTihkW0NYENQFXFTKRqnxv1LT6i7I/o31/HqVaPKQyESfgWqajGqZ8aq2aV8QLp2aLb+vznrblHr7jZqKhNlP1u000+q9jQPX73tlaYypl54uzXs5QgIQiIm02psffs3mo678ta7v73eXb93s0UeEW+HLvr2pSa19PK7R29/yedkbNEXaW4XYKjKJAnLcvYn1crsS1QvSIOurQDA6D17X1inE2u98hwoLAVJq9mvQoVNiiac1SMtpyztTS294u6kB0wBQNOxhVvKwxe/YXKzf02TfbgLUhYOWCC1EVTpoGxrYGCAAcjI5rEz6uzUSutXVImZEhtzcE4qxCkaM8v3Np/a/mfpzsKjgR9K1beEjs3foROvevXIb+S6FikfBzstIb+1mtloFeKoCU4D3QwMytTmmQ11dmKd7xUVzBz3R2r06gYzqdU+LznmrztOu/ab1Tf5BhDMgPyVas/tw7e6XzST+Gsu7Rai+fEpbBBDyAmuTTVJJUpQCoWhIC7uLzVv+quznnjuh2/Kl2ZKn5v0GywRm4h+GOw0ylbhj9FxbTu3PfB5fCn/erzvRQpbBqwhQpR9VImMqoCIRB9OKPTaB/Wh1HlvHz7Ng0MKYYodBOMHU13jmCb75O6Lzu3K37O732DtFh3M523STWJtT3/qhvwr7nv2B6/7+hSW/O2k54TjzbTGUhYRW2OBPhhlRDlmukTdQIlFT9b3QC4v/e7Ln7vj2HfcfPMELT+v5JNlwEh86ywXbVbHJvC2fn3oq710igeACluCRufkAfrLOe4EHBWCcmwFLGIdp2LqvD33XP3+8x9a9Z4bWqMSXBOUdn2aHrcK12rLEbkhRuItqrJban7EUjUj1FgdEjWogkvHkjEVXu7seOy4zsnXXfP/Xfjgoc7j2R983Zllpx3qO5Yo9OwJvYmDeRuiDRjnxvqZT33tfRdOrb/0bnfz5ad7m6tvYddferebP/30uQ3/dP0HpveObCpicYQtIomvo6ZXrbUWIR5TjXgrKXILn3ynMozZJ+kfSjAfU7BWlJShhlSyrZkiOXYctjwjIGUyVUKAhi5XoZRAOdPCnG68jjqv2Ku5bofygz7DeLWD3xAbLUXU2+B2qHjpFTxdd8wPsqd1frix8T+HFrquE/e84nlUmT7Rs2WKxu3FGXBALDCTtr7U9byma2GA57/nHk+kJh/RT7z7cgED7S9su2706sbJRlCziiobomqRRiS2TI6WTpzaml3ZDDwOAP741IZOM0U+YKvuPcnQpUCmk6Sl8wuppVfcrZu6HWwctIRCwrMk51BX/t79v37p52RsyedpdofGDLkQFOAapyJhoIkAYMNIlwKAPzF7VpszA/EhCLrlQTUbPa+isJnFZJtav5TpvOJR3dTt0MaCfxD/v+XnTwzfc/7HZ/Z0/bDem6HkpLOatZWc8AUA4XkUJ2fP7zTT8Kp4Yg0Wq7DK9UvYr1/yL4tOu/ab/T09pqcHQE/1egwMdBuigq962d/sv668vtOdPNP6E0LgmrRXQ2jZIY1wqyDbTAp9NEC/2TW+QJXuReFLJ1yG15XolDNKlmyAuEUblQKwZrZI9oDT1XvWl2754sgemdZS4K2uMUgmCetbqun4A3l9/z/sXeVJ/fLgO1OQ7SvFNCABbNZYp96UfpG/+MVz6N7koJA/CEfYurbHRy7Hi5tS/zL08J73T9oVqaDlkkx1OKIiLhwNvbCfEJocxece7kZBy5Bda4GWFvnWxOTUeSWvmSKVa5jQsu+pTLudJ335U0MbANyw/tt3O5vfcbp3wWdvOu7BJ+suKFtSYpiggWigYqEQZGkGjQ3yLwqQ53ODiAcIBZqSyA5Bg0AcoB9yEE88pATE2KQmsLXY410Pls0SDNXQu6q63agwVEOEDrN7cs2qmVde+eELH1nb059aB9jC2i3V99u31ODyd3gVm3q25foqBTFylYNCVNUwmTo7PHry2U0/v/ezSpsvx0HskM2Xn+4hl+NNHzv3luMuu+0+11l6qudboSgbDzcFokCKzCCJ6cA1jTCqEbZpBJ5KwDwyMoUmO22YqCHpVKiqwKyECGGAuQoS15U4Wh7qOGkatUtmM4sbvgIAuGiGkAdKFbeYJkLNExAGGdWwRrCeOHXNPJ1ePNB1tvtXRP9Z3pTrdjasCwJFAUAPYPq2FPzZSe/4trTv8BxEw/kAHD7LHD4wKRR5/J4Dn9x/4xmTFOzeErKSRKr7Nx24dV+jI3Mp4pCYEsaGkF5N4lutS5eaShOzawA8DgZQrqw1KMGnpC8ExbmCYYfHbMtU19q6nwaNvw1CGKxdbxvyoTtg6w/3/bLxQ52Ou0TUl0AoUd1oaxR2cQYd9N+kXH4Wawk2ISBMIreOk+IRv2Wk+cSOHwefNSgL8f9zOXDnqat+sXf3yCPNbuZk3y8KwsYkaRJS1SBH15SGBlmiqjR07fNOZTsbkU5QWwWrGnZ43G8bbz6p6csKEPrX6sH+NIP+pk3dDtHXysN3n//VuaH2MzP+5IIhShVwQFSj0kzSEkEENgYozQRCRMCe/amr3zW786nfDGG1oyqBCWsQ6ULY1NKY14GdO6e/1Xl8603+3WUAdQl4nuMoQgQ4HAMCDECmS6XjbXqZA88RhWVQSHUN9NCAElIyjbpG3AWAujfUuhdWrc6CdPU67XtixTt/tYUFpwnYBga5USoSsC6YFQRzKCVaguKu8U2MylbfBqKOs56bvXb/zfueYmpaJQKhIGUNFrRhKZrFPLpv9I0Ari/euJ0AYPd+701TuiitVnyioCoiksClidk0yN69J55gfvRAQPc2cbCJ46omeIZ0aO+00K8izhhjSDyeeyrzY381yGgtjB7+QaHSkJoxLTz2mSs//LJHwsy5svVgOh4IQKlkl1h2AfIpFjFFlQCTMItxjb3zx684Z/ywcz4HNjAR+Sd/aGDQmfNO9dRIMJ2qOnsUqjCugSMyJwIgpwT0Rl/JVuGLhIkYheSuatBWC0mYtEUuP2GprjWslppeFcDWZpc7vtv+hUXrrr1XcznG9q0CbIZatXHlU/PQBRdYRRRiaNIuKmeXNuaJri1v2tTtbNw4WJs19vcgn4e8vbt4QgoVWE3k8nFhHTCl6rz9KWds/KwQ4p0HSITrmRVaVPhesdZBKhKahcMpM1wyM0W7IrhAudS+q65YruKFl54SNkIEIhF208Y3ma1oOn0H0VWqC9g0UmyoUti/97ozNhMyr4A3rbUk/lpiHhLMHNWeur2/fHylipdI3yP2FgMkwm7GiKl7MNte2EcU84UPNs3KgYgun9t7/Zl3sK07Gf5cxF+FUuI+KwU+UM2JB23mNV1kKyutrUQZaI11NEHEuI3Gd7ObM11XPBpcpIXX+cDAYLCxjaZv3b83uy9r3CW+X1Ga17+qEsmoqtakeewFkDrsBrz99Zfe7d7y0Zff21F34EuNZpbV+kJRc1LjkputMIbG2587sVf/3J+XooSyOBA7ysYFEwXUou7As6RCqcXKdaGyLmT1hXzjMAs0ZGfg1uExADqIDXI42T4RadrQY8aEHAiiII4HbOQqd0nksJS7KHPViEamChVBxYN7pxX3S70vKmab8ZO04wFMId+UIu9q41mDWb/u1Rd+4ZfLthZ6vLf+/NbG8anUW2crDgDLEBtk4OJDhWyWPTQ7c/2Fd5w7SQAMiRPE+eomEligSsIb21lAtEOaYNElep2UKE9r8TZFlUOtMKHANbLuFgBWob7JVHYVj1+Z+hFUafOS9XbhjmpeRDc57PKymAAfq4E55EcbTTuMjGseU4COZM4nQR8gvwjETiBVQUjU06EFuP++sAUReB7ZoFruUvUKhZmMxuqhalUDSVrha1xcQMR3soudUe66bumGtk/nQpvVKmDOEroj1MSjaO6bYZF0Nkt+uvm2hpNGb1MFbdgweNC1jSats+IY0kq4zjjWESThDIKF9WbFlqesX56ytjxp/fCXLU9YW56wXnHS+uUpS+pXqw7ELhMxPd1hH44jKwFgdHQuLWqbAkvIeb2Y8BuzceE4qX1Eef9QZlXhphQw943zOHGqBjRIMqwWOqamMlmo1wT1sXAyooBxocZ5igiiuUN7fRRCrN5Jp56wSFU1IjTvlkVrZXKqiqg8oS0Qr0XVhuS3xDnHiWAdNJXaAgU0lzvkecSe6R2nDiNdt4M4lbA8qNnQkGjKEFiTRAaNsFAuzsIBgGNful2QU37xRaf9Y4t94jEHllVhw9UdRjsDYkaFWvSpfa1LLTeHuwSDQvUvEcec6vnfojwtroiJyN2RdDzMslRVhRx42tjYMfW0cqfhwNDJQvYa1lB0UGVbJEgaB+PCNXxOiVV4kRtj1f/F8PbwHY5ZSv/aIEPlkN1VxTMUZMXaaVra+NTu9NsA0vtvm3t9MbVqpXDKEhkORq9xuB9aU2f3yqK20veqN0uykoTlQtESJUG6heAUPtSCTawHWoBRHakeQtOfqntZcEMcJmRc/+GffPicnSDSBT3Jw3f9HlY7SlwnCcij6tYVnJ5LgvoMzwDQGg+y+fvyezYE9NUmZ8bACxWBgVqXJJJUK2zIkaeDzXBsBLlE5lPE1eGZNQPbwuSGIzEQJbxlOLFkFBAVEVHL2aXOMK349ZK1S/6CqFDs66s19VcjCrIL8PIDVw8mQFJN0Ib664k2e+jt4YX8SvrCxiT7tlHFxhVFUpymMZMqYheQAYxRMiaY/s4G4ODvlI0KG1Wqsm01oW2OBHoA1NMsAGT8bXVMSInUaG3DZ0tjNoka8vXIXKcVFnMgjmhHNQahmiwlE0dxNOWwakpVwlke89a3AoAD13HGkoF6wfUVITCWh0W5tp0UAxq04Fg/C0pBxVWVWBGsEZEgmihMDtiYYQDVwRiHrqGJnbyvREPETnIRVitAAJxs6iklInwoarFCVJYGBwAKW3oUWwv0jY2LZpZ12staeIRIpMq/JkFVHUjkU0qVTJjVmUTVXzXBOejesgGxJqiO4YCKSBFICisWxZnJI55hGcEFgir9SyPfuyhlcPgwoY5QK4II83hiiMKsDf/2uvedvbUxPXljylEA7JMgkBZaBYmlmbKrEzPmLZt0R2Z8zrlkVlsCBxNiEDmBYtE4NpUy1MCTNw988nX3A/0GBLBBen6ojUl6FEn0D9HlpEQMrt2dwpXFC+FIMVe5msmHTVI24hhCKp3aSkSKp5m3+iRSLCKsNfdbEE9KQyj0gT1iy9OAJq5VS4TYGVNihaslSoGAiIkRZq4BSBAQquImLVcVqUkgKeTR1wqlNOQBEkEYYkVE2WS5lD7OjJhj/nvxC7OvoqWFkcDLo/aeWD9BV6VI+Rf0fSL2a9lm4LL7RE1UObQjhMZVcFyMhEYjWsVviUQIaomsDWRD1gJiAQn+jsQyS/X3gP9rmcQSxLJay1ALqliCNQAwg2NnVajE7Mwz/qB4rSgEaiVNhzUPqmLbBOmKqoG4logorkTztOjRsvRJQ9fParJMSBSU0fkc8foS0XkN8KTxvC7AVgc8Xyi2yKyhJKLGwa5WHXtoWwfkQGoBWMwRz1N6JkOmVNkXwWLlqBscnYshVlN9ykOjq9v/6fzr2+pGf5w2ZaOqNgL+Ec/RZBAxBUHcJNW/EBKoWlI9GKqvy4oQ2cgBKTbNioXjCrXkUkVnA6nU1sJhjKVGNLBpscdZUQCWkveCtGrJqvAOimRknBoogqjK9AhsAwyIyLlrYCDujDZ1mO9ndJQCozINhxsH3SZll6a0c/VHvzz8jSm/4bRyxSPYiokZMmFN3upOobNNvqmiQHdn1LVwqhXEQt4LhIWNrDSpOa1dXIim0syjciLyZpzvL1F9uWMAgu5PVjyHOlZjqThMGtQZNrYvqPZeAB/AXBmBUdTAod+r8M8DBAAzk6VGK1wLgcRGa6EGgTkdtDyrT33AitWESp8SSvZIbRviuarCGqb5Ev/SQFzJ5Jg6NplOU04fS6Opk+4rNa/+y8Uv/dXrqfGG4dwhfLjTjonVoRSbEyXvErPvG7ATSPULhyq3Q0hADJXjBnWyn52gwglloemlrNkVJvi1zKB+ieHsUsPZpQZ1Sw1llxrKLjKSXWI0u9hQ/WJDDYsNZRcb07DIUMNiI5nOFLJLjWdSRQBYvHhNhRxnOqZLzxugogCpXwT5leNVL24M4zEtlHEG2HaO2XonQsrVCjwhtEn++clkzEizBZG/UK5fLYF8eBW/CQB6tqw9JKVrYMswBTEDzSYSb1EyrY7vU5AAzGTiT62D8QD4NA+5r9HLqQex0hXRGg+ZhYcDLVRzDMaiyHUSqjWcBSAczxZPbQ/J/ZS4CwolWzY1AS5gHyg958Q7Pzhz31Mv2U8ndAqMKMdSzvnO5NVGUOSgFvqLWLUmeEnw5Gbcyhh5s4BkqWYITNR8IrbqNDieZI4D9PbutQN06CFVvaKqtPydt6wQOKCo6tDkZB6KXfIOV9holIlqjHNDmaBKZiydpqjL+PwLN1818p3RJ2Z40XGiobqSNO6uz0gbHnl07i2zngGiHpfaAHm1JK4jJuvt3nHBmv1X3wEQBjfYoCgNbLHgy8JDNA7jfhJj88mfk6r7k5JPC2DOGopoE64MUYOHwLBwje89TTqhgNJfAuVPiN3HxKus2oQjUqhaVI88S/BIjwGAwQ0DcujJYwMAlAxuXKvkVsUDUW8zwKeDaRMEU50sVaXdBDE5yL414R0UwSW+pIFUK5OTOkgEZwWoiIuyujMw7m5KNfzGtNT/fMnpa68n+lIRCZHigqJ/LWcoqlyTNyVyxCKQBQGGDntt+5BDHnlY4n3CbuLtKHGLVUGGiu7KSb9j2ffmpu2TiKg8DJAqMygQUAMwjp9WhoGARLjEoQBeiBgC4oxaW3Gk5HtXqoLYvMPbe+0L90JdEIoa9QakytYkv1JWl6dPLD3inw5gEwo9DMwbddbfw9pTkPKT959I/txzPb8U8J5pHvIXwV+qWJ14eeOSSnmGnTkWAyKrIKZq8hdCt1IBwTteNcegvBItbMuwIWStqK2sYa3U2MNX71WURFlCY/W19Yvt7PQ+d5aU68n34+Cf9PdjKYN979nEAOUPP54tOL872tkvnWD9Shg6tSa7V40GJSfk1XHwDYExEYLvS225nM8LetaZwnt796//22s/UJ6a+uGY3yW15koCJDexxKxKDamGooCN0srBPgHySJnUo+xNKbTdVIcXVocwKIAKN6I445wG0L8PDmxa+ArklNEHfc13BpZZZE+2ChAra9K+ToOHP8jEF/BOsUyxHUF81ylR0RFIyZm6Z5cJGr+XO5ef/o65Z3/4pn+ZKlU+NV1KVbtDYZkvIEyUsxrZFURDdpQEUJa0KXG2zv5X/i1vKXXnNjmDefLv0Lvd179/sglFDbDkZDmpWrVMWCiOalUxtlAtLpAF+wHC0S3UeYtYAmYpEchoZDF76JjbU2CiXnvsezftIUjsVVPN8QWqymWPUVLned/dsSPzlmNWl4E+WnD+6gYI3UJaLt/yfM9kA0FP3MuJ4BkTlPFMB1dXLEbIhreket2SvV/f7YS36PjvW99cbSsUmBcH2KYqxEtneKa+yd3feELHLqJ/C31RrkN/f4/p6T3EbMrQ0lYcSUWdMaUk4VVjKbdC4Uggv+3pOUS2FuKpbiq9zZbr4g2o6u2BaIALfCK/4/ntnyX6z734HR39/T1GpWA5nXrA+nWvhkxVh3aH6zKsG20LDpjRvZ2XscEmbFmrqsHQ4fDCcB+t1TygQ7+afH+bM9akFbEgNlpNXxPNOg1H9j5kED/JlVml1AiMewKsl5C2h7FNwLY8Bzaz60s7716dUewQHDx6Ls4v+97dsO/qO84UfwY107Yp2VIMCJ00U02A6pY9d2jygT27SZwugh887Ix4Eq4osVeZA2H2+VNPXnhK48qrtkSj4A4uOXuYegt28j46I+3PrLReWUHMCf1pDJdx5CFCyiDlBLZGcWfML8nBmGcIq9zz2Qt+1GF2/SLr+ibA9qka9EgTpWKCPRCV1WqhthaxffkZ/KRjZG9oTRqRPMLSkEHGcFnSKFZSr/nQdffVo2skGDQw71i/b7MBkT71eOXPS86S+oBSEe1kSLjBxSYDhIUlm8Ftk9qUN9bjE0w2M0UAcOx4qwDAyuXyoyZ/9wyThj4DAf87+p3YBIpe0hhnD+Kwb+rtbm/5Mv4BAHStC+CgB9FuPCtuEHRsTcc+QRM8XA1x8BYfP3ACUrvQfFSKunexOIsjPCJY2q4TXpXDNCKjodkZB48YrSgSvmSo9kpJrMiMdqz49ve2XwyQducGzMFkIzXI5+Wl/3jdKSVteoEvrGBjYJwAsjJBn0JDrDkgXddeFyvEVX+gBFlcAktYiIWvDKdJ/qvrRdf1L9lwbWHR2df+96Kzr/3vRWdd85PFZ113Revp19zctOaKrUT/Np3LgbW/x6iCensLlp7GYdQwSwBkS7UkTVwPDTNNvxJsQIXCws2vCGZJ1ae3TFfSAoFB6PIYM1CJSaxInU63T95z4KJcDvzY1Rektb/HHPRrU7eTA1h1vTsz9PLFqq/oUM2lVHNM5jANwIbU5plKHawFx7Gj5lkh45fHJV0cefXQr8/9COXzQlSwYZ9UiQo2z3kZ/c1573Un97xNiiMqkfIz2aOsGc0KAKdYACj09zBRwcJNP6GcimxWa4svIhLrS7Mz3TK1s9hDBA2VnvNofd2GCDp+z+OvymL8JN8rxdp6OlgMXXOjNZgmVBEn8xBMNvhnrtmlA9Kl9aWFJxqnt81+CIBiy1qN1k/1V48JeOcXpIvD4x9p5NF5rB5NNOLDTByoHWZc045lJvEqDADzDZwKa7coVGn1smvfP7Nz+8YSH98gElSTVYaDHPz+qrXJWPRZOeW/uYBmV7/zhoccYKmvpmrAhxiPZitqJ2jliptueDyHQu/fAP2mO7fJ6doaBL3trcfy5stP9y66fPCY++9x/3bausqEcFBBtVGJuFpgUNydSRwuFrgmFJM5VARgMk/WLXbCBSU9vf2m8P5zd55y2Y0/nXTpzTMl8knhaDzZKLwukcdxbO5B1jXKWTP3q+s/dN4WIMeFnh4BgLFdhnxfg7pXQ2pEzZR1iioKWigTj8qvqhNcVa5HSgvzchihMyBqfFMi6IFJwQsF//kP+7oNWgCQyRY3p2enqCitTCZmAobTkgAiiymvSfePjvxjbmjo6vyiRTPrL73bjaiL3RjgQi/5TMDu4dQXx3VxKmj7qNGIgRFWSxT6VfNC3SeboNFqFeaipO2EEvxJR0NZtsFCpjQ9hci2RfKHRK4Tz0oYjEUkxYgamVXcJeLgc3S/zOHnFm4JG4Gt6+u27tub3WGQPs6Xstbu5sFm7VZGMDO6+LK+vjf+mOiHU7qp20ENbbGHiQZ91WfXP3VN9kcZDK+fBqaVrptg4rl915xVNkwTomaoVDHDIxP+d9BTOAAAi9e037lv9/49dcZZKmqFAI7t7Sm2bKCst0sn9pvP7Bs8+4T6Zc3fbzwu89jsLAx2Tj+7NDR7iRne/oastzMOUHFTfd7Em8AmpBrRezoDDFvc9L2ezf4F6/jBIwzC93TKI0rUcZnue+V/0ZJfPKmbup1IaTmwZZg2bhz0Vf+8Y/i6bX/f5g9B4tYF1XYmI2JuEt8Pz4OydTcUy01vdnSMgmRd50ObLLMjkrENl4zcde7D9Lz8ZxdYLdY4hNFfe59pqOw925YnQ0GbznNrC66HQzEiXgUUSKtiH4BgjL9wmpfPS3f3Bue6j77syfUfvfrv5yYnvzruNVhiNgEwFmGqUhUZUNTW4fDZqBpLdmOABxXS0kA/nyhWzh8vNwBk44ct9mUg4cmya/d77R9Z/zc37L/3i+d+cbBWQ2Av6v/NMQ9sKv1sqLKk3ZIVYodrnHQi35dQn0GWFuA5VwCtn8fL1DhbggiUNTPGqxoAjKOvj9CzDiiAOtvsv46O7HvzjC5mhDN6NAy6HG5KGrv4BRVQg5mllmb+bsCbB8fBY0X4MKBqS0lapXHFvG4+uKujVScL6EGkVT0Mlh6hAhxDR9GACI2jID9tEC/0BDvlccc13LpvaGR8ilpaVSjUp1P1HJjZV5IDdvUJhc89/J8fufXWP//cWafHFq6DgDykmnrjh27+ys655efOebDB0ONoY+REhUFqmGEIVucDn1qVp1anJiEBQgSghlVTod6C1f4eLFju/pZHBItYAAwTn2p1MHmVEhiMIw/+8lBwSj4PyeVyTJQf23vDWddIqfm9VBwO51OFsGiwOTFsSVrs0LqhWxq/rHrZu4i+Vp4fNNgBRm7t+NRi2nGxKe4FGwfsuMEmKxw8piaFPd5KLF7c+VMijOqmboca/3No9/XdPzRux99gbr8wG9QI1WOT9TKa/G3gufG3jz/c9Nbiw85eBRlHKktbzARsZSwAHIipViRMSWp2TO+IG5thEG5oTg1OTjeXWml/hjTks9Ssb2ZrS9Ise5bteyD7L3rg9W+h9v/aVbM0iq9cPXTTrq+3+LtPtN6cElONrS4lUvwgySbVhjAPDs+j6YSWG6d+07Sv07iLRXypknwpcV18qqs8hdn98pmhW7rXNKxq/lZ2ZfoRoH8OeFPD3I7xk+d2z3wgNbbj9U55j8St+KgiJoAlOAkrrA7PIxRrsokYEoSjTHxBAsjgRouefvO3n3zZN/7m3Te8fprWnGltyhLDROKQeKOIgzGHalCGYzjOliLhzupj7E9HHtzzySk6sSXckGv3HwWpWjPst6g3SV849j0DF7Z0uN/LNNXt1IqfHRsrvfjum+RtByoruyrqCBlm1YTVbqLXGvViFwpHZJxQHMSJzEDjKR8BQ0tS3py6VZSp1wKgm/smbzv+PakHXbPoWb4EDU4KR8hp9OFEEV9aDKtp1KGd52zo+Nm9nwIw0GfnwRtVniwlYCBNFne8QLNTiQ6qLxE31sJ5ozS/VCRrJAQfEw+TxPNFRQmiR8D9DSmIhbedPXLie669arziv6nkpywF0xLCvYCjxinPipG95RMu/Ml/PfXr9R/d9M8tTfW/8bOcnpqqPO8Vl912yYHSivXTNiNga6poEie+ZUQ1THgwJwsMhy2i8WyIfRxDoqLEVZaP389hlKXqUUQ1IxEjpgqI4BzBe60LcfH6roYfTjzZemkzjThQKHHIS6maK7KU9kmDmrcM31hePXHvBd90V9T9OtveOQbM0fSTcyuKeyY/7E7sfhtVdlsrHolUAjgxpkSrddKN7KTkpkXnpLcBoDiArq67fPiRJW/vcsdbKJj8y1E/RaP+mFLg7FIckhYdNobNCgCw1of1YQlsNDDzrTZpdYFGXwDH0mos0rAiEgBoWd90/97h5t8Yaei25UkJuMqIDauUFMyGpTQqbSl6yfAdxV+N3HLOf7Cb+jU56kqpfObwpt2vb5FdK6k8KsRRzKj2+aoOlVWpSVMou0dPQTSXY1qU37/3phcXUOr4a53bJ/Fc3kTQCVphRTRUdoBnZt828UDTG2e2pLYRnTZpRduMLR3bYsbSUhpVitxXE3ASR6w6UfVTneTEGl1KZgJSU5XJgkTi6rXtAdBLZM/+3MAHio/tvX3IX04gVkSrCVrDv0UIazATHONK/B3zwQP/s3efP7z2/Td8f8qrvH+6kvKJrAOJgo7EzojKLh3wWmVKms8Z2VM5x+yehSKDsi5G0XehUCGO0kUNhEioDYZRqbVg/DGqoYw67PKFjTjmxKwrGJBvIs4AkAe6c4ao13/OR67/YWZm+tPTtkGIlDWhxCdOzOAASVO6wu1c+v4Xzn/uLLo3OSDyo+by1N5homB0ZGKaT7WwQzBUFSyWF+aIR+rOpPhDQxooAeZgKS9MNN+S4qw/nCkbhEnVQ+mjFsRPCwA6l2a/NfbkyJtKtIxCV2wkxWahMIInyimZMyesG5sufYPHxqEE+NSGuUoa1lchJ7yncX9FQaidb0nBcAZaUE4S+nhTTE+U8JIkaJT2dxy9QzjFFs0MxwVhlcOloT+QhkZavtWn3SCDcWngpmefcef+0Zkfc3H8EikNWyJjDu6I+OyWnpQOO7Fxbk/bxunddfvn3KeGVZThV1a1molGLQ8rSExsDCkUuiEGGcyMLjKpxS3fJCrYaCiz5nJMa/JP7Lvl3E/7cys+4xZ3WAoMKuJRjklcj2BMYAprQ6iUCRQ8mCSRyD+YLJkgyYX1kURyBQJucgCUoyYrUcEe+PW5354bW7QhjckQkSEwJfMcAREYlf3SZiZX8Uzr38/ZFJSAei5CvXGILQvYJFyWKMFQqgHlAVFMzST8xPvyQB5oW9P09QP3L3pDqznQruoJKcUeMIkhoyD1geIe24J9Gcd1Twlte2GtB61YiQwUYjIKcYxOK4lIqoNLzcfcViuHT5bsFCkJGFRRc3i8r9eip9/c8pENd3U0zn6hIVUxKhEROFLnBYNzYy5uBGfUskIUIX3xxJX+Z5vt9ikSn9W3qhqIZoJhMVWjeBjDHqXtpN9kx/xFOu61y5xNWxArjGEwg4gSc1xM9cZEkuJgGO/BD81MBSyRKj16AVexYeZgPEO5fBCDAgCOPaHph1l//zT5nqPWatA8CzhYShEWK8oMp8HfPbe8o/zd4PUDNV3zKVtRA9bahyu4BtGuHIp9FvJinEelmudFQXqQi0TSAJC0Bl6tii8Cdzg6ovhV6LXIKd/292ff1pEa+2l9CkZg/Fi9qUldRGB4UbEqE+W0HfMXY9zrxHQ5Y62SwDAj2Fi0Rq8qEs9jJAlAU46GWdZ+O4raKzVZVhRUw8rLUdLfaRAPYRHO2PqEU3tsKBp7iSMe93zYxmYcN/pyIMrL4rV1+TFeucd1600g6pnn6x1EMvYrY+IWn9BO+8jijsrWZ3f6D5/S5j3SiOIegVpK8pCZATYEw2rTjUtMKbP4J62nXnuFqlJvBDH15TWXy/HiF5uvjPDi6yXd6Vhf/GicnCYm0sQzNsNMjjRo78cYAImQSQdCUtVE01fDqU2BBoDnVYC9PQVRBbW94JifTGr7bW5dMwdCAappvcVsWWJWWxRb2mNT5R2aLu1QW9pvxVZC69lElVYVKYeDPKqiSCWqoRgSBVz3zIqrHjetbX1+ZjUZCos8qg72TAxYhAJGVNTzSlLx5qzvl0RUNJpdWaP7j5hoZC279TxmVu2vW13/Ho6nuSc40EExRzHpRvkIHtZCj6Cn35z5hrWf6DA7H3YdNiAWZY4lu1HgS9KhDqLT5oM5nT/74Mv2tTfO/n/NZoxVfB/wQGxDmoiNTWiCIbtkyMCQcYhch8k4RslQOFhBIhCjOt2HYvWuRLDXAv09NUwaq/8TmxtVIShmgnHmAa/5vAD95meXvmB3Q2buStf1gzmgyZmONpjuIko2Y3xkaOKqX378lTvQ02+C1x8UehIZNKpcdaV4LjF4AVBIqxYq8zTE1QecDzbA4vB710gBa+IggUl/q0CnCjpuBX+gg54YSxk1pBQbo2uY9VfraGVSa6J+SpwJBL0bUY0mN1enPUX2pVVIlRyaxzJkJgmn8lF1cEJkAhXYW6kCXjjqtPC7SsSjYCywmvDIjpSbxImpU1V62BGgVcHMS1pyww5qarl03JxQAWcMwUo1KUPV7wXESqCK52u5UpJyuSS+SEhGROKcgmSLyfqp+g5nFKseWrq24f1EBPQl6ieCAnkQXVteflb2rw6Y1XdxXacjIr4G0qgAeqvhBgSCqvg5hArA6qVX8Gzzs0Z9btIqA5hqr0uQcDEw7aCmiMsR0eVeanHTRw/IqgqRGzp4hdVNwh8qWMLMIMcE7gNMgDER80BU1YpChKoOlwnVDoVWv0RQTC98PzpedPM3pjNLv4uGY5ygebbADU0k5YHnBhtENSIlBD1UtQgHVIQyZtw5zjeL2i5rWHH9/VzNyCTErhQKGwTXsBGnKfcIFlSw119++rK5Zcvo0g5nyFIIcwVsCK4+rAhk9OpXYK1w7YCMgL6Inn5z/+fO+0qXu/2bTemiq0IewvVfnXHLVbdVcHWCEAFkAspDnSny8paRmTq3ZGM8IOaeBgMqgkkrBw+FCPxvBIAfL4LIdzoahsGUUnYXYBKEHKz2LudfGjEOWOVILBOLq0QB3+OMvx+tLfp9ANS9tpMOSpp3R1BSqIav+c4SN6BFFgiq8fPGScysuiDjizVP5SasKpqY06qxeVlwDQWqeuSgQ56kp6efr/y7c3cuapp58yLeBSLLyrChsXygSbc2rn91XiISFEFsHVhe2rDfb6mbLiOejJOQmCOqIg++pxKlV6QJLUMwtDsaaibEUDbyO03EYwGO4yHBWdOaXbp629XTI/58yudFNcddZ914daW1651TqTUecT2Lb30Jx+JqQvpNVVOVIOefV8FRzMX1fZNtd4Zw7OO0qP01tOLa3blcjuYrUfN5iCqYstfvWnRW+6vHsidegcbVjnFSzBAxLNaQWlYS1mBlUSjrV6g6mSYuZU+mqYbjPp9a2fWPcBvCsMG1srXoPilVHse60kLBs+v0637lN3R8ws+u5iB4SnDLKRHvE26EJOGzFD5HIiLKaSpnTkDF7bA1sLhWNzeERnpNDaWDn7nALweLNpbeM+Ks/K6tPz6YpqpiKVkZaXXD1LCarlaDSegzCJys4nMqy1OZNZ50dV266LQb/lv7e0zgyB/w3YLfJfizqAqIREUF/hG2eQq9trt7k3Pbxzfe2l4/9PUGp2xU2CeFsIqQipBaUWsFakWtLxJcvQUze83l+PFvXvjuJc4T32yvm3SDCsz1waxVGzoJb0boo6ECiLUqsK3pilnOj/3ylFPlDfVORUGuEIzE43wCK2tRzxcwpwEAXSMaSflFTUpEBWKFVEJ5CAmUBcwCIhEDLS94LV5voUp3/P05Ay3O+OZU2gWM65GyqJIAIgr4hgWNOLD9jX953I0AdDC/wWIeiaRpVYoEDFUVIhYK+4oEFSWSaAcm8EEZtXLoHx3/YkFA0hKAxGrMdVyInhK8RoNfFFhJCoiEEIJ3v1U22mu7cznnzs+87KplLaNv6uIdnrFlo9b6ZEVILSBBICehRBYSIZDGr88Ys9xse/z5p09vbHBndsCtE+W0DzISjO2i8N6oRO21Wt6SEokN+BakQiSisBI9B0G7SAUsv9MgPq8mEQq74uGjJgoJ1wQFz8TTsFMWzMg1x0vOvP67umjRnx1InTTE6XZHrKiqWCUVDbtyEQUzoIpSUg2pgIiqtQAR1y93Rp01dzYfs/yCrtOuelz7e0w+v7B1agAlgKn+qj1dG81rZ9qO/cB4Zt2T0nA8u/WLjJtpMo6bZsdJseNk2KQajcl0mqJ7PI2Yk+4pNS758yUbBj4yM1yaSLuRgCGhEYkbCQ4EXDoBzz4ogeBP5KW/B2ZR902fHEsv/WKl4XjD7DJgfdUkpBGPJUxONBMVa926dh43J+5NHbPmSxVummSGUKBmEZAINFgzYAgryeTC1yIE9n9TXH7uwFunGlb3zdStrXC6xaiogsRqYvpycD+46k0UM6agChGFWICI6pc446m1T5hFS169aP2N383lcsy9BeuwISZfYqceigQdwZBbrnNdmEqZjnR5Dg5ssOjL8YuWmtz0PY++do5OXG5tlGhwwnpK2HEYhmx24bHkpMgrBODH/vll717/sRseyk7OfHKMVjUXKwYKtaGPaSwJD0SRnkkZNW1mHzqd0W898NVz3vPiT950SsqscIgZhhWqTsg39QGRlJtKgytzwXcc7iR0BXxzdSQVUPYlxsFZIzaFAmzgkqRZ/IUcpNDdN2Aov9E/9QNXfKdJKt8aL6eYmcPpKxaAz20Zi2an/L33rVlT7u7OOYODdNCOuWtHvfFKB+qVfQaEiZ2A08Kh9Sgxp9IpkLXO/G6+qzZt3BSr9WIT62CSjILhpYxaoDKXOqjK8ytZMDHIMjGDycTT6EU1lUm7ICnzbxu+BvN5Hz395jefuuBHL/j49Xvc4ce/PU7LT5yz2UC9S8bGqt54DJY1rsPc4kxxu7PrmjUnTf3Vzy951d6Vl26qc1zD4lsmY2LIiNSyYwzUeg2+Z4kSojuIkuukmLw0s+FwEnpsTAyAkeI6eFbpdxq3w2BsXFufSqXZ+Nk4mFQh3sBo0FAjip6Z+20/IshGwbT+up+Wdpy3dXxH3SfEDr22zRkz8GYgthKMSwsFMTXMZw1ADjZpklQLxmzHFGU6L+98dv0nqeWn46o5Jsrbw38+JJcDEw36AL6s0xf9eOTBrldMzs28WCvescTeYog1yqZIxtnJbvphqmvY1PUifxPRDbO5HBiV8vFs52C1yhgN+BkUDGwjBzDOFJtz/HmaFqgCPf2QsMj50O7Bc7bP2cZ8mxlup/Io1FYkHgQQ95IAFTZOup7LZhEmeMmNbSd1vCe9eHxuekf2Uqcuy+pHhVM0v1UYbgaeZ7Kd5BEOHciJCFh81o358XtffsvoSNPfu3rgnGbngNHKFMSvKEElIqolxeTRFHROZUlSLZi0rbNa3/6D+pMa/qG+46o9/f09prc3uB9OG++5N13n1amyBPqqcKxHaO2W9SfLUp4cAoC1yYkth6GU9fT08OX5/OT6v/vZO9IzW75YgWsCEghrmHgLwbEGwo0YvT3IeXQBmXXYjskp352nb1z45YEbdu167G9Gffd1RbS3VJCBr26o5PThUhFp/wCanZlbOupnPn3HZy++hr4EbPz7/nKrlh7MpEdTgTyRwz1LFSA/hQrqvQMPAEBP14hGk2mciT3Di9Mzj3jOnBPqbJmIlAO/cEuG0OiPjNinJkdCckqN5/1g3waLPFDfxf1du+95Y0umczGpekpqAhBUqd4fHVmZpssfgNLghr5az5BweeydMpWO9NgD9c6jxyhEiAzIsDCxwpAQGT8ts0gXh3cBQCh6IhVoK4/c5zgPZRWokIAFEshzVZShfkqKbkpGdyZeB1GgxRl6MO2iRcgpgpTYOMqBwIhU1TbqnGSKex9Kvu7IU/IALvvNP5w3eMnPNr3g3tt2vm9sxv3Lom1aXXE7HIs0bMifTmsFaYyhwZm4tys7+4U7P3PBDx9RYNOmnPOBwv6706kHy9axHhGRhq5tRq2Saqq+MnQ3m1D8F5oNTc2WH530Ou9LO9k0RyxtZRUQDEOVmWcr9ePeTHF3kAn3y5G5qB7+iCayj054Dxhv0Z1Z01gfuuqRBvyF0C/N4cly3QEZ83aEYMVvdW0pD+nv7zGZYwqPgNE7/uAFLxkf6nqjzM1tNKa4utEtMXMFDD+WswtclMXFrJey1ml4jOqar3EXZ77XdvI1DwbPH5gOMbwAcecMVCj0UA+Avv4gx6DGwhCAfwXwr2CC2rc0YuKAQUtLiej7NXCI9vcYen3BvuvM8nPgzUETppyUGPIA40IoPaSiWMhkLJ5lQSDqvvmfJ++/+Mbh4eb3O27Xa7Kpqa46noWRSgDrsoGPOkxVsrBO873c0PSNrjPP/B5R3t95+wvqfLRcM8xrTxFjywJmjtmWqo46Zkbr78PQQzOH2dSUAPx/OXDrqVdvUs0Njmy+8+XDEx1/DjvTnaa5ZfVu0ThUAYmtvogdVGwK015G1G18GJn66+qX1P2gYc2198bXKqFdIDYM61sHOHh0wGaAnu+wJ/aZNOqDoHy3qtsEcGUe63Mdqo61R5bJ9BsUei0AvPrbg0v2bi++aKLorPfLupgBRyAzDRn7WEunc+uvPn7e3aLRa3oEIFWNaTJSu39DjUNWDjUoXtXZsgCZrhR+n+c57B2BcBHEwF1W3fWAbgYICKZHnk6nHxEkoapmAHCXAboNwEpA18XdngEAG2xNxpmAxB8UTYU/iy3zItJWAL1MlYM5uUrX4PHUy3CCrQV3QgYiky//U/5G4p7mNj3UcPONe06bKpoXFL3UMUZs1hJKGVN5srkFt93SN3kbUW9Q0+X6CPm8EAF3yd3ueqyX+Wu3gC38ej6logu6DvSkgBcYYCr8+Why+mz450crYTb5+wFTtNsBTnOBpnlnF0lYvu8T/c+o6tG4z+i+TU31dPrbimtLs8UTxbOrjWobQR1ltZ66e9w63lXf4D7WeMqSByI/GM2B0Qclgj6zc3h3w8RTI52jT036J3Rfv2t+P73Q08M9UbOgpyCYffXi/QOP391efnipqE1MsYmYbNa62SVmF0740soLbvngIX1HwiPIVoN/n9v+mlVj+6ZfKLPeGkfKK1QlBSddVNd9LNWQuatzPW0munIuce1EFQx8IB3cpzYFxhLPzhQBXyod6bUJK5l4w5l58tVLZoYr6/xi8UR4/nJHpRMkroB9T93d6TralW1JPdK4rvFBosJkYrPEM70fz+xYwNPkf/x+T+NdHT3MPUf2c/P5H7+vx5YO/2+/s88m/EGP38F5qxKO9F791vf0f3Bav6drqfqHvUeqOc7l8Fs9h/2Blwcf+Wesdye3X3zigXte9rKhWzdetvvmF391//UvuHr/Vac9NHTFutFdv3zBzvITL30WAOjd613NgWu8Qu6+1AWAA3ef9/bZq1ZpqR+29BPS0k9Iy/9NWvkJaeUnrJWfwC9fs1p3b3rpO6OM9GnPLQfWI4xDkYfJ7+9egPr7e8wzux+H/g5Jmc/h4oL+jx50PVx4eQZ8XFXqKYAjb+no6AYwuGGDLDhl5rDf83Df8ekC1W9zfRZ6ryP+/nQ4mfz/8Ds8g9f9jnnUqtTTW+DhtZ00OJC4pxsCuKYQVlS/i3M8kgf195nt/N/4fFVQodDDkfCqxlM7mjDTs1aB/BFl3tHcbd3RnXn0QfpRqxl7qeNPN9Y7HlyUwFqB9SvwvTKcTAfGsife2HnOkouJCsUgHwPn89VKoTT5mhMm7th1dUdp63HWm9XYVGdefjLlnODTsjUv7jj9l7+Zn90+XTDHuh4a2DJMG7BBgDyAHLBuKxUA9PQc7D55mDEr8SkRnmmVstD9CLHYaPLQEd6PP3DmdvQ4ehw9/lSOIMj18FNX7B5YZbae5RUn/UiEGmi8iTjk8vnplWa2btWV2VWN/5A99tj7ib5WDqx4XtExdq+cWxke7WuVHWuodECDlpzGXiOh3F6Mm6Vhc/L9S15+2plEl89FG8n/6/fhaBA/ehw9jh7PLIiHmPT+wXPe0Tj1xLe4+JQ1jmPoYDdUACRItfOEbStJpv4BYX6cVOtYvGdn/Knj6/whqJ0TisnhyYEwBIJam15tJutXX7ao++avPx0efjSIHz2OHkePo8fTHCEkIhMTPW1zt+/49SJvyxqxJRsMX9bqoOYwJqtaITA7bgbELgCB9SsQv6wUDMni+UZtoS7Kkttq9tHxDy17fsuZ6Lh2OvQ20aN3AeCjl+DocfQ4ejyTIx/OxWxpKYylulr/btJZpcFIZgkkG5HrYCi9JTIMQP3KnPilSetXpq1IJbBaZWKipMWDRk6UAjh8QJd79UuaL6OOa6eQyx2FUY4G8aPH0ePo8Tsp5UOlaMfpN/ysVL/045XsGgYbMMTWmoxFMy+JiAyDjIEaAw3FihFwQtXZr1as9WF4yj2OKtm2D7Seet1Af3+PoXxejl75o3DK0ePocfT4HR2qIPTliP8hL3s3vfTv3Ol9/9QmT7JfmbWxvp2ISKlm8ExiKmNskKNQhYqIgjjdyOO8ek6buj6w+MU3XR4POcbRLPxoED96HD2OHr/zQB7ZkIzdc/4r/eHxvgYdeW6djEK8ItT6Go35OWhuN8V6bTLGJUo3YEbaMOt0/CrV2fKxtudee6vmcnw0Az8axI8eR4+jx+89IwdRHqL6pvqRXw/9mcxMv9nxpk+tw0xjmoqArQDqRe44gZSZHahJoyhZVNA0LOnGX3Fj9sftz1t9BdHl3tEAfjSIHz2OHkePP+CRlLurdjsT2xqf7Q8XX6Bl71nWlo9RXxpBkgnHkcw5rjPJJr0N6fQ92lx/Z9fanz9W3RiOXNDz/+rx/wMN6YimxahuIwAAAABJRU5ErkJggg==" alt="SigaLicita" class="lg-esc"><img src="data:image/png;base64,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" alt="SigaLicita" class="lg-cla"></span></a>
    <a class="aba" id="aba-lic" href="/" aria-current="page"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round"><circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/></svg>Licitações</a>
    <button type="button" class="aba" id="aba-op" aria-pressed="false" title="Licitações que você salvou"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linejoin="round"><path d="M12 3.5l2.6 5.3 5.9.9-4.3 4.1 1 5.8-5.2-2.7-5.2 2.7 1-5.8-4.3-4.1 5.9-.9z"/></svg>Oportunidades <b id="n-salvas">0</b></button>
    <a class="aba" id="aba-msg" href="/mensagens" title="Mensagens do Pregoeiro e disputas ao vivo (abre em janela separada)"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12a8 8 0 0 1-11.6 7.1L4 20l1-4.6A8 8 0 1 1 21 12z"/></svg>Mensagens do Pregoeiro <b class="nmsg" id="n-msg" hidden>0</b></a>
    <a class="aba" id="aba-alerta" href="/alertas" title="Escolha o que quer receber no e-mail do dia"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M6 8a6 6 0 0 1 12 0c0 7 3 9 3 9H3s3-2 3-9"/><path d="M10.3 21a1.94 1.94 0 0 0 3.4 0"/></svg>Alertas</a>
    <a class="aba" id="aba-gasto" href="/gastos" title="Quanto o governo comprou de cada produto"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round"><path d="M4 20h16"/><path d="M7 16v-5"/><path d="M12 16V6"/><path d="M17 16v-8"/></svg>Gastos<span class="so-pc">do governo</span></a>
    <span id="salva-slot"></span>
    <div class="lat-pe">
      <!--CONTA-LAT-->
    </div>
  </nav>

  <div class="grade">
    <aside id="filtros">
      <details open id="box-uf"><summary>Estado</summary>
        <div id="f-ufs"></div>
      </details>
      <details open><summary>Tipo</summary>
        <div class="data-box"><div class="modo" id="f-tipo">
          <button type="button" data-t="Produto" aria-pressed="true">Só produtos</button>
          <button type="button" data-t="" aria-pressed="false">Tudo</button>
          <button type="button" data-t="Serviço" aria-pressed="false">Só serviços</button>
        </div></div>
      </details>
      <details open><summary>Portal</summary>
        <div id="f-portal"></div>
      </details>
      <details open><summary>Categoria</summary>
        <div id="f-cat"></div>
      </details>
      <details open><summary>Data da disputa</summary>
        <div class="data-box">
          <input type="date" id="dia" aria-label="Data da disputa (prazo da proposta)">
          <div class="modo" id="modo-dia">
            <button type="button" data-m="no" aria-pressed="true">No dia</button>
            <button type="button" data-m="apartir" aria-pressed="false">A partir do dia</button>
          </div>
          <div class="atalhos" id="atalhos-dia">
            <button type="button" data-d="0">Hoje</button><button type="button" data-d="1">Amanhã</button><button type="button" data-d="3">+3 dias</button><button type="button" data-d="7">+7 dias</button><button type="button" data-d="">Limpar</button>
          </div>
        </div>
      </details>
      <details open><summary>Ordenar por</summary>
        <div class="ordem" id="f-ordem">
          <button type="button" data-o="encerra" aria-pressed="true">Encerra primeiro</button>
          <button type="button" data-o="recentes" aria-pressed="false">Publicadas há menos tempo</button>
          <button type="button" data-o="maior" aria-pressed="false">Maior valor</button>
          <button type="button" data-o="menor" aria-pressed="false">Menor valor</button>
        </div>
      </details>
      <details open><summary>Modalidade</summary>
        <div id="f-mod"></div>
      </details>
      <details><summary>Prazo para proposta</summary>
        <div id="f-prazo"></div>
      </details>
      <details><summary>Valor estimado (R$)</summary>
        <div class="vals"><input id="vmin" inputmode="numeric" placeholder="mínimo" aria-label="Valor mínimo"><input id="vmax" inputmode="numeric" placeholder="máximo" aria-label="Valor máximo"></div>
      </details>
    </aside>

    <main class="res" id="res" aria-live="polite"></main>
  </div>
  <footer>Dados: PNCP, Portal Nacional de Contratações Públicas. Confira sempre o edital no portal antes de participar.</footer>
</div>

<script>
// ===== Mudança de endereço: o endereço antigo leva as Oportunidades e preferências para sigalicita.com.br =====
// (cada endereço tem a sua "gaveta" no navegador; assim nada se perde)
(function () {
  const NOVO = "sigalicita.com.br";
  if (location.hostname.endsWith(".onrender.com")) {
    let pacote = "";
    try {
      const d = {s: localStorage.getItem("busca_salvas") || "", p: localStorage.getItem("busca_pref") || ""};
      if (d.s || d.p) pacote = "#importar=" + encodeURIComponent(JSON.stringify(d));
    } catch (e) {}
    location.replace("https://" + NOVO + location.pathname + location.search + pacote);
    throw new Error("Indo para o endereço novo: " + NOVO);  // para aqui; a página nova carrega em seguida
  }
  if (location.hash.startsWith("#importar=")) {
    try {
      const d = JSON.parse(decodeURIComponent(location.hash.slice(10)));
      if (d.s) {
        const antigas = JSON.parse(d.s) || {}, atuais = JSON.parse(localStorage.getItem("busca_salvas") || "{}") || {};
        localStorage.setItem("busca_salvas", JSON.stringify(Object.assign(antigas, atuais)));  // junta as duas, sem perder nenhuma
      }
      if (d.p && !localStorage.getItem("busca_pref")) localStorage.setItem("busca_pref", d.p);
    } catch (e) {}
    history.replaceState(null, "", location.pathname + location.search);
  }
})();
// ===== Busca direto do navegador no PNCP =====
// O PNCP recusa a maioria dos pedidos que vêm do Render (muitos sites usam o mesmo endereço de lá).
// Por isso o próprio navegador da usuária busca no PNCP, com a internet dela. O servidor fica de reserva.
const CFG = __CONFIG_PNCP__;
const PNCP_URL = "https://pncp.gov.br/api/consulta/v1/contratacoes/proposta";
function semAc(s) { return String(s || "").normalize("NFKD").replace(/[^\x00-\x7f]/g, "").toLowerCase(); }
function escRe(s) { return s.replace(/[.*+?^${}()|[\]\\\/-]/g, "\\$&"); }
function padraoP(w) { w = w.trim(); const p = escRe(w); return w.length <= 6 ? p + "(?:s|es)?(?![a-z])" : p; }
const CAT_RE = CFG.categorias.map(([n, ws]) => [n, new RegExp("(?<![a-z])(?:" + ws.map(padraoP).join("|") + ")")]);
const SERV_RE = new RegExp("(?<![a-z])(?:" + CFG.servico.map(escRe).join("|") + ")(?![a-z])");
const PROD_RE = new RegExp("(?<![a-z])(?:" + CFG.produto.map(escRe).join("|") + ")");
const FORTE_RE = /(?<![a-z])(prestacao de servic|contratacao de (?:servic|empresa)|servicos? (?:de|para)|mao de obra|obras?|reforma|pavimenta|engenharia|locacao|terceiriza|vigilancia|consultoria|assessoria)/;
function categoriasDe(t) { t = semAc(t).replaceAll("mao de obra", "mao-de-servico"); const c = CAT_RE.filter(([, rx]) => rx.test(t)).map(([n]) => n); return c.length ? c : ["Outros"]; }
function tipoDe(t) { t = semAc(t); if (SERV_RE.test(t)) return PROD_RE.test(t) && !FORTE_RE.test(t) ? "Produto" : "Serviço"; return "Produto"; }
function portalDe(c) {
  const u = semAc(c.usuarioNome), links = ["linkSistemaOrigem", "linkProcessoEletronico"].map((k) => String(c[k] || "").toLowerCase()).join(" ");
  for (const [nome, nomes, doms] of CFG.portais) if (nomes.some((n) => u.includes(n)) || doms.some((d) => links.includes(d))) return nome;
  return String(c.usuarioNome || "Não informado").trim().slice(0, 60);
}
function linkCompras(c) {
  const uasg = String((c.unidadeOrgao || {}).codigoUnidade || "").replace(/\D/g, ""), num = String(c.numeroCompra || "").replace(/\D/g, "");
  const mod = {6: "05", 8: "06"}[c.modalidadeId];
  if (uasg.length !== 6 || !num || !mod || !c.anoCompra) return "";
  return "https://cnetmobile.estaleiro.serpro.gov.br/comprasnet-web/public/compras/acompanhamento-compra?compra=" + uasg + mod + String(parseInt(num, 10)).padStart(5, "0") + c.anoCompra;
}
function resumirP(c) {
  const org = c.orgaoEntidade || {}, und = c.unidadeOrgao || {}, controle = String(c.numeroControlePNCP || "");
  const m = controle.match(/^(\d{14})-\d+-(\d+)\/(\d{4})$/), portal = portalDe(c), obj = String(c.objetoCompra || "");
  let origem = c.linkSistemaOrigem || ""; if (origem && !String(origem).startsWith("http")) origem = "https://" + origem;
  const cats = categoriasDe(obj), sa = semAc(obj + " " + String(c.informacaoComplementar || ""));
  return {
    id: controle, numero: `${c.numeroCompra || ""}/${c.anoCompra || ""}`.replace(/^\/+|\/+$/g, ""),
    modalidade: c.modalidadeId, modalidadeNome: c.modalidadeNome || CFG.modalidades[c.modalidadeId] || "",
    disputa: c.modoDisputaNome || "", srp: !!c.srp, orgao: org.razaoSocial || "", cnpj: String(org.cnpj || "").replace(/\D/g, ""),
    unidade: und.nomeUnidade || "", uasg: String(und.codigoUnidade || ""), municipio: und.municipioNome || "", uf: und.ufSigla || "",
    objeto: obj.replace(/\s+/g, " ").trim(), valor: c.valorTotalEstimado ?? null,
    abertura: String(c.dataAberturaProposta || "").slice(0, 16), encerramento: String(c.dataEncerramentoProposta || "").slice(0, 16),
    publicacao: String(c.dataPublicacaoPncp || "").slice(0, 16), portal, categorias: cats, tipo: tipoDe(obj),
    assistencia: cats.includes("Eletrodomésticos") || CFG.assistencia.some((x) => sa.includes(x)),
    processo: String(c.processo || ""), amparo: (c.amparoLegal || {}).nome || "",
    esfera: {F: "Federal", E: "Estadual", M: "Municipal", D: "Distrital"}[org.esferaId] || "",
    poder: {E: "Executivo", L: "Legislativo", J: "Judiciário", N: "Não se aplica"}[org.poderId] || "",
    situacao: c.situacaoCompraNome || "",
    linkPncp: m ? `https://pncp.gov.br/app/editais/${m[1]}/${m[3]}/${parseInt(m[2], 10)}` : "",
    linkPortal: origem || (portal === "Compras.gov.br" ? linkCompras(c) : ""),
  };
}
// no máximo 4 pedidos ao mesmo tempo, para o PNCP não recusar
let VAGAS = 4; const ESPERA = [];
const PRIORIDADE = new Set();  // estados que ela marcou: passam na frente
async function vaga(prio) { if (VAGAS > 0) { VAGAS--; return; } await new Promise((ok) => prio ? ESPERA.unshift(ok) : ESPERA.push(ok)); }
function soltaVaga() { const prox = ESPERA.shift(); if (prox) prox(); else VAGAS++; }
const dormir = (ms) => new Promise((ok) => setTimeout(ok, ms));
let PAUSA_ATE = 0;  // quando o PNCP pede para esperar, todos os pedidos esperam juntos
function doisd(n) { return String(n).padStart(2, "0"); }
async function paginaP(uf, mod, pg) {
  const fim = new Date(); fim.setDate(fim.getDate() + 120);
  const url = `${PNCP_URL}?dataFinal=${fim.getFullYear()}${doisd(fim.getMonth() + 1)}${doisd(fim.getDate())}&codigoModalidadeContratacao=${mod}&uf=${uf}&pagina=${pg}&tamanhoPagina=50`;
  for (let t = 1; t <= 5; t++) {
    let r;
    if (PAUSA_ATE > Date.now()) await dormir(PAUSA_ATE - Date.now());
    await vaga(PRIORIDADE.has(uf));
    try { r = await fetch(url, {headers: {Accept: "application/json"}}); }
    catch (e) {
      // o PNCP às vezes recusa (limite de consultas) sem deixar o navegador ler a resposta: espera e tenta de novo
      soltaVaga(); if (t >= 4) throw new Error("sem conexão com o PNCP");
      PAUSA_ATE = Math.max(PAUSA_ATE, Date.now() + 4000 * t); continue;
    }
    try {
      if (r.status === 204) return {};
      if (r.ok) { const txt = await r.text(); return txt.trim() ? JSON.parse(txt) : {}; }
    } finally { soltaVaga(); }
    if ((r.status < 500 && r.status !== 429) || t === 5) throw new Error("PNCP respondeu " + r.status);
    if (r.status === 429) PAUSA_ATE = Math.max(PAUSA_ATE, Date.now() + 5000 * t);
    await dormir((r.status === 429 ? 5000 : 2000) * t);
  }
  return {};
}
const CACHE_P = {};
async function modalidadeP(uf, mod) {
  const k = uf + "|" + mod;
  if (CACHE_P[k] && Date.now() - CACHE_P[k].quando < 2 * 3600 * 1000) return CACHE_P[k].res;
  const p1 = await paginaP(uf, mod, 1);
  let itens = (p1.data || []).slice();
  const tot = p1.totalPaginas || 1, pags = Math.min(100, tot), outras = [];  // até 5.000 por modalidade em cada estado
  for (let pg = 2; pg <= pags; pg++) outras.push(paginaP(uf, mod, pg));
  const rs = await Promise.allSettled(outras);
  // páginas que o PNCP recusou: espera um pouco e tenta de novo, uma de cada vez
  let faltaram = 0;
  for (let i = 0; i < rs.length; i++) {
    if (rs[i].status === "fulfilled") { itens = itens.concat(rs[i].value.data || []); continue; }
    faltaram++;  // já tentou 5 vezes: mostra as que vieram e avisa que faltou um pedaço
  }
  const d = new Date(), agora = `${d.getFullYear()}-${doisd(d.getMonth() + 1)}-${doisd(d.getDate())}T${doisd(d.getHours())}:${doisd(d.getMinutes())}`;
  const lista = itens.map(resumirP).filter((x) => !(x.encerramento && x.encerramento < agora));
  const res = {itens: lista, cortado: tot > 100, faltaram};
  if (!faltaram) CACHE_P[k] = {quando: Date.now(), res};
  return res;
}
async function buscarEstadoDireto(uf, mods) {
  const itens = [], erros = [], cortadas = [], vistos = new Set();
  const rs = await Promise.allSettled(mods.map((m) => modalidadeP(uf, m)));
  rs.forEach((r, i) => {
    const nome = CFG.modalidades[mods[i]] || mods[i];
    if (r.status === "rejected") { erros.push(msgPncp(nome + ": " + r.reason.message)); return; }
    r.value.itens.forEach((x) => { if (!vistos.has(x.id)) { vistos.add(x.id); itens.push(x); } });
    if (r.value.faltaram) erros.push(`${nome}: faltou ${r.value.faltaram === 1 ? "1 página" : r.value.faltaram + " páginas"} (o PNCP pediu para esperar)`);
    if (r.value.cortado) cortadas.push(nome);
  });
  const d = new Date();
  return {uf, itens, erros, cortadas, atualizado: `${doisd(d.getDate())}/${doisd(d.getMonth() + 1)}/${d.getFullYear()} ${doisd(d.getHours())}:${doisd(d.getMinutes())}`};
}
// deixa a mensagem de erro do PNCP curta e sem códigos de página
function msgPncp(t) {
  t = String(t || "");
  const nome = (t.match(/^([^:]{2,40}):/) || [])[1];
  if (/429|Limite de requisi/i.test(t)) return (nome ? nome + ": " : "") + "o PNCP pediu para esperar (muitas consultas ao mesmo tempo)";
  return t.replace(/<[^>]*>/g, " ").replace(/\s+/g, " ").trim().slice(0, 160);
}
// tenta direto; se o navegador não conseguir falar com o PNCP, usa o servidor como antes
async function buscarEstado(uf, mods) {
  try {
    const d = await buscarEstadoDireto(uf, mods);
    if (d.itens.length || !d.erros.some((e) => e.includes("sem conexão"))) return d;
  } catch (e) {}
  const r = await fetch(`/api/busca?uf=${uf}&mods=${mods.join(",")}`), d = await r.json();
  if (!r.ok) throw new Error(msgPncp(d.erro || "Falha na busca."));
  d.erros = (d.erros || []).map(msgPncp);
  return d;
}
const $ = (s) => document.querySelector(s);
document.addEventListener("click", async (ev) => {
  const bt = ev.target.closest(".copiar");
  if (!bt) return;
  const texto = bt.dataset.t || "";
  try { await navigator.clipboard.writeText(texto); }
  catch (e) { const t = document.createElement("textarea"); t.value = texto; document.body.appendChild(t); t.select(); document.execCommand("copy"); t.remove(); }
  if (!bt.dataset.rot) bt.dataset.rot = bt.textContent;
  bt.textContent = "✓ Copiado"; bt.classList.add("ok");
  clearTimeout(bt._tm); bt._tm = setTimeout(() => { bt.textContent = bt.dataset.rot; bt.classList.remove("ok"); }, 1500);
});
const esc = (s) => String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const brl = (v) => v == null ? "não informado" : Number(v) === 0 ? "Sigiloso" : "R$ " + Number(v).toLocaleString("pt-BR", {minimumFractionDigits: 2, maximumFractionDigits: 2});
const semAcento = (s) => String(s || "").normalize("NFD").replace(/[̀-ͯ]/g, "").toLowerCase();
// raiz da palavra: tira o plural/singular do fim, para "fraldas" achar "fralda" e "cartão" achar "cartões"
function raiz(w) {
  if (w.length < 4) return w;
  let m;
  if ((m = w.match(/^(.{3,})(?:oes|aes|aos|ao)$/))) return m[1];         // cartões, cartão -> cart
  if ((m = w.match(/^(.{3,})eis$/))) return m[1] + "e";                   // papéis -> pape (acha papel)
  if ((m = w.match(/^(.{3,}[aeiou])is$/))) return m[1];                   // hospitais -> hospita
  if ((m = w.match(/^(.{2,}[rzs])es$/))) return m[1];                   // colheres -> colher, luzes -> luz
  if ((m = w.match(/^(.{3,}[aeiou])l$/))) return m[1];                    // papel -> pape, hospital -> hospita
  if ((m = w.match(/^(.{3,})s$/))) return m[1];                           // fraldas -> fralda, geriátricas -> geriatrica
  return w;
}
const CONSULTA = "https://score.sigalicita.com.br/?cnpj=";
const MEUS = ["Compras.gov.br", "ComprasMG", "SISLOG", "Licitar Digital", "Portal de Compras Públicas", "Licitações-e"];
const UFS = [["AC","Acre"],["AL","Alagoas"],["AP","Amapá"],["AM","Amazonas"],["BA","Bahia"],["CE","Ceará"],["DF","Distrito Federal"],["ES","Espírito Santo"],["GO","Goiás"],["MA","Maranhão"],["MT","Mato Grosso"],["MS","Mato Grosso do Sul"],["MG","Minas Gerais"],["PA","Pará"],["PB","Paraíba"],["PR","Paraná"],["PE","Pernambuco"],["PI","Piauí"],["RJ","Rio de Janeiro"],["RN","Rio Grande do Norte"],["RS","Rio Grande do Sul"],["RO","Rondônia"],["RR","Roraima"],["SC","Santa Catarina"],["SP","São Paulo"],["SE","Sergipe"],["TO","Tocantins"]];
const MODS = [[6,"Pregão Eletrônico"],[8,"Dispensa"],[4,"Concorrência Eletrônica"],[7,"Pregão Presencial"],[5,"Concorrência Presencial"],[12,"Credenciamento"],[9,"Inexigibilidade"],[1,"Leilão Eletrônico"]];
const PRAZOS = [["", "Qualquer prazo"], ["2", "Encerra em até 2 dias"], ["7", "Encerra em até 7 dias"], ["30", "Encerra em até 30 dias"]];

let DADOS = null, ORDEM = "encerra", MOSTRAR = 40, PRAZO = "", DIA = "", MODO_DIA = "no";
let PREF = { uf: "DF", portais: ["Compras.gov.br"], mods: [6, 8, 4, 7, 5, 12], cats: [], tipo: "Produto", ufs: [] };
try { Object.assign(PREF, JSON.parse(localStorage.getItem("busca_pref") || "{}")); } catch (e) {}
if (!Array.isArray(PREF.cats)) PREF.cats = [];
if (typeof PREF.tipo !== "string") PREF.tipo = "Produto";
PREF.cats = PREF.cats.filter((k) => k !== "Serviços" && k !== "Construção e manutenção");
function salvar() { try { localStorage.setItem("busca_pref", JSON.stringify(PREF)); } catch (e) {} }

$("#uf").innerHTML = `<option value="BR">BRASIL — todos os estados</option>` + UFS.map(([s, n]) => `<option value="${s}">${s} — ${n}</option>`).join("");
$("#uf").value = "DF";  // abre sempre no DF; Brasil só se ela escolher
$("#f-prazo").innerHTML = PRAZOS.map(([v, t], i) => `<label class="opc"><input type="radio" name="prazo" value="${v}"${i === 0 ? " checked" : ""}><span>${t}</span></label>`).join("");

function diasAte(s) {
  if (!s) return null;
  const d = new Date(s.length === 16 ? s + ":00" : s);
  if (isNaN(d)) return null;
  return (d - new Date()) / 86400000;
}
function textoPrazo(dias) {
  if (dias == null) return "";
  // conta pelos dias do calendário: encerra amanhã às 03h é "amanhã", não "hoje"
  const fim = new Date(Date.now() + dias * 86400000), hoje = new Date();
  const d0 = new Date(hoje.getFullYear(), hoje.getMonth(), hoje.getDate());
  const d1 = new Date(fim.getFullYear(), fim.getMonth(), fim.getDate());
  const n = Math.round((d1 - d0) / 86400000);
  if (n <= 0) return "Encerra hoje";
  if (n === 1) return "Encerra amanhã";
  return `Faltam ${n} dias`;
}
function dataHora(s) {
  const m = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})/.exec(s || "");
  return m ? `${m[3]}/${m[2]}/${m[1]} às ${m[4]}:${m[5]}` : "não informado";
}
function numero(v) { const n = parseFloat(String(v || "").replace(/\./g, "").replace(",", ".")); return isNaN(n) ? null : n; }

function contar(lista, campo) { const c = {}; lista.forEach((x) => { c[x[campo]] = (c[x[campo]] || 0) + 1; }); return c; }

function filtrar() {
  if (!DADOS) return [];
  const q = semAcento($("#q").value).trim().split(/\s+/).filter(Boolean).map(raiz);
  const nosItens = NOS_ITENS[chaveItens()] || null;
  const vmin = numero($("#vmin").value), vmax = numero($("#vmax").value);
  const lim = PRAZO ? parseFloat(PRAZO) : null;
  const hoje = agoraLocal().slice(0, 10);  // as que encerram hoje não dão mais tempo de participar
  return DADOS.itens.filter((x) =>
    (!x.encerramento || x.encerramento.slice(0, 10) > hoje) &&
    (!PREF.portais.length || PREF.portais.includes(x.portal)) &&
    (!PREF.tipo || (x.tipo || "Produto") === PREF.tipo) &&
    (DADOS.uf !== "BR" || !UFSEL.length || UFSEL.includes(x.uf)) &&
    (!PREF.cats.length || (x.categorias || []).some((c) => PREF.cats.includes(c))) &&
    (!q.length || q.every((p) => semAcento(x.objeto + " " + x.orgao + " " + x.unidade + " " + x.municipio).includes(p)) || (nosItens && nosItens.has(x.id))) &&
    (vmin == null || (x.valor || 0) >= vmin) && (vmax == null || (x.valor != null && x.valor <= vmax)) &&
    (lim == null || (diasAte(x.encerramento) != null && diasAte(x.encerramento) <= lim)) &&
    (!DIA || (x.encerramento && (MODO_DIA === "no" ? x.encerramento.slice(0, 10) === DIA : x.encerramento.slice(0, 10) >= DIA)))
  ).sort((a, b) => {
    if (ORDEM === "recentes") return (b.publicacao || "").localeCompare(a.publicacao || "");
    if (ORDEM === "maior") return (b.valor || 0) - (a.valor || 0);
    if (ORDEM === "menor") return (a.valor ?? Infinity) - (b.valor ?? Infinity);
    return (a.encerramento || "9").localeCompare(b.encerramento || "9");
  });
}

// portais grátis e pagos para o fornecedor (os que o site não conhece ficam sem etiqueta)
const CUSTO_PORTAL = {"Compras.gov.br": "gratis", "ComprasMG": "gratis", "SISLOG": "gratis", "Compras RJ": "gratis", "Banrisul (RS)": "gratis", "Licitações-e": "gratis",
  "Licitar Digital": "pago", "Portal de Compras Públicas": "pago", "BLL Compras": "pago", "Licitanet": "pago", "BNC Compras": "pago"};
function etiquetaCusto(p) {
  const c = CUSTO_PORTAL[p];
  return c ? `<span class="custo ${c}" title="${c === "pago" ? "Portal cobra do fornecedor para participar" : "Portal gratuito para o fornecedor"}">${c === "pago" ? "Pago" : "Grátis"}</span>` : "";
}
function desenharPortais() {
  const c = DADOS ? contar(DADOS.itens, "portal") : {};
  const outros = Object.keys(c).filter((p) => !MEUS.includes(p)).sort((a, b) => c[b] - c[a]);
  const linha = (p, meu) => `<label class="opc${meu ? " meu" : ""}"><input type="checkbox" data-portal="${esc(p)}"${PREF.portais.includes(p) ? " checked" : ""}><span>${esc(p)}</span><span class="n">${c[p] || 0}</span></label>`;
  $("#f-portal").innerHTML =
    `<div class="sub">Meus portais</div>` + MEUS.map((p) => linha(p, true)).join("") +
    `<div style="display:flex;gap:12px;margin:6px 0 2px"><button type="button" class="mini-bt" data-sel="meus">Só os meus</button><button type="button" class="mini-bt" data-sel="todos">Todos</button></div>` +
    (outros.length ? `<details><summary style="font-size:11px">Outros portais (${outros.length})</summary>${outros.map((p) => linha(p, false)).join("")}</details>` : "");
}
function desenharCats() {
  const c = {};
  if (DADOS) DADOS.itens.filter((x) => (!PREF.portais.length || PREF.portais.includes(x.portal)) && (!PREF.tipo || (x.tipo || "Produto") === PREF.tipo))
    .forEach((x) => (x.categorias || []).forEach((k) => { c[k] = (c[k] || 0) + 1; }));
  const nomes = Object.keys(c).sort((a, b) => (a === "Outros") - (b === "Outros") || c[b] - c[a]);
  PREF.cats.forEach((k) => { if (!nomes.includes(k)) nomes.push(k); });
  const todas = nomes.length && nomes.every((k) => PREF.cats.includes(k));
  $("#f-cat").innerHTML = (nomes.length ? `<label class="opc" style="border-bottom:1px solid var(--line);padding-bottom:7px;margin-bottom:3px"><input type="checkbox" data-todascat="1"${todas ? " checked" : ""}><span><b>Todas</b></span></label>` : "") + (nomes.length ? nomes.map((k) => `<label class="opc"><input type="checkbox" data-cat="${esc(k)}"${PREF.cats.includes(k) ? " checked" : ""}><span>${k === "Eletrodomésticos" ? "🔧 " : ""}${esc(k)}</span><span class="n">${c[k] || 0}</span></label>`).join("") : `<p class="loc">As categorias aparecem depois da busca.</p>`) +
    (PREF.cats.length ? `<button type="button" class="mini-bt" data-limpacat="1">Mostrar todas as categorias</button>` : "");
}
let UFSEL = [];
function desenharUfs() {
  const atual = $("#uf").value;
  const c = {}, st = (DADOS && DADOS.status) || {};
  if (DADOS && DADOS.uf === "BR") filtrar().forEach((x) => { c[x.uf] = (c[x.uf] || 0) + 1; });
  const falhos = UFS.map((u) => u[0]).filter((u) => st[u] === "erro");
  $("#f-ufs").innerHTML = `<div class="ufs">` +
    `<button type="button" class="ufc br" data-uf="BR" aria-pressed="${atual === "BR"}" title="Todos os estados">Brasil</button>` +
    UFS.map(([u, n]) => {
      const sel = atual === u, s = DADOS && DADOS.uf === "BR" ? st[u] : null;
      const cls = s === "erro" ? " uf-erro" : c[u] ? " uf-ok" : "";
      const dica = n + (s === "erro" ? ": o PNCP não respondeu" : c[u] ? `: ${c[u]} licitaç${c[u] === 1 ? "ão" : "ões"} com a sua busca` : s === "ok" ? ": nenhuma licitação com a sua busca" : DADOS && DADOS.uf === "BR" ? ": ainda buscando..." : "");
      return `<button type="button" class="ufc${cls}" data-uf="${u}" aria-pressed="${sel}" title="${esc(dica)}">${u}</button>`;
    }).join("") + `</div>` +
    `<div class="uf-info">${falhos.length ? `<b style="color:var(--bad)">${falhos.join(", ")}: o PNCP não respondeu.</b> Clique em Buscar para tentar de novo.` : "Clique num estado, ou em Brasil para todos."}</div>`;
}
function desenharMods() {
  const c = DADOS ? contar(DADOS.itens, "modalidade") : {};
  $("#f-mod").innerHTML = MODS.map(([id, nome]) => `<label class="opc"><input type="checkbox" data-mod="${id}"${PREF.mods.includes(id) ? " checked" : ""}><span>${nome}</span><span class="n">${DADOS && PREF.mods.includes(id) ? (c[id] || 0) : ""}</span></label>`).join("");
}

function cartao(x, emSalvas) {
  const dias = diasAte(x.encerramento), meu = MEUS.includes(x.portal);
  const encerrada = x.encerramento && x.encerramento < agoraLocal();
  const urg = dias != null && dias <= 2;
  return `<article class="card${meu ? " meu" : ""}">
    <div class="tags">
      ${x.numero || x.uasg ? `<span class="tag num">${esc(x.numero || "")}${x.numero && x.uasg ? " · " : ""}${x.uasg ? "UASG " + esc(x.uasg) : ""}</span>` : ""}
      <span class="tag mod">${esc(x.modalidadeNome)}</span>
      ${x.srp ? `<span class="tag srp">Registro de preços</span>` : ""}
      ${encerrada ? `<span class="tag encerrada">Encerrada</span>` : dias != null ? `<span class="tag prazo${urg ? " urg" : ""}">${textoPrazo(dias)}</span>` : ""}
      <span class="tag">📍 ${esc(x.uf)}</span>
      
      ${seloPortal(x.portal)}
      ${(x.categorias || []).filter((k) => k !== "Outros").map((k) => `<span class="tag cat">${esc(k)}</span>`).join("")}
      ${x.tipo === "Serviço" ? `<span class="tag">Serviço</span>` : ""}
      ${!emSalvas && achadaSoNosItens(x) ? `<span class="tag nos-itens" title="O produto que você procurou está na lista de itens desta licitação">🔎 nos itens</span>` : ""}
    </div>
    <div class="corpo">
      <h3><a href="/licitacao?id=${encodeURIComponent(x.id)}" target="_blank" rel="noopener">${esc(x.orgao)}</a></h3>
      <p class="obj"><a href="/licitacao?id=${encodeURIComponent(x.id)}" target="_blank" rel="noopener" title="Abrir a página da licitação">${esc(x.objeto)}</a></p>
      <div class="loc">${esc([x.municipio, x.uf].filter(Boolean).join(" · "))}${x.unidade ? " · " + esc(x.unidade) : ""}</div>
    </div>
    <div class="lado">
      <div><span>Valor estimado</span><b>${brl(x.valor)}</b></div>
      <div class="ate"><span>Propostas até</span><b class="${urg ? "" : "ok"}">${dataHora(x.encerramento)}</b></div>
    </div>
    <div class="acoes">
      ${x.linkPortal ? `<a class="pri" href="${esc(x.linkPortal)}" target="_blank" rel="noopener">${x.portal === "Compras.gov.br" ? "ComprasGov" : esc(x.portal.length > 28 ? "Portal" : x.portal)}</a>` : ""}
      ${x.linkPncp ? `<a href="${esc(x.linkPncp)}" target="_blank" rel="noopener">Ver no PNCP</a>` : ""}
      ${x.cnpj ? htmlNota(x.cnpj) : ""}
      ${emSalvas ? `<button type="button" class="remover" data-salvar="${esc(x.id)}">🗑 Remover</button>`
        : SALVAS[x.id] ? `<span class="ja-salva" title="Esta licitação está nas suas Oportunidades">⭐ Salva</span>` : ""}
    </div>
    ${ABERTOS[x.id] ? `<div class="det">${painelDet(DET[x.id], x)}</div>` : ""}
  </article>`;
}

const ABERTOS = {}, DET = {};
// ===== Oportunidades: licitações salvas (ficam guardadas neste navegador) =====
let SALVAS = {}, VER_SALVAS = false;
try { SALVAS = JSON.parse(localStorage.getItem("busca_salvas") || "{}") || {}; } catch (e) { SALVAS = {}; }
function agoraLocal() { const d = new Date(), z = (n) => String(n).padStart(2, "0"); return `${d.getFullYear()}-${z(d.getMonth() + 1)}-${z(d.getDate())}T${z(d.getHours())}:${z(d.getMinutes())}`; }
function guardarSalvas() {
  try { localStorage.setItem("busca_salvas", JSON.stringify(SALVAS)); } catch (e) {}
  $("#n-salvas").textContent = Object.keys(SALVAS).length;
}
function alternarSalva(id) {
  if (SALVAS[id]) delete SALVAS[id];
  else {
    const x = DADOS && DADOS.itens.find((i) => i.id === id);
    if (!x) return;
    SALVAS[id] = Object.assign({}, x, {salvaEm: Date.now()});
  }
  guardarSalvas(); desenhar();
}
function botaoSalvarDet(id) {
  return SALVAS[id]
    ? `<button type="button" class="salvar on" data-salvar-det="1" title="Clique para tirar das Oportunidades">⭐ Salva nas Oportunidades${(SALVAS[id].meusItens || []).length ? ` (${SALVAS[id].meusItens.length} ${SALVAS[id].meusItens.length === 1 ? "item" : "itens"})` : ""}</button>`
    : `<button type="button" class="salvar" data-salvar-det="1" title="Guardar em Oportunidades para analisar depois">☆ Salvar</button>`;
}
// salvou em outra aba (na página da licitação): a busca atualiza o número e os botões sozinha
window.addEventListener("storage", (e) => {
  if (e.key !== "busca_salvas") return;
  try { SALVAS = JSON.parse(e.newValue || "{}") || {}; } catch (er) { SALVAS = {}; }
  $("#n-salvas").textContent = Object.keys(SALVAS).length;
  if (!document.querySelector("#pg")) desenhar();
});
function botaoSalvarTodas(lista) {
  if (!lista.length) return "";
  const faltam = lista.filter((x) => !SALVAS[x.id]).length;
  if (!faltam) return `<span class="salvar-todas ic feito" title="Todas desta busca já estão nas Oportunidades" aria-label="Todas salvas"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round" stroke-linecap="round"><path d="M10.5 3.5l2.4 4.9 5.4.8-3.9 3.8.9 5.4-4.8-2.5-4.8 2.5.9-5.4L2.7 9.2l5.4-.8z"/><path d="M16 19l2 2 4-4"/></svg></span>`;
  return `<button type="button" class="salvar-todas ic" data-salvar-todas="1" title="Salvar todas desta busca (${faltam.toLocaleString("pt-BR")}) nas Oportunidades" aria-label="Salvar todas nas Oportunidades"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round" stroke-linecap="round"><path d="M10.5 3.5l2.4 4.9 5.4.8-3.9 3.8.9 5.4-4.8-2.5-4.8 2.5.9-5.4L2.7 9.2l5.4-.8z"/><path d="M19 15v6M16 18h6"/></svg><b>${faltam.toLocaleString("pt-BR")}</b></button>`;
}
function salvarTodas() {
  const novas = filtrar().filter((x) => !SALVAS[x.id]);
  if (!novas.length) return;
  if (novas.length > 30 && !confirm(`Salvar as ${novas.length.toLocaleString("pt-BR")} licitações desta busca nas Oportunidades?`)) return;
  const agora = Date.now();
  novas.forEach((x) => { SALVAS[x.id] = Object.assign({}, x, {salvaEm: agora}); });
  guardarSalvas(); desenhar();
}
// ===== procurar a palavra também dentro dos itens (busca do PNCP) =====
const NOS_ITENS = {}; let ESPERA_ITENS = 0, ITENS_BUSCANDO = "";
function chaveItens() { return semAcento($("#q").value).trim().replace(/\s+/g, " "); }
async function buscarNosItens() {
  const k = chaveItens();
  if (k.length < 3 || NOS_ITENS[k] || ITENS_BUSCANDO === k) return;
  ITENS_BUSCANDO = k; desenhar();
  const ids = new Set();
  try {
    for (let pg = 1; pg <= 4; pg++) {  // até 2.000 licitações abertas com a palavra
      const url = "https://pncp.gov.br/api/search/?" + new URLSearchParams({q: $("#q").value.trim(), tipos_documento: "edital", status: "recebendo_proposta", tam_pagina: 500, pagina: pg});
      const r = await fetch(url, {headers: {Accept: "application/json"}});
      if (!r.ok) break;
      const d = await r.json(), it = d.items || [];
      it.forEach((x) => { if (x.numero_controle_pncp) ids.add(x.numero_controle_pncp); });
      if (it.length < 500 || ids.size >= (d.total || 0)) break;
    }
    NOS_ITENS[k] = ids;
  } catch (e) {}
  if (ITENS_BUSCANDO === k) ITENS_BUSCANDO = "";
  if (chaveItens() === k) desenhar();
}
function achadaSoNosItens(x) {
  const q = semAcento($("#q").value).trim().split(/\s+/).filter(Boolean).map(raiz), ni = NOS_ITENS[chaveItens()];
  return q.length && ni && ni.has(x.id) && !q.every((p) => semAcento(x.objeto + " " + x.orgao + " " + x.unidade + " " + x.municipio).includes(p));
}
function desenharSalvas() {
  // as que ainda estão abertas primeiro (a disputa mais próxima em cima); as encerradas vão para o fim
  const agora = agoraLocal(), fechou = (x) => !!(x.encerramento && x.encerramento < agora);
  const lista = Object.values(SALVAS).sort((a, b) => fechou(a) - fechou(b) || (a.encerramento || "9").localeCompare(b.encerramento || "9"));
  let h = `<div class="cab"><span><b>${lista.length}</b> oportunidade${lista.length === 1 ? " salva" : "s salvas"} para analisar</span><button type="button" class="mini-bt" id="voltar">← Voltar para a busca</button>${lista.length ? `<button type="button" class="remover-todas" id="remover-todas" title="Tirar todas das Oportunidades">🗑 Remover todas</button>` : ""}</div>`;
  if (!lista.length) h += `<div class="vazio"><b>Nenhuma oportunidade salva ainda</b>Na busca, clique em ☆ Salvar na licitação que quer analisar depois.</div>`;
  h += lista.map((x) => cartao(x, true)).join("");
  $("#res").innerHTML = h;
}
function seloPortal(p) {
  if (p === "Compras.gov.br") return `<span class="selo-cg" title="Licitação do Compras.gov.br"><i><svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"><path d="M3 4h2l2.5 11h11L21 7H6.5"/><circle cx="9" cy="20" r="1.4"/><circle cx="18" cy="20" r="1.4"/></svg></i><span>Compras<em>.gov.br</em></span></span>`;
  const CARRINHO = `<i><svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"><path d="M3 4h2l2.5 11h11L21 7H6.5"/><circle cx="9" cy="20" r="1.4"/><circle cx="18" cy="20" r="1.4"/></svg></i>`;
  if (p === "ComprasMG") return `<span class="selo-cg selo-cmg" title="Licitação do ComprasMG">${CARRINHO}<span>Compras<em>MG</em></span></span>`;
  if (p === "Licitar Digital") return `<span class="selo-cg selo-cld" title="Licitação do Licitar Digital">${CARRINHO}<span>Licitar Digital</span></span>`;
  if (p === "Portal de Compras Públicas") return `<span class="selo-cg selo-cpp" title="Licitação do Portal de Compras Públicas">${CARRINHO}<span>Portal de Compras Públicas</span></span>`;
  if (p === "Licitações-e") return `<span class="selo-cg selo-cbb" title="Licitação do Licitações-e (Banco do Brasil)">${CARRINHO}<span>Licitações-e</span></span>`;
  if (p === "SISLOG") return `<span class="selo-cg selo-csl" title="Licitação do SISLOG">${CARRINHO}<span>SISLOG</span></span>`;
  const cor = {"ComprasMG": "selo-mg", "SISLOG": "selo-go", "Licitar Digital": "selo-ld"}[p];
  if (cor) return `<span class="selo-p ${cor}" title="Licitação do ${esc(p)}">${esc(p)}</span>`;
  return `<span class="tag portal${MEUS.includes(p) ? " meu" : ""}">${esc(p)}</span>`;
}
// ===== botão Score: abre o Consulta Pagador com o CNPJ do órgão =====
function htmlNota(cnpj) {
  return `<a class="pag" href="${CONSULTA}${cnpj}" target="_blank" rel="noopener" title="Ver a nota do órgão no SigaScore"><svg class="ic-score" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M4 17a8 8 0 0 1 16 0"/><path d="M12 17l4-5"/><circle cx="12" cy="17" r="1.3" fill="currentColor"/></svg>Score</a>`;
}
function pedirNotas() {}
const ICDOC = '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M14 3H6v18h12V7l-4-4z"/><path d="M14 3v4h4M12 11v6M9 14l3 3 3-3"/></svg>';
function qtd(v) { return v == null ? "" : Number(v).toLocaleString("pt-BR", {maximumFractionDigits: 4}); }
function dataSo(s) { const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(s || ""); return m ? `${m[3]}/${m[2]}/${m[1]}` : ""; }
function cnpjFmt(c) { return c && c.length === 14 ? c.replace(/^(\d{2})(\d{3})(\d{3})(\d{4})(\d{2})$/, "$1.$2.$3/$4-$5") : c || ""; }
function blocoDados(x) {
  const campos = [["Órgão", x.orgao], ["CNPJ", cnpjFmt(x.cnpj), 1], ["Unidade", x.unidade], ["Código da unidade (UASG)", x.uasg, 1],
    ["Local", [x.municipio, x.uf].filter(Boolean).join(" - ")], ["Esfera", x.esfera], ["Poder", x.poder], ["Modalidade", x.modalidadeNome],
    ["Modo de disputa", x.disputa], ["Amparo legal", x.amparo], ["Processo", x.processo, 1], ["Registro de preços", x.srp ? "Sim" : "Não"],
    ["Abertura das propostas", dataHora(x.abertura)], ["Propostas até", dataHora(x.encerramento)], ["Publicado no PNCP", dataSo(x.publicacao)],
    ["Situação", x.situacao], ["Portal", x.portal], ["Nº de controle PNCP", x.id, 1]];
  return `<div class="bts"><button type="button" data-cal="${esc(x.id)}">📅 Salvar no calendário</button><button type="button" data-copiar="${esc(x.linkPortal || x.linkPncp)}">🔗 Copiar link</button></div>
    <div><h4>Objeto completo</h4><p class="txt">${esc(x.objeto)}</p></div>
    ${x.complemento && x.complemento !== x.objeto ? `<div><h4>Informação complementar</h4><p class="txt">${esc(x.complemento)}</p></div>` : ""}
    <div><h4>Dados da contratação</h4><div class="dados">${campos.filter((c) => c[1]).map(([k, v, m]) => `<div><span>${k}</span><b${m ? ' class="m"' : ""}>${esc(v)}</b></div>`).join("")}</div></div>`;
}
function painelDet(d, x) {
  const dados = x ? blocoDados(x) : "";
  if (!d) return dados + `<div class="carregando" style="padding:12px"><div class="spin"></div>Buscando documentos e itens no PNCP…</div>`;
  if (d.erro) return dados + `<div class="aviso">${esc(d.erro)}</div>`;
  let h = dados; `<div class="carregando" style="padding:12px"><div class="spin"></div>Buscando documentos e itens no PNCP…</div>`;
  if (d.erro) return `<div class="aviso">${esc(d.erro)}</div>`;
  if (d.erros && d.erros.length) h += `<div class="aviso">O PNCP não respondeu para ${esc(d.erros.join("; "))}. Tente de novo em alguns minutos.</div>`;
  h += `<div><h4>Documentos (${d.arquivos.length})</h4>` + (d.arquivos.length
    ? `<div class="docs">${d.arquivos.map((a) => `<a class="doc" href="${esc(a.url)}" target="_blank" rel="noopener">${ICDOC}<span>${esc(a.titulo)}${a.tipo && a.tipo !== a.titulo ? " · " + esc(a.tipo) : ""}</span><small>${esc(a.data.split("-").reverse().join("/"))}</small></a>`).join("")}</div>`
    : `<p class="loc">Nenhum documento publicado no PNCP. Veja no portal da licitação.</p>`) + `</div>`;
  if (d.itens.length) {
    const tot = d.itens.reduce((s, i) => s + (i.vt || 0), 0);
    h += `<div><h4>Itens (${d.itens.length})</h4><div class="tw"><table><thead><tr><th>Item</th><th style="text-align:left">Descrição</th><th>Qtd</th><th>Un.</th><th>Valor unit.</th><th>Total</th></tr></thead><tbody>` +
      d.itens.map((i) => `<tr><td>${esc(i.n)}</td><td class="d">${esc(i.descricao)}${i.tipo ? `<span class="tipo">${esc(i.tipo)}</span>` : ""}<button type="button" class="copiar" data-t="${esc(i.descricao)}" title="Copiar a descrição deste item">📋 Copiar</button>${i.me && !/sem benef|nao se aplica|não se aplica/i.test(i.me) ? `<small>${esc(i.me)}</small>` : ""}</td><td>${qtd(i.qtd)}</td><td>${esc(i.un)}</td><td>${i.vu != null ? brl(i.vu) : "—"}</td><td>${i.vt != null ? brl(i.vt) : "—"}</td></tr>`).join("") +
      `</tbody>${tot ? `<tfoot><tr><td colspan="5">Total estimado</td><td>${brl(tot)}</td></tr></tfoot>` : ""}</table></div></div>`;
  }
  return h;
}
function salvarCalendario(x) {
  if (!x || !x.encerramento) return;
  const ics = (s) => s.replace(/[-:]/g, "").slice(0, 13) + "00";
  const fim = ics(x.encerramento);
  const d0 = new Date(new Date(x.encerramento + ":00").getTime() - 3600000), z = (n) => String(n).padStart(2, "0");
  const ini = `${d0.getFullYear()}${z(d0.getMonth() + 1)}${z(d0.getDate())}T${z(d0.getHours())}${z(d0.getMinutes())}00`;
  const txt = (s) => String(s || "").replace(/[\\;,]/g, (c) => "\\" + c).replace(/\n/g, " ");
  const corpo = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Busca Licitacoes//PT", "BEGIN:VEVENT",
    "UID:" + x.id.replace(/\W/g, "") + "@busca-licitacoes", "DTSTAMP:" + new Date().toISOString().replace(/[-:]/g, "").slice(0, 15) + "Z",
    "DTSTART:" + ini, "DTEND:" + fim,
    "SUMMARY:" + txt("Prazo de proposta: " + x.modalidadeNome + " " + x.numero + " - " + x.orgao),
    "DESCRIPTION:" + txt(x.objeto + " | " + (x.linkPortal || x.linkPncp)),
    "BEGIN:VALARM", "TRIGGER:-PT2H", "ACTION:DISPLAY", "DESCRIPTION:Prazo de proposta encerra em 2 horas", "END:VALARM",
    "END:VEVENT", "END:VCALENDAR"].join("\r\n");
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob([corpo], {type: "text/calendar"}));
  a.download = "prazo-" + (x.numero || "licitacao").replace(/\W/g, "-") + ".ics";
  document.body.appendChild(a); a.click(); a.remove();
}
async function abrirDet(id) {
  ABERTOS[id] = !ABERTOS[id];
  desenhar();
  if (!ABERTOS[id] || DET[id]) return;
  try {
    const r = await fetch(`/api/detalhes?id=${encodeURIComponent(id)}`);
    const d = await r.json();
    DET[id] = r.ok ? d : {erro: d.erro || "Falha ao buscar no PNCP."};
  } catch (e) { DET[id] = {erro: "Falha ao buscar no PNCP. Tente de novo."}; }
  if (DET[id].erro || (DET[id].erros && DET[id].erros.length)) { const x = DET[id]; delete DET[id]; DET[id] = x; setTimeout(() => { if (DET[id] === x) delete DET[id]; }, 1000); }
  desenhar();
}

function desenhar() {
  desenharPortais(); desenharCats(); desenharMods(); desenharUfs();
  $("#aba-op").setAttribute("aria-pressed", VER_SALVAS);
  if (location.pathname === "/") { if (VER_SALVAS) $("#aba-lic").removeAttribute("aria-current"); else $("#aba-lic").setAttribute("aria-current", "page"); }
  $("#salva-slot").innerHTML = "";
  if (VER_SALVAS) return desenharSalvas();
  if (!DADOS) return;
  const lista = filtrar(), nome = DADOS.uf === "BR" ? "todo o Brasil" : (UFS.find((u) => u[0] === DADOS.uf) || ["", DADOS.uf])[1];
  $("#salva-slot").innerHTML = botaoSalvarTodas(lista);
  let h = `<div class="cab"><span><b>${lista.length.toLocaleString("pt-BR")}</b> licitaç${lista.length === 1 ? "ão encontrada" : "ões encontradas"} em <b>${esc(nome)}</b> com proposta em aberto${DIA ? ` · disputa ${MODO_DIA === "no" ? "no dia" : "a partir de"} <b>${DIA.split("-").reverse().join("/")}</b>` : ""}</span><span class="salva-cab">${botaoSalvarTodas(lista)}</span><span class="at">atualizado ${esc(DADOS.atualizado)}</span></div>`;
  if (DADOS.guardada) h += `<div class="carregando" style="padding:12px 16px"><div class="spin"></div>Mostrando a lista de ${esc(DADOS.atualizado)}. Atualizando com o PNCP…</div>`;
  if (DADOS.progresso) h += `<div class="carregando" style="padding:12px 16px"><div class="spin"></div>Carregando os estados: ${DADOS.progresso.feitos} de ${DADOS.progresso.total}. As licitações vão aparecendo enquanto isso.</div>`;
  if (DADOS.erros.length) h += (DADOS.uf === "BR" || DADOS.uf === "MEUS")
    ? `<div class="aviso">O PNCP não respondeu para: <b>${esc(DADOS.erros.join(", "))}</b>. Clique em Buscar de novo daqui a alguns minutos (os estados que já vieram ficam guardados e voltam rápido).</div>`
    : `<div class="aviso">O PNCP não respondeu para: ${esc(DADOS.erros.join("; "))}. Tente buscar de novo em alguns minutos.</div>`;
  if (ITENS_BUSCANDO && ITENS_BUSCANDO === chaveItens()) h += `<p class="loc" style="margin:0 0 10px">🔎 Procurando "${esc($("#q").value.trim())}" também dentro dos itens das licitações…</p>`;
  if (DADOS.cortadas.length) h += `<div class="aviso">Muitas licitações em ${esc(DADOS.cortadas.join(", "))}: mostrando as 5.000 primeiras de cada uma. Use a palavra-chave para achar o que procura.</div>`;
  if (!lista.length) h += `<div class="vazio"><b>Nenhuma licitação com esses filtros</b>Tente marcar mais portais ou modalidades, ou mudar a palavra-chave.</div>`;
  h += lista.slice(0, MOSTRAR).map((x) => cartao(x)).join("");
  if (lista.length > MOSTRAR) h += `<button type="button" class="mais" id="mais">Mostrar mais (${(lista.length - MOSTRAR).toLocaleString("pt-BR")} restantes)</button>`;
  $("#res").innerHTML = h;
  pedirNotas();
}

let pedido = 0;
async function buscarVarios(meu, lista, novo, modo) {
  if (novo) { DADOS = {uf: modo, itens: [], erros: [], cortadas: [], atualizado: "", status: {}, progresso: null, vistos: new Set()}; UFSEL = []; }
  if (!DADOS.progresso) DADOS.progresso = {feitos: 0, total: 0};
  DADOS.progresso.total += lista.length;
  if (!DADOS.carregando) DADOS.carregando = new Set();
  lista.forEach((u) => DADOS.carregando.add(u));
  lista.forEach((u) => { delete DADOS.status[u]; DADOS.erros = DADOS.erros.filter((x) => x !== u); });
  const vistos = DADOS.vistos, meuDados = DADOS;
  desenhar();
  let ultimoDesenho = 0;
  async function umEstado(uf) {
    try {
      const d = await buscarEstado(uf, PREF.mods);
      if (meu !== pedido) return true;
      d.itens.forEach((x) => { if (!vistos.has(x.id)) { vistos.add(x.id); DADOS.itens.push(x); } });
      d.cortadas.forEach((c) => { if (!DADOS.cortadas.includes(uf + " " + c)) DADOS.cortadas.push(uf + " " + c); });
      DADOS.atualizado = d.atualizado;
      if (d.erros.length && !d.itens.length) return false;  // PNCP não respondeu nada: tenta de novo depois
      return true;
    } catch (e) { return false; }
  }
  async function processa(uf, ultima, falhas, fila) {
    const ok = await umEstado(uf);
    if (meu !== pedido || DADOS !== meuDados) return false;
    DADOS.carregando.delete(uf);
    if (ok) { DADOS.status[uf] = "ok"; DADOS.progresso.feitos++; }
    else if (ultima) { DADOS.status[uf] = "erro"; DADOS.progresso.feitos++; DADOS.erros.push(uf); }
    else falhas.push(uf);
    if (PRIORIDADE.has(uf) || Date.now() - ultimoDesenho > 1500 || !fila.length) { ultimoDesenho = Date.now(); desenhar(); }
    return true;
  }
  async function rodada(fila, nos, ultima) {
    const falhas = [], extras = [];
    // estado marcado por ela que ainda está esperando na fila: sai da fila e começa já
    if (!ultima) DADOS.furarFila = (uf) => {
      const i = fila.indexOf(uf); if (i < 0) return;
      fila.splice(i, 1); extras.push(processa(uf, false, falhas, fila));
    };
    async function trabalhador() {
      while (fila.length) {
        if (!(await processa(fila.shift(), ultima, falhas, fila))) return;
      }
    }
    await Promise.all(Array.from({length: nos}, trabalhador));
    while (extras.length) await extras.shift();
    if (!ultima) DADOS.furarFila = null;
    return falhas;
  }
  let falhas = await rodada(lista.slice(), 3, false);  // 3 estados por vez (no máximo 4 pedidos ao PNCP ao mesmo tempo)
  for (let t = 0; t < 2 && falhas.length && meu === pedido && DADOS === meuDados; t++) {
    await new Promise((ok) => setTimeout(ok, 4000));  // respira e tenta de novo, um por vez
    falhas = await rodada(falhas, 1, t === 1);
  }
  if (meu !== pedido || DADOS !== meuDados) return;
  if (DADOS.progresso && DADOS.progresso.feitos >= DADOS.progresso.total) DADOS.progresso = null;
  desenhar();
}
async function buscar() {
  const uf = $("#uf").value, meu = ++pedido;
  if (uf === "BR" || uf === "MEUS") {
    PREF.uf = uf; salvar(); MOSTRAR = 40; $("#bt").disabled = true;
    try { await buscarVarios(meu, UFS.map((u) => u[0]), true, uf); } finally { if (meu === pedido) $("#bt").disabled = false; }
    return;
  }
  PREF.uf = uf; salvar(); MOSTRAR = 40; desenharUfs();
  $("#bt").disabled = true;
  // mostra na hora a última lista guardada deste estado (até 24 h) e atualiza por trás
  const chave = "busca_ultima_" + uf + "_" + PREF.mods.slice().sort().join(",");
  let velha = null;
  try { velha = JSON.parse(localStorage.getItem(chave) || "null"); } catch (e) {}
  if (velha && Date.now() - velha.quando < 24 * 3600 * 1000 && velha.d && velha.d.uf === uf) {
    DADOS = Object.assign(velha.d, {guardada: true}); desenhar();
  } else {
    $("#res").innerHTML = `<div class="carregando"><div class="spin"></div>Buscando licitações abertas de ${esc(uf)} no PNCP. Leva alguns segundos.</div>`;
  }
  try {
    const d = await buscarEstado(uf, PREF.mods);
    if (meu !== pedido) return;
    if (DADOS && DADOS.guardada && !d.itens.length && d.erros.length) { DADOS.guardada = false; DADOS.erros = d.erros; desenhar(); return; }
    DADOS = d; desenhar();
    if (!d.erros.length) { try { localStorage.setItem(chave, JSON.stringify({quando: Date.now(), d})); } catch (e) {} }
  } catch (e) {
    if (meu !== pedido) return;
    if (DADOS && DADOS.guardada) { DADOS.guardada = false; DADOS.erros = [e.message]; desenhar(); }
    else $("#res").innerHTML = `<div class="erro"><b>Não deu para buscar.</b> ${esc(e.message)}</div>`;
  } finally { if (meu === pedido) $("#bt").disabled = false; }
}

$("#f").addEventListener("submit", (e) => {
  e.preventDefault();
  VER_SALVAS = false;
  if (!DADOS || DADOS.uf !== $("#uf").value) return buscar();
  // Brasil / meus estados: "Buscar" de novo tenta só os estados que falharam
  if ((DADOS.uf === "BR" || DADOS.uf === "MEUS") && !DADOS.progresso && DADOS.erros.length) {
    const falhos = DADOS.erros.filter((u) => /^[A-Z]{2}$/.test(u));
    if (falhos.length) { buscarVarios(pedido, falhos, false); return; }
  }
  // um estado só: se faltou alguma parte (PNCP pediu para esperar), "Buscar" tenta de novo
  // (as modalidades que vieram certas ficam guardadas por 2 h, então só busca o que faltou)
  if (DADOS.uf !== "BR" && DADOS.uf !== "MEUS" && !DADOS.guardada && DADOS.erros && DADOS.erros.length) return buscar();
  MOSTRAR = 40; desenhar();
});
$("#uf").addEventListener("change", () => { VER_SALVAS = false; buscar(); });
$("#tema").addEventListener("click", () => {
  const claro = document.documentElement.getAttribute("data-theme") !== "light";
  if (claro) document.documentElement.setAttribute("data-theme", "light"); else document.documentElement.removeAttribute("data-theme");
  try { localStorage.setItem("siga_tema", claro ? "claro" : "escuro"); } catch (e) {}
});
$("#aba-op").addEventListener("click", () => {
  if (location.pathname !== "/") { location.href = "/?op=1"; return; }
  VER_SALVAS = true; window.scrollTo(0, 0); desenhar();
});
$("#aba-lic").addEventListener("click", (e) => {
  if (location.pathname !== "/") return;
  e.preventDefault(); VER_SALVAS = false; window.scrollTo(0, 0); desenhar();
});
if (location.pathname !== "/") $("#aba-lic").removeAttribute("aria-current");
if (location.pathname === "/gastos") $("#aba-gasto").setAttribute("aria-current", "page");
if (new URLSearchParams(location.search).get("op")) VER_SALVAS = true;
guardarSalvas();
function mostraLimpa() { $("#limpa").hidden = !$("#q").value; }
$("#limpa").addEventListener("click", () => { $("#q").value = ""; $("#q").dispatchEvent(new Event("input")); $("#q").focus(); });
$("#q").addEventListener("input", mostraLimpa);
setTimeout(mostraLimpa, 0);
$("#q").addEventListener("input", () => { MOSTRAR = 40; if (DADOS) desenhar(); clearTimeout(ESPERA_ITENS); ESPERA_ITENS = setTimeout(buscarNosItens, 700); });
["#vmin", "#vmax"].forEach((s) => $(s).addEventListener("input", () => { if (DADOS) desenhar(); }));
function hojeMais(n) { const d = new Date(); d.setDate(d.getDate() + n); return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`; }
$("#dia").min = hojeMais(0);
$("#dia").addEventListener("change", () => { DIA = $("#dia").value; MOSTRAR = 40; desenhar(); });
$("#modo-dia").addEventListener("click", (e) => {
  const b = e.target.closest("button"); if (!b) return;
  MODO_DIA = b.dataset.m; document.querySelectorAll("#modo-dia button").forEach((x) => x.setAttribute("aria-pressed", x === b)); desenhar();
});
$("#atalhos-dia").addEventListener("click", (e) => {
  const b = e.target.closest("button"); if (!b) return;
  DIA = b.dataset.d === "" ? "" : hojeMais(+b.dataset.d); $("#dia").value = DIA; MOSTRAR = 40; desenhar();
});
$("#f-prazo").addEventListener("change", (e) => { PRAZO = e.target.value; desenhar(); });
$("#f-ordem").addEventListener("click", (e) => {
  const b = e.target.closest("button"); if (!b) return;
  ORDEM = b.dataset.o; document.querySelectorAll("#f-ordem button").forEach((x) => x.setAttribute("aria-pressed", x === b)); desenhar();
});
$("#f-ufs").addEventListener("click", (e) => {
  const bt = e.target.closest("button[data-uf]"); if (!bt) return;
  VER_SALVAS = false;
  if ($("#uf").value === bt.dataset.uf && DADOS) { desenhar(); return; }
  $("#uf").value = bt.dataset.uf; buscar();
});
$("#f-portal").addEventListener("change", (e) => {
  const p = e.target.dataset.portal; if (p == null) return;
  PREF.portais = e.target.checked ? [...new Set(PREF.portais.concat(p))] : PREF.portais.filter((x) => x !== p);
  salvar(); MOSTRAR = 40; desenhar();
});
$("#f-portal").addEventListener("click", (e) => {
  const s = e.target.dataset.sel; if (!s) return;
  PREF.portais = s === "meus" ? MEUS.slice() : []; salvar(); desenhar();
});
document.querySelectorAll("#f-tipo button").forEach((x) => x.setAttribute("aria-pressed", x.dataset.t === PREF.tipo));
$("#f-tipo").addEventListener("click", (e) => {
  const b = e.target.closest("button"); if (!b) return;
  PREF.tipo = b.dataset.t; salvar(); MOSTRAR = 40;
  document.querySelectorAll("#f-tipo button").forEach((x) => x.setAttribute("aria-pressed", x === b)); desenhar();
});
$("#f-cat").addEventListener("change", (e) => {
  if (e.target.dataset.todascat) {
    PREF.cats = e.target.checked ? [...document.querySelectorAll("#f-cat [data-cat]")].map((x) => x.dataset.cat) : [];
    salvar(); MOSTRAR = 40; desenhar(); return;
  }
  const k = e.target.dataset.cat; if (k == null) return;
  PREF.cats = e.target.checked ? [...new Set(PREF.cats.concat(k))] : PREF.cats.filter((x) => x !== k);
  salvar(); MOSTRAR = 40; desenhar();
});
$("#f-cat").addEventListener("click", (e) => {
  if (!e.target.dataset.limpacat) return;
  PREF.cats = []; salvar(); MOSTRAR = 40; desenhar();
});
$("#f-mod").addEventListener("change", (e) => {
  const m = +e.target.dataset.mod; if (!m) return;
  PREF.mods = e.target.checked ? [...new Set(PREF.mods.concat(m))] : PREF.mods.filter((x) => x !== m);
  if (!PREF.mods.length) { PREF.mods = [m]; e.target.checked = true; }
  salvar(); buscar();
});
$("#salva-slot").addEventListener("click", (e) => { if (e.target.closest("[data-salvar-todas]")) salvarTodas(); });
document.addEventListener("click", (e) => { if (e.target.closest(".salva-cab [data-salvar-todas]")) salvarTodas(); });
$("#res").addEventListener("click", (e) => {
  if (e.target.id === "mais") { MOSTRAR += 40; desenhar(); return; }
  const bs = e.target.closest("[data-salvar]");
  if (bs) { alternarSalva(bs.dataset.salvar); return; }
  if (e.target.closest("[data-salvar-todas]")) { salvarTodas(); return; }
  if (e.target.id === "voltar") { VER_SALVAS = false; desenhar(); return; }
  if (e.target.id === "remover-todas") {
    const n = Object.keys(SALVAS).length;
    if (!confirm(`Remover todas as ${n} oportunidades salvas? Isso não pode ser desfeito.`)) return;
    SALVAS = {}; guardarSalvas(); desenhar(); return;
  }
  const bc = e.target.closest("[data-copiar]");
  if (bc) {
    const t = bc.dataset.copiar, ok = () => { bc.textContent = "✔ Link copiado"; setTimeout(() => { bc.textContent = "🔗 Copiar link"; }, 2000); };
    if (navigator.clipboard) navigator.clipboard.writeText(t).then(ok, () => prompt("Copie o link:", t)); else prompt("Copie o link:", t);
    return;
  }
  const bk = e.target.closest("[data-cal]");
  if (bk) { salvarCalendario(DADOS.itens.find((i) => i.id === bk.dataset.cal)); return; }
  const bd = e.target.closest("[data-det]");
  if (bd) { abrirDet(bd.dataset.det); return; }
  if (e.target.classList.contains("obj")) e.target.classList.toggle("aberto");
});

// ===== página de uma licitação: /licitacao?id=... =====
function textoEncerra(dias) {
  if (dias == null) return "";
  if (dias < 0) return "Prazo encerrado";
  if (dias < 1 / 24) return "Encerra em minutos";
  if (dias < 1) return `Encerra em ${Math.ceil(dias * 24)} horas`;
  return textoPrazo(dias);
}
async function paginaLicitacao(id) {
  document.querySelector("#f").hidden = true;
  document.querySelector(".grade").hidden = true;
  const alvo = document.createElement("main");
  alvo.className = "pg"; alvo.id = "pg";
  document.querySelector(".grade").after(alvo);
  alvo.innerHTML = `<a class="voltar" href="/">← Nova busca</a><div class="carregando"><div class="spin"></div>Carregando a licitação no PNCP…</div>`;
  const pedDetalhes = fetch(`/api/detalhes?id=${encodeURIComponent(id)}`);  // começa já, junto com os dados principais
  const pedDados = fetch(`/api/licitacao?id=${encodeURIComponent(id)}`).then(async (r) => { const j = await r.json(); if (!r.ok) throw new Error(j.erro || "Falha ao buscar no PNCP."); return j; });
  let x = licGuardada(id) || (SALVAS[id] ? Object.assign({}, SALVAS[id]) : null), rapido = !!x;
  if (!x) {
    try { x = await pedDados; }
    catch (e) {
      alvo.innerHTML = `<a class="voltar" href="/">← Nova busca</a><div class="erro"><b>Não deu para abrir a licitação.</b> ${esc(e.message)}</div>`;
      return;
    }
  } else {
    // abriu na hora com os dados da lista; o texto complementar chega depois, quando o PNCP responder
    pedDados.then((y) => { const el = document.getElementById("lic-compl"); if (el && y.complemento && y.complemento !== y.objeto) el.innerHTML = `<h3>Informação complementar</h3><p class="txt">${esc(y.complemento)}</p>`; }).catch(() => {});
  }
  DADOS = {itens: [x]};
  document.title = `${x.modalidadeNome} ${x.numero} · ${x.orgao}`;
  const dias = diasAte(x.encerramento), meu = MEUS.includes(x.portal);
  alvo.innerHTML = `<a class="voltar" href="/">← Nova busca</a>
    <div>
      <div class="tags">
        ${x.numero || x.uasg ? `<span class="tag num">${esc(x.numero || "")}${x.numero && x.uasg ? " · " : ""}${x.uasg ? "UASG " + esc(x.uasg) : ""}</span>` : ""}
        <span class="tag mod">${esc(x.modalidadeNome)}</span>
        ${x.srp ? `<span class="tag srp">Registro de preços</span>` : ""}
        ${dias != null && dias >= 0 ? `<span class="tag prazo${dias <= 2 ? " urg" : ""}">${textoPrazo(dias)}</span>` : ""}
        <span class="tag">📍 ${esc(x.uf)}</span>
        
        ${seloPortal(x.portal)}
        ${(x.categorias || []).filter((k) => k !== "Outros").map((k) => `<span class="tag cat">${esc(k)}</span>`).join("")}
      </div>
      <h2>${esc(x.objeto)}</h2>
      <div class="org">${esc(x.orgao)} <small>· ${esc(x.unidade)}${x.municipio ? " · " + esc(x.municipio) + " - " + esc(x.uf) : ""}</small></div>
    </div>
    <div class="quad">
      <div><span>Valor estimado</span><b>${brl(x.valor)}</b></div>
      <div><span>Propostas até</span><b class="${dias != null && dias <= 2 ? "urg" : ""}">${dataHora(x.encerramento)}</b><small>${esc(textoEncerra(dias))}</small></div>
      <div><span>Abertura das propostas</span><b>${dataHora(x.abertura)}</b></div>
      <div><span>Publicado no PNCP</span><b>${dataSo(x.publicacao) || "—"}</b></div>
    </div>
    <div class="acoes">
      ${x.linkPortal ? `<a class="pri" href="${esc(x.linkPortal)}" target="_blank" rel="noopener">${x.portal === "Compras.gov.br" ? "ComprasGov" : esc(x.portal.length > 28 ? "Portal" : x.portal)}</a>` : ""}
      ${x.linkPncp ? `<a href="${esc(x.linkPncp)}" target="_blank" rel="noopener">Ver no PNCP (oficial)</a>` : ""}
      ${x.cnpj ? htmlNota(x.cnpj) : ""}
      <button type="button" data-cal="${esc(x.id)}">📅 Salvar no calendário</button>
      <button type="button" data-copiar="${esc(location.href)}">🔗 Copiar link</button>
      ${botaoSalvarDet(x.id)}
    </div>
    ${""}<section class="secao" id="sec-docs"><h3>Documentos do edital</h3><div class="carregando" style="padding:12px"><div class="spin"></div>Buscando documentos e itens no PNCP…</div></section>
    <section class="secao" id="sec-itens" hidden></section>
    <section class="secao"><h3>Objeto completo</h3><p class="txt">${esc(x.objeto)}</p>
      <div id="lic-compl">${x.complemento && x.complemento !== x.objeto ? `<h3>Informação complementar</h3><p class="txt">${esc(x.complemento)}</p>` : ""}</div></section>
    <section class="secao"><h3>Dados da contratação</h3>${blocoDados(x).replace(/^[\s\S]*?<div><h4>Dados da contratação<\/h4>/, "<div>")}</section>`;
  pedirNotas();
  alvo.addEventListener("click", (e) => {
    const bc = e.target.closest("[data-copiar]"), bk = e.target.closest("[data-cal]"), bs = e.target.closest("[data-salvar-det]");
    if (bk) salvarCalendario(x);
    if (bs) {
      if (SALVAS[x.id]) {
        delete SALVAS[x.id];
        alvo.querySelectorAll(".marcar-item:checked").forEach((c) => { c.checked = false; c.closest("tr").classList.remove("escolhido"); });
        const si = alvo.querySelector("#sec-itens"); if (si && si.redesenhar) si.redesenhar(false);
      } else { const y = Object.assign({}, x, {salvaEm: Date.now()}); delete y.complemento; SALVAS[x.id] = y; }
      guardarSalvas();
      bs.outerHTML = botaoSalvarDet(x.id);
    }
    if (bc) {
      const t = bc.dataset.copiar, ok = () => { bc.textContent = "✔ Link copiado"; setTimeout(() => { bc.textContent = "🔗 Copiar link"; }, 2000); };
      if (navigator.clipboard) navigator.clipboard.writeText(t).then(ok, () => prompt("Copie o link:", t)); else prompt("Copie o link:", t);
    }
  });
  let d;
  try {
    const r = await pedDetalhes;
    d = await r.json();
    if (!r.ok) throw new Error(d.erro || "Falha ao buscar no PNCP.");
  } catch (e) {
    alvo.querySelector("#sec-docs").innerHTML = `<h3>Documentos do edital</h3><div class="aviso">${esc(e.message)} Use o botão "Ver no PNCP (oficial)".</div>`;
    return;
  }
  const docs = d.arquivos.length
    ? `<div class="docs">${d.arquivos.map((a) => `<a class="doc" href="${esc(a.url)}" target="_blank" rel="noopener">${ICDOC}<span>${esc(a.titulo)}${a.tipo && a.tipo !== a.titulo ? " · " + esc(a.tipo) : ""}</span><small>${esc(dataSo(a.data))}</small></a>`).join("")}</div>`
    : `<p class="loc">Nenhum documento publicado no PNCP. Veja no portal da licitação.</p>`;
  alvo.querySelector("#sec-docs").innerHTML = `<h3>Documentos do edital (${d.arquivos.length})</h3>` +
    (d.erros && d.erros.length ? `<div class="aviso">O PNCP não respondeu para ${esc(d.erros.join("; "))}.</div>` : "") + docs;
  if (d.itens.length) {
    const sec = alvo.querySelector("#sec-itens");
    sec.hidden = false;
    sec.redesenhar = (so) => {
      const escolhidos = new Set(((SALVAS[x.id] || {}).meusItens || []).map((m) => String(m.n)));
      const lista = so ? d.itens.filter((i) => escolhidos.has(String(i.n))) : d.itens, tot = lista.reduce((s, i) => s + (i.vt || 0), 0);
      sec.innerHTML = `<h3>${so ? `Meus itens (${lista.length} de ${d.itens.length})` : `Itens da contratação (${d.itens.length})`}</h3><div class="tw"><table><thead><tr><th>Item</th><th style="text-align:left">Descrição</th><th>Un.</th><th>Qtd</th><th>Valor unit.</th><th>Valor total</th></tr></thead><tbody>` +
        lista.map((i) => `<tr${!so && escolhidos.has(String(i.n)) ? ' class="escolhido"' : ""}><td>${esc(i.n)}${so ? "" : `<input type="checkbox" class="marcar-item" data-item="${esc(i.n)}"${escolhidos.has(String(i.n)) ? " checked" : ""} title="Marque os itens em que você vai participar" aria-label="Participar do item ${esc(i.n)}">`}</td><td class="d">${esc(i.descricao)}${i.tipo ? `<span class="tipo">${esc(i.tipo)}</span>` : ""}<button type="button" class="copiar" data-t="${esc(i.descricao)}" title="Copiar a descrição deste item">📋 Copiar</button>${i.me && !/sem benef|nao se aplica|não se aplica/i.test(i.me) ? `<small>${esc(i.me)}</small>` : ""}</td><td>${esc(i.un)}</td><td>${qtd(i.qtd)}</td><td>${i.vu != null ? brl(i.vu) : "—"}</td><td>${i.vt != null ? brl(i.vt) : "—"}</td></tr>`).join("") +
        `</tbody>${tot ? `<tfoot><tr><td colspan="5">${so ? "Total dos meus itens" : "Total estimado dos itens"}</td><td>${brl(tot)}</td></tr></tfoot>` : ""}</table></div>`;
    };
    sec.redesenhar(!!((SALVAS[x.id] || {}).meusItens || []).length);
    sec.addEventListener("change", (e) => {
      if (!e.target.matches(".marcar-item")) return;
      e.target.closest("tr").classList.toggle("escolhido", e.target.checked);
      const marcados = [...sec.querySelectorAll(".marcar-item:checked")].map((c) => String(c.dataset.item));
      if (!SALVAS[x.id]) { const y = Object.assign({}, x, {salvaEm: Date.now()}); delete y.complemento; SALVAS[x.id] = y; }
      SALVAS[x.id].meusItens = d.itens.filter((i) => marcados.includes(String(i.n)))
        .map((i) => ({n: i.n, descricao: i.descricao, un: i.un, qtd: i.qtd, vu: i.vu, vt: i.vt}));
      guardarSalvas();
      const b = alvo.querySelector("[data-salvar-det]"); if (b) b.outerHTML = botaoSalvarDet(x.id);
    });
  }
}

function brlCurto(v) {
  if (v >= 1e9) return "R$ " + (v / 1e9).toLocaleString("pt-BR", {maximumFractionDigits: 1}) + " bi";
  if (v >= 1e6) return "R$ " + (v / 1e6).toLocaleString("pt-BR", {maximumFractionDigits: 1}) + " mi";
  if (v >= 1e3) return "R$ " + (v / 1e3).toLocaleString("pt-BR", {maximumFractionDigits: 0}) + " mil";
  return brl(v);
}
function sem_acentoLen(q) { return semAc(q).replace(/\s+/g, "").length; }
async function paginaGastos() {
  document.querySelector("#f").hidden = true;
  document.querySelector(".grade").hidden = true;
  const alvo = document.createElement("main");
  alvo.className = "pg"; alvo.id = "pg";
  document.querySelector(".grade").after(alvo);
  document.title = "Gastos do governo · SigaLicita";
  alvo.innerHTML = `<a class="voltar" href="/">← Voltar para a busca</a>
    <div><h2 class="g-tit"><span class="g-ico"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 21h18"/><path d="M6 17v-6"/><path d="M11 17V5"/><path d="M16 17v-9"/><path d="M21 17v-4" opacity=".55"/></svg></span>Quanto o governo comprou</h2><p class="g-nota" style="margin:4px 0 0">Digite um produto e veja quanto os órgãos compraram nos últimos 12 meses, quem mais compra e o preço pago.</p></div>
    <form class="g-busca" id="g-f"><input id="g-q" placeholder="Ex.: caneta esferográfica, ventilador, notebook" autocomplete="off"><button type="submit">Pesquisar</button></form>
    <div id="g-res" style="display:grid;gap:16px"></div>`;
  const res = alvo.querySelector("#g-res");
  let pedidoG = 0, esperaG = null;
  async function mostrar(q) {
    const meu = ++pedidoG;
    res.innerHTML = `<div class="carregando"><div class="spin"></div>Somando as compras no Compras.gov.br… pode levar até 1 minuto.</div>`;
    let d;
    try { const r = await fetch(`/api/gasto?q=${encodeURIComponent(q)}`); d = await r.json(); if (!r.ok) throw new Error(d.erro); }
    catch (e) { if (meu !== pedidoG) return; res.innerHTML = `<div class="erro"><b>Não deu para somar.</b> ${esc(e.message || "")}</div>`; return; }
    if (meu !== pedidoG) return;  // já digitou outra coisa
    if (!d.compras) { res.innerHTML = `<div class="aviso">Não achei compras de "${esc(q)}" nos últimos 12 meses. Tente outra palavra, por exemplo no singular ou só o nome principal do produto.</div>`; return; }
    const maxA = Math.max(...d.anos.map((a) => a[1])), maxU = d.ufs[0][1], maxO = d.orgaos[0].valor;
    const lin = (n, v, max, extra) => `<div class="g-lin"><span class="n" title="${esc(n)}">${esc(n)}</span><span class="b"><i style="width:${Math.max(2, v / max * 100)}%"></i></span><span class="v">${brlCurto(v)}${extra || ""}</span></div>`;
    res.innerHTML = `
      <div class="g-kpis">
        <div class="g-kpi"><span>Comprado em 12 meses</span><b class="ouro">${brlCurto(d.total)}</b><small>${esc(d.nome.toUpperCase())}</small></div>
        <div class="g-kpi"><span>Compras</span><b>${d.compras.toLocaleString("pt-BR")}</b><small>licitações e dispensas</small></div>
        <div class="g-kpi"><span>Quantidade</span><b>${Math.round(d.qtd).toLocaleString("pt-BR")}</b><small>unidades compradas</small></div>
        <div class="g-kpi"><span>Desde ${esc(d.anos[0][0])}</span><b>${brlCurto(d.total_geral)}</b><small>total registrado</small></div>
      </div>
      <section class="secao"><h3>Por ano</h3><div class="g-anos">${d.anos.map(([a, v]) => `<div class="g-ano"><small>${brlCurto(v)}</small><i style="height:${Math.max(1, v / maxA * 100)}%"></i><span>${a}</span></div>`).join("")}</div></section>
      <div class="g-dois">
        <section class="secao g-uf"><h3>Estados que mais compraram</h3><div class="g-barras">${d.ufs.slice(0, 10).map(([u, v]) => lin(u, v, maxU)).join("")}</div></section>
        <section class="secao g-org"><h3>Órgãos que mais compraram</h3><div class="g-barras">${d.orgaos.map((o) => lin(new RegExp("\\b" + o.uf + "$").test(o.nome) ? o.nome : o.nome + " · " + o.uf, o.valor, maxO)).join("")}</div></section>
      </div>
      <section class="secao"><h3>Preço pago por modelo</h3><div class="tw"><table><thead><tr><th style="text-align:left">Descrição</th><th>Un.</th><th>Compras</th><th>Preço mais comum</th><th>Faixa de preço</th><th>Total</th></tr></thead><tbody>
        ${d.itens.map((i) => `<tr><td class="d">${esc(i.descricao)}<button type="button" class="copiar" data-t="${esc(i.descricao)}">📋 Copiar</button></td><td>${esc(i.unidade)}</td><td>${i.compras}</td><td><b>${brl(i.mediana)}</b></td><td>${brl(i.min)} a ${brl(i.max)}</td><td>${brlCurto(i.valor)}</td></tr>`).join("")}
      </tbody></table></div><p class="g-nota" style="margin:0">Faixa de preço: deixa de fora os 10% mais baratos e os 10% mais caros, que costumam ser erro de digitação.</p></section>
      ${d.aviso ? `<div class="aviso">${esc(d.aviso)}</div>` : ""}
      ${d.cortado ? `<div class="aviso">Este produto tem compras demais: somei as 15 mil mais recentes.</div>` : ""}
      <p class="g-nota">Fonte: Dados Abertos do Compras.gov.br (pesquisa de preços). Inclui atas de registro de preços, que nem sempre são compradas inteiras. Órgãos que não usam o Compras.gov.br podem ficar de fora.</p>`;
  }
  // pesquisa sozinha quando a pessoa para de digitar (1,2 segundo)
  alvo.querySelector("#g-q").addEventListener("input", (e) => {
    clearTimeout(esperaG);
    const q = e.target.value.trim();
    if (sem_acentoLen(q) < 4) {  // apagou a palavra: limpa o resultado para começar de novo
      pedidoG++; res.innerHTML = "";
      if (!q) history.replaceState(null, "", "/gastos");
      return;
    }
    esperaG = setTimeout(() => { history.replaceState(null, "", "/gastos?q=" + encodeURIComponent(q)); mostrar(q); }, 1200);
  });
  alvo.addEventListener("submit", (e) => { e.preventDefault(); clearTimeout(esperaG); const q = alvo.querySelector("#g-q").value.trim(); if (q) { history.replaceState(null, "", "/gastos?q=" + encodeURIComponent(q)); mostrar(q); } });
  alvo.addEventListener("click", (e) => {
    const cp = e.target.closest(".copiar"); if (cp && navigator.clipboard) { navigator.clipboard.writeText(cp.dataset.t); cp.textContent = "✔ Copiado"; setTimeout(() => { cp.textContent = "📋 Copiar"; }, 1500); }
  });
  const q0 = new URLSearchParams(location.search).get("q");
  if (q0) { alvo.querySelector("#g-q").value = q0; mostrar(q0); } else alvo.querySelector("#g-q").focus();
}

// ===== Meus alertas: o que entra no e-mail do dia =====
const UFS_TODAS = ["AC","AL","AP","AM","BA","CE","DF","ES","GO","MA","MT","MS","MG","PA","PB","PR","PE","PI","RJ","RN","RS","RO","RR","SC","SP","SE","TO"];
let ALERTAS = [], ALERTAS_ERRO = "";
async function apiAlertas(pedido) {
  const r = await fetch("/api/alertas", pedido ? {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(pedido)} : {});
  const d = await r.json();
  if (!r.ok) throw new Error(d.erro || "Falha no banco.");
  ALERTAS = d.map((a) => Object.assign(a, {on: a.ligado}));
  return ALERTAS;
}
function paginaAlertas() {
  document.querySelector("#f").hidden = true;
  document.querySelector(".grade").hidden = true;
  const alvo = document.createElement("main");
  alvo.className = "pg"; alvo.id = "pg";
  document.querySelector(".grade").after(alvo);
  document.title = "Meus alertas · SigaLicita";
  $("#aba-alerta").setAttribute("aria-current", "page");
  let editando = null;
  const valorTxt = (v) => v ? "acima de " + brl(v) : "";
  function desenhar() {
    const l = ALERTAS;
    let h = `<div><h2 class="g-tit"><span class="g-ico">${document.querySelector("#aba-alerta svg").outerHTML}</span>Meus alertas</h2>
      <p class="g-nota" style="margin:6px 0 0">Todo dia de manhã chega no seu e-mail só as licitações <b>novas</b> que combinam com os alertas ligados.</p></div>`;
    h += l.length ? `<div class="al-lista">${l.map((a, i) => `<div class="al${a.on ? "" : " off"}">
        <div class="al-top"><b>${esc(a.nome || "Alerta")}</b><label class="sw" title="${a.on ? "Ligado" : "Desligado"}"><input type="checkbox" data-on="${i}"${a.on ? " checked" : ""}><i></i></label></div>
        <div class="al-chips">${(a.palavras || []).map((p) => `<span class="k">${esc(p)}</span>`).join("")}${String(a.categoria || "").split("|").filter(Boolean).map((c) => `<span class="k">📦 ${esc(c)}</span>`).join("")}</div>
        <div class="al-info">${esc([(a.ufs || []).length ? a.ufs.join(", ") : "Todo o Brasil", {Produto: "Só produtos", "Serviço": "Só serviços"}[a.tipo] || "Produtos e serviços", (a.modalidades || []).length ? a.modalidades.map((m) => (MODS.find((x) => x[0] === m) || [0, ""])[1]).join(", ") : "", (a.portais || []).length ? a.portais.join(", ") : "Todos os portais", valorTxt(a.valor)].filter(Boolean).join(" · "))}</div>
        <div class="al-ac"><button type="button" data-ed="${i}">Editar</button><button type="button" class="del" data-del="${i}">Apagar</button></div></div>`).join("")}</div>`
      : `<div class="aviso">Você ainda não tem alertas. Crie o primeiro abaixo.</div>`;
    h += editando === null ? `<button type="button" class="al-novo" id="al-novo">+ Novo alerta</button>` : formulario(editando >= 0 ? l[editando] : {on: true, ufs: ["DF"], tipo: "Produto"});
    if (ALERTAS_ERRO) h = h.replace("</div>", "</div>") + `<div class="erro">${esc(ALERTAS_ERRO)}</div>`;
    alvo.innerHTML = `<a class="voltar" href="/">← Voltar para a busca</a>` + h;
  }
  async function fazer(pedido) {
    try { ALERTAS_ERRO = ""; await apiAlertas(pedido); return true; }
    catch (e) { ALERTAS_ERRO = e.message; return false; }
    finally { desenhar(); }
  }
  function formulario(a) {
    const portais = CFG.portais.map((p) => p[0]);
    return `<section class="secao"><h3>${editando >= 0 ? "Editar alerta" : "Novo alerta"}</h3><form class="al-form" id="al-f">
      <label>Nome do alerta<input type="text" name="nome" value="${esc(a.nome || "")}" placeholder="Ex.: Limpeza no DF"></label>
      <label>Palavras <span class="dica">(opcional se escolher categorias)</span><input type="text" name="palavras" value="${esc((a.palavras || []).join(", "))}" placeholder="Ex.: detergente, desinfetante, água sanitária"><span class="dica">Separe por vírgula. Basta uma delas aparecer na licitação.</span></label>
      <label>Categorias prontas <span class="dica">(clique para escolher quantas quiser)</span><div class="al-ufs al-cats">${CFG.categorias.map(([n]) => `<button type="button" data-cat="${esc(n)}" aria-pressed="${String(a.categoria || "").split("|").includes(n)}">${esc(n)}</button>`).join("")}</div></label>
      <label>Estados <span class="dica">(nenhum marcado = todo o Brasil)</span><div class="al-ufs">${UFS_TODAS.map((u) => `<button type="button" data-uf="${u}" aria-pressed="${(a.ufs || []).includes(u)}">${u}</button>`).join("")}</div></label>
      <label>Modalidades <span class="dica">(nenhuma marcada = todas)</span><div class="al-ufs al-cats">${MODS.slice(0, 6).map(([id, n]) => `<button type="button" data-mod-al="${id}" aria-pressed="${(a.modalidades || []).includes(id)}">${esc(n)}</button>`).join("")}</div></label>
      <div class="al-dois">
        <label>Tipo<select name="tipo"><option value="Produto"${a.tipo === "Produto" ? " selected" : ""}>Só produtos</option><option value=""${!a.tipo ? " selected" : ""}>Produtos e serviços</option><option value="Serviço"${a.tipo === "Serviço" ? " selected" : ""}>Só serviços</option></select></label>
        <label>Portal<select name="portal"><option value="">Todos os portais</option>${portais.map((p) => `<option${(a.portais || [])[0] === p ? " selected" : ""}>${esc(p)}</option>`).join("")}</select></label>
        <label>Valor mínimo (R$)<input type="text" name="valor" inputmode="numeric" value="${a.valor || ""}" placeholder="Ex.: 5000"></label>
      </div>
      <div class="al-ac"><button type="submit" class="al-bt">Salvar alerta</button><button type="button" id="al-cancela">Cancelar</button></div>
    </form></section>`;
  }
  alvo.addEventListener("click", (e) => {
    const t = e.target;
    if (t.id === "al-novo") { editando = -1; desenhar(); return; }
    if (t.id === "al-cancela") { editando = null; desenhar(); return; }
    if (t.dataset.uf || t.dataset.cat || t.dataset.modAl) { t.setAttribute("aria-pressed", t.getAttribute("aria-pressed") !== "true"); return; }
    if (t.dataset.ed) { editando = +t.dataset.ed; desenhar(); return; }
    if (t.dataset.del) { const a = ALERTAS[+t.dataset.del]; if (confirm("Apagar o alerta \"" + (a.nome || "") + "\"?")) fazer({acao: "apagar", id: a.id}); }
  });
  alvo.addEventListener("change", (e) => { if (e.target.dataset.on) { const a = ALERTAS[+e.target.dataset.on]; fazer({acao: "ligar", id: a.id, ligado: e.target.checked}); } });
  alvo.addEventListener("submit", (e) => {
    e.preventDefault();
    const f = e.target, l = ALERTAS;
    const a = {nome: f.nome.value.trim(), palavras: f.palavras.value.split(",").map((x) => x.trim()).filter(Boolean), categoria: [...f.querySelectorAll("[data-cat][aria-pressed=true]")].map((b) => b.dataset.cat).join("|"),
      ufs: [...f.querySelectorAll("[data-uf][aria-pressed=true]")].map((b) => b.dataset.uf), tipo: f.tipo.value,
      portais: f.portal.value ? [f.portal.value] : [], modalidades: [...f.querySelectorAll("[data-mod-al][aria-pressed=true]")].map((b) => +b.dataset.modAl), valor: Number(String(f.valor.value).replace(/\D/g, "")) || 0, on: true};
    if (!a.palavras.length && !a.categoria) { alert("Coloque pelo menos uma palavra ou escolha uma categoria."); return; }
    if (!a.nome) a.nome = a.palavras[0] || a.categoria.split("|")[0];
    if (editando >= 0) { a.id = l[editando].id; a.ligado = l[editando].ligado; } else a.ligado = true;
    const bt = f.querySelector(".al-bt"); bt.disabled = true; bt.textContent = "Salvando…";
    (async () => { if (await fazer({acao: "salvar", alerta: a})) { editando = null; desenhar(); } })();
  });
  alvo.innerHTML = `<div class="carregando"><div class="spin"></div>Carregando seus alertas…</div>`;
  if (new URLSearchParams(location.search).get("bemvindo")) editando = -1;  // conta nova: já abre o primeiro alerta
  fazer(null).then(() => { if (new URLSearchParams(location.search).get("bemvindo") && !ALERTAS.length) { const t = alvo.querySelector(".g-tit"); if (t) t.insertAdjacentHTML("afterend", `<div class="ok-bv">🎉 Conta criada! Agora crie seu primeiro alerta: diga o que você vende e onde, e amanhã cedo chega no seu e-mail.</div>`); } });
}

// ===== Mensagens do pregoeiro: lidas pela extensão do SigaLicita no Chrome =====
const EXT_ID = "cadkhbhmmbhikdklbifcggdiekpjpkfi";
// guarda no navegador a licitação clicada na lista: a página dela (aba nova) abre na hora, sem esperar o PNCP
function licGuardar(x) {
  try { const m = JSON.parse(localStorage.getItem("siga_lic_rapido") || "{}"); m[x.id] = {t: Date.now(), x};
    const ks = Object.keys(m).sort((a, b) => m[b].t - m[a].t); ks.slice(30).forEach((k) => delete m[k]);
    localStorage.setItem("siga_lic_rapido", JSON.stringify(m)); } catch (e) {}
}
function licGuardada(id) {
  try { const v = (JSON.parse(localStorage.getItem("siga_lic_rapido") || "{}"))[id]; return v && Date.now() - v.t < 6 * 3600e3 ? v.x : null; } catch (e) { return null; }
}
document.addEventListener("click", (e) => {
  const a = e.target.closest && e.target.closest('a[href^="/licitacao?id="]'); if (!a) return;
  const id = new URLSearchParams(a.getAttribute("href").split("?")[1]).get("id");
  const x = (DADOS && DADOS.itens || []).find((i) => i.id === id) || SALVAS[id];
  if (x) licGuardar(x);
}, true);
// Chat Pregoeiro em janela separada (para deixar na outra tela)
const JANELA = new URLSearchParams(location.search).get("janela") === "1";
if (JANELA) document.documentElement.classList.add("janela");
document.addEventListener("click", (e) => {
  const a = e.target.closest && e.target.closest("#aba-msg");
  if (!a || JANELA || innerWidth < 900 || e.ctrlKey || e.metaKey || e.shiftKey) return;
  e.preventDefault();
  const w = window.open("/mensagens?janela=1", "siga_chat_pregoeiro", "width=860,height=960");
  if (w) w.focus(); else location.href = "/mensagens";  // se o navegador bloquear a janela, abre aqui mesmo
}, true);
function dispAcabou(d) {  // só conta como encerrada quando a informação veio do Compras.gov.br depois do fim (evita "ganhou" falso)
  if (!d) return false;
  if (d.fase && d.fase !== "LA") return true;
  const fim = d.fim ? new Date(d.fim).getTime() : 0;
  return !!fim && Date.now() > fim && (d.quando || 0) >= fim - 30000;
}
function fimDisputa(LIC) {  // cartão de parabéns (com confetes) ou de "não foi dessa vez", uma vez por item
  for (const l of LIC) for (const i of l.itens) {
    if (!i.disp || !dispAcabou(i.disp)) continue;
    const k = "siga_fim_" + l.id + "_" + i.n;
    try { if (localStorage.getItem(k)) continue; localStorage.setItem(k, "1"); } catch (e) { continue; }
    const ganhou = !!i.disp.ganhando, venc = i.disp.melhor;
    const pct = i.valor && venc ? Math.round((1 - venc / i.valor) * 100) : null;
    const cx = document.createElement("div");
    cx.className = "fim-cx";
    cx.innerHTML = `<div class="fim-card ${ganhou ? "ok" : "no"}" role="dialog" aria-label="Resultado da disputa">
      <div class="fim-em">${ganhou ? "🏆" : "😕"}</div>
      <h3>${ganhou ? "Parabéns, você ganhou!!!" : "Ah!!! Não foi dessa vez…"}</h3>
      <p class="fim-q">${esc(l.titulo)} · Item ${esc(i.n)} – ${esc(i.descricao || "")}</p>
      <p>${ganhou ? "Seu lance vencedor" : (i.disp.pos ? `Você ficou em <b>${i.disp.pos}º</b> · lance vencedor` : "Lance vencedor")}: <b>${brl4(venc)}</b></p>
      ${pct != null && pct > 0 ? `<p class="fim-d">O lance vencedor ficou <b>${pct}% abaixo</b> do valor estimado.</p>` : ""}
      <p class="fim-d">${ganhou ? "Agora é com o órgão: acompanhe a análise da proposta e dos documentos." : "Bora para a próxima! 💪"}</p>
      <button type="button" class="fim-ok">${ganhou ? "Uhuu! 🎉" : "Fechar"}</button></div>`;
    document.body.append(cx);
    cx.addEventListener("click", (e) => { if (e.target === cx || e.target.closest(".fim-ok")) cx.remove(); });
    if (ganhou) confetes();
    return;  // um cartão por vez
  }
}
function confetes() {
  const c = document.createElement("canvas"); c.className = "confete"; document.body.append(c);
  const x = c.getContext("2d"), W = c.width = innerWidth, H = c.height = innerHeight, cores = ["#38bdf8", "#e6b032", "#3ecf8e", "#f6766f", "#a78bfa", "#ffffff"];
  const ps = Array.from({length: 160}, () => ({x: Math.random() * W, y: -20 - Math.random() * H * 0.5, vx: (Math.random() - 0.5) * 3, vy: 2 + Math.random() * 4, r: Math.random() * 6.28, vr: (Math.random() - 0.5) * 0.3, w: 6 + Math.random() * 6, h: 4 + Math.random() * 4, c: cores[(Math.random() * cores.length) | 0]}));
  const t0 = performance.now();
  (function quadro(t) {
    x.clearRect(0, 0, W, H);
    for (const p of ps) { p.x += p.vx; p.y += p.vy; p.vy += 0.05; p.r += p.vr; x.save(); x.translate(p.x, p.y); x.rotate(p.r); x.fillStyle = p.c; x.fillRect(-p.w / 2, -p.h / 2, p.w, p.h); x.restore(); }
    if (t - t0 < 3500) requestAnimationFrame(quadro); else c.remove();
  })(t0);
}
const brl4 = (v) => "R$ " + Number(v).toLocaleString("pt-BR", {minimumFractionDigits: 2, maximumFractionDigits: 4});  // lances têm até 4 casas
const MOD_CN = {5: "Pregão", 6: "Dispensa", 7: "Concorrência", 4: "Concorrência", 3: "Concurso", 2: "Leilão"};
function pedirExtensao(pedido) {
  return new Promise((ok) => {
    try {
      if (!window.chrome || !chrome.runtime || !chrome.runtime.sendMessage) return ok(null);
      chrome.runtime.sendMessage(EXT_ID, pedido, (r) => { if (chrome.runtime.lastError) ok(null); else ok(r); });
    } catch (e) { ok(null); }
  });
}
function remetente(m) { return m.remetente === "0" ? "Sistema" : m.remetente === "2" ? "Fornecedor" : "Pregoeiro"; }
function dataMsg(q) { const d = new Date(String(q).replace(" ", "T")); return isNaN(d) ? null : d; }
function prazoDe(m) {  // "prazo de 2 horas", "no prazo de 30 minutos"
  const t = semAc(m.texto), x = t.match(/prazo (?:maximo )?de (\d{1,3})\s*\(?[a-z ]*\)?\s*(hora|minuto)/);
  const d = dataMsg(m.quando);
  if (!x || !d) return null;
  return d.getTime() + Number(x[1]) * (x[2] === "hora" ? 3600e3 : 60e3);
}
// mostra quantas mensagens novas tem, na aba
pedirExtensao({pedido: "dados"}).then((r) => {
  const n = r ? Object.values(r.compras || {}).reduce((s, c) => s + (c.novas || 0), 0) : 0;
  const b = document.getElementById("n-msg"); if (b) { b.textContent = n; b.hidden = !n; }
});
async function paginaMensagens() {
  document.querySelector("#f").hidden = true;
  document.querySelector(".grade").hidden = true;
  const alvo = document.createElement("main");
  alvo.className = "pg"; alvo.id = "pg";
  document.querySelector(".grade").after(alvo);
  document.title = "Mensagens do Pregoeiro · SigaLicita";
  $("#aba-msg").setAttribute("aria-current", "page");
  const icone = document.querySelector("#aba-msg svg").outerHTML;
  const topo = `<a class="voltar" href="/">← Voltar para a busca</a>
    <div><h2 class="g-tit"><span class="g-ico">${icone}</span>Mensagens do Pregoeiro</h2>
    <p class="g-nota" style="margin:6px 0 0">As mensagens das licitações que você acompanha, lidas pela extensão do SigaLicita no Chrome.</p></div>`;
  let LIC = [], sel = null, filtro = "meus", verTodosItens = false, verVisitadas = false, VISITADAS = 0;
  const hms = (ms) => { const s = Math.max(0, Math.floor(ms / 1000)); return [s / 3600, (s % 3600) / 60, s % 60].map((v) => String(Math.floor(v)).padStart(2, "0")).join(":"); };
  async function carregar() {
    const r = await pedirExtensao({pedido: "dados"});
    if (!r) {
      alvo.innerHTML = topo + `<section class="secao"><h3>Instale a extensão do SigaLicita</h3>
        <p class="txt">As mensagens do pregoeiro são lidas no seu navegador, enquanto a licitação está aberta no Compras.gov.br. Para isso, instale a extensão <b>SigaLicita – Mensagens do Pregoeiro</b> no Chrome e abra esta página de novo.</p></section>`;
      return false;
    }
    LIC = Object.values(r.compras || {}).map((c) => {
      const i = c.info || {}, msgs = Object.values(c.msgs || {}).sort((a, b) => (a.quando < b.quando ? 1 : -1));
      const prazos = msgs.filter((m) => m.paraMim && prazoDe(m) > Date.now()).map((m) => ({fim: prazoDe(m), item: m.item}));
      const cid = String(c.id || ""), porId = /^\d{17}$/.test(cid) ? `${MOD_CN[+cid.slice(6, 8)] || "Compra"} ${+cid.slice(8, 13)}/${cid.slice(13)}` : "Compra " + cid;
      return {id: c.id, novas: c.novas || 0, titulo: i.numero ? `${MOD_CN[i.modalidade] || "Compra"} ${i.numero}/${i.ano}` : porId,
        orgao: i.nomeUasg ? `${i.nomeUasg}` : "UASG " + (i.numeroUasg || String(c.id).slice(0, 6)), objeto: i.objeto || i.objetoCompra || "",
        itens: (c.itens || []).map((it) => Object.assign({}, it, {disp: (c.disputa || {})[String(it.n)] || null})), meus: (c.meusItens || []).map(String), msgs, prazo: prazos.sort((a, b) => a.fim - b.fim)[0] || null};
    }).sort((a, b) => ((b.msgs[0] || {}).quando || "") > ((a.msgs[0] || {}).quando || "") ? 1 : -1);
    // se a licitação está nas Oportunidades com os itens escolhidos, já marca esses itens sozinho
    for (const l of LIC) {
      const c = (r.compras || {})[l.id] || {}, k = String((c.info || {}).chaveCompraPncp || "");
      if (l.meus.length || c.meusItensAuto || k.length !== 25) continue;
      const salva = SALVAS[`${k.slice(0, 14)}-${k[14]}-${k.slice(15, 21)}/${k.slice(21)}`];
      const itens = ((salva || {}).meusItens || []).map((m) => String(m.n));
      if (itens.length) { l.meus = itens; await pedirExtensao({pedido: "meusItens", compra: l.id, itens, auto: true}); }
    }
    // só aparecem as disputas em que você participa: proposta cadastrada, itens marcados ou salva nas Oportunidades com itens
    for (const l of LIC) {
      l.participa = l.meus.length > 0 || l.itens.some((i) => i.participo);
      // convocado pelo pregoeiro (enviar anexos/proposta): vale mais que a posição da disputa
      const conv = new Set(l.msgs.filter((m) => m.paraMim && /convocad/i.test(m.texto) && m.item).map((m) => String(m.item)));
      l.itens.forEach((i) => { i.convocado = conv.has(String(i.n)); });
    }
    VISITADAS = LIC.filter((l) => !l.participa).length;
    if (!verVisitadas) LIC = LIC.filter((l) => l.participa || l.id === sel);
    if (!sel || !LIC.some((l) => l.id === sel)) sel = (LIC[0] || {}).id;
    return true;
  }
  function desenhar() {
    setTimeout(() => fimDisputa(LIC), 300);
    if (!LIC.length) {
      alvo.innerHTML = topo + `<section class="secao"><h3>Nenhuma disputa sua por aqui ainda</h3>
        <p class="txt">Aparecem aqui as licitações em que você está participando. Entre logada no Compras.gov.br e abra a disputa: a extensão reconhece a sua proposta e ela aparece aqui sozinha.</p>
        ${VISITADAS ? `<p class="txt" style="margin-top:10px"><button type="button" class="mg-vt" data-vv="1">Ver as ${VISITADAS} que você só abriu para olhar</button></p>` : ""}</section>`;
      return;
    }
    const urg = LIC.filter((l) => l.prazo).sort((a, b) => a.prazo.fim - b.prazo.fim)[0];
    const l = LIC.find((x) => x.id === sel);
    const ehDesc = (m) => m.tipo === "desclass" || /desclassific|inabilit/.test(semAc(m.texto));
    const doMeu = (m) => !m.item || l.meus.includes(String(m.item)) || m.paraMim;
    const meusN = l.meus.length ? l.msgs.filter(doMeu).length : 0;
    const f = l.meus.length || filtro !== "meus" ? filtro : "todas";
    const minhas = l.msgs.filter((m) => m.paraMim).length, descs = l.msgs.filter(ehDesc).length;
    const lista = l.msgs.filter((m) => f === "todas" ? true : f === "meus" ? doMeu(m) : f === "mim" ? m.paraMim : ehDesc(m));
    const itensVer = l.meus.length && !verTodosItens ? l.itens.filter((i) => l.meus.includes(String(i.n))) : l.itens;
    alvo.innerHTML = topo + `
      ${urg ? `<div class="mg-agora">⏱ <b class="t" data-fim="${urg.prazo.fim}">${hms(urg.prazo.fim - Date.now())}</b><span><b>${esc(urg.titulo)}</b>${urg.prazo.item ? " · item " + esc(urg.prazo.item) : ""} · prazo pedido pelo pregoeiro</span></div>` : ""}
      <div class="mg"><div class="mg-lista">${LIC.map((x) => `<button type="button" class="mg-c${x.id === sel ? " on" : ""}${x.novas ? " novo" : ""}" data-l="${x.id}">
          <span class="l1"><b>${esc(x.titulo)}</b>${x.novas ? `<span class="nmsg">${x.novas}</span>` : ""}</span>
          <span class="org">${esc(x.orgao)}</span>
          ${x.itens.filter((i) => i.convocado).map((i) => `<span class="pos-m" style="color:var(--gold)">📣 Convocada no item ${i.n}${i.pos ? " (" + i.pos + "º)" : ""}</span>`).join("")}
          ${x.itens.filter((i) => !i.convocado && i.disp && dispAcabou(i.disp)).map((i) => `<span class="pos-m" style="color:var(${i.disp.ganhando ? "--good" : "--bad"})">${i.disp.ganhando ? "🏆 Ganhou o item " + i.n : "Perdeu no item " + i.n + (i.pos ? " (" + i.pos + "º)" : "")}</span>`).join("")}
          ${x.itens.some((i) => i.disp && !dispAcabou(i.disp) && !i.disp.ganhando && !i.disp.pos) ? `<span class="pos-m" style="color:var(--bad)">⚠ Você não tem o melhor lance no item ${x.itens.filter((i) => i.disp && !dispAcabou(i.disp) && !i.disp.ganhando && !i.disp.pos).map((i) => i.n).join(", ")}</span>` : ""}
          ${x.itens.some((i) => i.pos && !(i.disp && dispAcabou(i.disp))) ? `<span class="pos-m">${x.itens.filter((i) => i.pos && !(i.disp && dispAcabou(i.disp))).map((i) => (i.pos === 1 ? "🥇" : i.pos === 2 ? "🥈" : i.pos === 3 ? "🥉" : "") + " " + i.pos + "º no item " + i.n).join(" · ")}</span>` : ""}
          <span class="ult">${x.msgs[0] ? esc(remetente(x.msgs[0])) + ": " + esc(x.msgs[0].texto) : "Sem mensagens ainda"}</span>
          <span class="qd">${esc(x.msgs[0] ? x.msgs[0].quando.slice(0, 10).split("-").reverse().join("/") + " " + x.msgs[0].quando.slice(11, 16) : "")}</span></button>`).join("")}
          ${VISITADAS ? `<button type="button" class="mg-vt" data-vv="1">${verVisitadas ? "Mostrar só as que participo" : `Ver também as ${VISITADAS} só visitadas`}</button>` : ""}</div>
        <section class="mg-chat"><div class="mg-cab"><h3>${esc(l.titulo)}</h3><span>${esc(l.orgao)}${l.objeto ? " · " + esc(l.objeto) : ""}</span>${((fins) => fins.length ? `<b class="mg-rel" data-rel="${Math.min(...fins)}"></b>` : "")(l.itens.map((i) => i.disp && i.disp.fim ? new Date(i.disp.fim).getTime() : 0).filter(Boolean))}
          <a href="https://cnetmobile.estaleiro.serpro.gov.br/comprasnet-web/public/compras/acompanhamento-compra?compra=${l.id}" target="_blank" rel="noopener">Abrir no Compras.gov.br ↗</a></div>
          ${l.itens.length ? `<div class="mg-itens">${l.meus.length || l.itens.some((i) => i.participo) ? "" : `<p class="g-nota" style="margin:0 0 4px">Marque os itens em que você está disputando: aparecem só eles, e só eles apitam. (Entrando logada no Compras.gov.br, eles são marcados sozinhos.)</p>`}${itensVer.map((i) => { const meu = l.meus.includes(String(i.n)); const med = i.pos === 1 ? "🥇 " : i.pos === 2 ? "🥈 " : i.pos === 3 ? "🥉 " : "";
              return `<div class="mg-it${meu ? " meu" : ""}${i.chatAberto ? " conv" : ""}"><span class="pos${i.pos ? " p" + Math.min(i.pos, 4) : meu ? " p1" : ""}">${i.pos ? med + i.pos + "º lugar" : "Item " + esc(i.n)}</span>
              <span class="nm"><b class="it-t">Item ${esc(i.n)} – ${esc(i.descricao)}</b>${i.marca ? " · " + esc(i.marca) : ""}${i.qtd || i.valor ? `<small>${i.qtd ? esc(i.qtd) + " un." : ""}${i.valor ? (i.qtd ? " · " : "") + "estimado " + brl(i.valor) : ""}</small>` : ""}
                ${i.meuLance != null ? `<span class="ln">Seu Lance: <b${i.disp && !i.disp.ganhando ? " class='mau'" : ""}>${brl4(i.meuLance)}</b></span>` : ""}
                ${i.disp && i.disp.melhor != null ? `<span class="ln">Melhor Lance: <b class="bom">${brl4(i.disp.melhor)}</b>${((acabou) => i.disp.ganhando ? (acabou ? `<b class="st-l bom">🏆 Ganhou!</b>` : `<b class="st-l bom">Ganhando</b>`) : (acabou ? (i.convocado ? `<b class="st-l" style="color:var(--gold)">📣 Convocada${i.pos ? " · " + i.pos + "º" : ""}</b>` : `<b class="st-l mau">Perdeu${i.disp.pos ? " (" + i.disp.pos + "º)" : ""}</b>`) : `<b class="st-l mau">Perdendo</b>`))(dispAcabou(i.disp))}</span>` : ""}
                ${i.disp && i.disp.fora && !dispAcabou(i.disp) ? `<span class="ln mau">fora dos ${i.disp.foraDe || 10} melhores</span>` : ""}${i.chatAberto ? `<span class="ln" style="color:var(--good);font-weight:700">💬 chat aberto com você</span>` : ""}</span>
              ${i.participo ? `<span class="mg-disp on" title="Você tem proposta neste item">✓ Sua proposta</span>` : `<button type="button" class="mg-disp${meu ? " on" : ""}" data-meu="${esc(i.n)}">${meu ? "✓ Disputando" : "Estou disputando"}</button>`}</div>`; }).join("")}
            ${l.meus.length && l.itens.length > l.meus.length ? `<button type="button" class="mg-vt" data-vt="1">${verTodosItens ? "Mostrar só os meus itens" : `Ver todos os itens (${l.itens.length})`}</button>` : ""}</div>` : ""}
          <div class="mg-filtro">${l.meus.length ? `<button type="button" data-f="meus" aria-pressed="${f === "meus"}">Meus itens (${meusN})</button>` : ""}<button type="button" data-f="todas" aria-pressed="${f === "todas"}">Todas (${l.msgs.length})</button><button type="button" data-f="mim" aria-pressed="${f === "mim"}">📣 Para mim (${minhas})</button><button type="button" data-f="desc" aria-pressed="${f === "desc"}">❌ Desclassificações (${descs})</button></div>
          <div class="mg-corpo">${lista.length ? lista.map((m, k) => {
            const dia = m.quando.slice(0, 10), ant = k ? lista[k - 1].quando.slice(0, 10) : "";
            const quem = remetente(m);
            return (dia !== ant ? `<span class="mg-dia">${esc(dia.split("-").reverse().join("/"))}</span>` : "") +
              `<div class="bal${quem === "Pregoeiro" ? " pre" : quem === "Fornecedor" ? " voce" : ""}${m.paraMim ? " mim" : ""}"><span class="de">${quem === "Pregoeiro" ? "👤 Pregoeiro" : quem === "Fornecedor" ? "Fornecedor" : "⚙ Mensagem do sistema"}${m.paraMim ? `<b class="pm">📣 Para você</b>` : ehDesc(m) ? `<b class="pm" style="background:var(--bad);color:#fff">❌ Desclassificação</b>` : ""}${m.item ? `<i>Item ${esc(m.item)}</i>` : ""}</span><p>${esc(m.texto)}</p><small>${esc(m.quando.slice(11, 16))}</small></div>`;
          }).join("") : `<p class="g-nota">Nenhuma mensagem ${f === "mim" ? "para você " : f === "desc" ? "de desclassificação " : f === "meus" ? "nos seus itens " : ""}ainda.${f === "meus" && l.msgs.length ? " Clique em <b>Todas</b> para ver as dos outros itens." : ""}</p>`}</div></section></div>`;
  }
  alvo.addEventListener("click", async (e) => {
    const c = e.target.closest("[data-l]"); if (c) { sel = c.dataset.l; await pedirExtensao({pedido: "lidas", compra: sel}); await carregar(); desenhar(); }
    const f = e.target.closest("[data-f]"); if (f) { filtro = f.dataset.f; desenhar(); }
    const mi = e.target.closest("[data-meu]");
    if (mi) { const l = LIC.find((x) => x.id === sel), n = String(mi.dataset.meu); l.meus = l.meus.includes(n) ? l.meus.filter((x) => x !== n) : l.meus.concat(n); await pedirExtensao({pedido: "meusItens", compra: sel, itens: l.meus}); desenhar(); }
    if (e.target.closest("[data-vt]")) { verTodosItens = !verTodosItens; desenhar(); }
    if (e.target.closest("[data-vv]")) { verVisitadas = !verVisitadas; await carregar(); desenhar(); }
  });
  const relogio = () => document.querySelectorAll("[data-rel]").forEach((e) => {  // contagem regressiva até o fim dos lances
    const falta = +e.dataset.rel - Date.now();
    const dias = Math.floor(falta / 86400000);
    e.textContent = falta <= 0 ? "⏱ Encerrada" : dias >= 1 ? `⏱ Termina em ${dias} dia${dias > 1 ? "s" : ""}` : "⏱ Termina em " + hms(falta);
    e.classList.toggle("urg", falta > 0 && falta < 5 * 60000); e.classList.toggle("fim", falta <= 0);
  });
  setInterval(relogio, 1000); setTimeout(relogio, 50);
  setInterval(() => document.querySelectorAll("[data-fim]").forEach((e) => { e.textContent = hms(+e.dataset.fim - Date.now()); }), 1000);
  setInterval(async () => { if (await carregar()) desenhar(); }, 20000);  // atualiza sozinho
  alvo.innerHTML = topo + `<div class="carregando"><div class="spin"></div>Buscando as mensagens na extensão…</div>`;
  if (await carregar()) { if (sel) await pedirExtensao({pedido: "lidas", compra: sel}); desenhar(); }
}

const qs = new URLSearchParams(location.search);

// ===== Atendimento (chat dentro do site)
const ICO_CHAT = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12a8 8 0 0 1-11.6 7.1L4 20l1-4.6A8 8 0 1 1 21 12z"/></svg>';
const ICO_ENV = '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M22 2 11 13"/><path d="M22 2 15 22l-4-9-9-4z"/></svg>';
function supHora(iso) {
  const d = new Date(iso); if (isNaN(d)) return "";
  const hoje = new Date().toDateString() === d.toDateString();
  return (hoje ? "" : d.toLocaleDateString("pt-BR", {day: "2-digit", month: "2-digit"}) + " ") + d.toLocaleTimeString("pt-BR", {hour: "2-digit", minute: "2-digit"});
}
function supBolhas(msgs, souDona) {
  return msgs.map((m) => {
    const eu = (m.de === "dona") === souDona;
    return `<div class="sup-m ${eu ? "eu" : "ela"}">${esc(m.texto)}<small>${supHora(m.criado)}</small></div>`;
  }).join("");
}
function supConversa(caixa, usuario, souDona, vazio) {
  // caixa: elemento com .sup-msgs, textarea, botão e .sup-erro
  let msgs = [], ultimo = 0, timer = null;
  const lista = caixa.querySelector(".sup-msgs"), ta = caixa.querySelector("textarea"), bt = caixa.querySelector(".sup-env button"), er = caixa.querySelector(".sup-erro");
  const url = () => "/api/suporte?desde=" + ultimo + (souDona ? "&usuario=" + encodeURIComponent(usuario) : "");
  function desenhar() {
    const embaixo = lista.scrollHeight - lista.scrollTop - lista.clientHeight < 60;
    lista.innerHTML = msgs.length ? supBolhas(msgs, souDona) : `<div class="sup-vazio">${vazio}</div>`;
    if (embaixo || !ultimo) lista.scrollTop = lista.scrollHeight;
  }
  async function carregar() {
    try {
      const r = await fetch(url()); const d = await r.json();
      if (!r.ok) throw new Error(d.erro || "erro");
      if (d.msgs.length) { msgs = msgs.concat(d.msgs); ultimo = d.msgs[d.msgs.length - 1].id; desenhar(); lista.scrollTop = lista.scrollHeight; }
      else if (!msgs.length) desenhar();
      er.textContent = "";
    } catch (e) { er.textContent = "Sem conexão com o atendimento agora. Tentando de novo…"; }
  }
  async function enviar() {
    const texto = ta.value.trim(); if (!texto) return;
    bt.disabled = true;
    try {
      const r = await fetch("/api/suporte", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({texto, usuario})});
      const d = await r.json(); if (!r.ok) throw new Error(d.erro || "erro");
      ta.value = ""; er.textContent = ""; await carregar();
    } catch (e) { er.textContent = e.message || "Não consegui enviar. Tente de novo."; }
    bt.disabled = false; ta.focus();
  }
  bt.addEventListener("click", enviar);
  ta.addEventListener("keydown", (e) => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); enviar(); } });
  carregar(); timer = setInterval(carregar, 12000);
  return () => clearInterval(timer);
}
function supCaixaHTML(placeholder) {
  return `<div class="sup-msgs"></div><div class="sup-erro"></div><div class="sup-env"><textarea placeholder="${placeholder}" maxlength="2000" rows="1"></textarea><button type="button" title="Enviar" aria-label="Enviar">${ICO_ENV}</button></div>`;
}
async function supNovas(alvo) {
  try { const d = await (await fetch("/api/suporte/novas")).json(); if (alvo) { alvo.textContent = d.n; alvo.hidden = !d.n; } } catch (e) {}
}
if (window.SL_PAPEL === "assinante") {
  const bt = document.createElement("button");
  bt.id = "sup-bt"; bt.type = "button"; bt.title = "Fale com a gente"; bt.setAttribute("aria-label", "Abrir o atendimento");
  bt.innerHTML = ICO_CHAT + '<b id="sup-n" hidden>0</b>';
  const cx = document.createElement("div");
  cx.id = "sup-cx"; cx.hidden = true;
  cx.innerHTML = `<div class="sup-top"><span class="av">${esc((window.SL_DONA || "S")[0])}</span><div><b>SigaChat</b><small>Fale com a gente · ${esc(window.SL_DONA || "")} responde por aqui mesmo</small></div><button type="button" title="Fechar" aria-label="Fechar"><svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"><path d="M6 6l12 12M18 6L6 18"/></svg></button></div>` + supCaixaHTML("Escreva sua mensagem…");
  document.body.append(cx, bt);
  let parar = null;
  const abrir = (sim) => {
    cx.hidden = !sim;
    if (sim && !parar) parar = supConversa(cx, "", false, "Olá! 👋 Como podemos ajudar?<br>Escreva sua dúvida que respondemos aqui mesmo.");
    if (sim) { $("#sup-n").hidden = true; setTimeout(() => cx.querySelector("textarea").focus(), 50); }
  };
  bt.addEventListener("click", () => abrir(cx.hidden));
  cx.querySelector(".sup-top button").addEventListener("click", () => abrir(false));
  supNovas($("#sup-n")); setInterval(() => { if (cx.hidden) supNovas($("#sup-n")); }, 60000);
}
if (window.SL_PAPEL === "dona") {
  supNovas(document.getElementById("n-sup")); setInterval(() => supNovas(document.getElementById("n-sup")), 60000);
}
function paginaAtendimento() {
  document.querySelector("#f").hidden = true;
  document.querySelector(".grade").hidden = true;
  const alvo = document.createElement("main");
  alvo.className = "pg"; alvo.id = "pg";
  document.querySelector(".grade").after(alvo);
  document.title = "SigaChat · SigaLicita";
  const aba = document.getElementById("aba-sup"); if (aba) aba.setAttribute("aria-current", "page");
  if (window.SL_PAPEL !== "dona") { alvo.innerHTML = `<div class="aviso">Esta página é só da administradora.</div>`; return; }
  alvo.innerHTML = `<a class="voltar" href="/">← Voltar para a busca</a><div><h2 class="g-tit"><span class="g-ico">${aba ? aba.querySelector("svg").outerHTML : ""}</span>SigaChat</h2>
    <p class="g-nota" style="margin:6px 0 0">Conversas dos assinantes pelo botão de chat do site. Você recebe um aviso no e-mail quando chega mensagem nova.</p></div>
    <div class="at-grade"><div class="at-lista" id="at-lista"><div class="sup-vazio">Carregando…</div></div><div class="at-conv" id="at-conv"><div class="sup-vazio">Escolha uma conversa à esquerda.</div></div></div>`;
  let atual = new URLSearchParams(location.search).get("c") || "", parar = null, CONV = [];
  async function lista() {
    try {
      CONV = await (await fetch("/api/suporte/conversas")).json();
      $("#at-lista").innerHTML = CONV.length ? CONV.map((c) => `<button type="button" class="at-c${c.usuario === atual ? " on" : ""}" data-u="${esc(c.usuario)}">
        <span class="l1"><b>${esc(c.nome || c.usuario)}</b>${c.novas ? `<span class="nmsg">${c.novas}</span>` : ""}</span>
        <small>${esc(c.empresa || c.usuario)}</small><small>${c.de === "dona" ? "Você: " : ""}${esc(c.texto)} · ${supHora(c.criado)}</small></button>`).join("")
        : `<div class="sup-vazio">Nenhuma conversa ainda.<br>Quando um assinante escrever pelo chat, aparece aqui.</div>`;
    } catch (e) { $("#at-lista").innerHTML = `<div class="sup-vazio">Não consegui carregar as conversas.</div>`; }
  }
  function abrir(u) {
    atual = u; if (parar) parar();
    const c = CONV.find((x) => x.usuario === u) || {usuario: u};
    const conv = $("#at-conv");
    conv.innerHTML = `<div class="sup-top"><span class="av">${esc((c.nome || u)[0].toUpperCase())}</span><div><b>${esc(c.nome || u)}</b><small>${esc([c.empresa, u].filter(Boolean).join(" · "))}</small></div></div>` + supCaixaHTML("Escreva sua resposta…");
    parar = supConversa(conv, u, true, "Nenhuma mensagem nesta conversa.");
    history.replaceState(null, "", "/atendimento?c=" + encodeURIComponent(u));
    document.querySelectorAll(".at-c").forEach((b) => b.classList.toggle("on", b.dataset.u === u));
    setTimeout(() => { lista(); supNovas(document.getElementById("n-sup")); }, 1500);
  }
  $("#at-lista").addEventListener("click", (e) => { const b = e.target.closest(".at-c"); if (b) abrir(b.dataset.u); });
  lista().then(() => { if (atual) abrir(atual); });
  setInterval(lista, 20000);
}

if (location.pathname === "/licitacao" && qs.get("id")) {
  paginaLicitacao(qs.get("id"));
} else if (location.pathname === "/gastos") {
  paginaGastos();
} else if (location.pathname === "/alertas") {
  paginaAlertas();
} else if (location.pathname === "/mensagens") {
  paginaMensagens();
} else if (location.pathname === "/atendimento") {
  paginaAtendimento();
} else {
desenhar();
if (qs.get("uf")) $("#uf").value = qs.get("uf").toUpperCase();
if (qs.get("q")) $("#q").value = qs.get("q");
buscar();
}
</script>
</body>
</html>
"""
PAGINA = PAGINA.replace("__CONFIG_PNCP__", json.dumps({
    "categorias": CATEGORIAS, "servico": SERVICO, "produto": PRODUTO, "assistencia": ASSISTENCIA,
    "portais": [[n, list(a), list(b)] for n, a, b in PORTAIS_CONHECIDOS], "modalidades": MODALIDADES,
}, ensure_ascii=False))


# ================================================================ senha de acesso
# Usuário e senha ficam no Render (Environment → SITE_USUARIO e SITE_SENHA), iguais nos dois serviços
# (busca-licitacoes e consulta-orgaos).
# Entrando uma vez em sigalicita.com.br, o navegador fica liberado também em score.sigalicita.com.br (por 30 dias).
# Sem SITE_SENHA configurada, o site continua aberto como antes.
import base64
import hashlib
import hmac
import secrets

COOKIE_ACESSO = "sl_acesso"
ABERTOS_SEM_SENHA = ("/entrar", "/entrar/google", "/sair", "/tarefa/email", "/logo-email.png", "/asaas/webhook")


def _senha_site():
    return os.environ.get("SITE_SENHA", "").strip()


def _usuario_site():
    return os.environ.get("SITE_USUARIO", "").strip().lower()


LOGO_ENTRAR = "data:image/png;base64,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"


def _token_site():
    chave = (_usuario_site() + "\n" + _senha_site()).encode("utf-8")
    return hmac.new(chave, b"sigalicita-acesso-v1", hashlib.sha256).hexdigest()


def _host(handler):
    return (handler.headers.get("Host") or "").split(":")[0].lower()


def _logado(handler):
    return bool(_conta(handler))


def _cookie_acesso(handler, valor, segundos):
    host = _host(handler)
    extra = "; Domain=.sigalicita.com.br" if host.endswith("sigalicita.com.br") else ""
    if host.endswith("sigalicita.com.br") or host.endswith(".onrender.com"):
        extra += "; Secure"
    return f"{COOKIE_ACESSO}={valor}; Path=/; Max-Age={segundos}; HttpOnly; SameSite=Lax{extra}"


def _volta_segura(v):
    v = str(v or "/")
    return v if v.startswith("/") and not v.startswith("//") and "\n" not in v and "\r" not in v else "/"


# ===== Entrar com Google (OAuth). No Render: GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET e GOOGLE_EMAILS
# (e-mails liberados, separados por vírgula). Sem essas variáveis, o botão não aparece.
COOKIE_GOOGLE = "sl_google_estado"


def _google_ligado():
    return bool(os.environ.get("GOOGLE_CLIENT_ID", "").strip() and os.environ.get("GOOGLE_CLIENT_SECRET", "").strip())


def _google_emails():
    lista = os.environ.get("GOOGLE_EMAILS", "") or _usuario_site()
    return {x.strip().lower() for x in lista.split(",") if x.strip()}


def _google_volta_url(handler):
    host = _host(handler)
    if host.endswith("sigalicita.com.br"):
        return f"https://{host}/entrar/google"
    return f"http://{handler.headers.get('Host')}/entrar/google"


def _botao_google(volta):
    from html import escape as e
    return f'''<div class="ou"><span>ou</span></div>
<a class="google" href="/entrar/google?volta={e(urllib.parse.quote(_volta_segura(volta), safe=''))}"><svg width="20" height="20" viewBox="0 0 48 48" aria-hidden="true"><path fill="#FFC107" d="M43.6 20.5H42V20H24v8h11.3C33.7 32.7 29.2 36 24 36c-6.6 0-12-5.4-12-12s5.4-12 12-12c3.1 0 5.8 1.2 7.9 3.1l5.7-5.7C34.1 6.1 29.3 4 24 4 12.9 4 4 12.9 4 24s8.9 20 20 20 20-8.9 20-20c0-1.3-.1-2.4-.4-3.5z"/><path fill="#FF3D00" d="M6.3 14.7l6.6 4.8C14.7 15.1 19 12 24 12c3.1 0 5.8 1.2 7.9 3.1l5.7-5.7C34.1 6.1 29.3 4 24 4 16.3 4 9.7 8.3 6.3 14.7z"/><path fill="#4CAF50" d="M24 44c5.2 0 9.9-2 13.4-5.2l-6.2-5.2C29.2 35.1 26.7 36 24 36c-5.2 0-9.6-3.3-11.3-8l-6.5 5C9.5 39.6 16.2 44 24 44z"/><path fill="#1976D2" d="M43.6 20.5H42V20H24v8h11.3c-.8 2.2-2.2 4.2-4.1 5.6l6.2 5.2C37 39.2 44 34 44 24c0-1.3-.1-2.4-.4-3.5z"/></svg>Entrar com Google</a>'''


def _entrar_google(handler):
    """GET /entrar/google: sem 'code' manda para o Google; com 'code' confere e libera o acesso."""
    q = urllib.parse.parse_qs(urllib.parse.urlparse(handler.path).query)
    cid = os.environ.get("GOOGLE_CLIENT_ID", "").strip()
    segredo = os.environ.get("GOOGLE_CLIENT_SECRET", "").strip()
    if not _google_ligado() or not _senha_site():
        return _redirecionar(handler, "/")
    seguro = "; Secure" if _host(handler).endswith("sigalicita.com.br") else ""

    def falhou(texto):
        corpo = _pagina_entrar("/", erro=texto).encode("utf-8")
        handler.send_response(200)
        handler.send_header("Content-Type", "text/html; charset=utf-8")
        handler.send_header("Content-Length", str(len(corpo)))
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("Set-Cookie", f"{COOKIE_GOOGLE}=; Path=/entrar/google; Max-Age=0; HttpOnly; SameSite=Lax{seguro}")
        handler.end_headers()
        handler.wfile.write(corpo)

    if "code" not in q:
        if "error" in q:
            return falhou("O login com Google foi cancelado.")
        volta = _volta_segura((q.get("volta") or ["/"])[0])
        nonce = secrets.token_urlsafe(24)
        estado = nonce + "." + base64.urlsafe_b64encode(volta.encode()).decode().rstrip("=")
        url = "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode({
            "client_id": cid, "redirect_uri": _google_volta_url(handler), "response_type": "code",
            "scope": "openid email", "state": estado, "prompt": "select_account"})
        return _redirecionar(handler, url, f"{COOKIE_GOOGLE}={nonce}; Path=/entrar/google; Max-Age=600; HttpOnly; SameSite=Lax{seguro}")

    # volta do Google: confere se foi este navegador que pediu (evita login forjado)
    estado = (q.get("state") or [""])[0]
    nonce, _, volta64 = estado.partition(".")
    guardado = ""
    for parte in (handler.headers.get("Cookie") or "").split(";"):
        nome, _, valor = parte.strip().partition("=")
        if nome == COOKIE_GOOGLE:
            guardado = valor
    if not nonce or not guardado or not hmac.compare_digest(nonce, guardado):
        return falhou("O login com Google expirou. Tente de novo.")
    try:
        volta = _volta_segura(base64.urlsafe_b64decode(volta64 + "=" * (-len(volta64) % 4)).decode())
    except Exception:
        volta = "/"
    try:
        corpo = urllib.parse.urlencode({"code": q["code"][0], "client_id": cid, "client_secret": segredo,
                                        "redirect_uri": _google_volta_url(handler), "grant_type": "authorization_code"}).encode()
        req = urllib.request.Request("https://oauth2.googleapis.com/token", data=corpo,
                                     headers={"Content-Type": "application/x-www-form-urlencoded"})
        with urllib.request.urlopen(req, timeout=20) as r:
            token = json.loads(r.read().decode())
        info = http_get("https://oauth2.googleapis.com/tokeninfo?" + urllib.parse.urlencode({"id_token": token["id_token"]}), timeout=20)
    except Exception:
        return falhou("Não consegui falar com o Google. Tente de novo em instantes.")
    email = str(info.get("email") or "").lower()
    if info.get("aud") != cid or str(info.get("email_verified")).lower() != "true" or not email:
        return falhou("O Google não confirmou o seu e-mail.")
    limpa = f"{COOKIE_GOOGLE}=; Path=/entrar/google; Max-Age=0; HttpOnly; SameSite=Lax{seguro}"
    if email not in _google_emails():
        try:
            u = conta_buscar(email, fresco=True) if _sb_ligado() else None
            if not u and _sb_ligado():  # primeira vez com Google: cria a conta com o teste grátis
                conta_criar(str(info.get("name") or "").strip() or email.split("@")[0], "", "", email, "", google=True)
                return _redirecionar(handler, "/", [_cookie_conta(handler, email), limpa])
            if u:
                return _redirecionar(handler, volta, [_cookie_conta(handler, email), limpa])
        except Exception:
            pass
        time.sleep(1)
        return falhou(f"O e-mail {email} não está liberado para entrar no SigaLicita.")
    _redirecionar(handler, volta, [_cookie_acesso(handler, _token_site(), 30 * 86400),
                                   f"{COOKIE_GOOGLE}=; Path=/entrar/google; Max-Age=0; HttpOnly; SameSite=Lax{seguro}"])


def _pagina_entrar(volta="/", erro=False):
    msg = erro if isinstance(erro, str) else "E-mail ou senha incorretos. Tente de novo."
    from html import escape as e
    return f"""<!doctype html><html lang="pt-BR"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>SigaLicita · Entrar</title>
<link rel="icon" type="image/png" sizes="64x64" href="data:image/png;base64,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">
<link rel="apple-touch-icon" href="data:image/png;base64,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">
<meta name="robots" content="noindex">
<style>
body{{margin:0;min-height:100vh;display:grid;place-items:center;background:#0d1422;color:#e8eef8;font:16px system-ui,-apple-system,"Segoe UI",sans-serif;padding:16px;box-sizing:border-box}}
.box{{width:100%;max-width:360px;background:#151f32;border:1px solid #26344f;border-radius:18px;padding:28px 24px;box-shadow:0 10px 30px rgba(0,0,0,.35)}}
.logo{{display:block;width:100%;max-width:260px;height:auto;margin:0 auto 14px}}
p{{margin:0 0 20px;color:#94a3bb;font-size:14px;text-align:center}}
label{{display:block;font-size:13px;font-weight:600;color:#94a3bb;margin-bottom:6px}}
input{{width:100%;box-sizing:border-box;font:inherit;padding:12px 14px;border-radius:10px;border:1px solid #31415f;background:#0d1422;color:#e8eef8}}
input:focus{{outline:2px solid #38bdf8;border-color:#38bdf8}}
input:-webkit-autofill,input:-webkit-autofill:hover,input:-webkit-autofill:focus{{-webkit-box-shadow:0 0 0 1000px #0d1422 inset!important;box-shadow:0 0 0 1000px #0d1422 inset!important;-webkit-text-fill-color:#e8eef8!important;caret-color:#e8eef8;transition:background-color 9999s ease-out 0s}}
html{{color-scheme:dark}}
.sw{{position:relative}} .sw input{{padding-right:48px}}
.olho{{position:absolute;right:6px;top:50%;transform:translateY(-50%);width:38px!important;height:38px;margin:0!important;padding:0!important;border-radius:8px!important;background:transparent!important;font-size:18px;line-height:1;cursor:pointer}}
.olho:hover{{background:#26344f!important}}
.olho{{color:#c9d5ea;display:grid;place-items:center}}.olho:hover{{color:#fff}}.olho .f,.olho.on .a{{display:none}}.olho.on .f{{display:block}}
button{{width:100%;margin-top:14px;font:inherit;font-weight:800;padding:12px;border:0;border-radius:10px;background:#38bdf8;color:#06243a;cursor:pointer}}
.ou{{display:flex;align-items:center;gap:10px;margin:18px 0 4px;color:#6b7a93;font-size:13px}}.ou:before,.ou:after{{content:"";flex:1;height:1px;background:#26344f}}
.google{{display:flex;align-items:center;justify-content:center;gap:10px;margin-top:10px;padding:11px;border-radius:10px;background:#fff;color:#1f1f1f;font-weight:600;text-decoration:none;border:1px solid #dadce0}}
.google:hover{{background:#f2f4f7}}
.erro{{background:#371a1c;border:1px solid #7a2f2f;color:#f6766f;border-radius:10px;padding:10px 12px;font-size:14px;margin-bottom:14px}}
</style></head><body><form class="box" method="post" action="/entrar">
<img class="logo" src="{LOGO_ENTRAR}" alt="SigaLicita"><p>Área restrita. Entre com o seu e-mail e senha.</p>
{f'<div class="erro">{e(msg)}</div>' if erro else ''}
<label for="u">E-mail</label><input id="u" name="usuario" type="email" inputmode="email" autocomplete="username" autocapitalize="none" placeholder="seu@email.com" autofocus required>
<label for="s" style="margin-top:12px">Senha</label>
<div class="sw"><input id="s" name="senha" type="password" autocomplete="current-password" required>
<button type="button" class="olho" id="olho" aria-label="Mostrar senha" title="Mostrar senha" onclick="var s=document.getElementById('s'),v=s.type==='password';s.type=v?'text':'password';this.setAttribute('aria-label',v?'Esconder senha':'Mostrar senha');this.title=this.getAttribute('aria-label');this.classList.toggle('on',v);"><svg class="a" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="3"/></svg><svg class="f" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M10.6 5.1A10 10 0 0 1 12 5c6.5 0 10 7 10 7a17 17 0 0 1-2.6 3.5M6.6 6.6C3.7 8.4 2 12 2 12s3.5 7 10 7a9.6 9.6 0 0 0 5.4-1.6M9.9 9.9a3 3 0 0 0 4.2 4.2"/><path d="M2 2l20 20"/></svg></button></div>
<input type="hidden" name="volta" value="{e(_volta_segura(volta))}">
<button type="submit">Entrar</button>{_botao_google(volta) if _google_ligado() else ""}{'<p style="margin:12px 0 0;font-size:13.5px"><a href="/esqueci" style="color:#94a3bb">Esqueci minha senha</a></p><p style="margin:10px 0 0">Não tem conta? <a href="/criar-conta" style="color:#38bdf8;font-weight:700">Criar conta grátis</a></p>' if _sb_ligado() else ''}</form></body></html>"""


# ===== Contas de assinantes (guardadas no Supabase, tabela usuarios) =====
COOKIE_CONTA = "sl_conta"
DIAS_TESTE = int(os.environ.get("DIAS_TESTE", "7") or 7)
DIAS_TOLERANCIA = int(os.environ.get("DIAS_TOLERANCIA", "3") or 3)
_contas_cache = {}


def _cifrar(senha, sal=None):
    sal = sal or secrets.token_hex(16)
    return sal + "$" + hashlib.pbkdf2_hmac("sha256", senha.encode(), sal.encode(), 200_000).hex()


def _senha_confere(senha, guardada):
    sal, _, _ = str(guardada or "").partition("$")
    return bool(sal) and hmac.compare_digest(_cifrar(senha, sal), guardada)


def _segredo_sessao():
    return (os.environ.get("SESSAO_SEGREDO") or _token_site()).encode()


def _cookie_conta(handler, email, segundos=30 * 86400):
    if not email:
        valor = ""
    else:
        corpo = base64.urlsafe_b64encode(email.encode()).decode().rstrip("=") + "." + str(int(time.time()) + segundos)
        valor = corpo + "." + hmac.new(_segredo_sessao(), corpo.encode(), hashlib.sha256).hexdigest()[:40]
    return _cookie_acesso(handler, valor, segundos if email else 0).replace(COOKIE_ACESSO + "=", COOKIE_CONTA + "=", 1)


def _email_do_cookie(handler):
    for parte in (handler.headers.get("Cookie") or "").split(";"):
        nome, _, valor = parte.strip().partition("=")
        if nome != COOKIE_CONTA or valor.count(".") != 2:
            continue
        b64, venc, ass = valor.split(".")
        if not hmac.compare_digest(hmac.new(_segredo_sessao(), f"{b64}.{venc}".encode(), hashlib.sha256).hexdigest()[:40], ass):
            return None
        if not venc.isdigit() or int(venc) < time.time():
            return None
        try:
            return base64.urlsafe_b64decode(b64 + "=" * (-len(b64) % 4)).decode().lower()
        except Exception:
            return None
    return None


def conta_buscar(email, fresco=False):
    email = str(email or "").strip().lower()
    if not email or not _sb_ligado():
        return None
    c = _contas_cache.get(email)
    if c and not fresco and time.time() - c[0] < 60:
        return c[1]
    r = _sb("GET", "usuarios?email=eq." + urllib.parse.quote(email) + "&select=*")
    u = r[0] if r else None
    _contas_cache[email] = (time.time(), u)
    return u


def contas_listar():
    return _sb("GET", "usuarios?select=*&order=criado.desc")


def conta_mudar(email, campos):
    _contas_cache.pop(email, None)
    _sb("PATCH", "usuarios?email=eq." + urllib.parse.quote(email), campos, "return=minimal")


def _data_iso(dias):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + dias * 86400))


def _quando(iso):
    try:
        iso = str(iso)[:19]
        fmt = "%Y-%m-%dT%H:%M:%S" if len(iso) > 10 else "%Y-%m-%d"
        return time.mktime(time.strptime(iso.replace(" ", "T"), fmt)) - time.timezone
    except Exception:
        return 0


def _situacao(u):
    """Situação da assinatura: teste, ativo, atrasado, bloqueado, cancelado."""
    agora = time.time()
    st = (u or {}).get("status") or "teste"
    if (u or {}).get("dona"):
        return {"cod": "ativo", "texto": "Dona do SigaLicita", "bloqueado": False}
    if st == "bloqueado":
        return {"cod": "bloqueado", "texto": "Bloqueado", "bloqueado": True}
    if st == "teste":
        fim = _quando(u.get("teste_ate"))
        if fim > agora:
            dias = int((fim - agora) // 86400) + 1
            return {"cod": "teste", "texto": f"Em teste · {dias} dia{'s' if dias != 1 else ''} restante{'s' if dias != 1 else ''}", "bloqueado": False, "fim": fim}
        return {"cod": "bloqueado", "texto": "O teste grátis acabou", "bloqueado": True}
    fim = _quando(u.get("pago_ate"))
    if st in ("ativo", "cancelado") and fim > agora:
        return {"cod": st, "texto": ("Ativo" if st == "ativo" else "Cancelado · usa até o fim do período pago"), "bloqueado": False, "fim": fim}
    if st == "ativo" and fim + DIAS_TOLERANCIA * 86400 > agora:
        return {"cod": "atrasado", "texto": "Pagamento pendente", "bloqueado": False, "fim": fim}
    return {"cod": "bloqueado", "texto": "Assinatura vencida", "bloqueado": True}


def _conta(handler):
    """Quem está logado: a dona (login antigo) ou um assinante. None se ninguém."""
    if not _senha_site():
        return {"email": _email_dono(), "nome": os.environ.get("SITE_NOME", "") or "Rute Silva", "dona": True}
    for parte in (handler.headers.get("Cookie") or "").split(";"):
        nome, _, valor = parte.strip().partition("=")
        if nome == COOKIE_ACESSO and hmac.compare_digest(valor, _token_site()):
            return {"email": _email_dono(), "nome": os.environ.get("SITE_NOME", "") or "Rute Silva", "dona": True}
    email = _email_do_cookie(handler)
    if not email:
        return None
    try:
        u = conta_buscar(email)
    except Exception:
        return None
    return dict(u, dona=False) if u and u.get("ativo", True) is not False else None


def _so_numeros(x):
    return re.sub(r"\D", "", str(x or ""))


def conta_criar(nome, cnpj, empresa, email, senha, google=False):
    email = str(email or "").strip().lower()
    if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
        raise ValueError("E-mail inválido.")
    if not google and len(senha or "") < 8:
        raise ValueError("A senha precisa ter pelo menos 8 caracteres.")
    if email == _email_dono() or conta_buscar(email, fresco=True):
        raise ValueError("Já existe uma conta com esse e-mail. Use Entrar.")
    cnpj = _so_numeros(cnpj)
    if cnpj and not _doc_valido(cnpj):
        raise ValueError("CPF ou CNPJ inválido. Confira os números.")
    _sb("POST", "usuarios", {"email": email, "nome": str(nome or "").strip()[:80] or email.split("@")[0], "empresa": str(empresa or "").strip()[:120],
                             "cnpj": cnpj, "senha": _cifrar(senha) if senha else "", "google": bool(google), "plano": "sigalicita",
                             "status": "teste", "teste_ate": _data_iso(DIAS_TESTE), "ativo": True}, "return=minimal")
    _contas_cache.pop(email, None)
    _em_fundo(email_boas_vindas, {"email": email, "nome": str(nome or "").strip(), "google": bool(google), "teste_ate": _data_iso(DIAS_TESTE)})


def _pagina_simples(titulo, corpo, largura=440):
    from html import escape as e
    base = _pagina_entrar("/")
    estilo = base[base.index("<style>"):base.index("</style>") + 8]
    i = base.find('<link rel="icon"')
    icones = base[i:base.index("<style>")] if i != -1 else ""  # o ícone do Siga na aba do navegador
    extra = """<style>
.box{max-width:%dpx}.box h2{margin:0 0 6px;font-size:20px}.box .sub{text-align:left;margin:0 0 16px}
.selo{text-align:center;margin:-4px auto 12px;width:max-content;font:800 12.5px system-ui;color:#241a00;background:#f0b429;border-radius:999px;padding:5px 12px}
.ok{background:#0f2e24;border:1px solid #1f6b4c;color:#3ecf8e;border-radius:10px;padding:10px 12px;font-size:14px;margin-bottom:14px}
.ck2{display:flex;gap:8px;align-items:flex-start;margin-top:14px;font-weight:500;font-size:12.5px;color:#94a3bb}.ck2 input{width:auto;margin-top:2px}
a{color:#38bdf8}.pe{margin:14px 0 0;text-align:center;color:#94a3bb;font-size:14px}
.achou{margin-top:6px;font-size:12.5px;color:#3ecf8e;font-weight:600;min-height:16px}
.lin{display:flex;justify-content:space-between;gap:10px;padding:10px 0;border-bottom:1px solid #26344f;font-size:14px}.lin span{color:#94a3bb}.lin b{text-align:right}
.st{display:inline-block;font:800 12px system-ui;border-radius:999px;padding:3px 10px}
.st.teste{background:#12324a;color:#38bdf8}.st.ativo{background:#0f2e24;color:#3ecf8e}.st.atrasado{background:#33270f;color:#f5b94a}.st.bloqueado,.st.cancelado{background:#371a1c;color:#f6766f}
.bt2{display:block;text-align:center;margin-top:12px;padding:12px;border-radius:10px;font-weight:800;text-decoration:none;background:#38bdf8;color:#06243a}
.bt2.sec{background:transparent;border:1px solid #31415f;color:#e8eef8;font-weight:600}
button.cancelar{background:transparent;color:#f6766f;border:0;font-weight:600;font-size:13.5px;margin-top:6px;padding:8px;width:100%%}
table{width:100%%;border-collapse:collapse;font-size:13px}th,td{text-align:left;padding:8px 6px;border-bottom:1px solid #26344f;vertical-align:top}th{color:#94a3bb;font-size:11px;text-transform:uppercase;letter-spacing:.05em}
td form{display:inline}td button{width:auto;margin:0 4px 4px 0;padding:5px 10px;font-size:12px;font-weight:700;border-radius:8px}
td button.sec{background:#1b2740;color:#e8eef8;border:1px solid #31415f}td button.ver{background:#f6766f;color:#371a1c}
.plano{display:flex;gap:10px;align-items:flex-start;border:1px solid #31415f;border-radius:12px;padding:12px;margin:0 0 10px;cursor:pointer;font-weight:500}.plano:has(input:checked){border-color:#38bdf8;background:#12324a}.plano input{width:auto;margin-top:3px}.plano b{display:block;font-size:15px;color:#e8eef8}.plano small{display:block;color:#94a3bb;font-size:12.5px;margin-top:3px}
.kp{display:flex;gap:10px;flex-wrap:wrap;margin:0 0 16px}.kp div{flex:1;min-width:120px;background:#0d1422;border:1px solid #26344f;border-radius:10px;padding:10px 12px}.kp small{display:block;color:#94a3bb;font-size:11px}.kp b{font-size:20px}
</style>""" % largura
    return f"""<!doctype html><html lang="pt-BR"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{e(titulo)} · SigaLicita</title><meta name="robots" content="noindex">{icones}{estilo}{extra}</head><body><div class="box"><img class="logo" src="{LOGO_ENTRAR}" alt="SigaLicita">{corpo}</div></body></html>"""


def pagina_criar_conta(erro="", dados=None):
    from html import escape as e
    d = dados or {}
    return _pagina_simples("Criar conta", f"""
<div class="selo">🎁 {DIAS_TESTE} dias grátis · sem cartão</div>
<p>Crie sua conta e receba as licitações do seu ramo todo dia no e-mail.</p>
{f'<div class="erro">{e(erro)}</div>' if erro else ''}
{_botao_google("/").replace("Entrar com Google", "Criar conta com Google").replace('<div class="ou"><span>ou</span></div>', '') if _google_ligado() else ''}
<div class="ou"><span>ou com e-mail</span></div>
<form method="post" action="/criar-conta" autocomplete="on">
<label for="nome">Seu nome</label><input id="nome" name="nome" value="{e(d.get('nome', ''))}" placeholder="Ex.: Maria Souza" required>
<label for="cnpj" style="margin-top:12px">CPF ou CNPJ</label><input id="cnpj" name="cnpj" inputmode="numeric" value="{e(d.get('cnpj', ''))}" placeholder="CPF ou CNPJ (só números)" required>
<input type="hidden" id="empresa" name="empresa" value="{e(d.get('empresa', ''))}"><div class="achou" id="achou"></div>
<label for="email" style="margin-top:12px">E-mail</label><input id="email" name="email" type="email" value="{e(d.get('email', ''))}" placeholder="seu@email.com" autocomplete="username" required>
<label for="senha" style="margin-top:12px">Senha</label><input id="senha" name="senha" type="password" placeholder="mínimo 8 caracteres" minlength="8" autocomplete="new-password" required>
<label class="ck2"><input type="checkbox" name="aceite" required> <span>Li e aceito os <a href="/termos" target="_blank">Termos de uso</a> e a <a href="/privacidade" target="_blank">Política de privacidade</a></span></label>
<button type="submit">Criar minha conta grátis</button>
</form>
<p class="pe">Já tem conta? <a href="/entrar">Entrar</a></p>
<script>
const c = document.getElementById("cnpj"), a = document.getElementById("achou"), emp = document.getElementById("empresa");
c.addEventListener("input", () => {{
  let v = c.value.replace(/\\D/g, "").slice(0, 14);
  c.value = v.length <= 11
    ? v.replace(/^(\\d{{3}})(\\d)/, "$1.$2").replace(/^(\\d{{3}})\\.(\\d{{3}})(\\d)/, "$1.$2.$3").replace(/\\.(\\d{{3}})(\\d{{1,2}})$/, ".$1-$2")
    : v.replace(/^(\\d{{2}})(\\d)/, "$1.$2").replace(/^(\\d{{2}})\\.(\\d{{3}})(\\d)/, "$1.$2.$3").replace(/\\.(\\d{{3}})(\\d)/, ".$1/$2").replace(/(\\d{{4}})(\\d)/, "$1-$2");
  a.textContent = ""; a.style.color = ""; emp.value = "";
  if (v.length === 11) {{ a.textContent = "✔ CPF (pessoa física)"; return; }}
  if (v.length !== 14) return;
  a.textContent = "Buscando na Receita…";
  fetch("https://brasilapi.com.br/api/cnpj/v1/" + v).then((r) => r.ok ? r.json() : Promise.reject()).then((d) => {{
    emp.value = d.razao_social || ""; a.textContent = "✔ " + (d.razao_social || "") + (d.municipio ? " · " + d.municipio + "/" + d.uf : "");
  }}).catch(() => {{ a.textContent = "Não achei esse CNPJ na Receita. Confira os números."; a.style.color = "#f5b94a"; }});
}});
</script>""")


def pagina_minha_conta(u, aviso=""):
    from html import escape as e
    st = _situacao(u)
    linhas = [("Nome", u.get("nome")), ("Empresa", u.get("empresa") or "—"), ("CPF/CNPJ", _cnpj_fmt(u.get("cnpj")) or "—"), ("E-mail", u.get("email")),
              ("Situação", f'<span class="st {st["cod"]}">{e(st["texto"])}</span>')]
    if st.get("fim") and st["cod"] in ("ativo", "atrasado", "cancelado"):
        linhas.append(("Pago até", _data_br(st["fim"])))
    corpo = f"""<h2>Minha conta</h2><p class="sub">Olá, {e((u.get('nome') or '').split(' ')[0])}! Aqui ficam os dados da sua assinatura.</p>
{f'<div class="ok">{e(aviso)}</div>' if aviso else ''}
{f'<div class="erro"><b>{e(st["texto"])}.</b> Assine para voltar a usar o SigaLicita.</div>' if st["bloqueado"] else ''}
{''.join(f'<div class="lin"><span>{a}</span><b>{b if a == "Situação" else e(str(b))}</b></div>' for a, b in linhas)}
<a class="bt2" href="/assinar">{'Assinar agora' if st["cod"] in ("teste", "bloqueado") or (st["cod"] == "cancelado") else 'Pagar / 2ª via'}</a>
{'<form method="post" action="/assinar" onsubmit="return confirm(&quot;Cancelar a assinatura? Você continua usando até o fim do período já pago.&quot;)"><input type="hidden" name="acao" value="cancelar"><button type="submit" class="cancelar">Cancelar assinatura</button></form>' if st["cod"] in ("ativo", "atrasado") and _asaas_ligado() else ''}
{'' if st["bloqueado"] else '<a class="bt2 sec" href="/">Voltar para o SigaLicita</a>'}
<p class="pe"><a href="/sair">Sair</a></p>"""
    return _pagina_simples("Minha conta", corpo)


def _cnpj_fmt(c):
    c = _so_numeros(c)
    if len(c) == 11:
        return f"{c[:3]}.{c[3:6]}.{c[6:9]}-{c[9:]}"
    return f"{c[:2]}.{c[2:5]}.{c[5:8]}/{c[8:12]}-{c[12:]}" if len(c) == 14 else c


def _data_br(ts):
    """Data no horário de Brasília (dd/mm/aaaa)."""
    return time.strftime("%d/%m/%Y", time.gmtime(ts - 3 * 3600))


def _doc_valido(d):
    """Confere os dígitos verificadores do CPF (11 números) ou do CNPJ (14 números)."""
    d = _so_numeros(d)
    if len(d) not in (11, 14) or d == d[0] * len(d):
        return False
    if len(d) == 11:
        for n in (9, 10):
            soma = sum(int(d[i]) * (n + 1 - i) for i in range(n))
            if (soma * 10 % 11) % 10 != int(d[n]):
                return False
        return True
    for n, pesos in ((12, [5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2]), (13, [6, 5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2])):
        r = sum(int(d[i]) * pesos[i] for i in range(n)) % 11
        if (0 if r < 2 else 11 - r) != int(d[n]):
            return False
    return True


def pagina_admin(aviso=""):
    from html import escape as e
    try:
        us = contas_listar()
    except Exception as ex:
        return _pagina_simples("Administração", f'<div class="erro">Não consegui ler o banco: {e(erro_txt(ex))}</div>', 980)
    us = [u for u in us if u.get("email") != _email_dono()]  # a dona não é assinante
    sits = [(u, _situacao(u)) for u in us]
    conta = lambda c: sum(1 for _, s in sits if s["cod"] == c)
    lin = "".join(f"""<tr><td><b>{e(u.get('nome') or '')}</b><br><small>{e(u.get('email'))}</small></td>
<td>{e(u.get('empresa') or '—')}<br><small>{e(_cnpj_fmt(u.get('cnpj')))}</small></td>
<td><span class="st {s['cod']}">{e(s['texto'])}</span></td><td><small>{e(str(u.get('criado') or '')[:10].split('-')[::-1] and '/'.join(str(u.get('criado') or '')[:10].split('-')[::-1]))}</small></td>
<td><form method="post" action="/admin"><input type="hidden" name="email" value="{e(u.get('email'))}">
<button name="acao" value="mais7" class="sec">+7 dias de teste</button><button name="acao" value="pago30">Pagou 30 dias</button>
<button name="acao" value="{'liberar' if s['cod'] == 'bloqueado' else 'bloquear'}" class="{'sec' if s['cod'] == 'bloqueado' else 'ver'}">{'Liberar' if s['cod'] == 'bloqueado' else 'Bloquear'}</button></form></td></tr>""" for u, s in sits)
    corpo = f"""<h2>Administração</h2><p class="sub">Só você vê esta página.</p>
{f'<div class="ok">{e(aviso)}</div>' if aviso else ''}
<div class="kp"><div><small>Assinantes</small><b>{len(us)}</b></div><div><small>Ativos</small><b>{conta('ativo')}</b></div><div><small>Em teste</small><b>{conta('teste')}</b></div><div><small>Atrasados</small><b>{conta('atrasado')}</b></div><div><small>Bloqueados</small><b>{conta('bloqueado')}</b></div></div>
<div style="overflow-x:auto"><table><tr><th>Assinante</th><th>Empresa</th><th>Situação</th><th>Desde</th><th>Ações</th></tr>{lin or '<tr><td colspan="5">Nenhum assinante ainda.</td></tr>'}</table></div>
{('<h3 style="margin:20px 0 6px;font-size:15px">Avisos do Asaas</h3><div style="font-size:12.5px;color:#94a3bb">' + '<br>'.join(e(x) for x in _asaas_log) + '</div>') if _asaas_log else ''}
<p class="pe"><a href="/">Voltar para o SigaLicita</a></p>"""
    return _pagina_simples("Administração", corpo, 980)


def _ler_form(handler, limite=8000):
    tam = min(int(handler.headers.get("Content-Length") or 0), limite)
    d = urllib.parse.parse_qs(handler.rfile.read(tam).decode("utf-8", "replace"))
    return {k: v[0] for k, v in d.items()}


def _html(handler, corpo, code=200, cookie=None):
    dados = corpo.encode("utf-8")
    handler.send_response(code)
    handler.send_header("Content-Type", "text/html; charset=utf-8")
    handler.send_header("Content-Length", str(len(dados)))
    handler.send_header("Cache-Control", "no-store")
    if cookie:
        handler.send_header("Set-Cookie", cookie)
    handler.end_headers()
    handler.wfile.write(dados)


# ===== Pagamento das assinaturas (Asaas). No Render: ASAAS_KEY (chave de API, só no servidor) =====
PRECO_MENSAL = float(os.environ.get("PRECO_MENSAL", "79.90") or 79.90)
PRECO_FUNDADOR = float(os.environ.get("PRECO_FUNDADOR", "59.90") or 59.90)
PRECO_ANUAL = float(os.environ.get("PRECO_ANUAL", "799.00") or 799.0)
VAGAS_FUNDADOR = int(os.environ.get("VAGAS_FUNDADOR", "20") or 20)
_asaas_log = []


def _asaas_ligado():
    return bool(os.environ.get("ASAAS_KEY", "").strip())


def _asaas(metodo, caminho, corpo=None):
    """Chama a API do Asaas. caminho ex.: '/customers'. Erros do Asaas viram ValueError com a explicação deles."""
    base = (os.environ.get("ASAAS_URL") or "https://api.asaas.com/v3").rstrip("/")
    req = urllib.request.Request(base + caminho, method=metodo,
                                 data=json.dumps(corpo).encode("utf-8") if corpo is not None else None,
                                 headers={"access_token": os.environ.get("ASAAS_KEY", "").strip(), "Content-Type": "application/json",
                                          "Accept": "application/json", "User-Agent": "SigaLicita"})
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            erros = json.loads(e.read() or b"{}").get("errors") or []
            msg = "; ".join(x.get("description", "") for x in erros if x.get("description"))
        except Exception:
            msg = ""
        raise ValueError(msg or f"o Asaas respondeu {e.code}")


def _brl(v):
    return ("R$ %.2f" % v).replace(".", ",")


def _vaga_fundador():
    """Os primeiros assinantes que pagam ficam com o preço de fundador para sempre."""
    try:
        return sum(1 for u in contas_listar() if u.get("pago_ate") and u.get("email") != _email_dono()) < VAGAS_FUNDADOR
    except Exception:
        return False


def _asaas_cliente(u, doc):
    """Acha (pelo e-mail) ou cria o cliente no Asaas. Devolve o id."""
    r = _asaas("GET", "/customers?externalReference=" + urllib.parse.quote(u["email"]))
    if r.get("data"):
        cid = r["data"][0]["id"]
        if doc and _so_numeros(r["data"][0].get("cpfCnpj")) != doc:
            _asaas("POST", "/customers/" + cid, {"cpfCnpj": doc})
        return cid
    return _asaas("POST", "/customers", {"name": u.get("empresa") or u.get("nome") or u["email"], "cpfCnpj": doc, "email": u["email"],
                                         "externalReference": u["email"]})["id"]


def _asaas_assinatura_ativa(cid):
    r = _asaas("GET", "/subscriptions?status=ACTIVE&customer=" + cid)
    return (r.get("data") or [None])[0]


def _asaas_fatura_aberta(sid):
    """Primeira fatura ainda não paga da assinatura (para pagar ou pegar a 2ª via)."""
    for st in ("OVERDUE", "PENDING"):
        r = _asaas("GET", f"/subscriptions/{sid}/payments?status={st}")
        if r.get("data"):
            return sorted(r["data"], key=lambda x: x.get("dueDate") or "")[0]
    return None


def asaas_assinar(u, plano, doc):
    """Cria (ou reaproveita) a assinatura e devolve o link da fatura para pagar."""
    doc = _so_numeros(doc)
    if len(doc) not in (11, 14):
        raise ValueError("Informe um CPF (11 números) ou CNPJ (14 números) para a cobrança.")
    cid = _asaas_cliente(u, doc)
    sub = _asaas_assinatura_ativa(cid)
    if not sub:
        anual = plano == "anual"
        valor = PRECO_ANUAL if anual else (PRECO_FUNDADOR if _vaga_fundador() else PRECO_MENSAL)
        hoje = _hoje_br()
        # quem ainda está no teste grátis só paga a primeira no fim do teste (pode pagar antes, se quiser)
        teste = str(u.get("teste_ate") or "")[:10] if u.get("status") == "teste" else ""
        sub = _asaas("POST", "/subscriptions", {"customer": cid, "billingType": "UNDEFINED", "value": valor,
                                                "nextDueDate": teste if teste > hoje else hoje, "cycle": "YEARLY" if anual else "MONTHLY",
                                                "description": "SigaLicita - assinatura " + ("anual" if anual else "mensal"),
                                                "externalReference": u["email"]})
    fat = _asaas_fatura_aberta(sub["id"])
    if not fat or not fat.get("invoiceUrl"):
        raise ValueError("A assinatura foi criada, mas a fatura ainda não apareceu. Tente de novo em 1 minuto.")
    return fat["invoiceUrl"]


def asaas_cancelar(u):
    r = _asaas("GET", "/customers?externalReference=" + urllib.parse.quote(u["email"]))
    for c in r.get("data") or []:
        sub = _asaas_assinatura_ativa(c["id"])
        if sub:
            _asaas("DELETE", "/subscriptions/" + sub["id"])
    conta_mudar(u["email"], {"status": "cancelado"})


def _asaas_email(cid):
    c = _asaas("GET", "/customers/" + cid)
    return str(c.get("externalReference") or c.get("email") or "").strip().lower()


def _asaas_registrar(txt):
    _asaas_log.insert(0, time.strftime("%d/%m %H:%M ") + txt)
    del _asaas_log[30:]


def asaas_aviso(evento, corpo):
    """Recebe os avisos do Asaas (webhook). Confere tudo direto no Asaas antes de mudar a conta."""
    pg = corpo.get("payment") or {}
    if evento in ("PAYMENT_CONFIRMED", "PAYMENT_RECEIVED") and pg.get("id"):
        p = _asaas("GET", "/payments/" + pg["id"])
        if p.get("status") not in ("CONFIRMED", "RECEIVED", "RECEIVED_IN_CASH"):
            return
        email = _asaas_email(p["customer"])
        u = conta_buscar(email, fresco=True)
        if not u:
            return _asaas_registrar(f"pagamento de {email} sem conta no site")
        anual = False
        if p.get("subscription"):
            anual = _asaas("GET", "/subscriptions/" + p["subscription"]).get("cycle") == "YEARLY"
        # pago até: vencimento desta fatura + 1 ciclo (repetir o aviso não soma de novo)
        # até o fim do dia (horário de Brasília) do vencimento + 1 ciclo
        fim = _quando(str(p.get("dueDate") or "")[:10]) + (366 if anual else 31) * 86400 + 27 * 3600 - 60
        antes = _quando(u.get("pago_ate"))
        fim = max(fim, antes)
        if fim > antes + 3600:  # pagamento novo (o mesmo aviso repetido não manda o e-mail de novo)
            _em_fundo(email_pagamento, u, fim, float(p.get("value") or 0))
        conta_mudar(email, {"status": "ativo", "plano": "anual" if anual else "mensal",
                            "pago_ate": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(fim))})
        _asaas_registrar(f"pagou: {email} ({_brl(float(p.get('value') or 0))}) · liberado até {_data_br(fim)}")
    elif evento in ("SUBSCRIPTION_DELETED", "SUBSCRIPTION_INACTIVATED"):
        sid = (corpo.get("subscription") or {}).get("id")
        if sid:
            sub = _asaas("GET", "/subscriptions/" + sid)
            if sub.get("deleted") or sub.get("status") != "ACTIVE":
                email = _asaas_email(sub["customer"])
                if conta_buscar(email, fresco=True):
                    conta_mudar(email, {"status": "cancelado"})
                    _asaas_registrar(f"cancelou: {email} (usa até o fim do período pago)")
    elif evento == "PAYMENT_OVERDUE" and pg.get("customer"):
        _asaas_registrar(f"fatura vencida: {_asaas_email(pg['customer'])}")


def tratar_asaas_webhook(handler):
    token = os.environ.get("ASAAS_WEBHOOK_TOKEN", "").strip()
    if token and not hmac.compare_digest(handler.headers.get("asaas-access-token") or "", token):
        handler.send_response(401)
        handler.send_header("Content-Length", "0")
        handler.end_headers()
        return
    tam = min(int(handler.headers.get("Content-Length") or 0), 200_000)
    try:
        corpo = json.loads(handler.rfile.read(tam).decode("utf-8") or "{}")
        asaas_aviso(corpo.get("event", ""), corpo)
    except Exception as e:
        _asaas_registrar("ERRO no aviso do Asaas: " + erro_txt(e)[:120])
    # responde 200 sempre: se der erro o Asaas pausa a fila de avisos; o erro fica no Admin
    handler.send_response(200)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", "11")
    handler.end_headers()
    handler.wfile.write(b'{"ok":true}')


def pagina_assinar(u, erro=""):
    from html import escape as e
    fundador = _vaga_fundador()
    mensal = PRECO_FUNDADOR if fundador else PRECO_MENSAL
    doc = _cnpj_fmt(u.get("cnpj")) if u.get("cnpj") else ""
    teste = _situacao(u)
    aviso_teste = (f'<p class="sub" style="margin-top:10px">Você ainda está no teste grátis: a primeira cobrança vence no fim do teste. Pode pagar antes, se preferir.</p>'
                   if teste["cod"] == "teste" else "")
    return _pagina_simples("Assinar", f"""<h2>Assinar o SigaLicita</h2>
<p class="sub">Escolha o plano. O pagamento é feito no Asaas, com Pix, boleto ou cartão.</p>
{f'<div class="erro">{e(erro)}</div>' if erro else ''}
<form method="post" action="/assinar">
<label class="plano"><input type="radio" name="plano" value="mensal" checked><span><b>Mensal · {_brl(mensal)}/mês</b>
{f'<small>🎁 Preço de fundador: fica {_brl(mensal)} para sempre (de {_brl(PRECO_MENSAL)}) · restam poucas vagas</small>' if fundador else '<small>Cancele quando quiser</small>'}</span></label>
<label class="plano"><input type="radio" name="plano" value="anual"><span><b>Anual · {_brl(PRECO_ANUAL)}/ano</b><small>Equivale a {_brl(PRECO_ANUAL / 12)}/mês · pagamento único por ano</small></span></label>
<label for="doc" style="margin-top:14px">CPF ou CNPJ para a cobrança</label>
<input id="doc" name="doc" inputmode="numeric" value="{e(doc)}" placeholder="000.000.000-00 ou 00.000.000/0000-00" required>
<button type="submit">Ir para o pagamento</button>
</form>{aviso_teste}
<p class="sub" style="margin-top:12px;font-size:12.5px">Emitimos recibo de pagamento. A assinatura renova sozinha e pode ser cancelada a qualquer momento em Minha conta.</p>
<a class="bt2 sec" href="/minha-conta">Voltar</a>""")


# ===== E-mails para os assinantes (boas-vindas, pagamento confirmado)
def _email_modelo(titulo, paragrafos, botao=None, rodape=""):
    from html import escape as e
    ps = "".join(f'<p style="font-size:15px;line-height:1.55;margin:0 0 14px">{x}</p>' for x in paragrafos)
    bt = (f'<p style="margin:22px 0"><a href="{e(botao[1])}" style="background:#1a3f9e;color:#fff;text-decoration:none;font-weight:bold;'
          f'padding:12px 22px;border-radius:8px;display:inline-block">{e(botao[0])}</a></p>') if botao else ""
    return f"""<div style="font-family:Arial,sans-serif;max-width:540px;margin:0 auto;color:#132033">
<img src="https://sigalicita.com.br/logo-email.png" alt="SigaLicita" width="180" style="display:block;margin:10px 0 20px">
<h2 style="font-size:20px;margin:0 0 14px">{e(titulo)}</h2>{ps}{bt}
<p style="font-size:12.5px;color:#7a889e;line-height:1.5;border-top:1px solid #d8e0eb;padding-top:12px;margin-top:24px">{rodape or 'SigaLicita · sigalicita.com.br'}</p></div>"""


def _em_fundo(func, *args):
    def rodar():
        try:
            func(*args)
        except Exception as ex:
            print("e-mail não enviado:", erro_txt(ex))
    threading.Thread(target=rodar, daemon=True).start()


def email_boas_vindas(u):
    from html import escape as e
    nome = e((u.get("nome") or "").split(" ")[0] or "tudo bem")
    fim = time.strftime("%d/%m/%Y", time.gmtime(_quando(u.get("teste_ate")) - 3 * 3600)) if u.get("teste_ate") else ""
    html = _email_modelo(f"Bem-vindo ao SigaLicita, {nome}!", [
        f"Sua conta foi criada e o seu <b>teste grátis de {DIAS_TESTE} dias</b> já começou{f' (válido até {fim})' if fim else ''}.",
        f"Para acessar, entre em <a href=\"https://sigalicita.com.br\" style=\"color:#1a3f9e\">sigalicita.com.br</a> usando o e-mail <b>{e(u['email'])}</b>"
        + (" ou o botão <b>Entrar com Google</b>." if u.get("google") else " e a senha que você cadastrou."),
        "<b>Primeiro passo:</b> crie seus <b>Alertas</b> com palavras-chave dos produtos ou serviços que sua empresa oferece. Todas as manhãs, enviaremos para você as novas licitações da sua área de atuação.",
        "Esqueceu a senha? Na tela de login, clique em <b>Esqueci minha senha</b>."],
        ("Criar meus alertas", "https://sigalicita.com.br/alertas"))
    enviar_email("Bem-vindo ao SigaLicita! Seu teste grátis começou", html, u["email"])


def email_pagamento(u, fim, valor):
    from html import escape as e
    nome = e((u.get("nome") or "").split(" ")[0] or "tudo bem")
    html = _email_modelo("Pagamento confirmado ✓", [
        f"Olá, {nome}! Recebemos o seu pagamento de <b>{_brl(valor)}</b>. Obrigado!",
        f"Seu acesso ao SigaLicita está liberado até <b>{_data_br(fim)}</b>. A próxima cobrança será enviada por e-mail perto do vencimento.",
        "O recibo do pagamento será enviado pelo Asaas, nosso sistema de cobrança."],
        ("Abrir o SigaLicita", "https://sigalicita.com.br"),
        "Para gerenciar sua assinatura ou cancelar, acesse <b>Minha conta</b> no SigaLicita.<br>SigaLicita · sigalicita.com.br")
    enviar_email("SigaLicita: pagamento confirmado", html, u["email"])


# ===== Esqueci minha senha: link por e-mail, vale 1 hora e só uma vez (deixa de valer quando a senha muda)
def _link_senha(u, validade=3600):
    exp = str(int(time.time()) + validade)
    em = base64.urlsafe_b64encode(u["email"].encode()).decode().rstrip("=")
    ass = hmac.new(_segredo_sessao(), f"senha|{u['email']}|{exp}|{u.get('senha') or ''}".encode(), hashlib.sha256).hexdigest()[:40]
    return f"{em}.{exp}.{ass}"


def _conta_do_link(t):
    try:
        em, exp, ass = str(t or "").split(".")
        email = base64.urlsafe_b64decode(em + "=" * (-len(em) % 4)).decode()
        if int(exp) < time.time():
            return None
        u = conta_buscar(email, fresco=True)
        if not u:
            return None
        certo = hmac.new(_segredo_sessao(), f"senha|{u['email']}|{exp}|{u.get('senha') or ''}".encode(), hashlib.sha256).hexdigest()[:40]
        return u if hmac.compare_digest(certo, ass) else None
    except Exception:
        return None


def _email_senha(u, link):
    from html import escape as e
    nome = e((u.get("nome") or "").split(" ")[0] or "tudo bem")
    return f"""<div style="font-family:Arial,sans-serif;max-width:520px;margin:0 auto;color:#132033">
<img src="https://sigalicita.com.br/logo-email.png" alt="SigaLicita" width="180" style="display:block;margin:10px 0 18px">
<p style="font-size:16px">Olá, {nome}!</p>
<p style="font-size:15px;line-height:1.5">Recebemos um pedido para criar uma nova senha no SigaLicita. Clique no botão abaixo (o link vale por 1 hora):</p>
<p style="margin:22px 0"><a href="{e(link)}" style="background:#1a3f9e;color:#fff;text-decoration:none;font-weight:bold;padding:12px 22px;border-radius:8px;display:inline-block">Criar nova senha</a></p>
<p style="font-size:13px;color:#526179;line-height:1.5">Se não foi você que pediu, pode ignorar este e-mail: sua senha continua a mesma.</p></div>"""


def pagina_esqueci(msg="", erro=""):
    from html import escape as e
    return _pagina_simples("Esqueci minha senha", f"""<h2>Esqueci minha senha</h2>
<p class="sub">Informe o e-mail da sua conta. Vamos mandar um link para você criar uma senha nova.</p>
{f'<div class="ok">{e(msg)}</div>' if msg else ''}{f'<div class="erro">{e(erro)}</div>' if erro else ''}
<form method="post" action="/esqueci"><label for="email">E-mail</label><input id="email" name="email" type="email" placeholder="seu@email.com" autocomplete="username" required>
<button type="submit">Mandar o link</button></form>
<p class="pe"><a href="/entrar">Voltar para entrar</a></p>""")


def pagina_nova_senha(t, erro=""):
    from html import escape as e
    return _pagina_simples("Nova senha", f"""<h2>Criar nova senha</h2>
<p class="sub">Escolha uma senha nova com pelo menos 8 caracteres.</p>
{f'<div class="erro">{e(erro)}</div>' if erro else ''}
<form method="post" action="/nova-senha"><input type="hidden" name="t" value="{e(t)}">
<label for="s1">Nova senha</label><input id="s1" name="s1" type="password" minlength="8" autocomplete="new-password" required>
<label for="s2" style="margin-top:12px">Repita a nova senha</label><input id="s2" name="s2" type="password" minlength="8" autocomplete="new-password" required>
<button type="submit">Salvar nova senha</button></form>""")


_esqueci_pedidos = {}


def _tratar_senha(handler):
    caminho = urllib.parse.urlparse(handler.path).path
    if caminho == "/esqueci":
        if handler.command == "GET":
            _html(handler, pagina_esqueci())
            return True
        email = _ler_form(handler).get("email", "").strip().lower()
        ok = "Se esse e-mail tiver conta no SigaLicita, o link chega em alguns minutos. Olhe também a caixa de spam."
        agora = time.time()
        pedidos = [x for x in _esqueci_pedidos.get(email, []) if agora - x < 3600]
        if len(pedidos) >= 3:  # no máximo 3 e-mails por hora para o mesmo endereço
            _html(handler, pagina_esqueci(ok))
            return True
        _esqueci_pedidos[email] = pedidos + [agora]
        try:
            u = conta_buscar(email, fresco=True)
            if u and email != _email_dono():
                link = "https://" + (_host(handler) or "sigalicita.com.br") + "/nova-senha?t=" + _link_senha(u)
                enviar_email("SigaLicita: crie sua nova senha", _email_senha(u, link), email)
        except Exception:
            _html(handler, pagina_esqueci(erro="Não consegui mandar o e-mail agora. Tente de novo em alguns minutos."))
            return True
        _html(handler, pagina_esqueci(ok))
        return True
    # /nova-senha
    if handler.command == "GET":
        t = urllib.parse.parse_qs(urllib.parse.urlparse(handler.path).query).get("t", [""])[0]
        if not _conta_do_link(t):
            _html(handler, pagina_esqueci(erro="Esse link já foi usado ou venceu (vale 1 hora). Peça um novo abaixo."))
            return True
        _html(handler, pagina_nova_senha(t))
        return True
    d = _ler_form(handler)
    u = _conta_do_link(d.get("t"))
    if not u:
        _html(handler, pagina_esqueci(erro="Esse link já foi usado ou venceu (vale 1 hora). Peça um novo abaixo."))
        return True
    if len(d.get("s1", "")) < 8:
        _html(handler, pagina_nova_senha(d.get("t", ""), "A senha precisa ter pelo menos 8 caracteres."))
        return True
    if d.get("s1") != d.get("s2"):
        _html(handler, pagina_nova_senha(d.get("t", ""), "As duas senhas não estão iguais."))
        return True
    conta_mudar(u["email"], {"senha": _cifrar(d["s1"])})
    _redirecionar(handler, "/", _cookie_conta(handler, u["email"]))
    return True


# ===== Atendimento: conversa do assinante com a dona dentro do site (tabela suporte no Supabase)
_sup_aviso = {}
_sup_envios = {}


def suporte_msgs(email, desde=0):
    return _sb("GET", "suporte?usuario=eq." + urllib.parse.quote(email) + f"&id=gt.{int(desde)}&order=id.asc&select=id,de,texto,criado,lida")


def suporte_marcar_lidas(email, de):
    _sb("PATCH", "suporte?usuario=eq." + urllib.parse.quote(email) + f"&de=eq.{de}&lida=eq.false", {"lida": True}, "return=minimal")


def suporte_novas(email=None):
    """Assinante: respostas da dona ainda não lidas. Dona (email=None): mensagens de clientes não lidas."""
    if email:
        r = _sb("GET", "suporte?usuario=eq." + urllib.parse.quote(email) + "&de=eq.dona&lida=eq.false&select=id")
    else:
        r = _sb("GET", "suporte?de=eq.cliente&lida=eq.false&select=id")
    return len(r or [])


def suporte_conversas():
    r = _sb("GET", "suporte?select=id,usuario,de,texto,criado,lida&order=id.desc&limit=2000") or []
    conv = {}
    for m in r:
        c = conv.setdefault(m["usuario"], {"usuario": m["usuario"], "ultima": m, "novas": 0})
        if m["id"] > c["ultima"]["id"]:
            c["ultima"] = m
        if m["de"] == "cliente" and not m.get("lida"):
            c["novas"] += 1
    nomes = {}
    try:
        nomes = {u["email"]: (u.get("nome") or "", u.get("empresa") or "") for u in contas_listar()}
    except Exception:
        pass
    lista = []
    for c in conv.values():
        n, emp = nomes.get(c["usuario"], ("", ""))
        lista.append({"usuario": c["usuario"], "nome": n, "empresa": emp, "novas": c["novas"],
                      "texto": c["ultima"]["texto"][:120], "de": c["ultima"]["de"], "criado": c["ultima"]["criado"], "id": c["ultima"]["id"]})
    return sorted(lista, key=lambda x: (-(x["novas"] > 0), -x["id"]))


def suporte_enviar(email, de, texto):
    texto = str(texto or "").strip()[:2000]
    if not texto:
        raise ValueError("Escreva a mensagem.")
    agora = time.time()
    if de == "cliente":
        envios = [x for x in _sup_envios.get(email, []) if agora - x < 3600]
        if len(envios) >= 30:
            raise ValueError("Muitas mensagens em pouco tempo. Aguarde um pouco, por favor.")
        _sup_envios[email] = envios + [agora]
    _sb("POST", "suporte", {"usuario": email, "de": de, "texto": texto, "lida": False}, "return=minimal")
    if de == "cliente" and agora - _sup_aviso.get(email, 0) > 1800:  # avisa a dona por e-mail (no máximo 1 aviso a cada 30 min por conversa)
        _sup_aviso[email] = agora
        u = conta_buscar(email) or {}
        quem = (u.get("nome") or email) + (f" ({u.get('empresa')})" if u.get("empresa") else "")
        from html import escape as e
        html = _email_modelo("Nova mensagem no SigaChat", [f"<b>{e(quem)}</b> escreveu:", f"<i>“{e(texto[:500])}”</i>"],
                             ("Responder no SigaLicita", "https://sigalicita.com.br/atendimento?c=" + urllib.parse.quote(email)))
        _em_fundo(enviar_email, "SigaLicita: nova mensagem de " + (u.get("nome") or email), html, None)


def tratar_api_suporte(handler, metodo):
    """/api/suporte (GET conversa, POST enviar), /api/suporte/novas, /api/suporte/conversas."""
    u = urllib.parse.urlparse(handler.path)
    q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
    c = _conta(handler) or {}
    dona = bool(c.get("dona"))
    resp = lambda code, obj: handler._send(code, json.dumps(obj, ensure_ascii=False), "application/json; charset=utf-8")
    if not _sb_ligado():
        return resp(503, {"erro": "Atendimento indisponível."})
    try:
        if u.path == "/api/suporte/novas":
            return resp(200, {"n": suporte_novas(None if dona else c["email"])})
        if u.path == "/api/suporte/conversas":
            return resp(200, suporte_conversas()) if dona else resp(403, {"erro": "só a dona"})
        email = (q.get("usuario") or "").strip().lower() if dona else c["email"]
        if metodo == "POST":
            tam = min(int(handler.headers.get("Content-Length") or 0), 10000)
            d = json.loads(handler.rfile.read(tam).decode("utf-8") or "{}")
            if dona:
                email = str(d.get("usuario") or "").strip().lower()
            if not email:
                return resp(400, {"erro": "conversa não informada"})
            suporte_enviar(email, "dona" if dona else "cliente", d.get("texto"))
            return resp(200, {"ok": True})
        if not email:
            return resp(400, {"erro": "conversa não informada"})
        msgs = suporte_msgs(email, int(q.get("desde") or 0))
        if any(m["de"] == ("cliente" if dona else "dona") and not m.get("lida") for m in msgs):
            suporte_marcar_lidas(email, "cliente" if dona else "dona")
        return resp(200, {"msgs": msgs})
    except ValueError as e:
        return resp(400, {"erro": str(e)})
    except Exception as e:
        return resp(502, {"erro": "Não consegui falar com o banco: " + erro_txt(e)[:100]})


# ===== Termos de uso e Política de privacidade
CONTATO_EMAIL = os.environ.get("CONTATO_EMAIL", "").strip()  # e-mail de contato dos Termos: definido no Render
ATUALIZADO_TERMOS = "30/11/2026"


def _contato_html():
    c = CONTATO_EMAIL
    return f'<a href="mailto:{c}">{c}</a>' if c else "o atendimento do site (botão de conversa)"


def _texto_legal(titulo, secoes):
    corpo = "".join(f"<h3>{t}</h3>" + "".join(f"<p>{p}</p>" for p in ps) for t, ps in secoes)
    return _pagina_simples(titulo, f"""<style>.box{{text-align:left}}.box h3{{font-size:15.5px;margin:22px 0 6px;color:#e8eef8}}.box p{{font-size:14px;line-height:1.6;color:#c4cede;margin:0 0 10px;text-align:left}}</style>
<h2>{titulo}</h2><p class="sub">Última atualização: {ATUALIZADO_TERMOS}</p>{corpo}
<p class="pe"><a href="/">Voltar para o SigaLicita</a></p>""", 760)


def pagina_termos():
    c = _contato_html()
    return _texto_legal("Termos de uso", [
        ("1. Quem somos", [f"O SigaLicita (sigalicita.com.br) é um serviço online oferecido por Rute Pereira da Silva, pessoa física, com sede em Brasília/DF. Contato: {c}.",
                           "Ao criar uma conta ou usar o SigaLicita, você concorda com estes Termos e com a nossa <a href=\"/privacidade\">Política de privacidade</a>."]),
        ("2. O que o SigaLicita faz", ["O SigaLicita ajuda empresas a encontrar licitações públicas: busca licitações com proposta em aberto, envia alertas diários por e-mail conforme as palavras escolhidas, mostra quanto o governo pagou por produtos e, com a extensão do Chrome, organiza as mensagens do pregoeiro das disputas que você acompanha.",
                                        "As informações vêm de fontes públicas, principalmente o PNCP (Portal Nacional de Contratações Públicas) e o Compras.gov.br. Não somos um órgão público e não temos ligação com essas plataformas."]),
        ("3. Confira sempre o edital", ["Fazemos o possível para mostrar dados corretos e atualizados, mas eles dependem dos portais públicos, que podem atrasar, ficar fora do ar ou conter erros. Por isso, <b>confira sempre o edital e as informações no portal oficial</b> antes de participar de uma licitação.",
                                        "O SigaLicita não garante que todas as licitações serão encontradas, nem que os alertas e mensagens chegarão a tempo. Prazos, propostas, documentos e lances são de responsabilidade de cada participante."]),
        ("4. Conta e acesso", ["Para usar o SigaLicita você cria uma conta com e-mail e senha (ou com o Google). Mantenha sua senha em segredo: o acesso é pessoal e não pode ser compartilhado com outras pessoas ou empresas.",
                               "Você é responsável pelas informações que cadastrar e pelo que for feito com a sua conta."]),
        ("5. Teste grátis, planos e pagamento", [f"Toda conta nova tem <b>{DIAS_TESTE} dias de teste grátis</b>, sem precisar de cartão. Depois disso, para continuar usando, é preciso assinar um plano.",
                                                 "Os preços ficam na página Assinar. A assinatura <b>renova automaticamente</b> a cada mês (plano mensal) ou ano (plano anual), até você cancelar. Quem assina com preço promocional (como o preço de fundador) mantém esse valor enquanto a assinatura continuar ativa.",
                                                 "As cobranças são feitas pelo Asaas, que aceita Pix, boleto e cartão. O SigaLicita não recebe nem guarda dados do seu cartão. É emitido <b>recibo de pagamento</b>.",
                                                 "Se o pagamento atrasar, o acesso continua por até 3 dias. Depois disso, fica bloqueado até o pagamento ser feito. Seus alertas e dados ficam guardados."]),
        ("6. Cancelamento e reembolso", ["Você pode cancelar quando quiser, em <b>Minha conta</b>. Após cancelar, o acesso continua até o fim do período já pago e não haverá novas cobranças.",
                                         "Se você se arrepender da primeira contratação, pode pedir o reembolso integral em até 7 dias depois do pagamento (direito de arrependimento, art. 49 do Código de Defesa do Consumidor), pelo contato informado no item 1. Fora desse caso, não há devolução proporcional de períodos já pagos."]),
        ("7. Uso correto", ["Não é permitido: revender ou repassar o acesso; compartilhar a conta; copiar o conteúdo do site em massa por meios automáticos; tentar burlar a segurança ou atrapalhar o funcionamento do site.",
                            "Se isso acontecer, a conta pode ser suspensa ou encerrada."]),
        ("8. Extensão do Chrome", ["A extensão “SigaLicita – Mensagens do Pregoeiro” lê, no seu próprio navegador, as páginas do Compras.gov.br que você abre, para organizar as mensagens, os itens e a sua posição nas disputas. Ela não envia lances, não preenche nada por você e não guarda sua senha do Compras.gov.br."]),
        ("9. Limite de responsabilidade", ["O SigaLicita é uma ferramenta de apoio. Não nos responsabilizamos por perdas decorrentes de licitações não encontradas, informações erradas vindas dos portais públicos, mensagens não recebidas, instabilidade da internet ou dos portais, nem por decisões tomadas com base nas informações do site.",
                                           "Em qualquer caso, a responsabilidade do SigaLicita fica limitada ao valor pago pelo usuário nos últimos 3 meses."]),
        ("10. Mudanças no serviço e nestes Termos", ["Podemos melhorar, mudar ou encerrar funcionalidades. Se estes Termos ou os preços mudarem, avisaremos por e-mail com antecedência. Mudanças de preço só valem a partir da renovação seguinte."]),
        ("11. Lei e foro", ["Estes Termos seguem as leis do Brasil. Fica eleito o foro de Brasília/DF, ressalvado o direito do consumidor de usar o foro do seu domicílio."]),
    ])


def pagina_privacidade():
    c = _contato_html()
    return _texto_legal("Política de privacidade", [
        ("1. Quem cuida dos seus dados", [f"Esta Política explica como o SigaLicita (sigalicita.com.br), oferecido por Rute Pereira da Silva, de Brasília/DF, trata os seus dados pessoais, de acordo com a Lei Geral de Proteção de Dados (LGPD, Lei 13.709/2018). Contato para assuntos de privacidade: {c}."]),
        ("2. Quais dados coletamos", ["<b>Cadastro:</b> nome, e-mail, CNPJ e razão social da empresa (a razão social é preenchida automaticamente com dados públicos da Receita Federal) e sua senha, guardada de forma cifrada (nem nós conseguimos ler).",
                                      "<b>Login com Google:</b> se você entrar pelo Google, recebemos apenas seu nome e e-mail.",
                                      "<b>Uso do serviço:</b> os alertas que você cria (palavras, estados, categorias) e a data do último e-mail enviado.",
                                      "<b>Pagamento:</b> CPF ou CNPJ de cobrança e a situação da assinatura. Os dados de pagamento (cartão, Pix, boleto) ficam com o Asaas; não recebemos nem guardamos dados de cartão.",
                                      "<b>No seu navegador:</b> as licitações salvas em Oportunidades e as mensagens lidas pela extensão do Chrome ficam guardadas no seu próprio computador, não nos nossos servidores."]),
        ("3. Para que usamos", ["Criar e manter sua conta; mandar os alertas diários e os e-mails da conta (boas-vindas, troca de senha, pagamento); cobrar e controlar a assinatura; dar suporte; cumprir obrigações legais; e proteger o site contra fraudes e abusos.",
                                "Não vendemos seus dados e não usamos seus dados para propaganda de terceiros."]),
        ("4. Com quem compartilhamos", ["Só com os serviços necessários para o SigaLicita funcionar: <b>Render</b> (hospedagem do site), <b>Supabase</b> (banco de dados), <b>Resend</b> (envio de e-mails), <b>Asaas</b> (cobranças), <b>Google</b> (login, se você escolher) e <b>BrasilAPI</b> (consulta pública do CNPJ ao criar a conta). Alguns desses serviços podem guardar dados fora do Brasil, com proteções adequadas.",
                                        "Também podemos informar dados quando a lei ou uma autoridade exigir."]),
        ("5. Cookies", ["Usamos apenas os cookies necessários para manter você conectado. Não usamos cookies de propaganda nem de rastreamento."]),
        ("6. Por quanto tempo guardamos", ["Enquanto a sua conta existir. Se você pedir a exclusão, apagamos seus dados em até 30 dias, exceto os que a lei manda guardar (como registros de pagamento)."]),
        ("7. Seus direitos", [f"Você pode, a qualquer momento: confirmar se tratamos seus dados, ter acesso a eles, corrigir dados errados, pedir a exclusão da conta e dos dados, e tirar dúvidas sobre como os usamos. Basta escrever para {c}. Respondemos em até 15 dias."]),
        ("8. Segurança", ["O site usa conexão segura (HTTPS), as senhas são guardadas cifradas e o acesso aos dados é restrito. Nenhum sistema é 100% seguro: se acontecer algum incidente que possa afetar você, avisaremos."]),
        ("9. Mudanças nesta Política", ["Se esta Política mudar de forma importante, avisaremos por e-mail. A data da última atualização fica no alto da página."]),
    ])


# ===== Página de apresentação (visitante sem login em sigalicita.com.br)
_landing_cache = [0, ""]


def pagina_landing():
    if time.time() - _landing_cache[0] < 600 and _landing_cache[1]:
        return _landing_cache[1]
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "landing.html"), encoding="utf-8") as f:
        h = f.read()
    base = _pagina_entrar("/")
    i = base.find('<link rel="icon"')
    icones = base[i:base.index("<style>")] if i != -1 else ""
    fundador = _sb_ligado() and _vaga_fundador()
    mensal = PRECO_FUNDADOR if fundador else PRECO_MENSAL
    h = (h.replace("{{ICONES}}", icones).replace("{{LOGO}}", LOGO_ENTRAR)
         .replace("{{MENSAL}}", _brl(mensal)).replace("{{ANUAL}}", _brl(PRECO_ANUAL)).replace("{{ANUAL_MES}}", _brl(PRECO_ANUAL / 12))
         .replace("{{FITA}}", f'<div class="fita">🎁 Preço de fundador · só {VAGAS_FUNDADOR} vagas</div>' if fundador else "")
         .replace("{{DE}}", f"<s>{_brl(PRECO_MENSAL)}</s> · preço garantido enquanto for assinante" if fundador else "cancele quando quiser"))
    _landing_cache[:] = [time.time(), h]
    return h


def _tratar_contas(handler):
    """Páginas de conta: /criar-conta, /minha-conta, /assinar, /admin. Devolve True se tratou."""
    caminho = urllib.parse.urlparse(handler.path).path
    if caminho in ("/esqueci", "/nova-senha") and _sb_ligado():
        return _tratar_senha(handler)
    if caminho not in ("/criar-conta", "/minha-conta", "/assinar", "/admin", "/termos", "/privacidade"):
        return False
    if caminho in ("/termos", "/privacidade"):
        _html(handler, pagina_termos() if caminho == "/termos" else pagina_privacidade())
        return True
    if not _sb_ligado():
        _html(handler, _pagina_simples("Contas", '<div class="erro">As contas ainda não estão ligadas (falta o banco de dados).</div>'))
        return True
    if caminho == "/criar-conta":
        if handler.command == "GET":
            _html(handler, pagina_criar_conta())
            return True
        d = _ler_form(handler)
        try:
            if not d.get("aceite"):
                raise ValueError("É preciso aceitar os Termos de uso e a Política de privacidade.")
            conta_criar(d.get("nome"), d.get("cnpj"), d.get("empresa"), d.get("email"), d.get("senha"))
        except ValueError as ex:
            _html(handler, pagina_criar_conta(str(ex), d))
            return True
        except Exception as ex:
            _html(handler, pagina_criar_conta("Não consegui criar a conta agora. Tente de novo em instantes.", d))
            return True
        _redirecionar(handler, "/", _cookie_conta(handler, d["email"].strip().lower()))
        return True
    c = _conta(handler)
    if not c:
        _redirecionar(handler, "/entrar?volta=" + urllib.parse.quote(caminho))
        return True
    if caminho == "/admin":
        if not c.get("dona"):
            _html(handler, _pagina_simples("Administração", '<div class="erro">Só a administradora pode ver esta página.</div>'), 403)
            return True
        aviso = ""
        if handler.command == "POST":
            d = _ler_form(handler)
            email, acao = d.get("email", ""), d.get("acao", "")
            u = conta_buscar(email, fresco=True)
            if u:
                if acao == "mais7":
                    base = max(time.time(), _quando(u.get("teste_ate")))
                    conta_mudar(email, {"status": "teste", "teste_ate": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(base + 7 * 86400))})
                    aviso = f"{email}: +7 dias de teste."
                elif acao == "pago30":
                    base = max(time.time(), _quando(u.get("pago_ate")))
                    conta_mudar(email, {"status": "ativo", "pago_ate": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(base + 30 * 86400))})
                    aviso = f"{email}: pagamento de 30 dias registrado."
                elif acao == "bloquear":
                    conta_mudar(email, {"status": "bloqueado"})
                    aviso = f"{email}: bloqueado."
                elif acao == "liberar":
                    conta_mudar(email, {"status": "ativo", "pago_ate": u.get("pago_ate") or _data_iso(30)})
                    aviso = f"{email}: liberado."
        _html(handler, pagina_admin(aviso))
        return True
    if c.get("dona"):
        _html(handler, _pagina_simples("Minha conta", "<h2>Minha conta</h2><p class='sub'>Você é a dona do SigaLicita: acesso completo, sem cobrança.</p><a class='bt2' href='/admin'>Ir para a Administração</a><a class='bt2 sec' href='/'>Voltar para o SigaLicita</a><p class='pe'><a href='/sair'>Sair</a></p>"))
        return True
    if caminho == "/assinar":
        if not _asaas_ligado():
            _html(handler, _pagina_simples("Assinar", "<h2>Assinar o SigaLicita</h2><p class='sub'>O pagamento online está sendo ligado. Enquanto isso, fale com a gente que liberamos sua assinatura.</p><a class='bt2 sec' href='/minha-conta'>Voltar</a>"))
            return True
        u = conta_buscar(c["email"], fresco=True) or c
        if handler.command == "POST":
            d = _ler_form(handler)
            if d.get("acao") == "cancelar":
                try:
                    asaas_cancelar(u)
                    _html(handler, pagina_minha_conta(conta_buscar(c["email"], fresco=True) or u, "Assinatura cancelada. Você continua usando até o fim do período pago."))
                except Exception as ex:
                    _html(handler, pagina_minha_conta(u, "Não consegui cancelar agora: " + erro_txt(ex)[:120]))
                return True
            try:
                _redirecionar(handler, asaas_assinar(u, d.get("plano"), d.get("doc")))
            except ValueError as ex:
                _html(handler, pagina_assinar(u, str(ex)))
            except Exception as ex:
                _html(handler, pagina_assinar(u, "Não consegui falar com o Asaas agora. Tente de novo em instantes."))
            return True
        # já tem assinatura? vai direto para a fatura em aberto (2ª via)
        if u.get("status") in ("ativo", "cancelado") or u.get("pago_ate"):
            try:
                r = _asaas("GET", "/customers?externalReference=" + urllib.parse.quote(u["email"]))
                for cl in r.get("data") or []:
                    sub = _asaas_assinatura_ativa(cl["id"])
                    fat = sub and _asaas_fatura_aberta(sub["id"])
                    if fat and fat.get("invoiceUrl"):
                        _redirecionar(handler, fat["invoiceUrl"])
                        return True
                    if sub:
                        _html(handler, pagina_minha_conta(u, "Está tudo pago! A próxima fatura chega no seu e-mail perto do vencimento."))
                        return True
            except Exception:
                pass
        _html(handler, pagina_assinar(u))
        return True
    _html(handler, pagina_minha_conta(c))
    return True


def _barrar_sem_senha(handler, caminho):
    """Devolve True se respondeu (pediu a senha); False se pode seguir."""
    if caminho in ABERTOS_SEM_SENHA:
        return False
    c = _conta(handler)
    if c:
        if c.get("dona") or not _situacao(c)["bloqueado"]:
            return False
        if caminho.startswith("/api/"):  # assinatura vencida: só Minha conta
            corpo = '{"erro": "Sua assinatura venceu. Abra Minha conta para assinar."}'.encode()
            handler.send_response(402)
            handler.send_header("Content-Type", "application/json; charset=utf-8")
            handler.send_header("Content-Length", str(len(corpo)))
            handler.end_headers()
            handler.wfile.write(corpo)
        else:
            _redirecionar(handler, "/minha-conta")
        return True
    if caminho.startswith("/api/"):
        corpo = b'{"erro": "acesso restrito: entre com a senha"}'
        handler.send_response(401)
        handler.send_header("Content-Type", "application/json; charset=utf-8")
    else:
        corpo = _pagina_entrar(handler.path).encode("utf-8")
        handler.send_response(200)
        handler.send_header("Content-Type", "text/html; charset=utf-8")
    handler.send_header("Content-Length", str(len(corpo)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    handler.wfile.write(corpo)
    return True


def _redirecionar(handler, destino, cookie=None):
    handler.send_response(303)
    handler.send_header("Location", destino)
    for c in ([cookie] if isinstance(cookie, str) else (cookie or [])):
        handler.send_header("Set-Cookie", c)
    handler.send_header("Content-Length", "0")
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()


def _tratar_entrar_sair(handler):
    """POST /entrar (confere a senha) e GET /sair. Devolve True se tratou."""
    caminho = urllib.parse.urlparse(handler.path).path
    if handler.command == "GET" and caminho == "/sair":
        _redirecionar(handler, "/", [_cookie_acesso(handler, "", 0), _cookie_conta(handler, "")])
        return True
    if handler.command == "GET" and caminho == "/entrar/google":
        _entrar_google(handler)
        return True
    if handler.command == "GET" and caminho == "/entrar":
        if _conta(handler) or not _senha_site():
            _redirecionar(handler, "/")
        else:
            corpo = _pagina_entrar("/").encode("utf-8")
            handler.send_response(200)
            handler.send_header("Content-Type", "text/html; charset=utf-8")
            handler.send_header("Content-Length", str(len(corpo)))
            handler.send_header("Cache-Control", "no-store")
            handler.end_headers()
            handler.wfile.write(corpo)
        return True
    if handler.command == "POST" and caminho == "/entrar":
        tam = min(int(handler.headers.get("Content-Length") or 0), 4000)
        dados = urllib.parse.parse_qs(handler.rfile.read(tam).decode("utf-8", "replace"))
        senha = (dados.get("senha") or [""])[0]
        usuario = (dados.get("usuario") or [""])[0].strip().lower()
        volta = _volta_segura((dados.get("volta") or ["/"])[0])
        u = None
        if not (_senha_site() and hmac.compare_digest(senha.strip(), _senha_site()) and (not _usuario_site() or hmac.compare_digest(usuario, _usuario_site()))):
            try:
                u = conta_buscar(usuario, fresco=True)
            except Exception:
                u = None
        if _senha_site() and hmac.compare_digest(senha.strip(), _senha_site()) and (not _usuario_site() or hmac.compare_digest(usuario, _usuario_site())):
            _redirecionar(handler, volta, _cookie_acesso(handler, _token_site(), 30 * 86400))
        elif u and u.get("senha") and _senha_confere(senha, u["senha"]):
            _redirecionar(handler, volta, _cookie_conta(handler, u["email"]))
        else:
            time.sleep(1.5)  # deixa tentativa por tentativa mais lenta
            corpo = _pagina_entrar(volta, erro=True).encode("utf-8")
            handler.send_response(200)
            handler.send_header("Content-Type", "text/html; charset=utf-8")
            handler.send_header("Content-Length", str(len(corpo)))
            handler.send_header("Cache-Control", "no-store")
            handler.end_headers()
            handler.wfile.write(corpo)
        return True
    return False


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        sys.stderr.write("  " + (fmt % args) + "\n")

    def _send(self, code, body, ctype):
        data = body.encode("utf-8")
        zip_ok = len(data) > 2000 and "gzip" in (self.headers.get("Accept-Encoding") or "")
        if zip_ok:
            import gzip
            data = gzip.compress(data, 6)
        self.send_response(code)
        if zip_ok:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_HEAD(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()

    def do_POST(self):
        caminho = urllib.parse.urlparse(self.path).path
        if caminho == "/asaas/webhook":
            return tratar_asaas_webhook(self)
        if caminho in ("/criar-conta", "/admin", "/assinar", "/esqueci", "/nova-senha"):
            if _tratar_contas(self):
                return
        if caminho == "/api/suporte":
            if _barrar_sem_senha(self, caminho):
                return
            return tratar_api_suporte(self, "POST")
        if caminho == "/api/alertas":
            if _barrar_sem_senha(self, caminho):
                return
            try:
                tam = min(int(self.headers.get("Content-Length") or 0), 20000)
                res = alertas_acao((_conta(self) or {}).get("email") or _email_dono(), json.loads(self.rfile.read(tam).decode("utf-8") or "{}"))
                return self._send(200, json.dumps(res, ensure_ascii=False), "application/json; charset=utf-8")
            except ValueError as e:
                return self._send(400, json.dumps({"erro": str(e)}, ensure_ascii=False), "application/json; charset=utf-8")
            except Exception as e:
                return self._send(502, json.dumps({"erro": "Não consegui salvar no banco: " + erro_txt(e)}, ensure_ascii=False), "application/json; charset=utf-8")
        if not _tratar_entrar_sair(self):
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        # endereço antigo (.onrender.com): leva para o endereço novo (o e-mail diário continua no antigo)
        if _host(self).endswith(".onrender.com") and u.path in ("/", "/index.html", "/licitacao", "/gastos", "/alertas", "/mensagens"):
            return _redirecionar(self, "https://sigalicita.com.br" + self.path)
        if u.path == "/api/conta-ok":  # o SigaScore pergunta se este login está liberado (teste ou assinatura em dia)
            c = _conta(self)
            ok = bool(c) and (bool(c.get("dona")) or not _situacao(c)["bloqueado"])
            return self._send(200, json.dumps({"ok": ok}), "application/json; charset=utf-8")
        if u.path == "/lp-busca.jpg":
            with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "lp_busca.jpg"), "rb") as f:
                dados = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(dados)))
            self.send_header("Cache-Control", "public, max-age=86400")
            self.end_headers()
            return self.wfile.write(dados)
        if u.path in ("/", "/index.html") and not u.query and _senha_site() and not _conta(self):
            return self._send(200, pagina_landing(), "text/html; charset=utf-8")  # visitante: página de apresentação
        if _tratar_entrar_sair(self) or _tratar_contas(self) or _barrar_sem_senha(self, u.path):
            return
        if u.path == "/logo-email.png":
            with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "logo_email.png"), "rb") as f:
                dados = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(dados)))
            self.send_header("Cache-Control", "public, max-age=86400")
            self.end_headers()
            self.wfile.write(dados)
            return
        if u.path == "/diagnostico":
            try:
                txt = diagnostico()
            except Exception as e:
                txt = "ERRO: " + erro_txt(e)
            return self._send(200, txt, "text/plain; charset=utf-8")
        if u.path == "/tarefa/email":
            q = urllib.parse.parse_qs(u.query)
            segredo = os.environ.get("ALERTA_CHAVE", "")
            if not segredo or q.get("chave", [""])[0] != segredo:
                return self._send(403, "chave errada ou ALERTA_CHAVE não configurada", "text/plain; charset=utf-8")
            if q.get("ver"):
                return self._send(200, "último envio: " + (_envio["ultimo"] or "nenhum desde que o site ligou")
                                  + (" · enviando agora..." if _envio["rodando"] else ""), "text/plain; charset=utf-8")
            # só um e-mail por dia: o cron-job chama algumas vezes (caso o site esteja dormindo); &forcar=1 manda de novo
            if _envio["dia"] == time.strftime("%Y-%m-%d") and not q.get("forcar"):
                return self._send(200, "ok: o e-mail de hoje já foi enviado (" + _envio["ultimo"] + "). Para mandar de novo, coloque &forcar=1 no fim do link.", "text/plain; charset=utf-8")
            if not _envio["rodando"]:
                threading.Thread(target=tarefa_email, args=(bool(q.get("forcar")),), daemon=True).start()
            return self._send(200, "ok: o resumo está sendo preparado e chega no e-mail em 1 ou 2 minutos", "text/plain; charset=utf-8")
        if u.path in ("/api/suporte", "/api/suporte/novas", "/api/suporte/conversas"):
            return tratar_api_suporte(self, "GET")
        if u.path == "/api/alertas":
            if not _sb_ligado():
                return self._send(503, json.dumps({"erro": "O banco de dados ainda não foi ligado (SUPABASE_URL e SUPABASE_KEY no Render)."}, ensure_ascii=False), "application/json; charset=utf-8")
            try:
                return self._send(200, json.dumps(alertas_listar((_conta(self) or {}).get("email") or _email_dono()), ensure_ascii=False), "application/json; charset=utf-8")
            except Exception as e:
                return self._send(502, json.dumps({"erro": "Não consegui ler o banco: " + erro_txt(e)}, ensure_ascii=False), "application/json; charset=utf-8")
        if u.path == "/api/gasto":
            q = urllib.parse.parse_qs(u.query)
            try:
                res = gasto_pdm(q.get("q", [""])[0])
                return self._send(200, json.dumps(res, ensure_ascii=False), "application/json; charset=utf-8")
            except Exception as e:
                return self._send(502, json.dumps({"erro": "O Compras.gov.br não respondeu: " + erro_txt(e)}, ensure_ascii=False), "application/json; charset=utf-8")
        if u.path == "/api/nota":
            q = urllib.parse.parse_qs(u.query)
            try:
                res = nota_orgao(q.get("cnpj", [""])[0])
                return self._send(200, json.dumps(res, ensure_ascii=False), "application/json; charset=utf-8")
            except Exception as e:
                return self._send(502, json.dumps({"erro": erro_txt(e)}, ensure_ascii=False), "application/json; charset=utf-8")
        if u.path == "/api/licitacao":
            q = urllib.parse.parse_qs(u.query)
            try:
                res = licitacao(q.get("id", [""])[0])
                return self._send(200, json.dumps(res, ensure_ascii=False), "application/json; charset=utf-8")
            except ValueError as e:
                return self._send(404, json.dumps({"erro": str(e)}, ensure_ascii=False), "application/json; charset=utf-8")
            except Exception as e:
                return self._send(502, json.dumps({"erro": erro_txt(e)}, ensure_ascii=False), "application/json; charset=utf-8")
        if u.path == "/api/detalhes":
            q = urllib.parse.parse_qs(u.query)
            try:
                res = detalhes(q.get("id", [""])[0])
                return self._send(200, json.dumps(res, ensure_ascii=False), "application/json; charset=utf-8")
            except ValueError as e:
                return self._send(400, json.dumps({"erro": str(e)}, ensure_ascii=False), "application/json; charset=utf-8")
            except Exception as e:
                return self._send(502, json.dumps({"erro": erro_txt(e)}, ensure_ascii=False), "application/json; charset=utf-8")
        if u.path == "/api/busca":
            q = urllib.parse.parse_qs(u.query)
            try:
                mods = [int(x) for x in re.findall(r"\d+", q.get("mods", [""])[0])]
                res = buscar(q.get("uf", [""])[0], mods)
                return self._send(200, json.dumps(res, ensure_ascii=False), "application/json; charset=utf-8")
            except ValueError as e:
                return self._send(400, json.dumps({"erro": str(e)}, ensure_ascii=False), "application/json; charset=utf-8")
            except Exception as e:
                return self._send(502, json.dumps({"erro": erro_txt(e)}, ensure_ascii=False), "application/json; charset=utf-8")
        if u.path == "/diagnostico3":
            return self._send(200, diagnostico_velocidade(), "text/plain; charset=utf-8")
        if u.path == "/diagnostico2":
            try:
                txt = diagnostico_busca()
            except Exception as e:
                txt = "ERRO: " + erro_txt(e)
            return self._send(200, txt, "text/plain; charset=utf-8")
        if u.path in ("/", "/index.html", "/licitacao", "/gastos", "/alertas", "/mensagens", "/atendimento"):
            pagina = PAGINA
            if _senha_site():
                from html import escape
                c = _conta(self) or {}
                nome = (c.get("nome") or "").strip() or "Minha conta"
                ini = escape("".join(w[0] for w in nome.split()[:2]).upper())
                pagina = pagina.replace("<!--CONTA-->", f'<div class="conta" title="Minha conta"><a class="quem" href="/minha-conta"><span class="av">{ini}</span><b>{escape(nome)}</b></a>'
                                        + ('<a href="/atendimento" title="SigaChat">SigaChat</a><a href="/admin" title="Administração">Admin</a>' if c.get("dona") and _sb_ligado() else '')
                                        + '<a href="/sair" title="Sair do SigaLicita">Sair</a></div>', 1)
                if _sb_ligado():
                    pagina = pagina.replace("<!--CHAT-->", "<script>window.SL_PAPEL=" + json.dumps("dona" if c.get("dona") else "assinante")
                                            + ";window.SL_DONA=" + json.dumps((os.environ.get("SITE_NOME", "").strip() or "Rute Silva").split(" ")[0]) + ";</script>", 1)
                pagina = pagina.replace("<!--CONTA-LAT-->", f'<div class="lat-conta"><a class="quem" href="/minha-conta" title="Minha conta"><span class="av">{ini}</span><b>{escape(nome)}</b></a>'
                                        + ('<a class="aba" id="aba-sup" href="/atendimento" title="Conversas com os assinantes"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M4 13a8 8 0 0 1 16 0"/><rect x="2.5" y="13" width="4" height="6" rx="1.5"/><rect x="17.5" y="13" width="4" height="6" rx="1.5"/><path d="M20 19a3 3 0 0 1-3 3h-3"/></svg>SigaChat <b class="nmsg" id="n-sup" hidden>0</b></a>' if c.get("dona") and _sb_ligado() else '')
                                        + ('<a class="aba" href="/admin" title="Administração"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3l8 3v6c0 4.5-3.4 8.3-8 9-4.6-.7-8-4.5-8-9V6z"/><path d="M9 12l2 2 4-4"/></svg>Admin</a>' if c.get("dona") and _sb_ligado() else '')
                                        + '<a class="aba sair" href="/sair" title="Sair do SigaLicita"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M15 4h3a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2h-3"/><path d="M10 17l-5-5 5-5"/><path d="M5 12h11"/></svg>Sair</a></div>', 1)
            return self._send(200, pagina, "text/html; charset=utf-8")
        self._send(404, "não encontrado", "text/plain; charset=utf-8")


def main():
    na_nuvem = "PORT" in os.environ
    srv = ThreadingHTTPServer(("0.0.0.0" if na_nuvem else "127.0.0.1", PORT), Handler)
    print(f"Busca Licitações rodando na porta {PORT}")
    srv.serve_forever()


if __name__ == "__main__":
    main()

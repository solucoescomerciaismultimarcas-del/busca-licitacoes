#!/usr/bin/env python3
"""
Busca Licitações (Soluções Comerciais)
--------------------------------------
Licitações abertas do PNCP com filtro por PORTAL (Compras.gov.br, ComprasMG, SISLOG, Licitar Digital...).

Etapa 1 (agora): diagnóstico para descobrir como o PNCP informa o portal de origem de cada licitação.

Como rodar:  python3 busca_licitacoes.py   (no Render: Start Command = python busca_licitacoes.py)
Não precisa instalar nada além do Python 3.8+.
"""
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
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


_refrescando = set()   # chaves sendo atualizadas em segundo plano
_ufs_usadas = {}       # estado -> última vez que alguém buscou (o aquecedor mantém esses prontos)


def _refrescar_fundo(uf, modalidade):
    chave = f"{uf}|{modalidade}"
    with _lock:
        if chave in _refrescando:
            return
        _refrescando.add(chave)

    def rodar():
        try:
            buscar_modalidade(uf, modalidade, forcar=True)
        except Exception:
            pass
        finally:
            with _lock:
                _refrescando.discard(chave)
    threading.Thread(target=rodar, daemon=True).start()


def buscar_modalidade(uf, modalidade, forcar=False):
    chave = f"{uf}|{modalidade}"
    with _lock:
        guardado = _cache.get(chave)
    if guardado and not forcar:
        idade = time.time() - guardado[0]
        if idade < 5400:  # até 1h30: usa direto
            return guardado[1]
        if idade < 86400:  # mais velho: mostra na hora o guardado e atualiza em segundo plano (o PNCP às vezes leva minutos)
            _refrescar_fundo(uf, modalidade)
            return guardado[1]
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


def _baixar_arquivo(url, limite=60 * 1024 * 1024):
    """Baixa um documento do PNCP; devolve (bytes, nome do arquivo ou "")."""
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=90) as r:
        cd = r.headers.get("Content-Disposition") or ""
        m = re.search(r"filename\*=UTF-8''([^;]+)", cd, re.I) or re.search(r'filename="?([^";]+)"?', cd, re.I)
        nome = urllib.parse.unquote_plus(m.group(1)).strip() if m else ""
        dados = r.read(limite + 1)
    if len(dados) > limite:
        raise ValueError("arquivo grande demais")
    return dados, nome


def edital_zip(id_pncp):
    """Junta todos os documentos da licitação num .zip (só endereços do PNCP)."""
    arqs = [a for a in detalhes(id_pncp)["arquivos"]
            if urllib.parse.urlparse(a["url"]).scheme == "https" and (urllib.parse.urlparse(a["url"]).hostname or "").endswith("pncp.gov.br")]
    if not arqs:
        raise ValueError("Esta licitação não tem documentos no PNCP.")
    with ThreadPoolExecutor(max_workers=4) as ex:
        res = list(ex.map(lambda a: (a, *_tenta_baixar(a["url"])), arqs))
    buf, usados, faltou = io.BytesIO(), set(), []
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for i, (a, dados, nome) in enumerate(res, 1):
            if dados is None:
                faltou.append(a["titulo"]); continue
            if not nome:
                nome = a["titulo"] if "." in a["titulo"][-5:] else a["titulo"] + ".pdf"
            nome = re.sub(r'[\\/:*?"<>|]+', "_", nome).strip() or f"documento-{i}.pdf"
            n, k = nome, 2
            while n.lower() in usados:
                b, _, e = nome.rpartition(".")
                n = f"{b or nome} ({k}).{e}" if b else f"{nome} ({k})"; k += 1
            usados.add(n.lower())
            z.writestr(n, dados)
        if faltou:
            z.writestr("LEIA - documentos que nao baixaram.txt",
                       "O PNCP nao entregou estes documentos agora. Baixe pelo site do PNCP:\r\n\r\n" + "\r\n".join(faltou))
    return buf.getvalue()


def edital_arquivo(id_pncp, n):
    """Um documento da licitação (n = posição na lista), para baixar direto."""
    arqs = detalhes(id_pncp)["arquivos"]
    if not 0 <= n < len(arqs):
        raise ValueError("Documento não encontrado.")
    a = arqs[n]
    pu = urllib.parse.urlparse(a["url"])
    if pu.scheme != "https" or not (pu.hostname or "").endswith("pncp.gov.br"):
        raise ValueError("Documento fora do PNCP.")
    dados, nome = _baixar_arquivo(a["url"])
    if not nome:
        nome = a["titulo"] if "." in a["titulo"][-5:] else a["titulo"] + ".pdf"
    return dados, re.sub(r'[\\/:*?"<>|]+', "_", nome).strip() or f"documento-{n + 1}.pdf"


EXT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "extensao")


VIDEOS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "videos")
FERRAMENTAS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ferramentas")

# ---- Ferramentas do plano Black (Painel do Licitante: a dona e os assinantes do Black) ----
IA_MODELO = "claude-opus-5-5"  # padrão (o mais caro); usado se a ferramenta não estiver na lista abaixo
# Modelo de cada ferramenta (para baratear): Sonnet onde a leitura precisa ser boa; Haiku onde só tira dados.
# Para voltar uma ferramenta ao Opus, troque o nome dela aqui por IA_MODELO.
IA_MODELOS = {
    "leitor": "claude-sonnet-5-5",
    "manifestacao": "claude-sonnet-5-5",
    "calculadora": "claude-haiku-5-5",
    "proposta": "claude-haiku-5-5",
    "fornecedor": "claude-haiku-5-5",
}


# ---- Limite mensal de uso da IA (plano Black) ----
# Números do pacote: troque aqui. Zeram todo dia 1º (horário de Brasília). A dona não tem limite.
#   leitura      = cada "Ler o edital" no Leitor (o preenchimento automático vem junto e não conta)
#   pergunta     = cada "Pergunte ao edital" no Leitor
#   manifestacao = cada "Verificar conformidade" na Manifestação (as várias partes contam como 1)
#   total        = trava de segurança: todos os pedidos de IA do mês somados (Calculadora, Gerador, Buscador…)
LIMITES_IA = {"leitura": 30, "pergunta": 100, "manifestacao": 10, "total": 400}
NOMES_USO = {"leitura": ("leitura de edital", "leituras de edital"), "pergunta": ("pergunta ao edital", "perguntas ao edital"),
             "manifestacao": ("manifestação", "manifestações"), "total": ("uso da IA", "usos da IA")}
# Custo medido por uso (US$), para a estimativa no Admin. Manifestação: provisório até medir.
CUSTO_IA_US = {"leitura": 0.08, "pergunta": 0.05, "manifestacao": 0.10, "outros": 0.015}
MESES_BR = ("janeiro", "fevereiro", "março", "abril", "maio", "junho", "julho", "agosto", "setembro", "outubro", "novembro", "dezembro")
_uso_trava = threading.Lock()


def _mes_br(t=None):
    return time.strftime("%Y-%m", time.gmtime((t or time.time()) - 3 * 3600))


def uso_ia_ler(c):
    """Uso da IA do mês atual: {"mes", "leitura", "pergunta", "manifestacao", "total", "lotes"}."""
    u = (c or {}).get("uso_ia") or {}
    if isinstance(u, str):
        try:
            u = json.loads(u)
        except Exception:
            u = {}
    if not isinstance(u, dict) or u.get("mes") != _mes_br():
        u = {"mes": _mes_br()}
    return u


def _uso_msg_fim(acao):
    ano, mes = map(int, _mes_br().split("-"))
    prox = MESES_BR[mes % 12]
    lim = LIMITES_IA[acao]
    art = ("o" if acao == "total" else "a") + ("" if lim == 1 else "s")
    return (f"Você já usou {art} {lim} {NOMES_USO[acao][lim != 1]} de {MESES_BR[mes - 1]}. "
            f"Renova em 1º de {prox}. Precisa de mais? Fale com a gente pelo MiraChat.")


def uso_ia_conferir(c, acao, lote):
    """Antes de chamar a IA: devolve a mensagem de limite atingido, ou "" se pode seguir."""
    if not c or c.get("dona"):
        return ""
    u = uso_ia_ler(c)
    if int(u.get("total") or 0) >= LIMITES_IA["total"]:
        return _uso_msg_fim("total")
    if acao in ("leitura", "pergunta", "manifestacao"):
        if acao == "manifestacao" and lote and lote in (u.get("lotes") or []):
            return ""  # outra parte da mesma manifestação: já contada
        if int(u.get(acao) or 0) >= LIMITES_IA[acao]:
            return _uso_msg_fim(acao)
    return ""


def uso_ia_somar(c, acao, lote):
    """Depois que a IA respondeu: soma 1 no mês. Devolve {"acao", "usado", "limite"} para a ferramenta avisar."""
    if not c or c.get("dona") or not c.get("email"):
        return None
    with _uso_trava:
        try:
            u = uso_ia_ler(conta_buscar(c["email"], fresco=True) or c)
            u["total"] = int(u.get("total") or 0) + 1
            if acao == "manifestacao":
                u["manif_partes"] = int(u.get("manif_partes") or 0) + 1  # para a estimativa de custo no Admin
            if acao in ("leitura", "pergunta", "manifestacao"):
                lotes = u.get("lotes") or []
                if acao == "manifestacao" and lote:
                    if lote in lotes:
                        acao = ""
                    else:
                        u["lotes"] = (lotes + [lote])[-20:]
                if acao:
                    u[acao] = int(u.get(acao) or 0) + 1
            conta_mudar(c["email"], {"uso_ia": u})
        except Exception as ex:
            sys.stderr.write("uso_ia: não consegui somar (" + erro_txt(ex)[:200] + ")\n"); sys.stderr.flush()
            return None
    if acao in ("leitura", "pergunta", "manifestacao"):
        return {"acao": acao, "usado": u[acao], "limite": LIMITES_IA[acao], "nome": NOMES_USO[acao][1]}
    return None


# Começo de cada ferramenta: tema do site e cores do visual Black antes de desenhar (evita piscar azul ao atualizar)
FERR_CEDO = ('<script>try{var t=parent.document.documentElement.getAttribute("data-theme");'
             'document.documentElement.setAttribute("data-theme",t==="light"?"light":"dark")}catch(e){}</script>'
             '<style id="nm-cedo">html:root:not([data-theme="light"]){--bg:#0B0E11!important;--surf:#12161B!important;--field:#0E1216!important;'
             '--ink:#F3F4F6!important;--mut:#B0B8C4!important;--line:#262D37!important;--acc:#D4AF37!important;--accfg:#0B0E11!important;'
             '--btn:#D4AF37!important;--btnh:#E2C25A!important;--ok:#10B981!important;--okbg:#0F2922!important;--bad:#EF4444!important;color-scheme:dark}'
             'html:root:not([data-theme="light"]),html:root:not([data-theme="light"]) body{background:#0B0E11!important}</style>')


def ia_ligada():
    """A IA só funciona quando a chave da Anthropic está no Render (variável ANTHROPIC_API_KEY)."""
    return bool(os.environ.get("ANTHROPIC_API_KEY", "").strip())


def _e_black(c):
    """Plano Black: código do plano começa com 'blk' (blk-mensal / blk-anual)."""
    return str((c or {}).get("plano") or "").startswith("blk")


def pode_ferramentas_black(c):
    """Quem pode abrir o Painel do Licitante: a dona e quem assina o Black
    (em dia, com pagamento pendente dentro da tolerância, ou cancelado ainda no período pago).
    O teste grátis não inclui o Black (a IA tem custo)."""
    if not c:
        return False
    if c.get("dona"):
        return True
    return _e_black(c) and _situacao(c)["cod"] in ("ativo", "atrasado", "cancelado")


def ia_perguntar(texto, imagens, nivel, ferramenta=None):
    """Pergunta à IA (texto + até 4 imagens). Devolve {"texto", "cortado"}. Erros saem em português."""
    conteudo = []
    for im in (imagens or [])[:4]:
        tipo = str(im.get("t") or "image/jpeg").lower()
        if tipo not in ("image/jpeg", "image/png", "image/gif", "image/webp"):
            tipo = "image/jpeg"
        conteudo.append({"type": "image", "source": {"type": "base64", "media_type": tipo, "data": str(im.get("d") or "")}})
    conteudo.append({"type": "text", "text": str(texto or "")})
    modelo = IA_MODELOS.get(str(ferramenta or ""), IA_MODELO)
    corpo = {
        "model": modelo,
        "max_tokens": 16000,
        "output_config": {"effort": "low" if nivel == "rapido" else "medium"},
        "messages": [{"role": "user", "content": conteudo}],
    }
    if "haiku" not in modelo:  # o Haiku não tem modelo reserva no servidor
        corpo["fallbacks"] = "default"
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=json.dumps(corpo).encode("utf-8"),
        headers={
            "content-type": "application/json",
            "x-api-key": os.environ.get("ANTHROPIC_API_KEY", "").strip(),
            "anthropic-version": "2026-10-21",
            "anthropic-beta": "server-side-fallback-2026-07-01",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=290) as r:
            resp = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as ex:
        detalhe = ex.read().decode("utf-8", "replace")[:300]
        if ex.code in (401, 403):
            raise RuntimeError("a chave da IA não foi aceita; confira a ANTHROPIC_API_KEY no Render")
        if ex.code in (429, 529):
            raise RuntimeError("a IA está ocupada agora; tente de novo em 1 minuto")
        if ex.code == 413:
            raise RuntimeError("os arquivos ficaram grandes demais; envie menos páginas")
        raise RuntimeError(f"a IA respondeu com erro {ex.code}: {detalhe}")
    except (urllib.error.URLError, TimeoutError) as ex:
        raise RuntimeError("não consegui falar com a IA (" + erro_txt(ex)[:120] + "); tente de novo")
    if resp.get("stop_reason") == "refusal":
        raise RuntimeError("a IA não aceitou analisar este conteúdo; revise os arquivos e tente de novo")
    texto = "".join(b.get("text", "") for b in resp.get("content", []) if b.get("type") == "text")
    return {"texto": texto, "cortado": resp.get("stop_reason") == "max_tokens", "modelo": resp.get("model") or modelo}


def enviar_video(h, nome):
    """Entrega um vídeo (ou a capa) da pasta videos/, com suporte a Range para o player poder avançar."""
    caminho = os.path.join(VIDEOS_DIR, nome)
    if not os.path.isfile(caminho):
        return h._send(404, "não encontrado", "text/plain; charset=utf-8")
    tam = os.path.getsize(caminho)
    tipo = "video/mp4" if nome.endswith(".mp4") else "image/jpeg"
    ini, fim = 0, tam - 1
    m = re.fullmatch(r"bytes=(\d*)-(\d*)", (h.headers.get("Range") or "").strip())
    parcial = bool(m and (m.group(1) or m.group(2)))
    if parcial:
        if m.group(1):
            ini = int(m.group(1)); fim = min(int(m.group(2)), tam - 1) if m.group(2) else tam - 1
        else:
            ini = max(0, tam - int(m.group(2)))
        if ini > fim or ini >= tam:
            h.send_response(416); h.send_header("Content-Range", f"bytes */{tam}"); h.end_headers(); return
    with open(caminho, "rb") as f:
        f.seek(ini)
        dados = f.read(fim - ini + 1)
    h.send_response(206 if parcial else 200)
    h.send_header("Content-Type", tipo)
    h.send_header("Accept-Ranges", "bytes")
    if parcial:
        h.send_header("Content-Range", f"bytes {ini}-{fim}/{tam}")
    h.send_header("Content-Length", str(len(dados)))
    h.send_header("Cache-Control", "public, max-age=86400")
    h.end_headers()
    h.wfile.write(dados)


def extensao_versao():
    try:
        with open(os.path.join(EXT_DIR, "manifest.json"), encoding="utf-8") as f:
            return str(json.load(f).get("version") or "")
    except Exception:
        return ""


def extensao_zip():
    """A pasta da extensão num .zip (com uma pasta dentro, pronta para Carregar sem compactação)."""
    ver = extensao_versao()
    pasta = f"NaMiraPregao-extensao-v{ver}"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for raiz, _, arqs in os.walk(EXT_DIR):
            for a in sorted(arqs):
                if a.startswith(".") or a.endswith(".zip"):
                    continue
                cam = os.path.join(raiz, a)
                z.write(cam, pasta + "/" + os.path.relpath(cam, EXT_DIR).replace(os.sep, "/"))
    return buf.getvalue(), ver


def _tenta_baixar(url):
    try:
        return _baixar_arquivo(url)
    except Exception:
        return None, ""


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
    _ufs_usadas[uf] = time.time()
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


def aquecedor():
    """Fica rodando: mantém prontas as buscas dos estados usados (e do DF), para a lista abrir na hora."""
    fixos = [x.strip().upper() for x in (os.environ.get("AQUECER_UF", "DF") + "," + os.environ.get("ALERTA_UF", "")).split(",") if x.strip()]
    time.sleep(20)
    while True:
        agora = time.time()
        ufs = list(dict.fromkeys(fixos + [u for u, t in sorted(_ufs_usadas.items(), key=lambda x: -x[1]) if agora - t < 3 * 86400]))
        for uf in ufs[:12]:
            for m in MODALIDADES_PADRAO:
                with _lock:
                    g = _cache.get(f"{uf}|{m}")
                if g and agora - g[0] < 4800:
                    continue  # ainda novo
                try:
                    buscar_modalidade(uf, m, forcar=True)
                except Exception:
                    pass
        time.sleep(600)


# ================================================================ e-mail diário
# Configuração (no Render, em Environment):
#   RESEND_API_KEY  chave do serviço de e-mail Resend (grátis)
#   ALERTA_EMAIL    e-mail que recebe o resumo (o mesmo da conta do Resend)
#   ALERTA_CHAVE    uma senha qualquer, que o despertador (cron-job.org) usa para chamar o envio
#   ALERTA_UF       estado(s), separados por vírgula. Padrão: DF
#   ALERTA_PORTAIS  portal(is), separados por vírgula. Padrão: Compras.gov.br
#   ALERTA_PALAVRAS palavras-chave separadas por vírgula (vazio = todos os assuntos)
SITE = os.environ.get("SITE_URL", "https://busca-licitacoes-j9vl.onrender.com")
# Domínio do site. DOMINIO_ATIVO=1 (no Render) só depois que o DNS do domínio estiver funcionando:
# aí o endereço .onrender.com passa a levar para ele e os e-mails usam ele nos links.
DOMINIO = os.environ.get("DOMINIO", "namirapregao.com.br").strip()
DOMINIO_ATIVO = os.environ.get("DOMINIO_ATIVO", "").strip() == "1"
SITE_PUBLICO = ("https://" + DOMINIO) if DOMINIO_ATIVO else SITE.rstrip("/")


def _host_nosso(host):  # endereços do site que usam https
    return host.endswith(DOMINIO) or host.endswith("sigalicita.com.br") or host.endswith(".onrender.com")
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
            valor = "R$\u00a0" + f"{x['valor']:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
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
                f'<img src="{SITE}/logo-email.png?v=7" alt="NaMiraPregão" width="227" height="60" style="display:block;border:0;height:60px;width:auto;margin:0 0 10px -6px;font:700 22px Arial,sans-serif;color:#3b7bea">'
                f'<div style="background:#fff;border:1px solid #e3e8f0;border-radius:8px;padding:18px 20px">'
                f'<div style="font-size:17px;font-weight:700;color:#0c326f;margin-bottom:6px">Nenhuma licitação nova nos seus alertas hoje</div>'
                f'<div style="color:#5a6b80;font-size:14px">{e(filtro)}</div>'
                f'<div style="color:#14202e;font-size:14px;margin-top:12px">Dica: se isso acontecer sempre, acrescente estados vizinhos ou mais palavras nos seus alertas.</div>'
                f'<a href="{SITE}/alertas" style="display:inline-block;margin-top:14px;background:#1351b4;color:#fff;text-decoration:none;font-weight:700;padding:10px 18px;border-radius:8px">Ajustar meus alertas</a></div>'
                f'<p style="font-size:12px;color:#5a6b80;margin-top:14px">Dados do PNCP. Você recebe este e-mail porque tem alertas ligados no NaMiraPregão.</p></div></div>')
    return (f'<div style="font-family:Arial,sans-serif;background:#f3f5f9;padding:20px;color:#14202e">'
            f'<div style="max-width:720px;margin:auto">'
            f'<img src="{SITE}/logo-email.png?v=7" alt="NaMiraPregão" width="227" height="60" style="display:block;border:0;height:60px;width:auto;margin:0 0 6px -6px;font:700 22px Arial,sans-serif;color:#3b7bea">'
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
    remetente = os.environ.get("EMAIL_REMETENTE", "NaMiraPregão <onboarding@resend.dev>")  # para assinantes: domínio verificado no Resend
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
        assunto = "NaMiraPregão: nenhuma licitação nova nos seus alertas hoje"
    else:
        assunto = f"NaMiraPregão: {len(novas)} nova{'s' if len(novas) != 1 else ''} nos seus alertas · {len(urgentes)} encerrando em 2 dias"
    enviar_email(assunto, _html_email(novas, urgentes, ufs, [], [], filtro), para or email)
    return len(novas), len(urgentes)


def _teste_acaba_em_2_dias(u):
    """True no dia (horário de Brasília) que fica 2 dias antes do fim do teste grátis."""
    if (u.get("status") or "teste") != "teste" or not u.get("teste_ate") or u.get("dona"):
        return False
    fim = time.strftime("%Y-%m-%d", time.gmtime(_quando(u["teste_ate"]) - 3 * 3600))
    alvo = time.strftime("%Y-%m-%d", time.gmtime(time.time() - 3 * 3600 + 2 * 86400))
    return fim == alvo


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
                assunto = f"NaMiraPregão: {nn} nova{'s' if nn != 1 else ''} · {nu} encerrando em 2 dias ({', '.join(ufs)})"
                enviar_email(assunto, _html_email(novas, urgentes, ufs, portais, palavras))
            if _sb_ligado():
                venc = _docs_vencendo(dona)
                if venc:
                    email_docs_vencendo({"email": os.environ.get("ALERTA_EMAIL", "") or dona, "nome": os.environ.get("SITE_NOME", "")}, venc)
                _marcar_enviado(dona)
            enviados += 1
        # 2) cada assinante em dia, com alertas ligados
        if _sb_ligado():
            try:
                for u in contas_listar():
                    if u["email"] == dona or _situacao(u)["bloqueado"] or (not forcar and str(u.get("ultimo_resumo") or "")[:10] == _hoje_br()):
                        continue
                    try:
                        aviso = _teste_acaba_em_2_dias(u)
                        if aviso:  # uma vez só: o dia certo + a marca de "já enviado hoje"
                            email_teste_acabando(u)
                        venc = _docs_vencendo(u["email"])
                        if venc:
                            email_docs_vencendo(u, venc)
                            aviso = True
                        al = [x for x in alertas_listar(u["email"]) if x.get("ligado")]
                        if al:
                            _resumo_alertas(u["email"], al)
                            enviados += 1
                        if al or aviso:
                            _marcar_enviado(u["email"])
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
<script>if(/^\/(painel|leitor|calculadora|fornecedor|proposta|manifestacao)\/?$/.test(location.pathname))document.documentElement.classList.add("nm-black","nm-area")</script>
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>NaMiraPregão · Busca Licitações</title>
<link rel="icon" type="image/png" sizes="64x64" href="data:image/png;base64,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">
<link rel="apple-touch-icon" href="data:image/png;base64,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">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@400;500;600;700;800&family=JetBrains+Mono:wght@500;600&display=swap">
<style>
/* Layout: cabeçalho com logo, barra de busca, filtros à esquerda e cartões de licitação à direita */
:root{
  --bg:#0B1730; --surf:#122342; --surf2:#16294D; --line:rgba(59,130,246,.15); --line2:rgba(59,130,246,.26);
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
/* Standard e Premium: mira prateada no logo (o dourado fica só para o Black) */
html:not(.nm-black) .marca,html:not(.nm-black) .lat-logo img{filter:grayscale(1) brightness(.97)}
:root[data-theme="light"]:not(.nm-black) .marca,:root[data-theme="light"]:not(.nm-black) .lat-logo img{filter:grayscale(1) brightness(.9)}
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
.selo-csl{background:#1a8a43;border-color:#2fa85c}.selo-csl i{background:#fff;color:#1a8a43}.selo-cln{background:#FFC20E;border-color:#E5A800;color:#1F2937}.selo-cln i{background:#1F2937;color:#FFC20E}
.selo-cmg{background:#c8102e;border-color:#e23a52}.selo-cmg i{background:#fff;color:#c8102e}.selo-cmg em{color:#fff}
/* selos dos portais vazados: sem fundo colorido, borda discreta (só o ícone guarda a cor do portal) */
.selo-cg{background:transparent!important;border-color:var(--line2)!important;color:var(--ink)!important}
.selo-cmg em{color:var(--ink)}.selo-cbb i{background:#fcfc30;color:#003da5}.selo-cln i{background:#FFC20E;color:#1F2937}
:root[data-theme="light"] .selo-cg em{color:#9E7610}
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
:root:not([data-theme="light"]) .acoes a.pri{border-color:#60A5FA;color:#60A5FA}:root[data-theme="light"] .acoes a.pri{border-color:#2563EB;color:#2563EB}
.acoes a.pag{color:var(--gold);border-color:#7a5a12}
.acoes a.pag{display:inline-flex;align-items:center;gap:6px}.ic-score{width:17px;height:17px;flex:none}
.conta .quem{display:inline-flex;align-items:center;gap:10px;color:inherit;text-decoration:none;border:0;padding:0}.conta .quem:hover b{color:var(--accent)}
.av.foto{background:transparent!important;overflow:hidden;padding:0}.av.foto img{width:100%;height:100%;object-fit:cover;display:block;border-radius:50%}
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
.tw tfoot td{font-weight:700;background:var(--surf2)}.tw td:not(.d){white-space:nowrap}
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
.fr-topo{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap}.fr-topo .g-tit{font-size:22px}.fr-nota{margin:2px 0 0;font-size:13px}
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
#sup-bt{position:fixed;right:18px;bottom:18px;z-index:70;width:44px;height:44px;border-radius:50%;border:0;background:var(--accent);color:var(--accent-ink);display:grid;place-items:center;cursor:pointer;box-shadow:0 8px 24px rgba(0,0,0,.35)}
#sup-bt svg{width:20px;height:20px}#sup-bt b{position:absolute;top:-3px;right:-3px;min-width:18px;height:18px;padding:0 4px;border-radius:999px;background:var(--bad);color:#fff;font-size:10.5px;display:grid;place-items:center;border:2px solid var(--bg)}
#sup-cx{position:fixed;right:18px;bottom:74px;z-index:71;width:370px;max-width:calc(100vw - 32px);height:520px;max-height:calc(100vh - 120px);background:var(--surf);border:1px solid var(--line2);border-radius:18px;box-shadow:0 18px 50px rgba(0,0,0,.45);display:flex;flex-direction:column;overflow:hidden}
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
@media (max-width:560px){#sup-bt{right:16px;bottom:16px}#sup-cx{right:16px;left:16px;width:auto;bottom:72px;height:calc(100vh - 110px)}}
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
#jan-atu{position:fixed;top:10px;right:14px;z-index:50;font:600 13px var(--font);padding:7px 14px;border-radius:999px;border:1px solid var(--line);background:var(--surf);color:var(--ink);cursor:pointer;box-shadow:0 2px 10px rgba(0,0,0,.25)}#jan-atu:hover{border-color:var(--gold)}#jan-atu:disabled{opacity:.7;cursor:wait}html.janela body{padding-left:0!important}html.janela .wrap{padding-top:12px;max-width:none}

/* visual Black (área do Painel do Licitante), só no tema escuro */
html.nm-area #f,html.nm-area .grade{display:none!important}
html.nm-black:not([data-theme="light"]){background:#0B0E11;--bg:#0B0E11;--surf:#12161B;--surf2:#181D24;--line:#262D37;--line2:#262D37;--ink:#F3F4F6;--muted:#B0B8C4;--dim:#8E98A8;--good:#10B981;--good-bg:#0F2922;--bad:#EF4444;--accent:#B0B8C4;--accent-ink:#0B0E11;--accent-soft:#181D24}
html.nm-black:not([data-theme="light"]) .aba:hover svg,html.nm-black:not([data-theme="light"]) .aba[aria-current="page"] svg{color:#F3F4F6}
@media (min-width:900px){html.nm-black:not([data-theme="light"]) .aba[aria-current="page"]::before{background:#D4AF37}}
html.nm-black:not([data-theme="light"]) body{background:radial-gradient(circle at top center,rgba(148,163,184,.07),transparent 45%) no-repeat,#0B0E11!important;background-attachment:fixed}
@media (min-width:900px){html.nm-black:not([data-theme="light"]) .abas{background:#080A0D!important;border-right-color:rgba(148,163,184,.14)!important}}
html.nm-black:not([data-theme="light"]) .fr-topo .g-tit{color:#F3F4F6}
html.nm-black:not([data-theme="light"]) .fr-topo .voltar{color:#B0B8C4}
html.nm-black:not([data-theme="light"]) .fr-topo .voltar:hover{color:#F3F4F6}
/* Painel do Licitante: identidade dourada do Black (paleta oficial) */
.pl-selo{display:none}
html.nm-black:not([data-theme="light"]) {--nm-gold:#D4AF37;--nm-gold-borda:rgba(212,175,55,.35);--nm-gold-ico:#262112;--nm-gold-ico-borda:#594919;--nm-gold-ia:#2A2312}
html.nm-black:not([data-theme="light"]) .pl-selo{display:inline-block;margin-left:4px;font-size:11px;font-weight:800;letter-spacing:.06em;text-transform:uppercase;color:var(--nm-gold);background:var(--nm-gold-ia);border:1px solid var(--nm-gold-ico-borda);border-radius:999px;padding:3px 10px;vertical-align:middle}
html.nm-black:not([data-theme="light"]) .pl-card{background:linear-gradient(180deg,#161B21 0%,#12161B 100%);border:1px solid var(--nm-gold-borda);border-radius:12px;padding:20px;box-shadow:inset 0 1px 0 rgba(212,175,55,.10),0 1px 2px rgba(0,0,0,.7),0 14px 34px rgba(0,0,0,.6);transition:transform .18s ease,box-shadow .18s ease,border-color .18s ease}
html.nm-black:not([data-theme="light"]) .pl-card:not(.off):hover{transform:translateY(-3px);border-color:rgba(212,175,55,.6);box-shadow:inset 0 1px 0 rgba(212,175,55,.16),0 18px 40px rgba(0,0,0,.7),0 0 26px rgba(212,175,55,.10)}
html.nm-black:not([data-theme="light"]) .pl-ico,html.nm-black:not([data-theme="light"]) .g-ico{background:var(--nm-gold-ico)!important;border:1px solid var(--nm-gold-ico-borda);color:var(--nm-gold)!important;border-radius:8px;box-shadow:inset 0 1px 0 rgba(212,175,55,.12),0 4px 10px rgba(0,0,0,.5);filter:none!important}
html.nm-black:not([data-theme="light"]) .pl-txt b{color:#F3F4F6}
html.nm-black:not([data-theme="light"]) .pl-txt small{color:#B0B8C4}
html.nm-black:not([data-theme="light"]) .pl-abrir{color:#D4AF37}
html.nm-black:not([data-theme="light"]) .pl-card:hover .pl-abrir{color:#E2C25A}
html.nm-black:not([data-theme="light"]) .pl-ia{background:var(--nm-gold-ia);color:var(--nm-gold);border:1px solid var(--nm-gold-ico-borda)}
@media (min-width:1200px){html.nm-black:not([data-theme="light"]) .pl-grade{grid-template-columns:repeat(4,minmax(0,1fr))}}
/* tema escuro: camadas de profundidade (fundo #0B1730 · lateral #08152A · cartões #122342 · campos #16294D) */
:root:not([data-theme="light"]) body{background:radial-gradient(circle at top center,rgba(59,130,246,.08),transparent 45%) no-repeat,#0B1730;background-attachment:fixed}
:root:not([data-theme="light"]) .card{background:#152A4D;box-shadow:0 6px 20px rgba(0,0,0,.25);transition:transform .2s ease,border-color .2s ease,box-shadow .2s ease}
:root:not([data-theme="light"]) .card:hover{transform:translateY(-2px);border-color:rgba(59,130,246,.35)}
:root:not([data-theme="light"]) .card.meu{background:linear-gradient(90deg,rgba(234,179,8,.08),rgba(234,179,8,.02) 20%,transparent 45%),#152A4D;border-left:3px solid #EAB308}
:root:not([data-theme="light"]) .busca{background:#16294D;border-color:rgba(59,130,246,.15);box-shadow:0 0 0 1px rgba(59,130,246,.05),0 6px 24px rgba(0,0,0,.25);transition:border-color .2s}
:root:not([data-theme="light"]) .busca:hover,:root:not([data-theme="light"]) .busca:focus-within{border-color:rgba(59,130,246,.4)}
:root:not([data-theme="light"]) .busca button{background:#3B82F6;color:#fff;box-shadow:0 6px 20px rgba(59,130,246,.25),inset 0 1px 0 rgba(255,255,255,.18);transition:background .2s}
@media (min-width:561px){:root:not([data-theme="light"]) .busca{overflow:visible}:root:not([data-theme="light"]) .busca button{border-radius:0 999px 999px 0}:root:not([data-theme="light"]) .busca .q{border-radius:999px 0 0 999px}}
:root:not([data-theme="light"]) .busca button:hover{background:#2563EB}
:root:not([data-theme="light"]) .tag.prazo.urg{color:#F59E0B;background:rgba(245,158,11,.12);border-color:rgba(245,158,11,.35)}
:root:not([data-theme="light"]) .tag.portal.meu{color:#fff;background:#1D4ED8;border-color:#1D4ED8}
:root:not([data-theme="light"]) .acoes a.pag{background:rgba(234,179,8,.15);color:#FBBF24;border-color:rgba(234,179,8,.35)}
:root:not([data-theme="light"]) .top-t{background:rgba(255,255,255,.02);border:1px solid rgba(255,255,255,.04);border-left:1px solid rgba(255,255,255,.04);border-radius:12px;padding:12px 16px}
:root:not([data-theme="light"]) .top h1{color:#fff}
:root:not([data-theme="light"]) .cab>span>b:first-child{font-size:19px;font-weight:700;color:#60A5FA;line-height:1;margin-right:2px}
:root:not([data-theme="light"]) .lado .ate b{color:#FB7185}:root:not([data-theme="light"]) .lado .ate b.ok{color:var(--ink)}
@media (min-width:900px){:root:not([data-theme="light"]) .abas{background:#08152A;border-right:1px solid rgba(255,255,255,.05)}}
/* tema claro: mesmas camadas de profundidade do escuro */
:root[data-theme="light"] body{background:radial-gradient(circle at top center,rgba(59,130,246,.07),transparent 45%) no-repeat,#EEF3FA;background-attachment:fixed}
:root[data-theme="light"] .card{border-color:rgba(37,99,235,.14);box-shadow:0 4px 14px rgba(15,35,70,.08);transition:transform .2s ease,border-color .2s ease,box-shadow .2s ease}
:root[data-theme="light"] .card:hover{transform:translateY(-2px);border-color:rgba(37,99,235,.35);box-shadow:0 10px 24px rgba(15,35,70,.12)}
:root[data-theme="light"] .card.meu{background:linear-gradient(90deg,rgba(234,179,8,.12),rgba(234,179,8,.03) 20%,transparent 45%),#fff;border-left:3px solid #CA8A04}
:root[data-theme="light"] .busca{background:#F7FAFE;border-color:rgba(37,99,235,.18);transition:border-color .2s}
:root[data-theme="light"] .busca:hover,:root[data-theme="light"] .busca:focus-within{border-color:rgba(37,99,235,.45)}
:root[data-theme="light"] .busca button{background:#2563EB;color:#fff;box-shadow:0 6px 18px rgba(37,99,235,.25)}
:root[data-theme="light"] .busca button:hover{background:#1D4ED8}
@media (min-width:561px){:root[data-theme="light"] .busca{overflow:visible}:root[data-theme="light"] .busca button{border-radius:0 999px 999px 0}}
:root[data-theme="light"] .tag.prazo.urg{color:#B45309;background:rgba(245,158,11,.14);border-color:rgba(217,119,6,.35)}
:root[data-theme="light"] .tag.portal.meu{color:#fff;background:#1D4ED8;border-color:#1D4ED8}
:root[data-theme="light"] .acoes a.pag{background:rgba(234,179,8,.14);color:#92400E}
:root[data-theme="light"] .lado .ate b{color:#E11D48}:root[data-theme="light"] .lado .ate b.ok{color:var(--ink)}
:root[data-theme="light"] .cab>span>b:first-child{font-size:19px;font-weight:700;color:#2563EB;line-height:1;margin-right:2px}
.ufc[aria-pressed="true"],.ufc.uf-ok{background:#60A5FA;border-color:#60A5FA;color:#0B1730}
.ordem button[aria-pressed="true"]{background:#60A5FA;color:#0B1730}:root[data-theme="light"] .ordem button[aria-pressed="true"]{background:#2563EB;color:#fff}
:root[data-theme="light"] .ufc[aria-pressed="true"],:root[data-theme="light"] .ufc.uf-ok{background:#2563EB;border-color:#2563EB;color:#fff}
.data-box .modo button[aria-pressed="true"]{background:transparent;border-color:var(--gold);color:var(--gold);font-weight:700}
:root[data-theme="light"] .data-box .modo button[aria-pressed="true"]{background:transparent;border-color:#CA8A04;color:#A16207}
/* assinante Black: o site inteiro em preto e dourado (só no tema escuro) */
html.nm-black:not([data-theme="light"]) .card{background:linear-gradient(180deg,#161B21 0%,#12161B 100%);border-color:#262D37;box-shadow:inset 0 1px 0 rgba(255,255,255,.03),0 6px 20px rgba(0,0,0,.45)}
html.nm-black:not([data-theme="light"]) .card:hover{border-color:rgba(212,175,55,.45)}
html.nm-black:not([data-theme="light"]) .card.meu{background:linear-gradient(90deg,rgba(212,175,55,.10),rgba(212,175,55,.02) 20%,transparent 45%),#12161B;border-left:3px solid #D4AF37}
html.nm-black:not([data-theme="light"]) .busca{background:#181D24;border-color:#262D37;box-shadow:0 6px 24px rgba(0,0,0,.45)}
html.nm-black:not([data-theme="light"]) .busca:hover,html.nm-black:not([data-theme="light"]) .busca:focus-within{border-color:rgba(212,175,55,.45)}
html.nm-black:not([data-theme="light"]) .busca button{background:#D4AF37;color:#0B0E11;box-shadow:0 6px 20px rgba(212,175,55,.18),inset 0 1px 0 rgba(255,255,255,.25)}
html.nm-black:not([data-theme="light"]) .busca button:hover{background:#E2C25A}
html.nm-black:not([data-theme="light"]) .busca select{background:#181D24}
html.nm-black:not([data-theme="light"]) .tag.portal.meu{color:#D4AF37;background:#2A2312;border-color:#594919}
html.nm-black:not([data-theme="light"]) .cab>span>b:first-child{color:#D4AF37}
html.nm-black:not([data-theme="light"]) .ufc[aria-pressed="true"],html.nm-black:not([data-theme="light"]) .ufc.uf-ok,html.nm-black:not([data-theme="light"]) .ordem button[aria-pressed="true"]{background:#D4AF37;border-color:#D4AF37;color:#0B0E11}
html.nm-black:not([data-theme="light"]) .tut-bt{background:#D4AF37;color:#0B0E11;box-shadow:0 6px 18px rgba(212,175,55,.2)}html.nm-black:not([data-theme="light"]) .tut-bt:hover{background:#E2C25A}
html.nm-black:not([data-theme="light"]) .tut-n{background:#262112;color:#D4AF37}
html.nm-black:not([data-theme="light"]) .tag.mod{color:#C9D1DC;border-color:#3A4350}
html.nm-black:not([data-theme="light"]) .tag{background:transparent}
html.nm-black:not([data-theme="light"]) .tag.srp,html.nm-black:not([data-theme="light"]) .tag.nos-itens{color:#C9D1DC;border-color:#3A4350;background:transparent}
html.nm-black:not([data-theme="light"]) .g-busca button,html.nm-black:not([data-theme="light"]) .al-ac .al-bt,html.nm-black:not([data-theme="light"]) .al-bt,html.nm-black:not([data-theme="light"]) .fim-ok,html.nm-black:not([data-theme="light"]) .dc-zip,html.nm-black:not([data-theme="light"]) .dc-bt,html.nm-black:not([data-theme="light"]) #sup-bt,html.nm-black:not([data-theme="light"]) .sup-env button,html.nm-black:not([data-theme="light"]) .sup-m.eu,html.nm-black:not([data-theme="light"]) .al-ufs button[aria-pressed=true]{background:#D4AF37;border-color:#D4AF37;color:#0B0E11}
html.nm-black:not([data-theme="light"]) .g-busca button:hover,html.nm-black:not([data-theme="light"]) .al-bt:hover,html.nm-black:not([data-theme="light"]) .fim-ok:hover,html.nm-black:not([data-theme="light"]) .dc-zip:hover,html.nm-black:not([data-theme="light"]) .dc-bt:hover,html.nm-black:not([data-theme="light"]) #sup-bt:hover,html.nm-black:not([data-theme="light"]) .sup-env button:hover{background:#E2C25A}
html.nm-black:not([data-theme="light"]) .g-lin .b i{background:#D4AF37}
html.nm-black:not([data-theme="light"]) .acoes a.pri{border-color:rgba(212,175,55,.55);color:#D4AF37}html.nm-black:not([data-theme="light"]) .acoes a.pri:hover{background:#2A2312}
.lado>div:first-child b{font:700 18px var(--font);letter-spacing:-.01em;line-height:1.1;color:#fff;font-variant-numeric:tabular-nums;overflow-wrap:anywhere}
:root[data-theme="light"] .lado>div:first-child b{color:#0B1730}
html.nm-black:not([data-theme="light"]) .lado>div:first-child b{color:#D4AF37}
.lado .ate b{font:700 15px var(--font);letter-spacing:0}
.corpo h3{font-size:19px;font-weight:700;line-height:1.25;margin:6px 0 4px}
.loc{font-size:12px}
.top-t{display:flex;align-items:baseline;gap:14px;flex-wrap:wrap}
:root:not([data-theme="light"]) .top-t,:root[data-theme="light"] .top-t{padding:9px 16px}
.top-t h1{display:inline-flex;align-items:center;gap:8px;font-size:17px}
.top-t h1 svg{width:17px;height:17px;color:var(--accent)}
.top-t p{font-size:12.5px}
.opc input{appearance:none;-webkit-appearance:none;margin:0;width:16px;height:16px;border:1.5px solid var(--line2);border-radius:4px;background:transparent;display:grid;place-content:center;cursor:pointer}
.opc input:checked{border-color:var(--gold)}
.opc input:checked::before{content:"";width:8px;height:4px;border-left:2px solid var(--gold);border-bottom:2px solid var(--gold);transform:translateY(-1px) rotate(-45deg)}
.opc input:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.aviso-pncp{display:flex;align-items:center;gap:12px;flex-wrap:wrap}.aviso-pncp span{flex:1 1 240px}
.aviso-pncp button{font:700 13px var(--font);padding:6px 14px;border-radius:999px;border:1px solid var(--gold);background:transparent;color:var(--gold);cursor:pointer;white-space:nowrap}
.sub-2{margin-top:12px}
.tut-baixar{display:flex;align-items:center;justify-content:space-between;gap:16px;flex-wrap:wrap}.tut-baixar h3{margin:0}.tut-ver{font:600 12px var(--mono);color:var(--dim);margin-left:6px}
.tut-bt{font:700 15px var(--font);padding:12px 22px;border-radius:999px;background:#3B82F6;color:#fff;text-decoration:none;white-space:nowrap;box-shadow:0 6px 18px rgba(59,130,246,.3)}.tut-bt:hover{background:#2563EB}
.tut-vids{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,240px),1fr));gap:12px}
.tut-vid{background:var(--surf);border:1px solid var(--line);border-radius:14px;padding:14px;display:grid;gap:10px;align-content:start}.tut-vid h4{margin:0;font-size:15px}.tut-vid p{margin:0;font-size:13px;color:var(--muted)}
.tut-yt{position:relative;aspect-ratio:16/9;border-radius:10px;overflow:hidden;background:#000}.tut-yt iframe{position:absolute;inset:0;width:100%;height:100%;border:0}
.tut-breve{aspect-ratio:16/9;border-radius:10px;background:var(--surf2);border:1px dashed var(--line2);display:grid;place-content:center;justify-items:center;gap:6px;color:var(--dim);font-size:22px}.tut-breve span{font-size:13px}
.tut-grade{display:grid;grid-template-columns:minmax(0,1.5fr) minmax(0,1fr);gap:12px;align-items:start}@media (max-width:900px){.tut-grade{grid-template-columns:1fr}}
.tut-lado{display:grid;gap:12px}.tut-grade h3{margin:0;display:flex;align-items:baseline;justify-content:space-between;gap:10px}.tut-grade h3 small{font:600 11px var(--mono);color:var(--dim);letter-spacing:.08em;text-transform:uppercase}
.tut-passos{list-style:none;margin:0;padding:0;display:grid;gap:14px}.tut-passos li{display:flex;gap:14px;align-items:flex-start}
.tut-n{flex:none;width:34px;height:34px;border-radius:50%;display:grid;place-items:center;background:rgba(59,130,246,.15);color:#60A5FA;font:700 13px var(--mono)}
.tut-passos h4{margin:4px 0 3px;font-size:14.5px}.tut-passos p{margin:0;font-size:13.5px;color:var(--muted);line-height:1.5}.tut-passos code{font:600 12.5px var(--mono);background:var(--surf2);border:1px solid var(--line2);padding:2px 7px;border-radius:6px;color:var(--ink)}
.pl-grade{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,300px),1fr));gap:14px}
.pl-card{background:var(--surf);border:1px solid var(--line);border-radius:14px;padding:18px;display:grid;grid-template-rows:auto 1fr auto;gap:12px;color:var(--ink);text-decoration:none;min-width:0;transition:transform .15s ease,border-color .15s ease,box-shadow .15s ease}
a.pl-card:hover{border-color:var(--accent);transform:translateY(-3px);box-shadow:0 10px 24px rgba(0,0,0,.22)}
.pl-card.off{opacity:.62;cursor:default}
.pl-ico{width:44px;height:44px;border-radius:12px;background:var(--accent-soft);color:var(--accent);display:grid;place-items:center}
.pl-ico svg{width:24px;height:24px}
.pl-txt{display:grid;gap:4px}.pl-txt b{font-size:16px;font-weight:800}.pl-txt small{color:var(--muted);font-size:13px;line-height:1.5}
.pl-pe{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.pl-abrir{font-weight:700;color:var(--accent);font-size:14px}
.pl-breve{font-size:12px;font-weight:700;color:var(--muted);border:1px solid var(--line2);border-radius:999px;padding:2px 10px}
.pl-ia{margin-left:auto;font-size:12px;font-weight:700;color:var(--gold);background:var(--gold-soft);border-radius:999px;padding:2px 10px}
.uso-grade{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,420px),1fr));gap:14px}
.uso-vid{background:var(--surf);border:1px solid var(--line);border-radius:14px;padding:16px;display:grid;gap:12px;align-content:start}
.uso-cab{display:flex;gap:12px;align-items:flex-start}.uso-cab h3{margin:4px 0 3px;font-size:16px}.uso-cab p{margin:0;font-size:13.5px;color:var(--muted);line-height:1.5}
.uso-vid video{width:100%;aspect-ratio:16/9;border-radius:10px;background:#000;display:block}
.uso-mais{display:flex;align-items:center;justify-content:space-between;gap:16px;flex-wrap:wrap}.uso-mais>div{flex:1 1 300px}.uso-mais h3{margin:0 0 4px}.uso-mais p{margin:0}
.tut-uma{margin:8px 0 6px;font-size:14px;color:var(--ink)}.tut-uma b{color:#F5B70A}:root[data-theme="light"] .tut-uma b{color:#B45309}
.rb-enc{display:grid;gap:12px}.rb-enc summary{cursor:pointer;font:700 14px var(--font);color:var(--muted);padding:10px 4px}.rb-enc summary small{font-weight:500;color:var(--dim);margin-left:6px}.rb-enc[open] summary{color:var(--ink)}
.secao.tut-baixar,.secao.uso-mais{display:flex}.tut-bt{display:inline-block;justify-self:start;align-self:center;font-size:14px!important;padding:9px 18px!important;box-shadow:0 4px 12px rgba(59,130,246,.25)!important}
.tut-passos.mini .tut-n{width:28px;height:28px;font-size:11.5px}
.tut-copiar{font:600 11.5px var(--font);padding:3px 10px;border-radius:999px;border:1px solid var(--line2);background:transparent;color:var(--accent);cursor:pointer;margin-left:4px}
.tut-seg{background:linear-gradient(160deg,rgba(234,179,8,.14),rgba(234,179,8,.04));border-color:rgba(234,179,8,.35)}.tut-seg small{font:700 11px var(--font);letter-spacing:.1em;text-transform:uppercase;color:var(--gold)}.tut-seg h3{font-size:19px;line-height:1.3}.tut-seg p{margin:0;font-size:13.5px;color:var(--muted);line-height:1.5}html.std #aba-msg::after,html.std #aba-docs::after,html.std #aba-gasto::after,html.std #aba-robo::after{content:"";position:absolute;top:7px;right:7px;width:7px;height:7px;border-radius:50%;background:#EAB308;box-shadow:0 0 0 2px var(--bg)}.docs-cab{display:flex;align-items:center;gap:12px;flex-wrap:wrap}.docs-bts{margin-left:auto;display:inline-flex;gap:8px}.docs-zip{background:transparent;cursor:pointer;font:700 13px var(--font);padding:7px 14px;border-radius:999px;border:1px solid var(--line2);color:var(--accent);text-decoration:none;white-space:nowrap}.docs-zip:hover{border-color:var(--accent)}.docs-zip.baixando{opacity:.6;pointer-events:none}.opc-todos{border-top:1px solid var(--line);margin-top:3px;padding-top:7px}
.aviso-pncp button:hover{background:rgba(234,179,8,.12)}.aviso-pncp button:disabled{opacity:.6;cursor:wait}
:root[data-theme="light"] .top-t{background:#fff;border:1px solid rgba(37,99,235,.12);border-radius:12px;padding:12px 16px;box-shadow:0 2px 10px rgba(15,35,70,.05)}
:root[data-theme="light"] .top h1{color:#0B1730}
@media (min-width:900px){:root[data-theme="light"] .abas{background:#fff;border-right:1px solid rgba(15,35,70,.08)}}
/* etiquetas secundárias mais discretas (número e categoria) */
.tags .tag.num{border-color:transparent;background:transparent;padding-left:0;color:var(--muted)}
.tags .tag.cat{border-color:transparent;background:transparent;color:var(--dim);font-weight:500}
/* barra lateral: só ícones; abre com o nome quando passa o mouse (só em tela grande) */
@media (min-width:900px){
  body{padding-left:68px}
  .wrap{max-width:1360px;padding-left:44px;padding-right:44px}
  .abas{position:fixed;left:0;top:0;bottom:0;width:68px;z-index:60;flex-direction:column;align-items:stretch;gap:4px;margin:0;padding:16px 10px 30px;border-bottom:0;border-right:1px solid var(--line);background:var(--surf);overflow:hidden;transition:width .18s ease,box-shadow .18s ease}
  .abas:hover{width:250px;box-shadow:8px 0 28px rgba(0,0,0,.35)}
  .aba{position:relative;justify-content:flex-start;gap:14px;margin:0;padding:11px 13px;border:0;border-radius:12px;font-size:0;white-space:nowrap}
  .abas:hover .aba{font-size:14px}
  .aba svg{width:24px;height:24px}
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
  .top .conta{gap:0}.top .conta b,.top .conta>a:not(.quem){display:none}  /* no computador: só a bolinha (o resto fica no menu lateral) */
  .top .conta .av{width:40px;height:40px;font-size:13px;box-shadow:0 0 0 1px var(--line2)}.top .conta .quem:hover .av{box-shadow:0 0 0 2px var(--accent)}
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
  .lat-logo .lg-nome{display:none}.lat-logo .lg-nome{font:800 19px var(--font);letter-spacing:-.01em;color:#F3F4F6}.lat-logo .lg-nome b{color:inherit;font-weight:800}:root[data-theme="light"] .lat-logo .lg-nome{color:#11161D}
  .abas:hover .lat-logo .lg-nome{display:block}
  .top .marca,:root[data-theme] .top .marca{display:none!important}
  .top-t{border-left:0;padding-left:0}
  .cab .salva-cab{display:inline-flex;margin-left:auto}.cab .salva-cab+.at{margin-left:6px}
  .cab .salva-cab .salvar-todas{margin-left:0;border:0!important;background:transparent!important;padding:4px 8px;border-radius:8px}
  .cab .salva-cab .salvar-todas:hover{background:var(--gold-soft)!important;color:var(--gold)}
}
/* tela baixa (notebook): menu lateral mais compacto, para o botão Sair não ficar colado na barra do Windows */
@media (min-width:900px) and (max-height:860px){
  .abas{gap:2px;padding:12px 10px 26px;overflow-y:auto;scrollbar-width:none}.abas::-webkit-scrollbar{display:none}
  .aba{padding:8px 13px}.lat-pe{gap:2px;padding-top:6px}.lat-conta{gap:2px}
  .lat-logo{padding-bottom:10px;margin-bottom:4px}.lat-logo img{width:36px}
}
@media (min-width:900px) and (max-height:700px){
  .aba{padding:6px 12px}.lat-conta .av{width:30px;height:30px}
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
.mg-it .venc{display:block;margin-top:4px;color:var(--ink);font-size:12.5px}.mg-it .venc-esp{display:block;margin-top:4px;color:var(--dim);font-size:12px;font-style:italic}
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
.dc-cab{display:flex;gap:16px;align-items:flex-end;justify-content:space-between;flex-wrap:wrap}
.dc-zip{font:700 14px var(--font);padding:10px 16px;border-radius:10px;background:var(--accent);color:#06121f;text-decoration:none;white-space:nowrap}
.dc-res{display:flex;flex-wrap:wrap;gap:8px}.dc-res span{font:600 13px var(--font);padding:6px 12px;border-radius:999px;background:var(--surf);border:1px solid var(--line)}
.dc-grupo h3{margin:6px 0 10px;font-size:15px;color:var(--muted);text-transform:uppercase;letter-spacing:.06em}
.dc-grade{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:12px}
.dc{background:var(--surf);border:1px solid var(--line);border-left:4px solid var(--line2);border-radius:14px;padding:14px 16px;display:grid;gap:10px;align-content:start;transition:opacity .2s}
.dc.ok{border-left-color:var(--good)}.dc.aviso{border-left-color:var(--gold)}.dc.venc{border-left-color:var(--bad)}.dc.falta{border-style:dashed;border-left-style:solid}
.dc.ocupado{opacity:.5;pointer-events:none}.dc.ocupado:has(.lendo){opacity:1}.dc .lendo{opacity:.85}.dc .lendo::before{content:"";display:inline-block;width:12px;height:12px;margin-right:7px;vertical-align:-2px;border:2px solid currentColor;border-right-color:transparent;border-radius:50%;animation:g .7s linear infinite}
.dc-top{display:flex;gap:12px;align-items:flex-start}.dc-ico{flex:none;width:38px;height:38px;border-radius:10px;display:grid;place-items:center;font:800 11px var(--font);background:var(--surf2);color:var(--muted)}
.dc.ok .dc-ico{background:var(--good-bg,rgba(34,197,94,.12));color:var(--good)}.dc.venc .dc-ico{background:var(--bad-bg);color:var(--bad)}.dc.aviso .dc-ico{background:var(--gold-soft);color:var(--gold)}
.dc-tit{flex:1;min-width:0}.dc-tit b{display:block;font-size:14.5px;color:var(--ink)}.dc-tit small{display:block;font-size:12.5px;color:var(--dim);margin-top:2px}
.dc-st{flex:none;font:700 11.5px var(--font);padding:4px 9px;border-radius:999px;background:var(--surf2);color:var(--muted);white-space:nowrap}
.dc.ok .dc-st{color:var(--good)}.dc.aviso .dc-st{color:var(--gold);background:var(--gold-soft)}.dc.venc .dc-st{color:var(--bad);background:var(--bad-bg)}
.dc-arq{font-size:13px;color:var(--ink);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.dc-arq span{color:var(--dim)}
.dc-val{display:flex;align-items:center;gap:10px;font:600 13px var(--font);color:var(--muted)}.dc-val input{font:600 13.5px var(--font);padding:6px 10px;border-radius:8px;border:1px solid var(--line2);background:var(--bg);color:var(--ink);color-scheme:dark}
:root[data-theme="light"] .dc-val input{color-scheme:light}
.dc-bts{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
.dc-bt{font:700 13px var(--font);padding:8px 12px;border-radius:9px;border:0;background:var(--accent);color:#06121f;cursor:pointer;text-decoration:none}
.dc-bt.sec{background:transparent;color:var(--muted);border:1px solid var(--line2)}.dc-bt.sec:hover{color:var(--ink)}.dc-bt.tira:hover{color:var(--bad);border-color:var(--bad)}
.dc-link{margin-left:auto;font:600 12.5px var(--font);color:var(--accent);text-decoration:none}.dc-link:hover{text-decoration:underline}

.dc-mais{min-height:96px;border:1.5px dashed var(--line2);border-radius:14px;background:transparent;color:var(--accent);font:700 14px var(--font);cursor:pointer;display:grid;place-content:center;gap:4px}
.dc-mais small{color:var(--dim);font-weight:500;font-size:12.5px}.dc-mais:hover{background:var(--surf)}
.dc-grade{grid-template-columns:repeat(auto-fill,minmax(min(100%,280px),1fr))}.dc{min-width:0}
.dc-top{display:grid;grid-template-columns:38px minmax(0,1fr);column-gap:12px;row-gap:6px;align-items:start}
.dc-top .dc-ico{grid-row:1 / span 2}.dc-top .dc-st{grid-column:2;grid-row:1;justify-self:start;white-space:normal}.dc-top .dc-tit{grid-column:2;grid-row:2}
.dc-arq{white-space:normal;overflow-wrap:anywhere;line-height:1.4}.dc-link{white-space:nowrap}
.secao{background:var(--surf);border:1px solid var(--line);border-radius:14px;padding:16px 18px;display:grid;gap:12px;min-width:0}
/* MiraRobô */
.rb-ctl{display:flex;flex-wrap:wrap;gap:12px;align-items:center}
.rb-modo{display:inline-flex;border:1px solid var(--line2);border-radius:10px;overflow:hidden}
.rb-modo button{font:700 13px var(--font);padding:9px 14px;border:0;background:transparent;color:var(--muted);cursor:pointer}
.rb-modo button.on{background:var(--accent-soft);color:var(--accent)}.rb-modo button.on.auto{background:var(--gold-soft);color:var(--gold)}
.rb-parar{font:800 13px var(--font);padding:10px 16px;border-radius:10px;border:0;cursor:pointer;background:var(--bad);color:#2a0d0e}
.rb-parar.ret{background:var(--good);color:#06261a}
.rb-int{display:flex;align-items:center;gap:6px;font-size:13px;color:var(--muted)}.rb-int input{width:56px;font:600 13px var(--mono);padding:7px 8px;border-radius:8px;border:1px solid var(--line2);background:var(--bg);color:var(--ink)}
.rb-con{display:inline-flex;align-items:center;gap:7px;margin-left:10px;padding:4px 11px;border-radius:999px;font:600 12.5px var(--font);letter-spacing:0;text-transform:none;vertical-align:middle;color:var(--muted);background:var(--surf2)}.rb-con i{width:10px;height:10px;border-radius:50%;background:var(--muted)}.rb-con.ok{color:var(--good);background:var(--good-bg)}.rb-con.ok i{background:var(--good);box-shadow:0 0 0 3px color-mix(in srgb,var(--good) 25%,transparent);animation:pisca 2s infinite}.rb-con.off{color:var(--bad);background:color-mix(in srgb,var(--bad) 14%,transparent)}.rb-con.off i{background:var(--bad)}.rb-con.net{color:var(--gold);background:var(--gold-soft)}.rb-con.net i{background:var(--gold)}.rb-st{font-size:13px;color:var(--muted)}.rb-st b{color:var(--ink)}
.rb-cab{display:flex;justify-content:space-between;align-items:center;gap:12px}.rb-tira{flex:none;font:600 12px var(--font);padding:6px 12px;border-radius:8px;border:1px solid var(--line2);background:transparent;color:var(--muted);cursor:pointer}.rb-tira:hover{color:var(--bad);border-color:var(--bad)}.lista-de{display:flex;align-items:center;gap:7px;font-size:12.5px;color:var(--muted);margin:-4px 0 12px}.mini-spin{width:11px;height:11px;border:2px solid var(--line2);border-top-color:var(--accent);border-radius:50%;animation:g .8s linear infinite}.rb-tab{width:100%;border-collapse:collapse;font-size:13px}.rb-tab th{font-size:11px;text-transform:uppercase;letter-spacing:.04em;color:var(--dim);text-align:left;padding:6px;border-bottom:1px solid var(--line)}
.rb-tab td{padding:8px 6px;border-bottom:1px solid var(--line);vertical-align:middle}.rb-tab input[type=text]{width:92px;font:600 13px var(--mono);padding:6px 8px;border-radius:8px;border:1px solid var(--line2);background:var(--bg);color:var(--ink)}
.rb-tab .mx input{width:56px}.rb-g{color:var(--good);font-weight:700}.rb-p{color:var(--bad);font-weight:700}.rb-prox{font-family:var(--mono);font-weight:700}
.rb-sw{position:relative;width:42px;height:24px;display:inline-block}.rb-sw input{opacity:0;width:0;height:0}.rb-sw span{position:absolute;inset:0;border-radius:999px;background:var(--line2);cursor:pointer;transition:.2s}.rb-sw span:before{content:"";position:absolute;width:18px;height:18px;left:3px;top:3px;border-radius:50%;background:#fff;transition:.2s}.rb-sw input:checked+span{background:var(--good)}.rb-sw input:checked+span:before{transform:translateX(18px)}
.rb-log{max-height:300px;overflow:auto;font-size:12.5px;display:grid;gap:4px}.rb-log div{padding:5px 8px;border-radius:7px;background:var(--surf2)}.rb-log .erro{color:var(--bad)}.rb-log .ok{color:var(--good)}.rb-log .piso{color:var(--warn)}.rb-log small{color:var(--dim);font-family:var(--mono);margin-right:6px}
.rb-aviso{font-size:13px;line-height:1.5;color:var(--muted);background:var(--surf2);border-radius:10px;padding:10px 12px}.rb-aviso b{color:var(--ink)}
@media(max-width:760px){.rb-tab .so-pc{display:none}}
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
    <img class="marca" src="data:image/png;base64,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" alt="NaMiraPregão" width="174" height="64">
    <img class="marca marca-clara" src="data:image/png;base64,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" alt="NaMiraPregão">
    <div class="top-t"><h1><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round"><circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/></svg>Busca Licitações</h1><p>Licitações com proposta em aberto no PNCP, com filtro por portal</p></div>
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
    <a class="lat-logo" href="/" title="NaMiraPregão" aria-label="NaMiraPregão"><img src="data:image/png;base64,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" alt="" class="lg-esc"><img src="data:image/png;base64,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" alt="" class="lg-cla"><span class="lg-nome">NaMira<b>Pregão</b></span></a>
    <a class="aba" id="aba-lic" href="/" aria-current="page"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round"><circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/></svg>Licitações</a>
    <button type="button" class="aba" id="aba-op" aria-pressed="false" title="Licitações que você salvou"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linejoin="round"><path d="M12 3.5l2.6 5.3 5.9.9-4.3 4.1 1 5.8-5.2-2.7-5.2 2.7 1-5.8-4.3-4.1 5.9-.9z"/></svg>Oportunidades <b id="n-salvas">0</b></button>
    <a class="aba" id="aba-msg" href="/mensagens" title="Mensagens do Pregoeiro e disputas ao vivo (abre em janela separada)"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12a8 8 0 0 1-11.6 7.1L4 20l1-4.6A8 8 0 1 1 21 12z"/></svg>Mensagens do Pregoeiro <b class="nmsg" id="n-msg" hidden>0</b></a>
    <a class="aba" id="aba-alerta" href="/alertas" title="Escolha o que quer receber no e-mail do dia"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M6 8a6 6 0 0 1 12 0c0 7 3 9 3 9H3s3-2 3-9"/><path d="M10.3 21a1.94 1.94 0 0 0 3.4 0"/></svg>Alertas</a>
    <a class="aba" id="aba-docs" href="/documentos" title="Contrato social, certidões e atestados, com aviso de vencimento"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M3 7.5A2.5 2.5 0 0 1 5.5 5H9l2 2.2h7.5A2.5 2.5 0 0 1 21 9.7v7.8a2.5 2.5 0 0 1-2.5 2.5h-13A2.5 2.5 0 0 1 3 17.5z"/><path d="M8.5 13.5l2.2 2.2 4.8-4.8"/></svg>Documentos</a>
    <a class="aba" id="aba-gasto" href="/gastos" title="Quanto o governo comprou de cada produto"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round"><path d="M4 20h16"/><path d="M7 16v-5"/><path d="M12 16V6"/><path d="M17 16v-8"/></svg>Gastos<span class="so-pc">do governo</span></a>
    <a class="aba" id="aba-score" href="/score" target="_blank" rel="noopener" title="MiraScore: veja se um órgão costuma pagar em dia (abre em outra aba)"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" aria-hidden="true"><path d="M4 17a8 8 0 0 1 16 0"/><path d="M12 17l4-5"/><circle cx="12" cy="17" r="1.3" fill="currentColor"/></svg>MiraScore</a>
    <a class="aba" id="aba-robo" href="/robo" hidden title="MiraRobô: lances automáticos nas suas disputas"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><rect x="4" y="8" width="16" height="12" rx="3"/><path d="M12 4v4"/><circle cx="12" cy="3" r="1"/><circle cx="9" cy="14" r="1.3"/><circle cx="15" cy="14" r="1.3"/><path d="M2 13v3M22 13v3"/></svg>MiraRobô</a>
    <!--PAINEL--><a class="aba" id="aba-tut" href="/tutorial" title="Como instalar e atualizar a extensão do NaMiraPregão"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M9 3h6v3a2 2 0 1 0 4 0V3"/><rect x="3" y="6" width="18" height="15" rx="2.5"/><path d="M10 11.5l4 2.5-4 2.5z"/></svg>Tutorial da extensão</a>
    <a class="aba" id="aba-uso" href="/como-usar" title="Vídeos curtos ensinando a usar cada parte do NaMiraPregão"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="M10 8.5l5.5 3.5-5.5 3.5z"/></svg>Como usar</a>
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
          <button type="button" data-t="Produto" aria-pressed="true">Produtos</button>
          <button type="button" data-t="Serviço" aria-pressed="false">Serviços</button>
          <button type="button" data-t="" aria-pressed="false">Todos</button>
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
  const NOVO = "{{NOVO_DOMINIO}}";
  if (NOVO && location.hostname.endsWith(".onrender.com")) {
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
const brl = (v) => v == null ? "não informado" : Number(v) === 0 ? "Sigiloso" : "R$\u00a0" + Number(v).toLocaleString("pt-BR", {minimumFractionDigits: 2, maximumFractionDigits: 2});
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
const CONSULTA = "/score?cnpj=";  // passa pelo site para entrar no MiraScore já logado
const MEUS = ["Compras.gov.br", "ComprasMG", "SISLOG", "Licitar Digital", "Portal de Compras Públicas", "Licitações-e", "Licitanet"];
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
  const todos = !PREF.portais.length;
  const linha = (p, meu) => `<label class="opc${meu ? " meu" : ""}"><input type="checkbox" data-portal="${esc(p)}"${todos || PREF.portais.includes(p) ? " checked" : ""}><span>${esc(p)}</span><span class="n">${c[p] || 0}</span></label>`;
  const gr = MEUS.filter((p) => CUSTO_PORTAL[p] !== "pago"), pg = MEUS.filter((p) => CUSTO_PORTAL[p] === "pago");
  const tudo = (g) => todos || g.every((p) => PREF.portais.includes(p));
  const todosDe = (g, k) => `<label class="opc opc-todos"><input type="checkbox" data-todosgrupo="${k}"${tudo(g) ? " checked" : ""}><span><b>Todos</b></span></label>`;
  $("#f-portal").innerHTML =
    `<div class="sub">Portais gratuitos</div>` + gr.map((p) => linha(p, true)).join("") + todosDe(gr, "gratis") +
    `<div class="sub sub-2">Portais pagos</div>` + pg.map((p) => linha(p, true)).join("") + todosDe(pg, "pago");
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

let SEM_DOURADO = false;  // todas as licitações da lista são dos portais dela: o destaque dourado não diferencia nada
const semDourado = (l) => l.length > 0 && l.every((x) => MEUS.includes(x.portal));
function cartao(x, emSalvas) {
  const dias = diasAte(x.encerramento), meu = MEUS.includes(x.portal) && !SEM_DOURADO;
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
      <h3><a href="/licitacao?id=${encodeURIComponent(x.id)}">${esc(x.orgao)}</a></h3>
      <p class="obj"><a href="/licitacao?id=${encodeURIComponent(x.id)}" title="Abrir a página da licitação">${esc(x.objeto)}</a></p>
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
  SEM_DOURADO = semDourado(lista);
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
  if (p === "Licitanet") return `<span class="selo-cg selo-cln" title="Licitação do Licitanet">${CARRINHO}<span>Licitanet</span></span>`;
  if (p === "SISLOG") return `<span class="selo-cg selo-csl" title="Licitação do SISLOG">${CARRINHO}<span>SISLOG</span></span>`;
  const cor = {"ComprasMG": "selo-mg", "SISLOG": "selo-go", "Licitar Digital": "selo-ld"}[p];
  if (cor) return `<span class="selo-p ${cor}" title="Licitação do ${esc(p)}">${esc(p)}</span>`;
  return `<span class="tag portal${MEUS.includes(p) ? " meu" : ""}">${esc(p)}</span>`;
}
// ===== botão Score: abre o Consulta Pagador com o CNPJ do órgão =====
function htmlNota(cnpj) {
  return `<a class="pag" href="${CONSULTA}${cnpj}" target="_blank" rel="noopener" title="Ver a nota do órgão no MiraScore"><svg class="ic-score" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M4 17a8 8 0 0 1 16 0"/><path d="M12 17l4-5"/><circle cx="12" cy="17" r="1.3" fill="currentColor"/></svg>Score</a>`;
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

document.addEventListener("click", (e) => {  // guarda onde a lista estava antes de abrir uma licitação
  const a = e.target.closest && e.target.closest('.card a[href^="/licitacao"]');
  if (a) try { sessionStorage.setItem("nm_volta_y", String(scrollY)); } catch (er) {}
});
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
  if (DADOS.guardada) h += `<div class="lista-de"><span class="mini-spin"></span>Lista de ${esc(DADOS.atualizado)} · atualizando com o PNCP…</div>`;
  if (DADOS.progresso) h += `<div class="carregando" style="padding:12px 16px"><div class="spin"></div>Carregando os estados: ${DADOS.progresso.feitos} de ${DADOS.progresso.total}. As licitações vão aparecendo enquanto isso.</div>`;
  if (DADOS.erros.length && !DADOS.progresso) h += `<div class="aviso aviso-pncp" title="${esc("Não vieram: " + DADOS.erros.join("; "))}"><span>⚠️ O PNCP está lento agora. Algumas licitações podem não ter aparecido.</span><button type="button" id="tentar">↻ Tentar de novo</button></div>`;
  if (ITENS_BUSCANDO && ITENS_BUSCANDO === chaveItens()) h += `<p class="loc" style="margin:0 0 10px">🔎 Procurando "${esc($("#q").value.trim())}" também dentro dos itens das licitações…</p>`;
  if (DADOS.cortadas.length) h += `<div class="aviso">Muitas licitações em ${esc(DADOS.cortadas.join(", "))}: mostrando as 5.000 primeiras de cada uma. Use a palavra-chave para achar o que procura.</div>`;
  if (!lista.length) h += `<div class="vazio"><b>Nenhuma licitação com esses filtros</b>Tente marcar mais portais ou modalidades, ou mudar a palavra-chave.</div>`;
  SEM_DOURADO = semDourado(lista);
  h += lista.slice(0, MOSTRAR).map((x) => cartao(x)).join("");
  if (lista.length > MOSTRAR) h += `<button type="button" class="mais" id="mais">Mostrar mais (${(lista.length - MOSTRAR).toLocaleString("pt-BR")} restantes)</button>`;
  $("#res").innerHTML = h;
  if (document.documentElement.classList.contains("std")) $("#res").querySelectorAll("a.pag").forEach((a) => { a.href = "/score"; a.removeAttribute("target"); });
  const tn = $("#tentar"); if (tn) tn.onclick = () => { tn.disabled = true; tn.textContent = "Buscando…"; $("#f").requestSubmit(); };
  try {  // voltou da página de uma licitação: põe a lista no mesmo ponto onde estava
    const vy = sessionStorage.getItem("nm_volta_y");
    if (vy && DADOS && !DADOS.progresso) { sessionStorage.removeItem("nm_volta_y"); requestAnimationFrame(() => scrollTo(0, +vy)); }
  } catch (e) {}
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
  if (!DADOS.progresso && !DADOS.erros.length) {  // tudo veio certo: guarda para não buscar de novo ao recarregar
    const {itens, erros, cortadas, atualizado, status} = DADOS;
    try { localStorage.setItem(chaveVarios(modo), JSON.stringify({quando: Date.now(), d: {itens, erros, cortadas, atualizado, status}})); } catch (e) {}
  }
}
const FRESCA = 30 * 60 * 1000;  // lista buscada há menos de 30 min: recarregar a página não busca de novo
const chaveVarios = (modo) => "busca_ultima_" + modo + "_" + PREF.mods.slice().sort().join(",");
async function buscar(forcar) {
  const uf = $("#uf").value, meu = ++pedido;
  if (uf === "BR" || uf === "MEUS") {
    PREF.uf = uf; salvar(); MOSTRAR = 40;
    let velha = null;
    try { velha = JSON.parse(localStorage.getItem(chaveVarios(uf)) || "null"); } catch (e) {}
    if (!forcar && velha && Date.now() - velha.quando < FRESCA && velha.d) {
      DADOS = Object.assign(velha.d, {uf, progresso: null, carregando: new Set(), vistos: new Set(velha.d.itens.map((x) => x.id)), doCache: velha.quando});
      UFSEL = []; desenhar(); return;
    }
    $("#bt").disabled = true;
    try { await buscarVarios(meu, UFS.map((u) => u[0]), true, uf); } finally { if (meu === pedido) $("#bt").disabled = false; }
    return;
  }
  PREF.uf = uf; salvar(); MOSTRAR = 40; desenharUfs();
  $("#bt").disabled = true;
  // mostra na hora a última lista guardada deste estado (até 24 h) e atualiza por trás
  const chave = "busca_ultima_" + uf + "_" + PREF.mods.slice().sort().join(",");
  let velha = null;
  try { velha = JSON.parse(localStorage.getItem(chave) || "null"); } catch (e) {}
  if (!forcar && velha && Date.now() - velha.quando < FRESCA && velha.d && velha.d.uf === uf) {
    DADOS = Object.assign(velha.d, {guardada: false, doCache: velha.quando}); desenhar(); $("#bt").disabled = false; return;
  }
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
    if (d.itens.length) { try { localStorage.setItem(chave, JSON.stringify({quando: Date.now(), d})); } catch (e) {} }  // guarda mesmo se faltou alguma parte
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
  if (DADOS.uf !== "BR" && DADOS.uf !== "MEUS" && !DADOS.guardada && DADOS.erros && DADOS.erros.length) return buscar(true);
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
  const k = e.target.dataset.todosgrupo, p = e.target.dataset.portal; if (k == null && p == null) return;
  const lista = [...document.querySelectorAll("#f-portal [data-portal]")].map((x) => x.dataset.portal);
  const grupo = k != null ? MEUS.filter((x) => (CUSTO_PORTAL[x] === "pago") === (k === "pago")) : [p];
  let sel = PREF.portais.length ? PREF.portais.filter((x) => x !== "__nenhum__") : lista.slice();
  sel = e.target.checked ? [...new Set(sel.concat(grupo))] : sel.filter((x) => !grupo.includes(x));
  PREF.portais = lista.every((x) => sel.includes(x)) ? [] : sel.length ? sel : ["__nenhum__"];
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
  alvo.querySelector("#sec-docs").innerHTML = `<h3 class="docs-cab">Documentos do edital (${d.arquivos.length})${d.arquivos.length ? `<span class="docs-bts"><button type="button" class="docs-zip docs-todos" title="Baixa cada documento direto, um por um">⬇ Baixar todos</button><a class="docs-zip docs-z" href="/api/edital/zip?id=${encodeURIComponent(x.id)}" title="Baixar todos os documentos num arquivo .zip">.zip</a></span>` : ""}</h3>` +
    (d.erros && d.erros.length ? `<div class="aviso">O PNCP não respondeu para ${esc(d.erros.join("; "))}.</div>` : "") + docs;
  const zb = alvo.querySelector(".docs-z");
  if (zb) zb.addEventListener("click", () => { zb.classList.add("baixando"); zb.textContent = "Preparando…"; setTimeout(() => { zb.classList.remove("baixando"); zb.textContent = ".zip"; }, 12000); });
  const tb = alvo.querySelector(".docs-todos");
  if (tb) tb.addEventListener("click", async () => {
    tb.classList.add("baixando");
    for (let i = 0; i < d.arquivos.length; i++) {
      tb.textContent = `Baixando ${i + 1} de ${d.arquivos.length}…`;
      const a = document.createElement("a");
      a.href = `/api/edital/arquivo?id=${encodeURIComponent(x.id)}&n=${i}`; a.download = ""; document.body.appendChild(a); a.click(); a.remove();
      await new Promise((r) => setTimeout(r, 1200));
    }
    tb.textContent = "✓ Pronto"; setTimeout(() => { tb.classList.remove("baixando"); tb.textContent = "⬇ Baixar todos"; }, 4000);
  });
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
  if (v >= 1e9) return "R$\u00a0" + (v / 1e9).toLocaleString("pt-BR", {maximumFractionDigits: 1}) + " bi";
  if (v >= 1e6) return "R$\u00a0" + (v / 1e6).toLocaleString("pt-BR", {maximumFractionDigits: 1}) + " mi";
  if (v >= 1e3) return "R$\u00a0" + (v / 1e3).toLocaleString("pt-BR", {maximumFractionDigits: 0}) + " mil";
  return brl(v);
}
function sem_acentoLen(q) { return semAc(q).replace(/\s+/g, "").length; }
async function paginaGastos() {
  document.querySelector("#f").hidden = true;
  document.querySelector(".grade").hidden = true;
  const alvo = document.createElement("main");
  alvo.className = "pg"; alvo.id = "pg";
  document.querySelector(".grade").after(alvo);
  document.title = "Gastos do governo · NaMiraPregão";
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
  document.title = "Meus alertas · NaMiraPregão";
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

// ===== Mensagens do pregoeiro: lidas pela extensão do NaMiraPregão no Chrome =====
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
if (JANELA) (document.readyState === "loading" ? (f) => addEventListener("DOMContentLoaded", f) : (f) => f())(() => {  // a janela separada não tem barra do navegador: botão próprio para atualizar
  const b = document.createElement("button"); b.id = "jan-atu"; b.type = "button"; b.textContent = "↻ Atualizar"; b.title = "Atualizar as mensagens agora (F5)";
  b.onclick = () => { b.disabled = true; b.textContent = "↻ Atualizando…"; location.reload(); };
  document.body.appendChild(b);
});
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
const brl4 = (v) => "R$\u00a0" + Number(v).toLocaleString("pt-BR", {minimumFractionDigits: 2, maximumFractionDigits: 4});  // lances têm até 4 casas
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
  document.title = "Mensagens do Pregoeiro · NaMiraPregão";
  $("#aba-msg").setAttribute("aria-current", "page");
  const icone = document.querySelector("#aba-msg svg").outerHTML;
  const topo = `<a class="voltar" href="/">← Voltar para a busca</a>
    <div><h2 class="g-tit"><span class="g-ico">${icone}</span>Mensagens do Pregoeiro</h2>
    <p class="g-nota" style="margin:6px 0 0">As mensagens das licitações que você acompanha, lidas pela extensão do NaMiraPregão no Chrome.</p></div>`;
  let LIC = [], sel = null, filtro = "meus", verTodosItens = false, verVisitadas = false, VISITADAS = 0;
  const VENC = {};  // compra -> {t, dados: {item: vencedor ou null}}
  const hms = (ms) => { const s = Math.max(0, Math.floor(ms / 1000)); return [s / 3600, (s % 3600) / 60, s % 60].map((v) => String(Math.floor(v)).padStart(2, "0")).join(":"); };
  async function carregar() {
    const r = await pedirExtensao({pedido: "dados"});
    if (!r) {
      alvo.innerHTML = topo + `<section class="secao"><h3>Instale a extensão do NaMiraPregão</h3>
        <p class="txt">As mensagens do pregoeiro são lidas no seu navegador, enquanto a licitação está aberta no Compras.gov.br. Para isso, instale a extensão <b>NaMiraPregão</b> no Chrome e abra esta página de novo.</p><p class="txt">É <b>uma extensão só</b> para as Mensagens do pregoeiro e o MiraRobô: se já instalou para o robô, não precisa instalar de novo. <a href="/tutorial">Ver como instalar →</a></p></section>`;
      return false;
    }
    LIC = Object.values(r.compras || {}).map((c) => {
      const i = c.info || {}, msgs = Object.values(c.msgs || {}).sort((a, b) => (a.quando < b.quando ? 1 : -1));
      const prazos = msgs.filter((m) => m.paraMim && prazoDe(m) > Date.now()).map((m) => ({fim: prazoDe(m), item: m.item}));
      const cid = String(c.id || ""), porId = /^\d{17}$/.test(cid) ? `${MOD_CN[+cid.slice(6, 8)] || "Compra"} ${+cid.slice(8, 13)}/${cid.slice(13)}` : "Compra " + cid;
      return {id: c.id, chave: String(i.chaveCompraPncp || ""), novas: c.novas || 0, titulo: i.numero ? `${MOD_CN[i.modalidade] || "Compra"} ${i.numero}/${i.ano}` : porId,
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
  function vencedores(l, itens) {  // vencedor de cada item, quando o órgão já publicou o resultado no PNCP
    const v = VENC[l.id];
    if ((l.chave.length !== 25 && !/^\d{17}$/.test(String(l.id))) || !itens.length || (v && Date.now() - v.t < 15 * 60000)) return;
    VENC[l.id] = {t: Date.now(), dados: (v || {}).dados || {}};
    fetch("/api/vencedores?k=" + encodeURIComponent(l.chave) + "&c=" + encodeURIComponent(l.id) + "&itens=" + itens.map((i) => i.n).join(","), {credentials: "same-origin"})
      .then((r) => r.ok ? r.json() : null).then((d) => { if (d) { VENC[l.id].dados = d; if (sel === l.id) desenhar(); } }).catch(() => {});
  }
  function linhaVenc(l, i) {
    const v = ((VENC[l.id] || {}).dados || {})[String(i.n)];
    if (v) return `<span class="ln venc">🏆 Vencedor: <b>${esc(v.nome)}</b>${/micro|pequeno|me\b|epp/i.test(v.porte) ? " · ME/EPP" : ""}${v.valor != null ? ` · <b class="bom">${brl4(v.valor)}</b> /un.` : ""}</span>`;
    if (i.disp && dispAcabou(i.disp) && VENC[l.id] && VENC[l.id].dados && String(i.n) in VENC[l.id].dados) return `<span class="ln venc-esp">Vencedor: o órgão ainda não publicou o resultado</span>`;
    return "";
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
    const disputando = (i) => i.participo || l.meus.includes(String(i.n));  // o vencedor só interessa nos itens que a pessoa disputa
    vencedores(l, l.itens.filter(disputando));
    alvo.innerHTML = topo + `
      ${urg ? `<div class="mg-agora">⏱ <b class="t" data-fim="${urg.prazo.fim}">${hms(urg.prazo.fim - Date.now())}</b><span><b>${esc(urg.titulo)}</b>${urg.prazo.item ? " · item " + esc(urg.prazo.item) : ""} · prazo pedido pelo pregoeiro</span></div>` : ""}
      <div class="mg"><div class="mg-lista">${LIC.map((x) => `<button type="button" class="mg-c${x.id === sel ? " on" : ""}${x.novas ? " novo" : ""}" data-l="${x.id}">
          <span class="l1"><b>${esc(x.titulo)}</b>${x.novas ? `<span class="nmsg">${x.novas}</span>` : ""}</span>
          <span class="org">${esc(x.orgao)}</span>
          ${x.itens.filter((i) => i.convocado).map((i) => `<span class="pos-m" style="color:var(--gold)">📣 ${i.pos ? i.pos + "º no item " + i.n + " · Convocada" : "Convocada no item " + i.n}</span>`).join("")}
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
                ${disputando(i) ? linhaVenc(l, i) : ""}${i.disp && i.disp.fora && !dispAcabou(i.disp) ? `<span class="ln mau">fora dos ${i.disp.foraDe || 10} melhores</span>` : ""}${i.chatAberto ? `<span class="ln" style="color:var(--good);font-weight:700">💬 chat aberto com você</span>` : ""}</span>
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
  cx.innerHTML = `<div class="sup-top"><span class="av">${esc((window.SL_DONA || "S")[0])}</span><div><b>MiraChat</b><small>Fale com a gente · ${esc(window.SL_DONA || "")} responde por aqui mesmo</small></div><button type="button" title="Fechar" aria-label="Fechar"><svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"><path d="M6 6l12 12M18 6L6 18"/></svg></button></div>` + supCaixaHTML("Escreva sua mensagem…");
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
if (window.SL_PAPEL === "dona") { const ar = document.getElementById("aba-robo"); if (ar) ar.hidden = false; }
if (window.SL_PAPEL === "dona") {
  supNovas(document.getElementById("n-sup")); setInterval(() => supNovas(document.getElementById("n-sup")), 60000);
}
function paginaAtendimento() {
  document.querySelector("#f").hidden = true;
  document.querySelector(".grade").hidden = true;
  const alvo = document.createElement("main");
  alvo.className = "pg"; alvo.id = "pg";
  document.querySelector(".grade").after(alvo);
  document.title = "MiraChat · NaMiraPregão";
  const aba = document.getElementById("aba-sup"); if (aba) aba.setAttribute("aria-current", "page");
  if (window.SL_PAPEL !== "dona") { alvo.innerHTML = `<div class="aviso">Esta página é só da administradora.</div>`; return; }
  alvo.innerHTML = `<a class="voltar" href="/">← Voltar para a busca</a><div><h2 class="g-tit"><span class="g-ico">${aba ? aba.querySelector("svg").outerHTML : ""}</span>MiraChat</h2>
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

// ===================== MiraRobô (configuração; quem dá o lance é a extensão, na tela do Compras.gov.br) =====================
async function paginaRobo() {
  document.querySelector("#f").hidden = true;
  document.querySelector(".grade").hidden = true;
  const alvo = document.createElement("main");
  alvo.className = "pg"; alvo.id = "pg";
  document.querySelector(".grade").after(alvo);
  document.title = "MiraRobô · NaMiraPregão";
  const aba = $("#aba-robo"); if (aba) { aba.hidden = false; aba.setAttribute("aria-current", "page"); }
  const icone = aba ? aba.querySelector("svg").outerHTML : "";
  const topo = `<a class="voltar" href="/">← Voltar para a busca</a>
    <div><h2 class="g-tit"><span class="g-ico">${icone}</span>MiraRobô <span class="rb-con" id="rb-con"><i></i><span></span></span></h2>
    <p class="g-nota" style="margin:6px 0 0">Lances automáticos nas suas disputas, com piso de segurança. Quem dá o lance é a extensão, na tela do Compras.gov.br aberta no seu Chrome.</p></div>`;
  const num = (t) => { const s = String(t || "").trim().replace(/[^\d,.]/g, ""); const v = s.includes(",") ? s.replace(/\./g, "").replace(",", ".") : s; return v === "" ? null : Number(v); };
  const vbr = (v) => v == null || isNaN(v) ? "" : Number(v).toLocaleString("pt-BR", {minimumFractionDigits: 2, maximumFractionDigits: 4, useGrouping: false});
  let ROBO = null, LIC = [], montado = "";
  async function salvar(extra) {
    Object.assign(ROBO, extra || {});
    await pedirExtensao({pedido: "roboSalvar", robo: {cfg: ROBO.cfg, modo: ROBO.modo, pausado: ROBO.pausado, intervalo: ROBO.intervalo}});
    atualizar();
  }
  function lerLinha(k) {
    const tr = alvo.querySelector(`tr[data-k="${k}"]`); if (!tr) return;
    const c = ROBO.cfg[k] = ROBO.cfg[k] || {};
    c.piso = num(tr.querySelector(".piso").value); c.passo = num(tr.querySelector(".passo").value) || 0.01; c.max = num(tr.querySelector(".max").value) || 100;
    const lig = tr.querySelector(".lig");
    if (lig.checked && !(c.piso > 0)) { lig.checked = false; alert("Coloque o seu piso (o menor valor que você aceita) antes de ligar o robô neste item."); }
    c.ligado = lig.checked;
  }
  function montar() {
    const chave = LIC.map((l) => l.id + (l.acabou ? "!" : "") + ":" + l.itens.map((i) => i.n).join(",")).join("|");
    if (chave === montado && alvo.querySelector(".rb-tab, .rb-vazio")) return;
    montado = chave;
    const secao = (l) => `<section class="secao"><div class="rb-cab"><h3 style="margin:0">${esc(l.titulo)} <small style="color:var(--muted);font-weight:500">${esc(l.orgao || "")}</small></h3><button type="button" class="rb-tira" data-id="${esc(l.id)}" data-visto="${l.visto}">✕ Remover</button></div>
        <div style="overflow:auto"><table class="rb-tab"><thead><tr><th>Item</th><th class="so-pc">Descrição</th><th>Melhor valor</th><th>Seu lance</th><th>Situação</th><th>Piso (R$)</th><th>Baixar (R$)</th><th class="mx" title="Número máximo de lances que o robô pode dar neste item">Máx. lances</th><th>Próximo lance</th><th>Robô</th></tr></thead><tbody>
        ${l.itens.map((i) => { const k = l.id + "|" + i.n, c = (ROBO.cfg || {})[k] || {}; return `<tr data-k="${k}"><td><b>${esc(i.n)}</b></td><td class="so-pc">${esc((i.descricao || "").slice(0, 40))}</td>
          <td class="mel"></td><td class="meu"></td><td class="sit"></td>
          <td><input type="text" class="piso" inputmode="decimal" placeholder="ex.: 4,50" value="${vbr(c.piso)}"></td>
          <td><input type="text" class="passo" inputmode="decimal" value="${vbr(c.passo || 0.01)}"></td>
          <td class="mx"><input type="text" class="max" inputmode="numeric" value="${c.max || 100}"></td>
          <td class="rb-prox"></td><td><label class="rb-sw"><input type="checkbox" class="lig"${c.ligado ? " checked" : ""}><span></span></label></td></tr>`; }).join("")}
        </tbody></table></div></section>`;
    const ATIVAS = LIC.filter((l) => !l.acabou), ENCERRADAS = LIC.filter((l) => l.acabou);
    alvo.innerHTML = topo + `
      <section class="secao"><div class="rb-ctl">
        <div class="rb-modo"><button type="button" data-modo="ensaio">✎ Ensaio</button><button type="button" data-modo="auto" class="auto">⚡ Automático</button></div>
        <label class="rb-int">Intervalo entre lances <input type="text" id="rb-int" inputmode="numeric"> s</label>
        <button type="button" class="rb-parar" id="rb-parar">⏸ Parar tudo</button>
        <span class="rb-st" id="rb-st"></span></div>
        <div class="rb-aviso" id="rb-aviso"></div></section>
      ${ATIVAS.length ? ATIVAS.map(secao).join("") : `<section class="secao rb-vazio"><p class="txt">Nenhuma disputa em andamento. Abra a <b>sala de disputa</b> no Compras.gov.br (com a extensão instalada): os itens em que você participa aparecem aqui.</p></section>`}
      ${ENCERRADAS.length ? `<details class="rb-enc"><summary>Disputas encerradas (${ENCERRADAS.length}) <small>o robô não dá lances nelas · somem sozinhas em 2 dias</small></summary>${ENCERRADAS.map(secao).join("")}</details>` : ""}
      <section class="secao"><div style="display:flex;justify-content:space-between;align-items:center"><h3 style="margin:0">O que o robô fez</h3><button type="button" id="rb-limpa" style="font:600 12px var(--font);padding:6px 12px;border-radius:8px;border:1px solid var(--line2);background:transparent;color:var(--muted);cursor:pointer">Limpar</button></div><div class="rb-log" id="rb-log"></div></section>`;
    alvo.querySelectorAll(".rb-modo button").forEach((b) => b.onclick = () => {
      if (b.dataset.modo === "auto" && ROBO.modo !== "auto" && !confirm("No AUTOMÁTICO o robô ENVIA os lances sozinho, sempre acima do piso de cada item.\n\nConfira os pisos antes. Ligar o automático?")) return;
      salvar({modo: b.dataset.modo});
    });
    $("#rb-int").value = ROBO.intervalo || 20;
    $("#rb-int").onchange = () => { let v = Math.round(num($("#rb-int").value) || 20); if (v < 5) v = 5; $("#rb-int").value = v; salvar({intervalo: v}); };
    $("#rb-parar").onclick = () => salvar({pausado: !ROBO.pausado});
    alvo.querySelectorAll(".rb-tira").forEach((b) => b.onclick = async () => {
      if (!confirm("Remover esta disputa do robô?\n\nO robô para de dar lances nos itens dela. Se você abrir essa sala de disputa de novo no Compras.gov.br, ela volta a aparecer aqui.")) return;
      let o = {}; try { o = JSON.parse(localStorage.getItem("rb-ocultas") || "{}"); } catch (e) {}
      o[b.dataset.id] = Number(b.dataset.visto) || Date.now(); try { localStorage.setItem("rb-ocultas", JSON.stringify(o)); } catch (e) {}
      Object.keys(ROBO.cfg).forEach((k) => { if (k.split("|")[0] === b.dataset.id) ROBO.cfg[k].ligado = false; });
      montado = null; await salvar();
    });
    $("#rb-limpa").onclick = async () => { await pedirExtensao({pedido: "roboLimparLog"}); atualizar(); };
    alvo.querySelectorAll("tr[data-k]").forEach((tr) => {
      tr.querySelectorAll("input").forEach((x) => x.onchange = () => { lerLinha(tr.dataset.k); salvar(); });
    });
  }
  async function atualizar() {
    const [r, d] = await Promise.all([pedirExtensao({pedido: "robo"}), pedirExtensao({pedido: "dados"})]);
    if (!r || !d) {
      alvo.innerHTML = topo + `<section class="secao"><h3>Instale a extensão do NaMiraPregão (versão 0.16 ou mais nova)</h3><p class="txt">O robô funciona pela extensão, no seu Chrome, com a sala de disputa do Compras.gov.br aberta.</p><p class="txt">É <b>a mesma extensão</b> das Mensagens do pregoeiro: se já instalou, só atualize para a versão nova. <a href="/tutorial">Ver como instalar →</a></p></section>`;
      montado = ""; return;
    }
    ROBO = r.robo; ROBO.cfg = ROBO.cfg || {};
    const agora = Date.now();
    let ocultas = {}; try { ocultas = JSON.parse(localStorage.getItem("rb-ocultas") || "{}"); } catch (e) {}
    LIC = Object.values(d.compras || {}).filter((c) => c.disputa && Object.keys(c.disputa).length && agora - (c.visto || 0) < 2 * 86400e3 && !(ocultas[c.id] >= (c.visto || 0)))
      .sort((a, b) => (b.visto || 0) - (a.visto || 0)).map((c) => {
        const i = c.info || {};
        const itens = Object.keys(c.disputa).sort((a, b) => a - b).map((n) => Object.assign({n}, (c.itens || []).find((x) => String(x.n) === n) || {}, {disp: c.disputa[n]}));
        return {id: c.id, visto: c.visto || 0, titulo: i.numero ? `${MOD_CN[i.modalidade] || "Compra"} ${i.numero}/${i.ano}` : "Compra " + c.id, orgao: i.nomeUasg || "", itens, acabou: itens.every((x) => dispAcabou(x.disp))};
      });
    montar();
    // controles
    alvo.querySelectorAll(".rb-modo button").forEach((b) => b.classList.toggle("on", b.dataset.modo === (ROBO.modo || "ensaio")));
    const pb = $("#rb-parar"); pb.textContent = ROBO.pausado ? "▶ Retomar" : "⏸ Parar tudo"; pb.classList.toggle("ret", !!ROBO.pausado);
    const lig = Object.values(ROBO.cfg).filter((c) => c.ligado).length;
    $("#rb-st").innerHTML = ROBO.pausado ? "<b>Pausado.</b> Nenhum lance será dado." : `<b>${lig}</b> item${lig === 1 ? "" : "s"} com robô ligado · modo <b>${ROBO.modo === "auto" ? "Automático" : "Ensaio"}</b>`;
    $("#rb-aviso").innerHTML = ROBO.modo === "auto"
      ? "⚡ <b>Automático:</b> quando alguém passar na sua frente, o robô dá o lance (melhor valor − o quanto baixar), <b>nunca abaixo do seu piso</b>. Deixe a sala de disputa aberta no Chrome e o computador ligado."
      : "✎ <b>Ensaio:</b> o robô <b>só preenche</b> o valor no campo \"Novo lance\" do Compras.gov.br e marca em amarelo. <b>Você confere e clica</b> em Enviar lance. Use para testar antes de ligar o automático.";
    // linhas
    for (const l of LIC) for (const i of l.itens) {
      const tr = alvo.querySelector(`tr[data-k="${l.id}|${i.n}"]`); if (!tr) continue;
      const dp = i.disp || {}, c = ROBO.cfg[l.id + "|" + i.n] || {};
      tr.querySelector(".mel").textContent = dp.melhor != null ? brl4(dp.melhor) : "—";
      tr.querySelector(".meu").textContent = dp.meu != null ? brl4(dp.meu) : "—";
      const enc = dispAcabou(dp);
      tr.querySelector(".sit").innerHTML = enc ? "Encerrado" : dp.ganhando ? `<span class="rb-g">🥇 Ganhando</span>` : `<span class="rb-p">Perdendo${dp.pos ? " · " + dp.pos + "º" : ""}</span>`;
      const passo = c.passo || 0.01, prox = dp.melhor != null ? Math.round((dp.melhor - passo) * 10000) / 10000 : null;
      tr.querySelector(".rb-prox").innerHTML = enc ? "—" : dp.ganhando ? `<span style="color:var(--dim)">— em 1º</span>` : prox == null ? "—" : c.piso > 0 && prox < c.piso ? `<span style="color:var(--warn)">no piso</span>` : brl4(prox);
      const ch = tr.querySelector(".lig"); if (document.activeElement !== ch) ch.checked = !!c.ligado;
    }
    const nomes = {}; LIC.forEach((l) => { nomes[l.id] = l.titulo; });
    $("#rb-log").innerHTML = (r.roboLog || []).slice(0, 40).map((x) => `<div class="${x.tipo || ""}"><small>${new Date(x.q).toLocaleTimeString("pt-BR")}</small>${x.item ? `<b>${esc(nomes[x.compra] || "")} · item ${esc(x.item)}:</b> ` : ""}${esc(x.txt)}</div>`).join("") || `<div style="color:var(--dim)">Nada ainda.</div>`;
  }
  // bolinha de conexão: verde = extensão ativa, vermelho = desconectada, amarelo = sem internet
  let conEstado = "";
  async function conexao() {
    const st = !navigator.onLine ? "net" : (await pedirExtensao({pedido: "robo"})) ? "ok" : "off";
    conEstado = st; pintaCon();
  }
  function pintaCon() {
    const el = $("#rb-con"); if (!el || !conEstado) return;
    el.className = "rb-con " + conEstado;
    el.querySelector("span").textContent = {ok: "Extensão ativa", off: "Extensão desconectada", net: "Sem internet"}[conEstado];
    el.title = {ok: "A extensão do NaMiraPregão está ligada neste Chrome", off: "Ligue a extensão do NaMiraPregão neste Chrome (chrome://extensions)", net: "Seu computador está sem internet"}[conEstado];
  }
  new MutationObserver(() => { const el = $("#rb-con"); if (el && !el.classList.contains(conEstado)) pintaCon(); }).observe(alvo, {childList: true});
  window.addEventListener("online", conexao); window.addEventListener("offline", conexao);
  await atualizar(); await conexao();
  setInterval(conexao, 5000);
  setInterval(() => { if (!alvo.contains(document.activeElement) || document.activeElement.type === "checkbox" || document.activeElement.tagName === "BUTTON") atualizar(); }, 2000);
}

// ===== Tutorial da extensão: baixar, instalar e atualizar =====
// ===== página Como usar: vídeos curtos com legenda, guardados no próprio site (pasta videos/) =====
const VIDEOS_USO = [
  ["busca", "Como buscar licitações", "Digite o que você vende, escolha o estado e abra os detalhes da licitação."],
  ["alertas", "Como criar alertas", "Receba todo dia de manhã, no e-mail, só as licitações novas do seu ramo."],
  ["documentos", "Meus Documentos", "Guarde certidões e documentos, veja o que está vencendo e baixe tudo de uma vez."],
  ["gastos", "Quanto o governo comprou", "Descubra quem compra o seu produto e o preço que o governo pagou."],
];
function paginaComoUsar() {
  document.querySelector("#f").hidden = true;
  document.querySelector(".grade").hidden = true;
  const alvo = document.createElement("main");
  alvo.className = "pg"; alvo.id = "pg";
  document.querySelector(".grade").after(alvo);
  document.title = "Como usar · NaMiraPregão";
  const aba = $("#aba-uso"); if (aba) aba.setAttribute("aria-current", "page");
  const icone = aba ? aba.querySelector("svg").outerHTML : "";
  alvo.innerHTML = `<a class="voltar" href="/">← Voltar para a busca</a>
    <div><h2 class="g-tit"><span class="g-ico">${icone}</span>Como usar</h2>
    <p class="g-nota" style="margin:6px 0 0">Vídeos curtos, com legenda, mostrando passo a passo cada parte do NaMiraPregão. Não precisa de som.</p></div>
    <div class="uso-grade">${VIDEOS_USO.map(([k, tit, txt], i) => `<section class="uso-vid"><div class="uso-cab"><b class="tut-n">${String(i + 1).padStart(2, "0")}</b><div><h3>${tit}</h3><p>${txt}</p></div></div>
      <video controls playsinline preload="none" poster="/videos/${k}.jpg?v=2"><source src="/videos/${k}.mp4?v=1" type="video/mp4"></video></section>`).join("")}</div>
    <section class="secao uso-mais"><div><h3>Extensão, Mensagens e MiraRobô</h3><p class="g-nota">Como instalar a extensão no Chrome e usar as Mensagens do pregoeiro e o MiraRobô.</p></div><a class="tut-bt" href="/tutorial">Ver tutorial da extensão →</a></section>`;
  alvo.querySelectorAll("video").forEach((v) => v.addEventListener("play", () => alvo.querySelectorAll("video").forEach((o) => { if (o !== v) o.pause(); })));
}
const VIDEOS_TUT = {instalar: "", mensagens: "", robo: ""};  // links do YouTube (quando gravados)
const PAINEL_ICO = {
  leitor: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h4"/><path d="M14 3v5h5v3"/><circle cx="16.5" cy="16.5" r="3.5"/><path d="M19 19l2.5 2.5"/></svg>',
  fornecedor: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M3 9l1.5-5h15L21 9"/><path d="M4 9v11h16V9"/><path d="M3 9h18"/><path d="M9 20v-6h6v6"/></svg>',
  calculadora: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><rect x="5" y="3" width="14" height="18" rx="2"/><path d="M8 7h8"/><path d="M8 12h.01M12 12h.01M16 12h.01M8 16h.01M12 16h.01M16 16h.01"/></svg>',
  proposta: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z"/><path d="M14 3v5h5"/><path d="M9 15l2 2 4-4"/></svg>',
  manifestacao: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z"/><path d="M14 3v5h5"/><path d="M9 13h6M9 17h4"/></svg>',
};
const PAINEL_FERR = [
  {k: "leitor", nome: "Leitor de Edital", txt: "Lê o edital e o termo de referência e resume o que importa: objeto, itens, prazos, documentos exigidos e pontos de atenção.", ia: true, href: "/leitor"},
  {k: "fornecedor", nome: "Buscador de Fornecedor", txt: "Monta as buscas do produto e guarda os fornecedores encontrados, com preço e se atendem ao edital.", ia: true, href: "/fornecedor"},
  {k: "calculadora", nome: "Calculadora de Lances", txt: "Calcula custo, frete, DAS e margem e mostra até onde dá para baixar o lance sem ter prejuízo. Guarda as disputas na agenda.", ia: true, href: "/calculadora"},
  {k: "proposta", nome: "Gerador de Proposta", txt: "Preenche a proposta comercial com os dados da empresa e do item, pronta para baixar em PDF.", ia: true, href: "/proposta"},
  {k: "manifestacao", nome: "Manifestação", txt: "Confere a proposta e a habilitação do concorrente pela Lei 14.133/2021 e gera o texto para desclassificar ou inabilitar.", ia: true, href: "/manifestacao"},
];
function paginaPainel() {
  document.querySelector("#f").hidden = true;
  document.querySelector(".grade").hidden = true;
  const alvo = document.createElement("main");
  alvo.className = "pg"; alvo.id = "pg";
  document.querySelector(".grade").after(alvo);
  document.title = "Painel do Licitante · NaMiraPregão";
  document.documentElement.classList.add("nm-black", "nm-area");  // visual Black na área do Painel do Licitante
  const aba = $("#aba-painel"); if (aba) aba.setAttribute("aria-current", "page");
  const icone = aba ? aba.querySelector("svg").outerHTML : "";
  const cartao = (f) => {
    const dentro = `<span class="pl-ico">${PAINEL_ICO[f.k]}</span><span class="pl-txt"><b>${f.nome}</b><small>${f.txt}</small></span>
      <span class="pl-pe">${f.href ? '<span class="pl-abrir">Abrir →</span>' : '<span class="pl-breve">Em breve</span>'}${f.ia ? '<span class="pl-ia" title="Usa inteligência artificial">✨ IA</span>' : ""}</span>`;
    return f.href ? `<a class="pl-card" href="${f.href}" target="_blank" rel="noopener">${dentro}</a>` : `<div class="pl-card off" aria-disabled="true">${dentro}</div>`;
  };
  alvo.innerHTML = `<a class="voltar" href="/">← Voltar para a busca</a>
    <div><h2 class="g-tit"><span class="g-ico">${icone}</span>Painel do Licitante<span class="pl-selo">Plano Black</span></h2>
    <p class="g-nota" style="margin:6px 0 0">Ferramentas para preparar, precificar, disputar e contestar: do edital até a manifestação.</p></div>
    <div class="pl-grade">${PAINEL_FERR.map(cartao).join("")}</div>`;
}

const PAINEL_PAG = {
  manifestacao: {tit: "Manifestação para desclassificação e inabilitação", nota: "Confira a proposta e a habilitação do concorrente pela Lei 14.133/2021 e gere o texto da manifestação pronto para enviar."},
  calculadora: {tit: "Calculadora de Lances", nota: "Coloque seus custos e veja o preço mínimo, o lucro de cada lance e quanto ainda cabe no teto do MEI. As disputas ficam salvas neste computador."},
  leitor: {tit: "Leitor de Edital", nota: "Anexe o edital e o termo de referência e veja o resumo: objeto, itens, prazos, documentos exigidos e pontos de atenção."},
  proposta: {tit: "Gerador de Proposta", nota: "Preencha os dados da sua empresa uma vez, anexe o edital ou cole o código da Calculadora e baixe a proposta comercial em PDF."},
  fornecedor: {tit: "Buscador de Fornecedor", nota: "Monte as buscas do produto e guarde os fornecedores encontrados, com preço e se atendem ao edital."},
};
function paginaFerramenta(k) {
  document.querySelector("#f").hidden = true;
  document.querySelector(".grade").hidden = true;
  const alvo = document.createElement("main");
  alvo.className = "pg"; alvo.id = "pg";
  document.querySelector(".grade").after(alvo);
  const info = PAINEL_PAG[k];
  const nome = (PAINEL_FERR.find((f) => f.k === k) || {}).nome || info.tit;
  document.title = nome + " · NaMiraPregão";
  const aba = $("#aba-painel"); if (aba) aba.setAttribute("aria-current", "page");
  document.documentElement.classList.add("nm-black", "nm-area");  // visual Black na área do Painel do Licitante
  alvo.innerHTML = `<div class="fr-topo"><h2 class="g-tit"><span class="g-ico">${PAINEL_ICO[k]}</span>${info.tit}</h2>
    <a class="voltar" href="/painel">← Painel do Licitante</a></div>
    <p class="g-nota fr-nota">${info.nota}</p>
    <iframe id="mf-quadro" src="/ferramentas/${k}" title="${nome}" style="display:block;width:100%;border:0;min-height:70vh;background:transparent"></iframe>`;
  const q = document.getElementById("mf-quadro");
  const ajusta = () => { try { const d = q.contentDocument; if (d && d.body) q.style.height = Math.max(d.documentElement.scrollHeight, d.body.scrollHeight) + "px"; } catch (e) {} };
  q.addEventListener("load", () => { ajusta(); try { new ResizeObserver(ajusta).observe(q.contentDocument.body); } catch (e) {} setInterval(ajusta, 1500); });
}

async function paginaTutorial() {
  document.querySelector("#f").hidden = true;
  document.querySelector(".grade").hidden = true;
  const alvo = document.createElement("main");
  alvo.className = "pg"; alvo.id = "pg";
  document.querySelector(".grade").after(alvo);
  document.title = "Tutorial da extensão · NaMiraPregão";
  const aba = $("#aba-tut"); if (aba) aba.setAttribute("aria-current", "page");
  const icone = aba ? aba.querySelector("svg").outerHTML : "";
  const ver = "__EXT_VER__";
  const instalada = await pedirExtensao({pedido: "dados"}).catch(() => null);
  const yt = (u) => { const m = String(u).match(/(?:youtu\.be\/|v=|shorts\/)([\w-]{11})/); return m ? m[1] : ""; };
  const video = (k, tit, txt) => `<div class="tut-vid"><h4>${tit}</h4>${yt(VIDEOS_TUT[k]) ? `<div class="tut-yt"><iframe src="https://www.youtube-nocookie.com/embed/${yt(VIDEOS_TUT[k])}" title="${tit}" allowfullscreen loading="lazy"></iframe></div>` : `<div class="tut-breve">▶<span>Vídeo em breve</span></div>`}<p>${txt}</p></div>`;
  const passo = (n, tit, txt) => `<li><b class="tut-n">${String(n).padStart(2, "0")}</b><div><h4>${tit}</h4><p>${txt}</p></div></li>`;
  alvo.innerHTML = `<a class="voltar" href="/">← Voltar para a busca</a>
    <div><h2 class="g-tit"><span class="g-ico">${icone}</span>Tutorial da extensão</h2>
    <p class="g-nota" style="margin:6px 0 0">A extensão do NaMiraPregão funciona no seu Chrome: lê as mensagens do pregoeiro e faz o MiraRobô dar os lances, na tela do Compras.gov.br que você já abriu.</p></div>
    <section class="secao tut-baixar"><div><h3>Extensão NaMiraPregão <span class="tut-ver">versão ${ver}</span></h3>
      <p class="tut-uma">🧩 <b>Uma extensão só</b> para as <b>Mensagens do pregoeiro</b> e o <b>MiraRobô</b>. Instale uma vez e as duas já funcionam.</p>
      <p class="g-nota">${instalada ? "✅ A extensão já está instalada neste Chrome." : "A extensão ainda não está instalada neste Chrome."}</p></div>
      <a class="tut-bt" href="/extensao/baixar">⬇ Baixar extensão v${ver}</a></section>
    <div class="tut-vids">${video("instalar", "Como instalar (uma vez só)", "Do download até a extensão fixada no Chrome. Serve para as Mensagens e para o MiraRobô.")}${video("mensagens", "Como usar as Mensagens do pregoeiro", "Como acompanhar as mensagens e receber os avisos.")}${video("robo", "Como usar o MiraRobô", "Como configurar o piso e deixar o robô dar os lances.")}</div>
    <div class="tut-grade">
      <section class="secao"><h3>Como instalar <small>6 passos</small></h3><ol class="tut-passos">
        ${passo(1, "Baixe e descompacte", "Clique em <b>Baixar extensão</b>, abra o arquivo .zip e extraia a pasta. Guarde a pasta num lugar fixo (por exemplo, em Documentos): o Chrome usa essa pasta, então não apague nem mude de lugar.")}
        ${passo(2, "Abra as extensões do Chrome", `Copie e cole na barra de endereço do Chrome: <code>chrome://extensions</code> <button type="button" class="tut-copiar" data-t="chrome://extensions">Copiar</button>`)}
        ${passo(3, "Ligue o Modo do desenvolvedor", "No canto de cima, à direita, ative a chave <b>Modo do desenvolvedor</b>.")}
        ${passo(4, "Carregue a pasta", "Clique em <b>Carregar sem compactação</b> e escolha a pasta que você extraiu no passo 1.")}
        ${passo(5, "Fixe a extensão", "Clique no ícone de quebra-cabeça 🧩 ao lado da barra de endereço e no alfinete 📌 da <b>NaMiraPregão</b>. Assim o ícone fica sempre à vista.")}
        ${passo(6, "Confira", "Abra a página <b>MiraRobô</b> aqui no NaMiraPregão: a bolinha verde <b>Extensão ativa</b> mostra que está tudo certo.")}
      </ol></section>
      <div class="tut-lado">
        <section class="secao"><h3>Como atualizar</h3><ol class="tut-passos mini">
          ${passo(1, "Baixe a versão nova", "Use o botão Baixar extensão desta página.")}
          ${passo(2, "Substitua os arquivos", "Extraia e copie os arquivos novos por cima dos antigos, na mesma pasta de antes.")}
          ${passo(3, "Recarregue", "Em <code>chrome://extensions</code>, clique em ↻ <b>Recarregar</b> na NaMiraPregão. Depois recarregue as abas do NaMiraPregão e do Compras.gov.br.")}
        </ol></section>
        <section class="secao tut-seg"><small>Segurança</small><h3>Sua senha do Gov.br nunca passa pelo NaMiraPregão.</h3>
          <p>Você entra no Compras.gov.br como sempre, no seu Chrome. A extensão só lê a tela da disputa que você abriu e não guarda nem envia sua senha.</p></section>
      </div>
    </div>`;
  alvo.querySelectorAll(".tut-copiar").forEach((b) => b.addEventListener("click", () => { navigator.clipboard.writeText(b.dataset.t).then(() => { b.textContent = "Copiado ✓"; setTimeout(() => (b.textContent = "Copiar"), 2000); }); }));
}
async function paginaDocumentos() {
  document.querySelector("#f").hidden = true;
  document.querySelector(".grade").hidden = true;
  const alvo = document.createElement("main");
  alvo.className = "pg"; alvo.id = "pg";
  document.querySelector(".grade").after(alvo);
  document.title = "Meus Documentos · NaMiraPregão";
  const aba = $("#aba-docs"); if (aba) aba.setAttribute("aria-current", "page");
  const icone = aba ? aba.querySelector("svg").outerHTML : "";
  let D = {docs: [], tipos: [], hoje: ""}, envio = null;
  const dia = 86400000, dt = (iso) => new Date(iso + "T12:00:00");
  const dbr = (iso) => iso ? dt(iso).toLocaleDateString("pt-BR") : "";
  const tam = (b) => b > 1048576 ? (b / 1048576).toFixed(1).replace(".", ",") + " MB" : Math.max(1, Math.round(b / 1024)) + " KB";
  function situ(t, d) {
    if (!d) return {c: "falta", txt: "Falta enviar"};
    if (!t.validade || !d.validade) return {c: "ok", txt: "Guardado"};  // sem validade no documento: fica só guardado
    const n = Math.round((dt(d.validade) - dt(D.hoje)) / dia);
    if (n < 0) return {c: "venc", txt: `Vencida há ${-n} dia${n === -1 ? "" : "s"}`};
    if (n === 0) return {c: "venc", txt: "Vence hoje"};
    if (n <= 15) return {c: "aviso", txt: `Vence em ${n} dia${n === 1 ? "" : "s"}`};
    return {c: "ok", txt: `Em dia · vence ${dbr(d.validade)}`};
  }
  function cartao(t, d, extra) {
    const st = situ(t, d);
    return `<div class="dc ${st.c}" data-tipo="${esc(t.id)}" ${d ? `data-id="${d.id}"` : ""}>
      <div class="dc-top"><span class="dc-ico">${d ? (/\.pdf$/i.test(d.arquivo) ? "PDF" : "IMG") : "+"}</span>
        <div class="dc-tit"><b>${esc(d && extra ? d.titulo : t.titulo)}</b><small>${esc(t.dica || "")}</small></div>
        <span class="dc-st">${esc(st.txt)}</span></div>
      ${d ? `<div class="dc-arq">📎 ${esc(d.arquivo)} <span>· ${tam(d.tamanho || 0)} · enviado em ${new Date(d.criado).toLocaleDateString("pt-BR")}</span></div>` : ""}
      ${d && t.validade && d.validade ? `<label class="dc-val">Validade <input type="date" class="val" value="${esc(d.validade.slice(0, 10))}"></label>` : ""}
      <div class="dc-bts">
        ${d ? `<a class="dc-bt" href="/api/docs/baixar?id=${d.id}">⬇ Baixar</a><button type="button" class="dc-bt sec troca">Trocar</button><button type="button" class="dc-bt sec tira">Remover</button>`
            : `<button type="button" class="dc-bt envia">⬆ Enviar arquivo</button>`}
        ${t.link ? `<a class="dc-link" href="${esc(t.link)}" target="_blank" rel="noopener">Emitir no site oficial ↗</a>` : ""}
      </div></div>`;
  }
  function desenhar() {
    const porTipo = {}; D.docs.forEach((d) => (porTipo[d.tipo] = porTipo[d.tipo] || []).push(d));
    const conta = {ok: 0, aviso: 0, venc: 0, falta: 0};
    D.tipos.forEach((t) => { (porTipo[t.id] || [null]).forEach((d) => conta[situ(t, d).c]++); });
    (porTipo.outro || []).forEach(() => conta.ok++);
    const grupos = [...new Set(D.tipos.map((t) => t.grupo))];
    alvo.innerHTML = `<a class="voltar" href="/">← Voltar para a busca</a>
      <div class="dc-cab"><div><h2 class="g-tit"><span class="g-ico">${icone}</span>Meus Documentos</h2>
      <p class="g-nota" style="margin:6px 0 0">Tudo o que o pregoeiro pode pedir, num lugar só. Avisamos por e-mail 7 dias antes de uma certidão vencer.</p></div>
      ${D.docs.length ? `<a class="dc-zip" href="/api/docs/zip">⬇ Baixar todos (.zip)</a>` : ""}</div>
      <div class="dc-res"><span class="ok">🟢 ${conta.ok} em dia</span><span class="aviso">🟡 ${conta.aviso} atenção</span><span class="venc">🔴 ${conta.venc} vencida${conta.venc === 1 ? "" : "s"}</span><span class="falta">⚪ ${conta.falta} faltando</span></div>
      ${grupos.map((g) => `<section class="dc-grupo"><h3>${esc(g)}</h3><div class="dc-grade">
        ${D.tipos.filter((t) => t.grupo === g).map((t) => (porTipo[t.id] || [null]).map((d) => cartao(t, d)).join("")
          + (t.id === "atestado" && porTipo.atestado ? `<button type="button" class="dc-mais" data-tipo="atestado">+ Adicionar outro atestado</button>` : "")).join("")}
      </div></section>`).join("")}
      <section class="dc-grupo"><h3>Outros documentos</h3><div class="dc-grade">
        ${(porTipo.outro || []).map((d) => cartao({id: "outro", titulo: d.titulo, dica: "", validade: false}, d, true)).join("")}
        <button type="button" class="dc-mais" data-tipo="outro">+ Adicionar outro documento<small>Declarações, procuração, alvará…</small></button>
      </div></section>
      <p class="g-nota">Seus documentos ficam guardados com segurança e só você tem acesso. Arquivos em PDF, JPG ou PNG, até 10 MB.</p>
      <input type="file" id="dc-arq" accept=".pdf,.jpg,.jpeg,.png,application/pdf,image/jpeg,image/png" hidden>`;
  }
  // Lê a validade escrita no PDF da certidão ("Válida até 03/06/2027", "Validade: 20/11/2026 a 19/12/2026", "válida por 90 dias")
  const PDFJS = "https://cdnjs.cloudflare.com/ajax/libs/pdf.js/3.11.174/";
  function carregaPdfjs() {
    if (window.pdfjsLib) return Promise.resolve(window.pdfjsLib);
    return new Promise((ok, erro) => { const sc = document.createElement("script"); sc.src = PDFJS + "pdf.min.js";
      sc.onload = () => { window.pdfjsLib.GlobalWorkerOptions.workerSrc = PDFJS + "pdf.worker.min.js"; ok(window.pdfjsLib); }; sc.onerror = erro; document.head.appendChild(sc); });
  }
  const TESS = "https://cdn.jsdelivr.net/npm/tesseract.js@5.1.1/dist/";
  function carregaScript(src) {
    return new Promise((ok, erro) => { const sc = document.createElement("script"); sc.src = src; sc.onload = ok; sc.onerror = erro; document.head.appendChild(sc); });
  }
  // 1º tenta o texto do PDF; se não achar (texto picado ou fonte ilegível) ou se for foto, lê a imagem (OCR)
  async function lerValidade(f) {
    let tela = null;
    if (/\.pdf$/i.test(f.name)) {
      const lib = await carregaPdfjs();
      const doc = await lib.getDocument({data: new Uint8Array(await f.arrayBuffer())}).promise;
      let sep = "", junto = "";
      for (let i = 1; i <= Math.min(doc.numPages, 3); i++) {
        const it = (await (await doc.getPage(i)).getTextContent()).items;
        sep += " " + it.map((x) => x.str).join(" ");
        junto += " " + it.map((x) => x.str + (x.hasEOL ? " " : "")).join("");
      }
      const v = acharValidade(sep) || acharValidade(junto) || acharValidade(sep.replace(/\s+/g, ""));
      if (v) return v;
      const pg = await doc.getPage(1), vp = pg.getViewport({scale: 2.5});
      tela = document.createElement("canvas"); tela.width = vp.width; tela.height = vp.height;
      await pg.render({canvasContext: tela.getContext("2d"), viewport: vp}).promise;
    }
    if (!window.Tesseract) await carregaScript(TESS + "tesseract.min.js");
    const w = await Tesseract.createWorker("por", 1, {workerPath: TESS + "worker.min.js",
      corePath: "https://cdn.jsdelivr.net/npm/tesseract.js-core@5.1.1/", langPath: "https://cdn.jsdelivr.net/npm/@tesseract.js-data/por@1.0.0/4.0.0_best_int"});
    try { const r = await w.recognize(tela || f); const t = r.data.text; return acharValidade(t) || acharValidade(t.replace(/\s+/g, "")); }
    finally { w.terminate(); }
  }
  function acharValidade(txt) {
    const t = " " + String(txt).normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase().replace(/\s+/g, " ") + " ";
    const DT = "(\\d{1,2})\\s?[\\/.-]\\s?(\\d{1,2})\\s?[\\/.-]\\s?(\\d{4})";
    const iso = (m, k) => `${m[k + 2]}-${String(m[k + 1]).padStart(2, "0")}-${String(m[k]).padStart(2, "0")}`;
    const ok = (v) => { const n = (new Date(v + "T12:00:00") - new Date(D_HOJE() + "T12:00:00")) / dia; return n > -400 && n < 1500 ? v : null; };
    let m = t.match(new RegExp("validade\\s*:?\\s*(?:de\\s*)?" + DT + "\\s*(?:a|ate|-)\\s*" + DT));  // FGTS: período "de ... a ..."
    if (m) return ok(iso(m, 4));
    for (const pre of ["valid[ao]s?\\s*(?:ate|ate o dia|ate a data de)\\s*:?\\s*", "data\\s*de\\s*validade\\s*:?\\s*", "validade\\s*(?:da certidao)?\\s*:?\\s*(?:ate\\s*)?", "vencimento\\s*:?\\s*", "valido\\s*ate\\s*:?\\s*"]) {
      m = t.match(new RegExp(pre + DT));
      if (m && ok(iso(m, 1))) return iso(m, 1);
    }
    m = t.match(/valid[ao]\s*(?:por|pelo prazo de)\s*(\d{1,3})\s*(?:\([^)]*\)\s*)?dias/);  // "válida por 90 dias" a partir da emissão
    if (m) {
      const e = t.match(new RegExp("(?:emitid[ao]|expedid[ao]|emissao|expedicao|gerad[ao])[^0-9]{0,40}" + DT)) || t.match(new RegExp(DT));
      if (e) { const b = new Date(iso(e, 1) + "T12:00:00"); b.setDate(b.getDate() + Number(m[1])); return ok(b.toISOString().slice(0, 10)); }
    }
    return null;
  }
  const D_HOJE = () => D.hoje || new Date().toISOString().slice(0, 10);
  async function carregar() {
    try { const r = await fetch("/api/docs"); const j = await r.json(); if (!r.ok) throw new Error(j.erro); D = j; desenhar(); }
    catch (e) { alvo.innerHTML = `<a class="voltar" href="/">← Voltar para a busca</a><div class="aviso">${esc(e.message || "Não consegui abrir seus documentos.")}</div>`; }
  }
  async function mandar(url, corpo, cx) {
    if (cx) cx.classList.add("ocupado");
    const r = await fetch(url, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(corpo)});
    const j = await r.json().catch(() => ({}));
    if (!r.ok) { if (cx) cx.classList.remove("ocupado"); alert(j.erro || "Não deu certo. Tente de novo."); return false; }
    await carregar(); return true;
  }
  alvo.addEventListener("click", (ev) => {
    const b = ev.target.closest("button"); if (!b) return;
    const cx = b.closest(".dc"), tipo = b.dataset.tipo || (cx && cx.dataset.tipo);
    if (b.classList.contains("tira")) { if (confirm("Remover este documento?")) mandar("/api/docs/apagar", {id: cx.dataset.id}, cx); return; }
    if (b.classList.contains("envia") || b.classList.contains("troca") || b.classList.contains("dc-mais")) {
      let titulo = "";
      if (tipo === "outro") { titulo = prompt("Nome do documento (ex.: Alvará de funcionamento):", ""); if (!titulo) return; }
      envio = {tipo, titulo, cx}; const a = $("#dc-arq"); a.value = ""; a.click();
    }
  });
  alvo.addEventListener("change", (ev) => {
    const el = ev.target;
    if (el.classList.contains("val")) { const cx = el.closest(".dc"); mandar("/api/docs/validade", {id: cx.dataset.id, validade: el.value}, cx); return; }
    if (el.id !== "dc-arq" || !el.files[0] || !envio) return;
    const f = el.files[0], ida = envio; envio = null;
    if (f.size > 10 * 1048576) { alert("O arquivo precisa ter até 10 MB."); return; }
    const t = D.tipos.find((x) => x.id === ida.tipo);
    const fr = new FileReader();
    fr.onload = async () => {
      let validade = null;
      if (t && t.validade) {
        const bt = ida.cx && ida.cx.querySelector(".envia, .troca");
        if (bt) { bt.classList.add("lendo"); bt.textContent = "Lendo…"; }
        if (ida.cx) ida.cx.classList.add("ocupado");
        try { validade = await Promise.race([lerValidade(f), new Promise((_, n) => setTimeout(n, 60000))]); } catch (e) {}
      }
      const ok = await mandar("/api/docs", {tipo: ida.tipo, titulo: ida.titulo, nome: f.name, dados: String(fr.result).split(",")[1], validade}, ida.cx);
    };
    fr.readAsDataURL(f);
  });
  await carregar();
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
} else if (location.pathname === "/robo") {
  paginaRobo();
} else if (location.pathname === "/documentos") {
  paginaDocumentos();
} else if (location.pathname === "/tutorial") {
  paginaTutorial();
} else if (location.pathname === "/como-usar") {
  paginaComoUsar();
} else if (["/manifestacao", "/calculadora", "/fornecedor", "/proposta", "/leitor"].includes(location.pathname)) {
  paginaFerramenta(location.pathname.slice(1));
} else if (location.pathname === "/painel") {
  paginaPainel();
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
PAGINA = PAGINA.replace("{{NOVO_DOMINIO}}", DOMINIO if DOMINIO_ATIVO else "")  # .onrender.com leva ao domínio só quando ativo
PAGINA = PAGINA.replace("__CONFIG_PNCP__", json.dumps({
    "categorias": CATEGORIAS, "servico": SERVICO, "produto": PRODUTO, "assistencia": ASSISTENCIA,
    "portais": [[n, list(a), list(b)] for n, a, b in PORTAIS_CONHECIDOS], "modalidades": MODALIDADES,
}, ensure_ascii=False))


# ================================================================ senha de acesso
# Usuário e senha ficam no Render (Environment → SITE_USUARIO e SITE_SENHA), iguais nos dois serviços
# (busca-licitacoes e consulta-orgaos).
# O botão Score passa por /score, que entrega ao MiraScore um passe assinado com esta mesma chave.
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


CSS_BLACK_PUB = '''<style id="nm-blk-pub">
body{background:linear-gradient(rgba(255,255,255,.016) 1px,transparent 1px) 0 0/40px 40px,linear-gradient(90deg,rgba(255,255,255,.016) 1px,transparent 1px) 0 0/40px 40px,radial-gradient(circle at top,rgba(212,175,55,.08),transparent 40%),#0B0E11;color:#F3F4F6}
.box{background:linear-gradient(180deg,#161B21 0%,#12161B 100%);border-color:#262D37;box-shadow:inset 0 1px 0 rgba(255,255,255,.03),0 18px 50px rgba(0,0,0,.6)}
p,label,.pe,.ck2,.grp-pl,.lin span,.kp small{color:#B0B8C4}
input,select{border-color:#323A46!important;background:#0B0E11!important;color:#F3F4F6}
input:focus{outline:2px solid #D4AF37;border-color:#D4AF37!important}
input:-webkit-autofill,input:-webkit-autofill:hover,input:-webkit-autofill:focus{-webkit-box-shadow:0 0 0 1000px #0B0E11 inset!important;box-shadow:0 0 0 1000px #0B0E11 inset!important}
button:not(.olho):not(.cancelar):not(.sec){background:#D4AF37;color:#0B0E11}button:not(.olho):not(.cancelar):not(.sec):hover{background:#E2C25A}
.olho:hover{background:#262D37!important}
.ou{color:#8E98A8}.ou:before,.ou:after{background:#262D37}
a{color:#D4AF37}.google{color:#1f1f1f}
.bt2{background:#D4AF37;color:#0B0E11}.bt2.sec{background:transparent;border-color:#323A46;color:#F3F4F6}
.plano{border-color:#323A46}.plano:has(input:checked){border-color:#D4AF37;background:#1A1710}
.lin{border-bottom-color:#262D37}.kp div{background:#0B0E11;border-color:#262D37}
input[type=checkbox],input[type=radio]{accent-color:#D4AF37}
[style*="#38bdf8"]{color:#D4AF37!important}
</style>'''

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
    extra = ("; Domain=." + DOMINIO) if host.endswith(DOMINIO) else "; Domain=.sigalicita.com.br" if host.endswith("sigalicita.com.br") else ""
    if _host_nosso(host):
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
    if _host_nosso(host):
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
    seguro = "; Secure" if _host_nosso(_host(handler)) else ""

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
        return falhou(f"O e-mail {email} não está liberado para entrar no NaMiraPregão.")
    _redirecionar(handler, volta, [_cookie_acesso(handler, _token_site(), 30 * 86400),
                                   f"{COOKIE_GOOGLE}=; Path=/entrar/google; Max-Age=0; HttpOnly; SameSite=Lax{seguro}"])


def _pagina_entrar(volta="/", erro=False):
    msg = erro if isinstance(erro, str) else "E-mail ou senha incorretos. Tente de novo."
    from html import escape as e
    return f"""<!doctype html><html lang="pt-BR"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>NaMiraPregão · Entrar</title>
<link rel="icon" type="image/png" sizes="64x64" href="data:image/png;base64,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">
<link rel="apple-touch-icon" href="data:image/png;base64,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">
<meta name="robots" content="noindex">
<style>
body{{margin:0;min-height:100vh;display:grid;place-items:center;background:#0d1422;color:#e8eef8;font:16px system-ui,-apple-system,"Segoe UI",sans-serif;padding:16px;box-sizing:border-box}}
.box{{width:100%;max-width:360px;background:#151f32;border:1px solid #26344f;border-radius:18px;padding:28px 24px;box-shadow:0 10px 30px rgba(0,0,0,.35)}}
.logo{{display:block;width:auto;height:72px;max-width:100%;margin:0 auto 10px}}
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
</style>{CSS_BLACK_PUB}</head><body><form class="box" method="post" action="/entrar">
<img class="logo" src="{LOGO_ENTRAR}" alt="NaMiraPregão"><p>Área restrita. Entre com o seu e-mail e senha.</p>
{f'<div class="erro">{e(msg)}</div>' if erro else ''}
<label for="u">E-mail</label><input id="u" name="usuario" type="email" inputmode="email" autocomplete="username" autocapitalize="none" placeholder="seu@email.com" autofocus required>
<label for="s" style="margin-top:12px">Senha</label>
<div class="sw"><input id="s" name="senha" type="password" autocomplete="current-password" required>
<button type="button" class="olho" id="olho" aria-label="Mostrar senha" title="Mostrar senha" onclick="var s=document.getElementById('s'),v=s.type==='password';s.type=v?'text':'password';this.setAttribute('aria-label',v?'Esconder senha':'Mostrar senha');this.title=this.getAttribute('aria-label');this.classList.toggle('on',v);"><svg class="a" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="3"/></svg><svg class="f" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M10.6 5.1A10 10 0 0 1 12 5c6.5 0 10 7 10 7a17 17 0 0 1-2.6 3.5M6.6 6.6C3.7 8.4 2 12 2 12s3.5 7 10 7a9.6 9.6 0 0 0 5.4-1.6M9.9 9.9a3 3 0 0 0 4.2 4.2"/><path d="M2 2l20 20"/></svg></button></div>
<input type="hidden" name="volta" value="{e(_volta_segura(volta))}">
<button type="submit">Entrar</button>{_botao_google(volta) if _google_ligado() else ""}{'<p style="margin:12px 0 0;font-size:13.5px"><a href="/esqueci" style="color:#94a3bb">Esqueci minha senha</a></p><p style="margin:10px 0 0">Não tem conta? <a href="/criar-conta" style="color:#38bdf8;font-weight:700">Criar conta grátis</a></p>' if _sb_ligado() else ''}</form></body></html>"""


# ===== Contas de assinantes (guardadas no Supabase, tabela usuarios) =====
COOKIE_CONTA = "sl_conta"
SCORE_URL = os.environ.get("SCORE_URL", "https://score.sigalicita.com.br").rstrip("/")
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


# ===== Foto ou logo da conta (tabela "fotos" no Supabase: email, img em base64 JPEG de 160x160)
_fotos = {}


def foto_de(email):
    """Devolve a foto (bytes JPEG) da conta, ou None. Guarda 10 minutos na memória."""
    email = str(email or "").lower()
    c = _fotos.get(email)
    if c and time.time() - c[0] < 600:
        return c[1]
    img = None
    try:
        r = _sb("GET", "fotos?email=eq." + urllib.parse.quote(email) + "&select=img")
        img = base64.b64decode(r[0]["img"]) if r else None
    except Exception:
        img = c[1] if c else None  # banco fora do ar ou tabela ainda não criada
    _fotos[email] = (time.time(), img)
    return img


def foto_salvar(email, data_url):
    email = str(email or "").lower()
    data_url = str(data_url or "")
    pre = next((p for p in ("data:image/jpeg;base64,", "data:image/png;base64,") if data_url.startswith(p)), "")
    if not pre or len(data_url) > 200000:
        raise ValueError("Imagem inválida ou grande demais.")
    b = base64.b64decode(data_url[len(pre):], validate=True)
    if b[:3] != b"\xff\xd8\xff" and b[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("Imagem inválida.")
    _sb("POST", "fotos?on_conflict=email", {"email": email, "img": data_url[len(pre):]}, "resolution=merge-duplicates,return=minimal")
    _fotos[email] = (time.time(), b)


def foto_apagar(email):
    email = str(email or "").lower()
    _sb("DELETE", "fotos?email=eq." + urllib.parse.quote(email), None, "return=minimal")
    _fotos[email] = (time.time(), None)


def _avatar(email, ini):
    """Bolinha da conta: a foto, se tiver; senão as iniciais."""
    from html import escape
    f = foto_de(email) if _sb_ligado() else None
    if f:
        return f'<span class="av foto"><img src="/foto?v={hashlib.md5(f).hexdigest()[:8]}" alt=""></span>'
    return f'<span class="av">{escape(ini)}</span>'


# ===== Meus Documentos: arquivos de habilitação de cada empresa (Supabase Storage, pasta privada "documentos")
# Tabela "documentos": id, email, tipo, titulo, arquivo, tamanho, validade (data), caminho, criado.
DOC_TIPOS = [  # (id, título, grupo, tem validade, link para emitir, dica)
    ("contrato", "Contrato Social ou CCMEI", "Empresa", False, "https://www.gov.br/empresas-e-negocios/pt-br/empreendedor/servicos-para-mei/emissao-de-comprovante-ccmei", "MEI: o CCMEI sai no Portal do Empreendedor"),
    ("cnpj", "Cartão CNPJ", "Empresa", False, "https://solucoes.receita.fazenda.gov.br/servicos/cnpjreva/cnpjreva_solicitacao.asp", "Comprovante de inscrição na Receita"),
    ("socio", "Documento do sócio (RG ou CNH)", "Empresa", False, "", "Do responsável pela empresa"),
    ("federal", "Certidão Federal (Receita e PGFN)", "Certidões", True, "https://solucoes.receita.fazenda.gov.br/Servicos/certidaointernet/PJ/Emitir", "Vale 180 dias"),
    ("fgts", "Certidão do FGTS (CRF)", "Certidões", True, "https://consulta-crf.caixa.gov.br/consultacrf/pages/consultaEmpregador.jsf", "Vale 30 dias"),
    ("trabalhista", "Certidão Trabalhista (CNDT)", "Certidões", True, "https://cndt-certidao.tst.jus.br/inicio.faces", "Vale 180 dias"),
    ("estadual", "Certidão Estadual", "Certidões", True, "", "No site da Secretaria da Fazenda do seu estado"),
    ("municipal", "Certidão Municipal", "Certidões", True, "", "No site da prefeitura da sua cidade"),
    ("falencia", "Certidão de Falência e Recuperação Judicial", "Certidões", True, "", "No site do Tribunal de Justiça do seu estado"),
    ("balanco", "Balanço Patrimonial", "Qualificação", False, "", "Do último exercício, assinado pelo contador"),
    ("atestado", "Atestado de Capacidade Técnica", "Qualificação", False, "", "Pode guardar vários"),
]
DOC_VARIOS = ("atestado", "outro")  # podem ter mais de um arquivo
DOC_MAX = 10 * 1024 * 1024
_DOC_BUCKET = "documentos"


def _st(metodo, caminho, dados=None, ctype=None):
    """Supabase Storage (pasta privada): envia, baixa ou apaga um arquivo."""
    base = os.environ.get("SUPABASE_URL", "").strip().rstrip("/")
    chave = os.environ.get("SUPABASE_KEY", "").strip()
    cab = {"apikey": chave}
    if chave.startswith("eyJ"):
        cab["Authorization"] = "Bearer " + chave
    if ctype:
        cab["Content-Type"] = ctype
    if metodo == "POST":
        cab["x-upsert"] = "true"
    req = urllib.request.Request(f"{base}/storage/v1/object/{_DOC_BUCKET}/{urllib.parse.quote(caminho)}", data=dados, headers=cab, method=metodo)
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read()


def docs_listar(email):
    return _sb("GET", "documentos?email=eq." + urllib.parse.quote(str(email).lower()) + "&select=id,tipo,titulo,arquivo,tamanho,validade,criado&order=criado.asc") or []


def _doc_um(email, did):
    r = _sb("GET", "documentos?email=eq." + urllib.parse.quote(str(email).lower()) + "&id=eq." + str(int(did)) + "&select=*")
    if not r:
        raise ValueError("Documento não encontrado.")
    return r[0]


def doc_salvar(email, d):
    email = str(email).lower()
    tipo = str(d.get("tipo") or "")
    tipos = {t[0]: t for t in DOC_TIPOS}
    if tipo not in tipos and tipo != "outro":
        raise ValueError("Tipo de documento inválido.")
    titulo = tipos[tipo][1] if tipo in tipos else (str(d.get("titulo") or "").strip()[:80] or "Outro documento")
    nome = re.sub(r"[^\w.\- ]", "_", str(d.get("nome") or "arquivo"))[-80:] or "arquivo"
    ext = nome.rsplit(".", 1)[-1].lower() if "." in nome else ""
    ctype = {"pdf": "application/pdf", "jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png"}.get(ext)
    if not ctype:
        raise ValueError("Envie o documento em PDF, JPG ou PNG.")
    dados = base64.b64decode(str(d.get("dados") or ""), validate=True)
    if not dados or len(dados) > DOC_MAX:
        raise ValueError("O arquivo precisa ter até 10 MB.")
    validade = str(d.get("validade") or "")[:10]
    validade = validade if re.match(r"^\d{4}-\d{2}-\d{2}$", validade) else None
    pasta = hashlib.sha256(email.encode()).hexdigest()[:20]
    caminho = f"{pasta}/{secrets.token_hex(8)}.{ext}"
    _st("POST", caminho, dados, ctype)
    antigos = [] if tipo in DOC_VARIOS else _sb("GET", "documentos?email=eq." + urllib.parse.quote(email) + "&tipo=eq." + tipo + "&select=id,caminho,validade") or []
    _sb("POST", "documentos", {"email": email, "tipo": tipo, "titulo": titulo, "arquivo": nome, "tamanho": len(dados), "validade": validade, "caminho": caminho}, "return=minimal")
    for a in antigos:  # troca: apaga o arquivo antigo
        try:
            _st("DELETE", a["caminho"])
        except Exception:
            pass
        _sb("DELETE", "documentos?id=eq." + str(a["id"]), None, "return=minimal")


def doc_validade(email, did, validade):
    _doc_um(email, did)
    validade = str(validade or "")[:10]
    _sb("PATCH", "documentos?id=eq." + str(int(did)), {"validade": validade if re.match(r"^\d{4}-\d{2}-\d{2}$", validade) else None}, "return=minimal")


def doc_apagar(email, did):
    d = _doc_um(email, did)
    try:
        _st("DELETE", d["caminho"])
    except Exception:
        pass
    _sb("DELETE", "documentos?id=eq." + str(int(did)), None, "return=minimal")


def _docs_vencendo(email, dias=7):
    """Certidões que vencem daqui a exatamente `dias` dias (horário de Brasília)."""
    alvo = time.strftime("%Y-%m-%d", time.gmtime(time.time() - 3 * 3600 + dias * 86400))
    try:
        return [d for d in docs_listar(email) if str(d.get("validade") or "")[:10] == alvo]
    except Exception:
        return []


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
        return {"cod": "ativo", "texto": "Dona do NaMiraPregão", "bloqueado": False}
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


LOGO_LINHA = "data:image/png;base64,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"  # logo numa linha só (páginas largas)
LOGO_TOPO = "data:image/png;base64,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"  # logo numa linha com símbolo menor (topo da página inicial)


def _cor_bt(s, qual):
    """Cor dos botões do Admin conforme a situação: teste azul / teste vencido vermelho; pago azul / pagamento vencido vermelho."""
    t = s.get("texto", "")
    if qual == "teste":
        return "az" if s["cod"] == "teste" else "vm" if t == "O teste grátis acabou" else "sec"
    if s["cod"] == "ativo":
        return "az"
    return "vm" if s["cod"] == "atrasado" or t == "Assinatura vencida" else "sec"


def _pagina_publica(titulo, corpo, largura=440):
    """Páginas de quem chega pela página de entrada: no visual preto e dourado."""
    return _pagina_simples(titulo, corpo, largura, black=True)


def _pagina_simples(titulo, corpo, largura=440, black=True):  # todas no preto e dourado da logo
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
td button.sec{background:#1b2740;color:#e8eef8;border:1px solid #31415f}td button.az{background:#38bdf8;color:#06243a;border:1px solid #38bdf8}td button.vm{background:#f6766f;color:#371a1c;border:1px solid #f6766f}td button.ver2{background:transparent;color:#f6766f;border:1px solid #7a2f2f}td button.ver{background:#f6766f;color:#371a1c}
.plano{display:flex;gap:10px;align-items:flex-start;border:1px solid #31415f;border-radius:12px;padding:12px;margin:0 0 10px;cursor:pointer;font-weight:500}.plano:has(input:checked){border-color:#38bdf8;background:#12324a}.plano input{width:auto;margin-top:3px}.plano b{display:block;font-size:15px;color:#e8eef8}.plano small{display:block;color:#94a3bb;font-size:12.5px;margin-top:3px}
.kp{display:flex;gap:10px;flex-wrap:wrap;margin:0 0 16px}.kp div{flex:1;min-width:120px;background:#0d1422;border:1px solid #26344f;border-radius:10px;padding:10px 12px}.kp small{display:block;color:#94a3bb;font-size:11px}.kp b{font-size:20px}
</style>""" % largura
    logo = (f'<img class="logo" src="{LOGO_LINHA}" alt="NaMiraPregão" style="height:56px">' if largura >= 700
            else f'<img class="logo" src="{LOGO_ENTRAR}" alt="NaMiraPregão">')  # página larga: logo numa linha
    return f"""<!doctype html><html lang="pt-BR"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{e(titulo)} · NaMiraPregão</title><meta name="robots" content="noindex">{icones}{estilo}{extra}{CSS_BLACK_PUB if black else ""}</head><body><div class="box">{logo}{corpo}</div></body></html>"""


def pagina_criar_conta(erro="", dados=None):
    from html import escape as e
    d = dados or {}
    return _pagina_publica("Criar conta", f"""
<div class="selo">🎁 {DIAS_TESTE} dias grátis · sem cartão</div>
<p>Crie sua conta e receba as licitações do seu ramo todo dia no e-mail.</p>
{f'<div class="erro">{e(erro)}</div>' if erro else ''}
<form method="post" action="/criar-conta" autocomplete="on">
<label for="nome">Seu nome</label><input id="nome" name="nome" value="{e(d.get('nome', ''))}" placeholder="Ex.: Maria Souza" required>
<label for="cnpj" style="margin-top:12px">CPF ou CNPJ</label><input id="cnpj" name="cnpj" inputmode="numeric" value="{e(d.get('cnpj', ''))}" placeholder="CPF ou CNPJ (só números)" required>
<input type="hidden" id="empresa" name="empresa" value="{e(d.get('empresa', ''))}"><div class="achou" id="achou"></div>
<label for="email" style="margin-top:12px">E-mail</label><input id="email" name="email" type="email" value="{e(d.get('email', ''))}" placeholder="seu@email.com" autocomplete="username" required>
<label for="senha" style="margin-top:12px">Senha</label><input id="senha" name="senha" type="password" placeholder="mínimo 8 caracteres" minlength="8" autocomplete="new-password" required>
<label class="ck2"><input type="checkbox" name="aceite" required> <span>Li e aceito os <a href="/termos" target="_blank">Termos de uso</a> e a <a href="/privacidade" target="_blank">Política de privacidade</a></span></label>
<button type="submit">Criar minha conta grátis</button>
</form>
{_botao_google("/").replace("Entrar com Google", "Criar conta com Google") if _google_ligado() else ''}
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


def _bloco_foto(u):
    """Quadro "Foto ou logo da empresa" da Minha conta (assinante e dona)."""
    nome = (u.get("nome") or "").strip() or "Minha conta"
    tem_foto = bool(foto_de(u.get("email")))
    foto = f"""<div class="ft">{_avatar(u.get("email"), "".join(w[0] for w in nome.split()[:2]).upper()).replace('class="av', 'id="ft-av" class="av')}
<div><b>Foto ou logo da empresa</b><small>Aparece no lugar das suas iniciais.</small>
<span class="ft-bts"><label class="ft-bt">{'Trocar imagem' if tem_foto else 'Colocar foto ou logo'}<input type="file" id="ft-arq" accept="image/*" hidden></label>
<button type="button" class="ft-bt sec" id="ft-tira"{'' if tem_foto else ' hidden'}>Remover</button></span><small id="ft-msg" class="ft-msg"></small></div></div>
<style>.ft{{display:flex;gap:14px;align-items:center;margin:4px 0 16px;padding:12px 14px;border:1px solid var(--borda,#24324a);border-radius:12px}}
.ft .av{{width:64px;height:64px;flex:none;display:grid;place-items:center;border-radius:50%;background:rgba(212,175,55,.14);color:#D4AF37;font:800 20px Inter,system-ui,sans-serif}}
.ft .av.foto{{background:transparent}}.ft .av img{{width:100%;height:100%;object-fit:cover;border-radius:50%;display:block}}
.ft b{{display:block;font-size:14.5px}}.ft small{{display:block;font-size:12.5px;opacity:.75;margin-top:2px}}
.ft-bts{{display:flex;gap:8px;margin-top:8px;flex-wrap:wrap}}.ft-bt{{display:inline-block;cursor:pointer;font:600 13px Inter,system-ui,sans-serif;padding:7px 12px;border-radius:8px;background:#D4AF37;color:#0B0E11;border:0;margin:0;width:auto}}
.ft-bt[hidden]{{display:none}}.ft-bt.sec{{background:transparent;color:inherit;border:1px solid rgba(148,163,184,.4)}}.ft-msg{{min-height:1em}}</style>
<script>(function(){{
const arq=document.getElementById("ft-arq"),msg=document.getElementById("ft-msg"),tira=document.getElementById("ft-tira");
async function enviar(d){{msg.textContent="Salvando…";try{{const r=await fetch("/api/foto",{{method:"POST",headers:{{"Content-Type":"application/json"}},body:JSON.stringify(d)}});const j=await r.json();if(!r.ok)throw new Error(j.erro||"erro");msg.textContent="Pronto!";location.reload();}}catch(e){{msg.textContent=e.message;}}}}
arq.addEventListener("change",()=>{{const f=arq.files[0];if(!f)return;if(f.size>15e6){{msg.textContent="Imagem grande demais (máximo 15 MB).";return;}}
const im=new Image();im.onload=()=>{{const T=160,c=document.createElement("canvas");c.width=c.height=T;const x=c.getContext("2d");
const r=im.width/im.height,logo=r>1.3||r<0.77;  // foto: preenche o círculo; logo comprida: cabe inteira, com margem
let w,h;if(logo){{const m=T*0.8;if(r>1){{w=m;h=m/r;}}else{{h=m;w=m*r;}}}}else{{if(r>1){{h=T;w=T*r;}}else{{w=T;h=T/r;}}}}
x.drawImage(im,(T-w)/2,(T-h)/2,w,h);URL.revokeObjectURL(im.src);
const tc=document.createElement("canvas");tc.width=tc.height=64;const tx=tc.getContext("2d");tx.drawImage(im,0,0,64,64);  // a imagem original tem fundo transparente?
const px=tx.getImageData(0,0,64,64).data;let transp=false;for(let i=3;i<px.length;i+=4)if(px[i]<250){{transp=true;break;}}
if(transp&&/png|webp|gif|svg/i.test(f.type)){{enviar({{img:c.toDataURL("image/png")}});return;}}
const c2=document.createElement("canvas");c2.width=c2.height=T;const x2=c2.getContext("2d");x2.fillStyle="#fff";x2.fillRect(0,0,T,T);x2.drawImage(c,0,0);
enviar({{img:c2.toDataURL("image/jpeg",0.85)}});}};
im.onerror=()=>{{msg.textContent="Não consegui abrir essa imagem. Use JPG ou PNG.";}};im.src=URL.createObjectURL(f);}});
tira.addEventListener("click",()=>{{if(confirm("Remover a imagem e voltar para as iniciais?"))enviar({{apagar:true}});}});
}})();</script>"""
    return foto


def pagina_minha_conta(u, aviso=""):
    from html import escape as e
    st = _situacao(u)
    linhas = [("Nome", u.get("nome")), ("Empresa", u.get("empresa") or "—"), ("CPF/CNPJ", _cnpj_fmt(u.get("cnpj")) or "—"), ("E-mail", u.get("email")),
              ("Situação", f'<span class="st {st["cod"]}">{e(st["texto"])}</span>')]
    if st["cod"] in ("ativo", "atrasado", "cancelado"):
        pl = str(u.get("plano") or "")
        linhas.append(("Plano", ("Standard" if pl.startswith("std") else "Black" if pl.startswith("blk") else "Premium") + (" anual" if pl.endswith("anual") else " mensal")))
    if st.get("fim") and st["cod"] in ("ativo", "atrasado", "cancelado"):
        linhas.append(("Pago até", _data_br(st["fim"])))
    foto = _bloco_foto(u)
    corpo = f"""<h2>Minha conta</h2><p class="sub">Olá, {e((u.get('nome') or '').split(' ')[0])}! Aqui ficam os dados da sua assinatura.</p>
{foto}
{f'<div class="ok">{e(aviso)}</div>' if aviso else ''}
{f'<div class="erro"><b>{e(st["texto"])}.</b> Assine para voltar a usar o NaMiraPregão.</div>' if st["bloqueado"] else ''}
{''.join(f'<div class="lin"><span>{a}</span><b>{b if a == "Situação" else e(str(b))}</b></div>' for a, b in linhas)}
<a class="bt2" href="/assinar">{'Assinar agora' if st["cod"] in ("teste", "bloqueado") or (st["cod"] == "cancelado") else 'Pagar / 2ª via'}</a>
{'<a class="bt2 sec" href="/assinar?trocar=1">Mudar de plano</a>' if st["cod"] in ("ativo", "atrasado") and _asaas_ligado() else ''}
{'<form method="post" action="/assinar" onsubmit="return confirm(&quot;Cancelar a assinatura? Você continua usando até o fim do período já pago.&quot;)"><input type="hidden" name="acao" value="cancelar"><button type="submit" class="cancelar">Cancelar assinatura</button></form>' if st["cod"] in ("ativo", "atrasado") and _asaas_ligado() else ''}
{'' if st["bloqueado"] else '<a class="bt2 sec" href="/">Voltar para o NaMiraPregão</a>'}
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


def _admin_uso_ia(us):
    """Quadro do Admin: uso da IA no mês de cada assinante Black (e de quem usou, mesmo sem Black)."""
    from html import escape as e
    linhas, soma = [], 0.0
    for u in us:
        uso = uso_ia_ler(u)
        if not (_e_black(u) or int(uso.get("total") or 0)):
            continue
        n = {k: int(uso.get(k) or 0) for k in ("leitura", "pergunta", "manifestacao", "total")}
        outros = max(0, n["total"] - n["leitura"] - n["pergunta"] - int(uso.get("manif_partes") or 0))
        custo = sum(n[k] * CUSTO_IA_US[k] for k in ("leitura", "pergunta")) + n["manifestacao"] * CUSTO_IA_US["manifestacao"] + outros * CUSTO_IA_US["outros"]
        soma += custo
        custo_txt = f"{custo:.2f}".replace(".", ",")
        def cel(k):
            lim = LIMITES_IA[k]
            cor = "#f87171" if n[k] >= lim else ("#fbbf24" if n[k] >= lim * 0.8 else "")
            return f'<td style="text-align:center{";color:" + cor + ";font-weight:700" if cor else ""}">{n[k]}<small style="color:#94a3bb">/{lim}</small></td>'
        linhas.append(f"""<tr><td><b>{e(u.get('nome') or '')}</b><br><small>{e(u.get('email'))}</small></td>{cel('leitura')}{cel('pergunta')}{cel('manifestacao')}
<td style="text-align:center">{n['total']}</td><td style="text-align:right">US$ {custo_txt}</td></tr>""")
    ano, mes = _mes_br().split("-")
    tit = f'<h3 style="margin:22px 0 6px;font-size:15px">Uso da IA em {MESES_BR[int(mes) - 1]} (plano Black)</h3>'
    if not linhas:
        return tit + '<p style="font-size:13px;color:#94a3bb;margin:0">Nenhum assinante Black ainda.</p>'
    return (tit + '<div style="overflow-x:auto"><table><tr><th>Assinante</th><th>Leituras</th><th>Perguntas</th><th>Manifestações</th><th>Total IA</th><th>Custo estimado</th></tr>'
            + "".join(linhas) + f'<tr><td colspan="5" style="text-align:right"><b>Total do mês</b></td><td style="text-align:right"><b>US$ {f"{soma:.2f}".replace(".", ",")}</b></td></tr></table></div>'
            + '<p style="font-size:12px;color:#94a3bb;margin:6px 0 0">Custo estimado. O valor real fica no console da Anthropic.</p>')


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
<button name="acao" value="mais7" class="{_cor_bt(s, 'teste')}" title="Dar mais 7 dias grátis">+7 dias de teste</button><button name="acao" value="pago30" class="{_cor_bt(s, 'pago')}" title="Liberar 30 dias para quem pagou fora do site">Pagou 30 dias</button>
<button name="acao" value="{'liberar' if s['cod'] == 'bloqueado' else 'bloquear'}" class="{'sec' if s['cod'] == 'bloqueado' else 'ver2'}">{'Liberar' if s['cod'] == 'bloqueado' else 'Bloquear'}</button></form></td></tr>""" for u, s in sits)
    corpo = f"""<h2>Administração</h2><p class="sub">Só você vê esta página.</p>
{f'<div class="ok">{e(aviso)}</div>' if aviso else ''}
<div class="kp"><div><small>Assinantes</small><b>{len(us)}</b></div><div><small>Ativos</small><b>{conta('ativo')}</b></div><div><small>Em teste</small><b>{conta('teste')}</b></div><div><small>Atrasados</small><b>{conta('atrasado')}</b></div><div><small>Bloqueados</small><b>{conta('bloqueado')}</b></div></div>
<div style="overflow-x:auto"><table><tr><th>Assinante</th><th>Empresa</th><th>Situação</th><th>Desde</th><th>Ações</th></tr>{lin or '<tr><td colspan="5">Nenhum assinante ainda.</td></tr>'}</table></div>
{_admin_uso_ia(us)}
{('<h3 style="margin:20px 0 6px;font-size:15px">Avisos do Asaas</h3><div style="font-size:12.5px;color:#94a3bb">' + '<br>'.join(e(x) for x in _asaas_log) + '</div>') if _asaas_log else ''}
<p class="pe"><a href="/">Voltar para o NaMiraPregão</a></p>"""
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
# Dois planos: Standard (busca e alertas) e Gold (tudo). Quem assinou antes dos planos (plano "mensal"/"anual") é Gold.
PRECO_MENSAL = float(os.environ.get("PRECO_GOLD", "89.90") or 89.90)          # Gold mensal
PRECO_FUNDADOR = float(os.environ.get("PRECO_GOLD_FUNDADOR", "69.90") or 69.90)  # Gold mensal, primeiros assinantes, 12 meses
PRECO_ANUAL = float(os.environ.get("PRECO_GOLD_ANUAL", "899.00") or 899.0)       # Gold anual
PRECO_STD = float(os.environ.get("PRECO_STD", "59.90") or 59.90)               # Standard mensal
PRECO_STD_ANUAL = float(os.environ.get("PRECO_STD_ANUAL", "599.00") or 599.0)  # Standard anual
# ===== Vencedor de cada item (resultado publicado no PNCP), mostrado nas Mensagens do Pregoeiro
_venc_cache, _venc_lock = {}, threading.Lock()


_chave_por_compra = {}


def chave_pncp_da_compra(compra):
    """Quando a extensão não trouxe a chave do PNCP: acha pela UASG, número e ano da compra do Compras.gov.br
    (id de 17 dígitos = UASG 6 + modalidade 2 + número 5 + ano 4) na busca do PNCP."""
    compra = re.sub(r"\D", "", str(compra or ""))
    if len(compra) != 17:
        return ""
    if compra in _chave_por_compra:
        return _chave_por_compra[compra]
    uasg, mod, num, ano = compra[:6], int(compra[6:8]), int(compra[8:13]), compra[13:]
    mods = {5: ("6", "7"), 6: ("8", "9")}.get(mod)  # Compras.gov.br 05 = pregão, 06 = dispensa
    for pg in (1, 2, 3, 4, 5, 6):
        d = None
        for tentativa in (1, 2, 3):  # a busca do PNCP às vezes derruba a conexão: tenta de novo
            try:
                d = http_get(SEARCH + "?" + urllib.parse.urlencode({"q": uasg, "tipos_documento": "edital", "ordenacao": "-data",
                                                                    "status": "todos", "pagina": pg, "tam_pagina": 50}), timeout=30) or {}
                break
            except Exception:
                time.sleep(1.5 * tentativa)
        if d is None:
            return ""
        for x in d.get("items") or []:
            if (str(x.get("unidade_codigo")) == uasg and str(x.get("ano")) == ano and str(x.get("numero") or "").lstrip("0") == str(num)
                    and (not mods or str(x.get("modalidade_licitacao_id")) in mods)):
                m = re.match(r"(\d{14})-(\d)-(\d{6})/(\d{4})$", str(x.get("numero_controle_pncp") or ""))
                if m:
                    _chave_por_compra[compra] = "".join(m.groups())
                    return _chave_por_compra[compra]
        if len(d.get("items") or []) < 50:
            break
    return ""


def vencedores_pncp(chave, itens, compra=""):
    """chave = chaveCompraPncp do Compras.gov.br (CNPJ 14 + esfera 1 + sequencial 6 + ano 4).
    Devolve {item: {nome, cnpj, porte, valor, data}} ou {item: None} quando o órgão ainda não publicou."""
    chave = re.sub(r"\D", "", str(chave or ""))
    if len(chave) != 25:
        chave = chave_pncp_da_compra(compra)
    if len(chave) != 25:
        return {}
    cnpj, seq, ano = chave[:14], int(chave[15:21]), chave[21:]
    res = {}
    for n in [str(int(x)) for x in itens if str(x).isdigit()][:30]:
        k = f"{chave}|{n}"
        with _venc_lock:
            vc = _venc_cache.get(k)
        if vc and time.time() - vc[0] < (6 * 3600 if vc[1] else 1800):  # achou: guarda 6 h; ainda não saiu: tenta de novo em 30 min
            res[n] = vc[1]
            continue
        v = None
        try:
            lst = http_get(f"https://pncp.gov.br/api/pncp/v1/orgaos/{cnpj}/compras/{ano}/{seq}/itens/{n}/resultados", timeout=20) or []
            lst = [x for x in lst if isinstance(x, dict) and x.get("nomeRazaoSocialFornecedor")]
            if lst:
                x = sorted(lst, key=lambda r: r.get("ordemClassificacaoSrp") or 0)[0]
                v = {"nome": str(x.get("nomeRazaoSocialFornecedor") or "").strip(), "cnpj": str(x.get("niFornecedor") or ""),
                     "porte": str(x.get("porteFornecedorNome") or ""), "valor": x.get("valorUnitarioHomologado"),
                     "data": str(x.get("dataResultado") or "")[:10]}
        except urllib.error.HTTPError as e:
            if e.code != 404:
                continue
        except Exception:
            continue  # o PNCP não respondeu: não guarda, tenta na próxima
        with _venc_lock:
            _venc_cache[k] = (time.time(), v)
        res[n] = v
    return res


PRECO_BLACK = float(os.environ.get("PRECO_BLACK", "249.90") or 249.90)               # Black mensal (Gold + Painel do Licitante com IA)
PRECO_BLACK_ANUAL = float(os.environ.get("PRECO_BLACK_ANUAL", "2499.00") or 2499.0)  # Black anual
PRECO_BLACK_FUNDADOR = float(os.environ.get("PRECO_BLACK_FUNDADOR", "199.90") or 199.90)  # Black mensal dos primeiros assinantes (enquanto continuarem)
PRECO_BLACK_ANUAL_FUNDADOR = float(os.environ.get("PRECO_BLACK_ANUAL_FUNDADOR", "1999.00") or 1999.0)  # Black anual dos primeiros assinantes
VAGAS_BLACK_FUNDADOR = int(os.environ.get("VAGAS_BLACK_FUNDADOR", "20") or 20)
# o que é só do Gold (páginas e APIs)
SO_GOLD = ("/mensagens", "/robo", "/documentos", "/gastos", "/score", "/gold-ok", "/extensao/baixar")
SO_GOLD_INICIO = ("/api/docs", "/api/gasto", "/api/suporte", "/api/vencedores")


def _nivel(c):
    """'gold' ou 'standard'. Teste grátis e a dona veem tudo (Gold)."""
    c = c or {}
    if c.get("dona"):
        return "gold"
    if str(c.get("plano") or "").startswith("std") and c.get("status") != "teste":
        return "standard"
    return "gold"


def _so_gold(caminho):
    return caminho in SO_GOLD or any(caminho.startswith(x) for x in SO_GOLD_INICIO)


def pagina_gold():
    itens = "".join(f"<li>{x}</li>" for x in ("Mensagens do pregoeiro na hora", "MiraRobô de lances automáticos", "MiraScore: a nota de pagamento de cada órgão",
                                              "Gastos do governo por produto", "Meus Documentos com aviso de vencimento", "Atendimento pelo MiraChat"))
    return _pagina_simples("Plano Premium", f"""<style>.gl li{{margin:6px 0}}.gl{{padding-left:20px;line-height:1.5}}</style>
<h2>Esta função é do plano Premium</h2><p class="sub">Seu plano é o Standard (busca e alertas). Mude para o Premium e libere tudo:</p>
<ul class="gl">{itens}</ul>
<p class="sub">Premium: <b>{_brl(PRECO_MENSAL)}/mês</b> ou {_brl(PRECO_ANUAL)}/ano.</p>
<a class="bt2" href="/assinar?trocar=1">Mudar para o Premium</a><a class="bt2 sec" href="/">Voltar para a busca</a>""")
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
                                          "Accept": "application/json", "User-Agent": "NaMiraPregão"})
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
    return "R$ " + f"{v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _vaga_fundador():
    """Os primeiros assinantes que pagam ficam com o preço de fundador nos primeiros 12 meses."""
    try:
        return sum(1 for u in contas_listar() if u.get("pago_ate") and u.get("email") != _email_dono()) < VAGAS_FUNDADOR
    except Exception:
        return False


def _vaga_black():
    """Os 20 primeiros assinantes do Black pagam o preço de fundador enquanto continuarem assinando.
    Conta quem já pagou o Black alguma vez (mesmo que tenha cancelado depois: a vaga não volta)."""
    try:
        return sum(1 for u in contas_listar() if str(u.get("plano") or "").startswith("blk") and u.get("pago_ate")
                   and u.get("email") != _email_dono()) < VAGAS_BLACK_FUNDADOR
    except Exception:
        return False


def _preco_black_mensal():
    return PRECO_BLACK_FUNDADOR if _vaga_black() else PRECO_BLACK


def _preco_black_anual():
    return PRECO_BLACK_ANUAL_FUNDADOR if _vaga_black() else PRECO_BLACK_ANUAL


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
    if plano not in ("mensal", "anual", "std-mensal", "std-anual", "blk-mensal", "blk-anual"):
        plano = "mensal"
    std, blk, anual = plano.startswith("std"), plano.startswith("blk"), plano.endswith("anual")
    nome = ("Standard " if std else "Black " if blk else "Premium ") + ("anual" if anual else "mensal")
    cid = _asaas_cliente(u, doc)
    sub = _asaas_assinatura_ativa(cid)
    if sub and (_asaas_tipo(sub) != ("std" if std else "blk" if blk else "gold") or (sub.get("cycle") == "YEARLY") != anual):
        # trocou de plano: muda o valor da assinatura (a fatura em aberto também) e libera o novo plano já
        valor = ((PRECO_STD_ANUAL if anual else PRECO_STD) if std else (_preco_black_anual() if anual else _preco_black_mensal()) if blk
                 else (PRECO_ANUAL if anual else PRECO_MENSAL))
        _asaas("POST", "/subscriptions/" + sub["id"], {"value": valor, "cycle": "YEARLY" if anual else "MONTHLY",
                                                     "description": "NaMiraPregão - " + nome, "updatePendingPayments": True})
        if u.get("status") in ("ativo", "cancelado"):
            conta_mudar(u["email"], {"plano": plano})
        sub = _asaas("GET", "/subscriptions/" + sub["id"])
    if not sub:
        if std:
            valor = PRECO_STD_ANUAL if anual else PRECO_STD
        elif blk:
            valor = _preco_black_anual() if anual else _preco_black_mensal()
        else:
            valor = PRECO_ANUAL if anual else (PRECO_FUNDADOR if _vaga_fundador() else PRECO_MENSAL)
        hoje = _hoje_br()
        # quem ainda está no teste grátis só paga a primeira no fim do teste (pode pagar antes, se quiser)
        teste = str(u.get("teste_ate") or "")[:10] if u.get("status") == "teste" else ""
        sub = _asaas("POST", "/subscriptions", {"customer": cid, "billingType": "UNDEFINED", "value": valor,
                                                "nextDueDate": teste if teste > hoje else hoje, "cycle": "YEARLY" if anual else "MONTHLY",
                                                "description": "NaMiraPregão - " + nome,
                                                "externalReference": u["email"]})
    fat = _asaas_fatura_aberta(sub["id"])
    if not fat or not fat.get("invoiceUrl"):
        raise ValueError("A assinatura foi criada, mas a fatura ainda não apareceu. Tente de novo em 1 minuto.")
    return fat["invoiceUrl"]


def _asaas_tipo(sub):
    """Plano de uma assinatura do Asaas pela descrição: 'std', 'blk' ou 'gold'."""
    d = (sub or {}).get("description") or ""
    return "std" if "Standard" in d else "blk" if "Black" in d else "gold"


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
        anual, tipo = False, "gold"
        if p.get("subscription"):
            sb = _asaas("GET", "/subscriptions/" + p["subscription"])
            anual, tipo = sb.get("cycle") == "YEARLY", _asaas_tipo(sb)
        # pago até: vencimento desta fatura + 1 ciclo (repetir o aviso não soma de novo)
        # até o fim do dia (horário de Brasília) do vencimento + 1 ciclo
        fim = _quando(str(p.get("dueDate") or "")[:10]) + (366 if anual else 31) * 86400 + 27 * 3600 - 60
        antes = _quando(u.get("pago_ate"))
        fim = max(fim, antes)
        if fim > antes + 3600:  # pagamento novo (o mesmo aviso repetido não manda o e-mail de novo)
            _em_fundo(email_pagamento, u, fim, float(p.get("value") or 0))
        conta_mudar(email, {"status": "ativo", "plano": {"std": "std-", "blk": "blk-"}.get(tipo, "") + ("anual" if anual else "mensal"),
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
    atual = str(u.get("plano") or "") if u.get("status") in ("ativo", "cancelado") else ""
    return _pagina_publica("Assinar", f"""<style>.box .logo{{height:50px;margin:0 auto 26px}}.grp-pl{{margin:16px 0 6px;font-size:13px;line-height:1.45;color:#94a3bb}}.grp-pl b{{color:#fff;font-size:15px}}</style><h2>Assinar o NaMiraPregão</h2>
<p class="sub">Escolha o plano. O pagamento é feito no Asaas, nosso sistema de cobrança.</p>
{f'<div class="erro">{e(erro)}</div>' if erro else ''}
<form method="post" action="/assinar">
<p class="grp-pl"><b>Premium</b> · tudo liberado: busca, alertas, Mensagens do pregoeiro, MiraRobô, MiraScore, Gastos do governo, Meus Documentos e MiraChat</p>
<label class="plano"><input type="radio" name="plano" value="mensal"{' checked' if atual in ('mensal', '') else ''}><span><b>Premium mensal · {_brl(mensal)}/mês</b>
{f'<small>🎁 Preço de fundador: {_brl(mensal)} nos primeiros 12 meses (depois {_brl(PRECO_MENSAL)}) · restam poucas vagas</small>' if fundador else '<small>Cancele quando quiser</small>'}</span></label>
<label class="plano"><input type="radio" name="plano" value="anual"{' checked' if atual == 'anual' else ''}><span><b>Premium anual · {_brl(PRECO_ANUAL)}/ano</b><small>Equivale a {_brl(PRECO_ANUAL / 12)}/mês · pagamento único por ano</small></span></label>
<p class="grp-pl"><b>Black</b> · tudo do Premium + Painel do Licitante com IA: Leitor de Edital ({LIMITES_IA["leitura"]} leituras/mês), Pergunte ao edital, Calculadora de Lances, Gerador de Proposta, Buscador de Fornecedor e Manifestação ({LIMITES_IA["manifestacao"]}/mês)</p>
<label class="plano"><input type="radio" name="plano" value="blk-mensal"{' checked' if atual == 'blk-mensal' else ''}><span><b>Black mensal · {_brl(_preco_black_mensal())}/mês</b>{f'<small>🎁 Preço de fundador para os {VAGAS_BLACK_FUNDADOR} primeiros: {_brl(PRECO_BLACK_FUNDADOR)} enquanto você continuar assinando (depois das vagas, {_brl(PRECO_BLACK)}) · restam poucas vagas</small>' if _vaga_black() else '<small>Cancele quando quiser</small>'}</span></label>
<label class="plano"><input type="radio" name="plano" value="blk-anual"{' checked' if atual == 'blk-anual' else ''}><span><b>Black anual · {_brl(_preco_black_anual())}/ano</b><small>Equivale a {_brl(_preco_black_anual() / 12)}/mês · pagamento único por ano{f' · 🎁 preço de fundador (depois das vagas, {_brl(PRECO_BLACK_ANUAL)})' if _vaga_black() else ''}</small></span></label>
<p class="grp-pl"><b>Standard</b> · busca em todo o Brasil, alertas diários no e-mail e Oportunidades</p>
<label class="plano"><input type="radio" name="plano" value="std-mensal"{' checked' if atual == 'std-mensal' else ''}><span><b>Standard mensal · {_brl(PRECO_STD)}/mês</b><small>Cancele quando quiser</small></span></label>
<label class="plano"><input type="radio" name="plano" value="std-anual"{' checked' if atual == 'std-anual' else ''}><span><b>Standard anual · {_brl(PRECO_STD_ANUAL)}/ano</b><small>Equivale a {_brl(PRECO_STD_ANUAL / 12)}/mês · pagamento único por ano</small></span></label>
<label for="doc" style="margin-top:14px">CPF ou CNPJ para a cobrança</label>
<input id="doc" name="doc" inputmode="numeric" value="{e(doc)}" placeholder="000.000.000-00 ou 00.000.000/0000-00" required>
<div class="pix-dica" style="display:flex;gap:12px;align-items:flex-start;margin:16px 0 4px;padding:13px 15px;border-radius:12px;border:1px solid rgba(50,188,173,.55);background:rgba(50,188,173,.12)">
<svg width="30" height="30" viewBox="0 0 24 24" fill="none" aria-hidden="true" style="flex:none;margin-top:1px"><path d="M12 2.5 21.5 12 12 21.5 2.5 12z" fill="#32bcad"/><path d="M8 12l2.6 2.6L16 9.2" stroke="#fff" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/></svg>
<span style="font-size:14px;line-height:1.5"><b style="font-size:15px">⚡ Pague com Pix</b> <span style="display:inline-block;background:#32bcad;color:#fff;font-size:11px;font-weight:700;padding:2px 8px;border-radius:20px;vertical-align:1px;margin-left:4px">RECOMENDADO</span><br>
Aprovado em segundos e o acesso é liberado na hora. Na próxima tela, escolha <b>Pix</b> e pague pelo app do seu banco.<br><span style="opacity:.75;font-size:12.5px">Boleto e cartão também são aceitos.</span></span></div>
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
<img src="{SITE_PUBLICO}/logo-email.png?v=7" alt="NaMiraPregão" width="240" style="display:block;margin:10px 0 20px">
<h2 style="font-size:20px;margin:0 0 14px">{e(titulo)}</h2>{ps}{bt}
<p style="font-size:12.5px;color:#7a889e;line-height:1.5;border-top:1px solid #d8e0eb;padding-top:12px;margin-top:24px">{rodape or 'NaMiraPregão · namirapregao.com.br'}</p></div>"""


def _em_fundo(func, *args):
    def rodar():
        try:
            func(*args)
        except Exception as ex:
            print("e-mail não enviado:", erro_txt(ex))
    threading.Thread(target=rodar, daemon=True).start()


# Visual dos e-mails da conta: cartão branco com a logo, título, conteúdo e rodapé da equipe
_EM = {"az": "#1a5fd6", "navy": "#0c1730", "ouro": "#f0b429", "cinza": "#5b6b82", "borda": "#e3e9f2", "txt": "#24324a"}


def _em_botao(txt, link, cor=None):
    from html import escape as e
    return (f'<table role="presentation" cellpadding="0" cellspacing="0" border="0" style="margin:0 auto"><tr><td style="border-radius:10px;background:{cor or _EM["az"]}">'
            f'<a href="{e(link)}" style="display:inline-block;padding:14px 30px;font:bold 16px Arial,sans-serif;color:#fff;text-decoration:none;border-radius:10px">{txt}</a></td></tr></table>')


def _em_p(html):
    return f'<p style="margin:0 0 14px;font:16px/1.55 Arial,sans-serif;color:{_EM["txt"]}">{html}</p>'


def _em_faixa(html):
    """Faixa escura de destaque (teste grátis, valor pago, preço)."""
    return (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="background:{_EM["navy"]};border-radius:12px"><tr>'
            f'<td style="padding:16px 18px;font:15px/1.45 Arial,sans-serif;color:#dbe4f3">{html}</td></tr></table>')


def _em_selo(txt):
    return f'<span style="display:inline-block;background:{_EM["ouro"]};color:{_EM["navy"]};font:bold 12px Arial,sans-serif;padding:4px 10px;border-radius:20px;letter-spacing:.3px">{txt}</span>'


def _em_nota(html, tracejada=True):
    return (f'<div style="border:1px {"dashed #c7d3e6" if tracejada else "solid " + _EM["borda"]};border-radius:12px;padding:14px 16px;'
            f'font:14px/1.55 Arial,sans-serif;color:{_EM["txt"]};background:{"#fff" if tracejada else "#f7f9fd"}">{html}</div>')


def _em_casca(titulo, blocos, motivo="Você recebeu este e-mail porque tem uma conta no NaMiraPregão."):
    """Monta o e-mail. blocos: lista de trechos HTML, cada um vira uma linha do cartão."""
    from html import escape as e
    site, N, B = SITE_PUBLICO, _EM["navy"], _EM["borda"]
    linhas = "".join(f'<tr><td style="padding:{"20px" if k else "12px"} 28px 0">{b}</td></tr>' for k, b in enumerate(blocos))
    return f"""<div style="margin:0;padding:24px 10px;background:#eef2f8">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="max-width:580px;margin:0 auto;background:#fff;border-radius:16px;overflow:hidden;border:1px solid {B}">
<tr><td style="padding:26px 28px 6px"><img src="{site}/logo-email.png?v=7" alt="NaMiraPregão" width="240" style="display:block;border:0;width:240px;height:auto;font:bold 22px Arial,sans-serif;color:{_EM["az"]}"></td></tr>
<tr><td style="padding:14px 28px 0"><h1 style="margin:0;font:bold 25px/1.25 Arial,sans-serif;color:{N}">{titulo}</h1></td></tr>
{linhas}
<tr><td style="padding:24px 28px 26px"><div style="border-top:1px solid {B};padding-top:18px;font:12.5px/1.6 Arial,sans-serif;color:#7a889e">
  Bons negócios! 🚀<br><b style="color:{N}">Equipe NaMiraPregão</b><br>
  <a href="{site}" style="color:#7a889e">namirapregao.com.br</a> · <a href="{site}/termos" style="color:#7a889e">Termos de uso</a> · <a href="{site}/privacidade" style="color:#7a889e">Privacidade</a><br>
  {e(motivo)}</div></td></tr>
</table></div>"""


def _primeiro_nome(u):
    from html import escape as e
    return e((u.get("nome") or "").split(" ")[0] or "")


def email_boas_vindas(u):
    from html import escape as e
    nome = _primeiro_nome(u)
    fim = time.strftime("%d/%m/%Y", time.gmtime(_quando(u.get("teste_ate")) - 3 * 3600)) if u.get("teste_ate") else ""
    site, AZ, N, O = SITE_PUBLICO, _EM["az"], _EM["navy"], _EM["ouro"]

    def passo(n, tit, txt, link, ltxt):
        return (f'<tr><td valign="top" style="padding:0 14px 18px 0;width:38px"><div style="width:34px;height:34px;border-radius:17px;background:{O};color:{N};font:bold 16px Arial,sans-serif;line-height:34px;text-align:center">{n}</div></td>'
                f'<td valign="top" style="padding:0 0 18px;font:15px/1.5 Arial,sans-serif;color:{_EM["txt"]}"><b style="color:{N}">{tit}</b><br>{txt} '
                f'<a href="{e(link)}" style="color:{AZ};font-weight:bold;text-decoration:none">{ltxt} &rarr;</a></td></tr>')
    entrar = ("com o botão <b>Entrar com Google</b>" if u.get("google") else "com este e-mail e a senha que você cadastrou")
    html = _em_casca(f"Boas-vindas{', ' + nome if nome else ''}!", [
        _em_p("Sua conta está pronta. A partir de agora, as licitações da sua área chegam até você, sem precisar procurar portal por portal.").replace("margin:0 0 14px", "margin:0"),
        _em_faixa(f'{_em_selo("TESTE GRÁTIS")}<br><b style="color:#fff;font-size:18px;line-height:2">{DIAS_TESTE} dias com tudo liberado</b>'
                  + (f'<br>Válido até <b style="color:{O}">{fim}</b>. Sem cartão, sem compromisso.' if fim else '<br>Sem cartão, sem compromisso.')),
        _em_botao("Abrir o NaMiraPregão", site),
        f'<h2 style="margin:6px 0 16px;font:bold 18px Arial,sans-serif;color:{N}">Comece em 3 passos</h2><table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">'
        + passo(1, "Crie seus Alertas", "Cadastre as palavras dos produtos ou serviços que sua empresa vende. Toda manhã você recebe por e-mail as licitações novas.", site + "/alertas", "Criar alertas")
        + passo(2, "Salve as Oportunidades", "Na busca, clique na ⭐ das licitações que interessam e acompanhe tudo numa lista só, com os prazos.", site, "Buscar licitações")
        + passo(3, "Ative as Mensagens do Pregoeiro", "Instale a nossa extensão no Chrome e seja avisado quando o pregoeiro chamar sua empresa na disputa.", site + "/mensagens", "Ver como ativar")
        + "</table>",
        _em_nota(f'<b style="color:{N}">Como entrar:</b> acesse <a href="{site}" style="color:{AZ};font-weight:bold;text-decoration:none">{site.split("//")[1]}</a> {entrar} (<b>{e(u["email"])}</b>).<br>'
                 "Esqueceu a senha? Na tela de login, clique em <b>Esqueci minha senha</b>."),
    ], "Você recebeu este e-mail porque criou uma conta no NaMiraPregão.")
    enviar_email("Boas-vindas ao NaMiraPregão! Seu teste grátis começou 🎯", html, u["email"])


def email_pagamento(u, fim, valor):
    nome = _primeiro_nome(u)
    O = _EM["ouro"]
    cel = lambda rot, val: (f'<td valign="top" style="padding:4px 10px 4px 0"><div style="font:bold 11.5px Arial,sans-serif;color:#9fb0cc;letter-spacing:.4px">{rot}</div>'
                            f'<div style="font:bold 20px Arial,sans-serif;color:{O};margin-top:4px">{val}</div></td>')
    html = _em_casca("Pagamento confirmado ✓", [
        _em_p(f"Olá{', ' + nome if nome else ''}! Recebemos o seu pagamento. <b>Obrigado por assinar o NaMiraPregão!</b>").replace("margin:0 0 14px", "margin:0"),
        _em_faixa(f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"><tr>{cel("VALOR PAGO", _brl(valor))}{cel("ACESSO LIBERADO ATÉ", _data_br(fim))}</tr></table>'),
        _em_botao("Abrir o NaMiraPregão", SITE_PUBLICO),
        _em_nota("🧾 O <b>recibo</b> do pagamento é enviado pelo <b>Asaas</b>, nosso sistema de cobrança.<br>"
                 "📅 A próxima cobrança chega por e-mail perto do vencimento.<br>"
                 "⚙️ Para ver ou cancelar a assinatura, abra <b>Minha conta</b> no NaMiraPregão.", tracejada=False),
    ])
    enviar_email("NaMiraPregão: pagamento confirmado ✓", html, u["email"])


def email_docs_vencendo(u, docs):
    """Certidões que vencem em 7 dias: lista e link para Meus Documentos."""
    nome = _primeiro_nome(u)
    from html import escape as e
    lin = "".join(f'<tr><td style="padding:8px 0;border-bottom:1px solid {_EM["borda"]};font:15px Arial,sans-serif;color:{_EM["txt"]}">📄 <b>{e(d["titulo"])}</b></td>'
                  f'<td style="padding:8px 0;border-bottom:1px solid {_EM["borda"]};font:bold 15px Arial,sans-serif;color:#c2410c;text-align:right;white-space:nowrap">vence {_data_br(_quando(d["validade"] + "T15:00:00Z"))}</td></tr>' for d in docs)
    html = _em_casca("Certidão vencendo em 7 dias", [
        _em_p(f"Olá{', ' + nome if nome else ''}! {'Esta certidão vence' if len(docs) == 1 else 'Estas certidões vencem'} daqui a <b>7 dias</b>. Renove antes para não ser inabilitado numa licitação.").replace("margin:0 0 14px", "margin:0"),
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">{lin}</table>',
        _em_botao("Abrir Meus Documentos", SITE_PUBLICO + "/documentos"),
        _em_nota("Em <b>Meus Documentos</b>, cada certidão tem o link do site oficial para emitir a nova. Depois é só clicar em <b>Trocar</b> e enviar o arquivo novo.", tracejada=False),
    ])
    enviar_email(f"NaMiraPregão: {'certidão vence' if len(docs) == 1 else str(len(docs)) + ' certidões vencem'} em 7 dias", html, u["email"])


def email_teste_acabando(u):
    """Dois dias antes do fim do teste grátis: convite para assinar (enviado pela tarefa diária, uma vez)."""
    nome = _primeiro_nome(u)
    site, N, O = SITE_PUBLICO, _EM["navy"], _EM["ouro"]
    fim = time.strftime("%d/%m/%Y", time.gmtime(_quando(u.get("teste_ate")) - 3 * 3600))
    fundador = _vaga_fundador()
    mensal = PRECO_FUNDADOR if fundador else PRECO_MENSAL
    preco = (f'{_em_selo("🎁 PREÇO DE FUNDADOR")}<br><b style="color:#fff;font-size:24px;line-height:1.9">{_brl(mensal)}<span style="font-size:15px;color:#dbe4f3;font-weight:normal">/mês</span></b>'
             f'<br>Esse valor vale <b style="color:{O}">nos primeiros 12 meses</b> (depois, o preço normal é {_brl(PRECO_MENSAL)}). Restam poucas vagas.') if fundador else \
            (f'{_em_selo("ASSINATURA")}<br><b style="color:#fff;font-size:24px;line-height:1.9">{_brl(mensal)}<span style="font-size:15px;color:#dbe4f3;font-weight:normal">/mês</span></b>'
             f'<br>Ou {_brl(PRECO_ANUAL)} no plano anual. Cancele quando quiser.')
    preco = preco.replace("/mês</span></b>", "/mês</span> <span style=\"font-size:14px;color:#dbe4f3;font-weight:normal\">no Premium</span></b>", 1) + \
        f'<br><span style="font-size:13px;color:#dbe4f3">Ou plano Standard (busca e alertas) por {_brl(PRECO_STD)}/mês.</span>'
    item = lambda ico, txt: f'<tr><td valign="top" style="padding:0 10px 9px 0;font-size:17px;width:26px">{ico}</td><td style="padding:0 0 9px;font:15px/1.45 Arial,sans-serif;color:{_EM["txt"]}">{txt}</td></tr>'
    html = _em_casca("Seu teste grátis acaba em 2 dias", [
        _em_p(f"Olá{', ' + nome if nome else ''}! Seu teste do NaMiraPregão vai até <b>{fim}</b>. Assine agora para continuar sem parar de receber as licitações da sua área.").replace("margin:0 0 14px", "margin:0"),
        _em_faixa(preco),
        _em_botao("Assinar agora", site + "/assinar"),
        f'<h2 style="margin:6px 0 14px;font:bold 18px Arial,sans-serif;color:{N}">Assinando, você continua com</h2><table role="presentation" cellpadding="0" cellspacing="0" border="0">'
        + item("🔔", "<b>Alertas diários</b> com as licitações novas da sua área")
        + item("🔎", "<b>Busca</b> em todas as licitações abertas do PNCP")
        + item("💬", "<b>Mensagens do Pregoeiro</b> avisadas na hora")
        + item("📊", "<b>MiraScore</b>: veja se o órgão paga em dia")
        + item("📈", "<b>Gastos do governo</b>: quanto se compra e o preço pago")
        + item("🤝", "<b>MiraChat</b>: suporte direto pelo site")
        + "</table>",
        _em_nota("Pagamento por <b>Pix</b>, boleto ou cartão. Depois que o teste acabar, sua conta e seus alertas ficam guardados: é só assinar para voltar a usar."),
    ])
    enviar_email("Seu teste grátis do NaMiraPregão acaba em 2 dias", html, u["email"])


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
    nome = _primeiro_nome(u)
    return _em_casca("Crie sua nova senha", [
        _em_p(f"Olá{', ' + nome if nome else ''}! Recebemos um pedido para criar uma nova senha no NaMiraPregão. Clique no botão abaixo:").replace("margin:0 0 14px", "margin:0"),
        _em_botao("Criar nova senha", link),
        _em_nota("⏱️ O link vale por <b>1 hora</b> e só pode ser usado uma vez.<br>"
                 "🔒 Se não foi você que pediu, pode ignorar este e-mail: sua senha continua a mesma.", tracejada=False),
    ], "Você recebeu este e-mail porque alguém pediu uma nova senha para esta conta.")


def pagina_esqueci(msg="", erro=""):
    from html import escape as e
    return _pagina_publica("Esqueci minha senha", f"""<h2>Esqueci minha senha</h2>
<p class="sub">Informe o e-mail da sua conta. Vamos mandar um link para você criar uma senha nova.</p>
{f'<div class="ok">{e(msg)}</div>' if msg else ''}{f'<div class="erro">{e(erro)}</div>' if erro else ''}
<form method="post" action="/esqueci"><label for="email">E-mail</label><input id="email" name="email" type="email" placeholder="seu@email.com" autocomplete="username" required>
<button type="submit">Mandar o link</button></form>
<p class="pe"><a href="/entrar">Voltar para entrar</a></p>""")


def pagina_nova_senha(t, erro=""):
    from html import escape as e
    return _pagina_publica("Nova senha", f"""<h2>Criar nova senha</h2>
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
        ok = "Se esse e-mail tiver conta no NaMiraPregão, o link chega em alguns minutos. Olhe também a caixa de spam."
        agora = time.time()
        pedidos = [x for x in _esqueci_pedidos.get(email, []) if agora - x < 3600]
        if len(pedidos) >= 3:  # no máximo 3 e-mails por hora para o mesmo endereço
            _html(handler, pagina_esqueci(ok))
            return True
        _esqueci_pedidos[email] = pedidos + [agora]
        try:
            u = conta_buscar(email, fresco=True)
            if u and email != _email_dono():
                link = "https://" + (_host(handler) or DOMINIO) + "/nova-senha?t=" + _link_senha(u)
                enviar_email("NaMiraPregão: crie sua nova senha", _email_senha(u, link), email)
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
        html = _email_modelo("Nova mensagem no MiraChat", [f"<b>{e(quem)}</b> escreveu:", f"<i>“{e(texto[:500])}”</i>"],
                             ("Responder no NaMiraPregão", SITE_PUBLICO + "/atendimento?c=" + urllib.parse.quote(email)))
        _em_fundo(enviar_email, "NaMiraPregão: nova mensagem de " + (u.get("nome") or email), html, None)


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
<p class="pe"><a href="/">Voltar para o NaMiraPregão</a></p>""", 760)


def pagina_termos():
    c = _contato_html()
    return _texto_legal("Termos de uso", [
        ("1. Quem somos", [f"O NaMiraPregão (namirapregao.com.br) é um serviço online oferecido por Rute Pereira da Silva, pessoa física, com sede em Brasília/DF. Contato: {c}.",
                           "Ao criar uma conta ou usar o NaMiraPregão, você concorda com estes Termos e com a nossa <a href=\"/privacidade\">Política de privacidade</a>."]),
        ("2. O que o NaMiraPregão faz", ["O NaMiraPregão ajuda empresas a encontrar licitações públicas: busca licitações com proposta em aberto, envia alertas diários por e-mail conforme as palavras escolhidas, mostra quanto o governo pagou por produtos e, com a extensão do Chrome, organiza as mensagens do pregoeiro das disputas que você acompanha.",
                                        "As informações vêm de fontes públicas, principalmente o PNCP (Portal Nacional de Contratações Públicas) e o Compras.gov.br. Não somos um órgão público e não temos ligação com essas plataformas."]),
        ("3. Confira sempre o edital", ["Fazemos o possível para mostrar dados corretos e atualizados, mas eles dependem dos portais públicos, que podem atrasar, ficar fora do ar ou conter erros. Por isso, <b>confira sempre o edital e as informações no portal oficial</b> antes de participar de uma licitação.",
                                        "O NaMiraPregão não garante que todas as licitações serão encontradas, nem que os alertas e mensagens chegarão a tempo. Prazos, propostas, documentos e lances são de responsabilidade de cada participante."]),
        ("4. Conta e acesso", ["Para usar o NaMiraPregão você cria uma conta com e-mail e senha (ou com o Google). Mantenha sua senha em segredo: o acesso é pessoal e não pode ser compartilhado com outras pessoas ou empresas.",
                               "Você é responsável pelas informações que cadastrar e pelo que for feito com a sua conta."]),
        ("5. Teste grátis, planos e pagamento", [f"Toda conta nova tem <b>{DIAS_TESTE} dias de teste grátis</b>, sem precisar de cartão. Depois disso, para continuar usando, é preciso assinar um plano.",
                                                 "Os preços ficam na página Assinar. A assinatura <b>renova automaticamente</b> a cada mês (plano mensal) ou ano (plano anual), até você cancelar. Quem assina com preço promocional (como o preço de fundador) paga esse valor nos primeiros 12 meses; depois, a assinatura passa para o preço normal do plano, com aviso por e-mail antes.",
                                                 "As cobranças são feitas pelo Asaas, que aceita Pix, boleto e cartão. O NaMiraPregão não recebe nem guarda dados do seu cartão. É emitido <b>recibo de pagamento</b>.",
                                                 "Se o pagamento atrasar, o acesso continua por até 3 dias. Depois disso, fica bloqueado até o pagamento ser feito. Seus alertas e dados ficam guardados."]),
        ("6. Cancelamento e reembolso", ["Você pode cancelar quando quiser, em <b>Minha conta</b>. Após cancelar, o acesso continua até o fim do período já pago e não haverá novas cobranças.",
                                         "Se você se arrepender da primeira contratação, pode pedir o reembolso integral em até 7 dias depois do pagamento (direito de arrependimento, art. 49 do Código de Defesa do Consumidor), pelo contato informado no item 1. Fora desse caso, não há devolução proporcional de períodos já pagos."]),
        ("7. Uso correto", ["Não é permitido: revender ou repassar o acesso; compartilhar a conta; copiar o conteúdo do site em massa por meios automáticos; tentar burlar a segurança ou atrapalhar o funcionamento do site.",
                            "Se isso acontecer, a conta pode ser suspensa ou encerrada."]),
        ("8. Extensão do Chrome", ["A extensão “NaMiraPregão – Mensagens do Pregoeiro” lê, no seu próprio navegador, as páginas do Compras.gov.br que você abre, para organizar as mensagens, os itens e a sua posição nas disputas. Ela não envia lances, não preenche nada por você e não guarda sua senha do Compras.gov.br."]),
        ("9. Limite de responsabilidade", ["O NaMiraPregão é uma ferramenta de apoio. Não nos responsabilizamos por perdas decorrentes de licitações não encontradas, informações erradas vindas dos portais públicos, mensagens não recebidas, instabilidade da internet ou dos portais, nem por decisões tomadas com base nas informações do site.",
                                           "Em qualquer caso, a responsabilidade do NaMiraPregão fica limitada ao valor pago pelo usuário nos últimos 3 meses."]),
        ("10. Mudanças no serviço e nestes Termos", ["Podemos melhorar, mudar ou encerrar funcionalidades. Se estes Termos ou os preços mudarem, avisaremos por e-mail com antecedência. Mudanças de preço só valem a partir da renovação seguinte."]),
        ("11. Lei e foro", ["Estes Termos seguem as leis do Brasil. Fica eleito o foro de Brasília/DF, ressalvado o direito do consumidor de usar o foro do seu domicílio."]),
    ])


def pagina_privacidade():
    c = _contato_html()
    return _texto_legal("Política de privacidade", [
        ("1. Quem cuida dos seus dados", [f"Esta Política explica como o NaMiraPregão (namirapregao.com.br), oferecido por Rute Pereira da Silva, de Brasília/DF, trata os seus dados pessoais, de acordo com a Lei Geral de Proteção de Dados (LGPD, Lei 13.709/2018). Contato para assuntos de privacidade: {c}."]),
        ("2. Quais dados coletamos", ["<b>Cadastro:</b> nome, e-mail, CNPJ e razão social da empresa (a razão social é preenchida automaticamente com dados públicos da Receita Federal) e sua senha, guardada de forma cifrada (nem nós conseguimos ler).",
                                      "<b>Login com Google:</b> se você entrar pelo Google, recebemos apenas seu nome e e-mail.",
                                      "<b>Uso do serviço:</b> os alertas que você cria (palavras, estados, categorias) e a data do último e-mail enviado.",
                                      "<b>Meus Documentos e foto:</b> os arquivos que você enviar (contrato social, certidões, atestados e outros), com as datas de validade que você informar, e a foto ou logo da conta. Ficam numa área privada: só você acessa pelo site, e servem apenas para você guardar, baixar e receber o aviso de vencimento. Ao remover um documento, o arquivo é apagado.",
                                      "<b>Pagamento:</b> CPF ou CNPJ de cobrança e a situação da assinatura. Os dados de pagamento (cartão, Pix, boleto) ficam com o Asaas; não recebemos nem guardamos dados de cartão.",
                                      "<b>No seu navegador:</b> as licitações salvas em Oportunidades e as mensagens lidas pela extensão do Chrome ficam guardadas no seu próprio computador, não nos nossos servidores."]),
        ("3. Para que usamos", ["Criar e manter sua conta; mandar os alertas diários e os e-mails da conta (boas-vindas, troca de senha, pagamento); cobrar e controlar a assinatura; dar suporte; cumprir obrigações legais; e proteger o site contra fraudes e abusos.",
                                "Não vendemos seus dados e não usamos seus dados para propaganda de terceiros."]),
        ("4. Com quem compartilhamos", ["Só com os serviços necessários para o NaMiraPregão funcionar: <b>Render</b> (hospedagem do site), <b>Supabase</b> (banco de dados), <b>Resend</b> (envio de e-mails), <b>Asaas</b> (cobranças), <b>Google</b> (login, se você escolher) e <b>BrasilAPI</b> (consulta pública do CNPJ ao criar a conta). Alguns desses serviços podem guardar dados fora do Brasil, com proteções adequadas.",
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
    blk_f = _sb_ligado() and _vaga_black()
    mensal = PRECO_FUNDADOR if fundador else PRECO_MENSAL
    h = (h.replace("{{ICONES}}", icones).replace("{{LOGO}}", LOGO_TOPO)
         .replace("{{MENSAL}}", _brl(mensal)).replace("{{ANUAL}}", _brl(PRECO_ANUAL)).replace("{{ANUAL_MES}}", _brl(PRECO_ANUAL / 12))
         .replace("{{STD}}", _brl(PRECO_STD)).replace("{{STD_ANUAL}}", _brl(PRECO_STD_ANUAL))
         .replace("{{BLACK}}", _brl(PRECO_BLACK_FUNDADOR if blk_f else PRECO_BLACK))
         .replace("{{BLACK_FITA}}", f"🎁 Só {VAGAS_BLACK_FUNDADOR} vagas com preço de fundador" if blk_f else "🤖 Com IA")
         .replace("{{BLACK_DE}}", f"<s>{_brl(PRECO_BLACK)}</s> · preço travado enquanto assinar · ou {_brl(PRECO_BLACK_ANUAL_FUNDADOR)}/ano" if blk_f else f"ou {_brl(PRECO_BLACK_ANUAL)}/ano · cancele quando quiser").replace("{{BLACK_ANUAL}}", _brl(PRECO_BLACK_ANUAL))
         .replace("{{LEITURAS}}", str(LIMITES_IA["leitura"])).replace("{{MANIFS}}", str(LIMITES_IA["manifestacao"]))
         .replace("{{FITA}}", f'<div class="fita">🎁 Valor especial para os primeiros assinantes</div>' if fundador else '<div class="fita">⭐ Mais completo</div>')
         .replace("{{DE}}", f"<s>{_brl(PRECO_MENSAL)}</s> · nos primeiros 12 meses · ou {_brl(PRECO_ANUAL)}/ano" if fundador else f"ou {_brl(PRECO_ANUAL)}/ano · cancele quando quiser"))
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
        _html(handler, _pagina_simples("Minha conta", "<h2>Minha conta</h2><p class='sub'>Você é a dona do NaMiraPregão: acesso completo, sem cobrança.</p>" + (_bloco_foto(c) if _sb_ligado() else "") + "<a class='bt2' href='/admin'>Ir para a Administração</a><a class='bt2 sec' href='/'>Voltar para o NaMiraPregão</a><p class='pe'><a href='/sair'>Sair</a></p>"))
        return True
    if caminho == "/assinar":
        if not _asaas_ligado():
            _html(handler, _pagina_publica("Assinar", "<h2>Assinar o NaMiraPregão</h2><p class='sub'>O pagamento online está sendo ligado. Enquanto isso, fale com a gente que liberamos sua assinatura.</p><a class='bt2 sec' href='/minha-conta'>Voltar</a>"))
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
        # já tem assinatura? vai direto para a fatura em aberto (2ª via), a não ser que queira trocar de plano
        if (u.get("status") in ("ativo", "cancelado") or u.get("pago_ate")) and "trocar=1" not in (handler.path or ""):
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
        if c.get("dona"):
            return False
        if not _situacao(c)["bloqueado"]:
            if _so_gold(caminho) and _nivel(c) == "standard":
                if caminho.startswith("/api/"):
                    corpo = '{"erro": "Esta função é do plano Premium."}'.encode()
                    handler.send_response(403)
                    handler.send_header("Content-Type", "application/json; charset=utf-8")
                    handler.send_header("Content-Length", str(len(corpo)))
                    handler.end_headers()
                    handler.wfile.write(corpo)
                else:
                    _html(handler, pagina_gold())
                return True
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
        if caminho in ("/api/docs", "/api/docs/validade", "/api/docs/apagar"):
            if _barrar_sem_senha(self, caminho):
                return
            email = (_conta(self) or {}).get("email")
            try:
                tam = int(self.headers.get("Content-Length") or 0)
                if tam > DOC_MAX * 1.4 + 20000:
                    raise ValueError("O arquivo precisa ter até 10 MB.")
                d = json.loads(self.rfile.read(tam).decode("utf-8") or "{}")
                if not email or not _sb_ligado():
                    raise ValueError("Entre na sua conta.")
                if caminho == "/api/docs":
                    doc_salvar(email, d)
                elif caminho == "/api/docs/validade":
                    doc_validade(email, d.get("id"), d.get("validade"))
                else:
                    doc_apagar(email, d.get("id"))
                return self._send(200, '{"ok": true}', "application/json; charset=utf-8")
            except ValueError as ex:
                return self._send(400, json.dumps({"erro": str(ex)}, ensure_ascii=False), "application/json; charset=utf-8")
            except Exception as ex:
                det = erro_txt(ex)
                sys.stderr.write("docs: " + det + "\n"); sys.stderr.flush()
                msg = "Não consegui salvar agora. Tente de novo em instantes."
                if (_conta(self) or {}).get("dona"):
                    msg += " Motivo: " + det[:220]
                return self._send(500, json.dumps({"erro": msg}, ensure_ascii=False), "application/json; charset=utf-8")
        if caminho == "/api/foto":
            if _barrar_sem_senha(self, caminho):
                return
            email = (_conta(self) or {}).get("email")
            try:
                tam = min(int(self.headers.get("Content-Length") or 0), 250000)
                d = json.loads(self.rfile.read(tam).decode("utf-8") or "{}")
                if not email or not _sb_ligado():
                    raise ValueError("Entre na sua conta para trocar a foto.")
                foto_apagar(email) if d.get("apagar") else foto_salvar(email, d.get("img"))
                return self._send(200, '{"ok": true}', "application/json; charset=utf-8")
            except ValueError as ex:
                return self._send(400, json.dumps({"erro": str(ex)}, ensure_ascii=False), "application/json; charset=utf-8")
            except Exception as ex:
                det = erro_txt(ex)
                sys.stderr.write("foto: " + det + "\n"); sys.stderr.flush()
                msg = "Não consegui salvar a imagem agora. Tente de novo em instantes."
                if (_conta(self) or {}).get("dona"):  # só a dona vê o motivo técnico (sem chaves)
                    msg += " Motivo: " + det[:220]
                return self._send(500, json.dumps({"erro": msg}, ensure_ascii=False), "application/json; charset=utf-8")
        if caminho == "/api/ia":
            c = _conta(self)
            if not pode_ferramentas_black(c):
                return self._send(403, json.dumps({"erro": "Ferramenta ainda não liberada para a sua conta."}, ensure_ascii=False), "application/json; charset=utf-8")
            if not ia_ligada():
                return self._send(503, json.dumps({"erro": "A IA ainda não está ligada."}, ensure_ascii=False), "application/json; charset=utf-8")
            try:
                tam = int(self.headers.get("Content-Length") or 0)
                if tam > 30_000_000:
                    raise ValueError("Os arquivos ficaram grandes demais. Envie menos páginas.")
                d = json.loads(self.rfile.read(tam).decode("utf-8") or "{}")
                acao, lote = str(d.get("acao") or "")[:20], str(d.get("lote") or "")[:40]
                barra = uso_ia_conferir(c, acao, lote)
                if barra:
                    return self._send(429, json.dumps({"erro": barra, "limite": True}, ensure_ascii=False), "application/json; charset=utf-8")
                res = ia_perguntar(d.get("texto"), d.get("imagens") or [], d.get("nivel"), d.get("ferramenta"))
                res["uso"] = uso_ia_somar(c, acao, lote)
                sys.stderr.write(f"ia: {d.get('ferramenta') or '-'} {acao or ''} ok ({res.get('modelo')}, {len(res['texto'])} letras)\n"); sys.stderr.flush()
                return self._send(200, json.dumps(res, ensure_ascii=False), "application/json; charset=utf-8")
            except ValueError as ex:
                return self._send(400, json.dumps({"erro": str(ex)}, ensure_ascii=False), "application/json; charset=utf-8")
            except Exception as ex:
                sys.stderr.write("ia: " + erro_txt(ex) + "\n"); sys.stderr.flush()
                return self._send(502, json.dumps({"erro": "A IA não respondeu: " + erro_txt(ex)[:300]}, ensure_ascii=False), "application/json; charset=utf-8")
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
        if DOMINIO_ATIVO and _host(self).endswith(".onrender.com") and u.path in ("/", "/index.html", "/licitacao", "/gastos", "/alertas", "/mensagens"):
            return _redirecionar(self, "https://" + DOMINIO + self.path)
        if u.path == "/api/conta-ok":  # o MiraScore pergunta se este login está liberado (teste ou assinatura em dia)
            c = _conta(self)
            ok = bool(c) and (bool(c.get("dona")) or (not _situacao(c)["bloqueado"] and _nivel(c) == "gold"))
            return self._send(200, json.dumps({"ok": ok}), "application/json; charset=utf-8")
        if u.path == "/api/ia/ok":
            return self._send(200, json.dumps({"ok": pode_ferramentas_black(_conta(self)) and ia_ligada()}), "application/json; charset=utf-8")
        if u.path in ("/painel", "/manifestacao", "/calculadora", "/fornecedor", "/proposta", "/leitor") and not pode_ferramentas_black(_conta(self)):
            return _redirecionar(self, "/")
        if u.path in ("/ferramentas/manifestacao", "/ferramentas/calculadora", "/ferramentas/fornecedor", "/ferramentas/proposta", "/ferramentas/leitor"):
            if not pode_ferramentas_black(_conta(self)):
                return _redirecionar(self, "/")
            c = _conta(self) or {}
            doc = re.sub(r"\D", "", str(c.get("cnpj") or ""))
            if len(doc) == 14:
                doc = f"{doc[:2]}.{doc[2:5]}.{doc[5:8]}/{doc[8:12]}-{doc[12:]}"
            elif len(doc) == 11:
                doc = f"{doc[:3]}.{doc[3:6]}.{doc[6:9]}-{doc[9:]}"
            quem = json.dumps({"me": str(c.get("empresa") or ""), "mn": "" if c.get("dona") else str(c.get("nome") or ""), "mc": doc}, ensure_ascii=False).replace("<", "\\u003c")
            with open(os.path.join(FERRAMENTAS_DIR, u.path.rsplit("/", 1)[1] + ".html"), "rb") as f:
                dados = f.read().replace(b"<head>", ("<head>\n<script>window.NM_ASSINANTE=" + quem + "</script>" + FERR_CEDO).encode("utf-8"), 1)
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(dados)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(dados)
            return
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
        if u.path.startswith("/api/docs"):  # Meus Documentos
            email = (_conta(self) or {}).get("email")
            if not email or not _sb_ligado():
                return self._send(400, '{"erro": "Entre na sua conta."}', "application/json; charset=utf-8")
            try:
                if u.path == "/api/docs":
                    return self._send(200, json.dumps({"docs": docs_listar(email), "tipos": [dict(zip(("id", "titulo", "grupo", "validade", "link", "dica"), t)) for t in DOC_TIPOS],
                                                       "hoje": _hoje_br()}, ensure_ascii=False), "application/json; charset=utf-8")
                if u.path == "/api/docs/baixar":
                    d = _doc_um(email, (urllib.parse.parse_qs(u.query).get("id") or ["0"])[0])
                    dados, nome = _st("GET", d["caminho"]), d["arquivo"]
                elif u.path == "/api/docs/zip":
                    buf, usados = io.BytesIO(), set()
                    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
                        for d in _sb("GET", "documentos?email=eq." + urllib.parse.quote(email.lower()) + "&select=*&order=criado.asc") or []:
                            n = re.sub(r"[^\w.\- ]", "_", d["titulo"]) + "." + d["arquivo"].rsplit(".", 1)[-1]
                            k = 2
                            while n in usados:
                                n = n.rsplit(".", 1)[0].rstrip(" 0123456789(") + f" ({k})." + n.rsplit(".", 1)[-1]; k += 1
                            usados.add(n)
                            z.writestr(n, _st("GET", d["caminho"]))
                    dados, nome = buf.getvalue(), "documentos-habilitacao.zip"
                else:
                    return self._send(404, "não encontrado", "text/plain; charset=utf-8")
                ext = nome.rsplit(".", 1)[-1].lower()
                self.send_response(200)
                self.send_header("Content-Type", {"pdf": "application/pdf", "jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "zip": "application/zip"}.get(ext, "application/octet-stream"))
                self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + urllib.parse.quote(nome))
                self.send_header("Content-Length", str(len(dados)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(dados)
                return
            except ValueError as ex:
                return self._send(404, json.dumps({"erro": str(ex)}, ensure_ascii=False), "application/json; charset=utf-8")
            except Exception as ex:
                sys.stderr.write("docs: " + erro_txt(ex) + "\n"); sys.stderr.flush()
                return self._send(500, json.dumps({"erro": "Não consegui abrir os documentos agora. Tente de novo em instantes."}, ensure_ascii=False), "application/json; charset=utf-8")
        if u.path == "/foto":  # foto ou logo de quem está logado
            f = foto_de((_conta(self) or {}).get("email")) if _sb_ligado() else None
            if not f:
                return self._send(404, "sem foto", "text/plain; charset=utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "image/png" if f[:4] == b"\x89PNG" else "image/jpeg")
            self.send_header("Content-Length", str(len(f)))
            self.send_header("Cache-Control", "private, max-age=86400")
            self.end_headers()
            self.wfile.write(f)
            return
        if u.path == "/score":  # botão Score: leva ao MiraScore com um passe de 2 minutos (os dois sites estão em endereços diferentes)
            cnpj = re.sub(r"\D", "", (urllib.parse.parse_qs(u.query).get("cnpj") or [""])[0])[:14]
            q = {"cnpj": cnpj} if cnpj else {}
            if _senha_site():
                exp = str(int(time.time()) + 120)
                q["passe"] = exp + "." + hmac.new(_token_site().encode(), ("score-passe|" + exp).encode(), hashlib.sha256).hexdigest()
            return _redirecionar(self, SCORE_URL + "/" + ("?" + urllib.parse.urlencode(q) if q else ""))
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
        if u.path == "/api/vencedores":
            q = urllib.parse.parse_qs(u.query)
            res = vencedores_pncp(q.get("k", [""])[0], q.get("itens", [""])[0].split(","), q.get("c", [""])[0])
            return self._send(200, json.dumps(res, ensure_ascii=False), "application/json; charset=utf-8")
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
        if u.path in ("/api/edital/zip", "/api/edital/arquivo"):
            q = urllib.parse.parse_qs(u.query)
            idp = q.get("id", [""])[0]
            try:
                if u.path == "/api/edital/zip":
                    dados, nome = edital_zip(idp), "edital-" + re.sub(r"[^\w-]", "-", idp) + ".zip"
                else:
                    dados, nome = edital_arquivo(idp, int((q.get("n") or ["-1"])[0]))
            except ValueError as e:
                return self._send(400, str(e), "text/plain; charset=utf-8")
            except Exception as e:
                return self._send(502, "O PNCP não respondeu: " + erro_txt(e), "text/plain; charset=utf-8")
            ext = nome.rsplit(".", 1)[-1].lower()
            self.send_response(200)
            self.send_header("Content-Type", {"pdf": "application/pdf", "zip": "application/zip"}.get(ext, "application/octet-stream"))
            self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + urllib.parse.quote(nome))
            self.send_header("Content-Length", str(len(dados)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(dados)
            return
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
        m_vid = re.fullmatch(r"/videos/([a-z0-9-]+)\.(mp4|jpg)", u.path)
        if m_vid:
            return enviar_video(self, m_vid.group(1) + "." + m_vid.group(2))
        if u.path == "/extensao/baixar":
            dados, ver = extensao_zip()
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Disposition", f'attachment; filename="NaMiraPregao-extensao-v{ver}.zip"')
            self.send_header("Content-Length", str(len(dados)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(dados)
            return
        if u.path in ("/", "/index.html", "/licitacao", "/gastos", "/alertas", "/mensagens", "/atendimento", "/robo", "/documentos", "/tutorial", "/como-usar", "/manifestacao", "/calculadora", "/fornecedor", "/proposta", "/leitor", "/painel"):
            pagina = PAGINA.replace("__EXT_VER__", extensao_versao())
            if _senha_site():
                from html import escape
                c = _conta(self) or {}
                nome = (c.get("nome") or "").strip() or "Minha conta"
                ini = "".join(w[0] for w in nome.split()[:2]).upper()
                av = _avatar(c.get("email"), ini)
                pagina = pagina.replace("<!--CONTA-->", f'<div class="conta" title="Minha conta"><a class="quem" href="/minha-conta">{av}<b>{escape(nome)}</b></a>'
                                        + ('<a href="/atendimento" title="MiraChat">MiraChat</a><a href="/admin" title="Administração">Admin</a>' if c.get("dona") and _sb_ligado() else '')
                                        + '<a href="/sair" title="Sair do NaMiraPregão">Sair</a></div>', 1)
                # todos os planos usam o visual preto e dourado da logo; a diferença entre eles fica nas ferramentas
                pagina = pagina.replace("<html", '<html class="std nm-black"' if _nivel(c) == "standard" else '<html class="nm-black"', 1)
                if _sb_ligado() and _nivel(c) == "gold":
                    pagina = pagina.replace("<!--CHAT-->", "<script>window.SL_PAPEL=" + json.dumps("dona" if c.get("dona") else "assinante")
                                            + ";window.SL_DONA=" + json.dumps((os.environ.get("SITE_NOME", "").strip() or "Rute Silva").split(" ")[0]) + ";</script>", 1)
                pagina = pagina.replace("<!--PAINEL-->", '<a class="aba" id="aba-painel" href="/painel" target="_blank" rel="noopener" title="Painel do Licitante (abre em outra aba)"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M8 7V5a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/><rect x="3" y="7" width="18" height="13" rx="2"/><path d="M3 12h18"/><path d="M11 12v2h2v-2"/></svg>Painel do Licitante</a>' if pode_ferramentas_black(c) else '', 1)
                pagina = pagina.replace("<!--CONTA-LAT-->", f'<div class="lat-conta"><a class="quem" href="/minha-conta" title="Minha conta">{av}<b>{escape(nome)}</b></a>'
                                        + ('<a class="aba" id="aba-sup" href="/atendimento" title="Conversas com os assinantes"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M4 13a8 8 0 0 1 16 0"/><rect x="2.5" y="13" width="4" height="6" rx="1.5"/><rect x="17.5" y="13" width="4" height="6" rx="1.5"/><path d="M20 19a3 3 0 0 1-3 3h-3"/></svg>MiraChat <b class="nmsg" id="n-sup" hidden>0</b></a>' if c.get("dona") and _sb_ligado() else '')
                                        + ('<a class="aba" href="/admin" title="Administração"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3l8 3v6c0 4.5-3.4 8.3-8 9-4.6-.7-8-4.5-8-9V6z"/><path d="M9 12l2 2 4-4"/></svg>Admin</a>' if c.get("dona") and _sb_ligado() else '')
                                        + '<a class="aba sair" href="/sair" title="Sair do NaMiraPregão"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M15 4h3a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2h-3"/><path d="M10 17l-5-5 5-5"/><path d="M5 12h11"/></svg>Sair</a></div>', 1)
            return self._send(200, pagina, "text/html; charset=utf-8")
        self._send(404, "não encontrado", "text/plain; charset=utf-8")


def main():
    na_nuvem = "PORT" in os.environ
    srv = ThreadingHTTPServer(("0.0.0.0" if na_nuvem else "127.0.0.1", PORT), Handler)
    print(f"Busca Licitações rodando na porta {PORT}")
    if na_nuvem or os.environ.get("AQUECER") == "1":
        threading.Thread(target=aquecedor, daemon=True).start()
    srv.serve_forever()


if __name__ == "__main__":
    main()

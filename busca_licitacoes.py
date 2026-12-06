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
                f'<img src="{SITE}/logo-email.png?v=5" alt="NaMiraPregão" width="258" height="60" style="display:block;border:0;height:60px;width:auto;margin:0 0 10px -6px;font:700 22px Arial,sans-serif;color:#3b7bea">'
                f'<div style="background:#fff;border:1px solid #e3e8f0;border-radius:8px;padding:18px 20px">'
                f'<div style="font-size:17px;font-weight:700;color:#0c326f;margin-bottom:6px">Nenhuma licitação nova nos seus alertas hoje</div>'
                f'<div style="color:#5a6b80;font-size:14px">{e(filtro)}</div>'
                f'<div style="color:#14202e;font-size:14px;margin-top:12px">Dica: se isso acontecer sempre, acrescente estados vizinhos ou mais palavras nos seus alertas.</div>'
                f'<a href="{SITE}/alertas" style="display:inline-block;margin-top:14px;background:#1351b4;color:#fff;text-decoration:none;font-weight:700;padding:10px 18px;border-radius:8px">Ajustar meus alertas</a></div>'
                f'<p style="font-size:12px;color:#5a6b80;margin-top:14px">Dados do PNCP. Você recebe este e-mail porque tem alertas ligados no NaMiraPregão.</p></div></div>')
    return (f'<div style="font-family:Arial,sans-serif;background:#f3f5f9;padding:20px;color:#14202e">'
            f'<div style="max-width:720px;margin:auto">'
            f'<img src="{SITE}/logo-email.png?v=5" alt="NaMiraPregão" width="258" height="60" style="display:block;border:0;height:60px;width:auto;margin:0 0 6px -6px;font:700 22px Arial,sans-serif;color:#3b7bea">'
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
#jan-atu{position:fixed;top:10px;right:14px;z-index:50;font:600 13px var(--font);padding:7px 14px;border-radius:999px;border:1px solid var(--line);background:var(--surf);color:var(--ink);cursor:pointer;box-shadow:0 2px 10px rgba(0,0,0,.25)}#jan-atu:hover{border-color:var(--gold)}#jan-atu:disabled{opacity:.7;cursor:wait}html.janela body{padding-left:0!important}html.janela .wrap{padding-top:12px;max-width:none}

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
:root[data-theme="light"] .ufc[aria-pressed="true"],:root[data-theme="light"] .ufc.uf-ok{background:#2563EB;border-color:#2563EB;color:#fff}
.data-box .modo button[aria-pressed="true"]{background:transparent;border-color:var(--gold);color:var(--gold);font-weight:700}
:root[data-theme="light"] .data-box .modo button[aria-pressed="true"]{background:transparent;border-color:#CA8A04;color:#A16207}
.lado>div:first-child b{font:700 18px var(--font);letter-spacing:-.01em;line-height:1.1;color:#fff;font-variant-numeric:tabular-nums;overflow-wrap:anywhere}
:root[data-theme="light"] .lado>div:first-child b{color:#0B1730}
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
.sub .sub-g{color:#4ade80}.sub .sub-p{color:#fb923c}.sub-2{margin-top:12px}:root[data-theme="light"] .sub .sub-g{color:#15803d}:root[data-theme="light"] .sub .sub-p{color:#c2410c}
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
  .lat-logo .lg-nome{display:none}.lat-logo .lg-nome img{width:auto;height:38px}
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
    <a class="lat-logo" href="/" title="NaMiraPregão" aria-label="NaMiraPregão"><img src="data:image/png;base64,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" alt="" class="lg-esc"><img src="data:image/png;base64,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" alt="" class="lg-cla"><span class="lg-nome"><img src="data:image/png;base64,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" alt="NaMiraPregão" class="lg-esc"><img src="data:image/png;base64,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" alt="NaMiraPregão" class="lg-cla"></span></a>
    <a class="aba" id="aba-lic" href="/" aria-current="page"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round"><circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/></svg>Licitações</a>
    <button type="button" class="aba" id="aba-op" aria-pressed="false" title="Licitações que você salvou"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linejoin="round"><path d="M12 3.5l2.6 5.3 5.9.9-4.3 4.1 1 5.8-5.2-2.7-5.2 2.7 1-5.8-4.3-4.1 5.9-.9z"/></svg>Oportunidades <b id="n-salvas">0</b></button>
    <a class="aba" id="aba-msg" href="/mensagens" title="Mensagens do Pregoeiro e disputas ao vivo (abre em janela separada)"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12a8 8 0 0 1-11.6 7.1L4 20l1-4.6A8 8 0 1 1 21 12z"/></svg>Mensagens do Pregoeiro <b class="nmsg" id="n-msg" hidden>0</b></a>
    <a class="aba" id="aba-alerta" href="/alertas" title="Escolha o que quer receber no e-mail do dia"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M6 8a6 6 0 0 1 12 0c0 7 3 9 3 9H3s3-2 3-9"/><path d="M10.3 21a1.94 1.94 0 0 0 3.4 0"/></svg>Alertas</a>
    <a class="aba" id="aba-docs" href="/documentos" title="Contrato social, certidões e atestados, com aviso de vencimento"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M3 7.5A2.5 2.5 0 0 1 5.5 5H9l2 2.2h7.5A2.5 2.5 0 0 1 21 9.7v7.8a2.5 2.5 0 0 1-2.5 2.5h-13A2.5 2.5 0 0 1 3 17.5z"/><path d="M8.5 13.5l2.2 2.2 4.8-4.8"/></svg>Documentos</a>
    <a class="aba" id="aba-gasto" href="/gastos" title="Quanto o governo comprou de cada produto"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round"><path d="M4 20h16"/><path d="M7 16v-5"/><path d="M12 16V6"/><path d="M17 16v-8"/></svg>Gastos<span class="so-pc">do governo</span></a>
    <a class="aba" id="aba-score" href="/score" target="_blank" rel="noopener" title="MiraScore: veja se um órgão costuma pagar em dia (abre em outra aba)"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" aria-hidden="true"><path d="M4 17a8 8 0 0 1 16 0"/><path d="M12 17l4-5"/><circle cx="12" cy="17" r="1.3" fill="currentColor"/></svg>MiraScore</a>
    <a class="aba" id="aba-robo" href="/robo" hidden title="MiraRobô: lances automáticos nas suas disputas"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><rect x="4" y="8" width="16" height="12" rx="3"/><path d="M12 4v4"/><circle cx="12" cy="3" r="1"/><circle cx="9" cy="14" r="1.3"/><circle cx="15" cy="14" r="1.3"/><path d="M2 13v3M22 13v3"/></svg>MiraRobô</a>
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
  const outros = Object.keys(c).filter((p) => !MEUS.includes(p)).sort((a, b) => c[b] - c[a]);
  const linha = (p, meu) => `<label class="opc${meu ? " meu" : ""}"><input type="checkbox" data-portal="${esc(p)}"${PREF.portais.includes(p) ? " checked" : ""}><span>${esc(p)}</span><span class="n">${c[p] || 0}</span></label>`;
  $("#f-portal").innerHTML =
    `<div class="sub">Portais <span class="sub-g">gratuitos</span></div>` + MEUS.filter((p) => CUSTO_PORTAL[p] !== "pago").map((p) => linha(p, true)).join("") +
    `<div class="sub sub-2">Portais <span class="sub-p">pagos</span></div>` + MEUS.filter((p) => CUSTO_PORTAL[p] === "pago").map((p) => linha(p, true)).join("") +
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
  const tn = $("#tentar"); if (tn) tn.onclick = () => { tn.disabled = true; tn.textContent = "Buscando…"; $("#f").requestSubmit(); };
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
  const hms = (ms) => { const s = Math.max(0, Math.floor(ms / 1000)); return [s / 3600, (s % 3600) / 60, s % 60].map((v) => String(Math.floor(v)).padStart(2, "0")).join(":"); };
  async function carregar() {
    const r = await pedirExtensao({pedido: "dados"});
    if (!r) {
      alvo.innerHTML = topo + `<section class="secao"><h3>Instale a extensão do NaMiraPregão</h3>
        <p class="txt">As mensagens do pregoeiro são lidas no seu navegador, enquanto a licitação está aberta no Compras.gov.br. Para isso, instale a extensão <b>NaMiraPregão – Mensagens do Pregoeiro</b> no Chrome e abra esta página de novo.</p></section>`;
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
    const chave = LIC.map((l) => l.id + ":" + l.itens.map((i) => i.n).join(",")).join("|");
    if (chave === montado && alvo.querySelector(".rb-tab, .rb-vazio")) return;
    montado = chave;
    alvo.innerHTML = topo + `
      <section class="secao"><div class="rb-ctl">
        <div class="rb-modo"><button type="button" data-modo="ensaio">✎ Ensaio</button><button type="button" data-modo="auto" class="auto">⚡ Automático</button></div>
        <label class="rb-int">Intervalo entre lances <input type="text" id="rb-int" inputmode="numeric"> s</label>
        <button type="button" class="rb-parar" id="rb-parar">⏸ Parar tudo</button>
        <span class="rb-st" id="rb-st"></span></div>
        <div class="rb-aviso" id="rb-aviso"></div></section>
      ${LIC.length ? LIC.map((l) => `<section class="secao"><div class="rb-cab"><h3 style="margin:0">${esc(l.titulo)} <small style="color:var(--muted);font-weight:500">${esc(l.orgao || "")}</small></h3><button type="button" class="rb-tira" data-id="${esc(l.id)}" data-visto="${l.visto}">✕ Remover</button></div>
        <div style="overflow:auto"><table class="rb-tab"><thead><tr><th>Item</th><th class="so-pc">Descrição</th><th>Melhor valor</th><th>Seu lance</th><th>Situação</th><th>Piso (R$)</th><th>Baixar (R$)</th><th class="mx" title="Número máximo de lances que o robô pode dar neste item">Máx. lances</th><th>Próximo lance</th><th>Robô</th></tr></thead><tbody>
        ${l.itens.map((i) => { const k = l.id + "|" + i.n, c = (ROBO.cfg || {})[k] || {}; return `<tr data-k="${k}"><td><b>${esc(i.n)}</b></td><td class="so-pc">${esc((i.descricao || "").slice(0, 40))}</td>
          <td class="mel"></td><td class="meu"></td><td class="sit"></td>
          <td><input type="text" class="piso" inputmode="decimal" placeholder="ex.: 4,50" value="${vbr(c.piso)}"></td>
          <td><input type="text" class="passo" inputmode="decimal" value="${vbr(c.passo || 0.01)}"></td>
          <td class="mx"><input type="text" class="max" inputmode="numeric" value="${c.max || 100}"></td>
          <td class="rb-prox"></td><td><label class="rb-sw"><input type="checkbox" class="lig"${c.ligado ? " checked" : ""}><span></span></label></td></tr>`; }).join("")}
        </tbody></table></div></section>`).join("") : `<section class="secao rb-vazio"><p class="txt">Nenhuma disputa em andamento. Abra a <b>sala de disputa</b> no Compras.gov.br (com a extensão instalada): os itens em que você participa aparecem aqui.</p></section>`}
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
      alvo.innerHTML = topo + `<section class="secao"><h3>Instale a extensão do NaMiraPregão (versão 0.16 ou mais nova)</h3><p class="txt">O robô funciona pela extensão, no seu Chrome, com a sala de disputa do Compras.gov.br aberta.</p></section>`;
      montado = ""; return;
    }
    ROBO = r.robo; ROBO.cfg = ROBO.cfg || {};
    const agora = Date.now();
    let ocultas = {}; try { ocultas = JSON.parse(localStorage.getItem("rb-ocultas") || "{}"); } catch (e) {}
    LIC = Object.values(d.compras || {}).filter((c) => c.disputa && Object.keys(c.disputa).length && agora - (c.visto || 0) < 2 * 86400e3 && !(ocultas[c.id] >= (c.visto || 0)))
      .sort((a, b) => (b.visto || 0) - (a.visto || 0)).map((c) => {
        const i = c.info || {};
        const itens = Object.keys(c.disputa).sort((a, b) => a - b).map((n) => Object.assign({n}, (c.itens || []).find((x) => String(x.n) === n) || {}, {disp: c.disputa[n]}));
        return {id: c.id, visto: c.visto || 0, titulo: i.numero ? `${MOD_CN[i.modalidade] || "Compra"} ${i.numero}/${i.ano}` : "Compra " + c.id, orgao: i.nomeUasg || "", itens};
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


LOGO_ENTRAR = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAVsAAACACAYAAAClQcq1AADUjUlEQVR42uy9d3wc1dU+/px7Z7apusm94oJlmgu9SKYHSCHJKoRmIAQSCBAg+aa+WW1IoaQRQhIg9K5N3oSW0C3Ri023KLbBuFdZddvMvef3x52ZnZUlAwkl/F7PB+Em7c7OzD33nOc853kIO45P60GcArU2NojGxjZFBPb/4dc/O3rsPuM2Hz4s3nPcyOjW+TG9ySJoYq1VrKJCvrp5p9t2O+mVE5ghiKB3XModx47joz+sHZfg0xdgMStJ4isZRWkw0m0aIFzzi8Omzhqz6ZBh0eyR1far+9ZEe0fG0Yti0QEAMBEsCdqcq3GXbqy6AgAymSQBmR1Xdcex4/g4Fu+OS/DffTBAmZakSCYBQRnFpX+hW37buPv02s7DaqPZI6qs7L4jK3MJoj6gWETRYQaBARLmNmsVqYjJVzdO/utuJ7+e3JHV7jh2HDsy2/feIFIpQvsswsYRpc2irpFRD0aatgkgzMGmQsiAWpc0UOOsOs4ASCYzmsiPa/8lAZZBmUxSJJEBNUGhKaO8fxH/uKJxzvgh3Z8bIqcdkZB9c0ZWZi3oLFTRgZOF0iCAIYgEEUy4ZTAEgbbmat1lncMvIwCZzI6NdsfxMa1VAEg3M0D8f/ti/PfndoRkRmDjCEJdIyND6kO/CAToO5MSAJqXZDidBn/cwZcZhExSwA+w/rHP+fGHTn1h7vB452dqIn2HV1i9s+sqsxJODm7RgavN9zKTIAKZO8r+b0BEYNYqmojJ1zZP+fuuJ7d/cUdWu+P4SI9USqC1UaBtvlv+9yzQniFkmtT/xcvyXxpsvQCLJPoH16vOgP3nzReO6a7aZbLSVeOVpKmQVWOLiNdU5t5sX37b6SkwE4iYOSWI0jrz270b9xiTSysn3+MgujFfxNtKx99dV4guf2ljdEU6/ehahGKPH3wzAJqaMvqjCrxBgE1mOBz8jjzhhOoLG5fvNyqePbrK6j20JtK3c20iCzg5OAUXiqHMWRIxONwb8+4ogYj8s2YBjR45VreunHrAl85re6alBbIpHNB3HDuOD+tItkg/mC5YMDH2wuZjx7gyWlMp1q58/h83bwmC7gAV6I5g+3GeS7JlmwB7zDFzE8vqvrl7zqndL6/jB+YpsbNLsXEsqys4UgMFG0wEilRjyNbWRRtvOXJPBhNAvDDVYM1Pt7mPXzP7zAOmrP0zch2AtAGWUNpCZy6CohvtyOv48h4df7YrH3122bqqZ0/7ySNL/UhFAHRLUnoZ73/8gKRSEM2zktQ/wKZSx9YdPH7tgSPivUdV2X3zayJ9k6tiWaCYR7GoWAOaWBCbZJUMOMAw/1FZNutvGAZFYBWriMvXtky5e9cTX/v8jqx2x/GRZrTptN71+O9PyVXt/+0s1xzj6MgoaI4JUp0V1Lu4xlnx6xdv/Mb9/xcDrvVfcYPamwkZUv6OeMhJZw9bae1/UE6M+NwzXHVQkSqnFCpGwOUoTNjRgNYMV2tAMxgKulc6oDwNkIYSWKlsXrl5R2k4krxgVE2QVgxDKWIPhYzv6ajYt6bWxLNLb5/R3lWoeHhVV/U9x5736LPURMrPRDOZpGgKMNQPEGCbkwRkNBF02mMA/OyHR49t2GnTISPiPZ+rtBfvPySWHZWw+oBiAYWi5rwDbbJXEkSQIG2CK3u7AHtZbPiPDJDgYB+VgqkjX6ve2Tr0YoPV7mAg7Dg+imWcEul0Ws85/dpj1+hJf+mRM4cWtAWGeR4FaEiPRYdmrVGHTjn+6ua305QOZ8E7MtuPK8gCSCb3ib9Y+a1DshjelKXaw1xr5KiiqIWjCKxdgOCCNIG1QSaDpheBmBRJS9bmFj259ebDD+if2T5xzR6n7zN6xTVurlNpkDRNejJBy8QoJjCTAKQgaUVtgOLY3FuBHqfypU6n8u9vbKn52/EXLFzynwRdgHDzbxtnTKvtOXRIrPeIKqtvv2HxvmERmYUu5OEoaGYYZAAQAHuYazi60vtANQyMwNAqlkjIVzdPumu3k9u/wKmUoHR6R1a74/gIMtpm3iP5i5nrKvd6aYust10tHJC2DJxFADGIhBZEGGZ3yNrOx77x5q1nXvV/KeBan1iQTZMC0th7QWrSOuxx0qM87KS8GDmtIIfCVQw4SoNybMIGCYAs9oMMlwcchgBBgkxKt+2hEaIjBD9kIjYJg3uSADPgarCbLTKhqGuoyxpeae0BWbHHmHjVD5bcusvDq3uHXEH0xINARr1X0GUvVt58ybwZM0e5xwyJZY+pFEv3GlaZTUjqAxcKcApQeZOhCgIMTYs4yFpNnKXgz+UBGGW/D2+hDLAk0JbcEHfp1iEmq53V/qFsrg0NKQuNjWjb3vcAaGvfxP/RQkqlRAMaRVv/1+3357r2TZz5VC1YpoZUq2x7P9f6w7iO7+ummnuK93tO6fkqWITtswggvTXx13R3ZJatHXIEkQ1IMMPLHQCCllqx3ooh2opMuWT6MWf87a3MVzYH0XhHZvvhPWBIQviZ7C5fTe3cGd3r3F7UnZCLjK8uahusHA1ihmZBQhhk0gMpgwgJCppAHHwIoUhG5ZDcc0903HTIgdtktlftcfq+Y1dc4+Q6FQNym0tAHJTjQWxj8zfMWoPAkiDteAKdhaHYlKtduDo7/NcHn952H8BghmhuBvpjun6Dru0v+1x30M5rTsWWtVBKwdVQTIZBIMh7dw4CdL/LFj4hDt0yHvSGmoebVSwRl0u2TP7HLie1H/vJYbX/NxbSx7RW//uuo2kV8LEX/rHu6c5dl26kGVVgBZAkAnsFKAVZj3k0taqys3JU7olT3rhhwY1oSFloS7s7MtsP40i2SIPJQs079ZdTNorZF67hulP7IhPiRReA0opYEQkSgABkKYyS4FLrx89omcp3iiBtFQMGExJCgHjgx9XPIsl/H/ayXi+LFEIQAMXMKpvTcV4tptVumT+6omv+W7fVP7K0c+gviB5/FAC4JSmpjL2QZmbQbb+O/r+lKyt2mlYdO8hx+lwiYZms2nyX8LEMDgdRCmXwpSBLXuwaaNWVNiWwFKCOQq1a2jHsMvoQ1zuzpjkn/+F8GrHLdEcxS2bSEABrU0JAgJi0jESEu6V9ySs30hUfuBniNVp2PvKH+1jjZh8r4jU2lBbsuq6wLEsTCNAgFiyEjsruZU8vvuncm/yf++9NaA1LZnYyNRVDd7nAtYcaOEyGHmPWYJiWBBHrSDQuROebTyy69uu3fCRNJWYiIt7ttKu/S1XTpjpOUYOIBAi631MmtLnHUnWC1zx/0cv3/XYNGlMSSLtvb9Ij3ERVNSuCIFmeDDHA5n9gZjCItUwwIkN2BYCGxka0taV3wAj/8cPVDEKa1AHHHz1kVfS0C5Zh4rl91uRqx2XAUcornSUHwcRkcqVcM5TQlehMoXKZAdbmezQPchqKTTDYthQnkBe7OQjoZW/DXp5s/pMgQiGbVzZW0bSa2CFDo52HtN+6221PLR/2U2rKvEkE/OQnEOk0tP8WJ3ynbfP5X0se+83D5D+n1by7d76vV5EQ0u9oMQ8UaAHy3jvofHkDCu+N12ptx2Ny3Zba+44974mnPqSs1qTXi+dZXZEfpzY5u1UrpQEikA9+U2l6BHmNmkQFZp70x9dfT9PDyWSLfN+lfmujANLaqZp49NaaQ/5fX0GbfdTislpMs0ZESoxNuPsQcBOjGcB/8aJtyggAarM7vL5ozf5mr6oGEUErLk3e+NeSzSYryMJQ5E4+/Pxf//PBZmxFswnYH1oSRNA7Nf16n7VyzqW9hbEwWam/0ftcbX8jUAAxEmodRN/i6wGswYwxhDaApGKBUhUW1F9cYs2YVMaEcUEaxO7/77PZjyfYJlskiBQAnnrKdce/ztMu6rOnT8k7BBSKCkSCyA+yHMpYaWB8I4TTlreJ/JDMYDL3e9uMDz5bqvQaPqAKL6h54ZSJA+giyKkZ/Ut3ySDks3lViTViWG3n8TUzu45+8to9L9r/a8/9Jp0m7WW5igjc0pKUTU2ZjmEjjzj2+D30I5MrV8zMZXNKQEj4781cBigbOEBsCxkQAQPEzTC4IAHqyNfqtzvrLia8/qEzEByKd/TmVYIZmpgFC+qHfzBAQil7rG1HJl9+zjnnzLliPdwPWgoXZYXuzbpunwMXrKzQduLtR1IVGLIoK7o+TYvOsWLF3iLcPhYKUNLfXEvXkEoRTpGyY9PiK7as+SKI/oKGhRaADy1IEYhzkb+e2yXH66KiIjRbfnYRPGYk/HsKkMWSbaqIJMw5vLmWAWBarbt+fdfWDiHHDGGtwaEyK/zoetm7iKhOErlVT8LHpP8PHOIjwZYaFlrINKn9jjt7zNhT721Zb+13a4e185S8Qy7BZZCQAfjq7YICJqP0J6CCO81hYhMFGKuppv1sDwGOO+CHJLKCZpNP+PcDLspbbUEPrl+M25ZORiAiqYkol+1TdXJlzd5j3v3VG7ftfv8Nlx65EzVlFLckJQPU1JRRLS2QP/7FA+ta3xn7+dV9Y9fGI5ZUSmt/v6fgw4fYsuThtBT6/WCxisgPxMqOx8W63tr7P/ettid0Cv8Ga2LwY/FigFlLgrIAbYHYIijzK7FFApYgWAIqWigq7qmYVX9/z9xzkGlSaGHxwR4kFdW6aEE5FrGyCNoisAVmC6wsgmt+1Y78VK065QoGWyBlAWw+E7EFAUsIskjCgiALgixi186qBPow/OxkEhKNjR8SjMCETJOac+y3R+esumNcJgF2ogRYRGzOS8AiYe6rEDD3VpIlBJWStMZmjWSLzPz2wg6rsOZeW7qklXJZ6wEAZ4ZmpSyLkMi/s6q+cPvDAAiZJr0j2H7gIyUABtrmuzsvuOroZRUnPr0ptk+yl2sVs9IkYDFZBEGAEB4dhPoFSe7XD2Ava0Xw5X8/+wHGD76DNY2IiXgwiIGD9zUZbQk+8P7WK925X0Dn4AIKIukqYje7Sc0Y+s7hR+y0/OmFVx1wHDVllPBielMTFLck5Wnfe3jpY8tHH7s2P35jPGoJzcyBVkz40aTBkkAepHdiPoElQFsLQ/XyrcN/YRgIyQ+9CRoqQMw98R4jLsvLCSAW3U5c9UWnpff+6iXT0ASNVOp9P3NaMzOVUqLgaaDwlWDoT5vMQ8CaEUF15W+WmkLPG5tqzXGhC9Hxe7xGv9wfadJItvznm0uqVQLAlsq5Xy/Gp1RphkskzNokCRKWyYmEBAtpqiwyb6uYURR+7GgG6pcwmGmYuypV0fdqh2UJmyEcZmazwMyXZu0yKQyxN4sqWvv9TOaZnBlkwo7M9oPdPBZAWjOIJi3435+vtw64d5OYPqFYcBSBpBddvXVD5c0tKi2g8kVN3uLyAYOBMjsf3RUA0YCfx3WEYj9zLguw5cFqwCXL/vlSP1y13/eY2lbm+nrUKHv5iD3HvH37izfNvpLrkxGP0kt+tnvC9x9/7vHVY7+4RY3eYEkBDs4oHOC3DewDAwcoAzGteFys6au99/PnPvGk5g83q/VyW5Nkk/Czey9QiBKGLgwEwiRJKY1ua1pifWTGlQRitDe/78jIzC7CBAxC6f18VsqnUU5H6mABcAiPL7FiKFgjRAIQQhfi45GrmHnuh1Z9phtVQ/KsypwYdmZOWQArwSCz5gSV1qRf+3sxU7Petm+QTmtQM7185w9WVHc/8YXhesm6yqhrk5DEQhALSZqIYhFYI+VqOTT70vdevfbrt/1fG2r4cIJtskUiTbrhq18dPvbk++7bGN3rh516uIZyNJmt0UvUuCxAliCBcOZa+rPXJSo1yULAu7fzM5iZtNBgVoSBm0AktdaAYm2GBph9RIHKFzFKizj4p9Lwg4GuBlrcxF7PgiGJZK7IHCmu1XuMeOesN3/8ZuuvfnTgeC9RoeYlGWaGPO6CJ57c4Ax5xo5FCH73zoMLgs9eluXTNu9ZFoaZIAhiS65WL91ac/FHF4PmgqQMJfn9MXeAtQZphmACtJZ9edftis84bNoJ15yODCk0pKz3F2zJDUMk5AUDAsFkYAJEAkJ8ylad8jNbKr+fAduGQ70FAmstswVwloYfNfuLF05Epkl9kAphm6MhJQHidbHdjs5HJ45RWisCi2Bdek2tIDHVqoRk+duB7r/W0hrJFvnOXRc9PmHrXXsN633s93Xq1VW16p1iVfFtZ4R+o6su//xddX1PH7jk2hMvRYrF/zVBmv+8QZZaaCE9393jlJ9Oe0Mc8I8OWV/vFLVr8CjpBUwdomtRsDMG2WxZ+59Cf1fiJBAYGorBQoOkT+CT5j+yZSQKK1esHeRjxmQiIqVLkomhzMSvNpEaJhcLkjRDfPUbaOHAW2pilLq0JTaBh0FoQBKR0qxslRdS6AkxS0QBoLW1QabTbW46TVh805zfTU6s/FwhnzcbEpWyHJMxMgZMwH3erbcwRFBSs4omYnLdliH/+uI5Tz/NqY+OV+sj6sTePiFCG5KH1Wli7zpqACx7nBodi+x08Z7Js+59vqV5gylFtk/T0sxaSAFoUdp2QkwV8vIFrT+MKpQJqX5Z90dFI2NNZX0JlCpp0ijREdmTGgKRUsrNx6bEuyrnfgPAD4DG97x+gx6NzRptaeTEmLNyNIzByoOCPKZOcN98zQ3h3VNvfZAIQSGhw9sEnkunVwNXnHfWWQ0/emRN4/BsoU9Oqy32PnrH7zcEVfBHrYvATGhuJqTT/56CX//N7N99nQ8t2DaYQDvrhF/suRYN/+iQM8a4ruOSIBNoiQEWCD05Hv4aLpvCHa5SlkTab4hqZiLNIEBEJAkhLXZgoRciv9mNoLgVKv9OzLU3JYprF4evRiMaNdCGdT324mUbRz0sdaIWpEbFpDuiOlqMVkSLABzAcVB0NIOgGUQeQBWCTcNZJAXYLocG2vzFzwQI1m6sutJa1jX++buWjvnSd9IPrtpnzFx7/pltzoLzPl/73b3f/kv90He/5GQ3M0OIQBaRwmBkiYJGPvTh09K4X2JEBEmatuRr9bKttRcD7GG1H40GAnGpKuAQvBJQwHxKGwjEAkxMGlDd0enD1hUOugJESSRbxHudnhCUI/LbpwadNZ/dC75sAta/neKlUsIErUaNNGmk+y0mZkJjq0Rjq+4feJPJFrmxfsR2C4g2bPtzJcyW+1UvpYKPQ5BZMKrNJPociRiGnXzM3LkX3Zuen8W/M+jgVaG7nXb57JU8Yn/HUSBiwT41kgFm4VUN3v0NIfHv8WbUgEaxKTnL6kuMEH+8srEPRL0AsAqEqee8FQWWYXZ7xs0Mcj8a0Ljd27mdacGSkFULdFBqfhBopfznt71vSZZABl5Djz/Iebe1b2LrPwq0bfPdWQuuaNwg5/19qzWtVrlFRUJYZpGFp73g869Cg1AMLhFYywjQ3hOnNUkmYUvbIhnlbkScTVttt/tFS3c9K3jjCwnd9ca4wgOrHs083LV1gBrb1wH48gXPPAngMIDF8d88oeYz09fVjYj2ThueyO9WGXH3qbALc4fE82MqIr0ShSycgqs1kQmEpQgXariVdd+CbUIzsRBa21VDrfbNY+75w70TF/zptvu2vtZSH9mlaXHxil8cMv0zO71+x04162bne3oUiCQFG08IFKBtBzfKmTQUPPxeUFB2PCbXbxn6r2PPffpxTqUENaU/uhLNvx6aQcIbaPA5wMGe6W+swSZkZR2h4lWzvjzzpD99/vWbm+56L8yOgTx5pUUQdHxeL2uDDXPQt/lgQbZ9FiHdpPzs8IQTTqjeOuozQ9asXkWx2loMxxbnn0RrGHDRBl86MFhk/8l4sMu61PHbBo4xFQOXUSEZMDMFqhifMuaNGWd+FYvPuBYNC+U2mrHvdRjBfe7mMWcVYxMlF+EaRkSJCcNE5T0UP2fyNjjNgyal3JYOnc+N5Xdz2RXTCwCwbLCfTqd127+TrfvPkX9PCDju3J+P5CFT4rlVL2y5+7rLet77578S/DwRcNSZPxu7GcNs5PMYNtzm7/76W2vmZzxYCwSkflIaoHmf5239R4H2tCvnr6c9795Kkyq1U9BEUvqxqRQ8KIAJuFSwoT+Xj/zuK6DARMK2RQy9iLvrtlS4nfcneP1d4/OvPvnIHZetDW9XbwQfXg8qTOxDvYJI3/YnbL0N2ArgTQD3AsD55yeHfmbX9XuOjPQcXRPpO6ou3rVTXHbDyeahGIoMKkgDF9Tmr5VmtiWzjo2SL24cc8WcExd/GyBtAm17seW3B+2777i37xwXXzM+111UJDxBHMY2wxrBoEW/DLo82FNQUgto6iwO1Su6hl1M4A9NA2Hw+t5rWvr0OwrFjKBQKXW1uLRyqYfqOG5N+V1DMvlIW30y609VDZxqsF/Tlt6LvUEslAK++qALM22ekb2/8r1JW2Kzv9BHVUc8wJFdra7KkU58CsghepeL+XGnP7IkQV1PDaE1Nz9zddMLfkabyTSpA775l6SqmjzRdRwm1iR94NgbYuRct+use/n+xf/7yzdSSIl0eDGyprJ45WG0wZAj+8kJleHzAFOehqAQGX+uAK7VrY3qgzUImdAm3ANO/fmIpag7tuAKJijJJAyMwANDyMT+TNAgD6R32g1fTQ13h81YUIgMJ61drzoBbAjAdRi2DUGaChvefHvRzef/I1j93uTf3OMv3tUevfuRjgslSQkIASkEWDkumEgIoty6Je++ePv/+wcABYCQYkKaVHIfxF+bdcvnet2Kw/M6NuvRzsi0eDFeY2c7LgHwo4bUQqtsI/DP2/v5FkD+9JRrjshZY47Oqsi8xU5kF02RKEvilT3MJ3xt4dKpMvtyhbux5aXrTr2L0mk994yr7MVXn+nsc8olc/SQWYfkHdYEFhKAsCy2hfn8WhW4b+3rb1r/3i4y351x4q/2W495/+igSZWsipoghQmgoeGDYKKoH1fWH4cNshUFVlqDBQnLlgm9EYnC2hcr9fqrJ0WW/P3R6365AV50DEq7uk2M+iXs2W1gexgQhScHGWhuBjXPSlLrko3U2NymiTIdvwUeAPDA57572o++NfW1I8ckek8dEes8tK6yy1a5PuOIQEL6fEGEuLFaax2zSfTKsfTq+rHf3/+0Zy9hJoHFc22at7j4rz8d+PnZo1bdNNJaVZ3Lu0oKkhw80BT0RIj6w9YUkkYITb2VPfCs7ERcrtlS8+Ax33riMTMtlvloGw/kzwFpLwsKjVMThzJv774LYZ4FZuEquD0Vu05apT+fRpouBAYn6WsSpZikdXCRzOyK9uT73s9UXXkGNPuLF07cFJ/3o+XRCV8tRCdUFjgKpQGlNWAHHdMK25J7xYSzV49ee079GXdfPSfb8t1bbvlK39y5c+13uiouyUfrJzuFPKT075PfCNaojBFsu8sC8EZrqrF8jFiFtmkdrmgEtMenLs3nhOkYWhSV1r3WqF2nf/XXDW8QHvtAHf2GVok2dtfrCSfkE5OGqQJc8jjoQAjCCPWxA60NDlVd/VsBJmBxt5WYtJWn/WprbgyYdPBCgshMd7qAjEhUSje31157jXruuee6ASa0tgogrTc4lQ2OmnlpzgGE0GaOWchghF6SjYpI3jn4s58d/+g992xAionSpKee+MfjnrRn/CRnjZuZs6rhMsF1HI5qokr9TqWBdLYpbwzmnSae/qXfNH27Ysb38tEJcwpyJIos4CoVUtsDZMSqj0quj9ubvzrlzAef2tN587znrz5zEVIpseWdscleOef7vQUX/qAzOWzALlawpYBFvcutfyddn/WVn85cJ/f9R6eYUs2qoElIAZZlNwwUboZ5IDsjNJXFXkKnmbXQMhqVFe46JJzVD1c4b//hL2u+ed/8Nrhvh7GSlqSPxYQWZ9pvbggzqTlgOk+cAjV76VIaJU1ZpMOeXwA1XddztwE7M3dfdfCcyYXN3xoZ7/zqiMqtMTfbo5UmEEF4BFAjzh2z5WZnXO6V9WNOP+TrT97GCxssZNqYmhY7bdfv941ZNSuuGCrWWrmCVlKQhAZIc3CdBhrVBRGzmZAXPlkifPP9iTcBiK2FoXpp94ifAa9/LN5iDF1WZhKXsjNwCbsuoY+m2WIEcrTscSydiM/49ryTfnXLovTBLw7WMFFukeG6QUDioCnnYVEereR9hdokS2RI7XTilSevwpTf9MVnDiuoCHRBuCBFEEQQnkWmyT7hOlr3EHEfxshcdNQ3nxbxffc+bvyRpy39ZccPZG28o4ddcEwHrJ4SLcItKNeqYDNl1dbav54UpekOCsm+e03FEt2q1EQmn0YDpfPRUVavNe5sgNqAlvd/49padSrVYF2zYsSpfToOwBF+YcEcokb247/4lVTZhWa9zXNWEBG3K09uF9sMYvJ2wlCVy0wuSHNVt1TV2/x8EfFiT066OR0zE4OCTPHtzTFTkUhYw5yKibslQPcimSZ67oQ7rtpatccZXXooHKWVSb41ICwtLFiChBoQRkqn9Yz9ZlTlJzdfvzEy7UtZORrFIjTI1Z7BlAhmSBlQjsNZJTiLochFR+yn7aGPTf3qb76yLH3BPdlT7ip2FaJu1o2Y89alSoyhtSVI1Ighve8/2KZSAumvqNmnpcasRcO9XWLGCK1dRcKSAIEFl3ZEb8vmAShLFNoyNZMiacsqKyurnSVP1BaXXvT6TWc+qAHMBwHJOyUySR04N1DoXFobhfEkg9lC09tdc0zev6dNXBBAkjKZwPCRgUwgEO5Z1WiiR18AcNrffn/45TPrtvxofMWGZCXWoVhQLkhYSmsVT9hybWHShsXrxn7lc2e3tr3WUh+RB7cVNROev2nOz3cZ/s4Prfw65Itg4QVa7of7lv+eoDWzJZisRIVU+Rxcl5lCgcDHRglQdiIh124acvexZz32uKeB8NHTabxQ4Yv1+GVvgCiQv6GKslVLTPA4W7rbmixj9vo/pFJ8YLp94A1CEjOxC7D58F6wDiT74FNJJJX23e0E2vHJKy/ojO/76y49Aq5DLgmWRGyZgCZCkI63zIil0EYPYGsWTj5Sv0ehiu9/8PPjT7PX1FTCFRYRBbQVJh1qZrKltJaDYXdE7Ekza48eXtp8y2B8GKgkqGwIsuBKLtqjP9NwzuXj2q74yur3JcDjYc53vPHbA/oqR+/mOq42F1Z4ME+I/cKlYaEw/EdBQ1SAtdh2ol4rIigLXGQS0mgmBZ9NgYhZSklSaGmQvH6bq9KSoC2hFZjYYiII9ssAZhIWSUuwtoYRmPFE8sY7+ir2+XJvMeoyu4KEkCx8+qZksgRZdkRvk9Gm07q+4ahRm8d+7Z6+yj3n9RWFS4oFBAmAhacLaeKXCAgjRN4Gn82zu0aOjw+r3v+vs0781fytyokyyIJ2IAQsSECT8M5daGlBCGJ6n8GWCe2gM85I2/cU9rptS2TnKcotKBJS+l0KChYBBQ0SQgn4YS+7NddNMZPQdkTKWmf55tri2z9efu1xV63xYYKmjECmSZeVR4GJ3MGuebDMw0UADj3xsIpuefCI3No19MpDf3hnm33irIbKmZMxqUtVdTc/MWYz0dXZcKeeWyCBJNA/8KYgMAtETQ++DKDpob8c+KXpNbHLJlRunFzo7dbxeFy+2zf+rUdXjfryaRe2vvrWP6dGpx/VXpjYsCB23xkvXT1r2LsnudnNylUkBBlOBYQHG/ildyhjJUFgrVUsZsn1+VHZ9RtHXDMisuX4sYk1I3IFpQWR0F4zyjzEWnTkavTrHUMu/VhdGIhCmaYPO3JIqMxvfHJ/6WE/M5a5Iqnu+C773bLs6rORoSv8gFgGIyjSJcppeIKvJCZE5KUgAJAaIOB6inPjj7v2/L7a/X+91a1RABNJsoIMjsnU9mQSNg415cx9YpAgO1eA2iSn7/Hkusr7e/QQv6lEYQyTA2KaxCC0b7gANJmFzLp/VRMa0oFbirpBECHSILdQOb1yfe/aMwD+yfuigdUnmQDOxiefl7NHAUXWRCyYyPv8CBge5A2n0LbWdiFO+kCHXX6rWYOhYYbNRACzgiQLKXnbzZXYg+HNWyldYgARE5QLsi17/sw3ul87qeXiruqDvtyTIwdC2+zrN5jhJm+TEPAQuxAdDNhteW/FBtF4d0/lnvNyOeVAkB0gYKFqwmfnMdioD3qzKAJsuQWtN8uJETfGD5C0ewu5HAhCsp+I+Bs4GXUCKaR+f8G2oVUiM9+9/+TMrzoTcxrcgnIBaXk8Jy/T2lZQhtFPytRY2mgmQZUyK4cUXn9gfPbRs5+681fLA5NHI16jyugY9UnPojytBYDZJ1+0U4c1cZ+8HnqAo6O7Pg97jLBqxlTWvfU48IfDAsNHTwxmv537vjBn3NYbi4W+nsMnJTY4x++8vLsYX7QxX9H22IrhL1HTP7b4QYpbIJuXgNNpaPL0aTkFgWaA6PG//eAHyceS9ct+Pqm66+ureqJP/O2Nnb/6/fTfV5tAu6yQSh1bd/yM52+bPnT1IU5vt6uYLJ+SGNCViMqmcYOBCq3daEXUWpsfv/HFTWNPOOastof/9vsD7z5grLh7mL2youhoTd6UnNJaJRIRuXZr9QPJ8554ilMQ1JT5eEjiIVDPTIr1wxYD1QvNBCE4HIgCdTYlthZiSkSn/WzvBb+859kb8e42GZrPE6aQIxyH8EUikJRQxUIvbw/2OvHPn91YsddvuvRwF6QkhFnVJQaiLvXh/E2DOSSdLAANCAhZdKN6I0+tA7sgVmCSAdBZwiDMoIUXzwfhGZnqj8BgLYKVTozw9JbZltlc49LGo0RvQWKrGn7KYSdeeMlD6cbt08BSKYE06Xlf+cX05TTyGNNugmXkMEvdsNL5o0wUh0L7AG2XaOeU9Y5LJIvSYBKVDSb151VbmlDOzGAPnwc0oIFcUeZubj/03A5ryvd6C1IRKZshQwC4Lm1Y7F9D7zBJnOr52l9v7qvYZ89cXjsUkbYJolxOS/W47iAv+msq3RsTTIVWijutiZWsdCWbRIp8aqLPKCH2mZ30PqhfXkNs6kl/SW6I7vbtnGO5JFzL3+ZK/Dwfp6CgOVa+/gy+KS1L1uiVamjhrR8uv/H4S1cF7AZykekXZD06BwGYd9Kvpm+xpnyxWwz9/FKu3sO1h8eKiENrAa0dQESg5cYK4ZGvAaB1yUYCgKq4qhge2Sgc3VNjx6wa2PZ0iNhnevOx/9l9+Lq1p9y++2Pr+mJ33fv6mEep6e8bBwy66UCvdtMvgTPuuPzQ6+5ZZrXfesXfu9+63ATaay49YLdDJrxy++SatfX5npxLRFaJ2kVl3WeGgQmD7Im1G6mMW2/3jnvz+dWTvnzctx96jV+rj9Aujz/6rysP/Mqe4/hvtZFVEccxkIJNoK3OULVi69BffNS82vAxdy5AizHwqCwxBAOewi2RlKRdxYBXUnIJZwWBWGn0RHaqXqe3/JFAR3F7S9lK1sYkqJQheJNjwZgLEYQQgNZFAEB7hsqqsfpmnptM1qyxpvxpK49krV3h22WCfQzZLxn97cAAbX68ZQESmgVBGFCZpGAjNkum8yoRkMK9tzWbK78H516HmBs6yNTZ47ERazNyQ94S59BgELFQSim3ctr4Nbm1XwDoVn+4aMA38yQrN1gTz+izxlistUvEFkMGWrPkSZWadSxCqnfh4SOUMPIBMNsAKgobqgQdBvJRW2wP6OKyhjoF8x6+0lsvD4uuyNX+Tx/HAV2Q3H8gKtB6NtW2T4WZuALWu5mm/IwFfzlhU3TXY3uz7EDAZhZexa3K9UhK8qfKyyj9hMig+15Q00p7lquCNOsS/FLSK/GQifeCEVIpgXRSzz0pNWGFnPHnXh6uAUdwmD8bfEwRmgzjMklEb3NzLUtYQ92la0cVFp/0yi3nPmr0FJpR9pCEOG8LFiD2BN/2uT579Mlv0ZCDi9Gx8byywUoBmpVZtQ4IikFKDrbnChArSNaAKhZZoJhnQo6jDDkmIsagInbcpKqK46ZWrdtwyq27//3FTXVXUtNDr5mgWxIEpyZjhWOS0YefAQBeNNemeYsLf7ti/8P2G7Pm1lGR1SOyPY4Sgizf+TbMpSX0U1MUBAntWtW11pubx7TevnjMCenLHlrLLUlJu2SKnGqw6Oy2+x68+oBT543GrTX2KlaKlV2ZsNZuGnrfZ8996vGPhYHgHZ7qV2ioIdS6Nrs5AxZV0sYtce7cukVMmGoyKfLbHKWHWbAsFIXbG5n+maknXHHs0lub/o5ki8RGr6yM2IqEX+Fb5c2kQGaRASG2fY6TGYF0Wm096cbzspW7jHUL5JKAZbKNUp0oAKMFAAZrKGkJaQtIm4tgCDjahqM1NLQChAwiCnkDjEEi4WWpxF5yxQC7Aydxrqb+AaJUCZpmouQsV0X63F632nbYDq63iS0SRIQcVXIPDz2dgFsZg6mBGbrXfp87reotOexER1sAu5LDZb2HrUdlFnEb3JWPEZNtCmb2NgNmT1/Zyx5J8aAQE4nS+QY8shAPe5CNSAiPf+xvrF6kZZJeQajgUIVwHM2eNEeIi1iadAOVGvPCq47ezTY6c485JrGaxvy8W9UySHsQqPDWqCg1Ikl5p0uI2ra0yIWEgosIisqCcl3tlQLkockhfnSwaW8zCLL9YNs+iwik18u7r+yOTB/KylFGgzZ8wcrGXkKiMT7uYx5iOyKs4cWXXhuTbfvC4jt/vtxMn5Fb9lAkTZqfSiJyY+LGBffSpPPy1thZeWsYlOsCeaWIXTIIKGSpYysVCYsI1oCDm67WUhiFTfLGY6C9K5UvMpOT1cRZjI3RyHGxzm/UxbsXtN+x1w2PLx36a2rKLB+ARsYtLUmZHLGRaF6b89A1+x+/+7B3rx0u18Zyea2EME+HDgnvlgSUjduYyRyILcFaVIyyXts0+tbPXN749dXP/Da3MNVgUVPGNYMZbe7ChQ3W/Plttz967b5D9xyp/lDJq1Vnfoh6u3OE55j7McqxzAWwWARyldsAXUxMtiDOb95Q13PHiU718U9upalRDeVxiETID1iASIkePURHI1MvTyaTD2Xqk9m5QxaLxW1APBrXeTsKaAugkgAKBxJgBM0MYdsVBIDrkxw0QTJN6oDkD0YstcZ9O1u0mKCkKXkMjiw8hoRH1AETqeq4KysLyzfKvk2PSHZfVsq1WFbvW4jUHtIXnRzLOaRM50UiNLQcLKyAJOGdpeJBwE2hKVgnXpnq087NlCzBpjwq+577pYzvev5WTKrSgZuIn4FC5gta99ljGmaf/sd9XkjTswPSwFKtEml211XtlywmdhrJSirSUjKVlMUImoW0qZpXLxsSi67pUVMblCJFrL3vC81gkO8KKHlgzNY/P4EyCWkyWhnscVm0UrQt+0T74QuayEORfNwTgBYlcBclXJkNsKo5MJfQAFmuZgJ7BQkypDpPuOb4fGLniW5RKyJIaA540f0qcrYlaAg2odLd8CwKXY9YltVTVDxOxYcfko2N3blbVcJ1FYOIvJHqECOnNDFr+CMaSitpvRdVZsrJ1568MVJ/jKNYEXG/KxxKl6m8Z+nfJGaoaETIIbnFT0/S93zh6Tv/vNEfiujfxEAGaucFfzn6T2Laz3qtiXvkUQWtHEVu3ss/jFMCeNvRQdNSoEGEaJS5IBrQwhME9InjgoiYJEAouMzU16OHi9543dDubw6p7zpuj+v2vuSlN90/n3Hx4u5yGVzTTHvq+r2+PXPYit9WqbUoOtCWFJL96pcIHKJ4BWWjBlxibZGmghwpX1sz/tK9Fiz6HuFF+L5pIW1zzJ/f5vLCBovmt13ZdvWcxEHTrEvXrond/7lvPfbEx8ZAKLvtqsSKYJMpBg0yBqAU4BSHv/K3P7848aT9f1qIj/llbzFuxrhDcm9mMEIIB6z6EruOf1Edm0aaLuw655+2YUh59Tl5ZV5/7IKVcTmQsrzr7/Fa19hTT85GJg5xi0UXUliBnoI/90/wFjXUsFifrMm+eONOubYfPHDr79aFX+6gb/525irV+fOuWP2xnYW4AmQo4SgtrvJa7n1x6Lx9SpTWjjDROBKJCefdJY9UjB86JVcx9cS+glKANgHCt5kh0r1ynLWub9g3ATwDJLd9j+ZGlUpDXGuP+laeKz1ucklXggUDECoeUVZ13+prin1DpwhBDa6j2N9MSpV9qfG5fcy2nFNfqsy97JPEYL2AYLEQa+++hzDY4LqKMPTBgNCWBWkLLSQckNBgDSsRqUAE+QpTpCcj164Y/a2cSjCxCgTRKTTF6p9k1BI0Est6KnteOnnJLWf/I/xprzoD9h+Kt58aFZN+tdmeVOUqZoYMFDsYymtpcAiKUNBEwhoEUCIQ9CFnf3/YS33TLu3laiYuihLnrd+UyQDwvyHgkxuLCGtIdtHDu6z73RceeuihPh8D7h/UD0ieOuKdxBcuWWtNPbVXjIZ2iwooEBHJUvd9MDNv9ijfA08iSRYqVHmWbxW+i63JuQhM0lHMurtDD0NH7ajp0y7uLtYNJ8J3uSUpsSTDRuCF6flb97ps16ErvyPz67WjiIQgEQ60VDZRUcK/XM06apHowWi8sm7UBfO//vxvmSEyGdD8pjZ3wYKGUURt68uu6Pw21zOQvOz+P+7vdBf4WQIDzfgEDpN1MJdcMkJhhhgCGmRNbzhm+M/yJ112Lu45MReZXa80NCBECdeSgBH2E33KUj2J6efOWfCr21644ujFhvuvQj5YItxJMfmkhzGy7yOY9k6huVFxGlTHw4/LqzgLUlRy3/AyMwgP1WM9JFqQw/oW/fmNa7/8zWX+M7mxldAIoL2RH/sTvS6AL0457W83uNF5C3rcqDK1fH8pVg7WhAYD2h14kJgEk99EJlEakQ2uoGBBFkTVqJpRvOUPve7GE/t0DXmje977CDBYFh1wPjbmS/uedtFPnr6OypuMxi1Ft5zw+/17qW52sehqIpLsDUSa/FCyEJZVkX+rMGP9n695fXzzFYJD2iVMgwGr2+a1NkJKCqH/iZKfHnkVgXLdAZwcRMA184sCgRJOzGRocsTsAwwsLKJqmZWx3Nsr4pR9Ot+z6RkrYvWCiO1eGbN6l7UDQMtrs2f3VQ3f1S0WGQKStd/I0iCSJrCzZimJh+u3+8ZH3jzy8VvOfsp/Fhoagbb2Rj7zargAXb3rF1NvYMSRD28QUySzBnv0ImIBFjrEoPG3BR4ks22CAEi90Zu5qDc+fSQXHUUkpJkConDhP+hiZIaKRIQ1PLd40ZytP/3i3Q893YdkMlzmEJIskCE19eQrD39d7vbnHnvG5GJBa1AeJIT0O93E/YCLbRoz3sPDAzsBuCDBIdWxcrpSqMlXanKQJIZdOZTeXGk9sL6zeDkzqLV1I81PQ51zzgnV39hnt+tnDlvzRTfboRQL4wXs+5WF8TiBAE33GguqMh6Ra/Iju1/bNOaMI89+9k5/CKKpCeqZa3b7QV1VxzmHzdzniJO+/8yrOgXhsyKI0ppTEHTWk78L3iGNT0TlXiMkes0lblBJA1XY8diwyqYMNs/4yrJvFSJjFnbSKE1CQ5MsBU8TsEhpja7oBCvq7vzHM86Yc8DVVy9ypXWnVwWGpQdD986DEgL93xSA9hYBIjXnxNTUohiyu6NAwrNU1EwIiPamRNXRiKCqXPubuz795fPeSLIEmhBQ0NpKlZeuT/IJ7XTGDfTAfnlrj6lFpXWJk6m8Bo5PdQs2gsFXiBDBcA+X0cTMU+JqIJGonfrc9V+7Z9SCB96W0T2mKBcagoU/Lk1MxESuE59csaF31SmG+LYNDYx7rbFn5KPjgKLSbKK010cQILCKWUomsuvvu+++J7ZOOt2pQFR6ATI0is39Klm9LQzgOAAiZka11FgrNSrKY3TtdjN+j1McQHGB1hvD32jZFppG8Mremvxb36t/+5KbMm3tvYO9ZF9k9BEFu06wgguGKJNUBYPZASutqyI5WdHzSurxq854qj75WqQ9Q0UAaCuNoNHUc/4ZffWKox6beeqUdL5i9M86CjFFgiSHJkIHkh3dNjilWCADPfO4i2d104SvFRxokMk//MXEYQZOv5l+YgJprS1pyRHOa29PoIc/f/fdT/UgpQUyfhOHzUxyhtSkk2/6zkax77865MzJRUe7JJQgQSUlLJR0bn08x4ebAvcFDlCzAS+0JViQCI1Y9OMLlpScAWOfpJWMD5cvbZp40zE3HfL5k77/3OrFV8+15s9vc3/9w4PHnrP/C/fXD3vni8XeDldrkgQms7t5NBG/487lXWkB7cYqK+XKwpRlT6+ecsiRZz97Jy+aa6OxTVET1LPX7/GbWSPW/GJy1dLRs0f3/mwgkgylobklKbfDoPnIIVtz30tyERQWmTaKPJBSROMjhloA8Nad57fWum/flIgJyWS5Zd3mEo9W5guseuO77PVo/uyzAGIq5mzt5AFVACnXyDdqZWCAEEUpiMFpABuXEABk9bi9lD3cBpHSgRCxv1i9vEgIXSFzFCuuvTzTjiLqW6n0jIaOTJNCa6tIZ1CsdNdeVCn6TC9Ma1PuergtMwXd+O3eHhKmJmD/nBiCtUdBY0BpMAQqakeMYQBVouPGCtsBhGABYRwUSHhQnRK5oo1eXXtK8vxkHOlGTzPA4NZHnPGz0W5k1OeLbIGklMaBwTLtGmawdkQ0v5JihdV/BECO64K1DpFdQ/Mjgdby4GwExgAjfczB+vWHIoDOgRgaVNq/tQf3cMDeCTXj2ZY2j9DvdI/tfvDQJdct+GOm7fVeNCy0wl8NqYUWUmwRAY6omedS3Hhae+6/Pn6vmcBKa0tC2r1vrBu/PnMVUizaM7s4A33EZb//TBEpFvsOX//7isKKDZaUkg3MHJIgkL4/LISnWjcoeLLVnpHKRSdHwJoJgnyd1wF6nWUXFXAZQmKIu6xnSM/CY5+67rK1vqxb8BMMUJr0xNP+fnlHReNl3WIsoIqaiC1j6FBajOFSv8TtDGe63gO6HaoNg4L50v6LIFziK2YtwHDtEXLRhnGXzD7xxQXLH7ii8FpLfWTemYudG341f25y7uqF06rf3bfQ2+tCCKtM8rCME1rKCjwup2tXVlvLuyc+ffOLOzUmL2hb9NblU6M0b7FD1CJevnXutXuNWXt+RG1x87m8GlW55bP3/uGAgygN3dKCsnLUN5LEJ3SUmCdcRq8O7hgRpLCEiFRIw1NmMUUvvqCm+MY6yzKjG57dg6cFTF6DW1FXPqq75IT0iSeeWOGIaNaoKOqQHyIFU1XbjN+lADQ2AgB6UTWDIzVe60OYcp18cr1HY2Al7b7VheGFpQ8CIKRbB68S2hoVwDS19qV7RO/bmwksAcXb1NWefYyAgNieC27oc8OUoaEsxjyuJAzBZlhh2Y3x/IqsEEIYqxkVGmuCUFqrfGzypPathx/qZeKiodVI/i0rjv9qPjahSmt2QdJre/hiUawsS1CsuOblb1fYjwHgQtFl1soIhmsKMM2AhME+QU4MBiAOSAcLJ7mCAGkNxEGW3vOgAmEqsA5N+/prWOgqbBI1uVfOfPaO1LNIvhYxrIv5bvirLT1fIU2u/gmEjA3ZRRkd3nI5PU+mk4l0xCLEufuBhx56qA+ztsNbJmLMAl132fd6yO38W9QSMEIh6KdySCCyWBLBFlKLbTi1adIzj/vV7Kw96VjXYU0IGMPbgQ0QCGszpK6mLaI2/8KZr92RfsU3fwzuRQpERDz+tLtu3Bzd59zuQswlI6wl0N+PLNhVKaQ+KEp3LRit1OQFXWugUxRedGYOgfveVmME/wlMrONRS3TKsbxow4Rz9jn1pe9zC+Tzf55r79LUXrzvqn2/cPik5Q+Nj7wzLdeXVUxkQet+2rLl52+U7olJa2UnaqzXN4+9/6Inpx7141/ct+aty6dGp5+3rHDhhcfWvXHnz+7erW7laSq7UZGQlpQCQys7afKQLT8CCMnkf5lHE5UaJlxmuFnazIQQImbHJQDMXbdYPnLzxVtqsu3nV9FmQUJqk8UpY4+tld8bEUop7o3OrFkoj7mYi+sc7QXHMmcIFgHFSJBA2U33nVql2NkRUUAKYiEAsswAhvQyNDALIrJU17tP6p+vME9wmrc7yZGEuOvyyzsjQr0oTU9Csz8dRaWMk0ga6UkpB309zRyqNDnUgNJBDCgUTDB/+rb/edd2Nt1nCU0MUuwPI/hlKgku2HXoRt3JJjVJoq2xUadSsLI89LTeggUoR0CZ0s3HvAFCpchShbv+ijOvPtMx3OawMINP6OdQwuOxSIStBw4DPjWsXyXNgCjxzQecIANrKtNh4ACSNBWEZrDWKiJcGe9767Elt5x1B1JsIbNLcXvZ1vA/DKvoK3IMZAU4eTj7BAlASCLVC851PgCAcOV72TdlAIBi7qbHRHGroQiwLg1EBHMIRoZUStIDZrbd0Z2/l4tOsPxxmjKX5X7QgY/HmMXCKmq5srLvpb8svfWbtyNVxjowGG2a9OgT/3rN5uheJ/cVhAu4Fgd+AyGoQgwwKoiQL1I5eOFn79IPrwDQOKvOC7LaAnTI6iYUFs0DrqKVcbFB77R50aadjmn4+uI/8EJYSALzzlzsLLx67jfmDV/x1+G0akg2ZzzVWHN5oAl3ID3LFg1iKTRTok6+tGXStfWpiV+48fK7Ol9rqY9MP29Z4Zbf7rfHWXu92jqjctlRTvcmV7HpqjOTdLM5Paay67C7/3DQAYKgW1qS/zUOstTf2p1KvRQDr2mW0ZhIDBsdA4ApW9/WaGH5+m1n31mdbf9XlAoWa1eZDIpKQ0bmcZO5AriDp35DVdd/wym6hnYaVqLyxdrJgpA2RCnVAzJJJgCRePVUvynmN7rJpyJ62ZFtSRSKxVcpA2XEjt5jU9vYal4s3/WaNF1849gtRCC0RFyycoIWg0+QUcjnCyKwoGEvm9OakSuW0puoXnNdVG2BAVrZrA8KMHLpKnAhMvKoA0+/bDIyQiFN+qb2i+dn5dhZjqO1KUcUWGswu9DaZUkQseyKLVPiPX/38WUBkmSm4spsAg2EoEO47UAVtl2uiU5lbRCYWXgNhh6Q+gUSXOIvi2ASq0SdVGDNHFGdSLibb/AUw7Y3J0AAMPWor42zLHu4xw8n3x+AvQrNw5YpLl3U1sRXAeBk3aztPwtLljAALmzZ8orOdQBaSQpYKaXmLfnj3swh9yYP49ntpF9M77NGfd4pukzMwjSP+xl+0wBEZrAWUsia3JKlE2MPXWCUnBpViHUgkCE14eTbf9WZmHd6tkCOscCWJVWhQWiJ/RWmfKyWvMsFCE2ACsY70Q9PEtoCaWWcGEq9FW8Y3rUrquTKvslv3r9i7CFHn/nYvwyOCkUE9fQNe/94rzFr/jSE1wlXQ0vR70n0y8EQzOGpYOmoJVCwx4vnNk788eyTXj5dLL+/4Ovb/u2K/Q9rHL/mkcmxFTOzfVnlMllaKSiloLWG0uDaWBdNqe38NgNIJjP/NdltUIZ6PNUyQ47gIkgUES01YJc0M5hpJL91VmXujT7BTNCKywX1vQVGggrWKGsz7Xq4QtzsXmQCGpH/ZQXk+TImUcq8WiHPCpCl2XwqUc2D6ka7qE7EC2WB9H0c2WLfciFUMIwWNHDDur7vBamzMQPwXyPM2zVVGsH1bYOTLI/a/LuFFc7aZcKyRNDR9fBnYiallMpFxidWFcae7jk8kErUfzcfGw9YkomEGd4Q/ugvqYilKao3/v3Bay/swNWGc8+s4zqUxLKgklimn4WbARAxUKztv4a3gRnf6ylmKquc/EXvKxgTtBVxNiGqVz4JEKNxcOgn2T7LTJCO3rVGxitsrVmXhB1EEHP8kcIIihidsD4QjXL8zhOVLRWM11a4EvCxZiZlsOrQY+q5nnZaM8/M2eNjwZgQh7UPMCgNhKXFVbyBh+q3zn7quut6zOikt8U3pCwTaG/6Vkds3oVZN+oStJlpDn1wfySv/6h9mXNIQOxmZkhXk2TIiBWJVsgInOoB2X/KBqoqZCRCti00EbRisGKlXLui0lreNeGZ616eevAp3370ldda6iM+jvriLbOvnDdq5UURZ71WxlhQbIMTwlD9SnACQTN0xCLRyWPVovXjTjvg1Od/zgypHm2wdmlqL973x/2+dOD4tXeNjqwamndcJSVJ8uUC/QyPSbjZPq6Lb/3sHb+evzsRNKfwX2FtyKzKWyKEkPap+TtXM7KFUPaSTmtkIJ698Qcrqgpv/7BS9gliaLAbZr4HJY2GQL4otCYbgXZwyNI8LN/JAym+yJLGrg4TzX2mgPccudr5wJ/fsqQTpjhxqCGmw2WfINrOjgXfAC88UUietZ4mAVeZynNiotW+4v5lhYS76Zq4KMAQSb2f0BqsGKRd2ZcTyNKwU8646ip756aLpucjYw52jGmuZJIgsgwLwjj2imhhtapWa/8MAFjr3UbBCd6mcqEy6yojdDYADOA4Zb0K4gE0/7ZzSUr8t5LpqcljgsDIUloglVuxTw1WGx3r9HsmIcWCJm+qNjRQEyrRCBAkCdpBIdfhAEB9MCCz/aOqKgrp6zKQLklh+qPPHhSjOWBTG2ZAw+cX1Pbq4V8tuKJEW6Htsy29JaaiNssad/nNb9xyzkOGO+vhtMkWiba0O+3k3x7Uae/yu15VrQAlAwC5P8YZalqFRxpL30kMkgpWnKLRiFUrt9AIvXR5Xe7Jv1c5Ky8vN4rKaABY12U92L561I0reie9sMkdnbfitTJqSRmpqLXaO8bfd9G9Uz+TTt+91s86v3Z+cmj7bc1/32P4O2dxdl1A7QpUpnyupv9nUVoqSrGKWkJscsf2PbNu9HHzv/709bywwRICiua3uW3X7/PtfcesahlO78aLjtbS4xELIgjpyaoKI6epFPSIys7IjGEd3wAAzEp+4sbdixd7kS1A9kSI7F7aME3i049Z2EQayRY5V339yorsa4ttm6QZtPJK/EAD2VvUUhpFF+GXfD4bhqBIIWS2Sf0hZdsmbxBCgaBC5HjtzcxrMAn0ZrNmx69rfN+VQ1SKcVpTyAHaz5BEaaKJGCBNg29YpezNdw0uZXICJC1oZbRLhkerFAAM5zdvs7PLsgQliRWb8VDTeGAiYhKqUDl9zJNP9BzMQ2Y2ZSPjpFauQkiHweRaQsXjlqjBhqdeu+07i00VKl0CICXiHguAODRaG1jl+DRLORDl0IYuazv3q34pMA4YELNVrASH3LTLOiBmH2Zp2SBgzdVXp7MeI+I971ssGiFL+ILzPhSiUCbaDmi24uDKkTEAaC/T2Rj8WPHuBnYUlzl1B6pG3jSdl5xYZjU0tEq0wV1VdcgXcva40dCuArEss68ZlOahmChCVcV3esarl/9npXG1LI1N1if50OT3al6Se1zXQ+MklKtNVzTI4EJ4rO7nR8bl9BGQIill3HJkReGd1Yni5tsr9cq7Ds/+/IXfZlbn+qOK/j7Z9N3n2gGcArTI63915bQZw3qOHFWR+3LHVvuteQv2ORO42vED7R9/On/GZ2a81DKpcu1uhe4+l4WwRH8h5/6Ou15prTSrRCwm382OWfvcmjHHN134RNuiq+baaG1T1/2kITZrUufPd6tbcYEsrOeCJhZEIiyyEZ5AMqWeEDrfh2HR3i/+/AdH/oSaMptSKYj0J8StDXfcAwucchHj8oyiuA0u5/l3Qc0+aeU3csVRT3eKSQbiMjPMXhdXlChEZUIjYZvvkIC4ECU825NYlFxUUMWQRkd4jNzkcFoDlm1PZmbji/xey8sLyFZ86BxFEmBluvtGB8HzCfW4s1oBA+GS26wgLrEkAtIMexCJSfMXj+5hJFk+dyutHnV8/d3Z+PTjio50jWCEv8AFAEF9uoI3RPe7khmV2bwGWJvExttcQAwhCJW8FRV6w5UMYO66M+Vic8Y0mkhuKzIUhnq2H9tE/12v5Fhq8qTtZLbSb/z51bIIMRl8YXpWiNneNzRv34MyU7+EAaB385ItLsYVyBJR1m5pbCxk3U7MKLDEyjUbo0H7a3uHB1HkujtHqwobHsmaOBQY2HtWtREss8y1aWzUBKALw08oyGpTlVEpY+nfHCkntAgds5Woct/985M3p1eiCaEJllmENOk3EvMu6YnM3Im1ck2bNmznQOUoV1g1yM92tasZjKit5DDn1dUjs499Z3bPr3Z/9/qj/9+SG7/55G8zq3NIskSyRQ6SRRC3QBKa1KnfaXtjv1Nf+N2UpjcOmLfgldOAq51Fiwzj4I7fHnjQ0TNWPDwp8e5u+d4+lyEsw73l0Ggqwgw2Lz4ICGI3XjNELstOWfTA0okHNV34RBu3JOU9axcrSkP3IjFhdKL3Aiu/XrtasPDzOKLSmKs/huyVH0RMTlHpUVXddQdM2XIUADT/F2S3QUedSjKE5HVefW4kMwd2Gpn+nNWGlPXizRcsqnGW/royqiSEVCRlCKsraeNS2Zho6J/ZF3FkaB3KbBtaBQPI9XS+KE2+YkQqAspm4AJMWivAqp76mRM/U+XLGW73A7dAp1Ip0efQSKZIMINlmke++KkOMVGU2C6jowzX5BLThj3VVG1MesJXcWS8+6oK3uKNVJayJ2gN1q5wHYc6afJOXXr8SK2VR3UiMCkALqA1C2hp9729rr7vlvsAwuLRoxXAWJKqt6VtVfgWP+VlPwV9ku1vSqUmdxlmGxhpD66NAFLMXoDh/ps5l1hXUvD7q0I8iGHNdT97VzvOZmHMQtmnlAWcbe2CtdZFqoCIV+8JMDW8h3Oy+XemSO2EeZQYDghSTOVNchNCvea9ELbwtS5nnviLqQWr7gDtasP6pcHxaw7V/SSkSOTf3jqBX/uNgSO8rNYTxdh5wR/36bGmnV5whSIYeIPCyvj9NyaPf0mBUSQpYUVENda6dbmnfj2rcM3sd2487tcPZjIdaFhoeQGWjLbCwF5MRGBqgmKAUimIhakGSxCDGYIXNljz5i127v3DXl9tHLviX2PsleP6eosKgiwSOrh4OrAlKWVXwmuMSdKuVVVnvbF50r0/fHTWoWf+z8LlvpZuOg3NqZQ4J/2vpR19iZtlrFIQa+Z+PN/A2YzCT6Yhg9iim+vivWbwfckn3ygzluLh3KzUfvZvqdZAX0924GDT1qyQbJGfG3Znqib/WnvMFhZraH+Bc3gCx5fK8/A7P7B5hH4zdx6KkXNnvEUAEI9a7wguso/zl0U483yRJqFUbHTt+khyL7AnhDRoZ9sIk967IjId8RGzleuyL1UasjgwgwleN1rz9oI3l2VWZkghNOJNAgyKmCyqkZFpUmCml679elu8sGqxFfH10FDCBj1swlWsXSYmYXmsjfBnZxW1C4hy552ZTFsvGh61jI8fkBl6SMyKxmu1Vr5cXXkpF1x3fk+mykB8WxNEXZO0dkneXpOMQuY8HDi/GNiK5AdrXaxgFGxL9bBWQSITsCU4gBWooKLI05AjCMRtg6qoeY9w+yYGiAtce7gjqwBpEZH08PDQeiDhJwpSwPM77+HJR7vR0TGwq0CibCx3oM3L2+dUxGKKq7V3tt2YXo8kSqOC9UlmgDrFpEt7rXESWgFEVKrqwrPSKshiEVb8h1CRmC1H8ptLxxceP2zVTcnvtN1++2Y0LLQCErMJsO83AHE6DT0/3eb+z09MxUPz29y26/b61n7j1t46wl6TcJTWlk2SKCQtQiWeIXvZFDOgTG9GicRw65WN42+eefzUL/316kzXay31ER8vDtW2/PKWUZduyg0tSAHBrNmn+mhdkhIt4+56NbsqFqnK7jvwVz86fDyloVOfcKPMr26IJQRLk5ExQmbYXmamBh+aAYArrri/UOu0n12pVsHQ9bm8q0IlHN88INrLUMNZJEOF1P4Wbx2iASCiNz4n3W4P1ESweQcZmzQcy6xdJ7rl8LNBxBgyZfDrum6xBIg7xbTz8tFxkolU0K7zXRS8ce2gocyDfH4V+ohcHnQ5lNIQUbTs55pbJQFcIzr+UiX6Qtxc6bEeCd6CF0SSgjwyBMMQs4gXVqtavex6A438MfjXjg6g6GqP2FrK0kNdQCOGzYNdJqfEGS7txoEgu0G1PX+noYOAEFp4Gw8CzrF5nKTpNxLDkszvW+qnhY1KTLH7BePWShr9Aq4nmSwdx9VZOfKgXZoumYM0aaRSA8sZeDKws0/++W6FyOhDiooNFiSlYXxIieD3pXRKCHgRvCCHHulwlMsoTOH9qb9FhtYMYhkrrnaHqJXXACDUh7LaNOmdv3bTMX2RqQcqx1WG8c1lWqRGSs2/EbrUMDCAvopFSNYVX3h6unP7QUtuPb8VqVCQBf3bGR6nIH6ahiYi/dxN836218iVV1Sq1XA0tGWRoAHYJz5IafYJAVeDmTWUPUI+t3b0b3c/4YWTmTOObknKXZrai+EJL0obJcCTv/vQaxuy1fdY8QR5NLQyy5f+Ijl+9FKa1YiqQvXcKb0N/w1QQmlcu9Rw4H5VDxPB0dvBLDNNCqmF1pJbv9ta7bx1XUXMlQStKCRFGQRVcBl+RWXZpMdrDl7X4HSTanvbo7qjU0ghCJIh/akp49hqcGctC0WleyLTv7DLqdcei6vnOUi2RJBKieBTplKiPtkSwdXznF2+eum+PWLS17J51oK0Zcjwnt6CR6sqbTdi8JldLkksBoL7XteRvHFvzw/IZLb13mVNmym2ui0P3VGRX7FZWlKaCU+joEYercuck/8AihBmIZQlSUQKG5554cYfvWpG80vjyR0dgFLK48L6LgMicDEILwZrkHtL/R9kQoBlM5VkKAeEpaBhNKNUGcZeRvAAQ36QGZ8lhmVVIXoXR5ANDEmD3Ju94QavpOyVY2VnYsaVLYBEc7MKYo555qghtdBCS1IzM3XZc37fbY21mFkTNHHJhM/LcAkkhRHnINICadJ7H/eDkQWq2l8pLo3whniJ/XMS09EkLW1JUXfdY6/desELxs64lNUSgE53xIVZHhoqZURJyZxKyj6l8tmfMWcVkSyHZJ9tnbnyO4e13fjH9SaA/2dBFgBaWpKS0tCHnnhixSu37nrr3LoVP7IK65Uyj6wIeDiBfoIn7u+XA0RgrXXEYuqj0Xhh08Tv7n3qKxdwC0sARE0Zde/v9//aLRfP3ZUABFloJkkM0Jru2mu7i9UQwb1mb4KtNLAR1mww0BxxRPahLtp71AAo6CeQ2YrS8xfGVv3FTdIsUdbb3xSaGxVSLHZLvPT/KvteXSugBJTWPp5GWgfjrGbijPyhQe8a+QpQYYOCtEaS5f1X/GhTheh9OBqzGSKifJ5ueH8zSI2mTjVUd8b2uGXO6dcdgUxT0TzHXnRPp3V7pqk49XM/qF9vzbltK0bZWrslbjVT+ef2J8hIQliDKZgqlO9OpTML8iClIAiV1H/1JSHa7rqxs4I33RmXDgBSXnFdBssJokDNygzbGUZ0QmZRwR1/IQIbC/Hw0eG9EpUm1LQuT7KI3nsJcr9oGwx5YLs/K0iXuKhUGhQJZ/3M74PD3D+GA0jk370vWljjCGLpb2yle+gNPAmSjpaqO7H7Pv9vwe1/ZiIKYo7ZMLgtPd/lJhKzvnnP7VsiMxuyea0AJctMhDzJUR9xkWaWwLEAoCM+Yz83MqoKjtZEQhih5nA7MTR959NzmBCnLKpF1y0bQQBaDbfCZLVq1mlX7LsSow9UrqvJZzaUdQb6Yz9eGqeVFpaQQ/MvvbrT5ou/+NBDr/YNKIr8bxwLUw3W/KaM+/uLDpt8+NTnb5tRu3afYl+PYgjpj7H7TqPhrmlAUTMybCoWj8gNhdG9r3SM/trhZzzTwovm2pi72CUiXnTTbr+aM2bVha+urvwbA19ubgbSaYCajP7tEW/OXrjTkHWvT62WM/NFpX1KvqDy9i1xSXOBGQKFLCpk337Js5KV1JTp5X59+o/t8G1xvABDXBJJphA2ykRgt7D9qTciRrJF/CNz8ZadTxj7rb7YyP/tVsO18DM0Qpl2MYUESdgbVCBJkOj/NmYzqlLrbujVm7+cx3Aymrs6yCRLzzGTq1xsECMTeV1/75RT//qnodHO6ydvuePtnp5u3jLu5PHr+mq+2GFPuLDHmlzjaNIkpChBXn70L1GkCAJCMMQgKIJlW5oCE0QdTDH5HE0A0EohGo3XetKR3P+zJXjdDQln3Vl9GC19TNY3smFBXoz0s1EJM3QEK55/d90eic1/XwomtJIaqAEecPvAZdYi7EE57NG8Bq7bQzhr2MZckEEmzBjSwA0yjmhi6QVZzy4q4LCWwsYHCgTptEaKxWtpenP0iX972opMObDokvK1sf2Nm4T07gHJXmUpWXvQ6ZPPeGTGLmrNRVOLz77wj5uv3HLwmb8eu4FH7j3OqftOp7vTvn1KKgjtBW/f/lqg5CcSOm9oY4vTwyMOKlItA0VP4ascOwiNYvrZLkNaMpJft3VY7tl/LgOjbFoMwBZ3/JnZ+BgBV7sc6pz61hE++4LD+A40w7JoqLusqy7f+uUn7nti6wcJtMygTCYpRizZaLRIW83IbvOSDDc3Ngia3+be+JuGeQ3jlmcmJtZOynXnXZLCIq8YprCknL+sqVQasdYqUlUpV/dOXPnkO6O/ctyFDz/z1j+nRmne4gJwhv3izc9eu8uQVSc5WzvU8NjYo6+97OB6okfbOZUSlE5rfWdSUtMVhc45u7fArkyJYheHgBXvLET5tTdXTRSLmhN2blzTzI07Z4BFSIHew779o4q1pVIxqE4owFcpNN7NrnrvEeNMk0LDQuvNW+f/fexJt99TiO332aLLCoEXdqjDSzDjvSSCSSghCbboJ2riNZNmEt3fseDel6MVI3YrOqTIc9AoiRt5/SVhkcOKO8R4q1eOPmers+mcZbEpqxEFC10xPlc5EnkdAyulSQjTCyfPybUsqnj2OKSDQDpI5keQBGjyYFHT6wq0XbQm1grSjlYKo0rF/T/bC0SLxy6463krMWovV5EisOTwTD75mq9eY4tJV8aUqCxsvDVz9fe7kNrbApWVBCgWiuTJVAUJB4dF0UO2TrD0oITQQIOWSgaYvjmo9BqBA+nZmmsQarhyeLaQgzSVP+hj39osGNDV2PqnPnQdVESNKUQCSdDSPIV3V2VH1ta5yG4HdstxD67TUzZUnfCFDS858SmuPbwya1XDdbQi6U12MJt77vO4SQSbEnkTpcRCWMbEOTFbaUnEJa3LMNxURt/wthppCWkXu55+7o7fbzCkaNL+cMQBRx8/5DUa+hnjcqGN3xEJT7aNQwUTg3w9ZCNkrKtltxxReOPsV+68+C0jYjOIiV0/DNa430L7NuT9La3T6TZ9zx8OOmrPcWtuGmmtGpbLOQrCE5OhcpnFQCqNKLjBQis3Ul1tvdM14cV73xn9pXO/+9A7b/3zyOj0o+4vnH32F4ad2/DcrdNrVx1R7O5wXRCNquqJ7TJsy1cApDCrncLF//KumvsmVlX8ZAh1CRWgRzpw5CzDvzigbuqh8aIck8jPAbCoFQ0CaPtE+LZGDpbKS0uEHCm8Jaoh3p+eQ2Or5jam8epn5xSc0Q1bMKWStWYISSU3Ym9sVMBT8PJpuVRSAAsfTRmRAdTO7qp0EVv+dwvXGAqYL17EPlLgd48FaTDnVUzlMcESCTkOzNDKBZRwibSElKKUQfqboSx3E6Ay7VcahKfMgoU3LadLgdt/2jy8b9CQYhpl7jTeel236tnLcRKmuvAvNxknAu31PwxsKmRFfoVTJ1f9ZRlAwLZjrpHoKJaugUCYXW8jIJTZF/r3VznmhNvbKcCUUYICy7qcVGqIMxiCxHafrv6a2YHVkNfU0h+0Y9GWVkix2LW96X/75OjXctG5sxwNxQRZ4nR7fGcybnIQLHIO6xwPAdkjRlJMjGQ3B3a0mRCRwpgalF0dn2eqgmdVGKgKlpAx66jjvznkKUpM01qbEalgHpK3wUZCUADbVEAcva3mKnsQQkOzRBvctUMPmu9ER9dBae2BReZCiVKZDtLwPaFIE5hYRWySVdnX/9l+46m3bmOdM9itaYGkJiikgVTq2Lr9Rq7fpSZWnCa5WANh5boca/UmNebFUZH183cdtvKqoXK1XSxqZVlS+iIJHJpUC6ii3mLWbAwZ7US19cbmcW13vDHpy+n0vZuNdfn9hesuOXRaw5S37phSs3qO29ftkpSWzayFKGBYIn8EwM1ImrZqU1NGE4Ab7t/9lXknrXljRLWc6Ra0NljxtnQPDpqU5gmXloMqOzcPwNWNs9o+EQrY4sVh8F6U5TOm/FMhQ1h+f6yJdFqjAdbTt6XfnXLi9f9TSIy5vNupdAGyjCpTeOUhCLLax1jEAM3pTJNCskW+fkvTPyac/L8LI4l95hcKyiUpLXicLS5zUhX+CJxlkkutTT9NCFMBWn6w8QVnZRhlDTRY4QmumEkyORhmS+GhY6ZyLJTNgAMNtlWl5ysAGNP19zs7eNwvspHpQ5k1EwuP7SPKqGXMrBMRknbPuvufuvF7bxqobxCapCznTMJzSzY4fWnSbzAYoVSEhDcQvyop3coBJRaFD8p7NcI21GcDr0miD54ftGdEJpMp7npCw7eLiXEPb8YY9g7yM3jmUMwLSg4GqyKzYk+wGCIsgmHcd5mIREnnPrTNskftFZaMilVi+nSF6EiwCvB69jBK4m2HGLxdW9r5DTquVj1mdjdP1q7OsBGyNPLIoqjhMspkGaOBQoZwgQCHSBRXuVWFN34MMKFuE79HdkXMIGqCuuHSg3drv2O367++y6JX9xq19JF5o5b/ee7ody+ZO+Lt3+8zcsX/HjRs0at7DHnnulq9yi4UtGaG1CFRjGD0FiVzUBBgGrNaIzbcemnLpBtPvPWAo9Lpeze/1lIfmX7UssI/rjxo/mFT3n5sSsWyOfnubqVZWD6Cz0UHVXZ29+t/3jiDCOzpGrBugbz//isKfSrxGGTcLAUuEe4RUqeisptGAm4BUdvZBWASXwlMuT5eGGFuqcPNIdvosvXpwzH2ByBEtqUVkizfueXU39cU3ng0HpUWSal8XC3ok/i0skAFUBsbqoGO+iQTMUZaK06vzbevsy1YrF1Fwptjhy/z6O9vJelGEpaAkAJkgYX0VLaYhWBKRLW0yYE/Dx/25wo3egUNDNq6rElBw5wHhfVlg4YSCQFJ9uCPf7JFtt11V2eMN7TY0gWTUKUGq9ec0QwoF6w1RYprESuuM6yh5GAv2+HBDqJMV7cUNAn+onZ8vl19PfenhYZaMP357j6xZGCJRTJ0Bfbx2n60Bj+rlv8OeuZtvq/e+q1HEl0vXlRjZy0i4ZZMNEN85WBXYJ+H68sdlYm3MLOORUnGIq6Adg2rDCj1G1AyLYQQtugVo+tdWS2hYfTHfMccLimzl+cNzESSItyzblr3wnav025iekaohQ0NVlFUH+hqSRhgZn1bwq4AEyk7alNCr33g9Tu+8yJSoO3htOxL0BLx09ft+eOjp7/z9Myhy08ZG11dV8GbWeU6VTHbrYr5LmU5m/RIuaYy7m7koquM1RiHTGF9s0KvGeBrEwgibUcJhdho8cLmCT+bfeKrp7xw39VZf9rsoav2XLDPqHfuG22vGJXvKypBnt+yh3a5Squ6ymxs59F9BwOAKfuB1iUNRvCnEFukdKScUhdiIkCEfu9HA9dBggoTFpx3Sg2Xu8R8zIfuR0/xtAbgeoJUHnlIf6CCj1HfzAzCcLX4zGp3edbTSWJAehQkL+NgF6xdQBeh3SKKapBHJU0aKdCi6y94W2569KiawpubbVtKrdgx19vTMvV8sdkfCfWwVyMmYrQVAFa2lDREveOO4ecvq7R6coZ1QOxLJPpjn9AK0C70YOO6rAmsTKkeJBv+aCp5YjGG2fBet3iU1XFNld6iSJMQbJpQgT2Tydi0JbSwcytXHL71jQcBBpqa9PaYBOwbYvoCUcFGEtpUo/aA2gi+41Cg81uiDZewWDE4SSOAGnUoGeKQJToxXKeQ/7ce20yTRrJFvnPbKT+p7XrilupI1mawC600eYLpUC7gKqMLzwjYGRxydzEQr1Q1kYIYWVx061CsfExGYiBY2h+9Zj8uk9m0BAlLFCkxwxUxr7QJr+1yGCHgKhNpISQs3ff6PXff3ROgKqkUAYxzJh0+1aXKqeyq0ghKyb0mNO7qSSQa8VqqUJsxRK/+PcCE7YhABInfzGTkhZt3vWWfcSsuGsIrEoWePlVwiFlI01okIcn8KhwIhhAkhaBgAplDuFvQ5PFEVJh1JCJEt5ikX94y+ev7LHjhf5hZaA0xb95i58nr5v547siVNwzRq+KFotYiNJvvj92afSaPmmh+PgA0Nht8dZOnsbs5m3ituxCBjxiaZ9PLrERJcK80a02kWMGS+aGNdStGAUBz8ydjjcOe4jcxFBjKNIhZmXlLKJBQYFIf2PM3ndZoeNR68Zb0shpn6UVVMisZ5JBWmqAV2P9iBWV+ZWZF2I4sXtqI36z95y9eGpp9/JCResnbFQmyWVisIRQEmKiElJPnAkHa61oo1szsxiTLOvVm71j12rHXzPvNT2KUlywsBZJeNCYFFoqZFTMp1qxYD1zvuqxJKa1IkyJmZeZjoBhCMZFiIgWC0oL19nnKLF644ZwXosXVT8QSUdYyUmQhFUMqsFbGcoGcuCygijvuuOL+KwpItQ6q27uhUKSiIs0w7x98AQpE5gtCgUhF1LblBAnNIKEgpPKAY+/7/etDSjOUZlKDYdkgoUDCPFMsFDEU+z8PoQSRYtfNMQC8T7GYskc3k9RItsjlt5ywoGLzI5fX8CZLsBKstEtKa0FsTpdVSQPdX5YmL3OFZdHwSKcc6Sy6/N1rP3eis3XN89KOKqaowyTN80+kmLy1QVAQQgtXxuYotko6CBwyaitL4T1MgAVLybCE+4Yx2Ws1gcYTZuhT42c51nDLkCxLap1hBXPfXsNbuFpaURFz1r1Vn7u8NdiBBiELASkigl70vbeunD1y1QnFnk1O0SU2mlm+Ym15NSMYFLbOKU0hUoiu5JHJtVbRqBQb9cTOp1eP/VLDKU/9hRc2WKYBl6TFN8+7fO+xay+q0hu0C8GWJcS2epBsNoViDgmZ3W2f5PlxD2KkpDdZ9sb60e9kXXuzZXv4f7/RyABC8KdviIk1dGVUx0cN0ROBT264QaIwxLZJWpZrRyzIiAUZiZCMRoWMxmwZjVp2VSIqY+R+8Ny7rVEh2SK/mr3kN4nuRa/GZDEiuCAIRSlJS0uwtEhLS7K0pY7EY7a0RbH6/ZSQb/0t/cq+XdfMGZ19/poRci3F45YkYyGnoYULLV1m6UILl1m4zMzSEmKI3WPVFZ57ZkjHPfu/cv3X7v3Nm18bF5OIRCwpIxZZUVvKSDQio7GIjEQiMhoR0XgsJiOymBiQT1rMRyxBUlAxIoWWUmhpkZK2ZHMtbbJjUUtKzlW+jy47KsXGqyutXhmNyEgsYslo1JKRSFRGo7asqLCjNe4KHmKvMRACBtd/dQoJQqGnRnBREjuWgJa2YGlbJO2IlNFoVMYTUSsRi0qW29rixCBkPBqRVtSyIhEpLQlpWd79Ii1tUlZUaGkVu2sHyvqFLkakgJSkolaEpB0VMhqNyFgsKmMxW8ZtEamsjElSvf+BkD4xMk2awLz6jlO/Xdf3xKnDiq+vrbCLlrRIsGZmWC4gXBBcJnLBwgWEJsui6jhbo+mtDcNzj5/01rVN30aKhS11VcwW0o6oaDQiZCxiyUjUltGIJaO2kFFbStu2LMsVkbGsQ8g2yq3CyxoJXgYodQERXXjD3HDvGzca4QaH4/VaVgAKvvG75yfk04MoNBbCYAhtCSUi1P2vTKa9iBZINA2cE7W0JAVRWj3yx71O2mXEqtOLPVtdzcIWggNm24BU3rBocYD/lQYH/M+nmVUsFpFrimPXPrF6dNNx5z7+JC9ssLCpjikN/cyNqy6eM27tubpznatgSVsyhUH1gHDtzfZqVyMiChNOm/3K+GcyeItTgWkofvTLM7ecePtza8gSw+F6QL0InSCF+tmeXioLcNxSqIrkRxtIYiN9rAktAMw9RiVy79xcl89PZcD1CIaKSBKkKXxJSLKd7qJQW5aZYLeEP9BiQBLpTHuxPvnyyRUR99farqxgo9KvAHaVVgZLgHCRd/KWXvWMeYPm7QfcVEpk0ukuIHPGvK9fe+smd/3Zfbr6M0U5rFLZlUJpbwhAaljIwipsQlR3vFylVv/x57d8/domQCHForuzeXO8x8mMleuGAewok1gIAhyGhlYoWjmnKAqrFpoNxBuJ9VSoasSmVcJ98XFlVZl8VlpSa63J1QqStKtUVpKCzK16TrFH/h7Iz6wtrQCgcvM9/3BduqUyNno0FDskYWkQg3XRlhBW39sLF93+g7fLbM4HAFrjG6pzw+vWPlBry9EGCCetlXag2TFViyqCoOx8R97Jb9rkVSPsX3fuWbm5Ri56OCqGSxIQrI2tlrCsqFbKJdYKuYKy3LXrC5s3F4L3rjPasdVY81ZV7sk2h2I5VXA1EbkSkiGIBUGCtYrktbZ63n4wfD3/vWeZCMkWufS2phsOODJ538rhnz+vQCOOK9rDdnKjIy0tYlCesYMNF7bqQERvXl2VW3/TxI5HL3/o73/eOPeMRfbiNDmJL1/0TEXvo5OKDhyGMsizFAIElloLaEdItaWLak5/YW0Xjx8R0GJCPkhly6zk/6Qr7awYWXzkS8uvO+XugAebZIkMqZGnPHDj5uiex5dGdEOydqTLZxnIBWDpuOyVY3ILv7T85tPuGoxX61n58E++dWT1Sfste2mnyhWT8gXFRCTg8Tv7y8JRgMciwEHLslCvkWB+Wrt2ZYX1dteY1+5/Y3TT2T957PWFCxus+fPbXJ/x8Prtu9y+87C3vuj0FJkJFnGZN0HpY3mBUjC4aI8Qz26YevTBZzz9gC9O47ll8NI7pt8ztXrZkcWc1uTDCVQOtXA4C2dWVmWtXLxx+g/nnfTcZf75fRLZ7TajxR/NWzAN0gXkf/u9PcEZ7xlrOP3iceud4XvnuGZqX09vnSWsuIbqGFohN0Vyq594JfODF8kvKFM/KQtW/RD1D3QuA30u/g+v6fZer2zy4j1eQwxyjfnfOA/6gPfsY3iuyo9QvEk1TIz9bfR5uziV4/btzuoRxFyrtc5VVSQ2VXDHS7OKjz536623dvf/ubIHdoDf+4cViQ8bbReUR/kw0yf+VFAgSMSlKlezRlQWENXd5R7tLcbKNyLUbNsmS7JrkZAhNYT+YD+DIKBBiLubERcdb253t8okBXNGNe7e8fnx1V2TC3lXkRCSwnTGsNW9T6fxxwYC3iKFeL6mow7W2k5UW292jlt4e/vY49LphzZyS1LS/IwLAK0jGghoQ2eWVmNsTcQq9hnlIRE2Wgp1Ev1MWilYiRhovTu+f8UEQOXcRC+qh1oRZIO5+hLRN5Ta+tCdVhaqKoANGAkAjZ9UfyzZIvn9KNmnwf/BeDUjlRKM5tAEVTMF2WtqAGz2fZeRUL4cZ9tfmlYDWN3/uzaVyEZA8k6JTJMuywpTLLYbHNs9rZABM0lfP6vZy8b9jLz53/1chGSL2O49eZ/Xh5ESCs28TfwLn1d7hjyob5tpfqS47IZz2r883r1Lbe98mDj1Hn2I7V/Xf4+lACYkIdIZygMXLAKwKPwt671fXwJgkkpoZEK4MzOhufxB3/Z5yBCNPqHlHOX6m5kAEbHyu80emVFAe6AnMYTUMe7ieG7xnW/848ot/YP4lOOuOLbPGjuWFGtmM0GkIUsNSKEJJBisSZBgzaA4by4M61l88+J7r84OliQwQxBBv3bzzL/NGrri2EIur4jIGmhb6eeYVp5yln2HxzSJD6PXt469bk7zQWdh2RUF5pQgKt1MX7D7jl/uv/v0MX2fU25BCymIiImE1Fp7MzIsjZmupwooyGUhYnhlnfW/C77/7Ot+Ruu/3v9eut++08bm5xedvGKQJM9mmVgGnRESLISGRxbRHLUS4vW14sHkd5999r9CSPzTfqRSAu2zCPUjCK0wAuEbW6mhEWhDq/Y0UXnHhfo/cRBSTA1oFW2Akbb0n4X2Taa59h9os9Cn4Qr4cz8NDanYDWfe8MqkilXTCg5rIggOm/OE42jY8TZIecthBIZW0URUvtUz7YEZTUuOFMT4n5/sCGA7jh3HjuPDPyyjDftvHG3zB9aRTbZIv1n2/o9WoC09KPbY7OkAJA99fqRFxZFacSAVQ+UtvMGBIdGfMMymUBcCblGtImKoR2HRfLiDJ0EQjY0NonFTHbeOeP/NqcbGNkUDTF9yCgKNDaL1fb9OHaN1IzW3tukdG8KO49N4MEDNHlTQ3FyyeHxv7GfALPFTVXF8OjLbFASloe/43WG7HDRqycsjrLVCQbKg0gyaf+0DVoJP7DZQEAaiKjBYRSui8s0tE/668wlvJX2oYseS2HHsOD7co6UlKZPJDPdfX8wQyCSJmjIDYcDwobcdme2Hltlu5/VQah9s6HFzGIk8CSTMiCaFLXo8pIB9B/Yy1aIyubeyjNeChl0EAGTeY/NJpYyzResH+FyN8BTRBsB6UimB1sYP5rrQCMBgiTs2hR3HpyObZQgiIxB16KGH1hw0u6dOKiFfWlW1kejBDl+iaWGqwWpsLq8Cze+PjO73uUgEm4Heimo9EsBDD+2UC1xhdmS2H27pQQAnk8nKS4997pVJlasmF1xoCtuOhGwu4CtBlVkt9HtFo5noRqqr5Evrp/xm9skvf4c5Kf2HYsex49hxfFiBFvqOS/abv8v43vOqrNxe0O4QAEKIaGeeK15a35e47cD0lDvx7o158zNJ+a/f91ifOfd+5+Zf7r1nw/TC7dLtjmg21JxYNELvdlYuv/zRIUfdestDffqT0nb+oJntuJP+enFRM2mIwD3AEy/y6KdeJ1wKo5XEkiKqw7V7X7z8nXt+vyHg73nE6ynH/fkbvfaonaCU6wmPAsLfgExs1BoQQkNrsCASUdWZHb31hd88d/8V3RiAjeBpmwiiTG/z52e2Q0YmwSlwCTJAQPMKqFgiNJE1gIiAZ4Apik6MNmft573MdvCMNp3Wk5p+eZATm/55xyVHs5Ylr3XjuSw8UVxBggHJLISKUcGq6nsx89rffrEoIJX7r5e8pKEQ2+nzBZcdCyS0AAQzCwhoM3PPIGWurRAQENqyKVaRfaP1zTu+d3dJ2vLjPVIpiObmJCETumDJD/iwZ0BIJoHWjZTZVMdLlmQ4ncaOzv//fw7yIAD99LV7/nz68PU/HBrbBF3Mw5dQElLWIZI4fOKQ2sPfvrTruxt79/9Ty5IhdxJlNgNQOA94+abCBROGrZqsOzshhFEegyQUK6eMPmiX8UNuAfqaPyFt5w8cbPM1s7/X5dZ48nDhSFcua81kPIkYFqpkB0bF1f0ANhiCOJTv4V6IT/5aZ+W+83Qx6wl9lF6LfS3R4LpoABaqsAF90ex9AJ439jrbltytzUa/dXOu6h41rOpoQt5TJwoLL1BZbDU2wlwecwNnAbBtC1rZW7HluXdHG2CgzKQx/OaNAkhrXTHz1K3VB59SzOdAwjMR4/4KnuwZ2xE0CFWRPGRu3UsAFvkjzcZkM63dyqmf66w59PxiNuc5vPuqX1S6+lQyOiUGook4yC1qAHcH0pYf85FOQ6fTH4Y1T/lrEAH60QZrRwPw03+Yac+MeuLqeb/cZ9LG7zvdK1W+h0EsRGDB6WpQsVszdWFyVcWsSTU1fxhXs+WHJ+0++7bqIcNe7OrYfOD4yk1Jp7NTsWaC0tBQHKMI5Qp62a3/qt7sPY+fig3aUsVNyx2umWgc5kp6kghbaiNEsgdrh2KiqGNDyl6p3dPtcJ1n2HH3cF0okJYD0wN8lXsApFTBrrYKNGI3AIs8X6RtFlpjc5viZtDFF49oGVfV+eMpFR1jCwVD/yqTMysrYTgIshwyVgQRhFYKsaHWps5hN/zol/ds4JbtQAitjYoIKNCQqfkiXK2hoT2NyPCbBhMVyvsEgouqV0TjiTXl16rRE0eqrC4W4SoWCsrzdgnoar6zqQidt3StYsGKRuKbPomHxef1Xpuae8DciTgJyCds24oLsLQkWSAIKWVUSsjgensfQ3n+UgKWdrQu5gsq25NVa+xo5Zp1nbJ9dU/i9W/+5KFlNJ+M13ULZPMS44a8I3R92gIt5FeaMuqu3x948K6j131fd690tSYpBVH/3gnDeIIVsllN1MNjbHvM2JGV32FaDxpdQLGvGwRIf8hKsFCIJKjIFUvb2m7Mf5qa2lYEfT2CtKVZmymDQMvRy6w8BTBTqTOY4WpELRbV0wEA9V4zrL6VACAiupdayEvH0Pwt/0WIEcr/fJ8vI8bniITMUfUhAK5FXeOAuxQRuKUlKX/wg8zWeVfv86NxNX03yuIapdiIkw+iZVfKcj0xHQNjaB2LSWtl59B1zywf+StmUHNzhgeFEIj0nJO+N2G5jszRbsEidhkw+kCDIeBEmlkIEk5XLoF1Jtj603H1hoTmspymtbKIFbHniRS2gQ75vvv6CAS3ICVnNwJAA4C2j/FhaW5sEOl0m959vPWV3aeuPwM9HcbeynfA5f6QTXhT5QC7CUSDSQIURW54FJ25qHPYbbu1dzv73PPE29FbqantDS9Dkk1NO3D0T9ORTIKbAEwd1vPj6shGLhRBUlApfWNt5KKMX4HvdSkYEoWiw6LYoQLneRJSsy/M5Kt1V9Oazuhd4Yr3UxFshZNfKiK8h/Y790yBbiX1ty/3shUloihwdGcAwCwvOHoC4rbb94pUXQRdK0mEbQlLyu0hX0AQs3AcjTyqGo884YTq+2+lAXFbAGhqyihvuuumxTfMPnjOmMIC3b3Z0SwsImwXI/dHdRmsohGSW9xxbvvmEad+K/3P9WdjO4MMrY0CaObNuP7QQnR0Aq5S7NsH9B8CD6YqhNHfFxbZKKw6I/aPlWeCPNEOENKkv5xMxh+h2ATWGqQ1kZDbOIeWMdY801Sh+qBzG5cD3lTLJ3DUVlMUvd2uk+1RIFiBGWAZR4eDTa48/S/92XvkYEGIOlvasiK2O6yq3Ucnqi6Yf/PcW/7xUvUvmpoy7/qaEjvC2H//kUqZTPPGiw+dOSz69gEq1wsiIYI5I2YdsW0BKQGt4OSL7HkoC8EgNlJ8VmnT9vR0GVBK6Wg8IZd2VK986CV5h0Hc2j41z4WwpVoi/TFfopLBIfp5j3HgFSYcpVHU1i4EAE3C/LAREMfo4itLpLN1K4Tly64bge4AAS65iXp/IaBcXYyMHf2OOOoIgICGhduRUEszM0TqqbFnvbpp7L2RquG2RZo0a2Nc4W2JRvZWeKxpI+lMWrnRmJRb9YTiC+tGn/CZs55+wLc2H/TtGhs1gThLI79UpEoPTRUB+4G2QUn8Jp2tI5ZEhcy9fObVix0ktdERTaUIAFbU7D1eU3wClIIx2fR9rLjkjhF8eTJpJMhyu50YdWwoy5Q/7s4HkW2CLEkiKUFSGtEhkhR8CUkwf2e+zO85+DNJZrI0hMVg4SqX87msLnSvd0dYKxK71L17xqn7rn/u3t/tm6SmjOKWpNwRyv77j0ZPJH9C1daGuqo+W2tWJEwqpDTYjg0VK7OT3n03P+PBd/smvFmIjKFoZZW0JAjQLgBt3G4930IPDtTaVVIQevVoLN1Sdd5l1z3Vg0xS0KeooSps1fOO1HkYW2oM2A7mkkgWiDVppVCkxNS9jjt3JMAe/9QwEp7MXLHJ5r4XhSXh2Yx6iop+tUDlUCcLEDHnuAbdcsS3CAw0NurBF7o5xfuuvje72wnTv/T8ukkXd4qJhVhVpYzaRIK0BrQiYkWklYBWtmCKxqSwK4Zaq/smv/bUqrFHHP7NZ1r4vUrUVEogDZ55wmX1eVl3qHIUg4zeOYVwJ/IVzQNY2OxMNnKIcWcrAGCjgVnQatL7ztyQWa4YIo3KjDAav6S3rSYQMscUBKmdDWO3PLXO7DvNn8iDpn3jNmZPyAdl1u9l94t5ABUo3uYzEkCCWJCA5SqXC92b3TGRt+sOmLKp5YE/7HX+joD7KQm2zUYcf3i13pso5xKzglZKsCpGKxL6nd4xiy59vH7upC+9dMSkn56w21OrJx3xZufkuztoiraH1FmReEQQNBO0ImgXrBS04mgiLrPWZPH0OzXnHH3u0/9ghvi0VTsiqta/Ybk9CpDCNMnCgTVk2hCsDCKw0o49ZOgWOWt3AyF4XfbGVskAImrLQpsKMO7KFIIMgJKhVAiTZC1dt6D77AkH7nzqVYciLbSvyjRYwNUMImSKe52y6AcPLZ+6b/uWqTescSZvKFijRaRimIwkqmWkolbKxEi5WY9zl/dNfe6FTdPP+crNO+/32XOebH1fpWl7MwHE3WLqefnIhAiIVfkHopLQethexxhaSquwrpgorGr1ro32934AyIkRezuyCgA0+w0w3hb64FJvUgswbMqveuD++7s9YeBPZlfn0Of3HhZm7hdOQ4aD4Yy/DFooA7lDv2UiKaxisagr9Ltq30kdv/nn7/c+kZoyqmVHwP3vPjw6YFFZY5GosxAfGZXxOinjoyJ9mCifXRb/4ZVX/mPLay31EbSni0ec/dSDO3/1lc8vWjd13qsbJv5udW7KikJkIllVo6VVMcyyK0fIrD2e3umZ8sITb9d99vBzF//BNLM/fY1Ta3LFpqXrCoVNEDQqbMLBIbCQw00t06nRrj1MZK1hDQAeDJpknkljNb/7z15nY3OBRkmT5BmCQdhSy1DB/MxQgMDcJ+rEFp7yMwF+WBtXukFlQv2+JrdAUNMjLwI4NZU6tm7vcVvmjYjmZxD0MMXKzTqRNRuyieeOO7ftZb81zqn3sSsmWyQypGad+MvdV0cmLHAUaWPL7nlUGZmvErbqYZYGsIAWthSRwqYlP7z1u282IURna21UTKA6WTHfgQRQFMZnHqVR4wFrI2JpAZFi9hUGgOZWCeAT0bLVoZtJA0TiYGovuMeEbZqJYcslIvgC9uZakgdQk9BK6yq5Vu8xLnbVdZcc+mwymVnmj2/viGz/hUfS3Jf21bHvQ4y6rrun1gIpskhQRyHecfyPnnjU8G/biwCopSUpzBjv/S8CeHFEffJ/bvnW5r3ismdnaHe4FGJzl1P1ylHfan0SnlHtp3XwyPrnny7eOmzBZ14VtjVK64IGWJYxBkINsxAMQA5bKKJqPgHg5kaFNAJtyNdvpZdGnTrvxb7IhLlKFRQYsiyA9Bt2NiwBlsp1VG98xt6TTr35229fT79rSC202tLbtTNnaoLiFARmgajp7xsB/NP76h+coe9MSiQz+r13RSbUt1JLEvLcyB5/7LXGR6GUMoU8Sm6c20AtvgU56ZgoiDi2/rUJUGhotdAG12c27HnaJTMKumaOVq5xwAlZI4cTR5SripLNecSQe96DIz65gzgELItthkaCQOs5fxOVnNSYAgN0bVyshGBmYq9XIOA7pJNvWS4cJ++Ort6Y2GNU7FIiHMucIqTTH37CzqDmZtAHEEgZ8OqkUqBZs5IUmNguqWc0p5m2ZSd+dMUHgzKZpBjgHD7S9/df/6QfP/4CgBcGOy9u8RJhAM3NvnYCQJTpPeIsPArg0fJninBny8cy4UnMxt9vlmc7tWRJhpubAwT0375+FgOIcO9iSe6hmgWTZ8cb8OAovPJ9sJIlKw1XDp+960mp6a8QvRVMRzW0SmqDO0ltvCUqsvOyroQf28I+kv2FxE1WqEXWSeitsv7iWSdc9mRbev7zaEhZ21MEAwA/y/Fv5AhPkauxsY5bmzdSI9o0pcHvG+M5Y7GF9HzngpNu/0VXZNf9lKMUwBLbPKklepy5Ttoz5JQyVlzdNyr3xm3vAkCbByF4wxEb3MlHFmOjLWitAJL+AB5C9kFhmUhvIETIYoeS7soXAlii7ZOJtcK3yQ7dyxJ9MnT+spLyqAKTcZ81wxqKJDTitisjdh4qm4WrWAshhcdOQckn1CdIk3S6t+gJ1ZVfuOXSffYnSj8ZpoT5amzbO+fWQQYlfOU1lJTZ+IPG8VQKohENonFWG1MTlCHZ9xv6SJeGNjKb6rhpEOGV/zTAtjY3yJK+QL/nPW3GZzOZJPXvVaRSEM3vcQ29835fa4hTKYFZ7dS6ZCNVjeml6vFdYlp8rCJqc7c5LwDMGWptbpCpFMSsWUny13DVW700d0iOMGKEbsVGLFzYsI2Wy6YPcF7bvX/NdUyUUaVNsXQP/WeCGaK1tUE0tjZq+oD6JAQAO538l8+tix1yV9aNaxIsSnBgP0ytLIMRbiKirLq+x//fihubLkNqoYX0fNcvqg9I/mBEe9VnX++Q04ZCF0Ekib1Ou5f9lbWAfEyXWWspLTFMv7Vqunq88Ynrf/D2+wm4H9pxxiIbV89zpp587YkbI/vd3K1rFZGWge36tulsAJ16GLcbidpWXfapltU3fPYr5fYZTMyEEQseeLIjNm9fzQUFJgljsA6fT+tj2ez1WgmsIaNiWLH93S9uurj+6nvvzeKDO7H854t5YYNF89vcpS17XT818eYphWyXK6Sw+qdrzKwjsahY3jXupdW5SV+vqYw6BW2MDVQhLzo2b7VrajFlREXxc8MiXV+qi3dEC/msFobm4XExGeE8UDO78epa66X1k2+aveDFBf+pjoXXt6NSlUM44YTjq8dVrh66viObvzHz/Pr3s0ibZ4Eo7Jk39Zxo6qgXRjbuXjUhItyolMQrNqvOu55XK2+//bHNCPmFaNM3+FCCbv8exIXfOKzuiDlySkUcFRaA1Zt465/+qZY//PDDXeEs/iMeGiFuSYYgO8I3vnFo3Zdm83RJfRUAYNmVvX99Qi37/bWPbghvgB8HTDSwElmLPOmkq2rnTHTqdptSOURrxe3L+7peWCs7HnlzTtfqZ36b65+lv99ATwCw74mpunb76KVdYko1kVMywSmLtz6sAF+sQAs7KobnX1i8YeKhe1E6ZFTu+ZGNW/C3322MH3Be0dEKBImyIB7+1ZSjQYbIWluRqKhz29vHZVuOeO7WK1aXgvlHFkoIqVaJ9Hx32qlXH7tJ7nVnJ4+WBIeYLALK21HBvIFfSgd+7ULXirU01mk7YMkN5z1V8mhrkcg06V1P+c3sFaLx+R4aS4AikNjWWQJUak6aq+5a0ag1MvfsbWuuP+IE//p+7H0xL9i+dcfcG6ZVLl2Q7+12pSUs7r8xs3Yj1dXW4hVjb5x3xuunbO817/jNgXP2Gtvxl4kVa2cXc12aPNqK9gbrPfQWWmuOxSxakd1p9ZXPz9v5N7++pe8n3kTb1T/cc49Zk60jgWLMPKqClMNKGAaRJLL1c0vV/edd+twzzCA0g/zF3HJpwx7TR/UmEyJ/UNx2dgK4eku+tjuzkPf++Q2LVg0i8ef1CkyQ/fXPjh6778gtx1TH+g6L284cm/MjqhOotD2Ef2sfQ0FuzruxFTk38dSqLbF7jrng3IVAkyICfvIfCNanUhAX/dRAMpeljq07aMq6rwyN9n0pQX27RG0eloiaHaU7R8iryIYet/LpDT2V1x9y5sK7AWDRVXPteWcudn534bxdDtrNPqkyQbWFvHIgNSsHDtiQ/FxH5t9cgydP+PEz97wf2cNUCuKnaTPR/qdfHz12v1Gbjq8Q3cdEZG5Wpa2GxW0NMKHgSnTlRUeOK17Ykqu+bf/UuDuwOpPzz+vnF+yy80H1FV+W7AitAW2YOxrESilQJGJhzWYsS37/mZZBZFDec6O94dL5O00bnj2iNprfP0ruHlGrUMfaqamKSZsB9OW1wxC9Lsd7HGW/kKfEU+vylQ8e+bUHX/4gG5eFFIun07Sx7uR9HpP2TkcrRRrkjY5SOAxwqFz2Jl5dV+fscXOnv33VwQAeCQJLfTMDTCN182/6nDGnFWmnCmLlIXPlwdvLkktDa2a6SLiuozZb9fWcaHpk95NHfPHl9PwlSLL8UP2HypphQiHN7vTTb//aZrHLn7p0nUXkAJDbBNoSdBCoh/l/rSxbyIrC6gfabzjvKU8oRvmdAwC8VU9eUEiMFyhqlyAs32M4ZPsbCKJTwGwgiuouxLHlXwCAjc2frFpb2Gx5kDYZICAsoZlTArhXAseUNofmNDArSRixkWh+2wtnn73fMRce5Dw/LtI32nWKmoiEIH/K0PwqJcF1FRJ2fszkyrenMfBScla9lUZ7cc5OzgVzZ2w+iXt6QFKGcB0yoic1tYjaw3YGcNzSf02NTE8vK/zshweO/uzOPZfUxVYcP6qyR0LloBwXAoyIHF8xaszIEQBW+ZofZUHkp9DUBHXrrw7feddRmy4cHl/25VGVvbVEvUAxDygXjqs0O+YnR1gkbMsaDjsyHFbFvMlDqs5ddvtFL6/v2+/KA04v3JBOL3b+ncENTqWEX8o+fs0+35oy5M0fjq7cOpp0F1AswHEUc86c+1BBwopFRiJS+YXJtbVfePOOPR558K3q8+ed+dirLS1JOaOw+szdJm/4Frq2AlUI2W16kFEiAZtGvA7wvaERUx44mPm2UmfYz9zwyncm1Sy/YGSiYzhUN+AU4Tqa2dDtkWBQdVwOpUjsUDW09tC3f9N3/rPv7n/uvDOfbGWGeOLa2BkHzNh4Pnd3gmSk9LgRAEVAPIJ3quo2oD75D27PFN+r4gtZXvH9f9r/sMk1PWdXyBVHjK7JxQTlzP1jBWiGqw1RqCYmbCIaQkIOQSQ6AUh8YXRf4uLlLXMeX7618jdEj90NmAnX7WW5li9mElUb7o2IvmNyOgpf9ovKhLn7GR2YIMNZqw5Za8K5AD2Mem9fSac1ks1y8c3plRNOnnllNj7x+wWXXAJb/qx/aViKtkWnzSGLxaLaZM2cXrTsx2acPPbMN2+iv5onfqE1qEbsB0sLBNqbCRlSxxwzOvHKsD/+Yr3Y5bweVQ3AYZAk/zoMqkbpj9ZCg0kiUXyXq9x30gwyxnjmjQQy0Aec+oMRr1PdCY5LMMwGUcpkUb6xsRdsGZpBtrQLa3qH9z6/cBkANOITw2uDKEuhzRHb+gMaw0swUVozJyns6VZqjQC8aK5N855a+6Xd5v50/IShf7b0es1BRkvBBKKheCt3WGXB2mOC2AXAS7PqvYdYd1noWeuqbMElkGXMkkzAB8EVfdqqitV6yfKywu9+sPduX5i99a6JtRsmFbu2IN+rXRZEhk6vqegWELEHztZM9nKG/ez1i380uXbZd0ZUdlcg1wOnr6j8rJoZBCGET3XUAAquYnKyDO7TEd4kd6qM7z6pdtjVb90+bMGDL+5/JjVllixMNVjz0+/PLbklmZSUTqufnX/w2GP33HrtjOFrjxD5jVB9BddMt5JgYWajmRmuYriqwMgXNGgrTa+uOaRy5ognd/7Tft88rClz67I7d4uhd5PrZHtcCFiBIzYAItaW2ycqojUCgCDydbsGLs2J0uqyC/edeMyez908Y9jmA3XvBhR7HdfjSgoiSd6sGJgBx2WGm9XMfTw5sXXXqiljHrr/8nlnEi26bmmLGomeTa6b63UDz0Ff3IpIS2ULW1Zk0Zd4T11o9s7tZ98+YvTn5q3/zcSqlcdVRzrh5vrg9mrlLTrhqWKbNhIApQwnVkAxFwsMdKMWQo6orm4YVTGs4fU75tz10KsV5zc1Zd7Z3j20ANO8Ga6W3NOVn3FJzp5aA63YvBENkM2VYgwxS+UonZVjPjP3lN/MWZzGi0F2m4FGisX0dd+/OFuoO7Fg7zoWrqshjICLPwAQnlIrh0AJBJbKKeoOsdPQgl2ZGXPqPTePLDzzPy+m578bwBXI4AMZsTETmiBQDzbyhGnMPOF3hzwt6y/rjdbPLriWAhxB5CmQw6OuDSQ87o8SGhhERSMkq3tX3PDGzec8XYbVJpsJGdJrueWsbGzSMHYcRYCkMm5qqbHEZVCF0LYQIoGtjz2T+e2aT0pWsexTC8EgMbBUcEkrGExahgPrgMc9ixUz6HfNwx+YMXRrYZQto66PIXBYBc1cHosc6Hx3Xb9XkQBZioksElJzmNMLCGgLpCJE4D+lDqj/zG5d/5pYuWaM09PpkBC2JGkxARrMkohIS13MwwFKwvV+oP3htw8cfdI+z9w5vXbDgSq7CcUu7TKEmZoTCMcC79AQ5vz/v/bePE6uqtoeX/uce6uqu3oeM6czEZIwhYR56G4RRfEBitUPlBkEBXkiyhcUtbsUAZ8DKk+EyBDC3IWgiIIIdJophCRAQhKmhMxDd5Keu2u495z9++MOdau6M+BTH/jL+Xx4viSd1K17z91n77XXXsvZLK6rZyo9pEVqSE+rGDwuetTYFybccuI5jd9sf2pfMlw3O1OJX3x61tF1HU+OK9xYl+7rtpmEFIKM4Hvqn40uLwSAlAwMDfaoanOoeM5Yvv8vtx2vBpIdBShTBjtVpsGUpSJqsHbUDYQEFtIeM+2muJp/c+OsEyd1PDmpbEtdsrfXFkRSQBpBPSsK8q8JRK42SDI5pErkeuPouvF3/eHnczmVGixAERvauXnSiwwu1KQlk9C2llBDtC+Y9oIbjz+qftqW+yeUbZtq9Xep9KAzWC+Eq02So+Dnp5z+o/WuWxMjPdijDOrHgeXlpxfPrjlm4i+Pv7jxqvYn29rqjcbG4QHX1Vdl8cbDP91aqHY9bxgCgFS5L48G8rJcEJwGDmk9YI4zttMB1+SpKTBWJ+jZeT/pLeMPrioR3cRCOnI0IlvljQQic8BagYgEOMMDqNI7wkedu6Hgc8smfeWP3zn+wu9UI0HKCWjEaGaxh0EIchwpHM1dJEghTvrwS26bM/bCvzy8JdzwbHfosNlpSyjAluSChUwC+cBHPh3F07YhMyzKMu9tmRJZcQ2aWfijtM1OVnvyOd+q6eXaK1MZ6c4vUw6XGeT2SSgLKDkJiokCOUBF2PGQ21YX+L9e7uETYLsND7gONWyvByDFHZrVz+8q6UhlxCZhGk53jNl/KT3pTNd8GDZ0UV7w157cptIarBjOHCFg24qg0kgNDfBZF/9H7amH9Px5YnTjmMxAryIhTPJ0cQgwhIAhDQgZUmky0vn44w1XnTD6vLmdfzuwdMMJqd4Oy7bAzGTkgOzudTvDO+TsITeBcMZQnRsmhRBSGkZmoEeNDq2rOHrqrj89c0fjac6kHOSesFAgzs3fOrlm7vjtfx5X+EFdur/LAmAQa2Lt4N2s2GeyeHtVkAARQRAhJIW0bYujajPm1G56aFzx0BnWQAYEGJ7rifNd3IEVYgitFTCyUFRzMwRa4vyjq08Yf+KkjqcnFa2vS/f12oYQhgiUJ2B3eJ45+I67RQxBCCmVUlyoNuP4uu13jy7o/Ux6KOUcqF7yE1Ro9b6eStLeAu2Tv67/5GcO6n12QuH6qemeXTYzSSIhfR3vgJ4HBzU8/M5S9gB3nqeQAGSqv8seE9lQc8ykzj/+8Zdzz2lsbLdHmnZ0Xly33C3BpnsLdRfgOSBwnsQiDac9AVpaFusBo+6LM8/7+ZF+MwhweLcxlmvuveT3Zcnl8yNhlgxh+5sgMBvMeV/X09DVTmZJJFhYtlbdclrl9tBRN74tP7+y7uK/3nXAxfecctK551ZSnHS26z/C29/eaAsQH33eDWMP+Mrj5465dOGTH+CERZ2Ro/+zj0ax1rYmAUkkvZMkR8+X/Cwr0MoidyuKEJejgyqtVZe0z4vvxOoE+bjywgYBEL8rjvrmQHhyJWtbE1hwVvcx91ZzcJyZtDBMWZDZun20bnsSANDe8NEgdPs6Grs7ihjM/CGw5U2OqjyrYU0O39iTBCDCEBzKyRpYE7vxLmtm72a3rISwhtIoDOlZ15645g9jwxvqBvt6laPu7k/7ZQ8OQRDSVJKjGQCYNStGLS3Al885Ofr5I3r+NL1i26yhnl6bSJogItbueJ92oHutANasGVoByiZWNoGV/wqxL8cE7ZTCMpUa1BX8gZxRsf3BO5uPOUh43PER7nrLrBgRMU4/uHNBXdnmiemBPts5NJx4T9qlQHtgFGd/TW53RLhCbIYkgk5zGbagVHRGNevsgGeADUJupSKIJOpHhA+opaUZRM10+mH9CyaVbR2XHhqyhRBGQHYvK/jh3wsaFlIEAaYUxFqhCNu4WOyIODM0FOAveQeAG7yJMXpMTjshtwpoSqjHbj3pmKMn7Xq8CmuK0slBRUIYQSZUbhXP2cvNrT0DH+JiDGAIQUYqNaTLsZGOretb8KdbjjptpGlH4QZFDTAdmrr1qYL0pnekaRCYHbOAPcgX+m8d2xiQY4wumvUz52/EgtCcRjOLw4yn/qt0aPlqKYTDL/WDFwKqYIEXNZhyQDhGEGAJleZkmtUuMalma+iIi7bSsU8tk199q/aStmfqzr7zGzmh233ZZ5/VPKbu/N/fVnFR28vvmJ95a4sxd0GHcdipPag1LSutQEyQUjiZrCtik28l6dZmzvup3UkxBmtSRWZKlg8tv3H1vV99GvVthh/0m5sF2hvU7HNunNpvTv56mgs0JAkmryDx8Fnt4rPs/9rZBEKHDIWo3vlQ+7339jiwCX10hDd8MQjCcFUNb0Rhr51hAMCPv15VHTYxzs4oF59FQKuDc0ABYcoBAMDGjLs1hQZJN2t0aXTkPDOSIMtSGFPYMWNm6eajkwMDWkBK1oBSgNLwReA9upnWgGlIBoBYdScRQX+9seu/Z47aNcdK9lumKQwhNSgb1UAsoBQza63DphShaJE0iysMs6jMMKNR6boM6OxO9z8UhhTCziTVuOJt0WMOSN3N9fWGi19QXoYmqCmhnrt97tcPru38dKZ3ly1IGNkgKiCEk8EKEi58wewFfrCyAWVrdoM/CEI4Y48amoVwKzXKPlunyGAn2EoId9ocw66L4vr53z791Zm1XQ2ZgV7bCWZBKqMXGP2eGzOxAiklSGtHB0ErJ2F14w6xc0555b1rBkBuJ4WY86LgSKyDOG687qTK2dXbH6iUHxSlM0kliGT+36NgEuH8Zc1gBadG0OyN4vgBkQNhiyEFCdtKc5XcjMPG982/6dr6uqamhGoOHJrCj271C2UisTpTwB13h2WGmATndt1HGiCFh0YJZVuqv2DGCdPOvfcyJEhljSSJgRY8cffd/aNSrzeV2e8PkJCSWWuHHc9+PTqsXxYQGiZ3nJVJEIEldIYzVsoe0KW6x5w2emfk6JMH5eiLcu57U0IAQEpWTuktPPhrO+Uhx/ZgXPlgxlAqM6SILXaGFfJutK84FADhSIAF5zSxoLVtGNoo6V/yl/frzvo+6tuM3MyzQRCId5izfjUYmVIE2EwkCGQAwh2lIucxOAmtG2iZnWesbRlJrVOl9rr5AOCwPD46i9kzhOfh2a1T+nOAiTHySkAwg6pKdsyqiKYjymbt+iz5gu9OaUxgFmA2EDILBnIRW8eNzpHIJRAJR3OMXPEeCbDdwyozoKUk4QRJ4Vy/FtBKwNYMpQFbKRAUU8R0RJQa2+1Hf3rCiTNq+i5Hf6dNRAYJQBLBEO5WIUBpzWbIJBTUivWD49es2lH3yML3an+4dMuEX67tnvxqLybADBcIrbUmRo5nHhNDSikzyX57am3/Ec99mb9EBM0cEzlleiyh77jh06Mnl/bFMdShtXaycwpkaD5T2UkWtCEEhaJF0iiqNIxojWFEKwyzICyJtWatXYSACcxZ65FAm5Z8SGhkrhczCLGEbv7qyTWTKvriMtOhWXsUHgKE99548BOBmbUhicxoiTSio2TGGC2MaI1hFhY5ZHwGCwo2cDiHj8+exnZ+eZy/tRIxQQT9qQO6flFXsW1SenDIdkp/DjoKZElQzrmjCOBQyBShaKEMFRXIcMgUQjAza2dPEOXSVt3nKQWJZCqpxxV1lJ96cM+d99xzfqSlJadB5i5nyolGq6X39iUnXJs0p1dAZ5yzg2lEPkW2ocUAlBhShbondOBNc877778tW/CJtf5UWTyuEWuVyx9uWjXrwnlnM8KP98jxkrXKkik5CCHAZ0TkwwyAm12SIGI2QApgtpWVIqaCrhGDQjhkZ9JpG8iAyJYO/iMCnXMenjByXoedAxN0xGDFyjANoyr9xqoJ5hPnOjzjFg00On+xvtlAvNGuO/fOi3ZGZn02k7EUCJL9z9UupkfDuMwu7qcNg0TB0JY/v3nfVSsQa5WIN30kIAQBLx30RNmHcUoAMqBJ7JWLiVg9EbXzigVD3ygQvUhqr6hxMwdXy16zBjHJngGF9dtS6wAAAyH2cAR4XCI4dboAQft9TYZwQq8TUJxI5v6J0oKZXYjciS/K4oydckvAmDyw9p0bS8ztsDKKiJwrE8hqoCtFHIlGaWtqVOfGnorvfPE3hz28bdm8oeD9+POvj//EgTXh2yYXbZpupQY1PEEM95m7QIYIWR08vqjwulgs9jCQsLwfaEG9IGq3X5q348KJpT3l6X5tC8Ppzmsv89dOSU0koJXWocKI6EjWqp7usqe7h/BSRontBRITqkutT48q6D42ZHXAsm0Wrh21d0fYL9mFl2E6sCigh4+JO/Y3L97Vc1FdeVdVui+thBSC4HmuuriJu0mUgg4XFouOVHWyY3vhgwO6qN2yzZ4IBieWFiRPGxXtP7mEOpGx0topB/I4UTSSbhxjm1mQowbt0bBaf37CkXXlm8+1+roUKDCAQ8gTjHYOgVC0RPakS9E9GNqYTGONBnNRhKZWFKQmlkR6KDM0qBlC5DO1vH/IECTTA71qZmX4pLLkkkOI8FprK2RTE1Rg9C2uEWO56H7qnHD+MQsG5bRvprVD13IOG5Gnk+DqJvhfXBDY0j3GlLKQ3T2/uZ4b46tbGHCUs5BoUqhvM1bd0/jk9HPuPEtEjUd20RjBytYgkaPvSLlSJvB0wYM32Mm4vaOciYgkCx0a8VDIEIkQDBCzQzgRyEUbHSEU8uCLoFOvH4wDo7mabCMSMqozb60ZM7jos68m7upC8zjh47QOE8Gec/aPD/xAHnhLf7pQE2UEC3M3gT0Pr3ZOTorqnVSmtty6DR+tpRnk9qjhA4KBEsu5xQQphOa2egNP9cu25nr/pxoaADS0MxFUPN6un73tyKsmlW399ODAkJaCpOe75o17aAK0AhsC1J+S/Wt2lL8DAKiudu63Uk6w9V2PKFe63M2ABAgsvWk/raQgKSKFElQAbRvQEJAGY6gnWmjbkgHQoz9b/8mJpd3HZfr7NYgk+9xf3wKPQwUR3p4as/NPKytPujy+aCXhNThNrpjDxIgxE734/LX/ddynvnaceml8ZP04y8po4aKn3nvFgLCG+vWE0p4Zl5647VNEeNINGhot7eqUxaeEa6IbziPVxxBe2cXBFj9ABKW1DkeLxcbk+PcXbag+76xvtb+aV5P+sO2u4y6cWR66tdLYWGhZNgsilwRE/vfzSR3snCpKk4X2fOJ+Qs+Zc6lZW/ji+cj0sEM1QzZ78m22GKxYh6NlYn3/hBXt6yvPveD/Pb8ib2v9z9O3HvO5Q0YX3TOqYGNVOjnosEMo++84MIIn3KTh7ZTRVpK2BYrhWMxxXjmwuv/bleFdlBnMJRVxIIa54UuLwlHina7Kp97bWfqz/3lt4uK/3X//IAAccvI50RtOX3v01PKy66eX72i0kzs0YwSMTLu3ijRJaxdXih4K1nW5c8buMMIodcOt/alxl6bFlAIg48+LcE7KTj7IHdBRkbayVXfhocffOynxU8ynbzqcWFedqr3RRnOb8W688fdTvjzvS1w498FuOUFqbTsTZiCQZp+p4AVUzq9Q8wJvtsQRu+9IDiPgM+Dbfo0AktNw8r4jei7scCRkVKZXvD9m6LlTlibiG3OzTibMBMdiRxe8ED78/j5zUgkpWwOCoF1qsBa5BhY5QdYxZjPNkCxObnq5adrlz8dzhiP+75dim3IrjpGqAAZrhMihwOTSYNw58+9ceUr15+f2fGtaWce1ptWhtcjK4uYoxDFDELQZKRQDQ9Fl3/vlM9uYIYB29xbqrIYEc9BqLuALl9UZhoAyCirkzsHyZG9vwbM2FaxYtyW9hpkGpCBjex8yA5tXdQDgA6oGLy0yuzmThoaAgAPguUHNPXtkhVyxtfx7l8cXrXzvL1PD0z6zJuNMJ2UpbytbY6GDmhIbT5hy9Ldrpw4+Iq0t2vfI8+txAjN02Oyj6pK+MwE8GYsBra0Ot/WPv+w/cVTxwHQrldHkz45T4PsRtGZthsJi0+DY9X9YO/0T37ju8c3cBmPhwno0zKrhhdWd1LCjnanppXv+cMtRu06crB6Pyk2udkVehyYoZEIErVkhMDzZ2gpJBPX4r94+ojo8cKCVzjARCZ+kSlnXAWatjXCINg3UbnzgzVGnfO/Gv27jtnoDOxz924WrOsnVJngy8atTPnX8BDxbE15XZmfSXhUbeHs5oNni1MDaSlOwYiKC/p/rGydWRtZ/ViUH4IjWs9/wy0noCIoLRssVO8beMPfcV7/v/OaLfkuJ6P7B0/6G5wB+fvGds38xe4y4Sg11+uPlI84hkCJYOp9nG3wJ4hqxWfK1+7+/bty5M+4fjE6+LGORImbpCa0gq5wd3MeBM5Zl0jbs3sLDrpp50T1LV8cbH5hz6R3msnmXWc5nOAF3bbyx9aAL77JIWA90iUkFWmtn6IFGHgHJ4fjm/QAFmtAjLzuP55DnIuyWTllYiHOxSPbyOaEiEW1UZ5YsnpZuO/P5B2/ckqt9AKAZEnGyF1/8xG29kTlzVMp2mgVMfgbtD50FNVw9eUEAzIKK1TaU6/XN8Tg0YomPlIarJNdUzoWQ3EPI3/pMQqqhFGpLMp9cNP+o7w0MpXdpJZTWpA0Js6Y8VGtwcmpxeN3J40v7a6zBncykhNOXzeM6utGImJnNKO1KFz4BMLCwXmBHe64RtFcBaVdMyS+HCQFxNSWjY+S7O2seX7y+7Przr3v27d19zx9feUp1afidRpVOErvUI49g4XZNdCgk5fod5roHH40s8IYmRurZHNyUyDh//ulH1zxw/+opRebMVNrSBgnhpclOEiEErCQVh61jgEtNQfMs3VZvAO0YV9J/enGoF+kku36Brnglk88iEAIYQLV+bVPZV75x3eObl94xx6TGZVaeWx2tbJ0ZOqhp8ROv3j33N0eNTV6Z6utUQgjJ8Hxfg/ZMzrsgBEw4OkTKaR7WE9COMUV9jWVFQ7D6WIHIHd8WOZkRgZAS1fTmltKrv3fjX7c519Vu5R/CznU9/cbjvzz6yk8dUPOAYW/SCCq15GQpfmULYYY5Wzk5XnkHj+3/3KjiwWhmQCvhYrXeOCj7Y0SsQsVV8s2O2gVzz331+8yQSMRATQkdgKmprbleNrSQJsI3VyyYPf3gqvRn0kNdzr/LuZK03v+aUHsItgCQWMVgpvJzrr1hKFXb1G1OL2VlawKEV7Z7lAfOC4QE4XSAYcleu1xL49A7Z577yw3L5l32ktM8crUN4o026tuMlfc0Pj7jrHijCB9/X3fkoGmWDZtYS990yKdXBIcdgHxWXKCPNjJGaHgvIgWyJvJpoEzBz6Hsn/lYstYAUbHsN8oHV7ZO39J80d/+tmJweKBlA3Gy6y5s/cGuwrkXpNJkQwjD8SSD72jgl6LMOYGfFIMJygwZsnDo/b+svPerzw37jI9EY4yzmS1nYx17+L0AqUwaNeam0WNGd/1I2VmrIgGGg5ylgcwQrEFLgR3oID9T87BtZtKhcESu7y7tevGDogcdSbd2hUSwgxkoMb3Whc6+VC7LQ4eLq+TqHaMfmHX24nOcTjokquvJy7AAYNWqVfKg+OrMwZP6ZpcXZsq1rR2M1Xfk8I5jZkNIiFB0w1DDb3RTU8IEGjTDdxrJSflp7jxZ33wpJ9Uj78M0ZiJjse9y4dGJCKQtCyWh9KS7frxx2sXXYzUa2hlgKjKmH85W2mUlMnLxRwCklVFYKLd3Fb38xatffZZbIalpmTXSI0ysitnMcfrv/1d28/ii7vNrzV0ltq3cBm5ACCgXRst9vxoco8WiUOZ4qBSYsu65vk6BYwKqzcKIWNtT8uZpV53yOPNiQbRsxCmrg5pWW851L3ro7ftmXHNgZcFhmWTSUcfz3ZpdvrIL6ou86ZoG97oqi1OfFpxkCjggMOUgLywNQ2zrK+95bX3ldcwQLS3geDyRPzTEjfF2u3VWTDIn6M6fVH5rVGHvJ8plb0hrzg485i/TyCnqhgdbxDWaWuRbif/ePOW82Tem5OSfDmmhHNI9+ScV08i8NucPBDFnuEtOjHD42McO/tLPT3rrwca3cgJue6ON+mbj7YebF9effemx7/PQ7b2RWWcOqiIQK0WuBu7wZlzgneRsScF7Epq0fTujwJ2m3QRx9rudjgEBKWEaRom9PlORevsH6xZc8JONINcyJxAEL73DRJysaRc+dGlHeHa8Px1SxJb0DXOGuZ5ToIvs4dLMgKTCzAa7Qr/3vc0gYGbso+exRII911y/J8sOF1L7XE+GziTZsocUB3J45TwOb+dLx8fMKZo08TBOo5Mxk+aCamPD9rIfX3/T8x2e4peniUqOsygoR5BcZJkMTl2iwyGD1veUbvjWveWXe4pNzrRW7uwzt9UT4sCYap5RXKDZ6oWbbAASTnfdlZOU6YyFSnPncT8/+ItrrBk6ddOZD7NWbAHEmll5JTgJSCEgTeOXoVLROy6dtCCFcCpG5ywHE0MwkbK1LiuwQ5OqBicBWE0EdfO1l5VGw3oa2xbgiYl4F+VnfMyaitCVjj7JDMJCJ/McacXjcd0yC/Lanz679bMLZi0cUxQ5zVaD2sHWOJcdKlzqVwCnbG52+nCx2DcLQvjTAWzZYB/Odnsg5NeIGmaxGMgUPUGIayysN4DdjiUzquuJiLgrOfsJFoWHEQ+xR8mEX1QF6YYMr6/R0gz6IUHPjDWHIuKB6VDp7NREXpNEMCtZUGR0bC147LLv/XXbpddDxuPYbWLjGM5CfOW6Z98++r5ZL1ZXFX4yPdSvAJIj+aZYlj3CUMOw7JY0mlmck3zs10Wp1auFEZLMrJFvBDki85azb6Sd1j1iUvX2gmOfmnHWz2Z7mG2WARG3EWuV7Q/N27ltwX98sSbz4hXl+oMuw5SSHUaQ4lxEOw8XQc5shzMFPhL/XnKwmzky1z5bnhAxg8hmaVA0kjFGWcuXjUm+eNIHCy74CTezADTliOE0txmYd5k19fx7Lt4hZ97RZxUr0mnhJELsCFuwzpnmIW8CT7jGlM43USFDiZL0u/NW3PftNxDT8v96NHdkOoLwp7r8J8BZBgd7+D4RMQvDMXoUEhDu/5LBEIbX+2DN2aYkclg+YE22WVphrN5R8XLDpZFfO6OqbubhM8oM7ToaZ6sdD+Nz4S/Smtkop3W7Sn769NNP92Fh/V4t0jNDA6PBGb/h4zl0EAensoAodpjjQ2vHT46umzYl+sEB00rXz5pWuu6g6WXrD51eseHQ6WUbDj2gZP1BU4vXzZgYXjulmDrCglUeQZ6dfoX7YRJJ2MmB8d61JJOrSsHpQuc1JB8aQbCfAJL9SRMbOrGYCJzwYJbdrep6YgYNZEKvaISc4z4nmA1z4yBvXLfFvfYT564tLzB5tHakD3x1Y/f8c/qngsVgysCmHmMJw9HF3eN17ahhZsAWRa/ZXJDf5/RbMw4+L8AgjHb/6qzVMWIA1x63elQ0zBOUZQUo7YFBIgf+IsuOojsTfZ4ZtHBh/V6HcBYurBcMUF8q8jREITwRVO+e8R5ZPLuLm6sTFE8kMmXW2v8qVlsBYebGOd7DoEP2OwllZ1SXmDK2s/DYpw/88s1He5htNrA77g7czGLd/PNvmzz06JE16SUPlWILGSFTApKZhEJW4T+LvXKQY7z7r2nkB1QKZMNekuuMy2oGFAuDCiLCqKYPdoxNvfydM7d96rjVD33bgULilNVhYCbEWCLeaE88b8HXOozZd/boak1sCRf0zQ5u+BQWzgYF8jIHCZDQFArJMuu9jWPTr30fzSyQ+GhavxALDXICTaAJPgIVJstDZGbf4s4jZHhTdBToDsOxFXKfr7bD0SJjfVfNpqdXFZ1N1G63tMSHFVSco0fqQUWU/Q/gcFjIjoGinkXvjH2UAWpZ2L77e+sGqbIScwaU5cDtHqEWOQItPvHfspS20kpbaVtbaVtn0rbOpCydSWW0lUprK5XRmaSlM2lba8W5LyZ5A/H+ec9kaIyqjkzyfqSkQJWC7bB/myif7+6Kk1MIo0ZV9wBALNa816BGBN7WnXnfssxsh5lysUdPUMf5ndxx3Ux3ZyFxSvpTePn+cq4iUNI2MZAUmwAgtiqx5+ty/3xn0tzWPUDaSULdY0iQf7hnE9bAzXAPYKt7c4mAFc4OZnK2aeoCt0II2TUgeeVGeyURuGFPe8KDKHbUMAHcnQm9M5A2QXkxlHbfONrDiI87avveA199rjT93ryIwZI5m2LnJ4fBgJdljBCIhFS2pbvl5JqOSOOzMy++J+YEXBbZFJMcUZhYq1z2yM/Wbpl/6pcmWi+cUJ167YkS6iAzHJYggzSEIiLlZLDZaSv2+Hz7osHMntOvN6VCGiQUk6ERjojCAikrsW7XqNQr/z3N/sth791z9s23Pk1pNLPwIRCP3kXElCBVd97DN+wIHXFbP0ZpIkUgQexbGLiZNHPuNQaFBYgZUnCZ6KJR/N4VryZu6XJGqOkjadOsNSkPl6Gsy3pAf5YR3OTe1xTucyJftck97EROCwQarLXWthktNTb0jd3+3DtFp3/7xy9u0j9oHlH3lVkR3AKAcg5+BgSDBGtRGEG3FX71+l//qQO8F+3RmPOQwoKLoVU2E2Kd5bB7L4E/6ciCiIUgIRyxGRKCSAhAEJEgEoLcSRlPzy2nAZtjq+QElbCgqB9so0ZIEEnNyMmIfVNQfwZWwigI79O+8bgSrIy09nhRLhUop0GWxYt8ofPEapfaa9kRsDb8SbPhrqXOU+cQ6saMS+7LdXlzAK+91bszY/GQIQNngD9okauRl78sK1NIUE6koOCMIwVU6wgQUlWXVAwEP3dfDoJ3Ng5u7R9kFiSEQ5oaHmTN3SZ9I61WaLSwOGD1Zf8vJcs/YZmHTtUqrUFC+IaHLibF/pvHATdG9sBsobXSPTQpCipsnXbxw99dE6ebOO5zUpUf4JubBVbPohX3Nb0E4KUZ591+Yp+uu2IIlacmQ2OjGR2CVhLOaJ/ywFrt1OIjBydLEmkoR52DiVkyA5KhWcIwhWkABaobEWv76qJM54KxySULXnzgxm3rAE8IXeeU8/VtBhKN9mkXHVv8Bn/3tzsih3x5KGNqcogb5NUtnCe+7pytKucPXLqPihQIo2Jo9fwV91z65P+VOPi+LsvWNshjzmWbiyTc8t0ba3ZikB9wc3x1A3Ql1w6dibXWAAxpSgpXi/e6q155amXZBVfd8ML7ra0xSU3xEe8JeW+fx5ih7Kiwow3ADBGGaRZtZICwsF4Ae89iHEUXDjwu8v3nKCesMws4uABDQXhZILsUJc7xZPb3BpFbS/nO0z70YYMtQGd7Wz29maRmYQsShvIOrIA5pq+GwApdHf37JFZUvcqxngmHUW2QnZ1A5Vx6p99YFsOHY82QEgEWepAaEki4AGZoRfrDVWpkiLwbnW2I+028keVPRdigIH3QV0/0y4Isr9Mskvuc1HgBOW2LNIg1EUtigd10sD5EsCVixFrFs4l5vQd86aALMqJ8YQ+NA3GGiAXxbmVe2e8+Z8F7CEBxD49iHSm7cdJlzxx6yNB9V/zhvqZdiLFEK5xhcw8LbXa+wdtxegHAC3POu37KTmvWaUOo+GyGSo+2QrVFtlECGwa0VpJlGIKkzs0Usl+SyCDAIDIkhGAYyCCkumFYPeuL7N7nS1XH7xu3X/TcrU8j/YEXZJ1rCrINnLsaJ3vaeT8/cgnP/l1XwaxD0hm2BWlDQ+YR/HVudz0bgTyXYoBZk5RG2eCqdQemXr16bTMLoIXxEV5SZlv+Dr88y1r02Zou6ZVYqxyKns7WVOTDQMKQ0iAKR6Slo9g8ULJ5066SX51wyam/BOK2Jym4+2qFXMeLLNErh4ktCFACqRR6COC2feUTQ/h9Cmh32jQwTek1gEwzQhQKG9kurKeUBwzfjxq+s0eWohIYdhGApQyUVCC9M+T/rYFMQR9JmRYCBlR2XiDI4GBoLpBpErp3PANvILF6jxhkQwPALaA37hUzTdOGlQKz4CAzYo89GgDQylAEaBaQ0Ll8aw6ojAjYYkf3rtCH2Wd1o8xCQRxyjmCRJQS6uiXe2OxIKVYmbVtaE8OltJM/iRIQIAOD2RLbd3YW7Os1zZrlPMnJNYWVIZOkZvZ8TbE3pwhj77WGM/n13oONL48/5/4fpIuqb0xmDJugnKODs11CP1cZNnobRPZs6k2HbCt8xH8mC4rnzrqo/vJVd9MzIDdjbG9UgKc162a+iGHZAloL4BYCbjk8du2EXj3rqEGUHqmN6CE2FYwXonxKlHepHcFrdzv5hWIwUyZ22oY9OGRmBtdIPbhG0sDyIqNv0SGRZ5ckbksMbAKwMj/Ikt96dUTG46QIwJQLH7xql5x+U69RF1GZtCKQofNOnRxVzMBJmtV4YLd/JLmCN3Fp+s2L/vzgzd2IHS6RiH+krZoNCRN+Se1nptCcFTLRGhAyTGaRG4Q4hw/kbz9GCF2DhIwd6ertD7+4IxV99P4lE/40b16il7AUP2iGGC48ng9hacoGN1dNK2BVxG5a1p+y+/fpCyacB9c1kFmHUsNhcop8RI7AzCzMCG0eHL1x247iP9m2HoQfSrVwOt4ktPaKL81EcMWAmd0kPBuRiA1AQEDboiNqLd9gP+R9Wqpwer+mrUNEFPVxVJ07EEEMXRAaEmMr7FMI+CPH9tbtadfUSLz6vuRx0KlsuU15gSMguOMjLTOdXykzMgQhbWKSQajeYae4bUUGRwybyEqOBrA6MStGe9I4bpkVozgSmD7aGF1RJE2VhqagqpFfTfPwBpL7z5YUlQ0wdXEOmT3QaHeUO1iVFyo5rcKYwYzVC1vqRXwvFU91dT0xt9MLv9MHVBRr2H1QRGwEGUZekml96GALOLJ+9W3G5vsbbxp9/h+PUJFjP5+x2CZig8kjtg+naWXd+tymlJ93sDGUTquUnD4lKYv/OvGSp+ZV20tvWDq/cZNfpre7TgxBBa2FDYIXNqhlRBsBbPRubXMMoZeNm0dt3bUVgc4FvIBduHb5yuqazhkHlFD/wntu6gjezXe9AIuEo36WGDnIAnHMuuCXR/SIg3/cEZp68oBdAFgp7YjqDB/DGO4rFkjC/CaHUMVGyqgcevvb7z7wzYUePIGP+GLWAlpDMyC8Di9l+csMZmGEqcce3dWxs/SvA4NqiyAyWLNm0lpAIKNUhqTsEaFo97pOrNo6WLv2mvjjnc4nLPY0SPW+eHPpnHQa2XFT5Mr4MSPjBJm91dcOZUpzaD1EOAAhBPoRrMHMygxJo3Nn5C9HXfTm1/959xtE9Lveix6c/i6iZjVZKe0wPDhnck6DpEwOoCo88Pnrvnb8d4FEb9ZdIne1NdcbFG+3F9x43FG1xRuPslNp7XRqczlF2QaUDtAns+V0tGzioMLWDJEIe5mtj9W72bFmqKKClDGpSh1PwHMx1zl39/e/k4iAkNF3eNgYhJWCdinaOdpQvmuP1sJOOtDJqpkOpvpBumJnyt64UxaIGrZUQPAh29XVzBw2U6gtTp9MhEeZaxjxvTXI2pkI/MbdAycSDw3X+OYss9vcO8925P4z2llxM4uZq5sufAvFU3eGDz1YKUsRPF4V7yn1GCHsQLKd0j1cRUmz5tIBXfqFugun//S4zN23P/BAYx+8IOh5jsXjGog7CaSL66KzmtDQoONxygDXbdztWdF+bwrAGv9iYlqicyGhZgcjEdN5+Cgh1iqAGLwgO/uc5qkdNPvbm2j8xUNmnWFbGSUoI5ikGCnQekE1WFNQ3pQJg+xoiI3Kodfvev/ec36ew0H+iC/t9Un8OOsWjEq7zQetzGjI2Lgh9PTcS17/8ocIKgKJGCGW0B/GOdfbf0xZHY0gLuxhuSRcGKgB2NNLtdANxpaOrk1bIafj7Jb57NHKPJ0/O4OSAvvISy+dY95xKbCwv4gb/DdzBIrTwk7ydCH8pDQo1rFsDiGSJGycQC2Ln7biceiFC+sl0G73p0NLgNBxrFIM4SQvwiWYs6sZY2VsNa64p/YLR5TGifBfzPXGrFk1FIslNJHDj21pqBeisd0G6o2jJnXdUhHukulBViL3hvnP1YO8pHD1bNuBlhbwD38IXP7aabs+Ubt4vSgyDmadYeHL1gQnvZhgD6LIHDyd0fwjLNyLh2BDg2ZuR2Uk+UXiQR/RYAoQJXIsDLO3uaUF3NICIkp0nXXfzHdEsVnDGcWeFk5Akh7MJFVqkCuiQ19ovrr+eiCxa3eHk5N7QSAG/sk1nxxTHV33Hzo5CDgC4v5RHBya+PAwQl64eDaR6D34SzPPUNJ8pcuYVatVRrvd1+BM2b4xA5yhZ2RspbrElKpBY8JPnqZRX5108cW3Ts48seC5+2iX/+81P28ADRpxyjV8bHd/oLmZnBdoNw+yuVmgpcXpLAxvPjkBtrOa0P4J28um5170w+nb1aFfW4uaC1OhiSUZRYCVVEQkOUDlAvIcdkekogVwfk12JCKNyuTihfesO+OrjR8x7YO9LYEAFcijXwemdKDZUdGGsrgVEodNNTBttu0EsuFZzY7b2jnWCp2vJ/AhtiaNpI3sj5N7OrW2+xD2ktkudEvJ197Ha1NKzHRtiMK2dtSO/EzPUZ4T6WRGVxUMzv7sITXHiCNefEE/skdbG/Li9G03nTq5IyVTNGp9Lzqmp4CEe9Auc390dfb+uLzUvmTByxlV+E3WfdkmLAIuxERggrRSPfrA6pIrn/3tcauI2u8IXkA8Do7H2/Xp559eFj9p3bypZduPSQ8OaAgh2dOedXFbziYGDobNzKjJIoS6FZKamlTmtIPegwwdLJDWTCRyTAGcH5ZWMqVHFw/Mfvxnz5xM38Zfd+fV1dZWbxDF7d///IhTxpRsPSIzlNTw7HCCXUaQX8AiXwSszT2c7MgiyIITwSmvb42gDq0gIjttq/ElfVWfOyh6IxEuZa6Xs1a3U1Mid7ihuRmipcVRXnvtnh03ji3tLrcGbAVPG5cppwEKHj7UYHyoTe3Ss956sOmDWecUfwGy8OkuUVfMytKQnjBGABvJn/ALuKixrymqQYAEW5yypU4ZMyYlxaRf9GPMt+su/s/WIt78wOq7v7pUB23MY5zNTGeuYsTje3fcdbJjLzBnM+OaBs7a6wCtgGw+/86GATHu/DVU/fnBwglFlsUA24qIBYgkMzmbMicT0Hm92Lzywg1SmtkOhUNGRerN1w8ceOzMxnZWaG/Z19PpI0L9yjZlyJc9Dw7GuiLfJJmaoJjXgGjNng+Tv8cvOOFvK0cy04dtxQhPgsDYtwMtHvec1F9c/7n7Zi4dG4kcq5JJTQSZJSYwiECKWZeb3WJ6RcWPmFGPWAIjuaw6Z0G9JGq3X5w35zfTa9dfkkymB8+9RfYIsXoI4hDLkKY9mFIdybTu7E5FNz3Y1vuruxKru1atSjABeKNjQtuk0p0d4yKixlbs4pjkwze+fRBYFOot+sjx+vY3Fhxav3Wg5M4XV1Uuv/mxTcnW6yvH1JhdJ9aVvnvNxLIdB2YGnPl+9kaj/X8rmDoxICRsBRuJLEW8zYVbuvvlS1xdeCZxv3/mZnnkniA7oUR24eBxJT+fWH9++yfi96aW3jHH/NPWZaqlBYwW0LIxc+TcxnZrZn2s6LCxK39ZInZR2uNbUACjpGC/2eWWVWdt6byhiS3dRX+eVlJ0bQF1uweJR1rJSmoQQab7dqmDR0e+smj+URuJ2m/wn1cCwuXtaiLoeLxdv3LPkdfMqt56fmaw2wm03h0SHjOEA8ysvwtGGN4wW3V/4yszzr3jCypET/TQxAhry1VFIldmn3Ik1ph09mUM0mh8mpjhiIKrjB6yDU7KaWP6DboqbI3/Rs3FLyw20fVkKW//65XLv7r8sgRZI7Wk0QzazcQVIeYNCZATnAPr/HpElo7/zeF9xphPXyGr/iMtq2cnjWpYtgYs2yYoCZLSEenTAXB+hIw2rxYIVj0asEOhkFGRfvO9uqGn/uOZxF1diPVJJBIfm6wWcAbIfAWlgBYxBwUTCBC+nm0Mf1fGuq+JLRnamxoTvvRwYKjCGdeD/hB3eWGLkx1t6y98aFpFyXHgZJ4AirNvpRAynUrqqZXdJy69/7ifE738LSDhYJU6Jh3YoIaFSCjmdvsv/3PkRYeP7bjcTG1GVUSEyDTK4bBxnRcjSkA4jHXbx2SkUX0rALTEwS0Oht117F1z7qqrqvgu9+9UQkihMVy4nQFo2xYhexMfVtt79qSyorNnlm7ovORoDBWYnaNrSzJhqXqR7k9pIpLsCQfnlOgUaC1xzpxUFm5xKoD1O6v/Oq1qwKoxd5pas2uqkmubKASJdHJQTy7fMeuxC1bce3VN7OK5lyUG3MPN/ZBl+uKLP1F7VcPb8yeXdk5PD6Y1CVflPXgo56m5CUgWoSy3uKkp4R6Wta+898COt6YVRw5Kp9OusmAOwOo2/7Sk1BZ9SI360VsPHD79je2lPyNqXw5/xwj86kf1U06c1HPdtLJtl5iZ7VozBLnYRBanDSaZkm0h6X8XbAFX16DNePu+xmennHXbWVygf98j6wwoWztuHCJABUJ2Ugoj+dMGJQ6d0gyCwGxz2pIqjdHGgDn+aFOoo3vt7Td8b/ZL74yanXo9rHuWReyeN0rV8vc/k7m184cJynB8t9khI0FKALhkDsxFE66sHSo8fGpGRA5Py8oj/kSFcy1ZPjUdqoXFEmxlGJm0BiAIZDAkshbseRMyOW2woHIYgtKTYGbbDJlGefLNt2u7//jZV/74q60fRZGZfcJIydDBcV34vX+XZeFuOq00/SuuhxyTKoeKJeBJqmU1bT1+ptj3IZGGeLsiAKs2lj48uaKnZVxoZ6WtlPPye41e8iVphB7crg+pEle//dCcye/uKr75jK+3LaEAbfC0iy4qvvaEt6+YVtZ5Q8jarm2toTQTWYoDeRZYaytSXGr0prBg3kPtOz2zQo45AaTliqJbRxdXfXVitK9MZZQWIJFrtkNutehkNOnBHlXIPVRaJGsgBJStoIa0UiASJITnwuLrQxPDE1jP6ZIxQ4BlMKq7FYAgevbtlfcdsnB0ScEn9cCABgnp6pHnjHQLKUVmYJeaPYqb5jdZB+089bhfr+sOLUy80t114fGV46pKe0+pjW752oSizvHpwV4tHH+EQHXgQiYcgCy9A7CjI+99j0kgoTb2zfnNpIqK25HayiyluzeCjT8GkQJrJWRyiz6oKnlOVaT7rLUPTV/Rn9TvMhjRAjElaq6fNaa4L5oZ6NbMrpFEVkMFQe8GIuaMqBDdqM4Ab/lphvF373A34K59uPGJKWfdeiYV8iM9cmqEddpNrwOyhZ7CVY6bLHzqEPkNpWD8EgSw4RTeFqchdJqrDBhjDpSCDjQ59SUpe7DNPqj3PTO2vfYSsTMy+P5f1z904Y98u2923HSPvOTmcdszU346iIqxj5CoVQjVaqO81DZKwRSBrRmsbUZGOTbmgGC4G8YXruG9v/I5J0jA9oSFbYakUZF8c8WYrsc+88YTv/nYBlqnJGQFEo7akj//6Ao5UyCpEf8aXQcOIgZBVxEOSivy7lXhRn6a7Are7Jp1x5ybJ0ys/hn1b1defwI5eCYDbAs9sEkfWNZ3Rk247Iz3H5ixQtMhK0ORsJ0eSoVCxitHTygdqOPUDihlsRBZhXMveChmlpKMzmQ5v91beSsAf2KJCMytMRm/LbH9hEOOvn5c+Zjfkr3JYtec1dunvo+a2ywULCWDkbY0E7lR1LOGIYA0eTOYRAH7ct+nkQjsOj8LQTSsSEk4NK5NfaW/mlJZdbLEgK+QILIghPsPahCxzAx26rpI/8y64rLbx0eMzDFfoP6QsauypiQJZPqQGbK0lE6gJS9R8+htgZYQaUaeq0D2+bnZ7TFNkxcs+PzQN6aV9MxIp4ZcyATIz7zJcQUQmYGdqop2GUaJcTgqzMMdsFpBZzLI9CtHfSxPF4SEQ7lwkkRlm8UVxpvban9/yYtHvcX8BZ8jbvyvdnkg4B547m9OEZx5tMc8sErZlk2CDfY5t8EoSrnK0HDnHZhHzBed2yAI0IKIwXZKKyJ3XKeCYNSUAlRqRIqnV6YHJQE/4hY4FA7Hg0yxKBs/UHToWV2qGsTamTrUWkMxk8MGIrctYOTMrDMPa/YR+0luHsMgrz/u+ZTAUJEIjMrkspcm9D5+5qInbu/8OAdan1onMcxtOXvau34x+JckttlJ6Oy0ks8UClquS8Hiw33NhGZuFjR326/f/lam6cCKoSMzg/1KCCE165xeqJPpssgMdqti6pUVZeFDYBiHAAKIMpBOwRqyFbMztxsU/PY4vIbWdqh0tLnmg7JffOmq51d4WW0ggCj3925fNn/2pw8fN3hGpmeHBQjTDbG52mcULLUp64dM2dYXBCtDGFIpdo1MA8iLmyX7FuRgifJlAkDuNTVD0BWfeGrVfX94aWZN0fGZgUHliA4N5+c6dn4kMpmUpsxWrg6LkBBUaWtGZkArkCDy8SfKmRHyH3NAGtVx7WLSdtkwe+dEIiZfTSSSq48/9orKwsxzpXI9e43OYdoq2WgktWZOJ9MMSmuXFy/YGYSVWb0PytVlIUBrpUMFhXJT36iOtrdHXfn6vHkWRg83fPxfB9x37ruifXTqyROqreUrQqYwWEubWI+c/XEOvoB8RioP+4XnsCsdmAEknROGBdhiaMvSVlIpMgZHusQMSaUyGRtWWrHKaGibCVoQtGSQdDWK9kgsCiROIyuQMfuSj87/1RpkcHEoZdQMLbr32P6LP7Xo8ds70dwsPtaB1uEYKOhA1RLQNcjaqhAY/5rMltzczlfzd69JCM+Tyz3SiT5scsFoiYOWzbOeX11+wdbBsQOhcKHUrJSjS0NZIR1maOfFlJqZU8mkTvf125m+XjvT12en05ZmZgkwcb7hiQNH2KGySnPVtuqXf/nstO9xc7OgpsTw++fACSLxzpiL3u8cvSRUXGYqpS2twMzCIYLwCLoBItgqJygnEmpZUCU7uW5QyWL/4HDEmTyfvKx2PohpzghvRWJWjAhx/dam0qt3JUfbhpS+bgxyKdDBixAgKW0mTtvaGcMiKckVf3bo21opZ0QroCrHwxxjCIKF0TPsFW5yD6czvvFK2zs7qn4oS8cbUmibmfNsw72mVmDigUgQhEEQBnkyRJRn5pujZ8FamiF08Xi8tb3ikqtv/Ou2R1pjkgI0MvEP2e2uNu3Kh25656CB355YlVryWIFpG8ymDqR5u01LRnANCzhyONkxMeXgb87/74oVEgsQS6aRM3V2wDrDne4Wfs8Wu59pJs7+l9/wCv4+BfREs21TViRMUSG2ixpr8Xc33XPGBYnElqRvgPkxXyQ0ZdXL2A94nvcYuZmtNMQ/91CJBd6VERPpLAXMgbVc1n3Dh/iucWjNzeKKG154e/n2UWfuUJOSZqRAaqXtoGKfV+lkNR6FAAmDSRgMMsgVoAnGG3L3DLGyzNJyY23XuNV/XFp15qOPJpItiI+4MYnAaAFuvvnP3XevmPyZd7vrngmX1JiGJILWNgDNnp2YaycvfK0I4WiqkbbDkTDJ4gnizc7xd/15zcTP9dtFtmF4/uFZjRM/JglAK9jL5s3R+eSRpqaE0q0xedZ3X1jydkfFD0V0tCGg7aByg3dz2OVDQ1DAss7DojzmAjODdaiwUsIsc58a5Qdrd58RiIiDTg15cILi1pg87iuLW5ZtHv0Lik40JTlKR5QV5kO+gTi7GHH2RQ8mFwI5SgSs7VA4JPqNOvHm5tLzT738pSd5BEaK+IdtfFeb9tlEonfbvaeeWTP48g/LxE4BMsj17BsR5SRXyDs3uAUBEQ4YIQYmsBDwJ9uLjiSnFQVbWMFJIGdrOWaWwWvgEQKvDyMEtMdZ5ImwgpURCslqfLBjVPLl09f+rummETVwP8bLEK5qvuN6lZu1eCpnROC9uOv+w4K/9PXEcgsiTxDH3eqa2WkNL/ywqElcc2tMfvaKtmeee6/0s1uSdVvNolJDW8rWzFqzJ9mZxRCJs3bZ2QSIcxE0ZiWgtSyrND/YNXrpH5bXnnL9r5/v0D/YPbHeOwCamyFuvvkPuw486/TPvNEx4UddVDcUKas0IgVhEZJEhiAlNNuktQ2lbCjNgpjMSFgYxbXGlvSkHS+sG/Nfc85/4xJOZTYolq6SJAX0cr2smwBpwLL0ICAVYTcYaWtMnnDZ4h8t2Vg53yyrNQWU0qy1H0t9yUtCrlxq9rlp1koaBqnQOLFk68R7twxWLDfDphuAg2CyK2UuKMvA2t39cgPu3PMWfeuVdaOv7pOTRLigQDA7TqHBgV5HltMBXYSgQOUxHDJkrbVmpULFJUaHPalryaaappMue+2+trZ6YySutfiH7vqANu2G+5uaa5Iv/me5Wj8ohCGYocizFeFcvCCfZBpQegvgNblQQ7Bkh5v50m5Uv7JaZ3nkFQ5m1yP3uvZSZGZPWWYA0o6EDTnKWv7mpP4nj1u94PInhmng/hssU0JCWzaBbSK2CcoGO/8RlE3QNljb8l8EI0ArgG1bQDvX4F4LoGxA2w6/VtikjL870/Ze2LOveXnh71fXnvh+18RnRXS0EQ6Zgh1rX9tBEtyd6IgsQpAAeVw5AmvWGlrbmjUbBRE5ZIwTy7eNm3/23eNP+vaPn9nEzRC0DyPKWS5wXM+9YOkP/vxO3RHLOyf/ZlNq6ns71US2Q2OkLB1lGCW1hlE8xkiao6nTHp9Z2zPx9aWbx3//pufKD2u89JVbmUHTxoTHlhbCVFo7dqsu1svCszNihjCRsrAT0O549PBy1G1KiSMvfuOiRZvH/NoqnGSECyJCs3Yl94KSKRQQYQAzs9LQOhwtkTt13cCb28ZeduTFyy5IK+M9EZa2IJ0RBHe/aZvY3WfQNsAcNHwEdtswEyde9uotbWtHn7xxcNIKIzpGmpGIYGbNjmqbo/PmWU5QdrjP9zBl1gxla2YOFUaFLhwn13RPfuaplbXHfeqylxJtbfVGY+PILhTGPyHPYMTBqG8z3nugsXXGWT/dICPJR7rDMybalmUTYIw4drdbW5s8FBv5eGmW7Em0m3aV1uRkoEExmABrACNgsMQjDygEZ/G8JjwYTNIuDCujKvn6YzO3xi98+unX+j5OI7gfZvUMwUZNlSE4bAgT2aanOzPKmg0UV8LiAmd/Lez8J3XKnNa4RdEQSmsMwYMGSRGo79yST7OBaC36rEj6f7WzmxLKHVhY+w3QyS/OO+q8sSWl36ouHDykKDwgYKegrIynfav9Hg4IwiDHPdowCUaB6E4WY2NvUdvKbUU3f+Hq154BXFfY+L4LxvsU9daYoKbEagBfx8TzI3deun7qhPLMjNpSMca2LAEZstd2JN+xxKi1X776Lx9478FffjU1TLQm88z/7Bhj6kGAmZkFgoqV5MVbIWCEIl3ufRfAiNxwd0qdQIRvPPWbE9un1xT/aEJpz0ypu6EzKSilGFr7+mBEQkpTEkWK5IBVivf7yp9+a0PNNWde87eVzBCrHirRKK0xTD1gQMrcd1BroCCE9FC0oKM3o/aSJ7HH6KCmxLOYeP5Rr3z//a+MKim/fFTRwIEFRj9gDYFtG1oraF+tzslqhRBSSCIyTIJZJHYNFWHLUMnijT3Fv2q8+OWHAHb0PBoTu33fjX/aG+lxcR9uXHzU+d9o2JA+9ZHuyOwj0xltE5TBAdxj3zLJ4GHKw/CbPf5NJbwuBrTIBksO4gI5wZf2uMOdpgi5bxIzyNBFoaRRlVzy23V3n3kFgdhhHPx7BVrP3eDV9+07Upmq9Zl0lDSzQUTEIE0MJikIglTELOBVm8Rzwb/3D7+eFocWtboj8istw6+n0xknWgjJpD0OKLQQQMqKqGXrU38CHA7t3/uZTU0J5YxuMhO9ugDgB16d/4mTSsK9nyuUmePD0prCOlVSHoUImc4BbyuBjj5oMkL96bS5Jo1o2/aB4icaLmp70fW8EyDwhwm0zCC0gBKzYoTqTuKlcxyrhSPuTV1yPVbCFbEbafs+/3y90dDQrrBwrCKs4ZoSPsY00sikcpEfDjA8AANphHbuw+Hpm/ESvfAYRn/u6RdvKD67urDs3Kg5dHiBTBWXFSrpdMQkdg1KWHbBjsGhghfXdkbvPPW/Xn4KAJbeMcckWmbNv0H8IpmuemsoWaxYSkfQTXtKGMwFIQObe80PsKE9FRgr2IcD897UsZfgVky9cl77dW9+sqpw8LRCI318RKTGs04VVxYL6TEXmSR29gFsm33pVGRNmqJtW3qjT5x0ycIX3OdHLS0g2ovN0j+fm+PSnGKx+qLFRf/vgc7I4aelMlKBtMyNoUFB7WDXP9+uc+QGuTAKZHny9fauexsb2OXXep99yIV3HbVeHPFqH1c72xrCoYDlKVnTsCflCbbmU8DcY18phjRQJruoynrrB2vuijkcX7Tg3wWf3b/2EFVa83UQmH7x3VNGSdkz5rDJxaOiYUQBhSGbMm+tzXwwhOrt18T/2OlNazmmkxBNTVAf5jMdoZ7dBRWHzL/0jjnmnAOK/J9J7KjhVasSHI8HIG1H5RPv3n/A0gNKNxyeSme0IBLecBYJn0OtzMLR8m/v137tU1e+cfvudA3yV/7YcvO3Pzvq0NF90yfW0qihwZQ0olG1bpu9fsWuCe/dfPOD3d41tbTsxUnjH1WCt3qGn95qM2747o9qawuHxh40vmAcsRXWFhPCYWvVxqENm3sqNsZ/9ucOv7NEwCOPxPbqZffPz2yDOG4zi0RcDDDaz5hwwWO3dhccccWAVaCAjDOnmEdY5RGR3L2o89Luzw3WKheRR3DAggKZbj4vkHLbzT6pmgHNmgxTlGOTXT74+mVr7rvkbsePjDQ+RjoHf89qboZoaagXaKjhkYRlGhpqGAs7qWVhu/4XvDTg5maBhoVib32vhoZ2RfSPezbui0qtrTERiwGCSF19I7YBvtnriNnN8231xo4dNewqm6m/4zMRi8VKz27oHkNW/6Sx5TxLqtS0iiI+wKDVFe9sn/vQ3MuW3sRt9QbtBj9sa6s3BLXbiVtOOKq6KHmolc5o1zY569WV3fs0ZJsgs2Q9AOyYVbNP99ANQsStMeEcEH/ZDmD7bjJ1kUjEyL0nnL/XdvdsG9yDZF8DXh7GHLg+gKjR/t6N2AJgC4DXRn5+5D+/pqaE+jCfS/+6V9TRLqA46ckXPBzvDM3+Qb8qZVdrgHJlGkUeRir2Fr+UMAtk+ZCb2bqEGi+zPfCi24/ZIo57pZ8r2dHBoVyweC+gRe7vEsBKScOUVfxBX6219Msr7rn8STS3GYj/++Gz+9eHzJYYQAsIs2K00LWdaZhVwy2rEtzS4g9VfqiA76UZc+bMKbzxQlw7uTp9ktRDEwsMNS5qZlBcYDsWOnYKkMCO5BjriVW1R13yg0Vv8NI5ZuKDyXqV+/me4MsRly2zGITVDx/87Iyy9SelB/oUUVbPNjAEyaYhaXOyrvf2RTOm3/TrP3W4/aMPfWh59vGeHQ8A7Fhdw7HWPWXq//rnl2iCiMViWBi4zga0a/ydz+9fl9kGvgfiDI6xXDufmqeev2CjMA75XS+NJbCtibJoUd7M1m5/lW10uTQbMTK7whSeZpwAkxoxklJ2KCRLDct3MYV2R28jRrn1zsaaoYVfWPHgd5btD7T7VxCvdLbPcOGdePx/8fYQAIzG+LL1l0+t3FDFA0nYtgJZrNMZaLdpTqzBVZEO81MzCh5bcFPjGTS3bbkn2xgUfInFYqU/OHP9/xxQsfmkzMCAFkJICkjQBkKuFpEC0d9f8KIbaAXR31etOAF1hEyQPnLPTyExgnBS/H/3jxv/2u9CjAQ06tuMNfc23jXtvHldZBz6YK8xNcIqrYmEANOIvo35QXCEfHP3s++WDTKyHVafqueJy3iN6zwBJc4x1NNgwA6FhFFlvbm6LvPsaa88+OO1DrVrf6Ddv/6Jbw3ArGOSKDGUsQ97DGlxSTpjK2FIkxhCgIUrtghIgpVJ8fjo5rqTD7AWrVgw+54NvZEn2lZbqzv7zfQXj5aTxhcPfrKmcPmF44q7pmQGu7Ugr1utA87gTp9EMJC0y2ldT+HvACCR2LOlzf71kQm27snqMhXeX9D4+LQv3fJpo0A/2m0eUK3sjIKAHCalECQMcF7xT4HxIUaul7r3I2HJrJAjy5Yt0EYI3gFBIfYzWtiRMBnlmaUvTOtYcGb7kw/t/HdkHOxfH9HlMi+WrCv6TW1RxcVVRp9gV0TYF9V2swghiaxUv66WQwWjaosun1xWePlhVdRPYCtkckV1cQbI9CIzaCl4WrbkSWY6aY0ggmYoo6hMvru9dMl/PHrKX5gXiw/joLF/5S7xf/bJ7Y02mtuM9x/85gtTsPiT1dbqdYZhSjBsykkvOVeH3LMn8aa43EOZiXb/ZaxgkkDuYMU+UMYIICgwhB2JaKMmtfiJs/rip2QDbdP+jbd//Wuy2zg0t8bkV+Ivrdg4UHaHUVohwcp2Bls1tNZZ3xDtaFEppTjT363CmS16XGRr8diCbRXlYhusgV22lbE1kZC+3LvH2mc42r8abJomOodq7BUdpVeiPW77xmP718cs2AJA3MlwF9911YranY9+oiL95krTkAYz28TKIdT5qhTITrXkgzye8dtuGAms3SY0Bd3sGDlDaBTAI8jzK9LMJO2icNqoTi2+52cDp3/hlsTi5L+DmMz+9TFcrgjN/ctqv/PO9trlZkmpyaxtBKUFAuwZIpAQUoKEsBQ4Y7kjr0SGM6OuHWlB0jkInNKaBWmlwqPlyi0l3/nSNS8t5jxRlf3r4wEjDM9wY61yeaJp/TGfT5+0vgx/2Bk++BjLYptYGZ4YRnDuwI+R3kgd62xAHmE5LpcUUA0CnElSx2KbA1IM3mcQa2YyuSTUa9Sm3/zJmru/eF2TF5LjtH/T7V//+uyWwM3NoFtvfbpvQqjxdHkE/XVapZhu93dbzMJwOORBAzAR/LvkC826Smgc4LXDnfxSWisQCS4cZyz6oOzmk6547WfD+cT718cvs/VWokkh1ioXPX575xH0g09Xppb8IRJig4VpkyfZF/D7YsdzJYtTuQFZEOcgEMNQBE+YhALZcVCIiTxhHNZMEmWiQ1QOvfyt9+/64nUca/X8hnj/ttm//s+KwTg0N0Nc8/O2DXe+HP3kmq4JLxjFo0zTFI7qF7N2kDdn7JaD1aAvM0y+T5wDGQhWmpXWWkeiUdlDdfqVTbXXnHjZG99h3h9o/72CrRdwm5vFE3cv6t82/3NfqE2/dmdxxDZApu1pN/mq+znTZVknUJ3jMRTICFxxdudEp5whX85FFsBsawghKmijHp1+9bx188//BZrbDCSa9P5Au399JDLcODQ3N4v/vvW1zdP+84yTXts8/jtbMnU7zZIaw4xEhBSCJLRNBJuYFTQrgBUzlGZWzKxArJjYhmAdCpsULi2XVuEE8cHA5OeXbBl/Qv0lS3/m0LwS+6u4f7tg6xzbGs0/EMSMjXef/pXqgVduKTaHDCZTO2W9X+/k6U/6wtF72BjBSTGPU0uBW8BgZiWkKcr02v6azKLT3773kvsCHNr9gXb/+ggF3LhuboYgittHXbjk5nvfmH7Ysm11zZtTU1d1YQKL4lpDFpcaRlGhNKNhaURNaUZNaRaGpFlUII1okTSLKww7PFZst+q2v7tr0oLXd0w+ZUps5UmnXfnCIm6NSfKbJvvXP+SZfWSvK8YCCVKTLnjwOztDh9/Yr8qZWDE7AuAujOA7HSkyCmRl8vWFu+Y3NA7TRrj0jqPW6aNf7ecaJleH0bMdJwiH18twpsLsdzrKky+e8c4D1726f1hh//o4vMO5M/4sE7/65CGjIj1HlhXqOdGwPTqVTBUyqUIAQhCSQphJmJHB/iQtH7BLlv5xZe3iW25JdAFZgZv9zbB//DI+otfFSJBGjOW6+XTT1PPv7yY567d9GE2A0sRCMGvHeMFTu3eaaGJ3R4if03q2w35TTAFa2IZpGNXWqnVj1CunL3vgurfqm9uM9v2Bdv/66C+mpoRiBi1sqZeNcbJj38AbAN4Y+S3YjZApx2QiAeRrE+xf/64wwvCAq9DcZqy595zbq1OLzyqnLWkyQgLEmkgCJLJMAgIgSdJuzpQcMXIId55BA0x2KCSN6vSbS8Z3JU5cNv+6txBrlfsD7f71sUpvCewqcRE3Q7S11RvMMcmtkMyOgJcgRw6QGYJbIdva6g1ujUlH6+DDiarsX/8+mW12uVzctQ82PnLQBb/rCkl6dEeorkQrSxGxzPHk1SMfyIZWWdqL12RjAjTZkTAbVaklbYem7z/zz48/2B2LtcrEfg7t/vVxznTjYMRH1BD2BGTcF6V9/93an9nmrfZGu76+zVg5/yt/G88vfqZSvdspjZBkxTqHVrgbugAJ6SAMFJCfF0IVFsKoTi95/JiBz5765wcf7Mb+QLt//ZsH4v23YH+w3Xu8dfUUlv7uG69UDz7dWJFe9Z4hpYCGdkfLdvt1LJgOxcsb/dWsi4yUrEotuXvj3aefmUjQ/qmw/Wv/2r/+fw4j5GW4qG8zVj/QuHr2l+xPiaLw37rkxKlaaU3QkI6Vc3bNjDEAhDipBdsg2CTIUAWGJaut5fM23HnaZeQ4K9B+Z4X9a//av/6Z6/8Deo9YJKTAaUwAAAAASUVORK5CYII="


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
<link rel="apple-touch-icon" href="data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAALQAAAC0CAYAAAA9zQYyAABs6UlEQVR42u19d4BcV3X+Oee+KTtle9NKq96s3oslS7IppiYU07EpJiEEEjAlBBJCMT0EEkxNTyjBlB8tNANBkiVbsnqx1aWVdrXa3ndnZ+bdc35/3FdnZyVhy7Zk9gVF8mq1M/Ped8899zvf+Q6KiMDENXE9Qy6auAUT1wSgJ66JawLQE9fENQHoiWvimgD0xDUB6Ilr4poA9MQ1cU0AeuKauCYAPXFNXBOAnrgmAD1xTVwTgJ64Jq7r5rImbsHEde0vERBhAERADARNzuvMyROjHb/tHr20dZrq2jc1kmtFi/IIbP4VUBL6ym69WH/bj6dMAHriehoxzCwAgoAEiAiIyvzFyEB+8NSZ0c5dA9n2h6u55+CslLQvStn9IDoLhAb/gAgCAqNWBZbOfcVpAJgA9MT11IMYAAQACZAIva/3d+YGHjs32r5zNNf2UCP0HVleER2AtB4CO5cBBmRgQURAADQ/AZEjkTgOlK48Vz7lJUsnUo7rarsFAER8Rn42AAEREUBCJC+dEN3enO09dH607SHKtz88PTJyak1KDUIiPwQ6nwVtk9YoCIIIAASIZi2AkeOzCGirCtPz7mwGSM2YAPS1zP4MKAUAQUREQAAdgCKaJzn+TzBxR0QEXQCYL6OI+3NuJLCbzyAigkgKAND5iAC6o2W050DT6KWtkXzHzjkl2eaNpTAAnB8EnbeFFbGAICCQiCgI9JKY8GzSDEFkogj2lCxtrqu7fSk4N2oC0I/ncQGIsDALCCEQEZL/xAAA0Pl19fswAFIx4HrPyN2qzReuQ4CPBbF5q8KcbT6b7TnQmm3fGc93PDyrxG7emIZ+0KNDwMKcRxQAQUEgYa38Dy/e/XTTZnNbEYQB7Hgdls57w1nAxGYQ1gCoJgB99QmBMAujC2BCFQi5+a7hXFdbT6brYnd28GLvcK61T9PAsNDQ0Ejs9sXx0T/eMO8WzaIVuTfdgLi/5Zc78ue/Ww1kZVVJeZZiNdlIskGrkkkRlZhUquK1VagqagHJCr8nYXQfcWAbf6rvjHkf3ntwQKzzOnP21GjX7o7spZ0Vdufu2WXUObuUB0BnR4CF2UYUZiECIABncwMBRAgEZQfIziZmIgkAILKyoiY619++2Oxs8LgXuPWHAWIREWAWEUuRBQColEkbhrJ2z6MtA+cOnOkb3Hd6MHH80mh1ay/U9o1GJrFKgY0xYIyBLQgl0XKoTLTs+OMN3sLwfj4iggyf0tXZ387PD3aBsqIgYIGgBVmOwQDHWeJ13VZq1glVvqAnUrkIYuVza1S8oRExnnSfoZOqsKG7nuzI7dJrBsQYYCb08Kmzmc69fbm2HTV215455Vbvgpg9AJwbAQDUeQQAFgIAEhDDVni3xM2LTVLhRxIHqn54BhABHa3F1Jw7zwKmTXQ2u8IEoAsvFmFmYEuhhQiKnMzvVPvQqR2P9bZvO9qT3n8+N72lP7Yyh2WQlRrQjCBCgMJCAIyCAiBgRSw7l8tH0FLjNhWjCPBohkXbdk5nlYtGSwTLhEnpszWU3Vcj/SkYbUpCjy4fxYr5F6JVy9qjNatUrOymRozUN7rbrTipCV4rcIuId7AbQ68N9eb7D58c7Xgkm+vYOdnuOrS0IjqICXsQ7FwGJIeaAYAFCICVG2ghmJAhgHAgTwYAEDTphvO7n8shACErFcPu2JLmukm3LwYTGJ7QDvWMBDSzaABAIiRSQAAgR1sHjv7mYGfPb44MT9p7Jjd/1KqfP6obIM8CAMiExEKMSIIogMKEDKJMRCEAm4GUKLjM/XbyTGLRCoSVeyJEBBAkYW0DiBayR0VJJ5Yhxqn31Fwc+t3c4XNJGLSmdqnqtbsSU57Dsepls5Aq6nwssn78wHbSCSQV+vfc057rP3ZutGNXPntp63Rr8NjatNUP8fwwaDsDYiudA0ETWlmZ9EH8LLvIgaTwC052EcihwT8MskA+XoWpua8/C1S6WYQ1wuOPzs84QDOLdvJiBQDQ2j/a9MsDnU0/2t1Z9/AZvXiE6iBn14HNDJZEbEFBACBBIVs0gYj/UBDAKAPQPbsAmhTx8ufB0DcI+DuxoPN0kT32C4TtEQF7RKIiWEIXqqn1YPXIxfthMD67LTr5th3JxucmrPTiRYhW9PEDG9FNJ8Rub871Hjw/eulBK9u5a0Zs9Oy6tBqERHYAtJ0XnXeZCUIRVuZtC4TcLhAAxUGql/AKXBXG3X+AwApLsDe2/ELt5OcvBnhiufMzCtDMoolQuUDec653/7cebM/+eHf/0q58zfQMTwJmFkVKszAhAmrJWyAELrEfvpVhjtQD9hV3Q4NZLHyQLucq4r0OmhOTE/3Md2tti3A/R6QPY/mWejx3sL731H+Aqt9yJDnrpf2x6luWISZSVw1sh/7S+d6ufM/OY7m235XkOx6ZWZJv3piCAUjYQ8B5W2wiBhAUAEJg5aYKJrKykwvjOCgVkKtfV+a7xXx0u6QG0/Nff87kzsLX4kB8QwNas2gKROTfHm17+F9/05b4zWO4YpCrIavLwFJoCwAJENkMlgtKEfckTh54TcB2HpMHXgeEBABIl40hIgXrwfuzhJNNDOwE7gM2BBaKiEIAYM4LZLs5zZ1KdbQvHunaCkMVa04kZ7+mI1576wpzkHSBXXybFhBGQDXcffQUH/nkLcnRR6Ek7zMTImZFixgQu7uJIACiALC7XKRg4aN/Xx7PhchKlWBfYtn5Gid3Dq+YPzBAswiDALi02bZjnbu/9KtLid8dj6wfsOvBFhFSihUCsaAlAoDkgkic2geBIJtnJOhHUpc9EwBB87uTBIMIACHJZQKQR1p5MJCCwCY+nr1iGYx9nkiI4OTwOj/IMRiEZHfrvNHe3fO6y9eeTM29syNWc9taRBUxb1oEIBzhTAQXKa1ft6K/94U782daNijI5M1zZyOjQPCZCEJvY3Lz5eBaNJuJBA557K/S0CIt3J38xeKui3y0ClPzXtcEmL4mufMNCWgREBZhRagAAR45273vCz9ttn59LL52UCaDtjWDQgEGxRqVQ3MaYPqyAQ887u/iHvxAnD87aZ6I2YiFAUBdRdYqoQCNY1iQwPegI8gRuGJwQhEywB5hC85BrLtt7sjuXXMHa591qGze3flI2apVAIgGGA57EVqhkVjZTe9b0S+wE5r+ZQNlL2oEVu6hDdwFLf5nL0wkRIokxkLeZ7mcoVyoRkXEiqLYX7Kkua7+dpM7P0Fm44YENAswIZBCVM29I2c//9Nz7d/amVvfq+uBNTJgHgSRQDvP0YkiIgF4YTAXlEBGEQR24DswnE+P/9AkEIHZ+9FY7FAUoGIvW4MsRJD5HwFo0PkhjsIQJNo6lva0bpPY7NfsLJt3Vx1Gps0WEUHhQD7qgjpaUrbgfSv7OP9wSct/rJfMRY0gylvB4BN6oW0l+EkEASgQjNFPl8YFsqOk83JoEbCjNZh2eWenKHWtcHJDCPxtLTYhEADY/7G1aeuzPnK09mvby9d35epFEDUjEgORX5xw/x87hzQK7u8B0hTDjIRJHg180X2uGKhxCTBfJpya4mNwrRRQehg4a7px0DAIbk4/5ogVyLsRXBZFCEXIzg1yOn8SEk1f2tCx9c3lmfb/3Y6IptInrMP7PjNANF6+6K+XjNTesU/FaxWAskEc7pj9XAMFx/DrATrD3Da88lFQgmS1Wb6sVBT744ubE5Ofv9j50Ne0eHRdA1oARGvRlkLrdOfgiVf94/5j93x7dMvpgYZUHiwNRMgczAWc+8MSSikgVMXisaDGIHKcHLGg6uVzd3yZ1IADmzUGgOwQDgUoDUiXDDcr/vIxkS8Q/gS99+u9FQQiEuRsty4ferg6v++9m/qO3PuQ6N52QFIG1G6oJzLRMJ6sWP6hqYNVzzsGkTKLBbUJkBjKef39AwNnweA9kcC9upqDoFm0dqQW03PuOguQrhQQvtbV0OsW0Myi0ZSo1fd2NW9/4SeOTfnJY/WLh6HCRmUJAykAAgEFng7IYSyQ3PTCPXBJIe0QeiBG8SWBgO0owRBCkQmL5hAFBJZIgDHzgYyh1CSE5FDOKo7QzwezhBZcsDqHKOYXgBLOSSR3jpMXv35z14N/ksn1798HXiGF2T1qirAGLK+pXPHxkuGKZ51Fq1SJYeYATao+5iMiuvdCxkksZDwS09uMEImtSAIHSpY2Jx3e+VpH5+sW0NrhlQeydvd7//vRh972XyObTg02Jm1RmhksEeXsguht5X5g8cVrgg4ZJmEkCI6XvUrxP3l5YPF/5766916ChIlPChZ97sXIAffl0OELw5U2Dn8jex8bkTXpTJuuHHxgev+ONy4bbvrPrQD5rBOdnQyAFIAwWA3TK9f9AwxW3tqEVpKEIbCFSOjX1fLM4cNtIKiIkztHahxFXbrSqEavvRDrugO0rcVWhOrR1oGjf/zpA4Nf31F6c3++wkZE0QxKQBUILoPFDzfqsRNxndhMbm7KgRjpfo8AFEkJQw8HyZzoUYrWfMUjuVSAvw4cNt3vwnDKgaEtvoD+Ez9VCmVARUBj0iCTYxOwsu1hTo8+pqxjH9vSd+CDR4DbL4aXGBKAtsGaMrN6/Wcyo2ULBxHJrC1v3eKYQ+mY1x6z9GXMV5zlzaTiOJBY2lTS8Lyl15J3vm4BLSKi2eTLvzpy6aEXf/LorJ1NddNHtbJtYUuEHN4twE5IYU7nnuTQR2gAREGw+ds4+gdICUJUA4oAgal2kAK2EPVlY4pbWgNiEScfcLNi9H8hgZcWuZHd/HK/5O84pn7nwwXHLGYOZLrurRBCBMFMS76s6/urWh76eC/rbMZQex5nrQAAcv0nu4gzypFXjM0mvF9SjIgLf1/4hBAMHZCLVGFqzuvOAyTLn4zc+boCtBjJOytC9T87L2x745dbb24anlzCytIawPLKsIHcsggfAIKBTdKNqKEDH4459LjfIigAqEWZspm2EGwUZtYaRRhtOxclBJXJZGg8plXrPFIkQiA6QiQowoiITESaiDQSsYcML+0PpEveF530xU07xGfPwxsEhiIihrJaEQ0U6cmX5sun3dZNFImKMJtNyyyLkYv3bxva/b6NsaFjCUABJKcbJXBYwOAJAK8YpEMLFBCBkRitGA6WLG1OTHruNeedrzse2ukYEaVQfeHnp7Z96if5zT25SYwEqIUUuhoKDB4zJFS5EGBDzXmn7sCe7W2VzrbMbusPgyADIAghMgCBZlYCggptiFIWLBmEOA5KTZK66itj/XUpGFk9I6XdnLUwh7bKl1LPwK2nGNpSdq43Bfn+dDqSoyiMAskogM6CFhsASTvpBPn/XIKJiKHPvLCJIRJHgjtJMUUPkiaKqoH4opH0qk8eiFU9e7OACBprAQUwMjhw4ssH8ew/b05kL4iAHfgxbuGHzD1zNghxPrB4PLq4za0BmnRs6oQswJFqLJ1311lAR1GH16YqOE4R6ukbGuSCmQjpo99/7MEv/sa6ZUCXai1MAMqoZ4OtOigeNxzSEwTqsxLI3SQQszBAgSGiICEbfbuoWAQhjsOQ0B32nFpoXjQ90rZ8ZnlufkM62VAVL69JR6uS0UgpAFzFg8iPggz1sz00xLmufp3pHMn1n9L2wKkk9x2fxEPnJpfHMmDpAbBzI8CsGT1sGHQIAMCVHgtKQdXTO+xqFStVfYm1beUrP9pspdesFmZtYiIp4Nam3sOf6I+3/ngpZC4xgtt9HaQyC3QacsUKbmAhBMhJIkaMYnfZs1rqb/12EiRVMe7B4UYHdBDMf3v/kR1f3ZrYOJBP2RrYEgko28TVSBRqBhzBuIBf7EICAfELAa7kx414CKJIaa21FYkIpGgIppUOdm6ZHz+9ZVG5XjYj1TC1KjV1vJ2LWdjo0sfbMoNlsWLXYE9+qOlCvvfRvkzHjnK7a9+cMrmUjOR7QecGAYi06StwxXjF6s3BhYwB2g9BgDSW1KihituPV6z4sKLo9DkArJ17o3j02NHe/X+bTPX8bgZnBzQKK49a9KgZuAwFd2WouO/FOYIyJxpJln5uW6Lhjic9Oj9tgA6C+UPffXTHl34X2zicT+XzrCOIypV7QbBgIsiAovxbG6hPm7/DUGrhtE84WzcxIguLqJJIHirlYv55K5IHX76uLrfhpur56ZhVFaINtWgBEDL5jolgEk4zrhSvzDHXWWsCgFT4IIUl13w20/XwxczF31TpS9sXlasekEwvAIEWFnL6x51DpXi0tLtt+doms+NIYooarnvlnsqlH5oFmK4U0bZJiknlBvbsGTrwoamp/ofqOD+iAVi5JRMvKITLUwEYi5fsBQtFRQGF3vcxqih2p267WLfl2wmkdEVB5eaZAWgREM2sLUXWx394bPs//MraNGSnbC1sASjT/hSkjRxFlwTuOjoVM/OIyTnpY7iqJ7Y57gOxCKukGoYZ6Y7u126sOvqKjVMmzaxJzQ3y3uC0OqHbYf8k0DiOvQGbXTcI8OyIPXTw0eHm3+Ryzb9YWKbPlsNoFzjlawJ0T8VOiTzAvwuzICiwE9MwP+NPd5TNf9dKgGgJiLZd74xs99aHBvd8YGlp7mhS2yNMIA5H50tE3X4/7+eHa0oBHiXQtOBoMzwg+5IZJzpPJV78mW3Jya98SqLz0wJozWIrQutrvz6z9YPfz20ZtCtsDWwBuqJjCtfzHECHFWAY0BtIiIN2IwohaEFQpdYILKjsaL771pozL10/5aaKRLTOSx8ABAnpajslxKGccRzPCM+LI6R2u1wkd6J44EGL3Xx2uPl/m0fPfG9xuX2qUjIdIGAziFDonxKBIDJghIYjMyG68P1bU9Pu2mL+WtuIygIAGG79n62Zg5/cmM6etIRtNhmT+CpQTyVFAGMqqn7UZQFBAsHA+xD/TGIilXtwJ6N37k4/+0Ltlm+UgiTLn+zc+WkBtAvmH+xp3v62f+vd1GvX2hpQ+TIHX83lU3EyphghMk4IFQQkYRGNqZjG2emWrnueX/foKzY0rohbKu1GYzShmC63izhoY/ewTvT7U00O58vOQ79Md4nDE7AAkmG6xW5tGjr3gwujp765pkLOxDnby+aDo8v7aVQRNViyJJNYdu++ktrnbjToZA2oLAA713/mK7vU6fs2RYabRFgDkc/z+ec4KVh7QTMYcm8rK1SEgKDZZnA6vUGCMgEOHAqRdXwayfLPb0/U//Gmpyo6P6WA1iJaIaq95/sO/NEnjy1tz00BUYQiltnoXerHqfCNPWb7+Z6J1eTnde6RCMlGsK0qqw3eemv8wXe+cMbcimS8zlQg2VaK1HjR2DWcEfAbBwqvTN4eJBEVi0YSRX8G53Oi+7ookk4BREsAKDIm7TAWBZcxmGF2zhAEAGBnHj08cOxLEGv/5RKVaQEE0cIoaMWtgdSKvrLVf38qWrZmtSdEQmUBDPb0H/nMqfjFb62F0QsM2tnS3MiBGMayxxAFQOrJB1BjJK2GkyvbQUXtRO+uyWL3Mxo3JHBVii6dh0SsrBLsKbv9XM2m/64GKEk/FbnzUwpoFmFCpO5Mvu35H9uLB9on1zFazEKESF4NBIAdMEvxilTgmILiJiEIJLYgIpdYo2plbUfzZ++c2bFmTs1Kd1cgRFUsLxYRYTFqiAIQ8/me4XNHm4faDl/ot89fysQvdetU92C++tWr1bF3vHTVFluz7Xh8eG1Qvae/t80+9/XFQNaQStQPqtKpA9HS2dlI2byklZ4zFbCyLvz6rHE8cxlxBEVIBJAZHmn+/p6BR7+2qtI+mUIQ6EttulC59uP9qmTB4uDhT+zWpp79Hx4q6/7pIs502yLaCnHzAk5nyjin3IDuRQg1xqvVYPlzT1auupcQLOredQ+W9v56hp0f1CiinA3IoxBZkCU5hWj557eVTHr55qcyOj8lhRUnTRNB0O/6t8NtR3oal4lSWgQVulFWxNmyKLzlhU7fgfYfJxUxpWnNCEKVVpf6k42w46/vWL4gHY+udAROpAit4pVJ0/mi0HDLo7Y9sO9s34lfH+0bffjE4KTD50dmjEj1rLyUgIYk2FogFkHYPNJ9crzFRrkWrNGHK7P93ZXWSAlQXwxsSsCAnQROTGuzKpbsidRuzMSrljeo2NRZ7oM2FTwvkQUfyO5iKUkmGu/cEqtZf6zz0JdHUZjqVv1NFVi1i8GAmQCJdGb//t7dH6kpHdyxKJ8b0ARsFeQX4TazYuECTbgAApaSBpWZdMf+qsUfmgxoLBUq1nz2VN9D72xJD22donNDjEBktNoAIsiWimBfyZILtfXPfVL0zk87oF3gfPmBM1t/crRsi80Rm0UsQQrLZcQXvHtt8kVSjoBmB4hAWyBqeknz8GfvnHLgj1ZN2ei8pi6WNoSAbP6eD13oO/KzvZ39Pz0wMPtET3J1Rsohb5eC1gCKRCOgCGhUBMw6rzJO3x4WqdEhkdiaBZSyWWeVSFYQBiClWSluqqfRPfW5tu9Dp1SPRGrWHEo0bOmP165rRKtxprNjsOEH/YjtqOMEBETFZ99Uv/bz7GsxWAOQAkTM9Tywo3/vR5aWZQ6lWWe9FqvCOrWXSriSKkQg9EvoLEbVbccaFU+/e2f5vHcvAUikQVgLiFB0+pyydV843rv7He2lgzvqwB5hdCSBAgA6Vofp+Xc3AaY3PdXR+UkHtAusQ819hz7+/zo3D9vTNCMo03zq5MoIIcoegXzVlldDIBDQgbI2gEK2o5Cz1ja0NX39zxZk5tSXbnSjMhUBs+tFpwjVSD7f9+M97Ye+9WBn3e4mtXQEa2FUlwOwMBGyIBBZgFpQgTiiJQJAVBRBkPEitIggoaAGJhEh0N43g9Y2az0gwANQIc0Jq+3ksnz7T6A7OqM3OvNl21ONL5lkCiFYxKLA7R1z25UQPMssBBi5eP+24QP33pLKniRG1sKGYw52OGIgR/akqSFZCwICMpJFw9Z0iC54/9ayaXduBFAWmJYuhQ6DouIz55et/Myh/t1/WVI6vLcUeJSJAEDFsS+xsql20nOWPtmajacc0K7aIqt5+L3/eTzdbTegBKolQcG4BIUwTu+T9/eB0raRUTIoEDuuRqwX39Rz5GtvXTGptCQ63WVQxubvwAiCilBlbN3/zQcvHPj6A53zTnZVbM5wPWggUYRawFYASMxEjA52PFEOOeVygqjf6hoUdDrfmPcRLBLUABpK3CdwReeGGWEYSnOdFXT67KbuM/9vID7rVdtS014+E636xuKVRyTf+85E6KGmr+/Qj35+cyp7ToiEhUV5TauBBgEJaENEChV+BECkkeKqNzJ/NLH03r2JuuduMa/FHN4xlAXCOpJavDS98uO7+ne9e1kqczhuiW3reK2VmnvXBYDk9KcjOj+pgHa39i/+78m9j1ys2SwYtVnAKiJnD0U7RzAUEhWJayOAAhaCnaQR6xXL+/d+6U9X3xQjSrKILgZm3yEU4Yf7Wh/8+x+1zni0o2LLcH4qIIk2DkFCGthyk3X25fhjSr04jsBfnFZcQBQiU6wwfB97HExwfTorV5nNxhbJtHEZdJfimZbNXed+3p6Y/6ZtySl/vB4gEi30SvbBnB/tP/65vZGmf9lsZS+w4yRuyEW36OT2qojPYvjVRfFYe2TRQHE1mFjXVbrio2ejZes2imjt6GEICxcWkhJhHSvfsK509ad2Duy6Z3WlNEX7Ykubqic9Z8nTFZ2fNEC7qcbx9qHH/unn/RtH9GTNwOb8VVBmLYS230bvHbWcypiAArCTasT6s/WZnZ+4a9VqBRA13eDhFIMdW1hFqM50DZ382HdODf/v0cQtfbkpgARaUIgFlaeelWAlLHwYDWlFwNQzxuedKZSNBKrUwaOjcw8C6hQBxZIXGW7hMuyss4+eq2s5/+Dh+tUfnWxFy6v8ISROmiE97b2HPn0h2f4/G2X0kgZwyuQiwY8Dvo0XhDwxwPEcYQEQmzTF02qw/JYL1as/1U/xhWuEtY1IBIZQHafEbXoWY1W3bUiv+tzOrqP/sDQ9584LiE9fdH5SAO3a3QuA/ZH7T9pd+QYlSFq4uNlWMXXLGBstBFCAdqmVte5eNbjz03ct2+BUPbhQKBT0bf7Pnc3bPvKt5jVtuakltigNKKgZldd7CF6tYgwQA7WaQAfHeNoj9MHqHr48+gt9NyIIhmkIcO9m2bIwieRslFHLisZzpCIRY9XrU4OcPX2s58DHVFnfA6s502WoMwwHBPdQLa6uWoL+cyalYwYRRqZEtcrUvuCxmlUfK0E1ZTGAk78jkh46dLDrxA+z1QvuqlIlM2eP2U5NpOZ43XM2cMmMEyWphpXXwkH0ugI0M2ulyPrJ/taHfnWsZKMtpLWIckuAKAg4Ps0couxcGkQh2glr1Hr5ko69n3nTyrXjqd7cnaF3NN/x19947Px395Vs7s9OB1KkmUUJod/wiSFbOefA5AM7RBkGHiNLsf3F1TPYjg2Arx9GCKoBQ7IOCBqAmPYnBXZiqpWf9pYd9Te9ezVAJOYWWhBJ2YOP7Bl45IMzykb2VOv8sPHVgPAWgq4+K8BoIBYcDgVFkQU6OVllp935cOXCe2YDlNcYJgMAkSjfv+2hvoc/sKAGLpUPnsjuLlv28ekAShXm9YhEIsyJ0tnz4Dq4rimgBUBIkcqxDH/6+6emDeZnOfHHP04LXk3nu8N+iAAS6CjmrOfOaH/si3evmA+CClBkTGTWYiuF1pnOwRN3f+VYfHdz3WobYjYSKBZR4p3sxS+To9n6JaCvDjZ1+hrjQBle+DI3AP0g7QIYg6B2Bflu7up12TADUiY6A+I3/dXW8mlv2mzapbR2tn7Mdv9m5+C+Dy4vHT6S0JJ3aDn3vMwhWUDwWO6BGT0RESNaNGDNgvjC920tn3bXLQCkQLRtmAzETMePtg/t+djakpGjsREWW9s/WW3PeMk+q2ztahHRWJDimWZX9xT99I7XuKZbgzAwAuD/PNi099Ge+kZAi0XcdhOn3ckJKHKF6IzCgKhZSZ4WVza3f+Wti8rjlkqJU3UsKBZrpdB65Fz3/pd85kT9rpYp02yM2RrEcheUL0GiAluwMQc8L9VxG2tR/JIwIV7e9EqggO8N0iEFbbMIIEBawKLhkgW55JrPbE9Oe/MWB6QaUSkAxOHm/946tOsvb04NHU6w5BjR6JixIEESdLUvEqqhBOSfDBCjgdiibMmav38wOe2NW0SQDJiVBYA40vqjbZl9f7exNPdYLGJpVhZgii9S/4lvRAB0fvx04qmYOPAURmhnl6VMzh788s8vzh3WM0XYxQ4CIMBVee24z4NYCFFq1UX56p/MvVSTLllWjJpzI/P/HWvfdfdXLyxvGZkcEyLNWqzx3EJD2t9AfcTtcvGDnOt3J0bGKgJ5PX4QcKljsylLUaxTQPcggJoiCTVQsrynfPXHTkTKNm8SZjaONcoCyAz2nfynQ+rU17ckMs0iwEIE5He1QKj6hwWqRKOkM2whM2ikmOpPLB0sW/PJI5HyLbdISP+h8/0nv/qQOvuVzaX5c6YtC5FICYgMM3b+Zmmu75FHouXr1z6dh76nDNCsTe78vV0X958aaNgMSFoAlK9bxpAFpZ+jBrpLvODCgCKcxD714ZdVbl0+o2qLrcW2VAGY2YB56/H23W/88vnVraNTlQCwMPgMhjug5jKBtdANOvwX7mI0LXl50GOkwn6bax6F2afIAs6bEjhbIiEIkqZYjRoove1kxYq/s1VsznoDFAADsM7WnoMfb4u1fG8jjnRoQCZCQGFHgxFskxIJN8RjsHVNgIU0RUpVX2pta+W6j1+yEitvBmBHl60skPbm3kOfa4u1fmezlWtjM7cnlOZLOXVQ14lvxmrXrrGNU+iVunNuYECLgBCRymke/voDbbOG9FRxT0Uyhm/GcRgC9LyxiERHIKuet2Dw0Fues3aTLlLK1kY9Z+1v6jn4pvvOLG4dnUqCzCJI4h5AQ02yUrxLGS/XWhSwj3BMvx15/pjYbFKuDEnQ0dNP171cVhAASWkoaVB9VXfsq176wUagitqgWk7sC2d69v2tnWj/+QrJ9GlUxr+5wFI6cIDFoNOiM8CHXH2AxlitGqh4waPVK/82RpFpK90yNqKyIH/i0e69f1uS6Py/1TzarzWxInKyfGc3ARElowOiurcuyQ8+eiiSXrLcUIh43UVpukbpBiMC/vpo58HjPeVTRIDZ9MYBFioeEEPbPgb7MYnAiMg1TktcHPrcGxeXAQC5Ra1g9U8pss52DZ2860vHpjdnJicESUSIjBENBU5kASgEh56MSx6GxVFu6kFIrCzUUZIxlcKgloOItHdaCH04BBEUBotzsWlqZMrbH6xe/qlFQBW1Itp2q3B69NRjXbvuiZR1/Xye0n1aWaLINSAPNDH44gss0Gr4bmSoLA0lU9XQ5Lt3Va/9QgNFps0OvpY9cvhg5853VZd0/HKm5Pq1UqwMpcegtYBmBmZ2dwAuxy4aOHV/zs+vrr+Lnnh0FkEAEgD9b79uqRiyUw5zGjgUBVuqCtSqUhDFCZFLI0P0d69o3De5PDHdOI/6N88UTQT787rzDV9+tORk75RyUJYWAROZvcjq9B8WjlMYG6KhuNkEAiKxUmQLAmjBSMSKqHx2lIpVCs17I4B4QgFoC0AjAmlwRqpoLcICkI1NIz33PdvK5r/3FgArBuCYfSOpbN8je3p2vrW+ov//pnK+TwOIAgp4iyCO5clBgEXCrkWCIohsRxvV6PR3PFi55KOrAVMV5rWQAEll+x/Z07vzndPKBnfWEWe0IlYUIGk8Exz35VnIHu0V3frz5Xr4+FHXj/oZl3KIABOBOtjcf3TnaViStwHE8ZS9+tY8AgANBMIWarVl5sBjr9140y2FqYYrRSVCuOc/jlzYe7FhpZBlaxHLD+FBF1F/9EQwUzYtelxQBHHeMRmfDs2olEJKqAyV6C6YXs2ty6ZYrbcvrUVnM6FwSRwgXvesWH+2+bDWJ+pg5EJdqTWoJDcAdjYrpCI4FJ+t08v+5sF4/Wu3hDQZCDDS/uPtw3s/tL48fyoikNcIojyRJ4ZTepCCNF/8bj8RZNGIdnyawnnv2lY68x2bHQrKEzNl2n+8fXj/vWvLc8diwqNMjj2DiH8i8OtInuspArKuVG3RofM/6itb8NeAT9uQ0CcT0M7v39nWMjioa1ApZdtsfu7VdA6Y+6Y9YWiF6oC/e+XcPBgZug6lGo4+5D+2NW37f/sTm21t2Tag5ZbaxhhaiqMNGfN1CVNezm+KQGstKhYVlYJLsGEmPPqCZaWdG2+aXjOjPj0tZqkGbwkGt1znz/GqtavjVWtYuOuSHm7el+3ZNZS5uH0Sdx6Yy9HyTMXqe/fFqp+7xcwfFHZbpQbPfHmXPnbfpnSmCTQJA4migmpM8BMECyWmvdDcPa2RASwaKpnF6eV/s62k4XVm4aA4w2Ryo4Nn/mO3feIfN5dmz4CANu1UzA5D4lsL+xIShzM3L0eS7YXshV/dJHPvvohWzWQQZriOgG09wegsilAN5eyeH+3tXTjKFYDIZkLuVY7IDlgt6pjF6qVL4ZGl0yrWFEZn979Pdw6d+LvvXlo/bE/VjKD8cQrFrV5Rglu1FLDNBuwExnQmAllVY7XLa9amd73p1unJxVPLl4Q1IsZKaDxfDiPUJ0KqmWylayZb6RWQnPamoWzfsX2gErFYev5Ghxlm08Ta19V39POn4xf+a1NktIXFuOERaJ+VCVblPT4ZxTPOIcdKTANqFSlVA9aivrI1H3ksVnXbFvDK5qajfbD5gUfw5Bc3xzOnNQuT2WUk5JoaiPVe7yb6ohbUnOdSfb5qtH3H9pLJL50sly8p3FiAZhatFFq/PdLxWGumdiOR0lpsBYTjijYCQ0X9LmHH6bsKW+13v2ReqZOXF/AIJkZ86H+OZzvzjVFApYUl6JwM4TKdwyGbJi3XaMZ9VJ7wQaFoQK3KsRNetYZ2v/1FC5ML6tPr3QXLLBoJCU1t5rJjsJyKmbjdsaYtqiQVK1+x0tn2ncmwyhK7+Wz3vo+NlLT/dB1nujSSMS83xuDoTbZACvhLewdp9G3wDA+orWi16knf0lSx4t5hKzH3ZuOWZIhxd5eLpeuTA3ZsNCUYxeCI4uCIlcIzTkB9aBYzieJe6W/9v3TJ5D/W13KcxNMOaHTyyB/v7ohlodbx3lQgapzzV4DdCCKWFOgYavXiJWrP7Lr0Wnby8sLo/NMDl3Y88Fhio61Ja0AFiIFBPOQ30JoJyE5VEJzmAAz435kXVwC6JJJXK6ovnf/Ia2ZdunVB7Tr39UwKgkop/D3vkeFkMHRsDpB9SIpHHz3Ss+dvy1Ld2xZxdkAjOWXsQD7uOSeFjKJ8+hGddikgS0u0TvWW336sevW9KVT1C0W0jaSsAvZRouWrVqqpL3nIamm9mbNdWsRoQTDI/ISyM98b2+O4WcjOD2Cufec8zjafo9i02Uaken2kHY/7TbiNr30j+Y4dx0fm521EESYkHDOjAy6TfSAwiBZMSju88TlTI77da4DjRqSs5qFP/uDczEFd7ph6SQC8vsG5oDeHxHHmD0xJcbZxQhBLoa6IDaq3rR946Gd/szJ964LadczCwc6Wa3OLEb3uEySVH9q7t2/3PXVlfb+bSjyorYgopQwcXBC7/4eBz2bGoIjzy0iWNJPW0Vo1VP/SAzVrP12Jqr4R3IbZYA6GiM7ccCib+7rKPpySASGvNcib86Kd3xlCBoxBMxlAQQHUFVZPYrRr78WCXO7GBbQ43dK7Tnae7sxVpglBi7gFXx4jQPJ7BwO/iwARaKU0rWrMnlo1q2qJc+BSIZoOAe9/qGXf8Z7aBgZkdghrN8kI7sfiARu8ITvB1UEoQiBSqdrUR/8Itn72riU3p+LRShavqfbaFguEnWGISKNd/7dz8OG/uCndv6NW5wYZUFThAHgM9PiF8n1BECAQJNAMYmuQfLRBZRrf9HDFsnunAVbVeZqMwpne4PcmUsms+Wry7YdVvAxREfsceSBvJ/Rs7sKDf8QtF0BEBiHTvjtxvXHST+SNIADArw91w6ikAFGJBH7clU4KnsBdBBJqCO66tfESAljO4HlvwyMEymgZ/OovWuYM5hNiHOfcYjNBcIJJYRUnFL3BNDKjaK5Ul+i+16W2//nt87ZoFu3sNk9C1csZ94uIQxf+c+vQrr+4OTm0P8l2lhGEvHYS9Ll6JB/YwcOaW8Y2QVpBvmQGyYL3bC9f+OFVAKWVvsDIzve3PLBD5zovjd3tjFQwNf1F0MdVYttMEjA0R9Pz4i+iwtXm+HUwC+n8MOQ7ds9mu6vVaT7gGxrQilBp4dEdxwan57QCFiDXpLvYDJPw7D9XSCMiwqoh3tP3wpX1C53o4BdRmDUi4m8PXzp0vKe8wUxVE0LwB/24RTlfZRboYfUGCaFjeSC6THWqT74qvfWVG2Zucos29KREGLehdai3//gndvKRj21J5U6AcF68IOw7vITd+8k3PSeFQIpAKQSlSJNl0VBirkRXfnpbeuY7NwGoiIidN2Ae6B44+pF91rG/3jh09lunEBFFgmI/8zkjZcsW6vKlZ6xoHBGRAQsGGgSmCWBgtmMgC0HReU7q1ops75Gm4qelG7BSeLxt+PS5vkSDGIs2kqDtLUjRw2AQ3qQsHbMAnrcsfSwdj1SZ2d0+uMgouvQ//+Zi1YguFVfg5U1+AIFgDJLgDIXgoCuTxuiENWy959lq+91bZm9xZ7k8OcaMbE7/uvlsz773tkTPfHmDNXpBm5QHUZyxgOLkxeGBQm6ej97WTwhApLSKl6vB1Iaeig1feyTRcMdmJ/G1Ea0IcGdr996/ao00/ds67D/CmTM/WCL60nkDYvZHC4kwQEkqOfV5LRKpMDKxQNcO+rOrYIy8WfxdVQQlSYOQ6z5khzQNNzKg95zp685gNSi0tOnUMPrhccd8CQSsvABYayqhQXjhilqH6fL/ofGgAzzS0v/YQ6fxpjwTaBblV9XdmX3iCZGwABQutkmJjlqinj+n9+gH71i0QRu68XGA2RB5IKyL/gLn75AU504f6979Hixp/e5iHu7QwKxABJkZ3ExAfBM9A2zx6cRQzzgqjfEq1ZN6dlPFzV9vi1Xcss55PQ2oLM41n+165D1DyUvfXywjXbawSFI3lWdaf33OvOsxA1AgXr+xrh/qMqa7DSW0qxYbyxUWBQCLoNjDkO85Wglg566XPPoJvYkjTUORvEQ84TwEzMYvX1dBQGQRBKqJ9vSvnl0xB40Pc9DZUgAAfrbnUk8Ga0EpS4cn02DAB89Qc55hYOgDspAAzii5MPj5Ny1Km2wJEX8vRx8Ro1twprSi0V6M+WUOqyo/eGB/z8PvrCzt/c0Myg9opYzAyNtDvCFQGAZLwaxPcyvJhniN6qt4ydGqdfdFrcScBeAIjACVlR86fLD7obclynt+MZd0n1YWW6QAY9wnmebf1AFkR9wh9kFIq9iMWVSx4gxaCWMoIuH5QO6hHUJzFgOBGwDZzgEPnmoQu6/LLSzdsDy0ANinWvMVNlsgoincKGqOYHAZWSYRMQGrlTMS50rj0WUuPecefRSB0iLZXx7snZbVZSDg+FqEMhosugv4ANGAhJymIfX+P6re31CR2Ow2BPy+ubBpOxKWfHtzfvh8uz3YlOFcvwggqFgFWsnGkmj55Opc3/FLA3s/srQsezjF+YwmQiVBrSfLmBGgwE7eSuB5ZoigCCBLpMbK1N5xoGrZx6YCllWJ2HkAZSEiZnsffLh/7wcWVmaPlIIe1gigkNAZfDeK3PvoDJ1ta1axaXMC4d4MuUcrGq9b06V7fwGQHxEJdDGjGBEfBpQBnmjR844WZGZR2fbK/FDT3mh5dQNeB3n04wZ070iu6+TF7CRthl+jJ6D3VFri9w8ihE1XjEePxKxR2DA/3eemGK6AXxiYCNWJ1oFTj17Cha73VXg7lIJN0K0CslMWRkBEJtG0uLrz/KtvWbeaRZjU1bMZfmdGPpvv3bZ3+NyPE/nOR2ZGcm3T4pYNEbCNURhEYURHob+krg9GumaU8UVkzjEiKGYpmNzsluOdO2KMtDz+1wwvAhFByCcaFc66e2flvHctBkiWith5RCsCoO2h5m/vGD38qc0V+dNoizZDadCb041IpEsjPfHRzr2tySnT5vhzJ7yqK0SrV6T682lJc5tCN7325ntiePaSFMxPcba/ZCSn7MHTw9HyVfCUG9ldS0Cfax++1D1Cy4EF3EFVIAEzEywYDY3+CA8EAWamGA/AmtmNpU6xA4MbPADCjuPdXaNUg0or2wa2Qh7RrkMsBoc9SqAFyoxcSVnD9OcvmHI+qnCaOXReZZpldBnKzpx4dOjEV3Kq7Rcb0twGnBsGnRdBRWZ/dT5jjJlKchfKhcVIMUgoOIrNAI099sUrVhD6zbiIoEFYRNFIdCYkln5ga7LxDZvNLXMOfzAyOHjqvkN88utbEiPnxUYRZUrzXieBq9iOcT+MtD+YSk55uRSUqA2g07OnSmJKhxo8W8fiVPucmdy+fY6THtFY03kBgAiMwPDQeXWF+tkNAOjO7GCe0kAMLEAEYsakYWB0gQQ0td6zF9eeWKg6Njw4pyHdWEjXuX/edbI3meMaE2y5IIUJJZ04pvpMpsVIzS7ran/xqrXLHNkpXW1oBiQa7fzVjqED9y6t1CfS9mgPM6GAEKmIoIgo8bqQBEihY/KEQMgYNvyU0MaCyIE5hOCxGoKolZVUA5EFw+UrP34wVvWsLY6Jue20SrV0H/pkR7zl+xsp08bGiN1p+Arl3eZVdX4Ecp0HZojuaUdVWR8Yuuw8mHQFlc1+TI3urtPZEYeCFsduN8AcUUDx56qd3GMMZyA/dCEV0rI8jYzH4z4U7mnOqLxEzeApZH/VBmWPAd2G58eBjim2IpgzyWopi0eqHDES+sUUJFtk5PCF/JQ8G79E08oSrrP6O7dzeHE8McwBhzgVseHODVXHSiKqVMTdRK+mGII00vqj7UOP3LMxNbInnc/0ahAkYVECjBI4X2FQf0GCQM6EccSCmZ9FJrG6c04MxjRGStVAal1X5c1fOh6retYGCMhMxW4+27P7fSOJlm+vgJF2TSBEJDiue7tm0jlb4vpSZX7wTLO3UP01ywAqEi2bPQAqCkjozscw74fIaRcLNxX4TT9OTVbnQA+1lgMM9d7QLMepS4OVea2cZmMsOJVRmP5xzF3Eb5AVRQDzJiV7AIBc0/Egu9HcOdza3Cn1RtYj7v3zp0cbWzpAoBCozOszsKBKY7t+wepJDXK1s6XNYErK9T24a+TQ321IZU8JsM0ATjQO8NogYYdl72sivmAK/bKyM1DL7T6E4KBNFtASLVcDFbefrVj71a5IauVKQ/8BAJKyR0482v3wO6Plvb+Yq+xebVmiSCEUN+oK2RhwkoYg2/vocJEyrwAAREpni6bEmFoBQkHO7FmXiONlIiAsKDoPkm2vEru/LyxyuMEA3TagS1kcedCYLruCvjyXYvZ2OwQLNcyuT+XH/EuH+jnTNtCZV2WoFHkaEfIaQJ27L26eR54gyum2ZkLGxZPlzKy60tlXmqniaS4QSey25t59n5pRmj+jAFjMhiv+WLXgIysQrKBLw4dro86os7HPmUGABTXEKtRg9YuPVaz+vKXiM+eDSxECkZ252NSx8z01VcPbpnCuVyOgIsRwxhXAsQTHSCMAwSjY/SdL3GSu8AmpeHV0JB8FYA4sDwmNQcYCTtENLi7gKT+Q0LnM6PWQRj9uQHcPqIRL9JjTsdu/VxgpJMg+e2iIUA6qKyxVeAvcIsC5zlxWq4SQZ1XkRAUhQGeGhbnp7Id1x6+OADhq2XDz/NI2ACBbi31lGtK87sDZ+89V5g/Vsc5qML2SznocE4+DKPJUct6hL5gcBTos/VQERYg0x+tVZspdeytXf64SrfqpwVYps876BqK5c7U628eakcQtwEC4OuqtpUANGwEBdRZ4qKkMwM46fKAEmQ6K15XlMJE16lsS970zsFciY4GC+epuYCJgAbEwr3RuYMQ/0N+Ah8LhbDrlhi10ly0Gu/rCvXDBJ2DuWh5q0vEIQMHcbOfPp9szkawuMyUs9OdkmehBgZ8bnhprBrYgWJiRFTNK1dUVZU2nidhtF3Lnf7CkJNMlIEKIENYKgz9lAB3+2BNKcYC2RAj1NwqLzxKY6qCwIEh6utIz3/pg+ex3rjJDhlyrXP9zqWhpUlSin/KQ1sImewrwY+S8pO9kICH73Hx2VPTIpUrggV6gyvqwlweCipalMJ7OUB6igs6bc1ayBG97aENyzizIAEgcVUyg+0avB5rj8RdWsj2RUne2oIyFF4ypQrsnQgYQVOl8F9Qml6bH/iPzH0P9PZFSyEBWxFLenCsMawzcAzUFpPHGacaq0D3QWLmiNLy0xg3PAggw0vFwU8o+v0lrm4mExo7FKFygwfdRwOaESRdfKA8oTBYORGZyesH7t6WnON5yY0TyTgSNVNWMqMb+kkhXWd62wSIERd7QQPBaFQSDM2ydZcrKUgqGRlWsytbDKgrgNQs6ERpVeXUGp19KJjrK87kcul09vtCOPPmqm0ebQ4+4s9dVXlWA5BFj18Gh8HFPwTraPPAoiz81PjS7ChFY2NyCwIHM0fqa0ivYNKu+dFbEUtFiP/9S91BLT4b7zd4sAUNY8LZM8RwVC9yXAIDAxjkNZbOilopflUYDEHv3v393aeu/rLFzg4zCKuDhGM4yMHiskkDnddBIusDkxnGLZorDQHLJcNnKew/GKp+90bXLvdw+kh06dVxyl3rdPAE9W1yXFjVZvr/fi2+jiwIayxPxsgULjVfe2M+dH246LfnWbhE3J/EPRSKI/jhk9oeUecaTAAxRFS1dNF9ZybT5PE8fbYdPd87z9F9umB8d6vjtHV2Vgw9M16zZ9MJKyIwBIeS46zctBJAuhV7Q7v7k2jInpxAs+8zWeN2rtwhr28wAv/4stW7U63GnHDogxH9cK+kKzAOLsNOt/LgX3dV1nxhAc767kzMdlay1G/+hcPRZyCCxcGiFXwYt8q/EZ2FYALHScka5XZ39rHhNUY/7Zl+2mVV4fInk1YQEuNKk3BsA0Ne8VamQfkGkAiOKJ2uTMg/FHh4BPTwFnAPc2Em2hf/lHs58A7txXDS8rxChWKghnxs0vs9X6zyESE/qcesJ+mpcT9vLdelP9rTkXkhEQAyFnS8Bk0eXMkN/F/GKPeLxs1CYbPuHYgQQVACoJlKM6y1CM8sT0756XUbFwy+L8BMSI6LTAXeFCqHnEGSVpiSSHEatYjJGmOwdOCDIRbrdG/7o7mKbccB1VQQZLFBW/PcKJNfiXlyuzewJP0vwzBtu3JTjqoU+1yLleFIjs0OPWeVVmJraSvbhStE58XKIcKIY2mavzjLIZQhQUJiG7AiXJeqTRSnOp+lePNnP8oYA9N337d2bY3QmdJOZ7+dRXMEZYuxHCVDAogFQQRKH+aOvXz5pUkVySpAYcP0+/uXnh7duP22nHUsJ9C1ynaji9t55vhWOtzQKMChIYYY//LoldQ2VyanCwjjuQ3NeAKOJSOXidhn43SzROYGg/ENCUdbv0vbV3VewphAghUIqgjo6pTOSmjEFwG9aHWfncOkv/si3d+883RVJohbRyKHB0eL6dRm9sgAAKFROcw0KAUB9fCD34TvXLI3HYknxnLtdizDAL/308NZd5/KlolkCGjIwahnzBIksQORAew2Z4gsRkGTUO547GVbOnbKcmTXR0+fu/7gB/bPT1at6RuN+C1QgtxT0Xfq9B4TsOBeZW1UZ6YK39Q4fnFSRnOIAznXAFECAgxd14oenpqzMZG0gIvD88gJOP+LjK9yDxwAV8WF4acvwzobK5FQGYHWZ84K79EombaLh8/+FMeg1ITE0AFQ8HUqBjUsIzOG/c6FhRmFjpBSi9ZvPAJbd7PrgXYY5EATAnpFcx78/mLnlkswAI9EtnHYgIR7R7dJ2Ua4iFsylrr6P0vgh/pdHMg2/bp01V+fyASsICQmw/Cl16MlIyVFXVsQH4TUj+NCTf4B/Eg+FlaUjPcKiQdA2v4MWQC0AGoSc/xYtaL4OorQIaRDSBConFNedIzzi3zovGAoAwOJplSNK8jqCkawIaBHRwqzF+GiYP2utgbUW1hpYNDBoYNEWUTYvcf1Y86ANcBWEl+ceumZRJr3yrGUlEBC50Ok/VE+5DAnoHgI9bTiiACjs4XpOTf+jkqLUyVhECwBAS3e2I49VDII2IGoA0QCoAVEDoQYk82cwvwRAM4jWorWI5G07r+tryjqikWgizNE4BrkA2cF8LK4ZNFlW3v9ZZH4eghYUDSBaWLQwOPcZtGbWIJLH/KiuKE2WXMWnun4jdGksM8pSVikMjvmLBDozgnM+MEx1GYsrydox1dqZzxfeA3d9T6uNRJQeUjYr0ACqIJn1uV0UCAz5BRQAGxkyOVK7Tw1UXh3F6PbZlaTL57/l0Mj+wzPj9mmGgjn1ocLfmAx4HGoPCRBBU7zcoroXPRJJL1lpRgdfflt2F/kjp3t6MlhKAMKaWXmpPYY5cW8onbBvQ0AAJFrVl1tDAIDMwoX58mAmN3CpO1uubVYimtgfF+bXnDzJrM/mCJndgEET8iimSzB6Q9N2NWkYIjSKS1MJRV8r6wEAxzaZOPdJSxTOtWcICvgBN9edMyldE+E+0SyKvOeLXsbqpiACBCjKV52hMRTMM8Ces/nZnUPZVkRAlsuf5BGRQITjtbety9W95BGK1ykAssN6QQnNMimmKHTdhbweMBAGiljdtKC3fOHbqsAbuHNZ5kVcJ6cHDndVjOQjztAiLEiSgimd/0hF/OUdIQ3zpsQHzTkjoDt3mI2LvZn2vpwqRbbF1RuFGsTFLa0HBpaS7+8jQBhTueHqZKwisLZuPEDPrEt1W8QAjN4IszHmBcFcTAKpHwnaDHDs0nAZAISGaLo7e2N1sqGhXDp821cxswvFB5IUuPIbag3BzOsE3cfVJduOdp4ufJjjRmkQAFBW1eL3NPYmNzRhpNQCILs4GyWXTzvMoUwTRWkwsiBbtureExSdOst0kV++kCGAggjYOjB6/uHjo/NsDcCmAczrFxy/suEWBRUIAMYwB8umpS0Yu58IAMD59tH+HJYCEbJ4AlEMzBIpeCkJ9umYFovqNAylU9HSIGt0wwF6cX1JNqIYkEIjVcaaNIYmsZrbyiCU1wInLuYmZ2w94GQnnmssi3BMUWr5tGizRQBI4XzWaKKDymv27713cEMYsVPwnR0dJu24Cu86U70TRqt6UtWaezP95be0qHiFJYLaIXTAU9gReplyyLHJOaEio62suBqKLR5NrP7cvljlxnWeo9IVLjd6PnCwvalP6uOkSDvNfb5AmaWg9hMMJghIJCKoSlVffuG0iklm94MxAv8Tl4ZtDUlAcWzuvGm5/twj77lKAYVJKIoYppRTV4woGdAr3XiAnlVbErd4BJjNEd6bZIbjxzJ0WpRACwqztA5ZlWfbhpoLyX3X2XT9vIqhKGUBgQTIj8gYGA7kg1j8s5QgsBaVt4V3nKaFj17sPwIgwFejPzGmLEzxuTdVrrsvN1B/5z47MUNZkRgBIiOhdlxyBBAFyWkkJDJ/B8BECilRaw2UPqcpdfOXj8art9ws7Aj3rwRmESFCZQNkv7G1dfKoHfekGOIaKqK/lXlOVAHXKgQBYqfNrU4uTKksaXTSGAo8eAIAOHK2L5lnCwSNn4KIO5N9rINsyBJFzEQXiximVZcMAFw5rbuuAd1YHStPqOGcGDuIMS79oV9FeDJlkc5QOe4/19tdaAPmph1r55ZVlUinaGGFgZYf/9CJXjuQPwDIPHBGASSRfqjD+37eNOrKja6y3EIAzBRpnFm54rNLafkXHuwre+HZ0fgsolilIooRkROimREVIqoIWfEKZZdMp5705vbM3I9sK9/474lI6epVIlrjVXKzWowF2oPHOg8cuJiazQJsa8cCDQKm6Bjs0nEChQRHMwPHLC23zCu7SIgRzaCDTBIRUtbWQ/vP5abltTuZI+iSNNb7ygtY6HfqRDAPCxvT2UK26oZjOaZWpRonl1ldrZ3QgILMZo5wwQElQJEWYX/znICHTnbG7rwFEUUCJo0mPVg4uWzOnKp8c08nTDW1EzGDDMGf1edyT97X3GZcAWAQlbOR/99+WP2nTb0HV0yvWFZsiOd49TMjuldWSd0Lbympu3VgtHvXzv62h0D3HJ4kwy3VoodKhFmRSmQgXt2vKpc2J+o352pr1swFVbnZTSDG6pDHzb3FOZHYn/9xU/mwTBa0SFzCHcEcyCSkW8UAkvxiELNNce7GTYtqY041EIOldIWoTl4cONcyFFvsNhGLN1slcBgolkOg7/8alUGYO7k67jy3G7f0HVWUnDcpcmJ/NzSI2YBBivpkiJ9jCnsFAGYmRgW7Tg5Oz2k9HFUqVMUyo5Ap/uJVleeO/EZPHbUjbAOT2xoSlFUIFTCsLuNhhHPSx7XwiR+difzgXaskWLS4OlA7IyUwURqvum1DvOo2ABju59xgL9tDF0VGcmSlS1SkvByoYq0PTtaOpPKqd0HXPeobO5q2PXi+dLMG1CzmdOenU+G6u0Cw9c0BvrGPosklfV2rZy+4ycHgGN/AbY/1dGeoCpRCbQtbZiCRqQ161U/EscHISTe0kEriQG7+5JmT/VB2gxZWAACWzUwMRkgc9+UgmLFIfGa/Fx4J2JTPuLk/WX+kuf+kU87mwrTjxWsmVSa5AzSL8tpBx7XMQyh8GyyiWEj/9lT5wq/+39ltilDx76XlRnTd70VYm670ZBlF66dZidk3RZJLlqrYjLlmIqyIO+IY8fcT7rMAWwqtsz3Dpz72g/ZVQ/k0CwjJ5Q4lwdXslnPM9CGOWzb88ZrKYyURVapZdBBpzg7FvzrUW5e1YyDoJDReClfo3F/0qCEWAcyoUa31ZSWTAKDAz+IGBPSKGWXxmPSD10UEvq9d4RYV1gc77e9EnKUa+PXBjoHCB0UIJAKycErZgrUz7GMRS4NC1OgayriRIjx9OHBAdGewIAgIDefT+hPf79q0p6lnvyK0NF+5E7wYsP1JV44JjP/LaC/w9+9AMWo6gTxA5i//5TG+MNSQNH4dxcKjG4sx4OXsFlbMoVALqzLo4FdtnFJRuF+ymDHWZ7uGT+9rgjlO6VX5o/jY8d+TIgN3A/PGENhSAkumlVwCAMu1P76hAb1oaqqxlDoyWkB5wpVi9KWEeWkX8CxMGVvBT/f1zswLZ5Rx6vR6BllYI4B6w22TuhI47FrI+O30WMzPODDeDb3UA1mYOuwGfMvXTk8/1zV88vGBOrh/kJNOeL8e18MU048iREgf/O8jB7adrZmnRWlGIZAiPGigLi4FQwJRABSJjkUANs3mowsmly10qoP+zBo2vic/39vW2i9VlkLSXg1XnBEf7owad1x50ToQQYxysHZ2ee6qSvnXO6BFQKpT8Ybl00vOWgoBUfEYjv8yW6WhO4VEgE92JhsPnOl9zEwC8AsgRKRERJ6/fNLSmaVd7SJMhMiOW4bJ8kLjKCAQnTlUohZA1KLkeO/kyjvvO5a6NDBy4YmB+olfLMLCIkqh+tSPjm//14dLbh7VMZsBlLso0S+7hnsPhJ0pBv5ITrdMnaYefMtzG4edzZKDlKAiVBok+/2HO6aNcgzY8HQBstmxgggqCL0JQj4vrVlUUnfptfPKJzkHwht8rJuThz5rcaozRhlARkEpsJWRcM9GoFvJbzYllCGogf/a2mybKpMEMwgUAS6xVOnbb689no4MI6IIiqdgK0hpipjbeMI0AkMWW/pAx+SG13zhUbzQPXRGEVp5zfmnmnJiZ/wGEeInf3xi+98/QJuGdMrWKJY3DAlxzDEbQ9s/BkAmQAq0IqZVk/pP37q4fqUISNALmx0Twt2nug8f6UjNACAWd5gouucTBj+mkK/lCExfIAQmElzYoJtm1qZmOp3rN7iDv5MvPWdpbV1St7MWrcIaYQmd0Qq7P1xgawaV1Sg/OZhf3tQzctpUCgOGWoQkAPLaTdNXzE23tYNoIkEGCIhwpMjh0P1oGA4yWovKMerdl6Y0vuSzx8sfPtO9N6Iogka8o5/sGy4AYmu2iVAN5vI9f/avR/f+wwPRTQN2WrM4lsGB1KxwiqxvU+xWC90RFxpAM6SgF//yhdPbFWCUC3oW3Q6hb267yCNYDUoRQ8BWzI/yWFAdFABkd5AIIALHVR5uXVh2EQEt/RTctycd0CbfFZnXUDZn0WT7LFmIhMDeQMxxSIgxOYkIKETdqydFv7X1QmthlzcCoLBw3FLp9798+smUGkBALRi0HwsNCPKdixB8pZjrOCRgZrXkhfTh7klVL/v70yv/5f/ObWWALBEqM+YN+MkCMgKgpcjafbZ734s+fmDwG3tKVw9kS2wWUBIopRvva/AZ90BG5ckJnChNKKAINUFOrW/sP/GcpfWrmYUVkRXcERAAz3cPn/75wdyyXB7E1my5PZGFB87gwnKmk3tvgjVTiXTBs5dVp64X/vmaHAo1g0YA66Vra1pilAVCZEQJTEsKP9JinxqdAkgmr+SbO/pXdA1nWwkx5EhKhIpF+OVrpty8ecbQMQJ2UsGCQ3hQhRYYjxXyZhbjj8eaFaDF7fkp8N77c1te/rkDZ/Zc6N+vCBUhkGbRzKKfaCoiptLnAblvNN/+iR+e2P6iT5xcubNl0rQsR7QGtoRdkZX7Rp20yjV0x2BAMGIsdCdlKXN6q6B2+Nhr52cUYnTs3TdH2S//7GxHl66LIZrpqOLuBE5wcBU13j7r2et63AoTCt1UPdK8bHq5w3E/MwZvervVC1bVTy6VS1oLK/BnU4FvAHcZZRqhIbwI+eJofeq/t54/ZVgjkSIZjvrUnfN0nXXRdkYJmzMkiqmgBQc5uaViDOfSEJBZsqk84jCn9c9O1Cx40SdPrvjA/Sd2nuseOakIFREqJxVhzWIzi5YrjAFmEWYW7RpEIgJZCq2Mrfu/saN527M/uh8+9XNrUzc3iqBiZvH99wJWCCHGTMLdPxiYdeIwhToV1epdt6e2r5hRuYxZdIjZEBMBTneNHP/OQ0NrRrIoIkLAZpVIyOKXQzMffVMnc8NJKU7EbHjhysqzEaKS64Wu8+/NE3ROckXjr/38I4d+dKpxSU4TawDll/J4nIJLcDP2/cxnJ86P7Lh3SV91Kt7gTpL1dgTNtlJkff2Bk1s/+GO1ZSCftLWg5YmWJAjm4C7hzwQPlYDQd6VHMaN7SqKMlepS7iUrSg68fG2trJlTcVOJpcoe7/051zl88if72lvvf6h/7rHu8oaBXBwQwKkAitfy5HpIu6XSoMW0N78m5G9rNOGWQh0hVrdObjr9w/evnGSRKnHnZgYBTQj0jn8/tPvfH06vzUlMa0DlNUcGzdnFz9Ndn0y31I3Oc2qMtehf/83s03PqS+cXLp4bHtAuyH5xsHXnG/55cEOPXa61iEIpfBAFIyUEAmMlzA0lUjpGWfWODT07P/P6xRtYRAdHFhvXTmEikNd+Yc9jPz5evyTHEc2Cyp0SYJ5zsGl1nLEVhXmPw3ERkdYsqiSCkMIBmFra275+burcunml2UWNpRUzq0sa0yWRimIebprFvtSbaTnVMdx26NzI6PZjAzW7z+XnD0q9GslbACiahcnX24qn7w6WsMNuqkU6JLziE4qlkBsj5+1ffmDeudmTxgLM/e9DLf2Hbv/46cWduUkgpr8Vwg0T/q7qe22jNwNSEEER6pgl9LI5zYe/8c4VS92GZriOricMaPff55kzWz60p3dv94wGLSAiTP4NApArTi4036MIdLVqoZ++b/qB1TMqVxQ+IKOrQGofHG15wcf3xY50N1ZrsUQQyQO193ACozHkMq/siXC8bVaQkMUWFESKKIYoZiClhuFdm/Pb3v/KlZttzbalzKHLfY87j7XvecN9J5Z36RrLVqWQ1VGwWYMi1CKC7AmalZML+ZrjcQqC5u/Er0d7xokgEEHMV0S6Il+7K/XgS9dNv4UFtJnq5u99bBqQ+Y7P7Tv1s9NTFjCg1lqrIKDdM0+otzegnHb9uIlQV0QG1Dffktx5+7KGDZrFVoTW9QToJ7y6EBE1g44qlXjd5upTCWsUCZElMO1VxhH/BxMRcSKkMGOPXY9/842T5bbIaDD9dQ8gzKLr0vEpX3/rvJa6SIugaDPYwVVQegQ4eb1wwRCHIcpAAgVHh2UQQGZRQkKALBpI26pitE/XylA+SmPCpfMDRmyye6TGynBlLpsnW3SOCbQws2LxvdtR2NfVBnUTY6zuMNy5iGZsnQBDBDkfU/2Rv7gNt7903fRbtGY7CGZ3oSlC9e0Hzz60ral0gQaz+5jCpuUUOMEzmfbs6cgdreGYuYMGBGbROTWrtP3S5oW1S5wdQsF1dl2T7YIISUTkNRsa59dHWwdYtKIg8Szjt0qLJ1d0R4kJMZDefal+5ud+cuIRIgPggtdTmsVeNbN6+VfeMvWh6lgHKUJWbqsB+s33YQVesHULvOhdMFjC+XsCEAIRRGZQtp23AAAVkVzmPgACiBatNLDFxrkaHXVagO8dZ4S0hGc9eiyN67VIAIAEEcR8DEcjr17Sv++Ddyxcr1nGeGE4YLbOdg2f/OgP2lcP5FMsosnIQ8K0HwgZzUuQ9EaH4XB1N4CcUhl4y62TTsQjVlprtq+nw+C1BTQaD+zKVKz+NTeXHSyxNBKiDjGcxXQXUqTfEAAYmIbtmP6nX4xuevB4xyOK0NIFYyUUoWWz2C9eOWXjl++q3V4d7VQWASOyqVgiFOkbKqQRC8YSSzhZFQy3e7NRCeJl0i9zjHVHUiCCoHIEUgQCyj9PiJkq69ONMoZuhGDkdnY7i8iOR3XkJQv6Dn3lratvIoAImTmFQct4AQC0ATLv/LdH5cJgXUJsbUxpgjNvWMZtXpeAHgaJhEGrSbG2oZeunzJPRASvU7ela/amCBFFQN74rOmTq/BiVrQh5PxAKAFcFwwRQvG2O2O5TQiI2GXXytv/7cyci32ZJqXQKix4WISWrcV++frGTV94den2CmpXFgKbwcLBipeEOplRgpG4yJTlkHs7hWYiXqnJyKe8gvlpoOew4CzhlaGkOC/q/1EgosguieStP5rddvif/3zpzIjCBIuMGVenmTUR0r3fe3TvtjOl8zRamgFI2KkoApux0W40ce+PFLBRZgoXECpOxxjfuLl6f1UqNkkErrvD4DUHNCIQi/C0ysSsV69P7o0rmwgs7Qlpim61GMgNwz0XWoDEUnx6aFrFPf95fEQDZB1leujRW8oIjF61ccam+15Xsb1OXVJkzkEaA5QhBkeyXeZ8iFLMt248M8bLMCYhbDCEzD2kUPQTQDeLL4tlp+iBIkqhnYqOWq9Z1LHv396xbFZJ1EpzEWBpFtsisn607+KDX/0d35KRlK2BlNc5wf7OKG6zbeEuFtgVEFEQmSZbrcNvfs6MWeK5W16f1zVfZSIif/6CmfWVqiUrkickM/JS0CM3AURB8EQkY8BmalLMovKs7F+frl5w73cf20OEpDXrQmbGTUnu2DBt07++ddLOyZHTWdI5pZBslAAl5vbhBQ6pCOG+R0EYY7UhwZSErlgZDLiVglduD88mhNAMR0QJzy/0mA0GEs2WnZMy7LT+bF3fzq/+2bLFsYiVFIdbLijqaEVoHW7uO/zub7St6YU6rclS6BwAxd0F3SqUR7Sgn34IA7AGFG3kqIA6rTL41mdX7KktLZlc7HWfsYBWhIoFeFplYtbbn1u+KxnJERpBudfM6t5HT71VbFKWw3uKIGhga9iO6i9vj2z86q9Pb7UUFZV8KmVAffvSSRt+/reLT908uflCBEYshWCTU01xc1UJyCDDZfFx5Me+OASuFKbRa//CMfUjDA3KCqgRHYChBFgOZCAUTZKjKnWBPvWy2NZPvnbxBhSIsAgXqts0s02Iqrln6Nwbv3amoSXbGGMtKIIoSE6nPBWwKRgy4/OZDbdbjhkkr6YnWrrf9OxZS0Tgus2dn7QIjWhKxW9//pzFN5V3tJFxu+DQZFVHQB4yAsLCcq8bdgg0s+rPl9kf/lF+y7d3XNhmKYrYmouCmln0gskVi376wdWpu9cN7EpTj2WarkGbLRwC88gDm0ZAzeae9oOSySt52jmUYkEaLp5hy9jJYBI6jQqyM1UKAVFYoegoZtTy6pb2+989e/efPHv2FmYjdStMM0xkJqtnKNf2hvtO4KPdk6pZRIt4I8oK/FHcZqnwJBhP2O/k7IgiaTWEf/WSaUfTcauyWL7+jAc0IZIASipmVX7oFVNOl0b6HaMHDuSWWJR48A9roYneJlKLVn35Cv2ub/Zu/pYBtaWLiIdcxVw6Hq28781L133pztS2uaUXBi3MKhBmMsP1AIpZ4CKMW5UDMaq2y54KA5EfvBpccPkUezF/1yIUUQpsIqZK1anesmZw98//bjVvml+31lBzQIWAYgZNiKprONf62n88NLz7Yu10bYNmFuX60BllojkEhquArhbEFcaQt5IRmJFzat3k7lOv2NC4jlmu24Pgkwpoj8Zj0S9cMfnm58weOGShVkSkvUcrMh5mQgdGX5wvIAyoWVNPrpLv+Vb/5n/ZfmGrIlRipgtxYerjVsleu3Ha5l9/eFnnG1f37amMdhKRTUSojTIwPBw0xJax/34wwAJc8ZkijDV3dK1/sdDbAgBBAxGLIrKBEJORjHVz3YWWb/xZ9c4vvmXZ2qpkbNJ41guaxSYC1TKUa3rFPxzIbW2qnpXVTqc4uxN2fdYl7O4lIWbe0R4Y6z0kQEVSZXXAva+fO6QAYm5g/4MEdGA8AX3yzgWJeqs5SwboggG2YIx/hwco0zXhbcFOSxCDQiEL++xK/YH/6dvy+V+c2kaERDi2+IIASISkWXRjRWLm1/5kyeofvHPS7hfPbn20XHUopZgQiEmRJjLva0wvr0PDSbDp9rKJRzBvCVdBobAaiABEwKiUBiRMRLPWorLzPZ94cW7rL/5mZer2ZVM2MBuirRiYbW3KzsfbB47d8ZkD0Z3na6fbGNUaSQm6BXwp4lHHTq4cADISACrvrEAW6XQkp979vOS2ldMrl19vAqSnHNAujadZ9Iya1JwPvbz24SQNKhTQfuEAi3C4BeAoGMTuaEJQC1CfXaU//hPY/J5vPPrwKPOQWz0sflA1I+I23VS79gd/tfqmb/5p+UPPm9FyrCLaTRawYi1oQjcyeS8ZoF8kHNXGzThClUmT/wfN0v1uaWUDoqAiKo2NqOVVzR2feOHo1v/7u6XZtz9v7pZEPFrugGhsimHkqWwptHac6Hzk5X9/vGFva30Dq7hmARU6tzqHTc+6y6s8SsG9dmkmBkJmhVqtru1ouufF81azXG76wfV3PanCEkITId9828yNvz2899APHytZChDRWkSBO1o3UB0fEx4x7AUt6LZ2ITKgGrTT9r8+lF1/rv3g8X+8e350akVipi4CBDf3cyPN85ZPvvl5yyfz7x5r3/WN7W3RXx7KLBuAemtUR4A1gSKlgRBENAqGKw2X3XXRsRIQbcBELGYmPAkKihatAIliKk8p7IB1M/j4a26u7Hj+isULSktiW5w0wu01HBMRvUiJAP+2tWnrh+7v2NxhT0YhYgFQ4uEOixSKgqaSTt+g+KIwIw1lIQSuo4v46Ttn9UaUms5G7zwBaC/1MBus+vybF1Ye+vCBvlMDM0oJxZwxIGhoguPHPfStkfzZvAgawcroEvtXZ+rmv+Szx3r/4c6pD9+6oGZ96OEXHBhFRFzB+60L6tbduqAOTnUOHX/gQEfbr/a31u09k5szhLVWDlOQdyXLJKJURFtKA6nxLfIIEC1StkWWzmtGZiBGRgttiFEeotADN9XpCy9YWtH0whWTy5ZOr1oMAPM9IBNSsfRCwFjyWwqtrpHspY9858SF7+yNbumxJ4ujWCbfSS1QpcRAQcf7aw7sGhA40wiQiE7iiPWXt6e3rZhRuflGSjX8tPUpGI3s3phfHW596HVf6b65X9famm3Lg7sbPTBceQ52iYdWiUjItFCRaBJUVdFeePtt1vb3vnjGipilUszi0FxjI4wYzwRGDOsgzncNn95zqrv14ZMD1r4zmUnne+26IZ1M5LEU4vEEvGVp846P37Vyo7EqM9JJV7f9u6NtD7/5PwfWdw1HIMrDENU93FgVaZvbGG9fNyfVv35+TfmSaWVzI4CJ4L3BIqmFgzNhEXZBvuNk5yPv+2bTlCOdDQ2jmrQWUOhP2QriNFg3KRz8Al6xyb2fgEAkOop59bwZF49996/WzUCRCBXcmwlAB0/kAlohqE//6Ni2T/4iujmjkzYDWy6QvQiDlw/5gSlBEGJSCYUYJBXN05r69nN/c0djx+abate60c+03xXPBVmAmZldfXPw7NU9ONLR0pPvaukZHbjQMWQvqMWSzctnrg2K290/t3T2N/14d3NTeVkZTquOJxpr4pUNlcn6CFGygJ3QDvlBxQzCTe3HN4jpH813ful/zxz70m9HNvXoScCIWguowslzhcfTQl5fsCCIO1GDAJnAxsXlF3t/8oFF/VMqEzOuR/H+dQXoQLShO7+45+APjjYsz7Nla3B8KLAIMf37vYI5BAJqQq3KqAtesRIfedcfz0jPrU3d5AP7SjPGgcXQgHitxj+LgGhmTebFabziRGFEFoDctx9qfvgLP2mff7Kvrm7IVmJcgYUECdy6yZWGyoEUn6uIAiZvBuBadUnd/84pezbOr13tdiHBDXg9ZYB2IxkC4EDW7n7ppw4M7midPEPI0lpQ+aNLZPwGEyzSXVEQk1AYEJCRBaJWnqoirfk331ax663PamxsKE9Md7Z5BtOVQnhZOaj7v4AWDYHGi1wO9629Y5khL/FK1TXDXBizRoe0zP3iwKU99/1vS82ultK5A/kUkCLNIsrXM6lwuMXLx4Mx6ZuzECwCuzLSbf3jqxPbXn3LjM3XYxfKdQtoN0oqQnWua+j0Sz57pOqxnmkVghZrAEcezwVlZvdUjlfxYQKLAgUIQduaVSJqQ0O0bfh1myv3v25TQ82c6uT8Mdv/FcD9ZCxuI9sCcidT2cwjPzvYvu+fH7hUu/NsfN6QnQJApdkb8BjsplcFrDtcdhaRATR53DOCgEKwyyLD1vueNbr9/S9bsElrsYNOSxOAvnpQ24rQ2n+u++Ar/qlpfvPI5BgzCSOQ6yfm5XzjGBZiwHAFgx52iKbU6xYRCASRmG1WiYiGCtWqX7A8tf+O9TX5TfOqFscslQ4c0FgAGAHwWgLc8ewzBU8BUQQqmDu39I6c+9ne9vP37+qbfqA1MX3QLjMlRBFkcdIj74ZQkbEfV2gE9g6FLu2owUKyE5GM9adr+h/67BuW3KzH4b0nAP17gnrnic49r/3iuWUXs40WgBKNrqDGtdx2NZu+/FKC45fHu//iDsBxGwtECJBtzSoWVZBU/TC7fLDt2YtSp29fXhlZOaNiTjIWqSy2ozgd3nA1QGcBBkMNej3CSo3NxTv6My0Pn+w594uDfbFfHR5d3M21JSN2FABBi2bHacQxIBd/DmMIvAWHYymwcg+lGd68QQGL0E6oUeuVS7v2/vNbly8X8Qbn3tBgfloBHQT1rw5feuiNX25e32VPESYLGAODiELg9qdqY3iUXihBASnoiw1oR5BEEIhFAwIhxRRDnPqgMTXcffPs6Jk1c8syS6alS2fXJ6aUxWM11+pM3D2UaTt+cbhl37nB4e1He6v3nrNn9UFNSQaSkMuZXJaFicFBsIgpR1/x6YSjc+HZWgJUHoIAKbITlLFetqhz/9fetmJeFCkhEB4oNAHoawDqnx5o3fGnX7+woSM3FYEsZtM7f+UTPITqBG4ppshhCcfQfkTChMSshQSBohZAlPIQ0T1QE8/0zaxVbfOnxHtm1cVz02rTkZq0FZtVnWisLiupK+bLYWvOX+gaOd/aP9rT2Z/LNXf028dbc/HjzZnqs90yqV+XJvNUDlmbwBYERY43s2hiz2EGfR5Z/CXtpQ5wmVxZgn7vAj4Tau5ihDAfx5HI65b3PfKPb1myMKZU8kal565bQDtAsC1F1i+PtD301q+dX9manRYTIqdEHthXvVHLUoRQLUT4lQGArqumYU6EUDECimZWgoCEAhESUGhDBGxIRfPwFxsy297/yuWbQ4UVp3C090zn/ld//tFl3XY12RgHDRbYYoHWClgQCJmJyNAwAiTOhM3C5txxP9d4TEbRwol/mCYCIQSdpCHr9SuHd9/3lqUrEcB6poEZAK6PGr2lyLK12M9bXH/zj/5qzrFFFee7SfLKArBRdEEVJdjaGrQjoEAJPQDkkFQ13B7juta7xhTMorSwBcbxSlCItUTsHCfsUanI9uYqOScxLAooABi2KdePk2gE6nIZSeu8JGzGiEZCJmUGr2hASwsqdjpJfNOSwt6vsMd1sdF5Xue6BLrHPScH8RV9IlJm9VjveVb+wS+9ZekqEFHPRDBfN4A2oEZLa7aXT6tc9pO/XjDwnGkXT8ZU1lKAtqsU83v0ipzoRQqsf4plmuKd3DAwD8ttgzLFCiN0Z1CoAclmsTRry/hfC13p2EQoorVWzKxsFktrUFrQRGNnMpcELQtALp9GFOTCof8OdK77M1HEE7oqQo2gqdZqpn98dXLbh+646RYzGg/hmQjm6wrQAADK6RdsrErP+N77l9e+eU3vrqQ1aBmDcxCHg7sCJ11soHwB0B3BvYdPx2glKGsNDg31JawIfJnXFgEz6AcxMJ0qMDIi4FddmB0FWQkcQ08WI+UwYHrr2r+7B2gGC9GOkK0WVTT3fveeGY+8/pZpm7UW7TtoPzOv626VKjL+G4lIpPyLb1667uMvpa1Vqs2MlhJhwPGDpNvCFZ4sG6SxCyejFvTbYWD6QKhNq/DPcFlQjxmLARjoLneiqrtgODg7RTybDJQC/cWYTxBQX6PfxIsookjZieio9fxZ7cd/+v7FvRvn1qyxWWylUN1oYqMbHtBm2wYyZWTgd9w+a8u3/7L+4dmppoEIalLAulB0Pyb19H0Qve05NIQ9CH4YO+XJowfRd0YN2vVekUWTwsGjPtMiWHxcNIYWFIz1Aww5qhXIEt0cGlkQASojfdY7bh7e+e13LZvSWJmcySzaohu7AnhDA9o75hGQ1mI/e1H9+p99cGHb+obWpojklAKwMeg8jwVTECU8QgjH5J7gtHdxuPt8HIAGAXnF6W2+gV14AbhvTGSsU1PBGhhTHJWC/mzxVyp6mbQwAWAdteBnXx7Z+onXLtwQt1RKBPhG0zQ/IwHt59XGb2NmbXruD9+/KPmKBe0HSpTx2wgepATDAVIChEdo6pYUB1HRQ9gYJkOuHJwDNmeFrykFxJwU2DcE33e4odZ1VA0m0+gVSwlBE2manTw/cv87Gne/4daZW9yO+Bup2+QPAtAuqJlFlydiNf91z4qFb9s4uDNNvRaB8bFziyVypfMiFAyNG3/GsmemAAVd0nhZNiLooRdebP7BUsZ0mhVxiywe+oWd3No3DlGItkVarahpaf/+e+aduWVh/VqnWKWeyYe/GxrQAP7gIASMfub1SzZ8+uWRrdWxTnLkphJCM+K49F3RIxaOZRCK6UTkCnVLFL+LJiD9K7BzwTGkC1z2sImhplchhzMRDQrBjqmsddu01jPff/fCkUVTKhZrfWPLP/9gAG0Oi2Zmodai//S5s7d87U0VD06ymjUYsysOpQYFTbcY9JIrBLsUM9stxF9xkI9JS4KldkdU5ZmmemwEjkkfirEw4RzaLd0TIAJYCuxkZMR62aKOg9+5Z2lZY2VqhuYbX/75BwXo4GHR1mK/ZHXjLd9714wDc1MtwwR5UsQaQDvBMbiFs8dY+LxDITjHB1OYlpOroO0K0xZHzhyg56BYcWXcN+CyHwwKtSgUXRYbsv58/dDO/3jbsgWl8Wi10/j7Bw3mGxLQJtAhuja66+fVrP7Be+acW1nTcklJXilB7UVlKMxNXZIXA4C7fHqCElwGclmWIzQbG8CPzEUsTQN7BxTnzH0qz62OmvYrkMpot/rAc+1tn3z94g2EFDFl7D+sw98zCtDeYZFMuXzBlPJFP37/Yv2sGR2noko7tJ7vNe0Ogg/TEa5DaLgAUghmCDIXV8rKC1vV0V00HIJxUJchV4r2zpB6BcwIDDWRdvrCqxLb3v2i+ZvHM2+cAPSNDGpFlma268pKptz/7iWVL1nQdiiqMpZCtP2YiWOKIggQKh27wEUYq7U2XyuSexdLoSVQuZHg0AsKsx44NiKbr6PHZLisCgIzoqbGWLP+zz+p3fnaW2ZsNjNOBP8QmYxnNKBNpDZOpOlYpOq//mL5nDev7t+VVIOWhWi7qBEqZg7pl5o9Ii+IR/Fdzo1cWYCuxrxeCoEvYfBKaKOAUGYkgaFGKEAEWqGmuaXNffe/a+ah25dN2mBrsZUiC69jJ/0JQD/x9EOJCEeQEvfdvXTde27LPVgeHbAsJJv8OTpeahEsh0NBiiueMygGCiR+O9QVsRz4oRjKocdODQiKoLwBVG5fN4ptYV6tqr3Y9qP3LmhbM6t6pWZfhz1xPYMB7RwWyTUz/NArbrrlwy+SreXUbqFoIRA/9jkFitCwHAz2hmCgSue7haLgVdzQYFkafcoNCsrbBQSLG63RYWUUiR1ReWvz1Naz33/v4tE59aXzb3SLgQlAP54PZNpYUWvR73je3C2ffVVyWyW1kWgGAmYQdqCtHRfOwPRLz9m+kItwXfavUMvz1gP781ycQ6EUowCDpW9/MjcoRXaJGrX+aH7Hke+8Z0WqoTw5fQLMf6CAdndtM2BI7DdtmbX53/+0fkeddQGENSGYmS9uOPRUbuhXoL2johuhnclRUjhDsOipkEIphrj0HcrYwURjFoSAImUnrUHrDav6H/nmX6yYXRGP1rpDNCfg+gcKaAdb6AqbXrSyYeN33z1zz8xU8zCRECnSSM4gnYJRxCZnpoBbpwRGB19ZPzp25qFfFSycKwNBBgVFiECXWr3WX2zO7rjv7qUrLaKSPzS13ASgr0jrmeGct8yrW/OT981vWlHd0m6RVpYiO2AgXZDnSkF7lJMMiEBerih/guD45bFjNoMR2WklIC0EmqusdvXRF8LWe1+5cKOI0YTjRMFkAtCFl1tVXDClYuEP3rtweGPDxfMRtC1LkY1uJc6bbe0Cr2BeMHqmZFeY3WmabsMy0fB0WV8e4uT1oKHKalFfeF162zteMG+L1qyfKcYvE4B+8mg9S7PYUyqTM//nnsWR26a3nLBw1CIQ25iAszPxlou0JTpsBSLEFfL4sVmAUYqe/jAwccUd4YMITMA0JXLe/vc/adj52g0zNzuD6GkCzBOAvipQM4uuScUb7r9nWf0dCzoPxGjEUgI2agZgdqrUbrNfIN9Fty/kcpXCYg17EoCxP++cFGkCTbNTF4fv/8s5h164vHGDI/18xvf9TQD6Wn5gQsUsOhGNlP37O5bf9OZV/btL1KClUGyvBSQ4b5AC4iEID7AsfiKEQBuWBBIMt9DCQCDakpxaWtXcdf89c0+vm1e7akL6OQHoJwZqEVaI8S++Zenqdz0r92A6MmgpIk3EQkgB4xrwVHmM6PajjpdAF/ynM9fcMUlEYVCOvcDmya1nfvjeRYNLplYs1ZonOOYJQD/BD+40CzALfOyVC2/52IvV1urogCJFDMoR4rniDqdGjaFqYjE8F3AaCOB3fQsoEDumRq3nz24/dv97lqYbq1IzNN+4bvkTgL7OLsceFzWLfscLZm/5zB3RrdWRTgUiQuRJOvxJUcZI5go/M9DZgsZUDhHBIrATsaz1isVdB775zqUN5cmYUzCZAPMEoK8xqAmRbC32G7ZM3/Llu0q311oXCWxGUyMXr/tWLj+lcKxFmTjGYiQ6Fc1Yd68eePif/2zF/ETEKuOJgskEoJ80UCOg5RRgXrZ66qb/+vPGh2ekW4dQbCR0RRneVIjLshzGdJw91tkC5nLVr+7ZbD/4+TcuWx8hKpnoMJkA9FNyGVBz/rkLa9d/4+3Tj80sGxi2xJYosCjREAEGq6gKQ5y8nFFJHhA0RMCGKDKnrBF673Nx+4deMe8WZuFnquvndROcrgd/6Ilr4pqI0BPXxDUB6IlrAtAT18Q1AeiJa+KaAPTENXFNAHrimrgmAD1xTQB64pq4JgA9cU1cE4CeuCauCUBPXBPXBKAnrmfe9f8Bi0zG8hStg9UAAAAASUVORK5CYII=">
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
</style></head><body><form class="box" method="post" action="/entrar">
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
td button.sec{background:#1b2740;color:#e8eef8;border:1px solid #31415f}td button.az{background:#38bdf8;color:#06243a;border:1px solid #38bdf8}td button.vm{background:#f6766f;color:#371a1c;border:1px solid #f6766f}td button.ver2{background:transparent;color:#f6766f;border:1px solid #7a2f2f}td button.ver{background:#f6766f;color:#371a1c}
.plano{display:flex;gap:10px;align-items:flex-start;border:1px solid #31415f;border-radius:12px;padding:12px;margin:0 0 10px;cursor:pointer;font-weight:500}.plano:has(input:checked){border-color:#38bdf8;background:#12324a}.plano input{width:auto;margin-top:3px}.plano b{display:block;font-size:15px;color:#e8eef8}.plano small{display:block;color:#94a3bb;font-size:12.5px;margin-top:3px}
.kp{display:flex;gap:10px;flex-wrap:wrap;margin:0 0 16px}.kp div{flex:1;min-width:120px;background:#0d1422;border:1px solid #26344f;border-radius:10px;padding:10px 12px}.kp small{display:block;color:#94a3bb;font-size:11px}.kp b{font-size:20px}
</style>""" % largura
    logo = (f'<img class="logo" src="{LOGO_LINHA}" alt="NaMiraPregão" style="height:56px">' if largura >= 700
            else f'<img class="logo" src="{LOGO_ENTRAR}" alt="NaMiraPregão">')  # página larga: logo numa linha
    return f"""<!doctype html><html lang="pt-BR"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{e(titulo)} · NaMiraPregão</title><meta name="robots" content="noindex">{icones}{estilo}{extra}</head><body><div class="box">{logo}{corpo}</div></body></html>"""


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


def _bloco_foto(u):
    """Quadro "Foto ou logo da empresa" da Minha conta (assinante e dona)."""
    nome = (u.get("nome") or "").strip() or "Minha conta"
    tem_foto = bool(foto_de(u.get("email")))
    foto = f"""<div class="ft">{_avatar(u.get("email"), "".join(w[0] for w in nome.split()[:2]).upper()).replace('class="av', 'id="ft-av" class="av')}
<div><b>Foto ou logo da empresa</b><small>Aparece no lugar das suas iniciais.</small>
<span class="ft-bts"><label class="ft-bt">{'Trocar imagem' if tem_foto else 'Colocar foto ou logo'}<input type="file" id="ft-arq" accept="image/*" hidden></label>
<button type="button" class="ft-bt sec" id="ft-tira"{'' if tem_foto else ' hidden'}>Remover</button></span><small id="ft-msg" class="ft-msg"></small></div></div>
<style>.ft{{display:flex;gap:14px;align-items:center;margin:4px 0 16px;padding:12px 14px;border:1px solid var(--borda,#24324a);border-radius:12px}}
.ft .av{{width:64px;height:64px;flex:none;display:grid;place-items:center;border-radius:50%;background:rgba(56,189,248,.15);color:#38bdf8;font:800 20px Inter,system-ui,sans-serif}}
.ft .av.foto{{background:transparent}}.ft .av img{{width:100%;height:100%;object-fit:cover;border-radius:50%;display:block}}
.ft b{{display:block;font-size:14.5px}}.ft small{{display:block;font-size:12.5px;opacity:.75;margin-top:2px}}
.ft-bts{{display:flex;gap:8px;margin-top:8px;flex-wrap:wrap}}.ft-bt{{display:inline-block;cursor:pointer;font:600 13px Inter,system-ui,sans-serif;padding:7px 12px;border-radius:8px;background:#38bdf8;color:#0b1220;border:0;margin:0;width:auto}}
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
    if st.get("fim") and st["cod"] in ("ativo", "atrasado", "cancelado"):
        linhas.append(("Pago até", _data_br(st["fim"])))
    foto = _bloco_foto(u)
    corpo = f"""<h2>Minha conta</h2><p class="sub">Olá, {e((u.get('nome') or '').split(' ')[0])}! Aqui ficam os dados da sua assinatura.</p>
{foto}
{f'<div class="ok">{e(aviso)}</div>' if aviso else ''}
{f'<div class="erro"><b>{e(st["texto"])}.</b> Assine para voltar a usar o NaMiraPregão.</div>' if st["bloqueado"] else ''}
{''.join(f'<div class="lin"><span>{a}</span><b>{b if a == "Situação" else e(str(b))}</b></div>' for a, b in linhas)}
<a class="bt2" href="/assinar">{'Assinar agora' if st["cod"] in ("teste", "bloqueado") or (st["cod"] == "cancelado") else 'Pagar / 2ª via'}</a>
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
                                                "description": "NaMiraPregão - assinatura " + ("anual" if anual else "mensal"),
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
    return _pagina_simples("Assinar", f"""<style>.box .logo{{height:50px;margin:0 auto 26px}}</style><h2>Assinar o NaMiraPregão</h2>
<p class="sub">Escolha o plano. O pagamento é feito no Asaas, nosso sistema de cobrança.</p>
{f'<div class="erro">{e(erro)}</div>' if erro else ''}
<form method="post" action="/assinar">
<label class="plano"><input type="radio" name="plano" value="mensal" checked><span><b>Mensal · {_brl(mensal)}/mês</b>
{f'<small>🎁 Preço de fundador: fica {_brl(mensal)} para sempre (de {_brl(PRECO_MENSAL)}) · restam poucas vagas</small>' if fundador else '<small>Cancele quando quiser</small>'}</span></label>
<label class="plano"><input type="radio" name="plano" value="anual"><span><b>Anual · {_brl(PRECO_ANUAL)}/ano</b><small>Equivale a {_brl(PRECO_ANUAL / 12)}/mês · pagamento único por ano</small></span></label>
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
<img src="{SITE_PUBLICO}/logo-email.png?v=5" alt="NaMiraPregão" width="240" style="display:block;margin:10px 0 20px">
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
<tr><td style="padding:26px 28px 6px"><img src="{site}/logo-email.png?v=5" alt="NaMiraPregão" width="240" style="display:block;border:0;width:240px;height:auto;font:bold 22px Arial,sans-serif;color:{_EM["az"]}"></td></tr>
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
             f'<br>Fica esse valor <b style="color:{O}">para sempre</b> (o preço normal é {_brl(PRECO_MENSAL)}). Restam poucas vagas.') if fundador else \
            (f'{_em_selo("ASSINATURA")}<br><b style="color:#fff;font-size:24px;line-height:1.9">{_brl(mensal)}<span style="font-size:15px;color:#dbe4f3;font-weight:normal">/mês</span></b>'
             f'<br>Ou {_brl(PRECO_ANUAL)} no plano anual. Cancele quando quiser.')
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
                                                 "Os preços ficam na página Assinar. A assinatura <b>renova automaticamente</b> a cada mês (plano mensal) ou ano (plano anual), até você cancelar. Quem assina com preço promocional (como o preço de fundador) mantém esse valor enquanto a assinatura continuar ativa.",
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
    mensal = PRECO_FUNDADOR if fundador else PRECO_MENSAL
    h = (h.replace("{{ICONES}}", icones).replace("{{LOGO}}", LOGO_TOPO)
         .replace("{{MENSAL}}", _brl(mensal)).replace("{{ANUAL}}", _brl(PRECO_ANUAL)).replace("{{ANUAL_MES}}", _brl(PRECO_ANUAL / 12))
         .replace("{{FITA}}", f'<div class="fita">🎁 Valor especial para os primeiros assinantes</div>' if fundador else "")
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
        _html(handler, _pagina_simples("Minha conta", "<h2>Minha conta</h2><p class='sub'>Você é a dona do NaMiraPregão: acesso completo, sem cobrança.</p>" + (_bloco_foto(c) if _sb_ligado() else "") + "<a class='bt2' href='/admin'>Ir para a Administração</a><a class='bt2 sec' href='/'>Voltar para o NaMiraPregão</a><p class='pe'><a href='/sair'>Sair</a></p>"))
        return True
    if caminho == "/assinar":
        if not _asaas_ligado():
            _html(handler, _pagina_simples("Assinar", "<h2>Assinar o NaMiraPregão</h2><p class='sub'>O pagamento online está sendo ligado. Enquanto isso, fale com a gente que liberamos sua assinatura.</p><a class='bt2 sec' href='/minha-conta'>Voltar</a>"))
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
        if u.path in ("/", "/index.html", "/licitacao", "/gastos", "/alertas", "/mensagens", "/atendimento", "/robo", "/documentos"):
            pagina = PAGINA
            if _senha_site():
                from html import escape
                c = _conta(self) or {}
                nome = (c.get("nome") or "").strip() or "Minha conta"
                ini = "".join(w[0] for w in nome.split()[:2]).upper()
                av = _avatar(c.get("email"), ini)
                pagina = pagina.replace("<!--CONTA-->", f'<div class="conta" title="Minha conta"><a class="quem" href="/minha-conta">{av}<b>{escape(nome)}</b></a>'
                                        + ('<a href="/atendimento" title="MiraChat">MiraChat</a><a href="/admin" title="Administração">Admin</a>' if c.get("dona") and _sb_ligado() else '')
                                        + '<a href="/sair" title="Sair do NaMiraPregão">Sair</a></div>', 1)
                if _sb_ligado():
                    pagina = pagina.replace("<!--CHAT-->", "<script>window.SL_PAPEL=" + json.dumps("dona" if c.get("dona") else "assinante")
                                            + ";window.SL_DONA=" + json.dumps((os.environ.get("SITE_NOME", "").strip() or "Rute Silva").split(" ")[0]) + ";</script>", 1)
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

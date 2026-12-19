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
LIMITES_IA = {"leitura": 30, "pergunta": 100, "manifestacao": 10, "total": 2000}  # por função: só referência; quem trava é a carteira
# Carteira de IA do Black: cada assinante tem US$ CARTEIRA_IA_US por mês. O cliente vê isso como 100 "créditos de IA"
# (1 crédito = 1% da carteira). Cada uso desconta o custo estimado (CUSTO_IA_US). Recomeça no dia 1º.
CARTEIRA_IA_US = float(os.environ.get("CARTEIRA_IA_US", "20") or 20)
NOMES_USO = {"leitura": ("leitura de edital", "leituras de edital"), "pergunta": ("pergunta ao edital", "perguntas ao edital"),
             "manifestacao": ("manifestação", "manifestações"), "total": ("uso da IA", "usos da IA"),
             "creditos": ("crédito de IA", "créditos de IA")}
# Custo medido por uso (US$), para a estimativa no Admin. Manifestação: provisório até medir.
CUSTO_IA_US = {"leitura": 0.08, "pergunta": 0.05, "manifestacao": 0.35, "outros": 0.015}
MESES_BR = ("janeiro", "fevereiro", "março", "abril", "maio", "junho", "julho", "agosto", "setembro", "outubro", "novembro", "dezembro")
_uso_trava = threading.Lock()


def _mes_br(t=None):
    return time.strftime("%Y-%m", time.gmtime((t or time.time()) - 3 * 3600))


_USO_DONA = "uso_ia:dona"  # o uso da dona fica guardado na tabela "fotos" (ela não tem linha em "usuarios")


def _uso_dona_ler():
    try:
        r = _sb("GET", "fotos?email=eq." + urllib.parse.quote(_USO_DONA) + "&select=img")
        u = json.loads(r[0]["img"]) if r else {}
    except Exception:
        u = {}
    return u if isinstance(u, dict) and u.get("mes") == _mes_br() else {"mes": _mes_br()}


def uso_ia_ler(c):
    """Uso da IA do mês atual: {"mes", "leitura", "pergunta", "manifestacao", "total", "lotes"}."""
    if (c or {}).get("dona"):
        return _uso_dona_ler()
    u = (c or {}).get("uso_ia") or {}
    if isinstance(u, str):
        try:
            u = json.loads(u)
        except Exception:
            u = {}
    if not isinstance(u, dict) or u.get("mes") != _mes_br():
        u = {"mes": _mes_br()}
    return u


def _gasto_us(u):
    """Custo estimado (US$) do que a pessoa já usou da IA no mês."""
    n = {k: int(u.get(k) or 0) for k in ("leitura", "pergunta", "manifestacao", "total")}
    outros = max(0, n["total"] - n["leitura"] - n["pergunta"] - int(u.get("manif_partes") or 0))
    return n["leitura"] * CUSTO_IA_US["leitura"] + n["pergunta"] * CUSTO_IA_US["pergunta"] + n["manifestacao"] * CUSTO_IA_US["manifestacao"] + outros * CUSTO_IA_US["outros"]


def creditos_usados(u):
    """Créditos de IA usados no mês (0 a 100). Arredonda para cima: qualquer uso já conta 1."""
    g = _gasto_us(u)
    return 0 if g <= 0 else min(100, -(-int(round(g * 10000)) // int(round(CARTEIRA_IA_US * 100))))


def _uso_msg_fim(acao):
    ano, mes = map(int, _mes_br().split("-"))
    prox = MESES_BR[mes % 12]
    return (f"Seus créditos de IA de {MESES_BR[mes - 1]} acabaram. "
            f"Renovam em 1º de {prox}. Precisa de mais? Fale com a gente pelo MiraChat.")


def uso_ia_conferir(c, acao, lote):
    """Antes de chamar a IA: devolve a mensagem de limite atingido, ou "" se pode seguir."""
    if not c or c.get("dona"):
        return ""
    u = uso_ia_ler(c)
    if acao == "manifestacao" and lote and lote in (u.get("lotes") or []):
        return ""  # outra parte da mesma manifestação: já contada
    if creditos_usados(u) >= 100 or int(u.get("total") or 0) >= LIMITES_IA["total"]:
        return _uso_msg_fim("creditos")
    return ""


def uso_ia_somar(c, acao, lote):
    """Depois que a IA respondeu: soma 1 no mês. Devolve {"acao", "usado", "limite"} para a ferramenta avisar."""
    if not c:
        return None
    if c.get("dona"):  # sem limite e sem aviso: só conta, para ela acompanhar no Admin e no Painel
        with _uso_trava:
            try:
                u = _uso_dona_ler()
                u["total"] = int(u.get("total") or 0) + 1
                if acao == "manifestacao":
                    u["manif_partes"] = int(u.get("manif_partes") or 0) + 1
                if acao in ("leitura", "pergunta") or (acao == "manifestacao" and not (lote and lote in (u.get("lotes") or []))):
                    u[acao] = int(u.get(acao) or 0) + 1
                    if acao == "manifestacao" and lote:
                        u["lotes"] = ((u.get("lotes") or []) + [lote])[-20:]
                _sb("POST", "fotos?on_conflict=email", {"email": _USO_DONA, "img": json.dumps(u)}, "resolution=merge-duplicates,return=minimal")
            except Exception as ex:
                sys.stderr.write("uso_ia (dona): não consegui somar (" + erro_txt(ex)[:200] + ")\n"); sys.stderr.flush()
        return None
    if not c.get("email"):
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
            avisar = []  # e-mail quando os créditos chegam a 80% e quando acabam (uma vez por mês cada)
            usado, ja = creditos_usados(u), u.get("avisos") or []
            tipo = "fim" if usado >= 100 else ("quase" if usado >= 80 else "")
            if tipo and "creditos:" + tipo not in ja:
                u["avisos"] = ja + ["creditos:" + tipo] + (["creditos:quase"] if tipo == "fim" else [])
                avisar.append(("creditos", usado, 100, tipo))
            conta_mudar(c["email"], {"uso_ia": u})
            for k, usado, lim, tipo in avisar[:1]:
                _em_fundo(email_uso_ia, {"email": c["email"], "nome": c.get("nome") or ""}, k, usado, lim, tipo)
        except Exception as ex:
            sys.stderr.write("uso_ia: não consegui somar (" + erro_txt(ex)[:200] + ")\n"); sys.stderr.flush()
            return None
    return {"acao": acao or "manifestacao", "usado": creditos_usados(u), "limite": 100, "nome": "créditos de IA"}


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


_UASG = {}


def nome_uasg(cod):
    """Nome da UASG (órgão comprador) pelo código, nos Dados Abertos do Compras.gov.br. Guarda na memória."""
    cod = re.sub(r"\D", "", str(cod or ""))[:6]
    if not cod:
        return ""
    if cod not in _UASG:
        try:
            r = http_get(COMPRAS_DADOS_UASG + "?statusUasg=true&codigoUasg=" + cod, timeout=20) or {}
            _UASG[cod] = ((r.get("resultado") or [{}])[0].get("nomeUasg") or "").strip()
        except Exception:
            return ""
    return _UASG[cod]


# ===== Gastos do governo por produto (Dados Abertos do Compras.gov.br, pesquisa de preços) =====
COMPRAS_DADOS = "https://dadosabertos.compras.gov.br"
COMPRAS_DADOS_UASG = COMPRAS_DADOS + "/modulo-uasg/1_consultarUasg"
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


_EMAIL_ESCURO = ('<style>@media (prefers-color-scheme:dark){.nm-lc{display:none!important}.nm-le{display:block!important;max-height:none!important}'
                 '.nm-bg{background:#0B0E11!important;color:#E5E7EB!important}.nm-cd{background:#1E2228!important;border-color:#3A414B!important}'
                 '.nm-cd td{border-color:#3A414B!important}.nm-t{color:#F3F4F6!important}.nm-m{color:#A3ACB9!important}.nm-a{color:#D4AF37!important}.nm-r{color:#F87171!important}}</style>')


def _logo_email(margem):
    est = f"display:block;border:0;height:60px;width:auto;margin:{margem};font:700 22px Arial,sans-serif;color:#3b7bea"
    return (f'<img class="nm-lc" src="{SITE}/logo-email.png?v=12" alt="NaMiraPregão" width="214" height="60" style="{est}">'
            f'<!--[if !mso]><!--><img class="nm-le" src="{SITE}/logo-email-escura.png?v=12" alt="NaMiraPregão" width="214" height="60" '
            f'style="{est.replace("display:block", "display:none")};max-height:0"><!--<![endif]-->')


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
                f'<div class="nm-m" style="font-size:12px;color:#5a6b80">{e(x["modalidadeNome"])} {e(x["numero"])} · UASG {e(x["uasg"])} · {e(x["portal"])} · {e(", ".join(x.get("categorias", [])))}'
                + '</div>'
                f'<div class="nm-t" style="font-weight:700;color:#0c326f;margin:2px 0">{e(x["orgao"])}</div>'
                f'<div class="nm-t" style="color:#14202e">{e(x["objeto"][:280])}</div>'
                f'<div class="nm-t" style="font-size:13px;margin-top:4px;color:#14202e"><b>{valor}</b> · propostas até <b class="nm-r" style="color:#b3261e">{prazo}</b> · '
                f'<a class="nm-a" href="{link}" style="color:#1351b4">Abrir</a></div></td></tr>')

    def bloco(titulo, lista, vazio):
        corpo = "".join(linha(x) for x in lista[:60]) or f'<tr><td class="nm-m" style="padding:12px 14px;color:#5a6b80">{vazio}</td></tr>'
        extra = f'<tr><td class="nm-m" style="padding:10px 14px;color:#5a6b80">… e mais {len(lista) - 60}. Veja todas no site.</td></tr>' if len(lista) > 60 else ""
        return (f'<h2 class="nm-t" style="font-size:16px;margin:22px 0 8px;color:#0c326f">{titulo} ({len(lista)})</h2>'
                f'<table class="nm-cd" style="width:100%;border-collapse:collapse;background:#fff;border:1px solid #e3e8f0;border-radius:8px">{corpo}{extra}</table>')

    filtro = f'{", ".join(portais) or "todos os portais"} · {", ".join(ufs)}' + (f' · palavras: {", ".join(palavras)}' if palavras else "")
    if filtro_txt:
        filtro = filtro_txt
    if filtro_txt and not novas and not urgentes:
        return (_EMAIL_ESCURO + f'<div class="nm-bg" style="font-family:Arial,sans-serif;background:#f3f5f9;padding:20px;color:#14202e"><div style="max-width:720px;margin:auto">' +
                _logo_email("0 0 10px -6px") +
                f'<div class="nm-cd" style="background:#fff;border:1px solid #e3e8f0;border-radius:8px;padding:18px 20px">'
                f'<div class="nm-t" style="font-size:17px;font-weight:700;color:#0c326f;margin-bottom:6px">Nenhuma licitação nova nos seus alertas hoje</div>'
                f'<div class="nm-m" style="color:#5a6b80;font-size:14px">{e(filtro)}</div>'
                f'<div class="nm-t" style="color:#14202e;font-size:14px;margin-top:12px">Dica: se isso acontecer sempre, acrescente estados vizinhos ou mais palavras nos seus alertas.</div>'
                f'<a href="{SITE}/alertas" style="display:inline-block;margin-top:14px;background:#D4AF37;color:#0c1730;text-decoration:none;font-weight:700;padding:10px 18px;border-radius:8px">Ajustar meus alertas</a></div>'
                f'<p class="nm-m" style="font-size:12px;color:#5a6b80;margin-top:14px">Dados do PNCP. Você recebe este e-mail porque tem alertas ligados no NaMiraPregão.</p></div></div>')
    return (_EMAIL_ESCURO + f'<div class="nm-bg" style="font-family:Arial,sans-serif;background:#f3f5f9;padding:20px;color:#14202e">'
            f'<div style="max-width:720px;margin:auto">' +
            _logo_email("0 0 6px -6px") +
            f'<div class="nm-t" style="font-size:17px;font-weight:700;color:#0c326f;margin:0 0 2px">Resumo do dia</div>'
            f'<div class="nm-m" style="color:#5a6b80;font-size:13px">{e(filtro)}</div>'
            + bloco("🆕 Novas nas últimas 24 horas", novas, "Nenhuma licitação nova hoje.")
            + bloco("⚠ Encerram nos próximos 2 dias", urgentes, "Nenhuma encerrando nos próximos 2 dias.")
            + f'<p class="nm-m" style="font-size:12px;color:#5a6b80;margin-top:18px">Abra o site para ver todas: <a href="{SITE}" style="color:#1351b4">{SITE}</a>. '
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
    remetente = os.environ.get("EMAIL_REMETENTE", "").strip() or "NaMiraPregão <contato@namirapregao.com.br>"  # domínio verificado no Resend

    def mandar(de):
        corpo = json.dumps({"from": de, "to": [x.strip() for x in str(para).split(",") if x.strip()],
                            "subject": assunto, "html": html}).encode("utf-8")
        req = urllib.request.Request("https://api.resend.com/emails", data=corpo, method="POST",
                                     headers={"Authorization": "Bearer " + chave, "Content-Type": "application/json",
                                              "User-Agent": UA})
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status
    try:
        return mandar(remetente)
    except urllib.error.HTTPError as ex:
        if ex.code not in (401, 403, 422) or "resend.dev" in remetente:
            raise
        return mandar("NaMiraPregão <onboarding@resend.dev>")  # domínio não liberado nesta chave: usa o remetente de teste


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
/* Silver e Premium: mira prateada no logo (o dourado fica só para o Black) */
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
.busca select{border:0;border-left:1px solid var(--line2);background:var(--surf2);color:var(--ink);font:600 14px var(--font);padding:0 14px;max-width:250px}
.busca select{-webkit-appearance:none;appearance:none;cursor:pointer;padding-right:40px!important;background-image:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 12 8'%3E%3Cpath d='M1 1.5l5 5 5-5' fill='none' stroke='%23E5E7EB' stroke-width='1.8' stroke-linecap='round' stroke-linejoin='round'/%3E%3C/svg%3E")!important;background-repeat:no-repeat!important;background-position:right 16px center!important;background-size:12px 8px!important}
:root[data-theme="light"] .busca select,html.std.nm-grafite:not([data-theme="light"]) .busca select{background-image:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 12 8'%3E%3Cpath d='M1 1.5l5 5 5-5' fill='none' stroke='%23111418' stroke-width='1.8' stroke-linecap='round' stroke-linejoin='round'/%3E%3C/svg%3E")!important}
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
.acoes button.remover{color:var(--muted);border-color:var(--line2)}:root{--rm:#FB7185;--rm-ln:rgba(251,113,133,.4)}:root[data-theme="light"]{--rm:#E11D48;--rm-ln:rgba(225,29,72,.35)}.acoes button.remover:hover,.remover-todas:hover{color:var(--rm);border-color:var(--rm-ln)}
.remover-todas{margin-left:auto;font:700 13px var(--font);padding:6px 14px;border-radius:999px;border:1px solid var(--line2);background:transparent;color:var(--muted);cursor:pointer;white-space:nowrap}

.salvar-todas{margin-left:auto;font:700 13px var(--font);padding:6px 14px;border-radius:999px;border:1px solid #7a5a12;background:transparent;color:var(--gold);cursor:pointer;white-space:nowrap}
.salvar-todas:hover{background:var(--gold);color:#241a00}
.salvar-todas.feito{cursor:default;opacity:.8}
.salvar-todas.feito:hover{background:transparent;color:var(--gold)}
.salvar-todas.ic{display:inline-flex;align-items:center;gap:6px;padding:6px 12px}
.salvar-todas.ic.feito{padding:6px 9px}
.salvar-todas.ic svg{width:18px;height:18px}
.salvar-todas.ic b{font-size:13px}
.ja-salva{display:inline-flex;align-items:center;font:700 13px var(--font);padding:6px 12px;border-radius:8px;color:var(--gold);background:var(--gold-soft);border:1px solid #7a5a12;cursor:default}
.nm-selo{display:inline-flex;align-items:center;gap:7px;margin-right:14px;padding:5px 13px 5px 5px;border-radius:999px;font:800 11.5px var(--font);letter-spacing:.08em;text-transform:uppercase;white-space:nowrap;cursor:default}
.nm-selo i{width:22px;height:22px;border-radius:50%;display:grid;place-items:center}.nm-selo svg{width:13px;height:13px}
.nm-selo.blk{background:transparent;color:#E9C85C;padding-left:0}:root[data-theme="light"] .nm-selo.blk{color:#A8841F}
.nm-selo.blk i{background:linear-gradient(135deg,#F3D98B,#D4AF37 55%,#A8841F);color:#0B0E11}
.nm-selo.pre{background:transparent;color:#E8B9A0;padding-left:0}:root[data-theme="light"] .nm-selo.pre{color:#9A6553}
.nm-selo.pre i{background:linear-gradient(135deg,#F6D3C2,#C9907A 55%,#9A6553);color:#1A1517}
.nm-selo.slv{background:transparent;color:#2F353C;padding-left:0}
.nm-selo.slv i{background:linear-gradient(135deg,#F1F3F6,#A9B1BB 55%,#737B86);color:#16191D}
@media (max-width:560px){.nm-selo{padding:4px 10px 4px 4px;font-size:10px;margin-right:10px}.nm-selo i{width:18px;height:18px}.nm-selo svg{width:11px;height:11px}}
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
html.std.nm-black.nm-grafite:not([data-theme="light"]) .fn-cat:not([aria-pressed="true"]){background:linear-gradient(180deg,#2C323A 0%,#252A31 100%);color:#C9CFD8;border-color:#3A414B}html.std.nm-black.nm-grafite:not([data-theme="light"]) .fn-sel{background-color:#2C323A!important;color:#8E98A8;border-color:#3A414B}html.std.nm-black.nm-grafite:not([data-theme="light"]) .fn-sel option{background:#22272E;color:#F3F4F6}html.std.nm-black.nm-grafite:not([data-theme="light"]) .fn-sel.on{border-color:#D4AF37;color:#D4AF37}html.std.nm-black.nm-grafite:not([data-theme="light"]) .fn-busca input,html.std.nm-black.nm-grafite:not([data-theme="light"]) .g-busca input{background:linear-gradient(180deg,#2C323A 0%,#252A31 100%)!important;color:#F3F4F6!important;border-color:#3A414B!important}html.std.nm-black.nm-grafite:not([data-theme="light"]) .g-busca input::placeholder{color:#8E98A8}.g-busca button{border:0;border-radius:10px;background:var(--accent);color:var(--accent-ink);font:800 15px var(--font);padding:12px 24px;cursor:pointer}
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
.g-dois{display:grid;grid-template-columns:minmax(260px,1fr) 2.2fr;gap:16px}.g-uf-in{display:grid;grid-template-columns:minmax(240px,380px) 1fr;gap:24px;align-items:center}.g-mapa{display:grid;gap:8px;justify-items:center}.g-mapa svg{width:100%;height:auto;max-height:380px}.g-mapa path{fill:transparent;stroke:rgba(212,175,55,.5);stroke-width:.8;stroke-linejoin:round;cursor:pointer;transition:fill-opacity .15s}.g-mapa path.top{fill:#D4AF37;stroke:#D4AF37}.g-sig text{font:800 13px var(--font);fill:#1A1405;text-anchor:middle;dominant-baseline:central;pointer-events:none}.g-sig text.peq{font-size:9px}.g-mapa path:hover,.g-mapa path.on{stroke:#F3D36B;stroke-width:1.6}.g-leg{display:flex;align-items:center;gap:8px;font-size:12px;color:var(--muted)}.g-leg i{width:14px;height:14px;border-radius:4px;background:#D4AF37}.g-info{font-size:13.5px;color:var(--muted);min-height:20px;text-align:center}.g-info b{color:var(--ink)}@media(max-width:800px){.g-uf-in{grid-template-columns:1fr}}
.g-uf .g-lin{grid-template-columns:150px 1fr auto}
.g-org .g-lin{grid-template-columns:minmax(200px,40%) 1fr auto}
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
.sup-top .av{width:38px;height:38px;border-radius:50%;background:var(--accent-soft);color:var(--accent);display:grid;place-items:center;font-weight:800;flex:none}.op-abas{display:flex;gap:8px;margin:0 0 14px}.op-abas button{font:700 13.5px var(--font);padding:7px 14px;border-radius:999px;border:1px solid var(--line2);background:transparent;color:var(--muted);cursor:pointer}.op-abas button b{margin-left:4px;font-weight:800}.op-abas button[aria-pressed="true"]{color:var(--gold);border-color:var(--gold)}.op-nota{margin:-4px 0 12px;color:var(--dim);font-size:13px}
.sup-top .av img{width:30px;height:30px;display:block}.sup-top .av:has(img){background:#0B0E11;box-shadow:0 0 0 1px rgba(212,175,55,.45)}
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
@media (min-width:900px){html.nm-black:not([data-theme="light"]) .abas{background:linear-gradient(180deg,#080A0D 0%,#080A0D 20%,#2B3038 100%)!important;border-right-color:rgba(148,163,184,.14)!important}}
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
/* Black: cartões e filtros em grafite sobre o fundo preto (dá profundidade) */
html.nm-black:not(.nm-grafite):not([data-theme="light"]) .card,html.nm-black:not(.nm-grafite):not([data-theme="light"]) aside,html.nm-black:not(.nm-grafite):not([data-theme="light"]) .mg-c,html.nm-black:not(.nm-grafite):not([data-theme="light"]) .bal{background:linear-gradient(180deg,#252A31 0%,#1E2228 100%);border-color:#363D47;box-shadow:inset 0 1px 0 rgba(255,255,255,.06),0 8px 24px rgba(0,0,0,.55);--line:#30363F;--line2:#3A414B}
html.nm-black:not(.nm-grafite):not([data-theme="light"]) .card.meu{background:linear-gradient(90deg,rgba(212,175,55,.12),rgba(212,175,55,.03) 20%,transparent 45%),#1E2228}
html.nm-black:not(.nm-grafite):not([data-theme="light"]) .mg-c.on{background:#2A2F37;border-color:#D4AF37;border-left-color:#D4AF37}
html.nm-black:not([data-theme="light"]) .busca{background:#181D24;border-color:#262D37;box-shadow:0 6px 24px rgba(0,0,0,.45)}
html.nm-black:not([data-theme="light"]) .busca:hover,html.nm-black:not([data-theme="light"]) .busca:focus-within{border-color:rgba(212,175,55,.45)}
html.nm-black:not([data-theme="light"]) .busca button{background:#D4AF37;color:#0B0E11;box-shadow:0 6px 20px rgba(212,175,55,.18),inset 0 1px 0 rgba(255,255,255,.25)}
html.nm-black:not([data-theme="light"]) .busca button:hover{background:#E2C25A}
html.nm-black:not([data-theme="light"]) .busca select{background:#181D24}
/* Silver e Premium: fundo cinza grafite (o preto profundo fica só para o Black) */
html.nm-black.nm-grafite:not([data-theme="light"]){background:#30353C;--bg:#30353C;--surf:#3B4048;--surf2:#454B54;--line:#565D68;--line2:#565D68;--muted:#C9CFD8;--dim:#A9B1BD}
html.nm-black.nm-grafite:not([data-theme="light"]) body{background:radial-gradient(circle at top center,rgba(226,232,240,.14),transparent 50%) no-repeat,#30353C!important;background-attachment:fixed}
@media (min-width:900px){html.nm-black.nm-grafite:not([data-theme="light"]) .abas{background:#262A30!important}}
/* Premium: degradê do grafite (em cima) para o rosé (embaixo) */
html.nm-black.nm-grafite:not(.std):not([data-theme="light"]) body{background:radial-gradient(circle at top center,rgba(226,232,240,.14),transparent 50%) no-repeat,linear-gradient(180deg,#30353C 0%,#30353C 22%,#6A4A4D 100%)!important;background-attachment:fixed!important}
@media (min-width:900px){html.nm-black.nm-grafite:not(.std):not([data-theme="light"]) .abas{background:linear-gradient(180deg,#262A30 0%,#262A30 22%,#6A4A4D 130%)!important}}
html.nm-black.nm-grafite:not([data-theme="light"]) .card{background:linear-gradient(180deg,#2A2F36 0%,#22262C 100%);border-color:#4A515C;box-shadow:inset 0 1px 0 rgba(255,255,255,.05),0 8px 24px rgba(0,0,0,.40);--line:#3A414B;--line2:#434A55}
html.nm-black.nm-grafite:not([data-theme="light"]) .card.meu{background:linear-gradient(90deg,rgba(212,175,55,.10),rgba(212,175,55,.02) 20%,transparent 45%),#22262C}
html.nm-black.nm-grafite:not([data-theme="light"]) .busca,html.nm-black.nm-grafite:not([data-theme="light"]) .busca select{background:#454B54;border-color:#59606B}
html.nm-black.nm-grafite:not([data-theme="light"]) aside{background:linear-gradient(180deg,#2A2F36 0%,#22262C 100%);border-color:#4A515C;--line:#3A414B;--line2:#434A55}
html.nm-black.nm-grafite:not([data-theme="light"]) .mg-c,html.nm-black.nm-grafite:not([data-theme="light"]) .bal{background:linear-gradient(180deg,#2A2F36 0%,#22262C 100%);border-color:#4A515C;--line:#3A414B;--line2:#434A55}
html.nm-black.nm-grafite:not([data-theme="light"]) .mg-c.on{background:#1C2025;border-color:#D4AF37;border-left-color:#D4AF37}
html.nm-black.nm-grafite:not([data-theme="light"]) .bal.voce{background:linear-gradient(90deg,rgba(212,175,55,.12),rgba(212,175,55,.03)),#22262C;border-color:#7a5a12}
html.nm-black.nm-grafite:not([data-theme="light"]) .bal.mim{border-color:#D4AF37}
/* Silver: fundo cinza claro com letras pretas; cartões, filtros e menu em grafite */
html.std.nm-black.nm-grafite:not([data-theme="light"]){background:#A7AEB8;--bg:#A7AEB8;--surf:#EEF0F3;--surf2:#E3E6EA;--line:#A3AAB4;--line2:#98A0AB;--ink:#111418;--muted:#3B424C;--dim:#5A626E;--accent:#3B424C}
html.std.nm-black.nm-grafite:not([data-theme="light"]) body{background:radial-gradient(circle at top center,rgba(255,255,255,.25),transparent 55%) no-repeat,linear-gradient(180deg,#A7AEB8 0%,#A7AEB8 22%,#959DA8 60%,#7A828E 100%)!important;background-attachment:fixed;color:#111418}
html.std.nm-black.nm-grafite:not([data-theme="light"]) .abas,html.std.nm-black.nm-grafite:not([data-theme="light"]) .card,html.std.nm-black.nm-grafite:not([data-theme="light"]) aside,html.std.nm-black.nm-grafite:not([data-theme="light"]) .mg-c,html.std.nm-black.nm-grafite:not([data-theme="light"]) .bal{--ink:#F3F4F6;--muted:#B0B8C4;--dim:#8E98A8;--accent:#B0B8C4;--surf:#2C323A;--surf2:#343A43;--line:#3A414B;--line2:#444C57;color:#F3F4F6}
/* Black: quadros da página da licitação em grafite com profundidade */
html.nm-black:not(.nm-grafite):not([data-theme="light"]) main.pg .quad,html.nm-black:not(.nm-grafite):not([data-theme="light"]) main.pg .secao{background:linear-gradient(180deg,#262B32 0%,#1A1E24 100%)!important;border-color:#363D47!important;box-shadow:inset 0 1px 0 rgba(255,255,255,.06),0 12px 26px rgba(0,0,0,.45),0 4px 8px rgba(0,0,0,.3)!important}
html.nm-black:not(.nm-grafite):not([data-theme="light"]) main.pg .quad div{background:transparent!important}
html.nm-black:not(.nm-grafite):not([data-theme="light"]) main.pg .secao{--line2:#4A525C}
/* Silver: página da licitação sobre o fundo prata, textos claros ficam escuros */
html.std.nm-black.nm-grafite:not([data-theme="light"]) main.pg .tags .tag{color:#2F353C!important;border-color:#7A828E!important;background:transparent!important}
html.std.nm-black.nm-grafite:not([data-theme="light"]) main.pg .tags .tag.prazo.urg{color:#9A3412!important;border-color:rgba(154,52,18,.45)!important;background:rgba(245,158,11,.15)!important}
html.std.nm-black.nm-grafite:not([data-theme="light"]) main.pg .selo-cg em{color:#7A5A00!important}
html.std.nm-black.nm-grafite:not([data-theme="light"]) main.pg .quad{background:linear-gradient(180deg,#2F343B 0%,#262A30 100%)!important;border-color:#111418!important;--line:#3A414B;box-shadow:0 8px 22px rgba(0,0,0,.3)}
html.std.nm-black.nm-grafite:not([data-theme="light"]) main.pg .quad div{background:transparent!important}html.std.nm-black.nm-grafite:not([data-theme="light"]) main.pg .quad span{color:#A9B1BD!important}html.std.nm-black.nm-grafite:not([data-theme="light"]) main.pg .quad b{color:#F3F4F6!important}html.std.nm-black.nm-grafite:not([data-theme="light"]) main.pg .quad b.urg,html.std.nm-black.nm-grafite:not([data-theme="light"]) main.pg .quad .urg{color:#FB7185!important}html.std.nm-black.nm-grafite:not([data-theme="light"]) main.pg .quad small{color:#C9CFD8!important}
html.std.nm-black.nm-grafite:not([data-theme="light"]) main.pg .acoes a.pri,html.std.nm-black.nm-grafite:not([data-theme="light"]) main.pg .acoes a.pag{color:#2F353C!important;border-color:#7A828E!important;background:transparent!important}
html.std.nm-black.nm-grafite:not([data-theme="light"]) main.pg .acoes a.pri:hover,html.std.nm-black.nm-grafite:not([data-theme="light"]) main.pg .acoes a.pag:hover{color:#111418!important;border-color:#111418!important}
@media (min-width:900px){html.std.nm-black.nm-grafite:not([data-theme="light"]) .abas{background:linear-gradient(180deg,#262B31 0%,#262B31 22%,#4A525C 130%)!important}}
html.std.nm-black.nm-grafite:not([data-theme="light"]) .mg-filtro button[aria-pressed=true],html.std.nm-black.nm-grafite:not([data-theme="light"]) .mg-disp.on{color:#111418;border-color:#111418}
html.std.nm-black.nm-grafite:not([data-theme="light"]) .mg-it .ln b.bom{color:#0B6B3A}
html.std.nm-black.nm-grafite:not([data-theme="light"]) .mg-c.on{border-color:#D4AF37;border-left-color:#D4AF37}
html.std.nm-black.nm-grafite:not([data-theme="light"]) .mg-corpo .bal{box-shadow:inset 0 1px 0 rgba(255,255,255,.07),0 12px 26px rgba(0,0,0,.45),0 4px 8px rgba(0,0,0,.3)}
html.std.nm-black.nm-grafite:not([data-theme="light"]) .mg-itens{padding-bottom:18px}html.std.nm-black.nm-grafite:not([data-theme="light"]) .mg-it{background:linear-gradient(180deg,#B4BBC5 0%,#9EA5AF 100%);border-color:#111418;box-shadow:inset 0 1px 0 rgba(255,255,255,.5),0 12px 26px rgba(0,0,0,.45),0 4px 8px rgba(0,0,0,.3)}
html.std.nm-black.nm-grafite:not([data-theme="light"]) .card,html.std.nm-black.nm-grafite:not([data-theme="light"]) aside,html.std.nm-black.nm-grafite:not([data-theme="light"]) .mg-c,html.std.nm-black.nm-grafite:not([data-theme="light"]) .bal{background:linear-gradient(180deg,#2C323A 0%,#252A31 100%);border-color:#3A414B;box-shadow:inset 0 1px 0 rgba(255,255,255,.07),0 8px 22px rgba(20,24,30,.28)}
html.std.nm-black.nm-grafite:not([data-theme="light"]) .card.meu{background:linear-gradient(90deg,rgba(212,175,55,.14),rgba(212,175,55,.03) 20%,transparent 45%),#252A31}
html.std.nm-black.nm-grafite:not([data-theme="light"]) .busca,html.std.nm-black.nm-grafite:not([data-theme="light"]) .busca select{background:#DCE0E5;border-color:#98A0AB;color:#111418}
html.std.nm-black.nm-grafite:not([data-theme="light"]) .busca input{color:#111418}
html.std.nm-black.nm-grafite:not([data-theme="light"]) .top-t{background:linear-gradient(180deg,#2C323A 0%,#252A31 100%)!important;border-color:#3A414B!important}
html.std.nm-black.nm-grafite:not([data-theme="light"]) .top-t h1,html.std.nm-black.nm-grafite:not([data-theme="light"]) .top-t h1 svg{color:#F3F4F6!important}
html.std.nm-black.nm-grafite:not([data-theme="light"]) .top-t p{color:#B0B8C4!important}
html.std.nm-black.nm-grafite:not([data-theme="light"]) .secao,html.std.nm-black.nm-grafite:not([data-theme="light"]) .vazio,html.std.nm-black.nm-grafite:not([data-theme="light"]) .tut-vid,html.std.nm-black.nm-grafite:not([data-theme="light"]) .uso-vid,html.std.nm-black.nm-grafite:not([data-theme="light"]) .ct-cx,html.std.nm-black.nm-grafite:not([data-theme="light"]) .dc,html.std.nm-black.nm-grafite:not([data-theme="light"]) .fn-cx,html.std.nm-black.nm-grafite:not([data-theme="light"]) .g-kpi{--field:#22272E;--ink:#F3F4F6;--muted:#B0B8C4;--dim:#8E98A8;--accent:#B0B8C4;--surf:#2C323A;--surf2:#343A43;--line:#3A414B;--line2:#444C57;color:#F3F4F6;background:linear-gradient(180deg,#2C323A 0%,#252A31 100%);border-color:#3A414B;box-shadow:inset 0 1px 0 rgba(255,255,255,.07),0 8px 22px rgba(20,24,30,.28)}
html.std.nm-black.nm-grafite:not([data-theme="light"]) .vazio b{color:#F3F4F6}
html.std.nm-black.nm-grafite:not([data-theme="light"]) .aviso:not(.dc){background:#F3E7C2;border-color:#C9A23A;color:#3A2C05}
html.std.nm-black.nm-grafite:not([data-theme="light"]) .top .av{color:#F3F4F6}
html.std.nm-black.nm-grafite:not([data-theme="light"]) .cab>span>b:first-child{color:#111418!important}
html.std.nm-black.nm-grafite:not([data-theme="light"]) .cab .salva-cab .salvar-todas,html.std.nm-black.nm-grafite:not([data-theme="light"]) .cab .salva-cab .salvar-todas svg{color:#111418!important;text-shadow:none!important;filter:none!important}
html.std.nm-black.nm-grafite:not([data-theme="light"]) .cab .salva-cab .salvar-todas b{color:#111418!important}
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
.pl-saldo{margin:16px 0 4px;background:var(--surf);border:1px solid var(--line);border-radius:14px;padding:16px 18px}
.pl-s-cab{display:flex;justify-content:space-between;align-items:baseline;gap:10px;flex-wrap:wrap;margin-bottom:12px}.pl-s-cab b{font-size:15px}.pl-s-cab small{color:var(--muted);font-size:12.5px}
.pl-s-grade{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:14px}.pl-s-det{display:block;margin-top:10px;color:var(--dim);font-size:12.5px}.ct-grade{display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:14px;margin-top:14px}.ct-box{border:1px solid var(--line);background:var(--surf);border-radius:12px;padding:18px}.ct-box>b{display:block;font-size:15px;margin-bottom:10px;color:var(--ink)}.ct-box ul{list-style:none;margin:0 0 10px;padding:0}.ct-box li{display:flex;justify-content:space-between;gap:10px;padding:7px 0;border-bottom:1px solid var(--line);font-size:13.5px}.ct-box li i{font-style:normal;color:var(--muted);white-space:nowrap}.ct-box small{color:var(--dim);font-size:12px}.ct-box p{margin:0 0 12px;font-size:13.5px;color:var(--muted);line-height:1.5}.ct-bt{font:700 13px var(--font);padding:8px 14px;border-radius:9px;border:1px solid var(--line2);background:transparent;color:var(--muted);cursor:pointer}.ct-bt:hover{color:var(--ink);border-color:var(--muted)}
.pl-s-top{display:flex;justify-content:space-between;font-size:13.5px;margin-bottom:6px}.pl-s-top b{font-variant-numeric:tabular-nums}
.pl-s-bar{height:8px;border-radius:99px;background:rgba(127,127,127,.22);overflow:hidden}.pl-s-bar i{display:block;height:100%;border-radius:99px;background:#D4AF37}
.pl-s-it small{display:block;margin-top:5px;color:var(--muted);font-size:12px}
.pl-s-it.quase .pl-s-bar i{background:#F59E0B}.pl-s-it.quase small{color:#F59E0B}.pl-s-it.fim .pl-s-top b,.pl-s-it.fim small{color:#F87171}
html.nm-black:not([data-theme="light"]) .pl-saldo{background:linear-gradient(180deg,#161B21 0%,#12161B 100%);border-color:var(--nm-gold-borda)}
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
.tut-seg{background:linear-gradient(160deg,rgba(234,179,8,.14),rgba(234,179,8,.04));border-color:rgba(234,179,8,.35)}.tut-seg small{font:700 11px var(--font);letter-spacing:.1em;text-transform:uppercase;color:var(--gold)}.tut-seg h3{font-size:19px;line-height:1.3}.tut-seg p{margin:0;font-size:13.5px;color:var(--muted);line-height:1.5}.pl-trava{margin-left:auto;font:800 9.5px var(--font);letter-spacing:.08em;text-transform:uppercase;color:#D4AF37;border:1px solid rgba(212,175,55,.55);border-radius:999px;padding:1px 6px}.docs-cab{display:flex;align-items:center;gap:12px;flex-wrap:wrap}.docs-bts{margin-left:auto;display:inline-flex;gap:8px}.docs-zip{background:transparent;cursor:pointer;font:700 13px var(--font);padding:7px 14px;border-radius:999px;border:1px solid var(--line2);color:var(--accent);text-decoration:none;white-space:nowrap}.docs-zip:hover{border-color:var(--accent)}.docs-zip.baixando{opacity:.6;pointer-events:none}.opc-todos{border-top:1px solid var(--line);margin-top:3px;padding-top:7px}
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
  .lat-logo .lg-nome{display:none}.lat-logo .lg-nome{font:800 19px var(--font);letter-spacing:-.01em;color:#D4AF37}.lat-logo .lg-nome b{color:#F3F4F6;font-weight:800}:root[data-theme="light"] .lat-logo .lg-nome{color:#B08A18}:root[data-theme="light"] .lat-logo .lg-nome b{color:#11161D}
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
.al-ac button:hover{color:var(--ink);border-color:var(--muted)}.al-ac button.del:hover{color:var(--rm);border-color:var(--rm-ln)}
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
.fim-som{margin:2px 0 6px;font:600 12.5px var(--font);padding:6px 12px;border-radius:999px;border:1px solid var(--line2);background:transparent;color:var(--muted);cursor:pointer}.fim-som:hover{color:var(--ink)}.fim-t{margin:0 0 4px!important}.fim-l{list-style:none;margin:0 0 10px;padding:0;display:grid;gap:4px;font-size:14px;color:var(--ink);max-height:160px;overflow:auto}
.fim-em{font-size:54px;line-height:1}.fim-card{position:relative}.fim-x{position:absolute;top:10px;right:12px;width:30px;height:30px;border-radius:50%;border:0;background:transparent;color:var(--muted);font:400 22px/1 var(--font);cursor:pointer}.fim-x:hover{color:var(--ink);background:var(--surf2)}.fim-bar{margin:16px auto 0;height:4px;width:70%;border-radius:99px;background:var(--line);overflow:hidden}.fim-bar i{display:block;height:100%;background:#D4AF37;border-radius:99px;animation:fimTempo 15s linear forwards}@keyframes fimTempo{from{width:100%}to{width:0}}.fim-ok{margin-top:10px;border:0;border-radius:12px;padding:11px 26px;font:800 15px var(--font);background:var(--accent);color:var(--accent-ink);cursor:pointer}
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
.fn-bt{font:700 14px var(--font);padding:10px 18px;border-radius:10px;border:0;cursor:pointer;background:var(--gold);color:#1A1405}
.fn-bt.sec{background:transparent;color:var(--muted);border:1px solid var(--line)}
.fn-busca input{width:100%;max-width:420px;padding:10px 14px;border-radius:10px;border:1px solid var(--line);background:var(--field,var(--surf));color:var(--ink);font:14px var(--font)}
.fn-grupo h3{margin:4px 0 8px;font-size:14px;color:var(--muted);text-transform:uppercase;letter-spacing:.06em}.fn-grupo h3 small{font-weight:600;color:var(--dim);margin-left:4px}
.fn-cx{list-style:none;margin:0;padding:0;background:var(--surf);border:1px solid var(--line);border-radius:12px;overflow:hidden}
.fn-li{display:flex;gap:18px;align-items:center;padding:10px 18px;border-top:1px solid var(--line)}.fn-txt{flex:1;min-width:0}.fn-li:first-child{border-top:0}
.fn-nome{font:700 15px var(--font);color:var(--ink);text-decoration:none}a.fn-nome:hover{color:var(--gold);text-decoration:underline}a.fn-nome span{font-size:13px;color:var(--gold)}
.fn-info{font-size:13px;justify-content:flex-end;color:var(--muted);display:flex;flex-wrap:wrap;gap:0 8px}.fn-info a{color:var(--muted);text-decoration:none}.fn-info a:hover{color:var(--gold)}.fn-info i{font-style:normal;color:var(--dim)}
.fn-obs{margin-top:2px;font-size:12.5px;color:var(--dim);font-style:italic}
.fn-ed{display:flex;gap:4px;flex-shrink:0;opacity:.55}.fn-li:hover .fn-ed{opacity:1}
.fn-ed button{background:none;border:0;color:var(--muted);font:600 12.5px var(--font);cursor:pointer;padding:4px 6px;border-radius:6px}.fn-ed button:hover{color:var(--ink);background:var(--surf2)}.fn-ed .fn-tira:hover{color:var(--bad)}
.fn-ico-a{display:flex;text-decoration:none}.fn-ico{position:relative;flex-shrink:0;width:32px;height:32px;border-radius:8px;background:var(--surf2);border:1px solid var(--line);display:grid;place-items:center;overflow:hidden}.fn-ico::before{content:attr(data-l);font:800 14px var(--font);color:var(--gold)}.fn-ico img{position:absolute;inset:0;width:100%;height:100%;object-fit:contain;padding:5px;background:#fff}
.fn-site{display:flex;gap:8px}.fn-site input{flex:1;min-width:0}.fn-site .fn-bt{padding:8px 14px;white-space:nowrap}.fn-dica{font-weight:500;color:var(--dim);margin-left:6px}.fn-st{font-size:13px;color:var(--muted);padding:8px 12px;border-radius:8px;background:var(--surf2)}.fn-st.ok{color:var(--ink)}.fn-st.ok::first-letter{color:var(--gold)}.fn-form input.fn-auto{border-color:var(--gold)!important}
.fn-cats{display:flex;flex-wrap:wrap;gap:8px}.fn-cat{font:600 13px var(--font);padding:7px 14px;border-radius:999px;border:1px solid var(--line);background:var(--surf);color:var(--muted);cursor:pointer}.fn-cat small{font-weight:700;color:var(--dim);margin-left:2px}.fn-cat:hover{color:var(--ink)}.fn-cat[aria-pressed="true"]{background:var(--gold);border-color:var(--gold);color:#1A1405}.fn-cat[aria-pressed="true"] small{color:#1A1405;opacity:.7}.fn-tag{display:inline-block;margin-left:10px;font:600 11.5px var(--font);color:var(--muted);background:var(--surf2);border:1px solid var(--line);border-radius:999px;padding:2px 9px;vertical-align:2px}
.fn-filtros{display:flex;gap:10px;flex-wrap:wrap}.fn-filtros .fn-busca{flex:1;min-width:220px;max-width:420px}.fn-busca input{max-width:none!important}.fn-sel{padding:10px 36px 10px 14px;border-radius:10px;border:1px solid var(--line);background:var(--field,var(--surf)) url("data:image/svg+xml,%3Csvg xmlns=%27http://www.w3.org/2000/svg%27 width=%2712%27 height=%2712%27 viewBox=%270 0 24 24%27 fill=%27none%27 stroke=%27%23D4AF37%27 stroke-width=%273%27%3E%3Cpath d=%27m6 9 6 6 6-6%27/%3E%3C/svg%3E") no-repeat right 12px center;color:var(--dim);font:500 14px var(--font);cursor:pointer;-webkit-appearance:none;appearance:none;max-width:100%}.fn-filtros .fn-sel{color:#8E98A8!important}.fn-filtros .fn-sel.on{border-color:var(--gold)!important;color:var(--gold)!important}.fn-sel option{color:#fff;background:#0B0B0D}.fn-sel option:checked{color:#D4AF37}html.nm-black.nm-grafite:not(.std):not([data-theme="light"]) .fn-sel option{background:#45363A;color:#fff}html.nm-black.nm-grafite:not(.std):not([data-theme="light"]) .fn-sel{background-color:#3A3236}
.fn-vazio{padding:22px;color:var(--muted);font-size:14px}
.fn-form{display:grid;grid-template-columns:1fr 1fr;gap:10px 14px;padding:16px 18px}.fn-form .tudo{grid-column:1/-1}
.fn-form label{display:grid;gap:4px;font:600 12.5px var(--font);color:var(--muted)}
.fn-form input{padding:9px 12px;border-radius:8px;border:1px solid var(--line);background:var(--field,var(--surf2));color:var(--ink);font:14px var(--font)}
.fn-acoes{display:flex;gap:8px}
.fn-li.ed{display:block;padding:0;background:var(--surf2)}
@media(max-width:640px){.fn-form{grid-template-columns:1fr}.fn-tag{display:none}.fn-li{display:grid;grid-template-columns:32px 1fr;gap:4px 12px;padding:10px 14px}.fn-li>.fn-ico,.fn-li>.fn-ico-a{grid-row:span 3;align-self:start;margin-top:2px}.fn-info{justify-content:flex-start}.fn-ed{opacity:1;margin-left:-6px}}
.dc-cab{display:flex;gap:16px;align-items:flex-end;justify-content:space-between;flex-wrap:wrap}
.dc-zip{font:700 14px var(--font);padding:10px 16px;border-radius:10px;background:var(--accent);color:#06121f;text-decoration:none;white-space:nowrap}
.dc-res{display:flex;flex-wrap:wrap;gap:8px}.dc-res span{font:500 13px var(--font);padding:6px 12px;border-radius:999px;background:var(--surf);border:1px solid var(--line);color:var(--muted)}.dc-res b{font-weight:800;color:var(--ink);margin-right:2px}.dc-res .r-av b{color:var(--gold)}.dc-res .r-vc b{color:var(--bad)}html.std.nm-black.nm-grafite:not([data-theme="light"]) .dc-res .r-av b{color:#9A7512}
.dc-grupo h3{margin:6px 0 10px;font-size:15px;color:var(--muted);text-transform:uppercase;letter-spacing:.06em}
.dc-grade{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:12px}
.dc{background:var(--surf);border:1px solid var(--line);border-radius:14px;padding:14px 16px;display:grid;gap:10px;align-content:start;transition:opacity .2s}
.dc.ok{border-left-color:var(--line)}.dc.falta{border-style:dashed;border-left-style:solid}
.dc.ocupado{opacity:.5;pointer-events:none}.dc.ocupado:has(.lendo){opacity:1}.dc .lendo{opacity:.85}.dc .lendo::before{content:"";display:inline-block;width:12px;height:12px;margin-right:7px;vertical-align:-2px;border:2px solid currentColor;border-right-color:transparent;border-radius:50%;animation:g .7s linear infinite}
.dc-top{display:flex;gap:12px;align-items:flex-start}.dc-ico{flex:none;width:38px;height:38px;border-radius:10px;display:grid;place-items:center;font:800 11px var(--font);background:var(--surf2);color:var(--muted)}
.dc.venc .dc-ico{background:var(--bad-bg);color:var(--bad)}.dc.aviso .dc-ico{background:var(--gold-soft);color:var(--gold)}
.dc-tit{flex:1;min-width:0}.dc-tit b{display:block;font-size:14.5px;color:var(--ink)}.dc-tit small{display:block;font-size:12.5px;color:var(--dim);margin-top:2px}
.dc-st{flex:none;font:700 11.5px var(--font);padding:4px 9px;border-radius:999px;background:var(--surf2);color:var(--muted);white-space:nowrap}
.dc.ok .dc-st{color:var(--muted)}.dc.aviso .dc-st{color:var(--ink);background:var(--surf2)}.dc.venc .dc-st{color:var(--ink);background:var(--surf2)}html.std.nm-black.nm-grafite:not([data-theme="light"]) .fn-cx input,html.std.nm-black.nm-grafite:not([data-theme="light"]) .dc input{background:#22272E!important;color:#F3F4F6!important;border-color:#444C57!important;color-scheme:dark}
.dc-arq{font-size:13px;color:var(--ink);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.dc-arq span{color:var(--dim)}
.dc-val{display:flex;align-items:center;gap:10px;font:600 13px var(--font);color:var(--muted)}.dc-val input{font:600 13.5px var(--font);padding:6px 10px;border-radius:8px;border:1px solid var(--line2);background:var(--bg);color:var(--ink);color-scheme:dark}
:root[data-theme="light"] .dc-val input{color-scheme:light}
.dc-bts{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
.dc-bt{font:700 13px var(--font);padding:8px 12px;border-radius:9px;border:0;background:var(--accent);color:#06121f;cursor:pointer;text-decoration:none}
.dc-bt.sec{background:transparent;color:var(--muted);border:1px solid var(--line2)}.dc-bt.sec:hover{color:var(--ink)}.dc-bt.tira:hover{color:var(--rm);border-color:var(--rm-ln)}
.dc-bts .dc-bt,html.nm-black:not([data-theme="light"]) .dc-bts .dc-bt{background:transparent;color:var(--muted);border:1px solid var(--line2);box-shadow:none}.dc-bts .dc-bt:hover,html.nm-black:not([data-theme="light"]) .dc-bts .dc-bt:hover{background:transparent;color:var(--ink);border-color:var(--muted)}.dc-zip,html.nm-black:not([data-theme="light"]) .dc-zip{background:transparent!important;color:var(--muted)!important;border:1px solid var(--line2)!important;box-shadow:none!important}.dc-zip:hover,html.nm-black:not([data-theme="light"]) .dc-zip:hover{background:transparent!important;color:var(--ink)!important;border-color:var(--muted)!important}.dc-bts .dc-bt.tira:hover,html.nm-black:not([data-theme="light"]) .dc-bts .dc-bt.tira:hover{color:var(--rm);border-color:var(--rm-ln)}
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
.rb-parar{font:800 13px var(--font);padding:10px 16px;border-radius:10px;border:1px solid var(--rm-ln);cursor:pointer;background:transparent;color:var(--rm)}.rb-parar:hover{background:rgba(251,113,133,.08)}
.rb-parar.ret{color:#34D399;border-color:rgba(52,211,153,.4)}.rb-parar.ret:hover{background:rgba(52,211,153,.08)}:root[data-theme="light"] .rb-parar.ret{color:#059669;border-color:rgba(5,150,105,.35)}
.rb-int{display:flex;align-items:center;gap:6px;font-size:13px;color:var(--muted)}.rb-int input{width:56px;font:600 13px var(--mono);padding:7px 8px;border-radius:8px;border:1px solid var(--line2);background:var(--bg);color:var(--ink)}
@media(max-width:640px){h2.g-tit:has(#rb-con){flex-wrap:wrap;row-gap:6px}h2.g-tit .rb-con{margin-left:0}}
.rb-con{display:inline-flex;align-items:center;gap:7px;margin-left:10px;padding:4px 11px;border-radius:999px;font:600 12.5px var(--font);letter-spacing:0;text-transform:none;vertical-align:middle;color:var(--muted);background:var(--surf2)}.rb-con i{width:10px;height:10px;border-radius:50%;background:var(--muted)}.rb-con.ok{color:var(--good);background:var(--good-bg)}.rb-con.ok i{background:var(--good);box-shadow:0 0 0 3px color-mix(in srgb,var(--good) 25%,transparent);animation:pisca 2s infinite}.rb-con.off{color:var(--bad);background:color-mix(in srgb,var(--bad) 14%,transparent)}.rb-con.off i{background:var(--bad)}.rb-con.net{color:var(--gold);background:var(--gold-soft)}.rb-con.net i{background:var(--gold)}.rb-st{font-size:13px;color:var(--muted)}.rb-st b{color:var(--ink)}
.rb-dir{display:flex;align-items:center;gap:12px;flex:none}.rb-rel{font-size:14.5px;padding:5px 13px}@media(max-width:640px){.rb-dir{flex-direction:column-reverse;align-items:flex-end;gap:8px}.rb-rel{font-size:14px;padding:5px 12px}}
.rb-cab{display:flex;justify-content:space-between;align-items:flex-start;gap:12px;padding-bottom:12px;margin-bottom:10px;border-bottom:1px solid var(--line)}.rb-id{min-width:0}.rb-id h3{margin:0;font-size:18px}.rb-id h3 small{font-size:12.5px;font-weight:500;color:var(--muted)}.rb-org{margin:5px 0 0;font-size:13.5px;font-weight:600;color:var(--ink)}.rb-per{margin:5px 0 0;font-size:12.5px;color:var(--muted)}.rb-per b{color:var(--ink);font-weight:600}.rb-tira{flex:none;font:600 12px var(--font);padding:6px 12px;border-radius:8px;border:1px solid var(--line2);background:transparent;color:var(--muted);cursor:pointer}.rb-tira:hover{color:var(--rm);border-color:var(--rm-ln)}.lista-de{display:flex;align-items:center;gap:7px;font-size:12.5px;color:var(--muted);margin:-4px 0 12px}.mini-spin{width:11px;height:11px;border:2px solid var(--line2);border-top-color:var(--accent);border-radius:50%;animation:g .8s linear infinite}.rb-tab{width:100%;border-collapse:collapse;font-size:13px}.rb-tab th{font-size:11px;text-transform:uppercase;letter-spacing:.04em;color:var(--dim);text-align:left;padding:6px;border-bottom:1px solid var(--line)}
.rb-tab td{padding:8px 6px;border-bottom:1px solid var(--line);vertical-align:middle}.rb-tab input[type=text]{width:92px;font:600 13px var(--mono);padding:6px 8px;border-radius:8px;border:1px solid var(--line2);background:var(--bg);color:var(--ink)}
.rb-tab .mx input{width:56px}.rb-g{color:var(--good);font-weight:700}.rb-p.rb-med{color:var(--warn)}.rb-ic{font-size:15px;vertical-align:-1px}.rb-p{color:var(--bad);font-weight:700}.rb-velha{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:12px;margin:0 0 14px;padding:14px 16px;border-radius:12px;border:1px solid rgba(251,191,36,.45);background:rgba(251,191,36,.08);font-size:13.5px;line-height:1.5}.rb-velha[hidden]{display:none}.rb-velha-bts{display:flex;align-items:center;gap:14px;flex-wrap:wrap}.rb-velha-bts a:not(.tut-bt){font-size:13px;font-weight:600}.rb-tab th.rb-c,.rb-tab td.rb-c{text-align:center}.rb-leit{margin-top:10px;font-size:12px;color:var(--muted);line-height:1.5;word-break:break-word}.rb-leit b{color:var(--ink)}.rb-prox{font-family:var(--mono);font-weight:700;white-space:nowrap}.rb-env{margin-left:8px;font:700 12px var(--font);padding:6px 12px;border-radius:8px;border:0;background:#D4AF37;color:#1A1405;cursor:pointer;vertical-align:middle}.rb-env:hover{filter:brightness(1.08)}.rb-env:disabled{opacity:.6;cursor:wait}
.rb-sw{position:relative;width:42px;height:24px;display:inline-block}.rb-sw input{opacity:0;width:0;height:0}.rb-sw span{position:absolute;inset:0;border-radius:999px;background:var(--line2);cursor:pointer;transition:.2s}.rb-sw span:before{content:"";position:absolute;width:18px;height:18px;left:3px;top:3px;border-radius:50%;background:#fff;transition:.2s}.rb-sw input:checked+span{background:var(--good)}.rb-sw input:checked+span:before{transform:translateX(18px)}
.rb-log{max-height:300px;overflow:auto;font-size:12.5px;display:grid;gap:4px}.rb-log div{padding:5px 8px;border-radius:7px;background:var(--surf2)}.rb-log .erro{color:var(--bad)}.rb-log .ok{color:var(--good)}.rb-log .piso{color:var(--warn)}.rb-log small{color:var(--dim);font-family:var(--mono);margin-right:6px}
.rb-res:empty,.rb-atl:empty{display:none}.rb-abas{margin:0 0 14px}.rb-abas-m,.rb-abas-c{display:flex;gap:6px;overflow-x:auto;padding:4px 4px 2px}.rb-abas-m button{font-size:14.5px!important;padding:10px 18px!important}.rb-abas-c{margin-top:8px;padding-left:14px;border-left:2px solid var(--line2)}.rb-abas-n{margin:10px 0 0;font-size:13.5px;color:var(--muted)}.rb-abas-n b{color:var(--ink)}.rb-abas button{position:relative;flex:none;font:700 13.5px var(--font);padding:9px 16px;border-radius:10px;border:1px solid var(--line2);background:var(--surf);color:var(--muted);cursor:pointer;white-space:nowrap}.rb-abas button:hover{color:var(--ink)}.rb-abas button.on{background:var(--accent-soft);border-color:var(--accent);color:var(--accent)}.rb-abas button i{position:absolute;top:-4px;right:-4px;width:11px;height:11px;border-radius:50%;background:var(--bad);border:2px solid var(--bg)}
.rb-res{display:flex;flex-wrap:wrap;gap:8px;margin:0 0 12px}.rb-res span{font:700 13px var(--font);padding:6px 12px;border-radius:999px;background:var(--surf2);color:var(--muted)}.rb-res span b{color:var(--ink)}.rb-res .at{background:rgba(239,68,68,.12);color:var(--bad)}.rb-res .at b{color:var(--bad)}.rb-res .g{background:rgba(16,185,129,.12);color:var(--good)}.rb-res .g b{color:var(--good)}
.ct-grade{display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:16px;align-items:start}.ct-cx [hidden]{display:none!important}.ct-cx{background:var(--surf);border:1px solid var(--line);border-radius:16px;padding:18px 20px;display:grid;gap:12px;min-width:0}.ct-h{margin:4px 0 0;font-size:15px}.ct-preco{display:grid;gap:4px;padding:14px 16px;border-radius:12px;border:1px solid rgba(212,175,55,.45);background:rgba(212,175,55,.08)}.ct-preco span{font-size:13px;font-weight:700;color:var(--muted)}.ct-preco>b{font-size:30px;color:#D4AF37;line-height:1.1}.ct-preco>b small{font-size:14px;color:var(--muted)}.ct-up{font-size:13px;color:var(--muted)}.ct-tab{display:grid;gap:2px;font-size:14px}.ct-tab>b{font-size:13px;color:var(--muted);margin-bottom:4px}.ct-tab>a{font-size:13px;color:#D4AF37;margin-top:6px}.ct-lin{display:flex;justify-content:space-between;padding:8px 10px;border-radius:8px;border-top:1px solid var(--line)}.ct-lin b{color:#D4AF37}.ct-lin.meu{background:rgba(212,175,55,.12);border-color:transparent;font-weight:700}.ct-lin i{font-style:normal;font-size:11px;font-weight:800;color:#0B0E11;background:#D4AF37;border-radius:20px;padding:2px 8px;margin-left:6px}.ct-up b{color:var(--ink)}.ct-up a{color:#D4AF37}.ct-f{display:grid;gap:10px}.ct-f label{display:grid;gap:5px;font-size:13px;font-weight:700;color:var(--muted)}.ct-f input{padding:11px 13px;border-radius:10px;border:1px solid var(--line);background:var(--field,transparent);color:var(--ink);font:inherit;font-size:15px;font-weight:400}.ct-2{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:10px}.ct-nota{margin:0;font-size:12.5px;color:var(--muted)}.ct-txt{margin:-4px 0 0;font-size:14px;line-height:1.55;color:var(--muted)}.ct-txt b{color:var(--ink)}.ct-erro{color:var(--bad,#f87171);font-size:14px;font-weight:700}.ct-pagar{padding:15px;border-radius:12px;border:0;background:#D4AF37;color:#0B0E11;font:inherit;font-size:16px;font-weight:800;cursor:pointer}.ct-pagar:disabled{opacity:.55;cursor:default}.ct-ok{font-size:16px;font-weight:700}:root[data-theme="light"] .ct-preco{background:#DFE3E8;border-color:#C9A227}:root[data-theme="light"] .ct-preco>b{color:#9A7512}:root[data-theme="light"] .ct-forma label:has(input:checked){background:#DFE3E8}.ct-forma{display:grid;grid-template-columns:repeat(3,1fr);gap:10px}@media(max-width:640px){.ct-forma{grid-template-columns:1fr;gap:8px}.ct-forma label{padding:10px 12px}}.ct-forma>span{grid-column:1/-1;font-size:13px;font-weight:700;color:var(--muted)}.ct-forma label{display:grid;grid-template-columns:auto 1fr;column-gap:10px;align-items:center;padding:12px 14px;border-radius:12px;border:1px solid rgba(212,175,55,.35);cursor:pointer}.ct-forma label:has(input:checked){border-color:#D4AF37;background:rgba(212,175,55,.12)}.ct-forma input{grid-row:span 2;accent-color:#D4AF37;width:18px;height:18px;margin:0}.ct-forma small{font-size:12px;color:var(--muted)}
.md-cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px}.md-card{display:grid;gap:2px;background:var(--surf);border:1px solid var(--line);border-radius:14px;padding:14px 16px;color:var(--ink);text-decoration:none}.md-card span{font-size:12.5px;font-weight:700;color:var(--muted)}.md-card b{font-size:26px;line-height:1.15}.md-card small{font-size:12px;color:var(--muted)}.md-card.at{border-color:rgba(239,68,68,.55)}.md-card.at b{color:var(--bad)}.md-card.g b{color:var(--good)}.md-selo{margin:4px 0 2px}.md-selo .nm-selo{margin:0;font-size:15px;padding:7px 18px 7px 7px;gap:10px}.md-selo .nm-selo i{width:30px;height:30px}.md-selo .nm-selo svg{width:18px;height:18px}.md-selo-p{display:flex;align-items:center;gap:4px;font-size:12px;color:var(--muted)}.md-selo-p .nm-selo{margin-right:6px}
.md-aviso{background:var(--surf2);border-radius:12px;padding:10px 14px;margin:0}.md-ok{color:var(--muted);margin:0}.md-lista,.md-av{display:grid;gap:8px}.md-ev{display:flex;gap:14px;align-items:flex-start;padding:10px 12px;border:1px solid var(--line);border-radius:12px;color:var(--ink);text-decoration:none;border-left:4px solid var(--line2)}.md-ev:hover{background:var(--surf2)}.md-ev.md-andamento{border-left-color:var(--good)}.md-ev.md-salva{border-left-color:var(--warn)}.md-ev.md-encerrada{opacity:.75}
.md-h{font:800 17px var(--font);min-width:64px;display:grid}.md-h small{font-size:11.5px;font-weight:700;color:var(--muted);text-transform:capitalize}.md-c{display:grid;gap:2px;min-width:0}.md-c small{color:var(--muted);font-size:12.5px}.md-obj{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.md-i{font-size:13px;margin-top:2px}.md-ao{color:var(--good)}
.md-a{display:flex;justify-content:space-between;gap:10px;padding:10px 12px;border-radius:10px;background:var(--surf2);color:var(--ink);text-decoration:none;font-size:14px}.md-a>span:last-child{color:var(--muted)}.md-at{color:var(--ink)}.md-a:hover span{color:var(--accent)}.md-a-conv{background:rgba(245,158,11,.12)}.md-a-robo{background:rgba(239,68,68,.12)}
.pt-barra{display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap}.pt-barra .rb-abas{margin:0}.pt-f{display:flex;gap:6px;flex-wrap:wrap}.pt-f small{opacity:.7;margin-left:2px}#pt-per{font:600 13.5px var(--font);padding:9px 12px;border-radius:10px;border:1px solid var(--line2);background:var(--surf);color:var(--ink)}
.pt-tab{overflow-x:auto}.pt-tab table{width:100%;border-collapse:collapse;font-size:14px}.pt-tab th{text-align:left;font-size:12px;color:var(--muted);padding:12px 14px;border-bottom:1px solid var(--line)}.pt-tab td{padding:12px 14px;border-bottom:1px solid var(--line);vertical-align:top}.pt-tab tr:last-child td{border-bottom:0}.pt-tab td small{display:block;color:var(--muted);font-size:12.5px}.pt-d{white-space:nowrap}
.pt-it{display:grid;gap:3px}.pt-it span{font-size:13px;white-space:nowrap}.pt-it i{font-style:normal;color:var(--muted)}.pt-it .g{color:var(--good);font-weight:700}.pt-r{font:700 13px var(--font);padding:5px 10px;border-radius:999px;white-space:nowrap;background:var(--surf2);color:var(--muted)}.pt-r.g{background:rgba(16,185,129,.14);color:var(--good)}.pt-r.cv{background:rgba(245,158,11,.14);color:var(--warn)}.pt-r.and{background:rgba(59,130,246,.14);color:var(--accent)}.pt-v{display:block;margin-top:6px;font-size:12px;color:var(--muted);max-width:260px}.pt-obj{margin-top:2px}.pt-lk{color:var(--ink);text-decoration:none}.pt-lk:hover{text-decoration:underline}.pt-gov{font-size:11.5px;font-weight:700;padding:2px 8px;border-radius:999px;background:var(--surf2);color:var(--muted);white-space:nowrap}.pt-semcnpj{background:rgba(245,158,11,.12);border-radius:12px;padding:10px 14px;margin:0}
.rb-atl{display:grid;gap:6px;margin:0 0 12px}.rb-atl a{display:flex;align-items:center;gap:10px;text-decoration:none;color:var(--ink);font-size:13.5px;padding:8px 12px;border-radius:10px;border:1px solid var(--line);background:var(--surf2)}.rb-atl a:hover{border-color:var(--accent)}.rb-atl a i{width:10px;height:10px;border-radius:50%;flex:none;background:var(--good)}.rb-atl a.at i{background:var(--bad)}.rb-atl a.rb i{background:var(--warn)}.rb-atl a small{margin-left:auto;color:var(--muted);font-weight:600;white-space:nowrap}.rb-atl a.at small{color:var(--bad)}
section.secao.rb-at{outline:2px solid rgba(239,68,68,.55);outline-offset:-2px}section.secao[id^="rb-d-"]{scroll-margin-top:16px}.rb-alerta{margin:0 0 10px;padding:9px 12px;border-radius:10px;font-size:13px;font-weight:600;background:rgba(239,68,68,.1);color:var(--bad)}
.rb-tab tr.st-stop td:first-child,.rb-tab tr.st-perde td:first-child{box-shadow:inset 4px 0 var(--bad)}.rb-tab tr.st-robo td:first-child{box-shadow:inset 4px 0 var(--warn)}.rb-tab tr.st-ok td:first-child{box-shadow:inset 4px 0 var(--good)}.rb-tab tr.st-stop,.rb-tab tr.st-perde{background:rgba(239,68,68,.06)}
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
footer{font-size:12.5px;color:var(--muted)}html.std.nm-grafite:not([data-theme="light"]) footer{color:#1E232B;font-weight:500}

@media (max-width:900px){
  .grade{grid-template-columns:1fr}
  aside{position:static;max-height:none}
  .card{grid-template-columns:1fr}
  .lado{grid-column:1;grid-row:auto;grid-template-columns:1fr 1fr;border-left:0;padding-left:0;border-top:1px solid var(--line);padding-top:10px}
}
@media (max-width:560px){  /* celular: topo numa linha só (logo + selo + foto + lua) e sem o quadro do título */
  .top{flex-wrap:nowrap!important;gap:8px!important;align-items:center}
  .top .marca{height:38px!important;max-width:none!important;flex:none}
  html.std.nm-black.nm-grafite:not([data-theme="light"]) .top .marca:not(.marca-clara){display:none!important}
  html.std.nm-black.nm-grafite:not([data-theme="light"]) .top .marca-clara{display:block!important}
  .top .top-t{display:none!important}
  .top .conta{width:auto!important;margin-left:auto!important;gap:6px!important}
  .top .conta b,.top .conta>a:not(.quem){display:none!important}
  .top .conta .av{width:34px!important;height:34px!important}
  .top .tema{width:36px!important;height:36px!important;flex:none}
  .nm-selo{margin-right:0;gap:4px!important;padding-right:0!important;font-size:9.5px!important;letter-spacing:.04em!important}.nm-selo i{width:16px!important;height:16px!important}
}
@media (max-width:560px){.quad{grid-template-columns:1fr 1fr!important}.quad div{padding:12px 12px}.quad b{font-size:12.5px;white-space:nowrap}}  /* celular: datas em 2 colunas */
@media (max-width:900px){
  .f-tog{display:flex!important;width:100%;justify-content:space-between;align-items:center;padding:12px 16px;background:transparent;border:0;color:var(--ink);font:700 14px var(--font);cursor:pointer}
  .f-tog::after{content:"▾";transition:transform .2s}aside.fx:not(.ab) .f-tog::after{transform:rotate(-90deg)}
  aside.fx:not(.ab)>details{display:none}
  .ufs{display:grid!important;grid-template-columns:repeat(7,minmax(0,1fr));gap:5px!important}
  .ufc{min-width:0!important;padding:7px 0!important;font-size:12px!important}.ufc.br{grid-column:span 2;padding:7px 0!important}
}
.f-tog{display:none}
.menu-bt,.menu-fundo,.menu-cab{display:none}
@media (max-width:899px){  /* celular: menu sanduíche */
  .menu-bt{display:grid;place-items:center;width:38px;height:38px;flex:none;border-radius:10px;border:1px solid var(--line2);background:transparent;color:var(--ink);cursor:pointer;padding:0}
  .menu-bt svg{width:20px;height:20px}
  nav.abas{display:none!important}
  html.menu-ab nav.abas{display:flex!important;position:fixed;top:0;left:0;bottom:0;width:min(300px,82vw);z-index:95;flex-direction:column;align-items:stretch;gap:2px;margin:0;padding:16px 12px 22px;background:var(--surf)!important;border:0;border-right:1px solid var(--line);overflow-y:auto;box-shadow:12px 0 40px rgba(0,0,0,.45)}
  html.menu-ab nav.abas .aba{justify-content:flex-start;gap:14px;padding:12px;border:0;border-radius:10px;font-size:15px;white-space:nowrap}
  html.menu-ab nav.abas .aba[aria-current="page"]{background:var(--surf2);color:var(--ink)}
  html.menu-ab nav.abas .aba svg{width:20px;height:20px;flex:none}
  html.menu-ab nav.abas .lat-logo,html.menu-ab nav.abas #salva-slot{display:none!important}
  html.menu-ab nav.abas .lat-pe{display:flex;flex-direction:column;gap:2px;margin-top:auto;padding-top:10px;border-top:1px solid var(--line)}
  html.menu-ab nav.abas .lat-conta{display:flex;flex-direction:column;gap:2px}
  html.menu-ab nav.abas .lat-conta .quem{display:flex;align-items:center;gap:12px;padding:8px 12px;text-decoration:none;color:var(--ink)}
  html.menu-ab nav.abas .lat-conta .quem b{font-size:14px}
  html.menu-ab nav.abas .lat-conta .av{display:inline-grid;place-items:center;width:34px!important;height:34px!important;flex:none;border-radius:50%;background:var(--accent-soft);color:var(--accent);font:800 12px var(--font);overflow:hidden}
  html.menu-ab .menu-fundo{display:block;position:fixed;inset:0;z-index:94;background:rgba(0,0,0,.5)}
  html.menu-ab nav.abas .menu-cab{display:flex!important;align-items:center;gap:12px;padding:0 0 12px;margin-bottom:6px;border-bottom:1px solid var(--line)}
  .menu-cab .menu-bt{display:grid}
  .menu-logo{display:flex;align-items:center;gap:8px;text-decoration:none}
  .menu-logo img{width:34px;height:auto;flex:none}.menu-logo .lg-cla{display:none}
  .menu-logo .lg-nome{display:block;font:800 18px var(--font);letter-spacing:-.01em;color:#D4AF37}.menu-logo .lg-nome b{color:var(--ink);font-weight:800}
  :root[data-theme="light"] .menu-logo .lg-cla,html.std:not([data-theme="light"]) .menu-logo .lg-cla{display:block}
  :root[data-theme="light"] .menu-logo .lg-esc,html.std:not([data-theme="light"]) .menu-logo .lg-esc{display:none}
  :root[data-theme="light"] .menu-logo .lg-nome,html.std:not([data-theme="light"]) .menu-logo .lg-nome{color:#B08A18}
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
    <a class="aba" id="aba-dia" href="/meu-dia" title="Disputas de hoje, próximas e avisos"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><rect x="3.5" y="5" width="17" height="15.5" rx="2.5"/><path d="M3.5 10h17M8 3v4M16 3v4"/><path d="m9 15 2 2 4-4"/></svg>Meu dia</a>
    <a class="aba" id="aba-msg" href="/mensagens" title="Mensagens do Pregoeiro e disputas ao vivo (abre em janela separada)"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12a8 8 0 0 1-11.6 7.1L4 20l1-4.6A8 8 0 1 1 21 12z"/></svg>Mensagens do Pregoeiro <b class="nmsg" id="n-msg" hidden>0</b></a>
    <a class="aba" id="aba-alerta" href="/alertas" title="Escolha o que quer receber no e-mail do dia"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M6 8a6 6 0 0 1 12 0c0 7 3 9 3 9H3s3-2 3-9"/><path d="M10.3 21a1.94 1.94 0 0 0 3.4 0"/></svg>Alertas</a>
    <a class="aba" id="aba-docs" href="/documentos" title="Contrato social, certidões e atestados, com aviso de vencimento"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M3 7.5A2.5 2.5 0 0 1 5.5 5H9l2 2.2h7.5A2.5 2.5 0 0 1 21 9.7v7.8a2.5 2.5 0 0 1-2.5 2.5h-13A2.5 2.5 0 0 1 3 17.5z"/><path d="M8.5 13.5l2.2 2.2 4.8-4.8"/></svg>Minha Empresa</a>
    <a class="aba" id="aba-forn" href="/fornecedores" title="Sua lista de fornecedores: nome, site, telefone e e-mail"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M8 6h12M8 12h12M8 18h12"/><circle cx="4" cy="6" r="1"/><circle cx="4" cy="12" r="1"/><circle cx="4" cy="18" r="1"/></svg>Meus Fornecedores</a>
    <a class="aba" id="aba-gasto" href="/gastos" title="Quanto o governo comprou de cada produto"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round"><path d="M4 20h16"/><path d="M7 16v-5"/><path d="M12 16V6"/><path d="M17 16v-8"/></svg>Gastos<span class="so-pc">do governo</span></a>
    <a class="aba" id="aba-score" href="/score" target="_blank" rel="noopener" title="MiraScore: veja se um órgão costuma pagar em dia (abre em outra aba)"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" aria-hidden="true"><path d="M4 17a8 8 0 0 1 16 0"/><path d="M12 17l4-5"/><circle cx="12" cy="17" r="1.3" fill="currentColor"/></svg>MiraScore</a>
    <a class="aba" id="aba-robo" href="/robo" hidden title="MiraRobô: lances automáticos nas suas disputas"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><rect x="4" y="8" width="16" height="12" rx="3"/><path d="M12 4v4"/><circle cx="12" cy="3" r="1"/><circle cx="9" cy="14" r="1.3"/><circle cx="15" cy="14" r="1.3"/><path d="M2 13v3M22 13v3"/></svg>MiraRobô</a>
    <a class="aba" id="aba-part" href="/participacoes" title="Histórico das disputas em que você participou"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M8 4h8v5a4 4 0 0 1-8 0V4z"/><path d="M16 6h3v1.5A3.5 3.5 0 0 1 15.6 11M8 6H5v1.5A3.5 3.5 0 0 0 8.4 11"/><path d="M12 13v4M8.5 20.5h7M10 17h4l.5 3.5h-5z"/></svg>Minhas participações</a>
    <a class="aba" id="aba-cert" style="white-space:normal;line-height:1.2" href="/certificado" title="Compre o certificado digital A1 da sua empresa"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3 4.5 6v5.5c0 4.6 3.2 8.4 7.5 9.5 4.3-1.1 7.5-4.9 7.5-9.5V6L12 3z"/><path d="m8.8 12 2.2 2.2 4.4-4.4"/></svg><span>Certificado Digital<br>e&#8209;CNPJ&nbsp;A1</span></a>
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

$("#uf").innerHTML = `<option value="BR">Todo o Brasil</option>` + UFS.map(([s, n]) => `<option value="${s}">${s} — ${n}</option>`).join("");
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
let ENC_ABERTA = false;  // Oportunidades: false = aba Abertas, true = aba Encerradas
document.addEventListener("click", (e) => { const b = e.target.closest && e.target.closest("[data-op-aba]"); if (b) { ENC_ABERTA = b.dataset.opAba === "1"; window.scrollTo(0, 0); desenharSalvas(); } });
function desenharSalvas() {
  // as que ainda estão abertas primeiro (a disputa mais próxima em cima); as encerradas vão para o fim
  const agora = agoraLocal(), fechou = (x) => !!(x.encerramento && x.encerramento < agora);
  const lista = Object.values(SALVAS).sort((a, b) => fechou(a) - fechou(b) || (a.encerramento || "9").localeCompare(b.encerramento || "9"));
  const abertas = lista.filter((x) => !fechou(x)), encerradas = lista.filter(fechou).reverse();  // encerradas: a mais recente em cima
  let h = `<div class="cab"><span>${lista.length ? "Oportunidades salvas" : "<b>0</b> oportunidades salvas para analisar"}</span><button type="button" class="mini-bt" id="voltar">← Voltar para a busca</button>${lista.length ? `<button type="button" class="remover-todas" id="remover-todas" title="Tirar todas das Oportunidades">🗑 Remover todas</button>` : ""}</div>`;
  if (!lista.length) h += `<div class="vazio"><b>Nenhuma oportunidade salva ainda</b>Na busca, clique em ☆ Salvar na licitação que quer analisar depois.</div>`;
  if (lista.length) h += `<div class="op-abas"><button type="button" data-op-aba="0" aria-pressed="${!ENC_ABERTA}">Abertas <b>${abertas.length}</b></button><button type="button" data-op-aba="1" aria-pressed="${ENC_ABERTA}">Encerradas <b>${encerradas.length}</b></button></div>`;
  const ver = ENC_ABERTA ? encerradas : abertas;
  if (lista.length && !ver.length) h += ENC_ABERTA ? `<div class="vazio"><b>Nenhuma encerrada</b>Quando a disputa de uma oportunidade salva acabar, ela vem para cá sozinha.</div>`
                                                   : `<div class="vazio"><b>Nenhuma oportunidade aberta</b>As que você salvou já encerraram: estão na aba Encerradas.</div>`;
  if (ENC_ABERTA && ver.length) h += `<p class="op-nota">A disputa destas já acabou. Elas vêm para cá sozinhas.</p>`;
  SEM_DOURADO = semDourado(lista);
  h += ver.map((x) => cartao(x, true)).join("");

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
window.addEventListener("storage", (e) => {  // trocou a cor em outra aba/janela (ex.: a janela das Mensagens): muda aqui também, na hora
  if (e.key !== "siga_tema") return;
  if (e.newValue === "claro") document.documentElement.setAttribute("data-theme", "light"); else document.documentElement.removeAttribute("data-theme");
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
// Mapa do Brasil (contornos dos estados: IBGE via click_that_hood, licença MIT), simplificado
const BR_MAPA = {"w":400,"h":388,"p":{"AC":"M3.7 124.2L12.8 128.4L34.8 133.5L50.6 142.1L70.9 151L66.8 154.8L64.1 155.2L61.6 157L60.4 159.1L57.3 158.5L55.4 161.5L52.4 163.1L50.7 163.4L50 161.9L44 161.2L38.8 161.2L34.7 162.5L33.3 161.3L32.4 162L32.4 150.2L33.2 149.7L32.6 147.6L33.6 146.3L26.7 151.7L17.4 152L17.7 150L16.5 149.5L16.7 148.1L15.6 146.9L7.5 146.2L9.5 144.2L10.1 141.9L6.7 138.2L6.9 136.9L4.4 135.6L3.5 132.3L2.1 131.2L2.9 129.8L0 127.7L0.3 125.6L2.8 125.2L1.8 123.3L3.7 124.2Z","AL":"M370.4 140.3L373.4 141.1L373.2 141.8L361.5 157L359.9 156.2L359.3 154.6L356.5 153.4L355.8 151.8L345 146.4L343.8 145.3L348.4 140.6L348.9 142L351 141.7L353.4 144.5L354.7 144.4L356.2 145.9L356.9 144.7L359.5 145.5L363.1 143.8L362.7 143.1L364.7 141.2L370.4 140.3Z","AM":"M64.1 32.3L66.3 35.2L66.4 40.9L68.6 40.2L73.8 45L76 44.9L79.3 42.5L80.8 42.4L81.7 43.6L80.8 45.1L81.3 46L83.3 43.2L84.8 43.2L85.4 41L86.2 41.4L88.3 39.4L89.1 40.2L92.2 37.3L92.8 38.9L95.2 36.4L95.5 33.2L96.3 32.6L99.3 32.4L102 30.5L104.3 30.8L105 32.2L108.4 33L107.5 36.5L110.8 41.7L110.3 48.1L113.5 55.8L112.5 58.9L110.4 60.1L115.1 63.8L116.3 66.4L118.8 66.7L120.3 68.2L119 66.4L119.3 61.5L120.4 59.1L122.8 57.4L125.7 58L128.1 61.4L131.6 59.7L130.7 57.5L134.2 49.8L145.1 49.8L145.4 55.9L146.7 56.7L146.7 58.7L149.6 61.3L150.5 63.7L152.3 64.7L153.6 63.5L154.2 66.5L159.6 69.6L161.8 69.6L163 71.5L166 72.6L166.2 74.4L172.1 72.7L169.2 75.1L168.5 76.6L169.1 76.9L152.3 114.5L149.2 119.2L152.4 125.7L150.1 130.5L151 133.5L149.7 137L149.6 139.2L150.6 139.2L150 139.9L119.3 140.1L117.8 139L115.4 140.9L114.1 140.1L113.5 138L112 138.1L111.8 136L110.2 135.9L108.8 133.5L107 131.9L99.7 131.8L98.2 135.4L96.6 135.4L96.8 137.8L94.8 139.3L94.6 141.7L88.2 141.9L85.5 146.4L84.1 144.6L82.1 145.3L82.3 146.7L80.3 146.3L78.8 147.9L77.2 146.2L72.9 146.1L72.1 148.3L69.1 150.2L50.6 142.1L34.8 133.5L12.8 128.4L1.8 123.3L3.4 119.7L8.2 117.2L7.2 112.6L9.9 108.8L11.3 103.3L20.3 97.4L29.3 96.1L30.9 93.9L35.2 93.7L36.4 95.9L37.3 94.9L37.9 95.8L38.8 95.1L44.2 63.7L42 60L42.1 57.5L37.8 54.3L38 46.9L42.2 46.2L43.4 45.1L44.5 46.4L46.9 46.1L46.2 45.2L46.7 43.7L45.3 41.8L39.9 41.7L39.9 35.3L42.7 34.6L44.2 35.3L56.1 35.2L55 34.3L55.6 32.9L58.3 34.2L59.7 32.2L61.3 32.3L63.3 30.1L64.1 32.3Z","AP":"M219.3 12.6L220.3 13.7L220.9 22.2L223.9 31.2L226.5 30.6L228.4 34.5L231.5 35.6L231.7 40.6L229.8 45.5L227.3 45.8L224.3 50.6L219 53.6L214.5 60.3L214.5 62.8L213.6 63.8L211.6 63.6L210.8 64.8L207.3 62.9L207.6 61.2L206.3 61L206.4 58.3L205 57.9L204.9 55.6L202.5 53.9L200.9 50.5L200.2 48.7L200.8 45.7L197.9 43.2L197.7 40.1L196.7 40.4L196.7 39.1L195.6 39.2L195.6 38.4L191.4 37.7L189.2 35.1L186 34.9L185 34.7L184.9 30.5L183.8 28.2L185.6 28.1L185.6 29L188 30.5L190.4 30.8L194.7 28.8L196.5 30L198.6 29L199.6 29.8L199.3 30.9L202.4 30.9L206.1 27.4L208.2 20.9L214.9 12.2L215.7 8.5L218.4 10.4L219.3 12.6Z","BA":"M333.7 137.7L334.3 139.2L338.4 140L339.6 141.8L340.8 140.3L341.6 140.7L341.4 142.1L343.3 142.4L344.1 146.2L346.1 147L346.1 151.2L347.7 152L348.6 155.2L347.4 156.3L347.9 158.9L346.1 159.6L344 159.1L343.8 161L346.3 163.9L346.3 165.9L348 167.2L350.3 167.5L352.4 166.4L345.5 178.4L341.8 181.9L340.1 181.2L336.8 184.6L337.5 188.4L336.5 189.1L337.1 191.6L335.8 199.2L337.8 210.4L334.4 223.3L335.1 228.6L331.7 231.6L330 235.1L324.7 231.5L324.7 229L320.8 225.7L322.1 220.5L324.2 220.6L324.4 219.8L323.5 219.6L324.2 217.5L325.3 217.5L327.6 214.6L327.6 211.7L324.6 209.8L321.4 209.8L320.1 208.4L314 209.2L313.8 206.7L309.5 202.8L306.8 203.6L305.9 202.6L304.2 202.8L298.6 198.9L295.8 198.4L292.8 199.9L289.5 198.4L290.5 195.2L285.3 194.2L280.5 196.7L278 199.3L273.3 201.2L271.7 203L268.2 204.2L269.5 201.4L268.6 200.1L269 196L270 195.3L266.6 192.8L266.6 188.7L267.6 187.8L266.8 186.2L268.7 184.6L266.1 184.9L266 182.9L268.1 181.2L266.2 181.4L266.5 177.7L267.7 176.7L266.8 176.9L265.5 174.8L265.3 172.2L267.5 171L265.6 170.8L266.1 168.3L268.3 168.1L264.5 167.1L263.3 164.5L264.6 163.9L267.1 158.5L270.8 156.4L272.1 154.6L271.8 153.6L273 153.1L274.7 155.7L274.6 158.3L276.4 160.2L279.4 161.3L282.7 158.3L285.3 157.5L287 158.4L291.6 152.3L291.7 150.4L290.4 149.6L289.8 147.5L293.3 144.7L295.3 146.3L298.3 146.1L299.9 148.3L304.5 145.2L309.2 144.5L310.2 142.2L312 141.7L313.6 139.1L316.1 139.1L320.3 143.4L319.4 146.6L320.8 146.9L323.6 145.6L324.5 142.6L325.6 143.2L327.2 142.5L327.9 140.3L330 139.9L329.8 138.7L333.7 137.7Z","CE":"M326.7 80.7L334 84.5L339.9 89.2L341.6 89.4L346.3 95.1L350.2 98.7L352.5 99.2L353.3 100.6L349.5 101.5L344.9 111.1L343.1 113.1L341.9 112.9L340.5 115L340.3 116.1L341.1 116.3L339.6 119.1L340.2 120L338.7 122.1L340.9 125.2L339.2 128.4L335.6 130.7L335.3 129.5L333.5 128.8L333.4 127.5L330.1 125.2L324.5 126.5L321.6 126.1L323.3 120.2L319.8 118.7L318.1 112.7L317.9 103.9L314.8 100.9L316.3 94L316.1 92.6L314.8 92.7L314.9 89.4L313.9 89.1L314.3 87.2L313.1 86L314.8 83.2L314.1 81.5L321.9 80.2L326.7 80.7Z","ES":"M319.9 259.9L317.6 264.5L310.4 262.8L310.4 260.2L308.8 259.2L309 255L309.9 253.6L313.3 253.6L314.3 250.9L315.4 250.5L315.6 248.3L317.8 246.2L318 243.6L316.5 241.8L317.1 241.4L315.2 240.4L315 239.6L318 239.8L316.7 238L317 236.2L315.5 236L316.7 233.3L319.4 233.2L318.2 231.5L318.8 231.2L320.1 231.9L321.8 230.6L323.6 230.9L330 234.9L329.3 246.7L325.5 251L322.8 257.9L319.9 259.9Z","GO":"M229.2 176L227.7 180.1L236.7 184.6L238 180.7L239.2 179.8L240.5 181.5L241.8 180L244.1 182.5L244.3 185L245 183.2L245.7 184.8L248.5 183.4L248.4 185L249.3 184.2L253 186.5L253.4 182.9L255.4 184.8L261.9 181.6L264.8 181.6L265.1 180.1L265.6 181.8L268.1 181.2L266.5 182L266 184.4L266.5 185.3L268.7 184.6L266.8 186.2L267.6 187.8L266.4 189.8L266.6 192.8L270 195.3L269 196L269.1 199.7L267.4 201.3L264.3 198.8L263.7 199.7L264.3 202.4L260.3 202.3L260.1 204.1L261.1 205L260 207.4L261.4 210.5L256.4 212.1L256.5 207.7L255.5 206.8L248 206.8L247.2 212.3L256.6 212.2L255.1 216.7L257.1 218.3L258.3 221.5L257 222.8L254.3 225.6L254.8 226.9L257 227.8L255.9 230L256.8 232.2L253.6 234.1L253.5 235L250.3 236.6L247.4 235L242 235.4L240.9 234.7L238.3 235.8L236.5 238.1L235.1 236.6L232.7 238.1L230.4 237.6L227.9 238.5L225.5 242.7L222.8 244.5L222.6 246.6L219.8 244.5L208.2 239.9L207.1 238.5L202.4 237.8L202.2 237L204.2 235.1L200.9 234.8L200.5 232.4L201.2 231.5L199.4 228.2L199.7 224.7L201.7 220.3L205.4 217.1L205.1 214.5L208.1 212.6L209 210.7L212.6 210L214.8 203.6L216.1 202.3L217.8 201.5L218.5 202.2L220.3 200.9L221.4 194.3L222.7 192.7L222.3 189.2L224.8 185L226.4 178.4L229.2 176Z","MA":"M259.2 141.9L260.4 140.5L260.3 138L261.5 135.9L263.9 135.3L264.7 132.8L263.4 131.1L259.1 132.6L254.7 126.5L253.8 126.5L254.7 125.1L253.3 125.2L252.3 124.1L254.3 122.3L255.9 114.9L254.7 107.4L251.4 106L251 104.8L246.5 103.9L242.7 105.7L251.9 98.1L253.3 98.2L256.3 93L258.7 90.8L260 86.2L261.3 85.4L262.6 83.3L262.6 81.2L263.6 80.8L262.7 79.4L265.1 77.6L265 74.8L266.4 73.9L267.1 70.7L266 70L267.7 69.2L267.7 64.7L269 63.1L269.6 64.8L270.7 62.9L270.5 65.2L271 64L271.3 65.2L272.2 63.8L271.8 66.4L273.1 65L273.8 66.5L274.8 65.3L274.1 67.8L275.8 65.7L275 67.2L275.1 67.9L275.9 67.3L275.4 69.8L275.7 68.5L277.4 67L277.5 67.7L277.7 66L277.8 67.5L279.1 67.4L280.4 66.5L279.6 68.2L280.5 68.1L280.7 69L281.9 68L282.1 69.1L280.8 69.1L280.8 69.9L281.7 69.8L280.5 70.5L282.7 69.8L282.2 71L283.3 70.8L282.6 71.4L283.7 71.8L283.6 73.8L284.6 74.5L284.4 76.5L285.2 77.4L288.2 76.3L287.4 77L288.6 77L288.6 78.1L292.1 74.6L293.3 76.1L295.4 75.8L303 79.5L309.3 79.5L309.6 82L305.6 86.7L302.8 86.8L298.1 94.5L299.4 97L298.4 99.1L299.9 104.2L299.7 105.7L297 108.5L297 111.2L297.5 113.2L299.6 115.4L298.8 118.9L294.1 120.6L291.5 119.2L287.9 119.8L285.4 123.3L283 124.4L281.8 126.1L280.5 125.7L274.3 128.9L271.4 138.2L269.2 141.3L271.2 146.6L269.7 154.6L268.9 153.8L265.6 153.7L264.4 150.3L262.9 149.3L263.8 146.9L261.8 146.1L260.3 142.7L258.9 142.7L259.2 141.9Z","MG":"M286.4 194.3L290.5 195.2L289.5 198.4L292.8 199.9L296.3 198.3L298.6 198.9L304.2 202.8L305.9 202.6L306.7 203.6L309.5 202.8L313.8 206.7L314 209.2L320.1 208.4L321.4 209.8L324.6 209.8L327.6 211.7L327.6 214.6L325.3 217.5L324.2 217.5L323.5 219.6L324.4 219.8L324.2 220.6L322.1 220.5L320.8 225.7L325.2 230.2L324.7 231.5L321.9 230.6L320.1 231.9L318.8 231.2L318.2 231.5L319.4 233.2L316.7 233.3L315.7 234.7L315.5 236.1L317 236.2L316.7 238L318 239.8L314.9 240.2L317.1 241.4L316.5 241.8L318 243.6L317.8 246.2L315.6 248.3L315.4 250.5L314.3 250.9L313.3 253.6L309.9 253.6L309.1 254.8L309.4 258.1L307.8 260.9L306.1 261.3L306.8 261.9L304.1 267.7L305 268.6L296.7 272.6L295.6 271.5L290.5 272.1L277.5 276.4L275 278L271.9 277.2L272.1 278L270.9 278.5L271.9 278.9L271.2 280L265.8 280.5L265.9 279L264.8 278.2L265.2 276.8L262.2 274.6L263.4 272.9L262.2 272.3L263.2 271.6L262.5 269.8L264.3 266.4L262.9 265.1L259.4 265.7L257.2 260.4L258.6 258.4L258.1 256.8L256.7 256L257.3 253.7L255 251.2L253.6 252L251.3 251.5L250.9 252.8L250 251.9L248.8 253L247.5 251.9L247.5 253L241.7 253.3L241.3 256L240.4 253.2L238.2 254.6L237.3 252.6L237.9 251.2L235 250.6L231.6 251L226 249.4L221.1 252.4L220.7 248.4L221.8 247.5L221.4 246.4L222.7 246.5L222.8 244.5L225.5 242.7L227.9 238.5L230.4 237.6L232.7 238.1L235.1 236.6L236.5 238.1L238.3 235.8L240.9 234.7L242 235.4L247.4 235L250.4 236.6L256.8 232.2L255.9 230L257 227.8L254.8 226.9L254.3 225.6L258.3 221.5L257.1 218.3L255.1 216.6L256.6 211.9L261.4 210.5L260 207.4L261.1 205L260.1 204.1L260.2 202.5L264.3 202.4L263.7 199.8L264.3 198.8L266.4 201.1L269.1 200.8L269.4 202.2L268 203.7L268.6 204.4L276.8 199.2L278 199.3L282.9 195.2L286.4 194.3Z","MS":"M193.4 230.9L194.4 231.7L201.1 232L200.9 234.8L204.2 235.1L202.2 237L202.6 238L207.1 238.5L208.2 239.9L219.8 244.5L221.7 246.3L220.6 248.9L220.5 254L218 254.9L215.3 258L215.1 260.9L212.6 262.9L212.8 264.9L211.8 266.5L210.7 266.6L210.6 268.8L206.7 273.7L196 280.9L194.8 284.6L192.4 285.9L191.2 291L189.5 292.1L185.8 289.5L182 291.3L178.6 291L177.2 286.3L177.6 283.4L176.3 280.8L176.7 278L174.4 274.3L170.9 274.2L169.2 272.2L166.9 274.1L164.3 274L160.2 273.9L157.5 272.4L155.7 273L153.7 272L154.6 270.3L154.1 266.6L155.2 264.9L154.5 264.3L155.5 260.9L154.4 260.5L155.1 259.7L154.1 259.4L155.1 258.9L153.9 258.5L153.8 255.8L152.2 253.2L155.1 251.3L152.5 249.2L155.8 241.9L156.7 241.7L156 240.6L158 234L159 234L157.8 233L155.7 227.2L156.5 227.1L156.8 228.8L159 230.7L162.9 229L165.7 224.9L168.7 225L172.6 223.4L181.3 228.2L186.8 226.4L189.3 228.3L191.4 227.9L191.7 226.7L195.2 224L195 228.3L193.3 229.1L192.6 230.5L193.4 230.9Z","MT":"M131.1 184.9L131.8 182.7L133.8 180.7L134 177.9L136.7 175.3L133.5 170.3L133.4 167.9L135.3 165.9L134.8 163.2L131.6 162.5L131.2 163.1L130.2 161.9L119.6 161.8L120.5 156.2L119.1 153.6L120 151L119.4 149.2L120.3 148.3L118.8 144.7L119.9 144.5L120.4 141.2L119.3 140.1L149.8 140L150.6 139.3L149.6 139.2L149.7 137L151 133.5L150.1 130.5L151.8 128.3L152.4 125.6L157.2 134.2L157.6 139.6L161.3 141.2L163 143L162.8 143.9L165.1 144.5L165.7 146.1L228.5 150.4L224.9 158.6L224.8 162.8L223.5 166.5L224.4 167.9L223.7 169.3L224.7 176.1L223.9 178.1L225.9 180.7L224.3 186.3L222.3 189.2L222.7 192.7L221.4 194.3L220.3 200.9L218.5 202.2L217.8 201.5L216.1 202.3L214.8 203.6L212.6 210L209 210.7L208.1 212.6L205.1 214.5L205.6 216.7L203.9 219.1L201.7 220.3L199.9 225.6L199.5 228.8L201.2 231.5L200.4 232.1L192.7 230.9L193.6 228.7L195 228.3L195.2 224L191.7 226.7L191.4 227.9L189 228.3L186.6 226.4L181.3 228.2L171.8 223.4L168.7 225L165.7 224.9L162.9 229L159 230.7L156.8 228.8L156.4 227L154.9 226.2L153.3 226.6L150 223.5L149.2 218.7L150.5 216.9L150.7 214.4L132.9 214.4L132.2 206.5L129.1 202.9L132.2 202.8L131.9 198L129.8 193.7L130.9 191.7L130.1 189.8L127.6 188.7L130.8 186.4L131.1 184.9Z","PA":"M260 59.8L260.2 61.2L261.2 59.9L261.3 61.5L263 60.3L262.7 62.2L263.8 61.5L264 62.2L265 61L264.3 62.2L265 63.1L265.4 62.3L266.2 63.3L267.2 61.3L266.5 64.1L267.4 62.4L267.5 64L268.5 62.7L267.7 69.2L266 70L267.1 70.6L266.6 73.5L265 74.8L265.1 77.6L262.7 79.4L263.6 80.8L262.6 81.2L261.9 84.5L260 86.2L258.7 90.8L256.3 93L253.7 97.8L251.9 98.1L242.7 105.7L246.2 106.2L248.6 108.2L247.1 109.6L247.7 111.7L245.7 114L246.2 116L245 115.7L244 116.7L243.6 118.7L238.2 121.5L238.5 124.5L236.6 127.8L238.9 130.1L238.3 133.9L234.9 140.1L233.1 141.1L230.3 144.9L228.6 150.4L165.7 146.1L165.1 144.5L162.8 143.9L163 143L161.3 141.2L157.6 139.6L157.2 134.2L149.1 120L163.2 90.3L169.2 75.1L172.1 72.7L166.2 74.4L166 72.6L163 71.5L161.8 69.6L159.6 69.6L154.2 66.5L153.6 63.5L152.3 64.7L150.5 63.7L149.6 61.3L147 59.2L146.8 56.9L145.3 55.4L145.1 40.2L146.1 40.8L146.9 39.6L148.8 39.9L148.9 38.4L150.6 36.6L153.7 37.5L153.9 35.9L158.1 35.6L160.4 32.6L161.2 33.2L162.5 32.3L165.3 34L168.7 33L173.2 34.2L173.9 32.1L171.7 29.9L173.2 27.3L175.7 28.6L178.9 28.4L179.5 27.4L183 26.7L184.9 30.5L185.1 34.8L189.2 35.1L191.4 37.7L195.6 38.4L195.6 39.2L196.7 39.1L196.7 40.4L197.7 40.1L197.9 43.2L200.8 45.7L200.2 48.7L202.5 53.9L204.9 55.6L205.3 58.3L206.4 58.3L206.3 61L207.6 61.2L207.3 62.9L210.5 64.7L214.3 63.1L214.5 60.3L219 53.6L224.3 50.6L226.5 46.5L229.2 45.4L230.3 46.8L230.1 49.1L233.8 48.8L235.7 51.7L240.9 54.7L246 55L245.4 57.4L249.9 59.5L250.8 58L251.2 59.3L251.8 57.9L252.2 58.8L252.8 57.8L253.5 59.4L254.3 58.5L254.8 60.1L255.3 58.3L255.4 59L256.6 58.4L257.2 59.5L258 59.1L257.9 60.2L258.5 59.1L258.9 60.5L260 59.8Z","PB":"M353.5 112.5L354.2 113.7L352.1 115.5L351 119.3L353 119.1L353.4 120.4L357.3 119.5L358.4 122L360.4 120.4L359.9 119.2L361.1 118.2L360.2 116.6L361.5 115.1L362.4 115L362.9 116.5L364.5 116.2L365.5 117.1L368.6 116.6L373.3 117.8L375.2 117L376.9 123.6L376.6 127.6L372.2 126L370.1 126.7L369.8 128.7L365.3 130.2L361.2 130.3L361 131.3L359.4 131.6L359.2 133.3L356.1 135.1L354.2 133.4L353.7 131.6L352.3 131.6L354.2 129.9L353.8 128.4L355.7 127.1L355.4 126L352.5 125L348.5 128.8L343.4 130.5L343 129.1L340.4 129.7L339.2 128.3L340.9 124.8L338.7 122.1L340.2 120L339.6 119.1L341.1 116.3L340.6 115.7L345 117.4L348.4 115.1L348.5 114.1L353.5 112.5Z","PE":"M354 125.2L355.8 126.9L354 128L354.3 129.7L352.3 131.9L353.7 131.6L354.1 133.8L355.7 135.1L359.2 133.3L359.4 131.6L361 131.3L361.2 130.3L366.2 130L370 128.6L370.2 126.6L374.2 126.1L376.8 128.4L374.9 137.7L373.4 141.2L370.4 140.2L367.7 141.2L366.3 140.6L364.1 141.6L362.7 143.1L363.1 143.8L359.5 145.5L356.9 144.7L356.1 145.9L354.7 144.4L353.4 144.5L351 141.7L349.5 142.2L348.7 141.1L347.7 141L346.3 143.5L343.8 145.3L343.3 142.4L341.1 141.7L341.5 140.6L340.7 140.3L339.6 141.8L338.4 140L334.3 139.2L332.8 137.4L329.8 138.7L329.7 140.1L327.9 140.3L326.9 142.7L324.5 142.6L323.6 145.6L320.8 146.9L319.4 146.6L320.4 143.6L319 142.9L318 140.4L317 140.5L316.1 139.1L313.8 139.1L321.2 133.5L321.7 130.8L320.4 129.7L320 126.9L321.6 126.1L324.5 126.5L330.1 125.2L333 127.1L335.6 130.7L339.2 128.3L340.4 129.7L343 129.1L343.4 130.5L348.5 128.8L350.9 125.8L354 125.2Z","PI":"M310.1 80.4L314.8 82.4L313.1 86L314.3 87.2L313.9 89.1L314.9 89.4L314.8 92.7L316.1 92.6L316.3 94L314.8 100.9L317.9 103.9L318.1 112.7L319.8 118.7L323.3 120.2L321.6 126.1L320 126.9L320.4 129.7L321.7 130.8L321.2 133.5L313.6 139.1L312 141.7L310.2 142.2L309.2 144.5L304.5 145.2L300.2 148.2L298.3 146.1L295.3 146.3L293.3 144.7L289.8 147.5L290.4 149.6L291.7 150.4L291.6 152.3L289.2 156.2L288.2 156L287.6 157.9L286.7 158.4L285.1 157.5L282.7 158.3L279.4 161.3L277.2 160.4L274.6 158.3L274.7 155.7L273.1 153.1L271.1 154.7L269.6 154.5L271.2 146.6L270 145L269.5 140.3L271.4 138.2L274.1 129.3L275.5 127.9L279.1 127L280.5 125.7L281.8 126.1L283 124.4L285.4 123.3L287.9 119.8L291.5 119.2L294.1 120.6L298.8 118.9L299.6 115.4L297.5 113.2L297 111.2L297 108.5L299.7 105.7L299.9 104.2L298.4 99.1L299.4 97L298.1 94.5L302.8 86.8L305.6 86.7L309.3 82.6L309.1 80.1L310.1 80.4Z","PR":"M210.8 276.8L215.7 278.4L218.5 278.1L222.1 279.4L223.7 281.1L224.2 280.4L230.8 280.4L231.5 281.9L233.8 283.1L234.8 285.7L234.4 289.9L238.4 294.8L237.3 298L244.1 298L245.1 298.7L244.5 302.1L246 301.1L246.7 302L247.5 301.1L248.1 303.3L249.7 303.6L245.9 307.5L244.2 311.1L238.6 311.3L235 313.7L232 311.6L229 311.9L227.4 312.6L225.2 311.3L223.6 313.8L219.1 314.2L218.2 315.5L218.9 317.4L217.1 318.4L216.2 317.1L212.7 317.3L209.7 315.7L204.4 314.7L201 315.2L199.1 313.7L196.5 314.2L193.8 311L193.3 307.5L191.3 307.5L191.3 306.3L188.5 307.3L188.1 308.3L186.5 307.2L189.7 295.1L188.9 292.7L191.2 291L192.4 285.9L194.8 284.6L196 280.9L202.1 277.1L209.3 278.2L210.8 276.8Z","RJ":"M283.4 284.3L281.3 285.1L279.8 283.7L280.8 281.2L285.7 279.8L286.8 278.2L284.9 277.2L282.4 277.6L280.7 275.3L290.5 272.1L295.6 271.5L296.7 272.6L304.7 268.8L304.1 267.7L306.8 261.9L306.1 261.3L307.8 260.9L308.8 259.2L310.4 260.2L310.4 262.8L317.2 264L317.1 265.7L316.5 266.9L317.4 271.5L309.9 274.9L307.6 277.5L307.8 278.7L308.9 279.1L307.3 280.4L307.5 281.4L297.5 281.3L296.7 280.8L297.7 278.9L297.2 278.2L295.2 279.4L296.5 281.1L292.7 282.2L291.1 282L292.5 281.9L290.1 280.5L286.6 282L284.4 280.8L284.2 281.7L281.7 282.3L281.5 283.8L282.2 283.3L282.1 284.4L282.9 283.7L283.4 284.3Z","RN":"M354.2 101.6L356 101.4L358.7 103.2L365.9 102.7L369.1 103.4L370.9 104.4L372.4 107L375.2 117.1L373.3 117.8L368.6 116.6L365.5 117.1L364.5 116.2L362.9 116.5L362.3 115L360.5 115.8L361.1 118.5L360.4 118.1L360.4 120.4L358.4 122L357.3 119.5L353.4 120.4L353 119.1L351 119.3L352.1 115.5L354.2 113.7L353.5 112.5L348.5 114.1L348.4 115.1L345 117.4L341.4 116.2L341.7 115.5L340.5 115.7L341.8 113L343.1 113.1L344.9 111.1L349.5 101.5L353.3 100.6L354.2 101.6Z","RO":"M72.4 150.8L69.1 150.2L72.1 148.3L72.9 146.1L77.2 146.2L78.8 147.9L80.3 146.3L82.3 146.7L82.1 145.3L84.1 144.6L85.5 146.4L88.2 141.9L94.6 141.7L94.8 139.3L96.8 137.8L96.6 135.4L98.2 135.4L99.7 131.8L107.3 132L110.2 135.9L111.8 136L112 138.1L113.5 138L114.1 140.1L115.4 140.9L116.5 140.7L116.9 139.4L118.9 139.3L120.4 141.2L119.9 144.5L118.8 144.7L120.3 148.3L119.4 149.2L120 151L119.1 153.6L120.5 156.2L119.6 161.8L130.2 161.9L131.2 163.1L134.7 163.1L135.3 165.9L133.4 167.9L133.5 170.3L136.7 175.3L134 177.9L133.8 180.7L131.8 182.7L130.8 186.4L127.7 188.8L124.8 186.7L119.9 187.2L116.6 187.2L113.7 183L112 183.4L109 181.5L107.8 182L104.2 178L102.1 178.5L98.2 176.2L96.6 177.2L93.2 176.9L91.1 175.4L91.1 174.1L89.2 173.7L89.3 172.8L88.7 173.5L88 172L86.1 171.9L85.7 169.1L83.9 169L84.4 167.1L83.5 167L83 164.5L84 161.9L82.3 156.8L83.7 154.2L83 149.1L82.2 148.7L81.1 150.5L79 149.4L72.4 150.8Z","RR":"M135.3 21.2L134.6 25.8L135.5 28.9L137.2 29.8L136.9 34L137.8 33.9L137.5 35L139 35.3L141.5 38.5L145.2 39.8L145.1 49.8L134.2 49.8L130.7 57.5L131.6 59.7L129.9 60.1L129.4 61.2L127.3 61L125.7 58L124.1 57.4L120.5 59L118.9 65.3L120.3 68.2L118.8 66.7L116.3 66.4L115.1 63.8L110.4 60.1L112.5 58.9L113.5 55.8L110.3 48.1L110.8 41.7L107.5 36.5L108.4 33L102.2 30.6L101.8 28.2L98.8 28.8L95.5 27.6L96 24.4L93.8 21.5L94.3 17L88.2 10.8L88.6 9.8L90.3 11.5L94.5 11.4L96.4 14L97.3 13.2L99.1 13.6L99.2 12.5L100.8 14.2L101.5 12.9L103.7 13.1L103.5 14.3L105.7 16.5L107.2 15.3L108.1 15.9L108.1 12.3L109.9 12.5L111.1 10.8L113.9 11.9L115.4 10.9L116 11.6L117.8 10L119.6 10.1L120 8.6L122.2 8L121.8 7.3L125 7.5L125.8 5.6L128.9 3.4L127.6 0.5L130.4 0.9L132.6 0L134.6 1.9L134.2 5.8L133 7.6L137.6 8.9L137.1 10.7L139.2 13.2L135.8 16.8L136.4 19.1L135.3 21.2Z","RS":"M211 366.8L210.3 366.7L210.8 367.8L209 369.5L210.8 371.3L210.5 372.6L208.5 374.6L205.7 381.7L198 388.5L196.7 387.8L197.7 385.9L197.6 382.7L198.8 381.5L199.4 382L200.6 378.9L201.2 379.3L202 378.3L202.8 379.9L204.2 379.7L205.7 376.9L204.8 374.3L205.5 372.4L203.8 373.7L204.5 374.9L202.3 375.8L201.1 377.6L198.1 376.9L195.6 374.8L194.7 371.8L192.1 370L191.4 370.4L186.6 365.6L184.2 365.5L182.5 363.7L182 364.4L180.3 363.7L177.1 359.4L172.9 361.9L172.8 358.9L165.2 352.1L162.6 352L161.3 354L158.3 354L157.2 353L160.1 351.1L160.5 349.4L163.7 347.5L167.3 342.3L169 341.9L170.1 339.2L173 337.2L174.2 334.8L176 335.3L175.2 333.6L181 329.9L183.2 329L184.4 326.5L185.7 327L186.6 325.8L189.6 325.7L190.4 323.9L191.3 324.3L192.6 322.8L197.1 323.3L198.3 322.1L198.9 323.4L201.6 322L201.9 323.4L203.3 322.9L204.7 324.1L207.3 323.4L208.5 324.4L209.1 323.8L209.3 324.5L211.3 324.5L212.5 326.4L214.5 326L216.4 326.8L221.8 330.9L222.3 332.6L225.5 335.5L232.9 335.8L233.6 337.4L231.3 338.4L231 342.3L229.1 343.6L230.3 344.7L229.6 343.7L231 343.1L233.5 344.4L230.7 348.4L227.5 356.1L223.3 362.2L210.7 372.6L211.3 370.3L210.5 369.4L212.9 369.7L213.5 369.1L212.7 369L214.9 368.6L216.3 366.7L216.9 367.3L216.9 365.8L218.6 365.8L219.4 361.7L221.3 361.5L221.4 360L224 358.4L223.7 354.7L224.7 354.4L224.4 355.5L225.2 355.9L224.9 353L224.2 354.1L221.8 354.4L221.8 355.5L220.5 355L220.8 353.8L218.7 353L218.2 351.1L218.2 354.1L220.2 354.9L219.7 355.8L218.7 355.5L218.2 358.6L217.3 357.6L217.5 359.8L216.3 360.2L216.8 362L215.2 362.4L215.1 363.7L212.1 364.2L211 366.8Z","SC":"M194.9 316.9L195.7 313.8L199.1 313.7L201 315.2L204.4 314.7L209.7 315.7L212.7 317.3L216.2 317.1L217.2 318.4L218.9 317.4L218.7 314.5L220.3 313.6L223.6 313.8L225.2 311.3L227.4 312.6L228.3 311.6L231.3 311.4L235 313.7L238.6 311.3L243.8 310.9L245.2 313.5L243.3 318.2L244.3 319.1L244.1 322.5L245.4 322.7L244 323.7L244.9 324.6L243.7 326.1L244.5 327.2L243.7 327.6L244 331.4L242 337.3L237.2 340.2L233.5 344.4L231 343.1L229.6 343.7L230.3 344.7L229.2 343.2L231 342.4L231.3 338.4L233.6 337.4L232.9 335.8L229.4 335.5L229.2 336.2L224.7 335.1L220.3 329.6L215 326.1L212.5 326.4L211.9 325L209.9 324L207.8 324.3L207.2 323.4L204.7 324.1L203.3 322.9L201.9 323.4L201.6 322L198.9 323.4L198.3 322.1L197.1 323.3L193.9 323L195.4 320.7L194.9 316.9ZM246 325.1L245.3 329.1L244.4 329.6L244.5 328.7L244.6 325.8L246 325.1Z","SE":"M346.4 147.4L355.8 151.8L356.5 153.4L359.3 154.6L359.9 156.2L361.5 157L356.9 159.6L352.5 166.4L349.2 167.6L347.4 166.5L346.3 165.9L346.3 163.9L343.7 160.6L344 159.1L346.1 159.6L347.9 158.9L347.4 156.3L348.6 155.2L347.7 152L346.1 151.2L345.7 147.8L346.4 147.4Z","SP":"M267.8 290L267.4 291.3L265.4 291.1L260.3 294L259.5 295.5L251.7 300.8L249 304.4L249.7 303.6L248.1 303.3L247.5 301.1L246.7 302L246 301.1L244.5 302.1L245.1 298.7L244.3 298.1L237.3 298L238.4 294.8L234.4 289.9L234.8 285.7L233.8 283.1L231.5 281.9L230.8 280.4L224.2 280.4L223.7 281.1L222.1 279.4L218.5 278.1L215.7 278.4L210.5 276.6L209.3 278.2L205.9 277.1L200.8 277.7L206.7 273.7L210.6 268.8L210.7 266.6L211.8 266.5L212.8 264.9L212.6 262.9L215.1 260.9L215.3 258L217.5 255.4L220.4 254.1L221.4 251.9L225.1 249.7L237.9 251.2L237.3 252.6L238 254.4L240.4 253.2L241.3 256L241.7 253.3L247.5 253L247.5 251.9L249.7 252.8L250 251.9L250.9 252.8L251.3 251.5L253.6 252L255 251.2L257.1 253.2L256.7 256L258.6 258L257.2 260.4L259.4 265.7L262.9 265.1L264.3 266.4L262.5 269.8L263.2 271.6L262.2 272.3L263.4 272.9L262.2 274.6L265.2 276.8L265.4 278.1L264.5 278.4L265.9 279L265.8 280.5L271.2 280L271.9 278.9L270.9 278.5L272.1 278L271.9 277.2L275 278L280.6 275.5L282.4 277.6L284.9 277.2L286.8 278.2L285.7 279.8L280.8 281.2L279.8 283.7L281.4 285.1L279.6 284.7L278 286.6L274.9 287.6L274.9 289.6L270.1 289L267.8 290Z","TO":"M259.2 141.9L258.9 142.7L260.3 142.7L261.8 146.1L263.8 146.9L262.9 149.3L264.4 150.3L265.6 153.7L271.1 154.7L272 153.7L270.8 156.4L267.1 158.5L266.4 161L263.2 164.9L264.5 167.1L268.3 168.1L266.1 168.3L265.6 170.8L267.5 171L265.3 172.2L265.5 174.8L266.8 176.9L267.7 176.7L266.5 177.7L266.2 181.4L268 181.1L265.6 181.8L265.1 180.1L264.8 181.6L261.9 181.6L255.4 184.8L253.4 182.9L253 186.5L249.3 184.2L248.4 185L248.5 183.4L245.7 184.8L245 183.2L244.3 185L244.4 183.1L241.8 180L240.5 181.5L239.2 179.8L238 180.7L236.7 184.6L227.7 180.1L229.1 176.2L227.2 177.3L225.8 180.5L224.7 180.1L223.9 178.1L224.7 176.1L223.7 169.3L224.4 167.9L223.5 166.5L224.8 162.8L224.9 158.6L230.3 144.9L237.6 135.9L238.9 130.1L236.6 127.6L238.5 124.5L238.2 121.5L243.6 118.7L244 116.7L245 115.7L246.2 116L245.7 114L247.7 111.7L247.1 109.6L248.6 108.2L246.2 106.2L242.7 105.7L246.5 103.9L251 104.8L251.4 106L254.7 107.4L255.9 114.9L254.3 122.3L252.3 124.1L253.3 125.2L254.7 125.1L253.8 126.5L254.7 126.5L259.1 132.6L263.4 131.1L264.7 132.8L263.9 135.3L261.5 135.9L260.3 138L260.4 140.5L259.2 141.9Z","DF":"M256.6 212.1L247.2 212.3L248 206.8L255.5 206.8L256.4 207.7L255.9 211.6L256.6 212.1Z"},"n":{"AC":"Acre","AL":"Alagoas","AM":"Amazonas","AP":"Amapá","BA":"Bahia","CE":"Ceará","ES":"Espírito Santo","GO":"Goiás","MA":"Maranhão","MG":"Minas Gerais","MS":"Mato Grosso do Sul","MT":"Mato Grosso","PA":"Pará","PB":"Paraíba","PE":"Pernambuco","PI":"Piauí","PR":"Paraná","RJ":"Rio de Janeiro","RN":"Rio Grande do Norte","RO":"Rondônia","RR":"Roraima","RS":"Rio Grande do Sul","SC":"Santa Catarina","SE":"Sergipe","SP":"São Paulo","TO":"Tocantins","DF":"Distrito Federal"},"c":{"AC":[34.0,145.1],"AL":[359.3,147.2],"AM":[89.3,94.1],"AP":[211.8,38.2],"BA":[306.2,176.7],"CE":[330.5,103.1],"ES":[321.3,247.3],"GO":[228.2,216.2],"MA":[276.0,102.9],"MG":[281.9,238.2],"MS":[184.1,254.8],"MT":[173.9,181.4],"PA":[201.1,100.1],"PB":[357.4,123.4],"PE":[354.1,135.4],"PI":[298.3,126.0],"PR":[215.2,297.7],"RJ":[303.2,272.5],"RN":[358.9,110.6],"RO":[107.2,161.1],"RR":[121.1,31.7],"RS":[198.8,348.2],"SC":[229.0,323.6],"SE":[351.5,157.8],"SP":[242.9,274.0],"TO":[246.6,153.5],"DF":[251.8,209.5]}};
function mapaUF(ufs) {
  const val = Object.fromEntries(ufs), max = ufs.length ? ufs[0][1] : 1;
  const pos = Object.fromEntries(ufs.map(([u], i) => [u, i + 1]));
  const ps = Object.entries(BR_MAPA.p).map(([u, d]) => {
    const v = val[u] || 0, r = pos[u] || 99, top = r <= 5;
    return `<path d="${d}" data-uf="${u}" class="${top ? "top" : ""}"><title>${esc(BR_MAPA.n[u])}: ${v ? brlCurto(v) : "sem compras"}</title></path>`;
  }).join("");
  const sig = ufs.slice(0, 5).filter(([u]) => BR_MAPA.c[u]).map(([u]) => `<text x="${BR_MAPA.c[u][0]}" y="${BR_MAPA.c[u][1]}" class="${["RJ","ES","SE","AL","DF","RN","PB","PE"].includes(u) ? "peq" : ""}">${u}</text>`).join("");
  return `<div class="g-mapa"><svg viewBox="0 0 ${BR_MAPA.w} ${BR_MAPA.h}" role="img" aria-label="Mapa do Brasil com o valor comprado por estado">${ps}<g class="g-sig" aria-hidden="true">${sig}</g></svg>
    <div class="g-leg"><i></i><span>Os 5 estados que mais compraram</span></div>
    <div class="g-info" aria-live="polite">Passe o mouse ou toque num estado</div></div>`;
}
function mapaUFLigar(raiz, ufs) {
  const val = Object.fromEntries(ufs), pos = Object.fromEntries(ufs.map(([u], i) => [u, i + 1]));
  const info = raiz.querySelector(".g-info"); if (!info) return;
  const mostra = (el) => {
    raiz.querySelectorAll(".g-mapa path.on").forEach((x) => x.classList.remove("on"));
    if (!el) { info.textContent = "Passe o mouse ou toque num estado"; return; }
    el.classList.add("on"); const u = el.dataset.uf, v = val[u] || 0;
    info.innerHTML = `<b>${esc(BR_MAPA.n[u])}</b> · ${v ? brlCurto(v) + ` · ${pos[u]}º lugar` : "sem compras"}`;
  };
  raiz.querySelectorAll(".g-mapa path").forEach((el) => { el.addEventListener("mouseenter", () => mostra(el)); el.addEventListener("click", () => mostra(el)); });
  raiz.querySelector(".g-mapa svg").addEventListener("mouseleave", () => mostra(null));
}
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
      <section class="secao g-uf"><h3>Estados que mais compraram</h3><div class="g-uf-in">${mapaUF(d.ufs)}<div class="g-barras">${d.ufs.slice(0, 10).map(([u, v]) => lin(BR_MAPA.n[u] || u, v, maxU)).join("")}</div></div></section>
      <div>
        <section class="secao g-org"><h3>Órgãos que mais compraram</h3><div class="g-barras">${d.orgaos.map((o) => lin(new RegExp("\\b" + o.uf + "$").test(o.nome) ? o.nome : o.nome + " · " + o.uf, o.valor, maxO)).join("")}</div></section>
      </div>
      <section class="secao"><h3>Preço pago por modelo</h3><div class="tw"><table><thead><tr><th style="text-align:left">Descrição</th><th>Un.</th><th>Compras</th><th>Preço mais comum</th><th>Faixa de preço</th><th>Total</th></tr></thead><tbody>
        ${d.itens.map((i) => `<tr><td class="d">${esc(i.descricao)}<button type="button" class="copiar" data-t="${esc(i.descricao)}">📋 Copiar</button></td><td>${esc(i.unidade)}</td><td>${i.compras}</td><td><b>${brl(i.mediana)}</b></td><td>${brl(i.min)} a ${brl(i.max)}</td><td>${brlCurto(i.valor)}</td></tr>`).join("")}
      </tbody></table></div><p class="g-nota" style="margin:0">Faixa de preço: deixa de fora os 10% mais baratos e os 10% mais caros, que costumam ser erro de digitação.</p></section>
      ${d.aviso ? `<div class="aviso">${esc(d.aviso)}</div>` : ""}
      ${d.cortado ? `<div class="aviso">Este produto tem compras demais: somei as 15 mil mais recentes.</div>` : ""}
      <p class="g-nota">Fonte: Dados Abertos do Compras.gov.br (pesquisa de preços). Inclui atas de registro de preços, que nem sempre são compradas inteiras. Órgãos que não usam o Compras.gov.br podem ficar de fora.</p>`;
    mapaUFLigar(res, d.ufs);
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
function fimDisputa(LIC) {  // MiraRobô: um cartão por certame com os itens que acabaram de encerrar (parabéns com confetes, ou "não foi dessa vez")
  if (document.querySelector(".fim-cx")) return;  // já tem um cartão aberto: o próximo espera
  for (const l of LIC) {
    const novos = l.itens.filter((i) => { if (!i.disp || !dispAcabou(i.disp)) return false; try { return !localStorage.getItem("siga_fim_" + l.id + "_" + i.n); } catch (e) { return false; } });
    if (!novos.length) continue;
    try { novos.forEach((i) => localStorage.setItem("siga_fim_" + l.id + "_" + i.n, "1")); } catch (e) { return; }
    const ganhos = novos.filter((i) => i.disp.ganhando), perdidos = novos.filter((i) => !i.disp.ganhando), ganhou = ganhos.length > 0;
    const linha = (i) => `<li>Item ${esc(i.n)}${i.descricao ? " – " + esc(i.descricao) : ""} · <b>${brl4(i.disp.melhor)}</b></li>`;
    const cx = document.createElement("div");
    cx.className = "fim-cx";
    cx.innerHTML = `<div class="fim-card ${ganhou ? "ok" : "no"}" role="dialog" aria-label="Resultado da disputa">
      <button type="button" class="fim-x" title="Fechar" aria-label="Fechar">×</button>
      <div class="fim-em">${ganhou ? "🏆" : "😕"}</div>
      <h3>${ganhou ? (ganhos.length > 1 ? `Parabéns, você ganhou ${ganhos.length} itens!!!` : "Parabéns, você ganhou!!!") : "Ah!!! Não foi dessa vez…"}</h3>
      <p class="fim-q">${esc(l.titulo)}</p>
      ${ganhou ? `<p class="fim-t">${ganhos.length > 1 ? "Seus lances vencedores" : "Seu lance vencedor"}:</p><ul class="fim-l">${ganhos.map(linha).join("")}</ul>`
        : `<p class="fim-t">${perdidos.length > 1 ? "Lances vencedores" : "Lance vencedor"}:</p><ul class="fim-l">${perdidos.map(linha).join("")}</ul>`}
      ${ganhou && perdidos.length ? `<p class="fim-d">Não ganhou ${perdidos.length > 1 ? "os itens" : "o item"} ${perdidos.map((i) => esc(i.n)).join(", ")}.</p>` : ""}
      <p class="fim-d">${ganhou ? "Agora é com o órgão: acompanhe a análise da proposta e dos documentos." : "Bora para a próxima! 💪"}</p>
      ${ganhou ? `<button type="button" class="fim-som">${somLigado() ? "🔇 Desligar o som" : "🔊 Ligar o som"}</button>` : ""}
      <div class="fim-bar"><i></i></div></div>`;
    document.body.append(cx);
    const fechar = () => cx.remove();
    const tempo = setTimeout(fechar, 15000);  // fecha sozinha em 15 segundos (a barrinha mostra o tempo)
    cx.addEventListener("click", (e) => {
      const s = e.target.closest(".fim-som");
      if (s) { const on = !somLigado(); try { localStorage.setItem("nm-som", on ? "1" : "0"); } catch (er) {} s.textContent = on ? "🔇 Desligar o som" : "🔊 Ligar o som"; if (on) somConfete(); else if (SOM_CF) SOM_CF.pause(); return; }
      if (e.target === cx || e.target.closest(".fim-x")) { clearTimeout(tempo); fechar(); }
    });
    if (ganhou) { confetes(); if (somLigado()) somConfete(); }
    return;  // um cartão por vez
  }
}
function somLigado() { try { return localStorage.getItem("nm-som") !== "0"; } catch (e) { return true; } }
let SOM_CF = null;
function somConfete() {  // estouro de confete (arquivo curto, guardado no navegador depois da primeira vez)
  try { SOM_CF = SOM_CF || new Audio("/sons/confete.mp3"); SOM_CF.volume = 0.9; SOM_CF.currentTime = 0; const p = SOM_CF.play(); if (p) p.catch(() => {}); } catch (e) {}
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
// posição na disputa: só a que a extensão leu da tela há pouco (ou a última, se a disputa acabou); posição velha não aparece
// fim do "Período para envio de lances" lido na tela ("14/12/2026 08:00:00 até 14:00:00" ou "... até 15/12/2026 14:00:00")
function fimPeriodo(p) {
  const m = String(p || "").match(/(\d{2})\/(\d{2})\/(\d{4})[^]*?at[ée]\s*(?:(\d{2})\/(\d{2})\/(\d{4})\s*)?(\d{1,2}):(\d{2})/i);
  if (!m) return 0;
  const [dd, mm, aa] = m[4] ? [m[4], m[5], m[6]] : [m[1], m[2], m[3]];
  return new Date(+aa, +mm - 1, +dd, +m[7], +m[8]).getTime() || 0;
}
// relógio "⏱ Termina em": qualquer elemento com data-rel (Mensagens e MiraRobô)
function relogios() {
  document.querySelectorAll("[data-rel]").forEach((e) => {
    const falta = +e.dataset.rel - Date.now(), dias = Math.floor(falta / 86400000);
    const hh = (ms) => { const s = Math.max(0, Math.floor(ms / 1000)); return [s / 3600, (s % 3600) / 60, s % 60].map((v) => String(Math.floor(v)).padStart(2, "0")).join(":"); };
    e.textContent = falta <= 0 ? "⏱ Encerrada" : dias >= 1 ? `⏱ Termina em ${dias} dia${dias > 1 ? "s" : ""}` : "⏱ Termina em " + hh(falta);
    e.classList.toggle("urg", falta > 0 && falta < 5 * 60000); e.classList.toggle("fim", falta <= 0);
  });
}
setInterval(relogios, 1000);
// celular/tablet: a extensão do Chrome não roda neles (Mensagens e MiraRobô são no computador)
const NO_CELULAR = /Android|iPhone|iPad|iPod|Mobile/i.test(navigator.userAgent);
const avisoCelular = (oque) => `<section class="secao"><h3>💻 ${oque} funciona somente no computador</h3><p class="txt">${oque} usa a extensão do NaMiraPregão, que só roda no <b>Google Chrome do computador</b>. No celular não dá para instalar extensões.</p><p class="txt">Abra o NaMiraPregão no computador, com o Chrome e a sala de disputa do Compras.gov.br abertos.</p></section>`;
const posOk = (d) => !!(d && d.pos && d.posQ && (Date.now() - d.posQ < 180000 || dispAcabou(d)));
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
  const NOMES_UASG = {};
  async function carregar() {
    const r = await pedirExtensao({pedido: "dados"});
    if (!r) {
      if (NO_CELULAR) { alvo.innerHTML = topo + avisoCelular("A página Mensagens"); return false; }
      alvo.innerHTML = topo + `<section class="secao"><h3>Instale a extensão do NaMiraPregão</h3>
        <p class="txt">As mensagens do pregoeiro são lidas no seu navegador, enquanto a licitação está aberta no Compras.gov.br. Para isso, instale a extensão <b>NaMiraPregão</b> no Chrome e abra esta página de novo.</p><p class="txt">É <b>uma extensão só</b> para as Mensagens do pregoeiro e o MiraRobô: se já instalou para o robô, não precisa instalar de novo. <a href="/tutorial">Ver como instalar →</a></p></section>`;
      return false;
    }
    LIC = Object.values(r.compras || {}).map((c) => {
      const i = c.info || {}, msgs = Object.values(c.msgs || {}).sort((a, b) => (a.quando < b.quando ? 1 : -1));
      const prazos = msgs.filter((m) => m.paraMim && prazoDe(m) > Date.now()).map((m) => ({fim: prazoDe(m), item: m.item}));
      const cid = String(c.id || ""), porId = /^\d{17}$/.test(cid) ? `${MOD_CN[+cid.slice(6, 8)] || "Compra"} ${+cid.slice(8, 13)}/${cid.slice(13)}` : "Compra " + cid;
      return {id: c.id, chave: String(i.chaveCompraPncp || ""), novas: c.novas || 0, titulo: i.numero ? `${MOD_CN[i.modalidade] || "Compra"} ${i.numero}/${i.ano}` : porId,
        fimPer: fimPeriodo((c.cab || {}).periodo), orgao: (c.cab && c.cab.uasg) || "UASG " + (i.numeroUasg || String(c.id).slice(0, 6)) + (i.nomeUasg ? " - " + i.nomeUasg : ""), objeto: i.objeto || i.objetoCompra || "",
        itens: (c.itens || []).map((it) => { const disp = (c.disputa || {})[String(it.n)] || null;
          // disputa encerrada: vale a classificação oficial do Compras.gov.br (muda depois do fim, com desempate e recusas)
          const fimP = fimPeriodo((c.cab || {}).periodo), acabou = disp && (dispAcabou(disp) || (disp.fim && Date.now() > new Date(disp.fim).getTime()) || (fimP && Date.now() > fimP));
          if (acabou && it.pos) return Object.assign({}, it, {disp, posHora: ""});
          return Object.assign({}, it, {disp}, disp ? {pos: disp.pos || null, posHora: disp.pos && disp.posQ && !posOk(disp) ? new Date(disp.posQ).toLocaleTimeString("pt-BR").slice(0, 5) : ""} : {}); }), meus: (c.meusItens || []).map(String), msgs, prazo: prazos.sort((a, b) => a.fim - b.fim)[0] || null};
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
      l.participa = l.meus.length > 0 || l.itens.some((i) => i.participo) || !!((r.compras || {})[l.id] || {}).minhaPart;
      // convocado pelo pregoeiro (enviar anexos/proposta): vale mais que a posição da disputa
      const conv = new Set(l.msgs.filter((m) => m.paraMim && /convocad/i.test(m.texto) && m.item).map((m) => String(m.item)));
      l.itens.forEach((i) => { i.convocado = conv.has(String(i.n)); });
    }
    // sem o nome do órgão: busca pelo código da UASG (Dados Abertos do Compras.gov.br)
    await Promise.all(LIC.filter((l) => /^UASG \d{6}$/.test(l.orgao)).map(async (l) => {
      const cod = l.orgao.slice(5);
      if (NOMES_UASG[cod] === undefined) { try { NOMES_UASG[cod] = (await (await fetch("/api/uasg?c=" + cod)).json()).nome || ""; } catch (e) { NOMES_UASG[cod] = ""; } }
      if (NOMES_UASG[cod]) l.orgao += " - " + NOMES_UASG[cod];
    }));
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
    if (!LIC.length) {
      alvo.innerHTML = topo + `<section class="secao"><h3>Nenhuma disputa sua por aqui ainda</h3>
        <p class="txt">Aparecem aqui as licitações em que você está participando. Entre logada no Compras.gov.br e abra a disputa: a extensão reconhece a sua proposta e ela aparece aqui sozinha.</p>
        ${VISITADAS ? `<p class="txt" style="margin-top:10px"><button type="button" class="mg-vt" data-vv="1">Ver as ${VISITADAS} que você só abriu para olhar</button></p>` : ""}</section>`;
      return;
    }
    const urg = LIC.filter((l) => l.prazo).sort((a, b) => a.prazo.fim - b.prazo.fim)[0];
    const l = LIC.find((x) => x.id === sel);
    // desclassificação de verdade (o aviso "sob pena de não aceitação" da convocação não conta)
    const ehDesc = (m) => { const t = semAc(m.texto).replace(/sob pena de[^.;]*/g, ""); return /desclassific|inabilit|recusad|rejeitad/.test(t) || (!/convocad/.test(t) && /nao aceit|nao atende/.test(t)); };
    const ehConv = (m) => /convocad/.test(semAc(m.texto));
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
          ${x.itens.some((i) => i.pos && !(i.disp && dispAcabou(i.disp))) ? `<span class="pos-m">${x.itens.filter((i) => i.pos && !(i.disp && dispAcabou(i.disp))).map((i) => (i.pos === 1 ? "🥇" : i.pos === 2 ? "🥈" : i.pos === 3 ? "🥉" : "") + " " + i.pos + "º no item " + i.n + (i.posHora ? " (às " + i.posHora + ")" : "")).join(" · ")}</span>` : ""}
          <span class="ult">${x.msgs[0] ? esc(remetente(x.msgs[0])) + ": " + esc(x.msgs[0].texto) : "Sem mensagens ainda"}</span>
          <span class="qd">${esc(x.msgs[0] ? x.msgs[0].quando.slice(0, 10).split("-").reverse().join("/") + " " + x.msgs[0].quando.slice(11, 16) : "")}</span></button>`).join("")}
          ${VISITADAS ? `<button type="button" class="mg-vt" data-vv="1">${verVisitadas ? "Mostrar só as que participo" : `Ver também as ${VISITADAS} só visitadas`}</button>` : ""}</div>
        <section class="mg-chat"><div class="mg-cab"><h3>${esc(l.titulo)}</h3><span>${esc(l.orgao)}${l.objeto ? " · " + esc(l.objeto) : ""}</span>${((fins) => fins.length ? `<b class="mg-rel" data-rel="${Math.min(...fins)}"></b>` : "")(l.itens.map((i) => i.disp && i.disp.fim ? new Date(i.disp.fim).getTime() : 0).filter(Boolean).concat(l.fimPer ? [l.fimPer] : []).slice(0, 1))}
          <a href="https://cnetmobile.estaleiro.serpro.gov.br/comprasnet-web/public/compras/acompanhamento-compra?compra=${l.id}" target="_blank" rel="noopener">Abrir no Compras.gov.br ↗</a></div>
          ${l.itens.length ? `<div class="mg-itens">${l.meus.length || l.itens.some((i) => i.participo) ? "" : `<p class="g-nota" style="margin:0 0 4px">Marque os itens em que você está disputando: aparecem só eles, e só eles apitam. (Entrando logada no Compras.gov.br, eles são marcados sozinhos.)</p>`}${itensVer.map((i) => { const meu = l.meus.includes(String(i.n)); const med = i.pos === 1 ? "🥇 " : i.pos === 2 ? "🥈 " : i.pos === 3 ? "🥉 " : "";
              return `<div class="mg-it${meu ? " meu" : ""}${i.chatAberto ? " conv" : ""}"><span class="pos${i.pos ? " p" + Math.min(i.pos, 4) : meu ? " p1" : ""}">${i.pos ? med + i.pos + "º lugar" + (i.posHora ? `<small style="display:block;font-weight:500;opacity:.8">às ${i.posHora}</small>` : "") : "Item " + esc(i.n)}</span>
              <span class="nm"><b class="it-t">Item ${esc(i.n)} – ${esc(i.descricao)}</b>${i.marca ? " · " + esc(i.marca) : ""}${i.qtd || i.valor ? `<small>${i.qtd ? esc(i.qtd) + " un." : ""}${i.valor ? (i.qtd ? " · " : "") + "estimado " + brl(i.valor) : ""}</small>` : ""}
                ${i.meuLance != null ? `<span class="ln">Seu Lance: <b${i.disp && !i.disp.ganhando ? " class='mau'" : ""}>${brl4(i.meuLance)}</b></span>` : ""}
                ${i.disp && i.disp.melhor != null ? `<span class="ln">Melhor Lance: <b class="bom">${brl4(i.disp.melhor)}</b>${((acabou) => i.disp.ganhando ? (acabou ? `<b class="st-l bom">🏆 Ganhou!</b>` : `<b class="st-l bom">Ganhando</b>`) : (acabou ? (i.convocado ? `<b class="st-l" style="color:var(--gold)">📣 Convocada${i.pos ? " · " + i.pos + "º" : ""}</b>` : `<b class="st-l mau">Perdeu${i.pos ? " (" + i.pos + "º)" : ""}</b>`) : ""))(dispAcabou(i.disp))}</span>` : ""}
                ${disputando(i) ? linhaVenc(l, i) : ""}${i.disp && i.disp.fora && !dispAcabou(i.disp) ? `<span class="ln mau">fora dos ${i.disp.foraDe || 10} melhores</span>` : ""}${i.chatAberto ? `<span class="ln" style="color:var(--good);font-weight:700">💬 chat aberto com você</span>` : ""}</span>
              ${i.participo ? `<span class="mg-disp on" title="Você tem proposta neste item">✓ Sua proposta</span>` : `<button type="button" class="mg-disp${meu ? " on" : ""}" data-meu="${esc(i.n)}">${meu ? "✓ Disputando" : "Estou disputando"}</button>`}</div>`; }).join("")}
            ${l.meus.length && l.itens.length > l.meus.length ? `<button type="button" class="mg-vt" data-vt="1">${verTodosItens ? "Mostrar só os meus itens" : `Ver todos os itens (${l.itens.length})`}</button>` : ""}</div>` : ""}
          <div class="mg-filtro">${l.meus.length ? `<button type="button" data-f="meus" aria-pressed="${f === "meus"}">Meus itens (${meusN})</button>` : ""}<button type="button" data-f="todas" aria-pressed="${f === "todas"}">Todas (${l.msgs.length})</button><button type="button" data-f="mim" aria-pressed="${f === "mim"}">📣 Para mim (${minhas})</button><button type="button" data-f="desc" aria-pressed="${f === "desc"}">❌ Desclassificações (${descs})</button></div>
          <div class="mg-corpo">${lista.length ? lista.map((m, k) => {
            const dia = m.quando.slice(0, 10), ant = k ? lista[k - 1].quando.slice(0, 10) : "";
            const quem = remetente(m);
            return (dia !== ant ? `<span class="mg-dia">${esc(dia.split("-").reverse().join("/"))}</span>` : "") +
              `<div class="bal${quem === "Pregoeiro" ? " pre" : quem === "Fornecedor" ? " voce" : ""}${m.paraMim ? " mim" : ""}"><span class="de">${quem === "Pregoeiro" ? "👤 Pregoeiro" : quem === "Fornecedor" ? "Fornecedor" : "⚙ Mensagem do sistema"}${m.paraMim ? `<b class="pm">📣 Para você</b>` : ehDesc(m) ? `<b class="pm" style="background:var(--bad);color:#fff">❌ Desclassificação</b>` : ehConv(m) ? `<b class="pm" style="background:var(--gold-soft);color:var(--gold)">📣 Convocação</b>` : ""}${m.item ? `<i>Item ${esc(m.item)}</i>` : ""}</span><p>${esc(m.texto)}</p><small>${esc(m.quando.slice(11, 16))}</small></div>`;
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
  cx.innerHTML = `<div class="sup-top"><span class="av">${(document.querySelector(".lat-logo img") || {}).src ? `<img src="${document.querySelector(".lat-logo img").src}" alt="">` : esc((window.SL_DONA || "S")[0])}</span><div><b>MiraChat</b><small>Fale com a gente · ${esc(window.SL_DONA || "")} responde por aqui mesmo</small></div><button type="button" title="Fechar" aria-label="Fechar"><svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"><path d="M6 6l12 12M18 6L6 18"/></svg></button></div>` + supCaixaHTML("Escreva sua mensagem…");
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
(function () {  // celular: botão ☰ abre o menu do lado esquerdo
  const top = document.querySelector(".top"); if (!top || !document.querySelector("nav.abas")) return;
  const bt = document.createElement("button"); bt.type = "button"; bt.className = "menu-bt"; bt.setAttribute("aria-label", "Abrir o menu"); bt.title = "Menu";
  bt.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"><path d="M4 7h16M4 12h16M4 17h16"/></svg>';
  const fundo = document.createElement("div"); fundo.className = "menu-fundo";
  top.prepend(bt); document.body.append(fundo);
  const nav = document.querySelector("nav.abas"), cab = document.createElement("div"); cab.className = "menu-cab";
  const bt2 = bt.cloneNode(true); bt2.setAttribute("aria-label", "Fechar o menu"); bt2.title = "Fechar o menu";
  const lg = nav.querySelector(".lat-logo"); cab.append(bt2); if (lg) { const l2 = lg.cloneNode(true); l2.className = "menu-logo"; cab.append(l2); }
  nav.prepend(cab);
  const fechar = () => document.documentElement.classList.remove("menu-ab");
  bt2.addEventListener("click", fechar);
  bt.addEventListener("click", () => document.documentElement.classList.toggle("menu-ab"));
  fundo.addEventListener("click", fechar);
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") fechar(); });
  document.querySelector("nav.abas").addEventListener("click", (e) => { if (e.target.closest("a")) fechar(); });
})();
if (matchMedia("(max-width:900px)").matches) {  // celular: filtros num botão só, fechado; as licitações aparecem logo
  const fx = document.getElementById("filtros");
  if (fx) { const tg = document.createElement("button"); tg.type = "button"; tg.className = "f-tog"; tg.innerHTML = "<span>⚙ Filtros</span>";
    fx.classList.add("fx"); fx.prepend(tg); tg.addEventListener("click", () => fx.classList.toggle("ab")); }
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

// ===================== Meu dia e Minhas participações (dados da extensão + Oportunidades + Minha Empresa) =====================
function comprasLidas(r) {  // as licitações que a extensão acompanhou, com o resultado de cada item em que você participa
  const agora = Date.now();
  return Object.values((r && r.compras) || {}).map((c) => {
    const i = c.info || {}, cab = c.cab || {}, cid = String(c.id || "");
    const titulo = i.numero ? `${MOD_CN[i.modalidade] || "Compra"} ${i.numero}/${i.ano}` : /^\d{17}$/.test(cid) ? `${MOD_CN[+cid.slice(6, 8)] || "Compra"} ${+cid.slice(8, 13)}/${cid.slice(13)}` : "Compra " + cid;
    const msgs = Object.values(c.msgs || {}), meus = (c.meusItens || []).map(String), fimP = fimPeriodo(cab.periodo);
    const conv = new Set(msgs.filter((m) => m.paraMim && /convocad/i.test(semAc(m.texto)) && m.item).map((m) => String(m.item)));
    let itens = (c.itens || []).map((it) => {
      const d = (c.disputa || {})[String(it.n)] || null, fim = d && d.fim ? new Date(d.fim).getTime() : 0;
      const acabou = !!d && (dispAcabou(d) || (fim && agora > fim) || (fimP && agora > fimP));
      const pos = (acabou && it.pos) || (d && d.pos) || it.pos || null;
      return {n: String(it.n), desc: it.descricao || "", participo: !!it.participo || meus.includes(String(it.n)), d, fim, acabou, pos,
        ganhou: acabou && (pos ? +pos === 1 : !!(d && d.ganhando)), conv: conv.has(String(it.n))};
    });
    const participa = meus.length > 0 || itens.some((x) => x.participo) || !!c.minhaPart;
    const meusItens = itens.filter((x) => x.participo).length ? itens.filter((x) => x.participo) : itens.filter((x) => x.d);
    const comD = meusItens.filter((x) => x.d), fins = comD.map((x) => x.fim).filter(Boolean);
    // sem leitura da disputa (você não abriu a sala): pela data, já passou? conta como encerrada, com o resultado oficial do PNCP
    // veio da lista "Minhas participações" do Compras.gov.br e ainda não encerrou (ex.: etapa "Seleção de fornecedores"): aguardando resultado
    const analise = !comD.length && !c.encerradaGov && !!c.minhaPart;
    const semDados = !comD.length && !analise && (fimP ? fimP < agora - 6 * 3600e3 : (c.visto || agora) < agora - 2 * 86400000);
    const st = comD.some((x) => !x.acabou) ? "andamento" : comD.length || semDados || c.encerradaGov ? "encerrada" : analise ? "analise" : "aguardando";
    const quando = fins.length ? Math.max(...fins) : fimP || (c.encerradaGov || analise ? 0 : c.visto || 0);
    return {id: cid, chave: String(i.chaveCompraPncp || ""), titulo, orgao: cab.uasg || (i.nomeUasg ? i.nomeUasg : "UASG " + (i.numeroUasg || cid.slice(0, 6))),
      objeto: i.objeto || i.objetoCompra || "", participa, itens: meusItens.length ? meusItens : semDados ? itens : meusItens, semDados: semDados || !!c.encerradaGov && !comD.length, st, quando, fimP, msgs, visto: c.visto || 0};
  });
}
const diaDe = (t) => { const d = new Date(t); return d.getFullYear() * 10000 + (d.getMonth() + 1) * 100 + d.getDate(); };
const horaDe = (t) => new Date(t).toLocaleTimeString("pt-BR", {hour: "2-digit", minute: "2-digit"});
const dataDe = (t) => new Date(t).toLocaleDateString("pt-BR", {day: "2-digit", month: "2-digit", year: "numeric"});
const chaveSalva = (k) => k.length === 25 ? `${k.slice(0, 14)}-${k[14]}-${k.slice(15, 21)}/${k.slice(21)}` : "";
function iniciarPagina(id, titulo) {
  document.querySelector("#f").hidden = true;
  document.querySelector(".grade").hidden = true;
  const alvo = document.createElement("main");
  alvo.className = "pg"; alvo.id = "pg";
  document.querySelector(".grade").after(alvo);
  document.title = titulo + " · NaMiraPregão";
  const aba = document.getElementById(id); if (aba) aba.setAttribute("aria-current", "page");
  return {alvo, icone: aba ? aba.querySelector("svg").outerHTML : ""};
}
function paginaCertificado() {
  const {alvo, icone} = iniciarPagina("aba-cert", "Certificado Digital e-CNPJ A1");
  const C = window.NM_CERT || {preco: 179.9, avulso: 179.9, eAvulso: true};
  const real = (v) => v ? "R$ " + Number(v).toLocaleString("pt-BR", {minimumFractionDigits: 2}) : "Grátis";
  const chat = `<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-2px"><path d="M21 12a8 8 0 0 1-11.6 7.1L4 20.5l1.4-5A8 8 0 1 1 21 12z"/></svg>`;
  alvo.innerHTML = `<a class="voltar" href="/">← Voltar para a busca</a>
  <div><h2 class="g-tit"><span class="g-ico">${icone}</span><span>Certificado Digital <span style="text-transform:none">e-CNPJ</span> A1</span></h2>
  <p class="g-nota" style="margin:6px 0 0">O certificado da sua empresa, válido por <b>1 ano</b>. Indispensável para <b>emitir nota fiscal</b> e para <b>assinar propostas e documentos</b> da licitação com validade jurídica. Emissão por <b>videoconferência</b>, sem sair de casa.</p></div>
  <div class="ct-grade">
    <section class="ct-cx">
      <div class="ct-preco"><span>${C.semPlano ? "Exclusivo para assinantes" : C.eAvulso ? "Preço avulso" : "No seu plano " + esc(C.plano)}</span><b>${C.semPlano ? "a partir de R$\u00a094,90" : real(C.preco)}</b>
        ${C.semPlano ? `<small class="ct-up">O certificado digital é um benefício dos planos do NaMiraPregão. No <b>Black anual</b> ele sai <b>grátis</b>.</small>` : C.eAvulso ? `<small class="ct-up">Assinante NaMiraPregão paga a partir de <b>R$&nbsp;94,90</b>, e no Black anual sai <b>grátis</b>. <a href="/minha-conta">Ver os planos</a></small>` : !C.preco ? `<small class="ct-up">Incluso no Black anual (1 por ano de assinatura).</small>` : ""}</div>
      <div class="ct-tab"${C.semPlano ? "" : " hidden"}><b>Preço do certificado em cada plano</b>
        ${(C.precos || []).map(([n, v]) => { const meu = C.eAvulso ? n.startsWith("Sem plano") : (C.plano || "").startsWith(n.split(" ")[0]) && (n.split(" ").length < 2 || (C.plano || "").includes(n.split(" ")[1]));
          return `<div class="ct-lin${meu ? " meu" : ""}"><span>${esc(n)}${meu ? " <i>seu</i>" : ""}</span><b>${real(v)}</b></div>`; }).join("")}
        ${C.eAvulso || C.semPlano ? "" : `<a href="/assinar?trocar=1">Mudar de plano</a>`}</div>
      <div style="display:grid;gap:12px" ${C.semPlano ? "hidden" : ""}><h3 class="ct-h">1. Dados da empresa</h3>
      <form id="ct-f" class="ct-f" autocomplete="on">
        <label>Razão social<input name="razao" required value="${esc(C.razao)}"></label>
        <label>CNPJ<input name="cnpj" inputmode="numeric" required placeholder="00.000.000/0000-00" value="${esc(C.cnpj)}"></label>
        <label>Nome do responsável pela empresa<input name="resp" required value="${esc(C.resp)}"></label>
        <div class="ct-2"><label>Celular com DDD (WhatsApp)<input name="fone" inputmode="tel" required placeholder="(61) 99999-9999"></label>
        <label>E-mail<input name="email" type="email" required value="${esc(C.email)}"></label></div>
      </form>
      <p class="ct-nota">🔒 Não pedimos cópia de documentos: a conferência é feita na videoconferência, pela certificadora credenciada ICP-Brasil.</p></div>
    </section>
    <section class="ct-cx">
      ${C.semPlano ? `<h3 class="ct-h">1. Assine um plano</h3><p class="ct-txt">Escolha o plano que combina com você. O preço do certificado de cada plano está na tabela ao lado.</p>` : ""}
      <h3 class="ct-h">2. Confirme o pagamento</h3>
      <p class="ct-txt">Pague via <b>Pix, cartão ou boleto</b>. Pix e cartão são aprovados na hora; o boleto compensa em 1 a 3 dias úteis. Assim que o sistema confirmar, seu pedido entra automaticamente na fila de emissão.</p>
      <h3 class="ct-h">3. Agende sua videoconferência pelo MiraChat ${chat}</h3>
      <p class="ct-txt">Após o pagamento, chame nossa equipe no <b>MiraChat</b> (ícone dourado no canto da tela) para escolher o melhor <b>dia e horário disponível</b> na agenda oficial da certificadora.</p>
      <h3 class="ct-h">4. Validação rápida e emissão imediata</h3>
      <p class="ct-txt">No horário agendado, basta apresentar um <b>documento oficial com foto</b> na videochamada. A validação leva poucos minutos e seu Certificado e-CNPJ A1 é <b>emitido na hora</b>.</p>
      <div class="ct-forma" id="ct-forma"${C.semPlano || !C.preco ? " hidden" : ""}><span>Forma de pagamento</span>
        <label><input type="radio" name="forma" value="pix" checked><b>Pix</b><small>aprovação na hora</small></label>
        <label><input type="radio" name="forma" value="cartao"><b>Cartão de crédito</b><small>aprovação na hora</small></label>
        <label><input type="radio" name="forma" value="boleto"><b>Boleto</b><small>compensa em 1 a 3 dias úteis</small></label></div>
      <div class="ct-erro" id="ct-erro" hidden></div>
      ${C.semPlano ? `<a class="ct-pagar" href="/assinar" style="text-align:center;text-decoration:none">Assinar um plano</a>` : ""}<button class="ct-pagar" id="ct-pagar" type="button"${C.semPlano ? " hidden" : ""}>${C.preco ? "Ir para o pagamento · " + real(C.preco) : "Pedir meu certificado grátis"}</button>
    </section>
  </div>`;
  const erro = alvo.querySelector("#ct-erro");
  alvo.querySelector("#ct-pagar").addEventListener("click", async (ev) => {
    const f = alvo.querySelector("#ct-f"), bt = ev.currentTarget;
    erro.hidden = true; erro.style.color = "";
    if (!f.reportValidity()) return;
    bt.disabled = true; const txt = bt.textContent; bt.textContent = "Abrindo o pagamento…";
    try {
      const r = await fetch("/certificado", {method: "POST", headers: {"X-NM-Cert": "1", "Content-Type": "application/x-www-form-urlencoded"}, body: (() => { const q = new URLSearchParams(new FormData(f)); q.set("forma", (alvo.querySelector("input[name=forma]:checked") || {}).value || "pix"); return q; })()}).then((x) => x.json());
      if (r.link) { location.href = r.link; return; }
      if (r.previa) { erro.textContent = r.previa; erro.style.color = "var(--muted)"; erro.hidden = false; bt.disabled = false; bt.textContent = txt; return; }
      if (r.ok) { alvo.querySelector(".ct-grade").innerHTML = `<section class="ct-cx ct-ok">✅ ${esc(r.ok)}</section>`; return; }
      erro.textContent = r.erro || "Não deu certo. Tente de novo."; erro.hidden = false;
    } catch (e) { erro.textContent = "Sem conexão. Tente de novo em instantes."; erro.hidden = false; }
    bt.disabled = false; bt.textContent = txt;
  });
}
async function paginaMeuDia() {
  const {alvo, icone} = iniciarPagina("aba-dia", "Meu dia");
  const hoje = new Date(), nomeDia = hoje.toLocaleDateString("pt-BR", {weekday: "long", day: "numeric", month: "long"});
  const topo = `<a class="voltar" href="/">← Voltar para a busca</a>
    <div><h2 class="g-tit"><span class="g-ico">${icone}</span>Meu dia</h2>
    <p class="g-nota" style="margin:6px 0 0">${esc(nomeDia[0].toUpperCase() + nomeDia.slice(1))} · o que você tem hoje, o que vem pela frente e o que precisa da sua atenção.</p></div>`;
  alvo.innerHTML = topo + `<div class="sup-vazio">Carregando…</div>`;
  async function desenhar() {
    const roboVisivel = !(document.getElementById("aba-robo") || {hidden: true}).hidden;
    const [r, rb, dc] = await Promise.all([pedirExtensao({pedido: "dados"}), roboVisivel ? pedirExtensao({pedido: "robo"}) : null,
      fetch("/api/docs").then((x) => x.ok ? x.json() : null).catch(() => null)]);
    const agora = Date.now(), hj = diaDe(agora), em7 = agora + 7 * 86400000;
    const L = comprasLidas(r).filter((l) => l.participa), vistas = new Set(L.map((l) => chaveSalva(l.chave)).filter(Boolean));
    // disputas de hoje e próximas: da extensão e das Oportunidades salvas (com a data de abertura da disputa)
    const ev = [];
    for (const l of L) {
      const t = l.st === "aguardando" ? l.fimP : l.quando;
      if (!t || l.st === "analise" || (l.st === "encerrada" && diaDe(t) !== hj)) continue;
      const nIt = l.itens.length, ok = l.itens.filter((x) => x.d && !x.acabou && x.d.ganhando).length;
      ev.push({t, titulo: l.titulo, orgao: l.orgao, href: "/mensagens", st: l.st,
        info: l.st === "andamento" ? `<b class="md-ao">● Ao vivo</b> · ${ok ? `🥇 em 1º em ${ok} de ${nIt} ite${nIt > 1 ? "ns" : "m"}` : `${nIt} ite${nIt > 1 ? "ns" : "m"}`}`
          : l.st === "encerrada" ? `Encerrada · ${l.itens.filter((x) => x.ganhou).length ? `🏆 ganhou ${l.itens.filter((x) => x.ganhou).length} de ${nIt}` : "sem item ganho"}` : `${nIt ? nIt + " ite" + (nIt > 1 ? "ns" : "m") : "Disputa"} · extensão acompanhando`});
    }
    for (const [id, s] of Object.entries(SALVAS)) {
      const t = s.encerramento ? new Date(s.encerramento).getTime() : 0;
      if (!t || t < agora - 12 * 3600e3 || vistas.has(id)) continue;
      if (t < agora && diaDe(t) !== hj) continue;
      ev.push({t, titulo: s.modalidadeNome || "Licitação", orgao: s.orgao || "", objeto: s.objeto || "", href: "/licitacao?id=" + encodeURIComponent(id), st: "salva",
        info: `⭐ Oportunidade salva${(s.meusItens || []).length ? " · " + s.meusItens.length + " ite" + (s.meusItens.length > 1 ? "ns" : "m") + " escolhido" + (s.meusItens.length > 1 ? "s" : "") : ""}`});
    }
    ev.sort((a, b) => a.t - b.t);
    const deHoje = ev.filter((e) => diaDe(e.t) === hj), proximas = ev.filter((e) => diaDe(e.t) !== hj && e.t > agora && e.t <= em7);
    // avisos
    const av = [];
    for (const l of L) {
      for (const m of l.msgs) {
        const pz = m.paraMim ? prazoDe(m) : null;
        if (pz && pz > agora) av.push({k: "conv", p: 0, txt: `⏳ <b>Prazo do pregoeiro até ${horaDe(pz)}</b>${m.item ? " · item " + esc(m.item) : ""} · ${esc(l.titulo)}`, href: "/mensagens"});
      }
      for (const x of l.itens) if (x.conv && !l.msgs.some((m) => m.paraMim && prazoDe(m) > agora && String(m.item) === x.n))
        if (l.msgs.some((m) => m.paraMim && /convocad/i.test(semAc(m.texto)) && String(m.item) === x.n && dataMsg(m.quando) && agora - dataMsg(m.quando) < 3 * 86400000))
          av.push({k: "conv", p: 1, txt: `📣 <b>Você foi convocada</b> no item ${esc(x.n)} · ${esc(l.titulo)}`, href: "/mensagens"});
    }
    if (rb && rb.robo) {
      const cfg = rb.robo.cfg || {};
      for (const l of L.filter((l) => l.st === "andamento")) for (const x of l.itens) {
        if (!x.d || x.acabou || x.d.ganhando || x.d.melhor == null) continue;
        const c = cfg[l.id + "|" + x.n] || {};
        if (c.ligado && c.piso > 0 && x.d.melhor - (c.passo || 0.01) < c.piso) av.push({k: "robo", p: 2, txt: `🛑 <b>Robô parado no Stop</b> no item ${esc(x.n)} · ${esc(l.titulo)} (melhor lance abaixo do seu mínimo)`, href: "/robo"});
        else if (!c.ligado) av.push({k: "robo", p: 3, txt: `🤖 <b>Perdendo com o robô desligado</b> no item ${esc(x.n)} · ${esc(l.titulo)}`, href: "/robo"});
      }
    }
    if (dc && dc.docs) {
      const hojeS = dc.hoje || new Date().toISOString().slice(0, 10), lim = new Date(new Date(hojeS + "T12:00:00").getTime() + 15 * 86400000).toISOString().slice(0, 10);
      for (const d of dc.docs) {
        const v = String(d.validade || "").slice(0, 10); if (!v) continue;
        const br = v.split("-").reverse().join("/");
        if (v < hojeS) av.push({k: "doc", p: 4, txt: `📄 <b>${esc(d.titulo)} venceu</b> em ${br}`, href: "/documentos"});
        else if (v <= lim) av.push({k: "doc", p: 5, txt: `📄 <b>${esc(d.titulo)}</b> vence em ${br}`, href: "/documentos"});
      }
    }
    av.sort((a, b) => a.p - b.p);
    const P = window.NM_PLANO || null;
    const linha = (e) => `<a class="md-ev md-${e.st}" href="${e.href}"><span class="md-h">${horaDe(e.t)}${diaDe(e.t) !== hj ? `<small>${new Date(e.t).toLocaleDateString("pt-BR", {weekday: "short", day: "2-digit", month: "2-digit"})}</small>` : ""}</span>
      <span class="md-c"><b>${esc(e.titulo)}</b><small>${esc(e.orgao)}</small>${e.objeto ? `<small class="md-obj">${esc(e.objeto)}</small>` : ""}<span class="md-i">${e.info}</span></span></a>`;
    const semExt = !r ? `<p class="txt md-aviso">🧩 Instale a extensão do NaMiraPregão no Chrome para ver aqui as disputas ao vivo, as convocações e os prazos do pregoeiro. <a href="/tutorial">Como instalar →</a></p>` : "";
    alvo.innerHTML = topo + `
      <div class="md-cards">
        <div class="md-card"><span>Disputas hoje</span><b>${deHoje.length}</b></div>
        <div class="md-card"><span>Próximos 7 dias</span><b>${proximas.length}</b></div>
        <div class="md-card${av.length ? " at" : ""}"><span>Avisos</span><b>${av.length}</b></div>
        ${P ? `<a class="md-card${P.dias != null && P.dias <= 5 ? " at" : ""}" href="/minha-conta">${P.selo && P.plano ? `<span>${esc(P.nome)}</span><b class="md-selo">${P.selo}</b>` : `<span>${P.selo ? `<span class="md-selo-p">${P.selo}${esc(/anual/i.test(P.nome) ? "Anual" : /mensal/i.test(P.nome) ? "Mensal" : "")}</span>` : esc(P.nome)}</span><b>${P.dias != null ? P.dias + (P.dias === 1 ? " dia" : " dias") : P.plano ? esc(P.plano) : "✓"}</b>`}<small>${esc(P.texto)}</small></a>` : ""}
      </div>${semExt}
      <section class="secao"><h3>⚠ Avisos</h3>${av.length ? `<div class="md-av">${av.map((a) => `<a class="md-a md-a-${a.k}" href="${a.href}"><span class="md-at">${a.txt}</span><span>→</span></a>`).join("")}</div>`
        : `<p class="txt md-ok">✅ Nada pendente. Sem convocações, sem prazos abertos e seus documentos estão em dia.</p>`}</section>
      <section class="secao"><h3>📅 Hoje</h3>${deHoje.length ? `<div class="md-lista">${deHoje.map(linha).join("")}</div>` : `<p class="txt md-ok">Nenhuma disputa marcada para hoje.</p>`}</section>
      <section class="secao"><h3>🗓 Próximos 7 dias</h3>${proximas.length ? `<div class="md-lista">${proximas.map(linha).join("")}</div>`
        : `<p class="txt md-ok">Nada nos próximos 7 dias. Salve licitações em <a href="/?op=1">Oportunidades</a> para elas aparecerem aqui.</p>`}</section>
      <p class="g-nota">As disputas vêm da extensão (licitações que você abriu no Compras.gov.br) e das suas Oportunidades salvas. Veja o histórico em <a href="/participacoes">Minhas participações</a>.</p>`;
  }
  await desenhar();
  setInterval(desenhar, 30000);
}
async function paginaParticipacoes() {
  const {alvo, icone} = iniciarPagina("aba-part", "Minhas participações");
  const topo = `<a class="voltar" href="/">← Voltar para a busca</a>
    <div><h2 class="g-tit"><span class="g-ico">${icone}</span>Minhas participações</h2>
    <p class="g-nota" style="margin:6px 0 0">Todas as disputas em que você participou, com o resultado de cada uma. Para trazer as antigas, abra no Compras.gov.br a aba <b>Minhas participações</b> (escolha <b>Finalizadas</b>) com a extensão ligada. As vitórias também vêm do resultado oficial, pelo CNPJ da sua conta.</p></div>`;
  const r = await pedirExtensao({pedido: "dados"});
  if (!r) {
    alvo.innerHTML = topo + (NO_CELULAR ? avisoCelular("Minhas participações") : `<section class="secao"><h3>Instale a extensão do NaMiraPregão</h3><p class="txt">O histórico das suas disputas é guardado pela extensão no seu Chrome. Instale e abra esta página de novo. <a href="/tutorial">Como instalar →</a></p></section>`);
    return;
  }
  let filtro = "todas", periodo = "tudo";
  try { periodo = localStorage.getItem("part-per") || "tudo"; } catch (e) {}
  const TODAS = comprasLidas(r).filter((l) => l.participa && l.st !== "aguardando");
  const ordenar = () => TODAS.sort((a, b) => (b.quando || 0) - (a.quando || 0));
  ordenar();
  let VIT = null;  // vitórias registradas no governo (pelo CNPJ da conta)
  fetch("/api/minhas-vitorias", {credentials: "same-origin"}).then((x) => x.ok ? x.json() : null).then((d) => {
    VIT = d || {erro: 1};
    const por = {};
    for (const w of (d && d.itens) || []) (por[w.compra] = por[w.compra] || []).push(w);
    for (const [cid, ws] of Object.entries(por)) {
      let l = TODAS.find((x) => x.id === cid);
      if (!l) {  // ganhou, mas a extensão não viu: entra do mesmo jeito
        l = {id: cid, chave: "", titulo: /^\d{17}$/.test(cid) ? `${MOD_CN[+cid.slice(6, 8)] || "Compra"} ${+cid.slice(8, 13)}/${cid.slice(13)}` : "Compra " + cid,
          orgao: "UASG " + cid.slice(0, 6), objeto: "", participa: true, itens: [], semDados: true, st: "encerrada", quando: 0, msgs: [], doGoverno: true};
        TODAS.push(l);
        fetch("/api/uasg?c=" + cid.slice(0, 6)).then((x) => x.json()).then((u) => { if (u && u.nome) { l.orgao += " - " + u.nome; desenhar(); } }).catch(() => {});
      }
      for (const w of ws) {
        let x = l.itens.find((i) => i.n === w.item);
        if (!x) { x = {n: w.item, desc: "", participo: true, d: null, acabou: true, pos: 1, conv: false}; l.itens.push(x); }
        Object.assign(x, {ganhou: true, oficial: true, acabou: true, valor: w.valor});
      }
      l.st = l.st === "andamento" ? l.st : "encerrada";
      if (!l.quando && ws[0].data) { l.quando = new Date(ws[0].data + "T12:00:00").getTime(); l.semHora = true; }
    }
    ordenar(); desenhar();
  }).catch(() => { VIT = {erro: 1}; });
  // resultado oficial (PNCP): quem venceu cada item; se for o CNPJ da sua conta, conta como ganho
  const MEU = String(window.NM_CNPJ || ""), OF = {};
  function oficial(l) {
    const d = OF[l.id]; if (!d) return;
    if (!l.quando) { const dt = Object.values(d).find((v) => v && v.data); if (dt) { l.quando = new Date(dt.data + "T12:00:00").getTime(); l.semHora = true; } }
    for (const x of l.itens) { const v = d[x.n]; x.venc = v || null; if (v && MEU && v.cnpj === MEU) { x.ganhou = true; x.oficial = true; } else if (v && MEU && l.semDados) x.ganhou = false; }
  }
  (async () => {  // sem data (veio só da lista do Compras.gov.br): busca no PNCP a data da disputa e o objeto
    const sem = TODAS.filter((l) => !l.quando && /^\d{17}$/.test(l.id)).slice(0, 40);
    for (let k = 0; k < sem.length; k += 3) {
      await Promise.all(sem.slice(k, k + 3).map((l) => fetch("/api/compra-info?c=" + l.id, {credentials: "same-origin"}).then((x) => x.ok ? x.json() : null).then((d) => {
        if (!d || !d.data) return;
        if (!l.quando) { l.quando = new Date(d.data).getTime() || 0; l.semHora = false; }
        if (!l.objeto && d.objeto) l.objeto = d.objeto;
        if (!l.chave && d.chave) l.chave = d.chave;
        l.pncp = d.id;
      }).catch(() => {})));
      ordenar(); desenhar();
    }
  })();
  (async () => {
    const enc = TODAS.filter((l) => l.st === "encerrada" && l.itens.length).slice(0, 40);
    for (let k = 0; k < enc.length; k += 4) {
      await Promise.all(enc.slice(k, k + 4).map((l) => fetch("/api/vencedores?k=" + encodeURIComponent(l.chave) + "&c=" + encodeURIComponent(l.id) + "&itens=" + l.itens.map((x) => x.n).join(","), {credentials: "same-origin"})
        .then((x) => x.ok ? x.json() : null).then((d) => { if (d) { OF[l.id] = d; oficial(l); } }).catch(() => {})));
      desenhar();
    }
  })();
  function resultado(l) {
    const g = l.itens.filter((x) => x.ganhou).length, cv = l.itens.filter((x) => x.conv).length, n = l.itens.length;
    if (l.st === "andamento") return `<span class="pt-r and">● Em andamento</span>`;
    if (l.st === "analise") return `<span class="pt-r and">⏳ Aguardando resultado</span><small class="pt-v">Ainda não encerrada no Compras.gov.br</small>`;
    if (g) return `<span class="pt-r g">🏆 Ganhou ${n > 1 ? g + " de " + n : ""}</span>`;
    if (cv) return `<span class="pt-r cv">📣 Convocada</span>`;
    if (l.semDados && !l.itens.length) return `<span class="pt-r p">Encerrada</span><small class="pt-v">${VIT && !VIT.erro && !VIT.semCnpj ? "Sem vitória registrada no governo" : "Buscando o resultado…"}</small>`;
    if (l.semDados) { const v = l.itens.map((x) => x.venc).find(Boolean);
      return v ? `<span class="pt-r p">Não ganhou</span><small class="pt-v">Vencedor: ${esc(v.nome)}</small>` : `<span class="pt-r p">Encerrada</span><small class="pt-v">${OF[l.id] ? "O órgão ainda não publicou o resultado" : "Buscando o resultado…"}</small>`; }
    const best = Math.min(...l.itens.map((x) => +x.pos || 99));
    return `<span class="pt-r p">Não ganhou${best < 99 ? ` · melhor: ${best}º` : ""}</span>`;
  }
  function desenhar() {
    const agora = new Date(), ini = periodo === "mes" ? new Date(agora.getFullYear(), agora.getMonth(), 1).getTime() : periodo === "30" ? Date.now() - 30 * 86400000 : periodo === "ano" ? new Date(agora.getFullYear(), 0, 1).getTime() : 0;
    const P = TODAS.filter((l) => l.quando >= ini), enc = P.filter((l) => l.st === "encerrada");
    const itensEnc = enc.reduce((s, l) => s + l.itens.length, 0), ganhos = enc.reduce((s, l) => s + l.itens.filter((x) => x.ganhou).length, 0);
    const certGanhos = enc.filter((l) => l.itens.some((x) => x.ganhou)).length, convs = P.filter((l) => l.itens.some((x) => x.conv)).length;
    const V = P.filter((l) => filtro === "todas" || (filtro === "andamento" ? l.st === "andamento" || l.st === "analise" : filtro === "ganhas" ? l.itens.some((x) => x.ganhou) : filtro === "perdidas" ? l.st === "encerrada" && !l.itens.some((x) => x.ganhou) : l.st === "encerrada"));
    const bt = (k, t, n) => `<button type="button" data-f="${k}" class="${filtro === k ? "on" : ""}">${t} <small>${n}</small></button>`;
    alvo.innerHTML = topo + `
      <div class="md-cards">
        <div class="md-card"><span>Certames</span><b>${P.length}</b><small>${enc.length} encerrado${enc.length !== 1 ? "s" : ""}</small></div>
        <div class="md-card"><span>Itens disputados</span><b>${P.reduce((s, l) => s + l.itens.length, 0)}</b></div>
        <div class="md-card g"><span>🏆 Itens ganhos</span><b>${ganhos}</b><small>em ${certGanhos} certame${certGanhos !== 1 ? "s" : ""}</small></div>
        <div class="md-card"><span>Taxa de vitória</span><b>${itensEnc ? Math.round(ganhos * 100 / itensEnc) + "%" : "—"}</b><small>dos itens encerrados</small></div>
        <div class="md-card"><span>📣 Convocações</span><b>${convs}</b></div>
      </div>
      <div class="pt-barra"><div class="rb-abas pt-f">${bt("todas", "Todas", P.length)}${bt("andamento", "Em andamento", P.filter((l) => l.st === "andamento" || l.st === "analise").length)}${bt("ganhas", "🏆 Ganhas", certGanhos)}${bt("perdidas", "Não ganhas", enc.length - certGanhos)}</div>
        <select id="pt-per" aria-label="Período"><option value="tudo">Todo o período</option><option value="mes">Este mês</option><option value="30">Últimos 30 dias</option><option value="ano">Este ano</option></select></div>
      ${VIT && VIT.semCnpj ? `<p class="txt pt-semcnpj">Para ver as vitórias registradas no governo, cadastre o CNPJ da empresa em <a href="/minha-conta">Minha conta</a>.</p>` : ""}
      <section class="secao" style="padding:0">${V.length ? `<div class="pt-tab"><table><thead><tr><th>Data</th><th>Certame</th><th>Itens</th><th>Resultado</th></tr></thead><tbody>
        ${V.map((l) => `<tr><td class="pt-d">${l.quando ? dataDe(l.quando) : "—"}<small>${l.quando && !l.semHora ? horaDe(l.quando) : l.semHora ? "resultado" : ""}</small></td>
          <td>${l.pncp ? `<a class="pt-lk" href="/licitacao?id=${encodeURIComponent(l.pncp)}"><b>${esc(l.titulo)}</b></a>` : `<b>${esc(l.titulo)}</b>`}${l.doGoverno ? ` <span class="pt-gov" title="Achada no resultado oficial pelo CNPJ da sua conta">🏛 do governo</span>` : ""}<small>${esc(l.orgao)}</small>${l.objeto ? `<small class="pt-obj">${esc(l.objeto.length > 110 ? l.objeto.slice(0, 108) + "…" : l.objeto)}</small>` : ""}</td>
          <td><div class="pt-it">${l.itens.map((x) => `<span title="${esc(x.desc)}" class="${x.ganhou ? "g" : x.acabou ? "p" : ""}">${x.ganhou ? "🏆" : x.conv ? "📣" : l.semDados ? "·" : x.pos ? (+x.pos <= 3 ? ["🥇", "🥈", "🥉"][x.pos - 1] : x.pos + "º") : "·"} Item ${esc(x.n)}${x.valor != null ? ` <i>· ${brl4(x.valor)}/un.</i>` : ""}${x.desc ? ` <i>${esc(x.desc.length > 34 ? x.desc.slice(0, 32) + "…" : x.desc)}</i>` : ""}</span>`).join("")}</div></td>
          <td>${resultado(l)}</td></tr>`).join("")}</tbody></table></div>`
        : `<p class="txt md-ok" style="padding:16px 18px">${TODAS.length ? "Nenhuma participação com esse filtro." : "Ainda não há disputas no histórico. Quando você participar de uma disputa com a extensão ligada, ela aparece aqui."}</p>`}</section>`;
    $("#pt-per").value = periodo;
    $("#pt-per").onchange = (e) => { periodo = e.target.value; try { localStorage.setItem("part-per", periodo); } catch (er) {} desenhar(); };
    alvo.querySelectorAll(".pt-f button").forEach((b) => b.onclick = () => { filtro = b.dataset.f; desenhar(); });
  }
  desenhar();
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
    <div><h2 class="g-tit"><span class="g-ico">${icone}</span><span style="white-space:nowrap">MiraRobô</span> <span class="rb-con" id="rb-con"><i></i><span></span></span></h2>
    <p class="g-nota" style="margin:6px 0 0">Lances automáticos nas suas disputas, com Stop de segurança (o menor valor que você aceita). Quem dá o lance é a extensão, na tela do Compras.gov.br aberta no seu Chrome.</p></div>`;
  const num = (t) => { const s = String(t || "").trim().replace(/[^\d,.]/g, ""); const v = s.includes(",") ? s.replace(/\./g, "").replace(",", ".") : s; return v === "" ? null : Number(v); };
  const vbr = (v) => v == null || isNaN(v) ? "" : Number(v).toLocaleString("pt-BR", {minimumFractionDigits: 2, maximumFractionDigits: 4, useGrouping: false});
  let ROBO = null, LIC = [], montado = "";
  let MODO = "", ABA = ""; try { MODO = localStorage.getItem("rb-modo-v") || ""; ABA = localStorage.getItem("rb-aba") || ""; } catch (e) {}
  function aplicarAba() {  // duas abas sempre à vista: "Um certame" (um de cada vez) e "Multi-certame" (todos juntos)
    const atv = LIC.filter((l) => !l.acabou), ids = atv.map((l) => String(l.id));
    const modo = MODO === "um" || MODO === "multi" ? MODO : (atv.length >= 2 ? "multi" : "um");
    const um = ids.includes(ABA) ? ABA : (ids[0] || ""), el = $("#rb-abas");
    if (el) {
      el.hidden = false;
      el.innerHTML = `<div class="rb-abas-m"><button type="button" data-modo-v="um" class="${modo === "um" ? "on" : ""}">🎯 Um certame</button>`
        + `<button type="button" data-modo-v="multi" class="${modo === "multi" ? "on" : ""}">🗂 Multi-certame${atv.length ? ` (${atv.length})` : ""}${modo !== "multi" && atv.some((l) => l.at && String(l.id) !== um) ? "<i></i>" : ""}</button></div>`
        + (modo === "um" && atv.length >= 2 ? `<div class="rb-abas-c">` + atv.map((l) => `<button type="button" data-aba="${esc(l.id)}" class="${um === String(l.id) ? "on" : ""}" title="${esc(l.uasg || "")}">${esc(l.titulo)}${l.at ? "<i></i>" : ""}</button>`).join("") + `</div>` : "")
        + (modo === "multi" && atv.length < 2 ? `<p class="rb-abas-n">${atv.length ? "Você está em <b>1 disputa</b> agora. Quando abrir outra sala de disputa no Compras.gov.br, as duas aparecem aqui juntas, com o resumo do que precisa de atenção." : "Abra <b>duas ou mais salas de disputa</b> no Compras.gov.br (cada uma na sua aba) e acompanhe todas aqui, numa tela só."}</p>` : "");
    }
    alvo.querySelectorAll('section.secao[id^="rb-d-"]').forEach((sec) => { if (!sec.closest("details")) sec.hidden = modo === "um" && sec.id !== "rb-d-" + um; });
    ["#rb-res", "#rb-atl"].forEach((q) => { const x = $(q); if (x) x.hidden = modo !== "multi"; });
  }
  alvo.addEventListener("click", (e) => {
    const b = e.target.closest(".rb-abas button"); if (!b) return;
    if (b.dataset.modoV) MODO = b.dataset.modoV; else ABA = b.dataset.aba;
    try { localStorage.setItem("rb-modo-v", MODO); localStorage.setItem("rb-aba", ABA); } catch (e) {}
    aplicarAba();
  });
  let salvos = 0;  // conta os salvamentos: uma atualização que começou antes de um salvamento não desfaz o que a pessoa acabou de mudar
  async function salvar(extra) {
    salvos++;
    Object.assign(ROBO, extra || {});
    await pedirExtensao({pedido: "roboSalvar", robo: {cfg: ROBO.cfg, modo: ROBO.modo, pausado: ROBO.pausado, intervalo: ROBO.intervalo}});
    atualizar();
  }
  const NOME_UASG = {};
  function lerLinha(k) {
    const tr = alvo.querySelector(`tr[data-k="${k}"]`); if (!tr) return;
    const c = ROBO.cfg[k] = ROBO.cfg[k] || {};
    c.piso = num(tr.querySelector(".piso").value); c.passo = num(tr.querySelector(".passo").value) || 0.01; c.max = num(tr.querySelector(".max").value) || 100;
    const lig = tr.querySelector(".lig");
    if (lig.checked && !(c.piso > 0)) { lig.checked = false; alert("Coloque o seu Stop (o menor valor que você aceita) antes de ligar o robô neste item."); }
    c.ligado = lig.checked;
  }
  function estadoItem(l, i) {  // ok = em 1º · robo = perdendo com o robô ligado · perde = perdendo sem robô · stop = chegou no Stop · enc = encerrado
    const dp = i.disp || {}, c = (ROBO.cfg || {})[l.id + "|" + i.n] || {};
    if (dispAcabou(dp)) return "enc";
    if (dp.ganhando) return "ok";
    const passo = c.passo || 0.01, im = l.intMin, dmin = im && dp.melhor != null ? (im.pct ? dp.melhor * im.v / 100 : im.v) : 0;
    const prox = dp.melhor != null ? Math.floor((dp.melhor - Math.max(passo, dmin)) * 100 + 1e-6) / 100 : null;
    if (c.ligado && c.piso > 0 && prox != null && prox < c.piso) return "stop";
    if (dp.melhor == null) return "";
    return c.ligado ? "robo" : "perde";
  }
  function montar() {
    const chave = LIC.map((l) => l.id + (l.acabou ? "!" : "") + (l.at ? "*" : "") + (l.alerta || "") + ":" + l.itens.map((i) => i.n).join(",")).join("|");
    if (chave === montado && alvo.querySelector(".rb-tab, .rb-vazio")) return;
    montado = chave;
    const secao = (l) => `<section class="secao${l.at ? " rb-at" : ""}" id="rb-d-${esc(l.id)}">${l.alerta ? `<div class="rb-alerta">${l.alerta}</div>` : ""}<div class="rb-cab"><div class="rb-id"><h3>${esc(l.titulo)}${l.lei ? ` <small>${esc(l.lei)}</small>` : ""}</h3>${l.uasg ? `<p class="rb-org">${esc(l.uasg)}</p>` : ""}${l.periodo ? `<p class="rb-per">Período para envio de lances: <b>${esc(l.periodo)}</b>${l.intMin ? ` · Intervalo mínimo entre lances: <b>${l.intMin.pct ? l.intMin.v.toLocaleString("pt-BR", {minimumFractionDigits: 2}) + "%" : brl4(l.intMin.v)}</b>` : ""}</p>` : ""}</div><div class="rb-dir">${fimPeriodo(l.periodo) ? `<b class="mg-rel rb-rel" data-rel="${fimPeriodo(l.periodo)}"></b>` : ""}<button type="button" class="rb-tira" data-id="${esc(l.id)}" data-visto="${l.visto}">✕ Remover</button></div></div>
        <div style="overflow:auto"><table class="rb-tab"><thead><tr><th>Item</th><th class="so-pc">Descrição</th><th>Melhor valor</th><th>Seu lance</th><th class="rb-c">Situação</th><th title="Stop: o menor valor que você aceita. O robô nunca dá lance abaixo dele.">Stop (R$)</th><th>Baixar (R$)</th><th class="mx" title="Número máximo de lances que o robô pode dar neste item">Máx. lances</th><th class="rb-c">Próximo lance</th><th>Robô</th></tr></thead><tbody>
        ${l.itens.map((i) => { const k = l.id + "|" + i.n, c = (ROBO.cfg || {})[k] || {}; return `<tr data-k="${k}"><td><b>${esc(i.n)}</b></td><td class="so-pc">${esc((i.descricao || "").slice(0, 40))}</td>
          <td class="mel"></td><td class="meu"></td><td class="sit rb-c"></td>
          <td><input type="text" class="piso" inputmode="decimal" placeholder="ex.: 4,50" value="${vbr(c.piso)}"></td>
          <td><input type="text" class="passo" inputmode="decimal" value="${vbr(c.passo || 0.01)}"></td>
          <td class="mx"><input type="text" class="max" inputmode="numeric" value="${c.max || 100}"></td>
          <td class="rb-prox rb-c"></td><td><label class="rb-sw"><input type="checkbox" class="lig"${c.ligado ? " checked" : ""}><span></span></label></td></tr>`; }).join("")}
        </tbody></table></div></section>`;
    const ATIVAS = LIC.filter((l) => !l.acabou), ENCERRADAS = LIC.filter((l) => l.acabou);
    alvo.innerHTML = topo + `
      <div class="rb-velha" id="rb-velha" hidden></div>
      <div class="rb-abas" id="rb-abas" hidden></div>
      <section class="secao"><div class="rb-res" id="rb-res"></div><div class="rb-atl" id="rb-atl"></div><div class="rb-ctl">
        <div class="rb-modo"><button type="button" data-modo="ensaio">✎ Manual</button><button type="button" data-modo="auto" class="auto">⚡ Automático</button></div>
        <label class="rb-int">Intervalo entre lances <input type="text" id="rb-int" inputmode="numeric"> s</label>
        <button type="button" class="rb-parar" id="rb-parar">⏸ Parar tudo</button>
        <span class="rb-st" id="rb-st"></span></div>
        <div class="rb-aviso" id="rb-aviso"></div><div class="rb-leit" id="rb-leit"></div></section>
      ${ATIVAS.length ? ATIVAS.map(secao).join("") : `<section class="secao rb-vazio"><p class="txt">Nenhuma disputa em andamento. Abra a <b>sala de disputa</b> no Compras.gov.br (com a extensão instalada): os itens em que você participa aparecem aqui.</p></section>`}
      ${ENCERRADAS.length ? `<details class="rb-enc"><summary>Disputas encerradas (${ENCERRADAS.length}) <small>o robô não dá lances nelas · somem sozinhas em 2 dias</small></summary>${ENCERRADAS.map(secao).join("")}</details>` : ""}
      <section class="secao"><div style="display:flex;justify-content:space-between;align-items:center"><h3 style="margin:0">O que o robô fez</h3><button type="button" id="rb-limpa" style="font:600 12px var(--font);padding:6px 12px;border-radius:8px;border:1px solid var(--line2);background:transparent;color:var(--muted);cursor:pointer">Limpar</button></div><div class="rb-log" id="rb-log"></div></section>`;
    relogios();
    alvo.querySelectorAll(".rb-modo button").forEach((b) => b.onclick = () => {
      if (b.dataset.modo === "auto" && ROBO.modo !== "auto" && !confirm("No AUTOMÁTICO o robô ENVIA os lances sozinho, sempre acima do Stop de cada item.\n\nConfira os Stops antes. Ligar o automático?")) return;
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
    const ver = salvos;
    const [r, d] = await Promise.all([pedirExtensao({pedido: "robo"}), pedirExtensao({pedido: "dados"})]);
    if (ver !== salvos) return;  // a pessoa mudou algo enquanto esperava: o salvamento já chama outra atualização
    if (!r || !d) {
      if (NO_CELULAR) { alvo.innerHTML = topo + avisoCelular("O MiraRobô"); montado = ""; return; }
      alvo.innerHTML = topo + `<section class="secao"><h3>Instale a extensão do NaMiraPregão</h3><p class="txt">O robô funciona pela extensão, no seu Chrome, com a sala de disputa do Compras.gov.br aberta.</p><p class="txt">É <b>a mesma extensão</b> das Mensagens do pregoeiro: se já instalou, só atualize para a versão nova. <a href="/tutorial">Ver como instalar →</a></p><p><a class="tut-bt" href="/extensao/baixar">⬇ Baixar extensão v__EXT_VER__</a></p></section>`;
      montado = ""; return;
    }
    ROBO = r.robo; ROBO.cfg = ROBO.cfg || {};
    const agora = Date.now();
    let ocultas = {}; try { ocultas = JSON.parse(localStorage.getItem("rb-ocultas") || "{}"); } catch (e) {}
    LIC = Object.values(d.compras || {}).filter((c) => c.disputa && Object.keys(c.disputa).length && agora - (c.visto || 0) < 2 * 86400e3 && !(ocultas[c.id] >= (c.visto || 0)))
      .sort((a, b) => (b.visto || 0) - (a.visto || 0)).map((c) => {
        const i = c.info || {};
        const itens = Object.keys(c.disputa).sort((a, b) => a - b).map((n) => Object.assign({n}, (c.itens || []).find((x) => String(x.n) === n) || {}, {disp: c.disputa[n]}));
        const cab = c.cab || {}, cid = String(c.id || ""), mel = (m) => { const t = MOD_CN[m] || "Compra"; return t + (/^(Pregão|Leilão|Concurso)$/.test(t) ? " Eletrônico" : " Eletrônica"); }, lei = (cab.titulo || "").match(/\(lei[^)]*\)/i);
        const porId = /^\d{17}$/.test(cid) ? `${mel(+cid.slice(6, 8))} Nº ${+cid.slice(8, 13)}/${cid.slice(13)}` : "Compra " + cid;
        return {id: c.id, visto: c.visto || 0, titulo: (cab.titulo || "").replace(/\s*\(lei[^)]*\)/i, "") || (i.numero ? `${mel(i.modalidade)} Nº ${i.numero}/${i.ano}` : porId), lei: lei ? lei[0] : "",
          uasg: cab.uasg || (i.nomeUasg ? `UASG ${i.numeroUasg || cid.slice(0, 6)} - ${i.nomeUasg}` : (/^\d{17}$/.test(cid) ? "UASG " + cid.slice(0, 6) : "")), periodo: cab.periodo || "", intMin: cab.intMin || null, itens, acabou: itens.every((x) => dispAcabou(x.disp))};
      });
    for (const l of LIC) {  // sem o nome do órgão: busca pelo código da UASG
      const m = /^UASG (\d{6})$/.exec(l.uasg || "");
      if (!m) continue;
      if (NOME_UASG[m[1]] === undefined) { NOME_UASG[m[1]] = ""; fetch("/api/uasg?c=" + m[1]).then((r) => r.json()).then((j) => { if (j.nome) { NOME_UASG[m[1]] = j.nome; montado = null; atualizar(); } }).catch(() => {}); }
      if (NOME_UASG[m[1]]) l.uasg += " - " + NOME_UASG[m[1]];
    }
    // painel de atenção: o estado de cada item e o que pede a pessoa agora (Stop, perdendo sem robô, sala sem leitura)
    for (const l of LIC) {
      l.nAt = 0; l.nOk = 0; l.nRobo = 0;
      for (const i of l.itens) { i.st = estadoItem(l, i); if (i.st === "stop" || i.st === "perde") l.nAt++; else if (i.st === "ok") l.nOk++; else if (i.st === "robo") l.nRobo++; }
      const parada = !l.acabou && agora - (l.visto || 0) > 90e3;
      l.alerta = parada ? `⚠ Sem leitura desta sala há ${Math.max(2, Math.round((agora - (l.visto || 0)) / 60e3))} min. A aba do Compras.gov.br pode ter sido fechada: abra a sala de disputa de novo para o robô continuar.` : "";
      l.at = !l.acabou && (l.nAt > 0 || parada);
      const fims = l.itens.map((i) => i.disp && i.disp.fim ? new Date(i.disp.fim).getTime() : 0).filter((x) => x > agora);
      l.fimMin = fims.length ? Math.min(...fims) : (fimPeriodo(l.periodo) || Infinity);
    }
    LIC.sort((a, b) => (a.acabou - b.acabou) || (b.at - a.at) || (a.fimMin - b.fimMin));
    montar();
    setTimeout(() => fimDisputa(LIC), 300);  // parabéns (com confetes) ou "não foi dessa vez", quando um item encerra
    // controles
    alvo.querySelectorAll(".rb-modo button").forEach((b) => b.classList.toggle("on", b.dataset.modo === (ROBO.modo || "ensaio")));
    const pb = $("#rb-parar"); pb.textContent = ROBO.pausado ? "▶ Retomar" : "⏸ Parar tudo"; pb.classList.toggle("ret", !!ROBO.pausado);
    const lig = Object.values(ROBO.cfg).filter((c) => c.ligado).length;
    $("#rb-st").innerHTML = ROBO.pausado ? "<b>Pausado.</b> Nenhum lance será dado." : `<b>${lig}</b> ${lig === 1 ? "item" : "itens"} com robô ligado · modo <b>${ROBO.modo === "auto" ? "Automático" : "Manual"}</b>`;
    $("#rb-aviso").innerHTML = ROBO.modo === "auto"
      ? "⚡ <b>Automático:</b> quando alguém passar na sua frente, o robô dá o lance (melhor valor − o quanto baixar), <b>nunca abaixo do seu Stop</b>. Deixe a sala de disputa aberta no Chrome e o computador ligado."
      : "✎ <b>Manual:</b> o robô calcula o próximo lance e <b>você decide</b>: clique em <b>Enviar</b> no item, aqui mesmo, e o robô dá o lance na tela do Compras.gov.br (que precisa estar aberta no Chrome).";
    // resumo e atalhos do painel de atenção
    const ATV = LIC.filter((l) => !l.acabou), nAt = ATV.reduce((s, l) => s + l.nAt, 0), nOk = ATV.reduce((s, l) => s + l.nOk, 0), nPar = ATV.filter((l) => l.alerta).length;
    const ligAtv = ATV.reduce((s, l) => s + l.itens.filter((i) => (ROBO.cfg[l.id + "|" + i.n] || {}).ligado).length, 0);
    $("#rb-res").innerHTML = !ATV.length ? "" : `<span><b>${ATV.length}</b> ${ATV.length === 1 ? "disputa" : "disputas"}</span><span><b>${ligAtv}</b> ${ligAtv === 1 ? "item" : "itens"} com robô</span>`
      + (nAt + nPar ? `<span class="at">⚠ <b>${nAt + nPar}</b> ${nAt + nPar === 1 ? "precisa" : "precisam"} de atenção</span>` : "") + (nOk ? `<span class="g">🥇 <b>${nOk}</b> em 1º</span>` : "");
    $("#rb-atl").innerHTML = ATV.length < 2 ? "" : ATV.map((l) => {
      const txt = l.alerta ? "sala sem leitura" : l.nAt ? `${l.nAt} ${l.nAt === 1 ? "item precisa" : "itens precisam"} de você` : l.nRobo ? `robô disputando ${l.nRobo} ${l.nRobo === 1 ? "item" : "itens"}` : l.nOk ? `${l.nOk} em 1º` : "";
      return `<a href="#rb-d-${esc(l.id)}" class="${l.at ? "at" : l.nRobo ? "rb" : ""}"><i></i><span>${esc(l.titulo)}</span><small>${txt}</small></a>`;
    }).join("");
    aplicarAba();
    // linhas
    for (const l of LIC) for (const i of l.itens) {
      const tr = alvo.querySelector(`tr[data-k="${l.id}|${i.n}"]`); if (!tr) continue;
      tr.className = i.st ? "st-" + i.st : "";
      const dp = i.disp || {}, c = ROBO.cfg[l.id + "|" + i.n] || {};
      tr.querySelector(".mel").textContent = dp.melhor != null ? brl4(dp.melhor) : "—";
      tr.querySelector(".meu").textContent = dp.meu != null ? brl4(dp.meu) : "—";
      const enc = dispAcabou(dp);
      tr.querySelector(".sit").innerHTML = enc ? "Encerrado" : dp.ganhando ? `<span class="rb-g" title="Você está em 1º lugar">🥇 1º</span>` : `<span class="rb-p${dp.pos == 2 || dp.pos == 3 ? " rb-med" : ""}">${dp.pos ? ({2: "🥈 ", 3: "🥉 "}[dp.pos] || "") + dp.pos + "º" + (posOk(dp) || !dp.posQ ? "" : `<small style="display:block;font-weight:500;font-size:11px;opacity:.8">às ${new Date(dp.posQ).toLocaleTimeString("pt-BR").slice(0, 5)}</small>`) : "Perdendo"}</span>`;
      const passo = c.passo || 0.01, im = l.intMin, dmin = im && dp.melhor != null ? (im.pct ? dp.melhor * im.v / 100 : im.v) : 0;
      const prox = dp.melhor != null ? Math.floor((dp.melhor - Math.max(passo, dmin)) * 100 + 1e-6) / 100 : null;  // nunca menos que o intervalo mínimo do Compras.gov.br
      tr.querySelector(".rb-prox").innerHTML = enc ? "—" : dp.ganhando ? `<span style="color:var(--dim)">— em 1º</span>` : prox == null ? "—" : c.piso > 0 && prox < c.piso ? `<span style="color:var(--warn)" title="O próximo lance ficaria abaixo do seu Stop: o robô parou neste item">Stop</span>` : brl4(prox) + (ROBO.modo !== "auto" && prox > 0 ? ` <button type="button" class="rb-env" data-id="${esc(l.id)}" data-n="${esc(i.n)}" data-v="${prox}" data-tit="${esc(l.titulo)}">Enviar</button>` : "");
      const ch = tr.querySelector(".lig"); if (document.activeElement !== ch) ch.checked = !!c.ligado;
    }
    // extensão desatualizada: avisa e oferece o download da versão nova
    const nv = (v) => String(v || "0").split(".").map(Number).reduce((a, x) => a * 1000 + (x || 0), 0), vNova = "__EXT_VER__", vInst = r.versao || "";
    const velha = $("#rb-velha");
    if (velha) { const ant = nv(vInst || "0") < nv(vNova); velha.hidden = !ant; if (ant) velha.innerHTML = `<div><b>⚠ Sua extensão está desatualizada</b>${vInst ? ` (versão ${esc(vInst)})` : ""}. A versão nova é a <b>${vNova}</b>, com as correções do robô.</div><div class="rb-velha-bts"><a class="tut-bt" href="/extensao/baixar">⬇ Baixar extensão v${vNova}</a><a href="/tutorial">Como atualizar →</a></div>`; }
    const lt = r.leitura, ltEl = $("#rb-leit");
    if (ltEl) ltEl.innerHTML = lt ? `Última leitura da sala de disputa: <b>${new Date(lt.q).toLocaleTimeString("pt-BR")}</b> · ${esc(lt.txt)}` : "Última leitura da sala de disputa: <b>nenhuma ainda</b> (abra a sala de disputa no Compras.gov.br com a extensão atualizada)";
    const nomes = {}; LIC.forEach((l) => { nomes[l.id] = l.titulo; });
    $("#rb-log").innerHTML = (r.roboLog || []).slice(0, 40).map((x) => `<div class="${x.tipo || ""}"><small>${new Date(x.q).toLocaleTimeString("pt-BR")}</small>${x.item ? `<b>${esc(nomes[x.compra] || "")} · item ${esc(x.item)}:</b> ` : ""}${esc(String(x.txt).replace(/\bno seu piso\b/gi, "no seu Stop").replace(/\bpiso\b/gi, "Stop"))}</div>`).join("") || `<div style="color:var(--dim)">Nada ainda.</div>`;
  }
  // bolinha de conexão: verde = extensão ativa, vermelho = desconectada, amarelo = sem internet
  let conEstado = "";
  async function conexao() {
    const st = !navigator.onLine ? "net" : (await pedirExtensao({pedido: "robo"})) ? "ok" : "off";
    conEstado = st; pintaCon();
  }
  function pintaCon() {
    const el = $("#rb-con"); if (!el || !conEstado) return;
    if (NO_CELULAR) { el.hidden = true; return; }  // no celular a extensão não existe: o aviso abaixo explica
    el.className = "rb-con " + conEstado;
    el.querySelector("span").textContent = {ok: "Extensão ativa", off: "Extensão desconectada", net: "Sem internet"}[conEstado];
    el.title = {ok: "A extensão do NaMiraPregão está ligada neste Chrome", off: "Ligue a extensão do NaMiraPregão neste Chrome (chrome://extensions)", net: "Seu computador está sem internet"}[conEstado];
  }
  new MutationObserver(() => { const el = $("#rb-con"); if (el && !el.classList.contains(conEstado)) pintaCon(); }).observe(alvo, {childList: true});
  window.addEventListener("online", conexao); window.addEventListener("offline", conexao);
  // modo manual: a pessoa clica em Enviar aqui e a extensão dá o lance na tela do Compras.gov.br
  alvo.addEventListener("click", async (e) => {
    const b = e.target.closest(".rb-env"); if (!b || b.disabled) return;
    const v = Number(b.dataset.v), vt = brl4(v);
    if (!confirm(`Enviar o lance de ${vt} no item ${b.dataset.n}?\n\n${b.dataset.tit}\n\nO lance vale de verdade.`)) return;
    b.disabled = true; b.textContent = "Enviando…";
    const r = await pedirExtensao({pedido: "roboLancar", compra: b.dataset.id, item: b.dataset.n, valor: v});
    if (r == null) alert("Não consegui falar com a extensão. Baixe a versão nova da extensão (botão Baixar extensão), troque a pasta, recarregue em chrome://extensions e tente de novo.");
    else if (!r.ok) alert("O lance não foi enviado: " + (r.motivo || "erro desconhecido"));
    atualizar();
  });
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
    ${saldoIA()}
    <div class="pl-grade">${PAINEL_FERR.map(cartao).join("")}</div>`;
}
function saldoIA() {
  const U = window.NM_USO;
  if (!U) return "";
  const cap = (t) => t.charAt(0).toUpperCase() + t.slice(1);
  const linha = ([k, nome, usado, lim]) => {
    const resta = Math.max(0, lim - usado), pct = Math.min(100, Math.round(usado / lim * 100));
    const cor = usado >= lim ? "fim" : (pct >= 80 ? "quase" : "");
    return `<div class="pl-s-it ${cor}"><div class="pl-s-top"><span>${cap(nome)}</span><b>${resta} de ${lim}</b></div>
      <div class="pl-s-bar"><i style="width:${100 - pct}%"></i></div><small>${usado >= lim ? "Acabaram. Renovam em 1º de " + U.prox + "." : (pct >= 80 ? "Está acabando: restam " + resta + "." : "Usou " + usado + " de " + lim + ".")}</small></div>`;
  };
  const d = U.det || [0, 0, 0], pl = (n, a, b) => n + " " + (n === 1 ? a : b);
  return `<section class="pl-saldo"><div class="pl-s-cab"><b>Seus créditos de IA em ${U.mes}</b><small>Renovam em 1º de ${U.prox}</small></div>
    <div class="pl-s-grade">${U.itens.map(linha).join("")}</div>
    <small class="pl-s-det">Este mês: ${pl(d[0], "leitura de edital", "leituras de edital")} · ${pl(d[1], "pergunta", "perguntas")} · ${pl(d[2], "manifestação", "manifestações")}. Cada uso gasta um pouco dos créditos; a manifestação é a que mais gasta.</small></section>`;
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
    <div class="tut-vids">${video("instalar", "Como instalar (uma vez só)", "Do download até a extensão fixada no Chrome. Serve para as Mensagens e para o MiraRobô.")}${video("mensagens", "Como usar as Mensagens do pregoeiro", "Como acompanhar as mensagens e receber os avisos.")}${video("robo", "Como usar o MiraRobô", "Como configurar o Stop e deixar o robô dar os lances.")}</div>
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
function paginaCarteira() {  // Meus Créditos (só Black): créditos de IA do mês
  document.querySelector("#f").hidden = true;
  document.querySelector(".grade").hidden = true;
  const alvo = document.createElement("main");
  alvo.className = "pg"; alvo.id = "pg";
  document.querySelector(".grade").after(alvo);
  document.title = "Meus Créditos · NaMiraPregão";
  const aba = $("#aba-cart"); if (aba) aba.setAttribute("aria-current", "page");
  const icone = aba ? aba.querySelector("svg").outerHTML : "";
  const U = window.NM_USO;
  let h = `<a class="voltar" href="/">← Voltar para a busca</a><div><h2 class="g-tit"><span class="g-ico">${icone}</span>Meus Créditos</h2>
    <p class="g-nota" style="margin:6px 0 0">Seus créditos de IA do mês para usar nas ferramentas do Painel do Licitante.</p></div>`;
  if (!U) {
    h += `<div class="vazio"><b>Os créditos de IA são do plano Black</b>Os créditos de IA servem para as ferramentas do Painel do Licitante. <a href="/painel">Conheça o Black →</a></div>`;
  } else {
    const usado = U.itens[0][2], resta = Math.max(0, 100 - usado);
    h += saldoIA() + `<div class="ct-grade">
      <div class="ct-box"><b>Quanto gasta cada uso</b><ul>
        <li><span>Pergunte ao edital</span><i>¼ de crédito</i></li>
        <li><span>Leitura de edital</span><i>½ crédito</i></li>
        <li><span>Manifestação</span><i>cerca de 2 créditos</i></li>
        <li><span>Calculadora, Proposta e Fornecedor</span><i>bem pouco</i></li></ul>
        <small>Valores aproximados: um edital grande gasta um pouco mais.</small></div>
      <div class="ct-box"><b>${resta <= 0 ? "Seus créditos acabaram" : resta <= 20 ? "Seus créditos estão acabando" : "Precisa de mais créditos?"}</b>
        <p>Os créditos renovam todo dia 1º, e o que sobra não passa para o mês seguinte. ${resta <= 20 ? "Se precisar de mais antes disso" : "Se um dia precisar de mais"}, fale com a gente pelo MiraChat.</p>
        <button type="button" class="ct-bt" onclick="var b=document.getElementById('sup-bt');if(b)b.click();else location.href='/atendimento'">Falar pelo MiraChat</button></div></div>`;
  }
  alvo.innerHTML = h;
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
      <div class="dc-res"><span><b>${conta.ok}</b> em dia</span><span${conta.aviso ? ' class="r-av"' : ""}><b>${conta.aviso}</b> atenção</span><span${conta.venc ? ' class="r-vc"' : ""}><b>${conta.venc}</b> vencida${conta.venc === 1 ? "" : "s"}</span><span><b>${conta.falta}</b> faltando</span></div>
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

async function paginaFornecedores() {
  document.querySelector("#f").hidden = true;
  document.querySelector(".grade").hidden = true;
  const alvo = document.createElement("main");
  alvo.className = "pg"; alvo.id = "pg";
  document.querySelector(".grade").after(alvo);
  document.title = "Meus Fornecedores · NaMiraPregão";
  const aba = $("#aba-forn"); if (aba) aba.setAttribute("aria-current", "page");
  const icone = aba ? aba.querySelector("svg").outerHTML : "";
  let L = [], filtro = "", editando = null, cat = "";
  const semAc = (s) => String(s || "").normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase();
  const soDig = (s) => String(s || "").replace(/\D/g, "");
  const fCnpj = (s) => { const d = soDig(s); return d.length === 14 ? `${d.slice(0, 2)}.${d.slice(2, 5)}.${d.slice(5, 8)}/${d.slice(8, 12)}-${d.slice(12)}` : s; };
  const siteCurto = (u) => String(u || "").replace(/^https?:\/\//i, "").replace(/^www\./i, "").replace(/\/$/, "");
  function cats() {
    const n = {}; L.forEach((f) => { const c = (f.ramo || "").trim(); if (c) n[c] = (n[c] || 0) + 1; });
    return Object.entries(n).sort((a, b) => a[0].localeCompare(b[0], "pt-BR"));
  }
  function form(f) {
    f = f || {};
    return `<form class="fn-form" autocomplete="off">
      <label class="tudo"><span>Site <span class="fn-dica">· cole o link e o resto é preenchido sozinho</span></span>
        <span class="fn-site"><input name="site" maxlength="300" value="${esc(f.site || "")}" placeholder="www.empresa.com.br"><button type="button" class="fn-bt sec fn-puxa">Buscar dados</button></span></label>
      <div class="fn-st tudo" hidden></div>
      <label class="lg">Nome da empresa *<input name="nome" required maxlength="120" value="${esc(f.nome || "")}" placeholder="Ex.: Fábrica de Vassouras Boa Vista"></label>
      <label>Categoria <input name="ramo" list="fn-cats" maxlength="60" value="${esc(f.ramo || (editando === -1 ? cat : "") || "")}" placeholder="Ex.: Fábrica de Papéis"></label>
      <datalist id="fn-cats">${cats().map(([c]) => `<option value="${esc(c)}">`).join("")}</datalist>
      <label>CNPJ<input name="cnpj" maxlength="20" value="${esc(f.cnpj || "")}" placeholder="00.000.000/0000-00"></label>
      <label>Telefone / WhatsApp<input name="tel" maxlength="40" value="${esc(f.tel || "")}" placeholder="(11) 99999-9999"></label>
      <label>E-mail<input name="email" type="email" maxlength="120" value="${esc(f.email || "")}" placeholder="vendas@empresa.com.br"></label>
      <div class="fn-acoes tudo"><button type="submit" class="fn-bt">Salvar</button><button type="button" class="fn-bt sec fn-cancela">Cancelar</button></div>
    </form>`;
  }
  function linha(f, i) {
    if (editando === i) return `<li class="fn-li ed">${form(f)}</li>`;
    const info = [f.cnpj && "CNPJ " + esc(fCnpj(f.cnpj)),
      f.tel && `<a href="tel:${esc(soDig(f.tel))}">${esc(f.tel)}</a>`,
      f.email && `<a href="mailto:${esc(f.email)}">${esc(f.email)}</a>`].filter(Boolean).join('<i>·</i>');
    const dom = (siteCurto(f.site).split("/")[0] || "").toLowerCase();
    const ini = esc((f.nome.trim()[0] || "?").toUpperCase());
    const ico = `<span class="fn-ico" data-l="${ini}">${dom ? `<img src="/api/icone?d=${encodeURIComponent(dom)}" alt="" loading="lazy" onerror="this.remove()">` : ""}</span>`;
    return `<li class="fn-li" data-i="${i}">${f.site ? `<a class="fn-ico-a" href="${esc(f.site)}" target="_blank" rel="noopener" tabindex="-1" aria-hidden="true">${ico}</a>` : ico}
      <div class="fn-txt">${f.site ? `<a class="fn-nome" href="${esc(f.site)}" target="_blank" rel="noopener">${esc(f.nome)} <span aria-hidden="true">↗</span></a>` : `<span class="fn-nome">${esc(f.nome)}</span>`}${f.ramo && !cat ? `<span class="fn-tag">${esc(f.ramo)}</span>` : ""}
</div>
      ${info ? `<div class="fn-info">${info}</div>` : ""}
      <div class="fn-ed"><button type="button" class="fn-edita">Editar</button><button type="button" class="fn-tira">Apagar</button></div></li>`;
  }
  function desenhar() {
    const q = semAc(filtro);
    const vis = L.map((f, i) => [f, i]).filter(([f]) => !cat || (f.ramo || "").trim() === cat).filter(([f]) => !q || semAc([f.nome, f.ramo, f.cnpj, f.site, f.tel, f.email].join(" ")).includes(q));
    vis.sort((a, b) => a[0].nome.localeCompare(b[0].nome, "pt-BR"));
    alvo.innerHTML = `<a class="voltar" href="/">← Voltar para a busca</a>
      <div class="dc-cab"><div><h2 class="g-tit"><span class="g-ico">${icone}</span>Meus Fornecedores</h2>
      <p class="g-nota" style="margin:6px 0 0">Suas fábricas e distribuidores num lugar só. Clique no nome para abrir o site.</p></div>
      <button type="button" class="fn-bt fn-novo">+ Adicionar fornecedor</button></div>
      ${editando === -1 ? `<div class="fn-cx fn-novo-cx">${form()}</div>` : ""}
      ${L.length ? `<div class="fn-filtros"><label class="fn-busca"><input type="search" id="fn-q" placeholder="Procurar fornecedor…" value="${esc(filtro)}"></label>
        ${cats().length ? `<select id="fn-cat" class="fn-sel${cat ? " on" : ""}" aria-label="Categoria"><option value="">Todas as categorias (${L.length})</option>${cats().map(([c, n]) => `<option value="${esc(c)}"${cat === c ? " selected" : ""}>${esc(c)} (${n})</option>`).join("")}</select>` : ""}</div>` : ""}
      ${vis.length ? `<ul class="fn-cx">${vis.map(([f, i]) => linha(f, i)).join("")}</ul>` : ""}
      ${!L.length && editando !== -1 ? `<div class="fn-cx fn-vazio">Nenhum fornecedor ainda. Clique em <b>+ Adicionar fornecedor</b> para começar.</div>` : ""}
      ${L.length && !vis.length ? `<div class="fn-cx fn-vazio">Nada encontrado${filtro ? ` para “${esc(filtro)}”` : ""}.</div>` : ""}`;
    const fc = $("#fn-cat"); if (fc) fc.addEventListener("change", () => { cat = fc.value; desenhar(); });
    const fq = $("#fn-q");
    if (fq) fq.addEventListener("input", () => { filtro = fq.value; const p = fq.selectionStart; desenhar(); const n = $("#fn-q"); n.focus(); n.setSelectionRange(p, p); });
    const fm = alvo.querySelector(".fn-form input[name=site]"); if (fm) fm.focus();
  }
  async function salvar(nova) {
    const r = await fetch("/api/fornecedores", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({lista: nova})});
    const j = await r.json().catch(() => ({}));
    if (!r.ok) { alert(j.erro || "Não deu certo. Tente de novo."); return false; }
    L = j.lista || []; editando = null; if (cat && !cats().some(([c]) => c === cat)) cat = ""; desenhar(); return true;
  }
  alvo.addEventListener("click", (ev) => {
    const b = ev.target.closest("button"); if (!b) return;
    const li = b.closest(".fn-li"), i = li ? Number(li.dataset.i) : null;
    if (b.classList.contains("fn-novo")) { editando = -1; desenhar(); return; }
    if (b.classList.contains("fn-cancela")) { editando = null; desenhar(); return; }
    if (b.classList.contains("fn-edita")) { editando = i; desenhar(); return; }
    if (b.classList.contains("fn-tira")) { if (confirm(`Apagar ${L[i].nome} da sua lista?`)) salvar(L.filter((_, k) => k !== i)); }
  });
  async function puxar(fm) {
    const site = fm.site.value.trim(), st = fm.querySelector(".fn-st"), bt = fm.querySelector(".fn-puxa");
    if (!/[a-z0-9-]\.[a-z]{2,}/i.test(site) || fm.dataset.puxado === site) return;
    fm.dataset.puxado = site;
    st.hidden = false; st.className = "fn-st tudo"; st.textContent = "Buscando os dados no site da empresa…"; bt.disabled = true;
    try {
      const r = await fetch("/api/site-dados?u=" + encodeURIComponent(site)); const d = await r.json();
      if (d.erro) throw new Error(d.erro);
      const nomes = {nome: "nome", cnpj: "CNPJ", tel: "telefone", email: "e-mail"}, ok = [];
      for (const k of Object.keys(nomes)) if (d[k] && !fm[k].value.trim()) { fm[k].value = d[k]; fm[k].classList.add("fn-auto"); ok.push(nomes[k]); }
      const falta = Object.keys(nomes).filter((k) => !fm[k].value.trim()).map((k) => nomes[k]);
      st.classList.add(ok.length ? "ok" : "nada");
      st.textContent = ok.length ? `✓ Encontrei ${ok.join(", ").replace(/, ([^,]*)$/, " e $1")}. Confira antes de salvar.${falta.length ? ` Não achei: ${falta.join(", ")}.` : ""}`
        : "Não encontrei os dados nesse site. Preencha à mão.";
    } catch (e) { st.classList.add("nada"); st.textContent = (e.message || "Não consegui abrir o site.") + " Preencha à mão."; fm.dataset.puxado = ""; }
    bt.disabled = false;
  }
  alvo.addEventListener("click", (ev) => { const b = ev.target.closest(".fn-puxa"); if (b) { const fm = b.closest("form"); fm.dataset.puxado = ""; puxar(fm); } });
  alvo.addEventListener("change", (ev) => { if (ev.target.name === "site") puxar(ev.target.form); });
  alvo.addEventListener("paste", (ev) => { if (ev.target.name === "site") setTimeout(() => puxar(ev.target.form), 50); });
  alvo.addEventListener("input", (ev) => { if (ev.target.classList.contains("fn-auto")) ev.target.classList.remove("fn-auto"); });
  alvo.addEventListener("submit", (ev) => {
    ev.preventDefault();
    const f = Object.fromEntries(new FormData(ev.target).entries());
    const nova = L.slice();
    if (editando === -1 || editando === null) nova.push(f); else nova[editando] = f;
    salvar(nova);
  });
  try { const r = await fetch("/api/fornecedores"); const j = await r.json(); if (!r.ok) throw new Error(j.erro); L = j.lista || []; desenhar(); }
  catch (e) { alvo.innerHTML = `<a class="voltar" href="/">← Voltar para a busca</a><div class="aviso">${esc(e.message || "Não consegui abrir sua lista.")}</div>`; }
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
} else if (location.pathname === "/meu-dia") {
  paginaMeuDia();
} else if (location.pathname === "/participacoes") {
  paginaParticipacoes();
} else if (location.pathname === "/certificado") {
  paginaCertificado();
} else if (location.pathname === "/documentos") {
  paginaDocumentos();
} else if (location.pathname === "/fornecedores") {
  paginaFornecedores();
} else if (location.pathname === "/tutorial") {
  paginaTutorial();
} else if (location.pathname === "/como-usar") {
  paginaComoUsar();
} else if (["/manifestacao", "/calculadora", "/fornecedor", "/proposta", "/leitor"].includes(location.pathname)) {
  paginaFerramenta(location.pathname.slice(1));
} else if (location.pathname === "/painel") {
  paginaPainel();
} else if (location.pathname === "/carteira") {
  paginaCarteira();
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
ABERTOS_SEM_SENHA = ("/entrar", "/entrar/google", "/sair", "/tarefa/email", "/logo-email.png", "/logo-email-escura.png", "/asaas/webhook")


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
button:not(.olho):not(.cancelar):not(.sec){background:#D4AF37;color:#0B0E11}td button.vm,td button.az,td button.ver,td button.ver2,td button.sec{background:transparent!important;color:#B0B8C4!important;border:1px solid #3A414B!important}td button:hover{color:#F3F4F6!important;border-color:#8E98A8!important}td button.ver2:hover{color:#EF4444!important;border-color:#EF4444!important}button:not(.olho):not(.cancelar):not(.sec):hover{background:#E2C25A}
.olho:hover{background:#262D37!important}
.ou{color:#8E98A8}.ou:before,.ou:after{background:#262D37}
a{color:#D4AF37}.google{color:#1f1f1f}
.bt2{background:#D4AF37;color:#0B0E11}.bt2.sec{background:transparent;border-color:#323A46;color:#F3F4F6}
.plano{border-color:#323A46}.plano:has(input:checked){border-color:#D4AF37;background:#1A1710}
.lin{border-bottom-color:#262D37}.kp div{background:#0B0E11;border-color:#262D37}
input[type=checkbox],input[type=radio]{accent-color:#D4AF37}
[style*="#38bdf8"]{color:#D4AF37!important}
</style>'''

LOGO_ENTRAR = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAiEAAACQCAYAAADeHrt+AAC8aklEQVR42ux9eZwc1XX1ue+9qup1tCABAowNBowlIRZtgBdJ3g0xZvFMvMSOndjxGid24j32zCSOl3hJ4iWOYyf+4jWeRgtg452RHAxCSCzaWIMNBoQWpJnurv29d78/qmqmNZoRAiTAdt/fb5DQdHdVV9V777xzzz2X0I1HHQwQAXzn1c+dreO0V5O1ZAURIYykHlp00aaAGUQE7l6tbnSjG93oRjcmD9W9BI8h+kEYBMeBPk259GVhBIQkWGP3WZ9+ASAYGABleKUb3ehGN7rRjW5MFqJ7CR5DDPQDAKRjjTE2BHNkrDXMZKVjute0G93oRje60Y0uCDmywUzMDMEEh0CCBJS0TveadqMb3ehGN7rRBSFHNkhIQQRFIBKCiBnkOdRNwXSjG93oRje60QUhRyoGAQBapwBleAQAiNhYR3RBSDe60Y1udKMbXRByZEMBYCZiBpgBBrSOjelemW50oxvd6EY3uiDkiAeBLVHOhIC0K5XtXpVudKMb3ehGN7og5LBjDmZQ8WfKmf6DwZaZmRkUIAQzaGAAyF/bjW50oxvd6EY3JomuT8jUYAONRq+YPXsXAcDy5cst0aClDFYYANjcYA1BIJDJAR1rq+LcpCwDKAwqPmf57qMZ2xqMAXDXyKwb3ehGN7rxB7/Ydi9BFtwPsXb5MrF799Hc19eYUtexdWiuK13jSXcaJSEtJ4krLMMCIDAetqxf6krvrrjZtmeWnhXRQT6Lh3olAKC3YbugpBvd6EY3utEFIX8ooINBaPSKBoCJoIMZdNuq5x3LQs9lticz4QQCnsHMxzPRLALqxFwCUQ1AnQHOvNzZAtRioEVAyOBRAu0iwgPG4jds7X0kxR2lNt912us3NCfeCx7qFeidy0SDXV1JN7rRjW50owtCfq+AB0AY6hXobTARbCfo2HL50jOk5EUWdA6DFxHomYIwy/MEXEeALcNYwBiGZQYzYBmwhsEEpiz9IoQgCAKEIAgBSEGQMvttlFjEqU2I+UEGbmcWG4n4ZiXk+mdffN2DB7AkXUDSjW50oxvd6IKQ33Hw0Q/RmNdLnYzH+quX9NRjeq6xWC4EXgDg9HJJVAURUs0wxkJbWAIMwJoBAhOBmAhEDBZgEBGJcYwDAGwZAGXcCDNg85Z3RGDJDCElkasElCKEkYWx9gEGNgP4KaT91fxXbNxYpGcKxqabsulGN7rRjW50QcjvEvjgftFobB8DH1uH5rrSmbaCYS82jJcoSSeXSgJpapGkDAApwDrDECQILIhIuY6AkpS1zs09QQo2JE72Jyo8V4AIY2xIDiRgDCNOGZatIQYzkcnb8QqAledKchTBD03CjJss848h+IcLLr5xY/HZQ0O9srcLRrrRjW50oxtdEPJUBh8QjcY487F91eLTWIheZn6dq+SzPY8QJYw0tYbzShcCCESOowACIU4tA2gRYw8RP2gY94OwU1oateCWIOy1TE8XEh/jDEwAjNSCP2xBeyTsUbA0g4lmEfFsAp3AzHOYMMtVouw6AsYyotiCgMQyc86qOCU3SwG1Ah0DtI6t+W5KyRVnX3LrCFCkarpgpBvd6EY3utEFIU+Z6O+HGJjXS0VFytbVi8+SUr6dmfuqZTU9SS2i2DIAnZXasvBcKYUA0pSRWt7BjC0CuFUDN4DtFq3s3oWv2PTwZAv+9lWLT7MQW0FwcpYkiKw+ZdFlm3ZMfO3WobkuUJ1pPXE0WV4sCOdYxtkCdEa5JGpEhCS1SFKrQWSJQSCoSkkSEdAOzN1E+Lqw+ptz88/vgpFudKMb3ehGF4Q8+cwHrV27TK5YsU4DwObG0gVS0V9LhT/2HFEJIgNrWRMRM1i4SkjPFYgSC6P5Dib+X2L8UFtsPPOyDfdPeoyhXrm28Ay5s02YcbK9le5fIJX5FYFKQhAZa/cC9qz56UkPbtp3j2idVmMAmKrslwG6ddXiUwXouUR4mSQ613HE06QA4oRhLKfZ92NylFSOAwSxuReWvu6VnK+edsG1u4EsTXOwsuJudKMb3ehGN7og5EgAkH4IGswqXTZeufDEKqv3A/SmkicqfmCYwdniTCSrJUkMIIzNbwn4CUDfFxA3PPvi61r7AZqBZXL3vKO5NzcWG7tYhcQjP+Ztq889wzBfD2IPIMGMhwyLs8+67PpdzKD9xKUABgYyJ9VGo5dmz95FBWgq4u6V5x0dKyxjtq8C8MJqSR6VaEaSWgPAINOauJ4jEMbmboL4AtLmN+b3bW9zf78YwCAGB9GtpulGN7rRjW50QcgRBR95uS31NczWobmucOvvAuED1ZI6uhVoy4AhZoIgVSlJhJGxAP2Swd9MkvgH5/TdsruT5WgA2LatwcUizsyUX5/ixxKR7QQ+269aNN+m8gYQe8xEBDygWSw6EISwQO6oWvxkrAwI/SDM6816z3SwGbdfseSkxPKlxOLVICz0HKIkZcOAycuBXc8TFEf2ViIemHfJhjUAMNy/TK0Y3B/cdKMb3ehGN7rRBSFHgP3YsnLRYgjxxXpFLQ0jC2OsZgIRSJY9gSgxIYFWGxZfPuOS668rPmModystqk06QIfoBBz7HZdZEJEtjr+5sXSBULyemUokQGDc73rOOaddcO3uThAy6XcYBya2ACX9/RDzckBSpFeG+5epY84OX8rAu5jppY4iSlOrGQARsVLksAXY8nfYiI/Me9X19xbMS1cr0o1udKMb3Xgqx+9c7xge6pXU1zD9/RCvPufcDxLwEeVQpe1rzYAASFRKUkSx0XFqvw/Iz829+Pqbs4U/6+OSAY+GyYGHyKpbyOQshQWA0dHRo6SUJ1pL5wI0t1L1nt7y/fUAPoHl/QKDg1aVjLVaMhFIEGAsk9UhA8DatcMSWKFHWv4765XKi30/vFcIulUpWh9F0Q4i2lccKwclKv9/WwCSXGSrAfwQwA+3rlzyAq35fUz0MiUI2nCqU04BULksX5ck5gVb15z7PqL13ymAVlcr0o1udKMb3eiCkMMQQ0OQ1NcwN12+9FRP4qvlkljRDi3S2BgiIkeScB2BNDXXWE0fO+NV639VMCeNeb1E1DBAwzCzYIYkIo28RHfnzp21Ur1+Bmm8SCg6A5afL6Q8plR2IcfsyGgvAKB+HAFAqhXJjGywDBIkxrsS1+t1AgBBdLoQeGW9XoaxQBzHENK93w+jXxljbyGWP9ix4967iCieAEhMzsbQ0FABnDZcA+CarWuWXqQNf9RRtCg11hDIhpFJpaQ5JUXfvm3N0hebhN47v6+xtwBt3Ue9G93oRje60QUhj4X9YBDQT0SD5taViy4qOfh315VzWr42ABEIKJekjFPzYBjpj827ZMN/5u8TGACy1E2jSIEgX9wtM3txrF+gdXoRM79UkjypXHcBAFGcIk1TaK01EcJSqeQSyO88L2GtYAFFICEIMAZOZFzR+RpijgBErXZgAbgApOM4J5Q8548Z+GPfD//h2OOOv2205V9d9iqr//EfB27MwRGYWSJL1ZiC2cjAyA1X3nn1y34Sx3v/kkAf9VzqiWJOtWZrDJtqWf5pJOySWxoL30S9jRtyIGKBbnqmG93oRje68dQJ8TsAQAQRmGjQbr/i3H+olJwrGDSnHWoDgKQk4Sgh/Sj9XhDp8+ZdsuE/OWMPJBEsDcJmzEem5yAiG0XRqe128LG2H24G4epqtfw25bonaa3Ragdpqx1EWuskZ0mkUk5dSeEB8PYHIVIQKOuEm0lQpZGRAoCF4y+bBqBUqVQqSikFgNM0TVrtIGi3w4CZQaAz6rXKB7RJfvm+93/o2lbLfxczzyIiQ0SWmSUzU19fwxCBeahXnnbBj+MzLtnwWavxvDjhn9Yq0hEEAWbyA62VpGeXPefnW9YseUOevqJCK9KNbnSjG93oRpcJeSQA0g9BBHvtmmfVZ2D6V6sl+Zp2oK1lACBUy1Kk2uxKU/7rBZfe+D1gXDOCvnHNR8EkBEFynhB4mzb60mq1XAvCGHEcmyRJ4vxaCNd1Hc9VjmUgDCMw8+40TTdZw1uZ9ZUAsLb1IAOAcbQkLszZs3PylMp0HgvvyfUe4rtxnMRJqk8G6GwhxJxyueQKgttqB4aZNRGidjsgAI6U8rxytXJeyw//ruWH37KSvkZEdxbMCBGZPL1Cw/3L5ILedZsBvHTbmqXvVhL/SFLW4tiYKDFGClGruPK/t605d+68i9d/cHAwM3TrlvF2oxvd6EY3ngrxlN0ZF6LKjd9aOKc6TTUqJfWclp8ayyQEsa1XHdkO9K+S1L717N4bt3E/xACAjhJbWYCPdjs+S7niA9bYS1zX9YIg0ABiZEJQ5bpu2XUVkkQjTZN7QOJXsHwLufIaG7v39/TQnknYGXvz0LlLlMPrCYAURNravaYin33WS/cv0S1iZGRkppTyeEC+mIkXgen5jqOOV0ohDEMNIAGydBEzl2u1igzDaB8zvkGwn69Wqw9k12ZI9vX1meJcADAReEtj0fnSlf9ZKcnT/dAk1kKRAFdLUgah+Wb4NP3mRYs2pZ3VRd3oRje60Y1udJmQzkU+ZzM2X77oZM+VV3ienN9spwYgkgRUy0r6of5quFP/5aK3bkqH+5cpyr0xct0HEZFp7WgdzXXxfqnobVLIahInkdY6zMGH8Dyvaq2FtWZL24+HS677PzpNbpsxY8bI/ifEtHHTJrVw4ULTWbqrJDHBWgYJEEBMtmIk7/9WFgAkAE1EewHsBbAFAJrN5mwDsTgNwz4S9BLP9eakWsMa0wIQtdsBA6hVq5X3+kH4Jy0/+sTGDdd/ecWKFXqCeBXDw8vUGSvWXXfzN848j2Z6X6mW1atbvmG2QDvUpl5Rb+D7ubrxyoVvoIs2Bf39/WJwcLALRLrRjW50oxtdJmQiA3LLqsWnlZX8gePSqX5gNEBCSQghyKQpv3/+pTd8vpOVmMh+BEH8GmP1J8rlyjN8309yEMAAnFK57MZhFILwA0c5/71v3561c+bM8TuAQwHOxsSc+Xv3Y0K2rjp3CYN/BTCkIjKGd6VpcuY5fbcc4BOSp4aKa56zFzRWtdJut+eQlK9kpjcKoqVCCCRJEhVaFqVUqVxyESfJtUbrv6lWqxsKkFMAkc6S3C0rlw66nvhYqi3YwgIw1Yp0/FD/qDa9fOlJK9ZFXSDSjW50oxvd6IKQsYW6XxAN2luGlpxUKokfuw6dFoRGg0COkpKZ/SjWbzird+Mq5n4BDHKH0ZgkIu37/nHScT6npPPqKIpgrfXzRZ/K5XJJa73PWP4em+Tf6vX6tgnAY8w47ODnmYGQ26849znlsrzWGIZShGZL+1bimQteecPORzIr6wAmYu3atbRixYqxipggCC40jHe5jvtix1Hw/aDwMOFqteLoNE20Np+u3Fb6B1pEKTOr8Yoa0MBAPw0ODtrNq5b+iZL4GkAlYzkBgLIn3DC2V1Da6pvXuz3NAFa3aqYb3ehGN7rxxMdTJh2TiVAH7eYrlh6jgCtch07zQ2NAoJIrpDH8cGpt71m9G4eHh5cposHO9AsTkd7XbF5GJL/oOc6cVjtI84VbeZ7nGWOCVKdfTWP+/LRppTGhZ8F4FIv4oZ4uAKRW32d9+wVroKAEQaIdNDk8ZASYgR3TCUhyduRKAFe22+FLjDbvL1cqLyQAYRgkvh+kAJx6rfLReH6ybHR09C1EdGfOAmXurxjE8uFlasGKdd/eesW5e4j5fwRxzVoyYWTisidfGaL+/9Doff3AtgZnZm1dINKNbnSjG934A4z+fghm0C0/WVDdesXSdff8+HzesnJJumX1Un3HVefybVcuvf+m/1m0GMi0Dx1Mgsze3y/CMP5EmmqO4pRHm23dbPmpH0RsmTmKkx+12+2zO1mPwjPkqRbMTMws+/v7x86v2fRf5QfRVmbmZsu3o822brWDhJk5jJJdIyOt3gKQdaR9wPm12rbmvOdvW7N059bVS9Jtq5fGW1cvCe764Xm8dfXSrwDjFvbd6EY3utGNbjyR8VRIxxD39xMNDtqtq5d+v16Rfc221iASUkAQ4b5WYi5e0rvx5uHhZaroPFvoP1qt1tFSqm+Uy6ULWu3AcpYHsbVaRYVh3LYGH6nXS1/oAC08WV+YxwQYAGoM9e4HZg6nTXp+vpaIePfu3fVSqfJhIeX7XNeRYRhpZobjOMp1HQRh1N9Tq/x9AUKKlBIPL1O0Yp2+dfWS50ngCgLVLLMVREZKqqTavv+MSzd8puus2o1udKMb3fiDC8534ZtXLv6nX//4fN66emmyZfVSs+2KpbxtzdLdN608kAEZHh5WANBqteb5fngbM3OrHSTNlm9y7w2O4uTnURSdXrALQ+Opl9+9a9Rx7s1m8LwoSrbkrIgebbYzczXD7AfBf3W8R0xkRLasWvKSbWuWtrauXhptXb0k2LJ6abJ19dJo8+VLL+gyIt3oRje60Y0/qOjvzxbHrauWvObOH5zH21YvSbesWmK3rVmqb7tiaWvLqiUvAQDuPxCAjI6OLo3idIexY4uxDsOY40RzqxV+ajivcOHfYfAxAYhQ8V327ds3ve2H38qBSNps+UGz5be0ZW4H4eo777zTmwqIbF61pHfrmqVmy6ql0dbVS8Itq5farWuW7r658Zx52bXuF90nsxvd6EY3uvFExJOWjikqTG774blncGrXgWiasQAB1lGk4pRfv+DSG75dpBPyRVURkX744eZzyhXvKmaenvV2IVSrFSdN031JnL65p6e6Kk9L0OFKvTyVWJGitNf3o3eD+HPWsmXmlJm5VqvWoij+abs1etkxxxzT7izhLdJZmy9f8iHPE59IUhsTQZZLSkWR3lCZXl72jOXLk6LqqDs8utGNbnSjG0cynpRdLzMIA8Cvh5eVTMrfcB05wxq2YLblklRJYj+14NIbvj08CQBpBsFzSmX3h1rr6VrrmIh0pVJ2tNZ3hGnywp6e6qqCLfl9AyD5dzIFK1Ktlr6grXmlUqolhCgTEbfbftNxnJdUa/Urd+/eXc/dVwUALF++zgwPL1MLXrXhk2lqv18pS89aIAi1qVXVkube8B+JBi3Q3+0x041udKMb3fj9BCGNRq+gQdjmnvDj9YpcGMVGM4EqZanCyPyUTLt/aKhXLl++Lu8ey5KIdLvdPkeRvMJaWyVCSETG87xyEsc3jCTx8hm12s3MrFasWKEfyevjMTAQoqg+yf980tI8RMQ5GFHTarWr4yh9uRBih1KyTEQURdFIqVRa4ZWrq5jZHRgYADMTEXjt2nWWGWRD9+1RYu8ol6QCAe3AGM+h92xbfd4LiQbt0BC6+pBudKMb3ejGkV3PnugDDvVC9jVgtl1+3vOly2stszWGyVGCrLW7lMGi0y7bcH/R36RIJ4Rh+AxjaS2zPZHZxgBpz/NqaZr+MonDi2bOnDnamao43ADkqcqqDA8PqxUrVuhms/lsIZwfg3CCtSYAyFYqlR4/8C//Sa366t7s5ZaIuKiEuWXV0ud6in7ODGWNZc8TKor4zlEpF/3s5ut8YLwXTze60Y1udKMbv9NMCAO0bS5469Bc1wj7BUcRGcsQglgpIqPtX5122Yb7h4Z6ZQ5AKMMA7GnDDcd1ns7MPjO4VCrV0kRfW41LRxqASCKyvp8sSZL0q82m/ws/jL7VbPqvyn//pKYuij4yPT09t1mbvhREO5RSJQBOEARRT636qpe1/M/m10YCAPU1DA/1yrMuveFarc3HqyUpmUBhYk29Kk/r0ebvBwdh583r7aZlutGNbnSjG78fUZTj3rpq8Ud+/ePzecuqJXrL6iX6Nz85nzevXPrNztfkaQ8FAM2W/w2bVYK0RpvtIIoT9sPolpGRkZkFUDgC4IM415b4fvgOP4jSKIq41WpxEIbMzNxqtb/yVAAiBSMCAPva7XPaQbgvCKNktNnWbT+MmJlHR9t/lp+rKgDh0FCv3LhxobN11dLr7/nR+bxl1ZL0tjVL09uuWJretmbxouz16FbLdKMb3ehGN45IPGGLJ/dDYAB8x5XPewZTchOBelJj2VVCaGMfTI0858xLr98NZBbiBbMxMuK/s2da5UvtdhABgFJSAdgVR+FzZsyY8ZsjyIAoItKjrdZ7quXy54MwjoSqpEQgayGIYKol1Nvt5uvr9WnfPlLn8VjOeaTdfpkrnR/aLKCUFAAStuK51aq7qUgvFRVK21cuPEe46lpr4RnDtlqWyo/suvnpiS/EtgZTNyXTjW50oxvdOALxhO1yG/N6iQicmOQjlZKcnmrLYCKliCzjQ2dddv2uRqNX5ABEEJFpt9tnOa74fBjGFoAjhBAAdBylr3tiAEjwN/Vq5fNhQikJaZr3rQkfuO7PeM/mvzPR3huTKGgyqZ6/zNkCCzy5jAgRaWZW02u1Hyda/3W1UlJEhDTV7DpuCWS+wcyVgr0hguWhXjn3sk03xQn+pVqWAgCCyJiSK5Zt9+6/lAZhuyZm3ehGN7rRjd9ZJqRoMb95zeJFjpC/spaVtcy1ipKt0Pz0jIvXv6zRINHXB8PM1Gg0xMm9veJZ7fC6SrW8yPd9QyRsrVp2Rtvtv5xer3+ps3PskQIgPbXyZ4NQcxI8GO7d/unA3/GzaRBlIoK1NkzKM58jj1n82d09PUedRkRxtrDTk+6vMVbO3Pa/Xa9WXtdqZ11467WKarbCL07rqby7AHBZuXQ/PXT+deU9/uhG15GnJ9omjiQn1fbWlhbn/2Tb+nhgAF3vkG50oxvd6MbvHhPS29vI+phY+nDZEy5btkIQJalNSJq/m7Bwi76+PnOa77+/Visvard9AxDXqmWn7Ycrp9frXxoeHj4iAGS4ACCjrffUa+XP+hkACXZc/2Yb7PzlTFU+2pFOVQlVdaU3u2zaN3s71r/1DgBJ1rKGniqLtGFm0kn8zrYf/F+pVJIAyA8iUy4572w2m8vyEl9BBMa87TTnpT/zIWiQmQGwSQ2nnivPqjv2tYODsI1Gb1cb0o1udKMbR3YDScXPobw2JxIIT40+cE9NEMLcL4hgN69eutCRdGE7MMwAahUl4sR+74yLNt7I3F+wIIKIzGgUnSogPxJGiSUi9jyPwih+kK1+OzPT8uXLj0gKZkUGQP6qVqt+PghTToMd4YPX/znZZG9VuD3CGg1mC2ONlWSFVDUTNzf/AxFxo/HUEXDmYIhmzpw5ChZ/YY22QkpYa0FCCAj1hV//mkvFg0x9DcP9EPFOvTLV9peuEiUiNsZaA+Cvb/nJi6u9vQ3LjG61TDeeoMkYVPwUXbY7f7pXqBu/TzE0NCRzdpqLn4N1e+9g3TnbOP7ustRHfuEcyA/E+KuyJ10wGxIkglC3peLPTDahcKI/V62WymmaMglBSkmZ6PRvenp6dgMQR8CITBGRbvn+u2r16r9EsYYOdwY71r/JcrqvBOkQ2wz3WGbrOkJIwZEfJH98Zu9d/8v9EH19eEp1oM2dUmW9Xr4m0eZL1bInmZnDMErr1fKCWbOCt+beJ9kzMK+XFr11U0qCPgcQMUNqzVpJMU+1Rl5JBO6yId144p7fLP1HBB4chO38/25asBu/Z+yH6OvrM4UBJTO7+RyuC3+qzgrQiWn/pxAD/9jG+pFmQUCDfNeq80+OSW+SRHXLMJWSdPxAf+2Myzb8RcaUDNpCozDabr+87HlXx3FqmBn1WkW2Wu2re3rqFw4NDcm+vj5zmB+ADIC0/Hd6nvOl1DppGuyIHrju9eB0tEqkRI40wczGcYQUhFYQmL6z+m788WQPxVPo4SYANDo6Ok1K5ybHdU5MktQopYQ19qGqLZ2FOh7OHgQCD4C2zZurrKpd4yrxnFRz7LnCixNzQ3yied7ChZv0U20ByFsA0MA43p0ECPdjYGDwMRuvZUC5n4DBCb/pBzAIoqdm9RD3H3yTMTDhz8dbBVUc76D3ouOYE+9HltIE33n1y7w03vsJEvQ0Y6EFOOPwAEhFrkntb7bp9of7+rYnxXt+jxeog87RAwMDNDBwwNXmCb8r6HpGbljYXfqfOgCEiGyzGSxTSr1eG30GmD0i2gHBN3uOs8Z13Q0dr8/WyVH/U9Vq6ZwgDCMSQoKRgMtvrddp11N1PXpyQEjuzLll5dKBUkn0R7FNiaBIIGJrz59/yY23Dg31ir6+hskHm2i1/esqlcqSIAiNlJKkFGHCdnHd827HYW5IN1bS2vTfUSu7X05Yhc37f+4+vKU/ZJOWSEg1DkBgPFdIZn44aieXnPmam/4XAO67776ZJ5544t6nqqvq2EPbav1JpVz9VhAEEQBbr1UrLT/4+LR69aNjItX8fm1dvfi1jlLfibVJCCSJmGHw0vmXbbimeM3v5IAHiNDdRT91J+QMUFz79fPr048y2+tVdUKc2OyGMYMB1MoSoy19H6elefP71rV/30HIEQQ24sm2FOjeh2zNGGm13ukq90vlkos4yaSOjqMgCPCDyColf2a0/Wql4l1NRPHo6OhRUrm3VSul2Ulq4DoSrXaQtHn0hON6jtv9uwZC1BFFOH0Ne8s3F1RBeLUxDCKgXBIURuZH8y+58ZZsAmmYYhH0ff+iSrm8xA9CQ2BUyp4Ybfn/Mb2ndtvhLsfduHGjQ0TpSNN/a9mTX05YBa0HrlG7bn5fQiQrJJz9GJCSJ6Vl3tmOzB8tfM1NGwFgZGTPiyqVaV8ZHY0uJKI7O29+h2iIn+QHwjKz2AR8/7S2/y7HcZYYYwI/CBMpxF+0WvwlItqZnS9ZZtDtVzhXxanZ7igxN9WcuEq4CfObAVyD3oZ9agzgzONky6olL/Ec8ZpYc0JsJYMECTKwDAtAgo3rKYQxf48uXb+uvx/iUBmRYoHbsnLpq11PLNOpDi2TzKA7CSVJptr+9na94Z+eaum4jVcurJRSNQCJmTCcEhFZAgFMxCxAgtiyBAl2FJMxvHXeJRs++3iOuWXlkr/1PJqfxNYwERFRMYIMMQkAsGB2lVCJtneuvHXDpye7F0fNAgxzO0qMSVLWABMYDAL7ERzLaP0hiEKY2Wv54T85Sh2d6tTA5sxWzm+JDFCzBZhYMMOCIMBkZf4qA0bCwG5i3CME/7parW4kor3Ixev4Pew0/rsEQFqt+Ayp+PPGmLTVDjQAhwicJEmxdjie67xUS35pqx38X7Pl/5KI5gkhZjVbfkpEbIySBOyYU5/T/F28FkcMhOQ7Zisq5WVK0rNSYy0YlKTMgvBfAIBGrwAaBsgmIq35vVIaJsBIqZwgjHYpgX/KB8vhZEAcIkqbzfDPvRL9u4EXNO//hbPrpr+1JB1XkBLMNt89ZwDEGPugjuyFC/tuvAUAgoTPI2C1clBztFk14vt/CuAWZrYD4wN7DJA8WUAkFziJRUTp6Kj/CaXUFVprApCUy+WjwyB4OzJ2XBDB5OXUra1XLPm258hPaK3ZMgHML79z5ZITiDbc/2gW8iMWa5cJYJ0FaEm9Jt8Yj2hWSpIUyAQFOQK0llEpCURxuuyWby5YdObrNwcDg4fKiPQTMMhC8Et6KvJNe5sWSgJCCIAZZU+i1ba/Pat2yueBu81TgWnpYAYqlvjPq66aaSyDmSEEIEgABOToANYCJVei2U6D7SsXfmfuZZt2PBp2oXjtLVcsOYkMDXqOrAghIIoLwUB2fIAEgS2jUpLQbbt5YPmyzwwOZg0VJx6PAUUgCWYCEYggAKTWQILAOtr3e52CISIeHUVFKry+5DkzXNeBoIm7i+w+FpulIuNSKMiJCEQEmYMWP4gQRcmuMEx+ZYz9GhH9KDvck2+0+AcY2VaGzJscp+RqHbaZ4WbjgGw+Qh1mtq12YMEsvFLpma4jn6kNIwgCFkJIZjZSSmGMvQ9A8rt4IY6c0DDbMbMQeLXrChDIuI5QqbbbbNJexwxCb6PQgnCzGTzfcZ3z4iRJAehy2SNr7FdrtdpDOIxi1AKAtNvhm5TDX7fwwtYD19Dum/7WkHBcQUpaa7kAIEoKqbV9KIzshfNzAHLzmuevuPcnL1y1787/qLQDE5fL3jzBWAlgxtq1A3KQyO7Zs+fZcZxc2Wo9PC8HAk+m4ZftZxY9PZUfhFF0rVKyDECEYagZ/Ka9e/dOy0VR1Ns7lwGQZLvKj0yTiBxjrK5X1fQYdBEALF++7KlTCSQRhrE1xAhTbeM4sTqKjY4TY+LY6FRb8/BomlQr6nRR9f6cCNwYOjSBbaOxnfIFsRVERgPwjUaapMak2sZ+ZAxALad8PBUr51MlKlowAc0wMSZOjU60NXFidRAbE0TGhLExUWzTNLXJaDuNSVBJk3zu+ObgELHgwDLJADmGnuO6ojzq6ziMjfHD8eMkqTVpanWcGJNojv1IGwKaax9hqGaT9JgoggEU7GQ6e7rzh5CCIQAjUZwa3w/SVjswrXagix/fD0wYBmkYhkkYhnEYBnEYhmkcRUkURWkYhjoIxl9vrWUQHV0qOZd4JffqKE5+/HCrNT8f+11Dwid4Ts6B5HMAZiKoHIhbx3G8SqVSApHMgYUFEcdxrFvtIAnDMM3XFAsgdRxJlu06IuLhYVa/a5qfI7KYjO2OVi44msEvS1MLBrjkCgjCFfP7treRu6OOT938F67rSCFEIoRwgiDaTcRfKZrYHSYAoogobbbDtxCZ/7RUDlsPXGN3bvobIuG4JBRZa2y2nWXjKiGttTvTxL7i7ByA3Lpm8fM9ilcZ3Zy189ZPjgQP/hBhggfZhK8eGKC9K1YM6tEoOq1arVzhus4rpKxdvm9f+Iwnc6ATERfsjBLyc0SCmBnMNiqVyie6bvkyAFgLSKJBy/2g01+58U4wry17UgAwxjITcS8ArFixTj9VHmDWTMwkmaAAcplIgEiASTCRBEgKgkwSy0T0gRtWLT6qt7dh+/sP/dnPUzyKGS6IJZhEtlOHtGD34Vb7qVo15AoiCSZJIAmQyv8UyNIjDmfPBUAQQtBLAADbGoc83tZinc1Jj5dJSSQIMtMRjR0z+6Hi2BnDwdnfJw2TOEwQmsGGQRmPw2yYYEjAEIAdfzCsPQtjjMS4fk8ga0QpABAzZP7/CoCT/734f0lEquM9SNOUmy3fhGGYeq7z0pJ01u8bbb+pC0SeeKbrvvvuKxPxNGNssQ5aIYRI03SjH/hXANhZrVZKruu6yNLqhaiYABgAKQheEIQ+rP52tkH83WuxcUQmz7UDyyQAUlR6YaUkZ6fGGjAcPzSarb0CABoYz4u12+05DH6F7wcGYJRKJccaHqrVajtyFsQ+3pueMy56pNV6Z6Xs/AdU1fg7ruEdm97rkHBKEIrYWiYiYRnsSCGN4T2JNRct6L1xIwBsWb10uYRYxYw6oGK3Omv63rv+44HWg2sunDZt1vrBQdiN/z3nRMTB5corn9psNfeRoNO9kvzxyMjIM5/kgW6ZmSoV7+o0TW9WSnlEpLXWbNi8CQCWF3ni3GKfiFYLAYAh44QJoCW3fG/xaQDwaBbxIwqwBEmZZRgon6YJnDPRYxM3yVRbW6uq4yos/oYIPDDQ/yi2o2Spc3OaZ2tFdgX46FlPvV15wkoC5AiadHtNeUomZ+hYsoVl5mW715xfzzpY4xDMkkCDg7C3rDzvaAY/P4yMzTJSj3Q5sz/rd7Ynfa1spsTgaqUkpeeSU3KlLJekKjnCrVeUBPGMUhT+IZSLU5ZStJzvnIs/O39M/u+dv8upfhS7ZdCEAKCarUAzc2V6T/W/ms3wrV0g8sTGjBkzesCY5blKKOWUy5VKGcyR0clLp9VrFyuBxXEU/qlOk18CUOVK2XVd13McR7mu65TL5bKSirU1b502bdodT9XiiCcFhCwfWGcAMAn6IyEIxGRLJUHG8mYywa0MUG9fY8yjwjD1VquVHiKKmKHCMEqFkF8/jCyIJCLT8qN391QrX4q1NK0Hr6Fdm/7GEcJ1hFCAzWV7YOM5JKzlfdrai86+dNMGANjSWLpcEFYzY4a1iIXgKkg9FLfvfM0xJ11yCwD88rM4rTLt6Vc/tP6tJ+174MZQeT2VJAraQtCzXLf8o507R055sgZ6jqAFESUE+y3P8yQApbVOBInF7XZ81hjKznfCZMRwOzKjJIWyxupqRVaEk+2Wn+yUzNpiISQoQTkqyCZtIppsASURRoaFxF/ePrTkJNAgHzKQYrY8xoqMQZ1sPSWSck/6lNNJGkmKJql+40xKYHMgwshy0MyAJtApD1l9HgAckidMo1cwQK7k5yhHPA1AVNDMuUpy8kmHCAwWWDjFYD2uJwF4zWhLX5HE9n/ixA7Fsb08js3q0bb+CRv8bLfva/wBBKOgqjox5BjoYACKiPIfoZRSynEc4TgOKeUIIhL5BsRwHh0gRRhjTBBGqVT05dEgOL9wUu5ChCMXAwMDHXsasTWM0i1pqm9iY25l4KfTp0/fy8yqUqn8tlKpfLNWqy5ji/NMqj8VJ8lwmqY3G6M36VR/P03Msun1+nd+VwEIcASEqUUqZuvQspq14fIktWAwOZKQCvr53L7tCQ/1SvQOWeQ775YfvFJrzQCs67rVNNXrbrzxuq3Lly9/3MrtwuK91fLfUy07n4+0MO0Hr7G7Nv0NC+G6EBLWWs4WLrZKCsnMe1Pmi8+89MbrAWDb6vNeCNgGCD2wCIVAlS0eMGnyyrP77toEANHo7meFwb3ff3DDu58Zj26jXRvfrY9Z/GWvMuscJwpH42qt59T6NPxkdDS6gIjueJLEYAwAQojvh2H4UWbUACSVSqkahHEfgFsACBqE5v5+gS2Dv9161pLrSp58eRCxAaBI0osAfGn58nVPCSEb2xzQMQ5acE4EMpZNvaJqLaM/RMBfDG0/RBBCLJSkLHWbLwicdyskAj8VUwMVZKiCJxmgAFKANBF7DBLMUACbSkVRGNmXAPjpIR1kW4MJ4K3ML/GkRKp1DmOJAaRsOQWoOhEU0tT3iAHgtAt+HAP4q0OkCn6PtSGjAJzCErP4nma/zSPRLoBDAJLZktZMYJYgYiI4YMyo1yoqSS3iOEonbjyJiLU22nGdMml8jpmfPzCArkj1CMbg4KAFgHq9vpOZXwACE1weH6JMeTNSkQ8XS0Q3ALih4/edrxe/yxVOhx3xFjuo1A0XSyHmpJoZgEg1w4B/DGSpmBzg88hI9AwwzkuS1BSgX7BdtWLFCo3H6WPCzGLFihV6tNX6m1qt/PlIi7T1wDVm103vhRCOQ0ICbEEEspat6wgJYCSIzKVnXrLhfwFg86pzlzHsShCmW8MRESpgfoCZLl3Qd9Om/DinaWfGjyqzF5457eQ/YyJotsbbufEdcfjwTaRK05zAbyWe456sFH7Werg178lgRAoX1Wq1+iDY/rxaKTlEpIxhWGP/iJnd/OEnzNtOlDlV/kxkW2oRpxbMWPrr1WdOz6jep4R9Nh36C0n6obZC0Ou2X3Xe/L4GLHP/I44BBompEB0zhBp5TExIZkHeDzE01Ct5qFcO9y9TnP+duT+zKn+MY0BISxPOlRlslRKCiB6wzLcKIdRY6opIGMNg5pdtHZrrZt49Ux+bGUSDsOu/taSHGS9NtQUBbq4tISI8QMBNShERkPIERpNAVLonnPLzi2vCQ71yqOOHuV/wEUgFjtvDZ9f90b5vKL9/w8P5T/8yNTTUKzm3nH8s59TMCi5JStnZG6TQAzAzrBLoNTpdSOAlBF5EMAuF4LOj0C7UabzESjwvCKK3JnG8qVarOAA0xlM7YzoEo01Q8tylrVbwisHBbJ54/Nd0rA+KeLTsyoT3yuHhYZW7icr8347I3DPxuB0/R+SYeeX8fgCkWLsajUZxPMnM7tat7DKz6jhPebgByGTXPP/ziF2Dw86E9PbmH8xicbUiqOWb1HWEEyV2h7FyW/aaRmbhAFjl4oJyqVwOgjBmoBTHceAocWXnzv2xApCsDrv1ulqt+tkwJd26/xqz6+b3ChKek1X/ZffOMlvPFYKAkVTj4nP6Nq4DgJsbC5e7DlZbi2nacCwFVRjYgZQum9+7fgMAbPvB8qV3/qz3O0c9+6+fgdnP8ac9800eg2nfbZ+PiGpyx4Z3RHMWf7lUnr2Q2u1mUq3Vn5YQfrx3794LiGjLk8CI5A+RcyVI9FprVRzHkFLO37fPfzaAWwEQ8qaDFvy/YWwsM1SaMktBxwRcWQjgFx0l1k8eAqGDaxByxoIYzBl3AaukqKTafhjAaw8FxBwUCDCTKulHtWitXbtMrlixTtNYTU3j4Gxe/zK1HOvso3E0NUlqhZA6+/a5y0YulIHlmATdLCWdb+wYPS/ixIKIT2fVcxaADY2D3d/8d/UaPVcpcVKijQVIAGylIFhjtzFRTATY/B7sR8c9wsK8bVuDt00+v3Bmt3qQe5W56I7T32M0+IGW78z9otHYTkQNA4AHBwcP6foODfXK7PlrmP3u4WRvH8zdoxvbibI09CHNa9OmZZJhKQWMMWICEBFESLUWe6ZPn773IB/zawDXM/P/8/3wU67rvieO4ygXrBYLXObpkjXh/HMAq9BhiVCYm03FrGKCF1IOOERHk1F+NIsgsvT5I763eC0A83grQg71uMPDrJYvz473SAvyoZxTx2fQpk2bJABd9IQ5hPcdNuuKHHRyp7XEI7wWh2vdOgI+IYWZFS9mZDZDniuQpPrGsy67fle28xwoRFRgts+XmXrOVislLwrjtevXr7//8SC8fFDZkRGewdz8XKRJNx/4RbDr5r8tCfJcIGNAxgCIIwQR2s3YXrbosg3rAODW1YtfWFJyFQM9xiB1lPCs4YfAdPG8HIDcevni55OJV1r/9lk7bx3Yc/SCgUrlmOekM055sySw8/Bt/xwJWa3s2PCucM7SL7ulo84Rfms0qdR7ThBS/Gjv3r0XEtGthXPrE7RuZw9Ozf1p4IctpVTdGKOrFU9Zo1+egxBRvK7k0p1RhN94rjg5SW3iueRGkV0M4BdrZ+960pkQHjdJOODfiYgEZeUV2W6DLQOUaJMoQa/avOrcrxINritaBxwEtU052/AhKDE7F65s0cqqizb/4LkzlNUngek4k5oZAFySZBhoCfAubfHrO8zTd6zoa+gcwIhsonjkST1wkJYM9ATzjWyXJVAhy7dpbZn2W1xYl1ypwsi8EMCG3oON8nFQ9eKyJ5BqY4v5REogTuhGQXSWIADMIlNJZhqUTNTA5rqTyzw1ZT355PpIGIFQ6FwO/t7C7r+477f8ZEFVxNWnKfAxOtG/XfCqjfdM6l+Sm+T15a7B1w2dW66V6OmkcYplfawgUSVmYYFASd6VGHWXdpJ7iAaDTuBzsOdt7Lv0EHGbRCbr2A8ECGYmIYQFSHSAhImfSY1Gg3p7e4mIEgDvbbWC0zzPuzBJEh+Ah3EvI5UkCSzbs/bt2zediEYmLKbmEMdjMW9bZi6HYThLqfLRSeKbWq12y0HeSdm1JQNAM7Not9uzmPlUS/QMwaIGQJCiEcHq7krFuZuI9uXMDh7PZq7jvZqZyff9Y60VpxHhaGttCcAe15W3X3XVVfetWEF6spTI48seNETejsQCwL59+6YLIY62QjxNCmcGsy4LFsZaO+J56jee5z1ARKOH6bsLIrLF+5m53m63ny6Ec4ox5hgphTLGplLKXdbSXbWaey8RtTuB0ONlYtThXRCyQTs8vEzRSDgvThiUq95AWT5r7cBasXwAJk8N9LTawfNyq1olhWBtce2KFSt0Tjs91i9HAFjrnc/yqsfMGv3tL3bsvum9M6UqubwfAIH1HCEEodmO7MWLXrVhGAC2rFr8R56S/8NANUk4LXnCSY3drS1fcuZlN2woQIor5EqQnWaoRyPeNWv35sF9M+e+v1I99kV2+ilvIYDKe2/755BU1d2x4R3psYu/7JVnLVRBu6mrtZ7jK9X61Xvb7QuI6Nbh4WGVp6CONHPA+U5ld5vpl+Wyd6HvB4YISgh5bv6yDCD29wu6YLC5bc2Smx1JJ6cJW2sBy7wYAHJdyGEroX7s+cQDuApWSpAxfKO1fLyUdKzJbnnhocUMcgj2ozy87FcYeITnbAqgc8jjAiD0g6ivYW5efeZ0T5ZeS+ALdZqcaUFHE8FxPAEpCMZkZlPWUCyIm3Od396zZfWSYUFyiOj6mzvH2cGO6Yqygc5q44uUS1YNAxDTNCJzj7Vih+uI45KUmTKURlm1IF7AjE/lu/xJH6O+vobZOjTXZeIXxanJypizX4kktRZkfgmI50shAcoYEgIs54IREjB/cc/J9q3YdMD8cfW/nuKd+LSjPq4Unm4sp8wQIBAs4CrhxNre75Vmvv+0C34cF+/JTfbMttXnvdB18GdRalMCS2YSmX6YpbVgWPvhMy7b+OvCHmDb6iXPY6Y/pRDLrbXHl8qy5BvxKQAfmsj0cX8GQABg2+qlF1jQxQz7XGFwAkmqlx0FKXKzB8uIEwspTCiN+u2WVUuuk0JcOffi9avzMnjxyMxWHUBIHY8fEZFg5vGduBNbIo9z0M1TMBXI51MzOup/UbF9acFE50NobFdNREe5rns6gPXF5igIghONxQdBeWmwzc1aBVHJ9ZwoSr5Rr5evKVyom83mXEC9xffDl1nmpwmpq5bFrQDOmmzxHl8IYfbu3XuickuvD6LkAoY4E4Ry2fOEkJlRsdYaSZKYtq9H4kT/Kk3SH4yO7v0OEQWPZeNadG7ft2/fdOWW3xjH+hIGLZJKZKZ7QiBJEhjD0UWvvOSmMEy+u3v3Q/9FROFou/3yaqn05iCINQlSyJ5TkCCy1rYCtn97bKb7mBSwdJyvCYLg6daijwStsJYXAZgpACkIIOGAmcFgTlKTpCbcG4TJBrbmR3v27Boion2P47tbAGi3owuVEn2tdrCCSB4LguOVPBARFANapwAZ22oH9/tB9DPhyP8hop/jMJjdHRHH1Fkjdg6DTjCWwWCRagYJrAeA5QPLixIyHh0dfZZXqsxJkgQAVBSnRMw/6VwIH09UjjpGBvdfv2fnxr+uS6daYSbOP5Ysw7oOCUHUjMLklWf3bloLAJtXnnuJ6+C7llFKU04rJeEYyw9rzRededmG9QBwy9Dil3lKfh+MnkSzEWQEyRpssnfGzhvflc4+8x942km9yfRT3ywALj982z9HQtW8nTe+Mzl2yZe90lELpd9ummqt57gK+Ef79rUvnDGjdvPwMKsCaR/J2LRpk1y0aFHabAbrCbiQGSJONCzzopGRkRlEtK+/n8Xy5csFsonyBmZcxgDFqWUSeNadV5/iEd1dLAJPWtjODNP46DJlV6p2aH5NED8seWLAD3VClHtTEEu2HApJy7eORK88Y3Bw5dAQ5FTW6wdd8AmQ7nR6xPzXIOzW1ee+Vkj+WMmRz+L87DMdhjWpBlJk5cDMkCA4RDS75NJsRzlLm75+79Y1535BN4MBos3+IwGRaQBahLw2YvxEbDYme0g4D8Ga7a4SxyXaZNsEJhGnzAQsvOUH5x4HrH9gsuMMDWVdo9krLxagZ8cJF4yKdR0ScWJ/a7S6WyieXpQVcbGjZogizzfVuZ9UPdrVpF9TrzrHh7HNqKb81a4rkDTtb5J2+BEAcfGe2TkrZzmdP2Na+bUtX4NEhqwsA0IAWjOS2H6BCPcMDy2rHeuFn2amd9QqClFikLI1+bFoUharr2E2NxYvEo74RwAvqZUEwphhLQxbpGFsBOWJryLlJIjKjkOnOUqeZgy/8farlq6LIv0B6t10w6EwIkTEYzXN4yON8gWEAPeQGVAi4r17965PEnpYSnGMtZwAXFTQgJmN55W8KIxmd2J8Zj6uWq28feJFSbWBUgKA3cjMw0SUBlH0Pmu4v1IpVdvtgAHEOYjSB1sIN25k5/S58QcE0d+WS+40Y4HQGLBlG8exnoTonAHgIq/kXTTLmf3Xvh/9HRGtfjRNTseax/n+JUo6ny15zslJosEMa7IY35CBpbXm/HLJO//oY+f8me/7F1mLk6WUl7qeC9dVY7sxAtBqB3HJmEEAOyfbqBXHvu+++8pHzZ79UWv4HdVqeZqxyEGPATNbY4zOAedY2pQtHy0d8UrpOq885tg5728HwSARffNQgQgzU6ORsU4Pj46eXytVB4w1L3Y9B6nWYGZjjEmMMejQ/hEA5TjOiSXP+fMk1X8ehMnVceR/hIhueTxA5LAKvMbK+kw0VxDqxrIVJGSc2BG29q4sMTs4dlzHcc53XQcAtOu6lOp0p7XJ7Y9XD1K8V7dwx8O3/Wvguk4dmflRPvWzUZKIQM12aHrPyAHILZcvusxz8f0MgNi0VBKOYd4ZRnxhAUA2r1xyYbksV4LRk2prBJFkgCwbJuFCejPkns0DPPrrIQ8Azzj1LXrms99TYt1Oma3z0IZ3RtHDm+CUe6Tfbmoh5JxS2f3R7t0jC1esIP1EiFUXLlyYDSyFX0RxCgAqSRKWUhxfLpePy/PnWL58ee5dzzfFqQUIVgAaTMck+phj8BQIWRTkji92DCLO7X+moYIvBpF5mLLFz+S7EmIBlRP3f3fd0Lnl3l7YqbQfB+NB6BGYwUzo2E9bVy39tKPwHbZ4lh+aOIxMqjPRNhi5sReTyBYFFEkFG0ZGN32dEOD2VOXfqlr5iv/72YumjaUUpoiW0nnX+/3P1TJYSSEiayMisV5KgkBegpxdSSulmOGlemnGXC474HmcPXtZrmZRy0uukGA2xTd2lQBAm+5qPO0hBirFtaOiCofGhDo8pRJmFiCYRlu+MWFk4zAycRDbJIxt1PK1AWj0gPesLSY0mTTbWvuhidu+1q3ApO3QJC1fmzAyOoWMb1tzfv0YN/5Rveq8wzJsy9dpornw2ICYMJFzP0RfX8Pcevni1ypPXOMqeom1rNuhSazlnA3k/QzycsM2wQDihLkdahPG1nqOXFYuuT/dvHLpi4kGD2qa1261aCpFUq7+pUM16i7wy4wZM1pEaEkpsxmg49OJCEoJKAVn/+dYJe12ELT9ULf9MGm1g7TVDqIoils2F7rmrtefL3vePzGz6/tBG1nJdkEk2qlAgO/zcfPmJT+rlr1/YOZprXaQBkGgmWHys+s0aytGo06SOAzDIEi1ebZy1KqW73+8r6/P5CJKOtgiPK4Z9P+xVqmsssac3Gr5UZLtiDuFuzlTRJSmOmq2/Jaj1DnW4vuw9vg4SU2SJH67HcTtdpC020EShLEBaB8z64PJBVqt1jGzjz7mp5VS6UOWudpqB0kQBKnW2ubMVmYoyOxg3IwOAEwcx2EQBIHW5unlUvm/R1v+J4nIDg098nfPmEwy7XbwobJb+qWQ4sVpmsbtdhDk98zk11wx72eAx2mamlY7SKMo1o7jXFAqVdaNtFqvzQst1JMOQordCBM9w3MFGNBSAgDfQWmwMwMh4+DCWszLOVzjugrEdMP06dNH+/v7H9d55SIr0dNDe9LWHZfPmF4TRFaBmS2zLTtSCuI4Tsxrz+7d8NMMgJz7ipKrvmcZjk5tWilLR2t+KIpxwVm9N9yQg5RXuA5dzoxKqq0tdtaFPwWzBQGCnB53z+a/t83fDHkgmBmnvIVnnP4ez+p2Alj10IZ3RsHujaxKPSoMWgkzjqnVK1eNjPiLnqCqGZthxWh7kqa7HdclIjKu6yI1OGdszcoAIyKj7zbGtsAQlpECXCNrTste1v+k6kJMB1fNQIEzYTJIMXP+y9bvZcv/5rlSUdZD0cIyE0NaC13y6Kwe1/4ZERhT2Lnbgyj7mcEmGZkCpvQT0aDdsvonH61W5PsTzbFhJERjAxvMbAmsGWxyhQtx9iAxZeI+VWx3R1tpUq3IF/qt1heIwBiY+tprn5Tl/bfJzPlqKQBHo8Js/zfWBlwI4RhMYFaKYEiuAIDd846e+N1o+fJ1pr8fAowXaLP/tbAMMNFwX6NhCCxEB0AsdLHFHZtKcyJbmizYJYIkyt0/88kwY4kmGR/Lxx/srOQYikEyc7blDBQIEtCWUpt+aUaPeu6+ps5KVrP7kYNGzjQs46yPpEHYrVcseYHryv/HBrU45ST7LizyEmcCyILYZt1x2GQ/Oe2aSYIlEUQ70JqIe5TCd7esOv+ZAwPgg1X78OT6p4IUOfSxV7x1GxRAJSHEAdQCM5MxFsycAMC2XBmstRZEJIlI5QuizPE/CUAZY/e2guC19Xr5Pa120LbWMjO8YuHKDy2mWIiPNhz+xCu5y1rtINZa2/FFL0uVEFGnWLMACDJbIMm11uo4jtNapfKR0VH/k0RkGo2GOJgGg4jsaMv/VK1W+bDvh4kxJs3FuhMrkQpDOJOXkXntth9Y5vNYiPfEcWKRjU/JOWCx1koQhOd5PBUI2LFjRxUkVpY897mtth8Vj37HdbKcgftOkWoBigpHXNdaq9tt3++pVT7Y9MO39fWRmWpd7+iebJvN4PPVavkTxhiEYRgJIVQOeETH9y60QDwBRAoiojAMAsvW9RzvOyMj/lvzykr5pIKQ5buzCUsQnVgA+Fx0etv8vu1JpijnYu0gEvQMW9xgwAC0nYj4Fa94hXy8op/cLZDmXfrhD+3Zm3xWSRope1JUylIyeEdkqG/BZRt+2N8PsXX14td6Lq6wzDLVNimXpBOn9rdxoi8487L1NwHA5suXXuC58vsAlZIMgEx1o0EEEk7N3X3roBm5Z6gMQMw49S101Nz3Oka3NbN1H7rhXUm4Z5MV7jSRxkFgrZ3jeuqqkZGRxURkhoeHj2iHY2amGTNmNCWJ9a6rDMCJkGSs1meOg5DcV6RlR0HYQQIqE9SQZ6w9MRvR259UECKI7PhuG2OsiDE8RquT5n9LUvsQBItcZSoYECCWqWbLFh/+vyuWHjOwrTGpgZkQYmpajpA20WMOvL79AhjkLY1F57sKHwkiY8BwKVtM82OwUUqISlmpsiul50pRKUlRryoliYRl1nkH+1zUSU47NImS9PqtV5z7MhoctEWVxgF5Vk+LAxLRGbAxzAB5VPJK7s1RzG1mCBrrvkciZ5FefN9155Ynlur292fpmb4zlj4TzIvT1FpkehNLAhTGOmRgLfdDgHIlMI2DlGIupYOwOHvHxm9GoWQjCpz7tIBBtHvq59oWop/C25YBElnzvFAo8ZdSiDc83ExtDgbHGa2cQeOCQJq9i3p7Ybf++NyZsPQ1IjiWocFwOOtqI7MdK6zrCsd1hJRCSNeRsuRJ6SgSPIEBICIVx1ZXy3IWQf9jluqa3L23ViBrHmMymPcD3YxD7VnWP5ClcEafGZ0A8Mw0TccwTv6ZlogoiiJtrRgBgHnz9nvsqbAhLqh5ZlZRnLIQ4kK2/MkgiBJk5mmdl1XkSJQ6NGkEgDZuZIdJfLtUKs1vt4P2hPcCgC2Xy06tWnaq1bKqVitOvVbxpJRuzhTIzkW57Ye6Vq98sBUEfTkjIiZ5PmRfX58ZHQ3+pKdW+UAQxGmeSuhkW2yePorza+TkYDifD8ghohSAIwSJCWAw20QwTDQJm18AoGp12ntr1cpzWu0gIRKlDgDCAGy9VpHVakVWKhVRqVRkvVZRtVql2LgU35lzYCT9IEph7cd3+/5xRR+wyadLMs1mu79eL7+n7Yc6Z4RK+WNVvEfnmQpZq1Ucz/MKcGYmfFdXawOtdeR6zr/vazYvfSxmd4e33j5v886EU8cMs7P6yAc6mZKsQ+ToDGacLQBZqVQqAKQlc3tnuuDxrrNExER9Zv6lN7xvNNYLo9T0asN/3NyXLjzrkvVX8fAyNTAAZoiYGQ8wgzxHuKnmu+LEvvys3o03ZwzI4pc6Dl9OoHKqrRVTAJAJCjuSbt3Zs3VAN+9tEAiYceqb1azT3+uwbscgqx7a8M44enijkOVpUqdR21g72/XKV46M+ItXrFihjxQQISLetGlT3ujI3ikAKaWqCECSoFMnbsLOeuOto8S4V2S7IaMUkQQdBwBPdoUME2xxqmPluJTP2QQaGprrzu+78SEG/k0JIRlk8iwFEUhaw7ZeVccFht8zOAg7b17vo9hdAmBKe9A0B+Rmsla9DEnvcx3h2BycFsZdzIySK5U1/Osg1F+JUvOuJNWvCyL71y3ffJfBbSWFKgiGvOKDRZauIVh+G/f3i7zc/UA2QWsxGZFvwSI11hptvVNffu0eANuVyDrT5kyJSFPLQuDU5kM4I2cvxz6ncMo1gl7oubLOgC7gixJCWkvbZNq849ZnLigDZGzWQbdw6MxsewUBRGKqZ6fmlS2YijbWRUfRbPubwQrpuFN4szBx1qctZyGy97LJHAnLRHhDpvEr9A7ImIuMkTIAjM0PfVf4gCQCU8R/UqvIk9PUmjHgwiASbFUmRB1JYvN1ndo3a4uL0sS8NortJ422d7uKBBdK+PEBKIPQWhJ00W1rzn8WDWZC1QO+S308k5LXz4pJaJJDKgMdGIAiIktav6JWq1SMMUnHgssAIKUkEO0lMnflGa7ss51xEiYHRIVpn5umKUslXwPG8cZa6tAZGiJKiSjROtXAWPXF2G781FP9v6pXKy+OwrCzUofzHilUrVZkEIQbWn745cAP3+cH4Yf9IPougL21WlUVKYv8h5hZJEnCVtvP7t3L0/LPos70z8DAAPu+f4Lris9HUWqNNTJnecYEuvmXdfN1SRNwDzM9JKUs1WoVlxkFI0QdeolOAJMTctn1G+i4DxkA4qMY/M4wSniMTacx5ROVy2XV9qMbwiD8SOAHlwVRcGnLDz/U9oPrSqWSFEJwpzYIgDTGpNVq5agy0+s7WJX9wBcRmVYrfFGpXBrwg8jk/zbekyi/N9VqpUxEnCbp1nY7uC6O4zuUUrJUKk30mUHOjhGzNZ7j/XsQBCcODAzg0QCRw7bI7V8ZEz2DOS9FyMzC7yuYktyylqWUisG3tv2oArZMJKCZNx4GPcjEcUqNoV6x5FWNewDcs5/QbEVDZ23pb1h5yxVLbnIhrjcWYRjEr1z4mptvA4BbVi55gaOowaCSPggDMhkjAgghVdXde8cXm279FCrNWFCbduqbpQW7e7f/SyrdqrvzxnfFmbPqQtZJKxLkHuuV1JUjI/4rp0+vbjhSbngF0CPCtRY4VxsdauO6BL47f7gMM9PQUJ8kapitq+n/pKAXW8sqKxHgEwBg9+6jn5TKmOXFKDRWWyuRXSOmvEpjzGd9bv5s3vWj+N+jyHuLlDiOGRacp0OIZBAZK6V4+7arlv7nvFc07n6kyoUi7ZOXnpgpxoK946pzj09Te14YG5tjj7w9M1vPEyLW9pdK6stOv2jTnomfcfsV5z6HwVdKSdOtheFi/QUJrS2D6LmbF/zouDMJ909aSmoEQ+wv/8zfbwTgQFCVCLxlNa13HVoSxIaznrVgIrblkpJBoF8IYMPa5csEBtdZAFi+NvtTEr9ASYE4zRkWJislidTw/87v257cefWSUhxxvlPr8LPNKQoGyyl7x7gp6cyorQNFsQUVpAjRUVNNaNLajBHOejRmZlAAEQu2EPnCQLksxXqulEoRrGEYC1WvSoSh6QGAU9tn66Ghu6VlvlQbNnlllc1BgRUZMnwY2lwyv3fjdRNO5Xu3X7ns89rEq10lnptoa5Cb3hEBxrKplmXZj/SLANyBeb10gF9MCyABa61Fx+K4nxrJdV3KKfCpjKQoL/9PRkZGnuk6zvvDMDbjxr9j860RQggy+s7cyXPMg0KxYjtBV1oAAM5VjPkJFV1fHc/z3OyBtyi5Dtp+WO04H8PMx7bawYf8jD1xO8SbrJSyUgrjh9G767Xy1yfOfyNheDIl8deq1coL2m3fCiFEIdxMU53U69Wn+e3gz4iq/5xv5IqTp8HBQfO+973/PaWSN7vVDlIicopyfiIS1lr2XNdNtbkvjqJ/ch35iyRJ9gghHJZyThAmb1JKvR2ATNPUdpCN3JG6yQhazn83MIAOYKCFCF/oet7RcRxHyJZJm0vIuVwuqTCKvtBTq0zmGPyplh9+wvPcD0VRPOa1lbNYQqeaQXghM38G4/q3AohZvvNOr8X2c8xj/Yj2u6VCSnIcJeMo+TLYfKVer/2aiIK9e/dOg6QzdGw+5nnei6MoioUgkVsGmBwE6XqtMnu0FfzD4ODgnw4MDDzxIKSIGb/d56FWnmUtI58NwMI+CGRDrMOydheAF02xUz9siy4BjL6G4X6Ixrxe6gUwsK3BRZ3/4CDs8PAyddaKdb/e0lh0qQaNFgBky+VLVghJq8CoWWsNiB5lviuzTmCb1h/41evSWWcM8LST+syMU94iCCT3bv98TE5NPrTxncGxi75YLc04GzoNw1K5fKzryitacfxSItp8JIBIoWSuVqtrAKyZijEZHs5EiCSws6BijWVY4jnAmPHck1amy6Iz4zAOELPUPqS3I6GBgX4aHBzcvWX1ki95jvx0EBuTLyBM2fex9YrsafrpBwC8uTGvV0xcECYIPInHc90HTvx5aWei+dyyJ49JDRdpyXw1ZmEMIMAfOP2iTXuuvvpl3svbdd3IdRLbsE2e/sr1v9qycvEXqxXVH4Q2BZEswA2yNOdRZHEOgPsnMxVL4BoFq22eLuCC6uWspy1ro3Jq+VrLeDeyTAdNEJCs6O/Hp5evWGdyEzAQwd5+5cJZicbzsnQ4K2YCEVOWphxr64NO/cdj2NUQM3XKSTKUJDI2p+1ObhCnIYSTC1FyaxKROdV1ummBhQCVPSX9UP8mTbCWmW9ngYebLcQkeAsAUF/D3HHVuccnKS9mhlRKjN1tY0hUygLNtvn8gt6N120dmuvOwzxTPDVzAXn6RY09Wy4/94MG/HNikiDI3LmWAQiTdfFZAuDLk3UuZmZLzAUI6cz1s7VGADBae/tKJTI4iI8HM3vtMHwla/vPROI4Y9I0n/s7e9AY11GUJunqDpY8P6eUs+wgTwZEKPcsEdbatFKplKIo2pskyf+SENcz7K81nFFDvKfjc207iN5eq1Zmttp+0rGxYwDG87xSGATv7alX/4OZRW4QxplOZZucXi7f8+t9+y47mukWz3NPLNy2c/abwjBiy/gzZv7CmAN0Dn7abT7WInxd2w/1RGBnrbWlkict8+1S8Msqlcq9Ey7lDgA3jYy01pfKpW8opaS1Vk6w1ecMEAqU6YCnP5/D7XLHkRTHEMzsZqicUa9VqO2Hd9av/sF78+urOj63KKH+cLPVflG1UlnsB2HhKi4AIE4SQ4Szms3mjGnTpj3cAUpFxoIEl5ZK3oIwimKRMRhjX18IwZ7rUBjG7+jpqX6lY6gQzaRRANcy8wUtP/hmqVx+TRxFUcf9JACOH0TWUeKPm1H0KSK67bCDkMLcBwW/NNDBM41RQ+C7ftRTSaJketYPLvM9ECma3A+B2btoP9pxYIgAYO3abZTtqrdz77YGY6A/q6IZKNIqj3+By3a2k+vxV6xYp/v7Ic7o2M3ccvnilwpB/wOgZi1zLhB8TFyMICJypjl7tgwmAJzpJ/Xp6ae8mQB2H779XzVZWdq77TN7T1g25AhyeqIwSqu16rFhGP58165dZwJ46HCY4xT3sPP2DczrpbWz59Ly5Rm3sHbtWixf21E2WG8T90NsYx7VBiCwlUQwoKO3Ds11MbBd8xAI26a4R4fxHk6uCSkMOMe8j7nYbTLglObMEoN/NWiZQdt+Ir4eBubdStEca3h8ZwoS7dBYJcQbtq8899/mXta4aWioV/aOSynsJOg2T+oAbu1EArZPkuvk6drwPcZwaIwtgUkwwJ5LSmu+af4lL9/Q379BXJD1SkEHSwfm7WLrKv5hlNq/A5EqUnzF7qfkEtrWPB0AZm87MK2hncQqI61lylMSlIEnYgkIIAdvJpWbIpO0pBR1Y3K/ECaRld3Swlefff6xhOse7O+HmNfoJaBhEiOfW3LFsXGS5T3ypjrKGNxXYbEeAJptQyVHFb4j+4m1bHE1Fx58yAoCTOFtBpaF5y0R8bRE8hSbDpWn6VgwdKYZhQKzRQbkZW7/YPzI/COH7r/Me921+ybT9BAN2iSxs4QkP05Mu2MYMQC0A6PZmDXcD4Ft2zUNbu98Tmx/P4RX2bMxiY+6Wymanxprx3sswnDGxh2TjxOe1G2V9qsuoQniTAGEb2y3gx2W2AMgyMIhIg+AZOJpBPG0dhDNL3mls4w0iOPYdrilFnl+I4Rw/SDcI0T5fzoWTJpMI5unS0QnI2Kt1bVaxYmj9HIj6cPTSuW7JksL5aDAa7aD3jhJO3UdAMCu63hhGGyv3Vv5cs5i2Am2BYaZHSIaabX8z1RqlS/lIGSM/tLapkKI05vNcCmA6xoNiMLJ2yB6ebVcPiYIggBZtYnJRK5spZRkjYmiKHzNjBkz7mVmN2dReGBggAYGBmjbtm1y+vT6d5pt/+x6tfI3rXZgiEh2aCoo3yzQVJtrInFqHOvdBIrzja0F2BhjPQL+k/IKn4kGloV3FoN+JgQt7kgDcQcBP826bh3Awx33j5lZtPzgTdZapkz02iGFIlOtlFSzGXxt2rTqV/JU01i1WD7sJBHpBx544M00bfrZSqnTtNYFmBVERNbatF6reM128HoAHz7sIKQw9wEwbk08yaDZeGXIJVJusUvUxmoW9gEahC0o3bEY7Jv8YIW14SCesCgYkRUr1ulbVp/7Clfw99mizJY1PWoGZDKxKpFwetw9WwYTIpbTnvHH6fRT3+IAcPbc9q8mbt89fedNH9x5zDmfgnKimshstb46e/bs3TgMrnQT7+H4LWzgoBd7cJMFgM2raLdSBJ2pwEHg6dsxz8zff+Kd5P1H9r7ZwqeE99t+E0AQBNWc7ckMXC2TK162bu/m1Uv/ueLJz7Z9rTsmCmJmWy4rp+WbQQYuQm+D0eilydKDnNk7TunmTjnLtmt6+b/rrfb3jk4dliVN+6KaIABSt+X82TV/YGAQ8+b10vDwrv3G4fL6PbR27TI+VqZNbXQIpmqnPX1We0sAi+pYbmrCdS5FjoXDrASRzsylbCHKcCTBpOQBgLBz7md531bPFeeFkbZA9qxra63nyJlpqpcAWDMwr5fW5mBHgl7oOoQkYcMgKUDGdYRMEnPLMy+5fveERQcHeskcHI+OtjTVazmSHMuWcyZqnOpNawvkklXkEINsXvEDgim0FcSwRBDa0NvOuGT914vULDBerTOwrcGFfweZ9m3K7TkbIAQhUHIFs4k5lJakKel920p7Ma+X1s7eRcPLIbAWWN5ZUfTyuenWNT8akUJAGzIEJpvZ2xcSz9pUX6mnpwdtP8D+BWDFzhaWGdJx3U+SEGOUExXCI8p4/iIH6PtB0ZurWHgKFkAwM1crJdX0w3+qV+nBQj8wQU/BzGwnEoP54mPrtary28G36vXqGwoNwgRB5piKamTEnyckTk+SpNB0jI0zz3XIaLMK85Aux3LVIcQci02bNoGZZRRFP2n5waiUsscYU6RCiIiSaqVcbbf95wG47uSTNwlgockGurnEGMMdC/iYliNfiL81Y8aMW3LjtU7VLw8ODhbXQTz8cPDPbYRvk1JVjdGdTEhxjcc/e2BgP7teIn4j21QIwXb80rLdt2+v3Ldv38PMLNeuXUudJa+bNm2iIuXWDuJdk5C0sgAbZO0sAL/pGIM2DMOTCXReHMfFejYGMplZhlEyYl3xiSJ1M4nnh87N64LR0fanKxXnG2mais77RwSRagMCXcDMf3eoa9Yhg5Btl5/3dCPtLEvCetAyBeAKzro2AhAQUgukkukky+zZ8fSvYSvPuP3y85yErWtgjeMQU8qUACChyAWQCiYJI4WUAgC0YSpLYj+l+8+67PpdR5ryzyyD1+ltq5dcLCR/zxqUGGxApApV/+Qt4g8diGSMSI+7Z8tgCpDT84w+mn7KWwQzsPf2f9HtB34wB2x2HHvOYI/fbn+iXq9/tJjID0fcfNWZx1PqVssu67ZRwjWCSVrSgRGiqoTIKN6c702ZhEOKSMUsY1hzQvHMZDM7Zj5b/Pbcm69YPFKyUrDVnAAQVgq4AGkmK4TtcYQcCezus/smN7563ExI4QJKuRCMQUwkBBEM2K37xim0DMygu77NX2tDv8NxxEmJZlvYlhfN7UqevGD7D8594Txa//OtW7e5AIxlSrM8BnGuJTBZO5rsv3fj7ikZNkwwaRorQhmfnqf8blt/sHiUEmFBbPNsiOjswSKFnRIc24pikRR947KESVaUAqsUgVS2G57f10i2rF6yjojPG+/xnpmmKUkySWgZgDWb9t0jVgxuSrcOzXUt8BxtuMAHxICQArCMa4v7OwNASJC5fmjiWAOBbIdZ6n4xra5Ysy4mJ2KbpaEYLOiRUen+mbMclHI+IZZc4cSJ+c4Zl9zwdR5eprB2nS1A42Qxv297AmTC+scaW1YtZZspGJlBKsdIhdx2ytx5q9UikCAhRCcQyReOjBGL4zjG/j2kqZOi7/id6AAenfOS6alXy+12+MOeWvlfc/AwYfFwKH+MbSFGLIAJAC6XSsIPwv+r1SpvZ2Zau3atnKwNRbGTV4qe75U8iqI4xnhZKAMkjLHsQF6Vs77pQfLcAHB3y/fvdl13YRiGnWJMJ4dk8wHgnnvusYsWLbI7d+6sEdHpaZp2CmgL7QsFYWwdh77ZqYc5iFTggWbb31AquSt8X5uOtISQUsBYIyKKqCCDO/cI1Wr1cT1PIyOtPZmOdwyij91XKSVxsh+wJQDQmhe7nltLkjjMn538OnJarVTK7SC4Zka99ptHMB0zzEyjo7ii3Q52lkqlY+I47gAzoDQ1APjkZhw/E8BdhzcdI+y/lF1xcRwbbYRQgoGiZVXxVeVYOVnnFEBKSG5oGE1MpDLXRFgpyAEEU2bbIHPsbg2LggL3SkrE2vQD+PuhoV7R13dkmqUVi+O2H5z3dE7Nd5UUpUgbXQy2xwM+9hs5NrNQJNWjdm8e0GA4PSf18YzT3iJBwL7b/znikWuO27HJ+cgzn/vJT/DwsMLAgMXjdI8tLK2V9v6NCBckiQhc2Ky1mIVQJRJszH59UIgcBpNNmYVkwyB2UwNLgGMMQKCjIflaZYg1GBASCmwhQGxAJIgkOJUeOSrlfwfw9iPR8M5SUT2ATLGYG25lfg9QoQ1lQXc3Gr2i7/WN5tY1iz/lOuI/4lRzJ8BjgKUkGYfmoxu/unDd7t21QrybWjsu6MitPykvAuVTcAowBRApKkPGmtblAGTr0Nwa3NqJFuJZAvY4ZkxjoqqwUAwuEQGU0mwGyrnYtiAEmIriYz5Yem4URJXChWxsURq/v+OLtWQMpyl/EJnFedFqgRJtAcK5W4fmuvN6N6V4K2C9+unC8rPD2DLluy8AMkpsIoz9efGZfloWwpm6uzBbcOu02qTn7yexKCklxyp6aWw6OYRKkKx0oCNlQBYkCExgQpxYn6T4PDMIfeuYGrCHMj8MDIAGli8TlAFLAMC1a86vH8X2GRp8miAcD8bMzKCNPQZU1reIXRI4xVgwAyovWbaUlRKLrPrn4Ko2LsS8vN+iWYCLzsWUD5QvFelQmqB/YEME6qlXHT+I/teY5PVAOS1Ikv22wKRJZuucLYBLh2bEOo4UYWy+TEQ+Mz9y+wmi02RuINWxIychSIRRHFqIo9vt9tlZ5YUy2UKbFt9HaA1yHEfEcRKDyRQZ2I5roDK7ETy7E1RVq9XTLPA0tlZPZHQcx5Fpqu+v18ob80s15X0ZZlYriDRYbBKEFTlYcsfSiELAWAuEU25Is+dpYDwdAgD9/f1iYGBgRhAEz7SWTrUWxwnBVQghM6t8q3L1/TlJkhZ6jE5tTpZnLGUdtBuNBs2ePbs4xhIq+jd13DsiwYYZAuK6jqZ4U+kImZlp+nTa1/KDWx1HviSO9y/jNkanJERVWXv24QchmRcAmGhMCtiJqW2+PR4rQRwrt0K+CWNXZMys6KhIHuNxJjuksQzgyLeLJwL390PMrboPbNkb9lrL/6/kyVlRYgyB5GE8TrFaCulMc/ZsGdAMVtOe8cf2qGe9BSXXKe+45ZMfXHDhJz89PNyvKB/MxU7hcTdMYijXlSpKbUkAopjUxhkKyicZqPw+pshKGCVRpuzj8RFPHUi8+IZy4u3M5z1x8D3/47moGJuai3MqBBAgkFDlsbPp7W1YZtD1Dflta81flz05N06MGTtvkAxCbT1XPh9H00WLVqxbmV+gmHm/DGvHDEbygZ0hPXIabJ1+4MqFlX2pvABEFzHwXFh+mudAOUpBCIzRRDnOgbWMdmD2z19QTiobBmNqm2TllYRNIaQgWM37weiJD5F23RtNkjwopTiu0IWAILRhy8zzUCs/jQj/BwDC4EWlkixFsdEAKRDbkiNlGJut8V7eWjxLwtHEYEmisIfL+2pwUT3wyIxY4RybPYskGbBc2KpNdcWJSWSpCCq69xbPoyNJpsbePP8VN9wCANTAIQPiAQC0Yp0e/sbTS8fOOO6PmOwlxprzDPhET0npOAQSxUpIHdeZ0Q4t8usqchvbTuuVKc+hDVAt/wJZKn9skS0Wkc6fA/QBHa+jHDjY7NoLWa+VpDYWQRj/V6tZevecOWV/KgG8s/8uiDrPm4hkqx0EcJwfHoxByH9XlOmeyDz20WPnmCtwXYJZY7OSgqwCnCf4lQhAm5SkIjAzhWHERRqk0M9Ya8BExwDwiCgAAGNwbL1eKbX9IMW4C2sOpJRM03QzEcV4hObc9Sw1AoJ9sEOHxh2gAGBwuVw+6GJegI9WK57HnF4mpXpBqx0sIKK6VFJVPBeTUX8MoN0O9jvJToCpJvStzN5jTsws9se8cahI38RRzKRoCxHx0NDQQcdlI0sJ2ZYfbCXgJcWaVHjNANDlUskJg+D4Q2azD3mu58xOOjdYOOBHEEgI7Kevp3FvIjH2Cx6bXyaz/LN5qwebtXcBIOwTUnUxOAhLK9bpBZdt+GGU4KXa8P2VkpT54O0wWjos3EuGmDOxatq8d8gQWFZOfOO7F/zxnZ9mZmfFikHdbLY/12r5n8m7HHYKw6iwJu78+yGnhRg693kVQNZBMX+SCh9G5mJyzJYAYptvQwlTtpnOZf/c8Q+Ud04TR+q+EZPIqRA6YPvHTEFo9tNSNBq94vy+9aEED0y18GXVa/z+W765oJoz/LlAC5aKfQfI5oZ8NHvx7kkn3v7+8cV265qlb9lr5C3SEQ3XpddLSScRkUg12yDUuuVr02qnut1OdbOtdbOt05avp9xRJunU/TgAwG0qCWaHpnj88kUNG7+60FnwR9fuE0TDJU+AiHN/DQgwjOuIOkd03hirQ/wcY7lIJVgwWCkCC7pm0Vs3pZv+Y6ECgChNBRiqMy+Qp1SoI1FykBEyNn3wxPtDyFR3j6AV4jESAGwJZIUkwNKdeYURHeJIJSIwDcJuXXPu6449as4mx6VGtSRf6zp0EohknFpuh9q0fG2avjbNdqpH26lu+alutbW2BbArsDJ3rC0HAWO1ohTcTpQkobPdusDkAkUxrh8h4XklWa9VnHqtIgE2SZr+KI6Sl1UrpT+fM4f8Qjsw6YmkDk3i+8AAjJSSAPx2Wql0Z+bLNLUOgIj4zjvv9Ah0TF7xI3GgQylNotegCd8dE9ifzmMU2gkI4nJHigZCiFoHtqDORVwKAoHuLRbmg6X+Fy5cmPOLomUNTzyPwnWXomjyZ2xoaEgSkd23b99J7Xb4bRJ2U71eHZRKLgPQw8xWa534fhC32kHU9oO47Qdp2w/TVjvQvh8ayt04J6TXmJmRptkY7u3txdq1a/PrRbPpwOelKO1m1uKB/D0HXedmr11L2X0Wv+nYZB6wxgA46lDn8EchTKVIG2Zmjpizlh0H9i4tKhXYyURkY0RH/qXZZBMAjeXGOe/rmYvHbAeGMUlipAUleAJjeHiZOnPFups2rVr6Ema+qlJSzwwirQHK1PmHKTXD2arJUtW4fdfnXGZ+9/HPfvUXebhfEVHqh+nHlVLvTeMA7Xa0t1r1PtMhvLITdlCmQ4R0EHPPbLClZLMdD0PzuHulzcpAWADQ+W6T8z2WJZDKFgYS+d7KMJMoGhx1GnFNzP9D4IjdQztFA72CwVdG7zd59vU1bH8/xNxbN6zccuaS62pldX4Q6TE2BCChNaeuI5Yk9cprAHydBcf5rlwwSCA3SGMQLFjT9ilTfHb7qsVHWUHf9BxxQZJaGG21znZATGAFkOFxr1dCjnCyZZpyP4vMVCtfujnrPgDY4glYe+DxI08LToScejwLCwA9TxvNd2/2Z2lKr8vZMFkkYaUUIC2eD+Dbt/34ecdajs+NE2ZBeZUyQ/ihsWT5ZwCwME+xVMqZ6i4XwBRdfB+FwHrq55gJB/iEdIpB84dRFN51Y5OdJKQCv82o6kl8OSZLpQ2ANh63UJWPll+ulsRbEsMIY2NDFOUF+/sGUWZLK7IKBBQbN5okx1LYWR1ky10H2iF1pGJ4QsqFJ8wDY8yIEMhLUGEARHESPZgmYitgbnId52rPdbcdMss6ToXQBE1GscDde6jjdebMmR6I69ba/PHGZI6jOu+yTpOADnTMg9xR5SE6F8QitbBv3z7R8VxU9tfV8IT0FTcnpmkeIQrKYYxVyb+ThCAqlSbdBAoiMqOj7Qs9z/kvz3OPbrZ822oH0QQ9T2GX3nHveRzkdDwLnY0Ns/4/So9vrotKRyrxOAszUfdjlLL+o5MwmLAD+HQ+h4IIYKLa4QchVv9VatyPSY+MYS2hFbHK7gFpRSYx0nUpsUKcDsZ3CFzK/MshOcWbpKRNXNKOjYTlXKlmLbEEG+lJY6W2STxhgUmkGI3lznzxME8ECFmxYp3m4WWKVqy7bdvl570wgrmqVlFnZD0fSB0eAJL16ABgSyXHixLdf9qzX/3F4eF+1dg9yFtWLv7PXev/5M+mz/94262fElc8fML3o4eq1fL/I4K98+p/9eY8541vg3IuEEKMaKOv7qlWvz2VoKi4dta6fxn58UeEVDpBCiWFhc0rDlwgDW2mGxBMJLKKZElCkkhTa2mZIPoyM1ImOMy0j4BLEuK9sHDAgLBWOE6mAwQAK4VtB1ZC8Q4A6O1rHDavk2LdlcTigEx4x6wjZMaE5PlXBsDz5vUK6muYbavlx1JjfzLGdFF+XwhkLCwB7xoeXvb/xIjfzlcTzoyFUPwXnTl9mrB43bbm/Jq2ZnVPRT2v6euEmHOukHMnVFgAjufmjTxyG61OVJWkFnlh55i7FBEJKQhGPjZyThuGypX/zd9Os/kC/csksftI0LSxGY9J5Pb35w8N9co0vO8sR9Fx2iBhQAHESpHQhu+Mlbk2uzHLLbAOLQCVsa3+mK2kyDK6Bz+/nprkJB4Tgx/Slywqd8aBMIs8M8QEsnaMJZ8qUz8J9dzoFb0DDeusVF+s19RbRlupBiDyOpu8XxRbKYUol6REni/izMN37LlMNU9kM8CAUJKQ6IOw0a0WZVkomkBKA5Rt2pQU6A2BDZVsbio0GxwCKGeEEFtrdKvV8o8//vhgwoJ4SJ1P0zQVQu4HQEQHuwCC3VloGsYXvSniqKOAIBD5Tn6/tAczsxCCqtXymB2CyW/cWL6JaGy33dFKB8w2O5f891IAbT/0ZsyYYcd3amYiY4IJu/lHlXongpsRQfsxUdSRrqZJAIhtBsEyV8jLSYhSbpgmO9IkFoBxXddzHIU01bDWjpsS5aetteZO48xOXYhmnuSejul5qINBK7gAOuSsSG7l0MH86I7rxgA4f9YPv1nZ3Ms27UBm1nLQ2LJ6UUgQKQMVAlgKQiJ5y/xL1m/B70DkD4oGgHmvuv7eTWvOf5mIzQ/qVXV2y98fiDxWZiTLYJEul6XTDnT/gks3/H1WlrUcc9XSb5RK6vXN3VuC8Pq/oGcs/8ZRbfv0r0Vh+/JaDczM08IUK8sOXliIbgR5fa1W0MfMfwzAL6jPicdd8Kpr73ms12X7mvOewVnRYyIIjgWa0S59w6K3bkofxfc+7Kk1LhiMiXuaYp6QHk0GyrJd6vW/2Lxy6Q/KJfnKKLFJMR4IZI2FrXjizJl7w4uZ1J5CjJCVOGSbUxIA0fgYKk4hN0ezW1eZv69V5fOa7TQGkZezGlwQGp4r3Si29yXa/gyM28D8IINbFiQzQwCeTUL8kxCY0dkfp5i8qUhtLMcBJbrWiCnzc3k6RQNAIQ7dHD/9vmc7925zFD031WxyW3NONZMgetap+O2xkuk5JZcQhJZy8zLjKpLG4BeLLtoUDA31yoFtgwxkjuMmF+1PqM7N+79MnT7c+zBQrbLN58mCDTqkcWYtkx1btMa2jJLynZrlQ/ucQsy9dc3Si6oV8daWrxNkXkGiM6tVKUkRxbYZBOan1tptQuIhsNgH5ogkG8tCwPLHXVeeEafWdr4fBLB9xLwtT3i8Cs2VBGAU829m1WoPHOrcli8ONi/zNoe22GoBKJX7YdjOIZY1wuMwA/oDGBw8eE1++tBDxq1PSyZ+pxyAwFrbbvvB9WCYXIictwKCGFssCaIgHjoS/NzReJCVUApEvwUQF4u/YBFMck2YiHL9oZg9gek5OJi3XC+A0cR0uGUmRYImMDO8ezfXYYKvS1eVwjAac2wtwBARKcdxSGtzXRTHG5XAFku0R7CI8s+NIfDiSqX8oTCMdKeYlJlhrSWm8fMfZ8dFOhGA5cVNynEcCnVSPyQMkl9vy9QpeOks3bZKCXDEh8ysPGqzsgFM9CjLY15mWHVbibWNyAiCsBZWKIIDmsX9EJuOWygXPrjJAEBjXi/19n5gfEBuArDwKlN0bh07zsCRM7qa5IEkIrL33XdfeebMY06r1bxbF1583YObv7v05UT2inpVLW35Ju1sfHUgw3EIkxyz9jzpBKH++IJLN/w9D/XKRqMPz3bCb3gl+SdhnIbSneF4Yp+z4+bPfO3k53/pbfXKbHvd0Lnlh26//H+c2jHnNxP/ocqs80rCnVYzSdP29PRc0G4HH63Xqx+YKqe5n+FcEQNDBJwssuuf1eAvvOqt45PTcQslHtxktrA9Xua7WkkEZtueMwcO98MU937S7zownpg/MumYg+tNosTSFLtcAhogl/tTbV9InDF3eec0QSDWhlkKepcFfzdKrCUQWYu8HReJrKsaCa/DrCybRwbtzd9b+gwmvMkPjSUixbm1MgMsKAPncWI+nmr3C+f0XTtpP7b/+9nCaUFL/L0QhMwwb7wHi6MEktiKR/+MZ3XGNrebX777aOahXkl9DbNl5dL/dZR4bqp1BpPynX6tqhS37DIIew6xAoNt/qRznDJbtsNA5rPROwAu1iEi1tZO8Anp2CJOZdueleiavMIp6yMyltmZ4ikq0jEin/jpQPxLQuBQ9UnU29uwW4fmumB+r2W22ZiiMSaAGbZcEiJOzNUp83vOuvTGO6fcmK1a8pdS4gxKD/SWOVgTiDozt8XYItfpQ1HoFmxkyO3vZzEwkIGL/YbewAAGBgY601SPqdJOKZVVQub9WTpTAVk2/dB1e8cee2zY9oM9siD/xi3TreM4MkmS++64ffuFixYtSg/jvJ6zRGaf1rb4HhbjvWo4jhMw7PwCsBwstb127dri+T6uM/WT29gXmiqK9r/ZuWup/4ZarXJKqx2kY5ue/IY6jiOstXvTJP2Ler2ymqg06b1qNv3pzFRUKRWfIQqNSIcQjNeuXSsBaGYzQgcSxVSYtElDTwdw66GkopiZmu3gBB7HEJ2sj5Mjxp1HQBNyoNHVATnwPvBta7w2YCIpCJYtEwEJ9FE0CDs0dDIteuum/MI28EjlmoNTHezIARBuNptzHdf7BpjnB5rfVFE0tOC1N+y84b8XX8gzeFVPTT6/2dKaBMmJLMgjARBmMAm21bJSLd/+44LLNnyUuVeuXbuLnr0v+u9ySb42jEwMJlUpWcePy/9925e+/PZnLvuy3bjxLxzvtzf/5+idn3xZHAVNEM1wKscHM5/9Xr9+wstLUZxYJnojM/99Xip3YBPVyUSlmWGcmVojUxMr3gq7dSVmSAeweoxb33vcKzaFdNFYVTZPfROPXBxMxk7MVClP/uuMDekXRIO3bl615JuuI96Rak6QOU4SAJtoa4lpkSBQktpUEGUVXtxRAMSQTb17jI1Zu3aZBNZpp8QvdRw5LUltQmCZ51FAzLZckqod2M8suGzDRwGAc7OsQqFw8r57xD0zTrb+6I6jSCaezbvfdTJvRACJqZcwl0ompUh3iImL92XsRC5MbeyvZ/hlnNoPMeefmy/ncWJByr7BWpweawtiyKzgFcpYfkBrN5uVO5rpadezIkms7aDS99veP4KQeix3RmQJLEGEMXE0g03qTO6Yascp/qIyjzoZhEMw3eGsU7DdOlQ7BaDFUWRTEpTrE1gAZJQilcTmhloqXnVi3/pweHiZKkDd/kqTBgCu5RKQA45+sG7CLSryPlTQ2yJf+Iu+LYIVzOAg2YEBnrTdxSMxEwdPRzU6KuCYxtjM7Njj6YFDuKaFFoGITLPtP5CnMTQyt1ICgCRJwMzHznvmvBOY+d6CtZmEHSo2OAduqiZc+b6M7bEZS2bvC+NoL1uenl+rsSyPMSYhwtxmM35mfz//3wHH2n+d0HmC45xJWjeMe3fF+5m6ZdbyhNeYTI6wn0kbEUEqaXSo39zTU13NzGKCbTu2bYPcvr1hBHhWLuztFMPa3DhsUpxJwP2TsUAA2FECaYJFAK48BBBiiYibLf/M3PlYYH8PGukHoQHj3sMOQg41pLsr0fFRo1LSCdqQFYKksFnH1dnbdlGBNPfs8Y/3PPoyAMOAIiBN0/Kfz5xJo4fDovzRAhAAGBnhmSD/B1LSSZpdf+Sub33r1v855bgzX333vyz90xsf3ji08CICLq/X1YtaGRB5NEwSSMCWXCnbkf6HBZdt+BgP9cqBgQb3nr30G9WqfG3b1zERiUpZOn6kvzY/3fD2Mxoww8P9yvvtj75W8dRrgljG0ivVs2TzPm/XzR9oM3My7YSXeOC03GzGxyGrzz6ouVtxH9rt9oVCOm/TqW4rR3namN/Uq+X3Fz0X1q5dXmRLZxWknxAErenBorT5YM3enqzI2Qq2Rkx5DQYGBsEM2r5S/pPWtk8QZtqx5ungfPkqE+H5xEU/NS6MFPJVlKUaGffDWJs3eGPGuZxx/2M6AmawECTDyAZE+Ab3Q6zFMkF9DT0RrC6iTfbWofMdEvAsUSrGdxydr5xywkiEMaTZjLmKUKF7yWplOy9K0YnXRuoGULLTUeKYVI8p/kSSMoPwIiKiVDNnaQk2JU/KMLbrz+m7dndRmltkX0wqWeQVk4LGLPI7UhE0pU9IjjNIEBVNMAvxMxvLIOJUT3Mnr9ASNG4vQmNV5WPZNEGP3M2mkTeTI4/OAaNMhDjzRBnrfWekEE6k5X+c2Hd9yF9d6NCKdemElZII4K1Dc12QmJHpemgy6vRg50NZlkLAGCM7rNKLiy2QHnkLA621AEnq+F7FzlsqJRBHh2xjkKMpul2bsX44Y3oKZk4dx5nJUp8I4N58cZ6y5JcGyR7KJqf4jJ6enrtbfnC/4zgzOizHi4U0rpTL1XYQvmFwkD46MMDOFKyRYGYeHY1OFoKX+kFoMaHSZuy7evtX9zBzvdUO56ZaF3qiYozZcqUsfT/cMi0DIDJf7CfatmPevF7r++GxwH7i1ELvkZdgd0o4lhfi1pv4wDQUFdoaa7F8rNHdFOtvsU6Ojo4exYwzkyTBBDAFx3GE1npfnIQ3HurzddhKJ4vTOPXldycA9uS1iSwz7fOxRUJpYLyjIDH4olqtfGm9Vr6oVitf5nnpaZ037QkMQUSsVLSECCfF2tm97/++29q95dOo9sz+5y2rz30/ACzs29TcY+WlQWCu6ak7Csz6EAEIE7GueFJGsfnHMy7e8LGhoV5JvQ37qgVL/6vkite3A5MQkaiWpRPE9ivzL97wNuqDHe5fpmbt+9HXXCX+NIhtAlgHbACrYeExIKsjd33FWKtiMPtBsO/BzoF3MLyY59CXl0vuH3kl79XlknsJgRbnAEQAhOXL1+WiVj6pY3IHKEO6RWv3Jw9ssMQUtfQHS8dku0TYRqNXzHvV9fdaw1+SggQYaV6kIvJOu4K5U/DYSYIcSKgPDhaukjg+t7QgZsrU88Q253r3SNhdNAi7fGCdmSxVxAwSTvoM1xFVATYMtpN0ozioWRkAY7hIqY9/ByEJtkPbVICHBa+7dh8EbfDcrFQ3Ly2xYxweCj1T9i95a4FrM/C1TE6q2KEptpQY74SMKbUrRaOW8T4luVDWYuf+bG8hTAXxuJfIuDRIFEbalh951947ri850XMF5cJB4mwBkgwSqbaQQt/NDMJf/NGBTGJ/3ubdrZ3CjBNSbflRz2v1PMEkDjLEnCOfqlaqNHH9GrePz1HFoWZPMx0Jfp53gd1vN58hegVt+A35/EUH2TQSMzsPP/zw/FarNa/ZjOY2m9Hc7O/NuXv3thYEQfC0jvdIIjIE+pXrujRJitgJwkgrKf5yz57mXCJKmdnNGQnK/5RrsxJVS9J+0PO8MjPH+TWxE7QdFvH+lRZRFM0igmtzY8gOoAwpCELQPf39B69WIiI2xs6n7Jno7NzLOYCwzEpPnAqTxF4fhnHSaVKSf55s+yG7nndes9lcQkQ2T+EcEJs2QRERS8gLq9XyHK11XICf/DOt4zjM4FtmzZp1/xMOQrJz6c+wB/M9xbjJJ/Djgcw6u8hRPvTQr3cReIM21rT9MDLWGmPSs4/AeR3SuWc3avQBklXrP3CV2L15wJNuXcYJpyWXPr1l9ZK/JYCf88rr2kGiL235+pe1qlKcAxE+COtAYFNypWqH5hPzL9nwd4XobdsVS/6rVpV/GsY2AQGVsnTaofmPeTevfxcRbH8/aPaZ0X+VPfnGRHMChoM8p5/5gxqWqkSp/6BBdJsnSrWvzJkzx5/Yt2FyFmAgmziFOB6AieM4yFgpvqXzHhCBrxs6oUxEJxljDYGkThmC7X3Z7P9kMx400RU8o+Hz6cDqmLPvO/n92batke3e4/ALqbZ3ZXqfbMF/hF3qI+TeSEkxtgCOCQqMZQOgEpOoM/eLgUno5JP33ZOPI7owE3GSRG7yV7RgzQ5xMFnjtA7ktP+MRkQQYv/dawEiCPgFxo/DxGwBSonGXKNspmsh6Yc6gaPWdjJAYwjXMcQM6hDUFl47j+hAKFs6E9tkIhBB+zVGARhk9fTJ0zHZ3nrsQNTJRD7a5ZpAUgrqZJ3yCiqQIwna0gwMgNYOrD1gvtr0ioWSCGwtP79SEtVcCPyoQAi1abIKi7GFDvv7hRyByOCYhqaOQx+467dMj2aeLZfLNwN8hxDCw/7iWxlFUSqlePXeva0F+WbI7fBDohyAOERkW0HwZzNnztxCQm6VCtuyH3crQ2ydMaN2q2F6c4cmJDsBq78fx3GuZ6FONkEws1VSTSuVnVW7d+8+nYiSwqMp/9OsWLFCN5v+OzxXvSmKogRZVUsnI2FtbjQ0GQhjZmuMKUTBttCmWMtgy7XBwck3j0NDQxIAj/DIDKnUeXEUFSySwLhzsQVgkyS1nSwQM4vf/ObOu6zlDZWyR8js1zvPz0ghlFTOJwBgxYoVmpnVhOvuLFpE6Y4dO6pQ8oNx1kJ7rCKoSMfIrP7vUflSHtbFfu3atfmOhe4oaKZUWwD0zK1Dc92Mticws5w/f37CRL9WUkhmhhRCAjT3SVrLeCuzO3PmsVucEj6e+vdOEyAPEMyWkaY2LbvyM1tWLvlbIvDC3k1N6zgXtwNzfU9NKWtZT6YHycu7dbksVRTbTyy49IaPjAGQNUu+US2rN/qhSQksqp50g0j/2/yLX/b2TD8D2XvW0m9UKuL1mTslnLHeVEVHDMtkLaKSi6N2bvv3K6oO/qm/f9I86gE7icHBQcvMngDOSbWVAFxmSMt8e/GyYoEs46iZBD6pqIk3zAYk7gOA3Z3Nup7M3MsBmgNAEGlPqYNei8FBWDR6xYLXbdkHpn9RkkQuH6RH1PjgQLPf/PqDgYdFZtEnxikLEgxo1xGzHMIKokH7iuMWyuHhZWq4f5kaHl6m+P+39+XxdlXl2c+71trjOefehCkiSItaVDKgJiSgtbmpVZwQCJxbRUGqonWobfX7am3Ve6/9rNXWTg4VJ1C0tvdAALWIWr1JrUgmSEISEQcUhZA5955z9rjWer8/9j43J5cEEiCAuJ/fL78wnLPP2msP61nv8DzjTbnozevzDSvOPE0IenWaGV0UU3KPXoFAVpvpRejga3EuuT/SQf3a1gRYfWCBZo9EaKbvRonJhCAiZgMiLgt+mECmFLiwnisIoNvnveIPbu+PAE2/WCJNRIVia4+hE7EF91RP2WLnoe8d2i87ygBZAh+WfLLBtIAi9bdJPpTQqiXaWW4iqNDxm5bF47Im5hVlNMuuu2KhMzFRXMOJiaVq0aL1+c3jZx0jBb0j06VE+0HzLUf2Du7rbLAoumP4sXnKDkw9HebYuTRBS4zl/wwCX/SlZHovJw1Q4PnOF3ft2nVySQR4xp9scnLydySJsTjJ2Fq2xhhrjGGttZVS2W6UJInJv9JXx2CYWTQajZutMf/r+57PbHuLeK+w1E3S1Diu84xavbFqqtN5f6fTeU63y0+O4/jUqanuRe1OdL0f+J/Ic5Pj/qJq05EiBqznef2dTeh0OrsFUVxeMV2euyUiEyepkUqc0eb2nJI4uCURUMyshoeHDRFZ0XXfVwu9p9hCel7NjCQB4KI09MB1ftGiRbmFuZJIEDOTEIL6TQm7UZR6nv/7UZT+a69DdMac53fffXcwOOuYq5VSz9JaZ+hT7mVmo5SSnW68B8Zc85iRkJ3lS4UEfpJmFgSIXDOY+VTpzjrufje0pR/2Nkp5bgDB88tdvDlcBdCHi5ERFkTE84gy5hHhEY2kkz9+EzkDklB0H1hmpLk1ga/+ftM1S95JBF7wiv/dm+XpeZ3IrG3UlLIH78029VCpJDYfnbd89V8zQwwPt8zW65d8th6qy7qRzQEgDJSKIvOpueeteTvRmJ0YWarmuos/WwvkpVFkNQ6tT2J8H37OXmvL1f96MRElo6OHL+8+OZmcZBlPLwvCZJZrOMJZ3Rv83LmFi6wr3KcpKWaXO0GHgCQ1hS9As9l6/NWDEFtjmS2DA088+FwMF3Lug4auzDVv9j0pH8g7YgahO+AZGi3njATWS1Gomu2PBhQKEpaRweIDt99w1vMXvXl9vmzZKr1sbJVetmyVpuGW2Xjt4rMkqCWIjisIQNGJU5SvsS02Tg+8ejl5KsBQQtAMB5aDrxg9ErHg/Fs2W4utjhKyL6W3X8cERMRkHYcA8LeJxmyvsPaAF4syhW+U6Fn+7g8RlQzPth58bntv1jIogqIanMAnJAePhCgi218vPpNIEj34O683LmF5c5JZGKZeyq9YrJhFltlUEF18+3VL3koEO30dyz+brjn7mQPKXiuEeJbWttfyfLCE1SHHw/X6/XbUvWLCHgHVj5S75QPlpfTBRAj35/mOsPXeACDVqH06iuPdQlAvGtLb0bvGGKOUOqMxMPidKEov3ruXZ/VSInv37p0VRdEfen7wLaXUHF2axEynNphtLfQkM//X8QMDd8yQoiciyonE3wpRpLnK+0H2nNKJSKRJqo2xJwR+OGZZrLUc/yTX9kee77VqteC8JEl033M/k4T0eofvN2fHHXdch4FfSCV7JNKicKeFtTZVSh6Hrrxiz549gyX50r0/m7dvr3fj9G99z/vzdieyROT0ESjb9+egc87MNLlnz1c6UXRHGPqiJDHT9xERURzHXcd1/qTbTf6n3U5ftX1750nMPKvb7Z7UiePLjjvuhJs9z70gTdOkz1m+lwbKA98lBv5+YGBg5+FE46ef2Ufynt3SbDEAOBo/ztmmALkAGyXFsRn0KQDubbWaotmcPvHvx3EKAJSkqQawsNPpHNtoNHY8GiSklyecnJw81g2CVxG5nxgBxNN/71+v3HzD2YmA/ZwV7FpbyL+mmbFhKD666boltOCC1R997vCGneuuXXgeJXxTI1QLOpE2gkj2IiADNaU6HfvJucvX/J+egubmFUs+WwvkG9pdkwNALZBOp6s/NW/5mrcSgdddsdAJTkg+G/rq0m5scqZC+rrMz0/78zCzCQOposR+xfN2/dErP430CAp6JQCtFP+u5/syjhPteZ7K0mwHs76rNz3Hb9lR7OqJFrqOQK6ZXYdEnvMeEcX3Pk44x0xNa+4JTBKz7XYf/DYigLnVlKcMt+LN1535ISLx5cMPc5OO/D379SRHimdAwv53nOIDAlC8v9gVYEhdFH2eBMNf27xiyQpBuNWAU7A4hoifz+AXO1IEubYahd/IdHRr2mSwOKJzqFFlUNKlTPZqaTHDz0eo+5PmslvIblnB3yHCsxlsmclFT9iEyvZkMKLEMlmx6oDF6gASYsnq6aYpKoTKyBLBGs3TgnYHwx4UQmeOIOgi1C/KRpdeXYzY4c8wxxsCMAYwF1GispPoIBf6wa9rj1gnWt/uQdzlKvnbueFpKTkARhAkA1ISPrH5usUXgOg7lrGHGAEB80F2uaPE7DwvNhF0kK7hMjp0P7+labTbIDEd66A+AsI4unmYB3zO+kL5bC0gxOE3EfR1yWyb7HQ+PFCrfaTdiUyvxbRHSJIkMUEQnOb56svaxjs6XbrDshVSuqcpxzvBGIM0TU3f+46Y2TqOQ0map2AzOnMN6UVDiOimqan2FxqN+uvanSgjIrfvt3uRpjyO4147tgOA0jTVZZmHJCJSSiHP8/65OcDHJ01TMXOtaXfjG0PfO7PTjWyZyumJfYk0zVPf988DcEu7G19jrN0ui5bXk0nQeaHvPq3Tjc1B9hE9AbkiAawP3LT25vyUU06JO534z4nEN8poC88IRLhRFKW+7z+fiJ4PMt1ON07BCMPA95mBTqerSwLUf86Z67q1die6rduZ+livffwxiYSMlpuuwYH4pwC2KVlktj1XkDRiUd/7qlRMzTZYa/cU4+BcCDHILJ73aNSF9G6KPXv2/JaQ7k2+43y8m/GVoyXjnnfeD76Sa3s5EbEQzKBCCC7NrPUd+octK5a8hUcgFl24fpth+4ooMXfUAiUtsyawDn2p2l37b3OX3/I2Lj1ENl+/5DONunpDu6s1GNSoKSeK9Wd6BGRiYqny56jPBb68tBuXKZge+dgfv2UiZGEgVZKaq+blp1xy2st+khY+JYf3Muj1uTPz88vCBe25CiBaPzAwsGdkZEQANJ1qsQKLCz9SsOMIMPjOMy7ZFD14YcTRh2Wre2/zXs0BF+F7g8OWCAdouGXGx5sy2WFbcWxW1QIlGGweIF1QXhabuXvnTBeC0VhRXf6s89euM4a/4btCgDjjnvAjkQCxBHFCQN3zxBuUIz7hKvHZ0KePeK44j0CeNpwXxqJUjoP3t/ygkADFfufO+z/YhVIs4SDRemsBWHk/HYZebQMJTGSZ5dLIUJSpDdGr61BKiDw3P5V7xfeLubh/q32UmAMiL9z/gseBLr4zUT85sAKk+1zZqExp9erx5G7vEA690toi3wMNsJl+dqalz+3hGOcxjzflouH1k4D4fBhI4sLKoKetryxYAkyWkSsl/qAeyA8Frrgi9MU/h4F8A4NnFQTkEK370/9FeAcj0wCARqNsXrAHrf8QBKtYHT0u0mr16mlsX/1CbxyGiIy19n5qsIf12DKLgVrtH7tR/N+Neugycz6jZZWSJLHdbmQcpU7wfe/3wiD4XankCUmS6DzP8/J919uJM4As8F2ZpNl7G43GZuCgNgHMzLLRqL+j041ubtRD11qblefTm+f+WouZXitSSskMTnKtb3dd52BkrdDjJ3/6KvdqISXx56M42UdEbh8B6a+JSZVSz6yH/nsH6+HH6vXwHxuN8J2O4zyt3elOR2DE/mpl0TdGLsYngoOQPzM+Pi7r9eCmdqf7oXotcKlQTe7NoSznS6VpmiVJYoQQNSHEMSSE3+1GNooi0xcBEUVsFhkRhcy8D2wuPvHEEw8plvmokJBy20MnnrOpS0RbPLfwPiuyqfa5M+sSBgYG9jJjteO6CqAsCHwIQS98sBzkI0BAFBGZbbt3zw1r9f92FBZ1E0yZvRsu+8nKN3xu47deHDAzLbhw7ZeNpbegrJEjsLWWU8cRYOILMAbmiaVq/gXrfplkdG6S2p/5nlSBr1ScmCvnXXDLW3sL05brzvp0I1RvbHdzDQADdaU6kf7C6Rte+sdE4HXrFjon7EuuCn1xSRSb/vax/S+xonE0dx3hxrH57OnnrXk9NQsvlLHDbJNlZlq2bJnetm1bDUTLklQDvQ4QQeuJiM8991wJFFoam8dPrxPTc3TpkqAEAYS1vRc1Peobsv0b3+JJkLZkH3xAJQ7IMtjYw0nH9GHRm9fnEDSqjdHiEJFuZhRLgwWI+pQI979wiqYBh/5PkpmdZXtt1jNQKlZUUiTASWaSLDdJrjmNEpMkmYkZ0IKYiGCs5XYpcta3mBGkJDAKifWDQTuZ7amiFl43MD1jyFwzcyk0cAAJQVEXEkf5bYZ5r1JCzYwcEEH7rgAJmnjWG29u88jB3yGhv78mpa+rhiwXtxAzqHnIvG45zXb/rO6PAhLAUAsOeX/3WnTJclHDUupEUJGfs4dJTJsty8zU7fK/TnbyW+uBdBmcF13XpVYuSIHgaG1NJzJ5khodpTbrxialYr4hBKmeouj9YuSGwWyDzZtPdw/2zmuU8a6+IlTbt2iUpUv5o/X89fxBerobRUGBPfKgTI88EJGphcHFUZRsaNRDh5mzPhLQmw+R57mN41gnSaKNMXpGGoIAaCEobdRDv92OPzZ7sP4P5SbTPsBvTxmdnxvH2TcGGjVXSqmYOS+JwUyPHtpPvIAw8AQzvddae61XkJD8gAhVmaRy3f07gLGxMTs+Pi7DMLybgffXaoErRK/g+wASKvI8z9udKGt3It3uRLrTjfIsy2yxAVBERGyt1UKIXtt2z7sGRCSstY2SQ9KBEb6mZWYxe7DxV+12/Il6LaiVbcD5jMiFQqGdYo0xpnQ35hlzbi2zdV2vphy1S+fpKwaK9JekI9j8HZVow8RIr8qeb5ZSgAmsDcMCZ97z1YUhDbdMOV+SiKwgfM9REkSEOI6tAS+9++67g55OxVEiIHrv3vbQrFr9u9bmTzfwu93tE/SL/7l0r4o3vU7FU1/a0ppbY4DmX3DLZzXj7VISlCOU78kgjs3PBPPbAWB05ZAdH2/KhcO3/MTCnmuNvTdK7Iot+W9dzgza9OX5szetWPwfYSAub3dzDS4ISDvSXxi/bfXraWzM3nnj0z3/V+pLtUC+JoqMxkEUWUurq8xzhZck9tPzlq+5HABGRkFjR6bTQQAQhuECAE/P8ywFQFGcMBPfBAALFy60PREg6QycKgWelmaWAVZRYkBEP3i81H8wsTXMhgAN4hQgDbApVYWO6OU4PNyy4+OQ8y9YvTLJ+LowkNIyZ1y0yJoyIqGJoJnJmKIOSC9801PtgfUVY5ZHRsTcc1f/2DC9DqDYUSIAQXNxUzMEYC0YDNWLqxTiAWQJrHxPKcv2L4nwbd8VlgojxxyEnIo8sgHx8QAwNDR0v+vvtgMDRmbLhaM3di6PwQcJoffuo4UX33avINyuJBkQ8v5zZwa0ZmaW32aAVh6iRdtqwQzkxrIBw5RdZLkgTg2zYTzwi8oyrLbWgJGiiC4aEHQxFrK7J2cf9N1gLZO1bAA2VLhFpyBOwZxpw4alOEyp8iLucdYla6bAajhOzB31ULql6aYuQyoGxbkQMxSIBPXM1EDymFmuMoauAujjAzVpLIp7CWANQGvDGoCbbXUHAdwvaDU5OckAtNbaEFFvgdz/N08vmEcVjgMmQg4gA5CXdvcaQM5sDEBHXBfW1ym6s9OZemkcZ99s1EPXdV1VRiXsjOhPrzOmF4XR5f/PlFKBEMrvdJIPDAyE73iwdAAR2ZGRETFr1qw9Yei9LE3zd0oh7g3D0PN936P9BZ/TwbggCGSjHipHKduJkg8NNsKPKiGO6R2v7/O28B2HTpIDXa6Hh4fNOLNs1IKPTbU7fx/4wQBADvM0Ceh3SD6wswvIarWaw2w7BPsmgLZLKU15TUx5PTQAI91iXM3mwQkYM4uBgfDt7Xb8HseRqNXCA9yG+84HM4ivLetLrFJKDTRqntb5bVEn/f2BgYHvH64X0VEnIdNulmTXdGPNYDhpbiGIntaGe0qxVZxmVGA2/xXHScbMgbWcSZLzjjvuSUelVbdHQKamuhd6vnMjW32CQZh07pvQ29f9OZEMZncyJws8cT5U/T/vuP55dR4ZEWdcsPqTOjOvzXL7zSQzn8kz+bLTl6+9EyOgsbExOzzcMuPjkPPOX7M1yXkJ8qnXDQ+3zOgoqBEKJuBEW/Q22oGGUpNd85Xx21a/fmwM9q4rl/p5csyXB0I53I70oYpQmQAdesLLtfnk/AtXv5kZNHrkBGR6TqVUF/q+T+VNrKw1v+hOTm6YvvHKAkvDfFbgS8VgK4UQueYp4blrAWB0S+sx74xhY/1aoKQUFLpK+J5DrqNEUAukx4xjZ7roPtjhms2iHlIIjEaRiQbqyq35UtZ8KUNfSt+TyveE4yjyAldIBvzR0dN5Zkidxsbs+DjkGctXf8PCvERbrHaU8GuBUm5he+WA4JIgBYYrJDzPkb7vi5pSYm8nNu9asHztP4JEPlhX0nOFH/jCCX3hug6FoS8lgNMKD5wxe78OhaJDtx64QrpKuJ4SrqOEqySFoSdchj1o4dj4dJEpfWdWQ8nQE24jULIeKBkGSs0aUE6SmU4uku8TwDNbc6fLGYqXWS30lPRd4YSBVJ4rHEcJvx5ICeCQLpvSzUkAjUaopHIo9H2pQl+pwJNuPVCSgAEcv/Pg3xVcnzXgSCWp4boiVIpqSoiAJNVCX0pl7RGpRI+MQMxffvNPDWEoS+2XQdCBr1TgCikJkpkElT5uSpDwPeE0atJRAmaybT41b+M5bzDW3lkPlayV4w8DpTxXuJ4rFIGexMo7roigzWzHHbQABhv1UPq+H4Zh6Adh6IfFn9D3/TrgHHU5A62hPM+rBUFQC4Kg5vt+LQiCwHHdAd9zJRPXH8pxe/Lzc+bMuS8I3JdGSf4OIejOej1U9VqgfN+XfQthr5uEiMgJgsCv1ULfcZzQaHNLnuUvbTSCEeaRB3cF7m0Uyk2u77v/lGXJs7XJ/0xr/Q2GuE8I4fi+r3zfFwB0luVboyj+TBznixu14K+Kd6P1LA4oFt5/7Sy01jab+V4YLutSZg00/qIbJ29yXWdbvR7WgiDwy1oL9JEKS0QqCAKnUQ99Y8xWo/kVd9RqV4Pg+J4jwzBw6/XQCWuhpxynXq8Fki1OPVQ2oY+I0MBA+HdpkgwlSXyjEEI06qGq1ULZ54+m+yJw5LquatRDd6BRU1KKu9M0/8tw+33PO/bYxuaHSkCAo6CY2pNuDjlf17XyHtehk7Pcat+XQZya5wO4ozW3Sc2ShNTr9S3tTrRVSvlsY0xSCz1qd+NXA7j5ESQfvRYsPTUVX+568lPWZMKKmo63rYx33PrnLgkvBEmGtU6UcBb68mVxaq7G0MqLGABdtO4/Afxn75gzlUKHh2F4BIIuXPOr8q6jwvdm4747b3zJi9Ns37dPPM57wY7dWWveLP/S+WOw665YGEaDyX/U6865U538QHO8/ekFJpAJPOFEsf3U/AvXvK2nSnmkBKScB8PMtXYnekWSJJaIOAgDiuP4Wz2NESIyPDLSy6X/AcoduuuQTCxvOP2l39tW/v5jR0KGCrdWMK3auy//B21sDEuK2DILMsYIlxj7jh1M20f2YoRlBs07f83WLdctfk2c2LNyY3NhBaFXxyAKvQ9tIAh099hYQQJmpqaGh2HGx5ty/gWtm9ddsfAFfJy6MNf6AhCexZZOJCAor2ViLO8x1twlhZjgPP33BRfd9gtm0O3X03/snsy3a81pz/eEQWyMEQB+uX79Qgmsv9990Il0MqDEx6PYzmLBKSCKhnMCxwkrR6gfAoVOygGPb/nvhuT4zj3Z8db2CieLl1cq2GPmzQvPv+3eXrH1QVMNWkas+JOdOD8eoIwzLqzOBLHuGp/AP6LS3Xlm1stkJ6Vw7v5ENzJzGNB5bgWoqIbKc+My8b3zcHzS/5odKu8HY/CDqbb+F2tYG7YMC0tE1rC1k1O5Z4VcebDzPvRiBcsjEHTe6u0AXnvbioX/Gic8TIIWg3EqwMeC4Vggt5anGOLnWWbXmMRcPf9Vq9cCP8Dm685ct31X+nHLvVh2LxJkQSS0C9MpSQj3q6zPmoW40xGfjuL0eGttXkbLegrdhtlKUafth6wpeZjYsmVL0Wjg0K/SNPsUGIIIxrAlAWGZoJmNT2xXPdQxzPBp+dhde/defWJ91guzNLqQSDyDiE5lxmwhigpdZpsyYVeapHdZtpvA1KrXgwkisuPj45Jo2DyQV0S/4VtBusfF6aefLgcGBnYC+BcA/9Lp8InWtGdnqfEAx7LVcSfq3DtnzpzO/s0sjKSkbrSdUfpUnhVxN453732Qc/7Mtm3tG2bP9i7OdH4uMT0TwPFKOZ61BtbaFMBPkzj5URC4rX17d18zZ86czrp17OCZ+KcoTp9qis/0yq6yFOwy7IY+8naodFivLnI1gJfv29ddGCXJhWzxAmv56QCOlVK6RFQ49gIdned353m+VTru1/ftjr/x5CcP7CyPIx4qATlqdRc9VeEt1y0e933ZjBKb+a5ws9ReM3f56iaPjAgqmKgiIt3uxmO1wH9/pxvlruOoXJt7jE7PGBwc3HukRS6HuOlQ+MJE76/V/bEkySyUZzu/+u7e7be+MxTSq6F4qEsZDuSOQ26W44Nz86eMtFAW1DZbFq2mGN3S4kMRgJERiNE+0z0eh6RhmA3XL1niS/pTHU9dNm94a7bhiwtqTiP4z3pNvbzdyQ8aASk7PXS9ppxOR3927gWr3zQ6Chp9iKZ+PYLR6SSvcFz1tSRJYiJiKYVvDV7SaATfZmY5Oko8NgZ7643PPt5JvY2uohOznPOBunImO/nIguVrPjAxslQtG1ul8QRF7x5+hI4l+hfrdV9dGPrwj9PdzHfqgvOYtat46vTla3f3RySGh1vmcTxFBIDxG4Ie8e+/J9Zdu/DEkESDJRzBrDMjugs2vfReKu3seQQCY/s1Wio86Hv6gMWMmZ0kSZ4Sx6bhuo4Eck6sTQMpp2q12q8OjOCNy+HhYfMIjOOQO/qel0vZZUPtbvRd13GHsixL+utUHMfxdJ7f3GjUnj+jRfgBf6vb7T5ZKXWs1tplZpsyZ8rW7xscpN193xFHWnPxIOd7v8hRt9s92Vo1SJR7mkgo5twYEyVJsq1HxABgYmJCDQ0NmYdrsXJUSMjExFI1tGyVuf3asy72ffpSmhlDIMGM7ZLd555+4fe2jYxAzJ07TsPDw2bPnvYC11PrAShjbD7QCJ2pbvePBuv1qx5OmKffTbbdjT/WqAVv60SpYZvL7r037dq1+W/rQji+hWQU3X/EXLTWtrvm6nnLV1/a197Ij9QLbMMXF9S8gWBFEMgXt7v6gAjIgSSkGMtUR191zcY1b+ipfj7UxbHnSdDpxNcFoXdeFCVtIUTNWHPnQL12BhFlzEyt1rAYHm7ZzdcuOdfzxQ1JZowoCqA0W/rdectvWdNr53ysX14jIxBDQ0vF0Azhq5VbdtDQ3BOYHsZCPj7elMeXxznUZ1pFLYk5nHug1WqKJopOnEMS2LlN6ie5PAKxcmipuJ8y7VChy/NAv83jTdmbh5V957Fyyw4aGl1lHug+YgYdXIr9wX/3gN8/fgc95LEf4rtDOw99XXv3Q//3+s97JVbZsYfhdcQMsXJ0qXggAj4xsVQNDa2yPeJ5v7mcObbhlj0UUSmf2Qd6T5uj7bNVEoT73QsrV67E0NAQyrSBfQR/S/Qi1w+WXsd0HcbhzUGn03mSlDKImS2SBL5fSNInSULG8/Lja7V7ex0orVaLms3mfoHiso4FACYnMYtE92dKqVnWmpx5uoPGeJ7vpFny5YF67ZIHIw1953tIn5xxHpfNYhts+6MYAGjlSmBoqLylHsb1YGaxcuVK8WCkok//wz5S991RjYRsvfYFJxpKNwhBJzAjD3zhxF39R/MuWntVzz58v3ttd6JWD4aiKEld13GTNF0/UK89r8yPHXGRYY8ZM7OMkvTzoe9d2ukmOUjKfT/+zJ7dWz862609Se4v/AXArOs1pdqR/bbnzTr3y6tvyh9q1OF+c1Kmb+756sJwn3Wur4fyRTNTMDMmUQ80lJpqm8/N3bj6TXj4BEQQkW230/lC2jXGWAZgarWwHnWjsUajNtojfL1d+O0rFl8Z+vKyKLWZ55CbpnbLPPNbZ9Dje4f+67GrninX/gjdZxUepWsI0OgIaBQARkeA0TGMlimV6jo+ouSn5/ZMaLUwkxQc6XowNdX5uO97r0nyPAYXDr6FEh6xkoLZmnNrtdradevWOYsWLcpnjmfLFjjz5lE2NdW5vFYLP92NYoP9yqFgZjPQqDndbvfyer3+2SPZRPcLoLX2nys/BmauxZy3QGVx60Oa88eUhPQTkc0rFn/F9+WrksTmYSCcTmy/O3/j6hf1XroTExNq2bJlutOJLvED/4tRFOXM4CAI3DzLX1mr+V870mhI7/Pbtm2rDQ4e86UgcM9vd5McYLFj7Z/ZaOf/QvnHONbk/d8x9VDJKDZr41y/aNHw+skjaX19sLkYHQVdNrTU7e5LrmnU5MunOoeOgACsB+qOarfNVadvPOcNoxh72C+33pzsm2p/rhbWXh/HcYeZPSJKjM4WzJ49++fMLDBKoDHYjdcuPllJWgvGHAB56Eu3m+gPzrtgzXsfL1GQChUqVDiS99/eqc7lA/Xap7vdKEIhFjatsdGohzKK0m/Vav45/RGg9etBCxcW8uplNOVEIeQaInFSrqflbEBEVghJAMda4DmDvv/jRzp98kTE0ausbjUFADKCvmItg4lFlFrrKnrB7fOe91wi8Ph4Uy5btkwX4a2910Zx/BOlHCWEMMYYGGveU4Z/+HDbdScmJhQRmXvuuee4WbOOucn3nfM7UZoCbLav/ZO0u/N/hPRm34+ABIUt+Q+NwLmLhtdP8sjII0JACozQ2BhsZ1/y/tAXL5/qmvyAItTCTZlL/Qk9WHfUVCf/0hb9lDdidOxhRUD6oiBmamrqdNdx/jBJ4gwA+77vALhm9uzZPy+Kumi6K0YKcUHgyycxQzOgokR3rc7Hi137WPXkVKhQ4dcseAUINv8Tx3GHaFokbFqltd2JtOd7L253ovF9+/Y9vfRM0YsWUU5EZvPmze7edvv3AfFt5TgnZ3nORDRtZW8tcxi4Qhv9zYqAHD7U0TowDbcsAD4hGPjOru7UzzxXPjXNbRb4ws21uQzAuuaWorVxYmJCnXTSSVG73f2Y77v/0ulElOd5Xq+FZ3c68XCjEX6l5ylzGGxXT05OnuY4/nVC4vRunGcEJNvXvD2Pdv7gGOkdK6zR3FMytAzru1Lmmu/rpOKCxcM3by9SRWOPSMqhUDIdsz+59uwTYtjL4sTmYKj+GFQhww4msGnUlZrq6C/MPf+lr5+LgoA8AmSobLcVI4Hj1bSOYiJytNYxwf5zUQfSKiM2p/Pd42cF+9helmaFUZfrkMg1r1rQvG3TA3VEVKhQocLjET03WSL6UbsTfSMMw2anE6U9L6GSSKgoiozv+80U/PJOJ/oBs72TiSJiDIBoPjMvEVJSHCdGCIF+jymlBJI000rQhx8t77MqEvJgG/DxpjzxnG93iejfXafwrepEhol4eOONi0/G6Bgzj4ihoSHDzFSvh1d2u9HPlFIeABSWxxjdzlx/sGhITwV1377uYs8PviMkTs+0TKzuRttWvyXq7rrlGOUfI8C632HTOIoEMaayzA4vHr75R+NlrcojPRlxQA0CzzaFFDb10XNmsBGEPAyk6sbm86dveMnrgYcfAekPQ7bb8e+HvnthHEcWgAgD3zfaXNtoNDYBoOHhYdNqNcXY2JhtO/YcJcVztOYcZZ6SLH+hL8JVoUKFCr9+4RBmgiPH8izruK6adqHt88OhJEkyZviO674wCGtvqYXhu/wguFwIcRaATGudUtErDexvg9Vh4Ks0y/65VqutabVaVRTkcUBCgObpzAAxi6s6kZkksLQWmefK4ynBJURgtLb2esQFEbXZ4iOB7xIzRBQntlYLTgva3beXF1Q8AAHRe/ZMvtz31beMzk/W7Ebde7/p/eq7L1Hx3g1zlDeriIDsNwKzhS8Gx91cv+aM5prv8VFoi+x1tHR3653M+FVh1cIahRAe9/T3fV+63ch85lm3rr78kUjBTD9wxfPlAfxhqaQEwEopJ02zBDAfnCZ2DGpuafG6KxY6lumdouhV1kKQzDN7xzG19L/AIDwOXXMrVKhQ4XCiIQCo4XlbtM7f6rqulFL2IuzMhQJyz0dFp2maRFEUdbtRO47j2BiTYn8NSe+zBkDeqIduJ0q+Ptiov298fFw2m83qPfl4ICFEYxYjIzR/+c0/tcwtz5MCBKSZ1QL0xg3Xnn0Cmi1bGKYVpka7d+/4QqcTb6zXAklEHCeZVq7znn379j2t54LYv8j2CEinE18WhP51eZ42IMO0e89N3s4Nf5kybCCVL9gW3KK0QtcCMFKQyXLzpmcvX/v1iYml6mhEQIraF8izLlkzZYk/6LmCQCSYoYuxADVPBXGsPzn/wjVvwih4dPSR0ahYuXKlJCI72Y7/rF4PFkVRogFw4LtCG/PxgYGBO3qMnVtNQWOwwQny5a5DL9DGGmZ2SBBZ4k+eeM6mLreaoqr8r1Chwq8zEWFmWa/Xr55sT71OSTHVqIcO9quy5iWx6LUlOwACFKULvS4Yi8I6QUspvTAMvShK/iPqTL2aiJJms2kfzY6WioQ8aCig+Eux/Zc0s5NU/GbmeuKpguyfEoFHR6cFyejUU09NiOjdxhhbqrUZJdWAkM4nmVmNjo727/KJiHS7Hb3LD/wrdZ4pchq2c883ePutf5FDBB7Ikdzn1cWlhzYJcnJt3rFg+bov8cRStWzZ0RPeGh6GGRmBOOOCtVdFsfljAWyTAo6UQgqBtJuY989bXiihPkQp9oNFQcSyZct0u91e4LnyfXGSWgDkea7sRsndXA//jplFs9lkZhC2tPiuiaU+g95bpEfJKiWUMXzXoON9iasoSIUKFZ4YRMSMj4/LYwYHv5jn2e91uvENRES1Wuj5vu+XDrf9Ynz9BazSdV2/VgtDz/N8x5G3ZWn2mlotePWcOXM6feqvFQ73ejwaP9KvO+G64rIst4kgUgSeguWzn3XB2h9jFFTaoBetpO3uFwfq4SXdbtQOw7DR6UafGaiHfwyARwEaLXuW2+3u39Xr4bs73bYl1UD3npuS7bf+hRQq9AABhrV0wOKM3HPJS7QdWXD+mg/wyFJFj7Ly57ovLzzOr4tFMDQ7N7zpOc21Ww6myPgwCEhPAMdpd+Lv1WrBom43MkTEYeCrdpRcPKss9u3XBdl83ZI31UN5RSfSxjIQ+krGqX73/AvWfOTXQMGzQoUKFY7kPSn72m6fwyQvBHAGrD0NRE9moOZ7HgFFEaHWGnmedwSJO5h5k+M712z7lZo49VRK+pW5q5k9MqhH9cdI/KPOeVgI8qyFqQfqmE5Xv48Il/DINCHiIi0TvSdR6bJ6LTx5qhN9cLBRe2/ZxSHGhocNRkZEuxN9sl4L/rjdnrLCHUDnV/+1b8dt76lJFXpMhDLbQbzflTD3PeElqb5iwfK1Hxgfb0o8ygvr+HhTLhpu7QJw0/TDMHKgrPcjAElEeqoTfbRRDxZNtbuGiLheC9TkVGfFrMHGV/Z7xECMbmnxphuWzGGL0SS1DIB9V8g4MXex635mZGRENJuVLkiFChWeWBGRPtny2wDcVi5AsyYnk2OEyP044gYRuczQQpiO0arTmOX/qnQ1vh+ZqfA4jYQAhQwzFdGQzzdqzh+1u7khIlISNmO8bMF5q7/d2233LurUVPdCCHr6QD38cHmzEBGZG++80/u9k55yZS30X92NYk1OYKd+8bXduzb+9WxSoQ/Q/X2xmbXrSpXm9oZ5s/yLRkv3z0dOC+RIGHgh4Q0UhmH0CI5hYoLVsmWkJyfbr20M1K/udmPDzPA8V1hjt1mrl4RheE85l3b/dVnyqYG6evNUJzcgoB4oGUX5W+YuX/spPkodQxUqVKjwOImKCBTR48OSPH8okvEVHmsSMgKBUfDm6573VCnMWiFoMDOWA0/KOLEbO5rOPrt5TgqMcdH9tD+31m9utG3bttrgrGP+M/Ddl3eiTMMmasfGsW73vgmlHNcrki8884YxYaBkHJt1No5evOA1t+99pNRQH0/oqc/umZr6PU853yIiobURggT7viO7SfKKwXr9xplpmI3Xnf1CX/E3tWGyzOU1MbfNmx0sxtAqU2qqVA9ahQoVfhMISZ90eYvQbOLhSMZXeGA8aukYGoPluU05f7j1000rFv/zYKDG8siaODGmEaozRKL/gmhsbHy8KYGWKc2Ceu1QRER6amrqOOm4NwS++7xOlGprMrlj7TvyaOfNvhMcf6APTO9uARvfkzLP7c/JZhcteM3te5+I9Q09ArK73Z7nKecaMGSea0NEulbzg6mp6G8GB/cTkKIG5XT+4fXPa1gyn5BCyFxbU3p1syD+v7RslR4fb8phVFGQChUq/IbszAuCUZGMJ1okpGCYRffHG845y5u8z64OPDk/SY0WkmAMMpJ87rzz1ny335uk14Ib7YlOYZ++5nvugijJDds8v2/N2zjZvdaT3rGCbX6w37OuQwLgPWmcv3jB8K3rn4iphd4c7dsXP81xaIIEnay1jpmZG41ardvpXluv1/6wvN4FwSsLcjetWPyJwbp661RXGzAwUFdysm0+t+DC1W+silErVKhQocLRxKOqfkkEnrsVdMrzbolJ0VtzbTVRQUAaoQzZ8huLT44xACp9YPTevXufy75cJYgWdGObgnV32+o/TuLd6zzpHXNQAmIZrCRAYJ1mfOmC4VvXT4wcHS2QxwMB2bFj8jTl0LeFpKfkeZ4AQBiGtW43WVuv1y5B0dteEJDxpqSxVfr265Zc6LviLZ3IGDCR50rRic0vLcRfMYO2bGlVu4EKFSpUqPDEiIT0MF2LcO3iD9VD9ZfWMtLMfh25vXxuc+32cnmVxe6+c47vu/9urDnGWJVxvju+b907s2TvhmOVN1uw1QeLgLCQsJ4SshOZNzy7uebzzE1J9MQkIHv3dp7rB+51RDglTbOYiKxSqsZs72BrltXr9ft6Zkq9KNOWa5b8Dhz8QAmaneUWQoA9R8o0NefPXb7mBh6HpGFUUZAKFSpUqPDEiIT00Gy2LI9ABMGe0Sg2t2Sp+fdkh14+b3jtff0EZHIyeq3nOzdkeTKbhZ927vmauvu7L6V08o7jlDtLWKund+rc8wAAWBCb0JOyG5t3PxEJSKkUW8xRp/PSIHS/xcynZFkeExGUUjVrzM/yLH15SUAkEdmREQhglDd88UU1lnS174hjM20ZgK0HSsaJ/fjc5WtuKPxzKgJSoUKFChWOLtRj8aM975/T6CfpHV896dxnvHLlbgIx84gARosi1G73LY5Un9R5mkq3kU7+YoXaufF9iXBqdUmKLBsuTegOaMYlZlOvKTXV0X93xkVrPsLjTzgC0utJN904fpsg+c9aG2WtzZjBruuGWuc/syZ/2axZs352QCFqq0kgYmfFkit8TyyJEpuDSAaekO3I3OIFs/9PcQ0qTZAKFSpUqPAEjYRMExGAnvnKVbsIxIV/zCiIyHQ60V+GfvhJk6dauHXR/sV12LnhfZlwGr4gJZht2TVaqpAVrR7EXDjRTnXM5+dfuOY9zCMCzfEnxILKzL0aGbNr166BbpRcGfr+x43RwhhjmZkajTA0Ot9qNJ0zODj4o34CsnJ0aU8P5P95nnhNlNoMxEIQKM3tTmv0H532sptSjD4yqq0VKlSoUKHCg3KBx35xRWEkWwrETHWif27Ugj9td9pWug2e+vmKdMfG90vp1L0+++QDj1G40WrPFU6a2Ru25u3h5patGqOY1hxBKc71ax79QLebLZISV3ie89x2JzbFqcM06qETJekP0DEX1Y6v3dv/nYnSG2fTijPf6bvqo7m2mWWWkoiJGNbSeXMvWH1j1Q1ToUKFChUeTajHfggFAdm8ebN7ym+f+rlGLXhtu902wm3Q1M+vi3dsfL8rnboDHJyAlCxES0VOpu3NyOn1w8Nbs/HxpmxinAvd/6Lvm5klHmGFu0LXZD8eyUW8p+JHRPquu+7yjz9+zv8F2fcqx3XbnUj3SGSjHjpJmv77Pb/0Xn/aaZSWRagFARkpCcj1i1/vkPholhvNgCSQdR3hRKl914Llq2/kiaWKlrV09UhUqFChQoXfiEhIb7f+05/uGZxzYnB1LfDPbbenjPQGMPXzFe0dG98fKLfhca/k9KCHYOM6Qmltf2gTe878V6/75fh4Uzab40REerLd/pDvefNiY/5sVhD8tPe7Jft5XEZG+skHALTb8TLliL/zPXdxpxvDlqpsvu9LsEWaZiMDA/UP9L5bdMEU0vA9Yzop6VOW2VpTzGYYKNWNzT8sWL76/1adMBUqVKhQ4TeKhPQIyI4dO05sNAav8313SaebaOH6PPXzayd3bhxpSOcBCQgA1kIICeAendOLFlz0gzt4vCnRHGcisp1O53VCOleV9oa7QPIKq5N/q9Vq9/TG0CrkeI8oOsIMIgJvumHJHLJ4HxE8WBATEkfq0We+cv2u3meOYD56zrfoRTEmJ5NnOJ74SzBe6zhKxXGcAZBl9EN2uskvjTaXz5pV/+bIyIgYHR3lQmkWNDo6QmNjY/b26xb/he/KD2e5tZYBAuehL71OZD83f/nqy8t7gKs6kAoVKlSo8GjjMUnH9NIFe/fu/W3PC28SEs/oRFnCrN29d165a88d/zRLOg33gQgIM1sphQA4YsZFCy665Y6JkaUKzXFLRHZfu/1qIdXnjTERF3mcwTB0/trAvTRN86ut1Z8jop/1jjcxMaGGhoYsDscXYLRYuGVmjyNXvM33BAQRurFBrvFPAHaNlp85DOJBfVEPAwBTU8mzhMKfCKJXO0rNiuM4zfPMEBEcx5GO4yDP9ZVg/Z5Zsxrby7EbIuLx6W6gMb59xeJ/aATqXZ3Y2J4JT72mvE5srp5vTnkzsBoVAalQoUKFCr8xJKRceLndbs8hob4uJT8jzUTEpuvet/otOtl367GOd9xBfWD6IhEsJYEIlKbm0mc3162eGFmqlo2t0jwKwczUjqJZRKLtec5gksQJQGkURTEITw6D4K/yRL+l3Y5ukFJ9JgicNb3URzlG1Wq1uNls2jIycdCBWCksGeyLYuODoQDqkEJ+GKRj2g+nPEnLzE6nk7zAsnk9CXuB5wVhHEWZ1rpbft2t10MnjrM70iR9d63mf7UvoqQLIrVULVvW0hu+uKDmDQSfD0I53O5qy5ZICDaNonX5S7uOCV6PoVZ5bhUBqVChQoUKjw3EY/WbDPGRIPDnZlpOwXbVfWv+2KSTG8nxT5DWmgciIBAC1nOlyHJ++7Ob61ZMjCxVQ2OrTEkYLAAM1Gr/NpVEC40xX3IcR7quWwfggZF1u1FirZ0V1oLLQPz9OE6/34miv9o5NfXM8hh6eHjYEBETEU9MTChmVmWtxjQkG8nECoACkQIRcfdAwsLMYt26dU5JFpiILBEZItLM7LTb6bzJdvcDcZL9r1TiO2EYvoaZVRxFHQA5ABUEfs1xnKjbiT6UZ/HzazX/q8wsexElZhCPQCxbtkpvHF843x0MVoaBHO50jWYmEpLtQM1R7a7+7LxNL33d0NAqMzp6ZOmiChUqVKhQ4dc6EtJbNOM4fhoRXtXtponVU8H2dX9ik323K+UeK63JH/AYRKxDX6l217z/jAtXf3JiZKlaiVV2iEdoZHSMxsaK7pfyt34K4JKpKPqMp+RfOI7zEsdxZBR1LYA8iiIwQ4ZhuFgKLDbtaKwbpf9rjV5DJL7DrDfU6/Vd/VGSfmglhbBMKIIysGyNdQUfOF6yKHxbwMz+7ig6zjVYJAT9frebns0wC+u1kNI0hzF5pLXuMTA/CAI3z/O2sfbLOuePDgzUtvZFPwwA9Imx8aYVi5uukp9yFI5pd7W2ICkFIfCEnOroj8xbvubdzGsIAMbGUAmSVahQoUKFxxSPsotusXh2OtHrlJJX5ewmu2//G7Pvp19w3PBE19r8wY6gGzVHTU3lH5t/0Zp38HhTYrhlqS9sUnTGtGypDyL6oyPtOH6hK523Gq1fEQSem2YGWZYaALocm6zVQhIEdLoxA9gL8BaANpMQv4DV36zX6xt6TrybbliyQBj+XyIEFiQYvD2zZuGiC9dvYx6XRMOm3Y5fCIEXsbEnQ9B8MD/D933PUQKWgW43MgA0ipSMklI6vu8jjqJ90lFfsTq/ol6vb+zNH9AjWb2UDuzm8aV16aYfFgpvtRbQ2hoAUFJIEmy0pj+fd8EtHyu/U6VgKlSoUKHCb14kpAdr7VOkE3Da2RV3773JcYPjH5SAMBc1De1uvmLehWv+dHy8KdFsMQG8efysY4TL74G1nzl9eevO/RGCMlqwf/H+DoDvdLvZwna3eykYF4Vh7clSQLY7kQWQdbtRXpIzCaAupXyBlPIFnqvQbuuTAfwJnvoHAij0QJioEFsrRFvhpqqIMKx/qgBgmOzrG2F4MQBow0iSBEmSmKQgHsTMjlLKCwIPRTTE3JHE8ZekpKtD37u7F0EqyVSReumLfmy57uwXCko+6nryjDjRmkEEgMNAKa3tvWmGyxZceMu3mZsSKMhZddtXqFChQoXfWBJCZNpKMMU7bmaddRzHq81wgJlBQMAm8KTsRnYCeed1IKDJLSYqUgpC4ZO+J/4wivnizdef9Q/J9vwKGm5FPa2Mg5CR9QDW72J+n+jG57mu8woA53ieP+g6woviFMaYHEBujEmstakxZpCIov5xCWsFWAgQinwMsy2DDVg/zbh4l7FI4jjOmdkDIIUQMgh8KQjIcoM0y7Z3O/GNjuNcd+89/rdOO43SGeTDAv3ko2Vuu27Jb7vg91uYy5QUFMVaExUxkjBQKkr0f2eG3vrci1b/+Inmn1OhQoUKFSoS8pCRplOrvWAA0a7Vg0AG5vohyAcsmG3gSZVmdivn9uJ5w1s7PAIBgNddsdAJTnD+jgT+sJuYBEQn+gr/KJ6kXvfD6xf/P6I11wAtwwBhvCnKxbyXpiEimgJwNYCrO53Ok/Ise0mS2ucT4ywQfkdKGSqlYIxB4LvoRskB8yWkFNbY6UpUpvsX+hIJVwr4YRj41jKyLIO1th3HyW2Web1Q4r9Nnt48e/bsfX1RHwXA9ETHeukfGm6ZDd9cUFNx8GYCvzvw1AlRok2WWwbBKkWuMciTxH5w7vlr3kcE7n23utUrVKhQocJvOgmxzCyw/tProzPe9D/1xqzfaxsdgxAcNEnAMFKSk+Zmu2W6aP7w2vvGx5tydMvpPEZj/KNr6Ck57GtdR8KkUGA2Sc7ku/IMAK07vnrWhAH/Pb1y9TdQLsTj4005Oko8NgbTJxDGRHQfgKsAXMXMwZ44Ps5afTpr+xxrcbK19rfZ2rsBAAtPYwAgw8QgCYYgAYAhuFYMvd1uF2ckxI+MMTdESfoTYtzNktYTm5/UavUd/a2/4+PjstlsoozUaOYRMT7eFL3Ix503vsTLkr2Xoot3ea54RqYtoljr4gAkAk+oODFbiPGOuReu/m6vY6YiIBUqVKhQ4fGKR10xdXyc5fAwmYz5zH13fvG/77v9HxskfQveH0Uoi0qto4SyjCltzEsWLF/7g36DtZ4i6eYbzno6Wf5bpagJAHluNYiYAel7QmQ5w1r+Llv6eLYr//qiN6/Pe2QEAPqKWAmAWLkStGzZwbth+lxpBRHsD68/c5Fm8X0wHCGImO12K+iMBeet3t4bHzPToXRGyogHl8SDR0Yg5s5tUnNLi6nsXrl1/HePV1K/Sgh+s6vEXGMtjGXDDBaCiuiH5i4TfYzTqQ/OG97a6Y2vur0rVKhQoUJFQmYuviMjgsbG7E9W/78L9I5vXOk7PBhnFrbQ9YSSBN8T6ETmHmPpNQuW37LqYGmFfmn0TSsWN4nw/nqg5iWZhTacMQBiFq4jVa4tAKxnxtVG8leffd6au6aPM96ULQBbtrR4dAxc1qf0C4sBRXqkFB4tFvmN1y4+Swj6PgBIQcJYu5McXjDvFWvv6x9bzwtm5cqV6KmyTk//KKg1t0nAgeZ3t1+7+AzHEZdoY19VC9RJ2jDS1GguO32UJJcAaMvftLl974Lm2nU9clU54VaoUKFChV8HPDaFqWNjlnlEEL33uk2t5/zUWv/dRHiBtXwcEVlt+J44Md/qxuYji1+97pcTh3B4JQKPFPUhWLB8TeuH1z/vpm5s3iQI76j54pQ4s4ClLNcmYQY5jlioBC1Mtf3rzSsWf5eAr7AW36Ph1p7eMUcZtHJ0SO6cewI3my0GDh1RcIUVhqRgi5K1kHJYSAA4ULadGIBZuRI0NAS0Wk1x/JYdtGwMpWJqCwCw8drFJwuJ3wfjVZJoWeBLP0mBbqw1c8GGXEWuFAJJajYaSx9Zcfvq/xgbgy08c1q2KkCtUKFChQpVJORwIiLj45KGhw0AbP76mU+iGMeyQ5xzeu9zLti4r9jZQw4fhsNrfwRg0w1L5pDB5SC8MXDFb2XawlhkxY+ChCTHcwhaM4zhn1jm7wH0dc/nNae9bM2vDnb8iZGlCkPA0M4TGE+dLVo/22ufqe76XSXVSmOYpQBpRkcIes7W9Cl3PXXvz0T73jpjCNi58wQ+WHSCAfrxioVPTSCXEvFLBYnne644UQhCFBswsy7JFnmulI4idCJ9BzP/66RwvvS759/cBoN4FESV+FiFChUqVKhIyBESkTKSMXMR5fGmHN3S4iNR9mQGodWcLsbceu3CE1nI1zDo8sATpzGAJLUgQsbMBiAlBDlKEtLMsgB+xYQfgrGVLd9qpdjgyXzbM1+5ftfBfu/2axedqZRaYyxbIghmdJHbp88bXnvfzM+uW7fQCX+B46zw5rDNF1mIMyRhAQkskIJmKUXTY7MMpqJg1gl8AWuBJLUbmPBvvsf/cdrL1kzNJF4VKlSoUKFCRUIeIkZGIEZHRwCMAQ/T2XUmGbntuqWzlE1eQoSLhcAy35P1NLMwljUYGYONIBCDPCXIEYKgLcMY2yWi7Wz5lxD4OYF2WGA7iPdKi90WNF9K+htbkhBrkRPwNsu0SxAfB+BYJpxAxCcx47cF0ZOZMVtKqklB0MbCGuQgGDAsg0FEjlLkuI5AFJspEvgWa1wN075p3vDWrEfQ0KyExypUqFChQkVCHrfoiZX1Rws23bBkgWC8jJlfTkzPkYpqbBkGbMhSwoAlQDJBELMSUihXEYQkEABjGJYBZoaxgLUMBpjKuXQcMV0xKwhQqmAKOmckmWUCG4CyPvYgSbDyHCkBIE3NPjA2MuG/SOC/5p2/Zmt/dKgiHxUqVKhQoSIhv2ZkBK2mmLmAb7l+yRIwv4BBL2LwfEF0ou9JaMPIcwuADYM0gRlMFsQE9KpNiQAoMIvynwFiRvF5wUwMsAXABLIgFgBJgCWBhOMQpCCkmYVh/gUxNoHEtwHzvXkXrN0wPfYRiNbcJjVneORUqFChQoUKFQn5dSMkIxCY26SZ7b6bxxeewo46G8xnCqLnMuPpljAn9ITryCLOoQ1D5wxtC4cWYwFi1iCikoKQFCApCUSAlAKSACEJ1jLi1MIYGwO4F6AfwmINEW8ykm5ZcN7q7QeMc7wp0acXUqFChQoVKlQk5AkVIRkRaG2lg6mKbl1x5rEW4lkQ+B2AnwKm34LFCRCYzeBZYPII3ABwLAgMkGDAgLGHCF0wRxDYTZZ2WcJ9YL5bQP5cEN+RtqOfPfvSTd0DxgLQypGlcgirbEU8KlSoUKFCRUJ+owhJkbJp4UDRsIMRl/Vf+7rvJ3VhZXI2CXy9iJMwATQpJL042xf9aPAps82py1YlDzT3EyNL5dDcE7iq86hQoUKFChUJqTA9L4Vo6gitXLlSAIXWR3MGWbijtWRBrvj7YPggsgTemXTMmYsuWb9tJrlZefwOGtp5AmNLizH68Lp/KlSoUKFChScCVDUFBwUXpaZj91NMLRx5IdCEveN6OKX7HXNRiUr+IJyiKweiOYyStMyIrIxVE1yhQoUKFSqIagqODAQwthSRDEvGMshO/y8iSpJCTn7LFnDVzVKhQoUKFSpUJOToTB5LQWDBhTCIBTM7UlZFpRUqVKhQoUJFQo4SRou/DJO0DAcMWyRqiBx4BgBGR6soSIUKFSpUqFCRkKNEQljposCUQASSBBYkDZUkpCr6rVChQoUKFSoScpSQo5BsZ4DBYCaRGV3NaYUKFSpUqHAYqLpjHi4YGkSy0AlB5WhboUKFChUqVCTk6MNCSCWoQUQQgpDnHObGVJGQChUqVKhQ4TBQ1S08BHDhWMe3jZ91knL4XWCWIBIAdzSCDz/nglX7SiPdqji1QoUKFSpUOAT+P2bRCr5dJB/EAAAAAElFTkSuQmCC"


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
SCORE_URL = (os.environ.get("SCORE_URL", "").strip() or "https://consulta-orgaos.onrender.com").rstrip("/")  # depois do DNS: SCORE_URL=https://score.namirapregao.com.br no Render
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


# ===== Papel timbrado da conta (Manifestação): mesma tabela "fotos", com a chave "timbrado:" + e-mail
def timbrado_de(email):
    return foto_de("timbrado:" + str(email or "").lower()) if email else None


def timbrado_salvar(email, data_url):
    email = "timbrado:" + str(email or "").lower()
    data_url = str(data_url or "")
    pre = next((p for p in ("data:image/jpeg;base64,", "data:image/png;base64,") if data_url.startswith(p)), "")
    if not pre or len(data_url) > 1500000:
        raise ValueError("Imagem inválida ou grande demais (até 1 MB).")
    b = base64.b64decode(data_url[len(pre):], validate=True)
    if b[:3] != b"\xff\xd8\xff" and b[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("Imagem inválida.")
    _sb("POST", "fotos?on_conflict=email", {"email": email, "img": data_url[len(pre):]}, "resolution=merge-duplicates,return=minimal")
    _fotos[email] = (time.time(), b)


def foto_apagar(email):
    email = str(email or "").lower()
    _sb("DELETE", "fotos?email=eq." + urllib.parse.quote(email), None, "return=minimal")
    _fotos[email] = (time.time(), None)


# ===== Meus Fornecedores: lista simples da conta (mesma tabela "fotos", chave "fornec:" + e-mail, JSON em base64)
FORNEC_CAMPOS = (("nome", 120), ("ramo", 60), ("cnpj", 20), ("site", 300), ("tel", 40), ("email", 120), ("obs", 300))


def fornec_de(email):
    try:
        r = _sb("GET", "fotos?email=eq." + urllib.parse.quote("fornec:" + str(email or "").lower()) + "&select=img")
        return json.loads(base64.b64decode(r[0]["img"]).decode("utf-8")) if r else []
    except Exception:
        return []


def fornec_salvar(email, lista):
    if not isinstance(lista, list) or len(lista) > 500:
        raise ValueError("Lista inválida (até 500 fornecedores).")
    limpa = []
    for f in lista:
        if not isinstance(f, dict):
            continue
        item = {k: str(f.get(k) or "").strip()[:n] for k, n in FORNEC_CAMPOS}
        if not item["nome"]:
            continue
        if item["site"] and not re.match(r"^https?://", item["site"], re.I):
            item["site"] = "https://" + item["site"]
        limpa.append(item)
    dados = base64.b64encode(json.dumps(limpa, ensure_ascii=False).encode("utf-8")).decode("ascii")
    if len(dados) > 400000:
        raise ValueError("A lista ficou grande demais.")
    _sb("POST", "fotos?on_conflict=email", {"email": "fornec:" + str(email or "").lower(), "img": dados}, "resolution=merge-duplicates,return=minimal")
    return limpa


# ===== Meus Fornecedores: puxa nome, CNPJ, e-mail e telefone do site do fornecedor
def _cnpj_ok(d):
    if len(d) != 14 or len(set(d)) == 1:
        return False
    for n in (12, 13):
        pesos = list(range(n - 7, 1, -1)) + list(range(9, 1, -1))
        s = sum(int(a) * b for a, b in zip(d[:n], pesos))
        if int(d[n]) != (0 if s % 11 < 2 else 11 - s % 11):
            return False
    return True


class _SemRedirecionar(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def _site_publico(url):
    """Só deixa abrir sites públicos (nunca endereços internos do servidor)."""
    import ipaddress
    import socket
    p = urllib.parse.urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname or p.port not in (None, 80, 443):
        return False
    try:
        ips = {i[4][0] for i in socket.getaddrinfo(p.hostname, None)}
    except Exception:
        return False
    return bool(ips) and all(ipaddress.ip_address(ip.split("%")[0]).is_global for ip in ips)


def _baixar_pagina(url):
    """Baixa até 1,5 MB de uma página pública, seguindo até 4 redirecionamentos (cada um conferido)."""
    abre = urllib.request.build_opener(_SemRedirecionar)
    for _ in range(5):
        if not _site_publico(url):
            return None, url
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124 Safari/537.36", "Accept-Language": "pt-BR,pt;q=0.9"})
        try:
            with abre.open(req, timeout=8) as r:
                if "html" not in (r.headers.get("Content-Type") or "html"):
                    return None, url
                b = r.read(1500000)
                cs = r.headers.get_content_charset() or "utf-8"
                return b.decode(cs, "replace"), r.geturl()
        except urllib.error.HTTPError as e:
            if e.code in (301, 302, 303, 307, 308) and e.headers.get("Location"):
                url = urllib.parse.urljoin(url, e.headers["Location"])
                continue
            return None, url
        except Exception:
            if not getattr(_baixar_pagina, "_tentou", False):
                _baixar_pagina._tentou = True
                try:
                    return _baixar_pagina(url)
                finally:
                    _baixar_pagina._tentou = False
            return None, url
    return None, url


def _extrair_dados(html, dominio):
    from html import unescape
    achado = {}
    h = unescape(html)
    # nome: og:site_name ou <title>
    m = re.search(r'<meta[^>]+property=["\']og:site_name["\'][^>]+content=["\']([^"\']{2,80})', h, re.I) or re.search(r'<meta[^>]+content=["\']([^"\']{2,80})["\'][^>]+property=["\']og:site_name', h, re.I)
    if not m:
        m = re.search(r"<title[^>]*>([^<]{2,160})</title>", h, re.I)
        if m:
            m = re.match(r"\s*(.*?)\s*(?:[|\-–—:]\s.*)?$", m.group(1))
    if m and m.group(1).strip():
        achado["nome"] = re.sub(r"\s+", " ", m.group(1)).strip()[:120]
    # links mailto / tel / whatsapp antes de tirar as tags
    mails = [x.split("?")[0] for x in re.findall(r'href=["\']mailto:([^"\'>\s]+)', h, re.I)]
    tels = re.findall(r'href=["\']tel:([^"\'>]+)', h, re.I)
    zaps = re.findall(r'(?:wa\.me/|api\.whatsapp\.com/send/?\?phone=|whatsapp\.com/send/?\?phone=)\+?(\d{10,13})', h, re.I)
    txt = re.sub(r"(?is)<(script|style|noscript|svg)\b.*?</\1>", " ", h)
    txt = re.sub(r"<[^>]+>", " ", txt)
    txt = re.sub(r"\s+", " ", txt)
    # CNPJ (com dígitos conferidos)
    for c in re.findall(r"(?<!\d)(\d{2}\.?\d{3}\.?\d{3}\s?/?\s?\d{4}\s?-?\s?\d{2})(?!\d)", txt):
        d = re.sub(r"\D", "", c)
        if _cnpj_ok(d):
            achado["cnpj"] = f"{d[:2]}.{d[2:5]}.{d[5:8]}/{d[8:12]}-{d[12:]}"
            break
    # e-mail: prefere o do próprio domínio
    mails += re.findall(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", txt)
    ruim = re.compile(r"\.(png|jpe?g|gif|webp|svg)$|example\.|sentry|wixpress|godaddy|seudominio|email\.com$|dominio\.com", re.I)
    mails = [x.strip().lower() for x in mails if not ruim.search(x)]
    raiz = dominio.split(".")[-3] if dominio.endswith(".com.br") else dominio.split(".")[-2] if "." in dominio else dominio
    if mails:
        achado["email"] = next((x for x in mails if raiz and raiz in x.split("@")[1]), mails[0])[:120]
    # telefone: link tel:, depois WhatsApp, depois texto
    def fone(d):
        d = re.sub(r"\D", "", d)
        if d.startswith("55") and len(d) in (12, 13):
            d = d[2:]
        if d.startswith("0") and len(d) in (11, 12):
            d = d[1:]
        if d.startswith(("0800", "0300", "4004", "4003")):
            return None
        if len(d) == 11 and d[2] == "9":
            return f"({d[:2]}) {d[2:7]}-{d[7:]}"
        if len(d) == 10 and d[2] in "2345":
            return f"({d[:2]}) {d[2:6]}-{d[6:]}"
        return None
    cand = tels + zaps + re.findall(r"\(?\b\d{2}\)?\s?9?\s?\d{4}[-\s.]\d{4}\b", txt)
    for c in cand:
        f = fone(c)
        if f:
            achado["tel"] = f
            break
    return achado


def site_dados(url):
    """Abre o site do fornecedor e tenta achar nome, CNPJ, e-mail e telefone (página inicial e páginas de contato)."""
    url = str(url or "").strip()
    if not re.match(r"^https?://", url, re.I):
        url = "https://" + url
    dominio = (urllib.parse.urlparse(url).hostname or "").lower().removeprefix("www.")
    achado = {}
    html, final = _baixar_pagina(url)
    if html is None and url.startswith("https://"):
        html, final = _baixar_pagina("http://" + url[8:])
    if html is None:
        return {"erro": "Não consegui abrir esse site."}
    achado = _extrair_dados(html, dominio)
    # procura nas páginas de contato o que faltou
    links = re.findall(r'href=["\']([^"\'#]*(?:contato|fale-conosco|faleconosco|contact|sobre|quem-somos|empresa)[^"\'#]*)["\']', html, re.I)
    tentar = [urllib.parse.urljoin(final, x) for x in links if not x.lower().startswith(("mailto:", "tel:", "javascript:"))]
    tentar += [urllib.parse.urljoin(final, x) for x in ("/contato", "/fale-conosco")]
    vistos = {final}
    for u in tentar:
        if all(k in achado for k in ("cnpj", "email", "tel")) or len(vistos) > 3:
            break
        if u in vistos or urllib.parse.urlparse(u).hostname != urllib.parse.urlparse(final).hostname:
            continue
        vistos.add(u)
        h2, _ = _baixar_pagina(u)
        if h2:
            for k, v in _extrair_dados(h2, dominio).items():
                if k != "nome":
                    achado.setdefault(k, v)
    return achado


_icones = {}


def icone_site(dominio):
    """Ícone (favicon) do site, buscado no serviço de ícones do Google e guardado 1 dia na memória. None se não tiver."""
    dominio = str(dominio or "").lower().strip()
    if not re.match(r"^[a-z0-9.-]{3,200}\.[a-z]{2,}$", dominio):
        return None
    c = _icones.get(dominio)
    if c and time.time() - c[0] < 86400:
        return c[1]
    img = None
    try:
        req = urllib.request.Request("https://www.google.com/s2/favicons?sz=64&domain=" + urllib.parse.quote(dominio), headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=6) as r:
            b = r.read(200000)
        if b[:8] == b"\x89PNG\r\n\x1a\n" or b[:3] == b"\xff\xd8\xff" or b[:4] in (b"\x00\x00\x01\x00", b"GIF8"):
            img = b
    except Exception:
        img = None  # 404 do Google = site sem ícone
    if len(_icones) > 3000:
        _icones.clear()
    _icones[dominio] = (time.time(), img)
    return img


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
        return {"cod": "ativo", "texto": "CEO do NaMiraPregão", "bloqueado": False}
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


def _cnpj_conta(c):
    """CNPJ da conta logada. A dona (login antigo) não tem cadastro: usa SITE_CNPJ do Render ou a conta de assinante com o mesmo e-mail."""
    c = c or {}
    cn = re.sub(r"\D", "", str(c.get("cnpj") or ""))
    if len(cn) != 14 and c.get("dona"):
        cn = re.sub(r"\D", "", os.environ.get("SITE_CNPJ", ""))
        if len(cn) != 14:
            try:
                cn = re.sub(r"\D", "", str((conta_buscar(c.get("email")) or {}).get("cnpj") or ""))
            except Exception:
                cn = ""
    return cn if len(cn) == 14 else ""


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


LOGO_LINHA = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAagAAABwCAYAAABLqOQ2AACElUlEQVR42uy9eZhdVZU+/K69z3SnqiQkzKCogCQhgIFKQDRVaqvQDoRQpd1qO/1a2nnsFrXtqnLodra12wH0U9t2aOtCAqgM2lIVByQTQ5IKkDDTQOZU3XvPvPde3x/n3KqbSiWEEGix73qeMlh1h3P2OWe9e631rncR/syMGUQEXr9i0TsEeC4AaKYbz7h41fXc3y9ocNCgbW1rW9va9idv1p/riQnivyoXrG4pCWP1VAO4fgQjAkAboNrWtra1rQ1Q/5uhFDWiRGvbEgCDAaB73pHcvuRta1vb2tYGqP9lgIIthZCCCCAQAIyMbqf2JW9b29rWtmeGiT/fM2MQAGaAQLp9qdvWtra1rQ1QfyKWBUvMDIASAEB3+4K3rW1ta9szxZ7pKT5iBgYGQPPm9VIvgHXr7hPDw2WmsZANAGIABhgeXmIBsHiol9E7l4FBBgAitOtSbWtb29rWBqgnZwwQGIRqL42MbqeewZWKqPmnavNlGgA2Ll+kmRkEAkkOe3pWKgBqn8/shxjBEtE970geGK3y4GCb5de2trWtbX8SEcifPChlgCQAgPqq+9SSNl/X1aFjmmXAJ2gWxxDpDoIsAOb9UorngsFam5UEGmKJkA3tssCP+kY9esSs8p6TelZGU79vZGSJ7O7uNqBBJrQjrLa1rW1tawNUy3ENDfWK3imgxMNLrLvG4tOUNmcaoi5BvIBAJzH4SMsSri0JQhIEAWFkoAwbAHAsIRybwAwozUiVgTFcJ8IjDLpbALcDWM3S2jj/NX94qPVAhoeXWN0jKw21I6u2ta1tbfu/C1DNaKkVlO799cLO0LeWMOPlYLxYEJ7vusIWRDnYMAxn5SYAEAQiIjAzmAFmsBAgIQjG5L8DWBBICoIUGahpbRCnvAvgW4noJgUMb05Wre3ry1KG3A9RnddLfdNEcW1rW9va1rY/U4BiBo0MLJE9gytVM2qZvSd8iSR6HQgvs21xopSEJDFQmjWIIYikJQlEGfAkig2AgMABQCHARxGRBwBsUANhF4AyM1eEEJ5j08TJ50DHRGwsS0jPEagHmgXxbZakn4Pws1NfterO5vEODfXKNlC1rW1ta9ufOUDxUK9sRkzrf3z+TFFUbxSEt1sWneHYhCAy0MZoWwpp24QkZWhtdrDB3US01rC5j0ncY7R5CJbwtVHxTI0gtK0hzxEvl5IQhPoKQfIjUWI6ikXl6tiaoUk9GxDPFYTTDHAOgZ5T9EQRAKKEYYzRti2laxPCWIcE+rWB+cbc16z+VRNUq9Ve0QaqtrWtbW37MwMo5n5BlAm3rv/x+TPtcvo2CHq3Z4uTUsWIE62kFFbJEwhjA6XNXUT038aYG0lh7fy+NVsP9Pkbli9a7rliqSUJjUB9/vSLV1+2v9cODy+xjmxEJ7Gh88DmAgK90LHF8VIAfmgYBC55QqSKkaTmtyToy/MvWnVtDlQCALfp6m1rW9vadnjtaaeZM0Ajw0sk0aBiBm2+9ty/TVl9rODJZweRQSPQqecKu1KyrCDUDzVCfa02dKXn7b7llAvviff6rOF+a3QOhOPMopNPfqHBwM815g0SemFGr2Y2hpEyAKaIGbRu3UJr4cJX6dHReZbjPEZJspvnzdukiaoKwJb85z82Di2eFUO/BAaXENEFRU92hLGBYU5cR7zYGLx449Vd12vGvxCt/t3USLBtbWtb29r2DAMo7oegQRj0rFTrl59z7qZr6IulAr3QRIyar5OCKxwpYafK/C5W+J7xg2sWvGHDnslIp9+aMwdi3rxXM7BQE9G0fU3UB964AhCCYJhBkg0ReHi4zHnUluwdzQ3J0VFIbBrFPGzS1FfdDeBKAFfedU3XSX6kesH05qIn5sYpQ2uOPVdekKTmgjuvWfTdgGU/XVR9dGioV/b2Vk07mmpb29rWtidvT1uKrxlhXH75Qvv8o61PSKLLHJvcRqgT15aOlEAUm2ECvjRv6arrJkFpidVd+WvCwlOYqGcvQNqxY0elWCyeppieL5iPCILGd4466qgGAGxc0XWV58qLASBKdP/8i1Z/ihl0357dHUe67ltAtA1aju4sO1tOIprSC8XWunVX0H33/bdp1ph+f/V5lRkmfT2I3uc6cn4UGwYhLRWkE8X6UcP0D/MvuuXHQJtE0ba2ta1tz5gIihmSqKo3LF90mhT4TrlovXC8oUyq2HSWLSeMzaY05n+av3TVVU3g5OF+ua7yajr77LNTYGUTOEr1MDwLCj3SokXa8Dna8OyOckE0/KBRKBT+E0Cj5XshBIGZs0ZfAu/03QoYXyoXC1bDD5MjGsG2MExWKaVuAfSvyuXyxmZkxsyCecQaGRnA+T0r6wC+89DQ4h+NQ19KhI+4jjjOD1QsBR1bcOhHm65d/LJddf9DL+qr7mHulURtkGpb29rWtj9JgGIGYaCfiAb16IpFrxMC3/JcOXOslsYFT7qpMnHdN1+SJD5/2tKb68wgoFdg5F1EPT0KGAQAJEnyIsP8+ihJ/8K1nJOdgoQ2QBRFMMxpEMbCMIX1GnNLaGgRAYIAYmE3f18kIsVIoji1mNkiohMc1z7B9exLGo1Ah1F8axAlv5TEVxHRRuQDDoeHhy1gACf2rAwB/Ou6n5w1ROT8s+OINxsD+JGOO8vWWwRKXXdctfBNRNVb23WptrWtbW37EwSo/n4IIhhgkDcs7/pUwZOfjBKDRqDSGRXLbYR6tdH03vkX37IayFKAwBCISANVMHM5SZLXGRZv18Ys9lyH/CBCalKllLQKBReloocwSmxjzHYCVkkZTKTqDDABSgyW2b+gR5UKKyTuYOaTHceZ7ToWUmUQRWEKkFJKn1MsuufEcfz3YZzcZJT5TrHo/oKIFDMLHqpKoArqqz4K4C23rzj7556UX64UrWfVGiryXDnXI3v4jhXnvJOWVn+Sg5RBWzKpbW1rW9v+9wGqSYbYODTXIbv8vUrZfsN4PVVEJEsFy64H6pvhNv33Z1+6LhgeXmJ1d3cbYICJyNx///3ekUcec6kfxO8tFNznhmEEY0wjSdJipVISSaIspfT9fiNcKyzrt0aZjeWyt4GIdjWBMRN8JZoEqGwe1MjwEtnT0bETwHl15iNVGJ6mY/0Co8wSguhyXPsYZiAIgggACSFeLS35at+Pbo6i6J+J6JdZZMgW84BAdRPR0upVq4bO+UMn4TsdZetVNV8lgqhSdK0fb1yx6BhaWv1ymzzRtra1rW1/AgDVBKfhoSVl4cZDHSV5we5aGru2cAHEfpC+5/Rla74LZGSC7u4hJiIDDKLRiC4UUnzac+0XNHxf+w3lkxAl13XLcRzf3/DDawuufXUjbNw6e/bs2l7fy0xE1Jri0wBrAJC0r4p5hWg7gO3IClxfrdVqc5Sxl4D1JUKIl7uuNzMI/ARAbNv2eSTELxpBeC1r9Yk89UfMDB7qk9RX3Qrg1aMrFg0UHNkfJYbjWKtSwfrS+uVd5QUXVwd5qFcyqqYtPtu2trWtbQdnh3VgYX8OTg8NLS7McaKrKxk4RUVPumA8FkT8ytOXrfkuD/XK/v5+0dubpfS2b28cEyXJf0hL/tIY/YJ6w69LaUnLtktg/n0SJ29M4uKZHeXiB2zbHpk9e3aNmWXLzwQ4DQxkAMBMHUXPkgVPSrSk+1oBrfUzOjo6dpQ8+8pSwXu9FDgnTeIBy7IfKZdLFWMMoiiOSwXvNY7j3txoBJf19/cTERn0DqG/H4IZNG/pqoEwMn8lJQWWFFYjUHFHyRrYsLzrU9RX1SPDS2T7lmtb29rWtqcZoDKCQz82Ds116jZXO8vWS3ePp3GlaHmpMvfESfqSs3pXjQwPL7HQO8QDAwNMRLpW85d2dNhrXNv+mzRNAmY2nudVQFiZGn5NpVJ6UaVS/PHs2VQbHh62WgBJt/zwvidmVtd9dXPNV39kxv0AsGPHkZMRFhG3fkYLYIlCoXBvsegNJrHzglTpD1lSPNhRKbm1um/iJC2WSoV/+djHP/Hf28fHTyEiPTCQsQR5eIl1+rJV/6W0ejkI24QQbiPQQdGTn1y/fNFlPT0rFWeDE9vWtra1rW1Pk1FGcgA2rlj0Hw/9+oW8YXlXeO915/Jd1y6+/Y6ruo4HgOH+JVaT8t3f3y/qdf+LWjOHUcK1uh8xMzf86MEgiN8wTaTz9PVsMQtmnoh2xsfHj6jXw8+EUexrwzxe80Nm5ihJt++p1S5ueQ/lk3txe/XsszZds+ih0asXmY0ruoK7f7GY1y8/5++a69C+ZdrWtra17WmwplNef1XXZ3Jwirb88ly+85pFt637yVnHAsDQEGTT6T9aq83x/eBGZuZa3U8afsiGmcMw+kGtVpvTCkxPBjQPA1DtdQz1en2BH0YjLcdtUmW4Vgs+Nh1Irb9m0YLRFV1bN65YpDYs7wrvvGZRvP7KxS8DmqzFtrWtbW1r21MXbeSOdv3yRW+87/rzeMOKRfFd1y7m0asX33/7UNdJ2WsmwWlsbOy5YRhtYGYerzVCpZnDKB5rNII3tQDDn5TzzoHKyiI/FkEQ/VOSpNzwQ643gro2zLVG8PVpQWr5OeeOXr1ofPTqReGmq7vSO69d/PCtVy46GcgIJe07qG1ta1vbnoIog/v7BQ0Omg1XdZ1hWeK3AJcYIDAaUcQvfsHrV9/BQ70SORlifHz8FNst3GBb8qQgCMOOSqkQhvHtgUreMLujY1MOTGa6mtKfCFDlyuXE443GBY5lf19rc5QxZk+5XJzpB+H3K6Xi2/N0JI+MdMuenpXqjqu6LrEtqhrDYdGzCkGkVuHkZ7143ry5ChhsK6G3rW1ta9s0dsg7+EwlAnhoaHFBSPqBbVGHMqwtSUIZ/n8veP3qO4b7M0JEE5yk5fyawCeFYVTrqJQKvh9ds23bYz05OFn7IzwcjA0NDcmsP+mpq1dldPisD6qzXL4+iaMlIGyybXtmoxHsKniFt9b98D+IyFSrVdHdPaKHh5dYZyxbfaXW/Oly0So0AhV3lK1F6s6HPkM0aFDtbUdRbWtb29p2WKOJZmrvynO+8vCvX8jrr+qKHvzVebx+xaIvABmjrUmI8H3/2LofbAnCmOsNf482zHU/+M6UyOTJRjZ7WX9//1Pq+Jspv3q9flQQhLdEccrjdX+HYeZ63b88f43s7+8XQ0O9khm0ccWim+67IUuD3v2LxXr06nNenIFrux7Vtra1rW1T7ZDYZEO5xtyma8871xLmfbWGSstFy234eq3nzvzk0BAkurub0YbrB9GVjm0/L47jWrlcnBEG8RWVUvHSSRHXLDI5BJAgDAwQEZlaELwISr3Ydd3Hdu3a9fNjjz12x9Tm3cMcTSlmlkS0bWxs7EJp4XrXsbsajWC8Ui6+o173txJRfwZkA4YIfNsKvC2K9a22RIUIBIhvDA8tObe7d27ADGqn+trWtra17Un6Zu6H2Dg019mwvGvNPdedy5uu7krv/vmicOOKc87MgKNXNiOM8XH/uznrbY9h5lrD/0kzungyqThmpiEeklkU438+CEOOFbMyzEEQPLx79+4zDkd0dhDHkR0D14/0g3BTFCfc8MPAMPPYWP31E+fajDivWvTWB248j9df1RU99OsX8oarFg20o6i2ta1tbTscDnmi32nxpQ/9+oV8x/Ku+KFfn8frl3f1N/8+wdir+e/I2Xp+nChu+OHvmNnp7+8XTxqchjJwGq/Xv8HM3Ai5tmvblj27dzw4ppm57qe/Z97oNFl1TwdI7dy587QwjHf5QaT8IFJhGNdqtej5GQANTYDUHcu7fnnfDefx6NWL0k1XL/I3XrP4ecwg5v52PaptbWtb23J7Qim+TC2iajYOLZ4FmE+GMXTBkfZ4XW+aocQXmPvFyAioh0jVouj5NujLYRQrx7HdVKlH4yj463KpkDCzONTUWw42oq+vT9fr9W+Wy+V31ur1+q47v6SCR65zyK7Q7s4za0fM/cA5cXHeSR7R3U323VMWUmZKFBYR3Tk+3nhzsehdGydp4nhuRenwB8z84moVGqhmi27oA3FszgdzsVCwig1f/SMR3jI0tKkNUG1rW9valtsTc4jVXkEEZovf1VG2j0tiNlKCYOiyE/tuCUdGRsSOHQPMzIJT9W3XccpKaRZCSJWotx1xxBEP54780GtOgMgkkmr/Xi6X31kbe9R/7OY3U+OhaicJq2TSRiHe9svC1nUfrNV37qw33/pUL2Rek7I6O8u/8IPwC6Wi5zYaflwuFRaN1/2P9PWRRu8QhoZ65bxLVm1Riv/VdaXVCFQsLfH6u1ecc2ZfX9W0U31/9kZDQ70yI870C+acRNPuiWvbIfhDZpatEnDTvEa0ao7+2UZQWRG/ah78xfkza2n6riDSulSUdiNIhxdcsubnzBDASEYpb4Rv6yiXltTqQdxRKbrjdf9rM2aUb8zBST15cBr7WqVSeff4nseCx1a/h1Tj3qJ0ZpHRigUJ3TnrGHvPni1fmDNnzqPcD3GogHgIpvOb4JP1RviKUrFwZhDGqWNbnxgfj64EsKV3zlzZ3w/RWaKvjQfmbVLQ0ZZFVhzTRwC8sbd3bpso8WfuV/raQyzb9iRtaGhIZrPzoKf4SQtZL6nJN87mmXyeB5/iq/YKoKobcfqmSlkeU28oBcDYkj4NAOuueIdc+A4oZp4VhNFnozjVnufYfhDf11kpfTInNBzSg9kKTmO7d321Uul8X23sUf+xVe9B6t9bknYZRqcsBEypYFl7xqN/PP2SDV9kHpJEfU+bMyAi5gzJU9/3/05r/TtjDJdLhWKa+p8m8l7HzKZ7ZESc+MqVuzes6PqW68jPBpFJLUmvva16zjyiwdFmA/TTddz9/RAD83qpOs3fegHgCcyyYgZN29s1WmUaxNP+sDD3C1Q3TXtuh3J+kw7i8SPdvpZBlU2W5p1Xn1dhk85XAKQQRidGOCUpkoDrC3pXrX8mOsre3t4n9J6RkRHq7u5uZjb+ZBvz/5QjJyLS99+/Z8Yxx5fPTaN0putaD+7Zs+cOImrkr5EAuNFonGZZ1vFKIVVQqO8p//HEEyl8KhnOh9WnHtSC5K8b3dhr680PrXYsWmBbREFkblpw8aqXcj/ESPew6OnpUeN1/186ysXLxut+2lEu2uONxrKZHR3Lc0q2PpSLMTIyInt6elStMfblSqnzQ7u3bQh33PZPKvHvK0urTNootiUZ2xYyCvWH5i9b/dWJB4hZ9uXfmwMdPdW7imakOF5vfKOjXHpXvREEtmW7zHhRsej8kXnYAvXoLUPnz46tdL0QmF3whOWH5qunL131ofao+D/HHW+v7Our6vXLFy+xJEa0NpqIDION50g3Tswd8y5a9QIiGM6mbf6fcdr5rl+3geqg1koQkRkf91/jFZxvAjiOSEBrDSLcT6CfGmN9r1CgewGg3vB/Xy4VXxiEMbTWkRR4XqlUeuSZAlAHF0EN9Qrqq+oNmx/s9mxxRpIYZUlpSeJ/A4B1r75cdi/sVjv9ncdJpneGUawq5aLdCML/zsFJHCo4ARA9PT2qNjb2hUqp80O7t64PHlv1LmFUvSysCmmTsiWJbVvIIOF3Lli2+tvM7AVBUFUK3+kkurZVoij7WH6q036GmWnXruCffRG9DkAJRDJJk48DeDXQbTDUK07pq+7YsLzrx55rfdgPtQZz313XLvxnek1159PRF8UMQQSz8equSywhXq41x8awRZTtarP1p8RIfO7016zankWJ0x9Tc5LxnVeffSqT9S6jOWEwCQG4jnSj0Px6/rJV1zYHWj5dN/jG5Ys+ZNk4WSmOGSQFQAwSzCwEANclClL9nQUXrVnbXI/HXbehXrlRPvRJ26ZjU83aMIiIjWAwBMCahCCkQsjPnXbRzY8yg6rVZpTNRETZxc3WF8wMZjCqvdQk0jwT7P772ZszJ/isZdmz0lQZAAQBwEzcXcaY7HYRgACIIKAA2sPaPOB59oY9e/bc3rrrPxQ/8X8scuI9YXiSNPixMVxOkiTNn1Xput5JjiM/HkbJ++uN4CZjTEgkFtXqgZZSCIDGisVC7c8uxdfyyPyVbQsYAxnF+q7yzMINDBAWvoOJiBuN4O2lUqGzVvcjQSRYq/4nEqntEzlhRPZQj6qP7/nnckfn3+9+bL3/6Op32TChJa0KGZOyFMSWJUQQmrctWLbq+9d9De62+2/84VEnveJVUZycNz7e+CBA/zkw0E/MLHbt2nU0ET3yVIIUERlmlrNnlx4Zr/uXl0vFjzcafsOS8gLf97uIaDWvvdwGqkay/EGc6HeD2aqUrOPqDXEhgB+ODCyRwEr1VF78kZElAlhpiOkvZnZaf7t7TMHzxMQlM4Yxs2Lh0e2xQ4R3Z2mt6SO7efMy52qMfE5HRb4viDSEEGBmzChbeCxOHADXYt7T44SbUQiD31ApOS8IQg1BgBDUvL+gNDCzw0K4kwFgbfVxAKIZBd0pHz7D80S/bRFcnvg+GMPIQ3SkykBp/j6AR/e6/4mJQGBwhlIAGQMQOMVolZ9JjnLmzPGCYftS17VLrmtPXX8Yk12EHK5AlP/kr4niFJ0zZj4YhvFPajr9OhFtfRo2j89kkwCU1Pp1hWKp7PtBnYgcABYRUZLEURwzpJSlUqnwagJQbwRMhNS2bUri5AEA/tM5uugpB6icHKFvHTpzDoFeFUbalApS+BH/7KSeldHayxfaZxOlO3bsqBjmtzb8MHVd143i5LoZnZ03H0r0NBE5UY+q18c/Uyp3fGzP1vX1x1a/04YObZIFGJMaIQiWJBHG5h1nLFv1/fuHl3jBWPLj3esvu1iHO+pHz33jrCSOZme7/kH+yEc+8t1yufKaWq32YiK6a5iHrR7qUU/dc8wE4N/8IPxbAB22bcs4jt8FYDUWzjTZQ/vHjRuWd/3edeTLlAaEMH8F4IcjWPm0PaSGjR+GWiljUh1Rfk8wgYEdmo3j0Fs3Xt31jfkXVTc9XgTEzHE9UNoYKGYjQVCNQFkEjv43ctdE1AhCpeKEGWDBAIjzKJBIbduVWGBefPPQ4sJ5fdUwf+u0QDFnznYCABZ4mZRk6r5KiSB50g83fTMYiEwq9rm32AjDghVATJytch6Vps80b9nZ2ckNP9gZhLFnjNEAU9aKktVjm7EUAGqm11vXN9v1u8/yPPtjiPHWPXtq7yGiq9qR1P42lCPNR/M0QUjzoauGmUMASbFYmKW1QRRFaaMRqPwaWAASx5ZOnJhr8tcfMlnt6bbHpbZmO3mQY3t/USzK2YaZg1ArNvJqAPBe+FECANvz/rJQ8J5tjImZGZLM1w4leprC1vtyudzxiT2P3dF4dNU7HdaRR7IAZsVCEDu2EHGq33nGxau+M/z9JV4wFv2n69LFWlMwdu/33J0P/u5vOjs7vwIAO7dt/nKpXH67UulMaTu/2rWrPq+HetTw8PBTMjww3wUKItpqGD/yCp4bx5FPRK/ZudM/jqhPY907LAAQQlzl2IQw0sxML9o4tPDEwUGYp496LCwQWWDYzLCYYQFkgchSykjPlQVjaDBP5h3MuUuALSISAEkSZDHo6aa4NoHCE0RWVjQmSSDJIAkiC2DbMFgKev5MW52VR0n7XfPu7pW6v79fMOGCVLEgka8TsvNE87ORraWQZp/PEmxkuWhZ5YK0iwVplzzpzKjYFgNHVuf10jPJYY6PgwAIY4zMKM8TAATObCJazdPDE9eFiCwhBCVJquuNIAHo6M4ZlSvH6v67iUg3G/Hb1uKLc/k4EE7MXK7XUSp6BTBd7Df03DCI3h7F8TAAWSoVC6VSoVgqFZ1KuViu+8FIpVT6Rl7ueMaA/+M65+6BboPBlczg14KZHUvIJDW3zlc3b8hz6zpDOvkGpTSklIU0VbfdcH35pibb5AmCExGRbjTGvlYqdb5v99Y7kq1r3uOyjmwhPRiTgZPrCBmE6n0Llq359v3DS7xgPPyRY8tlUaxCy/Y8rRp/d9SzX/yfALD+qsX/umPte9+nn/9hv3TcXxB0cEK57N6wa1f9giOOqGx8andsTMTJ91Sq3gkQPM+bCQ6XAvj3Ue9lBFwBraxf+WHqAyiWirLUCOnlAL47giwF9zS4clsIyre+e28oiEg2Am1cRywbXdH1Ilo6+LtmqmvaHITIFd8zd0TgZs3lfyutwBa37JMYMJRXSvJtvHE96UYRXgHg5v3x0fr783rdNTc+F4bPSRJOiSCYwUKAmFvXDABIsD35y97eqgEApXH/npr6gmBOIQTIGBklqmgMHhnNU3zPKJTifQ6YmZk9z3NsW4IZEFNOSBsgCALT8m47TdPUGAPbkv8WBMFtxWLx5na6b28bAHgwS3ncpIzZHkaRAiOqlIu/q1QoAvA9AN8bG/PPDqP4L43Wz3VsGxq4baxU/HYHPXPYewcFUFl6b9DcefV5FWXUC6PEUKkgoRTfSH3QvPYddl9fX+r7/vGG8aI0TcNCoVCIo6ja15epKwA4qFCylWFXq41/vVTqeO/urXfEW1e/m4wKLZIetFEsJbFrC+mH+oNnLFvzb8Pff5bn74l+6nnyoig2AREVVMrvOH3Zmu8CQCPlb4UPLf+7/7nlA8G22z8qjyJ2yse9PAGS44tF59d79uy5gIhuHx5mq6fn8Ia9ucKEIHI31hr+HyzLeonWGiD0MvM3AKj8hrlvw4qutZ4rl2SOjv8CwHfzzcHTEUeLA9MxmG0JkSTUD+Blo6P779VSxOQKAaWYqAXs8vLMQW5UQEA/obqJRkaztFr3vCO5CmB0tMqDT4BkQXt/LhOBmPlREHUQqARiiw1gGBcODfV+Chk1fJroaYkYHFxphOGXu54ohZGOstw/GsZwTQhxHDMb8FSInwAtBoAz+1bfD+CjBxP9TT2FKb/k6dasWt1EvX1VcyAW4F7rm6ctAaB7x5GctwMwDopFOA6G08o4ZABGSmkncXJ1FPMoAW7+FyEEYFjMAXiB4zhnKKWgtU4pr8UppRLXdew4UV9g5hc/3qXNWzp4Oj+S/zwuhX3K66nlPBiTxKpDdgEtn996Gff63OlqQtN9b/N3HR3lT085B8HM1hZA1tatMzNmlNYCWDvduR7K+fT3sxgYALW0BxzONTp0gKrmvU8qTU63HOvYVBlOEibDPAIAWzrmCQBQLF5WLnqdvh9EYRhGbMsVTb/0xPw5mbGx3V+sVDrem7H13m2zDiciJynIFF0p/SD98BnL1vzrzUOLCx02/7joiYuCSEdEosDMf3f6slu+u/m697qyQl+31dg76PiL49lz/8fatfkbZvttl8XM7JaPfUVii/hor1C8cceOsQvnzKF1w8PDVk/PYa9JiexBwYqC57y04YcaEIvGx6OTZswo3Mdr32EDSIlwk2OLJX6oQWzO2Tg0t0w02HhK2Xwjk1HedI6d8x0ug4QfaS2leOnoikUXzls6eN3+oijSILInHDK1XNzHTVcODfXK3t4qZ0y6wQM7lqFeicdxxPk3mxaAYNsmmaZ8K4C5jk3PSVJQnBgI4jPnuQ88n4DR6eps3d0rdQa0fFGGQCRtiyhVfB+A7VLguFQzT5wnM+momeLrBzA4CQ7VXtFKxejtncsYGMR+anuMA+TKmz1sRFX9uGvG/aJa3XRwrx3qlQfXH2aElDYppZqHaFzXFYEfXNHZWb5+f6BQrwdLhRTfklLOYmbDzEIIYcdxkti2/cJGo/HiSqUy0sxuNJ14izNkaqn8tZYGDgZc81QXPd7rm/1ETzSSax73/px3a9bmiTr4/NjFli2Qt58MlX+OmS4YyNfFqVar6hC4ABPnPjj4uK97SvrZDghQc/LdK6Q8x3MFMQNRonewE64BgEdOXqABQBL+AgAcx/HSVP3xhmuvvSdH64O6qM2u6KC264V2ZeZH9mxbP/7oqncVqAWchCBTKkg5XlcfPeOSNV9Ze+3CYpHNT4ue9Ro/0ImUwku1+bsFS1dfcfPQ4kIar/mhNNElD978gT1Hn/M1Z9a89zkAY/fd3+Ttt30sBUGUj31FYiE6stJRun5szL9wxozS2qeggGgAQKfpjUEYRwDsUslzG/XoJQDu29JxkQCugNH0xzg20JoNEZ1g7MqpANYB/fR4zuSQrbvpN/e9sRjQRJAmiwkYIEMEYcADm6975W9OXjU3fULgeYAIigFCP6jZ+3X7VeceKUg9V0KewOBOMAuyyAfTVsF8z2lLVz3QfO3+jmGil4g5o0fkv3UsiSThcRAesC3xnDhRYIIuFSzLD/TLAIyOdC8RGJxMrXKe3rvt54uPMymfGyUGAJNjS6hU3QaimVISUkXUBHUQsXBk7hAG94qkhobyBmEAI3O207or7hM4diGAdWb6LEbGgsNAP41gRKAb6OlZqZq0+EFUsfm6ro5YmVOFlnM4pVvm992yu3Vtstdmzd8P/uL8mQ2VnqINTibgCCJYxAgE0f9ogTvnv/aWeybW9wCkGCISJIQQQjQ3Ys2aFCzLKg4PD1vd3d171TyqGd+eOzpKy8fq9bpjOdelaWoo40oTEZmC56DWUC/Lt1D0eE68JTLQ9zN7sxvJcz1PHB0EwUOdnZ1bpkYOreCwc+fODs/znsMsTmbBc8hAQNIOMvJu3x+754lS4FuAVGd1uuhU6eJ5WvGRglUihLtlbGzHRiIKmtHV6OioNW/ePN6yZYs4+eSTmx+VHsB/Uu6jFDNTGIbPSZmPMxrHElEJWhspre3GJA8AuJ+IwiawHYxPbi21AIDv+8eRbT/PJPq5TFRmaCUhHzMm3Vwul+9qvm5oaEj29R1eYYSDJAjwGcwMxyZECW4//VUb9nB/vyDqUczs1uv++XGcoOA50Er9pq+vT+fkg4Ny9HPmzMkuqjfrrMb20fDRm//WCNIOS3cCnIoFKf1Q/cMZl6z+4u+/e16lYMyVpYJ4eSPUsecKN4jNuxcsXX352ssXFosuflr0xGv8sJjq3bd2Prbq0nDOGZ81R5z+fmZmuXvzt8yO2z7OYLJLx75cOxTPcT3rhvHx8b8kolWHE6Ry1gwBuK/eCNcXCm4XGIDAEgDfPfnkggYAT9u3x2m6E8ARji2tJDULAaxDddNTV5IYmQzxWtNgjk2UpOZhMB6xLfFCpY0GIFLFiWOJc5Jwz1/T4OD3ed6+tHPmJxbtTQDJIPj2q7pe4tn0HmP0eQx5lG0RpMxiJGOARBmkzPWNK7o2CSF+FGxNLydaNz1Q5vEbEwxRXhQjsMwKIsSMWy1JL8n7nsgYBhG/DMDXRkb2rvvltUC2tHlpuWiV/VDpTNoLMCR+T8S9liSAmAmkAdjMbCxlzETxgPsF0aC546qFL7Dkg9/fYIgJ4DljYPtY20lSvpP78ToahGmez9prFxY3Xi2vuutaOmr0amaccQMdY8FWe/DItuG5lxBtatw8dMZxs9zCPxiF1whDz3YdiZh4CYDf5hmQDE0JZsOKc8+Tkt/pq/TFhvn4gieFLbN4UOfrC2XCjSsWbQLzVdEO/U26dN14s8dt/+nCCacp2GRRo4bWPT09ajrHzsw0PDxszahUfl2rN1Y7rnNemqQRABuAzIuD8wCgSVwbr/ufLxeL3UEQGoaRBAFpWVIr/hsiGt22bVu5VOn8oEzS16dQz7GsoieE9VkA/4icnt3ipPWOHbXnd3QU3sNsLlTanOS6Dmwry3RrzQjDkGfMmLk5COPr48h8nYjufzyQagWAWiP8WwL/LbM+y7UKFtkEYwySJMHMWbPvbjSCHxDR53w//NvTTjvt/fVGmBxz7PFO3Q/YdVyZxOl7Afz3VFBpHsNO3z+uJJxLgzD6S2N4nuu6LqzsaWLD0FoDLNMoTjfHsb4xDOvfJKJ7Hw+kWv7O9TD8C0vI9xhtzieDWa7nQgiCMQCzQRQZDsJ4QyMIhtI4/sbMmTPHDnc93zrgrnZgpeYB0OgKOjXVDMcW4Bi3AsD1i3bbAGLfT04TUh6Xpik7tkXGqN9mKZHug3ZU3d07GACi3fc+svW2f/S0CmzpVAxYZ+DkSdtv6MvmL1v9xdu+f8YMb5a+suDJl/qhTjxHuH6k37vg4tXf3Di0pCzd8Gelgriw5uuUmS3pdFA8NlrauvqdydFd38Ls0z9gAJJj93xTb7/9MnMksaRjX2EsxEd4XvGXO3eOv4qIbjnMkVTGSqz7v7Wk6IoTBQIvzHd2zTrUjo0rukalFEs4S66dBgDNGsxTaaaZ4st6VNhkDAcbgr6gNA+BIbOWUkhl2LDAZZuv67oKF1Tr+4CD3M9O10wjZIksNuORJdbGPdFXLEnvtW1CkjC0Zo5TYygBM8EQQzBICEEVzxGLbEsswtHct/mqrr8mWv0/+xwHTfzTSh6DAYOIPSZxszYMzhpIkaYMBhZuWn7OEXMvXrOr9fO6B1YaDIIJuDD/KBaCZBDqFIbXQtDbDXPGhyEWIvtGwy1rUc03Ggw5o+BaC1LFE+w21xVIU2WqeY/YwECWYe2wpJVoOrvoydlxymAGXIdQa+ijvzmyKbjtysUvrHj0X64rjvdDDWaYRGmwycBkzpzt1N8PmjevV5xmP/wFQeYDni1FlBgQs4pio6LJy04MEoKo4DpioWOLhZYl3rhxqKt3ft/qTf39/WJwWvmtKRlIIpJSQqbyQJs2zpqTmRqNcNRz7PPSJBUZ+xM6J5kckfmGnPUHOl0IdDlu5iSVUvBcG2Njvj320Ngsp8O7ruC5i+qNEAAaJks5RdNlaup1/wOWZX3GcaxSnCgYo3QURRxNKUkkqTq1WCycCiRvGqvX30NE/7U/B9x07Nu3bz+m3NHxPc91X5kkCkmS6DAM08nFYhhjTqmUi/9SqzWOM8b4Qoi5QhBs20YWCEioVHXsU4PMv7tW8y92pPUN17WOTpVAHMeIo8jkkappfZ9Sal6xaM9zTOFtY2P1d+bnMC1INT9/69b6UZVO++tSyD4pJcIk1FrrJE3TqVUAadv2AtsSCxLL/pt6Pfw7Iho+nKUS8ThbW15XXdgBwolKAUliAEO3AcDznve8/KT0vGLRk0IIBGG0Gyivf+L1pz7DAN17zZm/U+Gjj84+YqZFbIQthSwXLbsR6E/OX7bq8xuH5pbtGV61WLBeGkQ6cRzhhLG5dMHFq//99h8uKJETX1Uq2hfWfJ0CsImI2ChIuxMq3GZvXfVOKx67l2YveD/POPldlkkDs+O2j6WNR38FBVdrnRxRLLq/HPf9xU118sMSqIyMNH3k740xSNMUzHz82NjYswBgtNrX7HLcJAhIE2YGTs6d41NHCe2erOXmu+GJHSQTZsGj34Pxs4InLYAUCMQMVfTEKUmEdxOB99Hd0/th68lpdm39GQhs2BV+t6NsvVcZjoPIJMoYTWANEAkpLCmEk7W1Zn4tirWqNVJVKsgXJQJDD928uDABeFNIBIbhNH/TbB4Fo1Oq+FY/1L7Ia0baGC2JjjaMcybrrxMpNrN2aGGnMTg3ig1AIMcW0MAmtzDrLgDFFj+d16CISe27FpLBUWJMqjhVmlOlOQ4jbUhQOJVBmDQKhpkbQaRNFBsVpyaJE2OIsPOiMxaf7Tn4BUk6fqyu0lQbncevosmY7AYwOAhzqnjoGzMq8kPM0I1IJ5pZ52tlWYIcKchmJknI1jeMjBmvq9RzxVxyxC/WX7PoqIGBQeYDE114Iox6Qs0REwNFRSs1fermkAgBAB3HURKGYZqmadjwQ+U4jiNnOj/2PHdRvRH4yPrtBDijv7c6376+Pj1e9/+5XC5+VWldrDeCJE1T3VLsd/JNe/NeTXw/CI3RR1RK5Z/u2VP7f3k9TE5TE+J6vX5UudJxQ8F1X1mv+1GSJPFkLA9DgEYWYfv1RhAw8G4DvK3eCGJjTBzHcZIkSRwnymBKX1wz8hsf91/jee5V2vDRDT8MoyhSzKwAsGVZtmXbLgCnmW5l5sT3g1BrXXZc5yeNRvjyppDAdJ+/Z8+eZ8+c6Q4XPbcvjuMkDMNoSiZsL8JHFEVpvRFEaapOEZJurNVqy5qR81MKUPkuDkVLHAXGTICRpBxLEqMAkCTHcL4jnUsAO45DAN1fqdC2J8oWIQKjH3T2pY2dLOlCP1I3kKCdDGwbq6UfPf3iVZ+5/cYFJVjl5TMq1stqfppIQVYQ6bfPX7rqio1DS8pOZ7FaKYmXj9dTlacKWhZfQdplUvF2uXXVO0W8+15r9rz327NOfafUyseO2y7T/qO/YkPFSOtkhi2sX4yPjy8mosPSJ9Wd9y9YFt3uh3Ej2zU7FcvyngsAzpnn5wxv3Jc9KZwCOG7j0FwnU8R5ipnH2eY8b2ABMefbad92hS2+mKQmpgm2MFtJajQJ+siGFS86Ab3Vvfq1iPZzrAbJVEIEDcJsuGrR6zsq1psbvkrBcAhwAEKhIC1bkjCGx7XmmudI6TlSMrPJe49kraGSUsE6t7HNXEoExjQ9TIJItHK3tTYAUJh7yW0Pac1b5CQHmksFSRB0ATBZI2oCcIGs8xxLnKi0UQAZKQmCMXzKhTfEACzD2KvFl4lpym3Y8oSzyJuGJZhlfozyABGHAEFQlv4SzFyxia9wLJoRhEoBsIjBDNKGWTW9CfWsVBtWLFrWUZaXjjVUwgwpAAvMcCwhAYY2Zrs2vIMEyHOlzBUfBBHsuq/Tzoo8SWp8gghcnU4EOOt9bjq5ZnM69AFabVoJDwY4uSmH1LxT8vts2xSHKPJUnQRgMbPLzKkx6RcZ/IpGIwjz554AaDAUhDAT2yMiPT7eeFu5VPxYww8DZtb556BUKlrlctEGcwrAVMpFz3EcJ9+geszQcRybQrHwDd9Pzs64MpkDbp7LwMAAMYv/KHjugnojiHOwk03yguM4rlcoFDzPK7ieVwbgEFEiiOa0nJcAILTWQrGayvJjZp4pLPo2g6G1VszsMQDbtq1KuSi11jWt1E4AqJSLNgDBYCs/zyRLZZsvM3MhPwdqPYexsbFZjuP9wnHs0+qNICUiq+lLhRBO3lNlV8pFx/M8O/8MAcA2xkTGGNiO95NaLVgyHZAfVoCalzcNGimfIy0q5RvtceNmCzBv3hyTfQDNA0COLQHmTY8bme3vIcxz7wteu2r9KX/5xwuIxRm7I8w945LVXxga6pVnjJ8aGSG+Nd5QY44lnCg1b1xw8ervDX9/iUdO9NNSQV4wXlcqX9RpHgoNaZeEirZZW9e8T+toPJpz+vutWae8S+jU5+23Xsb+Y7+yyK5EWqedtuP9Yteu8XPz3YB40hAAoFAoPEzgxxzHgWNbIOLjAODkCbAXdyvF+eaWj3QwqxNPj6k8ZGYiMImMFBHJeObcV/9xo9K4ynWEzZk+j1CaUS7KWUYnnyACY6D/QLsPNpn8adqasuztrTZrLe8ymlWOkMzMyrFIxrH5iQG6I1YLY6gXRIl6ZZSalQVXSgApCExEMk4Ma6Y3bxya61BfVU8Fc97nPiAwkSCAhcAfXVsgy9qDUs0AaMnayxfa1Jcd38T7LH6F44isdQAsksSAgF/lX2KYp7LsSAorZ/EN7BVJ5h/LnHEfKGOjMaxWyjcAqE6HASgzQfpmTlNjhKDjLElnBJExRCDbIioULKuYN/2SIa+5CQD4vcysyTQbaKFtS8g0NT+TzOcL454pSZ5JzC+OE3Oj6whiRpP5KBu+Nob4dfevOGNG39T17egAyOxv80S5g5LNmUXZD1s5YKjx8fFFjmUtDsIoxaSyedOvrJ/iS7iVIZBT0z3bcV6cR1sCgLBt27VtuyIELCIqNgkHvu8fJy35hTCMJnb3REiLxaIMw/DXjXqwlIi7BPGiuu//vzRN7ykUPJFHdDJNlbFty9Gc/ktT07MlfW/+/u8/+oZKpfiKeqbg4FK26SAiWETkJWkyEoXhF+Mk+WIcRzdZmbmZAsdeChuK2Uy9dSURcT0I+krFwjFRFEdNooRtSam1fqgRJn9lSToz8OunS4Fz/DD+d9u2SNAEgcVRSoWu5873/ehF+TmILFuQnYO0nX8pFr15tXqQEpGdM1K5VCq6YHowDMJ/qwfBO+t+2B9F8RrP8+wWFqTFzIqIHBB/d9u2bWUcBsFja//EhexhIW2OdQsWEmXAKfaUdhTGsh1DTzMq+EiSYBBIIARvfeLpvb0jKe6HwACY6OZHm9RYokHNDFpAWHHHVYt0qs2MM5et/mlGM49+XPTkq2oNlRKRfUCUMBrCLos0ekw+cvNb9ZwXfMHMnv9+wWzM2JZv6+23fYyPBOziUS9lo6NZpXLh576fvJKI1j6ZpsFmNJnR6McuhF0sJEnCWqePZYm9jGhAEA8z64TAEkTlQOqjAOzAAeR3Dg+RgzVzSzIij6iEloIZtHE5fyFReikJcvNkiPADbRwbb9l4ddfXiQY38dqFNqbpUM8VBrLKVgvdmWjQbFp+zikgPo8J0vMEDAOlghS7x5PVpy9d/YYpH3XvbSuWrBIqWi8Ix+sskkKqGCDM1XbHqQA2TF0rQg5+GZc+U3YFu9n9QL9l4J3Zy0hEsWFBmOscbZ0GYH21mlHp116+0GbgpSrb1ApJJBNltjqWXsMM2riCmfZtTBKpmiaa1JztArL9ANAkcUxD9ce2baBKQTTdfS7kx8aADTMTQZQKFvxQbVeKb2PC1ihG6tjiYQCY6z58EgxeZBjCcYRkZniuFHVfrZt38eq/mnLIjz40tHhpncxtUuIUndexktSQZdGRgXEWAvgNqr0CvdnfOgCuM2lj9nKoOpOJFePTzStqWq0WvNhy5PeZYecpKiLAGGPIDyJDin8zBZimvf+TJNHMLIrFoh2GYaDS9I8AjRpbBjDq101mYL3uf6Bc9o6o1f0YIIsIqed5XhQnV5VLxUumfOyt9Xr950mS/tFznZPiJNVEJHw/SKWULxn3/UU5mUrmUYRTqwcfiZPUoEVJw5KChBCRSvVbOiql6t7n77/Wde3/gG1XtNbc0guVlQT1Xudr8v99TU6vc6SUwrZtaYxGEqeXzJhRWNPy+q0A1tXrQalULry10QjSJghKKTmh+CXINlfUrDvF9Xh+wvptjSBKhaBmupXLpZIVR9F1xqRv7ujo2NnyXH+6EQSfdRznY3EcJ/mGwUmSJKmUi88j4G1E9PUnDVDcD1Gd10u9vU2hymw3PDpaFUNDvdLgwSOEyJ96QuPZpSNTHuqVVVQxNNQrC4XCPVNTNwDx0FCv6D2EGUA0CIPBSXZQkxqbpbr6BdHgtQCw9tqFRc/wjwuOuMgPlHo8cJq40kZDyoJM6lsK21a9Kz168bdp9ukfBAA5tvkbZuf6TyXH95ylhDWrJAUfkXL6q3q9fhqA7YfS6DY01Ctbaws0Y8Y+67VuT1UMDfVCOA8EnJDPTBUAZQs4kod65WgVcmho7we9F8DAE2xaffzFn9ioE4GkMEZkRIHVd2xcvujKUlG+KV9rqZm5UrDcWkN9CsAl69Y1Mz5kpnclWRTaPe9IbhIGEi1m2hZuC0KtQbABYkdCatAXuB/ige4lzgN5/tt1Y/vM81aOb1ze9d/lkvVW39cGBIsI7DrCiVNzEoAN+yiCE2mTa9gDBCkAnR+hw3p1GCESQnjaMDPYFAuW3fDNiwFsKD92mwVAO0daC6TAaZn/ARxHwCTmlue/Zt3Om4cWFyoOG214byo9kQHztFtCITDxJ9HazDPFIvJkCZDZa0mBWeYE4FQQpBTEjUh/znWdr55y4e937FPvSvQMcsV9YWR0TlVXjs02CN8AA/ePLPEm1ndHbJ/Qe0s0enXXDcWCdWojUBpEQghSri3sIMyi/ZE526lZuhwfH4eQDmdpUzI5yJooipmJL641Gs8lJg8CgpgcAzgwOAoC86QQL5FCIooiI4Sw8+pT5BUKhTSORoqdxbV7yfLwRI0ryyPm62aMoXK5JOI4uRYsL6t0eHdOs0kq1RvB66I45aafICInjpNAJvh7ZqYtW7Y4J598sgKABx54wK5UKtvHxxufLRZK/18UJyaPJpTrOrYJwksArGqmDuth+ELLkqfHcZIQkcyPTxc8z6rV6h+ZMaOjmqcLuSUIvKbWCD9SLnrfafiByaOZZhQJKTMBlJERUE8PaWZ2635Q8INoM4hSbYy22LhJnKyZMaO8hpkdAGZkZATPfe5z7e3btytNZkhr89Y8fcjNFDwzTphaH09J/79CoWD5vh/lZBXjua4IwuD+KAxeP2fOnDoz2zlYEgBdKZU+Pl5vzC0WC68NwyhGJloLrQ0z8LbNmzdffsopp8RPCqAyAGkF94mejQTYhI0rFnmZCjGBmHfuPadoX+XnyebN6pPc1U/n5ga5v79f9HaPFMV4VC148pWNQKcgsujgfXCW7nM6kdek9DGLvm3mLPigJBJyz91fF1tXvTs+etHlDas4cwbH8ecr5fJuHOIcqcebnpr/XQNVrP31wm1eLFMmSM8RIo7YoYm/Pw3GaO2nt2Bl+Wdm0G1V/pyMdS8JcjKV6gkJpItHV3S9aN7S1b8DAKGFaZZeMl4baQAWWoC9uSZn9q5aBWSkhGZkVa1uook1G1wZ7Z2GBDYA/5NxoTgTUGJmKQBWKLSmECfo6yb7e0sUCzAKay9faD+6ofTQ7DPCOwuWOCtMmDFBrDPdAP79xGOcLL8D7ikVLJkP6SSZ0Sd+CwDFzkBQ4Il922h5gp4x/T1IAjQJaq2ps4H8KbRcTQRL5grgzESGADJgOLaUSaI/cfrS1f/cfH+12itaBzA+/5ILb/1j9cYFx8xx+bEdMT3LS2nj9pBe/qb1QfZ87bu+G5fT1pz6qBksgIzqTyJLG7ZaJ4B6fqVbaqVSKaVc1323ZVlZRwXtK3dUbwSstZ4Amtwx20ZrJYT98ZZCflOpirXJFZjz9zCzLpdLMgjjX1VK3mtb6inNniwiorReD8+WljwhJ0QIALpULFgNP/hteWbp/vz7Wx1pJt8m+JcNP9xj2fZMrVSanZsGgBfuFdUp88pCqUgNXzefIO26ruUHwabOzsrl+XlMNO3mo9oFgB/W6v4/eZ53Qh4J5uUegcQkopXFCCCplIqvwqSCA23dulUcffTRUX5fJ1OvZb1efySO02aTvGFmK6NrYEZzzXt6eszatWttBr88imLka8sAtG1bMlbqS01wojxN3ySdMLMZD4LPKKX/koSwsqw1ZBjFLIScd9xxx52OaRQtnhBAbVzR9WkSNI81GxAE5/3ZTCyIkTJ4QRgZaMMM4gWjK7p+ZLJAwuT0T8rlXYiJBDHLLFVDlh+am0+/ePUXD9RHcdC+k0EDA6BXL/yFx2Py+nLZPn+8oRIiOHwI6S82CtIqCxVupcduuVQdvfjbYvb89xMAtWv0C53b1r5fmBd8+cMzZx75lWZK6okca7OPpaCtzxjmmSSgkLUjCs0kiVjkmR3OVGXBqHMFhA4BCKUZENw/umLRGw3gUJ6dIkAQQRdd6dQjc8MZF6/6zmGbwJv3CwEEEhAwxgGAdVcstM6+dPWmDcvP+Y+Osn1praF0Jo7K7NhSJCkPMOMviGCMhMrp2yCaLMTiAP1RTVWK1jXeeMPiWZTyEaxMSZFwbRiXjJ0qqFOU3qvQlFV/rKmKcE0eE5lcPoo4Z9gZhn3MMbDPvnRlsGH5ohHbprOihA0TiSgxMMDZm6/r6jj5gtX1PPnWM1EpAFlRZJRh+m2WhgO4TJImN1V5ShNsm0lQ7m0hkVCTkD25q512QzZzJhA2gPwEiMCCQcaRwokTfdu8GYUv8FCvxGhTfWPvzVC+nvsqtP8NsHHonKPh0KzUiLINdiCFQ0anhnm+UgwwZJPywvu7cp2dQCNszraauIOy0Q9JkiRJq5rIVMkf2Xy9MUY7jmN5ro3x8fo7Z8zo+GOLgoRoYmCeSjQ51Y+FECJJkigK6u/PnWazNaQ5oNTKr99Cz3Ph+0GCXHqJCCAh1uVRgdt06g8//DCdcMIJNJGJawTbXMuaqZUSecQGBj27VuPZRLSTmanuhy9IlW6tlxnbEggjtKqH8xSaPRFRUmv4Nzu2fF2SICd3sZRSQqppywTBdJfhoYceKlTmzDnaUqKiKLVIkYQNJqa5Ey3qefNtvphuKwHl1FNPPcUYPJtIpy0kE/KDMLAl3Zi/d8q9NTEE9tZaI9hcKhbnBkFgiEgYw8bzbCuJ9aInDVAALuws2S+IEo2pyQYCIUlNM8/PgugYxxZvaF7gPEWxb5rdMMpFC0GYFAB8caA1Ljv0iArcD2yx5uhE7/lVEOoXCiLHGG6Kfx4C6CkIu0wq2m5tXfV35phF3+IjF7xfOo4tHrvt0x86ZeaRX20+6FOlVppSKTiAxEeHJa1Y85tLBTkr1TmKT5mPIwhQmvOdpkCcGGYCG83k2WKxZdFinsIQ05rRUbHgx0kdwHcw78k38+Y0oWbx2RARkZGiFXTvuJY+74f6DVJSURswgWQjUMZz5UtGly96FbDqWim0UZryHTXnHhnAfqSOWqcHb7x20fmk+CJDdB5CfhaDZwHCc4lAQkJYDDICUWyYMvV1NOtKbKZEtzRZA5uMWPJ7VrS+1tyUpOKDnFGTKVVsLEknpDGfQYTf3XFV1/HMtChMsv2Y5wiEsd6U7NDrAUDNsNnSLDOGxyQvhAgcNwFqAMC8/G+GJ+7WXCRCTFD9R/ZeGz8uCOKEiKlJsyQwC8uSSJX5KfWsVMPDS6yewf1H2M31HRqCPKOw6BXM9NpUmS4QHceGZ3oSlhD5NZISyvDk+uaCuoax7/q2kO6YBabRnGvdJjTrKDQ5qBEagHAcR7iOJZJE7a7V/A/OmNHxw2l7jWhSFT3/LF3wPKfhB7+fM2fOXXmNWE1PfcdJeQTXjMikH0SG2fy/WiNYJnLR32zG1RHU8EPKP48JOCGO4wlCgdaaAZ4D1OcA2AnAA/MpOXg25ZNIKQNirDtA/SyTQGPcl9+nphn4MzO03rd+2bouu3fXFziOfJUBugXhRNZ8FEN1OMISwhNoDsVMkmSab6a9nhKyrOOLtlMIwyhpRphCCoeN2bJjx85HTzzxROZpdinNunyt4W+QAnObRE4hSBFBEtEpT74GlfVNTADSXnKJk7ecySrnGdfVTKLo1AOeGNxmDDcX/bAloDIRyxsSAJ9eX110v+vRD4wgqbXRyBzQE3fUrCHtMqXhNtq69t3pced8xe6c+66/PXreu78LAL6vB1PtzyCi9+eheROozNQLtZ/nVzR9S1OyJkvZMBiEJnWgyTPPadrGmL37eiaE8VrWvqlm8OQzeyRITC4eN6XInexc75v5HHNf9Tmir696/4aruv69s8O+bKyRagLJpg4PE3+cGT/fuNwOSagJ3zA1cmptPG4SYO5Y0fUiwfgMDF7kepLYZNQ1rWHArJRBXrJnACyzPH8z1gOS1IDyHXD3vCN5SjnNJdrbVzKAB6NMapxD9w8hJ486tjhWaTbEbDzXsnxfvQjA74WgRbakI5TmFCDYNskwod+cfWmmYHHHf6bEZWlNZEYIJqM/ME30QQ1MZry1lmRZOS2jhe3KzNQ89qZVUsmNCXH0LCojAKkyEESjDBB2HLl/CaD+fkF9g/qO5YsucG181pLyLMsCLJWRS5SG0doobYhzXgwoX9+WfWG2YMLwvkSHGglh71vMBzI1c+vAt2eqDLTWD4Zxcm0Shf86Y8aM+/bXCGsYYopuriYBCMKalrSemRaggON576gNWmuyLOsoIcRRObjk/it7TqXMAkiVptoYM6H7x8wspZRs2MnrcAUh7UoL6BAzyzhJYAweOBDBI3+Oa1NXlpkhpTUdGOhtjcbRHdL6nNLmr4ulgp2mGkopGKM1gFRrDa1100dRay/nxEaaJzY02Vok+ijL21uuyrZtRHG0+8QTTwwP4N+yNWc83HKeLYQPPuLJs/gEXTneUKPMnBqGNTHqmyFAiMHoEoJOAxMZYFcY6RGSMGwm0+ZsoIWEMswmezLJjNVSjyRuzh9QftIhVOu1Gl5iUc/KH61fcW7DtfnHBFFMldF0iDOHDKfGtkvGUrvch/7wnvfNf+3wdwHg3t99cID1nn9y3CMwPj7uAFs+QHRKAoAbjT1num55xpo1a1bRfmTsvYZIY5uHosjMBJAwwbDOdtDZrn7SQYksx14gwl8QUUVKcJzoVUmKLQxys405ExMxEevxGmwizqTOD6Au/gQCqL2iVRBg1OR6jo5WmRl0x3L51bqfvtWxxJFKZfTsKDHKc+SiDcu7Lkwgbi0QYAwJyvE3p2DvBSBDQ72SaFBvuKrrbxwp/j8SZCWJVlGsVY6RwpLkOrYQkiibuARCnBpEsWnZRB2YtDJddC2YdcfcumaA6A2/37NhxaKVliX+KtUqVzsHSNKLAfwzMb/EsiSUVpoZjh8aNhC/bObcbv/hlA1G1vVMYMC29j02KfVeLU+TZKCMgLBXncbWRCmREASjWWRaSiyUYibQTgKYe+fuR4w0095bv2LROwoOXU4g+JEyk/tLkgVPCClJiKzABSGAOMnWN697EcBZ462ZvgF7mmGNLKWUcRz9No5oC5q9QAJsDLPIUq4RMT/ATGsrlcIdRFSbGiFMt+nPa+HN3hsopcGM/yEiHh4e3l9VFQwutzhp0dzgCTEZaTRBKosmJ/+/lFLSXnlZgm1bCIPsc6SUNk9uNCb2j8YYFkIHB+PPsnOjJqWds+PSYuoGOIqi55OQv3Rs6zn1RqAbjaBZf2IhRMFxHJm9N1svBtBoBBMN1C2ZsanpOm9y08uCmU3GOaDkIEvXSWvtLgcpMKjwpAHq9ItWffZAL9i4YtEnHVt8ihlIUrNl/sWrLzk8hIcnYd0jBiAsWPrHq2+/8pyLi5680rFFOU6NEQehmj3lQWYhyLguLD+yP7Jg6fC/ZcXic79qxkY+8OiqbfXjz/16RdqdBjjZMLOMDa4gxlu0Suicc87ZvKdefycR3dS8kZrne2LfLSGASw/2WDZ/7XlufMKsuxhcdCwh44g+O/+SW37++MzHJ1d/oilNohPBc8sMp8FBmIF5vfLMvur29csXfaHoiS+nqVYgSCJozSxJ4LIiR2/XTBGIXN57F07NCKpZc7qj2vUiyxbfU4YFa04hINjAtm0h09QorXCzr/heALtE/mAxmfNsW5ybppwxksDCEgKpegLzppjiHTvmmOoQBPpgCBgBc0a7JlCqDGD4zPXXLDoKBou0MWCGZVtCJNrcy8XoluZHzZlh826N1iwsCQIZ7H0fVieZACavUVE2s5gf7wblPPQmpjxhSjASrA9U0yOq6juu6lrsWPTNJGXDxhhBZBkGFRxBiTImjPUaAh4AsBtADKYY4PNdW5yXqKw0ykAGUNM8VR0dHVxv+C3+ORMYdRzHSeLwa6VycfnBPYMTqtkHIgNJmWldNKOgXD+RxjIywQGk1XgfLUAWQlCaqseIUGshMYDZEDLmZEtpLb8K2Z0skiQxtiVqeSSWSkuaffImRNIY2fn4t2LeYzplk6ihW2t35pFHHikmSv+sUnKfkw14hM3MDhGR4zgUx/E9YRSuJxIPMXMigBSgowC8PY+kzEQkJzIgGR0dpRyU49aTJCKSUoAIhceLAFvqiZMbgrwBzBh+0nJHVpMGXW0p5lYBlMt164JGRd2JhxIpkNWhmEtrL19o3zfzOWZ/LLUmBb0XvcDE6ITDmOeb6GuoL9i9e/POZz1r4Y23D537Wq/AKzxHdMRpFkll07QPnPLL5wOx6wgrDNRlC5at+TIAbLx60Vc9Bx+IEy/w4k2VbRu++IWTzv38RwHgkQ3f+b5dOu7NsGeMF48413NdnGILq+r7/gIiemRf5eSMmdZcW5qyXkNDvbJ3TpWqO3pZ2w8dQ+Aig7RSkEKy5qFeOQrITdMw+UYPE808r79M2XdiX9miXDXijlJ4ed0vvN226DStWDPBSpUxAL1QAcuIabsl6USls5lQlOW8s1RDN9A7krU0CAsfc2whg0gnBDjM0K4jZar0ainx/rmvXXXL1GPdsKLrI54jzlVK6XxyLVkWwUqnbxilaXrymKC7u1eaCUYU8e/D2MRCkMMMVorBRHOEootI8Empynb+lkVQhkYWvGK9P9y/xOoZXKkeA+BlqtKTKYX8SFIxDWgyZWEnZVJOfIAON2Ep2kt/IytjZhGA2b+gULNlRBB91JYkE8UJgWwwjOcIkWqzwZB65+kXrfvDPut7VddHXFecFyvFzaTv/kgSOc289a4RzCyzAiSV8vSSnI6FOjIy0gQVc1DiooymxuEEQ4+ZAXlAhmtO++EdkyVJZgDG8zwZhf5HS6XSTx5+GM4JJ0A1P/fhhx8WJ5xwAm3dupUA4Oijj2YA2ArQ0QAeffRRPvbYY8OMJ9LZaPjhmBBiZn6eBCD1PFcGUfh8Zl51oPQjjDmmxa+1rhUBwJYtW+Qpp5yiGo3GG0ql4oJa3U+FEE6eaoQQIkyT9H1je3b95MQTTwxbvyAIghOUxt/kJA3Dkznuva6oJt7T/M58fURGBsHshx56qED7H3SY0w7pqJaUnyCCkVKAQDueNEDtjwY9PLyE6MIb9MarusZyNAQDlY4TZKHvwmqtucPwff/YNE29JCEpRLqNZs+uPVVTG5sRiu+Hl1qO8+9HHDnvls23fO6vTll82U13VLteVSiIFa4tjogSowUdON2XRU5sCq4lG6H6+IJlaz6fO8CvFV35vjBWYcG1in5U+MrpOThtWN719eCBK94SBOMByPIqx10Qz17wKVUpF2fV6/6FAL4DjEwoJ7cwqSas0WgcI6V04zgWAMZmzJixm/OIYuPVXUU2VELWsRizJXfQ0qoeGup9XLr6IdlIi8veH4VmSiQ8NNQr+l5R9TdctejTQtBPFQzAJIjY5Dun9xBQmiitcebnSGS7rEqlQTQIs2HF2ScAWBRGWmfSP2SkEFJps8fWWHbKstX/wwxRrfZSL4At5br1SCHUtCeaqQ1PXMNJFlzmsPehmQNqr4m6+Vur1V7qy9UiRkYKm+eMRXc5jjgjirWZSNgJ834GVcCAAaTSDGZcD4C6uzPmTxLZ7NlZG9REYTE354D51FycaKK2QaZ7Sj1JBJoMiZbJWpP0v/2oKE1M/l1/zaKjSPO5YaRVXmRWTJCpMuMKuveMi9bdnc3fmsvV6iY6M19fMRbNoqyYy3ulfKdRYspCChZCSGit89pgpqfEDJ3rWfJhUbcWe7EBBQDKJiAesA6bz2IT9+fHmwszQ0kBaYBjc6ZgcijH2GTi1f1gExFOyp97OXGbGbyciH7AvL+RUEy1euMcpXmCATjJopcEACeffHJGXTT0epMzJJu4Uip6lu+HnymXi/9fC3WdAIiRkREGcHyzdtWMElsIXpg3b14mtpDajwZhrFvSjBRFMUspn12cMePZzHwXphcLyCrDmhfk52DlnyG1NpByQlnoSVz2/WXR8ofFkNijTa7lApqFEJnK7siwzBh7+H6hULp71qzSZscrfnBKyHfYrL8/A6fdu4NnGWO+nGoR7t709XP1Yz+7ccPynuee0bv6d7XYvMowdnmOlHyAFAgzmARycNIfW3Dx6n8BgA1Xd32pXLDeF0QqKnpWIYzU505f+scPZ8C1+MsFT743UTKV7uyC5c70ag+tKO+686tpdgMldrYznP5Gbv5rIH5tmO4ulcp3S2lnaglze2XuVI8iwV7+33WH+NFmpISn0PbRz2v+v2kC9Ezupl/cqU+sJqn+vWMLKxN2nRhncSwROrP0y6RbbRZrvfvCzN0J+XwCzWBwygwBZuM5AlrzulOWrf6f4f4lFhFMX19VU19VP1IIdU/PSsWS5+Q9sZoORIrhiWuteN8i9ETz9MjIEtnTs1KB+Q+ONeGYOfe8pwGwGIAUJFVq9lBq/gCA0d0yL2qSwbe3mISZZpOmuYVvnCtOawYR0qmdg0bJZt1+X0bSfqwpUcaGTwHREfkJWUxg1xaCDW4946K1dw/3L7Ga1P6+vqq+vVFRPT0rlWF+Vk52ooO9e6SUe/kSykkIh+PeHBgYaLpCmsyKZVkoy5KAPqCvyT0/rYniFE16elau0ADTS1oih6k/IstwDMmhoSHJzKLlv629/JzhtZYlm9RrAmBFYZTatv2aej2enwOjk/cOyTw1ZxqNRrdlWQtytXOxN1VuYv30Wl5rk6ATTJbREDnoSz+I2Gb9yxx88vJCJj3U3d1tlOJjPM9tjj3SyFmZLWDMANCI99yltXnMtu2JNgFmNsWCazuwXp0HG3KatCzVatFcy7bmRlFk8pwoCyFkHMdpzPyHpwygkKcJmM1DUWLy3THKgZRzAGB0xw6Rb5HvcRzLEkKCgBdMYfMcNhsYaO4uxgmyiF2bvpbu3vwt3/EKc6UMfnn7UNdJZy9bfUsS6lcTsMuxhDTTsAib/TkFR2SR08WrPpdHTl8ue9aH/UiFpYLlNSLz+XlLV38sj5y+VnDFh8LYJAyWYE3GaBbODIp3r3Yb9d27HGfmLzOH173fc280GkeC+QQicixLWkTyXgDY8tBj+a5fnCpJSIAlQNsf3fnYrvzcn1KA2n91efooeKKZVuOftM5ULXM2t8hUW6YhouT/PlROMgUAhYIlSWStGRnUKG32oqP390Mwg4aGILt3HMk81Cuh6bysT4dlawFH51OEpjLhmnR3oskwkQRZ655zn9ibKMP/naqmY2ZmQBnDafYdGXgCWDe/b83WppgeAByPVrIr53qC+0/xWdYEl4CakyBzr2l6843IQPOYihbnCu57pdkYgHqcmpttyLMtspqNimKS/CKaqdbm+jJnG6TN173SBXBeGGdR8ePeJB0dk5/XrIw3wwcpzVN9hxIBZv9agBO3XbHo/j5J0q3IBFwNABnHcWLb9kt2764tyenpdjNFhUzI1eweb/zlRRctveeCC1+1qeGHd11w4as2XXTR0i21RvjTpoBrdo9ZV/t+qFrUIignO5SEND/dvXv3s4goySfsaiJKgiA4kUh+k0g0p/U2R2UYrTUAOSHxtBALRUY9181zao4r4QTOhOJEC8tY5GSSl+RswIlj0pphJll8YGZ51FFHNQg07DpWK9GBojgxwhLvGx8fP4KIUma2mdlqnicRGZL6HxzH9phZ5d9tCkWPGbx2Zqm08akDqHzxS2V5HzP2AIBrC2GzOQUAnDPLeZ+pvB0AojgFgOcPD2f5zqdmp088c+YxDwgHH0/Gbi1Jp1IKIg4dW5zqeeKXtw91nbSgb80f/cRcxOC6YwvRClKZ2CnrYkHIIFL/OBE5rVj85UrJ+pAf6rjoWoUg1P9y+kW3XJaRRLr+tVKy3hfGStPkTQywYSktNvEOe9dd37q0WKQHmfvF4OB+6ZgArLmOk2lvNfww1BbuAYDkxN2cU3/m2jZBCpJE/EjPWx+M8nrj0wpQBLAxDGFNH4XmoqHi9EtWD2uDXxQ8aU3QlPcT1Yh8CU5s5OoMQu/UGRfUyjkAMk2NkoSFd1599qk9gyvV4CAMEbivD5r6qnqj9dA7bJvmKs1JXtliIhilGLSfPp1mcZv3/p1oRnLd+XBCxy7+LozNLkkkRN5PwwATs6FcvRxENzSjrqm4k8uBMYFNdp/BWEpPDCycAFI9SagiwBCYm20pA/sUeZD3AGS7l9ZEn9rPWJNJyTLapRQbcCZaymARp0aDcOaG5YtO6+mZXF+iqu7rq+ok2v0hxxHPTpVRU69jK2Fm4nf1Ok1XQNOGIQ+zdiTv3fDbUp0XB/QXOTNwjxC0vFQsTKS5iGC01sItuv9fvR7PmwIgcRAEJ3qO/VXbtp5t2/YpruueLKU8xbatk4iwLo8qiJlFuezezsy/KhULbg7SBMBKkkQ7jjPf8Yo31/1woNEIX9loRH9Z98PPMsQtQsrnK5WmebPwRISYZasmHj1JRDGBajmzMM3/GBaLBcGkLyAi3dNDiog4/0nGfX+x7VhvDcNQtySEiZkhcl5AtUXthyVfESdpk03IADhJUmVLeZztej/zfT6OiFIiUjmgc60RfFwK682+H8S5j2NmNtmuU3z3cKR2H3eX9LDj7AbjYSEI0gIMMBcAcM/1+ZMpR8Mw1kqlmhknLFwYn9ya5zxMtSdJRGbz5qwDumTR15Pgf94krUIqhHaCUMeOI05zHLruthWLnn3mxat+H4V8EQG+YwnRVGcWxLqjZMkg1J85/eI1nwWAjcsXfbFSFB/yAx2VCtINI/W5eUtXfbwJTqWi9f5GoFTehJ1HOmykJCEEpbFSr3t21z9exRlt2hyo7GAML3QdmyzLIjA/0uG692VpmYE0f9HphgHPEWBQJsEyzQiJpz58YmP4wFFwtZqlkizCZ7Q2Sgg6GLYP5s3JVPClKzYaw1ttWyAX/GHD0Azq0Cx/NrrinJduHFo8a/0vzp+56apz54+u6PoXIfCvWrMhwJqQCMqFFqZzoLkjsqjl0JqJsug5hWYTLff3Qzz/NSt3EnCL4wgyWa+0IGbBRIIZlh8qDZjf5IyxibXZHQUiL0JPxihZa5hhaz912Im2Q85YcjkaTI2US0eGBi2bPWoZw2jbB95Y7pZiiwE/Zsm8ogQSyNKdHVKgumH5ua+6dej8ORuHFs/aeHXX3PUruv4VRJ9VqVFoadegpsBey2yliS+qVHi6ugTz4cOmgYGB/dHo2RhAP36yhgEmo9OvRVEcyCykEMxwtNZsCflckL65Vgu+Wqv5l9R8/6J63R9QGn+0LHlyre6nSZLoKIqUFEI3/OhRo5LLp6orSIGBVCltZ81fRESCiEQQhArMxxYLXr/rudd7BfcX5aL3cSI6Jk1TJYR0MUVlI59XMkGSyD31HZZlcR5BaQAiCMJUCvqnuh++u9FoHD0+Pn7Enj3hs8fr/gdtYV0HULFJesgiHmRySs06aTXbJDGz6CgWfx8n6upyqSCRyz4RkYiTJBAkX2o4vK3eCL4xXg8+XKs1+ht+eEupWPisUiptUveZOfY8z67Vg9tLJe9HhwMDxAHqEjw01Ct7elYqEny3bRFyFfgzAeD2xtZM76lgr09Vuo2Z2fPcAgvVlbN0xGECJ4uI9O7dwYknnBCubUT8DQCY96qbqlrjDQLCSElOI1BJwZPPdyWuvX35Oaec2bf6pjDUlxAhtiQRGGmpaFn1wHx+/tLVn8wAaNEXKiX5kUag41JBemGkv9Ca1isXrff7GThZNKnzraQgQUCQaiw7a9maFcPDwxYdmMSQyRAIdBsGXMcGZ7swNTw8bBERP/iL82cy0dw0NVkvBrC5tej/lFj3RK1EN7fJDBgmMsTQZnKezrRR1NBQrzxt6ap1cco/qhSl2F9jdp6jipu8jKGhXnnKhatrRKh6rhRgTrIkIVnMrBhYwKBfwTbrRZLeocms9Tx5WdajAcmTQ1kzPb5shbMaYFOFnyY6hWUzI8STDkAtvO85TRFidGNJNhrBZOMzsgeOrKbGo+sQac3rkfqbsj8PTjrNoyb9IGeNSoLABgRDal+JSM5VLLJkIMlMUjAr5WBgCtU4lQxildWo2EymNHn6+lbLc3v+RTfXBdHyUlGS4Sbdly0waxDNk9L83LHSTXD4DjZ0a8mV7wez5kzpm6bmxKUQ+3I+arXsiWhSAiYbNQ8fQE1EjWwmuDHZfWaMMRAt86j2E0UZZojOzs7Nyqj+YsG1J6MoElEUaSllR6VS+EChWKh6jreiXC72SymODcMoFRn3xgAwjmNJMP/DjBkz9uRpNG5qBpZKpTVhFF5W8NxmL2mS14pgjEl8P4jDMIyDIEjqjSDR2ijLsixjzG4pJe3tKyZJEyeffHKebccPjNHUAmbCGAOt2fM8798ZYjNJe9Sy+c6OcvErzDxTKWWEEFZr5iC/e5ws2u5ltOgD2hLvi+LkUdu2Pc5mYwGAkyRxQkRzyqXCuzrKhS9VKqWBYrHQ5fuBbkmLpkIIRykVSMFvm6IN+NREUHNy50iMWy1JSFIGmE5fe+3CYl9fVfPQkDyKqAGiNZZlSaUUJMm/AIAdT2Dk++OAk2o0Gmd4Lq8UdmG+adz9rnuG/+bfh4eHrdMvXrU80vw2KchIIrsRqGhmxT7dJvmi/n6IM/vW3BDH5vVCQM3osOx6oL4yL0/dbVje9blKSf59I9RRR0m6jUB9be5Fqz4KAKPLu75eLsr35ZGT1eKCDAmSINTj1Fy8YOmq64aHlxxwvHGTFl+r1WYzzKIwjEy+pn8AgOOOCyUA1NL0DNuiIw3DRLEBgVcDwI55Rz716T2C0mwMwDpLaUGDkEgSB9ye9vbOZWaQkfiUH+iGZREAVpwVY/Mf0lqzAUzSZA42Z0EpI/+53kjvsS3h5T04nPUtcswgxaBjQTgBxByE2pdSWGDeA0J2JxIMM4yUMBpU3s/2OWWGQZaWUCpLK0bonSSedA90GwI4hv5jkpom48nk0YC2LcEgceP8vk3J8PASOTVqyCm8Jm+AnNK7OvV+INaGm681AJv8PGQ1JzhMRGe7ADBpzvpJkrzZWRtmZfLJi/tJ82XKmYn551pdPVQqSAdA1jkGktqw0Ya1kDRbEB1PYOlHOrIsYYHhczZx1zQ3K8xsDHN5OhoawFpnx6Kau/sMQPRhTvGxUco0J81m11IpczBRe5PF1lkuf6nRCL+TD/NDPr8ISilTbwQqDEMdRZFq+GGstU5zoEkBoFwuOrVG41OVSvHHUxuKm58/s7PzS/V6+DHbsmSpVHQANtnPhBwaMbMUQjjlkmexMf9ORP9VLLhNStIEiaOlBqXzCOd3cZJ+p1IuFpE1xubis6zDIIiJqGJJeRQRebW6H03WAznIc8oiB0uDvL+JMDkGCAAVi8WH40i9FsC2YrHoAUjz85TGGF1vBGm9kQFsEARpy+ZbeZ5XsCwZqDTuLZfLtz2Z8UQHDVAtzvGPcWqgDUMIPMsxIkvzzc2YHULIX9u2TalSidb6xczc0ZddNHqy4LRjR/2lQoibhFN8dn3Hxj0P/f6tNRlueveR4x/7zvDwEuusi1f9SGvzViIEUpK3c098Oae1/xwAsPbyhfaCS1ZfHcX6HeON9JunL139YQZo49Vd/zRnpvPRmq+jStHyar76+vylqz+Qp/W+VS7b7/VDvTc4MRspSAKoq4QuPvOSNTfy8BKrp2fl4zWjCWYmKZ3zXcedbYxJ/CBMAXMTACTJqqYcy6KCKyCIRKL4sQTxhqazecozeoYd15ECIM+yhCUEFaREKU3YPvCDP2hQ7RVnvnb1/Ubz12Z22NK2hFVwhPAcIVxbCJmrQbSqfGRDDkFnLvvjdi1Mn2G+t1yURSmFlaWXJrjXCTNSArkzO+yS0nwTgHcXHOE4lpC2RVIIuAVXCJHRfCfYpzyRAiRpWyQkwZECjmuRYJBbrbZGK1lEdJTNo9rgkUrJErZFwrFJONmgRrLI/AoAdkyVFtoGgGE7lhCWRbZtk5CSBMCFiYGFreQFIYRjC0EE27aFsC1pObYQABemjnx3y7EAULRsYTHIy95OUgphkdj/s9WMHuf3rdnKMK9NE95SLkrXtrJsIgGaGKyN0VobY1nCmjPT8ZTmlSz4XeWiJV07u36CyJGChAAd07q+k0wFYTuOI4QQrpTSYmbPdSwByMOTmh5oEluE7dhCMMMhEg4Ar+A5guigGcOGmUWlUnyHH4b/5Dh20lEp2a7rNifZchP4mlRrKaVTKhWLlmWFYRC9t7NS6W/StvcDgqKjo/i5JFHnx3F6vRBSF0slp1IueuVSwauUi05HpSRtS9bCMPpqqVR4H3hCuHUCbJkNWO7dAcfMomPn9vf5QfCTUqlYsSyrgMmJvdoYEyilYmMMd1RKnmXJlEBvZsKWcqkgbNuWQgjPsixBoGOY2c4HhNJkpMlyxozS2notfLFWarhSLhbKpYIrM5pmM51rmiBKRLJUKtqVctHVKl0XhWl3Z2fndc2SzOG4/NaBd8iZc0xQ2GCl4SNS0nGeK0UY4BwAa0fzIpst6VdxFIUECK/gnVAPgpcw8zX5AqpDBaexetDrSP6R5Rac8W0bxrav/juHdVwKEi8tuPyWOXtC75b/7Lp03tLV/7npqrNvSyHKZyxbc0szhXI21qXcD0GXrPkBgB9MNFJW+do9NfXGI2faJ+/Ypb41f9nq9zOD7rq66/JS2f7bWiNVAFnNZl8Ga0sKCaBmtFm64JJVNw1ncksHdW5ExLVao1dIASGEbQzfUSmXN2c3x0D+GbREKYbrEMKI7zhr6R1jmVwNnjKAajpbQbi/4auNDA6UnnhYHctK681I6QBsT8MMeuDq+Es7dtNCIXBMorJcRC75k9R99iDEPa2bnnyCsiBae9utQ+efC6R/D6JLCHyCbUtX5M3h2phIEN3bCPVVnUfRZ+uPiiPjxGw0WS4dRKTD0Dhoyq1MkX1ixhY/1DOY4bMBh7F2QTTa2zu5rkTg/v5+cdxrBoMNyxf/VCnTm6os4iMiJ0nVw7oerQaA3r69NwzF2ceqKN4zGkQq4qY0TCYTlipQ0BptZtQ+1BPWo8yUpokWDFAQsgvQXQNTjv34OSW9bbu+y2jejWyyQN4/ycaSTi0H1/2CVLa+a25f9R/nnKs7zfuJaRnAz7Vt4dpSQhtGmhrF4PvrDfVfHSl9NirzEWGsNxkDC8yGgaThwzPMPgAM9Fa5Sebo7OxMG43gnjRVDWaTGgMSRDpJU4/IjOdljicPUNkpPhwn6YNCUAAYAYJK0tTVmsf2quwdmDDRzGh8ul6vXw3mS7XBhUKI41zXdTKlikxCKU3TBKB74jj5ZSOJvnlkZ+fm/UUFLVqA2Lhxo9PRUfwDgAvr9Xh+GqfnB1qdSoDLQOR6zgat1W+KxeJDWZa0UVZTgk2tNZMUtanHTiedFAF4w/h440bXtS+VUp5pWVbRsiSYgSiKYIwZC6Pkt4lRn51RKa2uNfxXJqnqUCqNAEKSpMzgbdu3b3fzaHSfSJOINjPzSxth+HpJ1puMMefatj3Dde3mM4U4TqC1rqVpulYZ/vED97o/mj/fSw4kV3WIhK3HA4ts1MSG5YuqRU9cog0Qp+aa05euuijLaWaL2/CjYcexXmRZFjX8cEVnpXjxEw3zWiiSeqxef2/Rdb5uhMON7Rv2bFt9qWt0UiLpGGMUe44l48SMKvLOH7sdjZ7BCbDYp6GM+/Pu+0GYCZmd5WdfYEt5ydzXrno7M2jTNYu/11GSbxmvpwotY+MNs7EtIQAO0wivXdC36td8kODU389icJBMo9E4miFGmblYKBS8MIj6OzqKn2JeaxOdna67+rxjHaM2EVFHuSipEaYfnn/Rmq8MH1yEdhjqfKBqFaK3F5Pq2wP9eCIjRqbkubm1njKATCpp2tf3QzSHWt7+wwUlp1Q8lQUfzQSLWcS2MI/dZ++6+8IL74mb92O1Okhz5iwhjOR1tJE8TTfN8Q73L7EqxzZoYa5+UgXQOzqXDyQPdd3XnueeeIzD855T4NH7QprX26sOtBbD/Uus5nGge6K0h+nukawxeG8WYGVzg+qnlHm6a50pjWynkZEWCn3vXD7Ya9O6vhuH5jra7jiVyJwogAKziD2JR3ZEuPO8TJYLzBAjA0vEnHk7RLSnMPEc1R8tc8sz1vrMOlOfuS1bttDJJ5+cHk4279q1bB9xxAPy2c9+9oQg7ejoKFWrVTX4BKW+Wp3o/fff782Zc+ypxqjnEVEBgGHBPhnr/nLZuZtoQgbosDre4WG2enpI1Wr+bxzXeUmapmFG4c7H1Bi5oLPT2wsUp05UiCJ+fpIEc4WgkmIYi2gnkdlQKpUebSGq0ZYtW6xmw2/LddL7E1OY6rcbjcYxzHI+wLMNwRaMlIh2EZnRUqn0yP7e97QAVFPSZeNVi9/gFehHYWyYgN2SkgWnXXTbo7x2rU1nn53Wff895WLx3+qNQAshYiWwoNPz7sNBDvpryvUTkan74WC56P1TqKBrD93g79rwGYtNWIRw2bA2ni2l1rxV6fT80y9edy8zxBNxqk0VjOYDeec1i/+jXJJvrE0BJ2YY2yIhBPw40stOv2TNjU8ENJqRYL3uf7BYLH7FDwJfCCEtSWd5nnfXxo39zvz5g8nG5ef+VaGAn/ihYSGgAD5z/kWrNz3ROVT/m9a6pofyXlR7xYGIJjzUK5uD+NC29vo++fp2k22nHw/MkPf87Ke+zGNj4fM8zzo5SiMls6QUW5ZlAepuz/Me3rJlizz55JNbm2MJAO/Zs6dsO949UsrZWusk73G1jNEPqbS4YNYsGp9OlefxwLLJnnuSYNFsVjYHUgVqVZJ/KtSDrMd7QffASo1BwFj832HEO0E4olSQR9QD6zUAvr0OVzTP5sqGH3yWiMrFolds+OG7iehDB0M1zF/DGZmg8dVy0ftAEEPtufc/kz13fsWRluWxcMFGs2MLyYxaoszSM5atu3doKBMrzbIdByeZTgQMDUH2ohejKx76fmeHfGOtrlK0jI03zMaxhAAhCgJ9yZl9Wc2JDh6cKM97Fxp+8I4gDFPbtktpqq73SoW7snNu9tvoXmMkXFtQovRt82+/4C5gNT2d4DSdcgA9gV6WCcDfz6aHDjhyAAxUdZaC7SdUW+ZbZWQGJpp0rk/wWPd5auhxUkLM+yprPM5aTPtk7u89+xz/JK2CD+a6HNq1ydd3AIR5vTQyuj0b79E7l4HBfde3dbYL71/weX915sPtrA7390yJSmhkZER0d3e3LEHeTX0AIBgZyUoYFukXua73vSQlTQLSGMOeZ1Gjka4hoi4Aanh42Mo/v6nWoMfr9beXioXZjYwNZwHQpaLL9YZ/ew5O00YkNFnfn+64zZRRQIe6btwylLB1SvHU79qraetpB6gmbXXBa6vbNqzourHkyTekigHQ25hxOXCFyhF963jd/1mlXPhb349iQXjzTt//CoBH+vv7xf7C8KGhoebkTFn3/e+Xi8U3BQminZv+FWObv+lZ3mxhmMGs2ZICgigJAvW6M/vW3HKoKTDmfiIa1BtXPPiZzrL9prFaqmgvcIKxLSGkQBRGvOzMvjU3PBFwyk0Qka7Van9dLFWeHwRBDWCLSXwj+/M6CYLaeM3i5xHzK6JE66JnSa3wUxocNM3I9ekCKDpMjZVP5nMyJzjIh/k7njBT5xCiiCf0HfscPz3116XlvPjxKkME7A3RdODaztNyfz5F35N/brP4/4RsZCR7j3TkSL0R+ABJY4wCIOqNgAoF75xarfHvSRJ9fPbs2bXW9wZB3AviT4fZ7BhBRGQMZ0MdIX6Sff6I2N9xHexxH451e6pB6Eml+JrhP/VV9ei1iy5wLXFdEGrjOIK0MkvmLl39e6y93MLCd6g4jp+vNN/KzCiXCl6tEX6zs1J89/5C0ubvdzJ3FILgp8Vi8cIgQX3n6FeT8S1XdAp3lgXOJjwLCeM5QvoBv3HBslt+fAiAsVcq6u6fLz4uSc1GEqiwmeiVBIO1JYQUksI41r0Llq3+5RP9rubuZvv27cViqXy7EPJZQgikabKuUi6dD0CPjHTLnp6VauOKrk8XPPmPYWQ0g8cdSyw49dW3PPJkUmZta1vbnr5UIRGZeiO4qlQsXNzIVBWayhBcKBREGIYPkhC/NcY8RkwFEJ9tWda5RmvWxpicBq5LxYLtB+EdW8vFRSfnpJ+nawPwp2oHRwXtqxoGyLZm3hRGZtS2BVmSyIDeSQBj4aMaAHmed6cx5qflUsHzgyi1LfH/alE0t0VNt/XCWkSkd+70jyuG4a8LxeKFY2M7o+23fyoev+c7HdKbZWUapEwkYEqulEGo/2HBslt+PNx/aOAEAM3ivQIXiajUnEqeg1cqiQQR/Cg0yxYsW/3L4UMDQklExvHKHymXis9VSmvHsS0wfY6I1Lp1V1jd3Sv1qv845wgwvTmMtCp4QgL4+amvvuWRbJ5PG5za1rZnDFAZ8Ykojuuu67poYS6HYZhIKZ9V8Lw3lYrFfyiWCu+1LOtcpVSsjVFCCAaQSCmtNFWpJeldp2TEDPF/HZwOGqAIYAz1ilMuvCEmwd9ybaIwMimAV2++umtuVisZEcxMRqefDaPEJwK5rusg0V+axKQJVW+LiNSuXfV5xSINO4VC1/ie7dG2Ve8Q9Qd/OtPyZtlstAGgCZyUPClrQfrPp1+8+ovDw08u9UWDGaWYw/qDAI90lmwJIGWwdh1hE1E9SvSyM3pXXX8oKcR8R6XGo+jUYsH5cBDGablccBt1/7eVSukaZhb1+k+YCFws06WlgjyBgTSOTaRYfxMAeqvtB75tbXsmWHPCb0eHd1eYqNeBTb1SLjp5SiwBwMaYMAiCIAzDRhAEgdY6zJXHU2bWhULBE4LSKIrfXCwWb26WPdqre7ARVOY1DTPIcfCffmjuEQLkWFSOmP8RAKrVb/LIyIicMWPGvWmSfLVY8KxGww8qleIFjUb49rxwJybBKXhhsWgNe4XCyfU928Ntq/9OpPUtUrizpdEKnEnTaM+TThCof1tw8ZpP8FCv7O5Z+WQvHAODmN+3KZGgdzQCdRMAaUshlTb3GWNedeYTZOvti+cAKf1t27bKxhjEUWLYoo8Qgdetu0J2d6/U669ZdJSU9N4w1broyoLWuPGsi9et7u+HoGq1fXO2rW3PLJCSR3SWr9/jN86PkuR6IYRVLhe9QqHgWpZVkFIWpZTl/N+C67qFSrlYJCI3Vemv4ki9cMaMyk+ZWfb19bWf/ycKUERgVHvFKReurpHgbzqOsBJlIkeK3juuPOfFfX1V3Y0RZLuJ8ucafripVCoW4yQd09rsyKMni4jU7nH/1aUS/cp2vTm1sR3B1tWXiqR+j012p2SdGuTyGUVPOGGsfzbv4tXvY+4X6K2aw1E0HsyaROm0pasemHvRqpcaZRYZ5pfvagRnz1u6+ndDQ5CHRr7I0pZjtcZllVKxu14P4nKpYCdKfX1GqbSGmeXC+/47o/Iq/li5aB2tFUyqWRnBXwaAgSlyN21rW9ueESClh4aG5NGzZq0vuO6FGubcIAz/MYriK9M0vU1rfZ/W+lGtzSNKqXuSJP51I4g+YzTOK3ruK2bMKK3dn0rF/+l1fWIOOHv97Vef0Wmzt96y6VhLkgwi/YfT1bOWVKtVzHnXMPX09Kg99fpLC477Xb8RvfGIIzr+wMw2EaVj9fpfFT3nP1g4dlTfMfbYH99upf4DZWF1gFllytbMuuBKK0rMylpKF5zbe0s0AZKH0aYjIrQ2Nh4COKlarfYizyvelCplbNtykiTZUioWzgIQjowMiJ6eQTV69dlnSWGtUtpQuWhZtYa+ZsGyVRc9k/qe2ta2tk3rB5otM1N7l6ytW7e6Rx99tAEQT0MFp6dqTNH/iQiqNYrKZXg+V3CkDEKTVorWCzdYD/9tXxW6e8c3mZlpZqXym/tr4wuOOKLjDxs3skNE6dhY7V1F1/0Jk2OPP/zb8NE/vEWo4MEJcMovlyl40ooSczdS8/rz+m4JMfDUMNryzyTmfjE01CuZQYcITpKI1J49e06ybPdn2hiRDw9TWqVvISIfAHXv2MQ81CuNkV9zbLIJQJSYxBb0yfat2La2/VlEUiaXJhL5cL9m06w65phjfCIK85QgNf/eVEVvr96TjKCa7+nvB7362IXSnSNXFTx5VpoazcCeWNCZZ736lkdao5Bm5FRrBJ8oF93PREqYsQeuMTvv+ASk5VpMHprT2ZnZZMKZ2Jlqs2T+Ras3NaWJ/oR3TJKI9Pj4+BG2U/iNEDgjjtNGR6VYHqs1PjSzs/JVZpYjI93U07NS3X7log/P6rC+NFZP45kdtjtWS79y+rLVH/5TP8+2ta1tT8pP7D3vqc3Qe8oACk1nunH5ovMdR9wUp4ZdWzhxon9Tnll41bO7V8Z57yITEfu+/7lCofDRSFE6/uC10Y7b/7EoraJkErkaPWAYbFvEgpAGKn3lWUvXjTT7r/7UwWn37t2djlu83vPcc33fH++olDprjeCKzkrpUma2UO1j6qvq9dVFC9wC/VErdixLyDQ194epesHC0XV1DIDb1PK2ta1tbZu0Q5LEz2ZB9cr5F6/6fRSrr3aULCdTRqEHHtsR08hIvyQiMzo6atd9/4fFYvGjYUrB+AMrxnfe/glb2kWZ6cya3NGDLZnp3kWpeetZS9eNDA8vsf7EwcnKlSLmFArF6zzPPTcI/LFyudQZhNEvO8rFd2Xh/YDB6Fy+/cYFJWnjh1JQkQEjBCgV5t1n960br87rbTfltq1tbWvb4YigclDJdL1651obt5R/R0wj8y9e9dHJqII7XTcYKhaLL2/4Ubxj/ad045FfCmkXvCzanfDHDMCUi1KO1/UHzrhk1deeLhXvJwlOanx8/BTHKVxl2XJ+EIS1YrHYEcfRcKlYfw1wpA+ARga6Rc/gSrVhedf3O8rWW8YbKppZsbw99fRfF1y85oNPt6RR29rWtrb92QNUjixEAP/+6vMq5190c5152CLqUbVabY5l2dd6BW+xHyTBtlv/XviPXG/ZhTmWMYY5k/qibN4S60rRtsYb6WcWLFv9ybWXL7TPvnRd+icKTBMMnbFG4xUFx/sBER0dhmGjXC6VwyAcKZUKFxFlQo8jI92ip2el2rBi8T8UPfq8H+q4VJBuFOubOWn0bMI83dtW6G5b29rWtmntSU29pGx2FZ1/0c11XrvWJupR28bGnut43m8KBW+xH6Th9nUfJv/RGy2rcKRlTC5dlIMTmHXJs6x6oL69YNnqT/Jwv7XwHWv10BDLP6VFajJumgydRhB8vOC41xtjjo6iKOqolMpRGF5Xr4+/qglOV1xxtsxIEV1vsi18PohNYlvCThLzmDHW38zv25T0jlbbdae2ta1tbXsqAGoCpDibCbV9z54XdHqFla5tn173k2jbug9x47H/di1vtsVGTXkfq4InrUaor5530ap3Dw31SuoZVERk+voyOfn/baDKgUnmNFBVq0XP94PoV6VC4bNJkmqlUl0pF70wjK8orl712mOOOcZnZjEy0C0uvXRdevuVZ7/ac8R3tTZKAEIQdJKYN51+8c338lCvPBRKe9va1ra2/V+xJ61aMDGefaz+MseVQ55XmOkHabBt3QeNv/WmkuXOoqngxMyqWJBWGJnfqnp44RlvWhoSDZrHHuNS54zkP9nwj0olb3kTJPAUDsTaHzAhH5cBAJs3b3aPPf74D1jS/rjrWB21uh8Xi0VXa6XSRH20Uil+JR/fTiMjI6KnZ6W6Y3nXa12L/ksbOACUYwkniMxbz7hk1Q/+1NmJbWtb29r2jI+gmg2q9XrQ5zryF5ZdmOkHaX3b2verYP/gpL1MJWKDJb1lZ/7Nen9kBIKZy+VK+MOC5yxlmCvrfvCLej3szqMXnTe/WXkD3H6BtT8f775++aLPbv7FolVbfrl49caruj4IZPT4x4mWREvEpJmHrXoQvO6EE0+6uVQofC5JklKt7quOSsk1Wm2KtVqSg5MEBqha3UTZCI1FbynY4kpj4IKhXUc4Qaw/eMYlq37Af+LsxLa1rW1te8YDVFNxt14P+qSF/zKyIMa33p4+8rs+Eez4Q4d0Zu4DTobZuI6QSvPWOMWy579m5U7eOOT09Ayquu//VblUuLjeCFJjuC6F/EuQualW92/w/eiiXI1CtXRqy/xnL8AaGGiGhjzfc2VXuWidw4KeCwBzRrfTdIDUAkqm2dc03gjf0mh03eJY9n8plZ5Vb/h1x3WlbdscReor9Xrt3M5i8WZmltVqH4gGTV9fVW+6etFlBVd8P9UsDLMuFqQdRvofzli2+l8PcXRH29rWtrb9nzTrUN7UFDWsRdFcUvr7EMUk3HU7b1/7bmFUoyTtMtjsHSQYA7ZtQQT8/+3de4xcVR0H8O/vnHPvnUenLeiWh7IFA1LYslW6dOuzOz6C8QVpOxNjjI9IqMEHCvqXmJkxqc8YQQWjCT5QE5gBuz7AJ+5sDFiW1jYtsxTRiDwsbS3b7czcO/fec87PP2YWtiBqDELR80n2n92ZOzOZzXzzu/O7v19Hx7Tp/NL2+3d8Y61Hq8sJM4uHHnro+8QiVJ6q+p5/ZjcMNQFJEAQXEtGFp5/Ru7fdjW7Widm2fHl+95OHKjIzERFjIaAEet3IWt9jsEUIAJgAUFt020W97g8+yNkXvjBdq3WykQRdHAT+GXEcI46TNhEKmSBbSNK4KQhXZXPBHQsVZLM5QeXytN59w2g+syzz1WxWva/dSTUJErmMUke7+oo1m2a+PGidd5WT4zjOfzOgBpWXRZJsyRcKucf27+kcmLnMtyb2hXpqODGDlQILgo1i+47R0sydC+3kXIEAiIeHEQH4wZEjfJvV0WW+py7NBP5wnGj0er3U87xzshn/U20bXhX14h2dTvg7InG71vG+pUuX/ukpU4AZSgoIMIEEH/O3QQWW73a7Z7PwzmGj3yBlsp7Bq3JL8gi7oe71eh0hxBLf9wpxnO7SWn9pST73g4VgQqOMapW4VoPZ0xgf9QO6PpeVY/PtNPaVCISgtBOaS9Zsmvk210uSig0DuI49x3Gc/1pADaoP3f+gFy/vJZof23c1m3ReSe+ERUNfHw8nCNFf197u2vev2Txza71+rj9W3pnc8+NXDdPb73gQNWBqaoOaQBW0nOYAbJ2bm7uWQO9h4P1LluTPEwS0OyEzsyaIC4KMf4Ex5iOWvSPtTnjwaLt715G5w1tw2nAPNfSb2BkwlgFQAgDF4rTpdA6eYjjf6EbxSst0aiHrC4aPOE6RplpHYaTy+ZyK4zgQQvyKCd8sLMlOEpFmZkKzKRdGFwHA7Lbxy0jQZ5WkpfPtNMrnZDZJ7P6op989unnHr/un9RrutJ7jOM6zVEH1KxGZCeLOwyY+0hLKXyqsfernMBGbbCBlO9JXrdl893duu+bM4M3l2Xj3zWNvUzDfvmfb+Ld6of7CWHH6b0ARPFVRmKiCiI4AuGbHjh3XrVo18nqp5DuVUm/0PHUykUAYhgAQAxwQiZcyI3faaUt8IkSDRxZEgCAAsAuVC0tZCKy2Y4IosIDtdCMEQYBM4EFKqbTW9yepvpWtuDGT9e96IminVLM5gYUJF7O3rD+fJW8NAvGmMLKsLSeFvMr2EjPd7SWXrC3v+uPxPhHDcRznfyqgFhoUiMgIT+71jt6/TidzxssMob/lePCB3i+e0mV55R/tmq+t2Xj31nvqJX+k1Ej2nLZ+g5J8gza8LOOLT0ihyvt+NP55HQ9fT8VaAtT6QVV4G9HYWArg5wB+/mi7fdIJQm5I0uh1IHqFAF5sGcvy+Sw6nYgOH7aL5iexBES/kd4+0U4fRWyVB5nN+Gh3tAX4cJqmrahntvvK/2U2499NRJ2FahHYqZrNK5moqAFgV339i5TiKyH4sowvgjAykadE1lh4YWS+8NsD+qotW3alg9N6Lpwcx3Ge5QqKASCrcO3fwvi9UvnCMhswBKh/8S4AvTQv/U6ob7k3XfnRen1YzgJmNYH33myHSZLKBoJ6sU1I0MpMIK4z/NAHZifXfSkU5mYq1kKghqmpDWpo6INiZGTIEhUOAKgDqDOz6Ha7JxnN54Td3koGF+I41ouCVBABRARIon7ggObnkzYJ7xOdTvSIFPhLLpe7j4jmj3lxPKVajaZAtaqpVksBYOfkK0/NwLxPAB8KAnlyGGkd9YzO52Q2iu09VtuPn7f57l8AIK5AuFZyx3Gc5yCg+gu3KoKIdj1y7y1X5AsnXWNNF0lKYGYoRZTLSP9oR/80OmDeXdrSsIPBfdzfYjvzvd0/vOAuBn/G88QmIkI7NImnaFRJ+d1Mgitbk+PXk9GNc4vT+4HpfnBMVRSGRgR6L2EiSgHsH/wsCpf+ckO2/SkUBAYNNgE3mxtksbh8DsDVx96HqdVqeEALhw417UK1BACtybGXM4v3MJt35bLyBZ1IW93jJJuRfpzYbi/izx9M258rlmc79XpJlsoN6yZEOI7jPHcVFIhqg5Da9JU9jQseVb74OFs+2zKUTu1f2xrfP7grs7VYm9aLV6sTgblSEbSx9gcAm2cn172FiD6Zy4hXaM3oJaZHoNGML64JY/nJvZPrbiPim/R8/Fsq1rrHBMtURd0fnShxJnDW0Yyt/mSLGYQUWpPwBnuUwSw8ZtDOnR3iSkW0SiPK9/fTWcljjJERM+gATBaO+4fbXj2U9tILLfE7menCQk6KdmTQCbXOZqRKUquSxNYNYevoxdv3AE/syHL/Uo7jOM+MZ2LUkehXVKB9k+MrjSC1NMYjw+Xt0eKK5sn3q1QgqgCoBluvQ56r1pVB4nJPYVwIQi+xBoDMZSSS1MIYvs+CfwOLW1Opdp1/0Z37/9mg1b3bxm/P+uJ1UhLaobl6dONdH3u6205NbVBDR+PTyfB6EL8FoNcGgTiVAISxMWASS3KS4tRCG/sz1vjieZtnpgCA6yUJN5HccRzn+Auop6seuF6SKDcs/Ytrfxbflxm0d3LdRZ4QlxrLxXxOZqLIgIHEMjwlibRmJuJDbPEACfo9QLPW8j5Pmgd7ierAi7r54JQojuZ+lQnoNUoJhJG5ltP2FT5OXJYgylpSy0niTGKcxcSrIPAysnS679FyJkKSGgOQ8ST5gS8QxXZeEP8UTF9fddH2/kW6lYoAanCn8xzHcY7jgFo4VqUCqgL4D9aXE9dLxzQW7L5lbLUnRZmZ3grweUoKlRpmMCdEBBACXxFIEIxmaMMpA0fB3CZCBKaVEMgKAlnDcwzaT0ABQAGE5b4nQAAMA1pbBqABQEnypCLEPRsyeC8JmtTEN73sopk/L4Qo+mcOXTA5juM8TwLqGXk+XC+JaqvBtUFlsuMba73sCrkeoDdYRpGIV3tKniAFoC3DGIa1zP0VU/3TiUQkrGUmAlsGCQIpSbAWsMxA/8IokqL/eyKCMQxt7EEAO4kwpY24fXTj9l0LQbswaNZ9z+Q4jvP/GVCP4wpEc2KDePKFrq2fjJ9ltTmfINeCMQrw2QCtIEE5QYAYLF6KEwsGa4CEEiR8n8C2P1ki0cxEmAfzw2DcZ4E9BGy3jNk1m2YePuZ51EtycWA6juM4/+cB9XhAANSol0QJwD+6tujeyVcWrOYTyTOnGCuGQPYENsgKQR8mwjlEIGMxZRk3SqaQyR4C40BO0aPmgcNHXnr5H+PFx6tUICYmNoiJiWkLApObn+c4juMC6t+trDBSombrIE1Up83TfdfV2jZeV4pKzIC2trL64plP/8PjcUU0q01xaGQFt1yl5DiO4wLqGQssBlWroGq1AjRmqdFqyaGJITs0HzakkBcDjCTlzz12YvZTeADqUH5FWio1Hl+14drDHcdxjk/i+f4CiMC1GixRzVK5YVqY1cXitIbtr4cnECSRLRanNR6ALpcbhgi230zhwslxHMcF1LOkWh2EDpHHlgdlEvdP2024N9xxHMcF1HFRXgFSEBaWbjiO4zguoJ5zbGG4v2jDMFi4t9pxHMcF1PFRPAlks4EUgSckmH33VjuO4zy/qP+1F1StggAwGFPdSPcIEAzaDQCHDq1wTRGO4zjPE38HijGxePgf+8EAAAAASUVORK5CYII="  # logo numa linha só (páginas largas)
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
.selo{text-align:center;margin:-4px auto 12px;width:max-content;font:700 12.5px system-ui;color:inherit;background:transparent;border:1px solid rgba(148,163,184,.4);border-radius:999px;padding:5px 12px}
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
<div class="selo" style="transform:translateX(36px)">🎁 {DIAS_TESTE} dias grátis · sem cartão</div>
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
.ft-bt[hidden]{{display:none}}.ft-bt.sec{{background:transparent;color:inherit;border:1px solid rgba(148,163,184,.4)}}#ft-tira:hover{{color:#FB7185;border-color:rgba(251,113,133,.4)}}.ft-msg{{min-height:1em}}</style>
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
        linhas.append(("Plano", ("Silver" if pl.startswith("std") else "Black" if pl.startswith("blk") else "Premium") + (" anual" if pl.endswith("anual") else " mensal")))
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
{'<a class="bt2 sec" href="/certificado">🔐 Quero meu certificado digital</a>' if st["cod"] in ("ativo", "atrasado") else ''}
{'' if st["bloqueado"] else '<a class="bt2 sec" href="/">Voltar para o NaMiraPregão</a>'}
<p class="pe"><a href="/sair">Sair</a></p>"""
    return _pagina_simples("Minha conta", corpo)


def pagina_certificado(u, erro="", d=None, dona=False):
    """Pedido do certificado digital e-CNPJ A1: preço do plano, dados para agendar e pagamento pelo Asaas."""
    from html import escape as e
    d = d or {}
    preco = None if dona else _cert_preco(u)
    v = lambda k, padrao="": e(str(d.get(k) if d.get(k) is not None else padrao))
    tabela = ('<table class="cert-tab"><tr><td>Black anual</td><td><b>Grátis</b></td></tr><tr><td>Black mensal</td><td>R$&nbsp;94,90</td></tr>'
              '<tr><td>Premium</td><td>R$&nbsp;104,90</td></tr><tr><td>Silver</td><td>R$&nbsp;154,90</td></tr></table>')
    topo = f"""<style>.cert-tab{{width:100%;border-collapse:collapse;margin:6px 0 16px;font-size:14.5px}}.cert-tab td{{padding:7px 0;border-top:1px solid rgba(255,255,255,.08)}}.cert-tab td:last-child{{text-align:right}}.cert-tab b{{color:#D4AF37}}
.cert-preco{{margin:4px 0 18px;padding:14px 16px;border-radius:12px;border:1px solid rgba(212,175,55,.45);background:rgba(212,175,55,.08);font-size:15px}}.cert-preco b{{color:#D4AF37;font-size:22px}}
.cert-passos{{margin:0 0 18px;padding-left:20px;font-size:14px;line-height:1.55;color:#B0B8C4}}.cert-passos b{{color:#F3F4F6}}form.cert label{{margin-top:12px}}
.cert-ag{{margin:18px 0 4px;padding:14px 16px;border-radius:12px;border:1px solid rgba(255,255,255,.12);background:rgba(255,255,255,.03)}}.cert-ag small{{display:block;color:#B0B8C4;font-size:13px;margin-top:3px}}
.cert-2{{display:grid;grid-template-columns:1fr 1fr;gap:10px}}.cert-2 input,.cert-2 select{{width:100%;box-sizing:border-box}}
form.cert select{{padding:12px 14px;border-radius:10px;font:inherit;font-size:15px;background:inherit;color:inherit;border:1px solid rgba(255,255,255,.14)}}
form.cert input[type=date]{{color-scheme:dark}}</style>
<h2>🔐 Certificado digital e-CNPJ A1</h2><p class="sub">O certificado da sua empresa, válido por <b>1 ano</b>, com emissão por <b>videoconferência</b>, sem sair de casa.</p>"""
    passos = """<ol class="cert-passos"><li>Preencha os dados da empresa e faça o pagamento.</li><li>Chame a gente no <b>MiraChat</b> para escolher o <b>dia e o horário</b> da <b>videoconferência</b>, conforme as vagas da certificadora.</li>
<li>No dia, o responsável pela empresa mostra o documento com foto e o certificado é emitido.</li></ol>"""
    if dona:
        return _pagina_simples("Certificado digital", topo + '<div class="ok">Você é a dona: esta é a página que os assinantes veem. Preço por plano:</div>' + tabela + passos
                               + "<a class='bt2 sec' href='/minha-conta'>Voltar</a>", 480)
    if preco is None:
        return _pagina_simples("Certificado digital", topo + tabela
                               + '<div class="erro">O certificado digital é <b>exclusivo para assinantes</b>. Assine um plano para pedir o seu.</div>'
                               + "<a class='bt2' href='/assinar'>Ver os planos</a><a class='bt2 sec' href='/minha-conta'>Voltar</a>", 480)
    form = f"""<div class="cert-preco">{'Preço avulso (sem plano)' if preco == CERT_PRECOS["avulso"] else 'No seu plano'}: <b>{'Grátis' if not preco else 'R$&nbsp;' + f'{preco:.2f}'.replace('.', ',')}</b>{'<br><small>Incluso no Black anual (1 por ano de assinatura).</small>' if not preco else ''}</div>
{passos}{f'<div class="erro">{e(erro)}</div>' if erro else ''}
<form class="cert" method="post" action="/certificado">
<label for="razao">Razão social da empresa</label><input id="razao" name="razao" value="{v('razao', u.get('empresa') or '')}" required>
<label for="cnpj">CNPJ</label><input id="cnpj" name="cnpj" inputmode="numeric" value="{v('cnpj', _cnpj_fmt(u.get('cnpj')) if len(_so_numeros(u.get('cnpj'))) == 14 else '')}" placeholder="00.000.000/0000-00" required>
<label for="resp">Nome do responsável pela empresa</label><input id="resp" name="resp" value="{v('resp', u.get('nome') or '')}" required>
<label for="fone">Celular com DDD (WhatsApp)</label><input id="fone" name="fone" inputmode="tel" value="{v('fone')}" placeholder="(61) 99999-9999" required>
<label for="email">E-mail</label><input id="email" name="email" type="email" value="{v('email', u.get('email') or '')}" required>
<div class="cert-ag"><b>📅 Agendamento</b><small>Depois do pagamento, fale com a gente pelo WhatsApp ou MiraChat: passamos os dias e horários com vaga na agenda oficial da certificadora.</small></div>
<button type="submit">{'Pedir meu certificado' if not preco else 'Ir para o pagamento'}</button></form>
<p class="pe" style="font-size:12.5px">Não pedimos cópia de documentos: a conferência é feita na videoconferência, pela certificadora credenciada ICP-Brasil.</p>
<a class="bt2 sec" href="/minha-conta">Voltar</a>"""
    return _pagina_simples("Certificado digital", topo + form, 480)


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


def _plano_txt(u):
    """Nome do plano para o Admin: Silver / Premium / Black (mensal ou anual), ou Teste grátis."""
    if u.get("dona"):
        return "Black (CEO)"
    p = str(u.get("plano") or "")
    if u.get("status") == "teste":
        return "Teste grátis"
    if not p:
        return "—"
    nome = "Black" if p.startswith("blk") else "Silver" if p.startswith("std") else "Premium"
    return nome + (" anual" if p.endswith("anual") else " mensal")


def _selo_plano(c, ver=""):
    """Selo do plano no topo, ao lado da foto: Silver (prata), Premium (ouro rosé), Black (dourado). Teste grátis não tem selo."""
    c = c or {}
    if c.get("dona"):
        k = {"std": "slv", "gold": "pre"}.get(ver, "blk")
    elif c.get("status") == "teste" or not c.get("plano"):
        return ""
    else:
        p = str(c.get("plano"))
        k = "blk" if p.startswith("blk") else "slv" if p.startswith("std") else "pre"
    nome = {"slv": "Silver", "pre": "Premium", "blk": "Black"}[k]
    ico = ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round"><circle cx="12" cy="12" r="7"/>'
           '<path d="M12 2v5M12 17v5M2 12h5M17 12h5"/><circle cx="12" cy="12" r="1.6" fill="currentColor" stroke="none"/></svg>')
    return f'<span class="nm-selo {k}" title="Seu plano: {nome}"><i>{ico}</i>{nome}</span>'


def _admin_extra_por_cliente(us):
    """Quem gerou a recarga extra do mês: nome de cada cliente e quanto gastou, do maior para o menor."""
    from html import escape as e
    gastos = [("Você", _gasto_us(_uso_dona_ler()))] + [(u.get("nome") or u.get("email") or "", _gasto_us(uso_ia_ler(u))) for u in us]
    gastos = sorted([g for g in gastos if g[1] > 0], key=lambda g: -g[1])
    if not gastos:
        return '<p style="font-size:13px;color:#94a3bb;margin:0 0 6px">Recarga extra por cliente: ninguém usou a IA neste mês.</p>'
    itens = " · ".join(f'<b>{e(n)}</b> US$ {f"{v:.2f}".replace(".", ",")}' for n, v in gastos)
    return f'<p style="font-size:13px;margin:0 0 6px"><span style="color:#94a3bb">Recarga extra por cliente:</span> {itens}</p>'


def _admin_saldo_ia(us, gasto):
    """Resumo para controle: quanto deixar na Anthropic e quanto a recarga deve repor neste mês (estimativas)."""
    ativos = sum(1 for u in us if _e_black(u) and _situacao(u)["cod"] in ("ativo", "atrasado", "cancelado"))
    br = lambda v: f"{v:.2f}".replace(".", ",")
    rec = ativos * CARTEIRA_IA_US
    cx = "flex:1 1 180px;background:rgba(212,175,55,.07);border:1px solid rgba(212,175,55,.35);border-radius:10px;padding:10px 14px"
    lb = "display:block;font-size:12px;color:#94a3bb"
    vl = "display:block;font-size:20px;font-weight:800;color:#D4AF37;margin-top:2px"
    return (f'<div style="display:flex;flex-wrap:wrap;gap:10px;margin:4px 0 10px">'
            f'<div style="{cx}"><span style="{lb}">Assinantes Black ativos</span><span style="{vl}">{ativos}</span></div>'
            f'<div style="{cx}"><span style="{lb}">Saldo normal (deixar na Anthropic)</span><span style="{vl}">US$ {br(rec)}</span>'
            f'<span style="{lb}">US$ {br(CARTEIRA_IA_US)} por assinante Black</span></div>'
            f'<div style="{cx}"><span style="{lb}">Recarga extra deste mês</span><span style="{vl}">US$ {br(gasto)}</span>'
            f'<span style="{lb}">O que já foi gasto e a recarga vai repor</span></div></div>'
            + _admin_extra_por_cliente(us)
            + '<p style="font-size:12px;color:#94a3bb;margin:0 0 8px">Estimativas calculadas pelo uso no site (inclui os seus testes). '
            'O saldo real e as recargas ficam no console da Anthropic, em Billing.</p>')


def _admin_uso_ia(us):
    """Quadro do Admin: uso da IA no mês de cada assinante Black (e de quem usou, mesmo sem Black)."""
    from html import escape as e
    linhas, soma = [], 0.0
    dona = {"nome": "Você", "email": "sua conta", "dona": True}
    for u in [dona] + list(us):
        uso = uso_ia_ler(u)
        if not (u.get("dona") or _e_black(u) or int(uso.get("total") or 0)):
            continue
        n = {k: int(uso.get(k) or 0) for k in ("leitura", "pergunta", "manifestacao", "total")}
        custo = _gasto_us(uso)
        soma += custo
        custo_txt = f"{custo:.2f}".replace(".", ",")
        def cel(k):
            return f'<td style="text-align:center">{n[k]}</td>'
        saldo = max(0.0, CARTEIRA_IA_US - custo)
        cred = 100 - creditos_usados(uso)
        cor_s = "#f87171" if cred <= 0 else ("#fbbf24" if cred <= 20 else "#3ecf8e")
        linhas.append(f"""<tr><td><b>{e(u.get('nome') or '')}</b><br><small>{e(u.get('email'))}</small></td><td><small>{e(_plano_txt(u))}</small></td>{cel('leitura')}{cel('pergunta')}{cel('manifestacao')}
<td style="text-align:right">US$ {custo_txt}</td><td style="text-align:right;color:{cor_s};font-weight:800">US$ {f"{saldo:.2f}".replace(".", ",")}<br><small style="color:#94a3bb;font-weight:400">de US$ {f"{CARTEIRA_IA_US:.2f}".replace(".", ",")} · cliente vê {cred} créditos</small></td></tr>""")
    ano, mes = _mes_br().split("-")
    tit = f'<h3 style="margin:22px 0 6px;font-size:15px">Uso da IA em {MESES_BR[int(mes) - 1]} (plano Black)</h3>'
    tit += _admin_saldo_ia(us, soma)
    if not linhas:
        return tit + '<p style="font-size:13px;color:#94a3bb;margin:0">Nenhum assinante Black ainda.</p>'
    return (tit + '<div style="overflow-x:auto"><table><tr><th>Assinante</th><th>Plano</th><th>Leituras</th><th>Perguntas</th><th>Manifestações</th><th style="text-align:right">Usado</th><th style="text-align:right">Saldo</th></tr>'
            + "".join(linhas) + f'<tr><td colspan="5" style="text-align:right"><b>Total do mês</b></td><td style="text-align:right"><b>US$ {f"{soma:.2f}".replace(".", ",")}</b></td><td></td></tr></table></div>'
            + f'<p style="font-size:12px;color:#94a3bb;margin:6px 0 0">Cada Black tem US$ {f"{CARTEIRA_IA_US:.2f}".replace(".", ",")} por mês, que o cliente vê como 100 créditos de IA (1 crédito = US$ {f"{CARTEIRA_IA_US / 100:.2f}".replace(".", ",")}). Valores estimados. O saldo volta ao cheio no dia 1º. O valor real cobrado fica no console da Anthropic.</p>')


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
<td><small>{e(_plano_txt(u))}</small></td><td>{e(u.get('empresa') or '—')}<br><small>{e(_cnpj_fmt(u.get('cnpj')))}</small></td>
<td><span class="st {s['cod']}">{e(s['texto'])}</span></td><td><small>{e(str(u.get('criado') or '')[:10].split('-')[::-1] and '/'.join(str(u.get('criado') or '')[:10].split('-')[::-1]))}</small></td>
<td><form method="post" action="/admin"><input type="hidden" name="email" value="{e(u.get('email'))}">
<button name="acao" value="mais7" class="{_cor_bt(s, 'teste')}" title="Dar mais 7 dias grátis">+7 dias de teste</button><button name="acao" value="pago30" class="{_cor_bt(s, 'pago')}" title="Liberar 30 dias para quem pagou fora do site">Pagou 30 dias</button>
<button name="acao" value="{'liberar' if s['cod'] == 'bloqueado' else 'bloquear'}" class="{'sec' if s['cod'] == 'bloqueado' else 'ver2'}">{'Liberar' if s['cod'] == 'bloqueado' else 'Bloquear'}</button></form></td></tr>""" for u, s in sits)
    corpo = f"""<h2>Administração</h2><p class="sub">Só você vê esta página.</p>
{f'<div class="ok">{e(aviso)}</div>' if aviso else ''}
<div class="kp"><div><small>Assinantes</small><b>{len(us)}</b></div><div><small>Ativos</small><b>{conta('ativo')}</b></div><div><small>Em teste</small><b>{conta('teste')}</b></div><div><small>Atrasados</small><b>{conta('atrasado')}</b></div><div><small>Bloqueados</small><b>{conta('bloqueado')}</b></div></div>
<div style="overflow-x:auto"><table><tr><th>Assinante</th><th>Plano</th><th>Empresa</th><th>Situação</th><th>Desde</th><th>Ações</th></tr>{lin or '<tr><td colspan="6">Nenhum assinante ainda.</td></tr>'}</table></div>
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
# Dois planos: Silver (busca e alertas) e Gold (tudo). Quem assinou antes dos planos (plano "mensal"/"anual") é Gold.
# Preços: o "normal" aparece riscado; os primeiros assinantes pagam o de fundador enquanto continuarem assinando
PRECO_MENSAL = float(os.environ.get("PRECO_GOLD", "139.90") or 139.90)                          # Premium mensal (normal)
PRECO_FUNDADOR = float(os.environ.get("PRECO_GOLD_FUNDADOR", "99.90") or 99.90)                 # Premium mensal (fundador)
PRECO_ANUAL = float(os.environ.get("PRECO_GOLD_ANUAL", "1399.00") or 1399.0)                     # Premium anual (normal)
PRECO_ANUAL_FUNDADOR = float(os.environ.get("PRECO_GOLD_ANUAL_FUNDADOR", "999.00") or 999.0)     # Premium anual (fundador)
PRECO_STD = float(os.environ.get("PRECO_STD", "109.90") or 109.90)                               # Silver mensal (normal)
PRECO_STD_FUNDADOR = float(os.environ.get("PRECO_STD_FUNDADOR", "79.90") or 79.90)               # Silver mensal (fundador)
PRECO_STD_ANUAL = float(os.environ.get("PRECO_STD_ANUAL", "1099.00") or 1099.0)                  # Silver anual (normal)
PRECO_STD_ANUAL_FUNDADOR = float(os.environ.get("PRECO_STD_ANUAL_FUNDADOR", "799.00") or 799.0)  # Silver anual (fundador)
# ===== Vencedor de cada item (resultado publicado no PNCP), mostrado nas Mensagens do Pregoeiro
_venc_cache, _venc_lock = {}, threading.Lock()
_vit_cache = {}


def minhas_vitorias(cnpj):
    """Itens que o CNPJ ganhou (resultado homologado no PNCP, Lei 14.133), nos últimos 2 anos, pelos Dados Abertos do Compras.gov.br."""
    cnpj = re.sub(r"\D", "", str(cnpj or ""))
    if len(cnpj) != 14:
        return None
    vc = _vit_cache.get(cnpj)
    if vc and time.time() - vc[0] < 3600:
        return vc[1]
    hoje, res = time.time() - 3 * 3600, []
    for k in (0, 1):
        fim = time.strftime("%Y-%m-%d", time.gmtime(hoje - k * 365 * 86400))
        ini = time.strftime("%Y-%m-%d", time.gmtime(hoje - (k + 1) * 365 * 86400 + 86400))
        for pg in range(1, 6):
            d = http_get(f"{COMPRAS_DADOS}/modulo-contratacoes/3_consultarResultadoItensContratacoes_PNCP_14133?pagina={pg}&tamanhoPagina=500"
                         f"&niFornecedor={cnpj}&dataResultadoPncpInicial={ini}&dataResultadoPncpFinal={fim}", timeout=40) or {}
            for x in d.get("resultado") or []:
                if x.get("dataCancelamentoPncp") or not x.get("idCompra"):
                    continue
                res.append({"compra": str(x["idCompra"]), "item": str(x.get("numeroItemPncp") or ""), "valor": x.get("valorUnitarioHomologado"),
                            "total": x.get("valorTotalHomologado"), "qtd": x.get("quantidadeHomologada"), "data": str(x.get("dataResultadoPncp") or "")[:10],
                            "uasg": str(x.get("unidadeOrgaoCodigoUnidade") or ""), "pncp": str(x.get("idContratacaoPNCP") or "")})
            if (d.get("paginasRestantes") or 0) <= 0:
                break
    _vit_cache[cnpj] = (time.time(), res)
    return res


_chave_por_compra = {}


_compra_da_cache = {}


def compra_dados_abertos(compra):
    """Contratação pelo id de 17 dígitos do Compras.gov.br, nos Dados Abertos: {id, chave, data (abertura da disputa), objeto, orgao}."""
    compra = re.sub(r"\D", "", str(compra or ""))
    if len(compra) != 17:
        return {}
    if compra in _compra_da_cache:
        return _compra_da_cache[compra]
    d = http_get(f"{COMPRAS_DADOS}/modulo-contratacoes/1.1_consultarContratacoes_PNCP_14133_Id?tipo=idCompra&codigo={compra}", timeout=30) or {}
    x = (d.get("resultado") or [{}])[0]
    m = re.match(r"(\d{14})-(\d)-(\d{6})/(\d{4})$", str(x.get("numeroControlePNCP") or ""))
    res = {"id": x["numeroControlePNCP"], "chave": "".join(m.groups()), "data": str(x.get("dataEncerramentoPropostaPncp") or "")[:16],
           "objeto": str(x.get("objetoCompra") or ""), "orgao": str(x.get("unidadeOrgaoNomeUnidade") or "")} if m else {}
    _compra_da_cache[compra] = res
    return res


def chave_pncp_da_compra(compra):
    """Quando a extensão não trouxe a chave do PNCP: acha pela UASG, número e ano da compra do Compras.gov.br
    (id de 17 dígitos = UASG 6 + modalidade 2 + número 5 + ano 4) na busca do PNCP."""
    compra = re.sub(r"\D", "", str(compra or ""))
    if len(compra) != 17:
        return ""
    if compra in _chave_por_compra:
        return _chave_por_compra[compra]
    try:  # Dados Abertos do Compras.gov.br: acha direto pelo id (mais rápido que a busca do PNCP)
        k = compra_dados_abertos(compra).get("chave", "")
        if len(k) == 25:
            _chave_por_compra[compra] = k
            return k
    except Exception:
        pass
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


PRECO_BLACK = float(os.environ.get("PRECO_BLACK", "397.00") or 397.0)                   # Black mensal (normal)
PRECO_BLACK_ANUAL = float(os.environ.get("PRECO_BLACK_ANUAL", "3970.00") or 3970.0)      # Black anual (normal)
PRECO_BLACK_FUNDADOR = float(os.environ.get("PRECO_BLACK_FUNDADOR", "297.90") or 297.90)  # Black mensal dos primeiros assinantes (enquanto continuarem)
PRECO_BLACK_ANUAL_FUNDADOR = float(os.environ.get("PRECO_BLACK_ANUAL_FUNDADOR", "2979.00") or 2979.0)  # Black anual dos primeiros assinantes
VAGAS_BLACK_FUNDADOR = int(os.environ.get("VAGAS_BLACK_FUNDADOR", "20") or 20)
# o que é só do Gold (páginas e APIs)
SO_GOLD = ("/mensagens", "/robo", "/meu-dia", "/participacoes", "/documentos", "/gastos", "/score", "/gold-ok", "/extensao/baixar")
SO_GOLD_INICIO = ("/api/docs", "/api/gasto", "/api/vencedores", "/api/minhas-vitorias", "/api/compra-info")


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
                                              "Gastos do governo por produto", "Meus Documentos com aviso de vencimento"))
    return _pagina_simples("Plano Premium", f"""<style>.gl li{{margin:6px 0}}.gl{{padding-left:20px;line-height:1.5}}</style>
<h2>Esta função é do plano Premium</h2><p class="sub">Seu plano é o Silver (busca e alertas). Mude para o Premium e libere tudo:</p>
<ul class="gl">{itens}</ul>
{f'<p class="sub">Premium: <s>{_brl(PRECO_MENSAL)}</s> <b>{_brl(PRECO_FUNDADOR)}/mês</b> enquanto você continuar assinando (preço de fundador) ou {_brl(PRECO_ANUAL_FUNDADOR)}/ano.</p>' if _vaga_fundador() else f'<p class="sub">Premium: <b>{_brl(PRECO_MENSAL)}/mês</b> ou {_brl(PRECO_ANUAL)}/ano.</p>'}
<a class="bt2" href="/assinar?trocar=1">Mudar para o Premium</a><a class="bt2 sec" href="/">Voltar para a busca</a>""")


def pagina_black(c):
    itens = "".join(f"<li>{x}</li>" for x in ("Leitor de Edital: a IA lê o edital e resume o que importa",
                                              "Pergunte ao edital: tire dúvidas sobre o edital",
                                              "Calculadora de Lances", "Gerador de Proposta", "Buscador de Fornecedor",
                                              "Manifestação de desclassificação e inabilitação", "100 créditos de IA por mês para usar como quiser"))
    atual = "Silver" if _nivel(c) == "standard" else "Premium"
    if _vaga_black():
        preco = f'<p class="sub">Black: <s>{_brl(PRECO_BLACK)}</s> <b>{_brl(PRECO_BLACK_FUNDADOR)}/mês</b> enquanto você continuar assinando (preço de fundador para os {VAGAS_BLACK_FUNDADOR} primeiros) ou {_brl(PRECO_BLACK_ANUAL_FUNDADOR)}/ano.</p>'
    else:
        preco = f'<p class="sub">Black: <b>{_brl(PRECO_BLACK)}/mês</b> ou {_brl(PRECO_BLACK_ANUAL)}/ano.</p>'
    return _pagina_simples("Plano Black", f"""<style>.gl li{{margin:6px 0}}.gl{{padding-left:20px;line-height:1.5}}</style>
<h2>O Painel do Licitante é do plano Black</h2><p class="sub">Seu plano é o {atual}. Mude para o Black e tenha tudo do Premium mais o Painel do Licitante, com inteligência artificial:</p>
<ul class="gl">{itens}</ul>
{preco}
<a class="bt2" href="/assinar?trocar=1">Mudar para o Black</a><a class="bt2 sec" href="/">Voltar para a busca</a>""")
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
    """Os primeiros assinantes (Silver e Premium) pagam o preço de fundador enquanto continuarem assinando."""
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


def _preco(plano, normal=False):
    """Valor a cobrar no plano (mensal, anual, std-…, blk-…): o de fundador enquanto houver vaga, senão o normal."""
    std, blk, anual = plano.startswith("std"), plano.startswith("blk"), plano.endswith("anual")
    if blk:
        f = not normal and _vaga_black()
        return (PRECO_BLACK_ANUAL_FUNDADOR if f else PRECO_BLACK_ANUAL) if anual else (PRECO_BLACK_FUNDADOR if f else PRECO_BLACK)
    f = not normal and _vaga_fundador()
    if std:
        return (PRECO_STD_ANUAL_FUNDADOR if f else PRECO_STD_ANUAL) if anual else (PRECO_STD_FUNDADOR if f else PRECO_STD)
    return (PRECO_ANUAL_FUNDADOR if f else PRECO_ANUAL) if anual else (PRECO_FUNDADOR if f else PRECO_MENSAL)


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
    nome = ("Silver " if std else "Black " if blk else "Premium ") + ("anual" if anual else "mensal")
    cid = _asaas_cliente(u, doc)
    sub = _asaas_assinatura_ativa(cid)
    if sub and (_asaas_tipo(sub) != ("std" if std else "blk" if blk else "gold") or (sub.get("cycle") == "YEARLY") != anual):
        # trocou de plano: muda o valor da assinatura (a fatura em aberto também) e libera o novo plano já
        valor = _preco(plano)
        _asaas("POST", "/subscriptions/" + sub["id"], {"value": valor, "cycle": "YEARLY" if anual else "MONTHLY",
                                                     "description": "NaMiraPregão - " + nome, "updatePendingPayments": True})
        if u.get("status") in ("ativo", "cancelado"):
            conta_mudar(u["email"], {"plano": plano})
        sub = _asaas("GET", "/subscriptions/" + sub["id"])
    if not sub:
        valor = _preco(plano)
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
    return "std" if ("Silver" in d or "Standard" in d) else "blk" if "Black" in d else "gold"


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


# ===== Certificado digital e-CNPJ A1 (vale 1 ano): o assinante compra pelo site; a emissão é feita pela certificadora parceira
_cert_avisados = set()  # o Asaas manda CONFIRMED e RECEIVED: avisa uma vez só
CERT_PRECOS = {"std": 154.90, "gold": 104.90, "blk": 94.90, "blk-anual": 0.0, "avulso": 179.90}
CERT_AVULSO = False  # venda para quem não tem plano: desligada (o certificado é exclusivo dos assinantes). True liga o preço avulso.  # já cobrem a taxa do cartão + antecipação
CERT_HORAS = ["18:30", "18:40", "18:50", "19:00", "19:10", "19:20", "19:30", "19:40"]  # atendimento da certificadora: 18:30 às 19:40
_DIAS_SEM = ["segunda-feira", "terça-feira", "quarta-feira", "quinta-feira", "sexta-feira", "sábado", "domingo"]


def _cert_hoje():
    import datetime
    return (datetime.datetime.utcnow() - datetime.timedelta(hours=3)).date()


def _cert_dia_min():
    import datetime
    d, uteis = _cert_hoje(), 0  # 2 dias úteis depois do pagamento: dá tempo de o dinheiro do cartão (antecipado) cair
    while uteis < 2:
        d += datetime.timedelta(days=1)
        if d.weekday() < 5:
            uteis += 1
    return d.isoformat()


def _cert_dia_max():
    import datetime
    return (_cert_hoje() + datetime.timedelta(days=90)).isoformat()


def _fone_fmt(f):
    f = _so_numeros(f)
    return f"({f[:2]}) {f[2:-4]}-{f[-4:]}" if len(f) in (10, 11) else f


def _cert_quando(dd):
    """'sexta-feira, 18/12/2026 às 10:00' a partir do dia (aaaa-mm-dd) e da hora."""
    import datetime
    try:
        d = datetime.date.fromisoformat(dd.get("dia") or "")
        return f"{_DIAS_SEM[d.weekday()]}, {d.strftime('%d/%m/%Y')} às {dd.get('hora')}"
    except ValueError:
        return dd.get("quando") or "A combinar pelo MiraChat"


def _cert_preco(u):
    """Preço do certificado para o plano da conta; sem assinatura em dia (teste, bloqueado, cancelado): None (ou o preço avulso, se ligado)."""
    if not u or u.get("status") not in ("ativo", "atrasado") or not u.get("plano"):
        return CERT_PRECOS["avulso"] if CERT_AVULSO else None
    pl = str(u.get("plano") or "")
    if pl == "blk-anual":
        return CERT_PRECOS["blk-anual"]
    return CERT_PRECOS["std" if pl.startswith("std") else "blk" if pl.startswith("blk") else "gold"]


def _cert_dados(d, u):
    """Confere os dados do pedido (só o necessário para agendar: sem documentos, como pede a certificadora)."""
    cnpj = _so_numeros(d.get("cnpj"))
    dados = {"razao": str(d.get("razao") or "").strip()[:120], "cnpj": cnpj, "resp": str(d.get("resp") or "").strip()[:80],
             "fone": _so_numeros(d.get("fone"))[:13], "email": str(d.get("email") or u.get("email") or "").strip().lower()[:120]}
    if not dados["razao"] or not dados["resp"]:
        raise ValueError("Preencha a razão social e o nome do responsável pela empresa.")
    if len(cnpj) != 14 or not _doc_valido(cnpj):
        raise ValueError("Confira o CNPJ: são 14 números.")
    if len(dados["fone"]) < 10:
        raise ValueError("Informe um celular com DDD (WhatsApp), para combinarmos a videoconferência.")
    if "@" not in dados["email"]:
        raise ValueError("Informe um e-mail válido.")
    dados["quando"] = "A combinar pelo MiraChat"
    return dados


def _cert_texto(dd):
    return (f"Razão social: {dd['razao']} | CNPJ: {_cnpj_fmt(dd['cnpj'])} | Responsável: {dd['resp']} | "
            f"WhatsApp: {dd['fone']} | E-mail: {dd['email']} | Videoconferência: {_cert_quando(dd)}")


def cert_comprar(u, d):
    """Cria a cobrança avulsa do certificado no Asaas e devolve o link para pagar (ou "" quando é grátis no Black anual)."""
    preco = _cert_preco(u)
    if preco is None:
        raise ValueError("O certificado digital é exclusivo para assinantes do NaMiraPregão. Assine um plano para pedir o seu.")
    dd = _cert_dados(d, u)
    if not preco:  # Black anual: grátis, avisa a dona direto
        _em_fundo(email_cert_dona, u, dd, 0.0)
        _em_fundo(email_cert_cliente, u, dd)
        return ""
    r = _asaas("GET", "/customers?externalReference=" + urllib.parse.quote(u["email"]))
    cid = r["data"][0]["id"] if r.get("data") else _asaas("POST", "/customers", {
        "name": dd["razao"], "cpfCnpj": dd["cnpj"], "email": u["email"], "externalReference": u["email"]})["id"]
    forma = {"cartao": "CREDIT_CARD", "boleto": "BOLETO"}.get(d.get("forma"), "PIX")  # boleto compensa em 1 a 3 dias úteis; o aviso só sai quando o Asaas confirmar
    pg = _asaas("POST", "/payments", {"customer": cid, "billingType": forma, "value": preco,
                                      "dueDate": time.strftime("%Y-%m-%d", time.gmtime(time.time() - 3 * 3600 + 2 * 86400)),
                                      "description": ("NaMiraPregão - Certificado digital e-CNPJ A1 (1 ano) | " + _cert_texto(dd))[:500],
                                      "externalReference": "cert|" + u["email"]})
    if not pg.get("invoiceUrl"):
        raise ValueError("A cobrança foi criada, mas o link ainda não apareceu. Tente de novo em 1 minuto.")
    return pg["invoiceUrl"]


def _cert_pago(u, dd, p):
    """Certificado pago: no cartão, pede a antecipação dessa cobrança (a dona paga a certificadora antes dos 32 dias); depois avisa a dona."""
    ant = ""
    if p.get("billingType") == "CREDIT_CARD":
        try:
            _asaas("POST", "/anticipations", {"payment": p["id"]})
            ant = "ok"
        except Exception as ex:
            ant = str(ex)[:200] or "erro"
            _asaas_registrar(f"antecipação do certificado não foi pedida ({p.get('id')}): {ant}")
    email_cert_dona(u, dd, float(p.get("value") or 0), ant)


def email_cert_dona(u, dd, valor, ant=""):
    """Aviso para a dona: pedido pago (ou grátis do Black anual), com os dados para agendar na certificadora."""
    from html import escape as e
    lin = "".join(f'<tr><td style="padding:6px 12px 6px 0;font:bold 13px Arial,sans-serif;color:{_EM["cinza"]};white-space:nowrap">{a}</td>'
                  f'<td style="padding:6px 0;font:15px Arial,sans-serif;color:{_EM["txt"]}">{e(b)}</td></tr>'
                  for a, b in (("Razão social", dd["razao"]), ("CNPJ", _cnpj_fmt(dd["cnpj"])), ("Responsável", dd["resp"]),
                               ("WhatsApp", _fone_fmt(dd["fone"])), ("E-mail", dd["email"]), ("Videoconferência", _cert_quando(dd)), ("Conta no site", u.get("email", "")), ("Plano", "Avulso (sem plano)" if valor == CERT_PRECOS["avulso"] else _plano_txt(u)),
                               ("Valor", "Grátis (Black anual)" if not valor else _brl(valor))))
    html = _em_casca("Novo pedido de certificado 🔐", [
        _em_p(("Um <b>cliente avulso</b> (sem plano)" if valor == CERT_PRECOS["avulso"] else "Um assinante") + " comprou o <b>certificado digital e-CNPJ A1</b>. Ele vai chamar você no <b>MiraChat</b> para combinar o dia e o horário. Veja as vagas no Flow e agende com os dados abaixo:").replace("margin:0 0 14px", "margin:0"),
        f'<table role="presentation" cellpadding="0" cellspacing="0" border="0">{lin}</table>',
        _em_nota("📌 Black anual: o certificado é grátis <b>uma vez por ano de assinatura</b>. Confira se ele ainda não pediu neste ano." if not valor
                 else "💳 O pagamento já foi confirmado pelo Asaas."
                 + ("<br>⚡ Pago no cartão: a <b>antecipação</b> já foi pedida ao Asaas. O dinheiro cai em até 2 dias úteis." if ant == "ok" else
                    f"<br>⚠️ Pago no cartão, mas a antecipação automática não deu certo ({e(ant)}). Peça a antecipação no Asaas, em Antecipações." if ant else ""),
                 tracejada=False),
    ])
    enviar_email("NaMiraPregão: novo pedido de certificado — " + dd["razao"][:60] + " — " + _cert_quando(dd), html, _email_dono())


def email_cert_cliente(u, dd):
    nome = _primeiro_nome(u)
    html = _em_casca("Pedido do certificado recebido 🔐", [
        _em_p(f"Olá{', ' + nome if nome else ''}! Recebemos o seu pedido do <b>certificado digital e-CNPJ A1</b> para <b>{dd['razao']}</b>.").replace("margin:0 0 14px", "margin:0"),
        _em_nota("📅 <b>Agora é só agendar:</b> entre no NaMiraPregão e chame a gente no <b>MiraChat</b> (o botão redondo dourado no canto da tela). "
                 "Passamos os dias e horários com vaga na agenda oficial da certificadora.<br>"
                 "🪪 No dia, tenha em mãos o documento com foto do responsável pela empresa.<br>"
                 "🔐 O certificado vale por <b>1 ano</b>.", tracejada=False),
    ])
    enviar_email("NaMiraPregão: pedido do certificado recebido", html, dd["email"])


def _cert_do_pagamento(p):
    """Lê de volta os dados do pedido gravados na descrição da cobrança."""
    dd = {"razao": "", "cnpj": "", "resp": "", "fone": "", "email": "", "quando": ""}
    for parte in str(p.get("description") or "").split("|"):
        k, _, v = parte.partition(":")
        k, v = k.strip().lower(), v.strip()
        if k == "razão social": dd["razao"] = v
        elif k == "cnpj": dd["cnpj"] = _so_numeros(v)
        elif k == "responsável": dd["resp"] = v
        elif k == "whatsapp": dd["fone"] = v
        elif k == "e-mail": dd["email"] = v
        elif k == "videoconferência": dd["quando"] = v
    return dd


def asaas_aviso(evento, corpo):
    """Recebe os avisos do Asaas (webhook). Confere tudo direto no Asaas antes de mudar a conta."""
    pg = corpo.get("payment") or {}
    if evento in ("PAYMENT_CONFIRMED", "PAYMENT_RECEIVED") and pg.get("id"):
        p = _asaas("GET", "/payments/" + pg["id"])
        if p.get("status") not in ("CONFIRMED", "RECEIVED", "RECEIVED_IN_CASH"):
            return
        email = _asaas_email(p["customer"])
        u = conta_buscar(email, fresco=True)
        if str(p.get("externalReference") or "").startswith("cert|"):  # certificado: avisa a dona e o cliente; o plano não muda
            if p["id"] in _cert_avisados:
                return
            _cert_avisados.add(p["id"])
            dd = _cert_do_pagamento(p)
            _em_fundo(_cert_pago, u or {"email": email}, dd, p)
            if dd["email"]:
                _em_fundo(email_cert_cliente, u or {"email": email}, dd)
            return _asaas_registrar(f"certificado pago: {email} ({_brl(float(p.get('value') or 0))})")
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


def _op_plano(plano, nome, marcado):
    """Opção da página Assinar: preço normal riscado e o de fundador (quando ainda há vaga)."""
    v, n, anual = _preco(plano), _preco(plano, normal=True), plano.endswith("anual")
    de = f'<s style="color:#94a3bb;font-weight:400">{_brl(n)}</s> ' if v < n else ""
    if v < n:
        vagas = VAGAS_BLACK_FUNDADOR if plano.startswith("blk") else VAGAS_FUNDADOR
        obs = f"Preço de lançamento para os {vagas} primeiros assinantes"
    else:
        obs = "Cancele quando quiser"
    if anual:
        obs = f"Sai por {_brl(v / 12)} por mês"
    return (f'<label class="plano"><input type="radio" name="plano" value="{plano}"{" checked" if marcado else ""}><span>'
            f'<b>{nome} · {de.replace("R$ ", "R$&nbsp;")}<span style="white-space:nowrap">{_brl(v).replace("R$ ", "R$&nbsp;")}/{"ano" if anual else "mês"}</span></b><small>{obs}</small></span></label>')


def pagina_assinar(u, erro=""):
    from html import escape as e
    doc = _cnpj_fmt(u.get("cnpj")) if u.get("cnpj") else ""
    teste = _situacao(u)
    aviso_teste = (f'<p class="sub" style="margin-top:10px">Você ainda está no teste grátis: a primeira cobrança vence no fim do teste. Pode pagar antes, se preferir.</p>'
                   if teste["cod"] == "teste" else "")
    atual = str(u.get("plano") or "") if u.get("status") in ("ativo", "cancelado") else ""
    return _pagina_publica("Assinar", f"""<style>.box .logo{{height:50px;margin:0 auto 26px}}.grp-pl{{margin:16px 0 6px;font-size:13px;line-height:1.45;color:#94a3bb}}.grp-pl b{{color:#fff;font-size:15px}}.cert-box{{margin:16px 0 4px;padding:13px 16px;border-radius:12px;border:1px solid rgba(233,196,106,.45);background:rgba(233,196,106,.08);font-size:14px}}.cert-box b{{color:#E9C46A}}.cert-box small{{color:#94a3bb}}.cert-box table{{width:100%;margin-top:8px;border-collapse:collapse}}.cert-box td{{padding:5px 0;border-top:1px solid rgba(255,255,255,.07)}}.cert-box td:last-child{{text-align:right}}</style><h2>Assinar o NaMiraPregão</h2>
<p class="sub">Escolha o plano. O pagamento é feito no Asaas, nosso sistema de cobrança.</p>
{f'<div class="erro">{e(erro)}</div>' if erro else ''}
<form method="post" action="/assinar">
<p class="grp-pl"><b>Premium</b> · tudo o que não usa IA: busca, alertas, Mensagens do pregoeiro, MiraRobô, MiraScore, Gastos do governo, Meus Documentos e MiraChat</p>
{_op_plano("mensal", "Premium mensal", atual in ('mensal', ''))}
{_op_plano("anual", "Premium anual", atual == 'anual')}
<p class="grp-pl"><b>Black</b> · tudo do Premium + Painel do Licitante com IA: Leitor de Edital, Pergunte ao edital, Calculadora de Lances, Gerador de Proposta, Buscador de Fornecedor e Manifestação de desclassificação e inabilitação, com 100 créditos de IA por mês</p>
{_op_plano("blk-mensal", "Black mensal", atual == 'blk-mensal')}
{_op_plano("blk-anual", "Black anual", atual == 'blk-anual')}
<p class="grp-pl"><b>Silver</b> · busca em todo o Brasil, alertas diários no e-mail, Oportunidades e MiraChat</p>
{_op_plano("std-mensal", "Silver mensal", atual == 'std-mensal')}
{_op_plano("std-anual", "Silver anual", atual == 'std-anual')}
<div class="cert-box"><b>🔐 Certificado digital e-CNPJ A1</b> <small>(vale 1 ano)</small>
<table><tr><td>Black anual</td><td><b>Grátis</b></td></tr><tr><td>Black mensal</td><td>R$ 94,90</td></tr><tr><td>Premium</td><td>R$ 104,90</td></tr><tr><td>Silver</td><td>R$ 154,90</td></tr></table></div>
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
    bt = (f'<p style="margin:22px 0"><a href="{e(botao[1])}" style="background:#D4AF37;color:#0c1730;text-decoration:none;font-weight:bold;'
          f'padding:12px 22px;border-radius:8px;display:inline-block">{e(botao[0])}</a></p>') if botao else ""
    return f"""<div style="font-family:Arial,sans-serif;max-width:540px;margin:0 auto;color:#132033">
<img src="{SITE_PUBLICO}/logo-email.png?v=12" alt="NaMiraPregão" width="240" style="display:block;margin:10px 0 20px">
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
_EM = {"az": "#1a5fd6", "botao": "#D4AF37", "navy": "#0c1730", "ouro": "#f0b429", "cinza": "#5b6b82", "borda": "#e3e9f2", "txt": "#24324a"}


def _em_botao(txt, link, cor=None):
    from html import escape as e
    return (f'<table role="presentation" cellpadding="0" cellspacing="0" border="0" style="margin:0 auto"><tr><td style="border-radius:10px;background:{cor or _EM["botao"]}">'
            f'<a href="{e(link)}" style="display:inline-block;padding:14px 30px;font:bold 16px Arial,sans-serif;color:{"#fff" if cor else _EM["navy"]};text-decoration:none;border-radius:10px">{txt}</a></td></tr></table>')


def _em_p(html):
    return f'<p style="margin:0 0 14px;font:16px/1.55 Arial,sans-serif;color:{_EM["txt"]}">{html}</p>'


def _em_faixa(html):
    """Faixa escura de destaque (teste grátis, valor pago, preço)."""
    return (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="background:{_EM["navy"]};border-radius:12px"><tr>'
            f'<td style="padding:16px 18px;font:15px/1.45 Arial,sans-serif;color:#dbe4f3">{html}</td></tr></table>')


def _em_selo(txt):
    return f'<span class="nm-ouro" style="display:inline-block;background:{_EM["ouro"]};color:{_EM["navy"]};font:bold 12px Arial,sans-serif;padding:4px 10px;border-radius:20px;letter-spacing:.3px">{txt}</span>'


def _em_nota(html, tracejada=True):
    return (f'<div class="nm-nota" style="border:1px {"dashed #c7d3e6" if tracejada else "solid " + _EM["borda"]};border-radius:12px;padding:14px 16px;'
            f'font:14px/1.55 Arial,sans-serif;color:{_EM["txt"]};background:{"#fff" if tracejada else "#f7f9fd"}">{html}</div>')


# Modo escuro dos e-mails da conta (iPhone, Apple Mail e outros que deixam o e-mail escolher as cores; o Gmail não deixa)
_EM_ESCURO = ('<style>@media (prefers-color-scheme:dark){.nm-lc{display:none!important}.nm-le{display:block!important;max-height:none!important}'
              '.nm-cx{background:#0B0E11!important}.nm-cd{background:#1E2228!important;border-color:#3A414B!important}'
              '.nm-cd [style*="color:#24324a"]{color:#D1D5DB!important}.nm-cd [style*="color:#0c1730"]{color:#F3F4F6!important}'
              '.nm-cd [style*="color:#7a889e"]{color:#9CA3AF!important}.nm-cd [style*="color:#1a5fd6"]{color:#D4AF37!important}'
              '.nm-cd [style*="#e3e9f2"]{border-color:#3A414B!important}.nm-nota{background:#252A31!important;border-color:#3A414B!important}'
              '.nm-cd .nm-ouro{color:#0c1730!important}}</style>')


def _em_casca(titulo, blocos, motivo="Você recebeu este e-mail porque tem uma conta no NaMiraPregão."):
    """Monta o e-mail. blocos: lista de trechos HTML, cada um vira uma linha do cartão."""
    from html import escape as e
    site, N, B = SITE_PUBLICO, _EM["navy"], _EM["borda"]
    linhas = "".join(f'<tr><td style="padding:{"20px" if k else "12px"} 28px 0">{b}</td></tr>' for k, b in enumerate(blocos))
    logo = "display:block;border:0;width:240px;height:auto;font:bold 22px Arial,sans-serif;color:" + _EM["az"]
    return f"""{_EM_ESCURO}<div class="nm-cx" style="margin:0;padding:24px 10px;background:#eef2f8">
<table class="nm-cd" role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="max-width:580px;margin:0 auto;background:#fff;border-radius:16px;overflow:hidden;border:1px solid {B}">
<tr><td style="padding:26px 28px 6px"><img class="nm-lc" src="{site}/logo-email.png?v=12" alt="NaMiraPregão" width="240" style="{logo}"><!--[if !mso]><!--><img class="nm-le" src="{site}/logo-email-escura.png?v=12" alt="NaMiraPregão" width="240" style="{logo.replace("display:block", "display:none")};max-height:0"><!--<![endif]--></td></tr>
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
        return (f'<tr><td valign="top" style="padding:0 14px 18px 0;width:38px"><div class="nm-ouro" style="width:34px;height:34px;border-radius:17px;background:{O};color:{N};font:bold 16px Arial,sans-serif;line-height:34px;text-align:center">{n}</div></td>'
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


def email_uso_ia(u, k, usado, lim, tipo):
    """Plano Black: avisa quando os créditos de IA do mês chegam a 80% e quando acabam."""
    nome = _primeiro_nome(u)
    mes = int(_mes_br().split("-")[1])
    prox = MESES_BR[mes % 12]
    resta = max(0, lim - usado)
    if tipo == "fim":
        tit = f"Seus créditos de IA de {MESES_BR[mes - 1]} acabaram"
        txt = (f"Olá{', ' + nome if nome else ''}! Você usou todos os <b>{lim} créditos de IA</b> deste mês. "
               f"As ferramentas com IA voltam a funcionar em <b>1º de {prox}</b>. Precisa de mais antes disso? Fale com a gente pelo MiraChat.")
        assunto = "NaMiraPregão: seus créditos de IA do mês acabaram"
    else:
        tit = f"Restam {resta} créditos de IA neste mês"
        txt = (f"Olá{', ' + nome if nome else ''}! Você já usou <b>{usado} de {lim} créditos de IA</b> de {MESES_BR[mes - 1]}. "
               f"Restam <b>{resta}</b>. Os créditos renovam em <b>1º de {prox}</b>.")
        assunto = f"NaMiraPregão: restam {resta} créditos de IA neste mês"
    html = _em_casca(tit, [
        _em_p(txt).replace("margin:0 0 14px", "margin:0"),
        _em_botao("Ver meu saldo de IA", SITE_PUBLICO + "/painel"),
        _em_nota("Seus créditos aparecem no topo do <b>Painel do Licitante</b>.", tracejada=False),
    ], motivo="Você recebeu este e-mail porque assina o plano Black do NaMiraPregão.")
    enviar_email(assunto, html, u["email"])


def email_teste_acabando(u):
    """Dois dias antes do fim do teste grátis: convite para assinar (enviado pela tarefa diária, uma vez)."""
    nome = _primeiro_nome(u)
    site, N, O = SITE_PUBLICO, _EM["navy"], _EM["ouro"]
    fim = time.strftime("%d/%m/%Y", time.gmtime(_quando(u.get("teste_ate")) - 3 * 3600))
    fundador = _vaga_fundador()
    mensal = PRECO_FUNDADOR if fundador else PRECO_MENSAL
    preco = (f'{_em_selo("🎁 PREÇO DE FUNDADOR")}<br><b style="color:#fff;font-size:24px;line-height:1.9"><s style="font-size:16px;color:#dbe4f3;font-weight:normal">{_brl(PRECO_MENSAL)}</s> {_brl(mensal)}<span style="font-size:15px;color:#dbe4f3;font-weight:normal">/mês</span></b>'
             f'<br>Esse valor fica <b style="color:{O}">enquanto você continuar assinando</b>. Restam poucas vagas.') if fundador else \
            (f'{_em_selo("ASSINATURA")}<br><b style="color:#fff;font-size:24px;line-height:1.9">{_brl(mensal)}<span style="font-size:15px;color:#dbe4f3;font-weight:normal">/mês</span></b>'
             f'<br>Ou {_brl(PRECO_ANUAL)} no plano anual. Cancele quando quiser.')
    preco = preco.replace("/mês</span></b>", "/mês</span> <span style=\"font-size:14px;color:#dbe4f3;font-weight:normal\">no Premium</span></b>", 1) + \
        f'<br><span style="font-size:13px;color:#dbe4f3">Ou plano Silver (busca e alertas) por {_brl(_preco("std-mensal"))}/mês.</span>'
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
ATUALIZADO_TERMOS = "11/12/2026"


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
                                        "Os planos são <b>Silver</b>, <b>Premium</b> e <b>Black</b>. O que cada um inclui está na página de preços. O plano Black inclui também o <b>Painel do Licitante</b>, com ferramentas de inteligência artificial (item 9).",
                                        "As informações vêm de fontes públicas, principalmente o PNCP (Portal Nacional de Contratações Públicas) e o Compras.gov.br. Não somos um órgão público e não temos ligação com essas plataformas."]),
        ("3. Confira sempre o edital", ["Fazemos o possível para mostrar dados corretos e atualizados, mas eles dependem dos portais públicos, que podem atrasar, ficar fora do ar ou conter erros. Por isso, <b>confira sempre o edital e as informações no portal oficial</b> antes de participar de uma licitação.",
                                        "O NaMiraPregão não garante que todas as licitações serão encontradas, nem que os alertas e mensagens chegarão a tempo. Prazos, propostas, documentos e lances são de responsabilidade de cada participante."]),
        ("4. Conta e acesso", ["Para usar o NaMiraPregão você cria uma conta com e-mail e senha (ou com o Google). Mantenha sua senha em segredo: o acesso é pessoal e não pode ser compartilhado com outras pessoas ou empresas.",
                               "Você é responsável pelas informações que cadastrar e pelo que for feito com a sua conta."]),
        ("5. Teste grátis, planos e pagamento", [f"Toda conta nova tem <b>{DIAS_TESTE} dias de teste grátis</b> do plano Premium, sem precisar de cartão. O Painel do Licitante (plano Black) não faz parte do teste grátis. Depois do teste, para continuar usando, é preciso assinar um plano.",
                                                 "Os preços ficam na página Assinar. A assinatura <b>renova automaticamente</b> a cada mês (plano mensal) ou ano (plano anual), até você cancelar. Preço de fundador: no <b>Premium</b>, o valor promocional vale nos primeiros 12 meses; depois, a assinatura passa para o preço normal do plano, com aviso por e-mail antes. No <b>Black</b>, o preço de fundador vale para os primeiros assinantes, conforme as vagas, <b>enquanto a assinatura continuar ativa</b>; se a assinatura for cancelada ou encerrada, uma nova assinatura terá o preço normal.",
                                                 "As cobranças são feitas pelo Asaas, que aceita Pix, boleto e cartão. O NaMiraPregão não recebe nem guarda dados do seu cartão. É emitido <b>recibo de pagamento</b>.",
                                                 "Se o pagamento atrasar, o acesso continua por até 3 dias. Depois disso, fica bloqueado até o pagamento ser feito. Seus alertas e dados ficam guardados."]),
        ("6. Cancelamento e reembolso", ["Você pode cancelar quando quiser, em <b>Minha conta</b>. Após cancelar, o acesso continua até o fim do período já pago e não haverá novas cobranças.",
                                         "Se você se arrepender da primeira contratação, pode pedir o reembolso integral em até 7 dias depois do pagamento (direito de arrependimento, art. 49 do Código de Defesa do Consumidor), pelo contato informado no item 1. Fora desse caso, não há devolução proporcional de períodos já pagos."]),
        ("7. Uso correto", ["Não é permitido: revender ou repassar o acesso; compartilhar a conta; copiar o conteúdo do site em massa por meios automáticos; tentar burlar a segurança ou atrapalhar o funcionamento do site.",
                            "Se isso acontecer, a conta pode ser suspensa ou encerrada."]),
        ("8. Extensão do Chrome", ["A extensão “NaMiraPregão – Mensagens e MiraRobô” lê, no seu próprio navegador, as páginas do Compras.gov.br que você abre, para organizar as mensagens, os itens e a sua posição nas disputas. Ela não guarda sua senha do Compras.gov.br.",
                                   "O <b>MiraRobô</b> só funciona quando você o liga em um item. Ele dá lances automaticamente na disputa aberta no seu Chrome, respeitando o valor mínimo e as regras que você definir. Você é responsável por configurar o robô, acompanhar a disputa e pelos lances enviados. Se o computador desligar, a internet cair ou o portal mudar, o robô pode parar de funcionar."]),
        ("9. Painel do Licitante e inteligência artificial (plano Black)", ["O Painel do Licitante reúne ferramentas que usam inteligência artificial: Leitor de Edital, Pergunte ao edital, Calculadora de Lances, Gerador de Proposta, Buscador de Fornecedor e Manifestação de desclassificação e inabilitação.",
                                   "<b>Créditos de IA:</b> o plano Black inclui 100 créditos de IA por mês. Cada uso das ferramentas com IA desconta créditos, conforme o tamanho do trabalho (a manifestação, por exemplo, gasta mais que uma pergunta). Os créditos recomeçam no dia 1º de cada mês e o que não for usado não acumula para o mês seguinte. O Painel do Licitante mostra quantos créditos ainda restam.",
                                   "<b>A inteligência artificial pode errar.</b> Resumos, respostas, cálculos, propostas e manifestações são sugestões para ajudar o seu trabalho. Confira sempre no edital e revise os textos antes de usar ou enviar. A decisão de participar, o valor dos lances e o conteúdo enviado ao órgão são de responsabilidade de quem usa.",
                                   "Os editais, arquivos e textos que você envia às ferramentas são processados pela <b>Anthropic</b>, empresa que fornece a inteligência artificial, apenas para gerar a resposta. Veja mais na <a href=\"/privacidade\">Política de privacidade</a>."]),
        ("10. Limite de responsabilidade", ["O NaMiraPregão é uma ferramenta de apoio. Não nos responsabilizamos por perdas decorrentes de licitações não encontradas, informações erradas vindas dos portais públicos, mensagens não recebidas, instabilidade da internet ou dos portais, nem por decisões tomadas com base nas informações do site.",
                                           "Em qualquer caso, a responsabilidade do NaMiraPregão fica limitada ao valor pago pelo usuário nos últimos 3 meses."]),
        ("11. Mudanças no serviço e nestes Termos", ["Podemos melhorar, mudar ou encerrar funcionalidades. Se estes Termos ou os preços mudarem, avisaremos por e-mail com antecedência. Mudanças de preço só valem a partir da renovação seguinte."]),
        ("12. Lei e foro", ["Estes Termos seguem as leis do Brasil. Fica eleito o foro de Brasília/DF, ressalvado o direito do consumidor de usar o foro do seu domicílio."]),
    ])


def pagina_privacidade():
    c = _contato_html()
    return _texto_legal("Política de privacidade", [
        ("1. Quem cuida dos seus dados", [f"Esta Política explica como o NaMiraPregão (namirapregao.com.br), oferecido por Rute Pereira da Silva, de Brasília/DF, trata os seus dados pessoais, de acordo com a Lei Geral de Proteção de Dados (LGPD, Lei 13.709/2018). Contato para assuntos de privacidade: {c}."]),
        ("2. Quais dados coletamos", ["<b>Cadastro:</b> nome, e-mail, CNPJ e razão social da empresa (a razão social é preenchida automaticamente com dados públicos da Receita Federal) e sua senha, guardada de forma cifrada (nem nós conseguimos ler).",
                                      "<b>Login com Google:</b> se você entrar pelo Google, recebemos apenas seu nome e e-mail.",
                                      "<b>Uso do serviço:</b> os alertas que você cria (palavras, estados, categorias) e a data do último e-mail enviado.",
                                      "<b>Meus Documentos e foto:</b> os arquivos que você enviar (contrato social, certidões, atestados e outros), com as datas de validade que você informar, e a foto ou logo da conta. Ficam numa área privada: só você acessa pelo site, e servem apenas para você guardar, baixar e receber o aviso de vencimento. Ao remover um documento, o arquivo é apagado.",
                                      "<b>Painel do Licitante (plano Black):</b> os editais, arquivos e textos que você envia às ferramentas de inteligência artificial e a contagem de usos de cada mês.",
                                      "<b>Pagamento:</b> CPF ou CNPJ de cobrança e a situação da assinatura. Os dados de pagamento (cartão, Pix, boleto) ficam com o Asaas; não recebemos nem guardamos dados de cartão.",
                                      "<b>No seu navegador:</b> as licitações salvas em Oportunidades e as mensagens lidas pela extensão do Chrome ficam guardadas no seu próprio computador, não nos nossos servidores."]),
        ("3. Para que usamos", ["Criar e manter sua conta; mandar os alertas diários e os e-mails da conta (boas-vindas, troca de senha, pagamento); cobrar e controlar a assinatura; dar suporte; cumprir obrigações legais; e proteger o site contra fraudes e abusos.",
                                "Não vendemos seus dados e não usamos seus dados para propaganda de terceiros."]),
        ("4. Com quem compartilhamos", ["Só com os serviços necessários para o NaMiraPregão funcionar: <b>Render</b> (hospedagem do site), <b>Supabase</b> (banco de dados), <b>Resend</b> (envio de e-mails), <b>Asaas</b> (cobranças), <b>Google</b> (login, se você escolher), <b>BrasilAPI</b> (consulta pública do CNPJ ao criar a conta) e <b>Anthropic</b> (inteligência artificial do Painel do Licitante, que recebe só o que você envia às ferramentas para gerar a resposta e, pelas regras dela, não usa esses dados para treinar seus modelos). Alguns desses serviços podem guardar dados fora do Brasil, com proteções adequadas.",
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
    std_m = PRECO_STD_FUNDADOR if fundador else PRECO_STD
    h = (h.replace("{{ICONES}}", icones).replace("{{LOGO}}", LOGO_TOPO)
         .replace("{{MENSAL}}", _brl(mensal)).replace("{{ANUAL}}", _brl(PRECO_ANUAL)).replace("{{ANUAL_MES}}", _brl(PRECO_ANUAL / 12))
         .replace("{{STD}}", _brl(std_m)).replace("{{STD_DE}}", f"<s>{_brl(PRECO_STD)}</s> · preço de fundador enquanto assinar · ou {_brl(PRECO_STD_ANUAL_FUNDADOR)}/ano" if fundador else f"ou {_brl(PRECO_STD_ANUAL)}/ano · cancele quando quiser")
         .replace("{{BLACK}}", _brl(PRECO_BLACK_FUNDADOR if blk_f else PRECO_BLACK))
         .replace("{{BLACK_FITA}}", f"🏷️ Só {VAGAS_BLACK_FUNDADOR} vagas com preço de fundador" if blk_f else "🤖 Com IA")
         .replace("{{BLACK_DE}}", f"<s>{_brl(PRECO_BLACK)}</s> · preço de fundador enquanto assinar · ou {_brl(PRECO_BLACK_ANUAL_FUNDADOR)}/ano" if blk_f else f"ou {_brl(PRECO_BLACK_ANUAL)}/ano · cancele quando quiser").replace("{{BLACK_ANUAL}}", _brl(PRECO_BLACK_ANUAL))
         .replace("{{LEITURAS}}", str(LIMITES_IA["leitura"])).replace("{{MANIFS}}", str(LIMITES_IA["manifestacao"]))
         .replace("{{FITA}}", f'<div class="fita">🏷️ Valor especial para os primeiros assinantes</div>' if fundador else '<div class="fita">⭐ Mais completo</div>')
         .replace("{{DE}}", f"<s>{_brl(PRECO_MENSAL)}</s> · preço de fundador enquanto assinar · ou {_brl(PRECO_ANUAL_FUNDADOR)}/ano" if fundador else f"ou {_brl(PRECO_ANUAL)}/ano · cancele quando quiser"))
    _landing_cache[:] = [time.time(), h]
    return h


def _tratar_contas(handler):
    """Páginas de conta: /criar-conta, /minha-conta, /assinar, /admin. Devolve True se tratou."""
    caminho = urllib.parse.urlparse(handler.path).path
    if caminho in ("/esqueci", "/nova-senha") and _sb_ligado():
        return _tratar_senha(handler)
    if caminho not in ("/criar-conta", "/minha-conta", "/assinar", "/admin", "/termos", "/privacidade", "/certificado"):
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
    if caminho == "/certificado":
        if c.get("dona") and handler.command == "GET":
            return False
        if c.get("dona") and handler.headers.get("X-NM-Cert"):  # a dona testa o botão: nada é cobrado
            corpo = json.dumps({"previa": "Teste da CEO: aqui o cliente vai para a página de pagamento do Asaas (Pix, boleto ou cartão). Nenhuma cobrança foi criada."}, ensure_ascii=False).encode()
            handler.send_response(200)
            handler.send_header("Content-Type", "application/json; charset=utf-8")
            handler.send_header("Content-Length", str(len(corpo)))
            handler.end_headers()
            handler.wfile.write(corpo)
            return True
        if c.get("dona"):
            _html(handler, pagina_certificado(c, dona=True))
            return True
        u = conta_buscar(c["email"], fresco=True) or c
        if handler.command == "POST" and handler.headers.get("X-NM-Cert"):  # página nova (com calendário): responde em JSON
            d = _ler_form(handler)
            try:
                link = cert_comprar(u, d)
                r = {"link": link} if link else {"ok": "Pedido do certificado recebido! Agora chame a gente no MiraChat (botão no canto da tela) para agendar a videoconferência."}
            except ValueError as ex:
                r = {"erro": str(ex)}
            except Exception:
                r = {"erro": "Não consegui falar com o sistema de pagamento agora. Tente de novo em instantes."}
            corpo = json.dumps(r, ensure_ascii=False).encode()
            handler.send_response(200)
            handler.send_header("Content-Type", "application/json; charset=utf-8")
            handler.send_header("Content-Length", str(len(corpo)))
            handler.end_headers()
            handler.wfile.write(corpo)
            return True
        if handler.command == "GET" and not _situacao(u)["bloqueado"]:
            return False  # abre como página do site, com o menu do lado (montada pelo JavaScript)
        if handler.command == "POST":
            d = _ler_form(handler)
            try:
                link = cert_comprar(u, d)
            except ValueError as ex:
                _html(handler, pagina_certificado(u, str(ex), d))
                return True
            except Exception:
                _html(handler, pagina_certificado(u, "Não consegui falar com o sistema de pagamento agora. Tente de novo em instantes.", d))
                return True
            if link:
                _redirecionar(handler, link)
            else:
                _html(handler, pagina_minha_conta(u, "Pedido do certificado recebido! Agora chame a gente no MiraChat para agendar a videoconferência."))
            return True
        _html(handler, pagina_certificado(u))
        return True
    if c.get("dona"):
        _html(handler, _pagina_simples("Minha conta", "<h2>Minha conta</h2><p class='sub'>Você é a dona do NaMiraPregão: acesso completo, sem cobrança.</p>" + (_bloco_foto(c) if _sb_ligado() else "") + "<a class='bt2' href='/admin'>Ir para a Administração</a><a class='bt2 sec' href='/certificado'>🔐 Ver a página do certificado</a><a class='bt2 sec' href='/'>Voltar para o NaMiraPregão</a><p class='pe'><a href='/sair'>Sair</a></p>"))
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


def _ver_como(handler):
    """A dona escolheu ver o site como o Premium ("gold") ou o Silver ("std") vê (botão no menu, só para testes). "" = Black."""
    for p in (handler.headers.get("Cookie") or "").split(";"):
        p = p.strip()
        if p in ("nm_ver=gold", "nm_ver=std"):
            return p[7:]
    return ""


def _ver_como_gold(handler):
    return _ver_como(handler) != ""


def _tratar_entrar_sair(handler):
    """POST /entrar (confere a senha) e GET /sair. Devolve True se tratou."""
    caminho = urllib.parse.urlparse(handler.path).path
    if handler.command == "GET" and caminho == "/sair":
        _redirecionar(handler, "/", [_cookie_acesso(handler, "", 0), _cookie_conta(handler, "")])
        return True
    if handler.command == "GET" and caminho == "/ver-como":  # só a dona: alterna entre ver o site como Black ou como Premium (para testes)
        c = _conta(handler) or {}
        if not c.get("dona"):
            _redirecionar(handler, "/")
            return True
        prox = {"": "gold", "gold": "std", "std": ""}[_ver_como(handler)]  # Black → Premium → Silver → Black
        _redirecionar(handler, "/", f"nm_ver={prox}; Path=/; Max-Age={30 * 86400 if prox else 0}; SameSite=Lax")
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
        if caminho in ("/criar-conta", "/admin", "/assinar", "/esqueci", "/nova-senha", "/certificado"):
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
        if caminho == "/api/fornecedores":  # salva a lista inteira de Meus Fornecedores
            if _barrar_sem_senha(self, caminho):
                return
            email = (_conta(self) or {}).get("email")
            try:
                tam = min(int(self.headers.get("Content-Length") or 0), 500000)
                d = json.loads(self.rfile.read(tam).decode("utf-8") or "{}")
                if not email or not _sb_ligado():
                    raise ValueError("Entre na sua conta.")
                return self._send(200, json.dumps({"lista": fornec_salvar(email, d.get("lista"))}, ensure_ascii=False), "application/json; charset=utf-8")
            except ValueError as ex:
                return self._send(400, json.dumps({"erro": str(ex)}, ensure_ascii=False), "application/json; charset=utf-8")
            except Exception as ex:
                sys.stderr.write("fornecedores: " + erro_txt(ex) + "\n"); sys.stderr.flush()
                return self._send(500, '{"erro": "Não consegui salvar agora. Tente de novo em instantes."}', "application/json; charset=utf-8")
        if caminho == "/api/timbrado":  # salva ou apaga o papel timbrado da conta (Manifestação)
            if _barrar_sem_senha(self, caminho):
                return
            email = (_conta(self) or {}).get("email")
            try:
                tam = min(int(self.headers.get("Content-Length") or 0), 1600000)
                d = json.loads(self.rfile.read(tam).decode("utf-8") or "{}")
                if not email or not _sb_ligado():
                    raise ValueError("Entre na sua conta para salvar o timbrado.")
                foto_apagar("timbrado:" + email.lower()) if d.get("apagar") else timbrado_salvar(email, d.get("img"))
                return self._send(200, '{"ok": true}', "application/json; charset=utf-8")
            except ValueError as ex:
                return self._send(400, json.dumps({"erro": str(ex)}, ensure_ascii=False), "application/json; charset=utf-8")
            except Exception as ex:
                sys.stderr.write("timbrado: " + erro_txt(ex) + "\n"); sys.stderr.flush()
                return self._send(500, json.dumps({"erro": "Não consegui salvar o timbrado agora."}, ensure_ascii=False), "application/json; charset=utf-8")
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
        if u.path == "/api/uasg":  # nome do órgão pelo código da UASG (para o MiraRobô)
            q = urllib.parse.parse_qs(u.query)
            return self._send(200, json.dumps({"nome": nome_uasg((q.get("c") or [""])[0])}), "application/json; charset=utf-8")
        if u.path == "/api/ia/ok":
            return self._send(200, json.dumps({"ok": pode_ferramentas_black(_conta(self)) and ia_ligada()}), "application/json; charset=utf-8")
        if u.path in ("/painel", "/manifestacao", "/calculadora", "/fornecedor", "/proposta", "/leitor") and not pode_ferramentas_black(_conta(self)):
            c = _conta(self)
            if c and not _situacao(c)["bloqueado"]:  # logado sem o Black: mostra o que o Black libera
                return _html(self, pagina_black(c))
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
        if u.path in ("/lp-busca.jpg", "/lp-robo.jpg", "/lp-estados.jpg"):
            with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), u.path[1:].replace("-", "_")), "rb") as f:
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
        if u.path == "/api/site-dados":  # Meus Fornecedores: dados do site colado no formulário
            if not _conta(self):
                return self._send(400, '{"erro": "Entre na sua conta."}', "application/json; charset=utf-8")
            try:
                d = site_dados((urllib.parse.parse_qs(u.query).get("u") or [""])[0])
            except Exception as ex:
                sys.stderr.write("site-dados: " + erro_txt(ex) + "\n"); sys.stderr.flush()
                d = {"erro": "Não consegui ler esse site."}
            return self._send(200, json.dumps(d, ensure_ascii=False), "application/json; charset=utf-8")
        if u.path == "/api/icone":  # ícone do site de um fornecedor (Meus Fornecedores)
            img = icone_site((urllib.parse.parse_qs(u.query).get("d") or [""])[0]) if _conta(self) else None
            if not img:
                self.send_response(404); self.send_header("Content-Length", "0"); self.send_header("Cache-Control", "private, max-age=86400"); self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "image/png" if img[:4] == b"\x89PNG" else "image/x-icon" if img[:4] == b"\x00\x00\x01\x00" else "image/jpeg" if img[:3] == b"\xff\xd8\xff" else "image/gif")
            self.send_header("Content-Length", str(len(img))); self.send_header("Cache-Control", "private, max-age=604800"); self.end_headers()
            self.wfile.write(img)
            return
        if u.path == "/api/fornecedores":  # Meus Fornecedores
            email = (_conta(self) or {}).get("email")
            if not email or not _sb_ligado():
                return self._send(400, '{"erro": "Entre na sua conta."}', "application/json; charset=utf-8")
            return self._send(200, json.dumps({"lista": fornec_de(email)}, ensure_ascii=False), "application/json; charset=utf-8")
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
        if u.path == "/api/timbrado":  # papel timbrado salvo na conta de quem está logado
            f = timbrado_de((_conta(self) or {}).get("email")) if _sb_ligado() else None
            if not f:
                return self._send(404, "sem timbrado", "text/plain; charset=utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "image/png" if f[:4] == b"\x89PNG" else "image/jpeg")
            self.send_header("Content-Length", str(len(f)))
            self.send_header("Cache-Control", "private, no-store")
            self.end_headers()
            self.wfile.write(f)
            return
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
                c = _conta(self) or {}  # o MiraScore usa as cores do plano (Silver grafite, Premium grafite e rosé, Black preto)
                ver = _ver_como(self) if c.get("dona") else ""  # a dona vendo como Premium/Silver vê as cores deles
                if ver == "std" or (not c.get("dona") and _nivel(c) == "standard"):
                    q["plano"] = "silver"
                elif ver or not pode_ferramentas_black(c):
                    q["plano"] = "premium"
            return _redirecionar(self, SCORE_URL + "/" + ("?" + urllib.parse.urlencode(q) if q else ""))
        if u.path in ("/logo-email.png", "/logo-email-escura.png"):
            with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "logo_email_escura.png" if "escura" in u.path else "logo_email.png"), "rb") as f:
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
        if u.path == "/api/compra-info":  # data da disputa e objeto de uma compra do Compras.gov.br (id de 17 dígitos), pelo PNCP
            cid = re.sub(r"\D", "", (urllib.parse.parse_qs(u.query).get("c") or [""])[0])
            try:
                return self._send(200, json.dumps(compra_dados_abertos(cid), ensure_ascii=False), "application/json; charset=utf-8")
            except Exception:
                return self._send(200, "{}", "application/json; charset=utf-8")
        if u.path == "/api/minhas-vitorias":
            cn = _cnpj_conta(_conta(self))
            if not cn:
                return self._send(200, '{"semCnpj": true, "itens": []}', "application/json; charset=utf-8")
            try:
                return self._send(200, json.dumps({"itens": minhas_vitorias(cn)}, ensure_ascii=False), "application/json; charset=utf-8")
            except Exception as e:
                return self._send(502, json.dumps({"erro": "O Compras.gov.br não respondeu: " + erro_txt(e)}, ensure_ascii=False), "application/json; charset=utf-8")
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
        if u.path == "/sons/confete.mp3":  # som do estouro de confete (Pixabay, licença livre para uso comercial)
            try:
                with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "sons", "confete.mp3"), "rb") as f:
                    dados = f.read()
            except OSError:
                return self._send(404, "não encontrado", "text/plain; charset=utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "audio/mpeg")
            self.send_header("Content-Length", str(len(dados)))
            self.send_header("Cache-Control", "public, max-age=604800")
            self.end_headers()
            self.wfile.write(dados)
            return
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
        if u.path in ("/", "/index.html", "/licitacao", "/gastos", "/alertas", "/mensagens", "/atendimento", "/robo", "/meu-dia", "/participacoes", "/documentos", "/fornecedores", "/tutorial", "/como-usar", "/manifestacao", "/calculadora", "/fornecedor", "/proposta", "/leitor", "/painel", "/carteira", "/certificado"):
            pagina = PAGINA.replace("__EXT_VER__", extensao_versao())
            if _senha_site():
                from html import escape
                c = _conta(self) or {}
                nome = (c.get("nome") or "").strip() or "Minha conta"
                ini = "".join(w[0] for w in nome.split()[:2]).upper()
                av = _avatar(c.get("email"), ini)
                pagina = pagina.replace("<!--CONTA-->", f'<div class="conta" title="Minha conta">{_selo_plano(c, _ver_como(self) if c.get("dona") else "")}<a class="quem" href="/minha-conta">{av}<b>{escape(nome)}</b></a>'
                                        + ('<a href="/atendimento" title="MiraChat">MiraChat</a><a href="/admin" title="Administração">Admin</a>' if c.get("dona") and _sb_ligado() else '')
                                        + '<a href="/sair" title="Sair do NaMiraPregão">Sair</a></div>', 1)
                # todos os planos usam o visual preto e dourado da logo; a diferença entre eles fica nas ferramentas
                # Silver e Premium: grafite; Black: preto profundo
                ver = _ver_como(self) if c.get("dona") else ""  # só a dona: ver o site como o Premium ou o Silver vê
                ver_gold = bool(ver)
                cls = ("std " if _nivel(c) == "standard" or ver == "std" else "") + "nm-black" + ("" if pode_ferramentas_black(c) and not ver_gold else " nm-grafite")
                pagina = pagina.replace("<html", f'<html class="{cls}"', 1)
                if u.path in ("/painel", "/carteira") and pode_ferramentas_black(c):  # créditos de IA do mês (Painel do Licitante e Meus Créditos)
                    uso = uso_ia_ler(c)
                    mes = int(_mes_br().split("-")[1])
                    dados = {"dona": bool(c.get("dona")), "mes": MESES_BR[mes - 1], "prox": MESES_BR[mes % 12],
                             "itens": [["creditos", "créditos de IA", creditos_usados(uso), 100]],
                             "det": [int(uso.get(k) or 0) for k in ("leitura", "pergunta", "manifestacao")]}
                    pagina = pagina.replace("</head>", "<script>window.NM_USO=" + json.dumps(dados, ensure_ascii=False).replace("<", "\\u003c") + "</script></head>", 1)
                if u.path == "/participacoes":  # Minhas participações: o CNPJ da conta, para reconhecer as vitórias no resultado oficial
                    pagina = pagina.replace("</head>", "<script>window.NM_CNPJ=" + json.dumps(_cnpj_conta(c)) + "</script></head>", 1)
                if u.path == "/certificado":  # Certificado digital: preço da conta e dados já conhecidos
                    uc = c if c.get("dona") else (conta_buscar(c.get("email"), fresco=True) or c)
                    if c.get("dona"):  # a dona vê igual ao assinante do plano que está vendo (Black, ou Silver/Premium em "ver como")
                        vc = _ver_como(self)
                        uc = dict(uc, dona=False, status="ativo", plano={"std": "std-mensal", "gold": "mensal"}.get(vc, "blk-mensal"))
                    pr = _cert_preco(uc)
                    cd = {"preco": pr, "semPlano": pr is None, "avulso": CERT_PRECOS["avulso"], "eAvulso": CERT_AVULSO and pr == CERT_PRECOS["avulso"],
                          "plano": "" if pr is None or (CERT_AVULSO and pr == CERT_PRECOS["avulso"]) else _plano_txt(uc),
                          "precos": [["Black anual", CERT_PRECOS["blk-anual"]], ["Black mensal", CERT_PRECOS["blk"]], ["Premium", CERT_PRECOS["gold"]], ["Silver", CERT_PRECOS["std"]]] + ([["Sem plano (avulso)", CERT_PRECOS["avulso"]]] if CERT_AVULSO else []),
                          "razao": uc.get("empresa") or "", "cnpj": _cnpj_fmt(uc.get("cnpj")) if len(_so_numeros(uc.get("cnpj"))) == 14 else "",
                          "resp": uc.get("nome") or "", "email": uc.get("email") or ""}
                    pagina = pagina.replace("</head>", "<script>window.NM_CERT=" + json.dumps(cd, ensure_ascii=False).replace("<", "\\u003c") + "</script></head>", 1)
                if u.path == "/meu-dia":  # Meu dia: quantos dias faltam do plano
                    s = _situacao(c)
                    dias = int((s["fim"] - time.time()) // 86400) + 1 if s.get("fim") and not c.get("dona") else None
                    plano = {"nome": "Seu plano" if c.get("dona") else _plano_txt(c), "dias": dias,
                             "texto": "CEO do NaMiraPregão" if c.get("dona") else (("restante" if dias == 1 else "restantes") + (" do teste" if s["cod"] == "teste" else "")) if dias else s["texto"]}
                    vc = _ver_como(self) if c.get("dona") else ""
                    plano["selo"] = _selo_plano(c, vc)  # o mesmo selo do topo (Silver, Premium, Black)
                    if c.get("dona"):  # a dona tem o Black, sem vencimento (ou o plano que está vendo em "ver como")
                        plano.update({"plano": {"std": "Silver", "gold": "Premium"}.get(vc, "Black"), "texto": "Sem vencimento · CEO do NaMiraPregão"})
                    pagina = pagina.replace("</head>", "<script>window.NM_PLANO=" + json.dumps(plano, ensure_ascii=False).replace("<", "\\u003c") + "</script></head>", 1)
                if _sb_ligado():  # MiraChat: suporte para todos os planos
                    pagina = pagina.replace("<!--CHAT-->", "<script>window.SL_PAPEL=" + json.dumps("dona" if c.get("dona") else "assinante")
                                            + ";window.SL_DONA=" + json.dumps((os.environ.get("SITE_NOME", "").strip() or "Rute Silva").split(" ")[0]) + ";</script>", 1)
                pagina = pagina.replace("<!--PAINEL-->", '<a class="aba" id="aba-painel" href="/painel" target="_blank" rel="noopener" title="Painel do Licitante (abre em outra aba)"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M8 7V5a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/><rect x="3" y="7" width="18" height="13" rx="2"/><path d="M3 12h18"/><path d="M11 12v2h2v-2"/></svg>Painel do Licitante</a><a class="aba" id="aba-cart" href="/carteira" title="Seus créditos de IA do mês"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><ellipse cx="9" cy="7" rx="5.5" ry="2.5"/><path d="M3.5 7v4c0 1.4 2.5 2.5 5.5 2.5s5.5-1.1 5.5-2.5V7"/><path d="M3.5 11v4c0 1.4 2.5 2.5 5.5 2.5 1 0 1.9-.1 2.7-.3"/><circle cx="16.5" cy="15.5" r="4.5"/><path d="M16.5 13.5v4"/></svg>Meus Créditos</a>' if pode_ferramentas_black(c) else '<a class="aba" id="aba-painel" href="/painel" title="Painel do Licitante (plano Black)"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><rect x="5" y="11" width="14" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 8 0v4"/></svg>Painel do Licitante<span class="pl-trava">Black</span></a>', 1)
                pagina = pagina.replace("<!--CONTA-LAT-->", f'<div class="lat-conta"><a class="quem" href="/minha-conta" title="Minha conta">{av}<b>{escape(nome)}</b></a>'
                                        + ('<a class="aba" id="aba-sup" href="/atendimento" title="Conversas com os assinantes"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M4 13a8 8 0 0 1 16 0"/><rect x="2.5" y="13" width="4" height="6" rx="1.5"/><rect x="17.5" y="13" width="4" height="6" rx="1.5"/><path d="M20 19a3 3 0 0 1-3 3h-3"/></svg>MiraChat <b class="nmsg" id="n-sup" hidden>0</b></a>' if c.get("dona") and _sb_ligado() else '')
                                        + ('<a class="aba" href="/admin" title="Administração"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3l8 3v6c0 4.5-3.4 8.3-8 9-4.6-.7-8-4.5-8-9V6z"/><path d="M9 12l2 2 4-4"/></svg>Admin</a>' if c.get("dona") and _sb_ligado() else '')
                                        + ((f'<a class="aba" href="/ver-como" title="Só você vê este botão: troca o visual para testar"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M2 12s3.6-7 10-7 10 7 10 7-3.6 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="3"/></svg>{ {"": "Ver como Premium", "gold": "Ver como Silver", "std": "Ver como Black"}[ver] }</a>') if c.get("dona") else '')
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

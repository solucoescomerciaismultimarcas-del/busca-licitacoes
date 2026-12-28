let fila = Promise.resolve();
// Guarda as licitações acompanhadas e avisa quando chega mensagem nova.
const SIGA = "https://namirapregao.com.br/mensagens";
const MOD = { 5: "Pregão", 6: "Dispensa", 7: "Concorrência", 4: "Concorrência", 3: "Concurso", 2: "Leilão" };
function semAc(s) { return String(s || "").normalize("NFKD").replace(/[̀-ͯ]/g, "").toLowerCase(); }
function soNum(s) { return String(s || "").replace(/\D/g, ""); }
async function ler() { return chrome.storage.local.get({ compras: {}, config: { cnpjs: "", nomes: "", palavras: "", avisarGerais: true, avisarSistema: false, avisarDesclass: true } }); }
function praMim(texto, cfg) {
  const t = semAc(texto), n = soNum(texto);
  const cnpjs = cfg.cnpjs.split(/[,;\n]/).map(soNum).filter((x) => x.length >= 8);
  if (cnpjs.some((c) => n.includes(c.slice(0, 8)))) return true;
  const nomes = (cfg.nomes + "," + cfg.palavras).split(/[,;\n]/).map(semAc).map((x) => x.trim()).filter((x) => x.length >= 4);
  return nomes.some((x) => t.includes(x));
}
// mensagem para outro fornecedor: o pregoeiro cita um CNPJ que não é o seu
function tipoMsg(msg) {
  if (msg.paraMim) return "mim";
  const tx = semAc(msg.texto).replace(/sob pena de[^.;]*/g, "");  // "sob pena de não aceitação" é aviso da convocação, não desclassificação
  if (/desclassific|inabilit|recusad|rejeitad/.test(tx) || (!/convocad/.test(tx) && /nao aceit|nao atende/.test(tx))) return "desclass";
  if (msg.remetente === "0") return "sistema";
  if (/\b\d{2}\.?\d{3}\.?\d{3}\b/.test(msg.texto)) return "outro";
  return "geral";
}
function titulo(c) {
  const i = c.info || {};
  return i.numero ? `${MOD[i.modalidade] || "Compra"} ${i.numero}/${i.ano}` : "Compra " + c.id;
}
async function atualizarSelo() {
  const { compras } = await ler();
  const n = Object.values(compras).reduce((s, c) => s + (c.novas || 0), 0);
  chrome.action.setBadgeText({ text: n ? String(n) : "" });
  chrome.action.setBadgeBackgroundColor({ color: "#e5484d" });
}
chrome.runtime.onMessage.addListener((m, quem, responder) => {
  if (m.tipo === "config") { chrome.storage.local.set({ config: m.config }).then(() => responder(true)); return true; }
  if (m.tipo === "lidas") { marcarLidas(m.compra).then(() => responder(true)); return true; }
  if (m.tipo === "dados") { ler().then(responder); return true; }
  if (m.tipo === "diag") {
    if (/dataHoraBrasilia|^\s*h\s*$|^\s*$/.test(m.amostra || "")) return;  // tique do relógio e "estou vivo": não interessam
    fila = fila.then(async () => {  // um de cada vez, para uma anotação não apagar a outra
      let { diag } = await chrome.storage.local.get({ diag: [] });
      const dest = ((m.amostra || "").match(/destination:([^\n]+)/) || [])[1] || "";
      const chave = m.url.startsWith("WS ") ? m.url + "#" + dest + "#" + (m.amostra || "").slice(0, 60) : m.url.split("?")[0];
      diag = diag.filter((x) => x.chave !== chave);
      diag.unshift({ chave, url: m.url, amostra: m.amostra, pagina: m.pagina });
      await chrome.storage.local.set({ diag: diag.slice(0, 60) });
    }).catch(() => {});
    return;
  }
  if (m.tipo === "cabec" && !m.compra && m.dados) {  // o cabeçalho veio de outro quadro da tela: acha a compra pela UASG + número/ano
    const ua = (String(m.dados.uasg).match(/uasg\s+(\d{6})/i) || [])[1], nu = String(m.dados.titulo).match(/(\d+)\s*\/\s*(\d{4})/);
    if (!ua || !nu) return;
    fila = fila.then(async () => {
      const { compras } = await ler();
      const id = Object.keys(compras).find((k) => k.length === 17 && k.startsWith(ua) && +k.slice(8, 13) === +nu[1] && k.slice(13) === nu[2]);
      if (id) await processar(Object.assign({}, m, { compra: id }));
    }).catch(() => {});
    return;
  }
  if (m.tipo === "participacoes" && Array.isArray(m.dados)) {  // lista "Minhas participações" do Compras.gov.br
    fila = fila.then(async () => {
      const { compras } = await ler();
      for (const p of m.dados) {
        if (!p || !/^\d{17}$/.test(String(p.compra))) continue;
        const c = compras[p.compra] || (compras[p.compra] = { id: p.compra, msgs: {}, novas: 0, criada: Date.now() });
        c.minhaPart = Date.now(); if (!c.visto) c.visto = Date.now();
        if (p.encerrada) c.encerradaGov = true;
        if (!c.info) c.info = { modalidade: p.modalidade, numero: p.numero, ano: p.ano, numeroUasg: p.numeroUasg, nomeUasg: p.nomeUasg };
        else if (!c.info.nomeUasg) c.info.nomeUasg = p.nomeUasg;
      }
      await chrome.storage.local.set({ compras });
    }).catch(() => {});
    return;
  }
  if (m.tipo === "leitura") { chrome.storage.local.set({ leitura: { q: Date.now(), txt: String(m.txt || "").slice(0, 400) } }); return; }
  if (!m.compra) return;
  if (quem && quem.tab) m.aba = quem.tab.id;
  fila = fila.then(() => processar(m)).catch(() => {});  // um de cada vez, para não perder dados
});
async function processar(m) {
  {
    const { compras, config } = await ler();
    const c = compras[m.compra] || (compras[m.compra] = { id: m.compra, msgs: {}, novas: 0, criada: Date.now() });
    c.pagina = m.pagina; c.visto = Date.now();
    if (m.aba != null && /disputa/.test(m.pagina || "")) c.aba = m.aba;  // aba da disputa: é nela que o robô dá o lance
    if (m.tipo === "compra") c.info = m.dados;
    if (m.tipo === "cabec" && m.dados && m.dados.periodo) {
      const its = m.dados.itens || {}; c.cab = Object.assign({}, m.dados); delete c.cab.itens;
      c.itens = c.itens || [];
      for (const [n, d] of Object.entries(its)) {
        const i = c.itens.find((x) => String(x.n) === n);
        if (i && !i.descricao) i.descricao = d;  // só completa itens que já conhecemos (os da disputa)
      }
    }
    if (m.tipo === "itens" && Array.isArray(m.dados) && m.dados.some((i) => i && typeof i === "object" && (i.numero || i.descricao))) {
      const antes = {}; (c.itens || []).forEach((i) => { antes[i.n] = i; });
      const novos = m.dados.filter((i) => i && typeof i === "object").map((i) => {
        const p = i.propostaItem || null, v = p && p.valores ? p.valores : {};
        const lance = ((v.valorPropostaInicialOuLances || {}).valorInformado) ?? ((v.valorPropostaInicial || {}).valorInformado) ?? null;
        const n = String(i.numero || i.identificador);
        const ant = antes[n] || {};
        return { n, descricao: i.descricao, situacao: i.situacao, fase: i.fase, qtd: i.quantidadeSolicitada, valor: i.valorEstimadoUnitario,
          participo: !!p || !!ant.participo, pos: p ? (p.classificacao || null) : (ant.pos || null), meuLance: p ? lance : (ant.meuLance ?? null),
          marca: p ? [p.marcaFabricante, p.modeloVersao].filter(Boolean).join(" · ") : (ant.marca || ""), chatAberto: p ? !!p.canalChatAberto : !!ant.chatAberto };
      });
      // junta com o que já tinha (a página pode mandar os itens em partes)
      const mapa = {}; (c.itens || []).forEach((i) => { mapa[i.n] = i; }); novos.forEach((i) => { mapa[i.n] = Object.assign({}, mapa[i.n] || {}, i); });
      c.itens = Object.values(mapa).sort((a, b) => Number(a.n) - Number(b.n));
      // avisos de posição e de chat aberto
      for (const i of novos) {
        const ant = antes[i.n];
        if (!ant) continue;
        if (i.pos && ant.pos && i.pos < ant.pos) aviso(c, i.pos === 1 ? `🥇 Você está em 1º lugar no item ${i.n}!` : `⬆ Você subiu para ${i.pos}º no item ${i.n}`, `${i.descricao || ""} · ${titulo(c)}. Fique atenta: pode ser chamada.`, true);
        if (i.chatAberto && !ant.chatAberto) aviso(c, `💬 O pregoeiro abriu o chat com você · item ${i.n}`, `${titulo(c)} · ${i.descricao || ""}`, true, true);
      }
      // marca sozinho os itens em que tenho proposta (se eu não marquei na mão)
      if (!c.meusItensManual && c.itens.some((i) => i.participo)) c.meusItens = c.itens.filter((i) => i.participo).map((i) => String(i.n));
    }
    if (m.tipo === "disputa") {
      // fase de lances: "G" = você tem o melhor valor; guarda e avisa quando ganha ou perde o 1º lugar
      const lista = (Array.isArray(m.dados) ? m.dados : [m.dados]).filter((x) => x && typeof x === "object" && x.numero != null);
      c.disputa = c.disputa || {};
      for (const x of lista) {
        const n = String(x.numero), ant = c.disputa[n] || null;
        const melhor = ((x.melhorValorGeral || {}).valorCalculado) ?? ((x.melhorValorGeral || {}).valorInformado) ?? null;
        const meu = ((x.melhorValorFornecedor || {}).valorCalculado) ?? ((x.melhorValorFornecedor || {}).valorInformado) ?? null;
        const pos = x.posicao || x.classificacao || x.posicaoFornecedor || null;
        const ganhando = x.situacaoParticipanteDisputa === "G" || (meu != null && melhor != null && meu <= melhor);
        const d = Object.assign({}, ant || {}, { melhor, meu, ganhando, fase: x.fase || "", fim: x.dataHoraFimContagem || "", sit: x.situacaoParticipanteDisputa || "", quando: Date.now() });
        if (pos) { d.pos = pos; d.posQ = Date.now(); } else if (ganhando) { d.pos = 1; d.posQ = Date.now(); }
        if (d.posQ === Date.now() && ant && ant.posQ && ant.pos && d.pos !== ant.pos && d.pos > 1 && ant.pos > 1)
          aviso(c, d.pos > ant.pos ? `⬇ Você caiu para ${d.pos}º no item ${n}` : `⬆ Você subiu para ${d.pos}º no item ${n}`, `${titulo(c)} · melhor valor: ${brlx(melhor)} · o seu: ${brlx(meu)}`, d.pos > ant.pos);
        c.disputa[n] = d;
        // aparece nos itens: participo e posição
        const it = (c.itens || []).find((i) => String(i.n) === n);
        if (it) { it.participo = true; if (meu != null) it.meuLance = meu; }
        else (c.itens = c.itens || []).push({ n, descricao: "", participo: true, pos: null, meuLance: meu });
        if (pos) { if (it) it.pos = pos; } else if (!("posicao" in x)) calcPos(c, n);  // leitura da tela sem a tabela aberta: não inventa posição
        if (!c.meusItensManual) c.meusItens = Array.from(new Set((c.meusItens || []).concat(n)));
        if (ant && ant.ganhando && !ganhando) aviso(c, `⚠ Você perdeu o 1º lugar no item ${n}`, `${titulo(c)} · melhor valor agora: ${brlx(melhor)} · o seu: ${brlx(meu)}`, true);
        if (ant && !ant.ganhando && ganhando) aviso(c, `🥇 Você voltou para o 1º lugar no item ${n}!`, `${titulo(c)} · seu valor: ${brlx(meu)}`, false);
      }
    }
    if (m.tipo === "ranking" && Array.isArray(m.dados) && m.item) {
      // só a primeira página (os 10 melhores) já basta para saber a posição até o 10º
      const vals = m.dados.filter((x) => x && !x.excluido && x.valor).map((x) => x.valor.valorCalculado ?? x.valor.valorInformado).filter((v) => v != null);
      const n = String(m.item), pg = +m.pag || 0;
      c.rankingPag = c.rankingPag || {}; c.rankingPag[n] = c.rankingPag[n] || {};
      c.rankingPag[n][pg] = vals;
      (c.ranking = c.ranking || {})[n] = [].concat(...Object.values(c.rankingPag[n])).sort((a, b) => a - b);
      calcPos(c, String(m.item));
    }
    if (m.tipo === "mensagens" && Array.isArray(m.dados) && !c.info) {
      const k = (m.dados.find((x) => x && x.chaveCompra) || {}).chaveCompra;
      if (k) c.info = { modalidade: k.idModalidade, numero: k.numero, ano: k.ano, numeroUasg: k.numeroUasg || k.idUasgIdentificacao, nomeUasg: "" };
    }
    if (m.tipo === "mensagens" && Array.isArray(m.dados)) {
      const primeiraVez = !Object.keys(c.msgs).length;
      for (const x of m.dados) {
        const id = x.chaveMensagemNaOrigem || (x.dataHora + x.texto);
        if (c.msgs[id]) continue;
        const msg = { id, texto: x.texto || "", item: x.identificadorItem || "", quando: x.dataHora || "", remetente: String(x.tipoRemetente ?? ""), categoria: String(x.categoria ?? "") };
        msg.paraMim = praMim(msg.texto, config);
        msg.tipo = tipoMsg(msg);
        c.msgs[id] = msg;
        const doMeuItem = !(c.meusItens || []).length || !msg.item || (c.meusItens || []).includes(String(msg.item));
        const apita = msg.tipo === "mim" || doMeuItem && ( (msg.tipo === "geral" && config.avisarGerais !== false) || (msg.tipo === "sistema" && config.avisarSistema) || (msg.tipo === "desclass" && config.avisarDesclass !== false));
        if (!primeiraVez && apita) {
          c.novas = (c.novas || 0) + 1;
          chrome.notifications.create("siga-" + id.slice(0, 40), {
            type: "basic", iconUrl: "icone.png", priority: msg.paraMim ? 2 : 0, requireInteraction: msg.paraMim,
            title: (msg.paraMim ? "📣 Para você · " : msg.tipo === "desclass" ? "❌ Desclassificação · " : msg.tipo === "geral" ? "📢 Aviso do pregoeiro · " : "Mensagem do sistema · ") + titulo(c) + (msg.item ? " · Item " + msg.item : ""),
            message: (msg.tipo === "desclass" ? "Você pode ser chamada! " : "") + msg.texto.slice(0, 250),
          });
        }
      }
    }
    await chrome.storage.local.set({ compras });
    atualizarSelo();
    if (m.tipo === "disputa") {
      for (const x of (Array.isArray(m.dados) ? m.dados : [m.dados])) if (x && x.numero != null) await roboAvaliar(c, String(x.numero), x);
    }
    if (m.tipo === "ranking" && m.item) await roboAvaliar(c, String(m.item), {});  // a lista mudou: a colocação pode ter mudado
  }
}
// posição na fase de lances: quantos fornecedores têm valor menor que o meu (pela lista "melhores valores por fornecedor")
function calcPos(c, n) {
  const d = (c.disputa || {})[n];
  if (!d || d.meu == null) return;
  const antes = d.pos, antesFora = d.fora;
  if (d.ganhando) { d.pos = 1; d.fora = false; }
  else if (!(c.ranking || {})[n]) { d.pos = null; d.fora = false; }  // sem a lista ainda: só sabemos que não é o 1º
  else {
    const vals = ((c.ranking || {})[n] || []).slice();
    if (d.melhor != null && !vals.includes(d.melhor)) vals.push(d.melhor);
    const acima = vals.filter((v) => v < d.meu).length;
    const total = ((c.ranking || {})[n] || []).length;
    // se todos os valores que conhecemos estão abaixo do meu e a lista parece ter mais páginas, ainda não sei a posição exata
    if (acima >= total && total && total % 10 === 0) { d.pos = null; d.fora = true; d.foraDe = total; }
    else { d.pos = acima + 1; d.fora = false; }
  }
  const it = (c.itens || []).find((i) => String(i.n) === n);
  if (it) it.pos = d.pos;
  if (antes && d.pos && antes !== d.pos && d.pos > 1 && antes > 1)
    aviso(c, d.pos > antes ? `⬇ Você caiu para ${d.pos}º no item ${n}` : `⬆ Você subiu para ${d.pos}º no item ${n}`,
      `${titulo(c)} · melhor valor: ${brlx(d.melhor)} · o seu: ${brlx(d.meu)}`, d.pos > antes);
  if (antes && !antesFora && d.fora) aviso(c, `⬇ Você saiu dos ${d.foraDe || 10} melhores no item ${n}`, `${titulo(c)} · o seu: ${brlx(d.meu)}`, true);
}
function brlx(v) { return v == null ? "—" : "R$ " + Number(v).toLocaleString("pt-BR", { minimumFractionDigits: 2, maximumFractionDigits: 4 }); }
// avisos de posição não contam como "mensagem nova" (a bolinha vermelha é só para mensagens do pregoeiro)
function aviso(c, titulo, texto, importante, contar) {
  if (contar) c.novas = (c.novas || 0) + 1;
  chrome.notifications.create("siga-av-" + Date.now(), { type: "basic", iconUrl: "icone.png", priority: importante ? 2 : 0, requireInteraction: !!importante, title: titulo, message: texto });
}
async function marcarLidas(id) {
  const { compras } = await ler();
  if (id && compras[id]) compras[id].novas = 0;
  if (!id) Object.values(compras).forEach((c) => { c.novas = 0; });
  await chrome.storage.local.set({ compras });
  atualizarSelo();
}
// O site do NaMiraPregão pede os dados para mostrar na aba Mensagens
chrome.runtime.onMessageExternal.addListener((m, quem, responder) => {
  if (m && m.pedido === "dados") { ler().then(responder); return true; }
  if (m && m.pedido === "lidas") { marcarLidas(m.compra).then(() => responder(true)); return true; }
  if (m && m.pedido === "remover") { ler().then(({ compras }) => { delete compras[m.compra]; return chrome.storage.local.set({ compras }); }).then(() => { atualizarSelo(); responder(true); }); return true; }
  if (m && m.pedido === "meusItens") { ler().then(({ compras }) => { if (compras[m.compra]) compras[m.compra].meusItens = (m.itens || []).map(String); if (!m.auto) compras[m.compra].meusItensManual = true; return chrome.storage.local.set({ compras }); }).then(() => responder(true)); return true; }
  if (m && m.pedido === "config") { chrome.storage.local.set({ config: m.config }).then(() => responder(true)); return true; }
  if (m && m.pedido === "robo") { roboLer().then((r) => responder(Object.assign(r, { versao: chrome.runtime.getManifest().version }))); return true; }
  if (m && m.pedido === "roboSalvar") {
    roboLer().then(async ({ robo, roboEst }) => {
      const novo = Object.assign({}, robo, m.robo || {});
      // item ligado de novo: zera as travas dele (piso, limite, confirmações)
      for (const k of Object.keys(novo.cfg || {})) if (novo.cfg[k].ligado && !((robo.cfg || {})[k] || {}).ligado) roboEst[k] = { n: 0, rej: 0 };
      await chrome.storage.local.set({ robo: novo, roboEst });
      if (robo.pausado !== novo.pausado || robo.modo !== novo.modo) await roboAnota(novo.pausado ? "⏸ Robô pausado (Parar tudo)" : "▶ Robô " + (novo.modo === "auto" ? "no AUTOMÁTICO" : "no MANUAL"));
      responder(true);
    }); return true;
  }
  if (m && m.pedido === "roboLancar") { roboLancar(m.compra, String(m.item), Number(m.valor)).then(responder); return true; }
  if (m && m.pedido === "roboLimparLog") { chrome.storage.local.set({ roboLog: [] }).then(() => responder(true)); return true; }
});
// ===================== NaMiraRobô =====================
// Dá o lance usando a PRÓPRIA tela do Compras.gov.br (preenche "Novo lance" e clica "Enviar lance"), na sessão da pessoa.
// Travas: nunca abaixo do piso; só quando não está em 1º; intervalo mínimo entre lances; limite de lances por item;
// para tudo se aparecer captcha; desliga o item depois de 3 lances sem confirmação.
const ROBO0 = { cfg: {}, modo: "ensaio", pausado: false, intervalo: 20, fila: true };
async function roboLer() { const r = await chrome.storage.local.get({ robo: ROBO0, roboEst: {}, roboLog: [], leitura: null }); r.robo = Object.assign({}, ROBO0, r.robo); return r; }
async function roboAnota(txt, compra, item, tipo) {
  const { roboLog } = await chrome.storage.local.get({ roboLog: [] });
  roboLog.unshift({ q: Date.now(), txt, compra: compra || "", item: item || "", tipo: tipo || "info" });
  await chrome.storage.local.set({ roboLog: roboLog.slice(0, 150) });
}
const roboEspera = {};
// O 1º lugar já está abaixo do Stop: procura a melhor colocação que ainda cabe no Stop (2º, 3º...), pela lista
// "Melhores valores por fornecedor". Nunca devolve valor abaixo do Stop nem maior que o meu lance atual.
function roboFila(vals, meu, piso, passo, im) {
  if (!vals || !vals.length) return { semLista: true };
  const cent = (v) => Math.floor(v * 100 + 1e-6) / 100, dmin = (v) => im ? (im.pct ? v * im.v / 100 : im.v) : 0;
  for (const v of vals.slice().sort((a, b) => a - b)) {
    if (meu != null && v >= meu - 1e-9) break;  // daqui para baixo na lista, já estou na frente
    let nv = cent(v - Math.max(passo, dmin(v)));
    if (meu != null) nv = Math.min(nv, cent(meu - dmin(meu)));  // o intervalo mínimo vale também sobre o meu próprio lance
    while (nv >= piso - 1e-9 && vals.some((w) => Math.abs(w - nv) < 1e-6)) nv = Math.round(nv * 100 - 1) / 100;  // não empata com ninguém
    if (nv >= piso - 1e-9 && nv > 0) return { valor: nv, pos: 1 + vals.filter((w) => w <= nv + 1e-9).length };
  }
  return {};
}
async function roboAvaliar(c, n, x) {
  const key = c.id + "|" + n;
  const { robo, roboEst } = await roboLer();
  const cfg = robo.cfg[key];
  if (!cfg || !cfg.ligado || robo.pausado) return;
  const est = roboEst[key] || (roboEst[key] = { n: 0, rej: 0 });
  const salvar = () => chrome.storage.local.set({ roboEst });
  const d = (c.disputa || {})[n] || {}, agora = Date.now();
  const melhor = d.melhor, meu = d.meu;
  // esperando a confirmação do último lance
  if (est.pend) {
    if (meu != null && Math.abs(meu - est.pend.valor) < 1e-6) { await roboAnota(`✔ Lance aceito: ${brlx(meu)}`, c.id, n, "ok"); est.pend = null; est.rej = 0; }
    else if (agora - est.pend.ts > 12000) {
      est.rej = (est.rej || 0) + 1; await roboAnota(`⚠ Lance de ${brlx(est.pend.valor)} sem confirmação do Compras.gov.br`, c.id, n, "erro"); est.pend = null;
      if (est.rej >= 3) { cfg.ligado = false; await chrome.storage.local.set({ robo }); await roboAnota("⛔ Desliguei o robô neste item: 3 lances seguidos sem confirmação", c.id, n, "erro"); roboAvisar(c, n, "⛔ Robô desligado no item " + n, "3 lances seguidos sem confirmação. Confira a tela do Compras.gov.br."); }
    } else { await salvar(); return; }
  }
  if (x.podeEnviarLances === false || (d.fase && d.fase !== "LA") || d.ganhando || melhor == null) { await salvar(); return; }
  const passo = Number(cfg.passo) > 0 ? Number(cfg.passo) : 0.01, piso = Number(cfg.piso);
  // respeita o intervalo mínimo do Compras.gov.br (ex.: 1% abaixo do melhor valor) e baixa pelo menos o que a pessoa escolheu
  const im = (c.cab || {}).intMin, dmin = im ? (im.pct ? melhor * im.v / 100 : im.v) : 0;
  let novo = Math.floor((melhor - Math.max(passo, dmin)) * 100 + 1e-6) / 100, naFila = 0;  // em centavos, para baixo: fica sempre dentro do mínimo
  if (!(piso > 0)) { await salvar(); return; }
  if (novo < piso && robo.fila !== false) {
    const f = roboFila((c.ranking || {})[n], meu, piso, passo, im);
    if (!est.naFila) {
      est.naFila = true; est.filaFim = false;
      await roboAnota(`🛑 O 1º lugar está em ${brlx(melhor)} e cobrir ficaria abaixo do seu Stop (${brlx(piso)}). Não vou atrás dele: agora busco a melhor colocação que cabe no seu limite`, c.id, n, "piso");
      roboAvisar(c, n, "🛑 1º lugar abaixo do seu Stop · item " + n, `Melhor valor: ${brlx(melhor)} · seu Stop: ${brlx(piso)}. O robô vai buscar a melhor colocação dentro do seu limite.`);
    }
    if (f.semLista) {
      if (!est.semLista) { est.semLista = true; await roboAnota('⚠ Para buscar a colocação, abra no item a aba "Melhores valores por fornecedor" do Compras.gov.br', c.id, n, "piso"); }
      await salvar(); return;
    }
    est.semLista = false;
    if (!(f.valor > 0)) {
      if (!est.filaFim) { est.filaFim = true; await roboAnota(`✋ Parei${d.pos ? " em " + d.pos + "º" : ""}: subir mais ficaria abaixo do seu Stop (${brlx(piso)})`, c.id, n, "piso"); }
      await salvar(); return;
    }
    novo = f.valor; naFila = f.pos; est.filaFim = false;
  } else if (novo >= piso) est.naFila = false;
  if (novo < piso) {
    if (!est.noPiso) { est.noPiso = true; await roboAnota(`🛑 Parei: o próximo lance (${brlx(novo)}) ficaria abaixo do seu Stop (${brlx(piso)})`, c.id, n, "piso"); roboAvisar(c, n, "🛑 Robô chegou no seu Stop · item " + n, `Melhor valor: ${brlx(melhor)} · seu Stop: ${brlx(piso)}. Ele não vai abaixo disso.`); }
    await salvar(); return;
  }
  est.noPiso = false;
  if (meu != null && novo >= meu) { await salvar(); return; }
  if (est.n >= (Number(cfg.max) || 100)) { if (!est.noMax) { est.noMax = true; await roboAnota(`🛑 Parei: chegou no limite de ${Number(cfg.max) || 100} lances neste item`, c.id, n, "piso"); } await salvar(); return; }
  const falta = (Number(robo.intervalo) || 20) * 1000 - (agora - (est.ult || 0));
  if (falta > 0) {  // ainda no intervalo mínimo: tenta de novo quando acabar
    clearTimeout(roboEspera[key]); roboEspera[key] = setTimeout(() => roboDeNovo(c.id, n), falta + 400);
    await salvar(); return;
  }
  if (robo.modo !== "auto" && est.ultEnsaio === novo) { await salvar(); return; }  // no ensaio, preenche cada valor uma vez só
  if (c.aba == null) { await salvar(); return; }
  const enviar = robo.modo === "auto";
  est.ult = agora; if (enviar) { est.n = (est.n || 0) + 1; est.pend = { valor: novo, ts: agora }; } else est.ultEnsaio = novo;
  await salvar();
  let r = null;
  try { r = await chrome.tabs.sendMessage(c.aba, { robo: "lance", item: n, valor: novo, enviar }); } catch (e) { r = null; }
  if (!r || !r.ok) {
    if (enviar) { est.pend = null; est.n = Math.max(0, est.n - 1); await chrome.storage.local.set({ roboEst }); }
    const motivo = r && r.motivo ? r.motivo : "não achei a tela de lances aberta (a aba do Compras.gov.br foi fechada?)";
    await roboAnota(`⚠ Não consegui ${enviar ? "dar o lance" : "preencher"} de ${brlx(novo)}: ${motivo}`, c.id, n, "erro");
    if (r && r.captcha) { robo.pausado = true; await chrome.storage.local.set({ robo }); roboAvisar(c, n, "⛔ Robô pausado: o Compras.gov.br pediu captcha", "Resolva o captcha na tela e ligue o robô de novo."); }
    return;
  }
  await roboAnota(enviar ? `➤ Lance enviado: ${brlx(novo)} (${naFila ? `buscando o ${naFila}º lugar` : `melhor era ${brlx(melhor)}`})${r.aviso ? " · a tela disse: " + r.aviso : ""}` : `✎ Manual: preenchi ${brlx(novo)} no campo do Compras.gov.br. Para enviar, clique em Enviar no MiraRobô.`, c.id, n, enviar ? "lance" : "ensaio");
}
// Modo manual: a pessoa clicou em "Enviar" no MiraRobô. Mesmas travas: nunca abaixo do piso, só com a tela de lances aberta.
async function roboLancar(compra, n, valor) {
  const { compras } = await ler(); const c = compras[compra];
  if (!c) return { ok: false, motivo: "não achei esta disputa na extensão" };
  if (c.aba == null) return { ok: false, motivo: "a sala de disputa do Compras.gov.br não está aberta neste Chrome" };
  if (!(valor > 0)) return { ok: false, motivo: "valor inválido" };
  const key = c.id + "|" + n, { robo, roboEst } = await roboLer(), cfg = robo.cfg[key] || {};
  if (Number(cfg.piso) > 0 && valor < Number(cfg.piso)) return { ok: false, motivo: `o valor ${brlx(valor)} está abaixo do seu Stop (${brlx(Number(cfg.piso))})` };
  let r = null;
  try { r = await chrome.tabs.sendMessage(c.aba, { robo: "lance", item: n, valor, enviar: true }); } catch (e) { r = null; }
  if (!r || !r.ok) {
    const motivo = r && r.motivo ? r.motivo : "não achei a tela de lances aberta (a aba do Compras.gov.br foi fechada?)";
    await roboAnota(`⚠ Não consegui dar o lance de ${brlx(valor)}: ${motivo}`, c.id, n, "erro");
    return { ok: false, motivo };
  }
  const est = roboEst[key] || (roboEst[key] = { n: 0, rej: 0 });
  est.ult = Date.now(); est.pend = { valor, ts: Date.now() };
  await chrome.storage.local.set({ roboEst });
  await roboAnota(`➤ Lance enviado por você: ${brlx(valor)}${r.confirmou ? " (confirmei a janela do Compras.gov.br)" : ""}${r.aviso ? " · a tela disse: " + r.aviso : ""}`, c.id, n, "lance");
  return { ok: true };
}
async function roboDeNovo(compra, n) {
  const { compras } = await ler(); const c = compras[compra];
  if (c) fila = fila.then(() => roboAvaliar(c, n, {})).catch(() => {});
}
function roboAvisar(c, n, tit, texto) {
  chrome.notifications.create("siga-robo-" + Date.now(), { type: "basic", iconUrl: "icone.png", priority: 2, requireInteraction: true, title: tit, message: texto + " · " + titulo(c) });
}
// Avisos da CEO (créditos de um assinante acabaram, recarga paga, saldo baixo): o site só responde para a conta da CEO
const SITE = "https://namirapregao.com.br";
async function avisosCeo() {
  try {
    const r = await fetch(SITE + "/api/avisos-ceo", { credentials: "include", cache: "no-store" });
    if (!r.ok) return;
    const avisos = (await r.json()).avisos || [];
    if (!avisos.length) return;
    const { ceoVistos } = await chrome.storage.local.get({ ceoVistos: [] });
    const novos = avisos.filter((a) => a.id && !ceoVistos.includes(a.id));
    novos.forEach((a, i) => chrome.notifications.create("ceo-" + Date.now() + "-" + i, { type: "basic", iconUrl: "icone.png", priority: 2, requireInteraction: true, title: a.titulo, message: a.texto }));
    if (novos.length) await chrome.storage.local.set({ ceoVistos: ceoVistos.concat(novos.map((a) => a.id)).slice(-300) });
  } catch (e) {}
}
chrome.alarms.get("ceo-avisos", (a) => { if (!a) chrome.alarms.create("ceo-avisos", { delayInMinutes: 1, periodInMinutes: 5 }); });
chrome.alarms.onAlarm.addListener((a) => { if (a.name === "ceo-avisos") avisosCeo(); });
chrome.notifications.onClicked.addListener((id) => chrome.tabs.create({ url: String(id).startsWith("ceo-") ? SITE + "/admin" : SIGA }));
chrome.runtime.onInstalled.addListener(atualizarSelo);

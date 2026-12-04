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
  if (/desclassific|inabilit|recusad|nao aceit|rejeitad|nao atende/.test(semAc(msg.texto))) return "desclass";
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
  if (!m.compra) return;
  fila = fila.then(() => processar(m)).catch(() => {});  // um de cada vez, para não perder dados
});
async function processar(m) {
  {
    const { compras, config } = await ler();
    const c = compras[m.compra] || (compras[m.compra] = { id: m.compra, msgs: {}, novas: 0, criada: Date.now() });
    c.pagina = m.pagina; c.visto = Date.now();
    if (m.tipo === "compra") c.info = m.dados;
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
        if (pos) d.pos = pos;
        c.disputa[n] = d;
        // aparece nos itens: participo e posição
        const it = (c.itens || []).find((i) => String(i.n) === n);
        if (it) { it.participo = true; if (meu != null) it.meuLance = meu; }
        else (c.itens = c.itens || []).push({ n, descricao: "", participo: true, pos: null, meuLance: meu });
        if (!pos) calcPos(c, n); else if (it) it.pos = pos;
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
});
chrome.notifications.onClicked.addListener(() => chrome.tabs.create({ url: SIGA }));
chrome.runtime.onInstalled.addListener(atualizarSelo);

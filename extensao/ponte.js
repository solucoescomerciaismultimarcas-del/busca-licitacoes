// Leva o que a página recebeu para a extensão. Se a extensão foi trocada/atualizada, pede para recarregar a página.
let avisado = false, ultCompra = "";
window.addEventListener("message", (e) => {
  if (e.source !== window || !e.data || !e.data.__sigaMsg) return;
  const d = e.data;
  if (d.compra && /disputa|itens/.test(d.tipo)) ultCompra = d.compra;
  const msg = d.tipo === "diag"
    ? { tipo: "diag", url: d.url, amostra: d.amostra, pagina: location.href.replace(/([?&](captcha|token)=)[^&]*/gi, "$1…") }
    : { tipo: d.tipo, compra: d.compra, item: d.item || "", pag: d.pagina || 0, dados: d.dados, pagina: location.href };
  try {
    if (!chrome.runtime || !chrome.runtime.id) throw new Error("sem extensão");
    chrome.runtime.sendMessage(msg).catch(() => {});
  } catch (err) {
    if (!avisado && window.top === window) {
      avisado = true;
      console.warn("NaMiraPregão: a extensão foi atualizada. Recarregue esta página (F5) para voltar a acompanhar as mensagens.");
    }
  }
});
// Cabeçalho da disputa (modalidade e número, UASG e órgão, período de lances): lê o texto que a própria tela mostra
(function () {
  let enviado = "";
  setInterval(() => {
    try {
      if (!document.body || !chrome.runtime || !chrome.runtime.id) return;
      let compra = ultCompra;
      try { const q = new URLSearchParams(location.search).get("compra"); if (q && /^\d{10,20}$/.test(q)) compra = q; } catch (e) {}
      const linhas = (document.body.innerText || "").split("\n").map((t) => t.replace(/\s+/g, " ").trim()).filter(Boolean);
      const per = linhas.find((t) => /^per[ií]odo para envio de lances/i.test(t));
      if (!per) return;
      const tit = linhas.find((t) => t.length < 120 && /^(preg[aã]o|dispensa|concorr[eê]ncia|leil[aã]o|concurso|inexigibilidade|compra)\b.*\bn\s*[º°o.]?\s*\d+\s*\/\s*\d{4}/i.test(t)) || "";
      const uasg = linhas.find((t) => t.length < 200 && /^uasg\s+\d+/i.test(t)) || "";
      const dados = { titulo: tit, uasg, periodo: per.replace(/^per[ií]odo para envio de lances\s*:?\s*/i, "") };
      // descrição de cada item, como aparece na disputa: "9 COLHER MESA" (número e nome em maiúsculas)
      // intervalo mínimo exigido entre lances: "1,00%" ou "R$ 0,10"
      const im = linhas.map((t) => t.match(/intervalo m[ií]nimo entre lances\s*:?\s*(R\$\s*)?([\d.,]+)\s*(%?)/i)).find(Boolean);
      if (im) { const v = Number(im[2].replace(/\./g, "").replace(",", ".")); if (v > 0) dados.intMin = { pct: im[3] === "%" || !im[1], v }; }
      dados.itens = {};
      linhas.forEach((t) => { const m = t.match(/^(\d{1,4})\s+([A-ZÀ-Ý0-9][^a-z]{2,90})$/); if (m && /[A-ZÀ-Ý]{3}/.test(m[2])) dados.itens[m[1]] = m[2]; });
      if (!dados.uasg && !compra) return;
      // número da compra pelo cabeçalho (UASG + modalidade + número/ano), quando a tela não disse
      if (!compra) {
        const ua = (uasg.match(/uasg\s+(\d{6})/i) || [])[1], nu = tit.match(/(\d+)\s*\/\s*(\d{4})/), md = /^preg/i.test(tit) ? "05" : /^dispensa/i.test(tit) ? "06" : "";
        if (ua && nu && md) compra = ua + md + String(+nu[1]).padStart(5, "0") + nu[2];
      }
      if (compra) ultCompra = compra;
      const k = compra + JSON.stringify(dados);
      if (k === enviado) return;
      enviado = k;
      chrome.runtime.sendMessage({ tipo: "cabec", compra, dados, pagina: location.href }).catch(() => {});
    } catch (e) {}
  }, 2000);
})();
// Valores de cada item na sala de disputa (melhor valor, meu valor, fase), lidos da TELA, sem mexer na página
(function () {
  let enviado = "", ultLeit = "", ultLeitQ = 0;
  function leitura(txt) {  // diagnóstico: o que a extensão leu da tela (aparece no MiraRobô)
    if (txt === ultLeit && Date.now() - ultLeitQ < 15000) return;
    ultLeit = txt; ultLeitQ = Date.now();
    try { chrome.runtime.sendMessage({ tipo: "leitura", txt, pagina: location.href }).catch(() => {}); } catch (e) {}
  }
  const vBR = (t) => Number(String(t).replace(/\./g, "").replace(",", "."));
  const vis = (el) => !!(el && el.getClientRects().length);
  function compraDaTela(txt) {
    try { const q = new URLSearchParams(location.search).get("compra"); if (q && /^\d{10,20}$/.test(q)) return q; } catch (e) {}
    const ua = (txt.match(/UASG\s*:?\s*(\d{6})/i) || [])[1], nu = txt.match(/N\s*[º°o.]\s*(\d+)\s*\/\s*(\d{4})/i);
    const md = (txt.match(/\b(dispensa|preg[aã]o)\b/i) || [])[1];
    if (ua && nu && md) return ua + (/^dispensa/i.test(md) ? "06" : "05") + String(+nu[1]).padStart(5, "0") + nu[2];
    return ultCompra;
  }
  setInterval(() => {
    try {
      if (!document.body || !chrome.runtime || !chrome.runtime.id) return;
      // rótulos "Melhor valor": só o elemento mais de dentro de cada um
      let rot = Array.from(document.querySelectorAll("body *")).filter((e) => /^\s*melhor valor/i.test(e.textContent || "") && (e.textContent || "").trim().length < 40 && vis(e));
      rot = rot.filter((e) => !rot.some((o) => o !== e && e.contains(o)));
      if (!rot.length) { if (/disputa/i.test(location.href)) leitura("não achei \"Melhor valor\" nesta tela (" + location.pathname.split("/").slice(-2).join("/") + ")"); return; }
      const reNum = /(?:^|\n)\s*(?:item\s*:?\s*)?(\d{1,4})\s*(?:\n\s*)?[A-ZÀ-Ý][A-ZÀ-Ý0-9 ,.\/-]{2,}/;
      // números de item na página toda ("9 COLHER MESA"): se só houver um, é ele
      const numsPag = new Set(((document.body.innerText || "").match(/(?:^|\n)\s*\d{1,4}\s+[A-ZÀ-Ý][A-ZÀ-Ý0-9 ,.\/-]{2,}(?=\n|$)/g) || []).map((t) => t.trim().split(/\s+/)[0]));
      const disp = [], vistos = new Set(), motivosPos = [];
      for (const r of rot) {
        // bloco dos valores: rótulos e valores podem estar em colunas separadas ("Melhor valor  Meu valor  R$ 2,82  R$ 3,32")
        let bloco = r.parentElement;
        for (let i = 0; i < 6 && bloco; i++, bloco = bloco.parentElement) { const t = bloco.innerText || ""; if ((t.match(/R\$\s*[\d.,]+/g) || []).length >= ((/meu valor/i.test(t) ? 2 : 1))) break; }
        if (!bloco) continue;
        const tb = (bloco.innerText || "").replace(/\s+/g, " ");
        const rots = (tb.match(/melhor valor|meu valor/gi) || []).map((x) => x.toLowerCase()), vals = (tb.match(/R\$\s*[\d.,]+/g) || []).map((x) => vBR(x.replace(/R\$\s*/, "")));
        const iMel = rots.indexOf("melhor valor"), iMeu = rots.indexOf("meu valor");
        const melhor = vals[iMel], meu = iMeu >= 0 ? vals[iMeu] : null;
        if (!(melhor > 0)) continue;
        // número do item: sobe a partir do bloco até achar "9 COLHER MESA", sem englobar outro item
        let n = null, card = bloco, txtCard = "";
        for (let i = 0; i < 25 && card; i++, card = card.parentElement) {
          const t = card.innerText || "";
          if ((t.match(/melhor valor\s*\(?unit/gi) || []).length > 1) break;
          txtCard = t; const m = t.match(reNum); if (m) { n = m[1]; break; }
        }
        if (!n && rot.length === 1 && numsPag.size === 1) n = Array.from(numsPag)[0];
        if (!n || vistos.has(n)) continue;
        vistos.add(n);
        const tc = txtCard.replace(/\s+/g, " ");
        // posição: pela tabela "Melhores valores por fornecedor" (quando essa aba está aberta no item)
        let posicao = null, porque = "";
        if (meu > 0) {
          let area = card || bloco;
          if (rot.length === 1) area = document.body;  // um item só na tela: procura na página toda
          else for (let i = 0; i < 8 && area && area.parentElement; i++) {
            const p = area.parentElement; if (((p.innerText || "").match(/melhor valor\s*\(?unit/gi) || []).length > 1) break; area = p;
          }
          const abas = Array.from(area.querySelectorAll("*")).filter((e) => /^\s*melhores valores por fornecedor\s*$/i.test(e.textContent || "") && vis(e));
          const ativa = (e) => { for (let x = e, i = 0; x && i < 5; x = x.parentElement, i++) { if (x.getAttribute("aria-selected") === "true" || x.getAttribute("aria-current") === "true" || x.getAttribute("aria-pressed") === "true" || /(^|[\s_-])(active|is-active|selected|ativo|ativa|current)([\s_-]|$)/i.test(String(x.className && x.className.baseVal !== undefined ? x.className.baseVal : x.className || ""))) return true; } return false; };
          const tabs = Array.from(area.querySelectorAll("table, [role='table'], [role='grid']")).filter(vis);
          if (!abas.length) porque = "posição: não achei a aba \"Melhores valores por fornecedor\"";
          else if (!abas.some(ativa)) porque = "posição: a aba \"Melhores valores por fornecedor\" não parece aberta (" + String(abas[0].className || abas[0].tagName).slice(0, 40) + " / " + String((abas[0].parentElement || {}).className || "").slice(0, 40) + ")";
          else if (!tabs.length) porque = "posição: aba aberta, mas não achei a tabela";
          else {
            const tab = tabs.find((t) => /valor do lance/i.test(t.innerText || "")) || tabs[0];
            const linhas = Array.from(tab.querySelectorAll("tbody tr, [role='row']")).filter((tr) => !/data\/hora/i.test(tr.innerText || ""));
            const vals = linhas.map((tr) => ((tr.innerText || "").match(/R\$\s*([\d.,]+)/) || [])[1]).filter(Boolean).map(vBR);
            if (vals.length) posicao = 1 + vals.filter((v) => v < meu - 1e-6).length;
            else porque = "posição: tabela sem valores (" + linhas.length + " linhas)";
          }
        }
        if (porque) motivosPos.push("item " + n + ": " + porque);
        disp.push({ numero: +n, posicao, melhorValorGeral: { valorCalculado: melhor }, melhorValorFornecedor: meu > 0 ? { valorCalculado: meu } : null,
          fase: /lances abert/i.test(tc) || /lances abert/i.test(document.body.innerText || "") && rot.length === 1 ? "LA" : /encerrad|fechad/i.test(tc) ? "E" : "" });
      }
      if (!disp.length) { leitura("achei " + rot.length + " \"Melhor valor\", mas não consegui ler o item. Trecho: " + ((rot[0].parentElement && rot[0].parentElement.parentElement || rot[0]).innerText || "").replace(/\s+/g, " ").slice(0, 160) + " · números na página: " + Array.from(numsPag).join(",")); return; }
      const compra = compraDaTela(document.body.innerText || "");
      leitura((compra ? "compra " + compra : "SEM o número da compra") + " · " + disp.map((x) => "item " + x.numero + ": melhor " + x.melhorValorGeral.valorCalculado + ", meu " + (x.melhorValorFornecedor ? x.melhorValorFornecedor.valorCalculado : "—") + (x.posicao ? ", " + x.posicao + "º" : "") + (x.fase ? " (" + x.fase + ")" : "")).join(" · ") + (motivosPos.length ? " · " + motivosPos.join(" · ") : "") + (msgSt ? " · " + msgSt : ""));
      if (!compra) return;
      ultCompra = compra;
      const k = compra + JSON.stringify(disp);
      if (k === enviado) return;
      enviado = k;
      chrome.runtime.sendMessage({ tipo: "disputa", compra, dados: disp, pagina: location.href }).catch(() => {});
    } catch (e) {}
  }, 1500);
  // Mensagens do pregoeiro e do sistema na sala de disputa: a extensão LÊ o quadro "Mensagens" que está aberto na tela
  // (o Compras.gov.br só entrega as mensagens com o captcha da própria página, que a extensão não toca). Só leitura.
  let msgSt = "", msgEnv = "";
  const msgCab = /^Mensagem d[oae]s?\s+(.+)$/i;
  setInterval(() => {
    try {
      if (window.top !== window || !/disputa/i.test(location.href) || !chrome.runtime || !chrome.runtime.id || !document.body) return;
      const compra = compraDaTela(document.body.innerText || "");
      if (!compra) return;
      // cartões de mensagem: 1ª linha "Mensagem do Sistema/Pregoeiro...", depois o texto, e por último a hora (08:00)
      const cart = [];
      for (const el of document.querySelectorAll("div,li,article,section,p-card")) {
        if (!vis(el)) continue;
        const ls = String(el.innerText || "").split("\n").map((x) => x.trim()).filter(Boolean);
        if (ls.length < 3 || ls.length > 60 || !msgCab.test(ls[0]) || !/^\d{1,2}:\d{2}$/.test(ls[ls.length - 1])) continue;
        if (ls.slice(1).some((x) => msgCab.test(x))) continue;  // tem mais de um cartão dentro: é a lista, não o cartão
        cart.push({ el, ls });
      }
      const unicos = cart.filter((a) => !cart.some((b) => b !== a && a.el.contains(b.el)));  // fica só o cartão mais de dentro
      if (!unicos.length) { msgSt = /Visualize aqui as mensagens/i.test(document.body.innerText) ? "mensagens: quadro aberto, nenhuma mensagem" : "mensagens: abra o quadro Mensagens na tela da disputa"; return; }
      const hoje = new Date(), dia = hoje.getFullYear() + "-" + String(hoje.getMonth() + 1).padStart(2, "0") + "-" + String(hoje.getDate()).padStart(2, "0");
      const lista = unicos.map(({ ls }) => {
        const quem = ls[0].replace(msgCab, "$1"), hora = ls[ls.length - 1].padStart(5, "0"), texto = ls.slice(1, -1).join(" ");
        const it = (ls[0] + " " + texto.slice(0, 40)).match(/\bitem\s+(\d{1,4})\b/i);
        const tipoRemetente = /sistema/i.test(quem) ? 0 : /fornecedor/i.test(quem) ? 2 : 1;
        return { texto, dataHora: dia + "T" + hora + ":00", tipoRemetente, identificadorItem: it ? it[1] : "", chaveMensagemNaOrigem: "tela-" + dia + hora + texto.slice(0, 80) };
      });
      msgSt = "mensagens: " + lista.length + " lidas na tela às " + new Date().toLocaleTimeString("pt-BR").slice(0, 5);
      const k = compra + JSON.stringify(lista);
      if (k === msgEnv) return;
      msgEnv = k;
      chrome.runtime.sendMessage({ tipo: "mensagens", compra, dados: lista, pagina: location.href }).catch(() => {});
    } catch (e) { msgSt = "mensagens: " + String(e && e.message || e).slice(0, 60); }
  }, 4000);
})();
// ===================== NaMiraRobô: preenche (e, no automático, envia) o lance na própria tela =====================
(function () {
  const visivel = (el) => !!(el && el.getClientRects().length && getComputedStyle(el).visibility !== "hidden");
  const numBR = (t) => { const s = String(t || "").replace(/[^\d,.-]/g, ""); const v = s.includes(",") ? s.replace(/\./g, "").replace(",", ".") : s; return v === "" ? NaN : Number(v); };
  const fmt = (v) => Number(v).toLocaleString("pt-BR", { minimumFractionDigits: 2, maximumFractionDigits: 4, useGrouping: false });
  function botoes() {
    return Array.from(document.querySelectorAll("button, a, span, div, input[type=button], input[type=submit]"))
      .filter((el) => { const t = (el.value || el.textContent || "").trim(); return t.length < 30 && /^enviar\s+lance$/i.test(t) && visivel(el); })
      .filter((el) => !el.closest('h1, h2, h3, h4, h5, h6, nav, ol, [class*="breadcrumb" i], [class*="titulo" i], [class*="title" i], header'))  // o título da página ("Enviar lance") não é botão
      .filter((el, i, arr) => !arr.some((o) => o !== el && el.contains(o)));  // fica com o elemento mais de dentro
  }
  function campoDe(caixa) {
    const cs = Array.from(caixa.querySelectorAll("input")).filter((x) => visivel(x) && !x.disabled && !x.readOnly && !/^(hidden|checkbox|radio|button|submit)$/i.test(x.type));
    const nome = (x) => [x.id, x.name, x.placeholder, x.getAttribute("formcontrolname"), x.getAttribute("aria-label")].join(" ");
    return cs.find((x) => /lance|valor/i.test(nome(x))) || (cs.length === 1 ? cs[0] : null);
  }
  function acharTela(item) {
    const bts = botoes();
    if (!bts.length) return { motivo: "a tela não mostra o botão \"Enviar lance\" agora" };
    const caixas = bts.map((bt) => { let c = bt; for (let i = 0; i < 8 && c.parentElement; i++) { c = c.parentElement; const f = campoDe(c); if (f) return { bt, campo: f, caixa: c }; } return null; }).filter(Boolean);
    if (!caixas.length) return { motivo: "achei o botão mas não o campo \"Novo lance\"" };
    // o mesmo campo achado por mais de um "Enviar lance": fica com o que está mais perto dele
    const porCampo = new Map(); caixas.forEach((x) => { const o = porCampo.get(x.campo); if (!o || o.caixa.contains(x.caixa)) porCampo.set(x.campo, x); });
    const unicas = Array.from(porCampo.values());
    // escolhe a caixa do item certo (mesmo quando só há uma: nunca preenche o lance no item errado)
    // o número do item aparece como "Item 9" ou no começo de uma linha: "9  COLHER MESA"
    const re = new RegExp("\\bitem\\s*:?\\s*0*" + item + "\\b|(^|\\n)\\s*0*" + item + "\\s+[A-Za-zÀ-ÿ]", "i");
    for (const x of unicas) {
      let c = x.caixa;
      for (let i = 0; i < 10 && c; i++, c = c.parentElement) {
        if (unicas.filter((o) => c.contains(o.bt)).length > 1) break;  // já engloba outro item: parou de ser só deste
        if (re.test(c.innerText || "")) return x;
      }
    }
    return { motivo: unicas.length === 1 ? "a caixa de lance na tela não é do item " + item : "há vários itens na tela e não consegui saber qual é o item " + item };
  }
  function preencher(campo, valor) {
    const certo = () => Math.abs(numBR(campo.value) - valor) <= 0.00005;
    const digitar = (t) => { campo.focus(); campo.select && campo.select(); try { document.execCommand("selectAll", false); document.execCommand("insertText", false, t); } catch (e) {} };
    // tenta como uma pessoa digitaria: "4,9998"; se o campo tem máscara de moeda, só os números (4 casas, depois 2 casas)
    for (const t of [fmt(valor), String(Math.round(valor * 10000)), String(Math.round(valor * 100))]) { digitar(t); if (certo()) break; }
    if (!certo()) {  // último recurso: coloca direto e avisa a página
      const set = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set; set.call(campo, fmt(valor));
      campo.dispatchEvent(new Event("input", { bubbles: true })); campo.dispatchEvent(new Event("change", { bubbles: true }));
    }
    campo.dispatchEvent(new Event("blur", { bubbles: true }));
    return certo();
  }
  function marcar(campo, texto) {
    campo.style.outline = "3px solid #e6b032"; campo.style.outlineOffset = "2px";
    let et = document.getElementById("namira-robo-et");
    if (!et) { et = document.createElement("div"); et.id = "namira-robo-et"; et.style.cssText = "position:fixed;z-index:2147483647;background:#0d1422;color:#fff;font:600 13px system-ui;padding:6px 10px;border-radius:8px;border:2px solid #e6b032;box-shadow:0 4px 14px rgba(0,0,0,.3);pointer-events:none"; document.body.appendChild(et); }
    const r = campo.getBoundingClientRect(); et.style.left = Math.max(4, r.left) + "px"; et.style.top = Math.max(4, r.top - 38) + "px"; et.textContent = texto;
    clearTimeout(marcar.t); marcar.t = setTimeout(() => { et.remove(); campo.style.outline = ""; }, 8000);
  }
  // clica como uma pessoa: sai do campo (a página confirma o valor ao sair) e aperta o botão de verdade, não o texto dentro dele
  function clicar(campo, bt) {
    try { campo.blur(); } catch (e) {}
    const el = bt.closest('button, a, [role="button"], input[type="button"], input[type="submit"]') || bt;
    const r = el.getBoundingClientRect(), o = { bubbles: true, cancelable: true, composed: true, view: window, clientX: r.left + r.width / 2, clientY: r.top + r.height / 2, button: 0 };
    try { el.focus(); } catch (e) {}
    for (const tipo of ["pointerdown", "mousedown", "pointerup", "mouseup"]) {
      try { el.dispatchEvent(tipo.startsWith("pointer") ? new PointerEvent(tipo, Object.assign({ pointerType: "mouse", isPrimary: true }, o)) : new MouseEvent(tipo, o)); } catch (e) {}
    }
    el.click();
  }
  // janela (modal) aberta que fala de lance/valor, com botão Sim / Confirmar / OK
  function janelas() {
    return Array.from(document.querySelectorAll('[role="dialog"], [role="alertdialog"], .modal.show, .modal.in, mat-dialog-container, .p-dialog, .br-modal, .cdk-overlay-pane, .swal2-popup, ngb-modal-window'))
      .filter((j) => visivel(j) && /lance|valor/i.test(j.innerText || ""));
  }
  function botaoConfirmar() {
    for (const j of janelas()) {
      const b = Array.from(j.querySelectorAll('button, a, [role="button"], input[type="button"], input[type="submit"]'))
        .find((x) => visivel(x) && !x.disabled && /^(sim|confirmar|confirmo|ok|enviar|enviar lance|confirmar lance)$/i.test((x.value || x.textContent || "").trim()));
      if (b) return b;
    }
    return null;
  }
  // mensagem que a tela mostrou depois do clique (erro ou sucesso), para aparecer em "O que o robô fez"
  function avisoTela() {
    const el = Array.from(document.querySelectorAll('[role="alert"], .br-message, .alert, .toast, .p-toast-message, .mat-snack-bar-container, .swal2-popup, .br-modal, [role="dialog"]')).find((x) => visivel(x) && (x.innerText || "").trim());
    return el ? el.innerText.replace(/\s+/g, " ").trim().slice(0, 200) : "";
  }
  const captcha = () => Array.from(document.querySelectorAll('iframe[src*="hcaptcha"], iframe[src*="recaptcha"], iframe[title*="captcha" i]')).some((f) => visivel(f) && f.getBoundingClientRect().height > 60);
  try {
    chrome.runtime.onMessage.addListener((m, quem, responder) => {
      if (!m || m.robo !== "lance") return;
      const t = acharTela(m.item);
      if (!t.campo) {  // outro quadro pode ter a tela: a página principal só responde "não achei" depois de dar tempo a ele
        if (window.top !== window) return;
        setTimeout(() => responder({ ok: false, motivo: t.motivo }), 3000); return true;
      }
      if (captcha()) { responder({ ok: false, captcha: true, motivo: "o Compras.gov.br está pedindo captcha" }); return true; }
      if (!preencher(t.campo, m.valor)) { responder({ ok: false, motivo: "o campo \"Novo lance\" não aceitou o valor (ficou " + t.campo.value + ")" }); return true; }
      if (!m.enviar) { marcar(t.campo, "🤖 NaMiraRobô · próximo lance: R$ " + fmt(m.valor) + " · envie pelo MiraRobô"); responder({ ok: true }); return true; }
      marcar(t.campo, "🤖 NaMiraRobô · enviando R$ " + fmt(m.valor));
      clicar(t.campo, t.bt);
      // se o Compras.gov.br abrir uma janela de confirmação do lance, confirma (a pessoa já decidiu: clicou Enviar ou ligou o automático)
      let tent = 0;
      const conf = setInterval(() => {
        tent++;
        const b = botaoConfirmar();
        if (b) { clearInterval(conf); clicar(b, b); }
        if (b || tent >= 12) { clearInterval(conf); setTimeout(() => responder(captcha() ? { ok: false, captcha: true, motivo: "o Compras.gov.br pediu captcha depois do clique" } : { ok: true, confirmou: !!b, aviso: avisoTela() }), 1200); }
      }, 250);
      return true;
    });
  } catch (e) {}
})();
// ===================== "Minhas participações" no Compras.gov.br: as disputas em que você participa entram sozinhas nas Mensagens =====================
(function () {
  if (window.top !== window) return;
  let ult = "";
  setInterval(() => {
    try {
      if (!chrome.runtime || !chrome.runtime.id || !document.body || /disputa/i.test(location.href)) return;
      // só com a aba "Minhas participações" selecionada (em "Todas as compras" estão as de todo mundo)
      const aba = Array.from(document.querySelectorAll("[role=tab],a,button,li")).find((el) => /^\s*Minhas participa[çc][õo]es\s*$/i.test(el.innerText || "") && el.getClientRects().length);
      if (!aba) return;
      let ativa = false;
      for (let el = aba, k = 0; el && k < 4 && !ativa; el = el.parentElement, k++)
        ativa = el.getAttribute("aria-selected") === "true" || /(^|[\s-])(active|selected|ativo|p-highlight|p-tab-active)(\s|$)/i.test(String(el.className || ""));
      if (!ativa) return;
      const t = document.body.innerText || "", lista = [];
      // cada compra da lista: "DISPENSA ELETRÔNICA N° 115/2027  ME/EPP" e, nas linhas seguintes, "200604 - ÓRGÃO" e a situação ("COMPRA ENCERRADA")
      const re = /(PREG[ÃA]O ELETR[ÔO]NICO|DISPENSA ELETR[ÔO]NICA)\s*N[º°o.]*\s*(\d{1,5})\s*\/\s*(\d{4})/gi, achados = [];
      let m;
      while ((m = re.exec(t))) achados.push(m);
      achados.forEach((m, k) => {
        const bloco = t.slice(m.index, k + 1 < achados.length ? achados[k + 1].index : m.index + 600), u = bloco.match(/\n\s*(\d{6})\s*-\s*([^\n]+)/);
        if (!u) return;
        const mod = /preg/i.test(m[1]) ? 5 : 6;
        lista.push({ compra: u[1] + String(mod).padStart(2, "0") + m[2].padStart(5, "0") + m[3], modalidade: mod, numero: +m[2], ano: +m[3], numeroUasg: u[1], nomeUasg: u[2].trim(),
          encerrada: /compra encerrada|encerrad[ao]|finalizad[ao]|homologad[ao]|revogad[ao]|anulad[ao]|desert[ao]|fracassad[ao]/i.test(bloco) });
      });
      const k = JSON.stringify(lista);
      if (!lista.length || k === ult) return;
      ult = k;
      chrome.runtime.sendMessage({ tipo: "participacoes", dados: lista }).catch(() => {});
    } catch (e) {}
  }, 3000);
})();

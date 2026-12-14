// Roda dentro da página do Compras.gov.br e só LÊ o que a própria página recebe (mensagens, itens e dados da compra).
(function () {
  // Na sala de disputa (onde se dá o lance) a extensão NÃO mexe em nada da página: lá ela só lê a tela (ponte.js).
  // Mexer nas conexões da página nessa tela atrapalhava o envio do lance.
  try { let u = location.href; try { u = window.top.location.href; } catch (e) {} if (/disputa/i.test(u)) return; } catch (e) {}
  const RE = [
    [/\/comprasnet-disputa\/api\/v\d+\/compras\/(\d{10,20})\/itens\/(\d+)\/lances\/por-participante/, "ranking"],  // melhor valor de cada fornecedor, em ordem
    [/\/comprasnet-disputa\/api\/v\d+\/compras\/(\d{10,20})\/itens\/(\d+)\/lances(?:\?|$)/, "lances"],  // todos os lances (não usado)
    [/\/comprasnet-disputa\/api\/v\d+\/compras\/(\d{10,20})\/itens/, "disputa"],  // fase de lances: melhor valor x meu valor
    [/\/comprasnet-mensagem\/api\/v\d+\/(?:[a-z-]+\/)*chat\/(\d{10,20})/, "mensagens"],
    [/\/api\/(?:public\/|[a-z-]+\/)*v\d+\/(?:[a-z-]+\/)*compras\/(\d{10,20})\/itens/, "itens"],
    [/\/api\/(?:public\/|[a-z-]+\/)*v\d+\/(?:[a-z-]+\/)*compras\/(\d{10,20})(?:\?|$)/, "compra"],
  ];
  const IGNORAR = /\.(js|css|png|jpe?g|gif|svg|woff2?|ttf|ico)(\?|$)|googletag|google-analytics|hcaptcha|\/enums|captcha\/configuracao/i;
  function avisar(url, texto) {
    url = String(url || "");
    // modo diagnóstico: anota os endereços que a página usa (sem o captcha/token), para descobrir a área logada
    if (!IGNORAR.test(url)) { try { window.postMessage({ __sigaMsg: true, tipo: "diag", url: url.replace(/([?&](captcha|token|access_token)=)[^&]*/gi, "$1…"), amostra: String(texto || "").slice(0, 1500) }, "*"); } catch (e) {} }
    for (let [re, tipo] of RE) {
      const m = url.match(re);
      if (!m) continue;
      let dados; try { dados = JSON.parse(texto); } catch (e) { return; }
      const pag = tipo === "ranking" ? +((url.match(/[?&]pagina=(\d+)/) || [])[1] || 0) : 0;  // a lista vem de 10 em 10
      // o mesmo endereço ".../lances" traz ora o estado do item (melhor valor x meu valor), ora a lista de todos os lances
      if (tipo === "lances") {
        const arr = Array.isArray(dados) ? dados : [dados];
        if (!arr.some((x) => x && x.melhorValorGeral)) return;
        tipo = "disputa";
      }
      window.postMessage({ __sigaMsg: true, tipo, compra: m[1], item: m[2] || "", pagina: pag, dados }, "*");
      vista(m[1], tipo === "mensagens" ? url : "");
      return;
    }
  }
  // conexões "ao vivo" (WebSocket): anota também o que chega por elas
  const WS0 = window.WebSocket;
  if (WS0) {
    window.WebSocket = function (url, prot) {
      const ws = prot !== undefined ? new WS0(url, prot) : new WS0(url);
      try {
        ws.addEventListener("message", (ev) => {
          const t = typeof ev.data === "string" ? ev.data : "";
          // disputa ao vivo: /topic/disputa/fornec/{compra}/{cnpj} traz o melhor valor e o meu valor a cada lance
          const dm = t.match(/destination:\/topic\/disputa\/fornec\/(\d{10,20})\//);
          if (dm) { const i = t.indexOf("\n\n"); try { window.postMessage({ __sigaMsg: true, tipo: "disputa", compra: dm[1], dados: JSON.parse(t.slice(i + 2).replace(/\u0000/g, "")) }, "*"); } catch (e) {} }
          try { window.postMessage({ __sigaMsg: true, tipo: "diag", url: "WS " + String(url).replace(/([?&](captcha|token|access_token)=)[^&]*/gi, "$1…"), amostra: t.slice(0, 1500) }, "*"); } catch (e) {}
        });
      } catch (e) {}
      try {
        const env0 = ws.send.bind(ws);
        ws.send = (dado) => { try { if (typeof dado === "string" && /SUBSCRIBE|SEND/.test(dado)) window.postMessage({ __sigaMsg: true, tipo: "diag", url: "WS-ENVIO " + String(url), amostra: dado.slice(0, 600) }, "*"); } catch (e) {} return env0(dado); };
      } catch (e) {}
      return ws;
    };
    window.WebSocket.prototype = WS0.prototype;
    Object.assign(window.WebSocket, { CONNECTING: 0, OPEN: 1, CLOSING: 2, CLOSED: 3 });
  }
  // marca que a extensão está rodando nesta página (aparece no diagnóstico)
  try { window.postMessage({ __sigaMsg: true, tipo: "diag", url: "PAGINA " + location.href.split("?")[0], amostra: "extensão ativa · " + (window.top === window ? "página principal" : "quadro interno") }, "*"); } catch (e) {}
  // diagnóstico do lance: anota o que a página ENVIA ao Compras.gov.br (sem captcha/token) e a tela no clique em "Enviar lance"
  const limpa = (t) => String(t || "").replace(/([?&](captcha|token|access_token)=)[^&]*/gi, "$1…").replace(/("(captcha|token|hcaptcha|recaptcha)[^"]*"\s*:\s*")[^"]*/gi, "$1…");
  function anotaEnvio(metodo, url, corpo) {
    metodo = String(metodo || "GET").toUpperCase();
    if (metodo === "GET" || !/comprasnet-disputa|lance/i.test(String(url))) return;
    let txt = typeof corpo === "string" ? corpo : corpo instanceof URLSearchParams ? corpo.toString() : corpo instanceof FormData ? Array.from(corpo.entries()).map((x) => x[0] + "=" + x[1]).join("&") : corpo ? "[corpo " + (corpo.constructor && corpo.constructor.name) + "]" : "(corpo vazio)";
    try { window.postMessage({ __sigaMsg: true, tipo: "diag", url: "ENVIO " + metodo + " " + limpa(url), amostra: ("CABEÇALHOS: " + (cab || "") + "\nCORPO: " + limpa(txt)).slice(0, 1500) }, "*"); } catch (e) {}
  }
  let cab = "";
  const tecla = (ev) => {
    try {
      if (ev.key !== "Enter" || !ev.target || ev.target.tagName !== "INPUT") return;
      const x = ev.target, caixa = x.closest("form") || x.parentElement.parentElement || x.parentElement;
      window.postMessage({ __sigaMsg: true, tipo: "diag", url: "TELA Enter no campo de lance", amostra: ("CAMPO: <input " + Array.from(x.attributes).map((a) => a.name + '="' + a.value + '"').join(" ") + "> valor=\"" + x.value + "\"\nCAIXA:\n" + caixa.outerHTML.replace(/\s+/g, " ")).slice(0, 2500) }, "*");
    } catch (e) {}
  };
  document.addEventListener("keydown", tecla, true);
  document.addEventListener("click", (ev) => {
    try {
      // o "Enviar lance" pode ser botão, link ou só um texto clicável (span/div): procura no caminho do clique
      const bt = (ev.composedPath ? ev.composedPath() : [ev.target]).find((el) => el && el.nodeType === 1 && /enviar\s+lance/i.test(el.textContent || "") && (el.textContent || "").trim().length < 40);
      if (!bt) return;
      let caixa = bt; for (let i = 0; i < 6 && caixa.parentElement; i++) { caixa = caixa.parentElement; if (caixa.querySelector("input")) break; }
      const campos = Array.from(caixa.querySelectorAll("input")).map((x) => `<input ${Array.from(x.attributes).map((a) => a.name + '="' + a.value + '"').join(" ")}> valor="${x.value}"`).join("\n");
      window.postMessage({ __sigaMsg: true, tipo: "diag", url: "TELA clique em Enviar lance", amostra: ("BOTÃO: " + bt.outerHTML.slice(0, 600) + "\nCAMPOS:\n" + campos + "\nCAIXA:\n" + caixa.outerHTML.replace(/\s+/g, " ").slice(0, 2500)) }, "*");
    } catch (e) {}
  }, true);
  const f0 = window.fetch;
  window.fetch = async function (...a) {
    try { const h = (a[1] || {}).headers, v = h && (h instanceof Headers ? h.get("Authorization") : h.Authorization || h.authorization); if (v && /^bearer\s/i.test(String(v))) aut = String(v); } catch (e) {}
    try { const req = a[0], ini = a[1] || {}; cab = ini.headers ? JSON.stringify(ini.headers instanceof Headers ? Object.fromEntries(ini.headers) : ini.headers).replace(/("[^"]*(auth|token|captcha|cookie)[^"]*"\s*:\s*")[^"]*/gi, "$1…") : ""; anotaEnvio(ini.method || (req && req.method), req && req.url ? req.url : req, ini.body); } catch (e) {}
    const r = await f0.apply(this, a);
    try { const ini = a[1] || {}, met = String(ini.method || (a[0] && a[0].method) || "GET").toUpperCase(); if (met !== "GET" && /comprasnet-disputa|lance/i.test(String(r.url))) r.clone().text().then((t) => window.postMessage({ __sigaMsg: true, tipo: "diag", url: "RESPOSTA " + r.status + " " + limpa(r.url), amostra: t.slice(0, 1500) }, "*")).catch(() => {}); } catch (e) {}
    try { const c = r.clone(); c.text().then((t) => avisar(c.url || a[0], t)).catch(() => {}); } catch (e) {}
    return r;
  };
  // Mensagens do pregoeiro mesmo com o painel de mensagens FECHADO: a cada 20 s, se a própria página não pediu as mensagens,
  // a extensão pede no lugar dela (mesmo endereço e mesmo login que a página usa; só leitura). A chave de login fica só aqui dentro da página.
  let aut = "";
  const compras = {};  // compra -> { visto, ultMsg, url }
  function vista(compra, urlMsg) {
    const c = compras[compra] || (compras[compra] = { visto: 0, ultMsg: 0, url: "" });
    c.visto = Date.now();
    if (urlMsg) { c.ultMsg = Date.now(); c.url = String(urlMsg).split("?")[0]; }
  }
  try { const q = new URLSearchParams(location.search).get("compra"); if (q && /^\d{10,20}$/.test(q)) vista(q, ""); } catch (e) {}
  let pausaAte = 0;
  setInterval(async () => {
    if (!aut || Date.now() < pausaAte || !/\/seguro\//.test(location.pathname + document.referrer)) return;
    for (const [compra, c] of Object.entries(compras)) {
      if (Date.now() - c.visto > 3 * 3600e3 || Date.now() - c.ultMsg < 18e3) continue;
      const url = c.url || location.origin + "/comprasnet-mensagem/api/v2/fornecedor/chat/" + compra;
      c.ultMsg = Date.now();
      try {
        const r = await f0.call(window, url, { headers: { Authorization: aut, "Content-Type": "application/json" }, credentials: "include" });
        if (r.status === 401 || r.status === 403) { aut = ""; continue; }  // login venceu: espera a página pegar um novo
        if (r.status === 429) { pausaAte = Date.now() + 120e3; return; }
        if (!r.ok) continue;
        avisar(url, await r.text());
        try { window.postMessage({ __sigaMsg: true, tipo: "diag", url: "BUSCA-SOZINHA " + url, amostra: "mensagens pedidas pela extensão (painel fechado)" }, "*"); } catch (e) {}
      } catch (e) {}
    }
  }, 20000);
  const open0 = XMLHttpRequest.prototype.open, send0 = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.open = function (m, u) { this.__sigaUrl = u; this.__sigaMet = m; this.__sigaCab = []; return open0.apply(this, arguments); };
  const cab0 = XMLHttpRequest.prototype.setRequestHeader;
  XMLHttpRequest.prototype.setRequestHeader = function (n, v) { try { if (/^authorization$/i.test(n) && /^bearer\s/i.test(String(v))) aut = String(v); } catch (e) {} try { (this.__sigaCab = this.__sigaCab || []).push(n + ": " + (/auth|token|captcha|cookie/i.test(n) ? "…" : v)); } catch (e) {} return cab0.apply(this, arguments); };
  XMLHttpRequest.prototype.send = function (corpo) {
    try { cab = (this.__sigaCab || []).join(" | "); anotaEnvio(this.__sigaMet, this.__sigaUrl, corpo); } catch (e) {}
    this.addEventListener("load", () => { try { if (String(this.__sigaMet || "GET").toUpperCase() !== "GET" && /comprasnet-disputa|lance/i.test(String(this.__sigaUrl))) window.postMessage({ __sigaMsg: true, tipo: "diag", url: "RESPOSTA " + this.status + " " + limpa(this.__sigaUrl), amostra: String(this.responseText || "").slice(0, 1500) }, "*"); } catch (e) {} });
    this.addEventListener("load", () => { try { avisar(this.responseURL || this.__sigaUrl, typeof this.response === "string" ? this.response : JSON.stringify(this.response)); } catch (e) {} });
    return send0.apply(this, arguments);
  };
})();

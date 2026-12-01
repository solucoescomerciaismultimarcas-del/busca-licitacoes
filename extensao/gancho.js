// Roda dentro da página do Compras.gov.br e só LÊ o que a própria página recebe (mensagens, itens e dados da compra).
(function () {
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
      if (tipo === "ranking" && /[?&]pagina=[1-9]/.test(url)) return;  // só a 1ª página (os 10 melhores)
      // o mesmo endereço ".../lances" traz ora o estado do item (melhor valor x meu valor), ora a lista de todos os lances
      if (tipo === "lances") {
        const arr = Array.isArray(dados) ? dados : [dados];
        if (!arr.some((x) => x && x.melhorValorGeral)) return;
        tipo = "disputa";
      }
      window.postMessage({ __sigaMsg: true, tipo, compra: m[1], item: m[2] || "", dados }, "*");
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
  const f0 = window.fetch;
  window.fetch = async function (...a) {
    const r = await f0.apply(this, a);
    try { const c = r.clone(); c.text().then((t) => avisar(c.url || a[0], t)).catch(() => {}); } catch (e) {}
    return r;
  };
  const open0 = XMLHttpRequest.prototype.open, send0 = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.open = function (m, u) { this.__sigaUrl = u; return open0.apply(this, arguments); };
  XMLHttpRequest.prototype.send = function () {
    this.addEventListener("load", () => { try { avisar(this.responseURL || this.__sigaUrl, typeof this.response === "string" ? this.response : JSON.stringify(this.response)); } catch (e) {} });
    return send0.apply(this, arguments);
  };
})();

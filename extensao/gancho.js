// Roda dentro da página do Compras.gov.br e só LÊ o que a própria página recebe (mensagens, itens e dados da compra).
(function () {
  const RE = [
    [/\/comprasnet-mensagem\/api\/v\d+\/chat\/(\d{10,20})/, "mensagens"],
    [/\/api\/public\/v\d+\/compras\/(\d{10,20})\/itens/, "itens"],
    [/\/api\/public\/v\d+\/compras\/(\d{10,20})(?:\?|$)/, "compra"],
  ];
  function avisar(url, texto) {
    url = String(url || "");
    for (const [re, tipo] of RE) {
      const m = url.match(re);
      if (!m) continue;
      let dados; try { dados = JSON.parse(texto); } catch (e) { return; }
      window.postMessage({ __sigaMsg: true, tipo, compra: m[1], dados }, "*");
      return;
    }
  }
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

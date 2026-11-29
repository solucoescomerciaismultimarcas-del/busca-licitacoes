window.addEventListener("message", (e) => {
  if (e.source !== window || !e.data || !e.data.__sigaMsg) return;
  chrome.runtime.sendMessage(e.data.tipo === "diag" ? { tipo: "diag", url: e.data.url, amostra: e.data.amostra, pagina: location.href.replace(/([?&](captcha|token)=)[^&]*/gi, "$1…") } : { tipo: e.data.tipo, compra: e.data.compra, dados: e.data.dados, pagina: location.href });
});

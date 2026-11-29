window.addEventListener("message", (e) => {
  if (e.source !== window || !e.data || !e.data.__sigaMsg) return;
  chrome.runtime.sendMessage({ tipo: e.data.tipo, compra: e.data.compra, dados: e.data.dados, pagina: location.href });
});

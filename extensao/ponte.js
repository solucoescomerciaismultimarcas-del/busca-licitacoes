// Leva o que a página recebeu para a extensão. Se a extensão foi trocada/atualizada, pede para recarregar a página.
let avisado = false;
window.addEventListener("message", (e) => {
  if (e.source !== window || !e.data || !e.data.__sigaMsg) return;
  const d = e.data;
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

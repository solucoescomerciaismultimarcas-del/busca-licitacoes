const MOD = { 5: "Pregão", 6: "Dispensa", 7: "Concorrência", 4: "Concorrência" };
const esc = (s) => String(s || "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
chrome.runtime.sendMessage({ tipo: "dados" }, ({ compras, config }) => {
  const l = Object.values(compras).sort((a, b) => (b.visto || 0) - (a.visto || 0));
  document.getElementById("lista").innerHTML = l.length ? l.map((c) => {
    const i = c.info || {}, ms = Object.values(c.msgs || {}).sort((a, b) => (b.quando > a.quando ? 1 : -1));
    return `<li>${c.novas ? `<span class="n">${c.novas}</span>` : ""}<b>${esc(i.numero ? (MOD[i.modalidade] || "Compra") + " " + i.numero + "/" + i.ano : "Compra " + c.id)}</b><small>${esc(i.nomeUasg || "")}</small><small>${esc(ms[0] ? ms[0].texto.slice(0, 90) : "Sem mensagens ainda")}</small></li>`;
  }).join("") : `<li class="vazio">Abra uma licitação no Compras.gov.br e o painel de Mensagens. Ela passa a ser acompanhada aqui.</li>`;
  for (const k of ["cnpjs", "nomes", "palavras"]) document.getElementById(k).value = config[k] || "";
});
document.getElementById("salvar").onclick = () => {
  const config = { cnpjs: cnpjs.value, nomes: nomes.value, palavras: palavras.value };
  chrome.runtime.sendMessage({ tipo: "config", config }, () => { document.getElementById("ok").style.display = "block"; });
};

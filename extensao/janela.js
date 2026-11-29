const MOD = { 5: "Pregão", 6: "Dispensa", 7: "Concorrência", 4: "Concorrência" };
const esc = (s) => String(s || "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
chrome.runtime.sendMessage({ tipo: "dados" }, ({ compras, config }) => {
  const l = Object.values(compras).sort((a, b) => (b.visto || 0) - (a.visto || 0));
  document.getElementById("lista").innerHTML = l.length ? l.map((c) => {
    const i = c.info || {}, ms = Object.values(c.msgs || {}).sort((a, b) => (b.quando > a.quando ? 1 : -1));
    return `<li>${c.novas ? `<span class="n">${c.novas}</span>` : ""}<b>${esc(i.numero ? (MOD[i.modalidade] || "Compra") + " " + i.numero + "/" + i.ano : "Compra " + c.id)}</b><small>${esc(i.nomeUasg || "")}</small><small>${esc(ms[0] ? ms[0].texto.slice(0, 90) : "Sem mensagens ainda")}</small></li>`;
  }).join("") : `<li class="vazio">Abra uma licitação no Compras.gov.br e o painel de Mensagens. Ela passa a ser acompanhada aqui.</li>`;
  for (const k of ["cnpjs", "nomes", "palavras"]) document.getElementById(k).value = config[k] || "";
  avisarGerais.checked = config.avisarGerais !== false; avisarSistema.checked = !!config.avisarSistema; avisarDesclass.checked = config.avisarDesclass !== false;
});
document.getElementById("salvar").onclick = () => {
  const config = { cnpjs: cnpjs.value, nomes: nomes.value, palavras: palavras.value, avisarGerais: avisarGerais.checked, avisarSistema: avisarSistema.checked, avisarDesclass: avisarDesclass.checked };
  chrome.runtime.sendMessage({ tipo: "config", config }, () => { document.getElementById("ok").style.display = "block"; });
};

document.getElementById("buscar").onclick = async () => {
  const ok = document.getElementById("okr"); ok.style.display = "block"; ok.textContent = "Buscando…";
  const lista = cnpjs.value.split(/[,;\n]/).map((x) => x.replace(/\D/g, "")).filter((x) => x.length === 14);
  if (!lista.length) { ok.textContent = "Digite o CNPJ completo (14 números)."; return; }
  const achados = [];
  for (const c of lista) {
    try {
      const r = await fetch("https://brasilapi.com.br/api/cnpj/v1/" + c); if (!r.ok) throw 0;
      const d = await r.json(); [d.razao_social, d.nome_fantasia].forEach((n) => { if (n && n.trim()) achados.push(n.trim()); });
    } catch (e) { ok.textContent = "Não consegui consultar a Receita agora. Tente de novo em instantes."; return; }
  }
  const atuais = nomes.value.split(",").map((x) => x.trim()).filter(Boolean);
  for (const n of achados) if (!atuais.some((a) => a.toLowerCase() === n.toLowerCase())) atuais.push(n);
  nomes.value = atuais.join(", ");
  ok.textContent = "✔ Preenchido. Confira e clique em Salvar.";
};

document.getElementById("copDiag").onclick = () => chrome.storage.local.get({ diag: [] }, ({ diag }) => {
  const txt = diag.map((a) => `PÁGINA: ${a.pagina}\n${a.url}\n${a.amostra}`).join("\n\n----\n\n");
  navigator.clipboard.writeText(txt || "(nada anotado)").then(() => { const o = document.getElementById("okd"); o.style.display = "block"; o.textContent = "✔ Copiado (" + diag.length + " anotações)"; });
});
document.getElementById("limDiag").onclick = () => chrome.storage.local.set({ diag: [] }, () => { const o = document.getElementById("okd"); o.style.display = "block"; o.textContent = "✔ Limpo"; });

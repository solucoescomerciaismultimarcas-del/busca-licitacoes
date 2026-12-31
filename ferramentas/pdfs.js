/* PDFs do edital das licitações favoritadas: baixa do PNCP e guarda neste navegador (usado na busca e no Leitor) */
(function(){
var CHAVE="leitor_fav_pdfs",FILA=[],ATUAL="",NMPdf=window.NMPdf={CHAVE:CHAVE,mudou:null};
function nm(s){return String(s||"").normalize("NFD").replace(/[\u0300-\u036f]/g,"").toLowerCase()}
function idb(){return new Promise(function(res,rej){try{var q=indexedDB.open("leitor_edital",1);q.onupgradeneeded=function(){q.result.createObjectStore("pdfs")};q.onsuccess=function(){res(q.result)};q.onerror=function(){rej(q.error)}}catch(e){rej(e)}})}
async function grava(k,v){var d=await idb();return new Promise(function(res,rej){var t=d.transaction("pdfs","readwrite");t.objectStore("pdfs").put(v,k);t.oncomplete=function(){d.close();res()};t.onabort=t.onerror=function(){d.close();rej(t.error)}})}
async function some(fs){try{var d=await idb();await new Promise(function(res){var t=d.transaction("pdfs","readwrite");(fs||[]).forEach(function(f){t.objectStore("pdfs").delete(f.k)});t.oncomplete=t.onabort=t.onerror=res});d.close()}catch(e){}}
function lista(){try{return JSON.parse(localStorage.getItem(CHAVE)||"{}")||{}}catch(e){return{}}}
function poe(pn,v){var L=lista();if(v)L[pn]=v;else delete L[pn];try{localStorage.setItem(CHAVE,JSON.stringify(L));return true}catch(e){return false}}
function avisa(){try{if(NMPdf.mudou)NMPdf.mudou()}catch(e){}}
function estPeso(t){t=nm(t).replace(/_/g," ");if(/jornal|\bdo[eu]\b|diario oficial|parecer|portaria|\bport\b|cotac|publicac|pesquisa de preco/.test(t))return 3;return/edital|aviso/.test(t)?0:/termo de referencia|\btr\b|projeto basico/.test(t)?1:2}
/* PDFs de um documento: o próprio, ou os que estão dentro do .zip (arquivo que não é PDF volta sem conteúdo) */
async function estPdfs(nome,b,nv){var u=new Uint8Array(b),dv=new DataView(b);
 if(String.fromCharCode.apply(null,u.subarray(0,1024)).indexOf("%PDF")>=0)return[{n:nome,b:b}];
 if(b.byteLength<22||dv.getUint32(0,true)!==0x04034b50||nv>1||/\.(docx|xlsx|odt|ods|pptx)$/i.test(nome)||typeof DecompressionStream==="undefined")return[{n:nome}];
 var e=b.byteLength-22,out=[];while(e>=0&&dv.getUint32(e,true)!==0x06054b50)e--;if(e<0)return[{n:nome}];
 var q=dv.getUint16(e+10,true),c=dv.getUint32(e+16,true);
 for(var i=0;i<q&&i<200;i++){if(c+46>b.byteLength||dv.getUint32(c,true)!==0x02014b50)break;
  var mt=dv.getUint16(c+10,true),cs=dv.getUint32(c+20,true),us=dv.getUint32(c+24,true),nl=dv.getUint16(c+28,true),ho=dv.getUint32(c+42,true),nb=u.subarray(c+46,c+46+nl),n="";
  try{n=new TextDecoder("utf-8",{fatal:true}).decode(nb)}catch(x){n=new TextDecoder("latin1").decode(nb)}
  c+=46+nl+dv.getUint16(c+30,true)+dv.getUint16(c+32,true);
  if(/\/$/.test(n)||/__MACOSX/.test(n))continue;
  if(!/\.(pdf|zip)$/i.test(n)||us>62914560){out.push({n:n});continue}
  try{var st=ho+30+dv.getUint16(ho+26,true)+dv.getUint16(ho+28,true),raw=b.slice(st,st+cs);
   if(mt===8)raw=await new Response(new Blob([raw]).stream().pipeThrough(new DecompressionStream("deflate-raw"))).arrayBuffer();else if(mt)throw 0;
   out=out.concat(await estPdfs(n,raw,nv+1))}catch(x){out.push({n:n})}}
 return out.length?out:[{n:nome}]}

/* devolve {files:[{n,k}],falta} ou {erro}. Se os PDFs já estão guardados e o órgão não trocou nenhum documento, não baixa de novo */
async function traz(pn,diz){diz=diz||function(){};var g=lista()[pn],d=null;
 try{var r=await fetch("/api/detalhes?id="+encodeURIComponent(pn));d=r.ok?await r.json():null}catch(e){}
 var tem=g&&g.files&&g.files.length;
 if(!d||(!(d.arquivos||[]).length&&(d.erros||[]).length))return tem?g:{erro:"pncp"};
 var A=d.arquivos||[],sig=A.map(function(a){return[a.titulo,a.tipo,a.data,a.url].join("|")}).join("\n");
 if(tem&&g.sig===sig)return g;
 if(!A.length)return tem?g:{erro:"vazio"};
 var L=A.map(function(a,i){return{i:i,p:estPeso((a.titulo||"")+" "+(a.tipo||"")),n:a.titulo||"documento"}}).sort(function(x,y){return x.p-y.p||x.i-y.i}).slice(0,6);
 diz("Baixando "+(L.length>1?"os "+L.length+" documentos":"o documento")+" do edital…");
 var bs=await Promise.all(L.map(async function(x){try{var q=await fetch("/api/edital/arquivo?id="+encodeURIComponent(pn)+"&n="+x.i);if(!q.ok)return[];return await estPdfs(x.n,await q.arrayBuffer(),0)}catch(e){return[]}}));
 var tot=A.length-L.length,P=[],visto={};
 L.forEach(function(x,i){if(!bs[i].length)tot++;bs[i].forEach(function(f){if(!f.b){tot++;return}var k=f.b.byteLength+"|"+nm(f.n).replace(/^.*\//,"");if(visto[k])return;visto[k]=1;P.push({n:f.n,b:f.b,p:f.n===x.n?x.p:estPeso(f.n),o:P.length})})});
 P.sort(function(x,y){return x.p-y.p||x.o-y.o});var bons=P.filter(function(x){return x.p<3});if(bons.length){tot+=P.length-bons.length;P=bons}tot+=Math.max(0,P.length-6);P=P.slice(0,6);
 if(!P.length)return tem?g:{erro:"pdf"};
 var id=Date.now().toString(36)+Math.random().toString(36).slice(2,6),fs=[],nome={};
 try{for(var i=0;i<P.length;i++){var n=P[i].n.replace(/^.*\//,"").replace(/\.(pdf|zip)$/i,"").slice(0,80)||"documento",n0=n,k=2;while(nome[n])n=n0+" ("+(k++)+")";nome[n]=1;var ky="op_"+id+"_"+i;fs.push({n:n+".pdf",k:ky});await grava(ky,P[i].b)}}catch(e){await some(fs);return{erro:"guarda"}}
 var novo={files:fs,falta:tot,sig:bs.every(function(b){return b.length})?sig:""};  /* faltou algum: na hora de ler tenta de novo */
 if(!poe(pn,novo)){await some(fs);return{erro:"guarda"}}
 if(tem)await some(g.files);
 return novo}
async function anda(){if(ATUAL)return;while(FILA.length){ATUAL=FILA.shift();avisa();var pn=ATUAL,g;try{g=await traz(pn)}catch(e){g={erro:"pncp"}}
  var fica=true;try{fica=!!(JSON.parse(localStorage.getItem("busca_salvas")||"{}")||{})[pn]}catch(e){}
  if(!fica)await apaga(pn);else if(g.erro==="vazio")poe(pn,{erro:"vazio",em:Date.now()});ATUAL="";avisa()}}
async function apaga(pn){FILA=FILA.filter(function(x){return x!==pn});var g=lista()[pn];if(!g)return;poe(pn,null);await some(g.files)}
NMPdf.peso=estPeso;NMPdf.pdfs=estPdfs;NMPdf.lista=lista;NMPdf.traz=traz;NMPdf.apaga=apaga;
NMPdf.solta=function(pn){poe(pn,null)};  /* os PDFs passaram para o edital salvo: tira só da lista */
NMPdf.baixando=function(pn){return ATUAL===pn||FILA.indexOf(pn)>=0};
NMPdf.fila=function(pn){var g=lista()[pn];if(!pn||NMPdf.baixando(pn)||(g&&(g.files||Date.now()-(g.em||0)<216e5)))return;FILA.push(pn);anda()};
NMPdf.limpa=function(ficam){var L=lista();Object.keys(L).forEach(function(pn){if(ficam.indexOf(pn)<0)apaga(pn)})};
})();

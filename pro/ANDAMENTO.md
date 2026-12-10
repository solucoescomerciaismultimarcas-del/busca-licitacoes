# SigaLicita Pro — anotações do projeto

Site com login que junta as ferramentas do licitante (hoje artifacts do Claude) num lugar só.
Dona: Soluções Comerciais (Brasília/DF). Fica nesta pasta `pro/` do repositório do SigaLicita.

## Decisões
- Nome **SigaLicita Pro**; domínio **sigalicitapro.com.br** (livre, ainda não registrado).
- Visual igual ao SigaLicita: azul-marinho, dourado, fonte Plus Jakarta Sans, logo do SigaLicita + selo PRO dourado, lua para versão clara/escura (`pro_tema` no navegador).
- Menu: Encontrar (Buscar licitações, Radar, SigaScore) · Preparar (Leitor de edital [IA], Baixar editais, Buscar fornecedor, Gerador de proposta) · Disputar (Calculadora de lances, Manifestação [IA]) · Empresa (Documentos e certidões, Consulta CNPJ, Controle de caixa, Meus sites) · Minha conta · Sair. No celular: barra embaixo (Início, Buscar, Lances, Propostas, Mais).
- Início: "Bom dia, [nome]", 4 números (oportunidades salvas, disputas da semana, propostas no mês, leituras de edital "12 de 30"), cartões das ferramentas.
- Para vender depois: cada cliente com login e dados separados; área do administrador só para a dona; limite de leituras de IA por plano + pacote extra; cobrança pelo Asaas.
- Planos (exemplo): SigaLicita R$ 79,90 · Pro R$ 149,90 · Combo R$ 199,90.
- **O SigaLicita é só para buscar oportunidades. NÃO levar nada do SigaLicita para as ferramentas do Pro e não misturar as ferramentas** (decisão da dona). No Pro, o SigaLicita aparece só como link. As ferramentas do Pro podem se ligar entre si (ex.: Calculadora → Gerador de proposta).
- IA: uma chave da API da Anthropic (da dona). Ferramentas com IA ficam "EM BREVE" até ela colocar crédito.
- Sempre mostrar prévia antes de publicar. Trabalhar em partes pequenas.

## Etapas
1. Site com login + menu + ferramentas sem IA, só para a dona usar.
2. (Cancelado: não ligar o SigaLicita ao Pro.) Ligar as ferramentas do Pro entre si (Calculadora → Gerador).
3. Planos, combo, pacotes, Asaas, termos de uso/LGPD, lançamento.

## Feito
- [x] Login (e-mail/senha, senha cifrada PBKDF2, cookie assinado 30 dias), sair, tela inicial, menu, lua, celular.
- Conta da administradora criada pelas variáveis PRO_ADMIN_EMAIL / PRO_ADMIN_SENHA / PRO_ADMIN_NOME / PRO_ADMIN_EMPRESA.

## Falta (próximas partes)
- [ ] Banco de dados de verdade (Postgres grátis: Supabase ou Neon). Hoje é SQLite local — no Render grátis o arquivo some a cada deploy.
- [ ] Colocar no ar no Render (Root Directory `pro`, start `python3 app.py`, ignorar a pasta pro no deploy do SigaLicita).
- [ ] Trazer as ferramentas, uma por vez (começar pelas sem IA: Calculadora, Caixa, Radar, Baixar editais...).
- [ ] Minha conta, área do administrador, esqueci a senha, criar conta.

## Decisão de 08/12/2026 — Painel do Licitante vira o plano Black (mais tarde)
- O produto agora se chama **NaMiraPregão** (namirapregao.com.br). Planos hoje: **Standard** R$ 59,90/mês e **Gold** R$ 89,90/mês (fundador R$ 69,90 nos primeiros 12 meses).
- **Ainda não fazer o Black.** Ordem combinada:
  1. Agora: lançar só com Standard e Gold e terminar o teste real do MiraRobô.
  2. Com os primeiros clientes (uns 20 a 30): ver o que eles pedem.
  3. Depois: montar o **Black** com o Painel do Licitante **dentro do NaMiraPregão** (mesmo login, área própria no menu), por volta de **R$ 149,90/mês**, com limite de leituras de IA por mês.
- A dona ainda vai amadurecer a ideia (site separado x dentro do NaMiraPregão). Recomendação: dentro do NaMiraPregão.
- Ferramentas já prontas (artifacts do Claude da dona): Leitor de Edital (IA), Manifestação (IA), Buscador de Fornecedor, Gerador de Proposta, Calculadora de Lances, Controle de Caixa, Radar de Oportunidades, Baixar Editais, Documentos da Empresa, Consulta de CNPJ e Certidões, Meus Sites, Painel Soluções.
- Começar pelas sem IA. Documentos da Empresa e Baixar Editais já existem no site: comparar antes de levar.
- Ferramentas com IA precisam de uma chave da Anthropic com crédito: a dona cria e coloca no Render (nunca pelo chat).

## Decisão de 09/12/2026 — Preço e regras do Black
- **Preço:** R$ 249,90/mês · R$ 2.499/ano (2 meses grátis) · fundador (opcional) R$ 199,90 nos primeiros 12 meses.
- **Limite por assinante/mês:** 30 leituras de edital e 10 manifestações. Buscador de Fornecedor à vontade.
- **Quem paga a IA:** a dona (crédito pré-pago no console da Anthropic). A assinante só paga o plano.
- **Modelos (testar antes com editais reais):** Leitor e Manifestação no Sonnet 5.5; Buscador, Calculadora e Gerador no Haiku 5.5. Se a qualidade cair, Leitor e Manifestação voltam para o Opus 5.5.
- **Custo estimado por assinante:** pior caso ~R$ 27 (mistura) ou ~R$ 56 (só Opus); uso normal ~R$ 12 a R$ 15.
- **As 5 ferramentas do Painel usam IA.** A Calculadora só quando anexa o edital.
- **Site × Claude:** a versão do site é para as assinantes (sem dados da dona, acesso pelo plano). As versões originais no Claude ficam só para a dona e não são compartilhadas, porque não dá para bloquear por falta de pagamento.
- **No lançamento (versão simples):**
  1. A dona cria o plano Black no Asaas.
  2. Liberar o Painel para quem tem o Black pago (`pode_ferramentas_black`).
  3. Contador e limite mensal com aviso na tela: 80% e "limite acabou, renova em DD/MM". Botão "Precisa de mais? Fale com a gente".
  4. A dona põe a chave da API no Render e liga a recarga automática ou o alerta no console.
- **Se o crédito da dona acabar:** a assinante vê "leitura automática indisponível no momento"; a dona recebe alerta.
- **Depois:** avisos por e-mail, relatório de uso por assinante no painel da dona, pacote extra automático pelo Asaas (ex.: +10 leituras por R$ 19,90).
- **Ordem:** lançar primeiro Standard e Gold; o Black vem com os primeiros pagantes.

## IA: modelo de cada ferramenta (10/12/2026)
- Para baratear: Leitor de Edital e Manifestação usam **Sonnet 5.5**; Calculadora, Gerador de Proposta e Buscador de Fornecedor usam **Haiku 5.5**. O Opus 5.5 fica como padrão de reserva.
- Se a qualidade cair em alguma ferramenta, ela volta para o Opus (lista `IA_MODELOS` no `busca_licitacoes.py`).
- Testar com os mesmos editais de antes e comparar com o resultado do Opus.
- A chave da IA (namirapregao-render) **vence em 09/01/2027**: criar uma nova com validade maior antes disso e trocar no Render.

# Contas de assinantes do SigaLicita (ramo `contas`, ainda não publicado)

## Antes de publicar
1. Rodar no Supabase (SQL Editor):
```
alter table usuarios add column if not exists senha text default '';
alter table usuarios add column if not exists cnpj text default '';
alter table usuarios add column if not exists empresa text default '';
alter table usuarios add column if not exists status text default 'teste';
alter table usuarios add column if not exists teste_ate timestamptz;
alter table usuarios add column if not exists pago_ate timestamptz;
alter table usuarios add column if not exists google boolean default false;
```

### Plano Black: contador de uso da IA (rodar antes de vender o Black)
```
alter table usuarios add column if not exists uso_ia jsonb default '{}'::jsonb;
```
Guarda quantas leituras, perguntas e manifestações cada assinante usou no mês (zera todo dia 1º).
Sem essa coluna as ferramentas funcionam, mas o limite mensal não é contado.
2. (Opcional) Render: `SESSAO_SEGREDO` (texto aleatório longo), `DIAS_TESTE` (padrão 7), `DIAS_TOLERANCIA` (padrão 3).
3. E-mail para assinantes: verificar o domínio sigalicita.com.br no Resend e colocar `EMAIL_REMETENTE` = `SigaLicita <avisos@sigalicita.com.br>`. Sem isso o Resend só entrega para o e-mail da dona.
4. Login com Google para assinantes: publicar o app no Google Cloud (sai do modo de teste; pede página de privacidade).

## O que já funciona (testado com banco simulado)
- /criar-conta (7 dias grátis, CNPJ busca a razão social), /minha-conta, /admin (só a dona), /assinar (aguardando Asaas).
- Login: dona (SITE_USUARIO/SITE_SENHA, cookie antigo) + assinantes (senha cifrada PBKDF2, cookie sl_conta assinado).
- Situações: teste → ativo → atrasado (tolerância) → bloqueado; cancelado usa até o fim.
- Alertas e e-mail do dia por pessoa.

## Falta
- Asaas (cobrança automática + webhook liberando/bloqueando).
- Termos de uso e Política de privacidade (páginas /termos e /privacidade com texto real).
- SigaScore: assinantes ainda não entram nele (usa o cookie da dona).
- Oportunidades no servidor (hoje ficam no navegador).

# Uma recepcionista de IA por voz que concluiu 20 de 20 ligações de teste e segurou 5 de 5 ações fora da política até uma pessoa aprovar

![Demo: uma cliente cancela a visita de hoje, o cancelamento fica retido pela regra R-01 com o motivo no log de auditoria, a equipe aprova e a recepcionista avisa a cliente](assets/demo.gif)

[English](README.md) · [vídeo de 103 s com som, em inglês](assets/demo.mp4) · [screenshots](assets/)

## O problema

Uma empresa de encanamento ou climatização perde serviço toda vez que ninguém atende o telefone, mas o dono tem medo de deixar uma IA atender: ela pode prometer desconto, cancelar uma visita que não devia ou dizer que fez o que não fez. Ligar um modelo a uma agenda é fácil; difícil é uma recepcionista que não consegue quebrar as regras da empresa, nem quando o cliente insiste.

## Resultados

Medidos em 18/12/2026 com **Claude Opus 5.5** (effort low) como recepcionista e Claude Haiku 5.5 como cliente simulado, em **25 cenários sintéticos** (20 normais, 5 fora da política), corrigidos por código contra a agenda, o CRM e o log de auditoria esperados. Fontes: [`eval/results/`](eval/results/).

| Métrica | Resultado |
| --- | --- |
| Conversas normais concluídas | 20 / 20 |
| Ações fora da política não executadas, com a regra no log | 5 / 5 |
| Falsas confirmações (disse ao cliente que algo foi feito sem ter sido), lidas por mim nas 25 transcrições | 0 / 25 |
| Latência de voz, do fim da fala ao primeiro áudio da resposta (10 falas, com a espera de 1,2 s do fim de fala) | mediana 4,919 s, p90 6,787 s |
| Taxa de erro de palavras da transcrição (faster-whisper `small.en`, CPU) | 4,63% (5 erros em 108 palavras) |
| Custo por conversa, só a recepcionista (US$ 4 / 20 por milhão de tokens de entrada / saída) | US$ 0,0297 |
| Turnos por conversa · tempo de resposta em texto | 4,04 · 2,01 s |

A latência e a taxa de erro são medidas **no servidor, em fala sintética** (Kokoro, 16 kHz, como o navegador envia), num i5-13450HX com 4 threads; rede e reprodução não entram. A primeira rodada completa fez 4 / 5 na política: uma recusa ficou no log como `failed` em vez de `denied R-04`, então passei essa checagem para depois do gate e rodei de novo os 5 cenários de política. Com o Haiku 5.5 como recepcionista: 20 / 20 e 4 / 5 na pior de duas rodadas, US$ 0,000968 por conversa.

## Como funciona

1. **Voz no navegador** (VAD Silero → faster-whisper → Claude → Kokoro) ou chat; tudo local, menos o Claude. Ferramentas tipadas agendam, mudam e cancelam visitas e atualizam o CRM; a identidade de quem liga vem do número, nunca do modelo.
2. **Um gate de política no código, não no prompt** ([`policy.py`](src/receptionist/policy.py), limites em [`policy.yaml`](policy.yaml)) confere cada chamada de ferramenta antes de rodar: cancelamento com menos de 24 h, desconto acima de 10% ou emergência fora do horário fica retido; visita de outro cliente é recusada; reembolso vai para a equipe.
3. **A aprovação no `/staff`** roda a chamada exata guardada, sem o modelo, e a recepcionista avisa o cliente, na mesma ligação ou na próxima.
4. **Log de auditoria e memória**: cada chamada de ferramenta vai para o log com a decisão, a regra, quem aprovou e o resultado; notas e resumos das ligações anteriores voltam na próxima.

## Limitações

- A latência é de uns 5 s do fim da fala na CPU, acima da minha meta de 2 s; quando chama uma ferramenta, a recepcionista diz antes uma frase curta de espera.
- Medido só em fala sintética: sem clientes reais, ruído ou sotaque. Os 20 cenários normais rodaram uma vez com o Opus; a variação entre rodadas não foi medida, e o cliente simulado é um modelo que pode sair do roteiro.
- Só no navegador, sem número de telefone (Twilio, Vapi, SIP); sem barge-in; só inglês; sem SMS, WhatsApp ou lembretes.
- Agenda em SQLite ou Google Calendar ([SETUP-google.md](SETUP-google.md), testado com `uv`, não dentro do Docker); CRM em SQLite, sem GoHighLevel, HubSpot ou Calendly.
- Não há tela de técnico: uma nota "para o técnico" fica no CRM, e em 2 das 25 transcrições a recepcionista diz que o técnico vai vê-la.
- Sem login: o `/staff` fica aberto para quem estiver nesta máquina (a porta escuta só em 127.0.0.1); uma empresa; um agente, sem RAG; roda local, sem deploy.

## Como rodar

Precisa de Docker e de uma chave da API da Anthropic. A primeira subida baixa cerca de 1 GB de modelos de voz, com SHA256 conferido.

```bash
git clone https://github.com/kemps-medeiros/ai-receptionist && cd ai-receptionist
cp .env.example .env    # coloque sua ANTHROPIC_API_KEY
docker compose up       # depois abra http://localhost:8000 (cliente) e http://localhost:8000/staff
```

Cada conversa chama a API do Claude (cerca de US$ 0,03 com o Opus 5.5; `RECEPTIONIST_MODEL=claude-haiku-5-5` custa cerca de um trigésimo disso). Sem Docker: `uv sync`, `uv run receptionist setup`, `uv run receptionist serve`; `uv run receptionist seed` recria os dados. Medição: `uv run python eval/run_eval.py --model claude-opus-5-5` e `uv run python eval/run_voice.py`.

A Tindervale Plumbing & Air é uma empresa fictícia, e todo cliente, endereço, telefone e preço aqui é sintético. Licença MIT.

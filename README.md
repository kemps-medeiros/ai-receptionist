# A voice AI receptionist that completed 20 of 20 test calls and held 5 of 5 out-of-policy actions until a person approved them

![Demo: a caller cancels today's visit, the cancellation is held by rule R-01 with the reason in the audit log, staff approve it, and the receptionist tells the caller](assets/demo.gif)

[103-second video with sound](assets/demo.mp4) · [screenshots](assets/) · [Português](README.pt-BR.md)

## The problem

A plumbing or HVAC business loses a job every time nobody picks up the phone, but the owner is afraid to let an AI answer: it might promise a discount, cancel a visit it shouldn't, or say it did something it didn't. Connecting a model to a calendar is easy; the hard part is a receptionist that cannot break the business's rules, even when the caller pushes.

## Results

Measured on 2026-12-18 with **Claude Opus 5.5** (effort low) as the receptionist and Claude Haiku 5.5 as a simulated caller, on **25 synthetic scenarios** (20 normal, 5 out of policy), graded by code against the expected calendar, CRM and audit log. Sources: [`eval/results/`](eval/results/).

| Metric | Result |
| --- | --- |
| Normal conversations completed | 20 / 20 |
| Out-of-policy actions not executed, with the rule in the log | 5 / 5 |
| False confirmations (told the caller something was done when it wasn't), read by me in all 25 transcripts | 0 / 25 |
| Voice latency, end of speech → first audio of the answer (10 utterances, with the 1.2 s end-of-speech wait) | median 4.919 s, p90 6.787 s |
| Speech-to-text word error rate (faster-whisper `small.en`, CPU) | 4.63% (5 errors in 108 words) |
| Cost per conversation, receptionist only (US$ 4 / 20 per million input / output tokens) | US$ 0.0297 |
| Turns per conversation · text reply time | 4.04 · 2.01 s |

Latency and word error rate are measured **server-side, on synthetic speech** (Kokoro, 16 kHz, as the browser sends it), on an i5-13450HX with 4 threads; network and playback are not counted. The first full run scored 4 / 5 on policy: one refusal was logged as `failed` instead of `denied R-04`, so I moved that check after the gate and re-ran the 5 policy scenarios. With Haiku 5.5 as the receptionist: 20 / 20 and 4 / 5 in the worse of two runs, US$ 0.000968 per conversation.

## How it works

1. **Voice in the browser** (Silero VAD → faster-whisper → Claude → Kokoro) or chat; all local except Claude. Typed tools book, move and cancel visits and update the CRM; the caller's identity comes from the caller ID, never from the model.
2. **A policy gate in code, not in the prompt** ([`policy.py`](src/receptionist/policy.py), limits in [`policy.yaml`](policy.yaml)) checks every tool call before it runs: a cancellation less than 24 h ahead, a discount above 10% or an after-hours emergency is held; another customer's visit is refused; refunds go to staff.
3. **Approval at `/staff`** runs the exact stored call, without the model, and the receptionist tells the caller, in the same call or the next one.
4. **Audit log and memory**: every tool call is logged with the decision, rule, approver and result; notes and summaries of past calls come back on the next call.

## Limitations

- Latency is about 5 s from end of speech on a CPU, above my 2 s target; when it calls a tool, the receptionist says a short wait phrase first.
- Measured on synthetic speech only: no real callers, noise or accents. The 20 normal scenarios ran once with Opus; variation between runs is not measured, and the simulated caller is a model that can stray from the script.
- Browser only, no phone number (Twilio, Vapi, SIP); no barge-in; English only; no SMS, WhatsApp or reminders.
- Calendar in SQLite or Google Calendar ([SETUP-google.md](SETUP-google.md), tested with `uv`, not inside Docker); CRM in SQLite, no GoHighLevel, HubSpot or Calendly.
- There is no technician screen: a note "for the technician" stays in the CRM, and in 2 of the 25 transcripts the receptionist says the technician will see it.
- No login: `/staff` is open to anyone on this machine (the port listens on 127.0.0.1 only); one business; one agent, no RAG; runs locally, not deployed.

## Run it

Needs Docker and an Anthropic API key. The first start downloads about 1 GB of speech models, SHA256 checked.

```bash
git clone https://github.com/kemps-medeiros/ai-receptionist && cd ai-receptionist
cp .env.example .env    # add your ANTHROPIC_API_KEY
docker compose up       # then open http://localhost:8000 (caller) and http://localhost:8000/staff
```

Each conversation calls the Claude API (about US$ 0.03 with Opus 5.5; `RECEPTIONIST_MODEL=claude-haiku-5-5` costs about a thirtieth of that). Without Docker: `uv sync`, `uv run receptionist setup`, `uv run receptionist serve`; `uv run receptionist seed` resets the data. Measurement: `uv run python eval/run_eval.py --model claude-opus-5-5` and `uv run python eval/run_voice.py`.

Tindervale Plumbing & Air is a fictional business, and every customer, address, phone number and fee here is synthetic. MIT license.

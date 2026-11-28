# Saathi Care AI — Architect Memo

**Scale:** 15 million interactions/month  
**Deployment target:** Google Cloud, India  
**Architecture:** Multi-model orchestration with safety gates, semantic caching and observable chat/voice workflows.

## 1. Scaling, model mix and cost

### Workload assumptions

For initial capacity planning, assume:
- 15 million total chat and voice interactions/month.
- 70% chat (10.5 million) and 30% voice (4.5 million).
- Approximately 500,000 interactions/day.
- Peak traffic provisioned at 5× average traffic, subject to actual traffic measurements.
- Average 1.2 LLM calls per interaction, including retries and multi-step Coach workflows.

### Model routing strategy

Use a model router rather than sending every request to the most expensive model.

| Workload | Model strategy |
|---|---|
| Intent classification and simple queries | Small, low-latency model or deterministic classifier |
| General Coach/wellness responses | Cost-efficient model such as GPT-4o-mini or Gemini Flash Lite |
| Complex reasoning and difficult cases | Escalate selectively to a stronger model |
| Bookings and member facts | Deterministic backend tools and authorised data access |
| Emergencies and red flags | Deterministic safety rules and escalation; never rely solely on an LLM |
| Voice | Streaming-capable STT/TTS and a low-latency response model |

Use the model-mix evaluation as an initial routing signal, not a permanent model ranking. Re-evaluate quality, latency and cost using representative production traffic.

### Illustrative monthly LLM cost

Using the earlier Saathi model-mix evaluation's estimated cost per call:

| Model | Assumed share | Cost per call |
|---|---:|---:|
| GPT-4o-mini | 80% | $0.000191 |
| Gemini Flash Lite | 15% | $0.000596 |
| GPT-4o | 5% | $0.003374 |

Weighted average: approximately **$0.000411 per LLM call**.

Calculation:

15 million interactions × 1.2 calls × $0.000411

**Estimated monthly LLM inference cost: approximately $7,396.**

If semantic caching serves 25% of the 60% of requests eligible for caching, it could avoid approximately 15% of model calls:

- Estimated calls avoided: 2.7 million.
- Illustrative inference savings: approximately $1,109/month.
- Remaining estimated inference cost: approximately $6,287/month.

These are planning estimates based on the earlier evaluation's cost figures, not current vendor quotations. They exclude STT, TTS, audio-token charges, embeddings, retrieval, infrastructure, databases, monitoring, networking and human escalation. Actual costs must be recalculated using measured token distributions and current provider pricing.

### Latency budgets

Proposed service objectives—not claims about current measured performance:

| Component | Target |
|---|---|
| Chat first-token latency | p95 ≤ 2 seconds |
| Chat complete response | p95 ≤ 6 seconds |
| Voice time to first audio (TTFA) | p95 ≤ 1.5 seconds |
| Internal safety checks | p95 ≤ 100 ms |
| Cache lookup | p95 ≤ 50 ms |
| Booking workflow | Separate end-to-end budget, with explicit confirmation |

Instrument real browser microphone capture, speech recognition, network dispatch, backend processing and first audible response. Do not treat simulated STT/TTS timings as production TTFA.

## 2. Deployment architecture

**Recommendation: Cloud Run first; Vertex AI Agent Engine where managed agent runtime provides measurable value.**

Deploy separate services for:
- API gateway and authentication.
- ADK/Coach orchestration.
- Voice session handling.
- Retrieval and grounding.
- Booking and member-data tools.
- Background jobs and evaluation pipelines.

Use Cloud Run for stateless API and worker services, with autoscaling, bounded concurrency, health checks and controlled minimum instances for latency-sensitive workloads. Cloud Run supports regional deployment in Mumbai (`asia-south1`). Keep databases, cache and related services close to the application region where supported.

Use Vertex AI for managed model inference. Consider Agent Engine if managed ADK deployment, session handling and agent runtime capabilities justify its additional operational and pricing model.

Keep durable member records in an appropriately secured database, not in agent memory or semantic cache. Use Redis for short-lived operational state and eligible cache entries. Use queues for asynchronous tasks and retries.

At this scale, add load testing, rate limits, circuit breakers, regional recovery plans, autoscaling limits and per-provider quotas before launch.

## 3. Health-data handling and India's DPDP Act

Treat health information, medical records, member identifiers and call audio as high-risk personal data, even though the DPDP Act does not create a separate statutory sensitive-personal-data category.

### What we log

Log operational metadata rather than clinical content:

- Pseudonymous user and session identifiers.
- Request/trace ID, channel and locale.
- Model, prompt and workflow versions.
- Token counts, cost and latency.
- Tool names, execution status and error codes.
- Safety decision categories and escalation outcomes.
- Cache hit/miss/bypass and lookup latency.
- Authentication and access-control events.

### What we mask or avoid logging

Never put raw patient information in ordinary application logs or tracing attributes.

Mask or exclude:
- Names, phone numbers, email addresses and addresses.
- Member IDs, dates of birth and other identifiers.
- Diagnoses, medication details and medical history.
- Lab reports, test results and clinical documents.
- Full conversation transcripts.
- Raw call audio and unredacted speech transcripts.
- Authentication tokens, API keys and credentials.

For voice, process audio transiently wherever possible. Do not retain recordings by default. If recording is genuinely required, provide a clear separate notice and consent flow, restrict access, encrypt the recordings and define a short, documented retention period. Keep operational timing and quality metrics without retaining the audio itself.

### Consent, retention and compliance

Build a consent and privacy lifecycle into the product:

1. Provide a clear, purpose-specific notice in English and appropriate Indian languages.
2. Obtain valid consent before processing where consent is the applicable legal basis.
3. Explain voice processing and recording separately; do not treat microphone access as blanket consent to retain audio.
4. Make withdrawal straightforward and propagate it to downstream processors.
5. Provide processes for access, correction, erasure and grievance requests.
6. Delete personal data when its purpose has ended unless retention is legally required.
7. Maintain processor contracts, encryption, role-based access, audit trails, breach response and periodic security reviews.
8. Apply appropriate parental/guardian consent controls when processing children's data.

Use separate retention schedules for clinical records, operational metadata, security logs and optional audio recordings. Clinical retention requirements must be checked against applicable healthcare and other laws rather than applying one blanket deletion period.

**DPDP timing:** The DPDP Rules, 2025 were notified in November 2025 with phased commencement. As of November 28, 2026, several substantive provisions and rules are scheduled to commence 18 months after publication, in May 2027. Build toward full compliance now rather than waiting for commencement. Obtain legal review of the applicable commencement notifications and sector-specific obligations before launch.

## 4. Top three production risks

### Risk 1 — Unsafe or contextually incorrect health responses

**Examples:** Hallucinated wellness advice, missed red flags, wrong member context or an unsafe semantic-cache false hit.

**Controls:** Deterministic safety gates, member-data isolation, grounding, tool authorisation, conservative cache eligibility and human escalation.

**Monitor:** Red-flag recall, unsafe-answer rate, hallucination/faithfulness evaluations, cache false-hit rate, escalation rate and clinical incident reports.

### Risk 2 — Health-data exposure or misuse

**Examples:** Patient information appearing in Langfuse traces, audio retained without appropriate consent, cross-member cache leakage or excessive employee access.

**Controls:** Data minimisation, pseudonymisation, encryption, access controls, redaction, short retention and processor governance.

**Monitor:** PII/PHI leakage scans, access anomalies, retention/deletion failures, consent-withdrawal completion and security incidents.

### Risk 3 — Reliability, latency and cost at scale

**Examples:** Model provider outages, STT/TTS delays, booking-tool failures, traffic spikes, retries causing excessive costs or fallback providers failing together.

**Controls:** Multi-provider routing, circuit breakers, bounded retries, queues, deterministic booking workflows, autoscaling and graceful handoff.

**Monitor:** p50/p95/p99 latency by channel, real voice TTFA, error rates, fallback frequency, provider availability, cost per interaction, queue depth and booking success rate.

## Conclusion

Saathi should scale through controlled model routing, deterministic safety and booking workflows, carefully restricted semantic caching, and privacy-first telemetry. Cloud Run is the pragmatic initial deployment choice, with managed Vertex AI services and Agent Engine introduced where their capabilities justify the cost.

The 15-million-interaction target should be accepted only after load tests, real voice latency measurements, independent safety evaluations, cache false-hit validation, privacy reviews and disaster-recovery testing.
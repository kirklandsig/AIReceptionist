# AI Receptionist — Documentation

An open-source, high-fidelity AI phone receptionist built on the **OpenAI Realtime API** (speech-to-speech) and the **LiveKit Agents SDK** (Python). Designed for small businesses — dental offices, law firms, medical clinics, and more — that need reliable inbound call handling with FAQ answering, call transfers, and message taking.

---

## Why AI Receptionist?

Traditional IVR systems frustrate callers with rigid menus. Human receptionists are expensive and unavailable 24/7. AI Receptionist bridges the gap:

- **Natural conversation** — powered by OpenAI's speech-to-speech Realtime API, callers interact with a human-sounding voice, not a robotic menu.
- **Config-driven** — every aspect of the receptionist's behavior (greeting, personality, hours, FAQs, routing) is defined in a single YAML file. No code changes needed.
- **Multi-business** — run one deployment that serves multiple businesses, each with its own configuration and phone number.
- **Open-source** — AGPL-3.0 licensed, extensible, and built on well-supported foundations (LiveKit, OpenAI, Pydantic).

---

## Documentation Map

| Document | Description |
|----------|-------------|
| [Architecture](architecture.md) | How the system works end-to-end: call flow, component responsibilities, data model, and design decisions. |
| [Configuration Reference](configuration-reference.md) | Complete reference for the YAML business configuration file — every field, every validation rule, every default. |
| [ChatGPT OAuth Setup](chatgpt-oauth-setup.md) | **Deprecated / no longer functional.** This path used a ChatGPT/Codex login token for OpenAI Realtime. The GA Realtime API no longer accepts ChatGPT/Codex OAuth tokens — use a standard OpenAI API key (`sk-...`) instead. Kept for historical reference only. |
| [Deployment Guide](deployment-guide.md) | Step-by-step instructions for deploying with LiveKit Cloud or self-hosted LiveKit, including SIP trunk setup with Twilio and Telnyx. |
| [Telephony Setup](telephony-setup.md) | Trade-offs between porting your number to a SIP trunk provider (Path A), bringing your own carrier via BYOC (Path B), and keeping a copper landline via an FXS gateway + on-prem PBX (Path C). |
| [RingCentral + Twilio Setup](ringcentral-setup.md) | Reception-group deployment using a Twilio DID as the RingCentral external member and LiveKit SIP bridge. |
| [Development Guide](development-guide.md) | Local development setup, running tests, code organization, and contribution guidelines. |
| [Function Tools Reference](function-tools-reference.md) | Detailed reference for each agent function tool: `lookup_faq`, `transfer_call`, `take_message`, `get_business_hours`, calendar booking, intake tools, and info packets. |
| [Intake Setup](intakes-setup.md) | Configure structured new-client intakes by phone, including per-case-type question scripts, Spanish-language calls, intake email delivery, and optional post-intake packet emails. |
| [Troubleshooting](troubleshooting.md) | Common issues, error messages, and their solutions. |
| [Multi-Business Setup](multi-business-setup.md) | How to run a single deployment that handles calls for multiple businesses with different phone numbers and configurations. |

---

## Quick Start

```bash
# 1. Clone the repository
git clone https://github.com/your-org/ai-receptionist.git
cd ai-receptionist

# 2. Create and activate a virtual environment
python -m venv .venv
source .venv/bin/activate        # Linux/macOS
.venv\Scripts\activate           # Windows

# 3. Install dependencies
pip install -e .

# 4. Configure environment variables
cp .env.example .env
# Edit .env with your LiveKit and OpenAI credentials

# 5. Create your business config
cp config/businesses/example-dental.yaml config/businesses/my-business.yaml
# Edit my-business.yaml to match your business

# 6. Run the agent in development mode
python -m receptionist.agent dev
```

See the [Deployment Guide](deployment-guide.md) for production setup and the [Configuration Reference](configuration-reference.md) for full config details.

---

## Technology Stack

| Component | Technology | Role |
|-----------|-----------|------|
| Voice AI | OpenAI Realtime API | Speech-to-speech conversation (no separate STT/TTS) |
| Agent Framework | LiveKit Agents SDK (Python) | Agent lifecycle, session management, SIP integration |
| Noise Cancellation | LiveKit Noise Cancellation Plugin | BVCTelephony (SIP) / BVC (WebRTC) noise suppression |
| Configuration | Pydantic + PyYAML | Typed config models with validation |
| Transport | LiveKit Server + SIP | WebRTC-based media transport with PSTN bridging |
| SIP Trunking | Twilio / Telnyx | Connects PSTN phone numbers to LiveKit |

---

## Cost Estimate

| Component | Cost | Notes |
|-----------|------|-------|
| OpenAI Realtime API | ~$0.20-0.30/min | Speech-to-speech model usage |
| SIP Trunking | ~$0.01-0.02/min | Twilio or Telnyx per-minute rates |
| LiveKit Cloud | Varies | Free tier available; pay-as-you-go beyond that |
| **Typical dental office** | **~$450/month** | 30 calls/day, 2 min average call duration |

---

## Requirements

- **Python 3.11+** (tested on 3.14.2, Windows 11)
- **LiveKit Server** — Cloud account or self-hosted instance
- **OpenAI auth** — an OpenAI API key (`sk-...`) with Realtime API access. (The former [ChatGPT OAuth](chatgpt-oauth-setup.md) path through Codex CLI is deprecated and no longer works with the GA Realtime API.)
- **SIP Trunk** — Twilio or Telnyx account for phone number connectivity

---

## Project Structure

```
AIReceptionist/
├── README.md                         # Project readme
├── pyproject.toml                    # Build config and dependencies
├── .env.example                      # Environment variable template
├── receptionist/
│   ├── __init__.py
│   ├── agent.py                      # Core agent logic and entry point
│   ├── config.py                     # Pydantic configuration models
│   ├── prompts.py                    # System prompt construction
│   ├── lifecycle.py                  # Per-call finalization
│   ├── info_packets.py               # Caller-facing packet email helper
│   ├── model_check.py                # Daily OpenAI model check
│   ├── messaging/                    # Message delivery channels
│   ├── email/                        # Email senders/templates
│   ├── booking/                      # Calendar booking
│   ├── intakes/                      # Structured intake models + storage
│   ├── recording/                    # Recording helpers
│   ├── retention/                    # Retention sweeper
│   └── transcript/                   # Transcript capture/writing
├── config/businesses/
│   └── example-dental.yaml           # Example business configuration
└── tests/                            # Test suite
    ├── test_config.py                # Config model tests
    ├── test_prompts.py               # Prompt generation tests
    ├── messaging/                    # Message channel tests
    ├── email/                        # Email tests
    ├── booking/                      # Calendar tests
    └── transcript/                   # Transcript tests
```

---

## License

This project is open-source. See the LICENSE file in the repository root for details.

---

## Getting Help

- **Issues**: Open a GitHub issue for bugs or feature requests.
- **Discussions**: Use GitHub Discussions for questions and ideas.
- **Contributing**: See the [Development Guide](development-guide.md) for contribution guidelines.

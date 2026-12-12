---
framework_version: 1.2.0
---

# Candidate Profile

<!-- Populated by /setup (Path B, CV import from documents/cv/Kumar_Natrajan_CV.pdf) on 2026-12-12 -->

## Identity
- **Name:** Kumar Natrajan
- **Location:** Dubai, UAE
- **Phone:** +971 55 904 6061 (UAE); +91 88406 31566 (India)
- **Email:** natrajan@iitkalumni.org
- **LinkedIn:** https://linkedin.com/in/kumarna23
- **GitHub:** https://github.com/natrajankumar07-art
- **Portfolio:** https://kumar-natrajan-ai-transformation-strategy.b12sites.com
- **Status:** Employed at Arnifi (Dubai) and actively exploring strategic opportunities; 30-day notice period
- **Constraints:** Based in Dubai. Open to Dubai/Abu Dhabi, Saudi Arabia, India and international relocation; open to remote, hybrid and on-site work. Remote roles are judged on their eligible hiring locations, not the word "remote".

### Work authorization
<!-- One entry per country you apply in, always naming the country, entries separated by "; ".
"Denmark: citizen, no sponsorship needed" skips the Eligibility Gate for postings in Denmark only.
Otherwise give your permit and your answer to "Will you now or in the future require visa sponsorship?",
for example "United Kingdom: Graduate visa until 2027-06, requires sponsorship". Read by the Eligibility
Gate in 04-job-evaluation.md; /setup asks. -->
- **Work authorization:** India: citizen, no sponsorship needed; United Arab Emirates: employment visa sponsored by current employer (expiry not yet confirmed), a new employer must arrange new employment-visa sponsorship; Saudi Arabia: requires sponsorship; United States: requires sponsorship; United Kingdom: requires sponsorship; European Union / EEA and Switzerland: requires sponsorship; Singapore: requires sponsorship; Canada: requires sponsorship; Hong Kong: requires sponsorship; Australia: requires sponsorship; any other country: requires sponsorship. No other citizenship or permanent residency.

### Languages
<!-- Every language you can work in professionally, with your honest level. Used by the
Language Gate in 04-job-evaluation.md and by job-scraper/search-queries.md's query-language
generation. Omit any language you don't actually work in - an undeclared language is treated as
a hard no, not a gap to smooth over. -->

| Language | Level | Notes |
|----------|-------|-------|
| English | Professional fluency | Working language for all professional roles |
| Hindi | Native | |

Arabic is **not** declared: a Gulf posting that requires Arabic as a job condition fails the Language Gate; "Arabic is a plus" is only a gap.

## Education

| Degree | Period | Institution | Key Topics |
|--------|--------|-------------|------------|
| MBA, General Management | Jul 2023 - Jul 2025 | Indian Institute of Technology (IIT) Kanpur, Kanpur, India | Selected (from 160+ candidates) for IIT Kanpur's international joint MBA program in the United States, with a USD 6,500 scholarship. Capstone: Automated Derivatives Strategy Advisor |
| B.Tech, Electrical Engineering | Jul 2017 - Jun 2021 | Punjab Engineering College (PEC), Chandigarh, India | Engineering foundation |

Also: offer of admission from Johns Hopkins University for the MS in Engineering Management (MSEM). This is an admission offer, not a degree.

## Professional Experience

### Manager, Founder's Office & Strategic Direction | AI Transformation - Arnifi (Jul 2025 - Present)
Dubai, UAE. Arnifi is an AI-powered global business-setup, compliance and EOR platform serving 1,100+ companies across 10+ jurisdictions.
- **Business strategy & transformation:** works with founders and clients on business and technology-enabled transformation; evaluates business models, revenue models and market-entry economics across the UAE, Saudi Arabia, USA and India; manages revenue, pipeline, CAC, conversion and retention metrics.
- **AI opportunity identification & implementation:** assesses commercial and operational workflows to find AI and automation opportunities, prioritizes use cases and turns them into implementation plans.
- **Product discovery & execution:** converts business problems into product concepts, requirements and workflows, and coordinates with developers and stakeholders on implementation.
- Selected founder-facing advisory and venture engagements within the Arnifi role:
  - **Simplifi-IQ** (UAE/KSA technology consultancy): worked with its co-founder to turn client business problems into AI- and automation-enabled solutions.
  - **SimpliFinance** (WhatsApp-enabled finance-function platform): contributed to UAE market entry and GTM strategy (ICP, segmentation, positioning, value proposition, SME commercialization plan); defined product requirements and workflows for accounting, VAT, reporting and BI with developers.
  - **Khidmat** (venture building): shaped the business model and technology-enabled care-services concept for a venture with MOHRE-licensed Tadbeer centres, built on trust, transparency and process simplification.

### Summer Management Trainee (MBA Internship) - Voltas (UMPESL) (May 2024 - Jul 2024)
Shahjahanpur, India
- Ran a field diagnostic of sales and after-sales funnels in Tier-2/3 consumer-durables markets, mapping end-to-end processes and interviewing 25+ customers to find revenue-leakage points.
- Supported sales forecasting with trend and seasonality analysis.

### Manager - Services - Schneider Electric (Jun 2021 - Jun 2023)
The B.Tech finished in the first half of June 2021 and the candidate joined Schneider Electric full-time in the second half of June 2021 (confirmed 2026-12-12), so there is no overlap.
Gurugram, India
- Generated USD 2.5M in net revenue and beat sales targets by 15.6%, directing complex service projects end to end through sales strategy, client acquisition and cross-functional coordination.
- Led a team of 7-8 engineers with full delivery accountability; managed enterprise accounts across India, Singapore and Malaysia at 95% within-SLA resolution.
- Removed workflow inefficiencies to reduce service turnaround time.
- Employee of the Year for revenue contribution (Jan 2023).

### Pre-Sales Engineering Intern - Schneider Electric (Feb 2020 - Jul 2020)
Gurugram, India
- Broke down RFPs and cost components, improving cost-estimation accuracy by 25% on competitive bids.

## Independent Projects

**Accuracy rule (from the candidate):** always keep the distinction between prototypes, internally tested betas and products deployed to real customers. Never describe any of these as live, in production, used by customers or validated beyond the status stated below.

- **FRBSM - AI Copilot for Bank Balance-Sheet Management & Regulatory Reporting** (Jun 2026 - Jul 2026). *Status: independent prototype on synthetic data, with demo deployment.* Defined product and architecture; implementation was AI-directed with Claude Code and ChatGPT (confirmed by the candidate 2026-12-12) and reviewed and tested at each stage; the project website was built on the B12 platform. Deterministic Python engines compute every regulatory figure (LCR, NSFR, capital ratios, stress results) and the LLM only interprets and orchestrates: no reported number is model-generated. Governance in the architecture: 15 typed, read-only tools in one schema-validated registry (Anthropic tool-use API), no execution path for AI output without human review, a reasoning timeline showing each step's evidence, and SHA-256 hashing of engine inputs and outputs. Delivered in eight validated epics: FastAPI backend (55 routes, 9 domains), React frontend, 65-table PostgreSQL schema, 531 passing unit tests. Demo + GitHub links on CV.
- **FUND-OS - AI-Assisted Fund Administration & Investor Operations Platform for Private Markets** (2026 - Present). *Status: clickable prototype of the fund-administrator workspace on synthetic data (built with Emergent). The Copilot is scripted with no live AI model; no live transactions or validated fund accounting are claimed.* Framed fragmented private-markets operations as one platform problem, mapping fund, commitment, capital-call, distribution and reconciliation workflows across the GP, LP and fund-administrator workspaces. Prototyped the administration workbench: capital calls from draft through approval to simulated completion, distributions, reconciliation and exception management, and an audit history. Designed operational-risk controls (maker-checker approval that blocks self-approval; exception flags such as overdue KYC and unverified bank-instruction changes) and scoped a Copilot for AI-assisted exception triage. Website + Admin Workbench links on CV.
- **Private Equity Agentic AI - Agentic AI Platform for PE & Investment-Banking Workflows** (2026 - Present). *Status: product in development; built through AI-assisted development (Claude Code).* Designing agentic workflow orchestration for PE/IB modeling and valuation (three-statement, DCF, LBO, comparable company including precedent transactions, M&A accretion/dilution) with capability routing, planning, execution and validation stages. Set the governance rule that a pinned, SHA-256-verified calculation engine computes every figure while the AI layer only routes, collects inputs and reports, with validation gates, audit trails and a human decision gate.
- **TalentIQ - AI-Powered Talent Intelligence Platform** (2026 - Present). *Status: working web-platform beta, internally tested and being prepared for its first external users; built through AI-assisted development (Claude Code, B12); AI matching and introduction agents are at prototype stage.* AI-enabled recruitment workflows built on capability-based profiles and consent-driven discovery. Candidate and employer journeys: CV processing, profile completeness, granular consent, capability briefs, search of opted-in profiles, shortlisting and introduction requests, with hiring decisions kept human-led. Architected on Supabase (data models, authentication, database policies); end-to-end journeys validated with automated tests. Website link on CV.
- **Integrated Three-Statement + DCF Valuation Plugin for Claude** (Jun 2026). Packaged an integrated three-statement forecast, scenario switch and DCF/WACC valuation layer as a reusable Claude skill, with balance checks that must hold every period. GitHub link on CV.
- **Automated Derivatives Strategy Advisor - MBA Capstone** (May 2024 - Aug 2024). AI-powered decision-support tool on Zerodha Kite APIs: market-regime classification (open interest, put-call ratio, India VIX), a 15+ strategy playbook, and automated payoff modeling with risk controls.

## Technical Skills

### Strategy, Business & Domain
- **AI Strategy & Transformation:** opportunity assessment, prioritization, adoption roadmaps, workflow redesign
- **Enterprise AI & Agentic Systems:** LLM applications, agentic workflows, orchestration, tool integration
- **AI Governance & Responsible AI:** human-in-the-loop controls, auditability, validation, architectural guardrails
- **Business & Operating Model Transformation:** business-model design, process and commercial transformation
- **Product & Strategic Execution:** discovery and requirements, stakeholder management, cross-functional delivery
- **Commercial Strategy & Market Entry:** GTM, ICP, positioning, revenue, pipeline and CAC management

### Domain Expertise
- Financial services & FinTech: banking operations, regulatory reporting (LCR, NSFR, capital ratios, stress testing), fund administration / private-markets operations, PE/IB valuation (three-statement, DCF, LBO, comps, accretion/dilution)
- UAE/GCC business setup, compliance and market entry (UAE, KSA, USA, India)
- Enterprise B2B services (energy management / electrical, Schneider Electric)

### Programming & Technical
- **Claude / Anthropic API, Claude Code** (hands-on): agentic workflow design, tool-use, API integration
- **Working knowledge:** Python, FastAPI, React, PostgreSQL, Supabase, GitHub Actions CI
- Note: the candidate directs and reviews AI-assisted implementation. Do not present them as a software engineer or ML engineer.

### Software & Tools
- Claude Code, Anthropic API, Emergent, B12, Supabase, Zerodha Kite API, Salesforce CRM, Microsoft Office

### Certifications
- Google Project Management
- Lean Six Sigma Green Belt (KPMG)
- Salesforce Sales Operations
- Corporate Finance Fundamentals (CFI)

## Publications
None.

## Awards
- Employee of the Year for revenue contribution - Schneider Electric (Jan 2023)
- Selected from 160+ candidates for IIT Kanpur's international joint MBA program in the United States, with a USD 6,500 scholarship
- Offer of admission, MS in Engineering Management - Johns Hopkins University

## References
Not yet provided. To be added later when required.

Available upon request.

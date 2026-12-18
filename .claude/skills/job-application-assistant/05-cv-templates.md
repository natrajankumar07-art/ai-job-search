---
framework_version: 1.4.14
---

# CV Templates and Tailoring Guide

<!-- SETUP: Profile statements and section ordering are personalized by running /setup -->

## Template: LaTeX moderncv (Banking Style)

All CVs use the moderncv LaTeX package with the "banking" style and "blue" color scheme.

**Output file:** `cv/main_<company>_<role>.tex`
**Compile with:** **lualatex** on MiKTeX/TeX Live. pdflatex often fails on modern MiKTeX installs with `fontawesome5` font-expansion errors; lualatex handles the same sources cleanly.
**Master reference:** `cv/main_example.tex` (comprehensive CV with all competencies, experience, and achievements - use as source when building targeted CVs)

### Compile command

```bash
cd cv && lualatex -interaction=nonstopmode main_<company>_<role>.tex
```

Expected output: `Output written on main_<company>_<role>.pdf (2 pages, ...)`, or `(1 page, ...)` under the one-page exception in **Page count** below. Any other page count is a failure that must be fixed before presenting to the user.

### Missing LaTeX packages

A compile that stops on ``! LaTeX Error: File `<file>' not found`` (a `.sty` or `.cls`) usually means the TeX install lacks a package, which is normal on minimal installs such as TinyTeX. Install it rather than rewriting the source to avoid it: `tlmgr search --global --file /<file>` (the exact file name from the error) names the package that ships it, then `tlmgr install <package>` and re-compile. MiKTeX has no `tlmgr`: with `[MPM]AutoInstall=1` (see SETUP.md) it installs the package during the compile; otherwise `mpm --install=<package>`. Exceptions:

- **The search succeeds but finds nothing:** the name is misspelled, or the file is local (a class or style that belongs next to the source, such as `cover.cls`). Fix the source or the working directory.
- **The install cannot run:** `tlmgr` is disabled (distribution-packaged TeX Live), cannot reach its repository, or needs root (BasicTeX/MacTeX, system-wide TeX Live), or `mpm` needs admin rights. Never run `sudo`. Tell the user the exact install command, or the distribution package that ships the file, and wait.

## Document Structure

```latex
\documentclass[11pt,a4paper,sans]{moderncv}
\moderncvstyle{banking}
\moderncvcolor{blue}

% Force the name and section headings to render in moderncv blue (color1).
% Default banking leaves them black: moderncvstylebanking.sty's \colorlet
% copies (not aliases) the pre-scheme accent colour, so the name colours are
% frozen before \moderncvcolor runs. Re-let them after. \namefont is the hook
% every name-style macro routes through, so this also works on moderncv 2.3.1
% (Debian/Ubuntu apt), which has no \firstnamestyle/\lastnamestyle at all.
\renewcommand*{\namefont}{\fontsize{34}{36}\bfseries\upshape}
\colorlet{firstnamecolor}{color1}
\colorlet{lastnamecolor}{color1}
\colorlet{namecolor}{color1}
\renewcommand*{\sectionstyle}[1]{{\sectionfont\color{color1}#1}}
% Banking's awesome icon set renews \labelitemi as a FontAwesome circle whose
% ToUnicode maps to U+1F7E4, so each bullet extracts as an emoji in the PDF
% text layer that ATS parsers read. Use moderncv.cls's own text bullet instead.
\renewcommand*{\labelitemi}{\strut\textcolor{color1}{\large\rmfamily\textbullet}}
% Banking's contact icons are FontAwesome glyphs that reach the PDF text layer
% as names ("MOBILE-ANDROID-ALT", an envelope symbol), so an ATS reads them in
% front of the number and the address. Blank them: the contact line then
% extracts as plain text. \def, not \renewcommand, so a moderncv version that
% names these symbols differently still compiles.
\def\mobilephonesymbol{}
\def\fixedphonesymbol{}
\def\faxphonesymbol{}
\def\emailsymbol{}

\usepackage[utf8]{inputenc}
% pdflatex fallback only (the documented engine is lualatex, which skips this
% branch). Without T1 font encoding pdflatex builds accented letters with
% \accent, and the PDF text layer stores them decomposed - `e` + U+0300 rather
% than U+00E8 - so an ATS keyword match on "Genève" fails while the page looks
% right. moderncv 2.5 loads T1 itself under pdflatex; 2.3.1 (Debian/Ubuntu apt)
% does not. \ifpdftex comes from iftex, which every moderncv version loads.
\ifpdftex\usepackage[T1]{fontenc}\fi
% moderncv loads hyperref itself in an \AtEndPreamble hook, so \hypersetup
% must go in an \AtEndPreamble of our own: on moderncv < 2.4 a top-level
% \usepackage{hyperref} clashes with the class's own
% \RequirePackage[unicode]{hyperref}. From 2.4.0 the class passes its options
% through \PassOptionsToPackage instead, which is what removes that clash.
\AtEndPreamble{\hypersetup{
    colorlinks=true,
    linkcolor=blue,
    filecolor=magenta,
    urlcolor=blue,
    pdftitle={Kumar Natrajan - CV},
    % Keep pdfpagemode=UseNone: this block runs after moderncv's own
    % \AtEndPreamble (moderncv.cls sets pdfpagemode there), so a FullScreen
    % value here would win and open every CV in fullscreen presentation mode.
    pdfpagemode=UseNone,
}}
\usepackage[scale=0.80]{geometry}
\usepackage{import}

% Personal data
\name{Kumar}{Natrajan}
% If you have no address to list, DELETE this whole line. \address{}{}{} fails
% with "There's no line here to end" on every moderncv version.
\address{Dubai, UAE}{}{}
\phone[mobile]{+971 55 904 6061}
\email{natrajan@iitkalumni.org}
% Print the URLs as visible text: a hyperlink's target URL is not in the PDF text layer, so an ATS sees only the link text.
% One URL per row: moderncv cannot wrap inside an \extrainfo item, so two real-length URLs on one line overflow the page.
% No GitHub (or LinkedIn) profile? Delete its row and the \\ between the two rows.
\extrainfo{\urlstyle{same}\begin{tabular}[t]{@{}c@{}}\href{https://linkedin.com/in/kumarna23}{\nolinkurl{linkedin.com/in/kumarna23}}\\\href{https://github.com/natrajankumar07-art}{\nolinkurl{github.com/natrajankumar07-art}}\end{tabular}}

\begin{document}
\makecvtitle

% 1. Profile statement (1-3 sentences, tailored per role)
% 2. Skills section
% 3. Education section
% 4. Professional Experience section
% 5. Selected Publications (if applicable)
% 6. Honors and Awards (if applicable)
% 7. References

\end{document}
```

### Color overrides

The `\renewcommand*` on `\namefont` and the three `\colorlet` lines in the preamble are required on lualatex+MiKTeX. Without them the name and section headings render in black even though `\moderncvcolor{blue}` is set, which looks inconsistent with the rest of the blue accent scheme (links, bullet markers, contact icons). The cause: `moderncvstylebanking.sty` defines the name colours with `\colorlet`, which *copies* the accent colour as it is before the scheme is applied, so the name colours are frozen to the pre-scheme value; re-assigning them with `\colorlet` after `\moderncvcolor{blue}` (as the preamble does) re-pins them to `color1`. `\namefont` is the shared hook every name-style macro routes through, so the block is version-agnostic - including moderncv 2.3.1 from Debian/Ubuntu apt, which has no `\firstnamestyle`/`\lastnamestyle` at all. Both names render bold; if you prefer regular weight, change `\bfseries` to `\mdseries` in the `\namefont` line (the weight now lives there, so it applies to the whole name). Don't drop the overrides - on most modern installs the defaults render visibly wrong.

### Spacing inside itemize lists (important)

**Do not place `\vspace{...}` between `\item` entries in an `itemize` list.** Even though the source looks symmetric, this pattern occasionally produces a noticeably oversized gap before a single item: the inter-item `\vspace` creates a paragraph break that interacts unpredictably with the list's internal `\itemsep`, so LaTeX renders one of the gaps wider than the rest. Remove the inter-item `\vspace` and let `itemize` use its native uniform spacing.

```latex
% WRONG - intermittently produces an oversized gap before one bullet
\begin{itemize}
\item \textbf{Foo}: ...
\vspace{1pt}
\item \textbf{Bar}: ...
\vspace{1pt}
\item \textbf{Baz}: ...
\end{itemize}

% RIGHT - uniform spacing using the list's native itemsep
\begin{itemize}
\item \textbf{Foo}: ...
\item \textbf{Bar}: ...
\item \textbf{Baz}: ...
\end{itemize}
```

Two related patterns are fine and should be kept:
- `\vspace{1pt}` immediately after `\section{...}` (between section heading and first item) - this is between the heading and the list, not between list items.
- `\vspace{3pt}` between top-level `\cventry` blocks in Professional Experience or Education - this gives breathing room between roles and renders consistently.

**Entries take an empty label: `\item[]{\cventry{...}}`.** Experience and Education entries sit in an `itemize` list for its indentation, and a bare `\item` prints the blue section bullet in front of every employer and degree, which also lands in the text layer as a stray `•`. `\item[]` keeps the same indentation and spacing with no bullet. Plain list items (competencies, languages, references) keep their bullets.

### Section headings must match the CV's language (important)

Section headings such as `\section{Core Competencies}`, `Professional Experience`, `Education`, `Languages`, `Publications`, `Honors and Awards`, `References` (and any others your template defines), plus the `Available upon request.` line under References, are all **literal English text baked into the template** - they do not translate themselves. Whenever the CV language (see `CV language` in the candidate profile) is not English, translate every one of these too, whatever they are, not just the body prose - a CV with a fully localized profile statement and bullets sitting under untouched English section headers reads as sloppy and inconsistent, and it's an easy thing to forget precisely because the prose translation is the obvious, visible part of the job. Worked example for Spanish: `Competencias Clave`, `Experiencia Profesional`, `Educaci\'on`, `Idiomas`, `Publicaciones`, `Distinciones y Premios`, `Referencias`, `Disponibles a solicitud.` The same rule applies for any other target language - check this explicitly during the verification pass.

## Accomplishment-Writing Standard (MANDATORY for this candidate)

Set by the candidate on 2026-12-12. Applies to every bullet in Professional Experience, Independent Projects and Achievements, in the master CV (`cv/main_example.tex`) and in every tailored CV. It is a factual-accuracy standard as much as a style one: the same claims must hold in cover letters and interview prep.

**Formula: Accomplished [X] as measured by [Y] by doing [Z].**

For every bullet:
1. **Open with a strong, specific action verb** (Generated, Led, Designed, Diagnosed, Defined, Architected, Prototyped, Reduced). Present tense for the current role, past tense for everything else.
2. **[X]: state what was accomplished, improved, built, delivered, led or enabled**, not the duty.
3. **[Y]: quantify with verified metrics only**: revenue, %, team size, scale, time, workflow count, technical scope (routes, tables, tests, tools). Metrics come from `01-candidate-profile.md` and nowhere else. Counting items the profile itself lists is fine (for example "five PE/IB analyses" when five are named); estimating is not.
4. **[Z]: explain how**: the strategy, decision, execution or technology that produced it.
5. **Prioritize business outcome, ownership and relevance to the target role** over responsibility descriptions. Order bullets in each entry strongest/most relevant first.

**Rules:**
- **Banned openers:** "Responsible for", "Worked on", "Involved in", "Assisted with", "Helped", "Participated in". Replace with the precise verb the evidence supports.
- **Ownership must be accurate.** Use "Led / Designed / Defined / Built" only where the profile shows individual ownership. Use "Contributed to", "Worked with [co-founder/team] to", or "Co-developed" for team work (for example SimpliFinance GTM is "contributed to"). For AI-assisted builds the candidate owns product and architecture and directs and tests the implementation, so say exactly that.
- **No fabrication:** never invent revenue, savings, adoption, deployment, customer or user numbers, performance improvements or technical capabilities. Company-scale facts (such as "Arnifi serves 1,100+ companies") are context, never the candidate's own impact.
- **Project status is part of the claim:** prototypes, internal betas and synthetic-data demos are never described as deployed, live, in production, adopted or commercial. Keep the status line on every project entry.
- **No metric available → concrete qualitative evidence** (scope, markets, named workflows, controls designed, who it was done with). Never a placeholder number, never "significantly", "greatly" or "substantially".
- **Concise and ATS-readable:** ideally 1-2 lines and at most 3; plain text, no tables or icons inside bullets; the posting's hard keywords where truthful (`10-echo-traps.md`).
- **Tailor the emphasis** for AI Strategy, AI Transformation, Enterprise AI, AI Product Management, Financial Services and consulting roles. Reframe emphasis, not substance (`03-writing-style.md` rule 6).
- **Core Competencies are exempt:** they stay as keyword lists for ATS matching. The standard governs accomplishment bullets.

**Worked examples (from this candidate's verified record):**
- Weak: "Managed services operations and led a team of engineers."
  Strong: "Led a 7-8-engineer team with full delivery accountability, sustaining 95% within-SLA resolution across enterprise accounts in India, Singapore and Malaysia."
- Weak: "Worked on an AI copilot for banking operations."
  Strong: "Designed an AI copilot prototype for bank balance-sheet management and regulatory reporting in which deterministic Python engines compute every LCR, NSFR, capital and stress figure, so no reported number is model-generated."

**Audit classes (use when reviewing any CV against this standard):**
- **Strong:** clear action, the candidate's own contribution, and a measurable or concrete outcome. Keep.
- **Improve:** a specific contribution exists but the business value or result is unclear. Sharpen X or Z from the profile. If Y needs data the profile lacks, keep the bullet honest and ask the candidate for the metric; never fill the gap.
- **Rewrite:** a generic responsibility or activity with no accomplishment. Rebuild it from profile facts, merge it into a stronger bullet, or anchor it to a concrete instance.

**Source fidelity when condensing:** shortening a bullet must not drop the qualifiers that carry its value or honesty (the problem it solved, "on competitive bids", "AI-powered", "value proposition", ownership words such as "contributed to" and "with its co-founder"). Compare against `01-candidate-profile.md` after every trim. Keep one engagement per bullet: don't merge unrelated engagements to save a line.

**Self-check before compiling (part of the Verification Checklist):** for each bullet, can you point to X, Y (or the qualitative evidence) and Z, and to the line in `01-candidate-profile.md` that supports each? Does it start with a verb, avoid every banned opener, and state the ownership and project status honestly? If not, rewrite it.

## Section-by-Section Tailoring

### Profile Statement / Elevator Pitch (Best Practice)
This is the most important section to customize. It appears right after `\makecvtitle`.

Write 5-7 lines that function as an "elevator pitch": a concise, compelling introduction explaining why you're qualified for *this specific role*. Focus on what the employer gains from hiring you.

When the role sits outside your home domain, **lead with the domain-transfer argument** - the one or two sentences connecting your background to their problem (e.g. wave physics to radar signal processing) belong in the profile statement's opening, not buried in the cover letter. It is the strongest card a domain-changer holds; play it first.

**Create 2-3 profile statement templates for your main role types:**

<!-- SETUP: These are populated based on your background -->
**For AI Strategy / AI Transformation / Enterprise AI consulting roles:**
> AI strategy and transformation professional who turns business problems into prioritized AI opportunities, product requirements and governed implementation plans. Works with founders and clients at Arnifi (Dubai) to identify and implement AI and automation use cases across commercial and operational workflows, backed by hands-on agentic AI builds with Claude Code and the Anthropic API that put human review, auditability and deterministic calculation at the core. IIT Kanpur MBA and engineering graduate with a commercial track record of USD 2.5M in net revenue at Schneider Electric.

**For AI Product Manager roles (agentic platforms, FinTech, enterprise AI):**
> Product-minded AI strategist who takes ambiguous business problems through discovery, requirements and delivery with developers. Has defined product and architecture for AI copilots in banking regulatory reporting and private-markets fund administration (prototypes on synthetic data), with governance built in: typed read-only tools, human-review gates and verified calculation engines. Directs implementation with Claude Code. Brings founder-facing product work at Arnifi, an IIT Kanpur MBA and an engineering foundation.

**For Chief of Staff / Founder's Office / venture-building roles:**
> Founder's Office manager at Arnifi, an AI-powered business-setup and compliance platform serving 1,100+ companies, working directly with founders on business models, market entry (UAE, KSA, USA, India), revenue and CAC metrics, and AI-enabled transformation. Has shaped GTM and product for ventures including SimpliFinance and Khidmat. Commercially proven (USD 2.5M net revenue, Employee of the Year at Schneider Electric) and comfortable turning ambiguity into an executed plan.

**For financial-services transformation roles (banks, PE value creation, fund administration):**
> AI and transformation professional with deep financial-services fluency: has designed an AI copilot for bank balance-sheet management and regulatory reporting (LCR, NSFR, capital, stress testing) and agentic workflows for PE/IB valuation, both governed so that deterministic, auditable engines compute every figure. Pairs this with founder-facing strategy work at Arnifi and an IIT Kanpur MBA.

**Accuracy guardrail for every statement:** project status must match `01-candidate-profile.md` (FRBSM and FUND-OS are prototypes on synthetic data, TalentIQ is an internally tested beta, PE Agentic AI is in development). Never upgrade a project to "deployed", "live", "in production" or "used by clients".

Statements labeled *[Used for: <company>_<role>]* were extracted from archived application drafts by `/setup` Path A. They are **phrasing references, never fact sources**: when drafting from one, every factual claim still comes from `01-candidate-profile.md` - a past tailored draft does not vouch for its own accuracy.

### Core Competencies / Skills Section (Best Practice)
Reorder and emphasize based on the role. Use bold category labels.

List **5-7 key competencies** in bullet format, tailored to the specific job: a bold label (the posting's term where it truthfully applies) followed by the skills, methods or tools behind it.

**Do not restate an experience bullet.** A competency line that repeats an achievement already written under Professional Experience (the same metric, project or sentence) adds length, not evidence, and makes a short CV look padded. Name the capability and let the experience section carry the proof; cite a fact here only if it appears nowhere else on the CV. If a label has nothing behind it except a fact already shown below, drop the label.

Use the posting's own core term in the matching bullet's bold label when it truthfully applies and is a hard keyword (per `10-echo-traps.md`) - ATS and skim-reading hiring managers match literally, and "MLOps" in a heading outperforms a paraphrase like "ML Deployment".

### Education
- Always include your highest degrees
- For senior roles, keep education brief (dates and titles only)
- Include thesis topics when relevant to the target role

#### In-progress qualifications must say so explicitly

**A bare year range is not enough.** An entry reading `2025–2026`, seen partway through 2026, looks like a *finished* degree, because a reader skimming a CV treats a closed range as closed. A profile statement that says "currently completing…" does not fix it: the education entry is where a reader checks the credential, so it has to stand on its own.

State completion inside the entry itself:

```latex
\item[]{\cventry{2025-2026}{[Degree], [Field]}{[Institution]}{[Location]}{}{\vspace{1pt}
In progress, expected [Month Year]. [Relevant topics]
}}
```

Any consistent form works: `In progress, expected <Month Year>.` / `Expected completion <Month Year>.` / a date field of `2025-present`.

Claiming a credential not yet held is a factual misstatement, and it is the kind discovered at transcript or reference check rather than at interview. It costs nothing to prevent. The same applies to in-progress certifications and courses.

**Check for agreement:** for a current student, the profile statement, the education entry, and any availability or work-permit note must all give the same completion date. Contradiction between them is worse than any single version.

### Professional Experience
- Rewrite bullet points to emphasize aspects most relevant to the target role
- Use 4-6 bullets for most recent role, 3-4 for previous, 2-3 for older
- **Emphasize measurable results** where possible: "Reduced processing time by X%", "Model adopted by the team"

#### Check tenure against visible output

Before finalizing, look at each role the way a stranger will: **date span versus how much work is shown.** A two-year role represented by a single project reads as low output, whether or not that is fair. The reader cannot know what filled the time, so they guess, and the guess is unflattering.

This bites hardest on **career changers** (part of the tenure went into learning the new field), on **long-cycle work** (industrial deployment, clinical or regulatory projects, research — one delivery genuinely takes quarters), and on anyone whose employer kept them on a single account or product.

Three honest fixes, in order of preference:

1. **Surface more real work.** Ask what else the period contained. There are often real secondary projects, internal tooling, or support work that never reached the CV because it felt minor. Best fix when the material exists.
2. **Make the phases within the role explicit.** If the span genuinely had stages, say so — an initial period learning the domain or supporting the team, then ownership of the named work through to delivery. A phased arc reads as a growth curve; an undifferentiated multi-year block reads as stagnation.
3. **Name what made the cycle long.** Data collection from a live environment, validation with domain experts, deployment and iteration against real output. Reviewers who know the domain accept this immediately.

**Never** pad with invented projects, and **never** quietly shorten the employment dates so the ratio looks better. Both are discoverable, and both are worse than the perception problem being solved.

**Prepare the interview answer too.** If a long span against little visible output survives these fixes, the question is coming. The candidate needs a ready two-part answer — what actually filled the time, and what the outcome was — recorded in their interview prep rather than improvised in the room.

### Handling Employment Gaps (Best Practice)
If there is a gap in your employment history:
- The gap should be explained matter-of-factly if needed
- Describe how professional development continued during the gap
- Frame as deliberate skill-building and career repositioning

### Publications
- Include Google Scholar link if applicable
- Select 3-4 most relevant publications (not always all of them)
- For non-academic roles, keep brief

### Evidence Links
Wherever the CV names a verifiable artifact - a public project, a hackathon entry, a publication - carry its link (`\href`) so a reader can verify the claim in one click. A CV whose strongest claims are checkable reads as more credible everywhere else too.

### Honors and Awards
- Keep format brief, one line each

### References
- List 2-4 references with name, title, company, and contact
- End with: "More references are available upon request."
- **Do not attach reference letters** - employers typically contact references directly

### LaTeX Special Characters (important)

Postings and profile data arrive as plain text; the CV is LaTeX. Escape these wherever they land in body text - company names, achievement bullets, skill lists:

| Character | Write | Typical trigger |
|---|---|---|
| `&` | `\&` | company names: Bang \& Olufsen, Brüel \& Kjær, H\&M |
| `%` | `\%` | quantified achievements: "cut latency by 40\%" |
| `$` | `\$` | salary and cost figures |
| `#` | `\#` | "ranked \#1", C\# |
| `_` | `\_` | file names, code identifiers |
| `~` | `\textasciitilde{}` | URLs, "approx. 5 years" tildes |
| `^` | `\textasciicircum{}` | version strings, math |

Two failure modes deserve special care:

- **`%` fails silently.** An unescaped `%` starts a LaTeX comment: the compile succeeds with zero errors, and everything after the `%` on that line vanishes from the PDF. `Cut inference latency by 40% and saved DKK 2M annually` renders as "Cut inference latency by 40" - the bullet keeps its impressive-looking fragment and loses the actual result. Quantified achievement bullets are exactly where the guidance steers you ("use numbers where possible"), so check every `%` in every bullet before compiling.
- **`&` fails loudly** inside `\cventry` (alignment-tab errors, `Missing } inserted`). The compile loop catches it, but escape employer names up front rather than debugging the compile.

Related trap: a bullet whose text begins with a literal `[` must be braced - `\item {[text]}` - or LaTeX parses the bracketed text as `\item`'s optional label and renders it clipped off the left page edge with a clean compile. The example CV's placeholder bullets are braced for exactly this reason.

## Compile-and-Inspect Loop (MANDATORY)

After writing the CV and before presenting to the user, always compile and visually inspect the PDF. Iterate until the layout is clean. Workflow:

1. Run `lualatex -interaction=nonstopmode main_<company>_<role>.tex` (a missing `.sty`/`.cls`: see **Missing LaTeX packages** above)
2. Check the output page count: must be exactly 2, or exactly 1 under the one-page exception in **Page count** below
3. Read the PDF via the Read tool and visually inspect both pages
4. Check for **orphaned entries**: a `\cventry` title line must never sit alone at the bottom of page 1 with its bullets on page 2

### Fixing common page-break problems

**Problem: entry title on page 1, bullets orphaned to page 2**
Add `\needspace{5\baselineskip}` immediately before the problematic `\cventry`:
```latex
\needspace{5\baselineskip}
\item[]{\cventry{YEAR-YEAR}{Role Title}{Organization}{Location}{}{...}}
```
Include `\usepackage{needspace}` in the preamble.

**Caveat - use `\needspace` before entries, never before `\section` headings.** A section-level `\needspace` pushes the entire section (heading plus content) to the next page whenever the request does not fit, stranding empty space above and typically *adding* a page instead of saving one. Apply it only to the individual `\cventry` that actually orphans, and only after a compile shows the orphan.

**Problem: one trailing section spills to page 3 (e.g., References alone on page 3)**
Add `\enlargethispage{2-3\baselineskip}` before a late section (e.g., before `\section{Honors and Awards}`) to stretch page 2 by a few lines. This is the standard LaTeX rescue for near-miss overflows.

**Problem: 3 pages with significant content on page 3**
Cut content — do not compress geometry or `\vspace`. See "Relevance-weighted cutting" below for the rule.

**Problem: content finishes early on page 2 (feels thin)**
Restore the highest-relevance item that was previously cut — a CV that ends mid-page 2 looks incomplete.

## ATS Parseability

Most employers run CVs through an ATS before a human sees them, and the ATS reads the PDF's embedded **text layer**, not the rendered page. A CV can pass visual inspection and still extract as garbage. After the layout passes the compile-and-inspect loop, verify the text layer:

> **Windows:** run these tools as `python`, not `python3`. A python.org install ships no `python3`, so that name reaches the Microsoft Store alias, which either exits 49 with no output (#669) or starts a separate Store Python without the packages `pip` installed (such as pypdf). `.claude/settings.json` allows both spellings.

```bash
python3 tools/verify_pdf.py cv/main_<company>_<role>.pdf --dump-text cv/main_<company>_<role>.txt
```

Extraction tries **pypdf** first (`pip install pypdf`, BSD license), then Poppler `pdftotext`. If a fallback still uses `pdftotext -layout`, it must also pass `-enc UTF-8`: Xpdf-based builds default to Latin-1, which makes every non-ASCII character in a perfectly good CV read back as a replacement character. If neither extractor is available, skip the mechanical check with a warning and rely on the visual PDF read for keyword coverage.

What to check in the extraction:

- **Contact details as literal text.** The stock template blanks its fontawesome phone and email icons, so the contact line extracts as plain text. A custom template or an older CV may still extract them as glyph names (`MOBILE-ANDROID-ALT`, `Envelope`) - harmless noise, because the actual address and number are printed beside them. The failure mode is a contact detail carried *only* by an icon or a hyperlink (a link whose visible text is a word like `LinkedIn`: the URL lives only in the link target, which is not in the text layer): invisible to an ATS. The email address, and the LinkedIn and GitHub URLs where the CV lists them, must appear as printed text.
- **No garbled output.** `(cid:NNN)` markers or `�` characters mean a font is embedded without a Unicode mapping - an ATS sees the same garbage. This shows up with unusual fonts in custom templates, not with the stock moderncv setup under lualatex.
- **Reading order.** The stock banking style is single-column, so extraction order matches visual order. Custom templates (via `/add-template`) with sidebars or multi-column layouts can interleave unrelated lines; if extraction order is scrambled, the user is trading ATS compatibility for looks and should be told.
- **Keyword coverage.** Match the posting's required/preferred terms against the extracted text, in the posting's language. Prefer the posting's exact term over a synonym when it is truthfully applicable (hard keywords only, per `10-echo-traps.md`) - ATS matching is often literal. Never add a keyword the profile does not support. `verify_pdf.py --contains` folds both sides for whitespace, Unicode normalization (NFC) and LaTeX's typographic substitutions before comparing - `'` reaches the text layer as U+2019 and `--` as U+2013, so `--contains "Master's degree"` and `--contains "2016-2024"` match what the template actually renders. The dumped `.txt` is never folded: it is the raw layer the ATS sees, which is why the date-range check below reads the dump, not `--contains`.
- **Accents intact (pdflatex fallback).** Under pdflatex without T1 font encoding the text layer stores accented letters decomposed (`e` + combining grave instead of `è`); pypdf reads that as `Gen` `eve` with a stray spacing accent, and neither form matches a typed keyword. The stock template guards this with `\ifpdftex\usepackage[T1]{fontenc}\fi`; keep the line in tailored CVs and custom templates that may be compiled with pdflatex. It is a no-op under lualatex.

### Date fields must be ASCII ranges (confirmed ATS import failure)

This one is worth knowing about because it fails **silently**. A CV that passes every other check in this section - clean extraction, no `(cid:)` markers, contact details intact, correct reading order - can still have its dates dropped on import. In a real Workday resume import, a CV built from this template lost the end date of a short contract role and failed to import **any** education entry at all, forcing manual re-entry. Nothing about the PDF or its text layer looked wrong.

Two independent causes, both easy to avoid:

1. **`--` in a `\cventry` date renders as an en-dash (U+2013), not a hyphen.** LaTeX ligatures `--` (two ASCII hyphens, U+002D) into a single en-dash glyph, so `2016--2024` reaches the PDF text layer as `2016<U+2013>2024`. Many parsers split date ranges only on an ASCII hyphen and see no range at all. Write the date argument with a **single hyphen**:

   ```latex
   \item[]{\cventry{2016-2024}{Role Title}{Organization}{Location}{}{...}}   % parses
   \item[]{\cventry{2016--2024}{Role Title}{Organization}{Location}{}{...}}  % en-dash, may not
   ```

   This applies to the **date argument only**. Keep `--` everywhere it is typographically correct in prose, for example a numeric range like `EUR 600k--1M`.

2. **A bare single year gives the parser no end date.** A short contract, mandate or internship written as `\cventry{2016}` imports as a start date with nothing to close it. Use an explicit range, with months where the role ran under a year:

   ```latex
   \item[]{\cventry{Mar 2016 - Jul 2016}{Contract Role}{Client}{Location}{}{...}}
   ```

   Where a genuine range exists, use it even when a single year would be factually accurate - a degree written `1995` is true but imports worse than `1992-1995`. Do not invent a start date you do not have; a lone graduation year is fine, just expect it to be typed in by hand.

**Cause 1 is mechanical in step 5d**: `python3 tools/verify_pdf.py cv/main_<company>_<role>.pdf --ascii-dates` scans the raw text layer for a year joined to a Unicode dash and exits 1 naming each hit with its code point (`U+2013 in 'Role Title 2016–2024'`). It deliberately reads the raw layer: the fold that lets `--contains "2016-2024"` match what the template renders maps that same en-dash back to `-`, so `--contains` can never see this. A year on either side of the dash is enough, so `Mar 2016 – Jul 2016` and `2016 – Present` are caught too; a numeric range with no year (`EUR 600k–1M`) is left alone. **Cause 2 stays a read-through check**: after extracting the text layer, confirm every experience entry shows a start *and* an end. Because both failures are silent and invisible in the PDF, the candidate otherwise discovers them only while filling in the application form.

## Page count: two, or one when the facts are thin

The CV is **2 pages** by default. It is **1 page** only when the candidate's true, relevant content cannot fill two: after every real fact from `01-candidate-profile.md`, the master CV and `CLAUDE.md` that bears on the role is in, the second page would still be more than 35% empty (the threshold at which `tools/verify_layout.py` fails a final page). Then lay the CV out on one page. **Never pad to reach 2 pages**: no restated bullets, no repeated achievements in Core Competencies, no stretched spacing and no filler sections. Never 3 pages.

A one-page CV is checked with `verify_pdf.py --pages 1`, and the Step 6 report says that the one-page exception was used and why (for example "7 years, two roles: true content fills about 1.1 pages"). If the CV overflows one page by a little, prefer the relevance-weighted cuts below to a near-empty second page.

## Page Budget - Two-Page CV

A two-page CV **must** fit on exactly 2 pages when compiled. Use these content limits as a guide:

| Section | Max budget |
|---------|-----------|
| Profile statement | 3-4 lines |
| Skills | 5 items, each 1-2 lines |
| Most recent role | 4-5 bullets |
| Previous role | 2-3 bullets |
| Older roles | 2 bullets (1 line each) |
| Education | 2-3 entries |
| Publications | 2-3 entries |
| Awards | 3 entries, single line each |
| References | "Available upon request." (single line) |

**If in doubt, cut rather than squeeze.** Reducing `\vspace` or geometry scale to force-fit content makes the CV look cramped.

## Relevance-weighted cutting (the right way to shrink a CV)

**Cut by signal, not by section.** Static priority lists ("remove oldest education first, then shorten the earliest role...") are wrong when a relevant "lower-priority" item is competing with an irrelevant "higher-priority" item. An older-role bullet that speaks directly to the posting is worth more than a recent-role bullet that does not.

For every candidate line, score three things:

1. **Relevance to THIS posting** — does the line hit a named tool, keyword, or stated responsibility in the job ad?
2. **Uniqueness** — is it the only place this claim appears, or is it duplicated elsewhere in the CV?
3. **Narrative load** — does the cover letter depend on it? If cutting the line would force you to rewrite a cover-letter paragraph, it is load-bearing.

Cut the lowest-total-score line first, regardless of which section it sits in.

### Practical order of cuts (easiest → last resort)

1. **Redundancy.** If an achievement appears in both Core Competencies AND a role bullet, the Core Competencies version is usually the cleaner cut (the experience bullet is more concrete evidence).
2. **Profile-statement fluff.** A sentence that just restates what Publications or Skills will show. ("Peer-reviewed publications on X..." is already a Publications entry — profile can claim it once and stop.)
3. **Low-relevance experience bullets.** A bullet about work that does not touch posting keywords, wherever it sits. This cuts across sections before touching the structural list.
4. **Low-relevance supporting content.** An older-role bullet that does not speak to the target role. A certification that does not touch the posting's stack. A language entry that can be condensed to one line.
5. **Low-relevance publications.** Keep 1-2 publications that best match the posting. Cut the rest before touching experience bullets.
6. **Last-resort structural cuts.** Oldest education entry, tightening an older role to 2 bullets, collapsing Certifications into a single line. These only happen if the relevance-weighted cuts above have already been exhausted.

### Pitfalls to avoid

- Do not mechanically cut from the bottom of a static section list without checking relevance. "Cut the oldest role first" is wrong if that role is literally about the skill the posting asks for.
- Do not cut the one concrete example the cover letter leans on. Relevance is measured against the cover letter you wrote, not just the job posting — interviewers will have read both.
- Do not cut to fit if the fit is borderline (2.02 pages). Prefer `\enlargethispage{2-3\baselineskip}` on a late section for near-misses; reserve content cuts for genuine overflow (content on page 3 that is more than a single trailing section).

## Recommended Section Order

The section order varies by role type:

**For technical / data science / ML roles:**
1. Profile statement / elevator pitch
2. Core competencies / Skills
3. Professional Experience (reverse chronological)
4. Education (reverse chronological)
5. Languages
6. Publications & Awards
7. References

**For domain-specific / specialist roles:**
1. Profile statement / elevator pitch
2. Core competencies / Skills
3. Education (reverse chronological) - credentials are a key qualifier
4. Professional Experience (reverse chronological)
5. Publications & Awards
6. References

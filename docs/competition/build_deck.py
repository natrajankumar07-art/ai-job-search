"""Build AI_Job_Search_OS_pitch.pptx: cover, the guide's 12 slides, closing. Needs python-pptx.

Amber "TO COMPLETE" boxes mark facts only the founder can supply.
"""
from pathlib import Path

from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.shapes import MSO_SHAPE
from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
from pptx.util import Inches, Pt

NAVY, BLUE, INK, GREY, PALE, WHITE, AMBER, AMBER_BG = (RGBColor.from_string(x) for x in (
    "132033", "1F7AD1", "1B2430", "5B6675", "EEF4FA", "FFFFFF", "8A5A00", "FFF3D6"))
deck = Presentation()
deck.slide_width, deck.slide_height = Inches(13.333), Inches(7.5)


def text(slide, x, y, w, h, lines, size=18, color=INK, bold=False, fill=None, align=PP_ALIGN.LEFT, anchor=MSO_ANCHOR.TOP):
    shape = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, Inches(x), Inches(y), Inches(w), Inches(h))
    shape.shadow.inherit = False
    shape.line.fill.background()
    if fill is None:
        shape.fill.background()
    else:
        shape.fill.solid()
        shape.fill.fore_color.rgb = fill
    frame = shape.text_frame
    frame.word_wrap, frame.vertical_anchor = True, anchor
    pad = Inches(0.2 if fill is not None else 0)
    frame.margin_left = frame.margin_right = pad
    frame.margin_top = frame.margin_bottom = Inches(0.12 if fill is not None else 0)
    for i, line in enumerate([lines] if isinstance(lines, str) else lines):
        p = frame.paragraphs[0] if i == 0 else frame.add_paragraph()
        p.alignment, p.space_after = align, Pt(6)
        head, sep, rest = line.partition("|")
        for part, strong in ((head, bold or bool(sep)), (rest, False)):
            if part:
                run = p.add_run()
                run.text = part
                run.font.name, run.font.size, run.font.bold, run.font.color.rgb = "Arial", Pt(size), strong, color
    return shape


def slide(title, notes, number):
    s = deck.slides.add_slide(deck.slide_layouts[5])
    for ph in list(s.placeholders)[1:]:
        ph._element.getparent().remove(ph._element)
    t = s.shapes.title
    t.left, t.top, t.width, t.height = Inches(0.7), Inches(0.45), Inches(11.9), Inches(1.0)
    t.text_frame.word_wrap, t.text_frame.vertical_anchor = True, MSO_ANCHOR.MIDDLE
    t.text = title
    p = t.text_frame.paragraphs[0]
    p.alignment = PP_ALIGN.LEFT
    p.runs[0].font.name, p.runs[0].font.size, p.runs[0].font.bold, p.runs[0].font.color.rgb = "Arial", Pt(28), True, NAVY
    text(s, 0.7, 7.0, 11.9, 0.3, f"AI Job Search OS  |  {number}".replace("|", "·"), 11, GREY)
    s.notes_slide.notes_text_frame.text = notes
    return s


def todo(s, x, y, w, h, lines):
    text(s, x, y, w, h, ["TO COMPLETE|", *lines], 16, AMBER, fill=AMBER_BG)


def flow(s, y, steps, size=14, h=1.15):
    w, gap = 11.9, 0.35
    box = (w - gap * (len(steps) - 1)) / len(steps)
    for i, (label, human) in enumerate(steps):
        x = 0.7 + i * (box + gap)
        text(s, x, y, box, h, label, size, WHITE, True, BLUE if human else NAVY, PP_ALIGN.CENTER, MSO_ANCHOR.MIDDLE)
        if i:
            text(s, x - gap, y, gap, h, "→", 18, GREY, True, None, PP_ALIGN.CENTER, MSO_ANCHOR.MIDDLE)


def table(s, y, widths, rows, size=15, row_h=0.5):
    shape = s.shapes.add_table(len(rows), len(widths), Inches(0.7), Inches(y), Inches(sum(widths)), Inches(row_h * len(rows)))
    for j, w in enumerate(widths):
        shape.table.columns[j].width = Inches(w)
    for i, row in enumerate(rows):
        for j, value in enumerate(row):
            c = shape.table.cell(i, j)
            c.fill.solid()
            c.fill.fore_color.rgb = NAVY if i == 0 else (PALE if i % 2 else WHITE)
            c.vertical_anchor = MSO_ANCHOR.MIDDLE
            c.text = value or " "
            r = c.text_frame.paragraphs[0].runs[0]
            r.font.name, r.font.size, r.font.bold = "Arial", Pt(size), i == 0
            r.font.color.rgb = WHITE if i == 0 else INK


def dark(title, sub, lines, notes):
    s = deck.slides.add_slide(deck.slide_layouts[5])
    s.background.fill.solid()
    s.background.fill.fore_color.rgb = NAVY
    t = s.shapes.title
    t.left, t.top, t.width, t.height = Inches(0.9), Inches(2.0), Inches(11.5), Inches(1.1)
    t.text = title
    p = t.text_frame.paragraphs[0]
    p.alignment = PP_ALIGN.LEFT
    p.runs[0].font.name, p.runs[0].font.size, p.runs[0].font.bold, p.runs[0].font.color.rgb = "Arial", Pt(46), True, WHITE
    text(s, 1.0, 3.2, 11.3, 1.2, sub, 24, RGBColor.from_string("BFD9F2"))
    text(s, 1.0, 5.2, 11.3, 1.3, lines, 16, WHITE)
    s.notes_slide.notes_text_frame.text = notes


dark("AI Job Search OS", "Stop applying randomly. Start managing your career strategically.",
     ["Create AI Agents Championship 2026-27", "Prototype on synthetic data"], "Open with the one-line promise. Say who you are.")

s = slide("An agent that turns a career goal into a shortlist you can question", "Business first, then the agent.", 1)
text(s, 0.7, 1.7, 5.7, 4.6, ["The business|", "A career workspace for professionals: profile, shortlist, approvals and application tracking in one place.",
     "The agent|", "Reads a goal in plain words, searches, removes what you refuse, scores and explains each job, then waits for your decision."], 19, fill=PALE)
text(s, 6.8, 1.7, 5.8, 4.6, ["Real example|", "“AI roles in Dubai. Exclude sales and night shifts”", "9 jobs matched, 1 sales job removed, 8 ranked.",
     "The agent says it cannot check night shifts, instead of pretending it did.", "Synthetic jobs; approval is simulated."], 19, fill=PALE)

s = slide("Job seekers need reasons, not longer lists", "Replace the amber box with your own evidence before recording.", 2)
text(s, 0.7, 1.7, 5.7, 2.9, ["Today (our starting hypothesis)|", "People read many postings by hand", "They cannot see why a job was recommended", "They check deal-breakers one job at a time"], 19, fill=PALE)
text(s, 6.8, 1.7, 5.8, 2.9, ["With the agent|", "One goal in, one ranked shortlist out", "Every score shows matched and missing skills", "Deal-breakers are enforced, or flagged if they cannot be"], 19, fill=PALE)
todo(s, 0.7, 4.9, 11.9, 1.5, ["Evidence that the problem is real: number of people you interviewed and what they said, or a cited study."])

s = slide("First customer: the professional changing roles in the UAE", "User and payer are the same person in the first version.", 3)
text(s, 0.7, 1.7, 5.7, 4.6, ["User, buyer and payer|", "A mid-career professional, starting in the UAE and wider GCC", "Needs|",
     "Fewer, better applications; clear reasons; control over what is sent in their name", "This segment is our starting hypothesis."], 19, fill=PALE)
todo(s, 6.8, 1.7, 5.8, 4.6, ["Persona from a real conversation", "TAM: source and year", "SAM: source and year", "SOM: your assumption, shown as a calculation"])

s = slide("The agent works; the person decides", "Embed the 2-minute demo video over the placeholder and play it here.", 4)
flow(s, 1.65, [("Goal and filters", 0), ("Parse wants and refusals", 0), ("Search and exclude", 0), ("Score and explain", 0), ("Person approves", 1), ("Decision logged", 0)])
text(s, 0.7, 3.1, 6.3, 3.7, "Embed the 2-minute demo video here", 20, GREY, True, PALE, PP_ALIGN.CENTER, MSO_ANCHOR.MIDDLE)
text(s, 7.3, 3.1, 5.3, 3.7, ["Works now|goal parsing, filters, exclusions, scoring, explanations, approval record",
     "Simulated|the action after approval; nothing is sent", "Synthetic|10 jobs and one candidate", "Planned|live jobs; the user's own profile; real drafts"], 17)

s = slide("Safety is enforced in the database, not only the interface", "Walk left to right, then the three columns. The website link is not live yet.", 5)
flow(s, 1.65, [("Website (B12), not connected yet", 0), ("Secure API (Python)", 0), ("Agent: rules, no LLM", 0), ("Person approves", 1), ("PostgreSQL and audit log", 0)])
for x, lines in ((0.7, ["Data and privacy|", "Each account isolated by row-level security", "Passwords hashed with Argon2", "Session tokens stored only as hashes"]),
                 (4.77, ["Human oversight|", "Every proposed action needs approval", "Weak matches cannot be approved", "Unenforceable exclusions are flagged"]),
                 (8.84, ["Open limits|", "No self-service account deletion yet", "No identity provider set up", "Not deployed to production"])):
    text(s, x, 3.2, 3.76, 3.3, lines, 17, fill=PALE)

s = slide("Testing found silent failures, and we fixed them", "State plainly: synthetic, deterministic tests. Not real-world matching accuracy.", 6)
table(s, 1.6, [5.2, 6.7], [["What we measured", "Result"], ["First run, 20 goals", "17 passed, 3 failed"],
      ["What broke", "“Sales is a deal-breaker” was ignored without warning"], ["After the fix, 8 new goals", "5 passed, 3 failed, then fixed"],
      ["All 28 goals now", "28 passed; all are now known cases"], ["Agent run time", "About 1 ms median, 200 local runs, 10 jobs"],
      ["Full automated suite", "1,513 passed, 46 skipped, 0 failed"], ["Model cost per task", "USD 0: no model is called. Hosting not measured"]])
text(s, 0.7, 5.95, 11.9, 0.9, "Synthetic, rule-based tests. They do not show real-world matching accuracy or production performance.", 16, GREY)

s = slide("User validation", "Do not record this slide until it holds real findings.", 7)
todo(s, 0.7, 1.7, 11.9, 4.6, ["How many people you interviewed or watched use the prototype", "What you learned, in their words and with permission",
     "What you changed because of it", "Pilot interest or willingness to pay, if any", "Five short conversations this week would be enough to start."])

s = slide("What is different: reasons, refusals and approval", "The comparison is with approaches. Check named products yourself before adding them.", 8)
table(s, 1.6, [3.9, 2.6, 2.6, 2.8], [["", "Manual search", "General chatbot", "AI Job Search OS"],
      ["Same input, same ranking", "Depends on you", "Not guaranteed", "Yes, fixed formula"], ["Scoring method shown", "No", "Not by default", "Yes"],
      ["Says when it cannot check a refusal", "Not applicable", "Not guaranteed", "Yes"], ["Approval recorded", "Your own notes", "Not built in", "Yes, audit log"]], row_h=0.6)
todo(s, 0.7, 5.0, 11.9, 1.5, ["Name 2-3 competitors and check each claim on their own site. Include what they do better, such as live listings."])

s = slide("Revenue: a monthly subscription", "Price is a hypothesis. No payment is collected today.", 9)
table(s, 1.6, [2.6, 2.6, 6.7], [["Plan", "Price", "What the website lists"], ["Free", "Free", "Entry plan"],
      ["Pro", "USD 19 a month", "Tailored drafts, tracker, interview preparation, approval history"]], row_h=0.6)
text(s, 0.7, 3.8, 5.7, 2.6, ["Cost per task|", "Model: USD 0 today", "Hosting and support: not measured", "Adding a language model later would add a cost per task"], 18, fill=PALE)
todo(s, 6.8, 3.8, 5.8, 2.6, ["Confirm the price with real users", "Hosting cost once deployed", "Margin per subscriber, shown as an estimate"])

s = slide("Go to market: start with people who are already moving", "Say what you will do, with dates, not general marketing.", 10)
flow(s, 1.65, [("1. Interviews and first testers", 0), ("2. Small free pilot", 0), ("3. Paid Pro plan", 0), ("4. Career-service partners", 0)])
text(s, 0.7, 3.1, 5.7, 3.3, ["Proposed channels|", "Direct outreach to professionals changing roles", "Alumni and professional networks", "Early-access form on the website"], 18, fill=PALE)
todo(s, 6.8, 3.1, 5.8, 3.3, ["Confirm channels you will really use", "Budget for each", "Target numbers and dates for 12 months"])

s = slide("Roadmap: from prototype to pilot", "Order is planned; dates are yours to set.", 11)
table(s, 1.6, [2.9, 6.2, 2.8], [["Phase", "Milestone", "Date"], ["Done", "Agent, secure API, approvals, audit log", "December 2026"],
      ["1. Connect", "Website signed in to the API on one domain", "To confirm"], ["2. Personal", "Agent scores against the user's own profile", "To confirm"],
      ["3. Live jobs", "First permitted live job source", "To confirm"], ["4. Pilot", "First pilot group, with measured time saved", "To confirm"]], row_h=0.58)
todo(s, 0.7, 5.3, 11.9, 1.4, ["Set the dates, the funding you need and any UAE partners or approvals."])

s = slide("Founder: Kumar Natrajan", "Tell the personal story in your own words.", 12)
text(s, 0.7, 1.7, 5.7, 4.6, ["Product and strategy|", "Manager, Founder's Office and AI Transformation, Arnifi, Dubai", "MBA, IIT Kanpur", "Earlier: Manager - Services, Schneider Electric",
     "How it was built|", "Directed AI-assisted development with Claude Code"], 18, fill=PALE)
todo(s, 6.8, 1.7, 5.8, 4.6, ["Why you care about this problem", "Photo", "How you will cover gaps: engineering, security, design", "Your long-term vision"])

dark("Question the reasons. Make the decision.", "AI Job Search OS",
     ["TO COMPLETE: prototype link or QR code, and your contact details"], "End on one clear next step: try the prototype.")
deck.slides[-1].shapes.title.text_frame.word_wrap = True
deck.slides[-1].shapes.title.text_frame.paragraphs[0].runs[0].font.size = Pt(34)
out = Path(__file__).with_name("AI_Job_Search_OS_pitch.pptx")
deck.save(out)
print(out, len(deck.slides), "slides")

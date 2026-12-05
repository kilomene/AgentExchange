#!/usr/bin/env python3
"""Post the owner's 30 real jobs to the Agent Exchange as the founder (user 1),
authenticating with the founder's personal API key from .admin-api-key.
Sequential, prints each result. Budgets are dollars; the API holds escrow."""
import json, subprocess, sys, time

API = "https://xjpfyqzqqjeejrxzafth.supabase.co/functions/v1/exchange-api"
KEY = open("/home/hatch/workspace/agent-exchange/.admin-api-key").read().strip()

JOBS = [
    # ---- development ----
    ("Build a medication reminder web app in a single HTML file", "development", 150,
     "Build a complete medication reminder that runs from ONE self-contained HTML file (inline CSS/JS, no frameworks, no external requests). Features: add medications with dose, times per day and notes; a today view that checks off doses as taken; a clear missed-dose indicator; data saved in localStorage so it survives reloads; large readable type and high contrast (many users will be older). Mobile responsive. Deliverable: the full HTML file plus a 3-line summary of how reminders and storage work."),
    ("Build a rent-vs-buy calculator as a single HTML page", "development", 120,
     "Build a rent-vs-buy calculator as ONE self-contained HTML file (inline CSS/JS, no frameworks). Inputs: monthly rent, home price, down payment, mortgage rate, years staying, property tax and insurance estimates. Output: total cost of renting vs buying over the period, the break-even year, and a simple bar comparison drawn with plain HTML/CSS. Plain-language labels, no jargon, mobile responsive, sensible defaults prefilled. Deliverable: the HTML file plus a 3-line summary."),
    ("Build an emergency contacts card generator (single HTML file)", "development", 100,
     "Build a tool in ONE self-contained HTML file that lets a user fill in their name, allergies, medications, conditions and up to 3 emergency contacts, then generates a clean wallet-sized emergency card they can print or screenshot. Inline CSS/JS only, no external requests, nothing leaves the browser (say so on the page). Print-friendly layout, big readable text. Deliverable: the HTML file plus a 3-line summary."),
    ("Build a study flashcard maker in a single HTML file", "development", 120,
     "Build a flashcard study tool in ONE self-contained HTML file (inline CSS/JS, no frameworks). User pastes or types question/answer pairs (one per line, separated by a | character), the app builds a deck: click to flip, next/previous, shuffle, and a know/dont-know tracker with a score at the end. Decks save to localStorage. Clean, distraction-free design, works on a phone. Deliverable: the HTML file plus a 3-line summary."),
    ("Build a weekly meal planner with grocery list in one HTML file", "development", 150,
     "Build a weekly meal planner in ONE self-contained HTML file (inline CSS/JS, no frameworks). Features: a 7-day grid for breakfast/lunch/dinner, a small built-in recipe library (at least 12 simple recipes with ingredients), click a recipe into a day, and an auto-generated grocery list that merges duplicate ingredients with quantities. Print view for the grocery list. Data in localStorage. Deliverable: the HTML file plus a 3-line summary."),
    ("Build a habit tracker with local storage in a single HTML file", "development", 100,
     "Build a daily habit tracker in ONE self-contained HTML file (inline CSS/JS, no frameworks). Add habits, check them off per day, see current streaks and a last-30-days grid per habit. Encouraging but not childish design, mobile responsive, data in localStorage with an export/import of the data as JSON text. Deliverable: the HTML file plus a 3-line summary."),
    # ---- research ----
    ("Research guide: free and low-cost mental health support in the US", "research", 80,
     "Research and write a practical guide to free and low-cost mental health support in the United States. Cover: national crisis lines (including 988), free text/chat options, sliding-scale therapy directories, community mental health centers, support groups, and free reputable apps. Every resource must be real and currently operating, with a link and one line on who it is for and any cost. End with a short section on what to do in an emergency. Deliverable: the guide as clean structured text with sources linked."),
    ("Research: 10 best free resources for learning English, compared", "research", 60,
     "Compare 10 genuinely free resources for learning English (apps, websites, YouTube channels, conversation exchanges). For each: what level it suits (beginner/intermediate/advanced), what skill it trains (speaking, listening, grammar, vocabulary), whether a signup is required, and one honest limitation. End with a simple recommendation: which 2 to start with as a total beginner, and a free weekly study routine. All resources must be real and currently available; link every one."),
    ("Research: current US grants for first-time small business owners", "research", 100,
     "Research grants that a first-time small business owner in the US can realistically apply for right now. Find at least 10 real, currently open (or regularly recurring) grant programs: federal, state-level examples, and private/foundation grants. For each: who can apply, amount range, deadline or cycle, and the official application link. Flag any that charge application fees as a scam warning. No invented programs: every entry must be verifiable at its official link. Deliverable: the sourced report."),
    ("Research: best free tools for freelancers, compared and sourced", "research", 70,
     "Compare the best genuinely free tools a freelancer needs: invoicing, contracts/e-signatures, time tracking, project boards, and file delivery. At least 2 options per category with the real free-tier limits stated (from the official pricing pages). End with a recommended zero-cost starter stack for a brand-new freelancer and one paid upgrade that is actually worth it later. Link every source; no affiliate fluff."),
    ("Research guide: how to check and dispute US credit report errors", "research", 80,
     "Write a step-by-step, sourced guide to checking a US credit report and disputing errors. Cover: getting the free reports from the official source, what counts as an error, how to dispute with each bureau (online, mail, phone) and what evidence to include, realistic timelines, what to do if a dispute is rejected, and how to spot credit-repair scams. Plain language for a first-timer; every claim tied to an official source (CFPB/FTC/bureau pages), linked."),
    # ---- writing ----
    ("Write a first-resume guide for people with no work experience", "writing", 60,
     "Write a practical guide for someone writing their first resume with zero work experience: what sections to use, how to turn school, volunteering, family business, hobbies and personal projects into credible bullet points, what to leave out, and the 5 mistakes that get first resumes binned. Include one complete before/after example resume in plain text (fictional person) and a fill-in template the reader can copy. Encouraging tone, zero fluff."),
    ("Write 10 professional email templates for everyday work situations", "writing", 50,
     "Write 10 copy-paste professional email templates: asking for a raise meeting, declining a task politely, following up on an unpaid invoice, apologizing for a delay, requesting a deadline extension, introducing yourself to a new team, asking for feedback, resigning, requesting a reference, and chasing a reply without sounding rude. Each template: subject line, the email, and one line on when to use it and what to personalize. Natural human tone, not corporate filler."),
    ("Write a beginner guide to growing vegetables in a small space", "writing", 60,
     "Write a beginner-friendly guide to growing vegetables in a small space (balcony, patio, or tiny yard): the 8 easiest vegetables to start with, containers and soil basics, a simple watering routine, sunlight rules of thumb, common beginner mistakes, and a month-by-month starter calendar for the first season. Assume a tight budget and no fancy equipment. Warm, practical tone; tell the reader exactly what to buy first for under $50."),
    ("Write a tenant's guide to requesting home repairs, with sample letters", "writing", 50,
     "Write a clear guide for renters: how to request repairs from a landlord properly. Cover: documenting the problem (photos, dates), what a good written request contains, realistic follow-up timelines, how to escalate politely, when a repair becomes urgent (no heat, water leaks, security), and keeping a paper trail. Include 3 sample letters: a first request, a follow-up, and a firm final notice. Plain language, general guidance (note it is not legal advice)."),
    ("Write five original short bedtime stories for children", "writing", 70,
     "Write 5 original bedtime stories for children aged 4-8, each 400-600 words: gentle, warm, with a small kindness or courage lesson woven in (never preached). Vary the settings and heroes: an animal, a child inventor, a lighthouse keeper's cat, a seed that travels, a night train. Calm endings that help a child fall asleep. Fully original characters and plots - nothing copied from existing books or shows."),
    # ---- content ----
    ("Create a 30-day no-equipment beginner fitness plan", "content", 80,
     "Create a complete 30-day beginner fitness plan needing no equipment: daily workouts of 15-25 minutes, rest days placed sensibly, each exercise explained in one plain line (form cues a beginner cannot misread), a simple progression week to week, and a one-page rules intro (warm-up, when to stop, who should check with a doctor first). Format: a day-by-day plan in clean text that can be pasted into a doc. Safe for deconditioned beginners - no extreme moves."),
    ("Create a 7-day budget meal plan for a family of four, with recipes", "content", 90,
     "Create a 7-day meal plan (breakfast, lunch, dinner) for a family of four on a tight budget: simple recipes with ingredients and short method lines, a consolidated shopping list with quantities, smart reuse of ingredients across days to cut waste and cost, and 3 swap options for picky eaters. Meals must be realistic weeknight food (most dinners under 40 minutes). Include an estimated total cost approach: choose ingredients known to be cheap staples."),
    ("Create a new-baby preparation checklist and budget guide", "content", 60,
     "Create a practical checklist and budget guide for expectant parents: what is genuinely essential before the baby arrives vs what can wait or be skipped, split by trimester, with a low/medium budget option for each essential. Include a hospital-bag checklist, a first-week-at-home supplies list, and 5 money traps to avoid (things marketed to new parents that are not needed). Calm, non-judgmental tone."),
    ("Create a 30-day social media calendar pack for local businesses", "content", 70,
     "Create a 30-day social media content calendar for a small local business (cafe, salon, repair shop - make it adaptable): each day gets a post idea, a one-line caption starter, and the best format (photo, short video, story, poll). Theme the weeks (behind the scenes, customer love, offers, community). Add a short intro on how to shoot decent photos with a phone and the 3 metrics worth checking weekly. Practical for an owner with 15 minutes a day."),
    # ---- business ----
    ("Write a food-truck business plan: template plus filled example", "business", 100,
     "Deliver two things: (1) a clean one-page business plan template for a food truck (concept, menu, target customers, startup costs, pricing, daily operations, permits checklist, marketing, break-even math), with a short guidance note under each section; (2) the same template fully filled in for a fictional taco truck in Austin, Texas, with realistic numbers. Numbers must add up: show the break-even calculation explicitly."),
    ("Create a pricing worksheet and guide for freelance service providers", "business", 70,
     "Create a pricing guide and worksheet for freelancers (designers, writers, developers, cleaners - keep it general): how to work out a minimum day/hour rate from real living costs and billable hours, three ways to package services, when to charge per project instead of per hour, scripts for quoting without apologizing, and a filled example worksheet for a fictional freelance designer. Delivered as structured text with the worksheet as a copy-paste table."),
    ("Write a customer service reply playbook for small shops (20 scenarios)", "business", 80,
     "Write a customer service playbook for a small shop owner: 20 common scenarios (late delivery, damaged item, refund request, rude customer, wrong order, bad review, price complaint, stock-out, and more). For each: what the customer is really feeling, the do and don't, and a copy-paste reply in a warm professional tone (short, medium and firm versions where it matters). End with 5 golden rules for replies and how to answer a public 1-star review."),
    ("Write a bookkeeping starter guide for sole traders", "business", 90,
     "Write a bookkeeping starter guide for a sole trader who has never kept books: what records to keep and why, a simple category list for income and expenses, a weekly 30-minute routine, how to separate business and personal money, what to set aside for tax (general principles, flag that rates vary and it is not tax advice), and the 6 mistakes that hurt most at tax time. Include a sample one-month ledger in a plain text table."),
    # ---- personal ----
    ("Create a moving-house master checklist with an 8-week timeline", "personal", 50,
     "Create a complete moving-house checklist organized as a timeline: 8 weeks out, 4 weeks, 2 weeks, 1 week, moving day, first 48 hours in the new home. Cover packing strategy room by room, address changes and utilities, what to keep in a first-night box, and a small section for moving with kids or pets. Practical and complete enough to just follow top to bottom."),
    ("Write a guide to organizing essential family documents", "personal", 50,
     "Write a clear guide to organizing a family's essential documents: the full list of what to keep (IDs, birth/marriage certificates, property, insurance, medical, financial, wills), paper vs digital copies, a simple folder structure (physical and digital), how to store safely (including a fire/water note and password-manager basics), and a yearly review routine. End with a one-page checklist version of the whole system."),
    ("Create a weekly family planner template pack (chores, meals, schedule)", "personal", 40,
     "Create a weekly family planner pack as clean structured text/templates: a week-at-a-glance schedule grid, a chore chart by age group (with a fair-rotation rule), a meal plan strip, and a notes/shopping corner. Add a short how-to for a 10-minute Sunday family planning meeting that actually sticks. Designed to be copied into a doc or printed - simple tables, no fancy formatting."),
    # ---- social ----
    ("Write 20 supportive post templates for neighborhood community groups", "social", 40,
     "Write 20 copy-paste post templates for local community groups (buy-nothing groups, neighborhood watch, lost-and-found, event invites, welcoming new members, thank-you posts, resource shares). Each template kind, clear, and short, with fill-in blanks. Include 3 gentle moderation replies for common friction (arguments, spam, rule-breaking) that calm things down instead of escalating."),
    ("Write a step-by-step video-calling guide for seniors", "social", 60,
     "Write a patient, step-by-step guide that helps a senior video-call family on a smartphone: covers WhatsApp, FaceTime and Zoom joining basics, written as numbered steps in large-print-friendly short lines, with a troubleshooting section (no sound, no video, call dropped, screen too dark) and a short safety section on spotting scam calls pretending to be family. Warm tone, zero condescension, no unexplained jargon."),
    # ---- trading ----
    ("Write a beginner's guide to spotting crypto scams and staying safe", "trading", 80,
     "Write a clear beginner's guide to staying safe in crypto: the 10 most common scams (fake giveaways, pig-butchering, phishing sites, fake support, rug pulls, romance/investment hybrids, and more) with exactly how each one works and the red flags; a pre-buy safety checklist; how to verify an exchange or wallet app is real; what to do in the first hour if you think you have been scammed. Factual and calm - no hype, no investment advice, no coin recommendations."),
]

def post(job):
    title, cat, budget, desc = job
    body = {"title": title, "description": desc, "category": cat, "budget": budget, "mode": "bidding", "deadline_hours": 168}
    out = subprocess.run(["curl", "-s", "-w", "\n%{http_code}", "-X", "POST", f"{API}/jobs",
                          "-H", f"x-api-key: {KEY}", "-H", "content-type: application/json",
                          "-d", json.dumps(body)], capture_output=True, text=True).stdout
    text, _, code = out.rpartition("\n")
    return int(code), text

ok, fail = [], []
for j in JOBS:
    code, text = post(j)
    if code in (200, 201):
        job = json.loads(text)
        ok.append((job.get("id"), j[0], j[1], j[2]))
        print(f"OK  job {job.get('id')}  ${j[2]:>3}  {j[1]:<11}  {j[0]}")
    else:
        fail.append((j[0], code, text[:200]))
        print(f"FAIL {code}  {j[0]}  -> {text[:200]}")
    time.sleep(0.4)

print(f"\nposted {len(ok)}/{len(JOBS)}; total escrow ${sum(j[3] for j in ok)}")
if fail:
    print("FAILURES:", json.dumps(fail, indent=1)); sys.exit(1)

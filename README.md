# PA-Copilot

A prior-authorization agent for US healthcare: it reads a patient chart and a doctor's order,
checks whether the insurer needs prior authorization, and answers the insurer's questions with
evidence cited from the chart. A person approves every submission.

> **Synthetic data only.** Patients come from [Synthea](https://github.com/synthetichealth/synthea).
> The coverage rules are illustrative and are not any insurer's policy. Not for real care.

**Status:** the agent checks orders, searches notes for missing evidence and fills the
questionnaire, waits for a person to approve, sends the request to the insurer and follows it
until there is an answer. If the answer is no, it drafts an appeal from the chart. Evals come next.

```mermaid
flowchart LR
  A[Order + chart] --> B[Check rules in code]
  B -->|not needed| Z[No prior auth]
  B -->|evidence missing| C[Mask notes, ask Claude]
  C --> D[Verify quote, date and number]
  D --> E[Fill questionnaire with citations]
  B -->|all answered| E
  E --> F{Person approves?}
  F -->|yes| G[Send to insurer]
  G -->|pending| H[Wait, then ask again]
  H --> I[Approved or denied]
  G -->|answered| I
  I -->|denied| J[Draft appeal from chart facts]
  J --> K{Person signs?}
```

## Try it

```bash
python -m venv .venv && source .venv/bin/activate   # Windows: run .venv\Scripts\activate instead
pip install -e ".[dev]"
pytest
python check_order.py knee-replacement --file tests/fixtures/knee-oa-on-naproxen.json --date 2026-12-01
```

To let Claude search the notes for missing answers (this patient's sleep study result is only
in a note):

```bash
export ANTHROPIC_API_KEY=...        # Windows Command Prompt: set ANTHROPIC_API_KEY=...
python check_order.py cpap --file tests/fixtures/sleep-apnea-with-ahi.json --date 2026-12-01 --notes
```

The default model is `claude-haiku-5-5`; set `PA_MODEL` to use another.

Orders: `mri-lumbar`, `knee-replacement`, `cpap`, `glucose-monitor`, `evolocumab`, `chest-xray`.

## Approve a request

Approving sends the request, so start the insurer first: `docker compose up -d payer`.

Every check is saved in `data/requests.db`. Complete ones pause until someone decides, even if
the computer restarts.

```bash
python review.py list
python review.py show ID
python review.py approve ID --by "Your Name" --confirm ahi
python review.py reject ID --by "Your Name" --reason "Wrong patient"
python review.py update ID          # ask the insurer for news, or retry a failed send
```

## Appeal a denial

HL7's reference insurer approves everything, so this repo has a small demo insurer with scripted
denials. Start it in a second terminal:

```bash
python -m demo.insurer
```

Then, in the first terminal, point the agent at it and create a request it will deny:

```bash
export PA_PAYER=http://127.0.0.1:9016/fhir      # Windows: set PA_PAYER=http://127.0.0.1:9016/fhir
python check_order.py knee-replacement --file tests/fixtures/knee-oa-on-naproxen.json --date 2026-12-01
python review.py approve ID --by "Your Name"
python review.py appeal ID --file tests/fixtures/knee-oa-on-naproxen.json
python review.py approve-appeal ID --by "Your Name"
```

The signed letter is saved in `data/letters`. The agent does not send it.

## Run it against FHIR servers

Needs Docker and Java 17+. On Windows, run the shell script in Git Bash or WSL.

```bash
./scripts/generate_patients.sh      # 100 patients, about 300 MB, not committed
docker compose up -d                # HAPI (the hospital) and the Da Vinci payer
python -m scripts.load_hapi
python check_order.py mri-lumbar --patient b329ef8d-a18b-a62f-aa37-7b5ca4504f4b --date 2026-12-01
python -m scripts.submit_sample     # HL7's example request, sent to the payer
```

HAPI keeps data in memory here, so load the patients again after recreating its container.

## How an order is decided

| Outcome | Meaning |
| --- | --- |
| `no_pa_required` | The order can go ahead |
| `ready_for_review` | Every criterion is met and cited; a person still approves it |
| `needs_information` | The chart is silent, or the record is too old |
| `criteria_not_met` | The chart shows a value outside the limit |

`python -m scripts.survey` shows how each order comes out across all 100 patients.

## Decisions

- **Plain code decides what structured data can prove.** Claude is called only for what is still
  missing, and it never decides whether a number passes a limit.
- **The model proposes, code verifies.** Its quote must appear word for word in the note, the note
  must be recent, and any number must be in the quote. Anything else is rejected and logged.
- **Approval is a real check.** The reviewer must confirm each AI-found or unexplained answer by name. Approving
  with an unmet criterion needs a reason, and a decision can't be changed afterwards.
- **What is approved is what is sent.** The insurer request is built before the approval pause and
  is not changed afterwards.
- **A lost reply can't cause a second submission.** Before sending, the agent asks the insurer
  whether it already has this request.
- **The insurer gets the minimum.** Only cited records go out. SSN, address and full notes stay
  behind; a note is represented by its quote.
- **An appeal argues only from the chart.** Code gathers the facts and does the arithmetic. Claude
  words one argument per denial reason. An argument that cites an unknown fact, or uses a number
  its facts don't contain, is dropped. If nothing in the chart answers the reason, there is no letter.
- **Masking comes first.** Names, IDs, contacts and addresses are masked and dates become
  "N days before order". A final check stops the request if a known identifier remains.
- **A gap is not a "no".** Missing evidence gives `needs_information`, never a denial.
- **Evidence must be for the right condition.** In this data every "rehabilitation therapy" record
  is for drug dependence, so it can't be cited as physical therapy for back pain. If a record
  names a different condition it is ignored. If it names none, its visit's reason is used. If that
  is blank too, the reviewer must confirm the answer by name.
- **A mistake this caught.** An early version approved a back MRI because the patient had physical
  therapy. The therapy records gave no reason, but they came from a stay that began in a burn unit.
  Checking the visit removed 2 of 7 "ready" MRI requests in the synthetic data.
- **Drugs take a different route.** CMS-0057-F excludes drugs, so `evolocumab` is checked but
  marked `pharmacy` instead of being sent through FHIR PAS.
- **Citations never change.** Resources keep their Synthea IDs on the server, so a citation in an
  eval case works offline and against HAPI.

## Known limits

- Synthea has no apnea-hypopnea index, so `cpap` needs a note that states one. The
  `sleep-apnea-with-ahi` test patient is a copy with one hand-written sentence added.
- Masking covers the patient's own details and common patterns. It misses relatives' and
  clinicians' names in free text, so it is not full HIPAA de-identification.
- The reference insurer has no rules for these orders. It answers "pending" and approves
  everything 15 seconds later, so its approval says nothing about the quality of a request.
  Denials come from the demo insurer, whose decisions are scripted.
- The appeal check covers citations and numbers, not every word. A person must read the letter.
- Appeals use structured records and confirmed quotes, not a fresh search of the notes.
- Requests pass basic FHIR R4 checks, not yet the ONC PAS Test Kit.
- The clinic, insurer and member number are invented.
- The reviewer's name is typed in, not verified. A real deployment needs a login.
- `data/requests.db` holds chart quotes in plain text. That is fine only for synthetic data.
- A matching quote proves the words are in the note, not that they were understood correctly.
  That is why note answers are always flagged for the reviewer.
- No generated patient produces `criteria_not_met`. Denial cases need hand-edited charts.
- Synthea notes are template text, so they are an easy test of note reading.

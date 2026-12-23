# Expense Claim Pipeline

## AI reads the receipt, code applies the policy

This command-line application processes employee expense claims with PDF invoices and receipts. For each claim it determines the expense category, the amount in EUR and a decision (`APPROVED`, `REJECTED` or `MANUAL_REVIEW`) with a short explanation, and saves everything to `results.csv`. It replaces the first pass of manual expense review and leaves unclear cases to a person.

## How it works

```mermaid
flowchart TD
    A[claims.csv + PDF documents] --> B[Extract PDF text with pypdf]
    B -->|missing or unreadable| M[MANUAL_REVIEW]
    B --> C[Find duplicate documents]
    C --> D[Gemini extracts facts as JSON]
    D -->|all attempts fail| M
    D --> E[Code validates the facts]
    E --> F[decide: expense policy rules]
    F --> G[results.csv]
```

**The AI never decides whether a claim is approved.** It only reads the document and the claim description and returns facts: category, amount, currency, alcohol and its amount, personal expense, business purpose, client meal, transport type and number of nights. The function `decide()` then applies the policy.

I split the work this way because:

- understanding text (is plum brandy alcohol, is this a client lunch) is hard to write as rules, so the model does it;
- limits and comparisons are exact, so code does them: the same facts always give the same decision, and each decision can be explained.

## AI model

Google Gemini, `gemini-3.5-flash-lite`. It has a free tier, and Flash-Lite models allow enough requests for this data set. The `gemini-flash-lite-latest` name suggested in the assignment returned 404 in my setup, so I use an explicit model name.

## Running the pipeline

1. Install Python, then run `pip install -r requirements.txt`.
2. Put `claims.csv` and the `documents/` folder next to `pipeline.py`.
3. Create an API key at aistudio.google.com/api-keys and set it in the same terminal:
   - PowerShell: `$env:GEMINI_API_KEY="your_key"`
   - Linux/macOS: `export GEMINI_API_KEY="your_key"`
4. Run `python pipeline.py`.
5. Open `results.csv`. Close it before the next run, otherwise Windows may block writing to it.

Never commit your API key.

## Working on the code

- All code is in `pipeline.py`: PDF reading, the prompt, validation, the policy (`decide()`) and the main loop.
- `python pipeline.py 3` processes only the first 3 claims, which saves API requests. It also overwrites `results.csv`.
- **Rate limits:** the pipeline waits 5 seconds between claims to stay under 15 requests per minute.
- **Errors:** failed calls and invalid answers are retried up to 5 times with increasing delays. 401, 403 and 404 are not retried. During my runs, 503 errors occurred and the retries recovered from them.

## Expectations for changes

- Keep policy rules in code, not in the prompt.
- If you add a field to the prompt, validate it in `validate_facts()`.
- After changing the prompt or model, compare the new results with the previous ones.

## Decisions and open questions

The policy does not cover every case. These are my interpretations, and another reading could be just as valid.

| Case | What the pipeline does | Why, and what I am unsure about |
|---|---|---|
| Whole document is alcohol | `REJECTED` | Alcohol is not reimbursed. |
| Alcohol mixed with other items | `MANUAL_REVIEW` with both amounts | I was not sure whether the whole claim should be rejected. The policy does not say, and the output cannot express a partial reimbursement. No such case was flagged in my run. |
| Public transport | Approved after the general checks | The policy says "always approved", but I still check duplicates, amount match, alcohol, personal expense and business purpose first. So an unclear purpose can send a ticket to review. |
| Claimed amount differs from the document | `MANUAL_REVIEW` | A person should find out which amount is correct. |
| Unclear business purpose | `MANUAL_REVIEW` | Rejecting on uncertainty seemed too strict. |
| Client meal without the client's name | 30 EUR limit, so rejected if higher | Sending it to review to ask for the name would also be reasonable. |
| Meal or hotel over the limit | Whole claim `REJECTED` | Reimbursing up to the limit is another possible reading. |
| Duplicated document | All copies go to review | The reviewer decides which claim is the original. |

## Results of one run

40 claims: 22 `APPROVED`, 12 `MANUAL_REVIEW`, 6 `REJECTED`, no AI failures. The output format was checked with a script. This does not prove that every extracted fact is correct.

## Known issues

- Results are written only at the end, so a crash loses the progress.
- Duplicates are found only when the document text is identical (ignoring whitespace).
- Scanned PDFs without text are not read and go to manual review.
- A non-numeric amount in `claims.csv` stops the program.
- Foreign currencies are not converted, so `amount_eur` then holds the original amount.
- Text inside a document could try to influence the facts the model returns.

## What I would improve with more time

- Write each result as soon as it is ready.
- Split the code into modules and add unit tests for `decide()`.
- Detect near-duplicates by vendor, receipt number, date and amount.
- Send scanned PDFs directly to the model.
- Support partial reimbursement with a separate approved amount.

## Protecting against regressions (bonus, not implemented)

I would keep a set of claims with human-verified category, amount and decision, including edge cases such as a mixed alcohol receipt, a client meal without a name, a foreign currency and an unreadable PDF. After every prompt or model change, a script would run the pipeline, compare the output with the expected values and list every changed claim. A change is accepted only if no previously correct claim becomes wrong. `decide()` can be tested separately with fixed facts, without API calls.

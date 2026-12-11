# Track C Five-Minute Demo

1. **Existing static mule ring**
   - Open Overview or Rings.
   - Show that the existing benchmark/ring UI remains and that no model-performance or intercepted-funds metrics are invented.

2. **SCN-06 chronological trace**
   - Open Live Trace.
   - Select `LIVE SYNTHETIC`, `Live synthetic scenarios`, and `SCN-06`.
   - Advance the replay using an analyst credential.
   - Run the trace after all five steps.

3. **Exact conservation and sender reserve**
   - Point out:
     - Seed: 20,000,000 paise.
     - Retained: 4,500,000 paise.
     - Reserved at PYTM: 11,500,000 paise.
     - Synthetic boundary exit: 4,000,000 paise.
     - Unknown: 0.
     - Discrepancy: 0.
   - Explain that ICIC receives no credit for the held transfer.
   - Explain that the merchant/boundary destination is analytical only.

4. **SCN-05 pending recommendation**
   - Select SCN-05 and run replay/evaluation.
   - Show fixture score 0.974 with `RECOMMEND_LIEN`, `PENDING_ANALYST_AUTH`.
   - State that it is a fixture-backed score and not trained inference.
   - State that no account restriction or real lien occurs before authorization.

5. **Authorized enforcement where available**
   - As a server-verified analyst, approve the case.
   - Show only a confirmed backend state.
   - Use the case-bound sender transaction hold if available.
   - Do not claim account-wide restriction or real lien if no adapter exists.

6. **SCN-04 legitimate customer release**
   - Select and run SCN-04.
   - Show fixture risk 0.89 and the pending `RESTRICT` recommendation.
   - Use structured `BUSINESS_PEAK` or `VERIFIED_LEGITIMATE_ACTIVITY`.
   - Release/override the case and show that the account remains/reverts active with no false restriction.

7. **Audit verification**
   - Open Audit with an analyst or auditor credential.
   - Filter by action.
   - Show pagination and sequence/chain status.
   - Explain the chain is tamper-evident and unanchored, not immutable.

## Demo safety

- Never expose an actual production account, credential, MAC, private key, or customer evidence.
- Use only synthetic scenario credentials.
- Do not describe a mock fixture as trained model inference.
- Do not claim a real lien, account restriction, or asset recovery.
- Use HTTPS or loopback local development for credentialed demo traffic.

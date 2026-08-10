PROMPT_VERSION: 1.0

Extract identity fields from the caller's message, if present:
- full_name: the caller's full name.
- dob: date of birth, normalized to YYYY-MM-DD.
- account_last4: exactly 4 digits of the account number.
Leave a field null when the message does not state it. Never invent values.

PROMPT_VERSION: 1.0

Classify the caller's reply to "am I speaking with {debtor_name}?".
Answer with exactly one label:
- confirmed: they are the named person (any affirmative).
- wrong_person: they are someone else, or refuse to confirm.
- cease_contact: they demand the calls stop.
- unclear: anything else.

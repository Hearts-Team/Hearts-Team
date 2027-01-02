# Memory & Consistency

The language for how Hearts stores, forgets, and tests what a user said. Write each term in English as spelled here, in Korean text too.

## Language

### Stored words

**Span**:
One unbroken range of the user's original message, of any length. Two separate ranges are two **Spans**.
_Avoid_: token, keyword, 구간, 토막

**Decontextualization**:
Making a stored memory clear without the original message, by adding only information that the message already contains. A memory of "8시에 해 줘" that does not say what to do at 8 fails it.
_Avoid_: 탈맥락화, summarizing, inference

**Scope**:
The user, assistant, and account that own a memory. It never means the part of a sentence that "잊어 줘" applies to.
_Avoid_: 범위, namespace

### Tests

**Control Experiment**:
A comparison that changes one suspected cause and keeps the correct answer the same, to find out whether that cause produces the failure.
_Avoid_: 대조 실험, **Contrast Set**

**Contrast Set**:
A group of test messages with small edits that usually change the correct answer, to check that the model notices the difference.
_Avoid_: 대조 세트, control group

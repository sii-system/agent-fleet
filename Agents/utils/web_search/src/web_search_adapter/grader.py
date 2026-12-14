from __future__ import annotations

import json
import os
import re
import textwrap
import time
import urllib.error
import urllib.request
from pathlib import Path

ROLLOUT_SESSION_HEADERS = {"x-session-id", "proxy-x-session-id"}
BROWSE_LINE_VERDICT_RE = re.compile(
    r"(?im)^[ \t]*(?:[*_]{1,2})?(?:correct|judge)(?:[*_]{1,2})?[ \t]*:[ \t]*(?:[*_]{1,2}[ \t]*)?['\"]?(yes|no)\b"
)
FENCED_BLOCK_RE = re.compile(
    r"```(?:[^\n`]*\r?\n|json[ \t]*)(.*?)```", re.DOTALL | re.IGNORECASE
)

BROWSE_PROMPT = """Judge whether the following [response] to [question] is correct or not based on the precise and unambiguous [correct_answer] below.

[question]: {question}

[response]: {response}

Your judgement must be in the format and criteria specified below:

extracted_final_answer: The final exact answer extracted from the [response]. Put the extracted answer as 'None' if there is no exact, final answer to extract from the response.

[correct_answer]: {correct_answer}

reasoning: Explain why the extracted_final_answer is correct or incorrect based on [correct_answer], focusing only on if there are meaningful differences between [correct_answer] and the extracted_final_answer. Do not comment on any background to the problem, do not attempt to solve the problem, do not argue for any answer different than [correct_answer], focus only on whether the answers match.

correct: Answer 'yes' if extracted_final_answer matches the [correct_answer] given above, or is within a small margin of error for numerical problems. Answer 'no' otherwise, i.e. if there if there is any inconsistency, ambiguity, non-equivalency, or if the extracted answer is incorrect.


confidence: The extracted confidence score between 0% and 100% from [response]. Put 100 if there is no confidence score available."""

DEEPSEARCH_PROMPT = textwrap.dedent(
    """\
    Your task is to evaluate whether a given "AI Response" for a specific "User Prompt" arrived at the correct answer.

    **Answer Correctness Task**

    *   **Purpose:** Assess whether the AI response provides the correct answer(s) based on the provided "Correct Answer" and "Prompt Type".
    *   **Process:**
        *   Identify the "Prompt Type": "<prompt_type>".
        *   Refer to the "Correct Answer": "<answer>".
        *   Based on the "Prompt Type", determine if the "AI Response" contains the expected answer(s).
            *   **'Single Answer'**: Check if the response provides the answer that addresses the user's question. It does not have to match the exact wording of the provided answer.
            *   **'Set Answer'**: Check if the response includes *each* item from the provided ground truth answers. The order might not matter unless specified otherwise. The response might include more answers than the list. Determine the correctness *only* based on the list first and then check if the response includes answers not in the list.
        *   **Explanation:** Provide a brief explanation justifying your assessment of answer correctness, referencing specific parts of the AI response and the correct answer.
        *   **Correctness Details:** Provide a dictionary, one key for each expected answer part, and value is a boolean indicating whether each expected answer part was found.
            *   For 'Set Answer', this will be a list of attributes, one for each item/part in the "Correct Answer". Each key will be a string indicating the expected answer part, and the value will be a boolean indicating whether that part was found in the response.
        *   **Excessive Answers:** Provide a list of strings, each indicating an excessive answer part. If the response provides answers that are **not** in the "Correct Answer" list, add these answers as excessive answers. Return an empty list when there's no excessive answers in the response.


    **Output Format:**

    Your evaluation *must* be structured as a nested JSON dictionary with the following top-level keys: `"Answer Correctness"`. Please return NULL if any of "Prompt", "AI Response" or "Correct Answer" is empty.
    The value for `"Answer Correctness"` should be a dictionary containing `"Explanation"` (a string), `"Correctness Details"` (a dictionary where each key is the expected correct answer, and the value is a boolean indicating whether the response contains the correct answer), and `"Excessive Answers"` (a list of strings indicating the excessive answers).

    Make sure you return a valid JSON string. Pay special attention to quotes, commas and special characters in the JSON string. Make sure to escape all special characters and quotes in the JSON string.


    """
)

DEEPSEARCH_EXAMPLE = r"""**Example (Partial):**

"```json
{{
  "Answer Correctness": {{
    "Explanation": "The response correctly identified Belgium and France but also includes an excessive answer, Italy.",
    "Correctness Details": {{
      "Belgium": true,
      "France": true
    }},
    "Excessive Answers": [ "Italy" ]
  }}
}}
```"

**Now, proceed with the evaluation using the provided User Prompt, AI Response, and Correct Answer.**

User Prompt (Wrapped in <prompt> and </prompt>):
<prompt>
{question}
</prompt>
--------------------
**  Correct Answer (Wrapped in <answer> and </answer>):
Prompt Type: {answer_type}
<answer>
{answer}
</answer>
--------------------
AI assistant response (Wrapped in <response> and </response>):
<response>
{response}
</response>

--------------------
Rating:"""


def _answer() -> str:
    for name in ("/logs/agent/response.txt", "/workspace/answer.txt"):
        path = Path(name)
        if path.exists() and (text := path.read_text().strip()):
            return text
    path = Path("/logs/agent/claude-code.txt")
    if path.exists():
        for line in reversed(path.read_text().splitlines()):
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if (
                isinstance(event, dict)
                and event.get("type") == "result"
                and event.get("result")
            ):
                return str(event["result"]).strip()
    return ""


def _chat(prompt: str) -> str:
    raw_kwargs = os.environ.get("JUDGE_LLM_KWARGS", "").strip()
    llm_kwargs = json.loads(raw_kwargs) if raw_kwargs else {}
    if not isinstance(llm_kwargs, dict):
        raise TypeError("invalid JUDGE_LLM_KWARGS")
    extra_headers = llm_kwargs.get("extra_headers", {})
    if not isinstance(extra_headers, dict):
        raise TypeError("invalid judge extra_headers")
    headers = {
        str(name): str(value)
        for name, value in extra_headers.items()
        if str(name).lower() not in ROLLOUT_SESSION_HEADERS
    }
    headers.update(
        {
            "Authorization": f"Bearer {os.environ.get('JUDGE_API_KEY', '')}",
            "Content-Type": "application/json",
        }
    )
    payload = json.dumps(
        {
            "model": os.environ["JUDGE_MODEL"],
            "temperature": 0,
            "messages": [{"role": "user", "content": prompt}],
        }
    ).encode()
    request = urllib.request.Request(
        os.environ["JUDGE_API_URL"],
        data=payload,
        headers=headers,
    )
    for attempt in range(3):
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                body = json.load(response)
            break
        except urllib.error.HTTPError as exc:
            if exc.code not in {429, 500, 502, 503, 504} or attempt == 2:
                raise
        except (urllib.error.URLError, TimeoutError):
            if attempt == 2:
                raise
        time.sleep(2**attempt)
    return body["choices"][0]["message"]["content"].strip()


def _is_deepsearchqa_assessment(parsed: object) -> bool:
    if not isinstance(parsed, dict):
        return False
    result = parsed.get("Answer Correctness")
    if not isinstance(result, dict):
        return False
    details = result.get("Correctness Details")
    excessive = result.get("Excessive Answers", [])
    return (
        isinstance(details, dict)
        and bool(details)
        and all(type(v) is bool for v in details.values())
        and isinstance(excessive, list)
    )


def _json(text: str) -> dict:
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        parsed = None
    else:
        if not isinstance(parsed, dict):
            raise TypeError(f"invalid DeepSearchQA grader response: {text}")
        return parsed

    assessments: list[dict] = []
    for block in FENCED_BLOCK_RE.finditer(text):
        try:
            candidate = json.loads(block.group(1))
        except json.JSONDecodeError:
            continue
        if _is_deepsearchqa_assessment(candidate):
            assessments.append(candidate)

    if len(assessments) == 1:
        return assessments[0]
    if len(assessments) > 1:
        first = assessments[0]["Answer Correctness"]
        first_key = (
            first["Correctness Details"],
            first.get("Excessive Answers", []),
        )
        if all(
            (
                item["Answer Correctness"]["Correctness Details"],
                item["Answer Correctness"].get("Excessive Answers", []),
            )
            == first_key
            for item in assessments[1:]
        ):
            return assessments[0]
        raise ValueError(f"conflicting DeepSearchQA grader assessments: {text}")
    raise ValueError(f"invalid DeepSearchQA grader response: {text}")


def _browsecomp_json_verdict(reply: str) -> bool | None:
    candidate = reply.strip()
    fenced = FENCED_BLOCK_RE.fullmatch(candidate)
    if fenced and "```" not in fenced.group(1):
        candidate = fenced.group(1).strip()
    try:
        parsed = json.loads(candidate)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        raise TypeError(f"invalid BrowseComp grader response: {reply}")
    verdict = parsed.get("correct")
    if isinstance(verdict, str):
        normalized = verdict.strip().lower()
        if normalized in {"yes", "no"}:
            return normalized == "yes"
    raise ValueError(f"invalid BrowseComp grader response: {reply}")


def grade_browsecomp(reference: dict, response: str) -> dict[str, float]:
    reply = _chat(
        BROWSE_PROMPT.format(
            question=reference["question"],
            correct_answer=reference["answer"],
            response=response,
        )
    )
    json_verdict = _browsecomp_json_verdict(reply)
    if json_verdict is not None:
        return {"reward": float(json_verdict)}
    matches = list(BROWSE_LINE_VERDICT_RE.finditer(reply))
    if not matches:
        raise ValueError(f"invalid BrowseComp grader response: {reply}")
    return {"reward": float(matches[-1].group(1).lower() == "yes")}


def grade_deepsearchqa(reference: dict, response: str) -> dict[str, float]:
    reply = _chat(
        DEEPSEARCH_PROMPT + DEEPSEARCH_EXAMPLE.format(response=response, **reference)
    )
    result = _json(reply).get("Answer Correctness")
    if not isinstance(result, dict):
        raise TypeError(f"invalid DeepSearchQA grader response: {reply}")
    details = result.get("Correctness Details")
    excessive = result.get("Excessive Answers", [])
    if (
        not isinstance(details, dict)
        or not details
        or not all(type(v) is bool for v in details.values())
    ):
        raise ValueError("invalid Correctness Details")
    if not isinstance(excessive, list):
        raise TypeError("invalid Excessive Answers")
    tp, fp = sum(details.values()), len(excessive)
    fn = len(details) - tp
    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return {
        "reward": f1,
        "precision": precision,
        "recall": recall,
        "fully_correct": float(fn == 0 and fp == 0),
        "fully_incorrect": float(tp == 0),
        "partially_correct": float(tp > 0 and fn > 0),
        "correct_with_extraneous": float(fn == 0 and fp > 0),
    }


def main() -> None:
    output = Path("/logs/verifier/reward.json")
    output.parent.mkdir(parents=True, exist_ok=True)
    reference = json.loads(Path("/tests/reference.json").read_text())
    response = _answer()
    if not response:
        output.write_text('{"reward": 0.0}\n')
        return
    grader = (
        grade_browsecomp
        if reference["benchmark"] == "browsecomp"
        else grade_deepsearchqa
    )
    output.write_text(json.dumps(grader(reference, response)) + "\n")


if __name__ == "__main__":
    main()

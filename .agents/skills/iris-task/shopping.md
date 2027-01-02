# Compare two products on Naver Shopping

Agree on what matters to the teammate: for example, unit price or total delivered cost. Check both products against that measure. Mark unknown costs as unknown. Comparison does not authorize login, cart changes or purchase.

## Find the path before changing guidance

For public pages, follow [Browser Use](../../../docs/browser-use-v2.md). Check the [actual entry point](../../../app/playground.py) (`POST /runs` or `POST /api/runs`) and [Run._tools](../../../app/runtime/runs.py). `chat_only` returns before web tools. `browser_use` needs a non-mock run and `HEARTS_BROWSER=1`. Its [driver factory](../../../app/interaction/computer_use/agent.py) rejects account scopes outside preview. Search results do not prove a visit to either product.

Keep these cases separate:

- For an explicit app request, check [Mobile Use](../../../docs/mobile-use-v2.md). The [shopping-step endpoint](../../../app/runtime/router.py) uses [SSG.com rules and unit ranks](../../../app/interaction/shopping.py), not a Naver comparison Skill.
- [Naver single-item cart QA](../../../tools/real_order/README.md#네이버쇼핑에서-한-개만-담기) writes to a real cart. [Existing-order E2E](../../../docs/intent/real-e2e.md) starts from a delivery notice. Neither tests comparison.

## Find the first difference

Use [one decision from the same run](../../../docs/agent-use-validation.md). A [previous worker check](../../../docs/browser-widgets.md) reached an HTTP 200 maintenance page. [Verification](../../../app/interaction/computer_use/verification.py) rejects that redirect as `site_unavailable`. Check the current destination before applying that finding.

If a visible price disappears, trace worker extraction, planner input and the pages returned to the answering model. Reproduce stale prices with the [delayed-price case](../../../tests/interaction/computer_use/test_public_search.py) (`999원` must give way to `450원`). Fix observation loss before teaching comparison.

## Check what reached the browser model

When [Planner](../../../app/interaction/computer_use/agent.py) asks the inner model to choose, inspect both fields. This file does not supply runtime instructions.

- **Skill:** [task_skill](../../../app/interaction/task_skills.py) selects `shopping/compare` for `생수 가격 비교` from the request, not page text. It stays the same across sites. Check the existing criteria for pack size, options and delivery costs before adding a rule.
- **Playbook:** [site_guide](../../../app/interaction/computer_use/guides/__init__.py) uses the current URL and the goal. For the same request, expect [naver-shopping/price](../../../app/interaction/computer_use/guides/korea.tsv) on `search.shopping.naver.com` but `naver/search` on `search.naver.com`. A hint grants no permission and proves no price.

Run `uv run --locked pytest -q tests/interaction/test_task_skills.py tests/interaction/computer_use/test_guides.py` for selection and delivery, not live decisions. If the facts reached the right model but it misread them, [compare guidance](../../../tools/browser_lab/README.md) within approval. Check another product and an unrelated request. Follow the [guide format](../../../docs/browser-guides.md#검증과-추가-방법) for site changes.

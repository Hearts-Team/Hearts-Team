# Compare two products on Naver Shopping

Agree on what matters to the teammate: for example, unit price or total delivered cost. Check both products against that measure. Mark unknown costs as unknown. Comparison does not authorize login, cart changes or purchase.

## Find the path before changing guidance

For public pages, use the [Browser Use procedure](../../../docs/browser-use-v2.md). Check the actual `POST /api/runs` request and [Run._tools](../../../app/runtime/runs.py). `chat_only` returns before web tools. `browser_use` needs a non-mock run and `HEARTS_BROWSER=1`. Its [driver factory](../../../app/interaction/computer_use/agent.py) rejects account scopes. `web_search` returns search results, not a visit to either product.

Keep these cases separate:

- For an explicit app request, check [Mobile Use](../../../docs/mobile-use-v2.md). The [shopping-step endpoint](../../../app/runtime/router.py) uses [SSG.com rules and unit ranks](../../../app/interaction/shopping.py), not a Naver comparison Skill.
- [Naver single-item cart QA](../../../tools/real_order/README.md#네이버쇼핑에서-한-개만-담기) writes to a real cart. [Existing-order E2E](../../../docs/intent/real-e2e.md) starts from a delivery notice. Neither tests comparison.

## Find the first difference

Use [one decision from the same run](../../../docs/agent-use-validation.md). A [previous worker check](../../../docs/browser-widgets.md) reached an HTTP 200 maintenance page. [Verification](../../../app/interaction/computer_use/verification.py) rejects that redirect as `site_unavailable`. Check the current destination before applying that finding.

If a visible price disappears, trace worker extraction, planner input and the pages returned to the answering model. Reproduce stale prices with the [delayed-price case](../../../tests/interaction/computer_use/test_public_search.py) (`999원` must give way to `450원`). Fix observation loss before teaching comparison.

## Author only the missing knowledge

- **Site Playbook:** For a verified Naver screen, describe where the selected option price appears and when it changes. Check [naver-shopping/price](../../../app/interaction/computer_use/guides/korea.tsv) first. Follow the [guide format](../../../docs/browser-guides.md#검증과-추가-방법). `Planner.choose` calls [site_guide](../../../app/interaction/computer_use/guides/__init__.py) with the current URL and task goal. Check the inner model input: `상품 가격` on `search.shopping.naver.com` should get that row's `id` and `hint`. On `search.naver.com`, expect `naver/search` instead. A hint grants no permission and proves no price.
- **Task Skill:** If both prices reach the model but it compares unequal packs, specify the applicable units, options, shipping conditions and when to withhold a ranking. Try another product and, when permitted, another service. `Run._tools` supplies rules through task constraints. This path has no shared shopping Skill selector. Agree with the Coordinator on the trigger and receiving model before adding one. Check inclusion and exclusion at that model's input. This development file never supplies runtime instructions.

Extend the [synthetic guide cases](../../../tests/interaction/computer_use/test_guides.py) for matching, unrelated intent and changed hosts. Run `uv run --locked pytest -q tests/interaction/computer_use/test_guides.py` from the server root. These cases check lookup and delivery, not live decisions. Update or retire the lesson beside its case when the screen, price semantics or delivery path changes.

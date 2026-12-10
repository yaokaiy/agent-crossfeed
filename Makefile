.PHONY: test test-py test-ts test-conformance validate

test: test-py test-ts test-conformance validate

test-py:
	python3 -I -m unittest discover -s tests/py -v

test-ts:
	claude plugin test .

# Recomputes every shared policy case from hooks/policy.ts and fails if the committed file differs.
test-conformance:
	node tests/conformance/generate.mjs --check

validate:
	claude plugin validate .
